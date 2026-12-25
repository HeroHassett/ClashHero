"""Pure helpers for the info / summary / export / army cogs (no Discord I/O)."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

from coc import (
    DARK_ELIXIR_TROOP_ORDER,
    ELIXIR_TROOP_ORDER,
    EQUIPMENT,
    HERO_ORDER,
    PETS_ORDER,
    SIEGE_MACHINE_ORDER,
    SPELL_ORDER,
)
from discord.utils import escape_markdown

from clashhero.services.army import housing_space, parse_army
from clashhero.services.cards import busiest_window
from clashhero.services.country_flags import flag_emoji
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import home_units
from clashhero.services.units import (  # noqa: F401 (re-exported for the player card's importers)
    _STATIC_GETTERS,
    RUSH_CATEGORIES,
    Progress,
    UnitLevel,
    UpgradeCost,
    _is_seasonal,
    _level_rows,
    _max_for,
    _static_unit,
    _unit_levels_from_models,
    costs_from,
    remaining_cost,
    rushed_progress,
    static_top_town_hall,
    unit_level,
    unit_levels,
    upgrade_progress,
)
from clashhero.utils.fmt import MISSING, clan_link, display_width, duration, pad, role_name, shown_name, ts
from clashhero.utils.ranked import LEGEND_ONE, league_name
from clashhero.utils.seasons import season_by_id, season_label
from clashhero.utils.style import ICONS, SEP, bar, chip, chip_width, grid, header

# ------------------------------------------------------------------ time


def parse_iso(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def ago(value: str | datetime | None, now: datetime) -> str:
    """Compact relative age for monospace tables: '5m', '3h', '2d', '—'."""
    dt = parse_iso(value)
    if dt is None:
        return "—"
    secs = max(0, int((now - dt).total_seconds()))
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


# ------------------------------------------------------------------ activity


def activity_histogram(rows: Iterable[tuple[str, int]], offset_minutes: int = 0) -> list[int]:
    """Sum activity into 24 local-hour buckets. ``rows`` are ("YYYY-MM-DDTHH" UTC, count)."""
    buckets = [0] * 24
    shift = timedelta(minutes=offset_minutes)
    for hour, count in rows:
        dt = datetime.strptime(hour, "%Y-%m-%dT%H") + shift
        buckets[dt.hour] += count
    return buckets


def activity_days(rows: Iterable[tuple[str, int]], now: datetime, window: int = 7) -> int:
    """Days the activity covers, 1 to ``window``: from the first recorded hour to ``now`` (fewer
    than ``window`` while tracking is new, so a daily average isn't diluted)."""
    hours = [datetime.strptime(h, "%Y-%m-%dT%H").replace(tzinfo=UTC) for h, _ in rows]
    if not hours:
        return window
    span = (now - min(hours)).total_seconds() / 86400
    return max(1, min(window, math.ceil(span)))


def zone_label(offset_minutes: int) -> str:
    """ "UTC", "UTC+05:30"."""
    if not offset_minutes:
        return "UTC"
    hours, minutes = divmod(abs(offset_minutes), 60)
    return f"UTC{'+' if offset_minutes > 0 else '-'}{hours:02d}:{minutes:02d}"


def busiest_hours(buckets: Sequence[int], offset_minutes: int, now: datetime) -> str | None:
    """The busiest three hours of an ``activity_histogram`` as a line of text, where Discord shows
    everybody their own time; None without any activity."""
    if not any(buckets):
        return None
    hour = (busiest_window(buckets) - offset_minutes // 60) % 24  # of UTC
    start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return f"{ICONS['time']} Busiest for you: {ts(start, 't')} to {ts(start + timedelta(hours=3), 't')}"


def render_histogram(buckets: Sequence[int], width: int = 20) -> str:
    top = max(buckets) if buckets else 0
    lines = []
    for h, n in enumerate(buckets):
        bar = "█" * (round(n / top * width) if top else 0)
        lines.append(f"{h:02d}:00 {bar} {n}")
    return "```\n" + "\n".join(lines) + "\n```"


# ------------------------------------------------------------------ town hall composition


def th_distribution(town_halls: Iterable[int | None]) -> list[tuple[int, int]]:
    """[(th, count)] highest TH first."""
    c = Counter(th for th in town_halls if th)
    return sorted(c.items(), reverse=True)


TH_BAR = 12  # blocks in the longest bar: more would wrap on a phone


def render_th_distribution(dist: Sequence[tuple[int, int]]) -> str:
    """A line for each Town Hall: a bar, how many and their share. The bars have a block for each member,
    or are to scale where that would be more than ``TH_BAR``."""
    total = sum(n for _, n in dist) or 1
    scale = TH_BAR / max([TH_BAR, *(n for _, n in dist)])
    return (
        "\n".join(
            f"{EMOJIS.town_hall(th)}`TH{th:>2}` {'▰' * max(1, round(n * scale))} **{n}** ({n / total:.0%})"
            for th, n in dist
        )
        or "—"
    )


# ------------------------------------------------------------------ unit progress
# Moved to clashhero.services.units; re-imported above for existing importers.


# ------------------------------------------------------------------ player pages
#
# /player info, units, upgrades and rushed are four pages of one card, switched with buttons. The
# builders below return "blocks" (lists of lines: a bold header, rows, an optional summary line);
# pack_blocks() fits them into embed descriptions under Discord's limits.

PLAYER_PAGES = ("profile", "units", "upgrades", "rushed", "history")
PAGE_LABELS = {
    "profile": "Profile",
    "units": "Units",
    "upgrades": "Upgrades",
    "rushed": "Rushed",
    "history": "Clan History",
}
_PAGE_GROUP = "|".join(PLAYER_PAGES)
# Button custom_id: pl:<page>:<tag without #>, plus ":r" on the refresh button (custom_ids must be
# unique within a message, and the current page's own button is also on it).
PLAYER_PAGE_TEMPLATE = rf"pl:(?P<page>{_PAGE_GROUP}):(?P<tag>[0289PYLQGRJCUV]{{3,15}})(?P<refresh>:r)?"
_PLAYER_PAGE_RE = re.compile(PLAYER_PAGE_TEMPLATE)
# Account menu custom_id: pl:acct:<page> (the accounts are the menu's options; the page to show
# the chosen one on is in the id).
PLAYER_ACCOUNT_TEMPLATE = rf"pl:acct:(?P<page>{_PAGE_GROUP})"


def player_account_id(page: str) -> str:
    """custom_id for the account menu under a player card: ``pl:acct:units``."""
    if page not in PLAYER_PAGES:
        raise ValueError(f"unknown player page {page!r}")
    return f"pl:acct:{page}"


def player_page_id(page: str, tag: str, *, refresh: bool = False) -> str:
    """custom_id for a player page button: ``pl:units:2PP`` (``pl:units:2PP:r`` to refresh)."""
    if page not in PLAYER_PAGES:
        raise ValueError(f"unknown player page {page!r}")
    return f"pl:{page}:{tag.lstrip('#').upper()}" + (":r" if refresh else "")


def parse_player_page_id(custom_id: str) -> tuple[str, str, bool] | None:
    """(page, "#TAG", refresh) from a player page button's custom_id, or None."""
    m = _PLAYER_PAGE_RE.fullmatch(custom_id)
    return (m["page"], f"#{m['tag']}", bool(m["refresh"])) if m else None


DESC_LIMIT = 4096  # embed description
FIELD_LIMIT = 1024  # embed field value
# Discord caps a message's embeds at 6000 characters in all; leave room for titles, footers and the
# maintenance notice.
MESSAGE_BUDGET = 5600
GRID_COLUMNS = 52  # monospace columns a row of chips may take (fits a desktop embed)
# Widths in Discord's app, in points: an embed's text on a small phone (360 wide), an icon, the
# edges of a code box, one of its letters, and a space.
PHONE_POINTS = 244
ICON_POINTS, BOX_POINTS, LETTER_POINTS, SPACE_POINTS = 18, 7.3, 7.2, 3.6
MORE_NOT_SHOWN = "-# … more not shown (too long for one Discord message)"
_ICON_NAME = re.compile(r"<a?:(\w+):\d+>")
_LEVEL_CHIP = re.compile(r"`[^`]*\d/[^`]*`")  # one unit: its level against its max

# Equipment last: it's the longest section, and siege machines belong to the army.
UNIT_GROUPS = ("troops", "dark", "squads", "spells", "heroes", "pets", "sieges", "equipment")
GROUP_TITLES = {
    "troops": "Troops",
    "dark": "Dark Troops",
    "squads": "Squads",
    "spells": "Spells",
    "heroes": "Heroes",
    "pets": "Pets",
    "equipment": "Hero Equipment",
    "sieges": "Siege Machines",
}
LAB_CATEGORIES = ("troops", "spells", "sieges")
_DARK_TROOPS = frozenset(DARK_ELIXIR_TROOP_ORDER) | {"Ruin Witch"}  # not in coc.py's list yet
_GAME_ORDER = {
    name: i
    for i, name in enumerate(
        [
            *ELIXIR_TROOP_ORDER,
            *DARK_ELIXIR_TROOP_ORDER,
            *SPELL_ORDER,
            *HERO_ORDER,
            *PETS_ORDER,
            *EQUIPMENT,
            *SIEGE_MACHINE_ORDER,
        ]
    )
}
APPROX_NOTE = "`~` this Town Hall's max isn't known yet, so the game's overall max is shown"
EQUIPMENT_NOTE = "-# Equipment isn't counted: it's limited by ore, not lab or builder time."


def unit_group(u: UnitLevel) -> str:
    """Page section for a unit: its category, with dark elixir troops split from troops."""
    return "dark" if u.category == "troops" and u.name in _DARK_TROOPS else u.category


def group_units(units: Iterable[UnitLevel]) -> list[tuple[str, list[UnitLevel]]]:
    """[(group, units)] in page order, units in the game's order (units it doesn't know last)."""
    groups: dict[str, list[UnitLevel]] = {}
    for u in units:
        groups.setdefault(unit_group(u), []).append(u)
    order = [g for g in UNIT_GROUPS if g in groups] + [g for g in groups if g not in UNIT_GROUPS]
    last = len(_GAME_ORDER)
    return [(g, sorted(groups[g], key=lambda u: _GAME_ORDER.get(u.name, last))) for g in order]


def group_header(group: str, extra: str | None = None) -> str:
    return header(GROUP_TITLES.get(group, group.title()), group if group in ICONS else "▫️", extra)


def unit_label(u: UnitLevel) -> str:
    """Display name; spells drop the " Spell" suffix (the section header already says Spells)."""
    return u.name.removesuffix(" Spell") if u.category == "spells" else u.name


def level_text(level: int, max_level: int | None, approximate: bool = False) -> str:
    """``10/14``; ``10/~14`` when the max is the game's overall max rather than the TH's;
    ``10/—`` when it isn't known."""
    if max_level is None:
        return f"{level}/{MISSING}"
    return f"{level}/{'~' if approximate and level < max_level else ''}{max_level}"


def is_maxed(u: UnitLevel) -> bool:
    return u.max_for_th is not None and u.level >= u.max_for_th


def counts_as_rushed(u: UnitLevel) -> bool:
    """Below the previous TH's max, in a category the rushed check counts (not equipment)."""
    return u.is_rushed and u.category in RUSH_CATEGORIES


def plural(n: int, word: str, *, bold: bool = False) -> str:
    number = f"**{n:,}**" if bold else str(n)
    return f"{number} {word}{'' if n == 1 else 's'}"


def th_header_icon(town_hall: int, fallback: str) -> str:
    """The Town Hall's game icon for a page header, else ``fallback`` (a standard emoji)."""
    return EMOJIS.town_hall(town_hall) or fallback


def percent(part: int, total: int, *, digits: int = 1, round_up: bool = False, empty: float = 0.0) -> str:
    """``part/total`` as ``82.4%``. Rounds down by default, so unfinished work never shows 100%;
    ``round_up`` for rushed %, so a small gap never shows 0%. ``empty`` is used when total is 0."""
    if total <= 0:
        value = empty
    else:
        scale = 10**digits
        n = 100 * scale * part
        value = (-(-n // total) if round_up else n // total) / scale
    return f"{value:.{digits}f}%"


def progress_bar(done: int, total: int, width: int = 12) -> str:
    """``▰▰▰▱`` rounded down, so the bar is only full when everything is done."""
    filled = width if total <= 0 else width * min(done, total) // total
    return bar(filled / width, width)


def chip_grid(
    cells: Sequence[tuple[str, str, str]], *, columns: int = GRID_COLUMNS, max_per_row: int = 3
) -> list[str]:
    """Rows of ``Name  10/14✓`` chips, with the unit's icon in place of its name once that is
    uploaded. Cells are (name, level text, mark). Takes as many icons per row as fit on a phone, or as
    many names as fit in ``columns`` monospace columns (``max_per_row`` at most), and pads each column's
    chips to one width so the columns line up."""
    if not cells:
        return []
    icons = [unit_icon(name) for name, _, _ in cells]
    if any(icons) and not all(icons):  # units too new for an icon: a line each below the others
        named = [cell for cell, icon in zip(cells, icons, strict=True) if not icon]
        others = [cell for cell, icon in zip(cells, icons, strict=True) if icon]
        return chip_grid(others) + chip_grid(named, max_per_row=1)
    if all(icons):  # icon + level chip, more per row
        # Levels right-aligned and marks in their own column, so every "/" lines up.
        lw, mw = chip_width(lv for _, lv, _ in cells), chip_width(mark for _, _, mark in cells)
        chips = [
            f"{icon}{chip(pad(lv, lw, right=True) + pad(mark, mw))}"
            for icon, (_, lv, mark) in zip(icons, cells, strict=True)
        ]
        # As many as fit on a phone, up to 4: a level that wraps loses its icon.
        width = ICON_POINTS + BOX_POINTS + LETTER_POINTS * (lw + mw) + SPACE_POINTS
        return grid(chips, max(1, min(4, int((PHONE_POINTS + SPACE_POINTS) // width))))
    for per_row in range(max(1, min(max_per_row, len(cells))), 0, -1):
        widths = [
            tuple(chip_width(cell[k] for cell in cells[c::per_row]) for k in range(3)) for c in range(per_row)
        ]
        if per_row == 1 or sum(n + 1 + lv + m for n, lv, m in widths) + per_row - 1 <= columns:
            break
    chips = []
    for i, (name, lv, mark) in enumerate(cells):
        nw, lw, mw = widths[i % per_row]
        chips.append(chip(f"{pad(name, nw)} {pad(lv, lw, right=True)}{pad(mark, mw)}"))
    return grid(chips, per_row)


def locked_block(locked: Iterable[UnitLevel]) -> list[str]:
    """The section for units the player hasn't unlocked: how many, and which. Up to three have their
    name beside the icon. More are one line of icons (as many as fit on a phone, then the number of
    the rest), and a line of names for the ones without an icon."""
    units = [(unit_icon(u.name), escape_markdown(u.name)) for _, us in group_units(locked) for u in us]
    rows: list[str] = []
    if len(units) <= 3:
        for cell in (with_icon(icon, name) for icon, name in units):
            if rows and row_width(f"{rows[-1]}{SEP}{cell}") <= PHONE_POINTS:
                rows[-1] += f"{SEP}{cell}"
            else:
                rows.append(cell)
    else:
        room = int((PHONE_POINTS + SPACE_POINTS) // (ICON_POINTS + SPACE_POINTS))
        icons = [icon for icon, _ in units if icon]
        names = [name for icon, name in units if not icon]
        for cells, sep in ((icons, " "), (names, SEP)):
            if len(cells) > room:  # the number takes the room of two icons
                cells = [*cells[: room - 2], f"+{len(cells) - (room - 2)}"]
            if cells:
                rows.append(sep.join(cells))
    return [header("Not unlocked yet", "lock", f"· {plural(len(units), 'unit')}"), *rows]


def shorten_icons(blocks: Sequence[Sequence[str]], budget: int) -> Sequence[Sequence[str]]:
    """``blocks`` with the names in their icons cut, only as far as they need to be to fit in
    ``budget`` characters. Discord finds an icon by its number, not by this name (it needs 2
    letters), and a new account's page has over 130 of them."""
    names = [len(name) for block in blocks for line in block for name in _ICON_NAME.findall(line)]
    size = sum(len(line) + 1 for block in blocks for line in ("", *block)) - 2  # as pack_blocks joins them
    longest = letters = max(names, default=0)
    while letters > 2 and size - sum(n - letters for n in names if n > letters) > budget:
        letters -= 1
    if letters == longest:
        return blocks
    rest_of_name = re.compile(rf"(<a?:\w{{{letters}}})\w+(?=:\d+>)")
    return [[rest_of_name.sub(r"\1", line) for line in block] for block in blocks]


def row_width(row: str) -> float:
    """About how wide Discord's app draws a row of text and icons, in points: a little more than it
    is, rather than less."""
    text = _ICON_NAME.sub("", row.replace("**", ""))
    spaces = text.count(" ") + text.count("\xa0")
    letters = display_width(text) - spaces
    return ICON_POINTS * len(_ICON_NAME.findall(row)) + LETTER_POINTS * letters + SPACE_POINTS * spaces


def not_shown(pieces: Sequence[str]) -> str:
    """The note in place of ``pieces``: how many units they had, when they had any."""
    units = sum(len(_LEVEL_CHIP.findall(piece)) for piece in pieces)
    return MORE_NOT_SHOWN.replace("more", plural(units, "more unit"), 1) if units else MORE_NOT_SHOWN


def pack_blocks(
    blocks: Iterable[Sequence[str]],
    *,
    limit: int = DESC_LIMIT,
    budget: int = MESSAGE_BUDGET,
    max_pages: int = 10,
) -> list[str]:
    """Join blocks into embed descriptions (blank line between blocks), each under ``limit``
    characters and all together under ``budget``. A block is only split (between lines) when it
    is longer than ``limit`` by itself. What doesn't fit, even with short icon names, is dropped
    with a short note."""
    pieces: list[str] = []
    for block in shorten_icons([list(block) for block in blocks], budget):
        cur = ""
        for line in (ln[:limit] for ln in block if ln):
            if cur and len(cur) + 1 + len(line) > limit:
                pieces.append(cur)
                cur = line
            else:
                cur = f"{cur}\n{line}" if cur else line
        if cur:
            pieces.append(cur)
    pages: list[str] = []
    used = 0
    for i, piece in enumerate(pieces):
        joins = bool(pages) and len(pages[-1]) + 2 + len(piece) <= limit
        cost = len(piece) + (2 if joins else 0)
        rest = pieces[i + 1 :]
        # Room for the rest, or for the note when the rest is longer than that.
        reserve = min(sum(len(p) + 2 for p in rest), len(not_shown(rest)) + 2)
        if cost > budget - used - reserve or (not joins and len(pages) >= max_pages):
            note = not_shown(pieces[i:])
            if pages and len(pages[-1]) + 2 + len(note) <= limit:
                pages[-1] += "\n\n" + note
            elif len(pages) < max_pages:
                pages.append(note)
            break
        if joins:
            pages[-1] += "\n\n" + piece
        else:
            pages.append(piece)
        used += cost
    return pages or [""]


NO_UNITS = "No units found for this player."
# Where upgrades happen, each running alongside the others: (title, icon key, categories).
UPGRADE_BUCKETS = (
    ("Lab", "🧪", ("troops", "spells", "sieges")),
    ("Heroes", "heroes", ("heroes",)),
    ("Pets", "pets", ("pets",)),
    ("Squads", "squads", ("squads",)),
    ("Equipment", "equipment", ("equipment",)),
)
_RESOURCE_ORDER = ("Elixir", "Dark Elixir", "Gold", "shiny_ore", "glowy_ore", "starry_ore")


def resource_text(resource: str, amount: int) -> str:
    """``<elixir> 45.2M``: the resource's game icon (a name until it's uploaded) and amount."""
    icon = {
        "Elixir": ICONS["elixir"],
        "Dark Elixir": ICONS["dark"],
        "Gold": sym("res_gold", "Gold"),
        "shiny_ore": sym("res_shiny_ore", "Shiny"),
        "glowy_ore": sym("res_glowy_ore", "Glowy"),
        "starry_ore": sym("res_starry_ore", "Starry"),
    }.get(resource, resource)
    return f"{icon} {compact(amount)}"


def cost_time(seconds: int) -> str:
    """``12d 4h``, and whole days from 100 on (``1,434d``)."""
    days = seconds // 86400
    return f"{days:,}d" if days >= 100 else duration(seconds)


def cost_rows(place: str, units: Sequence[UnitLevel]) -> list[str]:
    """What ``units`` still take in one ``place``: time, resources, and how many of their levels are
    too new for the game data to have a cost ("+2 newer levels"; without the + when none has one). When
    that's too wide for a phone, which would part an icon from its amount, the resources get a row of
    their own."""
    known = [u.cost for u in units if u.cost is not None]
    total = sum(known, UpgradeCost())
    amounts = dict(total.resources)
    order = [r for r in _RESOURCE_ORDER if r in amounts]
    order += [r for r in amounts if r not in _RESOURCE_ORDER]
    time = [cost_time(total.seconds)] if total.seconds else []
    resources = [resource_text(r, amounts[r]) for r in order if amounts[r]]
    levels = sum(u.unknown_levels for u in units)
    newer = [f"{'+' if known else ''}{plural(levels, 'newer level')}"] if levels else []
    newer = [text.replace(" ", "\xa0") for text in newer]  # moves to the next row as a whole
    row = f"{place} {SEP.join([*time, *resources, *newer] or [MISSING])}"
    if not resources or row_width(row) <= PHONE_POINTS:
        return [row]
    return [f"{place} {SEP.join([*time, *newer])}".rstrip(), SEP.join(resources)]


def cost_lines(pending: Sequence[UnitLevel]) -> list[str]:
    """What's left in each place upgrades happen (lab, heroes, pets, ...)."""
    lines = []
    for title, icon, categories in UPGRADE_BUCKETS:
        todo = [u for u in pending if u.category in categories]
        if todo:
            lines += cost_rows(with_icon(ICONS.get(icon, icon), f"**{title}**"), todo)
    return lines


def cost_notes(pending: Sequence[UnitLevel], town_hall: int) -> list[str]:
    """What the rows of ``cost_lines`` and the units below them need explained, as small lines."""
    notes = []
    if any(counts_as_rushed(u) for u in pending):
        notes.append(f"`R` rushed: below the TH{town_hall - 1} max")
    if any(u.approximate for u in pending):
        notes.append(APPROX_NOTE)
    if any(u.unknown_levels for u in pending):
        notes.append("Newer levels: time and cost not known yet.")
    # Not for equipment: the game lowered what troops, spells, heroes and pets cost, and neither the
    # Gold Pass nor a boost saves ore.
    if any(u.cost is not None and u.category != "equipment" for u in pending):
        if month := costs_from():
            notes.append(f"As of {month}: the game has lowered many since.")
        notes.append("Without Gold Pass or boosts.")
    return [f"-# {note}" for note in notes]


def max_levels_line(prog: Progress) -> str:
    """``▰▰▰▱ **72.3%** of max levels``."""
    share = percent(prog.done, prog.total, empty=100)
    return f"{progress_bar(prog.done, prog.total)} **{share}** of max levels"


def units_blocks(units: Sequence[UnitLevel], town_hall: int) -> list[list[str]]:
    """/player units: every unit's level against its max at the player's Town Hall."""
    if not units:
        return [[header("Units", th_header_icon(town_hall, "📊"), f"at TH{town_hall}"), NO_UNITS]]
    _, prog = upgrade_progress(units)
    maxed = f"{sum(is_maxed(u) for u in units)}/{len(units)} maxed"
    blocks = [
        [
            header("Units", th_header_icon(town_hall, "📊"), f"at TH{town_hall}{SEP}{maxed}"),
            max_levels_line(prog),
        ]
    ]
    for group, members in group_units(units):
        cells = [
            (unit_label(u), level_text(u.level, u.max_for_th, u.approximate), "✓" if is_maxed(u) else "")
            for u in members
        ]
        done = sum(is_maxed(u) for u in members)
        blocks.append([group_header(group, f"· {done}/{len(members)} maxed"), *chip_grid(cells)])
    if any(u.approximate and not is_maxed(u) for u in units):
        blocks.append([f"-# {APPROX_NOTE}"])
    return blocks


def upgrades_blocks(
    units: Sequence[UnitLevel], town_hall: int, locked: Sequence[UnitLevel] = ()
) -> list[list[str]]:
    """/player upgrades: the time and resources left for each place upgrades happen (lab, heroes,
    pets, ...), the units below their max at the player's Town Hall per section, and the ones they
    haven't unlocked (``locked``), which no number counts."""
    icon = th_header_icon(town_hall, "⬆️")
    if not units:
        return [[header("Upgrades", icon, f"at TH{town_hall}"), NO_UNITS]]
    pending, prog = upgrade_progress(units)
    still_locked = [locked_block(locked)] if locked else []
    if not pending:
        what = "Every unlocked unit" if locked else "Everything"
        top = [header("Upgrades", icon, f"at TH{town_hall}"), f"{what} is maxed for TH{town_hall}. 🎉"]
        return [top, *still_locked]
    levels_left = sum(u.remaining for u in pending)
    blocks = [
        [
            header("Upgrades left", icon, f"at TH{town_hall}"),
            max_levels_line(prog),
            f"{plural(len(pending), 'upgrade', bold=True)}{SEP}{plural(levels_left, 'level', bold=True)}",
            *cost_lines(pending),
            *cost_notes(pending, town_hall),
        ]
    ]
    for group, members in group_units(units):
        todo = [u for u in members if u.remaining]
        if not todo:
            continue
        _, gp = upgrade_progress(members)
        cells = [
            (
                unit_label(u),
                level_text(u.level, u.max_for_th, u.approximate),
                " R" if counts_as_rushed(u) else "",
            )
            for u in todo
        ]
        done = f"· {percent(gp.done, gp.total, digits=0, empty=100)} done"
        # Until icons are uploaded, a line for each name: a phone has no room for two and their levels.
        blocks.append([group_header(group, done), *chip_grid(cells, max_per_row=1)])
    return blocks + still_locked


@dataclass(frozen=True)
class RushReport:
    lab: Progress  # done = levels missing below the previous TH's max
    heroes: Progress
    pets: Progress
    overall: Progress
    rushed: list[UnitLevel]
    skipped: int  # units whose previous-TH max isn't known (coc.py's data is behind the game)


def prev_max_unknown(u: UnitLevel) -> bool:
    """The unit's previous-Town-Hall max can't be known (coc.py's data is behind the game or
    doesn't have the unit), as opposed to the unit being locked at that Town Hall."""
    return u.max_for_prev_th is None and (u.approximate or not u.known)


def rush_report(units: Iterable[UnitLevel]) -> RushReport:
    """Rushed % for the lab (troops, spells, siege machines), heroes, pets and overall. Equipment
    isn't counted (see rushed_progress)."""
    units = list(units)
    rushed, overall = rushed_progress(units)
    _, lab = rushed_progress(u for u in units if u.category in LAB_CATEGORIES)
    _, heroes = rushed_progress(u for u in units if u.category == "heroes")
    _, pets = rushed_progress(u for u in units if u.category == "pets")
    skipped = sum(1 for u in units if u.category in RUSH_CATEGORIES and prev_max_unknown(u))
    return RushReport(lab, heroes, pets, overall, rushed, skipped)


def rushed_blocks(
    units: Sequence[UnitLevel], town_hall: int, locked: Sequence[UnitLevel] = ()
) -> list[list[str]]:
    """/player rushed: units below the previous Town Hall's max, with rushed percentages, and the
    units they could have unlocked there (``locked``), which no percentage counts."""
    if not units:
        return [[header("Rushed", th_header_icon(town_hall, "rushed"), f"at TH{town_hall}"), NO_UNITS]]
    r = rush_report(units)
    prev = town_hall - 1
    if r.rushed:
        shares = [("🧪", "Lab", r.lab), (ICONS["heroes"], "Heroes", r.heroes)]
        if r.pets.total:
            shares.append((ICONS["pets"], "Pets", r.pets))
        shares.append((th_header_icon(town_hall, "📊"), "Overall", r.overall))
        # One short line each, the percentage in bold beside its icon.
        top = [
            header("Rushed", "rushed", f"vs TH{prev} max"),
            *(f"{icon} {name} **{percent(p.done, p.total, round_up=True)}**" for icon, name, p in shares),
        ]
    else:
        top = [header("Not rushed", "done", "🎉")]
        if prev >= 1:
            top.append(f"Every {'unlocked ' if locked else ''}unit is at least TH{prev} max.")
    top.append(EQUIPMENT_NOTE)
    if r.skipped:
        top.append(f"-# {plural(r.skipped, 'unit')} skipped (TH{prev} max not known yet).")
    blocks = [top]
    for group, members in group_units(r.rushed):
        cells = [(unit_label(u), f"{u.level}/{u.max_for_prev_th}", "") for u in members]
        blocks.append([group_header(group, f"· {len(members)} rushed"), *chip_grid(cells)])
    if locked:
        blocks.append(locked_block(locked))
    return blocks


def fit(text: str, limit: int = FIELD_LIMIT, sep: str = SEP) -> str:
    """Cut a ``sep``-joined list to ``limit`` characters at an item boundary, ending with ``…``."""
    if len(text) <= limit:
        return text
    cut = text.rfind(sep, 0, limit - 2)
    return (text[:cut] if cut > 0 else text[: limit - 2]) + " …"


def unit_icon(name: str) -> str:
    """Uploaded emoji for a unit (spells may be listed without their " Spell" suffix)."""
    return EMOJIS.unit(name) or EMOJIS.unit(f"{name} Spell")


def unit_chips(units: Iterable[tuple[str, int]]) -> str:
    """``Barbarian King `95` · Archer Queen `95``` for the profile page (icon instead of the name
    when one is uploaded)."""
    return fit(SEP.join(f"{unit_icon(name) or escape_markdown(name)} {chip(level)}" for name, level in units))


# Lifetime stats come from achievements. The API stops counting at 2,000,000,000 (Gold Grab and
# Elixir Escapade reach it), so values at the cap are shown as "2B+".
ACHIEVEMENT_CAP = 2_000_000_000


def achievement_values(p: Any) -> dict[str, int]:
    """Achievement name -> value, from the raw API data (or coc.py's models)."""
    items = (getattr(p, "_raw_data", None) or {}).get("achievements")
    if items is None:
        items = [{"name": a.name, "value": a.value} for a in getattr(p, "achievements", None) or []]
    return {a["name"]: int(a.get("value") or 0) for a in items if a.get("name")}


def compact(n: int) -> str:
    """``18,282`` · ``74.5M`` · ``2B+`` (full numbers below a million)."""
    plus = "+" if n >= ACHIEVEMENT_CAP else ""
    # From 999,950,000 on it would round to "1000M".
    for start, size, suffix in ((999_950_000, 1_000_000_000, "B"), (1_000_000, 1_000_000, "M")):
        if n >= start:
            return f"{n / size:.1f}".removesuffix(".0") + suffix + plus
    return f"{n:,}"


def sym(name: str, fallback: str = "") -> str:
    """A game-symbol emoji (``ui_sword``, ``res_gold``, ...), or ``fallback`` until it's uploaded."""
    return EMOJIS.get(name) or fallback


def with_icon(icon: str, text: str) -> str:
    return f"{icon} {text}" if icon else text


def requirements(town_hall: int | None, trophies: int | None, builder_trophies: int | None) -> str:
    """What a clan asks of who wants to join, a line each. The game has Town Hall 1 and 0 trophies for a
    clan that asks for nothing."""
    lines = []
    if town_hall and town_hall > 1:
        lines.append(with_icon(EMOJIS.town_hall(town_hall), f"**TH{town_hall}+**"))
    if trophies:
        lines.append(f"{ICONS['trophy']} **{trophies:,}**")
    if builder_trophies:
        lines.append(f"{ICONS['trophy']} **{builder_trophies:,}** Builder Base")
    return "\n".join(lines) or "None"


def _stat(icon: str, label: str, value: str) -> str:
    """One profile line: ``{icon} **Label** value`` (one stat per line, so nothing wraps mid-value
    on phones)."""
    return with_icon(icon, f"**{label}** {value}")


def number(value: int | None) -> str:
    """``12,345``, or ``—`` when the API left the value out."""
    return f"{value:,}" if isinstance(value, int) else MISSING


def season_donations(tracked: tuple[int, int] | None, p: Any) -> tuple[int, int]:
    """(donated, received) this season: the larger of what ClashHero tracked (it keeps counting
    across clans) and the API's own season count (it covers time before tracking started)."""
    given, received = tracked or (0, 0)
    api_given, api_received = getattr(p, "donations", 0) or 0, getattr(p, "received", 0) or 0
    return max(given or 0, api_given), max(received or 0, api_received)


def builder_base_line(p: Any) -> str | None:
    """``🏆 **Builder Base** BH10 · 4,100 (best 4,300)``, or None before the Builder Base."""
    hall = getattr(p, "builder_hall", None)
    if not hall:
        return None
    trophies = getattr(p, "builder_base_trophies", None)
    best = getattr(p, "best_builder_base_trophies", None)
    parts = [f"BH{hall}"]
    if isinstance(trophies, int):
        best_text = f" (best {best:,})" if isinstance(best, int) and best > trophies else ""
        parts.append(f"{trophies:,}{best_text}")
    return _stat(sym("res_trophy", "🏆"), "Builder Base", SEP.join(parts))


def previous_names(history: Sequence[Any], current: str) -> list[tuple[str, str | None]]:
    """The names stored for a player (``Database.name_history``) other than ``current``, oldest
    first, each with the day the next one was first seen. None for the last stored name: they
    changed it while the bot didn't follow them, or went back to an older one."""
    next_seen = [r["first_seen"] for r in history[1:]] + [None]
    return [(r["name"], until) for r, until in zip(history, next_seen, strict=False) if r["name"] != current]


def profile_text(
    p: Any,
    *,
    discord_id: int | None = None,
    verified: bool = False,
    last_seen: str | datetime | None = None,
    season: tuple[int, int] | None = None,
    wins: tuple[int | None, int | None] = (None, None),
    names: Sequence[str] = (),
    country: Any = None,
    best_finish: Any = None,
) -> str:
    """The /player info description, in sections (season, other, all-time achievement stats,
    heroes), one stat per line.

    ``p`` is a coc.py Player; the rest comes from the database (linked Discord user, last seen,
    ``season``: donations given/received tracked this season, ``wins``: ranked attacks and defenses won
    in it (None: not known), earlier names, ``country``: a ``repos.ranks.Country`` once the player has
    been seen in their country's top 200; ``best_finish``: a ``repos.ranks.Finish``, the best season-end
    global rank in Legend I)."""
    # _log_embeds imports this module, so its helpers are imported where they're used.
    from clashhero.cogs._log_embeds import arrow

    a = achievement_values(p)
    trophy, castle = sym("res_trophy", "🏆"), sym("ui_donate_troops", "🏰")
    sword, shield = sym("ui_sword", "🗡️"), sym("ui_shield", "🛡️")
    league = league_name(p) or "Unranked"

    # Header: Town Hall, XP level, trophies, war stars; then league (and country when known).
    town_hall = getattr(p, "town_hall", None)
    weapon = getattr(p, "town_hall_weapon", None)
    th = f"{EMOJIS.town_hall(town_hall) or 'TH'} **{town_hall or MISSING}**"
    if weapon:
        th += f" (weapon {weapon})"
    head = [
        th,
        f"{sym('ui_xp', 'XP')} **{number(getattr(p, 'exp_level', None))}**",
        f"{trophy} **{number(getattr(p, 'trophies', None))}**",
        f"{sym('ui_war_star', '⭐')} **{number(getattr(p, 'war_stars', None))}**",
    ]
    lines = [" ".join(head), f"{EMOJIS.league(league)} {league}".strip()]
    if country:
        flag = flag_emoji(country.country_code)
        lines[-1] += SEP + f"{flag} {country.country_name}".strip()

    # Season: donations (blue ▲ given, red ▼ received, as in the donation log) and wins.
    given, received = season_donations(season, p)
    lines += ["", "**Season Stats**"]
    lines.append(_stat(castle, "Donated", f"{arrow('up', 'blue')} {given:,}"))
    lines.append(_stat(castle, "Received", f"{arrow('down')} {received:,}"))
    lines.append(_stat(sword, "Attacks Won", number(wins[0])))
    lines.append(_stat(shield, "Defense Won", number(wins[1])))

    # Other: the all-time trophy high (the API's bestTrophies, not a season finish), clan, etc.
    lines += ["", "**Other Stats**"]
    best = getattr(p, "best_trophies", None)
    best_text = f"{best:,} (all-time high)" if isinstance(best, int) else MISSING
    lines.append(_stat(trophy, "Best Trophies", best_text))
    if best_finish:  # best season-end global rank in Legend I (finished seasons only)
        finish = f"#{best_finish.rank:,} ({best_finish.trophies:,})"
        lines.append(_stat(EMOJIS.league(LEGEND_ONE) or trophy, "Best Finish", finish))
    builder = builder_base_line(p)
    if builder:
        lines.append(builder)
    clan = getattr(p, "clan", None)
    if clan:
        role = _enum(getattr(p, "role", None))
        clan_text = clan_once(clan.name, clan.tag, set())
        if role:
            clan_text += f" ({role_name(role)})"
    else:
        clan_text = "Not in a clan"
    lines.append(_stat(ICONS["clan"], "Clan", clan_text))
    pref = getattr(p, "war_opted_in", None)
    war_pref = MISSING
    if pref is not None:  # green ▲ in, red ▼ out, as in the war preference log
        war_pref = f"{arrow('up')} Opted in" if pref else f"{arrow('down')} Opted out"
    lines.append(_stat(sym("ui_war_star", "⚔️"), "War", war_pref))
    if last_seen:
        lines.append(_stat(sym("ui_stopwatch", "⏱️"), "Last Seen", ts(last_seen)))
    if discord_id:
        lines.append(_stat("🔗", "Discord", f"<@{discord_id}>" + (" ✅" if verified else "")))

    # All time, from achievements (the API caps loot at 2B: shown as "2B+").
    achievements = []
    loot = [
        f"{sym(emoji, label)} {compact(a[key])}"
        for key, emoji, label in (
            ("Gold Grab", "res_gold", "Gold"),
            ("Elixir Escapade", "res_elixir", "Elixir"),
            ("Heroic Heist", "res_dark_elixir", "DE"),
        )
        if key in a
    ]
    if loot:
        achievements.append(f"**Loot** {SEP.join(loot)}")  # all time, like the rest of the section
    for key, icon, label in (
        ("Friend in Need", castle, "Troops Donated"),
        ("Sharing is caring", sym("ui_donate_spells", "🧪"), "Spells Donated"),
        ("Siege Sharer", sym("ui_donate_sieges", "🪵"), "Siege Donated"),
        ("Conqueror", sword, "Attacks Won"),
        ("Unbreakable", shield, "Defense Won"),
        ("War League Legend", sym("ui_cwl_star", "⭐"), "CWL War Stars"),
        ("Games Champion", sym("ui_clan_games", "🎯"), "Clan Games Points"),
        ("Well Seasoned", sym("ui_challenge_points", "🎯"), "Challenge Points"),
        ("Aggressive Capitalism", sym("res_capital_gold", "🏰"), "Capital Gold Looted"),
    ):
        if key in a:
            achievements.append(_stat(icon, label, f"{a[key]:,}"))
    contributed = getattr(p, "clan_capital_contributions", None)
    if contributed is not None or "Most Valuable Clanmate" in a:
        value = a.get("Most Valuable Clanmate", contributed or 0)
        achievements.append(_stat(sym("res_capital_gold", "🏰"), "Capital Gold Contributed", f"{value:,}"))
    if achievements:
        lines += ["", "**Achievement Stats**", *achievements]

    heroes = home_units(p, "heroes")
    if heroes:
        lines += [
            "",
            "**Heroes**",
            SEP.join(f"{unit_icon(n) or escape_markdown(n)} **{lvl}**" for n, lvl in heroes),
        ]
    if names:
        lines += ["", f"**Previous Names** {escape_markdown(', '.join(names[-5:]))}"]
    return "\n".join(lines)


def _enum(v: Any) -> str:
    """An enum's value as text (coc.py roles, clan types, ...); "" for None."""
    return str(getattr(v, "value", v)) if v is not None else ""


# ------------------------------------------------------------------ clan history


MOVES_SHOWN = 20  # joins and leaves listed for a player; the older ones are only counted


def clan_once(name: str | None, tag: str, linked: set[str]) -> str:
    """A clan's name (its tag while the name isn't known), linked the first time it's on a page:
    ``linked`` are the clans that already were."""
    shown = shown_name(name, tag)
    text = tag if shown == tag else escape_markdown(shown)
    if tag in linked:
        return text
    linked.add(tag)
    return f"[{text}]({clan_link(tag)})"


def membership_lines(events: Sequence[Any], linked: set[str] | None = None) -> list[str]:
    """Joins (green ▲) and leaves (red ▼), newest first, each short enough for one line on a
    phone: the clan and the day. Then how many older ones there are. ``linked``: see clan_once."""
    from clashhero.cogs._log_embeds import arrow

    linked = set() if linked is None else linked
    lines = []
    for r in events[:MOVES_SHOWN]:
        icon, verb = (arrow("up"), "Joined") if r["kind"] == "join" else (arrow("down"), "Left")
        clan = clan_once(r["clan_name"], r["clan_tag"], linked)
        lines.append(f"{icon} {verb} **{clan}** {ts(r['occurred_at'], 'd')}")
    if len(events) > MOVES_SHOWN:
        lines.append(f"-# and {plural(len(events) - MOVES_SHOWN, 'earlier one')}")
    return lines


def season_name(season_id: str) -> str:
    """``Nov 2 – Nov 30, 2026`` for a season (28-day seasons don't line up with months, so a
    month name alone could name two of them)."""
    return season_label(season_by_id(season_id))


def history_blocks(
    current: tuple[str, str, str | None] | None,
    events: Sequence[Any],
    seasons: Sequence[Any],
) -> list[list[str]]:
    """/player Clan History page: the clan they're in now (``current`` is (name, tag, role) from
    the API), the clans they were seen in each season (``seasons``: rows of season_id, clan_tag,
    clan_name), and the joins and leaves ClashHero saw in tracked clans (newest first)."""
    linked: set[str] = set()
    now, names = "Not in a clan", {}
    if current:
        name, tag, role = current
        now, names = clan_once(name, tag, linked), {tag: name}
        if role:
            now += f" ({role_name(role)})"
    blocks = [[header("Clan History", "clan"), _stat(ICONS["clan"], "Now", now)]]
    by_season: dict[str, list[tuple[str | None, str]]] = {}
    for r in seasons:
        tag = r["clan_tag"]
        by_season.setdefault(r["season_id"], []).append((r["clan_name"] or names.get(tag), tag))
    if by_season:
        lines = []
        for season_id, clans in by_season.items():
            named = SEP.join(clan_once(name, tag, linked) for name, tag in clans if name)
            # Clans that aren't tracked have no name here, so they're only counted.
            rest = sum(not name for name, _ in clans)
            if named and rest:  # with no-break spaces, so a phone doesn't split it
                named += " " + f"and {plural(rest, 'other clan')}".replace(" ", "\xa0")
            lines.append(f"**{season_name(season_id)}** {named or plural(rest, 'clan')}")
        blocks.append([header("Seasons", "trophy"), *lines])
    if events:
        blocks.append([header("Joins and leaves", "time"), *membership_lines(events, linked)])
    if len(blocks) == 1:
        blocks[0].append("ClashHero hasn't seen this player in a tracked clan yet.")
    blocks.append(["-# Joins and leaves are only seen in clans ClashHero tracks."])
    return blocks


# ------------------------------------------------------------------ armies


_ARMY_CODE = r"([a-z]\d[a-z0-9_-]*(?<=\d))"  # the last thing in a code is a unit's number
# A blank inside a code, as in a link that was broken into two lines: behind a letter or a sign, where
# no code ends, or before what can only be more of it ("-6x7", "s2x5", "8-6x7").
_BLANK_IN_CODE = re.compile(r"(?<=\d[a-z_-])[\s\u200b]+(?=\d)|(?<=\d)[\s\u200b]+(?=\d*[hidusp-]\d+[empx]\d)")


def army_param(link: str) -> str:
    """The army code in a share link, or a code alone, without what was pasted along with it: a
    bracket, a quote or a word more would go into the link that copies the army."""
    text = _BLANK_IN_CODE.sub("", unquote(link).strip())
    if found := re.search(rf"army=\s*{_ARMY_CODE}", text) or re.match(_ARMY_CODE, text):
        return found[1]
    raise ValueError("That doesn't look like an army link.")


def army_link(param: str) -> str:
    return f"https://link.clashofclans.com/en?action=CopyArmy&army={param}"


@dataclass
class ArmySummary:
    troops: list[tuple[str, int, int | None]]  # (name, count, housing each: None when it isn't known)
    spells: list[tuple[str, int, int | None]]
    cc_troops: list[tuple[str, int]]
    cc_spells: list[tuple[str, int]]
    heroes: list[tuple[str, str | None, list[str]]]  # (hero, pet, equipment)

    @property
    def troop_space(self) -> int | None:
        return _space(self.troops)

    @property
    def spell_space(self) -> int | None:
        return _space(self.spells)


def _space(units: Sequence[tuple[str, int, int | None]]) -> int | None:
    """The housing space ``units`` take together, or None while it isn't known for one of them."""
    if any(each is None for _, _, each in units):
        return None
    return sum(n * each for _, n, each in units)


def _housing(unit: Any) -> int:
    try:
        return int(unit.housing_space or 0)
    except Exception:
        return 0


def summarize_army(recipe: Any) -> ArmySummary:
    """Summary of a parsed army link.

    Names come from ``services.army``, which knows units newer than coc.py's game data (coc.py
    shows an unknown ID as the first unit of its kind, e.g. Dragon Duke as Barbarian King)."""
    link = getattr(recipe, "link", None)
    if isinstance(link, str) and (army := parse_army(link)):
        return ArmySummary(
            troops=[(u.label, u.count, housing_space(u.kind, u.id)) for u in army.troops],
            spells=[(u.label, u.count, housing_space(u.kind, u.id)) for u in army.spells],
            cc_troops=[(u.label, u.count) for u in army.cc_troops],
            cc_spells=[(u.label, u.count) for u in army.cc_spells],
            heroes=[
                (h.hero.label, h.pet.label if h.pet else None, [e.label for e in h.equipment])
                for h in army.heroes
            ],
        )
    heroes = []
    for h in recipe.heroes_loadout or []:
        hero = getattr(getattr(h, "hero", None), "name", None) or "New hero"
        pet = getattr(getattr(h, "pet", None), "name", None)
        eq = [getattr(e, "name", "New equipment") for e in (getattr(h, "equipment", None) or []) if e]
        heroes.append((hero, pet, eq))
    return ArmySummary(
        troops=[(t.name, n, _housing(t)) for t, n in recipe.troops],
        spells=[(s.name, n, _housing(s)) for s, n in recipe.spells],
        cc_troops=[(t.name, n) for t, n in recipe.clan_castle_troops],
        cc_spells=[(s.name, n) for s, n in recipe.clan_castle_spells],
        heroes=heroes,
    )
