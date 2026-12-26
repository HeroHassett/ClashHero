"""Pure builders for live (auto-edited) embeds, plus the clan and Clan Games pieces that the
/clangames, /capital, /todo and /boosts displays share with them."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any

import discord
from discord.utils import escape_markdown

from clashhero.cogs._base import make_log_public
from clashhero.cogs._info_embeds import number, progress_bar, requirements
from clashhero.cogs._log_embeds import (
    arrow,
    clan_author,
    month_label,
    result_arrow,
    star_icon,
    th_icon,
    war_label,
    war_stars,
)
from clashhero.cogs._war_embeds import (
    DESCRIPTION_LIMIT,
    LIVE_WORDS,
    bold_count,
    grouped_table,
    last_score_line,
    left_note,
    name_marks,
    phone_table,
    rank_table,
)
from clashhero.constants import CLAN_TYPE_LABELS
from clashhero.db.database import Database
from clashhero.repos.capital import (
    GAMES_GOAL,
    GAMES_PLAYER_CAP,
    GAMES_TIERS,
    counted_since,
    games_counted_since,
    games_tier,
    summarize_games,
)
from clashhero.repos.war import COMPETITIVE, attacks_per, end_unseen, war_result
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import MISSING, clan_link, clip, name_and_tag, plain_text, shown_name, ts
from clashhero.utils.ranked import league_groups, split_tier
from clashhero.utils.seasons import Window, day_range, next_clan_games, season_label, utcnow
from clashhero.utils.style import GOLD as STYLE_GOLD
from clashhero.utils.style import ICONS, SEP, header

# Clan Games reward tiers (clan total points).
CLAN_GAMES_TIERS = GAMES_TIERS
MAX_GAMES_CAP = GAMES_TIERS[-1]  # the highest cap somebody can give: one player filling every tier

BLUE = discord.Color.blue()
GOLD = discord.Color.gold()
GREEN = discord.Color.green()
RED = discord.Color.red()
GREY = discord.Color.light_grey()
# How often a live message is refreshed when there's no news for it, in minutes.
GAMES_MINUTES = 10
SLOW_MINUTES = 30  # all but the Clan Games
RECENT_ATTACKS = 6  # as many as fit into one field, whatever the names (but for some made of signs only)
SIDES = ("clan", "opponent")  # what the names of a war's columns begin with
PAGE_LIMIT = 3700  # characters of a page's text: Discord takes 6,000 with the lists that stand under it


def _val(row: Mapping[str, Any] | None, key: str, default: Any = None) -> Any:
    """``row[key]`` for a dict or a database row, ``default`` when it's missing or NULL."""
    if row is None:
        return default
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def icon_text(*parts: str) -> str:
    """Parts joined by spaces, skipping empty ones (an icon that isn't uploaded)."""
    return " ".join(p for p in parts if p)


def clan_header(e: discord.Embed, name: str | None, tag: str | None, badge_url: str | None) -> discord.Embed:
    """Show the clan on a command's embed: its badge beside its linked name as the author.

    While the Clash API is down, make_embed puts its notice in the author line. It then moves to the top of
    the description as a small line, so call this once that is set."""
    if notice := e.author.name:
        moved = f"-# {notice}\n{e.description or ''}".rstrip()
        if len(moved) > 4096:  # no room: the notice keeps the author line
            return e
        e.description = moved
    return clan_author(e, name, tag, badge_url)


def clan_row_header(e: discord.Embed, clan_row: Mapping[str, Any] | None, tag: str) -> discord.Embed:
    """:func:`clan_header` from the clan's stored row (just the tag when it isn't stored)."""
    return clan_header(e, _val(clan_row, "name", tag), tag, _val(clan_row, "badge_url"))


def fit_table(
    rows: Sequence[Sequence[object]],
    headers: Sequence[str],
    limit: int,
    *,
    name_width: int | None = 18,
    left: Sequence[int] = (),
    named: bool = True,
) -> str:
    """A table (``_war_embeds.rank_table``: numbers right-aligned, the name in the LAST column)
    cut to the first rows that fit ``limit`` characters, with "… and N more" under the code block
    when rows were left out."""
    return rank_table(rows, headers, limit=limit, name_width=name_width, left=left, named=named)


def trophy_table(
    players: Sequence[Mapping[str, Any]], limit: int = DESCRIPTION_LIMIT - 200, *, whole_clan: bool = False
) -> str:
    """Players in the order of ``ranked.trophy_order``, each league's in a box of their own: 173 in Legend
    League III is more than 862 in Electro League 33. Its tiers share the box, with their number as a
    column: a clan of beginners has players in twenty of them. ``whole_clan``: they're all of a clan's
    members, with the size of each league (and a view of their own for the Town Halls), not the best of
    many."""
    names = league_groups([p["league"] for p in players])
    split = [split_tier(name) for name in names]
    # Each league with the icon of the highest tier that somebody is in.
    icons = {league: EMOJIS.league(name) for (league, _), name in zip(split[::-1], names[::-1], strict=True)}
    columns = {
        "#": range(1, len(players) + 1),
        "CUPS": [number(p["trophies"]) for p in players],
        "TIER": [tier for _, tier in split] if any(tier for _, tier in split) else [],
        "TH": [] if whole_clan else [p["town_hall"] or MISSING for p in players],
        "NAME": [p["name"] for p in players],
    }
    shown = {head: cells for head, cells in columns.items() if cells}
    groups = [header(league, icons[league]) for league, _ in split]
    rows = list(zip(*shown.values(), strict=True))
    return grouped_table(rows, list(shown), groups, limit=limit, sizes=whole_clan)


def fit_names(names: Sequence[str], limit: int = 1024) -> str:
    """Names joined by commas, cut with "and N more" to stay within ``limit`` characters."""
    for keep in range(len(names), 0, -1):
        rest = len(names) - keep
        text = ", ".join(names[:keep]) + (f" and {rest} more" if rest else "")
        if len(text) <= limit:
            return text
    return f"{len(names)} players"


def th_breakdown(members: Sequence[Mapping[str, Any]], opponent: bool | None = None) -> str:
    """Town Hall icons with how many of each, highest first: ``<TH16>×5 <TH15>×3`` (``TH16×5``
    when the icons aren't uploaded). ``opponent`` picks a side of a war lineup."""
    counts = Counter(
        m["town_hall"]
        for m in members
        if _val(m, "town_hall") and (opponent is None or bool(m["is_opponent"]) == opponent)
    )
    return " ".join(f"{th_icon(th)}×{n}" for th, n in sorted(counts.items(), reverse=True)) or "—"


def live_footer(e: discord.Embed, text: str = "Live", at: datetime | None = None) -> discord.Embed:
    """How a live message goes on by itself, and when it was last brought up to date (``at``, else now)."""
    e.set_footer(text=text)
    e.timestamp = at or datetime.now(UTC)
    return e


# ------------------------------------------------------------------ war / CWL


def _war_status(war: Mapping[str, Any], size: int) -> tuple[list[str], discord.Color]:
    """The day, on battle day who leads, and the day's time."""
    state = war.get("state")
    teams = f"{size} vs {size}"
    clock = EMOJIS.get("ui_stopwatch")
    if state == "preparation":
        when = icon_text(clock, f"Battle day starts {ts(war.get('start_time'))}")
        return [f"**Preparation day** · {teams}", when], BLUE
    if state == "inWar":
        score = [war.get(f"{side}_{n}") or 0 for n in ("stars", "destruction") for side in SIDES]
        so_far = war_result(*score)
        leads = icon_text(result_arrow(so_far), f"**{LIVE_WORDS[so_far]}**")
        ends = icon_text(clock, f"Ends {ts(war.get('end_time'))}")
        return [f"**Battle day** · {teams}", leads, ends], GOLD
    result = war.get("result")
    word = {"win": "Victory", "lose": "Defeat", "tie": "Tie"}.get(result, "War ended")
    mark = arrow("up") if result == "win" else arrow("down") if result == "lose" else ""
    lines = [icon_text(mark, f"**{word}** · {teams}")]
    if war.get("end_time"):
        lines.append(icon_text(clock, f"Ended {ts(war['end_time'])}"))
    if end_unseen(war):
        lines.append(last_score_line())
    return lines, {"win": GREEN, "lose": RED}.get(result, GREY)


def short_name(name: str | None, width: int = 16, fallback: str = MISSING) -> str:
    """A name clipped to ``width`` columns (never inside an emoji or accent) for a line of text,
    markdown escaped; ``fallback`` when it's unknown or shows nothing."""
    return escape_markdown(shown_name(clip(name or "", width), "")) or fallback


def _attack_line(a: Mapping[str, Any], names: Mapping[str, str]) -> str:
    """``⚔ ★★☆ 87% Alice → #5`` for our attacks, ``🛡 ★★★ 100% #3 → Bob`` for theirs: the result first,
    then our player by name and the other clan's by number, which is what they're looked for by."""
    theirs = a["is_opponent"]
    icon = EMOJIS.get("ui_shield", "🛡️") if theirs else EMOJIS.get("ui_sword", "⚔️")
    result = f"{war_stars(a['stars'], _val(a, 'new_stars'))} **{a['destruction']:.0f}%**"
    our_tag = a["defender_tag" if theirs else "attacker_tag"]
    us = short_name(names.get(our_tag), fallback=our_tag)
    spot = _val(a, "attacker_pos" if theirs else "defender_pos")
    them = f"**#{spot}**" if spot else MISSING
    who = f"{them} → {us}" if theirs else f"{us} → {them}"
    return f"{icon} {result} " + who.replace(" ", "\xa0")  # moves to the next row as a whole


def _fit_recent(lines: Sequence[str], limit: int = 1024) -> str:
    """The most recent lines (first) that fit ``limit`` characters."""
    out: list[str] = []
    for line in lines:
        if len("\n".join([*out, line])) > limit:
            break
        out.append(line)
    return "\n".join(out)


PRIVATE_LOG = f"The clan's war log is private, so its wars can't be seen. {make_log_public(1)}"


def _no_war_embed(upcoming: str, private: bool) -> discord.Embed:
    """What stands there instead of a war. ``upcoming`` is "war", or "CWL" in the CWL message."""
    title, text = "Can't see this clan's wars", PRIVATE_LOG
    if not private:
        title = f"Not in {upcoming}"
        text = f"The next {upcoming} shows up here by itself, from preparation day on."
    return discord.Embed(title=title, description=text, color=GREY)


def war_embed(
    war: Mapping[str, Any] | None,
    clan_name: str,
    members: Sequence[Mapping[str, Any]],
    attacks: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    upcoming: str = "war",
    private: bool = False,
    looked_at: datetime | None = None,
) -> discord.Embed:
    """The live war board: our clan (badge) as the author, the opponent (linked, its badge as
    the thumbnail) in the title, the day and its time, both clans' stars, destruction and attacks
    side by side, each lineup's Town Halls and the latest attacks. ``upcoming``: what the message shows
    after this war ("war", "round" or "CWL"). ``private``: the clan's war log is, so what it shows gets
    old. ``looked_at``: when the bot last saw a war that's on (None: not since it was started)."""
    if war is None:
        e = clan_author(_no_war_embed(upcoming, private), clan_name, clan_tag, badge_url)
        return live_footer(e, "Updated" if private else "Live")
    war = dict(war)
    size = war.get("team_size") or 0
    per = attacks_per(war)
    opponent = war.get("opponent_name") or MISSING
    ours = war.get("clan_name") or clan_name
    status, color = _war_status(war, size)
    over = war.get("state") not in ("preparation", "inWar")
    if private:
        what = "newer wars can't be seen" if over else "this may be out of date"
        status.append(f"{ICONS['warning']} The clan's war log is private now, so {what}.")
    vs = f" vs {escape_markdown(war['opponent_name'])}" if war.get("opponent_name") else ""
    e = discord.Embed(
        title=_truncate(f"{war_label(war)}{vs}", 256),
        url=clan_link(war["opponent_tag"]) if war.get("opponent_tag") else None,
        description="\n".join(status),
        color=color,
    )
    clan_author(e, ours, war.get("clan_tag") or clan_tag, war.get("clan_badge_url") or badge_url)
    if war.get("opponent_badge_url"):
        e.set_thumbnail(url=war["opponent_badge_url"])
    if war.get("state") != "preparation":
        star, sword = star_icon(), EMOJIS.get("ui_sword", "⚔️")
        for side, name in zip(SIDES, (ours, opponent), strict=True):
            value = f"{star} **{war.get(f'{side}_stars') or 0}** · {war.get(f'{side}_destruction') or 0:.2f}%"
            used = war.get(f"{side}_attacks", 0)
            # The bot missed the end: the war log doesn't count theirs (None), or doesn't have the war.
            if used is not None and not end_unseen(war):
                value += f"\n{sword} **{used}**/{size * per} attacks"
            e.add_field(name=_truncate(escape_markdown(name), 256), value=value)
    e.add_field(name="Our lineup", value=th_breakdown(members, False)[:1024], inline=False)
    e.add_field(name="Their lineup", value=th_breakdown(members, True)[:1024], inline=False)
    recent = sorted(attacks, key=lambda a: -a["attack_order"])[:RECENT_ATTACKS]
    if recent:
        e.add_field(
            name="Recent attacks", value=_fit_recent([_attack_line(a, names) for a in recent]), inline=False
        )
    if over:
        return live_footer(e, "Updated" if private else f"Shows the next {upcoming} by itself")
    # A war that's on is as old as the bot's last look at it, however often it's drawn: the game may not
    # answer for this clan, or its log is private by now. After a start only its last attack is known.
    at = looked_at or max((datetime.fromisoformat(a["seen_at"]) for a in attacks), default=None)
    if private:
        return live_footer(e, "Updated", at) if at else e
    return live_footer(e, "Live, with every new attack" if war.get("state") == "inWar" else "Live", at)


# ------------------------------------------------------------------ Clan Games


def games_cap(cap: int | None = None) -> int:
    """How many points of one player count in this Clan Games, the one rule every Clan Games display
    uses: ``cap`` when someone gave one (the /clangames or /live option, for an event that raises
    it), else the usual one. The API doesn't say, and stored points can't tell: a single
    over-counted total would change it for every clan."""
    return cap or GAMES_PLAYER_CAP


def games_cap_line(cap: int) -> str:
    """Small print on every Clan Games display: the players' points can add up to more than the clan's."""
    return f"-# Up to **{cap:,}** points count per player"


def games_total(rows: Sequence[Mapping[str, Any]], cap: int) -> int:
    """The clan's points: each player counts up to the cap."""
    return sum(min(_val(r, "points", 0), cap) for r in rows)


GAMES_CLAN_HEADERS = ("POINTS", "TIER", "4K+")


def games_clan_rows(
    players: Sequence[Mapping[str, Any]],
    names: Mapping[str, str],
    games: Window,
    since: Mapping[str, datetime | None],
) -> list[tuple[object, ...]]:
    """The clans of a server compared (``since``, by tag: since when each one's points are counted): its
    points and reward tier, how many of its players reached the personal goal, and its name. Most points
    first, a clan without any last, and below them with dashes those without a result."""
    unseen = [t for t, at in since.items() if games_unseen(games, at)]
    mine = {t: [r for r in players if r["clan_tag"] == t] for t in since if t not in unseen}
    total = {t: games_total(rows, games_cap()) for t, rows in mine.items()}
    rows = [
        (
            f"{total[t]:,}",
            f"{games_tier(total[t])[0]}/{len(CLAN_GAMES_TIERS)}",
            sum(r["points"] >= GAMES_GOAL for r in mine[t]),
            names.get(t, t),
        )
        for t in sorted(mine, key=lambda t: -total[t])
    ]
    return [*rows, *((MISSING, MISSING, MISSING, names.get(t, t)) for t in unseen)]


def games_summary_lines(total: int) -> list[str]:
    """The clan's points, and either its reward tier and a bar towards the next one, or that it has them
    all. The title above them has the Clan Games medal."""
    reached = sum(1 for t in CLAN_GAMES_TIERS if total >= t)
    points, tiers = f"**{total:,}** clan points", len(CLAN_GAMES_TIERS)
    if reached >= tiers:
        return [points, f"{arrow('up')} All {tiers} reward tiers unlocked"]
    floor = CLAN_GAMES_TIERS[reached - 1] if reached else 0
    nxt = CLAN_GAMES_TIERS[reached]
    return [
        f"{points}{SEP}tier **{reached}**/{tiers}",
        f"{progress_bar(total - floor, nxt - floor)} **{nxt - total:,}** to tier {reached + 1}",
    ]


GOAL_MARK = "✅"  # behind the name of whoever has reached the personal goal


def games_goal_text(rows: Sequence[Mapping[str, Any]], mark: str = "") -> str:
    """How many players reached the personal goal, "" when nobody has. ``mark``: what stands behind their
    names in the table below."""
    reached = sum(r["points"] >= GAMES_GOAL for r in rows)
    return icon_text(mark, f"**{reached}** reached **{GAMES_GOAL:,}**") if reached else ""


def games_players_line(rows: Sequence[Mapping[str, Any]], mark: str = "") -> str:
    """How many players took part, and how many of them reached the personal goal."""
    return SEP.join(
        filter(None, [f"{bold_count(len(rows), 'player')} took part", games_goal_text(rows, mark)])
    )


def games_window_line(games: Window, now: datetime | None = None) -> str:
    """When the Clan Games start or end, with the stopwatch icon; once they're over, also when the
    next ones start. "" for older ones than the latest."""
    now, following = now or utcnow(), next_clan_games(games).start
    if now < games.start:
        text = f"Starts {ts(games.start)}"
    elif now < games.end:
        text = f"Ends {ts(games.end)}"
    elif now < following:
        text = f"Ended {ts(games.end)}{SEP}next Clan Games start {ts(following)}"
    else:
        return ""
    return icon_text(EMOJIS.get("ui_stopwatch"), text)


def games_dates_lines(games: Window, now: datetime | None = None) -> list[str]:
    """As :func:`games_window_line`, in dates, for tables that are read long after they're posted:
    when the Clan Games run, and between their end and the next start a second line with that one."""
    lines, start = [f"{ICONS['time']} {season_label(games)}"], next_clan_games(games).start
    if games.end <= (now or utcnow()) < start:
        lines.append(f"{ICONS['games']} Next Clan Games start {start:%b} {start.day}, {start.year}")
    return lines


def games_unseen(games: Window, since: datetime | None) -> bool:
    """Whether the clan was only added (``since``) after the Clan Games. The points of a few of its
    players may be known then, but they aren't its result: no page adds them up or names a reward tier."""
    return since is not None and since >= games.end


def games_counted(
    players: Sequence[Mapping[str, Any]], games: Window, since: Mapping[str, datetime | None]
) -> list[Mapping[str, Any]]:
    """The ``players`` whose clan has a result (``since`` as for :func:`games_clan_rows`)."""
    return [r for r in players if not games_unseen(games, since[r["clan_tag"]])]


def games_since_line(games: Window, since: datetime | None) -> str:
    """Small print for a clan that was only added (``since``) after the Clan Games began: what was
    scored before isn't in its total. "" for every other clan."""
    if since is None or since <= games.start:
        return ""
    if games_unseen(games, since):
        return f"-# ClashHero started tracking this clan on {ts(since, 'D')}, after these games."
    return f"-# Counted since {ts(since, 'f')}, when ClashHero started tracking this clan."


def since_lines(
    season: Window,
    since: Mapping[str, datetime | None],
    names: Mapping[str, str],
    *,
    what: str = "",
    span: str = "that season",
) -> list[str]:
    """Small print for the clans (``since`` by tag) that were only added after the season began, so what
    came before isn't counted: a line for each day, which names the clans unless it's all of them.
    ``what`` isn't counted, when that's only a part of the numbers; ``span`` is what to call the season."""
    counted = f"{what} counted".lstrip()
    days: dict[date | None, list[str]] = {}  # None: after the season
    for at, tag in sorted((at, tag) for tag, at in since.items() if at is not None and at > season.start):
        days.setdefault(at.date() if at < season.end else None, []).append(tag)
    lines = []
    for day, tags in days.items():
        when, every = ts(since[tags[0]], "D"), len(tags) == len(since)
        who = fit_names([escape_markdown(shown_name(names.get(t), t)) for t in tags], 200)
        if every:
            who = "this clan" if len(tags) == 1 else "these clans"
        if day is None:
            on = f" on {when}," if len(tags) == 1 else ""
            lines.append(f"-# ClashHero started tracking {who}{on} after {span}.")
        elif every:
            lines.append(f"-# {counted.capitalize()} since {when}, when ClashHero started tracking {who}.")
        else:
            lines.append(f"-# {who}: {counted} since {when}")
    return lines


# What is only counted since a clan was added, by the war type picked (not CWL: the bot also loads the
# rounds that were fought before).
COUNTED_WARS = {"random": "", "friendly": "", COMPETITIVE: "regular wars", "all": "regular and friendly wars"}


async def since_text(
    db: Database, tags: Sequence[str], names: Mapping[str, str], season: Window, war_type: str = "random"
) -> str:
    """:func:`since_lines` for the clans ``tags``, each with its line break. ``war_type``: the wars that
    the numbers are about."""
    if war_type not in COUNTED_WARS:
        return ""
    since = {t: await counted_since(db, t, season.start) for t in tags}
    lines = since_lines(season, since, names, what=COUNTED_WARS[war_type])
    return "".join(f"{line}\n" for line in lines)


async def games_since(db: Database, tags: Sequence[str], games: Window) -> dict[str, datetime | None]:
    """Since when the points of each clan are counted."""
    return {t: await games_counted_since(db, t, games.id) for t in tags}


def games_since_text(since: Mapping[str, datetime | None], names: Mapping[str, str], games: Window) -> str:
    """As :func:`since_text`, for Clan Games (``since`` from :func:`games_since`)."""
    return "".join(f"{line}\n" for line in since_lines(games, since, names, span="these games"))


RAID_STARTER = "A leader or co-leader starts it in the game."


def raid_not_started(weekend: Window, whose: str = "this clan isn't") -> str:
    """Why a clan has no raids in the ``weekend`` that is on: it only takes part once somebody started it."""
    dates = day_range(weekend.start, weekend.end)
    return f"The Raid Weekend **{dates}** is on, but {whose} in it yet."


def no_games_points(games: Window) -> str:
    """What Clan Games that are over show when no points were recorded for the clan, instead of a tier
    and a bar at 0 (the bot may not have been there yet)."""
    return f"ClashHero has no points recorded for {month_label(games.id)}."


def no_games_result(games: Window, known: int, over: bool) -> str:
    """What stands in place of the result when no clan has one. ``known``: how many players' points are
    known all the same, of clans that were only added after the games."""
    if known:
        return f"Only the points of {bold_count(known, 'player')} are known."
    return no_games_points(games) if over else "No Clan Games points yet."


def games_table(rows: Sequence[Mapping[str, Any]], limit: int) -> str:
    """Leaderboard by points, the player's name last, with the marks for who has left the clan and for the
    personal goal behind it, cut to fit ``limit``."""
    note = left_note(rows)
    goal = [f" {GOAL_MARK}" * (r["points"] >= GAMES_GOAL) for r in rows]
    table = phone_table(
        [(i, f"{r['points']:,}", r["name"] or r["player_tag"]) for i, r in enumerate(rows, 1)],
        ["#", "POINTS", "NAME"],
        limit=limit - len(note),
        empty="\nNo points recorded yet.",
        tails=[a + b for a, b in zip(name_marks(rows), goal, strict=True)],
    )
    return table + note


def games_text(
    rows: Sequence[Mapping[str, Any]],
    games: Window,
    *,
    cap: int | None = None,
    since: datetime | None = None,
) -> str:
    """One clan's Clan Games, for /clangames and the live message: its points and reward tier, who took
    part, when they end and since when it's counted, then everybody's points. Before they start there's
    only to say when that is."""
    now, when = utcnow(), games_window_line(games)
    if now < games.start:
        return when
    small, summary = games_since_line(games, since), summarize_games(rows, games_cap(cap))
    if not rows and now >= games.end:
        return "\n".join(filter(None, [no_games_points(games), when, small]))
    if games_unseen(games, since):
        lines = [no_games_result(games, len(rows), True), games_goal_text(rows, GOAL_MARK), when, small]
    else:
        took_part = games_players_line(rows, GOAL_MARK) if rows else ""
        lines = [*games_summary_lines(summary.total), took_part, when, small, games_cap_line(summary.cap)]
    head = "\n".join(filter(None, lines))
    return f"{head}\n{games_table(summary.rows, PAGE_LIMIT - len(head))}"


def clan_games_embed(
    clan_name: str,
    rows: Sequence[Mapping[str, Any]],
    games: Window,
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    cap: int | None = None,
    since: datetime | None = None,
    color: discord.Color = STYLE_GOLD,
) -> discord.Embed:
    """The live Clan Games board; ``since``: since when the clan's points are counted."""
    e = discord.Embed(
        title=icon_text(EMOJIS.get("ui_clan_games"), f"Clan Games{SEP}{month_label(games.id)}"),
        description=games_text(rows, games, cap=cap, since=since),
        color=color,
    )
    clan_author(e, clan_name, clan_tag, badge_url)
    if utcnow() < games.end:
        return live_footer(e, f"Live, every {GAMES_MINUTES} min")
    return live_footer(e, "Shows the next Clan Games by itself")


# ------------------------------------------------------------------ last seen

ACTIVITY = "how often ClashHero saw a member donate, attack or upgrade"  # what the counts are


def last_seen_embed(
    clan_name: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    clan_tag: str | None = None,
    badge_url: str | None = None,
    color: discord.Color = STYLE_GOLD,
) -> discord.Embed:
    """rows: name, last_seen (iso or None), day (activity count 24h), week (7d)."""

    def key(r):
        return r["last_seen"] or ""

    lines = []
    for r in sorted(rows, key=key, reverse=True):
        lines.append((_ago(r["last_seen"]), f"{r['day'] or 0:,}", f"{r['week'] or 0:,}", r["name"]))
    body = fit_table(lines, ["SEEN", "24H", "7D", "NAME"], 4000) if lines else "No members tracked yet."
    e = discord.Embed(title=icon_text(EMOJIS.get("ui_stopwatch"), "Last seen"), description=body, color=color)
    clan_author(e, clan_name, clan_tag, badge_url)
    never = [] if all(r["last_seen"] for r in rows) else [f"{MISSING} not seen since tracking began"]
    return live_footer(e, SEP.join([f"24H, 7D: {ACTIVITY}", *never, f"Live, every {SLOW_MINUTES} min"]))


def _ago(iso: str | None, now: datetime | None = None) -> str:
    if not iso:
        return "—"
    now = now or datetime.now(UTC)
    dt = datetime.fromisoformat(iso)
    secs = int((now - dt).total_seconds())
    if secs < 3600:
        return f"{max(secs // 60, 0)}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


# ------------------------------------------------------------------ clan showcase


def clan_showcase_embed(
    clan: Mapping[str, Any] | None,
    members: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
    color: discord.Color = STYLE_GOLD,
) -> discord.Embed:
    """The live clan message. ``settings``: what its leader set in the game (``snapshots.clan_settings``)."""
    if clan is None:
        return discord.Embed(title="Clan not collected yet", color=GREY)
    e = discord.Embed(
        title=_truncate(name_and_tag(clan["name"], clan["clan_tag"]), 256),
        url=clan_link(clan["clan_tag"]),
        description=_truncate(plain_text(settings.get("description")), 4096) or None,
        color=color,
    )
    if clan["badge_url"]:
        e.set_thumbnail(url=clan["badge_url"])
    e.add_field(name="Level", value=f"**{clan['level'] or MISSING}**")
    e.add_field(name="Members", value=f"**{clan['member_count'] or len(members)}**/50")
    kind, league, capital = settings.get("type"), clan["war_league"], clan["capital_league"]
    asks = ("required_town_hall", "required_trophies", "required_builder_trophies")
    e.add_field(name="Type", value=CLAN_TYPE_LABELS.get(kind, kind or MISSING))
    e.add_field(name="War League", value=icon_text(EMOJIS.war_league(league), league or "—"))
    e.add_field(name="Capital League", value=icon_text(EMOJIS.capital_league(capital), capital or "—"))
    e.add_field(name="Requirements", value=requirements(*(settings.get(need) for need in asks)))
    e.add_field(name="Town Halls", value=th_breakdown(members)[:1024], inline=False)
    return live_footer(e, f"Live, every {SLOW_MINUTES} min")
