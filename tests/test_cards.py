import io

import pytest
from PIL import Image, ImageChops, ImageDraw, features

from clashhero.services import cards


def badge_png(color=(40, 90, 200)) -> bytes:
    im = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(im).polygon([(100, 8), (184, 40), (176, 130), (100, 192), (24, 130), (16, 40)], fill=color)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def open_png(data: bytes) -> Image.Image:
    """A card at half the size it is sent in, which is the one it is drawn in: so that the tests count in
    the same pixels as the code."""
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    im = Image.open(io.BytesIO(data))
    assert im.width == cards.WIDTH * cards.SCALE == 2000
    return im.resize((cards.WIDTH, im.height // cards.SCALE), Image.Resampling.LANCZOS)


# Pictures of the game in colours that no card has.
PINK, CYAN, LIME = (255, 0, 200), (0, 255, 255), (0, 255, 0)


def picture(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (64, 64), color).save(buf, "PNG")
    return buf.getvalue()


def spot(im: Image.Image, color, box=None) -> tuple[int, int, int, int] | None:
    """The smallest box around everything in ``color`` (in that ``box`` of the card), or None."""
    left, top = (box or (0, 0))[:2]
    im = im.convert("RGB").crop(box or (0, 0, *im.size))
    away = ImageChops.difference(im, Image.new("RGB", im.size, color)).split()
    near = [band.point([255] * 60 + [0] * 196) for band in away]
    found = ImageChops.darker(ImageChops.darker(near[0], near[1]), near[2]).getbbox()
    return found and (found[0] + left, found[1] + top, found[2] + left, found[3] + top)


def contrast(a, b) -> float:
    """How much two colours differ (WCAG): 4.5 is the least for small text."""

    def luminance(color):
        parts = [v / 255 / 12.92 if v <= 10 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in color[:3]]
        return sum(k * v for k, v in zip((0.2126, 0.7152, 0.0722), parts, strict=True)) + 0.05

    low, high = sorted((luminance(a), luminance(b)))
    return high / low


def hard_to_read(monkeypatch, draw_card) -> str:
    """The small text under a card's header in a colour that is too dark there. It was dark grey on almost
    black, with a contrast of 3.5."""
    dark, draw_text = [], ImageDraw.ImageDraw.text

    def text(self, xy, text, *args, **kw):
        small = xy[1] > cards._px(140) and kw["font"].size <= cards._px(24)
        if small and any(map(str.isalnum, text)) and contrast(kw["fill"], cards.PANEL_SURFACE) < 4.5:
            dark.append(text)
        return draw_text(self, xy, text, *args, **kw)

    with monkeypatch.context() as m:
        m.setattr(ImageDraw.ImageDraw, "text", text)
        draw_card()
    return "".join(dark)


INK = (0, 0, 0)
SHAPES = {
    "dot": lambda pen: pen.ellipse((10, 10, 50, 50), fill=INK),
    "ring": lambda pen: pen.ellipse((10, 10, 50, 50), outline=INK, width=4),
    "bar": lambda pen: pen.rounded_rectangle((10, 10, 70, 30), radius=10, fill=INK),
    "outline": lambda pen: pen.rounded_rectangle((10, 10, 70, 30), radius=10, outline=INK, width=2),
    "star": lambda pen: cards._star(pen, 40, 40, 28, INK),
    "triangle": lambda pen: cards._zone_mark(pen, 40, 40, "down"),
    "line": lambda pen: pen.line([(10, 10), (30, 60), (70, 20)], fill=INK, width=4, joint="curve"),
    "cup": lambda pen: cards._trophy(pen, 40, 40, 50, INK),
}


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES)
def test_a_shape_has_a_smooth_edge(shape):
    """Pillow draws it in steps, which show at the size the cards are sent in."""
    steps, smooth = (Image.new("RGB", (80, 80), "white") for _ in range(2))
    shape(ImageDraw.Draw(steps))
    shape(cards._Pen(smooth))
    colors = [len(im.getcolors(maxcolors=6400)) for im in (steps, smooth)]
    assert colors[0] == 2 and colors[1] > 5
    # Nothing but its edge is different: a sharp point ends in a pixel or two that are half as dark.
    assert all(abs(a - b) <= 2 for a, b in zip(*(_dark_box(im) for im in (steps, smooth)), strict=True))
    ink = [sum(255 - v for v in im.convert("L").tobytes()) for im in (steps, smooth)]
    assert ink[1] == pytest.approx(ink[0], rel=0.12)


def _dark_box(im: Image.Image) -> tuple[int, int, int, int]:
    return im.convert("L").point(lambda v: 255 * (v < 128)).getbbox()


ROWS = [
    cards.CardRow(1, "up", "The Iron Legion", badge_png(), 87, 9123.4, "#IRON"),
    cards.CardRow(2, "down", "龍の騎士団", badge_png((160, 30, 40)), 84, 8970, "#DRAGON"),
    cards.CardRow(3, None, "Supercalifragilistic Warlords of the Frozen North " * 3, None, 79, 8702, "#LONG"),
    cards.CardRow(4, "up", "⚔️ Night Owls ⚔️", None, 71, 8420.6, "#OWLS"),
    cards.CardRow(5, "down", "전설의 용사들", badge_png((120, 60, 170)), 66, 8011, "#KR"),
    cards.CardRow(6, None, "Pixel Pirates", b"not an image", 58, 7655, "#PIX"),
    cards.CardRow(7, "up", "🔥🔥", None, 49, 7012, "#EMOJI"),
    cards.CardRow(8, "down", "Last Stand", None, 0, 0, "#LAST"),
]


def test_render_full_group_is_a_png_of_the_expected_size():
    data = cards.render_cwl_standings(
        season="November 2026", round_label="4/7", league="Master League II", rows=ROWS, highlight="#IRON"
    )
    im = open_png(data)
    assert im.size == (cards.WIDTH, cards.card_height(8))
    assert im.width == 1000


def test_render_accepts_tuples_no_league_and_no_highlight():
    rows = [(1, None, "Alpha", None, 10, 450.0), (2, None, "Beta", badge_png(), 3, 120.0)]
    im = open_png(
        cards.render_cwl_standings(season="November 2026", round_label="1/7", league=None, rows=rows)
    )
    assert im.size == (1000, cards.card_height(2))


def test_render_without_rows():
    im = open_png(cards.render_cwl_standings(season="November 2026", round_label="1/7", league=None, rows=[]))
    assert im.size == (1000, cards.card_height(0))


def test_league_badge_goes_before_the_league_name():
    base = {"season": "November 2026", "round_label": "2/7", "league": "Titan League I", "rows": ROWS[:2]}
    plain = open_png(cards.render_cwl_standings(**base))
    badged = open_png(cards.render_cwl_standings(**base, league_icon=badge_png((200, 120, 40))))
    broken = open_png(cards.render_cwl_standings(**base, league_icon=b"not an image"))
    header = (0, 0, cards.WIDTH, cards.ROWS_TOP - 40)
    assert plain.crop(header).tobytes() != badged.crop(header).tobytes()
    assert plain.tobytes() == broken.tobytes()  # an unreadable badge: just the name, as before
    rows = (0, cards.ROWS_TOP, cards.WIDTH, plain.height)
    assert plain.crop(rows).tobytes() == badged.crop(rows).tobytes()


ZONED = [
    cards.CardRow(i + 1, z, f"Clan {i}", None, 80 - i, 900.0 - i, f"#C{i}")
    for i, z in enumerate(["up", *["same"] * 5, "down", "down"])
]
ZONE_BASE = {"season": "November 2026", "round_label": "4/7", "league": "Master League II", "rows": ZONED}


def _pixels(im: Image.Image, box: tuple[int, int, int, int]) -> list[tuple]:
    rgb = im.convert("RGB")
    return [rgb.getpixel((x, y)) for y in range(box[1], box[3]) for x in range(box[0], box[2])]


def _arrow_cell(im: Image.Image, row: int) -> list[tuple]:
    top = cards.ROWS_TOP + row * (cards.ROW_H + cards.ROW_GAP)
    cx, cy = cards.PAD + cards.COL_ARROW, top + cards.ROW_H // 2
    return _pixels(im, (cx - 10, cy - 8, cx + 10, cy + 8))


def _place_cell(im: Image.Image, row: int) -> list[tuple]:
    top = cards.ROWS_TOP + row * (cards.ROW_H + cards.ROW_GAP)
    cx, cy = cards.PAD + cards.COL_RANK, top + cards.ROW_H // 2
    return _pixels(im, (cx - 14, cy - 14, cx + 14, cy + 14))


def _near(pixels, color, tol=40):
    return any(all(abs(a - b) <= tol for a, b in zip(p, color, strict=True)) for p in pixels)


def _middle(im: Image.Image, color, x: tuple[int, int], y: int) -> float:
    """Where the text in ``color`` around the line ``y`` has its middle, between two columns."""
    drawn = [c for c in range(*x) if _near(_pixels(im, (c, y - 8, c + 1, y + 8)), color, 25)]
    return (drawn[0] + drawn[-1]) / 2


def test_zone_arrows_and_place_numbers_follow_the_zone():
    im = open_png(cards.render_cwl_standings(**ZONE_BASE))
    assert _near(_arrow_cell(im, 0), cards.UP) and _near(_place_cell(im, 0), cards.UP)
    assert _near(_arrow_cell(im, 7), cards.DOWN) and _near(_place_cell(im, 7), cards.DOWN)
    assert _near(_arrow_cell(im, 6), cards.DOWN) and _near(_place_cell(im, 6), cards.DOWN)
    mid = _arrow_cell(im, 3)
    assert _near(mid, cards.SAME) and not _near(mid, cards.UP) and not _near(mid, cards.DOWN)
    assert not _near(_place_cell(im, 3), cards.UP) and not _near(_place_cell(im, 3), cards.DOWN)


def test_places_without_known_zones_have_no_marks_and_stand_under_their_heading():
    """A dash would say that the clan stays in its league."""
    rows = [cards.CardRow(8, None, f"Clan {i}", None, 80 - i, 900.0, f"#C{i}") for i in range(6)]
    im = open_png(cards.render_cwl_standings(**{**ZONE_BASE, "rows": rows}))
    for row in range(6):
        assert not any(_near(_arrow_cell(im, row), c) for c in (cards.UP, cards.DOWN, cards.SAME))
    before_badge = (cards.PAD + 4, cards.PAD + cards.COL_BADGE - 4)
    heading = _middle(im, cards.DIM, before_badge, cards.LABELS_BASELINE - 6)
    assert abs(_middle(im, cards.TEXT, before_badge, cards.ROWS_TOP + cards.ROW_H // 2) - heading) <= 1.5


def test_before_the_first_battle_a_row_has_no_place_and_no_mark():
    rows = [cards.CardRow(None, None, f"Clan {i}", None, 0, 0.0, f"#C{i}") for i in range(8)]
    im = open_png(cards.render_cwl_standings(**{**ZONE_BASE, "rows": rows}))
    placed = open_png(cards.render_cwl_standings(**ZONE_BASE))
    for row in range(8):
        shades = {p for p in (*_arrow_cell(im, row), *_place_cell(im, row))}
        assert not any(_near([p], c) for p in shades for c in (cards.UP, cards.DOWN, cards.SAME, cards.TEXT))
    label = (
        cards.PAD,
        cards.LABELS_BASELINE - 14,
        cards.PAD + cards.COL_BADGE - 8,
        cards.LABELS_BASELINE + 2,
    )
    assert _near(_pixels(placed, label), cards.MUTED, 25) and not _near(_pixels(im, label), cards.MUTED, 25)


def test_final_standings_and_medals_render_in_the_header():
    plain = open_png(cards.render_cwl_standings(**ZONE_BASE))
    final = open_png(cards.render_cwl_standings(**ZONE_BASE, final=True, medals="Medals: 490"))
    projected = open_png(cards.render_cwl_standings(**ZONE_BASE, medals="Medals projected: 490"))
    assert final.size == plain.size == projected.size == (1000, cards.card_height(8))
    header = (0, 0, cards.WIDTH, cards.ROWS_TOP - 40)
    assert len({im.crop(header).tobytes() for im in (plain, final, projected)}) == 3
    rows = (0, cards.ROWS_TOP, cards.WIDTH, plain.height)
    assert plain.crop(rows).tobytes() == final.crop(rows).tobytes()


def _letter_height(im: Image.Image, color, x: tuple[int, int], middle: int, reach: int = 30) -> int:
    """How tall the text in ``color`` is between two columns, ``reach`` px around ``middle``."""
    lines = range(middle - reach, middle + reach)
    drawn = [y for y in lines if _near(_pixels(im, (x[0], y, x[1], y + 1)), color, 60)]
    return drawn[-1] - drawn[0] + 1


def test_the_text_is_large_enough_for_a_phone():
    """There the card's 1000 px are 259 points wide, and nobody should have to zoom in."""
    row = cards.CardRow(8, "same", "HHH", badge_png(), 888, 8888.0, "#C")
    im = open_png(cards.render_cwl_standings(**{**ZONE_BASE, "rows": [row] * 8}))
    assert im.size == (1000, 786)
    middle, left = cards.ROWS_TOP + cards.ROW_H // 2, cards.PAD
    place = (left + cards.COL_RANK - 14, left + cards.COL_RANK + 14)
    name = (left + cards.COL_NAME, left + cards.COL_NAME + 60)
    stars = (left + cards.COL_STAR - 80, left + cards.COL_STAR - 18)
    destruction = (left + cards.COL_DEST - 100, left + cards.COL_DEST - 40)
    heights = [_letter_height(im, cards.TEXT, x, middle) for x in (place, name, stars, destruction)]
    assert all(h >= least for h, least in zip(heights, (24, 22, 24, 21), strict=True)), heights
    head = (left + cards.COL_BADGE, left + cards.COL_BADGE + 50)
    assert _letter_height(im, cards.MUTED, head, cards.LABELS_BASELINE - 6, 10) >= 12
    zoned = open_png(cards.render_cwl_standings(**ZONE_BASE))
    arrow = (left + cards.COL_ARROW - 12, left + cards.COL_ARROW + 12)
    assert _letter_height(zoned, cards.UP, arrow, middle) >= 13


def test_the_heads_of_the_columns_can_be_read(monkeypatch):
    assert hard_to_read(monkeypatch, lambda: cards.render_cwl_standings(**ZONE_BASE)) == ""


def test_the_longest_texts_leave_each_other_free():
    """What stands beside the longest name, destruction and league looks the same beside short ones."""

    def card(name="Hi", destruction=1.0, league="Champion League III", medals="Medals projected: 508"):
        rows = [cards.CardRow(1, "up", name, badge_png(), 501, destruction, "#C")]
        base = {**ZONE_BASE, "season": "September 2027", "round_label": "7/7", "rows": rows}
        return open_png(cards.render_cwl_standings(**{**base, "league": league, "medals": medals}))

    def same(a, b, box):
        return a.crop(box).tobytes() == b.crop(box).tobytes()

    longest, top, bottom = card("W" * 15, 21000.0), cards.ROWS_TOP, cards.ROWS_TOP + cards.ROW_H
    stars = (cards.PAD + cards.NAME_MAX_RIGHT, top, cards.PAD + cards.COL_STAR + 20, bottom)
    assert same(longest, card(), stars)
    assert same(card("W" * 15), card(), (stars[2], top, cards.WIDTH, bottom))
    league, medals = (0, 0, 640, cards.ROWS_TOP - 40), (660, 0, cards.WIDTH, cards.ROWS_TOP - 40)
    assert same(longest, card(medals=None), league)
    assert same(longest, card(league=None), medals)


def test_highlight_row_is_drawn_differently():
    base = {"season": "November 2026", "round_label": "2/7", "league": "Gold League I", "rows": ROWS[:2]}
    plain = open_png(cards.render_cwl_standings(**base))
    marked = open_png(cards.render_cwl_standings(**base, highlight="#IRON"))
    top = cards.ROWS_TOP
    box = (cards.PAD - 2, top - 2, cards.WIDTH - cards.PAD + 2, top + cards.ROW_H + 2)
    assert plain.crop(box).tobytes() != marked.crop(box).tobytes()
    second = (box[0], box[1] + cards.ROW_H + cards.ROW_GAP, box[2], box[3] + cards.ROW_H + cards.ROW_GAP)
    assert plain.crop(second).tobytes() == marked.crop(second).tobytes()


def test_the_star_is_the_games():
    """Every other card and message has the game's own."""
    base = {"season": "November 2026", "round_label": "2/7", "league": None, "rows": ROWS[:2]}
    im = open_png(cards.render_cwl_standings(**base, star_icon=picture(LIME)))
    for i in range(2):
        top = cards.ROWS_TOP + i * (cards.ROW_H + cards.ROW_GAP)
        left, y0, right, y1 = spot(im, LIME, (0, top, 1000, top + cards.ROW_H))
        assert (left + right) / 2 == pytest.approx(cards.PAD + cards.COL_STAR, abs=1)
        assert (y0 + y1) / 2 == pytest.approx(top + cards.ROW_H / 2, abs=1)
        number = spot(im, cards.TEXT, (left - 80, top, left + 10, top + cards.ROW_H))
        assert 3 <= left - number[2] <= 8
    drawn = cards.render_cwl_standings(**base)
    assert cards.render_cwl_standings(**base, star_icon=b"not an image") == drawn
    assert spot(open_png(drawn), cards.GOLD, (left, top, right, top + cards.ROW_H))


def test_long_names_are_cut_with_an_ellipsis():
    fonts = cards._text_fonts(22, 600)
    runs = cards.fit_runs("A very long clan name that never ends " * 4, fonts, 400)
    assert runs[-1][0] == "…"
    assert cards._runs_width(runs) <= 400
    assert "".join(s for s, _ in runs).startswith("A very long")


def test_short_names_are_kept():
    fonts = cards._text_fonts(22, 600)
    assert "".join(s for s, _ in cards.fit_runs("Night Owls", fonts, 10_000)) == "Night Owls"


# ------------------------------------------------------------------ names from right to left

NAME_FONTS = cards._text_fonts(31, 600)
joins_letters = pytest.mark.skipif(
    not features.check("raqm") or not any(cards._has_glyph(font, "م") for font in NAME_FONTS),
    reason="needs FriBiDi and a font with Arabic letters, like the Docker image",
)


@joins_letters
@pytest.mark.parametrize(
    ("name", "pieces"),
    [
        ("قمر", ["قمر"]),
        ("قمر أزرق", ["قمر أزرق"]),  # in two pieces the second word would stand right of the first
        ("قمر 24 أزرق", ["قمر 24 أزرق"]),
        ("ירח כחול", ["ירח כחול"]),
        ("قمر 24", ["قمر 24"]),  # a number stands left of the word before it too
        ("قمر (2)", ["قمر (2)"]),
        ("(قمر 2)", ["(", "قمر 2", ")"]),
        ("قمر (أزرق)", ["قمر (أزرق)"]),  # both brackets are turned around
        ("(قمر) أزرق", ["(قمر) أزرق"]),
        ("قمر [2]", ["قمر [2]"]),
        ("Blue (قمر)", ["Blue (", "قمر", ")"]),
        ("قَمَرٌ", ["قَمَرٌ"]),
        ("24 قمر", ["24 ", "قمر"]),
        ("Blue قمر", ["Blue ", "قمر"]),
        ("قمر Blue 24", ["قمر", " Blue 24"]),
        ("Night Owls 24", ["Night Owls 24"]),
    ],
)
def test_words_from_right_to_left_are_drawn_as_one_piece(name, pieces):
    assert [s for s, _ in cards._runs(name, NAME_FONTS)] == pieces


@joins_letters
def test_an_arabic_name_has_joined_letters_and_starts_on_the_right():
    name = "اببب"  # a tall stroke, then three low letters
    runs = cards._runs(name, NAME_FONTS)
    width = round(cards._runs_width(runs))
    assert width < sum(cards._runs_width(cards._runs(ch, NAME_FONTS)) for ch in name)
    im = Image.new("L", (width, 200))
    cards._draw_runs(ImageDraw.Draw(im), 0, 140, runs, 255)
    drawn = {x: box[1] for x in range(width) if (box := im.crop((x, 0, x + 1, 200)).getbbox())}
    assert min(drawn, key=lambda x: drawn[x]) > width * 0.75


@joins_letters
def test_a_letter_their_font_lacks_divides_the_words(monkeypatch):
    has = cards._has_glyph
    monkeypatch.setattr(cards, "_has_glyph", lambda f, ch: has(f, ch) and (ch != "7" or f is NAME_FONTS[0]))
    assert [s for s, _ in cards._runs("قمر 7 قمر", NAME_FONTS)] == ["قمر", " 7 ", "قمر"]


# ------------------------------------------------------------------ badge downloads

URL = "https://api-assets.clashofclans.com/badges/200/abc.png"


async def test_badge_failures_fall_back_to_none(monkeypatch):
    cache = cards.BadgeCache()

    async def boom(self, session, url):
        raise TimeoutError

    monkeypatch.setattr(cards.BadgeCache, "_download", boom)
    assert await cache.fetch([URL, None, ""]) == {URL: None}
    assert URL not in cache._cache  # failures aren't cached; the next call tries again


async def test_badges_are_cached_and_only_fetched_from_the_api_host(monkeypatch):
    cache = cards.BadgeCache(max_entries=2)
    calls = []

    async def ok(self, session, url):
        calls.append(url)
        return b"png:" + url.encode()

    monkeypatch.setattr(cards.BadgeCache, "_download", ok)
    other = "https://example.com/badge.png"
    plain_http = "http://api-assets.clashofclans.com/badges/200/x.png"
    got = await cache.fetch([URL, URL, other, plain_http])
    assert got == {URL: b"png:" + URL.encode(), other: None, plain_http: None}
    assert calls == [URL]
    assert (await cache.fetch([URL]))[URL] == b"png:" + URL.encode()
    assert calls == [URL]  # served from the cache

    more = [f"https://api-assets.clashofclans.com/badges/200/{i}.png" for i in range(3)]
    await cache.fetch(more)
    assert list(cache._cache) == more[1:]  # least recently used dropped


async def test_fetch_badges_uses_the_shared_cache(monkeypatch):
    async def boom(self, session, url):
        raise OSError("offline")

    monkeypatch.setattr(cards.BadgeCache, "_download", boom)
    assert await cards.fetch_badges([URL]) == {URL: None}
