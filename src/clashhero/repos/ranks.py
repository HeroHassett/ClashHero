"""Player ranks: the global top 200 and each country's top 200 (the only rankings the Clash API
publishes)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby
from typing import Any

from clashhero.db.database import Database
from clashhero.utils.ranked import AUTO_DEFENSES_TAKE, LEGEND_RESET_TROPHIES
from clashhero.utils.seasons import Window, game_season, legend_day_bounds, legend_day_id, season_for_date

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


def _in_tie(first: int, last: int, games: int | None) -> int:
    """The rank of a player whose trophies are at the places ``first`` to ``last``, the only one or tied
    with others. The game gives everyone in a tie a place of their own, in an order that it shows only for
    its top 200: ``games``, the player's place there, if it's one of these. Everyone else gets the middle."""
    return games if games is not None and first <= games <= last else (first + last) // 2


def rank_by_trophies(
    players: Iterable[tuple[str, int]], top_200: Mapping[str, tuple[int, int]] | None = None
) -> list[tuple[str, int, int]]:
    """(tag, rank, trophies) by trophies, highest first. ``top_200``: the game's own (rank, trophies) of
    that day (:func:`games_top_200`)."""
    games, out, first = top_200 or {}, [], 1
    for trophies, tied in groupby(sorted(players, key=lambda p: (-p[1], p[0])), key=lambda p: p[1]):
        tags = [tag for tag, _ in tied]
        last = first + len(tags) - 1
        for tag in tags:
            rank, then = games.get(tag, (None, None))
            out.append((tag, _in_tie(first, last, rank if then == trophies else None), trophies))
        first = last + 1
    return out


async def games_top_200(db: Database, legend_day: str) -> dict[str, tuple[int, int]]:
    """(rank, trophies) by tag in the game's top 200, as last read before the end of ``legend_day``."""
    rows = await db.fetchall(
        "SELECT player_tag, rank, trophies FROM legend_day_ranks WHERE legend_day = ?", (legend_day,)
    )
    return {r["player_tag"]: (r["rank"], r["trophies"]) for r in rows}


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
        "SELECT COUNT(*) AS n, SUM(player_tag != ?3 AND rank > 0 AND trophies > ?2) AS above, "
        "SUM(player_tag != ?3 AND rank > 0 AND trophies = ?2) AS tied, (SELECT g.rank FROM "
        "legend_day_ranks g WHERE g.player_tag = ?3 AND g.legend_day = ?1 AND g.trophies = ?2) AS games "
        "FROM legend_day_full_ranks WHERE legend_day = ?1",
        (legend_day, trophies, tag),
    )
    if row is None or not row["n"]:
        return None
    first = 1 + row["above"]
    return _in_tie(first, first + row["tied"], row["games"])


async def follow_day_end(db: Database, tag: str, legend_day: str, trophies: int) -> None:
    """Move the player's entry in ClashHero's ranking of ``legend_day`` to ``trophies``, the day's
    recorded end. The ranking reads trophies before the reset, so it misses what changes them after
    (the day's auto defenses, a battle in the last minutes); the entry takes its place among the
    others, whose ranks stay as read. No look after the reset changes it any more."""
    entry = "player_tag = ? AND legend_day = ?"
    async with db.batch():
        row = await db.fetchone(
            f"SELECT rank, trophies, settled_by FROM legend_day_full_ranks WHERE {entry}", (tag, legend_day)
        )
        if row is None or (row["trophies"] == trophies and row["settled_by"] == "record"):
            return
        same = row["trophies"] == trophies
        rank = row["rank"] if same else await place(db, legend_day, trophies, tag)
        await db.execute(
            "UPDATE legend_day_full_ranks SET rank = ?, trophies = ?, settled_by = 'record', "
            f"before_reset = COALESCE(before_reset, trophies) WHERE {entry}",
            (rank, trophies, tag, legend_day),
        )


async def open_day_ends(db: Database, legend_day: str, *, last: bool = False) -> dict[str, tuple[int, int]]:
    """The players in ClashHero's ranking of ``legend_day`` to look at after the reset, best first: whoever
    it only read before the reset, and for the ``last`` look everyone whose end isn't settled. With the
    trophies it has the day end with, and those from before the reset. Not the accounts that don't play:
    theirs don't change."""
    rows = await db.fetchall(
        "SELECT player_tag, trophies, COALESCE(before_reset, trophies) AS earlier FROM legend_day_full_ranks "
        f"WHERE legend_day = ? AND rank > 0 AND {'settled_by' if last else 'before_reset'} IS NULL "
        "ORDER BY rank, player_tag",
        (legend_day,),
    )
    return {r["player_tag"]: (r["trophies"], r["earlier"]) for r in rows}


async def store_day_ends(
    db: Database, legend_day: str, ends: Mapping[str, int], *, last: bool = False
) -> None:
    """Rank ``legend_day`` anew by what it ended with (``ends``, by player) after the reset; by the ``last``
    look for good. A followed player's recorded end (:func:`follow_day_end`) stays: it's worked out from
    every battle."""
    async with db.batch():
        await db.executemany(
            "UPDATE legend_day_full_ranks SET before_reset = COALESCE(before_reset, trophies), trophies = ?, "
            f"settled_by = ? WHERE player_tag = ? AND legend_day = ? AND "
            f"{'settled_by' if last else 'before_reset'} IS NULL",
            [(trophies, "look" if last else None, tag, legend_day) for tag, trophies in ends.items()],
        )
        await _rank_anew(db, legend_day)


# How long after the reset the looks at a day's end are through: the last one, or one of the times after it
# (services.collector.LEGEND_END_TIMES).
COUNTED_BY = [timedelta(minutes=minutes) for minutes in (45, 60, 75)]


async def counting_until(db: Database, now: datetime) -> datetime | None:
    """When the ranks and trophies that the legend day before today ended with should be final, or None when
    they are. A season's last day isn't looked at: the game has its own ranking (:func:`final_ranking_id`)."""
    reset = legend_day_bounds(now)[0]
    by = next((reset + wait for wait in COUNTED_BY if now < reset + wait), None)
    if by is None or game_season(now).start == reset:
        return None
    row = await db.fetchone(
        "SELECT COUNT(*) AS players, SUM(settled_by IS NULL) AS open FROM legend_day_full_ranks "
        "WHERE legend_day = ? AND rank > 0",
        (legend_day_id(reset - timedelta(seconds=1)),),
    )
    if row is None or not row["players"]:  # no ranking of that night: nobody looks, only the game counts
        return by if by == reset + COUNTED_BY[0] else None
    settled = now - reset >= AUTO_DEFENSES_TAKE and row["open"] <= row["players"] // 100
    return None if settled else by


async def around_reset(db: Database, tag: str, legend_day: str) -> tuple[int | None, int | None]:
    """The player's trophies shortly before the reset that ended ``legend_day``, and what the day ended
    with after it, once ClashHero's ranking has both (else None twice). Monday's reset lifts everyone to
    5000: of whoever has no more after it, nobody knows what Sunday ended with (None)."""
    row = await db.fetchone(
        "SELECT before_reset, trophies FROM legend_day_full_ranks WHERE player_tag = ? AND legend_day = ?",
        (tag, legend_day),
    )
    if row is None or row["before_reset"] is None:
        return None, None
    sunday = date.fromisoformat(legend_day).weekday() == 6
    hidden = sunday and row["trophies"] <= LEGEND_RESET_TROPHIES
    return row["before_reset"], None if hidden else row["trophies"]


async def _rank_anew(db: Database, legend_day: str) -> None:
    """Everyone's place in ClashHero's ranking of ``legend_day`` by the trophies it has now."""
    rows = await db.fetchall(
        "SELECT player_tag, rank, trophies FROM legend_day_full_ranks WHERE legend_day = ? AND rank > 0",
        (legend_day,),
    )
    old = {r["player_tag"]: r["rank"] for r in rows}
    ranked = rank_by_trophies(
        ((r["player_tag"], r["trophies"]) for r in rows), await games_top_200(db, legend_day)
    )
    await db.executemany(
        "UPDATE legend_day_full_ranks SET rank = ? WHERE player_tag = ? AND legend_day = ?",
        [(rank, tag, legend_day) for tag, rank, _ in ranked if rank != old[tag]],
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
    if idle:
        await _rank_anew(db, legend_day)
