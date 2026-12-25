"""``/logs panel``: one private page to switch many logs on or off from menus, for one clan or for all
of them, and the server's own logs; and the button on ``/setup clan``'s confirmation that opens it.

It takes its names and channel check from ``cogs.logs``, which therefore imports it only inside its
command."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

import discord
from discord.utils import escape_markdown

from clashhero.cogs._accounts_ui import MAX_OPTIONS
from clashhero.cogs._base import check_can_post, closed_channels, closed_lines
from clashhero.cogs._log_embeds import clan_author
from clashhero.cogs._roster_views import EphemeralView
from clashhero.cogs._war_embeds import bold_count
from clashhero.cogs.logs import SAID_THERE, log_field_name, private_lines
from clashhero.constants import CLAN_LOG_TYPES, SERVER_LOG_TYPES
from clashhero.repos import overview
from clashhero.repos.war import private_war_logs
from clashhero.services.emojis import EMOJIS
from clashhero.utils.checks import require
from clashhero.utils.fmt import MISSING, clip, guild_color, name_and_tag
from clashhero.utils.resolve import ResolveError, resolve_clan
from clashhero.utils.style import ICONS, chip, fail_embed, ok_embed

# The logs as the page and the menu group them: (app emoji, the emoji used until it's uploaded, what
# gets posted and how often). The last is the menu's description: at most 100 characters, and phones
# cut it sooner, so how often comes first.
CLAN_GROUPS: dict[str, dict[str, tuple[str, str, str]]] = {
    "Members": {
        "join_leave": ("ui_castle", "🚪", "Can be a lot: each join and leave, and the clan they went to"),
        "role_change": ("ui_arrow_up", "🔼", "Each promotion and demotion"),
        "name_change": ("", "✏️", "Each time a member changes their name"),
        "town_hall": ("th19", "🏠", "Each time a member reaches a new Town Hall"),
        "upgrades": ("ui_heroes", "👑", "Posts a lot: every troop, spell, hero, pet and equipment level"),
        "super_troops": ("super_barbarian", "💪", "Each time a member boosts a super troop"),
        "donations": ("ui_donate_troops", "🎁", "Posts a lot: who gave and got troops, up to once a minute"),
    },
    "War and CWL": {
        "war_state": ("ui_sword", "⚔️", "Each war and CWL round: preparation, battle day and result"),
        "war_attacks": ("ui_sword", "⚔️", "Posts a lot: every attack of both sides in a war"),
        "war_missed": ("ui_sword", "⚔️", "Once after each war: who didn't use all attacks"),
        "cwl_attacks": ("ui_cwl_star", "🏆", "Posts a lot: every attack of both sides in CWL"),
        "cwl_missed": ("ui_cwl_star", "🏆", "Once after each CWL round: who didn't attack"),
        "cwl_lineup_change": ("ui_cwl_star", "🏆", "Up to twice a CWL round: who came in and who went out"),
        "war_preference": ("ui_shield", "🛡️", "Each time a member opts in or out of war"),
    },
    "Capital": {
        "capital_raids": ("ui_sword", "⚔️", "Posts a lot on raid weekends: each member's attacks and loot"),
        "capital_contributions": ("res_capital_gold", "🪙", "Can be a lot: each Capital Gold contribution"),
        "capital_summary": ("res_raid_medal", "🏅", "Once a week, after the raids: totals and raiders"),
    },
    "Ranked and Legends": {
        "legend_battles": ("lt_legend_league_i", "🏅", "Posts a lot: ranked battles from Dragon League up"),
        "legend_daily": ("lt_legend_league_i", "🏅", "Once a day: ranked trophies, from Dragon League up"),
        "league_change": ("res_trophy", "🏆", "Each member who moves to another league, many on Mondays"),
    },
    "Clan": {
        "clan_achievements": ("ui_xp", "🎖️", "Rare: a new clan level, league or Capital Hall"),
        "clan_settings": ("", "⚙️", "Rare: a new description, requirement, label or other setting"),
        "clan_games": ("ui_clan_games", "🎯", "Posts a lot during Clan Games: who earned how many points"),
    },
}
SERVER_LOGS: dict[str, tuple[str, str, str]] = {
    "flag_alert": ("", "🚩", "Each time a player with a ban or strike joins one of the clans"),
    "roster_change": ("", "📋", "Each signup, move, removal, lock and scoring change on a roster"),
    "maintenance": ("", "🛠️", "Each maintenance break or outage: when it starts and when it's over"),
    "welcome": ("", "🔗", "Each time a Clash account is linked or verified"),
}
LOGS = {kind: about for group in (*CLAN_GROUPS.values(), SERVER_LOGS) for kind, about in group.items()}
# What **Pick the usual ones** ticks: what nearly every clan wants, and quiet but for the join log.
USUAL_LOGS = (
    "join_leave",
    "role_change",
    "town_hall",
    "war_state",
    "war_missed",
    "cwl_missed",
    "cwl_lineup_change",
    "capital_summary",
)

# The buttons' icons, looked up as the logs' are.
BUTTON_ICONS = {
    "switch_on": ("ui_arrow_up", "➕"),
    "switch_off": ("ui_arrow_down", "➖"),
    "usual": ("", "☑️"),
    "swap": ("", "📜"),
    "put_back": ("", "↩️"),
}

ALL_CLANS, MORE_CLANS = "all", "more"  # the clan menu's options that aren't a clan's tag
CLANS_PER_PAGE = MAX_OPTIONS - 2  # of the clan menu, when they don't all fit beside "All clans"
LOG_CHANNELS = [discord.ChannelType.text, discord.ChannelType.news]
MOVED_SHOWN = 8  # logs that this panel moved, named one by one
LogKey = tuple[str | None, str]  # a clan's tag (None: one of the server's own logs), and the log type
NO_CLANS = "No clans are linked to this server yet. Use `/setup clan` first, then pick their logs here."


def _icon(name: str, fallback: str) -> str:
    return EMOJIS.get(name) or fallback


def log_icon(kind: str) -> str:
    return _icon(*LOGS[kind][:2])


def log_name(kind: str) -> str:
    return log_field_name(kind, SERVER_LOG_TYPES if kind in SERVER_LOGS else CLAN_LOG_TYPES)


def posts_where(channels: Sequence[int], clans: int, closed: Collection[int]) -> str:
    """Where a log posts: ``channels`` is the channel of each clan it's on for, of the ``clans``
    shown. Different channels are counted; when it's off for some of the clans, ``2/3`` follows."""
    if not channels:
        return MISSING
    different = set(channels)
    text = f"<#{channels[0]}>" if len(different) == 1 else f"{len(different)} channels"
    if not different.isdisjoint(closed):
        text = f"{ICONS['warning']} {text}"
    return text if len(channels) == clans else f"{text} {_share(len(channels), clans)}"


def _share(on: int, clans: int) -> str:
    """For how many of the clans a log is on: short, as a phone breaks a longer line in two. The
    small print spells it out."""
    return chip(f"{on}/{clans}")


def moved_lines(moved: Mapping[LogKey, tuple[int, int]]) -> list[str]:
    """Where the ``moved`` logs posted before: a line for each log type, in the page's order."""
    before: dict[str, dict[int, None]] = {}
    for (_, kind), (first, _) in moved.items():
        before.setdefault(kind, {})[first] = None
    lines = []
    for kind, channels in sorted(before.items(), key=lambda log: list(LOGS).index(log[0])):
        named = ", ".join(f"<#{c}>" for c in channels) if len(channels) <= 3 else f"{len(channels)} channels"
        lines.append(f"{log_icon(kind)} {log_name(kind)}: {named}")
    more = len(lines) - MOVED_SHOWN
    return [*lines[:MOVED_SHOWN], f"… and {more} more"] if more > 0 else lines


def start_channel(channel: Any) -> int | None:
    """The channel a command was used in (a thread's own channel), if the menu can hold it."""
    channel = getattr(channel, "parent", None) or channel
    return channel.id if getattr(channel, "type", None) in LOG_CHANNELS else None


def _clan_name(row: Mapping[str, Any]) -> str:
    return row["name"] or row["clan_tag"]


def _who(clans: Sequence[Mapping[str, Any]]) -> str:
    """The clans in a sentence: one by its name, several by their number."""
    if len(clans) == 1:
        return f"**{escape_markdown(_clan_name(clans[0]))}**"
    return bold_count(len(clans), "clan")


class _ClanSelect(discord.ui.Select):
    """All clans first, then each clan. When they don't all fit, the last option turns the page."""

    def __init__(self) -> None:
        super().__init__(placeholder="Pick a clan", row=0)

    def refresh(self, clans: Sequence[Mapping[str, Any]], current: str | None, start: int) -> None:
        """Offer the clans from number ``start`` on, ``current`` (None: all clans) ticked."""
        total = len(clans)
        shown = clans if total < MAX_OPTIONS else clans[start : start + CLANS_PER_PAGE]
        options = [discord.SelectOption(label=f"All {total} clans", value=ALL_CLANS, default=current is None)]
        options += [
            discord.SelectOption(
                label=clip(_clan_name(c), 100),
                value=c["clan_tag"],
                description=c["clan_tag"],
                default=c["clan_tag"] == current,
            )
            for c in shown
        ]
        if len(shown) < total:
            options.append(
                discord.SelectOption(
                    label="More clans",
                    value=MORE_CLANS,
                    description=f"Shown now: {start + 1} to {start + len(shown)} of {total}",
                )
            )
        self.options = options

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: LogPanel = self.view  # type: ignore[assignment]
        await panel.pick_clan(interaction, self.values[0])


class _LogSelect(discord.ui.Select):
    """The page's logs, to tick any number of; each says what it posts and how often."""

    def __init__(self) -> None:
        super().__init__(placeholder="Tick the logs to switch on or off", min_values=0, row=1)

    def refresh(self, kinds: Collection[str], ticked: Collection[str]) -> None:
        self.options = [
            discord.SelectOption(
                label=log_name(kind),
                value=kind,
                description=LOGS[kind][2],
                emoji=discord.PartialEmoji.from_str(log_icon(kind)),
                default=kind in ticked,
            )
            for kind in kinds
        ]
        self.max_values = len(self.options)

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: LogPanel = self.view  # type: ignore[assignment]
        await panel.tick(interaction, self.values)


class _ChannelSelect(discord.ui.ChannelSelect):
    def __init__(self) -> None:
        super().__init__(placeholder="Channel to post in", channel_types=LOG_CHANNELS, row=2)

    def refresh(self, channel_id: int | None) -> None:
        kind = discord.SelectDefaultValueType.channel
        self.default_values = [discord.SelectDefaultValue(id=channel_id, type=kind)] if channel_id else []

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: LogPanel = self.view  # type: ignore[assignment]
        await panel.pick_channel(interaction, self.values[0].id)


class LogPanel(EphemeralView):
    """``/logs panel``: where each log of a clan (or of all clans) posts, menus for the clan, the logs
    and the channel, and buttons that switch the ticked logs on or off. Logs that posted in another
    channel move with Switch on: the page names them from then on, and one more button puts them back.
    Another button swaps the page for the server's own logs and back. Private, for bot managers; every
    control checks again."""

    def __init__(
        self,
        bot,
        guild_id: int,
        clan_tag: str | None,
        channel_id: int | None,
        *,
        color: discord.Color | None,
    ) -> None:
        super().__init__(timeout=900)
        self.bot, self.guild_id, self.color = bot, guild_id, color
        self.clan_tag = clan_tag  # None: all clans
        self.channel_id = channel_id  # where Switch on posts
        self.server = False  # the page of the server's own logs
        self.ticked: set[str] = set()  # on both pages: no log type is on both
        self.clans: list[Any] = []
        self.clan_logs: dict[tuple[str, str], int] = {}  # (clan tag, log type) -> channel
        self.server_logs: dict[str, int] = {}  # log type -> channel
        # What Switch on moved: the channel before the first time and the one since the last, for the
        # clans' logs (False) and for the server's own (True).
        self.moved: dict[bool, dict[LogKey, tuple[int, int]]] = {False: {}, True: {}}
        self.asked: set[int] = set()  # channels Discord was asked about
        self.closed: dict[int, str] = {}  # log channels that take no posts, and why
        self.first_clan: int | None = None  # the clan menu starts here (None: where the clan shown is)
        self.clan_select = _ClanSelect()
        self.log_select = _LogSelect()
        self.channel_select = _ChannelSelect()
        for name, icon in BUTTON_ICONS.items():
            getattr(self, name).emoji = discord.PartialEmoji.from_str(_icon(*icon))

    @classmethod
    async def send(cls, interaction: discord.Interaction, clan_tag: str | None = None) -> None:
        """Answer ``interaction`` privately with the panel for ``clan_tag``, else for the channel's
        default clan, else for all clans."""
        bot, guild_id = interaction.client, interaction.guild_id
        if clan_tag is None:
            clan_tag = await bot.db.get_channel_clan(interaction.channel_id)
        channel_id = start_channel(interaction.channel)
        panel = cls(bot, guild_id, clan_tag, channel_id, color=await guild_color(bot, guild_id))
        await panel.reload()
        await interaction.response.send_message(embed=panel.embed(), view=panel, ephemeral=True)
        panel.origin = interaction

    # ------------------------------------------------------------------ the page

    @property
    def kinds(self) -> list[str]:
        """The log types of the page shown, in its order."""
        groups = [SERVER_LOGS] if self.server else CLAN_GROUPS.values()
        return [kind for group in groups for kind in group]

    @property
    def clans_shown(self) -> list[Any]:
        return [c for c in self.clans if self.clan_tag in (None, c["clan_tag"])]

    def channels(self, kind: str) -> list[int]:
        """The channel of each clan shown that has the log on (or the server's, for its own logs)."""
        if self.server:
            return [self.server_logs[kind]] if kind in self.server_logs else []
        keys = [(c["clan_tag"], kind) for c in self.clans_shown]
        return [self.clan_logs[key] for key in keys if key in self.clan_logs]

    async def reload(self) -> str | None:
        """Read the linked clans and where their logs post, as they are now (another manager may have
        changed them), and redraw the controls. If the clan shown was unlinked, the page turns to the
        others with nothing ticked, so that no press meant for that clan changes theirs, and the tag
        of that clan is returned."""
        db = self.bot.db
        self.clans = await db.get_guild_clan_rows(self.guild_id)
        tags = [c["clan_tag"] for c in self.clans]
        unlinked = None
        if not self.server:  # the server's own logs are no clan's: there this waits for the way back
            if self.clan_tag not in (None, *tags):
                unlinked, self.clan_tag = self.clan_tag, None
            if unlinked or not tags:
                self.ticked.clear()
            if len(tags) == 1:
                self.clan_tag = tags[0]
            self.server = not tags
        self.clan_logs = await self._read(server=False)
        self.server_logs = {kind: c for (_, kind), c in (await self._read(server=True)).items()}
        await self._check_channels()
        self._draw()
        return unlinked

    async def _stored(self, *, server: bool) -> dict[LogKey, int]:
        """The channel of each log that's on: of the clans' logs, or of the server's own."""
        db = self.bot.db
        if server:
            rows = await db.fetchall("SELECT * FROM server_logs WHERE guild_id = ?", (self.guild_id,))
            return {(None, r["log_type"]): r["channel_id"] for r in rows}
        rows = await db.get_clan_logs(self.guild_id)
        return {(r["clan_tag"], r["log_type"]): r["channel_id"] for r in rows}

    async def _read(self, *, server: bool) -> dict[LogKey, int]:
        """``_stored`` for the page. It also drops the way back of each log that isn't where this panel put
        it any more: it was switched off, put back by hand or moved on since."""
        now = await self._stored(server=server)
        self.moved[server] = {key: c for key, c in self.moved[server].items() if now.get(key) == c[1]}
        return now

    async def _check_channels(self) -> None:
        """Find out which log channels take no posts, as it is now. Only what Discord said about one
        the bot doesn't know is kept: it isn't asked again."""
        used = {*self.clan_logs.values(), *self.server_logs.values()}
        unknown = {c for c in used if self.bot.get_channel(c) is None}
        known = {c: why for c, why in self.closed.items() if c in unknown & self.asked}
        self.closed = known | await closed_channels(self.bot, used - (unknown & self.asked))
        self.asked |= unknown

    def embed(self) -> discord.Embed:
        groups = {"": SERVER_LOGS} if self.server else CLAN_GROUPS
        clans = 1 if self.server else len(self.clans_shown)
        lines = [] if self.clans else [NO_CLANS, ""]
        for title, kinds in groups.items():
            if title:
                lines.append(f"**{title}**")
            for kind in kinds:
                where = posts_where(self.channels(kind), clans, self.closed)
                lines.append(f"{log_icon(kind)} {log_name(kind)}: {where}")
            lines.append("")
        if wrong := closed_lines(self.closed, (c for kind in self.kinds for c in self.channels(kind))):
            lines += [
                *wrong,
                "Let me post there, or tick the marked logs, pick another channel and press **Switch on**.",
                "",
            ]
        some = next((n for k in self.kinds if 0 < (n := len(self.channels(k))) < clans), None)
        if some:
            lines.append(f"-# {_share(some, clans)}: on for {some} of {clans} clans.")
        lines.append("-# Posts start with the next matching event.")
        if not self.server:
            lines.append("-# War start / end covers CWL rounds too: preparation, battle day and result.")
            if any(self._beside_war_posts(c["clan_tag"]) for c in self.clans_shown):
                lines.append(
                    "-# In a channel that also has War start / end, its post names the CWL lineup changes "
                    "and says when nobody missed."
                )
            lines.append("-# For a ping role or another color, use `/logs clan`.")
        e = discord.Embed(
            title="Server logs" if self.server else "Clan logs",
            description="\n".join(lines),
            color=self.color,
        )
        if self.server:
            return e
        if self.clan_tag is None:
            return e.set_author(name=f"All {clans} clans")
        clan = self.clans_shown[0]
        name = name_and_tag(clan["name"], self.clan_tag, escape=False)
        return clan_author(e, name, self.clan_tag, clan["badge_url"])

    def _beside_war_posts(self, clan_tag: str) -> bool:
        """Whether a log of the clan leaves something out, as its channel has War start / end too."""
        there = self.clan_logs.get((clan_tag, "war_state"))
        return there is not None and any(self.clan_logs.get((clan_tag, kind)) == there for kind in SAID_THERE)

    def _draw(self) -> None:
        """Put the controls of the page shown on the view: menus showing what's picked, then buttons."""
        items: list[discord.ui.Item] = [self.log_select, self.channel_select, self.switch_on, self.switch_off]
        if not self.server:
            items.append(self.usual)
            if len(self.clans) > 1:
                self.clan_select.refresh(self.clans, self.clan_tag, self._menu_start())
                items.insert(0, self.clan_select)
        if self.clans:
            self.swap.label = "Clan logs" if self.server else "Server logs"
            items.append(self.swap)
        if self.moved[self.server]:
            items.append(self.put_back)
        self.log_select.refresh(self.kinds, self.ticked)
        self.channel_select.refresh(self.channel_id)
        self.clear_items()
        for item in items:
            self.add_item(item)

    def _menu_start(self) -> int:
        """The first clan on the clan menu's page: the one turned to, else the page of the clan
        shown."""
        if self.first_clan is None or self.first_clan >= len(self.clans):
            tags = [c["clan_tag"] for c in self.clans]
            at = tags.index(self.clan_tag) if self.clan_tag else 0
            self.first_clan = at - at % CLANS_PER_PAGE
        return self.first_clan

    def _way_back(self) -> discord.Embed | None:
        """What **Put those back** would put back, and where: there for as long as the button is."""
        moved = self.moved[self.server]
        if not moved:
            return None
        whose = f", for {_who(clans)}" if (clans := self._clans_of(moved)) else ""
        lines = [f"Posted elsewhere before{whose}:", *moved_lines(moved)]
        return discord.Embed(description="\n".join(lines), color=self.color)

    def _clans_of(self, logs: Collection[LogKey]) -> list[Any]:
        tags = {tag for tag, _ in logs}
        return [c for c in self.clans if c["clan_tag"] in tags]

    async def show(self, interaction: discord.Interaction, result: discord.Embed | None = None) -> None:
        """Redraw the page in place, with what a press did under it: next to the buttons, as the page
        is longer than a phone's screen."""
        unlinked = await self.reload()
        if unlinked:
            result = fail_embed(await self._turned_from(unlinked))
        embeds = [e for e in (self.embed(), result, self._way_back()) if e is not None]
        await interaction.response.edit_message(embeds=embeds, view=self)

    async def _turned_from(self, clan_tag: str) -> str:
        """Why the page is suddenly about other clans: the one it showed was unlinked."""
        row = await self.bot.db.get_clan_row(clan_tag) or {"name": None, "clan_tag": clan_tag}
        text = f"{_who([row])} isn't linked to this server any more."
        return f"{text} This page now shows {_who(self.clans_shown)}." if self.clans else text

    # ------------------------------------------------------------------ picking

    async def pick_clan(self, interaction: discord.Interaction, value: str) -> None:
        await require(interaction)
        if value == MORE_CLANS:
            self.first_clan = self._menu_start() + CLANS_PER_PAGE  # past the last: the first again
            if self.first_clan >= len(self.clans):
                self.first_clan = 0
        else:
            self.clan_tag = None if value == ALL_CLANS else value
        await self.show(interaction)

    async def tick(self, interaction: discord.Interaction, kinds: Collection[str]) -> None:
        await require(interaction)
        self.ticked = self.ticked.difference(self.kinds).union(kinds)
        await self.show(interaction)

    async def pick_channel(self, interaction: discord.Interaction, channel_id: int) -> None:
        await require(interaction)
        self.channel_id = channel_id
        await self.show(interaction)

    # ------------------------------------------------------------------ buttons

    @discord.ui.button(label="Switch on", style=discord.ButtonStyle.success, row=3)
    async def switch_on(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._press(interaction, on=True)

    @discord.ui.button(label="Switch off", style=discord.ButtonStyle.secondary, row=3)
    async def switch_off(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._press(interaction, on=False)

    @discord.ui.button(label="Pick the usual ones", style=discord.ButtonStyle.secondary, row=3)
    async def usual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.tick(interaction, USUAL_LOGS)

    @discord.ui.button(label="Server logs", style=discord.ButtonStyle.secondary, row=3)
    async def swap(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        self.server = not self.server
        await self.show(interaction)

    @discord.ui.button(label="Put those back", style=discord.ButtonStyle.secondary, row=4)
    async def put_back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """The way back for the logs that Switch on moved, for as long as the panel is there."""
        await require(interaction)
        server, db = self.server, self.bot.db
        moved = self.moved[server]
        if not moved:  # the second click of two, after the first is done: its answer stays
            await interaction.response.defer()
            return
        async with db.batch():
            now = await self._stored(server=server)
            back = {key: channels for key, channels in moved.items() if now.get(key) in channels}
            for (tag, kind), (first, _) in back.items():
                if tag is None:
                    await db.set_server_log(self.guild_id, kind, first)
                else:
                    await db.set_clan_logs(self.guild_id, [tag], [kind], first)
        if not back:
            result = fail_embed("Somebody changed them since, so they stay as they are.")
        else:
            whose = f" for {_who(clans)}" if (clans := self._clans_of(back)) else ""
            lines = [f"Put back{whose}:", *moved_lines(back)]
            if len(back) < len(moved):
                lines += ["", "The rest stays as it is: somebody changed it since."]
            result = ok_embed("\n".join(lines))
        await self.show(interaction, result)

    async def _press(self, interaction: discord.Interaction, *, on: bool) -> None:
        await require(interaction)
        try:
            result = ok_embed(await self._switch(interaction, on))
        except ResolveError as e:  # nothing was saved
            result = fail_embed(str(e))
        await self.show(interaction, result)

    async def _switch(self, interaction: discord.Interaction, on: bool) -> str:
        """Switch the ticked logs on in the picked channel, or off, for the clans shown: all of them
        or none. Only those are written, so what another manager changed stays. Returns what
        happened."""
        db, server = self.bot.db, self.server
        kinds = [kind for kind in self.kinds if kind in self.ticked]
        clans = self.clans_shown  # looked up now: the next click may turn the page while this one waits
        if not kinds:
            raise ResolveError("Tick the logs in the menu first.")
        channel = self._post_channel(interaction) if on else None
        channel_id = channel.id if channel else None
        if server:
            async with db.batch():
                moved = await self._moved_by([None], kinds, channel_id)
                for kind in kinds:
                    await db.set_server_log(self.guild_id, kind, channel_id)
            what, who = bold_count(len(kinds), "server log"), ""
        else:
            async with db.batch():  # so that none is unlinked between this look and the change
                linked = await db.get_guild_clans(self.guild_id)
                clans = [c for c in clans if c["clan_tag"] in linked]
                tags = [c["clan_tag"] for c in clans]
                moved = await self._moved_by(tags, kinds, channel_id)
                await db.set_clan_logs(self.guild_id, tags, kinds, channel_id)
            if not clans:
                self.ticked.clear()  # as in reload: the page is about other clans now
                raise ResolveError("None of those clans is linked to this server any more.")
            what, who = bold_count(len(kinds), "log"), f" for {_who(clans)}"
        self.moved[server] = moved
        if channel is None:
            return f"{what} {'is' if len(kinds) == 1 else 'are'} now off{who}."
        text = f"{what} now {'posts' if len(kinds) == 1 else 'post'} in {channel.mention}{who}."
        if not server:
            private = await private_war_logs(db, [c["clan_tag"] for c in clans])
            silent = private_lines(private, [(c["clan_tag"], c["name"]) for c in clans], kinds)
            text = "\n".join([text, *silent])
        if self.clans and not (await overview.set_up(db, self.guild_id)).reminders:
            text += "\nNext: `/reminders create` pings members who still have attacks left."
        return text

    async def _moved_by(
        self, tags: Sequence[str | None], kinds: Sequence[str], channel_id: int | None
    ) -> dict[LogKey, tuple[int, int]]:
        """``moved`` once these logs post in the channel (None: once they're off), looked up before they
        do. One that this panel moved before keeps its first channel, as that's where it was set up."""
        server = None in tags
        before, moved = await self._stored(server=server), dict(self.moved[server])
        for key in ((tag, kind) for kind in kinds for tag in tags):
            first, last = moved.pop(key, (None, None))
            if key not in before or channel_id is None:
                continue
            if last != before[key]:  # this panel hasn't moved it, or somebody has since
                first = before[key]
            # Where nothing arrived is no channel to go back to.
            if first != channel_id and first not in self.closed:
                moved[key] = first, channel_id
        return moved

    def _post_channel(self, interaction: discord.Interaction) -> Any:
        """The picked channel; refused when the bot couldn't post in it."""
        if self.channel_id is None:
            raise ResolveError("Pick a channel to post in first.")
        channel = interaction.client.get_channel(self.channel_id)
        if channel is None:
            raise ResolveError("I can't see that channel.")
        check_can_post(interaction, channel, check_user=False)
        return channel


class SetUpLogs(EphemeralView):
    """The button on ``/setup clan``'s confirmation: the panel for the clan just linked."""

    def __init__(self, clan_tag: str) -> None:
        super().__init__(timeout=900)
        self.clan_tag = clan_tag

    @discord.ui.button(label="Set up logs", emoji="📜", style=discord.ButtonStyle.primary)
    async def open_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        # Refused if it was unlinked since: the panel would open for the other clans.
        await LogPanel.send(interaction, await resolve_clan(interaction, self.clan_tag))
