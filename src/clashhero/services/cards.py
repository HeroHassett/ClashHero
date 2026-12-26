"""Image cards (PNG) in ClashHero's look: the website's near-black surfaces, the crimson to gold
gradient, Cinzel headings and Inter text (both bundled under ``assets/fonts``, SIL OFL).

- ``render_cwl_standings``: a CWL group's standings with clan badges.
- ``render_legend_armies``: one player's legend day, one panel per battle with the army used
  drawn as unit icons.

Rendering is pure and synchronous: no network, no database. Call it through
``asyncio.to_thread`` from a command, with any images already downloaded. ``fetch_badges``
downloads clan badges from the official Clash of Clans asset host; unit icons come from
``services.icons``. Both cache in memory and give up quickly, so a slow or missing image only
means a placeholder on the card. A war league's badge (``cwl_titan_i``, also from
``services.icons``) goes before its name when there is one; otherwise the name stands alone.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import re
import threading
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import lru_cache
from itertools import dropwhile, groupby, zip_longest
from operator import itemgetter
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, features

from clashhero.services.army import Army, ArmyUsage, HeroLoadout, HeroUsage, Unit
from clashhero.services.emojis import league_key
from clashhero.services.icons import STAR_ICON, TROPHY_ICON, font_dir
from clashhero.utils.fmt import defense_change, shown_name, signed

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent.parent / "assets"
FONTS = ASSETS / "fonts"
LOGO_PATH = ASSETS / "logo-256.jpg"

RGB = tuple[int, int, int]
Box = tuple[float, float, float, float]  # left, top, right, bottom

# Palette: docs/assets/css/style.css and utils/style.py.
BG: RGB = (11, 11, 14)
SURFACE: RGB = (22, 22, 29)
SURFACE_2: RGB = (28, 28, 37)
BORDER: RGB = (42, 42, 53)
TEXT: RGB = (239, 233, 223)
MUTED: RGB = (170, 162, 152)
DIM: RGB = (118, 112, 104)  # labels in a header, separators and dashes: too dark for other small text
CRIMSON: RGB = (201, 38, 43)
EMBER: RGB = (224, 83, 47)
GOLD: RGB = (229, 172, 82)
GOLD_LIGHT: RGB = (246, 207, 126)
CREAM: RGB = (255, 243, 220)
UP: RGB = (46, 173, 98)
DOWN: RGB = (216, 58, 58)
SAME: RGB = (102, 97, 91)

BRAND_GRADIENT = ((0.0, CRIMSON), (0.45, EMBER), (1.0, GOLD))
TITLE_GRADIENT = ((0.0, CREAM), (0.55, GOLD_LIGHT), (1.0, GOLD))

SCALE = 2  # a card is drawn and sent at twice the size of the numbers here: it stays sharp when enlarged
OVERSAMPLE = 4  # a shape's mask is drawn this many times as large: Pillow gives shapes an edge in steps

# Fonts for characters Inter doesn't have (CJK, Hangul, symbols), if the host has them.
FALLBACK_FONT_PATHS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",  # Debian/Ubuntu: fonts-noto-cjk
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",  # macOS
    "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "C:/Windows/Fonts/msyh.ttc",  # Windows
    "C:/Windows/Fonts/malgun.ttf",
    "C:/Windows/Fonts/seguisym.ttf",
)
# Noto's fonts for the other scripts, each named after its own (NotoSansThai-Bold.ttf), and its colour
# emojis. A host without them leaves out what no other font has, and draws the plain signs.
NOTO_FONTS = "/usr/share/fonts/truetype/noto"  # Debian/Ubuntu: fonts-noto-core
EMOJI_FONT = f"{NOTO_FONTS}/NotoColorEmoji.ttf"  # Debian/Ubuntu: fonts-noto-color-emoji
EMOJI_SIZE = 109  # px: the only size it has
# Black or dark grey there: on the dark cards the plain sign, drawn in the text's colour, is easier to see.
DARK_EMOJIS = frozenset("♠♣♟✔✖➕➖➗➰➿⚫⬛▪")
PLAIN_EMOJIS = DARK_EMOJIS | frozenset("⚪⬜▫Ⓜ")  # these go with ⚫⬛▪ and with the other letters in circles

# One render at a time: FreeType faces are shared (cached) and aren't safe across threads.
_RENDER_LOCK = threading.Lock()


def _px(v: float) -> int:
    return round(v * SCALE)


# ------------------------------------------------------------------ fonts


@lru_cache(maxsize=48)
def _font(family: str, size: int, weight: int) -> ImageFont.FreeTypeFont:
    """A bundled variable font at ``size`` px (1x) and ``weight``, loaded at drawing scale."""
    path = FONTS / ("Cinzel-Variable.ttf" if family == "cinzel" else "Inter-Variable.ttf")
    font = ImageFont.truetype(str(path), _px(size), layout_engine=ImageFont.Layout.BASIC)
    values = []
    for axis in font.get_variation_axes():
        name = axis["name"]
        name = name.decode() if isinstance(name, bytes) else str(name)
        if name == "Weight":
            values.append(max(axis["minimum"], min(axis["maximum"], weight)))
        elif name == "Optical size":  # Inter: optical size follows the displayed (1x) size
            values.append(max(axis["minimum"], min(axis["maximum"], size)))
        else:
            values.append(axis["default"])
    if values:
        font.set_variation_by_axes(values)
    return font


def _inter(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    return _font("inter", size, weight)


def _cinzel(size: int, weight: int = 700) -> ImageFont.FreeTypeFont:
    return _font("cinzel", size, weight)


@lru_cache(maxsize=16)
def _fallback_fonts(size: int) -> tuple[ImageFont.FreeTypeFont, ...]:
    fonts = []
    for path in FALLBACK_FONT_PATHS:
        if not os.path.exists(path):
            continue
        try:
            fonts.append(ImageFont.truetype(path, _px(size), layout_engine=ImageFont.Layout.BASIC))
        except OSError:
            continue
    return tuple(fonts)


def _text_fonts(size: int, weight: int) -> tuple[ImageFont.FreeTypeFont, ...]:
    return (_inter(size, weight), *_fallback_fonts(size))


_NOTDEF_PROBE = "\U0010ffff"  # a noncharacter: every font draws its "missing glyph" box for it
_glyph_cache: dict[tuple, bool] = {}
_notdef_cache: dict[tuple, tuple] = {}


def _glyph_signature(font: ImageFont.FreeTypeFont, ch: str) -> tuple:
    box = font.getbbox(ch)
    im = Image.new("L", (max(1, box[2] - box[0]), max(1, box[3] - box[1])))
    ImageDraw.Draw(im).text((-box[0], -box[1]), ch, font=font, fill=255)
    return box, font.getlength(ch), im.tobytes()


@lru_cache(maxsize=32)
def _unshaped(font: ImageFont.FreeTypeFont) -> ImageFont.FreeTypeFont:
    """The font without text shaping, which puts an accent that stands by itself on a dotted circle."""
    if font.layout_engine == ImageFont.Layout.BASIC:
        return font
    return ImageFont.truetype(font.path, font.size, font.index, layout_engine=ImageFont.Layout.BASIC)


def _has_glyph(font: ImageFont.FreeTypeFont, ch: str) -> bool:
    face = (font.path, font.size, font.index)
    key = (*face, ch)
    if key not in _glyph_cache:
        if face not in _notdef_cache:
            _notdef_cache[face] = _glyph_signature(_unshaped(font), _NOTDEF_PROBE)
        _glyph_cache[key] = _glyph_signature(_unshaped(font), ch) != _notdef_cache[face]
    return _glyph_cache[key]


def _visible(ch: str) -> bool:
    if "\ufe00" <= ch <= "\ufe0f" or "\U000e0100" <= ch <= "\U000e01ef":  # variation selectors
        return False
    return unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn")


class _EmojiFont:
    """Colour emojis in a line of text of ``size`` px (drawing scale). Their font has only one size, so
    each sign is drawn once and that picture is scaled."""

    def __init__(self, size: float) -> None:
        self.size = size
        self.advance = 1.16 * size

    def getlength(self, text: str) -> float:
        return len(text) * self.advance

    def draw(
        self, canvas: Image.Image, x: float, baseline: float, text: str, outline: int = 0, color=None
    ) -> None:
        """Each sign level with the capitals beside it, in an ``outline`` (px) of ``color``."""
        for ch in text:
            sign = _emoji_at(ch, self.size)
            left = round(x + (self.advance - sign.width) / 2)
            top = round(baseline - 0.36 * self.size - sign.height / 2)
            if outline:
                edge = ImageOps.expand(sign.getchannel("A"), outline)
                edge = edge.filter(ImageFilter.MaxFilter(2 * outline + 1))
                canvas.paste(Image.new("RGB", edge.size, color), (left - outline, top - outline), edge)
            canvas.paste(sign, (left, top), sign)
            x += self.advance


Font = ImageFont.FreeTypeFont | _EmojiFont
Run = tuple[str, Font]


@lru_cache(maxsize=32)
def _emoji_font(size: float) -> _EmojiFont:
    return _EmojiFont(size)


@lru_cache(maxsize=1)
def _colour_font() -> ImageFont.FreeTypeFont | None:
    if not os.path.exists(EMOJI_FONT):
        return None
    try:
        return ImageFont.truetype(EMOJI_FONT, EMOJI_SIZE, layout_engine=ImageFont.Layout.BASIC)
    except OSError:
        log.warning("Couldn't load the emoji font %s; the cards have plain signs", EMOJI_FONT, exc_info=True)
        return None


def _emoji_picture(ch: str) -> Image.Image | None:
    """The colour font's picture of ``ch``; None when it has none, or the host hasn't got the font."""
    font = _colour_font()
    if font is None or not _has_glyph(font, ch):
        return None
    x0, y0, x1, y1 = font.getbbox(ch)
    picture = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    ImageDraw.Draw(picture).text((-x0, -y0), ch, font=font, embedded_color=True)
    if picture.getbbox() is None:
        return None
    # Pillow blends the edges with the empty picture under them: take that back.
    picture = Image.frombytes("RGBa", picture.size, picture.tobytes()).convert("RGBA")
    if ch in DARK_EMOJIS:  # drawn only when no other font has it
        shape = picture.getchannel("A")
        picture = Image.new("RGBA", picture.size, TEXT)
        picture.putalpha(shape)
    return picture


@lru_cache(maxsize=4096)
def _has_emoji(ch: str) -> bool:
    return _emoji_picture(ch) is not None


@lru_cache(maxsize=256)
def _emoji_at(ch: str, size: float) -> Image.Image:
    picture = _emoji_picture(ch)
    scale = size / EMOJI_SIZE
    return picture.resize(
        (round(picture.width * scale), round(picture.height * scale)), Image.Resampling.LANCZOS
    )


@lru_cache(maxsize=32)
def _joining_font(path: str, size: float, index: int = 0) -> ImageFont.FreeTypeFont:
    """The font with text shaping: letters are joined and read in their direction, and a vowel sign stands
    over, under or before its letter. Pillow needs FriBiDi for that."""
    layout = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC
    return ImageFont.truetype(path, size, index=index, layout_engine=layout)


@lru_cache(maxsize=256)
def _noto_path(script: str) -> str | None:
    """The file of Noto's font for a script ("Thai"; "" for Latin, Greek and Cyrillic), if it's here."""
    for kind in ("Sans", "Serif"):
        for weight in ("Bold", "Regular"):
            path = f"{NOTO_FONTS}/Noto{kind}{script}-{weight}.ttf"
            if os.path.exists(path):
                return path
    return None


def _noto_scripts(ch: str) -> list[str]:
    """What Noto's font with ``ch`` may be called: its script comes first in the character's name ("THAI
    CHARACTER KO KAI", "TAI VIET LETTER LOW KO"). Rare Latin letters and signs are in the others."""
    words = unicodedata.name(ch, "").title().split()
    if words[:2] == ["Canadian", "Syllabics"]:
        return ["CanadianAboriginal"]
    return ["".join(words[:n]) for n in (1, 2, 3)] + ["", "Symbols", "Symbols2", "Math", "Arabic"]


def _script_font(ch: str, size: float) -> ImageFont.FreeTypeFont | None:
    """Noto's font that has ``ch``, unless that is as wide as a name: ﷽ is a whole sentence."""
    for script in _noto_scripts(ch):
        path = _noto_path(script)
        if path is not None and _has_glyph(font := _joining_font(path, size), ch):
            return font if font.getlength(ch) < 3 * size else None
    return None


def _font_for(ch: str, fonts: Sequence[ImageFont.FreeTypeFont], plain: bool = False) -> Font | None:
    """What draws ``ch`` in a text in ``fonts``, None when nothing here can. A sign comes in colour, as in
    the game, unless it's asked for as a ``plain`` one or would be too dark; else in the first font that
    has it."""
    if not _visible(ch):
        return None
    emoji = None
    if unicodedata.category(ch) == "So" and ch not in "©®™" and _has_emoji(ch):
        emoji = _emoji_font(fonts[0].size)
        if not plain and ch not in PLAIN_EMOJIS:
            return emoji
    return next((f for f in fonts if _has_glyph(f, ch)), None) or _script_font(ch, fonts[0].size) or emoji


# Which way a character is read: R from right to left, L from left to right, 0 a number, m a mark
# on the letter before it.
_READING = {"R": "R", "AL": "R", "L": "L", "EN": "0", "AN": "0", "NSM": "m"}
_OPENING, _CLOSING = "([{<«「『【《", ")]}>»」』】》"
_TURNED = dict(zip(_OPENING + _CLOSING, _CLOSING + _OPENING, strict=True))
# Words read from right to left with all that is between them, and a number behind them: like
# another word, it stands on their left. x is one that their font lacks and that can't stand by itself.
_RIGHT_TO_LEFT = re.compile(r"R([^x]*R)?m*([^Lx()]*(0|\(0+\)))?")
_OPENED, _CLOSED = re.compile(r"\([^LRx()]*$"), re.compile(r"[^LRx()]*\)")
# Their pieces when emojis, or signs of another font, are between them (e): words read from left to
# right with all that is between them and the numbers beside them, an emoji, a bracket, or whatever else.
_PIECE = re.compile(r"0*L([^R]*[L0])?m*|[e()]|(?P<rest>((?!0*L)[^e()])+)")


def _pieces(chars: Sequence[Run]) -> list[Sequence[Run]]:
    """``chars`` as they stand from left to right. Arabic and Hebrew words get a font that joins their
    letters and draws them from right to left. Pillow needs FriBiDi for that; without it they stay as
    they are."""
    first = next(((ch, f) for ch, f in chars if unicodedata.bidirectional(ch) in ("R", "AL")), None)
    if first is None or not features.check("raqm"):
        return [chars]
    font = first[1]
    noto = _script_font(first[0], font.size)
    if any(f is noto for _, f in chars):  # it has a letter that the first font lacks: it draws them all
        font = noto

    def lacks(ch: str, drawn_by: Font) -> bool:
        if isinstance(drawn_by, _EmojiFont):
            return True
        return unicodedata.bidirectional(ch) != "NSM" and not _has_glyph(font, ch)  # a word can do without

    def reading(ch: str, drawn_by: Font) -> str:
        if ch in _TURNED:
            return "(" if ch in _OPENING else ")"
        way = _READING.get(unicodedata.bidirectional(ch), " ")
        if not lacks(ch, drawn_by):
            return way
        if way in "R0" or unicodedata.mirrored(ch):
            return "x"
        return "e" if way == " " else way

    joining = _joining_font(font.path, font.size, font.index)
    read = "".join(reading(ch, f) for ch, f in chars)
    pieces, done = [], 0
    for match in _RIGHT_TO_LEFT.finditer(read):
        start, end = match.span()
        opened = match[0].count("(") - match[0].count(")")  # the other bracket belongs to them too
        if opened > 0 and (last := _CLOSED.match(read, end)):
            end = last.end()
        elif opened < 0 and (first := _OPENED.search(read[done:start])):
            start = done + first.start()
        pieces.append(chars[done:start])
        words = chars[start:end]
        if any(lacks(ch, f) for ch, f in words):
            pieces += _from_the_right(words, read[start:end], joining)
        else:
            pieces.append([(ch, joining) for ch, _ in words])
        done = end
    return [*pieces, chars[done:]]


def _from_the_right(
    words: Sequence[Run], reading: str, joining: ImageFont.FreeTypeFont
) -> list[Sequence[Run]]:
    """The pieces of words with an emoji between them, or a sign that ``joining`` lacks, the first one on
    the right. It turns a piece around by itself, but it can't do so over what it hasn't got."""
    pieces: list[Sequence[Run]] = []
    for match in _PIECE.finditer(reading):
        piece = words[slice(*match.span())]
        if match["rest"]:  # the mark says that it's read from the right: it may have no such letter
            piece = [("\u200f", joining), *((ch, joining) for ch, _ in piece)]
        elif match[0] in "()":
            piece = [(_TURNED[ch], font) for ch, font in piece]
        pieces.insert(0, piece)
    return pieces


def _runs(text: str, fonts: Sequence[ImageFont.FreeTypeFont]) -> list[Run]:
    """Split ``text`` into runs drawable with one font each, from left to right."""
    return _in_runs(_drawable(text, fonts))


def _drawable(text: str, fonts: Sequence[ImageFont.FreeTypeFont]) -> list[Run]:
    """The characters of ``text``, each with what draws it (:func:`_font_for`).
    Those no font has are left out rather than drawn as boxes, and the
    spaces around them collapse."""
    chars: list[Run] = []
    for ch, after in zip(text, f"{text} "[1:], strict=True):
        if ch.isspace():
            if chars and chars[-1][0] != " ":
                chars.append((" ", fonts[0]))
            continue
        font = _font_for(ch, fonts, plain=after == "\ufe0e")  # this asks for the plain sign
        if font is not None:
            chars.append((ch, font))
    while chars and chars[-1][0] == " ":
        chars.pop()
    return chars


def _in_runs(chars: Sequence[Run]) -> list[Run]:
    runs = (
        (_without_loose_marks("".join(ch for ch, _ in same), font), font)
        for piece in _pieces(chars)
        for font, same in groupby(piece, key=itemgetter(1))
    )
    return [(text, font) for text, font in runs if text]


def _without_loose_marks(text: str, font: Font) -> str:
    """A run without the accents that text shaping would put on a dotted circle, as their letter comes from
    another font, or draw as a box, as the font of their word hasn't got them."""
    if isinstance(font, _EmojiFont) or font.layout_engine == ImageFont.Layout.BASIC:
        return text
    here = [ch for ch in text if unicodedata.category(ch)[0] != "M" or _has_glyph(font, ch)]
    return "".join(dropwhile(lambda ch: unicodedata.category(ch)[0] == "M", here))


def _name_or_tag(name: str | None, tag: str, fonts: Sequence[ImageFont.FreeTypeFont]) -> str:
    """The name of a player or clan, or their tag when the name would show nothing: it has only blank
    letters, or none that a font here has."""
    drawn = "".join(s for s, _ in _runs(name or "", fonts))
    return name if name and shown_name(drawn, "") else tag


def _runs_width(runs: Sequence[Run]) -> float:
    return sum(font.getlength(s) for s, font in runs)


def fit_runs(text: str, fonts: Sequence[ImageFont.FreeTypeFont], max_width: float) -> list[Run]:
    """Runs for ``text`` cut with an ellipsis to fit ``max_width`` (drawing-scale px)."""
    chars = _drawable(text, fonts)
    runs = _in_runs(chars)
    while chars and _runs_width(runs) > max_width:
        chars.pop()
        while chars and chars[-1][0] == " ":
            chars.pop()
        runs = [*_in_runs(chars), ("…", fonts[0])]
    return runs


class _Pen(ImageDraw.ImageDraw):
    """Draws on ``canvas`` and knows it: an emoji in a text is a picture to paste there, and a shape is
    painted through a mask with a smooth edge."""

    def __init__(self, canvas: Image.Image) -> None:
        super().__init__(canvas, "RGBA")
        self.canvas = canvas

    def _paint(self, color: Sequence[int], x: int, y: int, mask: Image.Image) -> None:
        if len(color) == 4:
            mask = mask.point([v * color[3] // 255 for v in range(256)])
        self.canvas.paste(tuple(color[:3]), (x, y), mask)

    def _shape(self, points: Sequence[tuple[float, float]], margin: int, color, draw) -> None:
        """Paint what ``draw(pen, points)`` draws on a mask, up to ``margin`` pixels around its points."""
        x0, y0 = (math.floor(min(v)) - margin for v in zip(*points, strict=True))
        x1, y1 = (math.ceil(max(v)) + margin + 1 for v in zip(*points, strict=True))
        at = [((x - x0 + 0.5) * OVERSAMPLE, (y - y0 + 0.5) * OVERSAMPLE) for x, y in points]
        self._paint(color, x0, y0, _mask(x1 - x0, y1 - y0, lambda pen: draw(pen, at)))

    def polygon(self, xy, fill) -> None:
        self._shape(xy, 0, fill, lambda pen, points: pen.polygon(points, fill=255))

    def chord(self, xy, start, end, fill) -> None:
        self._shape((xy[:2], xy[2:]), 0, fill, lambda pen, box: pen.chord(box, start, end, fill=255))

    def arc(self, xy, start, end, fill, width) -> None:
        self._shape(
            (xy[:2], xy[2:]),
            0,
            fill,
            lambda pen, box: pen.arc(box, start, end, fill=255, width=width * OVERSAMPLE),
        )

    def line(self, xy, fill, width, joint=None) -> None:
        if joint is None:  # level or upright
            super().line(xy, fill, width)
            return
        for i in range(0, len(xy) - 1, 24):  # in pieces on small masks, a step of each under the next
            self._shape(
                xy[i : i + 26],
                width,
                fill,
                lambda pen, points: pen.line(points, fill=255, width=width * OVERSAMPLE, joint=joint),
            )

    def rounded_rectangle(self, xy, radius, fill=None, outline=None, width=1, *, corners=(True,) * 4) -> None:
        x0, y0, x1, y1 = map(round, xy)
        w, h = x1 + 1 - x0, y1 + 1 - y0
        mask = _rounded_mask(w, h, radius, corners)
        if fill is not None:
            self._paint(fill, x0, y0, mask)
        if outline is not None:
            ring = mask.copy()
            ring.paste(
                0, (width, width), _rounded_mask(w - 2 * width, h - 2 * width, radius - width, corners)
            )
            self._paint(outline, x0, y0, ring)

    def ellipse(self, xy, fill=None, outline=None, width=1) -> None:
        """A circle: the cards have no other ellipse."""
        self.rounded_rectangle(xy, math.inf, fill, outline, width)


def _draw_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    baseline: float,
    runs: Sequence[Run],
    fill,
    stroke_width: int = 0,
    stroke_fill=None,
    emojis: bool = True,
) -> None:
    """``emojis``: False leaves their places empty, for the shadow or the mask of a text. Their outline is
    half as wide as the letters'."""
    for s, font in runs:
        if not isinstance(font, _EmojiFont):
            draw.text(
                (x, baseline),
                s,
                font=font,
                fill=fill,
                anchor="ls",
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
        elif emojis:
            font.draw(draw.canvas, x, baseline, s, (stroke_width + 1) // 2, stroke_fill)
        x += font.getlength(s)


def _baseline(font: ImageFont.FreeTypeFont, center_y: float) -> float:
    """Baseline that centres capitals/digits on ``center_y``."""
    cap = -font.getbbox("H", anchor="ls")[1]
    return center_y + cap / 2


def _tracked(
    draw: ImageDraw.ImageDraw, x: float, baseline: float, text: str, font, fill, tracking: float, align: str
) -> None:
    """Letter-spaced text; ``align`` is left, right or center around ``x``."""
    width = sum(font.getlength(c) for c in text) + tracking * (len(text) - 1)
    if align == "right":
        x -= width
    elif align == "center":
        x -= width / 2
    for c in text:
        draw.text((x, baseline), c, font=font, fill=fill, anchor="ls")
        x += font.getlength(c) + tracking


# ------------------------------------------------------------------ shapes and fills


def _mix(a: RGB, b: RGB, t: float) -> RGB:
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))  # type: ignore[return-value]


def _gradient(size: tuple[int, int], stops: Sequence[tuple[float, RGB]], *, vertical: bool = False):
    n = 256
    colors = []
    for i in range(n):
        t = i / (n - 1)
        for (p0, c0), (p1, c1) in zip(stops, stops[1:], strict=False):
            if t <= p1:
                colors.append(_mix(c0, c1, (t - p0) / (p1 - p0) if p1 > p0 else 0))
                break
        else:
            colors.append(stops[-1][1])
    strip = Image.new("RGB", (1, n) if vertical else (n, 1))
    strip.putdata(colors)
    return strip.resize(size, Image.Resampling.BILINEAR)


def _mask(w: int, h: int, draw: Callable[[ImageDraw.ImageDraw], None]) -> Image.Image:
    """What ``draw`` paints white, ``OVERSAMPLE`` times as large: scaled down, its edge is smooth."""
    big = Image.new("L", (w * OVERSAMPLE, h * OVERSAMPLE), 0)
    draw(ImageDraw.Draw(big))
    return big.reduce(OVERSAMPLE)


@lru_cache(maxsize=64)
def _disc(r: int) -> Image.Image:
    end = 2 * r * OVERSAMPLE - 1
    return _mask(2 * r, 2 * r, lambda pen: pen.ellipse((0, 0, end, end), fill=255))


@lru_cache(maxsize=32)
def _rounded_mask(w: int, h: int, radius: float, corners: tuple[bool, ...] = (True,) * 4) -> Image.Image:
    """A box with round ``corners`` (clockwise from the top left)."""
    mask = Image.new("L", (w, h), 255)
    r = int(min(radius, w // 2, h // 2))
    for on, right, low in zip(corners, (0, 1, 1, 0), (0, 0, 1, 1), strict=True):
        if on and r > 0:
            quarter = _disc(r).crop((right * r, low * r, (right + 1) * r, (low + 1) * r))
            mask.paste(quarter, (right * (w - r), low * (h - r)))
    return mask


def _panel(canvas: Image.Image, box: tuple[int, int, int, int], radius: int, fill, border, width: int):
    """Rounded panel: ``border`` ``width`` px wide around ``fill``. Each is a colour or an image
    the size of the whole panel."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    outer = _rounded_mask(w, h, radius)
    if isinstance(border, Image.Image):
        canvas.paste(border, (x0, y0), outer)
    else:
        canvas.paste(border, box, outer)
    inner = _rounded_mask(w - 2 * width, h - 2 * width, max(0, radius - width))
    if isinstance(fill, Image.Image):
        canvas.paste(fill.crop((width, width, w - width, h - width)), (x0 + width, y0 + width), inner)
    else:
        canvas.paste(fill, (x0 + width, y0 + width, x1 - width, y1 - width), inner)


@lru_cache(maxsize=4)
def _logo(size: int) -> Image.Image:
    logo = Image.open(LOGO_PATH).convert("RGB").resize((size, size), Image.Resampling.LANCZOS)
    end = size * OVERSAMPLE - 7
    logo.putalpha(_mask(size, size, lambda pen: pen.ellipse((6, 6, end, end), fill=255)))
    return logo


def _star(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill: RGB) -> None:
    points = []
    for i in range(10):
        angle = -math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * 0.45
        points.append((cx + rr * math.cos(angle), cy + rr * math.sin(angle)))
    draw.polygon(points, fill=fill)


def _zone_mark(draw: ImageDraw.ImageDraw, cx: float, cy: float, zone: str | None) -> None:
    w, h = _px(20), _px(14)
    if zone == "up":
        draw.polygon([(cx, cy - h / 2), (cx + w / 2, cy + h / 2), (cx - w / 2, cy + h / 2)], fill=UP)
    elif zone == "down":
        draw.polygon([(cx - w / 2, cy - h / 2), (cx + w / 2, cy - h / 2), (cx, cy + h / 2)], fill=DOWN)
    elif zone == "same":
        draw.rounded_rectangle((cx - _px(8), cy - _px(2), cx + _px(8), cy + _px(2)), radius=_px(2), fill=SAME)


def _contained_image(data: bytes | None, size: int, fill: bool = False) -> Image.Image | None:
    """The image scaled to fit a ``size`` square whole, or None if there's none or it's unreadable.
    ``fill``: crop it to a square first, so it covers the whole square (hero portraits): a tall one
    (the Minion Prince's and Dragon Duke's avatars) keeps its top, from where the art starts, so
    the crown stays whole as in the square portraits; a wide one keeps its middle."""
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > 2048 * 2048:
                return None
            rgba = im.convert("RGBA")
    except Exception:  # any undecodable image just means "no badge"
        return None
    if fill and rgba.width != rgba.height:
        w, h = rgba.size
        if h > w:
            art = rgba.getchannel("A").getbbox()
            top = min(art[1] if art else 0, h - w)
            rgba = rgba.crop((0, top, w, top + w))
        else:
            left = (w - h) // 2
            rgba = rgba.crop((left, 0, left + h, h))
    return ImageOps.contain(rgba, (size, size), Image.Resampling.LANCZOS)


def _placeholder_badge(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], name: str) -> None:
    """Neutral stand-in when a badge couldn't be loaded: a ringed disc with the clan's initial."""
    x0, y0, x1, y1 = box
    inset = _px(3)
    draw.ellipse(
        (x0 + inset, y0 + inset, x1 - inset, y1 - inset), fill=(32, 32, 42), outline=BORDER, width=_px(2)
    )
    initial = next((c for c in name if c.isalnum()), "")
    runs = _runs(initial.upper(), _text_fonts(24, 600)) if initial else []
    if runs:
        width = _runs_width(runs)
        _draw_runs(draw, (x0 + x1) / 2 - width / 2, _baseline(runs[0][1], (y0 + y1) / 2), runs, MUTED)


# ------------------------------------------------------------------ CWL standings card


@dataclass(frozen=True)
class CardRow:
    """One clan in the standings. ``rank``: its place, None while there are none (nobody has fought);
    ``zone``: 'up' (promotion place), 'down' (demotion place), 'same' (stays in its league) or None
    (not known, so nothing is drawn); ``destruction``: the group's tiebreak total (sum of destruction %
    over every base attacked)."""

    rank: int | None
    zone: str | None
    name: str
    badge: bytes | None
    stars: int
    destruction: float
    tag: str | None = None


WIDTH = 1000
PAD = 36
LOGO_SIZE = 88
HEADER_TOP = 38
BOTTOM_PAD = 32
RADIUS = 14

# The standings card. Its text fills the rows: on a phone the card is only about 259 points wide.
LABELS_BASELINE = 178
ROWS_TOP = 192
ROW_H = 64
ROW_GAP = 8
ROWS_PAD = 26  # below the last row

# Column positions, relative to the row's left edge (row width = WIDTH - 2 * PAD = 928).
COL_ARROW = 28
COL_RANK = 70
COL_POS = 49  # the middle of both: their heading, and the place when there are no arrows
COL_BADGE = 104
BADGE = 56
COL_NAME = 182
COL_STAR = 722  # star icon centre; the number sits right-aligned just before it
STANDINGS_STAR = 30
STANDINGS_STAR_R = 14  # of the drawn one
COL_DEST = 904  # right edge
NAME_MAX_RIGHT = 620


def card_height(rows: int) -> int:
    if rows == 0:
        return ROWS_TOP + ROW_H + ROWS_PAD
    return ROWS_TOP + rows * (ROW_H + ROW_GAP) - ROW_GAP + ROWS_PAD


def render_cwl_standings(
    *,
    season: str,
    round_label: str,
    league: str | None,
    rows: Sequence[CardRow | tuple],
    highlight: str | None = None,
    league_icon: bytes | None = None,
    star_icon: bytes | None = None,
    final: bool = False,
    medals: str | None = None,
) -> bytes:
    """PNG of a CWL group's standings.

    ``season``: "November 2026"; ``round_label``: "4/7"; ``league``: "Master League II" or None;
    ``rows``: ``CardRow`` (or tuples in its field order) in rank order; ``highlight``: the tag
    (or name) of the server's clan, drawn with a crimson to gold border; ``league_icon``: the
    league's badge (PNG bytes), drawn before its name; ``star_icon``: the game's star; ``final``: the
    season is over, so the header says "Final standings" in place of the round; ``medals``: e.g.
    "Medals: 490", drawn in the header."""
    items = [r if isinstance(r, CardRow) else CardRow(*r) for r in rows]
    with _RENDER_LOCK:
        image = _render_standings(
            season, round_label, league, items, highlight, league_icon, star_icon, final, medals
        )
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _render_standings(
    season: str,
    round_label: str,
    league: str | None,
    rows: list[CardRow],
    highlight: str | None,
    league_icon: bytes | None = None,
    star_icon: bytes | None = None,
    final: bool = False,
    medals: str | None = None,
) -> Image.Image:
    height = card_height(len(rows))
    canvas = Image.new("RGB", (_px(WIDTH), _px(height)), BG)
    draw = _Pen(canvas)

    _backdrop(canvas)
    _header(canvas, draw, season, round_label, league, league_icon, final, medals)

    left = PAD
    labels = _inter(18, 600)
    base = _px(LABELS_BASELINE)
    if any(r.rank is not None for r in rows):
        _tracked(draw, _px(left + COL_POS), base, "POS", labels, MUTED, _px(1.6), "center")
    _tracked(draw, _px(left + COL_BADGE), base, "CLAN", labels, MUTED, _px(1.6), "left")
    _tracked(draw, _px(left + COL_STAR + STANDINGS_STAR_R), base, "STARS", labels, MUTED, _px(1.6), "right")
    _tracked(draw, _px(left + COL_DEST), base, "DESTRUCTION", labels, MUTED, _px(1.6), "right")

    if not rows:
        box = (_px(left), _px(ROWS_TOP), _px(WIDTH - PAD), _px(ROWS_TOP + ROW_H))
        _panel(canvas, box, _px(RADIUS), _row_fill(box[2] - box[0], box[3] - box[1]), BORDER, _px(1))
        font = _inter(18, 500)
        msg = "No standings yet"
        draw.text(
            (_px(WIDTH / 2), _baseline(font, _px(ROWS_TOP + ROW_H / 2))),
            msg,
            font=font,
            fill=MUTED,
            anchor="ms",
        )

    hl = (highlight or "").strip()
    col_rank = COL_RANK if any(r.zone for r in rows) else COL_POS
    images = _IconImages({STAR_ICON: star_icon})
    for i, row in enumerate(rows):
        top = ROWS_TOP + i * (ROW_H + ROW_GAP)
        is_hl = bool(hl) and (row.tag == hl if row.tag else row.name == hl)
        _row(canvas, draw, top, row, is_hl, col_rank, images)

    return canvas


def _backdrop(canvas: Image.Image) -> None:
    """A soft crimson to gold glow from the top edge, under a thin gradient band."""
    w = canvas.width
    glow_h = _px(230)
    glow = _gradient((w, glow_h), BRAND_GRADIENT)
    fade = Image.new("L", (1, 64))
    fade.putdata([round(44 * (1 - i / 63) ** 2) for i in range(64)])
    canvas.paste(glow, (0, 0), fade.resize((w, glow_h), Image.Resampling.BILINEAR))
    canvas.paste(_gradient((w, _px(4)), BRAND_GRADIENT), (0, 0))


def _draw_logo(canvas: Image.Image, draw: ImageDraw.ImageDraw) -> None:
    """The round ClashHero logo with a faint gold ring, top left of a card."""
    logo_px = _px(LOGO_SIZE)
    lx, ly = _px(PAD), _px(HEADER_TOP)
    canvas.paste(_logo(logo_px), (lx, ly), _logo(logo_px))
    draw.ellipse((lx, ly, lx + logo_px - 1, ly + logo_px - 1), outline=(*GOLD, 70), width=_px(1))


def _title(canvas: Image.Image, x: int, baseline: int, title: str, max_w: int, size: int = 34) -> None:
    """A Cinzel heading in the cream to gold gradient, shrunk (down to 22 px) to fit ``max_w``."""
    while size > 22 and _cinzel(size).getlength(title) > max_w:
        size -= 1
    font = _cinzel(size)
    x0, y0, x1, y1 = font.getbbox(title, anchor="ls")
    mask = Image.new("L", (x1 - x0, y1 - y0), 0)
    ImageDraw.Draw(mask).text((-x0, -y0), title, font=font, fill=255, anchor="ls")
    canvas.paste(_gradient(mask.size, TITLE_GRADIENT, vertical=True), (x + x0, baseline + y0), mask)


def _header(
    canvas,
    draw,
    season: str,
    round_label: str,
    league: str | None,
    league_icon: bytes | None = None,
    final: bool = False,
    medals: str | None = None,
) -> None:
    _draw_logo(canvas, draw)
    x = _px(PAD + LOGO_SIZE + 24)
    max_w = _px(WIDTH - PAD) - x
    _tracked(draw, x, _px(HEADER_TOP + 8), "GROUP STANDINGS", _inter(18, 600), GOLD, _px(1.9), "left")
    _title(canvas, x, _px(HEADER_TOP + 52), f"Clan War League · {season}", max_w, 42)

    fonts = _text_fonts(26, 500)
    sx, sb = x, _px(HEADER_TOP + 91)
    if medals:  # right-aligned on the league line; the league and round text yield to it
        medal_runs = fit_runs(medals, fonts, max_w // 3)
        mw = _runs_width(medal_runs)
        _draw_runs(draw, x + max_w - mw, sb, medal_runs, GOLD_LIGHT)
        max_w -= mw + _px(16)
    if league:
        icon = _contained_image(league_icon, _px(36))
        if icon is not None:  # the league's badge before its name, centred on the text
            canvas.paste(icon, (sx, sb - _px(9) - icon.height // 2), icon)
            sx += icon.width + _px(8)
        runs = fit_runs(league, fonts, max_w // 2)
        _draw_runs(draw, sx, sb, runs, TEXT)
        sx += _runs_width(runs) + _px(10)
        draw.text((sx, sb), "·", font=fonts[0], fill=DIM, anchor="ls")
        sx += fonts[0].getlength("·") + _px(10)
    _draw_runs(
        draw,
        sx,
        sb,
        fit_runs("Final standings" if final else f"Round {round_label}", fonts, max_w - (sx - x)),
        MUTED,
    )


@lru_cache(maxsize=4)
def _row_fill(w: int, h: int) -> Image.Image:
    return _gradient((w, h), ((0.0, SURFACE_2), (1.0, SURFACE)), vertical=True)


@lru_cache(maxsize=4)
def _highlight_fill(w: int, h: int) -> Image.Image:
    base = _mix(SURFACE_2, BG, 0.2)
    return _gradient(
        (w, h), ((0.0, _mix(base, CRIMSON, 0.2)), (0.6, _mix(base, EMBER, 0.1)), (1.0, _mix(base, GOLD, 0.1)))
    )


@lru_cache(maxsize=4)
def _highlight_border(w: int, h: int) -> Image.Image:
    return _gradient((w, h), BRAND_GRADIENT)


def _row(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    top: int,
    row: CardRow,
    highlighted: bool,
    col_rank: int,
    images: _IconImages,
) -> None:
    left = PAD
    box = (_px(left), _px(top), _px(WIDTH - PAD), _px(top + ROW_H))
    w, h = box[2] - box[0], box[3] - box[1]
    if highlighted:
        _panel(canvas, box, _px(RADIUS), _highlight_fill(w, h), _highlight_border(w, h), _px(2))
    else:
        _panel(canvas, box, _px(RADIUS), _row_fill(w, h), BORDER, _px(1))
    cy = _px(top + ROW_H / 2)

    if row.rank is not None:
        _zone_mark(draw, _px(left + COL_ARROW), cy, row.zone)
        rank_font = _inter(34, 700)
        draw.text(
            (_px(left + col_rank), _baseline(rank_font, cy)),
            str(row.rank),
            font=rank_font,
            fill={"up": UP, "down": DOWN}.get(row.zone or "", GOLD_LIGHT if highlighted else TEXT),
            anchor="ms",
        )

    name_fonts = _text_fonts(31, 600)
    name = _name_or_tag(row.name, row.tag or "?", name_fonts)
    bx, by = _px(left + COL_BADGE), cy - _px(BADGE) // 2
    badge_box = (bx, by, bx + _px(BADGE), by + _px(BADGE))
    badge = _contained_image(row.badge, _px(BADGE))
    if badge is None:
        _placeholder_badge(draw, badge_box, name)
    else:
        canvas.paste(
            badge, (bx + (_px(BADGE) - badge.width) // 2, by + (_px(BADGE) - badge.height) // 2), badge
        )

    runs = fit_runs(name, name_fonts, _px(NAME_MAX_RIGHT - COL_NAME))
    _draw_runs(draw, _px(left + COL_NAME), _baseline(name_fonts[0], cy), runs, TEXT)

    num = _inter(34, 700)
    draw.text(
        (_px(left + COL_STAR - 20), _baseline(num, cy)), str(row.stars), font=num, fill=TEXT, anchor="rs"
    )
    if not images.paste(canvas, STAR_ICON, _px(left + COL_STAR), cy, STANDINGS_STAR):
        _star(draw, _px(left + COL_STAR), cy, _px(STANDINGS_STAR_R), GOLD)

    dest = _inter(30, 500)
    draw.text(
        (_px(left + COL_DEST), _baseline(dest, cy)),
        f"{row.destruction:,.0f}%",
        font=dest,
        fill=TEXT,
        anchor="rs",
    )


# ------------------------------------------------------------------ legend armies card


@dataclass(frozen=True)
class ArmyBattle:
    """One battle on the legend cards (armies and day).

    ``army``: the army used (the attacker's on a defense, the player's own on an attack), None
    when no army code was recorded. ``stars`` and ``destruction`` are None for battles inferred
    from trophy changes, or ``estimated`` from the trophies (Legend I). ``autofill``: a defense the
    game filled in at the daily reset; when ``estimated``, what it cost isn't certain.
    ``opponent_tag`` stands in for a name that shows nothing."""

    trophies: int
    opponent: str | None = None
    opponent_tag: str | None = None
    opponent_th: int | None = None
    occurred_at: datetime | str | None = None
    stars: int | None = None
    destruction: int | None = None
    army: Army | None = None
    autofill: bool = False
    estimated: bool = False

    @property
    def detailed(self) -> bool:
        return self.stars is not None


ARMY_TOP = 158  # first battle panel
PANEL_GAP = 12
PANEL_PAD = 20  # a panel's inner margin, left and right
HEAD_CY = 34  # centre of a panel's top line, from the panel's top
HEAD_NAME = 21  # the opponent's name there
BODY_TOP = 66  # first icon line, from the panel's top
BODY_BOTTOM = 16
COMPACT_H = 68  # a panel without icons
LINE_H = 68
LINE_GAP = 6
TILE = 58
SMALL_TILE = 43  # a hero's pet and equipment
TILE_GAP = 8
GROUP_PAD = 6
NOTE_H = 36
MAX_CARD_BATTLES = 12
CONTENT_L = PAD + PANEL_PAD
CONTENT_W = WIDTH - 2 * (PAD + PANEL_PAD)

# A panel's top line, absolute x at 1x: name on the left; stars, destruction and trophies right.
NAME_X = CONTENT_L + 42
TROPHY_PILL_W = 94
COL_PILL = WIDTH - PAD - PANEL_PAD - TROPHY_PILL_W  # trophy pill's left edge
COL_PCT = COL_PILL - 20  # destruction, right-aligned
COL_STARS = COL_PCT - 72  # right edge of the last star
STAR_R = 11
STAR_STEP = 26

STAT_W = 158
STAT_GAP = 12
STAT_TOP = HEADER_TOP + 2
STAT_H = 86

KIND_TINT: dict[str, RGB] = {
    "troop": (168, 92, 214),
    "spell": (74, 138, 230),
    "hero": GOLD,
    "pet": (72, 184, 128),
    "equipment": EMBER,
}
LOSS_TEXT: RGB = (240, 98, 90)
GAIN_TEXT: RGB = (86, 204, 130)
EMPTY_STAR: RGB = (48, 48, 60)
GROUP_BORDER: RGB = (50, 50, 63)


def _signed(n: int) -> str:
    """``+12``, ``−32`` (a real minus sign) or ``0``."""
    return f"+{n:,}" if n > 0 else f"−{-n:,}" if n < 0 else "0"


def _day_label(day: str | date) -> str:
    """``2026-11-07`` -> ``Sat, Nov 7, 2026``."""
    try:
        d = day if isinstance(day, date) else date.fromisoformat(day)
    except ValueError:
        return str(day)
    return f"{d:%a}, {d:%b} {d.day}, {d.year}"


def _moment(at: datetime | str | None) -> datetime | None:
    """A battle's time, UTC when it doesn't say; None when unknown."""
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at)
        except ValueError:
            return None
    return at.replace(tzinfo=UTC) if at is not None and at.tzinfo is None else at


def _clock(at: datetime | str | None, *, weekday: bool = False) -> str | None:
    """``06:57 UTC``, or with the ``weekday`` ``Tue 06:57 UTC``; None when unknown."""
    if (at := _moment(at)) is None:
        return None
    return f"{at.astimezone(UTC):{'%a %H:%M' if weekday else '%H:%M'}} UTC"


def _ago(at: datetime | str | None, now: datetime) -> str | None:
    """``16h 38m ago``, ``2d 4h ago``, ``5m ago`` or ``just now``; None when unknown."""
    if (at := _moment(at)) is None:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    minutes = int((now - at).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h ago"
    return f"{hours}h {minutes}m ago" if hours else f"{minutes}m ago"


def initials(name: str) -> str:
    """Placeholder text for a unit without an icon: ``Super Bowler`` -> ``SB``, ``Healer`` ->
    ``He``, ``Rage Spell`` -> ``Ra``, ``P.E.K.K.A`` -> ``PE``."""
    words = re.findall(r"[A-Za-z0-9]+", name)
    if len(words) > 1 and words[-1].lower() == "spell":
        words = words[:-1]
    if not words:
        return (name.strip()[:1] or "?").upper()
    if len(words) == 1:
        return words[0][:1].upper() + words[0][1:2].lower()
    return (words[0][0] + words[1][0]).upper()


@dataclass(frozen=True)
class _Tile:
    unit: Unit
    size: int
    count: bool = False  # draw the ×count badge
    level: int | None = None  # draw a "Lv 27" badge


@dataclass
class _Block:
    """Something on an icon line: one bare tile, or a pill ("hero" or "cc") around tiles."""

    tiles: list[_Tile]
    gaps: list[int] = field(default_factory=list)  # space before each tile but the first
    style: str | None = None
    label: str | None = None

    @property
    def label_w(self) -> float:
        return _label_width(self.label) + 8 if self.label else 0

    @property
    def width(self) -> float:
        pad = 2 * GROUP_PAD if self.style else 0
        return pad + self.label_w + sum(t.size for t in self.tiles) + sum(self.gaps)

    def split(self, room: float) -> tuple[_Block, _Block] | None:
        """The leading tiles that fit in ``room`` and the rest, or None if none fit."""
        for n in range(len(self.tiles) - 1, 0, -1):
            head = _Block(self.tiles[:n], self.gaps[: n - 1], self.style, self.label)
            if head.width <= room:
                return head, _Block(self.tiles[n:], self.gaps[n:], self.style)
        return None


Line = list[tuple[float, _Block]]  # (x from the content's left edge, block)


def _label_width(text: str) -> float:
    font = _inter(12, 800)
    return (sum(font.getlength(c) for c in text) + _px(1.2) * (len(text) - 1)) / SCALE


def _flow(blocks: Sequence[_Block], width: float = CONTENT_W, gap: float = TILE_GAP) -> list[Line]:
    """Lay blocks out left to right, ``gap`` apart, wrapping onto new lines; a clan castle pill too long
    for the rest of a line is split across two."""
    lines: list[Line] = [[]]
    x = 0.0
    queue = list(blocks)
    while queue:
        block = queue.pop(0)
        line = lines[-1]
        start = x + gap if line else 0.0
        fits = start + block.width <= width
        parts = None if fits or block.style != "cc" else block.split(width - start)
        if fits or (not line and parts is None):
            line.append((start, block))
            x = start + block.width
            continue
        if parts:
            line.append((start, parts[0]))
            queue.insert(0, parts[1])
        else:
            queue.insert(0, block)
        lines.append([])
        x = 0.0
    return [line for line in lines if line]


def _hero_block(loadout: HeroLoadout) -> _Block:
    extras = [loadout.pet] if loadout.pet else []
    extras += list(loadout.equipment)
    tiles = [_Tile(loadout.hero, TILE), *(_Tile(u, SMALL_TILE) for u in extras)]
    gaps = [9] + [4] * (len(extras) - 1) if extras else []  # four heroes fill the line exactly
    return _Block(tiles, gaps, "hero")


def army_lines(army: Army | None) -> list[Line]:
    """Icon lines for an army: troops; spells with the clan castle pill (flush right when it
    shares the line); heroes, each in a pill with its pet and equipment. Long rows wrap."""
    if not army:
        return []
    lines: list[Line] = []
    troops = [_Block([_Tile(u, TILE, True)]) for u in army.troops]
    if troops:
        # 14 kinds stand a little closer together, so that the last isn't alone on a line.
        lines += _flow(troops, gap=5 if len(troops) == 14 else TILE_GAP)
    spells = [_Block([_Tile(u, TILE, True)]) for u in army.spells]
    cc_units = [*army.cc_troops, *army.cc_spells]
    cc = None
    if cc_units:
        split_at = len(army.cc_troops)
        gaps = [12 if i == split_at else 6 for i in range(1, len(cc_units))]
        cc = _Block([_Tile(u, TILE, True) for u in cc_units], gaps, "cc", "CC")
    if spells or cc:
        flowed = _flow(spells + ([cc] if cc else []))
        last = flowed[-1]
        if cc is not None and len(last) > 1 and last[-1][1] is cc:
            last[-1] = (CONTENT_W - cc.width, cc)
        lines += flowed
    heroes = [_hero_block(h) for h in army.heroes]
    if heroes:
        lines += _flow(heroes)
    return lines


def _panel_height(lines: Sequence[Line]) -> int:
    if not lines:
        return COMPACT_H
    return BODY_TOP + len(lines) * LINE_H + (len(lines) - 1) * LINE_GAP + BODY_BOTTOM


def _battle_lines(battle: ArmyBattle) -> list[Line]:
    return [] if battle.autofill else army_lines(battle.army)


def armies_card_height(battles: Sequence[ArmyBattle]) -> int:
    shown = list(battles)[-MAX_CARD_BATTLES:]
    if not shown:
        return ARMY_TOP + COMPACT_H + BOTTOM_PAD
    panels = sum(_panel_height(_battle_lines(b)) for b in shown) + PANEL_GAP * (len(shown) - 1)
    note = NOTE_H if len(battles) > len(shown) else 0
    return ARMY_TOP + panels + note + BOTTOM_PAD


def render_legend_armies(
    *,
    kind: str,
    player_name: str,
    player_tag: str,
    day: str | date,
    trophies: int | None,
    total: int | None,
    count: str | None,
    battles: Sequence[ArmyBattle],
    icons: Mapping[str, bytes] | None = None,
    now: datetime | None = None,
    trophies_estimated: bool = False,
    today: bool = True,
    period: str | None = None,
    through: bool = False,
) -> bytes:
    """PNG of one player's legend day, one panel per battle with the army drawn as icons.

    ``kind``: "defense" (the attackers' armies) or "attack" (the player's own); ``day``: the
    legend day ("2026-11-07"); ``trophies``: end-of-day trophies (None: nobody knows;
    ``trophies_estimated``: they aren't certain); ``total`` and ``count``: the day's trophy total and
    battle count for that side ("8/8"), None when nobody recorded the day; ``battles``: chronological,
    at most the last MAX_CARD_BATTLES are drawn; ``icons``: in-game unit name -> image bytes (units
    without one get a tile with their initials), and the game's trophy and star (drawn without them);
    ``now``: for "16h 38m ago" beside the battles of ``today``. A past day's have the time of day.

    Below Legend I the battles are a ranked week's: ``period`` is the heading then ("Week of Dec 21 –
    Dec 28"), and they have the weekday too; ``through``: they are only those up to ``day``."""
    items = list(battles)
    with _RENDER_LOCK:
        image = _render_armies(
            kind,
            player_name,
            player_tag,
            day,
            trophies,
            total,
            count,
            items,
            icons or {},
            now or datetime.now(UTC),
            trophies_estimated,
            today,
            period,
            through,
        )
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


class _IconImages:
    """Decoded icons for one render, by (name, size, fill)."""

    def __init__(self, icons: Mapping[str, bytes | None]) -> None:
        self.icons = icons
        self._cache: dict[tuple[str, int, bool], Image.Image | None] = {}

    def get(self, name: str, size: int, fill: bool = False) -> Image.Image | None:
        """``fill``: cropped to cover the whole square (see _contained_image)."""
        key = (name, size, fill)
        if key not in self._cache:
            self._cache[key] = _contained_image(self.icons.get(name), size, fill)
        return self._cache[key]

    def paste(self, canvas: Image.Image, name: str, cx: float, cy: float, size: float) -> bool:
        """Draw an icon ``size`` px tall (1x), centred on (cx, cy). False when there's none."""
        icon = self.get(name, _px(size))
        if icon is None:
            return False
        canvas.paste(icon, (round(cx - icon.width / 2), round(cy - icon.height / 2)), icon)
        return True


def _render_armies(
    kind: str,
    player_name: str,
    player_tag: str,
    day: str | date,
    trophies: int | None,
    total: int | None,
    count: str | None,
    battles: list[ArmyBattle],
    icons: Mapping[str, bytes],
    now: datetime,
    trophies_estimated: bool,
    today: bool,
    period: str | None,
    through: bool,
) -> Image.Image:
    height = armies_card_height(battles)
    canvas = Image.new("RGB", (_px(WIDTH), _px(height)), BG)
    draw = _Pen(canvas)
    _backdrop(canvas)
    images = _IconImages(icons)
    ended = _approx(trophies, trophies_estimated, ",") if trophies is not None else "\u2014"
    heading = (period or f"Legend day · {_day_label(day)}").replace("\xa0", " ")
    _armies_header(canvas, draw, images, kind, player_name, player_tag, heading, ended, total, count)

    noun = "defenses" if kind == "defense" else "attacks"
    shown = battles[-MAX_CARD_BATTLES:]
    first = len(battles) - len(shown)
    top = ARMY_TOP
    if not shown:
        _card_panel(canvas, top, COMPACT_H)
        font = _inter(18, 500)
        of = "up to this day" if through else "for this week" if period else "for this legend day"
        msg = f"No {noun} recorded {of}"
        draw.text(
            (_px(WIDTH / 2), _baseline(font, _px(top + COMPACT_H / 2))),
            msg,
            font=font,
            fill=MUTED,
            anchor="ms",
        )
    for i, battle in enumerate(shown):
        lines = _battle_lines(battle)
        if today and not period:
            when = _ago(battle.occurred_at, now)
        else:  # "19d 3h ago" would tell nobody anything
            when = _clock(battle.occurred_at, weekday=period is not None)
        _battle_panel(canvas, draw, top, first + i + 1, battle, lines, images, when)
        top += _panel_height(lines) + PANEL_GAP
    if first:
        font = _inter(15, 500)
        msg = f"Showing the latest {len(shown)} of {len(battles)} {noun}"
        draw.text(
            (_px(WIDTH / 2), _baseline(font, _px(top + NOTE_H / 2 - 8))),
            msg,
            font=font,
            fill=MUTED,
            anchor="ms",
        )
    # Half as large as the other cards: with all its icons, a day of eight battles would weigh 5 MB.
    return canvas.resize((WIDTH, height), Image.Resampling.LANCZOS)


def _card_panel(canvas: Image.Image, top: float, height: int) -> None:
    box = (_px(PAD), _px(top), _px(WIDTH - PAD), _px(top + height))
    _panel(canvas, box, _px(RADIUS), _row_fill(box[2] - box[0], box[3] - box[1]), BORDER, _px(1))


def _armies_header(
    canvas,
    draw,
    images: _IconImages,
    kind: str,
    name: str,
    tag: str,
    heading: str,
    trophies: str,
    total: int | None,
    count: str | None,
) -> None:
    _draw_logo(canvas, draw)
    x = _px(PAD + LOGO_SIZE + 24)
    stats_left = WIDTH - PAD - 2 * STAT_W - STAT_GAP
    max_w = _px(stats_left - 20) - x
    _tracked(draw, x, _px(HEADER_TOP + 18), heading.upper(), _inter(13, 600), GOLD, _px(1.9), "left")
    _title(canvas, x, _px(HEADER_TOP + 58), "Defense Armies" if kind == "defense" else "Attack Armies", max_w)

    fonts = _text_fonts(18, 600)
    base = _px(HEADER_TOP + 88)
    tag_font = _inter(17, 500)
    tag_w = tag_font.getlength(tag) + _px(24)
    name = _name_or_tag(name, tag, fonts)
    runs = fit_runs(name, fonts, max_w - tag_w)
    _draw_runs(draw, x, base, runs, TEXT)
    if name != tag:
        sx = x + _runs_width(runs) + _px(9)
        draw.text((sx, base), "·", font=fonts[0], fill=DIM, anchor="ls")
        sx += fonts[0].getlength("·") + _px(9)
        draw.text((sx, base), tag, font=tag_font, fill=MUTED, anchor="ls")

    _stat_tile(canvas, draw, stats_left, "TROPHIES", None, trophies, TEXT, images)
    color = MUTED if not total else LOSS_TEXT if total < 0 else GAIN_TEXT
    label = "DEFENSES" if kind == "defense" else "ATTACKS"
    value = _signed(total) if total is not None else "\u2014"
    _stat_tile(canvas, draw, stats_left + STAT_W + STAT_GAP, label, count, value, color, None)


def _stat_tile(
    canvas, draw, left: int, label: str, aside: str | None, value: str, color: RGB, images: _IconImages | None
):
    """A small panel in the header: a tracked label (with ``aside`` on the right) over a big
    value, after the trophy when there are ``images``."""
    _panel(
        canvas,
        (_px(left), _px(STAT_TOP), _px(left + STAT_W), _px(STAT_TOP + STAT_H)),
        _px(RADIUS),
        _row_fill(_px(STAT_W), _px(STAT_H)),
        BORDER,
        _px(1),
    )
    lb = _px(STAT_TOP + 28)
    _tracked(draw, _px(left + 16), lb, label, _inter(12, 700), DIM, _px(1.6), "left")
    if aside:
        draw.text((_px(left + STAT_W - 16), lb), aside, font=_inter(13, 700), fill=MUTED, anchor="rs")
    font = _inter(30, 700)
    vx, cy = _px(left + 16), _px(STAT_TOP + 58)
    if images is not None:
        if not images.paste(canvas, TROPHY_ICON, vx + _px(10), cy, 28):
            _trophy(draw, vx + _px(10), cy, _px(24), GOLD)
        vx += _px(28)
    draw.text((vx, _baseline(font, cy)), value, font=font, fill=color, anchor="ls")


def _trophy(draw: ImageDraw.ImageDraw, cx: float, cy: float, s: float, fill) -> None:
    """A trophy cup ``s`` px tall (drawing scale), centred on (cx, cy)."""
    w = max(1, round(s * 0.09))
    draw.rectangle((cx - 0.32 * s, cy - 0.48 * s, cx + 0.32 * s, cy - 0.30 * s), fill=fill)
    draw.chord((cx - 0.32 * s, cy - 0.74 * s, cx + 0.32 * s, cy + 0.12 * s), 0, 180, fill=fill)
    draw.arc((cx - 0.54 * s, cy - 0.44 * s, cx - 0.16 * s, cy - 0.02 * s), 90, 270, fill=fill, width=w)
    draw.arc((cx + 0.16 * s, cy - 0.44 * s, cx + 0.54 * s, cy - 0.02 * s), 270, 90, fill=fill, width=w)
    draw.rectangle((cx - 0.06 * s, cy + 0.06 * s, cx + 0.06 * s, cy + 0.30 * s), fill=fill)
    draw.rounded_rectangle(
        (cx - 0.26 * s, cy + 0.28 * s, cx + 0.26 * s, cy + 0.46 * s), radius=0.06 * s, fill=fill
    )


def _trophy_pill(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    cy: float,
    images: _IconImages,
    value: int,
    estimated: bool = False,
) -> None:
    """The battle's trophy change, red for a loss and green for a gain, at the panel's right (``~`` in
    front when ``estimated``)."""
    if value < 0:
        text_c, fill, border = LOSS_TEXT, _mix(SURFACE, DOWN, 0.2), _mix(BORDER, DOWN, 0.6)
    elif value > 0:
        text_c, fill, border = GAIN_TEXT, _mix(SURFACE, UP, 0.18), _mix(BORDER, UP, 0.55)
    else:
        text_c, fill, border = MUTED, SURFACE_2, BORDER
    h = _px(34)
    x0, x1 = _px(COL_PILL), _px(COL_PILL + TROPHY_PILL_W)
    y0 = _px(cy) - h // 2
    draw.rounded_rectangle((x0, y0, x1, y0 + h), radius=h / 2, fill=fill, outline=border, width=_px(1))
    font = _inter(19, 700)
    text = f"~{_signed(value)}" if estimated else _signed(value)
    cup = _px(15)
    width = cup + _px(6) + font.getlength(text)
    left = (x0 + x1) / 2 - width / 2
    if not images.paste(canvas, TROPHY_ICON, left + cup / 2, _px(cy), 20):
        _trophy(draw, left + cup / 2, _px(cy), cup, text_c)
    draw.text((left + cup + _px(6), _baseline(font, _px(cy))), text, font=font, fill=text_c, anchor="ls")


def _stars_row(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, cy: float, images: _IconImages, stars: int
) -> None:
    for i in range(3):
        cx = _px(COL_STARS - STAR_R - (2 - i) * STAR_STEP)
        if i >= stars or not images.paste(canvas, STAR_ICON, cx, _px(cy), 25):
            _star(draw, cx, _px(cy), _px(STAR_R), GOLD if i < stars else EMPTY_STAR)


def _index_badge(draw: ImageDraw.ImageDraw, cy: float, index: int) -> None:
    r = 14
    cx = CONTENT_L + r
    draw.ellipse(
        (_px(cx - r), _px(cy - r), _px(cx + r), _px(cy + r)),
        fill=(255, 255, 255, 8),
        outline=GROUP_BORDER,
        width=_px(1),
    )
    font = _inter(13 if index < 10 else 12, 700)
    draw.text((_px(cx), _baseline(font, _px(cy))), str(index), font=font, fill=MUTED, anchor="ms")


def _opponent(battle: ArmyBattle, fonts: Sequence[ImageFont.FreeTypeFont]) -> str:
    """Their name, else their tag; the game's log names nobody for some battles."""
    return _name_or_tag(battle.opponent, battle.opponent_tag or "Opponent unknown", fonts)


def _head_text(
    draw: ImageDraw.ImageDraw,
    cy: float,
    right: float,
    primary: str,
    th: int | None,
    secondary: str | None,
    primary_color: RGB = TEXT,
) -> None:
    """A panel's top line, left part: name (CJK-safe, cut with an ellipsis), a TH pill and a
    note such as the time, all fitted between NAME_X and ``right``. Compact panels pass a muted
    ``primary_color``."""
    name_fonts = _text_fonts(HEAD_NAME, 600)
    small = _inter(15, 500)
    th_font = _inter(12, 700)
    x, limit = _px(NAME_X), _px(right)
    th_text = f"TH{th}" if th else None
    th_w = th_font.getlength(th_text) + _px(16) if th_text else 0
    extras = (th_w + _px(10) if th_text else 0) + (small.getlength(secondary) + _px(14) if secondary else 0)
    room = max(_px(150), limit - x - extras)
    runs = fit_runs(primary, name_fonts, room)
    _draw_runs(draw, x, _baseline(name_fonts[0], _px(cy)), runs, primary_color)
    x += _runs_width(runs)
    if th_text:
        x += _px(10)
        h = _px(21)
        y0 = _px(cy) - h // 2
        draw.rounded_rectangle((x, y0, x + th_w, y0 + h), radius=_px(6), fill=(255, 255, 255, 14))
        draw.text((x + th_w / 2, _baseline(th_font, _px(cy))), th_text, font=th_font, fill=MUTED, anchor="ms")
        x += th_w
    if secondary and limit - x > _px(40):
        x += _px(14)
        sec = fit_runs(secondary, [small], limit - x)
        _draw_runs(draw, x, _baseline(small, _px(cy)), sec, MUTED)


def _battle_panel(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    top: int,
    index: int,
    battle: ArmyBattle,
    lines: list[Line],
    images: _IconImages,
    when: str | None,
) -> None:
    height = _panel_height(lines)
    _card_panel(canvas, top, height)
    cy = top + HEAD_CY
    _index_badge(draw, cy, index)
    _trophy_pill(canvas, draw, cy, images, battle.trophies, battle.autofill and battle.estimated)
    fonts = _text_fonts(HEAD_NAME, 600)
    if battle.autofill:
        why = "filled in by the game, no battle was played"
        _head_text(draw, cy, COL_PILL - 20, "Auto Defense", None, why, MUTED)
        return
    if not battle.detailed:
        note = " · ".join(x for x in ("inferred from trophy changes", when) if x)
        _head_text(draw, cy, COL_PILL - 20, _opponent(battle, fonts), None, note, MUTED)
        return
    _stars_row(canvas, draw, cy, images, max(0, min(3, battle.stars or 0)))
    pct = _inter(21, 600)
    draw.text(
        (_px(COL_PCT), _baseline(pct, _px(cy))),
        f"{battle.destruction or 0}%",
        font=pct,
        fill=TEXT,
        anchor="rs",
    )
    note = when if lines else " · ".join(x for x in (when, "army not recorded") if x)
    right = COL_STARS - 2 * STAR_STEP - 2 * STAR_R - 18
    _head_text(draw, cy, right, _opponent(battle, fonts), battle.opponent_th, note)
    if not lines:
        return
    y = top + BODY_TOP - 10
    draw.line(
        (_px(CONTENT_L), _px(y), _px(CONTENT_L + CONTENT_W), _px(y)), fill=(255, 255, 255, 12), width=_px(1)
    )
    y = top + BODY_TOP
    for line in lines:
        _draw_line(canvas, draw, line, y, images)
        y += LINE_H + LINE_GAP


def _draw_line(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, line: Line, top: float, images: _IconImages
) -> None:
    cy = top + LINE_H / 2
    for x, block in line:
        tx = CONTENT_L + x
        if block.style:
            _group_pill(canvas, (tx, top, tx + block.width, top + LINE_H), block.style)
            tx += GROUP_PAD
            if block.label:
                font = _inter(12, 800)
                _tracked(
                    draw,
                    _px(tx + 4),
                    _baseline(font, _px(cy)),
                    block.label,
                    font,
                    GOLD_LIGHT,
                    _px(1.2),
                    "left",
                )
                tx += block.label_w
        for i, tile in enumerate(block.tiles):
            if i:
                tx += block.gaps[i - 1]
            _draw_tile(canvas, draw, _px(tx), _px(cy - tile.size / 2), tile, images)
            tx += tile.size


def _group_pill(canvas: Image.Image, box: tuple[float, float, float, float], style: str) -> None:
    """The pill behind a hero group (neutral) or the clan castle (gold edged)."""
    if style == "cc":
        fill, border = _mix(SURFACE, GOLD, 0.08), _mix(BORDER, GOLD, 0.5)
    else:
        fill, border = _mix(SURFACE_2, TEXT, 0.03), GROUP_BORDER
    x0, y0, x1, y1 = (_px(v) for v in box)
    _panel(canvas, (x0, y0, x1, y1), _px(16), fill, border, _px(1))


@lru_cache(maxsize=16)
def _tile_fill(size: int, tint: RGB | None) -> Image.Image:
    if tint is None:
        stops = ((0.0, SURFACE_2), (1.0, SURFACE))
    else:
        stops = ((0.0, _mix(SURFACE_2, tint, 0.30)), (1.0, _mix(SURFACE, tint, 0.10)))
    return _gradient((size, size), stops, vertical=True)


def _draw_tile(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, x: int, y: int, tile: _Tile, images: _IconImages
) -> None:
    """A unit tile at (x, y) (drawing scale): its icon, else a tinted tile with its initials
    ("?" for a unit the bot doesn't know), plus the ×count badge for troops and spells. A hero's
    portrait covers the whole tile, even a tall one."""
    unit = tile.unit
    s = _px(tile.size)
    large = tile.size > 50  # not the army on the season card
    radius = _px(10 if large else 8)
    tint = KIND_TINT.get(unit.kind, MUTED) if unit.name else None
    border = _mix(BORDER, tint, 0.4) if tint else BORDER
    _panel(canvas, (x, y, x + s, y + s), radius, _tile_fill(s, tint), border, _px(1))
    b = _px(1)
    inner = s - 2 * b
    icon = images.get(unit.name, inner, fill=unit.kind == "hero") if unit.name else None
    if icon is not None:
        layer = Image.new("RGBA", (inner, inner), (0, 0, 0, 0))
        layer.alpha_composite(icon, ((inner - icon.width) // 2, (inner - icon.height) // 2))
        alpha = ImageChops.multiply(layer.getchannel("A"), _rounded_mask(inner, inner, radius - b))
        canvas.paste(layer.convert("RGB"), (x + b, y + b), alpha)
    else:
        text = initials(unit.name) if unit.name else "?"
        font = _inter(19 if large else 15, 700)
        color = _mix(TEXT, tint, 0.35) if tint else DIM
        cy = y + s / 2 - (_px(4) if tile.count else 0)  # clear of the count badge
        draw.text((x + s / 2, _baseline(font, cy)), text, font=font, fill=color, anchor="ms")
    if tile.count:
        _count_badge(draw, x + s, y + s, unit.count, 15 if large else 13)
    if tile.level:
        _level_badge(draw, x, y + s, tile.level)


def _level_badge(draw: ImageDraw.ImageDraw, left: int, bottom: int, level: int) -> None:
    """``Lv 27`` in a dark pill over a tile's bottom-left corner, as the game marks levels."""
    font, small = _inter(12, 700), _inter(9, 700)
    h, pad, gap = _px(16), _px(4), _px(2)
    x0, y1 = left + _px(2), bottom - _px(2)
    w = small.getlength("Lv") + gap + font.getlength(str(level))
    x1, y0 = x0 + w + 2 * pad, y1 - h
    draw.rounded_rectangle(
        (x0, y0, x1, y1), radius=h / 2, fill=(10, 10, 13, 232), outline=(255, 255, 255, 34), width=_px(1)
    )
    cy = (y0 + y1) / 2
    draw.text((x0 + pad, _baseline(font, cy)), "Lv", font=small, fill=MUTED, anchor="ls")
    draw.text(
        (x0 + pad + small.getlength("Lv") + gap, _baseline(font, cy)),
        str(level),
        font=font,
        fill=CREAM,
        anchor="ls",
    )


def _count_badge(draw: ImageDraw.ImageDraw, right: int, bottom: int, n: int, size: int) -> None:
    font = _inter(size, 700)
    text = f"×{n}"
    h, pad = _px(size + 5), _px(5)
    x1, y1 = right - _px(2), bottom - _px(2)
    x0, y0 = x1 - font.getlength(text) - 2 * pad, y1 - h
    draw.rounded_rectangle(
        (x0, y0, x1, y1), radius=h / 2, fill=(10, 10, 13, 232), outline=(255, 255, 255, 34), width=_px(1)
    )
    draw.text(((x0 + x1) / 2, _baseline(font, (y0 + y1) / 2)), text, font=font, fill=CREAM, anchor="ms")


# ------------------------------------------------------------------ the game's battle log window

# The game's "Battle Log" window exactly as the game draws it, and nothing around it: the window is
# the whole image. Geometry and colours are measured from the game's own screens: the Legend I list
# view (a 2000 px wide screenshot, halved to the card's 1000 px) and, for the weekly grid's tiles,
# the Legend II grid view. Text is in the game's font (game-assets/fonts, see
# services.icons.font_dir) with a thin dark outline and a drop shadow; without the font it falls
# back to Inter with the same outline.

GAME_FONT = "Clash_Bold.otf"
MAX_HIT = 40
MAX_DAY_ROWS = 30

INK: RGB = (26, 19, 16)  # outline and drop shadow of the game's text
WHITE: RGB = (255, 255, 255)
PALE_YELLOW: RGB = (248, 245, 200)  # band title, the total, the player's name (#f9f7cc)
ESTIMATE_TEXT: RGB = (222, 214, 205)  # the dimmed label of a row whose stars are estimated

# The window (colours sampled from the game, averaged over small areas).
GW_OUTLINE: RGB = (12, 6, 5)  # hairline around the whole window
GW_FRAME: RGB = (92, 79, 71)  # #5c4f47: frame, and the strip behind the tabs
GW_TAB: RGB = (169, 159, 147)  # #a99f93: an inactive tab, darkening towards its foot
GW_TAB_FOOT: RGB = (130, 117, 109)  # #82756d
GW_TAB_ACTIVE: RGB = (211, 207, 195)  # #d3cfc3: the active tab and the strip under the tabs
GW_BODY: RGB = (240, 232, 219)  # #f0e8db: the window's cream body
GW_SHADOW: RGB = (169, 157, 143)  # #a99d8f: the drop shadow under bars, rows and tiles
GW_BAND_TOP: RGB = (87, 35, 54)  # #572336: the maroon banner, lighter at its foot
GW_BAND_FOOT: RGB = (122, 46, 53)  # #7a2e35
GW_BAND_EDGE: RGB = (46, 21, 14)  # #2e150e
GW_SUB_TOP: RGB = (90, 34, 40)  # #5a2228: the Attacks / Defenses panels
GW_SUB_FOOT: RGB = (99, 41, 45)  # #63292d
GW_TOGGLE: RGB = (169, 165, 154)  # #a9a59a: the list / grid toggle
GW_TOGGLE_SHADE: RGB = (149, 142, 134)  # #958e86: its inner top shade
GW_TOGGLE_RIM: RGB = (227, 222, 214)  # #e3ded6: its lighter lower rim
GW_TOGGLE_ON: RGB = (140, 119, 105)  # #8c7769: the highlighted button
GW_TOGGLE_ON_LIGHT: RGB = (185, 156, 135)  # #b99c87: its lighter face
GW_TOGGLE_LINE: RGB = (70, 62, 55)  # the icons' and button's dark outline
GW_ICON: RGB = (214, 214, 214)  # #d6d6d6: the grid icon's squares
GW_TOGGLE_BAND: RGB = (65, 28, 39)  # #411c27: the toggle in the grid view's banner
GW_TOGGLE_BAND_RIM: RGB = (124, 74, 82)  # its lighter lower rim
GW_TOGGLE_ON_BAND: RGB = (176, 141, 118)  # its raised button, lighter than the list view's
GW_TOGGLE_ON_BAND_LIGHT: RGB = (208, 176, 150)
GW_CLOSE: RGB = (229, 50, 53)  # #e53235: the close button
GW_CLOSE_DARK: RGB = (186, 20, 22)  # #ba1416: its darker rim
GW_CLOSE_LIGHT: RGB = (244, 112, 110)  # its highlight

# Rows (list view) and tiles (grid view): a vertical gradient (stops), the border around the sides
# (and its width), the bottom border (and width), the light line along the top, the lighter lower
# edge. Sampled from the game: neutral #cfbeb6; 3-star attack #e6bb76 to #fbe577 with an orange
# rim #d08a1e; tripled defense #e49c8d to #d6b0a3 with a salmon rim #cb9288.
ROW_STYLES: dict[str, dict] = {
    "grey": {
        "stops": ((0.0, (204, 188, 180)), (0.1, (207, 190, 182)), (1.0, (207, 190, 182))),
        "side": (205, 191, 183),
        "side_w": 1.0,
        "foot": (220, 206, 195),
        "foot_w": 1.5,
        "top": (242, 233, 226),
    },
    "gold": {
        "stops": (
            (0.0, (237, 206, 123)),
            (0.1, (230, 187, 118)),
            (0.45, (231, 190, 118)),
            (1.0, (251, 229, 119)),
        ),
        "side": (212, 130, 27),
        "side_w": 2.0,
        "foot": (208, 138, 30),
        "foot_w": 2.5,
        "top": (250, 237, 169),
    },
    "red": {
        "stops": (
            (0.0, (225, 142, 124)),
            (0.12, (228, 156, 141)),
            (0.5, (214, 176, 163)),
            (0.88, (228, 150, 138)),
            (1.0, (228, 154, 141)),
        ),
        "side": (203, 146, 136),
        "side_w": 1.5,
        "foot": (228, 154, 141),
        "foot_w": 1.5,
        "top": (252, 193, 177),
    },
    "auto": {  # the game's "Auto Defense" rows: a cool blue-grey (#c9ccd4), sampled
        "stops": ((0.0, (196, 199, 208)), (0.1, (201, 204, 212)), (1.0, (203, 206, 214))),
        "side": (190, 194, 203),
        "side_w": 1.0,
        "foot": (214, 216, 224),
        "foot_w": 1.5,
        "top": (226, 229, 236),
    },
    "empty": {  # a pale sunken slot (#c9bfb7 to #dacfca), no shadow
        "stops": ((0.0, (201, 191, 183)), (0.18, (215, 205, 199)), (1.0, (218, 207, 202))),
        "side": (205, 195, 187),
        "side_w": 1.0,
        "foot": (222, 212, 206),
        "foot_w": 1.0,
        "top": None,
    },
}
# The weekly grid's tiles, sampled from the game's grid view (a slightly different screen).
TILE_STYLES: dict[str, dict] = {
    "grey": {**ROW_STYLES["grey"], "stops": ((0.0, (205, 188, 178)), (1.0, (197, 185, 172)))},
    "gold": {
        **ROW_STYLES["gold"],
        "stops": ((0.0, (234, 192, 122)), (0.5, (226, 191, 116)), (1.0, (220, 160, 58))),
        "side": (232, 176, 72),
        "foot": (190, 126, 40),
        "top": (250, 220, 120),
    },
    "red": {
        **ROW_STYLES["red"],
        "stops": ((0.0, (225, 157, 142)), (0.5, (216, 174, 161)), (1.0, (199, 135, 121))),
    },
    "auto": ROW_STYLES["auto"],
    "empty": ROW_STYLES["empty"],
}
# The battle log's stars: silver-white with a thin dark outline when earned, mid grey when not.
STAR_EARNED = ((246, 250, 251), (205, 220, 228))
STAR_GREY = ((178, 169, 160), (160, 151, 143))  # #a39990 to #aaa099, as sampled
STAR_GREY_LINE: RGB = (140, 131, 123)

# Geometry at 1x (the card is drawn at 2x), measured from the game.
GW_EDGE = 9  # frame around the body
GW_TAB_Y0, GW_BODY_Y = 8, 55  # the tabs stand from y=8 down into the body at y=55
GW_TAB_X0, GW_TAB_W, GW_TAB_GAP, GW_TAB_R = 79.5, 212.0, 5.5, 11
GW_TABS = ("Leaderboard", "Battle Log", "League History", "Town Halls")
GW_ACTIVE_TAB = 1
GW_CLOSE_BOX = (953.0, 6.0, 995.0, 52.0)
BODY_STRIP = 6  # the active tab's colour runs along the top of the body
GW_BODY_R = 10

DAY_BAR = (19.0, 66.0, 872.0, 110.5)  # the player bar
DAY_TOGGLE = (889.0, 66.0, 983.0, 111.0)
DAY_BAND = (16.0, 122.0, 983.5, 230.0)
BAND_H = DAY_BAND[3] - DAY_BAND[1]
SUB_Y = (68.5, 103.5)  # the Attacks / Defenses panels, from the banner's top
SUB_COLS = ((22.5, 492.5), (507.5, 977.0))
DAY_COLS = ((25.5, 486.0), (515.5, 976.0))  # left and right row columns
DAY_ROW_Y, DAY_ROW_PITCH, DAY_ROW_H = 239.0, 45.7, 34.5
ROW_R = 8

WEEK_BAND_Y = 61.0
GRID_PER_SIDE = 6
GRID_X = (27.0, 508.5)  # the first attack and defense tile
GRID_TILE_W, GRID_TILE_H = 71.0, 54.0
GRID_PITCH_X, GRID_PITCH_Y = 79.5, 65.5
GRID_TOP = WEEK_BAND_Y + BAND_H + 10
MAX_WEEK_ROWS = 20


def legend_day_rows(attacks: int, defenses: int, cap: int | None) -> int:
    """Slots per column: the daily cap (8, or 7 on a first Legend I day), else the battle count;
    never fewer than the battles played or 1, never more than MAX_DAY_ROWS."""
    return max(1, min(MAX_DAY_ROWS, max(cap or 0, attacks, defenses)))


def day_slot_box(side: int, index: int) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) at 1x of a list row: ``side`` 0 attacks (left), 1 defenses (right)."""
    x0, x1 = DAY_COLS[side]
    y0 = DAY_ROW_Y + index * DAY_ROW_PITCH
    return x0, y0, x1, y0 + DAY_ROW_H


def legend_day_height(rows: int) -> int:
    return round(day_slot_box(0, rows - 1)[3] + 9 + GW_EDGE)


def slot_style(battle: ArmyBattle, kind: str) -> str:
    """The game's colours, in the list and the grid alike: gold for a 3-star attack, red for a
    0-star attack or a defense the attacker 3-starred, grey otherwise. Battles without star data
    go by trophies (a max-trophy attack, a 40-trophy loss); the game's auto defenses are blue-grey."""
    if battle.autofill:
        return "auto"
    if kind == "attack":
        if battle.stars is None:
            return "gold" if battle.trophies >= MAX_HIT else "grey"
        return "gold" if battle.stars == 3 else "red" if battle.stars == 0 else "grey"
    if battle.stars is None:
        return "red" if battle.trophies <= -MAX_HIT else "grey"
    return "red" if battle.stars == 3 else "grey"


@lru_cache(maxsize=32)
def _clash_font(path: str, size: float) -> ImageFont.FreeTypeFont | None:
    try:
        return ImageFont.truetype(path, _px(size), layout_engine=ImageFont.Layout.BASIC)
    except OSError:
        log.warning("Couldn't load the game font %s; using Inter", path, exc_info=True)
        return None


def _game_fonts(size: float) -> tuple[ImageFont.FreeTypeFont, ...]:
    """The game's font when it's installed, then Inter and the CJK fallbacks."""
    path = font_dir() / GAME_FONT
    clash = _clash_font(str(path), size) if path.is_file() else None
    return (*((clash,) if clash else ()), _inter(size, 800), *_fallback_fonts(size))


def _stroke(size: float) -> int:
    return max(2, round(_px(size) * 0.09))


def _game_text(
    draw: ImageDraw.ImageDraw,
    x: float,
    cy: float,
    text: str | Sequence[Run],
    size: float,
    fill: RGB = WHITE,
    anchor: str = "l",
) -> float:
    """Text in the game's style at drawing scale: ``fill`` with a thin dark outline and a drop
    shadow, vertically centred on ``cy``; ``anchor`` l, m or r for ``x``. Returns the width."""
    runs = _runs(text, _game_fonts(size)) if isinstance(text, str) else list(text)
    if not runs:
        return 0
    width = _runs_width(runs)
    x -= width if anchor == "r" else width / 2 if anchor == "m" else 0
    base = _baseline(_game_fonts(size)[0], cy)
    stroke = _stroke(size)
    _draw_runs(draw, x, base + max(2, round(_px(size) * 0.08)), runs, INK, stroke, INK, emojis=False)
    _draw_runs(draw, x, base, runs, fill, stroke, INK)
    return width


def _spaced(text: str, size: float) -> str:
    """``text`` with the symbols nothing here can draw (emojis on a host without their font, mostly)
    turned into spaces, so names like ``Go🔥Banana`` keep their word break where the game shows one."""
    fonts = _game_fonts(size)
    out = []
    for ch in text:
        drawable = ch.isspace() or not _visible(ch) or _font_for(ch, fonts) is not None
        out.append(ch if drawable else " ")
    return " ".join("".join(out).split())


def _fit_game(text: str, size: float, min_size: float, max_w: float) -> tuple[list[Run], float]:
    """Runs for ``text`` shrunk from ``size`` down to ``min_size`` (in half points) to fit
    ``max_w`` (drawing scale), then cut with an ellipsis. Undrawable symbols keep a space."""
    text = _spaced(text, size)
    s = size
    while s >= min_size:
        runs = _runs(text, _game_fonts(s))
        if _runs_width(runs) + 2 * _stroke(s) <= max_w:
            return runs, s
        s -= 0.5
    return fit_runs(text, _game_fonts(min_size), max_w - 2 * _stroke(min_size)), min_size


class _TrophyIcon:
    """The trophy icon at the sizes a render needs, or a drawn cup when there's no image."""

    def __init__(self, data: bytes | None) -> None:
        self.data = data
        self._sizes: dict[int, Image.Image | None] = {}

    def draw(self, canvas: Image.Image, draw: ImageDraw.ImageDraw, cx: float, cy: float, size: float) -> None:
        """Centred on (cx, cy), ``size`` px tall at 1x."""
        px = _px(size)
        if px not in self._sizes:
            self._sizes[px] = _contained_image(self.data, px)
        icon = self._sizes[px]
        if icon is None:
            _trophy(draw, cx, cy + px * 0.04, px * 1.02, INK)
            _trophy(draw, cx, cy, px * 0.86, GOLD_LIGHT)
            return
        canvas.paste(icon, (round(cx - icon.width / 2), round(cy - icon.height / 2)), icon)


def _star_points(cx: float, cy: float, r: float, inner: float = 0.5) -> list[tuple[float, float]]:
    points = []
    for i in range(10):
        angle = -math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * inner
        points.append((cx + rr * math.cos(angle), cy + rr * math.sin(angle)))
    return points


def _game_star(canvas: Image.Image, draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, earned: bool):
    """A chunky in-game star (drawing scale): silver-white with a thin dark outline when earned,
    mid grey with a soft grey outline when not."""
    size = math.ceil(2 * r) + 4
    x0, y0 = round(cx - size / 2), round(cy - size / 2)
    points = _star_points((cx - x0) * OVERSAMPLE, (cy - y0) * OVERSAMPLE, r * OVERSAMPLE, 0.55)
    mask = _mask(size, size, lambda pen: pen.polygon(points, fill=255))
    top, bottom = STAR_EARNED if earned else STAR_GREY
    canvas.paste(_gradient((size, size), ((0.25, top), (0.85, bottom)), vertical=True), (x0, y0), mask)
    points = _star_points(cx, cy, r, 0.55)
    line = INK if earned else STAR_GREY_LINE
    draw.line([*points, points[0], points[1]], fill=line, width=max(2, round(r * 0.15)), joint="curve")


@lru_cache(maxsize=24)
def _bar_image(w: int, h: int, style: str, tile: bool = False) -> Image.Image:
    """A row, tile or bar as the game draws it (drawing scale): rounded, a soft vertical gradient,
    a rim (thicker at the foot), a light line along the top and, except for empty slots, a drop
    shadow under it. The image is taller than ``h`` by the shadow."""
    spec = (TILE_STYLES if tile else ROW_STYLES)[style]
    radius = _px(ROW_R)
    shadow = 0 if style == "empty" else _px(4)
    im = Image.new("RGBA", (w, h + shadow), (0, 0, 0, 0))
    if shadow:
        soft = Image.new("RGBA", (w, h + shadow), (0, 0, 0, 0))
        soft.paste((*GW_SHADOW, 120), (0, shadow, w, h + shadow), _rounded_mask(w, h, radius))
        soft.paste((*GW_SHADOW, 255), (0, shadow // 2, w, h + shadow // 2), _rounded_mask(w, h, radius))
        im.alpha_composite(soft)
    body = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    body.paste((*spec["side"], 255), (0, 0, w, h), _rounded_mask(w, h, radius))
    foot = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    foot.paste((*spec["foot"], 255), (0, 0, w, h), _rounded_mask(w, h, radius))
    body.paste(foot.crop((0, h // 2, w, h)), (0, h // 2), foot.crop((0, h // 2, w, h)))
    sw, fw = max(1, _px(spec["side_w"])), max(1, _px(spec["foot_w"]))
    iw, ih = w - 2 * sw, h - sw - fw
    fill = _gradient((iw, ih), spec["stops"], vertical=True)
    body.paste(fill, (sw, sw), _rounded_mask(iw, ih, max(1, radius - sw)))
    if spec["top"] is not None:
        ImageDraw.Draw(body).line((radius, sw, w - radius, sw), fill=(*spec["top"], 255), width=_px(1))
    im.alpha_composite(body)
    return im


def _paste_bar(
    canvas: Image.Image, box: tuple[float, float, float, float], style: str, tile: bool = False
) -> None:
    x0, y0, x1, y1 = (_px(v) for v in box)
    im = _bar_image(x1 - x0, y1 - y0, style, tile)
    canvas.paste(im, (x0, y0), im)


# -------------------------------------------------------------- window chrome


def _window(canvas: Image.Image, draw: ImageDraw.ImageDraw, height: int) -> None:
    """The window: frame, the four tabs (Battle Log active), the close button and the body."""
    w = _px(WIDTH)
    h = _px(height)
    canvas.paste(GW_FRAME, (0, 0, w, h))
    draw.rectangle((0, 0, w - 1, h - 1), outline=GW_OUTLINE, width=_px(1))

    radius = _px(GW_TAB_R)
    tabs = [GW_TAB_X0 + i * (GW_TAB_W + GW_TAB_GAP) for i in range(len(GW_TABS))]
    for i, tx in enumerate(tabs):
        if i == GW_ACTIVE_TAB:
            continue
        box = (_px(tx), _px(GW_TAB_Y0), _px(tx + GW_TAB_W), _px(GW_BODY_Y) + radius)
        mask = _rounded_mask(box[2] - box[0], box[3] - box[1], radius, (True, True, False, False))
        stops = ((0.0, GW_TAB), (0.45, GW_TAB), (0.85, GW_TAB_FOOT), (1.0, GW_TAB_FOOT))
        canvas.paste(_gradient(mask.size, stops, vertical=True), box[:2], mask)

    bx0, by0, bx1, by1 = _px(GW_EDGE), _px(GW_BODY_Y), _px(WIDTH - GW_EDGE), _px(height - GW_EDGE)
    strip = BODY_STRIP / (height - GW_EDGE - GW_BODY_Y)
    stops = ((0.0, GW_TAB_ACTIVE), (strip, GW_TAB_ACTIVE), (strip * 1.4, GW_BODY), (1.0, GW_BODY))
    body = _gradient((bx1 - bx0, by1 - by0), stops, vertical=True)
    canvas.paste(body, (bx0, by0), _rounded_mask(bx1 - bx0, by1 - by0, _px(GW_BODY_R)))

    tx = tabs[GW_ACTIVE_TAB]
    draw.rounded_rectangle(
        (_px(tx), _px(GW_TAB_Y0), _px(tx + GW_TAB_W), _px(GW_BODY_Y + BODY_STRIP)),
        radius=radius,
        fill=GW_TAB_ACTIVE,
        corners=(True, True, False, False),
    )
    for tx, label in zip(tabs, GW_TABS, strict=True):
        _game_text(draw, _px(tx + GW_TAB_W / 2), _px(29.5), label, 16.5, anchor="m")
    _close_button(canvas, draw)


FLAG_CENTER = ((GW_EDGE + GW_TAB_X0) / 2, (GW_TAB_Y0 + GW_BODY_Y) / 2)  # left of the first tab
FLAG_MAX = (36, 24)  # as large as the game draws it


def _flag_image(data: bytes) -> Image.Image | None:
    """The flag fitted inside FLAG_MAX (drawing scale, aspect kept), or None if unreadable."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > 1024 * 1024:
                return None
            return ImageOps.contain(
                im.convert("RGBA"), (_px(FLAG_MAX[0]), _px(FLAG_MAX[1])), Image.Resampling.LANCZOS
            )
    except Exception:  # any undecodable image just means no flag
        return None


def _draw_flag(canvas: Image.Image, draw: ImageDraw.ImageDraw, data: bytes) -> None:
    """The player's country flag in the frame left of the "Leaderboard" tab, as the game shows
    it, with a soft shadow and a thin dark outline so light flags don't vanish."""
    im = _flag_image(data)
    if im is None:
        return
    cx, cy = (_px(v) for v in FLAG_CENTER)
    x0, y0 = round(cx - im.width / 2), round(cy - im.height / 2)
    x1, y1 = x0 + im.width, y0 + im.height
    draw.rectangle((x0 + _px(1), y0 + _px(1.5), x1 + _px(1), y1 + _px(1.5)), fill=(0, 0, 0, 80))
    canvas.paste(im, (x0, y0), im)
    draw.rectangle((x0 - _px(1), y0 - _px(1), x1, y1), outline=GW_OUTLINE, width=_px(1))


def _close_button(canvas: Image.Image, draw: ImageDraw.ImageDraw) -> None:
    """The red square close button with a white X."""
    x0, y0, x1, y1 = (_px(v) for v in GW_CLOSE_BOX)
    r = _px(8)
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=GW_OUTLINE)
    inset = _px(1.5)
    w, h = x1 - x0 - 2 * inset, y1 - y0 - 2 * inset
    face = _gradient((w, h), ((0.0, GW_CLOSE_LIGHT), (0.3, GW_CLOSE), (1.0, GW_CLOSE_DARK)), vertical=True)
    canvas.paste(face, (x0 + inset, y0 + inset), _rounded_mask(w, h, r - inset))
    draw.rounded_rectangle(
        (x0 + inset, y0 + inset, x1 - inset, y1 - inset),
        radius=r - inset,
        outline=GW_CLOSE_DARK,
        width=_px(1.5),
    )
    _game_text(draw, (x0 + x1) / 2, (y0 + y1) / 2 - _px(1), "X", 26, anchor="m")


def _toggle(canvas: Image.Image, draw: ImageDraw.ImageDraw, box: tuple[float, ...], grid: bool) -> None:
    """The list / grid view toggle with the current view on a raised button. In the list view it's
    a grey box beside the player bar (brown button); in the grid view it sits in the banner, a
    dark maroon pill (lighter tan button)."""
    x0, y0, x1, y1 = (_px(v) for v in box)
    r = _px(12)
    if grid:
        draw.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=GW_TOGGLE_BAND_RIM)
        draw.rounded_rectangle((x0, y0, x1, y1 - _px(1.5)), radius=r, fill=GW_TOGGLE_BAND)
        on, on_light, bars = GW_TOGGLE_ON_BAND, GW_TOGGLE_ON_BAND_LIGHT, GW_ICON
    else:
        draw.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=GW_TOGGLE_RIM)
        draw.rounded_rectangle((x0, y0, x1, y1 - _px(2)), radius=r, fill=GW_TOGGLE_SHADE)
        draw.rounded_rectangle((x0, y0 + _px(2.5), x1, y1 - _px(2)), radius=r, fill=GW_TOGGLE)
        on, on_light, bars = GW_TOGGLE_ON, GW_TOGGLE_ON_LIGHT, WHITE
    half = (x1 - x0) / 2
    for i, is_grid in enumerate((False, True)):
        cx = x0 + half * (i + 0.5)
        cy = (y0 + y1) / 2
        if is_grid == grid:
            bw, bh = _px(38), _px(39)
            b = (cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2)
            draw.rounded_rectangle(b, radius=_px(8), fill=GW_TOGGLE_LINE)
            inner = (b[0] + _px(2), b[1] + _px(2), b[2] - _px(2), b[3] - _px(2.5))
            draw.rounded_rectangle(inner, radius=_px(6.5), fill=on)
            draw.rounded_rectangle(
                (inner[0] + _px(2.5), inner[1] + _px(2.5), inner[2] - _px(2.5), inner[3] - _px(2.5)),
                radius=_px(5),
                fill=on_light,
            )
        if is_grid:
            s, g = _px(10.5), _px(4)
            for dx in (-1, 1):
                for dy in (-1, 1):
                    sx = cx + dx * (g / 2 + s / 2)
                    sy = cy + dy * (g / 2 + s / 2)
                    draw.rounded_rectangle(
                        (sx - s / 2, sy - s / 2, sx + s / 2, sy + s / 2),
                        radius=_px(2),
                        fill=WHITE if grid else GW_ICON,
                        outline=GW_TOGGLE_LINE,
                        width=_px(1.5),
                    )
        else:
            bw, bh = _px(25), _px(6.5)
            for k in (-1, 0, 1):
                by = cy + k * _px(9)
                draw.rounded_rectangle(
                    (cx - bw / 2, by - bh / 2, cx + bw / 2, by + bh / 2),
                    radius=_px(3),
                    fill=bars,
                    outline=GW_TOGGLE_LINE,
                    width=_px(1.5),
                )


def _band(canvas: Image.Image, draw: ImageDraw.ImageDraw, y0: float) -> None:
    """The maroon banner, with only a very faint diamond texture."""
    x0, x1 = DAY_BAND[0], DAY_BAND[2]
    w, h = _px(x1 - x0), _px(BAND_H)
    band = _gradient(
        (w, h),
        ((0.0, GW_BAND_TOP), (0.3, GW_BAND_TOP), (0.6, GW_BAND_FOOT), (1.0, GW_BAND_FOOT)),
        vertical=True,
    )
    lattice = ImageDraw.Draw(band, "RGBA")  # on the RGB image, so the faint strokes blend
    step = _px(46)
    for k in range(-h // step - 1, w // step + 2):
        lattice.line((k * step, 0, k * step + h, h), fill=(0, 0, 0, 22), width=_px(1.5))
        lattice.line((k * step + h, 0, k * step, h), fill=(0, 0, 0, 22), width=_px(1.5))
        lattice.line(
            (k * step + _px(1.5), 0, k * step + h + _px(1.5), h), fill=(255, 255, 255, 9), width=_px(1)
        )
    _panel(
        canvas,
        (_px(x0), _px(y0), _px(x1), _px(y0 + BAND_H)),
        _px(8),
        band.convert("RGB"),
        GW_BAND_EDGE,
        _px(1),
    )


def _band_totals(
    canvas,
    draw,
    trophy: _TrophyIcon,
    y0: float,
    offense: int | None,
    defense: int | None,
    gains: bool = False,
) -> None:
    """The banner's lower line: the darker "Attacks" and "Defenses" panels with their totals, a dash
    when nobody recorded the battles. ``gains``: defenses earn trophies, below Legend League I."""
    sy0, sy1 = y0 + SUB_Y[0], y0 + SUB_Y[1]
    totals = ("\u2014", "\u2014")
    if offense is not None and defense is not None:
        totals = signed(offense), defense_change(defense, gains=gains)
    for (cx0, cx1), label, value in zip(SUB_COLS, ("Attacks", "Defenses"), totals, strict=True):
        w, h = _px(cx1 - cx0), _px(sy1 - sy0)
        fill = _gradient((w, h), ((0.0, GW_SUB_TOP), (1.0, GW_SUB_FOOT)), vertical=True)
        canvas.paste(fill, (_px(cx0), _px(sy0)), _rounded_mask(w, h, _px(7)))
        cy = _px((sy0 + sy1) / 2)
        _game_text(draw, _px(cx0 + 6), cy, label, 17)
        icon_cx = cx1 - 25.5
        trophy.draw(canvas, draw, _px(icon_cx), cy, 27)
        _game_text(draw, _px(icon_cx - 20), cy, value, 14.5, anchor="r")


# -------------------------------------------------------------- Legend I: the list view


def render_legend_day(
    *,
    player_name: str,
    player_tag: str | None = None,
    day: str | date,
    today: bool,
    trophies: int | None,
    cap: int | None,
    attacks: Sequence[ArmyBattle],
    defenses: Sequence[ArmyBattle],
    trophy_icon: bytes | None = None,
    rank: int | None = None,
    eod: int | None = None,
    eod_rank: int | None = None,
    flag: bytes | None = None,
    bod: int | None = None,
    bod_rank: int | None = None,
    tracked: bool = True,
    eod_estimated: bool = False,
    bod_estimated: bool = False,
    reset: bool = False,
) -> bytes:
    """PNG of a legend day as the game's Legend League battle log (list view).

    ``player_tag`` stands in for a name that shows nothing.
    ``trophies``: the player's trophies now (the "Total", shown for today); ``eod``: the trophies
    at the end of the previous day for today (the day's start), at the end of that day for a past
    day; ``eod_rank``: the global rank at that end of day; ``eod_estimated``: neither is certain
    (``EOD: ~5062``); ``rank``: the player's global rank now
    (each shown only when known); ``cap``: the daily attack/defense cap (None for tiers without
    one); ``attacks``/``defenses``: chronological; ``trophy_icon``: image bytes for the trophy (a
    cup is drawn without it); ``flag``: the player's country flag (image bytes), top left;
    ``bod``: a past day's trophies at the beginning of the day, shown as "BOD" on the right (today
    shows the "Total" there; the date is already in the band), with ``bod_rank``, the global rank
    at the end of the day before; ``bod_estimated`` as ``eod_estimated``; ``tracked``: False when
    nobody recorded the day's battles; ``reset``: today began at 5000 again and not at the ``eod``, and
    the band says so."""
    with _RENDER_LOCK:
        battles = list(attacks), list(defenses)
        image = _render_day(
            _name_or_tag(player_name, player_tag or "?", _game_fonts(20)),
            day,
            today,
            trophies,
            cap,
            *battles,
            trophy_icon,
            rank,
            eod,
            eod_rank,
            flag,
            bod,
            bod_rank,
            tracked,
            eod_estimated,
            bod_estimated,
            reset,
        )
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _approx(trophies: int, estimated: bool, spec: str = "") -> str:
    return f"~{trophies:{spec}}" if estimated else f"{trophies:{spec}}"


def _render_day(
    player_name: str,
    day: str | date,
    today: bool,
    trophies: int | None,
    cap: int | None,
    attacks: list[ArmyBattle],
    defenses: list[ArmyBattle],
    trophy_icon: bytes | None,
    rank: int | None,
    eod: int | None = None,
    eod_rank: int | None = None,
    flag: bytes | None = None,
    bod: int | None = None,
    bod_rank: int | None = None,
    tracked: bool = True,
    eod_estimated: bool = False,
    bod_estimated: bool = False,
    reset: bool = False,
) -> Image.Image:
    rows = legend_day_rows(len(attacks), len(defenses), cap)
    height = legend_day_height(rows)
    canvas = Image.new("RGB", (_px(WIDTH), _px(height)), GW_FRAME)
    draw = _Pen(canvas)
    trophy = _TrophyIcon(trophy_icon)
    _window(canvas, draw, height)
    if flag:
        _draw_flag(canvas, draw, flag)
    try:
        d = day if isinstance(day, date) else date.fromisoformat(day)
        day_short = f"{d:%b %d}"
    except ValueError:
        day_short = str(day)
    if today:
        right = ("Total:", str(trophies) if trophies is not None else "\u2014")
    else:  # the date is in the band; the right shows where the day began
        right = ("BOD:", _approx(bod, bod_estimated) if bod is not None else "\u2014")
    left = _approx(eod, eod_estimated) if eod is not None else None
    _day_player_bar(
        canvas, draw, trophy, player_name, rank, right, left, eod_rank, None if today else bod_rank
    )
    _toggle(canvas, draw, DAY_TOGGLE, grid=False)
    offense = sum(b.trophies for b in attacks) if tracked else None
    defense = sum(b.trophies for b in defenses) if tracked else None
    title = "Current League Day" if today else f"League Day · {day_short}"
    _day_band(canvas, draw, trophy, title, offense, defense, reset)

    for side, (kind, battles) in enumerate((("attack", attacks), ("defense", defenses))):
        shown = battles[-rows:]
        for i in range(rows):
            _day_slot(canvas, draw, trophy, day_slot_box(side, i), kind, shown[i] if i < len(shown) else None)
    return canvas


BAR_NUMBER = 18  # trophy numbers in the player bar (labels are 19)


def _day_player_bar(
    canvas,
    draw,
    trophy: _TrophyIcon,
    name: str,
    rank: int | None,
    right: tuple[str, str],
    eod: str | None,
    eod_rank: int | None,
    right_rank: int | None = None,
) -> None:
    """The player bar: ``#rank`` (when known) in white and the name in pale yellow on the left;
    ``EOD: 5062 (#2451)`` in the middle (the rank only when known); ``right`` (``Total: 4931``
    for today, ``BOD: 4945 (#9013)`` for a past day) and a big trophy on the right. Numbers without
    thousands separators, as in the game; the name shrinks, then is cut, to fit."""
    _paste_bar(canvas, DAY_BAR, "grey")
    x0, y0, x1, y1 = DAY_BAR
    cy = _px((y0 + y1) / 2 - 1)
    icon_cx = 838.5
    trophy.draw(canvas, draw, _px(icon_cx), cy, 35)
    label, value = right
    value_right = _px(icon_cx - 22)
    if right_rank:  # BOD's rank: the end-of-day rank of the day before
        value_right -= _game_text(
            draw, value_right, cy, f"(#{right_rank})", BAR_NUMBER - 1, anchor="r"
        ) + _px(6)
    value_w = _game_text(draw, value_right, cy, value, BAR_NUMBER, PALE_YELLOW, anchor="r")
    label_right = value_right - value_w - _px(8)
    limit = label_right - _game_text(draw, label_right, cy, label, 19, anchor="r")

    if eod is not None:
        parts = [("EOD:", 19, WHITE, 0), (eod, BAR_NUMBER, PALE_YELLOW, _px(8))]
        if eod_rank:
            parts.append((f"(#{eod_rank})", BAR_NUMBER - 1, WHITE, _px(6)))
        widths = [_runs_width(_runs(t, _game_fonts(sz))) + gap for t, sz, _, gap in parts]
        group = sum(widths)
        x = min(_px(480) - group / 2, limit - _px(24) - group)
        limit = x
        for (text, sz, fill, gap), w in zip(parts, widths, strict=True):
            _game_text(draw, x + gap, cy, text, sz, fill)
            x += w

    x = _px(x0 + 13)
    if rank:
        x += _game_text(draw, x, cy, f"#{rank}", 20) + _px(5)
    room = limit - _px(20) - x
    runs, size = _fit_game(name, 20, 12, room)
    _game_text(draw, x, cy, runs, size, PALE_YELLOW)


RESET_NOTE = "\u21ba Beginning of day trophies reset to 5000"  # as under the table of /legends logs


def _day_band(
    canvas, draw, trophy: _TrophyIcon, title: str, offense: int | None, defense: int | None, reset: bool
) -> None:
    y0 = DAY_BAND[1]
    _band(canvas, draw, y0)
    cy = _px(y0 + 33)
    title_end = _px(DAY_BAND[0] + 9) + _game_text(draw, _px(DAY_BAND[0] + 9), cy, title, 22, PALE_YELLOW)
    # The game shows the day's total without a plus sign.
    net = str(offense + defense) if offense is not None and defense is not None else "\u2014"
    net_w = _runs_width(_runs(net, _game_fonts(22)))
    icon_cx = max(468.5, (title_end + _px(20) + net_w) / SCALE + 23)
    trophy.draw(canvas, draw, _px(icon_cx), cy + _px(1), 37)
    _game_text(draw, _px(icon_cx - 19), cy, net, 22, (251, 250, 206), anchor="r")
    if reset:
        _game_text(draw, _px(SUB_COLS[1][0] + 6), cy, RESET_NOTE, 17, PALE_YELLOW)
    _band_totals(canvas, draw, trophy, y0, offense, defense)


def _day_slot(canvas, draw, trophy: _TrophyIcon, box, kind: str, battle: ArmyBattle | None) -> None:
    style = "empty" if battle is None else slot_style(battle, kind)
    _paste_bar(canvas, box, style)
    if battle is None:
        return
    x0, y0 = box[0], box[1]
    cy = _px(y0 + 16)
    trophy.draw(canvas, draw, _px(x0 + 440.5), _px(y0 + 17), 27)
    change = signed(battle.trophies) if kind == "attack" else defense_change(battle.trophies)
    if battle.autofill and battle.estimated:
        change = f"~{change}"
    _game_text(draw, _px(x0 + 418), cy, change, 14, anchor="r")
    name_x = _px(x0 + 6)
    label = "Attack" if kind == "attack" else "Defense"
    if battle.autofill:  # as in the game: "Auto Defense", a little indented, no stars or %
        _game_text(draw, name_x + _px(16), cy, "Auto Defense", 14)
        return
    if not battle.detailed:
        _game_text(draw, name_x, cy, label, 14)
        return
    for i in range(3):
        _game_star(
            canvas, draw, _px(x0 + 288.25 + 21 * i), _px(y0 + 15.5), _px(11.2), i < (battle.stars or 0)
        )
    pct_right = _px(x0 + 272.5)
    pct = f"~{battle.destruction or 0}%" if battle.estimated else f"{battle.destruction or 0}%"
    pct_w = _game_text(draw, pct_right, cy, pct, 14.5, anchor="r")
    if battle.estimated:  # stars and % estimated from the trophies: no opponent known
        _game_text(draw, name_x, cy, label, 14, ESTIMATE_TEXT)
        return
    room = pct_right - max(pct_w, _px(40)) - _px(10) - name_x
    runs, size = _fit_game(_opponent(battle, _game_fonts(14.5)), 14.5, 11, room)
    _game_text(draw, name_x, cy, runs, size)


# -------------------------------------------------------------- below Legend I: the grid view


def ranked_week_rows(attacks: int, defenses: int, cap: int | None) -> int:
    """Grid rows: the weekly cap's (30 -> 5, 24 -> 4), or the battles' without a cap; more when
    there are more battles than the cap; at least 1, at most MAX_WEEK_ROWS."""
    most = max(cap or 0, attacks, defenses)
    return max(1, min(MAX_WEEK_ROWS, math.ceil(most / GRID_PER_SIDE)))


def grid_tile_box(side: int, index: int) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) at 1x of a side's ``index``-th tile (0 attacks, 1 defenses): six per row,
    attacks on the left half and defenses on the right, filled left to right, then top to bottom."""
    row, col = divmod(index, GRID_PER_SIDE)
    x0 = GRID_X[side] + col * GRID_PITCH_X
    y0 = GRID_TOP + row * GRID_PITCH_Y
    return x0, y0, x0 + GRID_TILE_W, y0 + GRID_TILE_H


def ranked_week_height(rows: int) -> int:
    return round(grid_tile_box(0, (rows - 1) * GRID_PER_SIDE)[3] + 8 + GW_EDGE)


def render_ranked_week(
    *,
    player_name: str,
    player_tag: str | None = None,
    trophies: int | None,
    cap: int | None,
    attacks: Sequence[ArmyBattle],
    defenses: Sequence[ArmyBattle],
    trophy_icon: bytes | None = None,
    rank: int | None = None,
    flag: bytes | None = None,
    tracked: bool = True,
    when: str | None = None,
) -> bytes:
    """PNG of a weekly ranked tournament as the game's battle log grid view.

    ``player_tag`` stands in for a name that shows nothing.
    ``trophies``: the player's tournament trophies (the "Total"); ``cap``: the weekly attack cap
    (None when unknown); ``attacks``/``defenses``: the week's battles, chronological;
    ``trophy_icon``: image bytes for the trophy; ``rank``: when known; ``flag``: the player's
    country flag (image bytes), top left; ``tracked``: False when nobody recorded the week; ``when``:
    which week it was, for one that's over ("Week of Dec 14 – Dec 21")."""
    with _RENDER_LOCK:
        battles = list(attacks), list(defenses)
        name = _name_or_tag(player_name, player_tag or "?", _game_fonts(18))
        image = _render_week(name, trophies, cap, *battles, trophy_icon, rank, flag, tracked, when)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _render_week(
    player_name: str,
    trophies: int | None,
    cap: int | None,
    attacks: list[ArmyBattle],
    defenses: list[ArmyBattle],
    trophy_icon: bytes | None,
    rank: int | None,
    flag: bytes | None = None,
    tracked: bool = True,
    when: str | None = None,
) -> Image.Image:
    rows = ranked_week_rows(len(attacks), len(defenses), cap)
    height = ranked_week_height(rows)
    canvas = Image.new("RGB", (_px(WIDTH), _px(height)), GW_FRAME)
    draw = _Pen(canvas)
    trophy = _TrophyIcon(trophy_icon)
    _window(canvas, draw, height)
    if flag:
        _draw_flag(canvas, draw, flag)
    offense = sum(b.trophies for b in attacks) if tracked else None
    defense = sum(b.trophies for b in defenses) if tracked else None
    _week_band(canvas, draw, trophy, player_name, rank, trophies, offense, defense, when)
    slots = rows * GRID_PER_SIDE
    for side, (kind, battles) in enumerate((("attack", attacks), ("defense", defenses))):
        shown = battles[-slots:]
        for i in range(slots):
            _grid_tile(
                canvas, draw, trophy, grid_tile_box(side, i), kind, shown[i] if i < len(shown) else None
            )
    return canvas


def _week_band(
    canvas,
    draw,
    trophy: _TrophyIcon,
    name: str,
    rank: int | None,
    total: int | None,
    offense: int | None,
    defense: int | None,
    when: str | None = None,
) -> None:
    """The grid view's banner: ``#rank`` and the name on the left, ``Total: 975`` and a big trophy
    in the middle, the view toggle (grid highlighted) on the right (before it ``when`` a past week was),
    then the attack and defense totals."""
    y0 = WEEK_BAND_Y
    _band(canvas, draw, y0)
    _toggle(canvas, draw, (881.0, y0 + 9, 975.0, y0 + 55), grid=True)
    cy = _px(y0 + 33)

    value = str(total) if total is not None else "—"
    size = 22
    label_w = _runs_width(_runs("Total:", _game_fonts(size)))
    value_w = _runs_width(_runs(value, _game_fonts(size)))
    big = 38
    width = label_w + _px(8) + value_w + _px(6 + big)
    x = _px(474) - width / 2
    _game_text(draw, x, cy, "Total:", size)
    _game_text(draw, x + label_w + _px(8), cy, value, size, PALE_YELLOW)
    trophy.draw(canvas, draw, x + width - _px(big / 2), cy, big)

    lx = _px(DAY_BAND[0] + 13)
    if rank:
        lx += _game_text(draw, lx, cy, f"#{rank}", 22) + _px(7)
    room = x - _px(24) - lx
    runs, name_size = _fit_game(name, 18, 12, room)
    _game_text(draw, lx, cy, runs, name_size)
    if when:
        _game_text(draw, _px(866), cy, when.replace("\xa0", " "), 18, PALE_YELLOW, anchor="r")
    _band_totals(canvas, draw, trophy, y0, offense, defense, gains=True)


def _grid_tile(canvas, draw, trophy: _TrophyIcon, box, kind: str, battle: ArmyBattle | None) -> None:
    style = "empty" if battle is None else slot_style(battle, kind)
    _paste_bar(canvas, box, style, tile=True)
    if battle is None:
        return
    x0, y0, x1, y1 = box
    cx = (x0 + x1) / 2
    top_cy = _px(y0 + 16)
    text = f"{battle.trophies:+d}" if battle.trophies else "0"
    size, icon = 16, 23
    text_w = _runs_width(_runs(text, _game_fonts(size)))
    width = text_w + _px(3 + icon)
    left = _px(cx + 4) - width / 2
    _game_text(draw, left, top_cy, text, size)
    trophy.draw(canvas, draw, left + width - _px(icon / 2), top_cy, icon)
    if battle.stars is None:  # inferred from a trophy change, or auto-filled: no stars to show
        return
    for i in range(3):
        _game_star(canvas, draw, _px(cx + (i - 1) * 21.5), _px(y0 + 38.5), _px(11), i < battle.stars)


# ------------------------------------------------------------------ legend season card


@dataclass(frozen=True)
class StarCounts:
    """Battles that ended with 0, 1, 2 and 3 stars (``counts[n]``); ``missing``: battles without
    star data (inferred from trophy changes)."""

    counts: tuple[int, int, int, int] = (0, 0, 0, 0)
    missing: int = 0

    @property
    def total(self) -> int:
        return sum(self.counts)

    def share(self, stars: int) -> float:
        return self.counts[stars] / self.total if self.total else 0.0

    @property
    def triple_rate(self) -> float | None:
        return self.share(3) if self.total else None


def star_counts(stars: Iterable[int | None]) -> StarCounts:
    counts = [0, 0, 0, 0]
    missing = 0
    for s in stars:
        if s is None:
            missing += 1
        else:
            counts[max(0, min(3, s))] += 1
    return StarCounts((counts[0], counts[1], counts[2], counts[3]), missing)


@dataclass(frozen=True)
class SeasonPoint:
    """One legend day of the season: end-of-day trophies (today: trophies now; None when nobody
    knows them), the day's net (None without battles), trophies won and lost (``defense`` is
    signed), battles fought, the global rank at the end of the day (None when unknown), whether the
    day was a weekly tournament's (below Legend League I), where defenses earn trophies, whether
    it was ``tracked``: if not, nobody knows its battles, whether only ``partial``: it had more,
    whether it's a Monday that the weekly ``reset`` began at 5000, and whether its trophies are ``estimated``:
    the last count of a day whose end nobody knows (``~626``)."""

    day: date
    end: int | None = None
    net: int | None = None
    offense: int = 0
    defense: int = 0
    attacks: int = 0
    defenses: int = 0
    rank: int | None = None
    weekly: bool = False
    tracked: bool = True
    partial: bool = False
    reset: bool = False
    estimated: bool = False

    @property
    def end_text(self) -> str:
        return _approx(self.end, self.estimated, ",")

    @property
    def defense_text(self) -> str:
        """``−120`` or ``+45``; without any, ``−0`` in Legend League I and ``+0`` below it."""
        return _signed(self.defense) if self.defense else "+0" if self.weekly else "−0"


DETAIL_HEROES = 4  # the most used, on every detailed card
OFTEN_USED = 0.1  # of the attacks: another hero with that many is on it too


@dataclass(frozen=True)
class SeasonDetails:
    """The extra panels of the detailed season card (/legends logs details). ``attacks``: attacks
    with a recorded army, which the hero and army shares are of; ``icons``: unit name -> image
    bytes."""

    attacks: int = 0
    heroes: tuple[HeroUsage, ...] = ()
    army: ArmyUsage | None = None
    icons: Mapping[str, bytes] = field(default_factory=dict)
    levels: Mapping[str, int] | None = None  # unit name -> level: badges on the heroes' tiles

    def level(self, unit: Unit) -> int | None:
        return self.levels.get(unit.name) if self.levels and unit.name else None

    @property
    def shown_heroes(self) -> tuple[HeroUsage, ...]:
        """The heroes on the card, most used first: whoever switches between two armies has up to six."""
        often = sum(h.uses >= OFTEN_USED * self.attacks for h in self.heroes)
        return self.heroes[: max(DETAIL_HEROES, often)]

    def icon_names(self) -> set[str]:
        """Units drawn on the card, for fetching their icons."""
        names: set[str] = set()
        for h in self.shown_heroes:
            names |= {u.name for u in (h.hero, *h.equipment, *([h.pet] if h.pet else [])) if u.name}
        if self.army is not None:
            names |= self.army.army.names()
        return names


@dataclass(frozen=True)
class SeasonCard:
    """What the season card shows. ``days``: every legend day of the season window, in order;
    ``today``: the index of today in ``days`` while the season runs, None once it's over;
    ``trophies``: now (or final); ``trophies_day``: the day they're from when they couldn't be read
    today, which is then left out; ``trophies_estimated``: the last count, which isn't the game's own
    final (``~5,303``) and isn't called that; ``rank``: the global rank, live when ``rank_day`` is None, else
    at the end of that day; ``cap``: battles a day (None for tiers without a daily cap). The
    per-day averages are over the days with battles of that kind (``attack_days``,
    ``defense_days``; ``net_days`` with either). ``auto_defenses``: how many of ``defenses`` the
    game filled in, which have no stars."""

    player_name: str
    player_tag: str
    season: str
    days: tuple[SeasonPoint, ...]
    today: int | None = None
    trophies: int | None = None
    trophies_day: date | None = None
    trophies_estimated: bool = False
    league: str | None = None
    rank: int | None = None
    rank_day: date | None = None
    cap: int | None = 8
    offense_per_day: float | None = None
    defense_per_day: float | None = None
    net_per_day: float | None = None
    attack_days: int = 0
    defense_days: int = 0
    net_days: int = 0
    attacks: int = 0
    defenses: int = 0
    attack_stars: StarCounts = StarCounts()
    defense_stars: StarCounts = StarCounts()
    auto_defenses: int = 0
    clan_name: str | None = None  # the player's clan, over their name with its badge
    clan_tag: str | None = None  # for a name that shows nothing
    clan_badge: bytes | None = None
    icons: Mapping[str, bytes] = field(default_factory=dict)  # the game's pictures, by emoji name
    details: SeasonDetails | None = None  # the extra panels under the star breakdowns

    @property
    def shown(self) -> tuple[SeasonPoint, ...]:
        """The days the chart and the day strip show: the season so far (all of it once over)."""
        if self.today is None:
            return self.days
        return self.days[: self.today + (self.trophies_day is None)]

    @property
    def peak(self) -> int | None:
        return max((p.end for p in self.shown if p.end is not None), default=None)

    def icon_names(self) -> set[str]:
        """The game's pictures on the card, for fetching them. A missing trophy or star is drawn, and a
        league nobody knows has no badge."""
        names = {TROPHY_ICON, STAR_ICON, "ui_sword", "ui_shield"}
        return names | {league_key(self.league)} if self.league else names


# Star breakdown ramps, 0★ to 3★: one hue each, lighter = more stars (validated as ordinal ramps
# on the panel surface: monotone lightness, visible steps, the darkest step still clears 2:1).
OFFENSE_RAMP: tuple[RGB, ...] = ((107, 86, 52), (156, 122, 63), (211, 155, 70), (246, 207, 126))
DEFENSE_RAMP: tuple[RGB, ...] = ((127, 58, 66), (168, 58, 61), (214, 74, 60), (242, 130, 108))
GRID: RGB = (38, 38, 48)  # one step off the panel surface
PANEL_SURFACE: RGB = (26, 26, 34)

# The season card, top to bottom (1x): the header (the player; the season; trophies and global
# rank) over a hairline, four stat tiles, the season so far as a trophy line with the day strip
# under it, and the offense and defense breakdowns side by side. The detailed card adds heroes and
# the most-used army under those.
SEASON_CENTER_X = 500  # left edge of the header's middle block (the season)
HEAD_RULE_Y = 150
STATS_Y = 164
STATS_H = 94
STAT_GAP = 12
TODAY_TILE_W = 270  # the last tile is wider: today's attacks and defenses sit beside its net
TRAJ_Y = STATS_Y + STATS_H + 14
TRAJ_HEAD = 92  # panel top to the plot
PLOT_L = PAD + 70  # y-axis labels sit in the gutter left of this
PLOT_R = WIDTH - PAD - 26
LABEL_R = PLOT_R + 18  # a point's label may stand in the panel's margin beside the chart
PLOT_TOP = TRAJ_Y + TRAJ_HEAD
PLOT_H = 236
LABEL_MIN_GAP = 64  # labelled points closer than this (dense chart) drop the less important label
LABEL_GAP = 3  # between the labels of two days that stand side by side
# Where a point's trophies and its global rank stand, from the middle of its dot: over and under it, both
# under it, or both over it.
LABEL_SPOTS = ((-21, 21), (21, 42), (-42, -21))
STRIP_GAP = 26  # plot bottom to the day strip
WEEK = 7  # days in a row of the strip: a season is whole weeks from a Monday
STRIP_L, STRIP_R = PAD + 12, WIDTH - PAD - 12
STRIP_ROW_H = 98
STRIP_END_H = 22  # the line with a day's final trophies and global rank
STRIP_ROW_GAP = 14
TRAJ_FOOT = 16
STARS_H = 252
SECTION_GAP = 14


def strip_rows(days: int) -> int:
    return max(1, math.ceil(days / WEEK))


def strip_row_height(card: SeasonCard) -> int:
    return STRIP_ROW_H + (STRIP_END_H if _ends_in_strip(card) else 0)


def trajectory_height(card: SeasonCard) -> int:
    rows = strip_rows(len(card.shown))
    strip = rows * strip_row_height(card) + (rows - 1) * STRIP_ROW_GAP
    return TRAJ_HEAD + PLOT_H + STRIP_GAP + strip + TRAJ_FOOT


def stars_top(card: SeasonCard) -> int:
    return TRAJ_Y + trajectory_height(card) + SECTION_GAP


def render_legend_season(card: SeasonCard) -> bytes:
    """PNG of a player's legend season: the player, the season and their trophies and global
    rank; average offense, defense and net a day and today so far; the trophy line over the
    season so far with each day's results under it; and the star breakdowns."""
    with _RENDER_LOCK:
        image = _render_season(card)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _render_season(card: SeasonCard) -> Image.Image:
    height = season_height(card)
    canvas = Image.new("RGB", (_px(WIDTH), _px(height)), BG)
    draw = _Pen(canvas)
    images = _IconImages(card.icons)
    _backdrop(canvas)
    _season_header(canvas, draw, card, images)
    _season_stats(canvas, draw, card)
    _season_trajectory(canvas, draw, card, images)
    top = stars_top(card)
    half = (WIDTH - 2 * PAD - 12) / 2
    _stars_panel(
        canvas,
        draw,
        (PAD, PAD + half, top),
        "OFFENSE",
        _count(card.attacks, "attack"),
        "triples",
        card.attack_stars,
        OFFENSE_RAMP,
        images,
    )
    _stars_panel(
        canvas,
        draw,
        (WIDTH - PAD - half, WIDTH - PAD, top),
        "DEFENSE",
        _count(card.defenses, "defense"),
        "triples against",
        card.defense_stars,
        DEFENSE_RAMP,
        images,
        card.auto_defenses,
    )
    if card.details is not None:
        _season_details(canvas, draw, card.details, top + STARS_H + DETAILS_GAP, over=card.today is None)
    return canvas


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _sign_color(n: float) -> RGB:
    return GAIN_TEXT if n > 0 else LOSS_TEXT if n < 0 else TEXT


def _gradient_runs(canvas: Image.Image, x: int, baseline: int, runs: Sequence[Run]) -> None:
    """Runs filled with the cream to gold title gradient; emojis keep their own colours."""
    boxes = []
    cx = 0.0
    for s, font in runs:
        if isinstance(font, _EmojiFont):
            font.draw(canvas, x + cx, baseline, s)
        else:
            x0, y0, x1, y1 = font.getbbox(s, anchor="ls")
            boxes.append((cx + x0, y0, cx + x1, y1))
        cx += font.getlength(s)
    if not boxes:
        return
    left = min(0, min(b[0] for b in boxes))
    top = min(b[1] for b in boxes)
    right = max(cx, max(b[2] for b in boxes))
    bottom = max(b[3] for b in boxes)
    mask = Image.new("L", (math.ceil(right - left) + 2, math.ceil(bottom - top) + 2), 0)
    _draw_runs(ImageDraw.Draw(mask), -left, -top, runs, 255, emojis=False)
    gradient = _gradient(mask.size, TITLE_GRADIENT, vertical=True)
    canvas.paste(gradient, (round(x + left), round(baseline + top)), mask)


# ------------------------------------------------------------------ header


def _season_header(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, card: SeasonCard, images: _IconImages
) -> None:
    """Left, the player: their clan over their name, then tag and league (the tag only once). Middle,
    the season. Right, trophies (now, or final) and the global rank."""
    _draw_logo(canvas, draw)
    right = _season_trophies(canvas, draw, card, images)
    middle = _px(SEASON_CENTER_X)
    _season_block(draw, card, middle, right - _px(14))

    x = _px(PAD + LOGO_SIZE + 22)
    max_w = middle - _px(24) - x
    _season_clan(canvas, draw, card, x, max_w)
    name = _name_or_tag(card.player_name, card.player_tag, (_cinzel(34), *_fallback_fonts(34)))
    runs: list[Run] = []
    for size in range(34, 21, -1):
        runs = _runs(name, (_cinzel(size), *_fallback_fonts(size)))
        if _runs_width(runs) <= max_w:
            break
    else:
        runs = fit_runs(name, (_cinzel(22), *_fallback_fonts(22)), max_w)
    _gradient_runs(canvas, x, _px(HEADER_TOP + 58), runs)

    font = _inter(16, 500)
    base, sx = _px(HEADER_TOP + 86), x
    if name != card.player_tag:
        draw.text((x, base), card.player_tag, font=font, fill=MUTED, anchor="ls")
        sx += font.getlength(card.player_tag) + _px(10)
    if card.league and sx > x:
        draw.text((sx, base), "|", font=font, fill=DIM, anchor="ls")
        sx += font.getlength("|") + _px(10)
    if card.league:
        badge = images.get(league_key(card.league), _px(26))
        if badge is not None:
            canvas.paste(badge, (round(sx), base - _px(6) - badge.height // 2), badge)
            sx += badge.width + _px(6)
        league = fit_runs(card.league, _text_fonts(16, 600), middle - _px(16) - sx)
        _draw_runs(draw, sx, base, league, TEXT)
    rule = _px(HEAD_RULE_Y)
    draw.line((_px(PAD), rule, _px(WIDTH - PAD), rule), fill=BORDER, width=_px(1))


def _season_clan(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, card: SeasonCard, x: int, max_w: int
) -> None:
    """Over the player's name: their clan's badge and name in gold (just "LEGEND LOGS" without a
    clan)."""
    base, fonts = _px(HEADER_TOP + 18), _text_fonts(15, 700)
    name = _name_or_tag(card.clan_name, card.clan_tag or "", fonts)
    if not name:
        _tracked(draw, x, base, "LEGEND LOGS", _inter(13, 600), GOLD, _px(1.9), "left")
        return
    badge = _contained_image(card.clan_badge, _px(24))
    if badge is not None:
        canvas.paste(badge, (x, base - _px(5) - badge.height // 2), badge)
        x += badge.width + _px(8)
        max_w -= badge.width + _px(8)
    _draw_runs(draw, x, base, fit_runs(name, fonts, max_w), GOLD)


def _season_block(draw: ImageDraw.ImageDraw, card: SeasonCard, x: int, right: int) -> None:
    """The header's middle: which season, and how far into it (or that it's over)."""
    _tracked(draw, x, _px(HEADER_TOP + 18), "SEASON REPORT", _inter(12, 700), DIM, _px(1.6), "left")
    _draw_runs(draw, x, _px(HEADER_TOP + 54), fit_runs(card.season, _text_fonts(22, 700), right - x), TEXT)
    font = _inter(14, 500)
    base = _px(HEADER_TOP + 84)
    total = len(card.days)
    if card.today is not None:
        r, cy = _px(4), base - _px(5)
        draw.ellipse((x, cy - r, x + 2 * r, cy + r), fill=GAIN_TEXT)
        x += 2 * r + _px(8)
        parts = [("Active season", TEXT), ("  ·  ", DIM), (f"Day {card.today + 1} of {total}", MUTED)]
    else:
        over = "Season over" if card.trophies_estimated else "Final"
        parts = [(over, TEXT), ("  ·  ", DIM), (f"{total} days", MUTED)]
    for text, fill in parts:
        draw.text((x, base), text, font=font, fill=fill, anchor="ls")
        x += font.getlength(text)


def _season_trophies(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, card: SeasonCard, images: _IconImages
) -> int:
    """Top right: trophies now (or final) in the gold gradient with a cup, and the global rank
    under them. Returns the trophies' left edge (drawing scale): the season's name is on their
    row, not on the rank's."""
    right = _px(WIDTH - PAD)
    label = "CURRENT TROPHIES" if card.today is not None else "FINAL TROPHIES"
    if card.trophies_estimated:
        label = "LAST COUNT"
    if (day := card.trophies_day) is not None:
        label = f"TROPHIES ON {day:%b} {day.day}".upper()
    label_font = _inter(12, 700)
    _tracked(draw, right, _px(HEADER_TOP + 18), label, label_font, DIM, _px(1.6), "right")
    left = right - sum(label_font.getlength(c) for c in label) - _px(1.6) * (len(label) - 1)

    value = _approx(card.trophies, card.trophies_estimated, ",") if card.trophies is not None else "—"
    big = _inter(46, 700)
    base = _px(HEADER_TOP + 62)
    vx = right - big.getlength(value)
    _gradient_runs(canvas, round(vx), base, [(value, big)])
    cup = _px(34)
    cx = vx - _px(10) - 0.54 * cup
    if not images.paste(canvas, TROPHY_ICON, cx, base - _px(16.5), 34):
        _trophy(draw, cx, base - _px(13), cup, GOLD)
    left = min(left, cx - 0.54 * cup)

    if card.rank is not None:
        font, bold = _inter(14, 500), _inter(14, 700)
        parts = [(f"#{card.rank:,}", bold, TEXT), (" global", font, MUTED)]
        if card.rank_day is not None:  # not live: the latest end-of-day rank
            parts.append((f" · end of {card.rank_day:%b} {card.rank_day.day}", font, DIM))
        width = sum(f.getlength(t) for t, f, _ in parts)
        sx = right - width
        for text, f, fill in parts:
            draw.text((sx, _px(HEADER_TOP + 88)), text, font=f, fill=fill, anchor="ls")
            sx += f.getlength(text)
    return round(left)


# ------------------------------------------------------------------ stat tiles


def _fmt_avg(value: float | None) -> str:
    if value is None:
        return "—"
    return _signed(round(value))


def _season_stats(canvas: Image.Image, draw: ImageDraw.ImageDraw, card: SeasonCard) -> None:
    """Average offense, defense and net a day (each over the days with battles of that kind),
    and today so far (the last day, once the season is over; no tile when today couldn't be read)."""
    y0, y1 = STATS_Y, STATS_Y + STATS_H
    today_w = 0 if card.trophies_day is not None else STAT_GAP + TODAY_TILE_W
    w = (WIDTH - 2 * PAD - 2 * STAT_GAP - today_w) / 3
    for i in range(4 if today_w else 3):
        x0 = PAD + i * (w + STAT_GAP)
        x1 = x0 + (w if i < 3 else TODAY_TILE_W)
        box = (_px(x0), _px(y0), _px(x1), _px(y1))
        _panel(canvas, box, _px(RADIUS), _row_fill(box[2] - box[0], box[3] - box[1]), BORDER, _px(1))
    tiles = (
        ("AVG. DAILY OFFENSE", card.offense_per_day, card.attack_days),
        ("AVG. DAILY DEFENSE", card.defense_per_day, card.defense_days),
        ("AVG. DAILY NET", card.net_per_day, card.net_days),
    )
    big = _inter(32, 700)
    for i, (label, value, days) in enumerate(tiles):
        x = _px(PAD + i * (w + STAT_GAP) + 18)
        _tracked(draw, x, _px(y0 + 30), label, _inter(11, 700), MUTED, _px(1.3), "left")
        text = _fmt_avg(value)
        fill = DIM if value is None else _sign_color(round(value))
        draw.text((x, _px(y0 + 74)), text, font=big, fill=fill, anchor="ls")
        sub = _count(days, "active day")
        draw.text(
            (x + big.getlength(text) + _px(9), _px(y0 + 74)),
            sub,
            font=_inter(12, 500),
            fill=MUTED,
            anchor="ls",
        )
    if today_w:
        _today_tile(draw, card, PAD + 3 * (w + STAT_GAP))


def _today_tile(draw: ImageDraw.ImageDraw, card: SeasonCard, x0: float) -> None:
    point = card.shown[-1] if card.shown else None
    x = _px(x0 + 18)
    if card.today is not None:
        r, cy = _px(3.5), _px(STATS_Y + 26)
        draw.ellipse((x, cy - r, x + 2 * r, cy + r), fill=GAIN_TEXT)
        label, lx = "TODAY SO FAR", x + 2 * r + _px(8)
    else:
        label, lx = "LAST DAY", x
    _tracked(draw, lx, _px(STATS_Y + 30), label, _inter(11, 700), MUTED, _px(1.3), "left")
    offense, defense = (point.offense, point.defense) if point else (0, 0)
    big = _inter(34, 700)
    if point is not None and not point.tracked:
        draw.text((x, _px(STATS_Y + 74)), "—", font=big, fill=DIM, anchor="ls")
        return
    net = _signed(offense + defense) + "*" * (point is not None and point.partial)
    draw.text((x, _px(STATS_Y + 74)), net, font=big, fill=_sign_color(offense + defense), anchor="ls")

    right = _px(x0 + TODAY_TILE_W - 18)
    lx = x + big.getlength(net) + _px(18)
    bold, font = _inter(13, 700), _inter(13, 500)
    lines = (
        (point.attacks if point else 0, "attacks", offense, _signed(offense) if offense else "+0"),
        (point.defenses if point else 0, "defenses", defense, point.defense_text if point else "−0"),
    )
    for k, (n, noun, trophies, text) in enumerate(lines):
        base = _px(STATS_Y + 56 + k * 22)
        count = f"{n}/{card.cap}" if card.cap is not None else str(n)
        if count == "1":
            noun = noun.removesuffix("s")
        draw.text((lx, base), count, font=bold, fill=TEXT, anchor="ls")
        draw.text((lx + bold.getlength(count) + _px(5), base), noun, font=font, fill=MUTED, anchor="ls")
        draw.text((right, base), text, font=bold, fill=_sign_color(trophies), anchor="rs")


# ------------------------------------------------------------------ the season so far


def _nice_ticks(lo: float, hi: float, target: int = 4) -> list[int]:
    """Round tick values covering lo..hi, about ``target`` intervals."""
    if hi - lo < 40:
        mid = (lo + hi) / 2
        lo, hi = mid - 20, mid + 20
    span = hi - lo
    step = 5000
    for candidate in (5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000):
        if span / candidate <= target:
            step = candidate
            break
    start = math.floor(lo / step) * step
    end = math.ceil(hi / step) * step
    return list(range(int(start), int(end) + 1, step))


def _chart_ticks(trophies: Sequence[int]) -> list[int]:
    """The trophies at the chart's lines, with room for the labels above and below the points."""
    pad = (max(trophies) - min(trophies)) * 0.35 + 10
    return [t for t in _nice_ticks(min(trophies) - pad, max(trophies) + pad) if t >= 0]


def _smooth(points: Sequence[tuple[float, float]], steps: int = 12) -> list[tuple[float, float]]:
    """A curve through ``points`` (x increasing) that never overshoots between them (monotone
    cubic interpolation), sampled ``steps`` times a segment."""
    if len(points) < 3:
        return list(points)
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    k = len(points)
    d = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(k - 1)]
    m = [d[0], *(0.0 if d[i - 1] * d[i] <= 0 else (d[i - 1] + d[i]) / 2 for i in range(1, k - 1)), d[-1]]
    for i in range(k - 1):
        if d[i] == 0:
            m[i] = m[i + 1] = 0.0
            continue
        a, b = m[i] / d[i], m[i + 1] / d[i]
        if a * a + b * b > 9:
            t = 3 / math.sqrt(a * a + b * b)
            m[i], m[i + 1] = t * a * d[i], t * b * d[i]
    out = []
    for i in range(k - 1):
        h = xs[i + 1] - xs[i]
        for j in range(steps):
            t = j / steps
            t2, t3 = t * t, t * t * t
            y = (
                (2 * t3 - 3 * t2 + 1) * ys[i]
                + (t3 - 2 * t2 + t) * h * m[i]
                + (-2 * t3 + 3 * t2) * ys[i + 1]
                + (t3 - t2) * h * m[i + 1]
            )
            out.append((xs[i] + t * h, y))
    out.append(points[-1])
    return out


def _season_trajectory(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, card: SeasonCard, images: _IconImages
) -> None:
    """Trophies at the end of each day of the season so far (today: now), a smooth line broken
    where a day's aren't known, each point labelled with its trophies and global rank (on a long
    season, only the key points), and the day strip under it."""
    top = TRAJ_Y
    _card_panel(canvas, top, trajectory_height(card))
    _panel_title(draw, top, "SEASON TRAJECTORY")
    sub = "Trophies at the end of each day"
    if any(p.rank is not None for _, p in _chart_points(card)):
        sub += " · global rank"
    if any(p.reset for p in card.shown):
        sub += " · ↺ beginning of day trophies reset to 5000"
    if any(p.partial for p in card.shown):
        sub += " · * only part of this day was recorded"
    draw.text((_px(PAD + 22), _px(top + 54)), sub, font=_inter(13, 500), fill=MUTED, anchor="ls")
    if (peak := card.peak) is not None:
        right = _px(WIDTH - PAD - 22)
        value = f"{peak:,}"
        big = _inter(20, 700)
        draw.text((right, _px(top + 31)), value, font=big, fill=GOLD_LIGHT, anchor="rs")
        label_x = right - big.getlength(value) - _px(8)
        draw.text((label_x, _px(top + 30)), "season peak", font=_inter(13, 500), fill=MUTED, anchor="rs")

    shown = card.shown
    x_at = _chart_x(len(shown))
    bottom = PLOT_TOP + PLOT_H
    values = [p.end for p in shown if p.end is not None]
    if values:
        ticks = _chart_ticks(values)
        lo, hi = ticks[0], ticks[-1]
    else:
        ticks, lo, hi = [], 0, 1

    def y_at(v: float) -> float:
        return bottom - (v - lo) / (hi - lo) * PLOT_H

    tick_font = _inter(12, 500)
    for t in ticks:
        y = _px(y_at(t))
        draw.line((_px(PLOT_L), y, _px(PLOT_R), y), fill=GRID, width=_px(1))
        draw.text(
            (_px(PLOT_L - 12), _baseline(tick_font, y)), f"{t:,}", font=tick_font, fill=MUTED, anchor="rs"
        )
    guide_end = bottom + (STRIP_GAP - 6 if strip_rows(len(shown)) == 1 else 0)
    for i in range(len(shown)):  # a faint dotted guide down each day (to its strip cell when aligned)
        x = _px(x_at(i))
        for y in range(PLOT_TOP, round(guide_end), 7):
            draw.line((x, _px(y), x, _px(y + 3)), fill=(*GRID, 255), width=_px(1))

    runs: list[list[tuple[float, float]]] = [[]]
    for i, p in enumerate(shown):
        if p.end is None:
            if runs[-1]:
                runs.append([])
            continue
        runs[-1].append((x_at(i), y_at(p.end)))
    curves = [_smooth([(_px(x), _px(y)) for x, y in r]) for r in runs if r]
    taken = Image.new("1", (canvas.width, _px(bottom + STRIP_GAP)))  # where no label should be: line and dots
    if curves:
        _season_area(canvas, curves)
        for c in curves:
            if len(c) > 1:
                draw.line(c, fill=GOLD, width=_px(2), joint="curve")
                ImageDraw.Draw(taken).line(c, fill=1, width=_px(2))

    tracked = _chart_points(card)
    last = tracked[-1][0] if tracked else None
    for i, p in tracked:
        cx, cy = _px(x_at(i)), _px(y_at(p.end))
        big = i == last
        r, ring = _px(5 if big else 4), _px(2)
        if big:
            halo = r + _px(6)
            draw.ellipse((cx - halo, cy - halo, cx + halo, cy + halo), fill=(*GOLD, 40))
        draw.ellipse((cx - r - ring, cy - r - ring, cx + r + ring, cy + r + ring), fill=PANEL_SURFACE)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=GOLD_LIGHT if big else GOLD)
        taken.paste(1, (cx - r, cy - r, cx + r, cy + r))
    points = [(x_at(i), y_at(p.end), p) for i, p in sorted(_labelled(tracked, x_at), key=itemgetter(0))]
    for (_, _, p), boxes in zip(points, _label_boxes(points, taken), strict=True):
        _trophy_label(canvas, draw, boxes[0], p.end_text, images)
        if p.rank is not None:
            _rank_label(draw, boxes[1], p.rank)
    if not tracked:
        f = _inter(16, 500)
        mid = _baseline(f, _px(PLOT_TOP + PLOT_H / 2))
        text = "No legend days recorded" + " yet" * (card.today is not None)
        draw.text((_px((PLOT_L + PLOT_R) / 2), mid), text, font=f, fill=MUTED, anchor="ms")
    _day_strip(canvas, draw, card, x_at, images)


def _chart_x(days: int) -> Callable[[int], float]:
    """Where on the chart a day is, by its index: ``days`` share the width."""
    col = (PLOT_R - PLOT_L) / max(1, days)
    return lambda i: PLOT_L + (i + 0.5) * col


def _chart_points(card: SeasonCard) -> list[tuple[int, SeasonPoint]]:
    """The days whose trophies are known, each with its index."""
    return [(i, p) for i, p in enumerate(card.shown) if p.end is not None]


def _ends_in_strip(card: SeasonCard) -> bool:
    """Whether the day strip has each day's final trophies and global rank: once the chart has no room to
    label them all."""
    points = _chart_points(card)
    return len(_labelled(points, _chart_x(len(card.shown)))) < len(points)


def _labelled(tracked: Sequence[tuple[int, SeasonPoint]], x_at) -> list[tuple[int, SeasonPoint]]:
    """The points that get labels, most important first: all of them while the days are far enough
    apart; on a long season the latest, the peak, the low and the first, then wherever the
    line turned or stopped, biggest move first. Any too close to one already kept is skipped, but not
    the peak. A peak or low held for days is labelled on the first of them that fits."""
    if not tracked:
        return []
    if x_at(1) - x_at(0) >= LABEL_MIN_GAP:
        return list(tracked)
    ends = [p.end for _, p in tracked]
    peaks = [t for t in tracked if t[1].end == max(ends)]
    lows = [t for t in tracked if t[1].end == min(ends)]
    kept: list[tuple[int, SeasonPoint]] = []

    def place(point: tuple[int, SeasonPoint]) -> float:
        i, p = point
        return _label_x(x_at(i), _trophy_label_width(p.end_text))

    for same in ([tracked[-1]], peaks, lows, [tracked[0]], *([t] for t in _turning_points(tracked))):
        fit = [t for t in same if all(abs(place(t) - place(k)) >= LABEL_MIN_GAP for k in kept)]
        if same is peaks and tracked[-1] not in peaks:
            fit += peaks[:1]  # it has its number even right before the latest day
        kept += fit[:1]
    return kept


def _turning_points(tracked: Sequence[tuple[int, SeasonPoint]]) -> list[tuple[int, SeasonPoint]]:
    """The points where the trophies stopped going the way they went: a rise or drop that ended,
    turned or went flat. Biggest move since the turn before first."""
    turns = []
    since = tracked[0][1].end
    for (_, before), (i, p), (_, after) in zip(tracked, tracked[1:], tracked[2:], strict=False):
        move = p.end - before.end
        if move and move * (after.end - p.end) <= 0:
            turns.append((abs(p.end - since), (i, p)))
            since = p.end
    return [t for _, t in sorted(turns, key=lambda turn: -turn[0])]


def _label_boxes(points: Sequence[tuple[float, float, SeasonPoint]], taken: Image.Image) -> list[list[Box]]:
    """The boxes of the labels of ``points`` (from left to right, each with the middle of its dot): the
    trophies and, when it's known, the global rank. They stand over and under the dot, or both on its free
    side where one of them would cover something on ``taken`` or touch a neighbour's label. Of all ways to
    place them it's the one where that happens least."""
    ways: list[tuple[int, list[list[Box]]]] = [(0, [[]])]  # the best one for each place of the last labels
    for x, y, p in points:
        longer = []
        for trophies, rank in LABEL_SPOTS[: 2 if p.rank is None else 3]:
            boxes = [_label_box(x, y + trophies, _trophy_label_width(p.end_text), 20)]
            if p.rank is not None:
                boxes.append(_label_box(x, y + rank, _rank_label_width(p.rank), 18))
            bad = sum(bool(taken.crop([_px(v) for v in box]).getbbox()) for box in boxes)
            bad += 10 * (boxes[-1][3] > PLOT_TOP + PLOT_H + STRIP_GAP - 10)  # on the dates of the day strip
            before = [(n + 10 * sum(_touch(a, b) for a in way[-1] for b in boxes), way) for n, way in ways]
            n, way = min(before, key=itemgetter(0))
            longer.append((n + bad, [*way, boxes]))
        ways = longer
    return min(ways, key=itemgetter(0))[1][1:]


def _touch(a: Box, b: Box) -> bool:
    """Whether two labels overlap, or stand side by side without a gap that can be seen."""
    return a[0] < b[2] + LABEL_GAP and b[0] < a[2] + LABEL_GAP and a[1] < b[3] and b[1] < a[3]


def _label_box(x: float, y: float, width: float, height: float) -> Box:
    x = _label_x(x, width)
    return x - width / 2, y - height / 2, x + width / 2, y + height / 2


def _label_x(x: float, width: float) -> float:
    """The middle of a label ``width`` wide for a point at ``x``: over it, unless it would leave the panel."""
    return min(max(x, PLOT_L + width / 2), LABEL_R - width / 2)


def _trophy_label_width(text: str) -> float:
    return _inter(12, 700).getlength(text) / SCALE + 6 + 2 + 12 + 4


def _rank_label_width(rank: int) -> float:
    return _inter(11, 600).getlength(f"#{rank:,}") / SCALE + 14


def _trophy_label(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, box: Box, text: str, images: _IconImages
) -> None:
    """A dark pill beside a point: its trophies in gold and a small cup."""
    font = _inter(12, 700)
    x, cy = _px(box[0] + 6), _px((box[1] + box[3]) / 2)
    at = tuple(_px(v) for v in box)
    draw.rounded_rectangle(at, radius=_px(10), fill=(*SURFACE, 240), outline=(*GOLD, 110), width=_px(1))
    draw.text((x, _baseline(font, cy)), text, font=font, fill=GOLD_LIGHT, anchor="ls")
    cup = x + font.getlength(text) + _px(2 + 6)
    if not images.paste(canvas, TROPHY_ICON, cup, cy, 12):
        _trophy(draw, cup, cy + _px(1), _px(11), GOLD)


def _rank_label(draw: ImageDraw.ImageDraw, box: Box, rank: int) -> None:
    """A small chip beside a point with the global rank at the end of that day."""
    font = _inter(11, 600)
    cx, cy = _px((box[0] + box[2]) / 2), _px((box[1] + box[3]) / 2)
    at = tuple(_px(v) for v in box)
    draw.rounded_rectangle(at, radius=_px(5), fill=(*SURFACE, 235), outline=(*BORDER, 255), width=_px(1))
    draw.text((cx, _baseline(font, cy)), f"#{rank:,}", font=font, fill=MUTED, anchor="ms")


def _season_area(canvas: Image.Image, runs: list[list[tuple[float, float]]]) -> None:
    """A soft crimson to gold wash under each run of the line."""
    w = _px(PLOT_R - PLOT_L)
    h = _px(PLOT_H)
    ox, oy = _px(PLOT_L), _px(PLOT_TOP)
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    for r in runs:
        if len(r) < 2:
            continue
        points = [(x - ox, y - oy) for x, y in r]
        md.polygon([*points, (points[-1][0], h), (points[0][0], h)], fill=255)
    fade = Image.new("L", (1, 64))
    fade.putdata([round(56 - 52 * i / 63) for i in range(64)])  # strongest near the top
    alpha = ImageChops.multiply(mask, fade.resize((w, h), Image.Resampling.BILINEAR))
    canvas.paste(_gradient((w, h), BRAND_GRADIENT), (ox, oy), alpha)


def _day_strip(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, card: SeasonCard, x_at, images: _IconImages
) -> None:
    """Each day of the season so far, a week a row: its date, net, trophies won / lost, how many attacks
    and defenses, and its final trophies and global rank unless the chart has them all. The days of the
    first week sit under their points. A day nobody tracked has a dash for its battles, one recorded only
    in part a * after its net, and one that the weekly reset began a ↺ beside its date."""
    shown = card.shown
    top = PLOT_TOP + PLOT_H + STRIP_GAP
    row_h, ends = strip_row_height(card), _ends_in_strip(card)
    one_row = strip_rows(len(shown)) == 1
    w = (PLOT_R - PLOT_L if one_row else STRIP_R - STRIP_L) / WEEK
    icons = [images.get(name, _px(15)) for name in ("ui_sword", "ui_shield")]
    date_font, net_font = _inter(13, 700), _inter(24, 700)
    small, tiny = _inter(15, 500), _inter(14, 600)
    for i, p in enumerate(shown):
        cx = x_at(i) if one_row else STRIP_L + (i % WEEK + 0.5) * w
        ry = top + (i // WEEK) * (row_h + STRIP_ROW_GAP)
        today = i == card.today
        if today:
            box = (_px(cx - w / 2 + 2), _px(ry - 6), _px(cx + w / 2 - 2), _px(ry + row_h + 2))
            draw.rounded_rectangle(box, radius=_px(10), fill=(*GOLD, 18), outline=(*GOLD, 120), width=_px(1))
        chip = (_px(cx - 38), _px(ry), _px(cx + 38), _px(ry + 23))
        outline = (*GOLD, 150) if today else (*BORDER, 255)
        draw.rounded_rectangle(chip, radius=_px(5), fill=(255, 255, 255, 8), outline=outline, width=_px(1))
        label, color = f"{p.day:%b %d}".upper(), GOLD if today else MUTED
        _tracked(
            draw, _px(cx), _baseline(date_font, _px(ry + 11.5)), label, date_font, color, _px(0.8), "center"
        )
        if p.reset:
            draw.text((_px(cx + 43), _px(ry + 18)), "↺", font=_inter(15, 600), fill=MUTED, anchor="ls")
        recorded = p.tracked and (p.end is not None or p.attacks or p.defenses)
        if recorded:
            net, y = p.offense + p.defense, _px(ry + 51)
            text = _signed(net) + "*" * p.partial
            draw.text((_px(cx), y), text, font=net_font, fill=_sign_color(net), anchor="ms")
            both = f"+{p.offense:,}/{p.defense_text}"
            draw.text((_px(cx), _px(ry + 72)), both, font=small, fill=TEXT, anchor="ms")
            _day_counts(canvas, draw, _px(cx), _px(ry + 92), p, icons, tiny)
        else:
            draw.text((_px(cx), _px(ry + 51)), "—", font=net_font, fill=DIM, anchor="ms")
        if ends and p.end is not None:  # right under a dash: further down it's on the next week's date
            _day_end(draw, _px(cx), _px(ry + (113 if recorded else 72)), p)


def _day_counts(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    cx: int,
    base: int,
    p: SeasonPoint,
    icons: Sequence[Image.Image | None],
    font: ImageFont.FreeTypeFont,
) -> None:
    """A day's attacks after a sword and its defenses after a shield (``icons``), or ``8/8`` without them."""
    if not all(icons):
        draw.text((cx, base), f"{p.attacks}/{p.defenses}", font=font, fill=MUTED, anchor="ms")
        return
    parts = [(icon, str(n)) for icon, n in zip(icons, (p.attacks, p.defenses), strict=True)]
    gap, between = _px(4), _px(14)
    x = cx - (sum(icon.width + gap + font.getlength(n) for icon, n in parts) + between) / 2
    for icon, n in parts:
        canvas.paste(icon, (round(x), base - _px(5) - icon.height // 2), icon)
        x += icon.width + gap
        draw.text((x, base), n, font=font, fill=MUTED, anchor="ls")
        x += font.getlength(n) + between


def _day_end(draw: ImageDraw.ImageDraw, cx: int, base: int, p: SeasonPoint) -> None:
    """A day's final trophies in gold, then its global rank when it's known: ``5,180 · #2,203``."""
    parts = [(p.end_text, _inter(15, 700), GOLD_LIGHT)]
    if p.rank is not None:
        parts += [(" · ", _inter(15, 500), DIM), (f"#{p.rank:,}", _inter(15, 600), MUTED)]
    x = cx - sum(font.getlength(text) for text, font, _ in parts) / 2
    for text, font, fill in parts:
        draw.text((x, base), text, font=font, fill=fill, anchor="ls")
        x += font.getlength(text)


# ------------------------------------------------------------------ star breakdowns


def _stars_panel(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    where: tuple[float, float, float],
    title: str,
    count_label: str,
    rate_label: str,
    stars: StarCounts,
    ramp: Sequence[RGB],
    images: _IconImages,
    auto_defenses: int = 0,
) -> None:
    """A star breakdown (``where``: left, right and top): the triple rate big, then a row for
    each star result, 3★ to 0★, with a bar, the count and the share, and a line for the battles
    that have no stars."""
    x0, x1, top = where
    box = (_px(x0), _px(top), _px(x1), _px(top + STARS_H))
    _panel(canvas, box, _px(RADIUS), _row_fill(box[2] - box[0], box[3] - box[1]), BORDER, _px(1))
    _tracked(draw, _px(x0 + 22), _px(top + 30), title, _inter(12, 700), ramp[3], _px(1.6), "left")
    draw.text((_px(x1 - 22), _px(top + 30)), count_label, font=_inter(13, 500), fill=MUTED, anchor="rs")

    rate = stars.triple_rate
    big = _inter(40, 700)
    text = f"{rate * 100:.1f}%" if rate is not None else "—"
    draw.text(
        (_px(x0 + 22), _px(top + 82)), text, font=big, fill=TEXT if rate is not None else DIM, anchor="ls"
    )
    label_x = _px(x0 + 22) + big.getlength(text) + _px(10)
    draw.text((label_x, _px(top + 82)), rate_label, font=_inter(15, 500), fill=MUTED, anchor="ls")
    draw.line((_px(x0 + 22), _px(top + 104), _px(x1 - 22), _px(top + 104)), fill=GRID, width=_px(1))

    total = stars.total
    bx0, bx1 = x0 + 22 + 76, x1 - 22 - 96
    count_font, share_font = _inter(16, 700), _inter(13, 500)
    for k, s in enumerate((3, 2, 1, 0)):
        cy = top + 130 + k * 27
        for j in range(3):
            cx = _px(x0 + 30 + j * 20)
            if j >= s or not images.paste(canvas, STAR_ICON, cx, _px(cy), 19):
                _star(draw, cx, _px(cy), _px(8), GOLD_LIGHT if j < s else EMPTY_STAR)
        draw.rounded_rectangle(
            (_px(bx0), _px(cy - 5), _px(bx1), _px(cy + 5)), radius=_px(5), fill=(255, 255, 255, 10)
        )
        c = stars.counts[s]
        if c:
            end = bx0 + max(10.0, (bx1 - bx0) * c / total)
            draw.rounded_rectangle(
                (_px(bx0), _px(cy - 5), _px(end), _px(cy + 5)), radius=_px(5), fill=ramp[s]
            )
        draw.text(
            (_px(x1 - 22 - 50), _baseline(count_font, _px(cy))),
            str(c),
            font=count_font,
            fill=TEXT,
            anchor="rs",
        )
        share = f"{c / total:.0%}" if total else "—"
        draw.text(
            (_px(x1 - 22), _baseline(share_font, _px(cy))), share, font=share_font, fill=MUTED, anchor="rs"
        )
    notes = []
    if stars.missing:
        notes.append(f"{_count(stars.missing, 'battle')} without star data (from trophy changes)")
    if auto_defenses:
        notes.append(_count(auto_defenses, "Auto Defense"))
    if notes:
        at = (_px(x0 + 22), _px(top + STARS_H - 16))
        draw.text(at, " · ".join(notes), font=_inter(12, 500), fill=MUTED, anchor="ls")


# ------------------------------------------------------------------ season details (/legends logs details)

DETAILS_GAP = 14
HEROES_EMPTY_H = 92
# The heroes: two a row, each a portrait with its share of attacks, then its two pieces of
# equipment and its pet in slots of their own, each named under its tile.
HEROES_HEAD = 48  # panel top to the first row
HEROES_FOOT = 18
HERO_COLS = 2
HERO_GAP = 12
HERO_PAD = 12
HERO_CELL_H = 108
HERO_TILE = 64
GEAR_TILE = 54
GEAR_SLOT = 70  # the longest word in a piece of equipment's or pet's name fits at GEAR_NAME_SIZE
GEAR_NAME_SIZE = 11
DETAILS_L = PAD + 22  # a detail panel's content, left edge and width
DETAILS_W = WIDTH - 2 * DETAILS_L
# The most-used army: troops, spells and clan castle side by side, each unit a tile with its name
# under it. A full army (13 kinds of troops, 4 spells, 8 clan castle units) fits in two rows.
ARMY_HEAD = 72  # panel top to the first row of tiles: the title, then the column labels
ARMY_FOOT = 18
ARMY_TILE = 48
ARMY_CELL_W = 64
ARMY_NAME_WIDTHS = (60, 63)  # room for a name at 10px, and for one that would be cut there
ARMY_CELL_H = ARMY_TILE + 32  # the tile, then up to two lines of name
ARMY_ROW_GAP = 8
ARMY_DIVIDER = 26  # between two columns, with a hairline down the middle
ARMY_NAME_LINE = 12


@dataclass(frozen=True)
class ArmyColumn:
    """One column of the most-used army: its units fill ``cols`` cells a row, left to right;
    ``width`` (1x) includes any blank space after them."""

    label: str
    units: tuple[Unit, ...]
    cols: int
    width: float


def _column_label_width(label: str) -> float:
    font = _inter(11, 700)
    return (sum(font.getlength(c) for c in label) + _px(1.4) * (len(label) - 1)) / SCALE


def army_columns(army: Army) -> tuple[list[ArmyColumn], int]:
    """The troops, spells and clan castle as side-by-side columns, and how many rows of units
    they need: as few as fit the panel. Cells left over widen a column where that saves it a
    row (the one with most rows first); spare width is then shared out in proportion."""
    groups = [
        (label, tuple(units))
        for label, units in (
            ("TROOPS", army.troops),
            ("SPELLS", army.spells),
            ("CLAN CASTLE", [*army.cc_troops, *army.cc_spells]),
        )
        if units
    ]
    if not groups:
        return [], 0
    room = DETAILS_W - ARMY_DIVIDER * (len(groups) - 1)
    inset = (ARMY_CELL_W - ARMY_TILE) / 2
    sizes = [len(units) for _, units in groups]

    def widths_for(cols: list[int]) -> list[float]:
        return [
            max(c * ARMY_CELL_W, inset + _column_label_width(label))
            for c, (label, _) in zip(cols, groups, strict=True)
        ]

    rows, cols = 0, []
    for rows in range(1, max(sizes) + 1):
        cols = [math.ceil(n / rows) for n in sizes]
        if sum(widths_for(cols)) <= room:
            break
    while True:
        by_rows = sorted(range(len(cols)), key=lambda i: -math.ceil(sizes[i] / cols[i]))
        for i in by_rows:
            own = math.ceil(sizes[i] / cols[i])
            if own == 1:
                continue
            wider = [*cols[:i], math.ceil(sizes[i] / (own - 1)), *cols[i + 1 :]]
            if sum(widths_for(wider)) <= room:
                cols = wider
                break
        else:
            break
    widths = widths_for(cols)
    total = sum(widths)
    columns = [
        ArmyColumn(label, units, c, w + (room - total) * w / total)
        for (label, units), c, w in zip(groups, cols, widths, strict=True)
    ]
    return columns, rows


def _heroes_height(details: SeasonDetails) -> int:
    if not details.heroes:
        return HEROES_EMPTY_H
    rows = math.ceil(len(details.shown_heroes) / HERO_COLS)
    return HEROES_HEAD + rows * HERO_CELL_H + (rows - 1) * HERO_GAP + HEROES_FOOT


def _army_height(details: SeasonDetails) -> int:
    if details.army is None:
        return 0
    columns, rows = army_columns(details.army.army)
    if not columns:
        return 0
    return ARMY_HEAD + rows * ARMY_CELL_H + (rows - 1) * ARMY_ROW_GAP + ARMY_FOOT


def season_height(card: SeasonCard) -> int:
    """The season card's height: down to the star breakdowns, plus the detail panels when there
    are any. The day strip has a row for each week."""
    height = stars_top(card) + STARS_H
    if card.details is not None:
        d = card.details
        height += DETAILS_GAP + _heroes_height(d)
        if army := _army_height(d):
            height += DETAILS_GAP + army
    return height + BOTTOM_PAD


def _season_details(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, details: SeasonDetails, top: float, *, over: bool
) -> None:
    """Under the star breakdowns: each hero's share of attacks with its most-used equipment and
    pet, and the most-used army. ``over``: whether the season is."""
    images = _IconImages(details.icons)
    _details_heroes(canvas, draw, details, top, images, over)
    top += _heroes_height(details) + DETAILS_GAP
    if _army_height(details):
        _details_army(canvas, draw, details, top, images)


def _panel_title(draw: ImageDraw.ImageDraw, top: float, title: str) -> None:
    _tracked(draw, _px(PAD + 22), _px(top + 30), title, _inter(12, 700), MUTED, _px(1.6), "left")


def _panel_rate(draw: ImageDraw.ImageDraw, top: float, value: str, label: str) -> None:
    """A panel's figure top right: ``value`` big, ``label`` small after it (as the star panels)."""
    small = _inter(13, 500)
    right = _px(WIDTH - PAD - 22)
    draw.text((right, _px(top + 30)), label, font=small, fill=MUTED, anchor="rs")
    if value:
        x = right - small.getlength(label) - _px(8)
        draw.text((x, _px(top + 31)), value, font=_inter(20, 700), fill=TEXT, anchor="rs")


def _centered_message(draw: ImageDraw.ImageDraw, top: float, height: float, text: str) -> None:
    f = _inter(15, 500)
    cy = top + 30 + (height - 30) / 2
    draw.text((_px(WIDTH / 2), _baseline(f, _px(cy))), text, font=f, fill=MUTED, anchor="ms")


def _details_heroes(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    details: SeasonDetails,
    top: float,
    images: _IconImages,
    over: bool,
) -> None:
    """The heroes, most used first, two a row. The levels are today's, which a season that's ``over`` has
    to say."""
    height = _heroes_height(details)
    _card_panel(canvas, top, height)
    _panel_title(draw, top, "HEROES, PETS & EQUIPMENT")
    if not details.heroes:
        _centered_message(draw, top, height, "No attack armies recorded this season" + " yet" * (not over))
        return
    _panel_rate(draw, top, "", "most-used gear" + " · current levels" * (over and bool(details.levels)))
    cell_w = (DETAILS_W - (HERO_COLS - 1) * HERO_GAP) / HERO_COLS
    for i, usage in enumerate(details.shown_heroes):
        row, col = divmod(i, HERO_COLS)
        x = DETAILS_L + col * (cell_w + HERO_GAP)
        y = top + HEROES_HEAD + row * (HERO_CELL_H + HERO_GAP)
        _hero_cell(canvas, draw, details, usage, (x, y, cell_w), images)


def _hero_cell(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    details: SeasonDetails,
    usage: HeroUsage,
    box: tuple[float, float, float],
    images: _IconImages,
) -> None:
    """One hero (``box``: left, top and width at 1x): its portrait, name and share of attacks, how
    often exactly this equipment pair and this pet came along, then those three with their names.
    The equipment and pet keep their slots when one is missing, so the cells line up."""
    x, y, w = box
    fill = _mix(SURFACE_2, TEXT, 0.03)
    _panel(canvas, (_px(x), _px(y), _px(x + w), _px(y + HERO_CELL_H)), _px(12), fill, GROUP_BORDER, _px(1))
    portrait = _Tile(usage.hero, HERO_TILE, level=details.level(usage.hero))
    _draw_tile(canvas, draw, _px(x + HERO_PAD), _px(y + HERO_PAD), portrait, images)

    slots_l = x + w - 5 - 3 * GEAR_SLOT  # a slot has its own margin around the tile
    tx = x + HERO_PAD + HERO_TILE + 11
    room = _px(slots_l - tx)
    _draw_runs(draw, _px(tx), _px(y + 26), fit_runs(usage.hero.label, _text_fonts(15, 700), room), TEXT)
    share = usage.uses / details.attacks if details.attacks else 0.0
    pct = f"{share:.0%}"
    big = _inter(22, 700)
    draw.text((_px(tx), _px(y + 52)), pct, font=big, fill=GOLD_LIGHT, anchor="ls")
    of_x = _px(tx) + big.getlength(pct) + _px(6)
    draw.text((of_x, _px(y + 52)), "of attacks", font=_inter(12, 500), fill=MUTED, anchor="ls")
    counts = []
    if usage.equipment:
        counts.append(f"Gear {usage.equipment_uses}/{usage.uses}")
    if usage.pet is not None:
        counts.append(f"Pet {usage.pet_uses}/{usage.uses}")
    for k, text in enumerate(counts):
        _draw_runs(draw, _px(tx), _px(y + 72 + k * 16), _runs(text, _text_fonts(12, 500)), MUTED)

    if not counts:
        fonts = _text_fonts(12, 500)
        runs = _runs("No equipment recorded", fonts)
        cx = _px(slots_l + 1.5 * GEAR_SLOT)
        _draw_runs(
            draw, cx - _runs_width(runs) / 2, _baseline(fonts[0], _px(y + HERO_CELL_H / 2)), runs, MUTED
        )
        return
    gear = [*usage.equipment[:2], None, None][:2]
    for k, unit in enumerate((*gear, usage.pet)):
        if unit is None:
            continue
        cx = slots_l + (k + 0.5) * GEAR_SLOT
        tile = _Tile(unit, GEAR_TILE, level=details.level(unit))
        _draw_tile(canvas, draw, _px(cx - GEAR_TILE / 2), _px(y + HERO_PAD), tile, images)
        _tile_name(draw, cx, y + HERO_PAD + GEAR_TILE + 14, unit, GEAR_NAME_SIZE, (GEAR_SLOT,), 13)


def _tile_name(
    draw: ImageDraw.ImageDraw,
    cx: float,
    baseline: float,
    unit: Unit,
    size: int,
    widths: Sequence[float],
    line: float,
) -> None:
    """A unit's name centred under its tile, on up to two lines ``line`` apart (``widths``: see
    :func:`_tile_name_lines`)."""
    for k, runs in enumerate(_tile_name_lines(unit, size, widths)):
        _draw_runs(draw, _px(cx) - _runs_width(runs) / 2, _px(baseline + k * line), runs, MUTED)


def _tile_name_lines(unit: Unit, size: int, widths: Sequence[float]) -> list[list[Run]]:
    """A unit's name on up to two lines, in the first of the ``widths`` that fits it whole."""
    name, fonts = _army_unit_name(unit), _text_fonts(size, 500)
    for width in widths:
        lines = _name_lines(name, fonts, _px(width))
        if not any("…" in text for runs in lines for text, _ in runs):
            break
    return lines


def _army_unit_name(unit: Unit) -> str:
    """A unit's name under its tile; spells drop "Spell", as they sit under SPELLS (or the clan
    castle) anyway."""
    return unit.label.removesuffix(" Spell") if unit.kind == "spell" else unit.label


def _name_lines(text: str, fonts: Sequence[ImageFont.FreeTypeFont], max_width: float) -> list[list[Run]]:
    """``text`` on one line, or split between words onto two (the second cut with an ellipsis if
    it's still too long)."""
    runs = _runs(text, fonts)
    if _runs_width(runs) <= max_width:
        return [runs]
    words = text.split()
    for n in range(len(words) - 1, 0, -1):
        head = _runs(" ".join(words[:n]), fonts)
        if _runs_width(head) <= max_width:
            return [head, fit_runs(" ".join(words[n:]), fonts, max_width)]
    return [fit_runs(text, fonts, max_width)]


def _details_army(
    canvas: Image.Image, draw: ImageDraw.ImageDraw, details: SeasonDetails, top: float, images: _IconImages
) -> None:
    """The most-used troops and spells (exact counts), with the clan castle most often seen
    alongside them: a column each, every unit a tile with its count and its name under it, and
    how many attacks used that army in a pill by the title."""
    usage = details.army
    if usage is None:
        return
    columns, _ = army_columns(usage.army)
    height = _army_height(details)
    _card_panel(canvas, top, height)
    title = "MOST-USED ARMY"
    _panel_title(draw, top, title)

    title_font = _inter(12, 700)
    title_w = sum(title_font.getlength(c) for c in title) + _px(1.6) * (len(title) - 1)
    share = usage.uses / details.attacks if details.attacks else 0.0
    noun = "attack" if details.attacks == 1 else "attacks"
    text = f"{usage.uses}/{details.attacks} {noun} ({share:.0%})"
    pill_font = _inter(12, 700)
    x0, cy, h = _px(DETAILS_L) + title_w + _px(12), _px(top + 25.5), _px(22)
    x1 = x0 + pill_font.getlength(text) + _px(20)
    draw.rounded_rectangle(
        (x0, cy - h / 2, x1, cy + h / 2), radius=h / 2, fill=(*GOLD, 22), outline=(*GOLD, 110), width=_px(1)
    )
    draw.text(((x0 + x1) / 2, _baseline(pill_font, cy)), text, font=pill_font, fill=GOLD_LIGHT, anchor="ms")

    label_font = _inter(11, 700)
    inset = (ARMY_CELL_W - ARMY_TILE) / 2
    x = DETAILS_L
    for i, column in enumerate(columns):
        if i:
            lx = _px(x - ARMY_DIVIDER / 2)
            draw.line(((lx, _px(top + 48)), (lx, _px(top + height - ARMY_FOOT))), fill=BORDER, width=_px(1))
        color = GOLD if column.label == "CLAN CASTLE" else MUTED
        _tracked(draw, _px(x + inset), _px(top + 60), column.label, label_font, color, _px(1.4), "left")
        for j, unit in enumerate(column.units):
            row, col = divmod(j, column.cols)
            cx = x + (col + 0.5) * ARMY_CELL_W
            ty = top + ARMY_HEAD + row * (ARMY_CELL_H + ARMY_ROW_GAP)
            tile = _Tile(unit, ARMY_TILE, True)
            _draw_tile(canvas, draw, _px(cx - ARMY_TILE / 2), _px(ty), tile, images)
            _tile_name(draw, cx, ty + ARMY_TILE + 15, unit, 10, ARMY_NAME_WIDTHS, ARMY_NAME_LINE)
        x += column.width + ARMY_DIVIDER


# ------------------------------------------------------------------ badge downloads

BADGE_HOSTS = frozenset({"api-assets.clashofclans.com"})
MAX_BADGE_BYTES = 1024 * 1024


class BadgeCache:
    """Downloads clan badge images with a small LRU cache. Badge URLs are content-addressed, so
    entries never go stale. Every failure (timeout, HTTP error, other host) gives ``None``."""

    def __init__(self, *, max_entries: int = 256, timeout: float = 4.0) -> None:
        self.max_entries = max_entries
        self.timeout = timeout
        self._cache: OrderedDict[str, bytes] = OrderedDict()

    @staticmethod
    def allowed(url: str) -> bool:
        parsed = urlparse(url)
        return parsed.scheme == "https" and (parsed.hostname or "") in BADGE_HOSTS

    async def fetch(self, urls: Iterable[str | None]) -> dict[str, bytes | None]:
        """``{url: image bytes or None}`` for every distinct non-empty URL."""
        out: dict[str, bytes | None] = {}
        missing = []
        for url in dict.fromkeys(u for u in urls if u):
            if url in self._cache:
                self._cache.move_to_end(url)
                out[url] = self._cache[url]
            elif self.allowed(url):
                missing.append(url)
            else:
                out[url] = None
        if missing:
            for url, data in zip(missing, await self._download_all(missing), strict=True):
                out[url] = data
                if data is not None:
                    self._cache[url] = data
                    while len(self._cache) > self.max_entries:
                        self._cache.popitem(last=False)
        return out

    async def _download_all(self, urls: list[str]) -> list[bytes | None]:
        import aiohttp

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
                return list(await asyncio.gather(*(self._safe(session, u) for u in urls)))
        except Exception:
            log.debug("Badge downloads failed", exc_info=True)
            return [None] * len(urls)

    async def _safe(self, session, url: str) -> bytes | None:
        try:
            return await self._download(session, url)
        except Exception as exc:  # timeouts, HTTP errors, oversized bodies: no badge
            log.debug("Badge download failed for %s: %r", url, exc)
            return None

    async def _download(self, session, url: str) -> bytes:
        async with session.get(url) as resp:
            resp.raise_for_status()
            if (resp.content_length or 0) > MAX_BADGE_BYTES:
                raise ValueError("badge image too large")
            data = await resp.read()
            if len(data) > MAX_BADGE_BYTES:
                raise ValueError("badge image too large")
            return data


badge_cache = BadgeCache()


async def fetch_badges(urls: Iterable[str | None]) -> dict[str, bytes | None]:
    return await badge_cache.fetch(urls)


# ------------------------------------------------------------------ clan activity (/clan activity)


@dataclass(frozen=True)
class ActivityCard:
    """One or more clans' activity by local hour of day.

    ``clans``: a single clan's tag, or the names of several; ``buckets``: 24 counts, hour 0 first;
    ``tz``: the label for those hours ("UTC", "UTC+02:00"); ``badge``: the clan badge (PNG/JPEG bytes)
    when it's a single clan; ``tags``: those of several clans, for a name that shows nothing."""

    title: str
    clans: tuple[str, ...]
    buckets: tuple[int, ...]
    tz: str
    days: int = 7
    badge: bytes | None = None
    tags: tuple[str, ...] = ()


ACT_TILES_TOP = 150
ACT_TILE_H = 86
ACT_CHART_TOP = ACT_TILES_TOP + ACT_TILE_H + 14
ACT_CHART_H = 380
ACT_HEIGHT = ACT_CHART_TOP + ACT_CHART_H + 28
ACT_PLOT_L = PAD + 64  # y labels sit left of this
ACT_PLOT_R = WIDTH - PAD - 26
ACT_PLOT_TOP = ACT_CHART_TOP + 62  # room for the panel's heading and the peak label
ACT_PLOT_BOTTOM = ACT_CHART_TOP + ACT_CHART_H - 46  # room for the hour labels
ACT_BAR_FILL = 0.68  # share of an hour's slot the bar takes
ACT_BADGE = 84
ACT_NAMED = 3  # clans whose names are under the title
NO_ACTIVITY = "No activity recorded in the last 7 days."


def nice_ticks(top: int, target: int = 4) -> list[int]:
    """Gridline values from 0 to at least ``top``: steps of 1, 2 or 5 x 10^n, about ``target``
    of them (``top`` 0 gives [0, 1])."""
    if top <= 0:
        return [0, 1]
    raw = top / target
    mag = 10 ** math.floor(math.log10(raw)) if raw >= 1 else 1
    step = next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)
    return list(range(0, math.ceil(top / step) * step + 1, step))


def busiest_window(buckets: Sequence[int], width: int = 3) -> int:
    """First hour of the busiest ``width``-hour stretch (wrapping past midnight)."""
    n = len(buckets)
    return max(range(n), key=lambda h: (sum(buckets[(h + i) % n] for i in range(width)), -h))


def activity_buckets(card: ActivityCard) -> list[int]:
    return [*card.buckets, *[0] * 24][:24]


def activity_tiles(card: ActivityCard) -> list[tuple[str, str, str | None]]:
    """Each tile's label, value and the small number beside the label. The hours come with their time
    zone: without it everybody reads them as their own."""
    buckets = activity_buckets(card)
    total = sum(buckets)
    if not total:
        return [("ACTIVITY", "0", None), ("BUSIEST HOUR", "—", None), ("BUSIEST 3 HOURS", "—", None)]
    peak, start = _peak(buckets), busiest_window(buckets)
    a_day = round(total / card.days)
    return [
        ("ACTIVITY", f"{total:,}", f"about {a_day:,} a day" if card.days > 1 and a_day else None),
        ("BUSIEST HOUR", f"{peak:02d}:00 {card.tz}", f"{buckets[peak]:,}"),
        (
            "BUSIEST 3 HOURS",
            f"{start:02d}:00–{(start + 3) % 24:02d}:00 {card.tz}",
            f"{sum(buckets[(start + i) % 24] for i in range(3)):,}",
        ),
    ]


def _peak(buckets: Sequence[int]) -> int:
    return max(range(24), key=lambda h: (buckets[h], -h))


def render_activity(card: ActivityCard) -> bytes:
    """PNG: header (logo, clan, hours' time zone, badge), three stat tiles, then a bar per hour (or that
    there was no activity)."""
    with _RENDER_LOCK:
        image = _render_activity(card)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _render_activity(card: ActivityCard) -> Image.Image:
    canvas = Image.new("RGB", (_px(WIDTH), _px(ACT_HEIGHT)), BG)
    draw = _Pen(canvas)
    _backdrop(canvas)
    _activity_header(canvas, draw, card)

    tile_w = (WIDTH - 2 * PAD - 2 * STAT_GAP) / 3
    for i, (label, value, aside) in enumerate(activity_tiles(card)):
        _activity_tile(canvas, draw, PAD + i * (tile_w + STAT_GAP), tile_w, label, value, aside)

    _card_panel(canvas, ACT_CHART_TOP, ACT_CHART_H)
    _tracked(
        draw,
        _px(PAD + 22),
        _px(ACT_CHART_TOP + 34),
        f"ACTIVITY BY HOUR · {card.tz}",
        _inter(15, 700),
        MUTED,
        _px(1.6),
        "left",
    )
    buckets = activity_buckets(card)
    if any(buckets):
        _activity_bars(draw, buckets, _peak(buckets))
    else:
        font = _inter(26, 500)
        base = _baseline(font, _px(ACT_CHART_TOP + ACT_CHART_H / 2))
        draw.text((_px(WIDTH / 2), base), NO_ACTIVITY, font=font, fill=MUTED, anchor="ms")
    return canvas


def _activity_header(canvas: Image.Image, draw: ImageDraw.ImageDraw, card: ActivityCard) -> None:
    _draw_logo(canvas, draw)
    x = _px(PAD + LOGO_SIZE + 24)
    right = _px(WIDTH - PAD)
    badge = _contained_image(card.badge, _px(ACT_BADGE))
    if badge is not None:
        bx = right - badge.width
        canvas.paste(badge, (bx, _px(HEADER_TOP + LOGO_SIZE / 2) - badge.height // 2), badge)
        right = bx - _px(24)
    max_w = right - x
    _tracked(draw, x, _px(HEADER_TOP + 18), "CLAN ACTIVITY", _inter(13, 600), GOLD, _px(1.9), "left")
    clans = ", ".join(card.clans)
    name = _name_or_tag(card.title, clans, (_cinzel(34), *_fallback_fonts(34)))
    runs: list[Run] = []
    for size in range(34, 23, -1):
        runs = _runs(name, (_cinzel(size), *_fallback_fonts(size)))
        if _runs_width(runs) <= max_w:
            break
    else:
        runs = fit_runs(name, (_cinzel(24), *_fallback_fonts(24)), max_w)
    _gradient_runs(canvas, x, _px(HEADER_TOP + 58), runs)
    _draw_runs(draw, x, _px(HEADER_TOP + 88), _activity_clans(card, max_w, named=name != clans), MUTED)


def _activity_clans(card: ActivityCard, max_w: float, named: bool = True) -> list[Run]:
    """The line under the title: "#2PP · last 7 days", for several clans "Meadow, Harbor, Echo and 9 more
    · last 7 days", and "Last 7 days" where the title is the tag already (not ``named``). When it's too
    long only the names are cut."""
    fonts = _text_fonts(17, 500)
    span = "last 24 hours" if card.days == 1 else f"last {card.days} days"
    if not named:
        return _runs(span.capitalize(), fonts)
    more = len(card.clans) - ACT_NAMED
    end = [f"and {more} more"] if more > 0 else []
    end += ["·", span]
    tail = [(" ", fonts[0]), *_runs(" ".join(end), fonts)]
    first = zip_longest(card.clans[:ACT_NAMED], card.tags[:ACT_NAMED], fillvalue="")
    names = ", ".join(_name_or_tag(name, tag, fonts) for name, tag in first)
    return [*fit_runs(names, fonts, max_w - _runs_width(tail)), *tail]


def _activity_tile(canvas, draw, left: float, width: float, label: str, value: str, aside: str | None):
    """A stat panel: a tracked label (with ``aside`` on the right) over a big value, each smaller when
    it's long."""
    box = (_px(left), _px(ACT_TILES_TOP), _px(left + width), _px(ACT_TILES_TOP + ACT_TILE_H))
    _panel(canvas, box, _px(RADIUS), _row_fill(box[2] - box[0], box[3] - box[1]), BORDER, _px(1))
    lb, font, gap = _px(ACT_TILES_TOP + 28), _inter(12, 700), _px(1.6)
    _tracked(draw, _px(left + 18), lb, label, font, MUTED, gap, "left")
    if aside:
        right = _px(left + width - 18)
        room = right - _px(left + 18 + 10) - sum(font.getlength(c) + gap for c in label)
        size = next((n for n in range(13, 8, -1) if _inter(n, 700).getlength(aside) <= room), 8)
        draw.text((right, lb), aside, font=_inter(size, 700), fill=MUTED, anchor="rs")
    font = next(
        (f for n in range(30, 18, -1) if (f := _inter(n, 700)).getlength(value) <= _px(width - 36)), None
    )
    font = font or _inter(18, 700)
    base = _baseline(font, _px(ACT_TILES_TOP + 58))
    draw.text((_px(left + 18), base), value, font=font, fill=TEXT, anchor="ls")


def _activity_bars(draw: ImageDraw.ImageDraw, buckets: Sequence[int], peak: int) -> None:
    """Recessive gridlines with their values, one bar per hour (rounded top, square base), the
    busiest hour brighter with its count above it, and every third hour labelled below."""
    ticks = nice_ticks(max(buckets))
    top_value = ticks[-1]
    plot_h = ACT_PLOT_BOTTOM - ACT_PLOT_TOP
    small = _inter(13, 500)

    def y_of(v: float) -> float:
        return _px(ACT_PLOT_BOTTOM - plot_h * v / top_value)

    for v in ticks:
        y = y_of(v)
        line = (*BORDER, 255) if v == 0 else (*BORDER, 150)
        draw.line((_px(ACT_PLOT_L), y, _px(ACT_PLOT_R), y), fill=line, width=_px(1))
        draw.text((_px(ACT_PLOT_L - 12), _baseline(small, y)), f"{v:,}", font=small, fill=MUTED, anchor="rs")

    slot = (ACT_PLOT_R - ACT_PLOT_L) / 24
    bar_w = slot * ACT_BAR_FILL
    for h, n in enumerate(buckets):
        cx = ACT_PLOT_L + slot * (h + 0.5)
        x0, x1 = _px(cx - bar_w / 2), _px(cx + bar_w / 2)
        base = y_of(0)
        if n:
            color = GOLD_LIGHT if h == peak else GOLD
            top = min(y_of(n), base - _px(3))
            draw.rounded_rectangle(
                (x0, top, x1, base), radius=_px(4), fill=color, corners=(True, True, False, False)
            )
        else:
            draw.rectangle((x0, base - _px(2), x1, base), fill=(*SAME, 160))  # a stub: no activity
        if h % 3 == 0:
            label_font = _inter(13, 600)
            draw.text(
                (_px(cx), _px(ACT_PLOT_BOTTOM + 28)), f"{h:02d}:00", font=label_font, fill=MUTED, anchor="ms"
            )
    cx = ACT_PLOT_L + slot * (peak + 0.5)
    font = _inter(15, 700)
    draw.text(
        (_px(cx), y_of(buckets[peak]) - _px(10)), f"{buckets[peak]:,}", font=font, fill=TEXT, anchor="ms"
    )
