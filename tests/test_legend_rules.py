"""Ranked rules: daily/weekly resets, autofilled defenses, defenses that gain below Legend I,
and the 7-hit first day after promotion to Legend I."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from test_collector import FakeHttp, battle, clock, player_obj, setup  # noqa: F401

from clashhero.repos import ranks
from clashhero.repos.legends import day_stats
from clashhero.services.battlelog import assign_trophies, parse_battles
from clashhero.services.collector import crossing_between
from clashhero.utils.ranked import auto_defense_trophies


def at(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def ranked_player(trophies, tier="Legend I"):
    p = player_obj(trophies=trophies, clan=NS(tag="#C", name="Clan"))
    p._raw_data = {"leagueTier": {"name": tier}, "troops": []}
    p.league = NS(name=tier)
    return p


def events(bot):
    return [e for n, e in bot.events if n == "clash_legend_battle"]


def test_crossings():
    assert not crossing_between(at(7, 6), at(7, 23)).day
    c = crossing_between(at(7, 23), at(8, 5, 1))  # Saturday -> Sunday reset
    assert (c.day, c.week, c.prev_day) == (True, False, "2026-11-07")
    c = crossing_between(at(8, 23), at(9, 5, 1))  # Sunday -> Monday: weekly reset
    assert (c.day, c.week, c.prev_day) == (True, True, "2026-11-08")
    assert crossing_between(at(6, 12), at(9, 12)).prev_day is None  # several days: no single day


def test_defenses_gain_below_legend_one():
    b = parse_battles(
        [
            battle("20261107T120000.000Z", kind="ranked"),
            battle("20261107T120100.000Z", attack=False, kind="ranked"),
        ]
    )
    assert assign_trophies(b, 50, defenses_gain=True) == [25, 25]
    assert assign_trophies(b, 50) == [50, 0]  # Legend I: gains only go to attacks


@pytest.mark.parametrize(
    "defenses, each",
    [
        # HeroHassett's Dec 5 (8 defenses) and Dec 6 (6): the game filled Dec 6's 2 at -26 each.
        ([-24, -22, -31, -26, -23, -29, -28, -40, -29, -26, -11, -25, -28, -25], -26),
        # Auto defenses ClashHero measured from the trophy count: truncated, not rounded.
        ([-30, -40, -28, -14, -29, -26, -40, -24, -26, -31, -27, -22, -30, -10, -26], -26),  # -26.87
        ([-31, -28, -40, -31, -40, -29, -29, -25, -29, -40, -32, -13, -40, -28, -40], -31),  # -31.67
        ([-19, -40, -40, -28, -40, -12, -13, -40, -19, -40, -25, -32, -28, -27, -26], -28),  # -28.6
        ([-40, -13, -32, -40, -30, -31, -25, -32, -40, -31, -15, -40, -31, -27, -40], -31),  # -31.13
        ([-25] * 6, -25),
        ([], None),  # nothing to average
    ],
)
def test_an_auto_defense_costs_the_two_day_average(defenses, each):
    """Each defense missing at the daily reset costs the average of that day's and the previous
    day's defenses, truncated toward zero."""
    assert auto_defense_trophies(defenses) == each


async def test_autofill_at_daily_reset(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    # Nov 6: 8 attacks and 5 real defenses (2★ 81% = -26 each)
    log = [battle(f"20261106T{10 + i:02d}0000.000Z", opp=f"#A{i}") for i in range(8)]
    log += [
        battle(f"20261106T{18 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=81)
        for i in range(5)
    ]
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5190)
    await col._poll_player("#A", at(6, 23, 30))
    # Reset at Nov 7 05:00: the game fills the 3 missing defenses with the average (-26 each).
    coc.player = ranked_player(5190 - 78)
    await col._poll_player("#A", at(7, 5, 1))
    rows = await bot.db.fetchall(
        "SELECT trophies FROM legend_events WHERE battle_type = 'autofill' AND legend_day = '2026-11-06'"
    )
    assert [r["trophies"] for r in rows] == [-26, -26, -26]
    stats = await day_stats(bot.db, "#A", "2026-11-06")
    assert (len(stats.defenses), stats.defense) == (8, -26 * 8)
    day = await bot.db.fetchone("SELECT end_trophies FROM legend_days WHERE legend_day = '2026-11-06'")
    assert day["end_trophies"] == 5112
    assert not events(bot)  # no alerts for autofill


async def test_shielded_day_gets_no_autofill(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261105T120000.000Z")]
    coc.player = ranked_player(5100)
    await col._poll_player("#A", at(6, 23))
    await col._poll_player("#A", at(7, 5, 1))  # trophies unchanged across the reset
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE battle_type = 'autofill'") == 0


def week_end_log(*, sunday_attacks=8):
    """A battle log for the week ending at Monday Nov 9's reset: Friday 8 defenses at -40 (3★),
    Saturday 8 at -26 (2★ 81%), Sunday ``sunday_attacks`` attacks at +40 and 6 defenses at -25
    (2★ 79%): Sunday ends 2 defenses short. Newest first, as the API lists it."""
    log = [battle(f"20261106T{6 + i:02d}0000.000Z", attack=False, opp=f"#F{i}") for i in range(8)]
    log += [
        battle(f"20261107T{6 + i:02d}0000.000Z", attack=False, opp=f"#S{i}", stars=2, pct=81)
        for i in range(8)
    ]
    log += [battle(f"20261108T{6 + i:02d}0000.000Z", opp=f"#A{i}") for i in range(sunday_attacks)]
    log += [
        battle(f"20261108T{14 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=79)
        for i in range(6)
    ]
    return list(reversed(log))


async def autofills(bot, day="2026-11-08"):
    rows = await bot.db.fetchall(
        "SELECT trophies FROM legend_events WHERE battle_type = 'autofill' AND legend_day = ? "
        "ORDER BY occurred_at, id",
        (day,),
    )
    return [r["trophies"] for r in rows]


async def _end(bot, day):
    row = await bot.db.fetchone("SELECT end_trophies FROM legend_days WHERE legend_day = ?", (day,))
    return row["end_trophies"] if row else None


async def test_weekly_reset_is_not_a_battle(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = week_end_log()
    coc.player = ranked_player(4980)
    await col._poll_player("#A", at(8, 23, 59))
    # Monday 05:00: autofill and then the floor back up to 5000. The floor hides the fill's amount,
    # so it's the game's: Saturday's and Sunday's 14 defenses average -25.57, so -25 each (the
    # season's average, -30.8 with Friday's, would say -31).
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(9, 5, 1))
    assert await autofills(bot) == [-25, -25]
    assert await _end(bot, "2026-11-08") == 4930  # Sunday's end, before the floor
    assert await _start(bot, "2026-11-09") == 5000
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE legend_day = '2026-11-09'") == 0
    assert not events(bot)


async def test_late_weekly_floor_keeps_the_days_auto_defenses(setup):  # noqa: F811
    """HeroHassett's Dec 6: the API showed Monday's reset (the fill, then the floor) only after
    the reset poll, which hadn't read the battle log (it had just been read). The drop isn't a
    battle, but Sunday still lost its auto defenses before the floor lifted it to 5000."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = week_end_log()
    coc.player = ranked_player(5030)
    await col._poll_player("#A", at(9, 4, 55))  # Sunday's legend day, just before the reset
    await col._poll_player("#A", at(9, 5, 1))  # the reset: the API still shows Sunday's count
    coc.player = ranked_player(5000)  # 5030 - 2 x 25 = 4980, lifted to 5000
    await col._poll_player("#A", at(9, 5, 15))  # fill and floor show up: carried while we wait
    await col._poll_player("#A", at(9, 5, 46))  # no battle ever appears
    assert await autofills(bot) == [-25, -25]
    assert await _end(bot, "2026-11-08") == 4980  # EOD: before the floor
    assert await _start(bot, "2026-11-09") == 5000  # BOD: after it
    inferred = "SELECT COUNT(*) FROM legend_events WHERE battle_time IS NULL AND battle_type IS NULL"
    assert await bot.db.fetchval(inferred) == 0
    assert not events(bot)


async def test_weekly_reset_above_the_floor_takes_the_exact_fill(setup):  # noqa: F811
    """A player still over 5000 after the fill isn't lifted by the floor, so the count shows the
    fill's exact cost, which wins over the formula."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = week_end_log()
    coc.player = ranked_player(5200)
    await col._poll_player("#A", at(8, 23, 59))
    coc.player = ranked_player(5200 - 53)
    await col._poll_player("#A", at(9, 5, 1))
    assert await autofills(bot) == [-27, -26]
    assert await _end(bot, "2026-11-08") == 5147
    assert await _start(bot, "2026-11-09") == 5147


async def test_late_season_reset_keeps_the_days_auto_defenses(setup):  # noqa: F811
    """The season reset (Monday Nov 30) sets everyone to 5000. The day before still ends with its
    auto defenses, before the reset; the new season begins at 5000."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = [
        battle(f"20261128T{6 + i:02d}0000.000Z", attack=False, opp=f"#S{i}", stars=2, pct=81)
        for i in range(8)
    ]
    log += [battle(f"20261129T{6 + i:02d}0000.000Z", opp=f"#A{i}") for i in range(8)]
    log += [
        battle(f"20261129T{14 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=81)
        for i in range(5)
    ]  # 3 short; 13 defenses at -26
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5400)
    await col._poll_player("#A", at(30, 4, 55))
    await col._poll_player("#A", at(30, 5, 1))
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(30, 5, 15))
    await col._poll_player("#A", at(30, 5, 46))
    assert await autofills(bot, "2026-11-29") == [-26, -26, -26]
    assert await _end(bot, "2026-11-29") == 5400 - 78
    assert await _start(bot, "2026-11-30") == 5000


async def test_the_days_ranking_follows_its_auto_defenses(setup):  # noqa: F811
    """ClashHero's own ranking reads trophies before the reset, so it misses the day's auto
    defenses: once they're recorded, the player's entry takes the day's end and its place."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = week_end_log()
    coc.player = ranked_player(5030)
    await col._poll_player("#A", at(9, 4, 40))
    ranked = [("#X", 1, 5100), ("#A", 2, 5030), ("#Y", 3, 5010), ("#Z", 4, 4990), ("#W", 5, 4970)]
    await ranks.store_full_ranking(bot.db, "2026-11-08", ranked)
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(9, 5, 1))
    assert await ranks.eod_trophies(bot.db, "#A", "2026-11-08") == 4980
    assert await ranks.eod_rank(bot.db, "#A", "2026-11-08") == 4  # behind #Y and #Z now
    assert await ranks.eod_rank(bot.db, "#Z", "2026-11-08") == 4  # the others keep theirs


async def test_the_days_ranking_follows_its_last_battles(setup):  # noqa: F811
    """The ranking reads #A at 04:45 but is stored at 04:54. The attacks in between are known by then,
    so the first read after the reset brings no new battle: the entry takes the day's end all the same."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = [
        battle(f"20261107T{8 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=81)
        for i in range(8)
    ]  # -26 each
    attacks = [battle(f"20261108T04{minute}00.000Z", opp=f"#A{minute}") for minute in (47, 50)]
    for now, fought in ((at(7, 18), 0), (at(8, 4, 44), 0), (at(8, 4, 48), 1), (at(8, 4, 51), 2)):
        coc.http.items = log + attacks[:fought]
        coc.player = ranked_player(4892 + 40 * fought)
        await col._poll_player("#A", now)
    ranked = [("#X", 1, 5040), ("#Y", 2, 4950), ("#A", 3, 4892), ("#Z", 4, 4800)]
    await ranks.store_full_ranking(bot.db, "2026-11-07", ranked)
    for now in (at(8, 4, 55), at(8, 5, 1), at(8, 5, 12), at(8, 5, 45)):
        await col._poll_player("#A", now)
    assert await _end(bot, "2026-11-07") == 4972
    assert await ranks.eod_trophies(bot.db, "#A", "2026-11-07") == 4972
    assert await ranks.eod_rank(bot.db, "#A", "2026-11-07") == 2


async def test_a_day_nobody_follows_to_its_end_ends_as_ranked(setup, clock, monkeypatch):  # noqa: F811
    """#A leaves the clans at 14:00 with 5100, and nobody reads them any more. The ranking does, just
    before the reset. #B is read all along: their own count is newer than the ranking's."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    alice, bob = ranked_player(5100), ranked_player(4900)
    bob.tag = "#B"
    coc.players = {"#A": alice, "#B": bob}
    await col._poll_player("#A", at(7, 14))
    await col._poll_player("#B", at(8, 4, 43))

    async def ranking(now):
        bob.trophies = 4940
        await col._poll_player("#B", at(8, 4, 50))
        return [("#X", 1, 5050), ("#A", 2, 5030), ("#B", 3, 4900)]

    monkeypatch.setattr(col, "build_legend_ranking", ranking)
    clock.now = at(8, 4, 44)
    await col._rank_legend_one()
    ends = await bot.db.fetchall("SELECT player_tag, end_trophies FROM legend_days ORDER BY player_tag")
    assert [tuple(r) for r in ends] == [("#A", 5030), ("#B", 4940)]
    assert await ranks.eod_trophies(bot.db, "#A", "2026-11-07") == 5030
    assert await ranks.eod_rank(bot.db, "#A", "2026-11-07") == 2


async def test_season_reset_without_battle_log_is_not_inferred(setup):  # noqa: F811
    bot, coc, col = setup  # no battle log available (inference path)
    coc.player = ranked_player(5300)
    await col._poll_player("#A", at(8, 23))
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(9, 5, 1))
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events") == 0


async def test_lower_tier_battles_score_by_rule(setup):  # noqa: F811
    """Below Legend I battles are scored by stars and destruction (attacker: the stepped curve;
    defender: what's left of 40), and trophy changes are never carried, inferred or autofilled."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261106T120000.000Z", attack=False, opp="#D", kind="ranked")]
    coc.player = ranked_player(1003, "Electro League 32")
    await col._poll_player("#A", at(6, 23))
    coc.http.items = [
        battle("20261107T060000.000Z", opp="#E", kind="ranked", stars=2, pct=81),  # +26
        battle("20261107T061000.000Z", attack=False, opp="#F", kind="ranked", stars=1, pct=60),  # +29
        battle("20261107T062000.000Z", opp="#G", kind="ranked", stars=0, pct=18),  # +1
        *coc.http.items,
    ]
    coc.player = ranked_player(1030, "Electro League 32")  # behind: the battles brought 56
    await col._poll_player("#A", at(7, 6, 30))
    rows = await bot.db.fetchall(
        "SELECT opponent_tag, trophies, battle_type FROM legend_events ORDER BY occurred_at"
    )
    assert [(r["opponent_tag"], r["trophies"]) for r in rows] == [
        ("#D", 0),
        ("#E", 26),
        ("#F", 29),
        ("#G", 1),
    ]
    assert all(r["battle_type"] == "ranked" for r in rows)  # no autofill or inferred rows


async def test_first_legend_one_day_has_seven_hits(setup):  # noqa: F811
    bot, coc, col = setup
    coc.player = ranked_player(4950, "Legend II")
    await col._poll_player("#A", at(8, 23))
    coc.player = ranked_player(5000, "Legend I")  # promoted at Monday's reset
    await col._poll_player("#A", at(9, 5, 2))
    assert (await day_stats(bot.db, "#A", "2026-11-09")).cap == 7
    assert (await day_stats(bot.db, "#A", "2026-11-10")).cap == 8


async def test_rounding_difference_goes_to_the_battle(setup):  # noqa: F811
    """The API rounds destruction down (95.6% shows as 95), so a 2-star 95% defense can cost 31,
    not the rule's 30: the battle takes the extra trophy; no phantom 1-trophy battle."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261107T100000.000Z", opp="#OLD")]
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(7, 11))
    coc.http.items = [
        battle("20261107T120000.000Z", attack=False, opp="#D", stars=2, pct=95)
    ] + coc.http.items
    coc.player = ranked_player(5000 - 31)
    await col._poll_player("#A", at(7, 12, 5))
    rows = await bot.db.fetchall("SELECT opponent_tag, trophies FROM legend_events WHERE kind = 'defense'")
    assert [(r["opponent_tag"], r["trophies"]) for r in rows] == [("#D", -31)]
    await col._poll_player("#A", at(7, 13))  # nothing left over to carry or infer later
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE battle_time IS NULL") == 0


async def test_auto_defense_seen_after_the_reset(setup):  # noqa: F811
    """The game fills a missing defense at the 05:00 reset, but the API's trophy count can show it
    a while later: it's still that day's auto defense, not a new defense on the next day."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = [battle(f"20261107T{6 + i:02d}0000.000Z", opp=f"#A{i}") for i in range(8)]
    log += [
        battle(f"20261107T{14 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=81)
        for i in range(7)
    ]  # 7 real defenses: one short
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(4990)
    await col._poll_player("#A", at(7, 23, 30))
    await col._poll_player("#A", at(8, 5, 1))  # reset: no change visible yet
    coc.player = ranked_player(4961)
    await col._poll_player("#A", at(8, 5, 15))  # the drop shows up: carried while we wait
    await col._poll_player("#A", at(8, 5, 46))  # no battle ever appears
    auto = await bot.db.fetchall(
        "SELECT legend_day, trophies FROM legend_events WHERE battle_type = 'autofill'"
    )
    assert [(r["legend_day"], r["trophies"]) for r in auto] == [("2026-11-07", -29)]
    assert not (await day_stats(bot.db, "#A", "2026-11-08")).defenses
    assert len((await day_stats(bot.db, "#A", "2026-11-07")).defenses) == 8


async def test_late_drop_on_a_full_day_is_inferred(setup):  # noqa: F811
    """After a day with all 8 defenses, a drop after the reset is a real (unseen) defense today."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = [
        battle(f"20261107T{10 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=81)
        for i in range(8)
    ]
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(4990)
    await col._poll_player("#A", at(7, 23, 30))
    await col._poll_player("#A", at(8, 5, 1))
    coc.player = ranked_player(4961)
    await col._poll_player("#A", at(8, 5, 15))
    await col._poll_player("#A", at(8, 5, 46))
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE battle_type = 'autofill'") == 0
    assert (await day_stats(bot.db, "#A", "2026-11-08")).defenses == [-29]


async def _start(bot, day):
    row = await bot.db.fetchone("SELECT start_trophies FROM legend_days WHERE legend_day = ?", (day,))
    return row["start_trophies"] if row else None


async def test_late_auto_defense_also_fixes_todays_start(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = [
        battle(f"20261107T{6 + i:02d}0000.000Z", attack=False, opp=f"#D{i}", stars=2, pct=81)
        for i in range(7)
    ]
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(4990)
    await col._poll_player("#A", at(7, 23, 30))
    await col._poll_player("#A", at(8, 5, 1))  # today's row starts at 4990: the fill isn't visible yet
    coc.player = ranked_player(4961)
    await col._poll_player("#A", at(8, 5, 15))
    await col._poll_player("#A", at(8, 5, 46))
    assert await _start(bot, "2026-11-08") == 4961  # BOD: after yesterday's auto defense


async def test_late_weekly_floor_is_not_a_battle(setup):  # noqa: F811
    """Monday's reset lifts players under 5000 to 5000; if the API shows it late, today began at
    5000 and nothing is recorded as a battle."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261108T120000.000Z")]
    coc.player = ranked_player(4980)
    await col._poll_player("#A", at(8, 23, 30))
    await col._poll_player("#A", at(9, 5, 1))  # Monday reset: still 4980 in the API
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(9, 5, 15))
    await col._poll_player("#A", at(9, 5, 46))
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE battle_time IS NULL") == 0
    assert await _start(bot, "2026-11-09") == 5000


async def test_promotion_day_begins_in_legend_one(setup):  # noqa: F811
    bot, coc, col = setup
    coc.player = ranked_player(1003, "Legend II")  # lower tiers report a tournament count
    await col._poll_player("#A", at(8, 23))
    await col._poll_player("#A", at(9, 5, 1))  # Monday: still Legend II in the API
    coc.player = ranked_player(5000, "Legend I")  # promoted
    await col._poll_player("#A", at(9, 5, 20))
    assert await _start(bot, "2026-11-09") == 5000


# A defense that reaches the battle log after a newer attack (the game's log can lag for defenses).
FIRST = battle("20261107T060000.000Z", opp="#A1")  # 3★ +40
ATTACK = battle("20261107T063300.000Z", opp="#A2", stars=2, pct=97)  # +31
LATE = battle("20261107T063200.000Z", attack=False, opp="#D", stars=1, pct=88)  # -14


async def _late_defense_setup(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [FIRST]
    coc.player = ranked_player(5040)
    await col._poll_player("#A", at(7, 6, 1))  # first look: backfill
    coc.http.items = [ATTACK, FIRST]  # the defense already moved the count, but isn't listed yet
    coc.player = ranked_player(5040 + 31 - 14)
    await col._poll_player("#A", at(7, 6, 35))
    return bot, coc, col


async def stored(bot):
    rows = await bot.db.fetchall("SELECT opponent_tag, trophies FROM legend_events ORDER BY occurred_at, id")
    return [(r["opponent_tag"], r["trophies"]) for r in rows]


async def test_late_defense_explains_the_carried_change(setup):  # noqa: F811
    bot, coc, col = await _late_defense_setup(setup)
    coc.http.items = [ATTACK, LATE, FIRST]
    await col._poll_player("#A", at(7, 6, 45))
    await col._poll_player("#A", at(7, 7, 30))  # well past the timeout: nothing left to infer
    assert await stored(bot) == [("#A1", 40), ("#D", -14), ("#A2", 31)]
    start = await bot.db.fetchval("SELECT start_trophies FROM legend_days WHERE legend_day = '2026-11-07'")
    assert start == 5000  # the count minus the day's battles


async def test_late_defense_replaces_the_guess(setup):  # noqa: F811
    bot, coc, col = await _late_defense_setup(setup)
    await col._poll_player("#A", at(7, 7, 10))  # 30+ minutes on: the change is recorded as a guess
    assert await stored(bot) == [("#A1", 40), ("#A2", 31), (None, -14)]
    coc.http.items = [ATTACK, LATE, FIRST]
    await col._poll_player("#A", at(7, 7, 25))
    await col._poll_player("#A", at(7, 8, 30))
    assert await stored(bot) == [("#A1", 40), ("#D", -14), ("#A2", 31)]  # counted once


# ------------------------------------------------------------------ the first read after a missed reset


def _hits(day, first_hour, n, *, attack, opp, stars=3, pct=100):
    """``n`` battles an hour apart, from ``first_hour`` UTC on November ``day``."""
    return [
        battle(
            f"202611{day:02d}T{first_hour + i:02d}0000.000Z",
            attack=attack,
            opp=f"#{opp}{i}",
            stars=stars,
            pct=pct,
        )
        for i in range(n)
    ]


async def _day(bot, day):
    stats = await day_stats(bot.db, "#A", day)
    return (len(stats.attacks), stats.offense, len(stats.defenses), stats.defense)


async def test_one_read_across_the_reset_covers_both_days(setup):  # noqa: F811
    """Not read for 12 hours around the reset, then +496 trophies at once. That's more than one day
    can bring, but not two: every battle is in the log and nothing was filled."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = _hits(6, 11, 5, attack=False, opp="D")  # 5 defenses at -40
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5047)
    await col._poll_player("#A", at(6, 17, 30))
    log += _hits(6, 18, 4, attack=True, opp="A") + _hits(6, 22, 2, attack=False, opp="E")
    log += _hits(7, 0, 4, attack=True, opp="B") + _hits(7, 4, 1, attack=False, opp="F")  # until 05:00
    log += [battle(f"20261107T05{5 * i:02d}00.000Z", opp=f"#G{i}") for i in range(1, 9)]  # the new day
    log += [battle("20261107T055000.000Z", attack=False, opp="#H0", stars=2, pct=75)]
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5047 + 320 - 120 + 320 - 24)
    await col._poll_player("#A", at(7, 5, 55))
    assert await autofills(bot, "2026-11-06") == []
    assert await _day(bot, "2026-11-06") == (8, 320, 8, -320)
    assert await _day(bot, "2026-11-07") == (8, 320, 1, -24)
    assert await _end(bot, "2026-11-06") == await _start(bot, "2026-11-07") == 5247


async def test_auto_defenses_count_the_real_ones_read_with_them(setup):  # noqa: F811
    """The day's last defenses and its auto defense first show in one read: 1 was filled, not 7."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = _hits(6, 10, 1, attack=False, opp="D")
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5335)
    await col._poll_player("#A", at(6, 12, 30))
    log += _hits(6, 14, 6, attack=False, opp="E")
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5335 - 240 - 35)
    await col._poll_player("#A", at(7, 5, 1))
    assert await autofills(bot, "2026-11-06") == [-35]
    assert await _day(bot, "2026-11-06") == (0, 0, 8, -315)
    assert await _end(bot, "2026-11-06") == await _start(bot, "2026-11-07") == 5060
    last = "SELECT trophies_after FROM legend_events WHERE battle_type = 'legend' ORDER BY occurred_at DESC"
    assert await bot.db.fetchval(last) == 5095  # before the fill, not after it


async def test_a_full_day_read_at_mondays_reset_gets_no_auto_defense(setup):  # noqa: F811
    """The day's 8th defense is read together with the weekly floor: nothing was filled, and Sunday
    ends where its battles left it, not at the floor's 5000."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = _hits(8, 10, 7, attack=False, opp="D", stars=2, pct=81)
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(4971)
    await col._poll_player("#A", at(8, 20))
    log += _hits(9, 3, 1, attack=False, opp="E", stars=2, pct=70)  # -22, still Sunday's legend day
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(9, 5, 1))
    assert await autofills(bot) == []
    assert await _end(bot, "2026-11-08") == 4949 and await _start(bot, "2026-11-09") == 5000


async def test_the_weekly_floor_is_seen_through_the_new_days_battles(setup):  # noqa: F811
    """Not read until after Monday's first attack: the count is 5040, but the floor still hid the
    fill, so Sunday's auto defenses cost the game's formula."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = list(reversed(week_end_log()))
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(4980)
    await col._poll_player("#A", at(8, 23, 59))
    coc.http.items = [battle("20261109T051000.000Z", opp="#M"), *reversed(log)]
    coc.player = ranked_player(5040)
    await col._poll_player("#A", at(9, 5, 30))
    assert await autofills(bot) == [-25, -25]
    assert await _end(bot, "2026-11-08") == 4930 and await _start(bot, "2026-11-09") == 5000


async def test_an_auto_defense_never_costs_more_than_a_battle(setup):  # noqa: F811
    """A loss too big for the defenses left to fill isn't auto defenses."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = list(reversed(_hits(6, 10, 7, attack=False, opp="D")))
    coc.player = ranked_player(5300)
    await col._poll_player("#A", at(6, 20))
    coc.player = ranked_player(5300 - 150)
    await col._poll_player("#A", at(7, 5, 1))
    assert await autofills(bot, "2026-11-06") == []


async def test_a_promotions_jump_leaves_its_battles_alone(setup):  # noqa: F811
    """The new league shows after the reset, in the same read as the first attack there: the count
    can't be compared with the lower tier's, so the attack isn't a loss to explain."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261107T120000.000Z", opp="#X", kind="ranked")]
    coc.player = ranked_player(400, "Legend II")
    await col._poll_player("#A", at(9, 5, 5))
    coc.http.items = [battle("20261109T051000.000Z", opp="#Y"), *coc.http.items]
    coc.player = ranked_player(5040)
    await col._poll_player("#A", at(9, 5, 15))
    await col._poll_player("#A", at(9, 5, 50))
    rows = await bot.db.fetchall("SELECT trophies FROM legend_events WHERE battle_time IS NULL")
    assert [r["trophies"] for r in rows] == []


async def test_an_unreadable_change_is_never_auto_defenses(setup):  # noqa: F811
    """The season reset, read with a new battle the log doesn't show yet: the count can't be told
    apart, so the day before gets nothing made up from its own last attack."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = _hits(8, 6, 6, attack=False, opp="D")
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5900)
    await col._poll_player("#A", at(8, 20))
    log += _hits(9, 3, 1, attack=True, opp="A")
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5040)
    await col._poll_player("#A", at(9, 5, 20))
    assert await autofills(bot) == []


# ------------------------------------------------------------------ guesses stay within the day's limit


async def test_a_guess_goes_once_the_day_has_all_its_battles(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    log = _hits(7, 5, 7, attack=False, opp="D")
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(7, 12, 30))
    coc.player = ranked_player(4970)  # a drop no battle explains
    await col._poll_player("#A", at(7, 13, 0))
    await col._poll_player("#A", at(7, 13, 31))
    assert await _day(bot, "2026-11-07") == (0, 0, 8, -310)  # guessed
    log += _hits(7, 15, 1, attack=False, opp="E")
    coc.http.items = list(reversed(log))
    coc.player = ranked_player(4930)
    await col._poll_player("#A", at(7, 15, 10))
    assert await _day(bot, "2026-11-07") == (0, 0, 8, -320)  # the 8th real one: no 9th


async def test_no_guess_on_a_full_day(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = list(reversed(_hits(7, 5, 8, attack=False, opp="D")))
    coc.player = ranked_player(5000)
    await col._poll_player("#A", at(7, 13, 30))
    coc.player = ranked_player(4970)
    await col._poll_player("#A", at(7, 14, 0))
    await col._poll_player("#A", at(7, 14, 31))
    assert await _day(bot, "2026-11-07") == (0, 0, 8, -320)
    assert not events(bot)
