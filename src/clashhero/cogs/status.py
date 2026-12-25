"""/status and the bot's Discord presence.

The presence shows the Clash API state to everyone in every server: "Watching N clans · /help"
normally, and "🛠️ Clash API maintenance" (idle) while Supercell's API is down, which is usually
during a game update. /status gives the details: API state, when each kind of data last updated,
and what's being tracked.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import commands, tasks

from clashhero import __version__
from clashhero.cogs._base import BaseCog, keep_running
from clashhero.events import MaintenanceChanged
from clashhero.services.pace import PaceMonitor
from clashhero.utils.fmt import duration, guild_color, ts
from clashhero.utils.style import ICONS, SEP

log = logging.getLogger(__name__)

LOOP_LABELS = (  # (collector loop, label, ICONS key)
    ("clans", "Clans & donations", "clan"),
    ("players", "Players & ranked", "trophy"),
    ("wars", "Wars & CWL", "war"),
    ("raids", "Capital raids", "capital"),
)


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def presence_for(
    in_maintenance: bool,
    clans: int,
    servers: int = 1,
    phase: int = 0,
    outage: bool = False,
    refused: bool = False,
) -> tuple[discord.Status, discord.BaseActivity]:
    """What the member list shows under the bot's name. Rotates between a help hint and what's
    being watched; the API being down (maintenance, with ``outage`` not responding, with ``refused``
    refusing the bot's key) always wins."""
    if in_maintenance:
        name = "⚠️ Clash API not responding" if outage else "🛠️ Clash API maintenance"
        if refused:
            name = "⚠️ Clash API refuses the bot's key"
        return discord.Status.idle, discord.CustomActivity(name=name)
    if phase % 2 == 0:
        return discord.Status.online, discord.CustomActivity(name="/help for commands")
    label = f"{_plural(clans, 'clan')} in {_plural(servers, 'server')}"
    return discord.Status.online, discord.Activity(type=discord.ActivityType.watching, name=label)


def status_fields(
    *,
    in_maintenance: bool,
    maintenance_since: datetime | None,
    last_success: dict[str, datetime],
    pace: PaceMonitor | None = None,
    outage: bool = False,
    refused: bool = False,
    failing: Mapping[str, int] | None = None,
) -> list[tuple[str, str]]:
    """(name, value) embed fields describing API state and data freshness. ``pace`` adds a line
    when quiet players are read less often than every cycle, and one when collection is falling
    behind; ``failing`` (kind: how many) one for the data that can't be processed."""
    if in_maintenance:
        since = f" since {ts(maintenance_since)}" if maintenance_since else ""
        down = "⚠️ **Not responding**" if outage else "🛠️ **Down for maintenance**"
        api = f"{down}{since}. ClashHero resumes automatically when it's back."
        if refused:
            api = f"⚠️ **Refusing the bot's key**{since}. Nothing updates until the bot's owner fixes it."
    else:
        api = "✅ Online"
    fresh = "\n".join(
        f"{ICONS[icon]} {label}: "
        + (ts(last_success[key]) if key in last_success else "waiting for first update")
        for key, label, icon in LOOP_LABELS
    )
    if pace is not None and (minutes := pace.quiet_minutes()):
        fresh += f"\n{ICONS['time']} Quiet players every ~{minutes} min"
    if pace is not None and pace.behind:
        fresh += f"\n{ICONS['warning']} Falling behind: add API keys or a bigger server"
    if failing:
        what = ", ".join(_plural(n, kind) for kind, n in failing.items())
        fresh += (
            f"\n{ICONS['warning']} Not updating: {what}. Their data can't be processed; "
            "the bot's log says why"
        )
    return [("Clash of Clans API", api), ("Last updated", fresh)]


def tracking_text(clans: int, players: int) -> str:
    """``🏰 **12** clans · **3,400** players`` with the clan icon."""
    return f"{ICONS['clan']} **{clans:,}** clans{SEP}**{players:,}** players"


class Status(BaseCog):
    def __init__(self, bot) -> None:
        super().__init__(bot)
        self.started_at = datetime.now(UTC)
        self._shown: tuple | None = None
        self._phase = 0

    async def cog_load(self) -> None:
        self.presence_loop.start()

    async def cog_unload(self) -> None:
        self.presence_loop.cancel()

    async def _clan_count(self) -> int:
        return await self.db.fetchval("SELECT COUNT(DISTINCT clan_tag) FROM guild_clans", (), 0)

    async def refresh_presence(self, force: bool = False, rotate: bool = False) -> None:
        if rotate:
            self._phase += 1
        state = (
            self.collector.in_maintenance,
            await self._clan_count(),
            len(self.bot.guilds),
            self._phase % 2,
            getattr(self.collector, "outage", False),
            getattr(self.collector, "refused", False),
        )
        if state == self._shown and not force:
            return
        status, activity = presence_for(*state)
        try:
            await self.bot.change_presence(status=status, activity=activity)
            self._shown = state
        except Exception:  # not connected yet, or rate limited; the loop retries
            log.debug("Couldn't update presence", exc_info=True)

    @keep_running
    @tasks.loop(minutes=5)
    async def presence_loop(self) -> None:
        await self.refresh_presence(rotate=True)

    @presence_loop.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.refresh_presence(force=True)

    @commands.Cog.listener()
    async def on_clash_maintenance(self, _: MaintenanceChanged) -> None:
        await self.refresh_presence(force=True)

    @app_commands.command(
        name="status", description="Whether the Clash of Clans API is up and how fresh ClashHero's data is"
    )
    async def status(self, interaction: discord.Interaction) -> None:
        now = datetime.now(UTC)
        c = self.collector
        # Without the notice other pages have during maintenance: the first field says it.
        color = await guild_color(self.bot, interaction.guild_id)
        e = discord.Embed(title="ClashHero status", color=color)
        for name, value in status_fields(
            in_maintenance=c.in_maintenance,
            outage=getattr(c, "outage", False),
            refused=getattr(c, "refused", False),
            maintenance_since=c.maintenance_since,
            last_success=c.last_success,
            pace=c.pace,
            failing=c.failing_items(now),
        ):
            e.add_field(name=name, value=value, inline=False)
        players = await self.db.fetchval("SELECT COUNT(*) FROM players", (), 0)
        clans = await self._clan_count()
        e.add_field(name="Tracking", value=tracking_text(clans, players))
        e.add_field(name="Servers", value=f"**{len(self.bot.guilds):,}**")
        latency = self.bot.latency
        e.add_field(
            name="Discord latency", value=f"**{latency * 1000:.0f} ms**" if latency == latency else "—"
        )
        e.set_footer(text=f"ClashHero {__version__} · up {duration((now - self.started_at).total_seconds())}")
        await interaction.response.send_message(embed=e, ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Status(bot))
