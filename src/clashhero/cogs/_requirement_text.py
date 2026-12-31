"""A clan's requirements in words: the rules themselves, and how somebody stands with them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from clashhero.cogs._war_embeds import plural
from clashhero.repos.requirement_facts import Member
from clashhero.repos.requirement_rules import (
    ATTACKS_ON,
    ENOUGH_ATTACKS,
    GROUPS,
    JOINING,
    RULES,
    Finding,
    Kind,
    Rules,
    State,
)
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import and_list
from clashhero.utils.ranked import current_name

NAMES = {  # as they stand in a sentence; the ones that are counted have a word for one of them, too
    "town_hall": "Town Hall",
    "league": "ranked league",
    "heroes": "rushed hero levels",
    "keep": "rules for every member",
    "wars": "wars",
    "war_missed": "missed war attacks",
    "war_rate": "three-star rate",
    "war_rate_on": "attacks that count for the rate",
    "war_loot": "loot hits",
    "cwl_missed": "missed CWL attacks",
    "cwl_repeats": "repeated bases in CWL",
    "cwl_wars": "wars before a first CWL",
    "games": "Clan Games points",
    "raids": "Raid Weekends",
    "raid_attacks": "attacks that make a Raid Weekend count",
    "districts": "unfinished districts",
    "wins": "multiplayer attacks won",
    "donations": "donations",
    "points": "activity points",
    "away": "days without activity",
    "strikes": "strikes",
    "ban": "ban",
}
ONE = {
    "heroes": "rushed hero level",
    "wars": "war",
    "war_missed": "missed war attack",
    "war_loot": "loot hit",
    "cwl_missed": "missed CWL attack",
    "cwl_repeats": "repeated base in CWL",
    "cwl_wars": "war before a first CWL",
    "games": "Clan Games point",
    "raids": "Raid Weekend",
    "districts": "unfinished district",
    "wins": "multiplayer attack won",
    "donations": "donation",
    "points": "activity point",
    "away": "day without activity",
    "strikes": "strike",
}
RATE_ON = {
    "same": "on the same Town Hall",
    "higher": "on the same or a higher Town Hall",
    "all": "all attacks",
}


def first_up(text: str) -> str:
    return text[:1].upper() + text[1:]


def league_text(league: str) -> str:
    return " ".join(filter(None, (EMOJIS.league(league), f"**{current_name(league)}**")))


def counted(rule: str, n: int) -> str:
    """As in "**5** missed war attacks"."""
    return f"**{n:,}** {ONE[rule] if n == 1 else NAMES[rule]}"


# ------------------------------------------------------------------ the rules


def rule_text(rules: Rules, rule: str) -> str:
    """A rule on the setup page, with what belongs to it."""
    need, kind = rules[rule], RULES[rule].kind
    if rule == "town_hall":
        return f"Town Hall **{need}** or higher"
    if rule == "league":
        return f"{league_text(need)} or higher"
    if rule == "heroes":
        return f"At most {counted(rule, need)}" if need else "No rushed hero levels"
    if rule == "war_rate":
        return f"Three-star rate of **{need}%** or more ({RATE_ON[rules.get('war_rate_on', ATTACKS_ON[0])]})"
    if rule == "games":
        return f"**{need:,}** {'point' if need == 1 else 'points'} in each Clan Games"
    if kind is Kind.LIMIT:
        return f"{counted(rule, need)} {'is' if need == 1 else 'are'} too many"
    if kind is Kind.READY:
        return counted(rule, need)
    text = f"{counted(rule, need)} each season"
    if rule == "raids" and rules.get("raid_attacks", 1) > 1:
        text += f", with **{rules['raid_attacks']}** attacks or more{' in each' if need > 1 else ''}"
    return text


def keep_text(rules: Rules) -> str:
    """Which of a clan's rules about accounts are for every member, not only for new ones."""
    there = [rule for rule in JOINING if rule in rules]
    keep = [rule for rule in there if rule in rules.get("keep", ())]
    if not keep:
        return "Only for new members."
    if len(keep) == len(there):
        return "For every member, not only for new ones."
    return f"For every member: {and_list([NAMES[rule] for rule in keep])}. The rest: only for new ones."


def value_text(rule: str, value: Any) -> str:
    """A rule's value alone. Without the rule it isn't "none": that would be a limit of 0."""
    if value is None:
        without = {"raid_attacks": "1", "war_rate_on": RATE_ON[ATTACKS_ON[0]], "keep": "none"}
        return without.get(rule, "no rule")
    if rule == "keep":
        return and_list([NAMES[key] for key in JOINING if key in value])
    if rule == "war_rate_on":
        return RATE_ON[value]
    if rule == "league":
        return current_name(value)
    return f"{value:,}{'%' if rule == 'war_rate' else ''}"


def change_text(rule: str, old: Any, new: Any) -> str:
    """As in "missed war attacks **4** → **5**"."""
    return f"{NAMES[rule]} **{value_text(rule, old)}** → **{value_text(rule, new)}**"


# ------------------------------------------------------------------ how somebody stands with them


def amount(x: Finding) -> str:
    """What somebody is at, without saying what it is."""
    if x.value is None:
        return "not known yet"
    if isinstance(x.value, tuple):
        triples, attacks = x.value
        if not attacks:
            return "no attacks that count"
        return f"**{100 * triples // attacks}%** ({triples} of {attacks})"  # 66.7% is below a rule of 67%
    return league_text(x.value) if isinstance(x.value, str) else f"**{x.value:,}**"


def too_many(rule: str, need: int) -> str:
    """As in "4 missed war attacks": where a limit is."""
    return f"{need:,} {ONE[rule] if need == 1 else NAMES[rule]}"


def needed(rule: str, need: Any) -> str:
    """As in "Town Hall **17**": what an account has to be like."""
    if rule == "town_hall":
        return f"Town Hall **{need}**"
    if rule == "league":
        return league_text(need)
    return f"at most {counted(rule, need)}" if need else f"no {NAMES[rule]}"


def reason(x: Finding, *, limit: bool = True) -> str:
    """Why somebody is named for a rule they don't meet. ``limit``: also what it asks for; a list can say
    that once for everybody."""
    if x.rule == "ban":
        return "banned from this server's clans"
    if x.rule == "town_hall":
        return f"Town Hall **{x.value}**{f', needs **{x.need}**' if limit else ''}"
    if x.rule == "league":
        return f"{amount(x)}{f', needs {league_text(x.need)}' if limit else ''}"
    if x.rule == "heroes":
        most = f"at most {x.need}" if x.need else "none allowed"
        return f"{counted(x.rule, x.value)}{f', {most}' if limit else ''}"
    if x.rule == "war_rate":
        return f"three-star rate {amount(x)}, needs {x.need}%"
    if RULES[x.rule].kind is not Kind.LIMIT:
        return f"{amount(x)} of {too_many(x.rule, x.need)}"
    if x.rule == "away":
        text = f"not seen for **{x.value}** {'day' if x.value == 1 else 'days'}"
    else:
        text = counted(x.rule, x.value)
    return f"{text} ({_limit(x)})" if limit else text


def _limit(x: Finding) -> str:
    return f"{x.need:,} {'is' if x.need == 1 else 'are'} too many"


def standing(x: Finding) -> str:
    """How a member stands with a rule, whichever way it is."""
    if x.rule == "ban":
        return first_up(reason(x))
    name = first_up(NAMES[x.rule])
    if x.value is None:
        return f"{name}: {amount(x)}"
    if x.rule == "war_rate":
        return f"{name}: {amount(x)}, needs {x.need}%"
    if x.rule in ("town_hall", "league"):
        asked = f"({league_text(x.need) if x.rule == 'league' else x.need} or higher)"
    elif x.rule == "heroes":
        asked = f"(at most {x.need})" if x.need else "(none allowed)"
    elif RULES[x.rule].kind is Kind.LIMIT:
        asked = f"({_limit(x)})"
    else:
        asked = f"({x.need:,} or more)" if x.state is State.MET else f"of {x.need:,}"
    return f"{name}: {amount(x)} {asked}"


def more_about(x: Finding, m: Member) -> str:
    """What else leaders should know about somebody who did too little, in a few words."""
    lineups = sum(w.wars for w in m.wars.values())
    if x.why == "idle" or (x.why == "picked" and lineups != x.value):
        return f"in {plural(lineups, 'lineup')}"
    if x.why == "opted":
        return "opted out now"  # nobody knows what it was during the season
    return days_counted(x, m)


def days_counted(x: Finding, m: Member) -> str:
    """How much of the season somebody's number is from, if that isn't all of it."""
    running, part = x.state is State.OPEN, 1
    if x.rule == "wins" and m.wins_most is None:
        part = m.wins_counted
    elif x.rule in ("donations", "points") and not running:
        part = m.counted
    if part == 1 or x.state is State.MET or x.why == "late":
        return ""
    if not (days := int(part * 28)):
        return "only counted for less than a day"
    return f"only counted for {plural(days, 'day') if running else f'{days} of 28 days'}"


PAST_WEEKS = "past weeks not known yet"  # the best league of four weeks counts


def cant_tell(rule: str, why: str, need: Any) -> str:
    """Why a rule can't be held against some members."""
    whole = "from the first day to the last" if rule == "games" else "for the whole season"
    text = {
        "unread": "not known yet",
        "weeks": PAST_WEEKS,
        "late": "joined after the season's first week",
        "partly": f"not counted {whole}",
        "few": f"ClashHero saw {'none' if need == 1 else f'fewer than {need}'} they could be in",
        "picked": "never picked for one" if need == 1 else f"picked for fewer than {need}",
        "left": "too many only with wars that ended after they left",
        "unseen": "may be more than ClashHero saw",
        "attacks": f"fewer than {ENOUGH_ATTACKS} attacks that count",
    }[why]
    return f"{first_up(NAMES[rule])}: {text}"


def rules_by_group(rules: Rules) -> Mapping[str, list[str]]:
    """The lines of the setup page, by the form they're set in."""
    lines = {}
    for key, group in GROUPS.items():
        found = [rule_text(rules, r) for r in group.rules if r in rules and RULES[r].kind is not Kind.DETAIL]
        if found and key == "accounts":
            found.append(f"-# {keep_text(rules)}")
        if found:
            lines[key] = found
    return lines
