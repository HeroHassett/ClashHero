"""ClashHero's own emojis (Discord application emojis, shown as "from the ClashHero app").

Two sources:
- **Official icons from the API**, synced automatically at startup: the ranked league tiers and the
  clan/player labels. Anything already uploaded is skipped.
- **Game art you provide** (e.g. from Supercell's Fan Kit): put PNG/JPG files in a folder and run
  ``clashhero-emojis <folder>``. File names become emoji names: ``Barbarian King.png`` ->
  ``barbarian_king``, ``Town Hall 18.png`` or ``th18.png`` -> ``th18``.

Everything that shows an emoji goes through :data:`EMOJIS` and falls back to plain text when an
emoji isn't uploaded, so missing icons never break a message.

Naming (2-32 chars, lowercase letters, digits, underscores):
- league tier ``Legend League I`` -> ``lt_legend_league_i``; label ``Clan Wars`` -> ``lbl_clan_wars``
- clan leagues (game art): war league ``Titan League I`` -> ``cwl_titan_i``, ``Legend League`` ->
  ``cwl_legend``; capital league ``Gold League II`` -> ``capital_gold_ii``
- units: slug of the in-game name (``barbarian_king``, ``rage_spell``, ``l_a_s_s_i``)
- town halls: ``th1`` ... ``th20``
- drawn by the bot itself: coloured arrows (``ui_arrow_up``, ``ui_arrow_down``,
  ``ui_arrow_up_blue``), a dash for a drawn war (``ui_draw``), an empty one that keeps the place of
  an icon (``ui_blank``) and war stars (``ui_star_new``, ``ui_star_old``, ``ui_star_none``),
  uploaded at startup, and coloured numbers up to 999 for the donation log (``n2d_119`` donated,
  ``n2r_119`` received), uploaded the first time an amount comes up. After a change of how they're
  drawn they need a new prefix (what's uploaded already is never replaced), and the old one goes
  into ``_OLD_NUMBER``
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from clashhero.bot import ClashHeroBot

log = logging.getLogger(__name__)

EMOJI_SIZE = 128  # px; Discord recommends 128x128 and allows up to 256 KB
MAX_APP_EMOJIS = 2000


def slug(name: str) -> str:
    """Emoji-safe name: lowercase letters, digits and underscores, 2-32 chars."""
    s = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return (s or "x")[:32].ljust(2, "_")


def unit_key(name: str) -> str:
    return slug(name)


def town_hall_key(level: int | str) -> str:
    return f"th{int(level)}"


# Clan War League and Clan Capital leagues have the same names ("Bronze League III" up to
# "Titan League I", then "Legend League") but different badges, so each has its own prefix.
WAR_LEAGUE_PREFIX = "cwl_"
CAPITAL_LEAGUE_PREFIX = "capital_"
_LEAGUE_WORD = re.compile(r"(?i)\bleague\b")


def clan_league_key(prefix: str, name: str | None) -> str | None:
    """Emoji name of a war or capital league's badge: ``prefix`` + the name without "League"
    ("Titan League I" -> ``cwl_titan_i``, "Legend League" -> ``cwl_legend``). None for no
    league ("Unranked" or nothing)."""
    if not name or name.strip().lower() in ("", "unranked"):
        return None
    return (prefix + slug(_LEAGUE_WORD.sub(" ", name)))[:32]


def war_league_key(name: str | None) -> str | None:
    return clan_league_key(WAR_LEAGUE_PREFIX, name)


def capital_league_key(name: str | None) -> str | None:
    return clan_league_key(CAPITAL_LEAGUE_PREFIX, name)


def file_key(path: Path) -> str:
    """Emoji name for an image file in a Fan Kit folder."""
    stem = path.stem
    m = re.fullmatch(r"(?i)(?:town\s*hall|th)[\s_-]*(\d{1,2})", stem.strip())
    return town_hall_key(m.group(1)) if m else slug(stem)


# The game renamed these leagues in Nov 2026: a bot that ran before has their icons under the old names, one
# set up since only under the new ones, and players stored before still have the old league name.
_NEW_NAMES = {f"lt_legend_{n}": f"lt_legend_league_{n}" for n in ("i", "ii", "iii")}
_OLD_NAMES = {new: old for old, new in _NEW_NAMES.items()}


def league_key(tier: str | None) -> str | None:
    """Emoji name of a ranked league's badge: "Legend League I", or "Legend I" as it was, ->
    ``lt_legend_league_i``."""
    if not tier:
        return None
    key = f"lt_{slug(tier)}"[:32]
    return _NEW_NAMES.get(key, key)


class EmojiRegistry:
    """name -> rendered emoji (``<:name:id>``). Empty strings for anything not uploaded."""

    def __init__(self) -> None:
        self._by_name: dict[str, str] = {}
        self.loaded = False  # the app's emojis have been fetched (so missing ones can be uploaded)

    def load(self, emojis: list[discord.Emoji]) -> None:
        self._by_name = {e.name: str(e) for e in emojis}
        self.loaded = True

    def add(self, emoji: discord.Emoji) -> None:
        self._by_name[emoji.name] = str(emoji)

    def __len__(self) -> int:
        return len(self._by_name)

    def __contains__(self, name: str) -> bool:
        return name in self._by_name

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_name)

    def remove(self, name: str) -> None:
        self._by_name.pop(name, None)

    def get(self, name: str, fallback: str = "") -> str:
        """The emoji ``name``; for a renamed league the newest icon there is, asked for by either name."""
        name = _NEW_NAMES.get(name, name)
        return self._by_name.get(name) or self._by_name.get(_OLD_NAMES.get(name, name), fallback)

    def emoji_id(self, name: str) -> int | None:
        """The Discord ID of the uploaded emoji ``name``, or None."""
        m = re.fullmatch(r"<a?:\w+:(\d+)>", self.get(name))
        return int(m.group(1)) if m else None

    def league(self, tier: str | None, fallback: str = "") -> str:
        key = league_key(tier)
        return self.get(key, fallback) if key else fallback

    def label(self, name: str | None, fallback: str = "") -> str:
        return self.get(f"lbl_{slug(name)}"[:32], fallback) if name else fallback

    def unit(self, name: str | None, fallback: str = "") -> str:
        return self.get(unit_key(name), fallback) if name else fallback

    def town_hall(self, level: int | None, fallback: str = "") -> str:
        return self.get(town_hall_key(level), fallback) if level else fallback

    def war_league(self, name: str | None, fallback: str = "") -> str:
        """The Clan War League badge ("Titan League I" -> ``cwl_titan_i``), or ``fallback``."""
        key = war_league_key(name)
        return self.get(key, fallback) if key else fallback

    def capital_league(self, name: str | None, fallback: str = "") -> str:
        """The Clan Capital league badge ("Titan League I" -> ``capital_titan_i``), or ``fallback``."""
        key = capital_league_key(name)
        return self.get(key, fallback) if key else fallback


EMOJIS = EmojiRegistry()


def emoji_image(data: bytes) -> bytes:
    """Square PNG at EMOJI_SIZE with transparent padding, so any icon uploads cleanly."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGBA")
        im.thumbnail((EMOJI_SIZE, EMOJI_SIZE), Image.LANCZOS)
        canvas = Image.new("RGBA", (EMOJI_SIZE, EMOJI_SIZE), (0, 0, 0, 0))
        canvas.paste(im, ((EMOJI_SIZE - im.width) // 2, (EMOJI_SIZE - im.height) // 2), im)
        out = io.BytesIO()
        canvas.save(out, "PNG", optimize=True)
        return out.getvalue()


async def _upload(
    client: discord.Client, name: str, data: bytes, *, pause: float = 1.0
) -> discord.Emoji | None:
    try:
        emoji = await client.create_application_emoji(name=name, image=emoji_image(data))
        await asyncio.sleep(pause)  # be gentle with Discord's rate limits on a first big sync
        return emoji
    except discord.HTTPException as e:
        log.warning("Couldn't upload emoji %s: %s", name, e)
        return None


async def official_icons(bot: ClashHeroBot) -> dict[str, str]:
    """emoji name -> icon URL for every official icon the API provides."""
    import coc

    out: dict[str, str] = {}
    http = bot.coc.http
    for path, prefix, size in (
        ("/leaguetiers", "lt_", "small"),
        ("/labels/clans", "lbl_", "small"),
        ("/labels/players", "lbl_", "small"),
    ):
        data = await http.request(coc.http.Route("GET", http.base_url, path))
        for item in data.get("items") or []:
            url = (item.get("iconUrls") or {}).get(size)
            if item.get("name") and url:
                out[f"{prefix}{slug(item['name'])}"[:32]] = url
    return out


async def sync_official(bot: ClashHeroBot) -> int:
    """Load the app's emojis and upload any official API icon that's missing. Returns uploads."""
    EMOJIS.load(await bot.fetch_application_emojis())
    try:
        wanted = await official_icons(bot)
    except Exception:
        log.warning("Couldn't list official icons; using emojis already uploaded", exc_info=True)
        return 0
    missing = {name: url for name, url in wanted.items() if name not in EMOJIS}
    if not missing:
        return 0
    if len(EMOJIS) + len(missing) > MAX_APP_EMOJIS:
        log.warning("Not enough app emoji slots for %d official icons", len(missing))
        return 0
    import aiohttp

    uploaded = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        for name, url in sorted(missing.items()):
            try:
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    data = await resp.read()
            except Exception as e:  # noqa: BLE001
                log.warning("Couldn't download icon %s: %s", name, e)
                continue
            emoji = await _upload(bot, name, data)
            if emoji is not None:
                EMOJIS.add(emoji)
                uploaded += 1
    log.info("Uploaded %d official icons as emojis (%d total)", uploaded, len(EMOJIS))
    return uploaded


# ------------------------------------------------------------------ drawn by the bot: arrows and numbers

GAIN_GREEN = (87, 204, 130)
LOSS_RED = (240, 98, 90)
DONATED_BLUE = (88, 166, 255)
DRAW_GREY = (168, 176, 190)
# name -> (direction, colour): ▲ / ▼ in the log posts, coloured like gains and losses, a dash for a
# draw (Discord's own ➖ can hardly be seen on its dark background), and nothing at all above a column
# of these.
ARROWS = {
    "ui_arrow_up": ("up", GAIN_GREEN),
    "ui_arrow_down": ("down", LOSS_RED),
    "ui_arrow_up_blue": ("up", DONATED_BLUE),
    "ui_draw": ("flat", DRAW_GREY),
    "ui_blank": ("none", DRAW_GREY),
}
# name -> (fill, outline): war stars, gold for a new star, silver for one an earlier attack
# already took, and an empty slot for a star not won. That one is see-through: the one before,
# ``ui_star_empty``, had a dark inside and looked like a solid black star in Discord's light theme.
STARS = {
    "ui_star_new": ((255, 196, 54), (176, 104, 18)),
    "ui_star_old": ((168, 176, 190), (96, 102, 116)),
    "ui_star_none": (None, (112, 116, 128)),
}
NUMBER_COLORS = {"d": DONATED_BLUE, "r": LOSS_RED}  # donated, received
MAX_NUMBER = 999  # four digits would have to be tiny to fit
NUMBER_BUDGET = 1800  # number emojis stop once the app has this many, leaving room for the rest
MAX_NEW_NUMBERS = 20  # uploads for one message; any more show as text that time
_number_lock: asyncio.Lock | None = None
_OLD_NUMBER = re.compile(r"n[dr]_\d+")  # drawn before the digits were squeezed: deleted at a start
DELETE_PAUSE = 0.25  # seconds between two


def _png(im) -> bytes:
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue()


def arrow_image(direction: str, color: tuple[int, int, int]) -> bytes:
    """A small solid triangle pointing ``up`` or ``down``, a dash (``flat``) or nothing (``none``), drawn 4x
    and scaled down for smooth edges; it sits about text-high in a message."""
    from PIL import Image, ImageDraw

    big = EMOJI_SIZE * 4
    im = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    top, bottom, left, right = big * 0.30, big * 0.72, big * 0.24, big * 0.76
    if direction == "up":
        points = [(big / 2, top), (right, bottom), (left, bottom)]
    elif direction == "down":
        points = [(left, top), (right, top), (big / 2, bottom)]
    else:
        top, bottom = big * 0.45, big * 0.57
        points = [(left, top), (right, top), (right, bottom), (left, bottom)]
    if direction != "none":
        ImageDraw.Draw(im).polygon(points, fill=(*color, 255))
    return _png(im.resize((EMOJI_SIZE, EMOJI_SIZE), Image.Resampling.LANCZOS))


def star_image(fill: tuple[int, int, int] | None, outline: tuple[int, int, int]) -> bytes:
    """A five-point star with a darker rim, or only the rim (no ``fill``), drawn 4x and scaled down."""
    import math

    from PIL import Image, ImageDraw

    big = EMOJI_SIZE * 4
    im = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    cx, cy = big / 2, big * 0.53

    def points(r: float) -> list[tuple[float, float]]:
        out = []
        for i in range(10):
            angle = -math.pi / 2 + i * math.pi / 5
            rr = r if i % 2 == 0 else r * 0.47
            out.append((cx + rr * math.cos(angle), cy + rr * math.sin(angle)))
        return out

    draw = ImageDraw.Draw(im)
    draw.polygon(points(big * 0.46), fill=(*outline, 255))
    draw.polygon(points(big * 0.36), fill=(*fill, 255) if fill else (0, 0, 0, 0))
    return _png(im.resize((EMOJI_SIZE, EMOJI_SIZE), Image.Resampling.LANCZOS))


def number_key(kind: str, n: int) -> str:
    return f"n2{kind}_{n}"


def number_image(n: int, color: tuple[int, int, int]) -> bytes:
    """``n`` in bold coloured digits, always equally high: three digits are squeezed to fit the emoji
    (made smaller, they'd be hard to read)."""
    from PIL import Image, ImageDraw

    from clashhero.services.cards import _inter

    text = str(n)
    font = _inter(44, 700)  # 88 px digits: about text-high once Discord shrinks the emoji
    x0, y0, x1, y1 = font.getbbox(text, anchor="ls")
    digits = Image.new("RGBA", (int(x1 - x0) + 1, EMOJI_SIZE), (*color, 0))
    at = (-x0, (EMOJI_SIZE - (y1 - y0)) / 2 - y0)
    ImageDraw.Draw(digits).text(at, text, font=font, fill=(*color, 255), anchor="ls")
    room = EMOJI_SIZE - 6
    if digits.width > room:
        digits = digits.resize((room, EMOJI_SIZE), Image.Resampling.LANCZOS)
    im = Image.new("RGBA", (EMOJI_SIZE, EMOJI_SIZE), (*color, 0))
    im.paste(digits, ((EMOJI_SIZE - digits.width) // 2, 0))
    return _png(im)


async def sync_drawn(client: discord.Client) -> int:
    """Upload the drawn arrows and war stars that aren't there yet (after :func:`sync_official` loaded the
    app's emojis). Returns uploads."""
    if not EMOJIS.loaded:
        return 0
    drawn = {name: lambda d=d, c=c: arrow_image(d, c) for name, (d, c) in ARROWS.items()}
    drawn |= {name: lambda f=f, o=o: star_image(f, o) for name, (f, o) in STARS.items()}
    uploaded = 0
    for name, image in drawn.items():
        if name in EMOJIS:
            continue
        emoji = await _upload(client, name, image())
        if emoji is not None:
            EMOJIS.add(emoji)
            uploaded += 1
    return uploaded


async def drop_old_numbers(client: discord.Client) -> int:
    """Delete the number emojis drawn the old way: new posts don't use them, and they count toward the
    emojis an app may have. Returns how many are gone."""
    if not any(_OLD_NUMBER.fullmatch(name) for name in EMOJIS):
        return 0
    dropped = 0
    for emoji in await client.fetch_application_emojis():
        if not _OLD_NUMBER.fullmatch(emoji.name):
            continue
        try:
            await emoji.delete()
        except discord.NotFound:
            pass  # gone already
        except discord.HTTPException as e:
            log.warning("Couldn't delete old number emojis (the next start tries again): %s", e)
            break
        EMOJIS.remove(emoji.name)
        dropped += 1
        await asyncio.sleep(DELETE_PAUSE)
    log.info("Deleted %d old number emojis (%d emojis left)", dropped, len(EMOJIS))
    return dropped


async def number_emojis(client: discord.Client, kind: str, values: Iterable[int]) -> dict[int, str]:
    """``{value: emoji}`` for the donation log's coloured numbers (``kind`` "d" donated, "r"
    received), uploading any not there yet: at most MAX_NEW_NUMBERS a call and only while the app
    has fewer than NUMBER_BUDGET emojis. Values left out are shown as text; this never raises."""
    global _number_lock
    if not EMOJIS.loaded or kind not in NUMBER_COLORS:
        return {}
    _number_lock = _number_lock or asyncio.Lock()
    out: dict[int, str] = {}
    new = 0
    async with _number_lock:
        for n in sorted(set(values)):
            if not 0 <= n <= MAX_NUMBER:
                continue
            name = number_key(kind, n)
            if name not in EMOJIS:
                if new >= MAX_NEW_NUMBERS or len(EMOJIS) >= NUMBER_BUDGET:
                    continue
                new += 1
                try:
                    emoji = await _upload(client, name, number_image(n, NUMBER_COLORS[kind]), pause=0.25)
                except Exception:  # never let an emoji break a post
                    log.warning("Couldn't make number emoji %s", name, exc_info=True)
                    break
                if emoji is None:
                    continue
                EMOJIS.add(emoji)
            out[n] = EMOJIS.get(name)
    return out


# ------------------------------------------------------------------ CLI: upload your own icons

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp"}


async def upload_folder(token: str, folder: Path, *, replace: bool = False) -> None:
    files = sorted(p for p in folder.rglob("*") if p.suffix.lower() in IMAGE_TYPES)
    if not files:
        print(f"No images found in {folder}")
        return
    client = discord.Client(intents=discord.Intents.none())
    await client.login(token)
    try:
        existing = {e.name: e for e in await client.fetch_application_emojis()}
        done = skipped = failed = 0
        for path in files:
            name = file_key(path)
            if name in existing:
                if not replace:
                    skipped += 1
                    continue
                await existing[name].delete()
            emoji = await _upload(client, name, path.read_bytes())
            if emoji is None:
                failed += 1
            else:
                done += 1
                print(f"  uploaded {name}  <- {path.name}")
        print(f"Done: {done} uploaded, {skipped} already there, {failed} failed.")
    finally:
        await client.close()


def main() -> None:
    from clashhero.config import Config, ConfigError

    parser = argparse.ArgumentParser(
        prog="clashhero-emojis",
        description="Upload a folder of icons (e.g. from Supercell's Fan Kit) as ClashHero emojis.",
    )
    parser.add_argument(
        "folder", type=Path, help="folder of PNG/JPG/WebP icons; file names become emoji names"
    )
    parser.add_argument("--replace", action="store_true", help="re-upload icons that already exist")
    args = parser.parse_args()
    try:
        cfg = Config.from_env()
    except ConfigError as e:
        sys.exit(f"Configuration error: {e}")
    if not args.folder.is_dir():
        sys.exit(f"Not a folder: {args.folder}")
    asyncio.run(upload_folder(cfg.discord_token, args.folder, replace=args.replace))


if __name__ == "__main__":
    main()
