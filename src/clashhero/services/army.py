"""Decode the game's army share codes: the battle log's ``armyShareCode`` and "copy army" links.

A code is a run of sections, each a letter followed by ``-``-separated entries:

- ``h`` heroes: ``<hero>[m<mode>][p<pet>][e<equipment>[_<equipment>]]``
- ``u`` troops and ``s`` spells: ``<count>x<id>``
- ``i`` clan castle troops and ``d`` clan castle spells: ``<count>x<id>``

e.g. ``h0p10e32_14-1p16e16_48u5x7-3x28s3x35-1x109``. IDs are offsets from each kind's base ID in
the game data. Names come from coc.py's bundled game data plus :data:`NEWER_IDS` for units it
doesn't know yet; anything still unknown keeps its ID with ``name=None`` (shown as "New troop") and
is logged once so it can be added.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

log = logging.getLogger(__name__)

BASE_IDS = {
    "troop": 4_000_000,
    "spell": 26_000_000,
    "hero": 28_000_000,
    "pet": 73_000_000,
    "equipment": 90_000_000,
}

# Units newer than coc.py's game data (checked Dec 2026). Worked out from the official API, which
# lists units in ID order, and by matching top players' equipped gear to their attack codes.
NEWER_IDS: dict[tuple[str, int], str] = {
    ("hero", 7): "Dragon Duke",
    ("pet", 17): "Greedy Raven",
    # The M.O.M.M.A Mass Troop Event (Nov 9 2026) gave 25 free M.O.M.M.As at TH10 and above; troop
    # 90 appears only in attacks from that day, up to 25 at a time, at TH10-17 and on top of full armies.
    ("troop", 90): "M.O.M.M.A",
    ("troop", 109): "Ruin Witch",  # also matches its 26 housing space in full armies
    ("troop", 188): "Sky Wagon",
    # Not confirmed: in Dec 2026 nearly every player brings 30 of it, and no player's API troop list
    # has it, as with event troops; the Fan Kit added the Frost Yeti as an event troop that month.
    ("troop", 208): "Frost Yeti",
    ("equipment", 16): "Monolith Arrow",
    ("equipment", 52): "Fire Heart",
    ("equipment", 53): "Rocket Backpack",
    ("equipment", 56): "Stun Blaster",
    ("equipment", 57): "Flame Blower",
    ("equipment", 59): "Electro Fangs",
    ("equipment", 60): "Revenge Deck",
    ("equipment", 61): "Portal Pendant",
    # The Barbarian King's Legendary equipment from the Craft Event (Dec 10 2026): first seen in
    # attack codes that morning, only ever on the King, and in thousands of attacks within a week.
    ("equipment", 63): "Blizzard Axe",
    # The API lists spells in ID order and puts these two after the Totem Spell (120), Angry
    # first. In TH19 attack codes (Dec 2026) the only spell IDs past 120 were 123 and 153, and
    # the one player with 153 in their own army has the Heroic Spell.
    ("spell", 123): "Angry Spell",
    ("spell", 153): "Heroic Spell",
}

# Squads (Town Hall 19 update): troop IDs 195-206 in unlock order, which is also the order the API
# lists them in. Barch (195), Minion (198), Balloon (199), Healer (203), P.E.K.K.A Titan (204) and
# Dragons (205) were confirmed by full TH19 armies adding up to the 352 housing space; the rest
# follow the same order. Names as the API spells them ("Dragons Squad").
SQUADS: tuple[tuple[str, int], ...] = (
    ("Barch Squad", 15),
    ("Giant Wizard Squad", 25),
    ("Wall Breaker Squad", 8),
    ("Minion Squad", 12),
    ("Balloon Squad", 16),
    ("Golem Witch Squad", 55),
    ("Hog Rider Squad", 48),
    ("Miner Squad", 48),
    ("Healer Squad", 70),
    ("P.E.K.K.A Titan Squad", 46),  # 44 at Squad level 3
    ("Dragons Squad", 85),
    ("Baby Dragon Squad", 26),  # 24 at Squad level 3
)
FIRST_SQUAD_ID = 195
NEWER_IDS.update({("troop", FIRST_SQUAD_ID + i): name for i, (name, _) in enumerate(SQUADS)})

# Army camp space, from full armies (352 troop and 11 spell space at TH19, Dec 2026): with 30 Frost
# Yetis or a Sky Wagon the rest still adds up to 352; a top player's Legend League armies hold 9
# spell space beside one Heroic Spell, and another player's armies 10 beside one Angry Spell.
NEWER_HOUSING: dict[tuple[str, int], int] = {
    ("troop", 90): 0,
    ("troop", 109): 26,
    ("troop", 188): 0,
    ("troop", 208): 0,
    ("spell", 123): 1,
    ("spell", 153): 2,
    **{("troop", FIRST_SQUAD_ID + i): space for i, (_, space) in enumerate(SQUADS)},
}

_STATIC_KEYS = {
    "troops": "troop",
    "spells": "spell",
    "heroes": "hero",
    "pets": "pet",
    "equipment": "equipment",
}

_SECTION = re.compile(
    r"h(?P<heroes>[^idus]+)"
    r"|i(?P<cc_troops>[\dx-]+)"
    r"|d(?P<cc_spells>[\dx-]+)"
    r"|u(?P<troops>[\dx-]+)"
    r"|s(?P<spells>[\dx-]+)"
)
_HERO = re.compile(r"(?P<hero>\d+)(?:m(?P<mode>\d+))?(?:p(?P<pet>\d+))?(?:e(?P<e1>\d+)(?:_(?P<e2>\d+))?)?")
_ITEM = re.compile(r"(?P<count>\d+)x(?P<id>\d+)")

_reported: set[tuple[str, int]] = set()


@cache
def _game_data() -> tuple[dict[tuple[str, int], str], dict[tuple[str, int], int]]:
    """(kind, id) -> in-game name, and -> housing space, from coc.py's game data + NEWER_IDS."""
    names: dict[tuple[str, int], str] = {}
    housing: dict[tuple[str, int], int] = {}
    try:
        import coc

        path = Path(coc.__file__).parent / "static" / "static_data.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for key, kind in _STATIC_KEYS.items():
            base = BASE_IDS[kind]
            for item in data.get(key) or []:
                if isinstance(item.get("_id"), int) and item.get("name"):
                    names.setdefault((kind, item["_id"] - base), item["name"])
                    if isinstance(item.get("housing_space"), int):
                        # siege machines fill the Workshop, not the army camps
                        siege = item.get("production_building") == "Workshop"
                        housing.setdefault((kind, item["_id"] - base), 0 if siege else item["housing_space"])
    except Exception:
        log.warning("Couldn't read coc.py's game data; army codes will show IDs", exc_info=True)
    names.update(NEWER_IDS)
    housing.update(NEWER_HOUSING)
    return names, housing


def _names() -> dict[tuple[str, int], str]:
    return _game_data()[0]


def kind_names(kind: str) -> frozenset[str]:
    """Every known unit name of ``kind`` ("pet", "equipment", ...), coc.py's and NEWER_IDS'."""
    return frozenset(name for (k, _), name in _names().items() if k == kind)


def housing_space(kind: str, unit_id: int) -> int | None:
    """Army camp space of a troop or spell (0 for siege machines), or None when the ID isn't known yet."""
    return _game_data()[1].get((kind, unit_id))


def unit_name(kind: str, unit_id: int) -> str | None:
    name = _names().get((kind, unit_id))
    if name is None and (kind, unit_id) not in _reported:
        _reported.add((kind, unit_id))
        log.warning("Unknown %s id %d in an army code; add it to army.NEWER_IDS", kind, unit_id)
    return name


@dataclass(frozen=True)
class Unit:
    kind: str  # troop | spell | hero | pet | equipment
    id: int
    name: str | None  # None when the ID isn't known yet
    count: int = 1

    @property
    def label(self) -> str:
        """The unit's name, or "New troop", "New spell", ... for one that came with a game update."""
        return self.name or f"New {self.kind}"


@dataclass(frozen=True)
class HeroLoadout:
    hero: Unit
    pet: Unit | None = None
    equipment: tuple[Unit, ...] = ()


@dataclass
class Army:
    heroes: list[HeroLoadout] = field(default_factory=list)
    troops: list[Unit] = field(default_factory=list)
    spells: list[Unit] = field(default_factory=list)
    cc_troops: list[Unit] = field(default_factory=list)
    cc_spells: list[Unit] = field(default_factory=list)

    def __bool__(self) -> bool:
        return any((self.heroes, self.troops, self.spells, self.cc_troops, self.cc_spells))

    def _units(self) -> list[Unit]:
        units = [*self.troops, *self.spells, *self.cc_troops, *self.cc_spells]
        for h in self.heroes:
            units += [h.hero, *(h.equipment), *([h.pet] if h.pet else [])]
        return units

    def names(self) -> set[str]:
        """Every known unit name in the army (for fetching icons)."""
        return {u.name for u in self._units() if u.name}

    def unknown(self) -> set[tuple[str, int]]:
        """(kind, id) of every unit this version can't name yet."""
        return {(u.kind, u.id) for u in self._units() if not u.name}


def _unit(kind: str, unit_id: int, count: int = 1) -> Unit:
    return Unit(kind, unit_id, unit_name(kind, unit_id), count)


def _items(text: str, kind: str) -> list[Unit]:
    out = []
    for part in text.split("-"):
        m = _ITEM.fullmatch(part)
        if m and int(m["count"]) > 0:
            out.append(_unit(kind, int(m["id"]), int(m["count"])))
    return out


def parse_army(code: str | None) -> Army:
    """Decode an army share code (or a full "copy army" link), with siege machines after the other
    troops: codes have them anywhere. Bad input gives an empty Army."""
    from clashhero.services.units import troop_kind  # imports this module

    army = Army()
    if not code:
        return army
    code = code.split("army=", 1)[-1].split("&", 1)[0]
    for m in _SECTION.finditer(code):
        if m["heroes"]:
            for entry in m["heroes"].split("-"):
                h = _HERO.fullmatch(entry)
                if not h:
                    continue
                pet = _unit("pet", int(h["pet"])) if h["pet"] else None
                gear = tuple(_unit("equipment", int(e)) for e in (h["e1"], h["e2"]) if e)
                army.heroes.append(HeroLoadout(_unit("hero", int(h["hero"])), pet, gear))
        elif m["troops"]:
            army.troops += _items(m["troops"], "troop")
        elif m["spells"]:
            army.spells += _items(m["spells"], "spell")
        elif m["cc_troops"]:
            army.cc_troops += _items(m["cc_troops"], "troop")
        elif m["cc_spells"]:
            army.cc_spells += _items(m["cc_spells"], "spell")
    for troops in (army.troops, army.cc_troops):
        troops.sort(key=lambda u: u.name is not None and troop_kind(u.name) == "sieges")
    return army


# ------------------------------------------------------------------ usage across many attacks


@dataclass(frozen=True)
class HeroUsage:
    """One hero across a set of attacks: how many brought it, its most-used equipment pair and
    pet, and how many of those attacks had exactly that pair / that pet."""

    hero: Unit
    uses: int
    equipment: tuple[Unit, ...] = ()
    equipment_uses: int = 0
    pet: Unit | None = None
    pet_uses: int = 0


@dataclass(frozen=True)
class ArmyUsage:
    """The most-used army: its troops and spells (in the order the player last had them), the
    clan castle most often seen with it, and how many attacks used those troops and spells."""

    army: Army
    uses: int


def _most_used(keys: Sequence) -> tuple | None:
    """The most frequent key; ties go to the one used last (``keys`` is chronological)."""
    counts = Counter(keys)
    if not counts:
        return None
    last = {k: i for i, k in enumerate(keys)}
    return max(counts, key=lambda k: (counts[k], last[k]))


def hero_usage(armies: Sequence[Army]) -> list[HeroUsage]:
    """Every hero brought in ``armies`` (chronological), most used first, each with its
    most-used equipment pair and pet. Equipment pairs match regardless of order."""
    loadouts: dict[int, list[HeroLoadout]] = {}
    for army in armies:
        for h in army.heroes:
            loadouts.setdefault(h.hero.id, []).append(h)
    out = []
    for runs in loadouts.values():
        hero = runs[-1].hero
        gear_keys = [tuple(sorted(e.id for e in h.equipment)) for h in runs if h.equipment]
        gear = _most_used(gear_keys)
        shown: tuple[Unit, ...] = ()
        if gear is not None:
            shown = next(
                h.equipment for h in reversed(runs) if tuple(sorted(e.id for e in h.equipment)) == gear
            )
        pet_keys = [h.pet.id for h in runs if h.pet]
        pet_id = _most_used(pet_keys)
        pet = next((h.pet for h in reversed(runs) if h.pet and h.pet.id == pet_id), None)
        out.append(
            HeroUsage(
                hero=hero,
                uses=len(runs),
                equipment=shown,
                equipment_uses=gear_keys.count(gear) if gear is not None else 0,
                pet=pet,
                pet_uses=pet_keys.count(pet_id) if pet is not None else 0,
            )
        )
    out.sort(key=lambda u: (-u.uses, u.hero.id))
    return out


def _units_key(units: Sequence[Unit]) -> tuple:
    return tuple(sorted((u.id, u.count) for u in units))


def common_army(armies: Sequence[Army]) -> ArmyUsage | None:
    """The troops and spells used most often across ``armies`` (chronological), exact counts
    included, with the clan castle most often seen alongside them (it's donated, so it varies
    on its own). None when no army has troops or spells."""
    own = [a for a in armies if a.troops or a.spells]
    keys = [(_units_key(a.troops), _units_key(a.spells)) for a in own]
    best = _most_used(keys)
    if best is None:
        return None
    matching = [a for a, k in zip(own, keys, strict=True) if k == best]
    latest = matching[-1]
    with_cc = [a for a in matching if a.cc_troops or a.cc_spells]
    cc_keys = [(_units_key(a.cc_troops), _units_key(a.cc_spells)) for a in with_cc]
    cc_best = _most_used(cc_keys)
    cc = next((a for a, k in zip(reversed(with_cc), reversed(cc_keys), strict=True) if k == cc_best), None)
    army = Army(
        troops=list(latest.troops),
        spells=list(latest.spells),
        cc_troops=list(cc.cc_troops) if cc else [],
        cc_spells=list(cc.cc_spells) if cc else [],
    )
    return ArmyUsage(army, len(matching))
