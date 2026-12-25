"""Buttons and menu under /stats attacks and /stats defense: ◀ ▶ when the list has more than one page, 🔄, and
with more than one clan in the server a menu of them.

All persistent (``DynamicItem``): their ids carry what the page shows (:class:`Shown`), so they keep working
on old messages after a restart. Whoever ran the command changes the message itself; anyone else gets a
private copy (``answer_click``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

import discord

from clashhero.cogs._base import refresh_button
from clashhero.cogs._clan_views import ALL
from clashhero.cogs._war_views import Page, _bare, _cog, _picked, _tag, answer_click, clan_options
from clashhero.repos.war import COMPETITIVE
from clashhero.utils.resolve import resolve_clans

BOARDS = {"a": "attacks", "d": "defense"}
WAR_TYPES = {"d": COMPETITIVE, "r": "random", "c": "cwl", "f": "friendly", "a": "all"}
ACTIONS = {"b": "back", "n": "next", "r": "refresh", "c": "clan"}
# st:n:a:30d:d:0:0:2:* (▶ to page 2 of /stats attacks: 30 days, regular wars and CWL, no Town Hall picked, no
# minimum, every clan), st:r:d:2026-11-30:c:16:0:1:2PP.2QQ (🔄: that season, CWL, Town Hall 16, two clans),
# st:c:a:30d:d:0:0:1:- (the menu of clans; the clans are its options)
_SHOWN = (
    rf"(?P<board>[{''.join(BOARDS)}]):(?P<period>all|\d{{1,3}}d|\d{{4}}-\d\d-\d\d):(?P<type>[{''.join(WAR_TYPES)}])"
    r":(?P<th>\d{1,2}):(?P<least>\d{1,3}):(?P<page>\d{1,3})"
)
BUTTON_TEMPLATE = rf"st:(?P<action>[bnr]):{_SHOWN}:(?P<clans>\*|[0289PYLQGRJCUV.]+)"
MENU_TEMPLATE = rf"st:c:{_SHOWN}:-"


def _code(codes: dict[str, str], value: str) -> str:
    return next(code for code, v in codes.items() if v == value)


class Shown(NamedTuple):
    """What a page shows: the options of its command, and which part of the list."""

    board: str  # "attacks" or "defense"
    clans: tuple[str, ...] = ()  # the tags of the ones picked; none: every clan of the server
    period: str = "30d"  # a ``Period``'s id
    war_type: str = COMPETITIVE
    town_hall: int = 0
    least: int = 0  # the minimum of attacks
    page: int = 1

    def custom_id(self, action: str) -> str | None:
        """None when that's more clans than fit into the 100 characters Discord takes. The menu's id has none
        of them."""
        clans = "-" if action == "clan" else ".".join(map(_bare, self.clans)) or ALL
        codes = (
            _code(ACTIONS, action),
            _code(BOARDS, self.board),
            self.period,
            _code(WAR_TYPES, self.war_type),
        )
        custom_id = ":".join(map(str, ("st", *codes, self.town_hall, self.least, self.page, clans)))
        return custom_id if len(custom_id) <= 100 else None

    def has_buttons(self, pages: int) -> bool:
        """Whether the ids have room for the clans under a list of so many ``pages``. It's the same on each
        of them: the last one's number is the longest."""
        return self._replace(page=pages).custom_id("next") is not None

    @classmethod
    def from_match(cls, match) -> Shown:
        picked = match.groupdict().get("clans") or ALL
        return cls(
            BOARDS[match["board"]],
            () if picked == ALL else tuple(_tag(tag) for tag in picked.split(".")),
            match["period"],
            WAR_TYPES[match["type"]],
            int(match["th"]),
            int(match["least"]),
            int(match["page"]),
        )


async def show(interaction: discord.Interaction, shown: Shown) -> None:
    """Answer a click with the page it's for."""

    async def render() -> Page:
        await resolve_clans(interaction, " ".join(shown.clans))  # says so if the server dropped one
        return await _cog(interaction, "War").render_stats(interaction.guild_id, shown)

    await answer_click(interaction, render)


class StatsButton(discord.ui.DynamicItem[discord.ui.Button], template=BUTTON_TEMPLATE):
    """◀ or ▶, to the page in ``shown``, or 🔄."""

    def __init__(self, action: str, shown: Shown, *, disabled: bool = False) -> None:
        custom_id = shown.custom_id(action)
        if custom_id is None:
            raise ValueError("too many clans for a button")
        label = {"back": "◀", "next": "▶"}.get(action)
        super().__init__(
            discord.ui.Button(label=label, custom_id=custom_id, disabled=disabled)
            if label
            else refresh_button(custom_id),
            row=0,
        )
        self.shown = shown

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(ACTIONS[match["action"]], Shown.from_match(match))

    async def callback(self, interaction: discord.Interaction) -> None:
        await show(interaction, self.shown)


class StatsClanSelect(discord.ui.DynamicItem[discord.ui.Select], template=MENU_TEMPLATE):
    """The server's clans: picking one, or all of them, shows its list from the first page on."""

    def __init__(self, shown: Shown, options: Sequence[discord.SelectOption]) -> None:
        menu = discord.ui.Select(
            custom_id=shown.custom_id("clan"), placeholder="Pick a clan", options=options
        )
        super().__init__(menu, row=1)
        self.shown = shown

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(Shown.from_match(match), item.options)

    async def callback(self, interaction: discord.Interaction) -> None:
        clan = _picked(self.item, interaction)
        await show(interaction, self.shown._replace(clans=() if clan == ALL else (clan,), page=1))


STATS_ITEMS = (StatsButton, StatsClanSelect)


def stats_view(shown: Shown, pages: int, clans: Sequence[tuple[str, str | None]]) -> discord.ui.View:
    """What stands under the page ``shown`` of ``pages``. ``clans``: the server's (tag, name)."""
    view = discord.ui.View(timeout=None)
    if shown.has_buttons(pages):
        if pages > 1:
            back, following = max(shown.page - 1, 1), min(shown.page + 1, pages)
            view.add_item(StatsButton("back", shown._replace(page=back), disabled=shown.page == 1))
            view.add_item(StatsButton("next", shown._replace(page=following), disabled=shown.page == pages))
        view.add_item(StatsButton("refresh", shown))
    if len(clans) > 1:
        current = shown.clans[0] if len(shown.clans) == 1 else "" if shown.clans else ALL
        options = clan_options([(ALL, "All clans"), *clans], current)
        options[0].description = None  # it has no tag
        view.add_item(StatsClanSelect(shown, options))
    return view
