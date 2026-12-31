"""What a clan's requirements are judged by: every member's account as it is now, since when they're in the
clan, and what they did in a game season.

Members play for sister clans too, so what they do counts over all of the server's clans. What the bot can't
know is kept apart from what didn't happen: nobody is blamed for a hole in its records."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from clashhero.db import Database
from clashhero.repos.autoboards import from_iso
from clashhero.repos.capital import can_take_part, counted_since
from clashhero.repos.push_events import cwl_months, cwl_over
from clashhero.repos.raid_attacks import left_open
from clashhero.repos.ranked_weeks import last_four, unsure_leagues
from clashhero.repos.stats import SHORT_BREAK, open_wars, stay_since
from clashhero.repos.war import WAR_FOUGHT
from clashhero.repos.war_facts import ClanWars, WarFacts, war_facts
from clashhero.services.snapshots import PlayerSnap
from clashhero.services.units import heroes_short
from clashhero.utils import ranked
from clashhero.utils.ranked import tier_number
from clashhero.utils.seasons import (
    Window,
    game_season,
    latest_clan_games,
    previous_game_season,
)

MEMBER_BREAK = timedelta(days=28)  # whoever is back within it never left the clan, and isn't new
NEW_FOR = timedelta(days=28)
SETTLE = timedelta(minutes=15)  # after the end of something, until its last numbers are in


@dataclass(frozen=True)
class Stay:
    """A time somebody was in a clan."""

    start: datetime
    end: datetime


@dataclass
class Member:
    """An account and what it did in a season, for any of the server's clans."""

    tag: str
    name: str
    # the account as it is now
    town_hall: int | None = None
    league: str | None = None
    best_league: str | None = None  # of the last four weeks
    league_unsure: bool = False  # it may be higher: the bot doesn't know the leagues of all four yet
    heroes: Mapping[str, tuple[int, int]] | None = None  # units.heroes_short; None: not known
    opted_in: bool | None = None  # wants to be in wars
    strikes: int = 0  # what the active ones weigh
    banned: bool = False
    last_seen: datetime | None = None  # their last sign of life; joining is one
    read_at: datetime | None = None  # when the bot last read their profile
    clan_tag: str | None = None  # where they are now
    clan_name: str | None = None
    # in the clan that's asked about
    elder: bool = False  # or higher
    joined: datetime | None = None  # since when they're a member; None: before the bot's first record of them
    settled: datetime | None = None  # later than that if they only looked around for less than a day at first
    last_join: datetime | None = None  # after the last break, however short
    read_before: datetime | None = None  # the clan's read before that one: they came at some time since
    new: bool = False
    came_from: str | None = None  # the server's clan a new member was in before
    first_cwl_after: int | None = None  # regular wars so far; None: they've played a CWL, or nobody knows
    # what they did
    counted: float = 1  # the part of the season that they were in the server's clans and the bot read these
    wars: dict[str, WarFacts] = field(default_factory=dict)  # by clan
    war_chances: int = 0  # regular wars there were since they settled in the clan
    raids: dict[str, int] = field(default_factory=dict)  # Raid Weekend -> attacks
    raid_chances: int = 0  # weekends since then that are over, and those they raided in
    districts: int = 0  # left unfinished
    districts_unsure: int = 0
    games: int = 0  # Clan Games points
    games_whole: bool = False  # there from the first day of the games to the last
    donated: int = 0
    points: int = 0  # of activity
    wins: int = 0  # multiplayer attacks won, at least
    wins_most: float | None = None  # and at most; None: the count began during the season
    wins_counted: float = 0  # the part of the season since then

    @property
    def since(self) -> datetime | None:
        """From when on they had the chance to do their part."""
        return self.settled or self.joined


@dataclass(frozen=True)
class Facts:
    clan_tag: str
    clan_tags: tuple[str, ...]  # the server's: what members do in any of them counts
    season: Window
    now: datetime
    members: tuple[Member, ...]  # by name
    followed: datetime  # since when the bot has seen everything in the clan
    games: Window | None  # the Clan Games that began in the season
    cwl: tuple[str, ...]  # the CWLs that did
    running: frozenset[str]  # what isn't over yet: "season", "wars", "raids", "games", "cwl"
    wars: ClanWars  # the clan's
    unwatched: tuple[datetime, ...] = ()  # its Raid Weekends whose attacks came in an unknown order

    @property
    def late(self) -> bool:
        """Whether some of the season was over when the bot began to follow the clan."""
        return self.followed > self.season.start

    @property
    def unseen(self) -> bool:
        """Whether all of it was."""
        return self.followed >= self.season.end

    @property
    def over(self) -> bool:
        return self.now >= self.season.end


# ------------------------------------------------------------------ when somebody was in a clan


def stays(
    moves: Sequence[tuple[datetime, bool]], in_clan: bool, start: datetime, end: datetime
) -> list[Stay]:
    """When a player was in a clan between ``start`` and ``end``. ``moves``: all their joins (True) and
    leaves there since ``start`` or longer, also those after ``end``; ``in_clan``: whether they're in it
    now."""
    since = start if (not moves[0][1] if moves else in_clan) else None
    found = []
    for when, joined in moves:
        if joined and since is None:
            since = when
        elif not joined and since is not None:
            found.append(Stay(since, when))
            since = None
    if since is not None:
        found.append(Stay(since, max(since, end)))
    return [Stay(max(s.start, start), min(s.end, end)) for s in found if s.start < end and s.end > start]


def together(parts: Iterable[Stay]) -> list[Stay]:
    """Stays in several clans as one where they follow each other: a break of less than a day is none."""
    merged: list[Stay] = []
    for s in sorted(parts, key=lambda s: (s.start, s.end)):
        if merged and s.start - merged[-1].end < SHORT_BREAK:
            merged[-1] = Stay(merged[-1].start, max(merged[-1].end, s.end))
        else:
            merged.append(s)
    return merged


def _overlap(parts: Iterable[Stay], start: datetime, end: datetime) -> timedelta:
    return sum((max(timedelta(), min(s.end, end) - max(s.start, start)) for s in parts), timedelta())


def _marks(values: Collection[Any]) -> str:
    return ",".join("?" * len(values))


async def _present(db: Database, clan_tag: str, until: datetime) -> list[str]:
    """Who was in the clan at a time. Members leave it for some hours to donate elsewhere or to fill up a
    war: whoever had been there for a day still is for one more."""
    start, moves = until - MEMBER_BREAK, defaultdict(list)
    for r in await db.fetchall(
        "SELECT player_tag, kind, occurred_at FROM clan_membership_events "
        "WHERE clan_tag = ? AND occurred_at >= ? ORDER BY occurred_at, id",
        (clan_tag, start.isoformat()),
    ):
        moves[r["player_tag"]].append((from_iso(r["occurred_at"]), r["kind"] == "join"))
    now = await db.fetchall("SELECT player_tag FROM players WHERE clan_tag = ?", (clan_tag,))
    here = {r["player_tag"] for r in now}
    present = []
    for tag in here | moves.keys():
        parts = together(stays(moves[tag], tag in here, start, until))
        if parts and (last := parts[-1]).end < until:
            out_again = until - last.end >= SHORT_BREAK or last.end - last.start < SHORT_BREAK
            parts = () if out_again else parts
        if parts:
            present.append(tag)
    return present


async def _members(db: Database, clan_tag: str, tags: Collection[str]) -> dict[str, Member]:
    rows = await db.fetchall(
        "SELECT p.*, c.name AS clan FROM players p LEFT JOIN clans c ON c.clan_tag = p.clan_tag "
        f"WHERE p.player_tag IN ({_marks(tags)}) ORDER BY p.name COLLATE NOCASE, p.player_tag",
        tuple(tags),
    )
    return {
        r["player_tag"]: Member(
            r["player_tag"],
            r["name"],
            r["town_hall"],
            r["league"],
            opted_in=None if r["war_opted_in"] is None else bool(r["war_opted_in"]),
            last_seen=from_iso(r["last_seen"]),
            clan_tag=r["clan_tag"],
            clan_name=r["clan"],
            elder=r["clan_tag"] == clan_tag and r["clan_role"] in ("admin", "coLeader", "leader"),
        )
        for r in rows
    }


# ------------------------------------------------------------------ the accounts


async def _heroes(db: Database, client: Any, members: Mapping[str, Member]) -> None:
    for r in await db.fetchall(
        f"SELECT key, data, updated_at FROM snapshot_cache WHERE key IN ({_marks(members)})",
        [f"player:{tag}" for tag in members],
    ):
        m, units = members[r["key"].partition(":")[2]], json.loads(r["data"]).get("units")
        m.read_at = from_iso(r["updated_at"])
        m.heroes = heroes_short(client, units, m.town_hall) if units else None


async def _leagues(db: Database, members: Mapping[str, Member], now: datetime) -> None:
    """Everybody's best league of the last four weeks."""
    since, leagues = last_four(now)[0], {tag: [m.league] for tag, m in members.items()}
    for r in await db.fetchall(
        f"SELECT player_tag, league FROM ranked_weeks WHERE week >= ? AND player_tag IN ({_marks(members)})",
        (since, *members),
    ):
        leagues[r["player_tag"]].append(r["league"])
    for r in await db.fetchall(
        "SELECT DISTINCT player_tag FROM legend_events WHERE battle_type = 'legend' AND legend_day >= ? "
        f"AND player_tag IN ({_marks(members)})",
        (since, *members),
    ):
        leagues[r["player_tag"]].append(ranked.LEAGUE_TIERS[-1])
    for tag, m in members.items():
        known = [x for x in leagues[tag] if tier_number(x) is not None]
        m.best_league = max(known, key=tier_number, default=None)
    for tag in await unsure_leagues(db, members, now):
        members[tag].league_unsure = True


async def _flags(db: Database, guild_id: int, members: Mapping[str, Member], now: datetime) -> None:
    for r in await db.fetchall(
        "SELECT player_tag, flag_type, SUM(weight) AS weight FROM flags WHERE guild_id = ? "
        f"AND (expires_at IS NULL OR expires_at > ?) AND player_tag IN ({_marks(members)}) "
        "GROUP BY player_tag, flag_type",
        (guild_id, now.isoformat(), *members),
    ):
        if r["flag_type"] == "ban":
            members[r["player_tag"]].banned = True
        else:
            members[r["player_tag"]].strikes = r["weight"]


async def accounts(
    db: Database, client: Any, guild_id: int, players: Iterable[PlayerSnap], now: datetime
) -> dict[str, Member]:
    """Accounts as the game shows them, in a clan of the server or not."""
    members = {
        p.tag: Member(
            p.tag,
            p.name,
            p.town_hall or None,
            p.league,
            heroes=heroes_short(client, p.units, p.town_hall) if p.units else None,
            opted_in=p.war_opted_in,
            read_at=now,
            clan_tag=p.clan_tag,
            clan_name=p.clan_name,
        )
        for p in players
    }
    if members:
        await _leagues(db, members, now)
        await _flags(db, guild_id, members, now)
    return members


# ------------------------------------------------------------------ since when they're members


async def arrivals(
    db: Database, client: Any, guild_id: int, clan_tag: str, start: datetime, end: datetime, now: datetime
) -> list[Member]:
    """Who last joined the clan between two times and is still in it. What they did isn't looked up."""
    rows = await db.fetchall(
        "SELECT m.player_tag FROM clan_membership_events m JOIN players p "
        "ON p.player_tag = m.player_tag AND p.clan_tag = m.clan_tag "
        "WHERE m.clan_tag = ? AND m.kind = 'join' AND m.occurred_at >= ? "
        "GROUP BY m.player_tag HAVING MAX(m.occurred_at) < ?",
        (clan_tag, start.isoformat(), end.isoformat()),
    )
    if not rows:
        return []
    members = await _members(db, clan_tag, [r["player_tag"] for r in rows])
    await _heroes(db, client, members)
    await _leagues(db, members, now)
    await _flags(db, guild_id, members, now)
    linked = await db.fetchall("SELECT clan_tag FROM guild_clans WHERE guild_id = ?", (guild_id,))
    await _arrived(db, clan_tag, {clan_tag, *(r["clan_tag"] for r in linked)}, members, now)
    return list(members.values())


async def _arrived(
    db: Database, clan_tag: str, clans: Collection[str], members: Mapping[str, Member], until: datetime
) -> None:
    """Since when everybody is a member, who is new, and what matters about these."""
    moves, last_read = defaultdict(list), {}
    for r in await db.fetchall(
        "SELECT player_tag, kind, occurred_at, last_read FROM clan_membership_events "
        f"WHERE clan_tag = ? AND occurred_at <= ? AND player_tag IN ({_marks(members)}) "
        "ORDER BY occurred_at, id",
        (clan_tag, until.isoformat(), *members),
    ):
        moves[r["player_tag"]].append(r)
        last_read[r["player_tag"], from_iso(r["occurred_at"])] = from_iso(r["last_read"])
    for tag, theirs in moves.items():
        m, joins = members[tag], [r for r in theirs if r["kind"] == "join"]
        if joins:
            m.last_join, m.read_before = (from_iso(joins[-1][x]) for x in ("occurred_at", "last_read"))
            m.last_seen = max(filter(None, (m.last_seen, m.last_join)))
        while theirs and theirs[-1]["kind"] == "leave":  # only just out of it, or the bot missed them return
            theirs.pop()
        m.joined = from_iso(stay_since(theirs, MEMBER_BREAK))
        m.settled = _settled(theirs, m.joined, until) if m.joined else None
    new = {tag: m.joined for tag, m in members.items() if m.joined and m.joined >= until - NEW_FOR}
    # They came at some time since the read before: also for a war that was found by then.
    for tag in await _there_before(db, clan_tag, {tag: last_read[tag, at] or at for tag, at in new.items()}):
        members[tag].joined = members[tag].settled = None
        del new[tag]
    came_from = await _came_from(db, clan_tag, [c for c in clans if c != clan_tag], new)
    for tag in new:
        members[tag].new, members[tag].came_from = True, came_from.get(tag)
    # Of whoever may have come before the clan was linked (again), nobody knows how many wars there were.
    linked = await db.fetchval("SELECT MIN(added_at) FROM guild_clans WHERE clan_tag = ?", (clan_tag,))
    came = {tag: last_read.get((tag, m.joined)) or m.joined for tag, m in members.items() if m.joined}
    since = {tag for tag, at in came.items() if linked and at >= from_iso(linked)}
    await _first_cwl(db, clans, {tag: members[tag] for tag in since})


def _settled(moves: Iterable[Mapping[str, Any]], joined: datetime, until: datetime) -> datetime:
    """When the first stay of a day or longer began since they joined, or the one that's still going on."""
    steps = [(from_iso(r["occurred_at"]), r["kind"] == "join") for r in moves]
    theirs = together(stays([step for step in steps if step[0] >= joined], True, joined, until))
    return next((s.start for s in theirs if s.end - s.start >= SHORT_BREAK), theirs[-1].start)


async def _there_before(db: Database, clan_tag: str, joined: Mapping[str, datetime]) -> set[str]:
    """Who was in the clan's wars or raids in the weeks before the bot saw them join: a clan may be added
    while its regulars are away for CWL. ``joined``: when each of them can have joined at the earliest."""
    if not joined:
        return set()
    marks = _marks(joined)
    before = await db.fetchall(
        "SELECT m.player_tag, s.end_time AS at FROM raid_members m JOIN raid_seasons s "
        "ON s.clan_tag = m.clan_tag AND s.start_time = m.start_time "
        f"WHERE m.clan_tag = ? AND m.player_tag IN ({marks}) UNION ALL "
        "SELECT m.player_tag, w.preparation_start FROM war_members m JOIN wars w ON w.id = m.war_id "
        f"WHERE w.clan_tag = ? AND m.is_opponent = 0 AND m.player_tag IN ({marks})",
        (clan_tag, *joined, clan_tag, *joined),
    )
    known = set()
    for r in before:
        came = joined[r["player_tag"]]
        if r["at"] and came - MEMBER_BREAK <= from_iso(r["at"]) <= came:
            known.add(r["player_tag"])
    return known


async def _came_from(
    db: Database, clan_tag: str, others: Collection[str], new: Mapping[str, datetime]
) -> dict[str, str]:
    """The server's other clan that new members left when they came, by name."""
    if not new or not others:
        return {}
    found: dict[str, tuple[timedelta, str]] = {}
    for r in await db.fetchall(
        "SELECT m.player_tag, m.occurred_at, COALESCE(c.name, m.clan_tag) AS clan "
        "FROM clan_membership_events m LEFT JOIN clans c ON c.clan_tag = m.clan_tag "
        f"WHERE m.kind = 'leave' AND m.clan_tag IN ({_marks(others)}) AND m.player_tag IN ({_marks(new)})",
        (*others, *new),
    ):
        between = abs(from_iso(r["occurred_at"]) - new[r["player_tag"]])
        if between < SHORT_BREAK and (r["player_tag"] not in found or between < found[r["player_tag"]][0]):
            found[r["player_tag"]] = (between, r["clan"])
    return {tag: clan for tag, (_, clan) in found.items()}


async def _first_cwl(db: Database, clans: Collection[str], members: Mapping[str, Member]) -> None:
    """How many regular wars there were for whoever hasn't played a CWL yet, all in the server's clans.
    ``members``: whoever the bot saw join this one. If they were in another one before it saw them join
    there, nobody knows how many there were."""
    if not members:
        return
    firsts = await db.fetchall(  # with MIN, SQLite takes the other columns from the earliest row
        "SELECT player_tag, kind, MIN(occurred_at) FROM clan_membership_events "
        f"WHERE clan_tag IN ({_marks(clans)}) AND player_tag IN ({_marks(members)}) "
        "GROUP BY clan_tag, player_tag",
        (*clans, *members),
    )
    before = {r["player_tag"] for r in firsts if r["kind"] == "leave"}
    # A CWL with these clans from before the bot followed them, as it looked it up for a suggested lineup.
    before |= {
        r["player_tag"]
        for r in await db.fetchall(
            "SELECT player_tag FROM cwl_lookups WHERE rounds != '[]' "
            f"AND clan_tag IN ({_marks(clans)}) AND player_tag IN ({_marks(members)})",
            (*clans, *members),
        )
    }
    fought = {
        r["player_tag"]: (r["wars"], r["cwl"])
        for r in await db.fetchall(
            "SELECT m.player_tag, SUM(w.war_type = 'random') AS wars, SUM(w.war_type = 'cwl') AS cwl "
            f"FROM war_members m JOIN wars w ON w.id = m.war_id WHERE {WAR_FOUGHT} AND m.is_opponent = 0 "
            f"AND w.clan_tag IN ({_marks(clans)}) AND m.player_tag IN ({_marks(members)}) "
            "GROUP BY m.player_tag",
            (*clans, *members),
        )
    }
    for tag, m in members.items():
        wars, cwl = fought.get(tag, (0, 0))
        m.first_cwl_after = None if cwl or tag in before else wars


# ------------------------------------------------------------------ everything about a clan


def season_games(season: Window) -> Window | None:
    """The Clan Games that began in a season. Once a year there are none: they begin on the 22nd."""
    games = latest_clan_games(season.end - timedelta(seconds=1))
    return games if games.start >= season.start else None


async def load(
    db: Database, client: Any, guild_id: int, clan_tag: str, season: Window, now: datetime
) -> Facts:
    """The clan's members now, or at the end of a ``season`` that's over, with what they did in it.
    ``client``: coc.py's, for its game data."""
    until = min(now, season.end)
    linked = {
        r["clan_tag"]: from_iso(r["added_at"])
        for r in await db.fetchall(
            "SELECT clan_tag, added_at FROM guild_clans WHERE guild_id = ?", (guild_id,)
        )
    }
    clans = tuple(dict.fromkeys([clan_tag, *linked]))
    # A clan that was off the server for a while may have done things that nobody saw.
    followed = {
        tag: max(await counted_since(db, tag, season.start) or now, linked.get(tag, now)) for tag in clans
    }
    games, cwl = season_games(season), cwl_months(season)[:-1]
    weekends = await _weekends(db, clans, season)
    members = await _members(db, clan_tag, await _present(db, clan_tag, until))
    fought, unwatched = ClanWars(), ()
    if members:
        await _heroes(db, client, members)
        await _leagues(db, members, now)
        await _flags(db, guild_id, members, now)
        await _arrived(db, clan_tag, clans, members, until)
        there = await _whereabouts(db, followed, members, season, now)
        fought = await _wars(db, clan_tag, clans, members, season, cwl, followed[clan_tag])
        unwatched = await _raids(db, clan_tag, members, weekends, followed[clan_tag])
        await _counters(db, clans, members, season)
        await _wins(db, members, season, until)
        if games:
            await _games(db, members, there, games)
    return Facts(
        clan_tag,
        clans,
        season,
        now,
        tuple(members.values()),
        followed[clan_tag],
        games,
        cwl,
        await _running(db, clans, season, now, weekends, games, cwl),
        fought,
        unwatched,
    )


async def _running(
    db: Database,
    clans: Sequence[str],
    season: Window,
    now: datetime,
    weekends: Mapping[tuple[str, str], Mapping[str, Any]],
    games: Window | None,
    cwl: Sequence[str],
) -> frozenset[str]:
    """What began in the season and isn't over yet."""
    on = now < season.end
    going = {
        "season": on,
        "wars": on or await open_wars(db, clans, season.start, season.end, war_type="random") > 0,
        "raids": on or any(w["state"] != "ended" for w in weekends.values()),
        "games": games is not None and now < games.end + SETTLE,
        "cwl": bool(cwl) and now < cwl_over(cwl[-1]),
    }
    return frozenset(what for what, still in going.items() if still)


async def _whereabouts(
    db: Database,
    followed: Mapping[str, datetime],
    members: Mapping[str, Member],
    season: Window,
    now: datetime,
) -> dict[str, list[Stay]]:
    """When everybody was in the server's clans since the season began, as far as the bot was reading them.
    (Until now: what began in the season may end days after it.)"""
    moves: dict[tuple[str, str], list[tuple[datetime, bool]]] = defaultdict(list)
    for r in await db.fetchall(
        "SELECT clan_tag, player_tag, kind, occurred_at FROM clan_membership_events "
        f"WHERE clan_tag IN ({_marks(followed)}) AND player_tag IN ({_marks(members)}) AND occurred_at >= ? "
        "ORDER BY occurred_at, id",
        (*followed, *members, season.start.isoformat()),
    ):
        moves[r["player_tag"], r["clan_tag"]].append((from_iso(r["occurred_at"]), r["kind"] == "join"))
    there, until = {}, min(now, season.end)
    for tag, m in members.items():
        there[tag] = together(
            s
            for clan, since in followed.items()
            for s in stays(moves[tag, clan], clan == m.clan_tag, max(season.start, since), now)
        )
        m.counted = _overlap(there[tag], season.start, until) / (until - season.start or SETTLE)
    return there


def _since(at: str | None, when: datetime) -> bool:
    return at is not None and from_iso(at) >= when


async def _wars(
    db: Database,
    clan_tag: str,
    clans: Sequence[str],
    members: Mapping[str, Member],
    season: Window,
    cwl: Sequence[str],
    followed: datetime,
) -> ClanWars:
    """Everybody's wars. What somebody did wrong for another clan before they came isn't this one's
    business. Of the war that was on when the bot came, nobody knows who was there when it was prepared."""
    facts, fought = await war_facts(db, clans, since=season.start, until=season.end, cwl_seasons=cwl)
    for (clan, tag), w in facts.items():
        if m := members.get(tag):
            m.wars[clan] = w
            if clan != clan_tag:
                came = m.joined or followed
                w.missed = [x for x in w.missed if _since(x.at, came)]
                w.cwl_missed = [x for x in w.cwl_missed if _since(x.at, came)]
                w.loot = [a for a in w.loot if _since(a["seen_at"], came)]
                w.repeats = [a for a in w.repeats if _since(a["seen_at"], came)]
    for m in members.values():
        since = sum(_since(at, m.since or followed) for at in fought[clan_tag].starts)
        m.war_chances = max(since, sum(w.wars for w in m.wars.values()))
    return fought[clan_tag]


async def _weekends(
    db: Database, clans: Sequence[str], season: Window
) -> dict[tuple[str, str], Mapping[str, Any]]:
    """The clans' Raid Weekends that began in the season."""
    rows = await db.fetchall(
        "SELECT clan_tag, start_time, end_time, state FROM raid_seasons "
        f"WHERE clan_tag IN ({_marks(clans)}) AND start_time >= ? AND start_time < ? ORDER BY start_time",
        (*clans, season.start.isoformat(), season.end.isoformat()),
    )
    return {(r["clan_tag"], r["start_time"]): r for r in rows}


async def _raids(
    db: Database,
    clan_tag: str,
    members: Mapping[str, Member],
    weekends: Mapping[tuple[str, str], Mapping[str, Any]],
    followed: datetime,
) -> tuple[datetime, ...]:
    """Attacks and unfinished districts of each weekend. Returns the clan's weekends without the latter."""
    if not weekends:
        return ()
    clans, starts = {clan for clan, _ in weekends}, {start for _, start in weekends}
    here = (*clans, *starts)
    where = f"clan_tag IN ({_marks(clans)}) AND start_time IN ({_marks(starts)})"
    for r in await db.fetchall(
        f"SELECT player_tag, start_time, SUM(attacks) AS attacks FROM raid_members WHERE {where} "
        f"AND player_tag IN ({_marks(members)}) GROUP BY player_tag, start_time ORDER BY start_time",
        (*here, *members),
    ):
        members[r["player_tag"]].raids[r["start_time"]] = r["attacks"]
    ended = [start for (clan, start), w in weekends.items() if clan == clan_tag and w["state"] == "ended"]
    for m in members.values():
        since = m.since or followed
        m.raid_chances = len({*m.raids, *(start for start in ended if _since(start, since))})
    attacks = defaultdict(list)
    for r in await db.fetchall(f"SELECT * FROM raid_attacks WHERE {where}", here):
        attacks[r["clan_tag"], r["start_time"]].append(r)
    watched = {weekend for weekend, made in attacks.items() if any(a["last_read"] for a in made)}
    for clan, start in watched:
        proven, unsure = left_open(attacks[clan, start])
        for found, name in ((proven, "districts"), (unsure, "districts_unsure")):
            for player, *_ in found:
                m = members.get(player)
                if m and (clan == clan_tag or _since(start, m.joined or followed)):
                    setattr(m, name, getattr(m, name) + 1)
    return tuple(from_iso(start) for start in ended if (clan_tag, start) not in watched)


async def _counters(
    db: Database, clans: Sequence[str], members: Mapping[str, Member], season: Window
) -> None:
    """Donations and activity."""
    for r in await db.fetchall(
        "SELECT player_tag, SUM(donations) AS n FROM season_stats WHERE season_id = ? "
        f"AND clan_tag IN ({_marks(clans)}) AND player_tag IN ({_marks(members)}) GROUP BY player_tag",
        (season.id, *clans, *members),
    ):
        members[r["player_tag"]].donated = r["n"]
    for r in await db.fetchall(
        "SELECT player_tag, SUM(count) AS n FROM activity WHERE hour >= ? AND hour < ? "
        f"AND player_tag IN ({_marks(members)}) GROUP BY player_tag",
        (f"{season.start:%Y-%m-%dT%H}", f"{season.end:%Y-%m-%dT%H}", *members),
    ):
        members[r["player_tag"]].points = r["n"]


async def _wins(db: Database, members: Mapping[str, Member], season: Window, until: datetime) -> None:
    """Attacks won: what the count of the achievement rose by. What it rose by between the last read of a
    season and the first of the next one may belong to either."""
    before, after = previous_game_season(season.start), game_season(season.end)
    marks = {
        (r["season_id"], r["player_tag"]): r
        for r in await db.fetchall(
            f"SELECT * FROM battle_marks WHERE season_id IN (?, ?, ?) AND player_tag IN ({_marks(members)})",
            (before.id, season.id, after.id, *members),
        )
    }
    for tag, m in members.items():
        if not (mark := marks.get((season.id, tag))):
            continue
        m.wins, first = mark["last_count"] - mark["first_count"], from_iso(mark["first_at"])
        last, following = marks.get((before.id, tag)), marks.get((after.id, tag))
        at_most = following["first_count"] if following else mark["last_count"]
        if until == season.end and not following:  # nobody has looked since
            at_most = math.inf
        if last:
            m.wins_most = at_most - last["last_count"]
        elif first <= season.start + SETTLE:
            m.wins_most = at_most - mark["first_count"]
        else:
            m.wins_counted = max(timedelta(), until - first) / (season.end - season.start)


async def _games(
    db: Database, members: Mapping[str, Member], there: Mapping[str, Sequence[Stay]], games: Window
) -> None:
    for r in await db.fetchall(
        "SELECT player_tag, points FROM clan_games_points WHERE games_id = ? "
        f"AND player_tag IN ({_marks(members)})",
        (games.id, *members),
    ):
        members[r["player_tag"]].games = r["points"]
    for tag, m in members.items():
        whole = any(s.start <= games.start and s.end >= games.end for s in there[tag])
        m.games_whole = can_take_part(m.town_hall) and whole
