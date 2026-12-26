"""CSV exports of collected data. Manager-only."""

from __future__ import annotations

import io
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog, picked_line
from clashhero.cogs._info_embeds import fit
from clashhero.cogs._live_embeds import games_since, games_since_text, since_text
from clashhero.cogs._log_embeds import month_label
from clashhero.cogs._options import CLANS_OPTION, GAMES_OPTION, SEASON_OPTION
from clashhero.cogs._roster_views import safe_name
from clashhero.cogs._war_embeds import (
    DESCRIPTION_LIMIT,
    LAST_SCORE_SEEN,
    RESULT_WORDS,
    TYPE_NAMES,
    bold_count,
    nobody_missed_text,
    set_clan,
    wars_left_out_line,
    with_notice,
)
from clashhero.cogs.info import SEASON_CHOICES, season_window
from clashhero.cogs.summary import (
    GAMES_CHOICES,
    STATE_LABELS,
    clan_names,
    games_window,
    season_since_lines,
)
from clashhero.constants import ROLE_NAMES
from clashhero.db.database import Database
from clashhero.repos import stats
from clashhero.repos.war import cwl_seasons, end_unseen
from clashhero.services.outbox import on_server
from clashhero.utils.checks import manager
from clashhero.utils.csv_file import csv_name, csv_time, to_csv
from clashhero.utils.fmt import guild_color, maintenance_notice
from clashhero.utils.resolve import clans_autocomplete, resolve_clans
from clashhero.utils.seasons import (
    Window,
    cwl_season_id,
    day_range,
    previous_game_season,
    season_label,
    season_reach,
)
from clashhero.utils.style import SEP, ok_embed

Export = tuple[str, bytes]

RAID_WEEKEND = timedelta(days=3)
SEASON_KINDS = ("season", "wars", "attacks", "missed", "capital")  # exports of a 28-day season

CWL_CHOICES = [
    app_commands.Choice(name="Latest CWL", value="current"),
    app_commands.Choice(name="The CWL before", value="previous"),
]


async def cwl_month(db: Database, tags: Sequence[str], choice: str | None) -> str:
    """The clans' latest recorded CWL with battles (``current``, "YYYY-MM"), or the one before
    (``previous``)."""
    seasons = await cwl_seasons(db, tags) or [cwl_season_id()]
    if choice != "previous":
        return seasons[0]
    if len(seasons) > 1:
        return seasons[1]
    first = datetime.strptime(seasons[0], "%Y-%m").replace(tzinfo=UTC)
    return cwl_season_id(first - timedelta(days=1))


def _word(words: Mapping[str, str]) -> Callable[[str | None], str | None]:
    return lambda value: words.get(value or "", value)


def _yes_no(value: object) -> str | None:
    return None if value is None else "yes" if value else "no"


def _percent(value: float | None) -> str | None:
    return None if value is None else f"{round(value, 2):g}"


# Columns that aren't written as the bot stores them, but as its pages show them.
CELLS: dict[str, Callable[[Any], object]] = {
    "clan_role": _word(ROLE_NAMES),
    "war_type": _word({kind: name.removesuffix("s") for kind, name in TYPE_NAMES.items()}),
    "state": _word(STATE_LABELS),
    "result": _word(RESULT_WORDS),
    **dict.fromkeys(("war_opted_in", "is_fresh", "is_default", "verified"), _yes_no),
    **dict.fromkeys(("clan_destruction", "opponent_destruction", "destruction"), _percent),
    **dict.fromkeys(
        ("last_seen", "preparation_start", "end_time", "start_time", "updated_at", "linked_at"), csv_time
    ),
}


async def csv_table(
    db: Database, columns: Sequence[str], records: Sequence[Mapping[str, Any]], *, who: str | None = None
) -> bytes:
    """A file with ``columns`` of these records, and behind them the name of each one's clan. ``who``: the
    column with the player who did it for that clan; another one then says whether they're still in it."""
    clans = {r["clan_tag"] for r in records if r["clan_tag"]}
    names = await stats.clan_names(db, clans)
    now_in = await stats.members_now(db, clans) if who else {}
    rows = []
    for r in records:
        row = [CELLS[c](r[c]) if c in CELLS else r[c] for c in columns]
        row.append(names.get(r["clan_tag"]))
        if who:
            row.append(_yes_no(now_in.get(r[who]) == r["clan_tag"]))
        rows.append(row)
    return to_csv([*columns, "clan_name", *(["in_clan_now"] if who else [])], rows)


async def export_members(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = [
        "clan_tag",
        "player_tag",
        "name",
        "town_hall",
        "exp_level",
        "trophies",
        "best_trophies",
        "league",
        "clan_role",
        "war_stars",
        "heroes_total",
        "war_opted_in",
        "builder_hall",
        "builder_trophies",
        "last_seen",
    ]
    rows = [r for t in tags for r in await db.clan_member_rows(t)]
    return "members.csv", await csv_table(db, cols, rows)


async def export_season(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = [
        "season",
        "clan_tag",
        "player_tag",
        "name",
        "town_hall",
        "donations",
        "received",
        "capital_gold",
        "attack_wins",
        "activity",
    ]
    rows = [{**r, "season": window.id} for r in await stats.season_stats_rows(db, tags, window.id)]
    return f"season-{window.id}.csv", await csv_table(db, cols, rows, who="player_tag")


async def export_wars(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = [
        "clan_tag",
        "opponent_tag",
        "opponent_name",
        "war_type",
        "cwl_season",
        "cwl_round",
        "state",
        "team_size",
        "preparation_start",
        "end_time",
        "clan_stars",
        "clan_destruction",
        "clan_attacks",
        "opponent_stars",
        "opponent_destruction",
        "opponent_attacks",
        "result",
        "note",
    ]
    wars = [dict(r) for r in await stats.wars_rows(db, tags, window.start, window.end)]
    for w in wars:
        w["note"] = LAST_SCORE_SEEN if end_unseen(w) else None
    return f"wars-{window.id}.csv", await csv_table(db, cols, wars)


_ATTACK_COLS = [
    "clan_tag",
    "war_type",
    "opponent_name",
    "preparation_start",
    "cwl_round",
    "attack_order",
    "attacker_tag",
    "attacker_name",
    "attacker_th",
    "attacker_pos",
    "defender_tag",
    "defender_name",
    "defender_th",
    "defender_pos",
    "stars",
    "new_stars",
    "destruction",
    "duration",
    "is_fresh",
]


async def export_attacks(db: Database, tags: Sequence[str], window: Window) -> Export:
    rows = await stats.attack_rows(db, tags, window.start, window.end)
    return f"attacks-{window.id}.csv", await csv_table(db, _ATTACK_COLS, rows, who="attacker_tag")


async def export_cwl(db: Database, tags: Sequence[str], window: Window, month: str | None = None) -> Export:
    month = month or await cwl_month(db, tags, "current")
    rows = await stats.cwl_attack_rows(db, tags, month)
    cols = ["cwl_season", *_ATTACK_COLS]
    return f"cwl-attacks-{month}.csv", await csv_table(db, cols, rows, who="attacker_tag")


async def export_missed(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = ["clan_tag", "war_type", "opponent_name", "end_time", "player_tag", "name", "town_hall", "missed"]
    rows = await stats.missed_attacks(db, tags, window.start, window.end)
    return f"missed-attacks-{window.id}.csv", await csv_table(db, cols, rows, who="player_tag")


async def export_capital(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = ["clan_tag", "start_time", "player_tag", "name", "attacks", "attack_limit", "loot"]
    rows = await stats.raid_member_rows(db, tags, window.start, window.end)
    return f"capital-raids-{window.id}.csv", await csv_table(db, cols, rows, who="player_tag")


def _parse(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def export_clangames(db: Database, tags: Sequence[str], window: Window) -> Export:
    """``window``: the Clan Games, see :func:`games_window`."""
    cols = ["games_id", "clan_tag", "player_tag", "name", "points", "updated_at"]
    rows = await stats.clan_games_players(db, tags, window.id)
    return f"clan-games-{window.id}.csv", await csv_table(db, cols, rows, who="player_tag")


async def member_names(guild: discord.Guild | None, user_ids: Iterable[int]) -> dict[int, str]:
    """Discord user ID -> name, of those among these people who are in the server: its files name nobody
    else."""
    return {uid: str(member) for uid, member in (await on_server(guild, user_ids)).items()}


def not_named_line(n: int) -> str:
    """The small print of a file about Discord users: how many it leaves out."""
    return f"-# Not named: {n} {'person who isn' if n == 1 else 'people who aren'}'t in this server"


async def export_users(
    db: Database, tags: Sequence[str], window: Window, names: Mapping[int, str] | None = None
) -> Export:
    """``names``: Discord user ID -> name, of the people in the server. Nobody else gets a row."""
    names = names or {}
    cols = [
        "discord_user_id",
        "discord_name",
        "player_tag",
        "name",
        "town_hall",
        "clan_tag",
        "is_default",
        "verified",
        "linked_at",
    ]
    rows = [
        {**r, "discord_name": names[r["discord_user_id"]]}
        for r in map(dict, await stats.guild_user_links(db, tags))
        if r["discord_user_id"] in names
    ]
    return "users.csv", await csv_table(db, cols, rows)


EXPORTERS: dict[str, Callable[..., Awaitable[Export]]] = {
    "members": export_members,
    "season": export_season,
    "wars": export_wars,
    "attacks": export_attacks,
    "cwl": export_cwl,
    "missed": export_missed,
    "capital": export_capital,
    "clangames": export_clangames,
    "users": export_users,
}


TITLES = {
    "members": "Current members",
    "season": "Member stats",
    "wars": "Wars",
    "attacks": "War attacks",
    "cwl": "CWL attacks",
    "missed": "Missed war attacks",
    "capital": "Raid Weekends",
    "clangames": "Clan Games points",
    "users": "Linked accounts",
}
NOTHING = {  # instead of a file without a row; for missed attacks see nobody_missed_text
    "members": "No members recorded yet.",
    "season": "No member stats recorded {reach}.",
    "wars": "No wars recorded {reach}.",
    "attacks": "No war attacks recorded {reach}.",
    "cwl": "No CWL attacks recorded for {month}.",
    "capital": "No Raid Weekend recorded {reach}.",
    "clangames": "No Clan Games points recorded for {month}.",
    "users": "No clan member is linked to anybody in this server yet.",
}


def row_count(data: bytes) -> int:
    return data.count(b"\n") - 1  # without the headings


async def covered(db: Database, kind: str, tags: Sequence[str], window: Window, month: str) -> str:
    """The small print under a file's name: the season, the month of the CWL or the Clan Games, or for the
    raids the weekends in the season (like a war, a weekend belongs to the season it starts in: the last
    one ends two hours after the season), and the time zone of the file."""
    if kind in ("members", "users"):
        return "Times in UTC"
    if kind in ("cwl", "clangames"):
        what = month_label(month)
    elif kind == "capital":
        raiders = await stats.raid_member_rows(db, tags, window.start, window.end)
        starts = [_parse(r["start_time"]) for r in raiders]
        first, last = min(starts), max(starts)
        what = f"Weekend{'s' if first != last else ''} {day_range(first, last + RAID_WEEKEND)}"
    else:
        what = f"Season {season_label(window)}"
    return what if kind == "season" else f"{what}{SEP}times in UTC"  # that file has none


async def nothing_text(db: Database, kind: str, tags: Sequence[str], window: Window, month: str) -> str:
    if kind == "missed":
        wars = await stats.finished_wars(db, tags, window.start, window.end)
        return nobody_missed_text(window, "all", *wars)
    return NOTHING[kind].format(reach=season_reach(window), month=month_label(month))


async def since_note(
    db: Database, kind: str, tags: Sequence[str], names: Mapping[str, str], window: Window, rows: int
) -> str:
    """The small print of the pages, for clans that were only added during the season or the games. (The
    rounds of a CWL are loaded afterwards, and the raids say which weekends are in the file.)"""
    if kind == "season":
        return "\n".join(await season_since_lines(db, tags, names, window, donations=rows > 0))
    if kind == "clangames":
        return games_since_text(await games_since(db, tags, window), names, window)
    if kind in ("wars", "attacks", "missed"):
        return await since_text(db, tags, names, window, "all")
    return ""


class Exports(BaseCog, name="Export"):
    """Spreadsheet (CSV) exports."""

    export = app_commands.Group(name="export", description="Export data as CSV spreadsheets", guild_only=True)

    async def _run(
        self,
        interaction: discord.Interaction,
        kind: str,
        clans: str | None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        """One answer for all of them: which file it is and what it covers, or why there's none."""
        tags = await resolve_clans(interaction, clans)
        await interaction.response.defer(ephemeral=True)
        choice = season.value if season else None
        window = games_window(choice) if kind == "clangames" else season_window(season)
        month, not_named = window.id, 0
        if kind == "cwl":
            month = await cwl_month(self.db, tags, choice)
            filename, data = await export_cwl(self.db, tags, window, month)
        elif kind == "users":
            people = {r["discord_user_id"] for r in await stats.guild_user_links(self.db, tags)}
            here = await member_names(interaction.guild, people)
            not_named = len(people) - len(here)
            filename, data = await export_users(self.db, tags, window, here)
        else:
            filename, data = await EXPORTERS[kind](self.db, tags, window)
        rows = row_count(data)

        if rows:
            covers = await covered(self.db, kind, tags, window, month)
            lines = [f"**{TITLES[kind]}**{SEP}{bold_count(rows, 'row')}", f"-# {covers}"]
            if kind == "missed":  # only from wars the bot saw every attack of
                ended, seen = await stats.finished_wars(self.db, tags, window.start, window.end)
                if ended > seen:
                    lines.append(wars_left_out_line(ended - seen))
        else:
            lines = [await nothing_text(self.db, kind, tags, window, month)]
            if kind in SEASON_KINDS and season is None:
                _, before = await EXPORTERS[kind](self.db, tags, previous_game_season())
                if row_count(before):
                    lines.append(f"Pick **{SEASON_CHOICES[1].name}** under `season` for the one before.")
        if not_named:
            lines.append(not_named_line(not_named))
        linked = {r["clan_tag"]: r for r in await self.db.get_guild_clan_rows(interaction.guild_id)}
        names = clan_names(linked.values())
        lines.append(await since_note(self.db, kind, tags, names, window, rows))
        text = "\n".join(lines).rstrip()

        color = await guild_color(self.bot, interaction.guild_id)
        e = ok_embed(text) if rows else discord.Embed(description=text, color=color)
        e.description = fit(picked_line(tags, names) + e.description, DESCRIPTION_LIMIT, "\n")
        if len(tags) == 1 < len(linked) and (one := linked.get(tags[0])):
            set_clan(e, one["name"], one["clan_tag"], one["badge_url"])
            clan = csv_name(safe_name(one["name"], one["clan_tag"]), one["clan_tag"]).removesuffix(".csv")
            filename = f"{clan}-{filename}"
        with_notice(e, maintenance_notice(self.bot))
        file = {"file": discord.File(io.BytesIO(data), filename=filename)} if rows else {}
        await interaction.followup.send(embed=e, ephemeral=True, **file)

    @export.command(name="members", description="Download your clans' current members (CSV)")
    @manager("bot")
    @app_commands.describe(clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_members(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        await self._run(interaction, "members", clans)

    @export.command(
        name="season", description="Download a season's donations, Capital Gold and activity per member (CSV)"
    )
    @manager("bot")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_season(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "season", clans, season)

    @export.command(name="wars", description="Download a season's wars with their results (CSV)")
    @manager("bot")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_wars(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "wars", clans, season)

    @export.command(name="attacks", description="Download every war attack your clans made in a season (CSV)")
    @manager("bot")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_attacks(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "attacks", clans, season)

    @export.command(
        name="cwl", description="Download your clans' attacks in the latest CWL, or the one before (CSV)"
    )
    @manager("bot")
    @app_commands.choices(season=CWL_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        season="Which CWL (default: the latest)",
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_cwl(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "cwl", clans, season)

    @export.command(name="missed", description="Download a season's missed war attacks (CSV)")
    @manager("bot")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_missed(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "missed", clans, season)

    @export.command(name="capital", description="Download who took part in a season's Raid Weekends (CSV)")
    @manager("bot")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_capital(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "capital", clans, season)

    @export.command(name="clangames", description="Download Clan Games points (CSV)")
    @manager("bot")
    @app_commands.choices(games=GAMES_CHOICES)
    @app_commands.describe(
        clans=CLANS_OPTION,
        games=GAMES_OPTION,
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_clangames(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        games: app_commands.Choice[str] | None = None,
    ) -> None:
        await self._run(interaction, "clangames", clans, games)

    @export.command(name="users", description="Download Discord users and their linked accounts (CSV)")
    @manager("bot")
    @app_commands.describe(clans=CLANS_OPTION)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cmd_users(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        await self._run(interaction, "users", clans)


async def setup(bot) -> None:
    await bot.add_cog(Exports(bot))
