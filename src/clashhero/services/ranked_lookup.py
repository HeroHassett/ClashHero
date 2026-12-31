"""Looks up, at the game, what the bot's own records lack of players' ranked weeks: for suggested lineups,
and for a clan's rule about the league of its members.

A suggested roster lineup counts each ranked attack by the league it was made in. Two things can be missing
for that, and the official API has both:

- the league of a past week: ``/players/{tag}/leaguehistory`` lists a player's past tournaments;
- attacks the bot has no record of (it doesn't follow the player, or only since lately, or not in their
  league): ``/leaguegroup/{group}/{season}`` has every battle of their running and of their last tournament.

That goes for the leagues below Legend League I. The game has no log of a season there: asked about one, it
mostly answers with a server error. The last tournament of a player in it, dated a week ago, is that season,
or at best the last one they played below it.

coc.py 4.0 wraps neither, so they're called directly, like the battle log."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp
import coc

from clashhero.db import Database
from clashhero.repos import ranked_weeks as repo
from clashhero.services.battlelog import BATTLE_LAG
from clashhero.utils.ranked import LEGEND_ONE, is_legend_one, league_by_id
from clashhero.utils.seasons import battle_day_id, monday_of, ranked_week

log = logging.getLogger(__name__)

AT_ONCE = 6  # players, each with one request after the other
ANSWER_SECONDS = 5  # for one request. After a server error coc.py tries again for up to half a minute
DOUBTFUL_SECONDS = 2  # ... about a log that the game may not have
TOTAL_SECONDS = 15  # a suggestion waits this long at most; who was read by then stays
MAX_FAILURES = 6  # players in a row; then the rest isn't asked about
REST = timedelta(minutes=1)  # before asking again after that, or about a player it failed for
LONG_REST = timedelta(hours=1)  # ... about such a player when nobody waits for it
WEEK = timedelta(weeks=1)  # how long a tournament takes below Legend League I
NO_GROUP = "#0"
_NEVER = datetime.min.replace(tzinfo=UTC)

TROUBLE = (
    coc.ClashOfClansException,
    aiohttp.ClientError,
    OSError,  # also a timeout
    LookupError,  # this and the rest: an answer that isn't what the game is known to send
    TypeError,
    AttributeError,
    ValueError,
)


class RankedLookup:
    def __init__(self, db: Database, client: coc.Client) -> None:
        self.db = db
        self.client = client
        self._one_at_a_time = asyncio.Lock()
        self._failed = 0  # players since the last answer of the game
        self._rest_until: datetime | None = None
        self._unread: dict[str, datetime] = {}  # player -> when they were last asked about, until it works
        self._in_vain: set[str] = set()  # those of them the game failed for; for the others the time was up

    async def fill_gaps(
        self, tags: Sequence[str], weeks: int, now: datetime, *, limit: int | None = None
    ) -> int:
        """Look up what's missing of these players' last ``weeks`` weeks. Returns how many of them still
        lack something, because the game didn't answer (or not in time). ``limit``: for so many players at
        most, ahead of time, when nobody waits for it."""
        loop = asyncio.get_running_loop()
        began = loop.time()

        def clock() -> datetime:
            return now + timedelta(seconds=loop.time() - began)

        if not await self._missing(tags, weeks, now):
            return 0  # without waiting for a look-up that's going on
        try:
            async with asyncio.timeout_at(began + TOTAL_SECONDS), self._one_at_a_time:
                leagues, attacks = await repo.gaps(self.db, tags, weeks, now)

                async def read(tag: str) -> None:
                    if tag in attacks:
                        await self._read_attacks(tag, leagues.get(tag, ()), now, clock)
                    else:
                        await self._read_leagues(tag, leagues[tag], now)

                await self._look_up([t for t in tags if t in leagues or t in attacks], read, now, limit)
        except TimeoutError:
            log.warning("Looking up ranked weeks of %d players: the time was up", len(tags))
        return len(await self._missing(tags, weeks, now))

    async def fill_leagues(self, tags: Sequence[str], now: datetime, *, limit: int) -> None:
        """Look up the leagues of the last four weeks that aren't known, for ``limit`` players at most: ahead
        of time, for a clan's rule about them."""

        async def read(tag: str) -> None:
            answer = await self._get(f"/players/{quote(tag, safe='')}/leaguehistory")
            await repo.save_last_four(self.db, tag, leagues_by_week(answer), now)

        if unsure := await repo.unsure_leagues(self.db, tags, now):
            with suppress(TimeoutError):  # the rest has its turn in the next round
                async with asyncio.timeout(TOTAL_SECONDS), self._one_at_a_time:
                    await self._look_up([t for t in tags if t in unsure], read, now, limit)

    async def _missing(self, tags: Sequence[str], weeks: int, now: datetime) -> set[str]:
        leagues, attacks = await repo.gaps(self.db, tags, weeks, now)
        return {*leagues, *attacks}

    def _in_turn(self, tags: Iterable[str], now: datetime, limit: int | None) -> list[str]:
        """Who to ask about now: first those who weren't yet, then who has waited longest since. Without
        those the game failed for lately."""
        rest = REST if limit is None else LONG_REST
        self._unread = {t: at for t, at in self._unread.items() if now - at < LONG_REST}
        self._in_vain &= self._unread.keys()
        todo = [t for t in tags if t not in self._in_vain or now - self._unread[t] >= rest]
        return sorted(todo, key=lambda t: self._unread.get(t, _NEVER))[:limit]

    async def _look_up(
        self, tags: Iterable[str], read: Callable[[str], Awaitable[None]], now: datetime, limit: int | None
    ) -> None:
        """Some players at a time, and each to the end: what was read of them stays, whatever comes later."""
        if self._rest_until and now < self._rest_until:
            return
        tags = self._in_turn(tags, now, limit)
        self._failed, trouble, waiting = 0, [], iter(tags)

        async def work() -> None:
            for tag in waiting:
                if self._failed >= MAX_FAILURES:
                    self._rest_until = now + REST
                    return
                self._unread[tag] = now
                self._in_vain.discard(tag)
                try:
                    await read(tag)
                except TROUBLE as e:
                    self._failed += 1
                    self._in_vain.add(tag)
                    trouble.append(e)
                else:
                    del self._unread[tag]

        try:
            async with asyncio.TaskGroup() as group:
                for _ in range(AT_ONCE):
                    group.create_task(work())
        finally:
            if trouble:
                log.warning(
                    "Looking up ranked weeks of %d players: %d failures, the first %r",
                    len(tags),
                    len(trouble),
                    trouble[0],
                )

    async def _read_leagues(self, tag: str, wanted: Iterable[str], now: datetime) -> dict[str, str]:
        """The leagues of a player's past weeks: those ``wanted``, and what else may be needed soon."""
        oldest = monday_of(repo.window(now, repo.MOST_WEEKS)[0])
        answer = await self._get(f"/players/{quote(tag, safe='')}/leaguehistory")
        found = {week: league for week, league in past_leagues(answer).items() if week >= oldest}
        # A clan's rule goes by these notes, too: a season in Legend League I counts in each of its weeks.
        every = leagues_by_week(answer)
        await repo.save_leagues(self.db, tag, {week: every.get(week) for week in wanted} | found, now)
        return found

    async def _read_attacks(
        self, tag: str, wanted: Iterable[str], now: datetime, clock: Callable[[], datetime]
    ) -> None:
        """The attacks of a player's running tournament, and of the last one until last week is all there.
        With the leagues of the weeks ``wanted``. All attacks are saved, or none."""
        player = await self._get(f"/players/{quote(tag, safe='')}") or {}
        league, running = (player.get("leagueTier") or {}).get("name"), ranked_week(clock())
        last_week = (running.start - WEEK).date().isoformat()
        known = (await repo.load(self.db, [tag])).get(tag, {})
        current, last = tournament(player, "current"), tournament(player, "previous")
        if is_legend_one(league):
            current = None
        if last and (
            repo.whole(known, last_week) or week_of(last[1]) < monday_of(repo.window(now, repo.MOST_WEEKS)[0])
        ):
            last = None
        leagues = {week: there.league for week, there in known.items() if there.league}
        if last:
            wanted = {*wanted, last_week}
        found = await self._read_leagues(tag, wanted, now) if wanted else {}
        leagues |= found
        if league:
            leagues[running.id] = league

        logs = [await self._log(tag, *current)] if current else []
        played = None  # the week that the last tournament's log is of
        if last:
            below = {week for week, name in leagues.items() if week <= last_week and not is_legend_one(name)}
            named = week_of(last[1])
            played = named if named in below else max(below, default=None)
            if played and not repo.whole(known, played):
                # The history knows whether there's a log of that week, but only some time after its end.
                sure = played == named and (named in found or clock() < running.start + repo.SETTLED_AFTER)
                try:
                    logs.append(await self._log(tag, *last, ANSWER_SECONDS if sure else DOUBTFUL_SECONDS))
                except TROUBLE:
                    if sure:
                        raise
                    played = None  # it's named after a season in Legend League I: no wonder
        # Also without an attack: it says when the player was asked about.
        weeks = {running.id: repo.Week(league, known.get(running.id, repo.Week()).attacks or ())}
        if played != last_week:  # there's no log of it to wait for
            weeks[last_week] = repo.Week(None, known.get(last_week, repo.Week()).attacks or ())
        for answer in logs:
            its_league, made = attacks_in(answer)
            for week, attacks in made.items():
                there = weeks.get(week) or known.get(week, repo.Week())
                # A log only grows. With fewer than before it isn't all of it, or another tournament's.
                if len(attacks) >= len(there.attacks or ()):
                    weeks[week] = repo.Week(its_league or leagues.get(week), tuple(attacks))
        await repo.save_attacks(self.db, tag, weeks, now)

    async def _log(self, tag: str, group: str, season: int, seconds: float = ANSWER_SECONDS) -> Any:
        """The game's log of a player's tournament."""
        return await self._get(f"/leaguegroup/{quote(group, safe='')}/{season}", seconds, playerTag=tag)

    async def _get(self, path: str, seconds: float = ANSWER_SECONDS, **params: str) -> Any:
        """The game's answer; None when it has nothing there."""
        http = self.client.http
        try:
            async with asyncio.timeout(seconds):
                answer = await http.request(coc.http.Route("GET", http.base_url, path, **params))
        except coc.NotFound:
            answer = None
        except coc.InvalidArgument as e:
            log.info("The game refused %s: %s", path, e)
            answer = None
        except TROUBLE as e:
            log.info("The game didn't answer %s: %r", path, e)
            raise
        self._failed = 0
        return answer


def week_of(season_id: int) -> str:
    """The week a tournament began in. The game names them by that moment, as a Unix time."""
    return ranked_week(datetime.fromtimestamp(season_id, UTC)).id


def tournament(player: Mapping[str, Any], which: str) -> tuple[str, int] | None:
    """The group and the season id of a player's ``which`` ("current" or "previous") tournament."""
    group, season = player.get(f"{which}LeagueGroupTag"), player.get(f"{which}LeagueSeasonId")
    return (group, season) if group and group != NO_GROUP and season else None


def past_leagues(answer: Mapping[str, Any] | None) -> dict[str, str]:
    """week -> the league of the tournament that began in it, from a player's league history. Where there
    are two, the one below Legend League I: only its attacks need the week's league to tell."""
    out: dict[str, str] = {}
    for item in (answer or {}).get("items") or ():
        week, league = week_of(item["leagueSeasonId"]), league_by_id(item["leagueTierId"])
        if league and (week not in out or is_legend_one(out[week])):
            out[week] = league
    return out


def leagues_by_week(answer: Mapping[str, Any] | None) -> dict[str, str]:
    """week -> the league a player was in, from their league history. It lists a season in Legend League I
    once, by its first week, also if they only moved up during it: that's every week of it without another
    tournament."""
    below, seasons = {}, []
    for item in (answer or {}).get("items") or ():
        began, league = item["leagueSeasonId"], league_by_id(item["leagueTierId"])
        if is_legend_one(league):
            seasons += [week_of(began + n * int(WEEK.total_seconds())) for n in range(4)]
        elif league:
            below[week_of(began)] = league
    return dict.fromkeys(seasons, LEGEND_ONE) | below


def attacks_in(answer: Mapping[str, Any] | None) -> tuple[str | None, dict[str, list[repo.Attack]]]:
    """week -> the attacks made in it, from the game's log of a player's tournament. With its league if the
    log itself tells: only a season in Legend League I takes longer than a week. (The game had no log of one
    so far.)"""
    battles = [
        (datetime.fromisoformat(item["creationTime"]), item["stars"], item["destructionPercentage"])
        for item in (answer or {}).get("attackLogs") or ()
    ]
    times = [at for at, _, _ in battles]
    season = bool(times) and max(times) - min(times) > WEEK + BATTLE_LAG
    made: dict[str, list[repo.Attack]] = {}
    for at, stars, destruction in battles:
        if not (0 <= stars <= 3 and 0 <= destruction <= 100):
            raise ValueError(f"not an attack: {stars} stars, {destruction}%")
        day = battle_day_id(at, weekly=not season)
        made.setdefault(monday_of(day), []).append((day, stars, destruction))
    return LEGEND_ONE if season else None, made
