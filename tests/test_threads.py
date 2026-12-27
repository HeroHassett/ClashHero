"""Threads: whatever the bot posts can go to a thread instead of a channel. Discord archives a thread after
some quiet days. The bot no longer knows it then, and nothing in it can be edited until it's open again,
which a new message does by itself."""

import asyncio
from datetime import UTC, datetime, timedelta

import discord
import pytest
from test_push_flows import Bot, Channel, Thread
from test_roster_flows import FakeGuild, FakeInteraction, make

from clashhero.cogs import _cwl_base_rounds as cwl_rounds
from clashhero.cogs import _roster_views as roster_views
from clashhero.cogs import autoboards as autoboards_cog
from clashhero.cogs import bases as bases_cog
from clashhero.cogs import logs as logs_cog
from clashhero.cogs import rosters as rosters_cog
from clashhero.cogs.setup import Setup
from clashhero.repos import autoboards, bases, rosters
from clashhero.services import outbox
from clashhero.utils.resolve import ResolveError, resolve_clan

CLAN = "#2PP"
THREAD = 300


class Quiet(Thread):
    """A thread the bot posts in, and how it falls asleep."""

    def archive(self, *, locked=False):
        self.archived, self.locked = True, locked

    def last(self):
        """What the newest message shows now."""
        message = list(self.messages.values())[-1]
        return message.edits[-1] if message.edits else self.sent[-1][1]


def quiet_thread(cid, name, *, archived=False, parent_id=100):
    thread = Quiet(cid)
    thread.name, thread._type, thread.archived = name, discord.ChannelType.public_thread, archived
    thread.parent_id = parent_id
    return thread


class World(Bot):
    """The bot in a server with one thread. ``asked``: how often it had to ask Discord about a channel."""

    asked = 0

    async def fetch_channel(self, channel_id):
        self.asked += 1
        return await super().fetch_channel(channel_id)


@pytest.fixture
def thread():
    return Quiet(THREAD)


@pytest.fixture
def bot(db, thread):
    return World(db, [thread])


# ------------------------------------------------------------------ live messages


def standings(text):
    return discord.Embed(title="Current war", description=text, timestamp=datetime.now(UTC))


@pytest.fixture
async def live(bot, quick_clock, monkeypatch):
    """``await live("text")``: the bot redraws the live message in the thread, which shows ``text``."""
    began, noon = quick_clock(), datetime(2026, 12, 10, 12, tzinfo=UTC)
    monkeypatch.setattr(outbox, "_now", lambda: noon + timedelta(seconds=quick_clock() - began))
    await bot.db.upsert_live_message(1, "war_embed", CLAN, THREAD)

    async def redraw(text, **kw):
        [row] = await bot.db.live_messages("war_embed")
        return await outbox.update_live_message(bot, row, embeds=[standings(text)], **kw)

    return redraw


async def test_a_live_message_goes_on_in_an_archived_thread(live, thread):
    message = await live("3 stars")
    thread.archive()
    assert await live("6 stars") == message
    assert (thread.opened, len(thread.sent)) == (1, 1)
    assert thread.last()["embeds"][0].description == "6 stars"


async def test_a_thread_isnt_opened_again_only_for_the_time(live, thread, bot):
    """Or a live message would keep its thread among the active ones for good. Discord isn't asked about
    it in every round either."""
    message = await live("3 stars")
    thread.archive()
    for _ in range(15):  # half an hour
        await asyncio.sleep(120)
        assert await live("3 stars") == message
    assert thread.archived and thread.messages[message].edits == [] and bot.asked <= 3
    assert await live("3 stars", again=True) == message  # somebody asked for it
    assert thread.opened == 1 and len(thread.messages[message].edits) == 1


async def test_a_live_message_in_a_locked_thread_waits_for_the_thread(live, thread, db):
    """Only those who may manage threads can open it: that's no reason to forget the message."""
    message = await live("3 stars")
    thread.archive(locked=True)
    assert await live("6 stars") is None
    [row] = await db.live_messages("war_embed")
    assert row["message_id"] == message
    thread.locked = False
    assert await live("6 stars") == message and len(thread.sent) == 1


async def test_a_live_message_in_a_hidden_thread_waits_for_it(live, thread, db):
    """Somebody may take the bot out of a private thread, or its rights in the channel, only for a while."""
    message = await live("3 stars")
    thread.archive()
    thread.hidden = True
    assert await live("6 stars") is None
    [row] = await db.live_messages("war_embed")
    assert row["message_id"] == message
    thread.hidden = False
    assert await live("6 stars") == message and len(thread.sent) == 1


async def test_a_live_message_in_a_thread_thats_gone_is_dropped(live, bot, db):
    await live("3 stars")
    bot.channels.clear()
    assert await live("6 stars") is None
    assert await db.live_messages("war_embed") == []


# ------------------------------------------------------------------ boards and logs


async def board(db, *schedule):
    row = await autoboards.create_board(
        db, 1, "trophies", [CLAN], THREAD, autoboards.Schedule(*schedule), 9, datetime.now(UTC)
    )
    return await autoboards.get_board(db, 1, row)


async def test_a_live_board_goes_on_in_an_archived_thread(bot, thread, db):
    boards, row = autoboards_cog.Autoboards(bot), await board(db, "live", None, None, None, 30)
    now = datetime.now(UTC)
    assert await boards.deliver(row, discord.Embed(description="one"), now) == "ok"
    thread.archive()
    row = await autoboards.get_board(db, 1, row["id"])
    assert await boards.deliver(row, discord.Embed(description="two"), now) == "ok"
    assert len(thread.sent) == 1 and thread.last()["embed"].description == "two"


async def test_a_live_board_opens_no_thread_for_nothing(bot, thread, db):
    """As a live message: nobody could close its thread otherwise."""
    boards, row = autoboards_cog.Autoboards(bot), await board(db, "live", None, None, None, 10)
    now = datetime.now(UTC)
    await boards.deliver(row, standings("one"), now)
    thread.archive()
    row = await autoboards.get_board(db, 1, row["id"])
    for _ in range(3):
        assert await boards.deliver(row, standings("one"), now) == "ok"
    assert thread.archived and thread.opened == 0
    assert await boards.deliver(row, standings("two"), now) == "ok"
    assert thread.opened == 1 and thread.last()["embed"].description == "two"
    thread.archive()
    assert await boards.deliver(row, standings("two"), now) == "ok" and thread.opened == 1


async def test_somebody_who_asks_for_a_live_board_gets_it(bot, thread, db, monkeypatch):
    boards, row = autoboards_cog.Autoboards(bot), await board(db, "live", None, None, None, 10)
    await boards.deliver(row, standings("one"), datetime.now(UTC))
    thread.archive()

    async def the_same(*args, **kw):
        return standings("one")

    monkeypatch.setattr(boards, "build_embed", the_same)
    await boards.post_now.callback(boards, FakeInteraction(bot), str(row["id"]))
    assert thread.opened == 1 and len(thread.sent) == 1


async def test_a_live_board_in_a_locked_thread_isnt_removed(bot, thread, db):
    boards, row = autoboards_cog.Autoboards(bot), await board(db, "live", None, None, None, 30)
    now = datetime.now(UTC)
    await boards.deliver(row, discord.Embed(description="one"), now)
    thread.archive(locked=True)
    row = await autoboards.get_board(db, 1, row["id"])
    assert await boards.deliver(row, discord.Embed(description="two"), now) == "failed"
    assert await autoboards.get_board(db, 1, row["id"]) is not None and len(thread.sent) == 1


async def test_a_post_in_an_archived_thread_can_be_edited(bot, thread):
    """The footer of a board that stopped, final standings, and a log that learns where somebody went."""
    post = await thread.send(embed=discord.Embed(description="before"))
    thread.archive()
    await outbox.edit_post(
        bot, THREAD, thread.get_partial_message(post.id), discord.Embed(description="after")
    )
    assert thread.last()["embed"].description == "after" and thread.opened == 1
    await outbox.edit_post(
        bot, THREAD, thread.get_partial_message(post.id), discord.Embed(description="later")
    )
    assert thread.opened == 1  # it's open


async def test_the_final_standings_reach_an_archived_thread(bot, thread, db, monkeypatch):
    boards, row = autoboards_cog.Autoboards(bot), await board(db, "season_end")
    post = await thread.send(embed=discord.Embed(description="wars are still on"))
    await autoboards.set_message_id(db, row["id"], post.id)

    async def final(*args, **kw):
        return discord.Embed(description="final")

    async def waits(*args):
        return False

    monkeypatch.setattr(boards, "build_embed", final)
    monkeypatch.setattr(boards, "_waits", waits)
    thread.archive()
    row = await autoboards.get_board(db, 1, row["id"])
    await boards.complete_post(row, datetime.now(UTC))
    assert thread.last()["embed"].description == "final"


async def test_a_log_in_an_archived_thread_learns_where_somebody_went(bot, thread):
    logs = logs_cog.Logs(bot)
    post = await thread.send(embed=discord.Embed(description="Alice left"))
    thread.archive()
    await logs._update(
        {"channel_id": THREAD}, thread.get_partial_message(post.id), discord.Embed(description="B")
    )
    assert thread.last()["embed"].description == "B"


# ------------------------------------------------------------------ rosters


@pytest.fixture
async def roster(db, bot, thread):
    """A roster posted in the thread, which is archived since."""
    rid = await make(db)
    await roster_views.post_roster(bot, await rosters.get_roster(db, rid), thread)
    thread.archive()
    return rid


async def test_a_roster_post_goes_on_in_an_archived_thread(db, bot, thread, roster):
    await rosters.update_roster(db, roster, name="Lineup")
    assert await roster_views.refresh_post(bot, roster, only_if_changed=True)
    assert thread.last()["embed"].title == "Lineup" and thread.opened == 1


async def test_a_thread_isnt_opened_for_a_roster_that_didnt_change(bot, thread, roster):
    assert not await roster_views.refresh_post(bot, roster, only_if_changed=True)
    assert thread.archived and bot.asked == 0


async def test_a_roster_post_in_a_locked_thread_isnt_forgotten(db, bot, thread, roster):
    thread.locked = True
    await rosters.update_roster(db, roster, name="Lineup")
    assert not await roster_views.refresh_post(bot, roster, only_if_changed=True)
    assert (await rosters.get_roster(db, roster))["message_id"]
    thread.locked = False
    assert await roster_views.refresh_post(bot, roster, only_if_changed=True)


@pytest.mark.parametrize("gone", ["thread", "post"])
async def test_a_roster_post_thats_gone_is_forgotten(db, bot, thread, roster, gone):
    if gone == "thread":
        bot.channels.clear()
    else:
        for message in thread.messages.values():
            message.deleted = True
    assert not await roster_views.refresh_post(bot, roster)
    assert (await rosters.get_roster(db, roster))["message_id"] is None


async def test_the_buttons_go_from_the_post_of_a_deleted_roster(bot, thread, roster):
    assert await roster_views.delete_roster(bot, FakeGuild(), roster) == "CWL"
    assert thread.last()["view"] is None and "deleted" in str(thread.last()["embed"].to_dict()).lower()


async def test_a_roster_posted_again_leaves_no_old_buttons_in_the_thread(db, bot, thread, roster):
    bot.channels[100] = Channel(100)
    [old] = thread.messages.values()
    await roster_views.post_roster(bot, await rosters.get_roster(db, roster), bot.channels[100])
    assert old.deleted and thread.archived  # deleting doesn't open it


@pytest.mark.parametrize(("locked", "gone"), [(False, False), (True, False), (False, True)])
async def test_the_answer_says_whether_the_earlier_roster_post_is_gone(db, bot, thread, roster, locked, gone):
    """In a locked thread that is archived, only those who may manage threads can delete it. Somebody may
    have done that already."""
    bot.channels[100], thread.locked = Channel(100), locked
    [old] = thread.messages.values()
    old.deleted = gone
    text = await rosters_cog._post(bot, await rosters.get_roster(db, roster), bot.channels[100])
    stays = (
        "⚠️ I couldn't delete the old message in <#300>. Please delete it yourself: it isn't updated any more."
    )
    assert (stays in text, "The earlier post was removed." in text) == (locked, not locked)


# ------------------------------------------------------------------ bases


async def test_a_base_post_goes_on_in_an_archived_thread(db, bot, thread):
    base_id = await bases.add_base(db, 1, "Ring", 16, added_by=7)
    await bases.set_voting(db, 1, False)
    await bases_cog.post_base(bot, await bases.get_base(db, base_id), thread)
    thread.archive()
    await bases.update_base(db, base_id, name="Moat")
    await bases_cog.refresh_post(bot, base_id)
    assert "Moat" in thread.last()["embed"].title


async def test_the_panel_of_a_cwl_round_goes_on_in_an_archived_thread(db, bot, thread, monkeypatch):
    post = await thread.send(embed=discord.Embed(description="before"))
    await db.execute(
        "INSERT INTO cwl_base_rounds (id, guild_id, clan_tag, season_id, round_no, panel_channel_id, "
        "panel_message_id) VALUES (1, 1, ?, '2027-01', 1, ?, ?)",
        (CLAN, THREAD, post.id),
    )

    async def panel(*args):
        return discord.Embed(description="after"), None

    monkeypatch.setattr(cwl_rounds, "_panel", panel)
    thread.archive()
    await cwl_rounds.refresh_panel(bot, 1)
    assert thread.last()["embed"].description == "after"


# ------------------------------------------------------------------ the default clan


ALPHA, BRAVO = "#2QQ", "#2LL"


async def test_a_thread_has_the_default_clan_of_its_channel(db, bot, thread):
    """Unless it has one of its own."""
    for tag in (ALPHA, BRAVO):
        await db.add_guild_clan(1, tag)
    thread.parent_id = 100
    asked = FakeInteraction(bot, channel=thread)
    with pytest.raises(ResolveError, match="Pick a clan"):
        await resolve_clan(asked, None)
    await db.set_channel_clan(100, 1, ALPHA)
    assert await resolve_clan(asked, None) == ALPHA
    await db.set_channel_clan(THREAD, 1, BRAVO)
    assert await resolve_clan(asked, None) == BRAVO
    assert await resolve_clan(asked, ALPHA) == ALPHA


@pytest.mark.parametrize("own", [BRAVO, None])
async def test_clearing_a_threads_clan_names_the_one_that_counts_now(db, bot, thread, own):
    thread.parent_id = 100
    await db.set_channel_clan(THREAD, 1, own)
    cog, asked = Setup(bot), FakeInteraction(bot, channel=thread)
    await cog.setup_channel.callback(cog, asked)
    assert asked.response.last("send")["embed"].description == "✅ Cleared the default clan for <#300>."
    await db.set_channel_clan(100, 1, ALPHA)
    await cog.setup_channel.callback(cog, asked)
    assert asked.response.last("send")["embed"].description == (
        f"✅ Cleared the default clan for <#300>. Commands there use the one of <#100> now: `{ALPHA}`."
    )
