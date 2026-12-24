"""Autoroles (clan role, TH, BH, league, trophy bands, family, war lineup) and nicknames.

Desired roles are computed from linked accounts + collected player data by pure functions in
``repos.autoroles``; this cog applies the diff to Discord members. A DB-only loop re-syncs every
10 minutes for servers with auto-update on, and a member is synced immediately when they link, or
when the clan read sees their account join or leave a clan or change rank there. War roles follow
war state events instead of the loop.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    BaseCog,
    check_can_give,
    keep_running,
    role_problems,
    section_embeds,
    send_embeds,
)
from clashhero.cogs._log_embeds import arrow
from clashhero.constants import MAX_TOWN_HALL, ROLE_RANK
from clashhero.events import MemberJoined, MemberLeft, RoleChanged, WarStateChanged
from clashhero.repos import autoroles as repo
from clashhero.repos.autoroles import Account, Mapping
from clashhero.services.emojis import EMOJIS
from clashhero.utils.checks import manager, require
from clashhero.utils.fmt import and_list, guild_color, make_embed, role_name
from clashhero.utils.ranked import LEAGUE_TIERS
from clashhero.utils.resolve import ResolveError, clan_autocomplete, resolve_clan
from clashhero.utils.style import ICONS, SEP, fail_embed, ok_embed

log = logging.getLogger(__name__)

KIND_CHOICES = [
    app_commands.Choice(name=n, value=v)
    for n, v in [
        ("Clan roles", "clan_role"),
        ("Town Hall", "town_hall"),
        ("Builder Hall", "builder_hall"),
        ("Leagues", "league"),
        ("Legend trophy bands", "trophy_band"),
        ("Builder leagues", "builder_league"),
        ("Family", "family"),
        ("War lineup", "war"),
    ]
]
KIND_LABEL = {c.value: c.name for c in KIND_CHOICES}
DEFAULT_LEAGUES = list(LEAGUE_TIERS)  # ranked tiers, from utils/ranked.py

NO_AUTOROLES = "No autoroles yet. Start with `/autorole clan-roles` or `/autorole town-hall`."
NO_NICKNAMES = "I need the Manage Nicknames permission to set nicknames."
REFRESH = "`/autorole refresh everyone:True`"  # without the option it updates only who runs it

FAMILY_LABELS = {
    "family": "Family",
    "exclusive": "Family only (every account)",
    "guest": "Guest",
    "verified": "Verified",
    "linked": "Account linked",
    "leaders": "Family leaders",
}


def _onoff(value) -> str:
    return "✅" if value else "❌"


def settings_text(s) -> str:
    """The Settings field of /autorole list: one setting a line."""
    return "\n".join(
        (
            f"{_onoff(s['auto_update'])} Auto update",
            f"{ICONS['time']} Removal delay **{s['removal_delay_hours']}h**",
            f"{_onoff(s['allow_not_linked'])} Allow not linked",
            f"{_onoff(s['allow_non_family'])} Non-family accounts count",
            f"{_onoff(s['only_verified_clan_roles'])} Verified-only clan and family leader roles",
        )
    )


def when_lost(s) -> str:
    """When the update takes a role from people who no longer should have it, by the server's settings."""
    hours = s["removal_delay_hours"]
    if s["auto_update"]:
        return f"after **{hours}h**" if hours else "within 10 minutes"
    if hours:  # the first one only notes the time
        return f"when you run {REFRESH} twice, at least **{hours}h** apart"
    return f"at the next {REFRESH}"


def sync_text(added: int, removed: int, who: str | None = None, nick_changed: bool = False) -> str:
    """``Roles synced for @user.`` then ``▲ **2** added · ▼ **1** removed · nickname updated``
    (green and red arrows)."""
    parts = [f"{arrow('up')} **{added}** added", f"{arrow('down')} **{removed}** removed"]
    if nick_changed:
        parts.append("nickname updated")
    return (f"Roles synced for {who}." if who else "Roles synced.") + "\n" + SEP.join(parts)


def _league_title(key: str) -> str:
    """A stored (lowercased) league name as shown in game: ``crystal league ii`` -> ``Crystal League II``."""
    return " ".join(w.upper() if set(w) <= set("ivx") else w.capitalize() for w in key.split())


def th_label(level: int, prefix: str = "TH") -> str:
    """``<th16>**16**`` with the Town Hall icon, else ``TH **16**``."""
    icon = EMOJIS.town_hall(level) if prefix == "TH" else ""
    return f"{icon}**{level}**" if icon else f"{prefix} **{level}**"


def mapping_line(m: Mapping, clan_names: dict[str, str], removed: Collection[str] = frozenset()) -> str:
    """One /autorole list row: what gives the role (with its game icon) → the role. A clan the
    server ``removed`` is marked: its roles aren't given any more."""
    name = clan_names.get(m.scope)
    clan = f"**{escape_markdown(name) if name and name != m.scope else m.scope}**" if m.scope else ""
    if m.scope in removed:
        clan += " (removed)"
    if m.kind in ("town_hall", "builder_hall") and m.key.isdigit():
        label = th_label(int(m.key), "TH" if m.kind == "town_hall" else "BH")
    elif m.kind == "league":
        label = " ".join(x for x in (EMOJIS.league(_league_title(m.key)), f"**{_league_title(m.key)}**") if x)
    elif m.kind == "builder_league":
        label = f"**{_league_title(m.key)}**"
    elif m.kind == "trophy_band" and (band := repo.parse_band(m.key)):
        label = f"{ICONS['trophy']} **{band[0]:,}–{band[1]:,}**"
    elif m.kind == "family":
        label = f"**{FAMILY_LABELS.get(m.key, m.key)}**"
    elif m.kind == "clan_role":
        label = f"{clan}{SEP}{'Everyone' if m.key == 'everyone' else role_name(m.key)}"
    elif m.kind == "war":
        label = f"{ICONS['war']} {clan}"
    else:
        label = " ".join(x for x in (clan, m.key) if x)
    return f"{label} → <@&{m.role_id}>"


def _mapping_order(m: Mapping) -> tuple[str, int, str]:
    """Highest first for levels and trophy bands; clan roles by clan, then rank."""
    if m.key.isdigit():
        rank = -int(m.key)
    elif band := repo.parse_band(m.key):
        rank = -band[0]
    elif m.kind == "clan_role":
        rank = -ROLE_RANK.get(m.key, 0)
    elif m.kind == "family" and m.key in FAMILY_LABELS:
        rank = list(FAMILY_LABELS).index(m.key)
    else:
        rank = 0
    return (m.scope, rank, m.key)


def list_sections(
    mappings: list[Mapping], clan_names: dict[str, str], settings, removed: Collection[str] = frozenset()
) -> list[tuple[str, list[str]]]:
    """/autorole list: each kind's mappings (every one of them; a long kind goes on in more
    fields and embeds), then the settings."""
    groups: dict[str, list[Mapping]] = {}
    for m in mappings:
        groups.setdefault(m.kind, []).append(m)
    sections = [
        (
            f"{KIND_LABEL.get(kind, kind)} ({len(maps)})",
            [mapping_line(m, clan_names, removed) for m in sorted(maps, key=_mapping_order)],
        )
        for kind, maps in groups.items()
    ]
    return [*sections, ("Settings", settings_text(settings).split("\n"))]


@dataclass
class GuildContext:
    mappings: list[Mapping]
    managed: set[int]
    settings: object
    family: dict[str, object]  # clan_tag -> guild_clans row (name, alias)


@dataclass
class SyncResult:
    added: int = 0
    removed: int = 0
    nick_changed: bool = False
    refused: int = 0  # people Discord refused a change for


def refresh_embed(r: SyncResult, who: str | None, notes: list[str]) -> discord.Embed:
    """/autorole refresh's answer for ``who`` (None: everyone), then the ``notes``: a cross when
    Discord refused the one person's change, or everybody's."""
    changed = r.added or r.removed or r.nick_changed
    synced = sync_text(r.added, r.removed, who or "everyone", r.nick_changed and who is not None)
    if not r.refused:
        return ok_embed("\n".join([synced, *notes]))
    people = f"**{r.refused}** {'person' if r.refused == 1 else 'people'}"
    refused = f"Discord refused the change for {who or people}. Try again in a few minutes."
    if who is None and changed:
        return ok_embed("\n".join([synced, f"{ICONS['warning']} {refused}", *notes]))
    counts = synced.split("\n")[1:] if changed else []
    return fail_embed("\n".join([refused, *counts, *notes]))


class Autoroles(BaseCog):
    autorole = app_commands.Group(
        name="autorole", description="Automatic Discord roles from Clash data", guild_only=True
    )
    nickname = app_commands.Group(
        name="nickname", description="Automatic nicknames from Clash data", guild_only=True
    )

    async def cog_load(self) -> None:
        self.sync_loop.start()

    async def cog_unload(self) -> None:
        self.sync_loop.cancel()

    # ------------------------------------------------------------------ sync engine

    async def context(self, guild_id: int) -> GuildContext:
        mappings = [Mapping.from_row(r) for r in await repo.get_mappings(self.db, guild_id)]
        family = {r["clan_tag"]: r for r in await self.db.get_guild_clan_rows(guild_id)}
        return GuildContext(
            mappings=mappings,
            managed=repo.managed_roles(mappings),
            settings=await repo.get_settings(self.db, guild_id),
            family=family,
        )

    def _assignable(self, guild: discord.Guild, role_ids: set[int]) -> list[discord.Role]:
        roles = [role for rid in role_ids if (role := guild.get_role(rid)) is not None]
        return [role for role in roles if not role_problems(guild, [role])]

    def _blocked(self, guild: discord.Guild, ctx: GuildContext) -> list[str]:
        """What keeps the bot from giving roles that are set up, for the answers of /autorole
        list and refresh: a role may have been moved above the bot's own since."""
        roles = [role for m in ctx.mappings if (role := guild.get_role(m.role_id)) is not None]
        return [f"{ICONS['warning']} {line}" for line in role_problems(guild, roles)]

    def _refresh_notes(self, guild: discord.Guild, ctx: GuildContext) -> list[str]:
        """What the bot can't do at all, below the result of /autorole refresh."""
        notes = self._blocked(guild, ctx)
        if ctx.settings["nick_enabled"] and not guild.me.guild_permissions.manage_nicknames:
            notes.append(f"{ICONS['warning']} {NO_NICKNAMES}")
        return notes

    def nickname_for(self, member: discord.Member, accounts: list[Account], ctx: GuildContext) -> str | None:
        s = ctx.settings
        if not s["nick_enabled"]:
            return None
        account, is_family = repo.pick_account(accounts, set(ctx.family), s["nick_preference"])
        if account is None:
            return None
        fmt = s["family_format"] if is_family else s["non_family_format"]
        if not fmt:
            return None
        clan = ctx.family.get(account.clan_tag or "") if is_family else None
        return repo.format_nickname(
            fmt,
            name=account.name,
            th=account.town_hall,
            role=account.clan_role if is_family else None,
            alias=clan["alias"] if clan else None,
            clan=clan["name"] if clan else None,
            discord=member.global_name or member.name,
        )

    @staticmethod
    def _desired(accounts: list[Account], clans: set[str], ctx: GuildContext) -> set[int]:
        return repo.desired_roles(
            accounts,
            clans,
            ctx.mappings,
            only_verified_clan_roles=bool(ctx.settings["only_verified_clan_roles"]),
            allow_non_family=bool(ctx.settings["allow_non_family"]),
        )

    async def sync_member(
        self, member: discord.Member, ctx: GuildContext, accounts: list[Account]
    ) -> SyncResult:
        result = SyncResult()
        if member.bot:
            return result
        s = ctx.settings
        guild = member.guild
        if not accounts and s["allow_not_linked"]:
            return result
        desired = self._desired(accounts, set(ctx.family), ctx)
        current = {r.id for r in member.roles}
        to_add, to_remove = repo.role_diff(current, desired, ctx.managed)
        await repo.cancel_removals(self.db, guild.id, member.id, desired)
        delay = s["removal_delay_hours"] or 0
        if to_remove and delay:
            now = datetime.now(UTC)
            for rid in to_remove:
                await repo.schedule_removal(
                    self.db, guild.id, member.id, rid, (now + timedelta(hours=delay)).isoformat()
                )
            to_remove = to_remove & await repo.due_removals(self.db, guild.id, member.id, now.isoformat())
        try:  # one role at a time, so that the ones Discord took before it refused are counted
            for role in self._assignable(guild, to_add):
                await member.add_roles(role, reason="ClashHero autoroles")
                result.added += 1
            for role in self._assignable(guild, to_remove):
                await member.remove_roles(role, reason="ClashHero autoroles")
                result.removed += 1
                await repo.clear_removal(self.db, guild.id, member.id, role.id)
        except discord.HTTPException as e:  # one member's trouble mustn't stop the others
            log.info("Couldn't change the roles of member %s in server %s: %s", member.id, guild.id, e)
            result.refused = 1
        may_rename = guild.me.guild_permissions.manage_nicknames
        nick = self.nickname_for(member, accounts, ctx) if may_rename else None
        if nick and nick != member.nick and member.id != guild.owner_id:
            if member.top_role < guild.me.top_role:
                try:
                    await member.edit(nick=nick, reason="ClashHero nickname")
                    result.nick_changed = True
                except discord.HTTPException as e:
                    log.info(
                        "Couldn't set the nickname of member %s in server %s: %s", member.id, guild.id, e
                    )
                    result.refused = 1
        return result

    async def sync_guild(self, guild: discord.Guild) -> SyncResult:
        ctx = await self.context(guild.id)
        total = SyncResult()
        if not ctx.mappings and not ctx.settings["nick_enabled"]:
            return total
        accounts = await repo.accounts_by_user(self.db)
        for member in guild.members:
            holds_managed = any(r.id in ctx.managed for r in member.roles)
            if member.id not in accounts and not holds_managed:
                continue
            r = await self.sync_member(member, ctx, accounts.get(member.id, []))
            total.added += r.added
            total.removed += r.removed
            total.nick_changed |= r.nick_changed
            total.refused += r.refused
        return total

    async def without_clan(self, guild: discord.Guild, clan_tag: str) -> list[str]:
        """What taking the clan off the server will do to people's roles, for the answer of /setup
        remove-clan: the next update takes the ones they have through it, but its war role stays
        with whoever has it, since only the clan's own wars take that one."""
        ctx = await self.context(guild.id)
        accounts = await repo.accounts_by_user(self.db)
        clans = set(ctx.family)
        rest = clans - {clan_tag}
        managed = {r.id for r in self._assignable(guild, ctx.managed)}

        def loses(member: discord.Member) -> bool:
            theirs = accounts.get(member.id, [])
            lost = self._desired(theirs, clans, ctx) - self._desired(theirs, rest, ctx)
            return any(r.id in lost and r.id in managed for r in member.roles)

        lines = []
        if n := sum(loses(m) for m in guild.members if not m.bot):
            who = f"**{n}** {'person loses' if n == 1 else 'people lose'}"
            lines.append(f"{who} the roles they have through it {when_lost(ctx.settings)}.")
        war_roles = {m.scope: m.role_id for m in ctx.mappings if m.kind == "war"}
        role = guild.get_role(war_roles.get(clan_tag, 0))
        # The next update, or the next war of another clan, looks after a role that they use too.
        if role and role.id not in ctx.managed | {war_roles[t] for t in rest if t in war_roles}:
            if n := sum(not m.bot for m in role.members):
                who = f"**{n}** {'person keeps' if n == 1 else 'people keep'}"
                lines.append(f"{who} {role.mention} until you remove it.")
        return [f"{ICONS['warning']} {line}" for line in lines]

    @keep_running
    @tasks.loop(minutes=10)
    async def sync_loop(self) -> None:
        for guild in self.bot.guilds:
            try:
                settings = await repo.get_settings(self.db, guild.id)
                if settings["auto_update"]:
                    await self.sync_guild(guild)
            except Exception:
                log.exception("Autorole sync failed for guild %s", guild.id)

    @sync_loop.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_clashhero_account_linked(self, guild_id: int, user_id: int, player_tag: str):
        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is None:
            return
        ctx = await self.context(guild_id)
        accounts = (await repo.accounts_by_user(self.db, [user_id])).get(user_id, [])
        await self.sync_member(member, ctx, accounts)

    async def sync_player(self, player_tag: str) -> None:
        """Re-apply roles and nicknames now for whoever linked ``player_tag``, in every server that
        keeps them up to date, instead of at the next 10-minute sync. The clan read stores the
        player's new clan and rank before it announces the change, so the roles follow it."""
        user_ids = await repo.linked_users(self.db, player_tag)
        if not user_ids:
            return
        accounts = await repo.accounts_by_user(self.db, user_ids)
        for guild in self.bot.guilds:
            members = [m for uid in user_ids if (m := guild.get_member(uid)) is not None]
            if not members:
                continue
            try:
                ctx = await self.context(guild.id)
                if not ctx.settings["auto_update"] or (not ctx.mappings and not ctx.settings["nick_enabled"]):
                    continue
                for member in members:
                    await self.sync_member(member, ctx, accounts.get(member.id, []))
            except Exception:  # one server's trouble mustn't stop the others
                log.exception("Autorole update for %s failed in guild %s", player_tag, guild.id)

    @commands.Cog.listener()
    async def on_clash_member_join(self, event: MemberJoined) -> None:
        await self.sync_player(event.member.tag)

    @commands.Cog.listener()
    async def on_clash_member_leave(self, event: MemberLeft) -> None:
        await self.sync_player(event.member.tag)

    @commands.Cog.listener()
    async def on_clash_role_change(self, event: RoleChanged) -> None:
        await self.sync_player(event.player_tag)

    @commands.Cog.listener()
    async def on_clash_war_state(self, event: WarStateChanged) -> None:
        rows = await repo.guilds_with_war_role(self.db, event.clan_tag)
        if not rows:
            return
        # Only the clan's latest war decides: an earlier war's end found late (the bot missed it) must
        # not take the role from the lineup of the war on now.
        latest = await self.db.fetchval(
            "SELECT id FROM wars WHERE clan_tag = ? ORDER BY preparation_start DESC LIMIT 1",
            (event.clan_tag,),
        )
        if latest is not None and latest != event.war["id"]:
            return
        in_war = event.new_state in ("preparation", "inWar")
        lineup_users: set[int] = set()
        if in_war:
            tags = await self.db.fetchall(
                "SELECT player_tag FROM war_members WHERE war_id = ? AND is_opponent = 0",
                (event.war["id"],),
            )
            lineup_users = set((await self.db.links_for_tags(r["player_tag"] for r in tags)).values())
        for row in rows:
            guild = self.bot.get_guild(row["guild_id"])
            role = guild.get_role(row["role_id"]) if guild else None
            if role is None or role_problems(guild, [role]):
                continue
            changes = [(m, m.remove_roles) for m in role.members if m.id not in lineup_users]
            lineup = [m for uid in lineup_users if (m := guild.get_member(uid)) is not None]
            changes += [(m, m.add_roles) for m in lineup if role not in m.roles]
            for member, change in changes:
                try:
                    await change(role, reason="ClashHero war role")
                except discord.HTTPException as e:  # one member's trouble mustn't stop the others
                    log.info(
                        "Couldn't change the war role of member %s in server %s: %s", member.id, guild.id, e
                    )

    # ------------------------------------------------------------------ /autorole config

    async def _set(self, interaction, kind, scope, key, role) -> None:
        await repo.set_mapping(self.db, interaction.guild_id, kind, scope, key, role.id if role else None)

    async def _losing(self, interaction: discord.Interaction, *roles: discord.Role | None) -> str:
        """A warning line when people without a linked account have one of the roles just set up:
        the next update takes it from them, unless the server lets them keep theirs."""
        settings = await repo.get_settings(self.db, interaction.guild_id)
        if settings["allow_not_linked"]:
            return ""
        linked = await repo.users_with_links(self.db)
        who = []
        for role in dict.fromkeys(r for r in roles if r is not None):
            n = sum(not m.bot and m.id not in linked for m in role.members)
            if n:
                who.append(f"**{n}** {'person has' if n == 1 else 'people have'} {role.mention}")
        if not who:
            return ""
        return (
            f"\n{ICONS['warning']} {and_list(who)} without a linked account. "
            f"They lose it {when_lost(settings)}. "
            "To let them keep it, run `/autorole config allow_not_linked:True`."
        )

    @autorole.command(name="clan-roles", description="Roles by in-game clan role")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(
        everyone="Given to every member of the clan",
        only_verified="Only give clan and family leader roles for verified accounts (server-wide setting)",
    )
    @manager()
    async def clan_roles(
        self,
        interaction: discord.Interaction,
        clan: str,
        leader: discord.Role | None = None,
        co_leader: discord.Role | None = None,
        elder: discord.Role | None = None,
        member: discord.Role | None = None,
        everyone: discord.Role | None = None,
        only_verified: bool | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        given = {
            "leader": leader,
            "coLeader": co_leader,
            "admin": elder,
            "member": member,
            "everyone": everyone,
        }
        check_can_give(interaction, *given.values())
        for key, role in given.items():
            if role is not None:
                await self._set(interaction, "clan_role", tag, key, role)
        if only_verified is not None:
            await repo.update_settings(
                self.db, interaction.guild_id, only_verified_clan_roles=int(only_verified)
            )
        if (await repo.get_settings(self.db, interaction.guild_id))["auto_update"]:
            when = f"Roles update by themselves every 10 minutes; {REFRESH} does it now."
        else:
            when = f"Auto update is off: run {REFRESH} to apply them."
        await interaction.response.send_message(
            embed=ok_embed(
                f"Clan roles updated for {await self._clan_label(tag)}. {when}"
                + await self._losing(interaction, *given.values())
            ),
            ephemeral=True,
        )

    async def _clan_label(self, tag: str) -> str:
        """``**Clan** `#TAG```, or just the tag when the clan isn't stored yet."""
        row = await self.db.get_clan_row(tag)
        return f"**{escape_markdown(row['name'])}** `{tag}`" if row and row["name"] else f"`{tag}`"

    @autorole.command(name="town-hall", description="Role for a Town Hall level (omit role to remove)")
    @manager()
    async def town_hall(
        self,
        interaction: discord.Interaction,
        level: app_commands.Range[int, 1, MAX_TOWN_HALL],
        role: discord.Role | None = None,
    ) -> None:
        check_can_give(interaction, role)
        await self._set(interaction, "town_hall", "", str(level), role)
        await interaction.response.send_message(
            embed=ok_embed(
                f"{th_label(level)} → {role.mention if role else 'removed'}."
                + await self._losing(interaction, role)
            ),
            ephemeral=True,
        )

    @autorole.command(name="builder-hall", description="Role for a Builder Hall level")
    @manager()
    async def builder_hall(
        self,
        interaction: discord.Interaction,
        level: app_commands.Range[int, 1, 15],
        role: discord.Role | None = None,
    ) -> None:
        check_can_give(interaction, role)
        await self._set(interaction, "builder_hall", "", str(level), role)
        await interaction.response.send_message(
            embed=ok_embed(
                f"BH{level} → {role.mention if role else 'removed'}." + await self._losing(interaction, role)
            ),
            ephemeral=True,
        )

    async def _league_autocomplete(self, interaction, current: str):
        rows = await self.db.fetchall("SELECT DISTINCT league FROM players WHERE league IS NOT NULL")
        names = sorted({r["league"] for r in rows} | set(DEFAULT_LEAGUES))
        return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]

    async def _builder_league_autocomplete(self, interaction, current: str):
        rows = await self.db.fetchall(
            "SELECT DISTINCT builder_league FROM players WHERE builder_league IS NOT NULL"
        )
        names = sorted(r["builder_league"] for r in rows)
        return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]

    @autorole.command(name="leagues", description="Role for a league, or a Legend trophy band")
    @app_commands.describe(
        league="League name (exact)",
        min_trophies="With max_trophies: a Legend trophy band instead of a league",
    )
    @app_commands.autocomplete(league=_league_autocomplete)
    @manager()
    async def leagues(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
        league: app_commands.Range[str, 1, 100] | None = None,
        min_trophies: int | None = None,
        max_trophies: int | None = None,
    ) -> None:
        check_can_give(interaction, role)
        if min_trophies is not None and max_trophies is not None:
            if min_trophies > max_trophies:
                raise ResolveError("min_trophies must be ≤ max_trophies.")
            key = f"{min_trophies}-{max_trophies}"
            await self._set(interaction, "trophy_band", "", key, role)
            label = f"Legend {key} trophies"
        elif league:
            await self._set(interaction, "league", "", league.strip().lower(), role)
            label = league
        else:
            raise ResolveError("Give a league, or both min_trophies and max_trophies.")
        await interaction.response.send_message(
            embed=ok_embed(
                f"{label} → {role.mention if role else 'removed'}." + await self._losing(interaction, role)
            ),
            ephemeral=True,
        )

    @autorole.command(name="builder-leagues", description="Role for a Builder Base league")
    @app_commands.autocomplete(league=_builder_league_autocomplete)
    @manager()
    async def builder_leagues(
        self,
        interaction: discord.Interaction,
        league: app_commands.Range[str, 1, 100],
        role: discord.Role | None = None,
    ) -> None:
        check_can_give(interaction, role)
        await self._set(interaction, "builder_league", "", league.strip().lower(), role)
        await interaction.response.send_message(
            embed=ok_embed(
                f"{league} → {role.mention if role else 'removed'}." + await self._losing(interaction, role)
            ),
            ephemeral=True,
        )

    @autorole.command(name="family", description="Family / guest / verified / linked / leader roles")
    @app_commands.describe(
        family_role="Any linked account is in a family clan",
        exclusive_family_role="All linked accounts are in family clans",
        guest_role="Linked, but no account in a family clan",
        verified_role="At least one verified account",
        account_linked_role="At least one linked account",
        family_leaders_role="Leader/Co-Leader of a family clan",
    )
    @manager()
    async def family(
        self,
        interaction: discord.Interaction,
        family_role: discord.Role | None = None,
        exclusive_family_role: discord.Role | None = None,
        guest_role: discord.Role | None = None,
        verified_role: discord.Role | None = None,
        account_linked_role: discord.Role | None = None,
        family_leaders_role: discord.Role | None = None,
    ) -> None:
        given = {
            "family": family_role,
            "exclusive": exclusive_family_role,
            "guest": guest_role,
            "verified": verified_role,
            "linked": account_linked_role,
            "leaders": family_leaders_role,
        }
        check_can_give(interaction, *given.values())
        changed = [k for k, r in given.items() if r is not None]
        for k in changed:
            await self._set(interaction, "family", "", k, given[k])
        await interaction.response.send_message(
            embed=ok_embed(
                f"Family roles updated: {', '.join(changed)}."
                + await self._losing(interaction, *given.values())
            )
            if changed
            else fail_embed("Nothing changed. Pick at least one role."),
            ephemeral=True,
        )

    @autorole.command(name="wars", description="Role for a clan's war lineup while the war runs")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def wars(
        self, interaction: discord.Interaction, clan: str, role: discord.Role | None = None
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        check_can_give(interaction, role)
        await self._set(interaction, "war", tag, "war", role)
        text = f"War role for {await self._clan_label(tag)} → {role.mention if role else 'removed'}."
        if role:
            text += f" People with {role.mention} who aren't in the lineup lose it when the next war starts."
        await interaction.response.send_message(embed=ok_embed(text), ephemeral=True)

    @autorole.command(name="list", description="Show autorole configuration")
    async def list_(self, interaction: discord.Interaction) -> None:
        ctx = await self.context(interaction.guild_id)
        clan_names = {t: r["name"] or r["alias"] or t for t, r in ctx.family.items()}
        removed = {m.scope for m in ctx.mappings if m.scope} - clan_names.keys()
        for tag in removed:
            clan = await self.db.get_clan_row(tag)
            clan_names[tag] = clan["name"] if clan else tag
        blocked = "\n".join(self._blocked(interaction.guild, ctx)) or None
        embeds = section_embeds(
            "Autoroles",
            list_sections(ctx.mappings, clan_names, ctx.settings, removed),
            color=await guild_color(self.bot, interaction.guild_id),
            description=blocked if ctx.mappings else NO_AUTOROLES,
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    @autorole.command(name="disable", description="Remove all autoroles of a type")
    @app_commands.choices(kind=KIND_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    async def disable(
        self,
        interaction: discord.Interaction,
        kind: app_commands.Choice[str],
        clan: str | None = None,
    ) -> None:
        scope = await resolve_clan(interaction, clan) if clan else None
        n = await repo.delete_kind(self.db, interaction.guild_id, kind.value, scope)
        await interaction.response.send_message(
            embed=ok_embed(
                f"Removed **{n}** {kind.name.lower()} mapping(s). Existing roles stay until you remove them."
            ),
            ephemeral=True,
        )

    @autorole.command(name="refresh", description="Re-apply roles and nicknames now")
    @app_commands.describe(
        user="One user (default: you)", everyone="Everybody in the server instead (Bot Manager)"
    )
    async def refresh(
        self, interaction: discord.Interaction, user: discord.Member | None = None, everyone: bool = False
    ) -> None:
        target = user or interaction.user
        if everyone:
            await require(interaction, "bot")
        elif target.id != interaction.user.id:
            await require(interaction, "links")
        ctx = await self.context(interaction.guild_id)
        if not ctx.mappings and not ctx.settings["nick_enabled"]:  # "0 added" would look like it worked
            raise ResolveError(NO_AUTOROLES)
        await interaction.response.defer(ephemeral=True)
        if everyone:
            r = await self.sync_guild(interaction.guild)
        else:
            accounts = (await repo.accounts_by_user(self.db, [target.id])).get(target.id, [])
            r = await self.sync_member(target, ctx, accounts)
        notes = self._refresh_notes(interaction.guild, ctx)
        who = None if everyone else target.mention
        await interaction.followup.send(embed=refresh_embed(r, who, notes))

    @autorole.command(name="config", description="Autorole behavior settings")
    @app_commands.describe(
        auto_update="Re-sync every 10 minutes (off = only on refresh/link)",
        removal_delay_hours="Keep roles this long after they stop applying",
        allow_not_linked="Leave roles of users with no linked accounts untouched",
        allow_non_family="TH/league roles also count accounts outside your clans",
    )
    @manager()
    async def config(
        self,
        interaction: discord.Interaction,
        auto_update: bool | None = None,
        removal_delay_hours: app_commands.Range[int, 0, 720] | None = None,
        allow_not_linked: bool | None = None,
        allow_non_family: bool | None = None,
    ) -> None:
        await repo.update_settings(
            self.db,
            interaction.guild_id,
            auto_update=None if auto_update is None else int(auto_update),
            removal_delay_hours=removal_delay_hours,
            allow_not_linked=None if allow_not_linked is None else int(allow_not_linked),
            allow_non_family=None if allow_non_family is None else int(allow_non_family),
        )
        await interaction.response.send_message(embed=ok_embed("Autorole settings saved."), ephemeral=True)

    # ------------------------------------------------------------------ /nickname

    @nickname.command(
        name="config", description="Nickname formats. Variables: {NAME} {TH} {ROLE} {ALIAS} {CLAN} {DISCORD}"
    )
    @app_commands.describe(
        family_format="For members with a family account, e.g. '{NAME} | {ALIAS}' ('none' to clear)",
        non_family_format="For others; no clan variables ('none' to clear)",
        preference="Which account names the user",
        enabled="Turn automatic nicknames on/off",
    )
    @app_commands.choices(
        preference=[
            app_commands.Choice(name="Default account", value="default"),
            app_commands.Choice(name="Best account (highest TH)", value="best"),
        ]
    )
    @manager()
    async def nickname_config(
        self,
        interaction: discord.Interaction,
        family_format: str | None = None,
        non_family_format: str | None = None,
        preference: app_commands.Choice[str] | None = None,
        enabled: bool | None = None,
    ) -> None:
        settings = await repo.get_settings(self.db, interaction.guild_id)
        on = settings["nick_enabled"] if enabled is None else enabled
        if on and not interaction.guild.me.guild_permissions.manage_nicknames:
            raise ResolveError(NO_NICKNAMES)
        updates: dict = {}
        for col, value, fam in (
            ("family_format", family_format, True),
            ("non_family_format", non_family_format, False),
        ):
            if value is None:
                continue
            if value.strip().lower() == "none":
                await self.db.execute(
                    f"UPDATE autorole_settings SET {col} = NULL WHERE guild_id = ?",
                    (interaction.guild_id,),
                )
                continue
            err = repo.validate_format(value, family=fam)
            if err:
                raise ResolveError(err)
            updates[col] = value
        if preference:
            updates["nick_preference"] = preference.value
        if enabled is not None:
            updates["nick_enabled"] = int(enabled)
        await repo.update_settings(self.db, interaction.guild_id, **updates)
        await interaction.response.send_message(
            embed=ok_embed("Nickname settings saved. Use `/nickname preview` to check."), ephemeral=True
        )

    @nickname.command(name="preview", description="Preview the nickname a user would get")
    async def nickname_preview(
        self, interaction: discord.Interaction, user: discord.Member | None = None
    ) -> None:
        target = user or interaction.user
        ctx = await self.context(interaction.guild_id)
        accounts = (await repo.accounts_by_user(self.db, [target.id])).get(target.id, [])
        s = ctx.settings
        enabled = bool(s["nick_enabled"])
        # Preview even when disabled.
        ctx.settings = {**dict(s), "nick_enabled": 1}
        nick = self.nickname_for(target, accounts, ctx)
        status = "" if enabled else "\nℹ️ Nicknames are currently disabled."
        embed = await make_embed(
            self.bot,
            interaction.guild_id,
            title="Nickname preview",
            description=(f"{target.mention} → `{nick}`" if nick else "No nickname would be set.") + status,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Autoroles(bot))
