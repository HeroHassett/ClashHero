"""``/logs clan`` and ``/logs server``: what isn't given stays as it was, and the answer says where the log
posts now. And the check of a role to ping, which ``/track add`` and ``/track edit`` share."""

import asyncio
from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import MANAGER, PostChannel, ServerGuild, act, managers
from test_roster_flows import FakeBot

from clashhero.cogs import legends as legends_mod
from clashhero.cogs.legends import Legends
from clashhero.cogs.logs import Logs
from clashhero.repos import legends as legend_repo
from clashhero.utils.resolve import ResolveError

ALPHA, ALICE = "#2PP", "#2QQ"
HERE, WAR_LOG, CLAN_LOG, THREAD = 10, 11, 12, 13  # channels; the bot forgot the archived thread
SERVER, LEGENDS, WAR_PING, QUIET = 1, 7, 8, 9  # roles: @everyone has the server's id
DELETED = 6  # a role the server doesn't have any more
GREEN, RED = 0x00FF88, 0xFF0000
WAR_FEED = NS(name="War attack feed", value="war_attacks")
NOTHING_YET = (
    "\nNothing is posted right away: posts start with the next matching event in the game (a join or "
    "leave shows up about a minute after it happens)."
)
PRIVATE = (
    "⚠️ **Alpha** has a private war log, so I can't see its regular wars and nothing is posted about them. "
    "Its leader can make it public in the clan's settings in the game."
)
CANT_PING = "\n⚠️ I can't ping <@&9> yet: make the role mentionable, or give me Mention Everyone."
NO_PING_RIGHT = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


def role(rid):
    """A role of the server; people may mention any but the ``QUIET`` one."""
    data = {"id": rid, "name": "@everyone" if rid == SERVER else "x", "mentionable": rid != QUIET}
    return discord.Role(guild=NS(id=SERVER), state=None, data=data)


class Server(ServerGuild):
    def __init__(self, permissions):
        super().__init__(SERVER)
        self.roles = {rid: role(rid) for rid in (SERVER, LEGENDS, WAR_PING, QUIET)}
        self.me = NS(id=999, guild_permissions=permissions)


class Bot(FakeBot):
    def __init__(self, db, permissions):
        super().__init__(db, [PostChannel(cid, permissions) for cid in (HERE, WAR_LOG, CLAN_LOG)])
        self.server = Server(permissions)
        for channel in self.channels.values():
            channel.guild = self.server
        self.coc.get_player = self.get_player

    async def fetch_channel(self, channel_id):
        if channel_id == THREAD:
            return PostChannel(THREAD, self.server.me.guild_permissions)
        return await super().fetch_channel(channel_id)

    async def get_player(self, tag):
        return NS(tag=tag, name="Alice", league=NS(name="Legend League I"))

    def asked(self):
        """A manager's command, used in ``HERE``."""
        return act(self, MANAGER, guild=self.server, channel=self.channels[HERE])


@pytest.fixture
async def bot(db, monkeypatch):
    monkeypatch.setattr(legends_mod, "has_permission", managers)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Alpha', 'x')", (ALPHA,))
    await db.add_guild_clan(SERVER, ALPHA)
    return Bot(db, discord.Permissions.all())


async def logs_clan(bot, log=WAR_FEED, **options):
    """``/logs clan`` for one of Alpha's logs: the answer."""
    it = bot.asked()
    await Logs.logs_clan.callback(Logs(bot), it, ALPHA, log, **options)
    [(_, _, answer)] = it.response.calls
    assert answer["ephemeral"] is True
    return answer["embed"].description


async def stored(bot):
    """The channel, ping role and color of Alpha's war attack feed."""
    rows = await bot.db.get_clan_logs(SERVER)
    return [(r["channel_id"], r["ping_role_id"], r["color"]) for r in rows]


# ------------------------------------------------------------------ what isn't given stays


@pytest.mark.parametrize(
    ("given", "saved", "says"),
    [
        (
            {"color": "#ff0000"},
            (CLAN_LOG, LEGENDS, RED),
            "posts in <#12>, pinging <@&7>, in the color `#ff0000`.",
        ),
        (
            {"ping_role": role(WAR_PING)},
            (CLAN_LOG, WAR_PING, GREEN),
            "posts in <#12>, pinging <@&8>, in the color `#00ff88`.",
        ),
        ({"clear_ping": True}, (CLAN_LOG, None, GREEN), "posts in <#12>, in the color `#00ff88`."),
        (
            {"channel": PostChannel(WAR_LOG)},
            (WAR_LOG, LEGENDS, GREEN),
            "now posts in <#11> (before: <#12>), pinging <@&7>, in the color `#00ff88`." + NOTHING_YET,
        ),
        (
            {"channel": PostChannel(WAR_LOG), "ping_role": role(WAR_PING), "color": "#ff0000"},
            (WAR_LOG, WAR_PING, RED),
            "now posts in <#11> (before: <#12>), pinging <@&8>, in the color `#ff0000`." + NOTHING_YET,
        ),
        (  # nothing but the log's name: post it here
            {},
            (HERE, LEGENDS, GREEN),
            "now posts in <#10> (before: <#12>), pinging <@&7>, in the color `#00ff88`." + NOTHING_YET,
        ),
    ],
)
async def test_a_log_keeps_what_isnt_given(bot, given, saved, says):
    await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG, LEGENDS, GREEN)
    assert await logs_clan(bot, **given) == f"✅ **War attack feed** for **Alpha** `#2PP` {says}"
    assert await stored(bot) == [saved]


@pytest.mark.parametrize("word", ["none", " None", "clear", "off", "-"])
async def test_a_color_can_be_taken_away_again(bot, word):
    """With the words that take a roster's color away. Joins are green and leaves red again."""
    await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG, LEGENDS, GREEN)
    assert (await logs_clan(bot, color=word)).endswith("`#2PP` posts in <#12>, pinging <@&7>.")
    assert await stored(bot) == [(CLAN_LOG, LEGENDS, None)]


@pytest.mark.parametrize(
    "given", [{"clear_ping": True}, {"color": "none"}, {"clear_ping": True, "color": "none"}]
)
async def test_taking_something_away_from_a_log_that_is_off_leaves_it_off(bot, given):
    off = r"^\*\*War attack feed\*\* for \*\*Alpha\*\* `#2PP` is off, so there's nothing to take away\.$"
    with pytest.raises(ResolveError, match=off):
        await logs_clan(bot, **given)
    assert await stored(bot) == []
    assert (await logs_clan(bot, channel=PostChannel(WAR_LOG), **given)).startswith("✅")
    assert await stored(bot) == [(WAR_LOG, None, None)]


async def test_two_managers_at_once_dont_undo_each_others_change(bot):
    await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG)
    await asyncio.gather(logs_clan(bot, color="#ff0000"), logs_clan(bot, ping_role=role(WAR_PING)))
    assert await stored(bot) == [(CLAN_LOG, WAR_PING, RED)]


@pytest.mark.parametrize("color", ["#ff0000", "#000000"])  # black is 0, which isn't "no color"
async def test_a_log_that_was_off_posts_where_the_command_is_used(bot, color):
    answer = await logs_clan(bot, color=color)
    assert answer.endswith(f"`#2PP` will post in <#10>, in the color `{color}`." + NOTHING_YET)
    assert await stored(bot) == [(HERE, None, int(color[1:], 16))]


async def test_a_log_stays_in_its_archived_thread(bot):
    await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", THREAD)
    assert (await logs_clan(bot, color="#ff0000")).endswith("posts in <#13>, in the color `#ff0000`.")
    assert await stored(bot) == [(THREAD, None, RED)]


async def test_a_log_that_stays_where_nothing_arrives_says_so(bot):
    bot.channels[CLAN_LOG].perms = discord.Permissions(view_channel=True)
    await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG)
    assert (await logs_clan(bot, color="#ff0000")).endswith(
        "posts in <#12>, in the color `#ff0000`.\n⚠️ Nothing arrives in <#12>: I need Send Messages."
    )


async def test_a_ping_role_is_picked_or_removed_not_both(bot):
    with pytest.raises(ResolveError, match="Pick a ping role or clear it, not both"):
        await logs_clan(bot, ping_role=role(WAR_PING), clear_ping=True)
    assert await stored(bot) == []


async def test_a_server_log_says_the_same(bot):
    it = bot.asked()
    welcome = NS(name="Account linked (welcome)", value="welcome")
    await Logs.logs_server.callback(Logs(bot), it, welcome)
    assert it.response.last("send")["embed"].description == (
        "✅ **Account linked (welcome)** will post in <#10>.\n"
        "Nothing is posted right away: posts start with the next matching event."
    )
    it = bot.asked()
    await Logs.logs_server.callback(Logs(bot), it, welcome, PostChannel(WAR_LOG))
    moved = it.response.last("send")["embed"].description.splitlines()[0]
    assert moved == "✅ **Account linked (welcome)** now posts in <#11> (before: <#10>)."


@pytest.mark.parametrize(
    ("kind", "twice"),
    [
        ("cwl_lineup_change", "that post already names the changes."),
        ("war_missed", "that post already says when nobody missed."),
        ("cwl_missed", "that post already says when nobody missed."),
        ("war_state", None),
    ],
)
async def test_a_log_says_what_isnt_posted_twice_in_one_channel(bot, kind, twice):
    answer = await logs_clan(bot, NS(name="CWL", value=kind))
    said = f"\nIn a channel that also has War start / end, {twice}" if twice else ""
    assert answer.endswith(NOTHING_YET + said)


@pytest.mark.parametrize(
    ("kind", "public", "warned"),
    [
        ("war_state", False, True),
        ("war_attacks", False, True),
        ("war_missed", False, True),
        ("cwl_attacks", False, False),  # whether it hides CWL rounds too isn't known
        ("war_state", True, False),
        ("war_state", None, False),  # not read yet
    ],
)
async def test_a_log_says_that_it_cant_see_the_wars(bot, kind, public, warned):
    if public is not None:
        await bot.db.save_snapshot(f"clan:{ALPHA}", {"settings": {"public_war_log": public}}, "x")
    log = NS(name="War", value=kind)
    assert ((await logs_clan(bot, log)).count(PRIVATE) == 1) == warned
    assert ((await logs_clan(bot, log, color="#ff0000")).count(PRIVATE) == 1) == warned

    it = bot.asked()
    await Logs.logs_list.callback(Logs(bot), it)
    clan, server = it.response.last("send")["embeds"]
    assert (PRIVATE in (clan.description or "").splitlines()) == warned
    assert "private" not in (server.description or "")


# ------------------------------------------------------------------ a role to ping


async def track_add(bot, ping_role):
    """``/track add`` for Alice in this channel: the answer."""
    it = bot.asked()
    await Legends.track_add.callback(Legends(bot), it, ALICE, channel=it.channel, ping_role=ping_role)
    [[answer]] = [[kw["embed"].description for _, kw in it.followup.sent]]
    return answer


async def track_edit(bot, ping_role):
    """``/track edit`` for Alice's alert in this channel, which pings nobody yet: the answer."""
    await legend_repo.add_subscription(
        bot.db,
        guild_id=SERVER,
        user_id=MANAGER,
        player_tag=ALICE,
        channel_id=HERE,
        attacks=True,
        defenses=True,
        ping_role_id=None,
        reminder=False,
        created_by=MANAGER,
    )
    it = bot.asked()
    await Legends.track_edit.callback(Legends(bot), it, ALICE, ping_role=ping_role)
    return it.response.last("send")["embed"].description


async def log_ping(bot, ping_role):
    return await logs_clan(bot, ping_role=ping_role)


async def pinged(bot):
    """The ping roles stored for logs and alerts."""
    alerts = await legend_repo.list_subscriptions(bot.db, guild_id=SERVER)
    return [r["ping_role_id"] for r in (*await bot.db.get_clan_logs(SERVER), *alerts)]


commands = pytest.mark.parametrize("command", [log_ping, track_add, track_edit])


@commands
async def test_everyone_cant_be_the_role_to_ping(bot, command):
    with pytest.raises(ResolveError, match=r"^I never ping @everyone\. Pick another role\.$"):
        await command(bot, role(SERVER))
    assert not any(await pinged(bot))


@commands
async def test_a_role_the_bot_cant_ping_is_saved_with_a_word_about_it(db, bot, command):
    may_ping, may_not = bot, Bot(db, NO_PING_RIGHT)
    assert (await command(may_not, role(QUIET))).endswith(CANT_PING)
    assert await pinged(bot) == [QUIET]
    await db.execute("DELETE FROM legend_subscriptions")
    for client, ping_role in ((may_not, role(WAR_PING)), (may_ping, role(QUIET))):
        assert "can't ping" not in await command(client, ping_role)
        await db.execute("DELETE FROM legend_subscriptions")


async def test_a_moved_log_says_so_too(db, bot):
    await db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG, QUIET)
    answer = await logs_clan(Bot(db, NO_PING_RIGHT), channel=PostChannel(WAR_LOG, NO_PING_RIGHT))
    assert answer.endswith(CANT_PING)


@pytest.mark.parametrize(
    ("ping_role", "why"),
    [(SERVER, "I never ping @everyone"), (DELETED, "the role it pinged was deleted")],
    ids=["everyone", "deleted"],
)
async def test_a_stored_role_that_nobody_is_pinged_with_is_dropped(bot, ping_role, why):
    """An earlier version took @everyone. Neither may keep the rest from being changed."""
    note = f"\n⚠️ It pings nobody now: {why}."
    for given, saved, says in (
        ({"color": "#ff0000"}, (CLAN_LOG, None, RED), "posts in <#12>, in the color `#ff0000`."),
        (
            {"channel": PostChannel(WAR_LOG)},
            (WAR_LOG, None, GREEN),
            "now posts in <#11> (before: <#12>), in the color `#00ff88`." + NOTHING_YET,
        ),
        ({"clear_ping": True}, (CLAN_LOG, None, GREEN), "posts in <#12>, in the color `#00ff88`."),
    ):
        await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG, ping_role, GREEN)
        about_it = "" if "clear_ping" in given else note  # taken away on purpose
        assert (await logs_clan(bot, **given)).endswith(f"`#2PP` {says}{about_it}")
        assert await stored(bot) == [saved]


async def test_a_role_stays_while_the_bot_doesnt_know_the_servers_roles(bot):
    """In the first seconds after a start."""
    await bot.db.set_clan_log(SERVER, ALPHA, "war_attacks", CLAN_LOG, LEGENDS)
    bot.server.roles = {}
    assert (await logs_clan(bot, color="#ff0000")).endswith("pinging <@&7>, in the color `#ff0000`.")
    assert await stored(bot) == [(CLAN_LOG, LEGENDS, RED)]
