"""Whether data collection is keeping up: per-cycle numbers and a "falling behind" state.

The collector reports each cycle here. Falling behind means a cycle kept running past its interval,
or some player hasn't been read for too long; that's the owner's cue to add API keys or a bigger
server. Pure logic, no API or database access.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta


@dataclass(frozen=True)
class CycleStats:
    """One collector cycle. ``oldest_read_age`` (players only): seconds since the oldest last read
    among the players that have been read before."""

    name: str
    seconds: float
    interval: float
    reads: int = 0
    not_reached: int = 0
    oldest_read_age: float | None = None
    errors: int = 0


class PaceMonitor:
    OVERRUN_CYCLES = 5  # cycles in a row past their interval before it counts
    GRACE = timedelta(minutes=30)  # longest a hold can hide falling behind

    def __init__(self, warn_read_age: float) -> None:
        self.warn_read_age = warn_read_age
        self.last: dict[str, CycleStats] = {}
        self._streaks: dict[str, int] = {}
        self._behind = False
        self._held_since: datetime | None = None

    @property
    def behind(self) -> bool:
        return self._behind

    def hold(self, now: datetime) -> None:
        """After a restart or the end of maintenance, catching up is expected: don't report falling
        behind until a full quiet pass has finished, or for at most ``GRACE``."""
        self._held_since = now

    def record(self, stats: CycleStats, now: datetime) -> str | None:
        """Take one cycle's numbers. Returns "behind" when the state turns on, "recovered" when it
        turns off, otherwise None. A players cycle with no ``oldest_read_age`` (quiet reads paused
        on purpose) keeps the last measured age, so the pause can't turn the state on or off."""
        previous = self.last.get(stats.name)
        if stats.oldest_read_age is None and previous is not None:
            stats = replace(stats, oldest_read_age=previous.oldest_read_age)
        self.last[stats.name] = stats
        overran = stats.seconds > stats.interval
        self._streaks[stats.name] = self._streaks.get(stats.name, 0) + 1 if overran else 0
        held = self._held_since is not None
        if held and now - self._held_since >= self.GRACE:
            self._held_since, held = None, False
        players = self.last.get("players")
        behind_now = any(n >= self.OVERRUN_CYCLES for n in self._streaks.values()) or bool(
            players and players.oldest_read_age is not None and players.oldest_read_age > self.warn_read_age
        )
        change = None
        if behind_now and not self._behind and not held:
            self._behind, change = True, "behind"
        elif not behind_now and self._behind:
            self._behind, change = False, "recovered"
        if held and stats.name == "players" and self._full_pass(stats, now):
            self._held_since = None  # a full pass is done: the catch-up is over
        return change

    def _full_pass(self, stats: CycleStats, now: datetime) -> bool:
        """Whether every player has been read since the hold began: this cycle reached everyone,
        or even the oldest read happened after the hold started."""
        if stats.not_reached == 0:
            return True
        held_for = (now - self._held_since).total_seconds() if self._held_since else 0
        return stats.oldest_read_age is not None and stats.oldest_read_age <= held_for

    def quiet_minutes(self) -> int | None:
        """Roughly how often quiet players are read, in minutes, when that's stretched past twice
        the player interval; None when they're read about every cycle."""
        players = self.last.get("players")
        if players is None or players.oldest_read_age is None:
            return None
        if players.oldest_read_age <= 2 * players.interval:
            return None
        return math.ceil(players.oldest_read_age / 60)
