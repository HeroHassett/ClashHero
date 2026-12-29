"""Clan War League rules per war league: promotion/demotion counts, medals and bonuses.

Source: the Clash of Clans wiki's Clan War Leagues table, after the 27 Apr 2026 update. League names
are the API's, and this table is the one place to edit if Supercell changes a number. Unknown leagues
or war sizes give ``None`` (callers show nothing rather than a wrong number).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class LeagueRules:
    promoted: int
    demoted: int
    medals: tuple[int, ...]  # 1st..8th place
    medals_per_bonus: int
    guaranteed: Mapping[int, int]  # war size (5/15/30) -> guaranteed bonuses; sizes not played are absent


# (league, promoted, demoted, medals for 1st, step per place, medals per bonus, guaranteed by size)
_NO_SMALL = {5: 0, 15: 1, 30: 2}
_MID = {5: 0, 15: 2, 30: 4}
_MASTER = {5: 1, 15: 3, 30: 6}
_ROWS: tuple[tuple[str, int, int, int, int, int, dict[int, int]], ...] = (
    ("Bronze League III", 3, 0, 46, 2, 42, _NO_SMALL),
    ("Bronze League II", 3, 1, 58, 2, 45, _NO_SMALL),
    ("Bronze League I", 3, 1, 70, 2, 48, _NO_SMALL),
    ("Silver League III", 2, 1, 88, 3, 51, _NO_SMALL),
    ("Silver League II", 2, 2, 106, 3, 54, _NO_SMALL),
    ("Silver League I", 2, 2, 124, 3, 57, _NO_SMALL),
    ("Gold League III", 2, 2, 148, 4, 60, _MID),
    ("Gold League II", 2, 2, 172, 4, 63, _MID),
    ("Gold League I", 2, 2, 196, 4, 66, _MID),
    ("Crystal League III", 2, 2, 220, 4, 69, _MID),
    ("Crystal League II", 2, 2, 244, 4, 72, _MID),
    ("Crystal League I", 2, 2, 274, 5, 75, _MID),
    ("Master League III", 2, 2, 304, 5, 78, _MASTER),
    ("Master League II", 2, 2, 334, 5, 81, _MASTER),
    ("Master League I", 1, 2, 364, 5, 84, _MASTER),
    ("Champion League III", 1, 2, 388, 4, 87, {15: 4}),
    ("Champion League II", 1, 2, 412, 4, 90, {15: 4}),
    ("Champion League I", 1, 2, 436, 4, 93, {15: 4}),
    ("Titan League III", 1, 2, 454, 3, 96, {15: 5}),
    ("Titan League II", 1, 2, 472, 3, 99, {15: 5}),
    ("Titan League I", 1, 2, 490, 3, 102, {15: 5}),
    ("Legend League", 0, 2, 508, 3, 105, {15: 6}),
)

RULES: dict[str, LeagueRules] = {
    name: LeagueRules(
        promoted=up,
        demoted=down,
        medals=tuple(first - step * i for i in range(8)),
        medals_per_bonus=per_bonus,
        guaranteed=MappingProxyType(dict(guaranteed)),
    )
    for name, up, down, first, step, per_bonus, guaranteed in _ROWS
}


# How much less a CWL attack says about a player than one made a league higher: this, divided by how many
# clans of a group move up. So a league that only the winner gets out of is a bigger step (6%) than one
# with two places (3%) or three (2%), and 21 stars in Titan League I are just behind 20 in Legend League.
LEAGUE_STEP = 0.06
UNRANKED = "Unranked"  # the API's name for a clan that is in no league yet


def _attack_shares() -> dict[str, float]:
    shares, share = {}, 1.0
    for name, rules in reversed(RULES.items()):
        if rules.promoted:
            share *= 1 - LEAGUE_STEP / rules.promoted
        shares[name] = share
    lowest = next(iter(RULES.values()))
    return {**shares, UNRANKED: share * (1 - LEAGUE_STEP / lowest.promoted)}  # just below the lowest


ATTACK_SHARES = MappingProxyType(_attack_shares())


def attack_share(league: str | None) -> float | None:
    """What an attack in this war league counts next to the same one in the top league (1)."""
    return ATTACK_SHARES.get(league) if league else None


# Who moves up and down, and the guaranteed bonuses, are known for groups of eight clans. The CWLs of some
# Februaries had groups of six and five rounds, with fewer of the former and two more of the latter:
# https://supercell.com/en/games/clashofclans/blog/news/february-clan-war-leagues (2022)
# https://supercell.com/en/games/clashofclans/blog/news/february-clan-war-leagues-2 (2024)
# Both posts are older than today's leagues, so their numbers can't be taken over as they are.
FULL_GROUP = 8


def league_rules(league: str | None) -> LeagueRules | None:
    return RULES.get(league) if league else None


def group_rules(league: str | None, clans: int) -> LeagueRules | None:
    """The league's rules in a group of ``clans``, if it's a full one: promotion, demotion and bonuses
    aren't known for a smaller one."""
    return league_rules(league) if clans >= FULL_GROUP else None


def zone(league: str | None, place: int, clans: int = FULL_GROUP) -> str | None:
    """ "up" for a promotion place, "down" for a demotion place (counted from the group's bottom)."""
    rules = group_rules(league, clans)
    if rules is None or place < 1:
        return None
    if place <= rules.promoted:
        return "up"
    if rules.demoted and place > clans - rules.demoted:
        return "down"
    return None


def place_medals(league: str | None, place: int) -> int | None:
    rules = league_rules(league)
    if rules is None or not 1 <= place <= len(rules.medals):
        return None
    return rules.medals[place - 1]


def bonuses(league: str | None, war_size: int | None, wins: int) -> tuple[int, int] | None:
    """(guaranteed, total) bonuses; total adds one per war won. None if league or size is unknown."""
    rules = league_rules(league)
    if rules is None or war_size is None or war_size not in rules.guaranteed:
        return None
    guaranteed = rules.guaranteed[war_size]
    return guaranteed, guaranteed + wins
