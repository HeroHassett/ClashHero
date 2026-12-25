"""CSV exports of collected data. Manager-only."""

from __future__ import annotations

import io
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog
from clashhero.cogs._info_embeds import rows_from
from clashhero.cogs._log_embeds import month_label
from clashhero.cogs._options import CLANS_OPTION, SEASON_OPTION
from clashhero.cogs._war_embeds import LAST_SCORE_SEEN, bold_count, wars_left_out_line
from clashhero.cogs.cwl import season_title
from clashhero.cogs.info import SEASON_CHOICES, season_window
from clashhero.db.database import Database
from clashhero.repos import stats
from clashhero.repos.war import cwl_seasons, end_unseen
from clashhero.utils.checks import manager
from clashhero.utils.csv_file import to_csv
from clashhero.utils.resolve import clans_autocomplete, resolve_clans
from clashhero.utils.seasons import Window, cwl_season_id, day_range, latest_clan_games, season_label
from clashhero.utils.style import SEP

Export = tuple[str, bytes]

RAID_WEEKEND = timedelta(days=3)
SEASON_KINDS = ("season", "wars", "attacks", "missed", "capital")  # exports of a 28-day season

GAMES_CHOICES = [
    app_commands.Choice(name="Latest Clan Games", value="current"),
    app_commands.Choice(name="The Clan Games before", value="previous"),
]
CWL_CHOICES = [
    app_commands.Choice(name="Latest CWL", value="current"),
    app_commands.Choice(name="The CWL before", value="previous"),
]


def games_window(choice: str | None, now: datetime | None = None) -> Window:
    """The latest Clan Games that have started (``current``), or the ones before (``previous``)."""
    latest = latest_clan_games(now)
    return latest_clan_games(latest.start - timedelta(seconds=1)) if choice == "previous" else latest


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
    rows = []
    for t in tags:
        rows += rows_from(await db.clan_member_rows(t), cols)
    return "members.csv", to_csv(cols, rows)


async def export_season(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = [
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
    rows = rows_from(await stats.season_stats_rows(db, tags, window.id), cols)
    return f"season-{window.id}.csv", to_csv(["season", *cols], [[window.id, *r] for r in rows])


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
    return f"wars-{window.id}.csv", to_csv(cols, rows_from(wars, cols))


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
    return f"attacks-{window.id}.csv", to_csv(_ATTACK_COLS, rows_from(rows, _ATTACK_COLS))


async def export_cwl(db: Database, tags: Sequence[str], window: Window, month: str | None = None) -> Export:
    month = month or await cwl_month(db, tags, "current")
    rows = await stats.cwl_attack_rows(db, tags, month)
    cols = ["cwl_season", *_ATTACK_COLS]
    return f"cwl-attacks-{month}.csv", to_csv(cols, rows_from(rows, cols))


async def export_missed(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = ["clan_tag", "war_type", "opponent_name", "end_time", "player_tag", "name", "town_hall", "missed"]
    rows = await stats.missed_attacks(db, tags, window.start, window.end)
    return f"missed-attacks-{window.id}.csv", to_csv(cols, rows_from(rows, cols))


async def export_capital(db: Database, tags: Sequence[str], window: Window) -> Export:
    cols = ["clan_tag", "start_time", "player_tag", "name", "attacks", "attack_limit", "loot"]
    rows = await stats.raid_member_rows(db, tags, window.start, window.end)
    return f"capital-raids-{window.id}.csv", to_csv(cols, rows_from(rows, cols))


def _parse(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def export_clangames(db: Database, tags: Sequence[str], window: Window) -> Export:
    """``window``: the Clan Games, see :func:`games_window`."""
    cols = ["games_id", "clan_tag", "player_tag", "name", "points", "updated_at"]
    rows = await stats.clan_games_players(db, tags, window.id)
    return f"clan-games-{window.id}.csv", to_csv(cols, rows_from(rows, cols))


def user_namer(guild: discord.Guild | None) -> Callable[[int], str]:
    def name(uid: int) -> str:
        m = guild.get_member(uid) if guild else None
        return str(m) if m else ""

    return name


async def export_users(db: Database, tags: Sequence[str], window: Window, namer=None) -> Export:
    namer = namer or (lambda uid: "")
    rows = await stats.guild_user_links(db, tags)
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
    out = [
        [
            r["discord_user_id"],
            namer(r["discord_user_id"]),
            r["player_tag"],
            r["name"],
            r["town_hall"],
            r["clan_tag"],
            r["is_default"],
            r["verified"],
            r["linked_at"],
        ]
        for r in rows
    ]
    return "users.csv", to_csv(cols, out)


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


async def period(db: Database, kind: str, tags: Sequence[str], window: Window) -> str | None:
    """What a file covers, for the reply: the season, the month of the Clan Games, or for the raids the
    weekends in the season (like a war, a weekend belongs to the season it starts in: the last one ends
    two hours after the season)."""
    if kind == "clangames":
        return month_label(window.id)
    if kind == "capital" and (rows := await stats.raid_member_rows(db, tags, window.start, window.end)):
        starts = [_parse(r["start_time"]) for r in rows]
        first, last = min(starts), max(starts)
        return f"weekend{'s' if first != last else ''} {day_range(first, last + RAID_WEEKEND)}"
    return season_label(window) if kind in SEASON_KINDS else None


DESCRIPTIONS = {
    "members": "Current members of your clans",
    "season": "Seasonal member stats (donations, capital gold, activity)",
    "wars": "Wars in the season with results",
    "attacks": "Every war attack made by your clans in the season",
    "cwl": "Your clans' attacks in the latest CWL, or the one before",
    "missed": "Missed war attacks in the season",
    "capital": "Capital raid participation",
    "clangames": "Clan Games points",
    "users": "Discord users and their linked accounts",
}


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
        tags = await resolve_clans(interaction, clans)
        await interaction.response.defer(ephemeral=True)
        if kind == "clangames":
            window = games_window(season.value if season else None)
        else:
            window = season_window(season)
        fn, what = EXPORTERS[kind], DESCRIPTIONS[kind]
        if kind == "users":
            filename, data = await fn(self.db, tags, window, user_namer(interaction.guild))
        elif kind == "cwl":
            month = await cwl_month(self.db, tags, season.value if season else None)
            filename, data = await fn(self.db, tags, window, month)
            what = f"CWL attacks of {season_title(month)}"
        else:
            filename, data = await fn(self.db, tags, window)
        lines = data.count(b"\n") - 1
        about = [what, await period(self.db, kind, tags, window), bold_count(max(lines, 0), "row")]
        text = SEP.join(filter(None, about))
        if kind == "missed":  # only from wars the bot saw every attack of
            ended, seen = await stats.finished_wars(self.db, tags, window.start, window.end)
            if ended > seen:
                text += f"\n{wars_left_out_line(ended - seen)}"
        await interaction.followup.send(
            text,
            file=discord.File(io.BytesIO(data), filename=filename),
            ephemeral=True,
        )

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
        games="Which Clan Games (default: the latest)",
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
