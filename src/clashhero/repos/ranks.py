"""Player ranks: the global top 200 and each country's top 200 (the only rankings the Clash API
publishes)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from clashhero.db.database import Database
from clashhero.utils.ranked import LEGEND_RESET_TROPHIES
from clashhero.utils.seasons import Window, legend_day_id, season_for_date

# A rank older than this is treated as unknown (the bot was down, or the API stopped answering).
MAX_RANK_AGE = timedelta(hours=2)


async def store_rankings(
    db: Database, items: Iterable[Mapping[str, Any]], legend_day: str, now: datetime
) -> int:
    """Replace the current ranking with ``items`` (the API's ``/locations/global/rankings/players``)
    and record each player's rank for ``legend_day``. Returns how many were stored."""
    rows = [
        (i["tag"], int(i["rank"]), int(i.get("trophies") or 0))
        for i in items
        if i.get("tag") and isinstance(i.get("rank"), int)
    ]
    if not rows:
        return 0
    fetched = now.isoformat()
    async with db.batch():
        await db.execute("DELETE FROM player_ranks")
        await db.executemany(
            "INSERT INTO player_ranks (player_tag, rank, trophies, fetched_at) VALUES (?, ?, ?, ?)",
            [(*r, fetched) for r in rows],
        )
        await db.executemany(
            "INSERT INTO legend_day_ranks (player_tag, legend_day, rank, trophies) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (player_tag, legend_day) DO UPDATE SET rank = excluded.rank, "
            "trophies = excluded.trophies",
            [(tag, legend_day, rank, trophies) for tag, rank, trophies in rows],
        )
        # Players who dropped out of the top 200 during the day no longer have a rank for it.
        placeholders = ",".join("?" * len(rows))
        await db.execute(
            f"DELETE FROM legend_day_ranks WHERE legend_day = ? AND player_tag NOT IN ({placeholders})",
            (legend_day, *(r[0] for r in rows)),
        )
    return len(rows)


def _from_last_season(legend_day: str, trophies: int) -> bool:
    """Whether a ranking on a season's first day is still the one from before the reset, which the game can
    give out for a while: nobody wins more than 8 times 40 on it, and the top 200 ends a season with more."""
    season = season_for_date(legend_day)
    return trophies > LEGEND_RESET_TROPHIES + 8 * 40 and season is not None and season.id == legend_day


async def current_rank(db: Database, tag: str, now: datetime | None = None) -> int | None:
    """The player's global rank from the latest fetch, if they're in the top 200 and it's fresh."""
    row = await db.fetchone(
        "SELECT rank, trophies, fetched_at FROM player_ranks WHERE player_tag = ?", (tag,)
    )
    if row is None:
        return None
    if now is not None and now - datetime.fromisoformat(row["fetched_at"]) > MAX_RANK_AGE:
        return None
    if now is not None and _from_last_season(legend_day_id(now), row["trophies"]):
        return None
    return row["rank"]


async def top_200_read_at(db: Database) -> str | None:
    """When the current ranking was read (ISO time)."""
    return await db.fetchval("SELECT MAX(fetched_at) FROM player_ranks")


# The rankings a day ended with, the best one last: the API's top 200 (the last fetch before the reset),
# ClashHero's own of all of Legend I, and for a season's last day the game's final one, whose id is the
# start of the season's last week.
_FINALS = (
    "(SELECT player_tag, date(substr(season_id, 4, 10), '+6 days') AS legend_day, rank, trophies "
    "FROM season_finishes)"
)
_EOD_RANKINGS = ("legend_day_ranks", "legend_day_full_ranks", _FINALS)


async def eod_rank(db: Database, tag: str, legend_day: str) -> int | None:
    """The player's global rank at the end of ``legend_day``, from the best ranking that has them."""
    return (await eod_ranks(db, tag, legend_day, legend_day)).get(legend_day)


async def eod_trophies(db: Database, tag: str, legend_day: str) -> int | None:
    """The player's trophies at the end of ``legend_day`` from the stored rankings, for players whose
    days ClashHero doesn't record itself; None when none has them."""
    return (await eod_trophies_by_day(db, tag, legend_day, legend_day)).get(legend_day)


async def eod_ranks(db: Database, tag: str, first_day: str, last_day: str) -> dict[str, int]:
    """The player's end-of-day global rank for each legend day from ``first_day`` to ``last_day``
    that has one."""
    return await _by_day(db, "rank", tag, first_day, last_day)


async def eod_trophies_by_day(db: Database, tag: str, first_day: str, last_day: str) -> dict[str, int]:
    """The player's trophies at the end of each of those days, from the same rankings: also of the days
    before ClashHero followed them, and after they left the linked clans."""
    return await _by_day(db, "trophies", tag, first_day, last_day)


async def _by_day(db: Database, column: str, tag: str, first_day: str, last_day: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for ranking in _EOD_RANKINGS:
        rows = await db.fetchall(
            f"SELECT legend_day, rank, trophies FROM {ranking} WHERE player_tag = ? "
            f"AND legend_day BETWEEN ? AND ? AND {column} > 0",  # rank 0: hasn't played
            (tag, first_day, last_day),
        )
        known = [r for r in rows if not _from_last_season(r["legend_day"], r["trophies"])]
        out.update({r["legend_day"]: r[column] for r in known})
    return out


async def final_trophies(db: Database, tag: str) -> dict[str, int]:
    """The player's trophies in the game's final rankings, by each season's last legend day."""
    rows = await db.fetchall(f"SELECT legend_day, trophies FROM {_FINALS} WHERE player_tag = ?", (tag,))
    return {r["legend_day"]: r["trophies"] for r in rows}


# ------------------------------------------------------------------ country leaderboards

# Country rankings are fetched every few hours; older than this counts as unknown.
MAX_COUNTRY_RANK_AGE = timedelta(hours=8)


@dataclass(frozen=True)
class CountryRank:
    rank: int
    country_code: str  # ISO 3166-1 alpha-2, e.g. "US"
    country_name: str


@dataclass(frozen=True)
class Country:
    """A player's country, as last seen in a country's top 200 (kept after they drop out)."""

    country_code: str  # ISO 3166-1 alpha-2, e.g. "US"
    country_name: str


async def store_country_rankings(
    db: Database, location: Mapping[str, Any], items: Iterable[Mapping[str, Any]], now: datetime
) -> int:
    """Replace one country's top 200 (``/locations/{id}/rankings/players``), and remember each
    player's country (player_country) for when they drop out of it. ``location`` is its entry from
    ``/locations`` (id, name, countryCode). Returns how many players were stored."""
    code, name, loc_id = location.get("countryCode"), location.get("name"), location.get("id")
    if not code or not name or not isinstance(loc_id, int):
        return 0
    rows = [
        (
            i["tag"],
            loc_id,
            code,
            name,
            int(i["rank"]),
            int(i.get("trophies") or 0),
            now.isoformat(),
            (i.get("leagueTier") or {}).get("name"),
        )
        for i in items
        if i.get("tag") and isinstance(i.get("rank"), int)
    ]
    if not rows:
        return 0
    async with db.batch():
        await db.execute("DELETE FROM player_country_ranks WHERE location_id = ?", (loc_id,))
        await db.executemany(
            "INSERT INTO player_country_ranks (player_tag, location_id, country_code, country_name, "
            "rank, trophies, fetched_at, league) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT "
            "(player_tag) DO UPDATE SET location_id = excluded.location_id, "
            "country_code = excluded.country_code, country_name = excluded.country_name, "
            "rank = excluded.rank, trophies = excluded.trophies, fetched_at = excluded.fetched_at, "
            "league = excluded.league",
            rows,
        )
        await db.executemany(
            "INSERT INTO player_countries (player_tag, country_code, country_name, seen_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (player_tag) DO UPDATE SET "
            "country_code = excluded.country_code, country_name = excluded.country_name, "
            "seen_at = excluded.seen_at",
            [(r[0], code, name, r[6]) for r in rows],
        )
    return len(rows)


async def country_rank(db: Database, tag: str, now: datetime | None = None) -> CountryRank | None:
    """The player's country and rank in it, if they're in their country's top 200."""
    row = await db.fetchone(
        "SELECT rank, country_code, country_name, fetched_at FROM player_country_ranks WHERE player_tag = ?",
        (tag,),
    )
    if row is None:
        return None
    if now is not None and now - datetime.fromisoformat(row["fetched_at"]) > MAX_COUNTRY_RANK_AGE:
        return None
    return CountryRank(row["rank"], row["country_code"], row["country_name"])


async def player_country(db: Database, tag: str) -> Country | None:
    """The player's country, if they've ever been seen in a country's top 200 (the only way the
    API tells), however long ago: the latest one seen, if they've changed it."""
    row = await db.fetchone(
        "SELECT country_code, country_name FROM player_countries WHERE player_tag = ?", (tag,)
    )
    return Country(row["country_code"], row["country_name"]) if row else None


# ------------------------------------------------------------------ season finishes


@dataclass(frozen=True)
class Finish:
    rank: int
    trophies: int
    season_id: str


async def stored_seasons(db: Database) -> set[str]:
    rows = await db.fetchall("SELECT DISTINCT season_id FROM season_finishes")
    return {r["season_id"] for r in rows}


async def store_season_finishes(db: Database, season_id: str, items: Iterable[Mapping[str, Any]]) -> int:
    """Store a finished season's whole final ranking (all pages); a player listed twice keeps the
    better place. Returns the number of players."""
    ranked = [i for i in items if i.get("tag") and isinstance(i.get("rank"), int)]
    rows = {
        i["tag"]: (season_id, i["tag"], i["rank"], int(i.get("trophies") or 0))
        for i in sorted(ranked, key=lambda i: -i["rank"])
    }
    if not rows:
        return 0
    async with db.batch():
        await db.execute("DELETE FROM season_finishes WHERE season_id = ?", (season_id,))
        await db.executemany(
            "INSERT INTO season_finishes (season_id, player_tag, rank, trophies) VALUES (?, ?, ?, ?)",
            rows.values(),
        )
    return len(rows)


async def final_ranking_id(db: Database, season: Window) -> str | None:
    """The id of the season's final ranking, if it's stored. The game names a season's list after the
    start of its last week ("v2-2026-12-21T05:00:00Z"): it's the one whose date the season contains."""
    first, end = (f"v2-{t:%Y-%m-%dT%H:%M:%SZ}" for t in (season.start, season.end))
    return await db.fetchval(
        "SELECT MAX(season_id) FROM season_finishes WHERE season_id >= ? AND season_id < ?", (first, end)
    )


async def best_finish(db: Database, tag: str) -> Finish | None:
    """The player's best season-end global rank in Legend I (of the seasons stored)."""
    row = await db.fetchone(
        "SELECT rank, trophies, season_id FROM season_finishes WHERE player_tag = ? "
        "ORDER BY rank, season_id DESC LIMIT 1",
        (tag,),
    )
    return Finish(row["rank"], row["trophies"], row["season_id"]) if row else None


# ------------------------------------------------------------------ ClashHero's daily Legend I ranking

FULL_RANK_DAYS = 62  # how long daily rankings are kept (/legends day reaches 60 days back)


def competition_ranks(players: Iterable[tuple[str, int]]) -> list[tuple[str, int, int]]:
    """(tag, rank, trophies) by trophies, highest first; equal trophies share a rank (1, 2, 2, 4)."""
    ordered = sorted(players, key=lambda p: (-p[1], p[0]))
    out: list[tuple[str, int, int]] = []
    for i, (tag, trophies) in enumerate(ordered):
        rank = out[-1][1] if out and out[-1][2] == trophies else i + 1
        out.append((tag, rank, trophies))
    return out


async def legend_one_candidates(db: Database, since_day: str) -> set[str]:
    """Players who are probably in Legend I: last finished season's finishers, Legend I players in
    the country and global leaderboards, tracked Legend I players, recent Legend I opponents, and
    whoever the previous daily ranking found. The job checks each one's current league."""
    queries = (
        "SELECT player_tag FROM season_finishes WHERE season_id = "
        "(SELECT MAX(season_id) FROM season_finishes)",
        "SELECT player_tag FROM player_country_ranks WHERE league IN ('Legend League I', 'Legend I')",
        "SELECT player_tag FROM player_ranks",
        "SELECT player_tag FROM players WHERE league IN ('Legend League I', 'Legend I')",
        "SELECT DISTINCT opponent_tag FROM legend_events WHERE battle_type = 'legend' "
        "AND opponent_tag IS NOT NULL AND legend_day >= ?",
        "SELECT player_tag FROM legend_day_full_ranks WHERE legend_day = "
        "(SELECT MAX(legend_day) FROM legend_day_full_ranks)",
    )
    tags: set[str] = set()
    for q in queries:
        params = (since_day,) if "?" in q else ()
        tags.update(r[0] for r in await db.fetchall(q, params) if r[0])
    return tags


async def place(db: Database, legend_day: str, trophies: int, tag: str) -> int | None:
    """Where ``trophies`` rank in ClashHero's ranking of ``legend_day`` among everyone but ``tag``,
    or None when that day has no ranking."""
    row = await db.fetchone(
        "SELECT COUNT(*) AS n, SUM(player_tag != ?3 AND rank > 0 AND trophies > ?2) AS above "
        "FROM legend_day_full_ranks WHERE legend_day = ?1",
        (legend_day, trophies, tag),
    )
    return 1 + (row["above"] or 0) if row and row["n"] else None


async def follow_day_end(db: Database, tag: str, legend_day: str, trophies: int) -> None:
    """Move the player's entry in ClashHero's ranking of ``legend_day`` to ``trophies``, the day's
    recorded end. The ranking reads trophies before the reset, so it misses what changes them after
    (the day's auto defenses, a battle in the last minutes); the entry takes its place among the
    others, whose ranks stay as read."""
    await db.execute(
        "UPDATE legend_day_full_ranks SET trophies = ?1, rank = 1 + (SELECT COUNT(*) FROM "
        "legend_day_full_ranks o WHERE o.legend_day = ?2 AND o.player_tag != ?3 AND o.rank > 0 "
        "AND o.trophies > ?1) WHERE player_tag = ?3 AND legend_day = ?2 AND trophies != ?1",
        (trophies, legend_day, tag),
    )


async def has_full_ranking(db: Database, legend_day: str) -> bool:
    row = await db.fetchone("SELECT 1 FROM legend_day_full_ranks WHERE legend_day = ? LIMIT 1", (legend_day,))
    return row is not None


async def store_full_ranking(db: Database, legend_day: str, ranked: Iterable[tuple[str, int, int]]) -> int:
    """Store one legend day's full Legend I ranking ((tag, rank, trophies)) and drop old days."""
    rows = [(tag, legend_day, rank, trophies) for tag, rank, trophies in ranked]
    if not rows:
        return 0
    cutoff = (date.fromisoformat(legend_day) - timedelta(days=FULL_RANK_DAYS)).isoformat()
    async with db.batch():
        await db.execute("DELETE FROM legend_day_full_ranks WHERE legend_day = ?", (legend_day,))
        await db.executemany(
            "INSERT INTO legend_day_full_ranks (player_tag, legend_day, rank, trophies) VALUES (?, ?, ?, ?)",
            rows,
        )
        await _leave_out_idle(db, legend_day)
        await db.execute("DELETE FROM legend_day_full_ranks WHERE legend_day < ?", (cutoff,))
    return len(rows)


async def _leave_out_idle(db: Database, legend_day: str) -> None:
    """Give the accounts that haven't played this season rank 0, and move everyone below them up: the
    game leaves them out of its ranking. They stay stored, since the next night's list is made from
    this one. Idle is an account at exactly 5000, where everyone starts, that had no other number on
    the season's earlier days and has no battle on record."""
    season = season_for_date(legend_day)
    idle = await db.execute_rowcount(
        "UPDATE legend_day_full_ranks SET rank = 0 WHERE legend_day = ?2 AND trophies = ?3 "
        "AND NOT EXISTS (SELECT 1 FROM legend_day_full_ranks p WHERE p.player_tag = "
        "legend_day_full_ranks.player_tag AND p.legend_day >= ?1 AND p.legend_day < ?2 AND p.trophies != ?3) "
        "AND NOT EXISTS (SELECT 1 FROM legend_events e WHERE e.player_tag = legend_day_full_ranks.player_tag "
        "AND e.legend_day BETWEEN ?1 AND ?2 AND e.battle_type IS NOT 'ranked')",
        (season.id, legend_day, LEGEND_RESET_TROPHIES),
    )
    await db.execute(
        "UPDATE legend_day_full_ranks SET rank = rank - ? WHERE legend_day = ? AND trophies < ?",
        (idle, legend_day, LEGEND_RESET_TROPHIES),
    )
