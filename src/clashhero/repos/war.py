"""War / CWL statistics over the collector's wars, war_members and war_attacks tables.

Query functions return plain dicts; the ``summarize_*`` / ``*_standings`` helpers are pure so
they can be unit tested without a database.
"""

from __future__ import annotations

import zlib
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from clashhero.db import Database
from clashhero.repos.push_rules import LONG_GAP

WAR_TYPES = ("random", "friendly", "cwl")


# ------------------------------------------------------------------ pure calculators


def th_bucket(attacker_th: int | None, defender_th: int | None) -> str:
    """'up' (hit a higher TH), 'even', or 'down'. Unknown THs count as even."""
    if not attacker_th or not defender_th or attacker_th == defender_th:
        return "even"
    return "up" if defender_th > attacker_th else "down"


@dataclass
class AttackSummary:
    attacks: int = 0
    stars: int = 0
    triples: int = 0
    zeros: int = 0
    destruction: float = 0.0
    fresh: int = 0
    fresh_triples: int = 0
    missed: int = 0
    town_hall: int | None = None  # attacker's TH in their latest attack (none made: latest lineup)
    buckets: dict[str, list[int]] = field(
        default_factory=lambda: {"up": [0, 0], "even": [0, 0], "down": [0, 0]}
    )  # bucket -> [attacks, triples]

    @property
    def avg_stars(self) -> float:
        return self.stars / self.attacks if self.attacks else 0.0

    @property
    def avg_destruction(self) -> float:
        return self.destruction / self.attacks if self.attacks else 0.0

    @property
    def triple_rate(self) -> float:
        return self.triples / self.attacks if self.attacks else 0.0

    @property
    def fresh_triple_rate(self) -> float:
        return self.fresh_triples / self.fresh if self.fresh else 0.0

    @property
    def possible(self) -> int:
        return self.attacks + self.missed

    def bucket_rate(self, bucket: str) -> tuple[int, float]:
        n, t = self.buckets[bucket]
        return n, (t / n if n else 0.0)


def summarize_attacks(rows: Iterable[Any], missed: int = 0) -> AttackSummary:
    """Rows need stars, destruction, is_fresh, attacker_th, defender_th (oldest first)."""
    s = AttackSummary(missed=missed)
    for r in rows:
        s.attacks += 1
        s.stars += r["stars"]
        s.destruction += r["destruction"]
        triple = r["stars"] == 3
        s.triples += triple
        s.zeros += r["stars"] == 0
        if r["is_fresh"]:
            s.fresh += 1
            s.fresh_triples += triple
        s.town_hall = r["attacker_th"] or s.town_hall
        b = s.buckets[th_bucket(r["attacker_th"], r["defender_th"])]
        b[0] += 1
        b[1] += triple
    return s


@dataclass(frozen=True)
class TopAttacker:
    tag: str
    name: str
    town_hall: int | None
    map_position: int | None
    attacks: int
    stars: int
    new_stars: int
    destruction: float
    triples: int


@dataclass(frozen=True)
class WarSummary:
    used: int
    possible: int
    missed: int
    opp_used: int | None  # None when a war finished from the war log doesn't say
    opp_possible: int
    triples: int | None  # None when our attack record is incomplete
    opp_triples: int | None  # None when theirs is incomplete
    top: tuple[TopAttacker, ...]  # up to 3; empty when ours is incomplete
    level: int = 0  # how many others did exactly as well, when all three in top did


def attacks_per(war: Mapping[str, Any]) -> int:
    """Attacks each member gets in a stored war: the row's count, else one in CWL and two otherwise."""
    return war.get("attacks_per_member") or (1 if war.get("war_type") == "cwl" else 2)


# attacks_per() in SQL, for queries that call the wars table "w" (0, like NULL, means unknown).
ATTACKS_PER_SQL = "COALESCE(NULLIF(w.attacks_per_member, 0), CASE w.war_type WHEN 'cwl' THEN 1 ELSE 2 END)"


def end_unseen(war: Mapping[str, Any]) -> bool:
    """Whether a stored war ended while the bot wasn't looking and no war log told how (a friendly
    war, or a private log): its score and attacks are only those of the bot's last look."""
    return war.get("state") == "warEnded" and war.get("result") is None


def _triples(attacks: Iterable[Mapping[str, Any]]) -> int:
    return sum(a["stars"] == 3 for a in attacks)


def summarize_war(
    war: Mapping[str, Any], members: Sequence[Mapping[str, Any]], attacks: Sequence[Mapping[str, Any]]
) -> WarSummary:
    """A finished war from its stored rows (``wars`` row, ``war_members``, ``war_attacks``).
    Without members the possible attacks come from the team size; when fewer of our attacks were
    stored than the war row counts, 'used' comes from the row and triples/top are left out."""
    per = attacks_per(war)
    team = war.get("team_size") or 0
    ours = [m for m in members if not m["is_opponent"]]
    theirs = [m for m in members if m["is_opponent"]]
    possible = (len(ours) or team) * per
    opp_possible = (len(theirs) or team) * per

    mine = [a for a in attacks if not a["is_opponent"]]
    opp = [a for a in attacks if a["is_opponent"]]
    clan_attacks = war.get("clan_attacks") or 0
    opp_attacks = war.get("opponent_attacks")
    complete = len(mine) >= clan_attacks
    opp_used = None if opp_attacks is None else max(len(opp), opp_attacks)
    used = len(mine) if complete else clan_attacks

    top: tuple[TopAttacker, ...] = ()
    level = 0
    if complete:
        info = {m["player_tag"]: m for m in ours}
        by_tag: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for a in mine:
            by_tag[a["attacker_tag"]].append(a)
        rows = []
        for tag, hits in by_tag.items():
            m = info.get(tag, {})
            rows.append(
                TopAttacker(
                    tag=tag,
                    name=m.get("name") or tag,
                    town_hall=m.get("town_hall"),
                    map_position=m.get("map_position"),
                    attacks=len(hits),
                    stars=sum(h["stars"] for h in hits),
                    new_stars=sum(h["new_stars"] or 0 for h in hits),
                    destruction=sum(h["destruction"] for h in hits),
                    triples=_triples(hits),
                )
            )

        def result(t: TopAttacker) -> tuple[float, ...]:
            return -t.new_stars, -t.stars, -t.destruction

        rows.sort(key=lambda t: (*result(t), t.map_position or 99, t.name))
        top = tuple(rows[:3])
        if len(rows) > 3 and result(rows[0]) == result(rows[2]):
            level = sum(result(t) == result(rows[0]) for t in rows[3:])

    return WarSummary(
        used=used,
        possible=possible,
        missed=max(possible - used, 0),
        opp_used=opp_used,
        opp_possible=opp_possible,
        triples=_triples(mine) if complete else None,
        opp_triples=_triples(opp) if opp_used == len(opp) else None,
        top=top,
        level=level,
    )


def score_after(attacks: Sequence[Mapping[str, Any]], order: int, team_size: int) -> dict[str, Any]:
    """Both sides' stars, destruction and attacks right after the attack with this ``order``, under
    the names of the ``wars`` columns. As the game counts them: the best hit on each base (its stars
    first, then its destruction), the destruction over the ``team_size``."""
    out: dict[str, Any] = {}
    for side, is_opponent in (("clan", 0), ("opponent", 1)):
        best: dict[str, tuple[int, float]] = {}
        used = 0
        for a in attacks:
            if a["is_opponent"] != is_opponent or a["attack_order"] > order:
                continue
            used += 1
            hit = (a["stars"], a["destruction"])
            best[a["defender_tag"]] = max(hit, best.get(a["defender_tag"], hit))
        out |= {
            f"{side}_stars": sum(stars for stars, _ in best.values()),
            f"{side}_destruction": sum(dest for _, dest in best.values()) / team_size if team_size else 0.0,
            f"{side}_attacks": used,
        }
    return out


@dataclass
class DefenseSummary:
    defenses: int = 0
    triples_allowed: int = 0
    stars_allowed: int = 0
    destruction: float = 0.0
    town_hall: int | None = None  # defender's TH in their latest defense

    @property
    def hold_rate(self) -> float:
        """Share of defenses that did NOT give up three stars."""
        return 1 - self.triples_allowed / self.defenses if self.defenses else 0.0

    @property
    def avg_stars(self) -> float:
        return self.stars_allowed / self.defenses if self.defenses else 0.0

    @property
    def avg_destruction(self) -> float:
        return self.destruction / self.defenses if self.defenses else 0.0


def summarize_defenses(rows: Iterable[dict]) -> DefenseSummary:
    """Rows need stars, destruction and optionally defender_th (oldest first)."""
    s = DefenseSummary()
    for r in rows:
        s.defenses += 1
        s.stars_allowed += r["stars"]
        s.destruction += r["destruction"]
        s.triples_allowed += r["stars"] == 3
        s.town_hall = r.get("defender_th") or s.town_hall
    return s


def war_result(stars: int, opp_stars: int, destruction: float, opp_destruction: float) -> str:
    if stars != opp_stars:
        return "win" if stars > opp_stars else "lose"
    if destruction != opp_destruction:
        return "win" if destruction > opp_destruction else "lose"
    return "tie"


@dataclass
class Standing:
    tag: str
    name: str
    stars: int = 0
    destruction: float = 0.0  # summed destruction % across wars x team size (in-game tiebreak)
    wins: int = 0
    losses: int = 0
    ties: int = 0
    attacks: int = 0

    @property
    def total_stars(self) -> int:
        return self.stars + 10 * self.wins


def cwl_standings(wars: Iterable[dict]) -> list[Standing]:
    """Group standings from CWL wars. Each war dict: clan_tag, clan_name, clan_stars,
    clan_destruction, clan_attacks, opp_tag, opp_name, opp_stars, opp_destruction, opp_attacks,
    team_size, state. Winners of *ended* wars get +10 stars. Ordered by total stars then
    destruction, as in game; level clans by name, whichever war comes first."""
    table: dict[str, Standing] = {}

    def get(tag: str, name: str) -> Standing:
        if tag not in table:
            table[tag] = Standing(tag, name)
        return table[tag]

    for w in wars:
        if w.get("state") in (None, "notInWar", "preparation"):
            for t, n in ((w["clan_tag"], w["clan_name"]), (w["opp_tag"], w["opp_name"])):
                get(t, n)
            continue
        size = w.get("team_size") or 0
        a, b = get(w["clan_tag"], w["clan_name"]), get(w["opp_tag"], w["opp_name"])
        a.stars += w["clan_stars"]
        b.stars += w["opp_stars"]
        a.destruction += w["clan_destruction"] * size
        b.destruction += w["opp_destruction"] * size
        a.attacks += w.get("clan_attacks", 0) or 0
        b.attacks += w.get("opp_attacks", 0) or 0
        if w["state"] == "warEnded":
            res = war_result(w["clan_stars"], w["opp_stars"], w["clan_destruction"], w["opp_destruction"])
            if res == "win":
                a.wins += 1
                b.losses += 1
            elif res == "lose":
                b.wins += 1
                a.losses += 1
            else:
                a.ties += 1
                b.ties += 1
    return sorted(
        table.values(), key=lambda s: (-s.total_stars, -s.destruction, (s.name or "").casefold(), s.tag)
    )


def th_spread(town_halls: Iterable[int]) -> dict[int, int]:
    out: dict[int, int] = defaultdict(int)
    for th in town_halls:
        out[th] += 1
    return dict(sorted(out.items(), reverse=True))


def war_ranks(members: Iterable[Any]) -> dict[str, int]:
    """Each member's place in the lineup, 1-N by map position (``.tag``/``.map_position``). The
    API numbers a CWL lineup with gaps (1, 2, 3, 5, ... 22); the game shows 1-N."""
    ordered = sorted(members, key=lambda m: (m.map_position is None, m.map_position or 0))
    return {m.tag: i for i, m in enumerate(ordered, 1)}


def remaining_attacks(
    members: Sequence[dict], attacks: Sequence[dict], attacks_per_member: int
) -> list[tuple[dict, int]]:
    """(member, attacks left) for our members who haven't used all attacks, by map position.
    members: dicts with tag/name/map_position; attacks: dicts with attacker_tag."""
    used: dict[str, int] = defaultdict(int)
    for a in attacks:
        used[a["attacker_tag"]] += 1
    out = [(m, attacks_per_member - used[m["tag"]]) for m in members]
    return sorted([(m, left) for m, left in out if left > 0], key=lambda x: x[0].get("map_position") or 0)


# ------------------------------------------------------------------ war queries


# Ended wars whose every attack the bot saw, for every count of missed attacks. A war it found
# already over and finished from the war log may lack its last attacks (the log counts more of ours
# than were stored) or its result: counting misses there would blame players who did attack.
ALL_ATTACKS_SEEN = (
    "(w.result IS NOT NULL AND COALESCE(w.clan_attacks, 0) <= "
    "(SELECT COUNT(*) FROM war_attacks seen WHERE seen.war_id = w.id AND seen.is_opponent = 0))"
)

# Wars that were fought, for the number of wars on a page: not one still in preparation, nor one
# stored as ended without a result or an attack (the bot stopped following the clan before its battle).
WAR_FOUGHT = (
    "(w.state != 'preparation' AND (w.state != 'warEnded' OR w.result IS NOT NULL "
    "OR EXISTS (SELECT 1 FROM war_attacks seen WHERE seen.war_id = w.id)))"
)


# A pseudo war type for the commands' default: regular wars and CWL, no friendlies.
COMPETITIVE = "competitive"


def type_clause(war_type: str | None) -> tuple[str, list]:
    """The war-type filter for a query on ``wars w``: None/"all" every type, ``COMPETITIVE`` regular
    wars and CWL, anything else that one type."""
    if not war_type or war_type == "all":
        return "", []
    if war_type == COMPETITIVE:
        return " AND w.war_type IN ('random', 'cwl')", []
    return " AND w.war_type = ?", [war_type]


async def private_war_logs(db: Database, clan_tags: Iterable[str]) -> set[str]:
    """Those of these clans whose war log is private: the game doesn't show their wars. A clan whose
    settings weren't read yet isn't among them."""
    keys = [f"clan:{tag}" for tag in clan_tags]
    rows = await db.fetchall(
        f"SELECT key FROM snapshot_cache WHERE key IN ({', '.join('?' * len(keys))}) "
        "AND json_extract(data, '$.settings.public_war_log') = 0",
        keys,
    )
    return {r["key"].removeprefix("clan:") for r in rows}


async def current_war(db: Database, clan_tag: str) -> dict | None:
    """The clan's most recent war (in preparation, in war, or most recently ended)."""
    row = await db.fetchone(
        "SELECT * FROM wars WHERE clan_tag = ? ORDER BY preparation_start DESC LIMIT 1", (clan_tag,)
    )
    return dict(row) if row else None


async def war_members(db: Database, war_id: int, *, opponent: bool) -> list[dict]:
    rows = await db.fetchall(
        "SELECT * FROM war_members WHERE war_id = ? AND is_opponent = ? ORDER BY map_position",
        (war_id, int(opponent)),
    )
    return [dict(r) for r in rows]


async def war_attacks(db: Database, war_id: int) -> list[dict]:
    rows = await db.fetchall("SELECT * FROM war_attacks WHERE war_id = ? ORDER BY attack_order", (war_id,))
    return [dict(r) for r in rows]


async def latest_stored_war(db: Database, clan_tag: str) -> dict | None:
    """The clan's latest stored war, whatever its state."""
    row = await db.fetchone(
        "SELECT * FROM wars WHERE clan_tag = ? ORDER BY preparation_start DESC LIMIT 1", (clan_tag,)
    )
    return dict(row) if row else None


# A CWL takes eight days (round 1's preparation, then seven battle days), and the game has held two
# in one month: what is older than that belongs to the CWL before.
CWL_LENGTH = timedelta(days=8)


async def stored_cwl_rounds(db: Database, clan_tag: str, season: str) -> list[dict]:
    """The clan's stored rounds of a CWL season ("YYYY-MM"), round by round; of the latest CWL when
    the month had two."""
    rows = await db.fetchall(
        "SELECT * FROM wars WHERE clan_tag = ? AND war_type = 'cwl' AND cwl_season = ? "
        "AND cwl_round IS NOT NULL ORDER BY preparation_start",
        (clan_tag, season),
    )
    out: list[dict] = []
    for r in rows:
        if out and r["cwl_round"] <= out[-1]["cwl_round"]:
            out = []  # the rounds start over
        out.append(dict(r))
    return out


CWL_ROUND_EVERY = timedelta(hours=25)  # a day and some minutes, more after the game's maintenance


def cwl_round_count(rounds: Iterable[Mapping[str, Any]]) -> int:
    """How many rounds the CWL of these stored rounds has: 7, or 5 in a group of six clans (each clan
    meets the others once). Where the bot didn't note it, as many as the newest one's number."""
    return max((r["cwl_round_count"] or r["cwl_round"] or 0 for r in rounds), default=0)


def cwl_is_over(rounds: Sequence[Mapping[str, Any]], now: datetime) -> bool:
    """Whether a CWL must be over by now, going by the newest of the clan's stored ``rounds`` of it."""
    newest = max(rounds, key=lambda r: r["cwl_round"] or 0, default=None)
    if newest is None or not newest["end_time"]:
        return False
    left = cwl_round_count(rounds) - (newest["cwl_round"] or 0)
    return datetime.fromisoformat(newest["end_time"]) + left * CWL_ROUND_EVERY <= now


def cwl_rounds_begun(rounds: Sequence[Mapping[str, Any]], now: datetime) -> int:
    """How many rounds of a CWL must have reached their battle day by now, going by the newest of the
    clan's stored ``rounds`` of it that has: the next one's begins as that one's ends. It counts an
    hour later, as the bot needs some minutes to see it."""
    fought = [r for r in rounds if r["state"] != "preparation"]
    newest = max(fought, key=lambda r: r["cwl_round"] or 0, default=None)
    if newest is None:
        return 0
    begun = newest["cwl_round"] or 0
    if newest["end_time"]:
        since = now - datetime.fromisoformat(newest["end_time"])
        begun += max(0, (since + timedelta(days=1)) // CWL_ROUND_EVERY)
    return min(begun, cwl_round_count(rounds))


def recorded_rounds(
    rounds: Sequence[Mapping[str, Any]], *, over: bool, total: int | None = None
) -> tuple[list[int], list[int]]:
    """(stored, missing): the numbers of a CWL's rounds that have reached their battle day, going by the
    clan's stored rows of it: up to the newest one, or all ``total`` (else :func:`cwl_round_count`) once
    the CWL is ``over``. The missing ones were fought before the clan was added, or while the bot was
    away."""
    stored = {r["cwl_round"] for r in rounds if r["cwl_round"] and r["state"] != "preparation"}
    fought = max(stored, default=0)
    if stored and over:
        fought = max(fought, total or cwl_round_count(rounds))
    return sorted(stored), [n for n in range(1, fought + 1) if n not in stored]


async def record_season_league(db: Database, clan_tag: str, season: str, league: str) -> None:
    """Remember the league a clan plays a CWL season ("YYYY-MM") in; the first one recorded wins."""
    await db.execute(
        "INSERT OR IGNORE INTO cwl_season_leagues (clan_tag, season, league, recorded_at) "
        "VALUES (?, ?, ?, ?)",
        (clan_tag, season, league, datetime.now(UTC).isoformat()),
    )


async def season_league(db: Database, clan_tag: str, season: str) -> str | None:
    """The league recorded for the clan's CWL season, or None."""
    row = await db.fetchone(
        "SELECT league FROM cwl_season_leagues WHERE clan_tag = ? AND season = ?", (clan_tag, season)
    )
    return row["league"] if row else None


async def mark_round_post(
    db: Database, clan_tag: str, season: str, round_no: int, kind: str, *, since: datetime
) -> bool:
    """Record that a CWL round's post of this kind went out; True only the first time. A mark from
    before ``since`` is that of the month's CWL before this one."""
    added = await db.execute_rowcount(
        "INSERT INTO cwl_round_posts (clan_tag, season, round_no, kind, posted_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (clan_tag, season, round_no, kind) DO UPDATE SET posted_at = excluded.posted_at "
        "WHERE posted_at < ?",
        (clan_tag, season, round_no, kind, datetime.now(UTC).isoformat(), since.isoformat()),
    )
    return added > 0


async def mark_lineup_told(
    db: Database, clan_tag: str, season: str, round_no: int, tags: Iterable[str], *, since: datetime
) -> bool:
    """Record that a post showed this lineup of a CWL round; True only the first time."""
    lineup = zlib.crc32(" ".join(sorted(tags)).encode())
    return await mark_round_post(db, clan_tag, season, round_no, f"lineup {lineup:08x}", since=since)


async def round_lineup(
    db: Database, clan_tag: str, season: str, round_no: int, *, since: datetime
) -> list[tuple[str, str, int | None]] | None:
    """Our members of a stored CWL round (tag, name, Town Hall) in map order; None when the round
    isn't stored or has no members. One from before ``since`` is a round of the month's CWL before
    this one."""
    war = await db.fetchone(
        "SELECT id FROM wars WHERE clan_tag = ? AND war_type = 'cwl' AND cwl_season = ? AND cwl_round = ? "
        "AND preparation_start >= ? ORDER BY preparation_start DESC LIMIT 1",
        (clan_tag, season, round_no, since.isoformat()),
    )
    if war is None:
        return None
    members = await war_members(db, war["id"], opponent=False)
    return [(m["player_tag"], m["name"], m["town_hall"]) for m in members] or None


STORED_WAR_RECENT = timedelta(days=1)


def recent_war(war: Mapping[str, Any], now: datetime | None = None) -> bool:
    """Whether a stored war is still on, or ended within a day: what a page may show as the
    clan's current war while the API is down."""
    end = _stored_time(war.get("end_time"))
    return end is None or end > (now or datetime.now(UTC)) - STORED_WAR_RECENT


def by_the_clock(war: Mapping[str, Any]) -> dict[str, Any]:
    """A stored war, as over once its end has passed, also while the bot hasn't noted that yet: after an end
    it didn't see, it waits up to an hour for the war log. Until then it counts as :func:`end_unseen`."""
    end = _stored_time(war.get("end_time"))
    over = end is not None and end <= datetime.now(UTC)
    return {**war, "state": "warEnded"} if over else dict(war)


def _stored_time(raw: str | None) -> datetime | None:
    try:
        when = datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None
    return when if when is None or when.tzinfo else when.replace(tzinfo=UTC)


async def stored_war_object(db: Database, war: Mapping[str, Any]) -> SimpleNamespace:
    """A stored war shaped like coc.py's ClanWar, as the war pages read it: both clans with their
    lineups, the attacks, the state and timers. For showing the war while the API is down.
    ``all_seen``: False for an ended war with attacks of ours the bot may not have seen;
    ``end_unseen``: see :func:`end_unseen` (its attack counts are None then)."""
    members = await db.fetchall(
        "SELECT * FROM war_members WHERE war_id = ? ORDER BY map_position", (war["id"],)
    )
    made = await db.fetchall("SELECT * FROM war_attacks WHERE war_id = ? ORDER BY attack_order", (war["id"],))
    attacks = [
        SimpleNamespace(
            attacker_tag=a["attacker_tag"],
            defender_tag=a["defender_tag"],
            stars=a["stars"],
            destruction=a["destruction"],
            order=a["attack_order"],
            duration=a["duration"],
            is_fresh_attack=bool(a["is_fresh"]),
            is_opponent=bool(a["is_opponent"]),
        )
        for a in made
    ]

    def side(opponent: bool) -> SimpleNamespace:
        prefix = "opponent" if opponent else "clan"
        badge = war.get(f"{prefix}_badge_url")
        tag = war.get("opponent_tag") if opponent else war["clan_tag"]
        seen = [a for a in attacks if a.is_opponent == opponent]
        counted = None if end_unseen(war) else war.get(f"{prefix}_attacks", 0)  # or the war log didn't say
        return SimpleNamespace(
            tag=tag,
            name=war.get(f"{prefix}_name") or tag or "?",
            badge=SimpleNamespace(url=badge) if badge else None,
            stars=war.get(f"{prefix}_stars") or 0,
            destruction=war.get(f"{prefix}_destruction") or 0.0,
            attacks_used=None if counted is None else max(counted, len(seen)),
            attacks=seen,
            members=[
                SimpleNamespace(
                    tag=m["player_tag"],
                    name=m["name"],
                    town_hall=m["town_hall"],
                    map_position=m["map_position"],
                )
                for m in members
                if bool(m["is_opponent"]) == opponent
            ],
        )

    ours = side(False)
    return SimpleNamespace(
        state=war["state"],
        clan=ours,
        opponent=side(True),
        team_size=war.get("team_size") or len(ours.members),
        attacks_per_member=war.get("attacks_per_member"),
        is_cwl=war.get("war_type") == "cwl",
        type=war.get("war_type"),
        war_tag=war.get("war_tag"),
        cwl_round=war.get("cwl_round"),
        preparation_start_time=_stored_time(war.get("preparation_start")),
        start_time=_stored_time(war.get("start_time")),
        end_time=_stored_time(war.get("end_time")),
        attacks=attacks,
        stored=True,
        end_unseen=end_unseen(war),
        all_seen=war["state"] != "warEnded"
        or (war.get("result") is not None and ours.attacks_used == len(ours.attacks)),
    )


async def stored_war(db: Database, war_id: int) -> dict | None:
    """A stored war with ``all_seen`` (1 when the bot saw every attack of ours, so an unused one
    was really missed)."""
    row = await db.fetchone(
        f"SELECT w.*, CASE WHEN {ALL_ATTACKS_SEEN} THEN 1 ELSE 0 END AS all_seen FROM wars w WHERE w.id = ?",
        (war_id,),
    )
    return dict(row) if row else None


def stored_war_start(war: Mapping[str, Any]) -> int | None:
    """When a stored war's preparation day began, in seconds: what tells a clan's wars apart."""
    start = _stored_time(war.get("preparation_start"))
    return int(start.timestamp()) if start else None


async def war_begun_at(db: Database, clan_tag: str, start: int) -> dict | None:
    """The clan's stored war with this start (:func:`stored_war_start`)."""
    row = await db.fetchone(
        "SELECT * FROM wars WHERE clan_tag = ? AND preparation_start = ?",
        (clan_tag, datetime.fromtimestamp(start, UTC).isoformat()),
    )
    return dict(row) if row else None


async def last_ended_war(db: Database, clan_tag: str) -> dict | None:
    """The clan's latest stored war that has ended (any type)."""
    row = await db.fetchone(
        "SELECT * FROM wars WHERE clan_tag = ? AND state = 'warEnded' "
        "ORDER BY preparation_start DESC LIMIT 1",
        (clan_tag,),
    )
    return dict(row) if row else None


async def recent_wars(db: Database, clan_tags: Sequence[str], limit: int = 25) -> list[dict]:
    """The clans' stored wars, newest first (any state)."""
    if not clan_tags:
        return []
    q = ",".join("?" * len(clan_tags))
    rows = await db.fetchall(
        f"SELECT * FROM wars WHERE clan_tag IN ({q}) ORDER BY preparation_start DESC LIMIT ?",
        (*clan_tags, limit),
    )
    return [dict(r) for r in rows]


async def cwl_season_rounds(db: Database, clan_tags: Sequence[str], season: str) -> dict[str, list[dict]]:
    """The clans' stored rounds of a CWL season ("YYYY-MM"): round number, how many that CWL has, state,
    result and end."""
    if not clan_tags:
        return {}
    q = ",".join("?" * len(clan_tags))
    rows = await db.fetchall(
        "SELECT clan_tag, cwl_round, cwl_round_count, state, result, end_time FROM wars "
        f"WHERE war_type = 'cwl' AND cwl_season = ? AND clan_tag IN ({q}) ORDER BY cwl_round",
        (season, *clan_tags),
    )
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["clan_tag"], []).append(dict(r))
    return out


async def missed_attacks(db: Database, war_id: int) -> list[dict]:
    """Our members with unused attacks in a war: dicts with player_tag, name, used, allowed. Empty
    when the bot didn't see all of the war's attacks."""
    war = await db.fetchone(
        f"SELECT attacks_per_member, war_type FROM wars w WHERE w.id = ? AND {ALL_ATTACKS_SEEN}", (war_id,)
    )
    if war is None:
        return []
    allowed = attacks_per(dict(war))
    rows = await db.fetchall(
        "SELECT m.player_tag, m.name, m.map_position, m.town_hall, "
        "(SELECT COUNT(*) FROM war_attacks a WHERE a.war_id = m.war_id "
        " AND a.attacker_tag = m.player_tag) AS used "
        "FROM war_members m WHERE m.war_id = ? AND m.is_opponent = 0 ORDER BY m.map_position",
        (war_id,),
    )
    return [{**dict(r), "allowed": allowed} for r in rows if r["used"] < allowed]


async def outside_clan(
    db: Database,
    clan_tag: str,
    player_tags: Sequence[str],
    ended: str | None = None,
    *,
    unseen: bool = False,
) -> set[str]:
    """Which of a war's players weren't in the clan. Without an end: those in another clan, or in
    none, now. When it ``ended``: those whose last join or leave of this clan by then was a leave,
    if the bot still saw them outside it around the end (people also come back while it's down, or
    while no server follows the clan). With ``unseen`` also those without either by then: they may
    have left before it first read the clan. Nobody for a clan the bot doesn't follow: what it has
    on its members is old or missing."""
    if not player_tags or clan_tag not in await db.all_clan_tags():
        return set()
    marks = ",".join("?" * len(player_tags))
    end = _stored_time(ended)
    if end is None:
        rows = await db.fetchall(
            f"SELECT player_tag FROM players WHERE player_tag IN ({marks}) AND clan_tag IS NOT ?",
            (*player_tags, clan_tag),
        )
        return {r["player_tag"] for r in rows}

    # Of this clan only: when someone moves between two followed clans, the join is often noted
    # before the leave.
    rows = await db.fetchall(
        "SELECT player_tag, kind, occurred_at, last_read FROM clan_membership_events "
        f"WHERE clan_tag = ? AND player_tag IN ({marks}) ORDER BY id",
        (clan_tag, *player_tags),
    )
    left: set[str] = set(player_tags) if unseen else set()
    since: dict[str, Any] = {}  # each player's first record after the end
    for r in rows:
        if _stored_time(r["occurred_at"]) > end:
            since.setdefault(r["player_tag"], r)
        elif r["kind"] == "leave":
            left.add(r["player_tag"])
        else:
            left.discard(r["player_tag"])
    rows = await db.fetchall(
        f"SELECT player_tag FROM players WHERE player_tag IN ({marks}) AND clan_tag = ?",
        (*player_tags, clan_tag),
    )
    members = {r["player_tag"] for r in rows}
    read_at = _stored_time(await db.fetchval("SELECT updated_at FROM clans WHERE clan_tag = ?", (clan_tag,)))

    def last_seen_outside(tag: str) -> datetime | None:
        """The last read of the clan that didn't list them (None: they came back unseen)."""
        record = since.get(tag)
        if record is None:
            return None if tag in members else read_at
        if record["kind"] == "leave":
            return None
        return _stored_time(record["last_read"]) or end  # older joins don't tell: taken as seen

    return {t for t in left if (seen := last_seen_outside(t)) and seen >= end - LONG_GAP}


async def _attack_rows(
    db: Database,
    *,
    clan_tags: Sequence[str] | None = None,
    attacker_tags: Sequence[str] | None = None,
    defender_tags: Sequence[str] | None = None,
    opponent: bool,
    since: datetime | None = None,
    until: datetime | None = None,
    war_type: str | None = None,
    town_hall: int | None = None,
) -> list[dict]:
    sql = (
        "SELECT a.*, w.clan_tag, w.war_type, w.cwl_season, w.cwl_round, w.preparation_start, "
        "w.start_time, w.opponent_name FROM war_attacks a JOIN wars w ON w.id = a.war_id "
        "WHERE a.is_opponent = ?"
    )
    params: list[Any] = [int(opponent)]
    for col, values in (
        ("w.clan_tag", clan_tags),
        ("a.attacker_tag", attacker_tags),
        ("a.defender_tag", defender_tags),
    ):
        if values is not None:
            if not values:
                return []
            sql += f" AND {col} IN ({','.join('?' * len(values))})"
            params += list(values)
    if since:
        sql += " AND w.preparation_start >= ?"
        params.append(since.isoformat())
    if until:
        sql += " AND w.preparation_start < ?"
        params.append(until.isoformat())
    clause, extra = type_clause(war_type)
    sql += clause
    params += extra
    if town_hall:
        sql += " AND " + ("a.defender_th" if opponent else "a.attacker_th") + " = ?"
        params.append(town_hall)
    return [dict(r) for r in await db.fetchall(sql + " ORDER BY w.preparation_start, a.attack_order", params)]


async def _missed_rows(
    db: Database,
    *,
    clan_tags: Sequence[str] | None = None,
    player_tags: Sequence[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    war_type: str | None = None,
    town_hall: int | None = None,
) -> list[dict]:
    """Our members in ended wars, oldest first, a row per war: player_tag, the Town Hall they were in
    its lineup with, and their missed attacks."""
    sql = (
        f"SELECT m.player_tag, m.town_hall, {ATTACKS_PER_SQL} AS allowed, "
        "(SELECT COUNT(*) FROM war_attacks a WHERE a.war_id = w.id "
        " AND a.attacker_tag = m.player_tag) AS used "
        "FROM war_members m JOIN wars w ON w.id = m.war_id "
        f"WHERE m.is_opponent = 0 AND w.state = 'warEnded' AND {ALL_ATTACKS_SEEN}"
    )
    params: list[Any] = []
    for col, values in (("w.clan_tag", clan_tags), ("m.player_tag", player_tags)):
        if values is not None:
            if not values:
                return []
            sql += f" AND {col} IN ({','.join('?' * len(values))})"
            params += list(values)
    if since:
        sql += " AND w.preparation_start >= ?"
        params.append(since.isoformat())
    if until:
        sql += " AND w.preparation_start < ?"
        params.append(until.isoformat())
    clause, extra = type_clause(war_type)
    sql += clause
    params += extra
    if town_hall:
        sql += " AND m.town_hall = ?"
        params.append(town_hall)
    rows = await db.fetchall(sql + " ORDER BY w.preparation_start", params)
    return [
        {
            "player_tag": r["player_tag"],
            "town_hall": r["town_hall"],
            "missed": max(0, r["allowed"] - r["used"]),
        }
        for r in rows
    ]


async def _missed_counts(db: Database, **where: Any) -> dict[str, int]:
    """player_tag -> missed attacks across ended wars (filters as :func:`_missed_rows`)."""
    out: dict[str, int] = defaultdict(int)
    for r in await _missed_rows(db, **where):
        out[r["player_tag"]] += r["missed"]
    return dict(out)


async def player_names(db: Database, tags: Iterable[str]) -> dict[str, str]:
    tags = list(tags)
    if not tags:
        return {}
    rows = await db.fetchall(
        f"SELECT player_tag, name FROM players WHERE player_tag IN ({','.join('?' * len(tags))})", tags
    )
    names = {r["player_tag"]: r["name"] for r in rows}
    missing = [t for t in tags if t not in names]
    if missing:
        rows = await db.fetchall(
            "SELECT player_tag, name FROM war_members WHERE player_tag IN "
            f"({','.join('?' * len(missing))}) GROUP BY player_tag",
            missing,
        )
        names.update({r["player_tag"]: r["name"] for r in rows})
    return names


async def count_wars(
    db: Database,
    clan_tags: Sequence[str],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    war_type: str | None = None,
) -> int:
    """Wars our clans fought (battle day started) in the period, for stats footers."""
    if not clan_tags:
        return 0
    sql = (
        f"SELECT COUNT(*) FROM wars w WHERE {WAR_FOUGHT} AND w.clan_tag IN ({','.join('?' * len(clan_tags))})"
    )
    params: list[Any] = list(clan_tags)
    if since:
        sql += " AND w.preparation_start >= ?"
        params.append(since.isoformat())
    if until:
        sql += " AND w.preparation_start < ?"
        params.append(until.isoformat())
    clause, extra = type_clause(war_type)
    return await db.fetchval(sql + clause, params + extra, 0)


async def attack_leaderboard(
    db: Database,
    clan_tags: Sequence[str],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    war_type: str | None = None,
    town_hall: int | None = None,
) -> list[tuple[str, AttackSummary]]:
    """Per-player summaries for our clans' attacks, best triple rate first; members of a lineup who
    never attacked come last. ``town_hall``: the attacks made, and missed, at that Town Hall."""
    rows = await _attack_rows(
        db,
        clan_tags=clan_tags,
        opponent=False,
        since=since,
        until=until,
        war_type=war_type,
        town_hall=town_hall,
    )
    by_player: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_player[r["attacker_tag"]].append(r)
    missed: dict[str, int] = defaultdict(int)
    halls: dict[str, int | None] = {}
    for r in await _missed_rows(
        db, clan_tags=clan_tags, since=since, until=until, war_type=war_type, town_hall=town_hall
    ):
        missed[r["player_tag"]] += r["missed"]
        halls[r["player_tag"]] = r["town_hall"]
    out = []
    for tag in sorted({*by_player, *(t for t, n in missed.items() if n)}):
        s = summarize_attacks(by_player.get(tag, []), missed.get(tag, 0))
        s.town_hall = s.town_hall or halls.get(tag)  # never attacked: from their latest lineup
        out.append((tag, s))
    return sorted(out, key=lambda x: (-x[1].triple_rate, -x[1].attacks, x[1].missed))


async def defense_leaderboard(
    db: Database,
    clan_tags: Sequence[str],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    war_type: str | None = None,
    town_hall: int | None = None,
) -> list[tuple[str, DefenseSummary]]:
    """Per-defender summaries for our members (attacks made by opponents), best hold first."""
    rows = await _attack_rows(
        db,
        clan_tags=clan_tags,
        opponent=True,
        since=since,
        until=until,
        war_type=war_type,
        town_hall=town_hall,
    )
    by_player: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_player[r["defender_tag"]].append(r)
    out = [(t, summarize_defenses(rs)) for t, rs in sorted(by_player.items())]
    return sorted(out, key=lambda x: (-x[1].hold_rate, -x[1].defenses))


@dataclass
class PlayerWarHistory:
    wars: int
    offense: AttackSummary
    defense: DefenseSummary
    recent: list[dict]  # the attacks of the latest wars, newest first
    # When the first war on record began (its preparation): one of the kind that's counted, else any.
    first: datetime | None = None


async def player_war_history(
    db: Database,
    player_tags: Sequence[str],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    war_type: str | None = None,
    recent_limit: int = 10,
) -> PlayerWarHistory:
    attacks = await _attack_rows(
        db, attacker_tags=player_tags, opponent=False, since=since, until=until, war_type=war_type
    )
    defenses = await _attack_rows(
        db, defender_tags=player_tags, opponent=True, since=since, until=until, war_type=war_type
    )
    missed = await _missed_counts(db, player_tags=player_tags, since=since, until=until, war_type=war_type)
    sql = (
        "SELECT COUNT(DISTINCT m.war_id) FROM war_members m JOIN wars w ON w.id = m.war_id "
        f"WHERE {WAR_FOUGHT} AND m.is_opponent = 0 AND m.player_tag IN ({','.join('?' * len(player_tags))})"
    )
    params: list[Any] = list(player_tags)
    if since:
        sql += " AND w.preparation_start >= ?"
        params.append(since.isoformat())
    if until:
        sql += " AND w.preparation_start < ?"
        params.append(until.isoformat())
    clause, extra = type_clause(war_type)
    wars = await db.fetchval(sql + clause, params + extra, 0) if player_tags else 0
    earliest = (
        "SELECT MIN(w.preparation_start) FROM war_members m JOIN wars w ON w.id = m.war_id "
        f"WHERE {WAR_FOUGHT} AND m.is_opponent = 0 AND m.player_tag IN ({','.join('?' * len(player_tags))})"
    )
    first = await db.fetchval(earliest + clause, [*player_tags, *extra])
    if not first:
        first = await db.fetchval(earliest, list(player_tags))
    # Whole wars: with only one of its two attacks, the other would look like a missed one.
    latest = {a["war_id"] for a in attacks[-recent_limit:]}
    return PlayerWarHistory(
        wars=wars,
        offense=summarize_attacks(attacks, sum(missed.values())),
        defense=summarize_defenses(defenses),
        recent=[a for a in reversed(attacks) if a["war_id"] in latest],
        first=_stored_time(first),
    )


# ------------------------------------------------------------------ CWL queries


async def cwl_wars(db: Database, clan_tag: str, season: str) -> list[dict]:
    rows = await db.fetchall(
        "SELECT * FROM wars WHERE clan_tag = ? AND war_type = 'cwl' AND cwl_season = ? "
        "ORDER BY preparation_start",
        (clan_tag, season),
    )
    return [dict(r) for r in rows]


@dataclass
class RoundInBattle:
    """The clan's CWL round on its battle day: its number, when it ends (ISO, or None) and our
    members with an attack left (as :func:`remaining_attacks`)."""

    round_no: int
    end_time: str | None
    left: list[tuple[dict, int]]


async def cwl_round_in_battle(
    db: Database, clan_tag: str, season: str, now: datetime | None = None
) -> RoundInBattle | None:
    """The clan's round on its battle day in this CWL season, as the collector last saw it: the
    newest one stored as on that hasn't passed its end. None when there's none, or no lineup
    was stored for it (it would read as everyone having attacked). Players are numbered by
    their place in the lineup (1, 2, 3…), as the war pages number them."""
    now = now or datetime.now(UTC)
    rows = await db.fetchall(
        "SELECT * FROM wars WHERE clan_tag = ? AND war_type = 'cwl' AND cwl_season = ? AND state = 'inWar' "
        "ORDER BY preparation_start DESC",
        (clan_tag, season),
    )
    for w in rows:
        end = w["end_time"]
        if end:
            when = datetime.fromisoformat(end)
            if (when if when.tzinfo else when.replace(tzinfo=UTC)) <= now:
                continue  # stored as on, but over: the collector hasn't caught its end yet
        lineup = await war_members(db, w["id"], opponent=False)
        if not lineup:
            return None
        members = [
            {"tag": m["player_tag"], "name": m["name"], "map_position": i, "town_hall": m["town_hall"]}
            for i, m in enumerate(lineup, 1)
        ]
        attacks = [
            {"attacker_tag": a["attacker_tag"]}
            for a in await war_attacks(db, w["id"])
            if not a["is_opponent"]
        ]
        left = remaining_attacks(members, attacks, w["attacks_per_member"] or 1)
        return RoundInBattle(w["cwl_round"] or 0, end, left)
    return None


async def cwl_seasons(db: Database, clan_tags: Sequence[str] | None = None) -> list[str]:
    """Seasons ("YYYY-MM") with a stored CWL round that has reached its battle day, newest first:
    of these clans, else of any. The first is the clans' latest CWL, the second the one before."""
    sql = (
        "SELECT DISTINCT cwl_season FROM wars "
        "WHERE war_type = 'cwl' AND cwl_season IS NOT NULL AND state != 'preparation'"
    )
    params: list[str] = []
    if clan_tags is not None:
        if not clan_tags:
            return []
        sql += f" AND clan_tag IN ({', '.join('?' * len(clan_tags))})"
        params = list(clan_tags)
    rows = await db.fetchall(sql + " ORDER BY cwl_season DESC", params)
    return [r["cwl_season"] for r in rows]


@dataclass
class CWLMemberStats:
    tag: str
    name: str
    town_hall: int | None = None
    rounds: int = 0  # rounds in the lineup (battle day started)
    attacks: int = 0
    missed: int = 0
    stars: int = 0
    new_stars: int = 0
    destruction: float = 0.0
    triples: int = 0
    defenses: int = 0
    stars_allowed: int = 0

    @property
    def avg_destruction(self) -> float:
        return self.destruction / self.attacks if self.attacks else 0.0


async def cwl_member_stats(db: Database, clan_tag: str, season: str) -> list[CWLMemberStats]:
    """Season stats per member across the clan's CWL wars, by stars then destruction."""
    wars = [w for w in await cwl_wars(db, clan_tag, season) if w["state"] != "preparation"]
    all_seen = {
        r["id"]
        for r in await db.fetchall(
            f"SELECT w.id FROM wars w WHERE w.clan_tag = ? AND w.cwl_season = ? AND {ALL_ATTACKS_SEEN}",
            (clan_tag, season),
        )
    }
    stats: dict[str, CWLMemberStats] = {}
    for w in wars:
        members = await war_members(db, w["id"], opponent=False)
        attacks = await war_attacks(db, w["id"])
        for m in members:
            s = stats.setdefault(m["player_tag"], CWLMemberStats(m["player_tag"], m["name"]))
            s.name, s.town_hall = m["name"], m["town_hall"]
            s.rounds += 1
            made = [a for a in attacks if a["attacker_tag"] == m["player_tag"] and not a["is_opponent"]]
            for a in made:
                s.attacks += 1
                s.stars += a["stars"]
                s.new_stars += a["new_stars"]
                s.destruction += a["destruction"]
                s.triples += a["stars"] == 3
            if w["state"] == "warEnded" and w["id"] in all_seen and not made:
                s.missed += 1
            for a in attacks:
                if a["is_opponent"] and a["defender_tag"] == m["player_tag"]:
                    s.defenses += 1
                    s.stars_allowed += a["stars"]
    return sorted(stats.values(), key=lambda s: (-s.stars, -s.destruction, s.missed))


async def player_cwl_history(
    db: Database, player_tags: Sequence[str], season: str | None = None
) -> list[dict]:
    """One row per CWL war the player was in (from its battle day on), newest first: season, round,
    clan name, opponent, the attack (with ``target_pos``, the enemy base's map position), how often
    their base was attacked and the stars those attacks scored (as :func:`cwl_member_stats` counts
    them), and ``all_seen`` (1 when the bot saw every attack of ours, so a missing one was really
    missed)."""
    if not player_tags:
        return []
    q = ",".join("?" * len(player_tags))
    sql = (
        "SELECT w.id AS war_id, w.cwl_season, w.cwl_round, w.opponent_name, w.state, w.clan_tag, "
        f"CASE WHEN {ALL_ATTACKS_SEEN} THEN 1 ELSE 0 END AS all_seen, "
        "c.name AS clan_name, m.player_tag, m.name, m.town_hall, m.map_position FROM war_members m "
        "JOIN wars w ON w.id = m.war_id LEFT JOIN clans c ON c.clan_tag = w.clan_tag "
        "WHERE w.war_type = 'cwl' AND w.state != 'preparation' AND m.is_opponent = 0 "
        f"AND m.player_tag IN ({q})"
    )
    params: list[Any] = list(player_tags)
    if season:
        sql += " AND w.cwl_season = ?"
        params.append(season)
    out = []
    for r in await db.fetchall(sql + " ORDER BY w.preparation_start DESC", params):
        att = await db.fetchone(
            "SELECT a.*, COALESCE(a.defender_pos, (SELECT d.map_position FROM war_members d "
            " WHERE d.war_id = a.war_id AND d.player_tag = a.defender_tag)) AS target_pos "
            "FROM war_attacks a WHERE a.war_id = ? AND a.attacker_tag = ? AND a.is_opponent = 0",
            (r["war_id"], r["player_tag"]),
        )
        against = await db.fetchone(
            "SELECT COUNT(*) AS defenses, COALESCE(SUM(stars), 0) AS stars_allowed FROM war_attacks "
            "WHERE war_id = ? AND defender_tag = ? AND is_opponent = 1",
            (r["war_id"], r["player_tag"]),
        )
        out.append({**dict(r), "attack": dict(att) if att else None, **dict(against)})
    return out


# ------------------------------------------------------------------ callers


async def set_caller(
    db: Database,
    guild_id: int,
    war_id: int,
    position: int,
    *,
    player_tag: str | None,
    user_id: int | None,
    note: str | None,
    assigned_by: int,
    replaces: dict | None = None,
) -> bool:
    """Store a claim, in the place of the one it ``replaces`` (from ``get_callers``; None: the base
    was free). False when the base has another claim by now, which stays."""
    old = [replaces[key] if replaces else None for key in ("player_tag", "user_id", "assigned_by")]
    stored = await db.execute_rowcount(
        "INSERT INTO war_calls (guild_id, war_id, position, player_tag, user_id, note, assigned_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (guild_id, war_id, position) DO UPDATE SET "
        "player_tag = excluded.player_tag, user_id = excluded.user_id, note = excluded.note, "
        "assigned_by = excluded.assigned_by, assigned_at = datetime('now') "
        "WHERE war_calls.player_tag IS ? AND war_calls.user_id IS ? AND war_calls.assigned_by = ?",
        (guild_id, war_id, position, player_tag, user_id, note, assigned_by, *old),
    )
    return stored > 0


async def clear_caller(db: Database, guild_id: int, war_id: int, position: int | None = None) -> int:
    if position is None:
        return await db.execute_rowcount(
            "DELETE FROM war_calls WHERE guild_id = ? AND war_id = ?", (guild_id, war_id)
        )
    return await db.execute_rowcount(
        "DELETE FROM war_calls WHERE guild_id = ? AND war_id = ? AND position = ?",
        (guild_id, war_id, position),
    )


async def get_callers(db: Database, guild_id: int, war_id: int) -> list[dict]:
    """This server's calls for a war. Other servers tracking the same clan have their own."""
    rows = await db.fetchall(
        "SELECT * FROM war_calls WHERE guild_id = ? AND war_id = ? ORDER BY position", (guild_id, war_id)
    )
    return [dict(r) for r in rows]


async def attacked_bases(db: Database, war_id: int) -> dict[str, list[int]]:
    """By player tag, the positions of the bases each one attacked in a war, one for every attack."""
    rows = await db.fetchall(
        "SELECT a.attacker_tag, d.map_position FROM war_attacks a LEFT JOIN war_members d "
        "ON d.war_id = a.war_id AND d.player_tag = a.defender_tag WHERE a.war_id = ?",
        (war_id,),
    )
    bases: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        bases[r["attacker_tag"]].append(r["map_position"])
    return bases


async def can_attack(db: Database, clan_tags: Sequence[str]) -> list[dict]:
    """Who has an attack left in these clans' current wars, on battle day or in preparation: tag, name
    and Town Hall, from the top of the map."""
    rows = await db.fetchall(
        "SELECT m.player_tag, m.name, m.town_hall FROM wars w "
        "JOIN war_members m ON m.war_id = w.id AND m.is_opponent = 0 "
        f"WHERE w.clan_tag IN ({','.join('?' * len(clan_tags))}) AND w.state IN ('preparation', 'inWar') "
        "AND NOT EXISTS (SELECT 1 FROM wars later WHERE later.clan_tag = w.clan_tag "
        "AND later.preparation_start > w.preparation_start) "
        "AND (SELECT COUNT(*) FROM war_attacks a WHERE a.war_id = w.id AND a.attacker_tag = m.player_tag) "
        f"< {ATTACKS_PER_SQL} ORDER BY m.map_position",
        list(clan_tags),
    )
    return [dict(r) for r in rows]


def claim_over(claim: Mapping[str, Any], attacked: Mapping[str, Sequence[int]], per: int) -> bool:
    """Whether a claim no longer holds its base: its account ``attacked`` it (nobody can attack the same
    base twice in a war), or has none of its ``per`` attacks left. A claim without an account stays: the
    bot can't tell whose attacks to look at."""
    made = attacked.get(claim["player_tag"], ())
    return claim["position"] in made or len(made) >= per
