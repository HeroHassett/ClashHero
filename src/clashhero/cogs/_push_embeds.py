"""The posts of a push event: the standings, the leaders' results, the winners and the preview.

Everything comes in as arguments (what's known and what the rules make of it: repos/push_rules.py),
so a post changes only when something it shows does. Leaders' reasons and Discord accounts are only
in the leaders' posts, never in the standings or the winners.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import discord

from clashhero.cogs._base import section_embeds
from clashhero.cogs._log_embeds import CONTINUED, clan_author
from clashhero.cogs._roster_views import clip_items, clip_lines, md_name, names_text
from clashhero.cogs._war_embeds import NAME_WIDTH, SMALL_PHONE_WIDTH, ordinal, plural, rank_table
from clashhero.repos.push_events import SETTLE, CwlRecord, OtherAccount, cwl_check_at, cwl_months
from clashhero.repos.push_rules import (
    ASK,
    COUNT,
    COUNTS,
    DAY,
    OUT,
    Bracket,
    Entrant,
    Facts,
    Line,
    Prize,
    PushEvent,
    Standings,
    add_up,
    attendance,
    blocked,
    finished,
    last_join,
    next_in_line,
    outside,
    prize_text,
    resets,
    resolved,
    undecided_matter,
    upside_down,
)
from clashhero.services.collector import FINISH_SETTLED
from clashhero.utils.fmt import (
    and_list,
    cell_text,
    chunk_lines,
    clip,
    display_width,
    plain_text,
    player_link,
    ts,
)
from clashhero.utils.seasons import season_label
from clashhero.utils.style import ICONS, MAX_MESSAGE_CHARS, SEP, embed_pages

DESCRIPTION = 4096  # Discord's limit for an embed's description
MESSAGE = 2000  # and for a message's own text
# In the table, a prize takes up to 10 columns (they're listed in full below it) and leaves a name 9.
PRIZE_WIDTH, NAME_LEAST = 10, 9
COMMAS = re.compile(r"(?<=\d),(?=\d{3})")  # those within an amount
OUT_CHARS = 850  # for the names of who isn't counted, all reasons together
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
UNREAD_AFTER = timedelta(hours=1)  # the clan is read every minute or two: longer means trouble
CHANGED = "Changed since the winners were posted"
CORRECTED = "Changed since the first results"
NAMED = 3  # who would win but isn't in the event: more are only counted at the top
FULL_LISTS = "The full lists are in `/pushevent results`."
SHARING = "**Post full results here** shows them to everyone in this channel, without the leaders' reasons."
HELLO = "Congratulations to the winners, and thank you to everyone who pushed!"
NOBODY = "Nobody who qualifies finished on a prize."

# A CWL month, what's known of it per tag, the winners' other accounts per tag, and each clan they
# played for with how many of its wars the bot saw, and how many there were.
CwlMonth = tuple[
    str, Mapping[str, CwlRecord], Mapping[str, Sequence[OtherAccount]], Sequence[tuple[str, int, int]]
]


@dataclass(frozen=True)
class Clan:
    """The clan a post is about."""

    tag: str
    name: str | None
    badge_url: str | None = None


# ------------------------------------------------------------------ pieces


def _post(title: str, event: PushEvent, clan: Clan, color: discord.Color) -> discord.Embed:
    e = discord.Embed(title=f"{title}{SEP}{season_label(event.season)}", color=color)
    return clan_author(e, clan.name, clan.tag, clan.badge_url)


Naming = Callable[[Entrant | OtherAccount], str]  # _linked, or _name where the links take too much room


def _name(e: Entrant | OtherAccount) -> str:
    return f"**{md_name(e.name)}**"


def _linked(e: Entrant | OtherAccount) -> str:
    """The name, opening the player's profile in the game."""
    return f"**[{md_name(e.name)}]({player_link(e.tag)})**"


def _names(entrants: Iterable[Entrant], limit: int = 450) -> str:
    return names_text([e.name for e in entrants], limit)


def _prize(prize: Prize) -> str:
    return plain_text(prize_text(prize))


def won(line: Line) -> Prize:
    """Everything the player wins: the prize for their place and the one for their rank."""
    return add_up(line.place_prize, line.rank_prize)


def _month(cwl_month: str) -> str:
    return f"{datetime.strptime(cwl_month, '%Y-%m'):%B}"


def skipped(event: PushEvent) -> str:
    """``skipped``, and what that means for the others where places win prizes."""
    return "skipped, and everyone below moves up a place" if event.clan_prizes else "skipped"


def _first_standings(event: PushEvent, now: datetime) -> str:
    reset = next((r for r in resets(event.season) if now < r + SETTLE), event.season.end)
    return f"First standings after the {ts(reset, 'f')} reset."


def _range(b: Bracket, *, ranks: bool) -> str:
    """``1st``, ``5th–10th``; for global ranks ``Top 100``, ``101–250``."""
    if ranks:
        if b.first == b.last:
            return f"#{b.first:,}"
        return f"Top {b.last:,}" if b.first == 1 else f"{b.first:,}–{b.last:,}"
    return ordinal(b.first) if b.first == b.last else f"{ordinal(b.first)}–{ordinal(b.last)}"


def prize_lines(brackets: Sequence[Bracket], *, ranks: bool) -> list[str]:
    """A line per range of places (or global ranks), exactly as the prizes are worked out."""
    return [
        f"{_range(b, ranks=ranks)} **{_prize(b.prize)}**" + (" each" if b.first != b.last else "")
        for b in resolved(brackets)
    ]


def upside_down_lines(event: PushEvent) -> list[str]:
    """``2nd pays more than 1st: $40 and $30.``, for the places and for the global ranks."""
    return [
        f"{_range(pair[1], ranks=ranks)} pays more than {_range(pair[0], ranks=ranks)}: "
        f"{_prize(pair[1].prize)} and {_prize(pair[0].prize)}."
        for brackets, ranks in ((event.clan_prizes, False), (event.rank_prizes, True))
        if (pair := upside_down(brackets))
    ]


def _cwls(event: PushEvent) -> str:
    """``December's or January's CWL``: the ones in which a winner mustn't miss an attack."""
    return " or ".join(f"{_month(m)}'s" for m in cwl_months(event.season)) + " CWL"


def _cwl_lines(event: PushEvent) -> list[str]:
    """What the CWLs can still change, until the leaders have the last one's check."""
    if not event.cwl_check or event.cwl_sent:
        return []
    return [
        f"A missed attack in {_cwls(event)}, on any of your accounts, can still cost a prize.",
        f"Prizes are paid after {_month(cwl_months(event.season)[-1])}'s CWL.",
    ]


def pay_note(event: PushEvent, standings: Standings, now: datetime) -> str:
    """What to wait for before paying the winners; "" when there's nothing (more) to wait for."""
    if not standings.winners or event.cwl_sent:
        return ""
    if event.cwl_check:
        month, at = _month(cwl_months(event.season)[-1]), ts(cwl_check_at(event.season), "D")
        return f"Pay after {month}'s CWL check in <#{event.leaders_channel_id}> on {at}."
    settled = event.season.end + FINISH_SETTLED
    if now >= settled:
        return ""
    return f"Pay after {ts(settled, 'D')}: the game can still correct its ranking."


def _winners_url(event: PushEvent) -> str | None:
    if not event.winners_message_id:
        return None
    return (
        f"https://discord.com/channels/{event.guild_id}/{event.winners_channel_id}/{event.winners_message_id}"
    )


# ------------------------------------------------------------------ the public standings


def _own_numbers(event: PushEvent, facts: Facts) -> str:
    """What stands in for the game's final ranking, and from when if the bot missed the last reset."""
    late = facts.as_of is not None and facts.as_of < event.season.end
    return "the bot's own numbers" + (f", as of the {ts(facts.as_of, 'f')} reset" if late else "")


def _state_lines(event: PushEvent, facts: Facts, now: datetime) -> list[str]:
    """What the standings are as of, and what happens next."""
    end = event.season.end
    if facts.official:
        url = None if event.public and not_public(event) else _winners_url(event)
        after = f"[See the winners]({url})" if url else "The leaders still have to confirm the winners."
        return [f"{ICONS['trophy']} **Final standings**, from the game's official ranking. {after}"]
    if now >= end:
        return [
            f"{ICONS['time']} **The season is over.** The prizes are worked out once the game publishes "
            f"its final ranking. Until then, these are {_own_numbers(event, facts)}."
        ]
    if now < event.season.start:
        return [f"{ICONS['time']} Starts {ts(event.season.start, 'f')}. {_first_standings(event, now)}"]
    if facts.as_of is None:
        return [f"{ICONS['time']} Season ends {ts(end)}. {_first_standings(event, now)}"]
    return [f"{ICONS['time']} Season ends {ts(end)}{SEP}as of the {ts(facts.as_of, 'f')} reset"]


def _amount(prize: Prize) -> str:
    """The money a prize starts with, and a plus where that isn't all of it; "" for a thing."""
    if not prize or not prize[0].unit:
        return ""
    return prize_text(prize[:1]) + "+" * (len(prize) > 1)


def _prize_cell(prize: Prize, width: int) -> str:
    """What fits of a prize: all of it or its ``_amount``, if need be without commas. An amount is never
    cut: "$12…" would read as another one."""
    text = COMMAS.sub("", prize_text(prize))
    for whole in (prize_text(prize), text, _amount(prize), COMMAS.sub("", _amount(prize))):
        if whole and display_width(whole) <= width:
            return cell_text(whole, width)
    return re.sub(r"\S*\d…$", "…", cell_text(text, width))


def _days_known(event: PushEvent, facts: Facts) -> bool:
    """Whether the bot read the clan at any reset of the season. If not, 0 days would mean nothing."""
    return any(facts.known_from <= reset <= facts.known_until for reset in resets(event.season))


def _table(event: PushEvent, facts: Facts, lines: Sequence[Line], *, prizes: bool, limit: int) -> str:
    """The players in the running, no wider than a small phone shows. ``prizes=False`` leaves out places
    and prizes: the season is over but its final ranking isn't out, so they could still change."""
    ranks, days = bool(event.rank_prizes), _days_known(event, facts)
    heads = [*(["#"] if prizes else []), "CUPS", *(["RANK"] if ranks else []), *(["DAY"] if days else [])]
    rows: list[list[object]] = [
        [
            *([x.place] if prizes else []),
            x.entrant.trophies,
            *([x.entrant.rank] if ranks else []),
            *([x.days] if days else []),
        ]
        for x in lines
    ]
    wide = (max(display_width(str(r[i])) for r in (heads, *rows)) for i in range(len(heads)))
    room = SMALL_PHONE_WIDTH - sum(1 + w for w in wide)
    if prizes:
        heads.append("WIN")
        stars = ["*" if x.status == ASK and x.wins else "" for x in lines]
        # The star has a column of its own, so that the amounts stay in line.
        both = room - 1 - max(map(len, stars))  # for a prize and a name
        # A cut name is still a name, so it gives way to an amount, down to the width of its heading.
        least = max(display_width(COMMAS.sub("", _amount(won(x)))) for x in lines)
        most = min(PRIZE_WIDTH, max(both - NAME_LEAST, least), both - len("NAME"))
        for x, mark, row in zip(lines, stars, rows, strict=True):
            row.append(mark + _prize_cell(won(x), most))
        room -= 1 + max(display_width(str(r[-1])) for r in (heads, *rows))
    rows = [[*row, x.entrant.name] for x, row in zip(lines, rows, strict=True)]
    return rank_table(rows, [*heads, "NAME"], limit=limit, name_width=min(NAME_WIDTH, room), gap=1)


def _rules(event: PushEvent, now: datetime) -> str:
    """What a player has to know, a point each, without those that don't apply."""
    goes_by = "Places go by trophies" if event.clan_prizes else "Prizes go by global rank"
    last = ts(event.season.end, "f")
    if event.days_required:
        days = f"**{event.days_required}** daily reset{'s' * (event.days_required > 1)} (05:00 UTC)"
        stay = f"Be in the clan for {days}, and at the last one, {last}."
    else:
        stay = f"Be in the clan at the season's last daily reset, {last}."
    points = [f"{goes_by} when the season ends. Only Legend League I counts.", stay]
    join = last_join(event.season, event.days_required)
    if now < (join or event.season.end):
        ask = f"Join before {ts(join, 'f')}, and ask" if join else "Ask"
        points.append(f"New to the clan? {ask} a leader to add you.")
    points += [f"Players who don't qualify are {skipped(event)}.", *_cwl_lines(event)]
    points.append("The leaders have the final say and hand out the prizes.")
    return "\n".join(f"- {p}" for p in points)


def _out_lines(facts: Facts, standings: Standings) -> list[str]:
    """Who isn't counted, by reason. Never the leaders' own words: the post is public."""

    def days(x: Line) -> str:
        most = x.days + x.unseen + x.left
        return f"{_name(x.entrant)} {most}" + (" at most" if most != x.days else "")

    groups = (
        ("Not enough days in the clan", [days(x) for x in standings.out if x.why == "days"]),
        (
            f"Not in the clan at the {ts(facts.as_of, 'd')} reset",
            [_name(x.entrant) for x in standings.out if x.why == "left"],
        ),
        ("Skipped by the leaders", [_name(x.entrant) for x in standings.out if x.why == "decision"]),
    )
    shown = [(label, who) for label, who in groups if who]
    return [f"{label}: {names_text(who, OUT_CHARS // len(shown), bold=False)}" for label, who in shown]


def _unranked(facts: Facts, standings: Standings) -> list[tuple[str, list[Entrant]]]:
    """Who has no rank, by reason."""
    who = list(standings.unranked)
    if facts.as_of is None:
        groups = [("Not ranked yet", who)]
    elif facts.official:
        groups = [("Not in the game's final ranking", who)]
    else:
        groups = [
            ("Not in Legend I", [e for e in who if e.legend_one is False]),
            ("In Legend I, but not in the last ranking", [e for e in who if e.legend_one]),
            ("Not read yet", [e for e in who if e.legend_one is None]),
        ]
    return [(label, group) for label, group in groups if group]


def standings_embed(
    event: PushEvent,
    facts: Facts,
    standings: Standings,
    clan: Clan,
    *,
    color: discord.Color,
    now: datetime,
    room: int = MAX_MESSAGE_CHARS,
) -> discord.Embed:
    """The public post, edited in place all season. ``room``: the characters it may take; a long
    list of players gives way first ("… and 12 more")."""
    e = _post("Push event", event, clan, color)
    over = now >= event.season.end
    for name, brackets, ranks in (
        ("Clan place", event.clan_prizes, False),
        ("Global rank", event.rank_prizes, True),
    ):
        if brackets:
            e.add_field(name=name, value=clip_lines(prize_lines(brackets, ranks=ranks)))
    e.add_field(name="Rules", value=_rules(event, now), inline=False)
    if event.note:
        e.add_field(name="Note from the leaders", value=event.note, inline=False)
    if facts.as_of is None:
        who = _names(standings.unranked, 1000) or "Nobody yet"
        e.add_field(name=f"Players ({len(standings.unranked)})", value=who, inline=False)
    else:
        if out := _out_lines(facts, standings):
            e.add_field(name="Not counted", value="\n".join(out), inline=False)
        if rest := _unranked(facts, standings):
            lines = [f"{label}: {_names(who, 450 // len(rest))}" for label, who in rest]
            e.add_field(name="No rank", value="\n".join(lines), inline=False)
    footer = ["Clan and global rank prizes add up"] if event.clan_prizes and event.rank_prizes else []
    days_known = _days_known(event, facts)
    if standings.running and days_known:
        footer.append("DAY: daily resets in the clan" + ("" if over else " so far"))
    e.set_footer(text=SEP.join(footer) or None)

    lines = _state_lines(event, facts, now)
    notes = []
    show_prizes = facts.official or not over
    if show_prizes and any(x.status == ASK and x.wins for x in standings.lines):
        notes.append(r"\* Only if the leaders count them.")
    if counted := [x.entrant for x in standings.running if x.entrant.decision == COUNT]:
        notes.append(f"-# Counted by the leaders: {_names(counted, 300)}")
    if standings.running and not days_known:
        notes.append("-# The bot didn't read this clan that season, so it can't count days.")
    elif standings.running and facts.known_from > resets(event.season)[0]:
        since = ts(facts.known_from, "d")
        notes.append(f"-# Days are counted from {since}, when the bot started to read this clan.")
    if event.public and facts.as_of is not None:  # elsewhere it only answers the leaders
        notes.append("-# One player's place, or why they don't count: `/pushevent place`")
    if standings.running:
        rest = sum(len(x) + 1 for x in (*lines, *notes))
        limit = min(DESCRIPTION, room - len(e)) - rest
        lines.append(_table(event, facts, standings.running, prizes=show_prizes, limit=max(limit, 200)))
    elif facts.as_of is not None:
        lines.append(f"Nobody in the event {'qualified' if facts.official else 'qualifies so far'}.")
    e.description = "\n".join([*lines, *notes])
    return e


# ------------------------------------------------------------------ the winners


def _finish(e: Entrant) -> str:
    """``5,414 · global #219 · #TAG``."""
    return SEP.join((f"{e.trophies:,}", f"global #{e.rank:,}", e.tag))


def _with_finish(line: str, e: Entrant) -> str:
    """What came of a player in a public post, with their numbers in small print below."""
    return f"{line}\n-# {ICONS['trophy']} {_finish(e)}"


def _won(x: Line) -> str:
    """``$70 ($50 + $20)``: the parts say why it isn't the prize of the place alone. "Gold Pass + $20"
    says it itself."""
    total = _prize(won(x))
    parts = " + ".join(_prize(p) for p in (x.place_prize, x.rank_prize) if p)
    return f"**{total}**" + (f" ({parts})" if parts != total else "")


def _winner_card(x: Line, name: Naming = _name) -> str:
    place = MEDALS.get(x.place or 0) or f"**{ordinal(x.place or 0)}**"
    return _with_finish(f"{place} {name(x.entrant)}{SEP}{_won(x)}", x.entrant)


def _winner_linked(x: Line) -> str:
    return _winner_card(x, _linked)


def _winner_row(x: Line) -> str:
    prize = f"{_name(x.entrant)}{SEP}**{_prize(won(x))}**"
    return f"**{ordinal(x.place or 0)}** {prize}{SEP}{_finish(x.entrant)}"


def _winner_short(x: Line) -> str:
    return f"{ordinal(x.place or 0)} {md_name(x.entrant.name)}{SEP}{_prize(won(x))}"


def _winner_cut(x: Line) -> str:
    return f"{ordinal(x.place or 0)} {md_name(x.entrant.name)}{SEP}{clip(_prize(won(x)), 35)}"


def cwl_noted(event: PushEvent, standings: Standings) -> bool:
    """Whether the winners' post says what a missed CWL attack can still cost."""
    return bool(standings.winners and _cwl_lines(event))


def winners_embeds(
    event: PushEvent, standings: Standings, clan: Clan, *, color: discord.Color
) -> list[discord.Embed]:
    """The public list of who won what. Every winner is on it: a long list goes without the links to the
    profiles, then gets shorter lines and more embeds, always within one message."""
    embeds: list[discord.Embed] = []
    after = _cwl_lines(event) if cwl_noted(event, standings) else []
    if event.winners_changed_at:
        after.append(f"-# Updated {ts(event.winners_changed_at, 'f')}")
    if after:
        after.insert(0, "")
    for shape in (_winner_linked, _winner_card, _winner_row, _winner_short, _winner_cut):
        lines = [shape(x) for x in standings.winners]
        lines = [HELLO, "", *lines] if lines else [NOBODY]
        embeds = []
        for i, chunk in enumerate(chunk_lines([*lines, *after], DESCRIPTION - 96)):
            e = _post("Push event winners", event, clan, color) if i == 0 else discord.Embed(color=color)
            e.description = chunk.rstrip("\n")
            embeds.append(e)
        if sum(len(e) for e in embeds) <= MAX_MESSAGE_CHARS:
            break
    return embeds


def _winner_copied(x: Line) -> str:
    """A winner in a leader's own post: in fewer words when the prizes are too long for one message."""
    for shape in (_winner_card, _winner_row, _winner_cut):
        line = discord.utils.escape_mentions(shape(x).replace(ICONS["trophy"], "🏆"))
        if len(line) <= MESSAGE:
            break
    return line


def winners_text(event: PushEvent, standings: Standings, clan: Clan) -> list[str]:
    """The same list as messages for a leader to copy into a post of their own: without the icons only
    the bot can use, without links, and without a name that would ping everyone."""
    title = SEP.join((md_name(clan.name or clan.tag), "Push event winners", season_label(event.season)))
    lines = [_winner_copied(x) for x in standings.winners]
    lines = [HELLO, "", *lines] if lines else [NOBODY]
    if cwl_noted(event, standings):
        lines += ["", *_cwl_lines(event)]
    title = discord.utils.escape_mentions(f"**{title}**")
    return [chunk.rstrip("\n") for chunk in chunk_lines([title, *lines], MESSAGE)]


def winners_json(standings: Standings) -> str:
    """The winners as posted, kept to tell later what has changed since."""
    return json.dumps(
        [
            {
                "tag": x.entrant.tag,
                "name": x.entrant.name,
                "place": x.place,
                "prize": prize_text(won(x)),
                "rank": x.entrant.rank,
                "trophies": x.entrant.trophies,
            }
            for x in standings.winners
        ],
        ensure_ascii=False,
    )


def winners_key(winners: str) -> list[tuple[object, ...]]:
    """What two lists of winners (``winners_json``) must share to be the same: all but the names."""
    return [(w["tag"], w["place"], w["prize"], w["rank"], w["trophies"]) for w in json.loads(winners)]


def winners_changes(posted: str | None, standings: Standings) -> list[str]:
    """A line per player whose place or prize isn't what the posted winners say (None: they aren't
    posted yet)."""
    if posted is None:
        return []
    old = {w["tag"]: w for w in json.loads(posted)}
    new = {x.entrant.tag: x for x in standings.winners}
    was = {tag: f"{ordinal(w['place'])}, {plain_text(w['prize'])}" for tag, w in old.items()}
    out = [f"**{md_name(w['name'])}** no longer wins (was {was[t]})" for t, w in old.items() if t not in new]
    for tag, x in new.items():
        now = f"{ordinal(x.place or 0)}, **{_prize(won(x))}**"
        if tag not in old:
            out.append(f"{_name(x.entrant)} is new: {now}")
        elif (old[tag]["place"], old[tag]["prize"]) != (x.place, prize_text(won(x))):
            out.append(f"{_name(x.entrant)} {was[tag]} → {now}")
    return out


def not_public(event: PushEvent) -> bool:
    """Whether the winners were posted only where the leaders' results are."""
    return event.posted is not None and event.winners_channel_id == event.leaders_channel_id


def takes_winners_down(old: PushEvent, new: PushEvent) -> bool:
    """Whether an edit takes a winners' post away: one only the leaders saw, in a channel the event is
    leaving. Left there it would count as public, and the winners could never be posted anywhere else."""
    return not_public(old) and old.winners_channel_id not in (new.channel_id, new.leaders_channel_id)


def winners_due(event: PushEvent, standings: Standings) -> list[str]:
    """What **Update winners** would do to the winners' post; nothing when it's up to date."""
    due, note = [], cwl_noted(event, standings)
    if event.public and not_public(event):
        due.append(f"moves the post to <#{event.channel_id}>")
    if winners_key(event.posted) != winners_key(winners_json(standings)):
        due.append("corrects it" if due else "corrects the post")
    noted = event.cwl_noted
    if noted is None:  # posted by a version that didn't record it: until the CWL check it had one
        sent = discord.utils.snowflake_time(event.winners_message_id)
        noted = event.cwl_check and event.posted != "[]" and sent < cwl_check_at(event.season)
    if noted != note:
        change = "adds the CWL note" if note else "takes the CWL note off"
        due.append(change if due else f"{change} {'to ' if note else ''}the post")
    return due


# ------------------------------------------------------------------ the leaders' views


def _corrected(event: PushEvent, standings: Standings, changes: Sequence[str]) -> list[str]:
    """Who gets something else than the leaders' post said before the game corrected its ranking: someone
    may have been paid from it. Nothing when the ``changes`` to the public list say just the same."""
    corrected = winners_changes(event.results_before, standings)
    return [] if corrected == list(changes) else corrected


def _payout_line(x: Line, name: Naming) -> str:
    """``1st Alice · $70 ($50 + $20)``, and below it ``5,414 · global #219 · #TAG · @user``."""
    e, user = x.entrant, ""
    if e.linked_to:  # anyone can say an account is theirs, so who gets the money mustn't rest on that alone
        user = f"{SEP}<@{e.linked_to}>{'' if e.link_verified else ' (link not verified)'}"
    elif e.linked_outside:
        user = f"{SEP}linked to somebody who isn't in this server"
    return _entry(f"**{ordinal(x.place or 0)}** {name(e)}{SEP}{_won(x)}", e) + user


def _entry(line: str, e: Entrant) -> str:
    """What came of a player, with their numbers in small print below."""
    return f"{line}\n-# {_finish(e)}"


def _placed(x: Line) -> str:
    """``4th, **$20**`` or ``14th, no prize``."""
    return f"{ordinal(x.place or 0)}, " + (f"**{_prize(won(x))}**" if x.wins else "no prize")


def _seen(event: PushEvent, x: Line) -> str:
    """The days that leave it open whether an undecided player qualifies."""
    days = f"{plural(x.days, 'day')} seen, {x.unseen} not known"
    days += f", {event.days_required} needed" if event.days_required else ""
    return f"Last reset not known{SEP}{days}" if x.why == "unseen" else days


def _undecided_line(event: PushEvent, x: Line, name: Naming) -> str:
    return _entry(f"{name(x.entrant)}{SEP}would be {_placed(x)}\n{_seen(event, x)}", x.entrant)


def _when(days: Sequence[datetime]) -> str:
    """Daily resets as dates, those in a row from the first to the last."""
    runs = [[days[0], days[0]]]
    for reset in days[1:]:
        if reset - runs[-1][1] == DAY:
            runs[-1][1] = reset
        else:
            runs.append([reset, reset])
    return ", ".join(ts(a, "d") if a == b else f"{ts(a, 'd')} – {ts(b, 'd')}" for a, b in runs)


def _unread(event: PushEvent, facts: Facts, standings: Standings) -> list[str]:
    """The resets that keep the undecided undecided: ``/clan history`` can't tell about them either."""
    seen = [attendance(event, facts, x.entrant) for x in standings.undecided]
    days = [reset for reset in seen[0] if any(s[reset] is None for s in seen)]
    return [
        f"The bot wasn't reading the clan at {plural(len(days), 'daily reset')}: {_when(days)}.",
        "Ask the players or another leader: `/clan history` doesn't know either.",
    ]


def _undecided(
    event: PushEvent, facts: Facts, standings: Standings, now: datetime, name: Naming
) -> list[str]:
    """Who the leaders must decide about, and what helps them to: only if it changes who wins what."""
    lines = [_undecided_line(event, x, name) for x in standings.undecided]
    if not lines:
        return []
    if not undecided_matter(event, facts):
        return ["Whether they count or not, the same players win the same prizes.", *lines]
    why = _unread(event, facts, standings)
    if now < event.season.end:
        why.append("Skip them with `/pushevent decide`, or count them once the season is over.")
    elif blocked(event, facts, now) != "undecided":  # or it's the first thing the leaders read
        why.append("Decide with `/pushevent decide`.")
    return [*why, *lines]


def _decided(e: Entrant, verb: str) -> str:
    by = f" by <@{e.decided_by}>" if e.decided_by else " by a leader"
    when = f" {ts(e.decided_at, 'd')}" if e.decided_at else ""
    return f"{verb}{by}{when}" + (f": {md_name(e.reason)}" if e.reason else "")


def _why_out(event: PushEvent, facts: Facts, x: Line) -> str:
    if x.why == "decision":
        return _decided(x.entrant, "skipped")
    if x.why == "left":
        return f"not in the clan at the {ts(facts.as_of, 'd')} reset"
    most = x.days + x.unseen + x.left
    return f"{x.days} of {event.days_required} days" + (f", {most} at most" if most != x.days else "")


def _out_line(event: PushEvent, facts: Facts, x: Line) -> str:
    return _entry(f"{_name(x.entrant)}{SEP}{_why_out(event, facts, x)}", x.entrant)


def _all_names(label: str, entrants: Sequence[Entrant]) -> list[str]:
    """``label: Alice, Bob, …``, ten names on a line, so that nobody is cut."""
    rows = [", ".join(map(_name, entrants[i : i + 10])) for i in range(0, len(entrants), 10)]
    return [f"{label}: {rows[0]}", *rows[1:]]


def _placed_line(x: Line) -> str:
    return _entry(f"**{ordinal(x.place or 0)}** {_name(x.entrant)}", x.entrant)


def _placed_row(x: Line) -> str:
    return f"**{ordinal(x.place or 0)}** {md_name(x.entrant.name)}{SEP}{_finish(x.entrant)}"


def _payout(standings: Standings) -> tuple[list[Line], str]:
    """The winners who aren't waiting for a decision, and what they get in all."""
    sure = [x for x in standings.winners if x.status == COUNTS]
    waiting = sum(x.status == ASK for x in standings.winners)
    if sure:
        total = f"**{_prize(add_up(*map(won, sure)))}** to {plural(len(sure), 'player')}"
    else:
        total = "No winners yet" if waiting else "Nobody wins a prize"
    return sure, total + (f", plus {waiting} undecided" if waiting else "")


def _everyone(
    event: PushEvent, facts: Facts, standings: Standings, now: datetime, name: Naming
) -> list[tuple[str, list[str]]]:
    """Every player in the event: where they finished, and what came of it. ``name``: how to write the
    names of those who get a prize or whom the leaders must decide about."""
    sure, _ = _payout(standings)
    placed = [x for x in standings.running if x.status == COUNTS and not x.wins]
    counted = [x.entrant for x in standings.lines if x.entrant.decision == COUNT]
    unranked = [line for label, who in _unranked(facts, standings) for line in _all_names(label, who)]
    for e in standings.unranked:  # a decision about them gives nobody a place, but someone made it
        if e.decision:
            unranked.append(f"{_name(e)}{SEP}{_decided(e, 'counted' if e.decision == COUNT else 'skipped')}")
    return [
        (f"Winners ({len(sure)})", [_payout_line(x, name) for x in sure]),
        (f"Undecided ({len(standings.undecided)})", _undecided(event, facts, standings, now, name)),
        (f"No prize ({len(placed)})", [_placed_line(x) for x in placed]),
        (f"Not counted ({len(standings.out)})", [_out_line(event, facts, x) for x in standings.out]),
        ("Counted by the leaders", [f"{_name(e)}{SEP}{_decided(e, 'counted')}" for e in counted]),
        (f"No rank ({len(standings.unranked)})", unranked),
    ]


def _would(x: Line) -> str:
    """Nobody whose days aren't certain is a sure winner."""
    return "may" if x.status == ASK else "would"


def _first_few(who: Sequence[str]) -> str:
    """``Alice, Bob, Cara and 2 more``."""
    more = len(who) - NAMED
    return and_list([*who[:NAMED], f"{more} more"] if more > 0 else who)


def _forgotten_lines(others: Standings) -> list[str]:
    """Who isn't in the event but would win a prize if they were. Only leaders read this, and they
    decide: someone may have been left out on purpose."""
    if not others.winners:
        return []
    who = [f"{_linked(x.entrant)} ({_would(x)} be {_placed(x)})" for x in others.winners]
    # With the tags, because by name only someone who is still in the clan can be added.
    tags = ", ".join(x.entrant.tag for x in others.winners[:NAMED])
    return [
        f"{ICONS['warning']} Not in the event, but on a prize place: {_first_few(who)}.",
        f"If they should count, add them with `/pushevent add`: {tags}",
    ]


def _others(event: PushEvent, facts: Facts, others: Standings) -> tuple[str, list[str]]:
    """The clan's Legend I players who aren't in the event, with what would come of it if they were."""
    lines = []
    for x in others.lines:
        what = _why_out(event, facts, x) if x.status == OUT else f"{_would(x)} be {_placed(x)}"
        what += f"\n{_seen(event, x)}" if x.status == ASK else ""
        lines.append(_entry(f"{_name(x.entrant)}{SEP}{what}", x.entrant))
    unranked = "not ranked yet" if facts.as_of is None else "not in the last ranking"
    lines += [f"{_name(e)}{SEP}{unranked}\n-# {e.tag}" for e in others.unranked]
    title = f"In Legend I but not in the event ({len(lines)})"
    if closest := next_in_line(event, others):
        who = _first_few([_name(e) for e in closest])
        lines.append(f"Could win a prize if those ahead of them aren't added: {who}")
    if others.running or others.unranked:
        lines.append("Add them with `/pushevent add`.")
    return title, lines


def missing_names(event: PushEvent, facts: Facts) -> list[str]:
    """The same players by name, for the preview: first those on a prize place, with the place."""
    found = outside(event, facts)
    winners = [f"{_name(x.entrant)} ({_would(x)} be {ordinal(x.place or 0)})" for x in found.winners]
    others = [*(x.entrant for x in found.lines if not x.wins), *found.unranked]
    return [*winners, *map(_name, others)]


def _dropped_lines(facts: Facts) -> list[str]:
    """Who the game's ranking may have left out by mistake."""
    if not facts.dropped:
        return []
    gone = [x for x in facts.entrants if x.tag in facts.dropped]
    names = names_text([_linked(x) if len(gone) <= NAMED else _name(x) for x in gone], 450, bold=False)
    return [
        f"{ICONS['warning']} Missing from the final ranking, but in Legend I on the last day: {names}.",
        "Check their profiles in the game.",
    ]


def _next(event: PushEvent, facts: Facts, standings: Standings, now: datetime) -> list[str]:
    """What the leaders should do now, in order."""
    url, results = _winners_url(event), "`/pushevent results`"
    if not event.public:
        results += " or copy them for your own post"
    pay = [x for x in [pay_note(event, standings, now)] if x]
    decide = undecided_matter(event, facts)
    move = event.public and not_public(event)
    if event.posted and not move and not decide and not winners_changes(event.posted, standings):
        return [f"[The winners]({url}) are posted.", *pay]
    if event.posted:
        does = f"move [their post]({url}) to <#{event.channel_id}>" if move else f"change [their post]({url})"
        post = f"Press **Update winners** in `/pushevent results` to {does}."
    elif not standings.winners:
        post = "`/pushevent results` can post that nobody won."
    elif decide:
        post = f"Post the winners from {results}."
    else:
        post = f"Check the winners, then post them from {results}."
    steps = ["Decide on the undecided players with `/pushevent decide`."] if decide else []
    steps += [post, *pay]
    return [f"{n}. {step}" for n, step in enumerate(steps, 1)] if len(steps) > 1 else steps


def _one_embed(
    title: str,
    sections: Callable[[Naming, int], list[tuple[str, list[str]]]],
    color: discord.Color,
    head: str,
) -> discord.Embed:
    """For a post that has to be a single embed. ``sections``: the headed lists, given how to write the
    names that matter most and how many characters each list may have. The links to the profiles give
    way first, then the longest lists, until they all fit."""
    for name, most in [
        (_linked, MAX_MESSAGE_CHARS),
        *((_name, n) for n in range(MAX_MESSAGE_CHARS, 0, -100)),
    ]:
        e, *more = section_embeds(
            title, sections(name, most), color=color, description=head, continued=CONTINUED
        )
        if not more:
            break
    return e


def leaders_embed(
    event: PushEvent, facts: Facts, standings: Standings, clan: Clan, *, color: discord.Color, now: datetime
) -> discord.Embed:
    """The leaders' post once the final ranking is in: what to do now, who won what, who to decide on and
    where everyone else finished. It's one embed, edited in place: when that can't hold it all, the
    longest lists are cut."""
    changes = winners_changes(event.posted, standings)
    corrected = _corrected(event, standings, changes)
    head = [f"{ICONS['trophy']} The game's final ranking is in.", f"{_payout(standings)[1]}."]
    if event.results_changed_at:
        head += [
            f"{ICONS['warning']} Sent again {ts(event.results_changed_at, 'f')}: the winners changed.",
            "The game corrected its ranking, or the bot could read the clan again.",
        ]
        if event.results_before and not (corrected or changes):
            head.append("The winners are the same as in the first results again.")
    others = outside(event, facts)
    head += [*_forgotten_lines(others), *_dropped_lines(facts)]
    changed = [x for x in ((CHANGED, changes), (CORRECTED, corrected)) if x[1]]
    lists = {
        name: [*changed, *(x for x in _everyone(event, facts, standings, now, name) if x[1])]
        for name in (_linked, _name)
    }
    steps = _next(event, facts, standings, now)
    unnamed = len(others.winners) > NAMED

    def sections(name: Naming, most: int) -> list[tuple[str, list[str]]]:
        shown = [(title, clip_items(entries, most)) for title, entries in lists[name]]
        return [("Next", steps if shown == lists[name] and not unnamed else [*steps, FULL_LISTS]), *shown]

    title = f"Push event results{SEP}{season_label(event.season)}"
    e = _one_embed(title, sections, color, "\n".join(head))
    return clan_author(e, clan.name, clan.tag, clan.badge_url)


def _can_still(event: PushEvent) -> str:
    return f"players who can still reach {plural(event.days_required, 'day')}"


def _basis(event: PushEvent, facts: Facts, now: datetime) -> list[str]:
    """What the leaders' numbers are based on, and what the winners' post is waiting for."""
    lines = []
    if facts.official:
        lines += ["**Final**, from the game's official ranking.", *_dropped_lines(facts)]
    elif now >= event.season.end:
        lines.append(
            "**Not final.** The season is over, but the game hasn't published its final ranking yet. These "
            f"are {_own_numbers(event, facts)}, so the buttons below don't work yet."
        )
    elif facts.as_of is None:
        lines.append(_first_standings(event, now))
    else:
        still = f", counting {_can_still(event)}" if event.days_required else ""
        lines.append(f"**If it ended now**, as of the {ts(facts.as_of, 'f')} reset{still}.")
    if facts.known_until < event.season.end and now - facts.known_until > UNREAD_AFTER:
        lines.append(
            f"{ICONS['warning']} The bot last read the clan {ts(facts.known_until)}. Until it can read it "
            "again, nothing here changes. Is the clan still linked to this server (`/setup clan`)?"
        )
    if blocked(event, facts, now) == "undecided":
        lines += [
            f"{ICONS['warning']} The undecided players change who wins what.",
            "Decide on them first with `/pushevent decide`.",
        ]
    if event.results_shown is None and finished(event, facts, now):
        lines.append(
            f"{ICONS['warning']} These results aren't in <#{event.leaders_channel_id}> yet. If they don't "
            "come in the next minutes, check my permissions there, or pick another channel with "
            "`/pushevent edit`."
        )
    if event.message_id is None:
        lines.append(f"{ICONS['warning']} The standings post is gone. `/pushevent edit` brings it back.")
    return lines


def _winners_post(event: PushEvent, facts: Facts, standings: Standings, now: datetime) -> list[str]:
    """Whether the winners are posted and where, and what the button below the results would do."""
    why = blocked(event, facts, now)
    if event.posted is None:
        if why == "season":
            return [
                "The buttons below work once the season is over and the game has published its final ranking."
            ]
        if why:
            return []  # the reason is in _basis()
        if not event.public:
            if not standings.winners:
                return ["**Post winners** asks you where to post that nobody won."]
            return [
                "The winners aren't posted yet. **Post winners** asks you where they go, and **Copy as "
                "text** gives you the list for your own post."
            ]
        if not standings.winners:
            return [f"**Post winners** posts in <#{event.channel_id}> that nobody won."]
        return [f"The winners aren't posted yet. **Post winners** puts them in <#{event.channel_id}>."]
    due = winners_due(event, standings)
    text = f"[The winners]({_winners_url(event)}) are posted in <#{event.winners_channel_id}>"
    if winners_key(event.posted) != winners_key(winners_json(standings)):
        what = "places or prizes" if winners_changes(event.posted, standings) else "trophies or ranks"
        text += f", but {what} have changed since"
    elif not due:
        text += ", and nothing has changed since"
    if why:
        return [f"{text}."]
    if not_public(event) and not event.public:
        does = "then corrects the post or moves it there" if due else "so they can still go public"
        return [f"{text}.", f"**Update winners** asks you for a channel, {does}."]
    if due:
        return [f"{text}.", f"**Update winners** {and_list(due)}."]
    again = "sends it again" if event.public else "asks you where to post it"
    return [f"{text}.", f"If the post was deleted, **Update winners** {again}."]


def results_embeds(
    event: PushEvent,
    facts: Facts,
    standings: Standings,
    clan: Clan,
    *,
    color: discord.Color,
    now: datetime,
    cwl: Sequence[CwlMonth] = (),
) -> list[discord.Embed]:
    """Everything the leaders need, on as many embeds as it takes: who wins what, who to decide on,
    who isn't counted and why, and who isn't in the event."""
    changes = winners_changes(event.posted, standings)
    others = outside(event, facts)
    total = f"{ICONS['trophy']} {_payout(standings)[1]}." if facts.as_of else ""
    head = [*_basis(event, facts, now), total, *_forgotten_lines(others)]
    head += _winners_post(event, facts, standings, now)
    if blocked(event, facts, now) is None:
        head.append(SHARING)
    head.append(pay_note(event, standings, now) if facts.official else "")
    for name in (_linked, _name):  # without the links to the profiles if they'd take another message
        sections = [
            (CHANGED, changes),
            (CORRECTED, _corrected(event, standings, changes)),
            *_everyone(event, facts, standings, now, name),
            _others(event, facts, others),
            *_cwl_sections(standings, cwl, name),
        ]
        embeds = section_embeds(
            f"Push event results{SEP}{season_label(event.season)}",
            [(title, lines) for title, lines in sections if lines],
            color=color,
            description="\n".join(x for x in head if x),
            continued=CONTINUED,
        )
        if len(embed_pages(embeds)) == 1:
            break
    for e in embeds:
        clan_author(e, clan.name, clan.tag, clan.badge_url)
    return embeds


# ------------------------------------------------------------------ the full results for everyone


def _shared_why(event: PushEvent, facts: Facts, x: Line) -> str:
    """Why someone isn't counted, but never who decided it, when or why: everyone reads this."""
    return "skipped by the leaders" if x.why == "decision" else _why_out(event, facts, x)


def shared_results_embed(
    event: PushEvent, facts: Facts, standings: Standings, clan: Clan, *, color: discord.Color
) -> discord.Embed:
    """The final results for everyone in a channel: where each player finished, what they won, and who
    isn't counted. What only leaders should read isn't in it: their decisions' reasons, whose accounts
    these are, and who isn't in the event. It's one embed, so a long list gets shorter lines; if that's
    not enough, the other lists are cut before the winners."""
    winners = standings.winners
    placed = [x for x in standings.running if not x.wins]
    out = [(x.entrant, f"{_name(x.entrant)}{SEP}{_shared_why(event, facts, x)}") for x in standings.out]
    counted = [x.entrant for x in standings.running if x.entrant.decision == COUNT]
    unranked = [line for label, who in _unranked(facts, standings) for line in _all_names(label, who)]
    head = ["**Final**, from the game's official ranking.", f"{ICONS['trophy']} {_payout(standings)[1]}."]
    if cwl_noted(event, standings):
        head += ["", *_cwl_lines(event)]

    def lists(
        winner: Callable[[Line], str], cards: bool, most: int, rest: int
    ) -> list[tuple[str, list[str]]]:
        """``winner``: how to write one. ``cards``: the others have their numbers on a second line, too.
        ``most``: the characters for the winners; ``rest``: for each of the other lists."""
        if cards:
            others = [
                _with_finish(f"**{ordinal(x.place or 0)}** {_name(x.entrant)}", x.entrant) for x in placed
            ]
            why = [_with_finish(line, e) for e, line in out]
        else:
            others, why = [_placed_row(x) for x in placed], [line for _, line in out]
        return [
            (f"Winners ({len(winners)})", clip_items([winner(x) for x in winners], most)),
            (f"No prize ({len(placed)})", clip_items(others, rest)),
            (f"Not counted ({len(out)})", clip_items(why, rest)),
            ("Counted by the leaders", [_names(counted, 1000)] if counted else []),
            (f"No rank ({len(standings.unranked)})", clip_items(unranked, rest)),
        ]

    full, steps = MAX_MESSAGE_CHARS, range(MAX_MESSAGE_CHARS, 0, -100)
    for shape in (
        (_winner_linked, True, full, full),
        (_winner_card, True, full, full),
        (_winner_row, False, full, full),
        *((_winner_cut, False, full, n) for n in steps),
        *((_winner_cut, False, n, 100) for n in steps),
    ):
        e, *more = section_embeds(
            f"Push event results{SEP}{season_label(event.season)}",
            [(title, lines) for title, lines in lists(*shape) if lines],
            color=color,
            description="\n".join(head),
            continued=CONTINUED,
        )
        if not more:
            break
    return clan_author(e, clan.name, clan.tag, clan.badge_url)


# ------------------------------------------------------------------ the CWL check


def _accounts(e: Entrant, cwl: Sequence[CwlMonth], name: Naming = _name) -> list[tuple[str, str]]:
    """The accounts of a winner that count, each as (tag, how to name it): their own first, then those
    linked to the same Discord user."""
    linked = {other.tag: other for _, _, others, _ in cwl for other in others.get(e.tag, ())}
    return [(e.tag, name(e))] + [
        (tag, f"{_name(e)}'s account {name(o)}" + ("" if o.verified else " (link not verified)"))
        for tag, o in linked.items()
    ]


def _cwl_missed(standings: Standings, cwl: Sequence[CwlMonth], name: Naming = _name) -> list[list[str]]:
    """The winners who missed an attack: for each of them, a line per account."""
    out = []
    for x in standings.winners:
        lines = []
        for tag, who in _accounts(x.entrant, cwl, name):
            missed = [(m, r) for m, records, _, _ in cwl if (r := records.get(tag)) and r.missed]
            if missed:
                months = ", ".join(f"{_month(m)}: {r.missed} of {r.rounds}" for m, r in missed)
                lines.append(f"{who}{SEP}{months}")
        if lines:
            out.append(lines)
    return out


def _cwl_played(x: Line, records: Mapping[str, CwlRecord]) -> bool:
    own = records.get(x.entrant.tag)
    return own is not None and own.rounds > 0


def _cwl_unknown(standings: Standings, cwl: Sequence[CwlMonth]) -> list[str]:
    """Where a missed attack could hide from the bot."""
    never, in_part, away = [], [], []
    for month, records, _, clans in cwl:
        name = _month(month)
        never += [
            f"{name}: the bot saw only {seen} of the {wars} wars of **{md_name(clan)}**."
            for clan, seen, wars in clans
            if seen < wars
        ]
        unsure = [
            f"{who} ({r.unsure} of {r.rounds})"
            for x in standings.winners
            for tag, who in _accounts(x.entrant, cwl)
            if (r := records.get(tag)) and r.unsure
        ]
        if unsure:
            in_part.append(f"{name}, wars not seen in full: {names_text(unsure, 500, bold=False)}")
        if unseen := [x.entrant for x in standings.winners if not _cwl_played(x, records)]:
            away.append(f"{name}, not in a lineup the bot saw: {_names(unseen, 500)}")
    if away:
        away.append("They may have played in a clan the bot doesn't read.")
    alone = [x.entrant for x in standings.winners if len(_accounts(x.entrant, cwl)) == 1]
    others = [f"The bot knows no other account of {_names(alone, 800)}."] if cwl and alone else []
    return [*never, *in_part, *away, *others]


def _cwl_clean(standings: Standings, cwl: Sequence[CwlMonth]) -> list[str]:
    """Who attacked in every war, month by month, going by what the bot saw."""
    out = []
    for month, records, _, _ in cwl:
        fine = [
            x.entrant
            for x in standings.winners
            if _cwl_played(x, records)
            and not any(
                r.missed or r.unsure for tag, _ in _accounts(x.entrant, cwl) if (r := records.get(tag))
            )
        ]
        if fine:
            out.append(f"{_month(month)}: {_names(fine, 500)}")
    return out


def _cwl_sections(standings: Standings, cwl: Sequence[CwlMonth], name: Naming) -> list[tuple[str, list[str]]]:
    """What leaders should know about the winners' CWLs, for them to judge: first what can cost a prize."""
    sections = [
        (
            f"{ICONS['warning']} Missed CWL attacks",
            [x for lines in _cwl_missed(standings, cwl, name) for x in lines],
        ),
        ("CWL: not known", _cwl_unknown(standings, cwl)),
        ("CWL: no missed attacks", _cwl_clean(standings, cwl)),
    ]
    return [(title, lines) for title, lines in sections if lines]


def cwl_embed(
    event: PushEvent, standings: Standings, clan: Clan, cwl: Sequence[CwlMonth], *, color: discord.Color
) -> discord.Embed:
    """The leaders' post after the CWL that follows the season. It only flags: leaders decide."""
    missed, cwls = len(_cwl_missed(standings, cwl)), _cwls(event)
    if missed:
        head = (
            f"**{missed} of {plural(len(standings.winners), 'winner')}** missed an attack in {cwls}, as far "
            "as the bot saw it.\nNobody is skipped for this unless you decide."
        )
    elif _cwl_unknown(standings, cwl):
        head = "The bot saw no missed attack, but it didn't see everything."
    else:
        head = f"As far as the bot saw it, none of the winners missed an attack in {cwls}."
    button = "**Update winners**" if event.posted else "**Post winners**"
    if not event.posted and not event.public:
        button += " or **Copy as text**"
    after = f"Skip someone with `/pushevent decide`, then press {button} in `/pushevent results`."
    if event.posted:
        after += " Press it even if you skip nobody: that takes the CWL note off the winners' post."
    lists = {name: _cwl_sections(standings, cwl, name) for name in (_linked, _name)}

    def sections(name: Naming, most: int) -> list[tuple[str, list[str]]]:
        shown = [(title, clip_items(lines, most)) for title, lines in lists[name]]
        return [*shown, ("Next", [after] if shown == lists[name] else [after, FULL_LISTS])]

    title = f"Push event CWL check{SEP}{season_label(event.season)}"
    return clan_author(_one_embed(title, sections, color, head), clan.name, clan.tag, clan.badge_url)


# ------------------------------------------------------------------ the preview


def _on_press(event: PushEvent, facts: Facts, old: PushEvent | None, now: datetime) -> str:
    """Where the button under the preview posts. ``old``: the event as it's saved, for an edit."""
    here, leaders = f"<#{event.channel_id}>", f"<#{event.leaders_channel_id}>"
    who = f"Whoever can read {leaders} sees everything, with the reasons and Discord names."
    if event.id is None:
        if finished(event, facts, now):
            when = ""
        elif now < event.season.end:
            when = " after the season"
        else:
            when = " once the game has published the season's final ranking"
        if event.public:
            return f"**Post it** puts the standings in {here}; the leaders' results go to {leaders}{when}."
        both = "" if when else " and the leaders' results"
        later = f" The results go there too{when}." if when else ""
        return (
            f"**Post it** puts the standings{both} in {leaders}.{later} {who}\nThe winners' post only goes "
            "out when you press **Post winners**. For public standings, pick a channel with "
            "`/pushevent edit`."
        )
    old = old or event  # deleted since the form was opened: saving will say so
    if old.message_id is None:
        does = f"posts the standings in {here} again"
    elif old.channel_id != event.channel_id:
        does = f"moves the standings from <#{old.channel_id}> to {here}"
    else:
        does = f"updates the standings in {here}"
    if not event.public and old.channel_id != event.channel_id:
        does += ", and the leaders' results go there too"
    elif old.leaders_channel_id != event.leaders_channel_id:
        does += f"; the leaders' results go to {leaders} instead of <#{old.leaders_channel_id}>"
    says = [f"**Save** {does}."]
    if not event.public and (old.public or old.leaders_channel_id != event.leaders_channel_id):
        says.append(who)
        if not old.public:  # they follow the leaders' channel, which may be a surprise
            says.append(f"To leave the standings in <#{old.channel_id}>, pick it as `channel` too.")
    if takes_winners_down(old, event):
        says.append(
            f"It also deletes the winners' post in <#{old.winners_channel_id}>, so that you can post them "
            "again."
        )
    return " ".join(says)


def checks_embed(
    event: PushEvent,
    facts: Facts,
    standings: Standings,
    *,
    old: PushEvent | None = None,
    problems: Sequence[str],
    warnings: Sequence[str],
    color: discord.Color,
    now: datetime,
) -> discord.Embed:
    """What to check before the event is posted, shown under the post itself: where it goes, what
    couldn't be read, what looks odd, and what the prizes would have come to at the last reset."""
    new, over = event.id is None, now >= event.season.end
    e = discord.Embed(title=f"Check before you {'post' if new else 'save'}", color=color)
    lines = [f"Only you can see this. {_on_press(event, facts, old, now)}"]
    if not over:
        last, days = last_join(event.season, event.days_required), plural(event.days_required, "day")
        too_late = last is not None and now >= last
        if too_late:
            lines.append(f"Someone new to the clan can't reach {days} any more.")
        else:
            if last:
                lines.append(f"To reach {days}, someone new has to join the clan before {ts(last, 'f')}.")
            lines.append("New members aren't in the event until you add them with `/pushevent add`.")
        # The leagues change every Monday, for the last time a week before the season ends.
        if now < event.season.end - timedelta(days=7) and any(x.legend_one is False for x in facts.others):
            how = "with `/pushevent add`" if too_late else "the same way"
            lines.append(f"If a member who isn't in the event moves up into Legend I later, add them {how}.")
    e.description = "\n".join(lines)
    if problems:
        e.add_field(name=f"Fix first ({len(problems)})", value=clip_lines(problems, 900), inline=False)
    if warnings:
        e.add_field(name="Worth a look", value=clip_lines([w[:300] for w in warnings], 900), inline=False)
    if facts.as_of is not None:
        _, total = _payout(standings)
        waiting = [x.entrant for x in standings.winners if x.status == ASK]
        text = total + (f": {_names(waiting, 300)}." if waiting else ".")
        if facts.official:
            name = "Result"
        elif over:
            name = "By the bot's own numbers"
        else:
            name = "If the season had ended at the last reset"
            # Without any ranked player it isn't the days that nobody wins for.
            text += f" This counts {_can_still(event)}." if event.days_required and standings.lines else ""
        e.add_field(name=name, value=text[:1024], inline=False)
    return e
