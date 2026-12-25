"""Clan Games leaderboard (points tracked from the "Games Champion" achievement delta)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog
from clashhero.cogs._capital_views import CAPITAL_ITEMS, LATEST, Shown, menu_ids, page_view
from clashhero.cogs._live_embeds import (
    MAX_GAMES_CAP,
    clan_row_header,
    fit_names,
    games_text,
    games_unseen,
    icon_text,
)
from clashhero.cogs._log_embeds import arrow, month_label
from clashhero.cogs._options import CLAN_OPTION, games_cap_option
from clashhero.cogs._war_embeds import cwl_season_label, listed, same_names
from clashhero.cogs._war_views import Page
from clashhero.repos import capital as cap_repo
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import make_embed
from clashhero.utils.resolve import ResolveError, clan_autocomplete, resolve_clan
from clashhero.utils.seasons import (
    Window,
    clan_games_by_id,
    cwl_season_key,
    latest_clan_games,
    next_clan_games,
    utcnow,
)
from clashhero.utils.style import SEP


def picked_games(month: str | None) -> Window:
    """The Clan Games the ``month`` option names ("December 2026", "2026-12"), the latest ones without
    it. The next ones can be opened before they start, later ones can't."""
    latest = latest_clan_games()
    if not month:
        return latest
    key = cwl_season_key(month)
    if key is None:
        raise ResolveError(f"Pick a month like `{month_label(latest.id)}`.")
    games = clan_games_by_id(key)
    if games.start > next_clan_games(latest).start:
        raise ResolveError("Those Clan Games haven't been played yet.")
    return games


async def month_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """The months with recorded points for the clan the command would show (the server's clans when
    it can't tell yet), newest first, by name, matching what's typed."""
    db = interaction.client.db
    try:
        clans = [await resolve_clan(interaction, getattr(interaction.namespace, "clan", None))]
    except ResolveError:
        clans = await db.get_guild_clans(interaction.guild_id)
    typed = current.strip().lower()
    months = [(month_label(m), m) for m in await cap_repo.clan_games_months(db, clans)]
    found = [app_commands.Choice(name=name, value=m) for name, m in months if typed in f"{name} {m}".lower()]
    return found[:25]


def no_points(games: Window) -> str:
    """The heading of who isn't on the leaderboard."""
    return "No points yet" if utcnow() < games.end else "No points recorded"


class ClanGames(BaseCog):
    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*CAPITAL_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(*CAPITAL_ITEMS)

    @app_commands.command(name="clangames", description="Clan Games points leaderboard")
    @app_commands.describe(
        clan=CLAN_OPTION,
        month="Month like December 2026 (default: the latest Clan Games)",
        cap=games_cap_option(),
        show_missing="List members who haven't scored yet (default: no)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete, month=month_autocomplete)
    @app_commands.guild_only()
    async def clangames(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        month: str | None = None,
        cap: app_commands.Range[int, 1000, MAX_GAMES_CAP] | None = None,
        show_missing: bool = False,
    ) -> None:
        tag, games = await resolve_clan(interaction, clan), picked_games(month)
        shown = Shown("games", tag, games.id if month else LATEST, cap or 0, show_missing)
        embed, view = await self.render_games(interaction.guild_id, shown)
        await interaction.response.send_message(embed=embed, view=view)

    async def render_games(self, guild_id: int | None, shown: Shown) -> Page:
        """A clan's Clan Games of a month, with the buttons and menus."""
        tag, latest = shown.tag, latest_clan_games()
        games = latest if shown.when == LATEST else clan_games_by_id(shown.when)
        rows = await cap_repo.clan_games_rows(self.db, tag, games.id)
        since = await cap_repo.games_counted_since(self.db, tag, games.id)
        e = await make_embed(
            self.bot,
            guild_id,
            title=icon_text(EMOJIS.get("ui_clan_games"), f"Clan Games{SEP}{month_label(games.id)}"),
            description=games_text(rows, games, cap=shown.cap or None, since=since),
            timestamp=discord.utils.utcnow(),
        )
        clan_row_header(e, await self.db.get_clan_row(tag), tag)
        now = utcnow()
        # Before the games, after ones the bot didn't see, and without any points it would list everybody.
        listable = games.start <= now and (rows or now < games.end) and not games_unseen(games, since)
        if shown.missing and listable:
            await self._add_missing(e, tag, games, rows)
        label = "Hide who has no points" if shown.missing else no_points(games)
        other = (label, shown._replace(missing=not shown.missing)) if listable else None
        months = {*await cap_repo.clan_games_months(self.db, [tag]), latest.id, games.id}
        options = [
            discord.SelectOption(label=cwl_season_label(month), value=month, default=month == games.id)
            for month in menu_ids(months, games.id)
        ]
        return e, await page_view(self.db, guild_id, shown, other=other, menu="month", options=options)

    async def _add_missing(
        self, e: discord.Embed, tag: str, games: Window, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Who of the clan isn't on the leaderboard: without any points, and with points it doesn't get."""
        missing = await cap_repo.clan_games_missing(self.db, tag, games.id)
        others = await cap_repo.clan_games_elsewhere(self.db, tag, games.id)
        same = same_names([*rows, *missing, *others])
        absent = fit_names([listed(m, same) for m in missing]) if missing else ""
        e.add_field(
            name=icon_text(arrow("down") if missing else "", f"{no_points(games)} ({len(missing)})"),
            value=absent or f"{arrow('up')} Everyone has scored",
            inline=False,
        )
        for heading, known in (("Points for another clan", True), ("Points, clan not known", False)):
            names = [f"{listed(m, same)} ({m['points']:,})" for m in others if bool(m["clan_tag"]) == known]
            if names:
                e.add_field(
                    name=icon_text(EMOJIS.get("ui_clan_games"), f"{heading} ({len(names)})"),
                    value=fit_names(names),
                    inline=False,
                )


async def setup(bot) -> None:
    await bot.add_cog(ClanGames(bot))
