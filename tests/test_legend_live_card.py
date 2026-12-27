"""Day cards read live, for players ClashHero doesn't follow: what the defenses the game filled in cost
(the battle log doesn't list them), and what a day began and ended with."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_legend_alert_buttons import OPP, api_battle, drawn, fake_coc  # noqa: F401
from test_legend_phone_tables import week_rows

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import ranks
from clashhero.repos.legends import DayStats, Hit, WeekDay
from clashhero.services import cards

MON, TUE, WED = "2026-11-30", "2026-12-01", "2026-12-02"
FULL_LOG = [api_battle("2026-11-29T04:00", kind="homeVillage")]  # reaches back past all of these days


@pytest.fixture
def now(monkeypatch):
    """Sets the time; Wednesday evening unless a test says otherwise."""

    def at(when: str) -> None:
        monkeypatch.setattr(cog, "_now", lambda: datetime.fromisoformat(when).replace(tzinfo=UTC))

    at(f"{WED}T18:00")
    return at


def battles(day, n, *, attack=False, stars=3, pct=100, hour=6):
    """``n`` battles of a day, one an hour from ``hour``."""
    return [api_battle(f"{day}T{hour + i:02d}:00", attack=attack, stars=stars, pct=pct) for i in range(n)]


def short_tuesday(wednesday=8):
    """Tuesday: 2 attacks (+80) and 6 defenses at -12, after a Monday of 8 defenses at -40. The game fills
    in the 2 missing ones at -28, the average of those 14. On Wednesday come as many more at -12, and the
    log only holds the last 16."""
    defenses = battles(MON, 8) + battles(TUE, 6, stars=1, pct=71) + battles(WED, wednesday, stars=1, pct=71)
    return FULL_LOG + battles(TUE, 2, attack=True) + defenses[-16:]


async def live(db, items, day=TUE, trophies=5008 - 56 - 96):
    """The live card of ``day`` for a player who has ``trophies`` now."""
    return await cog.live_day_card(NS(db=db, coc=fake_coc(items, trophies=trophies)), OPP, day, None)


async def nightly_ranking(db, day, trophies, rank=2, others=()):
    """ClashHero's own ranking, read shortly before the reset: without what the auto defenses cost."""
    await ranks.store_full_ranking(db, day, [(OPP, rank, trophies), *others])


def auto(card):
    return [(b.trophies, b.estimated) for b in card["defenses"] if b.autofill]


# ------------------------------------------------------------------ what the auto defenses cost


async def test_auto_defenses_late_in_the_next_day(db, now, drawn):  # noqa: F811
    """Wednesday's defenses pushed most of Monday's out of the log, so the average of what's left (-19) is
    wrong. The count says what they cost: Wednesday began 56 below the last reading on Tuesday."""
    await nightly_ranking(db, TUE, 5008)
    await live(db, short_tuesday())
    assert auto(drawn[-1]) == [(-28, False)] * 2


async def test_the_day_adds_up(db, now, drawn):  # noqa: F811
    await nightly_ranking(db, TUE, 5012, others=[("#X", 1, 5100), ("#Y", 3, 4970)])
    await nightly_ranking(db, MON, 5004, rank=7)
    await live(db, short_tuesday(), trophies=5012 - 56 - 96)
    card = drawn[-1]
    assert (card["bod"], card["bod_rank"]) == (5004, 7)
    assert (card["eod"], card["eod_rank"]) == (5004 + 80 - 72 - 56, 3)  # behind #Y now

    await live(db, short_tuesday(), WED, trophies=5012 - 56 - 96)
    assert (drawn[-1]["eod"], drawn[-1]["eod_rank"]) == (4956, 3)  # the same on the card of today


async def test_nothing_was_charged(db, now, drawn):  # noqa: F811
    """The game doesn't fill in every missing defense: here the count didn't move at the reset."""
    await nightly_ranking(db, TUE, 5008)
    await live(db, short_tuesday(), trophies=5008 - 96)
    assert auto(drawn[-1]) == []
    assert (drawn[-1]["eod"], drawn[-1]["eod_rank"]) == (5008, 2)


# ------------------------------------------------------------------ when the count doesn't tell


async def test_a_battle_a_moment_ago(db, now, drawn):  # noqa: F811
    """The count may not have it yet, so what it says about yesterday is likely, but not certain."""
    now(f"{WED}T13:10")  # the last one ended 10 minutes ago
    await nightly_ranking(db, TUE, 5008)
    await live(db, short_tuesday())
    assert auto(drawn[-1]) == [(-28, True)] * 2
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4952, True)
    assert drawn[-1]["bod"] == 5000


async def test_right_after_the_reset(db, now, drawn):  # noqa: F811
    """The count doesn't show the auto defenses at once. The log still has the 14 they're averaged from."""
    now(f"{WED}T05:05")
    await nightly_ranking(db, TUE, 5008)
    await live(db, short_tuesday(wednesday=0), trophies=5008)
    assert auto(drawn[-1]) == [(-28, True)] * 2
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4952, True)


async def test_a_whole_day_is_certain_whatever_the_count_says(db, now, drawn):  # noqa: F811
    """Without missing defenses nothing changes the trophies between the reading and the reset."""
    now(f"{WED}T13:10")
    await nightly_ranking(db, TUE, 5000)
    log = FULL_LOG + battles(TUE, 8) + battles(WED, 8)
    await live(db, log, trophies=5000 - 7 * 40)  # one behind
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (5000, False)


async def test_an_attack_without_a_star(db, now, drawn):  # noqa: F811
    """It can bring a trophy, and nothing says so: the count can't tell exactly what today began with."""
    await nightly_ranking(db, TUE, 5000)
    log = FULL_LOG + battles(TUE, 8) + battles(WED, 1, attack=True, stars=0, pct=19)
    await live(db, log, trophies=5001)
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (5000, False)


@pytest.mark.parametrize(
    ("trophies", "ranked"),
    [
        (5008 - 55 - 96, 5008),  # not a number 2 equal defenses can cost
        (5008 - 56 - 96, None),  # no reading from before the reset
    ],
)
async def test_an_average_is_marked_as_an_estimate(db, now, drawn, trophies, ranked):  # noqa: F811
    if ranked:
        await nightly_ranking(db, TUE, ranked)
    await live(db, short_tuesday(), trophies=trophies)
    assert auto(drawn[-1]) == [(-19, True)] * 2  # (2 x -40 + 6 x -12) / 8
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (trophies + 96, False)  # where today began


@pytest.mark.parametrize("ended", ["04:40", "04:50", "05:02"])
async def test_a_battle_the_nightly_reading_can_miss(db, now, drawn, ended):  # noqa: F811
    """The count may not have it by then, so the difference isn't what the auto defenses cost alone. Where
    Tuesday ended is known all the same."""
    await nightly_ranking(db, TUE, 5008 - 40)
    late = [api_battle(f"{WED}T{ended}", attack=True)]  # still Tuesday: +40
    log = [b for b in short_tuesday() if b != battles(TUE, 2, attack=True)[-1]] + late
    await live(db, log)
    assert auto(drawn[-1]) == [(-19, True)] * 2
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4952, False)


async def test_a_monday_reset_hides_the_cost(db, now, drawn):  # noqa: F811
    """Whoever ended Sunday below 5000 begins Monday at 5000."""
    now("2026-12-07T18:00")
    sat, sun, mon = "2026-12-05", "2026-12-06", "2026-12-07"
    log = battles(sat, 8) + battles(sun, 6, stars=1, pct=71) + battles(mon, 8, stars=1, pct=71)
    log = FULL_LOG + battles(sun, 2, attack=True) + log[-16:]
    await nightly_ranking(db, sun, 4990)
    await live(db, log, sun, trophies=5000 - 96)
    assert auto(drawn[-1]) == [(-19, True)] * 2
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4990 - 38, True)
    assert drawn[-1]["bod"] == 4990 - 8  # what the day began with is certain

    await live(db, log, mon, trophies=5000 - 96)
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4990 - 38, True)

    await live(db, log, sun, trophies=5100 - 96)  # above 5000 Monday begins where Sunday ended
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (5100, False)


async def test_a_ranking_with_the_count_from_after_the_reset_is_certain(db, now, drawn):  # noqa: F811
    """It's read once more then: what Tuesday ended with, and what the auto defenses cost, needn't be worked
    out from a count that can still be behind."""
    now(f"{WED}T05:15")
    await nightly_ranking(db, TUE, 5008, others=[("#X", 1, 5100), ("#Y", 3, 4970)])
    await ranks.store_day_ends(db, TUE, {OPP: 4952, "#X": 5100, "#Y": 4970})
    await live(db, short_tuesday(wednesday=0), trophies=5008)
    card = drawn[-1]
    assert auto(card) == [(-28, False)] * 2
    assert (card["bod"], card["eod"], card["eod_rank"], card["eod_estimated"]) == (5000, 4952, 3, False)

    # What came in between can be missing from the first count, but not from the second.
    late = [api_battle(f"{WED}T04:50", attack=True)]
    log = [b for b in short_tuesday(wednesday=0) if b != battles(TUE, 2, attack=True)[-1]] + late
    await live(db, log, trophies=5008)
    assert auto(drawn[-1]) == [(-28, True)] * 2  # the average of the 14 before
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4952, False)


async def test_what_came_after_beats_the_count_from_after_the_reset(db, now, drawn):  # noqa: F811
    """Wednesday began with 5008, so nothing was charged. The rank is that of the trophies shown."""
    await nightly_ranking(db, TUE, 5008, others=[("#X", 1, 5100), ("#Y", 3, 4970)])
    await ranks.store_day_ends(db, TUE, {OPP: 4952, "#X": 5100, "#Y": 4970})
    await live(db, short_tuesday(), trophies=5008 - 96)
    assert auto(drawn[-1]) == []
    assert (drawn[-1]["eod"], drawn[-1]["eod_rank"], drawn[-1]["eod_estimated"]) == (5008, 2, False)


@pytest.mark.parametrize(
    ("read", "after", "end", "estimated", "cost"),
    [
        (4990, 4990, 4990 - 38, True, -19),  # lifted to 5000: what it was is unknown
        (5010, 5000, 5010 - 38, True, -19),  # the same: it was 5000 or less
        (5100, 5044, 5044, False, -28),
    ],
)
async def test_mondays_reset_hides_it_from_the_second_count_too(
    db, now, drawn, read, after, end, estimated, cost  # noqa: F811
):  # fmt: skip
    now("2026-12-07T05:25")
    sat, sun = "2026-12-05", "2026-12-06"
    log = battles(sat, 8) + battles(sun, 6, stars=1, pct=71)
    await nightly_ranking(db, sun, read)
    await ranks.store_day_ends(db, sun, {OPP: after})
    await live(db, FULL_LOG + battles(sun, 2, attack=True) + log[-8:], sun, trophies=max(5000, after))
    assert auto(drawn[-1]) == [(cost, estimated)] * 2
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (end, estimated)


async def test_a_defense_that_ended_after_the_reset(db, now, drawn):  # noqa: F811
    """It began on Tuesday and is the last of that day's 8, so the log has all of them."""
    log = battles(TUE, 7) + [api_battle(f"{WED}T05:02", attack=False)] + battles(WED, 8)
    card = await live(db, log)
    assert (len(drawn[-1]["defenses"]), auto(drawn[-1]), card.note) == (8, [], None)
    await live(db, log, WED)
    assert len(drawn[-1]["defenses"]) == 8


async def test_no_auto_defenses_for_battles_the_log_has_lost(db, now, drawn):  # noqa: F811
    """Two days ago: only 2 of its 8 defenses are still in the log. The others were real."""
    await nightly_ranking(db, MON, 5000)
    card = await live(db, short_tuesday() + battles(MON, 8, attack=True), MON)
    assert card.note  # only part of this day is still in the log
    assert auto(drawn[-1]) == []
    assert drawn[-1]["eod"] == 5000


# ------------------------------------------------------------------ what a day began with


async def test_a_day_adds_up_when_nothing_is_certain(db, now, drawn):  # noqa: F811
    """An attack after each nightly reading, and a battle a moment ago. The day began with what Monday's
    reading said, 40 too few, and nothing marked it."""
    now(f"{WED}T06:10")
    await nightly_ranking(db, MON, 4960)
    await nightly_ranking(db, TUE, 4904)
    late = [api_battle(f"{TUE}T04:52"), api_battle(f"{WED}T04:52")]  # +40 for Monday, +40 for Tuesday
    tuesday, wednesday = battles(TUE, 8, stars=1, pct=71, hour=7), battles(WED, 1, stars=1, pct=71)
    await live(db, FULL_LOG + battles(MON, 8) + tuesday + wednesday + late, trophies=4944 - 12)
    assert (drawn[-1]["bod"], drawn[-1]["bod_estimated"]) == (5000, True)
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4944, True)


async def test_the_day_of_an_attack_without_a_star(db, now, drawn):  # noqa: F811
    """What it brought isn't known, so the day's battles don't say exactly what it began with. The reading
    of the day before does."""
    tuesday = battles(TUE, 8, stars=1, pct=71) + battles(TUE, 1, attack=True, stars=0, pct=19, hour=20)
    log = FULL_LOG + battles(MON, 8) + tuesday
    await live(db, log, trophies=5000 - 96 + 1)
    assert (drawn[-1]["bod"], drawn[-1]["bod_estimated"]) == (5001, True)
    await nightly_ranking(db, MON, 5000)
    await live(db, log, trophies=5000 - 96 + 1)
    assert (drawn[-1]["bod"], drawn[-1]["bod_estimated"]) == (5000, False)


@pytest.mark.parametrize(
    ("sunday", "ended", "rank"),
    [("2026-12-06", 4990, 2), ("2026-11-29", 5300, None)],  # below 5000 | the last day of a season
)
async def test_a_day_after_a_reset_begins_at_5000(db, now, drawn, sunday, ended, rank):  # noqa: F811
    """Not where Sunday ended. Last season's place has nothing to do with the new one."""
    monday, tuesday = ((datetime.fromisoformat(sunday) + timedelta(days=n)).date() for n in (1, 2))
    now(f"{tuesday}T06:10")
    await nightly_ranking(db, sunday, ended)
    log = battles(sunday, 8) + battles(monday, 8, stars=1, pct=71, hour=7)
    log += [api_battle(f"{tuesday}T04:52"), *battles(tuesday, 1, stars=1, pct=71)]
    older = [api_battle("2026-11-28T04:00", kind="homeVillage")]
    await live(db, older + log, str(monday), trophies=5000 - 96 + 40 - 12)
    assert (drawn[-1]["bod"], drawn[-1]["bod_estimated"], drawn[-1]["bod_rank"]) == (5000, False, rank)


@pytest.mark.parametrize(
    ("sunday", "ended", "began", "reset"),
    [
        ("2026-12-06", 4990, 5000, True),  # below 5000
        ("2026-12-06", 5140, 5140, False),  # above it
        ("2026-12-06", None, 5000, False),  # nobody knows
        ("2026-11-29", 5300, 5000, True),  # the last day of a season
    ],
)
async def test_todays_card_says_that_the_trophies_were_reset(db, now, drawn, sunday, ended, began, reset):  # noqa: F811
    monday = (datetime.fromisoformat(sunday) + timedelta(days=1)).date()
    now(f"{monday}T18:00")
    if ended:
        await nightly_ranking(db, sunday, ended)
    older = [api_battle("2026-11-28T04:00", kind="homeVillage")]
    log = older + battles(sunday, 8) + battles(monday, 1, stars=1, pct=71)
    await live(db, log, str(monday), trophies=began - 12)
    assert (drawn[-1]["eod"], drawn[-1]["reset"]) == (ended or began, reset)


@pytest.mark.parametrize(
    ("monday", "at", "count", "total"),
    [
        (MON, "05:45", 5344, 5000),  # a season's first day: last season's count
        (MON, "06:10", 5344, 4988),
        (MON, "06:10", 5000, 4988),  # the battle isn't counted yet
        (MON, "18:00", 4948, 4948),  # by now it's right, whatever the log says
        ("2026-12-07", "05:01", 4856, 5000),  # after a week that ended under 5000
        ("2026-12-07", "06:10", 4856, 4988),
        ("2026-12-07", "06:10", 5128, 5128),
        (TUE, "06:10", 4856, 4856),  # there's no reset on any other day
    ],
)
async def test_a_count_from_before_mondays_reset(db, now, drawn, monday, at, count, total):  # noqa: F811
    """For minutes the game still shows it: the card said Total: 5344 on a day that began at 5000."""
    now(f"{monday}T{at}")
    log = FULL_LOG + (battles(monday, 1, stars=1, pct=71) if at > "06" else [])
    await live(db, log, monday, trophies=count)
    assert drawn[-1]["trophies"] == total


async def test_a_rank_from_before_a_seasons_reset(db, now, drawn):  # noqa: F811
    """The card said #3 beside 5000 trophies until the top 200 was read again."""
    top = [{"tag": OPP, "rank": 3, "trophies": 6120}]
    await ranks.store_rankings(db, top, "2026-11-29", datetime(2026, 11, 30, 4, 45, tzinfo=UTC))
    for at, day, trophies, rank in (("04:50", "2026-11-29", 6120, 3), ("05:01", MON, 5000, None)):
        now(f"{MON}T{at}")
        await live(db, FULL_LOG, day, trophies=trophies)
        assert (drawn[-1]["trophies"], drawn[-1]["rank"]) == (trophies, rank)


async def test_an_attack_without_a_star_on_a_seasons_first_day(db, now, drawn):  # noqa: F811
    """It can bring some trophies, which only the count says."""
    now(f"{MON}T06:10")
    await live(db, FULL_LOG + battles(MON, 1, attack=True, stars=0, pct=40), MON, trophies=5003)
    assert drawn[-1]["trophies"] == 5003


async def test_a_day_the_log_has_lost_the_beginning_of(db, now, drawn):  # noqa: F811
    """Nobody can tell whether a battle came after Monday's reading, so Tuesday only likely began there."""
    now("2026-12-03T18:00")
    await nightly_ranking(db, MON, 4960)
    attacks = [*battles(TUE, 8, attack=True), *battles(WED, 8, attack=True)]
    log = attacks[4:] + battles("2026-12-03", 4, attack=True)  # the last 16
    card = await live(db, log, trophies=5000 + 12 * 40)
    assert card.note  # only part of this day is still in the log
    assert (drawn[-1]["bod"], drawn[-1]["bod_estimated"]) == (4960, True)
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (5000, False)


async def test_two_readings_that_agree_are_certain(db, now, drawn):  # noqa: F811
    """The log doesn't go back to Monday's reading, and an attack without a star may have brought a trophy.
    But the count leads to 5001, and that reading was 5000."""
    await nightly_ranking(db, MON, 5000)
    tuesday = [*battles(TUE, 7, attack=True), api_battle(f"{TUE}T20:00", stars=0, pct=19)]
    await live(db, tuesday + battles(WED, 8, attack=True), trophies=5000 + 7 * 40 + 1 + 8 * 40)
    assert (drawn[-1]["bod"], drawn[-1]["bod_estimated"]) == (5000, False)


async def test_a_monday_count_that_is_behind_says_nothing_of_sunday(db, now, drawn):  # noqa: F811
    """5000 after a defense that isn't counted yet: Monday didn't begin at 5012, nor did Sunday end there."""
    sunday, monday = "2026-12-06", "2026-12-07"
    now(f"{monday}T06:10")
    await nightly_ranking(db, sunday, 4700)
    log = FULL_LOG + battles(sunday, 8) + [api_battle(f"{monday}T04:52")]  # after the reading
    log += battles(monday, 1, stars=1, pct=71)
    await live(db, log, monday, trophies=5000)
    assert (drawn[-1]["eod"], drawn[-1]["eod_estimated"]) == (4700, True)


async def test_a_weekly_count_in_the_ranking_is_no_days_end(db, now, drawn):  # noqa: F811
    """A player who joined after a demotion got the count of the league below on the days before it, in the
    ranking too."""
    saturday, sunday, monday = "2026-12-05", "2026-12-06", "2026-12-07"
    now(f"{monday}T18:00")
    await nightly_ranking(db, saturday, 90, rank=12297)
    await nightly_ranking(db, sunday, 129, rank=12364)
    log = FULL_LOG + battles(sunday, 8) + [api_battle(f"{monday}T08:00", kind="ranked")]
    coc = fake_coc(log, league="Legend League II", trophies=40)
    await cog.live_day_card(NS(db=db, coc=coc), OPP, sunday, None)
    card = drawn[-1]
    assert (card["eod"], card["bod"], card["bod_rank"]) == (None, None, None)


# ------------------------------------------------------------------ how an estimate looks


@pytest.mark.parametrize(("estimated", "mark"), [(True, "~"), (False, "")])
def test_an_estimate_is_drawn_with_a_tilde(monkeypatch, estimated, mark):
    texts = []
    real = cards._game_text
    monkeypatch.setattr(
        cards,
        "_game_text",
        lambda c, x, y, text, *a, **kw: texts.append(text) or real(c, x, y, text, *a, **kw),
    )
    cards.render_legend_day(
        player_name="Alice",
        day=TUE,
        today=False,
        trophies=None,
        cap=8,
        attacks=[],
        defenses=[cards.ArmyBattle(-28, autofill=True, estimated=estimated)],
        eod=4952,
        eod_estimated=estimated,
        bod=5000,
        bod_estimated=estimated,
    )
    assert f"{mark}4952" in texts and f"{mark}5000" in texts and f"{mark}-28" in texts


@pytest.mark.parametrize(("estimated", "text"), [(True, "~-28"), (False, "-28")])
def test_an_estimate_in_the_text_version(estimated, text):
    line = E.hit_line(Hit("defense", -28, autofill=True, estimated=estimated))
    assert line.split("`")[1].strip() == text


@pytest.mark.parametrize("estimated", [True, False])
def test_an_estimate_in_the_table_of_the_week(estimated):
    """Nothing but the day's row tells of its Auto Defenses there."""
    auto = Hit("defense", -28, autofill=True, estimated=estimated)
    held, lost = Hit("defense", 0, stars=0, destruction=40), Hit("defense", -40, stars=3, destruction=100)
    days = [
        WeekDay(MON, 5000, 4960, DayStats("#A", defenses=[0, -40], defense_hits=[held, lost])),
        WeekDay(TUE, 4960, None, DayStats("#A", defenses=[-40, -28], defense_hits=[lost, auto])),
    ]
    e = E.week_embed(
        name="Alice", tag="#A", league="Legend League I", week_id=MON, days=days, weekly_cap=None
    )
    monday, tuesday = week_rows(e).values()
    assert monday[3:] == ["-40²", "-40"]
    assert tuesday[3:] == (["~-68²", "~-68"] if estimated else ["-68²", "-68"])
