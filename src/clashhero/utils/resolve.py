"""Turn user input into clan/player tags, plus autocomplete helpers.

Clan input accepts a tag, an alias, or nothing (falls back to the channel's default clan, then
to the server's only clan); with a ``user`` instead, the clan their linked accounts are in.
Player input accepts a tag, a player's name, an @mention (that
user's default account), or nothing (the caller's default linked account); commands also have a
separate ``user`` option. Wherever a tag is taken, so is the game's own link to that clan or player.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import coc
import discord
from discord import app_commands

from clashhero.utils.fmt import clip, name_and_tag, shown_name, typed_text
from clashhero.utils.tags import is_valid_tag, linked_tag, normalize_tag

PLAYER_CLAN_TIMEOUT = 2.0  # a command must answer within 3 seconds


class ResolveError(app_commands.AppCommandError):
    pass


class RoundNotLoaded(ResolveError):
    """The clan is in that CWL round, but the game didn't answer for it."""


class PickClan(ResolveError):
    """No clan was typed, and the server has several to pick from (``cogs/_which_clan.py`` offers them)."""


class WrongKind(ResolveError):
    """A link to a player where a clan belongs, or the other way round."""

    def __init__(self, tag: str, kind: str, wanted: str) -> None:
        super().__init__(f"That link leads to a {kind}, not a {wanted}. {give_tag(wanted)}")
        self.tag, self.wanted = tag, wanted


def give_tag(kind: str) -> str:
    """What to do about a wrong tag, for the end of an answer."""
    return f"Give the {kind}'s tag (like `#2PP0JCCL`)."


def parse_tag(raw: str, kind: str = "player") -> str:
    """The tag somebody typed for a ``kind`` ("clan" or "player")."""
    linked, tag = linked_tag(raw) or (kind, normalize_tag(raw))
    if not is_valid_tag(tag):
        raise ResolveError(f"`{typed_text(raw)}` isn't a {kind} tag. {give_tag(kind)}")
    if linked != kind:
        raise WrongKind(tag, linked, kind)
    return tag


# To whoever asks for something of the server's clans before one is linked. Not everybody may link one.
NO_CLANS = "No clans are linked to this server yet. A manager can link one with `/setup clan`."

CLEAR_WORDS = frozenset({"none", "clear", "off", "-"})  # typed to take an option's value away again
_COLOR = re.compile(r"(?:#|0x)?([0-9a-f]{6})", re.IGNORECASE)


def is_clear(raw: str | None) -> bool:
    return raw is not None and raw.strip().lower() in CLEAR_WORDS


def parse_color(raw: str | None, otherwise: str) -> int | None:
    """A typed color code (``#FF8800``). None without one, or with a word that takes the color away
    again: ``otherwise`` says what is used then."""
    if not raw or is_clear(raw) or raw.strip().lower() == "default":
        return None
    code = _COLOR.fullmatch(raw.strip())
    if code is None:
        raise ResolveError(
            f"`{typed_text(raw)}` isn't a color code. Use one like `#FF8800`, or `none` for {otherwise}."
        )
    return int(code[1], 16)


_MENTION = re.compile(r"<@!?(\d{1,21})>")
MAX_NAME_MATCHES = 5  # players listed when a name matches several


def mentioned_user(raw: str) -> int | None:
    """The Discord user an @mention typed as a player is about, or None: it's something else."""
    mention = _MENTION.fullmatch(raw.strip())
    return int(mention[1]) if mention else None


def like_pattern(text: str) -> str:
    """``%text%`` for ``LIKE ? ESCAPE '\\'``, with ``%`` and ``_`` in ``text`` matched literally."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def tag_or_none(raw: str) -> str | None:
    """``raw`` as a player/clan tag when it is one (spaces inside are ignored) or the game's link to
    one, else None. Names made only of tag letters ("Lucy", "Guy") pass too: without a leading ``#``,
    look for a player of that name first (see ``resolve_player``)."""
    if linked := linked_tag(raw):
        return linked[1]
    tag = normalize_tag(re.sub(r"\s+", "", raw))
    return tag if is_valid_tag(tag) else None


async def channel_clan(interaction: discord.Interaction) -> str | None:
    """The default clan of the channel a command is used in. In a thread it's the thread's own, else that of
    the channel it's in."""
    here = getattr(interaction, "channel", None)
    for place in (interaction.channel_id, here.parent_id if isinstance(here, discord.Thread) else None):
        if place is not None and (tag := await interaction.client.db.get_channel_clan(place)):
            return tag
    return None


async def resolve_clan(
    interaction: discord.Interaction, raw: str | None, *, must_be_tracked: bool = True
) -> str:
    db = interaction.client.db
    gid = interaction.guild_id
    if raw:
        raw = raw.strip()
        if gid is not None:
            aliased = await db.clan_by_alias(gid, raw)
            if aliased:
                return aliased
        tag = parse_tag(raw, "clan")
        if must_be_tracked and gid is not None and tag not in await db.get_guild_clans(gid):
            raise ResolveError(f"`{tag}` isn't linked to this server. Use `/setup clan`.")
        return tag
    if tag := await channel_clan(interaction):
        return tag
    if gid is None:
        raise ResolveError("Pick a clan: type its tag in the `clan` option.")
    clans = await db.get_guild_clans(gid)
    if not clans:
        raise ResolveError(NO_CLANS)
    if len(clans) == 1:
        return clans[0]
    raise PickClan("Pick a clan (tag or alias). Tip: `/setup clan` can set a channel default.")


async def resolve_clan_for(
    interaction: discord.Interaction,
    raw: str | None,
    user: discord.abc.User | None = None,
    *,
    must_be_tracked: bool = True,
) -> str:
    """A command's clan from its ``clan`` option (as :func:`resolve_clan`) or its ``user``
    option: the clan that user's linked accounts are in, one linked to this server first (their
    main account's when it's there); for live views (``must_be_tracked=False``) any clan, so
    else the first clan one of their accounts is in, main account first."""
    if user is None:
        return await resolve_clan(interaction, raw, must_be_tracked=must_be_tracked)
    if raw:
        raise ResolveError("Pick a clan or a user, not both.")
    client = interaction.client
    links = await client.db.get_links(user.id)
    yours = user.id == interaction.user.id
    if not links:
        raise ResolveError(
            no_accounts(interaction, user.id, "Pick a clan, or use `/link create`.", "Pick a clan instead.")
        )
    clans = [r["clan_tag"] for r in links if r["clan_tag"]]
    if not clans:  # their accounts haven't been looked at yet: ask the game about the main one
        clan = await _player_clan(client, links[0]["player_tag"])
        clans = [clan] if clan else []
    gid = interaction.guild_id
    here = set(await client.db.get_guild_clans(gid)) if gid is not None else set()
    linked = [c for c in clans if c in here]
    if linked:
        return linked[0]
    whose = "your" if yours else f"{user.mention}'s"
    if must_be_tracked:
        raise ResolveError(f"None of {whose} linked accounts are in a clan linked to this server.")
    if clans:
        return clans[0]
    raise ResolveError(f"{'Your' if yours else whose} linked accounts aren't in a clan.")


async def _player_clan(client: Any, player_tag: str) -> str | None:
    """The player's clan from the game, or None (not in one, an API error, too slow to answer
    before the command must)."""
    try:
        player = await asyncio.wait_for(client.coc.get_player(player_tag), PLAYER_CLAN_TIMEOUT)
    except (coc.ClashOfClansException, TimeoutError):
        return None
    return getattr(getattr(player, "clan", None), "tag", None)


async def resolve_clans(interaction: discord.Interaction, raw: str | None) -> list[str]:
    """Space/comma separated tags or aliases, each clan once; empty means every clan in the server."""
    if not raw:
        clans = await interaction.client.db.get_guild_clans(interaction.guild_id)
        if not clans:
            raise ResolveError(NO_CLANS)
        return clans
    parts = [p for p in raw.replace(",", " ").split() if p]
    return list(dict.fromkeys([await resolve_clan(interaction, p) for p in parts]))


def no_accounts(interaction: discord.Interaction, user_id: int, yours: str, theirs: str = "") -> str:
    """The answer when ``user_id`` has no linked accounts, and what to do next: ``yours`` for people
    asking about themselves, ``theirs`` about somebody else, whose account isn't theirs to link."""
    if user_id == interaction.user.id:
        return f"You have no linked accounts. {yours}"
    return f"<@{user_id}> has no linked accounts. {theirs}".rstrip()


async def _default_account(interaction: discord.Interaction, user_id: int) -> str:
    tags = await interaction.client.db.get_linked_tags(user_id)
    if not tags:
        yours, theirs = "Give a player tag or use `/link create`.", "Give a player tag instead."
        raise ResolveError(no_accounts(interaction, user_id, yours, theirs))
    return tags[0]


async def _name_matches(
    interaction: discord.Interaction, name: str, user_id: int | None, own_first: bool
) -> list[tuple[str, str]]:
    """(tag, name) of the players called ``name`` (any case): the user's (or the caller's) linked
    accounts and, with no user given, the server's clan members (``own_first``: those only when none
    of the accounts is called that)."""
    db = interaction.client.db
    wanted = name.casefold()
    links = await db.get_links(user_id or interaction.user.id)
    matches = [(r["player_tag"], r["name"]) for r in links if (r["name"] or "").casefold() == wanted]
    if not (matches and own_first) and user_id is None and interaction.guild_id is not None:
        rows = await db.fetchall(
            "SELECT player_tag, name FROM players WHERE clan_tag IN "
            "(SELECT clan_tag FROM guild_clans WHERE guild_id = ?) AND name = ? COLLATE NOCASE "
            "ORDER BY trophies DESC LIMIT ?",
            (interaction.guild_id, name, MAX_NAME_MATCHES + 1),
        )
        mine = {tag for tag, _ in matches}
        matches += [(r["player_tag"], r["name"]) for r in rows if r["player_tag"] not in mine]
    return matches


async def _tag_for_name(
    interaction: discord.Interaction, name: str, user_id: int | None, own_first: bool
) -> str:
    """The tag of the player called ``name`` (see ``_name_matches``). Text that could also be a
    tag ("Lucy") is read as one when no player has that name."""
    matches = await _name_matches(interaction, name, user_id, own_first)
    if len(matches) == 1:
        return matches[0][0]
    if matches:
        listed = ", ".join(f"`{tag}`" for tag, _ in matches[:MAX_NAME_MATCHES])
        raise ResolveError(f"Several players are called that ({listed}). Give the tag instead.")
    tag = tag_or_none(name)
    if tag is not None:
        return tag
    shown = discord.utils.escape_markdown(clip(name, 40))
    raise ResolveError(
        f"**{shown}** isn't a player tag, and no linked account or clan member here has that name. "
        "Give the tag (like `#2PP0JCCL`)."
    )


async def resolve_player(
    interaction: discord.Interaction,
    raw: str | None,
    user: discord.abc.User | None = None,
    *,
    own_first: bool = True,
) -> str:
    """A player tag from a tag, a player's name or an @mention (that user's default account);
    with nothing given, ``user``'s (or the caller's) default account. Given both a player and a
    user, the player must be one of that user's accounts. ``own_first``: a name the caller shares
    with a clan member means the caller's account; otherwise it's refused, as either can be meant."""
    raw = (raw or "").strip()
    if not raw:
        return await _default_account(interaction, (user or interaction.user).id)
    mention = _MENTION.fullmatch(raw)
    if mention:
        user_id = int(mention[1])
        if user is not None and user.id != user_id:
            raise ResolveError("Pick a player or a user, not two different users.")
        return await _default_account(interaction, user_id)
    if raw.startswith("#"):
        tag = tag_or_none(raw) or parse_tag(raw)
    elif linked_tag(raw):
        tag = parse_tag(raw)
    else:  # a name first: "Lucy" or "Guy" are also valid tags
        tag = await _tag_for_name(interaction, raw, user.id if user else None, own_first)
    if user is not None and tag not in await interaction.client.db.get_linked_tags(user.id):
        raise ResolveError(  # while Discord asks for suggestions, only the user's id is known
            f"`{tag}` isn't linked to <@{user.id}>. Give a player or a user, not both "
            "(the user shows their default account)."
        )
    return tag


async def resolve_typed_player(interaction: discord.Interaction, raw: str, *, own_first: bool = False) -> str:
    """A player's tag or name, for the commands that change a link. There an @mention or an empty
    text can't stand for somebody's default account, as it does in :func:`resolve_player`, and a
    name the caller shares with a clan member is refused, unless only the caller's account can be
    meant (``own_first``)."""
    if not raw.strip() or _MENTION.fullmatch(raw.strip()):
        return parse_tag(raw)  # refused as what it is: no tag
    return await resolve_player(interaction, raw, own_first=own_first)


async def resolve_user_tags(interaction: discord.Interaction, user: discord.abc.User) -> list[str]:
    return await interaction.client.db.get_linked_tags(user.id)


# ------------------------------------------------------------------ autocomplete


def _clan_label(row: Any) -> str:
    """``Alpha (#2PP0) [AH1]``: a clan of the server in a list of suggestions, with its alias."""
    who = name_and_tag(row["name"], row["clan_tag"], escape=False)
    return f"{who} [{row['alias']}]" if row["alias"] else who


async def clan_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    rows = await interaction.client.db.get_guild_clan_rows(interaction.guild_id)
    cur = current.lower()
    out = []
    for r in rows:
        label = _clan_label(r)
        if cur in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=r["alias"] or r["clan_tag"]))
    return out[:25]


async def clans_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """For options taking several clans ("AH1 AH2" or "#TAG, #TAG"): completes the last word,
    keeping what's already typed and leaving out clans already in the list."""
    rows = await interaction.client.db.get_guild_clan_rows(interaction.guild_id)
    words = current.replace(",", " ").split()
    typed = "" if current.endswith((" ", ",")) or not words else words[-1]
    done = words[:-1] if typed else words
    used = {w.lower() for w in done}
    prefix = " ".join(done)
    out = []
    for r in rows:
        key = r["alias"] or r["clan_tag"]
        if key.lower() in used or r["clan_tag"].lower() in used:
            continue
        label = _clan_label(r)
        if typed.lower() in label.lower():
            value = f"{prefix} {key}" if prefix else key
            name = f"{prefix} + {label}" if prefix else label
            out.append(app_commands.Choice(name=name[:100], value=value[:100]))
    return out[:25]


def player_choice_label(name: str | None, town_hall: int | None, tag: str) -> str:
    """``Name (TH18, #TAG)`` for an autocomplete choice (``Name (#TAG)`` when the Town Hall isn't
    known, the tag alone without a name to show), at most 100 characters."""
    facts = f"TH{town_hall}, {tag}" if town_hall else tag
    suffix = f" ({facts})"
    shown = shown_name(name, "")
    return f"{clip(shown, 100 - len(suffix))}{suffix}" if shown else tag


def _choices_from(rows: Any, typed: str, seen: set[str]) -> list[app_commands.Choice[str]]:
    out = []
    for r in rows:
        tag = r["player_tag"]
        label = player_choice_label(r["name"], r["town_hall"], tag)
        if tag not in seen and typed in label.casefold():
            seen.add(tag)
            out.append(app_commands.Choice(name=label, value=tag))
    return out


async def _members_matching(
    interaction: discord.Interaction, current: str, *, unlinked: bool = False
) -> list[Any]:
    """Members of this server's clans with ``current`` in their name or tag, by name (``unlinked``:
    only those nobody has linked). Nobody in a direct message."""
    if interaction.guild_id is None:
        return []
    typed = current.strip()
    return await interaction.client.db.fetchall(
        "SELECT player_tag, name, town_hall FROM players WHERE clan_tag IN "
        "(SELECT clan_tag FROM guild_clans WHERE guild_id = ?) AND "
        "(name LIKE ? ESCAPE '\\' OR player_tag LIKE ? ESCAPE '\\') "
        + ("AND player_tag NOT IN (SELECT player_tag FROM player_links) " if unlinked else "")
        + "ORDER BY name LIMIT 50",
        (interaction.guild_id, like_pattern(typed), like_pattern(typed.upper())),
    )


async def player_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """The accounts of the user picked in the command's ``user`` option (only theirs), else the
    caller's linked accounts first, then members of the server's clans."""
    db = interaction.client.db
    typed = current.strip().casefold()
    chosen = getattr(getattr(interaction, "namespace", None), "user", None)
    chosen_id = getattr(chosen, "id", None)
    seen: set[str] = set()
    out = _choices_from(await db.get_links(chosen_id or interaction.user.id), typed, seen)
    if chosen_id is not None:
        return out[:25]
    if len(out) < 25:
        out += _choices_from(await _members_matching(interaction, current), typed, seen)
    return out[:25]


async def linked_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Only the caller's linked accounts (for /link default and /link delete)."""
    rows = await interaction.client.db.get_links(interaction.user.id)
    return _choices_from(rows, current.strip().casefold(), set())[:25]


async def to_link_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """For /link create: members of this server's clans whom nobody has linked yet."""
    rows = await _members_matching(interaction, current, unlinked=True)
    return _choices_from(rows, current.strip().casefold(), set())[:25]


async def to_verify_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """For /verify: the caller's accounts that aren't verified yet, then the members of this
    server's clans, also those somebody else has linked: that's how their owner takes them back."""
    typed = current.strip().casefold()
    mine = await interaction.client.db.get_links(interaction.user.id)
    seen = {r["player_tag"] for r in mine if r["verified"]}
    out = _choices_from(mine, typed, seen)
    out += _choices_from(await _members_matching(interaction, current), typed, seen)
    return out[:25]
