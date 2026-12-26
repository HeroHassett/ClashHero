"""Player pages (/player info, units, upgrades, rushed) and their page buttons."""

import re
from dataclasses import replace
from types import SimpleNamespace as NS

import discord
import pytest
from coc import (
    DARK_ELIXIR_TROOP_ORDER,
    ELIXIR_TROOP_ORDER,
    EQUIPMENT,
    PETS_ORDER,
    SIEGE_MACHINE_ORDER,
    SPELL_ORDER,
)

from clashhero.cogs._info_embeds import (
    MORE_NOT_SHOWN,
    UnitLevel,
    UpgradeCost,
    chip_grid,
    group_units,
    pack_blocks,
    parse_player_page_id,
    percent,
    player_page_id,
    profile_text,
    rush_report,
    rushed_blocks,
    units_blocks,
    upgrades_blocks,
)
from clashhero.cogs.info import PlayerPageButton, player_page_view
from clashhero.services.army import NEWER_IDS
from clashhero.services.emojis import EMOJIS, slug
from clashhero.utils.fmt import display_width

# ------------------------------------------------------------------ custom ids


def test_custom_id_round_trip():
    for page in ("profile", "units", "upgrades", "rushed", "history"):
        for refresh in (False, True):
            cid = player_page_id(page, "#2PP0JCCL", refresh=refresh)
            assert len(cid) <= 100
            assert parse_player_page_id(cid) == (page, "#2PP0JCCL", refresh)
    assert player_page_id("units", "#2pp") == "pl:units:2PP"
    assert player_page_id("rushed", "2PP", refresh=True) == "pl:rushed:2PP:r"


@pytest.mark.parametrize(
    "custom_id",
    ["pl:army:2PP", "pl:units:#2PP", "pl:units:ABC", "pl:units:2PP:x", "pl:units:", "roster:refresh:1"],
)
def test_custom_id_rejects_others(custom_id):
    assert parse_player_page_id(custom_id) is None
    assert PlayerPageButton.__discord_ui_compiled_template__.fullmatch(custom_id) is None


def test_custom_id_unknown_page():
    with pytest.raises(ValueError):
        player_page_id("army", "#2PP")


async def test_button_rebuilt_from_custom_id():
    for cid in ("pl:upgrades:2PP0JCCL", "pl:profile:2PP0JCCL:r"):
        match = PlayerPageButton.__discord_ui_compiled_template__.fullmatch(cid)
        button = await PlayerPageButton.from_custom_id(None, None, match)
        assert button.item.custom_id == cid
        assert (button.page, button.tag) == (cid.split(":")[1], "#2PP0JCCL")


async def test_page_buttons_highlight_current():
    view = player_page_view("units", "#2PP0JCCL")
    buttons = [child.item for child in view.children]
    assert [b.label or str(b.emoji) for b in buttons] == [
        "Profile",
        "Units",
        "Upgrades",
        "Rushed",
        "Clan History",
        "🔄",  # an emoji: a "↻" label is drawn tiny
    ]
    assert [child.row for child in view.children] == [0, 0, 0, 1, 1, 1]  # a phone has room for three
    assert len({b.custom_id for b in buttons}) == 6  # unique within the message
    current = buttons[1]
    assert current.disabled and current.style is discord.ButtonStyle.primary
    assert not any(b.disabled for i, b in enumerate(buttons) if i != 1)
    assert buttons[4].custom_id == "pl:history:2PP0JCCL"
    assert buttons[5].custom_id == "pl:units:2PP0JCCL:r"
    assert view.timeout is None and view.is_persistent()
    history = [child.item for child in player_page_view("history", "#2PP0JCCL").children]
    assert history[4].disabled and history[5].custom_id == "pl:history:2PP0JCCL:r"


# ------------------------------------------------------------------ grids and grouping


def test_chip_grid_lines_up_columns():
    cells = [
        ("Barbarian", "13/13", "✓"),
        ("Archer", "12/13", ""),
        ("Wall Breaker", "9/13", ""),
        ("Giant", "13/13", "✓"),
        ("Goblin", "9/9", "✓"),
    ]
    # Three per row fit in 52 columns; each column is padded to its own widest chip.
    assert chip_grid(cells, columns=52) == [
        "`Barbarian 13/13✓` `Archer 12/13 ` `Wall Breaker 9/13`",
        "`Giant     13/13✓` `Goblin   9/9✓`",
    ]
    # Narrower: two per row.
    assert chip_grid(cells, columns=40) == [
        "`Barbarian    13/13✓` `Archer 12/13 `",
        "`Wall Breaker  9/13 ` `Giant  13/13✓`",
        "`Goblin         9/9✓`",
    ]


def test_chip_grid_fits_columns():
    cells = [(f"Unit {i}", f"{i}/9", "") for i in range(7)]
    assert len(chip_grid(cells, columns=40)) == 3  # 3 per row fit
    assert len(chip_grid(cells, columns=20)) == 7  # one per row
    for row in chip_grid(cells, columns=40):
        assert display_width(row.replace("`", "")) <= 40
    assert chip_grid([]) == []


def test_group_units_splits_dark_troops_in_game_order():
    units = [
        UnitLevel("Hog Rider", "troops", 5, 10, 9),
        UnitLevel("Brand New Troop", "troops", 1, 3, None),
        UnitLevel("Rage Spell", "spells", 5, 6, 6),
        UnitLevel("Archer", "troops", 5, 10, 9),
        UnitLevel("Minion", "troops", 5, 10, 9),
        UnitLevel("Barbarian", "troops", 5, 10, 9),
    ]
    groups = dict(group_units(units))
    assert list(groups) == ["troops", "dark", "spells"]
    assert [u.name for u in groups["troops"]] == ["Barbarian", "Archer", "Brand New Troop"]
    assert [u.name for u in groups["dark"]] == ["Minion", "Hog Rider"]


# ------------------------------------------------------------------ pages


def sample():
    return [
        UnitLevel("Barbarian", "troops", 13, 13, 12),  # maxed
        UnitLevel("Archer", "troops", 10, 13, 12),  # rushed
        UnitLevel("Minion", "troops", 12, 13, 11),  # 1 to go, not rushed
        UnitLevel("Rage Spell", "spells", 6, 6, 6),
        UnitLevel("Archer Queen", "heroes", 80, 100, 95),  # rushed by 15
        UnitLevel("Giant Gauntlet", "equipment", 5, 27, 27),  # never counted as rushed
        UnitLevel("Brand New Troop", "troops", 2, 5, None, approximate=True),
    ]


def test_units_page():
    blocks = units_blocks(sample(), 17)
    # Two short lines: with the count behind the percentage, the line wraps on a phone.
    assert blocks[0] == ["📊 **Units** at TH17 · 2/7 maxed", "▰▰▰▰▰▰▰▰▱▱▱▱ **72.3%** of max levels"]
    text = "\n".join(line for block in blocks for line in block)
    assert "`Barbarian 13/13✓` `Archer 10/13` `Brand New Troop 2/~5`" in text  # ~: approximate max
    assert "🟣 **Troops** · 1/3 maxed" in text and "⚫ **Dark Troops** · 0/1 maxed" in text
    assert "`Rage 6/6✓`" in text  # spells drop the suffix
    assert "`~`" in text  # approximate note


def test_upgrades_page():
    top, *sections = upgrades_blocks(sample(), 17)
    # The total first, as on the Units page.
    assert top[:3] == [
        "⬆️ **Upgrades left** at TH17",
        "▰▰▰▰▰▰▰▰▱▱▱▱ **72.3%** of max levels",
        "**5** upgrades · **49** levels",
    ]
    assert "-# `R` rushed: below the TH16 max" in top
    assert sections == [  # maxed units are left out, and so are sections without an upgrade
        # 25 of 31 levels. No icon is uploaded in a test, so it's a line for each name.
        ["🟣 **Troops** · 80% done", "`Archer          10/13 R`", "`Brand New Troop  2/~5  `"],
        ["⚫ **Dark Troops** · 92% done", "`Minion 12/13`"],  # not rushed: no R
        ["👑 **Heroes** · 80% done", "`Archer Queen 80/100 R`"],
        ["🛡️ **Hero Equipment** · 18% done", "`Giant Gauntlet 5/27`"],  # never rushed
    ]
    maxed = upgrades_blocks([UnitLevel("Barbarian", "troops", 13, 13, 12)], 17)
    assert "Everything is maxed for TH17" in maxed[0][1]


def test_siege_machines_stand_with_the_army_and_equipment_comes_last():
    """Equipment is the longest section, and its ores have nothing to do with the others."""
    units = full_account()
    for blocks in (units_blocks(units, 17), upgrades_blocks(units, 17)):
        text = "\n".join(line for block in blocks for line in block)
        titles = re.findall(r"^\S+ \*\*([\w ]+)\*\* · \d", text, re.M)
        assert titles[-3:] == ["Pets", "Siege Machines", "Hero Equipment"]


def test_rush_report_percentages():
    r = rush_report(sample())
    assert [u.name for u in r.rushed] == ["Archer", "Archer Queen"]
    assert (r.lab.done, r.lab.total) == (2, 12 + 12 + 11 + 6)
    assert (r.heroes.done, r.heroes.total) == (15, 95)
    assert (r.overall.done, r.overall.total) == (17, 41 + 95)
    assert r.skipped == 1  # Brand New Troop: previous-TH max unknown
    top = rushed_blocks(sample(), 17)[0]
    # One short line each, the percentage in bold (no inline-code chips in prose lines).
    assert top[1:4] == ["🧪 Lab **4.9%**", "👑 Heroes **15.8%**", "📊 Overall **12.5%**"]
    assert "Equipment isn't counted" in top[4]
    fine = rushed_blocks([UnitLevel("Barbarian", "troops", 12, 13, 12)], 17)
    assert fine[0][0] == "✅ **Not rushed** 🎉" and len(fine) == 1


def test_the_overall_rushed_share_can_be_followed_from_the_lines_above_it():
    """With only the Lab's and the Heroes' share above it, rushed pets come out of nowhere."""
    units = [
        UnitLevel("Archer", "troops", 10, 13, 10),
        UnitLevel("Archer Queen", "heroes", 90, 100, 90),
        UnitLevel("L.A.S.S.I", "pets", 5, 15, 10),
        UnitLevel("Diggy", "pets", 10, 15, 10),
    ]
    r = rush_report(units)
    assert (r.pets.done, r.pets.total) == (5, 20)
    assert rushed_blocks(units, 17)[0][1:5] == [
        "🧪 Lab **0.0%**",
        "👑 Heroes **0.0%**",
        "🐾 Pets **25.0%**",
        "📊 Overall **4.2%**",  # 5 of 120 levels
    ]
    # Pets come with Town Hall 14: there's nothing to be behind in yet.
    units[2:] = [UnitLevel("L.A.S.S.I", "pets", 5, 10, None)]
    assert "Pets" not in "\n".join(rushed_blocks([UnitLevel("Giant", "troops", 1, 3, 2), *units], 14)[0])


def test_page_headers_use_town_hall_icon(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    assert units_blocks(sample(), 17)[0][0].startswith("📊 **Units** at TH17")  # until it's uploaded
    monkeypatch.setattr(EMOJIS, "_by_name", {"th17": "<:th17:1>", "ui_heroes": "<:ui_heroes:2>"})
    assert units_blocks(sample(), 17)[0][0].startswith("<:th17:1> **Units** at TH17")
    upgrades = upgrades_blocks(sample(), 17)[0]
    assert upgrades[0] == "<:th17:1> **Upgrades left** at TH17"
    # The sample's units carry no cost data.
    assert "<:ui_heroes:2> **Heroes** 20\xa0newer\xa0levels" in upgrades
    assert rushed_blocks(sample(), 17)[0][2:4] == [
        "<:ui_heroes:2> Heroes **15.8%**",
        "<:th17:1> Overall **12.5%**",
    ]


def test_rushed_grids_show_previous_max():
    blocks = rushed_blocks(sample(), 17)
    text = "\n".join(line for block in blocks[1:] for line in block)
    assert "`Archer 10/12`" in text and "`Archer Queen 80/95`" in text
    assert "Minion" not in text and "Giant Gauntlet" not in text


def test_percent_rounding():
    assert percent(999, 1000) == "99.9%"  # never shows 100% before it's done
    assert percent(1, 3000, round_up=True) == "0.1%"  # never shows 0% when rushed
    assert percent(1, 3, digits=0) == "33%"
    assert percent(0, 0) == "0.0%" and percent(0, 0, empty=100) == "100.0%"


# ------------------------------------------------------------------ Discord limits


def full_account(max_level=100):
    names = [
        *((n, "troops") for n in [*ELIXIR_TROOP_ORDER, *DARK_ELIXIR_TROOP_ORDER, *SIEGE_MACHINE_ORDER]),
        *((n, "spells") for n in SPELL_ORDER),
        *((n, "pets") for n in PETS_ORDER),
        *((n, "equipment") for n in EQUIPMENT),
        *((n, "heroes") for n in ("Barbarian King", "Archer Queen", "Minion Prince", "Grand Warden")),
    ]
    out = []
    for name, cat in names:
        cat = "sieges" if name in SIEGE_MACHINE_ORDER else cat
        out.append(UnitLevel(name, cat, max_level // 3, max_level, max_level - 1))
    return out


def test_pages_fit_one_embed_for_a_whole_account():
    units = full_account()
    for builder in (units_blocks, upgrades_blocks, rushed_blocks):
        pages = pack_blocks(builder(units, 17))
        assert len(pages) == 1 and len(pages[0]) <= 4096, builder.__name__
        assert MORE_NOT_SHOWN not in pages[0]


ICON = re.compile(r"<a?:(\w+):(\d+)>")


def newest_account(level=89, max_level=90):
    """Every unit in the game, with the ones coc.py doesn't know yet."""
    kinds = {"hero": "heroes", "pet": "pets", "equipment": "equipment", "spell": "spells"}
    units = [UnitLevel(u.name, u.category, level, max_level, max_level) for u in full_account()]
    have = {u.name for u in units}
    for (kind, _), name in NEWER_IDS.items():
        if name not in have:
            category = "squads" if name.endswith(" Squad") else kinds.get(kind, "troops")
            units.append(UnitLevel(name, category, level, max_level, max_level))
    return units


def upload_icons(monkeypatch, units):
    """Every unit's icon as Discord stores it: a 19 digit number, and up to 32 letters of name."""
    icons = {slug(u.name): f"<:{slug(u.name)}:{10**18 + i}>" for i, u in enumerate(units)}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)


def test_units_page_shows_every_unit_once_all_icons_are_uploaded(monkeypatch):
    """An icon takes more characters than the unit's name, and a new account has over 130 units."""
    units = newest_account()
    upload_icons(monkeypatch, units)
    pages = pack_blocks(units_blocks(units, 19))
    text = "\n".join(pages)
    assert "not shown" not in text
    assert len(ICON.findall(text)) == len(units)
    for title in ("Troops", "Dark Troops", "Squads", "Spells", "Heroes", "Pets", "Hero Equipment"):
        assert f"**{title}**" in text, title
    assert "**Siege Machines**" in text
    assert all(len(p) <= 4096 for p in pages) and sum(len(p) for p in pages) <= 5600


def test_upgrades_page_shows_every_upgrade_once_with_its_icon(monkeypatch):
    """Also for the account with the most to say: everything unlocked, rushed, and at a cost."""
    cost = UpgradeCost(9 * 86400, (("Elixir", 1_500_000), ("Dark Elixir", 50_000)), unknown=2)
    units = [replace(u, cost=cost) for u in newest_account(8, 115)]
    maxed = UnitLevel("Super Unit", "troops", 9, 9, 9)
    upload_icons(monkeypatch, [*units, maxed])
    pages = pack_blocks(upgrades_blocks([*units, maxed], 19))
    text = "\n".join(pages)
    assert "not shown" not in text
    numbers = [number for _, number in ICON.findall(text)]
    assert sorted(numbers) == sorted(EMOJIS.unit(u.name)[-20:-1] for u in units)
    for u in units:
        assert f"{u.name} " not in text, u.name  # the icon stands in for the name
    assert text.count("8/115 R`") == sum(u.category not in ("squads", "equipment") for u in units)
    assert all(len(p) <= 4096 for p in pages) and sum(len(p) for p in pages) <= 5600


def test_no_page_calls_anything_unknown():
    """The word says nothing to a player. What isn't known is "newer" than the bot's game data."""
    units = [*sample(), UnitLevel("Brand New Hero", "heroes", 1, 9, None, known=False)]
    for builder in (units_blocks, upgrades_blocks, rushed_blocks):
        text = "\n".join(line for block in builder(units, 17) for line in block)
        assert "unknown" not in text.lower(), builder.__name__


def test_icon_names_are_cut_only_as_far_as_the_page_needs(monkeypatch):
    units = newest_account()
    upload_icons(monkeypatch, units)
    pages = pack_blocks(units_blocks(units, 19))
    names = {name for name, _ in ICON.findall("\n".join(pages))}
    letters = max(map(len, names))
    assert names == {slug(u.name)[:letters] for u in units}  # shorter names stay whole
    one_more = sum(len(slug(u.name)) > letters for u in units)
    assert sum(map(len, pages)) + one_more > 5600
    small = "\n".join(pack_blocks(units_blocks(units[:20], 17)))
    assert "<:electro_dragon:" in small  # room for whole names: nothing is cut


def test_page_too_long_even_with_short_icon_names_says_how_many_units_are_left(monkeypatch):
    units = [UnitLevel(f"Brand New Troop {i}", "troops", 5, 9, 9) for i in range(100)]
    units += [UnitLevel(f"Brand New Spell {i}", "spells", 5, 9, 9) for i in range(100)]
    upload_icons(monkeypatch, units)
    text = "\n".join(pack_blocks(units_blocks(units, 19)))
    assert {name for name, _ in ICON.findall(text)} == {"br"}  # Discord wants 2 letters or more
    assert len(ICON.findall(text)) == 100 and "**Spells**" not in text
    assert text.endswith("-# … 100 more units not shown (too long for one Discord message)")


def test_pack_blocks_keeps_a_page_that_just_fits():
    assert pack_blocks([["x" * 50], ["y" * 30]], budget=82) == ["x" * 50 + "\n\n" + "y" * 30]


def points(row):
    """How wide Discord's app draws a row of icons and levels: 18 points an icon, 7.2 a letter in a
    code box and 7.3 around it, 3.6 a space."""
    chips = re.findall(r"`([^`]*)`", row)
    return 18 * len(ICON.findall(row)) + sum(7.3 + 7.2 * len(c) for c in chips) + 3.6 * (len(chips) - 1)


@pytest.mark.parametrize(("level", "max_level"), [(9, 9), (15, 15), (115, 115)])
def test_no_row_of_icons_is_wider_than_a_phone(monkeypatch, level, max_level):
    """An embed has 244 points for text on a phone 360 wide: on a wider row Discord wraps the last
    level to the next line, away from its icon."""
    units = newest_account(level, max_level)
    upload_icons(monkeypatch, units)
    rushed = [UnitLevel(u.name, u.category, level, max_level, max_level + 1) for u in units]
    to_upgrade = [UnitLevel(u.name, u.category, level, max_level + 1, max_level + 1) for u in units]
    pages = (units_blocks(units, 19), rushed_blocks(rushed, 19), upgrades_blocks(to_upgrade, 19))
    for blocks in pages:
        rows = [line for block in blocks for line in block if line.startswith("<")]
        assert rows
        for row in rows:
            assert points(row) <= 244, row


def test_upgrades_without_uploaded_icons_have_a_line_each():
    """Two names in a row are too wide for a phone: the second one's level stood on the next line."""
    units = newest_account(105, 115)
    rows = [line for block in upgrades_blocks(units, 19) for line in block if line.startswith("`")]
    assert len(rows) == len(units)
    for row in rows:
        assert points(row) <= 244, row


def test_short_levels_still_take_four_icons_a_row(monkeypatch):
    units = [UnitLevel(n, "troops", 1, 4, 3) for n in ("Giant", "Wizard", "Yeti")]
    units.append(UnitLevel("Thrower", "troops", 4, 4, 3))
    upload_icons(monkeypatch, units)
    title, *rows = units_blocks(units, 17)[1]
    assert title.endswith("**Troops** · 1/4 maxed") and len(rows) == 1


def test_pack_blocks_splits_under_limits():
    blocks = [[f"**Block {b}**", *(f"line {b}.{i} " + "x" * 40 for i in range(20))] for b in range(10)]
    pages = pack_blocks(blocks, limit=1000, budget=5000)
    assert all(len(p) <= 1000 for p in pages)
    assert sum(len(p) for p in pages) <= 5000
    assert pages[-1].endswith(MORE_NOT_SHOWN)  # 10 blocks of ~1000 chars don't fit in 5000
    small = pack_blocks([["a", "b"], ["c"]])
    assert small == ["a\nb\n\nc"]
    # A block that fits isn't split across embeds; the next block starts a new one.
    two = pack_blocks([["x" * 600], ["y" * 600]], limit=1000)
    assert two == ["x" * 600, "y" * 600]
    assert pack_blocks([]) == [""]


def profile_player(**extra):
    raw = {
        "heroes": [{"name": "Archer Queen", "level": 95, "village": "home"}],
        "achievements": [
            {"name": n, "value": v}
            for n, v in {
                "Gold Grab": 2_000_000_000,
                "Elixir Escapade": 1_250_000_000,
                "Heroic Heist": 74_451_474,
                "Friend in Need": 385_903,
                "Sharing is caring": 18_282,
                "Siege Sharer": 6_128,
                "Conqueror": 11_137,
                "Unbreakable": 746,
                "War League Legend": 1_150,
                "Games Champion": 166_260,
                "Well Seasoned": 320_040,
                "Aggressive Capitalism": 3_910_515,
                "Most Valuable Clanmate": 5_160_621,
            }.items()
        ],
    }
    fields = dict(
        name="Alex", tag="#2PP", town_hall=18, town_hall_weapon=None, exp_level=239, trophies=4961,
        best_trophies=5249, war_stars=685, war_opted_in=True, clan=NS(name="Best_Clan", tag="#2QQ"),
        role=NS(value="admin"), attack_wins=0, defense_wins=0, clan_capital_contributions=5_160_621,
        _raw_data=raw,
    )  # fmt: skip
    return NS(**{**fields, **extra})


def test_profile_one_stat_per_line():
    desc = profile_text(
        profile_player(), discord_id=42, verified=True, season=(4, 118), wins=(183, 2), names=["Old_one"]
    )
    lines = desc.splitlines()
    assert lines[0] == "TH **18** XP **239** 🏆 **4,961** ⭐ **685**"
    for expected in (
        "**Season Stats**",
        "🏰 **Donated** ▲ 4",  # blue ▲ given, red ▼ received, as in the donation log
        "🏰 **Received** ▼ 118",
        "🗡️ **Attacks Won** 183",
        "🛡️ **Defense Won** 2",
        "🏆 **Best Trophies** 5,249 (all-time high)",
        "**Achievement Stats**",
        "**Loot** Gold 2B+ · Elixir 1.2B · DE 74.5M",
        "🏰 **Troops Donated** 385,903",
        "🧪 **Spells Donated** 18,282",
        "🪵 **Siege Donated** 6,128",
        "🗡️ **Attacks Won** 11,137",
        "🛡️ **Defense Won** 746",
        "⭐ **CWL War Stars** 1,150",
        "🎯 **Clan Games Points** 166,260",
        "🏰 **Capital Gold Looted** 3,910,515",
        "🏰 **Capital Gold Contributed** 5,160,621",
        "🔗 **Discord** <@42> ✅",
        "⚔️ **War** ▲ Opted in",  # green ▲ in, red ▼ out, as in the war preference log
        "Archer Queen **95**",  # hero levels in bold
        "**Previous Names** Old\\_one",
    ):
        assert expected in lines, expected
    opted_out = profile_text(profile_player(war_opted_in=False)).splitlines()
    assert "⚔️ **War** ▼ Opted out" in opted_out
    assert "[Best\\_Clan](" in desc and "(Elder)" in desc
    assert len(desc) <= 4096
    # No line long enough to wrap on a phone (emoji markup aside).
    plain = [re.sub(r"<a?:\w+:\d+>|\[|\]\([^)]*\)", "", line) for line in lines]
    assert max(len(line) for line in plain if not line.startswith("**Heroes")) <= 45


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("\u3164", "#2QQ"),  # letters that show nothing: the line was empty, with nothing to tap on
        ("\u0642\u0644\u0639\u0629", "\u0642\u0644\u0639\u0629\u200e"),  # the role stays on its right
    ],
    ids=["invisible", "Arabic"],
)
def test_profile_names_the_clan_as_the_history_page_does(name, shown):
    from clashhero.utils.fmt import clan_link

    lines = profile_text(profile_player(clan=NS(name=name, tag="#2QQ"))).splitlines()
    [line] = [line for line in lines if clan_link("#2QQ") in line]
    assert f"[{shown}]({clan_link('#2QQ')})" in line and "(Elder)" in line


def test_profile_uses_game_symbols_once_uploaded(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    icons = (
        "ui_donate_troops ui_donate_spells ui_donate_sieges ui_sword ui_shield ui_war_star ui_cwl_star"
        " res_capital_gold ui_xp ui_clan_games res_trophy res_gold ui_stopwatch ui_arrow_up archer_queen"
    ).split()
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in icons})
    desc = profile_text(profile_player(), season=(4, 0), last_seen="2026-11-08T03:26:07+00:00")
    lines = desc.splitlines()
    assert lines[0].startswith("TH **18** <:ui_xp:1> **239** <:res_trophy:1> **4,961** <:ui_war_star:1>")
    for expected in (
        "<:ui_donate_troops:1> **Donated** ▲ 4",
        "<:ui_donate_troops:1> **Troops Donated** 385,903",
        "<:ui_donate_spells:1> **Spells Donated** 18,282",
        "<:ui_donate_sieges:1> **Siege Donated** 6,128",
        "<:ui_sword:1> **Attacks Won** 11,137",
        "<:ui_shield:1> **Defense Won** 746",
        "<:ui_cwl_star:1> **CWL War Stars** 1,150",
        "<:res_capital_gold:1> **Capital Gold Contributed** 5,160,621",
        "<:ui_war_star:1> **War** <:ui_arrow_up:1> Opted in",
        "<:archer_queen:1> **95**",
    ):
        assert expected in lines, expected
    assert any(line.startswith("<:ui_stopwatch:1> **Last Seen** <t:") for line in lines)


def test_profile_shows_country_flag():
    from clashhero.repos.ranks import CountryRank

    desc = profile_text(profile_player(), country=CountryRank(57, "US", "United States"))
    assert desc.splitlines()[1].endswith("🇺🇸 United States")
    assert "#57" not in desc  # the flag only; ranks shown are global
    assert "🇺🇸" not in profile_text(profile_player())
    # Among the game's countries there's one with a code that has no flag: it showed as two letters.
    asia = profile_text(profile_player(), country=CountryRank(57, "AP", "Asia"))
    assert asia.splitlines()[1].endswith(" · Asia")


def test_profile_best_finish():
    from clashhero.repos.ranks import Finish

    desc = profile_text(profile_player(), best_finish=Finish(9013, 4980, "v2-2026-10-26T05:00:00Z"))
    assert "🏆 **Best Finish** #9,013 (4,980)" in desc.splitlines()
    assert "Best Finish" not in profile_text(profile_player())


# ------------------------------------------------------------------ the whole card


def fake_client(player, db, collector=None):
    async def get_player(tag):
        return player

    return NS(coc=NS(get_player=get_player), db=db, collector=collector)


async def test_player_page_shows_clan_with_badge(db):
    from clashhero.cogs.info import render_player_page
    from clashhero.utils.fmt import clan_link, player_link

    clan = NS(name="Best_Clan", tag="#2QQ", badge=NS(url="https://badge/b.png"))
    player = profile_player(name="Al_ex", clan=clan, _raw_data={"troops": [], "heroes": []})
    embeds, view = await render_player_page(fake_client(player, db), None, "#2PP", "units")
    e = embeds[0]
    assert (e.title, e.url) == ("Al\\_ex (#2PP)", player_link("#2PP"))
    assert (e.author.name, e.author.url, e.author.icon_url) == (
        "Best_Clan (#2QQ)",
        clan_link("#2QQ"),
        "https://badge/b.png",
    )
    assert e.footer.text == "Units · TH18" and len(view.children) == 6  # not linked: no account menu
    clanless, _ = await render_player_page(
        fake_client(profile_player(clan=None, _raw_data={}), db), None, "#2PP", "units"
    )
    assert clanless[0].author.name is None


async def test_player_page_keeps_maintenance_notice(db):
    from clashhero.cogs.info import render_player_page

    clan = NS(name="Best", tag="#2QQ", badge=None)
    player = profile_player(clan=clan, _raw_data={"troops": []})
    collector = NS(in_maintenance=True, maintenance_since=None)
    [e], _ = await render_player_page(fake_client(player, db, collector), None, "#2PP", "units")
    assert e.author.name == "Best (#2QQ)" and e.author.icon_url is None  # no badge: no icon
    assert e.description.startswith("-# 🛠️ Clash of Clans API maintenance")  # moved, not lost
