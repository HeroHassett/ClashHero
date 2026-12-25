"""Clan Games leaderboard (points tracked from the "Games Champion" achievement delta)."""

from __future__ import annotations

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog
from clashhero.cogs._live_embeds import (
    MAX_GAMES_CAP,
    clan_row_header,
    fit_names,
    games_cap,
    games_since_line,
    games_summary_lines,
    games_table,
    games_window_line,
    icon_text,
    no_games_points,
)
from clashhero.cogs._log_embeds import arrow, month_label
from clashhero.cogs._options import CLAN_OPTION, games_cap_option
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


def games_embed_text(summary: cap_repo.GamesSummary, when: str = "", limit: int = 50) -> str:
    """The clan's points and tier, when the games start or end and since when they're counted
    (``when``), then the leaderboard."""
    lines = games_summary_lines(summary.total)
    if summary.cap != cap_repo.GAMES_PLAYER_CAP:  # an event with a raised cap
        lines[0] += f" · cap **{summary.cap:,}** per player"
    head = "\n".join([*lines, *([when] if when else [])])
    rows = summary.rows[:limit]
    return f"{head}\n\n{games_table(rows, 4090 - len(head))}"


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


class ClanGames(BaseCog):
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
        tag = await resolve_clan(interaction, clan)
        games, now = picked_games(month), utcnow()
        rows = await cap_repo.clan_games_rows(self.db, tag, games.id)
        summary = cap_repo.summarize_games(rows, games_cap(cap))
        clan_row = await self.db.get_clan_row(tag)
        when = games_window_line(games, now) if games.start >= latest_clan_games(now).start else ""
        since = games_since_line(games, await cap_repo.games_counted_since(self.db, tag, games.id))
        lines = [line for line in (when, since) if line]
        no_points = now >= games.end and not rows
        if no_points:
            text = "\n".join([no_games_points(games), *lines])
        else:
            text = games_embed_text(summary, "\n".join(lines))
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=icon_text(EMOJIS.get("ui_clan_games"), f"Clan Games {month_label(games.id)}"),
            description=text,
        )
        clan_row_header(e, clan_row, tag)
        if now < games.start:
            e.set_footer(text="Clan Games haven't started yet.")
        if show_missing and not no_points:  # without any points it would list everybody
            missing = await cap_repo.clan_games_missing(self.db, tag, games.id)
            names = [discord.utils.escape_markdown(m["name"] or m["player_tag"]) for m in missing]
            heading = f"No points yet ({len(missing)})"
            if now >= games.end:  # over: who is listed may only have joined since
                heading = f"No points recorded ({len(missing)} of today's members)"
            e.add_field(
                name=icon_text(arrow("down") if missing else "", heading),
                value=fit_names(names) if names else f"{arrow('up')} Everyone has scored",
                inline=False,
            )
            others = await cap_repo.clan_games_elsewhere(self.db, tag, games.id)
            for heading, known in (("Points for another clan", True), ("Points, clan not known", False)):
                names = [
                    f"{discord.utils.escape_markdown(m['name'] or m['player_tag'])} ({m['points']:,})"
                    for m in others
                    if bool(m["clan_tag"]) == known
                ]
                if names:
                    e.add_field(
                        name=icon_text(EMOJIS.get("ui_clan_games"), f"{heading} ({len(names)})"),
                        value=fit_names(names),
                        inline=False,
                    )
        await interaction.response.send_message(embed=e)


async def setup(bot) -> None:
    await bot.add_cog(ClanGames(bot))
