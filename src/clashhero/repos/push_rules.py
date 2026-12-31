"""The rules of a push event: who counts, who finished where and who wins what.

A push event gives prizes for the clan's best Legend I finishes of a season, by place in the clan
and by global rank. Everything here is pure (no database, no Discord): ``repos/push_events.py``
collects the facts, these functions decide, and ``cogs/_push_embeds.py`` shows the outcome.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import chain, pairwise
from typing import Literal

from clashhero.utils.seasons import Window

DAY = timedelta(days=1)
# Clans are read every minute or two, so a join seen this soon after a reset may have been before it.
GRACE = timedelta(minutes=3)
# A longer hole between two reads of the clan hides who came and went in it.
LONG_GAP = timedelta(minutes=3)
# How long after its season an event is still looked after. Its last CWL can start a month later and is
# checked up to 42 days after the season: the leaders have a week from then to act on it.
OPEN_AFTER = timedelta(days=50)

COUNT, SKIP = "count", "skip"  # a leaders' decision about a player
COUNTS, ASK, OUT = "counts", "ask", "out"  # what a player's status comes to
# How a player stands with one rule. Reachable: not yet, but the resets still to come are enough.
KEPT, REACHABLE, BROKEN, UNKNOWN = "kept", "reachable", "broken", "unknown"


@dataclass(frozen=True)
class Part:
    """One part of a prize: an amount of money (``unit`` and ``cents``) or a thing (``text``)."""

    unit: str = ""  # "$", "€", "£", "US$", "USD"; "" for a thing
    cents: int = 0
    text: str = ""  # a thing as typed, like "Gold Pass"; "" for money
    count: int = 1  # how many of the thing


Prize = tuple[Part, ...]


@dataclass(frozen=True)
class Bracket:
    """The prize for each of the places (or global ranks) ``first`` to ``last``."""

    first: int
    last: int
    prize: Prize


@dataclass(frozen=True)
class PushEvent:
    """A push event as stored (``id`` None: set up in the form but not saved yet)."""

    id: int | None
    guild_id: int
    clan_tag: str
    season: Window
    days_required: int  # daily resets a player must be in the clan for
    clan_prizes: tuple[Bracket, ...]
    rank_prizes: tuple[Bracket, ...]
    channel_id: int  # the standings and the winners; the leaders' channel when nothing is public
    leaders_channel_id: int
    clan_text: str = ""  # the prizes as typed, to fill the form with
    rank_text: str = ""
    note: str | None = None
    cwl_check: bool = True
    history_from: datetime | None = None  # when the bot began reading the clan
    message_id: int | None = None
    leaders_message_id: int | None = None
    winners_channel_id: int | None = None
    winners_message_id: int | None = None
    posted: str | None = None  # the winners as last posted (JSON)
    cwl_noted: bool | None = None  # their post warns of missed CWL attacks (None: not recorded)
    winners_changed_at: datetime | None = None  # when other winners last replaced those
    results_shown: str | None = None  # the winners in the leaders' post (JSON); None: not sent yet
    results_changed_at: datetime | None = None  # when a corrected ranking last changed those
    results_before: str | None = None  # the winners in the first results (JSON)
    cwl_sent: bool = False
    updated_at: datetime | None = None  # when a leader last edited it

    @property
    def open_until(self) -> datetime:
        return self.season.end + OPEN_AFTER

    @property
    def public(self) -> bool:
        """Whether the standings have a channel of their own. If not, they're in the leaders' channel,
        and a leader says where to post the winners."""
        return self.channel_id != self.leaders_channel_id


@dataclass(frozen=True)
class Move:
    """A player joining or leaving the clan, at the read that noticed it."""

    joined: bool
    at: datetime


@dataclass(frozen=True)
class Entrant:
    """A player in the event, with what's known about them."""

    tag: str
    name: str
    moves: tuple[Move, ...] = ()  # oldest first
    in_clan: bool = False  # on the clan's last member list
    rank: int | None = None  # in the ranking the standings use; None: not in it
    trophies: int | None = None
    legend_one: bool | None = None  # in Legend I when last read; None: never read
    decision: str | None = None  # COUNT, SKIP or None (the rules decide)
    reason: str | None = None  # for leaders only
    decided_by: int | None = None
    decided_at: datetime | None = None
    linked_to: int | None = None  # the Discord user the account is linked to
    link_verified: bool = False  # that user proved it's theirs
    linked_outside: bool = False  # it's linked to somebody who isn't in the server, so to nobody above


@dataclass(frozen=True)
class Facts:
    """Everything the rules need to know, as of one daily reset."""

    as_of: datetime | None  # None: no reset with standings yet
    official: bool  # the ranks are the game's final ranking of the season
    known_from: datetime  # the bot has read the clan from here ...
    known_until: datetime  # ... to here
    gaps: tuple[tuple[datetime, datetime], ...]  # holes between two reads in a row: (last, next)
    entrants: tuple[Entrant, ...]
    dropped: tuple[str, ...] = ()  # tags the bot ranked on the last day but the final ranking lacks
    others: tuple[Entrant, ...] = ()  # not in the event: in the clan now, or since the season ended


@dataclass(frozen=True)
class Line:
    """A ranked player in the standings."""

    entrant: Entrant
    status: str  # COUNTS, ASK or OUT
    why: str  # "", "decision", "days", "left", "unseen" or "days_unseen"
    days: int  # resets so far they were in the clan for
    unseen: int  # resets so far that can't be told
    left: int  # resets still to come
    place: int | None = None  # None: out, or passed over (``evaluate`` with ``undecided="skip"``)
    place_prize: Prize = ()
    rank_prize: Prize = ()

    @property
    def wins(self) -> bool:
        return bool(self.place_prize or self.rank_prize)


@dataclass(frozen=True)
class Standings:
    lines: tuple[Line, ...]  # everyone in the ranking, best finish first
    unranked: tuple[Entrant, ...]  # everyone else

    @property
    def running(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if x.place is not None)

    @property
    def winners(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if x.wins)

    @property
    def undecided(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if x.status == ASK)

    @property
    def out(self) -> tuple[Line, ...]:
        return tuple(x for x in self.lines if x.status == OUT)


# ------------------------------------------------------------------ attendance


def resets(season: Window) -> list[datetime]:
    """The season's daily resets (05:00 UTC): the first a day after it starts, the last its end."""
    return [season.start + DAY * n for n in range(1, (season.end - season.start) // DAY + 1)]


def last_join(season: Window, days_required: int) -> datetime | None:
    """The last reset someone can join before and still be there for ``days_required`` of them; None
    when no days are required."""
    return resets(season)[-days_required] if days_required else None


def present(
    reset: datetime,
    moves: Sequence[Move],
    in_clan: bool,
    *,
    known_from: datetime,
    known_until: datetime,
    gaps: Iterable[tuple[datetime, datetime]],
) -> bool | None:
    """Whether a player was in the clan at ``reset``, or None when the bot can't tell. ``moves``:
    their joins and leaves, oldest first; ``in_clan``: whether the last member list has them."""
    if not known_from <= reset <= known_until:
        return None
    before = [m for m in moves if m.at <= reset]
    after = [m for m in moves if m.at > reset]
    if before:
        was_in = before[-1].joined
    elif after:
        was_in = not after[0].joined  # whoever leaves later was there
    else:
        was_in = in_clan
    # In a gap nobody saw who came and went: only someone there before it who didn't move in it is sure.
    for start, end in gaps:
        if start < reset <= end:
            return True if was_in and not any(start < m.at <= end for m in moves) else None
    if was_in:
        return True
    return bool(after) and after[0].joined and after[0].at <= reset + GRACE


def maybe_there(
    reset: datetime,
    moves: Sequence[Move],
    in_clan: bool,
    *,
    known_from: datetime,
    known_until: datetime,
    gaps: Sequence[tuple[datetime, datetime]],
) -> bool:
    """Whether a list of who was in the clan at ``reset`` should name a player: if they were, or if the bot
    can't tell. But not if they were first seen coming after the gap that hides the reset: they weren't
    there on either side of it, and in a few weeks that's everyone who ever visited."""
    first = next((m for m in moves if m.at > reset), None)
    if known_from <= reset and first is not None and first.joined and first.at > reset + GRACE:
        if any(start < reset <= end < first.at for start, end in gaps):
            return False
    known = {"known_from": known_from, "known_until": known_until, "gaps": gaps}
    return present(reset, moves, in_clan, **known) is not False


# ------------------------------------------------------------------ standings


def attendance(event: PushEvent, facts: Facts, entrant: Entrant) -> dict[datetime, bool | None]:
    """Whether a player was in the clan (None: can't be told) at each reset up to ``facts.as_of``."""
    return {
        reset: present(
            reset,
            entrant.moves,
            entrant.in_clan,
            known_from=facts.known_from,
            known_until=facts.known_until,
            gaps=facts.gaps,
        )
        for reset in resets(event.season)
        if reset <= facts.as_of
    }


def rule_states(event: PushEvent, seen: Sequence[bool | None]) -> tuple[str, str]:
    """How a player stands with the event's two rules about the clan: enough daily resets there, and the
    last one so far. ``seen``: whether they were there at each reset so far (``attendance``)."""
    days, unseen, left = seen.count(True), seen.count(None), len(resets(event.season)) - len(seen)
    if days >= event.days_required:
        enough = KEPT
    elif days + left >= event.days_required:
        enough = REACHABLE
    elif days + unseen + left >= event.days_required:
        enough = UNKNOWN
    else:
        enough = BROKEN
    return enough, {True: KEPT, False: BROKEN, None: UNKNOWN}[seen[-1]]


def status_of(event: PushEvent, facts: Facts, entrant: Entrant) -> tuple[str, str, int, int, int]:
    """(status, why, days, unseen, left) as in a :class:`Line`, as of ``facts.as_of`` (there has to be
    one). The order of the checks matters: leaders are only asked about someone who may qualify."""
    seen = list(attendance(event, facts, entrant).values())
    enough, there = rule_states(event, seen)
    if entrant.decision == COUNT:
        status, why = COUNTS, "decision"
    elif entrant.decision == SKIP:
        status, why = OUT, "decision"
    elif enough == BROKEN:
        status, why = OUT, "days"
    elif there == BROKEN:
        status, why = OUT, "left"
    elif there == UNKNOWN:
        status, why = ASK, "unseen"
    elif enough == UNKNOWN:
        status, why = ASK, "days_unseen"
    else:
        status, why = COUNTS, ""
    return status, why, seen.count(True), seen.count(None), len(resets(event.season)) - len(seen)


def evaluate(event: PushEvent, facts: Facts, undecided: Literal["keep", "skip"] = "keep") -> Standings:
    """Everyone in the ranking, best finish first, with the place and prizes they'd have now. Players
    who are out have neither, so everyone below them moves up. Players the leaders must decide about
    keep theirs, or go without too with ``undecided="skip"`` (their status stays ``ASK``)."""
    if facts.as_of is None:
        return Standings((), facts.entrants)

    def finish(e: Entrant) -> tuple:
        # The game's ranking has broken its ties. In the bot's, most equal trophies share a rank, and
        # correcting a player's trophies later re-ranks only them: there the trophies decide.
        return (0 if facts.official else -(e.trophies or 0), e.rank, e.name.casefold(), e.tag)

    lines, place = [], 0
    for e in sorted((e for e in facts.entrants if e.rank is not None), key=finish):
        line = Line(e, *status_of(event, facts, e))
        if line.status == COUNTS or (line.status == ASK and undecided == "keep"):
            place += 1
            line = replace(
                line,
                place=place,
                place_prize=prize_for(event.clan_prizes, place),
                rank_prize=prize_for(event.rank_prizes, e.rank),
            )
        lines.append(line)
    return Standings(tuple(lines), tuple(e for e in facts.entrants if e.rank is None))


def if_counted(event: PushEvent, facts: Facts, entrant: Entrant) -> Line | None:
    """The place and the prizes a player would have if they counted, whatever the rules or the leaders say.
    None: they have no rank."""
    entrants = [replace(e, decision=COUNT) if e.tag == entrant.tag else e for e in facts.entrants]
    lines = evaluate(event, replace(facts, entrants=tuple(entrants))).lines
    return next((x for x in lines if x.entrant.tag == entrant.tag), None)


def outside(event: PushEvent, facts: Facts) -> Standings:
    """The clan's players who aren't in the event, judged as if all of them were: leaders may have
    forgotten them. While the season runs that's everyone in the clan and in Legend I (the last ranking
    still has those who dropped out of it on a Monday), after it everyone who was, or may have been, there
    at its last reset."""
    running = facts.known_until < event.season.end  # the member list is from before the season's end
    known = {"known_from": facts.known_from, "known_until": facts.known_until, "gaps": facts.gaps}

    def counts(e: Entrant) -> bool:
        if running:
            return e.legend_one is not False
        return facts.as_of is not None and maybe_there(facts.as_of, e.moves, e.in_clan, **known)

    others = tuple(filter(counts, facts.others))
    everyone = evaluate(event, replace(facts, entrants=(*facts.entrants, *others)))
    tags = {e.tag for e in others}
    lines = tuple(x for x in everyone.lines if x.entrant.tag in tags)
    unranked = (e for e in everyone.unranked if e.tag in tags and e.legend_one and running)
    return Standings(lines, tuple(unranked))


def next_in_line(event: PushEvent, others: Standings) -> list[Entrant]:
    """Who of the ``outside`` players would win a prize only without those ahead of them there: leaders
    may have left those out on purpose."""
    return [
        x.entrant
        for ahead, x in enumerate(others.running)
        if not x.wins and prize_for(event.clan_prizes, x.place - ahead)
    ]


def undecided_matter(event: PushEvent, facts: Facts) -> bool:
    """Whether who gets which prizes depends on the players the leaders must still decide about."""
    keep, skip = (
        {x.entrant.tag: (x.place_prize, x.rank_prize) for x in evaluate(event, facts, way).winners}
        for way in ("keep", "skip")
    )
    return keep != skip


def blocked(event: PushEvent, facts: Facts, now: datetime) -> str | None:
    """Why the winners can't be posted yet: "season" (it isn't over), "ranking" (no final standings:
    the game's ranking isn't in, or the clan wasn't read since the season's last reset) or "undecided"
    (leaders must decide first). None: they can."""
    if now < event.season.end:
        return "season"
    if not facts.official or facts.as_of != event.season.end:
        return "ranking"
    return "undecided" if undecided_matter(event, facts) else None


def finished(event: PushEvent, facts: Facts, now: datetime) -> bool:
    """Whether the final standings are in, though leaders may still have to decide about someone."""
    return blocked(event, facts, now) in (None, "undecided")


# ------------------------------------------------------------------ prizes


def prize_for(brackets: Iterable[Bracket], n: int) -> Prize:
    """The prize for place (or global rank) ``n``: the innermost range that holds it, so with
    "Top 10 $10" and "1st $50" the winner gets $50. Nothing outside the ranges."""
    holding = [b for b in brackets if b.first <= n <= b.last]
    return min(holding, key=lambda b: b.last - b.first).prize if holding else ()


def resolved(brackets: Sequence[Bracket]) -> tuple[Bracket, ...]:
    """The same prizes as ranges that don't overlap, in order ("Top 10 $10" and "1st $50" become
    1 $50 and 2–10 $10), so a list of prizes shows what each place really gets."""
    cuts = sorted({n for b in brackets for n in (b.first, b.last + 1)})
    ranges = (Bracket(start, end - 1, prize_for(brackets, start)) for start, end in pairwise(cuts))
    return tuple(b for b in ranges if b.prize)


def upside_down(brackets: Sequence[Bracket]) -> tuple[Bracket, Bracket] | None:
    """The first two ranges of which the worse gets more money, if any: often a typo, or an amount that
    was read differently than meant. Only prizes that are nothing but money of one currency compare."""
    for better, worse in pairwise(resolved(brackets)):
        if len(better.prize) == len(worse.prize) == 1:
            less, more = better.prize[0], worse.prize[0]
            if more.unit and more.unit == less.unit and more.cents > less.cents:
                return better, worse
    return None


def add_up(*prizes: Prize) -> Prize:
    """The prizes as one, its parts in the order first seen: money of the same unit is added (never
    converted), and the same thing twice becomes one part that counts it."""
    total: dict[tuple[str, str], Part] = {}
    for part in chain.from_iterable(prizes):
        key = (part.unit, part.text)
        if key not in total:
            total[key] = part
        elif part.unit:
            total[key] = replace(part, cents=total[key].cents + part.cents)
        else:
            total[key] = replace(part, count=total[key].count + part.count)
    return tuple(total.values())


def prize_text(prize: Prize) -> str:
    """How a prize reads: "$1,250 + 2 × Gold Pass", or "–" for none. Things read as typed."""
    return " + ".join(map(_part_text, prize)) or "–"


def _part_text(part: Part) -> str:
    if not part.unit:
        return f"{part.count} × {part.text}" if part.count > 1 else part.text
    whole, cents = divmod(part.cents, 100)
    amount = f"{whole:,}.{cents:02d}" if cents else f"{whole:,}"
    return f"{amount} {part.unit}" if part.unit.isalpha() else f"{part.unit}{amount}"
