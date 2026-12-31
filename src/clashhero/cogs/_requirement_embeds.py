"""What a clan's requirements look like in Discord: its report, and what the bot tells the leaders."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import discord
from discord.utils import escape_markdown

from clashhero.cogs._base import section_embeds
from clashhero.cogs._log_embeds import CONTINUED, Section, clan_author, player_ref, same_names, th_icon
from clashhero.cogs._requirement_text import (
    NAMES,
    RATE_ON,
    amount,
    cant_tell,
    days_counted,
    first_up,
    league_text,
    more_about,
    needed,
    reason,
    too_many,
)
from clashhero.cogs._war_embeds import plural
from clashhero.db import Database
from clashhero.repos.requirement_facts import Facts, Member
from clashhero.repos.requirement_report import People, Person, Report
from clashhero.repos.requirement_rules import ATTACKS_ON, JOINING, RULES, Kind, Rules
from clashhero.repos.requirements import Skip
from clashhero.repos.war_facts import Missed
from clashhero.services.collector import minutes_ago
from clashhero.utils.fmt import and_list, chunk_blocks, name_and_tag, shown_name, ts
from clashhero.utils.ranked import tier_number
from clashhero.utils.seasons import WEEK, raid_weekend, season_label
from clashhero.utils.style import GOLD, ICONS, SEP, list_embeds

HALFWAY = timedelta(days=14)  # into a season, from when on it's worth saying who isn't there yet
NAMES_IN_A_LINE = 300  # characters: a long list of names then goes on in the next field between two of them
CWL_ROUNDS = 7
RAID_WEEKENDS = 4  # in a season
ABOUT = {
    "wars": ("wars", "war_missed", "war_rate", "war_loot"),
    "raids": ("raids", "districts"),
    "games": ("games",),
    "cwl": ("cwl_missed", "cwl_repeats", "war_rate"),
}
IN_WARS = {  # where WarFacts have what somebody did
    "war_missed": "missed",
    "cwl_missed": "cwl_missed",
    "war_loot": "loot",
    "cwl_repeats": "repeats",
}
MANY = 15  # whom something can't be told of: beyond that they're only counted
STILL_ON = {
    "wars": "wars that began in it",
    "raids": "its last raids",
    "games": "its Clan Games",
    "cwl": "its CWL wars",
}


@dataclass(frozen=True)
class Clan:
    tag: str
    name: str | None
    badge_url: str | None = None


async def clan_of(db: Database, tag: str) -> Clan:
    row = await db.get_clan_row(tag)
    return Clan(tag, row["name"], row["badge_url"]) if row else Clan(tag, None)


def name_of(m: Member) -> str:
    return escape_markdown(shown_name(m.name, m.tag))


def where_now(m: Member, clan_tag: str) -> str:
    """For somebody who isn't in the clan at the moment."""
    if m.clan_tag == clan_tag:
        return ""
    if not m.clan_name:
        return "not in the clan now"
    return f"in **{escape_markdown(shown_name(m.clan_name, m.clan_tag))}** now"


def _league_now(p: Person) -> str:
    """For somebody whose league is named: the game may show a lower one by now."""
    for x in p.findings:
        if x.rule == "league" and (now := tier_number(p.member.league)) is not None:
            if now < tier_number(x.value):
                return f"in {league_text(p.member.league)} now: the best of four weeks counts"
    return ""


def _whose_wars(p: Person, clan_tag: str) -> list[str]:
    """What of it was for another clan, and what else they missed that doesn't count against them."""
    here = elsewhere = left = left_there = 0
    for rule in (IN_WARS[x.rule] for x in p.findings if x.rule in IN_WARS):
        for clan, w in p.member.wars.items():
            for x in getattr(w, rule):
                n, gone, seen = (x.attacks, x.left, x.seen) if isinstance(x, Missed) else (1, False, True)
                ours = clan == clan_tag
                here += n * (seen and not gone and ours)
                elsewhere += n * (seen and not gone and not ours)
                left += n * (seen and gone and ours)
                left_there += n * (seen and gone and not ours)
    return [
        f"{elsewhere if here else 'all'} of these for this server's other clans" if elsewhere else "",
        f"{left} more in wars that ended after they left" if left else "",
        f"{left_there} more for another clan, after they left it" if left_there else "",
    ]


def _came(words: str, at: datetime, read_before: datetime | None) -> str:
    """When somebody came: if the bot was off then, at some time since its read before."""
    if read_before is None or minutes_ago(read_before, at):
        return f"{words} {ts(at)}"
    return f"{words} between {ts(read_before, 'f')} and {ts(at, 'f')}"


def person_lines(
    p: Person, clan_tag: str, *, arrival: bool = False, limit: bool = True, rostered: bool = False
) -> str:
    """A member and what they're named for. ``arrival``: also when they joined, and from where, and since
    when they're back. ``limit``: as in ``reason``. ``rostered``: also that the clan counts on them for
    CWL."""
    m, notes = p.member, []
    if arrival and m.new:
        notes.append(_came("joined", m.joined, m.read_before))
        if m.came_from:
            notes.append(f"came from **{escape_markdown(shown_name(m.came_from, 'another clan'))}**")
    if arrival and m.last_join not in (None, m.joined):
        notes.append(_came("joined again", m.last_join, m.read_before))
    if rostered:
        notes.append("on this clan's CWL roster")
    notes += [_league_now(p), *_whose_wars(p, clan_tag), where_now(m, clan_tag)]
    head = " ".join(filter(None, (th_icon(m.town_hall), f"**{player_ref(m.name, m.tag)}**")))
    lines = [SEP.join([head, *(reason(x, limit=limit) for x in p.findings)])]
    if any(notes):
        lines.append(f"-# {SEP.join(filter(None, notes))}")
    return "\n".join(lines)


def names_lines(names: Iterable[str]) -> list[str]:
    """Names in a row, in lines short enough for a field to end between two of them."""
    rows = chunk_blocks(list(names), NAMES_IN_A_LINE, ", ")
    return [", ".join(row) + ("," if n < len(rows) else "") for n, row in enumerate(rows, 1)]


def _twins(report: Report) -> set[str]:
    """Whose name another member of the clan has, too."""
    return same_names((m.name, m.tag) for m in report.facts.members)


def _listed(m: Member, twins: Collection[str]) -> str:
    """A name in a list without links: nobody can press it to see which one of two it is."""
    return name_and_tag(m.name, m.tag) if m.tag in twins else name_of(m)


def with_amounts(
    people: Sequence[Person], twins: Collection[str] = (), clan_tag: str | None = None
) -> list[str]:
    """As in "Alice **0**, Bob **2** (opted out now)": for one rule each. ``clan_tag``: also say who isn't in
    that clan now."""
    found = []
    for p in people:
        [x], m = p.findings, p.member
        at = "" if x.value is None else f" {amount(x)}"
        about = "" if days_counted(x, m) else more_about(x, m)  # the days are said once: _by_days
        more = ", ".join(filter(None, (about, where_now(m, clan_tag) if clan_tag else "")))
        found.append(f"{_listed(m, twins)}{at}{f' ({more})' if more else ''}")
    return names_lines(found)


def _by_days(people: Sequence[Person]) -> dict[str, list[Person]]:
    """Those whose numbers are from the whole season first, under "". For the others it's said once how much
    of it they're from: beside each of forty names nobody would read it."""
    found: dict[str, list[Person]] = {"": []}
    for p in people:
        found.setdefault(days_counted(*p.findings, p.member), []).append(p)
    return {days: some for days, some in found.items() if some}


def _below(report: Report, people: Sequence[Person]) -> list[str]:
    """Who hasn't reached something."""
    lines, twins = [], _twins(report)
    for days, some in _by_days(people).items():
        first, *others = with_amounts(some, twins, report.facts.clan_tag)
        lines += [f"{first_up(days)}: {first}" if days else first, *others]
    return lines


def _small(title: str, lines: Sequence[str]) -> list[str]:
    """Names in small print."""
    first, *others = lines
    return [f"-# {title}: {first}", *(f"-# {line}" for line in others)]


# ------------------------------------------------------------------ the report


def _what(rules: Rules, rule: str) -> str:
    """What there is to reach, and which wars, attacks or weekends count for it."""
    name = first_up(NAMES[rule])
    if rule == "wars":
        return f"{name} they attacked in"
    if rule == "war_rate" and (on := rules.get("war_rate_on", ATTACKS_ON[0])) != "all":
        return f"{name} {RATE_ON[on]}"
    if rule == "raids" and rules.get("raid_attacks", 1) > 1:
        return f"{name} with {rules['raid_attacks']} attacks or more"
    return name


def _asks(report: Report, rule: str) -> str:
    """The title of a list of those who are below a minimum."""
    rules, games = report.setup.rules, report.facts.games
    need, few = rules[rule], f"fewer than {rules[rule]:,}"
    if rule == "war_rate":
        return f"{_what(rules, rule)}: below {need}%"
    if rule == "games" and games:
        return f"Clan Games in {games.start:%B}: {'no' if need == 1 else few} points"
    return f"{_what(rules, rule)}: {'none' if need == 1 else few}"


def _so_far(report: Report) -> list[str]:
    """How many are there already, for each thing that there's still time for."""
    lines, facts = [], report.facts
    for rule, need in report.setup.rules.items():
        there, still = report.met.get(rule, 0), len(report.open.get(rule, ()))
        if rule == "games" and facts.games is None and not facts.over:
            lines.append("No Clan Games begin in this season")
        elif rule == "games" and facts.games and facts.games.start > facts.now:
            lines.append(f"Clan Games begin {ts(facts.games.start)}")
        elif still:
            at = f"at {need}% or more" if rule == "war_rate" else f"reached {need:,}"
            of = plural(there + still, "member")
            lines.append(f"{_what(report.setup.rules, rule)}: **{there}** of {of} {at}")
    return lines


def _cant_tell(report: Report) -> list[str]:
    """What the bot can't know, by rule and reason: whom it concerns, or everybody."""
    rules, facts, lines = report.setup.rules, report.facts, []
    cwl, n = "cwl_missed" in rules or "cwl_repeats" in rules, facts.wars.rounds
    if cwl and facts.over and "cwl" not in facts.running and n < CWL_ROUNDS:
        seen = f"{f'only {n} of {CWL_ROUNDS}' if n else 'no'} rounds {'is' if n == 1 else 'are'} on record"
        lines.append(f"CWL: {seen if facts.cwl else 'none began in this season'}")
    for (rule, why), people in report.unknown.items():
        # When nobody can be judged by a rule, it takes one line without names: or one for each reason.
        nobody = RULES[rule].kind in (Kind.MINIMUM, Kind.RATE) and not report.judged_by(rule)
        reasons = {w for r, w in report.unknown if r == rule and w != "late"}
        if why == "late" and (report.minimums.get(rule) or (nobody and len(reasons) == 1)):
            continue  # said beside those who are below it, or the other reason is true of them, too
        text = cant_tell(rule, why, rules[rule])
        if why == "picked":
            fought = facts.wars
            text += f" (the clan's {plural(len(fought.starts), 'war')} had {fought.places:,} places)"
        if len(people) == report.judged > 1 or (nobody and len(reasons) < 2):
            lines.append(f"{text}: everybody")
        elif nobody or why == "attacks" or len(people) > MANY:
            lines.append(f"{text}: {plural(len(people), 'member')}")
        else:
            for days, some in _by_days(people).items():
                text = f"{first_up(NAMES[rule])}: {days}" if days else text
                first, *others = with_amounts(some, _twins(report))
                lines += [f"{text}: {first}", *others]
    if "games" in rules and facts.over and facts.games is None:
        lines.append("Clan Games: none began in this season")
    if "districts" in rules and facts.unwatched:
        if len(facts.unwatched) == RAID_WEEKENDS:
            lines.append("Unfinished districts: not known for this season")
        else:
            days = and_list([f"{d:%b} {d.day}" for d in facts.unwatched])
            weekends = "Raid Weekend" if len(facts.unwatched) == 1 else "Raid Weekends"
            lines.append(f"Unfinished districts: not known for the {weekends} of {days}")
    return lines


def _excused(report: Report) -> list[str]:
    def what(skip: Skip) -> str:
        if skip.what == "join":
            return "from the rules to join"
        return "from all rules this season" if skip.until else "from all rules"

    twins = _twins(report)
    return names_lines(f"{_listed(m, twins)} ({what(skip)})" for m, skip in report.excused)


def _about(report: Report, what: str) -> bool:
    """Whether any rule of the clan is about it."""
    return any(rule in report.setup.rules for rule in ABOUT[what])


def season_line(facts: Facts) -> str:
    day = "" if facts.over else f"{SEP}day {(facts.now - facts.season.start).days + 1} of 28"
    return f"Season {season_label(facts.season)}{day}"


def still_on(report: Report) -> list[str]:
    """What the rules are about and isn't over yet, though the season is."""
    facts = report.facts
    return [name for x, name in STILL_ON.items() if facts.over and x in facts.running and _about(report, x)]


def _counted_since(facts: Facts) -> list[str]:
    """For a clan that the bot hasn't followed all the season."""
    day = ts(facts.followed, "D")
    if facts.unseen:
        return [f"ClashHero only began to follow this clan on {day}, after this season."]
    return [f"Counted since {day}: ClashHero didn't follow this clan before."] if facts.late else []


def _top(report: Report) -> list[str]:
    facts, changed = report.facts, report.setup.updated_at
    lines = [season_line(facts)]
    if still := still_on(report):
        lines.append(f"{ICONS['time']} Not final yet: {and_list(still)} are still on.")
    lines += _counted_since(facts)
    if facts.over and changed and changed > facts.season.end:
        lines.append(f"By the rules as they are now. The setup was last changed on {ts(changed, 'D')}.")
    if not facts.members:
        lines.append("ClashHero hasn't read this clan's members yet.")
    elif not (report.broken or report.hushed or facts.unseen):
        # While it runs, most of them don't meet the minimums yet.
        good = "Nobody broke a rule" if facts.over else "Nobody stands out"
        lines.append(f"{good}, as far as ClashHero can tell.")
    return lines


def _needed(people: People) -> list[str]:
    """What an account has to be like, of what somebody of them lacks: once for all of them."""
    lacks = {x.rule: x.need for p in people for x in p.findings}
    asked = ", ".join(needed(rule, lacks[rule]) for rule in JOINING if rule in lacks)
    return [f"-# Needed: {asked}"] if asked else []


def _new(report: Report) -> list[Section]:
    lines = _needed(report.new)
    lines += [person_lines(p, report.facts.clan_tag, arrival=True, limit=False) for p in report.new]
    if report.elders:
        twins = _twins(report)
        names = names_lines(_listed(p.member, twins) for p in report.elders)
        lines += _small("Already Elder or higher", names)
    return [(_counted("New, below the rules to join", report.new), lines)]


def _older(report: Report) -> Section:
    """Whoever joined before that mattered, or before there were rules. Only new members stand out for it."""
    people, found, twins = report.older, [], _twins(report)
    for p in people:
        lacks = ", ".join(reason(x, limit=False) for x in p.findings)
        found.append(f"{_listed(p.member, twins)} ({lacks})")
    title = _counted("Below the rules to join, but here for longer", people)
    return title, [*_needed(people), *names_lines(found)]


def _limits(report: Report) -> list[Section]:
    """Where the limits are is said once for all of them."""
    reached = {x.rule: x.need for p in report.limits for x in p.findings if x.rule != "ban"}
    lines = [person_lines(p, report.facts.clan_tag, limit=False) for p in report.limits]
    if reached:
        limits = ", ".join(too_many(rule, reached[rule]) for rule in RULES if rule in reached)
        lines.insert(0, f"-# Too many: {limits}")
    return [(_counted(_reached(report.limits), report.limits), lines)]


def _reached(people: Sequence[Person]) -> str:
    """A ban stands among the limits, and is none."""
    banned = any(x.rule == "ban" for p in people for x in p.findings)
    return "Reached a limit, or banned" if banned else "Reached a limit"


def _minimums(report: Report) -> list[Section]:
    """Who is below them when there's no time left, and beside them who came too late to tell."""
    sections = []
    for rule, few in report.minimums.items():
        lines = _below(report, few)
        if late := report.unknown.get((rule, "late")):
            lines += _small("Too new to tell", with_amounts(late, _twins(report)))
        sections.append((_counted(_asks(report, rule), few), lines))
    return sections


def _counted(title: str, people: Sequence[Person]) -> str:
    return f"{title} ({len(people)})" if people else title


def report_embeds(report: Report, clan: Clan, *, notes: Sequence[str] = ()) -> list[discord.Embed]:
    """A clan's report; of ``requirement_report.public`` for everybody. ``notes``: lines above everything
    else, like a warning that the numbers are old."""
    facts = report.facts
    limits, new = _limits(report), _new(report)
    keep = _needed(report.below) + [person_lines(p, facts.clan_tag, limit=False) for p in report.below]
    below = (_counted("Below the rules for every member", report.below), keep)
    if facts.over:
        sections = [*limits, *_minimums(report), below, *new, ("Still open", _so_far(report))]
    else:
        cwl = [person_lines(p, facts.clan_tag) for p in report.cwl]
        not_ready = (_counted("Not ready for CWL yet", report.cwl), cwl)
        # Clan Games can be over weeks before the season they began in.
        sections = [*new, below, *limits, *_minimums(report), not_ready]
        if facts.now - facts.season.start >= HALFWAY:
            sections.append(("So far this season", _so_far(report)))
    sections += [_older(report), ("Can't tell", _cant_tell(report)), ("Excused", _excused(report))]
    embeds = section_embeds(
        "Requirements",
        [(name, lines) for name, lines in sections if lines],
        color=GOLD,
        description="\n".join([*notes, *_top(report)]),
        empty="",
        continued=CONTINUED,
    )
    return _by(clan, embeds)


def _by(clan: Clan, embeds: list[discord.Embed]) -> list[discord.Embed]:
    """With the clan on each of them: a long list goes on in the next message."""
    for e in embeds:
        clan_author(e, shown_name(clan.name, clan.tag), clan.tag, clan.badge_url)
    return embeds


def not_there_yet(report: Report) -> dict[str, People]:
    """Who hasn't reached what there's still time for, by rule, whoever has the least first. Nobody is
    behind in Clan Games or Raid Weekends before the first ones have begun."""
    facts = report.facts
    first = {"raids": raid_weekend(facts.season.start + WEEK), "games": facts.games}
    ahead = {rule for rule, window in first.items() if window and window.start > facts.now}
    return {rule: who for rule, who in report.open.items() if rule not in ahead}


def not_there_embeds(report: Report) -> list[discord.Embed]:
    """Who hasn't reached what there's still time for, by rule, whoever has the least first."""
    sections = []
    for rule, who in not_there_yet(report).items():
        some = [p for p in who if p.findings[0].value != (0, 0)]
        none = [p for p in who if p.findings[0].value == (0, 0)]  # of a rate: they aren't below it
        lines = _below(report, some)
        if none:
            twins = _twins(report)
            lines += _small("No attacks that count yet", names_lines(_listed(p.member, twins) for p in none))
        sections.append((_counted(_asks(report, rule), some), lines))
    return section_embeds(
        "Who's not there yet",
        sections,
        color=GOLD,
        description="\n".join(_counted_since(report.facts)),
        empty="Nobody has anything left to do right now.",  # Clan Games may begin later
        continued=CONTINUED,
    )


# ------------------------------------------------------------------ what the bot tells the leaders by itself


def arrivals_embeds(
    clan: Clan, people: Sequence[Person], rostered: Collection[str] = ()
) -> list[discord.Embed]:
    """Who joined and doesn't meet the rules to join, or is banned or at the limit of strikes. ``rostered``:
    the tags of those on the clan's CWL roster."""
    title = f"New {'member' if len(people) == 1 else 'members'} below the rules to join"
    if any(x.rule not in JOINING for p in people for x in p.findings):
        title = "Check who joined"  # not all of them are new, or below those rules
    lines = [person_lines(p, clan.tag, arrival=True, rostered=p.member.tag in rostered) for p in people]
    return _told(title, clan, lines)


def limits_embeds(clan: Clan, people: Sequence[Person]) -> list[discord.Embed]:
    return _told(_reached(people), clan, [person_lines(p, clan.tag) for p in people])


def _told(title: str, clan: Clan, lines: Sequence[str]) -> list[discord.Embed]:
    return _by(clan, list_embeds(title, lines, color=GOLD))
