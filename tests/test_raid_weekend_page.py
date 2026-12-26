"""/capital raids: which Raid Weekend the page shows, who raided in it, and who still can."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import pytest
from test_capital import interaction
from test_name_last_tables import code_blocks
from test_phone_tables import widest

from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.cogs.capital import Capital
from clashhero.utils.fmt import ts

CLAN = "#2CC"
LAST, LIVE = datetime(2026, 12, 18, 7, tzinfo=UTC), datetime(2026, 12, 25, 7, tzinfo=UTC)
LENGTH = timedelta(days=3)


@pytest.fixture
def clock(monkeypatch):
    """The time the page reads (``clock.now``): Saturday evening, in the middle of a Raid Weekend."""
    hand = NS(now=datetime(2026, 12, 26, 20, tzinfo=UTC))
    for module in ("utils.seasons", "cogs.capital"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: hand.now)
    return hand


@pytest.fixture
async def clan(db):
    """The server's only clan, followed since October."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Main', 'x')", (CLAN,))
    await db.add_guild_clan(1, CLAN)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")


async def weekend(db, start: datetime, raiders=(), state: str = "ended", clan: str = CLAN) -> None:
    """A stored weekend. ``raiders``: (tag, name, attacks, limit), who loot less from one to the next."""
    begun = start.isoformat()
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, attack_count, "
        "districts_destroyed) VALUES (?, ?, ?, ?, 50000, 30, 12)",
        (clan, begun, (start + LENGTH).isoformat(), state),
    )
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(clan, begun, *raider, 30000 - 100 * i) for i, raider in enumerate(raiders)],
    )


def entry(start: datetime, raiders=(), state: str = "ended") -> NS:
    """A weekend in the game's own log."""
    return NS(
        start_time=NS(time=start.replace(tzinfo=None)),
        end_time=NS(time=(start + LENGTH).replace(tzinfo=None)),
        state=state,
        total_loot=77777,
        attack_count=40,
        destroyed_district_count=15,
        offensive_reward=0,
        defensive_reward=0,
        members=[
            NS(
                tag=tag,
                name=name,
                attack_count=attacks,
                attack_limit=5,
                bonus_attack_limit=limit - 5,
                capital_resources_looted=20000 - 100 * i,
            )
            for i, (tag, name, attacks, limit) in enumerate(raiders)
        ],
    )


class Game:
    """The Clash API: a clan's raid log, newest first, and its members. ``down``: what it answers with
    instead. coc.py repeats an answer for as long as the game said that it stays good, unless it's told
    not to."""

    def __init__(self, *log: NS, members=(), down: Exception | None = None):
        self.log, self.members, self.down = [*log], members, down
        self.asked = 0  # how often for the log
        self.memory = {}

    async def get_raid_log(self, tag, *, limit, lookup_cache=True, update_cache=True):
        if lookup_cache and limit in self.memory:
            return iter(self.memory[limit])
        self.asked += 1
        if self.down:
            raise self.down
        if update_cache:
            self.memory[limit] = self.log[:limit]
        return iter(self.log[:limit])

    async def get_clan(self, tag):
        if self.down:
            raise self.down
        badge = NS(url="https://badge/far.png")
        return NS(name="Far_Away", tag=tag, badge=badge, members=[NS(tag=t) for t in self.members])


async def raids(
    db, weeks_back: int = 0, *, game: Game | None = None, clan: str | None = None, collector=None
):
    """The page as it's sent."""
    inter, bot = interaction(db, guild_id=1)
    bot.coc, bot.collector = game, collector
    await Capital.raids.callback(Capital(bot), inter, clan, weeks_back)
    [sent] = inter.followup.sent
    return sent["embed"]


# ------------------------------------------------------------------ when it was


async def test_the_days_of_the_weekend_are_in_the_title(db, clan, clock):
    """They're the game's days, the same for every reader: a date that Discord converts would be a day
    early in America."""
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    running, ended = await raids(db), await raids(db, 1)
    assert running.title == "Raid Weekend · Dec 25 – 28"
    assert running.description.startswith(f"**Ongoing** · ends {ts(LIVE + LENGTH)}\n")
    assert ended.title == "Raid Weekend · Dec 18 – 21"
    assert ended.description.startswith(f"Ended {ts(LAST + LENGTH)}\n")
    for e in (running, ended):
        assert set(re.findall(r"<t:\d+:(\w)>", e.description)) == {"R"}


async def test_a_weekend_of_another_year_says_which(db, clan, clock):
    clock.now = datetime(2027, 1, 6, tzinfo=UTC)
    await weekend(db, LAST)
    await weekend(db, datetime(2027, 1, 1, 7, tzinfo=UTC))
    assert (await raids(db)).title == "Raid Weekend · Jan 1 – 4"
    assert (await raids(db, 1)).title == "Raid Weekend · Dec 18 – 21, 2026"


# ------------------------------------------------------------------ who raided, and who still can


async def members(db, players, clan: str = CLAN) -> None:
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES (?, ?, 16, ?, 'x')",
        [(tag, name, clan) for tag, name in players.items()],
    )


def fields(e) -> list[tuple[str, str]]:
    return [(f.name, f.value) for f in e.fields]


RAIDERS = [
    ("#2PP", "Alice", 6, 6),
    ("#2QQ", "Bo_b", 4, 5),
    ("#2LL", "\u0633\u0627\u0631\u0629", 1, 5),
    ("#2GG", "Dan", 5, 5),
]
EVERYBODY = {tag: name for tag, name, *_ in RAIDERS} | {"#2RR": "Eve"}


async def test_who_has_attacks_left_is_named_before_who_hasnt_raided(db, clan, clock):
    """Whoever has most of them first, by the limit the game gives: 5, or 6 with the bonus attack."""
    await members(db, EVERYBODY)
    await weekend(db, LIVE, RAIDERS, state="ongoing")
    assert fields(await raids(db)) == [
        ("▼ Attacks left (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5"),
        ("▼ Not raided yet (1)", "Eve"),
    ]


async def test_after_the_end_the_same_attacks_were_missed(db, clan, clock):
    clock.now = LAST + timedelta(days=4)
    await members(db, EVERYBODY)
    await weekend(db, LAST, RAIDERS)
    assert fields(await raids(db)) == [
        ("▼ Attacks missed (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5"),
        ("▼ Didn't raid (1)", "Eve"),
    ]


async def test_a_clan_whose_attacks_are_all_used_has_no_such_list(db, clan, clock):
    await members(db, {"#2PP": "Alice", "#2GG": "Dan"})
    await weekend(db, LIVE, [RAIDERS[0], RAIDERS[3]], state="ongoing")
    assert fields(await raids(db)) == []


async def test_who_has_left_the_clan_cant_attack_for_it_any_more(db, clan, clock):
    await members(db, EVERYBODY)
    await db.execute("UPDATE players SET clan_tag = '#2VV' WHERE player_tag = '#2LL'")
    await weekend(db, LIVE, RAIDERS, state="ongoing")
    await weekend(db, LAST, RAIDERS)
    running, ended = await raids(db), await raids(db, 1)
    assert fields(running)[0] == ("▼ Attacks left (1)", "Bo\\_b 4/5")
    assert fields(ended)[0] == ("▼ Attacks missed (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5")


# ------------------------------------------------------------------ two players of one name


async def test_raiders_with_one_name_show_their_tags(db, clan, clock):
    raiders = [("#2PP", "Alice", 6, 6), ("#2QQ", "Bob", 6, 6), ("#2LL", "Alice", 2, 5)]
    await members(db, {tag: name for tag, name, *_ in raiders})
    await weekend(db, LIVE, raiders, state="ongoing")
    e = await raids(db)
    assert code_blocks(e.description) == [
        [
            "#  ATK  LOOT    NAME",
            "1  6/6  30,000  Alice #2PP",
            "2  6/6  29,900  Bob",
            "3  2/5  29,800  Alice #2LL",
        ]
    ]
    assert fields(e) == [("▼ Attacks left (1)", "Alice (#2LL) 2/5")]


async def test_names_that_look_the_same_in_the_table_show_their_tags(db, clan, clock):
    """It draws decorated letters as plain ones, and a dash for a name that shows nothing."""
    names = {"#2PP": "Alice", "#2QQ": "𝓐𝓵𝓲𝓬𝓮", "#2LL": "\u3164", "#2GG": "\u200b", "#2RR": "Eve"}
    await members(db, names)
    await weekend(db, LIVE, [(tag, name, 6, 6) for tag, name in names.items()], state="ongoing")
    [rows] = code_blocks((await raids(db)).description)
    assert [r.split("  ")[-1] for r in rows[1:]] == ["Alice #2PP", "Alice #2QQ", "— #2LL", "— #2GG", "Eve"]


async def test_a_name_that_stands_in_the_table_too_shows_its_tag_in_the_list(db, clan, clock):
    await members(db, {"#2PP": "Alice", "#2QQ": "Alice", "#2GG": "Dan", "#2JJ": "Dan", "#2RR": "Eve"})
    await weekend(db, LIVE, [("#2PP", "Alice", 6, 6)], state="ongoing")
    e = await raids(db)
    assert "Alice #2PP\n" in e.description
    assert fields(e) == [("▼ Not raided yet (4)", "Alice (#2QQ), Dan (#2GG), Dan (#2JJ), Eve")]


async def test_a_name_makes_room_for_its_tag_on_a_small_phone(db, clan, clock):
    raiders = [("#2PPLLQQ28", "Sir Lancelot 15", 6, 6), ("#2PPLLQQ29", "Sir Lancelot 15", 6, 6)]
    raiders += [(f"#2G{n}", f"Lady Guineve {n}", 6, 6) for n in range(10, 58)]
    await members(db, {tag: name for tag, name, *_ in raiders})
    await weekend(db, LIVE, raiders, state="ongoing")
    text = (await raids(db)).description
    assert " #2PPLLQQ28\n" in text and " #2PPLLQQ29\n" in text and "Lady Guineve 10\n" in text
    assert widest(text) <= SMALL_PHONE_WIDTH


# ------------------------------------------------------------------ a weekend that has just begun or ended

FRIDAY = LIVE + timedelta(minutes=3)
MONDAY = LIVE + LENGTH + timedelta(minutes=4)
NOT_IN_IT = [
    "The Raid Weekend **Dec 25 – 28** is on, but this clan isn't in it yet.",
    "-# A leader or co-leader starts it in the game. Below is the last one.",
    "",
]
NOT_FINAL = "-# The final numbers aren't in yet."


async def test_a_clan_that_isnt_in_the_weekend_yet_reads_why_it_sees_the_last_one(db, clan, clock):
    clock.now = FRIDAY
    await members(db, EVERYBODY)
    await weekend(db, LAST, RAIDERS)
    e = await raids(db, game=Game(entry(LAST, RAIDERS)))
    assert e.title == "Raid Weekend · Dec 18 – 21"
    assert e.description.split("\n")[:4] == [*NOT_IN_IT, f"Ended {ts(LAST + LENGTH)}"]
    assert [name for name, _ in fields(e)] == ["▼ Attacks missed (2)", "▼ Didn't raid (1)"]


async def test_a_weekend_that_was_just_started_is_read_from_the_game(db, clan, clock):
    """The bot looks every ten minutes; whoever just started it would read that the clan isn't in it."""
    clock.now = FRIDAY
    await members(db, EVERYBODY)
    await weekend(db, LAST, RAIDERS)
    game = Game(entry(LIVE, RAIDERS[1:2], "ongoing"), entry(LAST, RAIDERS))
    e = await raids(db, game=game)
    assert e.title == "Raid Weekend · Dec 25 – 28" and game.asked == 1
    assert "**77,777** Capital Gold looted" in e.description and "Bo_b" in e.description
    assert fields(e) == [
        ("▼ Attacks left (1)", "Bo\\_b 4/5"),
        ("▼ Not raided yet (4)", "Alice, Dan, Eve, \u0633\u0627\u0631\u0629\u200e"),
    ]


async def test_the_page_never_repeats_what_the_game_said_before(db, clan, clock):
    """The bot's own read a minute ago was the same question: its answer is from before the start. Nor
    does the bot's next read get the answer that the page got."""
    clock.now = FRIDAY
    await weekend(db, LAST, RAIDERS)
    game = Game(entry(LAST, RAIDERS))
    await game.get_raid_log(CLAN, limit=1)
    game.log.insert(0, entry(LIVE, state="ongoing"))
    assert (await raids(db, game=game)).title == "Raid Weekend · Dec 25 – 28"
    assert game.memory == {1: [game.log[1]]}


async def test_a_clan_in_the_weekend_needs_no_question(db, clan, clock):
    clock.now = FRIDAY
    await weekend(db, LAST, RAIDERS)
    await weekend(db, LIVE, state="ongoing")
    e = await raids(db, game=(game := Game()))
    assert e.title == "Raid Weekend · Dec 25 – 28" and e.description.endswith("Nobody has raided yet.")
    assert not game.asked


async def test_an_older_weekend_picked_on_purpose_has_no_note(db, clan, clock):
    clock.now = FRIDAY
    await weekend(db, LAST - timedelta(weeks=1), RAIDERS)
    await weekend(db, LAST, RAIDERS)
    e = await raids(db, 1, game=(game := Game()))
    assert e.title == "Raid Weekend · Dec 11 – 14" and e.description.startswith("Ended <t:")
    assert not game.asked


async def test_once_it_is_over_nobody_can_start_it_any_more(db, clan, clock):
    clock.now = MONDAY
    await weekend(db, LAST, RAIDERS)
    e = await raids(db, game=(game := Game()))
    assert e.title == "Raid Weekend · Dec 18 – 21" and e.description.startswith("Ended <t:")
    assert not game.asked


async def test_the_final_numbers_come_from_the_game_right_after_the_end(db, clan, clock):
    clock.now = MONDAY
    await members(db, EVERYBODY)
    await weekend(db, LIVE, [("#2PP", "Alice", 1, 5)], state="ongoing")
    e = await raids(db, game=(game := Game(entry(LIVE, RAIDERS), entry(LAST))))
    assert e.description.startswith(f"Ended {ts(LIVE + LENGTH)}\n**77,777** Capital Gold looted\n")
    assert [name for name, _ in fields(e)] == ["▼ Attacks missed (2)", "▼ Didn't raid (1)"]
    assert game.asked == 1


async def test_the_final_numbers_are_those_of_the_same_weekend(db, clan, clock):
    """Counted back among the stored ones it has another place in the game's log: the bot was off for a
    whole weekend in between."""
    clock.now, before = MONDAY, LAST - timedelta(weeks=1)
    await weekend(db, LIVE, RAIDERS)
    await weekend(db, before, [("#2PP", "Alice", 1, 5)], state="ongoing")
    e = await raids(db, 1, game=Game(entry(LIVE), entry(LAST), entry(before, RAIDERS)))
    assert e.title == "Raid Weekend · Dec 11 – 14"
    assert "**77,777** Capital Gold looted" in e.description and "Bo_b" in e.description


REFUSED = coc.PrivateWarLog(NS(status=403, reason="Forbidden"), "accessDenied")  # as coc.py calls it
DOWN = [TimeoutError(), coc.Maintenance(NS(status=503, reason="down"), "maintenance"), REFUSED]


@pytest.mark.parametrize("down", DOWN)
async def test_without_the_final_numbers_nobody_is_named_as_absent(db, clan, clock, down):
    clock.now = MONDAY
    await members(db, EVERYBODY)
    await weekend(db, LIVE, RAIDERS, state="ongoing")
    e = await raids(db, game=Game(down=down))
    assert e.description.startswith(f"Ended {ts(LIVE + LENGTH)}\n{NOT_FINAL}\n**50,000** Capital Gold looted")
    assert "Bo_b" in e.description and not e.fields


async def test_the_game_itself_can_take_a_while_to_have_the_final_numbers(db, clan, clock):
    clock.now = MONDAY
    await weekend(db, LIVE, state="ongoing")
    e = await raids(db, game=Game(entry(LIVE, state="ongoing")))
    assert e.description.split("\n")[1] == NOT_FINAL and not e.fields
    assert "Nobody" not in e.description


@pytest.mark.parametrize("down", DOWN)
async def test_nothing_is_said_about_a_weekend_the_game_couldnt_be_asked_for(db, clan, clock, down):
    clock.now = FRIDAY
    await weekend(db, LAST, RAIDERS)
    e = await raids(db, game=Game(down=down))
    assert e.title == "Raid Weekend · Dec 18 – 21" and e.description.startswith("Ended <t:")


class Silent(Game):
    """The Clash API while it doesn't answer at all: coc.py tries again and again, for three minutes."""

    async def get_raid_log(self, tag, **_):
        self.asked += 1
        await asyncio.sleep(180)


@pytest.mark.parametrize(
    ("now", "start", "state"), [(FRIDAY, LAST, "ended"), (MONDAY, LIVE, "ongoing")], ids=["start", "end"]
)
@pytest.mark.parametrize("tag", [CLAN, "#2YY"], ids=["followed", "saved"])
async def test_what_is_stored_doesnt_wait_minutes_for_the_game(
    db, clan, clock, monkeypatch, now, start, state, tag
):
    clock.now = now
    monkeypatch.setattr("clashhero.cogs.capital.ANSWER_SECONDS", 0.01)
    await weekend(db, start, RAIDERS, state=state, clan=tag)
    e = await asyncio.wait_for(raids(db, clan=tag, game=(game := Silent())), 2)
    assert "Bo_b" in e.description and "isn't in it" not in e.description and game.asked == 1


async def test_with_nothing_stored_the_page_waits_for_the_game(db, clan, clock, monkeypatch):
    class Slow(Game):
        async def get_raid_log(self, tag, **asking):
            await asyncio.sleep(0.05)
            return await super().get_raid_log(tag, **asking)

    monkeypatch.setattr("clashhero.cogs.capital.ANSWER_SECONDS", 0.01)
    assert "Bo_b" in (await raids(db, game=Slow(entry(LAST, RAIDERS)))).description


async def test_a_game_that_is_known_to_be_down_isnt_asked(db, clan, clock):
    """The page says so itself."""
    clock.now = FRIDAY
    await weekend(db, LAST, RAIDERS)
    out = NS(in_maintenance=True, maintenance_since=None, outage=True, refused=False)
    e = await raids(db, game=(game := Game()), collector=out)
    assert e.title == "Raid Weekend · Dec 18 – 21" and not game.asked
    assert "API hasn't responded" in e.description and "isn't in it" not in e.description


async def test_a_weekend_nobody_raided_in_doesnt_say_yet(db, clan, clock):
    await weekend(db, LAST)
    clock.now = MONDAY
    assert (await raids(db)).description.endswith("\n\nNobody raided.")


# ------------------------------------------------------------------ nothing to show


async def test_a_clan_without_any_weekend_has_a_page_that_says_so(db, clan, clock):
    clock.now = MONDAY
    e = await raids(db, game=Game())
    assert e.title == "Raid Weekend" and e.author.name == "Main"
    assert e.description == "This clan hasn't been in a Raid Weekend yet."
    clock.now = FRIDAY
    assert (await raids(db, game=Game())).description.split("\n") == [
        NOT_IN_IT[0],
        "-# A leader or co-leader starts it in the game.",
    ]


async def test_a_weekend_from_before_the_games_log_says_how_far_it_goes(db, clan, clock):
    clock.now = MONDAY
    e = await raids(db, 4, game=Game(entry(LIVE), entry(LAST)))
    assert e.description == "The game only has **2** Raid Weekends of this clan."


# ------------------------------------------------------------------ a clan that the bot doesn't follow

FAR = "#2YY"


async def test_a_clan_that_was_never_followed_has_its_name_and_badge(db, clan, clock):
    e = await raids(db, clan=FAR, game=Game(entry(LAST, RAIDERS)))
    assert (e.author.name, e.author.icon_url) == ("Far_Away", "https://badge/far.png")
    assert (await raids(db, clan=FAR, game=Game())).author.name == "Far_Away"  # also without a weekend


async def test_its_raids_dont_wait_minutes_for_its_name(db, clan, clock, monkeypatch):
    class Nameless(Game):
        async def get_clan(self, tag):
            await asyncio.sleep(180)

    monkeypatch.setattr("clashhero.cogs.capital.ANSWER_SECONDS", 0.01)
    e = await asyncio.wait_for(raids(db, clan=FAR, game=Nameless(entry(LAST, RAIDERS))), 2)
    assert e.author.name == FAR and "Bo_b" in e.description


async def test_its_raiders_with_one_name_and_attacks_left_are_told_apart(db, clan, clock):
    """Its members come from the game, too: Bob has left it."""
    raiders = [("#2PP", "Alice", 6, 6), ("#2QQ", "Alice", 3, 5), ("#2LL", "Bob", 1, 5)]
    e = await raids(db, clan=FAR, game=Game(entry(LIVE, raiders, "ongoing"), members=["#2PP", "#2QQ"]))
    assert "Alice #2PP\n" in e.description and "Alice #2QQ\n" in e.description
    assert fields(e) == [("▼ Attacks left (1)", "Alice (#2QQ) 3/5")]


@pytest.mark.parametrize("state", ["ended", "ongoing"])
async def test_a_saved_page_doesnt_say_who_can_still_attack(db, clan, clock, state):
    """What's stored of such a clan is from when it was removed from its server."""
    await members(db, EVERYBODY, FAR)
    await weekend(db, LIVE if state == "ongoing" else LAST, RAIDERS, state=state, clan=FAR)
    e = await raids(db, clan=FAR, game=Game(down=TimeoutError()))
    assert e.description.startswith("-# The Clash of Clans API couldn't be reached. Saved data from <t:")
    missed = [("▼ Attacks missed (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5")]
    assert fields(e) == (missed if state == "ended" else [])


async def test_its_saved_page_is_there_while_the_bots_key_is_refused(db, clan, clock):
    await weekend(db, LAST, RAIDERS, clan=FAR)
    refusing = NS(in_maintenance=True, maintenance_since=None, outage=True, refused=True)
    e = await raids(db, clan=FAR, game=Game(down=REFUSED), collector=refusing)
    assert "has refused the bot's key" in e.description and "\n-# Saved data from <t:" in e.description
    assert "Bo_b" in e.description
