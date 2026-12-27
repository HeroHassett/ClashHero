"""Scheduled boards: leaderboards and summaries posted to a channel on a schedule, or kept live.

Everything is built from the database (no API calls); a once-a-minute loop posts boards that are
due. See repos/autoboards.py for the schedule maths and storage.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import discord
from discord import app_commands
from discord.ext import tasks
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    BaseCog,
    ChannelOrThread,
    check_can_post,
    closed_channels,
    closed_lines,
    keep_running,
    picked_or_here,
    send_answer,
    send_embeds,
)
from clashhero.cogs._legend_embeds import nobody_ranked, not_final, not_here
from clashhero.cogs._live_embeds import (
    ACTIVITY,
    GAMES_CLAN_HEADERS,
    fit_names,
    games_cap,
    games_cap_line,
    games_clan_rows,
    games_counted,
    games_dates_lines,
    games_since,
    games_since_text,
    no_games_result,
    since_text,
    trophy_table,
)
from clashhero.cogs._log_embeds import arrow, clan_author, month_label, result_arrow, star_icon
from clashhero.cogs._options import CHANNEL_OPTION, CLANS_OPTION
from clashhero.cogs._war_embeds import (
    DEFAULT_TYPE_LABEL,
    LEFT_MARK,
    TYPE_NAMES,
    fit_body,
    grouped_table,
    league_headings,
    left_note,
    name_marks,
    no_results_text,
    phone_table,
)
from clashhero.cogs.army import command_link
from clashhero.db.database import Database, Row
from clashhero.repos import autoboards as repo
from clashhero.repos import legends, ranks, stats, war
from clashhero.services.outbox import (
    FAILURES,
    Undelivered,
    apart_from_time,
    discord_down,
    edit_post,
    is_archived,
    not_updated,
    reopened,
    send_to_channel,
)
from clashhero.utils.checks import manager
from clashhero.utils.fmt import (
    MISSING,
    and_list,
    clip,
    data_fresh,
    duration,
    guild_color,
    make_embed,
    net_change,
    shown_name,
    ts,
    typed_text,
)
from clashhero.utils.resolve import ResolveError, clans_autocomplete, resolve_clans
from clashhero.utils.seasons import (
    Window,
    game_season,
    in_ranked_week,
    latest_clan_games,
    legend_day_id,
    season_label,
    season_reach,
)
from clashhero.utils.style import ICONS, SEP, chip, list_embeds, ok_embed

log = logging.getLogger(__name__)

TOP = 20
RECENT_WARS = 10
CLAN_TABLE_LIMIT = 1500  # characters for the per-clan table, the rest is for the top players
PLAYER_TABLE_LIMIT = 2400  # they can stand in a box for each league
FOOTER_CLANS = 600  # characters of clan names in a board's footer

BOARD_ICONS = {
    "donations": "troops",
    "trophies": "trophy",
    "legends": "legend",
    "war_stats": "war",
    "war_results": "war",
    "clan_games": "games",
    "capital": "capital",
    "activity": "time",
}
# The wars that a war board counts.
BOARD_WARS = {"war_stats": war.COMPETITIVE, "war_results": "random"}
# The boards of which the game has a final ranking, about an hour after a season.
RANKED_BOARDS = ("trophies", "legends")
# The schedules that an option of /autoboard create counts for.
COUNTS_FOR = {"time": ("daily", "weekly"), "weekday": ("weekly",), "interval": ("live",)}
BOARD_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in repo.BOARD_TYPES.items()]
SCHEDULE_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in repo.SCHEDULES.items()]
WEEKDAY_CHOICES = [app_commands.Choice(name=name, value=i) for i, name in enumerate(repo.WEEKDAYS)]


# ------------------------------------------------------------------ board bodies (DB only)
# Every table puts the name (player or CLAN) in the last column: a name can't be lined up exactly
# in Discord's code font, so nothing may come after it.


def _now() -> datetime:
    return datetime.now(UTC)


def _heading(text: str) -> str:
    """A section heading above a table (the board's icon is in its title)."""
    return f"**{text}**\n"


def _final_heading(w: Window, final: bool = True) -> str:
    """``final``: False on the boards of the game's ranking until it's out."""
    return _heading(f"{'Final' if final else 'Season'} standings{SEP}{season_label(w)}")


def _season_line(w: Window, final: bool) -> str:
    """Which season a board is about: the first line of every board that counts one."""
    return _final_heading(w) if final else f"Season {season_label(w)}\n"


def _nothing(what: str, w: Window, ref: datetime, final: bool) -> str:
    """Instead of tables without rows. A season that's over has its dates in the line above."""
    return f"No {what} recorded {'in that season' if final else season_reach(w, ref)}."


def _day_label(day: str) -> str:
    """'2026-11-30' -> 'Nov 30'."""
    try:
        d = datetime.fromisoformat(day)
    except ValueError:
        return day
    return f"{d:%b} {d.day}"


def _day_heading(day: str) -> str:
    return _heading(f"Legend day {_day_label(day)}")


def clan_table(rows: Sequence[Sequence[object]], headers: Sequence[str]) -> str:
    """A per-clan table, the clan's name last."""
    return phone_table(rows, [*headers, "CLAN"], limit=CLAN_TABLE_LIMIT)


def player_table(rows: Sequence[Sequence[object]], headers: Sequence[str], groups: Sequence[str] = ()) -> str:
    """A top-players table, the player's name last (``groups`` as in ``grouped_table``)."""
    return grouped_table(rows, [*headers, "NAME"], groups, limit=PLAYER_TABLE_LIMIT, sizes=False)


async def _top_table(
    db: Database, tags: Sequence[str], players: Sequence[Mapping[str, Any] | Row], header: str
) -> str:
    """The best players of a season by their "value" (``header``: what that is), with a star behind whoever
    has left the clans ``tags`` since."""
    rows = await stats.with_gone(db, tags, players)
    table = phone_table(
        [(i, f"{r['value']:,}", r["name"]) for i, r in enumerate(rows, 1)],
        ["#", header, "NAME"],
        limit=CLAN_TABLE_LIMIT,
        tails=name_marks(rows),
    )
    return table + left_note(rows, "the clan" if len(tags) == 1 else "the clans")


async def _donations(
    db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime, final: bool = False
) -> str:
    w = game_season(ref)
    body = _season_line(w, final)
    top = await stats.top_season_players(db, tags, w.id, "donations", TOP)
    if not top:
        return body + _nothing("donations", w, ref, final)
    if len(tags) > 1:
        per_clan = await stats.season_totals_by_clan(db, tags, w.id)
        body += clan_table(
            [
                (
                    f"{r['donations'] or 0:,}",
                    f"{r['received'] or 0:,}",
                    names.get(r["clan_tag"], r["clan_tag"]),
                )
                for r in per_clan
            ],
            ["DONATED", "RECEIVED"],
        )
        body += "\n"
    return body + _heading("Top donors") + await _top_table(db, tags, top, "DONATED")


async def _trophies(
    db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime, final: bool = False
) -> str:
    """The trophies now, or for a day that's over the ones it ended with."""
    day = legend_day_id(ref)
    if day == legend_day_id():
        return await _trophy_tables(db, tags)
    if final:
        return await _final_trophies(db, tags, names, game_season(ref))
    return await _trophy_tables(db, tags, day, _day_heading(day), "No trophies recorded for this day.")


async def _trophy_tables(
    db: Database,
    tags: Sequence[str],
    day: str | None = None,
    heading: str = "",
    nothing: str = "No members recorded yet.",
) -> str:
    """The clans' totals (of more than one) and the top players: now, or at the end of ``day``."""
    body = heading
    top = await stats.top_trophy_players(db, tags, TOP, day)
    if not top:
        return body + nothing
    if day and not in_ranked_week(day):  # the trophies of the others at its end aren't known
        body += "Dragon League 28 or higher only\n"
    if len(tags) > 1:
        per_clan = await stats.clan_trophy_summary(db, tags, day)
        body += clan_table(
            [
                (
                    r["members"],
                    f"{r['total'] or 0:,}",
                    f"{r['average'] or 0:,.0f}",
                    r["name"] or r["clan_tag"],
                )
                for r in per_clan
            ],
            ["MEM", "TOTAL", "AVG"],
        )
        body += "\n"
    if len(tags) > 1 or not heading:
        body += _heading("Top players")
    return body + trophy_table(top, PLAYER_TABLE_LIMIT)


async def _final_trophies(db: Database, tags: Sequence[str], names: Mapping[str, str], season: Window) -> str:
    """The clans' totals (of more than one) and the top players when the season ended. Whoever has gone since
    counts too: the best ones visit other clans right after the reset."""
    # Asked first: if the ranking comes in between, the board isn't called final with other numbers.
    official = await ranks.final_ranking_id(db, season) is not None
    followed = await legends.clans_followed_then(db, tags, season)  # who was in the others isn't known
    players = await legends.final_trophies(db, followed, season)
    body = _final_heading(season, official)
    if not players:
        return body + "No trophies recorded in that season."
    body += ("" if official else not_final()) + "Dragon League 28 or higher only\n"
    if len(tags) > 1:
        by_clan = {tag: [p["trophies"] for p in players if p["clan_tag"] == tag] for tag in followed}
        clans = [(len(each), sum(each), names.get(tag, tag)) for tag, each in by_clan.items()]
        rows = [
            (members, f"{total:,}", f"{total / (members or 1):,.0f}", name)
            for members, total, name in sorted(clans, key=lambda c: -c[1])
        ]
        body += clan_table(rows, ["MEM", "TOTAL", "AVG"]) + "\n" + _heading("Top players")
    return body + trophy_table(players[:TOP], PLAYER_TABLE_LIMIT)


async def _legends(
    db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime, final: bool = False
) -> str:
    if final:
        return await _final_legends(db, tags, game_season(ref))
    day = legend_day_id(ref)
    entries = await legends.board_entries(db, await legends.legend_members(db, tags), day)
    head = _day_heading(day)
    if not entries:
        return head + nobody_ranked(len(tags))
    rows = [
        (i, e.trophies, net_change(e.stats.offense), net_change(e.stats.defense), e.name)
        for i, e in enumerate(entries[:TOP], 1)
    ]
    # The tiers have boxes of their own here: with a column for them the names would have no room.
    leagues = league_headings([e.league for e in entries[:TOP]])
    return head + player_table(rows, ["#", "CUPS", "ATK", "DEF"], leagues)


async def _final_legends(db: Database, tags: Sequence[str], season: Window) -> str:
    """How the season ended, as /legends clan lists it, without those not recorded to the end. Offense and
    defense would only be its last day's."""
    # Asked first: if the ranking comes in between, the board isn't called final with other numbers.
    official = await ranks.final_ranking_id(db, season) is not None
    standings = [s for s in await legends.final_standings(db, tags, season) if s.final]
    head = _final_heading(season, official)
    if not standings:
        return head + "No finishes in Legend League I recorded."
    shown = standings[:TOP]
    table = phone_table(
        [(i, s.final, s.name) for i, s in enumerate(shown, 1)],
        ["#", "CUPS", "NAME"],
        limit=PLAYER_TABLE_LIMIT,
        tails=[LEFT_MARK * s.gone for s in shown],
    )
    note = "" if official else not_final()
    whose = "" if await legends.clans_followed_then(db, tags, season) else f"Today's members{SEP}"
    return f"{head}{note}{whose}Legend League I only\n{table}{not_here(shown, len(tags))}"


async def _legend_one_clans(db: Database, tags: Sequence[str], season: Window) -> bool:
    """Whether a season's final standings have most of the players that the usual table would have. They only
    list Legend League I, so for clans that play below it there would be next to nothing."""
    standings = await legends.final_standings(db, tags, season)
    finished = sum(bool(s.final) and not s.gone for s in standings)
    return 2 * finished > min(TOP, len(await legends.legend_members(db, tags)))


async def _open_wars(db: Database, board_type: str, tags: Sequence[str], w: Window) -> int:
    """How many wars of a season that a board counts aren't over yet."""
    kind = BOARD_WARS.get(board_type)
    return await stats.open_wars(db, tags, w.start, w.end, war_type=kind) if kind else 0


def _still_on(wars: int, edited: bool) -> str:
    """The small print on a final board that has to do without the end of some wars. They count for the
    season they started in, so no other board will have them. ``edited``: this one will, once they're over."""
    if not wars:
        return ""
    which = "1 war that started this season" if wars == 1 else f"{wars} wars that started this season"
    if edited:
        return f"-# {which} {'is' if wars == 1 else 'are'} still on and not fully counted yet.\n"
    was, isnt = ("was", "isn't") if wars == 1 else ("were", "aren't")
    return f"-# {which} {was} still on and {isnt} fully counted.\n"


async def _war_stats(
    db: Database,
    tags: Sequence[str],
    names: dict[str, str],
    ref: datetime,
    final: bool = False,
    edited: bool = True,
) -> str:
    w = game_season(ref)
    board = await war.attack_leaderboard(db, tags, since=w.start, until=w.end, war_type=war.COMPETITIVE)
    attackers = [(t, s) for t, s in board if s.attacks]
    attacks = sum(s.attacks for _, s in board)
    triples = sum(s.triples for _, s in board)
    missed = sum(s.missed for _, s in board)
    on = await _open_wars(db, "war_stats", tags, w) if final else 0
    body = _season_line(w, final and not on) + f"{DEFAULT_TYPE_LABEL}\n" + _still_on(on, edited)
    body += await since_text(db, tags, names, w, war.COMPETITIVE)
    if not attacks and not missed:
        return body + _nothing("war attacks", w, ref, final)
    unused = f"{arrow('down')} **{missed:,}** missed" if missed else "none missed"
    if not attacks:
        return body + f"No attacks yet{SEP}{unused}"
    body += f"**{triples / attacks:.0%}** tripled ({triples:,}/{attacks:,}){SEP}{unused}\n"
    best = attackers[:TOP]
    player_names = await war.player_names(db, [t for t, _ in best])
    players = [{"player_tag": t, "name": shown_name(player_names.get(t), t)} for t, _ in best]
    players = await stats.with_gone(db, tags, players)
    rows = [
        (i, f"{s.triple_rate * 100:.0f}", f"{s.triples}/{s.attacks}", s.missed, p["name"])
        for i, ((_, s), p) in enumerate(zip(best, players, strict=True), 1)
    ]
    heads = ["#", "3★%", "3★", "MISS", "NAME"]
    table = phone_table(rows, heads, limit=PLAYER_TABLE_LIMIT, tails=name_marks(players))
    return body + table + left_note(players, "the clan" if len(tags) == 1 else "the clans")


def recent_war_line(r, clan: str | None) -> str:
    """``▲ ★ **60**–36 · CWL · **Alpha** vs Rivals``: the result first. ``clan``: None on a board of one
    clan. The percentages stand in a line only when they decided the war, and the score not at all when
    the bot missed the war's end and no war log told how it went."""

    def short(name: str) -> str:
        return escape_markdown(shown_name(clip(name, 20)))

    result, ours, theirs = r["result"], r["clan_stars"] or 0, r["opponent_stars"] or 0
    parts = ["• Final score not known"]
    if result:
        parts = [f"{result_arrow(result)} {star_icon()} **{ours}**–{theirs}"]
        if ours == theirs and result != "tie":
            a, b = r["clan_destruction"] or 0, r["opponent_destruction"] or 0
            digits = 1 if f"{a:.1f}" != f"{b:.1f}" else 2
            parts.append(f"{a:.{digits}f}%–{b:.{digits}f}%")
    parts += {"cwl": ["CWL"], "friendly": ["Friendly"]}.get(r["war_type"], [])
    sides = [f"**{short(clan)}**"] if clan else []
    if r["opponent_name"]:
        sides.append(f"vs {short(r['opponent_name'])}")
    return SEP.join([*parts, " ".join(sides)] if sides else parts)


async def _war_results(
    db: Database,
    tags: Sequence[str],
    names: dict[str, str],
    ref: datetime,
    final: bool = False,
    edited: bool = True,
) -> str:
    w = game_season(ref)
    rows = await stats.war_results(db, tags, w.start, w.end, war_type="random")
    counts = [
        (
            r["wins"],
            r["losses"],
            r["ties"],
            f"{r['wins'] / r['total']:.0%}" if r["total"] else MISSING,
            r["clan_name"] or r["clan_tag"],
        )
        for r in rows
    ]
    on = await _open_wars(db, "war_results", tags, w) if final else 0
    body = _season_line(w, final and not on) + f"{TYPE_NAMES['random']}\n" + _still_on(on, edited)
    body += await since_text(db, tags, names, w)
    if any(r["total"] for r in rows):
        body += clan_table(counts, ["W", "L", "T", "WIN%"])
    elif final:
        body += _nothing("regular war results", w, ref, final)
    else:
        body += no_results_text(w, "random", ref)
    several = len(tags) > 1
    recent = [
        recent_war_line(r, names.get(r["clan_tag"], r["clan_tag"]) if several else None)
        for r in await stats.recent_wars(db, tags, w.end, RECENT_WARS)
    ]
    if recent:
        body += "\n" + _heading("Recent wars") + "\n".join(recent)
    return body


async def _clan_games(
    db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime, final: bool = False
) -> str:
    """The latest Clan Games. They don't end with a season: whether they're over says the time alone."""
    games = latest_clan_games(ref)
    over = repo.games_over(games, ref)
    dates, *following = (f"{line}\n" for line in games_dates_lines(games, ref))
    body = "".join([_final_heading(games) if over else dates, *following])
    since = await games_since(db, tags, games)
    body += games_since_text(since, names, games)
    known = await stats.clan_games_players(db, tags, games.id)
    players = games_counted(known, games, since)
    if not players:
        return body + no_games_result(games, len(known), over)
    top = [{**dict(r), "value": r["points"]} for r in players[:TOP]]
    return (
        body
        + f"{games_cap_line(games_cap())}\n"
        + clan_table(games_clan_rows(players, names, games, since), GAMES_CLAN_HEADERS)
        + "\n"
        + _heading("Top scorers")
        + await _top_table(db, tags, top, "POINTS")
    )


async def _capital(
    db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime, final: bool = False
) -> str:
    w = game_season(ref)
    body = _season_line(w, final) + await since_text(db, tags, names, w)
    top = await stats.top_season_players(db, tags, w.id, "capital_gold", TOP)
    if not top:
        return body + _nothing("capital gold contributions", w, ref, final)
    if len(tags) > 1:
        per_clan = await stats.season_totals_by_clan(db, tags, w.id)
        body += clan_table(
            [
                (f"{r['capital_gold'] or 0:,}", names.get(r["clan_tag"], r["clan_tag"]))
                for r in sorted(per_clan, key=lambda r: -(r["capital_gold"] or 0))
            ],
            ["CAPITAL GOLD"],
        )
        body += "\n"
    return body + _heading("Top contributors") + await _top_table(db, tags, top, "GOLD")


async def _activity(
    db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime, final: bool = False
) -> str:
    w = game_season(ref)
    body = _season_line(w, final) + await since_text(db, tags, names, w)
    top = await stats.top_season_players(db, tags, w.id, "activity", TOP)
    if not top:
        return body + _nothing("activity", w, ref, final)
    if len(tags) > 1:
        per_clan = await stats.season_totals_by_clan(db, tags, w.id)
        body += clan_table(
            [
                (f"{r['activity'] or 0:,}", names.get(r["clan_tag"], r["clan_tag"]))
                for r in sorted(per_clan, key=lambda r: -(r["activity"] or 0))
            ],
            ["ACTIVITY"],
        )
        body += "\n"
    return body + _heading("Most active") + await _top_table(db, tags, top, "ACTIVITY")


RENDERERS: dict[str, Callable[..., Awaitable[str]]] = {
    "donations": _donations,
    "trophies": _trophies,
    "legends": _legends,
    "war_stats": _war_stats,
    "war_results": _war_results,
    "clan_games": _clan_games,
    "capital": _capital,
    "activity": _activity,
}


async def render_body(
    db: Database,
    board_type: str,
    tags: Sequence[str],
    names: dict[str, str],
    ref: datetime,
    *,
    final: bool = False,
    edited: bool = True,
) -> str:
    """The embed description for a board (≤ 4096 chars, never cut inside a table). ``final``: it's
    about the season that ended with ``ref``, not just that day. ``edited``: a final war board gets the
    numbers of the wars that are still on when they're over."""
    more = (edited,) if board_type in BOARD_WARS else ()
    return fit_body(await RENDERERS[board_type](db, tags, names, ref, final, *more))


def lists_clans(body: str) -> bool:
    """Whether a board has a table of its clans. Every one of them has a row there."""
    return re.search(r"```\n[^\n]* CLAN\n", body) is not None


def board_label(board_type: str) -> str:
    """A board's name, without the "(season)" of the option that it's picked from (its post has the dates)."""
    return repo.BOARD_TYPES.get(board_type, board_type).removesuffix(" (season)")


def board_name(board_type: str) -> str:
    """A board as its post is titled: with the game's icon."""
    return f"{ICONS[BOARD_ICONS[board_type]]} {board_label(board_type)}"


STOPPED = f"{ICONS['warning']} Stopped: no clan of this board is linked to the server any more"


def _all_set(row, linked: Sequence[str]) -> tuple:
    """What a board posts, when and where. Two boards with the same post everything twice."""
    clans = frozenset(repo.shown_clans(row, linked))
    return row["board_type"], clans, repo.Schedule.from_row(row), row["channel_id"]


def board_block(row, names: Mapping[str, str], removed: Collection[str] = frozenset(), when: str = "") -> str:
    """One board as the list and every answer show it: what it shows, its schedule and ``when`` it's posted
    next, channel and clans (by name when ``names`` has them, marked when the server ``removed`` them)."""
    clans = [
        (f"**{escape_markdown(names[t])}**" if names.get(t) else chip(t))
        + (" (removed)" if t in removed else "")
        for t in repo.board_clans(row)
    ]
    lines = [
        f"`#{row['id']}` {ICONS[BOARD_ICONS[row['board_type']]]} **{board_label(row['board_type'])}**",
        SEP.join(x for x in (f"{ICONS['time']} {repo.Schedule.from_row(row).describe()}", when) if x),
        f"<#{row['channel_id']}>{SEP}{fit_names(clans, 1000) if clans else 'all clans'}",
    ]
    return "\n".join(lines)


def board_loops(board_type: str) -> tuple[str, ...]:
    """The collector loops that a board's numbers come from."""
    return ("wars",) if board_type.startswith("war") else ("clans", "players")


def clans_label(names: Sequence[str], limit: int = FOOTER_CLANS) -> str:
    """The clans' names for a footer, ``Alpha, Beta and 12 more`` past ``limit`` characters (a
    message's embeds hold 6,000 characters in all and the description may take 4,096)."""
    for keep in range(len(names), 0, -1):
        rest = len(names) - keep
        text = ", ".join(names[:keep]) + (f" and {rest} more" if rest else "")
        if len(text) <= limit:
            return text
    return f"{len(names)} clans"


def _is_final(row, ref: datetime, now: datetime) -> bool:
    """Whether a board shows how a season ended. At the legend-day reset two of them are about the day."""
    about_the_day = row["schedule"] == "legend_reset" and row["board_type"] in RANKED_BOARDS
    return game_season(ref).end <= now and not about_the_day


# ------------------------------------------------------------------ cog

PICK_BOARD = "Type its name, channel or number and pick the board"


async def board_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """The server's boards with every typed word in their line, first the one whose number it is."""
    # Without the "…" of a long one: a picked board comes back as it was shown.
    db, words = interaction.client.db, current.casefold().rstrip("…").split()
    here = await db.get_guild_clan_rows(interaction.guild_id)
    names = {r["clan_tag"]: shown_name(r["name"], r["clan_tag"]) for r in here}
    linked, out = list(names), []
    for r in await repo.guild_boards(db, interaction.guild_id):
        for tag in repo.board_clans(r):
            if tag not in names:
                clan = await db.get_clan_row(tag)
                names[tag] = shown_name(clan["name"] if clan else None, tag)
        channel = interaction.client.get_channel(r["channel_id"])
        parts = [
            f"#{r['id']} {board_label(r['board_type'])}",
            f"#{channel.name}" if channel is not None else "",
            repo.Schedule.from_row(r).describe() if repo.shown_clans(r, linked) else "stopped",
            ", ".join(names[t] for t in repo.board_clans(r)),
        ]
        line = SEP.join(x for x in parts if x)
        if all(word in line.casefold() for word in words):
            shown = line if len(line) <= 100 else line[:99] + "…"
            out.append(app_commands.Choice(name=shown, value=str(r["id"])))
    number = current.strip().lstrip("#")
    return sorted(out, key=lambda choice: choice.value != number)[:25]


def _until(chosen, hour: int, minute: int, now: datetime) -> str:
    """How long until the first post of a board at that time ("in 7h 35m"), if the options ``chosen`` so
    far tell its day."""
    kind, weekday = getattr(chosen, "schedule", None), getattr(chosen, "weekday", None)
    if kind != "daily" and not (kind == "weekly" and weekday in range(7)):
        return ""
    schedule = repo.Schedule(kind, hour, minute, weekday, board=getattr(chosen, "board", None))
    first = repo.next_post_time(schedule, now, repo.initial_last_run(schedule, now))
    return f"in {duration((first - now).total_seconds())}"


async def time_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Every full hour (UTC), the next one first, after the time that was typed."""
    # Without how long it is until then: a picked time comes back as it was shown.
    now, typed = _now(), current.split(SEP.strip())[0].strip()
    hours = [(now.hour + i) % 24 for i in range(1, 25)]
    times = [(hour, 0) for hour in hours if f"{hour:02d}:00".startswith(typed)]
    try:
        times.insert(0, repo.parse_hhmm(typed))
    except ValueError:
        pass
    out = []
    for hour, minute in dict.fromkeys(times):
        time, until = f"{hour:02d}:{minute:02d}", _until(interaction.namespace, hour, minute, now)
        name = SEP.join(x for x in (f"{time} UTC", until) if x)
        out.append(app_commands.Choice(name=name, value=time))
    return out[:25]


async def mark_stopped(bot, guild_id: int, tag: str) -> None:
    """Say so below the live boards that showed no other clan than ``tag``, which was just taken off the
    server. Their next edit, as soon as one of their clans is added again, brings the usual footer back."""
    linked = await bot.db.get_guild_clans(guild_id)
    for row in await repo.guild_boards(bot.db, guild_id):
        if row["schedule"] != "live" or not row["message_id"] or repo.shown_clans(row, linked):
            continue
        if tag not in (repo.board_clans(row) or [tag]):
            continue  # it stopped before
        await repo.make_due(bot.db, row["id"])
        try:
            channel = bot.get_channel(row["channel_id"]) or await bot.fetch_channel(row["channel_id"])
            message = await channel.fetch_message(row["message_id"])
            if message.embeds:
                embed = message.embeds[0].set_footer(text="Stopped")
                await edit_post(bot, row["channel_id"], message, embed)
        except FAILURES as e:  # the list says it too
            log.info("Autoboard %s: couldn't mark its message as stopped: %s", row["id"], e)


class Autoboards(BaseCog):
    autoboard = app_commands.Group(
        name="autoboard", description="Leaderboards posted on a schedule or kept live", guild_only=True
    )

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._shown: dict[int, tuple[int, Any]] = {}  # live board -> its message, and what that shows

    async def cog_load(self) -> None:
        self.board_loop.start()

    async def cog_unload(self) -> None:
        self.board_loop.cancel()

    # ------------------------------------------------------------------ rendering & delivery

    async def _clan_tags(self, row) -> list[str]:
        """Stored clans still linked to the server, or every server clan if none were given."""
        return repo.shown_clans(row, await self.db.get_guild_clans(row["guild_id"]))

    async def build_embed(
        self, row, ref: datetime, now: datetime, *, edited: bool = True
    ) -> discord.Embed | None:
        """A board's post (None: no clan of it is linked any more). ``edited`` as for :func:`render_body`."""
        tags = await self._clan_tags(row)
        if not tags:
            return None
        clan_rows = {r["clan_tag"]: r for r in await self.db.get_guild_clan_rows(row["guild_id"])}
        names = {t: r["name"] or t for t, r in clan_rows.items()}
        final = _is_final(row, ref, now)
        body = await render_body(self.db, row["board_type"], tags, names, ref, final=final, edited=edited)
        title = board_name(row["board_type"])
        if row["board_type"] == "clan_games":
            title += f"{SEP}{month_label(latest_clan_games(ref).id)}"
        e = await make_embed(
            self.bot,
            row["guild_id"],
            title=title,
            description=body,
            timestamp=now,
        )
        footer = [repo.Schedule.from_row(row).describe()]
        if len(tags) == 1 and e.author.name is None:  # one clan: its badge beside its name
            badge = clan_rows[tags[0]]["badge_url"] if tags[0] in clan_rows else None
            clan_author(e, names.get(tags[0]), tags[0], badge)
        elif not lists_clans(body):
            footer.insert(0, clans_label([names.get(t, t) for t in tags]))
        if row["board_type"] == "activity":
            footer.insert(0, f"Activity: {ACTIVITY}")
        e.set_footer(text=SEP.join(footer))
        return e

    async def _channel(self, channel_id: int) -> discord.abc.Messageable | None:
        """The channel, or None if it no longer exists. Raises discord.Forbidden if hidden."""
        ch = self.bot.get_channel(channel_id)
        if ch is not None:
            return ch  # type: ignore[return-value]
        try:
            return await self.bot.fetch_channel(channel_id)  # type: ignore[return-value]
        except discord.NotFound:
            return None

    async def _about(self, row, ref: datetime, now: datetime) -> datetime:
        """The moment a new post describes: ``ref``, but now for a weekly legend board that shows the table of
        any other week after a season too."""
        if row["board_type"] == "legends" and row["schedule"] == "weekly" and _is_final(row, ref, now):
            if not await _legend_one_clans(self.db, await self._clan_tags(row), game_season(ref)):
                return now
        return ref

    async def _waits(self, row, ref: datetime, now: datetime) -> bool:
        """Whether a board has the final standings but for wars that are still on, or the game's ranking."""
        if not _is_final(row, ref, now):
            return False
        season = game_season(ref)
        if row["board_type"] in RANKED_BOARDS:
            return await ranks.final_ranking_id(self.db, season) is None
        return await _open_wars(self.db, row["board_type"], await self._clan_tags(row), season) > 0

    async def deliver(
        self, row, embed: discord.Embed, slot: datetime, *, unfinished: bool = False, again: bool = False
    ) -> str:
        """Post (fixed) or edit-or-repost (live). ``unfinished``: a post that :meth:`complete_post` will
        edit. ``again``: somebody asked for it, so an archived thread is opened even with nothing new to
        show. Returns "ok", "failed", "later" (Discord couldn't take it now), or "gone" (the channel no
        longer exists, so the board was removed)."""
        live = row["schedule"] == "live"
        news = apart_from_time([embed], None)
        what = f"board #{row['id']} (server {row['guild_id']})"
        try:
            ch = await self._channel(row["channel_id"])
            if ch is None:
                log.info("Autoboard %s: channel %s is gone; removing board", row["id"], row["channel_id"])
                await repo.delete_board_by_id(self.db, row["id"])
                return "gone"
            if live and row["message_id"]:
                if is_archived(ch) and not again and self._shown.get(row["id"]) == (row["message_id"], news):
                    return "ok"
                try:
                    ch = await reopened(ch)
                    await ch.get_partial_message(row["message_id"]).edit(embed=embed)
                    self._shown[row["id"]] = row["message_id"], news
                    return "ok"
                except discord.NotFound:
                    pass  # deleted: repost below
            msg = await send_to_channel(
                self.bot,
                row["channel_id"],
                embed=embed,
                what=what,
                once=f"board {row['id']} {row['message_id'] if live else slot}",
            )
        except Undelivered:
            return "later"
        except FAILURES as e:
            not_updated(row["channel_id"], what, e)
            return "later" if discord_down(e) else "failed"
        if msg is None:
            return "failed"
        if live or unfinished:
            await repo.set_message_id(self.db, row["id"], msg.id)
        if live:
            self._shown[row["id"]] = msg.id, news
        return "ok"

    async def run_board(self, row, now: datetime) -> str | None:
        """Post a board if it's due, claiming the slot first so it's posted once. Returns the
        delivery status, or None if nothing was due, the board has stopped or it waits for fresh data."""
        schedule = repo.Schedule.from_row(row)
        slot = repo.due_slot(schedule, now, repo.from_iso(row["last_run"]), failed=bool(row["failed"]))
        if slot is None or not await self._clan_tags(row):
            return None
        if repo.can_wait(schedule, slot, now) and not data_fresh(self.bot, *board_loops(row["board_type"])):
            return None  # its numbers are from before an outage
        if not await repo.claim_run(self.db, row["id"], row["last_run"], slot):
            return None
        status = "later"
        try:
            ref = await self._about(row, repo.reference_time(schedule, slot, now), now)
            unfinished = await self._waits(row, ref, now)
            # At the legend-day reset the next post comes a day later, before most wars are over.
            embed = await self.build_embed(row, ref, now, edited=schedule.kind != "legend_reset")
            if embed is not None:  # None: its last clan was taken off a moment ago
                status = await self.deliver(row, embed, slot, unfinished=unfinished)
        except Exception:
            status = "failed"  # a board that can't be drawn can't be a minute later either
            raise
        finally:
            if status == "later":  # also when the bot stops now: the board is due again
                await repo.release_run(self.db, row["id"], slot, row["last_run"])
            elif (status == "failed") != bool(row["failed"]):
                await repo.set_failed(self.db, row["id"], status == "failed")
        return status

    async def complete_post(self, row, now: datetime) -> None:
        """Edit a final board once, when the last war it was posted without is over or the game's ranking is
        out. If the post or its channel is gone, that's that: a second post would be one too many."""
        if row["schedule"] == "live" or not row["message_id"]:
            return
        ref = repo.reference_time(repo.Schedule.from_row(row), repo.from_iso(row["last_run"]), now)
        if await self._waits(row, ref, now):
            return
        embed = await self.build_embed(row, ref, now)
        try:
            ch = await self._channel(row["channel_id"])
            if ch is not None and embed is not None:
                message = ch.get_partial_message(row["message_id"])  # type: ignore[attr-defined]
                await edit_post(self.bot, row["channel_id"], message, embed)
        except FAILURES as e:
            if discord_down(e):
                return  # tried again a minute later
            log.info("Autoboard %s: its final post stays as it is: %s", row["id"], e)
        await repo.set_message_id(self.db, row["id"], None)

    @keep_running
    @tasks.loop(minutes=1)
    async def board_loop(self) -> None:
        for row in await repo.all_boards(self.db):
            try:
                # One that Discord can't take holds up those after it.
                if await self.run_board(row, _now()) is None:
                    await self.complete_post(row, _now())
            except Exception:
                log.exception("Autoboard %s failed", row["id"])

    @board_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ commands

    async def _blocks(self, guild_id: int, rows: Sequence[Row], *, coming: bool = True) -> list[str]:
        """Each board as the list and every answer show it. ``coming``: with the time of its next post, or
        that there will be none."""
        now, names = _now(), {}
        for r in await self.db.get_guild_clan_rows(guild_id):
            names[r["clan_tag"]] = shown_name(r["name"], r["alias"] or "")
        linked = list(names)
        removed = {t for r in rows for t in repo.board_clans(r)} - names.keys()
        for tag in removed:
            clan = await self.db.get_clan_row(tag)
            names[tag] = shown_name(clan["name"] if clan else None, "")
        blocks = []
        for r in rows:
            running, when = bool(repo.shown_clans(r, linked)), ""
            if coming and running:
                schedule, last = repo.Schedule.from_row(r), repo.from_iso(r["last_run"])
                at = repo.next_post_time(schedule, now, last, failed=bool(r["failed"]))
                when = f"next {ts(at, 'R' if schedule.is_live else 'f')}"
            block = board_block(r, names, removed, when)
            blocks.append(block if running or not coming else f"{block}\n{STOPPED}")
        return blocks

    async def _answer(
        self, interaction: discord.Interaction, done: str, row: Row, *notes: str, coming: bool = True
    ) -> None:
        """Tell the leader what was done, with the board as the list shows it, and ``notes`` on it."""
        [block] = await self._blocks(interaction.guild_id, [row], coming=coming)
        text = "\n\n".join(x for x in (f"Board {done}:\n{block}", "\n".join(notes)) if x)
        await send_answer(interaction, embed=ok_embed(text), ephemeral=True)

    async def _board(self, interaction: discord.Interaction, board_id: str) -> Row:
        """The board that was picked, or whose number was typed. A text option: Discord wouldn't let
        anybody search by letters in one for numbers."""
        number, row = board_id.strip().lstrip("#"), None
        if not number.isdecimal():
            raise ResolveError(
                "Pick a board from the list in the `board_id` option, or give its number from "
                "`/autoboard list`."
            )
        if len(number) < 19:  # as many digits as the database can look for
            row = await repo.get_board(self.db, interaction.guild_id, int(number))
        if row is None:
            raise ResolveError(f"No board `#{typed_text(number)}` in this server. See `/autoboard list`.")
        return row

    @autoboard.command(
        name="create", description="Post a board on a schedule, or one that keeps itself up to date"
    )
    @app_commands.choices(board=BOARD_CHOICES, schedule=SCHEDULE_CHOICES, weekday=WEEKDAY_CHOICES)
    @app_commands.rename(at="time")
    @app_commands.describe(
        board="What to show",
        schedule="When to post it",
        channel=CHANNEL_OPTION,
        clans=CLANS_OPTION,
        at="HH:MM in UTC, like 18:00 (needed for daily and weekly boards)",
        weekday="Day of the week (needed for weekly boards)",
        interval=(
            f"Minutes between updates of a live board, {repo.MIN_LIVE_MINUTES}-{repo.MAX_LIVE_MINUTES} "
            f"(default: {repo.DEFAULT_LIVE_MINUTES})"
        ),
    )
    @app_commands.autocomplete(clans=clans_autocomplete, at=time_autocomplete)
    @manager("bot")
    async def create(
        self,
        interaction: discord.Interaction,
        board: app_commands.Choice[str],
        schedule: app_commands.Choice[str],
        channel: ChannelOrThread | None = None,
        clans: str | None = None,
        at: str | None = None,
        weekday: app_commands.Choice[int] | None = None,
        interval: app_commands.Range[int, repo.MIN_LIVE_MINUTES, repo.MAX_LIVE_MINUTES] | None = None,
    ) -> None:
        gid = interaction.guild_id
        kind = schedule.value
        hour = minute = None
        if kind == "weekly" and (not at or weekday is None):
            raise ResolveError("Weekly boards need a `time` (HH:MM, UTC) and a `weekday`.")
        if kind == "daily" and not at:
            raise ResolveError("Daily boards need a `time` (HH:MM, UTC).")
        if kind in ("daily", "weekly"):
            try:
                hour, minute = repo.parse_hhmm(at)
            except ValueError:
                raise ResolveError(
                    f"`{typed_text(at)}` isn't a time. Use HH:MM in UTC, e.g. `18:00`."
                ) from None
        sched = repo.Schedule(
            kind,
            hour,
            minute,
            weekday.value if weekday is not None and kind == "weekly" else None,
            (interval or repo.DEFAULT_LIVE_MINUTES) if kind == "live" else None,
            board.value,
        )
        linked, boards = await self.db.get_guild_clans(gid), await repo.guild_boards(self.db, gid)
        if sum(1 for r in boards if repo.shown_clans(r, linked)) >= repo.MAX_BOARDS_PER_GUILD:
            raise ResolveError(
                f"This server already has {repo.MAX_BOARDS_PER_GUILD} boards. Delete one first."
            )
        tags = await resolve_clans(interaction, clans)  # validates input; errors if no clans linked
        target = await picked_or_here(interaction, channel)
        if target is None or not isinstance(target, discord.abc.Messageable):
            raise ResolveError("Pick a channel or thread for the board.")
        check_can_post(interaction, channel)
        await interaction.response.defer(ephemeral=True)
        now = _now()
        board_id = await repo.create_board(
            self.db,
            gid,
            board.value,
            tags if clans else None,
            target.id,
            sched,
            interaction.user.id,
            now,
        )
        row = await repo.get_board(self.db, gid, board_id)
        if sched.is_live:
            status = await self.run_board(row, now)
            row = await repo.get_board(self.db, gid, board_id) or row
        nxt, small = repo.next_post_time(sched, now, repo.from_iso(row["last_run"])), []
        if sched.is_live:
            posted = "Posted now" if status == "ok" else "Couldn't post it yet (I'll keep trying)"
            notes = [f"{posted}; next update {ts(nxt)}."]
        else:  # with the weekday, where that's part of the schedule: it may be another one than in UTC
            notes = [f"Next post {ts(nxt, 'F' if kind == 'weekly' else 'f')} ({ts(nxt)})."]
            last = ", with the last season's numbers" if kind == "season_end" and not sched.clan_games else ""
            small.append(f"See it now{last}: {command_link(self.bot, 'autoboard post-now')}")

        same = next((r["id"] for r in boards if _all_set(r, linked) == _all_set(row, linked)), None)
        if same is not None:
            delete = command_link(self.bot, "autoboard delete")
            notes.append(f"{ICONS['warning']} Board `#{same}` is the same. {delete} removes one.")
        given = {"time": at, "weekday": weekday, "interval": interval}
        for option, kinds in COUNTS_FOR.items():
            if given[option] is not None and kind not in kinds:
                small.append(f"`{option}` only counts for {and_list(kinds)} boards, so it was left out.")
        await self._answer(interaction, "created", row, *notes, *(f"-# {x}" for x in small), coming=False)

    @autoboard.command(name="list", description="Scheduled and live boards in this server")
    async def list_(self, interaction: discord.Interaction) -> None:
        rows = await repo.guild_boards(self.db, interaction.guild_id)
        blocks = await self._blocks(interaction.guild_id, rows)
        closed = await closed_channels(self.bot, [r["channel_id"] for r in rows])
        embeds = list_embeds(
            f"Boards ({len(rows)})" if rows else "Boards",
            [f"{block}\n" for block in blocks],  # whole boards, a blank line between
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No boards yet. Try `/autoboard create`.",
            notes=closed_lines(closed),
        )
        await send_embeds(interaction, embeds, ephemeral=True)

    @autoboard.command(name="delete", description="Stop and remove a board")
    @app_commands.describe(board_id=PICK_BOARD)
    @app_commands.autocomplete(board_id=board_autocomplete)
    @manager("bot")
    async def delete(self, interaction: discord.Interaction, board_id: str) -> None:
        row = await self._board(interaction, board_id)
        await repo.delete_board(self.db, interaction.guild_id, row["id"])
        done = "deleted, its posts stay"
        if row["schedule"] == "live":
            done = "deleted"
            if row["message_id"]:
                gone = await self._delete_message(row)
                done += ", with its live message" if gone else ", but not its live message"
        await self._answer(interaction, done, row, coming=False)

    async def _delete_message(self, row) -> bool:
        """Remove the message of a live board. Whether it's gone."""
        try:
            ch = await self._channel(row["channel_id"])
            if ch is not None:
                await ch.get_partial_message(row["message_id"]).delete()  # type: ignore[attr-defined]
        except discord.NotFound:
            return True
        except FAILURES:
            return False
        return True

    @autoboard.command(name="post-now", description="Post a board right now (a live board: refresh it)")
    @app_commands.describe(board_id=PICK_BOARD)
    @app_commands.autocomplete(board_id=board_autocomplete)
    @manager("bot")
    async def post_now(self, interaction: discord.Interaction, board_id: str) -> None:
        row = await self._board(interaction, board_id)
        await interaction.response.defer(ephemeral=True)
        now, schedule = _now(), repo.Schedule.from_row(row)
        ref = repo.reference_time(schedule, None, now)
        # A final board that still waits for numbers is edited when they're there, unless the scheduled post,
        # which will be edited too, waits already or is still to come.
        last = repo.from_iso(row["last_run"])
        coming = repo.next_post_time(schedule, now, last, failed=bool(row["failed"]))
        alone = not row["message_id"] and repo.reference_time(schedule, None, coming) != ref
        ref = await self._about(row, ref, now)
        embed = await self.build_embed(row, ref, now, edited=alone)
        if embed is None:
            raise ResolveError("None of this board's clans are linked to the server any more.")
        if schedule.is_live:
            # Refresh now and restart the interval from here (re-read: the loop may have just
            # posted it and stored a new message id).
            await repo.claim_run(self.db, row["id"], row["last_run"], now)
            row = await repo.get_board(self.db, interaction.guild_id, row["id"]) or row
        unfinished = alone and await self._waits(row, ref, now)
        status = await self.deliver(row, embed, now, unfinished=unfinished, again=True)
        if status == "gone":
            raise ResolveError(f"Board `#{row['id']}`'s channel no longer exists, so the board was removed.")
        if status == "later":
            raise ResolveError("Discord couldn't take the post just now. Try again in a minute.")
        if status != "ok":
            raise ResolveError(f"Couldn't post in <#{row['channel_id']}>. Check my permissions there.")
        there = await repo.get_board(self.db, interaction.guild_id, row["id"]) or row
        updated = schedule.is_live and there["message_id"] == row["message_id"]
        await self._answer(interaction, "updated" if updated else "posted", there)


async def setup(bot) -> None:
    await bot.add_cog(Autoboards(bot))
