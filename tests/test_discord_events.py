"""The bot asks Discord for what happens to its servers and their members, and for nothing else: no
messages, reactions, statuses or voice channels. The privacy policy says so, and everything the bot
does has to work without them."""

import asyncio
import contextlib
from pathlib import Path

import discord
from discord.http import HTTPClient
from discord.user import ClientUser
from discord.webhook.async_ import AsyncWebhookAdapter

from clashhero.bot import ClashHeroBot, discover_extensions
from clashhero.config import Config
from clashhero.services import outbox

CONFIG = Config("t", "e", "p", "k", Path(":memory:"), None, 60, 60, 120, 600, "INFO")
BOT, ALICE, SERVER, CHANNEL, DIRECT = 900, 101, 1, 7, 55

# The Discord events the code listens for. Before another one goes in here, the bot has to ask for it
# (the intents in bot.py) and the privacy policy has to say so.
HEARD = {"on_ready", "on_guild_join", "on_guild_remove"}


@contextlib.asynccontextmanager
async def real_bot():
    """The bot with all its cogs, offline."""
    async with ClashHeroBot(CONFIG) as bot:
        await bot.db.connect()
        for name in discover_extensions():
            await bot.load_extension(name)
        yield bot


async def test_the_bot_asks_only_for_its_servers_and_their_members():
    async with ClashHeroBot(CONFIG) as bot:
        assert {name for name, asked in bot.intents if asked} == {"guilds", "members"}


async def test_the_bot_listens_only_for_events_it_asks_for():
    async with real_bot() as bot:
        listening = {*bot.extra_events, *(name for name in vars(ClashHeroBot) if name.startswith("on_"))}
    own = {name for name in listening if name.startswith(("on_clash_", "on_clashhero_"))}  # see events.py
    assert own and listening - own == HEARD


def person(user_id, name):
    return {"id": str(user_id), "username": name, "discriminator": "0", "avatar": None}


def member(user_id, name):
    more = {"roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0}
    return {"user": person(user_id, name), **more}


def message(message_id):
    lists = ("mentions", "mention_roles", "attachments", "embeds", "components")
    return {
        **{name: [] for name in lists},
        **{name: False for name in ("tts", "mention_everyone", "pinned")},
        "id": str(message_id),
        "type": 0,
        "channel_id": str(CHANNEL),
        "author": person(BOT, "ClashHero"),
        "content": "",
        "timestamp": "2026-12-24T10:00:00+00:00",
        "edited_timestamp": None,
    }


async def test_commands_buttons_direct_messages_and_edits_work_with_those_events(monkeypatch):
    sent = asyncio.Queue()

    async def answered(_, route, session, *, payload=None, **kw):  # a command or a press
        if route.method == "POST":
            sent.put_nowait(payload["data"])
        return {"interaction": {"id": "1", "type": 2}, **message(60)}

    async def requested(_, route, *, json=None, **kw):  # everything else the bot sends
        sent.put_nowait((route.method, route.path, json))
        return {"id": str(DIRECT), "type": 1} if "recipient_id" in json else message(61)

    monkeypatch.setattr(AsyncWebhookAdapter, "request", answered)
    monkeypatch.setattr(HTTPClient, "request", requested)

    async with real_bot() as bot:
        state = bot._connection
        state.user, state.application_id = ClientUser(state=state, data=person(BOT, "ClashHero")), BOT
        channel = {"id": str(CHANNEL), "type": 0, "name": "general", "position": 0}
        members = [member(BOT, "ClashHero"), member(ALICE, "Alice")]
        server = {"id": str(SERVER), "name": "Home", "owner_id": str(ALICE), "member_count": 2, "roles": []}
        state.parsers["GUILD_CREATE"]({**server, "channels": [channel], "members": members})

        def alice(kind, **data):
            """Alice runs a command (2) or presses a button (3)."""
            who = {"guild_id": str(SERVER), "member": {**member(ALICE, "Alice"), "permissions": "0"}}
            about = {"id": "5", "token": "x", "version": 1, "application_id": str(BOT), "type": kind}
            limit = {"attachment_size_limit": 0}
            state.parsers["INTERACTION_CREATE"]({**about, **who, **limit, "channel": channel, **data})
            return asyncio.wait_for(sent.get(), 5)

        await bot.db.link_player("#2PP", ALICE)  # with nothing stored about her there is no question
        delete = {"type": 1, "name": "privacy", "options": [{"type": 1, "name": "delete", "options": []}]}
        asked = await alice(2, data={"id": "8", **delete})
        assert asked["content"].startswith("This removes your linked accounts")

        button = asked["components"][0]["components"][0]
        press = {"component_type": 2, "custom_id": button["custom_id"]}
        done = await alice(3, data=press, message=message(60))
        assert done["embeds"][0]["description"].startswith("✅ Done.")
        assert await bot.db.get_link("#2PP") is None

        # The server's list of members is there, so the bot needn't look Alice up.
        assert await outbox.send_dm(bot, ALICE, embed=discord.Embed(title="Hi"))
        opened, text = sent.get_nowait(), sent.get_nowait()
        assert opened == ("POST", "/users/@me/channels", {"recipient_id": ALICE})
        assert text[2]["embeds"][0]["title"] == "Hi"

        await bot.get_channel(CHANNEL).get_partial_message(61).edit(content="New")
        method, _, change = sent.get_nowait()
        assert (method, change["content"]) == ("PATCH", "New")
