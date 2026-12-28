"""Legend / ranked tracking: battle alerts, day & season logs, leaderboards, global tops.

Per-battle alerts, a live leaderboard, day/week/season logs, history, clan boards and
global/local rankings. The collector reads ranked battles from each player's battle log
(opponent, stars, destruction, army share code; see services/battlelog.py). For a trophy change
the log doesn't explain it stores a battle of which only the trophies are known
(services/legend_days.py). Everything here handles both.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import itertools
import logging
import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import coc
import discord
from discord import app_commands
from discord.ext import commands, tasks

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import _log_embeds as L
from clashhero.cogs._accounts_ui import account_options, th_emoji
from clashhero.cogs._base import (
    API_ERRORS,
    NOT_FOLLOWED,
    BaseCog,
    ChannelOrThread,
    ExpiringView,
    add_maintenance_notice,
    answered_not_followed,
    check_can_ping,
    check_can_post,
    closed_among,
    closed_lines,
    keep_running,
    live_stopped,
    no_record,
    picked_or_here,
    rights_in,
    send_answer,
    send_embeds,
    send_error,
    set_up_live,
)
from clashhero.cogs._clan_views import ALL, LAST, NOW, clan_page_view, clans_of
from clashhero.cogs._info_embeds import summarize_army
from clashhero.cogs._options import (
    CLAN_OPTION,
    CLANS_OPTION,
    NEEDED_CLAN_OPTION,
    NEEDED_PLAYER_OPTION,
    PLAYER_OPTION,
    USER_OPTION,
)
from clashhero.cogs._war_embeds import grouped_table, league_headings, with_notice
from clashhero.cogs._war_views import Page
from clashhero.cogs.army import army_embed_fields
from clashhero.events import LegendBattle
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards, country_flags
from clashhero.services import icons as unit_icons
from clashhero.services.army import common_army, hero_usage, kind_names, parse_army
from clashhero.services.battlelog import (
    LOG_BATTLES_PER_SIDE,
    Battle,
    army_link,
    estimate_legend_result,
    fetch_battles,
    log_reaches,
)
from clashhero.services.collector import LEGEND_RANK_TIMES
from clashhero.services.emojis import EMOJIS
from clashhero.services.legend_days import LATE, RANKING_MISSES, ZERO_STAR_MOST
from clashhero.services.outbox import (
    NOT_SENT,
    Undelivered,
    not_on_server,
    refuses_dms,
    send_all,
    send_clan_log,
    send_dm,
    send_to_channel,
    take_down,
    update_live_message,
)
from clashhero.utils.checks import has_permission, manager
from clashhero.utils.fmt import (
    MISSING,
    NO_ANSWER,
    clan_link,
    clip,
    data_fresh,
    guild_color,
    maintenance_notice,
    name_and_tag,
    net_change,
    shown_name,
    stored_notice,
    ts,
    typed_text,
)
from clashhero.utils.ranked import (
    LEGEND_ONE,
    LEGEND_ONE_LOWEST,
    LEGEND_RESET_TROPHIES,
    daily_attack_cap,
    is_legend_one,
    is_tracked_ranked,
    league_name,
    short_league,
    trophy_order,
    weekly_attack_cap,
)
from clashhero.utils.resolve import (
    ResolveError,
    clan_autocomplete,
    clans_autocomplete,
    parse_tag,
    player_autocomplete,
    resolve_clan,
    resolve_clans,
    resolve_player,
)
from clashhero.utils.seasons import (
    BATTLE_OVERRUN,
    Window,
    game_season,
    legend_day_bounds,
    legend_day_id,
    previous_game_season,
    ranked_week,
    season_by_id,
    season_for_date,
    season_label,
)
from clashhero.utils.style import LIST_CHUNK, SEP, SUCCESS, fail_embed, header, list_embeds, ok_embed

log = logging.getLogger(__name__)

SUBS_PER_GUILD = 100  # alerts in its channels
SUBS_PER_USER = 100  # alerts to their DMs
BOARD_KIND = "legend_board"
PAGE_SIZE = 25
MAX_BUTTON_URL = 512  # Discord's limit for a link button URL
PICK_SEASON = "Pick a season from the list, or type a date like 2026-11-02."
PAST_SEASON = "A past season: pick one, or type a date in it like 2026-11-02 (default: today)"
DAY_OPTION = "0 = today (default), 1 = yesterday, ..."
COUNTRY_OPTION = "Country (default: Global)"


def _now() -> datetime:
    return datetime.now(UTC)


def _past_season(raw: str | None) -> Window | None:
    """The season option: a season that's over, or None for the running one (also when nothing is
    given)."""
    if not raw:
        return None
    window, now = season_for_date(raw), _now()
    if window is None or window.start > now:
        raise ResolveError(PICK_SEASON)
    return None if window.contains(now) else window


def _with_season_end(board: discord.Embed) -> discord.Embed:
    """Today's board of clans, with the hour at which the season ends: for America it's midnight or the
    evening before, so the date alone would look as if there were a day more."""
    end = game_season(_now()).end
    return board.add_field(name="Season ends", value=f"{ts(end, 'F')} ({ts(end, 'R')})", inline=False)


def _last_day(window: Window) -> str:
    """The last legend day of a season or a ranked week."""
    return legend_day_id(window.end - timedelta(seconds=1))


def _season_choices(seasons: Sequence[str], current: str) -> list[app_commands.Choice[str]]:
    """Seasons to pick from, the running one always among them, matching what's typed (a month may be
    typed in full)."""
    running = game_season(_now()).id
    typed = re.sub(r"[a-z]{4,}", lambda month: month[0][:3], current.lower())
    out = []
    for s in seasons if running in seasons else [running, *seasons]:
        label = season_label(season_by_id(s))
        if typed in f"{label} {s}".lower():
            out.append(app_commands.Choice(name=label, value=s))
    return out[:25]


async def _clans_season_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """The seasons with something stored for the members of the clans picked, else of all the server's."""
    picked = getattr(interaction.namespace, "clan", None) or getattr(interaction.namespace, "clans", None)
    try:
        clans = await resolve_clans(interaction, picked)
        seasons = await repo.seasons_of_clans(interaction.client.db, clans)
    except ResolveError:  # no clan of this server
        seasons = [previous_game_season(_now()).id]
    return _season_choices(seasons, current)


async def _player_name(bot, tag: str) -> str:
    row = await bot.db.get_player_row(tag)
    return row["name"] if row else tag


def _who(name: str | None, tag: str) -> str:
    """A player in a reply: their name linked to their profile, and the tag; the tag alone without a name to
    show."""
    return f"{L.player_ref(name, tag)} `{tag}`" if shown_name(name, "") else f"`{tag}`"


def alert_block(interaction: discord.Interaction, sub: Mapping[str, Any]) -> str:
    """One alert as the list and every answer show it: the player (linked) with their tag and where it
    goes, below that which battles it's for (``⚔️ on · 🛡️ off``, game icons), then the role pinged on
    defenses. One that posts on another server has that server's name, somebody else's who set it up."""
    where, role = f"<#{sub['channel_id']}>" if sub["channel_id"] else "DM", f"<@&{sub['ping_role_id']}>"
    if sub["channel_id"] and sub["guild_id"] != interaction.guild_id:
        escape, guild = discord.utils.escape_markdown, interaction.client.get_guild(sub["guild_id"])
        where += f" on **{escape(guild.name)}**" if guild else " on another server"
        if there := guild and guild.get_role(sub["ping_role_id"]):
            role = f"**@{escape(there.name)}**"  # here its mention only says "@unknown-role"
    switches = [
        f"{E.kind_icon('attack')} {'on' if sub['attacks'] else 'off'}",
        f"{E.kind_icon('defense')} {'on' if sub['defenses'] else 'off'}",
    ]
    if _reminder_on(sub):
        switches.append(f"{E.sym('ui_stopwatch', '⏱️')} 1h reminder")
    lines = [f"{_who(sub['name'], sub['player_tag'])} → {where}", SEP.join(switches)]
    more = [f"pings {role}"] if sub["ping_role_id"] else []
    if sub["user_id"] != interaction.user.id:
        more.append(f"set up by <@{sub['user_id']}>")
    if more:
        last = SEP.join(more)
        lines.append(last[0].upper() + last[1:])
    return "\n".join(lines)


TOP_ROWS = 25  # players in /top today, over both of its tables
TOP_TABLE_LIMIT = 1900  # characters per table: two of them share a description


def top_today_tables(legend_one: Sequence[Any], weekly: Sequence[Any], mode: str) -> str:
    """/top today: Legend League I, then the weekly leagues, whose days can't be compared with it. A
    table nobody is in is left out, and the other has all the rows."""
    shown = [(rows, by_week) for rows, by_week in ((legend_one, False), (weekly, True)) if rows]
    return "\n".join(
        top_today_table(rows[: TOP_ROWS // len(shown)], mode, by_week=by_week) for rows, by_week in shown
    )


def top_today_table(rows: Sequence[Any], mode: str, *, by_week: bool = False) -> str:
    """One table of /top today: place, trophies, the day's total, its attacks or defenses and the name.
    Only players of the same league are ranked together, in a box below its name (``by_week``: these are
    the leagues below Legend League I)."""
    if by_week:
        rows = sorted(rows, key=lambda r: (trophy_order(r["league"], None), -r["total"], -r["battles"]))
    leagues = league_headings([r["league"] if by_week else LEGEND_ONE for r in rows])
    leagues = leagues or [header("Weekly leagues", EMOJIS.league("Electro League 33"))] * len(rows)
    places = [place for _, group in itertools.groupby(leagues) for place, _ in enumerate(group, 1)]
    lines = [
        [
            place,
            r["trophies"] if r["trophies"] is not None else MISSING,
            net_change(r["total"]),
            r["battles"],
            r["name"] or r["player_tag"],
        ]
        for place, r in zip(places, rows, strict=True)
    ]
    heads = ["#", "CUPS", "TOTAL", "ATK" if mode == "offense" else "DEF", "NAME"]
    return grouped_table(lines, heads, leagues, limit=TOP_TABLE_LIMIT, sizes=False)


# What people call a country that has another name in the game's list, by its code there.
USUAL_NAMES = {
    "US": ("usa", "america", "united states of america"),
    "GB": ("uk", "england", "scotland", "wales", "britain", "great britain"),
    "TR": ("turkey",),
    "CI": ("ivory coast",),
    "NL": ("holland",),
    "AE": ("uae", "emirates"),
    "SA": ("ksa",),
    "CZ": ("czechia",),
    "KR": ("korea",),
    "MO": ("macao",),
    "SZ": ("eswatini",),
}


def _plain(name: str) -> str:
    """A country's name as people type it: small letters, no accents, signs or "the", "St." written out."""
    letters = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    words = " ".join(re.sub(r"[^\w\s]", " ", letters.casefold().replace(".", "")).split())
    return re.sub(r"^st\b", "saint", words.removeprefix("the "))


def _country_fit(country: coc.Location, typed: str) -> int | None:
    """How well a country fits a :func:`_plain` text, the smallest number best: 0 if that's its name, its
    code or a usual name, None if it doesn't fit."""
    name, code = _plain(country.name), country.country_code or ""
    usual = USUAL_NAMES.get(code, ())
    if typed and typed in (name, code.lower(), *usual):
        return 0
    if len(typed) > 2 and any(n.startswith(typed) for n in usual):
        return 1
    if name.replace(" ", "").startswith(typed.replace(" ", "")):  # also "srilanka"
        return 2
    words = iter(name.split())
    if all(any(word.startswith(start) for word in words) for start in typed.split()):  # also "s korea"
        return 3
    return 4 if typed in name else None


def matching_countries(countries: Sequence[coc.Location], text: str) -> list[tuple[int, coc.Location]]:
    """The countries that fit what somebody has typed, the likeliest first, each with how well it does (see
    :func:`_country_fit`)."""
    typed = _plain(text)
    fits = [(_country_fit(c, typed), _plain(c.name), c) for c in countries]
    return [(fit, c) for fit, _, c in sorted((f for f in fits if f[0] is not None), key=lambda f: f[:2])]


def _reminder_on(sub) -> bool:
    try:
        return bool(sub["day_end_reminder"])
    except (KeyError, IndexError):  # rows from before the column existed
        return False


def fit_lines(lines: Sequence[str], limit: int) -> str:
    """Lines joined, cut with "… and N more" to stay within ``limit`` characters."""
    for keep in range(len(lines), -1, -1):
        rest = len(lines) - keep
        text = "\n".join([*lines[:keep], *([f"… and {rest} more"] if rest else [])])
        if len(text) <= limit:
            return text
    return f"{len(lines)} alerts"


def no_dms(interaction: discord.Interaction, subs: Sequence[Mapping[str, Any]]) -> list[str]:
    """The warning for a person's alerts when those to their DMs don't arrive."""
    if all(s["channel_id"] for s in subs) or not refuses_dms(interaction.user.id):
        return []
    return [
        "⚠️ Nothing arrives in your DMs: Discord refused my last message. "
        "Allow direct messages in the server's privacy settings, or pick a channel."
    ]


def alert_edits(
    subs: Sequence[Mapping[str, Any]], changes: Mapping[str, Any], guild_id: int | None
) -> list[tuple[Mapping[str, Any], dict[str, Any]]]:
    """The alerts that /track edit changes, each with what changes in it. A channel and a ping role belong
    to a server, so only alerts set up on it get them, and the role only those in a channel. Refused: a
    change that fits none of the alerts, or one that leaves an alert with nothing on."""
    edits = []
    for s in subs:
        edit = dict(changes)
        if s["guild_id"] != guild_id:
            edit = {k: v for k, v in edit.items() if k not in ("channel_id", "ping_role_id")}
        elif edit.get("ping_role_id") and not edit.get("channel_id", s["channel_id"]):
            del edit["ping_role_id"]
        if not edit:
            continue
        after = {k: s[k] for k in ("attacks", "defenses")} | {"day_end_reminder": _reminder_on(s)} | edit
        if not (after["attacks"] or after["defenses"] or after["day_end_reminder"]):
            raise ResolveError("Turn on at least one of attacks, defenses or the reminder.")
        edits.append((s, edit))
    elsewhere = "That alert was set up in a direct message or another server"
    for change in ("channel_id", "ping_role_id"):
        if change not in changes or any(change in edit for _, edit in edits):
            continue
        if changes[change] is None:
            raise ResolveError(f"{elsewhere}, so its ping role can't be changed here.")
        if change == "ping_role_id" and not any(s["channel_id"] for s in subs):
            raise ResolveError("A ping role only applies to channel alerts.")
        raise ResolveError(f"{elsewhere}. Use `/track add` here instead.")
    return edits


async def _can_manage_sub(interaction: discord.Interaction, sub) -> bool:
    """Managers look after the alerts in their server's channels, not after those to people's DMs."""
    if interaction.user.id in (sub["user_id"], sub["created_by"]):
        return True
    if sub["channel_id"] and interaction.guild_id and interaction.guild_id == sub["guild_id"]:
        return await has_permission(interaction, "bot")
    return False


# ------------------------------------------------------------------ players ClashHero doesn't follow

# Whoever ClashHero follows is read every minute to every 10 minutes. An older profile belongs to somebody
# who left the linked clans, or the Clash API has been down since.
READ_LATELY = timedelta(minutes=15)


@dataclasses.dataclass(frozen=True)
class PlayerNow:
    """A player for a page about them. ``row``: their profile, as in the players table. ``battles`` (and
    ``items``, see :func:`log_reaches`): their battle log, when it was read because ClashHero's records
    don't have what the page is about; ``recorded_at``: then, when they last did (ISO time), and ``away``: the
    days it didn't follow them before that. ``stored``: the API didn't answer, so the records are all there
    is. ``trophies_day``: the legend day the trophies are from, None when today's."""

    row: Mapping[str, Any]
    battles: Sequence[Battle] | None = None
    items: int = 0
    recorded_at: str = ""
    away: Collection[str] = ()
    stored: bool = False
    trophies_day: str | None = None

    def recorded(self, d: repo.WeekDay | repo.SeasonDay, fought: int) -> bool:
        """Whether ClashHero's records have all of a legend day, auto defenses included: it followed them
        until that was over, and the battle log hasn't more battles of it than the day has (``fought``)."""
        over = legend_day_bounds(_noon(d.day))[1].isoformat()
        followed = self.recorded_at >= over and d.day not in self.away
        return followed and d.stats.tracked and fought <= d.stats.fought


async def _player_now(bot, tag: str, day: str | None = None, *, week: bool = False) -> PlayerNow:
    """The player for a page about ``day`` (today by default), or the ranked ``week`` with it: from
    ClashHero's records when they have all of it, else read from the game. While the API is down, as last
    known. Raises its error for somebody ClashHero knows nothing about."""
    row = await bot.db.get_player_row(tag)
    _, whole = await _in_records(bot.db, row, day or legend_day_id(_now()), week)
    if whole:
        return PlayerNow(row)
    if row is not None and maintenance_notice(bot):
        return await _last_known(bot, row)
    try:
        return await _read_player(bot, tag)
    except API_ERRORS as e:
        row = row or await _ranked_row(bot.db, tag)
        if row is None:
            raise
        return await _last_known(bot, row, answered=isinstance(e, coc.NotFound))


async def _player_then(bot, tag: str, day: str) -> PlayerNow:
    """The player for a page about ``day``: in a weekly league that's about the week with it."""
    weekly, _ = await repo.day_kind(bot.db, tag, day)
    return await _player_now(bot, tag, day, week=weekly)


async def _player_viewed(bot, view: str, tag: str, day: str) -> PlayerNow:
    """The player for one of the views of ``day``: the armies are about them then, the others about now."""
    return await (_player_then(bot, tag, day) if view in ("def", "att") else _player_now(bot, tag))


async def _in_records(db, row, day: str, week: bool = False) -> tuple[bool, bool]:
    """Whether ClashHero's records have anything of a player's legend day (or of the ranked ``week`` with
    it), and whether they have all there is to know: it follows them, or did when that was over."""
    if row is None:
        return False, False
    window = ranked_week(_noon(day))
    start, end = (window.start, window.end) if week else legend_day_bounds(_noon(day))
    last = (end - timedelta(days=1)).date().isoformat()
    some = await repo.has_day_data(db, row["player_tag"], start.date().isoformat(), last)
    if not some or row["updated_at"] < min(end, _now() - READ_LATELY).isoformat():
        return some, False
    return True, last not in await _days_away(db, row["player_tag"])


async def _days_away(db, tag: str) -> Collection[str]:
    return await repo.days_away(db, tag, legend_day_id(_now()))


async def _read_player(bot, tag: str) -> PlayerNow:
    """The player and their battle log, read from the game. Nothing about them is stored. Raises coc.py's
    errors (maintenance, not found)."""
    p = await bot.coc.get_player(tag)
    battles, items = await fetch_battles(bot.coc, p.tag)
    row = {
        "player_tag": p.tag,
        "name": p.name,
        "town_hall": getattr(p, "town_hall", None),
        "league": league_name(p),
        "trophies": p.trophies if isinstance(p.trophies, int) else None,
        "clan_tag": getattr(getattr(p, "clan", None), "tag", None),
    }
    before = await bot.db.get_player_row(p.tag)
    read = before["updated_at"] if before is not None else ""
    return PlayerNow(row, battles, items, recorded_at=read, away=await _days_away(bot.db, p.tag))


def _ranked_at(night: str) -> str:
    """When ClashHero reads its ranking of a legend day (ISO time): shortly before that is over."""
    return datetime.combine(date.fromisoformat(night) + timedelta(days=1), LEGEND_RANK_TIMES[0]).isoformat()


async def _ranked_row(db, tag: str) -> Mapping[str, Any] | None:
    """A profile for somebody ClashHero never read, from the latest ranking that has them: it doesn't know
    their name. None without one."""
    nights = await ranks.eod_trophies_by_day(db, tag, "", legend_day_id(_now()))
    if not nights:
        return None
    night = max(nights)
    read = _ranked_at(night)
    if read > _now().isoformat():  # today's top 200
        read = await ranks.top_200_read_at(db)
    return {
        "player_tag": tag,
        "name": tag,
        "town_hall": None,
        "league": LEGEND_ONE,
        "trophies": nights[night],
        "clan_tag": None,
        "updated_at": read,
    }


async def _last_known(bot, row, *, answered: bool = False) -> PlayerNow:
    """A player the API can't be asked about now (or, when it ``answered``, one that is gone): as last
    read, or with the trophies of ClashHero's latest ranking when that has seen them since. A season
    starts everyone at 5000, so without either since then nobody knows their trophies."""
    now, today = _now(), legend_day_id(_now())
    if row["updated_at"] >= legend_day_bounds(now)[0].isoformat():
        return PlayerNow(row, stored=not answered)
    day = legend_day_id(datetime.fromisoformat(row["updated_at"]))
    nights = await ranks.eod_trophies_by_day(bot.db, row["player_tag"], day, today)
    night = max(nights, default=None)
    if night and row["updated_at"] < _ranked_at(night):
        day, row = night, {**row, "trophies": nights[night], "league": LEGEND_ONE}
    if day < game_season(now).id:
        return PlayerNow({**row, "trophies": None}, stored=not answered)
    return PlayerNow(row, stored=not answered, trophies_day=day if day != today else None)


async def _kind(bot, tag: str, day: str, player: PlayerNow) -> tuple[bool, str | None]:
    """(weekly, league) of a legend day, as ``repo.day_kind`` has it from the records; the battle log and
    the league that came with it say it better, but for a week in which ClashHero still read the player."""
    if player.battles is None:
        return await repo.day_kind(bot.db, tag, day)
    week = ranked_week(_noon(day))
    types = [
        b.battle_type for b in player.battles if b.ranked and ranked_week(_noon(b.legend_day)).id == week.id
    ]
    if types:
        return repo.league_then(types, player.row["league"])
    read_then = player.recorded_at >= week.start.isoformat()
    return await repo.day_kind(bot.db, tag, day, None if read_then else player.row["league"])


def _in_log(player: PlayerNow, day: str) -> bool:
    """Whether the battle log tells how a legend day went: it has battles of it, or older ones and so there
    were none. Today it always does."""
    if day == legend_day_id(_now()) or any(b.ranked and b.legend_day == day for b in player.battles):
        return True
    older = any(b.legend_day < day for b in player.battles)
    return older and _log_has(player.battles, player.items, day)


async def _with_log(
    bot, days: Sequence[repo.WeekDay], player: PlayerNow, *, partial: bool = False
) -> list[repo.WeekDay]:
    """Recorded days of Legend League I, each as in the player's battle log where that has it with as many
    battles or more, unless the records have all of it. An earlier day it has lost some battles of counts
    only with ``partial``, for a page that can say so; else just its end, which the day after tells: the
    nightly ranking is read before the last battles and the auto defenses."""
    if player.battles is None:
        return list(days)
    today = legend_day_id(_now())
    told = [d.day for d in days if d.day <= today and _in_log(player, d.day)]
    live = {}
    if told:
        before = (date.fromisoformat(min(told)) - timedelta(days=1)).isoformat()
        live = await _live_days(bot, player, max(before, days[0].day))
    out = []
    for d in days:
        seen = live.get(d.day)
        whole = seen is not None and d.day in told and (partial or d.day == today or not seen.stats.partial)
        fought = seen.stats.fought if whole else -1
        if seen is None or player.recorded(d, fought):
            pass
        elif fought >= d.stats.fought:
            start = None if seen.began_estimated else seen.began
            end, about = (None, seen.end) if seen.estimated else (seen.end, None)
            d = repo.WeekDay(d.day, start, end, seen.stats, about)
        elif not seen.estimated:
            d = dataclasses.replace(d, end=seen.end)
        out.append(d)
    return out


def _known(d: repo.WeekDay | repo.SeasonDay) -> bool:
    """Whether anybody knows how a day went (not one still to come, or that wasn't recorded)."""
    return d.stats.tracked or d.start is not None or d.end is not None


async def _is_followed(db, player: Mapping[str, Any]) -> bool:
    """Whether ClashHero follows somebody: they're in a linked clan, or their account is linked, has alerts
    or is on a live leaderboard."""
    return (
        player["clan_tag"] in await db.all_clan_tags()
        or await db.get_link(player["player_tag"]) is not None
        or player["player_tag"] in await repo.all_tracked_tags(db)
    )


async def _no_record(
    bot, player: PlayerNow, day: str, guild_id: int | None, *, week: bool = False
) -> discord.Embed:
    """What a page says about a day (or ranked ``week``) that neither ClashHero nor the battle log has,
    and why, when that's certain. Above it, whether the API couldn't be asked."""
    when = f"in the week of {E._date(ranked_week(_noon(day)).id)}" if week else f"on {E._date(day)}"
    window = ranked_week(_noon(day)) if week else Window(day, *legend_day_bounds(_noon(day)))
    why = ""
    if not await _is_followed(bot.db, player.row):
        why = NOT_FOLLOWED
    elif player.stored and window.contains(_now()):
        when += " yet"
    elif not is_tracked_ranked(player.row["league"]):
        why = "It records ranked battles from Dragon League 28 up."
    embed = discord.Embed(
        description=no_record(player.row["name"], when, why),
        color=await guild_color(bot, guild_id),
    )
    return with_notice(embed, maintenance_notice(bot) or (NO_ANSWER if player.stored else None))


def _say_stored(bot, embed: discord.Embed, stored: bool) -> None:
    """Say above a page that it's from ClashHero's records, unless it's :func:`_no_record`'s about a day
    that they don't have either."""
    notice = stored_notice(bot, stored)
    if embed.author.name not in (notice, NO_ANSWER):
        with_notice(embed, notice)


def army_battles(
    hits: Sequence[repo.Hit], *, armies: bool = True, estimate: bool = False
) -> list[cards.ArmyBattle]:
    """Battles for the image cards, with each army code decoded when ``armies``. With
    ``estimate`` (Legend I), battles inferred from trophy changes get the stars and % their
    trophies imply, when that's unambiguous."""
    out = []
    for h in hits:
        stars, pct, estimated = h.stars, h.destruction, False
        if estimate and not h.detailed and not h.autofill and (guess := estimate_legend_result(h.trophies)):
            (stars, pct), estimated = guess, True
        out.append(
            cards.ArmyBattle(
                trophies=h.trophies,
                opponent=h.opponent_name,
                opponent_tag=h.opponent_tag,
                opponent_th=h.opponent_th,
                occurred_at=h.occurred_at,
                stars=stars,
                destruction=pct,
                army=parse_army(h.army_share_code) if armies and h.army_share_code else None,
                autofill=h.autofill,
                estimated=estimated or h.estimated,
            )
        )
    return out


def season_card(
    *,
    name: str,
    tag: str,
    window: Window,
    summary: repo.SeasonSummary,
    now: datetime,
    trophies_now: int | None = None,
    trophies_day: str | None = None,
    league: str | None = None,
    day_ranks: Mapping[str, int] | None = None,
    day_ends: Mapping[str, int] | None = None,
    rank_now: int | None = None,
    cut_short: Collection[str] = (),
) -> cards.SeasonCard:
    """What the season card shows, from the season's recorded days. Every legend day of the
    season window gets a point (today's is the trophies now); per-day averages are over the days
    with battles of that kind, without today until it's over and, in Legend I, those recorded only
    in part (``cut_short``); stars count only battles read from the battle log. ``day_ranks``:
    end-of-day global ranks by legend day; ``day_ends``: the trophies in the same rankings, for the
    days that aren't recorded; ``rank_now``: the live global rank (top 200 only), else the card shows
    the latest end-of-day one. ``trophies_day``: the legend day ``trophies_now`` are from when they
    couldn't be read today; the rank is that day's too, and nothing is shown of today."""
    first = window.start.date()
    count = (window.end.date() - first).days
    by_day = {d.day: d for d in summary.days}
    ranks_by_day, counts = day_ranks or {}, _counts(summary.days, day_ends)
    resets = E.weekly_resets(summary, day_ends)
    today = None
    if window.contains(now):
        today = min(count - 1, max(0, (date.fromisoformat(legend_day_id(now)) - first).days))
    known = date.fromisoformat(trophies_day) if trophies_day and today is not None else None
    counted = known or (first + timedelta(days=today) if today is not None else None)
    points = []
    for i in range(count):
        day = first + timedelta(days=i)
        sd, end = by_day.get(day.isoformat()), counts.get(day.isoformat())
        estimated = sd is not None and sd.about is not None and end == sd.about
        if day == counted and trophies_now is not None:
            end, estimated = trophies_now, False
        stats = sd.stats if sd is not None and sd.stats.tracked else None
        played = stats is not None and bool(stats.attacks or stats.defenses)
        weekly = stats.weekly if stats is not None else _is_weekly(league)
        points.append(
            cards.SeasonPoint(
                day,
                end,
                stats.net if played else None,
                offense=stats.offense if stats else 0,
                defense=stats.defense if stats else 0,
                attacks=len(stats.attacks) if stats else 0,
                defenses=len(stats.defenses) if stats else 0,
                rank=ranks_by_day.get(day.isoformat()),
                weekly=weekly,
                tracked=stats is not None,
                partial=day.isoformat() in cut_short,
                reset=day.isoformat() in resets,
                estimated=estimated,
            )
        )
    ends = [p.end for p in points if p.end is not None]
    trophies = ends[-1] if ends else None
    if today is None:
        league = _past_league(league, trophies)
    elif trophies_now is not None:
        trophies = trophies_now
    rank, rank_day = (rank_now, None) if today is not None and rank_now is not None else (None, None)
    if known is not None:
        rank = ranks_by_day.get(known.isoformat())
        rank_day = known if rank is not None else None
    elif rank is None:
        shown = points if today is None else points[: today + 1]
        # A global rank belongs to trophies in Legend I: not to a weekly league's, nor to those after them.
        same = itertools.takewhile(lambda p: p.end is None or _of_legend_one(p.end), reversed(shown))
        latest = next((p for p in same if p.rank is not None), None)
        if latest is not None:
            rank, rank_day = latest.rank, latest.day
    cap = None
    if league is None or is_legend_one(league):
        today_stats = by_day.get(legend_day_id(now)) if today is not None else None
        cap = today_stats.stats.cap if today_stats is not None else daily_attack_cap("Legend I")

    def avg(values: list[int]) -> float | None:
        return sum(values) / len(values) if values else None

    active = [d for d in summary.days if d.stats.attacks or d.stats.defenses]
    running = legend_day_id(now) if today is not None else None
    # Today counts once it's over; before the first day is, its numbers so far are all there is. A day
    # recorded only in part counts when there's no other, and in a weekly league, where all of a week's
    # attacks can be on it.
    over = [d for d in active if d.day != running]
    days = [d for d in over if d.stats.weekly or d.day not in cut_short] or over or active
    return cards.SeasonCard(
        player_name=name,
        player_tag=tag,
        season=season_label(window),
        days=tuple(points),
        today=today,
        trophies=trophies,
        trophies_day=known,
        league=league,
        rank=rank,
        rank_day=rank_day,
        cap=cap,
        offense_per_day=avg([d.stats.offense for d in days if d.stats.attacks]),
        defense_per_day=avg([d.stats.defense for d in days if d.stats.defenses]),
        net_per_day=avg([d.stats.net for d in days]),
        attack_days=sum(1 for d in days if d.stats.attacks),
        defense_days=sum(1 for d in days if d.stats.defenses),
        net_days=len(days),
        attacks=len(summary.all_attacks),
        defenses=len(summary.all_defenses),
        attack_stars=cards.star_counts(h.stars for h in summary.attack_hits),
        defense_stars=cards.star_counts(h.stars for h in summary.defense_hits if not h.autofill),
        auto_defenses=sum(1 for h in summary.defense_hits if h.autofill),
    )


def season_details(summary: repo.SeasonSummary) -> cards.SeasonDetails:
    """The detailed card's extra panels: hero, equipment and army usage over the season's
    attacks that have an army code (battles read from the battle log)."""
    armies = [a for h in summary.attack_hits if h.army_share_code and (a := parse_army(h.army_share_code))]
    return cards.SeasonDetails(
        attacks=len(armies),
        heroes=tuple(hero_usage(armies)),
        army=common_army(armies),
    )


async def _player_clan(bot, player) -> tuple[str | None, bytes | None]:
    """The player's clan name and badge image: the stored clan, else one API call. (None, None)
    when they have no clan; the badge is None when it can't be fetched. Never raises."""
    clan_tag = player["clan_tag"] if player else None
    if not clan_tag:
        return None, None
    name = badge_url = None
    try:
        row = await bot.db.get_clan_row(clan_tag)
        if row is not None:
            name, badge_url = row["name"], row["badge_url"]
        client = getattr(bot, "coc", None)
        if (not name or not badge_url) and client is not None:
            clan = await client.get_clan(clan_tag)
            badge = getattr(clan, "badge", None)
            name = name or clan.name
            badge_url = badge_url or getattr(badge, "medium", None) or getattr(badge, "url", None)
        badge = (await cards.fetch_badges([badge_url])).get(badge_url) if badge_url else None
    except Exception:
        log.debug("Couldn't look up clan %s", clan_tag, exc_info=True)
        badge = None
    return name or None, badge if name else None


LEVEL_KINDS = ("Hero", "Equipment", "Pet")  # the units on the season card's heroes panel


async def _unit_levels(db, tag: str) -> dict[str, int]:
    """The player's hero, equipment and pet levels now, by name, from their stored profile (empty
    when ClashHero has none). Older versions stored the newest pet (the Greedy Raven) as a troop."""
    units = (await db.load_snapshot(f"player:{tag}") or {}).get("units") or {}
    pets = kind_names("pet")
    out = {}
    for key, level in units.items():
        kind, _, name = key.partition(":")
        if (kind in LEVEL_KINDS or (kind == "Troop" and name in pets)) and name and isinstance(level, int):
            out[name] = level
    return out


async def _season_nights(
    bot, tag: str, window: Window, summary: repo.SeasonSummary, player: PlayerNow
) -> tuple[dict[str, int], dict[str, int]]:
    """The player's global rank and trophies at the end of the season's days, by legend day, from the
    nightly rankings. An end in the ``summary`` that their battle log corrected takes its place among the
    others."""
    span = window.start.date().isoformat(), (window.end.date() - timedelta(days=1)).isoformat()
    ends = await ranks.eod_trophies_by_day(bot.db, tag, *span)
    ends = {day: end for day, end in ends.items() if _of_legend_one(end) is not None}
    day_ranks = await ranks.eod_ranks(bot.db, tag, *span)
    if player.battles is not None and window.contains(_now()):
        for d in summary.days:
            if d.end is not None and ends.get(d.day, d.end) != d.end:
                day_ranks[d.day] = await ranks.place(bot.db, d.day, d.end, tag)
    return day_ranks, ends


def _past_league(league: str | None, trophies: int | None) -> str | None:
    """The league beside the ``trophies`` a past season ended with: ``league``, the player's now, if they
    can be from it. Else Legend League I when the player has dropped out of it since, and None when they
    have come up to it, as nobody knows which weekly league they were in before."""
    if trophies is None or is_legend_one(league) == (trophies >= LEGEND_ONE_LOWEST):
        return league
    return None if is_legend_one(league) else LEGEND_ONE


async def _last_count(
    db, tag: str, window: Window, trophies: int | None, days: Sequence[repo.SeasonDay]
) -> bool:
    """Whether the ``trophies`` a season that's over ended with are only ClashHero's last count: the game's
    final ranking isn't stored yet or doesn't have the player. The leagues below Legend I have none, so there
    it's a count from before the end of the season's last day (``days``: the season's)."""
    last_day = legend_day_id(window.end - timedelta(seconds=1))
    if _of_legend_one(trophies) is None:
        return trophies is not None and not any(d.day == last_day and d.end is not None for d in days)
    return last_day not in await ranks.final_trophies(db, tag)


async def _season_image(
    bot,
    tag: str,
    name: str,
    season_id: str,
    summary: repo.SeasonSummary,
    *,
    details: bool = False,
    levels: bool = False,
    player: PlayerNow | None = None,
) -> discord.File | None:
    """The season card for /legends logs (with ``details``, the taller one with heroes and the
    most-used army; with ``levels`` too, the heroes', equipment's and pets' levels now), or None
    (logged) if it can't be drawn."""
    try:
        player = player or await _player_now(bot, tag)
        now = _now()
        window = season_by_id(season_id)
        day_ranks, day_ends = await _season_nights(bot, tag, window, summary, player)
        card = season_card(
            name=name,
            tag=tag,
            window=window,
            summary=summary,
            now=now,
            trophies_now=player.row["trophies"],
            trophies_day=player.trophies_day,
            league=player.row["league"],
            day_ranks=day_ranks,
            day_ends=day_ends,
            rank_now=await ranks.current_rank(bot.db, tag, now) if window.contains(now) else None,
            cut_short=await _season_cut_short(bot, tag, summary.days, day_ends),
        )
        if card.today is None:
            estimated = await _last_count(bot.db, tag, window, card.trophies, summary.days)
            card = dataclasses.replace(card, trophies_estimated=estimated)
        clan_name, clan_badge = await _player_clan(bot, player.row)
        if clan_name:
            clan_tag = player.row["clan_tag"]
            card = dataclasses.replace(card, clan_name=clan_name, clan_tag=clan_tag, clan_badge=clan_badge)
        card = dataclasses.replace(card, icons=await unit_icons.fetch_icons(card.icon_names()))
        if details:
            extra = season_details(summary)
            extra = dataclasses.replace(
                extra,
                icons=await unit_icons.fetch_icons(extra.icon_names()),
                levels=await _unit_levels(bot.db, tag) if levels else None,
            )
            card = dataclasses.replace(card, details=extra)
        png = await asyncio.to_thread(cards.render_legend_season, card)
    except Exception:
        log.exception("Couldn't draw the legend season card for %s in %s", tag, season_id)
        return None
    return discord.File(io.BytesIO(png), filename="legend-season.png")


def _tracked(days: Sequence[repo.WeekDay]) -> bool:
    """Whether anything of the week is recorded: without it nobody knows its battles or total."""
    return any(d.stats.tracked for d in days)


@dataclasses.dataclass(frozen=True)
class RankedWeek:
    """A weekly tournament below Legend I: its days, the player's trophies in it (None when nothing tells,
    as nobody recorded it or the battle log has lost part of a week that's over), and how many of those
    came from battles that are missing from the days."""

    window: Window
    days: list[repo.WeekDay]
    trophies: int | None
    missing: int


async def _recorded_week(
    db,
    tag: str,
    days: Sequence[repo.WeekDay | repo.SeasonDay],
    first_read: datetime | None,
    away: Collection[str],
) -> RankedWeek:
    """The tournament of ``days`` from ClashHero's records, which have the player's trophies at the last
    read of each day. ``first_read``: when it first read them; ``away``: the days it didn't follow them after
    that. Nobody knows the total if it didn't when the week ended, or first read them after it and their
    battle log can have lost battles by then."""
    week, known = ranked_week(_noon(days[0].day)), sum(d.stats.net for d in days)
    last, trophies = next((d for d in reversed(days) if d.start is not None), None), known
    if not await _own_count(db, tag, week, first_read):
        if await repo.log_was_full(db, tag, week):
            return RankedWeek(week, _add_up(days, 0, None, 0, 0), None, 0)
    elif last is not None:
        count = last.end if last.end is not None else last.start
        trophies = _total(week, days, known, count, last.day)
    joined = legend_day_id(first_read) if first_read is not None and first_read > week.start else None
    first, end = _gap(days, trophies - known, joined)
    played = _add_up(days, 0, trophies, first, end)
    if last is not None and days[-1].day in away:  # they can have fought on after that day's last count
        played = [dataclasses.replace(d, end=None, about=d.end) if d.day == last.day else d for d in played]
        return RankedWeek(week, played, None, 0)
    return RankedWeek(week, played, trophies, trophies - known)


async def _own_count(db, tag: str, week: Window, first_read: datetime | None) -> bool:
    """Whether the trophies stored with a weekly tournament are of that week, not of a read after it that
    stored what the battle log still had of it."""
    return first_read is not None and first_read < week.end and not await repo.stored_after(db, tag, week)


def _total(week: Window, days: Sequence[Any], known: int, count: int | None, counted_on: str) -> int:
    """The trophies in a weekly tournament of ``days``. ``count``: the player's when they were last read in
    that week, on the legend day ``counted_on``. They start at 0 on Monday and follow every battle, so they
    are the total, the battles ClashHero missed included. Not when those it knows come to more (``known``),
    as the API can list one before it counts it, nor on Monday before the first battle, when it can still
    show last week's (or those in Legend I, after a demotion)."""
    fought = any(d.stats.attacks or d.stats.defenses for d in days)
    if count is None or count >= LEGEND_ONE_LOWEST or not (fought or counted_on != week.id):
        return known
    return max(known, count)


def _gap(days: Sequence[repo.WeekDay | repo.SeasonDay], missing: int, joined: str | None) -> tuple[int, int]:
    """The first and the last of a recorded tournament's ``days`` (as indexes) that can miss battles, when
    ``missing`` of its trophies are from none of those there are. The API's count at the first and the last
    read of a day is what they add up to until the first one is missing, and that much more after the last.
    ``joined``: the day ClashHero first read the player, if that week had begun: what was missing by then
    came before the oldest battles their log still had."""
    if not missing:
        return len(days), len(days)
    sums = list(itertools.accumulate(d.stats.net for d in days))
    first, last = 0, len(days) - 1
    for i, d in enumerate(days):
        if d.end == sums[i]:  # nothing was missing by that read, nor by the next if it found as much
            first = i + any(after.start == sums[i] for after in days[i + 1 : i + 2])
    for i, d in enumerate(days):
        # With this many battles, the log may have lost some of the day itself before the first read.
        cut = max(len(d.stats.attacks), len(d.stats.defenses)) >= LOG_BATTLES_PER_SIDE
        if i > first and d.start == sums[i] - d.stats.net + missing and not cut:
            last = min(last, i - 1)
        elif i >= first and d.end == sums[i] + missing:
            last = min(last, i)
    if joined and first == 0 and days[last].day <= joined:
        attacks = [i for i, d in enumerate(days) if d.day <= joined for _ in d.stats.attacks]
        defenses = [i for i, d in enumerate(days) if d.day <= joined for _ in d.stats.defenses]
        full = [on[0] for on in (attacks, defenses) if len(on) >= LOG_BATTLES_PER_SIDE]
        last = min(last, max(full) if full else min([*attacks, *defenses], default=last))
    return first, last


def _add_up(
    days: Sequence[repo.WeekDay | repo.SeasonDay], began: int | None, total: int | None, first: int, last: int
) -> list:
    """The ``days`` of a weekly tournament with what each began and ended with, None where nobody knows:
    added up from what the first one ``began`` with, and counted back from the ``total`` after the days
    ``first`` to ``last``, which miss battles. (The stored numbers are the API's count at the time: on
    Monday often last week's, on any day one behind the battles.)"""
    nets, out = [d.stats.net for d in days], []
    for i, d in enumerate(days):
        up = began + sum(nets[:i]) if began is not None else None
        back = total - sum(nets[i:]) if total is not None else None
        start = up if i <= first else back if i > last else None
        end = up if i < first else back if i >= last else None
        if _known(d):
            d = dataclasses.replace(d, start=start, end=end + nets[i] if end is not None else None)
        out.append(d)
    return out


async def _first_read(db, tag: str) -> datetime | None:
    names = await db.name_history(tag)
    return datetime.fromisoformat(names[0]["first_seen"]) if names else None


async def _stored_week(bot, tag: str, day: str) -> RankedWeek:
    """The weekly tournament with ``day``, from ClashHero's records."""
    days = await repo.week_days(bot.db, tag, ranked_week(_noon(day)).start)
    first_read, away = await _first_read(bot.db, tag), await _days_away(bot.db, tag)
    week = await _recorded_week(bot.db, tag, days, first_read, away)
    return week if _tracked(days) else dataclasses.replace(week, trophies=None)


async def _week_record(bot, tag: str, day: str, player: PlayerNow) -> RankedWeek:
    """The weekly tournament with ``day`` for a page about it: as recorded until ClashHero last read the
    player, and from then on with the days that their battle log has more battles of, or knows to be
    without any, and the trophies read with it."""
    stored = await _stored_week(bot, tag, day)
    if player.battles is None:
        return stored
    week, today = stored.window, legend_day_id(_now())
    seen = [repo.live_day_stats(tag, player.battles, d.day, cap=None) for d in stored.days]
    followed = 0
    for i, d in enumerate(stored.days):
        if player.recorded(d, seen[i].fought):
            followed = i + 1
        elif _in_log(player, d.day):
            break
        else:  # nobody knows all of it, as before they joined, but the days after it can be recorded
            d.stats.partial = True
    before, days = stored.days[:followed], []
    for d, live in zip(stored.days[followed:], seen[followed:], strict=True):
        if d.day <= today:
            behind = live.fought < d.stats.fought  # it lacks battles that ClashHero has
            if _in_log(player, d.day) and not behind:
                d = dataclasses.replace(d, stats=live)
            d.stats.partial = behind or not _log_has(player.battles, player.items, d.day)
        days.append(d)
    if not days:
        return stored
    began = before[-1].end if before else 0
    known = sum(d.stats.net for d in (*before, *days))
    added = known if began is None else began + sum(d.stats.net for d in days)
    lost = [i for i, d in enumerate(days) if d.stats.partial]
    if week.contains(_now()):
        # On Monday the count can still be last week's, also some minutes after the first battle.
        count = player.row["trophies"] if lost or today != week.id else None
        trophies = _total(week, before + days, added, count, today)
    else:
        trophies = None if lost or began is None else added
    if trophies == added:
        lost = [len(days)]
    days = _add_up(days, began, trophies, lost[0] if lost else 0, lost[-1] if lost else 0)
    return RankedWeek(week, before + days, trophies, trophies - known if trophies is not None else 0)


async def _day_trophies(bot, tag: str, day: str, weekly: bool) -> tuple[int | None, int | None]:
    """The trophies a recorded day began and ended with; in a weekly tournament as in /legends week."""
    if weekly:
        return next((d.start, d.end) for d in (await _stored_week(bot, tag, day)).days if d.day == day)
    return await _legend_day_trophies(bot.db, tag, day)


def _of_legend_one(trophies: int | None) -> int | None:
    """Recorded trophies of a day in Legend I, unless they can't be from it: the first read after a
    demotion stored the count of the league below."""
    return trophies if trophies is not None and trophies >= LEGEND_ONE_LOWEST else None


async def _legend_day_trophies(db, tag: str, day: str) -> tuple[int | None, int | None]:
    """The trophies a day in Legend I began and ended with, as far as they're known."""
    start, end = await repo.day_trophies(db, tag, day)
    return _of_legend_one(start), _of_legend_one(end)


async def _clan_day(bot, clan_tag: str, day: str) -> list[dict]:
    """A clan's recorded day by member, with the trophies that their own pages show for it."""
    rows = await repo.clan_day_rows(bot.db, clan_tag, day)
    for r in rows:
        r["start"], r["end"] = await _day_trophies(bot, r["player_tag"], day, r["weekly"])
    return sorted(rows, key=lambda r: trophy_order(r["league"], r["end"]))


def _legend_days(days: Sequence[repo.WeekDay | repo.SeasonDay]) -> list:
    """The days of a week in Legend I, as recorded."""
    return [dataclasses.replace(d, start=_of_legend_one(d.start), end=_of_legend_one(d.end)) for d in days]


async def _season_summary(db, tag: str, season_id: str) -> repo.SeasonSummary:
    """The season's recorded days; those of weekly tournaments begin and end as in /legends week."""
    summary = await repo.season_summary(db, tag, season_id)
    first_read, away = await _first_read(db, tag), await _days_away(db, tag)
    days = []
    for _, group in itertools.groupby(summary.days, lambda d: ranked_week(_noon(d.day)).id):
        week = list(group)
        if week[0].stats.weekly:
            week = _all_days(tag, week, ranked_week(_noon(week[0].day)))
            days += filter(_known, (await _recorded_week(db, tag, week, first_read, away)).days)
        else:
            days += _legend_days(week)
    return repo.SeasonSummary(days)


def _counts(days: Sequence[repo.SeasonDay], nights: Mapping[str, int] | None = None) -> dict[str, int]:
    """The trophies each day ended with, from the nightly rankings (``nights``) if it wasn't recorded. Where
    nobody knows them, as on the day a player left while in a weekly league, it's ClashHero's last count."""
    ends = {d.day: d.end for d in days if d.end is not None}
    return {d.day: d.about for d in days if d.about is not None} | dict(nights or {}) | ends


async def _player_seasons(db, tag: str) -> list[dict[str, Any]]:
    """``repo.player_seasons``, with whether each final is ``certain``: the game's own, or below Legend
    League I, which has none, the count at the end of the season's last day. A season spent there has the
    trophies of /legends logs: those stored with a Sunday can be from after the weekly reset, with a Monday
    from before it, and an idle account's are 5000."""
    seasons = await repo.player_seasons(db, tag)
    for s in seasons:
        s["certain"] = s["official"]
        if s["official"]:
            continue
        window = season_by_id(s["season_id"])
        days = (await _season_summary(db, tag, window.id)).days
        if (s["final_trophies"] or 0) >= LEGEND_ONE_LOWEST and not all(d.stats.weekly for d in days):
            continue  # only its days in Legend League I count
        counts = _counts(days, await ranks.eod_trophies_by_day(db, tag, window.id, _last_day(window)))
        s["final_trophies"] = counts[max(counts)] if counts else None
        s["peak_trophies"] = max(counts.values(), default=None)
        if not window.contains(_now()):
            s["certain"] = not await _last_count(db, tag, window, s["final_trophies"], days)
    return seasons


def _all_days(tag: str, days: Sequence[repo.SeasonDay], window: Window) -> list[repo.SeasonDay]:
    """The recorded ``days`` of a ranked week or a season, with those nobody recorded: they can have had
    battles too."""
    recorded, blank = {d.day: d for d in days}, repo.DayStats(tag, tracked=False)
    count = (window.end - window.start).days
    ids = [(window.start + timedelta(days=i)).date().isoformat() for i in range(count)]
    return [recorded.get(day) or repo.SeasonDay(day, None, None, blank) for day in ids]


async def _with_today(bot, tag: str, summary: repo.SeasonSummary, player: PlayerNow) -> repo.SeasonSummary:
    """The current season's recorded days, and from the battle log today and every finished day it has all
    of. Below Legend League I they are as in /legends week, the day ClashHero last read the player too: the
    trophies stored with it are those of then, not what it ended with."""
    if player.battles is None:
        return summary
    today, season = legend_day_id(_now()), _all_days(tag, summary.days, game_season(_now()))
    days = await _with_log(bot, season, player)
    for week in (d.day for d in season[::7] if d.day <= today):
        if (await _kind(bot, tag, week, player))[0]:
            days += (await _week_record(bot, tag, week, player)).days
    by_day = {d.day: d for d in summary.days}
    for d in filter(_known, days):
        if d.day in by_day or d.day == today or not d.stats.partial:
            by_day[d.day] = repo.SeasonDay(d.day, d.start, d.end, d.stats)
    return repo.SeasonSummary([by_day[day] for day in sorted(by_day)])


async def _day_record(bot, tag: str, day: str, player: PlayerNow) -> repo.WeekDay | None:
    """A day in Legend League I for a page about it, from ClashHero's records or the player's battle log
    (which may have lost some of it, see ``stats.partial``); None when neither has it."""
    start, end = await _legend_day_trophies(bot.db, tag, day)
    recorded = repo.WeekDay(day, start, end, await repo.day_stats(bot.db, tag, day))
    [record] = await _with_log(bot, [recorded], player, partial=True)
    return record if _known(record) or (player.battles is not None and _in_log(player, day)) else None


def _week_cap(league: str | None, days: Sequence[repo.WeekDay]) -> int | None:
    """The week's limit of attacks (and of defenses), None when it isn't known: only the league the
    player is in now is stored, and a past week over its limit was played in a higher one."""
    cap = weekly_attack_cap(league)
    most = max(sum(len(d.stats.attacks) for d in days), sum(len(d.stats.defenses) for d in days))
    return cap if cap and most <= cap else None


async def _country_flag(bot, tag: str) -> bytes | None:
    """The flag of the player's country (once seen in its top 200, the only way the API tells us
    their country; kept after they drop out), or None. Never raises: the image is drawn without it."""
    try:
        country = await ranks.player_country(bot.db, tag)
        return await country_flags.fetch_flag(country.country_code) if country else None
    except Exception:
        log.debug("Couldn't get the country flag of %s", tag, exc_info=True)
        return None


async def _week_image(
    tag: str,
    name: str,
    league: str | None,
    days: Sequence[repo.WeekDay],
    trophies: int | None,
    rank: int | None = None,
    flag: bytes | None = None,
    window: Window | None = None,
) -> discord.File | None:
    """The weekly-tournament grid (the game's battle log for tiers below Legend I), or None
    (logged) if it can't be drawn. ``window``: the week, for a reply that is only the image: once it's
    over, the picture says which one it was."""
    try:
        png = await asyncio.to_thread(
            cards.render_ranked_week,
            player_name=name,
            player_tag=tag,
            trophies=trophies,
            cap=_week_cap(league, days),
            attacks=army_battles([h for d in days for h in d.stats.hits("attack")], armies=False),
            defenses=army_battles([h for d in days for h in d.stats.hits("defense")], armies=False),
            trophy_icon=await unit_icons.fetch_trophy_icon(),
            rank=rank,
            flag=flag,
            tracked=_tracked(days),
            when=E.week_period(window.id) if window is not None and window.end <= _now() else None,
        )
    except Exception:
        log.exception("Couldn't draw the ranked week card for %s", tag)
        return None
    return discord.File(io.BytesIO(png), filename="ranked-week.png")


async def _day_start(db, tag: str, day: str, start: int | None) -> int | None:
    """Trophies at the beginning of a legend day (BOD): the day's recorded start, else the end of
    the day before (an untracked start). Resets (season, weekly floor) and promotions to Legend I
    are already applied to the recorded start by the collector."""
    if start is not None:
        return start
    prev = await repo.legend_day_row(db, tag, (date.fromisoformat(day) - timedelta(days=1)).isoformat())
    return _of_legend_one(prev["end_trophies"]) if prev is not None else None


async def _previous_end(db, tag: str, day: str, start: int | None) -> int | None:
    """EOD on today's card: the end of the day before, as that day's card shows it. After a
    Monday reset it isn't where today began: the day ends (auto defenses included) before the
    weekly floor or season reset sets 5000. Today's start when there's no such end, or on a
    promotion day (the day before counted a lower tier's tournament)."""
    before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    end = _of_legend_one(await repo.day_end(db, tag, before))
    return start if end is None or await repo.first_legend_days(db, day, [tag]) else end


def _is_monday(day: str) -> bool:
    """Whether ``day`` is the first of a ranked week. For minutes after its reset, once for 45, the game can
    still show everybody's count from before it."""
    return ranked_week(_noon(day)).id == day


def _total_now(day: str, count: int | None, end: int | None) -> int | None:
    """A player's trophies today: the game's ``count``, but on a Monday what the day has come to (``end``)."""
    return end if end is not None and (count is None or _is_monday(day)) else count


def _was_reset(day: str, began: int | None, before: int | None) -> bool:
    """Whether a Monday began at 5000 again and not where the day ``before`` ended: everybody in a new
    season, else whoever was below."""
    return _is_monday(day) and began == LEGEND_RESET_TROPHIES and before not in (None, began)


def _season_begins(day: str) -> bool:
    """Whether ``day`` is a season's first: the rank from the night before is last season's, and belongs to
    other trophies than the 5000 everybody begins with."""
    return game_season(_noon(day)).id == day


async def _legend_day_file(
    tag: str,
    *,
    name: str,
    day: str,
    today: bool,
    trophies: int | None,
    stats: repo.DayStats,
    estimate: bool,
    rank: int | None,
    eod: int | None,
    eod_rank: int | None,
    flag: bytes | None,
    bod: int | None = None,
    bod_rank: int | None = None,
    eod_estimated: bool = False,
    bod_estimated: bool = False,
    reset: bool = False,
) -> discord.File | None:
    """The Legend I battle-log card as a file, or None (logged) if it can't be drawn."""
    try:
        png = await asyncio.to_thread(
            cards.render_legend_day,
            player_name=name,
            player_tag=tag,
            day=day,
            today=today,
            trophies=trophies,
            cap=stats.cap,
            attacks=army_battles(stats.hits("attack"), armies=False, estimate=estimate),
            defenses=army_battles(stats.hits("defense"), armies=False, estimate=estimate),
            trophy_icon=await unit_icons.fetch_trophy_icon(),
            rank=rank,
            eod=eod,
            eod_rank=eod_rank,
            eod_estimated=eod_estimated,
            flag=flag,
            bod=bod,
            bod_rank=bod_rank,
            bod_estimated=bod_estimated,
            tracked=stats.tracked,
            reset=reset,
        )
    except Exception:
        log.exception("Couldn't draw the legend day card for %s on %s", tag, day)
        return None
    return discord.File(io.BytesIO(png), filename="legend-day.png")


async def _day_reply(
    bot, tag: str, day: str, guild_id: int | None, week: RankedWeek | None = None
) -> tuple[discord.Embed | None, discord.File | None]:
    """The /legends day reply: just the image, as (None, file): the battle-log list for a day in
    Legend I (and unknown tiers), the weekly-tournament grid containing it for one in a tier below
    (``week``, when it's been worked out), as the game shows them. When the image can't be drawn, (the
    text embed, None)."""
    player = await bot.db.get_player_row(tag)
    name = player["name"] if player else tag
    weekly, league = kind = await repo.day_kind(bot.db, tag, day)
    stats = await repo.day_stats(bot.db, tag, day, kind)
    if weekly:
        week = week or await _stored_week(bot, tag, day)
        start, end = next((d.start, d.end) for d in week.days if d.day == day)
    else:
        start, end = await _legend_day_trophies(bot.db, tag, day)
    now = _now()
    rank = await ranks.current_rank(bot.db, tag, now=now)
    flag = await _country_flag(bot, tag)
    file = None
    if weekly:
        file = await _week_image(tag, name, league, week.days, week.trophies, rank, flag, week.window)
    else:
        today = day == legend_day_id(now)
        trophies = end
        bod = bod_rank = None
        if today:  # EOD: the end of the previous day, with its rank
            eod = await _previous_end(bot.db, tag, day, start)
            eod_rank = await ranks.eod_rank(
                bot.db, tag, (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            )
            total = (await _last_known(bot, player)).row["trophies"] if player else None
            trophies = _total_now(day, total, trophies)
        else:
            eod = trophies
            eod_rank = await ranks.eod_rank(bot.db, tag, day)
            bod = await _day_start(bot.db, tag, day, start)
            if bod is not None and not _season_begins(day):
                prev_day = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
                bod_rank = await ranks.eod_rank(bot.db, tag, prev_day)
        file = await _legend_day_file(
            tag,
            name=name,
            day=day,
            today=today,
            trophies=trophies,
            stats=stats,
            estimate=is_legend_one(league),
            rank=rank,
            eod=eod,
            eod_rank=eod_rank,
            flag=flag,
            bod=bod,
            bod_rank=bod_rank,
            reset=today and _was_reset(day, start, eod),
        )
    if file is not None:
        return None, file
    color = await guild_color(bot, guild_id)
    return E.day_embed(name=name, tag=tag, day=day, stats=stats, start=start, end=end, color=color), None


async def _armies_card(
    bot, tag: str, day: str, kind: str, guild_id: int | None, player: PlayerNow | None = None
) -> tuple[discord.Embed, bytes | None]:
    """The /legends armies reply: an embed and the PNG card, or the embed alone (listing the
    battles as text) if the card can't be drawn, or nobody knows the day. Below Legend I it's about the
    ranked week with ``day``, up to that day: the card only has room for the latest battles, so an earlier
    day shows older ones."""
    player = player or await _player_then(bot, tag, day)
    weekly, league = await _kind(bot, tag, day, player)
    name, today = player.row["name"], legend_day_id(_now())
    period, through, estimated, note = None, False, False, None
    if weekly:
        week = await _week_record(bot, tag, day, player)
        if not any(map(_known, week.days)):
            return await _no_record(bot, player, day, guild_id, week=True), None
        days = [d for d in week.days if d.day <= day]
        through = day < min(today, _last_day(week.window))
        period = E.week_period(week.window.id, day if through else None)
        hits, tracked = [h for d in days for h in d.stats.hits(kind)], _tracked(days)
        cap = _week_cap(league, week.days)
        trophies, missing = week.trophies, week.missing
        if through and (trophies := days[-1].end) is not None:
            missing = trophies - sum(d.stats.net for d in days)
        if missing:
            note = E.BATTLES_MISSING
        elif trophies is None and week.trophies is None:
            note = _lost_note(week, player)
    else:
        record = await _day_record(bot, tag, day, player)
        if record is None:
            return await _no_record(bot, player, day, guild_id), None
        stats = record.stats
        hits, tracked, cap = stats.hits(kind), stats.tracked, stats.cap
        trophies = record.end if record.end is not None else record.about
        estimated = trophies != record.end
        if stats.partial:
            note = _partial_note(name, "this day")
        if day == _eve() and (open_ := await _not_final_yet(bot, tag)):
            note = "\n".join(filter(None, (open_, note)))
    card = None
    try:
        battles = army_battles(hits)
        shown = battles[-cards.MAX_CARD_BATTLES :]
        units = {n for b in shown if b.army for n in b.army.names()}
        icons = await unit_icons.fetch_icons([unit_icons.TROPHY_ICON, unit_icons.STAR_ICON, *units])
        values = [h.trophies for h in hits]
        card = await asyncio.to_thread(
            cards.render_legend_armies,
            kind=kind,
            player_name=name,
            player_tag=tag,
            day=day,
            trophies=trophies,
            trophies_estimated=estimated,
            total=sum(values) if tracked else None,
            count=E.count(values, cap) if tracked else None,
            battles=battles,
            icons=icons,
            now=_now(),
            today=day == today,
            period=period,
            through=through,
        )
    except Exception:
        log.exception("Couldn't draw the legend armies card for %s on %s", tag, day)
    embed = E.armies_embed(
        name=name,
        tag=tag,
        day=day,
        kind=kind,
        hits=hits,
        cap=cap,
        trophies=trophies,
        estimated=estimated,
        color=await guild_color(bot, guild_id),
        battles=card is None,
        tracked=tracked,
        period=period,
        through=through,
    )
    if note:
        embed.description += f"\n{note}"
    return embed, card


# ------------------------------------------------------------------ /legends logs views and buttons

# One row under /legends logs and /legends armies switches the message between four views of a
# player's day: "day" (the day at a glance), "season" (the season's day by day history, where
# /legends logs opens), "def" and "att" (the armies card for that day). The shown day or season
# button refreshes it. custom_id: lg:v:<view>:<tag without #>:<YYYY-MM-DD>.
LEGEND_VIEWS = ("day", "season", "def", "att")
VIEW_LABELS = {
    "day": "Today",  # see _day_name
    "season": "Season history",
    "def": "Defense Armies",
    "att": "Attack Armies",
}
VIEW_EMOJIS = {
    "day": (("ui_stopwatch",), "⏱️"),
    "season": (("ui_clan_games",), "📈"),
    "def": (("ui_shield",), "🛡️"),
    "att": (("ui_sword",), "⚔️"),
}
LEGEND_VIEW_TEMPLATE = (
    r"lg:v:(?P<view>day|season|def|att):(?P<tag>[0289PYLQGRJCUV]{3,15}):(?P<day>\d{4}-\d{2}-\d{2})"
    r"(?::(?P<details>d)(?P<levels>l)?)?"
)
_LEGEND_VIEW_RE = re.compile(LEGEND_VIEW_TEMPLATE)


def legend_view_id(view: str, tag: str, day: str, *, details: bool = False, levels: bool = False) -> str:
    """custom_id of a view button: ``lg:v:season:2PQ8VLYC0:2026-11-07``, plus ``:d`` when the
    message shows the detailed season card, ``:dl`` with levels too (so every button keeps them).
    Levels are drawn on the detailed card, so they bring the details along."""
    if view not in LEGEND_VIEWS:
        raise ValueError(f"unknown legend view {view!r}")
    flags = ":dl" if levels else ":d" if details else ""
    return f"lg:v:{view}:{tag.lstrip('#').upper()}:{day}{flags}"


def parse_legend_view_id(custom_id: str) -> tuple[str, str, str, bool, bool] | None:
    """(view, "#TAG", "YYYY-MM-DD", details, levels) from a view button's custom_id, or None."""
    m = _LEGEND_VIEW_RE.fullmatch(custom_id)
    return (m["view"], f"#{m['tag']}", m["day"], bool(m["details"]), bool(m["levels"])) if m else None


def _game_emoji(names: Sequence[str], fallback: str) -> discord.PartialEmoji | str:
    """A button's icon: the first of ``names`` uploaded as a game-icon app emoji, else the
    Unicode ``fallback``."""
    for name in names:
        emoji = discord.PartialEmoji.from_str(EMOJIS.get(name)) if EMOJIS.get(name) else None
        if emoji is not None and emoji.id:  # only a well-formed custom emoji
            return emoji
    return fallback


def _view_emoji(view: str) -> discord.PartialEmoji | str:
    return _game_emoji(*VIEW_EMOJIS[view])


def _pressed_day(item: discord.ui.Button, day: str) -> str:
    """The day a pressed button leads to: the one in its id, or today if that's what the button is called.
    Its message can be from yesterday or last week. "Last season" is the one that is over by now."""
    if item.label == "Last season":
        return _last_day(previous_game_season(_now()))
    return legend_day_id(_now()) if item.label in ("Today", "This Week", "This season") else day


def _day_name(day: str, *, weekly: bool) -> str:
    """What the button to a day's view is called: "Today" or the date. In a ``weekly`` league that view has
    the whole week: "This Week" or "Week of Dec 14"."""
    if weekly:
        week = ranked_week(_noon(day))
        return "This Week" if week.contains(_now()) else f"Week of {E._date(week.id)}"
    return VIEW_LABELS["day"] if day == legend_day_id(_now()) else _day_label(day)


class LegendViewButton(discord.ui.DynamicItem[discord.ui.Button], template=LEGEND_VIEW_TEMPLATE):
    """Switches a /legends logs or /legends armies message to another view of the player's day.
    Whoever ran the command (or anyone, on a private reply) switches the message in place;
    anyone else gets the view as a private reply, so a shared message never changes under other
    people. Persistent: works on old messages after a restart. ``weekly``: of a day in a weekly league.
    ``label``: on a button to another season, without an icon as under /clan donations."""

    def __init__(
        self,
        view: str,
        tag: str,
        day: str,
        *,
        current: bool = False,
        details: bool = False,
        levels: bool = False,
        weekly: bool = False,
        label: str | None = None,
    ) -> None:
        icon = None if label else _view_emoji(view)
        if label is None:
            label = _day_name(day, weekly=weekly) if view == "day" else VIEW_LABELS[view]
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary if current else discord.ButtonStyle.secondary,
                disabled=current and view in ("def", "att"),  # the shown day or season refreshes
                emoji=icon,
                custom_id=legend_view_id(view, tag, day, details=details, levels=levels),
            )
        )
        self.target, self.tag, self.day = view, f"#{tag.lstrip('#')}", day
        self.details, self.levels = details or levels, levels

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        details, levels = bool(match["details"]), bool(match["levels"])
        day = _pressed_day(item, match["day"])
        return cls(match["view"], match["tag"], day, details=details, levels=levels)

    async def callback(self, interaction: discord.Interaction) -> None:
        in_place = _owns_message(interaction)
        try:
            if in_place:
                await interaction.response.defer()
            else:
                await interaction.response.defer(ephemeral=True, thinking=True)
            page = await _view_page(
                interaction.client,
                interaction.guild_id,
                self.target,
                self.tag,
                self.day,
                details=self.details,
                levels=self.levels,
            )
            if in_place:
                await interaction.edit_original_response(
                    embed=page["embed"],
                    attachments=[page["file"]] if "file" in page else [],
                    view=page["view"],
                )
            else:
                await interaction.followup.send(**page, ephemeral=True)
        except Exception as e:  # buttons have no command error handler
            await send_error(interaction, e)


def legend_view_row(
    current: str, tag: str, day: str, *, details: bool = False, levels: bool = False, weekly: bool = False
) -> discord.ui.View:
    """Today (This Week when ``weekly``) · Season history · Defense Armies · Attack Armies; ``current``
    highlighted. ``details``/``levels``: the buttons keep the detailed season card, and its levels."""
    view = discord.ui.View(timeout=None)
    keep = {"details": details, "levels": levels, "weekly": weekly}
    for name in LEGEND_VIEWS:
        view.add_item(LegendViewButton(name, tag, day, current=name == current, **keep))
    return view


async def _view_row(
    bot, current: str, tag: str, day: str, player: PlayerNow, *, details: bool = False, levels: bool = False
) -> discord.ui.View:
    """The buttons of ``legend_view_row``, under a page about ``player``. Under a season's history also one
    to the season before, when ClashHero knows anything of it, and under an older one the way back to this
    season."""
    weekly, _ = await _kind(bot, tag, day, player)
    row = legend_view_row(current, tag, day, details=details, levels=levels, weekly=weekly)
    if current != "season":
        return row
    label, to = "This season", legend_day_id(_now())
    if game_season(_noon(day)).contains(_now()):
        before = previous_game_season(_now())
        label, to = "Last season", _last_day(before)
        if before.id not in await repo.seasons_for_player(bot.db, tag):
            if not await ranks.eod_trophies_by_day(bot.db, tag, before.id, to):
                return row
    row.add_item(LegendViewButton("season", tag, to, details=details, levels=levels, label=label))
    return row


def _day_label(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%b %d}"


async def _logs_day_view(
    bot, tag: str, day: str, guild_id: int | None, player: PlayerNow | None = None
) -> discord.Embed:
    """The day at a glance: summary and every battle of that legend day (for a day in a tier below
    Legend I, of the weekly tournament containing it)."""
    player = player or await _player_now(bot, tag, day)
    weekly, league = await _kind(bot, tag, day, player)
    common = dict(
        name=player.row["name"],
        tag=tag,
        town_hall=player.row["town_hall"],
        league=league,
        now=_now(),
        color=await guild_color(bot, guild_id),
    )
    if weekly:
        week = await _week_record(bot, tag, day, player)
        if not any(map(_known, week.days)):
            return await _no_record(bot, player, day, guild_id, week=True)
        span = E.week_span(week.window.id)
        embed = E.legends_today_embed(
            author=f"{league} · Week {span}" if league else f"Ranked week {span}",
            trophies=week.trophies,
            attacks=[h for d in week.days for h in d.stats.hits("attack")],
            defenses=[h for d in week.days for h in d.stats.hits("defense")],
            cap=_week_cap(league, week.days),
            start=None,  # it began at 0, and the trophies line says where it stands
            end=None,
            footer=span,
            weekly=True,
            missing=week.missing,
            trophies_day=player.trophies_day if week.window.contains(_now()) else None,
            over=not week.window.contains(_now()),
            **common,
        )
        if week.trophies is None:
            embed.description = f"{_lost_note(week, player)}\n{embed.description}"
        return embed
    record = await _day_record(bot, tag, day, player)
    if record is None:
        return await _no_record(bot, player, day, guild_id)
    stats, end = record.stats, record.end if record.end is not None else record.about
    estimated = end != record.end
    today = day == legend_day_id(_now())
    trophies = _total_now(day, player.row["trophies"], end) if today else end
    note = None if stats.tracked else NOT_RECORDED
    if not stats.partial and await _days_cut_short(bot, tag, [record], player):  # else it says so below
        note = _cut_short_note(player.row["name"])
    embed = E.legends_today_embed(
        author=f"{league or 'Legend League'} · {'Today' if today else _day_label(day)}",
        trophies=trophies,
        attacks=stats.hits("attack"),
        defenses=stats.hits("defense"),
        cap=stats.cap,
        start=record.start,
        end=end,
        end_estimated=estimated,
        footer=_day_label(day),
        estimate=is_legend_one(league),
        tracked=stats.tracked,
        note=note,
        over=not today,
        **common,
    )
    if stats.partial:
        embed.description = f"{_partial_note(player.row['name'], 'this day')}\n{embed.description}"
    return embed


async def _logs_season_view(
    bot,
    tag: str,
    name: str,
    season_id: str,
    summary: repo.SeasonSummary,
    guild_id: int | None,
    player: PlayerNow,
) -> discord.Embed:
    """The season's history: won battles and a day-by-day table."""
    window = season_by_id(season_id)
    now = _now()
    today = None
    if window.contains(now):
        today = (date.fromisoformat(legend_day_id(now)) - window.start.date()).days
    day_ranks, day_ends = await _season_nights(bot, tag, window, summary, player)
    trophies = player.row["trophies"] if today is not None else None
    if trophies is None:
        known = _counts(summary.days, day_ends)
        trophies = known[max(known)] if known else None
    league = player.row["league"]
    return E.season_logs_embed(
        name=name,
        tag=tag,
        town_hall=player.row["town_hall"],
        league=league if today is not None else _past_league(league, trophies),
        trophies=trophies,
        trophies_day=player.trophies_day if today is not None else None,
        trophies_estimated=today is None and await _last_count(bot.db, tag, window, trophies, summary.days),
        window=window,
        summary=summary,
        today=today,
        now=now,
        color=await guild_color(bot, guild_id),
        ranks=day_ranks,
        ends=day_ends,
        rank_now=await ranks.current_rank(bot.db, tag, now) if today is not None else None,
        cut_short=await _season_cut_short(bot, tag, summary.days, day_ends),
    )


async def render_legend_view(
    bot,
    guild_id: int | None,
    view: str,
    tag: str,
    day: str,
    *,
    details: bool = False,
    levels: bool = False,
    player: PlayerNow | None = None,
) -> tuple[discord.Embed, discord.File | None]:
    """(embed, image file or None) for one of the four views of a player's day. ``details``:
    the day and season views get the detailed season card; ``levels``: with the heroes', equipment's
    and pets' levels on it (details included)."""
    player = player or await _player_viewed(bot, view, tag, day)
    if view in ("def", "att"):
        kind = "defense" if view == "def" else "attack"
        embed, card = await _armies_card(bot, tag, day, kind, guild_id, player)
        _say_stored(bot, embed, player.stored)
        if card is None:
            return embed, None
        embed.set_image(url="attachment://armies.png")
        return embed, discord.File(io.BytesIO(card), filename="armies.png")
    season = game_season(_noon(day))
    summary = await _season_summary(bot.db, tag, season.id)
    if season.contains(_now()):
        summary = await _with_today(bot, tag, summary, player)
    name, stored = player.row["name"], player.stored
    if view == "day":
        of_day = player
        if player.battles is None and day != legend_day_id(_now()):  # their log may have more of it
            of_day = await _player_then(bot, tag, day)
        embed, stored = await _logs_day_view(bot, tag, day, guild_id, of_day), stored or of_day.stored
    today = next((d for d in summary.days if d.day == legend_day_id(_now())), None)
    if today is not None and today.end is not None and (today.stats.weekly or _is_monday(today.day)):
        # In a weekly tournament that's its total. The game's count can still be last week's on Monday.
        player = dataclasses.replace(player, row={**player.row, "trophies": today.end})
    if view != "day":
        embed = await _logs_season_view(bot, tag, name, season.id, summary, guild_id, player)
    if season.contains(_noon(_eve())) and (note := await _not_final_yet(bot, tag)):
        embed.description = f"{note}\n{embed.description}"
    _say_stored(bot, embed, stored)
    file = await _season_image(
        bot, tag, name, season.id, summary, details=details or levels, levels=levels, player=player
    )
    if file is not None:
        embed.set_image(url="attachment://legend-season.png")
    return embed, file


async def _view_page(
    bot, guild_id: int | None, view: str, tag: str, day: str, *, details: bool = False, levels: bool = False
) -> dict[str, Any]:
    """Keyword arguments sending a view with its buttons, all from one read of the player: whoever ClashHero
    doesn't follow can have changed leagues since, and the name of the first button goes by the league."""
    player = await _player_viewed(bot, view, tag, day)
    embed, file = await render_legend_view(
        bot, guild_id, view, tag, day, details=details, levels=levels, player=player
    )
    add_maintenance_notice(bot, embed)
    row = await _view_row(bot, view, tag, day, player, details=details, levels=levels)
    out: dict[str, Any] = {"embed": embed, "view": row}
    if file is not None:
        out["file"] = file
    return out


async def _send_view(
    interaction: discord.Interaction,
    view: str,
    tag: str,
    day: str,
    *,
    details: bool = False,
    levels: bool = False,
) -> None:
    """Send a view (after the command deferred) with the row of view buttons under it."""
    page = await _view_page(
        interaction.client, interaction.guild_id, view, tag, day, details=details, levels=levels
    )
    await interaction.followup.send(**page)


# ------------------------------------------------------------------ day cards and their buttons

# Every day card ClashHero sends (an alert's Legend Day / Opponent Day, the one-hour reminder,
# /legends day) carries a row: Yesterday ⇄ Today (Last Week ⇄ This Week on the weekly
# tournament grid) and Legend Logs. ClashHero's records and the battle log decide between them what a
# card shows (player_day_card). Results only show to whoever clicked: a toggle on a private
# reply switches that reply in place; anywhere else it answers with a new private reply, so a
# shared message never changes under other people.
BUTTON_EMOJIS = {
    "army": (("ui_donate_troops",), "🪖"),
    "day": (("lt_legend_league_i",), "🏅"),
    "opponent": (("ui_sword",), "⚔️"),
    "toggle": (("ui_stopwatch",), "⏱️"),
    "logs": (("ui_clan_games",), "📈"),
}
_TAG_CHARS = r"[0289PYLQGRJCUV]{3,15}"
_DAY_ID = r"\d{4}-\d{2}-\d{2}"
_TAG_RE = re.compile(_TAG_CHARS)


def _bare(tag: str) -> str:
    """A tag without the ``#``, for custom_ids."""
    return tag.lstrip("#").upper()


def _routable(tag: str | None) -> bool:
    """Whether a tag fits a day button's custom_id (any real Clash of Clans tag does); buttons
    refuse to be built otherwise."""
    return bool(tag) and _TAG_RE.fullmatch(_bare(tag)) is not None


def _noon(day: str) -> datetime:
    """Midday UTC on a legend day: safely inside it (days run 05:00 to 05:00 UTC)."""
    return datetime.fromisoformat(f"{day}T12:00:00+00:00")


def _is_weekly(league: str | None) -> bool:
    """Tiers below Legend I play weekly tournaments: their card is the week's grid."""
    return bool(league) and not is_legend_one(league)


@dataclasses.dataclass
class DayCard:
    """A day card reply: the image (or a text embed when it can't be drawn, or nobody knows the day)
    and an optional note line above it. ``weekly``: the weekly tournament grid; ``live``: read from the
    API at click time, as ClashHero's records don't have the day; ``known``: of somebody it reads or once
    did all the same, or has in its rankings. ``other``: whether the card its toggle leads to is such a
    grid, None when they're alike."""

    embed: discord.Embed | None
    file: discord.File | None
    note: str | None = None
    weekly: bool = False
    live: bool = False
    known: bool = False
    other: bool | None = None


async def stored_day_card(
    bot, tag: str, day: str, guild_id: int | None, player: PlayerNow | None = None
) -> DayCard:
    """A tracked player's day from ClashHero's records. ``player``: see :func:`_other_kind`."""
    weekly, _ = await repo.day_kind(bot.db, tag, day)
    week = await _stored_week(bot, tag, day) if weekly else None
    embed, file = await _day_reply(bot, tag, day, guild_id, week)
    note, other = await _day_note(bot, tag, day, week), await _other_kind(bot, tag, day, weekly, player)
    return DayCard(embed, file, note, weekly=weekly, other=other)


async def _other_kind(bot, tag: str, day: str, weekly: bool, player: PlayerNow | None = None) -> bool:
    """Whether the card that the toggle under this one leads to is a week's grid: as this one is (``weekly``),
    unless the player changed leagues on a Monday in between. ``player``: if they were read live."""
    to, _ = toggle_target(day, legend_day_id(_now()), weekly=weekly)
    if ranked_week(_noon(to)).id == ranked_week(_noon(day)).id:
        return weekly
    kind = await (_kind(bot, tag, to, player) if player else repo.day_kind(bot.db, tag, to))
    return kind[0]


async def _day_note(bot, tag: str, day: str, week: RankedWeek | None) -> str | None:
    """The line above a day from ClashHero's records that nobody recorded, or only in part, as when the
    player left the linked clans during it; below Legend I, above a ``week`` that nobody recorded or that
    misses battles. None for any other."""
    if week is not None:
        if not _tracked(week.days):
            return "ℹ️ No battles recorded for this week."
        if week.trophies is None:
            return MAY_BE_MISSING
        return E.BATTLES_MISSING if week.missing else None
    if not await repo.has_day_data(bot.db, tag, day):
        return NOT_RECORDED
    start, end = await repo.day_trophies(bot.db, tag, day)
    recorded = repo.WeekDay(day, start, end, await repo.day_stats(bot.db, tag, day))
    if not await _days_cut_short(bot, tag, [recorded]):
        return None
    return _cut_short_note(await _player_name(bot, tag))


NOT_RECORDED = "ℹ️ No battles recorded for this day."
MAY_BE_MISSING = "ℹ️ Some battles of this week may be missing here."


async def _week_so_far(
    bot, tag: str, day: str, stats: repo.DayStats
) -> tuple[RankedWeek, repo.DayStats, str | None]:
    """The weekly tournament with ``day``, its battles up to one of that day (``stats``: that day's until
    then), and the line about battles that are missing among them."""
    week, (_, league) = await _stored_week(bot, tag, day), await repo.day_kind(bot.db, tag, day)
    before = [d.stats for d in week.days if d.day < day]
    so_far = repo.DayStats(tag, cap=_week_cap(league, week.days), weekly=True)
    for s in (*before, stats):
        so_far.attacks += s.attacks
        so_far.defenses += s.defenses
    # What only the day itself lacks can be a battle that the log lists some minutes later.
    began = next(d.start for d in week.days if d.day == day)
    note = await _day_note(bot, tag, day, week) if began != sum(s.net for s in before) else None
    return week, so_far, note


def _cut_short_note(name: str) -> str:
    return f"ℹ️ Only part of this day was recorded for **{discord.utils.escape_markdown(name)}**."


async def _cut_short(bot, tag: str, days: Sequence[repo.WeekDay | repo.SeasonDay]) -> set[str]:
    """The days shown that ClashHero recorded only in part, unless the battle log has the rest: those until
    a player left, and any finished day of a weekly tournament whose battles don't lead to its end."""
    if not days:
        return set()
    today = legend_day_id(_now())
    cut = await repo.days_cut_short(bot.db, tag, days[0].day, today)
    return {
        d.day
        for d in days
        if not E.adds_up(d.start, d.end, d.stats.net) and (d.day in cut or (d.stats.weekly and d.day < today))
    }


async def _days_cut_short(
    bot, tag: str, days: Sequence[repo.WeekDay], player: PlayerNow | None = None
) -> set[str]:
    """``_season_cut_short`` for some ``days`` in a row in Legend I. ``player``: if the days are from their
    battle log too, it can say better how the one before ended: the nightly ranking is read before the auto
    defenses."""
    eve = (date.fromisoformat(days[0].day) - timedelta(days=1)).isoformat()
    before = repo.WeekDay(
        eve, None, await repo.day_end(bot.db, tag, eve), await repo.day_stats(bot.db, tag, eve)
    )
    if player is not None:
        before, *_ = await _with_log(bot, [before, *days], player)
    return await _season_cut_short(bot, tag, days, {} if before.end is None else {eve: before.end})


def _began_late(d: repo.WeekDay | repo.SeasonDay, before: int | None) -> bool:
    """Whether a day in Legend I is over and its battles don't lead to its end from where the one ``before``
    ended: it was recorded only in part, as when ClashHero began to follow the player in the middle of it.
    Not one with 8 defenses, up to which the game fills every day somebody plays: there the count is off."""
    if d.day >= legend_day_id(_now()) or not (d.stats.attacks or d.stats.defenses):
        return False
    start = before
    if start is not None and _is_monday(d.day):  # its reset lifts everyone to 5000, newcomers too
        start = max(start, LEGEND_RESET_TROPHIES)
    whole = len(d.stats.defenses) >= repo.BATTLES_PER_DAY
    return not whole and not E.adds_up(start, _of_legend_one(d.end), d.stats.net)


async def _is_known(bot, player: PlayerNow) -> bool:
    """Whether ClashHero reads a player or once did, or has them in its rankings of this season."""
    if player.battles is None:  # they're from its records
        return True
    tag, now = player.row["player_tag"], _now()
    season = game_season(now).start.date().isoformat()
    nights = await ranks.eod_trophies_by_day(bot.db, tag, season, legend_day_id(now))
    return bool(nights or player.recorded_at or await repo.seasons_for_player(bot.db, tag))


async def _season_cut_short(
    bot, tag: str, days: Sequence[repo.WeekDay | repo.SeasonDay], nights: Mapping[str, int]
) -> set[str]:
    """``_cut_short`` for the days of a season, with those that ``_began_late``. ``nights``: the trophies at
    the end of the days in the nightly rankings."""
    cut = await _cut_short(bot, tag, days)
    ends = {**nights, **{d.day: d.end for d in days if d.end is not None}}
    for d in days:
        eve = (date.fromisoformat(d.day) - timedelta(days=1)).isoformat()
        if _began_late(d, LEGEND_RESET_TROPHIES if _season_begins(d.day) else ends.get(eve)):
            cut.add(d.day)
    return cut


# The API's trophy count can stay behind the battle log, and behind the daily reset, this long.
COUNT_DELAY = timedelta(minutes=20)


async def live_day_card(bot, tag: str, day: str, guild_id: int | None) -> DayCard:
    """A day read straight from the API, for a player ClashHero doesn't track: their profile and
    battle log at click time, with ranks and flags only from what's already stored. Nothing about
    them is saved. For someone it followed before, whatever its records know better; a line of text when
    nobody knows the day. Raises coc.py's errors (maintenance, not found)."""
    player = await _read_player(bot, tag)
    tag, name = player.row["player_tag"], player.row["name"]
    now = _now()
    today = legend_day_id(now)
    weekly, league = await _kind(bot, tag, day, player)
    card = DayCard(None, None, weekly=weekly, live=True, known=await _is_known(bot, player))
    card.other = await _other_kind(bot, tag, day, weekly, player)
    rank = await ranks.current_rank(bot.db, tag, now=now)
    flag = await _country_flag(bot, tag)
    if weekly:
        played = await _week_record(bot, tag, day, player)
        if not any(map(_known, played.days)):
            card.embed = await _no_record(bot, player, day, guild_id, week=True)
            return card
        card.file = await _week_image(
            tag, name, league, played.days, played.trophies, rank, flag, played.window
        )
        if card.file is None:
            card.embed = fail_embed(f"Couldn't draw {discord.utils.escape_markdown(name)}'s week.")
        if played.trophies is None:
            card.note = _lost_note(played, player)
        elif played.missing > 0 and any(d.stats.partial for d in played.days):  # else they make the total
            card.note = _partial_note(name, "this week")
        return card
    if day != today:
        recorded = await repo.day_stats(bot.db, tag, day)
        there = repo.live_day_stats(tag, player.battles, day).fought if _in_log(player, day) else -1
        if there < recorded.fought or there < 0:
            if recorded.tracked or await repo.day_end(bot.db, tag, day) is not None:
                return await stored_day_card(bot, tag, day, guild_id, player)
            card.embed = await _no_record(bot, player, day, guild_id)
            return card
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    days = await _live_days(bot, player, previous)
    shown, before = days[day], days.get(previous)
    before_rank = before.rank if before is not None else None
    bod, bod_rank, bod_estimated = None, None, False
    if day != today:
        eod, eod_rank, eod_estimated = shown.end, shown.rank, shown.estimated
        bod, bod_estimated = _beginning(day, shown, before)
        bod_rank = None if _season_begins(day) else before_rank
    elif before is None or before.end is None:
        eod, eod_rank, eod_estimated = shown.began, before_rank, shown.began_estimated
    else:  # EOD: the end of the previous day, with its rank
        eod, eod_rank, eod_estimated = before.end, before_rank, before.estimated
    card.file = await _legend_day_file(
        tag,
        name=name,
        day=day,
        today=day == today,
        trophies=shown.end,
        stats=shown.stats,
        estimate=False,  # every battle comes from the log
        rank=rank,
        eod=eod,
        eod_rank=eod_rank,
        eod_estimated=eod_estimated,
        flag=flag,
        bod=bod,
        bod_rank=bod_rank,
        bod_estimated=bod_estimated,
        reset=day == today and _was_reset(day, shown.began, eod),
    )
    if card.file is None:
        color = await guild_color(bot, guild_id)
        card.embed = E.day_embed(
            name=name, tag=tag, day=day, stats=shown.stats, start=None, end=None, color=color
        )
    if shown.stats.partial:
        card.note = _partial_note(name, "this day")
    return card


def _log_has(battles: Sequence[Battle], items: int, day: str, cap: int | None = None) -> bool:
    """Whether a battle log (see :func:`log_reaches`) still has every ranked battle since ``day`` began, or
    with ``cap``, the day's limit of attacks (and of defenses), at least those of the day."""
    start, end = legend_day_bounds(_noon(day))
    return log_reaches(battles, start + BATTLE_OVERRUN, items, end + BATTLE_OVERRUN, cap)


@dataclasses.dataclass(frozen=True)
class LiveDay:
    """A Legend League I day of a player ClashHero doesn't track: its battles (with the auto defenses,
    once it's over), the trophies it began and ended with (None when nothing tells), and the global rank
    at its end. ``estimated``: the end isn't certain; ``began_estimated``: the beginning isn't."""

    stats: repo.DayStats
    began: int | None
    end: int | None
    rank: int | None = None
    estimated: bool = False
    began_estimated: bool = False


async def _live_days(bot, player: PlayerNow, first: str) -> dict[str, LiveDay]:
    """The Legend League I days from ``first`` to today in the player's battle log, each worked out from
    the one after it, and today from the trophies now. Without those of a week below Legend League I."""
    tag, battles, items = player.row["player_tag"], player.battles, player.items
    now = _now()
    today = day = legend_day_id(now)
    out: dict[str, LiveDay] = {}
    after, settled = None, True
    while day >= first:
        previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        if (await _kind(bot, tag, day, player))[0]:
            after, day = None, previous
            continue
        promoted = ranked_week(_noon(day)).id == day and (await _kind(bot, tag, previous, player))[0]
        fought = [b.attack for b in battles if b.ranked and b.legend_day == day]
        full = max(fought.count(True), fought.count(False)) >= repo.BATTLES_PER_DAY
        cap = daily_attack_cap(LEGEND_ONE, first_day=promoted and not full)  # as in repo.short_days
        if day == today:
            stats, trophies = repo.live_day_stats(tag, battles, day, cap=cap), player.row["trophies"]
            whole = _log_has(battles, items, day, cap)
            stats.partial = not whole
            last = max([legend_day_bounds(now)[0], *(b.occurred_at for b in battles if b.ranked)])
            if whole and trophies is not None and now - last < LATE:
                trophies = _after_reset(day, trophies, stats)
            began = trophies - stats.net if whole and trophies is not None else None
            live = LiveDay(stats, began, trophies, began_estimated=now - last < COUNT_DELAY)
        else:
            live = await _live_past_day(bot, tag, day, battles, items, cap, after, settled)
        if any(h.stars == 0 for h in live.stats.attack_hits):  # it can bring a trophy, which nothing says
            live = dataclasses.replace(live, began_estimated=True)
        out[day] = live
        after, settled, day = _ended_before(day, live), not live.began_estimated, previous
    return out


def _after_reset(day: str, count: int, stats: repo.DayStats) -> int:
    """The trophies of today in Legend League I, by a ``count`` that can be from before Monday's reset. That
    sets everybody to 5000 in a new season, and else whoever is below: the day's battles lead on from there.
    What an attack without a star brought, only the count says."""
    if not _is_monday(day):
        return count
    least = LEGEND_RESET_TROPHIES + stats.net
    if not _season_begins(day):
        return max(count, least)
    most = least + ZERO_STAR_MOST * sum(h.stars == 0 for h in stats.attack_hits)
    return count if least <= count <= most else least


async def _live_past_day(
    bot,
    tag: str,
    day: str,
    battles: Sequence[Battle],
    items: int,
    cap: int,
    after: int | None,
    settled: bool = True,
) -> LiveDay:
    """``day`` from a battle log and ClashHero's own ranking. That ranking reads trophies shortly before
    the reset, so it misses the auto defenses the game fills then, unless it has the count from after it
    too. ``after``: the trophies the day ended with, worked out from what came after it (certain when the
    count was ``settled``); what they are below the ranking's is the cost of the auto defenses. The end
    takes its place among the others."""
    whole = _log_has(battles, items, day, cap)
    read = ranked = _of_legend_one(await ranks.eod_trophies(bot.db, tag, day))
    rank = await ranks.eod_rank(bot.db, tag, day) if read is not None else None
    # A battle that ended shortly before the ranking was read, or later, may be missing from it too. Where
    # the log has lost those, the reading stands if the count agrees (an attack without a star can bring a
    # trophy).
    reading = legend_day_bounds(_noon(day))[1] - RANKING_MISSES
    late = any(b.ranked and b.legend_day == day and b.occurred_at > reading for b in battles)
    if day in await ranks.final_trophies(bot.db, tag):  # the game's own count, with everything off
        after, settled, late = read, True, True
    else:
        before, end = await ranks.around_reset(bot.db, tag, day)
        read = read if before is None else before
        if end is not None and (after is None or not settled):
            after, settled = end, True
    known = read is not None and not late
    known = known and (log_reaches(battles, reading, items) or after in (read, read + 1))
    lost = after - read if known and after is not None else None
    stats = repo.live_day_stats(tag, battles, day, cap=cap, ended=whole, lost=lost, certain=settled)
    stats.partial = not whole
    fills = [h for h in stats.defense_hits if h.autofill]
    guessed, cost = any(h.estimated for h in fills), sum(h.trophies for h in fills)
    if after is not None and (settled or not known):
        finish, estimated = after, not settled
    else:
        finish, estimated = read + cost if read is not None else None, guessed or not known
    sure = after is not None and settled and not guessed
    began = finish - stats.net if whole and finish is not None else None
    if whole and known and not sure:
        began, sure = read - (stats.net - cost), True
    if finish is not None and finish != ranked:
        rank = await ranks.place(bot.db, day, finish, tag)
    return LiveDay(stats, began, finish, rank, estimated=estimated, began_estimated=not sure)


def _ended_before(day: str, live: LiveDay) -> int | None:
    """What the day before ``day`` ended with, from what ``day`` began with: the same, but after a reset
    to 5000 nobody knows (a new season's is for everyone, any other Monday's for whoever was below)."""
    reset = legend_day_bounds(_noon(day))[0]
    if live.began is None or game_season(reset).start == reset:
        return None
    if ranked_week(reset).start == reset and (live.began_estimated or live.began <= LEGEND_RESET_TROPHIES):
        return None
    return live.began


def _beginning(day: str, shown: LiveDay, before: LiveDay | None) -> tuple[int | None, bool]:
    """The trophies ``day`` began with, and whether that's an estimate: what its own battles say, or when
    they leave it open, where the day ``before`` ended (or the 5000 of a reset)."""
    if shown.began is not None and not shown.began_estimated:
        return shown.began, False
    reset = legend_day_bounds(_noon(day))[0]
    if game_season(reset).start == reset:
        return LEGEND_RESET_TROPHIES, False
    if before is None or before.end is None or (before.estimated and shown.began is not None):
        return shown.began, shown.began_estimated
    floor = LEGEND_RESET_TROPHIES if ranked_week(reset).start == reset else 0
    return max(before.end, floor), before.estimated


def _partial_note(name: str, what: str) -> str:
    return f"ℹ️ Only part of {what} is still in **{discord.utils.escape_markdown(name)}**'s battle log."


def _lost_note(week: RankedWeek, player: PlayerNow) -> str:
    """The line about a ``week`` that nobody knows the total of."""
    days = {d.day for d in week.days}
    if any(b.ranked and b.legend_day in days for b in player.battles or ()):
        return _partial_note(player.row["name"], "this week")
    return MAY_BE_MISSING


def _eve() -> str:
    """The legend day before today."""
    return legend_day_id(_now() - timedelta(days=1))


async def _not_final_yet(bot, tag: str) -> str | None:
    """The line above a page with what the player's legend day before today (:func:`_eve`) ended with, while
    that isn't final: until the last look after the reset, and after a season until the game's own ranking
    is stored. Nothing when it was a day of a weekly tournament, which has no rank."""
    if _season_begins(legend_day_id(_now())):
        official = await ranks.final_ranking_id(bot.db, game_season(_noon(_eve())))
        line = None if official else E.last_season_open()
    else:
        until = await ranks.counting_until(bot.db, _now())
        line = E.still_counting(until) if until else None
    if line is None or (await repo.day_kind(bot.db, tag, _eve()))[0]:
        return None
    return line


async def player_day_card(bot, tag: str, day: str, guild_id: int | None) -> DayCard:
    """Anybody's day, for the command and every button (:func:`_anybodys_card`), with a line above it while
    its trophies and rank aren't final, or on today's card those of the day before."""
    card = await _anybodys_card(bot, tag, day, guild_id)
    if card.weekly or card.file is None or day not in (_eve(), legend_day_id(_now())):
        return card
    notes = await _not_final_yet(bot, tag), card.note
    return dataclasses.replace(card, note="\n".join(filter(None, notes)) or None)


async def _anybodys_card(bot, tag: str, day: str, guild_id: int | None) -> DayCard:
    """Anybody's day: from ClashHero's records when they have all of it, else read live. While the API is
    down, from the records with a line saying how old they are, or a line of text when they don't have the
    day; raises its error for somebody they don't know at all."""
    row = await bot.db.get_player_row(tag)
    weekly, _ = await repo.day_kind(bot.db, tag, day)
    some, whole = await _in_records(bot.db, row, day, weekly)
    if whole:
        player = None
        if not ranked_week(_now()).contains(_noon(day)):  # they can have left and changed leagues since
            player = await _player_now(bot, tag)
        return await stored_day_card(bot, tag, day, guild_id, player)
    some = some or await repo.day_end(bot.db, tag, day) is not None  # the nightly ranking has its end
    if row is None or not maintenance_notice(bot):
        try:
            return await live_day_card(bot, tag, day, guild_id)
        except coc.NotFound:
            if not some:
                raise
            return await stored_day_card(bot, tag, day, guild_id)  # the account is gone
        except API_ERRORS:
            row = row or await _ranked_row(bot.db, tag)
            if row is None:
                raise
    if not some:
        embed = await _no_record(bot, await _last_known(bot, row), day, guild_id, week=weekly)
        return DayCard(embed, None, weekly=weekly)
    card = await stored_day_card(bot, tag, day, guild_id)
    notes = [f"{stored_notice(bot, True)}, last read {ts(row['updated_at'])}", card.note]
    return dataclasses.replace(card, note="\n".join(filter(None, notes)))


def toggle_target(shown: str, today: str, *, weekly: bool, other: bool | None = None) -> tuple[str, str]:
    """(day to switch to, button label) for a card showing ``shown``: back one day (from the grid of
    this week, ``weekly``, to the last day of the week before) from the current one, or back to today from
    an earlier one. The label says what opens there, which is a week's grid too, or not when ``other``
    says so: leagues change on Mondays."""
    if other is None:
        other = weekly
    week = ranked_week(_noon(today))
    if shown != today and not (weekly and week.contains(_noon(shown))):
        return today, "This Week" if other else "Today"
    if weekly:
        before = legend_day_id(week.start - timedelta(seconds=1))
        return before, "Last Week" if other else _day_label(before)
    before = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    return before, "Last Week" if other else "Yesterday"


def day_card_items(tag: str, shown: str, card: DayCard, today: str | None = None) -> list[discord.ui.Item]:
    """The buttons under a day card showing ``shown``."""
    items: list[discord.ui.Item] = []
    if not _routable(tag):
        return items
    known = card.known or not card.live
    if known or not card.weekly:  # a stranger's battle log rarely reaches back to last week
        today = today or legend_day_id(_now())
        target, label = toggle_target(shown, today, weekly=card.weekly, other=card.other)
        items.append(DayCardToggle(tag, target, live=card.live, label=label))
    if known:  # and of theirs there's no season history
        items.append(LegendLogsButton(tag, _last_day(ranked_week(_noon(shown))) if card.weekly else shown))
    return items


def day_card_view(tag: str, shown: str, card: DayCard, today: str | None = None) -> discord.ui.View | None:
    view = discord.ui.View(timeout=None)
    for item in day_card_items(tag, shown, card, today):
        view.add_item(item)
    return view if view.children else None


def card_message(card: DayCard, view: discord.ui.View | None) -> dict[str, Any]:
    """Keyword arguments sending a day card (with its buttons)."""
    out: dict[str, Any] = {}
    if card.note:
        out["content"] = card.note
    if card.embed is not None:
        out["embed"] = card.embed
    if card.file is not None:
        out["file"] = card.file
    if view is not None:
        out["view"] = view
    return out


def _is_private(message: discord.Message | None) -> bool:
    """Whether a button sits on a private ("Only you can see this") reply."""
    return bool(message is not None and message.flags.ephemeral)


def _ran_by(message: Any, user: Any) -> bool:
    """Whether ``user`` ran the command that posted ``message``."""
    meta = getattr(message, "interaction_metadata", None) or getattr(message, "interaction", None)
    runner = getattr(meta, "user", None)
    return runner is not None and user is not None and runner.id == user.id


def _owns_message(interaction: discord.Interaction) -> bool:
    """Whether a click may change the message its button sits on: a private reply (only the
    clicker sees it), or a reply to a command the clicker ran."""
    message = getattr(interaction, "message", None)
    return message is None or _is_private(message) or _ran_by(message, getattr(interaction, "user", None))


async def _card_click(
    interaction: discord.Interaction,
    tag: str,
    day: str,
    make: Callable[[], Awaitable[DayCard]],
    *,
    in_place: bool,
) -> None:
    """Answer a day card button: switch the private reply it sits on in place, or send the card
    as a new private reply."""
    try:
        if in_place:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        card = await make()
        view = day_card_view(tag, day, card)
        if in_place:
            await interaction.edit_original_response(
                content=card.note,
                embed=card.embed,
                attachments=[card.file] if card.file else [],
                view=view,
            )
        else:
            await interaction.followup.send(**card_message(card, view), ephemeral=True)
    except Exception as e:  # buttons have no command error handler
        await send_error(interaction, e)


class LegendDayButton(
    discord.ui.DynamicItem[discord.ui.Button], template=rf"lg:day:(?P<tag>{_TAG_CHARS}):(?P<day>{_DAY_ID})"
):
    """Under a battle alert: the player's day card for the battle's legend day."""

    def __init__(self, tag: str, day: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="Legend Day",
                style=discord.ButtonStyle.primary,
                emoji=_game_emoji(*BUTTON_EMOJIS["day"]),
                custom_id=f"lg:day:{_bare(tag)}:{day}",
            )
        )
        self.tag, self.day = f"#{_bare(tag)}", day

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["tag"], match["day"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, gid = interaction.client, interaction.guild_id
        await _card_click(
            interaction,
            self.tag,
            self.day,
            lambda: player_day_card(bot, self.tag, self.day, gid),
            in_place=False,
        )


class OpponentDayButton(
    discord.ui.DynamicItem[discord.ui.Button], template=rf"lg:opp:(?P<tag>{_TAG_CHARS}):(?P<day>{_DAY_ID})"
):
    """Under a battle alert: the opponent's day card, read live when ClashHero doesn't track them."""

    def __init__(self, tag: str, day: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="Opponent Day",
                style=discord.ButtonStyle.secondary,
                emoji=_game_emoji(*BUTTON_EMOJIS["opponent"]),
                custom_id=f"lg:opp:{_bare(tag)}:{day}",
            )
        )
        self.tag, self.day = f"#{_bare(tag)}", day

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["tag"], match["day"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, gid = interaction.client, interaction.guild_id
        await _card_click(
            interaction,
            self.tag,
            self.day,
            lambda: player_day_card(bot, self.tag, self.day, gid),
            in_place=False,
        )


class DayCardToggle(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"lg:dc(?P<live>l?):(?P<tag>{_TAG_CHARS}):(?P<day>{_DAY_ID})",
):
    """Yesterday ⇄ Today (Last Week ⇄ This Week) under a day card; ``day`` is the day to show.
    ``live``: under a card read from the API (an id of its own; both are answered the same way)."""

    def __init__(self, tag: str, day: str, *, live: bool = False, label: str = "Today") -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                emoji=_game_emoji(*BUTTON_EMOJIS["toggle"]),
                custom_id=f"lg:dc{'l' if live else ''}:{_bare(tag)}:{day}",
            )
        )
        self.tag, self.day, self.live = f"#{_bare(tag)}", day, live

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["tag"], _pressed_day(item, match["day"]), live=bool(match["live"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, gid = interaction.client, interaction.guild_id
        await _card_click(
            interaction,
            self.tag,
            self.day,
            lambda: player_day_card(bot, self.tag, self.day, gid),
            in_place=_is_private(interaction.message),
        )


class LegendLogsButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"lg:logs:(?P<tag>{_TAG_CHARS})(?::(?P<day>{_DAY_ID}))?",
):
    """Under a day card: the player's /legends logs view, as a private reply. ``day``: the last one its card
    is about, so that the season and the armies behind it are the card's (older buttons have none)."""

    def __init__(self, tag: str, day: str | None = None) -> None:
        super().__init__(
            discord.ui.Button(
                label="Legend Logs",
                style=discord.ButtonStyle.primary,
                emoji=_game_emoji(*BUTTON_EMOJIS["logs"]),
                custom_id=f"lg:logs:{_bare(tag)}" + (f":{day}" if day else ""),
            )
        )
        self.tag, self.day = f"#{_bare(tag)}", day

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["tag"], match["day"])

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            # Opens where /legends logs does: the season's history. Without a day, that of the season in
            # which the card was posted.
            day = self.day or _last_day(game_season(interaction.message.created_at))
            day = min(day, legend_day_id(_now()))
            page = await _view_page(interaction.client, interaction.guild_id, "season", self.tag, day)
            await interaction.followup.send(**page, ephemeral=True)
        except Exception as e:  # buttons have no command error handler
            await send_error(interaction, e)


# ------------------------------------------------------------------ /legends week and its buttons


async def week_page(bot, tag: str, week: Window, guild_id: int | None) -> dict[str, Any]:
    """Keyword arguments sending the page of a ranked week, with its buttons."""
    who = await _player_now(bot, tag, week.id, week=True)
    weekly, league = await _kind(bot, tag, week.id, who)
    name = who.row["name"]
    out: dict[str, Any] = {}
    if _routable(tag) and await _is_known(bot, who):  # as under a day card
        out["view"] = week_page_view(tag, week)
    if weekly:
        played = await _week_record(bot, tag, week.id, who)
        days = played.days
    else:
        days = _legend_days(await repo.week_days(bot.db, tag, week.start))
        played, days = None, await _with_log(bot, days, who)
    if not any(map(_known, days)):
        out["embed"] = await _no_record(bot, who, week.id, guild_id, week=True)
        return out
    embed = out["embed"] = E.week_embed(
        name=name,
        tag=tag,
        league=league,
        week_id=week.id,
        days=days,
        weekly_cap=_week_cap(league, days),
        color=await guild_color(bot, guild_id),
        missing=played.missing if played else 0,
        note=_lost_note(played, who) if played and played.trophies is None else None,
        cut_short=await (_cut_short(bot, tag, days) if weekly else _days_cut_short(bot, tag, days, who)),
    )
    if week.contains(_noon(_eve())) and (note := await _not_final_yet(bot, tag)):
        embed.description = f"{note}\n{embed.description or ''}"
    with_notice(embed, stored_notice(bot, who.stored))
    if played:  # Legend I is shown day by day (/legends day), as in the game
        rank = await ranks.current_rank(bot.db, tag, now=_now())
        flag = await _country_flag(bot, tag)
        file = await _week_image(tag, name, league, days, played.trophies, rank, flag)
        if file is not None:
            embed.set_image(url="attachment://ranked-week.png")
            out["file"] = file
    return out


def week_page_view(tag: str, week: Window) -> discord.ui.View:
    """The buttons under the page of a ``week``: the one before it, or this one under an older, and the
    logs of its season."""
    day, label = toggle_target(week.id, legend_day_id(_now()), weekly=True)
    view = discord.ui.View(timeout=None)
    view.add_item(LegendWeekButton(tag, day, label=label))
    view.add_item(LegendLogsButton(tag, _last_day(week)))
    return view


class LegendWeekButton(
    discord.ui.DynamicItem[discord.ui.Button], template=rf"lg:wk:(?P<tag>{_TAG_CHARS}):(?P<day>{_DAY_ID})"
):
    """Last Week ⇄ This Week under /legends week; ``day`` is one of the week to show. For whoever ran the
    command the message changes, anyone else gets the week as a private reply."""

    def __init__(self, tag: str, day: str, *, label: str = "This Week") -> None:
        self.tag, self.week = f"#{_bare(tag)}", ranked_week(_noon(day)).id
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                emoji=_game_emoji(*BUTTON_EMOJIS["toggle"]),
                custom_id=f"lg:wk:{_bare(tag)}:{self.week}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["tag"], _pressed_day(item, match["day"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        in_place = _owns_message(interaction)
        try:
            if in_place:
                await interaction.response.defer()
            else:
                await interaction.response.defer(ephemeral=True, thinking=True)
            week = ranked_week(_noon(self.week))
            page = await week_page(interaction.client, self.tag, week, interaction.guild_id)
            if in_place:
                await interaction.edit_original_response(
                    embed=page["embed"],
                    attachments=[page["file"]] if "file" in page else [],
                    view=page.get("view"),
                )
            else:
                await interaction.followup.send(**page, ephemeral=True)
        except Exception as e:  # buttons have no command error handler
            await send_error(interaction, e)


# ------------------------------------------------------------------ persistent components


class MuteAttacksButton(discord.ui.DynamicItem[discord.ui.Button], template=r"lg:mute:(?P<sub>\d+)"):
    def __init__(self, sub_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Mute attacks",
                style=discord.ButtonStyle.secondary,
                emoji="🔕",
                custom_id=f"lg:mute:{sub_id}",
            )
        )
        self.sub_id = sub_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["sub"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        db = interaction.client.db
        sub = await repo.get_subscription(db, self.sub_id)
        if sub is None:
            await interaction.response.send_message(
                embed=fail_embed("This alert no longer exists."), ephemeral=True
            )
            return
        if not await _can_manage_sub(interaction, sub):
            await interaction.response.send_message(
                embed=fail_embed("Only the subscriber, whoever set this up, or a manager can do that."),
                ephemeral=True,
            )
            return
        new = 0 if sub["attacks"] else 1
        await repo.update_subscription(db, self.sub_id, attacks=new)
        await interaction.response.send_message(
            embed=ok_embed(f"Attack alerts {'unmuted' if new else 'muted'} for `{sub['player_tag']}`."),
            ephemeral=True,
        )


def _copy_army_url(share_code: str | None) -> str | None:
    link = army_link(share_code)
    return link if link and len(link) <= MAX_BUTTON_URL else None


def battle_army_embed(client, battle, color: discord.Color | None = None) -> discord.Embed | None:
    """Army breakdown for a legend_events row from the battle log, or None if it can't be read."""
    link = army_link(battle["army_share_code"])
    if not link:
        return None
    coc_client = client.coc
    if not getattr(coc_client, "_static_data", None):
        coc_client._load_static()  # static game data is normally loaded at login
    try:
        summary = summarize_army(coc_client.parse_army_link(link))
    except Exception:
        log.info("Could not parse army for legend event %s", battle["id"], exc_info=True)
        return None
    fields = army_embed_fields(summary)
    if not fields:
        return None
    return E.army_embed(battle=battle, fields=fields, color=color)


class ViewArmyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"lg:army:(?P<event>\d+)"):
    """Shows the army used in a battle-log battle (the player's on attacks, the attacker's on
    defenses), looked up by legend_events id."""

    def __init__(self, event_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="View Army",
                style=discord.ButtonStyle.secondary,
                emoji=_game_emoji(*BUTTON_EMOJIS["army"]),
                custom_id=f"lg:army:{event_id}",
            )
        )
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["event"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        client = interaction.client
        battle = await repo.get_battle(client.db, self.event_id)
        if battle is None or not battle["army_share_code"]:
            await interaction.response.send_message(
                embed=fail_embed("No army is recorded for this battle."), ephemeral=True
            )
            return
        embed = battle_army_embed(client, battle, await guild_color(client, interaction.guild_id))
        if embed is None:
            await interaction.response.send_message(
                embed=fail_embed("Couldn't read this battle's army."), ephemeral=True
            )
            return
        view = discord.ui.View()
        url = _copy_army_url(battle["army_share_code"])
        if url:
            view.add_item(discord.ui.Button(label="Copy Army", style=discord.ButtonStyle.link, url=url))
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


def alert_view(event: LegendBattle) -> discord.ui.View:
    """Buttons under a battle alert: View Army (battle-log battles with an army), Legend Day (the
    player's day), Opponent Day (battles read from the battle log, which name the opponent) and
    Copy Army. Muting moved to /track edit; MuteAttacksButton stays registered so the button on
    older alerts keeps working."""
    view = discord.ui.View(timeout=None)
    if event.event_id and event.army_share_code:
        view.add_item(ViewArmyButton(event.event_id))
    if _routable(event.player_tag):
        view.add_item(LegendDayButton(event.player_tag, event.legend_day))
    if _routable(event.opponent_tag):
        view.add_item(OpponentDayButton(event.opponent_tag, event.legend_day))
    url = _copy_army_url(event.army_share_code)
    if url:
        view.add_item(discord.ui.Button(label="Copy Army", style=discord.ButtonStyle.link, url=url))
    return view


class BoardSelect(
    discord.ui.DynamicItem[discord.ui.Select], template=r"lg:board:(?P<guild>\d+)(?::(?P<part>\d+))?"
):
    """A menu under the live leaderboard: a player's legend day, as a private reply. A board of
    more than 25 players gets one menu per 25 (``part`` 1, 2, ...; the first keeps the old id)."""

    def __init__(
        self,
        guild_id: int,
        options: list[discord.SelectOption] | None = None,
        part: int = 0,
        placeholder: str = "View a player's legend day",
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=f"lg:board:{guild_id}" + (f":{part}" if part else ""),
                placeholder=placeholder,
                options=options or [discord.SelectOption(label=MISSING, value="none")],
            )
        )
        self.guild_id, self.part = guild_id, part

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["guild"]), part=int(match["part"] or 0))

    async def callback(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values") or []  # type: ignore[union-attr]
        if not values or values[0] == "none":
            await interaction.response.defer()
            return
        bot, gid, tag, day = interaction.client, interaction.guild_id, values[0], legend_day_id()
        await _card_click(interaction, tag, day, lambda: player_day_card(bot, tag, day, gid), in_place=False)


BOARD_MENU_SIZE = 25  # options in a select menu


def board_option(rank: int, e: repo.BoardEntry) -> discord.SelectOption:
    """A leaderboard player in the menu: the name, their Town Hall icon, and rank, league, trophies and
    today's net as the description."""
    emoji = th_emoji(e.town_hall)
    facts = [
        f"#{rank}",
        short_league(e.league) if e.league else "",
        f"{e.trophies:,} trophies" if e.trophies is not None else "",
        f"today {net_change(e.stats.net)}" if E.battles_known(e) else "",
    ]
    if emoji is None and e.town_hall:
        facts.insert(1, f"TH{e.town_hall}")
    return discord.SelectOption(
        label=clip(e.name or e.player_tag, 100),
        value=e.player_tag,
        description=SEP.join(x for x in facts if x),
        emoji=emoji,
    )


def board_view(guild_id: int, entries: list[repo.BoardEntry]) -> discord.ui.View | None:
    """One menu per 25 players (a select menu holds 25), each saying which ranks it lists."""
    if not entries:
        return None
    view = discord.ui.View(timeout=None)
    parts = [entries[i : i + BOARD_MENU_SIZE] for i in range(0, len(entries), BOARD_MENU_SIZE)][:5]
    for n, chunk in enumerate(parts):
        first = n * BOARD_MENU_SIZE + 1
        options = [board_option(first + i, e) for i, e in enumerate(chunk)]
        placeholder = "View a player's legend day"
        if len(parts) > 1:
            placeholder += f" (#{first}–{first + len(chunk) - 1})"
        view.add_item(BoardSelect(guild_id, options, part=n, placeholder=placeholder))
    return view


def import_answer(clan: str, ranked: int, added: int, listed: int) -> discord.Embed:
    """What /legendboard import did with a clan's ``ranked`` players: ``added`` of them are on the
    leaderboard now, ``listed`` were there before, and for the others there was no room."""
    players = f"{clan}'s **{ranked}** {'player' if ranked == 1 else 'players'} in Dragon League 28 or higher"
    if listed == ranked:
        there = "is" if ranked == 1 else "are"
        return ok_embed(f"Nothing to add: {players} {there} on the leaderboard already.")
    make_room = "Take some off with `/legendboard remove`. `mode: Replace` takes everybody off first."
    if not added:
        full = f"The leaderboard is full ({repo.BOARD_LIMIT} players), so nobody was added."
        if listed:
            full += f" **{listed}** of {players} {'is' if listed == 1 else 'are'} on it already."
        return fail_embed(f"{full} {make_room}")
    text = f"Added {players}." if added == ranked else f"Added **{added}** of {players}."
    if listed:
        text += f" {listed} {'was' if listed == 1 else 'were'} on the leaderboard already."
    if left := ranked - listed - added:
        text += (
            f" There was no room for {left}: the leaderboard holds {repo.BOARD_LIMIT} players. {make_room}"
        )
    return ok_embed(text)


# ------------------------------------------------------------------ ephemeral views


def _account_rows(accounts: Sequence[Any]) -> list[Mapping[str, Any]]:
    """Linked accounts as rows for ``account_options``: rows (``player_tag``, ``name``,
    ``town_hall``) as they are, or (tag, name) pairs."""
    out: list[Mapping[str, Any]] = []
    for a in accounts:
        if isinstance(a, tuple):
            tag, name = a[0], a[1] if len(a) > 1 else None
            out.append({"player_tag": tag, "name": name, "town_hall": a[2] if len(a) > 2 else None})
        else:
            out.append(a)
    return out


class AltSelectView(ExpiringView):
    """Switch a reply between the user's linked accounts (each with its Town Hall icon, the one
    shown ticked). ``render(tag)`` gives (embed or None, image file or None); for whoever ran the
    command the message is edited to show exactly that, anyone else gets it as a private reply
    (a shared message never changes under other people). ``accounts``: linked-account rows
    (``player_tag``, ``name``, ``town_hall``) or (tag, name) pairs; ``current``: the account
    shown first. ``buttons(tag)``: the account's own buttons, under the menu; ``note(tag)``: the
    line above its card, if it has one. Only the menu greys out at the timeout: the day card
    buttons are persistent and keep working."""

    def __init__(
        self,
        owner_id: int,
        accounts: Sequence[Any],
        render,
        buttons: Callable[[str], Awaitable[list[discord.ui.Item]]] | None = None,
        current: str | None = None,
        note: Callable[[str], Awaitable[str | None]] | None = None,
        timeout: float = 600,
    ) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.render, self.buttons, self.note = render, buttons, note
        self.accounts = _account_rows(accounts)
        select = discord.ui.Select(
            placeholder="Switch account", options=account_options(self.accounts, current)
        )
        select.callback = self._on_select
        self.select = select
        self.add_item(select)

    def expiring_items(self) -> list[discord.ui.Item]:
        return [self.select]

    async def on_error(self, interaction, error, item) -> None:
        await send_error(interaction, error)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        tag = self.select.values[0]
        user = getattr(interaction, "user", None)
        if (
            user is not None
            and user.id != self.owner_id
            and not _is_private(getattr(interaction, "message", None))
        ):
            await self._private_copy(interaction, tag)
            return
        await interaction.response.defer()  # an account read live can take longer than Discord waits
        embed, file = await self.render(tag)
        if embed is not None:
            add_maintenance_notice(interaction.client, embed)
        self.select.options = account_options(self.accounts, tag)  # tick the one now shown
        if self.buttons is not None:  # the account's own buttons (``buttons(tag)``) under the select
            for item in [c for c in self.children if c is not self.select]:
                self.remove_item(item)
            for item in await self.buttons(tag):
                self.add_item(item)
        note = await self.note(tag) if self.note is not None else None
        await interaction.edit_original_response(
            content=note, embed=embed, attachments=[file] if file else [], view=self
        )

    async def _private_copy(self, interaction: discord.Interaction, tag: str) -> None:
        """Someone else's pick: that account's reply, privately, with its own buttons."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed, file = await self.render(tag)
        reply: dict[str, Any] = {"ephemeral": True}
        if self.note is not None and (note := await self.note(tag)):
            reply["content"] = note
        if embed is not None:
            reply["embed"] = add_maintenance_notice(interaction.client, embed)
        if file is not None:
            reply["file"] = file
        items = await self.buttons(tag) if self.buttons is not None else []
        if items:
            view = discord.ui.View(timeout=None)
            for item in items:
                view.add_item(item)
            reply["view"] = view
        await interaction.followup.send(**reply)


class Pager(ExpiringView):
    """◀ ▶ under a public list. Whoever ran the command turns the page in place; anyone else gets
    the page they asked for as a private reply, with their own pager. Greyed out on timeout."""

    def __init__(
        self,
        owner_id: int,
        pages: int,
        render: Callable[[int], Awaitable[discord.Embed]],
        page: int = 0,
        timeout: float = 600,
    ):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.page, self.pages, self.render = page, pages, render
        self._sync()

    def _sync(self) -> None:
        self.prev.disabled = self.page <= 0
        self.next.disabled = self.page >= self.pages - 1

    async def _turn(self, interaction: discord.Interaction, step: int) -> None:
        page = max(0, min(self.pages - 1, self.page + step))
        if interaction.user.id == self.owner_id or _is_private(getattr(interaction, "message", None)):
            self.page = page
            self._sync()
            await interaction.response.edit_message(embed=await self.render(page), view=self)
            return
        mine = Pager(interaction.user.id, self.pages, self.render, page=page, timeout=self.timeout or 600)
        await interaction.response.send_message(embed=await self.render(page), view=mine, ephemeral=True)
        await mine.remember(interaction)

    async def on_error(self, interaction, error, item) -> None:
        await send_error(interaction, error)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._turn(interaction, 1)


# ------------------------------------------------------------------ cog


DESTINATIONS = [
    app_commands.Choice(name="Direct message", value="dm"),
    app_commands.Choice(name="Channel", value="channel"),
]
REMINDER_HELP = "Remind 1 hour before the legend day (or week) ends if attacks are left"
ALERT_OPTION = "The alert: pick it from the list, or give a player's tag to mean all of yours"
ONE_ALERT, ALL_ALERTS = "alert:", "all:"  # what a suggestion stands for: an alert's id, or a player's tag
SIDES = [
    app_commands.Choice(name="Defenses", value="defense"),
    app_commands.Choice(name="Attacks", value="attack"),
]


class Legends(BaseCog):
    track = app_commands.Group(name="track", description="Ranked battle alerts for a player")
    legends = app_commands.Group(name="legends", description="Legend day, season and clan stats")
    legendboard = app_commands.Group(
        name="legendboard", description="Live legend leaderboard for this server", guild_only=True
    )
    top = app_commands.Group(name="top", description="Global and local leaderboards")

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._locations: list[Any] | None = None
        # (clan tag, legend day) -> the channels Discord couldn't take that day's summary for yet
        self._daily_missing: dict[tuple[str, str], list[int]] = {}

    async def cog_load(self) -> None:
        self.collector.register_player_source(self._tracked_tags)
        self.bot.add_dynamic_items(
            MuteAttacksButton,
            ViewArmyButton,
            BoardSelect,
            LegendViewButton,
            LegendDayButton,
            OpponentDayButton,
            DayCardToggle,
            LegendLogsButton,
            LegendWeekButton,
        )
        self.board_loop.start()
        self.daily_loop.start()
        self.reminder_loop.start()

    async def cog_unload(self) -> None:
        self.board_loop.cancel()
        self.daily_loop.cancel()
        self.reminder_loop.cancel()

    async def _tracked_tags(self) -> set[str]:
        return await repo.all_tracked_tags(self.db)

    # -------------------------------------------------------------- battle alerts

    @commands.Cog.listener()
    async def on_clash_legend_battle(self, event: LegendBattle) -> None:
        logs, alerts = await self._wanted_by(event)
        if not logs and not alerts:  # most battles are for nobody, and what follows reads a whole week
            return
        now = _now()
        up_to = (event.occurred_at, event.event_id) if event.event_id is not None else None
        stats = await repo.day_stats(self.db, event.player_tag, event.legend_day, up_to=up_to)
        over, note = event.legend_day != legend_day_id(now), None
        if stats.weekly:
            week, stats, note = await _week_so_far(self.bot, event.player_tag, event.legend_day, stats)
            over = week.window.end <= now
            if over and note:
                note = note.replace("this week", "that week")
        embed = E.alert_embed(
            name=event.name,
            tag=event.player_tag,
            kind=event.kind,
            trophies=event.trophies,
            trophies_after=event.trophies_after,
            stats=stats,
            occurred_at=event.occurred_at,
            opponent_tag=event.opponent_tag,
            opponent_name=event.opponent_name,
            opponent_th=event.opponent_th,
            stars=event.stars,
            destruction=event.destruction,
            battle_type=event.battle_type,
            now=now,
            over=over,
            note=note,
            **await self._clan_footer(event.clan_tag),
        )
        # Nobody can do anything about a battle of hours ago, and after an outage they come by the dozen.
        await self._deliver(embed, event, logs, alerts, ping=now - event.occurred_at <= L.LATE)

    async def _wanted_by(self, event: LegendBattle) -> tuple[list, list]:
        """The logs of the player's clan that a battle goes to, and the alerts that are for it."""
        logs = await self.db.clan_log_targets(event.clan_tag, "legend_battles") if event.clan_tag else []
        side = "attacks" if event.kind == "attack" else "defenses"
        alerts = await repo.subscriptions_for_player(self.db, event.player_tag)
        return logs, [sub for sub in alerts if sub[side]]

    async def _clan_footer(self, clan_tag: str | None) -> dict[str, Any]:
        """The clan's name and badge for an alert's footer (nothing without a clan)."""
        row = await self.db.get_clan_row(clan_tag) if clan_tag else None
        if row is None:
            return {}
        return {"clan_name": row["name"], "badge_url": row["badge_url"]}

    async def _deliver(
        self, embed: discord.Embed, event: LegendBattle, logs: Sequence, alerts: Sequence, *, ping: bool
    ) -> None:
        """Send an alert to everybody who follows the player, and to the logs of their clan. A channel gets
        it once, however many of them it's for: as the log's post if one goes there, and with the roles of
        them all."""
        people = [sub["user_id"] for sub in alerts if not sub["channel_id"]]
        channels: dict[int, list[int | None]] = {}  # with the role of each alert there
        for sub in alerts:
            if sub["channel_id"]:
                role = sub["ping_role_id"] if ping and event.kind == "defense" else None
                channels.setdefault(sub["channel_id"], []).append(role)

        def mentions(roles: Sequence[int | None], besides: int | None = None) -> str | None:
            return " ".join(f"<@&{r}>" for r in dict.fromkeys(roles) if r not in (None, besides)) or None

        posts = [
            send_dm(self.bot, user_id, embed=embed, view=alert_view(event), what="legend alert")
            for user_id in people
        ]
        for to in logs:
            posts.append(
                send_clan_log(
                    self.bot,
                    event.clan_tag,
                    "legend_battles",
                    embed,
                    content=mentions(channels.pop(to["channel_id"], []), besides=to["ping_role_id"]),
                    view=alert_view(event),
                    only=[to["channel_id"]],
                    ping=ping,
                )
            )
        for channel_id, roles in channels.items():
            posts.append(
                send_to_channel(
                    self.bot,
                    channel_id,
                    content=mentions(roles),
                    embed=embed,
                    view=alert_view(event),
                    what="legend alert",
                )
            )
        await send_all(posts)

    # -------------------------------------------------------------- background loops

    @keep_running
    @tasks.loop(minutes=2)
    async def board_loop(self) -> None:
        for row in await self.db.live_messages(BOARD_KIND):
            try:
                await self._refresh_board(row)
            except Exception:
                log.exception("Legend board refresh failed for guild %s", row["guild_id"])

    async def _refresh_board(self, row, *, again: bool = False) -> int | None:
        """``again`` and what's returned: see ``update_live_message``."""
        gid = row["guild_id"]
        tags = await repo.board_tags(self.db, gid)
        entries = await repo.board_entries(self.db, tags, legend_day_id())
        embed = E.board_embed(
            title="Legend leaderboard",
            entries=entries,
            updated=_now(),
            color=await guild_color(self.bot, gid),
            latest=E.LATEST_BATTLES,
            empty=E.empty_board(len(tags)),
        )
        add_maintenance_notice(self.bot, embed)
        view = board_view(gid, entries)
        return await update_live_message(self.bot, row, embeds=[embed], view=view, again=again)

    @keep_running
    @tasks.loop(minutes=1)
    async def daily_loop(self) -> None:
        if not data_fresh(self.bot, "players"):  # the day's last battles may not be in: next minute
            return
        now = _now()
        start, _ = legend_day_bounds(now)
        since_reset = now - start
        # Wait for the day's auto defenses (the API shows them up to 12 minutes after the reset); don't
        # backfill old days after downtime. If the API was down over the reset, the post waits for it,
        # then has an hour from its return.
        back = getattr(getattr(self.bot, "collector", None), "back_at", None)
        held = isinstance(back, datetime) and back > start and now - back < timedelta(hours=1)
        if since_reset < timedelta(minutes=15) or (since_reset > timedelta(hours=3) and not held):
            return
        prev_day = (start - timedelta(days=1)).date().isoformat()
        self._daily_missing = {key: v for key, v in self._daily_missing.items() if key[1] == prev_day}
        for clan_tag in await repo.clans_with_daily_log(self.db):
            key = (clan_tag, prev_day)
            if key not in self._daily_missing and await repo.daily_posted(self.db, *key):
                continue
            try:
                await self._post_daily(clan_tag, prev_day)
            except Undelivered:
                pass  # next minute again
            except Exception:
                log.exception("Daily legend summary failed for %s", clan_tag)

    async def _post_daily(self, clan_tag: str, day: str) -> None:
        """Post a clan's summary of the legend day, once in each server that follows it. Where
        Discord couldn't take it, it goes out on a later round."""
        missing = self._daily_missing.pop((clan_tag, day), None)  # None: nobody has it yet
        await repo.mark_daily_posted(self.db, clan_tag, day)
        try:
            rows = await _clan_day(self.bot, clan_tag, day)
            clan = await self.db.get_clan_row(clan_tag)
            embed = E.clan_day_embed(
                clan_name=clan["name"] if clan else clan_tag,
                clan_tag=clan_tag,
                day=day,
                rows=rows,
                color=discord.Color.gold(),
                badge_url=clan["badge_url"] if clan else None,
            )
            await send_clan_log(
                self.bot, clan_tag, "legend_daily", embed, once=f"legend day {day}", only=missing
            )
        except NOT_SENT as e:
            if isinstance(e, Undelivered) and (missing or e.posts):  # some servers have it
                self._daily_missing[clan_tag, day] = e.channels
            elif missing is None:  # due again, for all of them
                await repo.unmark_daily_posted(self.db, clan_tag, day)
            raise

    @keep_running
    @tasks.loop(minutes=1)
    async def reminder_loop(self) -> None:
        if not data_fresh(self.bot, "players"):  # stored attacks may be behind: nobody is reminded on them
            return
        places: dict[Any, list] = {}  # a channel gets a player's reminder once, for all alerts there
        for sub in await repo.reminder_subscriptions(self.db):
            place = sub["channel_id"] or ("DM", sub["user_id"])
            places.setdefault((sub["player_tag"], place), []).append(sub)
        for subs in places.values():
            try:
                await self._remind(subs, _now())  # one that Discord can't take holds up those after it
            except Undelivered:
                pass  # next minute again
            except Exception:
                log.exception("Legend reminder failed for subscription %s", subs[0]["id"])

    async def _remind(self, subs: Sequence[Any], now: datetime) -> bool:
        """Send the one-hour reminder of ``subs``, alerts for one player to one place, if one is due and the
        player has attacks left; True when it went out. Recorded before sending, so a crash doesn't repeat
        it; one that Discord couldn't take is due again."""
        sub = subs[0]
        window = repo.reminder_window(now, sub["league"])
        if window is None or await repo.reminder_sent(self.db, sub["id"], window.period):
            return False
        tag = sub["player_tag"]
        if window.weekly:
            days = await repo.week_days(self.db, tag, ranked_week(now).start)
            done, cap = sum(len(d.stats.attacks) for d in days), weekly_attack_cap(sub["league"])
        else:
            stats = await repo.day_stats(self.db, tag, window.period)
            done, cap = len(stats.attacks), stats.cap
        if not cap or done >= cap:
            return False
        for s in subs:
            await repo.mark_reminder_sent(self.db, s["id"], window.period)
        try:
            await self._send_reminder(sub, window, cap - done, cap, now)
        except NOT_SENT:
            for s in subs:
                await repo.unmark_reminder_sent(self.db, s["id"], window.period)
            raise
        return True

    async def _send_reminder(
        self, sub, window: repo.ReminderWindow, left: int, cap: int, now: datetime
    ) -> None:
        tag, day = sub["player_tag"], legend_day_id(now)
        card = await stored_day_card(self.bot, tag, day, sub["guild_id"])
        embed = E.reminder_embed(
            name=sub["name"] or tag,
            tag=tag,
            left=left,
            cap=cap,
            ends_at=window.ends_at,
            weekly=window.weekly,
            season_ends=window.ends_at == game_season(now).end,
            note=card.note if window.weekly else None,
            color=await guild_color(self.bot, sub["guild_id"]),
        )
        if card.file is not None:
            embed.set_image(url=f"attachment://{card.file.filename}")
        view = day_card_view(tag, day, card, today=day)  # the reminder's day, not the clock's
        # The player's linked Discord account, if any, is mentioned (not the subscriber or a ping role).
        linked = (await self.db.links_for_tags([tag])).get(tag)
        if linked and await not_on_server(self.bot.get_guild(sub["guild_id"]), [linked]):
            linked = None  # it wouldn't reach them
        post = {"embed": embed, "view": view, "file": card.file, "what": "legend reminder"}
        post |= {"once": f"legend reminder {tag} {window.period}", "until": window.ends_at}
        if sub["channel_id"] == 0:
            await send_dm(self.bot, sub["user_id"], **post)
        else:
            ping = f"<@{linked}>" if linked else None
            await send_to_channel(self.bot, sub["channel_id"], content=ping, **post)

    @board_loop.before_loop
    @daily_loop.before_loop
    @reminder_loop.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    # -------------------------------------------------------------- /track

    async def _manageable_subs(self, interaction: discord.Interaction) -> list:
        """The alerts this person looks after: their own, and a manager also those in this server's
        channels."""
        everybodys = await has_permission(interaction)
        return await repo.list_subscriptions(
            self.db,
            user_id=interaction.user.id,
            guild_id=interaction.guild_id if everybodys else None,
        )

    async def _sub_autocomplete(self, interaction: discord.Interaction, current: str):
        """The alerts for /track edit and remove, one's own first: each on its own, then all of a player's.
        Shown are those with every typed word in them."""
        # Without the "…" of a long one: a picked alert comes back as it was shown.
        words, me = current.casefold().rstrip("…").split(), interaction.user.id
        players: dict[str, list] = {}
        for s in sorted(await self._manageable_subs(interaction), key=lambda s: s["user_id"] != me):
            players.setdefault(s["player_tag"], []).append(s)
        offers = []
        for tag, subs in players.items():
            who = name_and_tag(subs[0]["name"], tag, escape=False)
            places = self._places(interaction, subs, 100 - len(f"{who}: "))
            offers += [(f"{who}: {p}", f"{ONE_ALERT}{s['id']}") for p, s in zip(places, subs, strict=True)]
            if len(subs) > 1:
                offers.append((f"{who}: all {len(subs)} alerts", f"{ALL_ALERTS}{tag}"))
        return [
            app_commands.Choice(name=name[:100], value=value)
            for name, value in offers
            if all(word in name.casefold() for word in words)
        ][:25]

    def _places(self, interaction: discord.Interaction, subs: Sequence, room: int) -> list[str]:
        """Where each alert goes, in suggestions with ``room`` characters left for it. No two are the same,
        or nobody could tell which alert they pick: channels of one name come with their category, and
        what is still the same with a number."""
        places, out, seen = [self._place(interaction, s, room) for s in subs], [], Counter()
        often = Counter(places)
        for s, place in zip(subs, places, strict=True):
            if often[place] > 1:
                place = self._place(interaction, s, room, within=True)
            seen[place] += 1
            if (n := seen[place]) > 1:
                place = f"{self._place(interaction, s, room - 6, within=True)} ({n})"
            out.append(place)
        return out

    def _place(self, interaction: discord.Interaction, sub, room: int, *, within: bool = False) -> str:
        """Where an alert goes, in a suggestion with ``room`` characters left for it: with the server's name
        on another one, and with who set it up if somebody else did. ``within``: and what the channel is in,
        its category or the channel of a thread."""
        if not sub["channel_id"]:
            return "your DMs"
        channel, guild = self.bot.get_channel(sub["channel_id"]), self.bot.get_guild(sub["guild_id"])
        more = ""
        if within and isinstance(channel, discord.Thread):
            more = f" in #{clip(channel.parent.name, 20)}" if channel.parent else ""
        elif within and channel and channel.category:
            more = f" in {clip(channel.category.name, 20)}"
        if sub["guild_id"] != interaction.guild_id:
            more += f" on {clip(guild.name, 30) if guild else 'another server'}"
        elif sub["user_id"] != interaction.user.id:
            member = guild and guild.get_member(sub["user_id"])
            more += f", set up by {clip(member.display_name, 20) if member else 'somebody else'}"
        return (clip(f"#{channel.name}", room - len(more)) if channel else "an unknown channel") + more

    async def _chosen_subs(self, interaction: discord.Interaction, picked: str, do: str) -> list:
        """The alerts that /track edit or remove is about: the one that was picked, all of a player's, or,
        for a tag that was typed, the person's own. Only a manager who has none for that player means
        those in the server's channels with it."""
        subs = await self._manageable_subs(interaction)
        if picked.startswith(ONE_ALERT):
            if one := [s for s in subs if f"{ONE_ALERT}{s['id']}" == picked]:
                return one
            raise ResolveError("That alert doesn't exist any more. See `/track list`.")
        tag = parse_tag(picked.removeprefix(ALL_ALERTS))
        subs = [s for s in subs if s["player_tag"] == tag]
        if not subs:
            raise ResolveError(f"You have no alerts for `{tag}` that you can {do}.")
        own = [s for s in subs if s["user_id"] == interaction.user.id]
        return subs if picked.startswith(ALL_ALERTS) or not own else own

    async def _answer_alerts(
        self,
        interaction: discord.Interaction,
        done: str,
        subs: Sequence[Mapping[str, Any]],
        *notes: str | None,
    ) -> None:
        """Tell the person what was done, with each alert as the list shows it, and ``notes`` on it."""
        what = f"Alert {done}" if len(subs) == 1 else f"{len(subs)} alerts {done}"
        blocks, notes = [alert_block(interaction, s) for s in subs], [note for note in notes if note]
        text = "\n\n".join([f"{what}:\n{blocks[0]}", *blocks[1:], *(["\n".join(notes)] if notes else [])])
        if len(text) <= LIST_CHUNK:
            await send_answer(interaction, embed=ok_embed(text), ephemeral=True)
            return
        lines = [f"{block}\n" for block in blocks]
        embeds = list_embeds(f"✅ {what}", lines, color=SUCCESS, notes=notes)
        await send_embeds(interaction, embeds, ephemeral=True)

    async def _next_reminder(self, subs: Sequence[Mapping[str, Any]], league: str | None) -> str | None:
        """For an answer about alerts for a player of that league: when their next reminder comes."""
        on, now = [s["id"] for s in subs if _reminder_on(s)], _now()
        if not on:
            return None
        due = repo.reminder_window(now, league)
        sent = due is not None and all([await repo.reminder_sent(self.db, s, due.period) for s in on])
        at = repo.next_reminder(now, league, sent=sent)
        if at is None:
            return None
        return f"{E.sym('ui_stopwatch', '⏱️')} Next reminder {ts(at, 'f')}, if attacks are left."

    async def _closed_to(self, subs: Sequence[Mapping[str, Any]]) -> list[str]:
        """The warnings for alerts to channels: where nothing arrives, or no reminder (it has a picture)."""
        rights = await rights_in(self.bot, [s["channel_id"] for s in subs if s["channel_id"]])
        closed, to_pictures = closed_among(rights), closed_among(rights, files=True)
        reminded = [s["channel_id"] for s in subs if _reminder_on(s) and s["channel_id"] not in closed]
        return [*closed_lines(closed), *closed_lines(to_pictures, reminded, what="No reminder")]

    async def _check_room(self, interaction: discord.Interaction, *, dms: bool = False) -> None:
        """Refuse one more alert when there are enough: each makes the bot read its player in every
        cycle. Those to people's DMs count for the person, not for the server, whose managers couldn't
        remove them to make room."""
        if dms:
            own = await repo.list_subscriptions(self.db, user_id=interaction.user.id)
            if sum(not s["channel_id"] for s in own) >= SUBS_PER_USER:
                raise ResolveError(f"You already have {SUBS_PER_USER} alerts to your DMs. Remove one first.")
        elif len(await repo.list_subscriptions(self.db, guild_id=interaction.guild_id)) >= SUBS_PER_GUILD:
            raise ResolveError(
                f"This server's channels already have {SUBS_PER_GUILD} alerts. "
                "You can still get alerts by DM."
            )

    @track.command(name="add", description="Get an alert after every ranked attack/defense of a player")
    @app_commands.describe(
        player=NEEDED_PLAYER_OPTION,
        destination="Your DMs (default), or a channel or thread",
        channel="Where to post channel alerts (default: this one); a thread works too",
        attacks="Alerts for attacks (default: on for a new alert)",
        defenses="Alerts for defenses (default: on for a new alert)",
        ping_role=(
            "Role to ping on defenses, in a channel (Bot Managers only; default: nobody for a new alert)"
        ),
        reminder=f"{REMINDER_HELP} (default: no for a new alert)",
    )
    @app_commands.choices(destination=DESTINATIONS)
    @app_commands.autocomplete(player=player_autocomplete)
    async def track_add(
        self,
        interaction: discord.Interaction,
        player: str,
        destination: app_commands.Choice[str] | None = None,
        channel: ChannelOrThread | None = None,
        attacks: bool | None = None,
        defenses: bool | None = None,
        ping_role: discord.Role | None = None,
        reminder: bool | None = None,
    ) -> None:
        tag = parse_tag(player)
        if channel is not None and destination and destination.value == "dm":
            raise ResolveError("Pick your DMs or a channel, not both.")
        to_channel = (destination and destination.value == "channel") or channel is not None
        channel_id = 0
        if to_channel:
            if interaction.guild_id is None:
                raise ResolveError("Channel alerts can only be set up inside a server.")
            target = await picked_or_here(interaction, channel)
            check_can_post(interaction, target, files=bool(reminder))
            channel_id = target.id  # type: ignore[union-attr]
        if ping_role and not to_channel:
            raise ResolveError("A ping role only applies to channel alerts.")
        if ping_role and not await has_permission(interaction):
            raise ResolveError("Only managers can set a ping role.")
        cant_ping = check_can_ping(interaction, ping_role, target) if ping_role else None
        # The person's alert for the same player and place: what isn't given stays as it is there.
        place, existing = (interaction.user.id, channel_id), await repo.subscriptions_for_player(self.db, tag)
        before = next((s for s in existing if (s["user_id"], s["channel_id"]) == place), None)
        was = before or {"attacks": True, "defenses": True, "day_end_reminder": False, "ping_role_id": None}
        attacks = bool(was["attacks"]) if attacks is None else attacks
        defenses = bool(was["defenses"]) if defenses is None else defenses
        reminder = bool(was["day_end_reminder"]) if reminder is None else reminder
        if not (attacks or defenses or reminder):
            raise ResolveError("Turn on at least one of attacks, defenses or the reminder.")
        if before is None:
            await self._check_room(interaction, dms=not to_channel)
        await interaction.response.defer(ephemeral=True)
        p = await self.coc.get_player(tag)
        sub_id = await repo.add_subscription(
            self.db,
            guild_id=interaction.guild_id,
            user_id=interaction.user.id,
            player_tag=p.tag,
            channel_id=channel_id,
            attacks=attacks,
            defenses=defenses,
            ping_role_id=ping_role.id if ping_role else was["ping_role_id"],
            reminder=reminder,
            created_by=interaction.user.id,
        )
        alert = {**await repo.get_subscription(self.db, sub_id), "name": p.name}
        closed = [*await self._closed_to([alert]), *no_dms(interaction, [alert])]
        coming = None if closed else await self._next_reminder([alert], league_name(p))
        later = "ℹ️ Alerts start once the player reaches Dragon League 28 or higher."
        await self._answer_alerts(
            interaction,
            "updated" if before else "created",
            [alert],
            coming,
            None if is_tracked_ranked(league_name(p)) else later,
            *closed,
            cant_ping,
        )

    @track.command(name="remove", description="Stop alerts for a player")
    @app_commands.autocomplete(player=_sub_autocomplete)
    @app_commands.describe(player=ALERT_OPTION)
    async def track_remove(self, interaction: discord.Interaction, player: str) -> None:
        subs = await self._chosen_subs(interaction, player, "remove")
        async with self.db.batch():
            for s in subs:
                await repo.delete_subscription(self.db, s["id"])
        await self._answer_alerts(interaction, "removed", subs)

    async def _stored_who(self, tag: str) -> str:
        """A stored player in a reply: their name linked to their profile, and the tag."""
        row = await self.db.get_player_row(tag)
        return _who(row["name"] if row else None, tag)

    @track.command(
        name="list", description="List your alerts (managers also see those in this server's channels)"
    )
    async def track_list(self, interaction: discord.Interaction) -> None:
        subs = await self._manageable_subs(interaction)
        embeds = list_embeds(
            f"Legend alerts ({len(subs)})" if subs else "Legend alerts",
            [f"{alert_block(interaction, s)}\n" for s in subs],
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No alerts set up. Use `/track add`.",
            notes=[*await self._closed_to(subs), *no_dms(interaction, subs)],
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    @track.command(
        name="edit", description="Change alerts for a player (what you leave empty stays as it is)"
    )
    @app_commands.autocomplete(player=_sub_autocomplete)
    @app_commands.describe(
        player=ALERT_OPTION,
        attacks="Alerts for attacks on or off (default: no change)",
        defenses="Alerts for defenses on or off (default: no change)",
        channel="Post the alerts in this channel or thread instead (default: no change)",
        ping_role="Role to ping on defenses, in a channel (Bot Managers only; default: no change)",
        clear_ping="Remove the ping role (default: no)",
        reminder=f"{REMINDER_HELP} (default: no change)",
    )
    async def track_edit(
        self,
        interaction: discord.Interaction,
        player: str,
        attacks: bool | None = None,
        defenses: bool | None = None,
        channel: ChannelOrThread | None = None,
        ping_role: discord.Role | None = None,
        clear_ping: bool = False,
        reminder: bool | None = None,
    ) -> None:
        subs = await self._chosen_subs(interaction, player, "edit")
        if ping_role and not await has_permission(interaction):
            raise ResolveError("Only managers can set a ping role.")
        if ping_role and clear_ping:
            raise ResolveError("Pick a ping role or clear it, not both.")
        if channel is not None and interaction.guild_id is None:
            raise ResolveError("Channel alerts can only be set up inside a server.")
        changes: dict[str, Any] = {}
        if attacks is not None:
            changes["attacks"] = int(attacks)
        if defenses is not None:
            changes["defenses"] = int(defenses)
        if ping_role is not None:
            changes["ping_role_id"] = ping_role.id
        if clear_ping:
            changes["ping_role_id"] = None
        if channel is not None:
            changes["channel_id"] = channel.id
        if reminder is not None:
            changes["day_end_reminder"] = int(reminder)
        if not changes:
            raise ResolveError("Nothing to change.")
        edits, cant_ping = alert_edits(subs, changes, interaction.guild_id), None
        changed = [{**s, **edit} for s, edit in edits]
        if channel is not None:
            moved = [s for s, (_, edit) in zip(changed, edits, strict=True) if "channel_id" in edit]
            check_can_post(interaction, channel, files=any(map(_reminder_on, moved)))
        for s, edit in edits:  # the same rules as /track add
            if "channel_id" in edit and not s["channel_id"]:  # so far to the person's DMs
                await self._check_room(interaction)
            if edit.get("ping_role_id"):
                where = channel or self.bot.get_channel(s["channel_id"])
                cant_ping = check_can_ping(interaction, ping_role, where) or cant_ping
        closed = await self._closed_to(changed)
        if closed and reminder:
            raise ResolveError("\n".join(["Nothing was changed.", *closed]))
        try:
            async with self.db.batch():  # all of them or none
                for s, edit in edits:
                    await repo.update_subscription(self.db, s["id"], **edit)
        except sqlite3.IntegrityError as e:  # a person has one alert for a player in a channel
            who = L.player_ref(subs[0]["name"], subs[0]["player_tag"])
            raise ResolveError(
                f"Two alerts for {who} would post in {channel.mention}, so nothing was changed."
            ) from e
        closed += no_dms(interaction, changed)
        coming = None if closed else await self._next_reminder(changed, changed[0]["league"])
        await self._answer_alerts(interaction, "updated", changed, coming, *closed, cant_ping)

    # -------------------------------------------------------------- /legends

    async def _resolve_player(self, interaction, player, user) -> str:
        return await resolve_player(interaction, player, user)

    @legends.command(name="day", description="A player's ranked attacks and defenses for a legend day")
    @app_commands.autocomplete(player=player_autocomplete)
    @app_commands.describe(
        player=PLAYER_OPTION,
        user=USER_OPTION,
        day_offset=DAY_OPTION,
    )
    async def legends_day(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        day_offset: app_commands.Range[int, 0, 60] = 0,
    ) -> None:
        tag = await self._resolve_player(interaction, player, user)
        day = legend_day_id(_now() - timedelta(days=day_offset))
        gid = interaction.guild_id
        shown: dict[str, DayCard] = {}  # each account's card as last drawn, for what goes around it

        async def render(t: str) -> tuple[discord.Embed | None, discord.File | None]:
            card = shown[t] = await player_day_card(self.bot, t, day, gid)
            return card.embed, card.file

        async def buttons(t: str) -> list[discord.ui.Item]:
            return day_card_items(t, day, shown[t])

        async def note(t: str) -> str | None:
            return shown[t].note

        await interaction.response.defer()
        card = await player_day_card(self.bot, tag, day, gid)
        if card.embed is not None:
            add_maintenance_notice(self.bot, card.embed)
        view = day_card_view(tag, day, card)
        switcher = None
        if not player:
            links = await self.db.get_links((user or interaction.user).id)
            if len(links) > 1:
                view = switcher = AltSelectView(
                    interaction.user.id, links, render, buttons, current=tag, note=note
                )
                for item in day_card_items(tag, day, card):
                    view.add_item(item)
        sent = await interaction.followup.send(**card_message(card, view))
        if switcher is not None:
            await switcher.remember(interaction, sent)

    @legends.command(
        name="armies",
        description="Armies a player faced or used on a legend day (below Legend League I: the whole week)",
    )
    @app_commands.autocomplete(player=player_autocomplete)
    @app_commands.describe(
        player=PLAYER_OPTION,
        user=USER_OPTION,
        day_offset=f"{DAY_OPTION} Below Legend League I, an earlier day shows older armies",
        side="Defenses: the attackers' armies (default); Attacks: the player's own",
    )
    @app_commands.choices(side=SIDES)
    async def legends_armies(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        day_offset: app_commands.Range[int, 0, 60] = 0,
        side: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await self._resolve_player(interaction, player, user)
        target = "att" if side and side.value == "attack" else "def"
        day = legend_day_id(_now() - timedelta(days=day_offset))
        await interaction.response.defer()
        await _send_view(interaction, target, tag, day)

    @legends.command(name="week", description="A player's ranked week (weekly tournaments)")
    @app_commands.autocomplete(player=player_autocomplete)
    @app_commands.describe(
        player=PLAYER_OPTION,
        user=USER_OPTION,
        weeks_ago="0 = this week (default), 1 = last week, ...",
    )
    async def legends_week(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        weeks_ago: app_commands.Range[int, 0, 12] = 0,
    ) -> None:
        tag = await self._resolve_player(interaction, player, user)
        week = ranked_week(_now() - timedelta(weeks=weeks_ago))
        await interaction.response.defer()
        await interaction.followup.send(**await week_page(self.bot, tag, week, interaction.guild_id))

    async def _season_autocomplete(self, interaction: discord.Interaction, current: str):
        """The seasons with days stored for the player that the other options stand for; the last two when
        that's nobody known."""
        player, user = (getattr(interaction.namespace, option, None) for option in ("player", "user"))
        try:
            tag = await self._resolve_player(interaction, player, user)
            seasons = await repo.seasons_for_player(self.db, tag)
        except ResolveError:
            seasons = []
        return _season_choices(seasons or [previous_game_season(_now()).id], current)

    @legends.command(name="logs", description="Day-by-day legend stats for a season")
    @app_commands.autocomplete(player=player_autocomplete, season=_season_autocomplete)
    @app_commands.describe(
        player=PLAYER_OPTION,
        user=USER_OPTION,
        season="Pick a season, or type a date in it like 2026-11-02 (default: this season)",
        details="Add heroes and equipment, and the most-used army, to the season card (default: no)",
        levels="Also show hero, equipment and pet levels on the card, with the details (default: no)",
    )
    async def legends_logs(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        season: str | None = None,
        details: bool = False,
        levels: bool = False,
    ) -> None:
        tag = await self._resolve_player(interaction, player, user)
        day = legend_day_id(_now())  # opens on the season's day-by-day history; Today is a click away
        if past := _past_season(season):  # up to its last day
            day = _last_day(past)
        await interaction.response.defer()
        await _send_view(interaction, "season", tag, day, details=details or levels, levels=levels)

    @legends.command(name="history", description="A player's legend results across seasons")
    @app_commands.autocomplete(player=player_autocomplete)
    @app_commands.describe(
        player=PLAYER_OPTION,
        user=USER_OPTION,
    )
    async def legends_history(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
    ) -> None:
        tag = await self._resolve_player(interaction, player, user)
        seasons = await _player_seasons(self.db, tag)
        if player and not seasons and await answered_not_followed(interaction, tag):
            return
        row = await self.db.get_player_row(tag)
        names = [r["name"] for r in await self.db.name_history(tag)]
        embed = E.history_embed(
            name=row["name"] if row else tag,
            tag=tag,
            seasons=seasons,
            best_trophies=row["best_trophies"] if row else None,
            names=names,
            color=await guild_color(self.bot, interaction.guild_id),
        )
        await send_answer(interaction, embed=add_maintenance_notice(self.bot, embed))

    async def clan_page(self, guild_id: int | None, page: str, clan: str, arg: str) -> Page:
        """/legends clan ("legends") or /legends leaderboard, for the command and for each click under it
        (see ``_clan_views``): today's, the last season's, or the season's with the id ``arg``."""
        draw = self._clan_board if page == "legends" else self._family_board
        if arg == LAST:
            arg = previous_game_season(_now()).id  # 🔄 stays with this season when the next one ends
        tags = await clans_of(self.db, guild_id, clan)
        embed = await draw(guild_id, tags, None if arg == NOW else season_by_id(arg))
        embed.timestamp = discord.utils.utcnow()
        view = await clan_page_view(self.db, guild_id, page, clan, arg)
        return add_maintenance_notice(self.bot, embed), view

    @legends.command(
        name="clan", description="A clan's legend leaderboard: today's, or a past season's final standings"
    )
    @app_commands.autocomplete(clan=clan_autocomplete, season=_clans_season_autocomplete)
    @app_commands.describe(
        clan=CLAN_OPTION,
        season=PAST_SEASON,
    )
    async def legends_clan(
        self, interaction: discord.Interaction, clan: str | None = None, season: str | None = None
    ) -> None:
        if interaction.guild_id is None:
            raise ResolveError("Use this inside a server.")
        tag, past = await resolve_clan(interaction, clan), _past_season(season)
        embed, view = await self.clan_page(interaction.guild_id, "legends", tag, past.id if past else NOW)
        await interaction.response.send_message(embed=embed, view=view)

    async def _season_standings(self, tags: list[str], season: Window, **look: Any) -> discord.Embed:
        """How the clans finished a season that's over."""
        # Asked first: if the ranking comes in between, the page isn't called final with other numbers.
        official = await ranks.final_ranking_id(self.db, season) is not None
        return E.standings_embed(
            season=season,
            standings=await repo.final_standings(self.db, tags, season),
            official=official,
            then=bool(await repo.clans_followed_then(self.db, tags, season)),
            clans=len(tags),
            **look,
        )

    async def _clan_board(self, guild_id: int | None, tags: list[str], past: Window | None) -> discord.Embed:
        [tag] = tags
        row = await self.db.get_clan_row(tag)
        look = dict(
            color=await guild_color(self.bot, guild_id),
            clan_name=row["name"] if row else tag,
            clan_tag=tag,
            badge_url=row["badge_url"] if row else None,
        )
        if past:
            return await self._season_standings(tags, past, **look)
        members = await repo.legend_members(self.db, tags)
        entries = await repo.board_entries(self.db, members, legend_day_id())
        return _with_season_end(
            E.board_embed(
                title="Legends today",
                entries=entries,
                latest=E.LATEST_BATTLES,
                empty=E.nobody_ranked(1),
                **look,
            )
        )

    @legends.command(
        name="leaderboard",
        description="Legend ranking across this server's clans: today's, or a past season's final standings",
    )
    @app_commands.describe(
        clans=CLANS_OPTION,
        season=PAST_SEASON,
    )
    @app_commands.autocomplete(clans=clans_autocomplete, season=_clans_season_autocomplete)
    async def legends_leaderboard(
        self, interaction: discord.Interaction, clans: str | None = None, season: str | None = None
    ) -> None:
        if interaction.guild_id is None:
            raise ResolveError("Use this inside a server.")
        tags, past = await resolve_clans(interaction, clans), _past_season(season)
        embed, view = await self.clan_page(
            interaction.guild_id, "leaderboard", " ".join(tags) if clans else ALL, past.id if past else NOW
        )
        await interaction.response.send_message(embed=embed, view=view)

    async def _family_board(
        self, guild_id: int | None, tags: list[str], past: Window | None
    ) -> discord.Embed:
        color = await guild_color(self.bot, guild_id)
        if past:
            return await self._season_standings(tags, past, color=color)
        members = await repo.legend_members(self.db, tags)
        entries = await repo.board_entries(self.db, members, legend_day_id())
        return _with_season_end(
            E.board_embed(
                title="Family legend leaderboard",
                entries=entries,
                color=color,
                latest=E.LATEST_BATTLES,
                empty=E.nobody_ranked(len(tags)),
            )
        )

    # -------------------------------------------------------------- /legendboard

    async def _board_row(self, guild_id: int):
        rows = [r for r in await self.db.live_messages(BOARD_KIND) if r["guild_id"] == guild_id]
        return rows[0] if rows else None

    async def _board_autocomplete(self, interaction: discord.Interaction, current: str):
        out = []
        for tag in await repo.board_tags(self.db, interaction.guild_id):
            label = f"{await _player_name(self.bot, tag)} ({tag})"
            if current.lower() in label.lower():
                out.append(app_commands.Choice(name=label[:100], value=tag))
        return out[:25]

    @legendboard.command(name="setchannel", description="Post the live legend leaderboard in a channel")
    @manager()
    @app_commands.describe(channel="Channel or thread for the leaderboard")
    async def board_setchannel(self, interaction: discord.Interaction, channel: ChannelOrThread) -> None:
        check_can_post(interaction, channel)  # before the old board goes
        await interaction.response.defer(ephemeral=True)
        which = (interaction.guild_id, BOARD_KIND, "")
        answer = await set_up_live(
            self.bot, which, channel, self._refresh_board, "The live legend leaderboard"
        )
        await interaction.followup.send(embed=answer, ephemeral=True)

    @legendboard.command(name="add", description="Add a player to the leaderboard")
    @app_commands.autocomplete(player=player_autocomplete)
    @manager()
    @app_commands.describe(player=NEEDED_PLAYER_OPTION)
    async def board_add(self, interaction: discord.Interaction, player: str) -> None:
        tag = parse_tag(player)
        await interaction.response.defer(ephemeral=True)
        p = await self.coc.get_player(tag)
        added = await repo.board_add(self.db, interaction.guild_id, [p.tag])
        who = _who(p.name, p.tag)
        if added:
            text = f"Added {who} to the leaderboard."
            if not is_tracked_ranked(league_name(p)):
                text += "\nℹ️ Their attacks and defenses show once they reach Dragon League 28 or higher."
            embed = ok_embed(text)
        elif p.tag in await repo.board_tags(self.db, interaction.guild_id):
            embed = fail_embed(f"{who} is on the leaderboard already.")
        else:
            embed = fail_embed(
                f"The leaderboard is full ({repo.BOARD_LIMIT} players). Take someone off with "
                f"`/legendboard remove` to make room for {who}."
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @legendboard.command(
        name="import",
        description="Add a clan's ranked members (Dragon League 28 or higher) to the leaderboard",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Append", value="append"),
            app_commands.Choice(name="Replace", value="replace"),
        ]
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        mode="Add to the players already listed (default), or replace them",
    )
    async def board_import(
        self, interaction: discord.Interaction, clan: str, mode: app_commands.Choice[str] | None = None
    ) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer(ephemeral=True)
        c = await self.coc.get_clan(tag)
        tags = [
            m.tag
            for m in sorted(c.members, key=lambda m: trophy_order(league_name(m), m.trophies))
            if is_tracked_ranked(league_name(m))
        ]
        clan_ref = f"[{discord.utils.escape_markdown(c.name)}]({clan_link(c.tag)})"
        if not tags:
            raise ResolveError(
                f"Nobody in {clan_ref} is in Dragon League 28 or higher. The leaderboard stays as it is."
            )
        if mode and mode.value == "replace":
            await repo.board_clear(self.db, interaction.guild_id)
        listed = set(tags).intersection(await repo.board_tags(self.db, interaction.guild_id))
        added = await repo.board_add(self.db, interaction.guild_id, tags)
        await interaction.followup.send(
            embed=import_answer(clan_ref, len(tags), added, len(listed)), ephemeral=True
        )

    @legendboard.command(name="remove", description="Remove a player from the leaderboard")
    @app_commands.autocomplete(player=_board_autocomplete)
    @manager()
    @app_commands.describe(player=NEEDED_PLAYER_OPTION)
    async def board_remove(self, interaction: discord.Interaction, player: str) -> None:
        tag = parse_tag(player)
        ok = await repo.board_remove(self.db, interaction.guild_id, tag)
        who = await self._stored_who(tag)
        await interaction.response.send_message(
            embed=ok_embed(f"Removed {who} from the leaderboard.")
            if ok
            else fail_embed(f"{who} isn't on the leaderboard."),
            ephemeral=True,
        )

    @legendboard.command(name="list", description="Players on the leaderboard")
    async def board_list(self, interaction: discord.Interaction) -> None:
        tags = await repo.board_tags(self.db, interaction.guild_id)
        entries = await repo.board_entries(self.db, tags, legend_day_id())
        embed = E.board_embed(
            title=f"Legend leaderboard players ({len(tags)}/{repo.BOARD_LIMIT})",
            entries=entries,
            color=await guild_color(self.bot, interaction.guild_id),
            empty=E.empty_board(len(tags)),
        )
        missing = sorted(set(tags) - {e.player_tag for e in entries})
        if missing:  # at most 50 tags: always within a field
            embed.add_field(name=f"Waiting for data ({len(missing)})", value=", ".join(missing), inline=False)
        await interaction.response.send_message(embed=add_maintenance_notice(self.bot, embed), ephemeral=True)

    @legendboard.command(name="post", description="Refresh (or re-post) the live leaderboard now")
    @manager()
    async def board_post(self, interaction: discord.Interaction) -> None:
        row = await self._board_row(interaction.guild_id)
        if row is None:
            raise ResolveError("Set a channel first with `/legendboard setchannel`.")
        await interaction.response.send_message(
            embed=ok_embed(f"Refreshing the leaderboard in <#{row['channel_id']}>."), ephemeral=True
        )
        await self._refresh_board(row, again=True)

    @legendboard.command(
        name="disable", description="Stop the live legend leaderboard and delete its message"
    )
    @manager()
    async def board_disable(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        row = await self.db.delete_live_message(interaction.guild_id, BOARD_KIND, "")
        if row is None:
            raise ResolveError(
                "There's no live legend leaderboard here. `/legendboard setchannel` starts one."
            )
        text = live_stopped("the live legend leaderboard", row, await take_down(self.bot, [row]))
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)

    # -------------------------------------------------------------- /top

    async def _countries(self) -> list[coc.Location]:
        """The game's countries. When they couldn't be read, whoever needs them next asks again."""
        if not self._locations:
            self._locations = await self.coc.search_locations(limit=None)
        return [x for x in self._locations if x.is_country]

    async def _location_autocomplete(self, interaction: discord.Interaction, current: str):
        try:
            countries = await self._countries()
        except Exception:
            countries = []
        out = [
            app_commands.Choice(name=c.name[:100], value=str(c.id))
            for _, c in matching_countries(countries, current)
        ]
        if "global".startswith(_plain(current)):  # also as long as nothing is typed
            out.insert(0, app_commands.Choice(name="Global", value="global"))
        return out[:25]

    async def _location(self, raw: str | None) -> tuple[Any, str]:
        """(location id for the API, display name with the flag). A picked country comes as its id; a typed
        one is good too when it's clear which is meant."""
        if not raw or _plain(raw) == "global":
            return "global", "Global"
        countries = await self._countries()
        fits = matching_countries(countries, raw)
        found = (
            [c for c in countries if str(c.id) == raw]
            or [c for fit, c in fits if fit == 0]
            or [c for _, c in fits]
        )
        if not found:
            raise ResolveError(
                f"There's no country `{typed_text(raw)}` in the game's list. Type its first letters and "
                "pick it."
            )
        if len(found) > 1:
            raise ResolveError(f"Several countries fit `{typed_text(raw)}`: pick one from the list.")
        [country] = found
        return country.id, f"{country_flags.flag_emoji(country.country_code)} {country.name}".strip()

    async def _family_tags(self, guild_id: int | None) -> tuple[set[str], set[str]]:
        """(player tags, clan tags) tracked by this server, for highlighting."""
        if guild_id is None:
            return set(), set()
        clans = set(await self.db.get_guild_clans(guild_id))
        rows = await self.db.fetchall(
            "SELECT player_tag FROM players WHERE clan_tag IN "
            "(SELECT clan_tag FROM guild_clans WHERE guild_id = ?)",
            (guild_id,),
        )
        tags = {r["player_tag"] for r in rows} | set(await repo.board_tags(self.db, guild_id))
        return tags, clans

    @top.command(name="players", description="Top players globally or in a country")
    @app_commands.autocomplete(location=_location_autocomplete)
    @app_commands.describe(
        location=COUNTRY_OPTION,
        show_clans="Show each player's clan instead of the trophies (default: no)",
    )
    async def top_players(
        self, interaction: discord.Interaction, location: str | None = None, show_clans: bool = False
    ) -> None:
        await interaction.response.defer()
        loc_id, loc_name = await self._location(location)
        players = await self.coc.get_location_players(loc_id, limit=200)
        highlight, _ = await self._family_tags(interaction.guild_id)
        color = await guild_color(self.bot, interaction.guild_id)
        pages = max(1, -(-len(players) // PAGE_SIZE))

        async def render(page: int) -> discord.Embed:
            chunk = players[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
            return E.top_players_embed(
                title=f"Top players · {loc_name}",
                players=chunk,
                page=page,
                pages=pages,
                highlight=highlight,
                show_clans=show_clans,
                color=color,
            )

        pager = Pager(interaction.user.id, pages, render)
        await pager.remember(interaction, await interaction.followup.send(embed=await render(0), view=pager))

    @top.command(name="clans", description="Top clans globally or in a country")
    @app_commands.autocomplete(location=_location_autocomplete)
    @app_commands.describe(location=COUNTRY_OPTION)
    async def top_clans(self, interaction: discord.Interaction, location: str | None = None) -> None:
        await interaction.response.defer()
        loc_id, loc_name = await self._location(location)
        clans = await self.coc.get_location_clans(loc_id, limit=200)
        _, highlight = await self._family_tags(interaction.guild_id)
        color = await guild_color(self.bot, interaction.guild_id)
        pages = max(1, -(-len(clans) // PAGE_SIZE))

        async def render(page: int) -> discord.Embed:
            chunk = clans[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
            return E.top_clans_embed(
                title=f"Top clans · {loc_name}",
                clans=chunk,
                page=page,
                pages=pages,
                highlight=highlight,
                color=color,
            )

        pager = Pager(interaction.user.id, pages, render)
        await pager.remember(interaction, await interaction.followup.send(embed=await render(0), view=pager))

    @top.command(name="today", description="Best offense or defense today among tracked players")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Best offense", value="offense"),
            app_commands.Choice(name="Best defense", value="defense"),
        ]
    )
    @app_commands.describe(
        mode="Rank by attacks or by defenses",
        min_battles="Only players with at least this many battles of that kind (default: 0)",
    )
    async def top_today(
        self,
        interaction: discord.Interaction,
        mode: app_commands.Choice[str],
        min_battles: app_commands.Range[int, 0, 8] = 0,
    ) -> None:
        day = legend_day_id()
        legend_one, weekly = [
            await repo.top_today(self.db, day, mode.value, min_battles, TOP_ROWS, weekly=weekly)
            for weekly in (False, True)
        ]
        kind = "attacks" if mode.value == "offense" else "defenses"
        nobody = f"Nobody has {min_battles} {kind} yet today." if min_battles > 1 else f"No {kind} yet today."
        embed = discord.Embed(
            title=f"{mode.name} · Legend day {E._date(day)}",
            color=await guild_color(self.bot, interaction.guild_id),
            description=top_today_tables(legend_one, weekly, mode.value) or nobody,
        )
        embed.set_footer(text="Among players ClashHero tracks · days reset 05:00 UTC")
        await interaction.response.send_message(embed=add_maintenance_notice(self.bot, embed))


async def setup(bot) -> None:
    await bot.add_cog(Legends(bot))
