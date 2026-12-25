"""Player flags (bans / weighted strikes) and the flag alert when a flagged player joins a family clan."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog, closed_channels, closed_lines, send_embeds
from clashhero.cogs._log_embeds import clan_author, found_late, player_embed, player_ref, profile_view
from clashhero.cogs._options import NEEDED_PLAYER_OPTION
from clashhero.cogs.logs import log_field_name
from clashhero.constants import SERVER_LOG_TYPES
from clashhero.events import MemberJoined
from clashhero.repos import flags as repo
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import SHORT_PATIENCE, is_member, send_all, send_dm, send_server_log
from clashhero.utils.checks import has_permission, manager
from clashhero.utils.fmt import clip, guild_color, plain_text, player_link, ts, typed_text
from clashhero.utils.resolve import (
    ResolveError,
    clans_autocomplete,
    parse_tag,
    player_autocomplete,
    resolve_clans,
)
from clashhero.utils.style import ICONS, SEP, chip, chip_width, list_embeds, ok_embed

log = logging.getLogger(__name__)

TYPE_CHOICES = [
    app_commands.Choice(name="Ban", value="ban"),
    app_commands.Choice(name="Strike", value="strike"),
]


FLAG_CLANS_OPTION = "Only players who are in these clans now: tags or aliases (default: everyone)"
FLAG_ICONS = {"ban": "⛔", "strike": "⚠️"}
ALERT_LOG = "flag_alert"  # the server log that says when a flagged player joins
REASON_MAX = 1000  # letters of a reason
REASON_SHOWN = 300  # of them in lists and alerts
# One message holds 6000 characters over all its embeds; lists stop a little short of that.
MESSAGE_BUDGET = 5600


def player_label(name: str | None, tag: str) -> str:
    """The player's name linked to their in-game profile, then their tag (just the linked tag
    when the bot doesn't know the name)."""
    return f"{player_ref(name, tag)} `{tag}`" if name and name != tag else f"[{tag}]({player_link(tag)})"


def flag_kind(r) -> str:
    """``Ban``, ``Strike`` or ``Strike ×2``."""
    if r["flag_type"] == "ban":
        return "Ban"
    return "Strike" + (f" ×{r['weight']}" if r["weight"] != 1 else "")


def has_expired(r) -> bool:
    return bool(r["expires_at"]) and r["expires_at"] <= datetime.now(UTC).isoformat()


def flag_line(r, *, player: bool = True, reason_chars: int = REASON_SHOWN) -> str:
    """One flag: its id, ban or strike (with the strike's weight) and, with ``player``, who it's
    on; then the reason (at most ``reason_chars`` of it), and who added it, when, and when it
    expires or expired."""
    head = f"`#{r['id']}` {FLAG_ICONS[r['flag_type']]} **{flag_kind(r)}**"
    if player:
        head += f" · {player_label(r['name'], r['player_tag'])}"
    lines = [head]
    if r["reason"]:
        reason = r["reason"] if len(r["reason"]) <= reason_chars else clip(r["reason"], reason_chars)
        lines.append(f"> {plain_text(reason)}")
    meta = ts(r["created_at"], "d")
    if r["created_by"]:  # 0 once they asked for their data to be deleted
        meta = f"by <@{r['created_by']}> {meta}"
    if r["expires_at"]:
        meta += f" · {'expired' if has_expired(r) else 'expires'} {ts(r['expires_at'], 'R')}"
    lines.append(f"-# {meta}")
    return "\n".join(lines)


def flags_summary(rows) -> str:
    """Count line above /flag list: ``⛔ **2** bans · ⚠️ **3** strikes``."""
    bans = sum(1 for r in rows if r["flag_type"] == "ban")
    strikes = len(rows) - bans
    return SEP.join(
        (
            f"{FLAG_ICONS['ban']} **{bans}** ban{'s' if bans != 1 else ''}",
            f"{FLAG_ICONS['strike']} **{strikes}** strike{'s' if strikes != 1 else ''}",
        )
    )


def summary_line(rank: int, r, width: int | None = None) -> str:
    """One player of /flag summary: rank, strike total (``width`` pads it so a page lines up) and the
    player linked to their profile; under it their strikes, the latest one, and a ban."""
    plural = "s" if r["strikes"] != 1 else ""
    facts = [f"{r['strikes']} strike{plural}", f"latest {ts(r['last_strike'], 'd')}"]
    if r["banned"]:
        facts.append(f"{FLAG_ICONS['ban']} banned")
    who = f"`{rank:>2}.` {chip(r['total'], width)} {player_label(r['name'], r['player_tag'])}"
    return f"{who}\n-# {SEP.join(facts)}"


def fit_blocks(
    blocks: Sequence[str],
    budget: int = MESSAGE_BUDGET,
    sep: str = "\n",
    hint: str = "Narrow it down with the filters.",
) -> list[str]:
    """The blocks that fit in ``budget`` characters (joined with ``sep``), plus a note saying how
    many were left out (and ``hint``)."""
    used = 0
    for i, block in enumerate(blocks):
        used += len(block) + len(sep)
        if used > budget - 80:
            return [*blocks[:i], f"-# … {len(blocks) - i} more not shown. {hint}".strip()]
    return list(blocks)


def _profile(member) -> str:
    """Town Hall and trophies with their game icons, as in the join and leave posts."""
    th = getattr(member, "town_hall", None)
    if not th:
        return ""
    th_emoji = EMOJIS.town_hall(th)
    parts = [f"{th_emoji}**{th}**" if th_emoji else f"TH **{th}**"]
    trophies = getattr(member, "trophies", None)
    if trophies is not None:
        icon = EMOJIS.league(getattr(member, "league", None)) or EMOJIS.get("res_trophy", "🏆")
        parts.append(f"{icon}**{trophies:,}**")
    return " ".join(parts)


def flag_alert_embed(
    member,
    clan_name: str,
    clan_tag: str,
    flags: Sequence,
    *,
    badge_url: str | None = None,
    at: datetime | None = None,
) -> discord.Embed:
    """A flagged player joined one of the server's clans: the player (linked to their profile) as
    the title, the clan with its badge as the author. First whether they're banned and how many
    strikes they have, then their Town Hall and trophies, then the flags: bans before strikes."""
    bans = [r for r in flags if r["flag_type"] == "ban"]
    strikes = [r for r in flags if r["flag_type"] == "strike"]
    count = f"**{len(strikes)}** active strike{'s' if len(strikes) != 1 else ''}"
    total = sum(r["weight"] for r in strikes)
    if total != len(strikes):
        count += f" (total **{total}**)"
    lines = [f"{FLAG_ICONS['ban']} **Banned player joined**"] if bans else []
    if strikes:
        lines.append(f"{FLAG_ICONS['strike']} {count if bans else f'Joined with {count}'}")
    e = player_embed(member.name, member.tag, [*lines, _profile(member)], discord.Color.red())
    clan_author(e, clan_name, clan_tag, badge_url)
    listed = [flag_line(r, player=False) for r in (*bans, *strikes)]
    blocks = fit_blocks(listed, 1024, sep="\n\n", hint="See `/flag list`.")
    e.add_field(name="Flags", value="\n\n".join(blocks), inline=False)
    e.timestamp = at
    return e


def dm_embed(
    *,
    guild_name: str,
    player_name: str,
    player_tag: str,
    flag_type: str,
    reason: str | None,
    weight: int,
    expires_at: str | None,
    total: int | None = None,
) -> discord.Embed:
    """What a flagged player's linked Discord user receives. ``total``: what the account's active
    strikes add up to, after a strike."""
    guild_name = escape_markdown(guild_name)
    if flag_type == "ban":
        title = f"You were banned from {guild_name}'s clans"
    else:
        title = f"You received a strike in {guild_name}"
    lines = [f"Account: {player_label(player_name, player_tag)}"]
    if total is not None:
        lines.append(
            f"This strike counts as **{weight}**. Your active strikes on this account add up to **{total}**."
        )
    e = discord.Embed(
        title=title[:256],
        description="\n".join(lines),
        color=discord.Color.red() if flag_type == "ban" else discord.Color.orange(),
    )
    reason = plain_text(reason) or "No reason given."
    if len(reason) > 1024:  # what a field holds; escaping can make the reason longer
        reason = reason[:1023] + "…"
    e.add_field(name="Reason", value=reason, inline=False)
    e.add_field(name="Expires", value=ts(expires_at, "R") if expires_at else "Never")
    return e


async def flag_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """For /flag delete: the server's flags with every typed word in their kind, player, tag or reason,
    newest first. One whose number was typed comes before them, expired ones after them. Only for
    people who may delete flags, as this shows the reasons."""
    if not await has_permission(interaction, "flags"):
        return []
    now = datetime.now(UTC)
    # Without the "…" of a long one: a picked flag comes back as it was shown.
    words, number = current.casefold().rstrip("…").split(), current.strip().lstrip("#")
    first, active, expired = [], [], []
    for r in await repo.list_flags(interaction.client.db, interaction.guild_id, now, include_expired=True):
        over = has_expired(r)
        kind = flag_kind(r) + (" (expired)" if over else "")
        name = SEP.join(x for x in (f"#{r['id']}", kind, r["name"] or r["player_tag"], r["reason"]) if x)
        if all(word in f"{name} {r['player_tag']}".casefold() for word in words):
            shown = name if len(name) <= 100 else name[:99] + "…"
            group = first if str(r["id"]) == number else expired if over else active
            group.append(app_commands.Choice(name=shown, value=str(r["id"])))
    return [*first, *active, *expired][:25]


async def dm_users(bot, user_ids: Iterable[int], embed: discord.Embed) -> tuple[list[int], list[int]]:
    """DM each user. Returns (delivered, failed) user ids; failures are logged, never raised."""
    sent, failed = [], []
    for uid in user_ids:
        delivered = await send_dm(bot, uid, embed=embed, what="flag notice", patience=SHORT_PATIENCE)
        (sent if delivered else failed).append(uid)
    return sent, failed


class Flags(BaseCog):
    flag = app_commands.Group(name="flag", description="Ban/strike flags for players", guild_only=True)

    @flag.command(name="create", description="Record a ban or a strike for a player")
    @app_commands.choices(flag_type=TYPE_CHOICES)
    @app_commands.describe(
        flag_type="Ban or strike",
        player=NEEDED_PLAYER_OPTION,
        reason="Why, shown in /flag list and when the player joins (optional)",
        expiry_days="Days until it ends (default: never)",
        weight="How much a strike counts, 1-10 (default: 1)",
        dm="Send the player's linked Discord user a DM with the reason (default: no)",
    )
    @app_commands.autocomplete(player=player_autocomplete)
    @manager("flags")
    async def create(
        self,
        interaction: discord.Interaction,
        flag_type: app_commands.Choice[str],
        player: str,
        reason: app_commands.Range[str, 1, REASON_MAX] | None = None,
        expiry_days: app_commands.Range[int, 1, 3650] | None = None,
        weight: app_commands.Range[int, repo.MIN_WEIGHT, repo.MAX_WEIGHT] | None = None,
        dm: bool = False,
    ) -> None:
        tag = parse_tag(player)
        if dm:
            await interaction.response.defer(ephemeral=True)
        now = datetime.now(UTC)
        flag_id = await repo.create_flag(
            self.db,
            interaction.guild_id,
            tag,
            flag_type.value,
            reason,
            interaction.user.id,
            now,
            expiry_days,
            weight or 1,
        )
        flag = await repo.get_flag(self.db, interaction.guild_id, flag_id)
        total, notes = None, []
        if flag_type.value == "strike":
            total = await repo.strike_total(self.db, interaction.guild_id, tag, now)
            notes.append(f"{FLAG_ICONS['strike']} Their active strikes add up to **{total}**.")
        elif weight is not None:
            notes.append(f"{ICONS['warning']} A weight only counts for strikes, so it was left out.")
        notes += await self._who_is_warned(interaction, flag)
        saved = flag_line(flag, reason_chars=REASON_MAX)
        embed = ok_embed("\n".join([f"{flag_type.name} recorded.", "", saved, "", *notes]))
        if not dm:
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        embed.add_field(
            name="Direct message", value=await self._notify(interaction, flag, total), inline=False
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _who_is_warned(self, interaction: discord.Interaction, flag) -> list[str]:
        """Whether anybody is warned when the player with this new flag joins one of the server's
        clans, as things are now. Nothing about a strike for somebody who is in one."""
        clans = await self.db.get_guild_clans(interaction.guild_id)
        member = flag["clan_tag"] in clans
        if member and flag["flag_type"] == "strike":
            return []
        if not clans:
            return [
                "🚩 Nobody is warned if they join: no clans are linked to this server yet. Use `/setup clan`."
            ]
        joins = f"if they join one of the clans{' again' if member else ''}"
        the_log = f"**{log_field_name(ALERT_LOG, SERVER_LOG_TYPES)}** in `/logs panel` under **Server logs**"
        channel_id = await self.db.server_log_channel(interaction.guild_id, ALERT_LOG)
        if channel_id is None:
            who = "" if await has_permission(interaction) else "a bot manager can "
            return [f"🚩 Nobody is warned {joins}: {who}switch on {the_log}."]
        closed = await closed_channels(self.bot, [channel_id])
        if not closed:
            return [f"🚩 {joins.capitalize()}, it's posted in <#{channel_id}>."]
        lines = [f"🚩 Nobody is warned {joins}.", *closed_lines(closed)]
        if self.bot.get_channel(channel_id) is None:  # else the line names the permission to give
            pick = "Pick" if await has_permission(interaction) else "A bot manager can pick"
            lines.append(f"{pick} another channel for {the_log}.")
        return lines

    async def _notify(self, interaction: discord.Interaction, flag, total: int | None) -> str:
        """DM the users linked to the flagged player about it; returns a status line. Only members
        of this server: anyone can make a server and flag players who have nothing to do with it."""
        tag = flag["player_tag"]
        linked = sorted(set((await self.db.links_for_tags([tag])).values()))
        if not linked:
            return "No Discord account is linked to that player, so no DM was sent."
        user_ids = [u for u in linked if await is_member(interaction.guild, u)]
        if not user_ids:
            return "The linked Discord user isn't in this server, so no DM was sent."
        embed = dm_embed(
            guild_name=interaction.guild.name if interaction.guild else "this server",
            player_name=flag["name"] or tag,
            player_tag=tag,
            flag_type=flag["flag_type"],
            reason=flag["reason"],
            weight=flag["weight"],
            expires_at=flag["expires_at"],
            total=total,
        )
        sent, failed = await dm_users(self.bot, user_ids, embed)
        parts = []
        if sent:
            parts.append("📨 Sent to " + ", ".join(f"<@{u}>" for u in sent) + ".")
        if failed:
            parts.append(
                "❌ Couldn't DM " + ", ".join(f"<@{u}>" for u in failed) + " (DMs closed or user not found)."
            )
        return "\n".join(parts)

    @flag.command(name="delete", description="Delete a ban or strike")
    @app_commands.describe(flag_id="Type a name, tag, reason or number and pick the flag")
    @app_commands.autocomplete(flag_id=flag_autocomplete)
    @manager("flags")
    async def delete(self, interaction: discord.Interaction, flag_id: str) -> None:
        number = flag_id.strip().lstrip("#")
        if not number.isdecimal():
            raise ResolveError(
                "Pick a flag from the list in the `flag_id` option, or give its number from `/flag list`."
            )
        flag = None
        if len(number) < 19:  # as many digits as the database can look for
            flag = await repo.get_flag(self.db, interaction.guild_id, int(number))
        if flag is None or not await repo.delete_flag(self.db, interaction.guild_id, flag["id"]):
            raise ResolveError(f"No flag `#{typed_text(number)}` in this server. See `/flag list`.")
        kind = "Ban" if flag["flag_type"] == "ban" else "Strike"
        deleted = f"{kind} deleted.\n\n{flag_line(flag, reason_chars=REASON_MAX)}"
        await interaction.response.send_message(embed=ok_embed(deleted), ephemeral=True)

    @flag.command(name="list", description="List active bans and strikes")
    @app_commands.choices(flag_type=TYPE_CHOICES)
    @app_commands.describe(
        flag_type="Only bans or only strikes (default: both)",
        player="Only this player's flags: tag, or pick one from the list (default: everyone's)",
        clans=FLAG_CLANS_OPTION,
        include_expired="Also show expired flags (default: no)",
        min_strike_weight="Only players whose strikes add up to at least this (default: everyone)",
    )
    @app_commands.autocomplete(player=player_autocomplete, clans=clans_autocomplete)
    async def list_(
        self,
        interaction: discord.Interaction,
        flag_type: app_commands.Choice[str] | None = None,
        player: str | None = None,
        clans: str | None = None,
        include_expired: bool = False,
        min_strike_weight: app_commands.Range[int, 1, 1000] | None = None,
    ) -> None:
        clan_tags = await resolve_clans(interaction, clans) if clans else None
        rows = await repo.list_flags(
            self.db,
            interaction.guild_id,
            datetime.now(UTC),
            flag_type=flag_type.value if flag_type else None,
            player_tag=parse_tag(player) if player else None,
            clan_tags=clan_tags,
            include_expired=include_expired,
            min_strike_weight=min_strike_weight,
        )
        # The counts first, then a blank line after each flag.
        blocks = [f"{flag_line(r)}\n" for r in rows]
        embeds = list_embeds(
            "Flags",
            [flags_summary(rows) + "\n", *blocks] if rows else [],
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No flags.",
        )
        await send_embeds(interaction, embeds, ephemeral=True)

    @flag.command(name="summary", description="Players' active strike totals, highest first")
    @app_commands.describe(
        clans=FLAG_CLANS_OPTION,
        min_strike_weight="Only players whose strikes add up to at least this (default: 1)",
    )
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def summary(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        min_strike_weight: app_commands.Range[int, 1, 1000] = 1,
    ) -> None:
        clan_tags = await resolve_clans(interaction, clans) if clans else None
        rows = await repo.strike_totals(
            self.db,
            interaction.guild_id,
            datetime.now(UTC),
            clan_tags=clan_tags,
            min_weight=min_strike_weight,
        )
        width = chip_width(r["total"] for r in rows)
        embeds = list_embeds(
            "Strike totals",
            [summary_line(i, r, width) for i, r in enumerate(rows, 1)],
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No active strikes.",
            notes=["-# The number is what a player's active strikes add up to (Strike ×3 counts as 3)."],
        )
        await send_embeds(interaction, embeds, ephemeral=True)

    @commands.Cog.listener()
    async def on_clash_member_join(self, event: MemberJoined) -> None:
        guilds = await self.db.guilds_for_clan(event.clan_tag)
        await send_all(self._alert(guild_id, event) for guild_id in guilds)

    async def _alert(self, guild_id: int, event: MemberJoined) -> None:
        """Tell a server when the player who joined has a flag there."""
        now = datetime.now(UTC)
        active = await repo.active_flags(self.db, guild_id, event.member.tag, now)
        if not active:
            return
        clan = await self.db.get_clan_row(event.clan_tag)
        embed = flag_alert_embed(
            event.member,
            event.clan_name,
            event.clan_tag,
            active,
            badge_url=clan["badge_url"] if clan else None,
            at=now,
        )
        found_late(embed, event.since, now)
        await send_server_log(self.bot, guild_id, ALERT_LOG, embed, view=profile_view(event.member.tag))


async def setup(bot) -> None:
    await bot.add_cog(Flags(bot))
