"""The rarer ways the count, the battle log and the reset can meet: each rule of services/legend_days.py that
test_legend_days_add_up.py leaves out has one here."""

import pytest
from test_collector import setup  # noqa: F401
from test_legend_days_add_up import (
    ONE,
    TWO,
    Game,
    _down,
    attacks,
    battle,
    defenses,
    hit,
    promote,
    rank,
    utc,
)

from clashhero.repos.legends import live_day_stats
from clashhero.services.battlelog import parse_battles


@pytest.fixture
def game(setup):  # noqa: F811
    return Game(*setup)


def starless(when):
    """An attack without a star and 19%, which brings 1 trophy: only the count says so."""
    return battle(f"{utc(when):%Y%m%dT%H%M%S}.000Z", True, "#0" + when[-2:], "legend", 0, 19)


# ------------------------------------------------------------------ the battle log can't be read


async def test_a_log_down_over_the_reset_invents_nothing(game):
    """More than half an hour after an attack at 04:51 the log still doesn't answer."""
    await game.follow("12-08", attacks=attacks("12-08", 7), defenses=defenses("12-08", 8))
    before, count = len(game.alerts()), game.count
    working, game.coc.http.request = game.coc.http.request, _down
    await game.read("12-09 04:52", count + 40, hit("12-09 04:51", 40))
    await game.read("12-09 05:24")
    assert await game.invented() == 0 and game.alerts()[before:] == []
    game.coc.http.request = working
    await game.keep_reading("12-09 05:40", "12-09 06:20")
    assert await game.invented() == 0 and game.alerts()[before:] == [("attack", 40, count + 40)]


# ------------------------------------------------------------------ what a battle or an auto defense is worth


@pytest.mark.parametrize("counted", ["12-08 10:06", "12-08 10:10"])
async def test_an_attack_without_a_star_is_worth_what_the_count_says(game, counted):
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 5000 + (counted == "12-08 10:06"), starless("12-08 10:05"))
    await game.read("12-08 10:10", 5001)
    assert await game.battles("12-08") == [("attack", 1)] and await game.day("12-08") == (5000, 5001)


async def test_a_starless_attack_just_before_the_reset(game):
    await game.follow("12-08", attacks=attacks("12-08", 7), defenses=defenses("12-08", 8))
    await game.read("12-09 05:02", 5073, starless("12-09 04:57"))
    assert await game.day("12-08") == (5000, 5073) and await game.day("12-09") == (5073, 5073)


async def test_a_first_look_prices_mondays_starless_attack(game):
    game.log += [*attacks("12-07", 7), starless("12-07 11:00"), *defenses("12-07", 8)]
    game.log += [*attacks("12-06", 2), *defenses("12-06", 6)]
    await game.read("12-08 12:00", 5073)
    assert await game.day("12-07") == (5000, 5073) and await game.day("12-08") == (5073, 5073)


def test_a_held_base_counts_as_0_for_the_auto_defense():
    """On the live card of a player the bot doesn't follow as well."""
    raw = [*attacks("12-08", 8), *defenses("12-08", 6, worth=40), hit("12-08 20:00", 0, attack=False)]
    stats = live_day_stats("#A", parse_battles(raw), "2026-12-08", cap=8, ended=True)
    assert stats.defenses == [-40] * 6 + [0, -34]  # 240 / 7 = 34.29


async def test_a_price_the_count_only_seemed_to_show(game):
    """It drops by two auto defenses and a defense of the new day, which the log lists 40 minutes later."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 6))
    await game.read("12-09 05:01")
    await game.read("12-09 05:08", 5112 - 9)
    await game.keep_reading("12-09 05:10", "12-09 05:45")
    await game.read("12-09 05:48", 5112 - 9, hit("12-09 05:07", 9, attack=False))
    await game.read("12-09 05:59")
    assert (await game.battles("12-08"))[-2:] == [("auto", -26), ("auto", -26)]
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5103)


async def test_a_late_defense_beside_an_auto_defense_a_trophy_off(game):
    """The game took 22 for the auto defense where the rule says 23."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 6))
    count = 5000 + 320 - 6 * 26 - 9 - 22
    await game.read("12-09 05:02", count)
    await game.keep_reading("12-09 05:05", "12-09 05:40")
    await game.read("12-09 05:51", count, hit("12-09 04:58", 9, attack=False))
    assert (await game.battles("12-08"))[-2:] == [("defense", -9), ("auto", -22)]
    assert await game.day("12-08") == (5000, count) and await game.day("12-09") == (count, count)


# ------------------------------------------------------------------ a day begins


async def test_the_days_first_battle_before_the_count_shows_the_auto_defenses(game):
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 6))
    await game.read("12-09 05:01")
    await game.read("12-09 05:12", None, hit("12-09 05:08", 40))
    assert game.alerts()[-1] == ("attack", 40, 5112 + 40)
    await game.read("12-09 05:14", 5112 + 40)
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5152)


async def test_a_day_the_game_filled_nothing_in(game):
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 7))
    await game.read("12-09 05:12", 5138 + 40, hit("12-09 05:08", 40))
    assert await game.day("12-08") == (5000, 5138) and await game.day("12-09") == (5138, 5178)
    assert len(await game.battles("12-08")) == 15


async def test_mondays_reset_shows_late_after_a_low_sunday(game):
    await game.follow("12-13", 4900, attacks=attacks("12-13", 2), defenses=defenses("12-13", 6))
    await game.read("12-14 05:03")
    assert (await game.battles("12-13"))[-2:] == [("auto", -26), ("auto", -26)]
    assert await game.day("12-13") == (4900, 4772) and await game.day("12-14") == (5000, 5000)


async def test_a_weekly_tournament_begins_at_0_as_soon_as_the_count_does(game):
    await game.read("12-20 12:00", 640, league=TWO)
    await game.read("12-21 05:01")
    await game.read("12-21 05:12", 0)
    assert await game.day("12-21") == (0, 0)
    await game.read("12-21 06:31", 40, hit("12-21 06:30", 40, kind="ranked"))
    assert await game.day("12-21") == (0, 40) and game.alerts() == [("attack", 40, 40)]


async def test_a_last_attack_the_log_never_lists(game):
    await game.follow("12-08", attacks=attacks("12-08", 7), defenses=defenses("12-08", 8))
    await game.read("12-09 05:01", 5112)
    await game.keep_reading("12-09 05:05", "12-09 05:50")
    assert (await game.battles("12-08")).count(("attack", 40)) == 8 and await game.battles("12-09") == []
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5112)


async def test_an_unlisted_battle_after_a_low_sunday(game):
    await game.follow("12-13", 4900, attacks=attacks("12-13", 2), defenses=defenses("12-13", 6))
    await game.read("12-14 05:12", 5026)
    await game.keep_reading("12-14 05:17", "12-14 06:40")
    assert await game.day("12-13") == (4900, 4772)
    assert await game.day("12-14") == (5000, 5026) and await game.battles("12-14") == [("attack", 26)]


async def test_a_battle_listed_two_days_late(game):
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 7))
    end = 5000 + 320 - 7 * 26 - 14
    await game.read("12-09 05:12", end)
    await game.keep_reading("12-09 05:20", "12-09 06:20", every=10)
    await game.read("12-10 05:30", end)
    await game.read("12-10 10:00", end, hit("12-08 23:00", 14, attack=False))
    assert (await game.battles("12-08"))[-2:] == [("defense", -26), ("defense", -14)]  # no auto defense left
    assert await game.day("12-08") == (5000, end)


async def test_a_count_that_jumps_is_no_battle(game):
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 11:00", 5600)
    assert await game.day("12-08") == (5600, 5600) and await game.invented() == 0


async def test_an_unlisted_eighth_attack_on_a_promotion_day(game):
    count = await promote(game, 7, 8)
    await game.read("12-14 16:00", count + 40)
    await game.keep_reading("12-14 16:05", "12-14 16:50")
    assert (await game.battles("12-14")).count(("attack", 40)) == 8
    assert await game.day("12-14") == (5000, count + 40)


async def test_a_promotion_shown_before_its_count(game):
    await game.read("12-13 20:00", 640, league=TWO)
    await game.read("12-14 05:03", 640, league=ONE)
    await game.read("12-14 05:09", 5000)
    await game.read("12-14 09:06", 5040, hit("12-14 09:05", 40))
    assert await game.day("12-13") == (640, 640) and await game.day("12-14") == (5000, 5040)
    assert await game.invented() == 0 and game.alerts() == [("attack", 40, 5040)]


# ------------------------------------------------------------------ the first look at a player


async def test_a_first_look_right_after_the_reset(game):
    """The count is still yesterday's, without its two auto defenses."""
    game.log += [*attacks("12-07", 8), *defenses("12-07", 8), *attacks("12-08", 8), *defenses("12-08", 6)]
    await game.read("12-09 05:03", 5164)
    await game.read("12-09 05:09", 5112)
    await game.keep_reading("12-09 05:15", "12-09 06:10")
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5112)
    assert await game.battles("12-09") == [] and game.alerts() == []


async def test_the_bots_ranking_helps_a_first_look_while_the_count_is_behind(game):
    await rank(game, "12-08", 5112)
    game.log += [*attacks("12-08", 8), *defenses("12-08", 8), hit("12-09 11:58", 40)]
    await game.read("12-09 12:00", 5112)
    assert await game.day("12-09") == (5112, 5152) and await game.day("12-08") == (5000, 5112)


@pytest.mark.parametrize("counted", [True, False])
async def test_a_battle_from_before_the_first_look_listed_after_it(game, counted):
    """The count had it at the first look, or got it as late as the log did."""
    game.log += attacks("12-09", 2, hour=9)
    await game.read("12-09 12:00", 5080 - 26 * counted)
    await game.read("12-09 12:10", 5054, hit("12-09 11:40", 26, attack=False))
    await game.keep_reading("12-09 12:15", "12-09 13:00")
    assert await game.day("12-09") == (5000, 5054) and await game.invented() == 0


async def test_yesterdays_defense_listed_after_the_first_look(game):
    """The count had it, and the one auto defense it left room for."""
    game.log += [*attacks("12-09", 8), *defenses("12-09", 8), *attacks("12-10", 8), *defenses("12-10", 6)]
    count = 5000 + 320 - 6 * 26 - 9 - 24  # (14 x 26 + 9) / 15 = 24.87
    await game.read("12-11 05:30", count)
    await game.read("12-11 05:42", None, hit("12-11 04:50", 9, attack=False))
    assert (await game.battles("12-10"))[-2:] == [("defense", -9), ("auto", -24)]
    assert await game.day("12-10") == (5000, count) and await game.day("12-11") == (count, count)


async def test_an_absence_longer_than_the_battle_log(game):
    """Alice is away from Dec 8 to Dec 12, and the log goes back to Dec 10: what is between is lost."""
    await game.read("12-08 05:30", 5000)
    await game.read("12-08 12:30", 5160, *attacks("12-08", 4))
    game.log += [*attacks("12-10", 8), *defenses("12-10", 8), *attacks("12-11", 8), *defenses("12-11", 8)]
    await game.read("12-12 12:00", 5480, *attacks("12-12", 2, hour=6))
    assert await game.day("12-12") == (5400, 5480) and await game.day("12-11") == (5288, 5400)
    assert await game.day("12-10") is None and await game.day("12-09") is None
    assert await game.day("12-08") == (5000, 5160)


async def test_a_week_the_log_shows_but_for_one_small_battle(game):
    """17 attacks since Monday: the log lost the first, worth 26."""
    monday = [hit("12-07 09:00", 26, kind="ranked"), *attacks("12-07", 15, kind="ranked")]
    await game.read("12-09 10:05", 666, *monday, hit("12-09 10:00", 40, kind="ranked"), league=TWO)
    assert await game.day("12-09") == (626, 666)


@pytest.mark.parametrize(("count", "thursday"), [(800, (480, 720)), (300, None)])
async def test_a_weekly_day_worked_back_from_the_count(game, count, thursday):
    """The log goes back to Wednesday: Thursday is whole. A count too low for its battles leaves it out."""
    game.log += [*attacks("12-09", 10, kind="ranked"), *attacks("12-10", 6, kind="ranked")]
    await game.read("12-11 12:00", count, *attacks("12-11", 2, hour=9, kind="ranked"), league=TWO)
    assert await game.day("12-11") == (count - 80, count) and await game.day("12-10") == thursday
    assert await game.day("12-09") is None
