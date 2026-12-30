"""Roster actions shared by slash commands, the persistent roster buttons and the 5-minute loop.

Signup / opt-out / move / refresh live here so the Signup button, ``/roster manage add`` and
applying a ``/roster suggest`` lineup apply the same rules (closed lock and deadline, capacity,
eligibility, linking, per-user and per-category limits, manager-only groups) with the same role
and log side effects. Changes to a server's rosters run one at a time (``guild_lock``), so two
people pressing Sign up together can't push a roster past its size or its per-player limit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import zip_longest
from typing import Any

import coc
import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._accounts_ui import MAX_OPTIONS, account_options
from clashhero.cogs._base import (
    ChannelMenu,
    ExpiringView,
    UpdatedReply,
    picked_channel,
    send_error,
)
from clashhero.cogs._info_embeds import PHONE_POINTS, row_width, shorten_icons
from clashhero.cogs._log_embeds import arrow, clan_author
from clashhero.cogs._war_embeds import cwl_season_label
from clashhero.repos import cwl_stars
from clashhero.repos import ranked_weeks as weeks_repo
from clashhero.repos import roster_scoring as scoring
from clashhero.repos import roster_weights as weights_mod
from clashhero.repos import rosters as repo
from clashhero.repos import war as war_repo
from clashhero.repos.push_events import cwl_over
from clashhero.services.cwl_lookup import CREDIT
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import (
    FAILURES,
    not_on_server,
    not_updated,
    open_channel,
    send_server_log,
    send_to_channel,
)
from clashhero.services.snapshots import PlayerSnap
from clashhero.utils.checks import Scope, has_permission, require
from clashhero.utils.fmt import (
    MISSING,
    and_list,
    cell_text,
    clan_link,
    clip,
    guild_color,
    name_and_tag,
    pad,
    plain_text,
    shown_name,
    ts,
)
from clashhero.utils.ranked import (
    current_name,
    league_groups,
    tier_number,
)
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import cwl_season_id
from clashhero.utils.style import FAILURE, ICONS, SEP, chip, fail_embed, ok_embed

log = logging.getLogger(__name__)

FIELD_LIMIT = 1024
DESCRIPTION_LIMIT = 4096
MAX_FIELDS = 25
# Discord allows 6000 characters over a whole embed (app emoji markup is ~30 characters each).
EMBED_LIMIT = 5900
NAME_WIDTH = 20  # columns of a player name in a roster row (game names are at most 15 characters)

CATEGORY_LABELS = {"cwl": "CWL", "war": "War", "esports": "E-Sports", "trophy": "Trophy"}
CATEGORY_ICONS = {"cwl": "cwl", "war": "war", "trophy": "trophy", "esports": "🎮"}  # ICONS keys or emoji
# Persistent button icons: (app emoji, Unicode fallback until it's uploaded).
BUTTON_EMOJIS = {
    "signup": ("ui_arrow_up", "➕"),
    "optout": ("ui_arrow_down", "➖"),
    "refresh": ("", "🔄"),
    "edit": ("", "⚙️"),
}

_BIDI = re.compile("[؜‎‏‪-‮⁦-⁩]")
_BLANK = frozenset("\u115f\u1160\u2800\u3164\uffa0")  # letters that draw nothing


class RosterError(app_commands.AppCommandError):
    """A roster action that can't go ahead; the message is shown to the user."""


def category_label(category: str) -> str:
    """The roster category with its game icon: ``🏆 CWL``."""
    key = CATEGORY_ICONS.get(category, "")
    return f"{ICONS.get(key, key)} {CATEGORY_LABELS.get(category, category.title())}".strip()


def th_range(low: int | None, high: int | None) -> str:
    """A Town Hall requirement with the Town Hall icons: ``Min <th14>**14**``,
    ``<th14>**14**–<th16>**16**``, or ``Min **TH14**`` until the icons are uploaded."""
    lo_icon, hi_icon = EMOJIS.town_hall(low), EMOJIS.town_hall(high)
    if low and high:
        if lo_icon and hi_icon:
            return f"{lo_icon}**{low}**–{hi_icon}**{high}**"
        return f"**TH{low}–{high}**"
    if low:
        return f"Min {lo_icon}**{low}**" if lo_icon else f"Min **TH{low}**"
    if high:
        return f"Max {hi_icon}**{high}**" if hi_icon else f"Max **TH{high}**"
    return ""


def _seen(ch: str) -> bool:
    return ch not in _BLANK and unicodedata.category(ch)[0] not in "CZ"


def safe_name(name: str | None, fallback: str = MISSING) -> str:
    """A player or group name without direction controls (they reverse the rest of the line);
    ``fallback`` when there's nothing to see in it."""
    text = _BIDI.sub("", name or "").strip()
    return text if any(map(_seen, text)) else fallback


def md_name(name: str | None, fallback: str = MISSING) -> str:
    """A name for a title or a line of text (see ``shown_name``) escaped for Markdown (``plain_text``),
    so ``*``, ``_`` or ``|`` in it can't restyle the line and a link can't hide where it leads."""
    return plain_text(shown_name(safe_name(name, fallback), fallback))


def player_text(name: str | None, tag: str) -> str:
    """``**Name** (`#TAG`)``, or only the tag without a name to show."""
    shown = md_name(name, "")
    return f"**{shown}** (`{tag}`)" if shown else f"`{tag}`"


def menu_name(player: Mapping[str, Any]) -> str:
    """What a menu calls a player: the tag of one whose name is empty or can't be seen."""
    return safe_name(player["name"], player["player_tag"])


def player_options(players: Sequence[Mapping[str, Any]]) -> list[discord.SelectOption]:
    """``account_options`` with ``menu_name``."""
    return account_options([{**dict(p), "name": menu_name(p)} for p in players], None)


def clip_items(items: Sequence[str], limit: int = FIELD_LIMIT) -> list[str]:
    """The items (each may have several lines) that stay under ``limit`` characters when joined, and
    then "… N more" for the rest."""
    if len("\n".join(items)) <= limit:
        return list(items)
    out: list[str] = []
    used = 0
    for i, item in enumerate(items):
        more = f"… {len(items) - i} more"
        if used + len(item) + 1 > limit - len(more) - 1:
            return [*out, more]
        out.append(item)
        used += len(item) + 1
    return out


def clip_lines(lines: Sequence[str], limit: int = FIELD_LIMIT) -> str:
    """Join lines, dropping whole lines (with an "… N more" note) to stay under ``limit``."""
    return "\n".join(clip_items(lines, limit))


def names_text(names: Sequence[str], limit: int = 1500, *, bold: bool = True) -> str:
    """Comma-separated names (bold and Markdown-escaped), cut short with "… N more" past
    ``limit`` characters. ``bold=False`` joins items that are already formatted."""
    out: list[str] = []
    used = 0
    for i, name in enumerate(names):
        item = f"**{md_name(name)}**" if bold else name
        if out and used + len(item) + 2 > limit:
            out.append(f"… {len(names) - i} more")
            break
        out.append(item)
        used += len(item) + 2
    return ", ".join(out)


def who_text(names: Sequence[str]) -> str:
    """``**A**, **B** and **C**``; more names than fit a sentence are cut short as in ``names_text``."""
    if len(names) > MAX_OPTIONS:
        return names_text(names)
    return and_list([f"**{md_name(n)}**" for n in names])


def _by_group(signups: Iterable[tuple[str, str | None]]) -> dict[str | None, list[str]]:
    """{group: names}."""
    out: dict[str | None, list[str]] = {}
    for name, group in signups:
        out.setdefault(group, []).append(name)
    return out


def _val(row: Mapping[str, Any], key: str) -> Any:
    return row[key] if key in row.keys() else None


class Skipped(str):
    """The sentence that says why one player was left out. By its ``heading`` and ``name`` (Markdown)
    ``skipped_text`` lists several together."""

    heading: str
    name: str

    def __new__(cls, name: str, tag: str, reason: repo.Reason) -> Skipped:
        shown = f"`{tag}`" if name == tag else md_name(name)
        who = shown if name == tag else f"**{shown}** (`{tag}`)"
        skipped = super().__new__(cls, f"{who}: {md_name(reason)}.")
        skipped.heading, skipped.name = reason.heading, shown
        return skipped


# What a roster manager can do about a reason, by its heading.
WAYS_ON = {
    repo.NOT_LINKED.heading: "Link them with `/link create`, or let players in without a link: "
    "`/roster edit allow_unlinked:True`."
}


def skipped_text(errors: Sequence[str], limit: int = 1000, *, ways_on: bool = True) -> str:
    """Why players were left out (``Skipped``; other errors come last): one or two with a sentence
    each, more under every reason once, the most common first. ``ways_on``: with what a roster
    manager can do about it."""
    by_reason: dict[str, list[Skipped]] = {}
    others = []
    for e in errors:
        if isinstance(e, Skipped):
            by_reason.setdefault(e.heading, []).append(e)
        else:
            others.append(e)
    lines: list[str] = []
    for room in (700, 300, 150, 60, 1):  # characters of names per reason, until it all fits
        lines = []
        for heading, players in sorted(by_reason.items(), key=lambda reason: -len(reason[1])):
            if len(errors) <= 2:
                lines += players
            else:
                names = names_text([p.name for p in players], room, bold=False)
                lines += [f"**{md_name(heading)} ({len(players)})**", names]
            if ways_on and heading in WAYS_ON:
                lines.append(f"-# {WAYS_ON[heading]}")
        lines += others
        if len("\n".join(lines)) <= limit:
            break
    return clip_lines(lines, limit)


def with_skipped(text: str, heading: str, errors: Sequence[str]) -> str:
    """``text``, then who was left out under ``heading``."""
    return f"{text}\n\n{heading}\n{skipped_text(errors)}" if errors else text


def _moved_lines(moved: Iterable[tuple[str, str | None]]) -> list[str]:
    return [f"Moved {names_text(names)} to **{md_name(g)}**." for g, names in _by_group(moved).items()]


def _unchanged_line(unchanged: Iterable[tuple[str, str | None]]) -> str:
    items = [f"**{md_name(n)}**" + (f" ({md_name(g)})" if g else "") for n, g in unchanged]
    return f"Already signed up: {names_text(items, bold=False)}."


def _said_no_lines(signups: Iterable[tuple[str, str | None]], down: str, roster: str) -> list[str]:
    """``**A** and **B** are down as **Not participating** for **CWL**.``, for those who said so."""
    said_no = _by_group(x for x in signups if repo.is_not_participating(x[1]))
    return [
        f"{who_text(names)} {'is' if len(names) == 1 else 'are'} {down} as **{md_name(g)}** for {roster}."
        for g, names in said_no.items()
    ]


@dataclass
class SignupResult:
    added: list[tuple[str, str | None]] = field(default_factory=list)  # (name, group); names are raw
    moved: list[tuple[str, str]] = field(default_factory=list)  # (name, new group)
    moved_from: list[str] = field(default_factory=list)  # the group each of them was in ("": none)
    unchanged: list[tuple[str, str | None]] = field(default_factory=list)  # (name, current group)
    errors: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.moved)

    @property
    def moves(self) -> list[tuple[str, str, str | None]]:
        """``moved`` as (name, new group, old group)."""
        return [(*move, old) for move, old in zip_longest(self.moved, self.moved_from)]

    def embed(self, roster_name: str) -> discord.Embed:
        """Green with what changed or was already done (then who wasn't added), or red when nothing
        was. "Not participating" is an answer, not a signup, and reads like one."""
        roster = f"**{md_name(roster_name)}**"
        added, moved = list(self.added), []
        for name, group, old in self.moves:
            (added if repo.is_not_participating(old) else moved).append((name, group))
        parts = [
            *_said_no_lines([*added, *moved], "down", roster),
            *_said_no_lines(self.unchanged, "already down", roster),
        ]
        added, moved, unchanged = (
            [x for x in signups if not repo.is_not_participating(x[1])]
            for signups in (added, moved, self.unchanged)
        )
        for group, names in _by_group(added).items():
            where = f" in **{md_name(group)}**" if group else ""
            parts.append(f"Signed up {names_text(names)} for {roster}{where}.")
        parts += _moved_lines(moved)
        if unchanged:
            parts.append(_unchanged_line(unchanged))
        if parts:
            return ok_embed(with_skipped(clip_lines(parts, 3000), "Not added:", self.errors))
        if len(self.errors) > 1:
            return fail_embed(f"Nobody was signed up.\n\n{skipped_text(self.errors)}")
        return fail_embed(skipped_text(self.errors) or "Nothing changed.")


@dataclass
class MoveResult:
    moved: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)  # of those who moved
    unchanged: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def removed_embed(removed: Sequence[str], roster_name: str) -> discord.Embed:
    """Result of an opt-out / removal."""
    if not removed:
        return fail_embed(f"None of those were on **{md_name(roster_name)}**.")
    return ok_embed(f"Removed {names_text(removed)} from **{md_name(roster_name)}**.")


def move_embed(res: MoveResult, roster_name: str, group: str | None) -> discord.Embed:
    """Result of /roster manage move: green if anyone moved, then who didn't."""
    where = f"**{md_name(roster_name)}**" + (f" · **{md_name(group)}**" if group else "")
    lines = []
    if res.moved:
        lines.append(f"Moved {names_text(res.moved)} to {where}.")
    if res.unchanged:
        lines.append(f"Already there: {names_text(res.unchanged)}.")
    if lines:
        return ok_embed(with_skipped("\n".join(lines), "Not moved:", res.errors))
    return fail_embed(f"Nobody was moved to {where}.\n\n{skipped_text(res.errors)}".rstrip())


Steps = dict[tuple[str, str], list[str]]  # (from, to) -> names; no ``from`` for who left the lineup


def steps_down(
    signups: Mapping[str, Mapping[str, Any]], places: Mapping[str, str | None], lineup: Sequence[str]
) -> Steps:
    """Who gets a lesser place in a lineup, or none any more. ``signups``: the roster before, by tag;
    ``places``: the group each of them is in then; ``lineup``: its groups, the team first."""
    order = {name: i for i, name in enumerate(lineup)}
    out: Steps = {}
    for tag, m in signups.items():
        was, now = order.get(m["group_name"]), places.get(tag)
        if was is not None and now is not None and order.get(now, len(lineup)) > was:
            step = (m["group_name"] if now in order else "", now)
            out.setdefault(step, []).append(safe_name(m["name"], tag))
    return dict(sorted(out.items(), key=lambda s: (not s[0][0], order.get(s[0][0], 0), s[0][1])))


@dataclass
class Applied:
    """What applying a suggested lineup did (names raw: escaped when shown)."""

    counts: dict[str, int] = field(default_factory=dict)  # group -> the picks for it that are in it now
    down: Steps = field(default_factory=dict)  # who lost their place in the lineup
    errors: list[str] = field(default_factory=list)  # why a pick isn't in its group
    changed: bool = False


def apply_embed(roster_name: str, done: Applied) -> discord.Embed:
    """Result of applying a suggested lineup: what the lineup itself doesn't show."""
    name = md_name(roster_name)
    if done.changed:
        now = ", ".join(f"**{n}** {md_name(group)}" for group, n in done.counts.items())
        lines = [f"Applied to **{name}**: {now or 'nobody'}."]
        for (was, to), names in done.down.items():
            way = f"From {md_name(was)} to" if was else "Back to"
            lines.append(f"{arrow('down')} {way} {md_name(to)}: {names_text(names, 600 // len(done.down))}")
        return ok_embed(with_skipped("\n".join(lines), "Not moved:", done.errors))
    if done.errors:
        return fail_embed(with_skipped(f"Nothing changed on **{name}**.", "Not moved:", done.errors))
    return ok_embed(f"**{name}** already has this lineup.")


def closed_text(roster: Mapping[str, Any], now: datetime) -> str:
    """Why players can't sign up or opt out themselves right now."""
    name = md_name(roster["name"])
    if repo.deadline_passed(roster, now) and not roster["closed"]:
        return f"Signups for **{name}** closed {ts(roster['end_time'], 'R')}. Ask a roster manager."
    return f"**{name}** is closed: signups are locked. Ask a roster manager."


# ------------------------------------------------------------------ locks and post state


class _LoopState:
    def __init__(self) -> None:
        self.locks: dict[str, asyncio.Lock] = {}
        self.signatures: dict[int, str] = {}  # roster id -> what its post shows (see refresh_post)


_STATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopState] = weakref.WeakKeyDictionary()


def _state() -> _LoopState:
    loop = asyncio.get_running_loop()
    state = _STATES.get(loop)
    if state is None:
        state = _STATES[loop] = _LoopState()
    return state


def _lock(key: str) -> asyncio.Lock:
    locks = _state().locks
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock


def guild_lock(guild_id: int) -> asyncio.Lock:
    """Held while a server's roster signups change (checks and writes together)."""
    return _lock(f"guild:{guild_id}")


def post_lock(roster_id: int) -> asyncio.Lock:
    """Held while a roster's post is re-rendered, so two refreshes can't race."""
    return _lock(f"post:{roster_id}")


# ------------------------------------------------------------------ player info


async def player_info(bot, tag: str) -> dict[str, Any] | None:
    """name / town_hall / heroes_total from the collector cache, falling back to the API."""
    row = await bot.db.get_player_row(tag)
    if row is not None and row["town_hall"]:
        return {"name": row["name"], "town_hall": row["town_hall"], "heroes_total": row["heroes_total"]}
    try:
        p = await bot.coc.get_player(tag)
    except coc.NotFound:
        return None
    except coc.HTTPException as e:
        log.warning("Player lookup failed for %s: %s", tag, e)
        return None
    # Not saved: nothing would refresh a row for a player the collector doesn't follow.
    snap = PlayerSnap.from_coc(p)
    return {"name": snap.name, "town_hall": snap.town_hall, "heroes_total": snap.heroes_total}


STRENGTH_LOOKUP_SECONDS = 8.0  # /roster suggest never waits longer than this on the API


async def fill_missing_strength(
    bot, candidates: list[scoring.Candidate], *, limit: int = 30, timeout: float = STRENGTH_LOOKUP_SECONDS
) -> int:
    """Read hero and rushed shares and the league for up to ``limit`` candidates the collector hasn't read
    (players it doesn't follow) and set them on the candidates, giving up after ``timeout``
    seconds. They aren't saved: nothing would keep such a row fresh. A failed or slow lookup
    leaves them unknown (neutral in the score). Returns how many were filled."""
    todo = [c for c in candidates if c.hero_pct is None][: max(0, limit)]

    async def fill(c: scoring.Candidate) -> bool:
        try:
            p = await bot.coc.get_player(c.tag)
        except (coc.NotFound, coc.HTTPException) as e:
            log.info("Strength lookup failed for %s: %s", c.tag, e)
            return False
        snap = PlayerSnap.from_coc(p)
        c.hero_pct, c.rushed_pct = snap.hero_pct, snap.rushed_pct
        c.town_hall, c.league = snap.town_hall or c.town_hall, snap.league or c.league
        return snap.hero_pct is not None

    if not todo:
        return 0
    tasks = [asyncio.create_task(fill(c)) for c in todo]
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    if pending:
        log.info("Strength lookups: %d still waiting on the API after %.0fs, skipped", len(pending), timeout)
    return sum(1 for task in done if not task.cancelled() and task.exception() is None and task.result())


# ------------------------------------------------------------------ actions


@dataclass
class RoleChanges:
    """Roster role updates to make once signups are written: ``give`` to users with an account
    taking part; ``check`` users whose account just went to "Not participating" (they lose the
    role unless another account keeps it, see ``_drop_roles``)."""

    give: set[int] = field(default_factory=set)
    check: set[int] = field(default_factory=set)

    def update(self, other: RoleChanges) -> None:
        self.give |= other.give
        self.check |= other.check


def sitting_out_ids(groups: Iterable[Mapping[str, Any]]) -> set[int]:
    """Ids of the "Not participating" groups (see ``repo.NOT_PARTICIPATING``)."""
    return {g["id"] for g in groups if repo.is_not_participating(g["name"])}


async def signup(
    bot,
    guild: discord.Guild,
    roster,
    tags: Sequence[str],
    *,
    actor: discord.abc.User,
    group_id: int | None = None,
    as_manager: bool = False,
    placed_by_manager: bool | None = None,
    now: datetime | None = None,
) -> SignupResult:
    """Sign accounts up. Self-signups need the accounts to be linked to ``actor``, an open
    roster before its deadline, and a group players may pick; manager adds bypass the lock and
    per-user limit but still respect eligibility. Signing up an account that's already on the
    roster never moves it unless a group is chosen or its owner takes "Not participating" back,
    and never undoes a manager's placement. Without a group it goes to the first one players may
    pick. ``placed_by_manager`` (default: a manager chose the group) locks the placement so the
    player can't change it; an import passes False to leave players free to pick their group.
    "Not participating" signups take no slot and don't get the roster role."""
    db = bot.db
    now = now or datetime.now(UTC)
    tags = list(dict.fromkeys(tags))
    links = await db.links_for_tags(tags)
    infos = {  # before taking the lock: this may ask the API
        t: await player_info(bot, t) for t in tags if as_manager or links.get(t) == actor.id
    }
    async with guild_lock(roster["guild_id"]):
        roster_now = await repo.get_roster(db, roster["id"])
        res, roles = await _signup_locked(
            db,
            roster_now,
            tags,
            infos,
            actor=actor,
            group_id=group_id,
            as_manager=as_manager,
            placed_by_manager=(
                as_manager and group_id is not None if placed_by_manager is None else placed_by_manager
            ),
            now=now,
        )
    if roster_now is not None:
        await _after_signup(bot, guild, roster_now, res, roles, actor, as_manager=as_manager)
    return res


async def _signup_locked(
    db,
    roster,
    tags: Sequence[str],
    infos: Mapping[str, dict | None],
    *,
    actor,
    group_id: int | None,
    as_manager: bool,
    placed_by_manager: bool,
    now: datetime,
) -> tuple[SignupResult, RoleChanges]:
    res = SignupResult()
    roles = RoleChanges()
    if roster is None:
        res.errors.append("This roster no longer exists.")
        return res, roles
    if not as_manager and not repo.signups_open(roster, now):
        res.errors.append(closed_text(roster, now))
        return res, roles
    groups = {g["id"]: g for g in await repo.list_groups(db, roster["id"])}
    chosen = group_id is not None
    if chosen:
        group = groups.get(group_id)
        if group is None:
            res.errors.append("That group no longer exists. Pick another one.")
            return res, roles
        if not as_manager and not roster["allow_group_selection"]:
            res.errors.append("This roster doesn't let players pick a group.")
            return res, roles
        if not as_manager and group["managers_only"]:
            res.errors.append(f"Only roster managers can put players in **{md_name(group['name'])}**.")
            return res, roles
        target = group_id
    else:
        target = await repo.self_group_id(db, roster["id"])
        if target is None and as_manager:  # every group is for managers only
            target = await repo.default_group_id(db, roster["id"])
    out = sitting_out_ids(groups.values())
    target_out = target in out
    full = repo.Reason(f"the roster is full ({roster['max_members']})", "The roster is full")
    links = await db.links_for_tags(tags)
    count = await repo.signed_up_count(db, roster["id"])
    limit = roster["max_accounts_per_user"]

    async def over_limit(owner: int | None) -> bool:
        return bool(
            limit
            and owner is not None
            and not as_manager
            and await repo.count_user_accounts(db, roster["id"], owner) >= limit
        )

    for tag in tags:
        owner = links.get(tag)
        if not as_manager and owner != actor.id:
            res.errors.append(f"`{tag}` isn't linked to you. Use `/link create` first.")
            continue
        existing = await repo.get_member(db, roster["id"], tag)
        info = infos.get(tag)
        name = safe_name((info or {}).get("name") or (existing["name"] if existing else None), tag)
        if existing is not None:
            current = groups.get(existing["group_id"])
            was_out = existing["group_id"] in out
            takes_back = was_out and not as_manager
            if existing["group_id"] == target or not (chosen or takes_back):
                res.unchanged.append((name, current["name"] if current else None))
                if owner is not None and not was_out:
                    roles.give.add(owner)
                continue
            if not as_manager and existing["placed_by_manager"]:
                res.errors.append(f"{md_name(name)} {_placed(current['name'] if current else None)}")
                continue
            if was_out and not target_out:  # back in: it takes a slot again
                if count >= roster["max_members"]:
                    res.errors.append(Skipped(name, tag, full))
                    continue
                if await over_limit(owner):
                    res.errors.append(f"{md_name(name)}: you can sign up at most {limit} account(s).")
                    continue
                if other := await _plays_on(db, roster, tag):
                    res.errors.append(Skipped(name, tag, _already_on(other)))
                    continue
            await repo.set_member_group(db, roster["id"], tag, target, by_manager=placed_by_manager)
            if target in groups:
                res.moved.append((name, groups[target]["name"]))
                res.moved_from.append(current["name"] if current else "")
            else:  # back from "Not participating" where no other group is open to players
                res.added.append((name, None))
            count += int(was_out and not target_out) - int(target_out and not was_out)
            if owner is not None:
                (roles.check if target_out else roles.give).add(owner)
            continue
        if not target_out and count >= roster["max_members"]:
            res.errors.append(Skipped(name, tag, full))
            continue
        if owner is None and not roster["allow_unlinked"]:
            res.errors.append(Skipped(name, tag, repo.NOT_LINKED))
            continue
        if info is None:
            res.errors.append(Skipped(name, tag, repo.Reason("player not found")))
            continue
        reason = repo.check_eligibility(roster, info["town_hall"], info["heroes_total"])
        if reason:
            res.errors.append(Skipped(name, tag, reason))
            continue
        if other := await _plays_on(db, roster, tag):
            res.errors.append(Skipped(name, tag, _already_on(other)))
            continue
        if not target_out and await over_limit(owner):
            res.errors.append(f"{md_name(name)}: you can sign up at most {limit} account(s).")
            continue
        await repo.add_member(
            db,
            roster["id"],
            tag,
            user_id=owner,
            group_id=target,
            name=info["name"],
            town_hall=info["town_hall"],
            heroes_total=info["heroes_total"],
            placed_by_manager=placed_by_manager,
        )
        if not target_out:
            count += 1
        res.added.append((name, groups[target]["name"] if target in groups else None))
        if owner is not None and not target_out:
            roles.give.add(owner)
    return res, roles


async def _plays_on(db, roster, tag: str, leaving: int | None = None) -> str | None:
    """The other roster of the category an account plays on, where that rules this one out.
    ``leaving``: the roster it's being moved from."""
    if roster["allow_multi_signup"]:
        return None
    other = await repo.other_roster_in_category(db, roster, tag, leaving=leaving)
    return other["name"] if other is not None else None


def _already_on(other: str) -> repo.Reason:
    return repo.Reason(f"already on {other}")


async def _after_signup(
    bot, guild, roster, res: SignupResult, roles: RoleChanges, actor, *, as_manager: bool
) -> None:
    if roster["role_id"]:
        for uid in roles.give:
            await _set_role(guild, uid, roster["role_id"], add=True)
        await _drop_roles(bot, guild, roster, roles.check)
    joined, moved = [(name, group, None) for name, group in res.added], []
    for name, group, old in res.moves:
        # A player's own no, or taking it back, is an answer also of somebody who was on the roster.
        answered = not as_manager and (repo.is_not_participating(group) or repo.is_not_participating(old))
        (joined if answered else moved).append((name, group, old))
    for verb, changes in (("added" if as_manager else "joined", joined), ("moved", moved)):
        if changes:
            names, groups, was_in = zip(*changes, strict=True)
            await _log_change(bot, guild, roster, actor, verb, names, groups=groups, was_in=was_in)
    if res.changed:
        await refresh_post(bot, roster["id"])


async def opt_out(
    bot,
    guild: discord.Guild,
    roster,
    tags: Sequence[str],
    *,
    actor: discord.abc.User,
    as_manager: bool = True,
    now: datetime | None = None,
) -> list[str]:
    """Remove accounts (players themselves only while the roster is open); drops the roster role
    from users with no accounts left on a roster giving it. Returns the names removed."""
    db = bot.db
    now = now or datetime.now(UTC)
    removed: list[str] = []
    was_in: list[str | None] = []
    owners: set[int | None] = set()
    async with guild_lock(roster["guild_id"]):
        current = await repo.get_roster(db, roster["id"])
        if current is None:
            raise RosterError("This roster no longer exists.")
        if not as_manager and not repo.signups_open(current, now):
            raise RosterError(closed_text(current, now))
        members = {m["player_tag"]: m for m in await repo.list_members(db, current["id"])}
        for tag in dict.fromkeys(tags):
            m = members.get(tag)
            if m is None or not await repo.remove_member(db, current["id"], tag):
                continue
            removed.append(safe_name(m["name"], tag))
            was_in.append(m["group_name"])
            owners.add(m["user_id"])
    if removed:
        await _drop_roles(bot, guild, current, filter(None, owners))
        verb = "left" if owners == {actor.id} else "removed"
        await _log_change(bot, guild, current, actor, verb, removed, was_in=was_in)
        await refresh_post(bot, current["id"])
    return removed


async def move_members(
    bot,
    guild: discord.Guild,
    src,
    dst,
    tags: Sequence[str],
    *,
    actor: discord.abc.User,
    group_id: int | None,
    by_manager: bool = True,
) -> MoveResult:
    """A roster manager moves signups to another group and/or roster. Moving to another roster
    applies that roster's rules (size, Town Hall / heroes, linking, one roster per category) and
    swaps the roster roles; moving into or out of "Not participating" frees or takes a slot and
    takes the roster role back or gives it. ``by_manager`` keeps the player from changing the group
    themselves."""
    db = bot.db
    res = MoveResult()
    was_in: list[str | None] = []
    left_src: set[int] = set()
    roles = RoleChanges()
    async with guild_lock(src["guild_id"]):
        src_now, dst_now = await repo.get_roster(db, src["id"]), await repo.get_roster(db, dst["id"])
        if src_now is None or dst_now is None:
            raise RosterError("That roster no longer exists.")
        groups = {g["id"]: g for g in await repo.list_groups(db, dst_now["id"])}
        if group_id is not None and group_id not in groups:
            raise RosterError("That group no longer exists.")
        target = group_id if group_id is not None else await repo.default_group_id(db, dst_now["id"])
        target_out = target in sitting_out_ids(groups.values())
        same = src_now["id"] == dst_now["id"]
        members = {m["player_tag"]: m for m in await repo.list_members(db, src_now["id"])}
        others = await war_repo.player_names(db, [t for t in dict.fromkeys(tags) if t not in members])
        count = await repo.signed_up_count(db, dst_now["id"])
        for tag in dict.fromkeys(tags):
            m = members.get(tag)
            if m is None:
                reason = repo.Reason(f"not on {src_now['name']}")
                res.errors.append(Skipped(safe_name(others.get(tag), tag), tag, reason))
                continue
            name = safe_name(m["name"], tag)
            was_out = not repo.participates(m)
            if same:
                if m["group_id"] == target:
                    res.unchanged.append(name)
                    continue
                if was_out and not target_out and count >= dst_now["max_members"]:
                    res.errors.append(Skipped(name, tag, _full(dst_now)))
                    continue
                if was_out and not target_out and (other := await _plays_on(db, dst_now, tag)):
                    res.errors.append(Skipped(name, tag, _already_on(other)))
                    continue
                await repo.set_member_group(db, src_now["id"], tag, target, by_manager=by_manager)
                count += int(was_out and not target_out) - int(target_out and not was_out)
            else:
                reason = await _move_blocker(db, src_now, dst_now, m, count, takes_slot=not target_out)
                if reason:
                    res.errors.append(Skipped(name, tag, reason))
                    continue
                await repo.move_member(
                    db, src_now["id"], tag, to_roster_id=dst_now["id"], group_id=target, by_manager=by_manager
                )
                if not target_out:
                    count += 1
                if m["user_id"]:
                    left_src.add(m["user_id"])
            res.moved.append(name)
            res.tags.append(tag)
            was_in.append(m["group_name"])
            if m["user_id"]:
                (roles.check if target_out else roles.give).add(m["user_id"])
    if res.moved:
        if not same:
            await _drop_roles(bot, guild, src_now, left_src)
        if dst_now["role_id"]:
            for uid in roles.give:
                await _set_role(guild, uid, dst_now["role_id"], add=True)
            await _drop_roles(bot, guild, dst_now, roles.check)
        await _log_change(
            bot,
            guild,
            dst_now,
            actor,
            "moved",
            res.moved,
            groups=[groups[target]["name"] if target in groups else None] * len(res.moved),
            was_in=was_in if same else (),
            came_from=None if same else src_now["name"],
        )
        for rid in dict.fromkeys((src_now["id"], dst_now["id"])):
            await refresh_post(bot, rid)
    return res


def _full(roster) -> repo.Reason:
    return repo.Reason(f"{roster['name']} is full ({roster['max_members']})", f"{roster['name']} is full")


async def _move_blocker(db, src, dst, member, count: int, *, takes_slot: bool = True) -> repo.Reason | None:
    """Why a signup can't move from ``src`` to ``dst`` (a roster manager's move), or None.
    ``count``: the destination's signups taking a slot; ``takes_slot``: the move needs one (not
    into "Not participating")."""
    if await repo.get_member(db, dst["id"], member["player_tag"]) is not None:
        return _already_on(dst["name"])
    if takes_slot and count >= dst["max_members"]:
        return _full(dst)
    if not member["user_id"] and not dst["allow_unlinked"]:
        return repo.NOT_LINKED
    reason = repo.check_eligibility(dst, member["town_hall"], member["heroes_total"])
    if reason:
        return reason
    if other := await _plays_on(db, dst, member["player_tag"], src["id"]):
        return _already_on(other)
    return None


async def cannot_move(db, src, dst, members: Sequence[Mapping[str, Any]]) -> dict[str, Skipped]:
    """Whom of these signups the rules of ``dst`` keep out, by tag, with the reason: what
    ``move_members`` would say, before anybody is moved."""
    out: dict[str, Skipped] = {}
    count = await repo.signed_up_count(db, dst["id"])
    for m in members:
        tag = m["player_tag"]
        if reason := await _move_blocker(db, src, dst, m, count):
            out[tag] = Skipped(safe_name(m["name"], tag), tag, reason)
        else:
            count += 1
    return out


def held_back(signups: Mapping[str, Any], picks: Mapping[str, str]) -> dict[str, Skipped]:
    """The picks of a lineup who stay where they are when it's applied, with the reason: since it was
    suggested they have said no, or a roster manager has locked them in another group. ``signups``: the
    roster's members by tag; ``picks``: the name of the group each pick is meant for, by tag."""
    held = {}
    for tag, group in picks.items():
        m = signups.get(tag)
        if m is None:
            continue
        if repo.is_not_participating(m["group_name"]):
            reason = repo.SITS_OUT
        elif m["locked"] and m["group_name"] != group:
            reason = repo.Reason(f"locked in {m['group_name'] or 'no group'}")
        else:
            continue
        held[tag] = Skipped(safe_name(m["name"], tag), tag, reason)
    return held


async def apply_suggestion(
    bot,
    guild: discord.Guild,
    roster,
    confirmed: Sequence[str],
    substitutes: Sequence[str],
    *,
    rotators: Sequence[str] = (),
    actor: discord.abc.User,
    now: datetime | None = None,
) -> Applied:
    """Put the picks in the groups of the lineup, as a roster manager's placement (rules, roles and logs
    apply). Others who are in one of those go where ``out_of_lineup`` says: on a CWL roster, whose groups
    are then exactly the picks, back to what they had answered; elsewhere from Confirmed to the
    substitutes. Nobody is removed, locked signups stay where they are, and so does who is ``held_back``.
    And nobody is added: a pick who has left the roster since is left out."""
    db = bot.db
    now = now or datetime.now(UTC)
    dropped: list[tuple[str, str, str]] = []  # who isn't picked any more: (name, from, to)
    results: list[SignupResult] = []
    roles = RoleChanges()
    async with guild_lock(roster["guild_id"]):
        current_roster = await repo.get_roster(db, roster["id"])
        if current_roster is None:
            raise RosterError("This roster no longer exists.")
        lineup = await repo.lineup_groups(db, current_roster, rotators=bool(rotators))
        groups = {g["id"]: g["name"] for g in await repo.list_groups(db, roster["id"])}
        current = {m["player_tag"]: m for m in await repo.list_members(db, roster["id"])}
        done = Applied()
        parts = list(zip((confirmed, rotators, substitutes), lineup, strict=True))
        picks = {tag: gid for tags, gid in parts for tag in tags}
        held = held_back(current, {tag: groups[gid] for tag, gid in picks.items()})
        done.errors += held.values()
        if gone := [tag for tag in picks if tag not in current]:
            names, reason = await war_repo.player_names(db, gone), repo.Reason("no longer on the roster")
            done.errors += [Skipped(safe_name(names.get(tag), tag), tag, reason) for tag in gone]
        leaving = await repo.out_of_lineup(db, current_roster, lineup, current.values(), picks)
        for tag, gid in leaving.items():
            m = current[tag]
            await repo.set_member_group(db, roster["id"], tag, gid, by_manager=gid == lineup.substitutes)
            dropped.append((safe_name(m["name"], tag), m["group_name"], groups[gid]))
        for tags, gid in parts:
            todo = [t for t in tags if t in current and t not in held and current[t]["group_id"] != gid]
            if not todo:
                continue
            res, changes = await _signup_locked(
                db,
                current_roster,
                todo,
                {},  # they're all on the roster, so nobody has to be looked up
                actor=actor,
                group_id=gid,
                as_manager=True,
                placed_by_manager=True,
                now=now,
            )
            results.append(res)
            roles.update(changes)
        placed = {m["player_tag"]: m["group_id"] for m in await repo.list_members(db, roster["id"])}
    merged = SignupResult(
        moved=[x for r in results for x in r.moved],
        moved_from=[x for r in results for x in r.moved_from],
    )
    await _after_signup(bot, guild, current_roster, merged, roles, actor, as_manager=True)
    if dropped:
        names, was_in, to = map(list, zip(*dropped, strict=True))
        await _log_change(bot, guild, current_roster, actor, "moved", names, groups=to, was_in=was_in)
        await refresh_post(bot, roster["id"])
    done.counts = Counter(groups[gid] for tag, gid in picks.items() if placed.get(tag) == gid)
    places = {tag: groups.get(gid) for tag, gid in placed.items()}
    done.down = steps_down(current, places, [groups[gid] for gid in lineup if gid is not None])
    done.errors += [x for r in results for x in r.errors]
    done.changed = merged.changed or bool(dropped)
    return done


async def set_lock(bot, guild: discord.Guild, roster, raw: str, *, locked: bool, actor) -> str:
    """Lock (or unlock) a signup in its group, so suggestions and Apply leave it where it is.
    Returns the reply; raises ResolveError for a player who isn't signed up."""
    tags = repo.parse_tags(raw)
    if not tags:
        raise ResolveError("Give a player tag.")
    tag = tags[0]
    async with guild_lock(roster["guild_id"]):
        member = next(
            (m for m in await repo.list_members(bot.db, roster["id"]) if m["player_tag"] == tag), None
        )
        if member is None or not await repo.set_locked(bot.db, roster["id"], tag, locked):
            raise ResolveError(f"**{tag}** isn't signed up for this roster.")
    name = safe_name(member["name"], tag)
    await _log_change(bot, guild, roster, actor, "locked" if locked else "unlocked", [name])
    if not locked:
        return f"Unlocked **{md_name(name)}**."
    group = md_name(member["group_name"], "no group")
    return (
        f"{ICONS['lock']} Locked **{md_name(name)}** in **{group}**: suggestions and Apply won't move them."
    )


async def delete_roster(
    bot, guild: discord.Guild, roster_id: int, *, now: datetime | None = None
) -> str | None:
    """Delete a roster: its signups go, the roster role is taken back from anyone with no other
    roster giving it, and the post keeps its final lineup with the buttons removed. Returns the
    roster's name, or None if it was already gone."""
    db = bot.db
    now = now or datetime.now(UTC)
    async with guild_lock(guild.id):
        roster = await repo.get_roster(db, roster_id)
        if roster is None:
            return None
        members = await repo.list_members(db, roster_id)
        final = await roster_embed(bot, roster, now=now, deleted_at=now)
        await repo.delete_roster(db, roster_id)
    await _drop_roles(bot, guild, roster, {m["user_id"] for m in members if m["user_id"]})
    if roster["channel_id"] and roster["message_id"]:
        async with post_lock(roster_id):
            try:
                channel = await open_channel(bot, roster["channel_id"])
                await channel.get_partial_message(roster["message_id"]).edit(embed=final, view=None)
            except FAILURES as e:
                log.info("Couldn't update the deleted roster's post: %s", e)
            _state().signatures.pop(roster_id, None)
    return roster["name"]


async def _drop_roles(bot, guild: discord.Guild, roster, users: Iterable[int]) -> None:
    """Take the roster role back from users who no longer have an account on a roster giving it."""
    role_id = roster["role_id"]
    if not role_id:
        return
    for uid in set(users):
        if not await repo.user_keeps_role(bot.db, roster["guild_id"], role_id, uid):
            await _set_role(guild, uid, role_id, add=False)


async def _set_role(guild: discord.Guild, user_id: int, role_id: int, *, add: bool) -> None:
    role = guild.get_role(role_id)
    member = guild.get_member(user_id)
    if role is None or member is None:
        return
    try:
        if add and role not in member.roles:
            await member.add_roles(role, reason="Roster signup")
        elif not add and role in member.roles:
            await member.remove_roles(role, reason="Roster opt-out")
    except (discord.Forbidden, discord.HTTPException) as e:
        log.warning("Roster role update failed: %s", e)


CHANGE_WORDS = {  # what the log calls a verb
    "joined": "signed up",
    "added": "signed up",  # by a manager
    "scoring changed": "is now the suggestion scoring",
    "locked": "locked in their group",
}
CHANGE_COLORS = {"up": discord.Color.green(), "down": discord.Color.red(), "": discord.Color.blue()}


def _lineup_change(verb: str, group: str | None, old: str | None, came_from: str | None) -> str:
    """What a change does to the count of signups: "up" or "down", or "" when it stays, as between two
    groups, or when somebody who wasn't on the roster answers "Not participating"."""
    if verb in ("joined", "added"):
        before, after = old is not None, True
    elif verb in ("left", "removed"):
        before, after = True, False
    elif verb == "moved":
        before, after = came_from is None, True
    else:
        return ""
    before = before and not repo.is_not_participating(old)
    after = after and not repo.is_not_participating(group)
    return "" if before == after else "up" if after else "down"


def _change_line(
    verb: str, names: Sequence[str], group: str | None, old: str | None, came_from: str | None, room: int
) -> str:
    """``▲ **A** signed up: **Available to sub**`` or ``▼ **A** left, was in **Confirmed**``: with an arrow
    when the lineup gains or loses somebody."""
    was = "was" if len(names) == 1 else "were"
    if repo.is_not_participating(group) and not came_from:
        text = f"{'answered' if verb == 'joined' else f'{was} put in'} **{md_name(group)}**"
    else:
        text = f"{was} removed" if verb == "removed" else escape_markdown(CHANGE_WORDS.get(verb, verb))
        if group:
            text += f"{' to' if verb == 'moved' else ':'} **{md_name(group)}**"
    if came_from:
        text += f" from **{md_name(came_from)}**"
    elif old:
        text += f", {was} in **{md_name(old)}**"
    lead = arrow(way) if (way := _lineup_change(verb, group, old, came_from)) else ""
    return f"{lead} {names_text(names, room)} {text}".strip()


def change_embed(
    roster,
    verb: str,
    names: Sequence[str],
    actor_mention: str,
    *,
    groups: Sequence[str | None] = (),
    was_in: Sequence[str | None] = (),
    came_from: str | None = None,
    signed_up: int | None = None,
    clan_name: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """A roster change for the server log: the clan (badge) as the author, the roster as the
    title, who signed up (green ▲), left (red ▼) or moved, and who did it. ``groups`` (where each of
    them is now) and ``was_in`` (where each was until now) make one line for each group; ``came_from``:
    the roster they were moved from."""
    parts: dict[tuple[str | None, str | None], list[str]] = {}
    for name, group, old in zip_longest(names, groups, was_in):
        parts.setdefault((group, old), []).append(name)
    room = 3000 // len(parts)
    lines = [_change_line(verb, who, group, old, came_from, room) for (group, old), who in parts.items()]
    ways = {_lineup_change(verb, group, old, came_from) for group, old in parts} - {""}
    color = CHANGE_COLORS[ways.pop() if len(ways) == 1 else ""]
    text = f"{clip_lines(lines, 4000)}\nby {actor_mention}"
    e = discord.Embed(title=clip(md_name(roster["name"]), 256), description=text, color=color)
    clan_author(e, clan_name or roster["clan_tag"], roster["clan_tag"], badge_url)
    footer = f"Roster #{roster['id']}"
    if signed_up is not None:
        footer += f"{SEP}{signed_up}/{roster['max_members']} signed up"
    e.set_footer(text=footer)
    e.timestamp = at
    return e


async def _log_change(
    bot,
    guild: discord.Guild,
    roster,
    actor,
    verb: str,
    names: Sequence[str],
    *,
    groups: Sequence[str | None] = (),
    was_in: Sequence[str | None] = (),
    came_from: str | None = None,
) -> None:
    clan = await bot.db.get_clan_row(roster["clan_tag"])
    embed = change_embed(
        roster,
        verb,
        names,
        actor.mention,
        groups=groups,
        was_in=was_in,
        came_from=came_from,
        signed_up=await repo.signed_up_count(bot.db, roster["id"]),
        clan_name=clan["name"] if clan else None,
        badge_url=clan["badge_url"] if clan else None,
        at=datetime.now(UTC),
    )
    await send_server_log(bot, guild.id, "roster_change", embed)


# ------------------------------------------------------------------ pings

# Only the roster's players: never a role or @everyone typed into the message.
ROSTER_PING_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


def ping_chunks(header: str, users: Iterable[int], limit: int = 1900) -> list[str]:
    """Header followed by user mentions, split into messages under ``limit`` characters (a header
    longer than that is split too)."""
    chunks: list[str] = []
    while len(header) > limit:
        cut = header.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = header.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(header[:cut].rstrip())
        header = header[cut:].lstrip()
    cur = header + "\n"
    for uid in sorted(users):
        mention = f"<@{uid}> "
        if len(cur) + len(mention) > limit:
            chunks.append(cur.rstrip())
            cur = ""
        cur += mention
    chunks.append(cur.rstrip())
    return chunks


def post_link(roster) -> str | None:
    if roster["channel_id"] and roster["message_id"]:
        return (
            f"https://discord.com/channels/{roster['guild_id']}/{roster['channel_id']}/{roster['message_id']}"
        )
    return None


async def open_groups(db, roster) -> list[Mapping[str, Any]]:
    """The groups players may pick themselves."""
    groups = await repo.list_groups(db, roster["id"]) if roster["allow_group_selection"] else []
    return [g for g in groups if not g["managers_only"]]


def not_participating_group(groups: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    return next((g for g in groups if repo.is_not_participating(g["name"])), None)


def _time_left(roster, kind: str, when: str) -> str:
    """``Signups for **CWL** close in 3 hours.`` or ``**CWL** starts in 3 hours.``"""
    name = f"**{md_name(roster['name'])}**"
    if kind == "end":
        return f"Signups for {name} close {ts(when, 'R')}."
    return f"{name} starts {ts(when, 'R')}."


async def _ask_for_answers(db, roster, opening: str) -> str:
    """The ping for those who haven't answered. It's also true for somebody who signed another account
    up already."""
    text = f"{ICONS['time']} {opening} You have an account in the clan that hasn't answered yet."
    link = post_link(roster)
    if not link:
        return f"{text} Sign up with `/roster signup`."
    out = not_participating_group(await open_groups(db, roster))
    choice = f" or choose **{md_name(out['name'])}**" if out else ""
    return f"{text} Sign up{choice}: {link}"


async def autoping_header(db, roster, kind: str, when: str) -> str:
    opening = _time_left(roster, kind, when)
    if typed := roster["autoping_message"]:
        text, link = f"{ICONS['time']} {opening} {typed}", post_link(roster)
        return f"{text}\nSign up here: {link}" if link else text
    return await _ask_for_answers(db, roster, opening)


@dataclass(frozen=True)
class Unanswered:
    """Who has an account in the roster's clan that could sign up but hasn't: it meets the Town Hall /
    hero rules, isn't on another roster of the category (unless allowed), and its owner hasn't
    reached the per-player limit."""

    users: set[int]  # on Discord
    unlinked: int  # more such accounts, which nobody has linked


async def unregistered_targets(db, roster) -> set[int]:
    """The Discord users /roster ping and the auto-ping mean by "unregistered"."""
    return (await who_hasnt_answered(db, roster)).users


async def who_hasnt_answered(db, roster) -> Unanswered:
    members = await repo.list_members(db, roster["id"])
    signed = {m["player_tag"] for m in members}
    others = (
        {} if roster["allow_multi_signup"] else await repo.tags_on_other_rosters(db, roster, said_no=True)
    )
    clan_tags = [
        r["player_tag"]
        for r in await db.clan_member_rows(roster["clan_tag"])
        if r["player_tag"] not in signed
        and r["player_tag"] not in others
        and repo.check_eligibility(roster, r["town_hall"], r["heroes_total"]) is None
    ]
    links = await db.links_for_tags(set(clan_tags) | signed)
    users = repo.compute_ping_targets("unregistered", members, clan_tags, links)
    limit = roster["max_accounts_per_user"]
    if limit:
        counts = Counter(m["user_id"] for m in members if m["user_id"] and repo.participates(m))
        users = {u for u in users if counts[u] < limit}
    return Unanswered(users, sum(t not in links for t in clan_tags))


def unlinked_line(n: int, *, more: bool = False) -> str:
    """Why a ping for those who haven't answered doesn't reach ``n`` (more) members."""
    others = f"{n} more" if more else str(n)
    if n == 1:
        return f"-# {others} member hasn't signed up but isn't linked, so they can't be pinged."
    return f"-# {others} members haven't signed up but aren't linked, so they can't be pinged."


def away_line(n: int, *, more: bool = False) -> str:
    """Why a ping doesn't reach ``n`` people with a linked account: ``more`` than those it's for, else of
    those with an account that hasn't answered (they may have signed another one up)."""
    who, nt = ("person", "isn't") if n == 1 else ("people", "aren't")
    who = f"more {who}" if more else f"{who} with an account that hasn't answered"
    return f"-# {n} {who} {nt} in this server, so they can't be pinged."


@dataclass(frozen=True)
class PingPlan:
    """What /roster ping is going to do."""

    users: set[int] = field(default_factory=set)
    who: str = ""  # which people, as in "2 people who are signed up for **CWL**"
    text: str = ""  # posted above their names
    nobody: str = ""  # why there's nobody to ping
    nobody_here: str = ""  # the same when none of the ``users`` are in the server
    unlinked: int = 0  # members it would also be for if they were linked
    away: int = 0  # people it would also be for if they were in the server


async def plan_ping(
    db, roster, option: str, group: Mapping[str, Any] | None, typed: str | None, now: datetime
) -> PingPlan:
    """``group``: whoever is in it, whatever the ``option``. ``typed``: a leader's own words; without them
    the text says why somebody is pinged."""
    name = f"**{md_name(roster['name'])}**"
    link = post_link(roster)
    by_clan = group is None and option in ("missing", "unregistered")
    if by_clan and not await db.clan_member_rows(roster["clan_tag"]):
        clan = await _clan_name(db, roster)
        return PingPlan(nobody=f"I haven't read the members of {clan} yet. Try again in a few minutes.")
    if group is None and option == "unregistered":
        plan = await _plan_for_answers(db, roster, name, typed, now)
    else:
        plan = await _plan_for_signups(db, roster, name, option, group)
        plan = replace(plan, text=f"{plan.text}: {link}" if link else f"{plan.text}.")
    if typed:
        with_link = link and link not in typed
        plan = replace(plan, text=f"{name}: {typed}" + (f"\n{link}" if with_link else ""))
    return plan


async def _plan_for_answers(db, roster, name: str, typed: str | None, now: datetime) -> PingPlan:
    count, most = await repo.signed_up_count(db, roster["id"]), roster["max_members"]
    if not typed and not repo.signups_open(roster, now):
        why = f"Signups for {name} are closed, so nobody can answer. Use `/roster open` first, or write a"
        return PingPlan(nobody=f"{why} `message` to ping them anyway.")
    if not typed and count >= most:
        why = f"{name} is full ({count} of {most}), so nobody else can sign up."
        return PingPlan(nobody=f"{why} Write a `message` to ping them anyway.")
    them = await who_hasnt_answered(db, roster)
    opening, start = f"Signups for {name} are open.", repo.as_dt(roster["start_time"])
    if roster["end_time"]:
        opening = _time_left(roster, "end", roster["end_time"])
    elif start and start > now:
        opening = _time_left(roster, "start", roster["start_time"])
    who, n = f"in the clan with an account that hasn't answered for {name}", len(them.users)
    people, are, nt = ("person", "is", "isn't") if n == 1 else ("people", "are", "aren't")
    outside = f"The **{n}** {people} who {are} {who} {nt} in this server, so nobody can be pinged."
    more = f"\n{unlinked_line(them.unlinked, more=True)}" if them.unlinked else ""
    return PingPlan(
        users=them.users,
        who=who,
        text=await _ask_for_answers(db, roster, opening),
        nobody=f"Everybody in the clan who can sign up and has a linked account has answered.{more}",
        nobody_here=f"{outside}{more}",
        unlinked=them.unlinked,
    )


async def _plan_for_signups(db, roster, name: str, option: str, group) -> PingPlan:
    members = await repo.list_members(db, roster["id"])
    in_clan = {r["player_tag"] for r in await db.clan_member_rows(roster["clan_tag"])}
    links = await db.links_for_tags(m["player_tag"] for m in members)
    meant = signed = [m for m in members if repo.participates(m)]
    who, text = f"signed up for {name}", f"You're on the roster {name}"
    nobody = f"Nobody is signed up for {name} yet."
    if group is not None:
        where = f"**{md_name(group['name'])}**"
        meant = [m for m in members if m["group_id"] == group["id"]]
        who, text = f"in {where} on {name}", f"You're in {where} on the roster {name}"
        nobody = f"Nobody is in {where} yet."
    elif option == "missing":
        clan = await _clan_name(db, roster)
        meant = [m for m in signed if m["player_tag"] not in in_clan]
        who, text = (
            f"signed up for {name} but not in {clan}",
            f"You're signed up for {name} but not in {clan} yet",
        )
        if signed:
            nobody = "Everybody who signed up is in the clan."
    if meant:
        nobody = f"None of the players {who} are linked, so nobody can be pinged."
    here = f"None of the players {who} are linked to anybody in this server, so nobody can be pinged."
    users = repo.compute_ping_targets(option, members, in_clan, links, group["id"] if group else None)
    return PingPlan(users, who, text, nobody, here)


async def only_reachable(guild: discord.Guild, plan: PingPlan) -> PingPlan:
    """The plan without those who aren't in the server: a mention wouldn't reach them there, only show
    the server somebody it may not know."""
    away = await not_on_server(guild, plan.users)
    if not away:
        return plan
    return replace(plan, users=plan.users - away, nobody=plan.nobody_here, away=len(away))


async def _clan_name(db, roster) -> str:
    clan = await db.get_clan_row(roster["clan_tag"])
    return f"**{md_name(clan['name'])}**" if clan else f"`{roster['clan_tag']}`"


async def send_autoping(bot, roster, kind: str, when: str) -> int:
    """Ping unregistered members for one auto-ping window. Returns how many users were pinged.
    Raises ``Undelivered`` while Discord can't take the first message (the others only add names)."""
    channel_id = roster["autoping_channel_id"] or roster["channel_id"]
    if not channel_id:
        return 0
    if await repo.signed_up_count(bot.db, roster["id"]) >= roster["max_members"]:
        return 0  # full: nobody else can sign up
    users = await unregistered_targets(bot.db, roster)
    users -= await not_on_server(bot.get_guild(roster["guild_id"]), users)
    if not users:
        return 0
    over = min(repo.as_dt(t) for t in (when, roster["end_time"]) if t)  # nobody can sign up after that
    # With the hours, as a leader may order a second ping for the same time.
    once = f"roster {roster['id']} {kind} {when} {roster[f'autoping_{kind}_hours']}"
    for n, chunk in enumerate(ping_chunks(await autoping_header(bot.db, roster, kind, when), users)):
        await send_to_channel(
            bot,
            channel_id,
            content=chunk,
            allowed_mentions=ROSTER_PING_MENTIONS,
            what=f"auto-ping of roster {roster['id']} (server {roster['guild_id']})",
            once=None if n else once,
            until=over,
        )
    return len(users)


# ------------------------------------------------------------------ roster post


TH_WIDTH, PLACE_WIDTH, TAG_WIDTH = 2, 2, 10  # columns in a row's box, the same in every roster


@dataclass(frozen=True)
class SortNumber:
    """The number in every row of a roster: the one its list is sorted by."""

    key: str
    head: str
    width: int
    meaning: str


HERO = SortNumber("heroes_total", "HERO", 3, "hero levels added up")
CUPS = SortNumber("trophies", "CUPS", 4, "trophies")


def _num(value: object) -> str:
    return MISSING if value is None else str(value)


def th_icons(town_halls: Iterable[int | None]) -> bool:
    """Whether each of these Town Halls has its game icon (a new one doesn't until it's uploaded).
    If one has none, all rows of a list show a number instead, so their columns stay in line."""
    return all(EMOJIS.town_hall(th) for th in town_halls)


def box_row(th: int | None, cells: Sequence[str], name: str, *, icons: bool) -> str:
    """``<TH19> ` 1 510 #9PPLLRRQ8` NAME``: the Town Hall, one box with the padded ``cells``, and the
    name last, so wide or emoji names can't push the columns out of line. One box, not one per
    column: on a phone each box takes the width of a letter from the name."""
    if icons:
        return f"{EMOJIS.town_hall(th)} {chip(' '.join(cells))} {name}"
    return f"{chip(' '.join([pad(_num(th or None), TH_WIDTH, right=True), *cells]))} {name}"


def box_title(heads: Sequence[str], *, icons: bool) -> str:
    """The row of column heads above ``box_row`` rows, in the same widths."""
    if icons:
        return f"{ICONS['clan']} {chip(' '.join(heads))} NAME"
    return f"{chip(' '.join([pad('TH', TH_WIDTH), *heads]))} NAME"


def clan_status(m: Mapping[str, Any]) -> str | None:
    """ "left" (seen leaving the roster's clan), "out" (not in it), or None (in it, or unknown)."""
    if _val(m, "in_clan") == 0:
        return "left" if _val(m, "left_clan") else "out"
    return None


def clan_mark(status: str | None) -> str:
    """The mark behind the name of who isn't in the clan. The group's heading says what it means:
    words in the rows would push most of these onto a second line on a phone."""
    return {"left": arrow("down"), "out": "○"}.get(status or "", "")


def member_row(n: int, m: Mapping[str, Any], number: SortNumber, tag_width: int, *, icons: bool) -> str:
    """One player's row: place, the number the list is sorted by, tag, name and ``clan_mark``."""
    cells = [
        pad(str(n), PLACE_WIDTH, right=True),
        pad(_num(_val(m, number.key)), number.width, right=True),
        pad(m["player_tag"], tag_width),
    ]
    name = f"{escape_markdown(cell_text(m['name'], NAME_WIDTH))} {clan_mark(clan_status(m))}".rstrip()
    return box_row(m["town_hall"], cells, name, icons=icons)


def section_header(name: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """``**Confirmed** · 17 · ▼ 2 left clan · ○ 1 not in clan``, which also says what the marks
    behind the names mean."""
    statuses = Counter(clan_status(m) for m in rows)
    parts = [f"**{md_name(name)}**", str(len(rows))]
    for status, words in (("left", "left clan"), ("out", "not in clan")):
        if statuses[status]:  # goes onto the next line as a whole
            parts.append(f"{clan_mark(status)} {statuses[status]} {words}".replace(" ", "\xa0"))
    return SEP.join(parts)


def roster_info(
    roster,
    signed_up: int,
    *,
    war_league: str | None = None,
    now: datetime | None = None,
    updated_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> list[str]:
    """The lines at the top of a roster post: league (CWL) or category and signups; role;
    requirements; times; closed / auto-ping; when it was last updated. Behind another fact the role
    and the times would break in the middle on a phone, so each has a line of its own. The deadline
    and the auto-ping stand there only while they're still to come."""
    now = now or datetime.now(UTC)
    if roster["category"] == "cwl" and war_league:
        kind = " ".join(x for x in (EMOJIS.war_league(war_league), f"**{war_league}**") if x)
    else:
        kind = category_label(roster["category"])
    count = f"{signed_up}/{roster['max_members']}"
    head = [kind, f"{chip(count)} signed up"]
    one_line = SEP.join(head)
    info = [one_line] if row_width(one_line) <= PHONE_POINTS else head
    if _val(roster, "role_id"):
        info.append(f"Role <@&{roster['role_id']}>")
    reqs = [th_range(roster["min_th"], roster["max_th"])]
    if roster["min_heroes"]:
        reqs.append(f"{ICONS['heroes']} **{roster['min_heroes']}+** hero levels")
    if _val(roster, "max_accounts_per_user"):
        reqs.append(f"Max **{roster['max_accounts_per_user']}** per player")
    if any(reqs):
        info.append(SEP.join(x for x in reqs if x))
    times = []
    if start := repo.as_dt(roster["start_time"]):
        times.append(f"{'Starts' if start > now else 'Started'} {ts(roster['start_time'], 'f')}")
    if roster["end_time"] and deleted_at is None and repo.signups_open(roster, now):
        times.append(f"Signups close {ts(roster['end_time'], 'R')}")
    info += [f"{ICONS['time']} {line}" for line in times]
    if deleted_at is not None:
        info.append(f"🗑️ **Deleted** {ts(deleted_at, 'R')}")
    elif repo.deadline_passed(roster, now):
        info.append(f"🔒 **Signups closed** {ts(roster['end_time'], 'R')}")
    elif roster["closed"]:
        info.append("🔒 **Signups are closed**")
    elif autoping := repo.describe_autoping(roster, now):
        info.append(f"🔔 {autoping}")
    if updated_at is not None:
        info.append(f"-# Updated {ts(updated_at, 'R')}")
    return info


def _sections(groups, members, sort_by: str) -> list[tuple[str, list]]:
    ordered = repo.sort_members(members, sort_by)
    sections: list[tuple[str, list]] = [
        (g["name"], [m for m in ordered if m["group_id"] == g["id"]]) for g in groups
    ]
    known = {g["id"] for g in groups}
    ungrouped = [m for m in ordered if m["group_id"] not in known]
    if ungrouped:
        sections.append(("No group", ungrouped))
    return sections


EMPTY_GROUPS_LABEL = "-# No one yet: "


def empty_groups_line(names: Sequence[str], limit: int = 1000) -> str | None:
    """``-# No one yet: Available to sub · Not participating``: the groups nobody is in, on one
    line at the end of the post (cut short with "N more" past ``limit`` characters). None when
    every group has someone."""
    if not names:
        return None
    out: list[str] = []
    used = len(EMPTY_GROUPS_LABEL)
    for i, name in enumerate(names):
        item = md_name(name)
        more = f"{SEP}{len(names) - i} more"
        if out and used + len(SEP) + len(item) + len(more) > limit:
            out.append(f"{len(names) - i} more")
            break
        out.append(item)
        used += len(SEP) + len(item)
    return EMPTY_GROUPS_LABEL + SEP.join(out)


def _by_league(rows: Sequence[str], leagues: Sequence[str], *, icons: bool) -> list[str]:
    """``rows`` sorted by trophies, with each league named above its first player: trophies only compare
    within one. Name and row are one entry, so a block of the post can't end between them."""
    out = list(rows)
    for i, league in enumerate(leagues):
        if i == 0 or league != leagues[i - 1]:
            icon = EMOJIS.league(league) if icons else ""
            out[i] = " ".join(x for x in ("-#", icon, league) if x) + f"\n{out[i]}"
    return out


def _body(sections, number: SortNumber, hidden: Sequence[int], *, icons: bool) -> list[list[str]]:
    """Each group's lines (its heading, then its rows), without the last ``hidden`` rows of each."""
    tag_width = max(TAG_WIDTH, *(len(m["player_tag"]) for _, rows in sections for m in rows))
    out = []
    for (name, rows), cut in zip(sections, hidden, strict=True):
        shown = [member_row(n, m, number, tag_width, icons=icons) for n, m in enumerate(rows, 1)]
        if number is CUPS:
            shown = _by_league(shown, league_groups([_val(m, "league") for m in rows]), icons=icons)
        lines = [section_header(name, rows), *shown[: len(rows) - cut]]
        if cut:
            lines.append(f"-# … {cut} more")
        out.append(lines)
    title = box_title(
        [pad(number.head, PLACE_WIDTH + 1 + number.width, right=True), pad("TAG", tag_width)], icons=icons
    )
    out[0].insert(0, title)
    return out


def _size(lines: Sequence[str]) -> int:
    return sum(len(x) for x in lines) + max(len(lines) - 1, 0)


def pack_sections(
    first_limit: int, sections: Sequence[Sequence[str]], limit: int = FIELD_LIMIT
) -> list[list[str]] | None:
    """Lay sections (a header line, then rows) out into the embed description (``first_limit``
    characters) and then blocks of ``limit`` (fields): whole sections where they fit, else split by
    lines, never leaving a header alone at the end of a block. None if a line can't fit anywhere."""
    chunks: list[list[str]] = [[]]
    limits = [first_limit]
    for sec in sections:
        cur = chunks[-1]
        sep = [""] if cur else []
        if _size(cur + sep + list(sec)) <= limits[-1]:
            cur.extend(sep + list(sec))
            continue
        if cur and _size(sec) <= limit:
            chunks.append(list(sec))
            limits.append(limit)
            continue
        pending = sep + list(sec)
        header_at = len(sep)
        header_chunk = -1
        for j, line in enumerate(pending):
            cur = chunks[-1]
            if _size(cur + [line]) <= limits[-1]:
                cur.append(line)
                if j == header_at:
                    header_chunk = len(chunks) - 1
                continue
            if len(line) > limit:
                return None
            carry = []
            if j == header_at + 1 and header_chunk == len(chunks) - 1 and cur:
                carry = [cur.pop()]
                while cur and cur[-1] == "":
                    cur.pop()
            chunks.append(carry)
            limits.append(limit)
            if line:
                chunks[-1].append(line)
            if j == header_at:
                header_chunk = len(chunks) - 1
    out = []
    for c in chunks:
        while c and c[0] == "":
            c.pop(0)
        while c and c[-1] == "":
            c.pop()
        out.append(c)
    return [out[0]] + [c for c in out[1:] if c]


def _assemble(
    base: discord.Embed, info: str, body: list[list[str]], *, one_block: bool = False
) -> discord.Embed | None:
    """The post, or None when it's too long. ``one_block``: also when the groups don't fit into the
    description alone, since Discord leaves a gap between it and a field."""
    room = DESCRIPTION_LIMIT - len(info) - 2
    if room <= 0:
        return None
    chunks = pack_sections(room, shorten_icons(body, room))
    if chunks is None or len(chunks) - 1 > (0 if one_block else MAX_FIELDS):
        return None
    e = base.copy()
    e.description = info + ("\n\n" + "\n".join(chunks[0]) if chunks[0] else "")
    for c in chunks[1:]:
        e.add_field(name="​", value="\n".join(c), inline=False)
    return e if len(e) <= EMBED_LIMIT else None


def render_roster_embed(
    roster,
    groups,
    members,
    clan_name: str | None,
    color: discord.Color,
    *,
    badge_url: str | None = None,
    war_league: str | None = None,
    now: datetime | None = None,
    updated_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> discord.Embed:
    """Pure: build the roster post from rows. The clan (badge, name and tag) is the author, the
    roster name the title; then the info lines, one row of column heads, and each group with
    someone in it as a bold header with its count and numbered rows; the empty groups share one
    line at the end. Everything is one block of text for as long as it fits: first with the Town
    Halls as icons, then as numbers; only then does it go on in a second block, and only after
    that are the last rows of the biggest groups cut, with "… N more" so nobody disappears
    silently. "Not participating" signups are listed but not counted as signed up."""
    if roster["color"] is not None:
        color = discord.Color(roster["color"])
    tag = roster["clan_tag"]
    base = discord.Embed(title=clip(md_name(roster["name"]), 256), url=clan_link(tag), color=color)
    clan_author(base, clip(name_and_tag(clan_name, tag, escape=False), 256), tag, badge_url)
    footer = (
        f"Roster #{roster['id']}{SEP}sorted by {repo.SORT_OPTIONS.get(roster['sort_by'], roster['sort_by'])}"
    )
    base.set_footer(text=footer)
    sitting_out = sitting_out_ids(groups)
    info = "\n".join(
        roster_info(
            roster,
            sum(m["group_id"] not in sitting_out for m in members),
            war_league=war_league,
            now=now,
            updated_at=updated_at,
            deleted_at=deleted_at,
        )
    )
    every = _sections(groups, members, roster["sort_by"])
    sections = [(name, rows) for name, rows in every if rows]
    if not sections:
        e = base.copy()
        e.description = info + "\n\nNobody has signed up yet."
        return e
    empty = empty_groups_line([name for name, rows in every if not rows])
    tail = [[empty]] if empty else []
    number = CUPS if roster["sort_by"] == "trophies" else HERO
    base.set_footer(text=f"{footer}{SEP}{number.head} = {number.meaning}")
    hidden = [0] * len(sections)
    for icons in (True, False):
        if icons and not th_icons(m["town_hall"] for m in members):
            continue
        e = _assemble(base, info, _body(sections, number, hidden, icons=icons) + tail, one_block=True)
        if e is not None:
            return e
    while True:
        e = _assemble(base, info, _body(sections, number, hidden, icons=False) + tail)
        if e is not None:
            return e
        shown = [len(rows) - cut for (_, rows), cut in zip(sections, hidden, strict=True)]
        if not any(shown):
            break
        i = max(range(len(shown)), key=lambda k: (shown[k], k))
        hidden[i] += 1
    e = base.copy()
    e.description = clip(info, DESCRIPTION_LIMIT - 60) + "\n\n-# Too many groups to show here."
    return e


async def _post_inputs(bot, roster) -> dict[str, Any]:
    clan = await bot.db.get_clan_row(roster["clan_tag"])
    return {
        "groups": await repo.list_groups(bot.db, roster["id"]),
        "members": await repo.list_members(bot.db, roster["id"]),
        "clan_name": clan["name"] if clan else None,
        "color": await guild_color(bot, roster["guild_id"]),
        "badge_url": clan["badge_url"] if clan else None,
        "war_league": clan["war_league"] if clan else None,
    }


async def roster_embed(
    bot,
    roster,
    *,
    now: datetime | None = None,
    updated: bool = True,
    deleted_at: datetime | None = None,
) -> discord.Embed:
    """The roster's post from the database (``updated``: with an "Updated <time>" line)."""
    now = now or datetime.now(UTC)
    data = await _post_inputs(bot, roster)
    return render_roster_embed(
        roster, **data, now=now, updated_at=now if updated else None, deleted_at=deleted_at
    )


def _signature(embed: discord.Embed, open_: bool) -> str:
    return json.dumps([embed.to_dict(), open_], sort_keys=True, default=str)


async def _render_post(bot, roster, now: datetime) -> tuple[discord.Embed, discord.ui.View, str]:
    """(embed, buttons, signature of what it shows apart from the "Updated" time)."""
    data = await _post_inputs(bot, roster)
    open_ = repo.signups_open(roster, now)
    plain = render_roster_embed(roster, **data, now=now)
    embed = render_roster_embed(roster, **data, now=now, updated_at=now)
    return embed, roster_view(roster["id"], closed=not open_), _signature(plain, open_)


def roster_view(roster_id: int, *, closed: bool = False) -> discord.ui.View:
    """The post's persistent buttons; Sign up and Opt out are greyed out while it's closed."""
    view = discord.ui.View(timeout=None)
    view.add_item(SignupButton(roster_id, disabled=closed))
    view.add_item(OptOutButton(roster_id, disabled=closed))
    view.add_item(RefreshButton(roster_id))
    view.add_item(EditButton(roster_id))
    return view


async def post_roster(
    bot, roster, channel, *, now: datetime | None = None
) -> tuple[discord.Message, list[int]]:
    """Post the roster in ``channel`` and make it the live post; an earlier post is deleted so
    only one set of buttons stays live. Returns the post, and the channel of the earlier one if that
    couldn't be deleted."""
    now = now or datetime.now(UTC)
    async with post_lock(roster["id"]):
        embed, view, sig = await _render_post(bot, roster, now)
        msg = await channel.send(embed=embed, view=view)
        await repo.update_roster(bot.db, roster["id"], channel_id=channel.id, message_id=msg.id)
        _state().signatures[roster["id"]] = sig
    old_channel, old_id = roster["channel_id"], roster["message_id"]
    if old_channel and old_id and old_id != msg.id:
        try:
            old = bot.get_channel(old_channel) or await bot.fetch_channel(old_channel)
            await old.get_partial_message(old_id).delete()
        except discord.NotFound:
            pass
        except FAILURES as e:
            log.info("Couldn't delete the old roster post: %s", e)
            return msg, [old_channel]
    return msg, []


async def refresh_post(
    bot, roster_id: int, *, only_if_changed: bool = False, now: datetime | None = None
) -> bool:
    """Re-render the posted roster message, if any (``only_if_changed``: skip it when nothing it
    shows has changed since the last edit). Returns whether the post was edited."""
    now = now or datetime.now(UTC)
    async with post_lock(roster_id):
        roster = await repo.get_roster(bot.db, roster_id)
        if roster is None or not roster["channel_id"] or not roster["message_id"]:
            return False
        embed, view, sig = await _render_post(bot, roster, now)
        signatures = _state().signatures
        if only_if_changed and signatures.get(roster_id) == sig:
            return False
        try:
            channel = await open_channel(bot, roster["channel_id"])
            await channel.get_partial_message(roster["message_id"]).edit(embed=embed, view=view)
        except discord.NotFound:
            await repo.update_roster(bot.db, roster_id, channel_id=None, message_id=None)
            signatures.pop(roster_id, None)
            return False
        except FAILURES as e:
            what = f"post of roster {roster_id} (server {roster['guild_id']})"
            not_updated(roster["channel_id"], what, e)
            return False
        signatures[roster_id] = sig
        return True


async def refresh_posts(bot, now: datetime) -> int:
    """The 5-minute refresh: re-render every live roster post whose content changed (new Town
    Halls, names, trophies, players leaving the clan). Returns how many were edited."""
    edited = 0
    for roster in await repo.posted_rosters(bot.db):
        if repo.post_is_live(roster, now):
            try:
                edited += await refresh_post(bot, roster["id"], only_if_changed=True, now=now)
            except Exception:
                log.exception("Roster post refresh failed for roster %s", roster["id"])
    return edited


async def close_past_deadlines(bot, now: datetime) -> list[int]:
    """Close every open roster whose signup deadline has passed and refresh its post. Returns
    the roster ids closed."""
    closed = []
    for roster in await repo.rosters_past_deadline(bot.db, now):
        await repo.update_roster(bot.db, roster["id"], closed=1)
        closed.append(roster["id"])
        try:
            await refresh_post(bot, roster["id"], now=now)
        except Exception:
            log.exception("Roster post refresh failed for roster %s", roster["id"])
    return closed


# ------------------------------------------------------------------ suggestions

SUGGEST_MAX_ROWS = 75  # three "Why?" menus, which leaves room for buttons below them
SUGGEST_FACTOR_COLUMNS = 3
SCORE_WIDTH = 3  # columns of a factor or the points: 0 to 100
SUB_ONLY = "🔁"  # behind the name of who only signed up as backup
THREE_PARTS = (
    "-# Rotators are in the team but don't start on day 1. Substitutes are backups: players who signed up "
    "to sub, or for fewer than 7 days."
)
FACTOR_HEADS = {
    "cwl": "CWL",
    "war": "WAR",
    "strength": "STR",
    "reliability": "REL",
    "legend": "RNK",
    "home": "HOME",
    "activity": "ACT",
}
FACTOR_ICONS = {  # utils.style.ICONS keys
    "cwl": "cwl",
    "war": "war",
    "strength": "heroes",
    "reliability": "done",
    "legend": "trophy",
    "home": "clan",
    "activity": "time",
}


def table_factors(weights: Mapping[str, int]) -> list[str]:
    """The factors a suggestion table shows: the highest-weighted ones above 0 (ties in factor
    order), at most ``SUGGEST_FACTOR_COLUMNS``."""
    used = [f for f in weights_mod.FACTORS if weights.get(f, 0) > 0]
    used.sort(key=lambda f: (-weights[f], weights_mod.FACTORS.index(f)))
    return used[:SUGGEST_FACTOR_COLUMNS]


def factor_cell(s: scoring.Scored, factor: str) -> str:
    """A factor as 0-100, or MISSING when it's the pool's typical value for lack of data."""
    return MISSING if factor in s.no_data else str(round(100 * s.parts[factor]))


def mark_meanings() -> dict[str, str]:
    """The marks behind a name in a suggestion: only for what a leader has to weigh before
    confirming somebody."""
    return {
        SUB_ONLY: "signed up as backup",
        ICONS["lock"]: "locked by a roster manager",
    }


def candidate_marks(c: scoring.Candidate) -> list[str]:
    """A player's marks (see ``mark_meanings``)."""
    applies = (c.backup, c.locked)
    return [mark for mark, applied in zip(mark_meanings(), applies, strict=True) if applied]


Picked = repo.Lineup[Sequence[scoring.Scored]]


def suggestion_order(scored: Sequence[scoring.Scored], picked: Picked) -> list[scoring.Scored]:
    """The lineup first, part by part as picked, then everyone else by score."""
    lineup = [s for part in picked for s in part]
    ids = {id(s) for s in lineup}
    return [*lineup, *(s for s in scored if id(s) not in ids)]


def suggestion_sections(
    scored: Sequence[scoring.Scored],
    picked: Picked,
    weights: Mapping[str, int],
    *,
    wanted: repo.Lineup[int | None],
    icons: bool,
    limit: int = SUGGEST_MAX_ROWS,
) -> list[list[str]]:
    """The table: a row of column heads, then who's picked for which part of the lineup and who
    isn't, each group under its heading and in rows like the roster post's. ``#`` is the place by
    points, the number the "Why?" menus have too; between it and the points are the three factors with
    the highest weights (0-100, ``—`` = nothing recorded). Only the first ``limit`` rows. ``wanted``: how
    many each part was to have, said where there are fewer (None: not said)."""
    factors = table_factors(weights)
    heads = ["#", *(FACTOR_HEADS[f] for f in factors), "PTS"]
    widths = [PLACE_WIDTH, *(max(SCORE_WIDTH, len(h)) for h in heads[1:])]

    def cells(values: Iterable[str]) -> list[str]:
        return [pad(value, width, right=True) for value, width in zip(values, widths, strict=True)]

    place = {id(s): i for i, s in enumerate(scored, 1)}

    def row(s: scoring.Scored) -> str:
        c = s.candidate
        numbers = cells([str(place[id(s)]), *(factor_cell(s, f) for f in factors), f"{s.score:.0f}"])
        name = " ".join([escape_markdown(cell_text(c.name, NAME_WIDTH)), *candidate_marks(c)])
        return box_row(c.town_hall, numbers, name, icons=icons)

    rest = suggestion_order(scored, picked)[sum(map(len, picked)) :]
    titles = ("Confirmed", "Rotators", "Substitutes", "Not picked")
    out = [[box_title(cells(heads), icons=icons)]]
    left = limit
    for title, group, number in zip(titles, (*picked, rest), (*wanted, None), strict=True):
        if not (left if group else number):  # a part nobody is left for is named too
            continue
        locked = sum(s.candidate.locked for s in group)
        count = f"{len(group)} of {number}" if number and len(group) < number else str(len(group))
        heading = SEP.join([f"**{title}**", count, *([f"{locked} locked"] if locked else [])])
        out.append([heading, *(row(s) for s in group[:left])])
        left -= min(left, len(group))
    out[:2] = [[line for section in out[:2] for line in section]]  # no gap below the column heads
    if len(scored) > limit:
        out[-1].append(f"-# … {len(scored) - limit} more")
    return out


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def history_line(counts: tuple[int, int]) -> str:
    cwl, wars = counts
    if not cwl and not wars:
        return "No CWL round or war on record yet"
    return f"{_count(cwl, 'CWL round')} and {_count(wars, 'war')} on record"


@dataclass
class Suggestion:
    """Everything ``/roster suggest`` shows: the ranked pool, the picks and what they rest on."""

    ranked: list[scoring.Scored]
    excluded: list[tuple[scoring.Candidate, str]]
    picked: Picked
    setting: weights_mod.ScoringSetting
    seasons: list[str]
    counts: tuple[int, int]  # (CWL wars, regular wars) on record for the pool
    elsewhere: dict[str, list[tuple[str, int]]] = field(default_factory=dict)  # tag -> CWL stars by month
    cwl_unanswered: int = 0  # players whose CWL in other clans couldn't be looked up just now
    ranked_weeks: int = weeks_repo.DEFAULT_WEEKS  # whose attacks count
    ranked_unanswered: int = 0  # players whose past ranked weeks couldn't be looked up just now

    @property
    def locked_confirmed(self) -> int:
        return sum(s.candidate.locked for s in self.picked.confirmed)


async def look_up_cwl(
    bot, tags: Sequence[str], cwl_seasons: int, weights: Mapping[str, int], now: datetime
) -> int:
    """Look up signups' CWL seasons that aren't on record here, if CWL counts for the score at all. The
    suggestion goes on without them when that fails. Returns how many players nobody answered for."""
    lookup = getattr(bot, "cwl_lookup", None)
    if lookup is None or not (weights.get("cwl") or weights.get("reliability")):
        return 0
    try:
        return await lookup.fill_gaps(tags, cwl_seasons, now)
    except Exception:
        log.exception("Couldn't look up CWL seasons that aren't on record")
        return 0


async def look_up_ranked(
    bot, tags: Sequence[str], weeks: int, weights: Mapping[str, int], now: datetime
) -> int:
    """The same at the game, for signups' ranked weeks, if Ranked counts for the score."""
    if not weights.get("legend"):
        return 0
    try:
        return await bot.ranked_lookup.fill_gaps(tags, weeks, now)
    except Exception:
        log.exception("Couldn't look up ranked weeks that aren't on record")
        return 0


async def build_suggestion(
    bot,
    roster,
    *,
    size: int,
    substitutes: int,
    rotators: int | None = None,
    cwl_seasons: int,
    ranked_weeks: int = weeks_repo.DEFAULT_WEEKS,
    setting: weights_mod.ScoringSetting,
    now: datetime,
) -> Suggestion:
    """Score who signed up with ``setting``'s weights and pick the lineup from them (locked signups
    stay where they are). Reads stored data; live lookups only fill what's missing (each capped)."""
    db = bot.db
    rows = await repo.suggestion_candidate_rows(db, roster)
    candidates = [scoring.Candidate.from_row(r) for r in rows]
    for c, r in zip(candidates, rows, strict=True):
        c.backup = repo.only_backup(roster, r)
    links = await db.links_for_tags([c.tag for c in candidates])
    others = {} if roster["allow_multi_signup"] else await repo.tags_on_other_rosters(db, roster)
    eligible, excluded = scoring.split_eligible(roster, candidates, linked=links, other_rosters=others)
    await fill_missing_strength(bot, eligible)
    tags = [c.tag for c in eligible]
    joins = await scoring.clan_joins(db, roster["clan_tag"], tags)
    for c in eligible:
        c.joined_at = joins.get(c.tag)
    unanswered = await asyncio.gather(
        look_up_cwl(bot, tags, cwl_seasons, setting.weights, now),
        look_up_ranked(bot, tags, ranked_weeks, setting.weights, now),
    )
    leagues = await weeks_repo.looked_up_leagues(db, tags, now)
    for c in eligible:
        c.league = leagues.get(c.tag, c.league)
    histories, seasons = await scoring.load_histories(
        db, tags, cwl_seasons=cwl_seasons, ranked_weeks=ranked_weeks, now=now
    )
    since = now - timedelta(days=scoring.WAR_LOOKBACK_DAYS)
    counts = await scoring.history_counts(db, tags, seasons, since)
    tracked = roster["clan_tag"] in await db.get_guild_clans(roster["guild_id"])
    ranked = scoring.score_candidates(
        eligible, histories, now, setting.weights, roster_clan_tag=roster["clan_tag"], clan_tracked=tracked
    )
    if roster["category"] == "cwl" and rotators is None:
        rotators = scoring.default_rotators(size)
    lineup = await repo.find_lineup(db, roster)
    picked = scoring.pick(ranked, size, substitutes, groups=lineup, rotators=rotators)
    shown = suggestion_order(ranked, picked)[:SUGGEST_MAX_ROWS]
    # The stars won in any clan: in the last CWLs, also those we have no lineup of, and in the ones the
    # score rests on. This month's comes on top while it's on, for who has stars in it already.
    month = cwl_season_id(now)
    playing = now < cwl_over(month)
    months = {*recent_months(now, cwl_seasons + playing), *seasons}
    elsewhere = await cwl_stars.season_stars(db, [s.candidate.tag for s in shown], months)
    if playing:
        elsewhere = {t: [(m, n) for m, n in stars if n or m != month] for t, stars in elsewhere.items()}
    return Suggestion(
        ranked,
        excluded,
        picked,
        setting,
        seasons,
        counts,
        elsewhere,
        cwl_unanswered=unanswered[0],
        ranked_weeks=ranked_weeks,
        ranked_unanswered=unanswered[1],
    )


def recent_months(now: datetime, count: int) -> list[str]:
    """The ``count`` most recent calendar months (UTC) as "YYYY-MM", newest first."""
    year, month, out = now.year, now.month, []
    for _ in range(max(0, count)):
        out.append(f"{year}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return out


def season_names(seasons: Iterable[str]) -> str:
    """``["2026-12", "2026-11"]`` -> "Nov and Dec 2026": oldest first, each year named once."""
    seasons = sorted(seasons)
    names = [cwl_season_label(s) for s in seasons]
    for i, following in enumerate(seasons[1:]):
        if following[:4] == seasons[i][:4]:
            names[i] = names[i].split()[0]
    return " and ".join(filter(None, [", ".join(names[:-1]), *names[-1:]])) or "none recorded"


def suggestion_head(
    scored: Sequence[scoring.Scored],
    counts: tuple[int, int],
    size: int,
    locked_confirmed: int,
    *,
    rotators: bool = False,
) -> list[str]:
    """The lines above the table: who there is to choose from, and what the marks in it mean."""
    lines = [
        f"**{len(scored)}** player{'' if len(scored) == 1 else 's'} to choose from",
        history_line(counts),
    ]
    elsewhere = sum(bool(s.history.cwl_elsewhere) for s in scored)
    if elsewhere:
        lines.append(f"-# More CWL for {_count(elsewhere, 'player')} from {CREDIT}")
    if locked_confirmed > size:
        lines.append(f"-# {locked_confirmed} locked players are already in Confirmed (size {size})")
    used = {mark for s in scored for mark in candidate_marks(s.candidate)}
    lines += [f"-# {mark} {meaning}" for mark, meaning in mark_meanings().items() if mark in used]
    if rotators and scored:
        lines.append(THREE_PARTS)
    return lines


def render_suggestion_embeds(
    roster,
    scored: Sequence[scoring.Scored],
    excluded: Sequence[tuple[scoring.Candidate, repo.Reason]],
    *,
    size: int,
    substitutes: int,
    setting: weights_mod.ScoringSetting,
    counts: tuple[int, int],
    seasons: Sequence[str],
    locked_confirmed: int,
    color: discord.Color | None,
    rotators: int | None = None,
    picked: Picked | None = None,
    show_scoring: bool = True,
    cwl_unanswered: int = 0,
    ranked_weeks: int = weeks_repo.DEFAULT_WEEKS,
    ranked_unanswered: int = 0,
) -> list[discord.Embed]:
    """Pure: the ranked suggestion table plus how the score works and who was left out.
    ``picked``: from ``scoring.pick``; by score when not given. ``rotators``: how many were asked for on a
    CWL roster.
    ``locked_confirmed``: locked players already in Confirmed (a note when more than ``size``).
    ``show_scoring``: for a roster manager, so with the preset and weights (a clan's priorities
    aren't shown to members) and what to do about players who aren't eligible, or whose CWL or ranked weeks
    couldn't be looked up (``cwl_unanswered``, ``ranked_unanswered``)."""
    picked = picked or repo.Lineup(scored[:size], [], scored[size : size + substitutes])
    wanted = repo.Lineup(size, rotators, None if rotators is None else substitutes)
    how = scoring_text(setting, seasons, ranked_weeks, show_scoring=show_scoring)
    fields = [("How the score works", how)]
    if excluded:
        left_out = [Skipped(safe_name(c.name, c.tag), c.tag, reason) for c, reason in excluded]
        fields.append(("Not eligible", skipped_text(left_out, ways_on=show_scoring)))

    title = clip(f"Suggested lineup · {md_name(roster['name'])}", 256)
    room = EMBED_LIMIT - len(title) - sum(len(name) + len(value) for name, value in fields)
    head = suggestion_head(scored, counts, size, locked_confirmed, rotators=rotators is not None)
    if cwl_unanswered and show_scoring:
        head.append(
            f"{ICONS['warning']} ClashKing didn't answer for {_count(cwl_unanswered, 'player')}. "
            "Suggest again in a minute to include their CWL."
        )
    if ranked_unanswered and show_scoring:
        head.append(
            f"{ICONS['warning']} The ranked attacks of {_count(ranked_unanswered, 'player')} couldn't be "
            "looked up just now, so their Ranked score may lack some. Suggest again in a few minutes."
        )
    if scored and not show_scoring:
        head.append("-# Only a suggestion. The roster's own post shows who is confirmed.")
    top = "\n".join(head) + "\n\n"
    texts = ["Nobody eligible." if excluded else "Nobody has signed up yet."]
    rows = min(len(scored), SUGGEST_MAX_ROWS)
    icons = [(True, rows)] if rows and th_icons(s.candidate.town_hall for s in scored) else []
    for with_icons, limit in [*icons, *((False, n) for n in range(rows, 0, -1))]:
        table = suggestion_sections(
            scored, picked, setting.weights, wanted=wanted, icons=with_icons, limit=limit
        )
        first = min(room, DESCRIPTION_LIMIT) - len(top)
        blocks = pack_sections(first, shorten_icons(table, first), DESCRIPTION_LIMIT)
        if not blocks:
            continue
        texts = ["\n".join(block) for block in blocks]
        texts[0] = top + texts[0]
        if sum(map(len, texts)) <= room:
            break
    embeds = [discord.Embed(description=text, color=color) for text in texts]
    embeds[0].title = title
    for name, value in fields:
        embeds[-1].add_field(name=name, value=value, inline=False)
    return embeds


def last_weeks(n: int) -> str:
    """One isn't "last week": it's of two tournaments, except on a Monday."""
    return "last 7 days" if n == 1 else f"last {n} weeks"


def scoring_text(
    setting: weights_mod.ScoringSetting,
    seasons: Sequence[str],
    ranked_weeks: int = weeks_repo.DEFAULT_WEEKS,
    *,
    show_scoring: bool = True,
) -> str:
    """What the points in a suggestion are made of (``show_scoring`` as in the function above)."""
    cwl = f"CWL {season_names(seasons)}" if seasons else "CWL (none recorded yet)"
    lines = [
        f"**{setting.label}**: {weights_mod.describe(setting.weights)}"
        if show_scoring
        else "The weights and each player's breakdown are shown to roster managers.",
        "PTS = each factor (0-100) times its weight. The table shows the three that count most.",
        f"CWL and WAR = stars and destruction of the average attack, in {cwl} and in wars of the last "
        f"{scoring.WAR_LOOKBACK_DAYS} days.",
        f"RNK = the same for ranked attacks of the {last_weeks(ranked_weeks)}, without today.",
        "An attack counts less the lower the league it was made in (CWL, RNK) or the Town Hall it hit (WAR).",
        f"`{MISSING}` = nothing recorded, counts as average. In CWL: as average in the lowest league "
        "one of the others played in. In RNK: as average in the player's league.",
    ]
    return "\n".join(lines)[:FIELD_LIMIT]


async def apply_question(db, roster, picked: Picked) -> str:
    """What is asked before a suggested lineup is applied, from the signups as they are now: where the
    picks go and which of them stay where they are, who is a backup and still in the team, who isn't on
    the roster any more, and who loses their place. The groups have the names the roster gives them."""
    signups = {m["player_tag"]: m for m in await repo.list_members(db, roster["id"])}
    groups = await repo.lineup_names(db, roster)
    first = groups.confirmed
    names = {s.candidate.tag: safe_name(s.candidate.name, s.candidate.tag) for part in picked for s in part}
    picks = {s.candidate.tag: g for part, g in zip(picked, groups, strict=True) for s in part}
    held = held_back(signups, picks)
    goes = Counter(group for tag, group in picks.items() if tag in signups and tag not in held)
    gone = [name for tag, name in names.items() if tag not in signups]
    stand_ins = [
        names[tag]
        for tag, group in picks.items()
        if group == first != groups.substitutes  # else everybody goes to Substitutes, and nobody is confirmed
        and tag in signups
        and tag not in held
        and repo.only_backup(roster, signups[tag])
    ]
    ids = {g["id"]: g["name"] for g in await repo.list_groups(db, roster["id"])}
    lineup = await repo.find_lineup(db, roster)
    leaving = await repo.out_of_lineup(db, roster, lineup, signups.values(), picks)
    places = {tag: ids.get(gid, groups.substitutes) for tag, gid in leaving.items()}
    places |= {tag: group for tag, group in picks.items() if tag not in held}
    down = steps_down(signups, places, groups)
    lines = [f"Apply this lineup to **{md_name(roster['name'])}**?"]
    if goes:
        lines.append(SEP.join(f"**{n}** → {md_name(group)}" for group, n in goes.items()))
    if held:
        lines.append(f"**{len(held)}** {'stays' if len(held) == 1 else 'stay'} where they are:")
        lines.append(skipped_text([*held.values()], 600))
    lines.append("")
    if stand_ins:
        n = f"{SUB_ONLY} **{len(stand_ins)}** for {md_name(first)}"
        lines.append(f"{n} signed up as backup: {names_text(stand_ins, 300)}")
    if gone:
        lines.append(f"No longer on the roster, so left out: {names_text(gone, 300)}")
    for (was, to), who in down.items():
        one = len(who) == 1
        way = f"move{'s' if one else ''} from {md_name(was)}" if was else f"go{'es' if one else ''} back"
        text = names_text(who, 600 // len(down))
        lines.append(f"{arrow('down')} **{len(who)}** {way} to {md_name(to)}: {text}")
    lines.append("-# Nobody is removed, and locked players stay where they are.")
    return "\n".join(lines)


def below_suggestion(suggestion: Sequence[discord.Embed], embed: discord.Embed) -> list[discord.Embed]:
    """A suggestion with ``embed`` below it, next to the buttons: above such a long message nobody would
    see it on a phone. When both are too much for one message, the notes under the lineup go, then
    the lineup."""
    lineup = [discord.Embed(title=e.title, description=e.description, color=e.color) for e in suggestion]
    for shown in (suggestion, lineup):
        if sum(len(e) for e in (*shown, embed)) <= EMBED_LIMIT:
            return [*shown, embed]
    return [embed]


# ------------------------------------------------------------------ ephemeral pickers


class EphemeralView(ExpiringView):
    """A private view: errors are answered, and its controls grey out when it times out (see
    ExpiringView: every click keeps the newest token that can still edit it). Set ``origin`` to
    the interaction whose response carries it."""

    _origin: discord.Interaction | None = None
    _working = False

    @property
    def origin(self) -> discord.Interaction | None:
        return self._origin

    @origin.setter
    def origin(self, interaction: discord.Interaction | None) -> None:
        self._origin = interaction
        if interaction is not None:
            self._client = interaction.client
            self.message = UpdatedReply(interaction)
            self.message_expires = getattr(interaction, "expires_at", None)
            self._schedule_cutoff()

    async def once(self, interaction: discord.Interaction, work: Callable[[], Awaitable[None]]) -> None:
        """Do ``work`` for a press. Another press before it's done (a double tap) changes nothing."""
        if self._working:
            await interaction.response.defer()
            return
        self._working = True
        try:
            await work()
        finally:
            self._working = False

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        await send_error(interaction, error)


class ChannelPicker(EphemeralView):
    """Where to post something: a channel menu. The caller and the bot must both be able to post
    there. A subclass posts it (``post``); ``name`` is escaped already."""

    scope: Scope = "bot"  # the managers who may

    def __init__(self, name: str, *, color: discord.Color | None) -> None:
        super().__init__(timeout=600)
        self.name, self.color = name, color
        self.channel_select = ChannelMenu()
        self.channel_select.callback = self.pick
        self.add_item(self.channel_select)

    def embed(self) -> discord.Embed:
        return discord.Embed(description=f"📨 Where should I post **{self.name}**?", color=self.color)

    async def post(self, interaction: discord.Interaction, channel) -> str:
        """Check that it's still there and may be posted in ``channel`` (else raise), acknowledge the
        click and post it. Returns the answer."""
        raise NotImplementedError

    async def pick(self, interaction: discord.Interaction) -> None:
        await require(interaction, self.scope)
        channel = await picked_channel(interaction.client, self.channel_select.values[0])
        text = await self.post(interaction, channel)
        self.stop()
        await interaction.edit_original_response(embed=ok_embed(text), view=None)


class PostButton(EphemeralView):
    """**Post** below the answer to a command that made something to post: opens the ``ChannelPicker``
    that ``picker`` makes (which checks the caller, and raises when the thing is gone)."""

    def __init__(self, picker: Callable[[discord.Interaction], Awaitable[ChannelPicker]]) -> None:
        super().__init__(timeout=600)
        self.picker = picker

    @discord.ui.button(label="Post", style=discord.ButtonStyle.primary)
    async def post(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        picker = await self.picker(interaction)
        await interaction.response.send_message(embed=picker.embed(), view=picker, ephemeral=True)
        picker.origin = interaction


# ------------------------------------------------------------------ "Why?" breakdown

WHY_CHUNK = 25  # options per select menu


def _attacks_detail(attacks: int, triples: int, stars: float | None, destruction: float | None) -> str:
    average = MISSING if stars is None else f"average {stars:.2f}★ {destruction or 0:.0f}%"
    return SEP.join((_count(attacks, "attack"), _count(triples, "triple"), average))


def _leagues_detail(made: Sequence[tuple[str, int, float]]) -> str:
    """The leagues of a player's attacks as (name, attacks, what one counts there), highest first: "Legend
    League x7, Titan League II x3 at 88%"."""
    made = sorted((m for m in made if m[1]), key=lambda m: -m[2])
    return ", ".join(
        name + (f" x{count}" if len(made) > 1 else "") + (f" at {share:.0%}" if share < 0.995 else "")
        for name, count, share in made
    )


def _factor_detail(factor: str, s: scoring.Scored) -> str:
    """The numbers behind one factor of a breakdown."""
    c, h = s.candidate, s.history
    if factor == "cwl":
        attacks = _attacks_detail(h.cwl_attacks, h.cwl_triples, h.cwl_avg_stars, h.cwl_avg_destruction)
        made = [
            (league or "unknown league", a.count, s.league_shares.get(league, 1.0))
            for league, a in h.cwl_leagues.items()
        ]
        return SEP.join(filter(None, (attacks, _leagues_detail(made))))
    if factor == "war":
        attacks = _attacks_detail(h.war_attacks, h.war_triples, h.war_avg_stars, h.war_avg_destruction)
        level = h.war_avg_level
        return f"{attacks} against TH{level:.1f}".removesuffix(".0") if level else attacks
    if factor == "strength":
        heroes = f"heroes {c.hero_pct:.0%} of max" if c.hero_pct is not None else "heroes not read yet"
        rushed = f"{c.rushed_pct:.0%} rushed" if c.rushed_pct is not None else "rushed not read yet"
        return SEP.join((f"TH{c.town_hall}" if c.town_hall else "TH unknown", heroes, rushed))
    if factor == "reliability":
        parts = [f"{used}/{avail} {kind}" for kind, used, avail in (
            ("war", h.war_used, h.war_available), ("CWL", h.cwl_used, h.cwl_available)) if avail]  # fmt: skip
        return SEP.join(parts) + " attacks used"
    if factor == "legend":
        a = h.ranked_total
        attacks = _attacks_detail(a.count, a.triples, a.stars / a.count, a.destruction / a.count)
        made = [
            (league, made_there.count, s.ranked_shares.get(league, 1.0))
            for league, made_there in scoring.ranked_attacks(c.league, h).items()
        ]
        return SEP.join((attacks, _leagues_detail(made)))
    if factor == "home":
        if s.parts["home"] <= 0:
            return "not in the roster's clan"
        days = scoring.days_since(c.joined_at, datetime.now(UTC)) if c.joined_at else None
        return f"in the clan {int(days)}d" if days is not None else "in the clan"
    if factor == "activity":
        return f"seen {int(s.seen_days)}d ago" if s.seen_days is not None else "not seen yet"
    return ""


def _no_data_detail(factor: str, s: scoring.Scored) -> str:
    """What a player counts as in a factor nothing is recorded for."""
    league = s.candidate.league
    if factor == "legend" and tier_number(league) is not None:
        return f"no data, so average in {current_name(league)}"
    if factor == "legend" or (factor == "cwl" and s.league_shares):
        return "no data, so average in the lowest league here"
    return "no data, so average"


def breakdown_lines(s: scoring.Scored) -> list[str]:
    """One line per factor that counts (weight > 0), then the factors that are off."""
    lines, off = [], []
    for f in weights_mod.FACTORS:
        w = s.weights.get(f, 0)
        label = weights_mod.LABELS[f]
        if not w:
            off.append(label)
            continue
        head = f"{ICONS[FACTOR_ICONS[f]]} {label}{SEP}{w}%"
        detail = _no_data_detail(f, s) if f in s.no_data else _factor_detail(f, s)
        lines.append(f"{head}{SEP}{round(100 * s.parts[f])}/100{SEP}{detail}")
    if off:
        lines.append(f"-# Off: {', '.join(off)}")
    return lines


def signup_line(c: scoring.Candidate) -> str:
    """Where a player signed up, or where a manager put them since. Not "answered": an import signs
    players up too, and nothing that is stored tells the two apart."""
    if not c.group:
        return "Signed up, in no group"
    mark = f"{SUB_ONLY} " if c.backup else ""
    if c.placed_by_manager:
        said = f"{SEP}signed up: {mark}**{md_name(c.answer)}**" if c.answer not in (None, c.group) else ""
        return f"Put in **{md_name(c.group)}** by a roster manager{said}"
    return f"{mark}Signed up: **{md_name(c.group)}**"


def breakdown_embed(
    s: scoring.Scored,
    *,
    rank: int,
    setting: weights_mod.ScoringSetting,
    elsewhere: Sequence[tuple[str, int]],
    seasons: Sequence[str],
    ranked_weeks: int = weeks_repo.DEFAULT_WEEKS,
    color: discord.Color | None,
) -> discord.Embed:
    """Why a player ranked where they did: where they signed up, each factor's weight, its 0-100 part
    and the numbers behind it ("no data" where the pool's typical value stood in), plus CWL stars from
    the in-game achievement. The signup and those stars are shown but not scored."""
    c = s.candidate
    lock = f" {ICONS['lock']}" if c.locked else ""
    lines = [
        f"`{c.tag}`{SEP}score **{s.score:.0f}**/100{SEP}{setting.label}",
        signup_line(c),
        "",
        *breakdown_lines(s),
    ]
    if s.history.cwl_elsewhere:
        played = [
            f"{md_name(clan)} ({cwl_season_label(m)})" for m, clan in sorted(s.history.cwl_elsewhere.items())
        ]
        lines.append(f"-# CWL with {' and '.join(played)}, from {CREDIT}")
    if elsewhere:
        lines.append("")
        lines += [
            f"{ICONS['cwl']} CWL stars, any clan{SEP}{cwl_season_label(month)}{SEP}{stars}★"
            for month, stars in elsewhere
        ]
        lines.append("-# From the in-game War League Legend achievement: shown, not scored.")
    window = f"regular wars: last {scoring.WAR_LOOKBACK_DAYS} days"
    window += f"{SEP}ranked attacks: {last_weeks(ranked_weeks)}"
    lines.append(f"-# CWL seasons: {season_names(seasons)}{SEP}{window}")
    return discord.Embed(
        title=clip(f"Why #{rank} · {md_name(c.name)}{lock}", 256),
        description=clip_lines(lines, DESCRIPTION_LIMIT),
        color=color,
    )


def why_options(
    shown: Sequence[scoring.Scored], ranks: Mapping[str, int] | None = None
) -> list[list[discord.SelectOption]]:
    """Options for the "Why?" menus, ``WHY_CHUNK`` per menu: "12. Name" (the score rank) with the
    tag and score. ``ranks``: tag -> rank (default: position in ``shown``)."""
    options = []
    for i, s in enumerate(shown, 1):
        c = s.candidate
        rank = ranks.get(c.tag, i) if ranks else i
        options.append(
            discord.SelectOption(
                label=clip(f"{rank}. {safe_name(c.name, c.tag)}", 100),
                value=c.tag,
                description=f"{c.tag}{SEP}score {s.score:.0f}",
            )
        )
    return [options[i : i + WHY_CHUNK] for i in range(0, len(options), WHY_CHUNK)]


WHY_TITLE_NAME = 60  # characters of each name in a "Why?" menu title (Discord allows 150 in all)


def why_placeholders(shown: Sequence[scoring.Scored]) -> list[str]:
    """Titles for the "Why?" menus, one per ``WHY_CHUNK`` players. One menu: "Why? Pick a
    player". More: each names its first and last player in table order, not numbers (the options
    carry score ranks, and the table lists the picks first, so ranks don't run in order)."""
    chunks = [shown[i : i + WHY_CHUNK] for i in range(0, len(shown), WHY_CHUNK)]
    if len(chunks) <= 1:
        return ["Why? Pick a player"] * len(chunks)
    out = []
    for chunk in chunks:
        first, last = (
            clip(safe_name(s.candidate.name, s.candidate.tag), WHY_TITLE_NAME) for s in (chunk[0], chunk[-1])
        )
        out.append(f"Why? {first} … {last}" if len(chunk) > 1 else f"Why? {first}")
    return out


class _WhySelect(discord.ui.Select):
    def __init__(self, options: list[discord.SelectOption], placeholder: str) -> None:
        super().__init__(placeholder=placeholder, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: SuggestView = self.view  # type: ignore[assignment]
        await interaction.response.send_message(embed=view.breakdown(self.values[0]), ephemeral=True)


class SuggestView(EphemeralView):
    """The "Why?" menus under a suggestion: picking a player answers privately with their
    breakdown (the suggestion itself isn't edited)."""

    def __init__(self, suggestion: Suggestion, *, color: discord.Color | None, timeout: float = 600) -> None:
        super().__init__(timeout=timeout)
        self.suggestion = suggestion
        self.color = color
        shown = suggestion_order(suggestion.ranked, suggestion.picked)
        self.shown = shown[:SUGGEST_MAX_ROWS]
        self.ranks = {s.candidate.tag: i for i, s in enumerate(suggestion.ranked, 1)}
        for options, title in zip(
            why_options(self.shown, self.ranks), why_placeholders(self.shown), strict=True
        ):
            self.add_item(_WhySelect(options, title))

    def breakdown(self, tag: str) -> discord.Embed:
        s = next((x for x in self.shown if x.candidate.tag == tag), None)
        if s is None:
            return fail_embed("That player isn't in this suggestion any more.")
        return breakdown_embed(
            s,
            rank=self.ranks[tag],
            setting=self.suggestion.setting,
            elsewhere=self.suggestion.elsewhere.get(tag, []),
            seasons=self.suggestion.seasons,
            ranked_weeks=self.suggestion.ranked_weeks,
            color=self.color,
        )


# ------------------------------------------------------------------ scoring weights


async def save_scoring(bot, roster_id: int, setting: weights_mod.ScoringSetting) -> Any:
    """Store a roster's scoring; returns the updated roster."""
    if await repo.get_roster(bot.db, roster_id) is None:
        raise RosterError("This roster no longer exists.")
    await repo.set_scoring(bot.db, roster_id, setting)
    return await repo.get_roster(bot.db, roster_id)


async def log_scoring(bot, guild: discord.Guild, roster, setting: weights_mod.ScoringSetting, actor) -> None:
    label = setting.label + SEP + weights_mod.describe(setting.weights)
    await _log_change(bot, guild, roster, actor, "scoring changed", [label])


class WeightsForm(discord.ui.Modal):
    """All weights at once, a line for each: a form holds at most five boxes. ``save`` gets the new
    setting."""

    def __init__(
        self,
        setting: weights_mod.ScoringSetting,
        save: Callable[[discord.Interaction, weights_mod.ScoringSetting], Awaitable[None]],
    ) -> None:
        super().__init__(title="Weights")
        self.setting, self.save = setting, save
        self.box = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, default=weights_mod.as_text(setting.weights), max_length=400
        )
        how = "0 = doesn't count. If they don't add up to 100, I scale them to 100%."
        self.add_item(discord.ui.Label(text="How much each counts", description=how, component=self.box))
        about = (f"**{weights_mod.LABELS[f]}**: {weights_mod.EXPLAIN[f]}" for f in weights_mod.FACTORS)
        self.add_item(discord.ui.TextDisplay("\n".join(about)))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            weights = weights_mod.read_text(self.box.value)
        except ValueError as e:
            raise ResolveError(f"{e} Nothing was changed.") from None
        await self.save(interaction, weights_mod.typed_setting(self.setting.preset, weights))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await send_error(interaction, error)


def signup_choices(
    roster,
    accounts: Sequence[Mapping[str, Any]],
    members: Mapping[str, Mapping[str, Any]],
    others: Mapping[str, str],
    *,
    can_pick_group: bool,
    full: bool = False,
) -> tuple[list[Mapping[str, Any]], list[str]]:
    """(accounts to offer in the Sign up form, notes about the rest). Accounts already on the
    roster are offered only when the player can pick a group (to switch) or takes "Not
    participating" back, and no manager put them where they are; ones that don't meet the
    requirements, are on another roster of the category or go past the per-player limit are listed
    with the reason, and so is everyone without a place when the roster is ``full``. Accounts the bot
    hasn't seen yet are offered (the signup checks them). "Not participating" signups don't use up
    the per-player limit."""
    offer: list[Mapping[str, Any]] = []
    notes: list[str] = []
    limit = roster["max_accounts_per_user"]
    slots = limit - _taking_part(accounts, members) if limit else None
    for a in accounts:
        tag, name = a["player_tag"], md_name(a["name"], a["player_tag"])
        m = members.get(tag)
        said_no = m is not None and not repo.participates(m)
        if m and not (can_pick_group or said_no):
            group = m["group_name"]
            notes.append(f"**{name}** is signed up" + (f" ({md_name(group)})" if group else "") + ".")
            continue
        if m and _val(m, "placed_by_manager"):
            notes.append(f"**{name}** {_placed(m['group_name'])}")
            continue
        if m and not said_no:
            offer.append(a)
            continue
        if not m and a["town_hall"]:
            reason = repo.check_eligibility(roster, a["town_hall"], _val(a, "heroes_total"))
            if reason:
                notes.append(f"**{name}**: {reason}.")
                continue
        if tag in others:
            notes.append(f"**{name}** is already on **{md_name(others[tag])}**.")
            continue
        if slots is not None and slots <= 0:
            notes.append(f"**{name}**: you already have the most accounts allowed ({limit}).")
            continue
        if full:
            notes.append(f"**{name}**: the roster is full ({roster['max_members']}).")
            continue
        offer.append(a)
    return offer, notes


def _placed(group: str | None) -> str:
    """Why a player can't change the group of an account, after its name."""
    where = f"**{md_name(group)}**" if group else "its place"
    return f"was put in {where} by a roster manager; ask one to move it."


def _taking_part(accounts: Iterable[Mapping[str, Any]], members: Mapping[str, Mapping[str, Any]]) -> int:
    """How many of ``accounts`` are on the roster and count toward the per-player limit."""
    return sum(a["player_tag"] in members and repo.participates(members[a["player_tag"]]) for a in accounts)


def picker_max_values(
    roster,
    offer: Sequence[Mapping[str, Any]],
    members: Mapping[str, Any],
    accounts: Sequence[Mapping[str, Any]] | None = None,
) -> int:
    """How many accounts the Sign up picker lets the player choose: every offered account, or
    with a per-player limit the slots left plus the accounts already signed up (to switch).
    ``accounts``: all the player's accounts (default: the offered ones), for the slots used."""
    count = min(len(offer), 25)
    limit = roster["max_accounts_per_user"]
    if not limit:
        return max(1, count)
    used = _taking_part(offer if accounts is None else accounts, members)
    signed = sum(a["player_tag"] in members for a in offer)
    return max(1, min(count, max(0, limit - used) + signed))


def _picker_options(
    accounts: Sequence[Mapping[str, Any]], members: Mapping[str, Any]
) -> list[discord.SelectOption]:
    """The accounts with their Town Hall icons; ones already on the roster say so (and where)."""
    options = player_options(accounts)
    for opt in options:
        m = members.get(opt.value)
        if m is not None:
            group = m["group_name"]
            state = f"signed up ({safe_name(group)})" if group else "signed up"
            if repo.is_not_participating(group):
                state = f"answered: {safe_name(group)}"
            shown = "" if opt.label == opt.value else f"{opt.value}{SEP}"  # no tag twice
            opt.description = clip(f"{shown}{state}", 100)
    return options


# ------------------------------------------------------------------ the members' pages

GONE = "This roster no longer exists."
# What a signup form asks: with several accounts before one is chosen, then once it's known who.
ASK_WHEN = (
    "Choose your accounts first, then say when you can play.",
    "When can you play? One press and you're done.",
)
ASK_GROUP = ("Choose your accounts first, then your group.", "Choose your group. One press and you're done.")
ASK_NOTHING = ("Choose your accounts, then press **Sign up**.", "One press and you're done.")
AFTER_NO = "the leaders see it, and you won't be asked again."  # what "Not participating" does

Page = tuple[discord.Embed, discord.ui.View | None]


def too_late(button: str) -> str:
    """What a private page says that ran out: true also for somebody who has linked their account on it.
    ``button``: the one on the roster's post that opens it."""
    return f"{ICONS['time']} Nothing changed on the roster. Press **{button}** there again."


@dataclass(frozen=True)
class Person:
    """A roster as somebody who presses its buttons sees it."""

    roster: Any
    accounts: Sequence[Mapping[str, Any]]  # theirs, linked
    members: Mapping[str, Mapping[str, Any]]  # everybody's signups, by tag
    others: Mapping[str, str]  # tags on another roster of the category, where that rules one out
    groups: Sequence[Mapping[str, Any]]  # those players may pick
    color: discord.Color

    @classmethod
    async def read(cls, interaction: discord.Interaction, roster) -> Person:
        db = interaction.client.db
        others = {} if roster["allow_multi_signup"] else await repo.tags_on_other_rosters(db, roster)
        return cls(
            roster,
            await repo.user_accounts(db, interaction.user.id),
            {m["player_tag"]: m for m in await repo.list_members(db, roster["id"])},
            others,
            await open_groups(db, roster),
            await guild_color(interaction.client, interaction.guild_id),
        )

    @property
    def roster_name(self) -> str:
        return f"**{md_name(self.roster['name'])}**"

    @property
    def no_group(self) -> Mapping[str, Any] | None:
        """The "Not participating" group, if they may pick it."""
        return not_participating_group(self.groups)

    @property
    def choices(self) -> list[Mapping[str, Any] | None]:
        """The Sign up form's buttons: the groups they may pick, "Not participating" last wherever a
        leader's own groups stand. None signs up without a group: a single one is no choice."""
        places = [g for g in self.groups if not repo.is_not_participating(g["name"])]
        if self.no_group:
            return [*(places or [None]), self.no_group]
        return places if len(places) > 1 else [None]

    def has_place(self, account: Mapping[str, Any]) -> bool:
        m = self.members.get(account["player_tag"])
        return m is not None and repo.participates(m)

    def unanswered(self) -> list[Mapping[str, Any]]:
        """Their accounts the leaders still wait for, as ``unregistered_targets`` counts them, and those
        that said no on another roster of the category, which aren't asked again."""
        offer, _ = signup_choices(self.roster, self.accounts, self.members, self.others, can_pick_group=False)
        clan = self.roster["clan_tag"]
        return [a for a in offer if a["clan_tag"] == clan and a["player_tag"] not in self.members]


def names_of(accounts: Sequence[Mapping[str, Any]]) -> str:
    return who_text([menu_name(a) for a in accounts])


async def _open_roster(interaction: discord.Interaction, roster_id: int) -> tuple[Any, str]:
    """(the roster as it is now, why players can't change anything on it: empty when they can)."""
    roster = await repo.get_roster(interaction.client.db, roster_id)
    now = datetime.now(UTC)
    if roster is None:
        return None, GONE
    return roster, "" if repo.signups_open(roster, now) else closed_text(roster, now)


async def signup_page(interaction: discord.Interaction, roster_id: int) -> Page:
    """What **Sign up** opens: the form, or why there's nothing to sign up."""
    roster, refusal = await _open_roster(interaction, roster_id)
    if refusal:
        return fail_embed(refusal), None
    me = await Person.read(interaction, roster)
    count, most = await repo.signed_up_count(interaction.client.db, roster["id"]), roster["max_members"]
    full = count >= most
    offer, notes = signup_choices(
        roster,
        me.accounts,
        me.members,
        me.others,
        can_pick_group=len(me.choices) > 1,
        full=full and me.no_group is None,
    )
    if full and not any(map(me.has_place, offer)):
        text = f"{me.roster_name} is full ({count} of {most})."
        if me.no_group and (waiting := me.unanswered()):
            who = f"{names_of(waiting)} {_arent(waiting)}" if len(me.accounts) > 1 else "you're not"
            text += f" You can still tell the leaders that {who} playing."
            return _with_notes(text, me.color, "Not offered", notes), SayNo(me, waiting, "Sign up")
        if not any(map(me.has_place, me.accounts)):
            if any(a["player_tag"] in me.members for a in me.accounts):
                text += f"\n-# Now: {md_name(me.no_group['name'])}" if me.no_group else ""
            return discord.Embed(description=text, color=me.color), None
    if offer:
        view = SignupForm(me, offer, notes, full=(count, most) if full else None)
        return view.embed(), view
    if any(a["player_tag"] in me.members for a in me.accounts):
        return _with_notes(f"You're already on {me.roster_name}.", me.color, "Your accounts", notes), None
    text = f"❌ None of your linked accounts can sign up for {me.roster_name}."
    return _with_notes(text, FAILURE, "Your accounts", notes), None


def _arent(accounts: Sequence[Any]) -> str:
    return "isn't" if len(accounts) == 1 else "aren't"


def _with_notes(text: str, color, title: str, notes: Sequence[str]) -> discord.Embed:
    embed = discord.Embed(description=text, color=color)
    if notes:
        embed.add_field(name=title, value=clip_lines(notes), inline=False)
    return embed


async def optout_page(interaction: discord.Interaction, roster_id: int) -> Page:
    """What **Opt out** opens: the person's accounts to take off, or without any the button to say no."""
    roster, refusal = await _open_roster(interaction, roster_id)
    if refusal:
        return fail_embed(refusal), None
    me = await Person.read(interaction, roster)
    order = {a["player_tag"]: i for i, a in enumerate(me.accounts)}
    signups = [m for tag, m in me.members.items() if tag in order or m["user_id"] == interaction.user.id]
    signups.sort(key=lambda m: order.get(m["player_tag"], len(order)))  # as in the Sign up form
    if playing := [m for m in signups if repo.participates(m)]:
        view = OptOutForm(me, playing)
        return view.embed(), view
    return not_playing_page(me, signups)


def not_playing_page(me: Person, said_no: Sequence[Mapping[str, Any]]) -> Page:
    """Opting out with nothing to take off. Who ``said_no`` stays down as that, or they'd be asked
    again; the button is for the accounts the leaders still wait for."""
    text = f"You aren't signed up for {me.roster_name}"
    if said_no:
        who = "You're"
        if len(said_no) > 1 or len(me.accounts) > 1:
            who = f"{names_of(said_no)} {'is' if len(said_no) == 1 else 'are'}"
        text = f"{who} already down as **{md_name(said_no[0]['group_name'])}** for {me.roster_name}"
    if ask := say_no(me):
        return discord.Embed(description=f"{text}. {ask[0]}", color=me.color), ask[1]
    text += f": {AFTER_NO}" if said_no and not me.unanswered() else ", so there is nothing to take off."
    return discord.Embed(description=text, color=me.color), None


def say_no(me: Person, done: str = "") -> tuple[str, SayNo] | None:
    """(what to ask, its button) for somebody who isn't signed up: the button puts every account that
    would be asked again under "Not participating". None when there's none, or no such group.
    ``done``: what the page says above it and still says when nobody presses."""
    waiting = me.unanswered()
    if me.no_group is None or not waiting:
        return None
    who = f" with {names_of(waiting)}" if len(me.accounts) > 1 else ""
    ask = f"Not playing{who} this time? Press **{md_name(me.no_group['name'])}**: {AFTER_NO}"
    return ask, SayNo(me, waiting, "Opt out", done)


class _Form(EphemeralView):
    """A private page where one press saves; the result takes its place. ``button``: the one on the
    roster's post that opens it."""

    def __init__(self, me: Person, button: str) -> None:
        super().__init__(timeout=180)
        self.me, self.button = me, button

    def at_timeout(self) -> dict[str, Any]:
        return {"embed": discord.Embed(description=too_late(self.button), color=self.me.color), "view": None}

    async def save(self, interaction: discord.Interaction, work: Callable[[Any], Awaitable[Page]]) -> None:
        """Show what ``work`` returns; it gets the roster as it is now."""

        async def go() -> None:
            await interaction.response.defer()
            roster = await repo.get_roster(interaction.client.db, self.me.roster["id"])
            try:
                page = await work(roster) if roster is not None else (fail_embed(GONE), None)
            except RosterError as e:
                page = fail_embed(str(e)), None
            self.stop()
            await show_private(interaction, *page)

        await self.once(interaction, go)

    async def sign_up(
        self, interaction: discord.Interaction, tags: Sequence[str], group: Mapping[str, Any] | None
    ) -> None:
        async def work(roster) -> Page:
            res = await signup(
                interaction.client,
                interaction.guild,
                roster,
                tags,
                actor=interaction.user,
                group_id=group["id"] if group else None,
            )
            return res.embed(roster["name"]), None

        await self.save(interaction, work)


class SignupForm(_Form):
    """The accounts somebody can sign up and a button for each group they may pick: that press saves.
    Several accounts are in a menu above, and the buttons stay grey until one is chosen. On a ``full``
    roster (signups, places) an account without a place can only be "Not participating"."""

    def __init__(
        self,
        me: Person,
        offer: Sequence[Mapping[str, Any]],
        notes: Sequence[str],
        *,
        full: tuple[int, int] | None,
    ) -> None:
        super().__init__(me, "Sign up")
        self.notes, self.full = notes, full
        self.accounts = {a["player_tag"]: a for a in offer[:MAX_OPTIONS]}
        self.chosen = list(self.accounts) if len(self.accounts) == 1 else []
        self.menu: discord.ui.Select | None = None
        if len(self.accounts) > 1:
            self.menu = discord.ui.Select(
                placeholder="Choose your accounts",
                options=_picker_options(offer, me.members),
                max_values=min(picker_max_values(me.roster, offer, me.members, me.accounts), len(offer)),
                row=0,
            )
            self.menu.callback = self.choose
            self.add_item(self.menu)
        self.buttons: list[tuple[Mapping[str, Any] | None, discord.ui.Button]] = []
        for i, group in enumerate(me.choices):
            style = discord.ButtonStyle.success if i == 0 else discord.ButtonStyle.primary
            if group and repo.is_not_participating(group["name"]):
                style = discord.ButtonStyle.secondary
            button: discord.ui.Button = discord.ui.Button(
                label=clip(safe_name(group["name"]), 80) if group else "Sign up",
                style=style,
                row=i // 5 + (self.menu is not None),
            )
            button.callback = partial(self.press, group)
            self.buttons.append((group, button))
            self.add_item(button)
        self._grey_out()

    @property
    def _without_place(self) -> list[Mapping[str, Any]]:
        """The chosen accounts for which there's no place left."""
        chosen = [self.accounts[tag] for tag in self.chosen]
        return [a for a in chosen if self.full and not self.me.has_place(a)]

    def _grey_out(self) -> None:
        for group, button in self.buttons:
            needs_place = not (group and repo.is_not_participating(group["name"]))
            button.disabled = not self.chosen or (needs_place and bool(self._without_place))

    def embed(self) -> discord.Embed:
        roster = self.me.roster_name
        chosen = [self.accounts[tag] for tag in self.chosen]
        groups = [g for g in self.me.choices if g and not repo.is_not_participating(g["name"])]
        when = any((g["name"] or "").strip().lower().startswith("available") for g in groups)
        first, then = ASK_WHEN if when else ASK_GROUP if groups else ASK_NOTHING
        if self.full and (out := self._without_place):
            text = (
                f"{roster} is full ({self.full[0]} of {self.full[1]}), so {names_of(out)} can't join. You "
                f"can still tell the leaders that {names_of(chosen)} {_arent(chosen)} playing."
            )
        elif self.menu is None:
            [account] = chosen
            who = player_text(account["name"], account["player_tag"])
            text = f"Sign up for {roster} with {who}{'.' if groups else '?'}\n{then}"
            if m := self.me.members.get(account["player_tag"]):
                text += f"\n-# Now: {md_name(m['group_name'], 'signed up')}"
        elif chosen:
            text = f"Sign up for {roster}.\n{names_of(chosen)}: {then[0].lower()}{then[1:]}"
        else:
            text = f"Sign up for {roster}.\n{first}"
        return _with_notes(text, self.me.color, "Not offered", self.notes)

    async def choose(self, interaction: discord.Interaction) -> None:
        self.chosen = list(self.menu.values)
        for option in self.menu.options:
            option.default = option.value in self.chosen
        self._grey_out()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def press(self, group: Mapping[str, Any] | None, interaction: discord.Interaction) -> None:
        await self.sign_up(interaction, self.chosen, group)


class SayNo(_Form):
    """The button "Not participating" for ``accounts``. ``done``: what is already done, so that the
    page still says it when nobody presses."""

    def __init__(
        self, me: Person, accounts: Sequence[Mapping[str, Any]], button: str, done: str = ""
    ) -> None:
        super().__init__(me, button)
        self.tags, self.done = [a["player_tag"] for a in accounts], done
        press: discord.ui.Button = discord.ui.Button(label=clip(safe_name(me.no_group["name"]), 80))
        press.callback = self.press
        self.add_item(press)

    def at_timeout(self) -> dict[str, Any]:
        return {"embed": ok_embed(self.done), "view": None} if self.done else super().at_timeout()

    async def press(self, interaction: discord.Interaction) -> None:
        await self.sign_up(interaction, self.tags, self.me.no_group)


class OptOutForm(_Form):
    """The accounts to take off the roster: a button for one, a menu for several."""

    def __init__(self, me: Person, signups: Sequence[Mapping[str, Any]]) -> None:
        super().__init__(me, "Opt out")
        self.signups = signups
        self.menu: discord.ui.Select | None = None
        if len(signups) == 1:
            label = f"Take {clip(menu_name(signups[0]), 60)} off"
            button: discord.ui.Button = discord.ui.Button(label=label, style=discord.ButtonStyle.danger)
            button.callback = self.press
            self.add_item(button)
            return
        options = _picker_options(signups[:MAX_OPTIONS], me.members)
        self.menu = discord.ui.Select(
            placeholder="Choose account(s) to remove", options=options, max_values=len(options)
        )
        self.menu.callback = self.press
        self.add_item(self.menu)

    def embed(self) -> discord.Embed:
        text = f"Choose the accounts to take off {self.me.roster_name}."
        if self.menu is None:
            [m] = self.signups
            text = f"Take {player_text(m['name'], m['player_tag'])} off {self.me.roster_name}?"
            text += f"\n-# Now: {md_name(m['group_name'])}" if m["group_name"] else ""
        return discord.Embed(description=text, color=self.me.color)

    async def press(self, interaction: discord.Interaction) -> None:
        tags = list(self.menu.values) if self.menu else [m["player_tag"] for m in self.signups]

        async def work(roster) -> Page:
            removed = await opt_out(
                interaction.client, interaction.guild, roster, tags, actor=interaction.user, as_manager=False
            )
            return await removed_page(interaction, removed, roster)

        await self.save(interaction, work)


async def not_on_roster(interaction: discord.Interaction, roster, tag: str, *, mine: bool) -> None:
    """Answer /roster optout for an account that isn't signed up: its owner may say no instead."""
    player = await interaction.client.db.get_player_row(tag)
    text = f"{player_text(player['name'] if player else None, tag)} isn't on **{md_name(roster['name'])}**."
    if mine and repo.signups_open(roster, datetime.now(UTC)):
        me = await Person.read(interaction, roster)
        if ask := say_no(me):
            embed = discord.Embed(description=f"{text} {ask[0]}", color=me.color)
            await show_private(interaction, embed, ask[1])
            return
    raise ResolveError(text)


async def removed_page(interaction: discord.Interaction, removed: Sequence[str], roster) -> Page:
    """The result of taking one's own accounts off, with a way to say that one isn't playing."""
    embed = removed_embed(removed, roster["name"])
    if removed and repo.signups_open(roster, datetime.now(UTC)):
        done = embed.description.removeprefix("✅ ")
        if ask := say_no(await Person.read(interaction, roster), done):
            return ok_embed(f"{done}\n{ask[0]}"), ask[1]
    return embed, None


# ------------------------------------------------------------------ persistent buttons


def button_emoji(key: str) -> discord.PartialEmoji | str:
    """A post button's icon: its game-icon app emoji once uploaded, else a Unicode stand-in."""
    name, fallback = BUTTON_EMOJIS[key]
    raw = EMOJIS.get(name) if name else ""
    emoji = discord.PartialEmoji.from_str(raw) if raw else None
    return emoji if emoji is not None and emoji.id else fallback


class _RosterButton:
    """Mixin for the roster DynamicItems (DynamicItem subclasses must each declare a template)."""

    action = ""

    def __init__(
        self, roster_id: int, *, label: str | None, style: discord.ButtonStyle, disabled: bool = False
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                emoji=button_emoji(self.action),
                custom_id=f"roster:{self.action}:{roster_id}",
                disabled=disabled,
            )
        )
        self.roster_id = roster_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            roster = await repo.get_roster(interaction.client.db, self.roster_id)
            if roster is None:
                await interaction.response.send_message(
                    embed=fail_embed("This roster no longer exists."), ephemeral=True
                )
                return
            if roster["guild_id"] != interaction.guild_id:
                await interaction.response.send_message(
                    embed=fail_embed("This roster belongs to another server."), ephemeral=True
                )
                return
            await self.run(interaction, roster)
        except Exception as e:  # buttons have no command error handler
            await send_error(interaction, e)

    async def run(self, interaction: discord.Interaction, roster) -> None:
        raise NotImplementedError


async def show_private(interaction: discord.Interaction, embed: discord.Embed, view=None) -> None:
    """Answer in a private message: in place of the one a deferred press was made on, or of the
    "thinking" of a deferred command."""
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=embed, view=view)
    else:
        with_view = {"view": view} if view is not None else {}
        await interaction.response.send_message(embed=embed, ephemeral=True, **with_view)
    if view is not None:
        view.origin = interaction


async def _open_page(
    interaction: discord.Interaction,
    roster,
    page: Callable[[discord.Interaction, int], Awaitable[Page]],
    *,
    button: str,
    known: bool,
    after: str,
) -> None:
    """Show ``page``. Whoever isn't ``known`` (has no linked account) says first which player they are,
    unless the roster is closed or there's nothing they can do ``after`` that. ``button``: the pressed one."""
    if known or not after or not repo.signups_open(roster, datetime.now(UTC)):
        await show_private(interaction, *await page(interaction, roster["id"]))
        return

    async def then(linked: discord.Interaction) -> None:
        await show_private(linked, *await page(linked, roster["id"]))

    accounts = interaction.client.get_cog("Accounts")
    await accounts.which_player(interaction, roster["clan_tag"], after, then, too_late=too_late(button))


class SignupButton(
    _RosterButton, discord.ui.DynamicItem[discord.ui.Button], template=r"roster:signup:(?P<id>\d+)"
):
    action = "signup"

    def __init__(self, roster_id: int, disabled: bool = False) -> None:
        super().__init__(roster_id, label="Sign up", style=discord.ButtonStyle.success, disabled=disabled)

    async def run(self, interaction: discord.Interaction, roster) -> None:
        db = interaction.client.db
        after = "Then you can sign up."
        count, most = await repo.signed_up_count(db, roster["id"]), roster["max_members"]
        if count >= most:
            can_say_no = not_participating_group(await open_groups(db, roster))
            full = f"**{md_name(roster['name'])}** is full ({count} of {most})"
            after = (
                f"{full}, but then you can tell the leaders that you're not playing." if can_say_no else ""
            )
        known = bool(await repo.user_accounts(db, interaction.user.id))
        await _open_page(interaction, roster, signup_page, button="Sign up", known=known, after=after)


class OptOutButton(
    _RosterButton, discord.ui.DynamicItem[discord.ui.Button], template=r"roster:optout:(?P<id>\d+)"
):
    action = "optout"

    def __init__(self, roster_id: int, disabled: bool = False) -> None:
        super().__init__(roster_id, label="Opt out", style=discord.ButtonStyle.danger, disabled=disabled)

    async def run(self, interaction: discord.Interaction, roster) -> None:
        db, me = interaction.client.db, interaction.user.id
        can_say_no = not_participating_group(await open_groups(db, roster))
        after = "Then you can tell the leaders that you're not playing." if can_say_no else ""
        known = bool(await repo.user_accounts(db, me)) or any(  # a signup stays its owner's without the link
            m["user_id"] == me for m in await repo.list_members(db, roster["id"])
        )
        await _open_page(interaction, roster, optout_page, button="Opt out", known=known, after=after)


class RefreshButton(
    _RosterButton, discord.ui.DynamicItem[discord.ui.Button], template=r"roster:refresh:(?P<id>\d+)"
):
    action = "refresh"

    def __init__(self, roster_id: int) -> None:
        super().__init__(roster_id, label="Refresh", style=discord.ButtonStyle.secondary)

    async def run(self, interaction: discord.Interaction, roster) -> None:
        # Answer within Discord's 3 seconds first: the post lock can be busy during a signup rush.
        await interaction.response.defer()
        async with post_lock(roster["id"]):
            fresh = await repo.get_roster(interaction.client.db, roster["id"]) or roster
            embed, view, sig = await _render_post(interaction.client, fresh, datetime.now(UTC))
            await interaction.edit_original_response(embed=embed, view=view)
            if fresh["message_id"] == getattr(interaction.message, "id", None):
                _state().signatures[roster["id"]] = sig


class EditButton(
    _RosterButton, discord.ui.DynamicItem[discord.ui.Button], template=r"roster:edit:(?P<id>\d+)"
):
    """⚙️: the roster's players as lists, for roster managers."""

    action = "edit"

    def __init__(self, roster_id: int) -> None:
        super().__init__(roster_id, label=None, style=discord.ButtonStyle.secondary)

    async def run(self, interaction: discord.Interaction, roster) -> None:
        from clashhero.cogs._roster_edit import open_form  # which builds on this module

        await open_form(interaction, roster["id"])


DYNAMIC_ITEMS = (SignupButton, OptOutButton, RefreshButton, EditButton)


async def is_roster_manager(interaction: discord.Interaction) -> bool:
    return await has_permission(interaction, "roster")
