"""Family-wide summaries across every clan linked to the server."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any, NamedTuple

import coc
import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog, picked_line, refresh_button
from clashhero.cogs._info_embeds import sym, with_icon
from clashhero.cogs._live_embeds import (
    ACTIVITY,
    GAMES_CLAN_HEADERS,
    fit_names,
    games_cap,
    games_cap_line,
    games_clan_rows,
    games_counted,
    games_dates_lines,
    games_players_line,
    games_since,
    games_since_text,
    games_unseen,
    no_games_result,
    since_lines,
    since_text,
    trophy_table,
)
from clashhero.cogs._log_embeds import arrow, star_icon, war_label
from clashhero.cogs._options import CLANS_OPTION, GAMES_OPTION, SEASON_OPTION
from clashhero.cogs._war_embeds import (
    BLANK,
    DESCRIPTION_LIMIT,
    FIELD_LIMIT,
    LEFT_MARK,
    TYPE_NAMES,
    WAR_TYPE_CHOICES,
    add_fields,
    bold_count,
    cwl_season_label,
    escape,
    fit_body,
    fit_more,
    left_note,
    listed,
    name_marks,
    no_results_text,
    nobody_missed_text,
    phone_table,
    recorded_rounds_text,
    same_names,
    set_clan,
    wars_left_out_line,
)
from clashhero.cogs._war_views import _picked, _stat_emoji, answer_click
from clashhero.cogs.cwl import league_group
from clashhero.cogs.info import SEASON_CHOICES, donation_totals
from clashhero.db.database import Database
from clashhero.repos import stats
from clashhero.repos import war as war_repo
from clashhero.repos.capital import counted_since
from clashhero.services.collector import key_refused
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import (
    MISSING,
    NO_ROWS,
    chunk_lines,
    clan_link,
    clip,
    maintenance_notice,
    make_embed,
    shown_name,
    ts,
)
from clashhero.utils.resolve import clans_autocomplete, resolve_clans
from clashhero.utils.seasons import (
    Window,
    cwl_search,
    cwl_season_id,
    cwl_season_key,
    day_range,
    game_season,
    latest_clan_games,
    previous_game_season,
    season_label,
    season_reach,
    utcnow,
)
from clashhero.utils.style import ICONS, SEP, chip, chip_width

log = logging.getLogger(__name__)

WEEKEND_CHOICES = [
    app_commands.Choice(name="Latest Raid Weekend", value="current"),
    app_commands.Choice(name="The Raid Weekend before", value="previous"),
]
GAMES_CHOICES = [
    app_commands.Choice(name="Latest Clan Games", value="current"),
    app_commands.Choice(name="The Clan Games before", value="previous"),
]
STATE_LABELS = {"preparation": "Preparation", "inWar": "Battle day", "warEnded": "Ended"}
TABLE_LIMIT = 1800  # characters per table: two tables and the totals share a description
SMALL_PRINT_LIMIT = 1200  # the same for the small print at the end
NAMES_LIMIT = 1000  # and for the names of the clans that a page has no room for

# /summary best: each category's game icon (shown once it's uploaded).
BEST_ICONS = {
    "Donations": "ui_donate_troops",
    "War stars": "ui_war_star",
    "Gold contributed": "res_capital_gold",
    "Attack wins": "ui_sword",
    "Activity": "ui_stopwatch",
    "Clan Games": "ui_clan_games",
}


def clan_names(rows: Sequence) -> dict[str, str]:
    return {r["clan_tag"]: shown_name(r["name"], r["clan_tag"]) for r in rows}


def section(title: str) -> str:
    """A bold heading between two tables (a table's code block ends without a newline)."""
    return f"\n**{title}**\n"


def clan_table(rows: Sequence[Sequence[object]], headers: Sequence[str], empty: str = NO_ROWS) -> str:
    """A per-clan table, the clan's name in the LAST column (nothing can be lined up after a name in
    Discord's code font). ``empty`` without rows."""
    return phone_table(rows, [*headers, "CLAN"], limit=TABLE_LIMIT, empty=empty)


def player_table(
    rows: Sequence[Sequence[object]],
    headers: Sequence[str],
    tails: Sequence[str],
    limit: int = TABLE_LIMIT,
) -> str:
    """A players table, the player's name last (``tails``: what stands right behind it)."""
    return phone_table(rows, [*headers, "NAME"], limit=limit, tails=tails)


def small_print(*parts: str) -> str:
    """The small print for the end of a page, a line for each one in ``parts``."""
    lines = [line.removeprefix("-# ") for part in parts for line in part.splitlines() if line]
    return "".join(f"\n-# {line}" for line in fit_more(lines, SMALL_PRINT_LIMIT).splitlines())


def who_left(players: Sequence[Mapping[str, Any]], tags: Sequence[str]) -> str:
    """What the star behind some of these ``players`` means, on a page about the clans ``tags``."""
    return left_note(players, "the clan" if len(tags) == 1 else "the clans")


def as_many_as_fit(blocks: int, text: Callable[[int], str]) -> str:
    """A page of so many ``blocks``. ``text``: the page with the first few of them, on which the clans of the
    others are named."""
    pages = (text(shown) for shown in range(blocks, -1, -1))
    return next((page for page in pages if len(page) <= DESCRIPTION_LIMIT), "")


def season_footer(w: Window) -> str:
    """``Season Nov 2 – Nov 30, 2026``."""
    return f"Season {season_label(w)}"


def war_block(name: str, war: Mapping[str, Any], *, private: bool = False) -> list[str]:
    """/summary wars, one clan: the matchup (the opponent linked); the war and its size; the score
    with a green ▲ when ahead or a red ▼ when behind (once battle day starts); and the day's end.
    ``private``: its war log is, so the game doesn't show its wars any more, only CWL rounds."""
    head = f"**{escape(name)}**"
    if war.get("opponent_name"):
        opponent = escape(war["opponent_name"], war.get("opponent_tag") or MISSING)
        if war.get("opponent_tag"):
            opponent = f"[{opponent}]({clan_link(war['opponent_tag'])})"
        head += f" vs **{opponent}**"
    size = war.get("team_size")
    lines = [head, f"{sym('ui_sword', '⚔️')} {war_label(war)}" + (f" · {size} vs {size}" if size else "")]
    state = war.get("state")
    if state != "preparation":
        ours = (war.get("clan_stars") or 0, war.get("clan_destruction") or 0)
        theirs = (war.get("opponent_stars") or 0, war.get("opponent_destruction") or 0)
        trend = arrow("up") if ours > theirs else arrow("down") if ours < theirs else ""
        score = f"{star_icon()} **{ours[0]}** – **{theirs[0]}** · {ours[1]:.1f}% – {theirs[1]:.1f}%"
        lines.append(f"{trend} {score}".strip())
    if state == "preparation":
        when = f"Preparation · battle day {ts(war.get('start_time'))}"
    elif state == "inWar":
        when = f"Battle day · ends {ts(war.get('end_time'))}"
    else:
        when = f"{STATE_LABELS.get(state) or 'Ended'} {ts(war.get('end_time'))}"
    lines.append(f"{ICONS['time']} {when}")
    if private and war.get("war_type") != "cwl":
        lines.append(f"{ICONS['warning']} The war log is private now, so this may be out of date.")
    return lines


def wars_body(clans: Sequence[tuple[str, Mapping[str, Any] | None, bool]]) -> str:
    """/summary wars: a block for each clan that's in a war, then for each one with a private war log, and
    those that aren't in a war together on the last line. ``clans``: (name, its war, whether its war log is
    private)."""
    at_war = [escape(name) for name, war, _ in clans if war]
    hidden = [escape(name) for name, war, private in clans if private and not war]
    idle = [escape(name) for name, war, private in clans if not private and not war]
    unseen = f"{ICONS['warning']} The war log is private, so its wars can't be seen."
    blocks = ["\n".join(war_block(name, war, private=private)) for name, war, private in clans if war]
    blocks += [f"**{name}**\n{unseen}" for name in hidden]

    def text(shown: int) -> str:
        parts = blocks[:shown]
        if names := at_war[shown:]:
            also = f"Also at war: **{fit_names(names, NAMES_LIMIT)}**."
            parts.append(f"{also} Pick them under `clans` to see their wars.")
        if names := hidden[max(0, shown - len(at_war)) :]:
            parts.append(f"Also with a private war log: **{fit_names(names, NAMES_LIMIT)}**")
        if idle:
            parts.append(f"Not in war: **{fit_names(idle, NAMES_LIMIT)}**")
        return "\n\n".join(parts)

    return as_many_as_fit(len(blocks), text)


LEAGUE_TIERS = ("bronze", "silver", "gold", "crystal", "master", "champion", "titan", "legend")
_DIVISIONS = {"iii": 1, "ii": 2, "i": 3}


def league_order(name: str) -> tuple[int, int]:
    """Sort key for a war league, higher is better: Titan League I above Champion League III, any
    league above Unranked (and names it doesn't know)."""
    words = name.lower().split()
    tier = LEAGUE_TIERS.index(words[0]) if words and words[0] in LEAGUE_TIERS else -1
    return tier, _DIVISIONS.get(words[-1], 0) if len(words) > 1 else 0


class CwlStatus(NamedTuple):
    """What /summary cwl-status says about a clan."""

    playing: bool | None  # in CWL this season; None when that can't be told
    about: str = ""  # behind its name: its record, or why it has none
    now: str = ""  # the line below: the round that is on
    note: str = ""  # small print under that: what the bot doesn't know


SEASON_OVER = "Season over"
UNREAD = "Couldn't be read right now"
PRIVATE = "War log private"
RECORD_WORDS = (("win", "won"), ("lose", "lost"), ("tie", "tied"))


def cwl_status_text(
    group: Any, rounds: Sequence[Mapping[str, Any]], season_now: str | None = None
) -> CwlStatus:
    """One clan on /summary cwl-status. ``group``: the clan's league group, None when it has none,
    "private" or "error" when it couldn't be read. ``rounds``: its stored rounds this season (the round
    on battle day, its end, the results so far, and which rounds those are when some aren't stored);
    with any of them, a clan that couldn't be read is still known to be in CWL."""
    unread = {"private": PRIVATE, "error": UNREAD}[group] if isinstance(group, str) else ""
    if unread and not rounds:
        return CwlStatus(None, unread)
    now = datetime.now(UTC)
    state = getattr(group, "state", None)
    state = str(getattr(state, "value", state) or "")
    ended = [r for r in rounds if r.get("state") == "warEnded"]
    if unread:
        state = "ended" if war_repo.cwl_is_over(rounds, now) else ""
    elif state not in ("preparation", "inWar", "ended"):  # no group, groupNotFound, notInWar
        if not ended:
            return CwlStatus(False, "No group yet" if utcnow() < cwl_search().end else "Not in CWL")
        state = "ended"  # it played this season: the game just doesn't give its group any more
    group_season = cwl_season_key(getattr(group, "season", None))
    if group_season and group_season < (season_now or cwl_season_id()):
        # The API keeps an old group until a new search, for which there are only a few days.
        if utcnow() < cwl_search().end:
            return CwlStatus(False, now="Hasn't started this month's CWL yet")
        return CwlStatus(False, "Not in CWL")
    noted = max((r.get("cwl_round_count") or 0 for r in rounds), default=0)
    total = getattr(group, "number_of_rounds", None) or noted or 7
    announced = sum(1 for r in getattr(group, "rounds", None) or [] if any(t and t != "#0" for t in r))
    if unread:  # as many as the bot has seen
        announced = max(r.get("cwl_round") or 0 for r in rounds)
    counts = {word: sum(r.get("result") == result for r in ended) for result, word in RECORD_WORDS}
    record = ", ".join(f"{n}\u00a0{word}" for word, n in counts.items() if n)
    on = [r for r in rounds if r.get("state") == "inWar" and not _over(r.get("end_time"), now)]
    battle = max(on, key=lambda r: r.get("cwl_round") or 0, default=None)
    if battle is not None:
        n = battle.get("cwl_round") or 0
        live = f"Round {n} ends {ts(battle.get('end_time'))}"
        if announced > n:
            live += SEP + f"round {announced} in prep".replace(" ", "\u00a0")
    elif state == "ended":
        live = SEASON_OVER
    elif unread:
        live = ""
    elif state == "preparation" and announced <= 1:
        live = "Round 1 in preparation"
    else:  # no stored round on battle day (the bot hasn't caught up): how far the group is
        live = f"{announced} of {total} rounds announced"
    over = state == "ended" and battle is None  # the game may not give the group while a round is on
    recorded = recorded_rounds_text(rounds, over=over, total=total)
    return CwlStatus(True, record, live, unread if unread and not over else recorded)


def _over(end: str | None, now: datetime) -> bool:
    """A stored round still marked on whose end has passed (the collector hasn't caught up)."""
    try:
        when = datetime.fromisoformat(end) if end else None
    except ValueError:
        return False
    return when is not None and (when if when.tzinfo else when.replace(tzinfo=UTC)) <= now


def of_all_clans(status: str, clans: int) -> str:
    """What /summary cwl-status says on top of a ``status`` that so many ``clans`` share."""
    if status == UNREAD:
        return f"The clan{'' if clans == 1 else 's'} couldn't be read right now."
    if status == PRIVATE:
        return "The war log is private." if clans == 1 else "The war logs are private."
    return status


def cwl_status_body(clans: Sequence[tuple[str, str, CwlStatus]], *, told: bool = False) -> str:
    """/summary cwl-status: how many clans are in CWL (of those it can be told of), then the clans grouped
    by war league (best first, Unranked last; the league's icon on its heading), each marked in CWL (✅),
    not (❌) or unknown (⚠️) with its record, and on the line below what it's doing. What goes for every
    clan, that the season is over or what the bot doesn't know, is said once, on top. ``clans``: (name,
    league, status). ``told``: the page's notice already says that the game doesn't answer."""
    playing = [c for *_, c in clans if c.playing]
    known = sum(c.playing is not None for *_, c in clans)
    count = f"**{len(playing)}** of {known} clan{'' if known == 1 else 's'}"
    said = {UNREAD} if told else set()  # what stands above the clans: none of them repeats it
    if not known:
        why = PRIVATE if all(c.about == PRIVATE for *_, c in clans) else UNREAD
        head = of_all_clans(why, len(clans))
        said.add(why)
    elif playing and all(c.now == SEASON_OVER for c in playing):
        head = f"{SEASON_OVER}{SEP}{count} played"
        said.add(SEASON_OVER)
    else:
        head = f"{count} in CWL this season"
    if 0 < known < len(clans):
        head += SEP + f"**{len(clans) - known}** couldn't be read".replace(" ", "\u00a0")
    head = f"{ICONS['cwl' if known else 'warning']} {head}"
    notes = {c.note for *_, c in clans}
    if len(clans) > 1 and len(notes) == 1 and not notes & {"", *said}:
        head += f"\n-# {of_all_clans(*notes, len(clans))}"
        said |= notes
    marks = {True: ICONS["done"], False: ICONS["not_done"], None: ICONS["warning"]}
    by_name = sorted(
        ((name, league or "Unranked", c) for name, league, c in clans), key=lambda c: c[0].casefold()
    )
    ordered = sorted(by_name, key=lambda c: (league_order(c[1]), c[1]), reverse=True)

    def lines(name: str, c: CwlStatus) -> str:
        about, now, note = ("" if text in said else text for text in (c.about, c.now, c.note))
        first = SEP.join(x for x in (f"{marks[c.playing]} **{escape(name)}**", about) if x)
        return "\n".join(x for x in (first, now, f"-# {note}" if note else "") if x)

    def text(shown: int) -> str:
        blocks = [head]
        for league, group in groupby(ordered[:shown], key=lambda c: c[1]):
            heading = with_icon(EMOJIS.war_league(league), f"**{escape_markdown(league)}**")
            blocks.append("\n".join([heading, *(lines(name, c) for name, _, c in group)]))
        if names := [escape(name) for name, *_ in ordered[shown:]]:
            blocks.append(f"Not shown: **{fit_names(names, NAMES_LIMIT)}**. Pick them under `clans`.")
        return "\n\n".join(blocks)

    return as_many_as_fit(len(ordered), text)


async def season_since_lines(
    db: Database, tags: Sequence[str], names: Mapping[str, str], w: Window, *, donations: bool
) -> list[str]:
    """Small print for a season's numbers: since when they're counted, for clans that were only added during
    it. If there are ``donations`` among them, those cover all of it: the game counts them itself."""
    since = {t: await counted_since(db, t, w.start) for t in tags}
    lines = since_lines(w, since, names)
    if donations and any(at and w.start < at < w.end for at in since.values()):
        lines.append("-# Donations cover the whole season.")
    return lines


def best_field(title: str, rows: Sequence[Mapping[str, Any]], when: str = "") -> tuple[str, str]:
    """/summary best, one category: its icon and name (and ``when`` its numbers are from, if not the
    season), then the top players with their values right-aligned in chips so the column lines up. They're
    as wide as the longest one: a computer shows three lists beside each other, with little room for names."""
    values, same = [f"{r['value']:,}" for r in rows], same_names(rows)
    lines = [
        f"{chip(value, chip_width(values))} {listed({**r, 'name': clip(r['name'] or '', 18)}, same)}"
        + f"\\{LEFT_MARK}" * bool(r.get("gone"))
        for value, r in zip(values, rows, strict=True)
    ]
    heading = f"{title} ({when})" if when else title
    return with_icon(sym(BEST_ICONS.get(title, "")), heading), "\n".join(lines) or MISSING


def missed_by_clan(rows: Sequence) -> dict[str, dict[str, int]]:
    """{clan_tag: {"attacks": n, "players": n, "wars": n}} from stats.missed_attacks rows."""
    out: dict[str, dict] = defaultdict(lambda: {"attacks": 0, "players": set(), "wars": set()})
    for r in rows:
        d = out[r["clan_tag"]]
        d["attacks"] += r["missed"]
        d["players"].add(r["player_tag"])
        d["wars"].add(r["war_id"])
    return {
        k: {"attacks": v["attacks"], "players": len(v["players"]), "wars": len(v["wars"])}
        for k, v in out.items()
    }


def missed_by_player(rows: Sequence) -> list[dict[str, Any]]:
    """Who missed how many attacks in how many wars, sorted worst first."""
    acc: dict[str, dict[str, Any]] = {}
    for r in rows:
        who = {"player_tag": r["player_tag"], "name": r["name"], "missed": 0, "wars": 0}
        who = acc.setdefault(r["player_tag"], who)
        who["missed"] += r["missed"]
        who["wars"] += 1
    return sorted(acc.values(), key=lambda p: (-p["missed"], p["name"]))


def win_rate(wins: int, total: int) -> str:
    return f"{wins * 100 / total:.0f}%" if total else "—"


PAGES = {  # /summary page -> its builder on the cog
    "donations": "_page_donations",
    "trophies": "_page_trophies",
    "wars": "_page_wars",
    "war-results": "_page_war_results",
    "missed-wars": "_page_missed_wars",
    "cwl-status": "_page_cwl_status",
    "clan-games": "_page_clan_games",
    "capital": "_page_capital",
    "activity": "_page_activity",
    "best": "_page_best",
}
PAGE_CODES = {
    page: code
    for page, code in zip(
        PAGES, ("don", "tro", "war", "res", "mis", "cwl", "cg", "cap", "act", "best"), strict=True
    )
}
PAGE_TITLES = {  # of a page and its option in the menu; the game's icon, and one until it's uploaded
    "donations": ("Donations", "ui_donate_troops", "🎁"),
    "trophies": ("Trophies", "res_trophy", "🏆"),
    "wars": ("Current wars", "ui_sword", "⚔️"),
    "war-results": ("War results", "ui_sword", "⚔️"),
    "missed-wars": ("Missed attacks", "ui_arrow_down", "🔻"),
    "cwl-status": ("CWL status", "ui_cwl_star", "⭐"),
    "clan-games": ("Clan Games", "ui_clan_games", "🎯"),
    "capital": ("Capital raids", "res_capital_gold", "🏰"),
    "activity": ("Activity", "ui_stopwatch", "⏱️"),
    "best": ("Best performers", "res_trophy", "🏆"),
}
SEASON_CODES = {"current": "c", "previous": "p"}
TYPE_CODES = {"random": "r", "cwl": "c", "friendly": "f", "all": "a"}
SEASON_PAGES = ("donations", "war-results", "missed-wars", "activity", "best")  # the pages that take a season
WAR_PAGES = ("war-results", "missed-wars")  # the pages that take a war type (regular wars by default)
TYPE_HELP = "Which wars to count (default: regular wars)"
_TAG_CHARS = "0289PYLQGRJCUV"
# sm:cwl:-:* (every clan in the server), sm:don:p:2PP.9QQ (two clans, the previous season)
SUMMARY_TEMPLATE = (
    rf"sm:(?P<page>{'|'.join(PAGE_CODES.values())}):(?P<season>[cp-]):(?P<clans>\*|[{_TAG_CHARS}.]{{1,92}})"
    rf"(?::(?P<kind>[{''.join(TYPE_CODES.values())}]))?"
)
MENU_TEMPLATE = SUMMARY_TEMPLATE.replace("sm:", "sp:", 1)  # the same for the menu under the page


def page_title(page: str, when: str = "") -> str:
    """A page's icon and name, and ``when`` its numbers are from if no season in the footer says it."""
    title, icon, fallback = PAGE_TITLES[page]
    return f"{sym(icon, fallback)} {title}" + (f"{SEP}{when}" if when else "")


def type_footer(war_type: str, footer: str) -> str:
    """``Regular wars · Season …``: a war page's footer says which wars it counts."""
    return f"{TYPE_NAMES.get(war_type, TYPE_NAMES['random'])} · {footer}"


def _window(season: str | None) -> Window:
    return previous_game_season() if season == "previous" else game_season()


def games_window(choice: str | None, now: datetime | None = None) -> Window:
    """The latest Clan Games that have started (``current``), or the ones before (``previous``)."""
    latest = latest_clan_games(now)
    return latest_clan_games(latest.start - timedelta(seconds=1)) if choice == "previous" else latest


def summary_id(
    page: str, season: str | None, clans: Sequence[str] | None, war_type: str | None = None
) -> str | None:
    """The 🔄 custom_id for a /summary page, or None when the clans don't fit in one (100 chars).
    The war pages add their war type; an id without one (older messages) means regular wars."""
    picked = "*" if not clans else ".".join(t.lstrip("#").upper() for t in clans)
    custom_id = f"sm:{PAGE_CODES[page]}:{SEASON_CODES.get(season or '', '-')}:{picked}"
    if page in WAR_PAGES and war_type in TYPE_CODES:
        custom_id += f":{TYPE_CODES[war_type]}"
    fits = len(custom_id) <= 100 and re.fullmatch(SUMMARY_TEMPLATE, custom_id)
    return custom_id if fits else None


def _from_id(match: re.Match[str]) -> tuple[str, str | None, list[str] | None, str | None]:
    """What the id of a button or menu tells of its page: which one, its season, clans and war type."""
    page = next(p for p, code in PAGE_CODES.items() if code == match["page"])
    season = next((s for s, code in SEASON_CODES.items() if code == match["season"]), None)
    clans = None if match["clans"] == "*" else [f"#{t}" for t in match["clans"].split(".") if t]
    return page, season, clans, next((t for t, code in TYPE_CODES.items() if code == match["kind"]), None)


class SummaryRefreshButton(discord.ui.DynamicItem[discord.ui.Button], template=SUMMARY_TEMPLATE):
    """🔄 under a /summary page: the same page, clans and season, read again."""

    def __init__(
        self, page: str, season: str | None, clans: Sequence[str] | None, war_type: str | None = None
    ) -> None:
        custom_id = summary_id(page, season, clans, war_type)
        if custom_id is None:
            raise ValueError("too many clans for a refresh button")
        super().__init__(refresh_button(custom_id))
        self.page, self.season, self.clans = page, season, list(clans) if clans else None
        self.war_type = war_type if page in WAR_PAGES else None

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(*_from_id(match))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Summary")
        await answer_click(
            interaction,
            lambda: cog.render_page(interaction, self.page, self.season, self.clans, self.war_type),
        )


class SummaryPageMenu(discord.ui.DynamicItem[discord.ui.Select], template=MENU_TEMPLATE):
    """The menu under a /summary page: another page for the same clans, and for the same season and war
    type where both pages have them."""

    def __init__(
        self, page: str, season: str | None, clans: Sequence[str] | None, war_type: str | None = None
    ) -> None:
        custom_id = summary_id(page, season, clans, war_type)
        if custom_id is None:
            raise ValueError("too many clans for a menu")
        options = [
            discord.SelectOption(
                label=title, value=name, emoji=_stat_emoji(icon, fallback), default=name == page
            )
            for name, (title, icon, fallback) in PAGE_TITLES.items()
        ]
        super().__init__(discord.ui.Select(custom_id=custom_id.replace("sm:", "sp:", 1), options=options))
        self.page, self.season, self.clans, self.war_type = page, season, clans, war_type

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(*_from_id(match))

    async def callback(self, interaction: discord.Interaction) -> None:
        page = _picked(self.item, interaction)
        if page not in PAGES:
            await interaction.response.defer()
            return
        # "Previous" is last season only where both pages have one: elsewhere it's a Raid Weekend or
        # Clan Games, or nothing at all.
        seasons = page in SEASON_PAGES and self.page in SEASON_PAGES
        season = self.season if seasons or page == self.page else None
        cog = interaction.client.get_cog("Summary")
        await answer_click(
            interaction, lambda: cog.render_page(interaction, page, season, self.clans, self.war_type)
        )


class Summary(BaseCog):
    """Family-wide summaries, each with 🔄 (the same clans and season, read again) and a menu that leads to
    the others."""

    summary = app_commands.Group(
        name="summary", description="Summaries across all of this server's clans", guild_only=True
    )

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(SummaryRefreshButton, SummaryPageMenu)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(SummaryRefreshButton, SummaryPageMenu)

    async def _embed(
        self, guild_id: int | None, title: str, body: str, footer: str | None = None, small: str = ""
    ) -> discord.Embed:
        """``small``: the page's :func:`small_print`. Of a page that's too long, the end of the ``body``
        is left out."""
        text = fit_body(body, DESCRIPTION_LIMIT - len(small)) + small
        e = await make_embed(self.bot, guild_id, title=title, description=text)
        if footer:
            e.set_footer(text=footer)
        return e

    async def render_page(
        self,
        interaction: discord.Interaction,
        page: str,
        season: str | None = None,
        clans: Sequence[str] | None = None,
        war_type: str | None = None,
    ) -> tuple[discord.Embed, discord.ui.View]:
        """One /summary page for ``clans`` (None: every clan in the server, as it is when read), with 🔄
        and the menu when their ids fit. ``season`` "current"/"previous" is the season, on the raids page
        the Raid Weekend and on the Clan Games page the games; ``war_type`` is for the two war pages (None:
        regular wars)."""
        tags = list(clans) if clans else await resolve_clans(interaction, None)
        # A clan may have been taken off the server since the message was posted.
        stored = {t: shown_name(name, t) for t, name in (await stats.clan_names(self.db, tags)).items()}
        names = stored | clan_names(await self.db.get_guild_clan_rows(interaction.guild_id))
        build = getattr(self, PAGES[page])
        if page in WAR_PAGES:
            e = await build(interaction.guild_id, tags, names, season, war_type or "random")
        else:
            e = await build(interaction.guild_id, tags, names, season)
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        view = discord.ui.View(timeout=None)
        if summary_id(page, season, clans, war_type) is not None:
            view.add_item(SummaryRefreshButton(page, season, clans, war_type))
            view.add_item(SummaryPageMenu(page, season, clans, war_type))
        return e, view

    async def _show(
        self,
        interaction: discord.Interaction,
        page: str,
        season: app_commands.Choice[str] | None,
        clans: str | None,
        war_type: app_commands.Choice[str] | None = None,
    ) -> None:
        tags = await resolve_clans(interaction, clans)  # says so before deferring when one is unknown
        await interaction.response.defer()
        e, view = await self.render_page(
            interaction,
            page,
            season.value if season else None,
            tags if clans else None,
            war_type.value if war_type else None,
        )
        await interaction.followup.send(embed=e, view=view)

    @summary.command(name="donations", description="Season donations per clan and top donors")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        season=SEASON_OPTION,
        clans=CLANS_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def donations(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        await self._show(interaction, "donations", season, clans)

    @summary.command(name="trophies", description="Trophy totals per clan and top players")
    @app_commands.describe(clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def trophies(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        await self._show(interaction, "trophies", None, clans)

    @summary.command(name="wars", description="Current war status for every clan")
    @app_commands.describe(clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def wars(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        await self._show(interaction, "wars", None, clans)

    @summary.command(name="war-results", description="Season war wins/losses per clan")
    @app_commands.choices(season=SEASON_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.describe(
        season=SEASON_OPTION,
        clans=CLANS_OPTION,
        war_type=TYPE_HELP,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def war_results(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
        war_type: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._show(interaction, "war-results", season, clans, war_type)

    @summary.command(name="missed-wars", description="Missed war attacks this season, per clan and player")
    @app_commands.choices(season=SEASON_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.describe(
        season=SEASON_OPTION,
        clans=CLANS_OPTION,
        war_type=TYPE_HELP,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def missed_wars(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
        war_type: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._show(interaction, "missed-wars", season, clans, war_type)

    @summary.command(name="cwl-status", description="CWL league and current status for every clan")
    @app_commands.describe(clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cwl_status(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        await self._show(interaction, "cwl-status", None, clans)

    @summary.command(name="clan-games", description="Clan Games points per clan and top scorers")
    @app_commands.choices(games=GAMES_CHOICES)
    @app_commands.describe(games=GAMES_OPTION, clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def clan_games_summary(
        self,
        interaction: discord.Interaction,
        games: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        await self._show(interaction, "clan-games", games, clans)

    @summary.command(name="capital", description="Raid Weekend results per clan")
    @app_commands.choices(weekend=WEEKEND_CHOICES)
    @app_commands.describe(weekend="Which Raid Weekend (default: the latest)", clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def capital(
        self,
        interaction: discord.Interaction,
        weekend: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        await self._show(interaction, "capital", weekend, clans)

    @summary.command(name="activity", description="Most active players this season")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        season=SEASON_OPTION,
        clans=CLANS_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def activity(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        await self._show(interaction, "activity", season, clans)

    @summary.command(name="best", description="Top performers this season across categories")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        season=SEASON_OPTION,
        clans=CLANS_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def best(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        await self._show(interaction, "best", season, clans)

    # ------------------------------------------------------------------ pages

    async def _page_donations(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        w = _window(season)
        per_clan = await stats.season_totals_by_clan(self.db, tags, w.id)
        top = await stats.top_season_players(self.db, tags, w.id, "donations", 15)
        top = await stats.with_gone(self.db, tags, top)
        title = page_title("donations")
        if not top:
            return await self._embed(
                guild_id, title, f"No donations recorded {season_reach(w)}.", season_footer(w)
            )
        body = clan_table(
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
        body += section("Top donors") + player_table(
            [(i + 1, f"{r['value']:,}", r["name"]) for i, r in enumerate(top)],
            ["#", "DONATED"],
            name_marks(top),
        )
        if len(per_clan) > 1:  # of one clan the table says it
            donated, received = (sum(r[k] or 0 for r in per_clan) for k in ("donations", "received"))
            body = f"{donation_totals(donated, received)}\n{body}"
        return await self._embed(guild_id, title, body, season_footer(w), small_print(who_left(top, tags)))

    async def _page_trophies(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        per_clan = await stats.clan_trophy_summary(self.db, tags)
        top = await stats.top_trophy_players(self.db, tags, 15)
        title = page_title("trophies")
        if not top:
            return await self._embed(guild_id, title, "No members recorded yet.")
        body = clan_table(
            [
                (
                    r["members"],
                    f"{r['total'] or 0:,}",
                    f"{r['average'] or 0:,.0f}",
                    names.get(r["clan_tag"], r["clan_tag"]),
                )
                for r in per_clan
            ],
            ["MEM", "TOTAL", "AVG"],
        )
        body += section("Top players") + trophy_table(top, TABLE_LIMIT)
        return await self._embed(guild_id, title, body)

    async def _page_wars(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        rows = {r["clan_tag"]: dict(r) for r in await stats.current_wars(self.db, tags)}
        private = await war_repo.private_war_logs(self.db, tags)
        body = wars_body([(names.get(t, t), rows.get(t), t in private) for t in tags])
        return await self._embed(guild_id, page_title("wars"), body)

    async def _page_war_results(
        self,
        guild_id: int | None,
        tags: Sequence[str],
        names: Mapping[str, str],
        season: str | None,
        war_type: str = "random",
    ) -> discord.Embed:
        w = _window(season)
        rows = await stats.war_results(self.db, tags, w.start, w.end, war_type=war_type)
        counts = [
            (
                r["wins"],
                r["losses"],
                r["ties"],
                win_rate(r["wins"], r["total"]),
                names.get(r["clan_tag"], r["clan_tag"]),
            )
            for r in rows
        ]
        if any(r["total"] for r in rows):
            body = clan_table(counts, ["W", "L", "T", "WIN%"])
        else:
            body = no_results_text(w, war_type)
        since = await since_text(self.db, tags, names, w, war_type)
        footer = type_footer(war_type, season_footer(w))
        return await self._embed(guild_id, page_title("war-results"), body, footer, small_print(since))

    async def _page_missed_wars(
        self,
        guild_id: int | None,
        tags: Sequence[str],
        names: Mapping[str, str],
        season: str | None,
        war_type: str = "random",
    ) -> discord.Embed:
        w = _window(season)
        rows = await stats.missed_attacks(self.db, tags, w.start, w.end, war_type=war_type)
        ended, seen = await stats.finished_wars(self.db, tags, w.start, w.end, war_type=war_type)
        title, footer = page_title("missed-wars"), type_footer(war_type, season_footer(w))
        since = await since_text(self.db, tags, names, w, war_type)
        if not rows:
            body = nobody_missed_text(w, war_type, ended, seen)
            return await self._embed(guild_id, title, body, footer, small_print(since))
        per_clan = missed_by_clan(rows)
        body = clan_table(
            [
                (d["attacks"], d["players"], d["wars"], names.get(t, t))
                for t, d in sorted(per_clan.items(), key=lambda kv: -kv[1]["attacks"])
            ],
            ["MISSED", "PLR", "WARS"],
        )
        body += section("Players")
        players = await stats.with_gone(self.db, tags, missed_by_player(rows))
        left = who_left(players, tags)
        left_out = f"\n{wars_left_out_line(ended - seen)}" if ended > seen else ""
        table = player_table(
            [(p["missed"], p["wars"], p["name"]) for p in players],
            ["MISSED", "WARS"],
            name_marks(players),
            min(TABLE_LIMIT, DESCRIPTION_LIMIT - len(body + left_out + small_print(left, since))),
        )
        body += table + left_out
        # A table that's cut may not get as far as whoever left.
        small = small_print(left if LEFT_MARK in table else "", since)
        footer = f"WARS = wars with a missed attack{SEP}{footer}"
        return await self._embed(guild_id, title, body, footer, small)

    async def _page_cwl_status(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        gate = asyncio.Semaphore(5)

        async def read(tag: str) -> Any:
            async with gate:
                try:
                    return await league_group(self.bot, tag)
                except coc.ClashOfClansException as e:  # one clan's error never hides the rest
                    if isinstance(e, coc.PrivateWarLog) and not key_refused(e, self.bot):
                        return "private"
                    log.warning("CWL status: couldn't read %s's league group: %s", tag, e)
                    return "error"

        groups = await asyncio.gather(*(read(t) for t in tags))
        # The rounds of each clan's own season: around the 1st some have spun and others still have last
        # month's group. This month's when the game gives none.
        by_season: dict[str, list[str]] = defaultdict(list)
        for tag, g in zip(tags, groups, strict=True):
            by_season[cwl_season_key(getattr(g, "season", None)) or cwl_season_id()].append(tag)
        stored: dict[str, list[dict]] = {}
        for key, clan_tags in by_season.items():
            stored.update(await war_repo.cwl_season_rounds(self.db, clan_tags, key))
        clans = []
        for tag, g in zip(tags, groups, strict=True):
            row = await self.db.get_clan_row(tag)
            league = (row["war_league"] if row else None) or "Unranked"
            if tag in by_season[cwl_season_id()]:  # it may have moved up or down since
                league = await war_repo.season_league(self.db, tag, cwl_season_id()) or league
            clans.append((names.get(tag, tag), league, cwl_status_text(g, stored.get(tag, []))))
        title = page_title("cwl-status", cwl_season_label(cwl_season_id()))
        told = maintenance_notice(self.bot) is not None  # make_embed puts it on the page
        return await self._embed(guild_id, title, cwl_status_body(clans, told=told))

    async def _page_clan_games(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        games = games_window(season)
        since = await games_since(self.db, tags, games)
        known = await stats.clan_games_players(self.db, tags, games.id)
        players = games_counted(known, games, since)
        top = await stats.with_gone(self.db, tags, players[:15])
        body = no_games_result(games, len(known), games.end <= utcnow())
        if players:
            played = f"{bold_count(len(players), 'player')} took part"  # of one clan the table says the rest
            body = f"{games_players_line(players) if len(set(tags)) > 1 else played}\n"
            body += clan_table(games_clan_rows(players, names, games, since), GAMES_CLAN_HEADERS)
            body += section("Top scorers") + player_table(
                [(i + 1, f"{r['points']:,}", r["name"]) for i, r in enumerate(top)],
                ["#", "POINTS"],
                name_marks(top),
            )
        body += "\n" + "\n".join(games_dates_lines(games))
        since_lines = games_since_text(since, names, games)
        cap = games_cap_line(games_cap()) if players else ""
        small = small_print(who_left(top, tags), since_lines, cap)
        return await self._embed(
            guild_id, page_title("clan-games", cwl_season_label(games.id)), body, small=small
        )

    async def _page_capital(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        before = season == "previous"
        rows = await stats.latest_raids(self.db, tags, before)
        data = [
            (
                f"{r['total_loot'] or 0:,}",
                r["member_attacks"] or 0,
                r["participants"],
                names.get(r["clan_tag"], r["clan_tag"]),
            )
            for r in rows
        ]
        when, head, small = "", "", []
        if rows:  # the same weekend for every clan, who hasn't raided in it (yet) at the end
            start, end = (datetime.fromisoformat(rows[0][k]) for k in ("start_time", "end_time"))
            when, on = day_range(start, end), end > datetime.now(UTC)
            raided = {r["clan_tag"] for r in rows}
            absent = [t for t in tags if t not in raided]
            # Of a new clan the bot only reads the latest raids, so it can't tell about those before.
            added = {t: await counted_since(self.db, t, start) for t in absent if before}
            late = {t: at for t, at in added.items() if at and at >= end}
            idle = [t for t in absent if t not in late]
            data += [("0", MISSING, MISSING, names.get(t, t)) for t in idle]
            data += [(MISSING, MISSING, MISSING, names.get(t, t)) for t in late]
            if idle:
                small.append(f"{MISSING} = not in this Raid Weekend{' yet' * on}")
            by_tag = {t: late.get(t) for t in tags}
            small += since_lines(Window("", start, end), by_tag, names, span="this Raid Weekend")
            if on:
                head = f"{ICONS['time']} Ends {ts(end)}\n"
            attacks = bold_count(sum(r["member_attacks"] or 0 for r in rows), "attack")
            districts = bold_count(sum(r["districts_destroyed"] or 0 for r in rows), "district")
            totals = [districts]
            if len(set(tags)) > 1:  # of one clan the table says the rest
                loot = sum(r["total_loot"] or 0 for r in rows)
                head += f"{ICONS['capital']} **{loot:,}** Capital Gold looted\n"
                totals = [attacks, districts]
            head += f"{ICONS['war']} {SEP.join(totals)} destroyed\n"
        none = "No earlier Raid Weekend recorded." if before else "No Raid Weekend recorded yet."
        body = head + clan_table(data, ["LOOT", "ATK", "PLR"], empty=none)
        return await self._embed(guild_id, page_title("capital", when), body, small=small_print(*small))

    async def _page_activity(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        w = _window(season)
        per_clan = await stats.season_totals_by_clan(self.db, tags, w.id)
        top = await stats.top_season_players(self.db, tags, w.id, "activity", 20)
        top = await stats.with_gone(self.db, tags, top)
        title, footer = page_title("activity"), season_footer(w)
        small = small_print(who_left(top, tags), await since_text(self.db, tags, names, w))
        if not top:
            return await self._embed(
                guild_id, title, f"No activity recorded {season_reach(w)}.", footer, small
            )
        body = clan_table(
            [
                (f"{r['activity'] or 0:,}", names.get(r["clan_tag"], r["clan_tag"]))
                for r in sorted(per_clan, key=lambda r: -(r["activity"] or 0))
            ],
            ["ACTIVITY"],
        )
        body += section("Most active") + player_table(
            [(i + 1, f"{r['value']:,}", r["name"]) for i, r in enumerate(top)],
            ["#", "ACTIVITY"],
            name_marks(top),
        )
        return await self._embed(guild_id, title, body, f"Activity: {ACTIVITY} · {footer}", small)

    async def _page_best(
        self, guild_id: int | None, tags: Sequence[str], names: Mapping[str, str], season: str | None
    ) -> discord.Embed:
        w = _window(season)
        e = await make_embed(self.bot, guild_id, title=page_title("best"))
        e.set_footer(text=season_footer(w))
        if len(tags) == 1 and (row := await self.db.get_clan_row(tags[0])):  # after the footer
            set_clan(e, row["name"], tags[0], row["badge_url"])
        # Clan Games go by calendar months, so a season can end between two: name the month.
        games = latest_clan_games(w.end if season == "previous" else None)
        tracked = [
            t for t, at in (await games_since(self.db, tags, games)).items() if not games_unseen(games, at)
        ]
        scores = await stats.clan_games_players(self.db, tracked, games.id, 5)
        lists = {
            "Donations": await stats.top_season_players(self.db, tags, w.id, "donations", 5),
            "War stars": await stats.war_star_leaders(self.db, tags, w.start, w.end, 5),
            "Gold contributed": await stats.top_season_players(self.db, tags, w.id, "capital_gold", 5),
            "Attack wins": await stats.top_attackers(self.db, tags, w.id, 5),
            "Activity": await stats.top_season_players(self.db, tags, w.id, "activity", 5),
            "Clan Games": [{**dict(r), "value": r["points"]} for r in scores],
        }
        everybody: list[dict[str, Any]] = []
        for title, rows in lists.items():
            if rows:
                players = await stats.with_gone(self.db, tags, rows)
                when = f"{games.start:%b}" if title == "Clan Games" else ""
                name, value = best_field(title, players, when)
                e.add_field(name=name, value=value)
                everybody += players
        since: list[str] = []
        # The game counts a season's donations itself: there may be nothing else on the page.
        if any(rows for title, rows in lists.items() if title != "Donations") or season == "previous":
            since = await season_since_lines(self.db, tags, names, w, donations=bool(everybody))
        small = small_print(who_left(everybody, tags), *since)
        picked = picked_line(tags, names)
        if everybody:
            e.description = picked.strip() or None
            parts = chunk_lines(small.strip().splitlines(), FIELD_LIMIT) if small else []
            add_fields(e, [(BLANK, part.strip()) for part in parts])
        else:
            e.description = f"{picked}Nothing recorded {season_reach(w)}.{small}"
        return e


async def setup(bot) -> None:
    await bot.add_cog(Summary(bot))
