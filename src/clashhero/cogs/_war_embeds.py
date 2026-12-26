"""Shared helpers for the war / CWL / capital / clan games cogs: periods, choices and pure
embed builders (they accept coc.py objects or anything with the same attributes).

Builders follow the style of the log posts (``_log_embeds``): the game's icons (Town Halls, war
stars, sword and shield, green and red arrows) in short labelled lines with bold numbers; clans
with their badges and both clans named in every score; players linked to their profiles. Custom
emojis don't render in code, so ranking tables stay plain text in code blocks, names last: even
a name measured exactly can't be aligned in Discord's code font (wide letters and emoji are drawn
narrower than two columns), so nothing may follow it on its line."""

from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Callable, Collection, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from typing import Any, NamedTuple

import discord
from discord import app_commands

from clashhero.cogs._info_embeds import PHONE_POINTS, row_width, shorten_icons
from clashhero.cogs._log_embeds import (
    arrow,
    clan_author,
    outside_count,
    outside_note,
    result_arrow,
    star_icon,
    th_icon,
    war_label,
    war_stars,
)
from clashhero.repos.war import (
    AttackSummary,
    CWLMemberStats,
    DefenseSummary,
    PlayerWarHistory,
    Standing,
    attacks_per,
    end_unseen,
    recorded_rounds,
    remaining_attacks,
    th_spread,
    war_ranks,
    war_result,
)
from clashhero.services.emojis import EMOJIS
from clashhero.utils.cwl_leagues import bonuses, group_rules, place_medals, zone
from clashhero.utils.fmt import (
    MISSING,
    NO_ROWS,
    cell_text,
    chunk_blocks,
    chunk_lines,
    clan_link,
    clip,
    display_width,
    name_and_tag,
    pad,
    plain_text,
    player_link,
    shown_name,
    ts,
)
from clashhero.utils.ranked import league_groups
from clashhero.utils.resolve import resolve_player
from clashhero.utils.seasons import (
    Window,
    game_season,
    previous_game_season,
    season_by_id,
    season_label,
    season_reach,
    utcnow,
)
from clashhero.utils.style import ICONS, SEP, chip, chip_width, header
from clashhero.utils.style import stars as text_stars

PERIOD_CHOICES = [
    app_commands.Choice(name="Last 7 days", value="7d"),
    app_commands.Choice(name="Last 30 days", value="30d"),
    app_commands.Choice(name="Last 60 days", value="60d"),
    app_commands.Choice(name="Last 90 days", value="90d"),
    app_commands.Choice(name="This season", value="season"),
    app_commands.Choice(name="Last season", value="last_season"),
    app_commands.Choice(name="All time", value="all"),
]

WAR_TYPE_CHOICES = [
    app_commands.Choice(name="All wars", value="all"),
    app_commands.Choice(name="Regular wars", value="random"),
    app_commands.Choice(name="CWL", value="cwl"),
    app_commands.Choice(name="Friendly wars", value="friendly"),
]

TYPE_NAMES = {c.value: c.name for c in WAR_TYPE_CHOICES}

# What /stats and /war history count when no war type is picked.
DEFAULT_TYPE_LABEL = "Regular wars and CWL"
DEFAULT_TYPE_HELP = "Which wars to count (default: regular wars and CWL)"


def war_type_label(war_type: str) -> str:
    """What a page of war stats counts: the picked war type's name, else the default."""
    return TYPE_NAMES.get(war_type, DEFAULT_TYPE_LABEL)


WAR_KINDS = {"all": "war", "random": "regular war", "cwl": "CWL war", "friendly": "friendly war"}


def _season_wars(season: Window, now: datetime | None = None) -> str:
    """Which wars a season's page counts: by their start, so one that ended just after the turn
    still belongs to the season before."""
    if season.end > (now or utcnow()):
        return f"this season (wars started since {season.start:%b} {season.start.day})"
    return season_reach(season, now)


def no_results_text(season: Window, war_type: str, now: datetime | None = None) -> str:
    """Instead of a table of war results without rows."""
    return f"No {WAR_KINDS[war_type]} results recorded {_season_wars(season, now)}."


def nobody_missed_text(season: Window, war_type: str, ended: int, seen: int) -> str:
    """Instead of a list of missed attacks without rows, by the wars that ``ended`` and those the bot
    has ``seen`` every attack of: nobody missed one, it can't tell, or no war has finished yet."""
    if not ended:
        return f"No finished {WAR_KINDS[war_type]}s recorded {_season_wars(season)}."
    wars = f"{bold_count(seen or ended, f'finished {WAR_KINDS[war_type]}')} {_season_wars(season)}"
    if seen:
        text = f"{arrow('up')} No missed attacks in {wars}."
        return f"{text}\n{wars_left_out_line(ended - seen)}" if ended > seen else text
    return f"{ICONS['warning']} The bot didn't see every attack in {wars}, so it can't tell who missed."


def wars_left_out_line(n: int) -> str:
    """Under a season's missed attacks: how many finished wars aren't in there."""
    return (
        f"{ICONS['warning']} {bold_count(n, 'more finished war')} {'isn' if n == 1 else 'aren'}'t counted: "
        "the bot didn't see every attack there, so it can't tell who missed."
    )


RESULT_WORDS = {"win": "Victory", "lose": "Defeat", "tie": "Tie"}
LIVE_WORDS = {"win": "Winning", "lose": "Losing", "tie": "Tied"}  # on battle day

# Discord limits.
FIELD_LIMIT = 1024
DESCRIPTION_LIMIT = 4096
MAX_FIELDS = 25
EMBED_LIMIT = 6000  # all titles, descriptions, fields, footers and authors in one message
NOTICE_ROOM = 200  # of them for a notice about the API, which moves the clan's name to the footer
BLANK = "\u200b"  # an empty field name


class Period(NamedTuple):
    """The time a page of war stats is for: the wars whose preparation began in it."""

    id: str  # a PERIOD_CHOICES value, or a season's first day: a button keeps it once the next has begun
    since: datetime | None
    until: datetime | None
    label: str  # "last 30 days", "season Nov 30 – Dec 28, 2026", "all time"
    reach: str  # after "No wars recorded": "in the last 30 days", "since the season started on Nov 30", "yet"

    @property
    def window(self) -> Window:
        """The same as a window, as long as time goes where it has no start or end."""
        since = self.since or datetime.min.replace(tzinfo=UTC)
        return Window(self.id, since, self.until or datetime.max.replace(tzinfo=UTC))


def period_bounds(period: str | None, now: datetime | None = None) -> Period:
    """The time for a PERIOD_CHOICES value (default: 30 days) or for a season's id."""
    now, period = now or utcnow(), period or "30d"
    if period == "all":
        return Period(period, None, None, "all time", "yet")
    if period.endswith("d"):
        label = f"last {period[:-1]} days"
        return Period(period, now - timedelta(days=int(period[:-1])), None, label, f"in the {label}")
    if period in ("season", "last_season"):
        season = game_season(now) if period == "season" else previous_game_season(now)
    else:
        season = season_by_id(period)
    label, reach = f"season {season_label(season)}", season_reach(season, now)
    return Period(season.id, season.start, season.end, label, reach)


def pct(x: float) -> str:
    """``67%``, and ``100%`` only when it's all of them (299 of 300 aren't)."""
    return "100%" if x >= 1 else f"{min(x, 0.99):.0%}"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def bold_count(n: int, word: str) -> str:
    """``**12** attacks`` (``**1** attack``)."""
    return f"**{n:,}** {word}" if n == 1 else f"**{n:,}** {word}s"


def ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 4th, 11th, 21st."""
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def escape(name: str | None, fallback: str = MISSING) -> str:
    """A player's or clan's name for a line of text, markdown escaped (see ``shown_name``)."""
    return discord.utils.escape_markdown(shown_name(name, fallback))


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _join(*parts: str) -> str:
    """The parts joined by spaces, empty ones left out (an icon that isn't uploaded drops out)."""
    return " ".join(p for p in parts if p)


def _th(th: int | None) -> str:
    return str(th) if th else MISSING


def th_text(level: int | None) -> str:
    """The Town Hall's icon (``TH17`` when it isn't uploaded), ``—`` when unknown."""
    return th_icon(level) or MISSING


def state_value(war: Any) -> str:
    st = getattr(war, "state", None)
    return str(getattr(st, "value", st))


async def resolve_player_tags(
    interaction: discord.Interaction, player: str | None, user: discord.abc.User | None
) -> list[str]:
    """One explicit player, else every account linked to ``user`` (or the caller)."""
    if player:
        return [await resolve_player(interaction, player)]
    target = user or interaction.user
    tags = await interaction.client.db.get_linked_tags(target.id)
    if not tags:
        await resolve_player(interaction, None, target)  # raises a friendly error
    return tags


def war_sides(war: Any, clan_tag: str) -> tuple[Any, Any]:
    if getattr(war.clan, "tag", None) == clan_tag:
        return war.clan, war.opponent
    return war.opponent, war.clan


def cwl_round(war: Any) -> int | None:
    """The round of a CWL war, as the war itself has it: its tag's place in the league group that came
    with it, or what the bot stored. None when it doesn't say."""
    tag, group = getattr(war, "war_tag", None), getattr(war, "league_group", None)
    rounds = enumerate(getattr(group, "rounds", None) or [], 1)
    return next((n for n, tags in rounds if tag and tag in tags), getattr(war, "cwl_round", None))


def side_badge(side: Any) -> str | None:
    """A coc.py clan's badge URL (the medium size), or None."""
    badge = getattr(side, "badge", None)
    url = getattr(badge, "url", None) or getattr(badge, "medium", None)
    return url if isinstance(url, str) else None


def set_clan(e: discord.Embed, name: str | None, tag: str | None, badge_url: str | None) -> discord.Embed:
    """The clan (badge and linked name) as the embed's author. When the author line already holds
    a notice (API maintenance, from ``make_embed``), the clan goes at the start of the footer
    instead, so call this after setting the footer."""
    if not e.author.name:
        return clan_author(e, name, tag, badge_url)
    if name or tag:
        clan = shown_name(name, tag or MISSING)
        e.set_footer(text=SEP.join(x for x in (clan, e.footer.text) if x), icon_url=badge_url or None)
    return e


ON_THE_LEFT = " on the left"  # after our clan's name in the footer of the Matchup page


def with_notice(e: discord.Embed, notice: str | None) -> discord.Embed:
    """Show ``notice`` (``fmt.maintenance_notice``) as the author line of an embed built without
    ``make_embed``; the clan that was there moves to the start of the footer, as ``set_clan`` does
    (only its badge, when the footer names it already)."""
    if not notice:
        return e
    name, icon, footer = e.author.name, e.author.icon_url, e.footer.text or ""
    e.set_author(name=notice)
    if name:
        clan = "" if ON_THE_LEFT in footer else shown_name(name)
        e.set_footer(text=SEP.join(x for x in (clan, footer) if x), icon_url=icon or e.footer.icon_url)
    return e


def _when(t: Any) -> datetime | None:
    if t is None:
        return None
    raw = t if isinstance(t, datetime) else getattr(t, "time", t)  # coc.py's Timestamp, or a datetime
    return raw if raw.tzinfo else raw.replace(tzinfo=UTC)


# ------------------------------------------------------------------ layout helpers


def fit_lines(lines: Iterable[str], limit: int = FIELD_LIMIT) -> str:
    """Join whole lines, stopping before the text would pass ``limit`` characters."""
    out: list[str] = []
    size = 0
    for line in lines:
        cost = len(line) + (1 if out else 0)
        if size + cost > limit:
            if not out:
                out.append(line[:limit])
            break
        out.append(line)
        size += cost
    return "\n".join(out)


def _first_lines(lines: Sequence[str], limit: int) -> list[str]:
    """The lines, the last ones replaced by "… and N more" when joined they'd pass ``limit``."""
    for keep in range(len(lines), -1, -1):
        rest = len(lines) - keep
        out = [*lines[:keep], *([f"… and {rest} more"] if rest else [])]
        if len("\n".join(out)) <= limit:
            return out
    return [f"{len(lines)} more"]


def fit_more(lines: Sequence[str], limit: int = FIELD_LIMIT) -> str:
    """Lines joined, the last ones replaced by "… and N more" when they'd pass ``limit``."""
    return "\n".join(_first_lines(lines, limit))


def fill_sections(e: discord.Embed, sections: Sequence[tuple[str, Sequence[str]]]) -> None:
    """Headed sections, a blank line between them, as the text of ``e``. What doesn't fit there goes on
    in fields, so that a list of names is whole; a heading stays with the first line below it. Set the
    title, author and footer first: they count too."""
    rows: list[str] = []
    for head, lines in sections:
        rows += ["\n".join([*([""] if rows else []), head, *lines[:1]]), *lines[1:]]
    fits = len(rows)
    while len("\n".join(rows[:fits])) > DESCRIPTION_LIMIT:
        fits -= 1
    e.description = "\n".join(rows[:fits])
    if fits < len(rows):
        rest = _first_lines(rows[fits:], EMBED_LIMIT - NOTICE_ROOM - len(e))
        add_fields(e, [(BLANK, part.strip("\n")) for part in chunk_lines(rest, FIELD_LIMIT)])


def add_fields(
    e: discord.Embed, fields: Sequence[tuple[str, str]], *, inline: bool = False, reserve: int = 150
) -> int:
    """Add (name, value) fields while the embed stays within Discord's limits (``reserve``
    characters kept back for a footer); returns how many were added."""
    for i, (name, value) in enumerate(fields):
        name, value = _cut(name, 256), _cut(value, FIELD_LIMIT)
        if len(e.fields) >= MAX_FIELDS or len(e) + len(name) + len(value) + reserve > EMBED_LIMIT:
            return i
        e.add_field(name=name, value=value, inline=inline)
    return len(fields)


NAME_WIDTH = 18  # columns a name may take in a table before it's clipped
LONGEST_NAME = 15  # letters the game allows in a player's or a clan's name
PHONE_WIDTH = 40  # columns a phone shows in a code block before wrapping
SMALL_PHONE_WIDTH = 33  # the same on one that's 375 points wide


def rank_table(
    rows: Sequence[Sequence[object]],
    headers: Sequence[str],
    *,
    limit: int = DESCRIPTION_LIMIT - 200,
    name_width: int | None = NAME_WIDTH,
    left: Iterable[int] = (),
    named: bool = True,
    empty: str = NO_ROWS,
    gap: int = 2,
    groups: Sequence[str] = (),
    tails: Sequence[str] = (),
) -> str:
    """Table in a code block: uppercase header, ``gap`` spaces between columns, values right-aligned
    so digits line up (columns in ``left`` left-aligned), and the name LAST, unpadded and clipped
    to ``name_width`` columns, so a name drawn wider or narrower than it measures can't push other
    columns out of line (``named=False``: a table without names, every column aligned). Rows that
    would take it past ``limit`` characters are left off, with "… and N more" under the block.
    Without rows it's the ``empty`` sentence: bare column heads look broken. ``groups``: each row's,
    named on a line above the group's first row. ``tails``: what stands right behind each row's name
    (`` #2PP``) and is never cut; the name makes room for it."""
    if not rows:
        return empty
    if named:
        cells = [
            [str(c).replace("`", "'") for c in r[:-1]] + [_name_cell(r[-1], name_width, tail)]
            for r, tail in zip(rows, tails or [""] * len(rows), strict=True)
        ]
    else:
        cells = [[str(c).replace("`", "'") for c in r] for r in rows]
    last = len(headers) - 1 if named else len(headers)
    lefts = set(left)
    widths = [max(display_width(r[i]) for r in [list(headers), *cells]) for i in range(last)]

    def line(r: Sequence[str], *, head: bool = False) -> str:
        cols = [pad(c, widths[i], right=not head and i not in lefts) for i, c in enumerate(r[:last])]
        return (" " * gap).join([*cols, *r[last:]]).rstrip()

    def more(n: int) -> str:
        return f"\n… and {n} more" if n else ""

    lines = [line(headers, head=True)]
    size = len(lines[0]) + len("```\n\n```")
    for shown, r in enumerate(cells):
        text = line(r)
        if groups and (not shown or groups[shown] != groups[shown - 1]):
            text = f"{groups[shown]}\n{text}"
        if size + 1 + len(text) + len(more(len(cells) - shown - 1)) > limit:
            return "```\n" + "\n".join(lines) + "\n```" + more(len(cells) - shown)
        lines.append(text)
        size += 1 + len(text)
    return "```\n" + "\n".join(lines) + "\n```"


def name_room(
    rows: Sequence[Sequence[object]],
    headers: Sequence[str],
    most: int = NAME_WIDTH,
    least: int = 10,
    *,
    gap: int = 2,
    width: int = PHONE_WIDTH,
) -> int:
    """How wide the name (last column) of a ``rank_table`` with this ``gap`` may be so that every line
    fits a phone: what the other columns leave of ``width``, at most ``most`` and at least ``least``."""
    others = (max(display_width(str(r[i])) for r in (headers, *rows)) for i in range(len(headers) - 1))
    return max(least, min(most, width - sum(w + gap for w in others)))


def phone_table(
    rows: Sequence[Sequence[object]],
    headers: Sequence[str],
    *,
    limit: int = DESCRIPTION_LIMIT - 200,
    left: Iterable[int] = (),
    named: bool = True,
    empty: str = NO_ROWS,
    groups: Sequence[str] = (),
    tails: Sequence[str] = (),
) -> str:
    """A ``rank_table`` that fits a small phone (``SMALL_PHONE_WIDTH``): a longer line would tear the name
    off its numbers. Two spaces between the columns where the longest name (``named=False``: the last
    column) still fits beside them, else one; numbers that are too long even for that take their room from
    the name."""
    need = LONGEST_NAME if named else max(display_width(str(r[-1])) for r in (headers, *rows))
    for r, tail in zip(rows, tails, strict=False):
        name = min(LONGEST_NAME, display_width(cell_text(_text(r[-1]))))
        need = max(need, name + display_width(tail))
    least = 8 if named else 0
    for gap in (2, 1):
        most = max(NAME_WIDTH, need)
        room = name_room(rows, headers, most=most, least=least, gap=gap, width=SMALL_PHONE_WIDTH)
        if room >= need:
            break
    return rank_table(
        rows,
        headers,
        limit=limit,
        name_width=room,
        left=left,
        named=named,
        empty=empty,
        gap=gap,
        groups=groups,
        tails=tails,
    )


def _name_cell(name: object, width: int | None, tail: str = "") -> str:
    """The last cell of a table's row: the name clipped to ``width`` columns together with the ``tail``
    behind it. After an Arabic or Hebrew name an invisible mark keeps the tail on its right."""
    if not tail:
        return cell_text(_text(name), width)
    room = None if width is None else width - display_width(tail)
    return shown_name(cell_text(_text(name), room)) + tail


LEFT_MARK = "*"  # behind the name of somebody who isn't in the clan any more


def same_names(players: Iterable[Mapping[str, Any]]) -> set[str]:
    """The tags of those players whose name looks the same as another one's in a table, where decorated
    letters are plain ones."""
    tags: dict[str, set[str]] = {}
    for p in players:
        tags.setdefault(cell_text(p["name"]), set()).add(p["player_tag"])
    return {tag for group in tags.values() if len(group) > 1 for tag in group}


def listed(player: Mapping[str, Any], same: Collection[str]) -> str:
    """A player's name in a line of names, with the tag if they're in ``same`` (:func:`same_names`)."""
    name, tag = player["name"], player["player_tag"]
    return name_and_tag(name, tag) if tag in same else escape(name, tag)


def name_marks(rows: Sequence[Mapping[str, Any]], same: Collection[str] | None = None) -> list[str]:
    """What stands behind the names of a table's players (its ``tails``): the tag of whoever shares their
    name (is in ``same``), and :data:`LEFT_MARK` for whoever is ``gone``."""
    same = same_names(rows) if same is None else same
    return [
        (f" {r['player_tag']}" if r["player_tag"] in same else "") + LEFT_MARK * bool(r.get("gone"))
        for r in rows
    ]


def left_note(rows: Iterable[Mapping[str, Any]], what: str = "the clan") -> str:
    """The small line under such a table that says what the mark means, when it's there."""
    return f"\n-# \\{LEFT_MARK} = has left {what} since" if any(r.get("gone") for r in rows) else ""


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def grouped_table(
    rows: Sequence[Sequence[object]],
    headers: Sequence[str],
    groups: Sequence[str],
    *,
    limit: int = DESCRIPTION_LIMIT - 200,
    left: Iterable[int] = (),
    empty: str = NO_ROWS,
    sizes: bool = True,
) -> str:
    """A ``phone_table`` with a box for each of the ``groups`` (see ``in_boxes``); without any it's a plain
    one."""
    if not rows or not groups:
        return phone_table(rows, headers, limit=limit, left=left, empty=empty)
    whole = phone_table(rows, headers, limit=sys.maxsize, left=left)
    return in_boxes(whole, groups, limit, sizes=sizes)


def in_boxes(table: str, groups: Sequence[str], limit: int, *, heads: int = 1, sizes: bool = True) -> str:
    """A finished table taken apart into a box for each group of its rows, under the group's heading and
    size: ``<icon> **Town Hall 19** (3)``. The columns stay in line over all boxes; their heads (the first
    ``heads`` lines) stand in the first. ``groups``: each row's heading, equal ones next to each other.
    ``sizes``: False where only the best are listed, and it would read as if the group had no more. Rows
    that would take it past ``limit`` characters are left off, with "… and N more" under the last box."""
    lines = table.removeprefix("```\n").removesuffix("\n```").split("\n")
    top, rows = lines[:heads], lines[heads:]
    starts = [i for i in range(len(rows)) if not i or groups[i] != groups[i - 1]]
    spans = list(zip(starts, [*starts[1:], len(rows)], strict=True))

    def first(n: int) -> str:
        """The boxes of the first ``n`` rows."""
        text = []
        for start, end in spans:
            if start < n:
                box = [*(top if not start else []), *rows[start : min(end, n)]]
                size = f" ({end - start})" if sizes else ""
                text += [groups[start] + size, "```", *box, "```"]
        return "\n".join(text + ([f"… and {len(rows) - n} more"] if n < len(rows) else []))

    return next(text for n in range(len(rows), 0, -1) if len(text := first(n)) <= limit or n == 1)


def league_headings(leagues: Sequence[str | None]) -> list[str]:
    """Each player's league with its icon, as the ``groups`` of a table; none when no league is known."""
    return [header(name, EMOJIS.league(name)) for name in league_groups(leagues)]


def fit_body(text: str, limit: int = DESCRIPTION_LIMIT) -> str:
    """``text`` (headings and tables) cut at a line break to fit ``limit`` characters, closing a
    code block it was cut inside and ending with "…"."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 6]
    cut = cut[: cut.rfind("\n")] if "\n" in cut else cut
    if cut.count("```") % 2:
        cut += "\n```"
    return cut + "\n…"


# ------------------------------------------------------------------ live war


def _th_counts(members: Iterable[Any]) -> dict[int, int]:
    return dict(Counter(m.town_hall for m in members))


def th_columns(ours: Sequence[Any], theirs: Sequence[Any]) -> tuple[list[str], list[str]]:
    """For each side, a line per Town Hall that either side has, highest first: the Town Hall's
    icon and how many (– for none). Both lists have the same rows, so side by side they line up."""
    a, b = _th_counts(ours), _th_counts(theirs)
    ths = sorted(set(a) | set(b), reverse=True)

    def column(counts: dict[int, int]) -> list[str]:
        return [f"{th_text(th)} **{counts[th]}**" if counts.get(th) else f"{th_text(th)} –" for th in ths]

    return column(a), column(b)


def war_overview_embed(
    war: Any, clan_tag: str, color: discord.Color, *, label: str | None = None
) -> discord.Embed:
    """A live war: our clan (badge) as the author; the opponent, linked and with its badge as the
    thumbnail, in the title; the war's state and timer (and who's ahead); then a column per clan,
    ours first and named, with stars and destruction, attacks used and its Town Halls.
    ``label``: what the title calls the war (default "War" or "CWL")."""
    ours, theirs = war_sides(war, clan_tag)
    state = state_value(war)
    is_cwl = bool(getattr(war, "is_cwl", False))
    per = getattr(war, "attacks_per_member", None) or (1 if is_cwl else 2)
    total = war.team_size * per
    size = f"{war.team_size} vs {war.team_size}"
    if state == "preparation":
        lines = [f"**Preparation day** · {size}", f"Battle day starts {ts(_when(war.start_time))}"]
    else:
        result = war_result(ours.stars, theirs.stars, ours.destruction, theirs.destruction)
        ended = f"Ended {ts(_when(war.end_time))}"
        if state == "inWar":
            ends = f"{LIVE_WORDS[result]} · ends {ts(_when(war.end_time))}"
            lines = [f"**Battle day** · {size}", _join(result_arrow(result), ends)]
        elif getattr(war, "end_unseen", False):
            lines = [f"**War ended** · {size}", ended, last_score_line()]
        else:
            lines = [_join(result_arrow(result), f"**{RESULT_WORDS[result]}** · {size}"), ended]
    title = f"{label or ('CWL' if is_cwl else 'War')} vs {escape(theirs.name)}"
    e = discord.Embed(
        title=_cut(title, 256),
        url=clan_link(theirs.tag) if getattr(theirs, "tag", None) else None,
        description="\n".join(lines),
        color=color,
    )
    clan_author(e, ours.name, ours.tag, side_badge(ours))
    if badge := side_badge(theirs):
        e.set_thumbnail(url=badge)
    for side, town_halls in zip((ours, theirs), th_columns(ours.members, theirs.members), strict=True):
        rows = []
        if state != "preparation":
            rows.append(f"{star_icon()} **{side.stars}** · {side.destruction:.2f}%")
            if side.attacks_used is not None:  # None: a stored war whose end the bot missed
                rows.append(f"{ICONS['war']} **{side.attacks_used}**/{total} attacks")
            elif ours.attacks_used is not None:
                rows.append("")  # so that both clans' Town Halls stay side by side
        if rows and town_halls:
            rows.append("")  # a blank line between the score and the Town Halls
        e.add_field(name=_cut(escape(side.name), 256), value=fit_lines([*rows, *town_halls]) or "—")
    return e


def _hero_cell(heroes: Mapping[str, int], tag: str) -> str:
    level = heroes.get(tag)
    return MISSING if level is None else str(level)


def hero_total(heroes: Mapping[str, int] | None, members: Iterable[Any]) -> int | None:
    """The side's hero levels added up, or None unless every player's are known (a total
    missing players would read as a weaker lineup)."""
    if heroes is None:
        return None
    levels = [heroes.get(m.tag) for m in members]
    return sum(levels) if levels and None not in levels else None  # type: ignore[arg-type]


def _side_head(icon: str, side: Any, *parts: str, total: int | None) -> str:
    head = [_join(icon, f"**{escape(side.name)}**"), *parts]
    if total is not None:
        head.append(_join(ICONS["heroes"], f"**{total:,}**"))
    return SEP.join(head)


def _by_position(side: Any) -> list[Any]:
    return sorted(side.members, key=lambda m: m.map_position)


def lineup_embed(
    war: Any,
    clan_tag: str,
    color: discord.Color,
    *,
    label: str | None = None,
    heroes: Mapping[str, int] | None = None,
) -> discord.Embed:
    """Both lineups by map position, a table per clan: position, Town Hall, hero levels added up
    (when ``heroes`` is given, by player tag) and, once the battle starts, the best attack on
    each base (☆☆☆ for a 0-star hit, blank for a base nobody attacked), name last. Two names
    can't share a line and stay aligned, so the clans come one under the other. Our clan as the
    author, the opponent's badge as the thumbnail."""
    ours, theirs = war_sides(war, clan_tag)
    battle = state_value(war) != "preparation"
    headers = ["#", "TH", *(["HERO"] if heroes is not None else []), *(["★"] if battle else []), "NAME"]

    def rows(side: Any) -> list[list[object]]:
        out: list[list[object]] = []
        for i, m in enumerate(_by_position(side), 1):
            row: list[object] = [i, _th(m.town_hall)]
            if heroes is not None:
                row.append(_hero_cell(heroes, m.tag))
            if battle:
                row.append(_stars_on(war, m))
            out.append([*row, m.name])
        return out

    our_rows, their_rows = rows(ours), rows(theirs)
    heads = (
        _side_head(
            ICONS["clan"], ours, plural(len(our_rows), "player"), total=hero_total(heroes, ours.members)
        ),
        _side_head(
            ICONS["war"], theirs, plural(len(their_rows), "player"), total=hero_total(heroes, theirs.members)
        ),
    )
    room = (DESCRIPTION_LIMIT - sum(len(h) for h in heads) - 8) // 2
    width = 16 if heroes is not None else 20
    left = (len(headers) - 2,) if battle else ()
    blocks = [rank_table(r, headers, limit=room, name_width=width, left=left) for r in (our_rows, their_rows)]
    label = label or ("CWL" if getattr(war, "is_cwl", False) else "War")
    e = discord.Embed(
        title=_cut(f"{label} lineup vs {escape(theirs.name)}", 256),
        url=clan_link(theirs.tag) if getattr(theirs, "tag", None) else None,
        description="\n\n".join(f"{head}\n{block}" for head, block in zip(heads, blocks, strict=True)),
        color=color,
    )
    clan_author(e, ours.name, ours.tag, side_badge(ours))
    if badge := side_badge(theirs):
        e.set_thumbnail(url=badge)
    notes = [
        *(["★ best attack on each base"] if battle else []),
        *(["HERO = hero levels added up"] if heroes is not None else []),
    ]
    if notes:
        e.set_footer(text=SEP.join(notes))
    return e


def _stars_on(war: Any, defender: Any) -> str:
    """The best attack on ``defender``'s base as text stars (☆☆☆ for a 0-star hit), blank when
    nobody has attacked it."""
    best: int | None = None
    for a in getattr(war, "attacks", None) or []:
        if a.defender_tag == defender.tag:
            best = max(best or 0, a.stars)
    return "" if best is None else text_stars(best)


def matchup_embed(
    war: Any, clan_tag: str, color: discord.Color, *, label: str | None = None, heroes: Mapping[str, int]
) -> discord.Embed:
    """Each map position, ours against theirs: Town Hall and hero levels added up on both sides
    and the gap between them, so mismatches stand out (only the Town Halls when no hero level could
    be read). Above the table, each side's hero total and how far ahead or behind we are (when every
    player's levels are known)."""
    ours, theirs = war_sides(war, clan_tag)
    rows: list[tuple[object, ...]] = []
    for i, (a, b) in enumerate(zip_longest(_by_position(ours), _by_position(theirs)), 1):
        ha = heroes.get(a.tag) if a else None
        hb = heroes.get(b.tag) if b else None
        gap = MISSING if ha is None or hb is None else f"{ha - hb:+d}" if ha != hb else "0"
        rows.append(
            (
                i,
                _th(a.town_hall) if a else MISSING,
                MISSING if ha is None else ha,
                "vs",
                _th(b.town_hall) if b else MISSING,
                MISSING if hb is None else hb,
                gap,
            )
        )
    ta, tb = hero_total(heroes, ours.members), hero_total(heroes, theirs.members)
    lines = [
        _side_head(ICONS["clan"], ours, total=ta),
        _side_head(ICONS["war"], theirs, total=tb),
    ]
    if not heroes:
        lines.append("Hero levels couldn't be read right now. Try 🔄 in a moment.")
    elif ta is not None and tb is not None:
        if ta == tb:
            lines.append("Even on hero levels")
        else:
            way = "ahead" if ta > tb else "behind"
            lines.append(_join(arrow("up" if ta > tb else "down"), f"**{abs(ta - tb):,}** hero levels {way}"))
    headers: tuple[str, ...] = ("#", "TH", "HERO", "", "TH", "HERO", "GAP")
    if not heroes:  # three columns of dashes
        rows, headers = [(i, a, vs, b) for i, a, _, vs, b, *_ in rows], ("#", "TH", "", "TH")
    table = rank_table(rows, headers, named=False, limit=DESCRIPTION_LIMIT - 400)
    label = label or ("CWL" if getattr(war, "is_cwl", False) else "War")
    e = discord.Embed(
        title=_cut(f"{label} matchup vs {escape(theirs.name)}", 256),
        url=clan_link(theirs.tag) if getattr(theirs, "tag", None) else None,
        description="\n".join([*lines, table]),
        color=color,
    )
    clan_author(e, ours.name, ours.tag, side_badge(ours))
    if badge := side_badge(theirs):
        e.set_thumbnail(url=badge)
    side = f"{shown_name(ours.name, ours.tag)}{ON_THE_LEFT}"
    e.set_footer(text=f"{side} · GAP = our hero levels minus theirs" if heroes else side)
    return e


def attacks_embed(
    war: Any,
    clan_tag: str,
    color: discord.Color,
    *,
    label: str | None = None,
    outside: Collection[str] = (),
) -> discord.Embed:
    """Our attacks in a war, by map position: the stars (as text), destruction and the enemy base
    hit, name last. Above them the timer, attacks used and how many took three, two, one and no
    stars; under them everybody who's still to attack (on battle day) or missed (once it's over),
    by how many attacks, those ``outside`` the clan marked. Our clan as the author, the opponent's
    badge as the thumbnail."""
    ours, theirs = war_sides(war, clan_tag)
    state = state_value(war)
    is_cwl = bool(getattr(war, "is_cwl", False))
    per = getattr(war, "attacks_per_member", None) or (1 if is_cwl else 2)
    label = label or ("CWL" if is_cwl else "War")
    e = discord.Embed(
        title=_cut(f"{label} attacks vs {escape(theirs.name)}", 256),
        url=clan_link(theirs.tag) if getattr(theirs, "tag", None) else None,
        color=color,
    )
    clan_author(e, ours.name, ours.tag, side_badge(ours))
    badge = side_badge(theirs)
    if badge:
        e.set_thumbnail(url=badge)
    if state == "preparation":
        e.description = (
            f"**Preparation day** · battle day starts {ts(_when(war.start_time))}\nNo attacks yet."
        )
        return e
    our_pos, their_pos = war_ranks(ours.members), war_ranks(theirs.members)
    names = {m.tag: m.name for m in ours.members}
    made = sorted(
        (a for a in getattr(war, "attacks", None) or [] if a.attacker_tag in our_pos),
        key=lambda a: (our_pos[a.attacker_tag], getattr(a, "order", None) or 0),
    )
    battle, unseen = state == "inWar", getattr(war, "end_unseen", False)
    counted = getattr(ours, "attacks_used", None)
    room = PHONE_POINTS - (BADGE_POINTS if badge else 0)
    head = [
        f"**Battle day** · ends {ts(_when(war.end_time))}"
        if battle
        else f"**Ended** {ts(_when(war.end_time))}",
        *attacks_used_rows(
            [a.stars for a in made], war.team_size * per, counted, end_unseen=unseen, room=room
        ),
    ]
    members = [
        {"tag": m.tag, "name": m.name, "map_position": our_pos[m.tag], "town_hall": m.town_hall}
        for m in ours.members
    ]
    left = remaining_attacks(members, [{"attacker_tag": a.attacker_tag} for a in made], per)
    if not getattr(war, "all_seen", True):
        head.append(cant_tell_line(end_unseen=unseen))
        left = []
    elif not left:
        head.append(f"{ICONS['done']} {'Everyone has attacked.' if battle else 'No missed attacks.'}")
    text, groups = "\n".join(head), []
    for n, lines in _by_attacks_left(left, outside, ended=not battle):
        what = f"{plural(n, 'attack')} {'left' if battle else 'missed'}"
        if per == 1:
            what = "Still to attack" if battle else "Missed"
        groups.append((f"**{what} ({len(lines)})**", lines))
    if made:
        e.set_footer(text="BASE = the enemy base attacked (its map position)")
        rows = [
            [
                our_pos[a.attacker_tag],
                text_stars(a.stars),
                f"{a.destruction:.0f}%",
                their_pos.get(a.defender_tag, MISSING),
                names[a.attacker_tag],
            ]
            for a in made
        ]
        below = sum(len(line) + 1 for title, lines in groups for line in ("", title, *lines))
        # The names below always fit: rows of the table give way to them.
        limit = min(DESCRIPTION_LIMIT, EMBED_LIMIT - NOTICE_ROOM - len(e) - below) - len(text) - 8
        text += "\n" + rank_table(rows, ["#", "★", "DEST", "BASE", "NAME"], limit=limit, left=(1,))
    fill_sections(e, [(text, []), *groups])
    return e


def still_to_attack_line(
    round_no: int,
    end_time: str | None,
    left: Sequence[tuple[Mapping[str, Any], int]],
    outside: Collection[str] = (),
) -> str:
    """``⏱️ **Round 3** ends in 2 hours · still to attack: **6.** Sam`` (the first ten, those
    ``outside`` the clan marked, then how many more), or ``· everyone has attacked``."""
    ends = f" ends {ts(end_time)}" if end_time else ""
    head = _join(ICONS["time"], f"**Round {round_no}**{ends}" if round_no else f"This round{ends}")
    if not left:
        return f"{head} · everyone has attacked"
    names = ", ".join(
        f"**{m['map_position']}.** {escape(m['name'])}"
        + (outside_note(ended=False, brackets=True) if m.get("tag") in outside else "")
        for m, _ in left[:10]
    )
    more = f" and {len(left) - 10} more" if len(left) > 10 else ""
    return f"{head} · still to attack: {names}{more}"


BADGE_POINTS = 96  # what the opponent's badge takes from the text beside it on a phone, in points


def attacks_used_rows(
    stars: Sequence[int],
    total: int,
    counted: int | None = None,
    *,
    end_unseen: bool = False,
    room: float = PHONE_POINTS,
) -> list[str]:
    """``⚔️ **14**/15 attacks used``: the attacks made (``stars``, one per attack) out of ``total``;
    when the war itself ``counted`` more, its count, and how many of them the bot saw. ``end_unseen``:
    only how many it saw, as more may have followed. Below it ``★★★ **10** · ★★ **4**``, how many took
    three, two, one and no stars: in two rows when one is wider than the ``room`` for text on a phone,
    which would part the stars from their number."""
    counts, made = Counter(stars), max(counted or 0, len(stars))
    if end_unseen:
        used = f"{ICONS['war']} {bold_count(len(stars), 'attack')} seen"
    else:
        used = f"{ICONS['war']} **{made}**/{total} attacks used"
        if made > len(stars):
            used += f", the bot saw **{len(stars)}** of them"
    kinds = [f"{war_stars(n)} **{counts[n]}**" for n in (3, 2, 1, 0) if counts[n]]
    rows = [SEP.join(kinds)]
    if row_width(rows[0]) > room:
        rows = [SEP.join(kinds[:2]), SEP.join(kinds[2:])]
    return [used, *(row for row in rows if row)]


def cant_tell_line(*, end_unseen: bool = False) -> str:
    """In place of who missed, for an ended war with attacks the bot didn't see (or may not have)."""
    what = "the end of" if end_unseen else "every attack in"
    return f"{ICONS['warning']} The bot didn't see {what} this war, so it can't tell who missed."


# About the score of a war that ended unseen (``repos.war.end_unseen``).
LAST_SCORE_SEEN = "The bot didn't see the end: this is the last score it saw."


def last_score_line() -> str:
    """Over the score of a war that ended unseen."""
    return f"{ICONS['warning']} {LAST_SCORE_SEEN}"


BEFORE_BATTLE_DAY = "Nobody can attack until battle day starts."
# Nothing is left in the wars the bot sees, and there's one it can't see.
NOTHING_SEEN_LEFT = "Nothing left that I can see."


def _timer(state: str | None, start: Any, end: Any) -> str:
    """``battle day starts <t:…:R>``, ``ends …`` or ``ended …``."""
    if state == "preparation":
        return f"battle day starts {ts(start)}"
    return f"{'ends' if state == 'inWar' else 'ended'} {ts(end)}"


def _by_attacks_left(
    left: Sequence[tuple[Mapping[str, Any], int]],
    outside: Collection[str],
    mentions: Mapping[str, int] | None = None,
    *,
    ended: bool,
) -> list[tuple[int, list[str]]]:
    """The players who still have attacks (who missed them, once the war has ``ended``) by how many,
    most first: map position, Town Hall icon, name, their Discord user when ``mentions`` has them, and
    a note on those ``outside`` the clan."""
    groups: dict[int, list[str]] = {}
    for m, n in left:
        user = f"<@{mentions[m['tag']]}>" if mentions and m["tag"] in mentions else ""
        who = escape(m["name"], m["tag"])
        line = _join(f"**{m['map_position']}.**", th_icon(m.get("town_hall")), who, user)
        groups.setdefault(n, []).append(line + (outside_note(ended=ended) if m["tag"] in outside else ""))
    return sorted(groups.items(), reverse=True)


def _who_is_left(
    head: list[str],
    state: str,
    left: Sequence[tuple[Mapping[str, Any], int]],
    mentions: Mapping[str, int],
    outside: Collection[str] = (),
) -> list[tuple[str, list[str]]]:
    """The sections under a /war remaining head: nobody before battle day; on battle day who still
    has attacks, once it's over who missed, grouped by how many."""
    missed = state == "warEnded"
    word = "missed" if missed else "left"
    if state == "preparation":
        head.append(BEFORE_BATTLE_DAY)
        return [("\n".join(head), [])]
    if not left:
        done = "No missed attacks." if missed else "Everyone has used all their attacks."
        head.append(f"{arrow('up')} {done}")
        return [("\n".join(head), [])]
    total = sum(n for _, n in left)
    icon = arrow("down") if missed else ICONS["time"]
    gone = outside_count(sum(m["tag"] in outside for m, _ in left), ended=missed)
    head.append(f"{icon} {bold_count(total, 'attack')} {word} · {bold_count(len(left), 'player')}{gone}")
    groups = _by_attacks_left(left, outside, mentions, ended=missed)
    return [("\n".join(head), []), *((f"**{plural(n, 'attack')} {word}**", lines) for n, lines in groups)]


def remaining_embed(
    e: discord.Embed,
    war: Any,
    clan_tag: str,
    left: Sequence[tuple[Mapping[str, Any], int]],
    mentions: Mapping[str, int] | None = None,
    *,
    label: str | None = None,
    outside: Collection[str] = (),
) -> discord.Embed:
    """Fill ``e`` with who still has attacks in a live war (who missed, once it has ended): the war
    and its timer, the attacks used and their stars, then the players grouped by attacks left.
    ``left``: (member with tag/name/map_position/town_hall, attacks left); ``outside``: the tags of
    those outside the clan."""
    ours, theirs = war_sides(war, clan_tag)
    is_cwl = bool(getattr(war, "is_cwl", False))
    per = getattr(war, "attacks_per_member", None) or (1 if is_cwl else 2)
    label = label or ("CWL" if is_cwl else "War")
    state, unseen = state_value(war), getattr(war, "end_unseen", False)
    when = _timer(state, _when(war.start_time), _when(war.end_time))
    head = [f"{label} vs **{escape(theirs.name)}** · {when}"]
    if state != "preparation":
        our_tags = {m.tag for m in ours.members}
        stars = [a.stars for a in getattr(war, "attacks", None) or [] if a.attacker_tag in our_tags]
        counted = getattr(ours, "attacks_used", None)
        head += attacks_used_rows(stars, war.team_size * per, counted, end_unseen=unseen)
    if getattr(war, "all_seen", True):
        sections = _who_is_left(head, state, left, mentions or {}, outside)
    else:
        sections = [("\n".join([*head, cant_tell_line(end_unseen=unseen)]), [])]
    set_clan(e, ours.name, ours.tag, side_badge(ours))
    fill_sections(e, sections)
    return e


def stored_remaining_embed(
    e: discord.Embed,
    war: Mapping[str, Any],
    left: Sequence[tuple[Mapping[str, Any], int]],
    stars: Sequence[int],
    outside: Collection[str] = (),
) -> discord.Embed:
    """/war remaining for a stored war (a wars row with ``all_seen``): the war, when it ended (or
    its timer), the attacks used, then who missed (or is left; those ``outside`` the clan marked),
    unless the bot didn't see every attack, when it can't tell."""
    state = war.get("state") or "warEnded"
    when = _timer(state, war.get("start_time"), war.get("end_time"))
    head = [f"{war_label(war)} vs **{escape(war.get('opponent_name'))}** · {when}"]
    per = attacks_per(war)
    if state != "preparation":
        total = (war.get("team_size") or 0) * per
        head += attacks_used_rows(stars, total, war.get("clan_attacks"), end_unseen=end_unseen(war))
    if state == "warEnded" and not war.get("all_seen"):
        head.append(cant_tell_line(end_unseen=end_unseen(war)))
        sections: list[tuple[str, list[str]]] = [("\n".join(head), [])]
    else:
        sections = _who_is_left(head, state, left, {}, outside)
    set_clan(e, war.get("clan_name"), war.get("clan_tag"), war.get("clan_badge_url"))
    fill_sections(e, sections)
    return e


def war_choice_name(war: Mapping[str, Any], *, with_clan: bool = False) -> str:
    """A stored war in /war remaining's list: ``CWL round 3 vs Rivals · ended Dec 6`` (``· in
    preparation`` or ``· on now`` before that), with the clan when the list mixes clans. At most
    100 characters."""
    when = {"preparation": "in preparation", "inWar": "on now"}.get(war.get("state") or "")
    if when is None:
        end = _parse_iso(war.get("end_time"))
        when = f"ended {end:%b} {end.day}" if end else "ended"
    clan = war.get("clan_name") if with_clan else None
    tail = SEP.join([when, *([shown_name(clan, war.get("clan_tag") or MISSING)] if clan else [])])
    head = f"{war_label(war)} vs {shown_name(war.get('opponent_name'), war.get('opponent_tag') or MISSING)}"
    return f"{_cut(head, 100 - len(SEP) - len(tail))}{SEP}{tail}"


def _parse_iso(raw: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


@dataclass
class AccountWar:
    """One account in /war remaining player/user: where it's at war and how many attacks it has
    left. ``state``: left (battle day, attacks left), prep, done (all used), over (the war has
    ended), out (not attacking: ``why`` says why), unseen (the bot can't see its war: ``why``)."""

    tag: str
    name: str | None = None
    town_hall: int | None = None
    clan_tag: str | None = None
    clan: str | None = None
    state: str = "out"
    left: int = 0  # once it's over: missed, as far as the bot saw every attack
    position: int | None = None
    war: str = ""  # the line above the war's accounts (``account_war_line``)
    why: str = ""
    stored: bool = False  # as the bot last saw it: the game couldn't be asked


ACCOUNT_SECTIONS = (
    ("left", "Attacks left"),
    ("prep", "Battle day not started"),
    ("done", "All attacks used"),
    ("over", "War over"),
    ("out", "Not attacking"),
    ("unseen", "Couldn't be read"),
)


def account_war_line(war: Any, clan_tag: str, clan: str | None, round_no: int | None = None) -> str:
    """A war above its accounts: ``Us vs **Rivals** · CWL round 2 · ends <t:…:R>``, and below that, once
    it's over, that the bot can't tell who missed, if it can't. ``round_no``: the CWL round, when the war
    itself doesn't say."""
    _, theirs = war_sides(war, clan_tag)
    line = [f"{escape(clan)} vs **{escape(theirs.name)}**"]
    if getattr(war, "is_cwl", False):
        round_no = round_no or cwl_round(war)
        line.append(f"CWL round {round_no}" if round_no else "CWL")
    line.append(_timer(state_value(war), _when(war.start_time), _when(war.end_time)))
    if getattr(war, "all_seen", True):
        return SEP.join(line)
    return f"{SEP.join(line)}\n{cant_tell_line(end_unseen=getattr(war, 'end_unseen', False))}"


def _account_line(a: AccountWar) -> str:
    who = _join(f"**{a.position}.**" if a.position else "", th_icon(a.town_hall), escape(a.name, a.tag))
    if a.why:
        return SEP.join([who, *([escape(a.clan)] if a.clan else []), a.why])
    if a.state == "left":
        return f"{who}{SEP}**{a.left}** left"
    return f"{who}{SEP}{arrow('down')} missed **{a.left}**" if a.state == "over" and a.left else who


def accounts_remaining_embed(
    e: discord.Embed, accounts: Sequence[AccountWar], user_id: int | None = None
) -> discord.Embed:
    """Fill ``e`` with a player's (or a user's) accounts: the attacks they have left, then each
    account under what it's doing (attacks left, battle day not started, all used, war over, not
    attacking, couldn't be read), below the war it's in, with its position and Town Hall. The first
    line only speaks for wars the bot can see right now."""
    head = [f"Accounts of <@{user_id}>"] if user_id else []
    left = [a for a in accounts if a.state == "left"]
    if left:
        total = sum(a.left for a in left)
        head.append(
            f"{ICONS['time']} {bold_count(total, 'attack')} left across {bold_count(len(left), 'account')}"
        )
    elif any(a.state == "unseen" or (a.stored and a.state in ("over", "out")) for a in accounts):
        head.append(NOTHING_SEEN_LEFT)
    elif any(a.state == "done" for a in accounts):
        head.append(f"{arrow('up')} No attacks left on battle day.")
    elif any(a.state == "prep" for a in accounts):
        head.append(BEFORE_BATTLE_DAY)
    else:
        head.append("No account is in a war right now.")
    sections = [("\n".join(head), [])]
    for state, title in ACCOUNT_SECTIONS:
        wars: dict[str, list[AccountWar]] = {}
        for a in accounts:
            if a.state == state:
                wars.setdefault(a.war, []).append(a)
        for i, (war, players) in enumerate(wars.items()):
            above = [*([f"**{title}**"] if i == 0 else []), *([war] if war else [])]
            players.sort(key=lambda a: a.position or 0)
            sections.append(("\n".join(above), [_account_line(a) for a in players]))
    fill_sections(e, sections)
    return e


def _destruction(share: float) -> str:
    """``98.2%``, and ``100%`` only when nothing is left (99.96 isn't)."""
    return "100%" if share >= 100 else f"{min(share, 99.9):.1f}%"


def war_log_field(entry: Any) -> tuple[str, str]:
    """A war log entry as a field: the result (green up / red down) and the opponent in the name;
    both clans' stars and destruction (ours first) and when it ended in the value, short enough for
    one row on a phone. A CWL entry has no opponent: just the season's stars."""
    end = ts(_when(getattr(entry, "end_time", None)))
    if getattr(entry, "is_league_entry", False):
        return f"{ICONS['cwl']} Clan War League", f"{star_icon()} **{entry.clan.stars}** stars · {end}"
    res = str(getattr(entry.result, "value", entry.result) or "")
    size = f"{entry.team_size} vs {entry.team_size}"
    name = _join(
        result_arrow(res), f"{RESULT_WORDS.get(res, 'War')} vs {escape(entry.opponent.name)} ({size})"
    )
    c, o = entry.clan, entry.opponent
    destruction = f"**{_destruction(c.destruction)}** – {_destruction(o.destruction)}"
    return name, f"{star_icon()} **{c.stars}** – {o.stars} · {destruction} · {end}"


def war_log_embed(e: discord.Embed, entries: Sequence[Any]) -> discord.Embed:
    """Fill ``e`` with a field per war log entry (newest first), as many as fit."""
    fields = [war_log_field(x) for x in entries]
    shown = add_fields(e, fields)
    if not fields:
        e.description = "No wars in the log."
    elif shown < len(fields):
        e.set_footer(text=f"Showing the latest {shown} of {len(fields)}")
    return e


AN_OUTSIDER = "somebody who isn't in this server"


def _claim_line(
    claim: Mapping[str, Any],
    enemy: Mapping[str, Any] | None,
    name: str | None,
    stars: str,
    note_width: int,
    over: bool,
) -> str:
    """``**3.** <th17> Zed ★★☆ → **Bob** @bob · _their note_ · free again``: the base with the ``stars`` we
    took (empty before its first attack), then who attacks it (without a user who isn't in the server).
    ``over``: they won't any more."""
    base = MISSING
    if enemy:
        base = _join(th_icon(enemy.get("town_hall")), escape(enemy["name"], enemy["player_tag"]))
    who = f"**{escape(name, claim['player_tag'])}**" if claim["player_tag"] else ""
    user = f"<@{claim['user_id']}>" if claim["user_id"] else "" if who else AN_OUTSIDER
    note = plain_text(clip(claim["note"] or "", note_width))
    parts = [_join(f"**{claim['position']}.**", base, stars, "→", who, user), f"_{note}_" if note else ""]
    return SEP.join(p for p in [*parts, "free again" if over else ""] if p)


def calls_embed(
    e: discord.Embed,
    war: Mapping[str, Any],
    callers: Sequence[Mapping[str, Any]],
    enemies: Mapping[int, Mapping[str, Any]],
    best: Mapping[str, int],
    names: Mapping[str, str],
    over: Collection[int] = (),
) -> discord.Embed:
    """Fill ``e`` with the claimed enemy bases by map position: the base (Town Hall icon and
    name) with the best stars we took on it, then who claimed it and their note; below them, in one
    line, those that have three stars. ``war`` is a wars row with our clan's name and badge; ``enemies``
    their members by map position; ``best`` our best stars by defender tag, for the bases we attacked;
    ``over`` the positions whose claim is over (``claim_over``)."""
    opp = war.get("opponent_name")
    e.title = _cut(f"{war_label(war)} calls" + (f" vs {escape(opp)}" if opp else ""), 256)
    e.url = clan_link(war["opponent_tag"]) if war.get("opponent_tag") else None
    if war.get("opponent_badge_url"):
        e.set_thumbnail(url=war["opponent_badge_url"])
    stars = {n: best.get(m["player_tag"]) for n, m in enemies.items()}
    done = [str(c["position"]) for c in callers if stars.get(c["position"]) == 3]
    todo = [c for c in callers if stars.get(c["position"]) != 3]
    if war.get("team_size"):
        claimed = len(callers) - sum(c["position"] in over for c in todo)
        e.set_footer(text=f"{claimed} of {war['team_size']} bases claimed")
    set_clan(e, war.get("clan_name"), war["clan_tag"], war.get("clan_badge_url"))
    if not callers:
        e.description = "No bases claimed yet. Use `/caller assign`."
        return e

    finished = [f"{war_stars(3)} already: {', '.join(done)}"] if done else []
    room = EMBED_LIMIT - NOTICE_ROOM - len(e) - len("".join(finished)) - 10
    lines: list[str] = []
    # Everybody finds their claim, also in a war of 50: before one is left out, the stars are the small
    # ones of the tables, and the notes are cut as far as it takes.
    for icons, note_width in ((war_stars, 200), *((text_stars, width) for width in range(200, -1, -10))):
        lines = [
            _claim_line(
                c,
                enemies.get(n := c["position"]),
                names.get(c["player_tag"]),
                "" if stars.get(n) is None else icons(stars[n]),
                note_width,
                n in over,
            )
            for c in todo
        ]
        if len("\n".join(lines)) <= room:
            break
    fill_sections(e, [(rows[0], rows[1:]) for rows in (lines, finished) if rows])
    return e


# ------------------------------------------------------------------ /war history


def history_embed(
    name: str,
    period: Period,
    h: PlayerWarHistory,
    color: discord.Color,
    *,
    accounts: Mapping[str, str],
    tag: str | None = None,
    kind_label: str = DEFAULT_TYPE_LABEL,
) -> discord.Embed:
    """A player's (or a user's accounts') war record: "Name (#TAG)" linked to the profile as the
    title (without a ``tag``: ``name``, as it's given), offense and defense side by side, the
    three-star rate, then the latest attacks (:func:`recent_fields`) of the ``accounts`` (their names by
    tag). One sentence without a war. A period that began before the first war on record says so."""

    def average(text: str, n: int) -> str:
        """``text`` in bold, a dash for the average of nothing: a zero would read as a bad result."""
        return f"**{text if n else '–'}**"

    o, d = h.offense, h.defense
    text = f"{ICONS['war']} **War history**"
    if h.wars:
        text = SEP.join((text, kind_label, period.label, bold_count(h.wars, "war")))
    else:
        text += f"\n{no_history_text(kind_label, period.reach)}"
    if h.first and h.first > period.window.start:
        text += f"\n-# First war on record: {ts(h.first, 'D')}"
    e = discord.Embed(
        title=_cut(name_and_tag(name, tag) if tag else name, 256),
        url=player_link(tag) if tag else None,
        description=text,
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    if not h.wars:
        return e
    offense = [f"{ICONS['war']} {bold_count(o.attacks, 'attack')}"]
    if o.missed:
        offense.append(f"{arrow('down')} **{o.missed}** missed")
    offense += [
        f"{star_icon()} {average(f'{o.avg_stars:.2f}', o.attacks)} avg stars",
        f"{average(f'{o.avg_destruction:.1f}%', o.attacks)} avg destruction",
    ]
    e.add_field(name="Offense", value="\n".join(offense))
    defense = [
        f"{ICONS['defense']} attacked {bold_count(d.defenses, 'time')}",
        f"{average(pct(d.hold_rate), d.defenses)} held, not tripled",
        f"{star_icon()} {average(f'{d.avg_stars:.2f}', d.defenses)} avg stars allowed",
    ]
    e.add_field(name="Defense", value="\n".join(defense))
    if o.attacks:
        e.add_field(name="Three-star rate", value=triple_rate_lines(o), inline=False)
    add_fields(e, recent_fields(h.recent, accounts))
    silver = EMOJIS.get("ui_star_old")
    if silver and any(war_stars(a["stars"], a["new_stars"]).startswith(silver) for a in h.recent):
        e.set_footer(text=SILVER_STAR)
    return e


def no_history_text(kind_label: str, reach: str) -> str:
    """``No regular wars or CWL recorded in the last 90 days.``, for the war type and the time picked
    (a :class:`Period`'s ``reach``)."""
    wars = {DEFAULT_TYPE_LABEL: "regular wars or CWL", "All wars": "wars", "CWL": "CWL wars"}.get(
        kind_label, kind_label.lower()
    )
    return f"No {wars} recorded {reach}."


def triple_rate_lines(o: AttackSummary) -> str:
    """The share of attacks that took three stars: overall, as the first attack on a base, and against a
    higher, the same and a lower Town Hall. What all of the attacks were, or none, has no line."""
    lines = [f"{war_stars(3)} **{pct(o.triple_rate)}** of all attacks ({o.triples}/{o.attacks})"]
    for text, (n, triples) in (
        ("as the first attack on a base", (o.fresh, o.fresh_triples)),
        ("against a higher Town Hall", o.buckets["up"]),
        ("against the same Town Hall", o.buckets["even"]),
        ("against a lower Town Hall", o.buckets["down"]),
    ):
        if 0 < n < o.attacks:
            lines.append(f"**{pct(triples / n)}** {text} ({triples}/{n})")
    return "\n".join(lines)


SILVER_STAR = "Silver star = already won by an earlier attack"


def recent_fields(recent: Sequence[Mapping[str, Any]], accounts: Mapping[str, str]) -> list[tuple[str, str]]:
    """The latest attacks, newest first, as fields (name, text) by war. The list is only divided between
    two wars; one that's too long for a field by itself between two accounts, its heading on top again."""
    blocks: list[str] = []
    for heading, *made in shorten_icons(_recent_wars(recent, accounts), FIELD_LIMIT):
        parts = chunk_blocks(made, FIELD_LIMIT - len(heading) - 1, "\n")
        blocks += ["\n".join([heading, *part]) for part in parts]
    fields: list[tuple[str, str]] = []
    name = war_above = ""
    for part in chunk_blocks(blocks, FIELD_LIMIT, "\n"):
        first, last = (block.partition("\n")[0] for block in (part[0], part[-1]))
        if first != war_above:
            name = "Earlier attacks" if fields else "Recent attacks"
        again = any(name == used for used, _ in fields)
        fields.append((f"{name} (cont.)" if again else name, "\n".join(part)))
        war_above = last
    return fields


def _recent_wars(recent: Sequence[Mapping[str, Any]], accounts: Mapping[str, str]) -> list[list[str]]:
    """The wars of these attacks: each one's heading, ``vs Rivals · 4 days ago`` (and CWL), then a text
    for each account that attacked there. With several accounts the name stands in front of a single
    attack, or above them when they don't fit a phone side by side."""
    players = [{"player_tag": tag, "name": name} for tag, name in accounts.items()]
    same = same_names(players)
    by_war: dict[int, list[Mapping[str, Any]]] = {}
    for a in recent:
        by_war.setdefault(a["war_id"], []).append(a)
    wars = []
    for attacks in by_war.values():
        war = attacks[0]
        kind = ["CWL"] if war["war_type"] == "cwl" else []
        began = ts(war["start_time"] or war["preparation_start"])
        texts = [SEP.join([f"vs {escape(war['opponent_name'])}", began, *kind])]
        in_order = sorted(attacks, key=lambda a: a["attack_order"])
        for player in players:
            made = [_attack_text(a) for a in in_order if a["attacker_tag"] == player["player_tag"]]
            if not made:
                continue
            text = " ".join(made)
            if len(players) > 1:
                who = f"**{listed(player, same)}**"
                beside = len(made) == 1 and row_width(f"{who} {text}") <= PHONE_POINTS
                text = f"{who} {text}" if beside else f"{who}\n{text}"
            texts.append(text)
        wars.append(texts)
    return wars


def _attack_text(a: Mapping[str, Any]) -> str:
    """The stars (silver = already taken, gold = new), the destruction and the attacked Town Hall, with
    no-break spaces: a line that's too long breaks between two attacks."""
    stars = war_stars(a["stars"], a["new_stars"])
    return "\u00a0".join((stars, f"**{a['destruction']:.0f}%**", th_text(a["defender_th"])))


# ------------------------------------------------------------------ /stats rankings

PER_PAGE = 50  # players in a /stats table: as many as a clan can have
# What stands in the column before the name, and how to read it.
STATS_KEYS = {"attacks": "3★ = triples / attacks", "defense": "HELD = not tripled / times attacked"}


def _player_table(
    rows: Sequence[tuple[str, Any]],
    names: Mapping[str, str],
    column: str,
    count: Callable[[Any], tuple[int, int]],
    first: int,
    limit: int,
    tails: Sequence[str],
) -> str:
    """A ranking by a rate, a dash for whoever has none. ``count``: how many of how many it's made of."""
    data = []
    for place, (tag, s) in enumerate(rows, first):
        part, total = count(s)
        rate = pct(part / total) if total else MISSING
        data.append((place, _th(s.town_hall), rate, f"{part}/{total}", shown_name(names.get(tag), tag)))
    return phone_table(data, ("#", "TH", "RATE", column, "NAME"), limit=limit, tails=tails)


def attack_rank_table(
    rows: Sequence[tuple[str, AttackSummary]],
    names: Mapping[str, str],
    *,
    first: int = 1,
    limit: int = DESCRIPTION_LIMIT - 200,
    tails: Sequence[str] = (),
) -> str:
    """RATE is the 3★ rate (a dash for who never attacked), 3★ is triples / attacks. ``first``: the place
    of the first row, ``tails``: what stands behind the names (``name_marks``)."""
    return _player_table(rows, names, "3★", lambda s: (s.triples, s.attacks), first, limit, tails)


def defense_rank_table(
    rows: Sequence[tuple[str, DefenseSummary]],
    names: Mapping[str, str],
    *,
    first: int = 1,
    limit: int = DESCRIPTION_LIMIT - 200,
    tails: Sequence[str] = (),
) -> str:
    """As :func:`attack_rank_table`: RATE is the share of defenses held (not tripled), HELD is held /
    times attacked."""

    def held(s: DefenseSummary) -> tuple[int, int]:
        return s.defenses - s.triples_allowed, s.defenses

    return _player_table(rows, names, "HELD", held, first, limit, tails)


def attack_totals(rows: Sequence[tuple[str, AttackSummary]]) -> str:
    """Across all players: attacks and missed, then the three-star rate and average stars."""
    hits = sum(s.attacks for _, s in rows)
    triples = sum(s.triples for _, s in rows)
    star_total = sum(s.stars for _, s in rows)
    missed = sum(s.missed for _, s in rows)
    lines = [
        _join(
            ICONS["war"],
            bold_count(hits, "attack"),
            f"· {arrow('down')} **{missed}** missed" if missed else "",
        )
    ]
    if hits:
        lines.append(
            f"{war_stars(3)} **{triples / hits * 100:.1f}%** tripled"
            f" · {star_icon()} **{star_total / hits:.2f}** avg stars"
        )
    return "\n".join(lines)


NEVER_ATTACKED_NAMES = 5


def never_attacked_line(
    idle: Sequence[tuple[Mapping[str, Any], AttackSummary]],
    same: Collection[str] = (),
    town_hall: int | None = None,
) -> tuple[str, list[Mapping[str, Any]]]:
    """``▼ **6** players never attacked (**28** of the missed attacks): Bob **10**, Cy\\* **6**``, the
    most missed first, for those the table under the totals stops before; and the players it names, for
    the :func:`left_note`. The players as for :func:`listed` and :func:`name_marks`. ``town_hall``: the
    one picked, as they may have attacked at another."""
    worst = sorted(idle, key=lambda x: (-x[1].missed, listed(x[0], same).casefold()))
    names = []
    for player, s in worst[:NEVER_ATTACKED_NAMES]:
        star = f"\\{LEFT_MARK}" * bool(player.get("gone"))
        # A no-break space, so that a phone doesn't put a number in front of the next name.
        names.append(f"{listed(player, same)}{star}\u00a0**{s.missed}**")
    at = f" at TH{town_hall}" if town_hall else ""
    more = f" and {len(worst) - NEVER_ATTACKED_NAMES} more" if len(worst) > NEVER_ATTACKED_NAMES else ""
    line = (
        f"{arrow('down')} {bold_count(len(worst), 'player')} never attacked{at} "
        f"(**{sum(s.missed for _, s in worst)}** of the missed attacks): {', '.join(names)}{more}"
    )
    return line, [player for player, _ in worst[:NEVER_ATTACKED_NAMES]]


def defense_totals(rows: Sequence[tuple[str, DefenseSummary]]) -> str:
    """Across the ranked players: defenses, the hold rate and average stars allowed, below each other as
    in :func:`history_embed` (side by side the last two are too wide for a phone)."""
    n = sum(s.defenses for _, s in rows)
    tripled = sum(s.triples_allowed for _, s in rows)
    star_total = sum(s.stars_allowed for _, s in rows)
    lines = [f"{ICONS['defense']} {bold_count(n, 'defense')}"]
    if n:
        lines += [
            f"**{(n - tripled) / n * 100:.1f}%** held, not tripled",
            f"{star_icon()} **{star_total / n:.2f}** avg stars allowed",
        ]
    return "\n".join(lines)


def stats_footer(
    war_type: str,
    period: str,
    wars: int,
    town_hall: int | None = None,
    *,
    least: int = 0,
    key: str = "",
    players: str = "",
) -> str:
    """``3★ = triples / attacks · Regular wars · TH16 · last 30 days · 12 wars · at least 5 attacks``.
    ``war_type``: its label, ``least``: the minimum that was picked, ``key``: one of :data:`STATS_KEYS`,
    ``players``: how many of them there are, and on which page this is, when they don't fit on one."""
    parts = (
        key,
        war_type,
        f"TH{town_hall}" if town_hall else "",
        period,
        plural(wars, "war"),
        f"at least {plural(least, 'attack')}" if least else "",
        players,
    )
    return SEP.join(p for p in parts if p)


# ------------------------------------------------------------------ CWL season tables


def cwl_season_label(season: str | None) -> str:
    """``2026-11`` -> ``Nov 2026``."""
    try:
        return datetime.strptime(season or "", "%Y-%m").strftime("%b %Y")
    except ValueError:
        return season or MISSING


def recorded_rounds_text(rounds: Sequence[Mapping[str, Any]], *, over: bool, total: int | None = None) -> str:
    """``Only rounds 4–7 of 7 recorded`` when some of a CWL's rounds aren't stored
    (:func:`~clashhero.repos.war.recorded_rounds`), else nothing."""
    stored, missing = recorded_rounds(rounds, over=over, total=total)
    if not missing:
        return ""
    runs: list[list[int]] = []
    for n in stored:
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    *first, last = [f"{r[0]}–{r[-1]}" if len(r) > 1 else str(r[0]) for r in runs]
    which = f"{', '.join(first)} and {last}" if first else last
    return f"Only round{'s' if len(stored) > 1 else ''} {which} of {len(stored) + len(missing)} recorded"


def cwl_member_table(rows: Sequence[CWLMemberStats]) -> str:
    """Season table in the order given (stars, then destruction): total stars, total destruction,
    attacks / rounds in the lineup, Town Hall, name."""
    data = _rows(rows, lambda m: m.stars, lambda m: f"{m.destruction:.0f}%", _hits)
    return phone_table(data, ["#", "★", "DEST", "HIT", "TH", "NAME"])


def cwl_attacks_summary(rows: Sequence[CWLMemberStats]) -> str:
    """``⚔️ **95**/105 attacks used · ▼ **3** missed`` across the clan's season."""
    used, rounds, missed = (sum(getattr(m, k) for m in rows) for k in ("attacks", "rounds", "missed"))
    return _join(
        ICONS["war"],
        f"**{used}**/{rounds} attacks used",
        f"· {arrow('down')} **{missed}** missed" if missed else "",
    )


def cwl_stars_summary(rows: Sequence[CWLMemberStats]) -> str:
    """The clan's season stars, triples and total destruction."""
    stars = sum(m.stars for m in rows)
    triples = sum(m.triples for m in rows)
    destruction = sum(m.destruction for m in rows)
    return (
        f"{star_icon()} **{stars}** stars · {war_stars(3)} **{triples}** triples"
        f" · **{destruction:,.0f}%** destruction"
    )


CWL_STAT_TITLES = {
    "stars": "CWL stars",
    "triples": "CWL triples",
    "destruction": "CWL destruction",
    "defense": "CWL defense",
    "attacks": "CWL attacks",
}
HIT_KEY = "HIT = attacks / rounds in the lineup"


def _hits(m: CWLMemberStats) -> str:
    return f"{m.attacks}/{m.rounds}"


def _average(total: float, attacks: int) -> str:
    """Average destruction, ``100`` only when every attack took everything (99.96 isn't)."""
    share = total / attacks
    return "100" if share >= 100 else f"{min(share, 99.9):.1f}"


def _rows(ranked: Sequence[CWLMemberStats], *cells: Any) -> list[list[object]]:
    """Table rows: the rank, each of ``cells`` (a function of the member), Town Hall, name."""
    return [[i, *(c(m) for c in cells), _th(m.town_hall), m.name] for i, m in enumerate(ranked, 1)]


def cwl_stat_page(rows: Sequence[CWLMemberStats], stat: str, *, note: str = "") -> tuple[str, str]:
    """(description, footer) of one /cwl stars page: a summary line over the members' table,
    best first. ``stars``: stars, then destruction (``rows``' own order). ``triples``: triples,
    then triples per attack. ``destruction``: average per attack. ``defense``: fewest stars
    against per defense (every attack on a member counts, so a base hit for 2 and then 3 stars
    has 5 against). Members without an attack (or, on defense, never attacked) go last there.
    ``attacks`` isn't a ranking and has no places: who missed the most first, or that nobody did.
    ``note`` (rounds the totals leave out, who's still to attack) goes under the summary."""

    def page(summary: str, table: str) -> str:
        return "\n".join(x for x in (summary, note, table) if x)

    if stat == "triples":
        ranked = sorted(
            rows,
            key=lambda m: (-m.triples, -m.triples / m.attacks if m.attacks else 1, -m.stars, -m.destruction),
        )
        data = _rows(
            ranked,
            lambda m: m.triples,
            lambda m: f"{m.triples / m.attacks:.0%}" if m.attacks else MISSING,
            _hits,
        )
        table = phone_table(data, ["#", "3★", "RATE", "HIT", "TH", "NAME"])
        return page(cwl_stars_summary(rows), table), SEP.join(
            ("3★ = triples", "RATE = triples per attack", HIT_KEY)
        )
    if stat == "destruction":
        ranked = sorted(rows, key=lambda m: (not m.attacks, -m.avg_destruction, -m.attacks))
        data = _rows(
            ranked,
            lambda m: _average(m.destruction, m.attacks) if m.attacks else MISSING,
            lambda m: f"{m.destruction:.0f}%",
            _hits,
        )
        attacks = sum(m.attacks for m in rows)
        total = sum(m.destruction for m in rows)
        summary = _join(
            ICONS["war"],
            f"{bold_count(attacks, 'attack')} · **{total:,.0f}%** destruction",
            f"· **{_average(total, attacks)}%** on average" if attacks else "",
        )
        table = phone_table(data, ["#", "AVG%", "DEST", "HIT", "TH", "NAME"])
        return page(summary, table), SEP.join(("AVG% = average destruction per attack", HIT_KEY))
    if stat == "defense":
        ranked = sorted(
            rows, key=lambda m: (not m.defenses, m.stars_allowed / max(m.defenses, 1), -m.defenses)
        )
        data = _rows(
            ranked,
            lambda m: m.defenses,
            lambda m: m.stars_allowed,
            lambda m: f"{m.stars_allowed / m.defenses:.2f}" if m.defenses else MISSING,
        )
        defenses = sum(m.defenses for m in rows)
        allowed = sum(m.stars_allowed for m in rows)
        summary = _join(
            ICONS["defense"],
            f"{bold_count(defenses, 'defense')} ·",
            star_icon(),
            f"**{allowed:,}** stars against",
            f"· **{allowed / defenses:.2f}** per defense" if defenses else "",
        )
        table = phone_table(data, ["#", "DEF", "★", "AVG", "TH", "NAME"])
        return page(summary, table), SEP.join(
            ("DEF = times attacked", "★ = stars those attacks scored", "AVG = stars per defense")
        )
    if stat == "attacks":
        summary, missed = cwl_attacks_summary(rows), any(m.missed for m in rows)
        if not missed and not note and all(m.attacks == m.rounds for m in rows):
            summary += f"\n{arrow('up')} Nobody missed an attack."
        data = [
            [_hits(m), *([m.missed or ""] if missed else []), m.stars, _th(m.town_hall), m.name]
            for m in sorted(rows, key=lambda m: -m.missed)
        ]
        table = phone_table(
            data,
            ["HIT", *(["MISS"] if missed else []), "★", "TH", "NAME"],
            limit=DESCRIPTION_LIMIT - len(summary) - len(note) - 10,
        )
        keys = (HIT_KEY, "MISS = rounds without an attack") if missed else (HIT_KEY,)
        return page(summary, table), SEP.join(keys)
    return page(cwl_stars_summary(rows), cwl_member_table(rows)), HIT_KEY


def cwl_round_results(
    rounds: Sequence[Sequence[Mapping[str, Any]]], clan_tag: str, name: str, not_loaded: Container[int] = ()
) -> list[str]:
    """Our war in each round (``rounds``: each round's wars, as cwl standings rows) under a heading with
    the clan's ``name`` and the size of its wars. Two lines a round, which fit a phone: a green or red
    arrow for a round won or lost (or being won or lost on its battle day), the result and the opponent;
    then stars, attacks and destruction, ours first and bold. A round still in preparation is one line,
    and so is one of ``not_loaded``. The bot's own copy of a round whose end it missed (``end_unseen``)
    names no result and no attacks. Empty when there's nothing to say about any round."""
    ours = [
        next((w for w in wars if clan_tag in (w.get("clan_tag"), w.get("opp_tag"))), None) for wars in rounds
    ]
    sizes = {w["team_size"] for w in ours if w and w.get("team_size")}
    size = sizes.pop() if len(sizes) == 1 else None
    lines = []
    for n, w in enumerate(ours, 1):
        if w is None:
            if n in not_loaded:
                lines.append(_join(ICONS["warning"], f"**Round {n}** · Couldn't be loaded"))
            continue
        us, them = ("clan", "opp") if w.get("clan_tag") == clan_tag else ("opp", "clan")
        opponent = f"vs **{escape(w.get(f'{them}_name'))}**"
        state = w.get("state")
        if state not in ("inWar", "warEnded"):
            lines.append(_join(ICONS["time"], f"**Round {n}** · Preparation {opponent}"))
            continue
        stars = [w.get(f"{side}_stars") or 0 for side in (us, them)]
        dest = [w.get(f"{side}_destruction") or 0.0 for side in (us, them)]
        score = f"{star_icon()} **{stars[0]}**–{stars[1]}"
        percent = f"**{dest[0]:.2f}%**–{dest[1]:.2f}%"
        if w.get("end_unseen"):
            head = f"**Round {n}** · Ended {opponent}, last score the bot saw:"
            lines += [_join(ICONS["warning"], head), f"{score} · {percent}"]
            continue
        attacks = [w.get(f"{side}_attacks") or 0 for side in (us, them)]
        result = war_result(stars[0], stars[1], dest[0], dest[1])
        words = LIVE_WORDS if state == "inWar" else RESULT_WORDS  # "Battle day" wouldn't fit a phone
        lines.append(_join(result_arrow(result), f"**Round {n}** · {words[result]} {opponent}"))
        of = f" of {w['team_size']}" if not size and w.get("team_size") else ""
        lines.append(f"{score} · {ICONS['war']} **{attacks[0]}**–{attacks[1]}{of} · {percent}")
    heading = header(f"{escape(name)} by round", "war", f"· {size} vs {size}" if size else None)
    return [heading, *lines] if lines else []


ZONE_ICONS = {"up": "ui_arrow_up", "down": "ui_arrow_down", None: "ui_draw"}
ZONE_ROW_WIDTH = 31  # letters of inline code beside an icon that fit a line of a phone 375 points wide


def standings_table(rows: Sequence[Standing], league: str | None = None, *, ranked: bool = True) -> str:
    """The group's clans by standing: stars (with the win bonus), destruction, wins and losses (and
    draws, once a clan has one), the clan's name last. Where the zones of the ``league`` are known, each
    row is a line of code of its own behind its zone's arrow or a dash, as Discord draws no icons inside
    code. Only their names while they aren't ``ranked`` (nobody has fought)."""
    if not ranked:
        return rank_table([(s.name,) for s in rows], ["CLAN"])
    drawn = any(s.ties for s in rows)
    data = [
        (
            i,
            s.total_stars,
            f"{s.destruction:.0f}",
            f"{s.wins}-{s.losses}" + (f"-{s.ties}" if drawn else ""),
            s.name,
        )
        for i, s in enumerate(rows, 1)
    ]
    headers = ["#", "★", "DEST%", "W-L-D" if drawn else "W-L", "CLAN"]
    icons = ["ui_blank", *(ZONE_ICONS[zone(league, i, len(rows))] for i in range(1, len(rows) + 1))]
    if group_rules(league, len(rows)) is None or any(name not in EMOJIS for name in icons):
        return phone_table(data, headers)
    room = name_room(data, headers, gap=1, width=ZONE_ROW_WIDTH)
    block = rank_table(data, headers, gap=1, name_width=room)
    lines = block.removeprefix("```\n").removesuffix("\n```").split("\n")
    width = max(map(display_width, lines))
    return "\n".join(
        f"{EMOJIS.get(name)} `{pad(line, width)}`" for name, line in zip(icons, lines, strict=True)
    )


def league_line(league: str | None, now: str = "") -> str:
    """Over a CWL's results: the war league (icon and name) and how far the CWL is."""
    return SEP.join(
        x for x in (_join(EMOJIS.war_league(league), f"**{league}**") if league else "", now) if x
    )


FINAL_STANDINGS = "**Final standings**"  # the buttons under the page know by it that the season is over


def standings_description(
    rows: Sequence[Standing],
    clan_tag: str,
    *,
    round_no: int | None,
    rounds: int,
    league: str | None = None,
    movement: Mapping[str, str] | None = None,
    final: bool = False,
    war_size: int | None = None,
    won: int = 0,
    winning: bool = False,
    no_place: str = "",
    ranked: bool = True,
) -> str:
    """The war league (icon and name) and round (0: round 1 is in preparation, None: it can't be told;
    ``Final standings`` once the season is over); our clan's place and stars (:func:`cwl_place_line`);
    then the standings table, the league's promotion and demotion zones and our place's medals and
    bonuses (each only when the league, and for bonuses the war size, is known). ``no_place``: a line
    saying why there's no place to show, instead of the place, its zones in the table, the medals and
    the bonuses. ``ranked``: False while nobody has fought (see :func:`standings_table`)."""
    now = f"Round **{round_no or 1}**/{rounds}{'' if round_no else ' in preparation'}"
    if final or round_no is None:
        now = FINAL_STANDINGS if final else ""
    lines = [x for x in (league_line(league, now), no_place) if x]
    place = None if no_place else next((i for i, s in enumerate(rows) if s.tag == clan_tag), None)
    if place is not None:
        lines.append(cwl_place_line(rows, clan_tag, movement, league, final=final, destruction=False))
    text = "\n".join(lines) + "\n" + standings_table(rows, None if no_place else league, ranked=ranked)
    extra = [zones_line(league, len(rows))]
    if place is not None:
        extra.append(medals_line(league, place + 1, final=final))
        if group_rules(league, len(rows)):
            extra.append(bonus_line(league, war_size, won=won, winning=winning, final=final))
    return text + "".join("\n" + x for x in extra if x)


def no_stars_line(war: Any | None) -> str:
    """In place of our place while nobody in the group has a star: when round 1's battle day
    (``war``: ours in it, if known) starts, or that it's on."""
    if war is not None and state_value(war) == "inWar":
        text = f"Battle day ends {ts(_when(getattr(war, 'end_time', None)))}. Nobody has a star yet."
    else:
        start = _when(getattr(war, "start_time", None))
        text = f"Battle day starts {ts(start)}. " if start else ""
        text += "Everyone starts at 0 stars."
    return _join(ICONS["time"], text)


def missing_wars_line(missing: int, asked: int, so: str) -> str:
    """Some of the group's wars didn't load: what that means for the page (``so``)."""
    return _join(
        ICONS["warning"],
        f"The game didn't answer for {missing} of {plural(asked, 'war')}, so {so}. Try again in a minute.",
    )


def zones_line(league: str | None, clans: int) -> str:
    """How many places the league promotes and demotes: ``▲ top 2 promoted · ▼ bottom 2 demoted``
    (only the non-zero parts); empty where that isn't known (:func:`group_rules`)."""
    rules = group_rules(league, clans)
    if rules is None:
        return ""
    parts = []
    if rules.promoted:
        parts.append(_join(arrow("up"), f"top {rules.promoted} promoted"))
    if rules.demoted:
        parts.append(_join(arrow("down"), f"bottom {rules.demoted} demoted"))
    return SEP.join(parts)


def medals_line(league: str | None, place: int, *, final: bool) -> str:
    """The medals for our place: ``🏅 Up to **490** medals for 1st``; empty when the league is unknown."""
    medals = place_medals(league, place)
    if medals is None:
        return ""
    return _join("🏅", f"{'' if final else 'Up to '}**{medals:,}** medals for {ordinal(place)}")


def bonus_line(league: str | None, war_size: int | None, *, won: int, winning: bool, final: bool) -> str:
    """The bonuses the clan has to hand out, and what the number rests on: ``🏅 **9** bonuses (4 guaranteed
    + 4 wins + 1 if this war is won)``. ``winning``: it's ahead in the war that is on. Empty when the
    league or the war size is unknown."""
    known = bonuses(league, war_size, won + winning)
    if known is None:
        return ""
    guaranteed, total = known
    text = f"**{total}** {'bonus' if total == 1 else 'bonuses'}{' to hand out' if final else ''}"
    parts = [f"{guaranteed} guaranteed"] if guaranteed else []
    parts += [plural(won, "win")] if won else []
    parts += ["1 if this war is won"] if winning else []
    if not (won or winning or final):
        text += " guaranteed" if guaranteed else " so far"
    elif parts:
        text += f" ({' + '.join(parts)})"
    return _join("🏅", text)


def th_spread_line(town_halls: Iterable[int], per_line: int | None = None) -> str:
    """How many of each Town Hall, highest first: ``<th18> **5**  <th17> **3**``, all in one line or
    ``per_line`` of them in each."""
    counts = [f"{th_text(th)} **{n}**" for th, n in th_spread(town_halls).items()]
    n = per_line or len(counts) or 1
    return "\n".join("  ".join(counts[i : i + n]) for i in range(0, len(counts), n)) or "—"


TH_COLUMNS = 5  # Town Hall levels with a column of their own in the /cwl members table


def cwl_th_table(clans: Sequence[Any], clan_tag: str) -> str:
    """The CWL group's clans in one table, strongest first (most players at the highest Town
    Hall, then the next): how many each has at the five highest Town Halls in the group (no
    lower than the group's lowest), or, when anyone is below those, at the four highest and
    below them (``≤15``), so names still fit a phone; our clan marked with », name last."""
    counts = {c.tag: Counter(m.town_hall for m in c.members if m.town_hall) for c in clans}
    every = [th for cnt in counts.values() for th in cnt]
    if not every:
        return "No Town Halls known yet."
    top, bottom = max(every), min(every)
    lump = bottom <= top - TH_COLUMNS
    levels = list(range(top, top - (TH_COLUMNS - 1 if lump else TH_COLUMNS), -1))
    levels = [th for th in levels if th >= bottom]

    def strength(c: Any) -> tuple:
        return (*(-counts[c.tag][th] for th in range(top, 0, -1)), c.name.lower())

    def cell(n: int) -> object:
        return n or "·"

    rows = []
    for c in sorted(clans, key=strength):
        cnt = counts[c.tag]
        below = sum(n for th, n in cnt.items() if th < levels[-1])
        rows.append(
            [
                "»" if c.tag == clan_tag else "",
                *(cell(cnt[th]) for th in levels),
                *([cell(below)] if lump else []),
                c.name,
            ]
        )
    headers = ["", *map(str, levels), *([f"≤{levels[-1] - 1}"] if lump else []), "CLAN"]
    return phone_table(rows, headers)


def zone_spot(league: str | None, place: int, clans: int, *, final: bool = False) -> str:
    """``▲ promotion spot`` / ``▼ demotion spot`` for a place in the league's zones, once the season is over
    (``final``) ``▲ promoted`` / ``▼ demoted``; else empty."""
    up, down = ("promoted", "demoted") if final else ("promotion spot", "demotion spot")
    words = {"up": f"{arrow('up')} {up}", "down": f"{arrow('down')} {down}"}
    return words.get(zone(league, place, clans) or "", "")


def cwl_place_line(
    rows: Sequence[Standing],
    clan_tag: str,
    movement: Mapping[str, str] | None = None,
    league: str | None = None,
    *,
    final: bool = False,
    destruction: bool = True,
    narrow: bool = False,
) -> str:
    """Our place in the group and its zone in ``league`` (:func:`zone_spot`), then the stars with the win
    bonus, the ``destruction`` and whether the place moved in the last round, in two lines that fit a
    phone: ``🏆 2nd of 8 · ▲ promotion spot``, ``★ 129 stars · 4,005% · moved down``. The arrows are only
    ever the zone's. One line is enough with neither a zone nor the destruction (a table under it has
    that). Three beside a badge (``narrow``): the place and its move, the zone, the stars. Empty when the
    clan isn't in the standings."""
    place = next((i for i, s in enumerate(rows) if s.tag == clan_tag), None)
    if place is None:
        return ""
    s, move = rows[place], (movement or {}).get(clan_tag)
    ours = _join(ICONS["cwl"], f"**{ordinal(place + 1)}** of {len(rows)}")
    spot = zone_spot(league, place + 1, len(rows), final=final)
    stars = [_join(star_icon(), bold_count(s.total_stars, "star"))]
    if destruction:
        stars.append(f"**{s.destruction:,.0f}%**")
    moved = [f"moved {move}"] if move in ("up", "down") else []
    if narrow:
        lines = [[ours, *moved], [spot], stars]
    elif spot or destruction:
        lines = [[ours, spot], [*stars, *moved]]
    else:
        lines = [[ours, *stars, *moved]]
    return "\n".join(text for line in lines if (text := SEP.join(filter(None, line))))


def cwl_next_round_line(round_no: int, war: Any, clan_tag: str) -> str:
    """Our war in a round: the opponent, when its battle day starts (or, on battle day, ends) and
    both lineups' Town Halls: ``⚔️ Round 4 vs Rivals · battle day in 9 hours · <th19> 15 vs
    <th19> 15``."""
    ours, theirs = war_sides(war, clan_tag)
    if state_value(war) == "preparation":
        when = f"battle day {ts(_when(getattr(war, 'start_time', None)))}"
    else:
        when = f"ends {ts(_when(getattr(war, 'end_time', None)))}"
    spread = " vs ".join(
        th_spread_line(m.town_hall for m in getattr(side, "members", None) or ()) for side in (ours, theirs)
    )
    return SEP.join((_join(ICONS["war"], f"**Round {round_no}** vs {escape(theirs.name)}"), when, spread))


def cwl_roster_text(members: Sequence[Any], heroes: Mapping[str, int] | None) -> str:
    """One clan's CWL roster: how many players and their Town Halls, then a table by Town Hall
    and then hero levels added up (when ``heroes`` is given, by player tag), name last."""

    def order(m: Any) -> tuple:
        level = (heroes or {}).get(m.tag)
        return (-(m.town_hall or 0), -(level if level is not None else -1), (m.name or "").lower())

    headers = ["#", "TH", *(["HERO"] if heroes is not None else []), "NAME"]
    rows = [
        [i, _th(m.town_hall), *([_hero_cell(heroes, m.tag)] if heroes is not None else []), m.name]
        for i, m in enumerate(sorted(members, key=order), 1)
    ]
    head = SEP.join(
        (
            _join(ICONS["clan"], bold_count(len(members), "player")),
            th_spread_line(m.town_hall for m in members),
        )
    )
    table = rank_table(
        rows, headers, limit=DESCRIPTION_LIMIT - len(head) - 8, name_width=16 if heroes is not None else 20
    )
    return f"{head}\n{table}"


# ------------------------------------------------------------------ /cwl history


def cwl_round_line(r: Mapping[str, Any], dest_width: int | None = None) -> str:
    """Round chip, stars (silver = already taken, gold = new), destruction chip, the enemy base's
    map position and Town Hall (``R2 ★★☆ 78% → #21 <th17>``), or missed / not played yet. A round
    the bot never saw end (``all_seen`` false) isn't called missed: the attack may just not be
    stored."""
    rnd = chip(f"R{r['cwl_round']}" if r.get("cwl_round") else MISSING)
    a = r.get("attack")
    if a:
        dest = chip(f"{a['destruction']:.0f}%", dest_width)
        target = f"#{a['target_pos']}" if a.get("target_pos") else MISSING
        return _join(
            rnd, war_stars(a["stars"], a.get("new_stars")), dest, "→", target, th_icon(a.get("defender_th"))
        )
    state = r.get("state")
    if state == "warEnded" and not r.get("all_seen", True):
        return f"{rnd} not fully recorded"
    if state == "warEnded":
        return f"{rnd} {arrow('down')} missed"
    if state == "preparation":
        return f"{rnd} preparation day"
    return f"{rnd} not attacked yet"


def cwl_season_block(rows: Sequence[Mapping[str, Any]], *, with_name: bool = False, note: str = "") -> str:
    """One account's CWL season from its ``player_cwl_history`` rows (any order): the season (and
    the account), the clan with the account's Town Hall and usual map position, a line per round,
    then the attack and defense totals and the ``note``."""
    rows = sorted(rows, key=lambda r: r.get("cwl_round") or 0)
    latest = rows[-1]
    # Most common map position; on a tie, the latest round's (Counter keeps first-seen order).
    positions = Counter(r["map_position"] for r in reversed(rows) if r.get("map_position"))
    pos = positions.most_common(1)[0][0] if positions else None
    th = max((r["town_hall"] for r in rows if r.get("town_hall")), default=None)
    name = f"· {escape(latest.get('name'))}" if with_name else ""
    lines = [_join(ICONS["cwl"], f"**{cwl_season_label(latest.get('cwl_season'))}**", name)]
    where = (
        escape(latest.get("clan_name") or latest.get("clan_tag")),
        th_icon(th),
        f"map position **{pos}**" if pos else "",
    )
    lines.append(SEP.join(x for x in where if x))

    attacks = [r["attack"] for r in rows if r.get("attack")]
    w = chip_width(f"{a['destruction']:.0f}%" for a in attacks) or None
    lines += [cwl_round_line(r, w) for r in rows]

    decided = len(attacks) + sum(
        1 for r in rows if not r.get("attack") and r.get("state") == "warEnded" and r.get("all_seen", True)
    )
    if decided:
        lines.append(
            f"{ICONS['war']} **{len(attacks)}**/{decided} attacks"
            f" · {star_icon()} {bold_count(sum(a['stars'] for a in attacks), 'star')}"
            f" · **{sum(a['destruction'] for a in attacks):.0f}%**"
        )
    defenses, given = (sum(r[k] for r in rows) for k in ("defenses", "stars_allowed"))
    if defenses:
        lines.append(
            f"{ICONS['defense']} {bold_count(defenses, 'defense')}"
            f" · {star_icon()} {bold_count(given, 'star')} against"
        )
    if note:
        lines.append(note)
    return "\n".join(lines)


def cwl_history_blocks(
    rows: Sequence[Mapping[str, Any]], notes: Mapping[tuple[str, str], str] | None = None
) -> list[str]:
    """A block per CWL season and account, newest season first. With several accounts, each
    header names the account. ``notes``: (season, clan tag) -> a line under that season's blocks."""
    groups: dict[tuple, list[Mapping[str, Any]]] = {}
    for r in rows:
        key = (r.get("cwl_season") or "", r.get("player_tag"), r.get("clan_tag"))
        groups.setdefault(key, []).append(r)
    with_name = len({r.get("player_tag") for r in rows}) > 1
    keys = sorted(groups, key=lambda k: k[0], reverse=True)  # stable: keeps the rows' order
    notes = notes or {}
    return [cwl_season_block(groups[k], with_name=with_name, note=notes.get((k[0], k[2]), "")) for k in keys]


def fill_cwl_history(
    e: discord.Embed,
    rows: Sequence[Mapping[str, Any]],
    notes: Mapping[tuple[str, str], str] | None = None,
) -> list[discord.Embed]:
    """The embeds of /cwl history, for one message: ``e`` with the season blocks
    (:func:`cwl_history_blocks`) under its description, and another one for those it has no room for.
    Every block is whole (a field has no room for seven rounds). The footer says how many the message
    has no room for, and what a silver star is when there's one."""
    blocks = cwl_history_blocks(rows, notes)
    if not blocks:
        e.description = "No CWL wars recorded for these accounts."
        return [e]
    head = [e.description] if e.description else []
    e.description = None
    texts = [block.split("\n") for block in (*head, *blocks)]
    for room in (DESCRIPTION_LIMIT, EMBED_LIMIT - len(e) - 120):  # 120: the longest footer
        fit = chunk_blocks(["\n".join(lines) for lines in shorten_icons(texts, room)], room)[0]
        if len(fit) == len(texts):  # one embed will do
            break
    pages = ["\n\n".join(page) for page in chunk_blocks(fit, DESCRIPTION_LIMIT)]
    e.description = pages[0]
    embeds = [e, *(discord.Embed(description=page, color=e.color) for page in pages[1:])]
    shown, foot = len(fit) - len(head), []
    if shown < len(blocks) and len({r.get("cwl_season") for r in rows}) == 1:
        foot.append(f"Showing {shown} of {len(blocks)}; pick a player to see the others")
    elif shown < len(blocks):
        foot.append(f"Newest first · showing {shown} of {len(blocks)}; pick a season to see older ones")
    silver = EMOJIS.get("ui_star_old")
    if silver and any(silver in block for block in blocks[:shown]):
        foot.append(SILVER_STAR)
    if foot:
        embeds[-1].set_footer(text=SEP.join(foot))
    return embeds
