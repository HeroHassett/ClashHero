"""Family-wide summaries across every clan linked to the server."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import coc
import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog
from clashhero.cogs._info_embeds import fit, sym, with_icon
from clashhero.cogs._live_embeds import games_cap
from clashhero.cogs._log_embeds import arrow, star_icon, war_label
from clashhero.cogs._war_embeds import cwl_season_label, fit_body, rank_table
from clashhero.cogs.info import SEASON_CHOICES, donation_totals, season_window
from clashhero.repos import stats
from clashhero.repos.capital import GAMES_TIERS
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import MISSING, clan_link, clip, make_embed, ts
from clashhero.utils.resolve import clans_autocomplete, resolve_clans
from clashhero.utils.seasons import Window, clan_games, cwl_season_id, season_label
from clashhero.utils.style import ICONS

STATE_LABELS = {"preparation": "Preparation", "inWar": "Battle day", "warEnded": "Ended"}
CLANS_HELP = "Tags/aliases separated by spaces (default: all)"
TABLE_LIMIT = 1800  # characters per table: two tables and the totals share a description
NAME_WIDTH = 16

# /summary best: each category's game icon (shown once it's uploaded).
BEST_ICONS = {
    "Donations": "ui_donate_troops",
    "War stars (new)": "ui_war_star",
    "Capital gold": "res_capital_gold",
    "Attack wins": "ui_sword",
    "Activity": "ui_stopwatch",
    "Clan Games": "ui_clan_games",
}


def clan_names(rows: Sequence) -> dict[str, str]:
    return {r["clan_tag"]: r["name"] or r["clan_tag"] for r in rows}


def section(title: str) -> str:
    """A bold heading between two tables (a table's code block ends without a newline)."""
    return f"\n**{title}**\n"


def clan_table(rows: Sequence[Sequence[object]], headers: Sequence[str]) -> str:
    """A per-clan table, the clan's name in the LAST column (nothing can be lined up after a name
    in Discord's code font)."""
    return rank_table(rows, [*headers, "CLAN"], limit=TABLE_LIMIT, name_width=NAME_WIDTH)


def player_table(rows: Sequence[Sequence[object]], headers: Sequence[str]) -> str:
    """A players table, the player's name last."""
    return rank_table(rows, [*headers, "NAME"], limit=TABLE_LIMIT, name_width=NAME_WIDTH)


def season_footer(w: Window, prefix: str = "Season") -> str:
    """``Season Nov 2 – Nov 30, 2026``."""
    return f"{prefix} {season_label(w)}"


def war_block(name: str, war: Mapping[str, Any] | None) -> list[str]:
    """/summary wars, one clan: the matchup (the opponent linked); the war and its size; the score
    with a green ▲ when ahead or a red ▼ when behind (once battle day starts); and the day's end."""
    if not war:
        return [f"**{escape_markdown(name)}** · not in war"]
    head = f"**{escape_markdown(name)}**"
    if war.get("opponent_name"):
        opponent = escape_markdown(war["opponent_name"])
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
        when = f"Preparation · battle day starts {ts(war.get('start_time'))}"
    elif state == "inWar":
        when = f"Battle day · ends {ts(war.get('end_time'))}"
    else:
        when = f"{STATE_LABELS.get(state) or 'Ended'} {ts(war.get('end_time'))}"
    lines.append(f"{ICONS['time']} {when}")
    return lines


def cwl_block(name: str, league: str, status: str) -> list[str]:
    """/summary cwl-status, one clan: its war league with the league's icon, then the status."""
    head = " ".join(x for x in (EMOJIS.war_league(league), f"**{escape_markdown(name)}** · {league}") if x)
    return [head, status]


def best_field(title: str, rows: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    """/summary best, one category: its icon and name, then the top players with their values
    right-aligned in chips so the column lines up."""
    value = "\n".join(f"`{r['value']:>7,}` {escape_markdown(clip(r['name'] or MISSING, 18))}" for r in rows)
    value = value or MISSING
    return with_icon(sym(BEST_ICONS.get(title, "")), title), fit(value, 1024, "\n")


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


def missed_by_player(rows: Sequence) -> list[tuple[str, str, int, int]]:
    """[(name, tag, missed attacks, wars)] sorted worst first."""
    acc: dict[str, list] = {}
    for r in rows:
        a = acc.setdefault(r["player_tag"], [r["name"], r["player_tag"], 0, 0])
        a[2] += r["missed"]
        a[3] += 1
    return sorted((tuple(v) for v in acc.values()), key=lambda x: (-x[2], x[0]))


def win_rate(wins: int, total: int) -> str:
    return f"{wins * 100 / total:.0f}%" if total else "—"


class Summary(BaseCog):
    """Family-wide summaries."""

    summary = app_commands.Group(
        name="summary", description="Summaries across all of this server's clans", guild_only=True
    )

    async def _ctx(self, interaction: discord.Interaction, clans: str | None):
        tags = await resolve_clans(interaction, clans)
        names = clan_names(await self.db.get_guild_clan_rows(interaction.guild_id))
        return tags, names

    async def _send(self, interaction: discord.Interaction, title: str, body: str, footer: str | None = None):
        e = await make_embed(self.bot, interaction.guild_id, title=title, description=fit_body(body))
        if footer:
            e.set_footer(text=footer)
        if interaction.response.is_done():
            await interaction.followup.send(embed=e)
        else:
            await interaction.response.send_message(embed=e)

    @summary.command(name="donations", description="Season donations per clan and top donors")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def donations(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        tags, names = await self._ctx(interaction, clans)
        w = season_window(season)
        per_clan = await stats.season_totals_by_clan(self.db, tags, w.id)
        top = await stats.top_season_players(self.db, tags, w.id, "donations", 15)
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
            [(i + 1, f"{r['value']:,}", r["name"]) for i, r in enumerate(top)], ["#", "DON"]
        )
        totals = donation_totals(
            sum(r["donations"] or 0 for r in per_clan), sum(r["received"] or 0 for r in per_clan)
        )
        title = with_icon(sym("ui_donate_troops"), "Donations summary")
        await self._send(interaction, title, f"{totals}\n{body}", season_footer(w))

    @summary.command(name="trophies", description="Trophy totals per clan and top players")
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def trophies(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        tags, names = await self._ctx(interaction, clans)
        per_clan = await stats.clan_trophy_summary(self.db, tags)
        top = await stats.top_trophy_players(self.db, tags, 15)
        body = clan_table(
            [
                (r["members"], f"{r['total'] or 0:,}", round(r["average"] or 0), r["name"] or r["clan_tag"])
                for r in per_clan
            ],
            ["MEM", "TOTAL", "AVG"],
        )
        body += section("Top players") + player_table(
            [(i + 1, r["trophies"] or 0, r["town_hall"] or MISSING, r["name"]) for i, r in enumerate(top)],
            ["#", "CUPS", "TH"],
        )
        await self._send(interaction, with_icon(sym("res_trophy"), "Trophy summary"), body)

    @summary.command(name="wars", description="Current war status for every clan")
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def wars(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        tags, names = await self._ctx(interaction, clans)
        rows = {r["clan_tag"]: dict(r) for r in await stats.current_wars(self.db, tags)}
        blocks = ["\n".join(war_block(names.get(t, t), rows.get(t))) for t in tags]
        body = fit("\n\n".join(blocks), 4000, "\n\n") or "No clans."
        await self._send(interaction, with_icon(sym("ui_sword"), "Current wars"), body)

    @summary.command(name="war-results", description="Season war wins/losses per clan")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def war_results(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        tags, names = await self._ctx(interaction, clans)
        w = season_window(season)
        rows = await stats.war_results(self.db, tags, w.start, w.end)
        body = clan_table(
            [
                (
                    r["wins"],
                    r["losses"],
                    r["ties"],
                    win_rate(r["wins"], r["total"]),
                    r["clan_name"] or r["clan_tag"],
                )
                for r in rows
            ],
            ["W", "L", "T", "WIN%"],
        )
        title = with_icon(sym("ui_sword"), "War results")
        await self._send(interaction, title, body, season_footer(w, "Wars started in the season"))

    @summary.command(name="missed-wars", description="Missed war attacks this season, per clan and player")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def missed_wars(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        tags, names = await self._ctx(interaction, clans)
        w = season_window(season)
        rows = await stats.missed_attacks(self.db, tags, w.start, w.end)
        per_clan = missed_by_clan(rows)
        body = clan_table(
            [
                (d["attacks"], d["players"], d["wars"], names.get(t, t))
                for t, d in sorted(per_clan.items(), key=lambda kv: -kv[1]["attacks"])
            ],
            ["MISSED", "PLAYERS", "WARS"],
        )
        body += section("Players") + player_table(
            [(m, wars, n) for n, _, m, wars in missed_by_player(rows)], ["MISSED", "WARS"]
        )
        await self._send(interaction, f"{arrow('down')} Missed attacks", body, season_footer(w))

    @summary.command(name="cwl-status", description="CWL league and current status for every clan")
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def cwl_status(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        tags, names = await self._ctx(interaction, clans)
        await interaction.response.defer()
        lines = []
        for t in tags:
            row = await self.db.get_clan_row(t)
            league = (row["war_league"] if row else None) or "Unranked"
            try:
                group = await self.coc.get_league_group(t)
                state = str(getattr(group.state, "value", group.state))
                status = {"preparation": "Preparation", "inWar": "In progress", "ended": "Ended"}.get(
                    state, state
                )
                rounds = sum(1 for r in (group.rounds or []) if r and r[0] != "#0")
                total = group.number_of_rounds
                status += f" · round {rounds}/{total}" if total else f" · round {rounds}"
            except coc.NotFound:
                status = "Not spun / not in CWL"
            except coc.PrivateWarLog:
                status = "War log private"
            lines.append("\n".join(cwl_block(names.get(t, t), league, status)))
        title = with_icon(sym("ui_cwl_star"), f"CWL status · {cwl_season_label(cwl_season_id())}")
        await self._send(interaction, title, fit("\n\n".join(lines), 4000, "\n\n"))

    @summary.command(name="clan-games", description="Clan Games points per clan and top scorers")
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def clan_games_summary(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        tags, names = await self._ctx(interaction, clans)
        games = clan_games(datetime.now(UTC))
        players = await stats.clan_games_players(self.db, tags, games.id)
        cap = games_cap()
        per_clan = games_by_clan(players, cap)
        body = clan_table(
            [
                (
                    f"{d['points']:,}",
                    f"{d['tier']}/{len(GAMES_TIERS)}",
                    d["players"],
                    d["maxed"],
                    names.get(t, t),
                )
                for t, d in per_clan
            ],
            ["POINTS", "TIER", "PLAYERS", "MAXED"],
        )
        body += section("Top scorers") + player_table(
            [(i + 1, f"{r['points']:,}", r["name"]) for i, r in enumerate(players[:15])], ["#", "PTS"]
        )
        body += (
            f"\n{ICONS['time']} {ts(games.start, 'D')} → {ts(games.end, 'D')} · cap **{cap:,}** per player"
        )
        title = with_icon(sym("ui_clan_games"), f"Clan Games · {cwl_season_label(games.id)}")
        await self._send(interaction, title, body)

    @summary.command(name="capital", description="Last raid weekend results per clan")
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def capital(self, interaction: discord.Interaction, clans: str | None = None) -> None:
        tags, names = await self._ctx(interaction, clans)
        rows = await stats.latest_raids(self.db, tags)
        body = clan_table(
            [
                (
                    f"{r['total_loot'] or 0:,}",
                    r["member_attacks"] or 0,
                    r["participants"],
                    r["districts_destroyed"] or 0,
                    r["clan_name"] or r["clan_tag"],
                )
                for r in rows
            ],
            ["LOOT", "ATK", "PLAYERS", "DIST"],
        )
        await self._send(
            interaction, with_icon(sym("res_capital_gold"), "Capital raids (latest weekend)"), body
        )

    @summary.command(name="activity", description="Most active players this season")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def activity(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        tags, names = await self._ctx(interaction, clans)
        w = season_window(season)
        per_clan = await stats.season_totals_by_clan(self.db, tags, w.id)
        top = await stats.top_season_players(self.db, tags, w.id, "activity", 20)
        body = clan_table(
            [
                (r["activity"] or 0, names.get(r["clan_tag"], r["clan_tag"]))
                for r in sorted(per_clan, key=lambda r: -(r["activity"] or 0))
            ],
            ["ACTIVITY"],
        )
        body += section("Most active") + player_table(
            [(i + 1, r["value"], r["name"]) for i, r in enumerate(top)], ["#", "SCORE"]
        )
        await self._send(interaction, with_icon(sym("ui_stopwatch"), "Activity"), body, season_footer(w))

    @summary.command(name="best", description="Top performers this season across categories")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.describe(clans=CLANS_HELP)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def best(
        self,
        interaction: discord.Interaction,
        season: app_commands.Choice[str] | None = None,
        clans: str | None = None,
    ) -> None:
        tags, _ = await self._ctx(interaction, clans)
        w = season_window(season)
        e = await make_embed(self.bot, interaction.guild_id, title="Best performers")
        sections = [
            ("Donations", await stats.top_season_players(self.db, tags, w.id, "donations", 5)),
            ("War stars (new)", await stats.war_star_leaders(self.db, tags, w.start, w.end, 5)),
            ("Capital gold", await stats.top_season_players(self.db, tags, w.id, "capital_gold", 5)),
            ("Attack wins", await stats.top_season_players(self.db, tags, w.id, "attack_wins", 5)),
            ("Activity", await stats.top_season_players(self.db, tags, w.id, "activity", 5)),
        ]
        games = clan_games(datetime.now(UTC))
        cg = await stats.clan_games_players(self.db, tags, games.id, 5)
        sections.append(("Clan Games", [{"name": r["name"], "value": r["points"]} for r in cg]))
        for title, rows in sections:
            name, value = best_field(title, rows)
            e.add_field(name=name, value=value)
        e.set_footer(text=season_footer(w))
        await interaction.response.send_message(embed=e)


def games_by_clan(rows: Sequence[Mapping[str, Any]], cap: int) -> list[tuple[str, dict[str, int]]]:
    """[(clan tag, {points, tier, players, maxed})] from Clan Games player rows, most points
    first: each player counts up to ``cap``."""
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        d = out.setdefault(r["clan_tag"], {"points": 0, "players": 0, "maxed": 0})
        d["points"] += min(r["points"], cap)
        d["players"] += 1
        d["maxed"] += r["points"] >= cap
    for d in out.values():
        d["tier"] = sum(1 for t in GAMES_TIERS if d["points"] >= t)
    return sorted(out.items(), key=lambda kv: -kv[1]["points"])


async def setup(bot) -> None:
    await bot.add_cog(Summary(bot))
