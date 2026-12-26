"""Names on the image cards: emojis in colour, the letters of every script, and the tag of a player or clan
whose name would show nothing."""

import re
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import test_activity_card as activity
import test_armies_card as armies
import test_legend_day_card as day
import test_legend_season_card as season
import test_ranked_week_card as week
from PIL import Image, ImageChops, ImageDraw
from test_cards import NAME_FONTS, joins_letters

from clashhero.services import cards

TAG = "#2PQ8VLYC0"
PINK = (255, 0, 200)  # nowhere else on a card


def standings(name, tag):
    row = cards.CardRow(1, None, name, None, 20, 900.0, tag)
    return cards.render_cwl_standings(season="November 2026", round_label="1/7", league=None, rows=[row])


def season_card(**kw):
    summary, trophies = season.build(6)
    return cards.render_legend_season(replace(season.card_for(summary, trophies_now=trophies), **kw))


# Everywhere a card has the name of a player or clan.
PLACES = {
    "standings": standings,
    "armies": lambda name, tag: cards.render_legend_armies(
        kind="attack",
        player_name=name,
        player_tag=tag,
        day="2026-11-07",
        trophies=5000,
        total=0,
        count="0/8",
        battles=[],
        now=armies.NOW,
    ),
    "armies-opponent": lambda name, tag: armies.render([armies.battle(opponent=name, opponent_tag=tag)]),
    "day": lambda name, tag: day.render(player_name=name, player_tag=tag),
    "day-opponent": lambda name, tag: day.render([replace(day.hit(40, name), opponent_tag=tag)]),
    "week": lambda name, tag: week.render(player_name=name, player_tag=tag),
    "season": lambda name, tag: season_card(player_name=name, player_tag=tag),
    "season-clan": lambda name, tag: season_card(clan_name=name, clan_tag=tag),
    "activity": lambda name, tag: cards.render_activity(
        cards.ActivityCard(name, (tag,), activity.MEADOW, "UTC")
    ),
    "activity-clans": lambda name, tag: cards.render_activity(
        cards.ActivityCard("2 clans", ("Meadow", name), activity.MEADOW, "UTC", tags=("#2PP", tag))
    ),
}
everywhere = pytest.mark.parametrize("draw", PLACES.values(), ids=PLACES)


@everywhere
def test_every_shape_has_a_smooth_edge(draw, monkeypatch):
    """Pillow draws edges in steps, which show at the size the cards are sent in: only a mask may have them,
    drawn larger than it is used."""
    in_mask = []
    make_mask = cards._mask

    def mask(*args):
        in_mask.append(True)
        made = make_mask(*args)
        in_mask.pop()
        return made

    def watched(shape):
        def draw_it(self, *args, **kw):
            wash = self.im.size[1] == cards._px(cards.PLOT_H)  # its edge is under the line of the chart
            assert in_mask or wash
            return shape(self, *args, **kw)

        return draw_it

    monkeypatch.setattr(cards, "_mask", mask)
    for name in ("polygon", "ellipse", "chord", "arc", "pieslice", "rounded_rectangle"):
        monkeypatch.setattr(ImageDraw.ImageDraw, name, watched(getattr(ImageDraw.ImageDraw, name)))
    draw("Alice", TAG)


# ------------------------------------------------------------------ names that show nothing


@everywhere
@pytest.mark.parametrize("name", ["\u3164\u3164", "\u2800 \u2800", "\ue000"])  # no font has the last one
def test_a_name_that_shows_nothing_gives_way_to_the_tag(draw, name):
    assert draw(name, TAG) == draw(TAG, TAG)


@pytest.mark.parametrize("card", ["armies", "season", "activity"])
def test_a_tag_in_place_of_the_name_is_there_once(monkeypatch, card):
    """These cards have the tag beside or under the name."""
    texts = []
    draw_text = ImageDraw.ImageDraw.text
    monkeypatch.setattr(
        ImageDraw.ImageDraw,
        "text",
        lambda self, xy, s, *a, **k: texts.append(s) or draw_text(self, xy, s, *a, **k),
    )
    PLACES[card]("\u3164", TAG)
    assert texts.count(TAG) == 1


# ------------------------------------------------------------------ on a host without Noto's fonts

NOTO_CACHES = cards._noto_path, cards._colour_font, cards._has_emoji, cards._emoji_at


def forget_fonts() -> None:
    for cache in NOTO_CACHES:
        cache.cache_clear()


@pytest.fixture
def noto(monkeypatch, tmp_path):
    """The folder of Noto's fonts, with nothing in it."""
    monkeypatch.setattr(cards, "NOTO_FONTS", str(tmp_path))
    monkeypatch.setattr(cards, "EMOJI_FONT", str(tmp_path / "NotoColorEmoji.ttf"))
    forget_fonts()
    yield tmp_path
    forget_fonts()


def text(runs) -> str:
    return "".join(s for s, _ in runs)


def test_a_sign_that_no_font_has_is_left_out(noto):
    """With the space beside it."""
    assert text(cards.fit_runs("⚔️  Night Owls ⚔️", NAME_FONTS[:1], 10_000)) == "Night Owls"


def test_signs_are_plain_when_the_colour_font_cannot_be_opened(noto, caplog, monkeypatch):
    broken = noto / "no-emojis-here.ttf"  # Pillow would take a font of the system with the same name
    broken.write_bytes(b"not a font")
    monkeypatch.setattr(cards, "EMOJI_FONT", str(broken))
    assert cards._runs("Alice ❤❤", NAME_FONTS[:1]) == [("Alice ❤❤", NAME_FONTS[0])]
    assert caplog.text.count(broken.name) == 1


def test_the_game_window_keeps_the_word_break_of_a_sign_that_no_font_has(noto):
    fonts = cards._game_fonts(14)
    if any(cards._has_glyph(f, "🔥") for f in fonts):
        pytest.skip("this host has a font that draws the emoji")
    assert cards._spaced("Go🔥Banana🔥(L)", 14) == "Go Banana (L)"
    assert cards._spaced("🔥🔥", 14) == ""
    cjk = any(cards._has_glyph(f, "戦") for f in fonts)  # without a CJK font, 戦 is a symbol too
    assert cards._spaced("戦Iron  Kettle", 14) == ("戦Iron Kettle" if cjk else "Iron Kettle")


# ------------------------------------------------------------------ emojis


@pytest.fixture
def emoji_font(noto, monkeypatch):
    """A colour font that has a pink square for every sign."""
    square = Image.new("RGBA", (136, 128), (*PINK, 255))
    monkeypatch.setattr(cards, "_emoji_picture", lambda ch: square)


def pink(im: Image.Image) -> tuple[int, int, int, int] | None:
    """Where the picture is pink: left, top, right, bottom."""
    off = ImageChops.difference(im.convert("RGB"), Image.new("RGB", im.size, PINK))
    return off.convert("L").point(lambda v: 255 * (v < 30)).getbbox()


def in_colour(runs) -> str:
    return "".join(s for s, font in runs if isinstance(font, cards._EmojiFont))


@everywhere
def test_a_name_has_its_emojis_in_colour(emoji_font, draw):
    assert pink(armies.open_png(draw("Al⭐ice", TAG))) is not None
    assert pink(armies.open_png(draw("Alice", TAG))) is None


def test_an_emoji_stands_where_it_is_in_the_name(emoji_font):
    plain, runs = (cards._runs(name, NAME_FONTS) for name in ("Alice", "Al⭐ice"))
    assert [s for s, _ in runs] == ["Al", "⭐", "ice"]
    size = NAME_FONTS[0].size
    assert size < cards._runs_width(runs) - cards._runs_width(plain) < 1.5 * size
    canvas = Image.new("RGB", (cards._px(200), cards._px(60)))
    cards._draw_runs(cards._Pen(canvas), 0, cards._px(40), runs, cards.TEXT)
    left, top, right, bottom = pink(canvas)
    before = NAME_FONTS[0].getlength("Al")
    assert before - 0.1 * size < left < right < before + 1.3 * size  # over nothing of the letters
    middle = cards._px(40) + NAME_FONTS[0].getbbox("H", anchor="ls")[1] / 2
    assert abs((top + bottom) / 2 - middle) < 0.05 * size  # level with them


def test_the_game_window_draws_an_emoji_once_with_a_dark_outline(emoji_font):
    """Its letters are drawn twice, the first time as their shadow. Without the outline a yellow star on
    the gold of a triple is hardly there."""
    canvas = Image.new("RGB", (cards._px(200), cards._px(60)), cards.GOLD_LIGHT)
    cards._game_text(cards._Pen(canvas), 20, cards._px(30), "⭐", 20)
    left, top, right, bottom = pink(canvas)
    assert bottom - top == cards._emoji_at("⭐", cards._px(20)).height
    middle = (left + right) // 2, (top + bottom) // 2
    around = (left - 1, middle[1]), (right, middle[1]), (middle[0], top - 1), (middle[0], bottom)
    assert {canvas.getpixel(xy) for xy in around} == {cards.INK}


@pytest.mark.parametrize("sign", ["7", "#", "*", "‼", "◾", "ℹ", "©", "®", "™"])
def test_letters_digits_and_marks_of_a_trade_are_never_emojis(emoji_font, sign):
    """The colour font has a picture of these too."""
    assert in_colour(cards._runs(f"Alice {sign}", NAME_FONTS)) == ""


@pytest.mark.parametrize(
    ("name", "emojis"),
    [("❤", "❤"), ("❤\ufe0f", "❤"), ("❤\ufe0e", ""), ("❤\ufe0e❤", "❤")],
)
def test_a_sign_stays_plain_when_it_is_asked_for(emoji_font, name, emojis):
    """With U+FE0E behind it."""
    assert in_colour(cards._runs(name, NAME_FONTS)) == emojis


@pytest.mark.parametrize("sign", ["▪", "♠", "♣", "✔", "✖", "⚫", "⚪", "Ⓜ"])  # Inter has the first one
def test_a_sign_that_is_nearly_black_stays_plain(emoji_font, sign):
    """Nobody can see those on a dark card, and the plain one is drawn in the colour of the text. The last
    two go with others: ⚪ with ⚫, and Ⓜ with the letters in circles around it."""
    if not any(cards._has_glyph(font, sign) for font in NAME_FONTS):
        pytest.skip("the package fonts-dejavu-core isn't installed")
    assert in_colour(cards._runs(sign, NAME_FONTS)) == ""


@pytest.mark.parametrize("name", ["⚫", "❤\ufe0e"])
def test_a_sign_no_other_font_has_is_in_colour_anyway(emoji_font, name):
    assert in_colour(cards._runs(name, [cards._cinzel(20)])) == name[0]


def from_the_right(words: str) -> str:
    """As a font gets them that is to draw them from right to left."""
    return f"\u200f{words}"


@joins_letters
@pytest.mark.parametrize(
    ("name", "pieces"),
    [
        ("قمر⭐أزرق", [from_the_right("أزرق"), "⭐", from_the_right("قمر")]),  # the first word on the right
        ("قمر ⭐ أزرق", [from_the_right(" أزرق"), "⭐", from_the_right("قمر ")]),
        ("قمر ⭐ 24", [from_the_right(" 24"), "⭐", from_the_right("قمر ")]),
        ("⭐قمر أزرق⭐", ["⭐", "قمر أزرق", "⭐"]),
        ("Blue⭐قمر", ["Blue", "⭐", "قمر"]),
        (
            "قمر ⭐ (أزرق)",
            ["(", from_the_right("أزرق"), ")", from_the_right(" "), "⭐", from_the_right("قمر ")],
        ),
    ],
)
def test_an_emoji_between_words_from_right_to_left(emoji_font, name, pieces):
    assert [s for s, _ in cards._runs(name, NAME_FONTS)] == pieces


@joins_letters
@pytest.mark.parametrize(
    ("words", "pieces"),
    [
        (" Red Moon ", [from_the_right(" "), "Red Moon", from_the_right(" ")]),
        (" Red Moon, ", [from_the_right(", "), "Red Moon", from_the_right(" ")]),  # one of several clans
        (" Red, 24⭐Moon 7 ", [from_the_right(" "), "Red, 24", "⭐", "Moon 7", from_the_right(" ")]),
        ("24Red", ["24Red"]),
        ("Rose\u0301", ["Rose\u0301"]),  # an accent of its own
        (" 24 Red", ["Red", from_the_right(" 24 ")]),  # a number before the words isn't one of them
        ("㊙Red", ["㊙", "Red"]),  # a sign that is a letter
    ],
)
def test_words_from_left_to_right_keep_their_order_among_the_others(emoji_font, words, pieces):
    """With an emoji in the name each word was turned around: "Red Moon" was "Moon Red"."""
    drawn = [s for s, _ in cards._runs(f"قمر⭐{words}⭐أزرق", NAME_FONTS)]
    assert drawn == [from_the_right("أزرق"), "⭐", *pieces, "⭐", from_the_right("قمر")]


@joins_letters
def test_words_from_left_to_right_that_touch_the_others(emoji_font):
    drawn = [s for s, _ in cards._runs("قمرRed⭐Moonأزرق", NAME_FONTS)]
    assert drawn == [from_the_right("أزرق"), "Red", "⭐", "Moon", from_the_right("قمر")]


@joins_letters
def test_a_space_is_between_an_emoji_and_the_number_after_it(emoji_font):
    """The number stands on the left, and the space before it is on its right."""
    canvas = Image.new("RGB", (cards._px(200), cards._px(60)))
    cards._draw_runs(cards._Pen(canvas), 0, cards._px(40), cards._runs("قمر ⭐ 24", NAME_FONTS), cards.TEXT)
    left, _, right, _ = pink(canvas)
    space = 0.9 * NAME_FONTS[0].getlength(" ")
    assert canvas.crop((0, 0, left, canvas.height)).getbbox()[2] < left - space
    assert canvas.crop((right, 0, *canvas.size)).getbbox()[0] > space


def test_a_long_name_is_cut_before_an_emoji_that_does_not_fit(emoji_font):
    fonts = NAME_FONTS[:1]
    room = fonts[0].getlength("Alice…")
    runs = cards.fit_runs("Alice⭐", fonts, room + 1)
    assert text(runs) == "Alice…"


def test_an_accent_that_the_font_of_the_name_has_stays():
    """Also where it has no letter: that font draws it without a dotted circle."""
    assert text(cards._runs("\u0336Alice", NAME_FONTS)) == "\u0336Alice"


@joins_letters
def test_a_long_name_from_right_to_left_loses_its_end(emoji_font):
    """Its first word is the last piece, and that was cut."""
    start = cards._runs("قمر ⭐ أزرق", NAME_FONTS)
    room = cards._runs_width([*start, ("…", NAME_FONTS[0])])
    assert cards.fit_runs("قمر ⭐ أزرق جميل", NAME_FONTS, room) == [*start, ("…", NAME_FONTS[0])]


# ------------------------------------------------------------------ scripts


@pytest.mark.parametrize(
    ("file", "letter"),
    [
        ("NotoSansCyrillic-Bold.ttf", "Ж"),
        ("NotoSansCyrillic-Regular.ttf", "Ж"),
        ("NotoSerifCyrillic-Regular.ttf", "Ж"),  # Tibetan has only one of these
        ("NotoSans-Bold.ttf", "Ж"),
        ("NotoSansSymbols2-Regular.ttf", "→"),
    ],
)
def test_a_letter_comes_from_the_font_of_its_script(noto, file, letter):
    """Inter plays Noto's font here, and Cinzel the ones that lack the letter."""
    fonts = [cards._cinzel(20)]
    assert cards._runs(f"A{letter}", fonts) == [("A", fonts[0])]
    shutil.copy(cards.FONTS / "Inter-Variable.ttf", noto / file)
    forget_fonts()
    [_, (drawn, font)] = cards._runs(f"A{letter}", fonts)
    assert drawn == letter and font.path == str(noto / file) and font.size == fonts[0].size


@pytest.mark.parametrize(
    ("letter", "script"),
    [("ก", "Thai"), ("ཀ", "Tibetan"), ("ह", "Devanagari"), ("꧁", "Javanese"), ("ꪀ", "TaiViet")]
    + [("ᗰ", "CanadianAboriginal"), ("Ꭰ", "Cherokee"), ("ၐ", "Myanmar"), ("᧐", "NewTaiLue")],
)
def test_the_font_of_a_script_is_found_by_the_letters_name(letter, script):
    assert script in cards._noto_scripts(letter)


@joins_letters
def test_an_accent_without_its_letter_is_left_out(noto):
    """Shaping would put it on a dotted circle. Inter plays Noto's font here, and Cinzel lacks the accent."""
    shutil.copy(cards.FONTS / "Inter-Variable.ttf", noto / "NotoSans-Bold.ttf")
    forget_fonts()
    fonts = [cards._cinzel(20)]
    assert text(cards._runs("A\u0323B", fonts)) == "AB"
    assert text(cards._runs("A\u0323", fonts)) == "A"
    assert text(cards._runs("Ж\u0323B", fonts)) == "Ж\u0323B"  # Cinzel lacks this letter too
    assert cards._name_or_tag("\u0323", TAG, fonts) == TAG


@joins_letters
def test_an_accent_that_the_font_of_an_arabic_word_lacks_does_not_split_the_word():
    """Inter has this one: the word came in two pieces, the first on the left."""
    [(word, _)] = cards._runs("مك\u1dd3تب", NAME_FONTS)
    assert word == "مكتب"


# ------------------------------------------------------------------ with the fonts of the Docker image

has_emojis = pytest.mark.skipif(
    not Path(cards.EMOJI_FONT).exists(), reason="the package fonts-noto-color-emoji isn't installed"
)
has_scripts = pytest.mark.skipif(
    not Path(cards.NOTO_FONTS, "NotoSansThai-Regular.ttf").exists(),
    reason="the package fonts-noto-core isn't installed",
)


@has_emojis
def test_a_heart_is_red_and_a_star_yellow():
    canvas = Image.new("RGB", (cards._px(300), cards._px(60)))
    runs = cards._runs("A❤⭐✨B", NAME_FONTS)
    assert in_colour(runs) == "❤⭐✨"
    cards._draw_runs(cards._Pen(canvas), 0, cards._px(40), runs, cards.TEXT)
    colours = {c for n, c in canvas.getcolors(1 << 20) if n > 20}
    assert any(r > 180 and g < 90 and b < 90 for r, g, b in colours)
    assert any(r > 200 and g > 150 and b < 110 for r, g, b in colours)


@has_emojis
def test_every_sign_kept_plain_is_one_the_colour_font_has():
    assert all(cards._emoji_picture(ch) is not None for ch in cards.PLAIN_EMOJIS)


@has_emojis
@pytest.mark.parametrize("sign", "➕➖➗➰➿")
def test_a_dark_sign_that_only_the_color_font_has_is_painted_light(sign):
    picture = cards._emoji_picture(sign)
    assert {c[:3] for _, c in picture.getcolors(1 << 16) if c[3]} == {cards.TEXT}


@has_scripts
@pytest.mark.parametrize(
    "name",
    ["มะม่วง", "आम", "༺Alice༻", "꧁Alice꧂", "ᎠᏂᏴ", "ស្វាយ", "કેરી", "আম", "மா", "ᗩlice", "⫷Alice⫸", "آم ہرا"],
)
def test_no_letter_of_a_name_is_lost(name):
    assert text(cards._runs(name, NAME_FONTS)) == name


@has_scripts
@joins_letters
def test_a_thai_vowel_stands_over_its_letter():
    with_vowel, letter = (cards._runs_width(cards._runs(s, NAME_FONTS)) for s in ("กี", "ก"))
    assert with_vowel == pytest.approx(letter, abs=2)


@has_scripts
@joins_letters
@pytest.mark.parametrize("mark", ["\ua670", "\u20df", "\u06d6", "\u1ab2", "\u1b44"])
def test_no_accent_stands_on_a_dotted_circle(mark):
    """They belong on, around or beside a letter, and that one comes from another font."""
    assert text(cards._runs(f"Al{mark}ice", NAME_FONTS)) == "Alice"


@has_scripts
@joins_letters
def test_an_arabic_word_has_no_box_for_an_accent_of_another_script():
    [(word, _)] = cards._runs("مك\u0737تب", NAME_FONTS)
    assert word == "مكتب"


@has_scripts
@joins_letters
@pytest.mark.parametrize(
    ("name", "pieces"),
    [
        ("قہر☆نور", [from_the_right("نور"), "☆", from_the_right("قہر")]),
        ("قہر • نور", [from_the_right(" نور"), "•", from_the_right("قہر ")]),
        ("قہر Red Moon نور", [from_the_right(" نور"), "Red Moon", from_the_right("قہر ")]),
        ("قہر⭐Red, 24⭐نور", [from_the_right("نور"), "⭐", "Red, 24", "⭐", from_the_right("قہر")]),
        ("قہر (نور)", ["(", from_the_right("نور"), ")", from_the_right("قہر ")]),
        ("(قہر) نور", [from_the_right(" نور"), "(", from_the_right("قہر"), ")"]),
        (
            "قہر『نور』أزرق",
            [from_the_right("أزرق"), "『", from_the_right("نور"), "』", from_the_right("قہر")],
        ),
        ("قہر [Red] نور", [from_the_right(" نور"), "[", "Red", "]", from_the_right("قہر ")]),
        ("قہر (2)", ["(", from_the_right("2"), ")", from_the_right("قہر ")]),
        ("(قہر)", ["(", "قہر", ")"]),
    ],
)
def test_arabic_words_keep_their_order_around_what_their_font_lacks(name, pieces):
    """Only Noto's Arabic font has the ہ, and it has neither Latin letters nor most signs. The first word
    stood on the left."""
    assert [s for s, _ in cards._runs(name, NAME_FONTS)] == pieces


@has_scripts
def test_a_sentence_in_one_sign_does_not_push_the_name_away():
    """It is eight letters wide."""
    assert text(cards._runs("\ufdfd Alice \ufdfd", NAME_FONTS)) == "Alice"


def packages(file):
    """What a file installs with apt."""
    text = (Path(__file__).parents[1] / file).read_text().replace("\\\n", " ")
    return set(re.search(r"install -y --no-install-recommends ([^&\n]+)", text)[1].split())


def test_the_docker_image_has_every_font_the_cards_look_for():
    # of FALLBACK_FONT_PATHS, NOTO_FONTS and EMOJI_FONT
    assert packages("Dockerfile") >= {
        "fonts-noto-cjk",
        "fonts-dejavu-core",
        "fonts-noto-core",
        "fonts-noto-color-emoji",
    }


def test_the_checks_have_the_fonts_of_the_docker_image():
    assert packages(".github/workflows/checks.yml") == packages("Dockerfile")
