"""War base layouts: registry, posts, and CWL usage tracking."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from math import inf
from typing import Any

from clashhero.db.database import Database, Row

BASE_TYPES = ("war", "cwl", "legend", "farming", "hybrid", "fun")
CWL_BASE_TYPES = ("war", "cwl")  # the layouts CWL drafting and swaps hand out
_EDITABLE = frozenset(
    {"name", "town_hall", "type", "link", "image_url", "notes", "channel_id", "message_id", "cc_troops"}
)


def name_order(name: str) -> list[str | int]:
    """Sorts base names as people count: "14 | box" comes after "2 | ring". Capitals don't matter."""
    return [int(x) if n % 2 else x for n, x in enumerate(re.split(r"(\d+)", name.lower()))]


def filter_bases(rows: Iterable[Mapping[str, Any]], current: str, limit: int = 25) -> list[Mapping[str, Any]]:
    """Autocomplete filter: case-insensitive substring on name, then 'TH<n>' prefix match."""
    cur = current.strip().lower()
    out = []
    for r in rows:
        hay = f"{r['name']} th{r['town_hall']} {r['type']}".lower()
        if not cur or cur in hay:
            out.append(r)
    out.sort(key=lambda r: (not r["name"].lower().startswith(cur), -r["town_hall"], name_order(r["name"])))
    return out[:limit]


# The in-game share link of a base. The host must be exactly the game's: a longer name or a "user@host"
# only looks like it. Spaces and brackets would end the [Copy base](link) of a list early.
_COPY_LINK = re.compile(
    r"https://link\.clashofclans\.com(/[^?\s()<>]*)?\?([^\s()<>]*&)?action=OpenLayout(&[^\s()<>]*)?"
)


def is_copy_link(link: str | None) -> bool:
    """Whether the link opens a base in the game, so "Copy base" does what it says."""
    return _COPY_LINK.fullmatch(link or "") is not None


async def add_base(
    db: Database,
    guild_id: int,
    name: str,
    town_hall: int,
    *,
    added_by: int,
    type: str = "war",
    link: str | None = None,
    image_url: str | None = None,
    notes: str | None = None,
    cc_troops: str | None = None,
) -> int:
    return await db.execute(
        "INSERT INTO war_bases "
        "(guild_id, name, town_hall, type, link, image_url, notes, added_by, cc_troops) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (guild_id, name, town_hall, type, link, image_url, notes, added_by, cc_troops),
    )


async def get_base(db: Database, base_id: int) -> Row | None:
    return await db.fetchone("SELECT * FROM war_bases WHERE id = ?", (base_id,))


async def get_base_by_name(db: Database, guild_id: int, name: str) -> Row | None:
    return await db.fetchone(
        "SELECT * FROM war_bases WHERE guild_id = ? AND name = ? COLLATE NOCASE", (guild_id, name)
    )


async def all_bases(db: Database, guild_id: int) -> list[Row]:
    return await db.fetchall(
        "SELECT * FROM war_bases WHERE guild_id = ? ORDER BY town_hall DESC, name", (guild_id,)
    )


async def update_base(db: Database, base_id: int, **fields: Any) -> None:
    bad = set(fields) - _EDITABLE
    if bad:
        raise ValueError(f"Unknown base fields: {sorted(bad)}")
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        await db.execute(f"UPDATE war_bases SET {sets} WHERE id = ?", (*fields.values(), base_id))


async def delete_base(db: Database, base_id: int) -> None:
    """Delete a base. Whoever keeps it in a CWL round has none then, which isn't the same as one that
    isn't known."""
    async with db.batch():
        await db.execute(
            "UPDATE cwl_base_assignments SET reused = 0, "
            "reason = CASE status WHEN 'kept' THEN 'deleted' ELSE reason END WHERE base_id = ?",
            (base_id,),
        )
        await db.execute("DELETE FROM war_bases WHERE id = ?", (base_id,))


async def list_bases_with_usage(
    db: Database,
    guild_id: int,
    season_id: str,
    *,
    town_hall: int | None = None,
    type: str | None = None,
    unused_only: bool = False,
    clan_tag: str | None = None,
) -> list[Row]:
    """Bases plus their use count in ``season_id``; least-used first within each TH. With
    ``clan_tag``, the clan's uses (and uses with no clan, which count for every clan)."""
    join = "u.base_id = b.id AND u.season_id = ?"
    params: list[Any] = [season_id]
    if clan_tag is not None:
        join += " AND (u.clan_tag = ? OR u.clan_tag IS NULL)"
        params.append(clan_tag)
    sql = (
        f"SELECT b.*, COUNT(u.id) AS uses FROM war_bases b LEFT JOIN base_usages u ON {join} "
        "WHERE b.guild_id = ?"
    )
    params.append(guild_id)
    if town_hall is not None:
        sql += " AND b.town_hall = ?"
        params.append(town_hall)
    if type is not None:
        sql += " AND b.type = ?"
        params.append(type)
    sql += " GROUP BY b.id"
    if unused_only:
        sql += " HAVING uses = 0"
    rows = await db.fetchall(sql, params)
    return sorted(rows, key=lambda b: (-b["town_hall"], b["uses"], name_order(b["name"])))


async def record_usage(
    db: Database,
    base_id: int,
    season_id: str,
    war_round: int | None,
    player_tag: str | None,
    clan_tag: str | None = None,
) -> int:
    return await db.execute(
        "INSERT INTO base_usages (base_id, season_id, war_round, player_tag, clan_tag) "
        "VALUES (?, ?, ?, ?, ?)",
        (base_id, season_id, war_round, player_tag, clan_tag),
    )


async def used_this_season(db: Database, guild_id: int, clan_tag: str, season_id: str) -> set[int]:
    """Bases this clan used in the season; usages recorded without a clan count for every clan."""
    rows = await db.fetchall(
        "SELECT DISTINCT u.base_id FROM base_usages u JOIN war_bases b ON b.id = u.base_id "
        "WHERE b.guild_id = ? AND u.season_id = ? AND (u.clan_tag = ? OR u.clan_tag IS NULL)",
        (guild_id, season_id, clan_tag),
    )
    return {r["base_id"] for r in rows}


async def past_use_counts(db: Database, guild_id: int, clan_tag: str) -> dict[int, int]:
    """How often this clan used each base across all seasons (clan-less usages count)."""
    rows = await db.fetchall(
        "SELECT u.base_id, COUNT(*) AS n FROM base_usages u JOIN war_bases b ON b.id = u.base_id "
        "WHERE b.guild_id = ? AND (u.clan_tag = ? OR u.clan_tag IS NULL) GROUP BY u.base_id",
        (guild_id, clan_tag),
    )
    return {r["base_id"]: r["n"] for r in rows}


async def last_used(db: Database, guild_id: int, clan_tag: str, season_id: str) -> dict[int, str]:
    """The latest ``used_at`` per base for this clan in the season."""
    rows = await db.fetchall(
        "SELECT u.base_id, MAX(u.used_at) AS last FROM base_usages u JOIN war_bases b ON b.id = u.base_id "
        "WHERE b.guild_id = ? AND u.season_id = ? AND (u.clan_tag = ? OR u.clan_tag IS NULL) "
        "GROUP BY u.base_id",
        (guild_id, season_id, clan_tag),
    )
    return {r["base_id"]: r["last"] for r in rows}


async def remove_usage(
    db: Database,
    base_id: int,
    season_id: str,
    war_round: int | None = None,
    *,
    clan_tag: str | None = None,
) -> bool:
    """Undo the most recent usage of a base this season (optionally for a specific round, and
    only one recorded for ``clan_tag``)."""
    sql = "SELECT id FROM base_usages WHERE base_id = ? AND season_id = ?"
    params: list[Any] = [base_id, season_id]
    if war_round is not None:
        sql += " AND war_round = ?"
        params.append(war_round)
    if clan_tag is not None:
        sql += " AND clan_tag = ?"
        params.append(clan_tag)
    usage_id = await db.fetchval(sql + " ORDER BY used_at DESC, id DESC LIMIT 1", params)
    if usage_id is None:
        return False
    await db.execute("DELETE FROM base_usages WHERE id = ?", (usage_id,))
    return True


async def usage_report(db: Database, guild_id: int, season_id: str, clan_tag: str | None = None) -> list[Row]:
    """Every usage this season with base and player names, ordered by round. With ``clan_tag``,
    only that clan's usages.

    ``stars_conceded`` is the most stars the opponent took off the player's base in the clan's CWL
    war that round (NULL when not attacked or unknown); ``war_ended`` is 1 when that war has ended,
    so NULL stars then mean "not attacked". Both stay NULL/0 for a usage with no clan, round or war.
    """
    in_war = (
        "w.clan_tag = u.clan_tag AND w.war_type = 'cwl' "
        "AND w.cwl_season = u.season_id AND w.cwl_round = u.war_round"
    )
    sql = (
        "SELECT u.*, b.name AS base_name, b.town_hall, p.name AS player_name, "
        "(SELECT MAX(a.stars) FROM wars w JOIN war_attacks a ON a.war_id = w.id "
        f"WHERE {in_war} AND a.is_opponent = 1 AND a.defender_tag = u.player_tag) AS stars_conceded, "
        f"EXISTS (SELECT 1 FROM wars w WHERE {in_war} AND w.state = 'warEnded') AS war_ended "
        "FROM base_usages u JOIN war_bases b ON b.id = u.base_id "
        "LEFT JOIN players p ON p.player_tag = u.player_tag WHERE b.guild_id = ? AND u.season_id = ?"
    )
    params: list[Any] = [guild_id, season_id]
    if clan_tag is not None:
        sql += " AND u.clan_tag = ?"
        params.append(clan_tag)
    rows = await db.fetchall(sql, params)
    return sorted(rows, key=lambda u: (u["war_round"] or inf, -u["town_hall"], name_order(u["base_name"])))


async def newest_used_season(db: Database, guild_id: int, clan_tag: str | None = None) -> str | None:
    """The newest season with a usage of the server's bases (with ``clan_tag``: by that clan)."""
    sql = (
        "SELECT MAX(u.season_id) FROM base_usages u JOIN war_bases b ON b.id = u.base_id WHERE b.guild_id = ?"
    )
    params: list[Any] = [guild_id]
    if clan_tag is not None:
        sql += " AND u.clan_tag = ?"
        params.append(clan_tag)
    return await db.fetchval(sql, params)


async def posted(db: Database, guild_id: int) -> list[Row]:
    """The bases with a card in a channel; ``picture``: whether it has a screenshot attached."""
    return await db.fetchall(
        "SELECT b.*, i.base_id IS NOT NULL AS picture FROM war_bases b "
        "LEFT JOIN base_images i ON i.base_id = b.id WHERE b.guild_id = ? AND b.message_id IS NOT NULL",
        (guild_id,),
    )


async def get_voting(db: Database, guild_id: int) -> bool:
    return bool(await db.fetchval("SELECT voting FROM base_settings WHERE guild_id = ?", (guild_id,), 1))


async def set_voting(db: Database, guild_id: int, enabled: bool) -> None:
    await db.execute(
        "INSERT INTO base_settings (guild_id, voting) VALUES (?, ?) "
        "ON CONFLICT (guild_id) DO UPDATE SET voting = excluded.voting",
        (guild_id, int(enabled)),
    )
