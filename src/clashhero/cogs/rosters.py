"""Rosters: CWL / war / esports / trophy signup lists with persistent
Signup / Opt-out / Refresh buttons, groups, eligibility rules, pings, CSV export, lineup
suggestions from war history, automatic pings before a roster starts or closes, and a 5-minute
loop that closes rosters at their deadline and keeps the posts up to date."""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Awaitable, Callable, Container, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import discord
from discord import app_commands
from discord.ext import tasks

from clashhero.cogs import _roster_pass_on as pass_on
from clashhero.cogs import _roster_views as views
from clashhero.cogs._base import (
    BaseCog,
    ChannelOrThread,
    check_can_give,
    check_can_post,
    closed_channels,
    closed_lines,
    error_message,
    keep_running,
    picked_or_here,
    post_here,
    send_embeds,
    stayed_line,
)
from clashhero.cogs._options import ACCOUNT_OPTION, CHANNEL_OPTION, NEEDED_CLAN_OPTION
from clashhero.cogs._roster_edit import open_form
from clashhero.cogs._roster_views import md_name
from clashhero.cogs._war_embeds import bold_count
from clashhero.cogs.export import member_names, not_named_line
from clashhero.constants import MAX_TOWN_HALL
from clashhero.db.database import Database
from clashhero.repos import ranked_weeks as weeks_repo
from clashhero.repos import roster_scoring as scoring
from clashhero.repos import roster_weights as weights
from clashhero.repos import rosters as repo
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import NOT_SENT, Undelivered, not_on_server
from clashhero.utils.checks import has_permission, manager, require
from clashhero.utils.csv_file import csv_name
from clashhero.utils.fmt import guild_color, make_embed, ts, typed_text
from clashhero.utils.resolve import (
    ResolveError,
    clan_autocomplete,
    is_clear,
    parse_color,
    player_autocomplete,
    resolve_clan,
)
from clashhero.utils.seasons import legend_day_bounds
from clashhero.utils.style import ICONS, SEP, chip, chip_width, fail_embed, list_embeds, ok_embed

log = logging.getLogger(__name__)

LOOP_MINUTES = 5
SIGNUP_LOOKUP_DAYS = 45  # how long after signing up a player's ranked weeks are looked up ahead of time
LOOK_UP_AT_ONCE = 25  # players per run of the loop
# How long after a legend day begins that waits: the ranks at the reset need the game's API first.
LOOK_UP_AFTER = timedelta(hours=1)
DEFAULT_SUGGEST_SIZE = 15
MAX_MIN_HEROES = 1000  # a maxed account has 510 hero levels (Dec 2026), and updates add more
ROSTER_OPTION = "Which roster"
TAGS_OPTION = "Player tags, separated by spaces (not needed with a user)"
SERVER_COLOR = "the server's color"  # what a roster without a color of its own has

CATEGORY_CHOICES = [
    app_commands.Choice(name=c.upper() if c != "esports" else "E-Sports", value=c) for c in repo.CATEGORIES
]
SCORING_CHOICES = [app_commands.Choice(name=label, value=key) for key, (label, _) in weights.PRESETS.items()]


def scoring_line(roster) -> str:
    """The roster's scoring for manager-only replies (never on the public post)."""
    label = weights.scoring_setting(roster).label
    return f"Scoring{SEP}{label}{SEP}change it with **Change weights** under `/roster suggest`"


SORT_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in repo.SORT_OPTIONS.items()]
PING_CHOICES = [
    app_commands.Choice(name="Unregistered (in clan, could sign up, hasn't)", value="unregistered"),
    app_commands.Choice(name="Missing (signed up, not in clan)", value="missing"),
    app_commands.Choice(name="Everyone signed up", value="everyone"),
]
AUTOPING_OFF_CHOICES = [
    app_commands.Choice(name="Both", value="both"),
    app_commands.Choice(name="Before signups close", value="end"),
    app_commands.Choice(name="Before start", value="start"),
]


CLOCK_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %I%p", "%Y-%m-%d %I:%M%p")  # 8:00, 6pm, 6:30pm


def _read_time(text: str) -> datetime:
    """The moment a typed time means; ValueError when it isn't one."""
    if text.isdecimal():
        if len(text) != 10:  # a date or an hour typed as one number, not seconds since 1970
            raise ValueError(text)
        return datetime.fromtimestamp(int(text), UTC)
    clock = re.sub(r"\s+(?=[ap]m$)", "", text, flags=re.IGNORECASE)
    for fmt in CLOCK_FORMATS:
        try:
            return datetime.strptime(clock, fmt)
        except ValueError:
            continue
    return datetime.fromisoformat(text)


def parse_time(raw: str | None) -> str | None:
    """'YYYY-MM-DD HH:MM' (UTC unless it says otherwise) or a unix timestamp -> ISO string in UTC."""
    if not raw:
        return None
    raw = raw.strip()
    try:
        dt = _read_time(raw)
        return (dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()
    except (ValueError, OverflowError) as e:
        raise ResolveError(
            f"Couldn't read time `{typed_text(raw)}`. Use `2027-01-03 18:00` (UTC) or a unix timestamp."
        ) from e


def check_not_passed(name: str, typed: str | None, now: datetime, otherwise: str) -> None:
    """Refuse a time that has passed. ``otherwise`` says what to do when its year is right."""
    at = repo.as_dt(typed)
    if at is not None and at <= now:
        raise ResolveError(f"That {name} ({ts(at, 'f')}) has already passed. Check the year, or {otherwise}.")


def check_ping_time(roster, kind: str, now: datetime) -> None:
    """Refuse an auto-ping before a start or signup deadline that has passed: it would never go out."""
    at = repo.as_dt(roster[f"{kind}_time"])
    if at is None or at > now:
        return
    name = f"**{md_name(roster['name'])}**"
    over = f"Signups for {name} have already closed" if kind == "end" else f"{name} has already started"
    raise ResolveError(
        f"{over} ({ts(at, 'f')}), so no ping can go out before that. Set a new "
        f"{'deadline' if kind == 'end' else 'start'} first with `/roster edit {kind}_time`."
    )


def late_ping_line(roster, now: datetime) -> str | None:
    """A warning when the auto-ping before the start is due after signups close: it won't go out."""
    due, end = repo.autoping_at(roster, "start"), repo.as_dt(roster["end_time"])
    if due is None or end is None or not now < end <= due:
        return None
    line = (
        f"⚠️ Signups close {ts(end, 'f')}, so the ping {repo.format_hours(roster['autoping_start_hours'])} "
        "before start won't go out: a closed roster isn't pinged."
    )
    if not roster["autoping_end_hours"]:
        line += " Use `/roster autoping set hours_before_end` instead."
    return line


def time_lines(start_time: str | None, end_time: str | None) -> list[str]:
    """The times just set, read back as dates (so a slip in one shows). A short line each, as a longer one
    would break in the middle of a date on a phone."""
    times = (("Starts", start_time), ("Closes", end_time))
    return [f"{ICONS['time']} {what} {ts(at, 'f')}" for what, at in times if at]


# What the answer to /roster edit calls the settings (columns of ``rosters``).
SETTING_LABELS = {
    "name": "Name",
    "clan_tag": "Clan",
    "category": "Category",
    "max_members": "Limit",
    "min_th": "Minimum Town Hall",
    "max_th": "Maximum Town Hall",
    "min_heroes": "Minimum hero levels",
    "max_accounts_per_user": "Accounts per player",
    "allow_unlinked": "Players without a link",
    "allow_multi_signup": "Being on several rosters",
    "allow_group_selection": "Picking a group",
    "role_id": "Role",
    "sort_by": "Sorted by",
    "start_time": "Starts",
    "end_time": "Closes",
    "color": "Color",
    "scoring_preset": "Scoring",
}
NOT_SET = {"max_accounts_per_user": "no limit", "color": "the server's"}  # else "none"


def setting_text(roster, key: str, clans: Mapping[str, str]) -> str:
    """How a roster's setting reads in the answer to /roster edit. ``clans``: tag -> name."""
    value = roster[key]
    if key == "scoring_preset":
        return weights.scoring_setting(roster).label
    if key.startswith("allow_"):
        return "allowed" if value else "not allowed"
    if value is None:
        return NOT_SET.get(key, "none")
    if key == "name":
        return md_name(value)
    if key == "clan_tag":
        return f"{md_name(clans[value])} ({value})" if clans.get(value) else value
    if key == "category":
        return views.category_label(value)
    if key in ("min_th", "max_th"):
        return f"{EMOJIS.town_hall(value)} {value}".strip()
    if key == "role_id":
        return f"<@&{value}>"
    if key == "sort_by":
        return repo.SORT_OPTIONS.get(value, value)
    if key in ("start_time", "end_time"):
        return ts(value, "f")
    return f"#{value:06x}" if key == "color" else str(value)


async def settings_lines(db: Database, old, new, typed: Container[str]) -> tuple[list[str], bool]:
    """What it was and what it is, a line for every setting that was ``typed`` or changed (the scoring
    can follow the category), and whether any changed."""
    tags = {old["clan_tag"], new["clan_tag"]}
    clans = {c["clan_tag"]: c["name"] for tag in tags if (c := await db.get_clan_row(tag))}
    lines, changed = [], False
    for key, label in SETTING_LABELS.items():
        was, now = setting_text(old, key, clans), setting_text(new, key, clans)
        if was != now:
            changed = True
            # Two dates side by side would break in the middle on a phone.
            gap = "\n" if key in ("start_time", "end_time") else " "
            lines.append(f"{label}: **{was}**{gap}→ **{now}**")
        elif key in typed:
            lines.append(f"{label}: **{now}** (unchanged)")
    return lines, changed


AUTOPING_MARK = "🔔"  # /roster list


def roster_count(r) -> str:
    return f"{r['member_count']}/{r['max_members']}"


def roster_list_line(r, width: int | None = None, now: datetime | None = None) -> str:
    """One /roster list row: ``` `12/15` **CWL main** 🔔```, linked to its post, and small below it
    ``Clan · 🏆 CWL · closes in 7 days`` (on a phone that line has no room for the bell)."""
    now = now or datetime.now(UTC)
    name, link = md_name(r["name"]), views.post_link(r)
    about = [
        md_name(r["clan_name"]) if r["clan_name"] else r["clan_tag"],
        views.category_label(r["category"]),
    ]
    if not repo.signups_open(r, now):
        about.append("🔒 closed")
    elif r["end_time"]:
        about.append(f"closes {ts(r['end_time'], 'R')}")
    shown = f"**[{name}]({link})**" if link else f"**{name}**"
    if repo.describe_autoping(r, now):
        shown += f" {AUTOPING_MARK}"
    return f"{chip(roster_count(r), width)} {shown}\n-# {SEP.join(about)}"


async def roster_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    rows = await repo.list_rosters(interaction.client.db, interaction.guild_id)
    cur = current.lower()
    out = []
    for r in rows:
        label = f"{r['name']} · {r['clan_name'] or r['clan_tag']} ({r['member_count']}/{r['max_members']})"
        if cur in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=str(r["id"])))
    return out[:25]


async def signup_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """The roster's signups: "Name (#TAG) · Group"."""
    raw = getattr(interaction.namespace, "roster", None)
    roster = await _lookup_roster(interaction, str(raw)) if raw else None
    if roster is None:
        return []
    out = []
    for m in await repo.list_members(interaction.client.db, roster["id"]):
        label = f"{views.safe_name(m['name'], m['player_tag'])} ({m['player_tag']})"
        if m["group_name"]:
            label += f"{SEP}{views.safe_name(m['group_name'])}"
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=m["player_tag"]))
    return out[:25]


async def _autocomplete_groups(interaction: discord.Interaction, current: str, *, self_only: bool):
    ns = interaction.namespace
    # /roster manage move: the group belongs to the destination roster
    raw = getattr(ns, "to_roster", None) or getattr(ns, "roster", None)
    if not raw:
        return []
    roster = await _lookup_roster(interaction, str(raw))
    if roster is None:
        return []
    out = []
    for g in await repo.list_groups(interaction.client.db, roster["id"]):
        if self_only and g["managers_only"]:
            continue
        if current.lower() in g["name"].lower():
            label = g["name"] + (" (managers only)" if g["managers_only"] else "")
            out.append(app_commands.Choice(name=label[:100], value=g["name"][:100]))
    return out[:25]


async def group_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return await _autocomplete_groups(interaction, current, self_only=False)


async def self_group_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Groups a player may put themselves in (not the managers-only ones)."""
    return await _autocomplete_groups(interaction, current, self_only=True)


async def _lookup_roster(interaction: discord.Interaction, raw: str):
    db = interaction.client.db
    row = await repo.get_roster(db, int(raw)) if raw.isdigit() else None
    if row is None:
        row = await repo.get_roster_by_name(db, interaction.guild_id, raw)
    if row is None or row["guild_id"] != interaction.guild_id:
        return None
    return row


async def get_roster_or_fail(interaction: discord.Interaction, raw: str):
    row = await _lookup_roster(interaction, raw)
    if row is None:
        raise ResolveError(f"No roster named `{typed_text(raw)}` in this server.")
    return row


async def group_or_fail(interaction: discord.Interaction, roster, name: str):
    g = await repo.get_group_by_name(interaction.client.db, roster["id"], name)
    if g is None:
        raise ResolveError(f"Roster **{md_name(roster['name'])}** has no group `{typed_text(name)}`.")
    return g


async def group_id_or_fail(interaction: discord.Interaction, roster, name: str | None) -> int | None:
    if not name:
        return None
    return (await group_or_fail(interaction, roster, name))["id"]


class Rosters(BaseCog):
    roster = app_commands.Group(
        name="roster", description="Signup rosters for CWL, wars and events", guild_only=True
    )
    manage = app_commands.Group(
        name="manage", description="Add, remove or move roster members", parent=roster
    )
    groups = app_commands.Group(
        name="groups", description="Roster groups (e.g. Confirmed, Substitute)", parent=roster
    )
    autoping = app_commands.Group(
        name="autoping",
        description="Automatically ping unregistered clan members before a roster starts or closes",
        parent=roster,
    )

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*views.DYNAMIC_ITEMS)
        self.roster_loop.start()

    async def cog_unload(self) -> None:
        self.roster_loop.cancel()
        self.bot.remove_dynamic_items(*views.DYNAMIC_ITEMS)

    # ------------------------------------------------------------------ 5-minute loop

    @keep_running
    @tasks.loop(minutes=LOOP_MINUTES)
    async def roster_loop(self) -> None:
        now = datetime.now(UTC)
        for step in (self.run_autopings, self.close_deadlines, self.refresh_posts, self.look_up_ranked):
            try:
                await step(now)
            except Exception:
                log.exception("Roster loop step %s failed", step.__name__)

    @roster_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def run_autopings(self, now: datetime) -> int:
        """Send every auto-ping whose window is open (DB only). Each window is marked before
        sending so it fires once; one that Discord couldn't take is due again. Returns users pinged."""
        pinged = 0
        for roster in await repo.autoping_rosters(self.db):
            for kind, when in repo.autoping_due(roster, now):
                before = roster[f"autoping_{kind}_sent"]
                try:
                    await repo.mark_autoping_sent(self.db, roster["id"], kind, when)
                    try:
                        pinged += await views.send_autoping(self.bot, roster, kind, when)
                    except NOT_SENT:
                        await repo.mark_autoping_sent(self.db, roster["id"], kind, before)
                        raise
                except Undelivered:
                    pass
                except Exception:
                    log.exception("Auto-ping (%s) failed for roster %s", kind, roster["id"])
        return pinged

    async def close_deadlines(self, now: datetime) -> list[int]:
        """Close rosters whose signup deadline has passed (their posts lose the buttons)."""
        return await views.close_past_deadlines(self.bot, now)

    async def look_up_ranked(self, now: datetime) -> None:
        """Look up what's missing of recent signups' ranked weeks, some players at a time: a suggestion then
        needn't wait for it, and the game only has the battles of a player's last two tournaments."""
        if not self.bot.clash_ready or self.bot.collector.in_maintenance:
            return
        if now >= legend_day_bounds(now)[0] + LOOK_UP_AFTER:
            tags = await repo.recent_signups(self.db, now - timedelta(days=SIGNUP_LOOKUP_DAYS))
            await self.bot.ranked_lookup.fill_gaps(tags, weeks_repo.DEFAULT_WEEKS, now, limit=LOOK_UP_AT_ONCE)

    async def refresh_posts(self, now: datetime) -> int:
        """Re-render roster posts whose content changed (Town Halls, names, players leaving)."""
        return await views.refresh_posts(self.bot, now)

    # ------------------------------------------------------------------ lifecycle

    @roster.command(name="create", description="Create a roster: a signup list for CWL, a war or an event")
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        name="Name of the roster",
        category="What the roster is for (default: CWL)",
        max_members="Most signups allowed (default: 65)",
        min_th="Lowest Town Hall that can sign up (default: any)",
        max_th="Highest Town Hall that can sign up (default: any)",
        min_heroes="Lowest combined hero levels (default: any)",
        max_accounts_per_user="How many accounts one person may sign up (default: any number)",
        allow_unlinked="Allow accounts not linked to a Discord user (default: no)",
        allow_multi_signup="Allow being on more than one roster of this category (default: no)",
        allow_group_selection="Let players pick a group (default: yes)",
        roster_role="Role given to people who sign up (default: none)",
        sort_by="Order of the players (default: Town Hall + heroes)",
        start_time="When the roster starts, in UTC, e.g. 2027-01-03 18:00 (default: no start time)",
        end_time="When signups close, in UTC, e.g. 2027-01-02 18:00 (default: when you close the roster)",
        color="Hex color like #FF8800 (default: the server's color)",
        import_members="Sign up the clan's current eligible members (default: no)",
        preset="How /roster suggest ranks players (default: by category; you can change the weights there)",
    )
    @app_commands.rename(preset="scoring")
    @app_commands.choices(category=CATEGORY_CHOICES, sort_by=SORT_CHOICES, preset=SCORING_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("roster")
    async def create(
        self,
        interaction: discord.Interaction,
        clan: str,
        name: app_commands.Range[str, 1, 60],
        category: app_commands.Choice[str] | None = None,
        max_members: app_commands.Range[int, 1, 65] = 65,
        min_th: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        max_th: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        min_heroes: app_commands.Range[int, 0, MAX_MIN_HEROES] | None = None,
        max_accounts_per_user: app_commands.Range[int, 1, 25] | None = None,
        allow_unlinked: bool = False,
        allow_multi_signup: bool = False,
        allow_group_selection: bool = True,
        roster_role: discord.Role | None = None,
        sort_by: app_commands.Choice[str] | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        color: str | None = None,
        import_members: bool = False,
        preset: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        if await repo.get_roster_by_name(self.db, interaction.guild_id, name):
            raise ResolveError(f"A roster named **{md_name(name)}** already exists.")
        error = repo.th_limits_error(min_th, max_th)
        if error:
            raise ResolveError(error)
        now = datetime.now(UTC)
        start, end = parse_time(start_time), parse_time(end_time)
        check_not_passed("start time", start, now, "leave the start time empty if it's already running")
        check_not_passed("signup deadline", end, now, "leave the deadline empty")
        check_can_give(interaction, roster_role)
        cat = category.value if category else "cwl"
        rid = await repo.create_roster(
            self.db,
            interaction.guild_id,
            tag,
            name,
            category=cat,
            max_members=max_members,
            min_th=min_th,
            max_th=max_th,
            min_heroes=min_heroes,
            max_accounts_per_user=max_accounts_per_user,
            allow_unlinked=int(allow_unlinked),
            allow_multi_signup=int(allow_multi_signup),
            allow_group_selection=int(allow_group_selection),
            role_id=roster_role.id if roster_role else None,
            sort_by=sort_by.value if sort_by else "th_heroes",
            start_time=start,
            end_time=end,
            color=parse_color(color, SERVER_COLOR),
            scoring_preset=preset.value if preset else None,
        )
        lines = [f"Created roster **{md_name(name)}** `#{rid}`. Post it with `/roster post`."]
        lines += time_lines(start, end)
        groups = await repo.list_groups(self.db, rid)
        lines.append("Groups: " + SEP.join(group_label(g) for g in groups))
        lines.append(scoring_line(await repo.get_roster(self.db, rid)))
        if import_members:
            await interaction.response.defer(ephemeral=True, thinking=True)
            roster = await repo.get_roster(self.db, rid)
            tags = [r["player_tag"] for r in await self.db.clan_member_rows(tag)]
            # Into the first group players may pick (on CWL: "Available all 7 days", not the
            # managers' Confirmed), and not as a manager's placement, so players can still change
            # their availability.
            into = await repo.self_group_id(self.db, rid)
            res = await views.signup(
                self.bot,
                interaction.guild,
                roster,
                tags,
                actor=interaction.user,
                group_id=into,
                as_manager=True,
                placed_by_manager=False,
            )
            text = "Nobody was imported."
            if n := len(res.added):
                group = next(f"**{md_name(g['name'])}**" for g in groups if g["id"] == into)
                text = f"Imported **{n}** member{'' if n == 1 else 's'} into {group}."
            lines.append(views.with_skipped(text, "Not added:", res.errors))
        await _answer_new(interaction, rid, ok_embed("\n".join(lines)))

    @roster.command(
        name="edit", description="Change a roster's settings (what you leave empty stays as it is)"
    )
    @app_commands.choices(category=CATEGORY_CHOICES, sort_by=SORT_CHOICES)
    @app_commands.autocomplete(roster=roster_autocomplete, clan=clan_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        name="New name (default: no change)",
        clan="Clan tag or alias (default: no change)",
        category="What the roster is for (default: no change)",
        max_members="Most signups allowed (default: no change)",
        min_th="Lowest Town Hall that can sign up (0 = any; default: no change)",
        max_th="Highest Town Hall that can sign up (0 = any; default: no change)",
        min_heroes="Lowest combined hero levels (0 = any; default: no change)",
        max_accounts_per_user="How many accounts one person may sign up (0 = any number; default: no change)",
        allow_unlinked="Allow accounts not linked to a Discord user (default: no change)",
        allow_multi_signup="Allow being on more than one roster of this category (default: no change)",
        allow_group_selection="Let players pick a group (default: no change)",
        roster_role="Role given to people who sign up (default: no change)",
        remove_role="Stop giving a role to people who sign up (default: no)",
        sort_by="Order of the players (default: no change)",
        start_time=(
            "When the roster starts, in UTC, e.g. 2027-01-03 18:00; 'none' clears it (default: no change)"
        ),
        end_time="When signups close, in UTC, e.g. 2027-01-02 18:00; 'none' clears it (default: no change)",
        color="Hex color like #FF8800, or 'none' for the server's color (default: no change)",
        preset="How /roster suggest ranks players; you can type your own weights there (default: no change)",
    )
    @app_commands.rename(preset="scoring")
    @app_commands.choices(preset=SCORING_CHOICES)
    @manager("roster")
    async def edit(
        self,
        interaction: discord.Interaction,
        roster: str,
        name: app_commands.Range[str, 1, 60] | None = None,
        clan: str | None = None,
        category: app_commands.Choice[str] | None = None,
        max_members: app_commands.Range[int, 1, 65] | None = None,
        min_th: app_commands.Range[int, 0, MAX_TOWN_HALL] | None = None,
        max_th: app_commands.Range[int, 0, MAX_TOWN_HALL] | None = None,
        min_heroes: app_commands.Range[int, 0, MAX_MIN_HEROES] | None = None,
        max_accounts_per_user: app_commands.Range[int, 0, 25] | None = None,
        allow_unlinked: bool | None = None,
        allow_multi_signup: bool | None = None,
        allow_group_selection: bool | None = None,
        roster_role: discord.Role | None = None,
        remove_role: bool = False,
        sort_by: app_commands.Choice[str] | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        color: str | None = None,
        preset: app_commands.Choice[str] | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        now = datetime.now(UTC)
        fields: dict = {}
        if name:
            other = await repo.get_roster_by_name(self.db, interaction.guild_id, name)
            if other and other["id"] != row["id"]:
                raise ResolveError(f"A roster named **{md_name(name)}** already exists.")
            fields["name"] = name
        if clan:
            fields["clan_tag"] = await resolve_clan(interaction, clan)
        if category:
            fields["category"] = category.value
        # 0 clears a numeric limit
        for key, val in (
            ("max_members", max_members),
            ("min_th", min_th),
            ("max_th", max_th),
            ("min_heroes", min_heroes),
            ("max_accounts_per_user", max_accounts_per_user),
        ):
            if val is not None:
                fields[key] = val or (65 if key == "max_members" else None)
        error = repo.th_limits_error(fields.get("min_th", row["min_th"]), fields.get("max_th", row["max_th"]))
        if error:
            raise ResolveError(error)
        for key, val in (
            ("allow_unlinked", allow_unlinked),
            ("allow_multi_signup", allow_multi_signup),
            ("allow_group_selection", allow_group_selection),
        ):
            if val is not None:
                fields[key] = int(val)
        if roster_role:
            check_can_give(interaction, roster_role)
            fields["role_id"] = roster_role.id
        if remove_role:
            fields["role_id"] = None
        if sort_by:
            fields["sort_by"] = sort_by.value
        if start_time:
            fields["start_time"] = None if is_clear(start_time) else parse_time(start_time)
            running = "clear the start time with `none` if it's already running"
            check_not_passed("start time", fields["start_time"], now, running)
        if end_time:
            fields["end_time"] = None if is_clear(end_time) else parse_time(end_time)
            close = "use `/roster close` to close signups now"
            check_not_passed("signup deadline", fields["end_time"], now, close)
        if color:
            fields["color"] = parse_color(color, SERVER_COLOR)
        if preset:
            fields["scoring_preset"], fields["scoring_weights"] = preset.value, None
        if not fields:
            await interaction.response.send_message(embed=fail_embed("Nothing to change."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await repo.update_roster(self.db, row["id"], **fields)
        await views.refresh_post(self.bot, row["id"])
        new = await _existing(self.db, row["id"])
        settings, changed = await settings_lines(self.db, row, new, fields)
        head = "Updated roster" if changed else "Nothing changed on"
        lines = [f"{head} **{md_name(new['name'])}**.", *settings]
        if fields.keys() & {"start_time", "end_time"} and (warning := late_ping_line(new, now)):
            lines.append(warning)
        if row["category"] != new["category"]:
            lines.append("-# Its groups stay as they are: see `/roster groups list`.")
        if fields.get("end_time") and row["closed"]:
            lines.append("🔒 It's still closed; use `/roster open` to take signups again.")
        await interaction.followup.send(embed=ok_embed("\n".join(lines)), ephemeral=True)

    @roster.command(name="clone", description="Copy a roster's settings and groups (not members)")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(
        roster=ROSTER_OPTION,
        new_name="Name of the copy",
    )
    async def clone(
        self, interaction: discord.Interaction, roster: str, new_name: app_commands.Range[str, 1, 60]
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        if await repo.get_roster_by_name(self.db, interaction.guild_id, new_name):
            raise ResolveError(f"A roster named **{md_name(new_name)}** already exists.")
        rid = await repo.clone_roster(self.db, row["id"], new_name)
        new = await repo.get_roster(self.db, rid)
        lines = [
            f"Cloned **{md_name(row['name'])}** → **{md_name(new_name)}** `#{rid}`. "
            "Post it with `/roster post`."
        ]
        copied = time_lines(new["start_time"], new["end_time"])
        if new["role_id"]:
            copied.append(f"Role <@&{new['role_id']}>")
        if copied:
            lines += ["Copied too, change it with `/roster edit`:", *copied]
        dropped = [k for k in ("start_time", "end_time") if row[k] and not new[k]]
        if dropped:
            lines.append("-# Times that had already passed weren't copied; set new ones with `/roster edit`.")
        if repo.describe_autoping(row):
            lines.append(
                "🔔 Its auto-ping is off, so that nobody is pinged twice. Switch it on with "
                "`/roster autoping set`."
            )
        await _answer_new(interaction, rid, ok_embed("\n".join(lines)))

    @roster.command(name="delete", description="Delete a roster and its signups (asks first)")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(roster=ROSTER_OPTION)
    async def delete(self, interaction: discord.Interaction, roster: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        count = await repo.member_count(self.db, row["id"])
        roster_id, name = row["id"], md_name(row["name"])

        async def go(i: discord.Interaction) -> discord.Embed:
            await require(i, "roster")
            gone = await views.delete_roster(i.client, i.guild, roster_id)
            if gone is None:
                return fail_embed("That roster was already deleted.")
            return ok_embed(f"Deleted roster **{name}** and its **{count}** signup(s).")

        text = (
            f"Delete **{name}** and its **{count}** signup(s)? This can't be undone. The roster role "
            "is taken back and the post keeps its final lineup without buttons."
        )
        await _ask(interaction, text, "Delete roster", go)

    # ------------------------------------------------------------------ viewing / posting

    @roster.command(
        name="post", description="Post a roster with Sign up and Opt out buttons (kept up to date)"
    )
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(
        roster=ROSTER_OPTION,
        channel=CHANNEL_OPTION,
    )
    async def post(
        self, interaction: discord.Interaction, roster: str, channel: ChannelOrThread | None = None
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        target = await picked_or_here(interaction, channel)
        check_can_post(interaction, channel, check_user=channel is not None)
        await interaction.response.defer(ephemeral=True, thinking=True)
        text = await _post(self.bot, row, target)
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)

    @roster.command(name="show", description="Show a roster")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.describe(roster=ROSTER_OPTION)
    async def show(self, interaction: discord.Interaction, roster: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        await interaction.response.send_message(embed=await views.roster_embed(self.bot, row))

    @roster.command(name="list", description="List rosters in this server")
    @app_commands.choices(category=CATEGORY_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(
        clan="Only this clan's rosters (default: every clan's)",
        category="Only this kind of roster (default: every kind)",
    )
    async def list_(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        category: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan) if clan else None
        rows = await repo.list_rosters(
            self.db, interaction.guild_id, tag, category.value if category else None
        )
        empty = "No rosters yet. Use `/roster create`."
        if not rows and (others := len(await repo.list_rosters(self.db, interaction.guild_id))):
            what = f"{views.CATEGORY_LABELS[category.value]} rosters" if category else "rosters"
            if tag:
                c = await self.db.get_clan_row(tag)
                what += f" for **{md_name(c['name']) if c else tag}**"
            other = f"{others} other{'' if others == 1 else 's'}"
            empty = f"No {what}. This server has {other}: `/roster list`."
        width, now = chip_width(roster_count(r) for r in rows), datetime.now(UTC)
        pinged = [r["autoping_channel_id"] or r["channel_id"] for r in rows if repo.describe_autoping(r, now)]
        closed = await closed_channels(self.bot, filter(None, pinged), embeds=False)
        embeds = list_embeds(
            "Rosters",
            [roster_list_line(r, width, now) for r in rows],
            color=await guild_color(self.bot, interaction.guild_id),
            empty=empty,
            notes=closed_lines(closed, what="No auto-ping"),
        )
        for e in embeds:
            if f"** {AUTOPING_MARK}" in e.description:  # behind a name, not in it
                e.set_footer(text=f"{AUTOPING_MARK} auto-ping on")
        await send_embeds(interaction, embeds, ephemeral=True)

    @roster.command(name="export", description="Download a roster as CSV")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.describe(roster=ROSTER_OPTION)
    async def export(self, interaction: discord.Interaction, roster: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        members = repo.sort_members(await repo.list_members(self.db, row["id"]), row["sort_by"])
        if not members:
            e = fail_embed(f"**{md_name(row['name'])}** has no signups.")
            await interaction.response.send_message(embed=e, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)  # Discord may have to say who is in the server
        users = {m["user_id"] for m in members if m["user_id"]}
        names = await member_names(interaction.guild, users)
        lines = [f"**{md_name(row['name'])}**{SEP}{bold_count(len(members), 'member')}", "-# Times in UTC"]
        if not_named := len(users) - len(names):
            lines.append(not_named_line(not_named))
        name = csv_name(views.safe_name(row["name"]), f"roster-{row['id']}")
        await interaction.followup.send(
            embed=ok_embed("\n".join(lines)),
            file=discord.File(io.BytesIO(repo.members_csv(members, names)), filename=name),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ self service

    @roster.command(name="signup", description="Sign one of your linked accounts up for a roster")
    @app_commands.autocomplete(
        roster=roster_autocomplete, group=self_group_autocomplete, account=player_autocomplete
    )
    @app_commands.describe(
        roster=ROSTER_OPTION,
        account=ACCOUNT_OPTION,
        group="A group you may pick, if the roster allows it (default: the first open one)",
    )
    async def signup_cmd(
        self, interaction: discord.Interaction, roster: str, account: str, group: str | None = None
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        gid = None
        if group:
            if not row["allow_group_selection"]:
                raise ResolveError(
                    f"**{md_name(row['name'])}** doesn't let players pick a group; leave `group` empty."
                )
            g = await group_or_fail(interaction, row, group)
            if g["managers_only"]:
                raise ResolveError(f"Only roster managers can put players in **{md_name(g['name'])}**.")
            gid = g["id"]
        tag = self.parse_tag(account)
        await interaction.response.defer(ephemeral=True, thinking=True)
        res = await views.signup(
            self.bot, interaction.guild, row, [tag], actor=interaction.user, group_id=gid
        )
        await interaction.followup.send(embed=res.embed(row["name"]), ephemeral=True)

    @roster.command(name="optout", description="Remove one of your accounts from a roster")
    @app_commands.autocomplete(roster=roster_autocomplete, account=player_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        account=ACCOUNT_OPTION,
    )
    async def optout_cmd(self, interaction: discord.Interaction, roster: str, account: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        tag = self.parse_tag(account)
        members = await repo.list_members(self.db, row["id"])
        member = next((m for m in members if m["player_tag"] == tag), None)
        linked = tag in await self.db.get_linked_tags(interaction.user.id)
        if member is None:
            await views.not_on_roster(interaction, row, tag, mine=linked)
            return
        is_manager = await views.is_roster_manager(interaction)
        mine = linked or member["user_id"] == interaction.user.id
        if not mine and not is_manager:
            raise ResolveError("That account isn't yours.")
        if mine and not repo.participates(member) and repo.signups_open(row, datetime.now(UTC)):
            me = await views.Person.read(interaction, row)
            await views.show_private(interaction, *views.not_playing_page(me, [member]))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        removed = await views.opt_out(
            self.bot, interaction.guild, row, [tag], actor=interaction.user, as_manager=is_manager
        )
        page = views.removed_embed(removed, row["name"]), None
        if mine:
            page = await views.removed_page(interaction, removed, row)
        await views.show_private(interaction, *page)

    # ------------------------------------------------------------------ manager actions

    @roster.command(
        name="close", description="Close a roster: players can't sign up or opt out by themselves"
    )
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(roster=ROSTER_OPTION)
    async def close(self, interaction: discord.Interaction, roster: str) -> None:
        await self._set_closed(interaction, roster, True)

    @roster.command(name="open", description="Open a closed roster for signups again")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(roster=ROSTER_OPTION)
    async def open_(self, interaction: discord.Interaction, roster: str) -> None:
        await self._set_closed(interaction, roster, False)

    async def _set_closed(self, interaction: discord.Interaction, raw: str, closed: bool) -> None:
        row = await get_roster_or_fail(interaction, raw)
        now = datetime.now(UTC)
        fields: dict = {"closed": int(closed)}
        lines = []
        if not closed and repo.deadline_passed(row, now):
            fields["end_time"] = None
            lines.append(
                f"-# Its signup deadline ({ts(row['end_time'], 'f')}) had passed, so it was removed; "
                "set a new one with `/roster edit end_time`."
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        await repo.update_roster(self.db, row["id"], **fields)
        await views.refresh_post(self.bot, row["id"])
        state = "closed 🔒 (no self signups or opt-outs)" if closed else "open 🔓 for signups"
        lines.insert(0, f"**{md_name(row['name'])}** is now {state}.")
        await interaction.followup.send(embed=ok_embed("\n".join(lines)), ephemeral=True)

    @roster.command(name="clear", description="Remove every signup from a roster (asks first)")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(roster=ROSTER_OPTION)
    async def clear(self, interaction: discord.Interaction, roster: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        count = await repo.member_count(self.db, row["id"])
        if not count:
            await interaction.response.send_message(
                embed=fail_embed(f"**{md_name(row['name'])}** has no signups."), ephemeral=True
            )
            return
        roster_id, name = row["id"], md_name(row["name"])

        async def go(i: discord.Interaction) -> discord.Embed:
            await require(i, "roster")
            current = await repo.get_roster(i.client.db, roster_id)
            if current is None:
                return fail_embed("That roster no longer exists.")
            tags = [m["player_tag"] for m in await repo.list_members(i.client.db, roster_id)]
            removed = await views.opt_out(i.client, i.guild, current, tags, actor=i.user)
            return ok_embed(f"Cleared **{len(removed)}** signup(s) from **{name}**.")

        await _ask(interaction, f"Remove all **{count}** signup(s) from **{name}**?", "Clear roster", go)

    @roster.command(
        name="ping", description="Ping a roster's players, or clan members who haven't signed up (asks first)"
    )
    @app_commands.choices(ping_option=PING_CHOICES)
    @app_commands.autocomplete(roster=roster_autocomplete, group=group_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        ping_option="Who to ping (default: everyone signed up)",
        group="Ping everyone in this group instead of ping_option (optional)",
        message="What to tell them (default: why they're pinged); the link to the roster is added",
        channel="Channel or thread to ping in (default: this one)",
    )
    @manager("roster")
    async def ping(
        self,
        interaction: discord.Interaction,
        roster: str,
        ping_option: app_commands.Choice[str] | None = None,
        group: str | None = None,
        message: app_commands.Range[str, 1, 1500] | None = None,
        channel: ChannelOrThread | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        g = await group_or_fail(interaction, row, group) if group else None
        option = ping_option.value if ping_option else "everyone"
        await interaction.response.defer(ephemeral=True)  # Discord may have to say who is in the server
        plan = await views.plan_ping(self.db, row, option, g, message, datetime.now(UTC))
        plan = await views.only_reachable(interaction.guild, plan)
        if not plan.users:
            await interaction.followup.send(embed=fail_embed(plan.nobody), ephemeral=True)
            return
        target = await picked_or_here(interaction, channel)
        check_can_post(interaction, channel, embeds=False, check_user=channel is not None)
        view = _ConfirmPing(row["name"], plan, target)
        here = "here " if view.channel.id == interaction.channel_id else ""
        are = "is" if len(plan.users) == 1 else "are"
        question = f"Ping {view.people} who {are} {plan.who} {here}in <#{view.channel.id}>?"
        if plan.away:
            question += f"\n{views.away_line(plan.away, more=True)}"
        if plan.unlinked:
            question += f"\n{views.unlinked_line(plan.unlinked, more=True)}"
        question += f"\n\n>>> {plan.text}"
        await interaction.followup.send(
            embed=discord.Embed(
                description=question, color=await guild_color(self.bot, interaction.guild_id)
            ),
            view=view,
            ephemeral=True,
        )
        view.origin = interaction

    # ------------------------------------------------------------------ suggestions

    @roster.command(
        name="suggest", description="Suggest a lineup from who signed up, by war history and strength"
    )
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        size=f"How many to confirm (default: {DEFAULT_SUGGEST_SIZE}, at most the roster's size)",
        rotators="CWL only: the next best, in the team but not on day 1 (default: 2 for every 15)",
        substitutes="How many backups; in CWL only who can't do all 7 days (default: 3 in CWL, otherwise 5)",
        cwl_seasons=f"How many recent CWL seasons to look at (default: {scoring.DEFAULT_CWL_SEASONS})",
        ranked_weeks=f"How many weeks of ranked attacks to look at (default: {weeks_repo.DEFAULT_WEEKS})",
        preset="Try a preset for this run only (default: the roster's own weights)",
        apply="Put the picks into the lineup's groups; asks first (Roster Managers only; default: no)",
    )
    @app_commands.rename(preset="scoring")
    @app_commands.choices(preset=SCORING_CHOICES)
    async def suggest(
        self,
        interaction: discord.Interaction,
        roster: str,
        size: app_commands.Range[int, 1, 65] | None = None,
        rotators: app_commands.Range[int, 0, 20] | None = None,
        substitutes: app_commands.Range[int, 0, 20] | None = None,
        cwl_seasons: app_commands.Range[int, 1, 12] = scoring.DEFAULT_CWL_SEASONS,
        ranked_weeks: app_commands.Range[int, 1, weeks_repo.MOST_WEEKS] = weeks_repo.DEFAULT_WEEKS,
        preset: app_commands.Choice[str] | None = None,
        apply: bool = False,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        cwl = row["category"] == "cwl"
        if rotators is not None and not cwl:
            raise ResolveError("Rotators are only for CWL rosters.")
        if apply:
            await require(interaction, "roster")
        await interaction.response.defer(ephemeral=True, thinking=True)
        is_manager = await has_permission(interaction, "roster")  # only managers see the weights
        size = min(size or DEFAULT_SUGGEST_SIZE, row["max_members"])
        room = row["max_members"] - size
        if cwl:
            rotators = min(scoring.default_rotators(size) if rotators is None else rotators, room)
            room -= rotators
        substitutes = min((3 if cwl else 5) if substitutes is None else substitutes, room)
        setting = weights.preset_setting(preset.value) if preset else weights.scoring_setting(row)
        color = (await make_embed(self.bot, interaction.guild_id)).color
        asked = _Asked(size, rotators, substitutes, cwl_seasons, ranked_weeks, setting, color)
        result, show = await asked.look(self.bot, row)
        embeds = show(is_manager)
        if not (apply or is_manager):
            await interaction.followup.send(embeds=embeds, ephemeral=True)
            return
        view = _SuggestLineup(row["id"], asked, result, show)
        if apply and result.ranked:
            embeds = await view.question(self.db, row)
        await interaction.followup.send(embeds=embeds, view=view, ephemeral=True)
        view.origin = interaction

    # ------------------------------------------------------------------ auto-ping

    @autoping.command(
        name="set", description="Ping clan members who haven't signed up, before a roster starts or closes"
    )
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        hours_before_end=(
            "Ping this many hours before signups close, the roster's end time (default: no change)"
        ),
        hours_before_start="Ping this many hours before the roster's start time (default: no change)",
        message="What to tell them (default: as before, at first that they haven't answered yet)",
        channel=(
            "Channel or thread to ping in (default: as before, else where the roster is posted, "
            "else this one)"
        ),
    )
    @manager("roster")
    async def autoping_set(
        self,
        interaction: discord.Interaction,
        roster: str,
        hours_before_end: app_commands.Range[float, 0.25, 336.0] | None = None,
        hours_before_start: app_commands.Range[float, 0.25, 336.0] | None = None,
        message: app_commands.Range[str, 1, 300] | None = None,
        channel: ChannelOrThread | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        if hours_before_end is None and hours_before_start is None:
            raise ResolveError("Give `hours_before_end` and/or `hours_before_start`.")
        now = datetime.now(UTC)
        if hours_before_end:
            check_ping_time(row, "end", now)
        if hours_before_start:
            check_ping_time(row, "start", now)
        target = channel
        if target is None and (saved := row["autoping_channel_id"] or row["channel_id"]):
            try:
                target = self.bot.get_channel(saved) or await self.bot.fetch_channel(saved)
            except (discord.NotFound, discord.Forbidden) as e:
                raise ResolveError(f"I can't see <#{saved}> any more. Pick another channel.") from e
        picked = channel is not None or target is None  # named, or "here"
        if target is None:
            await picked_or_here(interaction, None)  # not in a private thread it can't see
        check_can_post(interaction, target, embeds=False, check_user=picked)
        channel_id = target.id if target else interaction.channel_id
        fields: dict = {"channel_id": channel_id}
        if message is not None:
            fields["message"] = message
        again, done = [], []
        for kind, hours in (("end", hours_before_end), ("start", hours_before_start)):
            if hours is None:
                continue
            fields[f"{kind}_hours"] = hours
            if not row[f"{kind}_time"] or row[f"autoping_{kind}_sent"] != row[f"{kind}_time"]:
                continue
            # This start or deadline has been pinged for: only a ping that is due later is a new one.
            due = repo.autoping_at({**dict(row), f"autoping_{kind}_hours": hours}, kind)
            (again if due > now else done).append(kind)
        await repo.set_autoping(self.db, row["id"], **fields, again=again)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await views.refresh_post(self.bot, row["id"])
        updated = await repo.get_roster(self.db, row["id"])
        lines = [f"**{md_name(row['name'])}**: {repo.describe_autoping(updated)}, in <#{channel_id}>."]
        if hours_before_end and not row["end_time"]:
            lines.append("⚠️ This roster has no end time yet; set one with `/roster edit end_time`.")
        if hours_before_start and not row["start_time"]:
            lines.append("⚠️ This roster has no start time yet; set one with `/roster edit start_time`.")
        if warning := late_ping_line(updated, now):
            lines.append(warning)
        for kind in done:
            what = "deadline" if kind == "end" else "start"
            lines.append(f"The ping for this {what} is already done, there won't be a second one.")
        if not repo.signups_open(row, now):
            lines.append("🔒 The roster is closed, so nothing is sent until it's opened again.")
        elif row["clan_tag"] not in await self.db.get_guild_clans(row["guild_id"]):
            lines.append("⚠️ The clan was taken off this server, so nothing is sent until it's added again.")
        elif repo.autoping_due(updated, now):
            lines.append(
                f"🔔 That window is already open: the first ping goes out within {LOOP_MINUTES} minutes."
            )
        waiting = await views.who_hasnt_answered(self.db, updated)
        if away := await not_on_server(interaction.guild, waiting.users):
            lines.append(views.away_line(len(away)))
        if waiting.unlinked:
            lines.append(views.unlinked_line(waiting.unlinked))
        await interaction.followup.send(embed=ok_embed("\n".join(lines)), ephemeral=True)

    @autoping.command(name="off", description="Stop automatic pings for a roster")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.choices(which=AUTOPING_OFF_CHOICES)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        which="Which ping to stop (default: both)",
    )
    @manager("roster")
    async def autoping_off(
        self,
        interaction: discord.Interaction,
        roster: str,
        which: app_commands.Choice[str] | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        kind = which.value if which else "both"
        if kind == "both":
            await repo.set_autoping(
                self.db, row["id"], start_hours=None, end_hours=None, message=None, channel_id=None
            )
        else:
            await repo.set_autoping(self.db, row["id"], **{f"{kind}_hours": None})
        await interaction.response.defer(ephemeral=True, thinking=True)
        await views.refresh_post(self.bot, row["id"])
        updated = await repo.get_roster(self.db, row["id"])
        lines = [f"Auto-ping is off for **{md_name(row['name'])}**."]
        if left := repo.describe_autoping(updated):
            lines = [f"Updated **{md_name(row['name'])}**: {left}."]
        if warning := late_ping_line(updated, datetime.now(UTC)):
            lines.append(warning)
        await interaction.followup.send(embed=ok_embed("\n".join(lines)), ephemeral=True)

    @manage.command(
        name="add", description="Add players to a roster (tags in any format, or a user's accounts)"
    )
    @app_commands.autocomplete(roster=roster_autocomplete, group=group_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        tags=TAGS_OPTION,
        user="Add all of this user's accounts (not needed with tags)",
        group="Group to put them in (default: the first one open to players, so that they can change it)",
    )
    @manager("roster")
    async def manage_add(
        self,
        interaction: discord.Interaction,
        roster: str,
        tags: str | None = None,
        user: discord.Member | None = None,
        group: str | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        gid = await group_id_or_fail(interaction, row, group)
        found = repo.parse_tags(tags or "")
        if user:
            found += [t for t in await self.db.get_linked_tags(user.id) if t not in found]
        if not found:
            raise ResolveError("Give player tags or a user with linked accounts.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        res = await views.signup(
            self.bot, interaction.guild, row, found, actor=interaction.user, group_id=gid, as_manager=True
        )
        await interaction.followup.send(embed=res.embed(row["name"]), ephemeral=True)

    @manage.command(
        name="players", description="Edit a roster's players as lists: remove, move or add many at once"
    )
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(roster=ROSTER_OPTION)
    async def manage_players(self, interaction: discord.Interaction, roster: str) -> None:
        await open_form(interaction, (await get_roster_or_fail(interaction, roster))["id"])

    @manage.command(name="remove", description="Remove players from a roster")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @manager("roster")
    @app_commands.describe(
        roster=ROSTER_OPTION,
        tags=TAGS_OPTION,
        user="Remove all of this user's accounts (not needed with tags)",
    )
    async def manage_remove(
        self,
        interaction: discord.Interaction,
        roster: str,
        tags: str | None = None,
        user: discord.Member | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        found = repo.parse_tags(tags or "")
        if user:
            found += [
                m["player_tag"]
                for m in await repo.list_members(self.db, row["id"])
                if m["user_id"] == user.id and m["player_tag"] not in found
            ]
        if not found:
            raise ResolveError("Give player tags or a user with accounts on the roster.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        removed = await views.opt_out(self.bot, interaction.guild, row, found, actor=interaction.user)
        await interaction.followup.send(embed=views.removed_embed(removed, row["name"]), ephemeral=True)

    @manage.command(
        name="lock", description="Keep a signup in its group: suggestions and Apply won't move it"
    )
    @app_commands.autocomplete(roster=roster_autocomplete, player=signup_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        player="A signed-up player (tag, or pick one from the list)",
    )
    @manager("roster")
    async def manage_lock(self, interaction: discord.Interaction, roster: str, player: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        await interaction.response.defer(ephemeral=True)  # the server log can take a moment
        text = await views.set_lock(
            self.bot, interaction.guild, row, player, locked=True, actor=interaction.user
        )
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)

    @manage.command(name="unlock", description="Let suggestions and Apply move a locked signup again")
    @app_commands.autocomplete(roster=roster_autocomplete, player=signup_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        player="A locked player (tag, or pick one from the list)",
    )
    @manager("roster")
    async def manage_unlock(self, interaction: discord.Interaction, roster: str, player: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        await interaction.response.defer(ephemeral=True)  # the server log can take a moment
        text = await views.set_lock(
            self.bot, interaction.guild, row, player, locked=False, actor=interaction.user
        )
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)

    @manage.command(name="move", description="Move players to another roster and/or group")
    @app_commands.autocomplete(
        roster=roster_autocomplete, to_roster=roster_autocomplete, group=group_autocomplete
    )
    @app_commands.describe(
        roster=ROSTER_OPTION,
        tags="Player tags, separated by spaces",
        to_roster="Destination roster (default: same roster)",
        group="Destination group (default: the destination's first group)",
    )
    @manager("roster")
    async def manage_move(
        self,
        interaction: discord.Interaction,
        roster: str,
        tags: str,
        to_roster: str | None = None,
        group: str | None = None,
    ) -> None:
        src = await get_roster_or_fail(interaction, roster)
        dst = await get_roster_or_fail(interaction, to_roster) if to_roster else src
        gid = await group_id_or_fail(interaction, dst, group)
        found = repo.parse_tags(tags)
        if not found:
            raise ResolveError("Give the player tags to move.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        res = await views.move_members(
            self.bot, interaction.guild, src, dst, found, actor=interaction.user, group_id=gid
        )
        group_name = group
        if gid is None:
            first = await repo.place_groups(self.db, dst["id"])
            group_name = first[0]["name"] if first else None
        await interaction.followup.send(embed=views.move_embed(res, dst["name"], group_name), ephemeral=True)

    @manage.command(
        name="passon", description="Move players who weren't picked on to the next clan's CWL roster"
    )
    @app_commands.autocomplete(roster=roster_autocomplete, to_roster=roster_autocomplete)
    @app_commands.describe(
        roster="The CWL roster whose lineup is made",
        to_roster="Where they go (default: the next clan by CWL league that still needs a lineup)",
    )
    @manager("roster")
    async def passon(
        self, interaction: discord.Interaction, roster: str, to_roster: str | None = None
    ) -> None:
        src = await get_roster_or_fail(interaction, roster)
        dst = await get_roster_or_fail(interaction, to_roster) if to_roster else None
        await interaction.response.defer(ephemeral=True, thinking=True)
        await pass_on.open_page(interaction, src, dst)

    # ------------------------------------------------------------------ groups

    @groups.command(name="create", description="Add a group to a roster")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        name="Name of the group",
        managers_only="Only roster managers can put players in it (default: no)",
    )
    @manager("roster")
    async def group_create(
        self,
        interaction: discord.Interaction,
        roster: str,
        name: app_commands.Range[str, 1, 50],
        managers_only: bool = False,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        if await repo.get_group_by_name(self.db, row["id"], name):
            raise ResolveError(f"Group `{name}` already exists.")
        if len(await repo.list_groups(self.db, row["id"])) >= repo.MAX_GROUPS:
            raise ResolveError(f"A roster can have at most {repo.MAX_GROUPS} groups.")
        await repo.create_group(self.db, row["id"], name, managers_only=managers_only)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await views.refresh_post(self.bot, row["id"])
        note = " (managers only)" if managers_only else ""
        await interaction.followup.send(
            embed=ok_embed(f"Added group **{md_name(name)}**{note} to **{md_name(row['name'])}**."),
            ephemeral=True,
        )

    @groups.command(name="edit", description="Rename a roster group or change who can join it")
    @app_commands.autocomplete(roster=roster_autocomplete, group=group_autocomplete)
    @app_commands.describe(
        roster=ROSTER_OPTION,
        group="Which group",
        new_name="New name (default: no change)",
        managers_only="Only roster managers can put players in it (default: no change)",
    )
    @manager("roster")
    async def group_edit(
        self,
        interaction: discord.Interaction,
        roster: str,
        group: str,
        new_name: app_commands.Range[str, 1, 50] | None = None,
        managers_only: bool | None = None,
    ) -> None:
        row = await get_roster_or_fail(interaction, roster)
        g = await group_or_fail(interaction, row, group)
        if new_name is None and managers_only is None:
            raise ResolveError("Give `new_name` and/or `managers_only`.")
        changes = []
        if new_name is not None:
            other = await repo.get_group_by_name(self.db, row["id"], new_name)
            if other is not None and other["id"] != g["id"]:
                raise ResolveError(f"Group `{new_name}` already exists.")
            await repo.rename_group(self.db, g["id"], new_name)
            changes.append(f"renamed to **{md_name(new_name)}**")
        if managers_only is not None:
            await repo.set_group_managers_only(self.db, g["id"], managers_only)
            changes.append("managers only" if managers_only else "players can pick it")
        await interaction.response.defer(ephemeral=True, thinking=True)
        await views.refresh_post(self.bot, row["id"])
        await interaction.followup.send(
            embed=ok_embed(f"Group **{md_name(g['name'])}**: " + SEP.join(changes) + "."), ephemeral=True
        )

    @groups.command(
        name="delete", description="Delete a roster group (asks first; its players stay signed up)"
    )
    @app_commands.autocomplete(roster=roster_autocomplete, group=group_autocomplete)
    @manager("roster")
    @app_commands.describe(
        roster=ROSTER_OPTION,
        group="Which group",
    )
    async def group_delete(self, interaction: discord.Interaction, roster: str, group: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        g = await group_or_fail(interaction, row, group)
        roster_id, gid, name = row["id"], g["id"], md_name(g["name"])

        async def go(i: discord.Interaction) -> discord.Embed:
            await require(i, "roster")
            db = i.client.db
            if all(x["id"] != gid for x in await repo.list_groups(db, roster_id)):
                return fail_embed("That group no longer exists.")
            players = (await repo.group_counts(db, roster_id)).get(gid, 0)
            await repo.delete_group(db, gid)
            await views.refresh_post(i.client, roster_id)
            text = f"Deleted group **{name}**."
            if players:
                text += f" Its {_players(players)} {'is' if players == 1 else 'are'} now under **No group**."
            return ok_embed(text)

        players = (await repo.group_counts(self.db, roster_id)).get(gid, 0)
        if players:
            await _ask(interaction, _delete_group_question(g, players), "Delete group", go)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await go(interaction), ephemeral=True)

    @groups.command(name="list", description="List a roster's groups")
    @app_commands.autocomplete(roster=roster_autocomplete)
    @app_commands.describe(roster=ROSTER_OPTION)
    async def group_list(self, interaction: discord.Interaction, roster: str) -> None:
        row = await get_roster_or_fail(interaction, roster)
        groups = await repo.list_groups(self.db, row["id"])
        counts = await repo.group_counts(self.db, row["id"])
        width = chip_width(counts.get(g["id"], 0) for g in groups)
        lines = [f"{chip(counts.get(g['id'], 0), width)} {group_label(g)}" for g in groups]
        if counts.get(None):
            lines.append(f"{chip(counts[None], width)} *No group*")
        embeds = list_embeds(
            f"Groups · {views.safe_name(row['name'])}",
            lines,
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No groups. Add one with `/roster groups create`.",
        )
        if any(g["managers_only"] for g in groups):
            for e in embeds:
                e.set_footer(text="🔒 only roster managers can put players there")
        await send_embeds(interaction, embeds, ephemeral=True)


def group_label(g) -> str:
    return f"**{md_name(g['name'])}**" + (" 🔒" if g["managers_only"] else "")


async def _post(bot, roster, channel) -> str:
    """Post a roster in ``channel``; returns the answer."""
    _, stayed = await views.post_roster(bot, roster, channel)
    text = f"Posted **{md_name(roster['name'])}** in {channel.mention}."
    if stayed:
        text += f"\n{stayed_line(stayed)}"
    elif roster["message_id"]:
        text += " The earlier post was removed."
    ping_channel = roster["autoping_channel_id"] or channel.id
    if ping_channel != channel.id and repo.describe_autoping(roster, datetime.now(UTC)):
        text += f"\n-# Its auto-ping goes to <#{ping_channel}>. Change it with `/roster autoping set`."
    return text


async def _answer_new(interaction: discord.Interaction, roster_id: int, embed: discord.Embed) -> None:
    """Answer the command that made a roster, with buttons to post it and to fill it."""
    view = _NewRoster(roster_id)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
    view.origin = interaction


class _NewRoster(views.PostButton):
    """**Post** and **Edit players** below the answer to the command that made a roster."""

    def __init__(self, roster_id: int) -> None:
        super().__init__(partial(_RosterPicker.open, roster_id))
        self.roster_id = roster_id

    @discord.ui.button(label="Edit players", style=discord.ButtonStyle.secondary)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_form(interaction, self.roster_id)


class _RosterPicker(views.ChannelPicker):
    """Where to post a roster (as ``/roster post``)."""

    scope = "roster"

    def __init__(self, roster, *, color: discord.Color | None) -> None:
        super().__init__(md_name(roster["name"]), color=color)
        self.roster_id = roster["id"]

    @classmethod
    async def open(cls, roster_id: int, interaction: discord.Interaction) -> _RosterPicker:
        await require(interaction, "roster")
        roster = await _existing(interaction.client.db, roster_id)
        return cls(roster, color=await guild_color(interaction.client, interaction.guild_id))

    async def post(self, interaction: discord.Interaction, channel) -> str:
        roster = await _existing(interaction.client.db, self.roster_id)
        check_can_post(interaction, channel)
        await interaction.response.defer()
        return await _post(interaction.client, roster, channel)


async def _existing(db: Database, roster_id: int) -> Any:
    """The roster a button was made for."""
    roster = await repo.get_roster(db, roster_id)
    if roster is None:
        raise ResolveError("That roster no longer exists.")
    return roster


def _players(n: int) -> str:
    return f"**{n}** player{'' if n == 1 else 's'}"


def _delete_group_question(g, players: int) -> str:
    """What deleting a group with players in it does to them."""
    after = f"Its {_players(players)} {'stays' if players == 1 else 'stay'} on the roster under **No group**"
    if repo.is_not_participating(g["name"]):
        after += f" and count{'s' if players == 1 else ''} as signed up"
    elif not g["managers_only"]:  # players picked it themselves
        after += ", and their answer is lost"
    return f"Delete the group **{md_name(g['name'])}**? {after}. This can't be undone."


async def _ask(
    interaction: discord.Interaction,
    text: str,
    label: str,
    action: Callable[[discord.Interaction], Awaitable[discord.Embed]],
) -> None:
    view = _Confirm(label, action)
    await interaction.response.send_message(
        embed=discord.Embed(
            description=text, color=await guild_color(interaction.client, interaction.guild_id)
        ),
        view=view,
        ephemeral=True,
    )
    view.origin = interaction


async def _outcome(action: Awaitable[discord.Embed], label: str) -> discord.Embed:
    """What a confirmed ``action`` answers, or why it failed: its buttons are gone by then, so the
    message itself has to say so."""
    try:
        return await action
    except Exception as e:
        text = error_message(e)
        if text is None:
            log.exception("%s: the confirmed action failed", label)
            text = "Something went wrong. It's been logged; try again in a moment."
        return fail_embed(text)


class _Confirm(views.EphemeralView):
    """Confirm / Cancel for a destructive roster command (ephemeral: only the invoker sees it)."""

    def __init__(self, label: str, action: Callable[[discord.Interaction], Awaitable[discord.Embed]]) -> None:
        super().__init__(timeout=120)
        self.action = action
        self.confirm.label = label

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(view=None)
        embed = await _outcome(self.action(interaction), self.confirm.label)
        await interaction.edit_original_response(content=None, embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content=None, embed=fail_embed("Cancelled."), view=None)


class _ConfirmPing(views.EphemeralView):
    def __init__(self, roster_name: str, plan: views.PingPlan, channel: discord.abc.Messageable) -> None:
        super().__init__(timeout=120)
        self.roster_name, self.channel = roster_name, channel
        self.users, self.text = sorted(plan.users), plan.text

    @property
    def people(self) -> str:
        return f"**{len(self.users)}** {'person' if len(self.users) == 1 else 'people'}"

    @discord.ui.button(label="Send ping", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction, "roster")
        self.stop()
        done = f"Pinging {self.people} in <#{self.channel.id}> for **{md_name(self.roster_name)}**."
        await interaction.response.edit_message(content=None, embed=ok_embed(done), view=None)
        for chunk in views.ping_chunks(self.text, self.users):
            await self.channel.send(chunk, allowed_mentions=views.ROSTER_PING_MENTIONS)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content=None, embed=fail_embed("Cancelled."), view=None)


SHARE = "Post for everyone here"
Show = Callable[[bool], list[discord.Embed]]


@dataclass(frozen=True)
class _Asked:
    """What ``/roster suggest`` was run with, to look again with the same options."""

    size: int
    rotators: int | None  # on a CWL roster
    substitutes: int
    cwl_seasons: int
    ranked_weeks: int
    setting: weights.ScoringSetting
    color: discord.Color | None

    async def look(self, bot, roster) -> tuple[views.Suggestion, Show]:
        """The suggestion as the roster is now, and what it looks like: for a roster manager (True), or
        for everyone, without the scoring."""
        s = await views.build_suggestion(
            bot,
            roster,
            size=self.size,
            rotators=self.rotators,
            substitutes=self.substitutes,
            cwl_seasons=self.cwl_seasons,
            ranked_weeks=self.ranked_weeks,
            setting=self.setting,
            now=datetime.now(UTC),
        )

        def show(manager: bool) -> list[discord.Embed]:
            return views.render_suggestion_embeds(
                roster,
                s.ranked,
                s.excluded,
                size=self.size,
                rotators=self.rotators,
                substitutes=self.substitutes,
                setting=self.setting,
                counts=s.counts,
                seasons=s.seasons,
                locked_confirmed=s.locked_confirmed,
                color=self.color,
                picked=s.picked,
                show_scoring=manager,
                cwl_unanswered=s.cwl_unanswered,
                ranked_weeks=s.ranked_weeks,
                ranked_unanswered=s.ranked_unanswered,
            )

        return s, show


def _places(s: views.Suggestion) -> list[set[tuple]]:
    """Who a suggestion names, and where. Not their points: those can change by one at any time."""
    ranked = [[x.candidate for x in part] for part in (*s.picked, s.ranked)]
    return [{(c.tag, c.group, c.locked) for c in part} for part in (*ranked, [c for c, _ in s.excluded])]


class _SuggestLineup(views.SuggestView):
    """A suggestion as roster managers see it (ephemeral, so only the invoker does): the "Why?" menus,
    **Apply lineup**, which asks first, **Post for everyone here**, and **Change weights**, which suggests
    again. Questions and results stand below the lineup, in the same message."""

    def __init__(self, roster_id: int, asked: _Asked, suggestion: views.Suggestion, show: Show) -> None:
        super().__init__(suggestion, color=asked.color)
        self.roster_id, self.asked = roster_id, asked
        self.embeds, self.public = show(True), show(False)
        self.applied = False
        # With nobody to choose from, there are still the weights.
        self.start = (self.ask, self.share, self.weigh) if suggestion.ranked else (self.weigh,)
        self._show(*self.start)

    def _show(self, *buttons: discord.ui.Button) -> None:
        for button in (self.ask, self.share, self.weigh, self.confirm, self.back):
            self.remove_item(button)
        for button in buttons:
            self.add_item(button)

    def _below(self, embed: discord.Embed) -> list[discord.Embed]:
        return views.below_suggestion(self.embeds, embed)

    async def question(self, db: Database, roster) -> list[discord.Embed]:
        """The message while it asks whether to apply the lineup."""
        self._show(self.confirm, self.back)
        text = await views.apply_question(db, roster, self.suggestion.picked)
        text += await pass_on.announcement(db, roster)
        return self._below(discord.Embed(description=text, color=self.color))

    async def _roster(self, interaction: discord.Interaction) -> Any:
        """The roster, for a roster manager's press; None when it's gone, which the message then says."""
        await require(interaction, "roster")
        roster = await repo.get_roster(interaction.client.db, self.roster_id)
        if roster is None:
            self.stop()
            gone = self._below(fail_embed("That roster no longer exists."))
            await interaction.response.edit_message(embeds=gone, view=None)
        return roster

    async def _apply(self, interaction: discord.Interaction, roster) -> discord.Embed:
        confirmed, rotators, substitutes = (
            [s.candidate.tag for s in part] for part in self.suggestion.picked
        )
        done = await views.apply_suggestion(
            interaction.client,
            interaction.guild,
            roster,
            confirmed,
            substitutes,
            rotators=rotators,
            actor=interaction.user,
        )
        self.applied = done.changed or not done.errors
        return views.apply_embed(roster["name"], done)

    @discord.ui.button(label="Apply lineup", style=discord.ButtonStyle.success, row=3)  # under the menus
    async def ask(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        roster = await self._roster(interaction)
        if roster is not None:
            embeds = await self.question(interaction.client.db, roster)
            await interaction.response.edit_message(embeds=embeds, view=self)

    @discord.ui.button(label="Apply lineup", style=discord.ButtonStyle.success, row=3)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        roster = await self._roster(interaction)
        if roster is None:
            return
        self.stop()
        working = discord.Embed(description=f"Applying to **{md_name(roster['name'])}**…", color=self.color)
        await interaction.response.edit_message(embeds=self._below(working), view=None)
        result = await _outcome(self._apply(interaction, roster), "Apply lineup")
        rest = await pass_on.after_apply(interaction, roster, result, self._below) if self.applied else None
        await interaction.edit_original_response(embeds=self._below(result), view=rest)
        if rest is not None:
            rest.origin = interaction

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=3)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self._show(*self.start)
        await interaction.response.edit_message(embeds=self.embeds, view=self)

    @discord.ui.button(label=SHARE, style=discord.ButtonStyle.secondary, row=3)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        roster = await self._roster(interaction)
        if roster is not None:
            await self.once(interaction, partial(self._share, interaction, roster))

    async def _share(self, interaction: discord.Interaction, roster) -> None:
        """Post what the leader saw. If it would name anybody else or put them elsewhere by now, they get
        the new suggestion to look at first."""
        await interaction.response.defer()
        if self.share.disabled:  # pressed twice
            return
        now, show = await self.asked.look(interaction.client, roster)
        if _places(now) != _places(self.suggestion):
            text = f"{ICONS['warning']} Nothing was posted: the suggestion has changed since you opened it."
            if now.ranked:
                text += f" Look at the new suggestion, then press **{SHARE}** again."
            await self._replace(interaction, self.asked, now, show, text)
            return
        await post_here(interaction, self.public, what=f"suggested lineup of roster {self.roster_id}")
        self.share.disabled = True
        with suppress(discord.HTTPException):  # closed meanwhile
            await interaction.edit_original_response(view=self)
        text = "Posted for everyone in this channel, without the weights. It won't change with the roster."
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)

    async def _replace(
        self, interaction: discord.Interaction, asked: _Asked, now: views.Suggestion, show: Show, text: str
    ) -> None:
        """Show a new suggestion in place of this one, with ``text`` below it."""
        page = _SuggestLineup(self.roster_id, asked, now, show)
        embeds = views.below_suggestion(show(True), discord.Embed(description=text, color=self.color))
        await interaction.edit_original_response(embeds=embeds, view=page)
        self.stop()
        page.origin = interaction

    @discord.ui.button(label="Change weights", style=discord.ButtonStyle.secondary, row=3)
    async def weigh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction, "roster")
        await interaction.response.send_modal(views.WeightsForm(self.asked.setting, self._weigh))

    async def _weigh(self, interaction: discord.Interaction, setting: weights.ScoringSetting) -> None:
        """Save the weights that were typed for the roster, and suggest again with them."""
        roster = await self._roster(interaction)
        if roster is None:
            return
        await interaction.response.defer()
        bot, before = interaction.client, weights.scoring_setting(roster)
        roster = await views.save_scoring(bot, self.roster_id, setting)
        asked = replace(self.asked, setting=setting)
        what = f"{setting.label}{SEP}{weights.describe(setting.weights)}"
        now, show = await asked.look(bot, roster)
        used = ", and used for this suggestion" if now.ranked else ""
        text = f"✅ Saved for **{md_name(roster['name'])}**{used}:\n{what}"
        await self._replace(interaction, asked, now, show, text)
        if setting != before:
            await views.log_scoring(bot, interaction.guild, roster, setting, interaction.user)


async def setup(bot) -> None:
    await bot.add_cog(Rosters(bot))
