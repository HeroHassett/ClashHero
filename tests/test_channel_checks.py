"""Commands that are to post in a channel look at it first. They all refuse in the same words, which name
the one permission that is missing."""

from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import add_bases
from test_roster_flows import BOT, FUTURE, FakeBot, FakeChannel, FakeInteraction, make

from clashhero.cogs import _base
from clashhero.cogs.autoboards import Autoboards
from clashhero.cogs.bases import Bases
from clashhero.cogs.legends import Legends
from clashhero.cogs.live import Live
from clashhero.cogs.logs import Logs
from clashhero.cogs.push_events import PushEvents
from clashhero.cogs.reminders import Reminders
from clashhero.cogs.rosters import Rosters
from clashhero.utils.resolve import ResolveError

CLAN, PERSON = "#2PP", 7
WAR_LOG, WELCOME = NS(name="War", value="war_state"), NS(name="Welcome", value="welcome")
DONATIONS, MONTHLY = NS(name="Donations", value="donations"), NS(name="Season end", value="season_end")
CLAN_WAR = NS(name="Clan War", value="war")

# What each command is, and how to run it for a channel.
COMMANDS = {
    "/logs clan": (Logs, lambda cog, it, to: cog.logs_clan.callback(cog, it, CLAN, WAR_LOG, to)),
    "/logs server": (Logs, lambda cog, it, to: cog.logs_server.callback(cog, it, WELCOME, to)),
    "/live war": (Live, lambda cog, it, to: cog.live_war.callback(cog, it, None, to)),
    "/autoboard create": (
        Autoboards,
        lambda cog, it, to: cog.create.callback(cog, it, DONATIONS, MONTHLY, to),
    ),
    "/reminders create": (
        Reminders,
        lambda cog, it, to: cog.create.callback(cog, it, CLAN_WAR, "2h", message="Attack!", channel=to),
    ),
    "/pushevent create": (PushEvents, lambda cog, it, to: cog.create.callback(cog, it, to, to)),
    "/bases post": (Bases, lambda cog, it, to: cog.post.callback(cog, it, "Ring", to)),
    "/roster post": (Rosters, lambda cog, it, to: cog.post.callback(cog, it, "CWL", to)),
    "/roster autoping set": (
        Rosters,
        lambda cog, it, to: cog.autoping_set.callback(cog, it, "CWL", hours_before_end=2, channel=to),
    ),
    "/legendboard setchannel": (Legends, lambda cog, it, to: cog.board_setchannel.callback(cog, it, to)),
    "/track add": (
        Legends,
        lambda cog, it, to: cog.track_add.callback(cog, it, "#2QQ", NS(name="", value="channel"), to),
    ),
}
WITH_A_CHANNEL = ("/pushevent create", "/legendboard setchannel")  # these always want one named
# Logs are for bot managers, who may send them anywhere.
FOR_WHO_CAN_WRITE_THERE = [c for c in COMMANDS if not c.startswith("/logs")]


class Channel(FakeChannel, discord.abc.Messageable):
    """A text channel: the boards want one that takes messages."""


async def refusal(db, command, closed_to):
    """What ``command`` answers, run by a member of the server, when it's to post in a channel where
    ``closed_to`` can't write."""
    channel = Channel(80, closed_to=[closed_to])
    await db.add_guild_clan(1, CLAN)
    await add_bases(db, "Ring")
    await make(db, end_time=FUTURE)
    bot = FakeBot(db, [channel])
    it = FakeInteraction(bot)
    it.user = discord.Member.__new__(discord.Member)  # Discord only knows what a real one may do there
    it.user._user, it.user.guild = NS(id=PERSON), it.guild
    cog, run = COMMANDS[command]
    with pytest.raises(ResolveError) as said:
        await run(cog(bot), it, channel)
    assert it.response.calls == [] and channel.sent == []
    return str(said.value)


@pytest.mark.parametrize("command", COMMANDS)
async def test_every_command_names_the_missing_permission_in_the_same_words(db, command):
    assert await refusal(db, command, BOT) == (
        "I can't post in <#80>: I'm missing **Send Messages** there. Give the ClashHero role that "
        "permission in the channel's settings, then try again."
    )


@pytest.mark.parametrize("command", FOR_WHO_CAN_WRITE_THERE)
async def test_no_command_posts_where_its_caller_cant(db, command):
    assert await refusal(db, command, PERSON) == (
        "You can't send messages in <#80>, so I won't post there for you."
    )


@pytest.mark.parametrize("command", [c for c in COMMANDS if c not in WITH_A_CHANNEL])
async def test_no_command_posts_in_a_private_thread_the_bot_isnt_in(db, command):
    """Without a channel it's the one a command is used in, and commands work in such a thread. No post
    would ever arrive there, and what Discord sends along with a command doesn't tell."""
    await db.add_guild_clan(1, CLAN)
    await add_bases(db, "Ring")
    await make(db, end_time=FUTURE)
    here = FakeChannel(80)
    here.type, here.permissions_for = (
        discord.ChannelType.private_thread,
        lambda who: discord.Permissions.all(),
    )
    bot = FakeBot(db)

    async def hidden(channel_id):
        assert channel_id == 80
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")

    bot.fetch_channel = hidden
    it = FakeInteraction(bot, channel=here)
    cog, run = COMMANDS[command]
    with pytest.raises(ResolveError, match="somebody has to mention me in it first if it's private"):
        await run(cog(bot), it, None)
    assert it.response.calls == [] and here.sent == []


async def test_roster_post_here_is_only_checked_for_the_bot(db):
    """A manager can put a roster in a channel where members only read."""
    await make(db)
    here = FakeChannel(5)
    it = FakeInteraction(FakeBot(db, [here]), channel=here)
    it.permissions = discord.Permissions(view_channel=True)
    cog = Rosters(it.client)
    await cog.post.callback(cog, it, "CWL")
    assert len(here.sent) == 1
    it.app_permissions = discord.Permissions(view_channel=True)
    with pytest.raises(ResolveError, match=r"^I can't post here: I'm missing \*\*Send Messages\*\*\. Give"):
        await cog.post.callback(cog, it, "CWL")


def without(*names):
    """What Discord grants where these are denied: with View Channel or Send Messages, the rest goes."""
    perms = discord.Permissions.all()
    for name in names:
        perms.update(**{name: False})
    if not perms.view_channel:
        return discord.Permissions.none()
    if not perms.send_messages:
        perms.update(embed_links=False, attach_files=False, mention_everyone=False)
    return perms


@pytest.mark.parametrize(
    ("denied", "named"),
    [
        (["view_channel"], "**View Channel**"),
        (["view_channel", "send_messages", "embed_links"], "**View Channel**"),
        (["send_messages"], "**Send Messages**"),
        (["embed_links"], "**Embed Links**"),
        (["attach_files"], "**Attach Files**"),
        (["embed_links", "attach_files"], "**Embed Links** and **Attach Files**"),
    ],
)
def test_only_what_is_really_missing_is_named(denied, named):
    here = NS(channel=NS(), permissions=discord.Permissions.all(), app_permissions=without(*denied))
    with pytest.raises(ResolveError) as said:
        _base.check_can_post(here, None, files=True)
    that = "those permissions" if " and " in named else "that permission"
    assert str(said.value) == (
        f"I can't post here: I'm missing {named}. Give the ClashHero role {that} in the channel's "
        "settings, then try again."
    )


def test_a_post_only_needs_what_is_in_it():
    here = NS(channel=NS(), permissions=discord.Permissions.all(), app_permissions=without("attach_files"))
    _base.check_can_post(here, None)  # no picture
    here.app_permissions = without("embed_links", "attach_files")
    _base.check_can_post(here, None, embeds=False)  # plain text
