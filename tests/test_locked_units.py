"""Units a player could have unlocked by now but hasn't: a line on /player rushed and upgrades."""

from types import SimpleNamespace as NS

import coc
import pytest

from clashhero.cogs._info_embeds import UnitLevel, rush_report, rushed_blocks, upgrades_blocks
from clashhero.cogs.info import render_player_page
from clashhero.services.emojis import EMOJIS, slug
from clashhero.services.snapshots import unit_levels as stored_levels
from clashhero.services.units import heroes_short, locked_units, unit_levels


@pytest.fixture
async def client():
    c = coc.Client(raw_attribute=True)
    c._load_static()
    return c


def player(client, town_hall, *troops):
    troops = [{"name": n, "level": 1, "maxLevel": 20, "village": "home"} for n in troops]
    data = {"tag": "#2PP", "name": "Alice", "townHallLevel": town_hall, "troops": troops, "heroes": []}
    return coc.Player(data=data, client=client)


def locked(client, town_hall, *troops):
    """{unit: kind} that a player with just these troops could have by this Town Hall."""
    p = player(client, 19, *troops)
    return {u.name: u.category for u in locked_units(p, unit_levels(p), town_hall)}


# ------------------------------------------------------------------ which units


def test_units_the_town_hall_allows_and_the_player_lacks(client):
    have = ("Barbarian", "Archer", "Goblin", "Giant")
    assert locked(client, 4, *have) == {"Wall Breaker": "troops", "Balloon": "troops"}
    more = {"Wizard": "troops", "Lightning Spell": "spells"}
    assert locked(client, 5, *have) == {"Wall Breaker": "troops", "Balloon": "troops"} | more
    assert locked(client, 0) == {}


def test_units_newer_than_the_game_data_count_from_the_town_hall_that_unlocks_them(client):
    newer = {"Dragon Duke": "heroes", "Angry Spell": "spells", "Ruin Witch": "troops"}
    assert newer.items() <= locked(client, 16).items()
    newest = {"Heroic Spell": "spells", "Sky Wagon": "sieges"}
    assert not newest.keys() & locked(client, 16).keys()
    assert newest.items() <= locked(client, 17).items()
    assert "Greedy Raven" not in locked(client, 17)
    assert locked(client, 18)["Greedy Raven"] == "pets"


def test_squads_are_unlocked_one_per_town_hall(client):
    """From Town Hall 8 on, always in the same order."""

    def squads(town_hall, *have):
        return [name for name, kind in locked(client, town_hall, *have).items() if kind == "squads"]

    assert squads(7) == []
    assert squads(8) == ["Barch Squad"]
    assert squads(11, "Barch Squad", "Giant Wizard Squad") == ["Wall Breaker Squad", "Minion Squad"]
    assert len(squads(18)) == 11 and squads(19) == [*squads(18), "Baby Dragon Squad"]


def test_only_home_village_units_that_stay_in_the_game(client):
    names = set(locked(client, 19))
    assert {"Barbarian King", "Meteor Golem", "Wall Wrecker", "Frosty"} <= names
    assert not names & {
        "Super Barbarian",
        "Ice Wizard",
        "Santa's Surprise",
        "Raged Barbarian",
        "Barbarian Puppet",
        "Blizzard Axe",
    }


def test_without_game_data_nothing_is_called_locked():
    assert locked_units(NS(_client=None), [], 18) == []


# ------------------------------------------------------------------ the pages

UNITS = [UnitLevel("Archer", "troops", 10, 13, 12), UnitLevel("Giant", "troops", 13, 13, 12)]
MISSING = [
    UnitLevel("Rage Spell", "spells", 0, None, None),
    UnitLevel("Golem", "troops", 0, None, None),
    UnitLevel("Wizard", "troops", 0, None, None),
]


def test_rushed_page_ends_with_the_units_not_unlocked():
    page = rushed_blocks(UNITS, 17, MISSING)
    # In the pages' order: troops, Dark Elixir troops, spells, ...
    assert page[-1] == ["🔒 **Not unlocked yet** · 3 units", "Wizard · Golem · Rage Spell"]
    assert page[:-1] == rushed_blocks(UNITS, 17)  # they change no percentage


def test_upgrades_page_ends_with_the_same_line():
    page = upgrades_blocks(UNITS, 17, MISSING)
    assert page[-1] == ["🔒 **Not unlocked yet** · 3 units", "Wizard · Golem · Rage Spell"]
    assert page[:-1] == upgrades_blocks(UNITS, 17)


def test_a_page_with_locked_units_doesnt_say_every_unit():
    maxed = UNITS[1:]
    assert "Every unlocked unit is at least TH16 max." in rushed_blocks(maxed, 17, MISSING)[0]
    assert "Every unit is at least TH16 max." in rushed_blocks(maxed, 17)[0]
    page = upgrades_blocks(maxed, 17, MISSING[:1])
    assert page[0][1] == "Every unlocked unit is maxed for TH17. 🎉"
    assert page[1:] == [["🔒 **Not unlocked yet** · 1 unit", "Rage Spell"]]
    assert upgrades_blocks(maxed, 17)[0][1] == "Everything is maxed for TH17. 🎉"


@pytest.mark.parametrize(("count", "shown", "rest"), [(11, 11, ""), (12, 9, " +3"), (28, 9, " +19")])
def test_the_icons_stay_on_one_line_of_a_phone(monkeypatch, count, shown, rest):
    missing = [UnitLevel(f"Unit {i}", "troops", 0, None, None) for i in range(count)]
    icons = {slug(u.name): f"<:{slug(u.name)}:{i}>" for i, u in enumerate(missing)}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    title, row = rushed_blocks(UNITS, 17, missing)[-1]
    assert title.endswith(f"· {count} units")
    assert row == " ".join(list(icons.values())[:shown]) + rest
    # 18 points an icon, 3.6 a space, about 9 a letter: a phone 360 wide has 244 for text.
    assert 18 * shown + 3.6 * (shown - 1) + 9 * len(rest) <= 244


def upload(monkeypatch, *names):
    """{unit: its icon}, as Discord has them once they are uploaded."""
    icons = {name: f"<:{slug(name)}:{i}>" for i, name in enumerate(names, start=1)}
    monkeypatch.setattr(EMOJIS, "_by_name", {slug(name): icon for name, icon in icons.items()})
    return icons


def test_up_to_three_units_have_their_names_beside_the_icons(monkeypatch):
    """A lone icon says little to somebody who has never had the unit, and there's room. No heading
    says here which one is a spell, so its name does."""
    icon = upload(monkeypatch, "Rage Spell", "Golem", "Wizard", "Giant")
    row = f"{icon['Wizard']} Wizard · {icon['Golem']} Golem · {icon['Rage Spell']} Rage Spell"
    for page in (rushed_blocks(UNITS, 17, MISSING), upgrades_blocks(UNITS, 17, MISSING)):
        assert page[-1] == ["🔒 **Not unlocked yet** · 3 units", row]
    four = [*MISSING, UnitLevel("Giant", "troops", 0, None, None)]
    order = ("Giant", "Wizard", "Golem", "Rage Spell")
    assert rushed_blocks(UNITS, 17, four)[-1][1:] == [" ".join(icon[name] for name in order)]


def test_long_names_beside_their_icons_get_a_line_each_on_a_phone(monkeypatch):
    names = ("Golem Witch Squad", "P.E.K.K.A Titan Squad", "Baby Dragon Squad")
    icon = upload(monkeypatch, *names)
    squads = [UnitLevel(name, "squads", 0, None, None) for name in names]
    assert rushed_blocks(UNITS, 17, squads)[-1][1:] == [f"{icon[name]} {name}" for name in names]


def test_a_unit_without_an_icon_is_named_and_the_others_keep_theirs(monkeypatch):
    icon = upload(monkeypatch, "Wizard", "Golem", "Rage Spell", "Balloon")
    new = UnitLevel("Brand_New Troop", "troops", 0, None, None)
    assert rushed_blocks(UNITS, 17, [MISSING[2], new])[-1][1:] == [
        f"{icon['Wizard']} Wizard · Brand\\_New Troop"
    ]
    many = [*MISSING, UnitLevel("Balloon", "troops", 0, None, None), new]
    order = ("Balloon", "Wizard", "Golem", "Rage Spell")
    assert rushed_blocks(UNITS, 17, many)[-1][1:] == [
        " ".join(icon[name] for name in order),
        "Brand\\_New Troop",
    ]


async def test_rushed_counts_what_the_town_hall_before_allowed(client, db):
    p = player(client, 5, "Barbarian", "Archer", "Goblin", "Giant", "Wall Breaker")

    async def get_player(tag):
        return p

    bot = NS(coc=NS(get_player=get_player), db=db, collector=None)
    text = {}
    for name in ("units", "upgrades", "rushed"):
        [e], _ = await render_player_page(bot, None, "#2PP", name)
        text[name] = e.description
    assert "· 1 unit\nBalloon" in text["rushed"]
    assert "· 3 units\nBalloon · Wizard · Lightning Spell" in text["upgrades"]
    assert "Not unlocked" not in text["units"]


# ------------------------------------------------------------------ heroes below the last Town Hall's max


def raw_heroes(**levels):
    return [{"name": n.replace("_", " "), "level": x, "village": "home"} for n, x in levels.items()]


def stored(**levels):
    """Hero levels as the bot stores them with a player."""
    return stored_levels({"heroes": raw_heroes(**levels)})


def test_heroes_are_measured_against_the_town_hall_before(client):
    """At Town Hall 12 by the limits of 11; the Royal Champion comes later."""
    levels = stored(Barbarian_King=50, Archer_Queen=48, Minion_Prince=12, Grand_Warden=25)
    assert heroes_short(client, levels, 12) == {"Archer Queen": (48, 50), "Minion Prince": (12, 30)}
    assert heroes_short(client, levels, 7) == {}  # no hero could be had before


def test_a_hero_that_was_never_unlocked_is_short_of_all_its_levels(client):
    assert heroes_short(client, stored(Barbarian_King=30, Archer_Queen=30), 10) == {"Minion Prince": (0, 10)}


def test_missing_hero_levels_add_up_to_those_of_the_rushed_page(client):
    levels = {"Barbarian_King": 97, "Archer_Queen": 110, "Minion_Prince": 60, "Grand_Warden": 85}
    levels |= {"Royal_Champion": 55, "Dragon_Duke": 3}
    p = player(client, 19)
    p._raw_data["heroes"] = [{**hero, "maxLevel": 110} for hero in raw_heroes(**levels)]
    missing = heroes_short(client, stored(**levels), 19)
    assert missing == {"Barbarian King": (97, 110), "Minion Prince": (60, 95), "Dragon Duke": (3, 25)}
    assert sum(limit - level for level, limit in missing.values()) == rush_report(unit_levels(p)).heroes.done


def test_without_the_limits_missing_hero_levels_arent_known(client):
    """A Town Hall two above the newest that the game data has, or no data at all."""
    levels = stored(Barbarian_King=1)
    assert heroes_short(client, levels, 20) is None and heroes_short(client, levels, 0) is None
    assert heroes_short(None, levels, 12) is None
