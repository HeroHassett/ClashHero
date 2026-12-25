from datetime import UTC, datetime

import pytest

from clashhero.utils.seasons import (
    clan_games,
    clan_games_by_id,
    cwl_search,
    cwl_season_id,
    day_range,
    game_season,
    latest_clan_games,
    legend_day_bounds,
    legend_day_id,
    next_clan_games,
    next_cwl,
    previous_game_season,
    raid_weekend,
    ranked_week,
    season_by_id,
    season_for_date,
    season_label,
)


def dt(*args):
    return datetime(*args, tzinfo=UTC)


def test_game_season_mid_cycle():
    s = game_season(dt(2026, 11, 7, 12))
    assert s.start == dt(2026, 11, 2, 5)
    assert s.end == dt(2026, 11, 30, 5)
    assert s.id == "2026-11-02"  # Supercell ids seasons by start date
    assert s.start.weekday() == 0


def test_game_season_boundary():
    assert game_season(dt(2026, 11, 30, 5)).start == dt(2026, 11, 30, 5)
    assert game_season(dt(2026, 11, 30, 4, 59)).end == dt(2026, 11, 30, 5)


def test_season_before_anchor():
    s = game_season(dt(2025, 9, 1))
    assert s.start < dt(2025, 9, 1) < s.end
    assert s.start.weekday() == 0


def test_previous_season():
    assert previous_game_season(dt(2026, 11, 7)).end == dt(2026, 11, 2, 5)


def test_legend_day():
    assert legend_day_bounds(dt(2026, 11, 7, 3)) == (dt(2026, 11, 6, 5), dt(2026, 11, 7, 5))
    assert legend_day_id(dt(2026, 11, 7, 6)) == "2026-11-07"


def test_cwl_season_id():
    assert cwl_season_id(dt(2026, 1, 3)) == "2026-01"


def test_cwl_is_started_in_the_first_days_of_a_month():
    january = cwl_search(dt(2027, 1, 20))
    assert (january.start, january.end) == (dt(2027, 1, 1, 8), dt(2027, 1, 4, 8))
    assert next_cwl(dt(2027, 1, 1, 7, 59)) == dt(2027, 1, 1, 8)
    assert next_cwl(dt(2027, 1, 1, 8)) == dt(2027, 2, 1, 8)
    assert next_cwl(dt(2027, 2, 28)) == dt(2027, 3, 1, 8)
    assert next_cwl(dt(2026, 12, 31, 23)) == dt(2027, 1, 1, 8)


def test_raid_weekend():
    # 2026-11-07 is a Saturday; raid weekend started Friday 2026-11-06 07:00.
    w = raid_weekend(dt(2026, 11, 7, 12))
    assert w.start == dt(2026, 11, 6, 7)
    assert w.contains(dt(2026, 11, 7, 12))
    # Friday before 07:00 belongs to the previous week's (finished) raid.
    assert raid_weekend(dt(2026, 11, 13, 6)).start == dt(2026, 11, 6, 7)


def test_day_range():
    assert day_range(dt(2026, 12, 25, 7), dt(2026, 12, 28, 7)) == "Dec 25 – 28"
    assert day_range(dt(2026, 10, 30, 7), dt(2026, 11, 2, 7)) == "Oct 30 – Nov 2"


def test_clan_games():
    w = clan_games(dt(2026, 11, 7))
    assert w.start == dt(2026, 11, 22, 8)
    assert w.end == dt(2026, 11, 28, 8)


def test_the_latest_clan_games_are_last_months_until_the_next_start():
    assert latest_clan_games(dt(2026, 12, 31, 23, 50)).id == "2026-12"
    assert latest_clan_games(dt(2027, 1, 1, 0, 10)).id == "2026-12"
    assert latest_clan_games(dt(2027, 1, 22, 7, 59)).id == "2026-12"
    assert latest_clan_games(dt(2027, 1, 22, 8)).id == "2027-01"


def test_next_clan_games_are_the_month_after_in_every_month():
    months = [f"2027-{m:02d}" for m in range(1, 13)]
    assert [next_clan_games(clan_games_by_id(m)).id for m in months] == [*months[1:], "2028-01"]


def test_season_matches_api_season_ids():
    # legendStatistics.bestSeason.id seen from the live API was "2025-12-29".
    assert game_season(dt(2026, 1, 5)).id == "2025-12-29"


def test_ranked_week():
    w = ranked_week(dt(2026, 11, 7, 12))
    assert (w.id, w.start, w.end) == ("2026-11-02", dt(2026, 11, 2, 5), dt(2026, 11, 9, 5))
    assert ranked_week(dt(2026, 11, 9, 4, 59)).id == "2026-11-02"
    assert ranked_week(dt(2026, 11, 9, 5)).id == "2026-11-09"


def test_the_season_a_page_without_numbers_looked_at():
    from clashhero.utils.seasons import season_reach

    season = game_season(dt(2026, 11, 7, 12))
    assert season_reach(season, dt(2026, 11, 7, 12)) == "since the season started on Nov 2"
    assert season_reach(season, dt(2026, 12, 1)) == "in the season Nov 2 – Nov 30, 2026"


def test_season_label_and_lookup():
    s = season_for_date("2026-11-03")
    assert s.id == "2026-11-02" and season_label(s) == "Nov 2 – Nov 30, 2026"
    assert season_for_date("2026-11").id == "2026-11-02"
    assert season_for_date("not a date") is None
    assert season_label(season_by_id("2026-12-28")) == "Dec 28 – Jan 25, 2027"  # as short as the others


@pytest.mark.parametrize(
    "typed", ["9999-12-31", "9999-12", "0001-01-01", "0001-01", "0001-01-01T00:00+14:00"]
)
def test_a_date_at_the_end_of_the_calendar_has_no_season(typed):
    """Its season would begin before the year 1 or end after 9999, where Python stops counting."""
    assert season_for_date(typed) is None
