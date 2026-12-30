"""Looks up, at the game, what the bot's own records lack of players' ranked weeks.

A suggested roster lineup counts each ranked attack by the league it was made in. Two things can be missing
for that, and the official API has both:

- the league of a past week: ``/players/{tag}/leaguehistory`` lists a player's past tournaments;
- attacks the bot has no record of (it doesn't follow the player, or only since lately, or not in their
  league): ``/leaguegroup/{group}/{season}`` has every battle of their running and of their last tournament.

coc.py 4.0 wraps neither, so they're called directly, like the battle log."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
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

AT_ONCE = 6  # requests in flight
TOTAL_SECONDS = 15  # a suggestion waits this long at most; what was found by then stays
MAX_FAILURES = 3  # requests; then the rest isn't asked for
REST = timedelta(minutes=1)  # before asking again after trouble, or about a player it failed for
LONG_REST = timedelta(hours=1)  # ... about such a player when nobody waits for it
WEEK = timedelta(weeks=1)  # how long a tournament takes
LONGEST = timedelta(weeks=4)  # ... in Legend League I
NO_GROUP = "#0"


class NotAskedError(Exception):
    """The game had failed to answer too often already."""


TROUBLE = (
    NotAskedError,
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
        self._slots = asyncio.Semaphore(AT_ONCE)
        self._failed = 0  # requests, in this look-up
        self._trouble: list[BaseException] = []
        self._rest_until: datetime | None = None
        self._in_vain: dict[str, datetime] = {}  # player -> when they were asked about without an answer

    async def fill_gaps(
        self, tags: Sequence[str], weeks: int, now: datetime, *, limit: int | None = None
    ) -> int:
        """Look up what's missing of these players' last ``weeks`` weeks. Returns how many of them still
        lack something, because the game didn't answer (or not in time). ``limit``: for so many players at
        most, ahead of time, when nobody waits for it."""
        if not await self._missing(tags, weeks, now):
            return 0  # without waiting for a look-up that's going on
        async with self._one_at_a_time:
            leagues, attacks = await repo.gaps(self.db, tags, weeks, now)
            if self._rest_until is None or now >= self._rest_until:
                rest = REST if limit is None else LONG_REST
                self._in_vain = {t: at for t, at in self._in_vain.items() if now - at < LONG_REST}
                lately = {t for t, at in self._in_vain.items() if now - at < rest}
                todo = [t for t in tags if (t in leagues or t in attacks) and t not in lately][:limit]
                if todo:
                    await self._look_up(todo, leagues, attacks, now)
                    self._in_vain |= dict.fromkeys(await self._missing(todo, weeks, now), now)
            return len(await self._missing(tags, weeks, now))

    async def _missing(self, tags: Sequence[str], weeks: int, now: datetime) -> set[str]:
        leagues, attacks = await repo.gaps(self.db, tags, weeks, now)
        return {*leagues, *attacks}

    async def _look_up(
        self, tags: Sequence[str], leagues: Mapping[str, Iterable[str]], attacks: set[str], now: datetime
    ) -> None:
        self._failed, self._trouble, in_time = 0, [], True
        try:
            async with asyncio.timeout(TOTAL_SECONDS):
                await self._all(self._read_leagues(t, leagues[t], now) for t in tags if t in leagues)
                await self._all(self._read_attacks(t, now) for t in tags if t in attacks)
        except TimeoutError as e:
            in_time = False
            self._trouble.append(e)
        if not in_time or self._failed >= MAX_FAILURES:
            self._rest_until = now + REST
        if self._trouble:
            log.warning(
                "Looking up ranked weeks of %d players: %d failures, the first %r",
                len(tags),
                len(self._trouble),
                self._trouble[0],
            )

    async def _all(self, work: Iterable[Awaitable[Any]]) -> None:
        """Do all of it. A player whose answers fail, or aren't as expected, doesn't stop the others."""
        for e in await asyncio.gather(*work, return_exceptions=True):
            if isinstance(e, TROUBLE):
                self._trouble.append(e)
            elif isinstance(e, BaseException):
                raise e

    async def _read_leagues(self, tag: str, wanted: Iterable[str], now: datetime) -> dict[str, str]:
        """The leagues of a player's past weeks: those ``wanted``, and what else may be needed soon."""
        oldest = monday_of(repo.window(now, repo.MOST_WEEKS)[0])
        answer = await self._get(f"/players/{quote(tag, safe='')}/leaguehistory")
        found = {week: league for week, league in past_leagues(answer).items() if week >= oldest}
        await repo.save_leagues(self.db, tag, dict.fromkeys(wanted) | found, now)
        return found

    async def _read_attacks(self, tag: str, now: datetime) -> None:
        """The attacks of a player's running tournament, and of the last one: that once in every week, some
        minutes after it began, when the last one has them all. All attacks are saved, or none."""
        player = await self._get(f"/players/{quote(tag, safe='')}") or {}
        league, running = (player.get("leagueTier") or {}).get("name"), ranked_week(now)
        known = (await repo.load(self.db, [tag])).get(tag, {})
        this_week = known.get(running.id, repo.Week())
        leagues = {week: there.league for week, there in known.items() if there.league}
        tournaments = [tournament(player, "current")]
        last, asked = tournament(player, "previous"), this_week.attacks_asked_at
        settled = running.start + BATTLE_LAG
        oldest = date.fromisoformat(repo.window(now, repo.MOST_WEEKS)[0])
        if (asked is None or asked < settled) and (
            last and date.fromisoformat(week_of(last[1])) + LONGEST > oldest
        ):
            tournaments.append(last)
            leagues |= await self._read_leagues(tag, (), now)
        if league:
            leagues[running.id] = league
        if tournaments[0] and is_legend_one(league) and now >= settled:
            # It may have begun in an earlier week. Nobody else's tournament runs that long.
            leagues.setdefault(week_of(tournaments[0][1]), LEGEND_ONE)
        # Also without an attack: it says when the player was asked about.
        weeks = {running.id: repo.Week(league, this_week.attacks or ())}
        for group, season in filter(None, tournaments):
            answer = await self._get(f"/leaguegroup/{quote(group, safe='')}/{season}", playerTag=tag)
            its_league, made = attacks_in(answer, season, leagues.get(week_of(season)))
            for week, attacks in made.items():
                there = weeks.get(week) or known.get(week, repo.Week())
                # A log only grows. With fewer than before it isn't all of it, or another tournament's.
                if len(attacks) >= len(there.attacks or ()):
                    weeks[week] = repo.Week(its_league or there.league, tuple(attacks))
        await repo.save_attacks(self.db, tag, weeks, now)

    async def _get(self, path: str, **params: str) -> Any:
        """The game's answer; None when it has nothing there."""
        async with self._slots:
            if self._failed >= MAX_FAILURES:
                raise NotAskedError("not asked after others failed")
            http = self.client.http
            try:
                return await http.request(coc.http.Route("GET", http.base_url, path, **params))
            except coc.NotFound:
                return None
            except coc.InvalidArgument as e:
                log.info("The game refused %s: %s", path, e)
                return None
            except TROUBLE:
                self._failed += 1
                raise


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


def attacks_in(
    answer: Mapping[str, Any] | None, season_id: int, league: str | None
) -> tuple[str | None, dict[str, list[repo.Attack]]]:
    """The league of a tournament and its attacks by week, from the game's log of it. ``league``: what it's
    thought to be. That can be wrong for a season in Legend League I of a player who came into it later:
    dated by its start, it has the same week as their tournament before. But only it takes longer than a
    week."""
    battles = [
        (datetime.fromisoformat(item["creationTime"]), item["stars"], item["destructionPercentage"])
        for item in (answer or {}).get("attackLogs") or ()
    ]
    over = datetime.fromtimestamp(season_id, UTC) + WEEK + BATTLE_LAG
    if any(at > over for at, _, _ in battles):
        league = LEGEND_ONE
    made: dict[str, list[repo.Attack]] = {}
    for at, stars, destruction in battles:
        if not (0 <= stars <= 3 and 0 <= destruction <= 100):
            raise ValueError(f"not an attack: {stars} stars, {destruction}%")
        day = battle_day_id(at, weekly=not is_legend_one(league))
        made.setdefault(monday_of(day), []).append((day, stars, destruction))
    return league, made
