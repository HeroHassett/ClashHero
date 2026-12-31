"""The single attacks of a Raid Weekend. The raid log lists them by district without a time or a common
order, so the bot keeps between which two of its reads each one was made (:func:`note`): that tells, as far
as anything can, what somebody did after they had left a district unfinished."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import astuple, dataclass
from datetime import datetime, timedelta
from typing import Any

from clashhero.db import Database


@dataclass(frozen=True)
class RaidAttack:
    enemy_tag: str
    district_id: int
    attack_no: int  # 1: the first one made on that district
    attacker_tag: str
    destruction: float  # the district's after it
    stars: int


def attack_rows(entry: Any) -> list[RaidAttack] | None:
    """The attacks that one entry of the raid log lists. None if some are missing, as the game sometimes
    leaves a district's out: they'd look later as if they had been made after this read."""
    districts = [(enemy.tag, d.id, list(d.attacks)) for enemy in _enemies(entry) for d in enemy.districts]
    if sum(len(made) for *_, made in districts) != entry.attack_count:
        return None
    # The lists don't say which end is the first attack, but a district's destruction only rises.
    rises = sum(made[-1].destruction - made[0].destruction for *_, made in districts if made)
    return [
        RaidAttack(enemy, district, n, a.attacker_tag, a.destruction, a.stars)
        for enemy, district, made in districts
        for n, a in enumerate(made if rises >= 0 else reversed(made), 1)
    ]


def _enemies(entry: Any) -> Sequence[Any]:
    return getattr(entry, "attack_log", None) or ()


async def note(
    db: Database,
    clan_tag: str,
    start_time: str,
    attacks: Sequence[RaidAttack],
    last_read: datetime | None,
    now: datetime,
) -> None:
    """Keep the attacks that a read of a clan's Raid Weekend shows for the first time (``attacks``: all it
    lists). ``last_read``: the read before that listed them all (None: not known)."""
    known = await db.fetchval(
        "SELECT COUNT(*) FROM raid_attacks WHERE clan_tag = ? AND start_time = ?", (clan_tag, start_time)
    )
    if known == len(attacks):
        return
    before = last_read.isoformat() if last_read else None
    await db.executemany(
        "INSERT OR IGNORE INTO raid_attacks (clan_tag, start_time, enemy_tag, district_id, attack_no, "
        "attacker_tag, destruction, stars, last_read, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(clan_tag, start_time, *astuple(attack), before, now.isoformat()) for attack in attacks],
    )


async def weekend_attacks(db: Database, clan_tag: str, start_time: str) -> list[dict]:
    """The attacks of one of the clan's Raid Weekends, each district's in the order they were made."""
    rows = await db.fetchall(
        "SELECT * FROM raid_attacks WHERE clan_tag = ? AND start_time = ? "
        "ORDER BY enemy_tag, district_id, attack_no",
        (clan_tag, start_time),
    )
    return [dict(r) for r in rows]


AN_ATTACK = timedelta(minutes=5)  # longer than one takes: whoever is at a base shows up within it

Left = tuple[str, str, int]  # (player, enemy, district)


def left_open(attacks: Sequence[Mapping[str, Any]]) -> tuple[list[Left], list[Left]]:
    """Who left a district unfinished and attacked elsewhere, in one weekend's stored attacks: those it's
    certain of, and those where the order of the attacks isn't known. Nobody counts whose district a
    teammate finished, took over or was at by then, or who had no attack left for it."""
    rows = [
        {**a, "seen": datetime.fromisoformat(a["seen_at"]), "read": _time(a["last_read"])}
        for a in sorted(attacks, key=lambda a: a["attack_no"])
    ]
    districts: dict[tuple[str, int], list[dict]] = defaultdict(list)
    by_player: dict[str, list[dict]] = defaultdict(list)
    for a in rows:
        districts[a["enemy_tag"], a["district_id"]].append(a)
        by_player[a["attacker_tag"]].append(a)
    proven: list[Left] = []
    unsure: list[Left] = []
    for place, made in districts.items():
        for player in dict.fromkeys(a["attacker_tag"] for a in made):
            last = next(a for a in reversed(made) if a["attacker_tag"] == player)
            if last["destruction"] >= 100:
                continue
            others = [a for a in by_player[player] if (a["enemy_tag"], a["district_id"]) != place]
            later = [a["seen"] for a in others if a["read"] and a["read"] >= last["seen"]]
            after = next((a for a in made if a["attack_no"] == last["attack_no"] + 1), None)
            if later and (after is None or (after["read"] and after["read"] >= min(later) + AN_ATTACK)):
                proven.append((player, *place))
            elif after and later and after["seen"] < min(later):
                continue  # a teammate was there first
            elif any(a["seen"] >= last["seen"] for a in others):
                unsure.append((player, *place))
    return proven, unsure


def _time(stored: str | None) -> datetime | None:
    return datetime.fromisoformat(stored) if stored else None
