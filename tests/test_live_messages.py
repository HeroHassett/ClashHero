"""The live messages in their channels. (How they look: test_live.py.)"""

import asyncio
import itertools
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import live as live_cog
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
