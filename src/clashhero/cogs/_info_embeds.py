"""Pure helpers for the info / summary / export / army cogs (no Discord I/O)."""

from __future__ import annotations

import csv
import io
import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

from coc import (
    DARK_ELIXIR_TROOP_ORDER,
    ELIXIR_TROOP_ORDER,
    EQUIPMENT,
    HERO_ORDER,
    PETS_ORDER,
    SEASONAL_SPELL_ORDER,
    SEASONAL_TROOP_ORDER,
    SIEGE_MACHINE_ORDER,
    SPELL_ORDER,
    SUPER_TROOP_ORDER,
)
from discord.utils import escape_markdown

from clashhero.services.army import housing_space, parse_army
from clashhero.services.country_flags import flag_emoji
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import home_units, is_squad
from clashhero.utils.fmt import MISSING, clan_link, duration, pad, role_name, ts
from clashhero.utils.ranked import LEGEND_ONE, league_name
from clashhero.utils.seasons import season_by_id, season_label
from clashhero.utils.style import ICONS, SEP, bar, chip, chip_width, grid, header, summary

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


def render_th_distribution(dist: Sequence[tuple[int, int]]) -> str:
    total = sum(n for _, n in dist) or 1
    return (
        "\n".join(
            f"{EMOJIS.town_hall(th)}`TH{th:>2}` {'▰' * n} **{n}** ({n * 100 // total}%)" for th, n in dist
        )
        or "—"
    )


# ------------------------------------------------------------------ unit progress


@dataclass(frozen=True)
class UpgradeCost:
    """Time and resources an upgrade takes, at the game's base values (before Gold Pass
    discounts, boosts or assistants)."""

    seconds: int = 0
    resources: tuple[tuple[str, int], ...] = ()  # (resource, amount): "Elixir", "shiny_ore", ...

    def __add__(self, other: UpgradeCost) -> UpgradeCost:
        totals = dict(self.resources)
        for resource, amount in other.resources:
            totals[resource] = totals.get(resource, 0) + amount
        return UpgradeCost(self.seconds + other.seconds, tuple(totals.items()))


@dataclass(frozen=True)
class UnitLevel:
    name: str
    category: str  # troops | spells | sieges | heroes | pets | equipment | squads
    level: int
    max_for_th: int | None  # max level at the player's TH
    max_for_prev_th: int | None  # max level at TH - 1 (None if locked there)
    approximate: bool = False  # coc.py's data is behind the game; max_for_th is the overall max
    known: bool = True  # coc.py's game data has this unit (else its previous-TH max is unknown)
    cost: UpgradeCost | None = None  # what's left to max_for_th; None when the data doesn't say

    @property
    def remaining(self) -> int:
        return max(0, (self.max_for_th or 0) - self.level)

    @property
    def is_rushed(self) -> bool:
        return bool(self.max_for_prev_th) and self.level < (self.max_for_prev_th or 0)


@dataclass(frozen=True)
class Progress:
    done: int
    total: int

    @property
    def percent(self) -> float:
        return 100.0 * self.done / self.total if self.total else 100.0


RUSH_CATEGORIES = ("troops", "spells", "sieges", "heroes", "pets")


def rushed_progress(units: Iterable[UnitLevel]) -> tuple[list[UnitLevel], Progress]:
    """Units below their previous-TH max, and the % of levels missing vs previous-TH max.

    Rushed % = levels missing below previous-TH max / sum of previous-TH max levels.
    """
    rushed, missing, total = [], 0, 0
    for u in units:
        if u.category not in RUSH_CATEGORIES or not u.max_for_prev_th:
            continue
        total += u.max_for_prev_th
        gap = max(0, u.max_for_prev_th - u.level)
        missing += gap
        if gap:
            rushed.append(u)
    return rushed, Progress(missing, total)


def upgrade_progress(units: Iterable[UnitLevel]) -> tuple[list[UnitLevel], Progress]:
    """Units not maxed for the current TH, and overall % of levels completed."""
    pending, done, total = [], 0, 0
    for u in units:
        if not u.max_for_th:
            continue
        total += u.max_for_th
        done += min(u.level, u.max_for_th)
        if u.remaining:
            pending.append(u)
    return pending, Progress(done, total)


def _max_for(unit: Any, th: int) -> int | None:
    if unit is None or th <= 0:
        return None
    try:
        return unit.get_max_level_for_townhall(th)
    except Exception:
        return None


# Units coc.py lists among the seasonal ones although they stay in the game (coc.py's own data
# marks them permanent). Only used when the game data itself can't be read.
_PERMANENT_DESPITE_LISTS = frozenset({"Meteor Golem"})
_SEASONAL_FALLBACK = (set(SEASONAL_TROOP_ORDER) | set(SEASONAL_SPELL_ORDER)) - _PERMANENT_DESPITE_LISTS
# coc.py's game data: object id // 1,000,000 for troops, spells, heroes, pets and equipment.
_UNIT_ID_GROUPS = frozenset({4, 26, 28, 73, 90})
_top_th_cache: dict[int, int | None] = {}


def static_top_town_hall(client: Any) -> int | None:
    """The newest Town Hall coc.py's bundled game data knows units for (18 in coc.py 4.0), or
    None when the data can't be read."""
    data = getattr(client, "_static_data", None)
    if not isinstance(data, dict) or not data:
        return None
    key = id(data)
    if key not in _top_th_cache:
        top = 0
        for item_id, item in data.items():
            if not isinstance(item, dict) or not isinstance(item_id, int):
                continue
            if item_id // 1_000_000 not in _UNIT_ID_GROUPS:
                continue
            for lv in item.get("levels") or []:
                if isinstance(lv, dict):
                    top = max(top, int(lv.get("required_townhall") or 0))
        _top_th_cache[key] = top or None
    return _top_th_cache[key]


def _is_seasonal(static: Any, name: str) -> bool:
    """A seasonal (event) unit, left off the player pages: as coc.py's data says when it knows
    the unit (Meteor Golem is permanent there although coc.py's lists include it)."""
    if static is not None:
        return bool(getattr(static, "is_seasonal", False) or getattr(static, "is_super_troop", False))
    return name in _SEASONAL_FALLBACK


def _level_rows(static: Any) -> dict[int, dict]:
    """Level -> that level's game data (upgrade_time and upgrade_cost are for the step to the
    next level), from a coc.py static unit; {} when not available."""
    try:
        levels = static._static_data["levels"]
        return {int(lv["level"]): lv for lv in levels if isinstance(lv, dict) and "level" in lv}
    except Exception:
        return {}


def remaining_cost(static: Any, level: int, target: int | None) -> UpgradeCost | None:
    """Time and resources from ``level`` up to ``target``, from coc.py's game data; None when it
    doesn't have every step (levels newer than the data are unknown, never guessed)."""
    if target is None:
        return None
    if level >= target:
        return UpgradeCost()
    rows = _level_rows(static)
    if target not in rows:
        return None
    try:
        resource = static._static_data.get("upgrade_resource")
    except Exception:
        resource = None
    seconds, totals = 0, {}
    for lv in range(level, target):
        row = rows.get(lv)
        if row is None:
            return None
        seconds += int(row.get("upgrade_time") or 0)
        cost = row.get("upgrade_cost")
        if isinstance(cost, dict):  # equipment: ores
            for ore, amount in cost.items():
                if amount:
                    totals[ore] = totals.get(ore, 0) + int(amount)
        elif cost:
            if not resource:
                return None
            totals[resource] = totals.get(resource, 0) + int(cost)
    return UpgradeCost(seconds, tuple(totals.items()))


def unit_level(
    name: str,
    category: str,
    level: int,
    api_max: int | None,
    static: Any,
    town_hall: int,
    top_th: int | None,
) -> UnitLevel:
    """One unit's level against its max at the player's Town Hall (and the one before).

    The max comes from coc.py's game data. When the player's Town Hall is newer than that data,
    the API's maxLevel (the game's overall max, which the newest Town Hall can reach) is the max;
    the previous Town Hall's max then still comes from the data. When the data is behind for a
    Town Hall it does list, the API's maxLevel is shown as an approximate ``~`` max. A unit the
    data has but locks at this Town Hall (TH1-2, before the Laboratory) is at its max."""
    known = static is not None
    max_th, max_prev = _max_for(static, town_hall), _max_for(static, town_hall - 1)
    approximate = False
    if top_th is not None and town_hall > top_th:
        candidates = [x for x in (max_th, api_max, level) if x]
        max_th = max(candidates) if candidates else None
        approximate = town_hall > top_th + 1  # two Town Halls ahead: the overall max may be higher
        if town_hall - 1 > top_th:
            max_prev = None
    elif known and max_th is None:
        max_th = level
    elif max_th is None or level > max_th:
        # coc.py doesn't know this unit or its newest levels (it lags game updates): use the
        # game's overall max from the API, and leave the previous-TH max unknown so /player
        # rushed doesn't guess.
        max_th, max_prev, approximate = api_max, None, True
    cost = remaining_cost(static, level, max_th) if known and not approximate else None
    return UnitLevel(name, category, level, max_th, max_prev, approximate, known, cost)


def unit_levels(player: Any) -> list[UnitLevel]:
    """Home-village unit levels for a coc.py Player.

    Names and levels come from the raw API payload, which is always current. Per-Town-Hall max
    levels come from coc.py's bundled game data, looked up per unit (see ``unit_level`` for when
    it's behind the game). coc.py's own Player.troops can raise on levels it doesn't know, so
    it's only used as a fallback when no raw payload is available.
    """
    th = player.town_hall or 0
    raw = getattr(player, "_raw_data", None)
    if not isinstance(raw, dict):
        return _unit_levels_from_models(player, th)
    client = getattr(player, "_client", None)
    top_th = static_top_town_hall(client)
    super_troops = set(SUPER_TROOP_ORDER)
    out: list[UnitLevel] = []
    for key, default_cat in (
        ("troops", "troops"),
        ("spells", "spells"),
        ("heroes", "heroes"),
        ("heroEquipment", "equipment"),
    ):
        for u in raw.get(key) or []:
            name, level = u.get("name"), int(u.get("level") or 0)
            if not name or u.get("village", "home") != "home" or name in super_troops:
                continue
            cat = "pets" if name in PETS_ORDER else "sieges" if name in SIEGE_MACHINE_ORDER else default_cat
            if is_squad(name):
                cat = "squads"
            static = _static_unit(client, cat, name)
            if _is_seasonal(static, name):
                continue
            out.append(unit_level(name, cat, level, u.get("maxLevel"), static, th, top_th))
    return out


_STATIC_GETTERS = {
    "troops": lambda c, n: c.get_troop(n, True, 1),
    "sieges": lambda c, n: c.get_troop(n, True, 1),
    "spells": lambda c, n: c.get_spell(n, 1),
    "heroes": lambda c, n: c.get_hero(n, 1),
    "pets": lambda c, n: c.get_pet(n, 1),
    "equipment": lambda c, n: c.get_equipment(n, 1),
    "squads": lambda c, n: None,  # not in coc.py's game data yet
}


def _static_unit(client: Any, category: str, name: str) -> Any:
    if client is None:
        return None
    try:
        return _STATIC_GETTERS[category](client, name)
    except Exception:
        return None


def _unit_levels_from_models(player: Any, th: int) -> list[UnitLevel]:
    out: list[UnitLevel] = []

    def add(attr: str, category: str) -> None:
        try:
            units = getattr(player, attr, None) or []
        except Exception:  # coc.py can't parse a level it doesn't know
            return
        for u in units:
            if getattr(u, "is_super_troop", False) or getattr(u, "is_seasonal", False):
                continue
            if hasattr(u, "is_home_base") and not u.is_home_base:
                continue
            cat = "sieges" if getattr(u, "is_siege_machine", False) else category
            out.append(UnitLevel(u.name, cat, u.level, _max_for(u, th), _max_for(u, th - 1)))

    add("home_troops", "troops")
    add("spells", "spells")
    add("heroes", "heroes")
    add("pets", "pets")
    add("equipment", "equipment")
    return out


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
MORE_NOT_SHOWN = "-# … more not shown (too long for one Discord message)"

UNIT_GROUPS = ("troops", "dark", "squads", "spells", "heroes", "pets", "equipment", "sieges")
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
_DARK_TROOPS = frozenset(DARK_ELIXIR_TROOP_ORDER)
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
    """Rows of ``Name  10/14✓`` chips. Cells are (name, level text, mark). Takes as many chips
    per row as fit in ``columns`` monospace columns, and pads each column's chips to one width so
    the columns line up."""
    if not cells:
        return []
    icons = [unit_icon(name) for name, _, _ in cells]
    if all(icons):  # every unit has an uploaded icon: icon + level chip, more per row
        # Levels right-aligned and marks in their own column, so every "/" lines up.
        lw, mw = chip_width(lv for _, lv, _ in cells), chip_width(mark for _, _, mark in cells)
        chips = [
            f"{icon}{chip(pad(lv, lw, right=True) + pad(mark, mw))}"
            for icon, (_, lv, mark) in zip(icons, cells, strict=True)
        ]
        return grid(chips, 4)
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


def pack_blocks(
    blocks: Iterable[Sequence[str]],
    *,
    limit: int = DESC_LIMIT,
    budget: int = MESSAGE_BUDGET,
    max_pages: int = 10,
) -> list[str]:
    """Join blocks into embed descriptions (blank line between blocks), each under ``limit``
    characters and all together under ``budget``. A block is only split (between lines) when it
    is longer than ``limit`` by itself. What doesn't fit is dropped with a short note."""
    pieces: list[str] = []
    for block in blocks:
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
    used, reserve = 0, len(MORE_NOT_SHOWN) + 2
    for i, piece in enumerate(pieces):
        joins = bool(pages) and len(pages[-1]) + 2 + len(piece) <= limit
        cost = len(piece) + (2 if joins else 0)
        room = budget - used - (0 if i == len(pieces) - 1 else reserve)
        if cost > room or (not joins and len(pages) >= max_pages):
            if pages and len(pages[-1]) + reserve <= limit:
                pages[-1] += "\n\n" + MORE_NOT_SHOWN
            elif len(pages) < max_pages:
                pages.append(MORE_NOT_SHOWN)
            break
        if joins:
            pages[-1] += "\n\n" + piece
        else:
            pages.append(piece)
        used += cost
    return pages or [""]


NO_UNITS = "No units found for this player."
UNKNOWN_NOTE = "unknown: levels newer than ClashHero's game data, so their time and cost aren't shown"
BASE_COST_NOTE = "Times and costs are the game's base values (no Gold Pass or boosts)."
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


def cost_parts(units: Sequence[UnitLevel]) -> list[str]:
    """Time, then resources, left for ``units``, then how many of them have no known cost
    ("+2 unknown"; just "unknown" when none is known)."""
    known = [u.cost for u in units if u.cost is not None]
    unknown = len(units) - len(known)
    parts = []
    if known:
        total = sum(known, UpgradeCost())
        if total.seconds:
            parts.append(duration(total.seconds))
        amounts = dict(total.resources)
        order = [r for r in _RESOURCE_ORDER if r in amounts]
        order += [r for r in amounts if r not in _RESOURCE_ORDER]
        parts += [resource_text(r, amounts[r]) for r in order if amounts[r]]
    if unknown:
        parts.append(f"+{unknown} unknown" if known else "unknown")
    return parts or [MISSING]


def cost_lines(pending: Sequence[UnitLevel]) -> list[str]:
    """One line per place upgrades happen (lab, heroes, pets, ...): time and resources left."""
    lines = []
    for title, icon, categories in UPGRADE_BUCKETS:
        todo = [u for u in pending if u.category in categories]
        if todo:
            icon_text = ICONS[icon] if icon in ICONS else icon
            lines.append(with_icon(icon_text, f"**{title}** {SEP.join(cost_parts(todo))}"))
    return lines


def units_blocks(units: Sequence[UnitLevel], town_hall: int) -> list[list[str]]:
    """/player units: every unit's level against its max at the player's Town Hall."""
    if not units:
        return [[header("Units", th_header_icon(town_hall, "📊"), f"at TH{town_hall}"), NO_UNITS]]
    _, prog = upgrade_progress(units)
    maxed = sum(is_maxed(u) for u in units)
    blocks = [
        [
            header("Units", th_header_icon(town_hall, "📊"), f"at TH{town_hall}"),
            f"{progress_bar(prog.done, prog.total)} **{percent(prog.done, prog.total, empty=100)}**"
            f" of max levels{SEP}{maxed}/{len(units)} maxed",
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


def upgrades_blocks(units: Sequence[UnitLevel], town_hall: int) -> list[list[str]]:
    """/player upgrades: units below their max at the player's Town Hall, per section, with the
    time and resources left for each place upgrades happen (lab, heroes, pets, ...)."""
    icon = th_header_icon(town_hall, "⬆️")
    if not units:
        return [[header("Upgrades", icon, f"at TH{town_hall}"), NO_UNITS]]
    pending, prog = upgrade_progress(units)
    if not pending:
        return [[header("Upgrades", icon, f"at TH{town_hall}"), f"Everything is maxed for TH{town_hall}. 🎉"]]
    levels_left = sum(u.remaining for u in pending)
    blocks = [
        [
            header("Upgrades left", icon, f"at TH{town_hall}"),
            f"{plural(len(pending), 'upgrade', bold=True)}{SEP}{plural(levels_left, 'level', bold=True)}",
            *cost_lines(pending),
        ]
    ]
    for group, members in group_units(units):
        todo = [u for u in members if u.remaining]
        if not todo:
            continue
        _, gp = upgrade_progress(members)
        names = [unit_label(u) for u in todo]
        levels = [level_text(u.level, u.max_for_th, u.approximate) for u in todo]
        nw, lw = chip_width(names), chip_width(levels)
        rows = [
            chip(f"{pad(name, nw)} {pad(lv, lw, right=True)}")
            + (f" {chip('R')}" if counts_as_rushed(u) else "")
            for name, lv, u in zip(names, levels, todo, strict=True)
        ]
        blocks.append(
            [
                group_header(group),
                *rows,
                summary(
                    "time",
                    plural(len(todo), "upgrade"),
                    plural(sum(u.remaining for u in todo), "level"),
                    f"{percent(gp.done, gp.total, digits=0, empty=100)} done",
                ),
            ]
        )
    blocks.append(
        [
            f"{progress_bar(prog.done, prog.total)} **{percent(prog.done, prog.total, empty=100)}**"
            f" of TH{town_hall} max levels done"
        ]
    )
    notes = []
    if any(counts_as_rushed(u) for u in pending):
        notes.append(f"`R` rushed: below the TH{town_hall - 1} max")
    if any(u.approximate for u in pending):
        notes.append(APPROX_NOTE)
    if any(u.cost is None for u in pending):
        notes.append(UNKNOWN_NOTE)
    notes.append(BASE_COST_NOTE)
    blocks.append([f"-# {note}" for note in notes])
    return blocks


@dataclass(frozen=True)
class RushReport:
    lab: Progress  # done = levels missing below the previous TH's max
    heroes: Progress
    overall: Progress
    rushed: list[UnitLevel]
    skipped: int  # units whose previous-TH max isn't known (coc.py's data is behind the game)


def prev_max_unknown(u: UnitLevel) -> bool:
    """The unit's previous-Town-Hall max can't be known (coc.py's data is behind the game or
    doesn't have the unit), as opposed to the unit being locked at that Town Hall."""
    return u.max_for_prev_th is None and (u.approximate or not u.known)


def rush_report(units: Iterable[UnitLevel]) -> RushReport:
    """Rushed % for the lab (troops, spells, siege machines), heroes and overall (also pets).
    Equipment isn't counted (see rushed_progress)."""
    units = list(units)
    rushed, overall = rushed_progress(units)
    _, lab = rushed_progress(u for u in units if u.category in LAB_CATEGORIES)
    _, heroes = rushed_progress(u for u in units if u.category == "heroes")
    skipped = sum(1 for u in units if u.category in RUSH_CATEGORIES and prev_max_unknown(u))
    return RushReport(lab, heroes, overall, rushed, skipped)


def rushed_blocks(units: Sequence[UnitLevel], town_hall: int) -> list[list[str]]:
    """/player rushed: units below the previous Town Hall's max, with rushed percentages."""
    if not units:
        return [[header("Rushed", th_header_icon(town_hall, "rushed"), f"at TH{town_hall}"), NO_UNITS]]
    r = rush_report(units)
    prev = town_hall - 1
    if r.rushed:
        # One short line each, the percentage in bold beside its icon.
        top = [
            header("Rushed", "rushed", f"vs TH{prev} max"),
            *(
                f"{icon} {name} **{percent(p.done, p.total, round_up=True)}**"
                for icon, name, p in (
                    ("🧪", "Lab", r.lab),
                    (ICONS["heroes"], "Heroes", r.heroes),
                    (th_header_icon(town_hall, "📊"), "Overall", r.overall),
                )
            ),
        ]
    else:
        top = [header("Not rushed", "done", "🎉")]
        if prev >= 1:
            top.append(f"Every unit is at least TH{prev} max.")
    top.append(EQUIPMENT_NOTE)
    if r.skipped:
        top.append(f"-# {plural(r.skipped, 'unit')} skipped (TH{prev} max not known yet).")
    blocks = [top]
    for group, members in group_units(r.rushed):
        cells = [(unit_label(u), f"{u.level}/{u.max_for_prev_th}", "") for u in members]
        blocks.append([group_header(group, f"· {len(members)} rushed"), *chip_grid(cells)])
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
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M")):
        if n >= size:
            return f"{n / size:.1f}".removesuffix(".0") + suffix + plus
    return f"{n:,}"


def sym(name: str, fallback: str = "") -> str:
    """A game-symbol emoji (``ui_sword``, ``res_gold``, ...), or ``fallback`` until it's uploaded."""
    return EMOJIS.get(name) or fallback


def with_icon(icon: str, text: str) -> str:
    return f"{icon} {text}" if icon else text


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


def profile_text(
    p: Any,
    *,
    discord_id: int | None = None,
    verified: bool = False,
    last_seen: str | datetime | None = None,
    season: tuple[int, int] | None = None,
    names: Sequence[str] = (),
    country: Any = None,
    best_finish: Any = None,
) -> str:
    """The /player info description, in sections (season, other, all-time achievement stats,
    heroes), one stat per line.

    ``p`` is a coc.py Player; the rest comes from the database (linked Discord user, last seen,
    ``season``: donations given/received tracked this season, earlier names, ``country``: a
    ``repos.ranks.CountryRank`` when the player is in their country's top 200; ``best_finish``:
    a ``repos.ranks.Finish``, the best season-end global rank in Legend I)."""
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
        lines[-1] += f"{SEP}{flag_emoji(country.country_code)} {country.country_name}"

    # Season: donations (blue ▲ given, red ▼ received, as in the donation log) and wins.
    given, received = season_donations(season, p)
    lines += ["", "**Season Stats**"]
    lines.append(_stat(castle, "Donated", f"{arrow('up', 'blue')} {given:,}"))
    lines.append(_stat(castle, "Received", f"{arrow('down')} {received:,}"))
    lines.append(_stat(sword, "Attacks Won", number(getattr(p, "attack_wins", None) or 0)))
    lines.append(_stat(shield, "Defense Won", number(getattr(p, "defense_wins", None) or 0)))

    # Other: the all-time trophy high (the API's bestTrophies, not a season finish), clan, etc.
    lines += ["", "**Other Stats**"]
    best = getattr(p, "best_trophies", None)
    best_text = f"{best:,} (all-time high)" if isinstance(best, int) else MISSING
    lines.append(_stat(trophy, "Best Trophies", best_text))
    if best_finish:  # best season-end global rank in Legend I (finished seasons only)
        finish = f"#{best_finish.rank:,} ({best_finish.trophies:,})"
        legend = EMOJIS.league(LEGEND_ONE) or EMOJIS.league("Legend I")  # renamed in Nov 2026
        lines.append(_stat(legend or trophy, "Best Finish", finish))
    builder = builder_base_line(p)
    if builder:
        lines.append(builder)
    clan = getattr(p, "clan", None)
    if clan:
        role = _enum(getattr(p, "role", None))
        clan_text = f"[{escape_markdown(clan.name or clan.tag)}]({clan_link(clan.tag)})"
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


def membership_line(row: Any) -> str:
    """A join (green ▲) or leave (red ▼): the clan, linked, and when."""
    from clashhero.cogs._log_embeds import arrow

    joined = row["kind"] == "join"
    tag = row["clan_tag"]
    clan = f"[{escape_markdown(row['clan_name']) if row['clan_name'] else tag}]({clan_link(tag)})"
    verb = "Joined" if joined else "Left"
    return f"{arrow('up' if joined else 'down')} {verb} **{clan}** {ts(row['occurred_at'], 'f')}"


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
    the API), the joins and leaves ClashHero saw in tracked clans (newest first), and the clans
    they were seen in each season (``seasons``: rows of season_id, clan_tag, clan_name)."""
    if current:
        name, tag, role = current
        now = f"[{escape_markdown(name or tag)}]({clan_link(tag)})"
        if role:
            now += f" ({role_name(role)})"
    else:
        now = "Not in a clan"
    blocks = [[header("Clan History", "clan"), _stat(ICONS["clan"], "Now", now)]]
    if events:
        blocks.append([header("Joins and leaves", "time"), *(membership_line(r) for r in events)])
    by_season: dict[str, list[str]] = {}
    for r in seasons:
        tag = r["clan_tag"]
        by_season.setdefault(r["season_id"], []).append(
            f"[{escape_markdown(r['clan_name']) if r['clan_name'] else tag}]({clan_link(tag)})"
        )
    if by_season:
        blocks.append(
            [
                header("Seasons", "trophy"),
                *(f"**{season_name(sid)}** {SEP.join(clans)}" for sid, clans in by_season.items()),
            ]
        )
    if len(blocks) == 1:
        blocks[0].append("ClashHero hasn't seen this player in a tracked clan yet.")
    blocks.append(["-# Only clans ClashHero tracks: joins and leaves it saw, and clans per season."])
    return blocks


# ------------------------------------------------------------------ CSV


# Text starting with one of these is run as a formula by Excel and Google Sheets.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: Any) -> Any:
    """``value`` for a CSV cell: None as empty, and text a spreadsheet would run as a formula
    (a player named ``=HYPERLINK(...)``) quoted with a leading '. Numbers are left alone, so
    negative numbers stay numbers. (cogs/export.py has the same rule; it imports this module.)"""
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def to_csv(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> bytes:
    """A CSV file (UTF-8 with a BOM so Excel reads player names right) safe to open in a
    spreadsheet."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([safe_cell(h) for h in headers])
    for r in rows:
        w.writerow([safe_cell(v) for v in r])
    return buf.getvalue().encode("utf-8-sig")


def rows_from(records: Iterable[Any], columns: Sequence[str]) -> list[list[Any]]:
    """Pick ``columns`` out of sqlite Rows / dicts."""
    return [[r[c] for c in columns] for r in records]


# ------------------------------------------------------------------ armies


def army_param(link: str) -> str:
    """Extract the ``army`` value from a share link, or return the input if it's already raw."""
    link = link.strip()
    if "army=" not in link:
        if link and link[0] in "hidus" and any(ch.isdigit() for ch in link):
            return link
        raise ValueError("That doesn't look like an army link.")
    q = parse_qs(urlparse(link).query)
    if "army" in q:
        return q["army"][0]
    return link.split("army=", 1)[1].split("&", 1)[0]


def army_link(param: str) -> str:
    return f"https://link.clashofclans.com/en?action=CopyArmy&army={param}"


@dataclass
class ArmySummary:
    troops: list[tuple[str, int, int]]  # (name, count, housing each)
    spells: list[tuple[str, int, int]]
    cc_troops: list[tuple[str, int]]
    cc_spells: list[tuple[str, int]]
    heroes: list[tuple[str, str | None, list[str]]]  # (hero, pet, equipment)

    @property
    def troop_space(self) -> int:
        return sum(n * hs for _, n, hs in self.troops)

    @property
    def spell_space(self) -> int:
        return sum(n * hs for _, n, hs in self.spells)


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
        hero = getattr(getattr(h, "hero", None), "name", None) or "?"
        pet = getattr(getattr(h, "pet", None), "name", None)
        eq = [getattr(e, "name", "?") for e in (getattr(h, "equipment", None) or []) if e]
        heroes.append((hero, pet, eq))
    return ArmySummary(
        troops=[(t.name, n, _housing(t)) for t, n in recipe.troops],
        spells=[(s.name, n, _housing(s)) for s, n in recipe.spells],
        cc_troops=[(t.name, n) for t, n in recipe.clan_castle_troops],
        cc_spells=[(s.name, n) for s, n in recipe.clan_castle_spells],
        heroes=heroes,
    )
