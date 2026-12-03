import pytest

from clashhero.services.units import UnitLevel, strength_shares


def U(name, cat, level, max_th, max_prev):
    return UnitLevel(name, cat, level, max_th, max_prev)


def test_strength_shares_heroes_and_rushed():
    units = [
        U("Barbarian King", "heroes", 80, 100, 95),
        U("Archer Queen", "heroes", 100, 100, 95),
        U("Barbarian", "troops", 10, 12, 11),
        U("Rage Spell", "spells", 5, 6, 6),
        U("Giant Gauntlet", "equipment", 1, 27, 18),
    ]
    hero_pct, rushed_pct = strength_shares(units)
    assert hero_pct == pytest.approx(180 / 200)
    assert rushed_pct == pytest.approx(17 / 207)  # equipment isn't counted


def test_strength_shares_unknown():
    assert strength_shares([]) == (None, None)
    assert strength_shares([U("Barbarian King", "heroes", 5, None, None)]) == (None, None)


def test_strength_shares_leave_out_approximate_hero_maxes():
    # The bundled game data doesn't know this hero's levels yet, so its max is the game's overall
    # max: counting it would make the hero share look lower than it is.
    units = [
        U("Barbarian King", "heroes", 90, 100, 95),
        UnitLevel("Minion Prince", "heroes", 80, 95, None, approximate=True),
    ]
    assert strength_shares(units)[0] == pytest.approx(0.9)
    assert strength_shares(units[1:])[0] is None


def test_moved_names_still_import_from_the_player_card_module():
    from clashhero.cogs import _info_embeds
    from clashhero.services import units

    for name in ("UnitLevel", "Progress", "rushed_progress", "unit_levels", "static_top_town_hall"):
        assert getattr(_info_embeds, name) is getattr(units, name)
