"""What goes wrong has to heal by itself, and what can't has to be seen: answers that can't be processed
after a game update, a database that fails for a while, jobs that end with an error, restarts."""

import asyncio
import gc
import importlib
import sqlite3
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace as NS

import pytest
from discord.ext import commands, tasks
from test_api_outage import Clock, fail, maintenance
from test_collector import (
    MINUTE,
    NOW,
    FakeHttp,
    battle,
    clan_obj,
    legend_player,
    m,
    ranked_battle,
    ranked_player,
    read_player,
    seen,
    setup,  # noqa: F401
)

from clashhero.bot import discover_extensions
from clashhero.cogs import _base
from clashhero.cogs import legends as legends_cog
from clashhero.cogs.status import status_fields
from clashhero.repos import ranks
from clashhero.services import collector as C

# ------------------------------------------------------------------ answers that can't be processed


def odd_clan():
    """A clan as after a game update that changed something the bot doesn't know yet."""
    return clan_obj([NS(tag="#A")])


async def add_clans(db, *tags):
    for tag in tags:
        await db.add_guild_clan(1, tag)


def last_updated(col, now):
    fields = status_fields(
        in_maintenance=False,
        maintenance_since=None,
        last_success=col.last_success,
        failing=col.failing_items(now),
    )
    return dict(fields)["Last updated"]


async def test_answers_that_cant_be_processed_show_in_status(setup, monkeypatch, caplog):  # noqa: F811
    bot, api, col = setup
    clock = Clock(monkeypatch)
    await add_clans(bot.db, "#2PP")
    api.clan = clan_obj([m("#A", "Alice")])
    await col._poll_clans()
    updated = col.last_success["clans"]
    api.clan = odd_clan()
    for _ in range(30):
        clock.tick(60)
        await col._poll_clans()
    assert col.last_success["clans"] == updated  # nothing of it was stored
    assert last_updated(col, clock.now).endswith(
        "⚠️ Not updating: 2 clans. Their data can't be processed; the bot's log says why"
    )
    assert caplog.text.count("couldn't process its data") == 2  # one line each, not one a minute
    clock.tick(24 * 3600)
    await col._poll_clans()
    assert caplog.text.count("couldn't process its data") == 4  # still so a day later
    api.clan = clan_obj([m("#A", "Alice")])
    await col._poll_clans()
    assert col.last_success["clans"] == clock.now and not col.failing_items(clock.now)
    assert caplog.text.count("is processed again") == 2
    assert "Not updating" not in last_updated(col, clock.now)


async def test_an_answer_coc_py_cant_read_counts_too(setup, monkeypatch, caplog):  # noqa: F811
    """coc.py builds its objects from the answer: after a game update that can fail as well."""
    bot, api, col = setup
    clock = Clock(monkeypatch)
    api.get_clan = lambda tag: fail(KeyError("newField"))
    for _ in range(30):
        clock.tick(60)
        await col._poll_clans()
    assert col.failing_items(clock.now) == {"clan": 1} and "clans" not in col.last_success
    assert caplog.text.count("Traceback") == 1


async def test_an_outage_doesnt_mean_that_its_processed_again(setup, monkeypatch, caplog):  # noqa: F811
    _, api, col = setup
    clock = Clock(monkeypatch)
    api.clan = odd_clan()
    await col._poll_clans()
    fine = api.get_clan
    api.get_clan = lambda tag: fail(maintenance())
    for _ in range(5):
        clock.tick(60)
        await col._poll_clans()
    assert "is processed again" not in caplog.text and col.failing_items(clock.now) == {"clan": 1}
    api.get_clan, api.clan = fine, clan_obj([m("#A", "Alice")])
    await col._poll_clans()
    assert "is processed again" in caplog.text and not col.failing_items(clock.now)


async def test_a_clan_that_is_no_longer_read_doesnt_count_as_failing(setup, monkeypatch):  # noqa: F811
    bot, api, col = setup
    clock = Clock(monkeypatch)
    api.clan = odd_clan()
    await col._poll_clans()
    await bot.db.remove_guild_clan(1, "#C")
    clock.tick(3601)
    await col._poll_clans()
    assert not col.failing_items(clock.now)
    clock.tick(24 * 3600)
    await col._poll_clans()
    assert not col._failing  # nor is it remembered for ever


async def test_thousands_of_failing_players_dont_fill_the_log(setup, monkeypatch, caplog):  # noqa: F811
    _, _, col = setup
    Clock(monkeypatch)
    for n in range(100):
        await col._isolated(fail(KeyError("newField")), "player", f"#{n}")
    assert caplog.text.count("couldn't process its data") == 100
    assert 1 <= caplog.text.count("Traceback") <= 10


@pytest.mark.parametrize("broken", ["wars", "CWL rounds"])
async def test_reminders_wait_while_no_war_can_be_stored(setup, monkeypatch, broken):  # noqa: F811
    """The look-ups for the next CWL round run in the same loop, and say nothing about the wars."""
    bot, _, col = setup
    clock = Clock(monkeypatch)
    col.started_at = clock.now - timedelta(days=1)
    col.last_success = dict.fromkeys(col.FRESH_LOOPS, clock.now)

    async def fine(*args):
        pass

    async def odd(*args):
        raise ValueError("a new kind of war")

    monkeypatch.setattr(col, "_poll_war", odd if broken == "wars" else fine)
    monkeypatch.setattr(col, "_poll_cwl_preparation", fine if broken == "wars" else odd)
    await col._poll_wars()
    assert col.fresh_for("wars") == (broken != "wars")
    monkeypatch.setattr(col, "_poll_war", fine)
    await col._poll_wars()
    assert col.fresh_for("wars")


# ------------------------------------------------------------------ a save that fails


def full_disk(db, monkeypatch, saves):
    """The next ``saves`` transactions fail as they're committed."""
    left, commit = [saves], db.conn.commit

    async def fails():
        if left[0]:
            left[0] -= 1
            raise sqlite3.OperationalError("database or disk is full")
        await commit()

    monkeypatch.setattr(db.conn, "commit", fails)


def alerts(bot):
    return [(e.kind, e.trophies, e.trophies_after) for n, e in bot.events if n == "clash_legend_battle"]


async def test_nothing_is_posted_before_its_stored(setup, monkeypatch):  # noqa: F811
    """Or it's posted again with every read until it can be stored, and once more after a restart."""
    bot, api, col = setup
    api.http = FakeHttp()
    api.http.items = [battle("20261107T110000.000Z", opp="#OLD")]
    await read_player(col, api, NOW, legend_player(5000))
    api.http.items = [battle("20261107T120030.000Z", opp="#NEW"), *api.http.items]
    full_disk(bot.db, monkeypatch, 3)
    for minute in range(1, 6):
        api.player = legend_player(5040)
        api.player.name = "Alicia"
        await col._isolated(col._poll_player("#A", NOW + minute * MINUTE), "player", "#A")
        names = [n for n, _ in bot.events]
        assert sorted(names) == ([] if minute <= 3 else ["clash_legend_battle", "clash_name_change"])
    assert alerts(bot) == [("attack", 40, 5040)]
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE opponent_tag = '#NEW'") == 1


async def test_a_failed_save_doesnt_make_up_battles(setup, monkeypatch):  # noqa: F811
    """The read that finds a battle can't be stored: the next one has to see the battle as new again,
    or it's in the day without its trophies, which are explained by an invented defense later on."""
    bot, api, col = setup
    api.http = FakeHttp()
    api.http.items = [battle("20261107T110000.000Z", opp="#OLD")]
    await read_player(col, api, NOW, legend_player(5000))
    api.http.items = [battle("20261107T120030.000Z", opp="#NEW"), *api.http.items]
    api.player = legend_player(5040)
    full_disk(bot.db, monkeypatch, 1)
    for minute in range(1, 60):
        await col._isolated(col._poll_player("#A", NOW + minute * MINUTE), "player", "#A")
    assert alerts(bot) == [("attack", 40, 5040)]
    stored = await bot.db.fetchall("SELECT kind, trophies FROM legend_events ORDER BY occurred_at")
    assert [tuple(r) for r in stored] == [("attack", 40), ("attack", 40)]
    day = await bot.db.fetchone("SELECT start_trophies, end_trophies FROM legend_days")
    assert tuple(day) == (4960, 5040)


async def test_a_failed_save_doesnt_lose_an_attack_the_log_shows_late(setup, monkeypatch):  # noqa: F811
    """Below Dragon League 28 the log only tells whether a rise in trophies was an attack."""
    bot, api, col = setup
    api.http = FakeHttp()
    await read_player(col, api, NOW, ranked_player(100, "Witch League 17"))
    await read_player(col, api, NOW + 3 * MINUTE, ranked_player(140, "Witch League 17"))
    api.http.items = [ranked_battle(NOW)]
    full_disk(bot.db, monkeypatch, 1)
    for minute in (4, 5):
        await col._isolated(col._poll_player("#A", NOW + minute * MINUTE), "player", "#A")
    assert await seen(bot.db) == (NOW + 5 * MINUTE, 1)


# ------------------------------------------------------------------ several battles in one read


async def test_an_alert_counts_only_the_battles_before_it(setup, monkeypatch):  # noqa: F811
    """An attack and a defense in the same minute, or after an hour away: the day in each alert has to
    fit the total it shows."""
    bot, api, col = setup
    api.http = FakeHttp()
    api.http.items = [battle("20261106T110000.000Z", opp="#OLD")]
    await read_player(col, api, NOW, legend_player(5000))
    api.http.items = [
        battle("20261107T120045.000Z", attack=False, opp="#D", stars=1, pct=60),
        battle("20261107T120010.000Z", opp="#E"),
        battle("20261107T120010.000Z", opp="#F"),
        *api.http.items,
    ]
    after = legend_player(5069)
    after.attack_wins += 2
    await read_player(col, api, NOW + MINUTE, after)
    posted = []

    async def clan_log(bot, clan_tag, log_type, embed, **kwargs):
        posted.append(embed)

    async def dm(bot, user_id, *, embed, **kwargs):
        posted.append(embed)

    monkeypatch.setattr(legends_cog, "send_clan_log", clan_log)
    monkeypatch.setattr(legends_cog, "send_dm", dm)
    await legends_cog.repo.add_subscription(
        bot.db, guild_id=1, user_id=10, player_tag="#A", channel_id=0, created_by=10
    )
    await bot.db.set_clan_log(1, "#C", "legend_battles", 66)
    monkeypatch.setattr(legends_cog, "_now", lambda: NOW + MINUTE)
    cog = legends_cog.Legends(NS(db=bot.db))
    for name, event in bot.events:
        if name == "clash_legend_battle":
            await cog.on_clash_legend_battle(event)
    assert len(posted) == 2 * 3
    for embed, (_, _, total) in zip(posted, [a for a in alerts(bot) for _ in "ab"], strict=True):
        net = next(f.value for f in embed.fields if f.name == "Net today")
        assert f"**{total:,}**" in embed.description and f"+{total - 5000}" in net


# ------------------------------------------------------------------ jobs that end with an error


def every_job():
    """Every ``tasks.loop`` of every cog, also of those written after this test."""
    for path in discover_extensions():
        if " " in path:  # "logs 2.py": a copy a synced folder sometimes leaves behind
            continue
        for cls in vars(importlib.import_module(path)).values():
            if isinstance(cls, type) and issubclass(cls, commands.Cog) and cls.__module__ == path:
                for name, loop in vars(cls).items():
                    if isinstance(loop, tasks.Loop):
                        yield pytest.param(cls, name, id=f"{path.rpartition('.')[2]}.{name}")


def job(cls, name, monkeypatch, body):
    """That job of a new cog, with another body and without waiting for Discord."""
    body.__name__ = name
    monkeypatch.setattr(vars(cls)[name], "coro", body)
    monkeypatch.setattr(vars(cls)[name], "_before_loop", None)
    bot = NS(db=None, coc=None, collector=NS(register_player_source=lambda *a, **k: None))
    return getattr(cls(bot), name)


async def moments(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


JOBS = list(every_job())


def test_every_job_is_checked():
    assert len(JOBS) > 10  # or the test below checks nothing without saying so


@pytest.mark.parametrize("cls, name", JOBS)
async def test_a_background_job_goes_on_after_an_error(cls, name, monkeypatch, caplog):
    """One failed read of the database ended it until the bot was restarted: no more reminders, boards
    or summaries, and nobody was told."""
    monkeypatch.setattr(_base, "LOOP_RESTART_SECONDS", 0, raising=False)
    runs = []

    async def body(cog):
        runs.append(cog)
        if len(runs) == 1:
            raise sqlite3.OperationalError("disk I/O error")

    loop = job(cls, name, monkeypatch, body)
    loop.start()
    await moments()
    assert len(runs) == 2 and loop.is_running()
    gc.collect()  # asyncio logs a task's error too when nothing has looked at it by then
    (line,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert name in line.getMessage() and "disk I/O error" in caplog.text
    loop.cancel()


async def test_a_job_that_waits_to_start_again_can_be_stopped(monkeypatch):
    """The bot can be told to stop in that half minute: that takes no time, and nothing starts again."""
    runs = []

    async def body(cog):
        runs.append(cog)
        raise sqlite3.OperationalError("disk I/O error")

    loop = job(legends_cog.Legends, "daily_loop", monkeypatch, body)
    loop.start()
    await moments()
    assert loop.is_running()
    loop.cancel()
    await moments()
    assert not loop.is_running() and len(runs) == 1


async def test_a_database_problem_at_the_start_doesnt_keep_collection_off(setup, monkeypatch, caplog):  # noqa: F811
    bot, _, col = setup
    monkeypatch.setattr(C, "START_RETRY_SECONDS", 0, raising=False)
    started, load, fails = [], bot.db.load_snapshots, [1, 2, 3]

    async def flaky(prefix):
        if fails:
            fails.pop()
            raise sqlite3.OperationalError("disk I/O error")
        return await load(prefix)

    monkeypatch.setattr(bot.db, "load_snapshots", flaky)
    for loop in col._loops:
        loop.start = lambda: started.append(1)
    await col.start()
    assert len(started) == len(col._loops) and "disk I/O error" in caplog.text


# ------------------------------------------------------------------ the nightly Legend I ranking


class SlowApi:
    """Answers each read of a player after ``seconds`` on the clock."""

    base_url = "https://api.example"

    def __init__(self, clock, seconds):
        self.clock, self.seconds, self.reads = clock, seconds, 0

    async def request(self, route):
        self.reads += 1
        self.clock.tick(self.seconds)
        return {"trophies": 6000 - self.reads, "leagueTier": {"name": "Legend I"}}


async def ranking_night(col, clock, start, down_until=None):
    """December 7 ends at 05:00 UTC. What the ranking's job does when the bot starts at ``start``: it
    runs at each of its times, or right after the run before when that took longer (discord.py)."""
    clock.now = since = datetime.combine(datetime(2026, 12, 8), start, tzinfo=UTC)
    await col.db.executemany(
        "INSERT INTO player_ranks (player_tag, rank, trophies, fetched_at) VALUES (?, 1, 1, 'x')",
        [(f"#P{i}",) for i in range(100)],
    )
    for at in col.legend_rank_loop.time:
        due = datetime.combine(since.date(), at)
        if due >= since:
            clock.now = max(clock.now, due)
            col.in_maintenance = down_until is not None and clock.now.time() < down_until
            await col._rank_legend_one()
    return await ranks.eod_ranks(col.db, "#P7", "2026-12-07", "2026-12-08"), await col.db.fetchval(
        "SELECT COUNT(*) FROM legend_day_full_ranks"
    )


async def test_a_ranking_cut_short_isnt_stored(setup, monkeypatch, caplog):  # noqa: F811
    """Every player who's left out moves those below up a place."""
    _, api, col = setup
    clock = Clock(monkeypatch)
    api.http = SlowApi(clock, 20)
    assert await ranking_night(col, clock, time(4, 30)) == ({}, 0)
    assert "Legend I ranking skipped: 54 of 100 players couldn't be read before the reset" in caplog.text
    assert api.http.reads == 46  # and with the reset this close it isn't tried again


@pytest.mark.parametrize("start", [time(4, 30), time(4, 46, 30), time(4, 50)])
async def test_a_restart_while_the_ranking_is_due_doesnt_cost_the_day(setup, monkeypatch, start):  # noqa: F811
    _, api, col = setup
    clock = Clock(monkeypatch)
    api.http = SlowApi(clock, 5)
    ranked, count = await ranking_night(col, clock, start)
    assert list(ranked) == ["2026-12-07"] and count == 100
    assert api.http.reads == 100  # once a night


async def test_a_ranking_isnt_begun_without_time_to_finish(setup, monkeypatch):  # noqa: F811
    _, api, col = setup
    clock = Clock(monkeypatch)
    api.http = SlowApi(clock, 5)
    assert await ranking_night(col, clock, time(4, 50, 1)) == ({}, 0)
    assert api.http.reads == 0


async def test_the_ranking_waits_for_the_api_to_come_back(setup, monkeypatch):  # noqa: F811
    _, api, col = setup
    clock = Clock(monkeypatch)
    api.http = SlowApi(clock, 5)
    ranked, count = await ranking_night(col, clock, time(4, 30), down_until=time(4, 47))
    assert list(ranked) == ["2026-12-07"] and count == 100
