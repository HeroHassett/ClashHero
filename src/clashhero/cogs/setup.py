"""Server setup: family clans, aliases, categories, manager roles, embed color, /debug."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from itertools import chain
from typing import Any

import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    HIDDEN,
    POST_PERMISSIONS,
    BaseCog,
    ChannelOrThread,
    closed_among,
    closed_lines,
    missing_to_post,
    private_log_line,
    rights_in,
    role_problems,
    section_embeds,
    send_embeds,
    stayed_line,
)
from clashhero.cogs._info_embeds import plural
from clashhero.cogs._log_panel import SetUpLogs
from clashhero.cogs._options import NEEDED_CLAN_OPTION
from clashhero.cogs._roster_views import md_name
from clashhero.cogs._war_embeds import bold_count
from clashhero.cogs.autoboards import mark_stopped
from clashhero.cogs.logs import log_field_name
from clashhero.constants import CLAN_LOG_TYPES, LIVE_KINDS, SERVER_LOG_TYPES
from clashhero.repos import overview
from clashhero.repos.war import private_war_logs
from clashhero.services.outbox import take_down
from clashhero.utils.checks import has_permission, manager
from clashhero.utils.fmt import (
    and_list,
    bold_name_and_tag,
    clan_link,
    guild_color,
    make_embed,
    name_and_tag,
    shown_name,
)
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
    ("send_messages_in_threads", "Send Messages in Threads", "posts in threads"),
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


def all_good(n: int, what: str) -> str:
    return f"All {n} {what}s good ✅" if n > 1 else f"{n} {what} good ✅"


def missing_permissions(
    perms: discord.Permissions, wanted: Sequence[tuple[str, str, str | None]], where: str
) -> list[str]:
    """Each of ``wanted`` the bot lacks with what needs it, and ``where`` to give them; or all good."""
    missing = [
        f"{ICONS['not_done']} **{name}** ({use or 'every post'})"
        for attr, name, use in wanted
        if not getattr(perms, attr)
    ]
    if not missing:
        return ["All good ✅"]
    these = "this permission" if len(missing) == 1 else "these permissions"
    return ["Missing:", *missing, f"Give the ClashHero role {these} in {where}."]


def missing_here(perms: discord.Permissions, channel: Any) -> list[str]:
    """What the bot lacks in the channel /debug is used in. While it can't even write there, that one
    permission is all anybody can tell (see ``missing_to_post``)."""
    if closed := missing_to_post(perms, channel, embeds=False):
        return [
            "Missing:",
            f"{ICONS['not_done']} **{closed[0]}** (every post)",
            "Give the ClashHero role this permission in the channel's settings. Then run `/debug` again: "
            "without it, Discord doesn't show what else is missing.",
        ]
    rest = [p for p in CHANNEL_PERMS if p[0] not in ("view_channel", "send_messages")]
    return missing_permissions(perms, rest, "the channel's settings")


def posting_lines(
    posts: Sequence[overview.Post],
    rights: Mapping[int, tuple[Any, discord.Permissions] | None],
    *,
    say_again: bool = True,
) -> list[str]:
    """Where the bot posts: a line for each channel that is closed to some of it, with what's missing and
    what that stops, then how many are fine. ``rights``: see ``rights_in``. ``say_again=False``: that
    /debug has to be run again is said already."""
    channels: dict[int, list[overview.Post]] = {}
    for post in posts:
        channels.setdefault(post.channel_id, []).append(post)
    closed, named = [], set()
    for channel_id, there in channels.items():
        if channel_id not in rights:
            continue
        if rights[channel_id] is None:
            stopped, why = there, HIDDEN
        else:
            channel, perms = rights[channel_id]
            missing = [missing_to_post(perms, channel, embeds=p.embeds, files=p.files) for p in there]
            stopped = [p for p, names in zip(there, missing, strict=True) if names]
            names = list(dict.fromkeys(chain.from_iterable(missing)))
            if not names:
                continue
            named.update(names)
            why = f"{and_list([f'**{name}**' for name in names])} missing"
        counts = Counter(p.what for p in stopped)
        what = ", ".join(w if w.endswith("s") else plural(n, w) for w, n in counts.items())
        closed.append(f"{ICONS['not_done']} <#{channel_id}>{SEP}{why}{SEP}{what}")
    fine, unknown = len(rights) - len(closed), len(channels) - len(rights)
    if fine == len(channels):
        return [all_good(fine, "channel")]
    lines = list(closed)
    if unknown:
        lines.append(
            f"{ICONS['warning']} {plural(unknown, 'channel')} not checked: Discord didn't answer in time."
        )
    if fine:
        lines.append(f"{ICONS['done']} {plural(fine, 'more channel')} fine")
    if named:
        fix = "Give the ClashHero role what's missing in that channel's settings, or in its category's."
        if say_again and named - {POST_PERMISSIONS["embed_links"], POST_PERMISSIONS["attach_files"]}:
            fix += (
                " Then run `/debug` again: without View Channel or Send Messages, Discord doesn't show what "
                "else is missing."
            )
        lines.append(fix)
    return lines


def deleted_role_lines(guild: discord.Guild, there: overview.SetUp) -> list[str]:
    """What gives a role that isn't in Discord any more. A closed roster is left out: it takes no signups, so
    nobody misses its role."""

    def gone(row: Any) -> bool:
        return row["role_id"] is not None and guild.get_role(row["role_id"]) is None

    lines = []
    if n := sum(gone(r) for r in there.autoroles):
        gives = "gives a role that was" if n == 1 else "give roles that were"
        lines.append(f"{bold_count(n, 'autorole')} {gives} deleted in Discord. `/autorole list` shows which.")
    lines += [
        f"The roster **{md_name(r['name'])}** gives a role that was deleted in Discord. Pick another with "
        "`/roster edit`."
        for r in there.rosters
        if gone(r) and not r["closed"]
    ]
    return lines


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
    linked = f"Linked {bold_name_and_tag(name, tag)} to this server."
    if before:
        linked = f"**{escape_markdown(shown_name(name, tag))}** is already linked to this server."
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


NO_LOGS = "📜 No logs yet: `/logs panel`"
NO_REMINDERS = "🔔 No reminders yet: `/reminders create`"


def _logs_line(logs: Sequence) -> str:
    """The logs that are on; when that's most of them, the ones that are off."""
    on = _ordered({r["log_type"] for r in logs}, CLAN_LOG_TYPES)
    off = [k for k in CLAN_LOG_TYPES if k not in on]
    if not off:
        return f"📜 All {bold_count(len(on), 'log')}"
    few = len(on) < len(off)
    names = ", ".join(log_field_name(k) for k in (on if few else off))
    return f"📜 {bold_count(len(on), 'log')}{': ' if few else ', all except '}{names}"


def _live_line(live: Sequence) -> str:
    kinds = _ordered({r["kind"] for r in live}, LIVE_KINDS)
    return "📡 Live: " + ", ".join(LIVE_KINDS.get(k, k) for k in kinds) if kinds else ""


def _count_line(icon: str, rows: Sequence, word: str, rest: str = "") -> str:
    return f"{icon} {bold_count(len(rows), word)}{rest}" if rows else ""


def setup_list_embeds(
    rows: Sequence,
    there: overview.SetUp,
    channels: Sequence,
    color,
    closed: Mapping[tuple[int, bool], str] | None = None,
) -> list[discord.Embed]:
    """/setup list: an embed per clan with its badge beside its name (linked to it in game), its
    alias and category, the channels it's the default clan for and what is on for it; then what is on
    for the whole server, and the server's own logs. Each says what's wrong with its ``closed``
    channels: (channel, whether the post has embeds) -> why. How to start with logs or reminders is
    said for the clans without them, or once when no clan has any."""
    embeds = []

    def add(e: discord.Embed, lines: list[str], posts: Iterable[overview.Post]) -> None:
        places = dict.fromkeys((p.channel_id, p.embeds) for p in posts)
        why = {place[0]: closed[place] for place in places if closed and place in closed}
        e.description = "\n".join([*filter(None, lines), *closed_lines(why)])[:4000]
        embeds.append(e)

    for r in rows:
        tag = r["clan_tag"]
        its = there.of(tag)
        e = discord.Embed(color=color)
        name = name_and_tag(r["name"], tag, escape=False)
        e.set_author(name=name, url=clan_link(tag), icon_url=r["badge_url"] or None)
        meta = [
            f"Alias {chip(r['alias'])}" if r["alias"] else "",
            f"Category **{escape_markdown(r['category'])}**" if r["category"] else "",
        ]
        chans = [f"<#{c['channel_id']}>" for c in channels if c["clan_tag"] == tag]
        lines = [
            SEP.join(x for x in meta if x),
            f"📍 Default clan in {', '.join(chans)}" if chans else "",
            _logs_line(its.logs) if its.logs else NO_LOGS if there.logs else "",
            _live_line(its.live),
            _count_line("🔔", its.reminders, "reminder") or (NO_REMINDERS if there.reminders else ""),
            _count_line("📅", its.boards, "scheduled board"),
            _count_line("📋", its.rosters, "roster"),
            "🧱 CWL bases" if its.cwl_bases else "",
            "📏 Requirements" if its.requirements else "",
        ]
        add(e, lines, its.posts())
    if not rows:
        embeds.append(
            discord.Embed(
                title="Server setup", description="No clans linked yet. Use `/setup clan`.", color=color
            )
        )
    whole = replace(there.of(""), server_logs=[])
    lines = [
        NO_LOGS if rows and not there.logs else "",
        _live_line(whole.live),
        NO_REMINDERS if rows and not there.reminders else "",
        _count_line("📅", whole.boards, "scheduled board", " for all clans"),
        _count_line("🏷️", there.autoroles, "autorole"),
    ]
    if any(lines):
        add(discord.Embed(title="Whole server", color=color), lines, whole.posts())
    if there.server_logs:
        kinds = {r["log_type"]: r for r in there.server_logs}
        lines = [
            f"{log_field_name(k, SERVER_LOG_TYPES)} → <#{kinds[k]['channel_id']}>"
            for k in _ordered(set(kinds), SERVER_LOG_TYPES)
        ]
        posts = [overview.Post(r["channel_id"], "server log") for r in there.server_logs]
        add(discord.Embed(title="Server logs", color=color), lines, posts)
    return embeds


def clan_label(row) -> str:
    """A linked clan in a list."""
    return bold_name_and_tag(row["name"], row["clan_tag"])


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
    @app_commands.describe(
        clan_tag="Clan tag, e.g. #2PP0JCCL",
        channel="Make it the default clan of a channel or thread (optional)",
    )
    async def setup_clan(
        self,
        interaction: discord.Interaction,
        clan_tag: str,
        channel: ChannelOrThread | None = None,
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

    @setup_group.command(name="remove-clan", description="Unlink a clan and stop its logs and live messages")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    @app_commands.describe(clan=NEEDED_CLAN_OPTION)
    async def setup_remove(self, interaction: discord.Interaction, clan: str) -> None:
        tag = await resolve_clan(interaction, clan)
        await interaction.response.defer(ephemeral=True)
        row = await self.db.get_clan_row(tag)
        # Looked up before the clan is gone: the answer says what its removal ends and changes.
        roles = await self.bot.get_cog("Autoroles").without_clan(interaction.guild, tag)
        async with self.db.batch():  # in one step, as in delete_live_message
            there = await overview.set_up(self.db, interaction.guild_id)
            await self.db.remove_guild_clan(interaction.guild_id, tag)
        stopped, live = there.ends_with(tag), there.of(tag).live
        stayed = await take_down(self.bot, live)
        deleted = any(r["message_id"] for r in live) and not stayed
        if deleted:
            stopped.remove("live messages")
        text = f"Unlinked {bold_name_and_tag(row['name'] if row else None, tag)}."
        if stopped:
            text += f" Its {and_list(stopped)} {'has' if stopped == ['war role'] else 'have'} stopped."
        if deleted:
            text += f" Its live {'message is' if len(live) == 1 else 'messages are'} deleted."
        lines = filter(None, [text, stayed_line(stayed), *roles])
        await interaction.followup.send(embed=ok_embed("\n".join(lines)))
        if "CWL bases" in stopped:
            # Imported here: that module pulls in the bases cog and its views.
            from clashhero.cogs._cwl_base_rounds import refresh_clan_panels

            await refresh_clan_panels(self.bot, interaction.guild_id, tag)  # "no auto-send"
        if "scheduled boards" in stopped:
            await mark_stopped(self.bot, interaction.guild_id, tag)

    @setup_group.command(name="channel", description="Set or clear a channel's default clan")
    @app_commands.describe(
        clan="The channel's default clan (leave empty to clear it)",
        channel="Which channel or thread (default: this one)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def setup_channel(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        channel: ChannelOrThread | None = None,
    ) -> None:
        target = channel or interaction.channel
        if clan is None:
            await self.db.set_channel_clan(target.id, interaction.guild_id, None)
            msg = f"Cleared the default clan for {target.mention}."
            parent = target.parent_id if isinstance(target, discord.Thread) else None
            if parent and (tag := await self.db.get_channel_clan(parent)):
                msg += f" Commands there use the one of <#{parent}> now: `{tag}`."
        else:
            tag = await resolve_clan(interaction, clan)
            await self.db.set_channel_clan(target.id, interaction.guild_id, tag)
            msg = f"`{tag}` is now the default clan for {target.mention}."
        await interaction.response.send_message(embed=ok_embed(msg), ephemeral=True)

    @setup_group.command(name="list", description="Show linked clans and enabled features")
    async def setup_list(self, interaction: discord.Interaction) -> None:
        gid = interaction.guild_id
        rows = await self.db.get_guild_clan_rows(gid)
        there = await overview.set_up(self.db, gid)
        channels = await self.db.fetchall("SELECT * FROM channel_clans WHERE guild_id = ?", (gid,))
        rights = await rights_in(self.bot, [p.channel_id for p in there.posts()])
        closed = {
            (channel, embeds): why
            for embeds in (True, False)
            for channel, why in closed_among(rights, embeds=embeds).items()
        }
        color = await guild_color(self.bot, gid)
        await send_embeds(
            interaction, setup_list_embeds(rows, there, channels, color, closed), ephemeral=True
        )

    # ------------------------------------------------------------------ /alias

    @alias.command(name="set", description="Give a clan a short alias (e.g. AH2)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        alias="Short name, 1-15 characters without spaces, e.g. AH2",
    )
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
    @app_commands.describe(clan=NEEDED_CLAN_OPTION)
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
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        category="Name of the category (leave empty to take the clan out)",
        order="Sort order within the category, lower first (default: 0)",
    )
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

    @config.command(name="roles", description="Choose which roles manage the bot, rosters, links and flags")
    @app_commands.choices(
        clear=[app_commands.Choice(name=k.replace("_", " "), value=k) for k in ROLE_OPTIONS]
    )
    @manager()
    @app_commands.describe(
        bot_manager="Role that can change everything in the bot (default: no change)",
        roster_manager="Role that can manage rosters (default: no change)",
        links_manager="Role that can link and unlink accounts for others (default: no change)",
        flags_manager="Role that can give and delete bans and strikes (default: no change)",
        clear="Take this permission away from the role that has it now (optional)",
    )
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

    @config.command(
        name="color", description="Set the color of ClashHero's posts in this server, e.g. #FF8800"
    )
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

    @config.command(name="show", description="Show this server's manager roles and color")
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

    @app_commands.command(
        name="debug", description="Check the bot's permissions here and everywhere it posts"
    )
    @app_commands.guild_only()
    async def debug(self, interaction: discord.Interaction) -> None:
        guild, me, channel = interaction.guild, interaction.guild.me, interaction.channel
        here = channel.permissions_for(me)
        sections = [
            (
                f"In #{channel.name}" if getattr(channel, "name", None) else "In this channel",
                missing_here(here, channel),
            ),
            (
                "Server-wide",
                missing_permissions(me.guild_permissions, GUILD_PERMS, "the server's settings, under Roles"),
            ),
        ]
        if await has_permission(interaction):
            can_write = not missing_to_post(here, channel, embeds=False)
            sections += await self._everywhere(guild, say_again=can_write)
        else:  # the channels may be private, so members only see what the bot can do here
            top = f"{me.top_role.mention}\nThe bot can only manage roles below its own top role."
            sections.append(("Top role", [top]))
        color = await guild_color(self.bot, guild.id)
        embeds = section_embeds("Permission check", sections, color=color)
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    async def _everywhere(self, guild: discord.Guild, *, say_again: bool) -> list[tuple[str, list[str]]]:
        """The parts of /debug on all channels the bot posts in and all roles it gives, for managers."""
        there = await overview.set_up(self.db, guild.id)
        posts = there.posts() + await overview.other_posts(self.db, guild.id, datetime.now(UTC))
        out = []
        if posts:
            rights = await rights_in(self.bot, [p.channel_id for p in posts])
            out.append(("Where ClashHero posts", posting_lines(posts, rights, say_again=say_again)))
        ids = {r["role_id"] for r in (*there.autoroles, *there.rosters)} - {None}
        roles = [role for i in sorted(ids) if (role := guild.get_role(i))]
        if guild.me.guild_permissions.manage_roles:  # else that's what is missing server-wide
            problems = [*deleted_role_lines(guild, there), *role_problems(guild, roles)]
            if problems or roles:
                lines = [f"{ICONS['not_done']} {line}" for line in problems]
                out.append(("Roles it gives", lines or [all_good(len(roles), "role")]))
        clans = await self.db.get_guild_clan_rows(guild.id)
        private = await private_war_logs(self.db, [r["clan_tag"] for r in clans])
        names = [
            escape_markdown(shown_name(r["name"], r["clan_tag"])) for r in clans if r["clan_tag"] in private
        ]
        if names:
            out.append(("Clan Wars", [f"{ICONS['warning']} {private_log_line(names)}"]))
        return out


async def setup(bot) -> None:
    await bot.add_cog(Setup(bot))
