"""What each member did in a period's wars, as far as a clan's requirements need it: wars fought, attacks
missed, the three-star rate, hits on cleared bases and repeated CWL attacks."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from clashhero.db import Database
from clashhero.repos.autoboards import from_iso
from clashhero.repos.war import (
    ALL_ATTACKS_SEEN,
    ATTACKS_PER_SQL,
    WAR_FOUGHT,
    AttackSummary,
    outside_clan,
    summarize_attacks,
)

# Attacks seen this close together may have been going on at the same time: one takes up to three minutes, and
# the bot looks about every two.
AT_ONCE = timedelta(minutes=5)


@dataclass(frozen=True)
class Missed:
    """Attacks that somebody didn't use in a war that is over."""

    at: str | None  # when it ended
    opponent: str | None
    attacks: int
    left: bool = False  # they weren't in the clan any more when it ended
    seen: bool = True  # False: the bot didn't see all of that war's attacks, so they may have made them


@dataclass
class WarFacts:
    """What a player did in one clan's wars of a period. Friendly wars never count."""

    wars: int = 0  # regular wars with them in the lineup, from the battle day on
    played: int = 0  # of these, the ones they attacked in, or may have
    missed: list[Missed] = field(default_factory=list)  # in regular wars, the earliest first
    cwl_rounds: int = 0
    cwl_missed: list[Missed] = field(default_factory=list)
    hits: AttackSummary = field(default_factory=AttackSummary)  # on bases that weren't at three stars yet
    loot: list[dict] = field(default_factory=list)  # regular wars: see on_cleared_base
    repeats: list[dict] = field(default_factory=list)  # CWL: on a base a clanmate already had a star on


@dataclass
class ClanWars:
    """A clan's wars of a period, from the battle day on."""

    starts: list[str] = field(default_factory=list)  # when each regular one's preparation began
    places: int = 0  # in all of their lineups
    rounds: int = 0  # CWL rounds on record that are over


def with_base_state(
    attacks: Sequence[Mapping[str, Any]], bases: Mapping[int, Mapping[str, int | None]]
) -> list[dict]:
    """Our attacks of whole wars in their order, each with ``before`` (the most stars we had on that base,
    None: not attacked yet) and, for one on a base at three stars, ``open``: the Town Halls of the bases that
    were open to them instead. The game lets nobody attack a base twice in a war, nor one that a clanmate is
    attacking. ``bases``: each war's enemy lineup, tag -> Town Hall. Never leave attacks out beforehand (by
    player, Town Hall or time): what had happened before the others would be wrong."""
    left = defaultdict(dict, {war: dict(lineup) for war, lineup in bases.items()})
    best: dict[tuple[int, str], int] = {}
    attacked: dict[tuple[int, str], set[str]] = defaultdict(set)  # (war, player) -> bases
    seen: dict[tuple[int, str], list[tuple[str, datetime]]] = defaultdict(list)  # (war, base) -> who, when
    for a in attacks:
        seen[a["war_id"], a["defender_tag"]].append((a["attacker_tag"], from_iso(a["seen_at"])))
    out = []
    for a in attacks:
        war, base = a["war_id"], a["defender_tag"]
        who, at = a["attacker_tag"], from_iso(a["seen_at"])
        before, done = best.get((war, base)), attacked[war, who]
        still = [tag for tag in left[war] if tag not in done] if before == 3 else ()
        # (What they attacked themselves a moment later was open to them.)
        free = [
            tag
            for tag in still
            if all(other == who or abs(at - then) > AT_ONCE for other, then in seen[war, tag])
        ]
        out.append({**a, "before": before, "open": tuple(left[war][tag] for tag in free)})
        done.add(base)
        best[war, base] = max(before or 0, a["stars"])
        if a["stars"] == 3:
            left[war].pop(base, None)
    return out


def on_cleared_base(attack: Mapping[str, Any]) -> bool:
    """Whether an attack (``with_base_state``) went on a base at three stars while one at the attacker's Town
    Hall or lower was open to them. With only higher ones left there was nothing better for them to hit."""
    th = attack["attacker_th"]
    return bool(th) and any(base and base <= th for base in attack["open"])


def _marks(values: Collection[Any]) -> str:
    return ",".join("?" * len(values))


async def _wars_of(
    db: Database, clan_tags: Sequence[str], since: datetime, until: datetime, cwl_seasons: Collection[str]
) -> dict[int, Mapping[str, Any]]:
    """The clans' regular wars whose preparation began in the period, and their whole CWLs of these months."""
    cwl = f" OR w.war_type = 'cwl' AND w.cwl_season IN ({_marks(cwl_seasons)})" if cwl_seasons else ""
    rows = await db.fetchall(
        "SELECT w.id, w.clan_tag, w.war_type, w.state, w.preparation_start, w.end_time, w.opponent_name, "
        "w.team_size, "
        f"{ATTACKS_PER_SQL} AS allowed, {ALL_ATTACKS_SEEN} AS all_seen FROM wars w "
        f"WHERE w.clan_tag IN ({_marks(clan_tags)}) AND {WAR_FOUGHT} "
        f"AND (w.war_type = 'random' AND w.preparation_start >= ? AND w.preparation_start < ?{cwl}) "
        "ORDER BY w.preparation_start, w.id",
        (*clan_tags, since.isoformat(), until.isoformat(), *cwl_seasons),
    )
    return {r["id"]: r for r in rows}


async def war_facts(
    db: Database,
    clan_tags: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    cwl_seasons: Collection[str] = (),
) -> tuple[dict[tuple[str, str], WarFacts], dict[str, ClanWars]]:
    """(clan, player) -> :class:`WarFacts` for everybody in a lineup of these clans, and each clan's wars:
    whoever joined after a preparation began couldn't be in that one."""
    fought = {tag: ClanWars() for tag in clan_tags}
    wars = await _wars_of(db, clan_tags, since, until, cwl_seasons) if clan_tags else {}
    if not wars:
        return {}, fought
    for w in wars.values():
        if w["war_type"] == "cwl":
            fought[w["clan_tag"]].rounds += w["state"] == "warEnded"
        else:
            fought[w["clan_tag"]].starts.append(w["preparation_start"])
            fought[w["clan_tag"]].places += w["team_size"] or 0
    attacks = await db.fetchall(
        "SELECT war_id, attack_order, attacker_tag, defender_tag, stars, destruction, is_fresh, attacker_th, "
        f"defender_th, seen_at FROM war_attacks WHERE is_opponent = 0 AND war_id IN ({_marks(wars)}) "
        "ORDER BY war_id, attack_order",
        tuple(wars),
    )
    lineups = await db.fetchall(
        "SELECT war_id, player_tag, town_hall, is_opponent FROM war_members "
        f"WHERE war_id IN ({_marks(wars)})",
        tuple(wars),
    )
    facts: dict[tuple[str, str], WarFacts] = defaultdict(WarFacts)
    used = Counter((a["war_id"], a["attacker_tag"]) for a in attacks)
    bases: dict[int, dict[str, int | None]] = defaultdict(dict)
    missed_in: dict[int, dict[str, int]] = defaultdict(dict)
    for m in lineups:
        war, tag = wars[m["war_id"]], m["player_tag"]
        if m["is_opponent"]:
            bases[m["war_id"]][tag] = m["town_hall"]
            continue
        made = used[m["war_id"], tag]
        unused = max(0, war["allowed"] - made) if war["state"] == "warEnded" else 0
        x = facts[war["clan_tag"], tag]
        if war["war_type"] == "cwl":
            x.cwl_rounds += 1
        else:
            x.wars += 1
            x.played += bool(made or (unused and not war["all_seen"]))
        if unused:
            missed_in[m["war_id"]][tag] = unused
    for war_id, war in wars.items():  # in the order they were prepared in
        if not (who := missed_in.get(war_id)):
            continue
        left = await outside_clan(db, war["clan_tag"], tuple(who), war["end_time"], unseen=True)
        for tag, n in who.items():
            x = facts[war["clan_tag"], tag]
            missed = Missed(war["end_time"], war["opponent_name"], n, tag in left, bool(war["all_seen"]))
            (x.cwl_missed if war["war_type"] == "cwl" else x.missed).append(missed)
    _add_attacks(facts, wars, with_base_state(attacks, bases))
    return dict(facts), fought


def _add_attacks(
    facts: dict[tuple[str, str], WarFacts], wars: Mapping[int, Mapping[str, Any]], attacks: Iterable[dict]
) -> None:
    made: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for a in attacks:
        war = wars[a["war_id"]]
        a |= {"cwl": war["war_type"] == "cwl", "opponent_name": war["opponent_name"]}
        made[war["clan_tag"], a["attacker_tag"]].append(a)
    for key, rows in made.items():
        x = facts[key]
        x.hits = summarize_attacks([a for a in rows if a["before"] != 3])
        x.loot = [a for a in rows if not a["cwl"] and on_cleared_base(a)]
        x.repeats = [a for a in rows if a["cwl"] and a["before"]]
