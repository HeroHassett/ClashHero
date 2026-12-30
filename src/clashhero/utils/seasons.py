"""Game-calendar boundaries. All times are UTC; functions are pure for testability.

Assumptions (adjust here if Supercell changes them):
- Seasons (Legend I tournaments, seasonal donations) are 28 days long and start on a Monday at
  05:00 UTC; one started 2026-11-02 05:00 UTC. Season ids are the start date, matching the API's
  ``legendStatistics`` season ids. ``SEASON_ANCHOR`` is any known season start; override it with
  the ``SEASON_ANCHOR`` env var (ISO-8601) if the cycle ever shifts.
- Ranked tiers below Legend I run weekly tournaments, Monday 05:00 UTC to Monday 05:00 UTC.
- A legend/ranked "day" resets at 05:00 UTC (8 attacks + 8 defenses per day in Legend I).
- CWL runs in the first ~10 days of each calendar month; its season id is "YYYY-MM" (the API
  now dates a league group's season, "2026-12-03": ``cwl_season_key`` reads either).
- Raid Weekend runs Friday 07:00 UTC to Monday 07:00 UTC.
- Clan Games run from the 22nd 08:00 UTC to the 28th 08:00 UTC.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

RESET_TIME = time(5, 0, tzinfo=UTC)
SEASON_LENGTH = timedelta(days=28)
DEFAULT_SEASON_ANCHOR = datetime(2026, 11, 2, 5, tzinfo=UTC)
WEEK = timedelta(days=7)
CLAN_GAMES_LENGTH = timedelta(days=6)


def season_anchor() -> datetime:
    raw = os.getenv("SEASON_ANCHOR", "").strip()
    if not raw:
        return DEFAULT_SEASON_ANCHOR
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Window:
    id: str
    start: datetime
    end: datetime

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end


def game_season(now: datetime | None = None, anchor: datetime | None = None) -> Window:
    """The 28-day season containing ``now``. Its id is the ISO date the season starts."""
    now = now or utcnow()
    anchor = anchor or season_anchor()
    k = (now - anchor) // SEASON_LENGTH
    start = anchor + k * SEASON_LENGTH
    end = start + SEASON_LENGTH
    return Window(id=start.date().isoformat(), start=start, end=end)


def previous_game_season(now: datetime | None = None, anchor: datetime | None = None) -> Window:
    cur = game_season(now, anchor)
    return game_season(cur.start - timedelta(seconds=1), anchor)


def season_label(season: Window) -> str:
    """'Nov 2 – Nov 30, 2026' (the last day shown is the day the season resets, the year is that
    day's)."""
    s, e = season.start, season.end
    return f"{s:%b} {s.day} – {e:%b} {e.day}, {e.year}"


def day_range(start: datetime, end: datetime) -> str:
    """'Dec 25 – 28', 'Oct 30 – Nov 2' over the end of a month."""
    month = "" if start.month == end.month else f"{end:%b} "
    return f"{start:%b} {start.day} – {month}{end.day}"


def season_reach(season: Window, now: datetime | None = None) -> str:
    """What a page without anything to show looked at: 'since the season started on Dec 28', or, for a
    season that's over, 'in the season Nov 30 – Dec 28, 2026'."""
    if season.end > (now or utcnow()):
        return f"since the season started on {season.start:%b} {season.start.day}"
    return f"in the season {season_label(season)}"


def season_for_date(raw: str) -> Window | None:
    """The season containing a typed date ('2026-11-03', '2026-11'), or None if unparseable."""
    raw = raw.strip()
    try:
        day = datetime.fromisoformat(raw) if len(raw) > 7 else datetime.fromisoformat(f"{raw}-15")
        if day.tzinfo is None:
            day = day.replace(tzinfo=UTC)
        return game_season(day.replace(hour=12))
    except (ValueError, OverflowError):  # Overflow: it would begin before year 1 or end after 9999
        return None


def season_by_id(season_id: str) -> Window:
    return season_for_date(season_id) or game_season()


# Ranked/legend tournaments share the 28-day cycle.
legend_season = game_season


def ranked_week(now: datetime | None = None) -> Window:
    """The weekly ranked tournament containing ``now`` (Monday 05:00 UTC, 7 days)."""
    now = now or utcnow()
    k = (now - season_anchor()) // WEEK
    start = season_anchor() + k * WEEK
    return Window(id=start.date().isoformat(), start=start, end=start + WEEK)


def week_with(legend_day: str) -> Window:
    """The weekly ranked tournament a legend day is in."""
    return ranked_week(datetime.fromisoformat(f"{legend_day}T12:00:00+00:00"))


def monday_of(legend_day: str) -> str:
    """The id of the weekly ranked tournament a legend day is in."""
    return week_with(legend_day).id


def in_ranked_week(legend_day: str) -> bool:
    """Whether a past legend day is in the ranked week that's on. Players change leagues when the next
    one starts, so what's stored of them tells the league they were in on that day."""
    return legend_day >= ranked_week().id


def legend_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Start (inclusive) and end (exclusive) of the legend day containing ``now``."""
    now = now or utcnow()
    start = datetime.combine(now.date(), RESET_TIME)
    if now < start:
        start -= timedelta(days=1)
    return start, start + timedelta(days=1)


def legend_day_id(now: datetime | None = None) -> str:
    return legend_day_bounds(now)[0].date().isoformat()


# The battle log dates a battle by its end, so one begun just before the reset ends after it. The game
# then takes a break of some minutes: what ends this soon after the reset is still the ended day's.
BATTLE_OVERRUN = timedelta(minutes=5)


def battle_day_id(ended_at: datetime, *, weekly: bool = False) -> str:
    """The legend day a battle that ended at ``ended_at`` counts for. ``weekly``: a tournament battle
    below Legend League I, where only Monday's reset interrupts the battles."""
    if not weekly or legend_day_bounds(ended_at)[0] == ranked_week(ended_at).start:
        ended_at -= BATTLE_OVERRUN
    return legend_day_id(ended_at)


def cwl_season_id(now: datetime | None = None) -> str:
    now = now or utcnow()
    return f"{now.year:04d}-{now.month:02d}"


_CWL_SEASON_FORMATS = ("%Y-%m", "%Y-%m-%d", "%B %Y", "%b %Y")


def cwl_season_key(raw: object) -> str | None:
    """A CWL season as "YYYY-MM", from "2026-12", the API's dated "2026-12-03" (league groups
    carry the day since December 2026), "December 2026" or "Dec 2026"; None if it isn't one."""
    text = str(raw).strip() if raw else ""
    for fmt in _CWL_SEASON_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m")
        except ValueError:
            continue
    return None


def cwl_search(now: datetime | None = None) -> Window:
    """When this month's CWL can have a clan whose opponents the game is still looking for: it can be
    started from the 1st to the 3rd, 08:00 UTC, and the search takes a while."""
    now = now or utcnow()
    start = datetime(now.year, now.month, 1, 8, tzinfo=UTC)
    return Window(id=cwl_season_id(now), start=start, end=start + timedelta(days=3))


def next_cwl(now: datetime | None = None) -> datetime:
    """From when on the next CWL can be started."""
    now = now or utcnow()
    start = cwl_search(now).start
    return start if now < start else cwl_search(start + timedelta(days=31)).start


def raid_weekend(now: datetime | None = None) -> Window:
    """The most recent raid weekend that started at or before ``now`` (may be over)."""
    now = now or utcnow()
    days_since_friday = (now.weekday() - 4) % 7
    start = datetime.combine((now - timedelta(days=days_since_friday)).date(), time(7, tzinfo=UTC))
    if start > now:
        start -= timedelta(days=7)
    return Window(id=start.date().isoformat(), start=start, end=start + timedelta(days=3))


def clan_games(now: datetime | None = None) -> Window:
    """This month's Clan Games window (may be in the future or past relative to ``now``)."""
    now = now or utcnow()
    start = datetime(now.year, now.month, 22, 8, tzinfo=UTC)
    return Window(id=f"{now.year:04d}-{now.month:02d}", start=start, end=start + CLAN_GAMES_LENGTH)


def clan_games_by_id(games_id: str) -> Window:
    """The Clan Games of a month ("2026-12")."""
    year, month = map(int, games_id.split("-"))
    return clan_games(datetime(year, month, 1, tzinfo=UTC))


def latest_clan_games(at: datetime | None = None) -> Window:
    """The newest Clan Games that had started at ``at``: last month's until the 22nd, 08:00 UTC."""
    at = at or utcnow()
    games = clan_games(at)
    return games if games.start <= at else clan_games(at.replace(day=1) - timedelta(days=1))


def next_clan_games(games: Window) -> Window:
    """The Clan Games after ``games``."""
    return clan_games(games.end + timedelta(days=7))  # they end on the 28th: a week on is next month
