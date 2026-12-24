"""Unit levels, maxes and upgrade costs for the player pages, against coc.py's bundled game data
(which stops at Town Hall 18)."""

import coc
import pytest

from clashhero.cogs._info_embeds import (
    BASE_COST_NOTE,
    NO_UNITS,
    UNKNOWN_NOTE,
    UnitLevel,
    UpgradeCost,
    chip_grid,
    cost_lines,
    remaining_cost,
    rush_report,
    rushed_blocks,
    static_top_town_hall,
    unit_levels,
    units_blocks,
    upgrades_blocks,
)
from clashhero.utils.fmt import duration


@pytest.fixture
async def client():
    # coc.Client takes the running event loop when it's made, so make it inside one.
    c = coc.Client(raw_attribute=True)
    c._load_static()
    return c


def unit(name, level, max_level, village="home"):
    return {"name": name, "level": level, "maxLevel": max_level, "village": village}


def player(client, town_hall, troops=(), spells=(), heroes=(), equipment=()):
    data = {
        "tag": "#2PP",
        "name": "Al",
        "townHallLevel": town_hall,
        "troops": list(troops),
        "spells": list(spells),
        "heroes": list(heroes),
        "heroEquipment": list(equipment),
    }
    return coc.Player(data=data, client=client)


def by_name(units):
    return {u.name: u for u in units}


def test_static_data_stops_at_th18(client):
    assert static_top_town_hall(client) == 18
    assert static_top_town_hall(None) is None


def test_th19_maxes_come_from_the_api(client):
    # coc.py's data stops at TH18: its "TH19 max" for the Barbarian King is its TH18 max (105).
    king = client.get_hero("Barbarian King", 1)
    assert king.get_max_level_for_townhall(19) == king.get_max_level_for_townhall(18) == 105
    p = player(
        client,
        19,
        troops=[unit("Archer", 13, 15), unit("Barch Squad", 1, 3)],
        heroes=[unit("Barbarian King", 105, 115), unit("Brand New Hero", 10, 25)],
    )
    units = by_name(unit_levels(p))
    bk = units["Barbarian King"]
    # The newest Town Hall reaches the game's overall max, so it isn't shown as maxed or as "~".
    assert (bk.max_for_th, bk.max_for_prev_th, bk.approximate) == (115, 110, False)
    assert bk.cost is None  # levels 106-115 aren't in the data: unknown, not guessed
    archer = units["Archer"]
    assert (archer.max_for_th, archer.max_for_prev_th, archer.approximate) == (15, 14, False)
    # Units nobody knows yet: exact max from the API, previous max unknown.
    new = units["Brand New Hero"]
    assert (new.max_for_th, new.max_for_prev_th, new.approximate, new.known) == (25, None, False, False)
    assert units["Barch Squad"].category == "squads"
    # Rushed vs TH18: known units are counted, only the unknown hero is skipped.
    report = rush_report(units.values())
    assert [u.name for u in report.rushed] == ["Archer", "Barbarian King"]
    assert report.skipped == 1
    page = "\n".join(line for block in upgrades_blocks(list(units.values()), 19) for line in block)
    assert "Barbarian King 105/115" in page and "~" not in page.replace(UNKNOWN_NOTE, "")


def test_maxed_th19_player_is_not_called_maxed_early(client):
    p = player(client, 19, heroes=[unit("Archer Queen", 105, 110)])
    blocks = upgrades_blocks(unit_levels(p), 19)
    assert "Everything is maxed" not in blocks[0][-1]
    assert blocks[0][1] == "**1** upgrade · **5** levels"


def test_meteor_golem_is_kept_and_seasonal_units_skipped(client):
    assert client.get_troop("Meteor Golem", True, 1).is_seasonal is False  # permanent in coc's data
    p = player(
        client,
        17,
        troops=[
            unit("Meteor Golem", 1, 3),
            unit("Ice Wizard", 3, 3),  # seasonal
            unit("Super Barbarian", 1, 1),  # super troop
            unit("Raged Barbarian", 20, 20, village="builderBase"),
        ],
        spells=[unit("Santa's Surprise", 1, 1)],  # seasonal spell
    )
    assert [u.name for u in unit_levels(p)] == ["Meteor Golem"]


def test_seasonal_fallback_without_game_data():
    from types import SimpleNamespace as NS

    raw = {"troops": [unit("Meteor Golem", 1, 3), unit("Ice Wizard", 3, 3)]}
    assert [u.name for u in unit_levels(NS(town_hall=17, _raw_data=raw))] == ["Meteor Golem"]


def test_th1_and_th2_units_are_at_their_max(client):
    # The data locks troops until the Laboratory (TH3); a TH2 Barbarian can't be upgraded yet.
    p = player(client, 2, troops=[unit("Barbarian", 1, 12), unit("Archer", 1, 13)])
    units = by_name(unit_levels(p))
    assert (units["Barbarian"].max_for_th, units["Barbarian"].approximate) == (1, False)
    assert units["Barbarian"].cost == UpgradeCost()
    assert upgrades_blocks(list(units.values()), 2)[0][1] == "Everything is maxed for TH2. 🎉"
    assert "~" not in "\n".join(line for b in units_blocks(list(units.values()), 2) for line in b)


def test_no_units_is_not_congratulated():
    for builder in (units_blocks, upgrades_blocks, rushed_blocks):
        blocks = builder([], 1)
        assert blocks[0][-1] == NO_UNITS, builder.__name__
        assert "🎉" not in "\n".join(blocks[0])


def test_remaining_cost_sums_each_step(client):
    archer = client.get_troop("Archer", True, 1)
    # Level 1 -> 2 is 1h and 20,000 Elixir, 2 -> 3 is 2h and 80,000 (coc.py's data).
    assert remaining_cost(archer, 1, 3) == UpgradeCost(3 * 3600, (("Elixir", 100_000),))
    assert remaining_cost(archer, 3, 3) == UpgradeCost()
    assert remaining_cost(archer, 13, 14) is None  # level 14 isn't in the data
    assert remaining_cost(None, 1, 3) is None
    # One new level doesn't make the cost of the levels before it unknown.
    known, newer = remaining_cost(archer, 11, 13), remaining_cost(archer, 11, 14)
    assert newer == UpgradeCost(known.seconds, known.resources, unknown=1)
    assert (known + newer + newer).unknown == 2
    gauntlet = client.get_equipment("Giant Gauntlet", 1)
    ores = remaining_cost(gauntlet, 1, 3)
    assert ores == UpgradeCost(0, (("shiny_ore", 360), ("glowy_ore", 20)))


def test_upgrade_page_shows_time_and_cost(client, monkeypatch):
    from clashhero.services.emojis import EMOJIS

    p = player(
        client,
        10,
        troops=[unit("Archer", 5, 13), unit("Minion", 4, 13), unit("L.A.S.S.I", 1, 15)],
        heroes=[unit("Barbarian King", 30, 105), unit("Brand New Hero", 1, 10)],
        equipment=[unit("Giant Gauntlet", 1, 27)],
    )
    units = unit_levels(p)
    lines = cost_lines([u for u in units if u.remaining])
    lab, heroes, dark_elixir, equipment, ores = lines
    assert lab.startswith("🧪 **Lab** ") and "🟣 " in lab and "⚫ " in lab  # Elixir and Dark Elixir
    assert heroes.startswith("👑 **Heroes** ") and dark_elixir.startswith("⚫ ")
    assert heroes.endswith(" · +9\xa0levels\xa0unknown")  # the hero coc.py doesn't know
    assert equipment == "🛡️ **Equipment**" and ores.startswith("Shiny ")  # no time: it's instant
    monkeypatch.setattr(EMOJIS, "_by_name", {"res_elixir": "<:res_elixir:1>", "res_shiny_ore": "<:o:2>"})
    lines = cost_lines([u for u in units if u.remaining])
    assert "<:res_elixir:1> " in lines[0] and "<:o:2> " in lines[-1]
    notes = upgrades_blocks(units, 10)[-1]
    assert f"-# {UNKNOWN_NOTE}" in notes and notes[-1] == f"-# {BASE_COST_NOTE}"


def test_unknown_costs_say_unknown():
    todo = [UnitLevel("Archer Queen", "heroes", 100, 110, 105)]  # no cost data
    assert cost_lines(todo) == ["👑 **Heroes** unknown"]
    known = [UnitLevel("Archer", "troops", 1, 2, None, cost=UpgradeCost(90_000, (("Elixir", 1_500_000),)))]
    assert cost_lines(known) == ["🧪 **Lab** 1d 1h · 🟣 1.5M"]


def test_a_cost_that_lacks_the_newest_level_counts_as_far_as_its_known(client):
    p = player(client, 18, troops=[unit("Archer", 11, 15), unit("Giant", 13, 15)])
    units = unit_levels(p)
    archer = by_name(units)["Archer"]
    assert archer.max_for_th == 14 and archer.cost.unknown == 1  # the data has levels 12 and 13, not 14
    total = by_name(units)["Giant"].cost + archer.cost
    lab = " · ".join(cost_lines(units))
    assert lab.startswith(f"🧪 **Lab** {duration(total.seconds)} · ")
    assert f"🟣 {total.resources[0][1] / 1e6:.0f}M" in lab and "+1\xa0level\xa0unknown" in lab
    assert f"-# {UNKNOWN_NOTE}" in upgrades_blocks(units, 18)[-1]


def test_unknown_costs_are_counted_in_levels(client):
    """The page's note explains them as levels, and one hero can have many."""
    # Town Hall 18 allows levels 110, 110 and 85, and the data ends at 105, 105 and 80.
    heroes = [unit("Barbarian King", 104, 115), unit("Archer Queen", 104, 115), unit("Grand Warden", 82, 90)]
    lines = cost_lines(unit_levels(player(client, 18, heroes=heroes)))
    assert lines[0].endswith(" · +13\xa0levels\xa0unknown")


def test_costs_too_wide_for_a_phone_show_the_resources_below():
    """A phone would end the row between an icon and its amount, or inside "+37 levels unknown"."""

    def lab(unknown):
        elixir, dark_elixir = ("Elixir", 277_500_000), ("Dark Elixir", 2_500_000)
        cost = UpgradeCost(287 * 86400 + 16 * 3600, (elixir, dark_elixir), unknown)
        return cost_lines([UnitLevel("Archer", "troops", 1, 50, None, cost=cost)])

    assert lab(0) == ["🧪 **Lab** 287d 16h · 🟣 277.5M · ⚫ 2.5M"]
    assert lab(37) == ["🧪 **Lab** 287d 16h · +37\xa0levels\xa0unknown", "🟣 277.5M · ⚫ 2.5M"]
    ores = UpgradeCost(0, (("shiny_ore", 710_220), ("glowy_ore", 49_720), ("starry_ore", 2_320)))
    gauntlet = UnitLevel("Giant Gauntlet", "equipment", 1, 27, None, cost=ores)
    assert cost_lines([gauntlet]) == ["🛡️ **Equipment**", "Shiny 710,220 · Glowy 49,720 · Starry 2,320"]


def test_chip_grid_icons_line_up_levels(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in ("barbarian", "giant", "goblin")})
    rows = chip_grid([("Barbarian", "12/12", "✓"), ("Giant", "13/14", ""), ("Goblin", "9/9", "✓")])
    # Levels right-aligned, the ✓ in its own column: every "/" in the same place.
    assert rows == ["<:barbarian:1>`12/12✓` <:giant:1>`13/14 ` <:goblin:1>`  9/9✓`"]
