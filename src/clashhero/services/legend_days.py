"""A player's legend days, worked out from what the Clash API shows of them.

It shows two things, and each runs late in its own time: the trophy count (minutes, once 45) and the battle
log (minutes too, and a defense can be listed after newer battles). So a day isn't read off the count. It
begins with what the day before left (:func:`begin`), its battles add up in the order they were fought, and
the count confirms it:

- A count without the newest battles is only behind.
- Any other difference waits for its battle to be listed. If none is within PENDING_TIMEOUT, a battle is
  stored for it without an opponent (a guess), until the log explains the change. People hear of the listed
  battle; of a guess only if this version can't read the log, or not all of it (after a game update).
- The defenses Legend League I fills in at the daily reset aren't in the log. They are booked when the count
  shows them, or at once when Monday's reset to 5000 hides what they cost.

``Cursor.settled_day`` is the last day whose start the count confirmed. The days since are worked out again
at every read until it does.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from itertools import accumulate

from clashhero.db.database import Database
from clashhero.repos import ranks
from clashhero.services.battlelog import (
    PENDING_TIMEOUT,
    RANKED_BATTLE_TROPHIES,
    Battle,
    Cursor,
    even_split,
    log_reaches,
    rule_trophies,
    shows_day,
)
from clashhero.utils.ranked import (
    LEGEND_ONE,
    LEGEND_ONE_LOWEST,
    LEGEND_RESET_TROPHIES,
    auto_defense_trophies,
    daily_attack_cap,
    is_legend_one,
    is_tracked_ranked,
)
from clashhero.utils.seasons import (
    BATTLE_OVERRUN,
    game_season,
    legend_day_bounds,
    legend_day_id,
    ranked_week,
)

log = logging.getLogger(__name__)

DAY = timedelta(days=1)
LATE = timedelta(hours=2)  # by then the count has caught up with a battle, and with a reset
# After a reset the count of a player new to the bot may still be the day before's, and nothing tells.
RESET_SHOWN = timedelta(minutes=20)
COUNTED = timedelta(minutes=5)  # a battle is usually in the count this long after it
# The first battle of a new day can't be over yet: what the count shows by then is the ended day's.
NEXT_BATTLE = timedelta(minutes=10)
# ClashHero's own ranking reads the counts from a quarter of an hour before the reset on: it may miss
# battles since shortly before that.
RANKING_MISSES = timedelta(minutes=26)
ZERO_STAR_MOST = 4  # what an attack without a star brings at most
FULL = daily_attack_cap(LEGEND_ONE) or 0  # attacks, and defenses, of a full day in Legend League I
MAX_PLAUSIBLE_DELTA = FULL * RANKED_BATTLE_TROPHIES  # more than this between two reads isn't battles


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _noon(day: str) -> datetime:
    return datetime.fromisoformat(f"{day}T12:00:00+00:00")


def _plus(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def _monday(day: str) -> str:
    return ranked_week(_noon(day)).id


def _season_begins(day: str) -> bool:
    return game_season(_noon(day)).start == legend_day_bounds(_noon(day))[0]


def begin(day: str, before: int, legend: bool) -> int:
    """What ``day`` begins with after one that ended with ``before``. In Legend League I a season begins at
    5000 and Monday lifts whoever is below; in the leagues under it (not ``legend``) a week begins at 0."""
    if not legend:
        return 0 if day == _monday(day) or before >= LEGEND_ONE_LOWEST else before
    if _season_begins(day) or before < LEGEND_ONE_LOWEST:  # from a league below: promoted
        return LEGEND_RESET_TROPHIES
    return max(before, LEGEND_RESET_TROPHIES) if day == _monday(day) else before


def hides(day: str, start: int) -> bool:
    """Whether what the day before ``day`` ended with can't be told from what it began with."""
    return _season_begins(day) or (day == _monday(day) and start in (0, LEGEND_RESET_TROPHIES))


def shows(count: int, total: int, newest: Iterable[int]) -> bool:
    """Whether ``count`` is ``total``, or only behind: that total before the ``newest`` battles (what they
    changed, newest first)."""
    for change in newest:
        if count == total:
            return True
        total -= change
    return count == total


@dataclass(frozen=True)
class Read:
    """One read of a player, and the one before it (None at the first)."""

    tag: str
    league: str | None
    count: int
    now: datetime
    log: Sequence[Battle] | None = None  # the whole battle log; None: not read this time
    first_look: bool = False  # the log has nothing in common with what is stored (battlelog.starts_over)
    old_league: str | None = None
    old_count: int | None = None
    seen: datetime | None = None


@dataclass
class Fight:
    """A battle of a legend day: from the battle log, an auto defense ("autofill") or a guess (no type)."""

    kind: str
    trophies: int
    at: str  # ISO time
    battle_type: str | None = None
    stars: int | None = None
    id: int | None = None  # None: not stored yet
    after: int = 0  # the player's trophies after it
    battle: Battle | None = None  # only of a new one
    changed: bool = False

    @property
    def autofill(self) -> bool:
        return self.battle_type == "autofill"


class Days:
    """One player's legend days from some day on, with their battles: loaded, changed, then saved."""

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.fights: dict[str, list[Fight]] = defaultdict(list)
        self.start: dict[str, int] = {}
        self.counted: dict[str, int] = {}  # what the count says a day below Legend League I ended with
        self.promoted: set[str] = set()  # days that began with a promotion to Legend League I
        self.not_kept: dict[str, list[int]] = defaultdict(list)  # the log's defenses of days not stored
        self.unseen: dict[str, int] = {}  # what a day's battles brought that the log lost before its new ones
        self.keys: set[str] = set()  # of the battles stored from the log
        self._stored: dict[str, tuple[int, int | None]] = {}
        self._changed: set[str] = set()
        self._gone: list[int] = []

    @classmethod
    async def load(cls, db: Database, tag: str, since: str) -> Days:
        days = cls(tag)
        for r in await db.fetchall(
            "SELECT * FROM legend_events WHERE player_tag = ? AND legend_day >= ? ORDER BY occurred_at, id",
            (tag, since),
        ):
            days.fights[r["legend_day"]].append(
                Fight(
                    r["kind"],
                    r["trophies"],
                    r["occurred_at"],
                    r["battle_type"],
                    r["stars"],
                    r["id"],
                    r["trophies_after"],
                )
            )
            if r["battle_time"]:
                side = "A" if r["kind"] == "attack" else "D"
                days.keys.add(f"{r['battle_time']}|{side}|{r['opponent_tag']}")
        for r in await db.fetchall(
            "SELECT * FROM legend_days WHERE player_tag = ? AND legend_day >= ?", (tag, since)
        ):
            days.start[r["legend_day"]] = r["start_trophies"]
            days._stored[r["legend_day"]] = (r["start_trophies"], r["end_trophies"])
        rows = await db.fetchall(
            "SELECT legend_day FROM legend_promotions WHERE player_tag = ? AND legend_day >= ?", (tag, since)
        )
        days.promoted = {r["legend_day"] for r in rows}
        return days

    # ------------------------------------------------------------------ what a day adds up to

    def played(self, day: str, kind: str | None = None) -> list[Fight]:
        """The day's battles in order, without auto defenses."""
        return [f for f in self.fights[day] if not f.autofill and kind in (None, f.kind)]

    def net(self, day: str) -> int:
        return sum(f.trophies for f in self.fights[day])

    def played_out(self, day: str) -> int:
        """The trophies after the day's battles, before its auto defenses."""
        return self.start[day] + sum(f.trophies for f in self.played(day))

    def is_legend(self, day: str) -> bool:
        return self.start[day] >= LEGEND_ONE_LOWEST

    def end(self, day: str) -> int:
        end = self.start[day] + self.net(day)
        if self.is_legend(day):
            return end
        # Below Legend League I the count can know more than the rule, or stand still.
        return self.counted.get(day, max(end, (self._stored.get(day) or (0, 0))[1] or 0))

    def cap(self, day: str) -> int:
        """Attacks, and defenses, a Legend League I player gets that day: after a promotion 7, unless
        there were 8."""
        most = max(sum(f.kind == kind for f in self.fights[day]) for kind in ("attack", "defense"))
        return daily_attack_cap(LEGEND_ONE, first_day=day in self.promoted and most < FULL) or 0

    def missing(self, day: str) -> int:
        """Defenses the player didn't get that day."""
        return max(0, self.cap(day) - len(self.played(day, "defense")))

    def each(self, day: str) -> int | None:
        """What an auto defense of the day costs by the game's rule, or None without any defense."""
        before = _plus(day, -1)
        stored = [d for d in (before, day) if d in self.start]
        real = [f.trophies for d in stored for f in self.played(d, "defense") if f.battle_type != "ranked"]
        return auto_defense_trophies(real + (self.not_kept[before] if before not in stored else []))

    def by_rule(self, day: str, count: int | None = None) -> list[int]:
        """The day's auto defenses by the game's rule: none on a day without any battle. ``count``: what the
        player had right after them, which tells on a promotion day whether it had 7 or 8 defenses."""
        each = self.each(day) if self.played(day) else None
        if each is None:
            return []
        full = [each] * (FULL - len(self.played(day, "defense")))
        if day in self.promoted and count == self.played_out(day) + sum(full):
            return full
        return [each] * self.missing(day)

    def may_get_another(self, day: str, costs: Sequence[int]) -> bool:
        """Whether 7 defenses were enough on a promotion day, or the game still fills in an eighth."""
        real = len(self.played(day, "defense"))
        return day in self.promoted and not costs and real == FULL - 1

    def by_count(self, day: str, end: int) -> list[int] | None:
        """The day's auto defenses when it is known to have ended with ``end``: what the battles don't
        explain. None if they can't have cost that."""
        lost, missing, each = end - self.played_out(day), self.missing(day), self.each(day)
        if each and lost % each == 0 and 0 <= lost // each <= FULL - len(self.played(day, "defense")):
            return [each] * (lost // each)  # as many as the game filled in
        if lost == 0:
            return []
        return even_split(lost, missing) if -RANKED_BATTLE_TROPHIES * missing <= lost < 0 else None

    # ------------------------------------------------------------------ changes

    def set_start(self, day: str, trophies: int) -> None:
        self.start[day] = trophies
        self._changed.add(day)

    def set_end(self, day: str, count: int | None) -> None:
        """What a day below Legend League I ended with by the count; None: it adds up from its battles."""
        self.counted[day] = self.start[day] + self.net(day) if count is None else count
        self._changed.add(day)

    def add(self, b: Battle) -> Fight:
        fight = Fight(b.kind, rule_trophies(b) or 0, _iso(b.occurred_at), b.battle_type, b.stars, battle=b)
        self.keys.add(b.key)
        self._put(b.legend_day, fight)
        return fight

    def note(self, battles: Iterable[Battle]) -> None:
        """Keep the log's defenses of days that aren't stored in mind: they count for what the auto
        defenses of the day after cost."""
        for b in battles:
            if b.battle_type == "legend" and not b.attack:
                self.not_kept[b.legend_day].append(rule_trophies(b) or 0)

    def _put(self, day: str, fight: Fight) -> None:
        self.fights[day].append(fight)
        self.fights[day].sort(key=lambda f: (f.autofill, f.at, f.id is None, f.id or 0))
        self._changed.add(day)

    def remove(self, day: str, fight: Fight) -> None:
        self.fights[day].remove(fight)
        if fight.id is not None:
            self._gone.append(fight.id)
        self._changed.add(day)

    def reprice(self, day: str, fight: Fight, trophies: int) -> None:
        if fight.trophies != trophies:
            fight.trophies, fight.changed = trophies, True
            self._changed.add(day)

    def guess(self, day: str, change: int, at: datetime) -> bool:
        """Store battles for a trophy change the log doesn't explain. Not on a day that has them all."""
        kind = "attack" if change > 0 else "defense"
        worths = even_split(change, math.ceil(abs(change) / RANKED_BATTLE_TROPHIES))
        if len(self.played(day, kind)) + len(worths) > self.cap(day):
            return False
        for worth in worths:
            self._put(day, Fight(kind, worth, _iso(at)))
        return True

    def new_guesses(self) -> list[Fight]:
        return [
            f for fights in self.fights.values() for f in fights if f.battle_type is None and f.id is None
        ]

    def drop_guesses(self, day: str, new: Iterable[Fight]) -> None:
        """Take back what was guessed for the ``new`` battles, now that the log lists them, and for a side
        of the day that is complete without it."""
        for g in [f for f in self.fights[day] if f.battle_type is None]:
            listed = [f for f in self.played(day, g.kind) if f.battle_type is not None]
            if len(listed) >= self.cap(day) or any(f.at <= g.at for f in new):
                self.remove(day, g)

    def book(self, day: str, costs: Sequence[int]) -> None:
        """Make ``costs`` the day's auto defenses, after its last battle."""
        have = [f for f in self.fights[day] if f.autofill]
        reset = legend_day_bounds(_noon(day))[1]
        last = max((datetime.fromisoformat(f.at) for f in self.played(day)), default=reset)
        at = _iso(max(reset, last + timedelta(seconds=2)) - timedelta(seconds=1))
        for f in have[len(costs) :]:
            self.remove(day, f)
        for f, cost in zip(have, costs, strict=False):
            self.reprice(day, f, cost)
            if f.at < at:
                f.at, f.changed = at, True
                self._changed.add(day)
        for cost in costs[len(have) :]:
            self._put(day, Fight("defense", cost, at, "autofill"))
        self._changed.add(day)  # also without any: its rank may be from before the last battles

    # ------------------------------------------------------------------ storing

    async def save(self, db: Database, today: str) -> None:
        """Store what changed, and whatever of ``today`` isn't stored as it adds up."""
        for fight_id in self._gone:
            await db.execute("DELETE FROM legend_events WHERE id = ?", (fight_id,))
        for day in self.promoted:
            await db.execute(
                "INSERT OR IGNORE INTO legend_promotions (player_tag, legend_day) VALUES (?, ?)",
                (self.tag, day),
            )
        for day in sorted((self._changed | {today}) & self.start.keys()):
            await self._save_day(db, day)

    async def _save_day(self, db: Database, day: str) -> None:
        start, end = self.start[day], self.end(day)
        legend = any(f.battle_type == "legend" for f in self.fights[day])
        if legend and min(start, end) < LEGEND_ONE_LOWEST:
            log.warning("Left out %s's legend day %s: %d to %d can't be", self.tag, day, start, end)
            return
        season, total = game_season(_noon(day)).id, start
        for f in self.fights[day]:
            total += f.trophies + (self.unseen.pop(day, 0) if f.id is None else 0)
            moved, f.after = f.after != total, total
            if f.id is None:
                f.id = await self._insert(db, day, season, f)
            elif moved or f.changed:
                await db.execute(
                    "UPDATE legend_events SET trophies = ?, trophies_after = ?, occurred_at = ? WHERE id = ?",
                    (f.trophies, f.after, f.at, f.id),
                )
        if self._stored.get(day) != (start, end):
            await db.execute(
                "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (player_tag, legend_day) DO UPDATE SET "
                "start_trophies = excluded.start_trophies, end_trophies = excluded.end_trophies",
                (self.tag, day, season, start, end),
            )
            self._stored[day] = (start, end)
        if self.is_legend(day):
            await ranks.follow_day_end(db, self.tag, day, end)

    async def _insert(self, db: Database, day: str, season: str, f: Fight) -> int:
        b = f.battle
        return await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
            "trophies_after, occurred_at, battle_type, opponent_tag, opponent_name, opponent_th, "
            "stars, destruction, army_share_code, battle_time) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.tag,
                day,
                season,
                f.kind,
                f.trophies,
                f.after,
                f.at,
                f.battle_type,
                b.opponent_tag if b else None,
                b.opponent_name if b else None,
                b.opponent_th if b else None,
                b.stars if b else None,
                b.destruction if b else None,
                b.army_share_code if b else None,
                b.timestamp if b else None,
            ),
        )


# ------------------------------------------------------------------ following a player


async def follow(db: Database, read: Read, cursor: Cursor) -> tuple[Cursor, list[Fight]]:
    """Bring a player's stored days up to date with ``read``. Returns the cursor to go on with, and the
    battles to tell people about."""
    now, today, legend = read.now, legend_day_id(read.now), is_legend_one(read.league)
    if legend and read.count < LEGEND_ONE_LOWEST:
        return cursor, []  # a promotion that shows before its count, or a wrong answer
    unchanged = (read.count, read.league) == (read.old_count, read.old_league)
    if read.log is None and unchanged and read.seen and legend_day_id(read.seen) == today:
        return cursor, []
    if read.log is None and cursor.blank:
        return cursor, []
    tracked = is_tracked_ranked(read.league)
    if tracked and read.log is not None and (read.first_look or not is_tracked_ranked(read.old_league)):
        return await _first_look(db, read, cursor)

    yesterday = _plus(today, -1)
    last = cursor.settled_day or (legend_day_id(read.seen) if read.seen else yesterday)
    # Late battles count for the season they were fought in, also after it ended.
    season = game_season(min(_noon(last), now - LATE)).start.date().isoformat()
    listed = [b for b in read.log or () if b.ranked and max(season, cursor.first_day or "") <= b.legend_day]
    days = await Days.load(db, read.tag, _plus(min([last, yesterday, *(b.legend_day for b in listed)]), -1))
    days.note(read.log or ())
    if cursor.settled_day is None:
        last = _adopt(days, read, cursor, last)
        cursor = replace(cursor, settled_day=last)
    new = [(b.legend_day, days.add(b)) for b in sorted(listed, key=_when) if b.key not in days.keys]
    news = [f for _, f in new if read.seen and f.at > _iso(now - DAY)]
    if any(f.at < (cursor.pending_since or "") for f in news):
        cursor = replace(cursor, pending_since=None)  # explained: a change of the same size is a new one

    if not tracked:
        await days.save(db, today)
        return cursor, _stored(news)
    settled = last == today and today in days.start and days.is_legend(today) == legend
    confirmed = days.start[today] if settled else None
    for day in sorted({day for day, _ in new}, reverse=True):
        fights = [f for d, f in new if d == day]
        days.drop_guesses(day, fights)
        if cursor.first_look and _missed(days, read, cursor, day, fights):
            confirmed = days.start.get(today)
        elif day == yesterday:
            settled = False
        elif day < yesterday and day in days.start and days.is_legend(day):
            _refill(days, day, days.start.get(_plus(day, 1)))
    if not settled:
        base = min(last, yesterday)
        if base not in days.start:  # nothing to go on from
            return await _first_look(db, read, cursor) if read.log is not None else (cursor, [])
        cursor = _open(days, read, replace(cursor, settled_day=base), confirmed)
    if legend:
        if cursor.settled_day == today:
            cursor = _check(days, read, cursor)
    else:
        cursor = _count_week(days, read, cursor)
    if not read.log or any(b.unknown and b.occurred_at > now - LATE for b in read.log):
        news += days.new_guesses()  # the log won't tell more about them
    await days.save(db, today)
    return cursor, _stored(news)


def _stored(fights: Iterable[Fight]) -> list[Fight]:
    return [f for f in fights if f.id is not None]


def _when(b: Battle) -> str:
    return b.timestamp


def _adopt(days: Days, read: Read, cursor: Cursor, day: str) -> str:
    """The day to go on from for a player followed by a version that didn't note it: the one of the last
    read, or the one before while that read may still have shown its count."""
    seen, count, before = read.seen, read.old_count, _plus(day, -1)
    if seen is None or count is None:
        return day
    legend, week_begins, net = is_legend_one(read.old_league), day == _monday(day), days.net(day)
    if seen - legend_day_bounds(seen)[0] < LATE and before in days.start and (legend or week_begins):
        for guess in [f for f in days.fights[day] if f.battle_type is None]:  # of what the reset changed
            days.remove(day, guess)
        days.start.pop(day, None)
        return before
    if legend and days.start.get(day) == count - net:
        return day  # its battles explain the count, whatever change that version still carries
    if legend or day not in days.start:
        days.set_start(day, count - cursor.pending_delta - net)
    elif week_begins:
        days.set_start(day, 0)
    elif count < days.start[day] + net and not shows(count, days.start[day] + net, _newest(days, day, seen)):
        days.set_start(day, max(0, count - net))
    return day


def _newest(days: Days, day: str, now: datetime) -> list[int]:
    """What the day's battles changed that the count may not show yet, newest first."""
    since = _iso(now - LATE)
    return [f.trophies for f in reversed(days.played(day)) if f.battle_type and f.at >= since]


def _refill(days: Days, day: str, following: int | None) -> None:
    """Work out the auto defenses of an ended day again. ``following``: what the next one began with."""
    hidden = following is None or hides(_plus(day, 1), following)
    costs = None if hidden else days.by_count(day, following)
    days.book(day, days.by_rule(day) if costs is None else costs)


def _from_reset(days: Days, cursor: Cursor, day: str) -> bool:
    """Whether what ``day`` began with is certain from the first look on: the battles since lead there from
    what Monday's reset gave."""
    monday = _monday(day)
    if (cursor.first_day or day) > monday:
        return False
    return not days.is_legend(day) or days.start.get(monday) == LEGEND_RESET_TROPHIES


def _missed(days: Days, read: Read, cursor: Cursor, day: str, fights: list[Fight]) -> bool:
    """Battles fought before the first look but listed only now: the count had them then, so they move what
    their day began with. False if they are from later, or the count has only just got them."""
    looked = datetime.fromisoformat(cursor.first_look or _iso(read.now))
    if day not in days.start or not (cursor.first_day or "") <= day <= legend_day_id(looked):
        return False
    if any(f.at > _iso(looked - COUNTED) for f in fights) or _from_reset(days, cursor, day):
        return False
    net = days.net(day)
    if day == legend_day_id(read.now) and read.count == days.start[day] + net:
        return False
    end = days.start[day] + net - sum(f.trophies for f in fights)
    if any(f.autofill for f in days.fights[day]):
        days.book(day, days.by_rule(day))
    _move(days, read, day, end - days.start[day] - days.net(day), cursor.first_day or day)
    return True


def _move(days: Days, read: Read, day: str, by: int, first: str) -> None:
    """Move what ``day`` began with, and with it the days before that were worked out from it: back to
    ``first``, or to a reset that hides what was before."""
    start = None
    while day >= first:
        start = days.start.get(day)
        if start is not None:
            days.set_start(day, start + by)
        if day == _monday(day) and (start is None or hides(day, start)):
            return
        day = _plus(day, -1)
    if start is None or day not in days.start:
        return
    if not days.is_legend(day):
        if shows_day(read.log or (), _plus(day, 1)):  # battles the log lost were of this day, not the next
            days.set_end(day, max(days.played_out(day), start + by))
    elif days.end(day) == start:  # it was read off that start
        _refill(days, day, start + by)


# ------------------------------------------------------------------ a day begins


def _open(days: Days, read: Read, cursor: Cursor, confirmed: int | None) -> Cursor:
    """Work out what today began with from the last day that is certain (``cursor.settled_day``), and see
    whether the count agrees. ``confirmed``: what it began with before a late battle of yesterday came."""
    now, today, legend = read.now, legend_day_id(read.now), is_legend_one(read.league)
    reset = legend_day_bounds(now)[0]
    early = now - reset < LATE
    day = cursor.settled_day or _plus(today, -1)
    while (following := _plus(day, 1)) < today:  # days nobody read
        if days.is_legend(day):
            days.book(day, days.by_rule(day))
        still = legend if following >= _monday(today) else days.is_legend(day)
        days.set_start(following, begin(following, days.end(day), still))
        day = following

    net = days.net(today)
    done = replace(cursor, settled_day=today, pending_delta=0, pending_since=None)
    if not days.is_legend(day):
        last, before = days.end(day), _plus(day, -1)
        began = begin(day, days.end(before) if before in days.start else days.start[day], False)
        if began < days.start[day]:  # it stood in for battles that the log had lost by the first look
            days.set_end(day, last)
            days.set_start(day, began)
        start = begin(today, last, legend)
        days.set_start(today, start)
        old = read.count == last != start + net  # still last week's count
        return replace(done, settled_day=day) if old and start != last else done

    costs, after = days.by_rule(day, read.count - net), days.played_out(day)
    end = after + sum(costs)
    start = begin(today, end, legend)
    hidden = start != end
    newest = _newest(days, today, now)

    def settle(booked: Sequence[int], start: int) -> Cursor:
        days.book(day, booked)
        days.set_start(today, start)
        return done

    if start == confirmed or shows(read.count, start + net, newest):
        if early and days.may_get_another(day, costs):
            days.set_start(today, start)
            return replace(cursor, pending_delta=0, pending_since=None)
        return settle(costs, start)
    if not hidden:
        if _price_zero(days, day, read.count - start - net):
            return settle(costs, read.count - net)
        found = None if confirmed is None else days.by_count(day, confirmed)
        if found is not None and confirmed is not None:
            return settle(found, confirmed)
        fought = len(days.played(today))
        if fought and shows(read.count, after + net, newest[: fought - 1]):
            return settle([], after)  # it has a battle of today, but no auto defenses: there were none

    # The auto defenses of a day come before the next one's battles, whatever the count shows so far.
    shown = hidden or (early and bool(days.played(today)))
    days.book(day, costs if shown else [])
    days.set_start(today, start if shown else after)
    change = read.count - after - net
    if early and shows(read.count, after, _newest(days, day, now)):
        return replace(cursor, pending_delta=change, pending_since=None)
    cursor, since, waited = _wait(cursor, change, read)
    if not hidden and _miscounted(days, read, cursor, day, read.count - net - end, since):
        return settle(costs, read.count - net)
    if not waited:
        return cursor
    left = read.count - net
    ended = since - reset < NEXT_BATTLE  # what differs has been there since the reset
    if begin(today, left, legend) == left and (ended or not hidden):
        found = days.by_count(day, left)
        if found is None and ended and left > end:
            found = costs if days.guess(day, left - end, reset - timedelta(seconds=1)) else None
        if found is not None:
            return settle(found, left)
    if hidden or abs(left - start) <= abs(left - after):
        return settle(costs, start)
    return settle([], after)


def _wait(cursor: Cursor, change: int, read: Read) -> tuple[Cursor, datetime, bool]:
    """Note a change no battle explains: since when it is there, and whether the battle log had its time."""
    since = read.now
    if cursor.pending_since and cursor.pending_delta == change:
        since = datetime.fromisoformat(cursor.pending_since)
    waited = read.log is not None and read.now - since >= PENDING_TIMEOUT
    return replace(cursor, pending_delta=change, pending_since=_iso(since)), since, waited


def _price_zero(days: Days, day: str, off: int) -> bool:
    """Whether an attack of the day without a star brought the ``off`` trophies more: nothing but the count
    says what it's worth."""
    for f in reversed(days.played(day, "attack")):
        if off and f.battle_type == "legend" and f.stars == 0 and 0 <= f.trophies + off <= ZERO_STAR_MOST:
            days.reprice(day, f, f.trophies + off)
            return True
    return False


# ------------------------------------------------------------------ during a day


def _check(days: Days, read: Read, cursor: Cursor) -> Cursor:
    """Compare a Legend League I day with the count, and explain what differs."""
    now, today = read.now, legend_day_id(read.now)
    settled = replace(cursor, pending_delta=0, pending_since=None)
    net = days.net(today)
    off = read.count - days.start[today] - net
    if not off or _price_zero(days, today, off) or _reprice_fills(days, read, today, net):
        return settled
    if shows(read.count, days.start[today] + net, _newest(days, today, now)):
        return replace(cursor, pending_delta=off, pending_since=None)
    left = read.count - net
    possible = begin(today, left, True) == left
    if possible and abs(off) > MAX_PLAUSIBLE_DELTA:
        days.set_start(today, left)
        return settled
    cursor, since, waited = _wait(cursor, off, read)
    if _miscounted(days, read, cursor, today, off, since):
        return settled
    if not waited:
        return cursor
    if _reprice_fills(days, read, today, net, waited=True):
        return settled
    if not days.guess(legend_day_id(since), off, since) and possible:
        days.set_start(today, left)
    return settled


def _miscounted(days: Days, read: Read, cursor: Cursor, day: str, off: int, since: datetime) -> bool:
    """Whether the count was behind the newest battles of ``day`` at the first look, or ahead of the log,
    which is why it is ``off`` now, ``since`` some minutes: what the day began with moves by that."""
    if not cursor.first_look or read.log is None or read.now - since < COUNTED:
        return False
    known = [f.trophies for f in reversed(days.played(day)) if f.battle_type and f.at <= cursor.first_look]
    if abs(off) not in map(abs, accumulate(known)) or _from_reset(days, cursor, day):
        return False
    _move(days, read, day, off, cursor.first_day or day)
    return True


def _reprice_fills(days: Days, read: Read, today: str, net: int, *, waited: bool = False) -> bool:
    """Whether yesterday's auto defenses cost what the rule says after all: booked at a price the count
    seemed to show, before a battle listed since explained the rest, or not booked, as the count shows them
    only now. What may as well be one battle must have ``waited`` for the log."""
    day, late = _plus(today, -1), read.now - legend_day_bounds(read.now)[0] > LATE
    if (late and not waited) or day not in days.start or not days.is_legend(day):
        return False
    booked = [f.trophies for f in days.fights[day] if f.autofill]
    costs = days.by_rule(day)
    if booked == costs or (booked and len(booked) != len(costs)):
        return False
    if not booked and not waited and -sum(costs) <= RANKED_BATTLE_TROPHIES:
        return False
    start = begin(today, days.played_out(day) + sum(costs), True)
    if start + net != read.count or hides(today, start):  # behind a reset the count can't tell their price
        return False
    days.book(day, costs)
    days.set_start(today, start)
    return True


def _count_week(days: Days, read: Read, cursor: Cursor) -> Cursor:
    """End today with the count in a league below Legend League I, where it adds the week up: unless it is
    behind the battles, or still shows last week."""
    today = legend_day_id(read.now)
    if cursor.settled_day != today:
        days.set_end(today, None)
        return cursor
    settled = replace(cursor, pending_delta=0, pending_since=None)
    total = days.start[today] + days.net(today)
    off = read.count - total
    if shows(read.count, total, _newest(days, today, read.now)):
        days.set_end(today, None)
        return settled
    cursor, since, _ = _wait(cursor, off, read)
    if _miscounted(days, read, cursor, today, off, since):
        days.set_end(today, None)
        return settled
    low, late = off < -ZERO_STAR_MOST, read.now - since >= LATE
    if low and late:  # by now the count is right, whatever the battles say
        days.set_start(today, max(0, read.count - days.net(today)))
    days.set_end(today, None if low and not late else read.count)
    return cursor


# ------------------------------------------------------------------ the first look at a player


async def _first_look(db: Database, read: Read, cursor: Cursor) -> tuple[Cursor, list[Fight]]:
    """Work the days out from today's count back, as far as the battle log shows them in full: it keeps the
    last 16 attacks and as many defenses, so the oldest day is often cut. People are told of what wasn't
    stored yet, and of a new player's battles since the first look, if it had to wait for the reset."""
    now, today, legend = read.now, legend_day_id(read.now), is_legend_one(read.league)
    log_ = read.log or ()
    since = read.seen if is_tracked_ranked(read.old_league) else None
    looked = datetime.fromisoformat(cursor.first_look) if cursor.first_look else None
    if cursor.settled_day and since:  # the player may have been read all the time, only not the log
        since = min(since, now - DAY)
        since = max(since, looked or since)
    elif looked:
        since = looked
    if now - legend_day_bounds(now)[0] < RESET_SHOWN:
        return Cursor(first_look=_iso(since or now)), []
    lowest = game_season(now).start.date().isoformat()
    if since:
        lowest = min(lowest, legend_day_id(since))  # it may have been in the season before
    if read.old_league and not is_tracked_ranked(read.old_league):  # not a league that is followed
        lowest = max(lowest, _monday(today))
    days = await Days.load(db, read.tag, _plus(lowest, -1))
    if cursor.settled_day:  # the days after it were worked out without the battles that are listed now
        days.start = {day: start for day, start in days.start.items() if day <= cursor.settled_day}
    days.note(log_)
    before = [b for b in log_ if b.ranked and b.legend_day < _monday(today)]
    if legend and before and all(b.battle_type == "ranked" for b in before):
        days.promoted.add(_monday(today))
    ranked = await _ranked_ends(db, read.tag, lowest, log_)
    for b in sorted(log_, key=_when):
        if b.ranked and b.legend_day == today and b.key not in days.keys:
            days.add(b)
    net, left = days.net(today), read.count - days.net(today)
    if legend:
        start = left if begin(today, left, True) == left else LEGEND_RESET_TROPHIES
        reset = LEGEND_RESET_TROPHIES if hides(today, LEGEND_RESET_TROPHIES) else None
        for sure in (reset, _from_ranking(log_, ranked, today)):
            if sure is None:
                continue
            if shows(read.count, sure + net, _newest(days, today, now)) or _price_zero(
                days, today, read.count - sure - net
            ):
                start = sure  # the count is only behind
    else:
        start, monday = max(0, left), _monday(today)
        whole = _whole_since(log_, monday)
        week = sum(rule_trophies(b) or 0 for b in log_ if b.ranked and monday <= b.legend_day < today)
        if whole and today != monday and left - week > RANKED_BATTLE_TROPHIES:
            whole, lowest = False, today  # more than a battle not listed yet: the log misses some
        elif whole and (today == monday or abs(left - week) > ZERO_STAR_MOST):
            start = week  # the count is behind the log, or ahead of it
    days.set_start(today, start)
    first = _look_back(days, log_, ranked, today, lowest)
    if not legend and whole:
        first = min(first, monday)
    cursor = replace(
        cursor, settled_day=today, first_day=first, first_look=_iso(now), pending_delta=0, pending_since=None
    )
    cursor = _check(days, read, cursor) if legend else _count_week(days, read, cursor)
    await days.save(db, today)
    new = [f for day in sorted(days.fights) for f in days.played(day) if f.battle]
    return cursor, _stored(f for f in new if since and f.at > _iso(max(since, now - DAY)))


async def _ranked_ends(db: Database, tag: str, since: str, battles: Sequence[Battle]) -> dict[str, int]:
    """What ClashHero's own ranking read just before the reset of each day since ``since``, before the auto
    defenses. Not for a day with battles it may have missed."""
    rows = await db.fetchall(
        "SELECT legend_day, COALESCE(before_reset, trophies) AS trophies FROM legend_day_full_ranks "
        "WHERE player_tag = ? AND legend_day >= ?",
        (tag, since),
    )
    late = {
        b.legend_day
        for b in battles
        if b.ranked and legend_day_bounds(_noon(b.legend_day))[1] - b.occurred_at < RANKING_MISSES
    }
    return {r["legend_day"]: r["trophies"] for r in rows if r["legend_day"] not in late}


def _from_ranking(battles: Sequence[Battle], ranked: dict[str, int], today: str) -> int | None:
    """What today began with by ClashHero's own ranking of yesterday."""
    day, days = _plus(today, -1), Days("")
    if day not in ranked or not shows_day(battles, day):
        return None
    days.note(battles)
    if not _work_back(days, battles, day, None, ranked[day]):
        return None
    return begin(today, days.end(day), True)


def _whole_since(battles: Sequence[Battle], day: str) -> bool:
    return log_reaches(battles, legend_day_bounds(_noon(day))[0] + BATTLE_OVERRUN, len(battles))


def _add(days: Days, battles: Iterable[Battle], day: str) -> list[Fight]:
    """Add the log's battles of a day that aren't stored yet."""
    listed = [b for b in battles if b.ranked and b.legend_day == day and b.key not in days.keys]
    return [days.add(b) for b in sorted(listed, key=_when)]


def _look_back(days: Days, battles: Sequence[Battle], ranked: dict[str, int], day: str, lowest: str) -> str:
    """Add the days before ``day``, newest first, as long as the battle log shows them in full and it is
    known what they ended with, and what it still has of the last day followed before. Returns the first day
    that was worked out here."""
    first = day
    end = None if hides(day, days.start[day]) else days.start[day]
    oldest = min((b.legend_day for b in battles if b.ranked), default=day)
    while (day := _plus(day, -1)) >= max(lowest, oldest):
        types = {b.battle_type for b in battles if b.ranked and b.legend_day == day}
        whole = shows_day(battles, day)
        if day in days.start:  # the player was followed before: what it began with stays
            if whole or _completes(days, battles, day, ranked.get(day)):
                days.drop_guesses(day, _add(days, battles, day))
                if days.is_legend(day):
                    _refill(days, day, end)
            elif not days.is_legend(day):
                _add(days, battles, day)
                if end is not None and end > days.end(day) and shows_day(battles, _plus(day, 1)):
                    days.set_end(day, end)  # the lost ones were of this day
                days.unseen[day] = days.end(day) - days.start[day] - days.net(day)
            return first
        if not types:
            end = ranked.get(day) if end is None else end
        elif "legend" in types:
            if not whole or not _work_back(days, battles, day, end, ranked.get(day)):
                return first
            first, end = day, days.start[day]
        elif _whole_since(battles, _monday(day)):
            first, day, end = _add_week(days, battles, day), _monday(day), 0
        elif end is not None and whole:
            _add(days, battles, day)
            start = end - days.net(day)
            if start < 0:  # the count doesn't have them all
                return first
            days.set_start(day, start)
            first, end = day, start
        else:
            return first
        if end is not None and hides(day, end):
            end = None
    return first


def _completes(days: Days, battles: Sequence[Battle], day: str, known: int | None) -> bool:
    """Whether the battle log has all of a day's battles that aren't stored: each side goes back to a stored
    one or fills the day up, or they lead to what the ranking read before the auto defenses (``known``)."""
    new = [b for b in battles if b.ranked and b.legend_day == day and b.key not in days.keys]
    if known == days.played_out(day) + sum(rule_trophies(b) or 0 for b in new):
        return True
    for kind in ("attack", "defense"):
        stored = [datetime.fromisoformat(f.at) for f in days.played(day, kind) if f.battle_type]
        if days.is_legend(day) and len(stored) + sum(b.kind == kind for b in new) >= days.cap(day):
            continue
        last = max(stored, default=legend_day_bounds(_noon(day))[0] + BATTLE_OVERRUN)
        side = [b for b in battles if b.kind == kind or not b.ranked]
        if not log_reaches(side, last + timedelta(seconds=1), len(battles)):
            return False
    return True


def _add_week(days: Days, battles: Sequence[Battle], last: str) -> str:
    """Add a week below Legend League I up to its day ``last``, from the 0 it began with."""
    day = first = _monday(last)
    total = 0
    while day <= last:
        if _add(days, battles, day):
            days.set_start(day, total)
            total = days.end(day)
        day = _plus(day, 1)
    return first


def _work_back(days: Days, battles: Sequence[Battle], day: str, end: int | None, known: int | None) -> bool:
    """Add a Legend League I day the battle log shows in full, from what it ended with (``end``) or what the
    ranking read before its auto defenses (``known``). False if that doesn't tell what it began with."""
    before = _plus(day, -1)
    _add(days, battles, day)
    net = days.net(day)
    costs, days.start[day] = None, (known or 0) - net
    if known is not None and end is not None:
        costs = days.by_count(day, end)
    known_before = before in days.start or shows_day(battles, before, defenses=True)
    if costs is None and (known_before or not days.missing(day)):
        costs = days.by_rule(day)
    if costs is not None and (end is not None or known is not None):
        start = (known if end is None else end - sum(costs)) - net
        if hides(day, LEGEND_RESET_TROPHIES) and _price_zero(days, day, start - LEGEND_RESET_TROPHIES):
            start = LEGEND_RESET_TROPHIES
        if begin(day, start, True) == start:
            days.book(day, costs)
            days.set_start(day, start)
            return True
    days.start.pop(day, None)
    return False
