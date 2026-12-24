import asyncio
import os
import signal
from pathlib import Path

import discord
import pytest
from discord.ext import commands, tasks

import clashhero.__main__ as entry
from clashhero import events as ev
from clashhero.bot import ClashHeroBot
from clashhero.cogs import logs
from clashhero.config import Config

CONFIG = Config("t", "e", "p", "k", Path(":memory:"), None, 60, 60, 120, 600, "INFO")


class FakeBot:
    closed = False

    def __init__(self, config):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        FakeBot.closed = True

    async def start(self, token):
        await asyncio.Event().wait()  # connected until stopped


async def test_stop_signal_closes_the_bot(monkeypatch):
    # Docker stops a container with SIGTERM, which its first process ignores unless it handles it.
    monkeypatch.setattr(entry, "ClashHeroBot", FakeBot)
    FakeBot.closed = False
    unhandled = []
    previous = signal.signal(signal.SIGTERM, lambda *_: unhandled.append(True))  # never kill pytest
    try:
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(entry.run(CONFIG), 2)  # returns instead of raising
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert FakeBot.closed and not unhandled


async def test_close_stops_loops_before_closing_the_database(monkeypatch):
    bot = ClashHeroBot(CONFIG)
    order = []
    monkeypatch.setattr(bot.collector, "stop", lambda: order.append("collector"))

    async def discord_close(self):  # unloads the cogs (cancelling their loops), then disconnects
        order.append("cogs and Discord")

    async def db_close():
        order.append("database")

    monkeypatch.setattr(commands.AutoShardedBot, "close", discord_close)
    monkeypatch.setattr(bot.db, "close", db_close)
    await bot.close()
    assert order == ["collector", "cogs and Discord", "database"]


# ------------------------------------------------------------------ what it was about to post


class Stopping(ClashHeroBot):
    """The real bot with the log cog, without Discord: a log post takes ``takes`` seconds."""

    takes = 0.0

    def __init__(self):
        super().__init__(CONFIG)
        self.sent = []

    async def send(self, _bot, clan_tag, log_type, embed, **kwargs):
        await asyncio.sleep(self.takes)
        self.sent.append((clan_tag, log_type))

    def donation(self, clan_tag):
        self.dispatch("clash_donations", ev.DonationsChanged(clan_tag, "Clan", "#P", "Alice", 10, 0))


@pytest.fixture
async def bot(monkeypatch):
    async def disconnect(self):
        pass

    bot = Stopping()
    bot.loop = asyncio.get_running_loop()  # set while signing in to Discord
    await bot.db.connect()
    for clan_tag, log_type in (("#A", "donations"), ("#B", "donations"), ("#A", "clan_achievements")):
        await bot.db.set_clan_log(1, clan_tag, log_type, 55)
    monkeypatch.setattr(logs, "send_clan_log", bot.send)
    monkeypatch.setattr(discord.AutoShardedClient, "close", disconnect)
    await bot.add_cog(logs.Logs(bot))
    await asyncio.sleep(0)
    return bot


async def test_the_last_minutes_posts_go_out_when_the_bot_stops(bot):
    """Donations, upgrades, super troops and Clan Games are collected for a minute. They're stored as
    seen by then, so nothing would post them after the restart."""
    bot.donation("#A")
    bot.donation("#B")
    await asyncio.sleep(0)
    await bot.close()
    assert sorted(bot.sent) == [("#A", "donations"), ("#B", "donations")]


async def test_posts_on_their_way_arrive_when_the_bot_stops(bot):
    bot.takes = 0.05
    bot.dispatch("clash_clan_change", ev.ClanAttributeChanged("#A", "Clan", "level", 9, 10))
    await bot.close()
    assert bot.sent == [("#A", "clan_achievements")]


async def test_collected_posts_on_their_way_arrive_when_the_bot_stops(bot):
    bot.takes = 0.05
    bot.donation("#A")
    await asyncio.sleep(0)
    bot.get_cog("Logs").flush_batches.restart()  # the minute is over
    await asyncio.sleep(0.02)
    bot.donation("#B")
    await bot.close()
    assert bot.sent == [("#A", "donations"), ("#B", "donations")]


async def test_stopping_doesnt_wait_long_for_discord(bot, quick_clock):
    """Docker kills the bot when it hasn't stopped after 10 seconds."""
    bot.takes = 3600
    bot.donation("#A")
    bot.dispatch("clash_clan_change", ev.ClanAttributeChanged("#A", "Clan", "level", 9, 10))
    began = quick_clock()
    await bot.close()
    assert quick_clock() - began < 8


async def test_the_database_stays_open_until_the_jobs_have_ended(bot):
    """A job that's cut off while it sends still notes that its post is due again."""
    noted = []

    class Job(commands.Cog):
        async def cog_load(self):
            self.job.start()

        async def cog_unload(self):
            self.job.cancel()

        @tasks.loop(minutes=1)
        async def job(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                for _ in range(5):
                    await bot.db.execute("DELETE FROM reminder_sent")
                noted.append(True)
                raise

    await bot.add_cog(Job())
    await asyncio.sleep(0.01)
    await bot.close()
    assert noted
