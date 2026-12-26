"""A member goes over to another clan: from the game's answers to what the log channels say. The clan they
left tells it in one post, whichever read comes first, also around a restart."""

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import permutations
from types import SimpleNamespace as NS

import discord
import pytest
from test_collector import clan_obj, m, player_obj
from test_shutdown import CONFIG

from clashhero.bot import ClashHeroBot
from clashhero.cogs.logs import Logs
from clashhero.services.collector import Collector

LEFT, OLD, NEW, FAR = "#A", "#OLD", "#NEW", "#FAR"


class Message:
    """A message in a channel, as it looks now."""

    def __init__(self, *, content=None, embed=None, view=None, **kwargs):
        self.id, self.content, self.embed, self.view, self.edits = id(self), content, embed.copy(), view, 0

    async def edit(self, *, embed):
        self.embed, self.edits = embed.copy(), self.edits + 1

    @property
    def footer(self) -> str:
        return self.embed.footer.text or ""


class Channel:
    takes = 0.0  # seconds until a message has arrived
    closed = False  # the bot may not post here

    def __init__(self):
        self.posts: list[Message] = []

    async def send(self, **kwargs):
        await asyncio.sleep(self.takes)
        if self.closed:
            raise discord.ClientException("Missing Permissions")
        self.posts.append(Message(**kwargs))
        return self.posts[-1]


class Game:
    """What the Clash API answers."""

    http = None  # nobody signed in

    def __init__(self):
        self.clans, self.players = {}, {}

    def clan(self, tag, name, *members):
        self.clans[tag] = NS(**{**vars(clan_obj(list(members))), "tag": tag, "name": name})

    async def get_clan(self, tag):
        return self.clans[tag]

    async def get_player(self, tag):
        return self.players[tag]


class RunningBot(ClashHeroBot):
    """The real bot from the reads to the posts, on the test's database. The test says when it reads."""

    def __init__(self, db, game, channels):
        super().__init__(CONFIG)
        self.db, self.coc, self.channels = db, game, channels
        self.loop = asyncio.get_running_loop()  # set while signing in to Discord
        self.collector = Collector(self)
        for loop in self.collector._loops:
            loop.start = lambda *a, **k: None

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def run(self):
        await self.add_cog(Logs(self))
        await self.collector.start()
        return self

    async def heard(self):
        """Every listener has done its work."""
        while running := {t for t in asyncio.all_tasks() if t.get_name().startswith("discord.py: on_")}:
            await asyncio.wait(running)

    async def read(self, *what, ago=timedelta(0)):
        """Read clans (by tag) and players, one after the other, within a minute that ends then."""
        for tag in what:
            if tag in self.coc.clans:
                await self.collector._poll_clan(tag, datetime.now(UTC) - ago)
            else:
                await self.collector._poll_player(tag, datetime.now(UTC) - ago)
            await self.heard()
        await self.get_cog("Logs").flush_now()


@pytest.fixture
async def start(db):
    """Starts the bot, again on the same database for a restart."""
    game, channels, jobs = Game(), {1: Channel(), 2: Channel(), 3: Channel()}, []

    async def start() -> RunningBot:
        for job in jobs:
            job.cancel()
        bot = await RunningBot(db, game, channels).run()
        jobs.append(bot.get_cog("Logs").flush_batches)
        return bot

    yield start
    for job in jobs:
        job.cancel()


@pytest.fixture
async def world(db, start):
    """Alice and Bob are in one of the server's two clans, Carl is in the other. Both have a join and leave
    log, the first one in another server too."""
    for guild, clan in ((1, OLD), (1, NEW), (2, OLD)):
        await db.add_guild_clan(guild, clan)
    await db.set_clan_log(1, OLD, "join_leave", 1)
    await db.set_clan_log(1, NEW, "join_leave", 2)
    await db.set_clan_log(2, OLD, "join_leave", 3)
    bot = await start()
    bot.coc.clan(OLD, "Old Clan", m(LEFT, "Alice"), m("#B", "Bob"))
    bot.coc.clan(NEW, "New Clan", m("#Y", "Carl"))
    bot.coc.players[LEFT] = player_obj(clan=NS(tag=OLD, name="Old Clan"))
    await bot.read(OLD, NEW, LEFT)
    return bot


def moves_to(bot, clan_tag, name="New Clan"):
    """In the game, Alice is in another clan now."""
    bot.coc.clan(OLD, "Old Clan", m("#B", "Bob"))
    if clan_tag in bot.coc.clans:
        bot.coc.clan(clan_tag, name, m("#Y", "Carl"), m(LEFT, "Alice"))
    bot.coc.players[LEFT] = player_obj(clan=NS(tag=clan_tag, name=name))


def posts(bot, channel_id=1):
    return bot.channels[channel_id].posts


NEW_CLAN = "Left Old Clan [1/50]\nJoined New Clan (#NEW)"
OWN_CLAN = f"{NEW_CLAN} · one of this server's clans"


@pytest.mark.parametrize("order", [*permutations((OLD, NEW, LEFT))], ids="-".join)
async def test_a_move_is_one_post_whichever_read_comes_first(world, order):
    """The read of the clan she left, of the one she joined, and of her own profile."""
    moves_to(world, NEW)
    await world.read(*order)
    [left] = posts(world)
    assert left.footer == OWN_CLAN
    # Once it's known before the post goes out it is in there from the start: no "(edited)" beside it.
    assert left.edits == (1 if order[0] == OLD else 0)
    [joined] = posts(world, 2)
    assert joined.footer == "Joined New Clan [2/50]"


async def test_the_next_reads_say_nothing_more(world):
    moves_to(world, NEW)
    await world.read(NEW, OLD, LEFT)
    await world.read(OLD, NEW, LEFT)
    assert [len(posts(world, channel)) for channel in (1, 2, 3)] == [1, 1, 1]
    assert posts(world)[0].edits == 0


async def test_only_the_clans_own_server_calls_it_its_own(world):
    moves_to(world, NEW)
    await world.read(NEW, OLD)
    assert [posts(world, channel)[0].footer for channel in (1, 3)] == [OWN_CLAN, NEW_CLAN]


async def test_a_move_found_while_the_post_is_on_its_way_is_added_to_it(world):
    world.channels[1].takes = 0.1
    moves_to(world, NEW)
    await world.collector._poll_clan(OLD, datetime.now(UTC))
    async with asyncio.timeout(5):
        while not posts(world, 3):
            await asyncio.sleep(0.001)
    assert posts(world) == []  # the other server has its post, this one's is still on its way
    await world.read(NEW, LEFT)
    [here], [elsewhere] = posts(world), posts(world, 3)
    assert (here.footer, elsewhere.footer) == (OWN_CLAN, NEW_CLAN)
    assert here.edits == elsewhere.edits == 1


async def test_a_move_found_while_the_bot_looks_for_it(world, monkeypatch):
    """The other clan is read in the moment in which the bot looks up where she is."""
    moves_to(world, NEW)
    look_up = world.db.get_player_row

    async def meanwhile(tag):
        row = await look_up(tag)
        monkeypatch.setattr(world.db, "get_player_row", look_up)
        await world.collector._poll_clan(NEW, datetime.now(UTC))
        await asyncio.sleep(0)
        return row

    monkeypatch.setattr(world.db, "get_player_row", meanwhile)
    await world.read(OLD)
    [left] = posts(world)
    assert (left.footer, left.edits) == (OWN_CLAN, 0)


@pytest.mark.parametrize(("order", "edits"), [((OLD, LEFT), 1), ((LEFT, OLD), 0)])
async def test_a_move_to_a_clan_nobody_follows(world, order, edits):
    moves_to(world, FAR, "Far Clan")
    await world.read(*order)
    [left] = posts(world)
    assert left.footer == "Left Old Clan [1/50]\nJoined Far Clan (#FAR)"
    assert left.edits == edits


async def test_a_clan_known_only_by_its_tag_waits_for_her_own_read(world, db):
    """/link stores the tag of the clan a player is in, not its name. Her own read has it soon."""
    moves_to(world, FAR, "Far Clan")
    await db.store_player_row(LEFT, {"name": "Alice", "clan_tag": FAR}, "x")
    await world.read(OLD)
    [left] = posts(world)
    assert left.footer == "Left Old Clan [1/50]"
    assert LEFT in await world.collector.player_tags_to_poll()
    await world.read(LEFT)
    assert left.footer == "Left Old Clan [1/50]\nJoined Far Clan (#FAR)"
    assert len(posts(world)) == 1


# ------------------------------------------------------------------ the bot restarts in between


@pytest.mark.parametrize("order", [(NEW, LEFT), (LEFT, NEW)], ids="-".join)
async def test_a_move_found_after_a_restart_is_one_post_of_its_own(world, start, order):
    """The bot doesn't know the message of the leave any more. The post looks like the others: the badge of
    the clan she left and its name below."""
    moves_to(world, NEW)
    await world.read(OLD)
    bot = await start()
    await bot.read(*order)
    left, moved = posts(bot)
    assert (left.footer, left.edits) == ("Left Old Clan [1/50]", 0)
    assert "Left **Old Clan** · now in **[New Clan](" in moved.embed.description
    assert "one of this server's clans" in moved.embed.description
    assert (moved.footer, moved.embed.footer.icon_url) == ("Old Clan", "u")
    assert moved.embed.title == "Alice (#A)" and moved.view.children[0].label == "Profile"


async def test_who_left_just_before_a_restart_is_still_followed(world, start):
    """Nobody follows the clan she went to, so only her own profile tells."""
    moves_to(world, FAR, "Far Clan")
    await world.read(OLD)
    bot = await start()
    assert LEFT in await bot.collector.player_tags_to_poll()
    await bot.read(LEFT)
    assert "now in **[Far Clan](" in posts(bot)[1].embed.description
    assert LEFT not in await bot.collector.player_tags_to_poll()


async def test_who_left_long_before_a_restart_isnt_followed(world, start):
    moves_to(world, FAR, "Far Clan")
    await world.read(OLD, ago=timedelta(minutes=16))
    bot = await start()
    assert LEFT not in await bot.collector.player_tags_to_poll()


async def test_who_came_back_before_a_restart_isnt_followed(world, start):
    moves_to(world, FAR, "Far Clan")
    await world.read(OLD)
    world.coc.clan(OLD, "Old Clan", m(LEFT, "Alice"), m("#B", "Bob"))
    await world.read(OLD)
    bot = await start()
    assert await bot.get_cog("Logs")._recent_leavers() == set()


@pytest.mark.parametrize("before", [(OLD, NEW), (NEW, OLD)], ids="-".join)
async def test_a_move_told_before_a_restart_isnt_told_again_after_it(world, start, before):
    moves_to(world, NEW)
    await world.read(*before)
    bot = await start()
    await bot.read(LEFT, OLD, NEW)
    [left] = posts(bot)
    assert left.footer == OWN_CLAN


@pytest.mark.parametrize(
    ("clan_tag", "name", "before"), [(NEW, "New Clan", NEW), (FAR, "Far Clan", LEFT)], ids=["own", "other"]
)
async def test_a_leave_found_after_a_restart_names_the_clan_found_before_it(
    world, start, clan_tag, name, before
):
    moves_to(world, clan_tag, name)
    await world.read(before)
    bot = await start()
    await bot.read(OLD, LEFT)
    [left] = posts(bot)
    assert f"\nJoined {name} ({clan_tag})" in left.footer and left.edits == 0


async def test_a_move_found_long_after_it_happened_says_so(world, start):
    """The bot was off for hours after the leave was posted: the post of its own isn't news."""
    moves_to(world, NEW)
    await world.read(OLD, ago=timedelta(hours=5))
    bot = await start()
    bot.collector._player_seen[LEFT] = datetime.now(UTC) - timedelta(hours=5)
    await bot.read(LEFT)
    moved = posts(bot)[1].embed
    assert "Some time between" in moved.description and moved.timestamp is None


# ------------------------------------------------------------------ what else can happen


async def test_a_leave_without_a_log_is_not_followed(world, db):
    await db.set_clan_log(1, OLD, "join_leave", None)
    await db.set_clan_log(2, OLD, "join_leave", None)
    moves_to(world, NEW)
    await world.read(OLD)
    assert await world.get_cog("Logs")._recent_leavers() == set()


async def test_a_second_move_doesnt_change_the_first_post(world):
    """Alice goes on to a third clan within minutes. The old clan's log said where she went from there."""
    moves_to(world, NEW)
    await world.read(OLD, NEW, LEFT)
    moves_to(world, FAR, "Far Clan")
    world.coc.clan(NEW, "New Clan", m("#Y", "Carl"))
    await world.read(NEW, LEFT)
    assert [p.footer for p in posts(world)] == [OWN_CLAN]
    assert [p.footer for p in posts(world, 2)] == [
        "Joined New Clan [2/50]",
        "Left New Clan [1/50]\nJoined Far Clan (#FAR)",
    ]


async def leaves_and_comes_back(bot):
    """Alice leaves, is in no clan for a minute and then back."""
    moves_to(bot, FAR)
    bot.coc.players[LEFT] = player_obj(clan=None)
    await bot.read(OLD, LEFT)
    bot.coc.clan(OLD, "Old Clan", m(LEFT, "Alice"), m("#B", "Bob"))
    bot.coc.players[LEFT] = player_obj(clan=NS(tag=OLD, name="Old Clan"))
    await bot.read(OLD, LEFT)


async def test_coming_back_is_no_move(world):
    await leaves_and_comes_back(world)
    assert [p.footer for p in posts(world)] == ["Left Old Clan [1/50]", "Joined Old Clan [2/50]"]


@pytest.mark.parametrize("order", [(NEW, OLD), (OLD, NEW), (LEFT, OLD)], ids="-".join)
async def test_leaving_again_after_coming_back(world, order):
    """The first leave post isn't about where she went the second time."""
    await leaves_and_comes_back(world)
    moves_to(world, NEW)
    await world.read(*order)
    first, back, second = posts(world)
    assert (first.footer, first.edits) == ("Left Old Clan [1/50]", 0)
    assert back.footer == "Joined Old Clan [2/50]"
    assert second.footer == OWN_CLAN


async def test_a_stay_too_short_for_the_clans_read(world):
    """Only her own profile was read while she was in the server's other clan. That clan's log hears of it,
    as it always did."""
    moves_to(world, NEW)
    await world.read(OLD, LEFT)
    moves_to(world, FAR, "Far Clan")
    world.coc.clan(NEW, "New Clan", m("#Y", "Carl"))
    await world.read(NEW, LEFT)
    assert [p.footer for p in posts(world)] == [OWN_CLAN]
    [moved] = posts(world, 2)
    assert "Left **New Clan** · now in **[Far Clan](" in moved.embed.description


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
async def test_going_on_from_a_clan_without_a_log(world, start, db, restart):
    """The log of the clan before that one said where she went from there."""
    await db.set_clan_log(1, NEW, "join_leave", None)
    moves_to(world, NEW)
    await world.read(OLD, NEW)
    moves_to(world, FAR, "Far Clan")
    world.coc.clan(NEW, "New Clan", m("#Y", "Carl"))
    await world.read(NEW)
    bot = await start() if restart else world
    assert LEFT not in await bot.get_cog("Logs")._recent_leavers()
    if not restart:
        await bot.read(LEFT)  # it said that she is in Old Clan until now
    assert [p.footer for p in posts(world)] == [OWN_CLAN]


async def test_a_leave_the_channel_didnt_take(world):
    """No post about where somebody went whose leave wasn't there."""
    world.channels[1].closed = world.channels[3].closed = True
    moves_to(world, NEW)
    await world.read(OLD)
    world.channels[1].closed = world.channels[3].closed = False
    await world.read(NEW, LEFT)
    assert posts(world) == posts(world, 3) == []
