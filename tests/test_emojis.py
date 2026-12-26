import io
import re
from functools import partial
from pathlib import Path
from types import SimpleNamespace as NS

import discord
import pytest
from PIL import Image, ImageDraw

from clashhero.bot import ClashHeroBot
from clashhero.cogs import _info_embeds as info
from clashhero.services import emojis
from clashhero.services.emojis import EMOJIS, EmojiRegistry, emoji_image, file_key, slug


class E:
    def __init__(self, name, eid=1):
        self.name, self.id = name, eid

    def __str__(self):
        return f"<:{self.name}:{self.id}>"


@pytest.fixture
def registry():
    saved, loaded = dict(EMOJIS._by_name), EMOJIS.loaded
    yield EMOJIS
    EMOJIS._by_name, EMOJIS.loaded = saved, loaded


def test_names():
    assert slug("Barbarian King") == "barbarian_king"
    assert slug("L.A.S.S.I") == "l_a_s_s_i"
    assert slug("P.E.K.K.A League 22") == "p_e_k_k_a_league_22"
    assert len(slug("x" * 40)) == 32 and slug("!") == "x_"
    assert file_key(Path("Town Hall 18.png")) == "th18"
    assert file_key(Path("th7.webp")) == "th7"
    assert file_key(Path("Archer Queen.png")) == "archer_queen"


def test_registry_lookups():
    r = EmojiRegistry()
    r.load([E("lt_legend_i"), E("lbl_clan_wars"), E("barbarian_king"), E("th18")])
    assert r.league("Legend I") == "<:lt_legend_i:1"[:-1] + "1>"
    assert r.label("Clan Wars").startswith("<:lbl_clan_wars:")
    assert r.unit("Barbarian King").startswith("<:barbarian_king:")
    assert r.town_hall(18).startswith("<:th18:")
    assert r.league("Electro League 32") == "" and r.unit(None, "?") == "?"


# Every war and capital league (the two share names), lowest first, with its badge's emoji suffix.
CLAN_LEAGUES = [
    *(
        (f"{metal} League {n}", f"{metal.lower()}_{n.lower()}")
        for metal in ("Bronze", "Silver", "Gold", "Crystal", "Master", "Champion", "Titan")
        for n in ("III", "II", "I")
    ),
    ("Legend League", "legend"),
]


@pytest.mark.parametrize(("name", "suffix"), CLAN_LEAGUES)
def test_clan_league_badges(name, suffix):
    assert emojis.war_league_key(name) == f"cwl_{suffix}"
    assert emojis.capital_league_key(name) == f"capital_{suffix}"
    r = EmojiRegistry()
    r.load([E(f"cwl_{suffix}", 1), E(f"capital_{suffix}", 2)])
    assert r.war_league(name) == f"<:cwl_{suffix}:1>"
    assert r.capital_league(name) == f"<:capital_{suffix}:2>"
    # Not uploaded yet: the caller's text fallback (nothing by default).
    assert EmojiRegistry().war_league(name) == "" and EmojiRegistry().capital_league(name, "?") == "?"


def test_clan_league_badges_fall_back_to_text_for_unknown_names():
    r = EmojiRegistry()
    r.load([E(f"cwl_{s}") for _, s in CLAN_LEAGUES] + [E(f"capital_{s}") for _, s in CLAN_LEAGUES])
    for name in (None, "", "  ", "Unranked", "Mystery League IV", "Electro League 32", "Gold League"):
        assert r.war_league(name) == "" and r.war_league(name, "—") == "—"
        assert r.capital_league(name) == "" and r.capital_league(name, "—") == "—"
    assert emojis.war_league_key("Unranked") is None and emojis.capital_league_key(None) is None
    only_war = EmojiRegistry()
    only_war.load([E("cwl_titan_i")])
    assert only_war.capital_league("Titan League I") == ""  # the two badges never stand in for each other


@pytest.fixture
def icon_script(monkeypatch):
    """scripts/game_icons.py, loaded as a module."""
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[1] / "scripts" / "game_icons.py"
    spec = importlib.util.spec_from_file_location("game_icons_script", path)
    script = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, script)  # its dataclass looks itself up there
    monkeypatch.setattr(sys, "path", list(sys.path))  # it adds src/ to the path
    spec.loader.exec_module(script)
    return script


def test_icon_script_names_league_badges_like_the_bot(icon_script):
    """scripts/game_icons.py saves the league badges under the emoji names the bot looks up."""
    script = icon_script
    have = set(script.EXTRAS) | {f"cwl_{s}" for _, s in CLAN_LEAGUES[:18]}  # Bronze-Champion: Fan Kit
    for name, _ in CLAN_LEAGUES:
        assert emojis.war_league_key(name) in have
        assert emojis.capital_league_key(name) in script.EXTRAS
    assert script.EXTRAS["capital_gold_ii"] == ["Gold2.png"] and script.EXTRAS["cwl_titan_iii"] == [
        "WarTitanIII.png"
    ]


def test_icon_script_asks_for_town_hall_19(icon_script):
    titles = icon_script.town_hall_titles()
    assert titles["th19"][0] == "Town Hall19.png"
    assert icon_script.fankit_town_hall("th19_building_ingame") == 19
    assert icon_script.fankit_town_hall("Building_HV_Town_Hall_level_12") == 12
    assert icon_script.fankit_town_hall("th19_building_ingame_wizard") is None
    assert icon_script.fankit_town_hall("TH19_Wizard_Render_Top") is None


def test_icon_script_finds_the_newest_spells(icon_script):
    units = icon_script.unit_names(live=False)
    assert units["Heroic Spell"] == units["Angry Spell"] == "spell"
    assets = [  # as the Fan Kit titles them, trailing space included
        {"title": "Heroic_Spell_HD ", "width": 1992},
        {"title": "Heroic_Spell ", "width": 166},
    ]
    assert icon_script.fankit_pick(assets, "Heroic Spell")["width"] == 166


def test_icon_script_never_takes_old_fan_kit_art(icon_script):
    """The Fan Kit keeps a spell's previous picture as "_old" (Lightning, Freeze): never used."""
    old = {"title": "Icon_HV_Spell_Lightning_old", "width": 120}
    new = {"title": "Icon_HV_Spell_Lightning_new", "width": 166}
    assert icon_script.fankit_pick([old, new], "Lightning Spell") is new
    assert icon_script.fankit_pick([old], "Lightning Spell") is None
    assert icon_script.fankit_marked("Icon_HV_Spell_Freeze_old", "old")
    assert not icon_script.fankit_marked("Icon_HV_Spell_Freeze_new", "old")
    assert not icon_script.fankit_marked("Icon_Golden_Bold", "old")  # a word, not any "old" in it


def test_icon_script_takes_the_fan_kits_new_art(icon_script):
    """A Fan Kit picture marked "_new" is the game's current art: it replaces the wiki's, which
    can still be the old one (the wiki's Lightning and Freeze avatars are from 2017)."""
    new = {"title": "Icon_HV_Spell_Lightning_new", "width": 166}
    plain = {"title": "Heroic_Spell ", "width": 166}
    assert icon_script.takes_fankit("Lightning Spell", have_wiki=True, asset=new)
    assert not icon_script.takes_fankit("Heroic Spell", have_wiki=True, asset=plain)  # the wiki's stays
    assert icon_script.takes_fankit("Heroic Spell", have_wiki=False, asset=plain)  # nothing else
    assert icon_script.takes_fankit("Fireball", have_wiki=True, asset=plain)  # the wiki's isn't its icon
    assert not icon_script.takes_fankit("Lightning Spell", have_wiki=False, asset=None)


def test_icon_script_fetches_the_symbols_the_bot_asks_for(icon_script):
    source = "".join(p.read_text("utf-8") for p in Path(emojis.__file__).parents[1].rglob("*.py"))
    asked = set(re.findall(r'"((?:ui|res)_[a-z_]+[a-z])"', source)) - {*emojis.ARROWS, *emojis.STARS}
    fetched = {*icon_script.EXTRAS, *icon_script.FANKIT_EXTRAS}
    assert asked == {n for n in fetched if n.startswith(("ui_", "res_"))}


def test_icon_script_cuts_the_spell_donation_out_of_its_button(icon_script, monkeypatch, tmp_path):
    """The wiki shows this symbol on a button: what's outside its black outline goes, and what's
    inside stays, also where it has the button's colour."""
    violet = (150, 160, 225)
    button = Image.new("RGB", (200, 200), (70, 130, 195))
    draw = ImageDraw.Draw(button)
    draw.rectangle((25, 30, 175, 163), fill=violet, outline="black", width=2)
    draw.ellipse((48, 34, 154, 160), fill=(105, 110, 160))  # the shadow around the symbol
    draw.ellipse((54, 38, 148, 152), fill=violet, outline="black", width=3)
    data = io.BytesIO()
    button.save(data, "PNG")
    monkeypatch.setattr(icon_script.urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(data.getvalue()))
    pick = icon_script.Pick("ui_donate_spells", "wiki", "Donate Spells.png", "https://example/button.png")
    icon_script.download([pick], tmp_path)
    with Image.open(tmp_path / "ui_donate_spells.png") as out:
        w, h = out.size
        assert h == icon_script.SIZE and w / h == pytest.approx(95 / 115, abs=0.01)  # nothing around it
        assert out.getpixel((w // 2, h // 2)) == (*violet, 255)
        assert [out.getpixel(at)[3] for at in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))] == [0] * 4


def test_emoji_image_is_square_png():
    src = io.BytesIO()
    Image.new("RGB", (300, 120), (200, 30, 30)).save(src, "PNG")
    with Image.open(io.BytesIO(emoji_image(src.getvalue()))) as out:
        assert out.size == (emojis.EMOJI_SIZE, emojis.EMOJI_SIZE) and out.mode == "RGBA"


def test_unit_grid_names_only_the_units_without_an_icon(registry):
    """A new unit has no icon until somebody makes the pictures again. The others keep theirs."""
    cells = [("Barbarian", "13/13", "✓"), ("New Troop", "2/5", ""), ("Archer", "12/13", "")]
    assert info.chip_grid(cells) == ["`Barbarian 13/13✓` `New Troop 2/5` `Archer 12/13`"]  # none has one
    registry.load([E("barbarian"), E("archer")])
    # The level and the ✓ are padded apart, so every "/" lines up.
    icons = "<:barbarian:1>`13/13✓` <:archer:1>`12/13 `"
    assert info.chip_grid(cells) == [icons, "`New Troop 2/5`"]
    # A line each: two names in a row are too wide for a phone.
    newer = [("Another New Troop", "1/3", "✓"), ("Third", "10/12", "")]
    assert info.chip_grid([*cells, *newer]) == [
        icons,
        "`New Troop           2/5 `",
        "`Another New Troop   1/3✓`",
        "`Third             10/12 `",
    ]


def test_th_spread_and_profile_icons(registry):
    registry.load([E("th18")])
    assert info.render_th_distribution([(18, 3), (17, 1)]).startswith("<:th18:1>`TH18`")
    assert "\n`TH17`" in info.render_th_distribution([(18, 3), (17, 1)])


async def test_sync_loads_existing_and_skips_present(registry, monkeypatch):
    bot = NS()

    async def fetch_application_emojis():
        return [E("lt_legend_i")]

    async def official_icons(_):
        return {"lt_legend_i": "https://example/icon.png"}

    bot.fetch_application_emojis = fetch_application_emojis
    monkeypatch.setattr(emojis, "official_icons", official_icons)
    assert await emojis.sync_official(bot) == 0
    assert registry.league("Legend I")


@pytest.mark.parametrize(
    "uploaded",
    [["lt_legend_league_i"], ["lt_legend_i"], ["lt_legend_i", "lt_legend_league_i"]],
    ids=["only the new one", "only the old one", "both"],
)
def test_the_legend_icon_is_found_under_its_old_and_its_new_name(registry, uploaded):
    """The game renamed "Legend I" to "Legend League I" in Nov 2026: a bot set up since then only has
    the new icon, one that ran before has the old one, and the new one too once it was uploaded."""
    from clashhero.cogs._log_panel import log_icon
    from clashhero.cogs.legends import BUTTON_EMOJIS, _game_emoji
    from clashhero.utils.style import ICONS

    registry.load([E(name, 1301234567890123456) for name in uploaded])
    icon = f"<:{uploaded[-1]}:1301234567890123456>"  # with both, the new one everywhere
    assert ICONS["legend"] == icon  # titles and menus
    assert str(_game_emoji(*BUTTON_EMOJIS["day"])) == icon  # the Legend Day button
    assert log_icon("legend_battles") == log_icon("legend_daily") == icon  # /logs panel
    # Players looked up since the rename, and those stored before it.
    assert registry.league("Legend League I") == registry.league("Legend I") == icon


def test_an_old_legend_icon_doesnt_keep_the_new_one_from_being_uploaded(registry):
    registry.load([E("lt_legend_i")])
    assert "lt_legend_league_i" not in registry  # sync_official uploads what isn't in it


# ------------------------------------------------------------------ drawn: arrows and numbers


def _colours(data):
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    assert im.size == (emojis.EMOJI_SIZE, emojis.EMOJI_SIZE)
    return {c[:3] for _, c in im.getcolors(maxcolors=1 << 16) if c[3] == 255}


def test_arrows_and_numbers_are_drawn_in_colour():
    assert emojis.GAIN_GREEN in _colours(emojis.arrow_image("up", emojis.GAIN_GREEN))
    down = Image.open(io.BytesIO(emojis.arrow_image("down", emojis.LOSS_RED))).convert("RGBA")
    assert down.getpixel((64, 45))[3] == 255 and down.getpixel((64, 88))[3] < 255  # wide top, point below
    draw = Image.open(io.BytesIO(emojis.arrow_image(*emojis.ARROWS["ui_draw"]))).convert("RGBA")
    left, top, right, bottom = draw.getbbox()
    assert right - left > 3 * (bottom - top) and draw.getpixel((64, 65)) == (*emojis.DRAW_GREY, 255)  # a dash
    blank = Image.open(io.BytesIO(emojis.arrow_image(*emojis.ARROWS["ui_blank"]))).convert("RGBA")
    assert blank.size == draw.size and blank.getbbox() is None  # nothing to see
    assert emojis.DONATED_BLUE in _colours(emojis.number_image(119, emojis.DONATED_BLUE))
    assert (255, 196, 54) in _colours(emojis.star_image(*emojis.STARS["ui_star_new"]))


@pytest.mark.parametrize("n", [105, 119, 400, 999])
def test_three_digits_are_as_tall_as_two(n):
    def box(n):
        return Image.open(io.BytesIO(emojis.number_image(n, emojis.LOSS_RED))).convert("RGBA").getbbox()

    _, top, _, bottom = box(38)
    left, top3, right, bottom3 = box(n)
    assert bottom3 - top3 >= bottom - top - 2  # of 68 pixels
    assert left > 0 and right < emojis.EMOJI_SIZE  # squeezed, with nothing cut off


class Uploader:
    """The app's emojis on Discord: ``app`` are there, ``fail`` can't be made or deleted."""

    def __init__(self, fail=(), app=()):
        self.made, self.fail, self.asked = [], set(fail), 0
        self.app = {name: E(name) for name in app}

    async def fetch_application_emojis(self):
        self.asked += 1
        for emoji in self.app.values():
            emoji.delete = partial(self.delete, emoji.name)
        return list(self.app.values())

    async def delete(self, name):
        if name in self.fail:
            raise discord.HTTPException(NS(status=500, reason="boom"), "boom")
        del self.app[name]

    async def create_application_emoji(self, *, name, image):
        if name in self.fail:
            raise RuntimeError("boom")
        self.made.append(name)
        return E(name, 900 + len(self.made))


async def test_number_emojis_are_made_once_and_within_limits(registry, monkeypatch):
    monkeypatch.setattr(emojis, "_upload", _fast_upload)
    registry.load([E("n2d_80", 5)])
    bot = Uploader()
    got = await emojis.number_emojis(bot, "d", [80, 154, 154, -1, 10_000])
    assert got == {80: "<:n2d_80:5>", 154: "<:n2d_154:901>"} and bot.made == ["n2d_154"]
    assert await emojis.number_emojis(bot, "d", [154]) == {154: "<:n2d_154:901>"}  # no new upload
    assert await emojis.number_emojis(bot, "x", [1]) == {}
    monkeypatch.setattr(emojis, "MAX_NEW_NUMBERS", 2)
    many = await emojis.number_emojis(bot, "r", [1, 2, 3])
    assert sorted(many) == [1, 2]  # 3 waits for a later message
    monkeypatch.setattr(emojis, "NUMBER_BUDGET", len(registry))
    assert await emojis.number_emojis(bot, "r", [4]) == {}  # the app is full enough
    registry.loaded = False
    assert await emojis.number_emojis(bot, "r", [1]) == {}  # not loaded yet: names unknown


async def test_amounts_from_a_thousand_on_are_text(registry, monkeypatch):
    """Four digits would have to be tiny to fit an emoji."""
    monkeypatch.setattr(emojis, "_upload", _fast_upload)
    registry.load([])
    assert list(await emojis.number_emojis(Uploader(), "d", [999, 1000, 4593])) == [999]


async def test_a_failed_number_emoji_never_breaks_the_post(registry, monkeypatch):
    monkeypatch.setattr(emojis, "_upload", _fast_upload)
    registry.load([])
    assert await emojis.number_emojis(Uploader(fail={"n2r_7"}), "r", [7, 8]) == {}


async def start(bot, monkeypatch):
    """What the bot does with its emojis when it starts."""

    async def no_icons(bot):
        return {}

    monkeypatch.setattr(emojis, "official_icons", no_icons)
    monkeypatch.setattr(emojis, "_upload", _fast_upload)
    monkeypatch.setattr(emojis, "DELETE_PAUSE", 0)
    await ClashHeroBot._sync_emojis(bot)


async def test_number_pictures_drawn_the_old_way_are_deleted_at_a_start(registry, monkeypatch):
    """They'd count toward Discord's limit forever."""
    keep = ["th18", "n2d_80", *emojis.ARROWS, *emojis.STARS]
    bot = Uploader(app=["nd_80", "nr_4593", *keep], fail=["nd_7"])
    bot.app["nd_7"] = E("nd_7")  # Discord doesn't delete it this time
    await start(bot, monkeypatch)
    assert set(bot.app) == {*keep, "nd_7"}
    assert "nd_80" not in registry and "n2d_80" in registry and len(registry) == len(keep) + 1

    bot.fail.clear()
    await start(bot, monkeypatch)
    assert set(bot.app) == set(keep)
    before = bot.asked
    await start(bot, monkeypatch)
    assert bot.asked == before + 1  # asked for the emojis once: there's nothing old left to delete


def test_a_star_that_wasnt_won_is_see_through():
    """With a dark inside it was the strongest of the three in Discord's light theme: solid black."""
    inside = {}
    for name, (fill, outline) in emojis.STARS.items():
        star = Image.open(io.BytesIO(emojis.star_image(fill, outline)))
        assert star.getpixel((64, 15)) == (*outline, 255)
        inside[name] = star.getpixel((64, 68))[3]
    assert inside == {"ui_star_new": 255, "ui_star_old": 255, "ui_star_none": 0}


async def test_drawn_arrows_upload_when_missing(registry, monkeypatch):
    monkeypatch.setattr(emojis, "_upload", _fast_upload)
    registry.load([E("ui_arrow_up", 3)])
    bot = Uploader()
    assert await emojis.sync_drawn(bot) == 7
    assert sorted(bot.made) == [
        "ui_arrow_down",
        "ui_arrow_up_blue",
        "ui_blank",
        "ui_draw",
        "ui_star_new",
        "ui_star_none",
        "ui_star_old",
    ]
    assert await emojis.sync_drawn(bot) == 0


async def _fast_upload(client, name, data, *, pause=1.0):
    return await client.create_application_emoji(name=name, image=data)
