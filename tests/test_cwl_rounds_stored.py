"""CWL rounds the collector stores besides the war that's on: round 1 on its preparation day, and
rounds fought without the bot (before the clan was added, or while the bot was away). The collector
runs coc.py's own war logic against the fake Clash API, and the real Logs cog decides what gets
posted."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_war_endings import CLAN, Bot, FakeAPI, War, posts  # noqa: F401

from clashhero.cogs import cwl as cwl_mod
from clashhero.cogs import live as live_mod
from clashhero.cogs import logs as logs_mod
from clashhero.cogs.cwl import CWL
from clashhero.cogs.live import Live
from clashhero.cogs.summary import Summary
from clashhero.repos import cwl_bases, push_events
from clashhero.repos import war as war_repo
from clashhero.services import collector as collector_mod
from clashhero.services.collector import Collector
from clashhero.utils import seasons

PREP = datetime(2027, 1, 2, 9, tzinfo=UTC)  # round 1's preparation day starts
ROUND = timedelta(days=1, minutes=7)  # from one round's start to the next one's
HOUR = timedelta(hours=1)
POSTED = ("war_state", "cwl_attacks", "cwl_missed", "cwl_lineup_change")


def january() -> list[War]:
    """January's CWL. In every round Ann scores 2 stars and Bob 3; Cid never attacks."""
    rounds = []
    for r in range(1, 8):
        war = War(PREP + (r - 1) * ROUND, f"#O{r}", war_tag=f"#W{r}", flipped=r % 2 == 0)
        war.attack(war.start + 1 * HOUR, "#A1", "#Z1", 2)
        war.attack(war.start + 2 * HOUR, "#A2", "#Z2", 3)
        war.attack(war.start + 3 * HOUR, "#Z1", "#A1", 1)
        rounds.append(war)
    return rounds


@pytest.fixture
async def world(db, posts, monkeypatch):  # noqa: F811
    """A clan the bot has followed since December, in January's CWL. ``cycle`` runs the collector's
    war cycle at a time of that month, with every clock moved there, and posts what comes of it."""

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
    for log_type in POSTED:
        await db.set_clan_log(1, CLAN, log_type, 99)
    api = FakeAPI(PREP)
    api.rounds = january()
    bot = Bot(db, api)
    out = NS(db=db, api=api, bot=bot, col=Collector(bot), posts=posts)

    async def cycle(at: datetime) -> None:
        Clock.at = api.now = at
        await out.col._poll_wars()
        await bot.settle()

    out.cycle = cycle
    return out


async def stored_rounds(db) -> list[tuple]:
    rows = await db.fetchall("SELECT war_tag, cwl_round, state FROM wars ORDER BY preparation_start")
    return [tuple(r) for r in rows]


async def lineup(db, war_tag: str, *, opponent=False) -> list[str]:
    war_id = await db.fetchval("SELECT id FROM wars WHERE war_tag = ?", (war_tag,))
    return [m["name"] for m in await war_repo.war_members(db, war_id, opponent=opponent)]


def headlines(posts) -> list[tuple[str, str]]:  # noqa: F811
    """What was posted: the log and the first words of the post."""
    return [(log_type, (e.description or "").split("\n")[0]) for log_type, e in posts]


# ------------------------------------------------------------------ round 1's preparation day


async def test_round_one_is_stored_on_its_preparation_day(world):
    await world.cycle(PREP + HOUR)
    assert await stored_rounds(world.db) == [("#W1", 1, "preparation")]
    assert await lineup(world.db, "#W1") == ["Ann", "Bob", "Cid"]
    assert await lineup(world.db, "#W1", opponent=True) == ["Zed", "Yul", "Xia"]


async def test_the_other_rounds_are_only_stored_once_they_start(world):
    """On round 1's battle day round 2 is in preparation: stored, it would hide the round that's on."""
    await world.cycle(PREP + HOUR)
    await world.cycle(PREP + ROUND + HOUR)
    assert await stored_rounds(world.db) == [("#W1", 1, "inWar")]


async def test_round_ones_preparation_and_battle_day_are_posted_once_each(world):
    for hours in (0.05, 1, 2, 23):  # the first within the minutes in which a war's start is still news
        await world.cycle(PREP + hours * HOUR)
    begins = PREP + timedelta(days=1)
    for minutes in (1, 3, 5):
        await world.cycle(begins + timedelta(minutes=minutes))
    assert headlines(world.posts) == [
        ("war_state", "**Preparation day** · 3 vs 3"),
        ("war_state", "**Battle day** · 3 vs 3"),
    ]


async def test_battle_day_is_posted_when_it_begins_during_a_war_cycle(world):
    """The war poll still saw no war, and the look at the preparation right after it finds round 1 on
    battle day: that's the next war poll's to store and to announce."""
    await world.cycle(PREP + HOUR)
    world.posts.clear()
    begins = PREP + timedelta(days=1)
    world.api.now = begins + timedelta(minutes=1)
    await world.col._poll_cwl_preparation(CLAN)
    assert await stored_rounds(world.db) == [("#W1", 1, "preparation")]
    await world.cycle(begins + timedelta(minutes=3))
    assert headlines(world.posts) == [("war_state", "**Battle day** · 3 vs 3")]


async def test_a_player_taken_out_on_the_preparation_day_isnt_in_the_round(world):
    """Leaders can still change the lineup that day. Cid makes room for Dan, and an opponent changes
    too: neither of the two who left was in the round, so Cid didn't miss an attack."""
    one = world.api.rounds[0]
    await world.cycle(PREP + HOUR)
    one.ours[2], one.theirs[2] = ("#A4", "Dan", 13, 3), ("#Z4", "Wes", 13, 3)
    await world.cycle(PREP + 2 * HOUR)
    assert await lineup(world.db, "#W1") == ["Ann", "Bob", "Dan"]
    assert await lineup(world.db, "#W1", opponent=True) == ["Zed", "Yul", "Wes"]
    one.ours[2] = ("#A5", "Eve", 12, 3)  # changed again after the bot's last look that day
    await world.cycle(one.start + timedelta(minutes=1))
    assert await lineup(world.db, "#W1") == ["Ann", "Bob", "Eve"]
    await world.cycle(one.end + timedelta(minutes=2))
    [missed] = [e for log_type, e in world.posts if log_type == "cwl_missed"]
    assert "Eve" in str(missed.to_dict())
    assert "Cid" not in str(missed.to_dict()) and "Dan" not in str(missed.to_dict())
    records = await push_events.cwl_records(world.db, ["#A3", "#A4", "#A5"], ["2027-01"])
    assert {t: (r.rounds, r.missed) for t, r in records.items()} == {
        "#A3": (0, 0),
        "#A4": (0, 0),
        "#A5": (1, 1),
    }


@pytest.mark.parametrize("base_layouts", [False, True])
async def test_round_one_is_stored_once_the_regular_war_is_over(world, base_layouts):
    """A regular war can still be on when CWL starts. Stored then, round 1's preparation would hide
    it."""
    if base_layouts:  # these clans' CWL is looked up during a regular war too
        settings = await cwl_bases.get_settings(world.db, 1, CLAN)
        await cwl_bases.save_settings(world.db, 1, CLAN, replace(settings, enabled=True), by=1)
    regular = War(PREP - 42 * HOUR, "#R")  # ends 5 hours into round 1's preparation day
    world.api.war = regular
    await world.cycle(PREP + HOUR)
    assert await stored_rounds(world.db) == [(None, None, "inWar")]
    world.api.war, world.api.log = None, [regular]
    await world.cycle(PREP + 6 * HOUR)
    assert await stored_rounds(world.db) == [(None, None, "warEnded"), ("#W1", 1, "preparation")]


async def test_attacks_made_before_the_bots_first_look_at_battle_day_arent_posted(world):
    """The bot was down when round 1's battle day began: as in every other round, what was already
    attacked by then is stored, and isn't news."""
    await world.cycle(PREP + HOUR)
    one = world.api.rounds[0]
    await world.cycle(one.start + 2.5 * HOUR)
    assert await world.db.fetchval("SELECT COUNT(*) FROM war_attacks") == 2
    assert "cwl_attacks" not in [log_type for log_type, _ in world.posts]
    await world.cycle(one.start + 4 * HOUR)
    assert [log_type for log_type, _ in world.posts].count("cwl_attacks") == 1  # the one made since


async def test_a_first_round_whose_battle_day_the_bot_missed_posts_its_result_only(world):
    await world.cycle(PREP + HOUR)
    world.posts.clear()
    one = world.api.rounds[0]
    await world.cycle(one.end + HOUR)  # round 2 is on
    row = await world.db.fetchone("SELECT * FROM wars WHERE war_tag = '#W1'")
    assert (row["state"], row["result"], row["cwl_round"]) == ("warEnded", "win", 1)
    assert await world.db.fetchval("SELECT COUNT(*) FROM war_attacks WHERE war_id = ?", (row["id"],)) == 3
    logs = [log_type for log_type, _ in world.posts]
    assert "cwl_attacks" not in logs and logs.count("cwl_missed") == 1
    assert sum("Round 1 won" in first for _, first in headlines(world.posts)) == 1


async def test_the_war_pages_show_round_one_on_its_preparation_day(world):
    """/summary wars, the live messages and /caller, like /war current and the post in the log."""
    await world.cycle(PREP + HOUR)
    wars = await Summary(world.bot)._page_wars(1, [CLAN], {CLAN: "Us"}, None)
    assert "CWL round 1" in wars.description and "Preparation · battle day" in wars.description
    for kind in ("war_embed", "cwl_embed"):
        board = await Live(world.bot).render(kind, CLAN)
        assert board.title == "CWL round 1 vs Clan O1" and "Preparation day" in board.description
    assert (await war_repo.current_war(world.db, CLAN))["state"] == "preparation"  # what /caller reads


async def test_the_live_messages_are_redrawn_on_round_ones_preparation_day(world, monkeypatch):
    drawn = []

    async def edit(bot, row, *, embeds, **how):
        drawn.append((row["kind"], embeds[0].title))

    monkeypatch.setattr(live_mod, "update_live_message", edit)
    for kind in ("war_embed", "cwl_embed"):
        await world.db.upsert_live_message(1, kind, CLAN, 5, 6)
    await world.cycle(PREP + HOUR)
    live = Live(world.bot)
    for name, event in world.bot.events:
        if name == "clash_war_update":
            await live.on_clash_war_update(event)
    assert drawn == [("war_embed", "CWL round 1 vs Clan O1"), ("cwl_embed", "CWL round 1 vs Clan O1")]


# ------------------------------------------------------------------ rounds fought without the bot


def in_round(n: int, hours: float = 6) -> datetime:
    """That long into round ``n``'s battle day."""
    return PREP + (n - 1) * ROUND + timedelta(days=1, hours=hours)


AFTER = in_round(7, 24 + 48)  # two days after the CWL


async def add_clan(world, at: datetime) -> None:
    """The clan was added then, not in December."""
    await world.db.execute("UPDATE guild_clans SET added_at = ?", (f"{at:%Y-%m-%d %H:%M:%S}",))


async def season_numbers(world) -> dict[str, tuple]:
    """Each player's January, as /cwl stars and /cwl attacks count it: rounds, attacks, stars, missed."""
    rows = await war_repo.cwl_member_stats(world.db, CLAN, "2027-01")
    return {m.name: (m.rounds, m.attacks, m.stars, m.missed) for m in rows}


async def test_a_clan_added_in_round_four_gets_the_rounds_before(world):
    for r, war in enumerate(world.api.rounds, 1):  # the group's other wars come first in the list
        other = War(war.prep, "#P2", war_tag=f"#V{r}")
        other.clan = "#P1"
        world.api.others.append(other)
    await add_clan(world, in_round(4, 5))
    await world.cycle(in_round(4))
    assert await stored_rounds(world.db) == [
        ("#W1", 1, "warEnded"),
        ("#W2", 2, "warEnded"),
        ("#W3", 3, "warEnded"),
        ("#W4", 4, "inWar"),
    ]
    assert await season_numbers(world) == {"Bob": (4, 4, 12, 0), "Ann": (4, 4, 8, 0), "Cid": (4, 0, 0, 3)}
    records = await push_events.cwl_records(world.db, ["#A1", "#A3"], ["2027-01"])
    assert {t: (r.rounds, r.missed, r.unsure) for t, r in records.items()} == {
        "#A1": (3, 0, 0),
        "#A3": (3, 3, 0),
    }
    # Round 5's preparation is on. The old rounds are no news.
    assert [(log_type, e.title) for log_type, e in world.posts] == [("war_state", "CWL round 5 vs Clan O5")]
    told = {e.war["war_tag"] for name, e in world.bot.events if name != "clash_cwl_round_prepared"}
    assert told == {"#W4"}


async def test_a_battle_day_the_bot_was_away_for_is_read_afterwards(world):
    for r in (1, 2, 3):
        await world.cycle(in_round(r, 1.5))
    world.posts.clear()
    await world.cycle(in_round(5, 1.5))
    assert [r[1:] for r in await stored_rounds(world.db)] == [
        *((n, "warEnded") for n in (1, 2, 3, 4)),
        (5, "inWar"),
    ]
    assert "Round 4" not in str([e.to_dict() for _, e in world.posts])


async def test_the_last_round_is_read_while_the_next_regular_war_is_on(world):
    """The bot was away from round 7's preparation until the clan was in a regular war again: nothing
    but its league group shows that round."""
    for r in range(1, 7):
        await world.cycle(in_round(r))
    world.posts.clear()
    world.api.war = War(AFTER - 2 * HOUR, "#R")
    await world.cycle(AFTER)
    assert ("#W7", 7, "warEnded") in await stored_rounds(world.db)
    assert (await season_numbers(world))["Bob"] == (7, 7, 21, 0)
    assert "Round 7" not in str([e.to_dict() for _, e in world.posts])


async def test_a_group_of_six_clans_has_five_rounds(world, monkeypatch):
    """The game has held such CWLs. With all five rounds stored nothing is missing, and nothing more
    is asked for."""
    monkeypatch.setattr(cwl_mod, "utcnow", lambda: AFTER)
    world.api.rounds = january()[:5]
    for r in range(1, 6):
        await world.cycle(in_round(r))
    world.api.calls.clear()
    await world.cycle(AFTER)
    assert [r[1:] for r in await stored_rounds(world.db)] == [(n, "warEnded") for n in (1, 2, 3, 4, 5)]
    assert world.api.calls["leaguegroup"] == 3  # coc.py's own, the war poll's and the preparation's
    for stat in ("stars", "attacks"):
        e, _ = await CWL(world.bot).render_season_page(1, CLAN, stat, None)
        assert e.title.endswith("January 2027") and "recorded" not in e.description
    # Known for every round, also for those read again by their war tag alone once they ended.
    assert [r[0] for r in await world.db.fetchall("SELECT cwl_round_count FROM wars")] == [5] * 5


async def test_the_last_of_five_rounds_can_be_missing_too(world):
    world.api.rounds = january()[:5]
    for r in range(1, 5):
        await world.cycle(in_round(r))
    world.api.war, world.api.gone = War(AFTER - 2 * HOUR, "#R"), {"#W5"}
    await world.cycle(AFTER)
    stored = (await war_repo.cwl_season_rounds(world.db, [CLAN], "2027-01"))[CLAN]
    assert war_repo.recorded_rounds(stored, over=war_repo.cwl_is_over(stored, AFTER)) == ([1, 2, 3, 4], [5])


@pytest.mark.parametrize("answer", ["failing", "maintenance"])
@pytest.mark.parametrize("call", ["leaguegroup", "#W2"])
async def test_an_old_round_the_api_couldnt_give_is_asked_for_again(world, answer, call):
    await add_clan(world, in_round(4))
    await world.cycle(in_round(4))
    await world.db.execute("DELETE FROM wars WHERE cwl_round < 4")
    world.col = Collector(world.bot)
    world.api.war = War(AFTER - 2 * HOUR, "#R")
    setattr(world.api, answer, {call})
    await world.cycle(AFTER)
    assert "#W2" not in [r[0] for r in await stored_rounds(world.db)]
    setattr(world.api, answer, set())
    for minutes in (0, 2, 4):  # it counts as back once it has answered for a minute
        await world.cycle(AFTER + HOUR + timedelta(minutes=minutes))
    assert [r[1] for r in await stored_rounds(world.db) if r[1]] == [1, 2, 3, 4, 5, 6, 7]


async def test_a_round_the_game_no_longer_serves_is_asked_for_once_a_run(world):
    await add_clan(world, in_round(4, 5))
    world.api.gone = {"#W1"}
    for minutes in (0, 2, 4):
        await world.cycle(in_round(4) + timedelta(minutes=minutes))
    assert [r[1] for r in await stored_rounds(world.db)] == [2, 3, 4]
    assert world.api.calls["#W1"] == 1 and world.api.calls["#W2"] == 1
    world.col = Collector(world.bot)  # a new run
    for hours in (7, 8):
        await world.cycle(in_round(4, hours))
    assert world.api.calls["#W1"] == 2 and world.api.calls["#W2"] == 1


async def test_a_round_the_api_still_shows_as_on_waits_until_it_shows_its_end(world):
    await add_clan(world, in_round(4, 0))
    world.api.as_of["#W3"] = in_round(3, 23)  # the API's copy is an hour old
    await world.cycle(in_round(4, 0.2))
    assert ("#W3", 3, "inWar") not in await stored_rounds(world.db)
    world.api.as_of.clear()
    await world.cycle(in_round(4, 0.3))
    assert [r[1:] for r in await stored_rounds(world.db)][2] == (3, "warEnded")


async def test_a_clan_added_after_its_cwl_only_has_the_last_round(world):
    """That one the API still gives as the clan's current war."""
    await add_clan(world, AFTER)
    for minutes in (1, 3):
        await world.cycle(AFTER + timedelta(minutes=minutes))
    assert await stored_rounds(world.db) == [("#W7", 7, "warEnded")]
    assert world.api.calls["#W1"] == 0


async def store_all_but_round_one(world, month: int) -> None:
    """The clan's CWL of that month of 2026, over by the 14th."""
    for n in range(2, 8):
        prep = datetime(2026, month, 3 + n, 9, tzinfo=UTC)
        await world.db.execute(
            "INSERT INTO wars (clan_tag, preparation_start, end_time, war_type, war_tag, cwl_season, "
            "cwl_round, state, result) VALUES (?, ?, ?, 'cwl', ?, ?, ?, 'warEnded', 'win')",
            (CLAN, prep.isoformat(), (prep + 2 * ROUND).isoformat(), f"#D{n}", f"2026-{month}", n),
        )


async def test_the_next_cwls_group_isnt_asked_for_an_old_round_again_and_again(world):
    """December's round 1 is missing, and the clan has signed up for January's CWL."""
    await store_all_but_round_one(world, 12)
    await world.cycle(PREP + HOUR)
    world.api.calls.clear()
    await world.cycle(PREP + 2 * HOUR)
    assert world.api.calls["#W1"] == 1  # January's round 1, read for its lineup
    assert world.api.calls["leaguegroup"] == 2  # the war poll's and the preparation's


@pytest.mark.parametrize(("month", "group_calls"), [(11, 2), (12, 3)])
async def test_only_a_recent_cwls_rounds_are_asked_for(world, month, group_calls):
    """The clan sits January's CWL out. The war poll and the preparation ask for its group anyway."""
    await add_clan(world, datetime(2026, 10, 1, tzinfo=UTC))
    await store_all_but_round_one(world, month)
    world.api.rounds = []
    await world.cycle(PREP + HOUR)
    assert world.api.calls["leaguegroup"] == group_calls


async def test_an_old_round_that_cant_be_stored_stops_nothing(world, monkeypatch, caplog):
    await add_clan(world, in_round(4, 5))
    real = world.col._store_war

    async def broken(clan_tag, war, now, group=None, *, quiet=False):
        if war.war_tag == "#W1":
            raise ValueError("odd data after a game update")
        return await real(clan_tag, war, now, group, quiet=quiet)

    monkeypatch.setattr(world.col, "_store_war", broken)
    for hours in (6, 7, 8):
        await world.cycle(in_round(4, hours))
    assert [r[1] for r in await stored_rounds(world.db)] == [2, 3, 4]
    assert world.api.calls["#W1"] == 1 and "odd data after a game update" in caplog.text
