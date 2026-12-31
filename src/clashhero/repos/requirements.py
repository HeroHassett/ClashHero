"""Where clans' requirements are kept: the rules, where leaders read about them, and who's left out."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from clashhero.db import Database
from clashhero.db.database import Row
from clashhero.repos.autoboards import from_iso
from clashhero.repos.requirement_rules import RULES, Kind, clean
from clashhero.utils.seasons import previous_game_season

# What the bot posts in the leaders' channel by itself: a note about new members who are below the rules to
# join, one about members who reached a limit, and a report after each season.
POSTS = ("joins", "limits", "report")
Note = tuple[str, str]  # a player, and what the leaders are told about them


@dataclass(frozen=True)
class Setup:
    """A clan's requirements. One without any is the same as one that was never set up."""

    guild_id: int
    clan_tag: str
    rules: Mapping[str, Any] = field(default_factory=dict)
    channel_id: int | None = None
    posts: Collection[str] = frozenset(POSTS)
    reported_season: str | None = None
    updated_by: int | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class Skip:
    """An account that a clan's rules aren't for: "all" of them, or those to "join"."""

    player_tag: str
    what: str
    until: datetime | None  # None: for good
    added_at: datetime

    def covers(self, joined: datetime | None) -> bool:
        """Whether it still counts for somebody who's a member since then (None: longer than the bot knows).
        Who was fine with the leaders and left isn't when they join again."""
        return self.what == "all" or joined is None or joined <= self.added_at


def _rules(stored: str) -> dict[str, Any]:
    try:
        rules = json.loads(stored)
    except ValueError:
        return {}
    return clean(rules) if isinstance(rules, dict) else {}


def _setup(row: Row) -> Setup:
    return Setup(
        row["guild_id"],
        row["clan_tag"],
        _rules(row["rules"]),
        row["channel_id"],
        frozenset(p for p in POSTS if p in row["posts"].split(",")),
        row["reported_season"],
        row["updated_by"],
        from_iso(row["updated_at"]),
    )


async def get(db: Database, guild_id: int, clan_tag: str) -> Setup:
    row = await db.fetchone(
        "SELECT * FROM clan_requirements WHERE guild_id = ? AND clan_tag = ?", (guild_id, clan_tag)
    )
    return _setup(row) if row else Setup(guild_id, clan_tag)


async def of_server(db: Database, guild_id: int) -> dict[str, Setup]:
    """The server's clans that have rules; a detail isn't one by itself. Those of a clan that was unlinked
    wait until it's back."""
    rows = await db.fetchall(
        "SELECT r.* FROM clan_requirements r JOIN guild_clans g USING (guild_id, clan_tag) "
        "WHERE r.guild_id = ? ORDER BY g.added_at, r.clan_tag",
        (guild_id,),
    )
    setups = map(_setup, rows)
    return {s.clan_tag: s for s in setups if any(RULES[rule].kind is not Kind.DETAIL for rule in s.rules)}


# ------------------------------------------------------------------ setting them up


async def _save(
    db: Database,
    guild_id: int,
    clan_tag: str,
    change: str,
    by: int,
    now: datetime,
    *,
    rules: Mapping[str, Any] | None = None,
    channel_id: int | None = None,
    posts: Collection[str] = POSTS,
    more: Sequence[Any] = (),
) -> None:
    """One statement for each change, so leaders who save at the same time lose nothing. The first one of a
    clan also says that there's no report to post about the season before. ``more``: for ``change``."""
    at, last = now.isoformat(), previous_game_season(now).id
    await db.execute(
        "INSERT INTO clan_requirements "
        "(guild_id, clan_tag, rules, channel_id, posts, reported_season, created_at, updated_by, updated_at) "
        "VALUES (?, ?, json_patch('{}', ?), ?, ?, ?, ?, ?, ?) "
        f"ON CONFLICT (guild_id, clan_tag) DO UPDATE SET {change}, "
        "updated_by = excluded.updated_by, updated_at = excluded.updated_at",
        (
            *(guild_id, clan_tag, json.dumps(dict(rules or {})), channel_id),
            *(",".join(p for p in POSTS if p in posts), last, at, by, at, *more),
        ),
    )


# There's no report about seasons before a clan's first rules, or before its first channel.
_FROM_NOW = (
    "reported_season = CASE WHEN clan_requirements.channel_id IS NULL OR clan_requirements.rules = '{}' "
    "THEN excluded.reported_season ELSE clan_requirements.reported_season END"
)


async def save_rules(
    db: Database, guild_id: int, clan_tag: str, changes: Mapping[str, Any], by: int, now: datetime
) -> None:
    """Set some of the rules; None ends one. The others stay as they are."""
    change = f"{_FROM_NOW}, rules = json_patch(clan_requirements.rules, ?)"
    more = [json.dumps(dict(changes))]
    await _save(db, guild_id, clan_tag, change, by, now, rules=changes, more=more)


async def set_channel(
    db: Database, guild_id: int, clan_tag: str, channel_id: int | None, by: int, now: datetime
) -> None:
    change = f"{_FROM_NOW}, channel_id = excluded.channel_id"
    await _save(db, guild_id, clan_tag, change, by, now, channel_id=channel_id)


async def set_posts(
    db: Database, guild_id: int, clan_tag: str, posts: Collection[str], by: int, now: datetime
) -> None:
    await _save(db, guild_id, clan_tag, "posts = excluded.posts", by, now, posts=posts)


async def copy(db: Database, guild_id: int, source: str, target: str, by: int, now: datetime) -> None:
    """Give a clan another one's rules in place of its own, and its channel if it has none yet."""
    theirs = await get(db, guild_id, source)
    change = (
        f"rules = excluded.rules, {_FROM_NOW}, "
        "posts = CASE WHEN clan_requirements.channel_id IS NULL THEN excluded.posts "
        "ELSE clan_requirements.posts END, "
        "channel_id = COALESCE(clan_requirements.channel_id, excluded.channel_id)"
    )
    given = {"rules": theirs.rules, "channel_id": theirs.channel_id, "posts": theirs.posts}
    await _save(db, guild_id, target, change, by, now, **given)


async def delete(db: Database, guild_id: int, clan_tag: str) -> None:
    async with db.batch():
        for table in ("clan_requirements", "clan_requirement_skips", "clan_requirement_notes"):
            await db.execute(f"DELETE FROM {table} WHERE guild_id = ? AND clan_tag = ?", (guild_id, clan_tag))


# ------------------------------------------------------------------ accounts left out


async def skips(db: Database, guild_id: int, clan_tag: str, at: datetime) -> dict[str, Skip]:
    """Whom the rules aren't for at a time: now, or right before the end of a season that's over. Whoever is
    left out for a season isn't in the one before. Being left out of all of them is what counts for somebody
    who is also excused from those to join."""
    rows = await db.fetchall(
        "SELECT player_tag, what, until, added_at FROM clan_requirement_skips "
        "WHERE guild_id = ? AND clan_tag = ? AND (until IS NULL OR (added_at <= ? AND until > ?)) "
        "ORDER BY what = 'all', added_at, player_tag",
        (guild_id, clan_tag, at.isoformat(), at.isoformat()),
    )
    return {
        r["player_tag"]: Skip(r["player_tag"], r["what"], from_iso(r["until"]), from_iso(r["added_at"]))
        for r in rows
    }


async def skip(
    db: Database,
    guild_id: int,
    clan_tag: str,
    player_tags: Collection[str],
    what: str,
    until: datetime | None,
    by: int,
    now: datetime,
) -> None:
    """With an end it counts from ``now`` on: for a season that's over, that's a time in it. It takes the
    place of what was said about the same time before, not about another season."""
    end, since = until and until.isoformat(), now.isoformat()
    rows = [(guild_id, clan_tag, tag, what, end, by, since) for tag in player_tags]
    async with db.batch():
        await db.executemany(
            "DELETE FROM clan_requirement_skips WHERE guild_id = ?1 AND clan_tag = ?2 AND player_tag = ?3 "
            "AND what = ?4 AND (until IS NULL OR until > ?7) AND (?5 IS NULL OR added_at < ?5)",
            rows,
        )
        await db.executemany(
            "INSERT OR REPLACE INTO clan_requirement_skips "
            "(guild_id, clan_tag, player_tag, what, until, added_by, added_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


async def unskip(db: Database, guild_id: int, clan_tag: str, player_tag: str) -> None:
    """The rules are for them again, all of them."""
    await db.execute(
        "DELETE FROM clan_requirement_skips WHERE guild_id = ? AND clan_tag = ? AND player_tag = ?",
        (guild_id, clan_tag, player_tag),
    )


async def leave_out(
    db: Database,
    guild_id: int,
    clan_tag: str,
    added: Collection[str],
    removed: Collection[str],
    by: int,
    now: datetime,
) -> None:
    """Change the list of accounts that are left out of all rules for good."""
    async with db.batch():
        await db.executemany(
            "DELETE FROM clan_requirement_skips WHERE guild_id = ? AND clan_tag = ? AND player_tag = ? "
            "AND what = 'all' AND until IS NULL",
            [(guild_id, clan_tag, tag) for tag in removed],
        )
        await skip(db, guild_id, clan_tag, added, "all", None, by, now)


# ------------------------------------------------------------------ what's posted by itself


async def wanting(db: Database, post: str) -> list[Setup]:
    """The clans whose leaders have a channel and want this kind of post there."""
    rows = await db.fetchall(
        "SELECT r.* FROM clan_requirements r JOIN guild_clans g USING (guild_id, clan_tag) "
        "WHERE r.channel_id IS NOT NULL ORDER BY r.guild_id, g.added_at, r.clan_tag"
    )
    return [s for s in map(_setup, rows) if s.rules and post in s.posts]


async def asked_about_leagues(db: Database) -> list[str]:
    """The members of all clans with a rule about leagues. Whoever the bot knows for the shortest time comes
    first: their past weeks are missing."""
    rows = await db.fetchall("SELECT * FROM clan_requirements JOIN guild_clans USING (guild_id, clan_tag)")
    clans = {s.clan_tag for s in map(_setup, rows) if "league" in s.rules}
    players = await db.fetchall(
        "SELECT player_tag FROM players WHERE clan_tag IN (SELECT value FROM json_each(?)) "
        "ORDER BY rowid DESC",
        (json.dumps(sorted(clans)),),
    )
    return [r["player_tag"] for r in players]


async def due_reports(db: Database, season_id: str) -> list[Setup]:
    """Whose report about a season hasn't gone out."""
    return [s for s in await wanting(db, "report") if s.reported_season != season_id]


async def claim_report(db: Database, setup: Setup, season_id: str) -> bool:
    """Before it's posted, so that it goes out once. False: somebody else did."""
    return await _swap_season(db, setup, setup.reported_season, season_id)


async def release_report(db: Database, setup: Setup, season_id: str) -> None:
    """Discord couldn't take it: it's due again."""
    await _swap_season(db, setup, season_id, setup.reported_season)


async def _swap_season(db: Database, setup: Setup, was: str | None, season_id: str | None) -> bool:
    changed = await db.execute_rowcount(
        "UPDATE clan_requirements SET reported_season = ? "
        "WHERE guild_id = ? AND clan_tag = ? AND reported_season IS ?",
        (season_id, setup.guild_id, setup.clan_tag, was),
    )
    return changed == 1


async def untold(db: Database, guild_id: int, clan_tag: str, notes: Sequence[Note]) -> list[Note]:
    """Those of the notes that the leaders haven't had yet."""
    rows = await db.fetchall(
        "SELECT player_tag, what FROM clan_requirement_notes WHERE guild_id = ? AND clan_tag = ?",
        (guild_id, clan_tag),
    )
    had = {(r["player_tag"], r["what"]) for r in rows}
    return [note for note in notes if note not in had]


async def told(db: Database, guild_id: int, clan_tag: str, notes: Sequence[Note], now: datetime) -> None:
    """Tick notes off, once Discord has them."""
    await db.executemany(
        "INSERT OR IGNORE INTO clan_requirement_notes (guild_id, clan_tag, player_tag, what, told_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(guild_id, clan_tag, tag, what, now.isoformat()) for tag, what in notes],
    )
