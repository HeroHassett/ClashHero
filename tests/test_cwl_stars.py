"""CWL stars per season, from the in-game "War League Legend" achievement (any clan)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from test_collector import NOW, player_obj, setup  # noqa: F401 (fixture)

from clashhero.repos.cwl_stars import record, season_stars
from clashhero.services import privacy


async def test_record_keeps_latest_per_month(db):
    await record(db, "#A", 100, datetime(2026, 10, 20, tzinfo=UTC))
    await record(db, "#A", 103, datetime(2026, 10, 31, 23, tzinfo=UTC))
    await record(db, "#A", 118, datetime(2026, 11, 12, tzinfo=UTC))
    assert await season_stars(db, ["#A"], ["2026-11", "2026-10"]) == {"#A": [("2026-11", 15)]}


async def test_record_writes_only_when_the_mark_changes(db):
    first, later = datetime(2026, 11, 2, tzinfo=UTC), datetime(2026, 11, 2, 0, 10, tzinfo=UTC)
    await record(db, "#A", 100, first)
    await record(db, "#A", 100, later)  # the next poll, nothing new
    assert (await db.fetchone("SELECT changes() AS n"))["n"] == 0
    row = await db.fetchone("SELECT value, read_at FROM cwl_star_marks WHERE player_tag = '#A'")
    assert (row["value"], row["read_at"]) == (100, first.isoformat())  # read_at: when first seen
    await record(db, "#A", 103, later)
    row = await db.fetchone("SELECT value, read_at FROM cwl_star_marks WHERE player_tag = '#A'")
    assert (row["value"], row["read_at"]) == (103, later.isoformat())


async def test_month_without_previous_read_is_left_out(db):
    await record(db, "#B", 50, datetime(2026, 11, 5, tzinfo=UTC))
    assert await season_stars(db, ["#B"], ["2026-11"]) == {}


async def test_newest_month_first_and_other_players_apart(db):
    for month, value in ((9, 10), (10, 22), (11, 30)):
        await record(db, "#A", value, datetime(2026, month, 3, tzinfo=UTC))
    await record(db, "#C", 7, datetime(2026, 10, 3, tzinfo=UTC))
    got = await season_stars(db, ["#A", "#C"], ["2026-10", "2026-11"])
    assert got == {"#A": [("2026-11", 8), ("2026-10", 12)]}


async def test_player_poll_records_the_month_mark(setup):  # noqa: F811
    bot, coc, col = setup
    coc.player = player_obj(achievements=[NS(name="War League Legend", value=412)])
    await col._poll_player("#A", NOW)
    row = await bot.db.fetchone("SELECT * FROM cwl_star_marks WHERE player_tag = '#A'")
    assert (row["month"], row["value"]) == (NOW.strftime("%Y-%m"), 412)
    assert (await bot.db.get_player_row("#A"))["cwl_stars_total"] == 412


async def test_old_marks_and_marks_of_dropped_players_are_pruned(db):
    now = datetime.now(UTC)
    await db.store_player_row("#A", {"name": "A"}, now.isoformat())
    await record(db, "#A", 5, now - timedelta(days=500))
    await record(db, "#A", 9, now)
    await record(db, "#GONE", 9, now)  # no players row any more
    report = await privacy.purge_old_data(db, now)
    rows = [(r["player_tag"], r["month"]) for r in await db.fetchall("SELECT * FROM cwl_star_marks")]
    assert rows == [("#A", now.strftime("%Y-%m"))]
    assert report.rows["cwl_star_marks"] == 2
