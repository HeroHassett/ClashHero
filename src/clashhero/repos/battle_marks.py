"""Multiplayer attacks won in a season, from the "Conqueror" achievement, which counts a player's over
their lifetime. The collector keeps the first and the last count it read in each game season: the wins are
what it rose by between them, in any clan and also while nobody read the player. (The profile's own
``attackWins`` can't tell: the game leaves it at 0 for most players and counts only ranked wins in it.)"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from clashhero.db import Database
from clashhero.utils.seasons import game_season

_CHUNK = 500


@dataclass(frozen=True)
class Wins:
    won: int
    since: datetime  # the season's first read of the player: what they won before it isn't known


async def record(db: Database, player_tag: str, value: int, now: datetime) -> None:
    """Keep ``value`` as this player's latest count in ``now``'s season. Nothing is written unless it rose."""
    await db.execute(
        "INSERT INTO battle_marks (player_tag, season_id, first_count, first_at, last_count) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (player_tag, season_id) DO UPDATE "
        "SET last_count = excluded.last_count WHERE excluded.last_count > battle_marks.last_count",
        (player_tag, game_season(now).id, int(value), now.isoformat(), int(value)),
    )


async def season_wins(db: Database, tags: Iterable[str], season_id: str) -> dict[str, Wins]:
    """{tag: their wins that season}, without the players nobody read in it."""
    tags = list(dict.fromkeys(tags))
    out: dict[str, Wins] = {}
    for i in range(0, len(tags), _CHUNK):
        chunk = tags[i : i + _CHUNK]
        rows = await db.fetchall(
            "SELECT player_tag, first_count, first_at, last_count FROM battle_marks "
            f"WHERE season_id = ? AND player_tag IN ({','.join('?' * len(chunk))})",
            (season_id, *chunk),
        )
        for r in rows:
            won = r["last_count"] - r["first_count"]
            out[r["player_tag"]] = Wins(won, datetime.fromisoformat(r["first_at"]))
    return out
