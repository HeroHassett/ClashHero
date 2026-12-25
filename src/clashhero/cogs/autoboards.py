"""Scheduled boards: leaderboards and summaries posted to a channel on a schedule, or kept live.

Everything is built from the database (no API calls); a once-a-minute loop posts boards that are
due. See repos/autoboards.py for the schedule maths and storage.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import tasks
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    BaseCog,
    check_can_post,
    closed_channels,
    closed_lines,
    keep_running,
    send_embeds,
)
from clashhero.cogs._live_embeds import games_cap, games_dates_lines, since_lines, trophy_table
from clashhero.cogs._log_embeds import arrow, clan_author, month_label, star_icon
from clashhero.cogs._options import CHANNEL_OPTION, CLANS_OPTION
from clashhero.cogs._war_embeds import (
    CLAN_NAME_WIDTH,
    DEFAULT_TYPE_LABEL,
    TYPE_NAMES,
    fit_body,
    name_room,
    no_results_text,
    rank_table,
)
from clashhero.db.database import Database
from clashhero.repos import autoboards as repo
from clashhero.repos import capital, legends, stats, war
from clashhero.services.outbox import FAILURES, Undelivered, discord_down, not_updated, send_to_channel
from clashhero.utils.checks import manager
from clashhero.utils.fmt import (
    MISSING,
    NO_ROWS,
    clip,
    data_fresh,
    guild_color,
    make_embed,
    shown_name,
    signed,
    ts,
    typed_text,
)
from clashhero.utils.ranked import league_groups
from clashhero.utils.resolve import ResolveError, clans_autocomplete, resolve_clans
from clashhero.utils.seasons import (
    Window,
    game_season,
    latest_clan_games,
    legend_day_id,
    season_label,
    season_reach,
)
from clashhero.utils.style import ICONS, SEP, list_embeds, ok_embed

log = logging.getLogger(__name__)

TOP = 20
CLAN_TABLE_LIMIT = 1500  # characters for the per-clan table, the rest is for the top players
NAME_WIDTH = 16
FOOTER_CLANS = 600  # characters of clan names in a board's footer

BOARD_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in repo.BOARD_TYPES.items()]
SCHEDULE_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in repo.SCHEDULES.items()]
WEEKDAY_CHOICES = [app_commands.Choice(name=name, value=i) for i, name in enumerate(repo.WEEKDAYS)]
BOARD_OPTION = "Board number from /autoboard list"


# ------------------------------------------------------------------ board bodies (DB only)
# Every table puts the name (player or CLAN) in the last column: a name can't be lined up exactly
# in Discord's code font, so nothing may come after it.


def _now() -> datetime:
    return datetime.now(UTC)


def _pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def _season_line(w: Window, wars: str | None = None) -> str:
    """The season dates, then (war boards) which wars the numbers count."""
    return f"Season {ts(w.start, 'D')} → {ts(w.end, 'D')}\n" + (f"{wars}\n" if wars else "")


def _heading(icon: str, text: str) -> str:
    """A section heading above a table, with its game icon (``ICONS`` key or an emoji)."""
    return f"{ICONS.get(icon, icon)} **{text}**\n"


def _day_label(day: str) -> str:
    """'2026-11-30' -> 'Nov 30'."""
    try:
        d = datetime.fromisoformat(day)
    except ValueError:
        return day
    return f"{d:%b} {d.day}"


def _day_heading(day: str) -> str:
    return _heading("legend", f"Legend day {_day_label(day)}")


def _final_heading(icon: str, ref: datetime) -> str:
    return _heading(icon, f"Final standings{SEP}{season_label(game_season(ref))}")


def clan_table(rows: Sequence[Sequence[object]], headers: Sequence[str], empty: str = NO_ROWS) -> str:
    """A per-clan table: the values, then the clan's whole name last; lines fit a phone if that
    allows. ``empty`` without rows."""
    headers = [*headers, "CLAN"]
    room = name_room(rows, headers, NAME_WIDTH, CLAN_NAME_WIDTH)
    return rank_table(rows, headers, limit=CLAN_TABLE_LIMIT, name_width=room, empty=empty)


def player_table(rows: Sequence[Sequence[object]], headers: Sequence[str], groups: Sequence[str] = ()) -> str:
    """A top-players table, the player's name last (``groups`` as in ``rank_table``)."""
    headers = [*headers, "NAME"]
    return rank_table(rows, headers, limit=CLAN_TABLE_LIMIT, name_width=NAME_WIDTH, groups=groups)


async def _donations(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    w = game_season(ref)
    body = _season_line(w)
    top = await stats.top_season_players(db, tags, w.id, "donations", TOP)
    if not top:
        return body + f"No donations recorded {season_reach(w, ref)}."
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
    return (
        body
        + _heading("troops", "Top donors")
        + player_table([(i, f"{r['value']:,}", r["name"]) for i, r in enumerate(top, 1)], ["#", "DON"])
    )


async def _trophies(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    """The trophies now, or for a day that's over the ones it ended with."""
    day = legend_day_id(ref)
    if day == legend_day_id():
        return await _trophy_tables(db, tags)
    return await _trophy_tables(db, tags, day, _day_heading(day))


async def _final_trophies(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    return await _trophy_tables(db, tags, legend_day_id(ref), _final_heading("trophy", ref))


async def _trophy_tables(db: Database, tags: Sequence[str], day: str | None = None, heading: str = "") -> str:
    """The clans' totals (of more than one) and the top players: now, or at the end of ``day``."""
    body = heading
    top = await stats.top_trophy_players(db, tags, TOP, day)
    if not top:
        return body + "No members recorded yet."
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
        body += _heading("trophy", "Top players")
    return body + trophy_table(top, CLAN_TABLE_LIMIT)


async def _legends(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    day = legend_day_id(ref)
    entries = await legends.board_entries(db, await legends.legend_members(db, tags), day)
    head = _day_heading(day)
    if not entries:
        return head + "No ranked players in these clans yet."
    rows = [
        (i, e.trophies, signed(e.stats.offense), signed(e.stats.defense), signed(e.stats.net), e.name)
        for i, e in enumerate(entries[:TOP], 1)
    ]
    leagues = league_groups([e.league for e in entries[:TOP]])
    return head + player_table(rows, ["#", "CUPS", "OFF", "DEF", "NET"], leagues)


async def _final_legends(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    """How the season ended, as /legends clan lists it, without those not recorded to the end. Offense,
    defense and net would only be its last day's."""
    standings = [s for s in await legends.final_standings(db, tags, game_season(ref)) if s.final]
    head = _final_heading("legend", ref)
    if not standings:
        return head + "No finishes in Legend League I recorded."
    rows = [(i, s.final, s.name) for i, s in enumerate(standings[:TOP], 1)]
    return head + "Legend League I only\n" + player_table(rows, ["#", "CUPS"])


async def _war_stats(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    w = game_season(ref)
    board = await war.attack_leaderboard(db, tags, since=w.start, until=w.end, war_type=war.COMPETITIVE)
    attackers = [(t, s) for t, s in board if s.attacks]
    attacks = sum(s.attacks for _, s in board)
    triples = sum(s.triples for _, s in board)
    missed = sum(s.missed for _, s in board)
    body = _season_line(w, DEFAULT_TYPE_LABEL)
    if not attacks and not missed:
        return body + "No war attacks recorded this season."
    unused = f"{arrow('down')} **{missed}** missed" if missed else "none missed"
    if not attacks:
        return body + f"{ICONS['war']} No attacks yet{SEP}{unused}"
    parts = [f"Hit rate **{_pct(triples / attacks)}**", f"**{triples}/{attacks}** triples", unused]
    body += f"{ICONS['war']} {SEP.join(parts)}\n"
    player_names = await war.player_names(db, [t for t, _ in attackers[:TOP]])
    rows = [
        (
            i,
            _pct(s.triple_rate),
            f"{s.triples}/{s.attacks}",
            f"{s.avg_stars:.2f}",
            s.missed,
            player_names.get(t, t),
        )
        for i, (t, s) in enumerate(attackers[:TOP], 1)
    ]
    return body + player_table(rows, ["#", "HIT%", "3★", "AVG★", "MISS"])


def result_icon(result: str | None) -> str:
    """Green ▲ for a win, red ▼ for a loss, ➖ for a tie."""
    return {"win": arrow("up"), "lose": arrow("down"), "tie": "➖"}.get(result or "", "•")


def recent_war_line(r, clan: str) -> str:
    """``▲ **Alpha** vs Rivals · ★ **5**–3 · 90.0%–60.0%`` (and CWL or Friendly when it was); without
    a score when the bot missed the war's end and no war log told how it went."""
    kind = {"cwl": "CWL", "friendly": "Friendly"}.get(r["war_type"])
    opponent = r["opponent_name"]
    vs = f" vs {escape_markdown(shown_name(clip(opponent, 20)))}" if opponent else ""
    score = [
        f"{star_icon()} **{r['clan_stars'] or 0}**–{r['opponent_stars'] or 0}",
        f"{r['clan_destruction'] or 0:.1f}%–{r['opponent_destruction'] or 0:.1f}%",
    ]
    parts = [
        f"{result_icon(r['result'])} **{escape_markdown(shown_name(clan))}**{vs}",
        *(score if r["result"] else ["final score not known"]),
    ]
    return SEP.join([*parts, kind] if kind else parts)


async def _war_results(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    w = game_season(ref)
    rows = await stats.war_results(db, tags, w.start, w.end, war_type="random")
    body = _season_line(w, TYPE_NAMES["random"]) + clan_table(
        [
            (
                r["wins"],
                r["losses"],
                r["ties"],
                f"{r['wins'] * 100 / r['total']:.0f}%" if r["total"] else MISSING,
                r["clan_name"] or r["clan_tag"],
            )
            for r in rows
        ],
        ["W", "L", "T", "WIN%"],
        empty=no_results_text(w, "random", ref),
    )
    ended = [r for r in await stats.wars_rows(db, tags, w.start, w.end) if r["state"] == "warEnded"]
    recent = [
        recent_war_line(r, clip(names.get(r["clan_tag"], r["clan_tag"]), 20)) for r in reversed(ended[-10:])
    ]
    if recent:
        body += "\n" + _heading("war", "Recent wars") + "\n".join(recent)
    return body


async def _clan_games(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    games = latest_clan_games(ref)
    body = "\n".join(games_dates_lines(games, ref)) + "\n"
    top = await stats.clan_games_players(db, tags, games.id, TOP)
    if not top:
        return body + "No Clan Games points yet."
    by_clan = {t: await capital.clan_games_rows(db, t, games.id) for t in tags}
    cap = games_cap()
    per_clan = []
    for t, rows in by_clan.items():
        if rows:
            s = capital.summarize_games(rows, cap)
            goal = sum(1 for r in s.rows if r["goal"])
            per_clan.append((s.total, s.tier, len(rows), goal, names.get(t, t)))
    per_clan.sort(key=lambda x: -x[0])
    tiers = len(capital.GAMES_TIERS)
    body += clan_table(
        [(f"{total:,}", f"{tier}/{tiers}", players, goal, n) for total, tier, players, goal, n in per_clan],
        ["POINTS", "TIER", "PLR", "4K+"],
    )
    return (
        body
        + "\n"
        + _heading("games", "Top scorers")
        + player_table([(i, f"{r['points']:,}", r["name"]) for i, r in enumerate(top, 1)], ["#", "PTS"])
    )


async def _capital(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    w = game_season(ref)
    since = {t: await capital.counted_since(db, t, w.start) for t in tags}
    body = _season_line(w) + "".join(f"{line}\n" for line in since_lines(w, since, names))
    top = await stats.top_season_players(db, tags, w.id, "capital_gold", TOP)
    if not top:
        return body + f"No capital gold contributions recorded {season_reach(w, ref)}."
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
    return (
        body
        + _heading("capital", "Top contributors")
        + player_table([(i, f"{r['value']:,}", r["name"]) for i, r in enumerate(top, 1)], ["#", "GOLD"])
    )


async def _activity(db: Database, tags: Sequence[str], names: dict[str, str], ref: datetime) -> str:
    w = game_season(ref)
    body = _season_line(w)
    top = await stats.top_season_players(db, tags, w.id, "activity", TOP)
    if not top:
        return body + f"No activity recorded {season_reach(w, ref)}."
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
    return (
        body
        + _heading("time", "Most active")
        + player_table([(i, f"{r['value']:,}", r["name"]) for i, r in enumerate(top, 1)], ["#", "SCORE"])
    )


Renderer = Callable[[Database, Sequence[str], dict[str, str], datetime], Awaitable[str]]

RENDERERS: dict[str, Renderer] = {
    "donations": _donations,
    "trophies": _trophies,
    "legends": _legends,
    "war_stats": _war_stats,
    "war_results": _war_results,
    "clan_games": _clan_games,
    "capital": _capital,
    "activity": _activity,
}
# For a season that's over (the other boards show that season's totals either way).
FINAL_RENDERERS: dict[str, Renderer] = {"trophies": _final_trophies, "legends": _final_legends}


async def render_body(
    db: Database,
    board_type: str,
    tags: Sequence[str],
    names: dict[str, str],
    ref: datetime,
    *,
    final: bool = False,
) -> str:
    """The embed description for a board (≤ 4096 chars, never cut inside a table). ``final``: it's
    about the season that ended with ``ref``, not just that day."""
    render = (FINAL_RENDERERS if final else {}).get(board_type) or RENDERERS[board_type]
    return fit_body(await render(db, tags, names, ref))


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


# ------------------------------------------------------------------ cog


async def board_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[int]]:
    cur = current.lower()
    out = []
    for r in await repo.guild_boards(interaction.client.db, interaction.guild_id):
        label = f"#{r['id']} {repo.BOARD_TYPES.get(r['board_type'], r['board_type'])} · "
        label += repo.Schedule.from_row(r).describe()
        if cur in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=r["id"]))
    return out[:25]


class Autoboards(BaseCog):
    autoboard = app_commands.Group(
        name="autoboard", description="Leaderboards posted on a schedule or kept live", guild_only=True
    )

    async def cog_load(self) -> None:
        self.board_loop.start()

    async def cog_unload(self) -> None:
        self.board_loop.cancel()

    # ------------------------------------------------------------------ rendering & delivery

    async def _clan_tags(self, row) -> list[str]:
        """Stored clans still linked to the server, or every server clan if none were given."""
        linked = await self.db.get_guild_clans(row["guild_id"])
        stored = repo.board_clans(row)
        return [t for t in stored if t in linked] if stored else linked

    async def build_embed(self, row, ref: datetime, now: datetime) -> discord.Embed | None:
        tags = await self._clan_tags(row)
        if not tags:
            return None
        clan_rows = {r["clan_tag"]: r for r in await self.db.get_guild_clan_rows(row["guild_id"])}
        names = {t: r["name"] or t for t, r in clan_rows.items()}
        # Posted by hand, a season-end board is about today: the season isn't over.
        final = row["schedule"] == "season_end" and game_season(ref).end <= now
        body = await render_body(self.db, row["board_type"], tags, names, ref, final=final)
        title = repo.BOARD_TYPES.get(row["board_type"], row["board_type"])
        if row["board_type"] == "clan_games":
            title += f" {month_label(latest_clan_games(ref).id)}"
        e = await make_embed(
            self.bot,
            row["guild_id"],
            title=title,
            description=body,
            timestamp=now,
        )
        if len(tags) == 1 and e.author.name is None:  # one clan: its badge beside its name
            badge = clan_rows[tags[0]]["badge_url"] if tags[0] in clan_rows else None
            clan_author(e, names.get(tags[0]), tags[0], badge)
        e.set_footer(
            text=f"{clans_label([names.get(t, t) for t in tags])} · {repo.Schedule.from_row(row).describe()}"
        )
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

    async def deliver(self, row, embed: discord.Embed, slot: datetime) -> str:
        """Post (fixed) or edit-or-repost (live). Returns "ok", "failed", "later" (Discord couldn't
        take it now), or "gone" (the channel no longer exists, so the board was removed)."""
        live = row["schedule"] == "live"
        what = f"board #{row['id']} (server {row['guild_id']})"
        try:
            ch = await self._channel(row["channel_id"])
            if ch is None:
                log.info("Autoboard %s: channel %s is gone; removing board", row["id"], row["channel_id"])
                await repo.delete_board_by_id(self.db, row["id"])
                return "gone"
            if live and row["message_id"]:
                try:
                    await ch.get_partial_message(row["message_id"]).edit(embed=embed)  # type: ignore[attr-defined]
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
        if live:
            await repo.set_message_id(self.db, row["id"], msg.id)
        return "ok"

    async def run_board(self, row, now: datetime) -> str | None:
        """Post a board if it's due, claiming the slot first so it's posted once. Returns the
        delivery status, or None if nothing was due or the board waits for fresh data."""
        schedule = repo.Schedule.from_row(row)
        slot = repo.due_slot(schedule, now, repo.from_iso(row["last_run"]))
        if slot is None:
            return None
        if repo.can_wait(schedule, slot, now) and not data_fresh(self.bot, *board_loops(row["board_type"])):
            return None  # its numbers are from before an outage
        if not await repo.claim_run(self.db, row["id"], row["last_run"], slot):
            return None
        status = "later"
        try:
            embed = await self.build_embed(row, repo.reference_time(schedule, slot, now), now)
            if embed is None:
                log.info("Autoboard %s: no clans to show", row["id"])
                status = "failed"
            else:
                status = await self.deliver(row, embed, slot)
        except Exception:
            status = "failed"  # a board that can't be drawn can't be a minute later either
            raise
        finally:
            if status == "later":  # also when the bot stops now: the board is due again
                await repo.release_run(self.db, row["id"], slot, row["last_run"])
        return status

    @keep_running
    @tasks.loop(minutes=1)
    async def board_loop(self) -> None:
        for row in await repo.all_boards(self.db):
            try:
                await self.run_board(row, _now())  # one that Discord can't take holds up those after it
            except Exception:
                log.exception("Autoboard %s failed", row["id"])

    @board_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ commands

    @autoboard.command(name="create", description="Post a board on a schedule or keep it live (Bot Manager)")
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
    @app_commands.autocomplete(clans=clans_autocomplete)
    @manager("bot")
    async def create(
        self,
        interaction: discord.Interaction,
        board: app_commands.Choice[str],
        schedule: app_commands.Choice[str],
        channel: discord.TextChannel | None = None,
        clans: str | None = None,
        at: str | None = None,
        weekday: app_commands.Choice[int] | None = None,
        interval: app_commands.Range[int, repo.MIN_LIVE_MINUTES, repo.MAX_LIVE_MINUTES] | None = None,
    ) -> None:
        gid = interaction.guild_id
        kind = schedule.value
        hour = minute = None
        if kind in ("daily", "weekly"):
            if not at:
                raise ResolveError("Daily and weekly boards need a `time` (HH:MM, UTC).")
            try:
                hour, minute = repo.parse_hhmm(at)
            except ValueError:
                raise ResolveError(
                    f"`{typed_text(at)}` isn't a time. Use HH:MM in UTC, e.g. `18:00`."
                ) from None
        if kind == "weekly" and weekday is None:
            raise ResolveError("Weekly boards need a `weekday`.")
        sched = repo.Schedule(
            kind,
            hour,
            minute,
            weekday.value if weekday is not None and kind == "weekly" else None,
            (interval or repo.DEFAULT_LIVE_MINUTES) if kind == "live" else None,
            clan_games=board.value == "clan_games",
        )
        if await repo.count_boards(self.db, gid) >= repo.MAX_BOARDS_PER_GUILD:
            raise ResolveError(
                f"This server already has {repo.MAX_BOARDS_PER_GUILD} boards. Delete one first."
            )
        tags = await resolve_clans(interaction, clans)  # validates input; errors if no clans linked
        target = channel or interaction.channel
        if target is None or not isinstance(target, discord.abc.Messageable):
            raise ResolveError("Pick a text channel for the board.")
        mention = f"<#{target.id}>"  # type: ignore[attr-defined]
        check_can_post(interaction, channel)
        await interaction.response.defer(ephemeral=True)
        now = datetime.now(UTC)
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
        note = ""
        if sched.is_live:
            status = await self.run_board(row, now)
            note = "Posted now; " if status == "ok" else "Couldn't post it yet (I'll keep trying); "
            row = await repo.get_board(self.db, gid, board_id)
        nxt = repo.next_post_time(sched, now, repo.from_iso(row["last_run"]) if row else None)
        await interaction.followup.send(
            embed=ok_embed(
                f"Board `#{board_id}` **{board.name}** · {sched.describe()} → {mention}.\n"
                f"{note}{'next' if note else 'Next'} {'update' if sched.is_live else 'post'} {ts(nxt)}."
            ),
            ephemeral=True,
        )

    @autoboard.command(name="list", description="Scheduled and live boards in this server")
    async def list_(self, interaction: discord.Interaction) -> None:
        now = datetime.now(UTC)
        rows = await repo.guild_boards(self.db, interaction.guild_id)
        names = {
            r["clan_tag"]: r["alias"] or r["name"] or r["clan_tag"]
            for r in await self.db.get_guild_clan_rows(interaction.guild_id)
        }
        lines = []
        for r in rows:
            s = repo.Schedule.from_row(r)
            clans = ", ".join(escape_markdown(names.get(t, t)) for t in repo.board_clans(r)) or "all clans"
            nxt = repo.next_post_time(s, now, repo.from_iso(r["last_run"]))
            lines.append(
                f"`#{r['id']}` **{repo.BOARD_TYPES.get(r['board_type'], r['board_type'])}** → "
                f"<#{r['channel_id']}>\n{ICONS['time']} {SEP.join((s.describe(), clans, f'next {ts(nxt)}'))}"
            )
        closed = await closed_channels(self.bot, [r["channel_id"] for r in rows])
        embeds = list_embeds(
            "Boards",
            lines,
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No boards yet. Try `/autoboard create`.",
            notes=closed_lines(closed),
        )
        await send_embeds(interaction, embeds, ephemeral=True)

    @autoboard.command(name="delete", description="Stop and remove a board (Bot Manager)")
    @app_commands.autocomplete(board_id=board_autocomplete)
    @manager("bot")
    @app_commands.describe(board_id=BOARD_OPTION)
    async def delete(self, interaction: discord.Interaction, board_id: int) -> None:
        row = await repo.get_board(self.db, interaction.guild_id, board_id)
        if row is None or not await repo.delete_board(self.db, interaction.guild_id, board_id):
            raise ResolveError(f"No board `#{board_id}` in this server.")
        if row["schedule"] == "live" and row["message_id"]:
            try:  # best effort: remove the live message too
                ch = await self._channel(row["channel_id"])
                if ch is not None:
                    await ch.get_partial_message(row["message_id"]).delete()  # type: ignore[attr-defined]
            except discord.HTTPException:
                pass
        await interaction.response.send_message(
            embed=ok_embed(f"Deleted board `#{board_id}`."), ephemeral=True
        )

    @autoboard.command(
        name="post-now", description="Post (or refresh, if live) a board right now (Bot Manager)"
    )
    @app_commands.autocomplete(board_id=board_autocomplete)
    @manager("bot")
    @app_commands.describe(board_id=BOARD_OPTION)
    async def post_now(self, interaction: discord.Interaction, board_id: int) -> None:
        row = await repo.get_board(self.db, interaction.guild_id, board_id)
        if row is None:
            raise ResolveError(f"No board `#{board_id}` in this server.")
        await interaction.response.defer(ephemeral=True)
        now = datetime.now(UTC)
        if row["schedule"] == "live":
            # Refresh now and restart the interval from here (re-read: the loop may have just
            # posted it and stored a new message id).
            await repo.claim_run(self.db, row["id"], row["last_run"], now)
            row = await repo.get_board(self.db, interaction.guild_id, board_id) or row
        embed = await self.build_embed(row, now, now)
        if embed is None:
            raise ResolveError("None of this board's clans are linked to the server any more.")
        status = await self.deliver(row, embed, now)
        if status == "gone":
            raise ResolveError(f"Board `#{board_id}`'s channel no longer exists, so the board was removed.")
        if status == "later":
            raise ResolveError("Discord couldn't take the post just now. Try again in a minute.")
        if status != "ok":
            raise ResolveError(f"Couldn't post in <#{row['channel_id']}>. Check my permissions there.")
        await interaction.followup.send(
            embed=ok_embed(f"Posted board `#{board_id}` in <#{row['channel_id']}>."), ephemeral=True
        )


async def setup(bot) -> None:
    await bot.add_cog(Autoboards(bot))
