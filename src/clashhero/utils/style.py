"""ClashHero's visual style for Discord messages. Use these helpers so every command looks alike.

Conventions:
- **Chips** are short inline-code boxes for numbers (`` `10/14` ``, `` ` 78%` ``). Pad them to a
  fixed width within a block so columns line up (``chip(value, width)``).
- **Blocks** are a bold header line (with an icon), compact rows underneath, and an optional
  summary line starting with an icon: ``⚔️ 7/7 wars · 21★ · 700%``.
- **Tables** use ``_war_embeds.phone_table``: a code block with a short uppercase header, whose lines
  fit a phone.
- **Results**: ``ok_embed`` (green, ✅) and ``fail_embed`` (red, ❌) for one-line confirmations
  and errors. Keep the text short; put details in fields.
- Separate facts with `` · ``. Use star icons (``_log_embeds.war_stars``) outside code blocks.
- Game icons over plain text: ``ICONS`` resolves to the game's app emojis once uploaded.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

import discord

from clashhero.constants import DEFAULT_EMBED_COLOR
from clashhero.utils.fmt import display_width, pad

CRIMSON = discord.Color(0xC9262B)
GOLD = discord.Color(DEFAULT_EMBED_COLOR)
SUCCESS = discord.Color(0x2EAD62)
FAILURE = discord.Color(0xD83A3A)

SEP = " · "

# Category icons: the game's own icon (an app emoji) when it's uploaded, else a standard emoji.
# Looked up when used, since the app's emojis load after startup.
_ICON_FALLBACKS = {
    "elixir": "🟣",
    "dark": "⚫",
    "heroes": "👑",
    "pets": "🐾",
    "equipment": "🛡️",
    "sieges": "🪵",
    "spells": "✨",
    "squads": "👥",
    "troops": "🟣",
    "war": "⚔️",
    "cwl": "🏆",
    "legend": "🏅",
    "defense": "🛡️",
    "capital": "🏰",
    "games": "🎯",
    "time": "⏱️",
    "trophy": "🏆",
    "clan": "🏰",
    "super_troops": "💪",
    "rushed": "⚠️",
    "warning": "⚠️",
    "done": "✅",
    "not_done": "❌",
    "lock": "🔒",
}
_GAME_ICONS = {
    "elixir": "res_elixir",
    "dark": "res_dark_elixir",
    "heroes": "ui_heroes",
    "pets": "ui_pets",
    "equipment": "ui_equipment",
    "sieges": "ui_donate_sieges",
    "spells": "ui_donate_spells",
    "squads": "ui_donate_troops",
    "troops": "ui_donate_troops",
    "war": "ui_sword",
    "cwl": "ui_cwl_star",
    "legend": "lt_legend_league_i",
    "defense": "ui_shield",
    "capital": "res_capital_gold",
    "games": "ui_clan_games",
    "time": "ui_stopwatch",
    "trophy": "res_trophy",
    "clan": "ui_castle",
    "super_troops": "super_barbarian",
}


class _Icons(Mapping[str, str]):
    def __getitem__(self, key: str) -> str:
        from clashhero.services.emojis import EMOJIS

        game = _GAME_ICONS.get(key)
        return (EMOJIS.get(game) if game else "") or _ICON_FALLBACKS[key]

    def __iter__(self) -> Iterator[str]:
        return iter(_ICON_FALLBACKS)

    def __len__(self) -> int:
        return len(_ICON_FALLBACKS)


ICONS: Mapping[str, str] = _Icons()


def chip(value: object, width: int | None = None, *, right: bool = True) -> str:
    """An inline-code chip, optionally padded to ``width`` columns (right-aligned by default)."""
    text = str(value).replace("`", "'")
    if width is not None:
        text = pad(text, width, right=right)
    return f"`{text}`"


def chip_width(values: Iterable[object]) -> int:
    """Width that fits every value, for padding a column of chips."""
    return max((display_width(str(v)) for v in values), default=0)


def stars(n: int | None, total: int = 3) -> str:
    n = max(0, min(total, n or 0))
    return "★" * n + "☆" * (total - n)


def header(title: str, icon: str | None = None, extra: str | None = None) -> str:
    """Bold block header: ``🏆 **Nov 2026** (#15, TH18)``."""
    icon_txt = f"{ICONS.get(icon, icon)} " if icon else ""
    extra_txt = f" {extra}" if extra else ""
    return f"{icon_txt}**{title}**{extra_txt}"


def summary(icon: str, *parts: object) -> str:
    """Summary line under a block: ``⚔️ 7/7 wars · 21★ · 700%``."""
    return f"{ICONS.get(icon, icon)} " + SEP.join(str(p) for p in parts if p not in (None, ""))


def bar(fraction: float, width: int = 12) -> str:
    """Progress bar like ``▰▰▰▰▱▱▱▱``."""
    filled = round(max(0.0, min(1.0, fraction)) * width)
    return "▰" * filled + "▱" * (width - filled)


def grid(cells: Sequence[str], per_row: int = 3) -> list[str]:
    """Lay chips out ``per_row`` to a line."""
    return [" ".join(cells[i : i + per_row]) for i in range(0, len(cells), per_row)]


MAX_MESSAGE_EMBEDS = 10
MAX_MESSAGE_CHARS = 5800  # Discord allows 6000 characters over all of a message's embeds
LIST_CHUNK = 4000  # an embed description holds 4096


def embed_pages(embeds: Sequence[discord.Embed]) -> list[list[discord.Embed]]:
    """Embeds split into messages within Discord's limits (10 embeds, 6000 characters)."""
    pages: list[list[discord.Embed]] = [[]]
    size = 0
    for e in embeds:
        if pages[-1] and (len(pages[-1]) == MAX_MESSAGE_EMBEDS or size + len(e) > MAX_MESSAGE_CHARS):
            pages.append([])
            size = 0
        pages[-1].append(e)
        size += len(e)
    return pages


def list_embeds(
    title: str,
    lines: Sequence[str],
    *,
    color: discord.Color | None = None,
    empty: str = "Nothing here yet.",
    notes: Collection[str] = (),
    limit: int = LIST_CHUNK,
) -> list[discord.Embed]:
    """A list as embeds of whole lines, never cut mid-line or silently shortened: one embed when
    it fits, else "Title (1/3)", "Title (2/3)", ... ``notes``: lines above the list, set apart from
    it. Send them with ``_base.send_embeds``."""
    if not lines:
        return [discord.Embed(title=title, description=empty, color=color)]
    if notes:
        lines = [*notes, "", *lines]
    chunks, cur = [], ""
    for line in lines:
        line = line if len(line) <= limit else line[: limit - 1] + "…"
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    chunks.append(cur)
    if len(chunks) == 1:
        return [discord.Embed(title=title, description=chunks[0], color=color)]
    n = len(chunks)
    return [
        discord.Embed(title=f"{title} ({i}/{n})", description=c, color=color) for i, c in enumerate(chunks, 1)
    ]


def ok_embed(text: str, *, title: str | None = None) -> discord.Embed:
    return discord.Embed(title=title, description=f"✅ {text}", color=SUCCESS)


def fail_embed(text: str, *, title: str | None = None) -> discord.Embed:
    return discord.Embed(title=title, description=f"❌ {text}", color=FAILURE)
