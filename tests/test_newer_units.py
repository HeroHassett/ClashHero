"""Units newer than coc.py's lists. The API lists pets, siege machines and Squads with the troops."""

from types import SimpleNamespace as NS

import pytest

from clashhero.cogs._info_embeds import group_units
from clashhero.services import snapshots
from clashhero.services.units import troop_kind, unit_levels


def troops(**levels):
    return {
        "troops": [
            {"name": name.replace("_", " "), "level": level, "maxLevel": 20, "village": "home"}
            for name, level in levels.items()
        ]
    }


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Barbarian", "troops"),
        ("L.A.S.S.I", "pets"),
        ("Greedy Raven", "pets"),
        ("Wall Wrecker", "sieges"),
        ("Sky Wagon", "sieges"),
        ("Barch Squad", "squads"),
    ],
)
def test_every_name_in_the_troop_list_gets_its_own_kind(name, kind):
    assert troop_kind(name) == kind


def test_unit_pages_list_newer_units_under_their_own_title():
    raw = troops(Barbarian=12, Greedy_Raven=7, Sky_Wagon=3, Ruin_Witch=4)
    units = unit_levels(NS(_raw_data=raw, _client=None, town_hall=19))
    assert {group: [u.name for u in members] for group, members in group_units(units)} == {
        "troops": ["Barbarian"],
        "dark": ["Ruin Witch"],
        "pets": ["Greedy Raven"],
        "sieges": ["Sky Wagon"],
    }


def test_a_unit_stored_under_another_kind_isnt_new():
    """Players' levels are stored with their kind. The day a unit's kind becomes known, nobody
    has unlocked it: the upgrades log would post it for everybody who has it."""
    before = {"Troop:Barbarian": 12, "Troop:Greedy Raven": 7, "Troop:Sky Wagon": 3}
    now = snapshots.unit_levels(troops(Barbarian=12, Greedy_Raven=7, Sky_Wagon=3))
    assert set(now) == {"Troop:Barbarian", "Pet:Greedy Raven", "Siege:Sky Wagon"}
    assert snapshots.diff_units(before, now) == []
    later = snapshots.unit_levels(troops(Barbarian=12, Greedy_Raven=8, Sky_Wagon=3, Ruin_Witch=1))
    assert snapshots.diff_units(before, later) == [
        ("Pet", "Greedy Raven", 7, 8),
        ("Troop", "Ruin Witch", None, 1),
    ]


def test_home_units_counts_the_newest_pet_as_a_pet():
    p = NS(_raw_data=troops(Barbarian=12, Greedy_Raven=7, Sky_Wagon=3, Barch_Squad=1, Super_Barbarian=12))
    assert snapshots.home_units(p, "pets") == [("Greedy Raven", 7)]
    assert snapshots.home_units(p, "troops") == [("Barbarian", 12), ("Sky Wagon", 3)]
