"""CWL stars per season from the "War League Legend" achievement, which counts stars won in CWL in
any clan. The collector keeps the last value it read in each UTC month; a season's stars are that
month's mark minus the previous month's. A month without both marks isn't known, never guessed."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from clashhero.db import Database

_CHUNK = 500


def _previous_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}"


async def record(db: Database, player_tag: str, value: int, now: datetime) -> None:
    """Keep ``value`` as this player's mark for ``now``'s UTC month (the latest read wins). An
    unchanged mark isn't written again, so ``read_at`` is when the current value was first read."""
    await db.execute(
        "INSERT INTO cwl_star_marks (player_tag, month, value, read_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (player_tag, month) DO UPDATE SET value = excluded.value, read_at = excluded.read_at "
        "WHERE cwl_star_marks.value != excluded.value",
        (player_tag, now.strftime("%Y-%m"), int(value), now.isoformat()),
    )


async def season_stars(
    db: Database, tags: Iterable[str], months: Iterable[str]
) -> dict[str, list[tuple[str, int]]]:
    """{tag: [(month, stars), ...]} newest month first, for the months with both marks. Players
    with no known month are left out."""
    tags, months = list(dict.fromkeys(tags)), sorted(set(months), reverse=True)
    if not tags or not months:
        return {}
    wanted = sorted({*months, *(_previous_month(m) for m in months)})
    marks: dict[tuple[str, str], int] = {}
    for i in range(0, len(tags), _CHUNK):
        chunk = tags[i : i + _CHUNK]
        rows = await db.fetchall(
            f"SELECT player_tag, month, value FROM cwl_star_marks WHERE player_tag IN "
            f"({','.join('?' * len(chunk))}) AND month IN ({','.join('?' * len(wanted))})",
            (*chunk, *wanted),
        )
        marks.update({(r["player_tag"], r["month"]): r["value"] for r in rows})
    out: dict[str, list[tuple[str, int]]] = {}
    for tag in tags:
        seasons = [
            (m, max(0, marks[(tag, m)] - marks[(tag, _previous_month(m))]))
            for m in months
            if (tag, m) in marks and (tag, _previous_month(m)) in marks
        ]
        if seasons:
            out[tag] = seasons
    return out
