"""How the collector spreads its work: a fixed set of workers, and which players to read when.

Pure helpers with no API or database access, so the rules can be tested on their own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from clashhero.services.snapshots import MemberSnap
from clashhero.utils.ranked import is_legend_one, is_tracked_ranked
from clashhero.utils.seasons import legend_day_id

log = logging.getLogger(__name__)

_NEVER = datetime.min.replace(tzinfo=UTC)  # sorts never-read players first

T = TypeVar("T")


async def run_workers(
    items: Iterable[T],
    work: Callable[[T], Awaitable[object]],
    *,
    workers: int,
    keep_going: Callable[[], bool] | None = None,
) -> int:
    """Run ``work(item)`` for each item in order, with at most ``workers`` running at once.

    Before each new start, ``keep_going()`` (if given) is asked; once it says False no more items
    start, but the ones already running finish. An exception from one item is logged and its worker
    moves on. Returns how many items were started.
    """
    queue = iter(items)
    started = 0

    async def worker() -> None:
        nonlocal started
        for item in queue:  # one shared iterator: each item goes to exactly one worker
            if keep_going is not None and not keep_going():
                return
            started += 1
            try:
                await work(item)
            except Exception:
                log.exception("Collector work item %r failed", item)

    await asyncio.gather(*(worker() for _ in range(max(1, workers))))
    return started


def looks_active(old: MemberSnap, new: MemberSnap, *, across_reset: bool) -> bool:
    """Whether a change in a member's clan entry may mean they were online since the last clan read.

    Trophies down (a defense, in the Builder Base too), donations received, league and role can all
    change while the player is offline, so they don't count. A trophy rise doesn't count across a
    legend-day reset either, because resets move trophies too. Below Legend I it can be a defense: the
    read this leads to finds out (see snapshots.has_activity).
    """
    if (old.name, old.exp_level, old.town_hall) != (new.name, new.exp_level, new.town_hall):
        return True
    if new.donations > old.donations or new.builder_trophies > old.builder_trophies:
        return True
    return new.trophies > old.trophies and not across_reset


@dataclass(frozen=True)
class CycleOutcome:
    """How one player cycle went: reads started at the always level and within the time budget,
    and the due or quiet players the budget didn't reach (they keep their place)."""

    read_always: int
    read_budgeted: int
    not_reached: int


@dataclass(frozen=True)
class ReadPlan:
    """Who the player cycle reads: ``always`` every cycle, then ``due`` and ``quiet`` while the
    cycle's time budget lasts."""

    always: list[str]
    due: list[str]
    quiet: list[str]


def plan_player_reads(
    tags: Iterable[str],
    *,
    followed: Collection[str],
    league_of: Callable[[str], str | None],
    last_read: Mapping[str, datetime],
    flagged: Collection[str],
    now: datetime,
    refresh: timedelta,
    include_quiet: bool = True,
    battlelog_read: Mapping[str, datetime] | None = None,
) -> ReadPlan:
    """Order this cycle's player reads. Each tag appears once, at its highest level; within a
    group, never-read players come first, then the oldest read.

    - always: followed players, then Legend I players (when their trophies changed, their battle log is
      read, so a battle shows within a minute);
    - due: battle-tracked players below Legend I due their battle-log refresh, then players the
      clan read flagged as active, then players never read;
    - quiet: everyone else (none when ``include_quiet`` is False).

    ``battlelog_read``: when each player's battle log was last read (defaults to ``last_read``); the
    10-minute refresh counts from it, so a quiet read in between doesn't push the refresh back.
    """
    tags = set(tags)
    placed: set[str] = set()

    def take(group: Iterable[str]) -> list[str]:
        out = [
            t for t in sorted(set(group), key=lambda t: (last_read.get(t) or _NEVER, t)) if t not in placed
        ]
        placed.update(out)
        return out

    def refresh_due(tag: str) -> bool:
        league = league_of(tag)
        if not is_tracked_ranked(league) or is_legend_one(league):
            return False
        seen = (battlelog_read if battlelog_read is not None else last_read).get(tag)
        return seen is None or now - seen >= refresh

    always = take(followed) + take(t for t in tags if is_legend_one(league_of(t)))
    due = (
        take(t for t in tags if refresh_due(t))
        + take(t for t in tags if t in flagged)
        + take(t for t in tags if t not in last_read)
    )
    quiet = take(tags) if include_quiet else []
    return ReadPlan(always, due, quiet)


def read_time(cycle_start: datetime, actual: datetime) -> datetime:
    """The time a read is recorded at: the cycle's start, unless the legend day has rolled over
    since (05:00 UTC), then the actual time, so a read taken after the reset never counts as
    before it."""
    return cycle_start if legend_day_id(actual) == legend_day_id(cycle_start) else actual
