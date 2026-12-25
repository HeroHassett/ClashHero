"""CWL base layouts: per-clan settings, each round's drafted bases, and who got which."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from clashhero.db.database import Database, Row


@dataclass
class CwlBaseSettings:
    enabled: bool = False
    delivery: str = "dm"  # dm | channel | both
    channel_id: int | None = None
    swap_every: int = 1
    only_three_starred: bool = False
    reminders: bool = True
    auto_send: bool = True
    auto_send_after_minutes: int = 180
    reuse_when_out: bool = False
    # Who saved them last, and when (UTC, as SQLite's datetime('now')); None until first saved.
    # Not settings: saving takes ``by`` and the time, and equal settings compare equal.
    updated_by: int | None = field(default=None, compare=False)
    updated_at: str | None = field(default=None, compare=False)


_BOOLS = ("enabled", "only_three_starred", "reminders", "auto_send", "reuse_when_out")
_ASSIGNMENT_FIELDS = frozenset(
    {
        "player_name",
        "town_hall",
        "base_id",
        "reason",
        "status",
        "reused",
        "three_starred",
        "sent_at",
        "set_at",
        "reminded_at",
        "delivered_via",
        "dm_message_id",
    }
)


async def get_settings(db: Database, guild_id: int, clan_tag: str) -> CwlBaseSettings:
    row = await db.fetchone(
        "SELECT * FROM cwl_base_settings WHERE guild_id = ? AND clan_tag = ?", (guild_id, clan_tag)
    )
    if row is None:
        return CwlBaseSettings()
    values = {f: row[f] for f in CwlBaseSettings.__dataclass_fields__}
    for f in _BOOLS:
        values[f] = bool(values[f])
    return CwlBaseSettings(**values)


async def save_settings(db: Database, guild_id: int, clan_tag: str, s: CwlBaseSettings, by: int) -> None:
    await db.execute(
        "INSERT INTO cwl_base_settings (guild_id, clan_tag, enabled, delivery, channel_id, swap_every, "
        "only_three_starred, reminders, auto_send, auto_send_after_minutes, reuse_when_out, updated_by, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) "
        "ON CONFLICT (guild_id, clan_tag) DO UPDATE SET enabled = excluded.enabled, "
        "delivery = excluded.delivery, channel_id = excluded.channel_id, swap_every = excluded.swap_every, "
        "only_three_starred = excluded.only_three_starred, reminders = excluded.reminders, "
        "auto_send = excluded.auto_send, auto_send_after_minutes = excluded.auto_send_after_minutes, "
        "reuse_when_out = excluded.reuse_when_out, updated_by = excluded.updated_by, "
        "updated_at = excluded.updated_at",
        (
            guild_id,
            clan_tag,
            int(s.enabled),
            s.delivery,
            s.channel_id,
            s.swap_every,
            int(s.only_three_starred),
            int(s.reminders),
            int(s.auto_send),
            s.auto_send_after_minutes,
            int(s.reuse_when_out),
            by,
        ),
    )


async def enabled_settings(db: Database, guild_id: int) -> list[Row]:
    """The settings of the clans that have CWL base layouts on in this server."""
    return await db.fetchall(
        "SELECT * FROM cwl_base_settings WHERE guild_id = ? AND enabled = 1", (guild_id,)
    )


async def enabled_guild_for(db: Database, clan_tag: str) -> int | None:
    """The server that turned CWL base layouts on for this clan (lowest id if several did)."""
    return await db.fetchval(
        "SELECT MIN(guild_id) FROM cwl_base_settings WHERE clan_tag = ? AND enabled = 1", (clan_tag,)
    )


async def enabled_clan_tags(db: Database) -> set[str]:
    rows = await db.fetchall("SELECT DISTINCT clan_tag FROM cwl_base_settings WHERE enabled = 1")
    return {r["clan_tag"] for r in rows}


async def get_or_create_round(
    db: Database,
    guild_id: int,
    clan_tag: str,
    season_id: str,
    round_no: int,
    war_tag: str | None,
    locks_at: str | None,
) -> Row:
    await db.execute(
        "INSERT OR IGNORE INTO cwl_base_rounds (guild_id, clan_tag, season_id, round_no, war_tag, locks_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (guild_id, clan_tag, season_id, round_no, war_tag, locks_at),
    )
    row = await round_for(db, guild_id, clan_tag, season_id, round_no)
    assert row is not None
    return row


async def get_round(db: Database, round_id: int) -> Row | None:
    return await db.fetchone("SELECT * FROM cwl_base_rounds WHERE id = ?", (round_id,))


async def round_for(db: Database, guild_id: int, clan_tag: str, season_id: str, round_no: int) -> Row | None:
    return await db.fetchone(
        "SELECT * FROM cwl_base_rounds "
        "WHERE guild_id = ? AND clan_tag = ? AND season_id = ? AND round_no = ?",
        (guild_id, clan_tag, season_id, round_no),
    )


async def open_rounds(db: Database, guild_id: int, clan_tag: str) -> list[Row]:
    """The clan's rounds in this server whose bases aren't recorded as used yet (not past their
    battle start), oldest first."""
    return await db.fetchall(
        "SELECT * FROM cwl_base_rounds WHERE guild_id = ? AND clan_tag = ? AND recorded_at IS NULL "
        "ORDER BY id",
        (guild_id, clan_tag),
    )


async def get_assignment(db: Database, assignment_id: int) -> Row | None:
    return await db.fetchone("SELECT * FROM cwl_base_assignments WHERE id = ?", (assignment_id,))


async def assignments(db: Database, round_id: int) -> list[Row]:
    return await db.fetchall(
        "SELECT * FROM cwl_base_assignments WHERE round_id = ? "
        "ORDER BY town_hall DESC, player_name COLLATE NOCASE, id",
        (round_id,),
    )


def _check_fields(fields: dict[str, Any]) -> None:
    bad = set(fields) - _ASSIGNMENT_FIELDS
    if bad:
        raise ValueError(f"Unknown assignment fields: {sorted(bad)}")


async def save_assignment(db: Database, round_id: int, player_tag: str, **fields: Any) -> int:
    """Insert or update the player's assignment for the round; returns its id."""
    _check_fields(fields)
    cols = ["round_id", "player_tag", *fields]
    updates = ", ".join(f"{k} = excluded.{k}" for k in fields) or "player_tag = player_tag"
    await db.execute(
        f"INSERT INTO cwl_base_assignments ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
        f"ON CONFLICT (round_id, player_tag) DO UPDATE SET {updates}",
        (round_id, player_tag, *fields.values()),
    )
    return await db.fetchval(
        "SELECT id FROM cwl_base_assignments WHERE round_id = ? AND player_tag = ?", (round_id, player_tag)
    )


async def update_assignment(db: Database, assignment_id: int, **fields: Any) -> None:
    _check_fields(fields)
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        await db.execute(
            f"UPDATE cwl_base_assignments SET {sets} WHERE id = ?", (*fields.values(), assignment_id)
        )


async def assigned_this_season(
    db: Database, guild_id: int, clan_tag: str, season_id: str, before_round: int
) -> set[int]:
    """Bases this clan's players were sent or kept in the season's rounds before ``before_round``,
    whether or not their usage is recorded yet (that happens at a round's battle start, the same
    moment the next round's preparation is seen)."""
    rows = await db.fetchall(
        "SELECT DISTINCT a.base_id FROM cwl_base_assignments a "
        "JOIN cwl_base_rounds r ON r.id = a.round_id "
        "WHERE r.guild_id = ? AND r.clan_tag = ? AND r.season_id = ? AND r.round_no < ? "
        "AND a.status IN ('sent', 'set', 'kept') AND a.base_id IS NOT NULL",
        (guild_id, clan_tag, season_id, before_round),
    )
    return {r["base_id"] for r in rows}


async def open_round_holders(db: Database, base_id: int) -> list[Row]:
    """Who has the base in a round whose use isn't recorded yet (its battle day hasn't started),
    with the round's id and number, by round then name."""
    return await db.fetchall(
        "SELECT a.player_tag, a.player_name, a.round_id, r.round_no FROM cwl_base_assignments a "
        "JOIN cwl_base_rounds r ON r.id = a.round_id "
        "WHERE a.base_id = ? AND r.recorded_at IS NULL AND a.status != 'withdrawn' "
        "ORDER BY r.round_no, a.player_name COLLATE NOCASE, a.id",
        (base_id,),
    )


async def season_history(db: Database, guild_id: int, clan_tag: str, season_id: str) -> list[Row]:
    """Every assignment this clan had in the season, with its round number, in round order."""
    return await db.fetchall(
        "SELECT a.*, r.round_no, r.season_id FROM cwl_base_assignments a "
        "JOIN cwl_base_rounds r ON r.id = a.round_id "
        "WHERE r.guild_id = ? AND r.clan_tag = ? AND r.season_id = ? "
        "ORDER BY r.round_no, a.player_tag",
        (guild_id, clan_tag, season_id),
    )
