"""The live messages in their channels. (How they look: test_live.py.)"""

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
from clashhero.cogs.legends import Legends
from clashhero.cogs.live import Live
from clashhero.services import outbox

WAR_LOG, GENERAL = 100, 200  # channels
ALPHA = "#2PP"  # a clan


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
    """What the live messages ask the collector."""

    def __init__(self):
        self.in_maintenance, self.maintenance_since = False, None


class Bot:
    """The bot in a server with these rooms. It has no way to ask the game itself."""

    def __init__(self, db, *rooms):
        self.db, self.coc, self.rooms = db, None, {room.id: room for room in rooms}
        self.user, self.collector = NS(id=99), Game()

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


async def clan(db, tag, name):
    """A clan of server 1."""
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, level, member_count, updated_at) "
        "VALUES (?, ?, 'https://badge/x.png', 10, 48, 'x')",
        (tag, name),
    )
    await db.add_guild_clan(1, tag)


@pytest.fixture
def war_log():
    return Room(WAR_LOG)


@pytest.fixture
def general():
    return Room(GENERAL)


@pytest.fixture
async def cog(db, now, war_log, general):
    await clan(db, ALPHA, "Alpha")
    return Live(Bot(db, war_log, general))


COMMANDS = {
    "war_embed": Live.live_war,
    "cwl_embed": Live.live_cwl,
    "clan_games": Live.live_games,
    "last_seen": Live.live_last_seen,
    "clan_embed": Live.live_clan,
}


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


async def test_the_end_of_a_cwl_isnt_missed_when_a_war_starts_at_the_same_moment(cog, war_log, db):
    """Both are news of the same look at the game, one right after the other. Nothing tells the CWL message
    again."""
    last = await war(db, round_=7, began=datetime(2026, 12, 8, 8, tzinfo=UTC))
    message = await shown(cog, war_log, "cwl_embed")
    assert "Battle day" in message.description
    new = await war(db, "preparation", began=datetime(2026, 12, 10, 11, tzinfo=UTC))
    await cog.on_clash_war_update(ev.WarUpdated(ALPHA, new))
    await db.execute("UPDATE wars SET state = 'warEnded', result = 'win' WHERE cwl_round = 7")
    await cog.on_clash_war_update(ev.WarUpdated(ALPHA, {**last, "state": "warEnded"}))
    [message] = war_log.messages.values()
    assert "**Victory**" in message.description


# ------------------------------------------------------------------ the live legend leaderboard


@pytest.fixture
def legends(cog):
    return Legends(cog.bot)


async def test_the_legend_leaderboard_somebody_asks_for_is_drawn_again(legends, war_log):
    await use(legends, Legends.board_setchannel, war_log, war_log)
    [message] = war_log.messages
    await use(legends, Legends.board_post, war_log)
    assert war_log.edits == [message]
