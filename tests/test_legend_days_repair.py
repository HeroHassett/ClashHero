"""The one-time repair of legend days stored before services.legend_days: battles on the wrong day, made-up
ones, missing auto defenses, and starts, ends, totals and ranks that don't follow from the battles."""

import asyncio
from datetime import date, timedelta

import pytest

from clashhero.db.database import ONE_TIME_FIXES, Database
from clashhero.repos import ranks

FIX_START = next((i for i, sql in enumerate(ONE_TIME_FIXES) if "overrun_fix" in sql), len(ONE_TIME_FIXES))
TAG = "#2PY"
WED, THU, FRI, SAT = "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12"
SUN, MON, TUE = "2026-12-13", "2026-12-14", "2026-12-15"
GUESS, FILL = None, "autofill"


async def store(db, day, start, end, *battles, attacks=(), defenses=(), league="legend", total=0):
    """A stored day with its battles. ``battles``: (trophies, type, time of day[, kind]); ``attacks`` and
    ``defenses`` are from the battle log, one an hour from 06:00 and 07:00 UTC on."""
    listed = [(t, league, f"{6 + i:02d}:00:00", "attack") for i, t in enumerate(attacks)]
    listed += [(t, league, f"{7 + i:02d}:30:00", "defense") for i, t in enumerate(defenses)]
    for trophies, battle_type, at, *kind in [*listed, *battles]:
        on = date.fromisoformat(day) + timedelta(days=at < "05")
        time = f"{on:%Y%m%d}T{at.replace(':', '')}.000Z" if battle_type in ("legend", "ranked") else None
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type, battle_time) VALUES (?, ?, '2026-11-30', ?, ?, ?, ?, ?, ?)",
            (
                *(TAG, day, kind[0] if kind else "attack" if trophies > 0 else "defense", trophies, total),
                *(f"{on}T{at}+00:00", battle_type, time),
            ),
        )
    if start is not None:
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, '2026-11-30', ?, ?)",
            (TAG, day, start, end),
        )


async def repair(db):
    await db.execute(f"PRAGMA user_version = {FIX_START}")
    await db._run_one_time_fixes()


async def day(db, legend_day):
    """(start, end, the worths of the attacks, of the defenses, of the auto defenses)."""
    row = await db.fetchone("SELECT * FROM legend_days WHERE legend_day = ?", (legend_day,))
    out = {"attack": [], "defense": [], FILL: []}
    for e in await db.fetchall("SELECT * FROM legend_events WHERE legend_day = ? ORDER BY id", (legend_day,)):
        out[FILL if e["battle_type"] == FILL else e["kind"]].append(e["trophies"])
    return (row and row["start_trophies"], row and row["end_trophies"], *out.values())


async def ranking(db, legend_day, trophies):
    """That day's ranking: ``trophies`` for our player, between others with 5290, 5190, 5090 ..."""
    others = [(f"#{n}", 5390 - 100 * n) for n in range(1, 9)]
    rows = sorted([*others, (TAG, trophies)], key=lambda r: -r[1])
    await ranks.store_full_ranking(db, legend_day, [(tag, i, t) for i, (tag, t) in enumerate(rows, 1)])


async def place(db, legend_day):
    return await ranks.eod_rank(db, TAG, legend_day), await ranks.eod_trophies(db, TAG, legend_day)


async def test_an_attack_that_ran_over_the_reset_goes_back_a_day(db):
    await store(db, THU, 5000, 5070, attacks=[30] * 7, defenses=[-20, -20, -20, -20, -15, -15, -15, -15])
    late = (40, "legend", "05:00:40")
    await store(db, FRI, 5070, 5130, late, attacks=[25] * 4, defenses=[-20] * 4)
    await ranking(db, THU, 5070)
    await repair(db)
    assert await day(db, THU) == (5000, 5110, [30] * 7 + [40], [-20] * 4 + [-15] * 4, [])
    assert await day(db, FRI) == (5110, 5130, [25] * 4, [-20] * 4, [])
    assert await place(db, THU) == (3, 5110)


@pytest.fixture
async def two_bots(tmp_path):
    bots = [Database(tmp_path / "bot.db") for _ in range(2)]
    for bot in bots:
        await bot.connect()
    yield bots
    for bot in bots:
        await bot.close()


async def test_two_bots_that_start_at_once_repair_only_once(two_bots):
    db = two_bots[0]
    await store(db, THU, 5000, 5030, attacks=[30])
    await store(db, FRI, 5030, 5095, (40, "legend", "05:00:40"), attacks=[25])
    await db.execute(f"PRAGMA user_version = {FIX_START}")

    async def start(bot):
        await bot._run_one_time_fixes()
        await bot.conn.commit()

    await asyncio.gather(*map(start, two_bots))
    assert await day(db, THU) == (5000, 5070, [30, 40], [], [])
    assert await day(db, FRI) == (5070, 5095, [25], [], [])


async def test_an_attack_over_the_reset_goes_back_a_season_with_its_day(db):
    await store(db, "2026-11-30", 5000, 5040, (40, "legend", "05:01:00"))
    await repair(db)
    rows = await db.fetchall("SELECT legend_day, season_id FROM legend_events")
    assert [tuple(r) for r in rows] == [("2026-11-29", "2026-11-02")]


async def test_a_weekly_battle_over_mondays_reset_goes_back_a_week(db):
    await store(db, SUN, 100, 180, attacks=[40, 40], league="ranked")
    await store(db, MON, 180, 11, (40, "ranked", "05:00:38"), (11, "ranked", "17:00:05", "defense"))
    await store(db, TUE, 11, 51, (40, "ranked", "05:02:00"))
    await repair(db)
    assert (await day(db, SUN))[2:] == ([40] * 3, [], [])
    assert await day(db, MON) == (0, 11, [], [11], [])  # a week begins at 0
    assert await day(db, TUE) == (11, 51, [40], [], [])  # only Monday's reset is a week's


async def test_a_week_below_legend_league_one_begins_at_0(db):
    await store(db, MON, -12, 104, attacks=[40, 24], defenses=[40], league="ranked")
    await store(db, TUE, 90, 104, attacks=[14], league="ranked")  # not a Monday
    await repair(db)
    assert (await day(db, MON))[:2] == (0, 104)
    assert (await day(db, TUE))[:2] == (90, 104)


async def test_a_monday_without_a_battle_begins_at_0(db):
    await store(db, MON, 640, 0)
    await store(db, TUE, 640, 640)  # his league may not have begun a new week
    await repair(db)
    assert (await day(db, MON))[:2] == (0, 0)
    assert (await day(db, TUE))[:2] == (640, 640)


async def test_a_weeks_days_follow_from_battles_that_add_up_to_the_count(db):
    """A first look on Wednesday gave the days before it the count of that moment, and began each with it."""
    await store(db, MON, 340, 380, attacks=[40, 40], league="ranked")
    await store(db, TUE, 360, 380, attacks=[40] * 6, defenses=[20], league="ranked")
    await store(db, "2026-12-16", 340, 396, attacks=[40, 16], league="ranked")
    await store(db, "2026-12-17", 380, 396, league="ranked")
    await repair(db)
    assert (await day(db, MON))[:2] == (0, 80)
    assert (await day(db, TUE))[:2] == (80, 340)
    assert (await day(db, "2026-12-16"))[:2] == (340, 396)
    assert (await day(db, "2026-12-17"))[:2] == (396, 396)


async def test_a_week_with_battles_missing_stays(db):
    await store(db, MON, 340, 380, attacks=[40, 40], league="ranked")
    await store(db, TUE, 340, 396, attacks=[40, 16], league="ranked")
    await repair(db)
    assert (await day(db, MON))[:2] == (340, 380) and (await day(db, TUE))[:2] == (340, 396)


async def test_normal_wins_are_no_battles(db):
    await store(db, THU, 5000, 5040, (0, GUESS, "09:00:00"), (0, "legend", "10:00:00"), (40, GUESS, "12:00"))
    await store(db, FRI, 0, 0, (0, GUESS, "09:00:00"), (0, "ranked", "10:00:00"))
    await repair(db)
    assert (await day(db, THU))[2:] == ([40], [0], [])  # a held base was attacked, a guess may be right
    assert (await day(db, FRI))[2:] == ([], [0], [])


async def test_the_auto_defense_a_normal_win_kept_out_is_booked(db):
    await store(db, WED, 5000, 5020, attacks=[30] * 8, defenses=[-25, -25, -25, -25, -30, -30, -30, -30])
    await store(db, THU, 5020, 5010, (0, GUESS, "09:00:00"), attacks=[25] * 8, defenses=[-30] * 7)
    await store(db, FRI, 4982, 4982)
    await ranking(db, THU, 5010)
    await repair(db)
    assert await day(db, THU) == (5020, 4982, [25] * 8, [-30] * 7, [-28])  # -430 / 15
    assert await place(db, THU) == (5, 4982)


async def test_an_auto_defense_booked_before_the_eighth_real_one_goes(db):
    await store(db, THU, 5000, 4840, (-20, FILL, "04:59:59"), defenses=[-20] * 8)
    await repair(db)
    assert await day(db, THU) == (5000, 4840, [], [-20] * 8, [])


async def test_an_auto_defense_taken_for_the_next_days_battle(db):
    await store(db, THU, 5000, 4990, (0, GUESS, "09:00:00"), attacks=[25] * 8, defenses=[-30] * 7)
    await store(db, FRI, 4990, 5000, (-30, GUESS, "05:50:00"), attacks=[40])
    await repair(db)
    assert await day(db, THU) == (5000, 4960, [25] * 8, [-30] * 7, [-30])
    assert await day(db, FRI) == (4960, 5000, [40], [], [])


async def test_the_two_battles_of_a_count_that_was_late_go(db):
    await store(db, WED, 5000, 4900, defenses=[-20, -20, -10, -10, -10, -10, -10, -10])
    made_up = [(30, GUESS, "15:22:08"), (-30, GUESS, "15:59:08")]
    fills = [(-17, FILL, "04:59:59")] * 2 + [(-16, FILL, "04:59:59")] * 4
    await store(db, THU, 4930, 4772, *made_up, *fills, defenses=[-30])
    await store(db, FRI, 4772, 4772)
    await repair(db)
    assert await day(db, THU) == (4900, 4772, [], [-30], [-14] * 7)  # -130 / 9


async def test_a_day_begins_where_the_day_before_ended(db):
    await store(db, THU, 5000, 5030, attacks=[30])
    await store(db, FRI, 5070, 5060, attacks=[30])
    await store(db, SUN, 4980, 4990, attacks=[10])
    await store(db, MON, 5031, 5040, attacks=[40])
    await repair(db)
    assert (await day(db, FRI))[:2] == (5030, 5060)
    assert (await day(db, MON))[:2] == (5000, 5040)  # Monday lifts everybody below


async def test_a_day_ends_where_its_battles_lead_and_the_next_began(db):
    await store(db, THU, 4926, 4992, attacks=[25] * 8, defenses=[-20] * 8)
    await store(db, FRI, 4966, 4966)
    await ranking(db, THU, 4992)
    await repair(db)
    assert (await day(db, THU))[:2] == (4926, 4966)
    assert await place(db, THU) == (5, 4966)


async def test_a_day_that_was_right_keeps_its_place_in_the_ranking(db, monkeypatch):
    """Players with the same trophies stand one after the other there. (A later repair evens them out.)"""
    this_one = ONE_TIME_FIXES[: ONE_TIME_FIXES.index("DROP TABLE day_sum_fix") + 1]
    monkeypatch.setattr("clashhero.db.database.ONE_TIME_FIXES", this_one)
    await store(db, THU, 5000, 5190, attacks=[40] * 8, defenses=[-20] * 5 + [-10] * 3)
    await ranking(db, THU, 5190)
    await repair(db)
    assert await place(db, THU) == (3, 5190)


async def test_sundays_auto_defenses_of_a_demoted_player(db):
    await store(db, SAT, 5000, 4840, defenses=[-20] * 8)
    await store(db, SUN, 4840, 4690, defenses=[-30] * 5)
    await store(db, MON, 0, 0)
    await ranking(db, SUN, 4690)
    await repair(db)
    assert await day(db, SUN) == (4840, 4690 - 3 * 23, [], [-30] * 5, [-23] * 3)  # -310 / 13
    assert await place(db, SUN) == (8, 4621)


async def test_days_with_trophies_no_legend_player_can_have_go(db):
    await store(db, SAT, -56, 90, attacks=[40, 40, 40, 26])
    await store(db, SUN, 90, 129, attacks=[39])
    await store(db, MON, 0, 40, attacks=[40], league="ranked")
    await store(db, THU, 5000, None, attacks=[40])
    await ranking(db, SAT, 90)
    await repair(db)
    assert await day(db, SAT) == (None, None, [40, 40, 40, 26], [], [])  # the battles were fought
    assert (await day(db, SUN))[:2] == (None, None)
    assert await place(db, SAT) == (None, None)
    assert (await day(db, MON))[:2] == (0, 40)
    assert (await day(db, THU))[:2] == (5000, None)


async def test_a_promotion_after_a_week_without_a_battle_was_none(db):
    await store(db, SUN, 0, 40, attacks=[40], league="ranked")
    for tag in (TAG, "#OTHER"):
        await db.execute("INSERT INTO legend_promotions (player_tag, legend_day) VALUES (?, ?)", (tag, MON))
    await repair(db)
    assert [r["player_tag"] for r in await db.fetchall("SELECT * FROM legend_promotions")] == [TAG]


async def test_a_monday_begins_with_5000_or_more(db):
    """A first look at a count that was two battles behind: the days before it were worked out from that."""
    await store(db, SUN, 5042, 4989, attacks=[40, 40], defenses=[-33] * 5)
    await store(db, MON, 4989, 4993, attacks=[30] * 8, defenses=[-29, -29, -29, -29, -30, -30, -30, -30])
    await store(db, TUE, 5073, 5073)
    await ranking(db, MON, 4993)
    await repair(db)
    assert (await day(db, SUN))[:2] == (5042, 5069)
    assert (await day(db, MON))[:2] == (5069, 5073)
    assert await place(db, MON) == (4, 5073)


async def test_every_battle_gets_the_total_it_led_to(db):
    fill = (-25, FILL, "04:59:59")
    await store(db, THU, 5000, 4995, fill, attacks=[40, 30], defenses=[-20, -30], total=4711)
    await store(db, SAT, 5000, 5300, attacks=[40], total=4711)  # not the whole day: nothing to go by
    await repair(db)
    rows = await db.fetchall("SELECT * FROM legend_events ORDER BY legend_day, occurred_at")
    # attack 06:00, 07:00, defense 07:30, 08:30, auto defense
    assert [r["trophies_after"] for r in rows] == [5040, 5070, 5050, 5020, 4995, 4711]


async def test_days_that_add_up_or_cant_be_explained_stay(db):
    await store(db, WED, 5000, 5040, attacks=[40], defenses=[], total=5040)  # his first, cut off
    await store(db, THU, 5101, 4981, defenses=[-40] * 3)  # battles were missed: 2 of 5 auto defenses' worth
    await store(db, FRI, 4901, 4931, attacks=[30], defenses=[])
    await store(db, SUN, 4931, 4891, defenses=[-40], total=4891)
    await store(db, MON, 5000, 5000)
    tables = ("legend_events", "legend_days")
    before = [[tuple(r) for r in await db.fetchall(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in tables]
    await repair(db)
    after = [[tuple(r) for r in await db.fetchall(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in tables]
    assert [r[:6] for r in after[0]] == [r[:6] for r in before[0]]
    assert after[1] == before[1]
