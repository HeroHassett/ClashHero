from datetime import UTC, datetime, timedelta

from clashhero.services.pace import CycleStats, PaceMonitor

T0 = datetime(2026, 12, 3, 12, tzinfo=UTC)


def players(seconds=10.0, age=60.0, not_reached=0):
    return CycleStats("players", seconds, 60.0, oldest_read_age=age, not_reached=not_reached)


def test_five_overruns_in_a_row_turn_it_on_once_and_one_normal_cycle_turns_it_off():
    p = PaceMonitor(600)
    results = [p.record(players(seconds=70), T0 + timedelta(minutes=i)) for i in range(6)]
    assert results == [None, None, None, None, "behind", None] and p.behind
    assert p.record(players(), T0 + timedelta(minutes=7)) == "recovered" and not p.behind


def test_old_quiet_reads_turn_it_on():
    p = PaceMonitor(600)
    assert p.record(players(age=601), T0) == "behind"


def test_quiet_minutes_only_when_stretched():
    p = PaceMonitor(600)
    p.record(players(age=100), T0)
    assert p.quiet_minutes() is None
    p.record(players(age=250), T0)
    assert p.quiet_minutes() == 5


def test_hold_waits_for_a_full_quiet_pass_or_thirty_minutes():
    p = PaceMonitor(600)
    p.hold(T0)
    assert p.record(players(age=900, not_reached=40), T0 + timedelta(minutes=1)) is None
    assert (
        p.record(players(age=900, not_reached=0), T0 + timedelta(minutes=2)) is None
    )  # pass done: hold ends
    assert p.record(players(age=900, not_reached=0), T0 + timedelta(minutes=3)) == "behind"
    q = PaceMonitor(600)
    q.hold(T0)
    assert q.record(players(age=900, not_reached=40), T0 + timedelta(minutes=31)) == "behind"


def test_a_paused_cycle_neither_turns_it_on_nor_off():
    p = PaceMonitor(600)
    assert p.record(players(age=700), T0) == "behind"
    assert p.record(players(age=None), T0 + timedelta(minutes=1)) is None
    assert p.behind and p.quiet_minutes() == 12  # still the last real measurement


def test_hold_ends_once_everyone_has_been_read_since_it_started():
    p = PaceMonitor(600)
    p.hold(T0)
    # Everyone was read in the 4 minutes before this cycle, all after the hold began: a full pass,
    # even though no single cycle reached everyone.
    assert p.record(players(age=240, not_reached=40), T0 + timedelta(minutes=5)) is None
    assert p.record(players(age=700, not_reached=40), T0 + timedelta(minutes=6)) == "behind"
