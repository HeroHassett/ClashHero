"""Server setup: family clans, aliases, categories, manager roles, embed color, /debug."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence

import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog, closed_channels, closed_lines, send_embeds
from clashhero.cogs._log_panel import SetUpLogs
from clashhero.cogs.logs import embed_pages, log_field_name
from clashhero.constants import CLAN_LOG_TYPES, LIVE_KINDS, SERVER_LOG_TYPES
from clashhero.repos import autoboards, autoroles, cwl_bases, reminders, rosters
from clashhero.utils.checks import has_permission, manager
from clashhero.utils.fmt import and_list, clan_link, guild_color, make_embed
from clashhero.utils.resolve import ResolveError, clan_autocomplete, parse_color, parse_tag, resolve_clan
from clashhero.utils.style import ICONS, SEP, chip, fail_embed, list_embeds, ok_embed

ROLE_OPTIONS = {
    "bot_manager": "bot_manager_role",
    "roster_manager": "roster_manager_role",
    "links_manager": "links_manager_role",
    "flags_manager": "flags_manager_role",
}
MANAGERS_MAY = {  # what each of them allows
    "bot_manager": "change everything in ClashHero",
    "roster_manager": "manage rosters",
    "links_manager": "link and unlink other people's accounts",
    "flags_manager": "manage bans and strikes",
}

# What /debug checks: (permission, its name in Discord, what needs it; None: every post). The Add to
# Discord links (README, website) ask for exactly these; a test keeps them in step.
CHANNEL_PERMS = (
    ("view_channel", "View Channel", None),
    ("send_messages", "Send Messages", None),
    ("embed_links", "Embed Links", None),
    ("attach_files", "Attach Files", "image cards"),
    ("read_message_history", "Read Message History", "base voting"),
    ("add_reactions", "Add Reactions", "base voting"),
    ("use_external_emojis", "Use External Emojis", "other servers' emojis in reminder and roster messages"),
    ("mention_everyone", "Mention Everyone", "reminders pinging roles that aren't mentionable"),
)
GUILD_PERMS = (
    ("manage_roles", "Manage Roles", "autoroles and roster roles"),
    ("manage_nicknames", "Manage Nicknames", "nicknames"),
)


def missing_permissions(
    perms: discord.Permissions, wanted: Sequence[tuple[str, str, str | None]], where: str
) -> str:
    """Each of ``wanted`` the bot lacks with what needs it, and ``where`` to give them; or all good."""
    missing = [
        f"{ICONS['not_done']} **{name}** ({use or 'every post'})"
        for attr, name, use in wanted
        if not getattr(perms, attr)
    ]
    if not missing:
        return "All good ✅"
    these = "this permission" if len(missing) == 1 else "these permissions"
    return "\n".join(["Missing:", *missing, f"Give the ClashHero role {these} in {where}."])


def everybody_warning(options: Sequence[str]) -> str:
    """What it means that @everyone has these manager roles now."""
    most = ["bot_manager"] if "bot_manager" in options else options
    may = and_list([MANAGERS_MAY[o] for o in most])
    return (
        f"{ICONS['warning']} That's everybody in this server: every member can now {may}. "
        "Undo it with `/config roles clear`."
    )


def clan_linked_text(
    name: str,
    tag: str,
    channel_mention: str | None = None,
    *,
    bot_manager: bool = True,
    before: bool = False,
    has_logs: bool = False,
) -> str:
    """Confirmation for /setup clan: what was linked (or that it was ``before``) and, while the clan
    has no logs, the next step. A clan leader who isn't a ``bot_manager`` can't set logs, so they're
    told who can."""
    default = f" Default clan for {channel_mention}." if channel_mention else ""
    linked = f"Linked **{escape_markdown(name)}** `{tag}` to this server."
    if before:
        linked = f"**{escape_markdown(name)}** is already linked to this server."
    if has_logs:
        return linked + default
    then = (
        "`/logs panel` to pick the logs you want."
        if bot_manager
        else "a bot manager can pick its logs with `/logs panel`."
    )
    return f"{linked}{default}\nNext: {then}"


def _ordered(kinds: set[str], order: dict[str, str]) -> list[str]:
    """Log or live kinds in the order the bot lists them, unknown ones last."""
    known = list(order)
    return sorted(kinds, key=lambda k: (known.index(k) if k in known else len(known), k))


def setup_list_embeds(
    rows: Sequence,
    logs: Sequence,
    live: Sequence,
    channels: Sequence,
    server_logs: Sequence,
    color,
    closed: Mapping[int, str] | None = None,
) -> list[discord.Embed]:
    """/setup list: an embed per clan with its badge beside its name (linked to it in game), its
    alias and category, the channels it's the default clan for, its logs and live messages; then
    the server's own logs. Each says what's wrong with the ``closed`` ones of its channels."""
    closed, embeds = closed or {}, []
    for r in rows:
        tag = r["clan_tag"]
        e = discord.Embed(color=color)
        e.set_author(name=f"{r['name'] or tag} ({tag})", url=clan_link(tag), icon_url=r["badge_url"] or None)
        lines = []
        meta = [
            f"Alias {chip(r['alias'])}" if r["alias"] else "",
            f"Category **{escape_markdown(r['category'])}**" if r["category"] else "",
        ]
        if any(meta):
            lines.append(SEP.join(x for x in meta if x))
        chans = [f"<#{c['channel_id']}>" for c in channels if c["clan_tag"] == tag]
        if chans:
            lines.append(f"📍 Default clan in {', '.join(chans)}")
        clan_logs = _ordered({lg["log_type"] for lg in logs if lg["clan_tag"] == tag}, CLAN_LOG_TYPES)
        if clan_logs:
            lines.append(f"📜 **{len(clan_logs)}** logs: " + ", ".join(log_field_name(k) for k in clan_logs))
        else:
            lines.append("📜 No logs yet: `/logs panel`")
        clan_live = _ordered({lv["kind"] for lv in live if lv["scope"] == tag}, LIVE_KINDS)
        if clan_live:
            lines.append("📡 Live: " + ", ".join(LIVE_KINDS.get(k, k) for k in clan_live))
        used = [lg["channel_id"] for lg in logs if lg["clan_tag"] == tag]
        used += [lv["channel_id"] for lv in live if lv["scope"] == tag]
        lines += closed_lines(closed, used)
        e.description = "\n".join(lines)[:4000]
        embeds.append(e)
    if not rows:
        embeds.append(
            discord.Embed(
                title="Server setup", description="No clans linked yet. Use `/setup clan`.", color=color
            )
        )
    if server_logs:
        kinds = {s["log_type"]: s for s in server_logs}
        lines = [
            f"{log_field_name(k, SERVER_LOG_TYPES)} → <#{kinds[k]['channel_id']}>"
            for k in _ordered(set(kinds), SERVER_LOG_TYPES)
        ]
        lines += closed_lines(closed, (s["channel_id"] for s in server_logs))
        embeds.append(discord.Embed(title="Server logs", description="\n".join(lines)[:4000], color=color))
    return embeds


def clan_label(row) -> str:
    """A linked clan in a list: its name in bold (markdown escaped) and tag; the tag alone when
    its name isn't stored yet."""
    tag = row["clan_tag"]
    return f"**{escape_markdown(row['name'])}** `{tag}`" if row["name"] else f"`{tag}`"


def alias_lines(rows: Sequence) -> list[str]:
    """/alias list rows: the alias as a chip (padded so the arrows line up), then the clan."""
    aliased = [r for r in rows if r["alias"]]
    width = max((len(r["alias"]) for r in aliased), default=0)
    return [f"{chip(r['alias'], width, right=False)} → {clan_label(r)}" for r in aliased]


def category_lines(rows: Sequence) -> list[str]:
    """/category list: each category (in bold, with its count) and its clans under it, a blank
    line between categories; clans without one last, under "Uncategorized"."""
    groups: dict[str, list[str]] = {}
    for r in rows:
        groups.setdefault(r["category"] or "", []).append(f"• {clan_label(r)}")
    order = sorted(groups, key=lambda c: (c == "", c.lower()))
    lines: list[str] = []
    for i, name in enumerate(order):
        clans = groups[name]
        title = escape_markdown(name) if name else "Uncategorized"
        lines.append(("\n" if i else "") + f"**{title}** · {len(clans)} clan{'s' if len(clans) != 1 else ''}")
        lines.extend(clans)
    return lines


async def is_clan_leader(bot, user_id: int, clan_tag: str) -> bool:
    """True if one of the user's *verified* linked accounts is Leader/Co-Leader of the clan."""
    links = await bot.db.get_links(user_id)
    verified = [r["player_tag"] for r in links if r["verified"]]
    if not verified:
        return False
    clan = await bot.coc.get_clan(clan_tag)
    for tag in verified:
        member = clan.get_member(tag)
        role = getattr(getattr(member, "role", None), "value", None)
        if role in ("leader", "coLeader"):
            return True
    return False


class Setup(BaseCog):
    setup_group = app_commands.Group(name="setup", description="Link clans to this server", guild_only=True)
    alias = app_commands.Group(name="alias", description="Short clan names", guild_only=True)
    category = app_commands.Group(name="category", description="Group clans into categories", guild_only=True)
    config = app_commands.Group(name="config", description="Bot configuration", guild_only=True)

    # ------------------------------------------------------------------ /setup

    @setup_group.command(name="clan", description="Link a clan to this server")
    @app_commands.describe(clan_tag="Clan tag", channel="Optionally make this the default clan for a channel")
    async def setup_clan(
        self,
        interaction: discord.Interaction,
        clan_tag: str,
        channel: discord.TextChannel | None = None,
    ) -> None:
        tag = parse_tag(clan_tag, "clan")
        await interaction.response.defer(ephemeral=True)
        clan = await self.coc.get_clan(tag)
        bot_manager = await has_permission(interaction, "bot")
        if not bot_manager and not await is_clan_leader(self.bot, interaction.user.id, clan.tag):
            raise app_commands.CheckFailure(
                "You need Manage Server, the Bot Manager role, or a verified Leader/Co-Leader "
                "account in that clan (`/verify`)."
            )
        before = clan.tag in await self.db.get_guild_clans(interaction.guild_id)
        has_logs = any(r["clan_tag"] == clan.tag for r in await self.db.get_clan_logs(interaction.guild_id))
        await self.db.add_guild_clan(interaction.guild_id, clan.tag)
        if channel is not None:
            await self.db.set_channel_clan(channel.id, interaction.guild_id, clan.tag)
        await self.collector.refresh_clan_now(clan.tag)
        mention = channel.mention if channel else None
        text = clan_linked_text(
            clan.name, clan.tag, mention, bot_manager=bot_manager, before=before, has_logs=has_logs
        )
        embed = ok_embed(text)
        badge = getattr(getattr(clan, "badge", None), "url", None)
        if badge:
            embed.set_thumbnail(url=badge)
        if has_logs or not bot_manager:  # logs are for bot managers: the button would only refuse them
            await interaction.followup.send(embed=embed)
            return
        view = SetUpLogs(clan.tag)
        await view.remember(interaction, await interaction.followup.send(embed=embed, view=view, wait=True))

    async def _set_up_for(self, gid: int, tag: str) -> list[str]:
        """What the server has set up for this one clan, so what stops when it's taken off."""
        db = self.db
        live = await db.fetchall("SELECT scope FROM live_messages WHERE guild_id = ?", (gid,))
        clans = await db.get_guild_clans(gid)
        boards = [autoboards.board_clans(r) or clans for r in await autoboards.guild_boards(db, gid)]
        pinging = await rosters.autoping_rosters(db)
        war_roles = await autoroles.guilds_with_war_role(db, tag)
        there = {
            "logs": any(r["clan_tag"] == tag for r in await db.get_clan_logs(gid)),
            "live messages": any(r["scope"] == tag for r in live),
            "scheduled boards": any([t for t in clans if t in shown] == [tag] for shown in boards),
            "reminders": any(tag in r["clans"].split() for r in await reminders.list_reminders(db, gid)),
            "roster pings": any((r["guild_id"], r["clan_tag"]) == (gid, tag) for r in pinging),
            "war role": any(r["guild_id"] == gid for r in war_roles),
            "CWL base layouts": (await cwl_bases.get_settings(db, gid, tag)).enabled,
        }
        return [name for name, on in there.items() if on]

    @setup_group.command(name="remove-clan", description="Unlink a clan and all its features")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def setup_remove(self, interaction: discord.Interaction, clan: str) -> None:
        tag = await resolve_clan(interaction, clan)
        row = await self.db.get_clan_row(tag)
        # Looked up before the clan is gone: the answer says what its removal ends and changes.
        stopped = await self._set_up_for(interaction.guild_id, tag)
        roles = await self.bot.get_cog("Autoroles").without_clan(interaction.guild, tag)
        await self.db.remove_guild_clan(interaction.guild_id, tag)
        label = f"**{escape_markdown(row['name'])}** `{tag}`" if row and row["name"] else f"`{tag}`"
        text = f"Unlinked {label}."
        if stopped:
            text += f" Its {and_list(stopped)} {'has' if stopped == ['war role'] else 'have'} stopped."
        await interaction.response.send_message(embed=ok_embed("\n".join([text, *roles])), ephemeral=True)
        if "CWL base layouts" in stopped:
            # Imported here: that module pulls in the bases cog and its views.
            from clashhero.cogs._cwl_base_rounds import refresh_clan_panels

            await refresh_clan_panels(self.bot, interaction.guild_id, tag)  # "won't send by itself"

    @setup_group.command(name="channel", description="Set or clear a channel's default clan")
    @app_commands.describe(clan="Leave empty to clear", channel="Defaults to this channel")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def setup_channel(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or interaction.channel
        if clan is None:
            await self.db.set_channel_clan(target.id, interaction.guild_id, None)
            msg = f"Cleared the default clan for {target.mention}."
        else:
            tag = await resolve_clan(interaction, clan)
            await self.db.set_channel_clan(target.id, interaction.guild_id, tag)
            msg = f"`{tag}` is now the default clan for {target.mention}."
        await interaction.response.send_message(embed=ok_embed(msg), ephemeral=True)

    @setup_group.command(name="list", description="Show linked clans and enabled features")
    async def setup_list(self, interaction: discord.Interaction) -> None:
        gid = interaction.guild_id
        rows = await self.db.get_guild_clan_rows(gid)
        logs = await self.db.get_clan_logs(gid)
        live = await self.db.fetchall("SELECT * FROM live_messages WHERE guild_id = ?", (gid,))
        channels = await self.db.fetchall("SELECT * FROM channel_clans WHERE guild_id = ?", (gid,))
        server_logs = await self.db.fetchall("SELECT * FROM server_logs WHERE guild_id = ?", (gid,))
        closed = await closed_channels(self.bot, [r["channel_id"] for r in (*logs, *live, *server_logs)])
        color = await guild_color(self.bot, gid)
        embeds = setup_list_embeds(rows, logs, live, channels, server_logs, color, closed)
        pages = embed_pages(embeds)
        await interaction.response.send_message(embeds=pages[0], ephemeral=True)
        for page in pages[1:]:
            await interaction.followup.send(embeds=page, ephemeral=True)

    # ------------------------------------------------------------------ /alias

    @alias.command(name="set", description="Give a clan a short alias (e.g. AH2)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def alias_set(self, interaction: discord.Interaction, clan: str, alias: str) -> None:
        tag = await resolve_clan(interaction, clan)
        alias = alias.strip()
        if not alias or " " in alias or alias.startswith("#") or len(alias) > 15:
            raise ResolveError("Aliases must be 1–15 characters, no spaces, not starting with #.")
        try:
            await self.db.set_clan_alias(interaction.guild_id, tag, alias)
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"Alias `{alias}` is already used by another clan.") from e
        await interaction.response.send_message(
            embed=ok_embed(f"`{tag}` now has the alias `{alias}`."), ephemeral=True
        )

    @alias.command(name="remove", description="Remove a clan's alias")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def alias_remove(self, interaction: discord.Interaction, clan: str) -> None:
        tag = await resolve_clan(interaction, clan)
        await self.db.set_clan_alias(interaction.guild_id, tag, None)
        await interaction.response.send_message(
            embed=ok_embed(f"Removed the alias for `{tag}`."), ephemeral=True
        )

    @alias.command(name="list", description="List clan aliases")
    async def alias_list(self, interaction: discord.Interaction) -> None:
        rows = await self.db.get_guild_clan_rows(interaction.guild_id)
        embeds = list_embeds(
            "Clan aliases",
            alias_lines(rows),
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No aliases set. Use `/alias set`.",
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    # ------------------------------------------------------------------ /category

    @category.command(name="set", description="Put a clan in a category (leave empty to clear)")
    @app_commands.describe(order="Sort order within the category (lower first)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def category_set(
        self,
        interaction: discord.Interaction,
        clan: str,
        category: app_commands.Range[str, 1, 100] | None = None,
        order: int = 0,
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        name = (category or "").strip() or None
        await self.db.set_clan_category(interaction.guild_id, tag, name, order)
        msg = (
            f"`{tag}` is now in **{escape_markdown(name)}**" if name else f"Cleared the category for `{tag}`"
        )
        await interaction.response.send_message(embed=ok_embed(msg + "."), ephemeral=True)

    @category.command(name="list", description="Show clans grouped by category")
    async def category_list(self, interaction: discord.Interaction) -> None:
        rows = await self.db.get_guild_clan_rows(interaction.guild_id)
        embeds = list_embeds(
            "Clan categories",
            category_lines(rows),
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No clans linked yet.",
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    # ------------------------------------------------------------------ /config

    @config.command(name="roles", description="Set manager roles (omit to keep; use clear to unset)")
    @app_commands.choices(
        clear=[app_commands.Choice(name=k.replace("_", " "), value=k) for k in ROLE_OPTIONS]
    )
    @manager()
    async def config_roles(
        self,
        interaction: discord.Interaction,
        bot_manager: discord.Role | None = None,
        roster_manager: discord.Role | None = None,
        links_manager: discord.Role | None = None,
        flags_manager: discord.Role | None = None,
        clear: app_commands.Choice[str] | None = None,
    ) -> None:
        gid = interaction.guild_id
        given = {
            "bot_manager": bot_manager,
            "roster_manager": roster_manager,
            "links_manager": links_manager,
            "flags_manager": flags_manager,
        }
        changed, everybody = [], []
        for opt, role in given.items():
            if role is not None:
                await self.db.set_guild_setting(gid, ROLE_OPTIONS[opt], role.id)
                name = "@everyone" if role.is_default() else role.mention
                changed.append(f"{opt.replace('_', ' ')} → {name}")
                if role.is_default() and not (clear and clear.value == opt):
                    everybody.append(opt)
        if clear is not None:
            await self.db.set_guild_setting(gid, ROLE_OPTIONS[clear.value], None)
            changed.append(f"{clear.name} cleared")
        if everybody:
            changed.append(everybody_warning(everybody))
        embed = (
            ok_embed("Manager roles updated.\n" + "\n".join(changed))
            if changed
            else fail_embed("Nothing changed. Pick a role to set, or one to clear.")
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @config.command(name="color", description="Set the embed color (hex, e.g. #FF8800)")
    @app_commands.describe(color="Hex color like #FF8800, or 'none' for ClashHero's gold")
    @manager()
    async def config_color(self, interaction: discord.Interaction, color: str) -> None:
        value = parse_color(color, "ClashHero's gold")
        await self.db.set_guild_setting(interaction.guild_id, "embed_color", value)
        embed = ok_embed(
            "Embed color is back to ClashHero's gold."
            if value is None
            else f"Embed color set to `#{value:06X}`."
        )
        embed.color = await guild_color(self.bot, interaction.guild_id)  # preview the new color
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @config.command(name="show", description="Show current bot configuration")
    async def config_show(self, interaction: discord.Interaction) -> None:
        s = await self.db.get_guild_settings(interaction.guild_id)
        embed = await make_embed(self.bot, interaction.guild_id, title="Configuration")
        for opt, col in ROLE_OPTIONS.items():
            role = f"<@&{s[col]}>" if s[col] else "—"
            if s[col] == interaction.guild_id:  # the id of @everyone is the server's
                role = "@everyone (everybody)"
            embed.add_field(name=opt.replace("_", " ").title(), value=role)
        color = s["embed_color"]
        embed.add_field(name="Embed color", value=f"#{color:06X}" if color is not None else "default")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------ /debug

    @app_commands.command(name="debug", description="Check the bot's permissions in this channel")
    @app_commands.guild_only()
    async def debug(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        me = guild.me
        channel = interaction.channel
        embed = await make_embed(self.bot, guild.id, title="Permission check")
        embed.add_field(
            name=f"In #{channel.name}" if getattr(channel, "name", None) else "In this channel",
            value=missing_permissions(channel.permissions_for(me), CHANNEL_PERMS, "the channel's settings"),
            inline=False,
        )
        embed.add_field(
            name="Server-wide",
            value=missing_permissions(
                me.guild_permissions, GUILD_PERMS, "the server's settings, under Roles"
            ),
            inline=False,
        )
        embed.add_field(
            name="Top role",
            value=f"{me.top_role.mention}\nThe bot can only manage roles below its own top role.",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Setup(bot))
