"""Background data collection.

The collector is the only thing that polls the Clash API on a schedule. It persists what it
sees (clans, players, wars, raids, legend battles, season stats, activity) and dispatches typed
events from :mod:`clashhero.events`. Feature cogs read the tables and listen to events; they
should not run their own polling loops against the API.

Loops:
- clans   (CLAN_POLL_SECONDS):   membership, roles, donations, clan level/leagues
- players (PLAYER_POLL_SECONDS): every member of a tracked clan, every linked account and every
          tag provided by registered player sources (e.g. legend subscriptions)
- wars    (WAR_POLL_SECONDS):    current war / CWL round per tracked clan
- raids   (RAID_POLL_SECONDS):   current capital raid weekend per tracked clan
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import ChainMap, Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiohttp
import coc
from discord.ext import tasks

from clashhero import events as ev
from clashhero.repos import cwl_bases, cwl_stars, ranks
from clashhero.repos.push_events import history_start
from clashhero.repos.war import (
    cwl_is_over,
    cwl_seasons,
    record_season_league,
    recorded_rounds,
    score_after,
    season_league,
    stored_cwl_rounds,
    war_ranks,
    war_result,
)
from clashhero.services.battlelog import (
    BATTLE_LAG,
    PENDING_TIMEOUT,
    Battle,
    Cursor,
    battle_trophies,
    battles_since,
    fetch_battles,
    note_unknown_types,
    rule_trophies,
    take_new,
)
from clashhero.services.pace import CycleStats, PaceMonitor
from clashhero.services.scheduling import (
    CycleOutcome,
    looks_active,
    plan_player_reads,
    read_time,
    run_workers,
)
from clashhero.services.snapshots import (
    MAX_PLAUSIBLE_DELTA,
    MAX_TROPHIES_PER_BATTLE,
    ClanSnap,
    PlayerSnap,
    diff_clan,
    diff_settings,
    diff_units,
    has_activity,
    infer_battles,
)
from clashhero.utils.ranked import (
    LEGEND_RESET_TROPHIES,
    auto_defense_trophies,
    daily_attack_cap,
    defenses_gain,
    is_legend_one,
    is_tracked_ranked,
)
from clashhero.utils.seasons import (
    WEEK,
    Window,
    clan_games,
    cwl_season_id,
    cwl_season_key,
    game_season,
    legend_day_bounds,
    legend_day_id,
    ranked_week,
)

if TYPE_CHECKING:
    from clashhero.bot import ClashHeroBot

log = logging.getLogger(__name__)

RANK_POLL_SECONDS = 30 * 60  # global top-200 ranking (current and end-of-day ranks)
COUNTRY_RANK_POLL_SECONDS = 3 * 60 * 60  # every country's top 200 (flags and local ranks)
# From this long after a season began, the game's donation counters hold no more of the last one's.
DONATIONS_RESTARTED = timedelta(hours=12)
# Who is in another clan than at a read at most this long ago has just moved: joining shows that they're
# online, and what they gained in between still counts for the clan they left. Who is in the same clan
# was in it all that time.
CLAN_CHANGE_WINDOW = timedelta(minutes=10)
# Auto defenses can reach the API's trophy count a while after the 05:00 UTC reset.
LATE_AUTOFILL_WINDOW = timedelta(hours=2)
RESET_TROPHIES = LEGEND_RESET_TROPHIES  # Legend I's season reset and weekly floor
SEASON_FINISH_POLL_SECONDS = 30 * 60  # look for newly finished Legend I seasons
# For this long after a season the game may still be building or correcting its final ranking: every
# look reads it, and only a complete list that two looks in a row agree on is stored.
FINISH_SETTLED = timedelta(days=2)
FINISH_MIN_SHARE = 0.8  # of the last season's players: a new ranking with fewer isn't complete
FINISH_SAME = 100  # as many first places the same, trophies and all: still the last season's ranking
FINISH_WAIT = timedelta(days=7)  # a ranking that never looked complete is then stored as it is
LEGEND_LEAGUE_ID = 29000022  # the API's Legend League, whose seasons hold final rankings
MAX_SEASON_PAGES = 200  # 1000 players a page; a season had about 12k
# ClashHero's own daily Legend I ranking: read every known Legend I player just before the reset. The
# times after the first are for a night on which it couldn't run then: a restart, or the API was down.
LEGEND_RANK_TIMES = [dtime(4, minute, tzinfo=UTC) for minute in range(44, 51)]
LEGEND_RANK_TAKES = timedelta(minutes=9)  # for ~12k players: it isn't begun with less time left
LEGEND_RANK_CONCURRENCY = 10  # its own limit, so regular polling keeps going meanwhile
LEGEND_RANK_STOP_BEFORE_RESET = timedelta(seconds=30)  # never read post-reset trophies
# Share of each player cycle spent on due and quiet reads; followed and Legend I players are always
# read in full first.
QUIET_BUDGET_SHARE = 0.75
# A war still stored as running this long after its end time had its end missed (the clan searched
# again within a poll, or the bot was down): it's finished from the API on the next war poll.
WAR_OVERDUE_AFTER = timedelta(minutes=1)
# The war log (cached by the API and by coc.py) can list a war a while after it ends: until then a
# war missing from it is looked for again each cycle, and only then ended with no result.
WAR_LOG_GRACE = timedelta(minutes=60)
# CWL rounds closed without the bot seeing them end are read again by war tag if they ended within
# this long (the game stops serving old rounds), at most this many a cycle.
REREAD_WITHIN = timedelta(days=40)
REREADS_PER_CYCLE = 10
# A war log entry's end time may differ a little from the war's own: the closest within this matches.
WAR_LOG_END_SLACK = timedelta(minutes=10)
WAR_LOG_LIMIT = 50  # the latest wars: enough for any war still waiting to be finished

PlayerSource = Callable[[], Awaitable[Iterable[str]]]


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt else None


def _digest(data: dict) -> bytes:
    """A short fingerprint of a snapshot. Keys are sorted, so a clan whose members only changed
    rank order counts as unchanged."""
    return hashlib.blake2b(json.dumps(data, sort_keys=True).encode(), digest_size=16).digest()


def _ts(t: Any) -> datetime | None:
    """coc.Timestamp -> aware datetime."""
    if t is None:
        return None
    raw = getattr(t, "time", t)
    return raw if raw.tzinfo else raw.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Crossing:
    """Which resets happened between a player's previous poll and this one."""

    day: bool = False  # a legend-day reset (05:00 UTC)
    week: bool = False  # a weekly tournament reset (Monday 05:00 UTC; also every season end)
    prev_day: str | None = None  # the legend day that just ended (only for a single-day step)


NO_CROSSING = Crossing()


def reset_hides_change(
    old: PlayerSnap | None, new: PlayerSnap, crossing: Crossing, since_reset: int = 0
) -> bool:
    """Whether Monday's reset changed the count by more than the day's auto defenses: below Legend I
    (the weekly tournament restarts), and when it set a Legend I count to 5000 (the weekly floor, or
    the season reset). A Legend I count the floor left alone moved only by the fill, as any day.
    ``since_reset``: trophies from the battles fought since, already in the new count."""
    if not crossing.week:
        return False
    legend = old is not None and is_legend_one(old.league) and is_legend_one(new.league)
    return not legend or new.trophies - since_reset == RESET_TROPHIES


def crossing_between(prev: datetime | None, now: datetime) -> Crossing:
    if prev is None:
        return NO_CROSSING
    prev_day, day = legend_day_id(prev), legend_day_id(now)
    if prev_day == day:
        return NO_CROSSING
    adjacent = legend_day_id(now - timedelta(days=1)) == prev_day
    return Crossing(True, ranked_week(prev).id != ranked_week(now).id, prev_day if adjacent else None)


def _badge_url(side: Any) -> str | None:
    badge = getattr(side, "badge", None)
    url = getattr(badge, "url", None) or getattr(badge, "medium", None)
    return url if isinstance(url, str) else None


def _sides(war: Any, clan_tag: str) -> tuple[Any, Any]:
    """(our side, their side); coc.py may orient a war from either clan."""
    if getattr(war.clan, "tag", None) == clan_tag:
        return war.clan, war.opponent
    return war.opponent, war.clan


def _log_entry_for(war_log: Iterable[Any], row: Any) -> Any:
    """The war log entry of this stored war: the same opponent, and the end time closest to the
    war's, within WAR_LOG_END_SLACK. CWL entries (a season's totals) have no opponent."""
    end = datetime.fromisoformat(row["end_time"])
    best, best_gap = None, WAR_LOG_END_SLACK
    for entry in war_log:
        opponent, at = getattr(entry, "opponent", None), _ts(getattr(entry, "end_time", None))
        if opponent is None or opponent.tag != row["opponent_tag"] or at is None:
            continue
        if abs(at - end) <= best_gap:
            best, best_gap = entry, abs(at - end)
    return best


def games_gain_is_this_event(seen: datetime | None, games: Window) -> bool:
    """Whether a player's "Games Champion" gain since their snapshot from ``seen`` was all earned
    in the Clan Games ``games``. Points are only earned while Clan Games run, so it was if that
    snapshot is from after the previous Clan Games ended. An older snapshot (the player wasn't
    polled for a while), or one from an unknown time, may span an earlier event as well: such a
    gain can't be split, and booking all of it would put the player past the cap."""
    if seen is None:
        return False
    previous = clan_games(games.start.replace(day=1) - timedelta(days=1))
    return seen >= previous.end


def gain_is_this_season(seen: datetime | None, now: datetime) -> bool:
    """Whether to count what a player gained since their snapshot from ``seen`` (capital gold, attack
    wins) for the season: not if that snapshot is from more than an hour before the season began (the
    bot was off, or nobody followed the player), or from an unknown time. Part of the gain may then be
    last season's, and it can't be split."""
    return seen is not None and seen >= game_season(now).start - timedelta(hours=1)


def minutes_ago(read: datetime | None, now: datetime) -> bool:
    """Whether a read (None: not known) was at most CLAN_CHANGE_WINDOW ago. After a longer gap, such as
    the bot being off, a clan change since may be days old, and there may have been several."""
    return read is not None and now - read <= CLAN_CHANGE_WINDOW


def finish_problem(
    players: Sequence[tuple[int, str, int]], last: Sequence[tuple[int, str, int]], age: timedelta
) -> str | None:
    """What shows that a season's ranking, ``age`` after its end, isn't its final one yet, if anything
    does. It can't be the last season's (``last``, as stored; empty: not known). Its ranks must run 1 to N,
    with each player once, and N can't be far below what the last season had; but the game is done building
    it after FINISH_SETTLED, so a short one then just has fewer players, and after FINISH_WAIT any will do.
    ``players`` and ``last``: (rank, tag, trophies), by rank."""
    if last and players[:FINISH_SAME] == last[:FINISH_SAME]:
        return "it's still the last season's"
    if age >= FINISH_WAIT:
        return None
    for place, (rank, _, _) in enumerate(players, 1):
        if rank != place:
            return f"rank {rank} where {place} should be"
    if len({tag for _, tag, _ in players}) < len(players):
        return "a player twice"
    if not players or (age < FINISH_SETTLED and len(players) < FINISH_MIN_SHARE * len(last)):
        return f"{len(players)} players, the last season had {len(last)}"
    return None


# The API counts as down (as in maintenance) after this many reads in a row couldn't reach it
# (server errors, timeouts, no connection), or were refused, over at least this many seconds.
OUTAGE_AFTER = 5
OUTAGE_AFTER_SECONDS = 60
# It's up again after this many answers over at least this many seconds, with fewer failed reads than
# answers and no word of maintenance: its servers go down and come back one after the other, and each
# "down" and "back" is a post in every server's log.
OUTAGE_CLEAR_ANSWERS = 3
OUTAGE_CLEAR_SECONDS = 60
FAILURES_LOGGED = 5  # failed requests a minute, and tracebacks a cycle, written to the log
START_RETRY_SECONDS = 30  # between tries to load what was last seen, when the database can't be read
RAIDS_BACK = 9  # raid weekends before the newest that are read again after an outage, as far as pages go
LEGEND_RANK_RETRY_SECONDS = 20  # the Legend I ranking keeps this long to read failed players again

# The collector loop a read belongs to, for telling whether that loop's cycle got any answers.
_LOOP: ContextVar[str | None] = ContextVar("collector_loop", default=None)


@dataclass
class _Update:
    """What became of one clan's, player's, war's or raid's update (see :meth:`Collector._isolated`)."""

    error: Exception | None = None  # its answers can't be processed
    unanswered: bool = False


_UPDATE: ContextVar[_Update | None] = ContextVar("current_update", default=None)
# The events of the player being stored right now, held back until that's committed.
_HELD: ContextVar[list[ev.ClashEvent] | None] = ContextVar("held_events", default=None)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ClashNotSignedIn(aiohttp.ClientConnectionError):
    """Any API request made before the bot has managed to sign in to the Clash API."""

    def __init__(self, *args: object) -> None:
        super().__init__(*(args or ("not signed in to the Clash of Clans API yet",)))


def unreachable(error: BaseException) -> bool:
    """Whether an error means the API couldn't be reached (a server error, a timeout, no
    connection) rather than an answer, such as not found, a private war log or maintenance."""
    if isinstance(error, coc.Maintenance):
        return False
    if isinstance(error, coc.HTTPException):
        return isinstance(error, coc.GatewayError) or (getattr(error, "status", 0) or 0) >= 500
    return isinstance(error, (aiohttp.ClientError, asyncio.TimeoutError, OSError))


def key_refused(error: BaseException, client: Any = None) -> bool:
    """Whether an error means the API refuses the bot's key. coc.py calls every refused war read a
    private war log: for ``client`` (the bot) that counts too while the key is known to be refused."""
    if isinstance(error, coc.PrivateWarLog):
        return bool(getattr(getattr(client, "collector", None), "refused", False))
    return isinstance(error, coc.Forbidden)


def api_down(error: BaseException, client: Any = None) -> bool:
    """Whether an error means the API is down: maintenance, it couldn't be reached, or it refuses
    the bot's key (see :func:`key_refused`)."""
    return isinstance(error, coc.Maintenance) or unreachable(error) or key_refused(error, client)


class Collector:
    def __init__(self, bot: ClashHeroBot) -> None:
        self.bot = bot
        self.db = bot.db
        self.coc = bot.coc
        cfg = bot.config
        self._clans: dict[str, ClanSnap] = {}
        self._players: dict[str, PlayerSnap] = {}
        # clan -> (season, round, whether a regular war was on) answered
        self._cwl_rounds_checked: dict[str, tuple[str, int, bool]] = {}
        self._first_rounds: dict[str, str] = {}  # clan -> the war tag of its round 1 in preparation
        self._reread_rounds: set[int] = set()  # rounds closed blind, read again by war tag this run
        # (clan, season, round) fought without the bot and asked for this run
        self._missing_rounds_read: set[tuple[str, str, int]] = set()
        self._battle_cursors: dict[str, Cursor] = {}
        self._battlelog_fetched: dict[str, datetime] = {}
        # Below Dragon League 28: trophy rises that an attack may still explain, as (the player's last read
        # before them, the read that showed the last one), and until when each player's attacks have counted.
        self._rises: dict[str, tuple[datetime, datetime]] = {}
        self._attack_counted: dict[str, datetime] = {}
        self._player_seen: dict[str, datetime] = {}  # when each player's snapshot was taken
        self._player_sources: dict[str, PlayerSource] = {}
        self._saved: dict[str, bytes] = {}  # digest of each snapshot as last written
        self._member_league: dict[str, tuple[str | None, datetime]] = {}  # league in the latest clan read
        self._clan_seen: dict[str, datetime] = {}  # when each clan was last read
        self._finish_seen: dict[str, bytes] = {}  # each new final ranking as the last look saw it
        self._finish_stored: dict[str, bytes] = {}  # ... and as stored
        self._active: set[str] = set()  # members a clan read saw playing, read in the next cycle
        self.ranking_running = False  # the daily Legend I ranking is reading players
        self._last_player_cycle: CycleOutcome | None = None
        self._busy = False  # the last full player cycle didn't reach everyone
        self._rollbacks_seen = 0  # database rollbacks already accounted for in _saved
        # When each player's read was last attempted, found or not: a deleted account never reads
        # successfully but must still take its turn like everyone else.
        self._player_tried: dict[str, datetime] = {}
        self.pace = PaceMonitor(cfg.quiet_warn_seconds)
        self.api_errors = 0  # API errors and failed requests so far, for the per-cycle numbers
        # The API is down: for maintenance, or (``outage``) not responding at all, or refusing the bot's
        # key (``refused``, an outage too). Everything that pauses for maintenance pauses for those too.
        self.in_maintenance = False
        self.outage = False
        self.refused = False
        self.maintenance_since: datetime | None = None
        # Reads since the last answer that were refused (True), or couldn't reach the API (False): how
        # many, and since when.
        self._failed_reads: dict[bool, tuple[int, datetime]] = {}
        # While it's down: when it began to answer again, and the answers and failed reads since.
        self._answering_since: datetime | None = None
        self._answers = self._misses = 0
        self._errors_before = 0  # api_errors when it went down
        self._logged_failures = (0, 0)  # (minute, failed requests logged in it)
        self._tried: Counter[str | None] = Counter()  # loop name -> reads attempted
        self._answered: Counter[str | None] = Counter()  # loop name -> reads the API answered
        self._at_cycle: dict[str, tuple[int, int]] = {}  # loop name -> (tried, answered) last cycle
        # Items whose answers can't be processed, by (kind, tag): since when, when that was last logged,
        # and when it last happened. And per loop and kind: how many of this cycle's items there were,
        # and how many of them failed.
        self._failing: dict[tuple[str, str], tuple[datetime, datetime, datetime]] = {}
        self._items: defaultdict[tuple[str | None, str], list[int]] = defaultdict(lambda: [0, 0])
        self._stuck: set[str] = set()  # loops that could store nothing in their last cycle
        self._started = False
        self.started_at: datetime | None = None  # when this run began to collect
        self.back_at: datetime | None = None  # when the API last came back after being down
        self.last_success: dict[str, datetime] = {}  # loop name -> end of last successful cycle
        # Requests kept in flight: the workers each cycle runs, and the cap across all loops.
        self._workers: int = cfg.api_concurrency
        self._sem = asyncio.Semaphore(self._workers)

        self.clan_loop = tasks.loop(seconds=cfg.clan_poll_seconds)(self._poll_clans)
        self.player_loop = tasks.loop(seconds=cfg.player_poll_seconds)(self._poll_players)
        self.war_loop = tasks.loop(seconds=cfg.war_poll_seconds)(self._poll_wars)
        self.raid_loop = tasks.loop(seconds=cfg.raid_poll_seconds)(self._poll_raids)
        self.rank_loop = tasks.loop(seconds=RANK_POLL_SECONDS)(self._poll_ranks)
        self.country_rank_loop = tasks.loop(seconds=COUNTRY_RANK_POLL_SECONDS)(self._poll_country_ranks)
        self.season_finish_loop = tasks.loop(seconds=SEASON_FINISH_POLL_SECONDS)(self._poll_season_finishes)
        self.legend_rank_loop = tasks.loop(time=LEGEND_RANK_TIMES)(self._rank_legend_one)
        self._loops = (
            self.clan_loop,
            self.player_loop,
            self.war_loop,
            self.raid_loop,
            self.rank_loop,
            self.country_rank_loop,
            self.season_finish_loop,
            self.legend_rank_loop,
        )
        for loop in self._loops:
            loop.error(self._make_error_handler(loop))

    # ------------------------------------------------------------------ public API

    def register_player_source(self, source: PlayerSource, key: str | None = None) -> None:
        """Ask the collector to also poll the tags returned by ``source`` each player cycle.

        Registering again under the same key (by default the owning class and function name)
        replaces the old source, so reloading a cog doesn't leave a stale copy behind.
        """
        owner = getattr(source, "__self__", None)
        key = key or f"{type(owner).__name__ if owner else ''}.{getattr(source, '__name__', repr(source))}"
        self._player_sources[key] = source

    async def start(self) -> None:
        if self._started:  # on_ready and a late Clash sign-in can both ask
            return
        self._started, self.started_at = True, _utcnow()
        while True:
            try:
                await self._load()
                break
            except Exception:
                log.exception("Couldn't load what was last seen; trying again in %d s", START_RETRY_SECONDS)
                await asyncio.sleep(START_RETRY_SECONDS)
        self.pace.hold(datetime.now(UTC))  # catching up after a restart isn't falling behind
        for loop in self._loops:
            loop.start()

    async def _load(self) -> None:
        """What the bot last saw, so the first read after a start finds what changed since then."""
        for key, data in (await self.db.load_snapshots("clan:")).items():
            self._clans[key[5:]] = ClanSnap.from_json(data)
            self._saved[key] = _digest(data)
        for key, seen in (await self.db.load_snapshot_times("clan:")).items():
            self._clan_seen[key[5:]] = datetime.fromisoformat(seen)
        for key, data in (await self.db.load_snapshots("player:")).items():
            self._players[key[7:]] = PlayerSnap.from_json(data)
            self._saved[key] = _digest(data)
        for key, seen in (await self.db.load_snapshot_times("player:")).items():
            self._player_seen[key[7:]] = datetime.fromisoformat(seen)
        for key, data in (await self.db.load_snapshots("battles:")).items():
            self._battle_cursors[key[8:]] = Cursor.from_json(data)
            self._saved[key] = _digest(data)
        log.info(
            "Collector restored %d clan and %d player snapshots",
            len(self._clans),
            len(self._players),
        )

    def stop(self) -> None:
        for loop in self._loops:
            loop.cancel()

    def note_maintenance(
        self, now: datetime, *, announce: bool = True, outage: bool = False, refused: bool = False
    ) -> None:
        """Mark the Clash API as down (idempotent): for maintenance, or with ``outage`` not responding
        (with ``refused`` too: it refuses the bot's key). Finding out why while it's not responding,
        or that it's something else now, is announced as part of the same stretch."""
        why, since = (outage, refused), self.maintenance_since
        if self.in_maintenance and why in ((self.outage, self.refused), (True, False)):
            return
        if not self.in_maintenance:
            self.in_maintenance, self.maintenance_since = True, now
            self._errors_before = self.api_errors
            self._restart_answers()
            # coc.py answers from memory for as long as the API said that an answer stays good (10
            # minutes for a war). One from before says nothing about whether it's back.
            memory = getattr(getattr(self.coc, "http", None), "cache", None)
            if hasattr(memory, "clear"):
                memory.clear()
        self.outage, self.refused = why
        if not refused:  # that has its own line
            log.warning(
                "The Clash of Clans API is %s: data collection pauses until it's back",
                "not responding" if outage else "in maintenance",
            )
        if announce:
            self.dispatch(
                ev.MaintenanceChanged(started=True, at=now, since=since, outage=outage, refused=refused)
            )

    def _restart_answers(self) -> None:
        self._answering_since, self._answers, self._misses = None, 0, 0

    def _note_failure(self, error: Exception) -> None:
        """A read without an answer. Enough in a row that couldn't reach the API (server error,
        timeout, no connection), or were refused, over long enough, mean it's down."""
        now = _utcnow()
        self.api_errors += 1
        self._log_failure(error, now)
        refused = isinstance(error, coc.Forbidden)
        if not refused and not unreachable(error):
            return
        self._misses += 1
        if self._misses > self._answers:
            self._restart_answers()
        failed, since = self._failed_reads.get(refused, (0, now))
        self._failed_reads[refused] = (failed + 1, since)
        if failed + 1 < OUTAGE_AFTER or now - since < timedelta(seconds=OUTAGE_AFTER_SECONDS):
            return
        if refused and not self.refused:
            log.error(
                "The Clash of Clans API refuses the bot's key (%s): nothing is updated until that's "
                "fixed. The key was deleted or belongs to another IP address; a second copy of the bot "
                "using the same login does that. With COC_EMAIL and COC_PASSWORD a restart makes a new "
                "key; with COC_API_TOKENS add this machine's IP address to the key at "
                "developer.clashofclans.com.",
                error,
            )
        self.note_maintenance(now, outage=True, refused=refused)

    def _log_failure(self, error: Exception, now: datetime) -> None:
        """A few failed requests a minute say what's wrong. All of them, thousands a minute with many
        players, would bury everything else (the API being down has its own line)."""
        minute = int(now.timestamp() // 60)
        logged = self._logged_failures[1] if self._logged_failures[0] == minute else 0
        self._logged_failures = (minute, logged + 1)
        quiet = self.in_maintenance or logged >= FAILURES_LOGGED
        level = logging.DEBUG if quiet else logging.WARNING
        if isinstance(error, coc.HTTPException):
            log.log(level, "API error: %s", error)
        else:
            log.log(level, "Couldn't reach the Clash API: %r", error)  # no traceback for every request

    FRESH_LOOPS = ("clans", "players", "wars")

    def fresh_for(self, *loops: str) -> bool:
        """Whether the data from these loops (default: clans, players, wars) is current: the API
        isn't down, and each has finished a cycle begun since it came back and since the bot started.
        What runs on stored data (summaries, reminders) waits for its loops, so it doesn't go out on
        numbers from before the outage, or before the bot was off."""
        loops = loops or self.FRESH_LOOPS
        if self.in_maintenance or self.started_at is None or not self._stuck.isdisjoint(loops):
            return False
        since = max(self.started_at, self.back_at or self.started_at)
        return all(self.last_success.get(n, since) > since for n in loops)

    @property
    def fresh(self) -> bool:
        return self.fresh_for()

    def _note_answer(self, loop: str | None) -> None:
        self._failed_reads.clear()
        self._answered[loop] += 1
        if not self.in_maintenance:
            return
        now = _utcnow()
        self._answering_since = self._answering_since or now
        self._answers += 1
        if self._answers >= OUTAGE_CLEAR_ANSWERS and now - self._answering_since >= timedelta(
            seconds=OUTAGE_CLEAR_SECONDS
        ):
            self._note_back(self._answering_since)

    def _note_back(self, at: datetime) -> None:
        """The API has answered for long enough: it's been up again since ``at``."""
        since, outage, refused = self.maintenance_since or at, self.outage, self.refused
        self.in_maintenance = self.outage = self.refused = False
        self.maintenance_since, self.back_at = None, at
        self.pace.hold(datetime.now(UTC))  # catching up after maintenance isn't falling behind
        failed = self.api_errors - self._errors_before
        log.warning(
            "The Clash of Clans API is back after %.0f min%s",
            (at - since).total_seconds() / 60,
            f" ({failed:,} requests failed)" if failed else "",
        )
        self.dispatch(
            ev.MaintenanceChanged(started=False, at=at, since=since, outage=outage, refused=refused)
        )

    def _cycle_done(self, name: str, now: datetime) -> None:
        """A loop finished a cycle: its data counts as fresh unless the API is down, every read this
        loop tried since its last cycle failed (a cycle with nothing to read is fresh), or not one of
        its clans, players, wars or raids could be processed."""
        items, failed = self._items[name, name.removesuffix("s")]  # not the look-ups on the side
        for key in [k for k in self._items if k[0] == name]:
            del self._items[key]
        self._failing = {k: v for k, v in self._failing.items() if now - v[2] < timedelta(days=1)}
        if stuck := 0 < items == failed:
            self._stuck.add(name)
        else:
            self._stuck.discard(name)
        tried, answered = self._tried[name], self._answered[name]
        last_tried, last_answered = self._at_cycle.get(name, (0, 0))
        if not self.in_maintenance and not stuck and (answered > last_answered or tried == last_tried):
            self.last_success[name] = now
        self._at_cycle[name] = (tried, answered)

    def dispatch(self, event: ev.ClashEvent) -> None:
        held = _HELD.get()
        if held is None:
            self.bot.dispatch(event.event_name, event)
        else:
            held.append(event)

    def clan_snapshot(self, clan_tag: str) -> ClanSnap | None:
        """The clan as of its last poll (members with Town Hall, role and donations), if any."""
        return self._clans.get(clan_tag)

    def clan_lists_member(self, clan_tag: str, player_tag: str) -> bool:
        """Whether the clan's last poll still had this player (their leave isn't processed yet)."""
        snap = self._clans.get(clan_tag)
        return snap is not None and player_tag in snap.members

    async def refresh_clan_now(self, clan_tag: str) -> None:
        """Poll one clan immediately (e.g. right after it's added)."""
        await self._poll_clan(clan_tag, _utcnow(), clock=_utcnow)

    # ------------------------------------------------------------------ helpers

    def _make_error_handler(self, loop):
        async def handler(error: BaseException) -> None:
            log.exception("Collector loop %s crashed; restarting", loop.coro.__name__, exc_info=error)
            await asyncio.sleep(30)
            loop.restart()

        return handler

    async def _guarded(self, coro: Awaitable[Any]) -> Any:
        """Run one API-touching unit of work, tracking maintenance and swallowing per-item
        errors so one bad tag doesn't stop the cycle."""
        loop, update = _LOOP.get(), _UPDATE.get() or _Update()
        async with self._sem:
            self._tried[loop] += 1
            try:
                result = await coro
            except coc.Maintenance:
                update.unanswered = True
                self._failed_reads.clear()
                self._restart_answers()
                self.note_maintenance(_utcnow())
                return None
            except coc.NotFound:
                self._note_answer(loop)  # an answer: the API is up
                return None
            except (coc.HTTPException, TimeoutError, aiohttp.ClientError, OSError) as e:
                # A private war log is an answer too. coc.py calls any refused war read that, though:
                # while other reads are refused, it's the key.
                if isinstance(e, coc.PrivateWarLog) and not (self.refused or True in self._failed_reads):
                    self._note_answer(loop)
                else:
                    update.unanswered = True
                    self._note_failure(e)
                return None
            except Exception as e:  # coc.py can't make anything of the answer
                self.api_errors += 1
                update.error = update.error or e
                if _UPDATE.get() is None:
                    log.exception("Collector task failed")
                return None
        self._note_answer(loop)
        return result

    async def _isolated(self, coro: Awaitable[Any], what: str, tag: str) -> None:
        """Run one clan/player/war/raid update; log and skip it on error instead of failing the
        whole cycle. Unexpected API data after a game update shows up here first."""
        update = _Update()
        token = _UPDATE.set(update)
        try:
            await coro
        except Exception as e:
            update.error = update.error or e
        finally:
            _UPDATE.reset(token)
        if update.unanswered and update.error is None:
            return
        now, count = _utcnow(), self._items[_LOOP.get(), what]
        count[0] += 1
        if update.error is None:
            if failing := self._failing.pop((what, tag), None):
                log.warning("%s %s is processed again (failed since %s)", what, tag, _iso(failing[0]))
            return
        count[1] += 1
        since, logged, _ = self._failing.get((what, tag), (now, None, now))
        if logged is None or now - logged >= timedelta(days=1):  # not every minute
            log.error(
                "Skipping %s %s: couldn't process its data: %r",
                what,
                tag,
                update.error,
                exc_info=update.error if count[1] <= FAILURES_LOGGED else None,
            )
            logged = now
        self._failing[what, tag] = (since, logged, now)

    def failing_items(self, now: datetime) -> Counter[str]:
        """How many clans, players, wars, raids... answer with something that can't be processed, by
        kind. Those that last did so over an hour ago aren't read any more."""
        return Counter(what for (what, _), v in self._failing.items() if now - v[2] < timedelta(hours=1))

    async def _record_activity(
        self, player_tag: str, clan_tag: str | None, now: datetime, amount: int = 1
    ) -> None:
        hour = now.strftime("%Y-%m-%dT%H")
        await self.db.execute(
            "INSERT INTO activity (player_tag, hour, clan_tag, count) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (player_tag, hour) DO UPDATE SET count = count + excluded.count",
            (player_tag, hour, clan_tag or "", amount),
        )
        await self.db.execute(
            "UPDATE players SET last_seen = ? WHERE player_tag = ?", (_iso(now), player_tag)
        )
        await self._bump_season(player_tag, clan_tag, now, activity=amount)

    async def _bump_season(self, player_tag: str, clan_tag: str | None, now: datetime, **cols: int):
        cols = {k: v for k, v in cols.items() if v}
        if not cols:
            return
        names = ", ".join(cols)
        placeholders = ", ".join("?" * len(cols))
        updates = ", ".join(f"{k} = {k} + excluded.{k}" for k in cols)
        await self.db.execute(
            f"INSERT INTO season_stats (season_id, player_tag, clan_tag, {names}) "
            f"VALUES (?, ?, ?, {placeholders}) "
            f"ON CONFLICT (season_id, player_tag, clan_tag) DO UPDATE SET {updates}",
            (game_season(now).id, player_tag, clan_tag or "", *cols.values()),
        )

    async def _save_snapshot(self, key: str, data: dict, now: datetime) -> None:
        """Write a snapshot only when it changed; otherwise just record the read time. The time
        matters: a restart takes a player's as their last read, and the privacy cleanup deletes
        snapshots that haven't been read for a while."""
        rollbacks = getattr(self.db, "rollbacks", 0)
        if rollbacks != self._rollbacks_seen:  # a rollback may have undone writes we remember
            self._saved.clear()
            self._rollbacks_seen = rollbacks
        digest = _digest(data)
        if self._saved.get(key) == digest and await self.db.touch_snapshot(key, _iso(now)):
            return
        await self.db.save_snapshot(key, data, _iso(now))
        self._saved[key] = digest

    # ------------------------------------------------------------------ clans

    async def _poll_clans(self) -> None:
        _LOOP.set("clans")
        now = _utcnow()
        started, errors = asyncio.get_running_loop().time(), self.api_errors
        tags = await self.db.all_clan_tags()
        await run_workers(
            tags,
            lambda t: self._isolated(self._poll_clan(t, now, clock=_utcnow), "clan", t),
            workers=self._workers,
        )
        self._cycle_done("clans", now)
        self._finish_cycle("clans", started, errors, self.bot.config.clan_poll_seconds, reads=len(tags))

    async def _poll_clan(self, tag: str, now: datetime, clock: Callable[[], datetime] | None = None) -> None:
        """Read one clan and store what changed since its last read. ``now``: when the cycle began;
        with a ``clock``, a read the API answered after the daily reset is dated by the answer, so
        that whoever left after the reset never counts as gone before it."""
        clan = await self._guarded(self.coc.get_clan(tag))
        if clan is None:
            return
        answered = clock() if clock is not None else now
        new = ClanSnap.from_coc(clan)
        async with self.db.batch():
            # Looked up only now: /setup clan and the cycle can be reading the same clan at once.
            old, last_read = self._clans.get(tag), self._clan_seen.get(tag)
            if old is not None and len(old.members) > 1 and not new.members:
                log.warning("Clan %s came without its members: not counted as a read", tag)
                return  # or everyone would count as having left
            if last_read is not None and now < last_read <= answered:
                return  # overtaken by the other read: this answer may be the older of the two
            now = read_time(now, answered)
            await self._store_clan(clan, new, now)
            events = await self._apply_clan_diff(old, new, now, last_read) if old is not None else []
            await self._catch_up_donations(new, now)
            await self._save_snapshot(f"clan:{tag}", new.to_json(), now)
        # Only now that it's stored: if that failed, the next read finds the same changes again.
        self._clans[tag] = new
        self._note_members(tag, old, new, now)
        for event in events:
            self.dispatch(event)

    def _note_members(self, tag: str, old: ClanSnap | None, new: ClanSnap, now: datetime) -> None:
        """Remember each member's league as of this read, and flag the members whose entry shows
        they played since the last one, so the next player cycle reads them."""
        prev = self._clan_seen.get(tag)
        across_reset = prev is None or crossing_between(prev, now).day
        for member_tag, member in new.members.items():
            before = old.members.get(member_tag) if old is not None else None
            if before is not None and looks_active(before, member, across_reset=across_reset):
                self._active.add(member_tag)
            self._member_league[member_tag] = (member.league, now)
        self._clan_seen[tag] = now

    async def _store_clan(self, clan: Any, snap: ClanSnap, now: datetime) -> None:
        badge = getattr(getattr(clan, "badge", None), "url", None)
        await self.db.execute(
            "INSERT INTO clans (clan_tag, name, level, member_count, war_league, capital_league, "
            "badge_url, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (clan_tag) DO "
            "UPDATE SET name = excluded.name, level = excluded.level, "
            "member_count = excluded.member_count, war_league = excluded.war_league, "
            "capital_league = excluded.capital_league, badge_url = excluded.badge_url, "
            "updated_at = excluded.updated_at",
            (
                snap.tag,
                snap.name,
                snap.level,
                len(snap.members),
                snap.war_league,
                snap.capital_league,
                badge,
                _iso(now),
            ),
        )
        # Lightweight member info so clan views work before the player loop catches up.
        await self.db.executemany(
            "INSERT INTO players (player_tag, name, town_hall, exp_level, trophies, league, "
            "clan_tag, clan_role, builder_trophies, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (player_tag) DO UPDATE SET name = excluded.name, "
            "town_hall = excluded.town_hall, exp_level = excluded.exp_level, "
            "trophies = excluded.trophies, league = excluded.league, "
            "clan_tag = excluded.clan_tag, clan_role = excluded.clan_role, "
            "builder_trophies = excluded.builder_trophies, updated_at = excluded.updated_at",
            [
                (
                    m.tag,
                    m.name,
                    m.town_hall,
                    m.exp_level,
                    m.trophies,
                    m.league,
                    snap.tag,
                    m.role,
                    m.builder_trophies,
                    _iso(now),
                )
                for m in snap.members.values()
            ],
        )

    async def _apply_clan_diff(
        self, old: ClanSnap, new: ClanSnap, now: datetime, last_read: datetime | None
    ) -> list[ev.ClashEvent]:
        """Store what changed between two reads of a clan, and return its events. ``last_read``: when
        ``old`` was read (None: not known)."""
        events: list[ev.ClashEvent] = []
        d = diff_clan(old, new)
        count = len(new.members)
        same_season = last_read is not None and last_read >= game_season(now).start
        for m in d.joined:
            await self.db.execute(
                "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
                "VALUES (?, ?, 'join', ?, ?)",
                (new.tag, m.tag, _iso(now), _iso(last_read)),
            )
            if minutes_ago(last_read, now):
                await self._record_activity(m.tag, new.tag, now)
            events.append(ev.MemberJoined(new.tag, new.name, m, count))
            if same_season and (m.donations or m.received):
                # Their counters restarted as they joined: all of this was since the clan's last read.
                await self._bump_season(m.tag, new.tag, now, donations=m.donations, received=m.received)
                events.append(ev.DonationsChanged(new.tag, new.name, m.tag, m.name, m.donations, m.received))
        for m in d.left:
            await self.db.execute(
                "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
                "VALUES (?, ?, 'leave', ?, ?)",
                (new.tag, m.tag, _iso(now), _iso(last_read)),
            )
            await self.db.execute(
                "UPDATE players SET clan_tag = NULL, clan_role = NULL WHERE player_tag = ? AND clan_tag = ?",
                (m.tag, new.tag),
            )
            events.append(ev.MemberLeft(new.tag, new.name, m, count))
        for before, after in d.role_changes:
            events.append(ev.RoleChanged(new.tag, new.name, after.tag, after.name, before.role, after.role))
        for m, donated, received in d.donations:
            await self._bump_season(m.tag, new.tag, now, donations=donated, received=received)
            if donated:
                await self._record_activity(m.tag, new.tag, now)
            events.append(ev.DonationsChanged(new.tag, new.name, m.tag, m.name, donated, received))
        for attr, a, b in d.clan_changes:
            events.append(ev.ClanAttributeChanged(new.tag, new.name, attr, a, b))
        settings = diff_settings(old.settings, new.settings)
        if settings:
            events.append(ev.ClanSettingsChanged(new.tag, new.name, tuple(settings)))
        return events

    async def _catch_up_donations(self, clan: ClanSnap, now: datetime) -> None:
        """Raise the members' stored donations of this season to the game's own counts, which start with
        the season and with each stay in a clan: so they can't be too high, and know what was given
        before the clan was added or while the bot was off. When isn't known, so nobody is told and
        nobody counts as seen for it."""
        season = game_season(now)
        if now - season.start < DONATIONS_RESTARTED:
            return
        await self.db.executemany(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, received) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (season_id, player_tag, clan_tag) DO UPDATE SET "
            "donations = MAX(donations, excluded.donations), received = MAX(received, excluded.received) "
            "WHERE excluded.donations > donations OR excluded.received > received",
            [
                (season.id, m.tag, clan.tag, m.donations, m.received)
                for m in clan.members.values()
                if m.donations or m.received
            ],
        )

    # ------------------------------------------------------------------ players

    async def followed_tags(self) -> set[str]:
        """Tags from the registered player sources (e.g. legend follows)."""
        tags: set[str] = set()
        for source in self._player_sources.values():
            try:
                tags.update(await source())
            except Exception:
                log.exception("Player source failed")
        return tags

    async def player_tags_to_poll(self) -> set[str]:
        rows = await self.db.fetchall(
            "SELECT player_tag FROM players WHERE clan_tag IN (SELECT clan_tag FROM guild_clans)"
        )
        tags = {r["player_tag"] for r in rows}
        tags.update(await self.db.all_linked_tags())
        tags.update(await self.followed_tags())
        return tags

    def _league_of(self, tag: str) -> str | None:
        """The player's league from whichever is newer: their last read, or the latest clan read
        listing them (so a weekly promotion into Legend I counts straight away)."""
        player, seen = self._players.get(tag), self._player_seen.get(tag)
        member = self._member_league.get(tag)
        if member is not None and (player is None or seen is None or member[1] > seen):
            return member[0]
        return player.league if player is not None else None

    async def _poll_players(self) -> None:
        """Read followed and Legend I players every cycle, then due and quiet players while the
        cycle's time budget lasts. Players not reached keep their place for the next cycle."""
        _LOOP.set("players")
        now = datetime.now(UTC)
        loop = asyncio.get_running_loop()
        started, errors = loop.time(), self.api_errors
        interval = self.bot.config.player_poll_seconds
        deadline = started + QUIET_BUDGET_SHARE * interval
        tags = await self.player_tags_to_poll()
        if not tags:  # nobody to read: up to date
            self._cycle_done("players", datetime.now(UTC))
            return
        last_read = ChainMap(self._player_tried, self._player_seen)  # last attempt, else last read
        # Quiet reads wait for the daily ranking only when the bot is too busy to read everyone; that
        # pause isn't falling behind.
        paused = self.ranking_running and self._busy
        plan = plan_player_reads(
            tags,
            followed=await self.followed_tags(),
            league_of=self._league_of,
            last_read=last_read,
            flagged=self._active,
            now=now,
            refresh=self.BATTLELOG_REFRESH,
            include_quiet=not paused,
            battlelog_read=ChainMap(self._battlelog_fetched, self._player_seen),
        )

        def read(tag: str) -> Awaitable[None]:
            at = read_time(now, datetime.now(UTC))  # the cycle's time, unless the reset passed since
            self._player_tried[tag] = at
            return self._isolated(self._poll_player(tag, at), "player", tag)

        read_always = await run_workers(plan.always, read, workers=self._workers)
        budgeted = plan.due + plan.quiet
        read_budgeted = await run_workers(
            budgeted, read, workers=self._workers, keep_going=lambda: loop.time() < deadline
        )
        self._last_player_cycle = outcome = CycleOutcome(
            read_always, read_budgeted, len(budgeted) - read_budgeted
        )
        if not paused:
            self._busy = outcome.not_reached > 0
        self._cycle_done("players", now)
        end = datetime.now(UTC)
        seen = [last_read[t] for t in tags if t in last_read]
        self._finish_cycle(
            "players",
            started,
            errors,
            interval,
            reads=outcome.read_always + outcome.read_budgeted,
            not_reached=outcome.not_reached,
            oldest_read_age=(end - min(seen)).total_seconds() if seen and not paused else None,
        )

    def _finish_cycle(
        self, name: str, started: float, errors_before: int, interval: float, **numbers
    ) -> None:
        """Report a finished cycle (``started``: the loop clock at its start) to the pace monitor."""
        seconds = asyncio.get_running_loop().time() - started
        stats = CycleStats(name, seconds, interval, errors=self.api_errors - errors_before, **numbers)
        self._record_cycle(stats, datetime.now(UTC))

    def _record_cycle(self, stats: CycleStats, now: datetime) -> None:
        """Log once when collection starts falling behind, and once when it has caught up. Not
        while the API is down: reads that fail slowly aren't a sign the bot needs more keys."""
        if self.in_maintenance:
            return
        change = self.pace.record(stats, now)
        if change == "behind":
            players = self.pace.last.get("players")
            oldest = players.oldest_read_age if players and players.oldest_read_age is not None else 0
            cycles = ", ".join(
                f"{s.name} {s.seconds:.0f}s of {s.interval:.0f}s" for s in self.pace.last.values()
            )
            log.warning(
                "Collection is falling behind (last cycles: %s; oldest player read %d min ago; %d API "
                "errors last cycle). To keep up, add API keys (COC_KEY_COUNT, or more COC_API_TOKENS) or "
                "move to a bigger server.",
                cycles,
                oldest // 60,
                stats.errors,
            )
        elif change == "recovered":
            log.info("Collection has caught up")

    def _player_memory(self) -> tuple[dict[str, Any], ...]:
        """What a player's read changes in memory before it's stored."""
        return self._battle_cursors, self._battlelog_fetched, self._rises, self._attack_counted

    @asynccontextmanager
    async def _storing_player(self, tag: str, before: Sequence[Any]) -> AsyncIterator[list[ev.ClashEvent]]:
        """Store one read of a player as one batch, collecting its events: they're for sending once
        it's committed. If that fails, the memory goes back to ``before`` (of :meth:`_player_memory`),
        so the next read finds the same changes again, posts them once and has no trophies to explain."""
        events: list[ev.ClashEvent] = []
        token = _HELD.set(events)
        try:
            async with self.db.batch():
                yield events
        except BaseException:
            for memory, value in zip(self._player_memory(), before, strict=True):
                memory.pop(tag, None)
                if value is not None:
                    memory[tag] = value
            raise
        finally:
            _HELD.reset(token)

    async def _poll_player(self, tag: str, now: datetime) -> None:
        player = await self._guarded(self.coc.get_player(tag))
        if player is None:
            return
        before = [memory.get(tag) for memory in self._player_memory()]
        new = PlayerSnap.from_coc(player)
        old, seen = self._players.get(tag), self._player_seen.get(tag)
        crossing = crossing_between(seen, now) if old is not None else NO_CROSSING
        logged: tuple[list[Battle], set[str]] | None = (
            None  # (ranked battles in log, keys new since last read)
        )
        first_look = False  # no earlier read of this player's battle log: everything is backfill
        attacked: bool | None = None  # since the last read, by the battle log (None: it can't tell)
        if self._wants_battlelog(tag, old, new, now):
            battles = await self._fetch_battlelog(tag)
            if battles is not None:
                self._battlelog_fetched[tag] = now
                self._rises.pop(tag, None)  # here the log is followed: attacks count without it
                prev = self._battle_cursors.get(tag)
                if old is not None and not is_tracked_ranked(old.league):
                    prev = None  # from an earlier stay up here: what they did below since is no news
                first_look = prev is None or prev.timestamp is None
                fresh, cursor = take_new(battles, prev)
                self._battle_cursors[tag] = replace(cursor)  # a copy: storing the battles changes it
                note_unknown_types(fresh)
                logged = ([b for b in battles if b.ranked], {b.key for b in fresh})
                if first_look and seen is not None:
                    attacked = any(b.attack for b in battles_since(battles, seen))
                else:
                    attacked = any(b.attack for b in fresh)
        elif is_tracked_ranked(new.league):
            attacked = False  # if they did, the log's next read, minutes from now, tells
        elif old is not None and seen is not None:
            attacked = await self._attack_behind_rise(old, new, now, seen)
        async with self._storing_player(tag, before) as events:
            await self._store_player(new, now)
            if logged is not None:
                late = await self._sync_battles(old, new, *logged, now, crossing, first_look=first_look)
                attacked = attacked or late
            if old is not None:
                await self._apply_player_diff(
                    old,
                    new,
                    now,
                    battle_log_read=logged is not None,
                    attacked=attacked,
                    crossing=crossing,
                    seen=seen,
                )
            else:
                await self._ensure_name(new, now)
            await self._update_legend_day(new, now)
            if crossing.prev_day is not None:
                await self._settle_rank(tag, crossing.prev_day)
            await self._save_snapshot(f"player:{tag}", new.to_json(), now)
            if tag in self._battle_cursors:
                await self._save_snapshot(f"battles:{tag}", self._battle_cursors[tag].to_json(), now)
        self._players[tag] = new
        self._player_seen[tag] = now
        self._active.discard(tag)
        for event in events:
            self.dispatch(event)

    BATTLELOG_REFRESH = timedelta(minutes=10)

    def _wants_battlelog(self, tag: str, old: PlayerSnap | None, new: PlayerSnap, now: datetime) -> bool:
        """Read the battle log for ranked players when trophies moved, and periodically otherwise
        (a 0-trophy defense doesn't move trophies)."""
        if not (is_tracked_ranked(new.league) or (old is not None and is_tracked_ranked(old.league))):
            return False
        if tag not in self._battle_cursors or old is None or old.trophies != new.trophies:
            return True
        last = self._battlelog_fetched.get(tag)
        return last is None or now - last >= self.BATTLELOG_REFRESH

    async def _attack_behind_rise(
        self, old: PlayerSnap, new: PlayerSnap, now: datetime, seen: datetime
    ) -> bool | None:
        """Below Dragon League 28, where battles aren't followed: whether the player's trophies rose
        since the last read (``seen``) because they attacked (None: nothing to look up). Defenses gain
        trophies there too, so the battle log is read for it, if nothing else shows them online. It's
        read again with the next reads of the player while an attack may still be missing from it."""
        rise = self._rises.pop(new.tag, None)
        if has_activity(old, new):
            self._attack_counted[new.tag] = now  # one sign of life is enough for all until now
            return None
        # Each week starts at 0 and only goes up: a lower count was won in a new week.
        if new.trophies not in (0, old.trophies):
            rise = (rise[0] if rise else seen, now)
        if rise is None:
            return None
        battles = battles_since(await self._fetch_battlelog(new.tag) or (), rise[0])
        # When a defense follows an attack within minutes, the look back finds that attack again.
        counted = self._attack_counted.get(new.tag)
        attacks = [
            b.occurred_at for b in battles if b.attack and (counted is None or b.occurred_at > counted)
        ]
        if attacks:
            self._attack_counted[new.tag] = max(attacks)
        elif now - rise[1] < BATTLE_LAG:
            self._rises[new.tag] = rise
        return bool(attacks)

    async def _fetch_battlelog(self, tag: str) -> list[Battle] | None:
        if getattr(self.coc, "http", None) is None:
            return None
        result = await self._guarded(fetch_battles(self.coc, tag))
        return result[0] if result is not None else None

    async def _store_player(self, p: PlayerSnap, now: datetime) -> None:
        await self.db.execute(
            "INSERT INTO players (player_tag, name, town_hall, exp_level, trophies, best_trophies, "
            "league, war_stars, attack_wins, defense_wins, war_opted_in, clan_tag, clan_role, "
            "heroes_total, builder_hall, builder_trophies, builder_league, hero_pct, rushed_pct, "
            "cwl_stars_total, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (player_tag) DO UPDATE SET "
            "name = excluded.name, town_hall = excluded.town_hall, "
            "exp_level = excluded.exp_level, trophies = excluded.trophies, "
            "best_trophies = excluded.best_trophies, league = excluded.league, "
            "war_stars = excluded.war_stars, attack_wins = excluded.attack_wins, "
            "defense_wins = excluded.defense_wins, war_opted_in = excluded.war_opted_in, "
            "clan_tag = excluded.clan_tag, clan_role = excluded.clan_role, "
            "heroes_total = excluded.heroes_total, builder_hall = excluded.builder_hall, "
            "builder_trophies = excluded.builder_trophies, "
            "builder_league = excluded.builder_league, hero_pct = excluded.hero_pct, "
            "rushed_pct = excluded.rushed_pct, cwl_stars_total = excluded.cwl_stars_total, "
            "updated_at = excluded.updated_at",
            (
                p.tag,
                p.name,
                p.town_hall,
                p.exp_level,
                p.trophies,
                p.best_trophies,
                p.league,
                p.war_stars,
                p.attack_wins,
                p.defense_wins,
                None if p.war_opted_in is None else int(p.war_opted_in),
                p.clan_tag,
                p.clan_role,
                p.heroes_total,
                p.builder_hall,
                p.builder_trophies,
                p.builder_league,
                p.hero_pct,
                p.rushed_pct,
                p.cwl_stars,
                _iso(now),
            ),
        )
        if p.cwl_stars > 0:  # 0 also means "not in the payload": a mark of 0 would fake a season
            await cwl_stars.record(self.db, p.tag, p.cwl_stars, now)

    async def _ensure_name(self, p: PlayerSnap, now: datetime) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO player_names (player_tag, name, first_seen) VALUES (?, ?, ?)",
            (p.tag, p.name, _iso(now)),
        )

    async def _apply_player_diff(
        self,
        old: PlayerSnap,
        new: PlayerSnap,
        now: datetime,
        *,
        battle_log_read: bool = False,
        attacked: bool | None = None,
        crossing: Crossing = NO_CROSSING,
        seen: datetime | None = None,
    ) -> None:
        """Events and stats from what changed between two snapshots of a player. ``attacked``: see
        :func:`has_activity`. ``seen``: when ``old`` was taken (None: not known)."""
        clan = new.clan_tag
        if old.clan_tag != new.clan_tag:
            self.dispatch(ev.PlayerClanChanged(new.tag, new.name, old.clan_tag, new.clan_tag, new.clan_name))
        if old.units:  # need a baseline; snapshots from older versions have none
            changes = diff_units(old.units, new.units)
            if changes:
                self.dispatch(ev.UnitsUpgraded(clan, new.tag, new.name, new.town_hall, tuple(changes)))
            boosted = tuple(t for t in new.super_troops if t not in old.super_troops)
            if boosted:
                self.dispatch(ev.SuperTroopsBoosted(clan, new.tag, new.name, boosted))
        if old.name != new.name:
            await self._ensure_name(new, now)
            self.dispatch(ev.NameChanged(clan, new.tag, old.name, new.name))
        if new.town_hall > old.town_hall:
            self.dispatch(ev.TownHallUpgraded(clan, new.tag, new.name, old.town_hall, new.town_hall))
        if old.league != new.league:
            self.dispatch(ev.LeagueChanged(clan, new.tag, new.name, old.league, new.league, new.trophies))
            if is_legend_one(new.league) and not is_legend_one(old.league):
                await self.db.execute(
                    "INSERT OR IGNORE INTO legend_promotions (player_tag, legend_day) VALUES (?, ?)",
                    (new.tag, legend_day_id(now)),
                )
                # The day may have started from a stale lower-tier count: begin it in Legend I.
                await self._restart_day(new.tag, legend_day_id(now), new.trophies)
        if old.war_opted_in is not None and old.war_opted_in != new.war_opted_in:
            self.dispatch(ev.WarPreferenceChanged(clan, new.tag, new.name, bool(new.war_opted_in)))

        games_delta = new.games_points - old.games_points
        gold = new.capital_contributions - old.capital_contributions
        wins = new.attack_wins - old.attack_wins
        gained = max(games_delta, gold, wins) > 0
        gained_in, sure = await self._clan_of_gain(old, new, now, seen) if gained else (None, False)
        if games_delta > 0:
            games = clan_games(now)
            games_id = games.id if now >= games.start else None
            if games_id and not games_gain_is_this_event(seen, games):
                log.debug(
                    "Skipped %s's Clan Games gain of %d: it may span an earlier event", new.tag, games_delta
                )
            elif games_id:
                # The game lets a player take part for one clan only: all their points are for the one they
                # surely earned some in. Until then the first one known stays.
                await self.db.execute(
                    "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, "
                    "updated_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT (games_id, player_tag) DO "
                    "UPDATE SET points = points + excluded.points, "
                    "clan_tag = CASE WHEN ? OR clan_tag = '' THEN excluded.clan_tag ELSE clan_tag END, "
                    "updated_at = excluded.updated_at",
                    (games_id, new.tag, gained_in or "", games_delta, _iso(now), sure),
                )
                row = await self.db.fetchone(
                    "SELECT clan_tag, points FROM clan_games_points WHERE games_id = ? AND player_tag = ?",
                    (games_id, new.tag),
                )
                self.dispatch(
                    ev.ClanGamesProgress(
                        row["clan_tag"] or None, new.tag, new.name, games_delta, row["points"]
                    )
                )

        if max(gold, wins) > 0 and not gain_is_this_season(seen, now):
            log.debug(
                "Skipped %s's gain of %d Capital Gold and %d attack wins: it may be last season's",
                new.tag,
                max(gold, 0),
                max(wins, 0),
            )
            gold = wins = 0
        if gold > 0:
            await self._bump_season(new.tag, gained_in, now, capital_gold=gold)
            self.dispatch(ev.CapitalContribution(gained_in, new.tag, new.name, gold))
        if wins > 0:
            await self._bump_season(new.tag, gained_in, now, attack_wins=wins)

        played = has_activity(old, new, attacked=attacked, across_reset=crossing.day)
        joined = clan not in (None, old.clan_tag) and minutes_ago(seen, now)
        if not played and (joined or new.donations > old.donations):
            # A tracked clan's own read notes joins and donations too: once is enough.
            played = not (clan and await self.db.guilds_for_clan(clan))
        if played:
            await self._record_activity(new.tag, clan, now)

        if not battle_log_read and not crossing.day:
            # Battle log unavailable this poll: infer from the trophy change. Changes across a
            # reset are autofill or reset adjustments, not battles, so they're skipped here.
            await self._record_inferred(old, new, now)

    async def _clan_of_gain(
        self, old: PlayerSnap, new: PlayerSnap, now: datetime, seen: datetime | None
    ) -> tuple[str | None, bool]:
        """The clan that what a player gained since their last read (``seen``) counts for, and whether
        that's sure: the one they were in at both reads, for sure if those were minutes apart. If they
        changed clans, probably the one of that read if it was minutes ago; else none, as they may have
        gained it anywhere."""
        if seen is None:
            return None, False
        recent = minutes_ago(seen, now)
        if new.clan_tag is not None and new.clan_tag == old.clan_tag:
            came_back = await self.db.fetchval(
                "SELECT 1 FROM clan_membership_events WHERE player_tag = ? AND clan_tag = ? "
                "AND kind = 'join' AND occurred_at > ? LIMIT 1",
                (new.tag, new.clan_tag, _iso(seen)),
            )
            if not came_back:
                return new.clan_tag, recent
        return old.clan_tag if recent else None, False

    async def _record_inferred(self, old: PlayerSnap, new: PlayerSnap, now: datetime) -> None:
        clan = new.clan_tag
        day = legend_day_id(now)
        battles = infer_battles(old, new)
        if battles:  # a day with all its battles logged has no room for a guess
            full = await self._full_kinds(new, day)
            battles = [b for b in battles if b.kind not in full]
        if battles:
            season = game_season(now).id
            running = old.trophies
            for b in battles:
                running += b.trophies
                event_id = await self.db.execute(
                    "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, "
                    "trophies, trophies_after, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (new.tag, day, season, b.kind, b.trophies, running, _iso(now)),
                )
                self.dispatch(
                    ev.LegendBattle(
                        new.tag, new.name, clan, b.kind, b.trophies, running, now, day, event_id=event_id
                    )
                )

    async def _sync_battles(
        self,
        old: PlayerSnap | None,
        new: PlayerSnap,
        ranked_log: list[Battle],
        fresh_keys: set[str],
        now: datetime,
        crossing: Crossing = NO_CROSSING,
        *,
        first_look: bool = False,
    ) -> bool:
        """Make legend_events match the player's battle log for the current season.

        Records every ranked battle in the log that isn't stored yet (backfilling the last ~2 days
        on first sight and filling gaps after downtime). Alerts go out only for battles new since
        the previous read. Trophies come from the Legend I rule, or from the observed trophy
        change for other tiers. Trophy changes no battle explains are, depending on timing:
        carried until their battle shows up; the game's autofilled defenses (at a daily reset);
        or a reset adjustment such as the weekly floor or season reset to 5000 (ignored). They're
        settled once the battles are stored: after a gap in polling, one read can bring the end of
        the day before the reset together with the start of the new one.

        Battles can reach the log late, after newer ones (so they aren't "fresh"). Such a late battle
        explains the trophy change carried for it, or replaces the guess recorded from that change;
        either way it's counted once. On ``first_look`` everything is backfill instead. Returns whether
        a late one is an attack.
        """
        cursor = self._battle_cursors[new.tag]
        season_start = game_season(now).start
        ranked = sorted((b for b in ranked_log if b.occurred_at >= season_start), key=lambda b: b.timestamp)
        existing: dict[str, int] = {}
        if ranked:
            rows = await self.db.fetchall(
                "SELECT battle_time, kind, opponent_tag, trophies FROM legend_events "
                "WHERE player_tag = ? AND battle_time IS NOT NULL AND battle_time >= ?",
                (new.tag, ranked[0].timestamp),
            )
            existing = {
                f"{r['battle_time']}|{'A' if r['kind'] == 'attack' else 'D'}|{r['opponent_tag']}": r[
                    "trophies"
                ]
                for r in rows
            }
        missing = [b for b in ranked if b.key not in existing]

        day_start = legend_day_bounds(now)[0]
        since_reset = sum(rule_trophies(b) or 0 for b in missing if b.occurred_at >= day_start)
        hidden = reset_hides_change(old, new, crossing, since_reset)
        delta = new.trophies - old.trophies if old is not None else 0
        # Too big a change isn't battles; a read across the reset covers two days of them.
        most = MAX_PLAUSIBLE_DELTA * (2 if crossing.day else 1)
        plausible = old is not None and old.league == new.league and abs(delta) <= most
        carried = cursor.pending_delta
        total = 0 if hidden else carried + (delta if plausible else 0)
        values = battle_trophies(missing, fresh_keys, total, defenses_gain=defenses_gain(new.league))
        late_keys: set[str] = set()
        if not first_look and old is not None:
            # Only today's: a change carried over the reset was settled there (auto defenses).
            late_keys = {b.key for b in missing if b.occurred_at >= day_start} - fresh_keys
        counted = [
            (b, v)
            for b, v in zip(missing, values, strict=True)
            if (b.key in fresh_keys or b.key in late_keys) and b.battle_type != "ranked"  # see below
        ]
        explained = sum(v for _, v in counted)
        # Trophy-change guesses covering the same window are superseded by the real battles; their
        # trophies were already taken out of the carried change, so they count back in here.
        guesses = []
        if missing:
            guesses = await self.db.fetchall(
                "SELECT id, trophies FROM legend_events WHERE player_tag = ? AND battle_time IS NULL "
                "AND (battle_type IS NULL OR battle_type != 'autofill') AND occurred_at >= ?",
                (new.tag, _iso(missing[0].occurred_at - timedelta(minutes=15))),
            )
        replaced = sum(g["trophies"] for g in guesses) if late_keys or fresh_keys else 0
        residual = total - explained + replaced
        if defenses_gain(new.league):
            # Below Legend I attacks and defenses both gain trophies, so a rise without its battle
            # doesn't say which of the two it was: only the battle log, scored by the
            # stars/destruction rule, counts there. Nothing to carry or infer.
            residual = 0

        # The day before the reset ended where its battles left the last count seen, not at what the
        # new count walks back to: its auto defenses and the weekly floor came in between.
        day_end: int | None = None
        if crossing.prev_day and old is not None and is_legend_one(old.league):
            before_reset = sum(v for b, v in counted if b.occurred_at < day_start)
            day_end = old.trophies - carried + before_reset - replaced
        if missing:
            trophies = {**existing, **{b.key: v for b, v in zip(missing, values, strict=True)}}
            await self._store_battles(new, ranked, missing, trophies, guesses, fresh_keys, day_start, day_end)

        if crossing.day and old is not None:
            # A change that can't be read (see plausible) says nothing about auto defenses.
            unexplained = residual if plausible else 0
            await self._record_autofill(old, crossing.prev_day, unexplained, estimate=hidden)
            cursor.pending_delta, cursor.pending_since = 0, None
        elif old is not None and not plausible:
            # The count can't be compared with the last one (a season reset the API shows late, a new
            # league), so it says nothing about the battles.
            await self._late_reset(old, new, now)
            cursor.pending_delta, cursor.pending_since = 0, None
        elif residual:
            # Trophies moved but the battle isn't in the log yet: carry the change.
            cursor.pending_delta = residual
            cursor.pending_since = cursor.pending_since or _iso(now)
            if abs(residual) > MAX_PLAUSIBLE_DELTA:
                cursor.pending_delta, cursor.pending_since = 0, None
            elif old is not None and now - datetime.fromisoformat(cursor.pending_since) >= PENDING_TIMEOUT:
                # No matching battle ever appeared (e.g. a battle type this version doesn't know
                # yet): record the change the old, inferred way.
                cursor.pending_delta, cursor.pending_since = 0, None
                if await self._late_reset(old, new, now):
                    pass  # the weekly floor / season reset reached the API late: not a battle
                elif not await self._record_late_autofill(new, residual, now):
                    await self._record_inferred(replace(new, trophies=new.trophies - residual), new, now)
        else:
            cursor.pending_delta, cursor.pending_since = 0, None
        return any(b.attack for b in missing if b.key in late_keys)

    async def _store_battles(
        self,
        new: PlayerSnap,
        ranked: Sequence[Battle],
        missing: Sequence[Battle],
        trophies: Mapping[str, int],
        guesses: Iterable[Any],
        fresh_keys: set[str],
        day_start: datetime,
        day_end: int | None,
    ) -> None:
        """Store the ``missing`` battles of the ``ranked`` log (oldest first) in place of the
        ``guesses`` made for them, and alert for the fresh ones. The count after each is walked back
        from the current one; ``day_end``, when known, is the count just before the reset at
        ``day_start``."""
        after: dict[str, int] = {}
        running = new.trophies
        for b in reversed(ranked):
            if day_end is not None and b.occurred_at < day_start:
                running, day_end = day_end, None
            after[b.key] = running
            if b.battle_type != "ranked":  # lower-tier battles all get the count of this read
                running -= trophies.get(b.key, 0)

        for g in guesses:
            await self.db.execute("DELETE FROM legend_events WHERE id = ?", (g["id"],))
        for b in missing:
            t, at = trophies[b.key], b.occurred_at
            day = legend_day_id(at)
            event_id = await self.db.execute(
                "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
                "trophies_after, occurred_at, battle_type, opponent_tag, opponent_name, opponent_th, "
                "stars, destruction, army_share_code, battle_time) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new.tag,
                    day,
                    game_season(at).id,
                    b.kind,
                    t,
                    after[b.key],
                    _iso(at),
                    b.battle_type,
                    b.opponent_tag,
                    b.opponent_name,
                    b.opponent_th,
                    b.stars,
                    b.destruction,
                    b.army_share_code,
                    b.timestamp,
                ),
            )
            if b.key in fresh_keys:
                self.dispatch(
                    ev.LegendBattle(
                        new.tag,
                        new.name,
                        new.clan_tag,
                        b.kind,
                        t,
                        after[b.key],
                        at,
                        day,
                        event_id=event_id,
                        battle_type=b.battle_type,
                        opponent_tag=b.opponent_tag,
                        opponent_name=b.opponent_name,
                        opponent_th=b.opponent_th,
                        stars=b.stars,
                        destruction=b.destruction,
                        army_share_code=b.army_share_code,
                    )
                )
        for day in sorted({legend_day_id(b.occurred_at) for b in missing}):
            for kind in await self._full_kinds(new, day):  # guesses left over once it's complete
                await self.db.execute(
                    "DELETE FROM legend_events WHERE player_tag = ? AND legend_day = ? AND kind = ? "
                    "AND battle_type IS NULL",
                    (new.tag, day, kind),
                )
            await self._rebuild_legend_day(new.tag, day)

    async def _daily_cap(self, tag: str, league: str | None, day: str) -> int:
        """Attacks (and defenses) ``day`` allows: 8 in Legend I, 7 on the day of the promotion there;
        0 for the tiers below, which have no daily limit."""
        first_day = await self.db.fetchval(
            "SELECT 1 FROM legend_promotions WHERE player_tag = ? AND legend_day = ?", (tag, day)
        )
        return daily_attack_cap(league, first_day=bool(first_day)) or 0

    async def _full_kinds(self, p: PlayerSnap, day: str) -> list[str]:
        """Which of attacks and defenses the player's battle log already shows all of for ``day``."""
        cap = await self._daily_cap(p.tag, p.league, day)
        if not cap:
            return []
        rows = await self.db.fetchall(
            "SELECT kind FROM legend_events WHERE player_tag = ? AND legend_day = ? "
            "AND battle_type = 'legend' GROUP BY kind HAVING COUNT(*) >= ?",
            (p.tag, day, cap),
        )
        return [r["kind"] for r in rows]

    async def _record_late_autofill(self, p: PlayerSnap, residual: int, now: datetime) -> bool:
        """A Legend I trophy drop with no battle behind it, first seen shortly after the daily reset:
        the game's auto defenses for the day that just ended (the API can show them a while after
        the reset, so they miss the reset check). Recorded on that day if it ended short of its
        defenses. Returns whether it was recorded."""
        if residual >= 0 or not is_legend_one(p.league):
            return False
        reset = legend_day_bounds(now)[0]
        if now - reset > LATE_AUTOFILL_WINDOW:
            return False
        prev_day = legend_day_id(reset - timedelta(seconds=1))
        if not await self._record_autofill(p, prev_day, residual):
            return False
        await self._restart_day(p.tag, legend_day_id(now), p.trophies)  # today began after the fill
        return True

    async def _late_reset(self, old: PlayerSnap, p: PlayerSnap, now: datetime) -> bool:
        """Legend I's weekly floor and season reset set trophies to 5000 at Monday's 05:00 UTC reset.
        When the API shows that change late, it isn't a battle: today simply began at 5000. The day
        that just ended keeps its end from before the reset, after its auto defenses (the game fills
        them first): the reset hides their cost, so it's the game's formula."""
        if not is_legend_one(p.league):
            return False
        reset = legend_day_bounds(now)[0]
        if now - reset > LATE_AUTOFILL_WINDOW or ranked_week(now).start != reset:
            return False
        day = legend_day_id(now)
        net = await self.db.fetchval(
            "SELECT COALESCE(SUM(trophies), 0) FROM legend_events WHERE player_tag = ? AND legend_day = ?",
            (p.tag, day),
            0,
        )
        if p.trophies - net != RESET_TROPHIES:
            return False
        prev_day = legend_day_id(reset - timedelta(seconds=1))
        await self._record_autofill(old, prev_day, 0, estimate=True)
        await self._restart_day(p.tag, day, p.trophies)
        return True

    async def _restart_day(self, tag: str, day: str, trophies: int) -> None:
        """Set a legend day's start (BOD) from the current trophies and the day's recorded battles."""
        net = await self.db.fetchval(
            "SELECT COALESCE(SUM(trophies), 0) FROM legend_events WHERE player_tag = ? AND legend_day = ?",
            (tag, day),
            0,
        )
        await self.db.execute(
            "UPDATE legend_days SET start_trophies = ? WHERE player_tag = ? AND legend_day = ?",
            (trophies - net, tag, day),
        )

    async def _record_autofill(
        self, old: PlayerSnap, day: str | None, residual: int, *, estimate: bool = False
    ) -> bool:
        """Record the defenses the game auto-filled for ``day``, the legend day that just ended.

        Legend I: missing = daily cap (8, or 7 on a promotion day) minus real defenses. Usually the
        unexplained trophy drop (``residual``) is their exact total. With ``estimate`` (a weekly
        floor or season reset to 5000, which hides it) each costs what the game charges: the
        average of the day's and the previous day's defenses (utils.ranked.auto_defense_trophies).
        Below Legend I nothing is recorded: ``residual`` is always 0 there (see _sync_battles).
        """
        if day is None or not is_tracked_ranked(old.league):
            return False
        tag = old.tag
        rows = await self.db.fetchall(
            "SELECT kind, battle_type FROM legend_events WHERE player_tag = ? AND legend_day = ?", (tag, day)
        )
        if any(r["battle_type"] == "autofill" for r in rows):
            return False
        real_defenses = sum(1 for r in rows if r["kind"] == "defense")
        day_start, day_end = legend_day_bounds(datetime.fromisoformat(f"{day}T12:00:00+00:00"))
        if is_legend_one(old.league):
            count = await self._daily_cap(tag, old.league, day) - real_defenses
            if count <= 0:
                return False
            if estimate:
                if not rows:  # no battles that day: shielded or not tracked; nothing to estimate
                    return False
                prev_day = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
                defenses = await self.db.fetchall(
                    "SELECT trophies FROM legend_events WHERE player_tag = ? AND kind = 'defense' "
                    "AND legend_day IN (?, ?) AND (battle_type IS NULL OR battle_type != 'autofill')",
                    (tag, prev_day, day),
                )
                each = auto_defense_trophies([r["trophies"] for r in defenses])
                if each is None:
                    return False
                total = each * count
            else:
                if residual >= 0:  # no unexplained loss: shielded day, or nothing was filled
                    return False
                if -residual > count * MAX_TROPHIES_PER_BATTLE:  # more than they can cost
                    return False
                total = residual
        else:
            if estimate or residual <= 0:
                return False
            avg = await self.db.fetchval(
                "SELECT AVG(trophies) FROM legend_events WHERE player_tag = ? AND kind = 'defense' "
                "AND occurred_at >= ? AND trophies > 0",
                (tag, _iso(ranked_week(day_start).start)),
            )
            count = max(1, round(residual / avg)) if avg else 1
            total = residual
        base, rem = divmod(abs(total), count)
        sign = 1 if total >= 0 else -1
        end_row = await self.db.fetchone(
            "SELECT trophies_after FROM legend_events WHERE player_tag = ? AND legend_day = ? "
            "ORDER BY occurred_at DESC, id DESC LIMIT 1",
            (tag, day),
        )
        running = end_row["trophies_after"] if end_row else old.trophies
        at = day_end - timedelta(seconds=1)
        for i in range(count):
            value = sign * (base + (1 if i < rem else 0))
            running += value
            await self.db.execute(
                "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
                "trophies_after, occurred_at, battle_type) VALUES (?, ?, ?, 'defense', ?, ?, ?, 'autofill')",
                (tag, day, game_season(day_start).id, value, running, _iso(at)),
            )
        await self._rebuild_legend_day(tag, day)
        return True

    async def _rebuild_legend_day(self, player_tag: str, day: str) -> None:
        """Start/end trophies for a legend day from its recorded battles."""
        rows = await self.db.fetchall(
            "SELECT trophies, trophies_after, season_id FROM legend_events "
            "WHERE player_tag = ? AND legend_day = ? ORDER BY occurred_at, id",
            (player_tag, day),
        )
        if not rows:
            return
        start, end = rows[0]["trophies_after"] - rows[0]["trophies"], rows[-1]["trophies_after"]
        await self.db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (player_tag, legend_day) DO UPDATE SET "
            "start_trophies = excluded.start_trophies, end_trophies = excluded.end_trophies",
            (player_tag, day, rows[0]["season_id"], start, end),
        )
        await ranks.follow_day_end(self.db, player_tag, day, end)

    async def _update_legend_day(self, p: PlayerSnap, now: datetime) -> None:
        if not is_tracked_ranked(p.league):
            return
        day = legend_day_id(now)
        net_today = await self.db.fetchval(
            "SELECT COALESCE(SUM(trophies), 0) FROM legend_events WHERE player_tag = ? AND legend_day = ?",
            (p.tag, day),
            0,
        )
        # In Legend I, once every trophy change is matched to a battle, the day began at the
        # current count minus today's battles. That beats the first battle's recorded count, which
        # can be taken while the API's count still lags the battle log.
        cursor = self._battle_cursors.get(p.tag)
        settled = (
            is_legend_one(p.league)
            and cursor is not None
            and cursor.timestamp is not None
            and not cursor.pending_delta
        )
        await self.db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, "
            "end_trophies) VALUES (?, ?, ?, ?, ?) ON CONFLICT (player_tag, legend_day) DO "
            "UPDATE SET end_trophies = excluded.end_trophies, start_trophies = CASE WHEN ? "
            "THEN excluded.start_trophies ELSE legend_days.start_trophies END",
            (p.tag, day, game_season(now).id, p.trophies - net_today, p.trophies, settled),
        )

    # ------------------------------------------------------------------ wars

    async def _poll_wars(self) -> None:
        _LOOP.set("wars")
        now = datetime.now(UTC)
        started, errors = asyncio.get_running_loop().time(), self.api_errors
        tags = await self.db.all_clan_tags()
        await run_workers(
            tags, lambda t: self._isolated(self._poll_war(t, now), "war", t), workers=self._workers
        )
        await self._close_untracked_wars(tags, now)
        await self._reread_rounds_closed_blind(now)
        await run_workers(
            tags,
            lambda t: self._isolated(self._read_missing_rounds(t, now), "past CWL round", t),
            workers=self._workers,
        )
        await run_workers(
            tags,
            lambda t: self._isolated(self._poll_cwl_preparation(t), "CWL round", t),
            workers=self._workers,
        )
        self._cycle_done("wars", now)
        self._finish_cycle("wars", started, errors, self.bot.config.war_poll_seconds, reads=len(tags))

    async def _close_untracked_wars(self, tracked: list[str], now: datetime) -> None:
        """End the overdue wars of clans no server tracks any more: they're never polled again, so
        nothing else could finish them. A CWL round is read once more by its war tag first, for
        the attacks made after the clan's last poll (on an API error it waits for the next cycle).
        Otherwise the result was never seen, so it stays unknown. Done quietly (no events): nobody
        follows the clan, and its old wars are no news."""
        marks = ", ".join("?" * len(tracked))
        untracked = f" AND clan_tag NOT IN ({marks})" if tracked else ""
        rows = await self.db.fetchall(
            f"SELECT * FROM wars WHERE state != 'warEnded' AND end_time <= ?{untracked}",
            (_iso(now - WAR_OVERDUE_AFTER), *tracked),
        )
        for row in rows:
            if row["war_type"] == "cwl" and row["war_tag"]:
                read = await self._reread_safely(row, now)
                if read is None or read:
                    continue
            await self.db.execute("UPDATE wars SET state = 'warEnded' WHERE id = ?", (row["id"],))

    async def _reread_rounds_closed_blind(self, now: datetime) -> None:
        """Read again, once a run, the CWL rounds closed without the bot seeing them end (their
        result unknown) in the last ``REREAD_WITHIN``: stored with only the attacks seen by then,
        they'd show the rest as missed. The game may still serve a round by its war tag; one it no
        longer serves stays as it is. Quietly: an old round's attacks and end are no news. At most
        ``REREADS_PER_CYCLE`` a cycle; an API error leaves the rest for the next cycle."""
        rows = await self.db.fetchall(
            "SELECT * FROM wars WHERE war_type = 'cwl' AND state = 'warEnded' AND result IS NULL "
            "AND war_tag IS NOT NULL AND end_time >= ? ORDER BY id",
            (_iso(now - REREAD_WITHIN),),
        )
        todo = [r for r in rows if r["id"] not in self._reread_rounds][:REREADS_PER_CYCLE]
        for row in todo:
            if await self._reread_safely(row, now) is None:
                return
            self._reread_rounds.add(row["id"])

    async def _reread_safely(self, row: Any, now: datetime) -> bool | None:
        """:meth:`_reread_round`, quietly, for a war no poll will read again: a round that can't be
        stored (odd data after a game update) is logged and counts as not served, so it can't stop
        the cycle."""
        try:
            return await self._reread_round(row, now, quiet=True)
        except Exception:
            log.exception("Couldn't read CWL round %s again", row["war_tag"])
            self._reread_rounds.add(row["id"])
            return False

    async def _reread_round(self, row: Any, now: datetime, *, quiet: bool = False) -> bool | None:
        """Read a stored CWL round again by its war tag and store it. True when stored; False when
        the game no longer serves it, or serves another war under that tag (which would be stored
        as a new one); None on an API error or during maintenance, to try again later."""
        errors = self.api_errors
        war = await self._guarded(self.coc.get_league_war(row["war_tag"]))
        if war is None and (self.api_errors != errors or self.in_maintenance):
            return None
        if war is None or _iso(_ts(war.preparation_start_time)) != row["preparation_start"]:
            self._reread_rounds.add(row["id"])  # closed without it: not worth asking again this run
            return False
        await self._store_war(row["clan_tag"], war, now, quiet=quiet)
        return True

    async def _read_missing_rounds(self, clan_tag: str, now: datetime) -> None:
        """Store the rounds of the clan's latest CWL that were fought without the bot: before the clan
        was added, or while the bot was away. Each is asked for once a run while it's recent enough to
        be read again (``REREAD_WITHIN``); an API error leaves the rest for the next cycle. A clan
        added once its CWL was over keeps the one round the API still gives as its current war."""
        season = next(iter(await cwl_seasons(self.db, [clan_tag])), None)
        stored = await stored_cwl_rounds(self.db, clan_tag, season) if season else []
        _, missing = recorded_rounds(stored, over=cwl_is_over(stored, now))
        asked = self._missing_rounds_read
        todo = [n for n in missing if (clan_tag, season, n) not in asked]
        added = await history_start(self.db, clan_tag) if todo else None
        if added is None or (stored[-1]["end_time"] or "") < _iso(max(added, now - REREAD_WITHIN)):
            return
        errors = self.api_errors
        group = await self._cwl_group(clan_tag)
        if self.api_errors != errors or self.in_maintenance:
            return
        rounds = list(getattr(group, "rounds", None) or [])
        if not {r["war_tag"] for r in stored} & {tag for tags in rounds for tag in tags}:
            rounds = []  # another CWL's group: the clan has signed up again
        for n in todo:
            asked.add((clan_tag, season, n))  # also one that can't be stored (odd data after an update)
            tags = rounds[n - 1] if n <= len(rounds) else []
            read = await self._read_fought_round(clan_tag, tags, group, now)
            if read is None:
                asked.discard((clan_tag, season, n))
                return
            if read:
                log.info("Stored round %d of %s's %s CWL, fought without the bot", n, clan_tag, season)

    async def _read_fought_round(
        self, clan_tag: str, war_tags: Sequence[str], group: Any, now: datetime
    ) -> bool | None:
        """Find the clan's war among a CWL round's and store it, quietly: an old round is no news. True
        when stored; False when the game doesn't serve it; None to try again later (an API error,
        maintenance, or a copy of the war from before its end)."""
        errors = self.api_errors
        for tag in war_tags:
            war = await self._guarded(self.coc.get_league_war(tag))
            if self.api_errors != errors or self.in_maintenance:
                return None
            if war is None or clan_tag not in (war.clan.tag, war.opponent.tag):
                continue
            if str(getattr(war.state, "value", war.state)) != "warEnded":
                return None
            await self._store_war(clan_tag, war, now, group, quiet=True)
            return True
        return False

    async def _poll_war(self, clan_tag: str, now: datetime) -> None:
        errors = self.api_errors
        war = await self._guarded(self.coc.get_current_war(clan_tag))
        current = None
        if war is not None and getattr(war, "state", None) not in (None, "notInWar"):
            group = None
            if getattr(war, "is_cwl", False):
                group = await self._cwl_group(clan_tag)
            current = await self._store_war(clan_tag, war, now, group)
        elif war is None and (self.api_errors != errors or self.in_maintenance):
            return  # no answer from the API: overdue wars wait for the next cycle too
        await self._finish_overdue_wars(clan_tag, now, current)

    async def _store_war(
        self, clan_tag: str, war: Any, now: datetime, group: Any = None, *, quiet: bool = False
    ) -> int | None:
        """Store a war as the API shows it, then dispatch its new attacks and state change (unless
        ``quiet``). Returns its row id (None when the war has no preparation start)."""
        prep = _ts(war.preparation_start_time)
        if prep is None:
            return None
        async with self.db.batch():
            war_row, old_state, is_new = await self._upsert_war(clan_tag, war, prep, group)
            await self._store_war_members(war_row["id"], war, clan_tag)
            # What was attacked before the first look at a CWL round's battle day isn't news. Round 1
            # is stored by then, in preparation; the others aren't.
            first_look = is_new or (war.is_cwl and old_state == "preparation")
            new_attacks = await self._store_war_attacks(war_row, war, now, silent=first_look)
            war_row = dict(await self.db.fetchone("SELECT * FROM wars WHERE id = ?", (war_row["id"],)))
            seen = []
            if len(new_attacks) > 1 and not quiet:
                seen = await self.db.fetchall("SELECT * FROM war_attacks WHERE war_id = ?", (war_row["id"],))
        if quiet:
            return war_row["id"]
        for i, (attack, att_name, def_name) in enumerate(new_attacks, 1):
            at_the_time = war_row  # the last one's score is the game's own
            if i < len(new_attacks):
                at_the_time = war_row | score_after(seen, attack["attack_order"], war_row["team_size"])
            self.dispatch(ev.WarAttackMade(clan_tag, at_the_time, attack, att_name, def_name))
        if old_state != war_row["state"]:
            self.dispatch(ev.WarStateChanged(clan_tag, war_row, old_state, war_row["state"]))
        self.dispatch(ev.WarUpdated(clan_tag, war_row))
        return war_row["id"]

    async def _finish_overdue_wars(self, clan_tag: str, now: datetime, current: int | None) -> None:
        """Finish the clan's wars still stored as running well after their end time, other than
        ``current`` (the war just polled). A CWL round is fetched again by its war tag: coc.py's
        current war moves on to the next round the moment one ends. Other wars, and rounds that
        can't be fetched, take their final score from the war log (read at most once a cycle),
        friendly wars excepted: they never reach it. A war that can't be settled now (an API error,
        or the war log doesn't list it yet) is tried again next cycle; only overdue wars cost these
        extra calls."""
        rows = await self.db.fetchall(
            "SELECT * FROM wars WHERE clan_tag = ? AND state != 'warEnded' AND end_time <= ?",
            (clan_tag, _iso(now - WAR_OVERDUE_AFTER)),
        )
        war_log = None  # read once, for every war that needs it
        for row in rows:
            if row["id"] == current:
                continue
            if row["war_type"] == "cwl" and row["war_tag"]:
                read = await self._reread_round(row, now)
                if read is None or read:
                    continue  # stored, or an API error: tried again next cycle
            if row["war_type"] == "friendly":
                await self._close_war(row, None)
                continue
            if war_log is None:
                errors = self.api_errors
                war_log = await self._guarded(self.coc.get_war_log(clan_tag, limit=WAR_LOG_LIMIT))
                if war_log is None and (self.api_errors != errors or self.in_maintenance):
                    return
                war_log = list(war_log or [])  # None without an error: a private war log
            entry = _log_entry_for(war_log, row)
            if entry is None and now - datetime.fromisoformat(row["end_time"]) < WAR_LOG_GRACE:
                continue
            await self._close_war(row, entry)

    async def _close_war(self, row: Any, entry: Any) -> None:
        """Mark a war whose end the bot missed as ended, with the final score from its war log
        ``entry``. Without one the stored score stays and the result is unknown: it's never guessed
        from a war the bot didn't see finish."""
        values: dict[str, Any] = {"state": "warEnded", "result": None}
        if entry is not None:
            ours, theirs = entry.clan, entry.opponent
            values |= dict(
                clan_stars=ours.stars,
                clan_destruction=ours.destruction,
                clan_attacks=ours.attacks_used or row["clan_attacks"],
                opponent_stars=theirs.stars,
                opponent_destruction=theirs.destruction,
                opponent_attacks=theirs.attacks_used,  # None: the war log doesn't count theirs
                result=getattr(entry.result, "value", None)
                or war_result(ours.stars, theirs.stars, ours.destruction, theirs.destruction),
            )
        sets = ", ".join(f"{k} = ?" for k in values)
        await self.db.execute(f"UPDATE wars SET {sets} WHERE id = ?", (*values.values(), row["id"]))
        war_row = dict(await self.db.fetchone("SELECT * FROM wars WHERE id = ?", (row["id"],)))
        self.dispatch(ev.WarStateChanged(row["clan_tag"], war_row, row["state"], "warEnded"))
        self.dispatch(ev.WarUpdated(row["clan_tag"], war_row))

    async def _upsert_war(self, clan_tag: str, war: Any, prep: datetime, group: Any = None):
        clan, opp = _sides(war, clan_tag)
        state = str(getattr(war.state, "value", war.state))
        war_type = "cwl" if war.is_cwl else str(getattr(war.type, "value", war.type) or "random")
        start = _ts(war.start_time)
        if war_type == "random" and start is not None and start - prep == timedelta(hours=24):
            war_type = "friendly"  # the longest of its preparation times: coc.py leaves out whole days
        result = (
            war_result(clan.stars, opp.stars, clan.destruction, opp.destruction)
            if state == "warEnded"
            else None
        )
        existing = await self.db.fetchone(
            "SELECT * FROM wars WHERE clan_tag = ? AND preparation_start = ?",
            (clan_tag, _iso(prep)),
        )
        cwl_round = round_count = None
        group = group or getattr(war, "league_group", None)
        if war.is_cwl and group is not None:
            for i, rnd in enumerate(getattr(group, "rounds", None) or []):
                if war.war_tag in rnd:
                    cwl_round, round_count = i + 1, getattr(group, "number_of_rounds", None)
        if existing is not None:  # a round fetched again by its war tag comes without its group
            cwl_round = cwl_round or existing["cwl_round"]
            round_count = round_count or existing["cwl_round_count"]
        values = dict(
            clan_name=getattr(clan, "name", None),
            clan_badge_url=_badge_url(clan),
            opponent_badge_url=_badge_url(opp),
            opponent_tag=opp.tag,
            opponent_name=opp.name,
            war_type=war_type,
            war_tag=getattr(war, "war_tag", None),
            cwl_season=cwl_season_id(prep) if war.is_cwl else None,
            cwl_round=cwl_round,
            cwl_round_count=round_count,
            state=state,
            team_size=war.team_size,
            attacks_per_member=getattr(war, "attacks_per_member", None) or (1 if war.is_cwl else 2),
            start_time=_iso(_ts(war.start_time)),
            end_time=_iso(_ts(war.end_time)),
            clan_stars=clan.stars,
            clan_destruction=clan.destruction,
            clan_attacks=getattr(clan, "attacks_used", 0) or 0,
            opponent_stars=opp.stars,
            opponent_destruction=opp.destruction,
            opponent_attacks=getattr(opp, "attacks_used", 0) or 0,
            result=result,
        )
        if existing is None:
            cols = ", ".join(values)
            qs = ", ".join("?" * len(values))
            await self.db.execute(
                f"INSERT INTO wars (clan_tag, preparation_start, {cols}) VALUES (?, ?, {qs})",
                (clan_tag, _iso(prep), *values.values()),
            )
            row = await self.db.fetchone(
                "SELECT * FROM wars WHERE clan_tag = ? AND preparation_start = ?",
                (clan_tag, _iso(prep)),
            )
            return row, None, True
        sets = ", ".join(f"{k} = ?" for k in values)
        await self.db.execute(f"UPDATE wars SET {sets} WHERE id = ?", (*values.values(), existing["id"]))
        return existing, existing["state"], False

    async def _store_war_members(self, war_id: int, war: Any, clan_tag: str) -> None:
        ours, theirs = _sides(war, clan_tag)
        rows = [
            (war_id, m.tag, m.name, m.town_hall, ranks[m.tag], is_opp)
            for side, is_opp in ((ours, 0), (theirs, 1))
            for ranks in [war_ranks(side.members or [])]
            for m in side.members or []
        ]
        await self.db.executemany(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, "
            "is_opponent) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (war_id, player_tag) DO UPDATE "
            "SET name = excluded.name, town_hall = excluded.town_hall, "
            "map_position = excluded.map_position",
            rows,
        )
        # A CWL lineup can change until battle day: whoever was taken out by then wasn't in the round.
        for side, is_opp in ((ours, 0), (theirs, 1)):
            if tags := [m.tag for m in side.members or []]:
                await self.db.execute(
                    "DELETE FROM war_members WHERE war_id = ? AND is_opponent = ? "
                    f"AND player_tag NOT IN ({', '.join('?' * len(tags))})",
                    (war_id, is_opp, *tags),
                )

    async def _store_war_attacks(self, war_row, war: Any, now: datetime, *, silent: bool):
        war_id = war_row["id"]
        clan_tag = war_row["clan_tag"]
        known = {
            r["attack_order"]
            for r in await self.db.fetchall(
                "SELECT attack_order FROM war_attacks WHERE war_id = ?", (war_id,)
            )
        }
        members = {}
        positions: dict[str, int] = {}  # 1-N on each side, as stored for the members
        for side in (war.clan, war.opponent):
            positions.update(war_ranks(side.members or []))
            for m in side.members or []:
                members[m.tag] = m
        our_tags = {m.tag for m in (_sides(war, clan_tag)[0].members or [])}
        best: dict[str, int] = {}
        new_attacks = []
        for a in sorted(war.attacks or [], key=lambda x: x.order):
            prev_best = best.get(a.defender_tag, 0)
            best[a.defender_tag] = max(prev_best, a.stars)
            if a.order in known:
                continue
            att, dfn = members.get(a.attacker_tag), members.get(a.defender_tag)
            is_opp = int(a.attacker_tag not in our_tags)
            row = dict(
                war_id=war_id,
                attack_order=a.order,
                attacker_tag=a.attacker_tag,
                defender_tag=a.defender_tag,
                stars=a.stars,
                destruction=a.destruction,
                duration=getattr(a, "duration", None),
                is_fresh=int(bool(a.is_fresh_attack)),
                new_stars=max(0, a.stars - prev_best),
                attacker_th=getattr(att, "town_hall", None),
                defender_th=getattr(dfn, "town_hall", None),
                attacker_pos=positions.get(a.attacker_tag),
                defender_pos=positions.get(a.defender_tag),
                is_opponent=is_opp,
                seen_at=_iso(now),
            )
            cols = ", ".join(row)
            qs = ", ".join("?" * len(row))
            await self.db.execute(
                f"INSERT OR IGNORE INTO war_attacks ({cols}) VALUES ({qs})", tuple(row.values())
            )
            if not silent:
                new_attacks.append((row, getattr(att, "name", "?"), getattr(dfn, "name", "?")))
        return new_attacks

    async def _cwl_group(self, clan_tag: str) -> Any:
        """Fetch the CWL group; while it runs, remember the clan's war league for its season."""
        group = await self._guarded(self.coc.get_league_group(clan_tag))
        if group is None:
            return None
        await self._record_group_league(clan_tag, group)
        return group

    async def _record_group_league(self, clan_tag: str, group: Any) -> None:
        """While the group runs (preparation or in war), remember the clan's war league for its season."""
        if str(getattr(group, "state", None)) not in ("preparation", "inWar"):
            return
        season = cwl_season_key(getattr(group, "season", None))
        row = await self.db.get_clan_row(clan_tag)
        league = row["war_league"] if row else None
        if season and league:
            await record_season_league(self.db, clan_tag, season, league)

    async def fetch_cwl_preparation(self, clan_tag: str) -> ev.CWLRoundPrepared | None:
        """The CWL round now in preparation as an event, or None. No dedupe, no dispatch, nothing stored."""
        _, round_no = await self._running_group(clan_tag)
        return (await self._prepared_round(clan_tag, round_no))[0] if round_no else None

    async def _running_group(self, clan_tag: str) -> tuple[Any, int]:
        """(the clan's league group, its rounds with war tags); (None, 0) when there is no usable group."""
        group = await self._cwl_group(clan_tag)
        if str(getattr(group, "state", None)) not in ("preparation", "inWar"):
            return None, 0
        return group, len(group.rounds or [])

    async def _prepared_round(self, clan_tag: str, round_no: int) -> tuple[ev.CWLRoundPrepared | None, bool]:
        """(event, settled): settled is False when the lookup failed (an API error, or no war found
        for a group that's in a round) or the war isn't complete yet, so the caller retries instead
        of remembering "nothing to dispatch"."""
        errors = self.api_errors
        war = await self._guarded(
            self.coc.get_current_war(clan_tag, cwl_round=coc.WarRound.current_preparation)
        )
        if self.api_errors != errors or self.in_maintenance:
            return None, False
        if war is None:
            # The group is in a round, so there is a war: coc.py answers "none" when its own league
            # group call failed (NotFound, or a gateway error after its retries). Look again.
            return None, False
        if not getattr(war, "is_cwl", False):
            return None, True
        if str(getattr(war.state, "value", war.state)) != "preparation":
            return None, True
        locks_at, prep = _ts(war.start_time), _ts(war.preparation_start_time)
        if locks_at is None or prep is None:
            return None, False
        ours, theirs = _sides(war, clan_tag)
        members = sorted(ours.members, key=lambda m: m.map_position)
        opponents = sorted(theirs.members, key=lambda m: m.map_position)
        badge = getattr(theirs, "badge", None)
        event = ev.CWLRoundPrepared(
            clan_tag=clan_tag,
            season=cwl_season_id(prep),
            round_no=round_no,
            war_tag=war.war_tag,
            locks_at=locks_at,
            lineup=tuple((m.tag, m.name, m.town_hall) for m in members),
            opponent_tag=getattr(theirs, "tag", None),
            opponent_name=getattr(theirs, "name", None),
            opponent_badge_url=getattr(badge, "url", None) or getattr(badge, "medium", None),
            opponent_lineup=tuple((m.tag, m.name, m.town_hall) for m in opponents),
            team_size=getattr(war, "team_size", None),
        )
        return event, True

    async def _poll_cwl_preparation(self, clan_tag: str) -> None:
        """Dispatch each round's preparation once when it starts, and keep round 1 stored through its
        preparation day. Looked up: clans with base layouts on, with a league recorded for this CWL
        season, or not in a regular war (clans in CWL never are; round 1's preparation has no recorded
        league yet). No league-group call for the rest."""
        regular_war = bool(
            await self.db.fetchone(
                "SELECT 1 FROM wars WHERE clan_tag = ? AND war_type IN ('random', 'friendly') "
                "AND state IN ('preparation', 'inWar') LIMIT 1",
                (clan_tag,),
            )
        )
        if (
            regular_war
            and await season_league(self.db, clan_tag, cwl_season_id()) is None
            and clan_tag not in await cwl_bases.enabled_clan_tags(self.db)
        ):
            return
        group, round_no = await self._running_group(clan_tag)
        if not round_no:
            return
        key = (cwl_season_id(), round_no, regular_war)
        if self._cwl_rounds_checked.get(clan_tag) != key:
            event, settled = await self._prepared_round(clan_tag, round_no)
            if not settled:
                return  # an API error or an incomplete war: look again next cycle
            # Remember a negative answer too: the war lookup costs several calls, so it only
            # runs again when the round count or season changes, or a regular war ends.
            self._cwl_rounds_checked[clan_tag] = key
            self._first_rounds.pop(clan_tag, None)
            if event is not None:
                self.dispatch(event)
                if round_no == 1:
                    self._first_rounds[clan_tag] = event.war_tag
        if round_no == 1 and not regular_war and clan_tag in self._first_rounds:
            await self._store_first_round(clan_tag, self._first_rounds[clan_tag], group)

    async def _store_first_round(self, clan_tag: str, war_tag: str, group: Any) -> None:
        """Store round 1 as it stands on its preparation day, as a regular war in preparation is: no
        round is on that it would hide. Quietly, since its post comes with the event; only the live
        messages are redrawn. Once its battle day is on, the war poll stores it and announces that."""
        war = await self._guarded(self.coc.get_league_war(war_tag))
        if war is None or str(getattr(war.state, "value", war.state)) != "preparation":
            return
        war_id = await self._store_war(clan_tag, war, _utcnow(), group, quiet=True)
        if war_id is not None:
            row = await self.db.fetchone("SELECT * FROM wars WHERE id = ?", (war_id,))
            self.dispatch(ev.WarUpdated(clan_tag, dict(row)))

    # ------------------------------------------------------------------ rankings

    async def _poll_ranks(self) -> None:
        """Global top 200 (the API publishes no deeper ranks): current rank, and each legend day's
        end-of-day rank (the last fetch before the 05:00 UTC reset)."""
        now = datetime.now(UTC)
        route = coc.http.Route("GET", self.coc.http.base_url, "/locations/global/rankings/players?limit=200")
        data = await self._guarded(self.coc.http.request(route))
        if data and data.get("items"):
            await ranks.store_rankings(self.db, data["items"], legend_day_id(now), now)
            self._cycle_done("ranks", now)

    async def _poll_country_ranks(self) -> None:
        """Every country's top 200 (players who set that country in-game): their flag and local
        rank. About 255 small requests, run every few hours through the usual concurrency limit."""
        _LOOP.set("country_ranks")
        now = datetime.now(UTC)
        base = self.coc.http.base_url
        data = await self._guarded(
            self.coc.http.request(coc.http.Route("GET", base, "/locations?limit=1000"))
        )
        countries = [loc for loc in (data or {}).get("items") or [] if loc.get("isCountry")]

        async def one(loc: dict) -> None:
            path = f"/locations/{loc['id']}/rankings/players?limit=200"
            board = await self._guarded(self.coc.http.request(coc.http.Route("GET", base, path)))
            if board and board.get("items"):
                await ranks.store_country_rankings(self.db, loc, board["items"], now)

        await asyncio.gather(
            *(self._isolated(one(c), "country ranking", str(c.get("id"))) for c in countries)
        )
        if countries:
            self._cycle_done("country_ranks", now)

    async def _poll_season_finishes(self) -> None:
        """Final global rankings of finished Legend I seasons (ranked era, ids "v2-..."). Reads only
        the list of seasons, unless one of them isn't stored yet or has just ended."""
        _LOOP.set("season_finishes")
        data = await self._request_seasons()
        seasons = {s["id"] for s in (data or {}).get("items") or [] if str(s.get("id", "")).startswith("v2")}
        stored, now = await ranks.stored_seasons(self.db), _utcnow()
        for season_id in sorted(seasons):  # oldest first: a new one is compared with the one before
            await self._isolated(
                self._poll_season_finish(season_id, now, stored=season_id in stored), "season", season_id
            )
        self._cycle_done("season_finishes", datetime.now(UTC))

    async def _poll_season_finish(self, season_id: str, now: datetime, *, stored: bool) -> None:
        """Store a season's final ranking once two looks in a row agree on a complete list. Until it's
        FINISH_SETTLED, two later ones that agree on another replace it; after that it's never read
        again. One that isn't stored after FINISH_WAIT is stored at the first look."""
        # The id is the start of the season's last week.
        age = now - (datetime.fromisoformat(season_id.removeprefix("v2-")) + WEEK)
        if age < timedelta(0) or (stored and age >= FINISH_SETTLED):
            return
        items = await self._read_season_finish(season_id)
        if items is None:  # a page failed: that's not a look
            return
        players = sorted(
            (i["rank"], i["tag"], int(i.get("trophies") or 0))
            for i in items
            if i.get("tag") and isinstance(i.get("rank"), int)
        )
        seen = _digest({"players": players})
        before = self._finish_seen.get(season_id)
        self._finish_seen[season_id] = seen
        last = await self.db.fetchall(
            "SELECT rank, player_tag, trophies FROM season_finishes WHERE season_id = "
            "(SELECT MAX(season_id) FROM season_finishes WHERE season_id != ?) ORDER BY rank",
            (season_id,),
        )
        if problem := finish_problem(players, [tuple(r) for r in last], age):
            log.warning("Not storing the final ranking of Legend season %s yet: %s", season_id, problem)
            return
        if age < FINISH_WAIT and (seen != before or seen == self._finish_stored.get(season_id)):
            return  # no second look agrees yet, or it's the one stored
        if count := await ranks.store_season_finishes(self.db, season_id, items):
            self._finish_stored[season_id] = seen
            log.info("Stored the final ranking of Legend season %s (%d players)", season_id, count)

    async def _read_season_finish(self, season_id: str) -> list[dict] | None:
        """A season's whole final ranking (about 12k players, 1000 a page); None when a page failed."""
        items: list[dict] = []
        after = None
        for _ in range(MAX_SEASON_PAGES):
            path = f"/{quote(season_id)}?limit=1000"
            if after:
                path += f"&after={after}"
            page = await self._request_seasons(path)
            if page is None:
                return None
            items += page.get("items") or []
            after = ((page.get("paging") or {}).get("cursors") or {}).get("after")
            if not after or not page.get("items"):
                break
        return items

    async def _request_seasons(self, path: str = "") -> Any:
        """Ask for Legend I's seasons, or one's ranking. Never from coc.py's cache: the same answer
        given twice would pass for two looks that agree."""
        url = f"/leagues/{LEGEND_LEAGUE_ID}/seasons{path}"
        route = coc.http.Route("GET", self.coc.http.base_url, url)
        return await self._guarded(self.coc.http.request(route, lookup_cache=False))

    async def _settle_rank(self, tag: str, day: str) -> None:
        """Rank ``day``, which just ended, by the player's trophies at its end. The ranking takes a
        few minutes: battles fought after it read the player may be known before it's stored, so
        nothing new comes with the first read after the reset."""
        end = await self.db.fetchval(
            "SELECT end_trophies FROM legend_days WHERE player_tag = ? AND legend_day = ?", (tag, day)
        )
        if end is not None:
            await ranks.follow_day_end(self.db, tag, day, end)

    async def _rank_legend_one(self) -> None:
        """Rank every known Legend I player by trophies just before the 05:00 UTC reset and store
        it as that legend day's end-of-day ranking (the API's daily ranking stops at 200)."""
        now = _utcnow()
        day = legend_day_id(now)
        if legend_day_bounds(now)[1] - now < LEGEND_RANK_TAKES or await ranks.has_full_ranking(self.db, day):
            return
        if self.in_maintenance:  # the reads would fail: no ranking beats a wrong one
            log.warning("Legend I ranking has to wait: the Clash API is down")
            return
        self.ranking_running = True  # quiet player reads pause, leaving the API to the ranking
        try:
            ranked = await self.build_legend_ranking(now)
        finally:
            self.ranking_running = False
            self.pace.hold(datetime.now(UTC))  # catching up after the pause isn't falling behind
        if ranked:
            stored = await ranks.store_full_ranking(self.db, day, ranked)
            await self._end_unread_days(day, ranked, now)
            log.info("Ranked %d Legend I players for legend day %s", stored, day)
            self._cycle_done("legend_ranking", datetime.now(UTC))

    async def _end_unread_days(self, day: str, ranked: list[tuple[str, int, int]], since: datetime) -> None:
        """End ``day`` at the ranking's count for the players not read ``since`` the ranking began:
        who leaves the clans during the day fights on, but nobody reads them any more."""
        counts = {tag: trophies for tag, _, trophies in ranked}
        for r in await self.db.fetchall("SELECT player_tag FROM legend_days WHERE legend_day = ?", (day,)):
            tag, seen = r["player_tag"], self._player_seen.get(r["player_tag"])
            if tag in counts and (seen is None or seen < since):
                await self.db.execute(
                    "UPDATE legend_days SET end_trophies = ? WHERE player_tag = ? AND legend_day = ?",
                    (counts[tag], tag, day),
                )

    async def build_legend_ranking(self, now: datetime) -> list[tuple[str, int, int]]:
        """(tag, rank, trophies) for every candidate still in Legend I, read before the reset."""
        # Stop before the reset: a time budget measured on the wall clock from now on.
        stop_at = _utcnow() + (legend_day_bounds(now)[1] - LEGEND_RANK_STOP_BEFORE_RESET - now)
        since = legend_day_id(now - timedelta(days=14))
        candidates = await ranks.legend_one_candidates(self.db, since)
        base = self.coc.http.base_url
        sem = asyncio.Semaphore(LEGEND_RANK_CONCURRENCY)
        found: dict[str, int] = {}
        read: set[str] = set()
        failed: set[str] = set()  # reads that got no answer: tried once more
        aborted = False

        first_stop = stop_at - timedelta(seconds=LEGEND_RANK_RETRY_SECONDS)  # time left to retry

        async def one(tag: str, until: datetime = first_stop) -> None:
            nonlocal aborted
            if aborted or _utcnow() >= until:
                return
            async with sem:
                if aborted or _utcnow() >= until:
                    return
                read.add(tag)
                try:
                    data = await self.coc.http.request(coc.http.Route("GET", base, f"/players/{quote(tag)}"))
                except coc.Maintenance:
                    aborted = True
                    return
                except coc.NotFound:
                    return
                except Exception as e:
                    if isinstance(e, coc.HTTPException) or unreachable(e):
                        failed.add(tag)
                        return
                    raise
            failed.discard(tag)
            if is_legend_one(((data or {}).get("leagueTier") or {}).get("name")):
                found[tag] = int(data.get("trophies") or 0)

        await asyncio.gather(*(one(t) for t in sorted(candidates)), return_exceptions=True)
        if failed and not aborted:
            await asyncio.gather(*(one(t, stop_at) for t in sorted(failed)), return_exceptions=True)
        if aborted:
            log.warning("Legend I ranking skipped: the API is in maintenance")
            return []
        # A player left out, without an answer or without time to ask, moves everyone below them up a
        # place: past a few, store nothing.
        left_out = len(failed) + len(candidates) - len(read)
        if left_out > max(2, len(candidates) // 100):
            log.warning(
                "Legend I ranking skipped: %d of %d players couldn't be read before the reset",
                left_out,
                len(candidates),
            )
            return []
        return ranks.competition_ranks(found.items())

    # ------------------------------------------------------------------ capital raids

    async def _poll_raids(self) -> None:
        _LOOP.set("raids")
        started, errors = asyncio.get_running_loop().time(), self.api_errors
        tags = await self.db.all_clan_tags()
        await run_workers(
            tags, lambda t: self._isolated(self._poll_raid(t), "raid", t), workers=self._workers
        )
        self._cycle_done("raids", datetime.now(UTC))
        self._finish_cycle("raids", started, errors, self.bot.config.raid_poll_seconds, reads=len(tags))

    async def _poll_raid(self, clan_tag: str) -> None:
        log_ = await self._guarded(self.coc.get_raid_log(clan_tag, limit=1))
        if not log_:
            return
        weekends, newest = [log_[0]], _ts(log_[0].start_time)
        # An older one still stored as ongoing ended while the bot, or the API, was off until the next
        # began: its final numbers are further down the log, with any weekend missed altogether.
        unfinished = await self.db.fetchval(
            "SELECT MIN(start_time) FROM raid_seasons WHERE clan_tag = ? AND state = 'ongoing' "
            "AND start_time < ?",
            (clan_tag, _iso(newest)),
        )
        if unfinished is not None:
            weeks = round((newest - datetime.fromisoformat(unfinished)) / timedelta(weeks=1))
            log_ = await self._guarded(self.coc.get_raid_log(clan_tag, limit=min(weeks, RAIDS_BACK) + 1))
            if log_:
                weekends = [w for w in log_ if _iso(_ts(w.start_time)) >= unfinished]
        for weekend in weekends:
            await self._store_raid(clan_tag, weekend)
        if unfinished is not None and log_:  # one that isn't in the log any more ended as last seen
            await self.db.execute(
                "UPDATE raid_seasons SET state = 'ended' WHERE clan_tag = ? AND state = 'ongoing' "
                "AND start_time < ?",
                (clan_tag, _iso(newest)),
            )

    async def _store_raid(self, clan_tag: str, entry: Any) -> None:
        start, end = _iso(_ts(entry.start_time)), _ts(entry.end_time)
        state = str(getattr(entry.state, "value", entry.state))
        async with self.db.batch():
            prev_state = await self.db.fetchval(
                "SELECT state FROM raid_seasons WHERE clan_tag = ? AND start_time = ?",
                (clan_tag, start),
            )
            await self.db.execute(
                "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, "
                "attack_count, districts_destroyed, offensive_reward, defensive_reward) "
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (clan_tag, start_time) DO UPDATE SET "
                "state = excluded.state, total_loot = excluded.total_loot, "
                "attack_count = excluded.attack_count, "
                "districts_destroyed = excluded.districts_destroyed, "
                "offensive_reward = excluded.offensive_reward, "
                "defensive_reward = excluded.defensive_reward",
                (
                    clan_tag,
                    start,
                    _iso(end),
                    state,
                    entry.total_loot,
                    entry.attack_count,
                    entry.destroyed_district_count,
                    getattr(entry, "offensive_reward", None),
                    getattr(entry, "defensive_reward", None),
                ),
            )
            old = {
                r["player_tag"]: r
                for r in await self.db.fetchall(
                    "SELECT * FROM raid_members WHERE clan_tag = ? AND start_time = ?",
                    (clan_tag, start),
                )
            }
            events = []
            for m in entry.members or []:
                prev = old.get(m.tag)
                d_att = m.attack_count - (prev["attacks"] if prev else 0)
                d_loot = m.capital_resources_looted - (prev["loot"] if prev else 0)
                await self.db.execute(
                    "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, "
                    "attack_limit, loot) VALUES (?,?,?,?,?,?,?) ON CONFLICT "
                    "(clan_tag, start_time, player_tag) DO UPDATE SET name = excluded.name, "
                    "attacks = excluded.attacks, attack_limit = excluded.attack_limit, "
                    "loot = excluded.loot",
                    (
                        clan_tag,
                        start,
                        m.tag,
                        m.name,
                        m.attack_count,
                        m.attack_limit + (getattr(m, "bonus_attack_limit", 0) or 0),
                        m.capital_resources_looted,
                    ),
                )
                if prev_state is not None and d_att > 0:
                    events.append(
                        ev.RaidAttacksMade(
                            clan_tag,
                            m.tag,
                            m.name,
                            d_att,
                            d_loot,
                            m.attack_count,
                            m.attack_limit + (getattr(m, "bonus_attack_limit", 0) or 0),
                            end,
                        )
                    )
        for e in events:
            self.dispatch(e)
        if prev_state == "ongoing" and state != "ongoing":
            self.dispatch(ev.RaidWeekendEnded(clan_tag, start))
