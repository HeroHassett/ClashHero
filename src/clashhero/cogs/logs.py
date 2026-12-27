"""Log feeds: configuration commands plus listeners that render collector events into the
channels subscribed via ``clan_logs`` / ``server_logs``.

Donations, what the reads of the players find (new names, leagues, upgrades, ...) and where people went
whose leave posts can't be changed any more are collected per clan and flushed every minute. What a read
of a clan finds about its members goes out right away. Either way it's one post from CROWD changes of a
kind on. Legend feeds (legend_battles, legend_daily) are rendered by the legends cog.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import escape_markdown

from clashhero import events as ev
from clashhero.cogs import _log_embeds as E
from clashhero.cogs._base import (
    BaseCog,
    ChannelOrThread,
    check_can_ping,
    check_can_post,
    clans_text,
    closed_channels,
    closed_lines,
    keep_running,
    make_log_public,
    picked_or_here,
)
from clashhero.cogs._options import CHANNEL_OPTION, NEEDED_CLAN_OPTION
from clashhero.constants import CLAN_LOG_TYPES, ROLE_RANK, SERVER_LOG_TYPES
from clashhero.repos.war import (
    CWL_LENGTH,
    attacks_per,
    mark_lineup_told,
    mark_round_post,
    outside_clan,
    private_war_logs,
    round_lineup,
    summarize_war,
)
from clashhero.services import emojis
from clashhero.services.outbox import (
    FAILURES,
    discord_down,
    edit_post,
    send_all,
    send_clan_log,
    send_to_channel,
)
from clashhero.utils.checks import manager
from clashhero.utils.fmt import (
    bold_name_and_tag,
    clan_link,
    guild_color,
    name_and_tag,
    shown_name,
)
from clashhero.utils.ranked import tier_number
from clashhero.utils.resolve import ResolveError, clan_autocomplete, parse_color, resolve_clan
from clashhero.utils.seasons import clan_games, game_season
from clashhero.utils.style import ICONS, embed_pages, ok_embed

if TYPE_CHECKING:
    from clashhero.cogs.cwl import RoundPlace

log = logging.getLogger(__name__)

# How long after a leave we keep polling the player (through the collector) to see where they went.
MOVE_WINDOW = timedelta(minutes=15)
PLAYER_FETCH_TIMEOUT = 10  # seconds, for the full profile a join post shows
PLACE_TIMEOUT = 20  # seconds, for the clan's place after a CWL round
# When another war of the round is still on, it's asked for again once that should be over: at every look
# at the wars, for this long.
PLACE_LOOK, PLACE_PATIENCE = timedelta(minutes=2), timedelta(hours=2)
UNLOAD_SECONDS = 4  # for the collected posts when the bot stops
CROWD = 5  # this many changes of a kind at once in a clan are one post, instead of one each


@dataclass
class LeavePost:
    """A leave being posted, or posted within the last MOVE_WINDOW (``posts`` is None if that was before the
    bot restarted: it doesn't know the messages any more). ``moved``: where they went, once the bot has seen
    it. Known before the post goes out, it's in there from the start; else it's added. ``who``: their line,
    when the post is about many (``E.MemberPost.who``)."""

    clan_tag: str
    left_at: datetime
    posts: list[tuple[Any, discord.Message, discord.Embed]] | None = field(default_factory=list)
    sending: bool = True
    moved: ev.PlayerClanChanged | None = None
    who: str | None = None


@dataclass(frozen=True)
class WarPost:
    """A post about something that happened in a clan's war, for one of the clan's logs. ``repeats``: it says
    nothing that the first post about it doesn't say too."""

    log_type: str
    embed: discord.Embed
    repeats: bool = False


@dataclass
class PlacelessResult:
    """A CWL round's result post, in each channel, that doesn't say the clan's place yet: when to ask for it
    again, and until when."""

    war: Mapping[str, Any]
    posts: Sequence[tuple[Any, discord.Message, discord.Embed]]
    ask_at: datetime
    until: datetime


CLAN_LOG_CHOICES = [app_commands.Choice(name=label[:100], value=key) for key, label in CLAN_LOG_TYPES.items()]
SERVER_LOG_CHOICES = [
    app_commands.Choice(name=label[:100], value=key) for key, label in SERVER_LOG_TYPES.items()
]


DISABLE_OPTION = "Turn this log off (default: no)"
NOTHING_YET = "Nothing is posted right away: posts start with the next matching event"


def posts_now(channel: Any, old: int | None) -> str:
    """Where a log posts from now on, and the channel it posted in before (``old``, None: it was off)."""
    if old is None:
        return f"will post in {channel.mention}"
    before = f" (before: <#{old}>)" if old != channel.id else ""
    return f"now posts in {channel.mention}{before}"


def why_no_ping(guild: discord.Guild | None, role_id: int | None) -> str | None:
    """Why the role stored for a log pings nobody, whatever its settings say."""
    if role_id is None or guild is None:
        return None
    if role_id == guild.id:  # an earlier version took it
        return "I never ping @everyone"
    # While Discord is still sending the server, right after a start, not even @everyone is known.
    if guild.get_role(guild.id) and guild.get_role(role_id) is None:
        return "the role it pinged was deleted"
    return None


# Field names for /logs list where the description is too long for a grid cell.
LOG_FIELD_NAMES = {
    "clan_achievements": "Clan achievements",
    "legend_daily": "Legend daily summary",
    "legend_battles": "Legend battle feed",
    "war_state": "War start / end",
    "upgrades": "Unit upgrades",
    "clan_settings": "Clan settings",
    "flag_alert": "Flagged player joined",
    "welcome": "Account linked",
}
MAX_EMBED_FIELDS = 25
# What a log leaves out in a channel that has War start / end too, as that post says it already.
SAID_THERE = {
    "cwl_lineup_change": "that post already names the changes",
    "war_missed": "that post already says when nobody missed",
    "cwl_missed": "that post already says when nobody missed",
}
# The logs that need the clan's war log to be public. Whether a private one hides CWL rounds too isn't known,
# so the warning is about regular wars only.
NEED_WAR_LOG = frozenset({"war_state", "war_attacks", "war_missed"})


def private_lines(
    private: Collection[str], clans: Iterable[tuple[str, str | None]], kinds: Collection[str]
) -> list[str]:
    """The warning for those of the clans (tag, name) whose war log is ``private``, if it matters for one of
    these log types."""
    names = [escape_markdown(shown_name(name, tag)) for tag, name in clans if tag in private]
    if not names or NEED_WAR_LOG.isdisjoint(kinds):
        return []
    has, its = ("has a private war log", "its") if len(names) == 1 else ("have private war logs", "their")
    unseen = f"so I can't see {its} regular wars and nothing is posted about them"
    return [f"{ICONS['warning']} {clans_text(names)} {has}, {unseen}. {make_log_public(len(names))}"]


@dataclass(frozen=True)
class LogClan:
    tag: str
    name: str | None = None
    badge_url: str | None = None


def log_field_name(kind: str, names: dict[str, str] = CLAN_LOG_TYPES) -> str:
    return LOG_FIELD_NAMES.get(kind) or names.get(kind, kind).split(" (")[0]


def log_list_embeds(
    clans: Iterable[LogClan],
    clan_rows,
    server_rows,
    color: discord.Color | int | None = None,
    closed: Mapping[int, str] | None = None,
    private: Collection[str] = (),
) -> list[discord.Embed]:
    """/logs list: an embed per clan, its badge beside its name, the channels it posts to (with what's
    wrong with the ``closed`` ones, and with a ``private`` war log) and every log type in a grid with its
    channel ("—" when off); then the server's own logs."""
    closed = closed or {}
    by_clan: dict[str, dict[str, Any]] = defaultdict(dict)
    for r in clan_rows:
        by_clan[r["clan_tag"]][r["log_type"]] = r
    info = {c.tag: c for c in clans}
    order = [*info, *sorted(t for t in by_clan if t not in info)]
    embeds = []
    for tag in order:
        clan = info.get(tag, LogClan(tag))
        e = discord.Embed(color=color)
        name = name_and_tag(clan.name, tag, escape=False)
        e.set_author(name=name, url=clan_link(tag), icon_url=clan.badge_url or None)
        logs = by_clan.get(tag, {})
        if not logs:
            e.description = "No logs set up for this clan yet. Use `/logs panel`."
            embeds.append(e)
            continue
        channels = dict.fromkeys(r["channel_id"] for r in logs.values())
        posting = "Posting to " + ", ".join(f"<#{c}>" for c in channels)
        silent = private_lines(private, [(tag, clan.name)], logs)
        e.description = "\n".join([posting, *closed_lines(closed, channels), *silent])
        kinds = [*CLAN_LOG_TYPES, *sorted(k for k in logs if k not in CLAN_LOG_TYPES)]
        for kind in kinds[:MAX_EMBED_FIELDS]:
            r = logs.get(kind)
            value = "—" if r is None else f"<#{r['channel_id']}>"
            if r is not None and r["ping_role_id"]:
                value += f"\nping <@&{r['ping_role_id']}>"
            e.add_field(name=log_field_name(kind), value=value)
        embeds.append(e)

    server = {r["log_type"]: r for r in server_rows}
    e = discord.Embed(title="Server logs", color=color)
    if not by_clan and not server:
        e.description = "No logs configured yet. Use `/logs panel`."
    else:
        e.description = "\n".join(closed_lines(closed, (r["channel_id"] for r in server.values()))) or None
    for kind in [*SERVER_LOG_TYPES, *sorted(k for k in server if k not in SERVER_LOG_TYPES)]:
        r = server.get(kind)
        e.add_field(
            name=log_field_name(kind, SERVER_LOG_TYPES), value="—" if r is None else f"<#{r['channel_id']}>"
        )
    embeds.append(e)
    return embeds


def merge_unit_changes(
    acc: dict[tuple[str, str], list], changes: Iterable[tuple[str, str, int | None, int]]
) -> None:
    """Fold unit changes into ``acc`` ((kind, unit) -> [first old level, latest new level]) so
    several polls inside one batch window show up as a single "90 → 92"."""
    for kind, unit, old, new in changes:
        prev = acc.get((kind, unit))
        acc[(kind, unit)] = [prev[0] if prev else old, new]


class Logs(BaseCog):
    logs = app_commands.Group(name="logs", description="Configure log feeds", guild_only=True)

    def __init__(self, bot) -> None:
        super().__init__(bot)
        # clan_tag -> player_tag -> [name, donated, received]
        self._donations: dict[str, dict[str, list]] = defaultdict(dict)
        # clan_tag -> player_tag -> [name, gained, total]
        self._games: dict[str, dict[str, list]] = defaultdict(dict)
        # clan_tag -> player_tag -> [name, town_hall, {(kind, unit): [old, new]}]
        self._upgrades: dict[str, dict[str, list]] = defaultdict(dict)
        # clan_tag -> player_tag -> [name, [super troops]]
        self._boosts: dict[str, dict[str, list]] = defaultdict(dict)
        # (log type, clan_tag) -> player_tag -> since when, for what of these was found late
        self._late: dict[tuple[str, str], dict[str, datetime]] = {}
        # (clan_tag, log type) -> what the reads of its members found
        self._members: dict[tuple[str, str], list[E.MemberPost]] = defaultdict(list)
        # clan_tag -> where people went from there whose leave post the bot can't change any more
        self._moves: dict[str, list[ev.PlayerClanChanged]] = defaultdict(list)
        # (clan_tag, log type) -> what a read of the clan found, while it's being told: makers of posts
        self._found: dict[tuple[str, str], list[Callable[[], Awaitable[E.MemberPost]]]] = {}
        # message id -> a post about many that knows more by now: its subscription, itself, how it should be
        self._outdated: dict[int, tuple[Any, discord.Message, discord.Embed]] = {}
        # player_tag -> their leave, for recent leavers of clans with a join/leave log
        self._left: dict[str, LeavePost] = {}
        # player_tag -> (move, seen_at): a move seen before the old clan's poll noticed the leave
        self._early_moves: dict[str, tuple[ev.PlayerClanChanged, datetime]] = {}
        self._clan_names: dict[str, str] = {}
        # clan_tag -> held by the event of its wars whose posts are being made
        self._turns: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._placeless: list[PlacelessResult] = []
        self._batches: set[asyncio.Task[None]] = set()  # every minute's posts, while they go out
        self._stopping = asyncio.Event()

    async def cog_load(self) -> None:
        # Leavers drop out of the collector's player set; keep them polled for a while so a
        # PlayerClanChanged tells us where they went.
        await self._remember_leavers()
        self.collector.register_player_source(self._recent_leavers)
        self.flush_batches.start()

    async def cog_unload(self) -> None:
        """Send what was collected so far: it's stored as seen, so nothing would after a restart."""
        self.flush_batches.cancel()
        self._send_batch()
        _, late = await asyncio.wait(self._batches, timeout=UNLOAD_SECONDS)
        for batch in late:
            batch.cancel()
        if late:
            log.warning("The last log posts didn't go out before stopping")

    # ------------------------------------------------------------------ commands

    @logs.command(name="panel", description="Switch logs on or off from menus (only you see it)")
    @app_commands.describe(clan="Clan to start with (default: this channel's clan, else all clans)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    async def logs_panel(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        from clashhero.cogs._log_panel import LogPanel  # which imports this module

        await LogPanel.send(interaction, await resolve_clan(interaction, clan) if clan else None)

    @logs.command(name="clan", description="Enable or disable a clan log in a channel")
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        log_type="Which log",
        channel=(
            "Channel or thread to post in (default: this one; a new ping role or color alone doesn't move it)"
        ),
        ping_role="Role to ping with each post (default: no change, at first nobody)",
        clear_ping="Remove the ping role (default: no)",
        color="Hex color like #00FF88, or 'none' for the log's own colors (default: no change)",
        disable=DISABLE_OPTION,
    )
    @app_commands.choices(log_type=CLAN_LOG_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    async def logs_clan(
        self,
        interaction: discord.Interaction,
        clan: str,
        log_type: app_commands.Choice[str],
        channel: ChannelOrThread | None = None,
        ping_role: discord.Role | None = None,
        clear_ping: bool = False,
        color: str | None = None,
        disable: bool = False,
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        row = await self.db.get_clan_row(tag)
        label = bold_name_and_tag(row["name"] if row else None, tag)
        if disable:
            await self.db.set_clan_log(interaction.guild_id, tag, log_type.value, None)
            await interaction.response.send_message(
                embed=ok_embed(f"Disabled **{log_type.name}** for {label}."), ephemeral=True
            )
            return
        if ping_role and clear_ping:
            raise ResolveError("Pick a ping role or clear it, not both.")
        tint = parse_color(color, "the log's own colors")
        guild, notes = interaction.guild, []
        async with self.db.batch():  # so that two managers at once don't undo each other's change
            old = await self.db.fetchone(
                "SELECT * FROM clan_logs WHERE guild_id = ? AND clan_tag = ? AND log_type = ?",
                (interaction.guild_id, tag, log_type.value),
            )
            takes_away = (clear_ping or color) and channel is None and ping_role is None and tint is None
            if old is None and takes_away:
                raise ResolveError(
                    f"**{log_type.name}** for {label} is off, so there's nothing to take away."
                )
            # What isn't given stays as it is. The channel doesn't if nothing is given: then it's this one.
            ping_id = ping_role.id if ping_role else None
            if old and not (ping_role or clear_ping):
                ping_id = old["ping_role_id"]
                if why := why_no_ping(guild, ping_id):
                    ping_id = None
                    notes.append(f"{ICONS['warning']} It pings nobody now: {why}.")
            if old and not color:
                tint = old["color"]
            stays = old and channel is None and (ping_role or clear_ping or color)
            if stays:
                channel_id = old["channel_id"]
                target = self.bot.get_channel(channel_id)
            else:
                target = await picked_or_here(interaction, channel)
                check_can_post(interaction, target, check_user=False)
                channel_id = target.id
            role = ping_role or (ping_id and guild and guild.get_role(ping_id))
            if role and (cant_ping := check_can_ping(interaction, role, target)):
                notes.append(cant_ping)
            await self.db.set_clan_log(interaction.guild_id, tag, log_type.value, channel_id, ping_id, tint)
        if stays:
            posts = f"posts in <#{channel_id}>"
            notes = [*closed_lines(await closed_channels(self.bot, [channel_id])), *notes]
        else:
            posts = posts_now(target, old and old["channel_id"])
            when = "in the game (a join or leave shows up about a minute after it happens)"
            once = SAID_THERE.get(log_type.value)
            there = [f"In a channel that also has War start / end, {once}."] if once else []
            notes = [f"{NOTHING_YET} {when}.", *there, *notes]
        private = await private_war_logs(self.db, [tag])
        notes += private_lines(private, [(tag, row["name"] if row else None)], [log_type.value])
        if ping_id:
            posts += f", pinging <@&{ping_id}>"
        if tint is not None:
            posts += f", in the color `#{tint:06x}`"
        text = "\n".join([f"**{log_type.name}** for {label} {posts}.", *notes])
        await interaction.response.send_message(embed=ok_embed(text), ephemeral=True)

    @logs.command(name="server", description="Enable or disable a server-wide log")
    @app_commands.choices(log_type=SERVER_LOG_CHOICES)
    @manager("bot")
    @app_commands.describe(
        log_type="Which log",
        channel=CHANNEL_OPTION,
        disable=DISABLE_OPTION,
    )
    async def logs_server(
        self,
        interaction: discord.Interaction,
        log_type: app_commands.Choice[str],
        channel: ChannelOrThread | None = None,
        disable: bool = False,
    ) -> None:
        if disable:
            await self.db.set_server_log(interaction.guild_id, log_type.value, None)
            await interaction.response.send_message(
                embed=ok_embed(f"Disabled **{log_type.name}**."), ephemeral=True
            )
            return
        target = await picked_or_here(interaction, channel)
        check_can_post(interaction, target, check_user=False)
        old = await self.db.server_log_channel(interaction.guild_id, log_type.value)
        await self.db.set_server_log(interaction.guild_id, log_type.value, target.id)
        posts = posts_now(target, old)
        await interaction.response.send_message(
            embed=ok_embed(f"**{log_type.name}** {posts}.\n{NOTHING_YET}."),
            ephemeral=True,
        )

    @logs.command(name="list", description="Show configured logs")
    async def logs_list(self, interaction: discord.Interaction) -> None:
        clan_rows = await self.db.get_clan_logs(interaction.guild_id)
        server_rows = await self.db.fetchall(
            "SELECT * FROM server_logs WHERE guild_id = ? ORDER BY log_type", (interaction.guild_id,)
        )
        clans = [
            LogClan(r["clan_tag"], r["name"], r["badge_url"])
            for r in await self.db.get_guild_clan_rows(interaction.guild_id)
        ]
        known = {c.tag for c in clans}
        for tag in dict.fromkeys(r["clan_tag"] for r in clan_rows):
            if tag not in known:  # logs for a clan the server no longer links
                row = await self.db.get_clan_row(tag)
                clans.append(LogClan(tag, row["name"] if row else None, row["badge_url"] if row else None))
        color = await guild_color(self.bot, interaction.guild_id)
        closed = await closed_channels(self.bot, [r["channel_id"] for r in (*clan_rows, *server_rows)])
        private = await private_war_logs(self.db, [c.tag for c in clans])
        first, *rest = embed_pages(log_list_embeds(clans, clan_rows, server_rows, color, closed, private))
        await interaction.response.send_message(embeds=first, ephemeral=True)
        for page in rest:
            await interaction.followup.send(embeds=page, ephemeral=True)

    # ------------------------------------------------------------------ batching

    @keep_running
    @tasks.loop(seconds=60)
    async def flush_batches(self) -> None:
        self._send_batch()

    def _send_batch(self) -> None:
        """Nobody waits for it but a bot that stops: a channel that Discord has trouble with can hold its
        posts up for longer than the minute after which the next batch is due."""
        batch = asyncio.create_task(self.flush_now())
        self._batches.add(batch)
        batch.add_done_callback(self._batches.discard)

    async def flush_now(self) -> None:
        """Post what was collected, every clan's at the same time."""
        donations, self._donations = self._donations, defaultdict(dict)
        games, self._games = self._games, defaultdict(dict)
        upgrades, self._upgrades = self._upgrades, defaultdict(dict)
        boosts, self._boosts = self._boosts, defaultdict(dict)
        late, self._late = self._late, {}
        members, self._members = self._members, defaultdict(list)
        moves, self._moves = self._moves, defaultdict(list)
        outdated, self._outdated = self._outdated, {}
        now = datetime.now(UTC)
        due = [result for result in self._placeless if result.ask_at <= now]
        self._placeless = [result for result in self._placeless if result.ask_at > now]
        lists = (
            post(clan_tag, by_player, late.get((log_type, clan_tag), E.NOBODY))
            for log_type, post, collected in (
                ("donations", self._post_donations, donations),
                ("clan_games", self._post_clan_games, games),
                ("upgrades", self._post_upgrades, upgrades),
                ("super_troops", self._post_super_troops, boosts),
            )
            for clan_tag, by_player in collected.items()
            if by_player
        )
        about_members = (self._post_members(*where, posts) for where, posts in members.items())
        went = (self._post_moves(*left) for left in moves.items())
        updates = (self._update(*post) for post in outdated.values())
        places = map(self._add_place, due)
        await send_all([*lists, *about_members, *went, *updates, *places])

    def _note_late(self, log_type: str, e: Any) -> None:
        """Remember since when something collected may have happened, if that's not just now."""
        if e.since is not None:
            self._late.setdefault((log_type, e.clan_tag), {}).setdefault(e.player_tag, e.since)

    async def _post_upgrades(
        self, clan_tag: str, by_player: dict[str, list], late: Mapping[str, datetime] = E.NOBODY
    ) -> None:
        entries = [
            (name, tag, th, [(kind, unit, old, new) for (kind, unit), (old, new) in changes.items()])
            for tag, (name, th, changes) in by_player.items()
        ]
        embeds = E.upgrades_embeds(
            self._clan_names.get(clan_tag, clan_tag),
            entries,
            clan_tag=clan_tag,
            badge_url=await self._badge(clan_tag),
            at=datetime.now(UTC),
            late=late,
        )
        await self._send_pages(clan_tag, "upgrades", embeds)

    async def _post_super_troops(
        self, clan_tag: str, by_player: dict[str, list], late: Mapping[str, datetime] = E.NOBODY
    ) -> None:
        entries = [(name, tag, troops) for tag, (name, troops) in by_player.items()]
        embeds = E.super_troops_embeds(
            self._clan_names.get(clan_tag, clan_tag),
            entries,
            clan_tag=clan_tag,
            badge_url=await self._badge(clan_tag),
            at=datetime.now(UTC),
            late=late,
        )
        await self._send_pages(clan_tag, "super_troops", embeds)

    async def _send_pages(
        self,
        clan_tag: str,
        log_type: str,
        embeds: Sequence[discord.Embed],
        only: Collection[int] | None = None,
    ) -> None:
        for i, embed in enumerate(embeds):
            await send_clan_log(self.bot, clan_tag, log_type, embed, only=only, ping=i == 0)

    # ------------------------------------------------------------------ about one member, or many

    async def _tell(self, clan_tag: str, log_type: str, make: Callable[[], Awaitable[E.MemberPost]]) -> bool:
        """Post what a read of a clan found about one of its members, on its own or in one post with what
        else of the kind it found. False when no channel gets it."""
        found = self._found.setdefault((clan_tag, log_type), [])
        found.append(make)
        await asyncio.sleep(0)  # a read is told all at once: by now each of its listeners has come by here
        first = found[0] is make
        if first:
            del self._found[clan_tag, log_type]
        if not await self.db.clan_log_targets(clan_tag, log_type):
            return False
        if len(found) < CROWD:
            await self._post_members(clan_tag, log_type, [await make()])
        elif first:  # the others leave theirs to it
            posts = []
            for post in await asyncio.gather(*(each() for each in found), return_exceptions=True):
                if isinstance(post, BaseException):
                    log.error("One of many in the %s log of %s is missing", log_type, clan_tag, exc_info=post)
                else:
                    posts.append(post)
            await self._post_members(clan_tag, log_type, posts)
        return True

    async def _post_members(self, clan_tag: str, log_type: str, posts: Sequence[E.MemberPost]) -> None:
        if len(posts) >= CROWD:
            await self._post_crowd(clan_tag, log_type, posts)
        else:
            await send_all(self._post_member(clan_tag, log_type, post) for post in posts)

    async def _post_member(self, clan_tag: str, log_type: str, post: E.MemberPost) -> None:
        embed = E.found_late(post.embed, post.since, post.embed.timestamp)
        view = E.profile_view(post.tag)
        if post.leave is not None:
            await self._send_leave(post.leave, embed, view)
        else:
            await send_clan_log(self.bot, clan_tag, log_type, embed, view=view)

    async def _post_crowd(self, clan_tag: str, log_type: str, posts: Sequence[E.MemberPost]) -> None:
        """One post about all of them, with where leavers went as far as that's known by now."""
        clan = (await self._clan_name(clan_tag), clan_tag, await self._badge(clan_tag))
        at = max((post.embed.timestamp for post in posts if post.embed.timestamp), default=datetime.now(UTC))
        pages = E.crowd_embeds(log_type, posts, clan, at=at)
        for post in posts:
            if post.leave is not None:
                post.leave.who = post.who
        leaves = [(post.leave, post.leave.moved) for post in posts if post.leave is not None]
        own = {e.new_clan_tag: await self.db.guilds_for_clan(e.new_clan_tag) for _, e in leaves if e}

        async def send(target: Any) -> None:
            for i, page in enumerate(pages):
                page = page.copy()
                here = [(leave, e) for leave, e in leaves if E.is_about(page, leave.who)]
                for leave, e in here:
                    if e is not None:
                        ours = target["guild_id"] in own[e.new_clan_tag]
                        E.write_new_clan(page, leave.who, e.new_clan_name, e.new_clan_tag, ours)
                only = [target["channel_id"]]
                sent = await send_clan_log(self.bot, clan_tag, log_type, page, only=only, ping=i == 0)
                for leave, _ in here:
                    leave.posts.extend(sent)

        await send_all(send(target) for target in await self.db.clan_log_targets(clan_tag, log_type))
        for leave, e in leaves:
            leave.sending = False
            if leave.moved is not e:  # found meanwhile
                await self._add_new_clan(leave, leave.moved)

    async def _update(self, target: Any, message: discord.Message, embed: discord.Embed) -> None:
        try:
            await edit_post(self.bot, target["channel_id"], message, embed)
        except FAILURES as error:
            if discord_down(error):
                self._outdated.setdefault(message.id, (target, message, embed))  # again with the next batch
            else:  # deleted, or no access any more
                log.info("Couldn't update log post %s: %s", message.id, error)

    async def _clan_name(self, clan_tag: str) -> str:
        if clan_tag not in self._clan_names:
            row = await self.db.get_clan_row(clan_tag)
            self._clan_names[clan_tag] = row["name"] if row else clan_tag
        return self._clan_names[clan_tag]

    # ------------------------------------------------------------------ clan listeners

    @commands.Cog.listener()
    async def on_clash_clan_change(self, e: ev.ClanAttributeChanged) -> None:
        if not await self.db.clan_log_targets(e.clan_tag, "clan_achievements"):
            return
        at = datetime.now(UTC)
        embed = E.clan_attribute_embed(
            e.clan_name,
            e.clan_tag,
            e.attribute,
            e.old,
            e.new,
            badge_url=await self._badge(e.clan_tag),
            at=at,
        )
        E.found_late(embed, e.since, at)
        await send_clan_log(self.bot, e.clan_tag, "clan_achievements", embed)

    @commands.Cog.listener()
    async def on_clash_clan_settings(self, e: ev.ClanSettingsChanged) -> None:
        self._clan_names[e.clan_tag] = e.clan_name
        if e.changes and await self.db.clan_log_targets(e.clan_tag, "clan_settings"):
            at = datetime.now(UTC)
            embed = E.clan_settings_embed(
                e.clan_name, e.clan_tag, e.changes, badge_url=await self._badge(e.clan_tag), at=at
            )
            E.found_late(embed, e.since, at)
            await send_clan_log(self.bot, e.clan_tag, "clan_settings", embed)

    async def _town_hall(self, snap: Any, tag: str) -> int | None:
        """A player's Town Hall: from the clan's last poll, else their stored profile."""
        member = snap.members.get(tag) if snap is not None else None
        if member is not None and member.town_hall:
            return member.town_hall
        row = await self.db.get_player_row(tag)
        return row["town_hall"] if row else None

    async def _post_clan_games(
        self, clan_tag: str, by_player: dict[str, list], late: Mapping[str, datetime] = E.NOBODY
    ) -> None:
        if not await self.db.clan_log_targets(clan_tag, "clan_games"):
            return
        collector = getattr(self.bot, "collector", None)
        snap = collector.clan_snapshot(clan_tag) if collector is not None else None
        entries = [
            E.GamesProgress(name, tag, points, total, await self._town_hall(snap, tag))
            for tag, (name, points, total) in by_player.items()
        ]
        embed = E.clan_games_progress_embed(
            self._clan_names.get(clan_tag, clan_tag),
            entries,
            clan_tag=clan_tag,
            badge_url=await self._badge(clan_tag),
            at=datetime.now(UTC),
            late=late,
        )
        await send_clan_log(self.bot, clan_tag, "clan_games", embed)

    async def _post_donations(
        self, clan_tag: str, by_player: dict[str, list], late: Mapping[str, datetime] = E.NOBODY
    ) -> None:
        """One clan's donations over the batch: who gave and who got, with each player's Town
        Hall and, in colour, the amounts (number emojis, made the first time an amount comes up).
        Players gone from the clan's latest poll are struck through."""
        if not await self.db.clan_log_targets(clan_tag, "donations"):
            return
        collector = getattr(self.bot, "collector", None)
        snap = collector.clan_snapshot(clan_tag) if collector is not None else None
        entries = []
        for tag, (name, donated, received) in by_player.items():
            member = snap.members.get(tag) if snap is not None else None
            town_hall = member.town_hall if member is not None else None
            if town_hall is None:
                row = await self.db.get_player_row(tag)
                town_hall = row["town_hall"] if row else None
            entries.append(
                E.Donation(
                    name,
                    donated,
                    received,
                    town_hall=town_hall,
                    in_clan=snap is None or member is not None,
                    tag=tag,
                )
            )
        numbers = {
            "d": await emojis.number_emojis(self.bot, "d", [d.donated for d in entries if d.donated > 0]),
            "r": await emojis.number_emojis(self.bot, "r", [d.received for d in entries if d.received > 0]),
        }
        embed = E.donations_embed(
            self._clan_names.get(clan_tag, snap.name if snap else clan_tag),
            clan_tag,
            entries,
            numbers=numbers,
            badge_url=await self._badge(clan_tag),
            member_count=len(snap.members) if snap is not None else None,
            at=datetime.now(UTC),
            since=min(late.values(), default=None),  # they all come from the same reads of the clan
        )
        await send_clan_log(self.bot, clan_tag, "donations", embed)

    @commands.Cog.listener()
    async def on_clash_donations(self, e: ev.DonationsChanged) -> None:
        self._clan_names[e.clan_tag] = e.clan_name
        entry = self._donations[e.clan_tag].setdefault(e.player_tag, [e.name, 0, 0])
        entry[0] = e.name
        entry[1] += e.donated
        entry[2] += e.received
        self._note_late("donations", e)

    @commands.Cog.listener()
    async def on_clash_clan_games(self, e: ev.ClanGamesProgress) -> None:
        now = datetime.now(UTC)
        if not e.clan_tag or not E.is_news(clan_games(now).end, now):
            return
        await self._clan_name(e.clan_tag)
        entry = self._games[e.clan_tag].setdefault(e.player_tag, [e.name, 0, 0])
        entry[0] = e.name
        entry[1] += e.points
        entry[2] = e.total
        self._note_late("clan_games", e)

    @commands.Cog.listener()
    async def on_clash_member_join(self, e: ev.MemberJoined) -> None:
        await self._tell(e.clan_tag, "join_leave", lambda: self._join_post(e))

    async def _join_post(self, e: ev.MemberJoined) -> E.MemberPost:
        player = await self._fetch_player(e.member.tag)
        embed = E.member_join_embed(
            e.clan_name,
            e.member,
            e.member_count,
            E.join_stats(player) if player is not None else None,
            badge_url=await self._badge(e.clan_tag),
            at=datetime.now(UTC),
        )
        order = -(e.member.town_hall or 0)
        return E.MemberPost(e.member.tag, embed, embed, e.since, order, e.member_count)

    async def _fetch_player(self, tag: str) -> Any:
        """The player's full profile (the clan's member list has no heroes or war stars), or None."""
        client = getattr(self.bot, "coc", None)
        if client is None:
            return None
        try:
            return await self._soon(client.get_player(tag), PLAYER_FETCH_TIMEOUT)
        except Exception as error:  # noqa: BLE001 - post what the member list has instead
            log.info("Couldn't fetch %s for a join post: %s", tag, error)
            return None

    async def _soon(self, extra: Awaitable[Any], seconds: float) -> Any:
        """Something a post is nicer with, but goes out without if it takes longer than that, or when the bot
        stops: that leaves its posts a few seconds, and nothing would send them after a restart."""
        getting, stopping = asyncio.ensure_future(extra), asyncio.ensure_future(self._stopping.wait())
        try:
            await asyncio.wait((getting, stopping), timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
            if not getting.done():
                raise TimeoutError("no answer in time")
            return getting.result()
        finally:
            getting.cancel()
            stopping.cancel()

    @commands.Cog.listener()
    async def on_clashhero_stopping(self) -> None:
        self._stopping.set()

    async def _badge(self, clan_tag: str) -> str | None:
        row = await self.db.get_clan_row(clan_tag)
        return row["badge_url"] if row else None

    @commands.Cog.listener()
    async def on_clash_member_leave(self, e: ev.MemberLeft) -> None:
        tag = e.member.tag
        # From the start: the read that finds them in another clan may be on its way already.
        before, leave = self._left.get(tag), LeavePost(e.clan_tag, datetime.now(UTC))
        self._left[tag] = leave
        if not await self._tell(e.clan_tag, "join_leave", lambda: self._leave_post(e, leave)):
            self._left.pop(tag, None)
            if before is not None:  # from a clan with a log, minutes ago
                self._left[tag] = before

    async def _leave_post(self, e: ev.MemberLeft, leave: LeavePost) -> E.MemberPost:
        tag = e.member.tag
        row = await self.db.fetchone(
            "SELECT donations, received FROM season_stats WHERE season_id = ? AND player_tag = ? "
            "AND clan_tag = ?",
            (game_season().id, tag, e.clan_tag),
        )
        embed = E.member_leave_embed(
            e.clan_name,
            e.member,
            e.member_count,
            row["donations"] if row else 0,
            row["received"] if row else 0,
            badge_url=await self._badge(e.clan_tag),
            at=datetime.now(UTC),
        )
        seen = await self._seen_elsewhere(e)
        leave.moved = leave.moved or seen  # the other read may have been faster
        order = -(e.member.town_hall or 0)
        return E.MemberPost(tag, embed, embed, e.since, order, e.member_count, leave)

    async def _seen_elsewhere(self, e: ev.MemberLeft) -> ev.PlayerClanChanged | None:
        """Where somebody went whose new clan the bot saw before it saw them leave: in their own profile, or
        in the read of another clan it follows."""
        tag = e.member.tag
        move, seen_at = self._early_moves.pop(tag, (None, None))
        if move and seen_at >= datetime.now(UTC) - MOVE_WINDOW and move.old_clan_tag == e.clan_tag:
            return move
        # Each read of a clan stores it for its members: another one was read after it.
        player = await self.db.get_player_row(tag)
        clan_tag = player["clan_tag"] if player else None
        if clan_tag in (None, e.clan_tag):
            return None
        profile = await self.db.load_snapshot(f"player:{tag}") or {}
        name = profile.get("clan_name") if profile.get("clan_tag") == clan_tag else None
        if not name:
            clan = await self.db.get_clan_row(clan_tag)
            if clan is None:  # only /link saw them there, and it keeps the tag alone: their own read tells
                return None
            name = clan["name"]
        return ev.PlayerClanChanged(tag, e.member.name, e.clan_tag, clan_tag, name)

    async def _send_leave(self, leave: LeavePost, embed: discord.Embed, view: discord.ui.View) -> None:
        """Post a leave, with where they went if that's known. What's seen while it's on its way is added."""
        move = leave.moved
        own_guilds = await self.db.guilds_for_clan(move.new_clan_tag) if move else []

        async def send(target: Any) -> None:
            own, shown = target["guild_id"] in own_guilds, embed
            if move:
                shown = E.with_new_clan(embed, move.new_clan_name, move.new_clan_tag, own)
            only = [target["channel_id"]]
            leave.posts.extend(
                await send_clan_log(self.bot, leave.clan_tag, "join_leave", shown, view=view, only=only)
            )

        await send_all(send(t) for t in await self.db.clan_log_targets(leave.clan_tag, "join_leave"))
        leave.sending = False
        if leave.moved is not move:
            await self._add_new_clan(leave, leave.moved)

    async def _remember_leavers(self) -> None:
        """Who left shortly before the bot (re)started: where they went is told in a post of its own, unless
        it was known by then."""
        rows = await self.db.fetchall(
            "SELECT l.*, p.name, p.clan_tag AS now_in FROM (SELECT clan_tag, player_tag, "
            "MAX(occurred_at) AS left_at FROM clan_membership_events WHERE kind = 'leave' "
            "AND occurred_at >= ? GROUP BY player_tag) l JOIN players p ON p.player_tag = l.player_tag "
            "WHERE l.clan_tag IN (SELECT clan_tag FROM clan_logs WHERE log_type = 'join_leave')",
            ((datetime.now(UTC) - MOVE_WINDOW).isoformat(),),
        )
        for r in rows:
            tag, left, now_in = r["player_tag"], r["clan_tag"], r["now_in"]
            if now_in != left:  # else they're back
                told = ev.PlayerClanChanged(tag, r["name"], left, now_in, None) if now_in else None
                left_at = datetime.fromisoformat(r["left_at"])
                self._left[tag] = LeavePost(left, left_at, posts=None, sending=False, moved=told)

    async def _recent_leavers(self) -> set[str]:
        """Player source for the collector: recent leavers of clans with a join/leave log whose new clan
        isn't known yet."""
        cutoff = datetime.now(UTC) - MOVE_WINDOW
        self._left = {tag: v for tag, v in self._left.items() if v.left_at >= cutoff}
        self._early_moves = {tag: v for tag, v in self._early_moves.items() if v[1] >= cutoff}
        return {tag for tag, leave in self._left.items() if leave.moved is None}

    @commands.Cog.listener()
    async def on_clash_player_clan_changed(self, e: ev.PlayerClanChanged) -> None:
        """Somebody's own profile names another clan. Seen before their leave, that's held for the leave
        post; without a leave post it knows of, the old clan's join/leave log gets a post of its own."""
        if not e.new_clan_tag or e.new_clan_tag == e.old_clan_tag:
            return
        self._early_moves.pop(e.player_tag, None)
        collector = getattr(self.bot, "collector", None)
        if e.old_clan_tag and collector and collector.clan_lists_member(e.old_clan_tag, e.player_tag):
            self._early_moves[e.player_tag] = (e, datetime.now(UTC))  # the next clan poll finds the leave
        elif not await self._tell_move(e) and e.old_clan_tag:
            self._moves[e.old_clan_tag].append(e)

    @commands.Cog.listener("on_clash_member_join")
    async def on_leaver_in_a_clan(self, e: ev.MemberJoined) -> None:
        """A leaver joined another clan the bot follows (its read may come before their own), or came back:
        then their next leave is another story."""
        tag = e.member.tag
        if tag in self._left and self._left[tag].clan_tag == e.clan_tag:
            del self._left[tag]
        await self._tell_move(
            ev.PlayerClanChanged(tag, e.member.name, None, e.clan_tag, e.clan_name, since=e.since)
        )

    async def _tell_move(self, e: ev.PlayerClanChanged) -> bool:
        """Say where somebody went who left minutes ago, once: in their leave post, or in one of its own if
        the bot restarted since. False when it knows of no such leave."""
        leave = self._left.get(e.player_tag)
        if leave is None or leave.left_at < datetime.now(UTC) - MOVE_WINDOW:
            return False
        if leave.moved and leave.moved.new_clan_tag == e.old_clan_tag:
            return False  # on from the clan they went to then
        if leave.moved is None and leave.clan_tag != e.new_clan_tag:
            leave.moved = e
            if not leave.sending:  # else it's added once the posts are out
                await self._add_new_clan(leave, e)
        return True

    async def _add_new_clan(self, leave: LeavePost, e: ev.PlayerClanChanged) -> None:
        if leave.posts is None:
            self._moves[leave.clan_tag].append(e)
            return
        own_guilds = set(await self.db.guilds_for_clan(e.new_clan_tag))
        if leave.who is not None:  # among many: others are often found within the same minute
            for target, message, embed in leave.posts:
                own = target["guild_id"] in own_guilds
                E.write_new_clan(embed, leave.who, e.new_clan_name, e.new_clan_tag, own)
                self._outdated[message.id] = (target, message, embed)
            return

        async def add(target: Any, message: discord.Message, embed: discord.Embed) -> None:
            own = target["guild_id"] in own_guilds
            try:
                await message.edit(embed=E.with_new_clan(embed, e.new_clan_name, e.new_clan_tag, own))
            except FAILURES as error:  # deleted, or no access any more, or Discord has trouble
                log.info("Couldn't add the new clan to leave post %s: %s", message.id, error)
                await self._post_move(target, e, leave.clan_tag)

        await send_all(add(*post) for post in leave.posts)

    async def _post_moves(self, from_clan: str, moves: Sequence[ev.PlayerClanChanged]) -> None:
        """Where people went, in posts of their own instead of the ones about their leaves."""
        targets = await self.db.clan_log_targets(from_clan, "join_leave")
        if len(moves) < CROWD:
            await send_all(self._post_move(target, e, from_clan) for target in targets for e in moves)
            return
        clan = (await self._clan_name(from_clan), from_clan, await self._badge(from_clan))
        own = {e.new_clan_tag: await self.db.guilds_for_clan(e.new_clan_tag) for e in moves}

        async def send(target: Any) -> None:
            posts = []
            for e in moves:
                ours = target["guild_id"] in own[e.new_clan_tag]
                embed = E.clan_move_embed(
                    e.name, e.player_tag, clan[0], e.new_clan_name, e.new_clan_tag, ours, brief=True
                )
                posts.append(E.MemberPost(e.player_tag, embed, embed, e.since))
            pages = E.crowd_embeds("clan_move", posts, clan, at=datetime.now(UTC))
            await self._send_pages(from_clan, "join_leave", pages, only=[target["channel_id"]])

        await send_all(send(target) for target in targets)

    async def _post_move(self, target: Any, e: ev.PlayerClanChanged, from_clan: str) -> None:
        """The move as its own post (same color/ping handling as outbox.send_clan_log)."""
        own_guilds = set(await self.db.guilds_for_clan(e.new_clan_tag))
        embed = E.clan_move_embed(
            e.name,
            e.player_tag,
            await self._clan_name(from_clan),
            e.new_clan_name,
            e.new_clan_tag,
            own_clan=target["guild_id"] in own_guilds,
            badge_url=await self._badge(from_clan),
            at=datetime.now(UTC),
            since=e.since,
        )
        if target["color"] is not None:
            embed.color = discord.Color(target["color"])
        ping = f"<@&{target['ping_role_id']}>" if target["ping_role_id"] else None
        await send_to_channel(
            self.bot,
            target["channel_id"],
            content=ping,
            embed=embed,
            view=E.profile_view(e.player_tag),
            what=f"join_leave log of {from_clan} (server {target['guild_id']})",
        )

    @commands.Cog.listener()
    async def on_clash_role_change(self, e: ev.RoleChanged) -> None:
        def build(ctx: E.PlayerContext) -> discord.Embed:
            return E.role_change_embed(
                e.clan_name,
                e.name,
                e.player_tag,
                e.old_role,
                e.new_role,
                town_hall=ctx.town_hall,
                trophies=ctx.trophies,
                league=ctx.league,
                badge_url=ctx.badge_url,
                at=ctx.at,
                brief=ctx.brief,
            )

        order = -ROLE_RANK.get(e.new_role, 0)
        await self._tell(e.clan_tag, "role_change", lambda: self._player_post(e, build, order))

    async def _player_context(self, clan_tag: str, player_tag: str) -> E.PlayerContext:
        """The player's stored profile and clan for a player post."""
        player = await self.db.get_player_row(player_tag)
        return E.PlayerContext(
            town_hall=player["town_hall"] if player else None,
            league=player["league"] if player else None,
            trophies=player["trophies"] if player else None,
            clan_name=await self._clan_name(clan_tag),
            badge_url=await self._badge(clan_tag),
            at=datetime.now(UTC),
        )

    async def _player_post(self, e: Any, build: Callable[[E.PlayerContext], discord.Embed], order: int = 0):
        ctx = await self._player_context(e.clan_tag, e.player_tag)
        since = e.since if isinstance(e, ev.Change) else None
        return E.MemberPost(e.player_tag, build(ctx), build(replace(ctx, brief=True)), since, order)

    async def _player_log(
        self, e: Any, log_type: str, build: Callable[[E.PlayerContext], discord.Embed], order: int = 0
    ) -> None:
        """Collect ``build(context)`` for the clan's ``log_type`` log, if anyone follows it. ``order``: its
        place among many."""
        if e.clan_tag and await self.db.clan_log_targets(e.clan_tag, log_type):
            post = await self._player_post(e, build, order)
            self._members[e.clan_tag, log_type].append(post)

    @commands.Cog.listener()
    async def on_clash_name_change(self, e: ev.NameChanged) -> None:
        await self._player_log(
            e,
            "name_change",
            lambda ctx: E.name_change_embed(e.player_tag, e.old_name, e.new_name, ctx),
        )

    @commands.Cog.listener()
    async def on_clash_town_hall_upgrade(self, e: ev.TownHallUpgraded) -> None:
        await self._player_log(
            e,
            "town_hall",
            lambda ctx: E.town_hall_embed(e.name, e.player_tag, e.old_level, e.new_level, ctx),
            order=-e.new_level,
        )

    @commands.Cog.listener()
    async def on_clash_units_upgraded(self, e: ev.UnitsUpgraded) -> None:
        if not e.clan_tag or not e.changes:
            return
        await self._clan_name(e.clan_tag)
        entry = self._upgrades[e.clan_tag].setdefault(e.player_tag, [e.name, e.town_hall, {}])
        entry[0], entry[1] = e.name, e.town_hall
        merge_unit_changes(entry[2], e.changes)
        self._note_late("upgrades", e)

    @commands.Cog.listener()
    async def on_clash_super_troops_boosted(self, e: ev.SuperTroopsBoosted) -> None:
        if not e.clan_tag or not e.troops:
            return
        await self._clan_name(e.clan_tag)
        entry = self._boosts[e.clan_tag].setdefault(e.player_tag, [e.name, []])
        entry[0] = e.name
        entry[1].extend(t for t in e.troops if t not in entry[1])
        self._note_late("super_troops", e)

    @commands.Cog.listener()
    async def on_clash_war_preference(self, e: ev.WarPreferenceChanged) -> None:
        await self._player_log(
            e,
            "war_preference",
            lambda ctx: E.war_preference_embed(e.name, e.player_tag, e.opted_in, ctx),
        )

    @commands.Cog.listener()
    async def on_clash_league_change(self, e: ev.LeagueChanged) -> None:
        await self._player_log(
            e,
            "league_change",
            lambda ctx: E.league_change_embed(e.name, e.player_tag, e.old_league, e.new_league, ctx),
            order=-(tier_number(e.new_league) or 0),
        )

    # ------------------------------------------------------------------ war listeners

    async def _war_with_clan(self, clan_tag: str, war: Any) -> dict[str, Any]:
        """The war row with our clan's name and badge filled in (wars stored before those were
        kept have neither until their next poll)."""
        out = dict(war)
        out.setdefault("clan_tag", clan_tag)
        if not out.get("clan_name"):
            out["clan_name"] = await self._clan_name(clan_tag)
        if not out.get("clan_badge_url"):
            out["clan_badge_url"] = await self._badge(clan_tag)
        return out

    async def _in_turn(self, e: Any, news: Callable[[Any], AsyncIterator[WarPost]]) -> list[Any]:
        """Send what an event of a clan's wars brings (``news`` makes the posts from it), after what the
        events before it brought. The next one waits only until these posts are on their way to their
        channels, not for Discord. Returns the posts sent, as ``send_clan_log`` does."""
        sending: list[asyncio.Task[list[Any]]] = []
        first: dict[int, tuple[Any, asyncio.Task[list[Any]]]] = {}  # channel -> its subscription, the post

        async def send(target: Any, post: WarPost, before: tuple[Any, asyncio.Task[list[Any]]] | None) -> Any:
            if post.repeats and before is not None:
                if target["ping_role_id"] in (None, before[0]["ping_role_id"]) and await before[1]:
                    return []  # the channel has just got all of it
            only = [target["channel_id"]]
            return await send_clan_log(self.bot, e.clan_tag, post.log_type, post.embed, only=only)

        async with self._turns[e.clan_tag]:
            try:
                async for post in news(e):
                    for target in await self.db.clan_log_targets(e.clan_tag, post.log_type):
                        before = first.get(target["channel_id"])
                        sending.append(asyncio.create_task(send(target, post, before)))
                        first.setdefault(target["channel_id"], (target, sending[-1]))
            except Exception:  # the posts before it still go out
                log.exception("A post about the war of %s is missing", e.clan_tag)
        await send_all(sending)
        return [sent for task in sending if task.exception() is None for sent in task.result()]

    @commands.Cog.listener()
    async def on_clash_war_attack(self, e: ev.WarAttackMade) -> None:
        await self._in_turn(e, self._attack_news)

    async def _attack_news(self, e: ev.WarAttackMade) -> AsyncIterator[WarPost]:
        # Attacks only found once the war was over (the bot missed its end) are news while its end is.
        if e.war.get("state") == "warEnded" and not E.state_is_news(e.war, "warEnded", datetime.now(UTC)):
            return
        log_type = "cwl_attacks" if e.war.get("war_type") == "cwl" else "war_attacks"
        if not await self.db.clan_log_targets(e.clan_tag, log_type):
            return
        war = await self._war_with_clan(e.clan_tag, e.war)
        at = E.happened(e.war.get("end_time"), datetime.now(UTC))  # at the latest
        embed = E.war_attack_embed(war, e.attack, e.attacker_name, e.defender_name, at=at)
        yield WarPost(log_type, E.found_late(embed, e.since, at))

    async def _cwl_place(self, war: Mapping[str, Any]) -> RoundPlace | None:
        """The clan's place in its CWL group after the war's round. None: no CWL cog, no answer within
        PLACE_TIMEOUT seconds, or any error."""
        try:
            cog = self.bot.get_cog("CWL")
            if cog is None:
                return None
            return await self._soon(cog.place_after_round(war["clan_tag"], war["cwl_round"]), PLACE_TIMEOUT)
        except Exception as err:
            log.debug("No CWL place for %s: %r", war.get("clan_tag"), err)
            return None

    async def _add_place(self, result: PlacelessResult) -> None:
        """Write the clan's place after the round into its result, which didn't wait for it, or see when to
        ask again."""
        place = await self._cwl_place(result.war)
        if place is not None and place.line:
            await send_all(
                self._update(target, message, E.with_place(embed, place.line, final=place.final))
                for target, message, embed in result.posts
            )
            return
        now = datetime.now(UTC)
        if place is not None and place.over_at is not None and place.over_at > now:
            result.ask_at, result.until = place.over_at, place.over_at + PLACE_PATIENCE
        else:
            result.ask_at = now + PLACE_LOOK
        if result.ask_at < result.until:
            self._placeless.append(result)

    @commands.Cog.listener()
    async def on_clash_cwl_round_prepared(self, e: ev.CWLRoundPrepared) -> None:
        await self._in_turn(e, self._preparation_news)

    async def _preparation_news(self, e: ev.CWLRoundPrepared) -> AsyncIterator[WarPost]:
        """A CWL round's preparation: the matchup post, and who joined or left the lineup since the
        round before. Each goes out once per clan, CWL and round, even across restarts."""
        since = e.locks_at - CWL_LENGTH
        added, removed = await self._lineup_changes(e.clan_tag, e.season, e.round_no, e.lineup, since)
        name, badge = await self._clan_name(e.clan_tag), await self._badge(e.clan_tag)
        at = E.happened(e.prepared_at, datetime.now(UTC))
        told = False
        try:
            if await self.db.clan_log_targets(e.clan_tag, "war_state") and await mark_round_post(
                self.db, e.clan_tag, e.season, e.round_no, "prep", since=since
            ):
                embed = E.cwl_prep_embed(
                    e, clan_name=name, clan_badge_url=badge, added=added, removed=removed, at=at
                )
                told = True
                yield WarPost("war_state", embed)
        except Exception:
            log.exception("Couldn't post the CWL preparation of %s round %s", e.clan_tag, e.round_no)
        # Marked even when nobody changed: after a restart the preparation is found again, and who changed
        # since is told as the battle day begins, in every channel (_late_changes).
        first = await self.db.clan_log_targets(e.clan_tag, "cwl_lineup_change") and await mark_round_post(
            self.db, e.clan_tag, e.season, e.round_no, "lineup", since=since
        )
        if not (added or removed):
            return
        if first:
            embed = E.cwl_lineup_embed(
                e.round_no, added, removed, clan_name=name, clan_tag=e.clan_tag, badge_url=badge, at=at
            )
            told = True
            yield WarPost("cwl_lineup_change", embed, repeats=True)
        if told:
            tags = [tag for tag, _, _ in e.lineup]
            await mark_lineup_told(self.db, e.clan_tag, e.season, e.round_no, tags, since=since)

    async def _lineup_changes(
        self,
        clan_tag: str,
        season: str,
        round_no: int,
        lineup: Sequence[tuple[str, str, int | None]],
        since: datetime,
    ) -> E.LineupChanges:
        """Who came into a CWL round's lineup and who went out since the round before: nobody in round 1, or
        while the one before isn't stored."""
        previous = await round_lineup(self.db, clan_tag, season, round_no - 1, since=since)
        if previous is None:
            return E.NO_CHANGES
        before, now = {tag for tag, _, _ in previous}, {tag for tag, _, _ in lineup}
        return (
            [E.LineupPlayer(name, tag, th) for tag, name, th in lineup if tag not in before],
            [E.LineupPlayer(name, tag, th) for tag, name, th in previous if tag not in now],
        )

    async def _late_changes(self, war: Mapping[str, Any]) -> E.LineupChanges:
        """``_lineup_changes`` as a CWL round's battle day begins, if no post has shown this lineup yet:
        leaders can change it until then."""
        season, round_no, start = war.get("cwl_season"), war.get("cwl_round"), war.get("start_time")
        if war.get("war_type") != "cwl" or not (season and round_no and start):
            return E.NO_CHANGES
        clan_tag, since = war["clan_tag"], datetime.fromisoformat(start) - CWL_LENGTH
        lineup = await round_lineup(self.db, clan_tag, season, round_no, since=since)
        if lineup is None:
            return E.NO_CHANGES
        changes = await self._lineup_changes(clan_tag, season, round_no, lineup, since)
        tags = [tag for tag, _, _ in lineup]
        if any(changes) and await mark_lineup_told(self.db, clan_tag, season, round_no, tags, since=since):
            return changes
        return E.NO_CHANGES

    @commands.Cog.listener()
    async def on_clash_war_state(self, e: ev.WarStateChanged) -> None:
        sent = await self._in_turn(e, self._war_news)
        results = [post for post in sent if post[0]["log_type"] == "war_state"]
        over = e.new_state == "warEnded" and e.war.get("war_type") == "cwl" and e.war.get("cwl_round")
        if results and over:
            now = datetime.now(UTC)
            await self._add_place(PlacelessResult(e.war, results, now, now + PLACE_PATIENCE))

    async def _war_rows(self, table: str, war_id: int) -> list[dict[str, Any]]:
        """A war's stored members or attacks, as dicts: the posts read optional columns with .get, which
        rows don't have."""
        return [dict(r) for r in await self.db.fetchall(f"SELECT * FROM {table} WHERE war_id = ?", (war_id,))]

    async def _war_news(self, e: ev.WarStateChanged) -> AsyncIterator[WarPost]:
        now = datetime.now(UTC)
        war = await self._war_with_clan(e.clan_tag, e.war)
        # A preparation or battle day the bot only noticed late (it was down) isn't news any more, nor
        # an end found hours late or with no known result: then neither result nor missed attacks post.
        if not E.state_is_news(war, e.new_state, now):
            return
        members: list[dict[str, Any]] = []
        attacks: list[dict[str, Any]] = []
        summary = None
        reads_failed = False
        try:
            if e.new_state in ("preparation", "warEnded"):
                members = await self._war_rows("war_members", e.war["id"])
            if e.new_state == "warEnded":
                attacks = await self._war_rows("war_attacks", e.war["id"])
        except Exception:  # the post goes out without the extras, and no missed-attacks post
            log.exception("Couldn't read the war of %s", e.clan_tag)
            reads_failed = True
        if e.new_state == "warEnded" and not reads_failed:
            try:
                summary = summarize_war(e.war, members, attacks)
            except Exception:  # the result post goes out without the extras
                log.exception("Couldn't summarize the war of %s", e.clan_tag)
        changes = E.NO_CHANGES
        if e.new_state == "inWar":
            try:
                changes = await self._late_changes(e.war)
            except Exception:  # the battle day's post still goes out, without them
                log.exception("Couldn't compare the CWL lineup of %s", e.clan_tag)
        embed = E.war_state_embed(war, e.new_state, at=now, members=members, summary=summary, changes=changes)
        yield WarPost("war_state", embed)
        if any(changes):
            embed = E.cwl_lineup_embed(
                war["cwl_round"],
                *changes,
                clan_name=war["clan_name"],
                clan_tag=e.clan_tag,
                badge_url=war["clan_badge_url"],
                at=E.happened(war["start_time"], now),
            )
            yield WarPost("cwl_lineup_change", embed, repeats=True)
        if e.new_state != "warEnded" or e.old_state is None or reads_failed:
            return
        # The bot missed the end and the war log counts attacks it never saw: a post would name
        # players whose last attacks weren't seen.
        if sum(not a["is_opponent"] for a in attacks) < (e.war.get("clan_attacks") or 0):
            return
        per = attacks_per(e.war)
        missed = E.missed_attacks(members, attacks, per)
        tags = [m["player_tag"] for m, _ in missed]
        gone = await outside_clan(self.db, e.clan_tag, tags, e.war.get("end_time") or now.isoformat())
        log_type = "cwl_missed" if e.war.get("war_type") == "cwl" else "war_missed"
        embed = E.missed_attacks_embed(war, missed, per, at=now, outside=gone)
        none_missed = summary is not None and summary.possible and not missed  # as the result says already
        yield WarPost(log_type, embed, repeats=bool(none_missed))

    # ------------------------------------------------------------------ capital listeners

    @commands.Cog.listener()
    async def on_clash_capital_contribution(self, e: ev.CapitalContribution) -> None:
        await self._player_log(
            e,
            "capital_contributions",
            lambda ctx: E.capital_contribution_embed(e.name, e.player_tag, e.amount, ctx),
            order=-e.amount,
        )

    @commands.Cog.listener()
    async def on_clash_raid_attack(self, e: ev.RaidAttacksMade) -> None:
        # A weekend's last attacks and its summary, found long after it ended (the bot was off), are only
        # stored.
        if not E.is_news(e.weekend_end, datetime.now(UTC)):
            return

        def build(ctx: E.PlayerContext) -> discord.Embed:
            ctx = replace(ctx, at=E.happened(e.weekend_end, ctx.at))  # at the latest
            return E.raid_attack_embed(
                e.name, e.attacks, e.loot, e.total_attacks, e.attack_limit, tag=e.player_tag, ctx=ctx
            )

        await self._tell(e.clan_tag, "capital_raids", lambda: self._player_post(e, build, -e.loot))

    @commands.Cog.listener()
    async def on_clash_raid_end(self, e: ev.RaidWeekendEnded) -> None:
        now = datetime.now(UTC)
        season = await self.db.fetchone(
            "SELECT * FROM raid_seasons WHERE clan_tag = ? AND start_time = ?", (e.clan_tag, e.start_time)
        )
        if not E.is_news(season["end_time"], now):
            return
        members = await self.db.fetchall(
            "SELECT m.*, p.town_hall FROM raid_members m LEFT JOIN players p USING (player_tag) "
            "WHERE m.clan_tag = ? AND m.start_time = ?",
            (e.clan_tag, e.start_time),
        )
        embed = E.raid_summary_embed(
            await self._clan_name(e.clan_tag),
            season,
            members,
            clan_tag=e.clan_tag,
            badge_url=await self._badge(e.clan_tag),
            at=now,
        )
        await send_clan_log(self.bot, e.clan_tag, "capital_summary", embed)

    # ------------------------------------------------------------------ server listeners

    @commands.Cog.listener()
    async def on_clash_maintenance(self, e: ev.MaintenanceChanged) -> None:
        embed = E.maintenance_embed(e.started, e.at, e.since, outage=e.outage, refused=e.refused)
        await send_all(
            send_to_channel(
                self.bot, row["channel_id"], embed=embed, what=f"maintenance log (server {row['guild_id']})"
            )
            for row in await self.db.server_log_targets("maintenance")
        )


async def setup(bot) -> None:
    await bot.add_cog(Logs(bot))
