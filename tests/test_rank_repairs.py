"""The one-time repairs of ClashHero's stored nightly Legend I rankings."""

from datetime import UTC, datetime

from clashhero.db.database import ONE_TIME_FIXES
from clashhero.repos import ranks

START = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "idle_rank_fix" in sql)
TIES = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "AS first" in sql)
NOW = datetime(2026, 12, 11, 4, 30, tzinfo=UTC)
WED, THU, FRI, SAT = "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12"


async def repair(db):
    await db.execute(f"PRAGMA user_version = {START}")
    await db._run_one_time_fixes()


async def store_night(db, legend_day, **trophies):
    """A night's ranking as it was stored before idle accounts were left out."""
    ranked = ranks.rank_by_trophies((f"#{tag}", t) for tag, t in trophies.items())
    await db.executemany(
        "INSERT INTO legend_day_full_ranks (legend_day, player_tag, rank, trophies) VALUES (?, ?, ?, ?)",
        [(legend_day, *r) for r in ranked],
    )


async def night(db, legend_day) -> dict[str, tuple[int, int]]:
    rows = await db.fetchall(
        "SELECT player_tag, rank, trophies FROM legend_day_full_ranks WHERE legend_day = ?", (legend_day,)
    )
    return {r["player_tag"][1:]: (r["rank"], r["trophies"]) for r in rows}


async def follow(db, tag, legend_day, start, end, *battles, at="12:00", battle_type="legend"):
    """A day ClashHero followed: its start, its end and its battles' trophies."""
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, '2026-11-30', ?, ?)",
        (f"#{tag}", legend_day, start, end),
    )
    for t in battles:
        kind = "attack" if t > 0 else "defense"
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES (?, ?, '2026-11-30', ?, ?, 0, ?, ?)",
            (f"#{tag}", legend_day, kind, t, f"{legend_day}T{at}:00+00:00", battle_type),
        )


async def day_end(db, tag, legend_day):
    return await db.fetchval(
        "SELECT end_trophies FROM legend_days WHERE player_tag = ? AND legend_day = ?",
        (f"#{tag}", legend_day),
    )


async def test_accounts_that_havent_played_lose_their_rank(db):
    await store_night(db, "2026-11-29", A=5100, NEW=5200, B=4990)  # the season before
    await store_night(db, WED, A=5100, IDLE=5000, IDLE2=5000, BACK=5080, NEW=5000, B=4990, C=4900)
    await store_night(db, THU, A=5100, IDLE=5000, IDLE2=5000, BACK=5000, NEW=5100, B=4990, C=4990)
    await store_night(db, FRI, A=5100, IDLE=5000, IDLE2=4980, BACK=5000, NEW=5000, B=4990, C=4990)
    await repair(db)
    assert await night(db, "2026-11-29") == {"NEW": (1, 5200), "A": (2, 5100), "B": (3, 4990)}
    idle = (0, 5000)
    assert await night(db, WED) == {
        "A": (1, 5100), "BACK": (2, 5080), "IDLE": idle, "IDLE2": idle, "NEW": idle, "B": (3, 4990),
        "C": (4, 4900),
    }  # fmt: skip
    assert await night(db, THU) == {
        "A": (1, 5100), "NEW": (1, 5100), "IDLE": idle, "IDLE2": idle, "BACK": (3, 5000), "B": (4, 4990),
        "C": (4, 4990),
    }  # fmt: skip
    assert await night(db, FRI) == {
        "A": (1, 5100), "IDLE": idle, "BACK": (2, 5000), "NEW": (2, 5000), "B": (4, 4990), "C": (4, 4990),
        "IDLE2": (6, 4980),
    }  # fmt: skip


async def test_a_followed_player_who_fought_keeps_the_rank_at_5000(db):
    await follow(db, "ME", WED, 5000, 5000, 40, -40)
    await store_night(db, WED, A=5100, ME=5000, IDLE=5000, B=4990)
    await repair(db)
    assert await night(db, WED) == {"A": (1, 5100), "ME": (2, 5000), "IDLE": (0, 5000), "B": (3, 4990)}


async def test_a_weekly_leagues_battles_dont_keep_the_rank_at_5000(db):
    """UP came to Legend League I on Monday and hasn't fought there yet."""
    await follow(db, "UP", SAT, 0, 40, 40, battle_type="ranked")
    await store_night(db, "2026-12-14", A=5100, UP=5000, B=4990)
    await repair(db)
    assert await night(db, "2026-12-14") == {"A": (1, 5100), "UP": (0, 5000), "B": (2, 4990)}


async def test_repairing_twice_changes_nothing_more(db):
    await follow(db, "ME", WED, 5000, 4960, -40)
    await store_night(db, WED, A=5100, IDLE=5000, B=4990, ME=4960)
    await follow(db, "LEFT", WED, 5000, 5040, 40)
    await repair(db)
    repaired = await night(db, WED)
    assert repaired == {"A": (1, 5100), "IDLE": (0, 5000), "B": (2, 4990), "ME": (3, 4960)}
    await repair(db)
    assert await night(db, WED) == repaired


async def test_a_rank_from_before_the_last_battles_follows_the_days_end(db):
    """The ranking read ME at 4892; two attacks came before the reset, and the next day began there."""
    await store_night(db, WED, A=5100, IDLE=5000, B=4950, ME=4892, C=4800)
    await follow(db, "ME", WED, 5100, 4972, *[-26] * 8, 40, 40)
    await follow(db, "ME", THU, 4972, 4980, 8)
    await repair(db)
    assert (await night(db, WED))["ME"] == (2, 4972)
    assert (await night(db, WED))["B"] == (3, 4950)  # behind them now, and without the idle one


async def test_a_day_that_ended_under_the_weekly_floor_counts_as_certain_too(db):
    sun, mon = "2026-12-13", "2026-12-14"
    await store_night(db, sun, A=5100, B=4990, C=4970, ME=4940)
    await follow(db, "ME", sun, 4900, 4980, 40, 40)
    await follow(db, "ME", mon, 5000, 5000)
    await repair(db)
    assert (await night(db, sun))["ME"] == (3, 4980)


async def test_an_end_the_next_day_doesnt_confirm_leaves_the_rank_alone(db):
    await store_night(db, WED, A=5100, ME=5030, B=5010)
    await follow(db, "ME", WED, 5000, 5040, 40)
    await follow(db, "ME", THU, 5030, 5070, 40)  # began at the ranking's number
    await store_night(db, FRI, A=5100, ME=5060, B=5010)
    await follow(db, "ME", FRI, 5000, 5020, 40)  # its battles lead elsewhere
    await follow(db, "ME", SAT, 5020, 5020)
    await repair(db)
    assert (await night(db, WED))["ME"] == (2, 5030)
    assert (await night(db, FRI))["ME"] == (2, 5060)


async def test_the_last_day_of_a_player_who_left_ends_as_ranked(db):
    """LEFT's last count is from the afternoon; the ranking read them just before the reset. STAYED is
    still followed the day after, so its end is known better."""
    await store_night(db, WED, LEFT=5231, STAYED=5100)
    await follow(db, "LEFT", WED, 5249, 5491, *[40] * 6, 2)
    await follow(db, "STAYED", WED, 5100, 5140, 40)
    await follow(db, "STAYED", THU, 5140, 5140)
    await repair(db)
    assert await day_end(db, "LEFT", WED) == 5231
    assert (await night(db, WED))["LEFT"] == (1, 5231)
    assert await day_end(db, "STAYED", WED) == 5140


async def test_a_restart_right_after_the_reset_isnt_leaving(db):
    """Nobody has a next day yet then. ME was read until the reset, so the recorded end is the newer
    number; LEFT wasn't."""
    await store_night(db, FRI, ME=4900, LEFT=5030)
    for tag, start, end, last_read in (
        ("ME", 4900, 4940, f"{SAT}T04:58"),
        ("LEFT", 5060, 5100, f"{FRI}T14:00"),
    ):
        await follow(db, tag, FRI, start, end, 40)
        await db.save_snapshot(f"player:#{tag}", {}, f"{last_read}:07.123456+00:00")
    await repair(db)
    assert (await day_end(db, "ME", FRI), await day_end(db, "LEFT", FRI)) == (4940, 5030)


async def test_the_two_nights_read_at_the_wrong_time_go(db):
    """December 1 and 2 were read in the morning. They still tell who had played by then."""
    for day in ("2026-11-30", "2026-12-01", "2026-12-02"):
        await store_night(db, day, A=5300, PLAYED=5050, IDLE=5000)
    await store_night(db, "2026-12-03", A=5300, PLAYED=5000, IDLE=5000, B=4990)
    await repair(db)
    assert (await night(db, "2026-12-01"), await night(db, "2026-12-02")) == ({}, {})
    assert (await night(db, "2026-11-30"))["A"] == (1, 5300)
    assert await night(db, "2026-12-03") == {
        "A": (1, 5300), "PLAYED": (2, 5000), "IDLE": (0, 5000), "B": (3, 4990)
    }  # fmt: skip


async def test_top_200_lists_read_hours_too_early_go(db):
    """They would stand in for a night without a ranking. The others fit the season's later nights."""
    days = [f"2026-{day}" for day in ("11-08", "11-09", "11-11", "11-30", "12-01", "12-02", "12-03")]
    for rank, day in enumerate(days, 101):
        item = {"tag": "#A", "rank": rank, "trophies": 5300}
        await ranks.store_rankings(db, [item], day, ranks.datetime(2026, 12, 3, 4, 50))
    await repair(db)
    assert await ranks.eod_ranks(db, "#A", days[0], days[-1]) == {
        "2026-11-08": 101, "2026-11-30": 104, "2026-12-01": 105, "2026-12-03": 107
    }  # fmt: skip


async def test_equal_trophies_move_to_the_middle_of_their_places(db):
    """They all had the first of them. The game's order counts where its top 200 of that day has it."""
    for day in (WED, THU):
        await db.executemany(
            "INSERT INTO legend_day_full_ranks (legend_day, player_tag, rank, trophies) VALUES (?, ?, ?, ?)",
            [(day, "#TOP", 1, 5400), *((day, f"#{x}", 2, 5300) for x in "ABCDE"), (day, "#X", 7, 5200),
             (day, "#IDLE", 0, 5000), (day, "#Y", 8, 4990), (day, "#Z", 8, 4990)],
        )  # fmt: skip
    games = [{"tag": "#A", "rank": 6, "trophies": 5300}, {"tag": "#B", "rank": 3, "trophies": 5260}]
    await ranks.store_rankings(db, games, THU, NOW)
    await db.execute(f"PRAGMA user_version = {TIES}")
    await db._run_one_time_fixes()
    rest = {"TOP": (1, 5400), "X": (7, 5200), "IDLE": (0, 5000), "Y": (8, 4990), "Z": (8, 4990)}
    assert await night(db, WED) == {**rest, **{x: (4, 5300) for x in "ABCDE"}}
    assert await night(db, THU) == {**rest, "A": (6, 5300), **{x: (4, 5300) for x in "BCDE"}}
