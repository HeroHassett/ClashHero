"""Channels that take no posts any more: deleted, or closed to the bot after a log, a reminder or a board
was set up there. Every list that names where the bot posts says so, and why."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import PostChannel
from test_roster_flows import FakeBot, FakeInteraction

from clashhero.cogs import _base
from clashhero.cogs import _base_views as base_views
from clashhero.cogs import legends as legends_cog
from clashhero.cogs.autoboards import Autoboards
from clashhero.cogs.live import Live
from clashhero.cogs.logs import Logs
from clashhero.cogs.reminders import Reminders
from clashhero.cogs.rosters import Rosters
from clashhero.cogs.setup import Setup
from clashhero.repos import autoboards, cwl_bases, legends, reminders, rosters
from clashhero.utils.resolve import ResolveError

CLAN = "#2PP"
FINE, CLOSED, DELETED, ARCHIVED = CHANNELS = (10, 11, 12, 13)
SILENT = discord.Permissions(view_channel=True, embed_links=True)  # Send Messages was taken away
PLAIN = discord.Permissions(view_channel=True, send_messages=True)  # text only


class Channel(PostChannel):
    guild = NS(me=object())


class Thread(discord.Thread):
    """An archived thread: the bot forgets it, and it still takes posts."""

    def __init__(self, cid, perms):
        self.id, self.guild, self.perms, self.locked = cid, Channel.guild, perms, False

    def permissions_for(self, who):
        return self.perms


class Bot(FakeBot):
    """Knows its channels; Discord also knows the archived thread, and has never heard of others."""

    async def fetch_channel(self, channel_id):
        if channel_id == ARCHIVED:
            return Thread(ARCHIVED, discord.Permissions.all())
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Channel")


@pytest.fixture
def bot(db, monkeypatch):
    async def is_manager(interaction, *capabilities):
        return True

    monkeypatch.setattr(legends_cog, "has_permission", is_manager)
    return Bot(db, [Channel(FINE), Channel(CLOSED, SILENT)])


async def log(db, channel):
    kinds = dict(zip(CHANNELS, ("war_state", "donations", "join_leave", "role_change"), strict=True))
    await db.set_clan_log(1, CLAN, kinds[channel], channel)


async def server_log(db, channel):
    kinds = dict(zip(CHANNELS, ("welcome", "maintenance", "flag_alert", "roster_change"), strict=True))
    await db.set_server_log(1, kinds[channel], channel)


async def live_message(db, channel):
    kinds = dict(zip(CHANNELS, ("war_embed", "cwl_embed", "clan_games", "last_seen"), strict=True))
    await db.upsert_live_message(1, kinds[channel], CLAN, channel)


async def reminder(db, channel):
    await reminders.create_reminder(db, 1, "clan_war", [CLAN], 3600, "Attack!", channel, False, 7)


async def board(db, channel):
    daily = autoboards.Schedule("daily", 18, 0)
    await autoboards.create_board(db, 1, "donations", None, channel, daily, 7, datetime.now(UTC))


async def alert(db, channel, **options):
    await legends.add_subscription(
        db, guild_id=1, user_id=7, player_tag="#2QQ", channel_id=channel, created_by=7, **options
    )


async def auto_ping(db, channel):
    ahead = "2099-01-01T00:00:00+00:00"
    roster = await rosters.create_roster(db, 1, CLAN, f"CWL {channel}", start_time=ahead)
    await rosters.set_autoping(db, roster, start_hours=2, channel_id=channel)


LISTS = {
    "/logs list": (Logs, Logs.logs_list, log),
    "/logs list, server": (Logs, Logs.logs_list, server_log),
    "/setup list": (Setup, Setup.setup_list, log),
    "/setup list, live": (Setup, Setup.setup_list, live_message),
    "/setup list, server": (Setup, Setup.setup_list, server_log),
    "/live list": (Live, Live.live_list, live_message),
    "/reminders list": (Reminders, Reminders.list_, reminder),
    "/autoboard list": (Autoboards, Autoboards.list_, board),
    "/track list": (legends_cog.Legends, legends_cog.Legends.track_list, alert),
    "/roster list": (Rosters, Rosters.list_, auto_ping),
}


async def warnings(bot, name):
    """The lines with a warning in what the list answers."""
    cog, command, _ = LISTS[name]
    it = FakeInteraction(bot)
    await command.callback(cog(bot), it)
    sent = it.response.last("send") or it.followup.sent[-1][1]  # one that may take long defers first
    lines = [line for e in sent["embeds"] for line in (e.description or "").splitlines()]
    return [line for line in lines if line.startswith("⚠️")]


@pytest.mark.parametrize("name", LISTS)
async def test_a_list_says_where_nothing_arrives_and_why(db, bot, name):
    await db.add_guild_clan(1, CLAN)
    set_up = LISTS[name][2]
    await set_up(db, FINE)
    await set_up(db, ARCHIVED)
    assert await warnings(bot, name) == []
    await set_up(db, CLOSED)
    await set_up(db, DELETED)
    what = "No auto-ping" if name == "/roster list" else "Nothing"
    assert sorted(await warnings(bot, name)) == [
        f"⚠️ {what} arrives in <#{CLOSED}>: I need Send Messages.",
        f"⚠️ {what} arrives in <#{DELETED}>: deleted, or hidden from me.",
    ]


@pytest.mark.parametrize("name", LISTS)
async def test_channels_closed_for_the_same_reason_share_a_line(db, bot, name):
    await db.add_guild_clan(1, CLAN)
    bot.channels[FINE].perms = SILENT  # the whole category was closed
    for channel in (FINE, CLOSED, DELETED):
        await LISTS[name][2](db, channel)
    shared, alone = sorted(await warnings(bot, name), key=len, reverse=True)
    what = "No auto-ping" if name == "/roster list" else "Nothing"
    both = f"<#{FINE}>, <#{CLOSED}>", f"<#{CLOSED}>, <#{FINE}>"
    assert shared in [f"⚠️ {what} arrives in {channels}: I need Send Messages." for channels in both]
    assert alone == f"⚠️ {what} arrives in <#{DELETED}>: deleted, or hidden from me."


async def test_a_line_names_only_so_many_channels():
    closed = dict.fromkeys(range(100, 125), "deleted, or hidden from me")
    [line] = _base.closed_lines(closed)
    assert line.startswith("⚠️ Nothing arrives in <#100>, <#101>, ")
    assert line.endswith(", <#111> and 13 more: deleted, or hidden from me.")
    [line] = _base.closed_lines(closed, range(112))
    assert line.endswith(", <#111>: deleted, or hidden from me.")


async def test_the_base_settings_say_it_until_another_channel_is_picked(db, bot, monkeypatch):
    await db.add_guild_clan(1, CLAN)
    settings = replace(cwl_bases.CwlBaseSettings(), channel_id=CLOSED, only_three_starred=True, swap_every=0)
    await cwl_bases.save_settings(db, 1, CLAN, settings, by=7)
    it = FakeInteraction(bot)
    await base_views.SettingsView.show(it, bot, 1, CLAN)
    sent = it.response.last("send")
    lines = sent["embed"].description.splitlines()
    (channel,) = [i for i, line in enumerate(lines) if f"Channel: <#{CLOSED}>" in line]
    assert lines[channel + 1] == f"⚠️ Nothing arrives in <#{CLOSED}>: I need Send Messages."
    # The other warning stays in its place, below its switch.
    (switch,) = [i for i, line in enumerate(lines) if "Only if 3-starred: **on**" in line]
    assert "has no effect" in lines[switch + 1]
    await sent["view"]._set(it, "channel_id", FINE)
    now = it.original_edits[-1]["embeds"][-1].description
    assert f"Channel: <#{FINE}>" in now and "Nothing arrives" not in now


async def test_reminders_and_roster_pings_need_no_embeds(db, bot):
    await db.add_guild_clan(1, CLAN)
    bot.channels[FINE].perms = PLAIN
    for set_up in (reminder, auto_ping, log):
        await set_up(db, FINE)
    assert await warnings(bot, "/reminders list") == await warnings(bot, "/roster list") == []
    assert await warnings(bot, "/logs list") == [f"⚠️ Nothing arrives in <#{FINE}>: I need Embed Links."]


async def test_only_the_permission_that_was_taken_away_is_named(bot):
    # discord.py takes the others away with it: Embed Links with Send Messages, all with View Channel.
    bot.channels[CLOSED].perms = discord.Permissions(view_channel=True)
    bot.channels[FINE].perms = discord.Permissions.none()
    assert await _base.closed_channels(bot, [CLOSED, FINE]) == {
        CLOSED: "I need Send Messages",
        FINE: "I need View Channel",
    }


@pytest.mark.parametrize(
    ("perms", "missing"),
    [
        (discord.Permissions(view_channel=True, embed_links=True, send_messages=True), True),
        (discord.Permissions(view_channel=True, embed_links=True, send_messages_in_threads=True), False),
    ],
)
async def test_a_thread_has_its_own_permission_to_write(db, bot, perms, missing):
    thread = bot.channels[ARCHIVED] = Thread(ARCHIVED, perms)
    asked = NS(guild=thread.guild, user=None)
    closed = await _base.closed_channels(bot, [ARCHIVED])
    if missing:
        assert closed == {ARCHIVED: "I need Send Messages in Threads"}
        with pytest.raises(ResolveError, match="Send Messages in Threads"):
            _base.check_can_post(asked, thread)
    else:
        assert closed == {}
        _base.check_can_post(asked, thread)


@pytest.mark.parametrize("name", ["/track list", "/setup list"])
async def test_discord_is_asked_once_about_a_channel(db, bot, name):
    """Not once for each kind of post there: battles and a reminder with a picture, or logs and reminders
    in plain text. Discord takes 50 requests a second from a bot, and a list can name 100 channels."""
    await db.add_guild_clan(1, CLAN)
    await alert(db, DELETED, reminder=True)
    await log(db, DELETED)
    await reminder(db, DELETED)
    asked, answer = [], bot.fetch_channel

    async def fetch_channel(channel_id):
        asked.append(channel_id)
        return await answer(channel_id)

    bot.fetch_channel = fetch_channel
    assert await warnings(bot, name) == [f"⚠️ Nothing arrives in <#{DELETED}>: deleted, or hidden from me."]
    assert asked == [DELETED]


async def test_a_list_doesnt_wait_long_for_discord(bot, monkeypatch):
    monkeypatch.setattr(_base, "ASK_TIMEOUT", 0.01, raising=False)
    broken_off = []

    async def no_answer(channel_id):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            broken_off.append(channel_id)
            raise

    bot.fetch_channel = no_answer
    closed = await asyncio.wait_for(_base.closed_channels(bot, [DELETED, CLOSED]), 1)
    assert list(closed) == [CLOSED]  # what isn't known isn't marked
    # Broken off during a global rate limit, a request would leave discord.py holding back all others.
    assert broken_off == []


@pytest.mark.parametrize("trouble", [discord.DiscordServerError(NS(status=503, reason="x"), "x"), OSError()])
async def test_discords_own_trouble_marks_nothing(bot, trouble):
    async def fails(channel_id):
        raise trouble

    bot.fetch_channel = fails
    assert await _base.closed_channels(bot, [DELETED]) == {}


async def test_a_locked_thread_only_takes_posts_from_those_who_may_manage_it(bot):
    perms = discord.Permissions(view_channel=True, embed_links=True, send_messages_in_threads=True)
    thread = bot.channels[ARCHIVED] = Thread(ARCHIVED, perms)
    thread.locked = True
    assert await _base.closed_channels(bot, [ARCHIVED]) == {ARCHIVED: "I need Manage Threads"}
    perms.manage_threads = True
    assert await _base.closed_channels(bot, [ARCHIVED]) == {}
