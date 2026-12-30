"""Bot class: owns the Discord connection, the Clash API client, the database and the
background collector. Feature cogs in ``clashhero/cogs`` are discovered automatically."""

from __future__ import annotations

import asyncio
import logging
import pkgutil
from datetime import UTC, datetime, time

import coc
import discord
from discord.ext import commands, tasks

from clashhero import cogs
from clashhero.cogs._base import keep_running
from clashhero.cogs._which_clan import command_error
from clashhero.config import Config, ConfigError
from clashhero.db import Database
from clashhero.events import MaintenanceChanged
from clashhero.services import emojis
from clashhero.services.collector import ClashNotSignedIn, Collector, unreachable
from clashhero.services.cwl_lookup import CwlLookup
from clashhero.services.ranked_lookup import RankedLookup
from clashhero.utils import ranked

log = logging.getLogger(__name__)

LOGIN_RETRY_SECONDS = 60  # signing in to the Clash API again while it can't be reached
# For posts on their way when the bot stops, and for the jobs that this cuts off. With the log cog's
# UNLOAD_SECONDS that has to stay below the 10 after which Docker kills it.
FINISH_POSTS_SECONDS = 3
FINISH_JOBS_SECONDS = 1


class _NotSignedIn:
    """Stands in for coc.py's HTTP client until the bot has signed in: every request fails as an
    unreachable API (so commands say it isn't responding and war pages use stored wars) instead
    of with coc.py's own errors about missing keys."""

    base_url = "https://api.clashofclans.com/v1"

    async def request(self, *args, **kwargs):
        raise ClashNotSignedIn()

    async def close(self) -> None:
        pass

    def __getattr__(self, name: str):
        async def not_signed_in(*args, **kwargs):
            raise ClashNotSignedIn()

        return not_signed_in


def discover_extensions() -> list[str]:
    """Every module in clashhero.cogs not starting with an underscore."""
    names = sorted(m.name for m in pkgutil.iter_modules(cogs.__path__) if not m.name.startswith("_"))
    for name in names:
        if not name.isidentifier():  # "boosts 2.py": a file sync's copy; loading both would stop the bot
            log.warning("Skipped cogs/%s.py: not a valid module name, probably a stray copy", name)
    return [f"{cogs.__name__}.{name}" for name in names if name.isidentifier()]


class ClashHeroBot(commands.AutoShardedBot):
    def __init__(self, config: Config) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,
            # Only what the bot uses: its servers, and their members for autoroles and nicknames (a
            # privileged intent). Commands, buttons and forms come without asking.
            intents=discord.Intents(guilds=True, members=True),
            # Never ping @everyone/@here, even if a user-written message (e.g. a reminder) contains it.
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=True, users=True),
        )
        self.config = config
        self.db = Database(config.database_path)
        # raw_attribute keeps the raw payload so we can read fields coc.py doesn't model yet
        # (e.g. leagueTier, see utils/ranked.py).
        self.coc = coc.Client(
            key_names=config.coc_key_name, key_count=config.coc_key_count, raw_attribute=True
        )
        self.collector = Collector(self)
        url = config.cwl_archive_url
        self.cwl_lookup = CwlLookup(self.db, url) if url else None
        self.ranked_lookup = RankedLookup(self.db, self.coc)
        self.command_ids: dict[str, int] = {}  # first word -> id at Discord, for commands to tap (/help)
        self.tree.on_error = command_error

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.connect_clash_api()

        self._emoji_task = asyncio.create_task(self._sync_emojis())
        self.league_tier_loop.start()

        for ext in discover_extensions():
            await self.load_extension(ext)
            log.info("Loaded %s", ext)

        if self.config.dev_guild_id:
            guild = discord.Object(id=self.config.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands to dev guild %s", len(synced), guild.id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d global commands", len(synced))
        self.command_ids = {command.name: command.id for command in synced}

    clash_ready = False  # signed in to the Clash API: the collector may start
    _login_task: asyncio.Task | None = None
    fatal_error: BaseException | None = None  # why the bot stopped itself (raised again by run())

    async def connect_clash_api(self) -> None:
        """Authenticate with the official Clash of Clans API.

        Only the public developer API is used. The bot never signs in to a game account.
        With API tokens nothing is signed in to at all; with email/password coc.py signs in to
        the developer portal (developer.clashofclans.com) to create IP-whitelisted keys.

        The bot starts even when the API can't be reached (instead of crashing and being
        restarted over and over): it counts as not responding, and signing in is tried again
        every minute until it works."""
        try:
            mode = await self._clash_login()
        except Exception as e:
            if not unreachable(e):
                raise
            log.warning("Couldn't sign in to the Clash of Clans API (%r); trying again every minute", e)
            self.collector.note_maintenance(datetime.now(UTC), announce=False, outage=True)
            await self._drop_clash_session()
            self._login_task = asyncio.create_task(self._retry_clash_login())
            return
        await self._check_clash_api(mode)

    async def _drop_clash_session(self) -> None:
        """After a failed sign-in: close the half-made session (it isn't reused) and stand in
        :class:`_NotSignedIn` until the next try works."""
        old = getattr(self.coc, "http", None)
        if old is not None and not isinstance(old, _NotSignedIn):
            try:
                await old.close()
            except Exception:
                log.debug("Closing the failed Clash API session failed", exc_info=True)
        self.coc.http = _NotSignedIn()

    async def _clash_login(self) -> str:
        if self.config.uses_api_tokens:
            await self.coc.login_with_tokens(*self.config.coc_api_tokens)
            return f"{len(self.config.coc_api_tokens)} API token(s)"
        await self.coc.login(self.config.coc_email, self.config.coc_password)
        return "developer-portal credentials"

    async def _retry_clash_login(self) -> None:
        """Sign in again every minute until it works, then start collecting. An error that trying
        again can't fix (wrong credentials, a key for another IP) stops the bot with that error,
        rather than leaving it up with everything paused for good."""
        try:
            while True:
                await asyncio.sleep(LOGIN_RETRY_SECONDS)
                try:
                    mode = await self._clash_login()
                except Exception as e:
                    if not unreachable(e):
                        raise
                    await self._drop_clash_session()
                    continue
                break
            await self._check_clash_api(mode)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("Signing in to the Clash of Clans API failed for good: %r", e)
            self.fatal_error = e
            await self.close()
            return
        if self.is_ready():
            await self.collector.start()

    async def _check_clash_api(self, mode: str) -> None:
        try:
            await self.coc.search_locations(limit=1)  # one cheap request to validate access
        except coc.Maintenance:
            self.collector.note_maintenance(datetime.now(UTC), announce=False)
        except (coc.Forbidden, coc.InvalidCredentials) as e:
            raise ConfigError(
                "The Clash of Clans API rejected the key. API keys only work from the IP "
                "addresses listed on the key at developer.clashofclans.com; add this machine's "
                f"public IP to the key (or create a new key) and restart. API said: {e}"
            ) from e
        except Exception as e:
            if not unreachable(e):
                raise
            self.collector.note_maintenance(datetime.now(UTC), announce=False, outage=True)
        else:
            await self._refresh_league_tiers()
        self.clash_ready = True
        log.info("Connected to the Clash of Clans API using %s", mode)

    async def on_clash_maintenance(self, event: MaintenanceChanged) -> None:
        if not event.started:  # game updates come with maintenance: new leagues, and their icons
            await self._refresh_league_tiers()
            await self._sync_emojis()

    @keep_running
    @tasks.loop(time=time(12, tzinfo=UTC))
    async def league_tier_loop(self) -> None:
        """For a league that was added at another time, or couldn't be read right after maintenance."""
        if not self.collector.in_maintenance and await self._refresh_league_tiers():
            await self._sync_emojis()

    async def _refresh_league_tiers(self) -> list[str]:
        """Load the current ranked tiers so tiers added in a game update are recognised. Returns those."""
        added: list[str] = []
        try:
            data = await self.coc.http.request(coc.http.Route("GET", self.coc.http.base_url, "/leaguetiers"))
            items = sorted(data.get("items") or [], key=lambda i: i.get("id", 0))
            added = ranked.set_tiers([i.get("name") for i in items])
            if added:
                log.warning("New ranked league tiers from the API: %s", ", ".join(added))
        except Exception:
            log.warning("Couldn't load ranked league tiers; using the last known list", exc_info=True)
        return added

    async def _sync_emojis(self) -> None:
        """Load ClashHero's app emojis and upload missing official icons (league tiers, labels)
        and the arrows the bot draws itself; then delete the number pictures it no longer uses."""
        try:
            await emojis.sync_official(self)
            await emojis.sync_drawn(self)
            await emojis.drop_old_numbers(self)
        except Exception:
            log.warning("Emoji sync failed; messages fall back to text", exc_info=True)

    async def on_ready(self) -> None:
        log.info("Ready as %s (id=%s)", self.user, getattr(self.user, "id", "?"))
        if self.clash_ready:
            await self.collector.start()  # else once signing in to the Clash API works

    async def _finish(self, kind: str, seconds: float) -> None:
        """Wait for the tasks whose name begins with ``kind``, but no longer than that."""
        running = {t for t in asyncio.all_tasks() if t.get_name().startswith(kind)}
        if running := running - {asyncio.current_task()}:
            _, late = await asyncio.wait(running, timeout=seconds)
            for task in late:
                log.warning("Stopped before this had ended: %s", task.get_name())

    async def close(self) -> None:
        # Stop what polls and posts before closing what it uses: the collector, then the cogs'
        # loops and the Discord connection (super().close() unloads the cogs), then the
        # Clash API client and the database.
        self.collector.stop()
        self.league_tier_loop.cancel()
        # What it just found is stored as seen: nothing would post it after the restart. So a post that waits
        # for something it can do without goes out now.
        self.dispatch("clashhero_stopping")
        await self._finish("discord.py: on_clash_", FINISH_POSTS_SECONDS)
        if self._login_task is not None and self._login_task is not asyncio.current_task():
            self._login_task.cancel()
        await super().close()
        # Jobs that were cut off while sending still note in the database that it's due again.
        await self._finish("discord-ext-tasks: ", FINISH_JOBS_SECONDS)
        if self.coc.http is not None:  # only set once login() succeeded
            await self.coc.close()
        await self.db.close()
