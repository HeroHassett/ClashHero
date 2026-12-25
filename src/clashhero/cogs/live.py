"""Live, auto-edited embeds: current war, CWL round, Clan Games, last seen, clan showcase."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from clashhero import events as ev
from clashhero.cogs import _live_embeds as L
from clashhero.cogs._base import (
    BaseCog,
    check_can_post,
    closed_channels,
    closed_lines,
    keep_running,
    live_posted,
    live_stopped,
    send_embeds,
    stayed_line,
)
from clashhero.cogs._options import CHANNEL_OPTION, CLAN_OPTION, games_cap_option
from clashhero.cogs._war_embeds import with_notice
from clashhero.constants import LIVE_KINDS
from clashhero.repos.capital import games_counted_since
from clashhero.repos.war import cwl_is_over, private_war_logs, stored_cwl_rounds
from clashhero.services.outbox import take_down, update_live_message
from clashhero.utils.checks import manager
from clashhero.utils.fmt import (
    clan_link,
    data_fresh,
    guild_color,
    maintenance_notice,
    name_and_tag,
    shown_name,
    ts,
)
from clashhero.utils.resolve import ResolveError, clan_autocomplete, resolve_clan
from clashhero.utils.seasons import clan_games, latest_clan_games, utcnow
from clashhero.utils.style import ICONS, SEP, ok_embed

log = logging.getLogger(__name__)

OUR_KINDS = ("war_embed", "cwl_embed", "clan_games", "last_seen", "clan_embed")
SLOW_KINDS = tuple(kind for kind in OUR_KINDS if kind != "clan_games")  # refreshed by slow_loop
WHOLE_SERVER = "legend_board"  # not for a clan; cogs/legends.py keeps it up to date
KIND_CHOICES = [app_commands.Choice(name=LIVE_KINDS[k], value=k) for k in (*OUR_KINDS, WHOLE_SERVER)]
# The collector loops that each kind shows data of.
KIND_LOOPS = {
    "war_embed": ("wars",),
    "cwl_embed": ("wars",),
    "clan_games": ("players",),
    "last_seen": ("clans", "players"),
    "clan_embed": ("clans",),
}
# How often to look whether those are through after a start or an outage, and for how long: a loop that
# can't process anything never is, and a live message mustn't stand still for that.
READ_CHECK_SECONDS, READ_CHECKS = 5, 120

# The game icon (ICONS key) shown beside each kind of live embed in /live list.
KIND_ICONS = {
    "war_embed": "war",
    "cwl_embed": "cwl",
    "clan_games": "games",
    "last_seen": "time",
    "clan_embed": "clan",
    "legend_board": "legend",
}


def clan_label(name: str | None, tag: str | None) -> str:
    """``**Name** (#TAG)``, or just the tag when the clan's name isn't known."""
    if not tag:
        return "this server"
    shown = shown_name(name, tag)
    return tag if shown == tag else f"**{discord.utils.escape_markdown(shown)}** ({tag})"


def live_line(r) -> str:
    """One /live list row, linked to its message: ``⚔ Current war → #channel``."""
    kind = "Clan Games" if r["kind"] == "clan_games" else LIVE_KINDS.get(r["kind"], r["kind"])
    icon = ICONS[KIND_ICONS.get(r["kind"], "clan")]
    there = f"<#{r['channel_id']}>"
    if not r["message_id"]:
        return f"{icon} {kind} → {there}{SEP}not posted yet, I keep trying"
    link = f"https://discord.com/channels/{r['guild_id']}/{r['channel_id']}/{r['message_id']}"
    return f"{icon} [{kind}]({link}) → {there}"


def live_list_embeds(
    rows: Sequence, clans: Mapping[str, Any], closed: Mapping[int, str], color: discord.Color | None
) -> list[discord.Embed]:
    """/live list: an embed per clan with its badge and a line for each of its live messages, then one for
    the whole server's. ``clans``: their stored rows (None for one without) in the order they're shown.
    What's wrong with a ``closed`` channel stands under its clan."""
    order, embeds = list(LIVE_KINDS), []
    for tag, clan in [*clans.items(), ("", None)]:
        its = [r for r in rows if r["scope"] == tag]
        if not its:
            continue
        its.sort(key=lambda r: order.index(r["kind"]) if r["kind"] in order else len(order))
        lines = [*map(live_line, its), *closed_lines(closed, [r["channel_id"] for r in its])]
        e = discord.Embed(description="\n".join(lines), color=color)
        if tag:
            name = name_and_tag(clan["name"] if clan else None, tag, escape=False)
            e.set_author(name=name, url=clan_link(tag), icon_url=clan["badge_url"] if clan else None)
        else:
            e.title = "Whole server"
        embeds.append(e)
    empty = discord.Embed(title="Live messages", description="None yet. Try `/live war`.", color=color)
    return embeds or [empty]


def board_options(cap: int | None) -> dict:
    """What a live Clan Games board stores: the cap given (None: the usual one) and the Clan
    Games it was given for."""
    return {"cap": cap, "games_id": clan_games().id}


def board_cap(options: dict | None, games_id: str) -> int | None:
    """The cap a live Clan Games board was given, for the Clan Games it was given for only (an
    event's raised cap doesn't carry over to the next one); None: the usual cap. A board stored
    without its Clan Games keeps its cap until the command is run again."""
    opts = options or {}
    return opts.get("cap") if opts.get("games_id", games_id) == games_id else None


class Live(BaseCog):
    live = app_commands.Group(name="live", description="Auto-updating embeds", guild_only=True)

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._looked_at: dict[int, datetime] = {}  # when the bot last saw each war that's on, by its id

    async def cog_load(self) -> None:
        self.games_loop.start()
        self.slow_loop.start()

    async def cog_unload(self) -> None:
        self.games_loop.cancel()
        self.slow_loop.cancel()

    # ------------------------------------------------------------------ rendering

    async def _clan_name(self, clan_tag: str) -> str:
        row = await self.db.get_clan_row(clan_tag)
        return row["name"] if row else clan_tag

    async def render(
        self, kind: str, clan_tag: str, options: dict | None = None, *, guild_id: int | None = None
    ) -> discord.Embed:
        """The live embed, with the API maintenance notice while the API is down. ``guild_id``: the
        server it's for, whose embed colour it takes (a war's shows how it stands)."""
        embed = await self._render(kind, clan_tag, options, guild_id)
        return with_notice(embed, maintenance_notice(self.bot))

    async def _render(
        self, kind: str, clan_tag: str, options: dict | None, guild_id: int | None
    ) -> discord.Embed:
        clan = await self.db.get_clan_row(clan_tag)
        name = clan["name"] if clan else clan_tag
        badge = {"clan_tag": clan_tag, "badge_url": clan["badge_url"] if clan else None}
        if kind in ("war_embed", "cwl_embed"):
            war, upcoming, private = await self._war(kind, clan_tag)
            members, attacks, looked_at = [], [], None
            if war:
                looked_at = self._looked_at.get(war["id"])
                members = await self.db.fetchall("SELECT * FROM war_members WHERE war_id = ?", (war["id"],))
                attacks = await self.db.fetchall("SELECT * FROM war_attacks WHERE war_id = ?", (war["id"],))
            names = {m["player_tag"]: m["name"] for m in members}
            more = {"upcoming": upcoming, "private": private, "looked_at": looked_at}
            return L.war_embed(war, name, members, attacks, names, **more, **badge)
        color = await guild_color(self.bot, guild_id)
        if kind == "clan_games":
            games = latest_clan_games()
            rows = await self.db.fetchall(
                "SELECT g.player_tag, g.points, p.name FROM clan_games_points g "
                "LEFT JOIN players p ON p.player_tag = g.player_tag "
                "WHERE g.games_id = ? AND g.clan_tag = ?",
                (games.id, clan_tag),
            )
            since = await games_counted_since(self.db, clan_tag, games.id)
            cap = board_cap(options, games.id)
            return L.clan_games_embed(name, rows, games, cap=cap, since=since, color=color, **badge)
        if kind == "last_seen":
            rows = await self.db.fetchall(
                "SELECT p.name, p.last_seen, "
                "(SELECT SUM(count) FROM activity a WHERE a.player_tag = p.player_tag "
                " AND a.hour >= strftime('%Y-%m-%dT%H', 'now', '-1 day')) AS day, "
                "(SELECT SUM(count) FROM activity a WHERE a.player_tag = p.player_tag "
                " AND a.hour >= strftime('%Y-%m-%dT%H', 'now', '-7 days')) AS week "
                "FROM players p WHERE p.clan_tag = ?",
                (clan_tag,),
            )
            return L.last_seen_embed(name, rows, color=color, **badge)
        if kind == "clan_embed":
            members = await self.db.clan_member_rows(clan_tag)
            seen = await self.db.load_snapshot(f"clan:{clan_tag}") or {}
            return L.clan_showcase_embed(clan, members, seen.get("settings") or {}, color)
        raise ValueError(kind)

    async def _war(self, kind: str, clan_tag: str) -> tuple[Any, str, bool]:
        """The war that a clan's war or CWL message shows (None before its first), what it shows after that
        one, and whether the clan's private war log hides that. (CWL rounds are never hidden.)"""
        sql = "SELECT * FROM wars WHERE clan_tag = ?"
        if kind == "cwl_embed":
            sql += " AND war_type = 'cwl'"
        war = await self.db.fetchone(sql + " ORDER BY preparation_start DESC LIMIT 1", (clan_tag,))
        if war and war["war_type"] == "cwl":
            rounds = await stored_cwl_rounds(self.db, clan_tag, war["cwl_season"])
            if not cwl_is_over(rounds or [war], utcnow()):
                return war, "round", False
        if kind == "cwl_embed":
            return war, "CWL", False
        return war, "war", clan_tag in await private_war_logs(self.db, [clan_tag])

    async def refresh_row(self, row, *, again: bool = False) -> int | None:
        """Draw a live message as it is now. ``again`` and what's returned: see ``update_live_message``."""
        try:
            options = json.loads(row["options"]) if row["options"] else None
            embed = await self.render(row["kind"], row["scope"], options, guild_id=row["guild_id"])
            return await update_live_message(self.bot, row, embeds=[embed], again=again)
        except Exception:
            log.exception("Live refresh failed for %s %s", row["kind"], row["scope"])
            return None

    async def refresh_kind(self, kind: str, clan_tag: str | None = None) -> None:
        """All live messages of a kind, or one clan's."""
        for row in await self.db.live_messages(kind):
            if clan_tag in (None, row["scope"]):
                await self.refresh_row(row)

    async def _until_read(self, kind: str) -> None:
        """Wait until the bot has read again what this kind shows, after it was started or the API was away:
        what's stored is from before, and mustn't be shown as if it were from now. While the API is down
        there's nothing to wait for: the messages say so."""
        for _ in range(READ_CHECKS):
            if maintenance_notice(self.bot) or data_fresh(self.bot, *KIND_LOOPS[kind]):
                return
            await asyncio.sleep(READ_CHECK_SECONDS)

    async def _refresh_when_read(self, kind: str, clan_tag: str | None = None) -> None:
        await self._until_read(kind)
        await self.refresh_kind(kind, clan_tag)

    # ------------------------------------------------------------------ triggers

    @commands.Cog.listener()
    async def on_clash_war_update(self, e: ev.WarUpdated) -> None:
        if e.war.get("state") == "warEnded":
            self._looked_at.pop(e.war.get("id"), None)
        else:
            self._looked_at[e.war.get("id")] = utcnow()
        await self.refresh_kind("war_embed", e.clan_tag)
        if e.war.get("war_type") == "cwl":
            await self.refresh_kind("cwl_embed", e.clan_tag)

    @commands.Cog.listener()
    async def on_clash_clan_settings(self, e: ev.ClanSettingsChanged) -> None:
        """A new description or requirement; a war log that's private now, which no war update ever comes
        from, or public again."""
        for kind in ("clan_embed", "war_embed"):
            await self._refresh_when_read(kind, e.clan_tag)

    @commands.Cog.listener()
    async def on_clash_maintenance(self, e: ev.MaintenanceChanged) -> None:
        """The API went down: every live message says so now, not at its next refresh (a war update, or up
        to 30 minutes). It came back: each drops the notice once everything was read again."""
        await asyncio.gather(*(self._refresh_when_read(kind) for kind in OUR_KINDS))

    async def _post_missing(self, kind: str) -> None:
        """Try those of a kind again that aren't there, because Discord didn't take them."""
        missing = [row for row in await self.db.live_messages(kind) if not row["message_id"]]
        if missing:
            await self._until_read(kind)
        for row in missing:
            await self.refresh_row(row)

    @keep_running
    @tasks.loop(minutes=L.GAMES_MINUTES)
    async def games_loop(self) -> None:
        await asyncio.gather(self._refresh_when_read("clan_games"), *map(self._post_missing, SLOW_KINDS))

    @keep_running
    @tasks.loop(minutes=L.SLOW_MINUTES)
    async def slow_loop(self) -> None:
        """The wars too: between two of them there's no news, and an update that Discord didn't take, a
        message that somebody deleted or a notice from before a restart would wait for days."""
        await asyncio.gather(*map(self._refresh_when_read, SLOW_KINDS))

    @games_loop.before_loop
    @slow_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ commands

    async def _row(self, guild_id: int, kind: str, tag: str):
        return await self.db.fetchone(
            "SELECT * FROM live_messages WHERE guild_id = ? AND kind = ? AND scope = ?", (guild_id, kind, tag)
        )

    async def _create(
        self,
        interaction: discord.Interaction,
        kind: str,
        clan: str | None,
        channel: discord.TextChannel | None,
        options: dict | None = None,
        note: str = "",
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        target = channel or interaction.channel
        check_can_post(interaction, channel)
        await interaction.response.defer(ephemeral=True)
        old = await self._row(interaction.guild_id, kind, tag)
        moved = old is not None and old["channel_id"] != target.id
        keep = None if old is None or moved else old["message_id"]  # the message already there goes on
        await self.db.upsert_live_message(interaction.guild_id, kind, tag, target.id, keep, options)
        stayed = await take_down(self.bot, [old]) if moved else []
        shown = await self.refresh_row(await self._row(interaction.guild_id, kind, tag), again=True)
        what = f"Live **{LIVE_KINDS[kind]}** for {clan_label(await self._clan_name(tag), tag)}"
        hidden = kind == "war_embed" and (await self._war(kind, tag))[2]
        lines = [
            live_posted(what, target, shown, keep),
            note,
            f"{ICONS['warning']} {L.PRIVATE_LOG}" if hidden else "",
            stayed_line(stayed),
        ]
        await interaction.followup.send(embed=ok_embed("\n".join(filter(None, lines))))

    @live.command(name="war", description="Post the clan's current war and keep it up to date")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    @app_commands.describe(
        clan=CLAN_OPTION,
        channel=CHANNEL_OPTION,
    )
    async def live_war(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._create(interaction, "war_embed", clan, channel)

    @live.command(name="cwl", description="Post the clan's current CWL round and keep it up to date")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    @app_commands.describe(
        clan=CLAN_OPTION,
        channel=CHANNEL_OPTION,
    )
    async def live_cwl(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._create(interaction, "cwl_embed", clan, channel)

    @live.command(name="clan-games", description="Post a Clan Games leaderboard and keep it up to date")
    @app_commands.describe(
        clan=CLAN_OPTION,
        channel=CHANNEL_OPTION,
        cap=games_cap_option(),
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    async def live_games(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: discord.TextChannel | None = None,
        cap: app_commands.Range[int, 1000, L.MAX_GAMES_CAP] | None = None,
    ) -> None:
        # Always stored, no cap included, so running it again without one clears an earlier cap.
        options, note = board_options(cap), ""
        if cap and board_cap(options, latest_clan_games().id) is None:  # the last result is still up
            note = f"The cap is for the next Clan Games, which start {ts(clan_games().start, 'D')}."
        await self._create(interaction, "clan_games", clan, channel, options, note)

    @live.command(
        name="last-seen", description="Post when each member was last active and keep it up to date"
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    @app_commands.describe(
        clan=CLAN_OPTION,
        channel=CHANNEL_OPTION,
    )
    async def live_last_seen(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._create(interaction, "last_seen", clan, channel)

    @live.command(name="clan", description="Post a clan overview and keep it up to date")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    @app_commands.describe(
        clan=CLAN_OPTION,
        channel=CHANNEL_OPTION,
    )
    async def live_clan(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: discord.TextChannel | None = None,
    ) -> None:
        await self._create(interaction, "clan_embed", clan, channel)

    @live.command(name="remove", description="Stop a live message and delete it")
    @app_commands.choices(kind=KIND_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager("bot")
    @app_commands.describe(
        kind="Which live message to stop",
        clan=CLAN_OPTION,
    )
    async def live_remove(
        self, interaction: discord.Interaction, kind: app_commands.Choice[str], clan: str | None = None
    ) -> None:
        tag = "" if kind.value == WHOLE_SERVER else await resolve_clan(interaction, clan)
        label = clan_label(await self._clan_name(tag), tag)
        row = await self._row(interaction.guild_id, kind.value, tag)
        if row is None:
            raise ResolveError(f"There's no live **{kind.name}** for {label}. See `/live list`.")
        await interaction.response.defer(ephemeral=True)
        await self.db.delete_live_message(interaction.guild_id, kind.value, tag)
        stayed = await take_down(self.bot, [row])
        text = live_stopped(f"**{kind.name}** for {label}", row, stayed)
        await interaction.followup.send(embed=ok_embed(text))

    @live.command(name="list", description="List this server's live messages")
    async def live_list(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id
        rows = await self.db.fetchall("SELECT * FROM live_messages WHERE guild_id = ?", (guild_id,))
        clans = {r["clan_tag"]: r for r in await self.db.get_guild_clan_rows(guild_id)}
        for tag in sorted({r["scope"] for r in rows} - {"", *clans}):
            clans[tag] = await self.db.get_clan_row(tag)
        closed = await closed_channels(self.bot, [r["channel_id"] for r in rows])
        color = await guild_color(self.bot, guild_id)
        embeds = live_list_embeds(rows, clans, closed, color)
        if notice := maintenance_notice(self.bot):
            embeds.insert(0, discord.Embed(description=notice, color=color))
        await send_embeds(interaction, embeds, ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Live(bot))
