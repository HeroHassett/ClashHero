"""Army link parsing (/army) and the command overview (/help)."""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from clashhero.cogs._base import BaseCog, ExpiringView, add_maintenance_notice
from clashhero.cogs._info_embeds import ArmySummary, army_link, army_param, summarize_army, unit_icon
from clashhero.commands_doc import SECTION_TITLES
from clashhero.constants import SUPERCELL_DISCLAIMER
from clashhero.utils.fmt import chunk_lines, guild_color, make_embed
from clashhero.utils.style import SEP, embed_pages, list_embeds


def _unit(name: str) -> str:
    """A unit's emoji, or its name until the emoji is uploaded."""
    return unit_icon(name) or name


def _count_line(name: str, n: int) -> str:
    icon = unit_icon(name)
    return f"{icon} `{n:>2}x` {name}" if icon else f"`{n:>3}x` {name}"


def army_embed_fields(summary: ArmySummary) -> list[tuple[str, str]]:
    """Heroes (with their pet and equipment as icons), troops, spells and Clan Castle, one unit per
    line with its game icon."""
    fields = []
    if summary.heroes:
        lines = []
        for hero, pet, eq in summary.heroes:
            gear = " ".join(_unit(x) for x in [pet, *eq] if x)
            lines.append(f"{unit_icon(hero)} **{hero}**".strip() + (f" · {gear}" if gear else ""))
        fields.append(("Heroes", "\n".join(lines)))
    if summary.troops:
        fields.append(
            (
                f"Troops ({summary.troop_space} space)",
                "\n".join(_count_line(name, n) for name, n, _ in summary.troops),
            )
        )
    if summary.spells:
        fields.append(
            (
                f"Spells ({summary.spell_space} space)",
                "\n".join(_count_line(name, n) for name, n, _ in summary.spells),
            )
        )
    cc = [_count_line(name, n) for name, n in summary.cc_troops + summary.cc_spells]
    if cc:
        fields.append(("Clan Castle", "\n".join(cc)))
    return fields


class Army(BaseCog):
    """Army links and help."""

    army = app_commands.Group(name="army", description="Army link tools")

    @army.command(name="link", description="Show the troops, spells, heroes and CC in an army link")
    @app_commands.describe(link="In-game 'share army' link", name="Optional name for this army")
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
        summary = summarize_army(recipe)
        if not (summary.troops or summary.spells or summary.heroes or summary.cc_troops):
            raise app_commands.AppCommandError("That army link is empty or unrecognised.")
        e = await make_embed(self.bot, interaction.guild_id, title=name or "Army")
        for title, value in army_embed_fields(summary):
            for i, chunk in enumerate(chunk_lines(value.split("\n"), 1000)):
                e.add_field(name=title if i == 0 else f"{title} (cont.)", value=chunk, inline=True)
        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(label="Copy army in game", style=discord.ButtonStyle.link, url=army_link(param))
        )
        await interaction.response.send_message(embed=e, view=view)

    # ------------------------------------------------------------------ help

    @app_commands.command(name="help", description="Overview of every ClashHero command")
    async def help(self, interaction: discord.Interaction) -> None:
        categories = command_catalog(self.bot)
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title="ClashHero help",
            description="Pick a category below to see its commands.\n\n"
            + "\n".join(f"**{cat}**{SEP}{_count(cmds)}" for cat, cmds in categories.items()),
        )
        e.set_footer(text=SUPERCELL_DISCLAIMER)
        view = HelpView(self.bot, categories)
        await interaction.response.send_message(embed=e, view=view, ephemeral=True)
        await view.remember(interaction)


def _count(cmds: list) -> str:
    return f"{len(cmds)} command{'s' if len(cmds) != 1 else ''}"


def command_catalog(bot: commands.Bot) -> dict[str, list[tuple[str, str]]]:
    """{section title: [(qualified command name, description)]} for every loaded app command,
    titled and ordered as on the website's Commands page (``commands_doc``)."""
    out: dict[str, list[tuple[str, str]]] = {}
    for cog_name, cog in bot.cogs.items():
        cmds = []
        for cmd in cog.walk_app_commands():
            if isinstance(cmd, app_commands.Group):
                continue
            cmds.append((f"/{cmd.qualified_name}", cmd.description))
        if cmds:
            out.setdefault(SECTION_TITLES.get(cog_name, cog_name), []).extend(cmds)
    order = list(SECTION_TITLES.values())
    titles = sorted(out, key=lambda t: (order.index(t) if t in order else len(order), t))
    return {t: sorted(out[t]) for t in titles}


MENU_SIZE = 25  # options in a select menu


class HelpView(ExpiringView):
    """The /help category menu (a second one past 25 categories), the one shown ticked; greyed
    out once it times out."""

    def __init__(self, bot: commands.Bot, categories: dict[str, list[tuple[str, str]]]) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.categories = categories
        names = list(categories)
        self.selects: list[discord.ui.Select] = []
        for i in range(0, min(len(names), MENU_SIZE * 5), MENU_SIZE):
            part = names[i : i + MENU_SIZE]
            select = discord.ui.Select(
                placeholder="Choose a category"
                + (f" ({i + 1}–{i + len(part)})" if len(names) > MENU_SIZE else ""),
                options=self._options(part, None),
            )
            select.callback = self._make_callback(select)
            self.add_item(select)
            self.selects.append(select)
        self.select = self.selects[0] if self.selects else None

    def _options(self, names: list[str], chosen: str | None) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=name[:100],
                value=name[:100],
                description=_count(self.categories[name]),
                default=name == chosen,
            )
            for name in names
        ]

    def _make_callback(self, select: discord.ui.Select):
        async def callback(interaction: discord.Interaction) -> None:
            await self.show(interaction, select.values[0])

        return callback

    def page(self, chosen: str, color: discord.Color | None = None) -> list[discord.Embed]:
        """The chosen category's commands, every one (in more embeds when they don't fit one)."""
        lines = [f"`{name}`{SEP}{desc}" for name, desc in self.categories.get(chosen, [])]
        return list_embeds(f"Help · {chosen}", lines, color=color, empty="No commands here.")

    async def show(self, interaction: discord.Interaction, chosen: str) -> None:
        for select in self.selects:  # tick the chosen category, untick the rest
            select.options = self._options([o.value for o in select.options], chosen)
        color = await guild_color(self.bot, interaction.guild_id)
        embeds = [add_maintenance_notice(self.bot, e) for e in self.page(chosen, color)]
        await interaction.response.edit_message(embeds=embed_pages(embeds)[0], view=self)


async def setup(bot) -> None:
    await bot.add_cog(Army(bot))
