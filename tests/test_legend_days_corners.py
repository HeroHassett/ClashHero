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
    next_day,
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


@pytest.mark.parametrize("real", [6, 7])
async def test_auto_defenses_shown_after_the_days_first_battle(game, real):
    """A count that drops by two at once can't be a battle the log hasn't listed yet. By one it can: that
    waits for the log."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", real))
    end = 5320 - 26 * real
    await game.read("12-09 05:11", end + 40, hit("12-09 05:10", 40))
    await game.read("12-09 05:16", 5152)
    await game.keep_reading("12-09 05:20", "12-09 05:50")
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5152)
    assert (await game.battles("12-08"))[-1] == ("auto", -26) and await game.invented() == 0


async def test_an_auto_defense_as_dear_as_the_days_first_attack(game):
    """The count then looks as if it only lacked that attack."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 7))
    await game.read("12-09 05:11", 5138 + 26, hit("12-09 05:10", 26))
    await game.read("12-09 05:16", 5138)
    await game.keep_reading("12-09 05:20", "12-09 07:50", every=10)
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5138)
    assert (await game.battles("12-08"))[-1] == ("auto", -26) and await game.invented() == 0


async def test_a_defense_worth_an_auto_defense_is_listed_late(game):
    """The game filled nothing in for the day before, which had 7 defenses."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 7))
    await game.read("12-09 05:11", 5178, hit("12-09 05:10", 40))
    await game.read("12-09 06:01", 5152)
    await game.read("12-09 06:06", 5152, hit("12-09 06:00", 26, attack=False))
    await game.keep_reading("12-09 06:10", "12-09 06:50")
    assert await game.day("12-08") == (5000, 5138) and await game.day("12-09") == (5138, 5152)
    assert await game.battles("12-09") == [("attack", 40), ("defense", -26)]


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


@pytest.mark.parametrize("behind", [0, 40])
@pytest.mark.parametrize(("known", "end", "battles"), [(5, 5112, 16), (4, 5030, 9)])
async def test_the_last_day_before_an_absence(game, known, end, battles, behind):
    """Alice fights on for two days where nobody reads her. The log still lists her last 3 attacks and 2
    defenses of the first day: with 5 attacks known before that's all of it, with 4 one is lost."""
    await game.read("12-08 05:30", 5000)
    seen = [*attacks("12-08", known), *defenses("12-08", 5)]
    await game.read("12-08 14:00", 5000 + 40 * known - 130, *seen)
    away = [*attacks("12-08", 8 - known, hour=20), *defenses("12-08", 2, hour=21)]
    away += [*attacks("12-09", 8), *defenses("12-09", 8), *attacks("12-10", 4), *defenses("12-10", 5)]
    await game.read("12-10 15:00", 5294 - behind, *away, hit("12-10 14:58", 40))
    await game.read("12-10 15:04", 5294)
    await game.keep_reading("12-10 15:06", "12-10 15:20", every=2)
    assert await game.day("12-10") == (5224, 5294) and await game.day("12-09") == (5112, 5224)
    assert await game.day("12-08") == (5000, end) and len(await game.battles("12-08")) == battles


async def test_the_bots_ranking_completes_the_last_day_before_an_absence(game):
    """The log goes back to the fourth of Alice's 6 attacks. That the 3 known are all the others is only clear
    from the count the ranking read at the end of the day."""
    await game.read("12-08 05:30", 5000)
    await game.read("12-08 14:00", 4990, *attacks("12-08", 3), *defenses("12-08", 5))
    await rank(game, "12-08", 5110)
    game.log += [*attacks("12-08", 3, hour=20), *attacks("12-09", 8), *defenses("12-09", 8)]
    await game.read("12-10 15:00", 5144 + 200 - 130, *attacks("12-10", 5), *defenses("12-10", 5))
    assert await game.day("12-08") == (5000, 5032) and await game.day("12-09") == (5032, 5144)
    assert (await game.battles("12-08"))[-4:] == [("attack", 40), *[("auto", -26)] * 3]


@pytest.mark.parametrize("real", [8, 5])
async def test_an_absence_that_ends_with_the_count_behind(game, real):
    """What the later days began with moves when the count catches up, not the day followed before, nor what
    its auto defenses cost."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", real))
    game.log += [*attacks("12-09", 8), *defenses("12-09", 8)]
    await game.read("12-10 15:00", 5224 + 280, *attacks("12-10", 7), hit("12-10 14:58", 40))
    await game.keep_reading("12-10 15:01", "12-10 15:03", every=1)
    game.count += 40
    await game.keep_reading("12-10 15:04", "12-10 15:20", every=2)
    assert await game.day("12-10") == (5224, 5544) and await game.day("12-09") == (5112, 5224)
    assert await game.day("12-08") == (5000, 5112)
    assert (await game.battles("12-08"))[8 + real :] == [("auto", -26)] * (8 - real)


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


# ------------------------------------------------------------------ nothing could be read for hours


@pytest.mark.parametrize("behind", [0, 40])
@pytest.mark.parametrize(("before", "start"), [("12-07", 5224), ("12-12", 5224), ("12-26", 5000)])
async def test_an_outage_with_a_whole_log_of_new_attacks(game, before, start, behind):
    """Alice plays her 8 attacks of the day just before the reset and 8 more after it. The log keeps 16, so it
    has lost the attack known last, but nothing in between. ``behind``: the count lacks the newest one."""
    day, today = next_day(before), next_day(next_day(before))
    await game.follow(before, attacks=attacks(before, 8), defenses=defenses(before, 8))
    await game.read(f"{today} 02:59", 5112 - 208, *defenses(day, 8))
    told = len(game.alerts())
    new = [*attacks(today, 8, hour=3), *attacks(today, 8, hour=6)]
    await game.read(f"{today} 09:00", start + 320 - behind, *new)
    await game.read(f"{today} 09:05", start + 320)
    assert await game.day(day) == (5112, 5224) and await game.day(today) == (start, start + 320)
    totals = [*range(4944, 5225, 40), *range(start + 40, start + 321, 40)]
    assert game.alerts()[told:] == [("attack", 40, total) for total in totals]


async def test_an_outage_in_which_the_log_loses_battles(game):
    """Below Legend League I a day has no limit: 20 attacks in one night, and the log keeps 16."""
    await game.read("12-08 10:00", 0, league=TWO)
    await game.read("12-08 11:00", 40, hit("12-08 10:55", 40, kind="ranked"))
    await game.read("12-09 09:00", 840, *attacks("12-09", 20, hour=3, kind="ranked"))
    assert game.alerts()[1:] == [("attack", 40, total) for total in range(240, 841, 40)]
    assert await game.day("12-08") == (0, 840) and await game.day("12-09") == (840, 840)
    assert len(await game.battles("12-08")) == 17


async def test_an_outage_over_the_seasons_end(game):
    """The old season's last day still gets its battles. What the lost ones brought, the reset hides."""
    await game.read("12-27 11:00", 40, hit("12-27 10:55", 40, kind="ranked"), league=TWO)
    await game.read("12-28 09:00", 0, *attacks("12-28", 20, hour=3, kind="ranked"))
    assert len(game.alerts()) == 16 and len(await game.battles("12-27")) == 17
    assert await game.day("12-27") == (0, 680) and await game.day("12-28") == (0, 0)


async def test_an_outage_of_more_than_a_day(game):
    """Battles older than a day are stored, but no news any more."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 8))
    game.log += [*attacks("12-09", 8, hour=6), *defenses("12-09", 8)]
    await game.read("12-10 09:00", 5224 + 320, *attacks("12-10", 8, hour=6))
    assert await game.day("12-09") == (5112, 5224) and await game.day("12-10") == (5224, 5544)
    told = [*range(5432 - 26, 5432 - 209, -26), *range(5264, 5545, 40)]
    assert [total for _, _, total in game.alerts()[16:]] == told


@pytest.mark.parametrize("lost", [40, 11])
@pytest.mark.parametrize("behind", [40, 0, -40])
async def test_an_outage_that_ends_while_a_battle_is_on_its_way(game, behind, lost):
    """The newest attack isn't in the count yet, or the count has one that the log lists five minutes later.
    What the day before ended with was read off that count, so it is put right too."""
    await game.read("12-08 11:00", 40, hit("12-08 10:55", 40, kind="ranked"), league=TWO)
    new = [hit("12-09 02:00", lost, kind="ranked"), *attacks("12-09", 11, hour=3, kind="ranked")]
    new += attacks("12-09", 5, hour=8, kind="ranked")
    late = hit("12-09 08:50", 40, kind="ranked")
    end = 40 + lost + 440
    await game.read("12-09 09:00", end + 200 - behind, *new)
    assert await game.day("12-08") == (0, max(480, end - behind))  # its listed battles add up to 480
    await game.read("12-09 09:05", end + 240, late)
    assert (await game.day("12-08"))[1] >= 480
    await game.keep_reading("12-09 09:10", "12-09 09:30")
    assert await game.day("12-08") == (0, end) and await game.day("12-09") == (end, end + 240)


@pytest.mark.parametrize("after", [0, 5])
@pytest.mark.parametrize(("before", "start"), [("12-08", 840), ("12-13", 0)])
async def test_a_log_down_over_a_reset_loses_battles(game, before, start, after):
    """The count shows 20 attacks before the reset and some after it. The log is back with the last 16."""
    today = next_day(before)
    await game.read(f"{before} 11:00", 40, hit(f"{before} 10:55", 40, kind="ranked"), league=TWO)
    working, game.coc.http.request = game.coc.http.request, _down
    await game.read(f"{today} 04:30", 840, *attacks(today, 20, hour=3, kind="ranked"))
    await game.read(f"{today} 05:30", start)
    await game.read(f"{today} 07:00", start + 40 * after, *attacks(today, after, hour=6, kind="ranked"))
    game.coc.http.request = working
    await game.keep_reading(f"{today} 07:30", f"{today} 08:00")
    totals = [*range(240 + 40 * after, 841, 40), *range(start + 40, start + 40 * after + 1, 40)]
    assert game.alerts() == [("attack", 40, total) for total in totals]
    assert await game.day(before) == (0, 840) and await game.day(today) == (start, start + 40 * after)


@pytest.mark.parametrize(("before", "begins"), [("12-08", 54), ("12-13", 0)])
async def test_a_day_whose_first_battles_the_log_lost(game, before, begins):
    """Until it is over its start stands in for them, so that the totals are right. Then it is what the day
    before ended with, or Monday's 0."""
    day = next_day(before)
    await game.read(f"{before} 11:00", 40, hit(f"{before} 10:55", 40, kind="ranked"), league=TWO)
    game.log.append(hit(f"{before} 20:00", 26, attack=False, kind="ranked"))
    await game.read(f"{day} 09:00", begins + 800, *attacks(day, 20, hour=6, kind="ranked"))
    assert await game.day(before) == (0, 54) and await game.day(day) == (begins + 160, begins + 800)
    await game.read(f"{day} 10:05", begins + 840, hit(f"{day} 10:00", 40, kind="ranked"))
    totals = [("attack", 40, begins + total) for total in range(200, 841, 40)]
    assert game.alerts() == [("defense", 14, 54), *totals]
    await game.read(f"{next_day(day)} 05:30")
    assert await game.day(day) == (begins, begins + 840)
    assert await game.day(next_day(day)) == (begins + 840, begins + 840)


async def test_a_late_count_moves_no_day_it_says_nothing_about(game):
    """The log lost the day's first 4 battles, so its start isn't what the day before ended with."""
    await game.read("12-08 11:00", 40, hit("12-08 10:55", 40, kind="ranked"), league=TWO)
    await game.read("12-09 09:00", 800, *attacks("12-09", 20, hour=6, kind="ranked"))
    await game.read("12-09 09:05", 840)
    await game.keep_reading("12-09 09:10", "12-09 09:20")
    assert await game.day("12-08") == (0, 40) and await game.day("12-09") == (200, 840)


async def test_an_outage_that_ends_just_after_a_reset(game):
    """The first look back waits until the count shows the reset, and still tells what was fought before."""
    await game.read("12-08 11:00", 40, hit("12-08 10:55", 40, kind="ranked"), league=TWO)
    await game.read("12-09 05:05", 840, *attacks("12-09", 20, hour=3, kind="ranked"))
    await game.keep_reading("12-09 05:10", "12-09 05:40")
    assert game.alerts() == [("attack", 40, total) for total in range(240, 841, 40)]


@pytest.mark.parametrize("known", [2, 5])
async def test_a_log_down_for_two_days(game, known):
    """Only the count could be read. The log then lists the last 3 attacks of the first day: with 5 known
    before that is all of it, with 2 the three in between are lost."""
    await game.read("12-08 05:30", 5000)
    await game.read("12-08 12:00", 5000 + 40 * known, *attacks("12-08", known))
    working, game.coc.http.request = game.coc.http.request, _down
    await game.read("12-08 21:30", 5320, *attacks("12-08", 8 - known, hour=20))
    await game.read("12-08 22:30", 5112, *defenses("12-08", 8, hour=21))
    await game.read("12-09 05:30")
    await game.read("12-09 21:00", 5224, *attacks("12-09", 8), *defenses("12-09", 8))
    await game.read("12-10 05:30")
    await game.read("12-10 13:59", 5424, *attacks("12-10", 5))
    game.coc.http.request = working
    await game.keep_reading("12-10 14:00", "12-10 15:00")
    assert await game.day("12-10") == (5224, 5424) and await game.day("12-09") == (5112, 5224)
    assert await game.day("12-08") == ((5000, 5112) if known == 5 else (5000, 5080))
    assert await game.invented() == 0
