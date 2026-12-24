import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from clashhero.services.scheduling import looks_active, plan_player_reads, read_time, run_workers
from clashhero.services.snapshots import MemberSnap

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
BASE = MemberSnap("#A", "Al", "member", 16, 5000, "Legend I", 10, 10, 200, 3000)


async def test_workers_cap_how_many_run_at_once_and_keep_order():
    running, peak, started = 0, 0, []

    async def work(i):
        nonlocal running, peak
        started.append(i)
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    assert await run_workers(range(10), work, workers=3) == 10
    assert peak == 3 and started == list(range(10))


async def test_keep_going_stops_new_starts_but_lets_started_ones_finish():
    started, finished = [], []

    async def work(i):
        started.append(i)
        await asyncio.sleep(0.01)
        finished.append(i)

    assert await run_workers(range(10), work, workers=2, keep_going=lambda: len(started) < 3) == 3
    assert sorted(finished) == [0, 1, 2]


async def test_one_failing_item_doesnt_stop_the_rest():
    done = []

    async def work(i):
        if i == 1:
            raise ValueError("bad")
        done.append(i)

    assert await run_workers([0, 1, 2], work, workers=1) == 3
    assert done == [0, 2]


@pytest.mark.parametrize(
    ("change", "counts"),
    [
        ({"name": "Alf"}, True),
        ({"exp_level": 201}, True),
        ({"town_hall": 17}, True),
        ({"donations": 11}, True),
        ({"trophies": 5030}, True),
        ({"builder_trophies": 3010}, True),
        ({"builder_trophies": 2990}, False),
        ({"trophies": 4980}, False),
        ({"received": 50}, False),
        ({"league": "Legend II"}, False),
        ({"role": "admin"}, False),
    ],
)
def test_looks_active(change, counts):
    assert looks_active(BASE, replace(BASE, **change), across_reset=False) is counts


def test_reset_trophy_rise_doesnt_count_but_donations_do():
    assert not looks_active(BASE, replace(BASE, trophies=5100), across_reset=True)
    assert looks_active(BASE, replace(BASE, donations=11), across_reset=True)


def plan(**kw):
    leagues = {"#L": "Legend I", "#D": "Dragon League 28", "#F": "Legend I"}
    args = dict(
        tags=["#Q2", "#Q1", "#L", "#D", "#N", "#X", "#F"],
        followed={"#F"},
        league_of=leagues.get,
        last_read={
            t: NOW - timedelta(minutes=m)
            for t, m in {"#Q1": 3, "#Q2": 1, "#L": 1, "#D": 11, "#X": 1, "#F": 1}.items()
        },
        flagged={"#X"},
        now=NOW,
        refresh=timedelta(minutes=10),
    )
    return plan_player_reads(**{**args, **kw})


def test_three_levels_in_order():
    p = plan()
    assert p.always == ["#F", "#L"]
    assert p.due == ["#D", "#X", "#N"]
    assert p.quiet == ["#Q1", "#Q2"]  # oldest read first


def test_battle_tracked_players_wait_for_their_ten_minute_refresh():
    p = plan(last_read={"#D": NOW - timedelta(minutes=9)})
    assert "#D" not in p.due and "#D" in p.quiet


def test_each_tag_appears_once_at_its_highest_level():
    p = plan(flagged={"#F", "#L", "#D", "#N", "#X"})
    everything = p.always + p.due + p.quiet
    assert sorted(everything) == sorted(set(everything))
    assert p.always == ["#F", "#L"] and p.due[:1] == ["#D"]


def test_followed_tags_outside_the_list_are_still_read():
    assert plan(tags=["#Q1"], followed={"#F"}).always == ["#F"]


def test_no_quiet_reads_when_paused():
    assert plan(include_quiet=False).quiet == []


def test_battle_log_refresh_follows_the_last_battle_log_read():
    # Read as a quiet player 2 minutes ago, but its battle log was last read 11 minutes ago: due.
    p = plan(last_read={"#D": NOW - timedelta(minutes=2)}, battlelog_read={"#D": NOW - timedelta(minutes=11)})
    assert "#D" in p.due
    q = plan(last_read={"#D": NOW - timedelta(minutes=2)}, battlelog_read={"#D": NOW - timedelta(minutes=3)})
    assert "#D" not in q.due


def test_reads_after_the_reset_carry_their_own_time():
    start = datetime(2026, 12, 3, 4, 59, 50, tzinfo=UTC)
    assert read_time(start, start + timedelta(seconds=5)) == start
    after = datetime(2026, 12, 3, 5, 0, 3, tzinfo=UTC)
    assert read_time(start, after) == after
