"""Reading what leaders type into a push event's form: prizes, players and days.

A misread line pays the wrong person. So a line counts only when there is exactly one way to read all of
it; any other line comes back as a sentence that says what to write instead.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from clashhero.repos.push_rules import Bracket, Part, Prize
from clashhero.utils.tags import is_valid_tag, normalize_tag, player_links_to_tags

MAX_DAYS = 28  # a season's daily resets
CLAN_PLACES = 50  # a clan has no more members
SINGLE_RANKS = 10  # "100 $25" is meant for the top 100: nobody gives a prize for being exactly 100th
QUOTED = 60  # characters of a line quoted in a problem


@dataclass(frozen=True)
class PrizesRead:
    """The prizes understood, in the order typed, and one sentence for each line that wasn't."""

    brackets: tuple[Bracket, ...]
    problems: tuple[str, ...]


@dataclass(frozen=True)
class PlayersRead:
    """The players understood, in the order typed, and one sentence for each line with a problem."""

    players: tuple[tuple[str, str | None], ...]  # (tag, name), the name None for someone not in the clan
    problems: tuple[str, ...]
    repeated: tuple[str, ...]  # tags listed more than once (they count once)


def _quote(*texts: str) -> str:
    """``"Alice" or "Bob"``, short enough for a post: long texts are clipped, and after five it says how
    many more. Not escaped for Markdown: the caller does that."""
    named = [f'"{t if len(t) <= QUOTED else t[: QUOTED - 1] + "…"}"' for t in texts[:5]]
    return " or ".join([*named, f"{len(texts) - 5} more"] if len(texts) > 5 else named)


# ------------------------------------------------------------------ prizes

# Places: a bare number (5, 1000, 1,000 or 1 000), or one that can't be anything else (1st, #1, place 1).
_N = r"(?<!\d)(?:[1-9]\d{0,2}(?:[., ]\d{3})+|0|[1-9]\d*)(?!\d)"
_MARKED = rf"(?:{_N}(?:st|nd|rd|th)(?:[ -](?:place|prize|rank)s?\b)?|(?:#|\b(?:place|rank)s? #?){_N})"
_ANY = rf"(?:{_MARKED}|{_N})"
_TO = r"(?:\.? ?- ?| to )"
_TOP = rf"\btop ?{_ANY}(?:{_TO}{_ANY})?"
_PLACE = rf"(?:{_TOP}|{_ANY}(?:{_TO}{_ANY})?)"
_CLEAR_PLACE = rf"(?:{_TOP}|{_MARKED}{_TO}{_ANY}|{_N}{_TO}{_MARKED}|{_MARKED})"

_CURRENCY = r"(?:US\$|[$€£]|USD|EUR|GBP)"
_SAME_CURRENCY = {"EUR": "€", "GBP": "£"}  # "$" may be another country's dollar, so it isn't USD
# A mark before exactly three digits groups thousands; before one or two it's the decimal mark.
_GROUPED = r"[1-9]\d{0,2}(?:(?:,\d{3})+(?:\.\d{1,2})?|(?:\.\d{3})+(?:,\d{1,2})?|(?: \d{3})+(?:[.,]\d{1,2})?)"
_AMOUNT = rf"(?<!\d)(?:{_GROUPED}|(?:0|[1-9]\d*)(?:[.,]\d{{1,2}})?)(?!\d)"
# In "5 $10" the sign belongs to the 10.
_MONEY = rf"(?:{_CURRENCY} ?{_AMOUNT}|{_AMOUNT} ?{_CURRENCY}(?!\d))"
_EACH = re.compile(r" (?:(?:(?:for|to) )?each|per (?:player|person))$", re.I)
# The digits after the mark may be another number, as they don't start with 0: "1 500", "100,200".
_TWO_NUMBERS = re.compile(r"\d [1-9]|\d{3}[.,][1-9]\d\d")

# A comma or dot that may be part of a number. Not the one in "$50,2nd $40": there the 2 is a place.
_IN_NUMBER = r"(?<=\d)[.,](?=\d)(?!\d\d?(?:st|nd|rd|th))"
# What can stand between a place and its prize. Between two numbers a comma may also be part of one, like in
# "5-10,50 €", or of a list of places: "1, 2 500 €". Nothing at all can stand after "1st", but not after a
# bare number: "50$1".
_BETWEEN = re.compile(
    rf"(?P<doubtful>{_IN_NUMBER}|(?<=\d), (?=\d))|\.?\)? ?(?::-?|[=-]) ?|\.?\) ?|[.,] ?| (?:for (?:the )?)?"
    r"|(?<=[a-z])(?=[$€£])",
    re.I,
)
_STARTS_WITH_PLACE = re.compile(rf"{_PLACE}(?:{_BETWEEN.pattern})", re.I)
# Where a line goes on: with a place that's clear, unlike the number in "1: Gold Pass, 500 gems", or with an
# amount when it started with one.
_NEXT_PLACE = re.compile(rf" ?(?:;|(?!{_IN_NUMBER}),) ?(?={_CLEAR_PLACE})", re.I)
_NEXT_AMOUNT = re.compile(rf" ?(?:;|(?!{_IN_NUMBER}),) ?(?={_MONEY})", re.I)

_SHARED = r"\b(?:total|altogether|combined|split|shared?|divided|between|among)\b"
# Not the "$" of another currency, like "R$", but the one in "1k$" and "6x$10".
_HAS_CURRENCY = r"[€£]|(?:(?<![a-z])|(?<=\d[kx])|(?<=\d [kx]))(?:(?:US)?\$|(?:USD|EUR|GBP)(?![a-z]))"
# What a prize that isn't money can't be, or have in it: money that wouldn't be added up, a prize for all
# together, another place, or the next prize of a list.
_NOT_A_THING = re.compile(
    rf"^[\d.,]+ ?k$|{_HAS_CURRENCY}|\b(?:euros?|dollars?|pounds?|bucks|quid)\b|{_SHARED}"
    rf"|{_CLEAR_PLACE}|[:;=]|(?<!\d),|,(?!\d)|(?:^| )\d+ ?[-.)] ",
    re.I,
)

# Emoji that say something; all others only decorate. The first ones do too where the line says it itself.
_PLACE_EMOJI = {"🥇": "1st", "🥈": "2nd", "🥉": "3rd", "🔝": "top"}
_CHARACTER_EMOJI = {"🔟": "1\u20e30\u20e3", "➕": "+", "➖": "-", "−": "-", "➡": "→", "✖": "x", "♾": "∞"}
_CHARACTER_EMOJI |= dict.fromkeys("‼⁉ℹ◻◼◽◾⤴⤵", " ")  # emoji to people, but no symbols (So) to Unicode
_EMOJI_OR_NOT = "\ufe0e\ufe0f"  # how the sign before it is drawn
_SKIN_TONES = "🏻🏼🏽🏾🏿"
_CUSTOM_EMOJI = re.compile(r"<a?:\w+:\d+>")
# U+20E3 makes an emoji of the digit before it. Such digits are a number by themselves, like the 3 in
# "1️⃣-3️⃣50 $" and in "10 $3️⃣".
_KEYCAPS_EDGE = re.compile(r"(?<=[\w$€£])(?=\d\u20e3)|\u20e3(?=[\d$€£](?!\u20e3))")
# After a number a mark may be more than Markdown: "3 * $50" may be three prizes. And only "> " starts a
# quote: ">10: $5" is for everyone after the 10th.
_MARKDOWN = re.compile(r"((?<=\d)(?:[*_~`]+(?=\d)|\*(?=[$€£])|\s+\*\s+(?=[\d$€£])))|[*_`]+|>(?=[>\s]|$)")
# These only decorate, but not between two numbers: "1 ~ 3" is a range to some.
_RANGE_SIGNS = re.compile(r"((?<=[\dthd])\s*(?:~+|→)\s*(?=#?\d))|[~→]", re.I)
_BULLET = re.compile(r"^(?:[-•·‣»]+ ?|#+ )+")


class _Unclear(ValueError):
    """A line can't be read, or not in only one way; says what to write instead."""


class _Reading(NamedTuple):
    places: tuple[int, int] | None  # None when they don't count up from 1st
    prize: Prize
    doubtful: bool  # it may as well mean something else


def read_prizes(text: str, *, ranks: bool) -> PrizesRead:
    """The prizes in ``text``, one per line, for places in the clan or (``ranks``) global ranks. A line
    counts whole or not at all: cut at its commas, "1st, $50 2nd, $40" would pay the wrong players."""
    kept: list[tuple[str, Bracket]] = []  # each prize, with how it was typed
    problems: list[str] = []
    for line in filter(None, map(_clean, text.splitlines())):
        # A line starts with its first place or with its first prize, and goes on in the same order.
        prize_first = bool(re.match(_MONEY, line, re.I))
        new: list[tuple[str, Bracket]] = []
        try:
            for piece in (_NEXT_AMOUNT if prize_first else _NEXT_PLACE).split(line):
                bracket = _read_piece(piece, prize_first, ranks)
                _check_apart(piece, bracket, kept + new)
                new.append((piece, bracket))
        except _Unclear as e:
            problems.append(str(e))
        else:
            kept += new
    return PrizesRead(tuple(bracket for _, bracket in kept), tuple(problems))


def _clean(line: str) -> str:
    """The line without what only decorates it (Markdown, bullets, emoji), and with one kind of dash."""
    line = "".join(map(_plain, _CUSTOM_EMOJI.sub(" ", line)))
    line = _KEYCAPS_EDGE.sub(" ", line).replace("\u20e3", "")
    line = re.sub(rf"(?:[^,;]|{_IN_NUMBER})+", _spell_out_places, line, flags=re.I)
    line = re.sub("([-=])+>?", r"\1", line)
    for marks in (_MARKDOWN, _RANGE_SIGNS):
        line = marks.sub(lambda m: m[1] or " ", line)  # a space, or "1st*50" would become "1st50"
    line = _BULLET.sub("", " ".join(line.split())).rstrip(" .,;!")
    # "1 → 500 $" is no range, but "$10,5 → 10th" may be one, and so may "1→50 $".
    return re.sub(r"(?<!\d)→|→(?!\d)", "-" if re.match(_MONEY, line, re.I) else "=", line)


def _spell_out_places(part: re.Match[str]) -> str:
    """One part of a line with its medals as places, unless they only decorate it: "🥇 1st $50"."""
    text = part[0]
    for emoji, place in _PLACE_EMOJI.items():
        number = r"[\W_]*\d" if place == "top" else ""  # "🔝 10: top role" doesn't say it
        said = re.search(rf"(?<![^\W_]){place}(?![a-z]){number}|#{place[0]}(?!\d)", text, re.I)
        text = text.replace(emoji, " " if said else f" {place} ")
    return text


def _plain(c: str) -> str:
    kind = unicodedata.category(c)
    if c in _PLACE_EMOJI:
        return c  # until the rest of the line is plain
    if c in _CHARACTER_EMOJI:
        return _CHARACTER_EMOJI[c]
    if kind == "Cf" or c in _EMOJI_OR_NOT + _SKIN_TONES:  # Cf: invisible
        return ""
    if unicodedata.decomposition(c).startswith(("<wide>", "<font>")):  # "５" and "𝟱" are a 5
        return unicodedata.normalize("NFKC", c)
    return {"Pd": "-", "So": " "}.get(kind, c)


def _read_piece(piece: str, prize_first: bool, ranks: bool) -> Bracket:
    """One place, or range of places, and its prize."""
    line = _quote(piece)
    readings = _readings(piece, prize_first)
    # Nobody means the places 2 to 1, or 1 to 1: "1 - 1,500 $" has only one reading that makes sense.
    sensible = [r for r in readings if r.places]
    if readings and not sensible:
        raise _Unclear(
            f"The places in {line} don't count up from 1st. Write the better place first, like "
            '"5th-10th $10".'
        )
    if len(sensible) != 1 or sensible[0].doubtful:
        raise _Unclear(_why(piece, prize_first, ranks=ranks, two_ways=bool(sensible)))
    (first, last), prize, _ = sensible[0]
    if last > CLAN_PLACES and not ranks:
        raise _Unclear(
            f"{line} goes past {CLAN_PLACES}th place, but a clan has {CLAN_PLACES} members at most. "
            "Global ranks go in the second box."
        )
    if first == last > SINGLE_RANKS and ranks:
        raise _Unclear(f'{line} is only for the player ranked exactly {last:,}. Did you mean "Top {last:,}"?')
    if any(part.unit and not part.cents for part in prize):
        raise _Unclear(
            f'The prize in {line} is zero. Write an amount, like "1st $50", or leave the line out.'
        )
    return Bracket(first, last, prize)


def _readings(piece: str, prize_first: bool) -> list[_Reading]:
    """Every way to cut a piece into places and a prize, to be sure that only one of them works: "1 - 50 $"
    starts like the places 1 to 50, but only the 1st place leaves a prize."""
    text = _EACH.sub("", piece)
    found = []
    for cut in _BETWEEN.finditer(text):
        place, prize = text[: cut.start()], text[cut.end() :]
        if prize_first:
            place, prize = prize, place + ")" * (")" in cut[0])  # "Nitro (1 month): 1st"
        if re.fullmatch(_PLACE, place, re.I) and (parts := _prize(prize, colon=":" in cut[0])):
            places = _places(place)
            doubtful = (
                bool(cut["doubtful"])
                # The first three, or only the 3rd: "Top 3rd".
                or (places != (1, 1) and bool(re.fullmatch(rf"top ?(?!#){_MARKED}", place, re.I)))
                # A bare number isn't always a place: "50$ 1" could be 50 dollars for the 1st or 1 for the
                # 50th, "10 $5 each" 5 dollars for ten players, and "3 for $50" three prizes.
                or (prize_first and not re.fullmatch(_CLEAR_PLACE, place, re.I))
                or (place.isdigit() and (text != piece or "for" in cut[0].lower()))
                or _may_be_two_numbers(place, places, cut[0], prize)
            )
            found.append(_Reading(places, parts, doubtful))
    return found


def _may_be_two_numbers(place: str, places: tuple[int, int] | None, between: str, prize: str) -> bool:
    """Whether one of the numbers may be two. "1 500 $" is the 1st place and $500 to some, and what stood
    between two numbers is gone by now: "1st 🏆 5 100 $"."""
    amounts = re.findall(_MONEY, prize, re.I)
    if any(map(_TWO_NUMBERS.search, [place, *amounts])):
        return True
    first, last = places or (0, 0)
    if last == first + 1:  # "Top 2: $50,40" may be an amount for each, the higher one first
        pairs = [re.fullmatch(r"\D*(\d+),([1-9]\d?)\D*", amount) for amount in amounts]
        return any(int(pair[1]) >= int(pair[2]) for pair in pairs if pair)
    # After a medal the place may be there again: "🥇 1.50 $", "🥇1.500 $".
    again = re.match(rf"{first}(?:\.[1-9]|,[1-9]\d?(?!\d))", prize)
    return first == last and not between.strip() and bool(again)


def _places(text: str) -> tuple[int, int] | None:
    """The first and last place of "1st", "5th-10th" or "Top 100"; None when they don't count up from 1st."""
    typed = [int(re.sub(r"\D", "", n)) for n in re.findall(_N, text)]
    if typed[0] < 1 or typed != sorted(set(typed)):
        return None
    top = len(typed) == 1 and text[:3].lower() == "top"
    return 1 if top else typed[0], typed[-1]


def _prize(text: str, colon: bool) -> Prize | None:
    """The parts of a prize, or None when one of them can't be read. Only after a colon can a part be a
    thing: in "1-3 Gold Pass" the 3 could count places or passes."""
    parts = tuple(_part(p.strip(), colon) for p in _EACH.sub("", text).split("+"))
    return parts if all(parts) else None


def _part(text: str, colon: bool) -> Part | None:
    if re.fullmatch(_MONEY, text, re.I):
        unit = re.search(_CURRENCY, text, re.I)[0].upper()
        number = re.sub(rf"{_CURRENCY}|[., ](?=\d{{3}})", "", text, flags=re.I)  # "$1,000.50" → "1000.50"
        whole, _, decimals = number.strip().replace(",", ".").partition(".")
        return Part(_SAME_CURRENCY.get(unit, unit), int(whole) * 100 + int(decimals.ljust(2, "0")))
    if colon and _says_something(text) and not _NOT_A_THING.search(text):
        return Part(text=text)
    return None


def _says_something(text: str) -> bool:
    """Whether there's more than numbers in it: a word, or a currency's sign."""
    return any(c.isalpha() or unicodedata.category(c) == "Sc" for c in text)


def _check_apart(piece: str, bracket: Bracket, earlier: Sequence[tuple[str, Bracket]]) -> None:
    """Each place has one prize. A range inside another is fine: there the innermost counts."""
    for typed, other in earlier:
        a, b = sorted([(other.first, other.last), (bracket.first, bracket.last)])
        if a == b:
            raise _Unclear(
                f"{_quote(typed)} and {_quote(piece)} are for the same place{'s' * (a[0] < a[1])}. Write "
                'them as one, like "1st: $50 + Gold Pass", or leave one out.'
            )
        if a[0] < b[0] <= a[1] < b[1]:
            raise _Unclear(
                f"{_quote(typed)} and {_quote(piece)} overlap. Write ranges that don't share a place, like "
                '"5th-10th $10" and "11th-20th $5".'
            )


def _why(piece: str, prize_first: bool, *, ranks: bool, two_ways: bool) -> str:
    """What's wrong with a piece that can't be read or has more than one reading, and what to write."""
    line = _quote(piece)
    places = re.findall(_CLEAR_PLACE, piece, re.I)
    rest = _EACH.sub("", re.sub(_CLEAR_PLACE, " ", piece, flags=re.I))
    if re.search(_SHARED, piece, re.I):
        return (
            f'{line} doesn\'t say what each player gets. Write the prize of one player, like "5th-10th $10".'
        )
    if len(places) > 1 or len(re.findall(_MONEY, rest, re.I)) > 1:
        return (
            f"{line} has more than one place or prize. Write each place with its own prize, like "
            '"1st $50, 2nd $40", or a range where each player gets the same, like "5th-10th $10".'
        )
    if not _says_something(rest):
        if ranks:
            return f'{line} has no amount with a currency. Write one after each rank, like "Top 100 $25".'
        return (
            f'{line} has no amount with a currency. Write one after each place, like "1st $50", or after a '
            'range, like "5th-10th $10".'
        )
    if not (places if prize_first else _STARTS_WITH_PLACE.match(piece)):
        if ranks:
            return (
                f'Can\'t find a rank and its prize in {line}. Write the rank first, like "Top 100 $25" or '
                '"Top 10: Gold Pass", or leave the line out.'
            )
        return (
            f'Can\'t find a place and its prize in {line}. Write the place first, like "1st $50", '
            '"5th-10th $10" or "1st: Gold Pass", or leave the line out.'
        )
    if two_ways:
        return (
            f"{line} can be read in two ways. Write the place, a colon and the amount without spaces, like "
            '"1st: $1000", "5th-10th: $10.50" or "Top 10: $5".'
        )
    if ":" in piece or re.search(_HAS_CURRENCY, rest, re.I):
        return (
            f'Can\'t read the prize in {line}. Write only the amount, like "1st $1,000" or "1st 10.50 EUR"; '
            "the rest can go in the note. More than money needs a colon and a plus, like "
            '"1st: $50 + Gold Pass".'
        )
    return (
        f'Can\'t read the prize in {line}. Money needs $, €, £, USD, EUR or GBP, like "1st $50" or "1st 50 '
        'EUR". Any other prize needs a colon, like "1st: Gold Pass".'
    )


# ------------------------------------------------------------------ players and days

_TAG = re.compile(r"[#＃]([^\W_]{3,})")  # "#1" is too short for a tag: a list number, or part of a name
# What may stand before a name in a list. "5 -Neo-" could be "5 -" and "Neo-" or "5" and "-Neo-", so each
# is tried on its own.
_LIST_MARKS = tuple(map(re.compile, (r"^[-–—•·*▪●◦‣>]+ ?", r"^#?\d{1,3} ", r"^#?\d{1,3} ?[.):-] ?")))


def read_players(text: str, members: Mapping[str, str]) -> PlayersRead:
    """The players listed in ``text``, one per line: tags (the rest of their line is ignored, unless it
    names someone else between commas), the game's links to players, or the exact names of ``members``
    (tag → name). A bare word is never taken for a tag: "Lucy" has only letters a tag can have."""
    called: dict[str, list[str]] = {}
    for tag, name in members.items():
        called.setdefault(_fold(name), []).append(tag)
    players: dict[str, str | None] = {}
    repeated: dict[str, None] = {}  # keeps the order, unlike a set
    problems = []
    text = player_links_to_tags(text)
    for line in filter(_fold, map(str.strip, text.splitlines())):  # without those that look empty
        tags, problem = (_read_tags if _TAG.search(line) else _read_names)(line, called)
        if problem:
            problems.append(problem)
        for tag in tags:
            if tag in players:
                repeated[tag] = None
            players[tag] = members.get(tag)
    return PlayersRead(tuple(players.items()), tuple(problems), tuple(repeated))


def _read_tags(line: str, called: Mapping[str, list[str]]) -> tuple[list[str], str | None]:
    """The tags on a line, and what's wrong with the ones that can't be a tag, or with a member's name
    among them that would be left out."""
    typed = [f"#{t}" for t in _TAG.findall(line)]
    wrong = [t for t in typed if not is_valid_tag(t)]
    tags = [normalize_tag(t) for t in typed if t not in wrong]
    if wrong:
        return tags, (
            f"A tag has only the characters 0289PYLQGRJCUV, so {_quote(*wrong)} can't be one. "
            "Copy it from the player's profile in the game."
        )
    for name in [part.strip() for part in line.split(",") if not _TAG.search(part)]:
        members = _members_called(name, called)
        if members and not set(members) & set(tags):
            return tags, (
                f"Only the tags in {_quote(line)} count, but {_quote(name)} is another member. Write their "
                "tag as well."
            )
    return tags, None


def _read_names(line: str, called: Mapping[str, list[str]]) -> tuple[list[str], str | None]:
    """The members named on a line, and what's wrong with the names that aren't one member's."""
    names = [line] if _members_called(line, called) else [n for n in map(str.strip, line.split(",")) if n]
    found = [(name, _members_called(name, called)) for name in names]
    tags = [match[0] for _, match in found if len(match) == 1]
    if unknown := [name for name, match in found if not match]:
        return tags, (
            f"Nobody in the clan is called {_quote(*unknown)}. Names can change, so write the tag, like "
            '"#2PP0JCCL".'
        )
    for name, match in found:
        if len(match) > 1:
            return tags, (
                f"{_quote(name)} can be {len(match)} players in the clan ({', '.join(match)}). "
                "Write the tag of the one you mean."
            )
    return tags, None


def _members_called(name: str, called: Mapping[str, list[str]]) -> list[str]:
    """The tags of the members ``name`` can mean: as typed, or without a bullet or list number before
    it (which can also be part of the name)."""
    forms = {name}
    for mark in _LIST_MARKS:
        forms |= {mark.sub("", form) for form in forms}
    return [tag for key in sorted({_fold(f) for f in forms} - {""}) for tag in called.get(key, ())]


def _fold(name: str) -> str:
    """The name without the differences nobody means: case, fullwidth or "font" letters, extra spaces, and
    what can't be seen."""
    seen = "".join(c for c in name if c not in _EMOJI_OR_NOT and unicodedata.category(c) != "Cf")
    return " ".join(unicodedata.normalize("NFKC", seen).casefold().split())


def players_text(members: Mapping[str, str]) -> str:
    """A "#TAG Name" line for each member, to start the form with: the tag is what counts, the name shows
    whose it is. A "#" or a comma in a name is left out, or it could be read as another player."""
    lines = (" ".join([tag, *re.sub("[#＃,]", " ", name).split()]) for tag, name in members.items())
    return "\n".join(lines)


def read_days(text: str) -> int | None:
    """The number of days typed ("14", or "14+ days"), or None unless it's a whole number from 0 to 28."""
    typed = re.fullmatch(r"(\d{1,2}) ?\+?(?: ?days?)?", text.strip(), re.I)
    return int(typed[1]) if typed and int(typed[1]) <= MAX_DAYS else None
