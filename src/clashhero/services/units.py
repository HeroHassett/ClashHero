"""Unit levels against the max for a player's Town Hall: shared by the player card, the logs and
the collector (which stores hero and rushed shares for roster scoring)."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

import coc
from coc import PETS_ORDER, SEASONAL_SPELL_ORDER, SEASONAL_TROOP_ORDER, SIEGE_MACHINE_ORDER, SUPER_TROOP_ORDER

from clashhero.services.army import SQUADS, kind_names

log = logging.getLogger(__name__)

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


# The month the upgrade times and costs in coc.py's game data are from, by coc.py's version. The game
# has lowered many since, so /player upgrades names it. With a new coc.py, add its version here.
COSTS_FROM = {"4.0.0": "December 2025"}


def costs_from() -> str | None:
    """That month for the coc.py in use; None for a version nobody has looked at yet."""
    return COSTS_FROM.get(coc.__version__)


@dataclass(frozen=True)
class UpgradeCost:
    """Time and resources an upgrade takes, as coc.py's game data has them (see ``COSTS_FROM``):
    before Gold Pass discounts, boosts or assistants."""

    seconds: int = 0
    resources: tuple[tuple[str, int], ...] = ()  # (resource, amount): "Elixir", "shiny_ore", ...
    unknown: int = 0  # how many levels aren't in it: the data doesn't have the newest ones

    def __add__(self, other: UpgradeCost) -> UpgradeCost:
        totals = dict(self.resources)
        for resource, amount in other.resources:
            totals[resource] = totals.get(resource, 0) + amount
        return UpgradeCost(self.seconds + other.seconds, tuple(totals.items()), self.unknown + other.unknown)


@dataclass(frozen=True)
class UnitLevel:
    name: str
    category: str  # troops | spells | sieges | heroes | pets | equipment | squads
    level: int
    max_for_th: int | None  # max level at the player's TH
    max_for_prev_th: int | None  # max level at TH - 1 (None if locked there)
    approximate: bool = False  # coc.py's data is behind the game; max_for_th is the overall max
    known: bool = True  # the game data has this unit (else its previous-TH max is unknown)
    cost: UpgradeCost | None = None  # what's left to max_for_th; None when the data doesn't say

    @property
    def remaining(self) -> int:
        return max(0, (self.max_for_th or 0) - self.level)

    @property
    def unknown_levels(self) -> int:
        """How many of the remaining levels have no known time and cost."""
        return self.remaining if self.cost is None else self.cost.unknown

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


# coc.py's game data is from Dec 2025. Level limits the game has raised since, up to that data's
# newest Town Hall (18): {unit: {Town Hall: max level from there on}}, from the 2026 release notes
# (February, spring, June, August, November) and from players of these Town Halls.
NEWER_LEVELS: dict[str, dict[int, int]] = {
    "Barbarian": {18: 13},
    "Archer": {18: 14},
    "Goblin": {18: 10},
    "Balloon": {18: 13},
    "Dragon": {18: 13},
    "Baby Dragon": {18: 12},
    "Yeti": {18: 8},
    "Electro Titan": {18: 5},
    "Root Rider": {18: 4},
    "Hog Rider": {18: 15},
    "Valkyrie": {17: 12},
    "Golem": {18: 15},
    "Witch": {18: 8},
    "Lava Hound": {18: 8},
    "Headhunter": {18: 4},
    "Druid": {18: 6},
    "Rage Spell": {18: 7},
    "Freeze Spell": {18: 8},
    "Clone Spell": {18: 9},
    "Recall Spell": {18: 7},
    "Revive Spell": {18: 5},
    "Earthquake Spell": {14: 6, 16: 7, 18: 8},
    "Overgrowth Spell": {18: 5},
    "Ice Block Spell": {18: 6},
    "Battle Blimp": {18: 6},
    "Stone Slammer": {18: 6},
    "Siege Barracks": {18: 6},
    "Log Launcher": {18: 6},
    "Battle Drill": {18: 6},
    "Barbarian King": {18: 110},
    "Archer Queen": {18: 110},
    "Grand Warden": {18: 85},
    "Diggy": {18: 15},
    "Angry Jelly": {18: 15},
}
# The same for units that data doesn't have, from the Town Hall that unlocks them.
NEWER_UNITS: dict[str, dict[int, int]] = {
    "Dragon Duke": {15: 10, 16: 15, 17: 20, 18: 25},
    "Ruin Witch": {16: 2, 17: 3, 18: 4},
    "Angry Spell": {15: 1, 16: 2, 17: 3, 18: 4},
    "Heroic Spell": {17: 2, 18: 3},
    "Sky Wagon": {17: 2, 18: 4},
    "Greedy Raven": {18: 10},
    # A squad comes with each Town Hall from 8 on, and only Town Hall 19 can upgrade them.
    **{squad: {8 + i: 1, 19: 3} for i, (squad, _) in enumerate(SQUADS)},
}
# Equipment that data doesn't have, by the overall max the API gives it: the piece whose limits and
# ore costs count for it, as they are the same for every Common piece there (18) and for every Epic
# one (27). Epic pieces announced after November 17, 2026 cost less (Supercell: 3,550 Glowy and 430
# Starry Ore up to level 27, not 3,720 and 480), so until coc.py has one, its Glowy Ore shows about
# 5 % and its Starry Ore about 12 % too high.
_LIKE_EQUIPMENT = {18: "Barbarian Puppet", 27: "Giant Gauntlet"}
# The limits of the first Legendary piece, as in NEWER_UNITS. Below Town Hall 16 they are the levels
# players have reached: three more than an Epic piece. Supercell gave only the sum of all its costs,
# not each level's, so its levels count as newer ones without a cost.
NEWER_EQUIPMENT: dict[str, dict[int, int]] = {
    "Blizzard Axe": {8: 15, 10: 18, 12: 21, 14: 24, 15: 27, 16: 30, 18: 33},
}
_NEWER = NEWER_LEVELS | NEWER_UNITS | NEWER_EQUIPMENT
# What players show about the limits above, until the bot restarts (see _learn_limit).
_learned: dict[str, dict[int, int]] = {}  # {unit: {Town Hall: max level from there on}}
_above: dict[str, dict[int, dict[str, int]]] = {}  # {unit: {Town Hall: {player tag: level}}}
_reported: set[tuple[str, int]] = set()


def _limit(name: str, static: Any, th: int) -> int | None:
    """A unit's max level at Town Hall ``th``: the highest of coc.py's data, the tables above and
    what players have shown. None when it isn't known, or the unit is locked there."""
    limit = _max_for(static, th)
    for newer in (_NEWER.get(name, {}), _learned.get(name, {})):
        for since, level in newer.items():
            if since <= th and level > (limit or 0):
                limit = level
    return limit


def _learn_limit(name: str, static: Any, level: int, tag: str, town_hall: int, top_th: int) -> bool:
    """Take note that a player has ``name`` above its known limit: the game has raised it. The
    level that two players have reached is the limit from then on, at their Town Hall and the ones
    above. True when that's news."""
    if not _limit(name, static, town_hall):  # a unit nobody knows yet: there's no limit to be above
        return False
    here = _above.setdefault(name, {}).setdefault(town_hall, {})
    here[tag] = level
    if len(here) > 2:  # the two highest are enough
        del here[min(here, key=lambda t: here[t])]
    news = False
    for th in range(town_hall, top_th + 1):
        # A player who has moved up counts once, as they are now.
        seen = {t: lv for at in sorted(_above[name]) if at <= th for t, lv in _above[name][at].items()}
        both = sorted(seen.values())[-2] if len(seen) > 1 else 0
        if both > (_limit(name, static, th) or 0):
            _learned.setdefault(name, {})[th] = both
            news = True
            if (name, both) not in _reported:
                _reported.add((name, both))
                log.warning(
                    "%s: players at Town Hall %d have level %d, above the limit the bot knows. It counts "
                    "as the limit until a restart; add it to NEWER_LEVELS in services/units.py",
                    name,
                    th,
                    both,
                )
    return news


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


def _unlock_town_halls(client: Any) -> dict[str, int]:
    """{unit: the Town Hall that can unlock it}, for the home village's units that stay in the game
    (without equipment): the one its building needs for the level that unlocks it. {} when coc.py's
    data can't be read."""
    data = getattr(client, "_static_data", None)
    if not isinstance(data, dict) or not data:
        return {}
    items = [(i // 1_000_000, x) for i, x in data.items() if isinstance(i, int) and isinstance(x, dict)]
    building_levels = {
        (x.get("name"), lv.get("level")): lv.get("required_townhall")
        for group, x in items
        if group == 1 and x.get("village") == "home"
        for lv in x.get("levels") or []
        if isinstance(lv, dict)
    }
    unlocks = {name: min(levels) for name, levels in NEWER_UNITS.items()}
    for group, x in items:
        if group not in (4, 26, 28, 73) or x.get("is_seasonal") or x.get("super_troop"):
            continue
        th = building_levels.get((x.get("production_building"), x.get("production_building_level")))
        if th:
            unlocks[x["name"]] = th
    return unlocks


def locked_units(player: Any, units: Iterable[UnitLevel], town_hall: int) -> list[UnitLevel]:
    """What the player could have at Town Hall ``town_hall`` but hasn't unlocked (level 0);
    ``units`` are the ones they have."""
    have, heroes = {u.name for u in units}, kind_names("hero")
    locked = []
    for name, th in _unlock_town_halls(getattr(player, "_client", None)).items():
        if th > town_hall or name in have:
            continue
        if name in heroes:
            category = "heroes"
        else:
            category = "spells" if name.endswith(" Spell") else troop_kind(name)
        locked.append(UnitLevel(name, category, 0, None, None))
    return locked


def heroes_short(
    client: Any, levels: Mapping[str, int], town_hall: int | None
) -> dict[str, tuple[int, int]] | None:
    """The heroes below the most that the Town Hall before allows, each with its level and that limit;
    one that was never unlocked is at level 0. ``levels``: as they're stored with a player ("Hero:Archer
    Queen": 80). None: not known, as the game data doesn't have that Town Hall."""
    top = static_top_town_hall(client)
    if not town_hall or not top or town_hall - 1 > top:
        return None
    short = {}
    heroes = kind_names("hero")
    for name, unlocked_at in _unlock_town_halls(client).items():
        if name not in heroes or unlocked_at >= town_hall:
            continue
        limit = _limit(name, _static_unit(client, "heroes", name), town_hall - 1)
        level = levels.get(f"Hero:{name}", 0)
        if limit and level < limit:
            short[name] = (level, limit)
    return short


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
    """Time and resources from ``level`` up to ``target``, from coc.py's game data: as far as it
    goes when the newest levels are missing there (they're counted as ``unknown``, never guessed),
    and None when it has none of the steps."""
    if target is None:
        return None
    if level >= target:
        return UpgradeCost()
    rows = _level_rows(static)
    newest = max(rows, default=0)
    if level >= newest:
        return None
    try:
        resource = static._static_data.get("upgrade_resource")
    except Exception:
        resource = None
    seconds, totals = 0, {}
    for lv in range(level, min(target, newest)):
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
    return UpgradeCost(seconds, tuple(totals.items()), unknown=max(0, target - newest))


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

    The max comes from coc.py's game data and what's newer than it (see ``_limit``). When the
    player's Town Hall is newer than that data, the API's maxLevel (the game's overall max, which
    the newest Town Hall can reach) is the max; the previous Town Hall's max then still comes from
    the data. When the data is behind for a Town Hall it does list, the API's maxLevel is shown as
    an approximate ``~`` max. A unit coc.py's data has but locks at this Town Hall (TH1-2, before
    the Laboratory) is at its max."""
    known = static is not None or name in NEWER_UNITS or name in NEWER_EQUIPMENT
    max_th, max_prev = _limit(name, static, town_hall), _limit(name, static, town_hall - 1)
    approximate = False
    if top_th is not None and town_hall > top_th:
        candidates = [x for x in (max_th, api_max, level) if x]
        max_th = max(candidates) if candidates else None
        approximate = town_hall > top_th + 1  # two Town Halls ahead: the overall max may be higher
        if town_hall - 1 > top_th:
            max_prev = None
    elif static is not None and max_th is None:
        max_th = level
    elif max_th is None or level > max_th:
        # The data doesn't have this unit or its newest levels (it lags game updates): use the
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
    client, tag = getattr(player, "_client", None), getattr(player, "tag", None)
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
            if static is None and cat == "equipment" and (like := _LIKE_EQUIPMENT.get(u.get("maxLevel"))):
                static = _static_unit(client, cat, like)
            if _is_seasonal(static, name):
                continue
            unit = unit_level(name, cat, level, u.get("maxLevel"), static, th, top_th)
            above = unit.approximate and tag and top_th and th <= top_th
            if above and _learn_limit(name, static, level, tag, th, top_th):
                unit = unit_level(name, cat, level, u.get("maxLevel"), static, th, top_th)
            out.append(unit)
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
