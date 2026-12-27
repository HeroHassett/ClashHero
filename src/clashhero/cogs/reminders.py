"""Reminders for war, CWL, raid weekend and Clan Games."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import coc
import discord
from discord import app_commands
from discord.ext import tasks
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    BaseCog,
    ChannelOrThread,
    answer_privately,
    cant_ping_line,
    check_can_ping,
    check_can_post,
    closed_channels,
    closed_lines,
    keep_running,
    picked_or_here,
    private_log_line,
    send_embeds,
)
from clashhero.cogs._live_embeds import RAID_STARTER, games_since_line, raid_not_started
from clashhero.cogs._log_embeds import outside_note
from clashhero.cogs._options import CHANNEL_OPTION, CLANS_OPTION
from clashhero.cogs._war_embeds import bold_count, plural
from clashhero.constants import MAX_TOWN_HALL
from clashhero.db.database import Row
from clashhero.repos import capital as cap_repo
from clashhero.repos import reminders as R
from clashhero.repos.capital import GAMES_GOAL
from clashhero.repos.war import private_war_logs
from clashhero.services.outbox import NOT_SENT, Undelivered, not_on_server, send_to_channel
from clashhero.utils.checks import manager
from clashhero.utils.fmt import clip, data_fresh, guild_color, plain_name, shown_name, ts, typed_text
from clashhero.utils.resolve import ResolveError, clans_autocomplete, resolve_clans
from clashhero.utils.seasons import Window, clan_games, next_clan_games, raid_weekend
from clashhero.utils.style import ICONS, SEP, chip, list_embeds, ok_embed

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
    app_commands.Choice(name="Everyone: no role", value="everyone"),
]
WAR_TYPE_CHOICES = [
    app_commands.Choice(name="Any regular war (random or friendly)", value="any"),
    app_commands.Choice(name="Random wars only", value="random"),
    app_commands.Choice(name="Friendly wars only", value="friendly"),
    app_commands.Choice(name="CWL rounds", value="cwl"),
]
REMINDER_OPTION = "Reminder number from /reminders list"
ROLE_WORDS = ("member", "elder", "co-leader", "leader")
USUAL_HOURS = {  # before the end: what the time of a reminder is usually
    "war": (12, 6, 4, 2, 1, 0.5),
    "cwl": (12, 6, 3, 2, 1, 0.5),
    "raid": (48, 24, 12, 6, 3, 1),
    "games": (72, 48, 24, 12, 6, 3),
}
MESSAGE_LIMIT = 1000  # characters of a reminder's own message: the pings fill the rest of 2,000
DISCORD_LIMIT = 2000  # characters in a Discord message
CLANS_LISTED = 100  # for one reminder, at most: with all of them its answer may not fit in an embed
PING_MENTIONS = discord.AllowedMentions(everyone=False, roles=True, users=True)
NOT_LINKED_YET = "-# Not linked yet? `/link create` gets you pinged."
WARS = ("war", "cwl")
NOT_EVERYONE = "-# I never ping @everyone. To reach members who aren't linked, put a role in the text."
ROLE_GONE = "The role it was limited to is gone, so nobody is pinged. Pick another with `/reminders config`."
FILTER_HELP = {
    "min_th": "Only ping members at this Town Hall or above (default: any)",
    "max_th": "Only ping members at this Town Hall or below (default: any)",
    "clan_roles": "Clan roles to ping, e.g. member, elder (default: all)",
    "war_type": "Clan War reminders: which wars (default: regular and friendly wars)",
    "games_below": (
        f"Clan Games reminders: only ping members below this many points (default: {GAMES_GOAL:,})"
    ),
    "raid_min_left": "Raid reminders: only ping members with at least this many attacks left (default: 1)",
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


def reminder_block(
    r,
    names: Mapping[str, str] | None = None,
    removed: Collection[str] = frozenset(),
    when: str = "",
    role: str = "",
) -> str:
    """One reminder as the list and every answer show it: what it's about, its time and ``when`` it
    goes out next, channel and clans (by name when ``names`` has them, marked when the server
    ``removed`` them), then the message and whom it's for as quotes, with the ``role`` that decides."""
    type_, filters, names = r["type"], R.Filters.from_row(r), names or {}
    time = f"{ICONS['time']} **{R.format_duration(r['duration_seconds'])}** before the end"
    tags = (r["clans"] or "").split()
    clans = ", ".join(
        (f"**{escape_markdown(names[t])}**" if names.get(t) else chip(t))
        + (" (removed)" if t in removed else "")
        for t in tags[:CLANS_LISTED]
    )
    if len(tags) > CLANS_LISTED:
        clans += f" and {len(tags) - CLANS_LISTED} more"
    quotes = [clip(" ".join((r["message"] or "").split()), 80)]  # one line, whole characters
    if r["exclude_participant_list"]:
        waits_for = filters.waits_for(type_)
        quotes += ["Only this message, no names or pings", waits_for and f"Goes out while {waits_for}"]
    else:
        desc = filters.describe()
        quotes += [desc and f"Only: {desc}", role]
    lines = [
        f"`#{r['id']}` {type_icon(type_)} **{TYPE_LABEL.get(type_, type_)}**",
        SEP.join(x for x in (time, when) if x),
        SEP.join(x for x in (f"<#{r['channel_id']}>", clans) if x),
        *(f"> {x}" for x in quotes if x),
    ]
    return "\n".join(lines)


def pinged(guild: discord.Guild, cfg: Row | None) -> str:
    """Whom the role of /reminders config leaves to ping: "only members with @Role"."""
    if cfg is None:
        return "everyone"
    role, optin = guild.get_role(cfg["role_id"]), cfg["mode"] == "optin"
    if role is None:  # deleted in Discord: nobody has it any more
        return "nobody" if optin else "everyone"
    return f"{'only' if optin else 'everyone except'} members with {role.mention}"


class Event(NamedTuple):
    """A clan's running war, raid weekend or Clan Games."""

    key: str
    end: datetime
    pending: Callable[[], Awaitable[list[R.Pending]]]  # reads who still has something to do in it
    opponent: str | None = None  # the other clan in a war, once its name is known
    goal: int = GAMES_GOAL  # Clan Games: the points nobody listed has reached
    games: Window | None = None


class Section(NamedTuple):
    """A clan's part of a reminder."""

    clan: str
    event: Event
    pending: list[R.Pending]  # who it's for: they still have something to do
    note: str = ""  # small print below their names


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


def _unseen_lines(clans: list[str]) -> list[str]:
    """What a leader has to know when these clans' wars can't be seen."""
    return [f"{ICONS['warning']} {private_log_line(clans)}"] if clans else []


def _ends(event: Event) -> str:
    return f"{ICONS['time']} Ends {ts(event.end)}\n"


def _heading(type_: str, section: Section) -> str:
    clan, event = f"{type_icon(type_)} **{plain_name(section.clan)}**", section.event
    if type_ not in WARS:
        return f"{clan}\n"
    # Each war has its own end; a raid weekend and Clan Games end for every clan at once.
    return clan + (f" vs **{plain_name(event.opponent)}**" if event.opponent else "") + f"\n{_ends(event)}"


def _groups(type_: str, section: Section) -> list[tuple[str, list[R.Pending]]]:
    """Whoever has the same left stands under one heading, so that it isn't said behind every name."""
    if type_ == "games":
        some = sorted((p for p in section.pending if p.done), key=lambda p: -p.done)
        none = [p for p in section.pending if not p.done]
        return [(f"Under {section.event.goal:,} points", some), ("No points yet", none)]
    left = sorted({p.left for p in section.pending}, reverse=True)
    return [(f"{plural(n, 'attack')} left", [p for p in section.pending if p.left == n]) for n in left]


def _name_lines(
    type_: str,
    pending: list[R.Pending],
    links: Mapping[str, int],
    allowed_user: Callable[[int], bool],
    absent: Collection[int],
) -> list[tuple[str, list[str]]]:
    """A line for each person to ping, with their accounts, then who can't be pinged: what it begins
    with, and the names."""
    by_user: dict[int, list[str]] = {}
    unlinked, away = [], []
    for p in pending:
        uid, name = links.get(p.player_tag), plain_name(p.name, p.player_tag)
        if type_ == "games" and p.done:
            name += f" {p.done:,}"
        if p.outside:
            name += outside_note(ended=False, brackets=True)
        if uid is None:
            unlinked.append(name)
        elif allowed_user(uid):
            (away if uid in absent else by_user.setdefault(uid, [])).append(name)
    lines = [(f"<@{uid}> ", names) for uid, names in by_user.items()]
    lines += [("Not linked: ", unlinked), ("Not on this server: ", away)]
    return [(start, names) for start, names in lines if names]


def _split_lines(lines: list[tuple[str, list[str]]], limit: int) -> list[str]:
    """These lines as text: one that's longer than ``limit`` becomes several that begin alike."""
    out: list[str] = []
    for start, (first, *others) in lines:
        out.append(start + first)
        for name in others:
            if len(out[-1]) + len(name) + 3 > limit:
                out.append(start + name)
            else:
                out[-1] += f", {name}"
    return [f"{line}\n" for line in out]


def build_messages(
    type_: str,
    message: str,
    sections: list[Section],
    links: Mapping[str, int],
    include_list: bool = True,
    allowed_user: Callable[[int], bool] = lambda uid: True,
    absent: Collection[int] = frozenset(),
    limit: int = 1900,
) -> list[str]:
    """Render reminder text, each piece within Discord's 2,000 characters; nothing when nobody is left
    to remind. Linked players are mentioned (grouped per Discord user) if ``allowed_user`` lets them and
    they aren't ``absent`` from the server; the others are listed by name. Names are plain text (no
    markdown or mentions), and every piece says whose names it has."""
    sections = [s for s in sections if s.pending]
    if not sections:
        return []
    head = message if len(message) <= DISCORD_LIMIT else clip(message, DISCORD_LIMIT)
    if not include_list:
        return [head]
    out: list[str] = []
    cur, anybody = head + "\n", False
    if len(cur) > limit:  # a long message goes alone, the list after it
        out.append(head)
        cur = ""
    if type_ not in WARS:
        cur += _ends(sections[0].event)
    for section in sections:
        clan, begun = _heading(type_, section), False
        room = limit - len(section.note)  # it stands right below the clan's names, wherever they end
        for title, pending in _groups(type_, section):
            lines = _name_lines(type_, pending, links, allowed_user, absent)
            above = f"**{title} ({sum(len(names) for _, names in lines)})**\n"
            for line in _split_lines(lines, room - len(clan) - len(above)):
                text = ("" if begun else f"\n{clan}") + above + line
                if cur and len(cur) + len(text) > room:
                    out.append(cur)
                    cur, text = "", clan + (above or f"**{title}**\n") + line
                cur += text
                begun, above = True, ""
        if section.note and begun:
            cur += f"{section.note}\n"
        anybody = anybody or begun
    if not anybody:
        return []
    all_linked = all(p.player_tag in links for s in sections for p in s.pending)
    out.append(cur if all_linked else f"{cur}\n{NOT_LINKED_YET}")
    return [text.strip("\n") for text in out]


# ------------------------------------------------------------------ what Discord suggests while typing


def time_in_words(left: timedelta) -> str:
    """ "1 day 12 hours before the end" """
    hours, minutes = divmod(int(left.total_seconds()) // 60, 60)
    parts = (hours // 24, "day"), (hours % 24, "hour"), (minutes, "minute")
    return " ".join(plural(n, word) for n, word in parts if n) + " before the end"


async def time_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """The usual times for the reminder's type, after the one that was typed if it can have that."""
    chosen, typed = interaction.namespace, " ".join(current.lower().split())
    type_, number = getattr(chosen, "type", None), getattr(chosen, "id", None)
    if isinstance(number, int):  # /reminders edit: the reminder has its type already
        rem = await R.get_reminder(interaction.client.db, interaction.guild_id, number)
        type_ = rem and rem["type"]
    if type_ not in USUAL_HOURS:
        type_ = "war"  # none chosen yet: its times fit into every event
    times = [timedelta(hours=h) for h in USUAL_HOURS[type_]]
    times = [t for t in times if typed in time_in_words(t)]
    try:
        times.insert(0, R.parse_duration(typed))
    except ValueError:
        pass
    return [
        app_commands.Choice(name=time_in_words(t), value=R.format_duration(int(t.total_seconds())))
        for t in dict.fromkeys(times)
        if R.MIN_DURATION <= t <= R.MAX_DURATION[type_]
    ]


async def reminder_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[int]]:
    """The server's reminders with every typed word in their line, first the one whose number it is."""
    db, words = interaction.client.db, current.casefold().split()
    here = await db.get_guild_clan_rows(interaction.guild_id)
    names = {r["clan_tag"]: shown_name(r["name"], r["clan_tag"]) for r in here}
    out = []
    for r in await R.list_reminders(db, interaction.guild_id):
        line = SEP.join(
            (
                f"#{r['id']} {TYPE_LABEL.get(r['type'], r['type'])}",
                f"{R.format_duration(r['duration_seconds'])} before the end",
                ", ".join(names.get(t, t) for t in r["clans"].split()),
            )
        )
        if all(word in line.casefold() for word in words):
            shown = line if len(line) <= 100 else line[:99] + "…"
            out.append(app_commands.Choice(name=shown, value=r["id"]))
    number = current.strip().lstrip("#")
    return sorted(out, key=lambda choice: str(choice.value) != number)[:25]


class Reminders(BaseCog):
    reminders = app_commands.Group(name="reminders", description="Attack reminders", guild_only=True)

    async def cog_load(self) -> None:
        self.reminder_loop.start()

    async def cog_unload(self) -> None:
        self.reminder_loop.cancel()

    # ------------------------------------------------------------------ core

    async def _clan_name(self, clan_tag: str) -> str:
        row = await self.db.get_clan_row(clan_tag)
        return shown_name(row["name"] if row else None, clan_tag)

    async def _active_event(
        self, type_: str, clan_tag: str, now: datetime, filters: R.Filters | None = None
    ) -> Event | None:
        """The clan's running event. The war type in ``filters`` narrows Clan War reminders to random,
        friendly or CWL wars, and their points are the goal of Clan Games."""
        filters, event = filters or R.Filters(), None
        if type_ in WARS:
            war = await R.active_war(
                self.db, clan_tag, cwl=type_ == "cwl", war_type=filters.war_type if type_ == "war" else None
            )
            hidden = war is not None and await self._hidden(type_, filters.war_type, [clan_tag])
            if war is not None and war["end_time"] and not hidden:
                opponent = war["opponent_name"] and shown_name(war["opponent_name"], war["opponent_tag"])
                key, end = f"war:{war['id']}", _dt(war["end_time"])
                event = Event(key, end, lambda: R.war_pending(self.db, war), opponent)
        elif type_ == "raid":
            raid = await R.active_raid(self.db, clan_tag)
            if raid is not None:
                start, end = raid["start_time"], _dt(raid["end_time"])
                event = Event(
                    f"raid:{clan_tag}:{start}", end, lambda: R.raid_pending(self.db, clan_tag, start)
                )
        elif type_ == "games" and (games := clan_games(now)).contains(now):
            goal = filters.games_below or GAMES_GOAL
            event = Event(
                f"games:{games.id}:{clan_tag}",
                games.end,
                lambda: R.games_pending(self.db, clan_tag, games.id, goal),
                goal=goal,
                games=games,
            )
        return event if event is not None and now < event.end else None

    async def _running_events(self, type_: str, clan_tags: list[str], now: datetime) -> dict[str, Event]:
        """The running events of these clans, for a reminder that goes out now. The bot reads raids every
        ten minutes and a leader may just have started one, so the game is asked about the clans that
        aren't in the Raid Weekend yet."""
        events = {tag: await self._active_event(type_, tag, now) for tag in clan_tags}
        others = [tag for tag, event in events.items() if event is None]
        if type_ == "raid" and others and raid_weekend(now).contains(now):
            answered = await self.collector.refresh_raids_now(others)
            events |= {tag: await self._active_event(type_, tag, now) for tag in others}
            if not answered and not any(events.values()):  # one of them may be on, then
                self._check_fresh(type_)  # maintenance that has just begun has words of its own
                raise coc.GatewayError()
        return {tag: event for tag, event in events.items() if event is not None}

    async def _hidden(self, type_: str, war_type: str | None, clan_tags: list[str]) -> list[str]:
        """Those clans whose wars this reminder can't see, because their war log is private: attacks from
        before that say nothing about who's left. Whether it hides CWL rounds too isn't known."""
        if type_ != "war" or war_type == "cwl":
            return []
        private = await private_war_logs(self.db, clan_tags)
        return [t for t in clan_tags if t in private]

    async def _section(
        self, type_: str, clan_tag: str, event: Event, filters: R.Filters | None = None
    ) -> Section:
        """What a reminder says about the clan: who ``filters`` let through of those with something left."""
        pending, note = (filters or R.Filters()).apply(await event.pending(), type_), ""
        if event.games is not None and pending:
            since = await cap_repo.games_counted_since(self.db, clan_tag, event.games.id)
            note = games_since_line(event.games, since)
        return Section(await self._clan_name(clan_tag), event, pending, note)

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

    async def _posts(self, rem: Mapping[str, Any], sections: list[Section]) -> list[str]:
        """The messages it takes to remind these clans; none when nobody is left to remind."""
        guild_id, include_list = rem["guild_id"], not rem["exclude_participant_list"]
        tags = [p.player_tag for s in sections for p in s.pending] if include_list else []
        links, allowed = await self.db.links_for_tags(tags), await self._role_filter(guild_id, rem["type"])
        absent = await not_on_server(self.bot.get_guild(guild_id), links.values())
        return build_messages(rem["type"], rem["message"], sections, links, include_list, allowed, absent)

    async def _due(self, rem: Row, clan_tags: list[str]) -> list[list[Section]]:
        """The clans it's time to remind. Those whose events end together share a post."""
        type_, filters, together = rem["type"], R.Filters.from_row(rem), {}
        for clan_tag in dict.fromkeys(clan_tags):
            try:
                now = _now()
                event = await self._active_event(type_, clan_tag, now, filters)
                if event is None:
                    continue
                sent = await R.was_sent(self.db, rem["id"], event.key)
                if R.is_due(now, event.end, rem["duration_seconds"], sent):
                    section = await self._section(type_, clan_tag, event, filters)
                    together.setdefault(event.end, []).append(section)
            except Exception:
                log.exception("Reminder %s failed for %s", rem["id"], clan_tag)
        return list(together.values())

    async def _remind(self, rem: Row, sections: list[Section]) -> None:
        """Post a reminder once for these clans. Discord knows it by all of their events, and it's of no
        use when they're over. When it takes several messages the first decides whether it went out:
        trouble with a later one doesn't start it over. A restart does, but repeats none that is out."""
        keys, end = [s.event.key for s in sections], sections[0].event.end
        name = f"reminder {rem['id']} {' '.join(keys)}"
        msgs = await self._posts(rem, sections)
        await R.mark_sent(self.db, rem["id"], *keys)
        try:
            for n, text in enumerate(msgs):
                await send_to_channel(
                    self.bot,
                    rem["channel_id"],
                    content=text,
                    what=f"{rem['type']} reminder (server {rem['guild_id']})",
                    once=None if n else name,
                    known_as=f"{name} {n}",
                    until=end,
                )
        except NOT_SENT:  # due again next minute, or once the bot is back
            await R.unmark_sent(self.db, rem["id"], *keys)
            raise

    @keep_running
    @tasks.loop(minutes=1)
    async def reminder_loop(self) -> None:
        if getattr(getattr(self.bot, "collector", None), "in_maintenance", False):
            return  # the API is down: stored attacks may be behind; a reminder waits (before the end)
        linked = await R.server_clans(self.db)
        for rem in await R.all_reminders(self.db):
            if not data_fresh(self.bot, *REMINDER_LOOPS.get(rem["type"], ())):
                continue  # this reminder's data isn't caught up yet: next minute
            # A clan that was taken off the server: goes on if it's added again.
            clan_tags = [t for t in rem["clans"].split() if (rem["guild_id"], t) in linked]
            for sections in await self._due(rem, clan_tags):
                try:
                    await self._remind(rem, sections)
                except Undelivered:
                    pass
                except Exception:
                    log.exception("Reminder %s failed for %s", rem["id"], [s.clan for s in sections])

    @reminder_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ what a leader sees of one

    async def _next(self, rem: Row, clan_tags: list[str]) -> str:
        """When a reminder goes out next, as far as that's known: for the event that's on it may be out
        already, or have nobody left to remind."""
        for sections in await self._due(rem, clan_tags):
            if await self._posts(rem, sections):
                fresh = data_fresh(self.bot, *REMINDER_LOOPS[rem["type"]])
                return "goes out now" if fresh else "goes out once the game can be read again"
        type_, now, ahead = rem["type"], _now(), []
        if type_ in WARS:
            kind = "cwl" if type_ == "cwl" else rem["war_type"]
            wars = await R.wars_ahead(self.db, clan_tags, now, kind)
            if not wars:
                return {None: "no war now", "cwl": "no CWL now"}.get(kind, f"no {kind} war now")
            ahead = [Window(w["id"], _dt(w["start_time"]) or now, _dt(w["end_time"])) for w in wars]
        elif type_ == "raid":
            ahead = [raid_weekend(now), raid_weekend(now + timedelta(days=7))]
        elif type_ == "games":
            ahead = [clan_games(now), next_clan_games(clan_games(now))]
        # Not before the event itself: a friendly war can be shorter than a reminder's time.
        times = [max(e.start, e.end - timedelta(seconds=rem["duration_seconds"])) for e in ahead]
        coming = [at for at in times if at > now]
        return f"next {ts(min(coming))}" if coming else ""

    async def _blocks(
        self, interaction: discord.Interaction, rows: list[Row], *, gone: bool = False
    ) -> tuple[list[str], list[str]]:
        """Each reminder as the list and every answer show it, and a line on the clans whose wars they
        wait for in vain. ``gone``: they don't go out any more."""
        guild_id = interaction.guild_id
        here = await self.db.get_guild_clan_rows(guild_id)
        names = {r["clan_tag"]: shown_name(r["name"], r["alias"] or "") for r in here}
        removed = {t for r in rows for t in r["clans"].split()} - names.keys()
        for tag in removed:
            clan = await self.db.get_clan_row(tag)
            names[tag] = shown_name(clan["name"] if clan else None, "")
        blocks, unseen = [], {}
        for r in rows:
            clan_tags = [t for t in r["clans"].split() if t not in removed]
            hidden = await self._hidden(r["type"], r["war_type"], clan_tags)
            unseen |= {t: escape_markdown(names[t] or t) for t in hidden}
            clan_tags = [t for t in clan_tags if t not in hidden]
            when = await self._next(r, clan_tags) if clan_tags and not gone else ""
            role = pinged(interaction.guild, await R.get_config(self.db, guild_id, r["type"]))
            role = {"everyone": "", "nobody": ROLE_GONE}.get(role, role.capitalize())
            blocks.append(reminder_block(r, names, removed, when, role))
        return blocks, _unseen_lines(list(unseen.values()))

    async def _answer(
        self, interaction: discord.Interaction, done: str, rem: Row, *notes: str, gone: bool = False
    ) -> None:
        """Tell the leader what was done, with all that's set in the reminder, and ``notes`` on it."""
        [block], unseen = await self._blocks(interaction, [rem], gone=gone)
        text = "\n\n".join([f"Reminder {done}:\n{block}", *(() if gone else unseen), *notes])
        await interaction.response.send_message(embed=ok_embed(text), ephemeral=True)

    def _not_pinged(self, interaction: discord.Interaction, rem: Row) -> list[str]:
        """A line for whatever stands in a reminder's text like a ping and isn't one."""
        text, lines = rem["message"], []
        if any(x in text for x in ("@everyone", "@here", f"<@&{interaction.guild_id}>")):
            lines.append(NOT_EVERYONE)
        channel, muted = self.bot.get_channel(rem["channel_id"]), []
        for role_id in dict.fromkeys(map(int, re.findall(r"<@&(\d+)>", text))):
            role = interaction.guild.get_role(role_id)
            if role and role_id != interaction.guild_id and check_can_ping(interaction, role, channel):
                muted.append(role)
        return [*lines, cant_ping_line(muted)] if muted else lines

    # ------------------------------------------------------------------ commands

    async def _reminder(self, interaction: discord.Interaction, id: int) -> Row:
        rem = await R.get_reminder(self.db, interaction.guild_id, id)
        if rem is None:
            raise ResolveError(f"No reminder `#{id}`.")
        return rem

    def _check_fresh(self, type_: str) -> None:
        """Nobody is pinged from old data, as in the loop: who has attacked since isn't known."""
        if data_fresh(self.bot, *REMINDER_LOOPS[type_]):
            return
        col = self.collector
        if not col.in_maintenance:
            raise ResolveError("I'm still catching up. Try again in a few minutes.")
        # The game's own answer: every command has the same words for it.
        raise (coc.Forbidden if col.refused else coc.GatewayError if col.outage else coc.Maintenance)()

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

    @reminders.command(
        name="create",
        description="Ping members before an event ends, if they have attacks (or Clan Games points) left",
    )
    @app_commands.describe(
        type="What to remind about",
        duration="How long before the end to remind, e.g. 2h, 1h30m, 1d",
        message="Message to send (default: a short reminder)",
        clans="Clan tags or aliases (default: all clans the server has now), separated by spaces",
        channel=CHANNEL_OPTION,
        exclude_participant_list="Only send the message, without names and pings (default: no)",
        **FILTER_HELP,
    )
    @app_commands.choices(type=TYPE_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(
        duration=time_autocomplete, clan_roles=_roles_autocomplete, clans=clans_autocomplete
    )
    @manager("bot")
    async def create(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        duration: str,
        message: app_commands.Range[str, 1, MESSAGE_LIMIT] | None = None,
        clans: str | None = None,
        channel: ChannelOrThread | None = None,
        exclude_participant_list: bool = False,
        min_th: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        max_th: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        clan_roles: str | None = None,
        war_type: app_commands.Choice[str] | None = None,
        games_below: app_commands.Range[int, 1, cap_repo.GAMES_PLAYER_CAP] | None = None,
        raid_min_left: app_commands.Range[int, 1, R.RAID_BASE_ATTACKS] | None = None,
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
        target = await picked_or_here(interaction, channel)
        check_can_post(interaction, channel, embeds=False)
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
        rem = await self._reminder(interaction, rid)
        notes = self._not_pinged(interaction, rem)
        linked, members = await self.db.count_linked(tags)
        if linked < members and not exclude_participant_list:
            notes.append(
                f"Only linked accounts can be pinged: **{linked}** of {plural(members, 'member')} so far, "
                "the others are listed by name. Members link themselves with `/link create`."
            )
        await self._answer(interaction, "created", rem, *notes)

    @reminders.command(name="list", description="List this server's reminders")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.describe(type="Only this kind (default: all)")
    async def list_(
        self, interaction: discord.Interaction, type: app_commands.Choice[str] | None = None
    ) -> None:
        await interaction.response.defer(ephemeral=True)  # many reminders for many clans take a while
        rows = await R.list_reminders(self.db, interaction.guild_id, type.value if type else None)
        blocks, unseen = await self._blocks(interaction, rows)
        closed = await closed_channels(self.bot, [r["channel_id"] for r in rows], embeds=False)
        embeds = list_embeds(
            f"Reminders ({len(rows)})" if rows else "Reminders",
            [f"{block}\n" for block in blocks],  # whole reminders, a blank line between
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No reminders. Use `/reminders create`.",
            notes=[*closed_lines(closed), *unseen],
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    @reminders.command(name="edit", description='Edit a reminder (0 or "any" clears a filter)')
    @app_commands.describe(
        id=REMINDER_OPTION,
        duration="How long before the end to remind, e.g. 2h, 1h30m, 1d (default: no change)",
        message="Message to send (default: no change)",
        channel="Channel or thread to post in (default: no change)",
        clans="Clan tags or aliases (default: no change), separated by spaces",
        exclude_participant_list="Only send the message, without names and pings (default: no change)",
        min_th="Only ping members at this Town Hall or above (0 = any; default: no change)",
        max_th="Only ping members at this Town Hall or below (0 = any; default: no change)",
        clan_roles="Clan roles to ping, e.g. member, elder ('any' = all roles; default: no change)",
        war_type="Clan War reminders: which wars (default: no change)",
        games_below=(
            "Clan Games reminders: only ping members below this many points "
            f"(0 = {GAMES_GOAL:,}; default: no change)"
        ),
        raid_min_left=(
            "Raid reminders: only ping members with at least this many attacks left "
            "(0 = any; default: no change)"
        ),
    )
    @app_commands.choices(war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(
        id=reminder_autocomplete,
        duration=time_autocomplete,
        clan_roles=_roles_autocomplete,
        clans=clans_autocomplete,
    )
    @manager("bot")
    async def edit(
        self,
        interaction: discord.Interaction,
        id: int,
        duration: str | None = None,
        message: app_commands.Range[str, 1, MESSAGE_LIMIT] | None = None,
        channel: ChannelOrThread | None = None,
        clans: str | None = None,
        exclude_participant_list: bool | None = None,
        min_th: app_commands.Range[int, 0, MAX_TOWN_HALL] | None = None,
        max_th: app_commands.Range[int, 0, MAX_TOWN_HALL] | None = None,
        clan_roles: str | None = None,
        war_type: app_commands.Choice[str] | None = None,
        games_below: app_commands.Range[int, 0, cap_repo.GAMES_PLAYER_CAP] | None = None,
        raid_min_left: app_commands.Range[int, 0, R.RAID_BASE_ATTACKS] | None = None,
    ) -> None:
        rem = await self._reminder(interaction, id)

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
            exclude_participant_list=exclude_participant_list,
            **changes,
        )
        if not ok:
            raise ResolveError("Nothing to change.")
        rem = await self._reminder(interaction, id)
        await self._answer(interaction, "updated", rem, *self._not_pinged(interaction, rem))

    @reminders.command(name="delete", description="Delete a reminder")
    @app_commands.autocomplete(id=reminder_autocomplete)
    @manager("bot")
    @app_commands.describe(id=REMINDER_OPTION)
    async def delete(self, interaction: discord.Interaction, id: int) -> None:
        rem = await self._reminder(interaction, id)
        await R.delete_reminder(self.db, interaction.guild_id, id)
        await self._answer(interaction, "deleted", rem, gone=True)

    @reminders.command(
        name="now",
        description="Ping members right now, if they have attacks (or Clan Games points) left",
    )
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.autocomplete(clans=clans_autocomplete)
    @manager("bot")
    @app_commands.describe(
        type="What to remind about",
        message="Message to send (default: a short reminder)",
        clans=CLANS_OPTION,
    )
    async def now(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        message: app_commands.Range[str, 1, MESSAGE_LIMIT] | None = None,
        clans: str | None = None,
    ) -> None:
        tags = await resolve_clans(interaction, clans)
        self._check_fresh(type.value)
        await interaction.response.defer()
        now = _now()
        events = await self._running_events(type.value, tags, now)
        sections = [await self._section(type.value, tag, event) for tag, event in events.items()]
        # The leader hears of these whatever comes of the others: the post can't say that they're missing.
        hidden = [
            escape_markdown(await self._clan_name(t)) for t in await self._hidden(type.value, None, tags)
        ]
        unseen = _unseen_lines(hidden)
        if not sections:
            if len(hidden) == len(tags):
                raise ResolveError(private_log_line(hidden))
            why = f"No active {type.name} for those clans."
            if type.value == "raid" and (weekend := raid_weekend(now)).contains(now):
                whose = "that clan isn't" if len(tags) == 1 else "those clans aren't"
                why = f"{raid_not_started(weekend, whose)} {RAID_STARTER}"
                why += " If somebody just did, try again in a few minutes."
            raise ResolveError("\n".join([why, *unseen]))
        accounts = sum(len(s.pending) for s in sections)
        if not accounts:
            done = ["Everyone I can see is done.", *unseen] if unseen else ["Everyone is done. 🎉"]
            await answer_privately(interaction, ok_embed("\n".join(done)))
            return
        cfg = await R.get_config(self.db, interaction.guild_id, type.value)
        if pinged(interaction.guild, cfg) == "nobody":  # a post would only name those who aren't linked
            why = (
                "Nobody to ping: the role these reminders were limited to is gone. Pick another with "
                "`/reminders config`."
            )
            raise ResolveError("\n".join([why, *unseen]))
        asked = {"guild_id": interaction.guild_id, "type": type.value, "exclude_participant_list": False}
        asked["message"] = message or default_message(type.value)
        msgs = await self._posts(asked, sections)
        if not msgs:  # accounts are left, so it's the role that keeps all of them out
            why = nobody_text(type.value, accounts, f"<@&{cfg['role_id']}>", cfg["mode"] == "optin")
            raise ResolveError("\n".join([why, *unseen]))
        for text in msgs:
            await interaction.followup.send(text, allowed_mentions=PING_MENTIONS)
        if unseen:
            color = await guild_color(self.bot, interaction.guild_id)
            embed = discord.Embed(description="\n".join(unseen), color=color)
            await interaction.followup.send(embed=embed, ephemeral=True)

    @reminders.command(name="config", description="Choose by role who gets pinged")
    @app_commands.describe(
        type="Which reminders",
        role="Role that decides who is pinged (default: keep the current one)",
        mode="Who is pinged (default: keep the current one, at first only members with the role)",
    )
    @app_commands.choices(type=TYPE_CHOICES, mode=MODE_CHOICES)
    @manager("bot")
    async def config(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        role: discord.Role | None = None,
        mode: app_commands.Choice[str] | None = None,
    ) -> None:
        guild_id, guild = interaction.guild_id, interaction.guild
        cfg = await R.get_config(self.db, guild_id, type.value)
        if role is None and mode is None:
            who = pinged(guild, cfg)
            text = f"{type_icon(type.value)} **{type.name}** reminders ping {who}"
            text += ": the role they were limited to is gone." if who == "nobody" else "."
            text += "\n-# Pick a role or a mode to change it."
            embed = discord.Embed(description=text, color=await guild_color(self.bot, guild_id))
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        # What isn't picked stays as it is.
        how = mode.value if mode else cfg["mode"] if cfg else "optin"
        if how == "everyone":
            role = None
        elif role is None:
            role = guild.get_role(cfg["role_id"]) if cfg else None
            if role is None:
                raise ResolveError("Pick a role too: the mode says what to do with its members.")
        await R.set_config(self.db, guild_id, type.value, role and role.id, how)
        who = pinged(guild, await R.get_config(self.db, guild_id, type.value))
        await interaction.response.send_message(
            embed=ok_embed(f"**{type.name}** reminders ping {who}."), ephemeral=True
        )


async def setup(bot) -> None:
    await bot.add_cog(Reminders(bot))
