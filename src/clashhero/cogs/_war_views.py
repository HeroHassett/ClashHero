"""Buttons and menus under the live war and CWL views.

- ``/war current`` and ``/war lineup``: Overview · Lineup · Matchup · Attacks · 🔄 (the shown
  page highlighted), on the clan's current war.
- ``/cwl round`` and ``/cwl lineup``: the same buttons for one CWL round, "Standings", and a menu
  of the season's rounds (each with its state, opponent and score).
- ``/war remaining``: 🔄.
- ``/cwl stats``: 🔄, "Round N" (the one being fought), "Players' stars", "Town Halls" (/cwl
  members) and, with more than one clan, a menu of the server's clans.
- ``/cwl stars`` and ``/cwl attacks``: 🔄 (on /cwl attacks during a battle day, also a button to
  that round's Attacks page), "Standings", a menu of stats to rank the clan's season by (stars,
  triples, destruction, defense, attacks) and the clan menu.
- ``/cwl members``: 🔄, a button to the next round's lineup, "Standings" and a menu of the group's
  clans, each opening that clan's CWL roster (which has "All clans" to go back).
- During CWL, ``/war current`` and ``/war lineup`` show the round's own pages (the CWL cog's).

All persistent (``DynamicItem``), so they keep working on old messages after a restart. Whoever
ran the command changes the message itself; anyone else gets a private copy (``owns_message``), and so
does everybody under a finished CWL's standings and Town Halls (``_on_finished_group``).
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

from clashhero.cogs._base import owns_message, refresh_button, send_error
from clashhero.cogs._war_embeds import (
    FINAL_STANDINGS,
    LIVE_WORDS,
    RESULT_WORDS,
    _when,
    state_value,
    war_sides,
)
from clashhero.db import Database
from clashhero.repos import war as war_repo
from clashhero.repos.push_events import cwl_over
from clashhero.repos.war import war_result
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import home_hero_total
from clashhero.utils.fmt import shown_name
from clashhero.utils.resolve import ResolveError, resolve_clan, tag_or_none
from clashhero.utils.seasons import cwl_season_key, utcnow
from clashhero.utils.style import SEP

log = logging.getLogger(__name__)

PAGES = ("overview", "lineup", "matchup", "attacks")
PAGE_LABELS = {"overview": "Overview", "lineup": "Lineup", "matchup": "Matchup", "attacks": "Attacks"}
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
REMAINING_TEMPLATE = rf"wv:left:(?P<tag>{_TAG})(?P<mention>:m)?(?::(?P<season>\d{{4}}):(?P<round>[1-7]))?"
# under /war remaining: wv:lr:2PP:2612 (the CWL round menu), wv:atk:2PP:1796112000 (the Attacks page of
# the war whose preparation day began then; older messages have no time: the clan's current war),
# wv:miss:2PP (this season's missed attacks; :c during CWL, the clan's CWL season)
REMAINING_ROUND_TEMPLATE = rf"wv:lr:(?P<tag>{_TAG}):(?P<season>\d{{4}})"
WAR_ATTACKS_TEMPLATE = rf"wv:atk:(?P<tag>{_TAG})(?::(?P<start>\d{{1,12}}))?"
MISSED_TEMPLATE = rf"wv:miss:(?P<tag>{_TAG})(?P<cwl>:c)?"
# wv:acct:u:1234 (a Discord user's accounts), wv:acct:p:2PP (one account): 🔄 under /war remaining
# player/user
ACCOUNTS_TEMPLATE = rf"wv:acct:(?:u:(?P<user>\d{{1,20}})|p:(?P<tag>{_TAG}))"
# cs:r:triples:2PP:2611 (🔄 on a /cwl stars page, or the way there; stats is /cwl stats),
# cs:stat:2PP:2611 (the stat menu; the stats are its options), cs:clan:triples:2611 (the clan menu;
# the clans are its options)
STAT_PAGES = ("stars", "triples", "destruction", "defense", "attacks")
# cs:round:2PP:2611:3 (on /cwl attacks: round 3's Attacks page, as a private copy)
ROUND_ATTACKS_TEMPLATE = rf"cs:round:(?P<tag>{_TAG}):(?P<season>\d{{4}}):(?P<round>[1-7])"
# cm:group:2PP:2611 (/cwl members: 🔄, or the way there), cm:roster:2PP:2611 (the roster menu; the
# group's clans are its options)
MEMBERS_TEMPLATE = rf"cm:group:(?P<tag>{_TAG}):(?P<season>\d{{4}})"
ROSTER_TEMPLATE = rf"cm:roster:(?P<tag>{_TAG}):(?P<season>\d{{4}})"
_SEASON_PAGE = "|".join(("stats", *STAT_PAGES))
SEASON_REFRESH_TEMPLATE = rf"cs:r:(?P<page>{_SEASON_PAGE}):(?P<tag>{_TAG}):(?P<season>\d{{4}})"
STAT_TEMPLATE = rf"cs:stat:(?P<tag>{_TAG}):(?P<season>\d{{4}})"
CLAN_TEMPLATE = rf"cs:clan:(?P<page>{_SEASON_PAGE}):(?P<season>\d{{4}})"
# label, description, the game's icon (an app emoji), the emoji used until it's uploaded
STAT_OPTIONS = {
    "stars": ("Stars", "Most stars, then destruction", "ui_war_star", "⭐"),
    "triples": ("Triples", "Most three-star attacks, then the rate", "ui_star_new", "🌟"),
    "destruction": ("Destruction", "Highest average destruction per attack", None, "💥"),
    "defense": ("Defense", "Fewest stars against per defense", "ui_shield", "🛡️"),
    "attacks": ("Attacks", "Attacks used and missed", "ui_sword", "⚔️"),
}

NO_PINGS = discord.AllowedMentions.none()
HERO_TTL = 15 * 60  # hero levels change a few times a day at most
HERO_FETCH_TIMEOUT = 20.0


def _bare(tag: str) -> str:
    return tag.lstrip("#").upper()


def _tag(bare: str) -> str:
    return f"#{bare.lstrip('#').upper()}"


def season_id(season: str | None) -> str:
    """``2026-12`` (or the API's ``2026-12-03``) -> ``2612`` for a custom_id (``0000`` when the
    season isn't known)."""
    key = cwl_season_key(season)
    return key[2:4] + key[5:] if key else "0000"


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


# ------------------------------------------------------------------ who is outside the clan


async def lineup_outside(db: Database, war: Any, clan_tag: str) -> set[str]:
    """Who of our lineup had left the clan when the war ended, or is outside it while it's on."""
    ours, _ = war_sides(war, clan_tag)
    ended = _when(war.end_time) if state_value(war) == "warEnded" else None
    tags = [m.tag for m in ours.members]
    return await war_repo.outside_clan(db, clan_tag, tags, ended.isoformat() if ended else None)


def war_start(war: Any) -> int | None:
    """When the war's preparation day began, in seconds. A clan's wars are told apart by it, as in the
    wars table: a maintenance break can move the end."""
    start = _when(getattr(war, "preparation_start_time", None))
    return int(start.timestamp()) if start else None


# ------------------------------------------------------------------ answering a click

Shown = discord.Embed | Sequence[discord.Embed] | str
Page = tuple[Shown, discord.ui.View] | tuple[Shown, discord.ui.View, Sequence[discord.File]]
Render = Callable[[], Awaitable[Page]]


def shown_as(shown: Shown) -> dict[str, Any]:
    """What a page shows, as a message takes it: an embed, several, or the text above a picture."""
    if isinstance(shown, str):
        return {"content": shown, "embeds": []}
    return {"embed": shown} if isinstance(shown, discord.Embed) else {"embeds": shown}


async def answer_click(interaction: discord.Interaction, render: Render, *, private: bool = False) -> None:
    """Show what ``render`` builds: in place for whoever ran the command (clearing any pings
    the message had), else (or always, with ``private``) as a private copy. The page's files (an
    image) replace the message's old ones, also when it comes without any."""
    try:
        in_place = not private and owns_message(interaction)
        if in_place:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        page = await render()
        shown, view = shown_as(page[0]), page[1]
        files = list(page[2]) if len(page) > 2 else []
        if in_place:
            await interaction.edit_original_response(
                **{"content": None, **shown}, view=view, attachments=files, allowed_mentions=NO_PINGS
            )
        else:
            extra = {"files": files} if files else {}
            await interaction.followup.send(**shown, view=view, ephemeral=True, **extra)
    except Exception as e:  # buttons and menus have no command error handler
        await send_error(interaction, e)


GROUP_TITLE = "CWL group"  # of /cwl members


def _on_finished_group(interaction: discord.Interaction, season: str | None) -> bool:
    """Whether the click was in the channel, under a finished CWL group's standings or Town Halls. The
    game may not give that group again, so the page stays there and what's opened from it is a private
    copy. The final standings say themselves that they are; other standings (the only page with a
    picture) and the Town Halls are finished once ``season`` is over."""
    message = interaction.message
    if message is None or message.flags.ephemeral:
        return False
    over = season is not None and utcnow() >= cwl_over(season)
    return any(
        FINAL_STANDINGS in (e.description or "")
        or (over and bool(e.image or (e.title or "").startswith(GROUP_TITLE)))
        for e in message.embeds
    )


def _cog(interaction: discord.Interaction, name: str) -> Any:
    cog = interaction.client.get_cog(name)
    if cog is None:
        raise RuntimeError(f"the {name} cog isn't loaded")
    return cog


# ------------------------------------------------------------------ buttons


def _link_or_refresh(label: str | None, custom_id: str) -> discord.ui.Button:
    """The button that opens a page from another one (what its ``label`` says), or 🔄 on the page itself."""
    if label is None:
        return refresh_button(custom_id)
    return discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id)


def _page_button(page: str, custom_id: str, *, current: bool, refresh: bool) -> discord.ui.Button:
    if refresh:
        return refresh_button(custom_id)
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


def remaining_id(tag: str, mention: bool, season: str | None = None, round_no: int | None = None) -> str:
    picked = f":{season_id(season)}:{round_no}" if round_no else ""
    return f"wv:left:{_bare(tag)}" + (":m" if mention else "") + picked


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
    a button from an earlier season shows its round as the bot recorded it, or says that the season is
    over, but never another war."""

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
            private=_on_finished_group(interaction, self.season),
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
    """🔄 under /war remaining: who still has attacks now (in the CWL round picked from the menu,
    when one was). Never pings again."""

    def __init__(
        self,
        tag: str,
        *,
        mention: bool = False,
        season: str | None = None,
        round_no: int | None = None,
        row: int | None = None,
    ) -> None:
        super().__init__(refresh_button(remaining_id(tag, mention, season, round_no)), row=row)
        self.tag, self.mention, self.season, self.round_no = _tag(tag), mention, season, round_no

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        season = season_from_id(match["season"]) if match["season"] else None
        round_no = int(match["round"]) if match["round"] else None
        return cls(match["tag"], mention=bool(match["mention"]), season=season, round_no=round_no)

    async def callback(self, interaction: discord.Interaction) -> None:
        async def render() -> tuple[discord.Embed, discord.ui.View]:
            _, embed, view = await _cog(interaction, "War").render_remaining(
                interaction.guild_id, self.tag, self.mention, round_no=self.round_no, season=self.season
            )
            return embed, view

        await answer_click(interaction, render)


class RemainingRoundSelect(discord.ui.DynamicItem[discord.ui.Select], template=REMAINING_ROUND_TEMPLATE):
    """The CWL season's rounds under /war remaining: picking one shows who's left in it (who
    missed, once it's over)."""

    def __init__(
        self,
        tag: str,
        season: str | None,
        options: Sequence[discord.SelectOption] = (),
        *,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=f"wv:lr:{_bare(tag)}:{season_id(season)}",
                placeholder="Pick a round",
                options=list(options) or [discord.SelectOption(label="—", value="0")],
            ),
            row=row,
        )
        self.tag, self.season = _tag(tag), season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["tag"], season_from_id(match["season"]), getattr(item, "options", None) or ())

    async def callback(self, interaction: discord.Interaction) -> None:
        picked = _picked(self.item, interaction)
        if not picked or not picked.isdigit() or picked == "0":
            await interaction.response.defer()
            return

        async def render() -> tuple[discord.Embed, discord.ui.View]:
            _, embed, view = await _cog(interaction, "War").render_remaining(
                interaction.guild_id, self.tag, False, round_no=int(picked), season=self.season
            )
            return embed, view

        await answer_click(interaction, render)


class WarAttacksButton(discord.ui.DynamicItem[discord.ui.Button], template=WAR_ATTACKS_TEMPLATE):
    """ "Attacks" under /war remaining: the war's Attacks page (every attack), as a private copy. The
    button keeps the war's ``start`` (:func:`war_start`), so it opens the same war after the next one
    was found."""

    def __init__(self, tag: str, start: int | None = None, *, row: int | None = None) -> None:
        button = discord.ui.Button(
            label="Attacks",
            style=discord.ButtonStyle.secondary,
            custom_id=f"wv:atk:{_bare(tag)}" + (f":{start}" if start else ""),
        )
        super().__init__(button, row=row)
        self.tag, self.start = _tag(tag), start

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["tag"], int(match["start"]) if match["start"] else None)

    async def callback(self, interaction: discord.Interaction) -> None:
        await answer_click(
            interaction,
            lambda: _cog(interaction, "War").render_attacks(interaction.guild_id, self.tag, self.start),
            private=True,
        )


class SeasonMissedButton(discord.ui.DynamicItem[discord.ui.Button], template=MISSED_TEMPLATE):
    """ "Missed this season" under /war remaining, as a private copy: during CWL the clan's CWL
    season (attacks used and missed per player), else the season's missed war attacks."""

    def __init__(self, tag: str, *, cwl: bool = False, row: int | None = None) -> None:
        button = discord.ui.Button(
            label="Missed this season",
            style=discord.ButtonStyle.secondary,
            custom_id=f"wv:miss:{_bare(tag)}" + (":c" if cwl else ""),
        )
        super().__init__(button, row=row)
        self.tag, self.cwl = _tag(tag), cwl

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["tag"], cwl=bool(match["cwl"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        async def render() -> Page:
            if self.cwl:
                return await _season_page(interaction, "attacks", self.tag, None)
            await resolve_clan(interaction, self.tag)  # says so if the server dropped the clan
            return await _cog(interaction, "Summary").render_page(
                interaction, "missed-wars", "current", [self.tag]
            )

        await answer_click(interaction, render, private=True)


def accounts_id(user_id: int | None, tag: str | None) -> str:
    return f"wv:acct:u:{user_id}" if user_id else f"wv:acct:p:{_bare(tag or '')}"


class AccountsRefreshButton(discord.ui.DynamicItem[discord.ui.Button], template=ACCOUNTS_TEMPLATE):
    """🔄 under /war remaining player/user: the accounts' attacks left, read again (a user's
    accounts as they're linked now)."""

    def __init__(self, user_id: int | None = None, tag: str | None = None, *, row: int | None = None) -> None:
        super().__init__(refresh_button(accounts_id(user_id, tag)), row=row)
        self.user_id, self.tag = user_id, _tag(tag) if tag else None

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["user"]) if match["user"] else None, match["tag"])

    async def callback(self, interaction: discord.Interaction) -> None:
        async def render() -> tuple[discord.Embed, discord.ui.View]:
            if self.user_id:
                tags = await interaction.client.db.get_linked_tags(self.user_id)
                if not tags:
                    raise ResolveError(f"<@{self.user_id}> has no linked accounts any more.")
            else:
                tags = [self.tag]
            return await _cog(interaction, "War").render_accounts(
                interaction.guild_id, tags, user_id=self.user_id
            )

        await answer_click(interaction, render)


def accounts_view(user_id: int | None, tag: str | None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(AccountsRefreshButton(user_id, tag))
    return view


# ------------------------------------------------------------------ CWL season pages


def season_refresh_id(page: str, tag: str, season: str | None) -> str:
    return f"cs:r:{page}:{_bare(tag)}:{season_id(season)}"


def stat_menu_id(tag: str, season: str | None) -> str:
    return f"cs:stat:{_bare(tag)}:{season_id(season)}"


def clan_menu_id(page: str, season: str | None) -> str:
    return f"cs:clan:{page}:{season_id(season)}"


def _picked(item: discord.ui.Select, interaction: discord.Interaction) -> str | None:
    values = item.values or (interaction.data or {}).get("values") or []
    return values[0] if values else None


async def _season_page(
    interaction: discord.Interaction, page: str, tag: str, season: str | None, *, refresh: bool = False
) -> Page:
    """A /cwl stats or /cwl stars page (``season``: None for the latest). Season stats only for a
    clan still linked to the server, as /cwl stars itself (the standings come from the game, for
    any clan)."""
    cog = _cog(interaction, "CWL")
    if page == "stats":
        return await cog.render_standings(interaction.guild_id, tag, season=season, refresh=refresh)
    await resolve_clan(interaction, tag)  # says so if the server dropped the clan
    return await cog.render_season_page(interaction.guild_id, tag, page, season)


class SeasonRefreshButton(discord.ui.DynamicItem[discord.ui.Button], template=SEASON_REFRESH_TEMPLATE):
    """🔄 under /cwl stats and the /cwl stars pages: the same page, read again. With a ``label``
    ("Standings", "Players' stars") the way there from another page."""

    def __init__(
        self, page: str, tag: str, season: str | None, *, label: str | None = None, row: int | None = None
    ) -> None:
        super().__init__(_link_or_refresh(label, season_refresh_id(page, tag, season)), row=row)
        self.page, self.tag, self.season = page, _tag(tag), season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        label = getattr(item, "label", None)
        return cls(match["page"], match["tag"], season_from_id(match["season"]), label=label)

    async def callback(self, interaction: discord.Interaction) -> None:
        refresh = self.item.label is None
        await answer_click(
            interaction,
            lambda: _season_page(interaction, self.page, self.tag, self.season, refresh=refresh),
            private=not refresh and _on_finished_group(interaction, self.season),
        )


class RoundAttacksButton(discord.ui.DynamicItem[discord.ui.Button], template=ROUND_ATTACKS_TEMPLATE):
    """ "Round N attacks" on /cwl attacks during a battle day: that round's Attacks page, always
    as a private copy, so the season table stays where it is."""

    def __init__(self, tag: str, season: str | None, round_no: int, *, row: int | None = None) -> None:
        button = discord.ui.Button(
            label=f"Round {round_no} attacks",
            style=discord.ButtonStyle.secondary,
            custom_id=f"cs:round:{_bare(tag)}:{season_id(season)}:{round_no}",
        )
        super().__init__(button, row=row)
        self.tag, self.season, self.round_no = _tag(tag), season, round_no

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["tag"], season_from_id(match["season"]), int(match["round"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await answer_click(
            interaction,
            lambda: _cog(interaction, "CWL").render_page(
                interaction.guild_id, self.tag, "attacks", self.round_no, season=self.season
            ),
            private=True,
        )


def _stat_emoji(icon: str | None, fallback: str) -> discord.PartialEmoji:
    return (_option_emoji(icon) if icon else None) or discord.PartialEmoji.from_str(fallback)


def stat_options(current: str | None = None) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=label,
            value=stat,
            description=description,
            emoji=_stat_emoji(icon, fallback),
            default=stat == current,
        )
        for stat, (label, description, icon, fallback) in STAT_OPTIONS.items()
    ]


class CwlStatSelect(discord.ui.DynamicItem[discord.ui.Select], template=STAT_TEMPLATE):
    """The stats a clan's CWL season can be ranked by: picking one shows that page."""

    def __init__(self, tag: str, season: str | None, current: str | None = None, *, row: int | None = None):
        super().__init__(
            discord.ui.Select(
                custom_id=stat_menu_id(tag, season), placeholder="Pick a stat", options=stat_options(current)
            ),
            row=row,
        )
        self.tag, self.season = _tag(tag), season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["tag"], season_from_id(match["season"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        stat = _picked(self.item, interaction)
        if stat not in STAT_PAGES:
            await interaction.response.defer()
            return
        await answer_click(interaction, lambda: _season_page(interaction, stat, self.tag, self.season))


def clan_options(clans: Sequence[tuple[str, str | None]], current: str) -> list[discord.SelectOption]:
    """A menu option per clan (tag, name), the shown one ticked; at most 25 (Discord's limit),
    always keeping the shown one."""
    shown = list(clans[:25])
    if all(tag != current for tag, _ in shown):
        shown[24:] = [c for c in clans if c[0] == current][:1] or shown[24:]
    return [
        discord.SelectOption(
            label=shown_name(name, tag)[:100], value=tag, description=tag, default=tag == current
        )
        for tag, name in shown
    ]


class CwlClanSelect(discord.ui.DynamicItem[discord.ui.Select], template=CLAN_TEMPLATE):
    """The server's clans: picking one shows the same page for it (the standings: its group as
    it is now, whichever season the message was from)."""

    def __init__(
        self,
        page: str,
        season: str | None,
        options: Sequence[discord.SelectOption] = (),
        *,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=clan_menu_id(page, season),
                placeholder="Pick a clan",
                options=list(options) or [discord.SelectOption(label="—", value="0")],
            ),
            row=row,
        )
        self.page, self.season = page, season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        season = season_from_id(match["season"])
        return cls(match["page"], season, getattr(item, "options", None) or ())

    async def callback(self, interaction: discord.Interaction) -> None:
        picked = _picked(self.item, interaction)
        tag = tag_or_none(picked) if picked and picked != "0" else None
        if tag is None:
            await interaction.response.defer()
            return

        season = None if self.page == "stats" else self.season  # "season over" is for 🔄 alone
        await answer_click(
            interaction,
            lambda: _season_page(interaction, self.page, tag, season),
            private=_on_finished_group(interaction, self.season),
        )


class CwlGroupButton(discord.ui.DynamicItem[discord.ui.Button], template=MEMBERS_TEMPLATE):
    """🔄 under /cwl members (the group read again), or with a ``label`` the way there: "All clans"
    under a clan's roster, "Town Halls" under the standings."""

    def __init__(
        self, tag: str, season: str | None, *, label: str | None = None, row: int | None = None
    ) -> None:
        super().__init__(_link_or_refresh(label, f"cm:group:{_bare(tag)}:{season_id(season)}"), row=row)
        self.tag, self.season = _tag(tag), season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        label = getattr(item, "label", None)
        return cls(match["tag"], season_from_id(match["season"]), label=label)

    async def callback(self, interaction: discord.Interaction) -> None:
        refresh = self.item.label is None
        await answer_click(
            interaction,
            lambda: _cog(interaction, "CWL").render_members(
                interaction.guild_id, self.tag, season=self.season
            ),
            private=not refresh and _on_finished_group(interaction, self.season),
        )


class CwlRosterSelect(discord.ui.DynamicItem[discord.ui.Select], template=ROSTER_TEMPLATE):
    """The CWL group's clans under /cwl members: picking one shows its CWL roster."""

    def __init__(
        self,
        tag: str,
        season: str | None,
        options: Sequence[discord.SelectOption] = (),
        *,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=f"cm:roster:{_bare(tag)}:{season_id(season)}",
                placeholder="Pick a clan's roster",
                options=list(options) or [discord.SelectOption(label="—", value="0")],
            ),
            row=row,
        )
        self.tag, self.season = _tag(tag), season

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        options = getattr(item, "options", None) or ()
        return cls(match["tag"], season_from_id(match["season"]), options)

    async def callback(self, interaction: discord.Interaction) -> None:
        picked = _picked(self.item, interaction)
        clan = tag_or_none(picked) if picked and picked != "0" else None
        if clan is None:
            await interaction.response.defer()
            return
        await answer_click(
            interaction,
            lambda: _cog(interaction, "CWL").render_roster(
                interaction.guild_id, self.tag, clan, season=self.season
            ),
            private=_on_finished_group(interaction, self.season),
        )


WAR_ITEMS = (  # registered by the War cog
    WarPageButton,
    RemainingRefreshButton,
    RemainingRoundSelect,
    WarAttacksButton,
    SeasonMissedButton,
    AccountsRefreshButton,
)
CWL_ITEMS = (  # registered by the CWL cog
    CwlPageButton,
    CwlRoundSelect,
    SeasonRefreshButton,
    CwlStatSelect,
    CwlClanSelect,
    RoundAttacksButton,
    CwlGroupButton,
    CwlRosterSelect,
)


# ------------------------------------------------------------------ views


def war_page_view(page: str, tag: str) -> discord.ui.View:
    """Overview · Lineup · Matchup · Attacks · 🔄 under a /war view (the shown page highlighted)."""
    view = discord.ui.View(timeout=None)
    for name in PAGES:
        view.add_item(WarPageButton(name, tag, current=name == page, row=0))
    view.add_item(WarPageButton(page, tag, refresh=True, row=0))
    return view


def cwl_page_view(
    page: str,
    tag: str,
    season: str | None,
    round_no: int,
    options: Sequence[discord.SelectOption],
    attacks_round: int | None = None,
) -> discord.ui.View:
    """The page buttons for one CWL round, "Standings", and the round menu once there's more than
    one. ``attacks_round``: the round the Attacks button opens, when not this one (a round still in
    preparation has none yet: the one on its battle day has)."""
    view = discord.ui.View(timeout=None)
    for name in PAGES:
        r = (attacks_round or round_no) if name == "attacks" else round_no
        view.add_item(CwlPageButton(name, tag, season, r, current=name == page, row=0))
    view.add_item(CwlPageButton(page, tag, season, round_no, refresh=True, row=0))
    view.add_item(_standings_button(tag, season, row=1))  # five buttons fill a row
    if len(options) > 1:
        view.add_item(CwlRoundSelect(page, tag, season, options, row=2))
    return view


def _standings_button(tag: str, season: str | None, row: int = 0) -> SeasonRefreshButton:
    return SeasonRefreshButton("stats", tag, season, label="Standings", row=row)


def _round_button(page: str, tag: str, season: str | None, round_no: int, label: str) -> CwlPageButton:
    """The way to a round's page from another page."""
    button = CwlPageButton(page, tag, season, round_no, row=0)
    button.item.label = label
    return button


def _add_clan_menu(
    view: discord.ui.View,
    page: str,
    tag: str,
    season: str | None,
    clans: Sequence[discord.SelectOption],
    row: int,
) -> None:
    if any(o.value != tag for o in clans):  # only when there's another clan to switch to
        view.add_item(CwlClanSelect(page, season, clans, row=row))


def cwl_stat_view(
    stat: str,
    tag: str,
    season: str | None,
    clans: Sequence[discord.SelectOption],
    battle_round: int | None = None,
    *,
    empty: bool = False,
) -> discord.ui.View:
    """🔄 (and, with ``battle_round``, a button to that round's Attacks page), "Standings", the stat
    menu and the clan menu under a /cwl stars page. ``empty``: nothing of that season is recorded, so
    the clan may have been in no group at all: "Standings" then opens what /cwl stats does."""
    view = discord.ui.View(timeout=None)
    view.add_item(SeasonRefreshButton(stat, tag, season, row=0))
    if battle_round:
        view.add_item(RoundAttacksButton(tag, season, battle_round, row=0))
    view.add_item(_standings_button(tag, None if empty else season))
    view.add_item(CwlStatSelect(tag, season, stat, row=1))
    _add_clan_menu(view, stat, tag, season, clans, row=2)
    return view


def cwl_standings_view(
    tag: str,
    season: str | None,
    clans: Sequence[discord.SelectOption],
    round_no: int | None = None,
    *,
    recorded: bool = False,
) -> discord.ui.View:
    """🔄, the ways to our round ``round_no``, the players' stars (which the bot only has of the server's
    own ``clans``) and the group's Town Halls, and the clan menu under /cwl stats. ``recorded``: our own
    rounds, once the game doesn't give the group any more: then 🔄 could only say that the season is
    over, and there are no Town Halls to show."""
    view = discord.ui.View(timeout=None)
    if not recorded:
        view.add_item(SeasonRefreshButton("stats", tag, season, row=0))
    if round_no:
        view.add_item(_round_button("overview", tag, season, round_no, f"Round {round_no}"))
    if any(o.value == tag for o in clans):
        view.add_item(SeasonRefreshButton("stars", tag, season, label="Players' stars", row=0))
    if not recorded:
        view.add_item(CwlGroupButton(tag, season, label="Town Halls", row=0))
    _add_clan_menu(view, "stats", tag, season, clans, row=1)
    return view


def roster_options(clans: Sequence[Any], shown: str | None = None) -> list[discord.SelectOption]:
    """A menu option per clan in the CWL group (at most 25): its name, roster size and how many
    play at its highest Town Hall (with that Town Hall's icon once uploaded); ``shown`` ticked."""
    options = []
    for c in clans[:25]:
        ths = [m.town_hall for m in c.members if m.town_hall]
        size = f"{len(c.members)} player{'' if len(c.members) == 1 else 's'}"
        top = f" · {ths.count(max(ths))} at TH{max(ths)}" if ths else ""
        options.append(
            discord.SelectOption(
                label=shown_name(c.name, c.tag)[:100],
                value=c.tag,
                description=f"{size}{top}",
                emoji=_option_emoji(f"th{max(ths)}") if ths else None,
                default=c.tag == shown,
            )
        )
    return options


def cwl_members_view(
    tag: str, season: str | None, rosters: Sequence[discord.SelectOption], lineup_round: int | None
) -> discord.ui.View:
    """🔄, a button to the lineup of ``lineup_round`` (the next round) when there is one, "Standings",
    and the roster menu under /cwl members."""
    view = discord.ui.View(timeout=None)
    view.add_item(CwlGroupButton(tag, season, row=0))
    if lineup_round:
        view.add_item(_round_button("lineup", tag, season, lineup_round, f"Round {lineup_round} lineup"))
    view.add_item(_standings_button(tag, season))
    if rosters:
        view.add_item(CwlRosterSelect(tag, season, rosters, row=1))
    return view


def cwl_roster_view(tag: str, season: str | None, rosters: Sequence[discord.SelectOption]) -> discord.ui.View:
    """ "All clans" (back to /cwl members) and the roster menu under one clan's CWL roster."""
    view = discord.ui.View(timeout=None)
    view.add_item(CwlGroupButton(tag, season, label="All clans", row=0))
    view.add_item(CwlRosterSelect(tag, season, rosters, row=1))
    return view


def remaining_view(
    tag: str,
    mention: bool,
    *,
    season: str | None = None,
    picked_round: int | None = None,
    cwl_round: int | None = None,
    start: int | None = None,
    attacks: bool = False,
    season_missed: bool = False,
    rounds: Sequence[discord.SelectOption] = (),
) -> discord.ui.View:
    """🔄 under /war remaining (for ``picked_round`` when it came from the round menu), then the
    Attacks page of the war (``cwl_round``'s during CWL, else of the one with this ``start``) when
    there are ``attacks``, "Missed this season" for a server clan, and during CWL the round menu."""
    view = discord.ui.View(timeout=None)
    view.add_item(
        RemainingRefreshButton(
            tag, mention=mention, season=season if picked_round else None, round_no=picked_round, row=0
        )
    )
    if attacks:
        view.add_item(
            RoundAttacksButton(tag, season, cwl_round, row=0)
            if cwl_round
            else WarAttacksButton(tag, start, row=0)
        )
    if season_missed:
        view.add_item(SeasonMissedButton(tag, cwl=cwl_round is not None, row=0))
    if len(rounds) > 1:
        view.add_item(RemainingRoundSelect(tag, season, rounds, row=1))
    return view


def _option_emoji(name: str) -> discord.PartialEmoji | None:
    """The app emoji, only once it's uploaded (a menu option refuses plain text like ▲)."""
    raw = EMOJIS.get(name)
    emoji = discord.PartialEmoji.from_str(raw) if raw else None
    return emoji if emoji is not None and emoji.id else None


RESULT_EMOJIS = {"win": "ui_arrow_up", "lose": "ui_arrow_down", "tie": "ui_draw"}


def round_options(wars: Sequence[tuple[int, Any]], clan_tag: str, shown: int) -> list[discord.SelectOption]:
    """A menu option per round we have a war in: its state, the opponent and the score, with the
    result's arrow (as it stands, on battle day); ``shown`` ticked."""
    options = []
    for round_no, war in wars:
        ours, theirs = war_sides(war, clan_tag)
        state = state_value(war)
        vs = f"vs {shown_name(theirs.name, theirs.tag)}"
        emoji = None
        if state == "preparation":
            parts = ["Preparation", vs]
        elif getattr(war, "end_unseen", False):  # a stored round, as the bot saw it last
            parts = ["War ended", vs, f"last seen {ours.stars}–{theirs.stars}"]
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
            emoji = _option_emoji(RESULT_EMOJIS[result])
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
