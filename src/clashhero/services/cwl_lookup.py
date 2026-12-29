"""Looks up signups' CWL seasons that the bot didn't record.

The game keeps no CWL history per player, and gives a clan's rounds only for a while after its CWL. The bot
records the clans it follows. For everybody else a suggested roster lineup asks ClashKing's public archive
(``CWL_ARCHIVE_URL``), once per player and finished season. Only player and clan tags are sent, and
wherever its data shows, it's credited (``CREDIT``)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from clashhero.db import Database
from clashhero.repos import cwl_lookups as repo
from clashhero.repos.push_events import cwl_over
from clashhero.utils.seasons import cwl_season_id, cwl_season_key

log = logging.getLogger(__name__)

CREDIT = "[ClashKing](https://clashk.ing)"  # they ask for credit where their data is used

AT_ONCE = 6  # requests in flight
REQUEST_SECONDS = 10
TOTAL_SECONDS = 25  # a suggestion waits this long at most; what was found by then stays
RETRY_AFTER = (1, 2, 4)  # seconds before asking again for what failed
MAX_FAILURES = 3  # requests that failed every time; then the rest isn't asked for
REST = timedelta(minutes=1)  # before asking again after trouble
MAX_BYTES = 8_000_000  # a whole CWL group is under 1 MB


class ArchiveError(Exception):
    """The archive didn't answer, or not in the way it's known to."""


def _new_session() -> Any:
    import aiohttp

    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_SECONDS, sock_connect=5))


class CwlLookup:
    """``session_factory`` makes the HTTP session (an ``aiohttp.ClientSession`` by default)."""

    def __init__(self, db: Database, base_url: str, *, session_factory: Callable[[], Any] = _new_session):
        self.db = db
        self.base_url = base_url.rstrip("/")
        self._new_session = session_factory
        self._one_at_a_time = asyncio.Lock()
        self._slots = asyncio.Semaphore(AT_ONCE)
        self._failed = 0  # requests, in this look-up
        self._trouble: list[BaseException] = []
        self._rest_until: datetime | None = None

    async def fill_gaps(self, tags: Iterable[str], count: int, now: datetime) -> int:
        """Look up the last ``count`` finished CWL seasons of these players that the bot has no round of
        its own of. Returns how many players the archive didn't answer for (or not in
        time)."""
        async with self._one_at_a_time:
            seasons = finished_seasons(now, count)
            gaps = await repo.gaps(self.db, tags, seasons, now)
            if not gaps or (self._rest_until and now < self._rest_until):
                return len(gaps)
            self._failed, self._trouble = 0, []
            try:
                async with asyncio.timeout(TOTAL_SECONDS), self._new_session() as session:
                    await self._look_up(session, gaps, count, now)
            except TimeoutError as e:
                self._trouble.append(e)
            if self._trouble:
                self._rest_until = now + REST
                log.warning(
                    "Looking up CWL seasons in the archive: %d requests failed, the first with %r",
                    len(self._trouble),
                    self._trouble[0],
                )
            return len(await repo.gaps(self.db, gaps, seasons, now))

    async def _look_up(self, session: Any, gaps: Mapping[str, set[str]], count: int, now: datetime) -> None:
        clans: dict[tuple[str, str], list[str]] = {}  # (clan, season) -> who played there

        async def find_clans(tag: str) -> None:
            path = f"/v2/player/{quote(tag)}/cwl/history"
            answer = await self._get(session, path, limit=str(count + 2))
            played = clans_played_for(answer)
            nothing = []
            for season in sorted(gaps[tag]):
                if season in played:
                    clans.setdefault((played[season], season), []).append(tag)
                else:
                    nothing.append(repo.SeasonElsewhere(tag, season))
            await repo.save(self.db, nothing, now)

        async def read_clan(clan: str, season: str, tags: Sequence[str]) -> None:
            answer = await self._get(session, f"/v2/cwl/{quote(clan)}/group", season=season)
            await repo.save(self.db, seasons_in(answer, clan, season, tags), now)

        await self._all(find_clans(tag) for tag in gaps)
        await self._all(read_clan(clan, season, tags) for (clan, season), tags in clans.items())

    async def _all(self, work: Iterable[Awaitable[None]]) -> None:
        """Do all of it. One failed request, or answer that isn't as expected, doesn't stop the others."""
        for e in await asyncio.gather(*work, return_exceptions=True):
            if isinstance(e, ArchiveError | LookupError | TypeError | AttributeError | ValueError):
                self._trouble.append(e)
            elif isinstance(e, BaseException):
                raise e

    async def _get(self, session: Any, path: str, **params: str) -> dict[str, Any] | None:
        """The archive's answer; None when it has nothing there. A hiccup is waited out."""
        async with self._slots:
            for wait in (*RETRY_AFTER, None):
                if self._failed >= MAX_FAILURES:
                    raise ArchiveError("not asked after others failed")
                try:
                    return await self._ask(session, path, params)
                except (ArchiveError, OSError, ValueError) as e:
                    if wait is None:
                        self._failed += 1
                        raise ArchiveError(repr(e)) from e
                await asyncio.sleep(wait)

    async def _ask(self, session: Any, path: str, params: dict[str, str]) -> dict[str, Any] | None:
        import aiohttp

        try:
            async with session.get(self.base_url + path, params=params, allow_redirects=False) as resp:
                if resp.status == 404:
                    return None
                if resp.status != 200:
                    raise ArchiveError(f"status {resp.status}")
                return json.loads(await _body(resp))
        except aiohttp.ClientError as e:
            raise ArchiveError(repr(e)) from e


async def _body(resp: Any) -> bytes:
    data = bytearray()
    async for chunk in resp.content.iter_chunked(1 << 16):
        data += chunk
        if len(data) > MAX_BYTES:
            raise ArchiveError("answer too long")
    return bytes(data)


def finished_seasons(now: datetime, count: int) -> list[str]:
    """The ``count`` most recent months ("YYYY-MM") whose CWL is over, newest first: those don't change."""
    out: list[str] = []
    month = now.replace(day=1)
    while len(out) < count:
        season = cwl_season_id(month)
        if now >= cwl_over(season):
            out.append(season)
        month = (month - timedelta(days=1)).replace(day=1)
    return out


def clans_played_for(answer: Mapping[str, Any] | None) -> dict[str, str]:
    """season -> the clan a player was in a CWL lineup of, from their history in the archive."""
    most: dict[str | None, tuple[int, str]] = {}
    for item in answer["items"] if answer else ():
        season, clan = cwl_season_key(item["season"]), item["clan"]
        rounds = len(item.get("attacks") or ()) + (item.get("missedAttacks") or 0)
        if clan and rounds > most.get(season, (0, ""))[0]:
            most[season] = (rounds, clan["tag"])
    return {season: clan for season, (_, clan) in most.items() if season}


def seasons_in(
    answer: Mapping[str, Any] | None, clan_tag: str, season: str, tags: Sequence[str]
) -> list[repo.SeasonElsewhere]:
    """What each of ``tags`` did in ``clan_tag``'s CWL group. Only wars whose stored attacks make their
    score count: one last read before its end misses some."""
    rounds: dict[str, list[repo.Round]] = {tag: [] for tag in tags}
    name = None
    for war in (w for r in (answer["rounds"] if answer else ()) for w in r["warTags"]):
        if not isinstance(war, dict) or war["state"] != "warEnded":
            continue
        side, other = war["clan"], war["opponent"]
        if other["tag"] == clan_tag:
            side, other = other, side
        if side["tag"] != clan_tag or not adds_up(side):
            continue
        name = side["name"]
        levels = {m["tag"]: m["townhallLevel"] for m in other["members"]}
        for m in side["members"]:
            if m["tag"] in rounds:
                a = (m.get("attacks") or [None])[0]
                rounds[m["tag"]].append(
                    a
                    and (
                        a["stars"],
                        a["destructionPercentage"],
                        m["townhallLevel"],
                        levels.get(a["defenderTag"]),
                    )
                )
    league = ((answer or {}).get("warLeague") or {}).get("name")
    return [repo.SeasonElsewhere(tag, season, clan_tag, name, league, tuple(rounds[tag])) for tag in tags]


def adds_up(side: Mapping[str, Any]) -> bool:
    """Whether a side's stored attacks make its score."""
    attacks = [a for m in side["members"] for a in m.get("attacks") or ()]
    best: dict[str, int] = {}
    for a in attacks:
        best[a["defenderTag"]] = max(best.get(a["defenderTag"], 0), a["stars"])
    return len(attacks) == side["attacks"] and sum(best.values()) == side["stars"]
