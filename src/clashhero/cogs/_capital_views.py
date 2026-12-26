"""Buttons and menus under /capital raids, /capital contributions and /clangames.

- All of them: 🔄, and a menu of the server's clans.
- ``/capital raids``: a menu of the clan's Raid Weekends.
- ``/capital contributions``: a button to the other season.
- ``/clangames``: a button for the list of who has no points, and a menu of the months with recorded points.

A menu is only there when it has something else to pick. All persistent (``DynamicItem``): their ids carry
everything the page shows (:class:`Shown`), so they keep working on old messages after a restart. Whoever ran
the command changes the message itself; anyone else gets a private copy (``answer_click``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import NamedTuple

import discord

from clashhero.cogs._base import refresh_button
from clashhero.cogs._war_views import _TAG, Page, _bare, _cog, _picked, _tag, answer_click, clan_options
from clashhero.db import Database
from clashhero.utils.resolve import resolve_clan

PAGES = {  # the cog that has a page, and what draws it
    "raids": ("Capital", "render_raids"),
    "gold": ("Capital", "render_contributions"),
    "games": ("ClanGames", "render_games"),
}
LATEST = "0"
MENU_ROOM = 25  # options: Discord's limit
# cg:games:other:2PP:2026-12:12000:1 (see Shown). The word after the page tells the items of one message
# apart: 🔄, the page's other button, or what a menu is for (what it has to pick are its options).
_PAGE = "|".join(PAGES)
_SHOWN = rf"(?P<tag>{_TAG}):(?P<when>\d|\d{{4}}-\d\d(?:-\d\d)?):(?P<cap>\d{{1,7}}):(?P<missing>[01])"
BUTTON_TEMPLATE = rf"cg:(?P<page>{_PAGE}):(?P<action>refresh|other):{_SHOWN}"
MENU_TEMPLATE = rf"cg:(?P<page>{_PAGE}):(?P<action>weekend|month|clan):{_SHOWN}"


class Shown(NamedTuple):
    """What a page shows."""

    page: str  # one of PAGES
    tag: str  # the clan's
    # Which Raid Weekend, season or Clan Games: so many before the latest ("0": the latest, whichever that
    # is by then), or a certain one by its first day ("2026-12-18") or its month ("2026-12").
    when: str = LATEST
    cap: int = 0  # /clangames: the cap that was typed
    missing: bool = False  # /clangames: with the list of who has no points

    @property
    def picked(self) -> str | None:
        """The day or the month in ``when``, None if that is counted from the latest one."""
        return self.when if len(self.when) > 1 else None

    def custom_id(self, action: str) -> str:
        return f"cg:{self.page}:{action}:{_bare(self.tag)}:{self.when}:{self.cap}:{int(self.missing)}"

    @classmethod
    def from_match(cls, match) -> Shown:
        return cls(
            match["page"], _tag(match["tag"]), match["when"], int(match["cap"]), match["missing"] == "1"
        )


async def show(interaction: discord.Interaction, shown: Shown) -> None:
    """Answer a click with the page it's for. As the commands do, /capital raids takes any clan and the
    others only one the server (still) has."""

    async def render() -> Page:
        await resolve_clan(interaction, shown.tag, must_be_tracked=shown.page != "raids")
        cog, draw = PAGES[shown.page]
        return await getattr(_cog(interaction, cog), draw)(interaction.guild_id, shown)

    await answer_click(interaction, render)


class PageButton(discord.ui.DynamicItem[discord.ui.Button], template=BUTTON_TEMPLATE):
    """🔄 under a page, or the button to its other form."""

    def __init__(self, action: str, shown: Shown, label: str | None = None, *, row: int | None = None):
        custom_id = shown.custom_id(action)
        button = (
            refresh_button(custom_id)
            if action == "refresh"
            else discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id)
        )
        super().__init__(button, row=row)
        self.shown = shown

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["action"], Shown.from_match(match), item.label)

    async def callback(self, interaction: discord.Interaction) -> None:
        await show(interaction, self.shown)


class PageSelect(discord.ui.DynamicItem[discord.ui.Select], template=MENU_TEMPLATE):
    """A menu of weekends, months or clans: picking one shows the same page for it."""

    def __init__(
        self,
        action: str,
        shown: Shown,
        options: Sequence[discord.SelectOption] = (),
        *,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=shown.custom_id(action),
                placeholder=f"Pick a {action}",
                options=list(options) or [discord.SelectOption(label="—", value="0")],
            ),
            row=row,
        )
        self.action, self.shown = action, shown

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["action"], Shown.from_match(match), getattr(item, "options", None) or ())

    async def callback(self, interaction: discord.Interaction) -> None:
        picked = _picked(self.item, interaction)
        if not picked or picked == "0":
            await interaction.response.defer()
            return
        field = "tag" if self.action == "clan" else "when"
        await show(interaction, self.shown._replace(**{field: picked}))


CAPITAL_ITEMS = (PageButton, PageSelect)  # registered by the cogs Capital and ClanGames


def menu_ids(ids: Iterable[str], shown: str) -> list[str]:
    """The weekends or months (their ids) for a menu: the newest first, as many as it can hold, always with
    the shown one."""
    ordered = sorted(ids, reverse=True)
    fit = ordered[:MENU_ROOM]
    return [*fit[:-1], shown] if shown in ordered[MENU_ROOM:] else fit


async def page_view(
    db: Database,
    guild_id: int | None,
    shown: Shown,
    *,
    other: tuple[str, Shown] | None = None,
    menu: str = "",
    options: Sequence[discord.SelectOption] = (),
) -> discord.ui.View:
    """What stands under a page: 🔄, the button to its ``other`` form (its label, what it shows), the
    ``menu`` ("weekend" or "month") with its ``options``, and the menu of the server's clans."""
    view = discord.ui.View(timeout=None)
    view.add_item(PageButton("refresh", shown, row=0))
    if other:
        label, form = other
        view.add_item(PageButton("other", form, label, row=0))
    rows = await db.get_guild_clan_rows(guild_id) if guild_id is not None else []
    clans = clan_options([(r["clan_tag"], r["name"]) for r in rows], shown.tag)
    for row, (action, choices) in enumerate(((menu, options), ("clan", clans)), 1):
        if any(not o.default for o in choices):
            view.add_item(PageSelect(action, shown, choices, row=row))
    return view
