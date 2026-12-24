"""The one-time repair of legend days stored with more battles, or bigger auto defenses, than a day
can have."""

from clashhero.db.database import ONE_TIME_FIXES
from clashhero.repos import ranks
from clashhero.repos.legends import day_stats

FIX_START = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "legend_day_fix" in sql)
THU, FRI, SUN, MON = "2026-12-10", "2026-12-11", "2026-12-13", "2026-12-14"


async def store(db, tag, day, start, end, attacks=(), defenses=(), fills=(), guesses=()):
    """A stored legend day; ``guesses`` are battles made up from a trophy change."""
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, 's', ?, ?)",
        (tag, day, start, end),
    )
    rows = [("attack", t, "legend") for t in attacks] + [("defense", t, "legend") for t in defenses]
    rows += [("attack" if t > 0 else "defense", t, None) for t in guesses]
    rows += [("defense", t, "autofill") for t in fills]
    for i, (kind, trophies, battle_type) in enumerate(rows):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES (?, ?, 's', ?, ?, 0, ?, ?)",
            (tag, day, kind, trophies, f"{day}T{6 + i // 60:02d}:{i % 60:02d}:00+00:00", battle_type),
        )


async def next_day(db, tag, day, start):
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies) VALUES (?, ?, 's', ?)",
        (tag, day, start),
    )


async def repair(db):
    await db.execute(f"PRAGMA user_version = {FIX_START}")
    await db._run_one_time_fixes()


async def day(db, tag, legend_day):
    stats = await day_stats(db, tag, legend_day)
    end = await db.fetchval(
        "SELECT end_trophies FROM legend_days WHERE player_tag = ? AND legend_day = ?", (tag, legend_day)
    )
    return (sum(stats.attacks), len(stats.defenses), sum(stats.defenses), end)


async def test_made_up_auto_defenses_go(db):
    real = [-40, -40, -40, -40, -40, -26, -26, -26]  # all 8
    await store(db, "#A", THU, 5216, 4616, [32] * 8, real, [-144, -144, -143])
    await next_day(db, "#A", FRI, 5194)
    ranking = [("#X", 1, 5200), ("#Y", 2, 5100), ("#Z", 3, 4700), ("#A", 4, 4616)]
    await ranks.store_full_ranking(db, THU, ranking)
    await repair(db)
    assert await day(db, "#A", THU) == (256, 8, -278, 5194)
    assert await ranks.eod_trophies(db, "#A", THU) == 5194
    assert await ranks.eod_rank(db, "#A", THU) == 2


async def test_one_auto_defense_split_over_too_many(db):
    await store(db, "#A", THU, 5100, 5300, [], [-40] * 7, [-5] * 7)
    await next_day(db, "#A", FRI, 4785)
    await store(db, "#B", THU, 5100, 5000, [], [-40] * 6, [-10, -10, -11])  # two missing, not three
    await repair(db)
    assert await day(db, "#A", THU) == (0, 8, -315, 4785)
    rows = (
        "SELECT trophies, trophies_after FROM legend_events WHERE battle_type = 'autofill' AND player_tag = ?"
    )
    assert [tuple(r) for r in await db.fetchall(rows, ("#A",))] == [(-35, 4785)]
    assert [tuple(r) for r in await db.fetchall(rows, ("#B",))] == [(-16, 4844), (-15, 4829)]


async def test_a_right_auto_defense_with_a_wrong_day_end(db):
    await store(db, "#A", THU, 5111, 5111, [], [-20] * 7, [-31])
    await next_day(db, "#A", FRI, 4940)
    await repair(db)
    assert await day(db, "#A", THU) == (0, 8, -171, 4940)


async def test_the_weekly_floor_does_not_count_as_the_days_end(db):
    await store(db, "#A", SUN, 4975, 4944, [], [-20] * 8, [-27])
    await next_day(db, "#A", MON, 5000)
    await repair(db)
    assert await day(db, "#A", SUN) == (0, 8, -160, 4815)


async def test_guesses_go_from_full_days_only(db):
    await store(db, "#A", THU, 5000, 5000, [40] * 8, [-40] * 8, guesses=[-37, -37, 74])
    await store(db, "#B", THU, 5000, 4960, [40] * 3, [-40] * 3, guesses=[-40])
    await repair(db)
    assert await day(db, "#A", THU) == (320, 8, -320, 5000)
    assert await day(db, "#B", THU) == (120, 4, -160, 4960)


async def test_a_promotion_day_has_seven(db):
    await store(db, "#A", MON, 5000, 4700, [], [-40] * 7, [-20])
    await db.execute("INSERT INTO legend_promotions (player_tag, legend_day) VALUES ('#A', ?)", (MON,))
    await repair(db)
    assert await day(db, "#A", MON) == (0, 7, -280, 4720)


async def test_sound_days_stay_as_they_are(db):
    await store(db, "#A", THU, 5000, 4830, [], [-20] * 5, [-24, -23, -23])
    await next_day(db, "#A", FRI, 4830)
    await store(db, "#B", THU, 5000, 4950, [], [-20] * 7, [-20])  # its battles don't add up to
    await next_day(db, "#B", FRI, 4950)  # the next day's start: the recorded end does, so it stands
    rows = "SELECT id, legend_day, kind, trophies, battle_type, occurred_at FROM legend_events ORDER BY id"
    before = [tuple(r) for r in await db.fetchall(rows)]
    await repair(db)
    assert [tuple(r) for r in await db.fetchall(rows)][:8] == before[:8]
    assert await day(db, "#A", THU) == (0, 8, -170, 4830)
    assert await day(db, "#B", THU) == (0, 8, -160, 4950)
