"""Capital raid weekends, capital gold contributions and Clan Games queries."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from clashhero.db import Database
from clashhero.repos.autoboards import from_iso
from clashhero.repos.stats import in_clan_at
from clashhero.utils.seasons import clan_games_by_id
from clashhero.utils.seasons import raid_weekend as raid_weekend_window

RAID_ATTACKS = 6  # a raid weekend's attacks: 5, and a bonus one for finishing off a district
# How many points of one player count for the clan (10,000 since December 2025). Pass ``cap`` for
# Clan Games that raise it.
GAMES_PLAYER_CAP = 10_000
# The personal goal: it unlocks the extra reward, and reminders and check marks go by it.
GAMES_GOAL = 4_000
# Raids and Clan Games begin at this Town Hall: whoever is lower has nothing to do in them.
RAIDS_AND_GAMES_MIN_TH = 6
# Cumulative clan points needed for each reward tier.
GAMES_TIERS = (3000, 7500, 12000, 18000, 30000, 50000)


def can_take_part(town_hall: int | None) -> bool:
    """Whether the game lets this Town Hall raid and play Clan Games. An unknown one may."""
    return town_hall is None or town_hall >= RAIDS_AND_GAMES_MIN_TH


def by_name(row: Mapping) -> tuple[str, str]:
    """The order of a list of players: by name, without regard to capital letters (the database's own
    way to leave them out only knows the letters A to Z)."""
    return (row["name"] or row["player_tag"]).casefold(), row["player_tag"]


# ------------------------------------------------------------------ raids


async def raid_weekends(db: Database, clan_tag: str, limit: int = 10) -> list[dict]:
    rows = await db.fetchall(
        "SELECT * FROM raid_seasons WHERE clan_tag = ? ORDER BY start_time DESC LIMIT ?",
        (clan_tag, limit),
    )
    return [dict(r) for r in rows]


async def raid_weekend(db: Database, clan_tag: str, weeks_back: int = 0) -> dict | None:
    rows = await raid_weekends(db, clan_tag, limit=weeks_back + 1)
    return rows[weeks_back] if len(rows) > weeks_back else None


async def raid_members(db: Database, clan_tag: str, start_time: str) -> list[dict]:
    rows = await db.fetchall(
        "SELECT * FROM raid_members WHERE clan_tag = ? AND start_time = ? ORDER BY loot DESC, attacks DESC",
        (clan_tag, start_time),
    )
    return [dict(r) for r in rows]


async def raid_non_participants(db: Database, clan_tag: str, start_time: str) -> list[dict]:
    """Who was in the clan when a raid weekend ended (who is in it, while it's on) and has no attack in
    it, neither for this clan nor for another one. The weekend itself doesn't have to be stored yet."""
    end = raid_weekend_window(from_iso(start_time)).end.isoformat()
    rows = await db.fetchall(
        "WITH w(clan_tag, end_time) AS (SELECT ?, ?) SELECT p.player_tag, p.name, p.town_hall "
        f"FROM w, players p WHERE {in_clan_at('w.clan_tag', 'w.end_time')} "
        "AND p.player_tag NOT IN (SELECT player_tag FROM raid_members WHERE start_time = ? "
        "AND attacks > 0)",
        (clan_tag, end, start_time),
    )
    return sorted((dict(r) for r in rows if can_take_part(r["town_hall"])), key=by_name)


async def player_raid_history(db: Database, player_tags: Sequence[str]) -> list[dict]:
    """What the players did in every weekend that's stored, newest first, then by loot."""
    if not player_tags:
        return []
    q = ",".join("?" * len(player_tags))
    rows = await db.fetchall(
        "SELECT m.*, s.state, s.total_loot FROM raid_members m LEFT JOIN raid_seasons s "
        "ON s.clan_tag = m.clan_tag AND s.start_time = m.start_time "
        f"WHERE m.player_tag IN ({q}) ORDER BY m.start_time DESC, m.loot DESC, m.clan_tag, m.player_tag",
        tuple(player_tags),
    )
    return [dict(r) for r in rows]


async def capital_contributions(db: Database, clan_tag: str, season_id: str) -> list[dict]:
    """Who gave Capital Gold to the clan, most first. ``gone``: they aren't in it any more."""
    rows = await db.fetchall(
        "SELECT s.player_tag, s.capital_gold, COALESCE(p.name, s.player_tag) AS name, "
        "p.clan_tag IS NOT s.clan_tag AS gone "
        "FROM season_stats s LEFT JOIN players p ON p.player_tag = s.player_tag "
        "WHERE s.season_id = ? AND s.clan_tag = ? AND s.capital_gold > 0",
        (season_id, clan_tag),
    )
    return sorted(map(dict, rows), key=lambda r: (-r["capital_gold"], *by_name(r)))


# ------------------------------------------------------------------ since when it's counted


async def counted_since(db: Database, clan_tag: str, start: datetime) -> datetime | None:
    """Since when what a clan does in the time from ``start`` on is counted: since the clan was added
    (None: no server has it). A clan that was removed and added again keeps its earlier numbers. Joins and
    leaves are only seen in a tracked clan: if there are any from that time before it was added, the first
    one ever seen tells since when."""
    added = from_iso(
        await db.fetchval("SELECT MIN(added_at) FROM guild_clans WHERE clan_tag = ?", (clan_tag,))
    )
    if added is None:
        return None
    moves = await db.fetchone(
        "SELECT MIN(occurred_at) AS first, MAX(occurred_at) AS last FROM clan_membership_events "
        "WHERE clan_tag = ? AND occurred_at < ?",
        (clan_tag, added.isoformat()),
    )
    first, last = from_iso(moves["first"]), from_iso(moves["last"])
    return first if last is not None and last >= start else added


async def games_counted_since(db: Database, clan_tag: str, games_id: str) -> datetime | None:
    """:func:`counted_since` for a month's Clan Games. A join or leave earlier in the month is enough to
    tell that the clan was tracked: during the games alone there may be none."""
    return await counted_since(db, clan_tag, from_iso(f"{games_id}-01"))


# ------------------------------------------------------------------ clan games


@dataclass
class GamesSummary:
    rows: list[dict]  # player_tag, name, points, counted, goal (reached the personal goal)
    total: int  # clan points (each player's contribution capped)
    tier: int  # reward tiers unlocked (0-6)
    next_tier_at: int | None  # points needed for the next tier, None when maxed
    cap: int


def games_tier(total: int) -> tuple[int, int | None]:
    tier = sum(1 for t in GAMES_TIERS if total >= t)
    return tier, (GAMES_TIERS[tier] if tier < len(GAMES_TIERS) else None)


def summarize_games(rows: Sequence[dict], cap: int = GAMES_PLAYER_CAP) -> GamesSummary:
    out = []
    for r in rows:
        counted = min(r["points"], cap)
        out.append({**r, "counted": counted, "goal": r["points"] >= GAMES_GOAL})
    out.sort(key=lambda r: (-r["points"], *by_name(r)))
    total = sum(r["counted"] for r in out)
    tier, nxt = games_tier(total)
    return GamesSummary(out, total, tier, nxt, cap)


async def clan_games_rows(db: Database, clan_tag: str, games_id: str) -> list[dict]:
    """Who scored for the clan. ``gone``: they aren't in it any more."""
    rows = await db.fetchall(
        "SELECT g.player_tag, g.points, COALESCE(p.name, g.player_tag) AS name, "
        "p.clan_tag IS NOT g.clan_tag AS gone "
        "FROM clan_games_points g LEFT JOIN players p ON p.player_tag = g.player_tag "
        "WHERE g.games_id = ? AND g.clan_tag = ?",
        (games_id, clan_tag),
    )
    return [dict(r) for r in rows]


async def clan_games_months(db: Database, clan_tags: Sequence[str]) -> list[str]:
    """The months ("2026-12") with recorded Clan Games points for any of the clans, newest first."""
    marks = ",".join("?" * len(clan_tags))
    rows = await db.fetchall(
        f"SELECT DISTINCT games_id FROM clan_games_points WHERE clan_tag IN ({marks}) ORDER BY games_id DESC",
        tuple(clan_tags),
    )
    return [r["games_id"] for r in rows]


async def clan_games_elsewhere(db: Database, clan_tag: str, games_id: str) -> list[dict]:
    """Members (as for :func:`clan_games_missing`) whose points this month aren't the clan's, most first:
    the game counts a player's points for one clan only. ``clan_tag``: whose they are, "" when that isn't
    known."""
    rows = await db.fetchall(
        "WITH w(clan_tag, end_time) AS (SELECT ?, ?) SELECT p.player_tag, p.name, g.points, g.clan_tag "
        "FROM w, players p JOIN clan_games_points g ON g.player_tag = p.player_tag AND g.games_id = ? "
        f"WHERE {in_clan_at('w.clan_tag', 'w.end_time')} AND g.clan_tag != w.clan_tag",
        (clan_tag, clan_games_by_id(games_id).end.isoformat(), games_id),
    )
    return sorted(map(dict, rows), key=lambda r: (-r["points"], *by_name(r)))


async def clan_games_missing(db: Database, clan_tag: str, games_id: str) -> list[dict]:
    """Who was in the clan when the month's Clan Games ended (who is in it, while they're on) and has no
    recorded points."""
    rows = await db.fetchall(
        "WITH w(clan_tag, end_time) AS (SELECT ?, ?) SELECT p.player_tag, p.name, p.town_hall "
        f"FROM w, players p WHERE {in_clan_at('w.clan_tag', 'w.end_time')} "
        "AND p.player_tag NOT IN (SELECT player_tag FROM clan_games_points WHERE games_id = ?)",
        (clan_tag, clan_games_by_id(games_id).end.isoformat(), games_id),
    )
    return sorted((dict(r) for r in rows if can_take_part(r["town_hall"])), key=by_name)
