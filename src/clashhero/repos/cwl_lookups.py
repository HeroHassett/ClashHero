"""CWL seasons of signups that the bot has no rounds of, as ``services/cwl_lookup.py`` found
them in a public archive. Kept apart from the bot's own wars, which always come first: a season with a
round of ours with the player never uses these."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from clashhero.db import Database

# A season nothing was found for is looked up again after this long: the archive may have it by then.
ASK_AGAIN_AFTER = timedelta(days=1)

# A round they were in the lineup of: (stars, destruction, their Town Hall, the one hit), or None when
# they missed their attack.
Round = tuple[int, float, int | None, int | None] | None


@dataclass(frozen=True)
class SeasonElsewhere:
    """A player's CWL season in another clan; without rounds when nothing was found."""

    player_tag: str
    season: str  # "2026-12"
    clan_tag: str | None = None
    clan_name: str | None = None
    league: str | None = None
    rounds: tuple[Round, ...] = ()

    def attacks(self) -> list[dict[str, Any]]:
        """Its attacks, as ``roster_scoring.build_histories`` takes them."""
        return [
            {
                "attacker_tag": self.player_tag,
                "war_type": "cwl",
                "cwl_season": self.season,
                "preparation_start": None,
                "league": self.league,
                "stars": r[0],
                "destruction": r[1],
                "attacker_th": r[2],
                "defender_th": r[3],
            }
            for r in self.rounds
            if r
        ]

    def participations(self) -> list[dict[str, Any]]:
        """Its rounds, as ``roster_scoring.build_histories`` takes them."""
        return [
            {
                "player_tag": self.player_tag,
                "war_type": "cwl",
                "cwl_season": self.season,
                "preparation_start": None,
                "attacks_per_member": 1,
                "used": int(bool(r)),
            }
            for r in self.rounds
        ]


async def gaps(
    db: Database, tags: Iterable[str], seasons: Sequence[str], now: datetime
) -> dict[str, set[str]]:
    """tag -> the seasons to look up: no round of ours with them, and nothing found (lately)."""
    wanted = {tag: set(seasons) for tag in tags}
    these = (json.dumps(sorted(wanted)), json.dumps(list(seasons)))
    known = await db.fetchall(
        "SELECT m.player_tag, w.cwl_season AS season FROM war_members m JOIN wars w ON w.id = m.war_id "
        "WHERE m.is_opponent = 0 AND w.war_type = 'cwl' "
        "AND m.player_tag IN (SELECT value FROM json_each(?)) "
        "AND w.cwl_season IN (SELECT value FROM json_each(?)) "
        "UNION SELECT player_tag, season FROM cwl_lookups "
        "WHERE player_tag IN (SELECT value FROM json_each(?)) AND season IN (SELECT value FROM json_each(?)) "
        "AND (rounds != '[]' OR looked_up_at > ?)",
        (*these, *these, (now - ASK_AGAIN_AFTER).isoformat()),
    )
    for r in known:
        wanted[r["player_tag"]].discard(r["season"])
    return {tag: missing for tag, missing in wanted.items() if missing}


async def save(db: Database, found: Iterable[SeasonElsewhere], now: datetime) -> None:
    await db.executemany(
        "INSERT OR REPLACE INTO cwl_lookups "
        "(player_tag, season, clan_tag, clan_name, league, rounds, looked_up_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (s.player_tag, s.season, s.clan_tag, s.clan_name, s.league, json.dumps(s.rounds), now.isoformat())
            for s in found
        ],
    )


async def seasons_elsewhere(db: Database, tags: Iterable[str]) -> list[SeasonElsewhere]:
    """What was found for these players, without the seasons the bot has a round of its own of."""
    rows = await db.fetchall(
        "SELECT l.* FROM cwl_lookups l WHERE l.rounds != '[]' "
        "AND l.player_tag IN (SELECT value FROM json_each(?)) "
        "AND NOT EXISTS (SELECT 1 FROM war_members m JOIN wars w ON w.id = m.war_id "
        "WHERE m.player_tag = l.player_tag AND m.is_opponent = 0 AND w.war_type = 'cwl' "
        "AND w.cwl_season = l.season)",
        (json.dumps(list(tags)),),
    )
    return [
        SeasonElsewhere(
            r["player_tag"],
            r["season"],
            r["clan_tag"],
            r["clan_name"],
            r["league"],
            tuple(tuple(x) if x else None for x in json.loads(r["rounds"])),
        )
        for r in rows
    ]
