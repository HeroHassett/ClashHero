"""Formatting helpers shared by embeds."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime

import discord
from discord.utils import escape_markdown, escape_mentions

from clashhero.constants import DEFAULT_EMBED_COLOR, ROLE_NAMES


def stars(n: int, total: int = 3) -> str:
    return "★" * n + "☆" * (total - n)


def role_name(role: str | None) -> str:
    return ROLE_NAMES.get(role or "", role or "—")


def signed(n: int) -> str:
    return f"{n:+d}"


def net_change(n: int) -> str:
    """A change that can go either way: ``+70``, ``-15``, and ``0`` when nothing changed."""
    return signed(n) if n else "0"


def defense_change(n: int, *, gains: bool = False) -> str:
    """Trophies from defenses. In Legend League I they cost trophies: ``-175``, and ``-0`` when none
    were lost. ``gains``: in the leagues below it they earn them: ``+95``, and ``+0`` when none were."""
    return signed(n) if n or gains else "-0"


def ts(dt: datetime | str | None, style: str = "R") -> str:
    """Discord timestamp markup (renders in each viewer's timezone)."""
    if dt is None:
        return "—"
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return f"<t:{int(dt.timestamp())}:{style}>"


def player_link(tag: str) -> str:
    return f"https://link.clashofclans.com/?action=OpenPlayerProfile&tag={tag.lstrip('#')}"


def clan_link(tag: str) -> str:
    return f"https://link.clashofclans.com/?action=OpenClanProfile&tag={tag.lstrip('#')}"


MISSING = "—"  # shown in place of a value that isn't known (never "None" or "?")
NO_ROWS = "Nothing recorded yet."  # a table without rows, unless its page can say more

VS15, VS16, ZWJ = "\ufe0e", "\ufe0f", "\u200d"
_ZERO_WIDTH = {"\u200b", "\u200c", ZWJ, "\u2060", VS15, VS16}
# Characters that are emoji (Emoji=Yes in Unicode's emoji data) but narrow by East Asian width.
# Phones and Macs draw most of them as colour emoji, two columns wide, even without VS16.
_NARROW_EMOJI = frozenset(
    [0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x24C2, 0x25B6, 0x25C0, 0x2934, 0x2935]
    + [0x3030, 0x303D, 0x3297, 0x3299, 0x2B50, 0x2B55, 0x2328, 0x23CF, 0x27A1, 0x27B0, 0x27BF]
    + [*range(0x2194, 0x219A), 0x21A9, 0x21AA, 0x231A, 0x231B, *range(0x23E9, 0x23F4), *range(0x23F8, 0x23FB)]
    + [0x25AA, 0x25AB, *range(0x25FB, 0x25FF), *range(0x2B05, 0x2B08), 0x2B1B, 0x2B1C]
    + [*range(0x2600, 0x2605), 0x260E, 0x2611, 0x2614, 0x2615, 0x2618, 0x261D, 0x2620, 0x2622, 0x2623]
    + [0x2626, 0x262A, 0x262E, 0x262F, *range(0x2638, 0x263B), 0x2640, 0x2642, *range(0x2648, 0x2654)]
    + [0x265F, 0x2660, 0x2663, 0x2665, 0x2666, 0x2668, 0x267B, 0x267E, 0x267F, *range(0x2692, 0x2698)]
    + [0x2699, 0x269B, 0x269C, 0x26A0, 0x26A1, 0x26A7, 0x26AA, 0x26AB, 0x26B0, 0x26B1, 0x26BD, 0x26BE]
    + [0x26C4, 0x26C5, 0x26C8, 0x26CE, 0x26CF, 0x26D1, 0x26D3, 0x26D4, 0x26E9, 0x26EA, *range(0x26F0, 0x26F6)]
    + [*range(0x26F7, 0x26FB), 0x26FD, 0x2702, 0x2705, *range(0x2708, 0x270E), 0x270F, 0x2712, 0x2714]
    + [0x2716, 0x271D, 0x2721, 0x2728, 0x2733, 0x2734, 0x2744, 0x2747, 0x274C, 0x274E, *range(0x2753, 0x2756)]
    + [0x2757, 0x2763, 0x2764, *range(0x2795, 0x2798)]
)
# Right-to-left and other direction controls: invisible, but they reverse the rest of the line.
_BIDI_CONTROLS = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_LEFT_TO_RIGHT = "\u200e"  # one of them, for the end of a name written from right to left
_BLANK_LETTERS = frozenset("\u115f\u1160\u2800\u3164\uffa0")  # drawn as nothing, though not spaces


def _is_skin_tone(cp: int) -> bool:
    return 0x1F3FB <= cp <= 0x1F3FF


def _is_regional_indicator(cp: int) -> bool:
    return 0x1F1E6 <= cp <= 0x1F1FF


def _zero_width(ch: str) -> bool:
    """Marks, format characters (zero-width joiners, direction controls, soft hyphen, tags) and
    variation selectors draw nothing of their own."""
    return ch in _ZERO_WIDTH or unicodedata.category(ch) in ("Mn", "Me", "Cf") or _is_skin_tone(ord(ch))


def _clusters(text: str) -> list[str]:
    """``text`` split into what a reader sees as single characters: a letter with its accents, an
    emoji with its variation selector, skin tone and ZWJ-joined parts, a flag's two letters."""
    out: list[str] = []
    joined = False
    for ch in text:
        cp = ord(ch)
        attach = bool(out) and (
            joined
            or _zero_width(ch)
            or (_is_regional_indicator(cp) and len(out[-1]) == 1 and _is_regional_indicator(ord(out[-1])))
        )
        if attach:
            out[-1] += ch
        else:
            out.append(ch)
        joined = ch == ZWJ
    return out


def _cluster_width(cluster: str) -> int:
    base = cluster[0]
    if _zero_width(base) and len(cluster) == 1:
        return 0
    cp = ord(base)
    if _is_regional_indicator(cp) or VS16 in cluster or ZWJ in cluster:
        return 2
    if unicodedata.east_asian_width(base) in ("W", "F"):
        return 2
    if cp in _NARROW_EMOJI and VS15 not in cluster:
        return 2
    return 1


def display_width(text: str) -> int:
    """Columns ``text`` takes in a monospace font: wide East Asian characters and emoji take 2
    (an emoji with its skin tone or ZWJ-joined parts, or a flag, counts once); accents, marks,
    zero-width and direction-control characters take 0."""
    return sum(_cluster_width(c) for c in _clusters(text))


def clip(text: str, width: int, *, ellipsis: str = "…") -> str:
    """``text`` cut to at most ``width`` columns, ending in ``ellipsis`` when cut. Never cuts
    inside a character as a reader sees it (an accent, an emoji sequence or a flag stays whole)."""
    if display_width(text) <= width:
        return text
    room = width - display_width(ellipsis)
    out, used = "", 0
    for cluster in _clusters(text):
        w = _cluster_width(cluster)
        if used + w > room:
            break
        out, used = out + cluster, used + w
    return out + ellipsis if room >= 0 else ""


def _shows_nothing(text: str) -> bool:
    return all(ch.isspace() or ch in _BLANK_LETTERS or _zero_width(ch) for ch in text)


def shown_name(name: str | None, fallback: str = MISSING) -> str:
    """A player's or clan's name for a line of text that goes on after it. Direction controls are
    removed (they turn the rest of the line around), and an invisible mark after an Arabic or Hebrew
    name keeps a number that follows on its right. The letters stay as they are. ``fallback`` (the
    tag, where it's known) stands in for a name that shows nothing."""
    name = _BIDI_CONTROLS.sub("", name or "")
    if _shows_nothing(name):
        return fallback
    right_to_left = any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in name)
    return name + _LEFT_TO_RIGHT if right_to_left else name


def plain_name(name: str | None, fallback: str = MISSING) -> str:
    """:func:`shown_name` for a message that pings people: no formatting, and a player who's called
    "@everyone" is only named."""
    shown = shown_name(name, "")
    return escape_mentions(escape_markdown(shown)) if shown else fallback


def name_and_tag(name: str | None, tag: str, *, escape: bool = True) -> str:
    """``Alice (#2PP0)``, markdown escaped; the tag alone without a name to show. ``escape`` is False
    for an author line or a footer: they show the signs of markdown as they are."""
    shown = shown_name(name, tag)
    return tag if shown == tag else f"{escape_markdown(shown) if escape else shown} ({tag})"


def bold_name_and_tag(name: str | None, tag: str) -> str:
    """``**Alpha** `#2PP0```: a clan in a sentence or a list; the tag alone without a name to show."""
    shown = shown_name(name, tag)
    return f"`{tag}`" if shown == tag else f"**{escape_markdown(shown)}** `{tag}`"


def and_list(parts: Sequence[str]) -> str:
    """``a``, ``a and b`` or ``a, b and c``."""
    *most, last = parts
    return f"{', '.join(most)} and {last}" if most else last


def plain_text(text: str | None) -> str:
    """Text somebody typed, shown just as they typed it: no formatting, and no link that hides
    where it leads. (``escape_markdown`` alone breaks up only the first link on a line, and leaves
    the formatting after it.)"""
    return "]\\(".join(escape_markdown(part) for part in (text or "").split("]("))


def typed_text(text: str) -> str:
    """Typed text to repeat in an answer, 100 characters of it at most: with a whole page pasted into
    an option, the answer would be longer than Discord allows and the person would get none."""
    return text if len(text) <= 100 else text[:99] + "…"


_FULLWIDTH = {cp: cp - 0xFEE0 for cp in range(0xFF01, 0xFF5F)} | {0x3000: 0x20}


def cell_text(text: str | None, width: int | None = None) -> str:
    """A name made safe for a monospace table: fullwidth letters (Ｈ Ｉ Ｍ Ａ) and the
    mathematical "font" letters (𝓕𝓪𝓷𝓬𝔂, 𝐁𝐨𝐥𝐝) read as their plain letters, which the code
    font can draw at a predictable width; direction controls are removed (they reverse the rest
    of the line); a line break becomes a space, and backticks ' so they can't close the code block;
    clipped to ``width`` columns when given. Text that shows nothing becomes MISSING."""
    s = " ".join((text or "").translate(_FULLWIDTH).splitlines())
    s = "".join(unicodedata.normalize("NFKC", ch) if 0x1D400 <= ord(ch) <= 0x1D7FF else ch for ch in s)
    s = _BIDI_CONTROLS.sub("", s).replace("`", "'").strip()
    if _shows_nothing(s):
        return MISSING
    return clip(s, width) if width is not None else s


def pad(text: str, width: int, *, right: bool = False) -> str:
    """ljust/rjust by display width instead of character count."""
    fill = " " * max(0, width - display_width(text))
    return fill + text if right else text + fill


def table(rows: Sequence[Sequence[object]], headers: Sequence[str] | None = None) -> str:
    """Monospace table in a code block, column widths fitted to content (by display width, so
    names in Chinese, Japanese, Korean or with emoji stay aligned). A sentence without rows: bare
    column heads look broken."""
    if not rows:
        return NO_ROWS
    data = [[str(c).replace("`", "'") for c in r] for r in rows]  # a ` would end the code block
    if headers:
        data.insert(0, list(headers))
    widths = [max(display_width(r[i]) for r in data if i < len(r)) for i in range(len(data[0]))]
    lines = [" ".join(pad(c, widths[i]) for i, c in enumerate(r)).rstrip() for r in data]
    if headers:
        lines.insert(1, " ".join("-" * w for w in widths))
    return "```\n" + "\n".join(lines) + "\n```"


def chunk_lines(lines: Sequence[str], limit: int = 4000) -> list[str]:
    """Split lines into strings under ``limit`` chars (embed description cap is 4096)."""
    out, cur = [], ""
    for line in lines:
        if len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        out.append(cur)
    return out or [""]


def chunk_blocks(blocks: Sequence[str], limit: int, sep: str = "\n\n") -> list[list[str]]:
    """The blocks in groups of at most ``limit`` chars each, joined with ``sep``: a list that's too long
    for one text is only divided between two blocks. A block that's too long by itself is cut after
    the last of its lines that fits."""
    out: list[list[str]] = []
    size = 0
    for block in blocks:
        if len(block) > limit:
            block = block[: limit + 1].rpartition("\n")[0] or block[:limit]
        if out and size + len(sep) + len(block) <= limit:
            out[-1].append(block)
            size += len(sep) + len(block)
        else:
            out.append([block])
            size = len(block)
    return out


async def guild_color(client, guild_id: int | None) -> discord.Color:
    if guild_id is None:
        return discord.Color(DEFAULT_EMBED_COLOR)
    chosen = (await client.db.get_guild_settings(guild_id))["embed_color"]
    return discord.Color(DEFAULT_EMBED_COLOR if chosen is None else chosen)  # black is 0


def maintenance_notice(client) -> str | None:
    """One-line notice while the Clash API is down (maintenance, not responding, or refusing the
    bot's key), else None."""
    collector = getattr(client, "collector", None)
    if not getattr(collector, "in_maintenance", False):
        return None
    since = collector.maintenance_since
    when = f" since {since:%H:%M} UTC" if since else ""
    if getattr(collector, "refused", False):
        return f"⚠️ Clash of Clans API has refused the bot's key{when}: data is paused and may be out of date"
    if getattr(collector, "outage", False):
        return f"⚠️ Clash of Clans API hasn't responded{when}: data is paused and may be out of date"
    return f"🛠️ Clash of Clans API maintenance{when}: data is paused and may be out of date"


NO_ANSWER = "⚠️ The Clash of Clans API didn't answer"
STORED_NOTICE = f"{NO_ANSWER}: shown from the bot's records"


def data_fresh(client, *loops: str) -> bool:
    """Whether the bot's stored data from these collector loops is current (see
    ``Collector.fresh_for``): summaries, boards and reminders wait for it after the API or the bot was
    down."""
    collector = getattr(client, "collector", None)
    fresh_for = getattr(collector, "fresh_for", None)
    if fresh_for is not None:
        return bool(fresh_for(*loops))
    return bool(getattr(collector, "fresh", True))


def stored_notice(client, stored: bool) -> str | None:
    """The notice for a page: the API's maintenance or outage, else, for a page shown from the
    bot's records because a read just failed, :data:`STORED_NOTICE`."""
    return maintenance_notice(client) or (STORED_NOTICE if stored else None)


def saved_line(client, at: datetime | str) -> str:
    """The first line of a page with what was saved at some time because the game can't be asked. While
    :func:`maintenance_notice` stands above it, that already says why."""
    why = "" if maintenance_notice(client) else "The Clash of Clans API couldn't be reached. "
    return f"-# {why}Saved data from {ts(at)}."


async def make_embed(client, guild_id: int | None, **kwargs) -> discord.Embed:
    kwargs.setdefault("color", await guild_color(client, guild_id))
    embed = discord.Embed(**kwargs)
    notice = maintenance_notice(client)
    if notice:
        embed.set_author(name=notice)
    return embed


def duration(seconds: float) -> str:
    """'1h 12m', '45m', '3d 2h'."""
    minutes = max(0, int(seconds // 60))
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if mins or not parts:
        parts.append(f"{mins}m")
    return " ".join(parts[:2])
