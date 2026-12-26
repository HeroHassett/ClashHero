"""The account switcher shared by every reply that can show one of a user's other linked
accounts (/player, /legends day, ...): each account with its Town Hall icon, name and tag, the
one shown ticked, as the game lists accounts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import discord

from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import clip

MAX_OPTIONS = 25  # Discord's limit for a select menu


def shown_now(start: int, shown: int, total: int) -> str:
    """What the option that turns a menu's page says: which of its ``total`` entries the page shows,
    ``shown`` of them after the first ``start``."""
    first, last = start + 1, start + shown
    return f"Shown now: {last if first == last else f'{first} to {last}'} of {total}"


def th_emoji(town_hall: int | None) -> discord.PartialEmoji | None:
    """The Town Hall's game icon as a select/button emoji, or None until it's uploaded."""
    raw = EMOJIS.town_hall(town_hall) if town_hall else ""
    emoji = discord.PartialEmoji.from_str(raw) if raw else None
    return emoji if emoji is not None and emoji.id else None


def _get(row: Mapping[str, Any] | Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def account_options(accounts: Sequence[Mapping[str, Any]], current: str | None) -> list[discord.SelectOption]:
    """Select options for linked accounts (rows with ``player_tag``, ``name``, ``town_hall``):
    the name as the label, the tag (and Town Hall, until its icon is uploaded) as the
    description, the Town Hall icon, and ``current`` ticked. Without a name the tag is the label
    alone. At most 25, always keeping ``current``."""
    rows = list(accounts)
    if len(rows) > MAX_OPTIONS:
        shown = rows[:MAX_OPTIONS]
        if current and all(_get(r, "player_tag") != current for r in shown):
            extra = next((r for r in rows if _get(r, "player_tag") == current), None)
            if extra is not None:
                shown[-1] = extra
        rows = shown
    options = []
    for r in rows:
        tag, name, th = _get(r, "player_tag"), _get(r, "name"), _get(r, "town_hall")
        emoji = th_emoji(th)
        label = clip(name or tag, 100)
        details = [tag] if label != tag else []
        if th and emoji is None:
            details.append(f"TH{th}")
        options.append(
            discord.SelectOption(
                label=label,
                value=tag,
                description=" · ".join(details) or None,
                emoji=emoji,
                default=tag == current,
            )
        )
    return options
