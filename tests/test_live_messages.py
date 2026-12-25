"""The live messages in their channels: posted, kept up to date and taken down again, and every answer says
what really happened. (How they look: test_live.py.)"""

import asyncio
import itertools
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero import events as ev
from clashhero.cogs import legends as legends_cog
from clashhero.cogs import live as live_cog
from clashhero.cogs.autoroles import Autoroles
from clashhero.cogs.legends import BOARD_KIND, Legends
from clashhero.cogs.live import OUR_KINDS, Live
from clashhero.cogs.setup import Setup
from clashhero.repos import overview
from clashhero.services import outbox
from clashhero.services.collector import Collector
from clashhero.utils.resolve import ResolveError

WAR_LOG, GENERAL = 100, 200  # channels
ALPHA, BRAVO = "#2PP", "#2QQ"  # clans


def answer(status, code=0, **headers):
    """What Discord answers instead of doing what it was asked."""
    kind = {403: discord.Forbidden, 404: discord.NotFound, 503: discord.DiscordServerError}
    return kind.get(status, discord.HTTPException)(
        NS(status=status, reason="No", headers=headers), {"code": code, "message": "No"}
    )


REFUSED, GONE, TROUBLE = answer(403), answer(404), answer(503)


class Room:
    """A channel of a pretend Discord. ``messages``: what stands in it, by id. ``answers``: what it
    answers instead when it's asked to "send", "edit" or "delete", after ``takes`` seconds."""

    ids = itertools.count(1000)
    guild = NS(me=NS(id=99))

    def __init__(self, room_id):
        self.id, self.mention = room_id, f"<#{room_id}>"
        self.messages, self.edits, self.answers, self.takes = {}, [], {}, 0
        self.rights = discord.Permissions.all()

    async def ask(self, what):
        await asyncio.sleep(self.takes)
        if what in self.answers:
            raise self.answers[what]

    async def send(self, *, embeds, view=None, nonce=None):
        await self.ask("send")
        message = NS(id=next(self.ids))
        self.messages[message.id] = embeds[0]
        return message

    def get_partial_message(self, message_id):
        return NS(edit=partial(self.edit, message_id), delete=partial(self.delete, message_id))

    async def edit(self, message_id, *, embeds, view=None):
        await self.ask("edit")
        if message_id not in self.messages:
            raise GONE
        self.messages[message_id] = embeds[0]
        self.edits.append(message_id)

    async def delete(self, message_id):
        await self.ask("delete")
        if self.messages.pop(message_id, None) is None:
            raise GONE

    def permissions_for(self, who):
        return self.rights


class Game:
    """What the live messages ask the collector. ``read``: what it has read since the bot started, or since
    the API came back."""

    def __init__(self):
        self.read, self.in_maintenance = {"clans", "players", "wars"}, False
        self.maintenance_since = None

    def fresh_for(self, *loops):
        return not self.in_maintenance and self.read.issuperset(loops)


class Bot:
    """The bot in a server with these rooms. It has no way to ask the game itself."""

    def __init__(self, db, *rooms):
        self.db, self.coc, self.rooms = db, None, {room.id: room for room in rooms}
        self.user, self.collector = NS(id=99), Game()
        self.get_cog = {"Autoroles": Autoroles(self)}.get

    async def wait_until_ready(self):
        pass

    def get_channel(self, room_id):
        return self.rooms.get(room_id)

    async def fetch_channel(self, room_id):
        raise GONE


async def use(cog, command, room, *args, **options):
    """What somebody reads who uses a command in ``room``. Discord waits three seconds for a sign that an
    answer is coming, and the answer itself comes when everything is done."""
    asked, answers = asyncio.get_running_loop().time(), []
    response = NS(deferred=False, is_done=lambda: response.deferred or bool(answers))

    def in_time():
        assert not response.is_done() and asyncio.get_running_loop().time() - asked < 3

    async def defer(*, ephemeral):
        in_time()
        response.deferred = ephemeral

    async def send_message(*, ephemeral, **answer):
        in_time()
        answers.append(answer)

    async def send(*, ephemeral=False, **answer):
        assert response.deferred
        answers.append(answer)

    response.defer, response.send_message = defer, send_message
    interaction = NS(client=cog.bot, guild_id=1, user=NS(id=1))
    interaction.guild = NS(id=1, me=room.guild.me, members=[])
    interaction.channel, interaction.channel_id = room, room.id
    interaction.permissions = interaction.app_permissions = discord.Permissions.all()
    interaction.response, interaction.followup = response, NS(send=send)
    await command.callback(cog, interaction, *args, **options)
    [answered] = answers
    return answered


async def answer_to(*args, **options):
    """The text of a one-line answer to a command (see ``use``)."""
    return (await use(*args, **options))["embed"].description


@pytest.fixture
def now(quick_clock, monkeypatch):
    """The time the bot sees. It runs on with everything that waits: ``await asyncio.sleep(600)``."""
    began, noon = quick_clock(), datetime(2026, 12, 10, 12, tzinfo=UTC)

    def clock():
        return noon + timedelta(seconds=quick_clock() - began)

    monkeypatch.setattr(outbox, "_now", clock)
    return clock


# ------------------------------------------------------------------ keeping one up to date


def board(text, at=None):
    return discord.Embed(title="Current war", description=text, timestamp=at)


@pytest.fixture
async def live(db, now):
    """``await live("text")``: the bot redraws a live message, showing ``text`` and the time."""
    room = Room(WAR_LOG)
    bot = Bot(db, room)
    await db.upsert_live_message(1, "war_embed", "#C", WAR_LOG)

    async def redraw(text, **kw):
        [row] = await db.live_messages("war_embed")
        return await outbox.update_live_message(bot, row, embeds=[board(text, now())], **kw)

    redraw.room, redraw.bot = room, bot
    return redraw


async def test_a_live_message_with_nothing_new_is_left_alone(live):
    first = await live("3 stars")
    for _ in range(4):  # every two minutes
        await asyncio.sleep(120)
        assert await live("3 stars") == first
    assert live.room.edits == []


async def test_what_is_new_is_shown_at_once(live):
    message = await live("3 stars")
    await asyncio.sleep(120)
    assert await live("6 stars") == message
    assert live.room.messages[message].description == "6 stars"


async def test_the_time_of_a_live_message_is_never_much_older_than_ten_minutes(live, now):
    message = await live("3 stars")
    for _ in range(5):
        await asyncio.sleep(120)
        await live("3 stars")
    assert live.room.edits == [message]
    assert live.room.messages[message].timestamp > now() - timedelta(minutes=1)


async def test_the_live_legend_leaderboard_is_left_alone_too(db, now, monkeypatch):
    monkeypatch.setattr(legends_cog, "_now", now)
    room = Room(WAR_LOG)
    legends = legends_cog.Legends(Bot(db, room))
    await db.upsert_live_message(1, legends_cog.BOARD_KIND, "", WAR_LOG)
    for _ in range(5):  # 0 to 8 minutes after it was posted
        await legends.board_loop.coro(legends)
        await asyncio.sleep(120)
    assert len(room.messages) == 1 and room.edits == []
    await legends.board_loop.coro(legends)
    assert len(room.edits) == 1


async def test_a_live_message_somebody_deleted_is_back_after_ten_minutes(live):
    deleted = await live("3 stars")
    live.room.messages.clear()
    for _ in range(5):
        await asyncio.sleep(120)
        await live("3 stars")
    [message] = live.room.messages
    assert message != deleted


async def test_a_live_message_somebody_asks_for_is_always_updated(live):
    message = await live("3 stars")
    await live("3 stars", again=True)
    assert live.room.edits == [message]


async def test_a_live_message_that_couldnt_be_updated_is_tried_again_at_the_next_round(live):
    """What it shows by now isn't known: the edit may have arrived, though the answer didn't."""
    message = await live("3 stars")
    live.room.answers = {"edit": TROUBLE}
    assert await live("6 stars") is None
    live.room.answers = {}
    await live("3 stars")
    assert live.room.edits == [message]


async def test_a_first_post_discord_refused_isnt_called_posted(live):
    live.room.answers = {"send": REFUSED}
    assert await live("3 stars") is None and live.room.messages == {}


@pytest.mark.parametrize("status", [400, 429])
async def test_too_many_edits_of_an_old_message_hold_nothing_up(live, quick_clock, status):
    """Discord's error 30046: the next round is soon enough."""
    message = await live("3 stars")
    live.room.answers = {"edit": answer(status, 30046, **{"Retry-After": "60"})}
    began = quick_clock()
    assert await live("6 stars") is None
    assert quick_clock() - began < 1
    live.room.answers = {}
    assert await live("6 stars") == message


async def test_a_live_message_stopped_while_its_edit_is_on_the_way_stays_away(live, db):
    """Its entry goes first, then the message: the edit finds none, and mustn't post a new one."""
    message = await live("3 stars")
    [row] = await db.live_messages("war_embed")
    await db.delete_live_message(1, "war_embed", "#C")
    await live.room.delete(message)
    assert await outbox.update_live_message(live.bot, row, embeds=[board("6 stars")]) is None
    assert live.room.messages == {}


async def test_a_live_message_that_moved_meanwhile_keeps_its_new_place(live, db):
    """The round began while it was in a channel that's deleted by now."""
    await live("3 stars")
    [row] = await db.live_messages("war_embed")
    await db.upsert_live_message(1, "war_embed", "#C", GENERAL, 7)
    live.bot.rooms.clear()
    await outbox.update_live_message(live.bot, row, embeds=[board("6 stars")])
    [row] = await db.live_messages("war_embed")
    assert (row["channel_id"], row["message_id"]) == (GENERAL, 7)


async def test_a_live_message_that_moves_while_its_old_channel_is_looked_for_goes_on(live, db):
    """Discord takes its time to say that the channel is gone, and /live war is used meanwhile."""

    async def slowly(_):
        await db.upsert_live_message(1, "war_embed", "#C", GENERAL, 7)
        raise GONE

    live.bot.rooms.clear()
    live.bot.fetch_channel = slowly
    assert await live("3 stars") is None
    [row] = await db.live_messages("war_embed")
    assert (row["channel_id"], row["message_id"]) == (GENERAL, 7)


@pytest.mark.parametrize("moved_to", [None, GENERAL])
async def test_a_live_message_stopped_or_moved_while_it_is_posted_doesnt_stay(live, db, moved_to):
    """Discord takes its time with the post, and /live remove or /live war is used meanwhile."""
    send = live.room.send

    async def slowly(**post):
        await db.delete_live_message(1, "war_embed", "#C")
        if moved_to:
            await db.upsert_live_message(1, "war_embed", "#C", moved_to, 7)
        return await send(**post)

    live.room.send = slowly
    assert await live("3 stars") is None and live.room.messages == {}
    assert [r["message_id"] for r in await db.live_messages("war_embed")] == ([7] if moved_to else [])


# ------------------------------------------------------------------ taking one down


def shown_in(channel, message):
    return {"channel_id": channel, "message_id": message}


async def test_taking_live_messages_down_names_the_channels_where_one_stays(db, now):
    war_log, general = Room(WAR_LOG), Room(GENERAL)
    war_log.messages, general.messages = {1: board("war"), 2: board("CWL")}, {3: board("last seen")}
    general.answers = {"delete": REFUSED}
    rows = [shown_in(WAR_LOG, 1), shown_in(WAR_LOG, 2), shown_in(GENERAL, 3)]
    assert await outbox.take_down(Bot(db, war_log, general), rows) == [GENERAL]
    assert war_log.messages == {} and list(general.messages) == [3]


async def test_a_message_that_is_gone_already_counts_as_taken_down(db, now):
    deleted, never_posted = shown_in(WAR_LOG, 1), shown_in(WAR_LOG, None)
    no_such_channel = shown_in(GENERAL, 2)
    bot = Bot(db, Room(WAR_LOG))
    assert await outbox.take_down(bot, [deleted, never_posted, no_such_channel]) == []


async def test_a_message_discord_cant_delete_now_is_tried_again_for_a_moment(db, quick_clock, now):
    room = Room(WAR_LOG)
    room.messages, room.answers = {1: board("war")}, {"delete": TROUBLE}

    async def back_soon():
        await asyncio.sleep(1)
        room.answers = {}

    soon = asyncio.create_task(back_soon())
    assert await outbox.take_down(Bot(db, room), [shown_in(WAR_LOG, 1)]) == [] and room.messages == {}
    await soon
    room.messages, room.answers = {1: board("war")}, {"delete": TROUBLE}
    began = quick_clock()
    assert await outbox.take_down(Bot(db, room), [shown_in(WAR_LOG, 1)]) == [WAR_LOG]
    assert quick_clock() - began < 15  # somebody waits for the answer


# ------------------------------------------------------------------ the commands


async def clan(db, tag, name, **settings):
    """A clan of server 1, with what its leader set in the game."""
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, level, member_count, updated_at) "
        "VALUES (?, ?, 'https://badge/x.png', 10, 48, 'x')",
        (tag, name),
    )
    await db.add_guild_clan(1, tag)
    await set_in_game(db, tag, **settings)


async def set_in_game(db, tag, **settings):
    await db.save_snapshot(f"clan:{tag}", {"settings": {"public_war_log": True, **settings}}, "x")


@pytest.fixture
def war_log():
    return Room(WAR_LOG)


@pytest.fixture
def general():
    return Room(GENERAL)


@pytest.fixture
async def cog(db, now, war_log, general):
    await clan(db, ALPHA, "Alpha", description="War every Tuesday")
    return Live(Bot(db, war_log, general))


COMMANDS = {
    "war_embed": Live.live_war,
    "cwl_embed": Live.live_cwl,
    "clan_games": Live.live_games,
    "last_seen": Live.live_last_seen,
    "clan_embed": Live.live_clan,
}
each_kind = pytest.mark.parametrize("kind", OUR_KINDS)
NOT_TAKEN = "⚠️ Discord didn't take the message just now. I keep trying, so it shows up there by itself."
STAYED = (
    f"⚠️ I couldn't delete the old message in <#{WAR_LOG}>. Please delete it yourself: it isn't updated any "
    "more."
)


def picked(kind):
    """What /live remove gets for a kind that somebody picks from its list."""
    return next(c for c in live_cog.KIND_CHOICES if c.value == kind)


async def test_the_answer_says_that_a_live_message_keeps_itself_up_to_date(cog, war_log):
    text = "✅ Live **Current war** for **Alpha** (#2PP) is {} in <#100> and keeps itself up to date."
    assert await answer_to(cog, Live.live_war, war_log, ALPHA) == text.format("posted")
    [message] = war_log.messages
    assert await answer_to(cog, Live.live_war, war_log, ALPHA) == text.format("updated")
    assert war_log.edits == [message]
    war_log.messages.clear()  # somebody deleted it
    assert await answer_to(cog, Live.live_war, war_log, ALPHA) == text.format("posted")


@each_kind
async def test_a_live_message_discord_refuses_isnt_called_posted_and_comes_later(cog, war_log, kind):
    war_log.answers = {"send": REFUSED}
    set_up, warning = (await answer_to(cog, COMMANDS[kind], war_log, ALPHA)).split("\n")
    assert set_up.endswith(f" for **Alpha** ({ALPHA}) is set up for <#{WAR_LOG}>.") and warning == NOT_TAKEN
    war_log.answers = {}
    await cog.games_loop.coro(cog)  # within ten minutes
    assert len(war_log.messages) == 1


async def half_an_hour(cog):
    """What the bot does by itself in that time while nothing happens in the clan."""
    for _ in range(3):
        await asyncio.sleep(600)
        await cog.games_loop.coro(cog)
    await cog.slow_loop.coro(cog)


@each_kind
async def test_an_update_discord_didnt_take_comes_later(cog, war_log, kind):
    await use(cog, COMMANDS[kind], war_log, ALPHA)
    [message] = war_log.messages
    war_log.answers = {"edit": TROUBLE}
    assert (await answer_to(cog, COMMANDS[kind], war_log, ALPHA)).split("\n")[1:] == [NOT_TAKEN]
    war_log.answers = {}
    await half_an_hour(cog)
    assert message in war_log.edits


@each_kind
async def test_a_deleted_message_discord_doesnt_take_again_comes_later(cog, war_log, kind):
    await use(cog, COMMANDS[kind], war_log, ALPHA)
    war_log.messages.clear()  # somebody deleted it
    war_log.answers = {"send": TROUBLE}
    assert (await answer_to(cog, COMMANDS[kind], war_log, ALPHA)).split("\n")[1:] == [NOT_TAKEN]
    [(_, [line])] = await lists(cog, war_log)
    assert line.endswith(f" → <#{WAR_LOG}> · not posted yet, I keep trying")  # no link to what's gone
    war_log.answers = {}
    await cog.games_loop.coro(cog)  # within ten minutes
    assert len(war_log.messages) == 1


async def test_a_live_message_that_moves_leaves_nothing_behind(cog, war_log, general):
    await use(cog, Live.live_war, war_log, ALPHA)
    text = await answer_to(cog, Live.live_war, war_log, ALPHA, general)
    assert text.endswith(f" is posted in <#{GENERAL}> and keeps itself up to date.")
    assert war_log.messages == {} and len(general.messages) == 1


async def test_a_live_message_that_moves_says_that_the_old_one_stayed(cog, war_log, general):
    await use(cog, Live.live_war, war_log, ALPHA)
    war_log.answers = {"delete": REFUSED}
    assert (await answer_to(cog, Live.live_war, war_log, ALPHA, general)).split("\n")[1:] == [STAYED]


@pytest.fixture(params=["war_embed", BOARD_KIND])
def set_up(request, cog, war_log):
    """``await set_up(room)``: the lines somebody reads who sets a live message up in ``room``. One of a clan,
    and the whole server's. ``await set_up.stop()`` stops it."""
    ours, legends = request.param != BOARD_KIND, Legends(cog.bot)

    async def lines(room):
        if ours:
            return (await answer_to(cog, Live.live_war, war_log, ALPHA, room)).split("\n")
        return (await answer_to(legends, Legends.board_setchannel, war_log, room)).split("\n")

    lines.stop = partial(answer_to, legends, Legends.board_disable, war_log)
    if ours:
        lines.stop = partial(answer_to, cog, Live.live_remove, war_log, picked("war_embed"), ALPHA)
    lines.which = (1, request.param, ALPHA if ours else "")
    lines.what = f"Live **Current war** for **Alpha** ({ALPHA})" if ours else "The live legend leaderboard"
    return lines


MEANWHILE = "somebody stopped or moved it meanwhile. See `/live list`."


@pytest.mark.parametrize("moved_to", [None, GENERAL])
async def test_a_live_message_stopped_or_moved_meanwhile_isnt_promised(set_up, war_log, db, moved_to):
    """Discord takes its time with the post, and somebody else uses /live remove or /live war."""
    send = war_log.send

    async def slowly(**post):
        await db.delete_live_message(*set_up.which)
        if moved_to:
            await db.upsert_live_message(*set_up.which, moved_to, 7)
        return await send(**post)

    war_log.send = slowly
    assert await set_up(war_log) == [f"❌ {set_up.what} isn't set up in <#{WAR_LOG}>: {MEANWHILE}"]
    assert war_log.messages == {}


@pytest.mark.parametrize("moved_to", [None, 300])
async def test_a_live_message_stopped_or_moved_while_the_old_one_is_deleted(
    set_up, war_log, general, db, moved_to
):
    """The old message can't be deleted either, and that's still said."""
    await set_up(war_log)
    delete, war_log.answers = war_log.delete, {"delete": REFUSED}

    async def slowly(message_id):
        await db.delete_live_message(*set_up.which)
        if moved_to:
            await db.upsert_live_message(*set_up.which, moved_to, 7)
        await delete(message_id)

    war_log.delete = slowly
    assert await set_up(general) == [
        f"❌ {set_up.what} isn't set up in <#{GENERAL}>: {MEANWHILE}",
        STAYED,
    ]
    assert general.messages == {}


@pytest.mark.parametrize("moved", [False, True])
async def test_a_live_message_stopped_or_moved_right_after_its_post_is_gone(
    set_up, war_log, general, db, monkeypatch, moved
):
    """Its id is noted a moment later, and somebody else comes in between."""
    read, others = db.live_message, []

    async def slowly(*which):
        row = await read(*which)
        if war_log.messages and not others:
            others.append(asyncio.create_task(set_up(general) if moved else set_up.stop()))
            await asyncio.sleep(1)
        return row

    monkeypatch.setattr(db, "live_message", slowly)
    await set_up(war_log)
    await others[0]
    assert war_log.messages == {} and len(general.messages) == moved
    assert [r["message_id"] for r in await db.live_messages(set_up.which[1])] == list(general.messages)


async def test_a_live_message_where_the_bot_cant_look_isnt_promised(set_up, cog, war_log, db):
    """In a private thread it isn't in, say. It gives up at once."""
    cog.bot.rooms.clear()
    assert await set_up(war_log) == [
        f"❌ {set_up.what} isn't set up in <#{WAR_LOG}>.",
        f"⚠️ Nothing arrives in <#{WAR_LOG}>: deleted, or hidden from me.",
    ]
    assert await db.live_messages(set_up.which[1]) == []


async def test_a_stopped_live_message_is_gone(cog, war_log, db):
    await use(cog, Live.live_last_seen, war_log, ALPHA)
    war_log.takes = 5  # seconds: Discord is slow today
    assert await answer_to(cog, Live.live_remove, war_log, picked("last_seen"), ALPHA) == (
        "✅ Stopped **Last seen / activity** for **Alpha** (#2PP) and removed its message in <#100>."
    )
    assert war_log.messages == {} and await db.live_messages("last_seen") == []


async def test_a_stopped_live_message_that_stays_is_named(cog, war_log, db):
    await use(cog, Live.live_last_seen, war_log, ALPHA)
    war_log.answers = {"delete": REFUSED}
    assert (await answer_to(cog, Live.live_remove, war_log, picked("last_seen"), ALPHA)).split("\n") == [
        f"✅ Stopped **Last seen / activity** for **Alpha** ({ALPHA}).",
        STAYED,
    ]
    assert await db.live_messages("last_seen") == []


async def test_a_live_message_that_never_arrived_has_nothing_to_remove(cog, war_log):
    war_log.answers = {"send": REFUSED}
    await use(cog, Live.live_war, war_log, ALPHA)
    text = await answer_to(cog, Live.live_remove, war_log, picked("war_embed"), ALPHA)
    assert text == f"✅ Stopped **Current war** for **Alpha** ({ALPHA})."


async def test_the_live_legend_leaderboard_can_be_stopped_with_the_others(cog, war_log, db):
    """What stands in /live list can be stopped with /live remove. It isn't any clan's: none is asked for."""
    await clan(db, BRAVO, "Bravo")
    await db.upsert_live_message(1, BOARD_KIND, "", WAR_LOG)
    await Legends(cog.bot).board_loop.coro(Legends(cog.bot))
    assert len(war_log.messages) == 1
    remove = partial(answer_to, cog, Live.live_remove, war_log, picked(BOARD_KIND))
    assert await remove() == (
        f"✅ Stopped **Legend leaderboard** for this server and removed its message in <#{WAR_LOG}>."
    )
    assert war_log.messages == {} and await db.live_messages(BOARD_KIND) == []
    with pytest.raises(ResolveError, match=r"There's no live \*\*Legend leaderboard\*\* for this server\."):
        await remove()


# ------------------------------------------------------------------ /live list


async def lists(cog, room):
    """/live list: (heading, lines) of each block."""
    embeds = (await use(cog, Live.live_list, room))["embeds"]
    return [(e.author.name or e.title, e.description.split("\n")) for e in embeds]


async def test_the_list_has_a_block_for_each_clan(cog, war_log, general, db):
    await clan(db, BRAVO, "Bravo")
    for tag, kind, channel, message in (
        ("", BOARD_KIND, GENERAL, 1),
        (BRAVO, "war_embed", WAR_LOG, 2),
        (ALPHA, "last_seen", GENERAL, 3),
        (ALPHA, "clan_games", GENERAL, 4),
        (ALPHA, "cwl_embed", WAR_LOG, 5),
        (ALPHA, "war_embed", WAR_LOG, 6),
        (ALPHA, "clan_embed", GENERAL, 7),
    ):
        await db.upsert_live_message(1, kind, tag, channel, message)

    def line(icon, name, channel, message):
        return f"{icon} [{name}](https://discord.com/channels/1/{channel}/{message}) → <#{channel}>"

    assert await lists(cog, war_log) == [
        (
            f"Alpha ({ALPHA})",
            [
                line("🏰", "Clan overview", GENERAL, 7),
                line("⚔️", "Current war", WAR_LOG, 6),
                line("🏆", "CWL round", WAR_LOG, 5),
                line("🎯", "Clan Games", GENERAL, 4),
                line("⏱️", "Last seen / activity", GENERAL, 3),
            ],
        ),
        (f"Bravo ({BRAVO})", [line("⚔️", "Current war", WAR_LOG, 2)]),
        ("Whole server", [line("🏅", "Legend leaderboard", GENERAL, 1)]),
    ]


async def test_the_list_links_a_clan_and_shows_its_badge(cog, war_log):
    await use(cog, Live.live_war, war_log, ALPHA)
    [block] = (await use(cog, Live.live_list, war_log))["embeds"]
    assert block.author.icon_url == "https://badge/x.png" and block.author.url.endswith("2PP")


async def test_the_list_says_what_isnt_posted_yet(cog, war_log):
    war_log.answers = {"send": REFUSED}
    await use(cog, Live.live_war, war_log, ALPHA)
    [(_, lines)] = await lists(cog, war_log)
    assert lines == [f"⚔️ Current war → <#{WAR_LOG}> · not posted yet, I keep trying"]


async def test_a_closed_channel_is_named_under_its_clan(cog, war_log, general, db):
    await clan(db, BRAVO, "Bravo")
    await use(cog, Live.live_war, war_log, ALPHA)
    await use(cog, Live.live_war, general, BRAVO)
    general.rights = discord.Permissions(view_channel=True, embed_links=True)
    (_, alpha), (_, bravo) = await lists(cog, war_log)
    assert len(alpha) == 1
    assert bravo[1:] == [f"⚠️ Nothing arrives in <#{GENERAL}>: I need Send Messages."]


async def test_an_empty_list_says_how_to_begin(cog, war_log):
    assert await lists(cog, war_log) == [("Live messages", ["None yet. Try `/live war`."])]


async def test_the_list_says_once_that_the_api_is_down(cog, war_log, db):
    await clan(db, BRAVO, "Bravo")
    for tag in (ALPHA, BRAVO):
        await use(cog, Live.live_war, war_log, tag)
    cog.bot.collector.in_maintenance = True
    [(_, [notice]), (alpha, _), (bravo, _)] = await lists(cog, war_log)
    assert notice.startswith("🛠️ Clash of Clans API maintenance") and alpha.startswith("Alpha")
    assert bravo.startswith("Bravo")


# ------------------------------------------------------------------ what a clan's leader changes in the game


def change(tag, name="description"):
    return ev.ClanSettingsChanged(tag, "Alpha", [(name, None, None)])


async def test_the_clan_message_follows_the_clans_description(cog, war_log, db):
    await use(cog, Live.live_clan, war_log, ALPHA)
    [message] = war_log.messages
    assert war_log.messages[message].description == "War every Tuesday"
    await set_in_game(db, ALPHA, description="TH17+ only")
    await cog.on_clash_clan_settings(change(ALPHA))
    assert war_log.messages[message].description == "TH17+ only"


async def test_a_change_redraws_no_other_clans_message(cog, war_log, db):
    await clan(db, BRAVO, "Bravo", description="Everybody")
    await use(cog, Live.live_clan, war_log, BRAVO)
    await set_in_game(db, BRAVO, description="Nobody")
    await cog.on_clash_clan_settings(change(ALPHA))
    assert [e.description for e in war_log.messages.values()] == ["Everybody"]


async def test_a_clan_message_made_during_maintenance_has_its_description(cog, war_log):
    """It's what the bot read last: nobody has to ask the game for it."""
    cog.bot.collector.in_maintenance = True
    await use(cog, Live.live_clan, war_log, ALPHA)
    [message] = war_log.messages.values()
    assert message.description == "War every Tuesday" and "maintenance" in message.author.name


async def test_a_clan_message_from_the_version_before_has_the_description_of_today(cog, war_log, db):
    await db.upsert_live_message(1, "clan_embed", ALPHA, WAR_LOG, 5, {"description": "Of last year"})
    war_log.messages[5] = board("Of last year")
    await cog.slow_loop.coro(cog)
    assert war_log.messages[5].description == "War every Tuesday"


# ------------------------------------------------------------------ wars and rounds


async def war(db, state="inWar", *, type_="random", round_=None, began=None, stars=5, **columns):
    """A war of Alpha, by default on its battle day; a CWL round when it has a number."""
    began = began or datetime(2026, 12, 9, 20, tzinfo=UTC)
    columns |= {"war_type": type_, "state": state, "clan_stars": stars, "opponent_name": "Rivals"}
    columns |= {"clan_tag": ALPHA, "opponent_tag": f"#{began:%d%H%M}", "team_size": 5}
    columns |= {"preparation_start": began.isoformat(), "end_time": (began + timedelta(hours=47)).isoformat()}
    if round_:
        columns |= {"war_type": "cwl", "cwl_season": "2026-12", "cwl_round": round_, "cwl_round_count": 7}
    names = ", ".join(columns)
    marks = ", ".join("?" * len(columns))
    await db.execute(f"INSERT INTO wars ({names}) VALUES ({marks})", tuple(columns.values()))
    return columns


async def shown(cog, room, kind):
    """Alpha's live message of a kind, just asked for."""
    await use(cog, COMMANDS[kind], room, ALPHA)
    [row] = await cog.db.live_messages(kind)
    return room.messages[row["message_id"]]


async def test_what_comes_after_a_cwl_round(cog, war_log, db, monkeypatch):
    first = datetime(2026, 12, 2, 8, tzinfo=UTC)

    async def footers(at):
        monkeypatch.setattr(live_cog, "utcnow", lambda: at)
        return [(await shown(cog, war_log, kind)).footer.text for kind in ("war_embed", "cwl_embed")]

    await war(db, "warEnded", round_=1, began=first)
    assert await footers(first + timedelta(days=2)) == ["Shows the next round by itself"] * 2
    for n in range(2, 8):
        await war(db, "warEnded", round_=n, began=first + timedelta(days=n - 1))
    after = ["Shows the next war by itself", "Shows the next CWL by itself"]
    assert await footers(first + timedelta(days=8)) == after


async def test_the_cwl_message_isnt_called_a_war_message(cog, war_log, db):
    """The clan is in a war, but in no CWL."""
    await war(db)
    message = await shown(cog, war_log, "cwl_embed")
    assert message.title == "Not in CWL" and message.footer.text == "Live"
    assert (await shown(cog, war_log, "war_embed")).title == "War vs Rivals"


@pytest.mark.parametrize("kind", ["war_embed", "cwl_embed"])
async def test_between_wars_a_message_goes_on(cog, war_log, kind):
    """No war update comes for days. Its time stays true, and one that somebody deleted is back."""
    await use(cog, COMMANDS[kind], war_log, ALPHA)
    [message] = war_log.messages
    for _ in range(2):
        await half_an_hour(cog)
    assert war_log.edits == [message] * 2
    war_log.messages.clear()
    await half_an_hour(cog)
    assert len(war_log.messages) == 1


async def test_a_war_the_game_doesnt_show_any_more_keeps_its_time(cog, war_log, db, monkeypatch):
    """Its message is drawn again every half hour, but the score is from the last look at the war."""
    await war(db)
    [stored] = await db.fetchall("SELECT * FROM wars")
    seen_at = datetime(2026, 12, 10, 9, tzinfo=UTC)
    with monkeypatch.context() as then:
        then.setattr(live_cog, "utcnow", lambda: seen_at)
        await cog.on_clash_war_update(ev.WarUpdated(ALPHA, dict(stored)))
    assert (await shown(cog, war_log, "war_embed")).timestamp == seen_at
    [message] = war_log.messages
    war_log.edits.clear()
    await half_an_hour(cog)
    assert war_log.edits == [message] and war_log.messages[message].timestamp == seen_at


async def test_the_end_of_a_cwl_isnt_missed_when_a_war_starts_at_the_same_moment(cog, war_log, db):
    """Both are news of the same look at the game, one right after the other, and the CWL message hears of
    its own only once."""
    last = await war(db, round_=7, began=datetime(2026, 12, 8, 8, tzinfo=UTC))
    message = await shown(cog, war_log, "cwl_embed")
    assert "Battle day" in message.description
    new = await war(db, "preparation", began=datetime(2026, 12, 10, 11, tzinfo=UTC))
    await cog.on_clash_war_update(ev.WarUpdated(ALPHA, new))
    await db.execute("UPDATE wars SET state = 'warEnded', result = 'win' WHERE cwl_round = 7")
    await cog.on_clash_war_update(ev.WarUpdated(ALPHA, {**last, "state": "warEnded"}))
    [message] = war_log.messages.values()
    assert "**Victory**" in message.description


async def test_rounds_read_after_an_outage_are_shown_too(cog, war_log, db):
    """The bot was off over the end of a CWL. It stores the rounds it missed, but they're no news."""
    fifth = datetime(2026, 12, 6, 8, tzinfo=UTC)
    await war(db, "warEnded", round_=5, began=fifth)
    assert (await shown(cog, war_log, "cwl_embed")).title == "CWL round 5 vs Rivals"
    await war(db, "warEnded", round_=7, began=fifth + timedelta(days=2))
    await half_an_hour(cog)
    [message] = war_log.messages.values()
    assert message.title == "CWL round 7 vs Rivals"


# ------------------------------------------------------------------ a private war log

HIDDEN = (
    "The clan's war log is private, so its wars can't be seen. Its leader can make it public in the clan's "
    "settings in the game."
)


async def test_a_war_message_for_a_private_war_log_says_so_at_once(cog, war_log, db):
    await set_in_game(db, ALPHA, public_war_log=False)
    text = await answer_to(cog, Live.live_war, war_log, ALPHA)
    [message] = war_log.messages.values()
    assert text.split("\n")[1:] == [f"⚠️ {HIDDEN}"]
    assert message.title == "Can't see this clan's wars" and message.description == HIDDEN


@pytest.mark.parametrize(
    ("state", "warning"),
    [("inWar", "so this may be out of date."), ("warEnded", "so newer wars can't be seen.")],
)
async def test_a_war_log_made_private_later_is_named_until_its_public_again(cog, war_log, db, state, warning):
    """No war update ever comes for a private war log."""
    await war(db, state)
    await use(cog, Live.live_war, war_log, ALPHA)
    [message] = war_log.messages
    for public in (False, True):
        await set_in_game(db, ALPHA, public_war_log=public)
        await cog.on_clash_clan_settings(change(ALPHA, "public_war_log"))
        last_line = war_log.messages[message].description.split("\n")[-1]
        assert (last_line == f"⚠️ The clan's war log is private now, {warning}") is not public


async def test_a_cwl_that_goes_on_isnt_called_hidden(cog, war_log, db, monkeypatch):
    """The game shows CWL rounds of a clan with a private war log too, but none of its other wars."""
    await set_in_game(db, ALPHA, public_war_log=False)
    began = datetime(2026, 12, 9, 20, tzinfo=UTC)
    await war(db, "warEnded", round_=6, began=began - timedelta(hours=24))
    await war(db, round_=7, began=began)
    monkeypatch.setattr(live_cog, "utcnow", lambda: began + timedelta(hours=30))
    text = await answer_to(cog, Live.live_war, war_log, ALPHA)
    assert "\n" not in text
    for kind in ("war_embed", "cwl_embed"):
        assert "private" not in (await shown(cog, war_log, kind)).description
    await db.execute("UPDATE wars SET state = 'warEnded'")
    monkeypatch.setattr(live_cog, "utcnow", lambda: began + timedelta(hours=50))
    assert "newer wars can't be seen" in (await shown(cog, war_log, "war_embed")).description
    assert "private" not in (await shown(cog, war_log, "cwl_embed")).description


# ------------------------------------------------------------------ after the bot or the API was away


@each_kind
def test_every_kind_waits_for_what_the_collector_really_reads(kind):
    assert set(live_cog.KIND_LOOPS[kind]) <= set(Collector.FRESH_LOOPS)


@pytest.fixture
async def seen(cog, war_log, db):
    """``seen()``: what the last seen message says of Alice."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, last_seen, updated_at) "
        "VALUES ('#A', 'Alice', 16, ?, ?, 'x')",
        (ALPHA, (datetime.now(UTC) - timedelta(hours=10)).isoformat()),
    )
    await use(cog, Live.live_last_seen, war_log, ALPHA)
    [message] = war_log.messages
    return lambda: war_log.messages[message]


async def read_everything(cog):
    """The collector is through with all clans and players: Alice is online."""
    await cog.db.execute("UPDATE players SET last_seen = ?", (datetime.now(UTC).isoformat(),))
    cog.bot.collector.read = {"clans", "players", "wars"}


async def test_after_a_start_nothing_old_is_shown_as_if_it_were_new(cog, seen, quick_clock):
    cog.bot.collector.read = set()
    before = seen()
    round_ = asyncio.create_task(cog.slow_loop.coro(cog))
    await asyncio.sleep(120)
    cog.bot.collector.read = {"clans"}  # the players are still being read
    await asyncio.sleep(120)
    assert seen() is before  # its time says how old it is
    await read_everything(cog)
    began = quick_clock()
    await round_
    assert "10h" in before.description and "0m" in seen().description and quick_clock() - began < 30


async def test_the_maintenance_notice_stays_until_everything_was_read_again(cog, seen):
    game = cog.bot.collector
    game.in_maintenance, game.read = True, set()
    now = datetime.now(UTC)
    await cog.on_clash_maintenance(ev.MaintenanceChanged(True, now))
    assert "maintenance" in seen().author.name  # at once
    game.in_maintenance = False
    over = asyncio.create_task(cog.on_clash_maintenance(ev.MaintenanceChanged(False, now)))
    await asyncio.sleep(120)
    assert "maintenance" in seen().author.name
    await read_everything(cog)
    await over
    assert seen().author.name == "Alpha" and "0m" in seen().description


@pytest.mark.parametrize("kind", ["war_embed", "cwl_embed"])
async def test_the_notice_goes_when_the_maintenance_ended_while_the_bot_was_off(cog, war_log, kind):
    """The clan isn't in a war, so no war update comes. Nothing old is shown without the notice either."""
    game = cog.bot.collector
    game.in_maintenance = True
    await use(cog, COMMANDS[kind], war_log, ALPHA)
    [message] = war_log.messages
    outbox._loops.clear()  # a restart: what the messages show isn't known any more
    game.in_maintenance, game.read = False, set()
    started = asyncio.create_task(cog.slow_loop.coro(cog))
    await asyncio.sleep(60)
    assert "maintenance" in war_log.messages[message].author.name
    game.read = {"clans", "players", "wars"}
    await started
    assert war_log.messages[message].author.name == "Alpha"


@pytest.mark.parametrize("told", [True, False])
async def test_during_maintenance_the_messages_say_so_at_once(cog, seen, quick_clock, told):
    """Also when it begins before everything was read after a start, or the start was in the middle of it."""
    cog.bot.collector.in_maintenance, cog.bot.collector.read = True, set()
    began = quick_clock()
    if told:
        await cog.on_clash_maintenance(ev.MaintenanceChanged(True, datetime.now(UTC)))
    else:
        await cog.slow_loop.coro(cog)
    assert "maintenance" in seen().author.name and quick_clock() - began < 1


async def test_a_live_message_doesnt_stand_still_when_something_cant_be_read_at_all(cog, seen, quick_clock):
    cog.bot.collector.read = {"clans"}
    await asyncio.sleep(600)  # so that it's edited in any case
    before, began = seen(), quick_clock()
    await cog.slow_loop.coro(cog)
    assert seen() is not before and 300 < quick_clock() - began < 1000


async def test_the_messages_discord_didnt_take_wait_at_the_same_time(cog, war_log, db, quick_clock):
    """The wars can't be read at all, and the next round of the Clan Games mustn't be late for that."""
    war_log.answers = {"send": REFUSED}
    for tag, name in ((ALPHA, None), (BRAVO, "Bravo"), ("#2YY", "Charlie")):
        if name:
            await clan(db, tag, name)
        await use(cog, Live.live_war, war_log, tag)
    war_log.answers, cog.bot.collector.read = {}, {"clans", "players"}
    began = quick_clock()
    round_ = asyncio.create_task(cog.games_loop.coro(cog))
    await asyncio.sleep(300)
    assert war_log.messages == {}  # what's stored is from before
    await round_
    assert len(war_log.messages) == 3 and quick_clock() - began < 1000


async def test_a_new_setting_doesnt_bring_an_old_war_along(cog, war_log, db):
    """Both changed while the bot was off, and the clans are read before the wars."""
    await war(db)
    message = await shown(cog, war_log, "war_embed")
    cog.bot.collector.read = {"clans"}
    news = asyncio.create_task(cog.on_clash_clan_settings(change(ALPHA)))
    await asyncio.sleep(60)
    assert list(war_log.messages.values()) == [message]
    await db.execute("UPDATE wars SET state = 'warEnded', result = 'win'")
    await read_everything(cog)
    await news
    [message] = war_log.messages.values()
    assert "**Victory**" in message.description


# ------------------------------------------------------------------ a clan leaves the server


async def unlink(cog, room, tag=ALPHA):
    return await answer_to(Setup(cog.bot), Setup.setup_remove, room, tag)


async def test_the_live_messages_of_an_unlinked_clan_are_deleted(cog, war_log, general, db):
    await clan(db, BRAVO, "Bravo")
    for command, room in ((Live.live_war, war_log), (Live.live_cwl, war_log), (Live.live_clan, general)):
        await use(cog, command, room, ALPHA)
    await use(cog, Live.live_war, general, BRAVO)
    await db.set_clan_log(1, ALPHA, "donations", GENERAL)
    general.takes = 5  # seconds: Discord is slow today
    assert await unlink(cog, war_log) == (
        f"✅ Unlinked **Alpha** `{ALPHA}`. Its logs have stopped. Its live messages are deleted."
    )
    assert war_log.messages == {} and len(general.messages) == 1  # Bravo's
    assert [r["scope"] for r in await db.live_messages("war_embed")] == [BRAVO]


async def test_an_unlinked_clans_live_message_that_stays_is_named(cog, war_log, general):
    await use(cog, Live.live_war, war_log, ALPHA)
    await use(cog, Live.live_clan, general, ALPHA)
    war_log.answers = {"delete": REFUSED}
    assert (await unlink(cog, war_log)).split("\n") == [
        f"✅ Unlinked **Alpha** `{ALPHA}`. Its live messages have stopped.",
        STAYED,
    ]
    assert general.messages == {}


async def test_unlinking_a_clan_takes_a_message_along_that_is_just_being_posted(
    cog, war_log, db, monkeypatch
):
    """It arrives between the look at what the clan has and the moment when that's gone."""
    look = overview.set_up

    async def slowly(*server):
        there = await look(*server)
        await asyncio.sleep(10)
        return there

    monkeypatch.setattr(overview, "set_up", slowly)
    war_log.takes = 5
    posting = asyncio.create_task(use(cog, Live.live_war, war_log, ALPHA))
    await asyncio.sleep(1)
    await unlink(cog, war_log)
    await posting
    assert war_log.messages == {} and await db.live_messages("war_embed") == []


async def test_unlinking_a_clan_with_one_live_message(cog, war_log):
    await use(cog, Live.live_war, war_log, ALPHA)
    assert await unlink(cog, war_log) == f"✅ Unlinked **Alpha** `{ALPHA}`. Its live message is deleted."


# ------------------------------------------------------------------ the live legend leaderboard


@pytest.fixture
def legends(cog):
    return Legends(cog.bot)


async def test_the_legend_leaderboard_set_up_again_in_its_channel_stays_one_message(legends, war_log):
    text = f"✅ The live legend leaderboard is {{}} in <#{WAR_LOG}> and keeps itself up to date."
    set_up = partial(answer_to, legends, Legends.board_setchannel, war_log)
    assert await set_up(war_log) == text.format("posted")
    [message] = war_log.messages
    assert await set_up(war_log) == text.format("updated")
    assert list(war_log.messages) == [message]


async def test_the_legend_leaderboard_says_so_when_discord_refuses_it(legends, war_log):
    war_log.answers = {"send": REFUSED}
    assert (await answer_to(legends, Legends.board_setchannel, war_log, war_log)).split("\n") == [
        f"✅ The live legend leaderboard is set up for <#{WAR_LOG}>.",
        NOT_TAKEN,
    ]


async def test_the_legend_leaderboard_that_moves_says_that_the_old_one_stayed(legends, war_log, general):
    await use(legends, Legends.board_setchannel, war_log, war_log)
    war_log.answers = {"delete": REFUSED}
    answered = await answer_to(legends, Legends.board_setchannel, war_log, general)
    assert answered.split("\n")[1:] == [STAYED]


async def test_the_legend_leaderboard_is_gone_once_its_disabled(legends, war_log, db):
    await use(legends, Legends.board_setchannel, war_log, war_log)
    war_log.takes = 5  # seconds: Discord is slow today
    assert await answer_to(legends, Legends.board_disable, war_log) == (
        f"✅ Stopped the live legend leaderboard and removed its message in <#{WAR_LOG}>."
    )
    assert war_log.messages == {} and await db.live_messages(BOARD_KIND) == []


async def test_the_disabled_legend_leaderboard_that_stays_is_named(legends, war_log):
    await use(legends, Legends.board_setchannel, war_log, war_log)
    war_log.answers = {"delete": REFUSED}
    assert (await answer_to(legends, Legends.board_disable, war_log)).split("\n") == [
        "✅ Stopped the live legend leaderboard.",
        STAYED,
    ]


async def test_disabling_the_legend_leaderboard_where_none_is(legends, war_log):
    with pytest.raises(ResolveError, match="There's no live legend leaderboard here"):
        await use(legends, Legends.board_disable, war_log)


async def test_the_legend_leaderboard_somebody_asks_for_is_drawn_again(legends, war_log):
    await use(legends, Legends.board_setchannel, war_log, war_log)
    [message] = war_log.messages
    await use(legends, Legends.board_post, war_log)
    assert war_log.edits == [message]
