"""Player/clan tag helpers."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

# Tags in the game are about 10 characters long at most: 15 leaves them room to grow.
_VALID = re.compile(r"^#[0289PYLQGRJCUV]{3,15}$")

# The game's own links, which people share instead of a tag. Two kinds of them have a tag inside.
_LINK = re.compile(r"https?://link\.clashofclans\.com/[^\s<>()|,;]*", re.IGNORECASE)
_LINKS_TO = {"openclanprofile": "clan", "openplayerprofile": "player"}


def normalize_tag(raw: str) -> str:
    """Uppercase, strip whitespace, ensure leading '#', and map the letter O to zero."""
    tag = raw.strip().upper().replace("O", "0").lstrip("#")
    return f"#{tag}"


def is_valid_tag(tag: str) -> bool:
    return bool(_VALID.match(normalize_tag(tag)))


def linked_tag(raw: str) -> tuple[str, str] | None:
    """("clan" or "player", its tag) when ``raw`` is the game's own link to one, else None."""
    link = raw.strip().strip("<>")
    if not _LINK.fullmatch(link):
        return None
    typed = parse_qs(urlsplit(link.replace("#", "%23")).query)
    kind = _LINKS_TO.get(typed.get("action", [""])[0].lower())
    tag = normalize_tag(typed.get("tag", [""])[0])
    return (kind, tag) if kind and is_valid_tag(tag) else None


def player_links_to_tags(text: str) -> str:
    """``text``, a list of players, with the tag in place of every link to a player. Of the game's other
    links only the address is left, as the tag in a clan's link would be taken for a player's."""

    def read(link: re.Match[str]) -> str:
        kind, tag = linked_tag(link[0]) or (None, "")
        return f" {tag} " if kind == "player" else link[0].partition("?")[0]

    return _LINK.sub(read, text)
