"""Pure embed builders for log feeds. They take plain values/rows and never touch the DB,
so they're easy to test. Colors may be overridden per subscription by outbox.send_clan_log."""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.utils import escape_markdown

from clashhero.cogs._info_embeds import rush_report, unit_levels
from clashhero.constants import CLAN_TYPE_LABELS, ROLE_RANK, WAR_FREQUENCY_LABELS
from clashhero.repos.capital import GAMES_GOAL, RAID_ATTACKS
from clashhero.repos.war import WarSummary, attacks_per
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import (
    MISSING,
    chunk_lines,
    clan_link,
    duration,
    name_and_tag,
    plain_text,
    player_link,
    role_name,
    shown_name,
    ts,
)
from clashhero.utils.ranked import league_name, tier_number
from clashhero.utils.seasons import day_range
from clashhero.utils.style import ICONS

GREEN = discord.Color.green()
RED = discord.Color.red()
BLUE = discord.Color.blue()
GOLD = discord.Color.gold()
GREY = discord.Color.light_grey()

ATTRIBUTE_LABELS = {
    "level": "Clan level",
    "war_league": "War League",
    "capital_league": "Capital League",
    "capital_hall": "Capital Hall",
}


SETTING_LABELS = {
    "description": "Description",
    "type": "Clan type",
    "required_town_hall": "Required Town Hall",
    "required_trophies": "Required trophies",
    "required_builder_trophies": "Required Builder Base trophies",
    "war_frequency": "War frequency",
    "public_war_log": "Public war log",
    "family_friendly": "Family friendly",
    "location": "Location",
    "chat_language": "Chat language",
    "labels": "Labels",
}
# Display order for unit kinds inside a player's upgrade list.
UNIT_KIND_ORDER = {"Hero": 0, "Equipment": 1, "Pet": 2, "Troop": 3, "Squad": 4, "Siege": 5, "Spell": 6}

# (kind, unit name, old level or None if newly unlocked, new level)
UnitChange = tuple[str, str, int | None, int]


def _get(row: Mapping[str, Any] | None, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


FIELD_CHARS = 1024  # Discord's limit for a field value
DESCRIPTION_CHARS = 4000  # an embed description holds 4,096
EMBED_CHARS = 5800  # an embed holds 6,000 characters in all; keep a margin
EMBED_FIELDS = 25
_MORE_ROOM = 24  # room kept for a "… and 123 more" line

NOBODY: Mapping[str, datetime] = {}  # no player whose changes were found late

Section = tuple[str, Sequence[str]]  # (field name, lines)
CONTINUED = "\u200b"  # a blank field name: a list going on in the next field reads as one list


def _fits(e: discord.Embed) -> bool:
    return len(e) <= EMBED_CHARS and len(e.fields) <= EMBED_FIELDS and len(e.description or "") <= 4096


def _add_sections(e: discord.Embed, sections: Sequence[Section], *, inline: bool = False) -> discord.Embed:
    """Each section as fields of whole lines, going on in blank-named fields when one field
    isn't enough."""
    for name, lines in sections:
        for i, chunk in enumerate(chunk_lines(lines, FIELD_CHARS)):
            e.add_field(name=name if i == 0 else CONTINUED, value=chunk.rstrip("\n"), inline=inline)
    return e


def _add_sections_within(e: discord.Embed, sections: Sequence[Section], *, inline: bool = False) -> None:
    """Like ``_add_sections``, but stopping at Discord's limits: the lines that don't fit are
    counted ("… and 12 more") at the end of their section."""
    for name, lines in sections:
        shown = 0
        for i, chunk in enumerate(chunk_lines(lines, FIELD_CHARS - _MORE_ROOM)):
            field_name = name if i == 0 else CONTINUED
            value = chunk.rstrip("\n")
            room = EMBED_CHARS - len(e) - len(field_name) - _MORE_ROOM
            if len(e.fields) >= EMBED_FIELDS - 1 or len(value) > room:
                break
            e.add_field(name=field_name, value=value, inline=inline)
            shown += value.count("\n") + 1
        rest = len(lines) - shown
        if rest and shown:
            last = e.fields[-1]
            e.set_field_at(
                len(e.fields) - 1, name=last.name, value=f"{last.value}\n… and {rest} more", inline=inline
            )
        elif rest and len(e.fields) < EMBED_FIELDS and len(e) + len(name) + _MORE_ROOM <= EMBED_CHARS:
            e.add_field(name=name, value=f"{rest} not shown", inline=inline)


def _fitted(
    build: Callable[[], discord.Embed], variants: Sequence[Sequence[Section]], *, inline: bool = False
):
    """``build()`` with the first variant of sections that fits Discord's limits whole (each
    variant shorter than the one before, e.g. names without links); the last one cut to fit,
    counting what's left out, when none does."""
    for sections in variants:
        e = _add_sections(build(), sections, inline=inline)
        if _fits(e):
            return e
    e = build()
    _add_sections_within(e, variants[-1], inline=inline)
    return e


def _described(build: Callable[[], discord.Embed], variants: Sequence[Sequence[str]], name: str = CONTINUED):
    """``build()`` with the first variant of lines that fits the description. If none does, the first
    that fits with its overflow in fields after it (named ``name``), which leaves a gap in the list; the
    last variant cut to fit when none does."""
    whole = [v for v in variants if len(chunk_lines(v, DESCRIPTION_CHARS)) == 1]
    for lines in [*whole, *variants]:
        e = build()
        head = chunk_lines(lines, DESCRIPTION_CHARS)
        e.description = head[0].rstrip("\n")
        rest = lines[e.description.count("\n") + 1 :] if lines else []
        _add_sections(e, [(name, rest)] if rest else [])
        if _fits(e):
            return e
    e = build()
    lines = variants[-1]
    head = chunk_lines(lines, DESCRIPTION_CHARS - _MORE_ROOM)
    e.description = head[0].rstrip("\n")
    rest = lines[e.description.count("\n") + 1 :]
    if rest:
        _add_sections_within(e, [(name, rest)])
    return e


def _arrow(direction: str, color: str = "") -> str:
    """The bot's coloured arrow emoji (green ▲, red ▼, or blue ▲), else the plain character."""
    name = f"ui_arrow_{direction}" + (f"_{color}" if color else "")
    return EMOJIS.get(name, "▲" if direction == "up" else "▼")


arrow = _arrow  # public: other embed modules colour their arrows the same way


def result_arrow(result: str | None) -> str:
    """A war's result: green up for a win, red down for a loss, a light dash for a draw (nothing when
    it isn't known)."""
    if result == "tie":
        return EMOJIS.get("ui_draw", "➖")
    return arrow("up") if result == "win" else arrow("down") if result == "lose" else ""


def th_icon(level: int | None) -> str:
    """The Town Hall's game icon, else "TH18"; empty when unknown."""
    if not level:
        return ""
    return EMOJIS.town_hall(level) or f"TH{level}"


def player_ref(name: str | None, tag: str, linked: bool = True) -> str:
    """The player's name (their tag, when it shows nothing) as a link to their in-game profile."""
    shown = escape_markdown(shown_name(name, tag))
    return f"[{shown}]({player_link(tag)})" if linked else shown


def same_names(players: Iterable[tuple[str | None, str | None]]) -> set[str]:
    """The tags of those of a list's players (name, tag) who share their name with another one of them."""
    tags = defaultdict(set)
    for name, tag in players:
        if tag:
            tags[shown_name(name, tag)].add(tag)
    return {tag for group in tags.values() if len(group) > 1 for tag in group}


# How a list of players is written, in the order in which it's tried until it fits: (names as links, icons).
LIST_STYLES = ((True, True), (False, True), (False, False))


def _list_line(
    name: str | None,
    tag: str | None,
    town_hall: int | None,
    linked: bool,
    icons: bool,
    twice: Collection[str | None],
) -> str:
    """A player in a list: Town Hall icon and name, with the tag behind it if it's in ``twice``."""
    who = player_ref(name, tag or MISSING, linked and bool(tag)) + (f" ({tag})" if tag in twice else "")
    return " ".join(x for x in (th_icon(town_hall) if icons else "", who) if x)


def _in_one_piece(head: Sequence[str], sections: Iterable[Section]) -> list[str]:
    """``head``, then each section (heading, lines) after a gap: the lines of a post's description."""
    out = list(head)
    for heading, lines in sections:
        if lines:
            out += [*([""] if out else []), heading, *lines]
    return out


def war_stars(stars: int, new: int | None = None) -> str:
    """Three star icons: silver for stars an earlier attack already took, gold for new ones,
    empty for the rest (all gold when ``new`` isn't known)."""
    stars = max(0, min(3, stars))
    new = stars if new is None else max(0, min(stars, new))
    old_star = EMOJIS.get("ui_star_old", "★")
    new_star = EMOJIS.get("ui_star_new", "★")
    empty = EMOJIS.get("ui_star_empty", "☆")
    return old_star * (stars - new) + new_star * new + empty * (3 - stars)


def star_icon() -> str:
    return EMOJIS.get("ui_war_star", "★")


def clan_author(e: discord.Embed, name: str | None, tag: str | None, badge_url: str | None) -> discord.Embed:
    """The clan as the embed's author line: its badge beside its name, linked to it in game."""
    if name or tag:
        e.set_author(name=name or tag or "", url=clan_link(tag) if tag else None, icon_url=badge_url or None)
    return e


def profile_view(tag: str) -> discord.ui.View:
    """Link-only view with a "Profile" button that opens the player in game. Link buttons need
    no persistence, so this can be attached to any log post."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Profile", style=discord.ButtonStyle.link, url=player_link(tag)))
    return view


# ------------------------------------------------------------------ clan / members


# War and capital leagues (they share names) lowest first, for telling a promotion from a drop.
CLAN_LEAGUES = (
    "Unranked",
    *(
        f"{metal} League {n}"
        for metal in ("Bronze", "Silver", "Gold", "Crystal", "Master", "Champion", "Titan")
        for n in ("III", "II", "I")
    ),
    "Legend League",
)
LEAGUE_ATTRIBUTES = ("war_league", "capital_league")


def _league_icon(attribute: str, name: Any) -> str:
    """The badge of a war or capital league ("" for other attributes or when not uploaded)."""
    if not name or attribute not in LEAGUE_ATTRIBUTES:
        return ""
    return EMOJIS.war_league(str(name)) if attribute == "war_league" else EMOJIS.capital_league(str(name))


def clan_attribute_embed(
    clan_name: str,
    clan_tag: str,
    attribute: str,
    old: Any,
    new: Any,
    *,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """A clan milestone (level, war or capital league, Capital Hall): the clan as the author,
    what it is now with an up or down arrow, and what it was."""
    label = ATTRIBUTE_LABELS.get(attribute, attribute)
    if isinstance(old, int) and isinstance(new, int):
        up = new > old
    elif attribute in LEAGUE_ATTRIBUTES and old in CLAN_LEAGUES and new in CLAN_LEAGUES:
        up = CLAN_LEAGUES.index(new) > CLAN_LEAGUES.index(old)
    else:
        up = None
    arrow = "" if up is None else _arrow("up" if up else "down")
    icon_new, icon_old = _league_icon(attribute, new), _league_icon(attribute, old)
    value_new = f"{new:,}" if isinstance(new, int) else str(new or MISSING)
    lines = [" ".join(x for x in (arrow, f"{label}:", icon_new, f"**{value_new}**") if x)]
    if old not in (None, ""):  # a first value (nothing stored before) has nothing to compare
        value_old = f"{old:,}" if isinstance(old, int) else str(old)
        lines.append(" ".join(x for x in ("was", icon_old, value_old) if x))
    e = discord.Embed(description="\n".join(lines), color=GREEN if up else RED if up is False else GOLD)
    clan_author(e, clan_name, clan_tag, badge_url)
    e.timestamp = at
    return e


@dataclass(frozen=True)
class JoinStats:
    """What a join post shows beyond the clan's member list (from a fresh /players fetch)."""

    town_hall: int
    trophies: int
    league: str | None
    heroes: tuple[tuple[str, int], ...]  # (name, level), home village, in game order
    war_stars: int
    rushed: float | None  # % of levels missing vs the previous Town Hall's max; None if unknown


def join_stats(player: Any) -> JoinStats:
    """JoinStats from a coc.py Player (its raw payload when there is one)."""
    raw = getattr(player, "_raw_data", None)
    if isinstance(raw, dict):
        heroes = tuple(
            (h["name"], int(h.get("level") or 0))
            for h in raw.get("heroes") or []
            if h.get("name") and h.get("village", "home") == "home"
        )
    else:
        heroes = tuple((h.name, h.level) for h in getattr(player, "heroes", None) or [])
    try:
        overall = rush_report(unit_levels(player)).overall
        rushed = overall.percent if overall.total else None
    except Exception:  # unknown game data: leave it out rather than fail the post
        rushed = None
    return JoinStats(
        town_hall=player.town_hall or 0,
        trophies=player.trophies or 0,
        league=league_name(player),
        heroes=heroes,
        war_stars=player.war_stars or 0,
        rushed=rushed,
    )


def _icon_stat(icon: str, value: object, fallback: str) -> str:
    """``{icon}**18**``, or ``TH **18**`` when the icon isn't uploaded. Between icon and number is an
    invisible U+2060: without it a phone may end a line there, and the number stands alone on the next
    one. (Discord on a computer breaks the line there all the same.)"""
    return f"{icon}\u2060**{value}**" if icon else f"{fallback} **{value}**"


def _member_head(town_hall: int, league: str | None, trophies: int) -> list[str]:
    trophy = EMOJIS.league(league) or EMOJIS.get("res_trophy", "🏆")
    return [_icon_stat(EMOJIS.town_hall(town_hall), town_hall, "TH"), _icon_stat(trophy, f"{trophies:,}", "")]


def _member_embed(member: Any, lines: Sequence[str], color: discord.Color) -> discord.Embed:
    return player_embed(member.name, member.tag, lines, color)


def player_embed(name: str, tag: str, lines: Sequence[str], color: discord.Color) -> discord.Embed:
    """A post about one player: "Name (#TAG)" as the title, linked to their in-game profile."""
    return discord.Embed(
        title=_truncate(name_and_tag(name, tag), 256),
        url=player_link(tag),
        description="\n".join(x for x in lines if x),
        color=color,
    )


def _profile_line(town_hall: int | None, league: str | None, trophies: int | None) -> str:
    """Town Hall and trophies (None: left out) with their game icons, when the bot has the player's
    profile."""
    if not town_hall:
        return ""
    head = _member_head(town_hall, league, trophies or 0)
    return " ".join(head if trophies is not None else head[:1])


def _clan_footer(e: discord.Embed, text: str, badge_url: str | None, at: datetime | None) -> discord.Embed:
    e.set_footer(text=text, icon_url=badge_url or None)
    e.timestamp = at
    return e


def some_time(since: datetime, at: datetime) -> str:
    """The small line about something found long after the read before (``since``): when it was."""
    style = "t" if at - since < timedelta(hours=20) else "f"
    return f"-# Some time between {ts(since, style)} and {ts(at, style)}"


def found_late(
    e: discord.Embed, since: datetime | None, at: datetime | None, *, top: bool = False
) -> discord.Embed:
    """Say in a post when it happened, if that may be long ago (None: it was minutes ago). The footer's time
    goes then: it's when the bot found out."""
    if since is not None and at is not None:
        note = some_time(since, at)
        parts = [note, e.description] if top else [e.description, note]
        e.description = ("\n\n" if top else "\n").join(x for x in parts if x)
        e.timestamp = None
    return e


def _late_ones(
    late: Mapping[str, datetime], tags: Iterable[str]
) -> tuple[datetime | None, Mapping[str, datetime]]:
    """Where a post about many players says so (``late``: since when, by player): once at the top, if it goes
    for all of them; else under each that it goes for, like a member who was away and is back."""
    if late and all(tag in late for tag in tags):
        return min(late.values()), {}
    return None, late


def member_join_embed(
    clan_name: str,
    member: Any,
    member_count: int,
    stats: JoinStats | None = None,
    *,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """Town Hall, trophies and hero levels; then war stars and rushed %. Without ``stats`` (the
    player couldn't be fetched) only what the clan's member list has."""
    if stats is None:
        lines = [" ".join(_member_head(member.town_hall, member.league, member.trophies))]
    else:
        head = _member_head(stats.town_hall, stats.league or member.league, stats.trophies)
        head += [_icon_stat(EMOJIS.unit(name), level, name) for name, level in stats.heroes]
        more = [_icon_stat(EMOJIS.get("ui_war_star", "⭐"), f"{stats.war_stars:,}", "War stars")]
        if stats.rushed is not None:
            percent = f"{stats.rushed:.2f}"
            clean = percent == "0.00"  # by the number people see
            more.append(
                f"{ICONS['done']} not rushed" if clean else f"{ICONS['rushed']} **{percent}%** rushed"
            )
        lines = [" ".join(head), " ".join(more)]
    e = _member_embed(member, lines, GREEN)
    return _clan_footer(e, f"Joined {shown_name(clan_name)} [{member_count}/50]", badge_url, at)


def member_leave_embed(
    clan_name: str,
    member: Any,
    member_count: int,
    donated: int = 0,
    received: int = 0,
    *,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """Town Hall, trophies, and troops donated ▲ / received ▼ in this clan this season."""
    castle = EMOJIS.get("ui_donate_troops", "🏰")
    line = _member_head(member.town_hall, member.league, member.trophies)
    given = _icon_stat(castle, f"{donated:,}", "")
    line.append(f"{given}\xa0{_arrow('up')} **{received:,}**\xa0{_arrow('down')}")
    e = _member_embed(member, [" ".join(line)], RED)
    return _clan_footer(e, f"Left {shown_name(clan_name)} [{member_count}/50]", badge_url, at)


def new_clan_text(new_clan_name: str | None, new_clan_tag: str, own_clan: bool) -> str:
    text = f"Joined {name_and_tag(new_clan_name, new_clan_tag, escape=False)}"
    return f"{text} · one of this server's clans" if own_clan else text


def with_new_clan(
    embed: discord.Embed, new_clan_name: str | None, new_clan_tag: str, own_clan: bool = False
) -> discord.Embed:
    """A posted leave, once we know where the player went: "Joined <clan>" under "Left <clan>"."""
    e = embed.copy()
    text = f"{e.footer.text or ''}\n{new_clan_text(new_clan_name, new_clan_tag, own_clan)}"
    e.set_footer(text=text.strip(), icon_url=e.footer.icon_url)
    return e


def clan_move_embed(
    name: str,
    tag: str,
    old_clan_name: str,
    new_clan_name: str | None,
    new_clan_tag: str,
    own_clan: bool = False,
    *,
    badge_url: str | None = None,
    at: datetime | None = None,
    since: datetime | None = None,
    brief: bool = False,
) -> discord.Embed:
    """Where a player went, when that can't go into their leave post any more. ``own_clan`` marks one of the
    server's clans. ``brief``: for a post about many (see MemberPost), all from the same clan."""
    shown = shown_name(new_clan_name, new_clan_tag)
    new = f"**[{escape_markdown(shown)}]({clan_link(new_clan_tag)})**"
    if shown != new_clan_tag:
        new += f" `{new_clan_tag}`"
    if brief:
        lines = [f"Now in {new}"]
    else:
        lines = [f"Left **{escape_markdown(shown_name(old_clan_name))}** · now in {new}"]
        if own_clan:
            lines.append(f"{_arrow('up')} That's one of this server's clans.")
    e = player_embed(name, tag, lines, GREEN if own_clan else GREY)
    return found_late(_clan_footer(e, old_clan_name, badge_url, at), since, at)


def role_change_embed(
    clan_name: str,
    name: str,
    tag: str,
    old: str | None,
    new: str | None,
    *,
    town_hall: int | None = None,
    trophies: int | None = None,
    league: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
    brief: bool = False,
) -> discord.Embed:
    """Laid out like the join and leave posts: the player (linked to their profile) as the title,
    the new role with the old one after it, their Town Hall and trophies when known, and the clan
    with its badge and the time in the footer. Green for a promotion, red for a demotion."""
    promoted = ROLE_RANK.get(new or "", 0) > ROLE_RANK.get(old or "", 0)
    words = f"{_arrow('up')} Promoted to" if promoted else f"{_arrow('down')} Demoted to"
    ctx = PlayerContext(town_hall, league, trophies or 0, clan_name, badge_url, at, brief=brief)
    line = _opening(ctx, words, f"**{role_name(new)}** · was {role_name(old)}")
    return _player_post(name, tag, [line], GREEN if promoted else RED, ctx)


@dataclass(frozen=True)
class PlayerContext:
    """What a player post shows besides the change itself: the player's stored Town Hall, league
    and trophies, and their clan (badge and name, in the footer)."""

    town_hall: int | None = None
    league: str | None = None
    trophies: int | None = None
    clan_name: str | None = None
    badge_url: str | None = None
    at: datetime | None = None
    brief: bool = False  # for a post about many (``MemberPost``): a line less, without its headings' words


def _player_post(
    name: str, tag: str, lines: Sequence[str], color: discord.Color, ctx: PlayerContext | None
) -> discord.Embed:
    ctx = ctx or PlayerContext()
    lines = [x for x in (*lines, _profile_line(ctx.town_hall, ctx.league, ctx.trophies)) if x]
    if ctx.brief:  # the last two as one: any more on it is too long for a phone
        lines = [*lines[:-2], " · ".join(lines[-2:])]
    e = player_embed(name, tag, lines, color)
    if ctx.clan_name:
        e.set_footer(text=ctx.clan_name, icon_url=ctx.badge_url or None)
    e.timestamp = ctx.at
    return e


def _opening(ctx: PlayerContext | None, words: str, what: str = "") -> str:
    """The first line of a post about a player: ``words`` ("▲ Promoted to"), which a post about many has as
    a heading, and what it is."""
    return what if ctx and ctx.brief else f"{words} {what}".strip()


def name_change_embed(tag: str, old: str, new: str, ctx: PlayerContext | None = None) -> discord.Embed:
    before = f"**{escape_markdown(shown_name(old))}**"
    line = f"was {before}" if ctx and ctx.brief else f"Changed their name from {before}"
    return _player_post(new, tag, [line], BLUE, ctx)


def town_hall_embed(
    name: str, tag: str, old: int, new: int, ctx: PlayerContext | None = None
) -> discord.Embed:
    old_icon, new_icon = EMOJIS.town_hall(old), EMOJIS.town_hall(new)
    lines = [
        _opening(ctx, f"{_arrow('up')} Upgraded to", f"{new_icon} **Town Hall {new}**".strip()),
        " ".join(x for x in ("was", old_icon, f"Town Hall {old}") if x),
    ]
    ctx = dataclasses.replace(ctx or PlayerContext(), town_hall=None)  # the lines above say it
    return _player_post(name, tag, lines, GOLD, ctx)


def war_preference_embed(
    name: str, tag: str, opted_in: bool, ctx: PlayerContext | None = None
) -> discord.Embed:
    line = f"{_arrow('up')} Opted **in** to war" if opted_in else f"{_arrow('down')} Opted **out** of war"
    return _player_post(name, tag, [_opening(ctx, line)], GREEN if opted_in else RED, ctx)


def league_change_embed(
    name: str, tag: str, old: str | None, new: str | None, ctx: PlayerContext | None = None
) -> discord.Embed:
    """A new league tier: up (green) or down (red) when the tiers' order is known. Without trophies:
    after the weekly change they're 0 for everybody."""
    before, after = tier_number(old), tier_number(new)
    up = before is not None and after is not None and after > before
    down = before is not None and after is not None and after < before
    words = f"{_arrow('up')} Promoted to" if up else f"{_arrow('down')} Dropped to" if down else "Now in"
    old_icon, new_icon = EMOJIS.league(old), EMOJIS.league(new)
    lines = [
        _opening(ctx, words, f"{new_icon} **{new or 'Unranked'}**".strip()),
        " ".join(x for x in ("was", old_icon, old or "Unranked") if x),
    ]
    ctx = dataclasses.replace(ctx or PlayerContext(), trophies=None)
    return _player_post(name, tag, lines, GREEN if up else RED if down else BLUE, ctx)


# Posts about many members: the title, what they are, and the headings by the color of a member's own post.
CROWDS: dict[str, tuple[str, str, dict[discord.Color, str]]] = {
    "join_leave": ("Joins and leaves", "change", {GREEN: "Joined", RED: "Left"}),
    "clan_move": ("Clan moves", "move", {GREEN: "To this server's clans", GREY: "To other clans"}),
    "role_change": ("Role changes", "change", {GREEN: "Promoted", RED: "Demoted"}),
    "name_change": ("Name changes", "change", {}),
    "town_hall": ("Town Hall upgrades", "upgrade", {}),
    "league_change": ("League changes", "change", {GREEN: "Promoted", RED: "Dropped", BLUE: "Now in"}),
    "war_preference": ("War preferences", "change", {GREEN: "Opted in", RED: "Opted out"}),
    "capital_contributions": ("Capital Gold contributions", "contribution", {}),
    "capital_raids": ("Raid attacks", "raider", {}),
}
NEW_CLAN_CHARS = 100  # room below a leaver for where they went, which may only be found later


@dataclass
class MemberPost:
    """Something about one member: ``embed`` is a post of its own. When there's much of a kind at once, it
    goes into one about many: ``brief`` is the same without the words of the headings there."""

    tag: str
    embed: discord.Embed
    brief: discord.Embed
    since: datetime | None = None  # it may have been long before the bot found it
    order: int = 0  # among many the lowest comes first, then it goes by name
    member_count: int | None = None  # of the clan, when it's somebody who joined or left
    leave: Any = None  # who left, for cogs/logs.py to say where they went

    @property
    def who(self) -> str:
        """The member's line in a post about many: the title of their own, linked to the same profile."""
        return f"**[{self.brief.title}]({self.brief.url})**"


def crowd_embeds(
    log_type: str,
    posts: Sequence[MemberPost],
    clan: tuple[str | None, str | None, str | None],
    *,
    at: datetime | None = None,
) -> list[discord.Embed]:
    """Many changes of a kind in a clan (name, tag, badge) as one post: below headings like "Joined" and
    "Left" every member, and all that a post of their own would say. Split across several embeds when long."""
    title, noun, words = CROWDS[log_type]
    arrows = {GREEN: _arrow("up"), RED: _arrow("down")}
    heads = {color: f"{arrows.get(color, '')} **{word}**".strip() for color, word in words.items()}
    colors = list(heads)
    since, each = _late_ones({p.tag: p.since for p in posts if p.since}, [p.tag for p in posts])

    def place(p: MemberPost) -> int:
        return colors.index(p.brief.color) if p.brief.color in colors else len(colors)

    pages: list[str] = []
    room, above = 0, None
    for p in sorted(posts, key=lambda p: (place(p), p.order, p.who.lower())):
        head = heads.get(p.brief.color, "")
        late = some_time(each[p.tag], at) if p.tag in each else ""
        text = "\n".join(x for x in (p.who, p.brief.description, late) if x)
        block = f"{head}\n{text}".strip()
        spare = NEW_CLAN_CHARS if p.leave else 0
        more = f"\n{text}" if head == above else f"\n\n{block}"
        if len(more) + spare > room:  # on a new page, which has the heading again
            pages.append("")
            room, more = DESCRIPTION_CHARS, block
        pages[-1] += more
        room, above = room - len(more) - spare, head
    footer = f"{len(posts)} {noun}{'s' * (len(posts) != 1)}"
    if posts[0].member_count is not None:
        footer += f" · now {posts[0].member_count}/50"
    shades = {p.brief.color for p in posts}
    color = shades.pop() if len(shades) == 1 else BLUE
    return _titled(title, pages, color or BLUE, footer, clan=clan, at=at, since=since)


def is_about(e: discord.Embed, who: str) -> bool:
    """Whether a page of a post about many has this member (``MemberPost.who``)."""
    return who in (e.description or "").split("\n")


def write_new_clan(
    e: discord.Embed, who: str, new_clan_name: str | None, new_clan_tag: str, own_clan: bool
) -> None:
    """Say in a post about many where a leaver went, below what it has about them."""
    lines = (e.description or "").split("\n")
    text = escape_markdown(new_clan_text(new_clan_name, new_clan_tag, own_clan))
    lines.insert(lines.index(who) + 2, f"-# {text}")
    e.description = "\n".join(lines)


@dataclass(frozen=True)
class Donation:
    """One player's donations over a batch window. ``in_clan``: still a member (a name is struck
    through once they've left)."""

    name: str
    donated: int
    received: int
    town_hall: int | None = None
    in_clan: bool = True
    tag: str = MISSING


def donations_embed(
    clan_name: str,
    clan_tag: str,
    entries: Sequence[Donation],
    *,
    numbers: Mapping[str, Mapping[int, str]] | None = None,
    badge_url: str | None = None,
    member_count: int | None = None,
    at: datetime | None = None,
    since: datetime | None = None,
) -> discord.Embed:
    """The clan (linked, its badge as the thumbnail), then who donated and who received, most
    first: each line a Town Hall icon, the amount and the name. ``numbers``: coloured number
    emojis by kind ("d" donated, "r" received) and amount; an amount without one is bold text."""
    numbers = numbers or {}

    def line(d: Donation, amount: int, kind: str) -> str:
        th = EMOJIS.town_hall(d.town_hall) if d.town_hall else ""
        number = numbers.get(kind, {}).get(amount) or f"**{amount:,}**"
        name = player_ref(d.name, d.tag, linked=False)
        return " ".join(x for x in (th, number, name if d.in_clan else f"~~{name}~~") if x)

    sections = []
    for kind, label, arrow, amount in (
        ("d", "Donated", _arrow("up", "blue"), lambda d: d.donated),
        ("r", "Received", _arrow("down"), lambda d: d.received),
    ):
        rows = sorted((d for d in entries if amount(d) > 0), key=lambda d: (-amount(d), d.name.lower()))
        if rows:
            sections.append((f"{arrow} **{label}**", [line(d, amount(d), kind) for d in rows]))
    e = discord.Embed(
        title=_truncate(name_and_tag(clan_name, clan_tag), 256),
        url=clan_link(clan_tag),
        description=_fit_sections(sections, 4000),
        color=BLUE,
    )
    if badge_url:
        e.set_thumbnail(url=badge_url)
    _clan_footer(e, f"{member_count}/50" if member_count is not None else clan_name, badge_url, at)
    return found_late(e, since, at, top=True)


def _fit_sections(sections: Sequence[tuple[str, list[str]]], limit: int) -> str:
    """Headed sections separated by a blank line, dropping each section's last lines (noting
    how many) until it all fits ``limit`` characters."""
    keep = [len(lines) for _, lines in sections]

    def render() -> str:
        parts = []
        for (head, lines), n in zip(sections, keep, strict=True):
            body = lines[:n] + ([f"… and {len(lines) - n} more"] if n < len(lines) else [])
            parts.append("\n".join([head, *body]))
        return "\n\n".join(parts)

    text = render()
    while len(text) > limit and any(keep):
        longest = max(range(len(keep)), key=lambda i: keep[i])
        keep[longest] -= 1
        text = render()
    return text


@dataclass(frozen=True)
class GamesProgress:
    """One player's Clan Games points over a batch window and their total so far."""

    name: str
    tag: str
    points: int
    total: int
    town_hall: int | None = None


def clan_games_progress_embed(
    clan_name: str,
    entries: Sequence[GamesProgress],
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
    late: Mapping[str, datetime] = NOBODY,
) -> discord.Embed:
    """Who earned Clan Games points, most first: Town Hall icon, points gained, linked name and
    their total so far: ``3,900/4,000`` on the way to the personal goal, then ``10,450`` with an up
    arrow. Everyone is listed: names lose their links when that's what it takes to fit."""
    icon = EMOJIS.get("ui_clan_games")
    since, each = _late_ones(late, [p.tag for p in entries])

    def lines(linked: bool) -> list[str]:
        out = []
        for p in sorted(entries, key=lambda x: (-x.points, x.name.lower())):
            total = f"{p.total:,}" + (f" {_arrow('up')}" if p.total >= GAMES_GOAL else f"/{GAMES_GOAL:,}")
            name = player_ref(p.name, p.tag, linked)
            out.append(
                " ".join(x for x in (th_icon(p.town_hall), f"**+{p.points:,}**", name, f"· {total}") if x)
            )
            if p.tag in each:
                out.append(some_time(each[p.tag], at))
        return out

    def build() -> discord.Embed:
        e = discord.Embed(title=" ".join(x for x in (icon, "Clan Games progress") if x), color=GOLD)
        clan_author(e, clan_name, clan_tag, badge_url)
        e.timestamp = at
        return e

    return found_late(_described(build, [lines(True), lines(False)]), since, at, top=True)


# ------------------------------------------------------------------ upgrades / boosts / settings


def unit_change_text(unit: str, old: int | None, new: int) -> str:
    if old is None:
        return f"{unit} unlocked" if new <= 1 else f"{unit} unlocked (level {new})"
    return f"{unit} {old} → **{new}**"


def _unit_line(unit: str, old: int | None, new: int) -> str:
    """An upgrade with the unit's game icon (a bullet when it has none)."""
    return f"{EMOJIS.unit(unit) or '•'} {unit_change_text(unit, old, new)}"


def _pack(blocks: Sequence[Sequence[str]], limit: int, gap: str = "\n\n") -> list[str]:
    """Join blocks of lines into strings under ``limit`` chars, keeping each block together
    when it fits (``gap`` between blocks) and splitting oversized blocks by line."""
    out: list[str] = []
    cur = ""
    for block in blocks:
        text = "\n".join(block)
        pieces = [text] if len(text) <= limit else [p.rstrip("\n") for p in chunk_lines(block, limit)]
        for piece in pieces:
            if not piece:
                continue
            sep = gap if cur else ""
            if cur and len(cur) + len(sep) + len(piece) > limit:
                out.append(cur)
                cur, sep = "", ""
            cur += sep + piece
    if cur:
        out.append(cur)
    return out


def _titled(
    title: str,
    pages: Sequence[str],
    color: discord.Color,
    footer: str,
    *,
    clan: tuple[str | None, str | None, str | None] | None = None,
    at: datetime | None = None,
    since: datetime | None = None,
) -> list[discord.Embed]:
    """``pages`` as embeds titled ``title`` ("(2/3)" when split), the clan (name, tag, badge) as
    the author and the time on each; found late (``since``), the first says so."""
    embeds = []
    for i, page in enumerate(pages, 1):
        suffix = f" ({i}/{len(pages)})" if len(pages) > 1 else ""
        e = discord.Embed(title=f"{title}{suffix}", description=page, color=color)
        if clan is not None:
            clan_author(e, *clan)
        e.set_footer(text=footer)
        e.timestamp = at if since is None else None
        embeds.append(found_late(e, since, at, top=True) if i == 1 else e)
    return embeds


def upgrades_embeds(
    clan_name: str,
    entries: Sequence[tuple[str, str, int, Sequence[UnitChange]]],
    limit: int = 4000,
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
    late: Mapping[str, datetime] = NOBODY,
) -> list[discord.Embed]:
    """entries: (player name, tag, town hall, unit changes) aggregated over the batch window.
    One block per player (linked name and Town Hall icon, then each unit with its icon); split
    across several embeds when long. ``late``: since when, for who was read long ago."""
    entries = [x for x in entries if x[3]]
    if not entries:
        return []
    since, each = _late_ones(late, [x[1] for x in entries])
    blocks = []
    for name, tag, th, changes in sorted(entries, key=lambda x: (-len(x[3]), x[0].lower())):
        ordered = sorted(changes, key=lambda c: (UNIT_KIND_ORDER.get(c[0], 9), c[1]))
        head = [" ".join(x for x in (th_icon(th), f"**{player_ref(name, tag)}**") if x)]
        if tag in each:
            head.append(some_time(each[tag], at))
        blocks.append([*head, *(_unit_line(u, old, new) for _, u, old, new in ordered)])
    total = sum(len(x[3]) for x in entries)
    footer = f"{total} upgrade{'s' * (total != 1)} by {len(entries)} player{'s' * (len(entries) != 1)}"
    clan = (clan_name, clan_tag, badge_url)
    return _titled("Upgrades", _pack(blocks, limit), GOLD, footer, clan=clan, at=at, since=since)


def super_troops_embeds(
    clan_name: str,
    entries: Sequence[tuple[str, str, Sequence[str]]],
    limit: int = 4000,
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
    late: Mapping[str, datetime] = NOBODY,
) -> list[discord.Embed]:
    """entries: (player name, tag, super troops newly boosted in the batch window)."""
    entries = [x for x in entries if x[2]]
    if not entries:
        return []
    since, each = _late_ones(late, [x[1] for x in entries])
    blocks = []
    for name, tag, troops in sorted(entries, key=lambda x: x[0].lower()):
        shown = ", ".join("\xa0".join(x for x in (EMOJIS.unit(t), f"**{t}**") if x) for t in troops)
        note = [some_time(each[tag], at)] if tag in each else []
        blocks.append([f"**{player_ref(name, tag)}** boosted {shown}", *note])
    total = sum(len(x[2]) for x in entries)
    footer = f"{total} boost{'s' * (total != 1)}"
    return _titled(
        "Super troop boosts",
        _pack(blocks, limit, "\n"),
        BLUE,
        footer,
        clan=(clan_name, clan_tag, badge_url),
        at=at,
        since=since,
    )


def _unset(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == ()


def setting_value(setting: str, value: Any) -> str:
    if _unset(value):
        return MISSING
    if setting == "type":
        return CLAN_TYPE_LABELS.get(value, str(value))
    if setting == "war_frequency":
        return WAR_FREQUENCY_LABELS.get(value, str(value))
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if setting == "required_town_hall":
        return f"TH{value}"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, list | tuple):
        return ", ".join(map(str, value))
    return str(value)


def _quoted_description(text: Any, limit: int = 400) -> str:
    if not text:
        return "*(empty)*"
    return plain_text(_truncate(str(text).strip(), limit)) or "*(empty)*"


def clan_settings_embed(
    clan_name: str,
    clan_tag: str,
    changes: Sequence[tuple[str, Any, Any]],
    *,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """changes: (setting, old, new); setting keys come from services.snapshots.clan_settings."""
    e = discord.Embed(title="Clan settings changed", color=BLUE)
    clan_author(e, clan_name, clan_tag, badge_url)
    e.timestamp = at
    lines = []
    for setting, old, new in changes:
        label = SETTING_LABELS.get(setting, setting.replace("_", " ").capitalize())
        if setting == "description":
            e.add_field(name="Old description", value=_quoted_description(old), inline=False)
            e.add_field(name="New description", value=_quoted_description(new), inline=False)
        elif setting == "labels":
            before, after = set(old or ()), set(new or ())
            parts = []
            if added := sorted(after - before):
                parts.append("added " + ", ".join(f"**{x}**" for x in added))
            if removed := sorted(before - after):
                parts.append("removed " + ", ".join(f"**{x}**" for x in removed))
            lines.append(f"**{label}**: {'; '.join(parts) or 'reordered'}")
        elif _unset(old):
            lines.append(f"**{label}** set to **{setting_value(setting, new)}**")
        elif _unset(new):
            lines.append(f"**{label}** cleared · was {setting_value(setting, old)}")
        else:
            lines.append(f"**{label}**: {setting_value(setting, old)} → **{setting_value(setting, new)}**")
    if lines:
        e.description = "\n".join(lines)[:4000]
    return e


# ------------------------------------------------------------------ war


def war_label(war: Mapping[str, Any]) -> str:
    """ "CWL round 7", "Friendly war" or "War"."""
    if war.get("war_type") == "cwl":
        return f"CWL round {war['cwl_round']}" if war.get("cwl_round") else "CWL"
    return "Friendly war" if war.get("war_type") == "friendly" else "War"


def _side_name(war: Mapping[str, Any], side: str) -> str:
    """The name of a war's "clan" (ours) or "opponent" for a line that goes on after it, its tag when that
    shows nothing; "" when neither is known."""
    return shown_name(war.get(f"{side}_name"), war.get(f"{side}_tag") or "")


def _war_scores(e: discord.Embed, war: Mapping[str, Any], *, bonus: int = 0) -> None:
    """Both clans' stars and destruction, side by side, ours first. ``bonus``: the CWL win bonus
    stars, shown beside our stars."""
    star = star_icon()
    for side, prefix in (("clan", "clan"), ("opponent", "opponent")):
        name = _side_name(war, side) or ("Us" if side == "clan" else "Opponent")
        stars = war.get(f"{prefix}_stars") or 0
        destruction = war.get(f"{prefix}_destruction") or 0
        extra = f" + {bonus} bonus" if bonus and side == "clan" else ""
        e.add_field(
            name=_truncate(escape_markdown(name), 256),
            value=f"{star} **{stars}**{extra} · {destruction:.2f}%",
        )


def _war_footer(e: discord.Embed, war: Mapping[str, Any], text: str, at: datetime | None) -> discord.Embed:
    """The opponent's badge with "vs <opponent>" and ``text``, and the time."""
    opp = _side_name(war, "opponent")
    vs = f"vs {opp}" if opp else ""
    e.set_footer(text=" · ".join(x for x in (vs, text) if x), icon_url=war.get("opponent_badge_url") or None)
    e.timestamp = at
    return e


def war_attack_embed(
    war: Mapping[str, Any],
    attack: Mapping[str, Any],
    attacker: str,
    defender: str,
    *,
    at: datetime | None = None,
) -> discord.Embed:
    """One war attack: our clan (badge) as the author; who attacked whom, each with their map
    position, linked name and Town Hall; the stars (silver = already taken, gold = new) and
    destruction; then both clans' totals, and in the footer the opponent and whose attack of how many it
    was. Green for our attack, red for theirs."""
    ours = not attack["is_opponent"]
    icon = EMOJIS.get("ui_sword", "⚔️") if ours else EMOJIS.get("ui_shield", "🛡️")

    def side(name: str, tag: str | None, pos: Any, th: Any) -> str:
        who = player_ref(name, tag) if tag else f"**{escape_markdown(shown_name(name))}**"
        return " ".join(x for x in (f"**{pos}.**" if pos else "", who, th_icon(th)) if x)

    hitter = side(attacker, attack.get("attacker_tag"), attack.get("attacker_pos"), attack.get("attacker_th"))
    target = side(defender, attack.get("defender_tag"), attack.get("defender_pos"), attack.get("defender_th"))
    line = f"{icon} {hitter}  →  {target}"
    result = f"{war_stars(attack['stars'], attack.get('new_stars'))} **{attack['destruction']:.0f}%**"
    if attack.get("is_fresh"):
        result += " · first hit on this base"
    e = discord.Embed(description=f"{line}\n{result}", color=GREEN if ours else RED)
    clan_author(e, war.get("clan_name"), war.get("clan_tag"), war.get("clan_badge_url"))
    _war_scores(e, war)
    total = (war.get("team_size") or 0) * (war.get("attacks_per_member") or 0)
    count = war.get("clan_attacks" if ours else "opponent_attacks")
    which = f"{'our' if ours else 'their'} attack {count} of {total}" if count and total else ""
    return _war_footer(e, war, " · ".join(x for x in (war_label(war), which) if x), at)


@dataclass(frozen=True)
class LineupPlayer:
    name: str
    tag: str
    town_hall: int | None = None


LineupChanges = tuple[Sequence[LineupPlayer], Sequence[LineupPlayer]]  # (who came in, who went out)
NO_CHANGES: LineupChanges = ((), ())

CWL_WIN_BONUS = 10  # bonus stars a CWL round win adds to the clan's league tally
TH_PER_LINE = 4  # Town Hall levels in a line of a lineup: a small phone cuts a fifth icon off from its number


def _lineup_fields(e: discord.Embed, ours: Iterable[int | None], theirs: Iterable[int | None]) -> None:
    """How many of each Town Hall both sides of a war have, on its preparation day."""
    from clashhero.cogs._war_embeds import th_spread_line  # _war_embeds imports this module

    for name, town_halls in (("Our lineup", ours), ("Their lineup", theirs)):
        e.add_field(name=name, value=th_spread_line((th for th in town_halls if th), TH_PER_LINE))


def _day_ahead(when: datetime | str) -> str:
    """When a war's next day begins, or its last one ends: ``4:00 AM (in 23 hours)``."""
    return f"{ts(when, 't')} ({ts(when)})"


def _war_summary_fields(e: discord.Embed, war: Mapping[str, Any], summary: WarSummary) -> None:
    """The result post's extras, each only when there's something to show: attacks used and
    missed, triples and the top attackers."""
    sword = EMOJIS.get("ui_sword", "⚔️")
    if summary.possible:
        used = f"{sword} **{summary.used}**/{summary.possible}"
        gone = (
            f"{_arrow('down')} **{summary.missed}** missed"
            if summary.missed
            else f"{_arrow('up')} none missed"
        )
        lines = [f"{used} · {gone}"]
        if summary.opp_possible and summary.opp_used is not None:
            lines.append(f"Theirs **{summary.opp_used}**/{summary.opp_possible}")
        e.add_field(name="Attacks", value="\n".join(lines), inline=False)
    if summary.triples is not None:
        text = f"**{summary.triples}**"
        if summary.used:
            text += f" ({summary.triples / summary.used:.0%} of hits)"
        if summary.opp_triples is not None:
            text += f" · theirs **{summary.opp_triples}**"
        e.add_field(name="Triples", value=text, inline=False)
    if summary.top:
        single = attacks_per(war) == 1
        star = star_icon()
        lines = []
        for n, t in enumerate(summary.top, 1):
            who = " ".join(x for x in (player_ref(t.name, t.tag), th_icon(t.town_hall)) if x)
            stars = f"**{t.new_stars}** new ({t.stars} total)" if t.new_stars != t.stars else f"**{t.stars}**"
            parts = [f"{n}. {who}", f"{star} {stars}"]
            if single:
                parts.append(f"**{t.destruction:.0f}%**")
            elif t.triples:
                parts.append(f"{t.triples} {'triple' if t.triples == 1 else 'triples'}")
            lines.append(" · ".join(parts))
        if summary.level:
            lines.append(f"and **{summary.level}** more did the same")
        e.add_field(name="Top attackers", value=_truncate("\n".join(lines), FIELD_CHARS), inline=False)


def war_state_embed(
    war: Mapping[str, Any],
    new_state: str,
    *,
    at: datetime | None = None,
    members: Iterable[Mapping[str, Any]] = (),
    summary: WarSummary | None = None,
    changes: LineupChanges = NO_CHANGES,
) -> discord.Embed:
    """A war's preparation day, battle day or result: our clan as the author, the opponent
    (linked, its badge as the thumbnail) in the title, when it goes on, and the score once anybody has
    attacked. The preparation day shows both lineups' Town Halls (``members``: the war's, as stored).
    A result with its ``summary`` also lists attacks, triples and top attackers, and a CWL round
    adds the win bonus (``with_place``: the clan's place too). ``changes``: in a CWL round's lineup since
    the round before, for its battle day."""
    opp = _side_name(war, "opponent")
    size = war.get("team_size")
    label = war_label(war)
    title = f"{label} vs {escape_markdown(opp)}" if opp else label
    sizes = f"{size} vs {size}" if size else ""
    if new_state == "preparation":
        starts = f"Battle day starts {_day_ahead(war['start_time'])}" if war.get("start_time") else ""
        desc = "\n".join(x for x in (" · ".join(x for x in ("**Preparation day**", sizes) if x), starts) if x)
        color = BLUE
    elif new_state == "inWar":
        ends = f"Ends {_day_ahead(war['end_time'])}" if war.get("end_time") else ""
        desc = "\n".join(x for x in (" · ".join(x for x in ("**Battle day**", sizes) if x), ends) if x)
        color = GOLD
    else:
        result = war.get("result")
        if war.get("war_type") == "cwl":
            if war.get("cwl_round"):
                rnd = f"Round {war['cwl_round']}"
                word = {"win": f"{rnd} won", "lose": f"{rnd} lost", "tie": f"{rnd} tied"}.get(
                    result, "War ended"
                )
            else:
                word = {"win": "Victory", "lose": "Defeat", "tie": "Tie"}.get(result, "War ended")
        else:
            word = {"win": "Victory", "lose": "Defeat", "tie": "Tie"}.get(result, "War ended")
        said = " ".join(x for x in (result_arrow(result), f"**{word}**", f"· {sizes}" if sizes else "") if x)
        desc = "\n".join([said, *_ended(war.get("end_time"), at)])
        color = {"win": GREEN, "lose": RED}.get(result, GREY)

    sides: tuple[list[Any], list[Any]] = ([], [])
    for m in members:
        sides[bool(m["is_opponent"])].append(m["town_hall"])
    fought = new_state == "warEnded" or war.get("clan_attacks") or war.get("opponent_attacks")

    def build() -> discord.Embed:
        e = discord.Embed(
            title=_truncate(title, 256),
            url=clan_link(war["opponent_tag"]) if war.get("opponent_tag") else None,
            color=color,
        )
        clan_author(e, war.get("clan_name"), war.get("clan_tag"), war.get("clan_badge_url"))
        if war.get("opponent_badge_url"):
            e.set_thumbnail(url=war["opponent_badge_url"])
        if new_state == "preparation":
            if any(sides):
                _lineup_fields(e, *sides)
        elif fought:
            cwl_win = new_state == "warEnded" and war.get("war_type") == "cwl" and war.get("result") == "win"
            _war_scores(e, war, bonus=CWL_WIN_BONUS if cwl_win else 0)
            if new_state == "warEnded" and summary is not None:
                _war_summary_fields(e, war, summary)
        e.set_footer(text=label)
        e.timestamp = happened(war.get(WAR_TIMES.get(new_state, "end_time")), at)
        return e

    return _described(
        build,
        [
            _in_one_piece(desc.split("\n"), _changes_section(war.get("cwl_round") or 0, *changes, *style))
            for style in LIST_STYLES
        ],
    )


def with_place(embed: discord.Embed, place: str, *, final: bool = False) -> discord.Embed:
    """A CWL round's posted result, once the clan's ``place`` after the round is known (``final``: after the
    last one)."""
    e = discord.Embed.from_dict(deepcopy(embed.to_dict()))  # Embed.copy shares its fields with the original
    name = "Final standing" if final else "Standing"
    return e.add_field(name=name, value=_truncate(place, FIELD_CHARS), inline=False)


# How long after a war changes state its announcement still counts as news. A change the bot only
# notices later (it was down) isn't announced as if it had just happened.
STATE_NEWS_WINDOW = timedelta(minutes=30)
# A war's end stays news longer: its result, missed attacks and any attacks only found once it was
# over. A war found ended long ago (the bot was down, or missed the end) is updated without posts.
# The same goes for a raid weekend and for the Clan Games.
RESULT_NEWS_WINDOW = timedelta(hours=6)
# A post that comes this long after the end it's about (the bot was off) says how long ago that was. Some
# minutes are as usual: the raid log is read every ten minutes, and the API's answers can be minutes old.
LATE = timedelta(minutes=15)
# What a stored war's states began with.
WAR_TIMES = {"preparation": "preparation_start", "inWar": "start_time", "warEnded": "end_time"}


def _as_time(at: datetime | str) -> datetime:
    if isinstance(at, str):
        at = datetime.fromisoformat(at)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def is_news(at: datetime | str, now: datetime, window: timedelta = RESULT_NEWS_WINDOW) -> bool:
    """Whether what happened at ``at`` (by default the end of something) is recent enough to post
    about, or still to come."""
    return now - _as_time(at) <= window


def state_is_news(war: Mapping[str, Any], new_state: str, now: datetime) -> bool:
    """Whether a preparation or battle day start is recent enough to announce, or a war's end. An
    end whose result isn't known (the bot missed it and the war log doesn't have it) isn't."""
    if new_state == "warEnded" and not war.get("result"):
        return False
    key = WAR_TIMES.get(new_state)
    if key is None or not war.get(key):
        return True
    return is_news(war[key], now, RESULT_NEWS_WINDOW if new_state == "warEnded" else STATE_NEWS_WINDOW)


def happened(at: datetime | str | None, now: datetime | None) -> datetime | None:
    """The time for the footer of a post about what happened at ``at``: that one, or ``now`` if it isn't
    known. When the post itself was sent, Discord shows beside the bot's name."""
    return min(_as_time(at), now) if at and now else now


def _ended(at: datetime | str | None, now: datetime | None, words: str = "Ended") -> list[str]:
    """``Ended 4 hours ago``, a line in a post that comes late; else nothing."""
    return [f"{words} {ts(at)}"] if at and now and now - _as_time(at) > LATE else []


def missed_attacks(
    members: Iterable[Mapping[str, Any]], attacks: Iterable[Mapping[str, Any]], per_member: int
) -> list[tuple[Mapping[str, Any], int]]:
    """Our members (is_opponent == 0) with fewer than ``per_member`` attacks.
    Returns (member, attacks_used), ordered by map position."""
    used: dict[str, int] = {}
    for a in attacks:
        if not a["is_opponent"]:
            used[a["attacker_tag"]] = used.get(a["attacker_tag"], 0) + 1
    out = [
        (m, used.get(m["player_tag"], 0))
        for m in members
        if not m["is_opponent"] and used.get(m["player_tag"], 0) < per_member
    ]
    return sorted(out, key=lambda x: x[0]["map_position"] or 0)


def outside_note(*, ended: bool, brackets: bool = False) -> str:
    """After the name of someone who had left the clan when the war ended, or who is outside it
    while the war is on (most come back and attack). ``brackets``: for names in a row, where a
    ``·`` would read as part of the next one."""
    note = f"{'left' if ended else 'outside'} the clan"
    return f" ({note})" if brackets else f" · {note}"


def outside_count(n: int, *, ended: bool) -> str:
    """`` (**4** had left the clan)`` after the number of players, nothing for none."""
    return f" (**{n}** {'had left' if ended else 'outside'} the clan)" if n else ""


def missed_attacks_embed(
    war: Mapping[str, Any],
    missed: Sequence[tuple[Mapping[str, Any], int]],
    per_member: int,
    *,
    at: datetime | None = None,
    outside: Collection[str] = (),
) -> discord.Embed:
    """Who didn't use all their attacks, grouped by how many they missed: map position, Town Hall
    and linked name, with a note (and a count) of those who had left the clan (``outside``).
    Everyone is listed (names lose their links when that's what it takes)."""
    gone = sum(m.get("player_tag") in outside for m, _ in missed)
    twice = same_names((m.get("name"), m.get("player_tag")) for m, _ in missed)
    head = []
    if not missed:
        head.append(f"{_arrow('up')} Everyone used all their attacks.")
    elif gone and len(missed) > 1:
        total = sum(per_member - used for _, used in missed)
        head.append(
            f"{_arrow('down')} **{total}** attacks missed · **{len(missed)}** players"
            + outside_count(gone, ended=True)
        )
    head += _ended(war.get("end_time"), at, "War ended")

    def build() -> discord.Embed:
        e = discord.Embed(title="Missed attacks", color=RED if missed else GREEN)
        clan_author(e, war.get("clan_name"), war.get("clan_tag"), war.get("clan_badge_url"))
        return _war_footer(e, war, war_label(war), happened(war.get("end_time"), at))

    def lines(linked: bool, icons: bool) -> list[str]:
        by_missing: dict[int, list[str]] = {}
        for m, used in missed:
            tag = m.get("player_tag")
            pos = f"**{m['map_position']}.**" if m.get("map_position") else ""
            who = _list_line(m.get("name"), tag, m.get("town_hall"), linked, icons, twice)
            by_missing.setdefault(per_member - used, []).append(
                " ".join(x for x in (pos, who) if x) + (outside_note(ended=True) if tag in outside else "")
            )
        return _in_one_piece(
            head,
            [
                (f"{_arrow('down')} **{n} {'attack' if n == 1 else 'attacks'} missed**", by_missing[n])
                for n in sorted(by_missing, reverse=True)
            ],
        )

    return _described(build, [lines(*style) for style in LIST_STYLES])


def month_label(month: str) -> str:
    """``2026-11`` as ``November 2026`` (anything else as it is)."""
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        return str(month)


def _changes_section(
    round_no: int, added: Sequence[LineupPlayer], removed: Sequence[LineupPlayer], linked: bool, icons: bool
) -> list[Section]:
    """Who came into the lineup of a CWL round (▲) and who went out (▼) since the round before."""
    twice = same_names((p.name, p.tag) for p in (*added, *removed))
    lines = [
        f"{_arrow(direction)} {_list_line(p.name, p.tag, p.town_hall, linked, icons, twice)}"
        for direction, players in (("up", added), ("down", removed))
        for p in players
    ]
    return [(f"**Lineup changes from round {round_no - 1}**", lines)]


def cwl_lineup_embed(
    round_no: int,
    added: Sequence[LineupPlayer],
    removed: Sequence[LineupPlayer],
    *,
    clan_name: str | None = None,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """Players added to and removed from the clan's CWL lineup since the round before: Town Hall icon
    and linked name, everyone listed (names lose their links when that's what it takes to fit)."""

    def build() -> discord.Embed:
        e = discord.Embed(title=f"CWL round {round_no} lineup", color=BLUE)
        clan_author(e, clan_name, clan_tag, badge_url)
        e.timestamp = at
        return e

    twice = same_names((p.name, p.tag) for p in (*added, *removed))

    def lines(linked: bool, icons: bool) -> list[str]:
        sections = [
            (
                f"{_arrow(direction)} **{label}**" + (f" ({len(players)})" if len(players) > 1 else ""),
                [_list_line(p.name, p.tag, p.town_hall, linked, icons, twice) for p in players],
            )
            for direction, label, players in (("up", "Added", added), ("down", "Removed", removed))
        ]
        return _in_one_piece([], sections)

    return _described(build, [lines(*style) for style in LIST_STYLES])


# ------------------------------------------------------------------ capital


def capital_contribution_embed(
    name: str, tag: str, amount: int, ctx: PlayerContext | None = None
) -> discord.Embed:
    gold = EMOJIS.get("res_capital_gold")
    line = _opening(ctx, "Contributed", f"{gold} **{amount:,}** Capital Gold".strip())
    return _player_post(name, tag, [line], GOLD, ctx)


def raid_attack_embed(
    name: str,
    attacks: int,
    loot: int,
    total: int,
    limit: int,
    *,
    tag: str | None = None,
    ctx: PlayerContext | None = None,
) -> discord.Embed:
    gold = EMOJIS.get("res_capital_gold")
    noun = "attack" if attacks == 1 else "attacks"
    lines = [
        " ".join(
            x for x in (EMOJIS.get("ui_sword"), f"**{attacks}** {noun} ·", gold, f"**{loot:,}** looted") if x
        ),
        f"{total}/{limit} used" if ctx and ctx.brief else f"{total}/{limit} attacks used this raid weekend",
    ]
    if tag:
        return _player_post(name, tag, lines, BLUE, ctx)
    return discord.Embed(title=escape_markdown(shown_name(name)), description="\n".join(lines), color=BLUE)


def raid_medal_lines(season: Mapping[str, Any]) -> list[str]:
    """What the weekend pays a member. The game gives the raid medals of one attack, and those for
    defense on top; both are 0 until the weekend is fully counted, then there's nothing to say."""
    per_attack, defense = _get(season, "offensive_reward", 0), _get(season, "defensive_reward", 0)
    if not (per_attack or defense):
        return []
    lines = (
        f"**{per_attack:,}** medals per attack · **{defense:,}** for defense",
        f"**{per_attack * RAID_ATTACKS + defense:,}** with all {RAID_ATTACKS} attacks",
    )
    medal = EMOJIS.get("res_raid_medal")
    return [f"{medal} {line}" if medal else line for line in lines]


def raid_summary_embed(
    clan_name: str,
    season: Mapping[str, Any],
    members: Sequence[Mapping[str, Any]],
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """Which raid weekend it was, its totals with their icons, how many left attacks unused, then the
    raiders by loot."""
    from clashhero.cogs._war_embeds import bold_count  # _war_embeds imports this module

    start, end = _get(season, "start_time"), _get(season, "end_time")
    gold, sword = EMOJIS.get("res_capital_gold"), EMOJIS.get("ui_sword")
    attacks = bold_count(_get(season, "attack_count", 0), "attack")
    districts = bold_count(_get(season, "districts_destroyed", 0), "district")
    head = [
        *([day_range(_as_time(start), _as_time(end))] if start and end else []),  # for every reader the same
        *_ended(end, at),
        f"{gold} **{_get(season, 'total_loot', 0):,}** Capital Gold looted".strip(),
        f"{sword} {attacks} · {districts} destroyed".strip(),
        *raid_medal_lines(season),
    ]
    ranked = sorted(members, key=lambda m: -(m["loot"] or 0))
    twice = same_names((m["name"], _get(m, "player_tag")) for m in ranked)
    not_all, everyone = sum(m["attacks"] < m["attack_limit"] for m in ranked), len(ranked)
    if not_all and everyone > 1:
        head.append(f"{_arrow('down')} **{not_all}** of {everyone} raiders left attacks unused")
    elif everyone > 1:
        all_of_them = "Both" if everyone == 2 else f"All **{everyone}**"
        head.append(f"{_arrow('up')} {all_of_them} raiders used every attack")

    def build() -> discord.Embed:
        e = discord.Embed(title="Raid weekend summary", color=GOLD)
        clan_author(e, clan_name, clan_tag, badge_url)
        e.timestamp = happened(end, at)
        return e

    def raider(i: int, m: Mapping[str, Any], linked: bool, icons: bool, unused_linked: bool = False) -> str:
        unused = m["attacks"] < m["attack_limit"]
        linked = linked or unused and unused_linked
        who = _list_line(m["name"], _get(m, "player_tag"), _get(m, "town_hall"), linked, icons, twice)
        left = f" · {_arrow('down')} {m['attacks']}/{m['attack_limit']}" if unused else ""
        return f"**{i}.** {who} · **{m['loot'] or 0:,}**{left}"

    # Too long with every name as a link: those who left attacks unused stay links, for leaders to look at.
    all_linked, *shorter = LIST_STYLES
    return _described(
        build,
        [
            _in_one_piece(head, [("**Raiders**", [raider(i, m, *style) for i, m in enumerate(ranked, 1)])])
            for style in (all_linked, (False, True, True), *shorter)
        ],
    )


def maintenance_embed(
    started: bool,
    at: datetime,
    since: datetime | None = None,
    *,
    outage: bool = False,
    refused: bool = False,
) -> discord.Embed:
    """The "maintenance" log post when the API goes down and when it's back. ``outage``: it
    stopped responding, rather than maintenance; ``refused``: it refuses the bot's key."""
    if started:
        if refused:  # it doesn't come back by itself
            return discord.Embed(
                title="⚠️ Clash of Clans API refuses the bot's key",
                description=f"Since {ts(at)}. Logs, alerts and stats pause until the bot's owner fixes it.",
                color=RED,
            )
        if outage:
            return discord.Embed(
                title="⚠️ Clash of Clans API isn't responding",
                description=f"Since {ts(at)}. Logs, alerts and stats pause until it answers again; "
                "ClashHero resumes automatically.",
                color=RED,
            )
        return discord.Embed(
            title="🛠️ Clash of Clans API maintenance started",
            description=f"Started {ts(at)}. Logs, alerts and stats pause until it ends; "
            "ClashHero resumes automatically.",
            color=RED,
        )
    took = duration((at - since).total_seconds()) if since else None
    after = f" after {took}" if took else ""
    if refused:
        description = f"The bot's key was accepted again {ts(at)}{after}. Data collection has resumed."
    elif outage:
        how_long = f"Not responding for {took}" if took else "It's answering again"
        description = f"{how_long}, back {ts(at)}. Data collection has resumed."
    else:
        description = f"Maintenance ended {ts(at)}{after}. Data collection has resumed."
    return discord.Embed(title="✅ Clash of Clans API is back", description=description, color=GREEN)


def cwl_prep_embed(
    event: Any,
    *,
    clan_name: str | None,
    clan_badge_url: str | None,
    added: Sequence[LineupPlayer],
    removed: Sequence[LineupPlayer],
    at: datetime | None = None,
) -> discord.Embed:
    """A CWL round's preparation day: the matchup, both Town Hall spreads and, from the second
    round on, who joined and who left the lineup since the round before."""
    opp = shown_name(event.opponent_name, event.opponent_tag or "")
    title = f"CWL round {event.round_no}" + (f" vs {escape_markdown(opp)}" if opp else "")
    size = event.team_size or len(event.lineup)
    sizes = f"{size} vs {size}" if size else ""
    head = [
        " · ".join(x for x in ("**Preparation day**", sizes) if x),
        f"Battle day starts {_day_ahead(event.locks_at)}",
    ]

    def build() -> discord.Embed:
        e = discord.Embed(
            title=_truncate(title, 256),
            url=clan_link(event.opponent_tag) if event.opponent_tag else None,
            color=BLUE,
        )
        clan_author(e, clan_name, event.clan_tag, clan_badge_url)
        if event.opponent_badge_url:
            e.set_thumbnail(url=event.opponent_badge_url)
        _lineup_fields(e, (th for _, _, th in event.lineup), (th for _, _, th in event.opponent_lineup))
        e.timestamp = at
        return e

    return _described(
        build,
        [
            _in_one_piece(head, _changes_section(event.round_no, added, removed, *style))
            for style in LIST_STYLES
        ],
    )
