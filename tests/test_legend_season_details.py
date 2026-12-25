"""/legends logs details: hero, equipment and army usage over a season, the day strip, the taller
season card, and the view buttons keeping it."""

import dataclasses
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from test_armies_card import count_sizes
from test_cards import hard_to_read, open_png

from clashhero.cogs import legends as cog
from clashhero.repos.legends import DayStats, Hit, SeasonDay, SeasonSummary
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.services.army import common_army, hero_usage, parse_army
from clashhero.utils.seasons import season_by_id

TAG = "#2PQ8VLYC0"
DAY = "2026-11-07"
SEASON = "2026-11-02"
NOW = datetime(2026, 11, 7, 18, tzinfo=UTC)

# Archer Queen (1) with pet 10 and equipment 32 + 14; Barbarian King (0) with equipment 3 + 9.
MAIN = "h1p10e32_14-0e3_9u5x7-3x28s3x35i1x9d1x5"
SWAPPED = "h1p10e14_32-0e3_9u5x7-3x28s3x35i1x9"  # same gear, other order; another clan castle
OTHER = "h1p11e32_15u4x7-3x28s3x35"  # one more troop count off, other pet and gear, no King


def armies(*codes):
    return [parse_army(c) for c in codes]


# ------------------------------------------------------------------ usage


def test_hero_usage_counts_heroes_gear_and_pets():
    queen, king = hero_usage(armies(MAIN, SWAPPED, OTHER))
    assert (queen.hero.id, queen.uses) == (1, 3)
    assert sorted(e.id for e in queen.equipment) == [14, 32]
    assert queen.equipment_uses == 2  # the order of the pair doesn't matter
    assert [e.id for e in queen.equipment] == [14, 32]  # shown as last brought
    assert (queen.pet.id, queen.pet_uses) == (10, 2)
    assert (king.hero.id, king.uses, king.pet, king.pet_uses) == (0, 2, None, 0)


def test_hero_usage_ties_go_to_the_latest_and_heroes_sort_by_use():
    (queen,) = hero_usage(armies("h1e32_14", "h1e32_15"))
    assert sorted(e.id for e in queen.equipment) == [15, 32] and queen.equipment_uses == 1
    order = [u.hero.id for u in hero_usage(armies("h2-0", "h0-2-1", "h0"))]
    assert order == [0, 2, 1]  # most used first, ties by hero
    assert hero_usage([]) == []


def test_common_army_matches_exact_troops_and_spells():
    usage = common_army(armies(MAIN, SWAPPED, OTHER))
    assert usage.uses == 2
    assert [(u.id, u.count) for u in usage.army.troops] == [(7, 5), (28, 3)]
    assert [(u.id, u.count) for u in usage.army.spells] == [(35, 3)]
    assert usage.army.heroes == []  # heroes have their own panel
    # The clan castle varies (it's donated): the most common one among those attacks, latest on a tie.
    assert [(u.id, u.count) for u in usage.army.cc_troops] == [(9, 1)]
    assert usage.army.cc_spells == []


def test_common_army_without_troops_or_spells():
    assert common_army([]) is None
    assert common_army(armies("h1p10e32_14")) is None


# ------------------------------------------------------------------ the details from a season


def season(*days):
    return SeasonSummary(list(days))


def day(d, attacks=(), defenses=(), codes=()):
    hits = [
        Hit("attack", t, f"{d}T10:00:00+00:00", army_share_code=c)
        for t, c in zip(attacks, codes, strict=False)
    ]
    hits += [Hit("attack", t) for t in attacks[len(hits) :]]
    stats = DayStats(TAG, list(attacks), list(defenses), 8, hits, [Hit("defense", t) for t in defenses])
    return SeasonDay(d, None, None, stats)


def test_season_details_armies():
    summary = season(
        day("2026-11-05", [40, 32], [-40], codes=[MAIN, ""]),
        day("2026-11-06"),
        day(DAY, [40], [-16, -5], codes=[SWAPPED]),
    )
    details = cog.season_details(summary)
    assert details.attacks == 2  # only attacks with an army code
    assert details.heroes[0].uses == 2 and details.army.uses == 2
    assert {"Archer Queen", "Barbarian King"} <= details.icon_names()
    empty = cog.season_details(season(day(DAY, [40])))
    assert (empty.attacks, empty.heroes, empty.army) == (0, (), None)


# ------------------------------------------------------------------ the card


def card(details=None):
    summary = season(
        day("2026-11-05", [40, 32], [-40], codes=[MAIN, OTHER]), day(DAY, [40], [-16], codes=[MAIN])
    )
    base = cog.season_card(name="Alice", tag=TAG, window=season_by_id(SEASON), summary=summary, now=NOW)
    if details is True:
        details = cog.season_details(summary)
    return base if details is None else cards.SeasonCard(**{**base.__dict__, "details": details})


def test_the_detailed_card_is_taller():
    plain, detailed = card(), card(True)
    height = cards.season_height(detailed)
    assert height > cards.season_height(plain)
    im = open_png(cards.render_legend_season(detailed))
    assert im.size == (cards.WIDTH, height)
    # Same top: the details only add panels under the star breakdowns.
    top = (0, 0, cards.WIDTH, cards.stars_top(plain) + cards.STARS_H)
    plain_im = open_png(cards.render_legend_season(plain)).convert("RGB")
    assert plain_im.crop(top).tobytes() == im.convert("RGB").crop(top).tobytes()


def test_the_counts_on_these_smaller_icons_are_smaller(monkeypatch):
    """Smaller than on the armies card, which shares their drawing."""
    assert count_sizes(monkeypatch, lambda: cards.render_legend_season(card(True))) == {13}


def test_details_without_armies():
    empty = card(cards.SeasonDetails())
    im = open_png(cards.render_legend_season(empty))
    expected = cards.season_height(card()) + cards.DETAILS_GAP + cards.HEROES_EMPTY_H
    assert im.size == (cards.WIDTH, expected) == (cards.WIDTH, cards.season_height(empty))


def code(troops=0, spells=0, cc_troops=0, cc_spells=0):
    """An army code with that many kinds of each (ids from 0)."""
    parts = []
    for letter, n in (("u", troops), ("s", spells), ("i", cc_troops), ("d", cc_spells)):
        if n:
            parts.append(letter + "-".join(f"1x{i}" for i in range(n)))
    return "".join(parts)


def test_a_full_army_fits_two_rows():
    columns, rows = cards.army_columns(parse_army(code(13, 4, 6, 2)))
    assert rows == 2
    assert [(c.label, len(c.units), c.cols) for c in columns] == [
        ("TROOPS", 13, 7),
        ("SPELLS", 4, 2),
        ("CLAN CASTLE", 8, 4),
    ]
    dividers = cards.ARMY_DIVIDER * (len(columns) - 1)
    assert sum(c.width for c in columns) + dividers == pytest.approx(cards.DETAILS_W)
    assert all(c.width >= c.cols * cards.ARMY_CELL_W for c in columns)


def test_spare_cells_widen_a_column_to_save_it_a_row():
    columns, rows = cards.army_columns(parse_army(code(6, 5, 4)))
    assert rows == 2  # the clan castle can't fit one row beside the others
    assert [c.cols for c in columns] == [6, 5, 2]  # troops and spells each fill a single row


def test_a_small_army_is_one_row_and_empty_columns_are_left_out():
    columns, rows = cards.army_columns(parse_army(MAIN))
    assert rows == 1 and [c.label for c in columns] == ["TROOPS", "SPELLS", "CLAN CASTLE"]
    spells_only, rows = cards.army_columns(parse_army("s3x35"))
    assert rows == 1 and [c.label for c in spells_only] == ["SPELLS"]
    assert cards.army_columns(parse_army("h1p10e32_14")) == ([], 0)


def test_unit_names_under_the_tiles():
    totem, freeze = parse_army("s3x35-1x1").spells
    assert cards._army_unit_name(totem) == totem.name.removesuffix(" Spell") != totem.name
    fonts = cards._text_fonts(10, 500)
    room = cards._px(cards.ARMY_NAME_WIDTHS[0])
    text = lambda lines: [" ".join(s for s, _ in runs) for runs in lines]  # noqa: E731
    assert text(cards._name_lines("Druid", fonts, room)) == ["Druid"]
    assert text(cards._name_lines("Super Wall Breaker", fonts, room)) == ["Super Wall", "Breaker"]
    assert text(cards._name_lines("Headhunter", fonts, room)) == ["Headhunter"]  # the longest word


def test_a_unit_the_bot_doesnt_know_yet_is_called_new():
    """Its tile is a "?", so the name under it says at least what kind of unit it is."""
    army = parse_army("h99p98e96u5x999s1x998")
    [hero] = army.heroes
    units = [hero.hero, hero.pet, *hero.equipment, *army.troops, *army.spells]
    assert [cards._army_unit_name(u) for u in units] == [
        "New hero",
        "New pet",
        "New equipment",
        "New troop",
        "New spell",
    ]


def test_the_army_row_grows_with_its_rows():
    one = card(cards.SeasonDetails(army=common_army(armies(MAIN))))
    two = card(cards.SeasonDetails(army=common_army(armies(code(13, 4, 6, 2)))))
    step = cards.ARMY_CELL_H + cards.ARMY_ROW_GAP
    assert cards.season_height(two) - cards.season_height(one) == step
    for c in (one, two):
        assert open_png(cards.render_legend_season(c)).size == (cards.WIDTH, cards.season_height(c))


def test_unknown_units_and_long_names_still_draw():
    details = cog.season_details(season(day(DAY, [40], codes=["h1p999e998_997u5x998s2x999"])))
    assert details.heroes[0].equipment[0].name is None
    open_png(cards.render_legend_season(card(details))).load()


# ------------------------------------------------------------------ the option and the buttons


def test_view_ids_carry_details():
    cid = cog.legend_view_id("season", TAG, DAY, details=True)
    assert cid == "lg:v:season:2PQ8VLYC0:2026-11-07:d"
    assert cog.parse_legend_view_id(cid) == ("season", TAG, DAY, True, False)
    assert cog.parse_legend_view_id(cid[:-2]) == ("season", TAG, DAY, False, False)  # buttons sent before
    assert cog.LegendViewButton.__discord_ui_compiled_template__.fullmatch(cid)
    assert cog.parse_legend_view_id(cid + "x") is None


def test_every_button_keeps_details():
    row = cog.legend_view_row("day", TAG, DAY, details=True)
    ids = [child.item.custom_id for child in row.children]
    assert all(i.endswith(":d") for i in ids) and len(ids) == 4
    assert all(child.details for child in row.children)


def test_view_ids_carry_levels():
    """Levels are drawn on the detailed card, so they bring the details along."""
    cid = cog.legend_view_id("season", TAG, DAY, details=True, levels=True)
    assert cid == "lg:v:season:2PQ8VLYC0:2026-11-07:dl"
    assert cog.parse_legend_view_id(cid) == ("season", TAG, DAY, True, True)
    assert cog.LegendViewButton.__discord_ui_compiled_template__.fullmatch(cid)
    assert cog.legend_view_id("season", TAG, DAY, levels=True) == cid
    row = cog.legend_view_row("day", TAG, DAY, levels=True)
    assert all(c.item.custom_id.endswith(":dl") and c.details and c.levels for c in row.children)


def _shown_units(details):
    return {u.name for h in details.heroes for u in (h.hero, *h.equipment, *([h.pet] if h.pet else []))}


def test_levels_badge_the_heroes_gear_and_pets():
    """With levels, each hero, equipment and pet tile gets its level; nothing else changes."""
    details = card(True).details
    plain = cards.render_legend_season(card(details))
    unrelated = dataclasses.replace(details, levels={"Barbarian": 12})  # not on the panel
    assert cards.render_legend_season(card(unrelated)) == plain
    levelled = dataclasses.replace(details, levels={n: 27 for n in _shown_units(details)})
    badged = open_png(cards.render_legend_season(card(levelled))).convert("RGB")
    before = open_png(plain).convert("RGB")
    assert badged.size == before.size
    heroes_top = cards.stars_top(card()) + cards.STARS_H + cards.DETAILS_GAP
    heroes = (0, heroes_top, cards.WIDTH, heroes_top + cards._heroes_height(details))
    assert badged.crop(heroes).tobytes() != before.crop(heroes).tobytes()
    rest = (0, heroes[3], cards.WIDTH, badged.height)  # the army panel keeps its tiles as they were
    assert badged.crop(rest).tobytes() == before.crop(rest).tobytes()


async def test_levels_come_from_the_players_stored_profile(db, monkeypatch):
    await _detail_rows(db)
    details = cog.season_details(season(day(DAY, [40], codes=[MAIN])))
    gear = {u.name for h in details.heroes for u in h.equipment}
    pets = {h.pet.name for h in details.heroes if h.pet}
    units = {"Hero:Archer Queen": 105, "Troop:Barbarian": 12}
    units |= {f"Equipment:{n}": 27 for n in gear} | {f"Pet:{n}": 10 for n in pets}
    await db.save_snapshot(f"player:{TAG}", {"tag": TAG, "units": units}, NOW.isoformat())
    seen = _spy_season(monkeypatch)
    await cog.render_legend_view(_Bot(db), None, "season", TAG, DAY, levels=True)
    levels = seen["card"].details.levels
    assert levels == {"Archer Queen": 105} | dict.fromkeys(gear, 27) | dict.fromkeys(pets, 10)
    await cog.render_legend_view(_Bot(db), None, "season", TAG, DAY, details=True)
    assert seen["card"].details.levels is None  # off unless asked for


async def test_pets_newer_than_coc_py_still_get_their_level(db):
    """coc.py 4.0 doesn't know the Greedy Raven as a pet, and older versions of ClashHero stored it
    as a troop: its level is still the pet's."""
    units = {"Troop:Greedy Raven": 10, "Troop:Barbarian": 12, "Pet:Unicorn": 15, "Spell:Rage Spell": 6}
    await db.save_snapshot(f"player:{TAG}", {"tag": TAG, "units": units}, NOW.isoformat())
    assert await cog._unit_levels(db, TAG) == {"Greedy Raven": 10, "Unicorn": 15}
    assert await cog._unit_levels(db, "#NOBODY") == {}


async def test_the_logs_option_turns_levels_on(db, monkeypatch):
    sent = {}

    async def send_view(interaction, view, tag, day, **kw):
        sent.update(kw)

    async def resolve(self, interaction, player, user):
        return TAG

    monkeypatch.setattr(cog, "_send_view", send_view)
    monkeypatch.setattr(cog.Legends, "_resolve_player", resolve)
    monkeypatch.setattr(cog, "_now", lambda: NOW)

    class Response:
        async def defer(self, **kw):
            pass

    interaction = NS(response=Response())
    await cog.Legends.legends_logs.callback(
        cog.Legends(NS(db=db)), interaction, None, None, None, False, True
    )
    assert sent == {"details": True, "levels": True}


async def _detail_rows(db):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'Alice', 17, 5100, 'Legend I', NULL, 'x')",
        (TAG,),
    )
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, stars, destruction, army_share_code, battle_type) "
        "VALUES (?, ?, ?, 'attack', 40, 5100, ?, 3, 100, ?, 'legend')",
        (TAG, DAY, SEASON, f"{DAY}T09:00:00+00:00", MAIN),
    )


def _spy_season(monkeypatch):
    async def icons(names):
        return {}

    seen = {}
    real = cards.render_legend_season

    def render(c):
        seen["card"] = c
        return real(c)

    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(unit_icons, "fetch_icons", icons)
    monkeypatch.setattr(cards, "render_legend_season", render)
    return seen


async def test_render_legend_view_draws_the_details(db, monkeypatch):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'Alice', 17, 5100, 'Legend I', NULL, 'x')",
        (TAG,),
    )
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, ?, 5060, NULL)",
        (TAG, DAY, SEASON),
    )
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, stars, destruction, army_share_code, battle_type) "
        "VALUES (?, ?, ?, 'attack', 40, 5100, ?, 3, 100, ?, 'legend')",
        (TAG, DAY, SEASON, f"{DAY}T09:00:00+00:00", MAIN),
    )
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    asked = {}

    async def icons(names):
        asked["names"] = set(names)
        return {}

    seen = {}
    real = cards.render_legend_season

    def render(c):
        seen["card"] = c
        return real(c)

    monkeypatch.setattr(unit_icons, "fetch_icons", icons)
    monkeypatch.setattr(cards, "render_legend_season", render)
    _, file = await cog.render_legend_view(_Bot(db), None, "day", TAG, DAY, details=True)
    assert isinstance(file, discord.File)
    details = seen["card"].details
    assert details.attacks == 1 and seen["card"].cap == 8 and seen["card"].shown[-1].attacks == 1
    assert "Archer Queen" in asked["names"]
    await cog.render_legend_view(_Bot(db), None, "season", TAG, DAY)
    assert seen["card"].details is None


class _Bot:
    def __init__(self, db):
        self.db = db


@pytest.mark.parametrize(
    ("over", "levels", "label"),
    [
        (False, None, "most-used gear"),
        (False, {"Archer Queen": 100}, "most-used gear"),
        (True, None, "most-used gear"),
        (True, {"Archer Queen": 100}, "most-used gear · current levels"),  # not those of that season
    ],
)
def test_the_gear_label(monkeypatch, over, levels, label):
    """The heroes panel's corner label says what the gear is, without an attack count: each hero's share
    already says how often it was brought."""
    labels = []
    real = cards._panel_rate

    def spy(draw, top, value, label):
        labels.append(label)
        real(draw, top, value, label)

    monkeypatch.setattr(cards, "_panel_rate", spy)
    shown = card(dataclasses.replace(card(True).details, levels=levels))
    cards.render_legend_season(dataclasses.replace(shown, today=None) if over else shown)
    assert labels == [label]


FOUR_HEROES = "h0p9e32_63-1p11e16_48-2p8e4_19-7p4e59_56u5x7"


def _drawn_texts(monkeypatch, details) -> list[str]:
    """Every name and line of text the card draws with fallback fonts, in order."""
    texts = []
    real = cards._draw_runs

    def spy(draw, x, y, runs, fill, **kw):
        texts.append("".join(text for text, _ in runs))
        return real(draw, x, y, runs, fill, **kw)

    monkeypatch.setattr(cards, "_draw_runs", spy)
    cards.render_legend_season(card(details))
    return texts


def test_the_small_text_can_be_read(monkeypatch):
    bare_king = MAIN.replace("0e3_9", "0")
    full = card(cog.season_details(season(day(DAY, [40], codes=[bare_king]))))
    days = tuple(dataclasses.replace(p, end=5000 + 10 * i) for i, p in enumerate(full.days))
    full = dataclasses.replace(full, days=days)
    assert hard_to_read(monkeypatch, lambda: cards.render_legend_season(full)) == ""


def test_the_heroes_panel_takes_two_heroes_a_row():
    def height(heroes: str) -> int:
        details = cog.season_details(season(day(DAY, [40], codes=[f"h{heroes}u5x7"])))
        return cards._heroes_height(details)

    one_row, two_rows = height("0"), height("0-1-2")
    assert height("0-1") == one_row and height("0-1-2-7") == two_rows
    assert two_rows - one_row == cards.HERO_CELL_H + cards.HERO_GAP


TWO_ARMIES = ["h0p9e32_63-1p11e16_48-2p8e4_19-7p4e59_56u5x7", "h0p9e32_63-1p11e16_48-4p1e40_41-6p2e43_44u5x7"]


def test_all_six_heroes_of_two_armies_are_on_the_card(monkeypatch):
    """The third to the sixth hero were each in half of the attacks."""
    details = cog.season_details(season(day(DAY, [40, 32], codes=TWO_ARMIES)))
    four = dataclasses.replace(details, heroes=details.heroes[:4])
    row = cards.HERO_CELL_H + cards.HERO_GAP
    assert cards._heroes_height(details) == cards._heroes_height(four) + row  # a third row of two
    drawn = " ".join(_drawn_texts(monkeypatch, details))
    assert len(details.heroes) == 6
    for hero in details.heroes:
        for unit in (hero.hero, *hero.equipment, hero.pet):
            assert unit.name in drawn and unit.name in details.icon_names(), unit.name


@pytest.mark.parametrize(("attacks", "shown"), [(10, 5), (11, 4), (32, 4)])
def test_a_fifth_hero_is_on_the_card_from_a_tenth_of_the_attacks_on(monkeypatch, attacks, shown):
    """The four most used always are: here the fourth was in all attacks but one, the fifth in that one."""
    codes = ["h0-1-2-7u5x7"] * (attacks - 1) + ["h0-1-2-4u5x7"]
    details = cog.season_details(season(day(DAY, [40] * attacks, codes=codes)))
    drawn = _drawn_texts(monkeypatch, details)
    assert [h.hero.name in drawn for h in details.heroes] == [n < shown for n in range(5)]
    assert [h.hero.name in details.icon_names() for h in details.heroes] == [n < shown for n in range(5)]


def test_every_hero_names_its_gear_and_pet(monkeypatch):
    details = cog.season_details(season(day(DAY, [40], codes=[FOUR_HEROES])))
    drawn = " ".join(_drawn_texts(monkeypatch, details))
    assert len(details.heroes) == 4
    for hero in details.heroes:
        for unit in (hero.hero, *hero.equipment, hero.pet):
            assert unit.name in drawn, unit.name  # whole, even when split onto two lines
    assert drawn.count("Gear 1/1") == drawn.count("Pet 1/1") == 4


def test_gear_and_pet_names_fit_their_slot_whole():
    """Every equipment and pet the bot knows, on at most two lines and never cut."""
    fonts = cards._text_fonts(cards.GEAR_NAME_SIZE, 500)
    names = set()
    for i in range(100):
        [hero] = parse_army(f"h0p{i}e{i}").heroes
        names |= {u.name for u in (hero.pet, *hero.equipment) if u and u.name}
    assert len(names) > 40
    for name in names:
        lines = cards._name_lines(name, fonts, cards._px(cards.GEAR_SLOT))
        assert " ".join("".join(t for t, _ in runs) for runs in lines) == name


def test_troop_and_spell_names_fit_under_their_tiles_whole():
    """Every troop, siege machine and spell the bot knows: four squads ended in "…"."""
    ids = "-".join(f"1x{i}" for i in range(200))
    army = parse_army(f"u{ids}s{ids}")
    units = [u for u in (*army.troops, *army.spells) if u.name]
    assert len(units) > 100
    for unit in units:
        lines = cards._tile_name_lines(unit, 10, cards.ARMY_NAME_WIDTHS)
        assert " ".join("".join(t for t, _ in runs) for runs in lines) == cards._army_unit_name(unit)


def test_a_hero_without_gear_says_so(monkeypatch):
    details = cog.season_details(season(day(DAY, [40], codes=["h0u5x7"])))
    assert "No equipment recorded" in _drawn_texts(monkeypatch, details)
