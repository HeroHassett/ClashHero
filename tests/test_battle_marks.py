"""Multiplayer attacks won per season, from the in-game "Conqueror" achievement."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from test_collector import NOW, player_obj, setup  # noqa: F401 (fixture)

from clashhero.repos.battle_marks import Wins, record, season_wins
from clashhero.services import privacy
from clashhero.utils.seasons import game_season

SEASON = game_season(datetime(2026, 12, 30, tzinfo=UTC))
START = SEASON.start


async def test_a_seasons_wins_are_what_the_count_rose_by_in_it(db):
    first, later = START + timedelta(minutes=1), START + timedelta(days=9)
    await record(db, "#A", 5000, START - timedelta(minutes=1))  # last season's
    await record(db, "#A", 5002, first)
    await record(db, "#A", 5031, later)
    await record(db, "#A", 5040, SEASON.end + timedelta(minutes=1))  # the next one's
    assert await season_wins(db, ["#A"], SEASON.id) == {"#A": Wins(29, first)}


async def test_somebody_without_a_win_has_none_and_isnt_unknown(db):
    await record(db, "#A", 5000, START)
    assert await season_wins(db, ["#A", "#B"], SEASON.id) == {"#A": Wins(0, START)}


async def test_wins_while_nobody_read_the_player_count_too(db):
    """They left for a clan without the bot and came back: the game counted on."""
    await record(db, "#A", 100, START)
    await record(db, "#A", 160, START + timedelta(days=20))
    assert (await season_wins(db, ["#A"], SEASON.id))["#A"].won == 60


async def test_only_a_rise_is_written(db):
    await record(db, "#A", 100, START)
    for value in (100, 90, 0):  # nothing new, or an odd answer: the game never counts back
        await record(db, "#A", value, START + timedelta(days=1))
        assert await db.fetchval("SELECT changes()") == 0
    assert await season_wins(db, ["#A"], SEASON.id) == {"#A": Wins(0, START)}


async def test_many_players_at_once(db):
    tags = [f"#P{n}" for n in range(1100)]
    async with db.batch():
        for n, tag in enumerate(tags):
            await record(db, tag, 10, START)
            await record(db, tag, 10 + n, START + timedelta(days=1))
    wins = await season_wins(db, tags, SEASON.id)
    assert [wins[tag].won for tag in tags] == list(range(1100))


async def test_a_read_of_a_player_records_the_count(setup):  # noqa: F811
    bot, coc, col = setup
    later = NOW + timedelta(minutes=5)
    for value, at in ((812, NOW), (815, later)):
        coc.player = player_obj(achievements=[NS(name="Conqueror", value=value)])
        await col._poll_player("#A", at)
    wins = await season_wins(bot.db, ["#A"], game_season(NOW).id)
    assert wins == {"#A": Wins(3, NOW)}


async def test_an_answer_without_the_achievement_records_nothing(setup):  # noqa: F811
    bot, coc, col = setup
    coc.player = player_obj(achievements=[NS(name="War League Legend", value=4)])
    await col._poll_player("#A", NOW)
    assert await bot.db.fetchall("SELECT * FROM battle_marks") == []


async def test_old_counts_and_those_of_dropped_players_are_pruned(db):
    now = datetime.now(UTC)
    await db.store_player_row("#A", {"name": "A"}, now.isoformat())
    await record(db, "#A", 5, now - timedelta(days=500))
    await record(db, "#A", 9, now)
    await record(db, "#GONE", 9, now)  # no players row any more
    report = await privacy.purge_old_data(db, now)
    rows = await db.fetchall("SELECT player_tag, season_id FROM battle_marks")
    assert [tuple(r) for r in rows] == [("#A", game_season(now).id)]
    assert report.rows["battle_marks"] == 2
