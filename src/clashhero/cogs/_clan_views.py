"""Buttons and menus under the pages about a clan: /clan info, members, compo, donations, lastseen and
activity, /boosts, /legends clan and /legends leaderboard.

- 🔄 under each of them; under /clan donations and the two legend pages also a button to last season's (or
  back to this one's).
- ``/clan members``: a menu of its views.
- With another clan in the server, a menu of the server's clans: the same page for the one that's picked.

All persistent and answered as under the war pages (``_war_views.answer_click``): whoever ran the command
changes the message, anyone else gets a private copy. A page's cog draws it (its ``clan_page``), for the
command as for a click; the Info cog registers the items for all of them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import discord

from clashhero.cogs._base import refresh_button
from clashhero.cogs._war_views import Page, _cog, _picked, _tag, answer_click, clan_options
from clashhero.db import Database
from clashhero.utils.resolve import NO_CLANS, ResolveError, resolve_clans
from clashhero.utils.seasons import game_season, previous_game_season
from clashhero.utils.style import ICONS

PAGES = {  # page -> the cog that draws it
    "info": "Info",
    "members": "Info",
    "compo": "Info",
    "donations": "Info",
    "lastseen": "Info",
    "activity": "Info",
    "boosts": "Boosts",
    "legends": "Legends",
    "leaderboard": "Legends",
}
ANY_CLAN = {"info", "members", "compo", "boosts"}  # what the game tells about a clan, linked here or not
ALL = "*"  # every clan of the server, as they are when the page is drawn
NOW = "now"  # the season that's on when the page is drawn, or today
LAST = "last"  # the season before that one
NOTHING = "-"  # for a page that has only one way to look

# What /clan members can list: each view's name, and its icon (``ICONS``) in the title and in the menu.
MEMBER_LISTS = {
    "th": ("Town Hall", "clan"),
    "trophies": ("Trophies", "trophy"),
    "role": ("Role", "clan"),
    "heroes": ("Heroes", "heroes"),
    "war-pref": ("War preference", "war"),
    "join-date": ("Join date", "time"),
}

# custom_ids: cl:p:members:2PP:role (a page of a clan; the last part is the view, or the season),
# cl:p:activity:*:- (of all clans), cl:p:leaderboard:2PP.2QQ:now (of two), cl:v:2PP (the menu of views),
# cl:c:donations:2026-11-30 (the menu of clans; the clans are its options)
_PAGE, _ARG = "|".join(PAGES), r"[a-z0-9-]{1,10}"
CLAN_PAGE_TEMPLATE = rf"cl:p:(?P<page>{_PAGE}):(?P<clan>\*|[0289PYLQGRJCUV.]{{1,70}}):(?P<arg>{_ARG})"
VIEW_TEMPLATE = r"cl:v:(?P<clan>[0289PYLQGRJCUV]{1,15})"
CLAN_TEMPLATE = rf"cl:c:(?P<page>{_PAGE}):(?P<arg>{_ARG})"


def clan_page_id(page: str, clan: str, arg: str) -> str | None:
    """The custom_id of a page of ``clan`` (a tag, tags with spaces between them or :data:`ALL`), or None
    when that's more clans than fit into one."""
    custom_id = f"cl:p:{page}:{'.'.join(tag.lstrip('#') for tag in clan.split())}:{arg}"
    return custom_id if re.fullmatch(CLAN_PAGE_TEMPLATE, custom_id) else None


async def clans_of(db: Database, guild_id: int | None, clan: str) -> list[str]:
    """The tags of the clans a page is about."""
    tags = await db.get_guild_clans(guild_id) if clan == ALL else clan.split()
    if not tags:
        raise ResolveError(NO_CLANS)
    return tags


async def _read(interaction: discord.Interaction, page: str, clan: str, arg: str) -> Page:
    """The page a click asks for. What only the bot knows of a clan is for servers that it's linked to, so
    this checks again what the page's command checks."""
    if clan != ALL and page not in ANY_CLAN:
        await resolve_clans(interaction, clan)  # says so if the server dropped the clan
    return await _cog(interaction, PAGES[page]).clan_page(interaction.guild_id, page, clan, arg)


class ClanPageButton(discord.ui.DynamicItem[discord.ui.Button], template=CLAN_PAGE_TEMPLATE):
    """🔄, or with a ``label`` a button to the page of another season."""

    def __init__(
        self, page: str, clan: str, arg: str, *, label: str | None = None, row: int | None = None
    ) -> None:
        custom_id = clan_page_id(page, clan, arg)
        if custom_id is None:
            raise ValueError("too many clans for a button")
        button = discord.ui.Button(label=label, custom_id=custom_id) if label else refresh_button(custom_id)
        super().__init__(button, row=row)
        self.page, self.clan, self.arg = page, clan, arg

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        clan = match["clan"]
        return cls(match["page"], clan if clan == ALL else f"#{clan.replace('.', ' #')}", match["arg"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await answer_click(interaction, lambda: _read(interaction, self.page, self.clan, self.arg))


class MemberViewSelect(discord.ui.DynamicItem[discord.ui.Select], template=VIEW_TEMPLATE):
    """What /clan members can list: picking a view shows it."""

    def __init__(self, clan: str, shown: str | None = None, *, row: int | None = None) -> None:
        options = [
            discord.SelectOption(label=name, value=view, emoji=ICONS[icon], default=view == shown)
            for view, (name, icon) in MEMBER_LISTS.items()
        ]
        custom_id = f"cl:v:{clan.lstrip('#')}"
        super().__init__(
            discord.ui.Select(custom_id=custom_id, placeholder="Pick a view", options=options), row=row
        )
        self.clan = _tag(clan)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["clan"])

    async def callback(self, interaction: discord.Interaction) -> None:
        view = _picked(self.item, interaction)
        await answer_click(interaction, lambda: _read(interaction, "members", self.clan, view))


class ClanSelect(discord.ui.DynamicItem[discord.ui.Select], template=CLAN_TEMPLATE):
    """The server's clans: picking one shows the same page for it."""

    def __init__(
        self, page: str, arg: str, options: Sequence[discord.SelectOption], *, row: int | None = None
    ) -> None:
        menu = discord.ui.Select(custom_id=f"cl:c:{page}:{arg}", placeholder="Pick a clan", options=options)
        super().__init__(menu, row=row)
        self.page, self.arg = page, arg

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["page"], match["arg"], item.options)

    async def callback(self, interaction: discord.Interaction) -> None:
        clan = _picked(self.item, interaction)
        await answer_click(interaction, lambda: _read(interaction, self.page, clan, self.arg))


CLAN_ITEMS = (ClanPageButton, MemberViewSelect, ClanSelect)


async def clan_page_view(
    db: Database, guild_id: int | None, page: str, clan: str, arg: str
) -> discord.ui.View:
    """What stands under a page: 🔄, and what else it has to choose from."""
    view = discord.ui.View(timeout=None)
    if clan_page_id(page, clan, arg):
        view.add_item(ClanPageButton(page, clan, arg, row=0))
        if page in ("legends", "leaderboard"):
            season, label = (LAST, "Last season") if arg == NOW else (NOW, "This season")
            view.add_item(ClanPageButton(page, clan, season, label=label, row=0))
    if page == "donations":
        season, label = (
            (previous_game_season().id, "Last season") if arg == game_season().id else (NOW, "This season")
        )
        view.add_item(ClanPageButton(page, clan, season, label=label, row=0))
    if page == "members":
        view.add_item(MemberViewSelect(clan, arg, row=1))
    if page == "leaderboard":  # it has all of them
        return view
    rows = await db.get_guild_clan_rows(guild_id) if guild_id is not None else []
    if any(r["clan_tag"] != clan for r in rows):
        clans = [(r["clan_tag"], r["name"]) for r in rows]
        if page == "activity":
            clans.insert(0, (ALL, "All clans"))
        options = clan_options(clans, clan)
        if options[0].value == ALL:
            options[0].description = None  # it has no tag
        view.add_item(ClanSelect(page, arg, options, row=2))
    return view
