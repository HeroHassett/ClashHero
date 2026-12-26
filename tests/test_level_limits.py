"""Level limits per Town Hall that are newer than coc.py's game data (which has the ones of Dec
2025): from the tables in services/units.py, and from the levels players have."""

import logging

import coc
import pytest

from clashhero.services import army, units
from clashhero.services.units import unit_levels


@pytest.fixture
async def client():
    c = coc.Client(raw_attribute=True)
    c._load_static()
    return c


@pytest.fixture(autouse=True)
def nothing_learned():
    for seen in (units._above, units._learned, units._reported):
        seen.clear()
    yield
    for seen in (units._above, units._learned, units._reported):
        seen.clear()


KEYS = {"King": ("heroes", "Barbarian King"), "Duke": ("heroes", "Dragon Duke")}


def read(client, tag, town_hall, api_max=99, **levels):
    """The bot reads a player: their units by name (spaces as _)."""
    data = {"tag": tag, "name": "Alice", "townHallLevel": town_hall, "troops": [], "spells": [], "heroes": []}
    for short, level in levels.items():
        key, name = KEYS.get(short, (None, short.replace("_", " ")))
        key = key or ("spells" if name.endswith(" Spell") else "troops")
        data[key].append({"name": name, "level": level, "maxLevel": api_max, "village": "home"})
    return {u.name: u for u in unit_levels(coc.Player(data=data, client=client))}


def limits(client, town_hall, unit, level=1):
    (u,) = read(client, "#2PP", town_hall, **{unit: level}).values()
    return u.max_for_th, u.max_for_prev_th, u.approximate


# ------------------------------------------------------------------ the tables


@pytest.mark.parametrize(
    ("town_hall", "unit", "now", "before"),
    [
        (18, "King", 110, 100),  # the 2026 updates raised it at Town Hall 18 only
        (17, "King", 100, 95),
        (18, "Archer", 14, 13),
        (17, "Archer", 13, 12),
        (18, "Giant", 14, 13),  # not raised
        (14, "Earthquake_Spell", 6, 5),
        (16, "Earthquake_Spell", 7, 6),
        (17, "Earthquake_Spell", 7, 7),
        (18, "Earthquake_Spell", 8, 7),
        (18, "Valkyrie", 12, 12),
        (17, "Valkyrie", 12, 11),
        # Units coc.py's data doesn't have
        (15, "Duke", 10, None),
        (18, "Duke", 25, 20),
        (18, "Ruin_Witch", 4, 3),
        (18, "Sky_Wagon", 4, 2),
        (18, "Greedy_Raven", 10, None),  # unlocked at Town Hall 18
    ],
)
def test_limits_include_the_levels_of_2026(client, town_hall, unit, now, before):
    assert limits(client, town_hall, unit) == (now, before, False)


def test_squads_can_only_be_upgraded_at_town_hall_19(client):
    """The API says their max is 3 for everybody."""
    for town_hall in (8, 18):
        squad = read(client, "#2PP", town_hall, api_max=3, Barch_Squad=1)["Barch Squad"]
        assert (squad.max_for_th, squad.remaining, squad.approximate) == (1, 0, False)
    squad = read(client, "#2PP", 19, api_max=3, Barch_Squad=1)["Barch Squad"]
    assert (squad.max_for_th, squad.max_for_prev_th, squad.approximate) == (3, 1, False)
    # The same once coc.py's data ends at Town Hall 19: today the newest one's max is the API's.
    squad = units.unit_level("Barch Squad", "squads", 1, 3, None, 19, 19)
    assert (squad.max_for_th, squad.max_for_prev_th, squad.approximate) == (3, 1, False)


def test_a_unit_that_was_locked_before_isnt_called_unknown(client):
    from clashhero.cogs._info_embeds import rush_report

    r = rush_report(read(client, "#2PP", 18, Greedy_Raven=1, Archer=13).values())
    assert r.skipped == 0 and r.rushed == []


def test_the_tables_name_real_units():
    """A typo would go unnoticed: the limit would just not count."""
    tables = (units.NEWER_LEVELS, units.NEWER_UNITS, units.NEWER_EQUIPMENT)
    assert {name for table in tables for name in table} <= set(army._names().values())


# ------------------------------------------------------------------ learned from players


def test_a_level_two_players_have_is_the_limit(client):
    assert limits(client, 18, "Giant", 14) == (14, 13, False)
    assert read(client, "#A", 18, api_max=16, Giant=15)["Giant"].approximate  # one player: not sure yet
    giant = read(client, "#B", 18, api_max=16, Giant=15)["Giant"]
    assert (giant.max_for_th, giant.max_for_prev_th, giant.approximate) == (15, 13, False)
    assert limits(client, 18, "Giant", 14) == (15, 13, False)  # for everybody


def test_the_limit_is_the_level_both_players_reached(client):
    read(client, "#A", 18, Giant=17)
    read(client, "#B", 18, Giant=15)
    assert limits(client, 18, "Giant")[0] == 15
    read(client, "#C", 18, Giant=16)
    assert limits(client, 18, "Giant")[0] == 16


def test_one_player_read_twice_is_still_one_player(client):
    for level in (15, 15, 16):
        read(client, "#A", 18, Giant=level)
    assert limits(client, 18, "Giant")[0] == 14


def test_a_learned_limit_counts_at_higher_town_halls_but_never_at_lower_ones(client):
    for tag in ("#A", "#B"):
        read(client, tag, 17, Giant=15)
    assert limits(client, 16, "Giant") == (12, 11, False)
    assert limits(client, 17, "Giant") == (15, 12, False)
    assert limits(client, 18, "Giant") == (15, 15, False)


@pytest.mark.parametrize("town_halls", [(17, 18), (18, 17)])
def test_a_player_counts_for_the_town_halls_above_theirs(client, town_halls):
    """One at Town Hall 17 and one at 18, whoever is read first: enough for 18, not for 17."""
    for tag, town_hall in zip(("#A", "#B"), town_halls, strict=True):
        read(client, tag, town_hall, Wizard=15)
    assert limits(client, 17, "Wizard")[0] == 13
    assert limits(client, 18, "Wizard") == (15, 13, False)


def test_the_newest_town_hall_teaches_nothing_about_the_one_before(client):
    for tag in ("#A", "#B"):
        read(client, tag, 19, Giant=15)
    assert limits(client, 18, "Giant")[0] == 14


def test_a_unit_without_a_known_limit_stays_unknown(client):
    for tag in ("#A", "#B"):
        read(client, tag, 18, api_max=5, Brand_New_Troop=2)
    assert limits(client, 18, "Brand_New_Troop", 2) == (99, None, True)


def test_the_log_names_a_learned_limit_once(client, caplog):
    with caplog.at_level(logging.WARNING, logger=units.__name__):
        for tag in ("#A", "#B", "#C", "#A"):
            read(client, tag, 18, Giant=15)
        for tag in ("#A", "#B"):
            read(client, tag, 17, Giant=15)
    (record,) = caplog.records
    assert "Giant" in record.getMessage() and "15" in record.getMessage()
    assert "NEWER_LEVELS" in record.getMessage()
