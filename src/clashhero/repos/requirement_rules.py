"""A clan's requirements: which there can be, how leaders type them in, and who meets them.

Every rule is optional. They're stored as {rule: value}; whoever reads them goes through :func:`clean`."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Any

from clashhero.constants import MAX_TOWN_HALL
from clashhero.repos.capital import can_take_part
from clashhero.repos.requirement_facts import Facts, Member
from clashhero.repos.war_facts import Missed
from clashhero.utils.ranked import current_name, tier_number

ENOUGH_ATTACKS = 5  # below that, a three-star rate says too little to hold it against somebody
ENOUGH_TIME = 0.75  # of a season, before what somebody did in it can be too little
FIRST_WEEK = timedelta(days=7)  # whoever came after it is too new to have done enough
WAR_TAKES = timedelta(hours=47)  # with its preparation: a clan has one after the other
Rules = Mapping[str, Any]


class Kind(Enum):
    ACCOUNT = "account"  # what an account has to be like to join
    MINIMUM = "minimum"  # to reach in a season
    LIMIT = "limit"  # too many as soon as it's reached
    RATE = "rate"
    READY = "ready"  # before a first CWL
    DETAIL = "detail"  # how another rule is meant


@dataclass(frozen=True)
class Rule:
    kind: Kind
    ask: str  # above its field in the form: 45 characters at most
    hint: str  # below that: 100. {season} is the one that's on
    least: int = 1
    most: int = 100


JOINING = ("town_hall", "league", "heroes")  # the rules an account can be checked against before it joins
ATTACKS_ON = ("same", "higher", "all")  # which attacks a three-star rate goes by; the first by default
TODAY = ("cwl_wars", "away", "strikes")  # rules about how things are now, not about a season

# The names of the rules are saved in databases: add some, but never rename one.
RULES: dict[str, Rule] = {
    "town_hall": Rule(Kind.ACCOUNT, "Lowest Town Hall", "A number, like 17.", most=MAX_TOWN_HALL),
    "league": Rule(Kind.ACCOUNT, "Lowest ranked league", "Their best league of the last four weeks counts."),
    "heroes": Rule(
        Kind.ACCOUNT,
        "Rushed hero levels allowed",
        "Below the previous Town Hall's max, all heroes together. 0 = none.",
        least=0,
        most=500,
    ),
    "keep": Rule(
        Kind.DETAIL,
        "Which ones must every member keep to?",
        "Nothing ticked = they're only for new members.",
    ),
    "wars": Rule(
        Kind.MINIMUM,
        "Wars each season, at least",
        "Only ones they attacked in, without CWL. A season is 28 days, now {season}.",
        most=28,
    ),
    "war_missed": Rule(
        Kind.LIMIT,
        "How many missed war attacks are too many?",
        "In a season. 4 means: 3 are fine, the 4th is too many.",
    ),
    "war_rate": Rule(
        Kind.RATE,
        "Three-star rate in %, at least",
        f"In the season's wars and CWL, judged from {ENOUGH_ATTACKS} attacks on.",
    ),
    "war_rate_on": Rule(
        Kind.DETAIL,
        "Which attacks count for the rate?",
        "Attacks on bases that had three stars already never count.",
    ),
    "war_loot": Rule(
        Kind.LIMIT,
        "How many loot hits are too many?",
        "On a base at three stars while one of their Town Hall or lower was open. 1 = not even one.",
    ),
    "cwl_missed": Rule(
        Kind.LIMIT, "How many missed CWL attacks are too many?", "In one CWL. 1 = not even one.", most=7
    ),
    "cwl_repeats": Rule(
        Kind.LIMIT,
        "How many repeated bases are too many?",
        "CWL attacks on a base where a clanmate already had stars. 1 = not even one.",
        most=7,
    ),
    "cwl_wars": Rule(
        Kind.READY,
        "Wars before a first CWL",
        "Regular wars of any of your clans. Who has fewer is listed as not ready for CWL yet.",
        most=28,
    ),
    "games": Rule(
        Kind.MINIMUM,
        "Points in each Clan Games, at least",
        "The games that begin in the season.",
        most=50_000,
    ),
    "raids": Rule(Kind.MINIMUM, "Raid Weekends each season, at least", "A season has 4 of them.", most=4),
    "raid_attacks": Rule(
        Kind.DETAIL,
        "Attacks that make a Raid Weekend count",
        "From 1 to 6. Empty = one attack is enough.",
        most=6,
    ),
    "districts": Rule(
        Kind.LIMIT,
        "How many unfinished districts are too many?",
        "Left for somebody else to finish while they attacked another one.",
    ),
    "wins": Rule(
        Kind.MINIMUM,
        "Multiplayer attacks won each season",
        "Regular and ranked battles together. Wars don't count.",
        most=10_000,
    ),
    "donations": Rule(
        Kind.MINIMUM,
        "Donations each season",
        "Troops, spells and Siege Machines, as the game counts them.",
        most=1_000_000,
    ),
    "points": Rule(
        Kind.MINIMUM,
        "Activity points each season",
        "One for each sign of life ClashHero sees. Other bots count differently.",
        most=10_000,
    ),
    "away": Rule(
        Kind.LIMIT,
        "How many days without activity are too many?",
        "14 means: after two weeks without a sign of life.",
        most=90,
    ),
    "strikes": Rule(Kind.LIMIT, "How many strikes are too many?", "Active ones, given with /flag create."),
}


@dataclass(frozen=True)
class Group:
    """Rules that are set in one form."""

    name: str
    icon: str  # a key of style.ICONS
    rules: tuple[str, ...]  # 5 at most: a form holds no more


GROUPS: dict[str, Group] = {
    "accounts": Group("To join", "heroes", ("town_hall", "league", "heroes", "keep")),
    "war": Group("War", "war", ("wars", "war_missed", "war_rate", "war_rate_on", "war_loot")),
    "cwl": Group("CWL", "cwl", ("cwl_missed", "cwl_repeats", "cwl_wars")),
    "clan": Group("Raids and Clan Games", "capital", ("games", "raids", "raid_attacks", "districts")),
    "activity": Group("Activity", "time", ("wins", "donations", "points", "away")),
    "strikes": Group("Strikes and exceptions", "warning", ("strikes",)),
}
_NUMBER = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)\s*[%+]?\s*(?:days?)?", re.IGNORECASE)


# ------------------------------------------------------------------ reading them


def read_number(key: str, typed: str) -> int | None:
    """A number as somebody typed it ("4+", "50%", "4,000", "14 days"); None for an emptied field.
    ValueError says which numbers it can be."""
    if not typed.strip():
        return None
    rule, number = RULES[key], _NUMBER.fullmatch(typed.strip())
    value = int(number[1].replace(",", "")) if number else None
    if value is None or not rule.least <= value <= rule.most:
        raise ValueError(f"from {rule.least} to {rule.most:,}")
    return value


def _read(key: str, value: Any) -> Any:
    """A stored value, or None when it can't be one."""
    if key == "league":
        return current_name(value) if isinstance(value, str) and tier_number(value) else None
    if key == "war_rate_on":
        return value if value in ATTACKS_ON else None
    if key == "keep":
        return [rule for rule in JOINING if rule in value] or None if isinstance(value, list) else None
    fits = type(value) is int and RULES[key].least <= value <= RULES[key].most
    return value if fits else None


def clean(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The rules as they're stored, in the order of the forms. One that isn't known (any more) or whose
    value is broken is left out, and the others still count."""
    read = {key: _read(key, stored[key]) for key in RULES if stored.get(key) is not None}
    return {key: value for key, value in read.items() if value is not None}


def seasonal(rules: Iterable[str]) -> list[str]:
    """Those that say who did too little or too much in a season that's over."""
    kinds = Kind.MINIMUM, Kind.LIMIT, Kind.RATE
    return [rule for rule in rules if RULES[rule].kind in kinds and rule not in TODAY]


def for_everybody(rules: Rules) -> list[str]:
    """The rules to join that every member has to keep to, not only new ones."""
    return [rule for rule in rules.get("keep", ()) if rule in rules]


# ------------------------------------------------------------------ who meets them


class State(Enum):
    MET = "met"
    BROKEN = "broken"
    OPEN = "open"  # not reached yet, and there's still time
    UNKNOWN = "unknown"  # not reached as far as the bot knows, which isn't all


@dataclass(frozen=True)
class Finding:
    """How somebody stands with one rule, or a "ban", which counts without one."""

    rule: str
    state: State
    value: Any = None  # what they're at: a number, a league, or for a rate (three-star attacks, all attacks)
    need: Any = None  # what the rule asks for
    # Why it can't be told:
    #   "unread"  the bot doesn't know the account well enough yet
    #   "weeks"   it doesn't know the leagues of the last four weeks yet
    #   "late"    they came after the first week of the season
    #   "partly"  the bot didn't see all of what they did, or they weren't there all the time
    #   "few"     there were fewer wars or raids than the rule asks for
    #   "picked"  they were ready for war, and weren't in enough lineups
    #   "left"    it takes the attacks of wars they had left to reach the limit
    #   "unseen"  the bot missed something that would decide it
    #   "attacks" too few of them for a rate
    # Or more about a broken rule: "opted" (they're opted out of wars now), "idle" (they were in enough
    # wars, but didn't attack).
    why: str = ""


def _account(key: str, rules: Rules, m: Member) -> Finding:
    need = rules[key]
    if key == "town_hall":
        value, short = m.town_hall, m.town_hall is not None and m.town_hall < need
    elif key == "league":
        value, tier = m.best_league, tier_number(m.best_league)
        short = tier is not None and tier < tier_number(need)
        if short and m.league_unsure:
            return Finding(key, State.UNKNOWN, value, need, "weeks")
    else:
        value = None if m.heroes is None else sum(limit - level for level, limit in m.heroes.values())
        short = value is not None and value > need
    if value is None:
        return Finding(key, State.UNKNOWN, None, need, "unread")
    return Finding(key, State.BROKEN if short else State.MET, value, need)


def below_joining(rules: Rules, m: Member) -> list[Finding]:
    """What an account lacks to join the clan, and what isn't known about it."""
    found = [_account(key, rules, m) for key in JOINING if key in rules]
    return [x for x in found if x.state is not State.MET]


def fits(rules: Rules, m: Member) -> bool | None:
    """Whether an account meets the rules to join; None: that can't be told."""
    lacks = {x.state for x in below_joining(rules, m)}
    return False if State.BROKEN in lacks else None if lacks else True


def _limit(key: str, rules: Rules, sure: int, left: int = 0, unseen: int = 0) -> Finding:
    """``left`` and ``unseen``: more that isn't enough to hold it against anybody by itself."""
    need, known = rules[key], sure + left
    if sure >= need:
        return Finding(key, State.BROKEN, sure, need)
    if known + unseen >= need:
        return Finding(key, State.UNKNOWN, known, need, "left" if known >= need else "unseen")
    return Finding(key, State.MET, sure, need)


def _missed(key: str, rules: Rules, wars: list[Missed]) -> Finding:
    return _limit(
        key,
        rules,
        sum(x.attacks for x in wars if x.seen and not x.left),
        sum(x.attacks for x in wars if x.seen and x.left),
        sum(x.attacks for x in wars if not x.seen),
    )


def _share(value: int, need: int, part: float) -> str | None:
    """Whether a part of a season is enough to say that somebody did too little: why not, or None. It isn't
    if twice their pace on the other days would have been enough."""
    if part < ENOUGH_TIME:
        return "partly"
    return None if value + 2 * value * (1 - part) / part < need else "partly"


def _before(m: Member, facts: Facts) -> timedelta:
    """How long somebody had been in the clan this season when the bot began to follow it. It then reads the
    war that's on and the newest Raid Weekend, but none from before."""
    came = max(m.since or facts.season.start, facts.season.start)
    return max(timedelta(), facts.followed - came)


def _minimum(key: str, rules: Rules, m: Member, facts: Facts) -> Finding | None:
    """What somebody did against what the rule asks for. It's only held against them if they had the time
    and the chance to do it, and the bot saw all of it."""
    need, what, broken = rules[key], "season", ""
    unfair: str | None
    if key in ("games", "raids") and not can_take_part(m.town_hall):
        return None
    if key == "wars":
        what, value = "wars", sum(w.played for w in m.wars.values())
        lineups = sum(w.wars for w in m.wars.values())
        broken = "idle" if lineups >= need else "opted"
        ready = lineups < need and m.opted_in is not False
        unfair = "few" if m.war_chances < need else "picked" if ready else None
    elif key == "raids":
        what, value = "raids", sum(n >= rules.get("raid_attacks", 1) for n in m.raids.values())
        unfair = "few" if m.raid_chances < need else None
    elif key == "games":
        if facts.games is None:
            return None
        what, value, unfair = "games", m.games, None if m.games_whole else "partly"
    elif key == "wins":
        value = m.wins
        if m.wins_most is None:
            unfair = _share(value, need, m.wins_counted)
        else:
            unfair = None if m.wins_most < need else "unseen"
    else:
        value = m.donated if key == "donations" else m.points
        unfair = _share(value, need, m.counted)
    if value >= need:
        return Finding(key, State.MET, value, need)
    if what in facts.running:
        return Finding(key, State.OPEN, value, need)
    if key in ("wars", "raids") and (before := _before(m, facts)):
        more = before // WAR_TAKES if key == "wars" else 0  # the first week's Raid Weekend ends after it
        if before > FIRST_WEEK or value + more >= need:
            unfair = "partly"
    if m.since and m.since > facts.season.start + FIRST_WEEK:
        unfair = "late"
    return Finding(key, State.UNKNOWN if unfair else State.BROKEN, value, need, unfair or broken)


def _rate(rules: Rules, m: Member, facts: Facts) -> Finding:
    on = rules.get("war_rate_on", ATTACKS_ON[0])
    buckets = {"same": ("even",), "higher": ("even", "up"), "all": ("even", "up", "down")}[on]
    counts = [w.hits.buckets[b] for w in m.wars.values() for b in buckets]
    attacks, triples = sum(n for n, _ in counts), sum(t for _, t in counts)
    need, value = rules["war_rate"], (triples, attacks)
    if attacks and 100 * triples >= need * attacks:
        return Finding("war_rate", State.MET, value, need)
    if facts.running & {"season", "wars", "cwl"}:
        return Finding("war_rate", State.OPEN, value, need)
    if attacks < ENOUGH_ATTACKS:
        return Finding("war_rate", State.UNKNOWN, value, need, "attacks")
    return Finding("war_rate", State.BROKEN, value, need)


def _days_away(m: Member, facts: Facts) -> int:
    """Since their last sign of life, or since the bot began to look."""
    return max(0, (facts.now - max(m.last_seen or facts.followed, facts.followed)).days)


def _finding(key: str, rules: Rules, m: Member, facts: Facts) -> Finding | None:
    """How somebody stands with a rule about what they do; None when it isn't one for them."""
    match key:
        case "war_rate":
            return _rate(rules, m, facts)
        case "war_missed":
            return _missed(key, rules, [x for w in m.wars.values() for x in w.missed])
        case "cwl_missed":
            return _missed(key, rules, [x for w in m.wars.values() for x in w.cwl_missed])
        case "war_loot":
            return _limit(key, rules, sum(len(w.loot) for w in m.wars.values()))
        case "cwl_repeats":
            return _limit(key, rules, sum(len(w.repeats) for w in m.wars.values()))
        case "districts":
            return _limit(key, rules, m.districts, unseen=m.districts_unsure)
        case "away":
            return _limit(key, rules, _days_away(m, facts))
        case "strikes":
            return _limit(key, rules, m.strikes)
        case "cwl_wars":
            if m.first_cwl_after is None:
                return None
            ready = m.first_cwl_after >= rules[key]
            return Finding(key, State.MET if ready else State.OPEN, m.first_cwl_after, rules[key])
    return _minimum(key, rules, m, facts)


def judge(rules: Rules, m: Member, facts: Facts) -> list[Finding]:
    """How a member stands with each of the clan's rules, in the order of the forms, and a ban last. The ones
    about accounts are among them only if members have to keep to them: see :func:`below_joining`."""
    found: list[Finding | None] = []
    for key, rule in RULES.items():
        if key not in rules or rule.kind is Kind.DETAIL or (facts.over and key in TODAY):
            continue
        if rule.kind is not Kind.ACCOUNT:
            found.append(_finding(key, rules, m, facts))
        elif key in rules.get("keep", ()):
            found.append(_account(key, rules, m))
    if rules and m.banned and not facts.over:
        found.append(Finding("ban", State.BROKEN))
    return [x for x in found if x is not None]
