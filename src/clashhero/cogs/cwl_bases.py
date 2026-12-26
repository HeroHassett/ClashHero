"""CWL base layouts in the running bot: a round is drafted when its preparation starts, a
3-starred player's next base is swapped at once, a round's bases are recorded as used when its
battle day starts, and once a minute changes of the lineup are followed, drafts go out by
themselves and players who haven't pressed **Base set ✅** get their one reminder. The work is in
``_cwl_base_rounds``; this cog wires it to the collector's events, the minute loop and the
persistent buttons (**Base set ✅** and the round panel's, and what answers for the private panels
from before a restart)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from discord.ext import commands, tasks

from clashhero import events as ev
from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.cogs._base import BaseCog, keep_running
from clashhero.cogs._base_views import DYNAMIC_ITEMS

log = logging.getLogger(__name__)


class CwlBases(BaseCog):
    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*DYNAMIC_ITEMS)
        self.tick_loop.start()

    async def cog_unload(self) -> None:
        self.tick_loop.cancel()
        self.bot.remove_dynamic_items(*DYNAMIC_ITEMS)

    # ------------------------------------------------------------------ the minute loop

    @keep_running
    @tasks.loop(minutes=1)
    async def tick_loop(self) -> None:
        try:
            await rounds.tick(self.bot, datetime.now(UTC))
        except Exception:  # an error escaping a tasks.loop would stop it for good
            log.exception("CWL base layouts: the minute check failed")

    @tick_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ clash events

    @commands.Cog.listener()
    async def on_clash_cwl_round_prepared(self, event: ev.CWLRoundPrepared) -> None:
        try:
            await rounds.prepare_round(self.bot, event)
        except Exception:
            log.exception("CWL base layouts: drafting %s round %s failed", event.clan_tag, event.round_no)

    @commands.Cog.listener()
    async def on_clash_war_attack(self, event: ev.WarAttackMade) -> None:
        try:
            await rounds.on_three_star(self.bot, event.war, event.attack, datetime.now(UTC))
        except Exception:
            log.exception("CWL base layouts: handling an attack in %s's war failed", event.clan_tag)

    @commands.Cog.listener()
    async def on_clash_war_state(self, event: ev.WarStateChanged) -> None:
        if event.new_state not in ("inWar", "warEnded"):
            return  # bases are recorded as used once the battle day has started
        try:
            await rounds.record_round_usage(self.bot, event.war)
        except Exception:
            log.exception("CWL base layouts: recording %s's bases as used failed", event.clan_tag)


async def setup(bot) -> None:
    await bot.add_cog(CwlBases(bot))
