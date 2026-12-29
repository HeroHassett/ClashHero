"""Passing signups who weren't picked on to another clan's CWL roster: who can go, which roster comes
next, and which of its groups they go to."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from clashhero.db.database import Database, Row
from clashhero.repos import rosters as repo
from clashhero.utils.cwl_leagues import attack_share

SMALLEST_TEAM, FULL_TEAM = 5, 15  # players in a CWL war: the fewest there can be, and the usual number
STALE = timedelta(days=25)  # CWL comes once a month: a roster nobody joined for this long is an earlier one's


@dataclass(frozen=True)
class NextRoster:
    """Another CWL roster of the server, as a place to pass players on to."""

    id: int
    name: str
    clan_name: str
    league: str | None
    available: int  # signups that take part
    done: bool = False  # its lineup is made
    above: bool = False  # its clan is in a higher league
    skip: bool = False  # for a CWL that has begun or is over, or the same clan's

    @property
    def waiting(self) -> bool:
        return not (self.done or self.above or self.skip)


def rank(league: str | None) -> float:
    """A war league's place among all of them; one the bot doesn't know comes last."""
    return attack_share(league) or 0.0


def in_order(rosters: Iterable[NextRoster]) -> list[NextRoster]:
    """The rosters still waiting for a lineup first, by league. In the same league the clan with fewer
    players to choose from comes first, then the older roster."""
    return sorted(rosters, key=lambda r: (not r.waiting, -rank(r.league), r.available, r.id))


def next_in_line(rosters: Iterable[NextRoster]) -> NextRoster | None:
    """Where players go unless somebody picks another roster. Never to a higher league than their own."""
    return next((r for r in in_order(rosters) if r.waiting), None)


async def lineup_made(db: Database, roster_id: int) -> bool:
    """Confirmed holds a team. Locked players can be there before anybody was picked, so without others
    beside them they only count as one when they fill it."""
    confirmed, _ = await repo.find_suggestion_groups(db, roster_id)
    if confirmed is None:
        return False
    locked = [m["locked"] for m in await repo.list_members(db, roster_id) if m["group_id"] == confirmed]
    return len(locked) >= FULL_TEAM or (len(locked) >= SMALLEST_TEAM and not all(locked))


async def others(db: Database, roster: Mapping[str, Any], now: datetime | None = None) -> list[NextRoster]:
    """The server's other CWL rosters, the next one first (``in_order``)."""
    now = now or datetime.now(UTC)
    rows = await repo.list_rosters(db, roster["guild_id"], category="cwl")  # the newest last
    newest = {r["clan_tag"]: r["id"] for r in rows}
    clans = await db.fetchall(
        "SELECT clan_tag, war_league FROM clans "
        "WHERE clan_tag IN (SELECT clan_tag FROM rosters WHERE guild_id = ?)",
        (roster["guild_id"],),
    )
    leagues = {c["clan_tag"]: c["war_league"] for c in clans}
    joined = await db.fetchall(
        "SELECT roster_id, MAX(signed_up_at) AS last FROM roster_members GROUP BY roster_id"
    )
    last_signup = {r["roster_id"]: repo.as_dt(r["last"]) for r in joined}
    own = rank(leagues.get(roster["clan_tag"]))
    found = []
    for r in rows:
        if r["id"] == roster["id"]:
            continue
        league = leagues.get(r["clan_tag"])
        start, created = repo.as_dt(r["start_time"]), repo.as_dt(r["created_at"])
        used = max(created, last_signup.get(r["id"]) or created)
        past = (start is not None and start <= now) or used < now - STALE or r["id"] != newest[r["clan_tag"]]
        found.append(
            NextRoster(
                id=r["id"],
                name=r["name"],
                clan_name=r["clan_name"] or r["clan_tag"],
                league=league,
                available=r["member_count"],
                done=await lineup_made(db, r["id"]),
                above=rank(league) > own,
                skip=past or r["clan_tag"] == roster["clan_tag"],
            )
        )
    return in_order(found)


async def unpicked(db: Database, roster_id: int) -> tuple[list[Row], list[Row]]:
    """Who takes part and is in no group that managers fill: (who can be passed on, who is locked and
    stays). The strongest first, in case there isn't room for everybody."""
    roster = await repo.get_roster(db, roster_id)
    lineup = set(await repo.find_lineup(db, roster)) - {None} if roster else set()
    rest = [
        m
        for m in await repo.list_members(db, roster_id)
        if repo.participates(m) and m["group_id"] not in lineup and not m["managers_only"]
    ]
    rest.sort(key=lambda m: (-(m["town_hall"] or 0), -(m["heroes_total"] or 0), (m["name"] or "").casefold()))
    return [m for m in rest if not m["locked"]], [m for m in rest if m["locked"]]


async def places(db: Database, members: Sequence[Mapping[str, Any]], roster_id: int) -> dict[str, Row]:
    """The group of another roster each player goes to, by tag: the one called the same as theirs, so
    what they said about their availability stays, else the first that players can choose. Empty when
    it has none of those."""
    open_to_all = [g for g in await repo.place_groups(db, roster_id) if not g["managers_only"]]
    if not open_to_all:
        return {}
    by_name = {g["name"].strip().casefold(): g for g in open_to_all}
    return {
        m["player_tag"]: by_name.get((m["group_name"] or "").strip().casefold(), open_to_all[0])
        for m in members
    }
