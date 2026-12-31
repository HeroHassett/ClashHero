"""/requirements: what a clan asks of its members, who doesn't meet it, and which clans an account may join.

The rules are in repos/requirement_rules.py, who is held to them in repos/requirement_report.py, and how it
all reads in _requirement_text.py and _requirement_embeds.py."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import tasks

from clashhero.cogs import _requirement_check as check
from clashhero.cogs import _requirement_page as page
from clashhero.cogs import _requirement_posts as posts
from clashhero.cogs import _requirement_report as report
from clashhero.cogs._base import BaseCog, keep_running
from clashhero.cogs._options import CLAN_OPTION, SEASON_OPTION
from clashhero.utils.checks import manager
from clashhero.utils.resolve import clan_autocomplete, resolve_clan

log = logging.getLogger(__name__)


class Requirements(BaseCog):
    requirements = app_commands.Group(
        name="requirements",
        description="A clan's rules for its members, and who doesn't meet them",
        guild_only=True,
    )

    async def cog_load(self) -> None:
        self.tell_leaders.start()

    async def cog_unload(self) -> None:
        self.tell_leaders.cancel()

    @requirements.command(name="setup", description="Set what a clan asks of its members, and who is told")
    @app_commands.describe(clan=CLAN_OPTION)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    async def setup_page(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        await page.open_page(interaction, await resolve_clan(interaction, clan))

    @requirements.command(name="report", description="See who in a clan doesn't meet its rules")
    @app_commands.describe(
        clan="Clan tag or alias (default: every clan that has rules)", season=SEASON_OPTION
    )
    @app_commands.choices(
        season=[
            app_commands.Choice(name="This season", value="this"),
            app_commands.Choice(name="Last season", value="last"),
        ]
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    async def report(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan) if clan else None
        await report.open_report(interaction, tag, last=season is not None and season.value == "last")

    @requirements.command(name="check", description="See which of the clans here an account may join")
    @app_commands.describe(players="Player tags or profile links, or one player's name or @mention")
    async def check(self, interaction: discord.Interaction, players: str) -> None:
        await check.open_check(interaction, players)

    @keep_running
    @tasks.loop(minutes=1)
    async def tell_leaders(self) -> None:
        """New members below the rules to join, reached limits, and the reports of seasons that are over."""
        await posts.run(self.bot, datetime.now(UTC))

    @tell_leaders.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot) -> None:
    await bot.add_cog(Requirements(bot))
