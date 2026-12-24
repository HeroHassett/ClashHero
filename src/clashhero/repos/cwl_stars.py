"""CWL stars per season from the "War League Legend" achievement, which counts stars won in CWL in
any clan. The collector keeps the last value it read in each UTC month; a season's stars are that
month's mark minus the previous month's. A month without both marks isn't known, never guessed.
Neither is one whose previous mark was read before that month's CWL was over (the player left during
it): the rest of that CWL would be added to it."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from clashhero.db import Database

_CHUNK = 500


def _cwl_over(month: str) -> str:
    """The day by which a month's CWL is over in every clan, to compare ``read_at`` with."""
    return f"{month}-12"


def _previous_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}"


async def record(db: Database, player_tag: str, value: int, now: datetime) -> None:
    """Keep ``value`` as this player's mark for ``now``'s UTC month (the latest read wins). An
    unchanged mark is only written again by the first read after that month's CWL, so ``read_at``
    says whether the mark counts all of it."""
    month = now.strftime("%Y-%m")
    over = _cwl_over(month)
    await db.execute(
        "INSERT INTO cwl_star_marks (player_tag, month, value, read_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (player_tag, month) DO UPDATE SET value = excluded.value, read_at = excluded.read_at "
        "WHERE cwl_star_marks.value != excluded.value "
        "OR (cwl_star_marks.read_at < ? AND excluded.read_at >= ?)",
        (player_tag, month, int(value), now.isoformat(), over, over),
    )


async def season_stars(
    db: Database, tags: Iterable[str], months: Iterable[str]
) -> dict[str, list[tuple[str, int]]]:
    """{tag: [(month, stars), ...]} newest month first, for the months with both marks, the
    earlier one read after its CWL. Players with no known month are left out."""
    tags, months = list(dict.fromkeys(tags)), sorted(set(months), reverse=True)
    if not tags or not months:
        return {}
    wanted = sorted({*months, *(_previous_month(m) for m in months)})
    marks: dict[tuple[str, str], int] = {}
    starts: dict[tuple[str, str], int] = {}  # the marks the next month can count from
    for i in range(0, len(tags), _CHUNK):
        chunk = tags[i : i + _CHUNK]
        rows = await db.fetchall(
            f"SELECT player_tag, month, value, read_at FROM cwl_star_marks WHERE player_tag IN "
            f"({','.join('?' * len(chunk))}) AND month IN ({','.join('?' * len(wanted))})",
            (*chunk, *wanted),
        )
        for r in rows:
            key = (r["player_tag"], r["month"])
            marks[key] = r["value"]
            if r["read_at"] >= _cwl_over(r["month"]):
                starts[key] = r["value"]
    out: dict[str, list[tuple[str, int]]] = {}
    for tag in tags:
        seasons = [
            (m, max(0, marks[(tag, m)] - starts[(tag, _previous_month(m))]))
            for m in months
            if (tag, m) in marks and (tag, _previous_month(m)) in starts
        ]
        if seasons:
            out[tag] = seasons
    return out
