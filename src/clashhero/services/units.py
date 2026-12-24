"""Unit levels against the max for a player's Town Hall: shared by the player card, the logs and
the collector (which stores hero and rushed shares for roster scoring)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from typing import Any

from coc import PETS_ORDER, SEASONAL_SPELL_ORDER, SEASONAL_TROOP_ORDER, SIEGE_MACHINE_ORDER, SUPER_TROOP_ORDER

from clashhero.services.army import kind_names

# Siege machines coc.py's list doesn't have yet (newer pets are in army.NEWER_IDS).
NEWER_SIEGES = frozenset({"Sky Wagon"})
_SIEGES = frozenset(SIEGE_MACHINE_ORDER) | NEWER_SIEGES


@cache
def _pets() -> frozenset[str]:
    return frozenset(PETS_ORDER) | kind_names("pet")


def is_squad(name: str) -> bool:
    """Squads (Town Hall 19 update) come in the API's troop list: "Barch Squad", "Dragons Squad"."""
    return name.endswith(" Squad")


def troop_kind(name: str) -> str:
    """What a unit in the API's troop list is: "troops", "pets", "sieges" or "squads". The API lists
    them all as troops, and coc.py's own lists lag behind the game."""
    if is_squad(name):
        return "squads"
    if name in _pets():
        return "pets"
    return "sieges" if name in _SIEGES else "troops"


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
            cat = troop_kind(name) if key == "troops" else default_cat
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


def strength_shares(units: Iterable[UnitLevel]) -> tuple[float | None, float | None]:
    """(hero share, rushed share), both 0..1, for roster scoring.

    Hero share = combined hero levels / their combined max at the player's Town Hall (heroes whose
    max isn't known, or is only the game's overall max, are left out). Rushed share = levels
    missing below the previous Town Hall's max, as /player rushed counts them. None when there's
    nothing to measure."""
    units = list(units)
    heroes = [u for u in units if u.category == "heroes" and u.max_for_th and not u.approximate]
    hero_max = sum(u.max_for_th or 0 for u in heroes)
    hero_pct = min(1.0, sum(min(u.level, u.max_for_th or 0) for u in heroes) / hero_max) if hero_max else None
    _, rushed = rushed_progress(units)
    rushed_pct = rushed.done / rushed.total if rushed.total else None
    return hero_pct, rushed_pct
