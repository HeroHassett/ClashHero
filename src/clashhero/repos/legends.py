"""Queries and pure aggregation helpers for legend tracking."""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from clashhero.db.database import Database, Row
from clashhero.repos import ranks
from clashhero.repos.capital import counted_since
from clashhero.repos.stats import in_clan_at, members_now, seen_in_clan
from clashhero.services.battlelog import LOG_BATTLES_PER_SIDE, Battle, Cursor, known_opponent, rule_trophies
from clashhero.services.legend_days import begin
from clashhero.utils.ranked import (
    LEGEND_ONE,
    LEGEND_ONE_LOWEST,
    LEGEND_RESET_TROPHIES,
    auto_defense_trophies,
    daily_attack_cap,
    is_legend_one,
    is_tracked_ranked,
    trophy_order,
    weekly_attack_cap,
)
from clashhero.utils.seasons import (
    Window,
    game_season,
    in_ranked_week,
    legend_day_bounds,
    legend_day_id,
    ranked_week,
    season_by_id,
    season_for_date,
)

BATTLES_PER_DAY = 8
MAX_HIT = 40
BOARD_LIMIT = 50


# ------------------------------------------------------------------ pure aggregation


def _col(row: Any, key: str) -> Any:
    """``row[key]`` for sqlite rows and dicts, None when the column is absent."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


@dataclass(frozen=True)
class Hit:
    """One ranked battle. The opponent/stars/destruction/army fields are only set for battles read
    from the battle log; battles inferred from trophy changes carry just the trophies."""

    kind: str  # attack | defense
    trophies: int
    occurred_at: str | None = None
    event_id: int | None = None
    opponent_tag: str | None = None
    opponent_name: str | None = None
    opponent_th: int | None = None
    stars: int | None = None
    destruction: int | None = None
    army_share_code: str | None = None
    autofill: bool = False  # a defense the game filled in at the daily reset (no real battle)
    battle_type: str | None = None  # legend | ranked | autofill; None when inferred from trophies
    estimated: bool = False  # an auto defense whose cost isn't certain (see live_day_stats)

    @property
    def detailed(self) -> bool:
        return self.stars is not None

    @property
    def triple(self) -> bool:
        """3 stars; for battles without star data, a max-trophy attack is the best proxy."""
        return self.stars == 3 if self.stars is not None else self.trophies >= MAX_HIT

    @classmethod
    def from_row(cls, r: Any) -> Hit:
        tag, name, town_hall = known_opponent(
            _col(r, "opponent_tag"), _col(r, "opponent_name"), _col(r, "opponent_th")
        )
        return cls(
            kind=r["kind"],
            trophies=r["trophies"],
            occurred_at=_col(r, "occurred_at"),
            event_id=_col(r, "id"),
            opponent_tag=tag,
            opponent_name=name,
            opponent_th=town_hall,
            stars=_col(r, "stars"),
            destruction=_col(r, "destruction"),
            army_share_code=_col(r, "army_share_code"),
            autofill=_col(r, "battle_type") == "autofill",
            battle_type=_col(r, "battle_type"),
        )


def has_details(hits: Iterable[Hit]) -> bool:
    return any(h.detailed for h in hits)


@dataclass
class DayStats:
    player_tag: str
    attacks: list[int] = field(default_factory=list)  # trophy gains, chronological
    defenses: list[int] = field(default_factory=list)  # trophy losses (negative), chronological
    cap: int | None = BATTLES_PER_DAY  # daily attack/defense cap; None for tiers without one
    attack_hits: list[Hit] = field(default_factory=list)  # same battles as ``attacks``, with details
    defense_hits: list[Hit] = field(default_factory=list)
    weekly: bool = False  # a day below Legend League I, where defenses gain trophies
    tracked: bool = True  # False for a day nobody recorded: that there are no battles means nothing
    partial: bool = False  # read from a battle log that has lost some of the day's battles

    @property
    def fought(self) -> int:
        """How many battles there were, without the auto defenses."""
        return sum(not h.autofill for h in (*self.hits("attack"), *self.hits("defense")))

    def hits(self, kind: str) -> list[Hit]:
        """Battles of ``kind`` with whatever details are known (trophies only when built from
        bare trophy lists)."""
        values, hits = (
            (self.attacks, self.attack_hits) if kind == "attack" else (self.defenses, self.defense_hits)
        )
        if len(hits) == len(values):
            return hits
        return [Hit(kind, v) for v in values]

    @property
    def battle_types(self) -> list[str | None]:
        return [h.battle_type for h in (*self.attack_hits, *self.defense_hits)]

    @property
    def triples(self) -> int:
        return sum(1 for h in self.hits("attack") if h.triple)

    @property
    def detailed(self) -> bool:
        return has_details(self.hits("attack")) or has_details(self.hits("defense"))

    @property
    def offense(self) -> int:
        return sum(self.attacks)

    @property
    def defense(self) -> int:
        return sum(self.defenses)

    @property
    def net(self) -> int:
        return self.offense + self.defense

    @property
    def attacks_left(self) -> int | None:
        return None if self.cap is None else max(0, self.cap - len(self.attacks))

    @property
    def defenses_left(self) -> int | None:
        return None if self.cap is None else max(0, self.cap - len(self.defenses))


def aggregate_day(rows: Iterable[Any]) -> dict[str, DayStats]:
    """Group legend_events rows (ordered by occurred_at) into per-player DayStats."""
    out: dict[str, DayStats] = {}
    for r in rows:
        s = out.setdefault(r["player_tag"], DayStats(r["player_tag"]))
        hit = Hit.from_row(r)
        if hit.kind == "attack":
            s.attacks.append(hit.trophies)
            s.attack_hits.append(hit)
        else:
            s.defenses.append(hit.trophies)
            s.defense_hits.append(hit)
    return out


def live_day_stats(
    player_tag: str,
    battles: Iterable[Battle],
    day: str,
    cap: int | None = BATTLES_PER_DAY,
    *,
    ended: bool = False,
    lost: int | None = None,
    certain: bool = True,
) -> DayStats:
    """A legend day read straight from a battle log, for a player ClashHero doesn't track: the
    ranked battles of ``day``, oldest first, with their trophies from the stars/destruction rule
    (0 where the rule can't tell: a 0-star Legend I attack). Nothing is stored. With
    ``ended`` (the day is over) and a daily ``cap`` (Legend I), the defenses the game auto-filled
    at the reset follow: the log doesn't list them. ``lost``: the trophies that went at the reset,
    their exact cost if the count was ``certain``; without it they cost what the rule says."""
    battles = list(battles)
    stats = DayStats(player_tag, cap=cap, weekly=cap is None)
    for b in sorted((b for b in battles if b.ranked and b.legend_day == day), key=lambda b: b.timestamp):
        tag, name, town_hall = known_opponent(b.opponent_tag, b.opponent_name, b.opponent_th)
        hit = Hit(
            kind=b.kind,
            trophies=rule_trophies(b) or 0,
            occurred_at=b.occurred_at.isoformat(),
            opponent_tag=tag,
            opponent_name=name,
            opponent_th=town_hall,
            stars=b.stars,
            destruction=b.destruction,
            army_share_code=b.army_share_code,
            battle_type=b.battle_type,
        )
        if hit.kind == "attack":
            stats.attacks.append(hit.trophies)
            stats.attack_hits.append(hit)
        else:
            stats.defenses.append(hit.trophies)
            stats.defense_hits.append(hit)
    if ended and cap and (stats.attacks or stats.defenses) and len(stats.defenses) < cap:
        _fill_defenses(stats, battles, day, cap - len(stats.defenses), lost, certain)
    return stats


def _fill_defenses(
    stats: DayStats, battles: Sequence[Battle], day: str, missing: int, lost: int | None, certain: bool
) -> None:
    """Add the auto defenses the game filled at ``day``'s reset, each at its share of what they ``lost``
    (nothing when the game charged none). When that isn't known or can't be right, each is estimated at
    the rule's average of the day's and the day before's defenses, as many as the log still has."""
    if lost == 0 and certain:
        return
    known = lost is not None and -MAX_HIT * missing <= lost < 0 and lost % missing == 0
    if known:
        each = lost // missing
    else:
        before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        each = auto_defense_trophies(
            [
                rule_trophies(b) or 0  # a held defense counts, as 0
                for b in battles
                if b.battle_type == "legend" and b.kind == "defense" and b.legend_day in (before, day)
            ]
        )
        if each is None:
            return
    at = legend_day_bounds(datetime.fromisoformat(f"{day}T12:00:00+00:00"))[1] - timedelta(seconds=1)
    hit = Hit(
        "defense",
        each,
        at.isoformat(),
        autofill=True,
        battle_type="autofill",
        estimated=not (known and certain),
    )
    stats.defenses += [each] * missing
    stats.defense_hits += [hit] * missing


# ------------------------------------------------------------------ one-hour reminders

REMINDER_LEAD = timedelta(hours=1)  # reminders go out this long before the day (or week) ends
REMINDER_GRACE = timedelta(minutes=55)  # ... or late, after trouble: while there's time for an attack


@dataclass(frozen=True)
class ReminderWindow:
    period: str  # the legend day (Legend I) or the ranked week's start, YYYY-MM-DD
    ends_at: datetime
    weekly: bool  # tiers below Legend I count attacks per weekly tournament


def _reminder_period(now: datetime, league: str | None) -> ReminderWindow | None:
    """The period at ``now`` that a league's players are reminded of, or None. Legend I attacks reset
    daily (05:00 UTC), the tracked tiers below it weekly (Monday 05:00 UTC)."""
    if not is_tracked_ranked(league):
        return None
    if is_legend_one(league):
        start, end = legend_day_bounds(now)
        return ReminderWindow(start.date().isoformat(), end, weekly=False)
    if weekly_attack_cap(league):
        week = ranked_week(now)
        return ReminderWindow(week.id, week.end, weekly=True)
    return None


def reminder_window(now: datetime, league: str | None) -> ReminderWindow | None:
    """The period a one-hour reminder is due for at ``now``, or None: from an hour before the reset until
    5 minutes before it."""
    window = _reminder_period(now, league)
    if window is None:
        return None
    left = window.ends_at - now
    return window if REMINDER_LEAD - REMINDER_GRACE < left <= REMINDER_LEAD else None


def next_reminder(now: datetime, league: str | None, *, sent: bool = False) -> datetime | None:
    """When the one-hour reminder comes next (``now`` while one is due, unless it was ``sent`` already), or
    None in a league without one."""
    window = _reminder_period(now, league)
    if window is None:
        return None
    if not sent and reminder_window(now, league):
        return now
    at = window.ends_at - REMINDER_LEAD
    return at if now < at else at + timedelta(days=7 if window.weekly else 1)


@dataclass
class SeasonDay:
    day: str
    start: int | None
    end: int | None
    stats: DayStats
    about: int | None = None  # as of a WeekDay


@dataclass
class SeasonSummary:
    days: list[SeasonDay]

    @property
    def all_attacks(self) -> list[int]:
        return [a for d in self.days for a in d.stats.attacks]

    @property
    def all_defenses(self) -> list[int]:
        return [x for d in self.days for x in d.stats.defenses]

    @property
    def avg_offense(self) -> float:
        a = self.all_attacks
        return sum(a) / len(a) if a else 0.0

    @property
    def avg_defense(self) -> float:
        d = self.all_defenses
        return sum(d) / len(d) if d else 0.0

    @property
    def attack_hits(self) -> list[Hit]:
        return [h for d in self.days for h in d.stats.hits("attack")]

    @property
    def defense_hits(self) -> list[Hit]:
        return [h for d in self.days for h in d.stats.hits("defense")]

    @property
    def triple_rate(self) -> float:
        """Share of 3-star attacks. Attacks without star data (inferred from trophy changes) count
        as triples when they gained the max trophies."""
        a = self.attack_hits
        return sum(1 for h in a if h.triple) / len(a) if a else 0.0

    @property
    def estimated_triples(self) -> int:
        """Attacks in ``triple_rate`` judged by trophies because star data is missing."""
        return sum(1 for h in self.attack_hits if not h.detailed)

    @staticmethod
    def _avg_stars(hits: list[Hit]) -> float | None:
        known = [h.stars for h in hits if h.stars is not None]
        return sum(known) / len(known) if known else None

    @property
    def avg_attack_stars(self) -> float | None:
        return self._avg_stars(self.attack_hits)

    @property
    def avg_defense_stars(self) -> float | None:
        """Average stars opponents took on defense (battle-log data only)."""
        return self._avg_stars(self.defense_hits)

    @property
    def avg_defense_per_day(self) -> float:
        days = [d for d in self.days if d.stats.defenses]
        return sum(d.stats.defense for d in days) / len(days) if days else 0.0


def build_season(day_rows: Sequence[Any], event_rows: Sequence[Any]) -> SeasonSummary:
    """Combine legend_days rows and legend_events rows for one player into per-day records."""
    by_day: dict[str, list[Any]] = {}
    for e in event_rows:
        by_day.setdefault(e["legend_day"], []).append(e)
    starts = {r["legend_day"]: r for r in day_rows}
    days = sorted(set(by_day) | set(starts))
    out = []
    for d in days:
        evs = by_day.get(d, [])
        r = starts.get(d)
        tag = evs[0]["player_tag"] if evs else r["player_tag"]
        stats = aggregate_day(evs).get(tag, DayStats(tag))
        out.append(SeasonDay(d, r["start_trophies"] if r else None, r["end_trophies"] if r else None, stats))
    return SeasonSummary(out)


@dataclass
class BoardEntry:
    player_tag: str
    name: str
    town_hall: int | None
    trophies: int
    stats: DayStats
    league: str | None = None


def sort_board(entries: Iterable[BoardEntry]) -> list[BoardEntry]:
    """Highest league first, then trophies; ties broken by today's net, then name."""
    return sorted(entries, key=lambda e: (*trophy_order(e.league, e.trophies), -e.stats.net, e.name.lower()))


# ------------------------------------------------------------------ subscriptions


async def add_subscription(
    db: Database,
    *,
    guild_id: int | None,
    user_id: int,
    player_tag: str,
    channel_id: int = 0,
    attacks: bool = True,
    defenses: bool = True,
    ping_role_id: int | None = None,
    reminder: bool = False,
    created_by: int,
) -> int:
    await db.execute(
        "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, channel_id, attacks, "
        "defenses, ping_role_id, day_end_reminder, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (player_tag, user_id, channel_id) DO UPDATE SET attacks = excluded.attacks, "
        "defenses = excluded.defenses, ping_role_id = excluded.ping_role_id, "
        "day_end_reminder = excluded.day_end_reminder",
        (
            guild_id,
            user_id,
            player_tag,
            channel_id,
            int(attacks),
            int(defenses),
            ping_role_id,
            int(reminder),
            created_by,
        ),
    )
    return await db.fetchval(
        "SELECT id FROM legend_subscriptions WHERE player_tag = ? AND user_id = ? AND channel_id = ?",
        (player_tag, user_id, channel_id),
    )


async def get_subscription(db: Database, sub_id: int) -> Row | None:
    return await db.fetchone("SELECT * FROM legend_subscriptions WHERE id = ?", (sub_id,))


async def update_subscription(db: Database, sub_id: int, **fields: Any) -> None:
    allowed = {"attacks", "defenses", "ping_role_id", "channel_id", "day_end_reminder"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    await db.execute(f"UPDATE legend_subscriptions SET {sets} WHERE id = ?", (*fields.values(), sub_id))


async def delete_subscription(db: Database, sub_id: int) -> None:
    await db.execute("DELETE FROM legend_subscriptions WHERE id = ?", (sub_id,))


async def subscriptions_for_player(db: Database, player_tag: str) -> list[Row]:
    return await db.fetchall("SELECT * FROM legend_subscriptions WHERE player_tag = ?", (player_tag,))


async def reminder_subscriptions(db: Database) -> list[Row]:
    """Subscriptions with the one-hour reminder on, with the player's stored name and league."""
    return await db.fetchall(
        "SELECT s.*, p.name, p.league FROM legend_subscriptions s "
        "LEFT JOIN players p ON p.player_tag = s.player_tag WHERE s.day_end_reminder = 1 ORDER BY s.id"
    )


async def reminder_sent(db: Database, sub_id: int, period: str) -> bool:
    """Whether the player's reminder went out where this alert goes. In a channel it's one for all alerts."""
    return bool(
        await db.fetchval(
            "SELECT 1 FROM legend_subscriptions me JOIN legend_subscriptions s ON s.id = me.id "
            "OR (s.player_tag = me.player_tag AND s.channel_id = me.channel_id AND s.channel_id != 0) "
            "JOIN legend_reminders_sent r ON r.sub_id = s.id AND r.period = ? WHERE me.id = ?",
            (period, sub_id),
        )
    )


async def mark_reminder_sent(db: Database, sub_id: int, period: str) -> None:
    await db.execute(
        "INSERT OR IGNORE INTO legend_reminders_sent (sub_id, period) VALUES (?, ?)", (sub_id, period)
    )


async def unmark_reminder_sent(db: Database, sub_id: int, period: str) -> None:
    """It didn't go out after all: it's due again."""
    await db.execute("DELETE FROM legend_reminders_sent WHERE sub_id = ? AND period = ?", (sub_id, period))


async def list_subscriptions(
    db: Database, *, user_id: int | None = None, guild_id: int | None = None
) -> list[Row]:
    """Subscriptions owned by ``user_id`` and/or posting in ``guild_id``'s channels (OR'd together).
    An alert to somebody's DMs is only theirs, not the server's they set it up in."""
    conds, params = [], []
    if user_id is not None:
        conds.append("s.user_id = ?")
        params.append(user_id)
    if guild_id is not None:
        conds.append("(s.guild_id = ? AND s.channel_id != 0)")
        params.append(guild_id)
    where = " OR ".join(conds) or "1"
    return await db.fetchall(
        "SELECT s.*, p.name, p.league FROM legend_subscriptions s "
        f"LEFT JOIN players p ON p.player_tag = s.player_tag WHERE {where} ORDER BY s.id",
        params,
    )


# ------------------------------------------------------------------ board players


async def board_add(db: Database, guild_id: int, tags: Iterable[str]) -> int:
    """Add tags, respecting BOARD_LIMIT. Returns how many were added."""
    existing = set(await board_tags(db, guild_id))
    room = BOARD_LIMIT - len(existing)
    new = [t for t in dict.fromkeys(tags) if t not in existing][: max(0, room)]
    await db.executemany(
        "INSERT OR IGNORE INTO legend_board_players (guild_id, player_tag) VALUES (?, ?)",
        [(guild_id, t) for t in new],
    )
    return len(new)


async def board_remove(db: Database, guild_id: int, tag: str) -> bool:
    n = await db.execute_rowcount(
        "DELETE FROM legend_board_players WHERE guild_id = ? AND player_tag = ?", (guild_id, tag)
    )
    return n > 0


async def board_clear(db: Database, guild_id: int) -> None:
    await db.execute("DELETE FROM legend_board_players WHERE guild_id = ?", (guild_id,))


async def board_tags(db: Database, guild_id: int) -> list[str]:
    rows = await db.fetchall(
        "SELECT player_tag FROM legend_board_players WHERE guild_id = ? ORDER BY added_at",
        (guild_id,),
    )
    return [r["player_tag"] for r in rows]


async def all_tracked_tags(db: Database) -> set[str]:
    rows = await db.fetchall(
        "SELECT player_tag FROM legend_subscriptions UNION SELECT player_tag FROM legend_board_players"
    )
    return {r["player_tag"] for r in rows}


# ------------------------------------------------------------------ event reads


async def day_events(db: Database, legend_day: str, tags: Sequence[str] | None = None) -> list[Row]:
    sql = "SELECT * FROM legend_events WHERE legend_day = ?"
    params: list[Any] = [legend_day]
    if tags is not None:
        if not tags:
            return []
        sql += f" AND player_tag IN ({','.join('?' * len(tags))})"
        params.extend(tags)
    return await db.fetchall(sql + " ORDER BY occurred_at, id", params)


async def get_battle(db: Database, event_id: int) -> Row | None:
    """A legend_events row with the tracked player's name (``player_name``), or None."""
    return await db.fetchone(
        "SELECT e.*, p.name AS player_name FROM legend_events e "
        "LEFT JOIN players p ON p.player_tag = e.player_tag WHERE e.id = ?",
        (event_id,),
    )


async def player_league(db: Database, player_tag: str, legend_day: str | None = None) -> str | None:
    """The player's league now, or on ``legend_day``, as far as it's known: the one they were last read in,
    but Legend League I when a nightly ranking has them after that, as nobody else is in it."""
    return await db.fetchval(
        "SELECT CASE WHEN EXISTS (SELECT 1 FROM legend_day_full_ranks r WHERE r.player_tag = ?1 "
        "AND r.legend_day >= COALESCE(date(p.updated_at, '-5 hours'), '') "
        "AND r.legend_day <= COALESCE(?2, r.legend_day)) THEN ?3 ELSE p.league END "
        "FROM (SELECT 1) LEFT JOIN players p ON p.player_tag = ?1",
        (player_tag, legend_day, LEGEND_ONE),
    )


@dataclass
class WeekDay:
    """A player's legend day: the trophies it began and ended with, None when nobody knows. ``about``: what
    it ended with more or less, when that isn't certain."""

    day: str
    start: int | None
    end: int | None
    stats: DayStats
    about: int | None = None


async def week_days(db: Database, player_tag: str, week_start: datetime) -> list[WeekDay]:
    """The 7 legend days of the ranked week starting at ``week_start`` (Monday 05:00 UTC)."""
    kind = await day_kind(db, player_tag, week_start.date().isoformat())
    out = []
    for i in range(7):
        day = (week_start + timedelta(days=i)).date().isoformat()
        start, end = await day_trophies(db, player_tag, day)
        out.append(WeekDay(day, start, end, await day_stats(db, player_tag, day, kind)))
    return out


async def stored_after(db: Database, player_tag: str, week: Window) -> bool:
    """Whether the last battles of a ranked ``week`` were only stored by a read after it, with the count of
    that moment: it stored the first ones of a later week right behind them."""
    after = week.end.date().isoformat()
    return bool(
        await db.fetchval(
            "SELECT 1 FROM legend_events a JOIN legend_events b ON b.id = a.id + 1 "
            "AND b.player_tag = a.player_tag AND b.trophies_after = a.trophies_after "
            "WHERE a.player_tag = ? AND a.legend_day >= ? AND a.legend_day < ? AND b.legend_day >= ?",
            (player_tag, week.id, after, after),
        )
    )


async def log_was_full(db: Database, player_tag: str, week: Window) -> bool:
    """Whether the read after a ranked ``week`` that stored the last battles of it can have found only a part:
    the battle log keeps the last 16 attacks and as many defenses, and one side was full of battles since that
    week began. They were stored in a row, with the count of that moment."""
    return bool(
        await db.fetchval(
            "WITH stored AS (SELECT id, kind, legend_day, trophies_after AS count, "
            "id - ROW_NUMBER() OVER (ORDER BY id) AS read FROM legend_events "
            "WHERE player_tag = ? AND legend_day >= ?) SELECT 1 FROM stored WHERE (read, count) = "
            "(SELECT read, count FROM stored WHERE legend_day < ? ORDER BY id DESC LIMIT 1) "
            "GROUP BY kind HAVING COUNT(*) >= ?",
            (player_tag, week.id, week.end.date().isoformat(), LOG_BATTLES_PER_SIDE),
        )
    )


async def first_legend_days(db: Database, legend_day: str, tags: Sequence[str]) -> set[str]:
    """Players whose first Legend I day after promotion is ``legend_day``."""
    if not tags:
        return set()
    rows = await db.fetchall(
        "SELECT player_tag FROM legend_promotions WHERE legend_day = ? "
        f"AND player_tag IN ({','.join('?' * len(tags))})",
        (legend_day, *tags),
    )
    return {r["player_tag"] for r in rows}


async def short_days(db: Database, legend_day: str, tags: Sequence[str]) -> set[str]:
    """Players who get 7 attacks and defenses on ``legend_day``, not 8: their first Legend I day, unless
    they have 8 of either (the game doesn't always shorten it)."""
    first = await first_legend_days(db, legend_day, tags)
    days = aggregate_day(await day_events(db, legend_day, sorted(first)))
    full = {t for t, d in days.items() if max(len(d.attacks), len(d.defenses)) >= BATTLES_PER_DAY}
    return first - full


def league_then(types: Sequence[str | None], league: str | None) -> tuple[bool, str | None]:
    """(weekly, league) of a player who is in ``league`` now, when they fought battles of these types:
    whether that was a weekly tournament (any league below Legend League I) or Legend League I, and
    which league, as far as it's known: only the one they're in now is stored. A week has battles of
    one type (should it ever have both, most of them decide); without any that say (one inferred from
    a trophy change has no type) it's the league now."""
    told = [t for t in types if t]
    now = league is not None and not is_legend_one(league)
    weekly = told.count("ranked") * 2 > len(told) if told else now
    if not told or (league is not None and weekly == now):
        return now, league
    return weekly, None if weekly else LEGEND_ONE


async def day_kind(
    db: Database, player_tag: str, legend_day: str, league: str | None = None
) -> tuple[bool, str | None]:
    """(weekly, league) of a player's legend day, see :func:`league_then`. The battles of its week say
    it, as leagues change at the Monday reset, or else a nightly ranking of that week, as only Legend
    League I is ranked; a week without either goes with the nearest battle, or with the league they're in
    now when none came after it (``league``, if it was read since the stored one)."""

    async def types(first: str, last: str) -> list[str]:
        rows = await db.fetchall(
            "SELECT battle_type FROM legend_events WHERE player_tag = ? AND legend_day BETWEEN ? AND ? "
            "AND battle_type IS NOT NULL",
            (player_tag, first, last),
        )
        return [r["battle_type"] for r in rows]

    week = ranked_week(datetime.fromisoformat(f"{legend_day}T12:00:00+00:00"))
    first, last = week.id, (week.end - timedelta(days=1)).date().isoformat()
    told = await types(first, last)
    if not told and await db.fetchval(
        "SELECT 1 FROM legend_day_full_ranks WHERE player_tag = ? AND legend_day BETWEEN ? AND ?",
        (player_tag, first, last),
    ):
        return False, LEGEND_ONE
    if not told:
        battles = "FROM legend_events WHERE player_tag = ? AND battle_type IS NOT NULL AND legend_day"
        before = await db.fetchval(f"SELECT MAX(legend_day) {battles} < ?", (player_tag, first))
        after = await db.fetchval(f"SELECT MIN(legend_day) {battles} > ?", (player_tag, last))
        if after is not None:
            middle = date.fromisoformat(first) + timedelta(days=3)  # the same for every day of the week
            near = min((d for d in (after, before) if d), key=lambda d: abs(date.fromisoformat(d) - middle))
            told = await types(near, near)
    return league_then(told, league or await player_league(db, player_tag, legend_day))


async def day_stats(
    db: Database,
    player_tag: str,
    legend_day: str,
    kind: tuple[bool, str | None] | None = None,
    *,
    up_to: tuple[datetime, int] | None = None,
) -> DayStats:
    """A player's recorded battles of a legend day. ``kind``: its :func:`day_kind`, when that's known.
    ``up_to``: only those up to that one (when it was, and its row id), for a post about it: one read of
    a player can bring several."""
    rows = await day_events(db, legend_day, [player_tag])
    if up_to is not None:
        rows = [r for r in rows if (datetime.fromisoformat(r["occurred_at"]), r["id"]) <= up_to]
    stats = aggregate_day(rows).get(player_tag, DayStats(player_tag))
    short = player_tag in await short_days(db, legend_day, [player_tag])
    stats.weekly, league = kind or await day_kind(db, player_tag, legend_day)
    stats.cap = daily_attack_cap(league, first_day=short)
    stats.tracked = await has_day_data(db, player_tag, legend_day)
    return stats


# The recorded days. A season's last one ended with the trophies in the game's final ranking, once that's
# stored (its id is the start of the season's last week).
_DAYS = (
    "SELECT d.player_tag, d.legend_day, d.season_id, d.start_trophies, "
    "COALESCE(f.trophies, d.end_trophies) AS end_trophies FROM legend_days d LEFT JOIN season_finishes f "
    "ON f.player_tag = d.player_tag AND substr(f.season_id, 4, 10) = date(d.legend_day, '-6 days') "
)


async def legend_day_row(db: Database, player_tag: str, legend_day: str) -> Row | None:
    return await db.fetchone(f"{_DAYS}WHERE d.player_tag = ? AND d.legend_day = ?", (player_tag, legend_day))


async def day_end(db: Database, player_tag: str, legend_day: str) -> int | None:
    """The trophies a legend day ended with: as recorded, else as that night's ranking has them."""
    row = await legend_day_row(db, player_tag, legend_day)
    if row is not None and row["end_trophies"] is not None:
        return row["end_trophies"]
    return await ranks.eod_trophies(db, player_tag, legend_day)


async def day_trophies(db: Database, player_tag: str, legend_day: str) -> tuple[int | None, int | None]:
    """The trophies a legend day began and ended with: as recorded, else as the nightly rankings have
    them, which are of Legend League I only. None for what nobody knows."""
    row = await legend_day_row(db, player_tag, legend_day)
    if row is not None:
        return row["start_trophies"], row["end_trophies"]
    end = await ranks.eod_trophies(db, player_tag, legend_day)
    if end is None:
        return None, None
    noon = datetime.fromisoformat(f"{legend_day}T12:00:00+00:00")
    if game_season(noon).id == legend_day:  # everyone starts a season at 5000
        return LEGEND_RESET_TROPHIES, end
    start = await day_end(db, player_tag, (noon - timedelta(days=1)).date().isoformat())
    if start is not None and ranked_week(noon).id == legend_day:  # Monday's reset lifts everyone to 5000
        start = max(start, LEGEND_RESET_TROPHIES)
    return start, end


async def has_day_data(db: Database, player_tag: str, legend_day: str, last_day: str | None = None) -> bool:
    """Whether ClashHero recorded anything for the player on that legend day (a day row or a
    battle), or on any from it to ``last_day``, i.e. whether its stored data can draw it."""
    days = "WHERE player_tag = ?1 AND legend_day BETWEEN ?2 AND ?3"
    return bool(
        await db.fetchval(
            f"SELECT EXISTS (SELECT 1 FROM legend_days {days}) "
            f"OR EXISTS (SELECT 1 FROM legend_events {days})",
            (player_tag, legend_day, last_day or legend_day),
        )
    )


async def days_cut_short(db: Database, player_tag: str, first: str, before: str) -> set[str]:
    """The Legend I days from ``first`` to the one ``before`` (at most today, which isn't over) that
    ClashHero followed the player for only part of: nothing is recorded of the next day, or only since they
    came back, and the end (from the nightly ranking) isn't where the recorded battles lead. (In the leagues
    below, a day's trophies are the week's count.)"""
    rows = await db.fetchall(
        "SELECT d.legend_day, n.legend_day AS next FROM legend_days d LEFT JOIN legend_days n "
        "ON n.player_tag = d.player_tag AND n.legend_day = date(d.legend_day, '+1 day') "
        "WHERE d.player_tag = ?1 AND d.legend_day >= ?2 "
        "AND d.legend_day < ?3 AND d.end_trophies >= ?4 AND d.end_trophies != d.start_trophies + "
        "(SELECT COALESCE(SUM(e.trophies), 0) FROM legend_events e WHERE e.player_tag = ?1 "
        "AND e.legend_day = d.legend_day)",
        (player_tag, first, before, LEGEND_ONE_LOWEST),
    )
    away = await days_away(db, player_tag, before) if any(r["next"] for r in rows) else ()
    return {r["legend_day"] for r in rows if r["next"] is None or r["legend_day"] in away}


async def days_away(db: Database, player_tag: str, today: str) -> frozenset[str]:
    """The legend days that ended while ClashHero didn't follow a player any more, from the one it last read
    them on until it did again (or ``today``): it can have missed battles of theirs. Whoever it follows has
    every day recorded."""
    rows = await db.fetchall(
        "SELECT legend_day, MAX(start_trophies) AS start, MAX(end_trophies) AS end FROM "
        "(SELECT legend_day, start_trophies, end_trophies FROM legend_days WHERE player_tag = ?1 "
        "UNION ALL SELECT legend_day, NULL, NULL FROM legend_events WHERE player_tag = ?1) "
        "GROUP BY legend_day ORDER BY legend_day",
        (player_tag,),
    )
    if not rows:
        return frozenset()
    days = [(r["legend_day"], r["start"], r["end"]) for r in rows]
    still_away = days[-1][0] < today
    if still_away:
        days.append((today, None, None))
    # The times their battle log was looked through anew, each with the first day that it still had all of.
    cursor = Cursor.from_json(await db.load_snapshot(f"battles:{player_tag}"))
    since = await db.fetchval("SELECT MIN(first_seen) FROM player_names WHERE player_tag = ?", (player_tag,))
    looks = [
        (first, legend_day_id(datetime.fromisoformat(at)))
        for first, at in ((days[0][0], since), (cursor.first_day, cursor.first_look))
        if first and at
    ]
    away: set[str] = set()
    for (day, _, end), (following, start, _) in itertools.pairwise(days):
        last = date.fromisoformat(day)
        gap, sunday = (date.fromisoformat(following) - last).days, last.weekday() == 6
        unread = still_away and following == today
        if gap == 1 and following != cursor.first_day and not unread:
            continue
        if gap > 1 and any(first <= day and following <= at for first, at in looks):
            continue  # days without a battle, which aren't stored from the log
        if gap == 1:  # the log had lost battles by then, but maybe none of theirs
            told = not (sunday or unread) and start != end
        else:  # leagues below Dragon League 28 aren't recorded: for a week or more, from a Monday on
            told = not (sunday and (gap > 7 or unread))
        if told or await _left_on(db, player_tag, day):
            away |= {(last + timedelta(days=i)).isoformat() for i in range(gap)}
    return frozenset(away)


async def _left_on(db: Database, player_tag: str, legend_day: str) -> bool:
    """Whether a player left a linked clan on that legend day, and was in none when it ended."""
    start, end = legend_day_bounds(datetime.fromisoformat(f"{legend_day}T12:00:00+00:00"))
    moves = await db.fetchall(  # the last one by clan
        "SELECT kind, occurred_at, MAX(id) FROM clan_membership_events "
        "WHERE player_tag = ? AND occurred_at < ? GROUP BY clan_tag",
        (player_tag, end.isoformat()),
    )
    return all(m["kind"] == "leave" for m in moves) and any(
        m["occurred_at"] >= start.isoformat() for m in moves
    )


async def season_summary(db: Database, player_tag: str, season_id: str) -> SeasonSummary:
    days = await db.fetchall(
        f"{_DAYS}WHERE d.player_tag = ? AND d.season_id = ? ORDER BY d.legend_day", (player_tag, season_id)
    )
    events = await db.fetchall(
        "SELECT * FROM legend_events WHERE player_tag = ? AND season_id = ? ORDER BY occurred_at, id",
        (player_tag, season_id),
    )
    summary = build_season(days, events)
    kinds: dict[str, bool] = {}  # by ranked week
    for d in summary.days:
        week = ranked_week(datetime.fromisoformat(f"{d.day}T12:00:00+00:00")).id
        if week not in kinds:
            kinds[week], _ = await day_kind(db, player_tag, d.day)
        d.stats.weekly = kinds[week]
    return summary


async def player_seasons(db: Database, player_tag: str) -> list[dict[str, Any]]:
    """The player's seasons with a recorded day, newest first: days recorded, attacks, final and peak
    trophies. The final is the one in the game's final ranking (``official``), else the last end of a
    day on record, the nightly rankings' included. A season with days in Legend I counts only those:
    the leagues below it count each week from 0."""
    recorded = await db.fetchall(
        "SELECT season_id, legend_day, end_trophies FROM legend_days WHERE player_tag = ?", (player_tag,)
    )
    attacks = await db.fetchall(
        "SELECT season_id, COUNT(*) AS n FROM legend_events WHERE player_tag = ? AND kind = 'attack' "
        "GROUP BY season_id",
        (player_tag,),
    )
    hits = {r["season_id"]: r["n"] for r in attacks}
    finals = await ranks.final_trophies(db, player_tag)
    out = []
    for season_id in sorted({r["season_id"] for r in recorded}, reverse=True):
        window = season_by_id(season_id)
        last_day = legend_day_id(window.end - timedelta(seconds=1))
        days = {r["legend_day"]: r["end_trophies"] for r in recorded if r["season_id"] == season_id}
        ends = await ranks.eod_trophies_by_day(db, player_tag, window.id, last_day)
        ends |= {day: end for day, end in days.items() if end is not None and day not in finals}
        counts = [end for _, end in sorted(ends.items())]
        counts = [end for end in counts if end >= LEGEND_ONE_LOWEST] or counts
        out.append(
            {
                "season_id": season_id,
                "days": len(days),
                "attacks": hits.get(season_id, 0),
                "final_trophies": counts[-1] if counts else None,
                "official": last_day in finals,
                "peak_trophies": max(counts, default=None),
            }
        )
    return out


async def seasons_for_player(db: Database, player_tag: str) -> list[str]:
    rows = await db.fetchall(
        "SELECT DISTINCT season_id FROM legend_days WHERE player_tag = ? ORDER BY season_id DESC",
        (player_tag,),
    )
    return [r["season_id"] for r in rows]


async def day_ends(db: Database, legend_day: str, tags: Sequence[str]) -> dict[str, int]:
    """The trophies each player had at the end of ``legend_day``, for those with that day stored."""
    rows = await db.fetchall(
        "SELECT player_tag, end_trophies FROM legend_days WHERE legend_day = ? AND end_trophies IS NOT NULL "
        f"AND player_tag IN ({','.join('?' * len(tags))})",
        (legend_day, *tags),
    )
    return {r["player_tag"]: r["end_trophies"] for r in rows}


async def board_entries(db: Database, tags: Sequence[str], legend_day: str) -> list[BoardEntry]:
    """BoardEntry for each tag we have player data for, sorted for display. The trophies of a day
    that's over are the ones it ended with (the current ones are after its reset, but all there is for
    a player without that day stored). So are those of a Monday: the current ones can be from before its
    reset, as they are until a player is read again. In an earlier week than this one no league is known."""
    if not tags:
        return []
    today = legend_day == legend_day_id()
    monday = today and legend_day == ranked_week().id
    ends = await day_ends(db, legend_day, tags) if monday or not today else {}
    q = ",".join("?" * len(tags))
    players = await db.fetchall(
        f"SELECT player_tag, name, town_hall, trophies, league FROM players WHERE player_tag IN ({q})",
        list(tags),
    )
    stats = aggregate_day(await day_events(db, legend_day, list(tags)))
    first = await short_days(db, legend_day, list(tags))
    for p in players:
        s = stats.setdefault(p["player_tag"], DayStats(p["player_tag"]))
        s.weekly, league = league_then(s.battle_types, p["league"])
        s.cap = daily_attack_cap(league, first_day=p["player_tag"] in first)
        if monday and is_tracked_ranked(p["league"]):  # not read since the reset, else the day is stored
            ends.setdefault(
                p["player_tag"], begin(legend_day, p["trophies"] or 0, is_legend_one(p["league"]))
            )
    return sort_board(
        BoardEntry(
            p["player_tag"],
            p["name"],
            p["town_hall"],
            ends.get(p["player_tag"], p["trophies"] or 0),
            stats.get(p["player_tag"], DayStats(p["player_tag"])),
            p["league"] if in_ranked_week(legend_day) else None,
        )
        for p in players
    )


async def legend_members(db: Database, clan_tags: Sequence[str]) -> list[str]:
    """Tags of players currently in ``clan_tags`` and in a tracked ranked tier (Dragon 28+)."""
    if not clan_tags:
        return []
    q = ",".join("?" * len(clan_tags))
    rows = await db.fetchall(
        f"SELECT player_tag, league FROM players WHERE clan_tag IN ({q})", tuple(clan_tags)
    )
    return [r["player_tag"] for r in rows if is_tracked_ranked(r["league"])]


async def seasons_of_clans(db: Database, clan_tags: Sequence[str]) -> list[str]:
    """The seasons with a stored day of anyone in the clans now, or with one of them in the game's final
    ranking, newest first."""
    members = f"(SELECT player_tag FROM players WHERE clan_tag IN ({','.join('?' * len(clan_tags))}))"
    days, finals = [
        await db.fetchall(
            f"SELECT DISTINCT season_id FROM {table} WHERE player_tag IN {members}", tuple(clan_tags)
        )
        for table in ("legend_days", "season_finishes")
    ]
    # A ranking is named after the start of its season's last week (see ranks.final_ranking_id).
    ranked = (season_for_date(r["season_id"].removeprefix("v2-")) for r in finals)
    return sorted({r["season_id"] for r in days} | {s.id for s in ranked if s}, reverse=True)


@dataclass(frozen=True)
class Standing:
    """How a player finished a season in Legend I."""

    name: str
    final: int | None  # None: not recorded to the end
    peak: int | None  # the most at the end of a day; None without stored days
    days: int  # how many are stored
    gone: bool = False  # in none of the clans now


async def clans_followed_then(db: Database, clan_tags: Sequence[str], season: Window) -> list[str]:
    """Those of the clans whose joins and leaves ClashHero saw already when the season ended."""
    last_day = season.end - timedelta(days=1)
    since = {clan: await counted_since(db, clan, last_day) for clan in clan_tags}
    return [clan for clan, at in since.items() if at is not None and at < season.end]


async def _there_on_the_last_day(db: Database, clan_tags: Sequence[str], season: Window) -> set[str]:
    """Who was in one of the clans at some time on the season's last day: players visit other clans for an
    hour or a night, often over the reset. Only those with that day stored: the joins and leaves are kept
    as long as the days, and without the first of them the others tell wrong things."""
    start = season.end - timedelta(days=1)
    found: set[str] = set()
    for clan in await clans_followed_then(db, clan_tags, season):
        rows = await db.fetchall(
            "SELECT p.player_tag FROM players p JOIN legend_days d ON d.player_tag = p.player_tag "
            f"WHERE p.player_tag IN ({seen_in_clan('?1', '?3')}) AND d.legend_day = ?2 "
            f"AND ({in_clan_at('?1', '?3')} OR EXISTS (SELECT 1 FROM "
            "clan_membership_events e WHERE e.player_tag = p.player_tag AND e.clan_tag = ?1 "
            "AND e.kind = 'join' AND e.occurred_at > ?3 AND e.occurred_at < ?4))",
            (clan, legend_day_id(start), start.isoformat(), season.end.isoformat()),
        )
        found.update(r["player_tag"] for r in rows)
    return found


async def final_standings(db: Database, clan_tags: Sequence[str], season: Window) -> list[Standing]:
    """Those in the clans now, or on the last day of ``season``, who finished it in Legend I, best first.
    The trophies are the ones in the game's final ranking; until that's stored, those at the end of the
    season's last day. Players whose days stop earlier come last, without any, and so does whoever is gone
    and wasn't read since the reset: it fills in the last defenses, so what's recorded is too much."""
    official = await ranks.final_ranking_id(db, season)
    last_day = legend_day_id(season.end - timedelta(seconds=1))
    here = await members_now(db, clan_tags)
    players = sorted(here.keys() | await _there_on_the_last_day(db, clan_tags, season))
    rows = await db.fetchall(
        "SELECT p.player_tag, p.name, f.rank, f.trophies, COUNT(d.legend_day) AS days, "
        "MAX(CASE WHEN d.legend_day < ?3 THEN d.end_trophies END) AS peak, MAX(d.legend_day) AS last_day, "
        "(SELECT end_trophies FROM legend_days x WHERE x.player_tag = p.player_tag "
        " AND x.season_id = ?1 ORDER BY legend_day DESC LIMIT 1) AS last_end, "
        "EXISTS (SELECT 1 FROM legend_days x WHERE x.player_tag = p.player_tag "
        " AND x.legend_day = ?4) AS read_since "
        "FROM players p LEFT JOIN legend_days d ON d.player_tag = p.player_tag AND d.season_id = ?1 "
        "LEFT JOIN season_finishes f ON f.player_tag = p.player_tag AND f.season_id = ?2 "
        f"WHERE p.player_tag IN ({','.join('?' * len(players))}) GROUP BY p.player_tag",
        (season.id, official, last_day, legend_day_id(season.end), *players),
    )
    finished = []
    for r in rows:
        final, gone = r["trophies"], r["player_tag"] not in here
        if final is None:
            if official or (r["last_end"] or 0) < LEGEND_ONE_LOWEST:
                continue  # in another league at the end
            to_the_end = r["last_day"] == last_day and (r["read_since"] or not gone)
            final = r["last_end"] if to_the_end else None
        peak = max(r["peak"] or 0, final or 0) or None if r["days"] else None
        place = (-(final or 0), r["rank"] or 0, r["name"].casefold())  # equal trophies: the game's order
        finished.append((place, Standing(r["name"], final, peak, r["days"], gone)))
    return [standing for _, standing in sorted(finished, key=lambda f: f[0])]


async def final_trophies(db: Database, clan_tags: Sequence[str], season: Window) -> list[Row]:
    """The trophies of everybody who was in one of the clans (of :func:`clans_followed_then`) when ``season``
    ended (``clan_tag``), best first, in every league whose days are stored: those in the game's final
    ranking, for who isn't in it and until it's stored those at the end of the last day. Nobody without that
    day: the ranking has only the players in Legend League I, and with it alone a clan would seem to have no
    others."""
    trophies = "COALESCE(f.trophies, d.end_trophies)"
    last_day = legend_day_id(season.end - timedelta(seconds=1))
    rows = await db.fetchall(
        f"SELECT c.clan_tag, p.player_tag, p.name, p.town_hall, NULL AS league, {trophies} AS trophies "
        f"FROM clans c JOIN players p ON p.player_tag IN ({seen_in_clan('c.clan_tag', '?3')}) "
        # CROSS keeps SQLite from starting with everybody who has that day.
        "CROSS JOIN legend_days d ON d.player_tag = p.player_tag AND d.legend_day = ?1 "
        "LEFT JOIN season_finishes f ON f.player_tag = p.player_tag AND f.season_id = ?2 "
        f"WHERE c.clan_tag IN ({','.join('?' * len(clan_tags))}) AND {in_clan_at('c.clan_tag', '?3')} "
        f"AND {trophies} IS NOT NULL ORDER BY {trophies} DESC, f.rank, p.name COLLATE NOCASE",
        (last_day, await ranks.final_ranking_id(db, season), season.end.isoformat(), *clan_tags),
    )
    # Clans are read one after the other: who moves at the reset can be seen in the new one before the bot
    # sees them leave the old one.
    return list({r["player_tag"]: r for r in rows}.values())


async def top_today(
    db: Database, legend_day: str, mode: str, min_battles: int = 0, limit: int = 25, *, weekly: bool = False
) -> list[Row]:
    """Best offense (most gained) or best defense (least lost) today among tracked players in Legend
    League I, or (``weekly``) in the leagues below: there all of a week's attacks can be played in one
    day, and a defense earns trophies. Those players only compare within their league, so the best of
    every league come first, then the second of every league, and so on. The type of a battle worked out
    from the trophies isn't known, so what the day started with says it."""
    kind = "attack" if mode == "offense" else "defense"
    # Offense: most gained. Defense totals are <= 0 in Legend League I, so "least lost" is also DESC.
    best = "SUM(e.trophies) DESC, COUNT(*) DESC"
    place = f"ROW_NUMBER() OVER (PARTITION BY p.league ORDER BY {best}), " if weekly else ""
    return await db.fetchall(
        "SELECT e.player_tag, p.name, p.league, p.trophies, SUM(e.trophies) AS total, COUNT(*) AS battles "
        "FROM legend_events e LEFT JOIN players p ON p.player_tag = e.player_tag "
        "LEFT JOIN legend_days d ON d.player_tag = e.player_tag AND d.legend_day = e.legend_day "
        "WHERE e.legend_day = ? AND e.kind = ? "
        "AND COALESCE(e.battle_type = 'ranked', d.start_trophies < ?, 0) = ? "
        f"GROUP BY e.player_tag HAVING COUNT(*) >= ? ORDER BY {place}{best} LIMIT ?",
        (legend_day, kind, LEGEND_ONE_LOWEST, weekly, min_battles, limit),
    )


# ------------------------------------------------------------------ daily summary bookkeeping


async def clans_with_daily_log(db: Database) -> list[str]:
    rows = await db.fetchall("SELECT DISTINCT clan_tag FROM clan_logs WHERE log_type = 'legend_daily'")
    return [r["clan_tag"] for r in rows]


async def daily_posted(db: Database, clan_tag: str, legend_day: str) -> bool:
    return bool(
        await db.fetchval(
            "SELECT 1 FROM legend_daily_posted WHERE clan_tag = ? AND legend_day = ?",
            (clan_tag, legend_day),
        )
    )


async def mark_daily_posted(db: Database, clan_tag: str, legend_day: str) -> None:
    await db.execute(
        "INSERT OR IGNORE INTO legend_daily_posted (clan_tag, legend_day) VALUES (?, ?)",
        (clan_tag, legend_day),
    )


async def unmark_daily_posted(db: Database, clan_tag: str, legend_day: str) -> None:
    """It didn't go out after all: it's due again."""
    await db.execute(
        "DELETE FROM legend_daily_posted WHERE clan_tag = ? AND legend_day = ?", (clan_tag, legend_day)
    )


async def clan_day_rows(db: Database, clan_tag: str, legend_day: str) -> list[dict]:
    """Per-member day summary for a clan: start/end trophies, offense, defense, net, and whether the
    day was a weekly tournament's. Members are players currently in the clan with a legend_days row
    for that day."""
    rows = await db.fetchall(
        "SELECT p.player_tag, p.name, p.league, d.start_trophies, d.end_trophies FROM players p "
        "JOIN legend_days d ON d.player_tag = p.player_tag AND d.legend_day = ? "
        "WHERE p.clan_tag = ?",
        (legend_day, clan_tag),
    )
    tags = [r["player_tag"] for r in rows]
    stats = aggregate_day(await day_events(db, legend_day, tags))
    out = []
    for r in rows:
        s = stats.get(r["player_tag"], DayStats(r["player_tag"]))
        out.append(
            dict(
                player_tag=r["player_tag"],
                name=r["name"],
                league=r["league"] if in_ranked_week(legend_day) else None,
                start=r["start_trophies"],
                end=r["end_trophies"],
                offense=s.offense,
                defense=s.defense,
                net=s.net,
                attacks=len(s.attacks),
                defenses=len(s.defenses),
                weekly=(await day_kind(db, r["player_tag"], legend_day, r["league"]))[0],
            )
        )
    out.sort(key=lambda x: trophy_order(x["league"], x["end"]))
    return out
