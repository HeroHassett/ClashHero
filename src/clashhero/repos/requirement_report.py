"""Who a clan's report names, and for what."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from clashhero.db import Database
from clashhero.repos import requirements as repo
from clashhero.repos.requirement_facts import Facts, Member, load
from clashhero.repos.requirement_rules import (
    JOINING,
    RULES,
    Finding,
    Kind,
    State,
    below_joining,
    for_everybody,
    judge,
)
from clashhero.repos.requirements import Setup, Skip
from clashhero.utils.seasons import Window

SECRET = ("strikes", "ban")  # only leaders see these


@dataclass(frozen=True)
class Person:
    """A member, with what they're named for."""

    member: Member
    findings: tuple[Finding, ...]


People = tuple[Person, ...]


@dataclass(frozen=True)
class Report:
    setup: Setup
    facts: Facts
    judged: int = 0  # members the rules are for
    new: People = ()  # new members who don't meet the rules to join
    elders: People = ()  # of these, whoever is elder or higher: the leaders know them
    below: People = ()  # other members who don't keep to the rules that are for everybody
    older: People = ()  # whoever is here for longer and is below those for new members: they don't stand out
    limits: People = ()  # who reached one, whoever is furthest over it first
    minimums: Mapping[str, People] = field(
        default_factory=dict
    )  # rule -> who did too little, the least first
    open: Mapping[str, People] = field(default_factory=dict)  # rule -> who isn't there yet, the least first
    met: Mapping[str, int] = field(default_factory=dict)  # rule -> how many are
    cwl: People = ()  # not ready for their first one
    unknown: Mapping[tuple[str, str], People] = field(default_factory=dict)  # (rule, why) -> who
    excused: tuple[tuple[Member, Skip], ...] = ()  # whom some rules, or all, aren't for
    hushed: bool = False  # the public one: somebody stands out, but only leaders may know

    @property
    def broken(self) -> bool:
        """Whether anybody stands out."""
        few = any(self.minimums.values())
        return bool(self.new or self.elders or self.below or self.limits or self.cwl or few)

    def judged_by(self, rule: str) -> bool:
        """Whether there's anybody of whom it's known how they stand with something to reach."""
        return bool(self.met.get(rule) or self.minimums.get(rule) or self.open.get(rule))

    @property
    def named(self) -> set[tuple[str, str, str]]:
        """Who is named where and for what, without the numbers: those change by the minute."""
        lists = {"new": self.new, "below": self.below, "limits": self.limits, "cwl": self.cwl}
        lists |= {f"few {key}": people for key, people in self.minimums.items()}
        return {
            (where, p.member.tag, x.rule)
            for where, people in lists.items()
            for p in people
            for x in p.findings
        }


def _how_much(x: Finding) -> float:
    """What somebody is at, as a part of what the rule asks for."""
    if x.rule == "ban":
        return float("inf")
    if not isinstance(x.value, (int, tuple)) or not x.need:  # an account that wasn't read
        return 0
    if isinstance(x.value, tuple):  # a rate: three-star attacks of all
        triples, attacks = x.value
        return 100 * triples / attacks / x.need if attacks else 0
    return x.value / x.need


def _sorted(people: Iterable[Person], *, most_first: bool = False) -> People:
    """By how far they are, and those who are as far by name (facts.members are)."""
    return tuple(sorted(people, key=lambda p: max(map(_how_much, p.findings)), reverse=most_first))


def _kind(rule: str) -> Kind:
    return RULES[rule].kind if rule in RULES else Kind.LIMIT  # a ban


def make(setup: Setup, skips: Mapping[str, Skip], facts: Facts) -> Report:
    """``skips``: :func:`requirements.skips` at the time the report is about."""
    rules, judged = setup.rules, 0
    only_new = set(JOINING).difference(for_everybody(rules))
    new, elders, below, older, limits, cwl, excused = [], [], [], [], [], [], []
    minimums, still_open, unknown = defaultdict(list), defaultdict(list), defaultdict(list)
    met: Counter[str] = Counter()
    for m in facts.members:
        skip = skips.get(m.tag)
        if skip and not skip.covers(m.joined):
            skip = None
        if skip and skip.what == "all":
            excused.append((m, skip))
            continue
        judged += 1
        found = judge(rules, m, facts)
        if m.new:  # they're held to all of the rules about accounts
            found = [*below_joining(rules, m), *(x for x in found if _kind(x.rule) is not Kind.ACCOUNT)]
        accounts = [x for x in found if _kind(x.rule) is Kind.ACCOUNT and x.state is not State.MET]
        lacks, asked = tuple(x for x in accounts if x.state is State.BROKEN), ()
        if not m.new and m.clan_tag == facts.clan_tag:  # still
            asked = tuple(x for x in below_joining(rules, m) if x.rule in only_new)
        others = tuple(x for x in asked if x.state is State.BROKEN)
        if (accounts or asked) and skip:  # below them, or the bot can't tell
            excused.append((m, skip))
        elif lacks:
            (below if not m.new else elders if m.elder else new).append(Person(m, lacks))
        if others and not skip:
            older.append(Person(m, others))
        reached = tuple(x for x in found if _kind(x.rule) is Kind.LIMIT and x.state is State.BROKEN)
        if reached:
            limits.append(Person(m, reached))
        for x in (*found, *asked):
            one, kind = Person(m, (x,)), _kind(x.rule)
            if x.state is State.UNKNOWN:
                if kind is not Kind.ACCOUNT or not skip:
                    unknown[x.rule, x.why].append(one)
            elif kind is Kind.READY:
                cwl += [one] if x.state is State.OPEN else []
            elif kind in (Kind.MINIMUM, Kind.RATE):
                if x.state is State.MET:
                    met[x.rule] += 1
                else:
                    (minimums if x.state is State.BROKEN else still_open)[x.rule].append(one)
    order = {rule: n for n, rule in enumerate(RULES)}
    return Report(
        setup,
        facts,
        judged,
        tuple(new),
        tuple(elders),
        tuple(below),
        tuple(older),
        _sorted(limits, most_first=True),
        {rule: _sorted(minimums[rule]) for rule in sorted(minimums, key=order.get)},
        {rule: _sorted(still_open[rule]) for rule in sorted(still_open, key=order.get)},
        dict(met),
        tuple(cwl),
        {key: _sorted(unknown[key]) for key in sorted(unknown, key=lambda key: (order[key[0]], key[1]))},
        tuple(excused),
    )


async def read(db: Database, client: Any, setup: Setup, season: Window, now: datetime) -> Report:
    """A clan's report about a season as things are now. ``client``: coc.py's, for the game's data."""
    asked = min(now, season.end - timedelta(seconds=1))  # whoever was left out for a season still is in it
    skips = await repo.skips(db, setup.guild_id, setup.clan_tag, asked)
    return make(setup, skips, await load(db, client, setup.guild_id, setup.clan_tag, season, now))


def public(report: Report) -> Report:
    """What everybody may read: no strikes or bans, no doubts, and nobody who is excused, or whom the rules
    to join aren't held against."""
    limits = []
    for p in report.limits:
        if shown := tuple(x for x in p.findings if x.rule not in SECRET):
            limits.append(Person(p.member, shown))
    secret = {"elders": (), "older": (), "unknown": {}, "excused": ()}
    rest = replace(report, limits=_sorted(limits, most_first=True), **secret)
    return replace(rest, hushed=report.broken and not rest.broken)
