"""Reminders for war, CWL, raid weekend and Clan Games."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from typing import NamedTuple

import discord
from discord import app_commands
from discord.ext import tasks
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    BaseCog,
    answer_privately,
    check_can_post,
    closed_channels,
    closed_lines,
    keep_running,
    send_embeds,
)
from clashhero.cogs._log_embeds import outside_note
from clashhero.cogs._war_embeds import bold_count, plural
from clashhero.constants import MAX_TOWN_HALL
from clashhero.repos import capital as cap_repo
from clashhero.repos import reminders as R
from clashhero.repos.capital import GAMES_GOAL
from clashhero.services.outbox import NOT_SENT, Undelivered, send_to_channel
from clashhero.utils.checks import manager
from clashhero.utils.fmt import clip, data_fresh, guild_color, shown_name, ts, typed_text
from clashhero.utils.resolve import ResolveError, clans_autocomplete, resolve_clans
from clashhero.utils.seasons import clan_games
from clashhero.utils.style import ICONS, SEP, chip, fail_embed, list_embeds, ok_embed

log = logging.getLogger(__name__)

# The collector loops each reminder type reads its data from: after the API was down, a reminder
# waits until they've caught up (still before its deadline).
REMINDER_LOOPS: dict[str, tuple[str, ...]] = {
    "war": ("wars",),
    "cwl": ("wars",),
    "raid": ("raids",),
    "games": ("players",),
}

TYPE_CHOICES = [
    app_commands.Choice(name="Clan War", value="war"),
    app_commands.Choice(name="Clan War League", value="cwl"),
    app_commands.Choice(name="Capital Raid Weekend", value="raid"),
    app_commands.Choice(name="Clan Games", value="games"),
]
TYPE_LABEL = {c.value: c.name for c in TYPE_CHOICES}
TYPE_ICON = {"war": "war", "cwl": "cwl", "raid": "capital", "games": "games"}  # keys into ICONS
MODE_CHOICES = [
    app_commands.Choice(name="Opt-in: only ping members with the role", value="optin"),
    app_commands.Choice(name="Opt-out: don't ping members with the role", value="optout"),
]
WAR_TYPE_CHOICES = [
    app_commands.Choice(name="Any regular war (random or friendly)", value="any"),
    app_commands.Choice(name="Random wars only", value="random"),
    app_commands.Choice(name="Friendly wars only", value="friendly"),
    app_commands.Choice(name="CWL rounds", value="cwl"),
]
ROLE_WORDS = ("member", "elder", "co-leader", "leader")
MESSAGE_LIMIT = 1000  # characters of a reminder's own message: the pings fill the rest of 2,000
DISCORD_LIMIT = 2000  # characters in a Discord message
MAX_RAID_ATTACKS = R.RAID_BASE_ATTACKS + 1  # with the bonus attack
PING_MENTIONS = discord.AllowedMentions(everyone=False, roles=True, users=True)
NOT_LINKED_YET = "-# Not linked yet? `/link create` gets you pinged."
WARS = ("war", "cwl")
FILTER_HELP = {
    "min_th": "Only ping members at this Town Hall or above",
    "max_th": "Only ping members at this Town Hall or below",
    "clan_roles": "Clan roles to ping, e.g. member, elder (default: all)",
    "war_type": "Clan War reminders: which wars to remind about",
    "games_below": "Clan Games reminders: only ping members below this many points",
    "raid_min_left": "Raid reminders: only ping members with at least this many attacks left",
}


def _now() -> datetime:
    return datetime.now(UTC)


def _dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    d = datetime.fromisoformat(iso)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def type_icon(type_: str) -> str:
    """The reminder type's game icon (war, CWL, Capital Gold, Clan Games)."""
    return ICONS[TYPE_ICON[type_]] if type_ in TYPE_ICON else "⏰"


def reminder_block(r, names: Mapping[str, str] | None = None, removed: Collection[str] = frozenset()) -> str:
    """One reminder in /reminders list: header line, channel and clans (by name when ``names``
    has them, marked when the server ``removed`` them), then the message and any ping filters
    as quotes."""
    type_ = r["type"]
    head = (
        f"`#{r['id']}` {type_icon(type_)} **{TYPE_LABEL.get(type_, type_)}**"
        f"{SEP}{ICONS['time']} **{R.format_duration(r['duration_seconds'])}** before the end"
    )
    names = names or {}
    clans = ", ".join(
        (f"**{escape_markdown(names[t])}**" if names.get(t) else chip(t))
        + (" (removed)" if t in removed else "")
        for t in (r["clans"] or "").split()
    )
    message = clip(" ".join((r["message"] or "").split()), 80)  # one line, whole characters
    lines = [head, SEP.join(x for x in (f"<#{r['channel_id']}>", clans) if x), f"> {message}"]
    desc = R.Filters.from_row(r).describe()
    if desc:
        lines.append(f"> Only: {desc}")
    return "\n".join(lines)


def _plain(text: str) -> str:
    """A name as plain text in a message: no markdown, no mentions."""
    return discord.utils.escape_mentions(escape_markdown(shown_name(text)))


def _split_list(line: str, limit: int) -> list[str]:
    """A line longer than ``limit`` split between its comma-separated entries."""
    if len(line) <= limit:
        return [line]
    out, cur = [], ""
    for part in line.split(", "):
        if cur and len(cur) + 2 + len(part) > limit:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur}, {part}" if cur else part
    out.append(cur)
    return [clip(x, limit) if len(x) > limit else x for x in out]


class Event(NamedTuple):
    """A clan's running war, raid weekend or Clan Games, and who still has something to do in it."""

    key: str
    end: datetime | None
    pending: list[R.Pending]
    opponent: str | None = None  # the other clan in a war, once its name is known
    below: int = GAMES_GOAL  # Clan Games: the points nobody listed has reached


def default_message(type_: str) -> str:
    """What a reminder says when its leader didn't write anything."""
    return f"Reminder: please {'finish your Clan Games' if type_ == 'games' else 'use your attacks'}!"


def nobody_text(type_: str, accounts: int, role: str, optin: bool) -> str:
    """Why /reminders now pings nobody when only the ``role`` of /reminders config is in the way."""
    one = accounts == 1
    if type_ == "games":
        left = f"{'is' if one else 'are'} still under {GAMES_GOAL:,} points"
    else:
        left = f"still {'has' if one else 'have'} attacks"
    if optin:
        owners = "its owner doesn't have" if one else "none of their owners has"
    else:
        owners = "its owner has" if one else "all their owners have"
    return f"Nobody to ping: {bold_count(accounts, 'account')} {left}, but {owners} {role}."


def _left(type_: str, p: R.Pending) -> str:
    """What someone still has to do, as it stands behind their name."""
    if type_ == "games":
        return f"{p.done:,} points" if p.done else "no points yet"
    return f"{plural(p.left, 'attack')} left"


def _heading(type_: str, clan_name: str, event: Event, listed: int) -> str:
    """The clan, and how many of its accounts are listed below it."""
    clan, accounts = f"{type_icon(type_)} **{_plain(clan_name)}**", bold_count(listed, "account")
    one = listed == 1
    if type_ == "games":
        return f"{clan}\n{accounts} {'is' if one else 'are'} under {event.below:,} points"
    if type_ in WARS:  # each has its own end; a raid weekend and Clan Games end for every clan at once
        clan += f" vs **{_plain(event.opponent)}**" if event.opponent else ""
        clan += f"{SEP}ends {ts(event.end)}"
    return f"{clan}\n{accounts} {'has' if one else 'have'} attacks left"


def build_messages(
    type_: str,
    message: str,
    sections: list[tuple[str, Event]],
    links: Mapping[str, int],
    include_list: bool = True,
    allowed_user: Callable[[int], bool] = lambda uid: True,
    limit: int = 1900,
) -> list[str]:
    """Render reminder text, each piece within Discord's 2,000 characters; nothing when nobody is left
    to list. ``sections``: each clan by name with its event. Linked players are mentioned (grouped per
    Discord user) if ``allowed_user`` lets them; unlinked ones are listed by name. Names are plain text
    (no markdown or mentions)."""
    head = message if len(message) <= DISCORD_LIMIT else clip(message, DISCORD_LIMIT)
    if not include_list:
        return [head]
    body: list[str] = []
    all_linked = True
    for clan_name, event in sections:
        by_user: dict[int, list[str]] = {}
        unlinked: list[str] = []
        for p in event.pending:
            uid = links.get(p.player_tag)
            note = outside_note(ended=False) if p.outside else ""
            entry = f"{_plain(p.name)} ({_left(type_, p)}{note})"
            if uid is None:
                unlinked.append(entry)
            elif allowed_user(uid):
                by_user.setdefault(uid, []).append(entry)
        listed = len(unlinked) + sum(map(len, by_user.values()))
        if not listed:
            continue
        if not body and type_ not in WARS:
            body.append(f"{ICONS['time']} Ends {ts(event.end)}")
        body.append("\n" + _heading(type_, clan_name, event, listed))
        body += [f"<@{uid}> " + ", ".join(accounts) for uid, accounts in by_user.items()]
        if unlinked:
            all_linked = False
            body.append("Not linked: " + ", ".join(unlinked))
    if not body:
        return []
    out: list[str] = []
    cur = head + "\n"
    if len(cur) > limit:  # a long message goes alone, the list after it
        out.append(head)
        cur = ""
    for raw in body:
        for line in _split_list(raw, limit):
            if cur and len(cur) + len(line) + 1 > limit:
                out.append(cur)
                cur = ""
            cur += line + "\n"
    out.append(cur if all_linked else f"{cur}\n{NOT_LINKED_YET}")
    return out


class Reminders(BaseCog):
    reminders = app_commands.Group(name="reminders", description="Attack reminders", guild_only=True)

    async def cog_load(self) -> None:
        self.reminder_loop.start()

    async def cog_unload(self) -> None:
        self.reminder_loop.cancel()

    # ------------------------------------------------------------------ core

    async def _clan_name(self, clan_tag: str) -> str:
        row = await self.db.get_clan_row(clan_tag)
        return row["name"] if row else clan_tag

    async def _active_event(
        self, type_: str, clan_tag: str, now: datetime, filters: R.Filters | None = None
    ) -> Event | None:
        """The clan's active event, with the pending people that ``filters`` let through. Their war type
        narrows Clan War reminders to random, friendly or CWL wars."""
        filters = filters or R.Filters()
        if type_ in WARS:
            war = await R.active_war(
                self.db, clan_tag, cwl=type_ == "cwl", war_type=filters.war_type if type_ == "war" else None
            )
            if war is None or not war["end_time"]:
                return None
            pending = filters.apply(await R.war_pending(self.db, war), type_)
            return Event(f"war:{war['id']}", _dt(war["end_time"]), pending, war["opponent_name"])
        if type_ == "raid":
            raid = await R.active_raid(self.db, clan_tag)
            if raid is None:
                return None
            pending = filters.apply(await R.raid_pending(self.db, clan_tag, raid["start_time"]), type_)
            return Event(f"raid:{clan_tag}:{raid['start_time']}", _dt(raid["end_time"]), pending)
        if type_ == "games":
            window = clan_games(now)
            if not window.contains(now):
                return None
            pending = filters.apply(await R.games_pending(self.db, clan_tag, window.id), type_)
            below = min(GAMES_GOAL, filters.games_below or GAMES_GOAL)
            return Event(f"games:{window.id}:{clan_tag}", window.end, pending, below=below)
        return None

    async def _role_filter(self, guild_id: int, type_: str):
        cfg = await R.get_config(self.db, guild_id, type_)
        guild = self.bot.get_guild(guild_id)
        if cfg is None or guild is None:
            return lambda uid: True
        role_id, optin = cfg["role_id"], cfg["mode"] == "optin"

        def allowed(uid: int) -> bool:
            member = guild.get_member(uid)
            if member is None:
                return not optin
            has = any(r.id == role_id for r in member.roles)
            return has if optin else not has

        return allowed

    async def _posts(
        self,
        guild_id: int,
        type_: str,
        message: str,
        sections: list[tuple[str, Event]],
        include_list: bool = True,
    ) -> list[str]:
        """The messages it takes to remind these clans; none when nobody is left to list."""
        tags = [p.player_tag for _, event in sections for p in event.pending]
        links, allowed = await self.db.links_for_tags(tags), await self._role_filter(guild_id, type_)
        return build_messages(type_, message, sections, links, include_list, allowed)

    async def _send(
        self,
        guild_id: int,
        type_: str,
        channel_id: int,
        message: str,
        sections: list[tuple[str, Event]],
        include_list: bool,
        *,
        once: str,
        until: datetime,
    ) -> bool:
        """``once`` names the reminder, ``until`` is when it's over (see ``send_to_channel``). When it
        takes several messages the first decides whether it went out: trouble with a later one doesn't
        start it over."""
        msgs = await self._posts(guild_id, type_, message, sections, include_list)
        for n, text in enumerate(msgs):
            await send_to_channel(
                self.bot,
                channel_id,
                content=text,
                what=f"{type_} reminder (server {guild_id})",
                once=None if n else once,
                until=until,
            )
        return bool(msgs)

    @keep_running
    @tasks.loop(minutes=1)
    async def reminder_loop(self) -> None:
        if getattr(getattr(self.bot, "collector", None), "in_maintenance", False):
            return  # the API is down: stored attacks may be behind; a reminder waits (before the end)
        linked = await R.server_clans(self.db)
        for rem in await R.all_reminders(self.db):
            if not data_fresh(self.bot, *REMINDER_LOOPS.get(rem["type"], ())):
                continue  # this reminder's data isn't caught up yet: next minute
            filters = R.Filters.from_row(rem)
            for clan_tag in rem["clans"].split():
                if (rem["guild_id"], clan_tag) not in linked:
                    continue  # taken off the server: goes on if it's added again
                now = _now()  # for each: one that Discord can't take holds up those after it
                try:
                    event = await self._active_event(rem["type"], clan_tag, now, filters)
                    if event is None or event.end is None:
                        continue
                    key, end = event.key, event.end
                    sent = await R.was_sent(self.db, rem["id"], key)
                    if not R.is_due(now, end, rem["duration_seconds"], sent):
                        continue
                    await R.mark_sent(self.db, rem["id"], key)
                    if not event.pending and not rem["exclude_participant_list"]:
                        continue
                    try:
                        await self._send(
                            rem["guild_id"],
                            rem["type"],
                            rem["channel_id"],
                            rem["message"],
                            [(await self._clan_name(clan_tag), event)],
                            include_list=not rem["exclude_participant_list"],
                            once=f"reminder {rem['id']} {key}",
                            until=end,
                        )
                    except NOT_SENT:  # due again next minute, or once the bot is back
                        await R.unmark_sent(self.db, rem["id"], key)
                        raise
                except Undelivered:
                    pass
                except Exception:
                    log.exception("Reminder %s failed for %s", rem["id"], clan_tag)

    @reminder_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ commands

    @staticmethod
    def _duration(type_: str, raw: str) -> int:
        try:
            d = R.parse_duration(raw)
        except ValueError as e:
            raise ResolveError(f"`{typed_text(raw)}` isn't a duration. Use e.g. `2h`, `1h30m`, `1d`.") from e
        if d < R.MIN_DURATION:
            raise ResolveError("Reminders must be at least 15 minutes before the end.")
        if d > R.MAX_DURATION[type_]:
            raise ResolveError(f"That's longer than a {TYPE_LABEL[type_]} lasts.")
        return int(d.total_seconds())

    @staticmethod
    def _roles(raw: str) -> list[str] | None:
        try:
            return R.parse_roles(raw)
        except ValueError as e:
            raise ResolveError(
                f"`{typed_text(raw)}` isn't a list of clan roles. Use e.g. `member, elder` or "
                "`co-leader leader`."
            ) from e

    @staticmethod
    def _check_filters(type_: str, f: R.Filters) -> None:
        """Reject filters that don't apply to the reminder type or contradict each other."""
        label = TYPE_LABEL[type_]
        if f.war_type and type_ != "war":
            raise ResolveError(f"`war_type` only applies to Clan War reminders, not {label}.")
        if f.games_below is not None and type_ != "games":
            raise ResolveError(f"`games_below` only applies to Clan Games reminders, not {label}.")
        if f.raid_min_left is not None and type_ != "raid":
            raise ResolveError(f"`raid_min_left` only applies to raid reminders, not {label}.")
        if f.min_th is not None and f.max_th is not None and f.min_th > f.max_th:
            raise ResolveError("`min_th` can't be higher than `max_th`.")

    async def _roles_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Complete the last word of a comma-separated role list."""
        done, _, last = current.rpartition(",")
        prefix = ", ".join(w.strip() for w in done.split(",") if w.strip())
        used = {w.strip().lower() for w in done.split(",")}
        typed = last.strip().lower()
        out = []
        if not prefix and "any".startswith(typed):
            out.append(app_commands.Choice(name="any (no role filter)", value="any"))
        for word in ROLE_WORDS:
            if word in used or not word.startswith(typed):
                continue
            value = f"{prefix}, {word}" if prefix else word
            out.append(app_commands.Choice(name=value, value=value))
        return out[:25]

    @reminders.command(name="create", description="Ping members who still have attacks before an event ends")
    @app_commands.describe(
        type="What to remind about",
        duration="Time left when the reminder fires, e.g. 2h, 1h30m, 1d",
        clans="Clan tags/aliases (space separated); empty = all clans the server has now",
        message="Message to send (default: a short reminder)",
        channel="Channel to post in (default: here)",
        exclude_participant_list="Only send the message, without pinging members",
        **FILTER_HELP,
    )
    @app_commands.choices(type=TYPE_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(clan_roles=_roles_autocomplete, clans=clans_autocomplete)
    @manager("bot")
    async def create(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        duration: str,
        message: app_commands.Range[str, 1, MESSAGE_LIMIT] | None = None,
        clans: str | None = None,
        channel: discord.TextChannel | None = None,
        exclude_participant_list: bool = False,
        min_th: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        max_th: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        clan_roles: str | None = None,
        war_type: app_commands.Choice[str] | None = None,
        games_below: app_commands.Range[int, 1, cap_repo.GAMES_PLAYER_CAP] | None = None,
        raid_min_left: app_commands.Range[int, 1, MAX_RAID_ATTACKS] | None = None,
    ) -> None:
        seconds = self._duration(type.value, duration)
        roles = self._roles(clan_roles) if clan_roles else None
        filters = R.Filters(
            min_th=min_th,
            max_th=max_th,
            clan_roles=frozenset(roles) if roles else None,
            war_type=war_type.value if war_type and war_type.value != "any" else None,
            games_below=games_below,
            raid_min_left=raid_min_left,
        )
        self._check_filters(type.value, filters)
        tags = await resolve_clans(interaction, clans)
        check_can_post(interaction, channel, embeds=False)
        target = channel or interaction.channel
        rid = await R.create_reminder(
            self.db,
            interaction.guild_id,
            type.value,
            tags,
            seconds,
            message or default_message(type.value),
            target.id,
            exclude_participant_list,
            interaction.user.id,
            filters,
        )
        lines = [
            f"Reminder `#{rid}` created: {type_icon(type.value)} **{type.name}**, "
            f"**{R.format_duration(seconds)}** before the end, in {target.mention} for "
            f"**{len(tags)}** clan(s)."
        ]
        if desc := filters.describe():
            lines.append(f"Only pinging: {desc}")
        linked, members = await self.db.count_linked(tags)
        if linked < members and not exclude_participant_list:
            lines.append(
                f"Only linked accounts can be pinged: **{linked}** of {plural(members, 'member')} so far, "
                "the others are listed by name. Members link themselves with `/link create`."
            )
        await interaction.response.send_message(embed=ok_embed("\n".join(lines)), ephemeral=True)

    @reminders.command(name="list", description="List reminders")
    @app_commands.choices(type=TYPE_CHOICES)
    async def list_(
        self, interaction: discord.Interaction, type: app_commands.Choice[str] | None = None
    ) -> None:
        rows = await R.list_reminders(self.db, interaction.guild_id, type.value if type else None)
        names = {
            r["clan_tag"]: r["name"] or r["alias"]
            for r in await self.db.get_guild_clan_rows(interaction.guild_id)
        }
        removed = {t for r in rows for t in r["clans"].split()} - names.keys()
        for tag in removed:
            clan = await self.db.get_clan_row(tag)
            names[tag] = clan["name"] if clan else None
        # Whole reminders, a blank line between.
        blocks = [reminder_block(r, names, removed) + "\n" for r in rows]
        closed = await closed_channels(self.bot, [r["channel_id"] for r in rows], embeds=False)
        embeds = list_embeds(
            f"Reminders ({len(rows)})" if rows else "Reminders",
            blocks,
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No reminders. Use `/reminders create`.",
            notes=closed_lines(closed),
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    @reminders.command(name="edit", description='Edit a reminder (0 or "any" clears a filter)')
    @app_commands.describe(
        id="Reminder number from /reminders list",
        duration="Time left when the reminder fires, e.g. 2h, 1h30m, 1d",
        message="Message to send",
        channel="Channel to post in",
        clans="Clan tags/aliases (space separated)",
        min_th="Only ping members at this Town Hall or above (0 = no limit)",
        max_th="Only ping members at this Town Hall or below (0 = no limit)",
        clan_roles="Clan roles to ping, e.g. member, elder (any = all roles)",
        war_type=FILTER_HELP["war_type"],
        games_below="Clan Games reminders: only ping members below this many points (0 = off)",
        raid_min_left="Raid reminders: only ping members with at least N attacks left (0 = off)",
    )
    @app_commands.choices(war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(clan_roles=_roles_autocomplete, clans=clans_autocomplete)
    @manager("bot")
    async def edit(
        self,
        interaction: discord.Interaction,
        id: int,
        duration: str | None = None,
        message: app_commands.Range[str, 1, MESSAGE_LIMIT] | None = None,
        channel: discord.TextChannel | None = None,
        clans: str | None = None,
        min_th: app_commands.Range[int, 0, MAX_TOWN_HALL] | None = None,
        max_th: app_commands.Range[int, 0, MAX_TOWN_HALL] | None = None,
        clan_roles: str | None = None,
        war_type: app_commands.Choice[str] | None = None,
        games_below: app_commands.Range[int, 0, cap_repo.GAMES_PLAYER_CAP] | None = None,
        raid_min_left: app_commands.Range[int, 0, MAX_RAID_ATTACKS] | None = None,
    ) -> None:
        rem = await R.get_reminder(self.db, interaction.guild_id, id)
        if rem is None:
            raise ResolveError(f"No reminder #{id}.")

        def num(v: int | None):  # None: unchanged, 0: clear
            return None if v is None else (R.CLEAR if v == 0 else v)

        roles = self._roles(clan_roles) if clan_roles else None
        wtype = war_type.value if war_type else None
        changes = {
            "min_th": num(min_th),
            "max_th": num(max_th),
            "clan_roles": None if not clan_roles else (" ".join(roles) if roles else R.CLEAR),
            "war_type": None if wtype is None else (R.CLEAR if wtype == "any" else wtype),
            "games_below": num(games_below),
            "raid_min_left": num(raid_min_left),
        }
        merged = R.Filters.from_row(rem).columns()
        merged.update({k: (None if v is R.CLEAR else v) for k, v in changes.items() if v is not None})
        self._check_filters(rem["type"], R.Filters.from_row(merged))
        if channel is not None:
            check_can_post(interaction, channel, embeds=False)
        ok = await R.update_reminder(
            self.db,
            interaction.guild_id,
            id,
            duration_seconds=self._duration(rem["type"], duration) if duration else None,
            message=message,
            channel_id=channel.id if channel else None,
            clans=" ".join(await resolve_clans(interaction, clans)) if clans else None,
            **changes,
        )
        await interaction.response.send_message(
            embed=ok_embed(f"Reminder `#{id}` updated.") if ok else fail_embed("Nothing to change."),
            ephemeral=True,
        )

    @reminders.command(name="delete", description="Delete a reminder")
    @manager("bot")
    async def delete(self, interaction: discord.Interaction, id: int) -> None:
        ok = await R.delete_reminder(self.db, interaction.guild_id, id)
        await interaction.response.send_message(
            embed=ok_embed(f"Deleted reminder `#{id}`.") if ok else fail_embed(f"No reminder `#{id}`."),
            ephemeral=True,
        )

    @reminders.command(name="now", description="Ping members with remaining attacks right now")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.autocomplete(clans=clans_autocomplete)
    @manager("bot")
    async def now(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        message: app_commands.Range[str, 1, MESSAGE_LIMIT] | None = None,
        clans: str | None = None,
    ) -> None:
        tags = await resolve_clans(interaction, clans)
        await interaction.response.defer()
        now = datetime.now(UTC)
        sections = []
        for tag in tags:
            if event := await self._active_event(type.value, tag, now):
                sections.append((await self._clan_name(tag), event))
        if not sections:
            raise ResolveError(f"No active {type.name} for those clans.")
        accounts = sum(len(event.pending) for _, event in sections)
        if not accounts:
            await answer_privately(interaction, ok_embed("Everyone is done. 🎉"))
            return
        message = message or default_message(type.value)
        msgs = await self._posts(interaction.guild_id, type.value, message, sections)
        if not msgs:  # accounts are left, so it's the role that keeps all of them out
            cfg = await R.get_config(self.db, interaction.guild_id, type.value)
            role, optin = f"<@&{cfg['role_id']}>", cfg["mode"] == "optin"
            raise ResolveError(nobody_text(type.value, accounts, role, optin))
        for text in msgs:
            await interaction.followup.send(text, allowed_mentions=PING_MENTIONS)

    @reminders.command(name="config", description="Limit who gets pinged with a role")
    @app_commands.choices(type=TYPE_CHOICES, mode=MODE_CHOICES)
    @manager("bot")
    async def config(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        role: discord.Role | None = None,
        mode: app_commands.Choice[str] | None = None,
    ) -> None:
        if role is None:
            await R.set_config(self.db, interaction.guild_id, type.value, None, "optin")
            await interaction.response.send_message(
                embed=ok_embed(f"**{type.name}** reminders ping everyone."), ephemeral=True
            )
            return
        m = mode.value if mode else "optin"
        await R.set_config(self.db, interaction.guild_id, type.value, role.id, m)
        verb = "only members with" if m == "optin" else "everyone except members with"
        await interaction.response.send_message(
            embed=ok_embed(f"**{type.name}** reminders will ping {verb} {role.mention}."), ephemeral=True
        )


async def setup(bot) -> None:
    await bot.add_cog(Reminders(bot))
