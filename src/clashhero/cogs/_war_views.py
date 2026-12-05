"""Buttons and menus under the live war and CWL views.

- ``/war current`` and ``/war lineup``: Overview · Lineup · Matchup · ↻ (the shown page
  highlighted), on the clan's current war.
- ``/cwl round`` and ``/cwl lineup``: the same buttons for one CWL round, and a menu of the
  season's rounds (each with its state, opponent and score).
- ``/war remaining``: ↻.

All persistent (``DynamicItem``), so they keep working on old messages after a restart. Whoever
ran the command changes the message itself; anyone else gets a private copy (``owns_message``).
A refreshed message never pings anyone again.

Hero levels for the lineup and matchup pages come from each player's profile, one API call per
player, kept for a while in :data:`HEROES` so switching pages and refreshing stay cheap.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

import coc
import discord

from clashhero.cogs._base import owns_message, send_error
from clashhero.cogs._war_embeds import LIVE_WORDS, RESULT_WORDS, state_value, war_sides
from clashhero.repos.war import war_result
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import home_hero_total
from clashhero.utils.style import SEP

log = logging.getLogger(__name__)

PAGES = ("overview", "lineup", "matchup")
PAGE_LABELS = {"overview": "Overview", "lineup": "Lineup", "matchup": "Matchup"}
_PAGE = "|".join(PAGES)
_TAG = r"[0289PYLQGRJCUV]{1,15}"
# custom_ids: wv:lineup:2PP (wv:lineup:2PP:r refreshes); cv:lineup:2PP:2612:3 (round 3 of the
# December 2026 season); cv:round:lineup:2PP:2612 (the round menu; the rounds are its options);
# wv:left:2PP (:m with mentions)
WAR_PAGE_TEMPLATE = rf"wv:(?P<page>{_PAGE}):(?P<tag>{_TAG})(?P<refresh>:r)?"
CWL_PAGE_TEMPLATE = (
    rf"cv:(?P<page>{_PAGE}):(?P<tag>{_TAG}):(?P<season>\d{{4}}):(?P<round>[1-7])(?P<refresh>:r)?"
)
CWL_ROUND_TEMPLATE = rf"cv:round:(?P<page>{_PAGE}):(?P<tag>{_TAG}):(?P<season>\d{{4}})"
REMAINING_TEMPLATE = rf"wv:left:(?P<tag>{_TAG})(?P<mention>:m)?"

NO_PINGS = discord.AllowedMentions.none()
HERO_TTL = 15 * 60  # hero levels change a few times a day at most
HERO_FETCH_TIMEOUT = 20.0


def _bare(tag: str) -> str:
    return tag.lstrip("#").upper()


def _tag(bare: str) -> str:
    return f"#{bare.lstrip('#').upper()}"


def season_id(season: str | None) -> str:
    """``2026-12`` -> ``2612`` for a custom_id (``0000`` when the season isn't known)."""
    if season and len(season) == 7 and season[4] == "-" and (season[2:4] + season[5:]).isdigit():
        return season[2:4] + season[5:]
    return "0000"


def season_from_id(bare: str) -> str | None:
    """``2612`` -> ``2026-12``; None for ``0000``."""
    return None if bare == "0000" else f"20{bare[:2]}-{bare[2:]}"


# ------------------------------------------------------------------ hero levels


class HeroTotals:
    """Each player's hero levels added up (home village), one ``get_player`` per player, a few at
    a time, kept ``ttl`` seconds. A player who can't be read (not found, an API error, still
    loading after :data:`HERO_FETCH_TIMEOUT`) is just left out; the rest still count. Two views
    asking for the same player at once share one fetch."""

    def __init__(self, ttl: float = HERO_TTL, max_size: int = 5000, parallel: int = 10) -> None:
        self.ttl, self.max_size, self.parallel = ttl, max_size, parallel
        self._seen: dict[str, tuple[float, int]] = {}
        self._pending: dict[str, asyncio.Future[int | None]] = {}

    async def get(self, client: Any, tags: Iterable[str]) -> dict[str, int]:
        now = time.monotonic()
        out: dict[str, int] = {}
        theirs: dict[str, asyncio.Future[int | None]] = {}  # being fetched for another view
        mine: dict[str, asyncio.Future[int | None]] = {}
        loop = asyncio.get_running_loop()
        for tag in dict.fromkeys(tags):
            hit = self._seen.get(tag)
            if hit and now - hit[0] < self.ttl:
                out[tag] = hit[1]
            elif tag in self._pending:
                theirs[tag] = self._pending[tag]
            else:
                mine[tag] = self._pending[tag] = loop.create_future()
        try:
            if mine:
                await self._fetch(client, mine)
            for tag, future in theirs.items():
                try:
                    level = await asyncio.wait_for(asyncio.shield(future), HERO_FETCH_TIMEOUT)
                except TimeoutError:
                    level = None
                if level is not None:
                    out[tag] = level
        finally:
            for tag, future in mine.items():
                if not future.done():
                    future.set_result(None)
                self._pending.pop(tag, None)
        for tag, future in mine.items():
            if future.result() is not None:
                out[tag] = future.result()
        return out

    async def _fetch(self, client: Any, futures: dict[str, asyncio.Future[int | None]]) -> None:
        gate = asyncio.Semaphore(self.parallel)
        failed: list[str] = []

        async def one(tag: str) -> None:
            try:
                async with gate:
                    player = await client.get_player(tag)
                level = home_hero_total(player)
            except coc.NotFound:
                level = None
            except Exception as e:  # an API error leaves this player out, never the page
                failed.append(f"{tag} ({type(e).__name__})")
                level = None
            if level is not None:
                self._seen[tag] = (time.monotonic(), level)
            futures[tag].set_result(level)

        tasks = [asyncio.ensure_future(one(tag)) for tag in futures]
        _, late = await asyncio.wait(tasks, timeout=HERO_FETCH_TIMEOUT)
        for task in late:
            task.cancel()
        if failed or late:
            log.warning(
                "Hero levels: %d of %d players couldn't be read (%s), %d too slow",
                len(failed), len(futures), ", ".join(failed[:5]), len(late),
            )  # fmt: skip
        if len(self._seen) > self.max_size:
            now = time.monotonic()
            fresh = {t: v for t, v in self._seen.items() if now - v[0] < self.ttl}
            self._seen = fresh if len(fresh) <= self.max_size else {}


HEROES = HeroTotals()


# ------------------------------------------------------------------ answering a click

Render = Callable[[], Awaitable[tuple[discord.Embed, discord.ui.View]]]


async def answer_click(interaction: discord.Interaction, render: Render) -> None:
    """Show what ``render`` builds: in place for whoever ran the command (clearing any pings
    the message had), else as a private copy."""
    try:
        in_place = owns_message(interaction)
        if in_place:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        embed, view = await render()
        if in_place:
            await interaction.edit_original_response(
                content=None, embed=embed, view=view, allowed_mentions=NO_PINGS
            )
        else:
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    except Exception as e:  # buttons and menus have no command error handler
        await send_error(interaction, e)


def _cog(interaction: discord.Interaction, name: str) -> Any:
    cog = interaction.client.get_cog(name)
    if cog is None:
        raise RuntimeError(f"the {name} cog isn't loaded")
    return cog


# ------------------------------------------------------------------ buttons


def _page_button(page: str, custom_id: str, *, current: bool, refresh: bool) -> discord.ui.Button:
    if refresh:
        return discord.ui.Button(label="↻", style=discord.ButtonStyle.secondary, custom_id=custom_id)
    return discord.ui.Button(
        label=PAGE_LABELS[page],
        style=discord.ButtonStyle.primary if current else discord.ButtonStyle.secondary,
        disabled=current,
        custom_id=custom_id,
    )


def war_page_id(page: str, tag: str, *, refresh: bool = False) -> str:
    return f"wv:{page}:{_bare(tag)}" + (":r" if refresh else "")


def cwl_page_id(page: str, tag: str, season: str | None, round_no: int, *, refresh: bool = False) -> str:
    return f"cv:{page}:{_bare(tag)}:{season_id(season)}:{round_no}" + (":r" if refresh else "")


def cwl_round_id(page: str, tag: str, season: str | None) -> str:
    return f"cv:round:{page}:{_bare(tag)}:{season_id(season)}"


def remaining_id(tag: str, mention: bool) -> str:
    return f"wv:left:{_bare(tag)}" + (":m" if mention else "")


class WarPageButton(discord.ui.DynamicItem[discord.ui.Button], template=WAR_PAGE_TEMPLATE):
    """Shows the clan's current war on another page (or refreshes the page)."""

    def __init__(
        self, page: str, tag: str, *, current: bool = False, refresh: bool = False, row: int | None = None
    ) -> None:
        custom_id = war_page_id(page, tag, refresh=refresh)
        super().__init__(_page_button(page, custom_id, current=current, refresh=refresh), row=row)
        self.page, self.tag = page, _tag(tag)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["page"], match["tag"], refresh=bool(match["refresh"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await answer_click(
            interaction,
            lambda: _cog(interaction, "War").render_page(interaction.guild_id, self.tag, self.page),
        )


class CwlPageButton(discord.ui.DynamicItem[discord.ui.Button], template=CWL_PAGE_TEMPLATE):
    """Shows one CWL round on another page (or refreshes the page). The season is in the id, so
    a button from an earlier season says that season is over instead of showing another war."""

    def __init__(
        self,
        page: str,
        tag: str,
        season: str | None,
        round_no: int,
        *,
        current: bool = False,
        refresh: bool = False,
        row: int | None = None,
    ) -> None:
        custom_id = cwl_page_id(page, tag, season, round_no, refresh=refresh)
        super().__init__(_page_button(page, custom_id, current=current, refresh=refresh), row=row)
        self.page, self.tag, self.season, self.round_no = page, _tag(tag), season, round_no

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        season = season_from_id(match["season"])
        return cls(match["page"], match["tag"], season, int(match["round"]), refresh=bool(match["refresh"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await answer_click(
            interaction,
            lambda: _cog(interaction, "CWL").render_page(
                interaction.guild_id, self.tag, self.page, self.round_no, season=self.season
            ),
        )


class CwlRoundSelect(discord.ui.DynamicItem[discord.ui.Select], template=CWL_ROUND_TEMPLATE):
    """The season's rounds: picking one shows it on the same page."""

    def __init__(
        self,
        page: str,
        tag: str,
        season: str | None,
        options: Sequence[discord.SelectOption] = (),
        *,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=cwl_round_id(page, tag, season),
                placeholder="Pick a round",
                options=list(options) or [discord.SelectOption(label="—", value="0")],
            ),
            row=row,
        )
        self.page, self.tag, self.season = page, _tag(tag), season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        season = season_from_id(match["season"])
        return cls(match["page"], match["tag"], season, getattr(item, "options", None) or ())

    async def callback(self, interaction: discord.Interaction) -> None:
        values = self.item.values or (interaction.data or {}).get("values") or []
        if not values or not values[0].isdigit() or values[0] == "0":
            await interaction.response.defer()
            return
        round_no = int(values[0])
        await answer_click(
            interaction,
            lambda: _cog(interaction, "CWL").render_page(
                interaction.guild_id, self.tag, self.page, round_no, season=self.season
            ),
        )


class RemainingRefreshButton(discord.ui.DynamicItem[discord.ui.Button], template=REMAINING_TEMPLATE):
    """↻ under /war remaining: who still has attacks now. Never pings again."""

    def __init__(self, tag: str, *, mention: bool = False, row: int | None = None) -> None:
        button = discord.ui.Button(
            label="↻", style=discord.ButtonStyle.secondary, custom_id=remaining_id(tag, mention)
        )
        super().__init__(button, row=row)
        self.tag, self.mention = _tag(tag), mention

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["tag"], mention=bool(match["mention"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        async def render() -> tuple[discord.Embed, discord.ui.View]:
            _, embed, view = await _cog(interaction, "War").render_remaining(
                interaction.guild_id, self.tag, self.mention
            )
            return embed, view

        await answer_click(interaction, render)


WAR_ITEMS = (WarPageButton, RemainingRefreshButton)  # registered by the War cog
CWL_ITEMS = (CwlPageButton, CwlRoundSelect)  # and by the CWL cog


# ------------------------------------------------------------------ views


def war_page_view(page: str, tag: str) -> discord.ui.View:
    """Overview · Lineup · Matchup · ↻ under a /war view (the shown page highlighted)."""
    view = discord.ui.View(timeout=None)
    for name in PAGES:
        view.add_item(WarPageButton(name, tag, current=name == page, row=0))
    view.add_item(WarPageButton(page, tag, refresh=True, row=0))
    return view


def cwl_page_view(
    page: str, tag: str, season: str | None, round_no: int, options: Sequence[discord.SelectOption]
) -> discord.ui.View:
    """The page buttons for one CWL round, and the round menu once there's more than one."""
    view = discord.ui.View(timeout=None)
    for name in PAGES:
        view.add_item(CwlPageButton(name, tag, season, round_no, current=name == page, row=0))
    view.add_item(CwlPageButton(page, tag, season, round_no, refresh=True, row=0))
    if len(options) > 1:
        view.add_item(CwlRoundSelect(page, tag, season, options, row=1))
    return view


def remaining_view(tag: str, mention: bool) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(RemainingRefreshButton(tag, mention=mention))
    return view


def _option_emoji(name: str) -> discord.PartialEmoji | None:
    """The app emoji, only once it's uploaded (a menu option refuses plain text like ▲)."""
    raw = EMOJIS.get(name)
    emoji = discord.PartialEmoji.from_str(raw) if raw else None
    return emoji if emoji is not None and emoji.id else None


def round_options(wars: Sequence[tuple[int, Any]], clan_tag: str, shown: int) -> list[discord.SelectOption]:
    """A menu option per round we have a war in: its state, the opponent and the score, with a
    green or red arrow for a round won or lost (or being won or lost); ``shown`` ticked."""
    options = []
    for round_no, war in wars:
        ours, theirs = war_sides(war, clan_tag)
        state = state_value(war)
        vs = f"vs {theirs.name}"
        emoji = None
        if state == "preparation":
            parts = ["Preparation", vs]
        else:
            result = war_result(ours.stars, theirs.stars, ours.destruction, theirs.destruction)
            score = f"{ours.stars}–{theirs.stars}"
            parts = (
                ["Battle day", LIVE_WORDS[result], vs, score]
                if state == "inWar"
                else [
                    RESULT_WORDS[result],
                    vs,
                    score,
                ]
            )
            if result in ("win", "lose"):
                emoji = _option_emoji("ui_arrow_up" if result == "win" else "ui_arrow_down")
        description = SEP.join(parts)
        options.append(
            discord.SelectOption(
                label=f"Round {round_no}",
                value=str(round_no),
                description=description if len(description) <= 100 else description[:99] + "…",
                emoji=emoji,
                default=round_no == shown,
            )
        )
    return options
