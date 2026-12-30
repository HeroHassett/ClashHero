"""Roster queries and pure roster logic (eligibility, tag parsing, ping targets, sorting,
signup deadlines, auto-ping windows)."""

from __future__ import annotations

import re
from collections.abc import Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Generic, NamedTuple, TypeVar

from clashhero.db.database import Database, Row
from clashhero.repos.roster_weights import ScoringSetting, encode
from clashhero.utils.csv_file import csv_time, to_csv
from clashhero.utils.ranked import trophy_order
from clashhero.utils.tags import is_valid_tag, normalize_tag, player_links_to_tags

T = TypeVar("T")

CATEGORIES = ("cwl", "war", "esports", "trophy")
# (name, managers only) for a new roster's groups. Self signups go to the first group players
# may pick; a CWL roster asks players for their availability and leaves the lineup (Confirmed,
# Rotators, Substitutes) to roster managers.
DEFAULT_GROUPS: tuple[tuple[str, bool], ...] = (("Confirmed", False), ("Substitute", False))
CWL_GROUPS: tuple[tuple[str, bool], ...] = (
    ("Confirmed", True),
    ("Rotators", True),
    ("Substitutes", True),
    ("Available all 7 days", False),
    ("Available to sub", False),
    ("Not participating", False),
)
MAX_GROUPS = 20
SUBSTITUTE_NAMES = ("substitute", "substitutes", "subs", "sub")
# In the team of a CWL roster, but not in its first war: they take turns with the others later.
ROTATORS = "Rotators"
ROTATOR_NAMES = ("rotators", "rotator", "rotation", "rotations")
# A group by this name (any case) holds players who said they're sitting this one out: they
# don't get the roster role, don't take a slot (max_members, the per-player limit, "N signed
# up"), and aren't pinged as "everyone" or "missing"; an explicit ping of the group reaches them.
NOT_PARTICIPATING = "not participating"
# A group by this name (any case) holds players who only offered to step in. They are signed up like
# everybody else; /roster suggest marks them, so that a leader sees it before confirming one.
AVAILABLE_TO_SUB = "available to sub"
# What else a group for backups can be called: who only signed up to sub, or for fewer than 7 days.
_BACKUP = re.compile(
    r"\b(?:subs?|substitutes?|back[- ]?ups?|reserves?|bench|stand[- ]?(?:by|ins?))\b"
    r"|\b(?:some|few|part(?:ial(?:ly)?|[- ]time))\b"
    r"|(?:<|\b(?:less than|fewer than|under|not all))\s*7\b"
    r"|\b[1-6]\s*(?:(?:-|–|to|or)\s*[1-7]\s*|\+\s*)?days?\b"
    r"|\b[1-6]\s*(?:/|(?:out )?of)\s*7\b"
)
# SQL: the signup ``m`` (a roster_members row) isn't in a "Not participating" group.
PARTICIPATING_SQL = (
    "NOT EXISTS (SELECT 1 FROM roster_groups np WHERE np.id = m.group_id "
    f"AND LOWER(TRIM(np.name)) = '{NOT_PARTICIPATING}')"
)
SORT_OPTIONS = {
    "th_heroes": "Town Hall + heroes",
    "th": "Town Hall",
    "heroes": "Heroes",
    "trophies": "Trophies",
    "name": "Player name",
    "signup_time": "Signup time",
}
PING_OPTIONS = ("unregistered", "missing", "everyone")
# A posted roster whose start is this long ago is history: the 5-minute refresh leaves it alone.
POST_REFRESH_DAYS = 7
# How long what a roster is for takes: a day of preparation and one of battle, else a week, like CWL.
LASTS = {"war": timedelta(hours=47)}
A_WEEK = timedelta(days=7)

_EDITABLE = frozenset(
    {
        "clan_tag",
        "name",
        "category",
        "max_members",
        "min_th",
        "max_th",
        "min_heroes",
        "max_accounts_per_user",
        "allow_unlinked",
        "allow_multi_signup",
        "allow_group_selection",
        "role_id",
        "sort_by",
        "start_time",
        "end_time",
        "color",
        "closed",
        "channel_id",
        "message_id",
        "autoping_start_hours",
        "autoping_end_hours",
        "autoping_message",
        "autoping_channel_id",
        "autoping_start_sent",
        "autoping_end_sent",
        "scoring_preset",
        "scoring_weights",
    }
)
# A clone starts without the auto-ping: with it, everybody who hasn't answered would be pinged twice.
_CLONE_COLUMNS = sorted(
    k for k in _EDITABLE - {"name", "channel_id", "message_id", "closed"} if not k.startswith("autoping_")
)
AUTOPING_KINDS = ("start", "end")


def default_groups(category: str) -> tuple[tuple[str, bool], ...]:
    return CWL_GROUPS if category == "cwl" else DEFAULT_GROUPS


def is_not_participating(group_name: str | None) -> bool:
    """The group is the "Not participating" one (see ``NOT_PARTICIPATING``)."""
    return (group_name or "").strip().lower() == NOT_PARTICIPATING


def is_available_to_sub(group_name: str | None) -> bool:
    """The group is the "Available to sub" one (see ``AVAILABLE_TO_SUB``)."""
    return (group_name or "").strip().lower() == AVAILABLE_TO_SUB


def is_backup(answer: str | None) -> bool:
    """Players who gave this answer (a group's name) can't play all 7 days of a CWL, or only offered to
    step in: the ones to pick a CWL roster's substitutes from."""
    return _BACKUP.search((answer or "").strip().lower()) is not None


def only_backup(roster: Mapping[str, Any], member: Mapping[str, Any]) -> bool:
    """A signup row (with ``group_name`` and ``answer``) of somebody who only offered to step in, or on a
    CWL roster not for all days."""
    if roster["category"] == "cwl":
        return is_backup(_get(member, "answer"))
    return is_available_to_sub(_get(member, "group_name"))


def participates(member: Mapping[str, Any]) -> bool:
    """A signup row (with ``group_name``) that takes part: not in "Not participating"."""
    return not is_not_participating(_get(member, "group_name"))


# ------------------------------------------------------------------ pure helpers

_TOKEN = re.compile(r"[#A-Za-z0-9]+")


def parse_tags(text: str) -> list[str]:
    """Extract valid player tags from free text ("#ABC, def | #GHI", newline lists, the game's links
    to players, etc.). Keeps first-seen order and drops duplicates/invalid tokens."""
    out: list[str] = []
    for token in _TOKEN.findall(player_links_to_tags(text or "")):
        tag = normalize_tag(token)
        if is_valid_tag(tag) and len(tag) >= 4 and tag not in out:
            out.append(tag)
    return out


@dataclass(frozen=True)
class Edits:
    """What a manager changed in the lists of a roster's groups: who was deleted, who goes where (tag →
    group) and who stands in more than one list."""

    removed: tuple[str, ...]
    placed: Mapping[str, int]
    twice: tuple[str, ...]


def read_edits(start: Mapping[str, int], lists: Mapping[int, Iterable[str]]) -> Edits:
    """Compare the ``lists`` a manager sent back (group → tags) with ``start``, who was in which group when
    they opened them: whoever signed up since isn't in it, so nobody is removed unseen. A player in two
    lists was copied rather than moved, so the one they weren't in before counts."""
    wanted: dict[str, list[int]] = {}
    for gid, tags in lists.items():
        for tag in dict.fromkeys(tags):
            wanted.setdefault(tag, []).append(gid)
    goes = {tag: next((g for g in gids if g != start.get(tag)), gids[0]) for tag, gids in wanted.items()}
    return Edits(
        removed=tuple(tag for tag in start if tag not in goes),
        placed={tag: gid for tag, gid in goes.items() if gid != start.get(tag)},
        twice=tuple(tag for tag, gids in wanted.items() if len(gids) > 1),
    )


class Reason(str):
    """Why one player can't be on a roster ("needs TH14+ (is TH12)"), with the ``heading`` for
    several with the same reason ("Town Hall below 14"; default: the text itself). Both may hold a
    roster's name: escape them when shown."""

    heading: str

    def __new__(cls, text: str, heading: str = "") -> Reason:
        reason = super().__new__(cls, text)
        reason.heading = heading or text[:1].upper() + text[1:]
        return reason


NOT_LINKED = Reason("not linked to a Discord user")
SITS_OUT = Reason("signed up as not participating", "Not participating")


def check_eligibility(roster: Mapping[str, Any], town_hall: int | None, heroes: int | None) -> Reason | None:
    """Reason the account can't join, or None if it can."""
    th = town_hall or 0
    low, high, levels = roster["min_th"], roster["max_th"], roster["min_heroes"]
    if low and th < low:
        return Reason(f"needs TH{low}+ (is TH{th})", f"Town Hall below {low}")
    if high and th > high:
        return Reason(f"max TH{high} (is TH{th})", f"Town Hall above {high}")
    if levels and (heroes or 0) < levels:
        text = f"needs {levels}+ combined hero levels (has {heroes or 0})"
        return Reason(text, f"Fewer than {levels} hero levels")
    return None


def compute_ping_targets(
    option: str,
    members: Sequence[Mapping[str, Any]],
    clan_member_tags: Iterable[str],
    links: Mapping[str, int],
    group_id: int | None = None,
) -> set[int]:
    """Discord user ids to ping: of whoever has each account now, else of whoever signed it up.

    - ``group_id`` given: everyone signed up in that group (overrides ``option``)
    - unregistered: linked members of the clan who aren't signed up (pass only the clan members
      who could sign up; see ``_roster_views.unregistered_targets``). A "Not participating"
      signup has answered, so it isn't pinged here.
    - missing: signed-up accounts that aren't currently in the clan
    - everyone: everyone signed up
    "missing" and "everyone" leave out "Not participating" signups (``members`` rows carry
    ``group_name``).
    """
    clan_tags = set(clan_member_tags)
    signed = {m["player_tag"] for m in members}

    def uid(m: Mapping[str, Any]) -> int | None:
        return links.get(m["player_tag"]) or m["user_id"]

    if group_id is not None:
        return {u for m in members if m["group_id"] == group_id and (u := uid(m))}
    if option == "unregistered":
        return {links[t] for t in clan_tags - signed if t in links}
    taking_part = [m for m in members if participates(m)]
    if option == "missing":
        return {u for m in taking_part if m["player_tag"] not in clan_tags and (u := uid(m))}
    if option == "everyone":
        return {u for m in taking_part if (u := uid(m))}
    raise ValueError(f"Unknown ping option {option!r}")


def _get(m: Mapping[str, Any], key: str) -> Any:
    return m[key] if key in m.keys() else None


def sort_members(members: Sequence[Mapping[str, Any]], sort_by: str) -> list[Mapping[str, Any]]:
    def th(m):
        return m["town_hall"] or 0

    def heroes(m):
        return m["heroes_total"] or 0

    def trophies(m):
        return trophy_order(_get(m, "league"), _get(m, "trophies"))

    keys = {
        "th_heroes": lambda m: (-th(m), -heroes(m), (m["name"] or "").lower()),
        "th": lambda m: (-th(m), (m["name"] or "").lower()),
        "heroes": lambda m: (-heroes(m), (m["name"] or "").lower()),
        "trophies": lambda m: (*trophies(m), (m["name"] or "").lower()),
        "name": lambda m: ((m["name"] or "").lower(),),
        "signup_time": lambda m: (m["signed_up_at"],),
    }
    return sorted(members, key=keys.get(sort_by, keys["th_heroes"]))


def members_csv(members: Sequence[Mapping[str, Any]], names: Mapping[int, str]) -> bytes:
    """``names``: Discord user ID -> name, of the people in the server. As in ``/export users``, the file
    names nobody else: the player stays in it without their user."""
    cols = ["player_tag", "name", "town_hall", "heroes_total", "trophies", "group"]
    return to_csv(
        [*cols, "discord_user_id", "discord_name", "signed_up_at"],
        [
            (
                m["player_tag"],
                m["name"],
                m["town_hall"] or "",
                m["heroes_total"] or "",
                m["trophies"],
                m["group_name"],
                m["user_id"] if m["user_id"] in names else "",
                names.get(m["user_id"], ""),
                csv_time(m["signed_up_at"]),
            )
            for m in members
        ],
    )


def as_dt(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def deadline_passed(roster: Mapping[str, Any], now: datetime) -> bool:
    """The roster's signup deadline (end_time) is set and has passed."""
    end = as_dt(_get(roster, "end_time"))
    return end is not None and now >= end


def signups_open(roster: Mapping[str, Any], now: datetime) -> bool:
    """Players can sign up or opt out themselves: not closed and before the deadline."""
    return not _get(roster, "closed") and not deadline_passed(roster, now)


def post_is_live(roster: Mapping[str, Any], now: datetime) -> bool:
    """A posted roster still worth keeping up to date (it didn't start over a week ago)."""
    start = as_dt(_get(roster, "start_time"))
    return start is None or now - start < timedelta(days=POST_REFRESH_DAYS)


def same_time(roster: Mapping[str, Any], other: Mapping[str, Any], now: datetime) -> bool:
    """Whether two rosters of a category are for the same CWL, war or push, so that an account can only
    be on one of them. Each counts by its start, or by its deadline without one. Without both, ``other``
    can be for any time, and ``roster`` for any that isn't over."""
    mine, theirs = (as_dt(_get(r, "start_time") or _get(r, "end_time")) for r in (roster, other))
    if theirs is None:
        return True
    lasts = LASTS.get(roster["category"], A_WEEK)
    return abs(mine - theirs) < lasts if mine else now - theirs < lasts


def format_hours(hours: float) -> str:
    """1.5 -> '1h30m', 0.25 -> '15m', 24 -> '24h'."""
    minutes = round(hours * 60)
    h, m = divmod(minutes, 60)
    return (f"{h}h" if h else "") + (f"{m}m" if m else "") or "0m"


def autoping_at(roster: Mapping[str, Any], kind: str) -> datetime | None:
    """When the auto-ping before the roster's start or deadline (``kind``) is due, or None when it's off
    or that time isn't set."""
    hours, when = _get(roster, f"autoping_{kind}_hours"), as_dt(_get(roster, f"{kind}_time"))
    return when - timedelta(hours=hours) if hours and when else None


def autoping_ahead(roster: Mapping[str, Any], kind: str, now: datetime) -> bool:
    """That auto-ping can still go out: its time hasn't passed or been pinged for yet, and signups are
    open when it's due (closed rosters never ping)."""
    due, when = autoping_at(roster, kind), _get(roster, f"{kind}_time")
    if due is None or now >= as_dt(when) or _get(roster, f"autoping_{kind}_sent") == when:
        return False
    return signups_open(roster, max(now, due))


def autoping_due(roster: Mapping[str, Any], now: datetime) -> list[tuple[str, str]]:
    """(kind, time) pairs whose auto-ping window is open: ``now`` is within the configured hours
    before the roster's start/end time, and the ping can go out."""
    return [
        (kind, roster[f"{kind}_time"])
        for kind in AUTOPING_KINDS
        if autoping_ahead(roster, kind, now) and autoping_at(roster, kind) <= now
    ]


def describe_autoping(roster: Mapping[str, Any], now: datetime | None = None) -> str | None:
    """Human summary of the auto-ping setting, or None when it's off. ``now``: only the pings that can
    still go out."""
    parts = [
        f"{format_hours(roster[f'autoping_{kind}_hours'])} before {what}"
        for kind, what in (("end", "signups close"), ("start", "start"))
        if _get(roster, f"autoping_{kind}_hours") and (now is None or autoping_ahead(roster, kind, now))
    ]
    if not parts:
        return None
    return "Auto-ping unregistered members " + " and ".join(parts)


def th_limits_error(min_th: int | None, max_th: int | None) -> str | None:
    if min_th and max_th and min_th > max_th:
        return f"The minimum Town Hall ({min_th}) is above the maximum ({max_th})."
    return None


# ------------------------------------------------------------------ rosters


async def create_roster(db: Database, guild_id: int, clan_tag: str, name: str, **opts: Any) -> int:
    bad = set(opts) - _EDITABLE
    if bad:
        raise ValueError(f"Unknown roster fields: {sorted(bad)}")
    cols = {"guild_id": guild_id, "clan_tag": clan_tag, "name": name, **opts}
    async with db.batch():
        rid = await db.execute(
            f"INSERT INTO rosters ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            cols.values(),
        )
        for i, (g, managers_only) in enumerate(default_groups(opts.get("category", "cwl"))):
            await db.execute(
                "INSERT INTO roster_groups (roster_id, name, position, managers_only) VALUES (?, ?, ?, ?)",
                (rid, g, i, int(managers_only)),
            )
    return rid


async def get_roster(db: Database, roster_id: int) -> Row | None:
    return await db.fetchone("SELECT * FROM rosters WHERE id = ?", (roster_id,))


async def get_roster_by_name(db: Database, guild_id: int, name: str) -> Row | None:
    return await db.fetchone(
        "SELECT * FROM rosters WHERE guild_id = ? AND name = ? COLLATE NOCASE", (guild_id, name)
    )


async def list_rosters(
    db: Database, guild_id: int, clan_tag: str | None = None, category: str | None = None
) -> list[Row]:
    """The server's rosters; ``member_count`` is the signups that take a slot (see
    ``signed_up_count``)."""
    sql = (
        "SELECT r.*, (SELECT COUNT(*) FROM roster_members m WHERE m.roster_id = r.id "
        f"AND {PARTICIPATING_SQL}) AS member_count, "
        "c.name AS clan_name FROM rosters r LEFT JOIN clans c ON c.clan_tag = r.clan_tag "
        "WHERE r.guild_id = ?"
    )
    params: list[Any] = [guild_id]
    if clan_tag:
        sql += " AND r.clan_tag = ?"
        params.append(clan_tag)
    if category:
        sql += " AND r.category = ?"
        params.append(category)
    return await db.fetchall(sql + " ORDER BY r.created_at, r.id", params)


async def update_roster(db: Database, roster_id: int, **fields: Any) -> None:
    bad = set(fields) - _EDITABLE
    if bad:
        raise ValueError(f"Unknown roster fields: {sorted(bad)}")
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    await db.execute(f"UPDATE rosters SET {sets} WHERE id = ?", (*fields.values(), roster_id))


async def clone_roster(db: Database, roster_id: int, new_name: str, *, now: datetime | None = None) -> int:
    """Copy settings and groups (not members) into a new roster. Start / end times that have
    already passed aren't copied (the clone would close at once)."""
    src = await get_roster(db, roster_id)
    if src is None:
        raise ValueError("Roster not found")
    now = now or datetime.now(UTC)
    cols = ", ".join(_CLONE_COLUMNS)
    async with db.batch():
        new_id = await db.execute(
            f"INSERT INTO rosters (guild_id, name, {cols}) "
            f"SELECT guild_id, ?, {cols} FROM rosters WHERE id = ?",
            (new_name, roster_id),
        )
        await db.execute(
            "INSERT INTO roster_groups (roster_id, name, position, managers_only) "
            "SELECT ?, name, position, managers_only FROM roster_groups WHERE roster_id = ?",
            (new_id, roster_id),
        )
        stale = {f"{k}_time": None for k in AUTOPING_KINDS if (t := as_dt(src[f"{k}_time"])) and t <= now}
        await update_roster(db, new_id, **stale)
    return new_id


async def delete_roster(db: Database, roster_id: int) -> None:
    await db.execute("DELETE FROM rosters WHERE id = ?", (roster_id,))


async def posted_rosters(db: Database) -> list[Row]:
    """Every roster with a live post (for the periodic refresh)."""
    return await db.fetchall("SELECT * FROM rosters WHERE message_id IS NOT NULL AND channel_id IS NOT NULL")


async def rosters_past_deadline(db: Database, now: datetime) -> list[Row]:
    """Open rosters whose signup deadline has passed (to close them)."""
    rows = await db.fetchall("SELECT * FROM rosters WHERE closed = 0 AND end_time IS NOT NULL")
    return [r for r in rows if deadline_passed(r, now)]


# ------------------------------------------------------------------ groups


async def list_groups(db: Database, roster_id: int) -> list[Row]:
    return await db.fetchall(
        "SELECT * FROM roster_groups WHERE roster_id = ? ORDER BY position, id", (roster_id,)
    )


async def get_group(db: Database, group_id: int) -> Row | None:
    return await db.fetchone("SELECT * FROM roster_groups WHERE id = ?", (group_id,))


async def get_group_by_name(db: Database, roster_id: int, name: str) -> Row | None:
    return await db.fetchone(
        "SELECT * FROM roster_groups WHERE roster_id = ? AND name = ? COLLATE NOCASE", (roster_id, name)
    )


async def place_groups(db: Database, roster_id: int) -> list[Row]:
    """The groups a signup can go to without anybody choosing one. Not "Not participating", even where
    it comes first (a leader's own groups stand after it): that's an answer, for people to give."""
    return [g for g in await list_groups(db, roster_id) if not is_not_participating(g["name"])]


async def default_group_id(db: Database, roster_id: int) -> int | None:
    """Where a roster manager's add goes without a group: the first group."""
    return next((g["id"] for g in await place_groups(db, roster_id)), None)


async def self_group_id(db: Database, roster_id: int) -> int | None:
    """Where a player's own signup goes without a group: the first group players may pick (None
    when every group is for managers only, so the signup is shown ungrouped)."""
    return next((g["id"] for g in await place_groups(db, roster_id) if not g["managers_only"]), None)


async def create_group(
    db: Database, roster_id: int, name: str, *, managers_only: bool = False, after: int | None = None
) -> int:
    """Add a group at the end, or right ``after`` another one."""
    async with db.batch():
        if after is None:
            pos = await db.fetchval(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM roster_groups WHERE roster_id = ?",
                (roster_id,),
                0,
            )
        else:
            pos = 1 + await db.fetchval("SELECT position FROM roster_groups WHERE id = ?", (after,), -1)
            await db.execute(
                "UPDATE roster_groups SET position = position + 1 WHERE roster_id = ? AND position >= ?",
                (roster_id, pos),
            )
        return await db.execute(
            "INSERT INTO roster_groups (roster_id, name, position, managers_only) VALUES (?, ?, ?, ?)",
            (roster_id, name, pos, int(managers_only)),
        )


async def rename_group(db: Database, group_id: int, name: str) -> None:
    await db.execute("UPDATE roster_groups SET name = ? WHERE id = ?", (name, group_id))


async def set_group_managers_only(db: Database, group_id: int, managers_only: bool) -> None:
    await db.execute(
        "UPDATE roster_groups SET managers_only = ? WHERE id = ?", (int(managers_only), group_id)
    )


async def delete_group(db: Database, group_id: int) -> None:
    """Members of a deleted group fall back to no group (shown as ungrouped)."""
    await db.execute("DELETE FROM roster_groups WHERE id = ?", (group_id,))


async def group_counts(db: Database, roster_id: int) -> dict[int | None, int]:
    rows = await db.fetchall(
        "SELECT group_id, COUNT(*) AS n FROM roster_members WHERE roster_id = ? GROUP BY group_id",
        (roster_id,),
    )
    return {r["group_id"]: r["n"] for r in rows}


# ------------------------------------------------------------------ members


async def add_member(
    db: Database,
    roster_id: int,
    player_tag: str,
    *,
    user_id: int | None,
    group_id: int | None,
    name: str | None,
    town_hall: int | None,
    heroes_total: int | None,
    placed_by_manager: bool = False,
) -> bool:
    """Sign an account up. Returns True if newly added. Signing up an account that's already on
    the roster only refreshes its details: its group stays (see ``set_member_group``)."""
    existed = await db.fetchval(
        "SELECT 1 FROM roster_members WHERE roster_id = ? AND player_tag = ?", (roster_id, player_tag)
    )
    await db.execute(
        "INSERT INTO roster_members (roster_id, player_tag, user_id, group_id, name, town_hall, "
        "heroes_total, placed_by_manager) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (roster_id, player_tag) DO UPDATE SET "
        "user_id = COALESCE(excluded.user_id, roster_members.user_id), "
        "name = COALESCE(excluded.name, roster_members.name), "
        "town_hall = COALESCE(excluded.town_hall, roster_members.town_hall), "
        "heroes_total = COALESCE(excluded.heroes_total, roster_members.heroes_total)",
        (roster_id, player_tag, user_id, group_id, name, town_hall, heroes_total, int(placed_by_manager)),
    )
    return not existed


async def set_member_group(
    db: Database, roster_id: int, player_tag: str, group_id: int | None, *, by_manager: bool
) -> bool:
    """Put a signup in another group. A manager's choice is remembered so the player can't undo
    it by signing up again, and so is the answer it takes the place of: the group they were in, if
    players can choose that one."""
    return (
        await db.execute_rowcount(
            "UPDATE roster_members SET answer_group_id = COALESCE((SELECT g.id FROM roster_groups g "
            "WHERE g.id = roster_members.group_id AND g.managers_only = 0), answer_group_id), "
            "group_id = ?, placed_by_manager = ? WHERE roster_id = ? AND player_tag = ?",
            (group_id, int(by_manager), roster_id, player_tag),
        )
        > 0
    )


async def remove_member(db: Database, roster_id: int, player_tag: str) -> bool:
    return (
        await db.execute_rowcount(
            "DELETE FROM roster_members WHERE roster_id = ? AND player_tag = ?", (roster_id, player_tag)
        )
        > 0
    )


async def get_member(db: Database, roster_id: int, player_tag: str) -> Row | None:
    return await db.fetchone(
        "SELECT * FROM roster_members WHERE roster_id = ? AND player_tag = ?", (roster_id, player_tag)
    )


async def move_member(
    db: Database,
    roster_id: int,
    player_tag: str,
    *,
    to_roster_id: int,
    group_id: int | None,
    by_manager: bool = True,
) -> bool:
    """Move a signup to another roster and/or group, as a manager's placement. Without ``by_manager``
    it stays the player's own: when they signed up, and whether they can change the group. What they
    answered goes along, where the other roster has a group called the same. Returns False if it isn't
    on ``roster_id``."""
    row = await get_member(db, roster_id, player_tag)
    if row is None:
        return False
    if to_roster_id == roster_id:
        return await set_member_group(db, roster_id, player_tag, group_id, by_manager=by_manager)
    async with db.batch():
        await remove_member(db, roster_id, player_tag)
        await remove_member(db, to_roster_id, player_tag)
        await add_member(
            db,
            to_roster_id,
            player_tag,
            user_id=row["user_id"],
            group_id=group_id,
            name=row["name"],
            town_hall=row["town_hall"],
            heroes_total=row["heroes_total"],
            placed_by_manager=by_manager or bool(row["placed_by_manager"]),
        )
        await db.execute(
            "UPDATE roster_members SET answer_group_id = (SELECT there.id FROM roster_groups here "
            "JOIN roster_groups there ON there.roster_id = ? AND there.name = here.name COLLATE NOCASE "
            "WHERE here.id = COALESCE((SELECT g.id FROM roster_groups g WHERE g.id = ? "
            "AND g.managers_only = 0), ?)) WHERE roster_id = ? AND player_tag = ? "
            "AND group_id IN (SELECT id FROM roster_groups WHERE managers_only = 1)",
            (to_roster_id, row["group_id"], row["answer_group_id"], to_roster_id, player_tag),
        )
        if not by_manager:
            await db.execute(
                "UPDATE roster_members SET signed_up_at = ? WHERE roster_id = ? AND player_tag = ?",
                (row["signed_up_at"], to_roster_id, player_tag),
            )
    return True


async def list_members(db: Database, roster_id: int) -> list[Row]:
    """Signups joined with live player data (falling back to the signup snapshot), group names, their
    ``answer`` (the group they chose, or the one a manager added them to without one) and whether each
    account is in the roster's clan: ``in_clan`` is 1 / 0, or None when it isn't known (the clan or
    player isn't tracked); ``left_clan`` is 1 when it was seen leaving."""
    return await db.fetchall(
        "SELECT m.roster_id, m.player_tag, m.group_id, m.answer_group_id, m.signed_up_at, "
        "m.placed_by_manager, m.locked, "
        "COALESCE(m.user_id, l.discord_user_id) AS user_id, "
        "COALESCE(p.name, m.name) AS name, COALESCE(p.town_hall, m.town_hall) AS town_hall, "
        "COALESCE(p.heroes_total, m.heroes_total) AS heroes_total, p.trophies, p.league, p.clan_tag, "
        "g.name AS group_name, g.position AS group_position, g.managers_only, "
        "CASE WHEN g.managers_only = 0 THEN g.name ELSE COALESCE(a.name, g.name) END AS answer, "
        "CASE WHEN c.clan_tag IS NULL OR p.player_tag IS NULL THEN NULL "
        "     WHEN p.clan_tag = r.clan_tag THEN 1 ELSE 0 END AS in_clan, "
        "EXISTS (SELECT 1 FROM clan_membership_events e WHERE e.player_tag = m.player_tag "
        "        AND e.clan_tag = r.clan_tag AND e.kind = 'leave') AS left_clan "
        "FROM roster_members m JOIN rosters r ON r.id = m.roster_id "
        "LEFT JOIN players p ON p.player_tag = m.player_tag "
        "LEFT JOIN player_links l ON l.player_tag = m.player_tag "
        "LEFT JOIN roster_groups g ON g.id = m.group_id "
        "LEFT JOIN roster_groups a ON a.id = m.answer_group_id "
        "LEFT JOIN clans c ON c.clan_tag = r.clan_tag WHERE m.roster_id = ?",
        (roster_id,),
    )


async def clear_members(db: Database, roster_id: int) -> int:
    return await db.execute_rowcount("DELETE FROM roster_members WHERE roster_id = ?", (roster_id,))


async def count_user_accounts(db: Database, roster_id: int, user_id: int) -> int:
    """The user's accounts on the roster that count toward the per-player limit (not the "Not
    participating" ones)."""
    return await db.fetchval(
        "SELECT COUNT(*) FROM roster_members m LEFT JOIN player_links l ON l.player_tag = m.player_tag "
        f"WHERE m.roster_id = ? AND COALESCE(m.user_id, l.discord_user_id) = ? AND {PARTICIPATING_SQL}",
        (roster_id, user_id),
        0,
    )


async def user_has_accounts(db: Database, roster_id: int, user_id: int) -> bool:
    return await count_user_accounts(db, roster_id, user_id) > 0


async def user_keeps_role(db: Database, guild_id: int, role_id: int, user_id: int) -> bool:
    """The user still has an account taking part (not "Not participating") on some roster of the
    server that gives ``role_id`` (two rosters can share a role)."""
    return bool(
        await db.fetchval(
            "SELECT 1 FROM roster_members m JOIN rosters r ON r.id = m.roster_id "
            "LEFT JOIN player_links l ON l.player_tag = m.player_tag "
            "WHERE r.guild_id = ? AND r.role_id = ? AND COALESCE(m.user_id, l.discord_user_id) = ? "
            f"AND {PARTICIPATING_SQL} LIMIT 1",
            (guild_id, role_id, user_id),
        )
    )


async def user_accounts(db: Database, user_id: int) -> list[Row]:
    """A user's linked accounts (default first) with the cached player data a signup checks:
    Town Hall, combined hero levels, trophies and clan."""
    return await db.fetchall(
        "SELECT l.player_tag, l.is_default, p.name, p.town_hall, p.heroes_total, p.trophies, p.clan_tag "
        "FROM player_links l LEFT JOIN players p ON p.player_tag = l.player_tag "
        "WHERE l.discord_user_id = ? ORDER BY l.is_default DESC, l.linked_at",
        (user_id,),
    )


async def other_roster_in_category(
    db: Database, roster: Mapping[str, Any], player_tag: str, *, leaving: int | None = None
) -> Row | None:
    """Another roster of the same category and time this player is already on (for the multi-signup
    rule): one they said no on ("Not participating") doesn't count. ``leaving``: a roster the player is
    being moved from."""
    rows = await db.fetchall(
        "SELECT r.* FROM roster_members m JOIN rosters r ON r.id = m.roster_id "
        "WHERE r.guild_id = ? AND r.category = ? AND m.player_tag = ? AND r.id != ? AND r.id != ? "
        f"AND {PARTICIPATING_SQL}",
        (roster["guild_id"], roster["category"], player_tag, roster["id"], leaving or roster["id"]),
    )
    now = datetime.now(UTC)
    return next((r for r in rows if same_time(roster, r, now)), None)


async def member_count(db: Database, roster_id: int) -> int:
    """Every signup on the roster, "Not participating" ones included."""
    return await db.fetchval("SELECT COUNT(*) FROM roster_members WHERE roster_id = ?", (roster_id,), 0)


async def signed_up_count(db: Database, roster_id: int) -> int:
    """The signups that take a slot (``max_members``, "N signed up"): not the "Not
    participating" ones."""
    return await db.fetchval(
        f"SELECT COUNT(*) FROM roster_members m WHERE m.roster_id = ? AND {PARTICIPATING_SQL}",
        (roster_id,),
        0,
    )


# ------------------------------------------------------------------ suggestions


async def suggestion_candidate_rows(db: Database, roster: Mapping[str, Any]) -> list[Row]:
    """Everyone who signed up for a roster, the only players a suggestion may name, with live player
    data (falling back to the signup snapshot), last_seen, the scoring inputs (league, hero
    and rushed shares), the Discord link, the current group, whether a manager put them there, its lock,
    and their ``answer``: the group they chose, or the one a manager added them to without one."""
    return await db.fetchall(
        "SELECT m.player_tag, COALESCE(p.name, m.name, m.player_tag) AS name, "
        "COALESCE(p.town_hall, m.town_hall) AS town_hall, "
        "COALESCE(p.heroes_total, m.heroes_total) AS heroes_total, p.last_seen, p.clan_tag, "
        "p.league, p.hero_pct, p.rushed_pct, m.locked, m.placed_by_manager, "
        "m.group_id, g.name AS group_name, "
        "CASE WHEN g.managers_only = 0 THEN g.name ELSE COALESCE(a.name, g.name) END AS answer, "
        "COALESCE(m.user_id, l.discord_user_id) AS user_id "
        "FROM roster_members m "
        "LEFT JOIN players p ON p.player_tag = m.player_tag "
        "LEFT JOIN roster_groups g ON g.id = m.group_id "
        "LEFT JOIN roster_groups a ON a.id = m.answer_group_id "
        "LEFT JOIN player_links l ON l.player_tag = m.player_tag "
        "WHERE m.roster_id = ?",
        (roster["id"],),
    )


async def tags_on_other_rosters(
    db: Database, roster: Mapping[str, Any], *, said_no: bool = False
) -> dict[str, str]:
    """player_tag -> roster name for signups on other rosters of the same category and time.
    ``said_no``: with the "Not participating" ones, who have answered but may still play on this one."""
    playing = "" if said_no else f"AND {PARTICIPATING_SQL} "
    rows = await db.fetchall(
        "SELECT m.player_tag, r.name, r.start_time, r.end_time "
        "FROM roster_members m JOIN rosters r ON r.id = m.roster_id "
        f"WHERE r.guild_id = ? AND r.category = ? AND r.id != ? {playing}ORDER BY r.created_at, r.id",
        (roster["guild_id"], roster["category"], roster["id"]),
    )
    now = datetime.now(UTC)
    out: dict[str, str] = {}
    for r in rows:
        if same_time(roster, r, now):
            out.setdefault(r["player_tag"], r["name"])
    return out


class Lineup(NamedTuple, Generic[T]):
    """One thing for each part of a lineup: a group, its name, or the players in it. Only CWL rosters have
    rotators."""

    confirmed: T
    rotators: T
    substitutes: T


async def find_suggestion_groups(db: Database, roster_id: int) -> tuple[int | None, int | None]:
    """(confirmed, substitute) group ids: the groups with those names ("Substitutes" counts), else
    the first and second groups by position that aren't for rotators; None for one that isn't there.
    Creates nothing."""
    groups = [g for g in await place_groups(db, roster_id) if g["name"].lower() not in ROTATOR_NAMES]
    by_name = {g["name"].lower(): g["id"] for g in groups}
    confirmed = by_name.get("confirmed") or (groups[0]["id"] if groups else None)
    sub = next((by_name[n] for n in SUBSTITUTE_NAMES if n in by_name), None)
    if sub is None:
        sub = next((g["id"] for g in groups if g["id"] != confirmed), None)
    return confirmed, sub


async def suggestion_groups(db: Database, roster_id: int, *, managers_only: bool = False) -> tuple[int, int]:
    """``find_suggestion_groups``, creating whichever is missing (``managers_only`` for the new
    group)."""
    confirmed, sub = await find_suggestion_groups(db, roster_id)
    if confirmed is None:
        confirmed = await create_group(db, roster_id, "Confirmed", managers_only=managers_only)
    if sub is None:
        sub = await create_group(db, roster_id, "Substitute", managers_only=managers_only)
    return confirmed, sub


async def find_lineup(db: Database, roster: Mapping[str, Any]) -> Lineup[int | None]:
    """The ids of the groups a lineup goes into (``find_suggestion_groups``), with the one for rotators on
    a CWL roster; None for one that isn't there. Creates nothing."""
    confirmed, sub = await find_suggestion_groups(db, roster["id"])
    rotators = None
    if roster["category"] == "cwl":
        by_name = {g["name"].lower(): g["id"] for g in await list_groups(db, roster["id"])}
        rotators = next((by_name[n] for n in ROTATOR_NAMES if n in by_name), None)
    return Lineup(confirmed, rotators, sub)


async def lineup_groups(db: Database, roster: Mapping[str, Any], *, rotators: bool) -> Lineup[int | None]:
    """``find_lineup``, creating whichever is missing: on a CWL roster for managers only, and the one for
    ``rotators`` only if there are any (a clan that doesn't want them can delete it)."""
    cwl = roster["category"] == "cwl"
    confirmed, sub = await suggestion_groups(db, roster["id"], managers_only=cwl)
    group = (await find_lineup(db, roster)).rotators
    if cwl and rotators and group is None:
        group = await create_group(db, roster["id"], ROTATORS, managers_only=True, after=confirmed)
    return Lineup(confirmed, group, sub)


async def lineup_names(db: Database, roster: Mapping[str, Any]) -> Lineup[str]:
    """What the ``lineup_groups`` are called; a missing one by the name it would get."""
    names = {g["id"]: g["name"] for g in await list_groups(db, roster["id"])}
    ids = await find_lineup(db, roster)
    return Lineup(*(names.get(i, d) for i, d in zip(ids, ("Confirmed", ROTATORS, "Substitute"), strict=True)))


async def out_of_lineup(
    db: Database,
    roster: Mapping[str, Any],
    lineup: Lineup[int | None],
    members: Iterable[Mapping[str, Any]],
    picked: Container[str],
) -> dict[str, int | None]:
    """The group that players go to who are in the ``lineup``'s groups and aren't picked any more, by tag.
    On a CWL roster back to the one they had chosen; where that isn't known, to the first that players can
    choose and that suits the group they were added to. In others, from Confirmed to the substitutes.
    Locked players stay."""
    leaving = [m for m in members if m["player_tag"] not in picked and not m["locked"]]
    confirmed, _, substitutes = lineup
    if roster["category"] != "cwl":
        if confirmed is None or confirmed == substitutes:  # one group for all: nobody can lose a place
            return {}
        return {m["player_tag"]: substitutes for m in leaving if m["group_id"] == confirmed}
    names = {g["id"]: g["name"] for g in await list_groups(db, roster["id"])}
    open_to_all = [
        g["id"]
        for g in await place_groups(db, roster["id"])
        if not g["managers_only"] and g["id"] not in lineup
    ]
    out: dict[str, int | None] = {}
    for m in leaving:
        if m["group_id"] is None or m["group_id"] not in lineup:
            continue
        back = (m["answer_group_id"] if m["managers_only"] else None) or m["group_id"]
        if back in lineup:
            suits = [g for g in open_to_all if is_backup(names[g]) == is_backup(names[back])]
            back = next(iter([*suits, *open_to_all]), substitutes)
        if back != m["group_id"]:
            out[m["player_tag"]] = back
    return out


async def set_scoring(db: Database, roster_id: int, setting: ScoringSetting) -> None:
    await update_roster(db, roster_id, scoring_preset=setting.preset, scoring_weights=encode(setting.weights))


async def set_locked(db: Database, roster_id: int, player_tag: str, locked: bool) -> bool:
    """Lock (or unlock) a signup in its group. False when the player isn't signed up."""
    return (
        await db.execute_rowcount(
            "UPDATE roster_members SET locked = ? WHERE roster_id = ? AND player_tag = ?",
            (int(locked), roster_id, player_tag),
        )
        > 0
    )


# ------------------------------------------------------------------ auto-ping

_KEEP: Any = object()


async def set_autoping(
    db: Database,
    roster_id: int,
    *,
    start_hours: float | None = _KEEP,
    end_hours: float | None = _KEEP,
    message: str | None = _KEEP,
    channel_id: int | None = _KEEP,
    again: Iterable[str] = (),
) -> None:
    """Configure the auto-ping; only the settings passed change (None turns one off). Sent
    markers are kept, so turning it off and on again inside a window that already pinged
    doesn't ping twice; ``again`` names the kinds that are to ping once more."""
    fields = {
        "autoping_start_hours": start_hours,
        "autoping_end_hours": end_hours,
        "autoping_message": message,
        "autoping_channel_id": channel_id,
    }
    fields |= {f"autoping_{kind}_sent": None for kind in again}
    await update_roster(db, roster_id, **{k: v for k, v in fields.items() if v is not _KEEP})


async def recent_signups(db: Database, since: datetime) -> list[str]:
    """Tags of the players who signed up for any roster since then and take part, the latest first."""
    rows = await db.fetchall(
        "SELECT m.player_tag FROM roster_members m LEFT JOIN roster_groups g ON g.id = m.group_id "
        "WHERE datetime(m.signed_up_at) >= datetime(?) AND LOWER(TRIM(COALESCE(g.name, ''))) != ? "
        "GROUP BY m.player_tag ORDER BY MAX(datetime(m.signed_up_at)) DESC, m.player_tag",
        (since.isoformat(), NOT_PARTICIPATING),
    )
    return [r["player_tag"] for r in rows]


async def autoping_rosters(db: Database) -> list[Row]:
    """Open rosters with an auto-ping configured for a time they actually have, of clans the
    server (still) has."""
    return await db.fetchall(
        "SELECT r.* FROM rosters r "
        "JOIN guild_clans c ON c.guild_id = r.guild_id AND c.clan_tag = r.clan_tag "
        "WHERE r.closed = 0 AND ("
        "(r.autoping_start_hours IS NOT NULL AND r.start_time IS NOT NULL) OR "
        "(r.autoping_end_hours IS NOT NULL AND r.end_time IS NOT NULL))"
    )


async def mark_autoping_sent(db: Database, roster_id: int, kind: str, when: str | None) -> None:
    """``when``: the start or end time that has been pinged for."""
    if kind not in AUTOPING_KINDS:
        raise ValueError(f"Unknown auto-ping kind {kind!r}")
    await update_roster(db, roster_id, **{f"autoping_{kind}_sent": when})
