"""Somebody who left the linked clans and came back. The day they left is recorded until then, and the battle
log may have lost what they did before ClashHero read them again: it isn't all of that day, or that week."""

import pytest
from test_legend_alert_buttons import api_battle, drawn, log_of, week_card  # noqa: F401
from test_legend_not_followed import (  # noqa: F401
    A_MOMENT_AGO,
    DOWN,
    TAG,
    TODAY,
    YESTERDAY,
    Api,
    clock,
    cut_log,
    day_command,
    left_last_week,
    logs,
    season_rows,
    store_day,
    store_player,
    week,
    wins,
)
from test_legend_phone_tables import week_rows, week_totals

LAST_WEEK = "2026-12-14"
SOME_IN_LOG = "ℹ️ Only part of this week is still in **Alice**'s battle log."
BATTLES_MISSING = "ℹ️ Some battles of this week are missing here."
MAY_BE_MISSING = "ℹ️ Some battles of this week may be missing here."


async def first_look(db, first_day, at):
    """ClashHero read the player's battle log anew ``at`` a time, and could use it from ``first_day`` on."""
    cursor = {"timestamp": f"{TODAY.replace('-', '')}T060000.000Z", "first_day": first_day, "first_look": at}
    await db.save_snapshot(f"battles:{TAG}", cursor, at)


@pytest.fixture
async def back(db):
    """Alice left on Thursday Dec 17 with 200 trophies. Her ten attacks of that Sunday were over when she came
    back on Tuesday, and the battle log had lost others by then: it has 16 at most."""
    await left_last_week(db)
    await store_day(db, "2026-12-22", 0, 0)
    await store_day(db, YESTERDAY, 0, 0)
    await store_day(db, TODAY, 0, 240, attacks=[40] * 6, battle_type="ranked")
    await db.execute("UPDATE players SET updated_at = ?, trophies = 240", (A_MOMENT_AGO,))
    await first_look(db, "2026-12-21", "2026-12-22T06:00:00+00:00")
    return db


def her_log(*log):
    return Api([*log, *wins(TODAY, 6, hour=6)], trophies=240, league="Legend League II")


# ------------------------------------------------------------------ the week they left in


async def test_the_week_they_left_in_is_read_live(back, week_card):  # noqa: F811
    """Until she was back it had the ten attacks, no total, and a line that some are missing. Then it ended
    with the 200 of Thursday, as if she had stopped there."""
    embed = (await week(back, her_log(*wins("2026-12-20", 10)), weeks_ago=1))["embed"]
    shown = week_rows(embed)
    assert shown["Dec 16"][:2] == ["80", "160"] and shown["Dec 17"][:2] == ["160", "—"]
    assert shown["Dec 20"][:3] == ["—", "—", "+400¹⁰"]
    assert week_card[-1]["trophies"] is None and week_totals(embed)[0] == SOME_IN_LOG


async def test_the_day_card_of_the_week_they_left_in(back, week_card):  # noqa: F811
    msg = await day_command(back, her_log(*wins("2026-12-20", 10)), days_ago=7)
    assert (week_card[-1]["trophies"], len(week_card[-1]["attacks"])) == (None, 15)
    assert msg["content"] == SOME_IN_LOG


async def test_the_text_of_the_week_they_left_in(back):
    """It is about the week, whichever of its days was asked for."""
    embed = await logs(back, her_log(*wins("2026-12-20", 10)), "day", "2026-12-15")
    assert embed.description.startswith(f"{SOME_IN_LOG}\n") and "**Attacks 15/30**" in embed.description
    assert "trophies" not in embed.description


@pytest.mark.parametrize("api", [her_log(*wins(TODAY, 10, hour=8)), her_log(), Api(error=TimeoutError())])
async def test_the_week_they_left_in_once_the_log_has_none_of_it(back, week_card, api):  # noqa: F811
    """Whether it is full, comes without the battles it should have, or doesn't come at all."""
    embed = (await week(back, api, weeks_ago=1))["embed"]
    assert week_rows(embed)["Dec 17"][:2] == ["160", "—"] and week_card[-1]["trophies"] is None
    assert week_totals(embed)[0] == MAY_BE_MISSING
    msg = await day_command(back, api, days_ago=7)
    assert week_card[-1]["trophies"] is None and msg["content"].splitlines()[-1] == MAY_BE_MISSING
    embed = await logs(back, api, "day", "2026-12-15")
    assert embed.description.startswith(f"{MAY_BE_MISSING}\n") and "trophies" not in embed.description


async def test_the_day_they_left_on_the_season_page(back):
    """Its last count, as on the card below: she can have fought on."""
    rows = season_rows(await logs(back, her_log()))
    assert [rows[f"12/{d}"][3] for d in (14, 15, 16, 17, 22, 24)] == ["80", "80", "160", "~200", "0", "240"]


async def test_a_week_they_left_in_and_never_came_back(db, week_card):  # noqa: F811
    """While the API is down there's only what ClashHero has: 200 trophies on Thursday."""
    await left_last_week(db)
    embed = (await week(db, Api(error=TimeoutError()), weeks_ago=1))["embed"]
    assert embed.author.name == DOWN and week_totals(embed)[0] == MAY_BE_MISSING
    assert week_rows(embed)["Dec 17"][:2] == ["160", "—"] and week_card[-1]["trophies"] is None


async def test_back_within_the_week(db, week_card):  # noqa: F811
    """Then the count at its end is the total, also of the battles nobody recorded."""
    await store_player(db, trophies=0, read=A_MOMENT_AGO, league="Legend League II")
    await store_day(db, LAST_WEEK, 0, 80, attacks=[40, 40], battle_type="ranked")
    await store_day(db, "2026-12-19", 400, 600, attacks=[40] * 5, battle_type="ranked")
    await store_day(db, "2026-12-20", 600, 600)
    await store_day(db, "2026-12-21", 0, 0)
    api = Api()
    embed = (await week(db, api, weeks_ago=1))["embed"]
    assert (api.reads, week_card[-1]["trophies"]) == (0, 600)
    assert week_totals(embed)[0] == BATTLES_MISSING


# ------------------------------------------------------------------ left on the last day of a week


async def followed_until(db, last_day="2026-12-13", back="2026-12-21"):
    """A week that ended with 80 trophies on Sunday Dec 13, then nothing until a Monday."""
    await store_player(db, trophies=0, read=A_MOMENT_AGO, league="Legend League II")
    for i in range(7, 13):
        await store_day(db, f"2026-12-{i:02d}", 0, 0)
    await store_day(db, last_day, 0, 80, attacks=[40, 40], battle_type="ranked")
    for i in range(int(back[-2:]), 25):
        await store_day(db, f"2026-12-{i:02d}", 0, 0)


async def move(db, kind, at, clan="#2PQ"):
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, ?, ?, ?)",
        (clan, TAG, kind, f"{at}:00+00:00"),
    )


async def test_a_week_before_one_in_a_league_that_is_not_recorded(db, week_card):  # noqa: F811
    """A member who was below Dragon League 28 for a week: nothing of the one before is missing."""
    await followed_until(db)
    await move(db, "leave", "2026-12-09T10:00")
    await move(db, "join", "2026-12-09T10:05")
    api = Api()
    embed = (await week(db, api, weeks_ago=2))["embed"]
    assert (api.reads, week_card[-1]["trophies"]) == (0, 80) and "ℹ️" not in embed.description


async def test_a_member_who_changed_clans_on_a_sunday(db, week_card):  # noqa: F811
    """ClashHero often sees them in the new clan first."""
    await followed_until(db)
    await move(db, "join", "2026-12-13T09:58", clan="#2PY0")
    await move(db, "leave", "2026-12-13T10:00")
    api = Api()
    await week(db, api, weeks_ago=2)
    assert (api.reads, week_card[-1]["trophies"]) == (0, 80)


async def test_somebody_who_left_on_a_sunday(db, week_card):  # noqa: F811
    await followed_until(db)
    await move(db, "leave", "2026-12-13T10:00")
    await week(db, Api(), weeks_ago=2)
    assert week_card[-1]["trophies"] is None


async def test_somebody_who_left_on_a_sunday_and_was_back_that_week(db, week_card):  # noqa: F811
    """Nobody is below Dragon League 28 for less than a week, so nothing else explains the missing days."""
    await followed_until(db, last_day="2026-12-20", back="2026-12-23")
    await week(db, Api(), weeks_ago=1)
    assert week_card[-1]["trophies"] is None


async def test_somebody_who_left_on_a_sunday_and_was_back_on_monday(db, week_card):  # noqa: F811
    """No day is missing, but the battle log had lost some battles since and was read anew. That alone says
    nothing: ClashHero also does it when the game has shown a member without a league for a moment."""
    await followed_until(db, last_day="2026-12-20", back="2026-12-21")
    await first_look(db, "2026-12-21", "2026-12-21T19:00:00+00:00")
    await week(db, Api(), weeks_ago=1)
    assert week_card[-1]["trophies"] == 80
    await move(db, "leave", "2026-12-20T10:00")
    await move(db, "join", "2026-12-21T18:59")
    await week(db, Api(), weeks_ago=1)
    assert week_card[-1]["trophies"] is None


# ------------------------------------------------------------------ days without a battle


async def quiet_week(db):
    """Two days of last week with a battle, the others without: the battle log had all of it, and quiet days
    aren't stored from it."""
    await store_player(db, trophies=0, read=A_MOMENT_AGO, league="Legend League II")
    await store_day(db, LAST_WEEK, 0, 40, attacks=[40], battle_type="ranked")
    await store_day(db, "2026-12-18", 40, 80, attacks=[40], battle_type="ranked")
    for day in ("2026-12-22", YESTERDAY, TODAY):
        await store_day(db, day, 0, 0)


async def test_quiet_days_of_somebody_new(db, week_card):  # noqa: F811
    await quiet_week(db)
    await db.execute("UPDATE player_names SET first_seen = '2026-12-22T09:00:00+00:00'")
    api = Api()
    embed = (await week(db, api, weeks_ago=1))["embed"]
    assert (api.reads, week_card[-1]["trophies"]) == (0, 80) and "ℹ️" not in embed.description


async def test_quiet_days_of_somebody_who_came_back(db, week_card):  # noqa: F811
    """She had left weeks before that."""
    await quiet_week(db)
    await store_day(db, "2026-12-02", 0, 0)
    await first_look(db, LAST_WEEK, "2026-12-22T09:00:00+00:00")
    api = Api()
    embed = (await week(db, api, weeks_ago=1))["embed"]
    assert (api.reads, week_card[-1]["trophies"]) == (0, 80) and "ℹ️" not in embed.description


# ------------------------------------------------------------------ in Legend League I


@pytest.fixture
async def back_in_legend_one(db):
    """Alice left on Tuesday after one attack and was back on Thursday. ClashHero's ranking had read her on
    Tuesday night, at 5,300. The battle log had all of Wednesday when she came back."""
    await store_player(db, read=A_MOMENT_AGO)
    await store_day(db, "2026-12-22", 5180, 5300, attacks=[40])
    await store_day(db, YESTERDAY, 5300, 5300, attacks=[40] * 8, defenses=[-40] * 8)
    await store_day(db, TODAY, 5300, 5300, attacks=[40, 40], defenses=[-40, -40])
    await first_look(db, YESTERDAY, "2026-12-24T09:00:00+00:00")
    return db


async def leave_on_tuesday(db):
    await move(db, "leave", "2026-12-22T10:00")


async def test_the_day_they_left_in_legend_league_one(back_in_legend_one, drawn):  # noqa: F811
    """The log still has 6 of each. The card had the one attack, as if that were all."""
    await leave_on_tuesday(back_in_legend_one)
    msg = await day_command(back_in_legend_one, Api(cut_log(), trophies=5300), days_ago=2)
    assert (len(drawn[-1]["attacks"]), len(drawn[-1]["defenses"])) == (6, 6)
    assert msg["content"] == "ℹ️ Only part of this day is still in **Alice**'s battle log."


async def test_the_day_they_left_once_the_log_has_lost_it(back_in_legend_one, drawn):  # noqa: F811
    """As while they were away: 5,180 and one attack don't make 5,300."""
    await leave_on_tuesday(back_in_legend_one)
    msg = await day_command(back_in_legend_one, Api(trophies=5300), days_ago=2)
    assert len(drawn[-1]["attacks"]) == 1
    assert msg["content"] == "ℹ️ Only part of this day was recorded for **Alice**."
    rows = season_rows(await logs(back_in_legend_one, Api()))
    assert [rows[f"12/{d}"][3] for d in (22, 23, 24)] == ["*5300", "5300", "5300"]
    embed = (await week(back_in_legend_one, Api()))["embed"]
    assert [week_rows(embed)[f"Dec {d}"][1] for d in (22, 23, 24)] == ["5300*", "5300", "5300"]


async def test_the_day_before_an_outage_in_legend_league_one(back_in_legend_one, drawn):  # noqa: F811
    """ClashHero was off from Tuesday to Thursday: she didn't leave, but her days don't fit together."""
    await back_in_legend_one.execute(
        "UPDATE legend_days SET end_trophies = 5220 WHERE end_trophies = 5300 AND legend_day = '2026-12-22'"
    )
    await day_command(back_in_legend_one, Api(cut_log(), trophies=5300), days_ago=2)
    assert len(drawn[-1]["attacks"]) == 6


async def test_a_member_whose_log_was_read_anew(back_in_legend_one, drawn):  # noqa: F811
    """The game showed her without a league for a moment. Her days fit together, so nothing is missing."""
    api = Api()
    msg = await day_command(back_in_legend_one, api, days_ago=2)
    assert api.reads == 0 and "content" not in msg


async def test_the_day_after_they_were_back(back_in_legend_one, drawn):  # noqa: F811
    await leave_on_tuesday(back_in_legend_one)
    api = Api()
    await day_command(back_in_legend_one, api, days_ago=1)
    assert api.reads == 0 and len(drawn[-1]["attacks"]) == 8
