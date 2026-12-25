"""Discord in trouble: it answers with errors, drops connections or doesn't answer, for a second or
for hours. Posts arrive once and in time, or not at all when they're old news by then."""

import asyncio
import gc
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import aiohttp
import discord
import pytest
from test_cwl_bases_service import LINEUP, add_bases, attack, event, rows_by_tag
from test_cwl_bases_service import war as cwl_war
from test_push_flows import OVER, world
from test_roster_flows import FakeGuild

from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.cogs import _push_views, _roster_views, flags
from clashhero.cogs import autoboards as autoboards_cog
from clashhero.cogs import legends as legends_cog
from clashhero.cogs import logs as logs_cog
from clashhero.cogs import reminders as reminders_cog
from clashhero.cogs import rosters as rosters_cog
from clashhero.events import DonationsChanged, LegendBattle, MaintenanceChanged, PlayerClanChanged
from clashhero.repos import autoboards as autoboards_repo
from clashhero.repos import bases as bases_repo
from clashhero.repos import cwl_bases
from clashhero.repos import legends as legends_repo
from clashhero.repos import reminders as R
from clashhero.repos import rosters as rosters_repo
from clashhero.services import outbox
from clashhero.utils.seasons import game_season

HERE, THERE = 5, 6  # channels


def trouble(status=503):
    return discord.DiscordServerError(NS(status=status, reason="Service Unavailable", headers={}), "")


def refused():
    return discord.Forbidden(NS(status=403, reason="Forbidden", headers={}), "Missing Permissions")


class Place:
    """A channel, or somebody's direct messages: takes a post when Discord does."""

    def __init__(self, app, place_id):
        self.app, self.id = app, place_id
        self.tries = []  # when, and the post's nonce
        self.posts = []
        self.edits = []  # when
        self.gone = []  # the messages the bot deleted
        self.missing = set()  # the messages somebody else deleted
        self.deleted = set()  # the nonces of posts that were deleted a moment ago

    def get_partial_message(self, message_id):
        async def edit(**kw):
            if error := await self.app.answer(self.id):
                raise error
            if message_id in self.missing:
                raise discord.NotFound(NS(status=404, reason="Not Found", headers={}), "Unknown Message")
            self.edits.append(self.app.clock())

        async def delete():
            self.gone.append(message_id)

        return NS(edit=edit, delete=delete)

    async def send(self, **kw):
        self.tries.append((self.app.clock(), kw.get("nonce")))
        lost = await self.app.answer(self.id)
        if kw.get("nonce") in self.deleted:
            raise discord.NotFound(NS(status=404, reason="Not Found", headers={}), "Unknown Message")
        lately = [m for m in self.posts if m.at > self.app.clock() - 300]
        known = next((m for m in lately if None is not m.nonce == kw.get("nonce")), None)
        if known is None:  # Discord posts one nonce once "in the past few minutes"
            known = NS(id=len(self.posts) + 100, at=self.app.clock(), nonce=kw.get("nonce"), sent=kw)
            self.posts.append(known)
        if lost:
            raise lost
        return known

    @property
    def said(self):
        return [m.sent.get("content") or m.sent["embed"].title for m in self.posts]


class App:
    """The bot and a pretend Discord. ``faults``: what goes wrong with the next requests, in turn;
    ``away``: until when every request fails (for all, or only for the places in ``only``; with
    ``loses``, what it answers with an error is posted all the same). ``takes``: seconds until it
    answers; ``most`` requests were under way at the same time, ``cut_off`` of them were broken off."""

    user = NS(id=9)

    def __init__(self, db=None, clock=lambda: 0.0):
        self.db, self.clock = db, clock
        self.places = {}
        self.faults = []
        self.away = 0.0
        self.only = None
        self.loses = False
        self.takes = 0.0
        self.open = self.most = self.cut_off = 0

    def place(self, place_id):
        return self.places.setdefault(place_id, Place(self, place_id))

    get_channel = get_user = place

    async def fetch_channel(self, place_id):
        if error := await self.answer(place_id):
            raise error
        return self.place(place_id)

    fetch_user = fetch_channel

    def get_guild(self, _):
        return None

    async def answer(self, place_id):
        fault = self.faults.pop(0) if self.faults else None
        if fault is None and self.clock() < self.away and (self.only is None or place_id in self.only):
            fault = ("lost", trouble(502)) if self.loses else trouble()
        self.open += 1
        self.most = max(self.most, self.open)
        try:
            await asyncio.sleep(3600 if fault == "no answer" else self.takes)
        except asyncio.CancelledError:
            self.cut_off += 1
            raise
        finally:
            self.open -= 1
        if isinstance(fault, tuple):  # ("lost", error): posted, but the answer never came
            return fault[1]
        if fault not in (None, "no answer"):
            raise fault
        return None


# ------------------------------------------------------------------ any post


@pytest.mark.parametrize(
    "error",
    [
        trouble(500),
        trouble(503),
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientConnectionError("Cannot connect"),
        TimeoutError(),
        ConnectionResetError(),
    ],
    ids=lambda e: type(e).__name__ + str(getattr(e, "status", "")),
)
async def test_a_post_discord_couldnt_take_is_sent_a_moment_later(quick_clock, error):
    app = App(clock=quick_clock)
    app.faults = [error]
    message = await outbox.send_to_channel(app, HERE, content="hi")
    assert message is app.place(HERE).posts[0] and app.place(HERE).said == ["hi"]
    app.faults = [error]
    assert await outbox.send_dm(app, 1, embed=discord.Embed(title="hey"))
    assert app.place(1).said == ["hey"]


async def test_a_post_whose_answer_got_lost_isnt_posted_twice(quick_clock):
    app = App(clock=quick_clock)
    app.faults = [("lost", aiohttp.ServerDisconnectedError()), ("lost", trouble(504))]
    await outbox.send_to_channel(app, HERE, content="hi")
    await outbox.send_to_channel(app, HERE, content="hi")  # the same words again are another post
    assert app.place(HERE).said == ["hi", "hi"]
    assert [nonce for _, nonce in app.place(HERE).tries].count(app.place(HERE).posts[0].nonce) == 3


async def test_looking_up_a_channel_or_a_person_is_tried_again_too(quick_clock):
    class NothingCached(App):
        def get_channel(self, _):
            return None

        get_user = get_channel

        async def fetch_channel(self, place_id):
            await self.answer(place_id)
            return self.place(place_id)

        fetch_user = fetch_channel

    app = NothingCached(clock=quick_clock)
    app.faults = [trouble()]
    await outbox.send_to_channel(app, HERE, content="hi")
    app.faults = [aiohttp.ClientConnectionError()]
    assert await outbox.send_dm(app, 1, embed=discord.Embed(title="hey"))
    assert app.place(HERE).said == ["hi"] and app.place(1).said == ["hey"]


async def test_a_try_without_an_answer_is_followed_by_another(quick_clock):
    app = App(clock=quick_clock)
    app.faults = ["no answer"]
    start = quick_clock()
    await outbox.send_to_channel(app, HERE, content="hi")
    assert app.place(HERE).said == ["hi"] and app.place(HERE).posts[0].at - start < 70
    # It isn't broken off: discord.py may be waiting for a global rate limit to pass, and would hold back
    # every request from then on.
    assert app.cut_off == 0


async def test_an_ordinary_post_is_given_up_after_about_two_minutes(quick_clock, caplog):
    app = App(clock=quick_clock)
    start, app.away = quick_clock(), quick_clock() + 1800
    assert await outbox.send_to_channel(app, HERE, content="hi") is None
    assert 60 < quick_clock() - start < 130
    assert [r.levelname for r in caplog.records if "Could not send" in r.message] == ["WARNING"]


async def test_posts_dont_pile_up_while_discord_is_away(quick_clock):
    app = App(clock=quick_clock)
    start, app.away = quick_clock(), quick_clock() + 3600
    waiting, most = set(), 0
    for n in range(186):  # one every twenty seconds, the last ones once it's back
        task = asyncio.create_task(outbox.send_to_channel(app, HERE, content=str(n)))
        waiting.add(task)
        task.add_done_callback(waiting.discard)
        await asyncio.sleep(20)
        most = max(most, len(waiting))
    await asyncio.gather(*waiting)
    assert most < 12  # those of three minutes or so, no matter how long it takes
    arrived = [int(text) for text in app.place(HERE).said]
    assert arrived == list(range(arrived[0], 186)) and 173 < arrived[0] < 180  # the last two minutes'
    assert quick_clock() - start < 3800


async def test_posts_dont_pile_up_while_discord_doesnt_answer_at_all(quick_clock):
    app = App(clock=quick_clock)
    app.takes = 3600
    waiting, most = set(), 0
    for n in range(600):  # twenty minutes, one every two seconds, each in another channel
        task = asyncio.create_task(outbox.send_to_channel(app, n, content="hi"))
        waiting.add(task)
        task.add_done_callback(waiting.discard)
        await asyncio.sleep(2)
        most = max(most, len(waiting))
    assert most < 120  # those of three or four minutes
    await asyncio.gather(*waiting)


async def test_a_post_that_waited_for_its_turn_is_still_tried_again(quick_clock):
    app = App(clock=quick_clock)
    app.takes = 5  # seconds each: the last one has its turn after more than two minutes
    app.faults = [None] * 29 + [trouble()]
    await asyncio.gather(*(outbox.send_to_channel(app, HERE, content=str(n)) for n in range(30)))
    assert len(app.place(HERE).posts) == 30


async def test_posts_for_many_servers_dont_all_go_out_at_the_same_time(quick_clock):
    app = App(clock=quick_clock)
    app.takes = 0.2
    await outbox.send_all(outbox.send_to_channel(app, n, content="hi") for n in range(200))
    assert sum(len(place.posts) for place in app.places.values()) == 200
    assert app.most <= 25  # Discord takes 50 requests a second


async def test_posts_that_discord_holds_up_dont_hold_up_another_servers(quick_clock):
    app = App(clock=quick_clock)
    app.takes = 30  # discord.py waits inside a try for as long as a rate limit lasts
    held_up = asyncio.gather(*(outbox.send_dm(app, 100 + n, embed=news()) for n in range(60)))
    await asyncio.sleep(1)
    app.takes, start = 0.2, quick_clock()
    await outbox.send_to_channel(app, HERE, content="hi")
    assert quick_clock() - start < 5
    assert await held_up == [True] * 60


async def test_a_try_that_fails_after_it_was_given_up_leaves_nothing_in_the_log(quick_clock, caplog):
    app = App(clock=quick_clock)
    gc.collect()  # what earlier tests left behind says so now
    caplog.clear()

    class Slow(Place):
        async def send(self, **kw):
            await asyncio.sleep(300)  # as aiohttp, when Discord doesn't answer
            raise TimeoutError

    app.places[HERE] = Slow(app, HERE)
    await outbox.send_to_channel(app, HERE, content="hi")
    await asyncio.sleep(600)
    gc.collect()
    assert "never retrieved" not in caplog.text


async def test_posts_held_up_by_rate_limits_all_arrive(quick_clock):
    app = App(clock=quick_clock)
    limit = discord.HTTPException(NS(status=429, reason="", headers={"Retry-After": "90"}), "")
    app.faults = [limit, limit]
    await asyncio.gather(*(outbox.send_to_channel(app, HERE, content=str(n)) for n in range(3)))
    assert app.place(HERE).said == ["0", "1", "2"] and app.place(HERE).posts[0].at > 170


# ------------------------------------------------------------------ posts that go out once


def news(title="Reminder"):
    return discord.Embed(title=title)


async def test_a_post_that_goes_out_once_is_left_for_later_while_discord_is_away(quick_clock):
    app = App(clock=quick_clock)
    start, app.away = quick_clock(), quick_clock() + 60
    with pytest.raises(outbox.Undelivered):
        await outbox.send_to_channel(app, HERE, content="hi", once="reminder:1")
    with pytest.raises(outbox.Undelivered):
        await outbox.send_dm(app, 1, embed=news(), once="reminder:2")
    assert quick_clock() - start < 30  # soon: whoever sends them has others to send


async def test_a_later_attempt_at_the_same_post_is_known_to_discord(quick_clock):
    app = App(clock=quick_clock)
    app.faults = [("lost", trouble(504))] * 10  # it arrives, but every answer gets lost
    for _ in range(3):
        with pytest.raises(outbox.Undelivered):
            await outbox.send_to_channel(app, HERE, content="hi", once="reminder:1")
    app.faults = []
    assert await outbox.send_to_channel(app, HERE, content="hi", once="reminder:1")
    assert app.place(HERE).said == ["hi"]
    await outbox.send_to_channel(app, HERE, content="hi", once="reminder:2")
    await outbox.send_to_channel(app, THERE, content="hi", once="reminder:1")  # the same one elsewhere
    assert app.place(HERE).said == ["hi", "hi"] and app.place(THERE).said == ["hi"]
    nonces = {nonce for place in app.places.values() for _, nonce in place.tries}
    assert len(nonces) == 3 and all(len(str(nonce)) <= 25 for nonce in nonces)  # Discord's limit


async def keep_sending(send, minutes):
    """``send`` a post that goes out once, every minute until Discord has taken it."""
    for _ in range(minutes):
        try:
            return await send()
        except outbox.Undelivered:
            await asyncio.sleep(60)


ONCE = [
    lambda app: outbox.send_to_channel(app, HERE, content="hi", once="reminder:1"),
    lambda app: outbox.send_dm(app, HERE, embed=news("hi"), once="reminder:1"),
]


@pytest.mark.parametrize("send", ONCE, ids=["channel", "person"])
async def test_a_post_isnt_repeated_while_discord_takes_it_but_fails_at_everything(quick_clock, send):
    app = App(clock=quick_clock)
    start, app.away, app.loses = quick_clock(), quick_clock() + 3600, True
    assert await keep_sending(lambda: send(app), 90)
    # It can't know that the first one arrived, so there's one more once Discord is back.
    first, again = app.place(HERE).posts
    assert first.at - start < 1 and 0 <= again.at - app.away < 80


async def test_a_channel_that_cant_be_looked_up_still_gets_the_post(quick_clock):
    app = App(clock=quick_clock)

    async def refuse(_):
        raise refused()

    app.fetch_channel, app.faults = refuse, [trouble()]
    assert await outbox.send_to_channel(app, HERE, content="hi", once="reminder:1")


async def test_a_post_with_a_name_is_known_to_discord_but_not_left_for_later(quick_clock):
    """Its sender may start over after a restart, and doesn't come back with it after trouble."""
    app = App(clock=quick_clock)
    for _ in range(2):
        await outbox.send_to_channel(app, HERE, content="hi", known_as="reminder:1 page 2")
    assert app.place(HERE).said == ["hi"]
    start, app.away = quick_clock(), quick_clock() + 1800
    assert await outbox.send_to_channel(app, HERE, content="hi", known_as="reminder:1 page 3") is None
    assert 60 < quick_clock() - start < 130  # like any other post


async def test_a_post_that_is_refused_isnt_left_for_later(quick_clock):
    app = App(clock=quick_clock)
    app.faults = [refused(), refused()]
    assert await outbox.send_to_channel(app, HERE, content="hi", once="reminder:1") is None
    assert not await outbox.send_dm(app, 1, embed=news(), once="reminder:2")
    assert len(app.place(HERE).tries) == len(app.place(1).tries) == 1


async def test_no_try_is_made_once_a_post_is_of_no_use(quick_clock):
    app = App(clock=quick_clock)
    app.away = quick_clock() + 60
    over = datetime.now(UTC) + timedelta(seconds=40)
    start = quick_clock()
    assert await outbox.send_to_channel(app, HERE, content="hi", until=over) is None
    # discord.py itself goes on with a try for up to 25 seconds, so the last one starts well before.
    assert 0 < max(at for at, _ in app.place(HERE).tries) - start < 15
    app.away = 0.0
    assert await outbox.send_to_channel(app, THERE, content="hi", until=datetime.now(UTC)) is None
    assert not app.place(HERE).posts and not app.place(THERE).tries


async def test_a_post_is_sent_even_shortly_before_its_of_no_use(quick_clock):
    app = App(clock=quick_clock)
    soon = datetime.now(UTC) + timedelta(seconds=10)
    assert await outbox.send_to_channel(app, HERE, content="hi", until=soon)


# ------------------------------------------------------------------ a clan's log in several servers


async def follow(db, *channels, log_type="join_leave", **options):
    for guild_id, channel in enumerate(channels, 1):
        await db.set_clan_log(guild_id, "#C", log_type, channel, **options)


async def test_one_servers_channel_doesnt_hold_up_the_others(db, quick_clock):
    await follow(db, HERE, THERE)
    app = App(db, quick_clock)
    start, app.away, app.only = quick_clock(), quick_clock() + 60, {HERE}
    posts = await outbox.send_clan_log(app, "#C", "join_leave", news("Joined"))
    assert app.place(THERE).posts[0].at - start < 1
    assert [target["channel_id"] for target, _, _ in posts] == [HERE, THERE]


async def test_one_servers_error_doesnt_cost_the_others_their_post(db, quick_clock, caplog):
    await follow(db, HERE, THERE)
    app = App(db, quick_clock)
    app.faults = [ValueError("a surprise")]
    posts = await outbox.send_clan_log(app, "#C", "join_leave", news("Joined"))
    assert [target["channel_id"] for target, _, _ in posts] == [THERE]
    assert "join_leave" in caplog.text and "#C" in caplog.text


async def test_a_clan_log_goes_again_only_where_discord_couldnt_take_it(db, quick_clock):
    await follow(db, HERE, THERE, log_type="legend_daily", ping_role_id=9, color=0x123456)
    app = App(db, quick_clock)
    app.away, app.only = quick_clock() + 60, {HERE}
    with pytest.raises(outbox.Undelivered) as missed:
        await outbox.send_clan_log(app, "#C", "legend_daily", news("Day"), once="day")
    assert missed.value.channels == [HERE]
    app.away = 0.0
    await outbox.send_clan_log(app, "#C", "legend_daily", news("Day"), once="day", only=[HERE])
    assert app.place(HERE).said == app.place(THERE).said == ["<@&9>"]  # said once in each, with its role
    assert app.place(HERE).posts[0].sent["embed"].color.value == 0x123456


# ------------------------------------------------------------------ the logs of a minute


@pytest.fixture
async def logs(db, quick_clock):
    """The logs, with a donation in two clans, and upgrades in one of them, to be posted."""
    cog = logs_cog.Logs(App(db, quick_clock))
    for clan, channel in (("#C", HERE), ("#D", THERE)):
        for log_type in ("donations", "upgrades"):
            await db.set_clan_log(1, clan, log_type, channel)
        await cog.on_clash_donations(DonationsChanged(clan, "Clan", "#A", "Alice", 5, 0))
    cog._upgrades["#D"]["#A"] = ("Alice", 16, {("hero", "Archer Queen"): (70, 71)})
    return cog


async def test_trouble_in_one_channel_doesnt_hold_up_the_other_clans_logs(logs, quick_clock):
    app = logs.bot
    start, app.away, app.only = quick_clock(), quick_clock() + 60, {HERE}
    await logs.flush_now()
    assert [m.at - start < 5 for m in app.place(THERE).posts] == [True, True]
    assert len(app.place(HERE).posts) == 1


async def test_trouble_in_one_channel_doesnt_hold_up_the_next_minutes_logs(logs, quick_clock):
    app = logs.bot
    app.away, app.only = quick_clock() + 90, {HERE}
    for posts in (2, 3):
        async with asyncio.timeout(60):  # after which the next minute is over, too
            await logs.flush_batches()
        await asyncio.sleep(5)
        assert (len(app.place(HERE).posts), len(app.place(THERE).posts)) == (0, posts)
        await logs.on_clash_donations(DonationsChanged("#D", "Clan", "#A", "Alice", 5, 0))
    await asyncio.sleep(120)
    assert len(app.place(HERE).posts) == 1  # it's still tried again there


async def test_trouble_in_one_channel_doesnt_cost_the_others_the_last_minute(logs, quick_clock):
    """The bot stops while a channel still holds up a post of the minute before."""
    app = logs.bot
    app.away, app.only = quick_clock() + 3600, {HERE}
    before = asyncio.create_task(logs.flush_batches())
    await asyncio.sleep(5)
    await logs.on_clash_donations(DonationsChanged("#D", "Clan", "#A", "Alice", 5, 0))
    began = quick_clock()
    await logs.cog_unload()
    assert len(app.place(THERE).posts) == 3 and quick_clock() - began < 5
    before.cancel()


async def test_a_surprise_in_one_clans_log_doesnt_cost_the_others_theirs(logs, monkeypatch):
    real = logs_cog.E.donations_embed

    def broken_for_one(name, clan_tag, *args, **kw):
        if clan_tag == "#C":
            raise ValueError("a surprise")
        return real(name, clan_tag, *args, **kw)

    monkeypatch.setattr(logs_cog.E, "donations_embed", broken_for_one)
    await logs.flush_now()
    assert len(logs.bot.place(THERE).posts) == 2


async def test_every_server_hears_about_maintenance_whatever_happens_in_another(db, quick_clock):
    app = App(db, quick_clock)
    for guild, channel in ((1, HERE), (2, THERE), (3, 7)):
        await db.set_server_log(guild, "maintenance", channel)
    start, app.away, app.only = quick_clock(), quick_clock() + 60, {HERE}
    app.faults = [None, ValueError("a surprise")]
    await logs_cog.Logs(app).on_clash_maintenance(MaintenanceChanged(True, datetime.now(UTC)))
    assert len(app.place(7).posts) == 1 and app.place(7).posts[0].at - start < 1
    assert len(app.place(HERE).posts) == 1 and app.place(THERE).posts == []


async def test_a_leave_post_that_cant_be_edited_doesnt_cost_the_other_servers_theirs(db, quick_clock):
    await follow(db, HERE, THERE)
    app = App(db, quick_clock)
    cog = logs_cog.Logs(app)
    posts = await outbox.send_clan_log(app, "#C", "join_leave", news("Left"))
    edited = []
    for (_, message, _), error in zip(posts, (aiohttp.ServerDisconnectedError(), None), strict=True):

        async def edit(embed, error=error):
            if error:
                raise error
            edited.append(embed)

        message.edit = edit
    leave = logs_cog.LeavePost("#C", datetime.now(UTC), posts=posts)
    await cog._add_new_clan(leave, PlayerClanChanged("#A", "Alice", "#C", "#D", "Dragons"))
    assert len(edited) == 1  # and where it couldn't be added, the move is a post of its own
    assert len(app.place(HERE).posts) == 2 and len(app.place(THERE).posts) == 1


# ------------------------------------------------------------------ channels that refuse posts


async def test_a_channel_that_refuses_posts_is_named_in_the_log_once_a_day(db, quick_clock, caplog):
    await follow(db, HERE)
    app = App(db, quick_clock)
    app.faults = [refused() for _ in range(3)]
    for _ in range(3):
        await outbox.send_clan_log(app, "#C", "join_leave", news("Joined"))
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert "join_leave log of #C" in lines[0] and "server 1" in lines[0] and "Missing Permissions" in lines[0]


async def test_a_long_outage_doesnt_fill_the_log(db, quick_clock, caplog):
    caplog.set_level("INFO")
    await db.upsert_live_message(1, "war_embed", "#C", HERE, 7)
    (row,) = await db.live_messages("war_embed")
    app = App(db, quick_clock)
    app.away = quick_clock() + 3600
    for _ in range(30):  # a reminder and a live message, every minute
        with pytest.raises(outbox.Undelivered):
            await outbox.send_to_channel(app, HERE, content="hi", what="reminder", once="reminder:1")
        await outbox.update_live_message(app, row, embeds=[news()])
    assert len(caplog.records) < 4 and "reminder" in caplog.text and "503" in caplog.text


@pytest.mark.parametrize(("error", "lines"), [(refused, 1), (trouble, 0)], ids=["refused", "away"])
async def test_a_post_that_cant_be_kept_up_to_date_doesnt_fill_the_log(
    db, clock, quick_clock, caplog, roster, error, lines
):
    app = App(db, quick_clock)
    boards = autoboards_cog.Autoboards(app)
    await board(db, clock, autoboards_repo.Schedule("live", interval_minutes=15), channel=11)
    await boards.board_loop.coro(boards)
    await rosters_repo.update_roster(db, roster, channel_id=12, message_id=7)
    for channel, keep_up in (
        (11, lambda: boards.board_loop.coro(boards)),
        (12, lambda: _roster_views.refresh_posts(app, clock())),
        (13, lambda: _push_views._edit(app, (1, "standings"), 13, 7, [news()])),
    ):
        caplog.clear()
        app.faults = [error() for _ in range(99)]
        await every_minute(clock, 45, keep_up, step=5)
        assert len(app.faults) <= 97 and not app.place(channel).edits
        assert len(caplog.records) == lines, caplog.text


# ------------------------------------------------------------------ live messages


async def test_a_live_message_survives_a_channel_that_cant_be_looked_up(db, quick_clock):
    class NothingCached(App):
        def get_channel(self, _):
            return None

        async def fetch_channel(self, _):
            raise trouble()

    await db.upsert_live_message(1, "war_embed", "#C", HERE, 7)
    (row,) = await db.live_messages("war_embed")
    await outbox.update_live_message(NothingCached(db, quick_clock), row, embeds=[news()])
    assert len(await db.live_messages("war_embed")) == 1


async def test_a_live_message_whose_answer_got_lost_isnt_posted_twice(db, quick_clock):
    await db.upsert_live_message(1, "war_embed", "#C", HERE, None)
    app = App(db, quick_clock)
    app.faults = [("lost", trouble(504))]
    for _ in range(4):  # every ten minutes
        (row,) = await db.live_messages("war_embed")
        await outbox.update_live_message(app, row, embeds=[news()])
        await asyncio.sleep(600)
    (row,) = await db.live_messages("war_embed")
    assert len(app.place(HERE).posts) == 1 and row["message_id"] == app.place(HERE).posts[0].id


async def test_a_deleted_live_message_whose_answer_got_lost_isnt_posted_twice(db, quick_clock):
    """Each round asks for the old one first, as long as nobody knows that it's gone."""
    await db.upsert_live_message(1, "war_embed", "#C", HERE, 7)
    app = App(db, quick_clock)
    here = app.place(HERE)
    here.missing = {7}  # somebody deleted it
    app.faults = [None, *[("lost", trouble(504))] * 12]  # it's told so, then nothing for a round
    for _ in range(2):  # every two minutes
        (row,) = await db.live_messages("war_embed")
        await outbox.update_live_message(app, row, embeds=[news()])
        await asyncio.sleep(120)
        app.faults = []
    (row,) = await db.live_messages("war_embed")
    [post] = here.posts
    assert row["message_id"] == post.id


async def test_a_live_message_refreshed_twice_at_the_same_time_is_posted_once(db, quick_clock):
    """Somebody sets it up, and in the same second there's news."""
    await db.upsert_live_message(1, "war_embed", "#C", HERE, None)
    (row,) = await db.live_messages("war_embed")
    app = App(db, quick_clock)
    app.takes = 1
    await asyncio.gather(*(outbox.update_live_message(app, row, embeds=[news()]) for _ in range(3)))
    (row,) = await db.live_messages("war_embed")
    [post] = app.place(HERE).posts
    assert row["message_id"] == post.id and not app.place(HERE).gone


async def test_a_live_message_set_up_again_at_once_is_there_again(db, quick_clock):
    app = App(db, quick_clock)
    here = app.place(HERE)
    for _ in range(3):  # set up, taken away, set up again
        here.deleted = {m.nonce for m in here.posts}
        await db.upsert_live_message(1, "war_embed", "#C", HERE, None)
        (row,) = await db.live_messages("war_embed")
        await outbox.update_live_message(app, row, embeds=[news()])
        (row,) = await db.live_messages("war_embed")
        assert row["message_id"] == here.posts[-1].id
    assert len(here.posts) == 3


async def test_a_live_message_isnt_repeated_while_discord_takes_it_but_fails(db, clock, quick_clock):
    await db.upsert_live_message(1, "war_embed", "#C", HERE, None)
    app = App(db, quick_clock)
    app.away, app.loses = quick_clock() + 3600, True
    for _ in range(45):  # every two minutes
        (row,) = await db.live_messages("war_embed")
        await outbox.update_live_message(app, row, embeds=[news()])
        await asyncio.sleep(120)
    assert len(app.place(HERE).posts) == 2 and app.place(HERE).edits


# ------------------------------------------------------------------ the bot's own rounds

START = datetime(2026, 12, 10, 12, tzinfo=UTC)


@pytest.fixture
def clock(quick_clock, monkeypatch):
    """The time of day the bot sees, running with the quick clock. ``clock.set`` moves it."""

    class Clock:
        def set(self, now):
            self.start = now - timedelta(seconds=quick_clock())

        def __call__(self):
            return self.start + timedelta(seconds=quick_clock())

    clock = Clock()
    clock.set(START)
    for module in (outbox, reminders_cog, legends_cog, autoboards_cog, rounds):
        monkeypatch.setattr(module, "_now", clock)
    return clock


async def every_minute(clock, minutes, *rounds, step=1):
    """Run each of ``rounds`` once a minute (or every ``step`` minutes), as the bot's loops do, for so
    many minutes."""
    end = clock() + timedelta(minutes=minutes)
    while clock() < end:
        began = clock()
        for one in rounds:
            await one()
        await asyncio.sleep(max(0.0, 60 * step - (clock() - began).total_seconds()))


async def war(db, clan, ends_at):
    """A war with one attack left for Alice."""
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, attacks_per_member, end_time) "
        "VALUES (?, 'random', 'inWar', ?, 2, ?)",
        (clan, ends_at.isoformat(), ends_at.isoformat()),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, '#A', 'Alice', 16, 1, 0)",
        (war_id,),
    )


async def remind(db, clan, channel, seconds=3600):
    await db.add_guild_clan(1, clan)
    return await R.create_reminder(db, 1, "war", [clan], seconds, "Attack!", channel, False, 9)


async def test_a_reminder_discord_couldnt_take_arrives_once_it_can(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = reminders_cog.Reminders(app)
    await war(db, "#C", START + timedelta(minutes=50))
    await remind(db, "#C", HERE)
    app.away = quick_clock() + 1800
    await every_minute(clock, 45, lambda: cog.reminder_loop.coro(cog))
    assert len(app.place(HERE).posts) == 1
    assert app.place(HERE).posts[0].at - app.away < 80


async def test_a_reminder_for_two_clans_stays_one_post_through_it_all(db, clock, quick_clock):
    """Discord can't take it for a while, and then its answers get lost: both clans are due again."""
    app = App(db, quick_clock)
    cog = reminders_cog.Reminders(app)
    for clan in ("#C", "#D"):
        await war(db, clan, START + timedelta(minutes=50))
        await db.add_guild_clan(1, clan)
    rid = await R.create_reminder(db, 1, "war", ["#C", "#D"], 3600, "Attack!", HERE, False, 9)
    app.away = quick_clock() + 600
    await every_minute(clock, 9, lambda: cog.reminder_loop.coro(cog))
    assert not await R.was_sent(db, rid, "war:1") and not await R.was_sent(db, rid, "war:2")
    await asyncio.sleep(app.away - quick_clock())
    app.faults = [("lost", trouble(504))] * 5
    await every_minute(clock, 10, lambda: cog.reminder_loop.coro(cog))
    [post] = app.place(HERE).posts
    assert not app.faults and post.sent["content"].count("Alice") == 2
    assert await R.was_sent(db, rid, "war:1") and await R.was_sent(db, rid, "war:2")


async def test_a_clan_that_joins_a_lost_post_is_reminded_too(db, clock, quick_clock):
    """The first clan's post arrived, but not its answer. A minute later a second clan is due with it."""
    app = App(db, quick_clock)
    cog = reminders_cog.Reminders(app)
    end = START + timedelta(minutes=50)
    for clan in ("#C", "#D"):
        await db.add_guild_clan(1, clan)
    await R.create_reminder(db, 1, "war", ["#C", "#D"], 3600, "Attack!", HERE, False, 9)
    await war(db, "#C", end)
    app.faults = [("lost", trouble(504))] * 9
    await every_minute(clock, 1, lambda: cog.reminder_loop.coro(cog))
    app.faults = []
    await war(db, "#D", end)
    await every_minute(clock, 2, lambda: cog.reminder_loop.coro(cog))
    assert [post.sent["content"].count("Alice") for post in app.place(HERE).posts] == [1, 2]


async def test_no_reminder_arrives_after_what_it_reminds_of(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = reminders_cog.Reminders(app)
    over = START + timedelta(minutes=5)
    for n in range(12):  # each takes a while to fail: some have their turn when it's over
        await war(db, f"#C{n}", over)
        await remind(db, f"#C{n}", 100 + n, seconds=900)
    app.away = quick_clock() + 5 * 60 - 1
    await every_minute(clock, 10, lambda: cog.reminder_loop.coro(cog))
    tries = [at for place in app.places.values() for at, _ in place.tries]
    assert tries and max(tries) <= quick_clock() - (clock() - over).total_seconds()


async def test_a_reminder_cut_off_by_a_restart_is_due_again(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = reminders_cog.Reminders(app)
    await war(db, "#C", START + timedelta(minutes=50))
    rid = await remind(db, "#C", HERE)
    app.faults = ["no answer"]
    sending = asyncio.create_task(cog.reminder_loop.coro(cog))
    await asyncio.sleep(1)
    assert await R.was_sent(db, rid, "war:1")  # ticked off before it's sent
    sending.cancel()  # as when the bot stops
    await asyncio.gather(sending, return_exceptions=True)
    assert not await R.was_sent(db, rid, "war:1")


async def three_messages(db, app):
    """A raid reminder for three clans, each with fifty people to ping. A message takes five seconds."""
    app.takes, clans = 5, ["#C1", "#C2", "#C3"]
    end = START + timedelta(minutes=50)
    for n, clan in enumerate(clans):
        await db.add_guild_clan(1, clan)
        await db.execute(
            "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES (?, 's', ?, 'ongoing')",
            (clan, end.isoformat()),
        )
        for user in range(n * 50, n * 50 + 50):
            await db.execute(
                "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, 'Alice', ?, 'x')",
                (f"#P{user}", clan),
            )
            await db.link_player(f"#P{user}", 10**17 + user)
    return await R.create_reminder(db, 1, "raid", clans, 3600, "Attack!", HERE, False, 9)


@pytest.mark.parametrize("stopped_after", [2, 7, 12], ids=["the first", "the second", "the third"])
async def test_a_restart_in_the_middle_of_a_reminder_pings_nobody_twice(
    db, clock, quick_clock, stopped_after
):
    """Nor does it lose anybody: the messages that aren't out yet follow."""
    app = App(db, quick_clock)
    await three_messages(db, app)
    cog = reminders_cog.Reminders(app)
    sending = asyncio.create_task(cog.reminder_loop.coro(cog))
    await asyncio.sleep(stopped_after)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    again = reminders_cog.Reminders(app)
    await every_minute(clock, 5, lambda: again.reminder_loop.coro(again))
    messages = [p.sent["content"] for p in app.place(HERE).posts]
    pinged = [user for text in messages for user in re.findall(r"<@(\d+)>", text)]
    assert len(messages) == 3 and len(pinged) == len(set(pinged)) == 150


async def test_trouble_with_a_later_message_doesnt_start_a_reminder_over(db, clock, quick_clock):
    app = App(db, quick_clock)
    rid = await three_messages(db, app)
    cog = reminders_cog.Reminders(app)
    sending = asyncio.create_task(cog.reminder_loop.coro(cog))
    await asyncio.sleep(7)  # the second is on its way
    app.away = quick_clock() + 1200
    await sending
    await every_minute(clock, 30, lambda: cog.reminder_loop.coro(cog))
    messages = [p.sent["content"] for p in app.place(HERE).posts]
    assert len(messages) == len(set(messages)) == 2
    assert await R.was_sent(db, rid, "raid:#C3:s")


# ------------------------------------------------------------------ Legend League

RESET = datetime(2026, 12, 11, 5, tzinfo=UTC)  # a Friday: the legend day of December 10 ends


@pytest.fixture
def legends(db, clock, quick_clock, monkeypatch):
    async def no_card(*_):
        return legends_cog.DayCard(None, None)

    monkeypatch.setattr(legends_cog, "stored_day_card", no_card)
    return legends_cog.Legends(App(db, quick_clock))


async def alice(db, clan=None):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES ('#A', 'Alice', 18, 5000, 'Legend League I', ?, 'x')",
        (clan,),
    )


async def follow_alice(db, *, user=1, channel=0):
    await legends_repo.add_subscription(
        db,
        guild_id=1,
        user_id=user,
        player_tag="#A",
        channel_id=channel,
        reminder=True,
        attacks=True,
        defenses=True,
        created_by=user,
    )


async def test_a_legend_reminder_discord_couldnt_take_arrives_while_theres_time(db, clock, legends):
    await alice(db)
    await follow_alice(db, user=1)
    for user in (2, 3):  # in a channel it's one reminder for both
        await follow_alice(db, user=user, channel=HERE)
    clock.set(RESET - timedelta(hours=1, minutes=5))
    app = legends.bot
    app.away = app.clock() + 35 * 60  # until half an hour before the reset
    await every_minute(clock, 64, lambda: legends.reminder_loop.coro(legends))
    [by_dm], [in_channel] = app.place(1).posts, app.place(HERE).posts
    assert by_dm.at - app.away < 80 and in_channel.at - app.away < 80
    # Discord counts the time that's left, so it's right for a late one too.
    assert by_dm.sent["embed"].description.endswith(f"reset: <t:{int(RESET.timestamp())}:R>")


async def test_the_daily_summary_goes_again_only_where_discord_couldnt_take_it(db, clock, legends):
    await follow(db, HERE, THERE, 7, log_type="legend_daily", ping_role_id=9, color=0x123456)
    clock.set(RESET + timedelta(minutes=14))
    app, start = legends.bot, legends.bot.clock()
    app.away, app.only = start + 1800, {HERE}
    await every_minute(clock, 45, lambda: legends.daily_loop.coro(legends))
    assert [len(app.place(c).posts) for c in (HERE, THERE, 7)] == [1, 1, 1]
    assert app.place(THERE).posts[0].at - start < 120 and app.place(HERE).posts[0].at - app.away < 80
    assert app.place(HERE).said == ["<@&9>"]
    assert app.place(HERE).posts[0].sent["embed"].color.value == 0x123456


async def test_every_clan_gets_its_daily_summary_in_a_channel_they_share(db, clock, legends):
    for clan in ("#C", "#D", "#E"):
        await db.set_clan_log(1, clan, "legend_daily", HERE)
    clock.set(RESET + timedelta(minutes=20))
    await every_minute(clock, 3, lambda: legends.daily_loop.coro(legends))
    assert len(legends.bot.place(HERE).posts) == 3


async def test_a_daily_summary_nobody_got_is_still_due_after_a_restart(db, clock, legends):
    await follow(db, HERE, THERE, log_type="legend_daily")
    clock.set(RESET + timedelta(minutes=20))
    app = legends.bot
    app.away = app.clock() + 600
    await every_minute(clock, 5, lambda: legends.daily_loop.coro(legends))
    restarted = legends_cog.Legends(app)
    await every_minute(clock, 8, lambda: restarted.daily_loop.coro(restarted))
    assert [len(app.place(c).posts) for c in (HERE, THERE)] == [1, 1]


async def test_one_clans_trouble_doesnt_cost_the_others_their_daily_summary(db, clock, legends, monkeypatch):
    for clan, channel in (("#C", HERE), ("#D", THERE)):
        await db.set_clan_log(1, clan, "legend_daily", channel)
    clock.set(RESET + timedelta(minutes=20))
    real = legends_repo.clan_day_rows

    async def broken_for_one(db_, clan, day):
        if clan == "#C":
            raise ValueError("a surprise")
        return await real(db_, clan, day)

    monkeypatch.setattr(legends_repo, "clan_day_rows", broken_for_one)
    await legends.daily_loop.coro(legends)
    assert len(legends.bot.place(THERE).posts) == 1


@pytest.mark.parametrize("what", ["reminder", "summary"])
async def test_a_legend_post_that_cant_be_drawn_isnt_tried_every_minute(
    db, clock, legends, monkeypatch, caplog, what
):
    await alice(db)
    await follow_alice(db)
    await follow(db, HERE, log_type="legend_daily")

    def broken(**kw):
        raise ValueError("a surprise")

    monkeypatch.setattr(legends_cog.E, "reminder_embed", broken)
    monkeypatch.setattr(legends_cog.E, "clan_day_embed", broken)
    loop, start = (
        (legends.reminder_loop, RESET - timedelta(minutes=50))
        if what == "reminder"
        else (legends.daily_loop, RESET + timedelta(minutes=5))
    )
    clock.set(start)
    await every_minute(clock, 30, lambda: loop.coro(legends))
    assert caplog.text.count("Traceback") == 1


def battle(**more):
    fields = {"kind": "attack", "trophies": 40, "trophies_after": 5000, "legend_day": "2026-12-10"}
    return LegendBattle("#A", "Alice", "#C", occurred_at=START, **{**fields, **more})


async def test_trouble_in_one_place_doesnt_hold_up_the_other_legend_alerts(db, clock, legends):
    await alice(db, "#C")
    await follow(db, HERE, THERE, log_type="legend_battles")
    for user in (1, 2, 3):
        await follow_alice(db, user=user)
    app, start = legends.bot, legends.bot.clock()
    app.away, app.only = start + 60, {HERE, 1}
    await legends.on_clash_legend_battle(battle())
    assert {p: len(app.place(p).posts) for p in (HERE, THERE, 1, 2, 3)} == dict.fromkeys(app.places, 1)
    assert max(app.place(p).posts[0].at - start for p in (THERE, 2, 3)) < 1


async def test_a_surprise_in_one_place_doesnt_cost_the_others_their_legend_alert(db, clock, legends):
    await alice(db, "#C")
    await follow(db, HERE, log_type="legend_battles")
    for user in (1, 2):
        await follow_alice(db, user=user)
    app = legends.bot
    app.faults = [ValueError("a surprise"), ValueError("another")]
    await asyncio.gather(legends.on_clash_legend_battle(battle()), return_exceptions=True)
    assert sum(len(place.posts) for place in app.places.values()) == 1


# ------------------------------------------------------------------ scheduled boards


async def board(db, clock, schedule, channel=HERE):
    await db.add_guild_clan(1, "#C")
    await autoboards_repo.create_board(
        db, 1, "donations", None, channel, schedule, 9, clock() - timedelta(hours=1)
    )


async def test_a_board_discord_couldnt_take_is_posted_once_it_can(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    await board(db, clock, autoboards_repo.Schedule("daily", 12, 0))
    app.away = quick_clock() + 1800
    await every_minute(clock, 45, lambda: cog.board_loop.coro(cog))
    assert len(app.place(HERE).posts) == 1 and app.place(HERE).posts[0].at - app.away < 80


async def test_a_final_board_is_completed_once_discord_is_back(db, clock, quick_clock):
    """It was posted while the season's last war was on, and the war ends while Discord is away."""
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    end = datetime(2026, 12, 28, 5, tzinfo=UTC)
    clock.set(end - timedelta(hours=1))
    await db.add_guild_clan(1, "#C")
    season_end = autoboards_repo.Schedule("season_end")
    await autoboards_repo.create_board(db, 1, "war_results", None, HERE, season_end, 9, clock())
    await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, end_time) "
        "VALUES ('#C', 'random', 'inWar', ?, ?)",
        ((end - timedelta(days=1)).isoformat(), (end + timedelta(days=1)).isoformat()),
    )
    clock.set(end + timedelta(minutes=15))
    await cog.board_loop.coro(cog)
    await db.execute("UPDATE wars SET state = 'warEnded', result = 'win'")
    app.away = quick_clock() + 1800
    await every_minute(clock, 45, lambda: cog.board_loop.coro(cog))
    [edited] = app.place(HERE).edits
    assert 0 < edited - app.away < 80 and len(app.place(HERE).posts) == 1


async def test_a_board_cut_off_by_a_restart_is_due_again(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    await board(db, clock, autoboards_repo.Schedule("daily", 12, 0))
    app.faults = ["no answer"]
    posting = asyncio.create_task(cog.board_loop.coro(cog))
    await asyncio.sleep(1)
    posting.cancel()  # as when the bot stops
    await asyncio.gather(posting, return_exceptions=True)
    await cog.board_loop.coro(cog)
    assert len(app.place(HERE).posts) == 1


async def test_a_final_result_that_was_refused_isnt_forgotten_while_discord_is_away(db, clock, quick_clock):
    """After the final result of the Clan Games a board has nothing to post for weeks."""
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    clock.set(datetime(2026, 12, 28, 11, tzinfo=UTC))
    await db.add_guild_clan(1, "#C")
    daily = autoboards_repo.Schedule("daily", 12, 0)
    await autoboards_repo.create_board(db, 1, "clan_games", None, HERE, daily, 9, clock())
    clock.set(datetime(2026, 12, 28, 12, tzinfo=UTC))
    app.faults = [refused()]
    await cog.board_loop.coro(cog)
    clock.set(datetime(2026, 12, 29, 12, tzinfo=UTC))
    app.away = quick_clock() + 1800
    await every_minute(clock, 45, lambda: cog.board_loop.coro(cog))
    assert len(app.place(HERE).posts) == 1


async def test_a_board_that_cant_be_drawn_isnt_tried_every_minute(
    db, clock, quick_clock, monkeypatch, caplog
):
    async def broken(*args, **kw):
        raise ValueError("a surprise")

    monkeypatch.setattr(autoboards_cog, "render_body", broken)
    cog = autoboards_cog.Autoboards(App(db, quick_clock))
    await board(db, clock, autoboards_repo.Schedule("daily", 12, 0))
    await every_minute(clock, 30, lambda: cog.board_loop.coro(cog))
    assert caplog.text.count("Traceback") == 1


async def test_a_live_board_catches_up_as_soon_as_discord_is_back(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    await board(db, clock, autoboards_repo.Schedule("live", interval_minutes=1440))
    await cog.board_loop.coro(cog)
    clock.set(START + timedelta(days=1))
    app.away = quick_clock() + 300
    await every_minute(clock, 20, lambda: cog.board_loop.coro(cog))
    [edited] = app.place(HERE).edits
    assert edited - app.away < 80 and len(app.place(HERE).posts) == 1


async def test_a_season_board_waits_for_the_final_numbers_after_an_outage(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    season_end = game_season(START).end
    clock.set(season_end)
    back = season_end + timedelta(minutes=95)
    app.collector = NS(in_maintenance=False, fresh_for=lambda *loops: clock() >= back)
    await board(db, clock, autoboards_repo.Schedule("season_end"))
    await every_minute(clock, 90, lambda: cog.board_loop.coro(cog))
    assert app.place(HERE).posts == []
    await every_minute(clock, 30, lambda: cog.board_loop.coro(cog))
    assert len(app.place(HERE).posts) == 1


async def test_a_board_whose_window_closes_during_an_outage_shows_what_there_is(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    app.collector = NS(in_maintenance=True, maintenance_since=START, fresh_for=lambda *loops: False)
    await board(db, clock, autoboards_repo.Schedule("daily", 12, 0))
    began = quick_clock()
    await every_minute(clock, 180, lambda: cog.board_loop.coro(cog))
    [post] = app.place(HERE).posts
    assert 114 <= (post.at - began) / 60 < 120  # two hours is how late a daily board may be
    assert "maintenance" in post.sent["embed"].author.name


async def test_a_board_waits_only_for_the_numbers_it_shows(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    app.collector = NS(in_maintenance=False, fresh_for=lambda *loops: "wars" not in loops)
    await board(db, clock, autoboards_repo.Schedule("daily", 12, 0))
    await cog.board_loop.coro(cog)
    assert len(app.place(HERE).posts) == 1


async def test_a_live_board_goes_on_during_an_outage(db, clock, quick_clock):
    app = App(db, quick_clock)
    cog = autoboards_cog.Autoboards(app)
    app.collector = NS(in_maintenance=True, maintenance_since=START, fresh_for=lambda *loops: False)
    await board(db, clock, autoboards_repo.Schedule("live", interval_minutes=10))
    await every_minute(clock, 15, lambda: cog.board_loop.coro(cog))
    assert len(app.place(HERE).posts) == 1 and len(app.place(HERE).edits) == 1


# ------------------------------------------------------------------ roster pings


@pytest.fixture
async def roster(db, clock):
    """A roster whose signups close in 50 minutes, with a ping an hour before that: Alice, who has
    Discord account 1, is in the clan and hasn't signed up."""
    await alice(db, "#C")
    await db.add_guild_clan(1, "#C")
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Clan', 'x')")
    await db.link_player("#A", 1)
    end = (START + timedelta(minutes=50)).isoformat()
    roster_id = await rosters_repo.create_roster(db, 1, "#C", "CWL", end_time=end)
    await rosters_repo.set_autoping(db, roster_id, end_hours=1, channel_id=HERE)
    return roster_id


async def test_a_roster_ping_discord_couldnt_take_arrives_once_it_can(db, clock, quick_clock, roster):
    app = App(db, quick_clock)
    cog = rosters_cog.Rosters(app)
    app.away = quick_clock() + 1800
    await every_minute(clock, 45, lambda: cog.run_autopings(clock()), step=5)
    [ping] = app.place(HERE).posts
    assert "<@1>" in ping.sent["content"] and ping.at - app.away < 320


async def test_no_roster_ping_arrives_after_signups_have_closed(db, clock, quick_clock, roster):
    app = App(db, quick_clock)
    cog = rosters_cog.Rosters(app)
    clock.set(START + timedelta(minutes=49, seconds=55))
    app.away = quick_clock() + 6
    await every_minute(clock, 10, lambda: cog.run_autopings(clock()), step=5)
    assert app.place(HERE).tries and not app.place(HERE).posts


async def test_no_ping_before_the_start_arrives_after_signups_have_closed(db, clock, quick_clock, roster):
    """It asks people to sign up, and for CWL that ends the evening before the start."""
    start = (START + timedelta(hours=12)).isoformat()
    await rosters_repo.update_roster(db, roster, start_time=start, autoping_end_hours=None)
    await rosters_repo.set_autoping(db, roster, start_hours=12)
    app = App(db, quick_clock)
    cog = rosters_cog.Rosters(app)
    clock.set(START + timedelta(minutes=49, seconds=55))
    app.away = quick_clock() + 6
    await every_minute(clock, 10, lambda: cog.run_autopings(clock()), step=5)
    assert app.place(HERE).tries and not app.place(HERE).posts


async def test_a_roster_ping_cut_off_by_a_restart_is_due_again(db, clock, quick_clock, roster):
    app = App(db, quick_clock)
    cog = rosters_cog.Rosters(app)
    app.faults = ["no answer"]
    sending = asyncio.create_task(cog.run_autopings(clock()))
    await asyncio.sleep(1)
    sending.cancel()  # as when the bot stops
    await asyncio.gather(sending, return_exceptions=True)
    assert await cog.run_autopings(clock()) == 1 and len(app.place(HERE).posts) == 1


# ------------------------------------------------------------------ CWL bases

LOCKS = START + timedelta(hours=20)


@pytest.fixture
async def cwl(db, clock, quick_clock):
    """The bot in a server that runs a clan's CWL bases: they go out by direct message, by themselves
    an hour after they're drafted, and once more as a reminder. The clan's channel is HERE."""
    await db.add_guild_clan(1, "#C")
    for user, (tag, *_) in enumerate(LINEUP, 1):
        await db.link_player(tag, user, verified=True)  # a base goes only to who the account belongs to
    settings = cwl_bases.CwlBaseSettings(
        enabled=True, channel_id=HERE, auto_send=True, auto_send_after_minutes=60, only_three_starred=True
    )
    await cwl_bases.save_settings(db, 1, "#C", settings, by=7)
    await add_bases(db, "Ring", "Moat", "Spiral")
    return App(db, quick_clock)


async def draft(app, round_no=1):
    return await rounds.prepare_round(app, event(round_no, locks_at=LOCKS))


async def tick_for(app, clock, minutes):
    await every_minute(clock, minutes, lambda: rounds.tick(app, clock()))


async def test_cwl_bases_discord_couldnt_take_arrive_once_it_can(db, clock, cwl):
    round_id = await draft(cwl)
    clock.set(START + timedelta(minutes=59))
    cwl.away = cwl.clock() + 1800
    await tick_for(cwl, clock, 45)
    [alpha], [bravo] = cwl.place(1).posts, cwl.place(2).posts
    assert max(alpha.at, bravo.at) - cwl.away < 80
    assert {r["status"] for r in (await rows_by_tag(db, round_id)).values()} == {"sent"}
    panel, summary = cwl.place(HERE).posts
    assert "sent to 2 players" in summary.sent["embed"].description


async def test_a_cwl_base_held_up_for_one_player_doesnt_hold_up_the_others(db, clock, cwl):
    await draft(cwl)
    clock.set(START + timedelta(minutes=61))
    start, cwl.away, cwl.only = cwl.clock(), cwl.clock() + 600, {1}
    await tick_for(cwl, clock, 20)
    [alpha], [bravo] = cwl.place(1).posts, cwl.place(2).posts
    assert alpha.at - cwl.away < 80 and bravo.at - start < 60
    panel, *summaries = cwl.place(HERE).posts  # no base went to the channel instead
    first, second = (m.sent["embed"].description for m in summaries)
    assert "sent to 1 player" in first and "Alpha" in first and "keep trying" in first
    assert "sent to 1 player" in second and "Alpha" not in second


@pytest.mark.parametrize("loses", [False, True])
async def test_a_list_of_cwl_bases_discord_couldnt_take_is_posted_once(db, clock, cwl, loses):
    """Nobody can message Bravo. ``loses``: the post is there, but its answer got lost."""
    await db.unlink_player("#P2")
    round_id = await draft(cwl)
    clock.set(START + timedelta(minutes=61))
    cwl.away, cwl.only, cwl.loses = cwl.clock() + 90, {HERE}, loses
    await tick_for(cwl, clock, 1)
    stored = await rows_by_tag(db, round_id)
    assert {t: r["status"] for t, r in stored.items()} == {"#P1": "sent", "#P2": "draft"}
    await tick_for(cwl, clock, 5)
    lists = [m for m in cwl.place(HERE).posts if "**Bravo**" in (m.sent["embed"].description or "")]
    assert len(lists) == 1 and len(cwl.place(1).posts) == 1
    bravo = (await rows_by_tag(db, round_id))["#P2"]
    assert (bravo["status"], bravo["delivered_via"]) == ("sent", "list")


async def test_a_list_of_cwl_bases_cut_off_by_a_restart_goes_out_afterwards(db, clock, cwl):
    for tag, *_ in LINEUP:
        await db.unlink_player(tag)
    round_id = await draft(cwl)
    clock.set(START + timedelta(minutes=61))
    cwl.faults = ["no answer"]
    sending = asyncio.create_task(rounds.tick(cwl, clock()))
    await asyncio.sleep(1)
    sending.cancel()  # as when the bot stops
    await asyncio.gather(sending, return_exceptions=True)
    assert {r["status"] for r in (await rows_by_tag(db, round_id)).values()} == {"draft"}
    await tick_for(cwl, clock, 3)
    assert len(cwl.place(HERE).posts) == 2  # the panel and the list
    assert {r["status"] for r in (await rows_by_tag(db, round_id)).values()} == {"sent"}


async def test_one_reminder_for_everybody_isnt_repeated_to_whoever_got_a_message(db, clock, cwl):
    """Direct messages arrive and the channel takes nothing: only Bravo, who can't be messaged, is
    left to remind. The next minute the channel is back."""
    settings = await cwl_bases.get_settings(db, 1, "#C")
    await cwl_bases.save_settings(db, 1, "#C", replace(settings, delivery="both"), by=7)
    await db.unlink_player("#P2")
    await rounds.send_round(cwl, await draft(cwl), by=7)
    clock.set(LOCKS - timedelta(hours=4))
    posts, cwl.away, cwl.only = len(cwl.place(HERE).posts), cwl.clock() + 90, {HERE}
    await tick_for(cwl, clock, 5)
    assert len(cwl.place(1).posts) == 2  # the base, and one reminder
    (reminder,) = cwl.place(HERE).posts[posts:]
    assert "Bravo" in reminder.sent["embed"].description and "Alpha" not in reminder.sent["embed"].description


async def test_a_3_star_swap_discord_couldnt_take_arrives_once_it_can(db, clock, cwl):
    await rounds.send_round(cwl, await draft(cwl), by=7)
    await draft(cwl, 2)
    cwl.away = cwl.clock() + 600
    await rounds.on_three_star(cwl, cwl_war(1), attack("#P1"), clock())
    await tick_for(cwl, clock, 20)
    _, swapped = cwl.place(1).posts
    assert swapped.at - cwl.away < 80 and "3-starred" in swapped.sent["embed"].description


async def test_a_cwl_base_reminder_discord_couldnt_take_arrives_once_it_can(db, clock, cwl):
    await rounds.send_round(cwl, await draft(cwl), by=7)
    clock.set(LOCKS - timedelta(hours=4))
    cwl.away = cwl.clock() + 1800
    await tick_for(cwl, clock, 45)
    for user in (1, 2):
        _, reminder = cwl.place(user).posts
        assert "Reminder" in reminder.sent["embed"].description and reminder.at - cwl.away < 80


async def test_a_changed_cwl_base_whose_answer_got_lost_isnt_sent_twice(db, clock, cwl):
    round_id = await draft(cwl)
    await rounds.send_round(cwl, round_id, by=7)
    alpha = (await rows_by_tag(db, round_id))["#P1"]
    others = [b["id"] for b in await bases_repo.all_bases(db, 1) if b["id"] != alpha["base_id"]]
    for base_id in (others[-1], alpha["base_id"]):  # another one, and the first one again
        cwl.away, cwl.only, cwl.loses = cwl.clock() + 20, {1}, True
        change = await rounds.change_base(cwl, round_id, alpha["id"], base_id)
        assert change.outcome == rounds.LATER
        await tick_for(cwl, clock, 3)
    assert len(cwl.place(1).posts) == 3
    assert (await rows_by_tag(db, round_id))["#P1"]["status"] == "sent"


async def test_no_cwl_base_arrives_after_the_lock(db, clock, cwl):
    round_id = await draft(cwl)
    clock.set(LOCKS - timedelta(minutes=5))
    cwl.away = cwl.clock() + 301
    await tick_for(cwl, clock, 10)
    assert cwl.place(1).tries and not cwl.place(1).posts and not cwl.place(2).posts
    assert {r["status"] for r in (await rows_by_tag(db, round_id)).values()} == {"draft"}


async def test_a_cwl_base_reminder_cut_off_by_a_restart_is_due_again(db, clock, cwl):
    round_id = await draft(cwl)
    await rounds.send_round(cwl, round_id, by=7)
    clock.set(LOCKS - timedelta(hours=4))
    cwl.faults = ["no answer"]
    sending = asyncio.create_task(rounds.tick(cwl, clock()))
    await asyncio.sleep(1)
    sending.cancel()  # as when the bot stops
    await asyncio.gather(sending, return_exceptions=True)
    assert (await rows_by_tag(db, round_id))["#P1"]["reminded_at"] is None


async def test_a_surprise_doesnt_repeat_a_cwl_base_reminder(db, clock, cwl):
    settings = await cwl_bases.get_settings(db, 1, "#C")
    await cwl_bases.save_settings(db, 1, "#C", replace(settings, delivery="both"), by=7)
    await rounds.send_round(cwl, await draft(cwl), by=7)
    clock.set(LOCKS - timedelta(hours=4))

    async def broken(**kw):
        raise ValueError("a surprise")

    cwl.place(HERE).send = broken  # the players get their message, but the post in the channel fails
    await tick_for(cwl, clock, 30)
    assert [len(cwl.place(user).posts) for user in (1, 2)] == [2, 2]  # the base, and one reminder


async def test_a_round_panel_discord_couldnt_take_is_posted_once_it_can(db, clock, cwl):
    cwl.away = cwl.clock() + 600
    await draft(cwl)
    await tick_for(cwl, clock, 20)
    [panel] = cwl.place(HERE).posts
    assert panel.sent["embed"].title == "Round 1 bases" and panel.at - cwl.away < 80


async def test_a_deleted_round_panel_is_posted_again_when_its_asked_for_at_once(db, clock, cwl):
    round_id = await draft(cwl)
    [panel] = cwl.place(HERE).posts
    cwl.place(HERE).deleted = {panel.nonce}
    await db.execute("UPDATE cwl_base_rounds SET panel_message_id = NULL")  # as the next update finds it
    await rounds.publish_round(cwl, round_id)
    assert len(cwl.place(HERE).posts) == 2


# ------------------------------------------------------------------ push events

push = world  # an event's server, from the push events' own tests


@pytest.fixture
async def leaders(push, clock, quick_clock, monkeypatch):
    """The leaders' channel, when a push event's season is over and its results are due."""
    await push.create()
    await push.end_season()
    clock.set(OVER)
    monkeypatch.setattr(_push_views, "_now", clock)
    channel = Place(App(clock=quick_clock), push.leaders.id)
    push.leaders.send, push.bot.fetch_channel = channel.send, channel.app.fetch_channel
    return channel


async def test_push_event_results_discord_couldnt_take_arrive_once_it_can(push, leaders, clock, quick_clock):
    leaders.app.away = quick_clock() + 1800
    await every_minute(clock, 60, lambda: push.cog.run(clock()), step=5)
    [results] = leaders.posts
    assert results.at - leaders.app.away < 320


async def test_a_push_event_post_whose_answer_got_lost_isnt_sent_twice(push, leaders, clock):
    leaders.app.faults = [("lost", trouble(504))]
    await every_minute(clock, 75, lambda: push.cog.run(clock()), step=5)
    assert len(leaders.posts) == 1


# ------------------------------------------------------------------ somebody waits for the answer


async def test_nobody_waits_minutes_for_a_post_that_goes_with_an_answer(db, clock, quick_clock, roster):
    app = App(db, quick_clock)
    await db.set_server_log(1, "roster_change", HERE)
    row = await rosters_repo.get_roster(db, roster)
    alice = NS(id=1, mention="<@1>")
    app.away = quick_clock() + 600
    for answer in (
        _roster_views._log_change(app, FakeGuild(), row, alice, "joined", ["Alice"]),
        flags.dm_users(app, [1], news()),
        _push_views._send(app, (1, "standings"), HERE, [news()]),
    ):
        start = quick_clock()
        await answer
        assert quick_clock() - start < 30
