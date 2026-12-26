"""A clan's war posts as its channels get them. The collector looks at a fake Clash API every two minutes,
as on the server; the real Logs and CWL cogs make the posts, and the real outbox sends them."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_war_endings import CLAN, Bot, FakeAPI, War

from clashhero import events as ev
from clashhero.cogs import logs as logs_mod
from clashhero.cogs._log_panel import USUAL_LOGS
from clashhero.cogs.cwl import CWL
from clashhero.repos import war as war_repo
from clashhero.services import collector as collector_mod
from clashhero.services.collector import Collector
from clashhero.utils import seasons

PREP = datetime(2027, 1, 1, 9, tzinfo=UTC)  # the preparation day of January's round 1 begins
DAY, MINUTE = timedelta(days=1), timedelta(minutes=1)
LOOK = 2 * MINUTE  # how often the collector looks at the wars


class Message:
    """A post in a channel, as it reads by now."""

    def __init__(self, channel, embed, content):
        self.id, self.channel = 1000 * channel.id + len(channel.messages), channel
        self.embed, self.content, self.edits = embed, content, 0

    async def edit(self, *, embed):
        if self.channel.gone:
            raise discord.NotFound(NS(status=404, reason="gone"), "Unknown Message")
        self.embed, self.edits = embed, self.edits + 1

    @property
    def fields(self) -> dict[str, str]:
        return {f.name: f.value for f in self.embed.fields}

    @property
    def text(self) -> str:
        return "\n".join([self.embed.description or "", *(f"{k}\n{v}" for k, v in self.fields.items())])

    def __str__(self) -> str:
        """Its title and the first words in bold: "CWL round 2 vs Clan O2: Battle day"."""
        bold, title = re.search(r"\*\*(.+?)\*\*", self.embed.description or ""), self.embed.title or ""
        return title + (f": {bold[1]}" if bold and " vs " in title else "")


class Channel:
    """``refuses``: the beginnings of the posts (as ``str(Message)``) that Discord won't take; ``back_at``:
    when (on the loop's clock) it answers again after an outage."""

    def __init__(self, channel_id):
        self.id, self.messages, self.gone, self.refuses, self.back_at = channel_id, [], False, (), 0.0

    async def send(self, *, embed, content=None, **kw):
        if asyncio.get_running_loop().time() < self.back_at:
            raise discord.DiscordServerError(NS(status=503, reason="Service Unavailable", headers={}), "")
        message = Message(self, embed, content)
        if str(message).startswith(tuple(self.refuses)):
            raise discord.HTTPException(NS(status=400, reason="Bad Request"), "Invalid Form Body")
        self.messages.append(message)
        return message

    @property
    def told(self) -> list[str]:
        return [str(m) for m in self.messages]

    def find(self, start: str) -> Message:
        [message] = [m for m in self.messages if str(m).startswith(start)]
        return message


class Server(Bot):
    """The bot on a server with a channel for the clan's logs and another one for leaders."""

    def __init__(self, db, api):
        super().__init__(db, api)
        self.channels = {n: Channel(n) for n in (100, 200)}
        self.cwl = CWL(self)

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_cog(self, name):
        return self.cwl if name == "CWL" else None


@pytest.fixture
async def world(db, monkeypatch):
    """The clan with the usual logs on in one channel. ``look`` is one look of the collector at a time of
    January, with every clock moved there; ``watch`` is one every two minutes."""

    class Clock(datetime):
        at = PREP

        @classmethod
        def now(cls, tz=None):
            return cls.at

    for module in (collector_mod, logs_mod, war_repo):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(seasons, "utcnow", lambda: Clock.at)
    await db.add_guild_clan(1, CLAN)
    await db.execute("UPDATE guild_clans SET added_at = '2026-12-06 14:23:34'")
    for log_type in USUAL_LOGS:
        await db.set_clan_log(1, CLAN, log_type, 100)
    api = FakeAPI(PREP)
    bot = Server(db, api)
    out = NS(db=db, api=api, bot=bot, col=Collector(bot), channel=bot.channels[100], other=bot.channels[200])

    async def look(at: datetime) -> None:
        Clock.at = api.now = at
        await out.col._poll_wars()
        await bot.settle()
        await bot.logs.flush_now()

    async def watch(start: datetime, end: datetime) -> None:
        while start <= end:
            await look(start)
            start += LOOK

    async def restart() -> None:
        """The bot read the clan with its last look, and starts anew on the same database."""
        await out.col._poll_clan(CLAN, Clock.at)
        out.bot.logs, out.col = logs_mod.Logs(out.bot), Collector(out.bot)
        await out.col._load()

    out.look, out.watch, out.restart = look, watch, restart
    return out


def january(gap: timedelta = 40 * timedelta(seconds=1), rounds: int = 7, others_later=timedelta(0)):
    """(the clan's wars, the group's other wars) of January's CWL. Each battle day begins ``gap`` after
    the one before is over, and the other wars of a round end ``others_later`` than the clan's. Ann and
    Bob attack in every round, Cid never does."""
    ours, others = [], []
    for r in range(1, rounds + 1):
        war = War(PREP + (r - 1) * (DAY + gap), f"#O{r}", war_tag=f"#W{r}", flipped=r % 2 == 0)
        war.attack(war.start + timedelta(hours=1), "#A1", "#Z1", 2)
        war.attack(war.start + timedelta(hours=2), "#A2", "#Z2", 3)
        war.attack(war.start + timedelta(hours=3), "#Z1", "#A1", 1)
        ours.append(war)
        other = War(war.prep, "#P2", war_tag=f"#V{r}")
        other.clan, other.end = "#P1", other.end + others_later
        others.append(other)
    return ours, others


def round_change(n: int) -> list[str]:
    """What the channel gets when round ``n`` is over and the next battle day begins."""
    return [
        f"CWL round {n} vs Clan O{n}: Round {n} won",
        "Missed attacks",
        *([f"CWL round {n + 1} vs Clan O{n + 1}: Battle day"] if n < 7 else []),
        *([f"CWL round {n + 2} vs Clan O{n + 2}: Preparation day"] if n < 6 else []),
    ]


# ------------------------------------------------------------------ in the right order


@pytest.mark.parametrize("seconds", [50, 75, 115])
@pytest.mark.parametrize("gap", [40, 7 * 60])
async def test_a_round_is_told_to_its_end_before_the_next_battle_day(world, gap, seconds):
    """The next battle day begins at once or after some minutes, and the collector's look finds the end
    that many seconds late: within the first minute, or both together."""
    world.api.rounds, world.api.others = january(timedelta(seconds=gap))
    for n, war in enumerate(world.api.rounds, 1):
        await world.look(war.end - 5 * MINUTE)
        world.channel.messages.clear()
        await world.watch(war.end + timedelta(seconds=seconds), war.end + 18 * MINUTE)
        assert world.channel.told == round_change(n)


@pytest.fixture
async def round_1_ends(world):
    """Round 1 is over in five minutes; the posts about that are to come."""
    world.api.rounds, world.api.others = january()
    end = world.api.rounds[0].end
    await world.look(end - 5 * MINUTE)
    world.channel.messages.clear()
    return end


@pytest.mark.parametrize("old", ["#W1", "#W2", "leaguegroup"])
async def test_the_order_is_right_though_the_game_repeats_an_old_answer(world, round_1_ends, old):
    """It repeats each one about a CWL war or group for ten minutes: here the one from a minute before the
    round's end."""
    world.api.repeats, world.api.answered = 10 * MINUTE, {old: round_1_ends - MINUTE}
    await world.watch(round_1_ends + LOOK, round_1_ends + 7 * LOOK)
    assert world.channel.told == round_change(1)


async def test_the_order_is_right_though_the_game_doesnt_answer_at_once(world, round_1_ends):
    world.api.failing.add("#W1")
    await world.look(round_1_ends + LOOK)
    world.api.failing.clear()
    await world.look(round_1_ends + 2 * LOOK)
    assert world.channel.told == round_change(1)


async def test_a_battle_day_that_began_before_the_round_was_over_is_told_after_it(world):
    """Two of December's did, by up to 43 seconds."""
    world.api.rounds, world.api.others = january(timedelta(seconds=-43))
    end = world.api.rounds[0].end
    await world.look(end - 5 * MINUTE)
    world.channel.messages.clear()
    await world.watch(end - timedelta(seconds=10), end + 2 * LOOK)
    assert world.channel.told == round_change(1)


async def test_the_next_battle_day_waits_a_quarter_of_an_hour_at_most(world, round_1_ends):
    world.api.as_of["#W1"] = round_1_ends - MINUTE  # the game never shows the end
    await world.watch(round_1_ends + LOOK, round_1_ends + 6 * LOOK)
    assert world.channel.told == []
    await world.watch(round_1_ends + 7 * LOOK, round_1_ends + 8 * LOOK)
    assert world.channel.told == round_change(1)[2:]


async def test_an_attack_made_while_the_battle_day_waited_is_told_below_it(world, round_1_ends):
    await world.db.set_clan_log(1, CLAN, "cwl_attacks", 100)
    war = world.api.rounds[1]
    war.attack(war.start + 4 * MINUTE, "#A3", "#Z3", 3)
    world.api.as_of["#W1"] = round_1_ends - MINUTE
    await world.watch(round_1_ends + LOOK, round_1_ends + 5 * LOOK)
    world.api.as_of.clear()
    await world.look(round_1_ends + 6 * LOOK)
    result, missed, battle_day, preparation = round_change(1)
    assert world.channel.told == [result, missed, battle_day, "", preparation]
    attack = world.channel.messages[3]
    assert "[Cid]" in attack.text and between(attack) == [war.start, round_1_ends + 6 * LOOK]


@pytest.mark.parametrize(("minutes", "news"), [(29, True), (31, False)])
async def test_a_battle_days_first_attacks_are_news_as_long_as_its_start_is(
    world, round_1_ends, minutes, news
):
    """The bot was off since shortly before."""
    await world.db.set_clan_log(1, CLAN, "cwl_attacks", 100)
    war = world.api.rounds[1]
    war.attack(war.start + 4 * MINUTE, "#A3", "#Z3", 3)
    await world.look(war.start + minutes * MINUTE)
    result, missed, battle_day, preparation = round_change(1)
    assert world.channel.told == [result, missed, *([battle_day, ""] if news else []), preparation]


async def test_an_attack_is_told_after_the_battle_day_that_came_with_it(world):
    await world.db.set_clan_log(1, CLAN, "war_attacks", 100)
    war = world.api.war = War(PREP)
    await world.look(war.start - MINUTE)
    world.channel.messages.clear()
    war.attack(war.start + timedelta(seconds=30), "#A1", "#Z1", 3)
    await world.look(war.start + MINUTE)
    battle_day, attack = world.channel.messages
    assert "Battle day" in battle_day.text and "[Ann]" in attack.text


async def test_an_attack_is_told_before_the_result_that_came_with_it(world):
    await world.db.set_clan_log(1, CLAN, "war_attacks", 100)
    war = world.api.war = War(PREP)
    await world.look(war.end - LOOK)
    world.channel.messages.clear()
    war.attack(war.end - MINUTE, "#A1", "#Z1", 3)
    await world.look(war.end + MINUTE)
    attack, result, missed = world.channel.messages
    assert "[Ann]" in attack.text and "**Victory**" in result.text and "missed" in missed.text


async def test_a_long_outage_doesnt_end_in_a_flood_of_old_war_posts(world, quick_clock):
    """Each post waits for two minutes at most, not for as long as the ones before it did."""
    await world.db.set_clan_log(1, CLAN, "war_attacks", 100)
    war = world.api.war = War(PREP)
    await world.look(war.start + LOOK)
    world.channel.messages.clear()
    row = dict(await world.db.fetchone("SELECT * FROM wars"))
    attack = {"is_opponent": 0, "stars": 3, "destruction": 100.0}
    world.channel.back_at = (began := quick_clock()) + 3600
    for _ in range(40):
        world.bot.dispatch("clash_war_attack", ev.WarAttackMade(CLAN, row, attack, "Ann", "Zed"))
    await world.bot.settle()
    assert quick_clock() - began < 200 and world.channel.messages == []


# ------------------------------------------------------------------ each piece of news once

DAN = ("#A4", "Dan", 15, 3)
PREP_3, LINEUP_3 = "CWL round 3 vs Clan O3", "CWL round 3 lineup"


@pytest.fixture
async def dan_comes_in(world):
    """Round 3's preparation begins with Dan in Cid's place; the clan's posts about it are to come."""
    world.api.rounds, world.api.others = january()
    for war in world.api.rounds[2:]:
        war.ours = [*war.ours[:2], DAN]
    start = world.api.rounds[2].prep
    await world.watch(start - 3 * LOOK, start - LOOK)
    world.channel.messages.clear()
    return lambda: world.look(start + MINUTE)


def names_of(message: Message) -> set[str]:
    return {name for name in ("Ann", "Bob", "Cid", "Dan", "Eve") if name in message.text}


async def test_a_channel_with_both_logs_reads_the_new_lineup_once(world, dan_comes_in):
    await dan_comes_in()
    [prep] = [m for m in world.channel.messages if m.embed.title in (PREP_3, LINEUP_3)]
    assert prep.embed.title == PREP_3 and names_of(prep) == {"Cid", "Dan"}


async def test_another_channel_still_gets_the_lineup(world, dan_comes_in):
    await world.db.set_clan_log(1, CLAN, "cwl_lineup_change", 200)
    await dan_comes_in()
    assert LINEUP_3 not in world.channel.told
    [lineup] = world.other.messages
    assert str(lineup) == LINEUP_3 and names_of(lineup) == {"Cid", "Dan"}


async def test_the_lineup_goes_out_when_the_preparation_post_failed(world, dan_comes_in):
    world.channel.refuses = (PREP_3,)
    await dan_comes_in()
    assert LINEUP_3 in world.channel.told


@pytest.mark.parametrize(("roles", "told"), [((None, 7), True), ((7, 7), False), ((7, None), False)])
async def test_a_lineup_log_with_a_role_of_its_own_still_pings_it(world, dan_comes_in, roles, told):
    for log_type, role in zip(("war_state", "cwl_lineup_change"), roles, strict=True):
        await world.db.set_clan_log(1, CLAN, log_type, 100, role)
    await dan_comes_in()
    assert (LINEUP_3 in world.channel.told) is told


def everyone_attacks(war: War) -> War:
    for n, (tag, *_) in enumerate(war.ours * war.per_member):
        war.attack(war.start + timedelta(hours=1, minutes=n), tag, war.theirs[n % 3][0], 3)
    return war


@pytest.mark.parametrize("cwl", [True, False])
async def test_a_channel_with_both_logs_reads_once_that_nobody_missed(world, cwl):
    war = everyone_attacks(War(PREP, war_tag="#W1" if cwl else None))
    world.api.rounds, world.api.war = ([war], None) if cwl else ([], war)
    await world.db.set_clan_log(2, CLAN, "cwl_missed" if cwl else "war_missed", 200)  # another server's
    await world.look(war.end - LOOK)
    world.channel.messages.clear()
    await world.look(war.end + MINUTE)
    [result] = world.channel.messages
    assert "none missed" in result.text
    [missed] = world.other.messages
    assert "Everyone used all their attacks" in missed.text


async def test_that_nobody_missed_is_still_posted_when_the_result_doesnt_say_it(world, monkeypatch):
    def broken(*args):
        raise ValueError("odd data")

    monkeypatch.setattr(logs_mod, "summarize_war", broken)
    world.api.rounds = [war := everyone_attacks(War(PREP, war_tag="#W1"))]
    await world.look(war.end - LOOK)
    world.channel.messages.clear()
    await world.look(war.end + MINUTE)
    [result, missed] = world.channel.messages
    assert "missed" not in result.text and "Everyone used all their attacks" in missed.text


async def test_who_missed_attacks_still_gets_a_post_below_the_result(world):
    world.api.rounds, world.api.others = january()
    end = world.api.rounds[0].end
    await world.look(end - LOOK)
    world.channel.messages.clear()
    await world.look(end + MINUTE)
    assert world.channel.told == round_change(1)[:2] and names_of(world.channel.messages[1]) == {"Cid"}


# ------------------------------------------------------------------ changes during the preparation day

EVE = ("#A5", "Eve", 14, 2)
BATTLE_3 = "CWL round 3 vs Clan O3: Battle day"


def lineup(world, *players) -> None:
    """The leader puts these into round 3's lineup, and the rounds after begin with it."""
    for war in world.api.rounds[2:]:
        war.ours = list(players)


@pytest.fixture
async def round_3(world):
    """Round 3's battle day is about to begin; ``changes``: what happens on its preparation day, by hours
    from its start (0: before the bot's first look)."""
    world.api.rounds, world.api.others = january()
    war = world.api.rounds[2]
    ann, bob, cid = war.ours

    async def play(changes: dict[int, tuple], restart_after: int | None = None) -> None:
        await world.look(war.prep - LOOK)
        for hour in range(0, 24, 5):
            if hour in changes:
                lineup(world, *changes[hour])
            await world.look(war.prep + hour * timedelta(hours=1) + MINUTE)
            if hour == restart_after:
                await world.restart()
        for channel in (world.channel, world.other):
            channel.messages = [m for m in channel.messages if "round 3" in str(m)]
        await world.watch(war.start - LOOK, war.start + 3 * LOOK)
        for channel in (world.channel, world.other):
            channel.messages = [m for m in channel.messages if "round 3" in str(m)]

    return NS(play=play, ann=ann, bob=bob, cid=cid)


async def test_a_lineup_changed_during_the_preparation_stands_in_the_battle_day_post(world, round_3):
    await round_3.play({5: (round_3.ann, round_3.bob, DAN)})
    assert world.channel.told == [f"{PREP_3}: Preparation day", BATTLE_3]
    prep, battle = world.channel.messages
    assert "Lineup changes" not in prep.text
    assert "Lineup changes from round 2" in battle.text
    changes = battle.text.split("Lineup changes from round 2")[1]
    assert re.search(r"▲ TH15 \[Dan\].*\n▼ TH14 \[Cid\]", changes)
    assert "Ann" not in changes and "Bob" not in changes


async def test_the_battle_day_post_says_nothing_about_a_lineup_that_stayed(world, round_3):
    await round_3.play({0: (round_3.ann, round_3.bob, DAN)})
    prep, battle = world.channel.messages
    assert names_of(prep) == {"Cid", "Dan"} and names_of(battle) == set()


async def test_a_lineup_changed_twice_is_told_as_it_ended_up(world, round_3):
    await round_3.play({0: (round_3.ann, round_3.bob, DAN), 5: (round_3.ann, EVE, DAN)})
    prep, battle = world.channel.messages
    assert names_of(prep) == {"Cid", "Dan"}
    assert re.search(r"▲ TH14 \[Eve\].*\n▲ TH15 \[Dan\].*\n▼ TH15 \[Bob\].*\n▼ TH14 \[Cid\]", battle.text)


async def test_another_channel_gets_the_late_change_too(world, round_3):
    await world.db.set_clan_log(1, CLAN, "cwl_lineup_change", 200)
    await round_3.play({0: (round_3.ann, round_3.bob, DAN), 5: (round_3.ann, EVE, DAN)})
    assert world.channel.told == [f"{PREP_3}: Preparation day", BATTLE_3]
    assert world.other.told == [LINEUP_3, LINEUP_3]
    assert [names_of(m) for m in world.other.messages] == [{"Cid", "Dan"}, {"Bob", "Cid", "Dan", "Eve"}]


async def test_a_restart_doesnt_tell_a_late_change_before_the_battle_day(world, round_3):
    """The bot finds the preparation again. Told then, only the lineup log's channel would hear of it."""
    await world.db.set_clan_log(1, CLAN, "cwl_lineup_change", 200)
    await round_3.play({5: (round_3.ann, round_3.bob, DAN)}, restart_after=10)
    assert world.channel.told == [f"{PREP_3}: Preparation day", BATTLE_3]
    [lineup_post] = world.other.messages
    assert lineup_post.embed.timestamp == world.api.rounds[2].start
    assert names_of(lineup_post) == names_of(world.channel.messages[1]) == {"Cid", "Dan"}


@pytest.mark.parametrize("changed", [False, True])
async def test_a_restart_during_the_preparation_repeats_no_lineup(world, round_3, changed):
    later = {10: (round_3.ann, EVE, DAN)} if changed else {}
    await round_3.play({0: (round_3.ann, round_3.bob, DAN), **later}, restart_after=5)
    prep, battle = world.channel.messages
    assert names_of(prep) == {"Cid", "Dan"}
    assert names_of(battle) == ({"Bob", "Cid", "Dan", "Eve"} if changed else set())


async def test_round_ones_lineup_has_nothing_to_differ_from(world):
    world.api.rounds, world.api.others = january()
    war = world.api.rounds[0]
    await world.look(war.prep + MINUTE)
    war.ours = [*war.ours[:2], DAN]
    await world.look(war.start - LOOK)
    await world.look(war.start + LOOK)
    assert names_of(world.channel.find("CWL round 1 vs Clan O1: Battle day")) == set()


# ------------------------------------------------------------------ the place after a round


def asked(world) -> int:
    """How often the game was asked for the group's other wars."""
    return sum(world.api.calls[w.war_tag] for w in world.api.others)


async def test_every_result_gets_the_place_once_the_round_is_over(world):
    """The group's other wars end five minutes later, so the result can't say it at first. Then the same
    message says it: no second post, and nobody is pinged again."""
    world.api.rounds, world.api.others = january(timedelta(minutes=7), others_later=5 * MINUTE)
    for n, war in enumerate(world.api.rounds, 1):
        await world.look(war.end - LOOK)
        world.channel.messages.clear()
        await world.watch(war.end + LOOK, war.end + 2 * LOOK)
        assert world.channel.told == round_change(n)[:2]
        result = world.channel.messages[0]
        assert "Standing" not in result.text
        await world.look(war.end + 3 * LOOK)
        assert re.search(r"tanding\n.*\*\*1st\*\* of", result.text)
        await world.watch(war.end + 4 * LOOK, war.end + 9 * LOOK)
        assert world.channel.told == round_change(n) and result.edits == 1


@pytest.mark.parametrize("rounds", [7, 5])
async def test_only_the_last_rounds_standing_is_final(world, rounds):
    world.api.rounds, world.api.others = january(timedelta(minutes=7), rounds)
    for n in (rounds - 1, rounds):
        end = world.api.rounds[n - 1].end
        await world.watch(end - LOOK, end + LOOK)
        [heading] = [name for name in world.channel.find(f"CWL round {n} vs Clan O{n}: Round").fields][-1:]
        assert heading == ("Final standing" if n == rounds else "Standing")


async def test_the_place_stands_once_in_each_channels_result(world):
    await world.db.set_clan_log(2, CLAN, "war_state", 200)  # another server's
    world.api.rounds, world.api.others = january(timedelta(minutes=30))
    end = world.api.rounds[0].end
    await world.watch(end - LOOK, end + LOOK)
    for channel in (world.channel, world.other):
        names = [f.name for f in channel.find("CWL round 1 vs Clan O1: Round 1 won").embed.fields]
        assert names.count("Standing") == 1 and names[-1] == "Standing"


async def test_the_game_isnt_asked_for_the_place_before_the_last_war_should_be_over(world):
    world.api.rounds, world.api.others = january(timedelta(minutes=30), others_later=20 * MINUTE)
    end = world.api.rounds[0].end
    await world.look(end - LOOK)
    await world.look(end + MINUTE)
    before = asked(world)
    await world.watch(end + 3 * MINUTE, end + 19 * MINUTE)
    assert asked(world) == before
    await world.watch(end + 21 * MINUTE, end + 23 * MINUTE)
    assert "Standing" in world.channel.find("CWL round 1 vs Clan O1: Round 1 won").text


async def test_the_game_is_asked_for_the_place_for_two_hours_at_most(world):
    world.api.rounds, world.api.others = january(timedelta(hours=4))
    end = world.api.rounds[0].end
    world.api.as_of["#V1"] = end - MINUTE  # the game never shows the other war's end
    await world.watch(end - LOOK, end + timedelta(hours=1, minutes=50))
    before = asked(world)
    await world.watch(end + timedelta(hours=1, minutes=52), end + timedelta(hours=1, minutes=58))
    assert asked(world) > before
    await world.look(end + timedelta(hours=2, minutes=5))
    before = asked(world)
    world.api.as_of.clear()
    await world.watch(end + timedelta(hours=2, minutes=7), end + timedelta(hours=3))
    assert asked(world) == before
    assert "Standing" not in world.channel.find("CWL round 1 vs Clan O1: Round 1 won").text


async def test_a_deleted_result_needs_no_place(world, caplog):
    world.api.rounds, world.api.others = january(timedelta(minutes=30), others_later=5 * MINUTE)
    end = world.api.rounds[0].end
    await world.watch(end - LOOK, end + LOOK)
    world.channel.gone = True
    await world.look(end + 7 * MINUTE)
    before = asked(world)
    await world.watch(end + 9 * MINUTE, end + 20 * MINUTE)
    assert asked(world) == before
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


# ------------------------------------------------------------------ found late


def stamp(at: datetime, style: str = "R") -> str:
    return f"<t:{int(at.timestamp())}:{style}>"


@pytest.mark.parametrize("cwl", [True, False])
@pytest.mark.parametrize(("off", "late"), [(13 * MINUTE, False), (timedelta(hours=4), True)])
async def test_posts_about_a_wars_end_say_when_that_was(world, cwl, off, late):
    """The bot was off as it ended. The time in their footers is the end's, not the one they were found at."""
    war = War(PREP, war_tag="#W1" if cwl else None)
    world.api.rounds, world.api.war = ([war], None) if cwl else ([], war)
    await world.look(war.end - LOOK)
    world.channel.messages.clear()
    await world.look(war.end + off)
    result, missed = world.channel.messages
    for message, ended in ((result, "Ended"), (missed, "War ended")):
        assert message.embed.timestamp == war.end
        assert (f"{ended} {stamp(war.end)}" in message.text.split("\n")) is late


async def test_the_posts_of_a_wars_start_have_its_time(world):
    war = world.api.war = War(PREP)
    await world.look(war.prep + 20 * MINUTE)
    await world.look(war.start + 20 * MINUTE)
    assert [m.embed.timestamp for m in world.channel.messages] == [war.prep, war.start]
    assert "Ended" not in "".join(m.text for m in world.channel.messages)


async def test_the_posts_of_a_cwl_rounds_start_have_its_time(world, round_3):
    await world.db.set_clan_log(1, CLAN, "cwl_lineup_change", 200)
    await round_3.play({0: (round_3.ann, round_3.bob, DAN), 5: (round_3.ann, EVE, DAN)})
    war = world.api.rounds[2]
    for channel in (world.channel, world.other):
        assert [m.embed.timestamp for m in channel.messages] == [war.prep, war.start]


def between(message: Message) -> list[datetime]:
    """The two times that a post says something happened between, if it does."""
    [line] = [x for x in message.text.split("\n") if "Some time between" in x] or [""]
    return [datetime.fromtimestamp(int(at), UTC) for at in re.findall(r"<t:(\d+):[tf]>", line)]


HOUR = timedelta(hours=1)


@pytest.mark.parametrize(
    ("last_look", "next_look", "said"),
    [
        (HOUR, HOUR + LOOK, None),
        (HOUR, 5 * HOUR, (HOUR, 5 * HOUR)),
        (-3 * HOUR, 5 * HOUR, (0 * HOUR, 5 * HOUR)),  # nobody attacks before battle day
        (-3 * HOUR, 5 * MINUTE, None),
        (HOUR, 26 * HOUR, (HOUR, 24 * HOUR)),  # nor after its end
    ],
)
@pytest.mark.parametrize("restarted", [False, True])
async def test_an_attack_found_after_a_break_says_between_which_times_it_was(
    world, last_look, next_look, said, restarted
):
    """The bot was off, or the game's API down. In normal operation it was in the last minutes."""
    await world.db.set_clan_log(1, CLAN, "war_attacks", 100)
    war = world.api.war = War(PREP)
    war.attack(war.start + min(next_look, 24 * HOUR) - MINUTE, "#A1", "#Z1", 3)
    await world.look(war.start + last_look - LOOK)
    await world.look(war.start + last_look)
    if restarted:
        await world.restart()
    world.channel.messages.clear()
    await world.look(war.start + next_look)
    [attack] = [m for m in world.channel.messages if "[Ann]" in m.text and not m.embed.title]
    assert attack.embed.timestamp == (None if said else war.start + next_look)
    if restarted and said and last_look > 0 * HOUR:  # a look has no time across runs, only the clan's read
        said = (last_look - LOOK, said[1])
    assert between(attack) == [war.start + at for at in said or ()]


async def test_an_attack_in_a_round_that_ended_unseen_says_between_which_times_it_was(world):
    """The next round is on by then. The game answers for the one before only at the second try."""
    await world.db.set_clan_log(1, CLAN, "cwl_attacks", 100)
    world.api.rounds, world.api.others = january()
    war = world.api.rounds[0]
    war.attack(war.end - HOUR, "#Z2", "#A2", 2)
    await world.look(war.end - 5 * HOUR)
    world.channel.messages.clear()
    world.api.failing.add(war.war_tag)
    await world.look(war.end + 2 * HOUR)
    world.api.failing.clear()
    await world.look(war.end + 2 * HOUR + LOOK)
    attack = next(m for m in world.channel.messages if "their attack 2" in (m.embed.footer.text or ""))
    assert between(attack) == [war.end - 5 * HOUR, war.end]
