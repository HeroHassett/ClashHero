"""What the bot tells a clan's leaders by itself, over minutes and months: with a real database, and with
stand-ins for Discord's side only."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import discord
import pytest
from test_push_flows import Bot, Channel, Guild, text
from test_requirement_facts import CROWS, RAVENS, SERVER, at, member
from test_war import add_member, add_war

from clashhero.cogs import _requirement_posts as posts
from clashhero.cogs.requirements import Requirements
from clashhero.repos import flags, ranked_weeks, rosters
from clashhero.repos import requirements as repo
from clashhero.repos.requirement_facts import season_games
from clashhero.utils.fmt import ts
from clashhero.utils.seasons import game_season

LEADER = 7  # a Discord user
LEADERS, OTHERS = 200, 300  # the channels of Ravens' and of Crows' leaders
NOW = at(1, 5)  # in the season from December 28 to January 25
END = at(1, 25, 5)
SETTLED = timedelta(minutes=10)  # since the last change of a clan's setup


class Room(Channel):
    """A leaders' channel. ``trouble``: "down", or "lost" when Discord takes a message and its answer doesn't
    arrive. It knows a message that it's sent again by its nonce."""

    def __init__(self, cid):
        super().__init__(cid, private=True)
        self.trouble, self.known, self.tries = "", {}, 0

    async def send(self, content=None, **kw):
        self.tries += 1
        if self.trouble == "stuck":
            await asyncio.Event().wait()
        if self.trouble != "down" and kw["nonce"] not in self.known:
            self.known[kw["nonce"]] = await super().send(content, **kw)
        if self.trouble:
            raise discord.DiscordServerError(NS(status=503, reason="Service Unavailable"), "try again later")
        return self.known[kw["nonce"]]


class Server(Bot):
    """The bot on one server. ``meanwhile``: what happens while it asks Discord about an archived thread.
    ``outage``: the bot started while Discord had trouble with the server, so it knows nothing of it."""

    here, meanwhile, outage = True, None, False

    def get_guild(self, gid):
        guild = Guild(gid) if self.here else None
        if self.outage:
            guild.unavailable, guild.default_role = True, None
        return guild

    async def fetch_channel(self, cid):
        if self.meanwhile:
            await self.meanwhile()
        return await super().fetch_channel(cid)


class World:
    """Two clans of a server at a time that passes only here."""

    def __init__(self, db):
        self.db, self.now = db, NOW
        self.leaders, self.others = Room(LEADERS), Room(OTHERS)
        self.bot = Server(db, [self.leaders, self.others])
        self.bot.ranked_lookup, self.bot.clash_ready = self, True
        self.bot.collector = NS(in_maintenance=False)
        self.leagues, self.asked = {}, []

    async def fill_leagues(self, tags, now, *, limit):
        """What the game says of past weeks: the same league in all of them. ``leagues`` None: no answer."""
        for tag in sorted(await ranked_weeks.unsure_leagues(self.db, tags, now)):
            self.asked.append(tag)
            if self.leagues is not None:
                weeks = dict.fromkeys(ranked_weeks.last_four(now)[:3], self.leagues.get(tag))
                await ranked_weeks.save_leagues(self.db, tag, weeks, now)

    async def follow(self, clan, name):
        """Add a clan to the server, long before the season."""
        await self.db.execute(
            "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (?, ?, '2026-11-01 12:00:00')",
            (SERVER, clan),
        )
        await self.db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, ?)",
            (clan, name, self.now.isoformat()),
        )

    async def rules(self, clan=RAVENS, channel=LEADERS, posts=repo.POSTS, **rules):
        """What leaders have set up a moment ago, and are done with."""
        by = (LEADER, self.now - SETTLED)
        await repo.save_rules(self.db, SERVER, clan, rules, *by)
        await repo.set_channel(self.db, SERVER, clan, channel, *by)
        await repo.set_posts(self.db, SERVER, clan, posts, *by)

    async def wait(self, *, every=1, **span):
        """Let the time pass, with a round of the loop ``every`` so many minutes."""
        until = self.now + timedelta(**span)
        while self.now < until:
            self.now = min(until, self.now + timedelta(minutes=every))
            await posts.run(self.bot, self.now)

    def restart(self):
        posts._NEXT.clear()

    async def goes(self, tag, kind, clan=RAVENS):
        """Somebody joins or leaves a clan now, and the bot sees it."""
        await self.db.execute(
            "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
            "VALUES (?, ?, ?, ?)",
            (clan, tag, kind, self.now.isoformat()),
        )
        to = clan if kind == "join" else None
        await self.db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = ?", (to, tag))

    async def comes(self, *tags, clan=RAVENS, **player):
        """New accounts that join a clan now."""
        for tag in tags:
            await member(self.db, tag, clan=None, **player)
            await self.goes(tag, "join", clan)

    async def flag(self, tag, kind="ban", weight=1):
        await flags.create_flag(self.db, SERVER, tag, kind, None, LEADER, self.now, weight=weight)

    async def heroes(self, tag, queen):
        """Read a profile at Town Hall 17, with everything at the last one's limit but the Archer Queen."""
        levels = {"Barbarian King": 95, "Archer Queen": queen, "Minion Prince": 80, "Grand Warden": 70}
        levels |= {"Royal Champion": 45, "Dragon Duke": 15}
        units = {f"Hero:{name}": level for name, level in levels.items()}
        await self.db.save_snapshot(f"player:{tag}", {"units": units}, self.now.isoformat())

    async def war(self, start, *idle, clan=RAVENS, state="warEnded", kind="random"):
        """A war that began then, in which these members used none of their attacks."""
        war = await add_war(self.db, clan, state=state, war_type=kind, season=f"{start:%Y-%m}")
        await self.db.execute(
            "UPDATE wars SET preparation_start = ?, end_time = ? WHERE id = ?",
            (start.isoformat(), (start + timedelta(hours=47)).isoformat(), war),
        )
        for n, tag in enumerate(idle, 1):
            await add_member(self.db, war, tag, tag[1:].title(), 17, n)
        return war

    async def over(self, war):
        await self.db.execute("UPDATE wars SET state = 'warEnded', result = 'win' WHERE id = ?", (war,))

    async def roster(self, name, *tags, when, clan=RAVENS, group="Confirmed", **opts):
        """A roster that these accounts signed up for then."""
        roster = await rosters.create_roster(self.db, SERVER, clan, name, **opts)
        place = await rosters.get_group_by_name(self.db, roster, group)
        account = {"user_id": None, "name": None, "town_hall": None, "heroes_total": None}
        for tag in tags:
            await rosters.add_member(self.db, roster, tag, group_id=place["id"], **account)
        signed_up = f"{when:%Y-%m-%d %H:%M:%S}"  # as SQLite writes it
        await self.db.execute(
            "UPDATE roster_members SET signed_up_at = ? WHERE roster_id = ?", (signed_up, roster)
        )

    def said(self, channel=None):
        """What each message in a leaders' channel reads like. None pings anybody or has buttons, and all fit
        Discord's limits."""
        messages = [kw for _, kw in (channel or self.leaders).sent]
        for kw in messages:
            assert kw["allowed_mentions"].to_dict() == {"parse": []} and not kw.get("view")
            assert len(kw["embeds"]) <= 10 and sum(map(len, kw["embeds"])) <= 6000
        return ["\n".join(map(text, kw["embeds"])) for kw in messages]


@pytest.fixture
async def w(db):
    world = World(db)
    await world.follow(RAVENS, "Ravens")
    await world.follow(CROWS, "Crows")
    return world


# ------------------------------------------------------------------ who joined


async def test_a_new_member_below_the_rules_is_named_once(w):
    await w.rules(town_hall=17)
    await w.comes("#ALICE", th=16)
    came = w.now
    await w.wait(minutes=30)
    assert w.said() == []  # they may be gone again in a moment
    await w.wait(minutes=1)
    assert w.said() == [
        "New member below the rules to join\n"
        "TH16 **Alice** · Town Hall **16**, needs **17**\n"
        f"-# joined {ts(came)}"
    ]
    assert w.leaders.sent[0][1]["embeds"][0].author.name == "Ravens"
    await w.wait(hours=2)
    w.restart()
    await w.wait(days=2, every=10)
    assert len(w.said()) == 1


async def test_the_game_isnt_asked_about_leagues_during_its_maintenance(w):
    await w.rules(league="Legend League II")
    await w.comes("#ALICE", league="Legend League III")
    w.bot.collector.in_maintenance = True
    await w.wait(minutes=5)
    assert w.asked == []
    w.bot.collector.in_maintenance = False
    await w.wait(minutes=1)
    assert w.asked == ["#ALICE"]


async def test_past_leagues_are_asked_for_before_somebody_is_named(w):
    """Their best one of four weeks counts, and the bot only knows those of players it followed."""
    await w.rules(league="Legend League II")
    await w.rules(CROWS, OTHERS, town_hall=16)
    await w.comes("#ALICE", "#BOB", league="Legend League III")
    await w.comes("#CARA", clan=CROWS, league="Legend League III")
    w.leagues["#ALICE"] = "Legend League I"
    await w.wait(minutes=40)
    assert w.said() == [
        "New member below the rules to join\n"
        "TH17 **Bob** · **Legend League III**, needs **Legend League II**\n"
        f"-# joined {ts(NOW)}"
    ]
    assert set(w.asked) == {"#ALICE", "#BOB"}  # nobody asks what league the Crows' members were in


async def test_nobody_is_kept_back_for_good_when_the_game_doesnt_answer(w):
    await w.rules(league="Legend League II", town_hall=18)
    await w.comes("#ALICE", league="Legend League III")
    w.leagues = None
    await w.wait(minutes=119)
    assert w.said() == []
    await w.wait(minutes=2)
    [said] = w.said()
    assert "Town Hall **17**, needs **18** · **Legend League III**, needs **Legend League II**" in said


async def test_whoever_hops_in_and_out_is_named_once(w):
    await w.rules(town_hall=17)
    await member(w.db, "#ALICE", th=16, clan=None)
    for _ in range(10):
        await w.goes("#ALICE", "join")
        await w.wait(minutes=40, every=5)
        await w.goes("#ALICE", "leave")
        await w.wait(hours=5, every=60)
    assert len(w.said()) == 1


async def test_whoever_never_stays_for_half_an_hour_isnt_named(w):
    await w.rules(town_hall=17)
    await member(w.db, "#ALICE", th=16, clan=None)
    for _ in range(10):
        await w.goes("#ALICE", "join")
        await w.wait(minutes=20, every=5)
        await w.goes("#ALICE", "leave")
        await w.wait(minutes=20, every=5)
    assert w.said() == []


async def test_whoever_is_back_after_weeks_is_new_again(w):
    await w.rules(town_hall=17)
    await w.comes("#ALICE", th=16)
    await w.wait(hours=1)
    await w.goes("#ALICE", "leave")
    await w.wait(days=20, every=600)
    await w.goes("#ALICE", "join")
    await w.wait(hours=1, every=5)
    assert len(w.said()) == 1  # the same stay
    await w.goes("#ALICE", "leave")
    await w.wait(days=29, every=600)
    await w.goes("#ALICE", "join")
    await w.wait(hours=1, every=5)
    assert len(w.said()) == 2


async def test_the_first_look_after_rules_were_set(w):
    """Whoever came in the day before is in it, but nobody who is there for longer."""
    await w.comes("#ALICE", th=16)
    await w.wait(hours=20, every=60)
    await w.comes("#BOB", "#CARA", th=16)
    await w.wait(hours=5, every=60)
    await w.rules(town_hall=17)
    await w.wait(hours=2)
    [said] = w.said()
    assert "Bob" in said and "Cara" in said and "Alice" not in said


async def test_nothing_is_posted_while_leaders_are_still_setting_it_up(w):
    """Copied rules come with their channel at once, and some of them still have to be changed."""
    await w.rules(CROWS, town_hall=19, war_missed=2)
    await member(w.db, "#BOB")
    await w.war(at(1, 1), "#BOB")
    await w.comes("#ALICE", th=17)
    await w.wait(hours=1)
    await repo.copy(w.db, SERVER, CROWS, RAVENS, LEADER, w.now)
    for rule, value in (("war_missed", 4), ("wars", 4), ("town_hall", 18)):
        await w.wait(minutes=9)
        await repo.save_rules(w.db, SERVER, RAVENS, {rule: value}, LEADER, w.now)
    await w.wait(minutes=9)
    assert w.said() == []
    await w.wait(hours=2)
    [said] = w.said()
    assert "TH17 **Alice** · Town Hall **17**, needs **18**" in said


async def test_all_of_a_clans_new_members_are_in_one_post(w):
    """And each clan's in its own, whether they have a channel together or not."""
    await w.rules(town_hall=17)
    await w.rules(CROWS, town_hall=18)
    await w.comes("#ALICE", "#BOB", th=16)
    await w.comes("#CARA", clan=CROWS)
    await w.wait(hours=1)
    crows, ravens = w.said()
    assert ravens.startswith("New members below the rules to join\nTH16 **Alice** · ") and "Bob" in ravens
    assert crows.startswith("New member below the rules to join\nTH17 **Cara** · ")


async def test_a_new_member_from_a_sister_clan(w):
    await w.rules(town_hall=17)
    await member(w.db, "#ALICE", th=16, clan=CROWS)
    await w.goes("#ALICE", "leave", CROWS)
    await w.goes("#ALICE", "join")
    await w.wait(minutes=31)
    assert w.said()[0].splitlines()[-1] == f"-# joined {ts(NOW)} · came from **Crows**"


async def test_who_joined_while_the_bot_was_off(w):
    """It saw them only when it was back: nobody knows when they came."""
    await w.rules(town_hall=17)
    await w.comes("#ALICE", "#BOB", th=16)
    off, usual = NOW - timedelta(hours=30), NOW - timedelta(minutes=1)
    for tag, read in (("#ALICE", off), ("#BOB", usual)):
        await w.db.execute(
            "UPDATE clan_membership_events SET last_read = ? WHERE player_tag = ?", (read.isoformat(), tag)
        )
    await w.wait(hours=1)
    [said] = w.said()
    assert [line for line in said.splitlines() if "joined" in line] == [
        f"-# joined between {ts(off, 'f')} and {ts(NOW, 'f')}",
        f"-# joined {ts(NOW)}",
    ]


async def test_who_isnt_named_when_they_join(w):
    await w.rules(town_hall=17)
    await w.comes("#FINE", th=17)
    await w.comes("#ELDER", th=16, role="admin")
    await w.comes("#FRIEND", "#FILLER", th=16)
    await repo.skip(w.db, SERVER, RAVENS, ["#FRIEND"], "join", None, LEADER, NOW)
    await repo.skip(w.db, SERVER, RAVENS, ["#FILLER"], "all", None, LEADER, NOW)
    await w.flag("#ELDER")
    await w.flag("#FILLER")
    await member(w.db, "#BACK", (RAVENS, "leave", at(1, 1)), th=16, clan=None)
    await w.goes("#BACK", "join")
    await w.wait(hours=25, every=10)
    assert w.said() == []


async def test_whoever_was_fine_with_the_leaders_isnt_when_they_come_back(w):
    await w.rules(town_hall=17)
    await w.comes("#ALICE", th=16)
    await repo.skip(w.db, SERVER, RAVENS, ["#ALICE"], "join", None, LEADER, w.now)
    await w.wait(hours=3, every=10)
    await w.goes("#ALICE", "leave")
    await w.wait(days=29, every=600)
    assert w.said() == []
    await w.goes("#ALICE", "join")
    await w.wait(hours=1, every=10)
    assert "Alice" in w.said()[0]


async def test_a_ban_and_strikes_count_for_whoever_is_only_back_too(w):
    """The banned ones first. Whoever was fine with the leaders was so for the rules to join."""
    await w.rules(town_hall=17, strikes=3)
    for name in ("#ALICE", "#BOB", "#CARA"):
        await member(w.db, name, (RAVENS, "leave", at(1, 1)), clan=None)
        await w.goes(name, "join")
    await w.comes("#DAN", th=16)
    await w.comes("#EVE", th=16)
    await repo.skip(w.db, SERVER, RAVENS, ["#EVE"], "join", None, LEADER, NOW)
    await w.flag("#BOB", "strike", 4)
    await w.flag("#CARA", "strike", 2)
    await w.flag("#EVE")
    await w.wait(hours=25, every=10)
    assert w.said() == [
        "Check who joined\n"
        "TH16 **Eve** · banned from this server's clans\n"
        f"-# joined {ts(NOW)}\n"
        "TH17 **Bob** · **4** strikes (3 are too many)\n"
        f"-# joined again {ts(NOW)}\n"
        "TH16 **Dan** · Town Hall **16**, needs **17**\n"
        f"-# joined {ts(NOW)}"
    ]


async def test_a_ban_is_told_after_the_rules_to_join_were(w):
    """They were told to leave, are banned since, and come back."""
    await w.rules(town_hall=17)
    await w.comes("#ALICE", th=16)
    await w.wait(hours=1)
    await w.goes("#ALICE", "leave")
    await w.flag("#ALICE")
    await w.wait(hours=3, every=10)
    back = w.now
    await w.goes("#ALICE", "join")
    await w.wait(hours=25, every=10)
    assert len(w.said()) == 2
    assert w.said()[1] == (
        "Check who joined\n"
        "TH16 **Alice** · banned from this server's clans\n"
        f"-# joined {ts(NOW)} · joined again {ts(back)}"  # not as if she had been there all the time
    )


async def test_a_new_season_is_no_reason_to_tell_a_ban_again(w):
    await w.rules(town_hall=17)
    w.now = END - timedelta(hours=2)
    await member(w.db, "#BOB", (RAVENS, "leave", at(1, 20)), clan=None)
    await w.goes("#BOB", "join")
    await w.flag("#BOB")
    await w.wait(hours=25, every=10)
    assert len(w.said()) == 1


@pytest.mark.parametrize("minutes", [0, 29])  # until the first round
async def test_strikes_are_told_by_one_of_the_posts(w, minutes):
    """Whoever joins with too many has reached a limit, too."""
    await w.rules(strikes=3)
    await member(w.db, "#BOB", (RAVENS, "leave", at(1, 1)), clan=None)
    await w.flag("#BOB", "strike", 3)
    await w.goes("#BOB", "join")
    w.now += timedelta(minutes=minutes)
    await w.wait(hours=2)
    await w.wait(hours=28, every=5)
    [said] = w.said()
    assert said.startswith("Check who joined\nTH17 **Bob** · **3** strikes (3 are too many)")


async def test_strikes_without_the_post_about_who_joined(w):
    await w.rules(posts=["limits"], strikes=3)
    await w.comes("#BOB")
    await w.flag("#BOB", "strike", 3)
    await w.wait(hours=1, every=10)
    assert w.said() == ["Reached a limit\nTH17 **Bob** · **3** strikes (3 are too many)"]


async def test_strikes_are_told_again_when_somebody_comes_back_with_them(w):
    await w.rules(strikes=3)
    await member(w.db, "#BOB", (RAVENS, "join", at(1, 1)))
    await w.flag("#BOB", "strike", 3)
    await w.wait(hours=1)
    await w.goes("#BOB", "leave")
    await w.wait(days=3, every=60)
    await w.goes("#BOB", "join")
    await w.wait(hours=30, every=30)
    assert [said.splitlines()[0] for said in w.said()] == ["Reached a limit", "Check who joined"]


async def test_whoever_hops_every_day_can_reach_a_limit_of_strikes_again(w):
    """A stricter one, or the same in the next season. The post about who joined tells it once for a stay."""
    await w.rules(strikes=3)
    await w.comes("#BOB")
    await w.flag("#BOB", "strike", 3)

    async def hops(days):
        for _ in range(2 * days):
            await w.wait(hours=12, every=20)
            await w.goes("#BOB", "leave")
            await w.goes("#BOB", "join")
        return [said.splitlines()[0] for said in w.said()]

    assert await hops(2) == ["Check who joined"]
    await w.rules(strikes=2)
    assert await hops(2) == ["Check who joined", "Reached a limit"]
    w.now = END
    assert await hops(2) == ["Check who joined", "Reached a limit", "Reached a limit"]


async def test_an_elder_who_hops_every_day_can_reach_the_limit_of_strikes(w):
    """The post about who joined leaves elders out."""
    await w.rules(strikes=3)
    await member(w.db, "#BOB", role="admin")
    await w.goes("#BOB", "leave")
    await w.goes("#BOB", "join")
    await w.flag("#BOB", "strike", 3)
    await w.wait(hours=2, every=5)
    assert [said.splitlines()[0] for said in w.said()] == ["Reached a limit"]


async def test_rushed_heroes_wait_until_the_profile_is_read(w):
    w.bot.coc = coc.Client(raw_attribute=True)
    w.bot.coc._load_static()
    await w.rules(town_hall=18, heroes=10)
    w.now = NOW - timedelta(hours=1)
    for tag in ("#ALICE", "#BOB"):
        await w.heroes(tag, 40)  # from their last visit
    w.now = NOW
    await w.comes("#ALICE", "#BOB")
    await w.wait(minutes=45)
    assert w.said() == []
    await w.heroes("#ALICE", 77)
    await w.wait(minutes=1)
    [alice] = w.said()
    assert "TH17 **Alice** · Town Hall **17**, needs **18** · **18** rushed hero levels, at most 10" in alice
    assert "Bob" not in alice
    await w.wait(hours=1, minutes=13)
    assert len(w.said()) == 1
    await w.wait(minutes=1)
    _, bob = w.said()
    assert "TH17 **Bob** · Town Hall **17**, needs **18**\n" in bob  # his profile wasn't read in two hours


async def test_a_ban_doesnt_wait_for_a_profile(w):
    w.bot.coc = coc.Client(raw_attribute=True)
    w.bot.coc._load_static()
    await w.rules(heroes=10)
    await w.comes("#ALICE")
    await w.flag("#ALICE")
    await w.wait(minutes=31)
    assert "banned from this server's clans" in w.said()[0]


async def test_whoever_is_on_the_clans_cwl_roster(w):
    """For the CWL that's on or the next one. A roster doesn't say which one it's for."""
    await w.rules(town_hall=18)
    await w.comes("#ALICE", "#BOB", "#CARA", "#DAN", "#EVE", "#FINN", "#GUS")
    w.now = at(1, 5, 12, 20)
    await w.roster("Now", "#ALICE", when=at(12, 29))
    await w.roster("Late", "#BOB", when=at(1, 2))
    await w.roster("Set", "#GUS", when=at(12, 1), start_time=at(1, 1, 8).isoformat())
    await w.roster("Before", "#CARA", when=at(12, 2))
    await w.roster("Out", "#DAN", when=at(12, 29), group="Not participating")
    await w.roster("Crows", "#EVE", when=at(12, 29), clan=CROWS)
    await w.roster("War", "#EVE", when=at(12, 29), category="war")
    await w.roster("Next", "#FINN", when=at(1, 5), start_time=at(2, 1, 8).isoformat())
    await w.wait(minutes=30)
    lines = w.said()[0].splitlines()
    named = [name for name, more in zip(lines[1::2], lines[2::2], strict=True) if "CWL" in more]
    assert [re.search(r"\*\*(\w+)\*\*", name)[1] for name in named] == ["Alice", "Bob", "Finn", "Gus"]
    assert lines[2] == f"-# joined {ts(NOW)} · on this clan's CWL roster"


async def test_a_roster_with_a_date_is_for_the_cwl_of_that_month(w):
    await w.rules(town_hall=18)
    w.now = at(1, 13)  # January's CWL is over
    await w.comes("#ALICE", "#BOB", "#CARA", "#DAN")
    await w.roster("February", "#ALICE", when=at(1, 2), start_time=at(2, 1, 8).isoformat())
    await w.roster("January", "#BOB", when=at(1, 13), start_time=at(1, 1, 8).isoformat())
    await w.roster("Next", "#CARA", when=at(1, 12, 13))
    await w.roster("Deadline", "#DAN", when=at(1, 5), end_time=at(1, 31, 20).isoformat())
    await w.roster("Empty", when=at(1, 5))
    await w.wait(minutes=31)
    lines = w.said()[0].splitlines()
    assert ["CWL" in more for more in lines[2::2]] == [True, False, True, True]


async def test_what_the_alerts_about_flagged_players_said_there_isnt_told_twice(w):
    """They come at once, for every ban and strike, and may go to the same channel."""
    await w.db.set_server_log(SERVER, "flag_alert", LEADERS)
    await w.rules(town_hall=17, strikes=3)
    await w.comes("#ALICE", th=16)
    await w.comes("#BOB", "#CARA")
    await w.flag("#ALICE")
    await w.flag("#BOB")
    await w.flag("#CARA", "strike", 3)
    await w.wait(hours=25, every=10)
    assert w.said() == [
        "New member below the rules to join\n"
        "TH16 **Alice** · Town Hall **16**, needs **17**\n"
        f"-# joined {ts(NOW)}"
    ]


async def test_what_they_get_after_the_alert_is_told(w):
    """It said what there was as they joined."""
    await w.db.set_server_log(SERVER, "flag_alert", LEADERS)
    await w.rules(strikes=3)
    await w.comes("#BOB", "#CARA")
    await w.flag("#BOB", "strike", 2)
    await w.wait(hours=2, every=10)
    assert w.said() == []
    await w.flag("#BOB", "strike")
    await w.flag("#CARA")
    await w.wait(hours=30, every=10)
    assert w.said() == [
        "Check who joined\n"
        "TH17 **Cara** · banned from this server's clans\n"
        f"-# joined {ts(NOW)}\n"
        "TH17 **Bob** · **3** strikes (3 are too many)\n"
        f"-# joined {ts(NOW)}"
    ]


async def test_a_limit_of_strikes_thats_new_since_the_alert(w):
    """It said how many they have, not that they're too many. The ban was told."""
    await w.db.set_server_log(SERVER, "flag_alert", LEADERS)
    await w.comes("#BOB")
    await w.flag("#BOB")
    await w.flag("#BOB", "strike", 3)
    await w.wait(hours=2, every=10)
    await w.rules(strikes=3)
    await w.wait(hours=30, every=10)
    [said] = w.said()
    assert said == f"Check who joined\nTH17 **Bob** · **3** strikes (3 are too many)\n-# joined {ts(NOW)}"


async def test_alerts_in_another_channel_dont_reach_everybody_here(w):
    await w.db.set_server_log(SERVER, "flag_alert", OTHERS)
    await w.rules(town_hall=17)
    await w.comes("#BOB")
    await w.flag("#BOB")
    await w.wait(hours=1, every=10)
    assert "banned from this server's clans" in w.said()[0]


async def test_a_name_cant_change_how_the_post_looks(w):
    await w.rules(town_hall=17)
    await w.comes("#ALICE", th=16)
    await w.db.execute("UPDATE players SET name = '**[x](http://y)**'")
    await w.wait(minutes=31)
    assert r"\*\*\[x](http://y)\*\*" in w.leaders.sent[0][1]["embeds"][0].description


# ------------------------------------------------------------------ who reached a limit


async def idle(w, tag, wars):
    """Somebody who used none of their two attacks in some wars of the season."""
    for n in range(wars):
        await w.war(at(12, 29) + timedelta(days=2 * n, minutes=len(tag)), tag)


async def test_a_reached_limit_is_told_once(w):
    await w.rules(war_missed=4)
    await member(w.db, "#BOB")
    await idle(w, "#BOB", 1)
    await w.wait(hours=2)
    assert w.said() == []
    await w.war(at(1, 3), "#BOB")
    await w.wait(hours=1)
    assert w.said() == ["Reached a limit\nTH17 **Bob** · **4** missed war attacks (4 are too many)"]
    await w.war(at(1, 5), "#BOB")  # further over it is no news
    await w.wait(hours=3, every=10)
    w.restart()
    await w.wait(days=15, every=360)
    assert len(w.said()) == 1


async def test_whoever_is_over_a_limit_when_its_set_comes_in_one_post(w):
    for name in ("#ALICE", "#BOB", "#CARA"):
        await member(w.db, name)
    await idle(w, "#ALICE", 2)
    await idle(w, "#BOB", 1)
    await w.wait(hours=3, every=10)
    await w.rules(war_missed=4)
    await w.wait(hours=2)
    [first] = w.said()
    assert "Alice" in first and "Bob" not in first
    await w.rules(war_missed=2)  # stricter
    await w.wait(hours=2)
    assert w.said()[1:] == [
        "Reached a limit\n"
        "TH17 **Alice** · **4** missed war attacks (2 are too many)\n"
        "TH17 **Bob** · **2** missed war attacks (2 are too many)"
    ]
    await w.rules(war_missed=4)  # back to what it was
    await w.wait(hours=2)
    assert len(w.said()) == 2


async def test_a_limit_can_be_reached_again_in_the_next_season(w):
    await member(w.db, "#BOB", seen=at(12, 20))
    await w.rules(posts=["limits"], away=14)
    await w.wait(days=19, every=360)
    assert w.said() == ["Reached a limit\nTH17 **Bob** · not seen for **16** days (14 are too many)"]
    await w.wait(days=2, every=60)
    assert len(w.said()) == 2 and w.now > END


async def test_only_what_reached_a_limit_is_told_there(w):
    """Not a ban, which isn't a rule, nor what there's still time for."""
    await w.rules(posts=["limits"], war_missed=2, wars=4, town_hall=18, keep=["town_hall"])
    await member(w.db, "#ALICE")
    await member(w.db, "#BOB")
    await w.flag("#ALICE")
    await w.flag("#BOB")
    await idle(w, "#BOB", 1)
    await w.wait(hours=2)
    assert w.said() == ["Reached a limit\nTH17 **Bob** · **2** missed war attacks (2 are too many)"]


async def test_whoever_is_excused_from_all_rules_isnt_named(w):
    await w.rules(war_missed=2)
    await member(w.db, "#BOB")
    await idle(w, "#BOB", 1)
    await repo.skip(w.db, SERVER, RAVENS, ["#BOB"], "all", None, LEADER, NOW)
    await w.wait(hours=2)
    assert w.said() == []


async def test_after_a_start_the_clans_are_read_one_after_the_other(w):
    """Each once an hour, and never all of them in the same minute."""
    rooms = [Room(n) for n in range(1, 5)]
    for n, room in enumerate(rooms):
        clan, tag = f"#C{n}", f"#P{n}"
        await w.follow(clan, clan)
        w.bot.channels[room.id] = room
        await w.rules(clan, room.id, war_missed=2)
        await member(w.db, tag, clan=clan)
        await w.war(at(1, 1), tag, clan=clan)
    seen = []
    for _ in range(5):
        await w.wait(minutes=1)
        seen.append(sum(len(room.sent) for room in rooms))
    assert seen == [1, 2, 3, 4, 4]


async def test_a_long_list_takes_several_messages(w):
    """Each says who it's about, so whoever is in one that didn't arrive comes in a later one."""
    tags = [f"#MEMBER{n:02}" for n in range(50)]
    for tag in tags:
        await member(w.db, tag)
    await w.rules(war_missed=4, cwl_missed=1, away=14)
    for day in (28, 30):
        await w.war(at(12, day), *tags)
    await w.war(at(1, 2), *tags, kind="cwl")
    await w.wait(minutes=1)
    messages = w.said()
    assert len(messages) > 1
    named = [name for said in messages for name in re.findall(r"Member\d\d", said)]
    assert sorted(named) == [tag[1:].title() for tag in tags]
    await w.wait(hours=3)
    assert w.said() == messages


async def test_a_refusal_in_the_middle_of_a_long_list(w):
    tags = [f"#MEMBER{n:02}" for n in range(50)]
    for tag in tags:
        await member(w.db, tag)
    await w.rules(war_missed=4, cwl_missed=1, away=14)
    for day in (28, 30):
        await w.war(at(12, day), *tags)
    await w.war(at(1, 2), *tags, kind="cwl")
    room = w.leaders

    class Closing(Room):
        async def send(self, content=None, **kw):
            self.down = len(self.sent) == 1  # the second one is refused
            return await super().send(content, **kw)

    closing = w.bot.channels[LEADERS] = Closing(LEADERS)
    await w.wait(minutes=1)
    [first] = w.said(closing)
    w.bot.channels[LEADERS] = room
    await w.wait(hours=2)
    named = [name for said in [first, *w.said()] for name in re.findall(r"Member\d\d", said)]
    assert sorted(named) == [tag[1:].title() for tag in tags]


# ------------------------------------------------------------------ the season's report


async def test_the_report_comes_once_everything_in_it_is_over(w):
    """Here a war that began in it, and its Clan Games, which go on for three days more."""
    await member(w.db, "#ALICE")
    await member(w.db, "#BOB", (RAVENS, "join", at(1, 10)))
    await w.rules(posts=["report"], war_missed=2, games=1000)
    w.now = at(1, 24, 12)
    war = await w.war(w.now, "#BOB", state="inWar")
    await w.wait(days=2, every=60)
    await w.over(war)
    await w.wait(days=1, hours=20, every=60)
    assert w.said() == [] and w.now == at(1, 28, 8)
    await w.wait(hours=2)
    assert w.said() == [
        "\n".join(
            [
                "Requirements",
                "Season Dec 28 – Jan 25, 2027",
                "Reached a limit (1)",
                "-# Too many: 2 missed war attacks",
                "TH17 **Bob** · **2** missed war attacks",
                "Clan Games in January: fewer than 1,000 points (1)",
                "Alice **0**",
                "-# Too new to tell: Bob **0**",
            ]
        )
    ]
    w.restart()
    await w.wait(days=20, every=60)
    assert len(w.said()) == 1
    await w.wait(days=7, every=60)
    assert w.now > at(2, 22, 5) + timedelta(days=1)
    assert "Season Jan 25 – Feb 22, 2027" in w.said()[1]


async def test_it_waits_only_for_what_the_rules_are_about(w):
    """Not for the Clan Games of a clan without a rule on them. The hours after a season are for others."""
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], war_missed=2)
    w.now = END - timedelta(minutes=30)
    await w.wait(hours=2, minutes=59)
    assert w.said() == [] and w.now == at(1, 25, 7, 29)
    await w.wait(hours=1, minutes=1)
    assert w.said() == [
        "Requirements\nSeason Dec 28 – Jan 25, 2027\nNobody broke a rule, as far as ClashHero can tell."
    ]


async def test_a_rate_waits_for_the_cwl_that_began_in_the_season(w):
    """July's CWL begins in the season that ends on its twelfth, and is over some hours later."""
    end = datetime(2027, 7, 12, 5, tzinfo=UTC)
    assert game_season(end - timedelta(hours=1)).end == end
    await member(w.db, "#ALICE")
    w.now = end - timedelta(hours=1)
    await w.rules(posts=["report"], war_rate=50)
    await w.wait(hours=7, minutes=59)
    assert w.said() == []
    await w.wait(hours=1)
    [said] = w.said()
    assert "still on" not in said and "Still open" not in said


async def test_rules_to_join_alone_make_no_report(w):
    """A rule about the season that comes later is for the next one."""
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], town_hall=18, strikes=3, away=14)
    w.now = END
    await w.wait(days=2, every=60)
    await w.rules(posts=["report"], war_missed=2)
    await w.wait(days=20, every=60)
    assert w.said() == []


async def test_what_every_member_has_to_keep_to_is_in_a_report(w):
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], town_hall=18, keep=["town_hall"])
    w.now = END
    await w.wait(hours=4)
    needed = (
        "Below the rules for every member (1)\n-# Needed: Town Hall **18**\nTH17 **Alice** · Town Hall **17**"
    )
    assert needed in w.said()[0]


async def test_after_months_only_the_last_season_is_reported(w):
    """And not even that one when it's over for two weeks."""
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], war_missed=2)
    w.restart()
    w.now = at(5, 20)
    await w.wait(hours=2)
    [said] = w.said()
    assert "Season Apr 19 – May 17, 2027" in said


async def test_a_season_thats_over_for_two_weeks_is_let_go(w):
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], war_missed=2)
    w.now = at(5, 3, 5)  # after April 19
    await w.wait(days=14, every=60)
    assert w.said() == []
    await w.wait(hours=4)
    [said] = w.said()
    assert "Season Apr 19 – May 17, 2027" in said


async def test_a_report_that_didnt_arrive_is_still_due(w):
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], war_missed=2)
    w.now = END
    w.leaders.down = True
    await w.wait(hours=5)
    w.restart()
    w.leaders.down = False
    await w.wait(hours=1)
    assert len(w.said()) == 1


async def test_the_bot_stops_while_a_report_is_on_its_way(w):
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], war_missed=2)
    w.now, w.leaders.trouble = END + timedelta(hours=3), "stuck"
    loop = asyncio.create_task(w.wait(hours=1))
    while not w.leaders.tries:
        await asyncio.sleep(0)
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
    w.restart()
    w.leaders.trouble = ""
    await w.wait(hours=1)
    assert len(w.said()) == 1


async def test_a_long_report_takes_several_messages(w):
    """When the first is refused, so is the rest."""
    for n in range(50):
        await member(w.db, f"#MEMBER{n:02}", (RAVENS, "join", at(12, 1)))
    await w.rules(posts=["report"], war_missed=4, wars=1, games=1000, donations=100, wins=50, points=30)
    for day in (28, 30):
        await w.war(at(12, day), *(f"#MEMBER{n:02}" for n in range(50)))
    w.now, w.leaders.down = END + timedelta(days=4), True
    await w.wait(hours=2)
    assert w.leaders.tries == 2 and w.said() == []
    w.leaders.down = False
    await w.wait(hours=2)
    assert len(w.said()) > 1
    assert w.said()[0].startswith("Requirements (1/")
    assert len(set(re.findall(r"Member\d\d", "".join(w.said())))) == 50


async def test_a_report_with_nothing_left_for_everybody(w):
    """An elder who is new, and below the rules to join, is the leaders' business. It counts as told."""
    await member(w.db, "#ALICE", (RAVENS, "join", at(1, 10)), th=16, role="admin")
    await w.rules(posts=["report"], town_hall=17, war_missed=2)
    w.now, w.leaders.private = END, False
    await w.wait(hours=4)
    w.leaders.private = True
    await w.wait(days=3, every=60)
    assert w.said() == []


async def test_the_report_doesnt_say_that_the_rules_changed_when_the_channel_did(w):
    """It's by the rules of now, whoever changed what after the season."""
    await member(w.db, "#ALICE")
    await w.rules(posts=["report"], war_missed=2)
    changed = w.now = END + timedelta(hours=1)
    await repo.set_channel(w.db, SERVER, RAVENS, OTHERS, LEADER, changed)
    await w.wait(hours=4)
    assert w.said(w.others) == [
        "Requirements\n"
        "Season Dec 28 – Jan 25, 2027\n"
        f"By the rules as they are now. The setup was last changed on {ts(changed, 'D')}.\n"
        "Nobody broke a rule, as far as ClashHero can tell."
    ]


async def test_a_season_without_clan_games_has_none_to_wait_for(w):
    """It ends on the 22nd, some hours before they begin."""
    await member(w.db, "#ALICE")
    w.now = at(2, 1)
    assert season_games(game_season(w.now)) is None
    await w.rules(posts=["report"], games=1000)
    w.now = at(2, 22, 5)
    await w.wait(hours=4)
    [said] = w.said()
    assert "Season Jan 25 – Feb 22, 2027" in said and "Clan Games: none began" in said


# ------------------------------------------------------------------ all of them


async def everything(w, clan=RAVENS, name="BOB", **kw):
    """Somebody whom each of the posts will be about: at the end of a season, one by one."""
    w.now = END + timedelta(hours=1)
    await w.rules(clan, town_hall=17, war_missed=2, **kw)
    await w.db.execute("UPDATE clan_requirements SET reported_season = '2026-11-30'")
    await member(w.db, f"#{name}", clan=clan)
    await w.war(at(1, 24), f"#{name}", clan=clan)
    await w.war(w.now, f"#{name}", clan=clan)
    await w.comes(f"#NEW{name}", clan=clan, th=16)


TITLES = ["New member below the rules to join", "Reached a limit", "Requirements"]


def titles(w, channel=None):
    return sorted(said.splitlines()[0] for said in w.said(channel))


async def test_each_of_the_posts(w):
    await everything(w)
    await w.wait(hours=4)
    assert titles(w) == TITLES


@pytest.mark.parametrize("old", ["clans", "players", "wars", "raids"])
async def test_nothing_is_posted_while_the_bots_data_is_old(w, old):
    await everything(w)
    stale = {old}
    w.bot.collector = NS(fresh_for=lambda *loops: stale.isdisjoint(loops), in_maintenance=False)
    await w.wait(hours=4, every=5)
    assert w.said() == []
    stale.clear()
    await w.wait(hours=1)
    assert titles(w) == TITLES


async def test_a_channel_that_refuses_is_tried_again_every_hour(w):
    await everything(w)
    w.leaders.down = True
    await w.wait(hours=4)
    assert w.leaders.tries <= 3 * 4
    w.leaders.down = False
    await w.wait(hours=1)
    assert titles(w) == TITLES


async def test_a_channel_thats_gone(w):
    await everything(w)
    del w.bot.channels[LEADERS]
    await w.wait(hours=4, every=5)
    await repo.set_channel(w.db, SERVER, RAVENS, OTHERS, LEADER, w.now)  # a leader picks another one
    await w.wait(hours=1)
    assert titles(w, w.others) == TITLES


async def test_trouble_with_discord_is_waited_out(w, quick_clock):
    await everything(w)
    w.leaders.trouble = "down"
    await w.wait(hours=4, every=10)
    assert w.said() == []
    w.leaders.trouble = ""
    await w.wait(minutes=1)
    assert titles(w) == TITLES


async def test_a_message_whose_answer_got_lost_isnt_sent_twice(w, quick_clock):
    await everything(w)
    w.leaders.trouble = "lost"
    await w.wait(hours=3, every=10)
    assert titles(w) == TITLES
    w.leaders.trouble = ""
    await w.wait(hours=2)
    assert titles(w) == TITLES


async def test_a_channel_that_everybody_can_read_gets_no_strikes_or_bans(w):
    """They count as told: opening the channel to the leaders alone later doesn't bring up what's old."""
    w.leaders.private = False
    await w.rules(town_hall=17, war_missed=2, strikes=3)
    for name in ("#ALICE", "#BOB"):
        await member(w.db, name)
        await w.flag(name, "strike", 3)
    await w.war(at(1, 1), "#BOB")
    await w.comes("#CARA", th=16)
    await w.comes("#DAN")
    await w.flag("#CARA")
    await w.flag("#DAN")
    await w.wait(hours=2)
    everything_said = "\n".join(w.said())
    assert titles(w) == TITLES[:2]
    assert not re.search("strike|ban|Alice|Dan", everything_said)
    assert "Bob" in everything_said and "Cara" in everything_said
    w.leaders.private = True
    await w.wait(hours=30, every=10)
    assert len(w.said()) == 2


async def test_a_report_for_everybody_names_who_broke_a_rule(w):
    """Only their strikes are left out of it."""
    w.leaders.private = False
    await member(w.db, "#ALICE")
    await w.flag("#ALICE", "strike", 3)
    await w.rules(posts=["report"], donations=100, strikes=3)
    w.now = END
    await w.wait(hours=4, every=5)
    [said] = w.said()
    assert "Alice" in said and "strike" not in said


async def test_a_report_for_everybody_has_no_doubts_or_excuses(w):
    await member(w.db, "#ALICE", (RAVENS, "join", at(1, 20)))
    await member(w.db, "#BOB")
    await w.rules(posts=["report"], donations=100)
    await repo.skip(w.db, SERVER, RAVENS, ["#BOB"], "all", None, LEADER, NOW)
    w.now = END
    for private in (False, True):
        w.leaders.private = private
        await w.db.execute("UPDATE clan_requirements SET reported_season = '2026-11-30'")
        await w.wait(hours=4)
        w.leaders.known.clear()
    everybody, leaders = w.said()
    assert everybody.endswith("Nobody broke a rule, as far as ClashHero can tell.")
    assert "Excused\nBob (from all rules)" in leaders and "Can't tell" in leaders


async def test_a_clan_thats_taken_off_the_server(w):
    """Its rules stay for when it's linked again, but not its channel."""
    await everything(w)
    await w.db.remove_guild_clan(SERVER, RAVENS)
    await w.wait(hours=4, every=5)
    await w.db.add_guild_clan(SERVER, RAVENS)
    await w.wait(hours=4, every=5)
    assert w.said() == []


async def test_a_server_the_bot_isnt_on(w, caplog):
    await everything(w)
    w.bot.here = False
    await w.wait(hours=4, every=5)
    assert w.said() == [] and not caplog.records


async def test_an_outage_of_the_server_is_waited_out(w, caplog):
    await everything(w)
    w.bot.outage = True
    await w.wait(hours=4, every=5)
    assert w.said() == [] and not caplog.records
    w.bot.outage = False
    await w.wait(minutes=1)
    assert titles(w) == TITLES


@pytest.mark.parametrize("post", repo.POSTS)
async def test_each_of_them_can_be_switched_off(w, post):
    await everything(w, posts=[post])
    await w.wait(hours=4, every=5)
    assert titles(w) == [TITLES[repo.POSTS.index(post)]]


async def test_a_leader_changes_something_while_a_post_is_on_its_way(w):
    """Whatever it is, the clan is read again with it."""
    await everything(w)
    w.leaders.archived = True  # so Discord has to be asked who can read it
    later = {"by": LEADER, "now": w.now}
    changes = iter(
        [
            lambda: repo.set_posts(w.db, SERVER, RAVENS, ["limits", "report"], **later),
            lambda: repo.save_rules(w.db, SERVER, RAVENS, {"war_missed": None, "wars": 1}, **later),
            lambda: repo.set_channel(w.db, SERVER, RAVENS, OTHERS, **later),
        ]
    )

    async def meanwhile():
        if change := next(changes, None):
            await change()

    w.bot.meanwhile = meanwhile
    await w.wait(hours=4)
    assert w.said() == []
    [said] = w.said(w.others)
    assert (
        said.startswith("Requirements\n")
        and "Wars they attacked in: none" in said
        and "missed war" not in said
    )


async def test_discord_doesnt_say_who_can_read_the_channel(w):
    """What's for leaders only must not end up where everybody reads it."""
    await everything(w)
    w.leaders.archived = True

    async def no_answer():
        raise discord.DiscordServerError(NS(status=503, reason="Service Unavailable"), "try again later")

    w.bot.meanwhile = no_answer
    await w.wait(hours=4, every=5)
    assert w.leaders.tries == 0
    w.bot.meanwhile = None
    await w.wait(minutes=1)
    assert titles(w) == TITLES


async def test_trouble_with_one_clan_isnt_the_others(w, caplog):
    await everything(w, posts=["joins", "limits", "report"])
    await everything(w, CROWS, "CARA", channel=OTHERS)
    for tag in ("#BOB", "#NEWBOB"):
        await w.db.execute(
            "INSERT INTO snapshot_cache (key, data, updated_at) VALUES (?, 'broken', 'x')", (f"player:{tag}",)
        )
    with caplog.at_level(logging.ERROR):
        await w.wait(hours=4)
    assert titles(w, w.others) == TITLES and w.said() == []
    assert 0 < len(caplog.records) <= 3 * 4  # not every minute
    await w.db.execute("DELETE FROM snapshot_cache")
    await w.wait(hours=1)
    assert titles(w) == TITLES


async def test_the_loop_of_the_commands_runs_them(w):
    """By the real clock, so with somebody who joined an hour before now."""
    w.now = datetime.now(UTC) - timedelta(hours=1)
    await w.rules(posts=["joins"], town_hall=17)
    await w.comes("#ALICE", th=16)
    await Requirements(w.bot).tell_leaders()
    assert "Alice" in w.said()[0]


async def test_nobody_posts_for_a_clan_without_a_channel_or_rules(w):
    await w.rules(channel=None, town_hall=17)
    await w.rules(CROWS, OTHERS)
    await w.comes("#ALICE", th=16)
    await w.comes("#BOB", th=16, clan=CROWS)
    await w.wait(hours=2, every=5)
    assert w.said() == [] and w.said(w.others) == []
