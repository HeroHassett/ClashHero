"""Which clan? A command used without one, in a server with several, asks with a menu and then goes on
as if the clan had been typed. These tests send discord.py the events Discord sends and look at what it
sends back, for every command with a clan option: running one again after a click leans on how discord.py
does it, and who may read an answer is easily lost on the way."""

import asyncio
import itertools
from types import SimpleNamespace as NS

import discord
import pytest
from discord.http import HTTPClient
from discord.webhook.async_ import AsyncWebhookAdapter
from test_api_outage import maintenance
from test_help import bot  # noqa: F401
from test_info import sample_clan
from test_war_buttons import LeagueCoc, make_war

from clashhero.cogs import _war_views, _which_clan
from clashhero.repos import requirements
from clashhero.utils.seasons import utcnow

SERVER, LEADERS, CHANNEL, OTHER_CHANNEL = 1, 2, 5, 6
APP, MANAGER, MEMBER = 99, 7, 8
ALPHA, BETA = "#2PP", "#2QQ"
COMMAND, CLICK, FORM = 2, 3, 5  # the kinds of events
PRIVATE, THINKING = 64, 128  # flags of a message
PICK_A_CLAN = "Pick a clan"  # how the answer without a menu starts
EVERYTHING = str(discord.Permissions.all().value)
WRITING = str(discord.Permissions(view_channel=True, send_messages=True, embed_links=True).value)


def person(user):
    return {"id": str(user), "username": f"user{user}", "discriminator": "0", "avatar": None}


def member(user, leader):
    """Somebody in the server, with the leaders' role or without."""
    return {"user": person(user), "roles": [str(LEADERS)] if leader else [], "flags": 0,
            "permissions": EVERYTHING if leader else WRITING, "deaf": False, "mute": False,
            "joined_at": "2026-01-01T00:00:00+00:00"}  # fmt: skip


def role(role_id, name, permissions, position):
    colors = {"primary_color": 0, "secondary_color": None, "tertiary_color": None}
    return {"id": str(role_id), "name": name, "permissions": permissions, "position": position,
            "color": 0, "colors": colors, "hoist": False, "managed": False, "mentionable": False,
            "flags": 0}  # fmt: skip


def channel(channel_id):
    return {"id": str(channel_id), "type": 0, "name": f"c{channel_id}", "position": 0,
            "permission_overwrites": [], "nsfw": False, "permissions": EVERYTHING}  # fmt: skip


class Discord:
    """Discord's side: who sends what, and the messages that come of the bot's answers."""

    def __init__(self, client, monkeypatch):
        self.bot, self.state = client, client._connection
        self.ids = itertools.count(10_000)
        self.messages, self.answered, self.forms = {}, {}, []
        self.leaders = {MANAGER}
        self.state.user = discord.ClientUser(state=self.state, data=person(APP))
        roles = [role(SERVER, "@everyone", WRITING, 0), role(LEADERS, "Leaders", EVERYTHING, 1)]
        members = [member(APP, True), member(MANAGER, True), member(MEMBER, False)]
        self.state._add_guild_from_data(
            {"id": str(SERVER), "name": "Server", "owner_id": "1000", "roles": roles,
             "channels": [channel(CHANNEL), channel(OTHER_CHANNEL)], "members": members,
             "member_count": len(members), "emojis": [], "features": [], "large": False}
        )  # fmt: skip
        monkeypatch.setattr(AsyncWebhookAdapter, "request", self.reply)
        monkeypatch.setattr(HTTPClient, "request", self.post)

    # what the bot sends

    async def post(self, route, *, json=None, **_):
        """What isn't an answer: a live message in a channel, or a change to one."""
        assert route.path.startswith("/channels/{channel_id}/messages"), route.path
        return self.payload(self.new(json or {}, private=False, answer=False))

    async def reply(self, route, session, *, payload=None, multipart=None, params=None, **_):
        if multipart:  # with a picture
            payload = discord.utils._from_json(multipart[0]["value"])
        token, how = route.webhook_token, route.method
        if route.path.endswith("/callback"):
            return self.answer(token, payload["type"], payload.get("data") or {})
        original = self.answered[token]
        if how == "GET":
            return self.payload(original)
        if how == "DELETE":
            original.deleted = True
            return None
        if how == "POST" and (original.deleted or not original.thinking):
            return self.payload(self.new(payload, private=bool(payload.get("flags", 0) & PRIVATE)))
        # An edit, or the follow-up that takes the place of "thinking...": private or public as that was.
        assert not original.deleted
        self.check(payload)
        original.data, original.thinking = {**original.data, **payload}, False
        return self.payload(original)

    def check(self, data):
        """Discord refuses a message in which two buttons or menus have the same id."""
        items = [item for row in data.get("components") or () for item in row["components"]]
        ids = [item["custom_id"] for item in items if "custom_id" in item]
        if len(set(ids)) < len(ids):
            refused = NS(status=400, reason="Bad Request")
            raise discord.HTTPException(refused, f"Component custom id cannot be duplicated: {ids}")

    def answer(self, token, kind, data):
        assert token not in self.answered, "answered twice"
        told = {"id": str(next(self.ids)), "type": COMMAND}
        if kind == discord.InteractionResponseType.modal.value:
            self.forms.append(data)
            self.answered[token] = None
            return {"interaction": told}
        if kind == discord.InteractionResponseType.deferred_message_update.value:
            self.answered[token] = self.clicked
            return {"interaction": told}
        private = bool(data.get("flags", 0) & PRIVATE)
        thinking = kind == discord.InteractionResponseType.deferred_channel_message.value
        message = self.answered[token] = self.new(data, private=private, thinking=thinking)
        told |= {"response_message_id": str(message.id), "response_message_loading": thinking}
        return {"interaction": told, "resource": {"type": kind, "message": self.payload(message)}}

    def new(self, data, *, private, thinking=False, answer=True):
        self.check(data)
        message = NS(id=next(self.ids), data=data, private=private, thinking=thinking, deleted=False)
        message.answer, message.asked_by = answer, self.asking if answer else None
        self.messages[message.id] = message
        return message

    def payload(self, m):
        flags = (PRIVATE if m.private else 0) | (THINKING if m.thinking else 0)
        told = {"id": "1", "type": COMMAND, "user": person(m.asked_by)} if m.asked_by else None
        return {
            "id": str(m.id), "channel_id": str(CHANNEL), "author": person(APP), "type": 0, "tts": False,
            "content": m.data.get("content") or "", "embeds": m.data.get("embeds") or [],
            "components": m.data.get("components") or [], "flags": flags, "pinned": False,
            "timestamp": "2026-12-05T09:00:00+00:00", "edited_timestamp": None, "mentions": [],
            "mention_roles": [], "mention_everyone": False, "attachments": [],
            **({"interaction_metadata": told} if told else {}),
        }  # fmt: skip

    # what people send

    async def event(self, kind, data, user, message=None):
        """Send the bot an event; what it answered, once it's done."""
        number = next(self.ids)
        event = {
            "id": str(number), "token": f"token{number}", "application_id": str(APP), "version": 1,
            "type": kind, "data": data, "guild_id": str(SERVER), "guild": {"id": str(SERVER)},
            "channel": channel(CHANNEL), "member": member(user, user in self.leaders),
            "attachment_size_limit": 10**7, "app_permissions": EVERYTHING, "locale": "en-US",
            "entitlements": [],
        }  # fmt: skip
        if message is not None:
            event["message"] = self.payload(message)
        self.clicked, self.asking = message, user
        before, running = set(self.messages), asyncio.all_tasks()
        self.state.parse_interaction_create(event)
        while busy := [t for t in asyncio.all_tasks() - running if "timeout" not in t.get_coro().__name__]:
            done, late = await asyncio.wait(busy, timeout=10)
            assert not late, f"still at it: {late}"
            for task in done:
                task.result()
        return [m for i, m in self.messages.items() if i not in before and m.answer and not m.deleted]

    async def use(self, name, *options, user=MANAGER):
        """Somebody uses a command with these options."""
        *groups, name = name.split()
        data = {"name": name, "type": 1, "options": list(options)}
        for group in reversed(groups):
            data = {"name": group, "type": 2, "options": [data]}
        channels = {str(OTHER_CHANNEL): channel(OTHER_CHANNEL)}  # what an option can name
        return await self.event(
            COMMAND, {**data, "id": "1", "type": 1, "resolved": {"channels": channels}}, user
        )

    async def pick(self, question, clan_tag, user=MANAGER):
        """Somebody picks a clan in the menu."""
        data = {"component_type": 3, "custom_id": menu_of(question)["custom_id"], "values": [clan_tag]}
        return await self.event(CLICK, data, user, question)

    async def send_form(self, opened_on, user=MANAGER):
        """Somebody sends the last form the bot opened, as it was filled in."""
        form = self.forms[-1]
        fields = [
            {"type": label["type"], "id": i, "component": {"value": "", **label["component"], "id": 50 + i}}
            for i, label in enumerate(form["components"], 1)
        ]
        return await self.event(FORM, {"custom_id": form["custom_id"], "components": fields}, user, opened_on)


class Game(LeagueCoc):
    """The game, with something to say on everything a clan's pages ask it."""

    async def get_clan(self, tag):
        members = [NS(tag=t, name=t, town_hall=17, trophies=1, role="member") for t in ("#A", "#B")]
        return sample_clan(tag=tag, name="Clan", description="", badge=None, members=members)

    async def get_players(self, tags):
        for tag in tags:
            yield await self.get_player(tag)

    async def get_player(self, tag):
        return NS(name=tag, town_hall=17, **vars(await super().get_player(tag)))

    async def get_current_war(self, tag):
        war = make_war(ours=tag)
        war.is_cwl = False
        return war

    async def get_war_log(self, tag, limit):
        return []

    async def get_raid_log(self, tag, limit, **_):
        return []


class Closed:
    """The game during a maintenance break."""

    def __getattr__(self, name):
        raise maintenance()


@pytest.fixture
async def server(bot, monkeypatch):  # noqa: F811
    """A server with two clans, and the bot with an answer to everything about them."""
    monkeypatch.setattr(_war_views, "HEROES", _war_views.HeroTotals())
    bot.coc = Game()
    for tag, name, alias in ((ALPHA, "Alpha", "a1"), (BETA, "Beta", None)):
        await bot.db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
        await bot.db.add_guild_clan(SERVER, tag)
        await bot.db.set_clan_alias(SERVER, tag, alias)
        for player in ("0", "2"):
            await bot.db.execute(
                "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) "
                "VALUES (?, 'Ann', 17, ?, 'x')",
                (tag + player, tag),
            )
        war = await bot.db.execute(
            "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, state, team_size, "
            "preparation_start, start_time, end_time) VALUES (?, '#X', 'Them', 'random', 'inWar', 2, "
            "'2026-12-05T00:00:00+00:00', '2026-12-06T00:00:00+00:00', '2099-12-07T00:00:00+00:00')",
            (tag,),
        )
        await bot.db.executemany(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, 'x', 17, 1, ?)",
            [(war, tag + "0", 0), (war, "#X1", 1)],
        )
        rules = {"town_hall": 18, "war_missed": 1}
        await requirements.save_rules(bot.db, SERVER, tag, rules, MANAGER, utcnow())
    return Discord(bot, monkeypatch)


def clan(value):
    return {"name": "clan", "type": 3, "value": value}


def with_a_clan(client):
    """Every command with a clan option that may be left out."""
    return [
        c
        for c in client.tree.walk_commands()
        if isinstance(c, discord.app_commands.Command)
        and any(p.display_name == "clan" and not p.required for p in c.parameters)
    ]


def filled_in(command):
    """What Discord makes people fill in before they can send a command."""
    something = {
        discord.AppCommandOptionType.integer: 1,
        discord.AppCommandOptionType.channel: str(OTHER_CHANNEL),
        discord.AppCommandOptionType.string: "x",
    }
    return [
        {
            "name": p.display_name,
            "type": p.type.value,
            "value": p.choices[0].value if p.choices else something[p.type],
        }
        for p in command.parameters
        if p.required
    ]


def text(message):
    embeds = message.data.get("embeds") or []
    parts = [
        message.data.get("content"),
        *(x for e in embeds for x in (e.get("title"), e.get("description"))),
    ]
    return "\n".join(p for p in parts if p)


def looks(messages):
    """Who reads each message, what's on it and whether it's an error."""
    return [(m.private, len(m.data.get("embeds") or []), text(m).startswith("❌")) for m in messages]


async def ask(server, name, *options, user=MANAGER):
    """The question a command without a clan is answered with."""
    [question] = await server.use(name, *options, user=user)
    assert question.private and text(question).startswith("Which clan?\n"), text(question)
    return question


def menu_of(question):
    [row] = question.data["components"]
    return row["components"][0]


# ------------------------------------------------------------------ every command


@pytest.mark.parametrize("game", [Game, Closed])
async def test_a_picked_clan_is_as_good_as_a_typed_one(server, game):
    """As many messages, seen by the same people, for every command that needs a clan."""
    server.bot.coc, asked = game(), {}
    for command in with_a_clan(server.bot):
        name, options = command.qualified_name, filled_in(command)
        first, *_ = await server.use(name, *options) or [None]
        if first is None or text(first).split("\n")[0] != "Which clan?":
            assert first is None or PICK_A_CLAN not in text(first), name  # it means all clans, or none
            continue
        there_is_one = server.bot.db.upsert_live_message  # for /live remove
        await there_is_one(SERVER, "war_embed", BETA, CHANNEL)
        typed = looks(await server.use(name, *options, clan(BETA)))
        await there_is_one(SERVER, "war_embed", BETA, CHANNEL)
        forms = len(server.forms)
        picked = looks(await server.pick(first, BETA))
        assert picked == typed and first.deleted, name
        assert len(server.forms) == forms + (not typed), name  # a form has no message
        asked[name] = typed
    assert {"war current", "war remaining", "cwl stats", "inactive", "live war", "caller list"} <= set(asked)
    assert asked["pushevent create"] == []
    errors = {name for name, said in asked.items() if any(error for *_, error in said)}
    assert errors >= {"boosts", "clan info", "war log"} if game is Closed else not errors
    private = {name for name, said in asked.items() if said and all(who for who, *_ in said)}
    lives = {"live clan", "live clan-games", "live cwl", "live last-seen", "live remove", "live war"}
    assert private - errors == {"link list", "requirements setup", *lives}


# ------------------------------------------------------------------ the question


async def test_the_question_offers_the_servers_clans(server):
    await server.bot.db.set_guild_setting(SERVER, "embed_color", 0)  # black is a color too
    question = await ask(server, "war remaining", user=MEMBER)
    [embed] = question.data["embeds"]
    assert embed["description"] == (
        "Pick one below. A manager can give each channel its own clan with `/setup channel`."
    )
    assert embed["color"] == 0
    menu = menu_of(question)
    assert menu["placeholder"] == "Choose a clan"
    assert [(o["label"], o["description"], o["value"]) for o in menu["options"]] == [
        ("Alpha", "a1 · #2PP", ALPHA),
        ("Beta", "#2QQ", BETA),
    ]
    assert {o["emoji"]["name"] for o in menu["options"]} == {"🏰"}  # the game's castle once it's uploaded


async def test_more_clans_than_a_menu_holds(server):
    for i in range(24):
        await server.bot.db.add_guild_clan(SERVER, f"#Q{i}")
    question = await ask(server, "war remaining")
    assert len(menu_of(question)["options"]) == 25
    assert text(question).endswith(
        "\nThese are the first 25 of 26 clans. The `clan` option takes any of them."
    )


async def test_nobody_is_asked_when_the_clan_is_clear(server):
    db = server.bot.db
    [page] = await server.use("clan members", clan("a1"))
    assert "Which clan?" not in text(page)
    await db.set_channel_clan(CHANNEL, SERVER, BETA)
    [page] = await server.use("clan members")
    assert page.data["embeds"][0]["author"]["name"].startswith("Beta")
    await db.set_channel_clan(CHANNEL, SERVER, None)
    await db.remove_guild_clan(SERVER, BETA)
    [page] = await server.use("clan members")
    assert page.data["embeds"][0]["author"]["name"].startswith("Alpha")


async def test_without_any_clan_every_command_says_what_to_do_first(server):
    for tag in (ALPHA, BETA):
        await server.bot.db.remove_guild_clan(SERVER, tag)
    said = {}
    for command in with_a_clan(server.bot):
        for page in await server.use(command.qualified_name, *filled_in(command)):
            said[command.qualified_name] = (page.private, text(page))
    assert not [name for name, (_, answer) in said.items() if PICK_A_CLAN in answer]
    first = (True, "❌ No clans are linked to this server yet. A manager can link one with `/setup clan`.")
    assert said["clan members"] == said["war current"] == said["live war"] == first
    [page] = await server.use("summary donations")  # all clans
    assert (page.private, text(page)) == first


async def test_only_who_asked_may_pick(server):
    question = await ask(server, "war remaining", user=MEMBER)
    assert await server.pick(question, BETA, user=MANAGER) == [] and not question.deleted
    assert await server.pick(question, BETA, user=MEMBER) and question.deleted


async def test_a_menu_nobody_used_says_what_to_do_instead(server):
    question = await ask(server, "war remaining")
    [item] = server.state._view_store._views[question.id].values()
    await item.view.on_timeout()
    assert text(question) == (
        "Which clan?\nThis menu ran out of time. Use `/war remaining` again, or type a clan in its "
        "`clan` option."
    )
    assert question.data["components"] == []


async def test_a_question_discord_refuses_is_the_text_it_was(server, monkeypatch):
    async def refused(asked):
        raise discord.HTTPException(NS(status=400, reason="Bad Request"), "Invalid emoji")

    monkeypatch.setattr(_which_clan, "ask_which_clan", refused)
    [page] = await server.use("war remaining")
    assert page.private and text(page).startswith(f"❌ {PICK_A_CLAN}")


# ------------------------------------------------------------------ after the pick


async def test_what_was_typed_beside_the_clan_stays(server):
    question = await ask(server, "clan members", {"name": "view", "type": 3, "value": "role"})
    [page] = await server.pick(question, BETA)
    assert page.data["embeds"][0]["title"] == "🏰 Members (2) · Role"


async def test_the_clan_was_taken_off_the_server_meanwhile(server):
    question = await ask(server, "inactive")
    await server.bot.db.remove_guild_clan(SERVER, BETA)
    [page] = await server.pick(question, BETA)
    assert page.private and question.deleted
    assert text(page) == "❌ `#2QQ` isn't linked to this server. Use `/setup clan`."


async def test_permissions_are_checked_again(server):
    [page] = await server.use("live war", user=MEMBER)
    refused = text(page)
    assert page.private and "Which clan?" not in refused
    question = await ask(server, "live war")
    server.leaders.clear()
    [page] = await server.pick(question, BETA)
    assert page.private and text(page) == refused


async def test_a_form_that_opened_after_the_menu_can_be_sent(server):
    """The question is gone by then, so nothing can be put in its place."""
    channels = [{"name": n, "type": 7, "value": str(OTHER_CHANNEL)} for n in ("channel", "leaders_channel")]
    question = await ask(server, "pushevent create", *channels)
    assert await server.pick(question, BETA) == [] and question.deleted
    [preview] = await server.send_form(question)
    assert preview.private and preview.data["components"]
