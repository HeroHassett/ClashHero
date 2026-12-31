"""The single attacks of a Raid Weekend. The raid log lists them by district without a time or a common
order, so the bot keeps between which two of its reads each one was made (:func:`note`): that tells, as far
as anything can, what somebody did after they had left a district unfinished."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import astuple, dataclass
from datetime import datetime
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
