"""Army link parsing (/army) and the command overview (/help)."""

from __future__ import annotations

from collections.abc import Iterable

import discord
from discord import app_commands
from discord.ext import commands

from clashhero.cogs._base import BaseCog, ExpiringView, add_maintenance_notice
from clashhero.cogs._info_embeds import ArmySummary, army_link, army_param, summarize_army, unit_icon
from clashhero.commands_doc import (
    COMMON,
    GET_STARTED,
    GET_STARTED_TITLE,
    GUIDES,
    SECTION_ABOUT,
    for_managers,
    sections,
    server_only,
)
from clashhero.constants import COMMANDS_URL, SUPERCELL_DISCLAIMER, WEBSITE_URL
from clashhero.repos import overview
from clashhero.utils.checks import has_permission
from clashhero.utils.fmt import chunk_lines, guild_color, make_embed, plain_text
from clashhero.utils.style import ICONS, SEP, embed_pages, list_embeds


def _gear(names: list[str]) -> str:
    """A hero's pet and equipment as emojis. Until one is uploaded its name stands there, and then dots
    between them, or the name would seem to be the one of the emoji before it."""
    return (" " if all(map(unit_icon, names)) else SEP).join(unit_icon(name) or name for name in names)


def _count_line(name: str, n: int) -> str:
    icon = unit_icon(name)
    return f"{icon} `{n:>2}x` {name}" if icon else f"`{n:>3}x` {name}"


def _with_space(title: str, space: int | None) -> str:
    return title if space is None else f"{title} ({space} space)"


def army_embed_fields(summary: ArmySummary) -> list[tuple[str, str]]:
    """Heroes (with their pet and equipment as icons), troops, spells and Clan Castle, one unit per
    line with its game icon. Spells drop " Spell" where the field's title says it."""
    fields = []
    if summary.heroes:
        lines = []
        for hero, pet, eq in summary.heroes:
            gear = _gear([x for x in (pet, *eq) if x])
            lines.append(f"{unit_icon(hero)} **{hero}**".strip() + (f"{SEP}{gear}" if gear else ""))
        fields.append(("Heroes", "\n".join(lines)))
    if summary.troops:
        lines = [_count_line(name, n) for name, n, _ in summary.troops]
        fields.append((_with_space("Troops", summary.troop_space), "\n".join(lines)))
    if summary.spells:
        lines = [_count_line(name.removesuffix(" Spell"), n) for name, n, _ in summary.spells]
        fields.append((_with_space("Spells", summary.spell_space), "\n".join(lines)))
    cc = [_count_line(name, n) for name, n in summary.cc_troops + summary.cc_spells]
    if cc:
        fields.append(("Clan Castle", "\n".join(cc)))
    return fields


def add_army_fields(e: discord.Embed, fields: Iterable[tuple[str, str]]) -> None:
    """Put the ``army_embed_fields`` into an embed: heroes over its whole width, as a third of it is too
    narrow for one with a pet and two pieces of equipment, and the rest side by side."""
    for title, value in fields:
        for i, chunk in enumerate(chunk_lines(value.split("\n"), 1000)):
            name = title if i == 0 else f"{title} (cont.)"
            e.add_field(name=name, value=chunk.rstrip(), inline=title != "Heroes")


class Army(BaseCog):
    """Army links and help."""

    army = app_commands.Group(name="army", description="Army link tools")

    @army.command(
        name="link", description="Show the troops, spells, heroes and Clan Castle troops in an army link"
    )
    @app_commands.describe(
        link="In-game 'share army' link",
        name="Name for this army (optional)",
    )
    async def army_link_cmd(
        self,
        interaction: discord.Interaction,
        link: str,
        name: app_commands.Range[str, 1, 100] | None = None,
    ) -> None:
        try:
            param = army_param(link)
        except ValueError as e:
            raise app_commands.AppCommandError(str(e)) from e
        if not getattr(self.coc, "_static_data", None):
            self.coc._load_static()  # static game data is normally loaded at login
        try:
            recipe = self.coc.parse_army_link(param)
        except Exception as e:
            raise app_commands.AppCommandError("Couldn't parse that army link.") from e
        fields = army_embed_fields(summarize_army(recipe))
        if not fields:
            raise app_commands.AppCommandError("That army link is empty or unrecognized.")
        title = plain_text(name)[:256] or "Army"
        e = await make_embed(self.bot, interaction.guild_id, title=title)
        add_army_fields(e, fields)
        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(label="Copy army in game", style=discord.ButtonStyle.link, url=army_link(param))
        )
        await interaction.response.send_message(embed=e, view=view)

    # ------------------------------------------------------------------ help

    @app_commands.command(name="help", description="Where to start, and every ClashHero command by topic")
    async def help(self, interaction: discord.Interaction) -> None:
        view = HelpView(self.bot, sections(self.bot))
        e = await first_page(interaction, view.topics)
        await interaction.response.send_message(embed=e, view=view, ephemeral=True)
        await view.remember(interaction)


def command_link(bot: commands.Bot, name: str) -> str:
    """The command ``name`` ("setup clan") as Discord shows it to tap; as text while its id isn't known."""
    root = getattr(bot, "command_ids", {}).get(name.split(" ")[0])
    return f"</{name}:{root}>" if root else f"`/{name}`"


def _step(bot: commands.Bot, name: str, text: str) -> str:
    return f"{command_link(bot, name)}{SEP}{text}"


def _works_here(interaction: discord.Interaction, cmd: app_commands.Command) -> bool:
    """Whether tapping it leads somewhere. With no clan typed, a command takes the channel's or the
    server's; a direct message has neither, so there it would only ask for one."""
    if interaction.guild_id is not None:
        return True
    return not server_only(cmd) and all(p.name != "clan" for p in cmd.parameters)


async def first_page(
    interaction: discord.Interaction, topics: dict[str, list[app_commands.Command]]
) -> discord.Embed:
    """What whoever reads it still has to set up, then the commands people mostly come for."""
    bot, gid = interaction.client, interaction.guild_id
    e = await make_embed(bot, gid, title="ClashHero help")
    if start := await start_here(interaction):
        heading, lines = start
        e.add_field(name=heading, value="\n".join(lines), inline=False)
    here = {c.qualified_name for cmds in topics.values() for c in cmds if _works_here(interaction, c)}
    common = [_step(bot, name, text) for name, text in COMMON if name in here]
    e.add_field(name="What do you want to do?", value="\n".join(common), inline=False)
    rest = "Pick a topic below."
    if gid is None:
        rest += " Commands you can't tap here only work in a server."
    e.add_field(name="Everything else", value=rest, inline=False)
    return e.set_footer(text=SUPERCELL_DISCLAIMER)


async def next_steps(interaction: discord.Interaction, *, linked: bool) -> list[str]:
    """What a manager still has to set up in a server with a clan; nothing more once it posts by itself and
    reminds people. ``linked``: whether they have linked an account themselves."""
    bot, steps = interaction.client, dict(GET_STARTED)
    there = await overview.set_up(bot.db, interaction.guild_id)
    done = {"logs panel": there.logs or there.server_logs or there.live, "reminders create": there.reminders}
    if all(done.values()):
        return []
    lines = [_step(bot, name, steps[name]) for name in done if not done[name]]
    so_far, members = await bot.db.count_linked(there.clans)
    everybody = members and so_far == members
    count = f" (**{so_far}** of {members} so far)" if members else ""
    if not linked:
        text = "link your account" if everybody else f"link your account, and ask your members to{count}"
    else:
        text = "" if everybody else f"{steps['link create']}{count}"
    if text:
        lines.append(_step(bot, "link create", text))
    return lines


async def start_here(interaction: discord.Interaction) -> tuple[str, list[str]] | None:
    """The first page's heading and lines for whoever still has something to set up: the server, for its
    managers, or their own account."""
    bot, gid = interaction.client, interaction.guild_id
    new_server = gid is not None and not await bot.db.get_guild_clans(gid)
    linked = bool(await bot.db.get_linked_tags(interaction.user.id))
    if gid is not None and await has_permission(interaction):
        if new_server:
            return GET_STARTED_TITLE, [f"{i}. {_step(bot, *step)}" for i, step in enumerate(GET_STARTED, 1)]
        if lines := await next_steps(interaction, linked=linked):
            return "Next steps for your server", lines
    lines = [_step(bot, "setup clan", "a manager links your clan first")] if new_server else []
    if not linked:
        lines.append(_step(bot, "link create", "link your account"))
    return ("Start here", lines) if lines else None


def _count(cmds: list) -> str:
    return f"{len(cmds)} command{'s' if len(cmds) != 1 else ''}"


def topic_icon(title: str) -> str:
    icon = SECTION_ABOUT.get(title, ("", ""))[0]
    return ICONS.get(icon, icon)


def topic_about(title: str) -> str:
    return SECTION_ABOUT.get(title, ("", ""))[1]


MENU_SIZE = 25  # options in a select menu
MENUS = 4  # a message has five rows, and the buttons need one


class HelpView(ExpiringView):
    """The /help topic menu (a second one past 25 topics), the topic shown ticked with a button back to
    the first page, and links to the website: the topic's guide (all of them on the first page) and every
    command. The menu and the button are greyed out once it times out; the links keep working."""

    def __init__(self, bot: commands.Bot, topics: dict[str, list[app_commands.Command]]) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.topics = topics
        names = list(topics)
        self.selects: list[discord.ui.Select] = []
        for i in range(0, min(len(names), MENU_SIZE * MENUS), MENU_SIZE):
            part = names[i : i + MENU_SIZE]
            select = discord.ui.Select(
                placeholder="Choose a topic"
                + (f" ({i + 1}–{i + len(part)})" if len(names) > MENU_SIZE else ""),
                options=self._options(part, None),
            )
            select.callback = self._make_callback(select)
            self.selects.append(select)
        self.back = discord.ui.Button(label="Back to start")
        self.back.callback = self.show_first
        self.website = discord.ui.Button(
            label="All commands on the website", style=discord.ButtonStyle.link, url=COMMANDS_URL
        )
        self._draw(None)

    def _draw(self, chosen: str | None) -> None:
        """Put the controls of the page shown on the view: the chosen topic ticked and the way back, or
        neither on the first page (None)."""
        self.clear_items()
        for select in self.selects:
            select.options = self._options([o.value for o in select.options], chosen)
            self.add_item(select)
        if chosen is not None:
            self.add_item(self.back)
        for name, page in dict.fromkeys(g for topic, g in GUIDES.items() if chosen in (None, topic)):
            link = discord.ButtonStyle.link
            self.add_item(discord.ui.Button(label=name, emoji="📖", style=link, url=f"{WEBSITE_URL}{page}"))
        self.add_item(self.website)

    def expiring_items(self) -> list[discord.ui.Item]:
        return [*self.selects, self.back]

    def _options(self, names: list[str], chosen: str | None) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=name[:100],
                value=name[:100],
                description=topic_about(name) or _count(self.topics[name]),
                emoji=topic_icon(name) or None,
                default=name == chosen,
            )
            for name in names
        ]

    def _make_callback(self, select: discord.ui.Select):
        async def callback(interaction: discord.Interaction) -> None:
            await self.show(interaction, select.values[0])

        return callback

    def page(
        self, chosen: str, color: discord.Color | None = None, *, in_server: bool = True
    ) -> list[discord.Embed]:
        """The chosen topic's commands, every one (in more embeds when they don't fit one): what everybody
        can use, then what only managers can. Those that don't work where it's read are plain text."""

        def line(cmd: app_commands.Command) -> str:
            name = cmd.qualified_name
            here = in_server or not server_only(cmd)
            return f"{command_link(self.bot, name) if here else f'`/{name}`'}{SEP}{cmd.description}"

        lines = [about] if (about := topic_about(chosen)) else []
        cmds = self.topics.get(chosen, [])
        for heading, managers in (("Everyone", False), (f"{ICONS['lock']} Managers", True)):
            if part := [line(c) for c in cmds if for_managers(c) == managers]:
                lines += ["", f"**{heading}**", *part]
        title = f"{topic_icon(chosen)} {chosen}".strip()
        return list_embeds(title, lines, color=color, empty="No commands here.")

    async def show(self, interaction: discord.Interaction, chosen: str) -> None:
        self._draw(chosen)
        color = await guild_color(self.bot, interaction.guild_id)
        pages = self.page(chosen, color, in_server=interaction.guild_id is not None)
        embeds = [add_maintenance_notice(self.bot, e) for e in pages]
        await interaction.response.edit_message(embeds=embed_pages(embeds)[0], view=self)

    async def show_first(self, interaction: discord.Interaction) -> None:
        """The first page again, as /help would show it now."""
        self._draw(None)
        await interaction.response.edit_message(embed=await first_page(interaction, self.topics), view=self)


async def setup(bot) -> None:
    await bot.add_cog(Army(bot))
