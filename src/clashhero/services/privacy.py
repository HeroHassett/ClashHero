"""Data retention and deletion.

Relies on the column-naming conventions documented at the top of db/schema.sql, so tables added
by future features are covered automatically:

- ``guild_id``                              -> row belongs to a server (purged when the bot leaves)
- ``discord_user_id`` / ``user_id``         -> row is about a Discord user (purged on request)
- ``created_by`` / ``added_by`` / ``assigned_by`` / ``updated_by``
                                            -> who configured it (anonymised to 0 on request)

Retention windows here must match the published Privacy Policy (docs/privacy-policy.md).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from clashhero.db import Database
from clashhero.repos.ranks import FULL_RANK_DAYS

USER_COLUMNS = ("discord_user_id", "user_id")
CREATOR_COLUMNS = ("created_by", "added_by", "assigned_by", "updated_by")
MADE_BY = " (created by you)"  # after a table's name: records someone set up, not ones about them

# Retention windows (keep in sync with docs/privacy-policy.md; one more is ranks.FULL_RANK_DAYS).
ACTIVITY_DAYS = 90
HISTORY_DAYS = 400  # ~13 months of war, raid, legend, season, CWL star and membership history
STALE_PLAYER_DAYS = 180
SNAPSHOT_DAYS = 30
RAID_ATTACK_DAYS = 70  # the single attacks of a Raid Weekend: this season's and the last one's
REQUIREMENT_DAYS = 60  # exceptions from a clan's rules that ended, and what its leaders were told: as above
REMINDER_RECORD_DAYS = 30  # which one-hour legend reminders went out (only needed for a day or a week)
COUNTRY_BOARD_DAYS = 30  # a country's leaderboard that the game no longer publishes
PENDING_ROLE_DAYS = 90  # since a role should have been removed (the person left, or the role is gone)
DEPARTURE_GRACE_DAYS = 7


@dataclass
class PurgeReport:
    rows: dict[str, int] = field(default_factory=dict)

    def add(self, table: str, n: int) -> None:
        if n > 0:
            self.rows[table] = self.rows.get(table, 0) + n

    @property
    def total(self) -> int:
        return sum(self.rows.values())


async def _table_columns(db: Database) -> dict[str, set[str]]:
    tables = await db.fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return {t[0]: {r[1] for r in await db.fetchall(f"PRAGMA table_info({t[0]})")} for t in tables}


async def _tables_with_column(db: Database, column: str) -> list[str]:
    return [t for t, columns in (await _table_columns(db)).items() if column in columns]


async def people_tables(db: Database) -> list[tuple[str, list[str], list[str]]]:
    """The tables that name Discord users: (table, its columns for who a record is about, its
    columns for who set it up)."""
    out = []
    for table, columns in (await _table_columns(db)).items():
        about = [c for c in USER_COLUMNS if c in columns]
        made = [c for c in CREATOR_COLUMNS if c in columns]
        if about or made:
            out.append((table, about, made))
    return out


def _names_user(columns: list[str]) -> str:
    """SQL: any of the columns holds the user (bound once per column). Never NULL."""
    return f"({' OR '.join(f'{c} IS ?' for c in columns) or '0'})"


# ------------------------------------------------------------------ users


async def user_data_summary(db: Database, user_id: int) -> dict[str, int]:
    """How many records of each table name this Discord user (for /privacy mydata): ``flags`` are
    about them, ``flags`` + :data:`MADE_BY` are others they set up. A record counts once however
    often it names them, so the sum is what :func:`purge_user` reports."""
    out: dict[str, int] = {}
    for table, about, made in await people_tables(db):
        for key, where, columns in (
            (table, _names_user(about), about),
            (table + MADE_BY, f"{_names_user(made)} AND NOT {_names_user(about)}", made + about),
        ):
            n = await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE {where}", (user_id,) * len(columns), 0)
            if n:
                out[key] = n
    return out


async def purge_user(db: Database, user_id: int) -> PurgeReport:
    """Delete every row about a Discord user and anonymise rows they created.

    Server configuration a user created (reminders, flags, bases, ...) belongs to that server, so
    it is kept but no longer attributed to them.
    """
    report = PurgeReport()
    async with db.batch():
        for table, about, made in await people_tables(db):
            if about:
                n = await db.execute_rowcount(
                    f"DELETE FROM {table} WHERE {_names_user(about)}", (user_id,) * len(about)
                )
                report.add(table, n)
            if made:  # all columns at once: a record that names them twice is still one
                zeros = ", ".join(f"{c} = CASE WHEN {c} = ? THEN 0 ELSE {c} END" for c in made)
                n = await db.execute_rowcount(
                    f"UPDATE {table} SET {zeros} WHERE {_names_user(made)}", (user_id,) * (2 * len(made))
                )
                report.add(f"{table} (anonymised)", n)
    return report


# ------------------------------------------------------------------ servers


async def purge_guild(db: Database, guild_id: int) -> PurgeReport:
    """Delete all configuration and server-scoped data for a server.

    Child rows (base usages, roster members, reminder sends, ...) go via ON DELETE CASCADE. Legend
    alerts sent to someone's DMs belong to that person, not the server they were set up in: they
    are kept, no longer tied to the server.
    """
    report = PurgeReport()
    async with db.batch():
        await db.execute(
            "UPDATE legend_subscriptions SET guild_id = NULL WHERE guild_id = ? AND channel_id = 0",
            (guild_id,),
        )
        for table in await _tables_with_column(db, "guild_id"):
            n = await db.execute_rowcount(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,))
            report.add(table, n)
    return report


async def known_guild_ids(db: Database) -> set[int]:
    ids: set[int] = set()
    for table in await _tables_with_column(db, "guild_id"):
        if table == "guild_departures":
            continue
        rows = await db.fetchall(f"SELECT DISTINCT guild_id FROM {table} WHERE guild_id IS NOT NULL")
        ids.update(r[0] for r in rows)  # NULL: set up in DMs, not in a server
    return ids


async def note_departures(db: Database, current_guild_ids: set[int], now: datetime) -> set[int]:
    """Record servers we have data for but are no longer in; clear ones we're back in."""
    missing = await known_guild_ids(db) - current_guild_ids
    async with db.batch():
        for gid in missing:
            await db.execute(
                "INSERT OR IGNORE INTO guild_departures (guild_id, noticed_at) VALUES (?, ?)",
                (gid, now.isoformat()),
            )
        for gid in current_guild_ids:
            await db.execute("DELETE FROM guild_departures WHERE guild_id = ?", (gid,))
    return missing


async def settle_departures(
    db: Database, current_guild_ids: set[int], now: datetime
) -> tuple[list[int], set[int]]:
    """At startup: servers the bot has data for but is no longer in were removed while it was
    offline. Their data is deleted right away, as when the bot sees a removal live. If most of the
    servers it has data for seem gone at once, that's more likely a wrong token or a Discord
    problem than real removals, so they wait out the grace period instead (a later
    :func:`purge_departed_guilds` deletes them unless the bot is back in them by then).
    Returns (servers deleted now, servers waiting)."""
    known = await known_guild_ids(db)
    missing = await note_departures(db, current_guild_ids, now)
    if not missing or 2 * len(missing) > len(known):
        return [], missing
    for gid in sorted(missing):
        await purge_guild(db, gid)
        await db.execute("DELETE FROM guild_departures WHERE guild_id = ?", (gid,))
    return sorted(missing), set()


async def purge_departed_guilds(db: Database, now: datetime) -> list[int]:
    cutoff = (now - timedelta(days=DEPARTURE_GRACE_DAYS)).isoformat()
    rows = await db.fetchall("SELECT guild_id FROM guild_departures WHERE noticed_at <= ?", (cutoff,))
    purged = []
    for r in rows:
        await purge_guild(db, r["guild_id"])
        await db.execute("DELETE FROM guild_departures WHERE guild_id = ?", (r["guild_id"],))
        purged.append(r["guild_id"])
    return purged


# ------------------------------------------------------------------ retention


async def purge_old_data(db: Database, now: datetime | None = None) -> PurgeReport:
    """Apply the retention windows from the Privacy Policy."""
    now = now or datetime.now(UTC)
    report = PurgeReport()
    iso = lambda days: (now - timedelta(days=days)).isoformat()  # noqa: E731
    hist = iso(HISTORY_DAYS)
    hist_month = (now - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m")
    activity_hour = (now - timedelta(days=ACTIVITY_DAYS)).strftime("%Y-%m-%dT%H")
    statements = [
        ("activity", "DELETE FROM activity WHERE hour < ?", (activity_hour,)),
        ("legend_events", "DELETE FROM legend_events WHERE occurred_at < ?", (hist,)),
        ("legend_days", "DELETE FROM legend_days WHERE legend_day < ?", (hist[:10],)),
        ("legend_day_ranks", "DELETE FROM legend_day_ranks WHERE legend_day < ?", (hist[:10],)),
        ("legend_promotions", "DELETE FROM legend_promotions WHERE legend_day < ?", (hist[:10],)),
        ("ranked_weeks", "DELETE FROM ranked_weeks WHERE week < ?", (hist[:10],)),
        ("clan_membership_events", "DELETE FROM clan_membership_events WHERE occurred_at < ?", (hist,)),
        ("season_stats", "DELETE FROM season_stats WHERE season_id < ?", (hist[:10],)),
        ("push_events", "DELETE FROM push_events WHERE season_id < ?", (hist[:10],)),  # and their players
        ("clan_games_points", "DELETE FROM clan_games_points WHERE games_id < ?", (hist_month,)),
        ("cwl_star_marks", "DELETE FROM cwl_star_marks WHERE month < ?", (hist_month,)),
        ("battle_marks", "DELETE FROM battle_marks WHERE season_id < ?", (hist[:10],)),
        ("cwl_lookups", "DELETE FROM cwl_lookups WHERE season < ?", (hist_month,)),
        ("raid_members", "DELETE FROM raid_members WHERE start_time < ?", (hist,)),
        ("raid_seasons", "DELETE FROM raid_seasons WHERE start_time < ?", (hist,)),
        ("raid_attacks", "DELETE FROM raid_attacks WHERE start_time < ?", (iso(RAID_ATTACK_DAYS),)),
        ("wars", "DELETE FROM wars WHERE preparation_start < ?", (hist,)),  # cascades to attacks
        (
            "cwl_base_rounds",  # cascades to the round's assignments
            "DELETE FROM cwl_base_rounds WHERE COALESCE(locks_at, prepared_at) < ?",
            (hist,),
        ),
        ("base_usages", "DELETE FROM base_usages WHERE used_at < ?", (hist,)),
        (
            # A linked clan's next read and a push event's standings rest on the clan's last member list.
            "snapshot_cache",
            "DELETE FROM snapshot_cache WHERE key NOT IN (SELECT 'clan:' || clan_tag FROM guild_clans) "
            "AND updated_at < CASE WHEN key IN (SELECT 'clan:' || clan_tag FROM push_events) "
            "THEN ? ELSE ? END",
            (iso(STALE_PLAYER_DAYS), iso(SNAPSHOT_DAYS)),
        ),
        (
            "legend_reminders_sent",
            "DELETE FROM legend_reminders_sent WHERE period < ?",
            (iso(REMINDER_RECORD_DAYS)[:10],),
        ),
        (
            "legend_day_full_ranks",
            "DELETE FROM legend_day_full_ranks WHERE legend_day < ?",
            (iso(FULL_RANK_DAYS)[:10],),
        ),
        (
            # Counted from the last read of any country: when the game can't be reached, all are late.
            "player_country_ranks",
            "DELETE FROM player_country_ranks WHERE fetched_at < "
            "(SELECT date(MAX(fetched_at), ?) FROM player_country_ranks)",
            (f"-{COUNTRY_BOARD_DAYS} days",),
        ),
        (
            "autorole_pending_removals",
            "DELETE FROM autorole_pending_removals WHERE remove_after < ?",
            (iso(PENDING_ROLE_DAYS),),
        ),
        (
            "clan_requirement_notes",
            "DELETE FROM clan_requirement_notes WHERE told_at < ?",
            (iso(REQUIREMENT_DAYS),),
        ),
        (
            "clan_requirement_skips",
            "DELETE FROM clan_requirement_skips WHERE until < ?",  # one for good has no end
            (iso(REQUIREMENT_DAYS),),
        ),
        (
            # Being fine with the leaders ends when somebody leaves, and nobody can take it back after that.
            # (Whoever is in the clan now came back, even if the bot missed it.)
            "clan_requirement_skips",
            "DELETE FROM clan_requirement_skips AS s WHERE what = 'join' AND (SELECT kind = 'leave' AND "
            "occurred_at < ? FROM clan_membership_events AS e WHERE e.player_tag = s.player_tag "
            "AND e.clan_tag = s.clan_tag ORDER BY occurred_at DESC, id DESC LIMIT 1) AND NOT EXISTS "
            "(SELECT 1 FROM players AS p WHERE p.player_tag = s.player_tag AND p.clan_tag = s.clan_tag)",
            (iso(REQUIREMENT_DAYS),),
        ),
        (
            "players",
            "DELETE FROM players WHERE updated_at < ? AND player_tag NOT IN "
            "(SELECT player_tag FROM player_links)",
            (iso(STALE_PLAYER_DAYS),),
        ),
        (
            "player_names",
            "DELETE FROM player_names WHERE player_tag NOT IN (SELECT player_tag FROM players)",
            (),
        ),
        (
            "cwl_star_marks",
            "DELETE FROM cwl_star_marks WHERE player_tag NOT IN (SELECT player_tag FROM players)",
            (),
        ),
        (
            "battle_marks",
            "DELETE FROM battle_marks WHERE player_tag NOT IN (SELECT player_tag FROM players)",
            (),
        ),
    ]
    async with db.batch():
        for table, sql, params in statements:
            report.add(table, await db.execute_rowcount(sql, params))
    return report
