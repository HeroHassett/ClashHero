"""Autoroles (clan role, TH, BH, league, trophy bands, family, war lineup) and nicknames.

Desired roles are computed from linked accounts + collected player data by pure functions in
``repos.autoroles``; this cog applies the diff to Discord members. A DB-only loop re-syncs every
10 minutes for servers with auto-update on, and a member is synced immediately when they link, or
when the clan read sees their account join or leave a clan or change rank there. War roles follow
war state events instead of the loop.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial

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
from clashhero.cogs._options import NEEDED_CLAN_OPTION
from clashhero.constants import MAX_TOWN_HALL, ROLE_RANK
from clashhero.events import MemberJoined, MemberLeft, RoleChanged, WarStateChanged
from clashhero.repos import autoroles as repo
from clashhero.repos.autoroles import Account, Mapping
from clashhero.services.emojis import EMOJIS
from clashhero.utils import ranked
from clashhero.utils.checks import manager, require
from clashhero.utils.fmt import (
    bold_name_and_tag,
    guild_color,
    make_embed,
    name_and_tag,
    plain_text,
    role_name,
    shown_name,
    ts,
)
from clashhero.utils.resolve import ResolveError, clan_autocomplete, resolve_clan, tag_or_none
from clashhero.utils.style import ICONS, SEP, fail_embed, ok_embed

log = logging.getLogger(__name__)

KIND_CHOICES = [  # in the order of /autorole list: what most servers set up first
    app_commands.Choice(name=n, value=v)
    for n, v in [
        ("Clan roles", "clan_role"),
        ("Family", "family"),
        ("War lineup", "war"),
        ("Town Hall", "town_hall"),
        ("Leagues", "league"),
        ("Legend trophy bands", "trophy_band"),
        ("Builder Hall", "builder_hall"),
        ("Builder leagues", "builder_league"),
    ]
]
KIND_LABEL = {c.value: c.name for c in KIND_CHOICES}
DEFAULT_LEAGUES = list(ranked.LEAGUE_TIERS)

NO_AUTOROLES = "No autoroles yet. Start with `/autorole clan-roles` or `/autorole town-hall`."
NO_NICKNAMES = "I need the Manage Nicknames permission to set nicknames."
ROLE_OPTION = "Role to give (leave empty to remove it)"
VERIFIED_OPTION = "Clan and family leader roles only for verified accounts, server-wide (default: no change)"
NO_FORMAT_YET = "No format is set yet: `/nickname config`"
NO_FORMAT = "Set a format first, for example `family_format:{NAME} | {ALIAS}`."
NOTHING_GIVEN = "Nothing changed. Fill in at least one option."
REFRESH = "`/autorole refresh everyone:True`"  # without the option it updates only who runs it
ANSWER_WITHIN = 14 * 60  # seconds; Discord takes a command's answer for 15 minutes
STILL_WORKING = (
    "Still working: this server needs many role changes, and Discord takes them one after another. "
    "The rest follows on its own."
)
ROLE_LINES = 20  # roles named below each other in one answer
CLAN_NAMES = 20  # clans named in one answer
ROW_CHARS = 900  # of the list, before the role; a field holds 1,024
LIST_CHARS = 1500  # of the list repeated in another answer

FAMILY_LABELS = {
    "family": "Family",
    "exclusive": "Family only (every account)",
    "guest": "Guest",
    "verified": "Verified",
    "linked": "Account linked",
    "leaders": "Family leaders",
}


def _counted(n: int, one: str, many: str) -> str:
    """``**1** person keeps`` or ``**12** people keep``."""
    return f"**{n:,}** {one if n == 1 else many}"


def _setting(text: str, value) -> str:
    return f"{text}: **{'on' if value else 'off'}**"


def verified_line(s) -> str:
    return _setting("Clan and family leader roles only for verified accounts", s["only_verified_clan_roles"])


def update_lines(ctx: GuildContext) -> list[str]:
    """Whether the roles and nicknames follow the game by themselves."""
    what = "roles and nicknames" if ctx.settings["nick_enabled"] else "roles"
    if ctx.settings["auto_update"]:
        return [f"{ICONS['done']} {what.capitalize()} update by themselves every 10 minutes."]
    lines = [
        f"{ICONS['warning']} Updates are off: {what} only change when somebody links an account or you run "
        f"{REFRESH}. To switch them on: `/autorole config auto_update:True`"
    ]
    if ctx.war_roles:
        lines.append(f"{ICONS['war']} War roles still follow the wars.")
    return lines


def settings_lines(s) -> list[str]:
    """The other settings, one a line, as they work (see ``update_lines`` for the first)."""
    hours = s["removal_delay_hours"]
    delay = f"after {hours} hour{'' if hours == 1 else 's'}" if hours else "at once"
    return [
        f"Take away a role that no longer fits: **{delay}**",
        _setting("People without a linked account keep their roles", s["allow_not_linked"]),
        _setting("Town Hall and league roles also for accounts outside your clans", s["allow_non_family"]),
        verified_line(s),
    ]


def nickname_lines(s) -> list[str]:
    """Which nickname people get, one kind of people a line."""

    def shown(fmt: str | None) -> str:
        if not fmt:
            return "no change"
        return f"`` {fmt} ``" if "`" in fmt else f"`{fmt}`"

    best = s["nick_preference"] == "best"
    return [
        f"In your clans: {shown(s['family_format'])}",
        f"Everyone else with an account: {shown(s['non_family_format'])}",
        f"With several accounts: the {'one with the highest Town Hall' if best else 'default one'} counts",
    ]


def has_format(s) -> bool:
    return bool(s["family_format"] or s["non_family_format"])


def nickname_state(s, was_on: bool = False) -> str:
    """Whether nicknames are on, or what's missing; ``was_on``: until now."""
    if s["nick_enabled"]:
        return f"Nicknames are **on**{'' if has_format(s) else ', but nobody gets one: no format is set'}."
    if was_on:
        then = "The ones set so far stay until somebody changes them."
    else:
        then = "To switch them on: `/nickname config enabled:True`" if has_format(s) else NO_FORMAT
    return f"Nicknames are **off**. {then}"


def when_lost(s) -> str:
    """When the update takes a role from people who no longer should have it, by the server's settings."""
    hours = s["removal_delay_hours"]
    if s["auto_update"]:
        return f"after **{hours}h**" if hours else "within 10 minutes"
    if hours:  # the first one only notes the time
        return f"when you run {REFRESH} twice, at least **{hours}h** apart"
    return f"at the next {REFRESH}"


def _league_title(key: str) -> str:
    """A stored (lowercased) league name as the game writes it: ``p.e.k.k.a league 24`` ->
    ``P.E.K.K.A League 24``, and a name it doesn't use now ``crystal league ii`` -> ``Crystal League II``."""
    names = {ranked.tier_key(name): name for name in ranked.LEAGUE_TIERS}
    if name := names.get(ranked.tier_key(key)):
        return name
    return " ".join(w.upper() if set(w) <= set("ivx") else w.capitalize() for w in key.split())


def th_label(level: int, prefix: str = "TH") -> str:
    """``<th16>**16**`` with the Town Hall icon, else ``TH **16**``."""
    icon = EMOJIS.town_hall(level) if prefix == "TH" else ""
    return f"{icon}**{level}**" if icon else f"{prefix} **{level}**"


def _label(m: Mapping) -> str:
    """What gives the role (in the clan ``m.scope``, if it has one), with its game icon."""
    if m.kind == "war":
        return KIND_LABEL["war"]
    if m.kind in ("town_hall", "builder_hall"):
        return th_label(int(m.key), "TH" if m.kind == "town_hall" else "BH")
    if m.kind == "league":
        name = _league_title(m.key)
        return " ".join(x for x in (EMOJIS.league(name), f"**{name}**") if x)
    if m.kind == "trophy_band" and (band := repo.parse_band(m.key)):
        return f"{ICONS['trophy']} **{band[0]:,}–{band[1]:,}**"
    if m.kind == "family":
        return f"**{FAMILY_LABELS.get(m.key, m.key)}**"
    if m.kind == "clan_role":
        return "Every rank" if m.key == "everyone" else role_name(m.key)
    return f"**{_league_title(m.key)}**"


def _mapping_order(m: Mapping) -> tuple[int, str]:
    """Highest first for levels, leagues, trophy bands and ranks."""
    if m.key.isdigit():
        rank = -int(m.key)
    elif band := repo.parse_band(m.key):
        rank = -band[0]
    elif m.kind == "league":
        rank = -(ranked.tier_number(m.key) or 0)
    elif m.kind == "clan_role":
        rank = -ROLE_RANK.get(m.key, 0)
    elif m.kind == "family" and m.key in FAMILY_LABELS:
        rank = list(FAMILY_LABELS).index(m.key)
    else:
        rank = 0
    return (rank, m.key)


def _joined(names: Iterable[str]) -> list[str]:
    """``**A**, **B**``, in more than one line when they don't fit in one."""
    lines: list[str] = []
    for name in names:
        if lines and len(lines[-1]) + len(name) <= ROW_CHARS:
            lines[-1] += f", {name}"
        else:
            if lines:
                lines[-1] += ","
            lines.append(name)
    return lines


def _role_text(role_id: int, deleted: Collection[int]) -> str:
    return f"{ICONS['warning']} **a deleted role**" if role_id in deleted else f"<@&{role_id}>"


def _rows(labels: Iterable[tuple[str, int]], deleted: Collection[int]) -> list[str]:
    """``Leader, Co-Leader → @X``: everything that gives the same role together."""
    by_role: dict[int, list[str]] = {}
    for label, role_id in labels:
        by_role.setdefault(role_id, []).append(label)
    rows = []
    for role_id, names in by_role.items():
        *more, last = _joined(names)
        rows += [*more, f"{last} → {_role_text(role_id, deleted)}"]
    return rows


def kind_lines(
    kind: str, mappings: Iterable[Mapping], clans: dict[str, str], deleted: Collection[int] = ()
) -> list[str]:
    """One kind's autoroles, as in /autorole list. ``clans``: how to name each clan, in the order to
    show them; ``deleted``: the roles that aren't in Discord any more."""
    maps = sorted((m for m in mappings if m.kind == kind), key=_mapping_order)
    if kind not in ("clan_role", "war"):
        return _rows(((_label(m), m.role_id) for m in maps), deleted)
    theirs = {tag: [m for m in maps if m.scope == tag] for tag in clans}
    if kind == "war":
        rows = _rows(((name, m.role_id) for tag, name in clans.items() for m in theirs[tag]), deleted)
        return [f"{ICONS['war']} {row}" for row in rows]
    same: dict[tuple[str, ...], list[str]] = {}  # clans with the same roles share one block
    for tag, name in clans.items():
        if rows := _rows(((_label(m), m.role_id) for m in theirs[tag]), deleted):
            same.setdefault(tuple(rows), []).append(name)
    lines: list[str] = []
    for rows, names in same.items():
        first, *rest = _joined(names)
        lines += [f"\n{first}" if lines else first, *rest, *rows]
    return lines


def list_sections(
    mappings: list[Mapping], clans: dict[str, str], settings, deleted: Collection[int] = ()
) -> list[tuple[str, list[str]]]:
    """/autorole list: each kind's autoroles (every one of them; a long kind goes on in more fields
    and embeds), then the nicknames and the settings."""
    kinds = [(name, kind_lines(kind, mappings, clans, deleted)) for kind, name in KIND_LABEL.items()]
    if not settings["nick_enabled"]:
        nicknames = ["Off"]
    else:
        nicknames = nickname_lines(settings) if has_format(settings) else [NO_FORMAT_YET]
    return [
        *((name, lines) for name, lines in kinds if lines),
        ("Nicknames", nicknames),
        ("Settings", settings_lines(settings)),
    ]


@dataclass
class GuildContext:
    mappings: list[Mapping]
    managed: set[int]
    settings: object
    family: dict[str, object]  # clan_tag -> guild_clans row (name, alias)

    @property
    def war_roles(self) -> set[int]:
        """The war roles of the clans on the server: their wars give and take them, not the update."""
        return {m.role_id for m in self.mappings if m.kind == "war" and m.scope in self.family}

    @property
    def looked_after(self) -> set[int]:
        """The roles the bot takes from people they no longer fit."""
        return self.managed | self.war_roles


@dataclass
class Losses:
    """Who the next update takes a role from."""

    roles: dict[discord.Role, set[int]]  # role -> user ids, the most first
    accounts: dict[int, list[Account]]  # user id -> theirs

    @property
    def unlinked(self) -> int:
        return sum(uid not in self.accounts for uid in set().union(*self.roles.values()))


def shortened(roles: list[str]) -> list[str]:
    """Lines about one role each, no more than an answer has room for."""
    more = len(roles) - ROLE_LINES
    return [*roles[:ROLE_LINES], f"and {_counted(more, 'more role', 'more roles')}"] if more > 0 else roles


def losing_lines(losses: Losses) -> list[str]:
    """``@Elder **10** of 11``: how many of the people with a role lose it."""
    return shortened(
        [
            f"{role.mention} **{len(who):,}** of {sum(not m.bot for m in role.members):,}"
            for role, who in losses.roles.items()
        ]
    )


def keeping_text(guild: discord.Guild, role_ids: Collection[int]) -> str:
    """The people who keep a role the bot no longer looks after, "" when nobody has one of them."""
    roles = [r for rid in role_ids if (r := guild.get_role(rid)) and not r.is_default() and not r.managed]
    kept = [(role, n) for role in roles if (n := sum(not m.bot for m in role.members))]
    if not kept:
        return ""
    if len(kept) == 1:
        role, n = kept[0]
        return f"{_counted(n, 'person keeps', 'people keep')} {role.mention} until you take it from them."
    kept.sort(key=lambda k: (-k[1], k[0].id))
    lines = shortened([f"{role.mention} **{n:,}**" for role, n in kept])
    return "\n".join(["People who keep a role until you take it from them:", *lines])


@dataclass
class SyncResult:
    """What an update did for one person."""

    added: list[discord.Role] = field(default_factory=list)
    removed: list[discord.Role] = field(default_factory=list)
    waiting: dict[discord.Role, datetime] = field(default_factory=dict)  # role -> when it goes
    nick_changed: bool = False
    blocked: bool = False  # a role should be given or taken, and the bot can't
    refused: bool = False  # Discord didn't take a change

    def lines(self) -> list[str]:
        """What changed: ``▲ @Elder``, ``▼ @Member`` (green and red arrows)."""
        ways = [(arrow("up"), self.added), (arrow("down"), self.removed)]
        lines = [" ".join([way, *(role.mention for role in roles)]) for way, roles in ways if roles]
        return [*lines, "Nickname changed"] if self.nick_changed else lines

    def waiting_lines(self, settings) -> list[str]:
        """``⏱️ @Elder goes in 24 hours``: the roles that only wait for the removal delay."""
        by_time: dict[datetime, list[str]] = {}
        for role, when in self.waiting.items():
            by_time.setdefault(when, []).append(role.mention)
        lines = []
        for when, roles in sorted(by_time.items()):
            if settings["auto_update"]:
                text = f"{'goes' if len(roles) == 1 else 'go'} {ts(when)}"
            else:
                text = f"can go {ts(when)}: refresh again then"
            lines.append(f"{ICONS['time']} {' '.join(roles)} {text}")
        return lines


@dataclass
class Totals:
    """What an update did in a whole server."""

    added: int = 0
    removed: int = 0
    waiting: int = 0
    nicknames: int = 0
    refused: int = 0  # people Discord refused a change for

    def add(self, r: SyncResult) -> None:
        self.added += len(r.added)
        self.removed += len(r.removed)
        self.waiting += len(r.waiting)
        self.nicknames += r.nick_changed
        self.refused += r.refused

    def lines(self) -> list[str]:
        lines = []
        if self.added or self.removed:
            given = f"{arrow('up')} {_counted(self.added, 'role given', 'roles given')}"
            lines.append(f"{given}{SEP}{arrow('down')} **{self.removed:,}** taken away")
        if self.nicknames:
            lines.append(_counted(self.nicknames, "nickname changed", "nicknames changed"))
        return lines

    def waiting_lines(self, settings) -> list[str]:
        if not self.waiting:
            return []
        if settings["auto_update"]:
            text = f"{_counted(self.waiting, 'role goes', 'roles go')} when the removal delay is over."
        else:
            roles = _counted(self.waiting, "role", "roles")
            text = f"{roles} can go when the removal delay is over: refresh again then."
        return [f"{ICONS['time']} {text}"]


def everyone_embed(done: Totals, settings, notes: list[str]) -> discord.Embed:
    """The answer of /autorole refresh for everybody, a cross when Discord refused it for them all."""
    changed, waiting = done.lines(), done.waiting_lines(settings)
    if not done.refused:
        if notes:  # somebody may miss what the bot can't give
            state = "I changed what I could." if changed else "There was nothing I could change."
        else:
            nothing = "" if changed or waiting else " There was nothing to change."
            state = f"Everyone is up to date.{nothing}"
        return ok_embed("\n".join([state, *changed, *waiting, *notes]))
    people = _counted(done.refused, "person", "people")
    refused = f"Discord refused the change for {people}. Try again in a few minutes."
    if changed:
        warning = f"{ICONS['warning']} {refused}"
        return ok_embed("\n".join(["Roles updated.", *changed, *waiting, warning, *notes]))
    return fail_embed("\n".join([refused, *waiting, *notes]))


def _log_failure(guild_id: int, task: asyncio.Task) -> None:
    if not task.cancelled() and (error := task.exception()):
        log.error("Autorole refresh failed for guild %s", guild_id, exc_info=error)


class Autoroles(BaseCog):
    autorole = app_commands.Group(
        name="autorole", description="Automatic Discord roles from Clash data", guild_only=True
    )
    nickname = app_commands.Group(
        name="nickname", description="Automatic nicknames from Clash data", guild_only=True
    )

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._updating: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)  # one per server
        self._refreshes: dict[int, asyncio.Task[Totals]] = {}  # server -> the one that hasn't begun yet
        self._tasks: set[asyncio.Task] = set()  # every refresh that isn't done

    async def cog_load(self) -> None:
        self.sync_loop.start()

    async def cog_unload(self) -> None:
        self.sync_loop.cancel()
        for task in self._tasks:
            task.cancel()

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
        """The ones the bot can give and take, highest first."""
        roles = [role for rid in role_ids if (role := guild.get_role(rid)) is not None]
        return sorted((role for role in roles if not role_problems(guild, [role])), reverse=True)

    @staticmethod
    def _deleted(guild: discord.Guild, ctx: GuildContext) -> set[int]:
        """The roles that are set up but aren't in Discord any more."""
        return {m.role_id for m in ctx.mappings if guild.get_role(m.role_id) is None}

    def _blocked(self, guild: discord.Guild, ctx: GuildContext) -> list[str]:
        """What keeps the bot from giving roles that are set up, for the answers of /autorole
        list and refresh: a role may have been deleted or moved above the bot's own since."""
        roles = [guild.get_role(m.role_id) for m in ctx.mappings]
        lines = role_problems(guild, [role for role in roles if role is not None])
        if n := roles.count(None):
            gives = _counted(n, "autorole gives a role that was", "autoroles give roles that were")
            again = "Set it up again with another role" if n == 1 else "Set them up again with other roles"
            lines.append(f"{gives} deleted in Discord. {again}.")
        return [f"{ICONS['warning']} {line}" for line in lines]

    def _refresh_notes(self, guild: discord.Guild, ctx: GuildContext) -> list[str]:
        """What the bot can't do at all, below the result of /autorole refresh."""
        notes = self._blocked(guild, ctx)
        if ctx.settings["nick_enabled"] and not guild.me.guild_permissions.manage_nicknames:
            notes.append(f"{ICONS['warning']} {NO_NICKNAMES}")
        return notes

    @staticmethod
    def _cant_rename(member: discord.Member) -> str:
        """Why Discord doesn't let the bot rename this person, "" when it does."""
        if member.id == member.guild.owner_id:
            return "Discord doesn't let bots rename the server's owner."
        if member.top_role >= member.guild.me.top_role:
            return "I can only rename people whose highest role is below mine."
        return ""

    def _new_nick(self, member: discord.Member, accounts: list[Account], ctx: GuildContext) -> str | None:
        """The nickname to give the person now, None when theirs stays."""
        if not ctx.settings["nick_enabled"] or not member.guild.me.guild_permissions.manage_nicknames:
            return None
        nick = self.nickname_for(member, accounts, ctx)
        return nick if nick != member.nick else None

    def nickname_for(self, member: discord.Member, accounts: list[Account], ctx: GuildContext) -> str | None:
        """The nickname the format gives the person, None without an account or a format for them."""
        s = ctx.settings
        account, is_family = repo.pick_account(accounts, ctx.family, s["nick_preference"])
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
    def _desired(accounts: list[Account], ctx: GuildContext) -> set[int]:
        return repo.desired_roles(
            accounts,
            ctx.family,
            ctx.mappings,
            only_verified_clan_roles=bool(ctx.settings["only_verified_clan_roles"]),
            allow_non_family=bool(ctx.settings["allow_non_family"]),
        )

    def _fitting(self, member: discord.Member, accounts: list[Account], ctx: GuildContext) -> set[int] | None:
        """The roles that fit the member's accounts, None when the update leaves theirs alone."""
        if member.bot or (not accounts and ctx.settings["allow_not_linked"]):
            return None
        return self._desired(accounts, ctx)

    async def losses(self, guild: discord.Guild, ctx: GuildContext, role_ids: Collection[int]) -> Losses:
        """Who the next update takes which of these roles from. It decides as ``sync_member`` does, so
        that the numbers in the answers are the people who really lose a role."""
        roles = self._assignable(guild, ctx.managed & set(role_ids))
        holders = {role: role.members for role in roles}
        people = {m.id: m for members in holders.values() for m in members}
        accounts = await repo.accounts_by_user(self.db, people)
        fitting = {uid: self._fitting(m, accounts.get(uid, []), ctx) for uid, m in people.items()}
        lost = {
            role: {m.id for m in members if (fits := fitting[m.id]) is not None and role.id not in fits}
            for role, members in holders.items()
        }
        most_first = sorted((role for role in roles if lost[role]), key=lambda r: -len(lost[r]))
        return Losses({role: lost[role] for role in most_first}, accounts)

    async def sync_member(
        self, member: discord.Member, ctx: GuildContext, accounts: list[Account]
    ) -> SyncResult:
        result = SyncResult()
        guild = member.guild
        desired = self._fitting(member, accounts, ctx)
        if desired is None:
            return result
        current = {r.id for r in member.roles}
        to_add, to_remove = repo.role_diff(current, desired, ctx.managed)
        await repo.cancel_removals(self.db, guild.id, member.id, desired)
        delay = ctx.settings["removal_delay_hours"] or 0
        if to_remove and delay:
            now = datetime.now(UTC)
            for rid in to_remove:
                await repo.schedule_removal(
                    self.db, guild.id, member.id, rid, (now + timedelta(hours=delay)).isoformat()
                )
            pending = await repo.pending_removals(self.db, guild.id, member.id)
            to_remove &= pending.keys()  # another update of the person may just have called one off
            waiting = self._assignable(guild, {rid for rid in to_remove if pending[rid] > now})
            result.waiting = {role: pending[role.id] for role in waiting}
            to_remove = {rid for rid in to_remove if pending[rid] <= now}
        give, take = self._assignable(guild, to_add), self._assignable(guild, to_remove)
        result.blocked = len(give) + len(take) < len(to_add) + len(to_remove)
        try:  # one role at a time, so that the ones Discord took before it refused are counted
            for role in give:
                await member.add_roles(role, reason="ClashHero autoroles")
                result.added.append(role)
            for role in take:
                await member.remove_roles(role, reason="ClashHero autoroles")
                result.removed.append(role)
                await repo.clear_removal(self.db, guild.id, member.id, role.id)
        except discord.HTTPException as e:  # one member's trouble mustn't stop the others
            log.info("Couldn't change the roles of member %s in server %s: %s", member.id, guild.id, e)
            result.refused = True
        if (nick := self._new_nick(member, accounts, ctx)) and not self._cant_rename(member):
            try:
                await member.edit(nick=nick, reason="ClashHero nickname")
                result.nick_changed = True
            except discord.HTTPException as e:
                log.info("Couldn't set the nickname of member %s in server %s: %s", member.id, guild.id, e)
                result.refused = True
        return result

    async def sync_guild(self, guild: discord.Guild) -> Totals:
        ctx = await self.context(guild.id)
        total = Totals()
        if not ctx.mappings and not ctx.settings["nick_enabled"]:
            return total
        accounts = await repo.accounts_by_user(self.db)
        for member in guild.members:
            holds_managed = any(r.id in ctx.managed for r in member.roles)
            if member.id not in accounts and not holds_managed:
                continue
            total.add(await self.sync_member(member, ctx, accounts.get(member.id, [])))
        return total

    async def _refresh_everyone(self, guild: discord.Guild) -> Totals | None:
        """Update everybody in the server as it's set up now, or None when that takes longer than Discord
        waits for an answer: then it goes on by itself."""
        task = self._refreshes.get(guild.id)
        if task is None:
            task = self._refreshes[guild.id] = asyncio.create_task(self._refresh(guild))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        done, _ = await asyncio.wait({task}, timeout=ANSWER_WITHIN)
        if done:
            return task.result()
        task.add_done_callback(partial(_log_failure, guild.id))
        return None

    async def _refresh(self, guild: discord.Guild) -> Totals:
        # Two updates at once would ask Discord for most roles twice. The one at work may have begun
        # before the last change to the settings, so this one follows it.
        async with self._updating[guild.id]:
            self._refreshes.pop(guild.id, None)  # from now on a change needs another one
            return await self.sync_guild(guild)

    async def without_clan(self, guild: discord.Guild, clan_tag: str) -> list[str]:
        """What taking the clan off the server will do to people's roles, for the answer of /setup
        remove-clan: the next update takes the ones they have through it, but its war role stays
        with whoever has it, since only the clan's own wars take that one."""
        ctx = await self.context(guild.id)
        rest = replace(ctx, family={tag: row for tag, row in ctx.family.items() if tag != clan_tag})
        accounts = await repo.accounts_by_user(self.db)
        managed = {r.id for r in self._assignable(guild, ctx.managed)}

        def lost(member: discord.Member) -> set[int]:
            theirs = accounts.get(member.id, [])
            through_it = self._desired(theirs, ctx) - self._desired(theirs, rest)
            return {r.id for r in member.roles if r.id in through_it & managed}

        lines = []
        if losing := [roles for m in guild.members if not m.bot and (roles := lost(m))]:
            await repo.restart_removals(self.db, guild.id, set().union(*losing))  # as in _effects
            who = _counted(len(losing), "person loses", "people lose")
            lines.append(f"{who} the roles they have through it {when_lost(ctx.settings)}.")
        # The next update, or the next war of another clan, looks after a role that they use too.
        if kept := keeping_text(guild, ctx.looked_after - rest.looked_after):
            lines.append(kept)
        return [f"{ICONS['warning']} {line}" for line in lines]

    @keep_running
    @tasks.loop(minutes=10)
    async def sync_loop(self) -> None:
        for guild in self.bot.guilds:
            try:
                settings = await repo.get_settings(self.db, guild.id)
                updating = self._updating[guild.id]
                if settings["auto_update"] and not updating.locked():  # else a refresh is at work
                    async with updating:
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

    async def _in_other_wars(self, guild_id: int, role_id: int, clan_tag: str) -> set[int]:
        """Who is in the running war of another clan whose lineup gets the same role: whatever happens
        in this clan's war, they keep it."""
        users: set[int] = set()
        for clan in await repo.war_role_clans(self.db, guild_id, role_id):
            if clan != clan_tag and (war := await repo.running_war(self.db, clan, datetime.now(UTC))):
                users |= await repo.lineup_users(self.db, war["id"])
        return users

    async def _war_role_effects(self, guild: discord.Guild, clan_tag: str, role: discord.Role) -> str:
        """When the lineup gets the war role just set up, and who loses it then: the clan's wars give
        and take it, the update doesn't."""
        war = await repo.running_war(self.db, clan_tag, datetime.now(UTC))
        preparing = war is not None and war["state"] == "preparation"
        gets = "The lineup gets it when battle day starts" if preparing else "The next war's lineup gets it"
        people = [m.id for m in role.members if not m.bot]
        loses = ""
        if war is None and people:  # nobody knows its lineup yet
            loses = (
                f"{_counted(len(people), 'person has', 'people have')} {role.mention} now. They lose it when "
                "the next war starts, unless they're in a war lineup."
            )
        elif war is not None:
            keep = await self._in_other_wars(guild.id, role.id, clan_tag)
            if preparing:
                keep |= await repo.lineup_users(self.db, war["id"])
            if n := sum(uid not in keep for uid in people):
                if preparing:
                    when = "when battle day starts"
                elif war["war_type"] == "cwl":  # the next round's battle day starts at the same moment
                    when = "when this round ends, unless they play the next one"
                else:
                    when = "when this war ends"
                loses = f"People who lose a role {when}:\n{role.mention} **{n:,}** of {len(people):,}"
        return f" {gets}." + (f"\n\n{ICONS['warning']} {loses}" if loses else "")

    @commands.Cog.listener()
    async def on_clash_war_state(self, event: WarStateChanged) -> None:
        rows = await repo.guilds_with_war_role(self.db, event.clan_tag)
        if not rows:
            return
        # Only the clan's latest war decides: an earlier war's end found late (the bot missed it) must
        # not take the role from the lineup of the war on now.
        latest = await repo.latest_war(self.db, event.clan_tag)
        if latest is not None and latest["id"] != event.war["id"]:
            return
        in_war = event.new_state in ("preparation", "inWar")
        lineup_users = await repo.lineup_users(self.db, event.war["id"]) if in_war else set()
        for row in rows:
            guild = self.bot.get_guild(row["guild_id"])
            role = guild.get_role(row["role_id"]) if guild else None
            if role is None or role_problems(guild, [role]):
                continue
            keep = lineup_users | await self._in_other_wars(guild.id, role.id, event.clan_tag)
            changes = [(m, m.remove_roles) for m in role.members if m.id not in keep]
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

    async def _effects(
        self,
        guild: discord.Guild,
        before: GuildContext,
        *given: discord.Role | None,
        clan: str | None = None,
    ) -> str:
        """What a change does to people's roles, to add to the command's answer: who loses one at the
        next update, and who keeps one that the bot no longer looks after. ``before``: how things were
        set up; ``given``: the roles the command set up, ``clan``: for this clan's ranks."""
        ctx = await self.context(guild.id)
        if dict(ctx.settings) != dict(before.settings):  # a setting counts for every role
            touched = ctx.managed
        else:
            touched = {m.role_id for m in set(before.mappings) ^ set(ctx.mappings)}
            touched |= {role.id for role in given if role is not None}
        # Some may wait for a while already, by the settings before: the time in the answer is for all.
        await repo.restart_removals(self.db, guild.id, touched)
        out = ""
        losses = await self.losses(guild, ctx, touched)
        if losses.roles:
            lines = [f"People who lose a role {when_lost(ctx.settings)}:", *losing_lines(losses)]
            if clan:
                lines += self._clan_hints(losses, ctx, clan)
            if (n := losses.unlinked) and not before.settings["allow_not_linked"]:
                lines.append(
                    f"{_counted(n, 'has', 'have')} no linked account. To let them keep theirs: "
                    "`/autorole config allow_not_linked:True`"
                )
            out += f"\n\n{ICONS['warning']} " + "\n".join(lines)
        if kept := keeping_text(guild, before.looked_after - ctx.looked_after):
            out += f"\n\n{ICONS['warning']} {kept}"
        return out

    def _clan_hints(self, losses: Losses, ctx: GuildContext, clan: str) -> list[str]:
        """What else to set up so that people keep the roles of a clan's ranks. Each hint counts the
        ones it really helps, and stays away when it helps nobody."""

        def helped(*more: Mapping) -> int:
            then = replace(ctx, mappings=[*ctx.mappings, *more])
            fits = {uid: self._desired(theirs, then) for uid, theirs in losses.accounts.items()}
            keep = {uid for role, who in losses.roles.items() for uid in who if role.id in fits.get(uid, ())}
            return len(keep)

        ranks = [m for m in ctx.mappings if m.kind == "clan_role"]
        here = {m.key: m for m in ranks if m.scope == clan}
        lines = []
        if "member" in here and "everyone" not in here:
            if n := helped(replace(here["member"], key="everyone")):
                lines.append(
                    f"{_counted(n, 'of them is an Elder', 'of them are Elders')} or higher in the clan. "
                    "For a role that every rank gets, use the option `everyone`."
                )
        bare = ctx.family.keys() - {m.scope for m in ranks}
        if n := helped(*(replace(m, scope=other) for other in bare for m in here.values())):
            lines.append(
                f"{_counted(n, 'of them plays', 'of them play')} in another of your clans: set the roles up "
                "there too."
            )
        return lines

    async def _answer(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(embed=ok_embed(text), ephemeral=True)

    async def _save(
        self,
        interaction: discord.Interaction,
        kind: str,
        key: str,
        label: str,
        role: discord.Role | None,
    ) -> None:
        """Set up one autorole that isn't a clan's, or take it off, and say what that does."""
        check_can_give(interaction, role)
        before = await self.context(interaction.guild_id)
        if role is None and not any(m.kind == kind and m.key == key for m in before.mappings):
            raise ResolveError(f"There was no role for {label}.")
        await self._set(interaction, kind, "", key, role)
        effects = await self._effects(interaction.guild, before, role)
        await self._answer(interaction, f"{label} → {role.mention if role else 'removed'}.{effects}")

    @autorole.command(
        name="clan-roles", description="Roles for the Leader, Co-Leaders, Elders and Members of a clan"
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        leader="Role for the Leader (default: no change)",
        co_leader="Role for Co-Leaders (default: no change)",
        elder="Role for Elders (default: no change)",
        member="Role for the rank Member only; for every rank use 'everyone' (default: no change)",
        everyone="Role for every member of the clan (default: no change)",
        only_verified=VERIFIED_OPTION,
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
        given = {key: role for key, role in given.items() if role is not None}
        if not given and only_verified is None:
            raise ResolveError("Nothing changed. Pick at least one role.")
        check_can_give(interaction, *given.values())
        before = await self.context(interaction.guild_id)
        for key, role in given.items():
            await self._set(interaction, "clan_role", tag, key, role)
        if only_verified is not None:
            await repo.update_settings(
                self.db, interaction.guild_id, only_verified_clan_roles=int(only_verified)
            )
        settings = await repo.get_settings(self.db, interaction.guild_id)
        lines = [f"Clan roles updated for {await self._clan_label(tag)}."] if given else []
        if only_verified is not None:
            lines.append(f"{verified_line(settings)}. This counts for every clan here.")
        text = "\n".join(lines) + await self._effects(interaction.guild, before, *given.values(), clan=tag)
        if settings["auto_update"]:
            text += f"\n\nRoles update by themselves every 10 minutes; {REFRESH} does it now."
        else:
            text += f"\n\nAuto update is off: run {REFRESH} to apply them."
        await self._answer(interaction, text)

    async def _clan_label(self, tag: str) -> str:
        """``**Clan** `#TAG```, or just the tag when the clan isn't stored yet."""
        row = await self.db.get_clan_row(tag)
        return bold_name_and_tag(row["name"] if row else None, tag)

    @autorole.command(name="town-hall", description="Role for a Town Hall level")
    @manager()
    @app_commands.describe(
        level="Town Hall level",
        role=ROLE_OPTION,
    )
    async def town_hall(
        self,
        interaction: discord.Interaction,
        level: app_commands.Range[int, 1, MAX_TOWN_HALL],
        role: discord.Role | None = None,
    ) -> None:
        await self._save(interaction, "town_hall", str(level), th_label(level), role)

    @autorole.command(name="builder-hall", description="Role for a Builder Hall level")
    @manager()
    @app_commands.describe(
        level="Builder Hall level",
        role=ROLE_OPTION,
    )
    async def builder_hall(
        self,
        interaction: discord.Interaction,
        level: app_commands.Range[int, 1, 15],
        role: discord.Role | None = None,
    ) -> None:
        await self._save(interaction, "builder_hall", str(level), th_label(level, "BH"), role)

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
        role=ROLE_OPTION,
        league="League name, pick one from the list (leave empty for a Legend trophy band)",
        min_trophies="Lowest trophies of a Legend trophy band (leave empty with a league)",
        max_trophies="Highest trophies of a Legend trophy band (leave empty with a league)",
    )
    @app_commands.autocomplete(league=_league_autocomplete)
    @manager()
    async def leagues(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
        league: app_commands.Range[str, 1, 100] | None = None,
        min_trophies: app_commands.Range[int, 0, 10_000] | None = None,
        max_trophies: app_commands.Range[int, 0, 10_000] | None = None,
    ) -> None:
        if league and (min_trophies is not None or max_trophies is not None):
            raise ResolveError("Give either a league or both trophy numbers, not both.")
        if min_trophies is not None and max_trophies is not None:
            if min_trophies > max_trophies:
                raise ResolveError("min_trophies must be ≤ max_trophies.")
            key = f"{min_trophies}-{max_trophies}"
            label = f"Legend {min_trophies:,}–{max_trophies:,} trophies"
            await self._save(interaction, "trophy_band", key, label, role)
        elif league:
            await self._save(interaction, "league", league.strip().lower(), league, role)
        else:
            raise ResolveError("Give a league, or both min_trophies and max_trophies.")

    @autorole.command(name="builder-leagues", description="Role for a Builder Base league")
    @app_commands.autocomplete(league=_builder_league_autocomplete)
    @manager()
    @app_commands.describe(
        league="Builder Base league (pick one from the list)",
        role=ROLE_OPTION,
    )
    async def builder_leagues(
        self,
        interaction: discord.Interaction,
        league: app_commands.Range[str, 1, 100],
        role: discord.Role | None = None,
    ) -> None:
        await self._save(interaction, "builder_league", league.strip().lower(), league, role)

    @autorole.command(
        name="family",
        description="Roles for people in this server's clans (family), guests, verified accounts and leaders",
    )
    @app_commands.describe(
        family_role="Any linked account is in a family clan (default: no change)",
        exclusive_family_role="All linked accounts are in family clans (default: no change)",
        guest_role="Linked, but no account in a family clan (default: no change)",
        verified_role="At least one verified account (default: no change)",
        account_linked_role="At least one linked account (default: no change)",
        family_leaders_role="Leader or Co-Leader of a family clan (default: no change)",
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
        if not changed:
            raise ResolveError("Nothing changed. Pick at least one role.")
        before = await self.context(interaction.guild_id)
        for k in changed:
            await self._set(interaction, "family", "", k, given[k])
        names = ", ".join(FAMILY_LABELS[k] for k in changed)
        effects = await self._effects(interaction.guild, before, *given.values())
        await self._answer(interaction, f"Family roles updated: {names}.{effects}")

    @autorole.command(name="wars", description="Role for a clan's war lineup while the war runs")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @manager()
    @app_commands.describe(
        clan=NEEDED_CLAN_OPTION,
        role="Role for members in the war lineup (leave empty to remove it)",
    )
    async def wars(
        self, interaction: discord.Interaction, clan: str, role: discord.Role | None = None
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        check_can_give(interaction, role)
        before = await self.context(interaction.guild_id)
        label = await self._clan_label(tag)
        if role is None and not any(m.kind == "war" and m.scope == tag for m in before.mappings):
            raise ResolveError(f"There was no war role for {label}.")
        await self._set(interaction, "war", tag, "war", role)
        text = f"War role for {label} → {role.mention if role else 'removed'}."
        if role:
            text += await self._war_role_effects(interaction.guild, tag, role)
        await self._answer(interaction, text + await self._effects(interaction.guild, before))

    async def _removed_clans(self, ctx: GuildContext) -> dict[str, str]:
        """{tag: name} of the clans that were taken off the server and still have autoroles."""
        tags = {m.scope for m in ctx.mappings if m.scope} - ctx.family.keys()
        rows = {tag: await self.db.get_clan_row(tag) for tag in tags}
        names = {tag: shown_name(row["name"] if row else None, tag) for tag, row in rows.items()}
        return dict(sorted(names.items(), key=lambda clan: clan[1]))

    async def _clan_names(self, ctx: GuildContext) -> dict[str, str]:
        """How the list names each clan: the server's in its own order, then the removed ones, whose
        roles aren't given any more."""
        here = {tag: shown_name(row["name"], row["alias"] or tag) for tag, row in ctx.family.items()}
        gone = await self._removed_clans(ctx)
        return {
            tag: f"**{name if name == tag else escape_markdown(name)}**{' (removed)' if tag in gone else ''}"
            for tag, name in (here | gone).items()
        }

    @autorole.command(name="list", description="Show this server's autoroles and their settings")
    async def list_(self, interaction: discord.Interaction) -> None:
        ctx = await self.context(interaction.guild_id)
        top = [*update_lines(ctx), *self._refresh_notes(interaction.guild, ctx)]
        if not ctx.mappings:
            top = [*(top if ctx.settings["nick_enabled"] else []), NO_AUTOROLES]
        embeds = section_embeds(
            "Autoroles",
            list_sections(
                ctx.mappings,
                await self._clan_names(ctx),
                ctx.settings,
                self._deleted(interaction.guild, ctx),
            ),
            color=await guild_color(self.bot, interaction.guild_id),
            description="\n".join(top),
        )
        await send_embeds(interaction, embeds, ephemeral=True, notice=True)

    async def _disable_clan_autocomplete(self, interaction: discord.Interaction, current: str):
        """The server's clans, then the ones taken off it that still have autoroles."""
        gone = await self._removed_clans(await self.context(interaction.guild_id))
        choices = [
            app_commands.Choice(name=f"{name_and_tag(name, tag, escape=False)} (removed)", value=tag)
            for tag, name in gone.items()
        ]
        choices = [c for c in choices if current.lower() in c.name.lower()]
        return [*await clan_autocomplete(interaction, current), *choices][:25]

    @autorole.command(name="disable", description="Remove autoroles of a type: all, one clan's or one role's")
    @app_commands.describe(
        kind="Which kind of autorole to remove",
        clan="Only this clan's, for clan roles and war lineup (default: every clan's)",
        role="Only autoroles that give this role (default: every role)",
    )
    @app_commands.choices(kind=KIND_CHOICES)
    @app_commands.autocomplete(clan=_disable_clan_autocomplete)
    @manager()
    async def disable(
        self,
        interaction: discord.Interaction,
        kind: app_commands.Choice[str],
        clan: str | None = None,
        role: discord.Role | None = None,
    ) -> None:
        before = await self.context(interaction.guild_id)
        scope = None
        if clan:
            try:
                scope = await resolve_clan(interaction, clan)
            except ResolveError:  # taken off the server, but its autoroles are still in the list
                scope = tag_or_none(clan)
                if scope is None or scope not in await self._removed_clans(before):
                    raise
        gone = [
            m
            for m in before.mappings
            if m.kind == kind.value
            and (scope is None or m.scope == scope)
            and (role is None or m.role_id == role.id)
        ]
        if not gone:
            raise ResolveError("There was nothing to remove.")
        clans, deleted = await self._clan_names(before), self._deleted(interaction.guild, before)
        await repo.delete_kind(
            self.db, interaction.guild_id, kind.value, scope, role.id if role is not None else None
        )
        if len(gone) == 1:
            what = SEP.join(x for x in (clans.get(gone[0].scope), _label(gone[0])) if x)
            text = f"Removed: {what} → {_role_text(gone[0].role_id, deleted)}"
        else:
            text = f"Removed **{len(gone)}** autoroles ({kind.name})"
            lines = kind_lines(kind.value, gone, clans, deleted)
            short = len(lines) <= ROLE_LINES and sum(map(len, lines)) <= LIST_CHARS
            text += "\n".join([":", *lines]) if short else "."
        await self._answer(interaction, text + await self._effects(interaction.guild, before))

    @autorole.command(
        name="refresh", description="Update roles and nicknames now: yours, someone's or everyone's"
    )
    @app_commands.describe(
        user="One user (default: you)",
        everyone="Everybody in the server instead (Bot Managers only; default: no)",
    )
    async def refresh(
        self, interaction: discord.Interaction, user: discord.Member | None = None, everyone: bool = False
    ) -> None:
        target = user or interaction.user
        if everyone or target.id != interaction.user.id:
            await require(interaction, "bot" if everyone else "links")
        ctx = await self.context(interaction.guild_id)
        if not ctx.mappings and not ctx.settings["nick_enabled"]:
            raise ResolveError(NO_AUTOROLES)
        await interaction.response.defer(ephemeral=True)
        notes = self._refresh_notes(interaction.guild, ctx)
        if not everyone:
            accounts = (await repo.accounts_by_user(self.db, [target.id])).get(target.id, [])
            done = await self.sync_member(target, ctx, accounts)
            embed = self._person_embed(target, accounts, ctx, done, notes)
        elif done := await self._refresh_everyone(interaction.guild):
            embed = everyone_embed(done, ctx.settings, notes)
        else:
            color = await guild_color(self.bot, interaction.guild_id)
            embed = discord.Embed(description=f"{ICONS['time']} {STILL_WORKING}", color=color)
        await interaction.followup.send(embed=embed, ephemeral=True)

    def _person_embed(
        self,
        member: discord.Member,
        accounts: list[Account],
        ctx: GuildContext,
        done: SyncResult,
        notes: list[str],
    ) -> discord.Embed:
        """The answer of /autorole refresh for one person: what changed, or why nothing did."""
        who, changed = member.mention, done.lines()
        if done.refused:
            refused = f"Discord refused the change for {who}. Try again in a few minutes."
            return fail_embed("\n".join([refused, *changed, *notes]))
        if changed:
            state = f"I changed what I could for {who}." if done.blocked else f"{who} is up to date."
        else:
            what = "Nothing I can change" if done.blocked else "Nothing to change"
            state = f"{what} for {who}{' yet' if done.waiting else ''}."
        lines = [state, *changed, *done.waiting_lines(ctx.settings)]
        if (not changed or not accounts) and (why := self._why(member, accounts, ctx, done)):
            lines.append(why)
        if self._new_nick(member, accounts, ctx) and (why := self._cant_rename(member)):
            lines.append(f"{ICONS['warning']} The nickname stays: {why}")
        return ok_embed("\n".join([*lines, *notes]))

    def _why(
        self, member: discord.Member, accounts: list[Account], ctx: GuildContext, done: SyncResult
    ) -> str:
        """Why the update gave the person nothing."""
        if member.bot:
            return "Bots don't get roles or nicknames from me."
        if not accounts:
            if not ctx.mappings:
                return "No linked account, so the nickname stays as it is. Link one with `/link create`."
            if ctx.settings["allow_not_linked"]:
                return "No linked account, so the roles stay as they are."
            return "No linked account, so no role fits. Link one with `/link create`."
        if not ctx.mappings:
            nick = self.nickname_for(member, accounts, ctx)
            if nick is None:
                return self._no_format(accounts, ctx)
            return "The nickname fits already." if nick == member.nick else ""
        fits = self._desired(accounts, ctx)
        if roles := sorted((role for role in member.roles if role.id in fits), reverse=True):
            which = "The other roles" if done.blocked or done.waiting else "The roles"
            return f"{which} fit already: {' '.join(role.mention for role in roles)}"
        if fits:
            return ""  # none that the bot can give: the notes say why
        if ctx.managed:
            return "None of the roles set up fits the linked accounts."
        return "War roles come with the clan's wars, not with a refresh."

    @autorole.command(name="config", description="Change how autoroles are given and removed")
    @app_commands.describe(
        auto_update="Update roles every 10 minutes; off: only on refresh and linking (default: no change)",
        removal_delay_hours="Hours to keep a role that no longer fits (default: no change)",
        allow_not_linked="People without a linked account keep their roles (default: no change)",
        allow_non_family=(
            "Town Hall and league roles also for accounts outside your clans (default: no change)"
        ),
        only_verified=VERIFIED_OPTION,
    )
    @manager()
    async def config(
        self,
        interaction: discord.Interaction,
        auto_update: bool | None = None,
        removal_delay_hours: app_commands.Range[int, 0, 720] | None = None,
        allow_not_linked: bool | None = None,
        allow_non_family: bool | None = None,
        only_verified: bool | None = None,
    ) -> None:
        given = {
            "auto_update": auto_update,
            "removal_delay_hours": removal_delay_hours,
            "allow_not_linked": allow_not_linked,
            "allow_non_family": allow_non_family,
            "only_verified_clan_roles": only_verified,
        }
        given = {column: int(value) for column, value in given.items() if value is not None}
        before = await self.context(interaction.guild_id)
        await repo.update_settings(self.db, interaction.guild_id, **given)
        ctx = await self.context(interaction.guild_id)
        now = "\n\n" + "\n".join([*update_lines(ctx), *settings_lines(ctx.settings)])
        if not given:
            raise ResolveError(NOTHING_GIVEN + now)
        text = "Autorole settings saved." + now + await self._effects(interaction.guild, before)
        await self._answer(interaction, text)

    # ------------------------------------------------------------------ /nickname

    @nickname.command(
        name="config", description="Nickname formats. Variables: {NAME} {TH} {ROLE} {ALIAS} {CLAN} {DISCORD}"
    )
    @app_commands.describe(
        family_format=(
            "For members with a family account, e.g. '{NAME} | {ALIAS}'; 'none' clears it "
            "(default: no change)"
        ),
        non_family_format="For others, without clan variables; 'none' clears it (default: no change)",
        preference="Which account names the user (default: no change)",
        enabled="Turn automatic nicknames on or off (default: no change)",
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
        family_format: app_commands.Range[str, 1, 100] | None = None,
        non_family_format: app_commands.Range[str, 1, 100] | None = None,
        preference: app_commands.Choice[str] | None = None,
        enabled: bool | None = None,
    ) -> None:
        before = await repo.get_settings(self.db, interaction.guild_id)
        on = before["nick_enabled"] if enabled is None else enabled
        if on and not interaction.guild.me.guild_permissions.manage_nicknames:
            raise ResolveError(NO_NICKNAMES)
        given: dict[str, str | int] = {}
        for column, value, family in (
            ("family_format", family_format, True),
            ("non_family_format", non_family_format, False),
        ):
            if value is None:
                continue
            value = value.strip()
            clear = value.lower() == "none"
            if not clear and (error := repo.validate_format(value, family=family)):
                raise ResolveError(error)
            given[column] = "" if clear else value
        if preference:
            given["nick_preference"] = preference.value
        if enabled is not None:
            given["nick_enabled"] = int(enabled)
        if enabled and not has_format(dict(before) | given):
            raise ResolveError(NO_FORMAT)
        await repo.update_settings(self.db, interaction.guild_id, **given)
        ctx = await self.context(interaction.guild_id)
        text = nickname_state(ctx.settings, was_on=enabled is False and bool(before["nick_enabled"]))
        if has_format(ctx.settings):
            text += "\n\n" + "\n".join(nickname_lines(ctx.settings))
        if not given:
            raise ResolveError(f"{NOTHING_GIVEN}\n\n{text}")
        await self._answer(interaction, text + await self._nickname_effects(interaction.guild, ctx))

    async def _nickname_effects(self, guild: discord.Guild, ctx: GuildContext) -> str:
        """Whom the next update gives another nickname, and what's in the way, to add to the answer."""
        s = ctx.settings
        if not s["nick_enabled"] or not has_format(s):
            return ""
        accounts = await repo.accounts_by_user(self.db)
        new = [m for m in guild.members if not m.bot and self._new_nick(m, accounts.get(m.id, []), ctx)]
        stays = {m: why for m in new if (why := self._cant_rename(m))}
        paragraphs = ["Nobody gets a new nickname right now."]
        if renamed := [m for m in new if m not in stays]:
            people = _counted(len(renamed), "person gets", "people get")
            when = "within 10 minutes" if s["auto_update"] else f"at the next {REFRESH}"
            lost = " The one they have now isn't kept." if any(m.nick for m in renamed) else ""
            paragraphs = [f"{ICONS['warning']} {people} a new nickname {when}.{lost}"]
        if stays:
            people = _counted(len(stays), "person", "people")
            why = " ".join(sorted(set(stays.values())))
            paragraphs.append(f"{ICONS['warning']} The nickname of {people} stays: {why}")
        bare = [tag for tag, clan in ctx.family.items() if not clan["alias"]]
        if bare and repo.uses_alias(s["family_format"]):
            names = await self._clan_names(ctx)
            which = ", ".join(names[tag] for tag in bare[:CLAN_NAMES])
            if (more := len(bare) - CLAN_NAMES) > 0:
                which += f" and **{more}** more"
            paragraphs.append(
                f"{ICONS['warning']} No alias yet, so `{{ALIAS}}` is left out: {which}. "
                "Set one with `/alias set`."
            )
        return "".join(f"\n\n{p}" for p in paragraphs)

    @nickname.command(name="preview", description="Preview the nickname a user would get")
    @app_commands.describe(user="Whose nickname to show (default: yours)")
    async def nickname_preview(
        self, interaction: discord.Interaction, user: discord.Member | None = None
    ) -> None:
        target = user or interaction.user
        ctx = await self.context(interaction.guild_id)
        accounts = (await repo.accounts_by_user(self.db, [target.id])).get(target.id, [])
        embed = await make_embed(
            self.bot,
            interaction.guild_id,
            title="Nickname preview",
            description="\n".join(self._preview_lines(target, accounts, ctx)),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @staticmethod
    def _no_format(accounts: list[Account], ctx: GuildContext) -> str:
        """For whom the format is missing that would name somebody with these accounts."""
        _, is_family = repo.pick_account(accounts, ctx.family)
        who = "people in your clans" if is_family else "people without an account in your clans"
        option = "family_format" if is_family else "non_family_format"
        return f"No format is set for {who}: `/nickname config {option}:`"

    def _preview_lines(self, member: discord.Member, accounts: list[Account], ctx: GuildContext) -> list[str]:
        """``@Mia → **Mia | 18**``, or why there's no nickname, and what keeps it from being set."""
        s = ctx.settings
        if member.bot:
            return ["Bots don't get roles or nicknames from me."]
        if not has_format(s):
            return [NO_FORMAT_YET]
        if not accounts:
            return [f"{member.mention} has no linked account, so the nickname stays as it is."]
        nick = self.nickname_for(member, accounts, ctx)
        if nick is None:
            return [self._no_format(accounts, ctx)]
        lines = [f"{member.mention} → **{plain_text(nick)}**"]
        if why := self._cant_rename(member):
            lines.append(f"{ICONS['warning']} The nickname stays: {why}")
        if not s["nick_enabled"]:
            lines.append("Nicknames are **off**. To switch them on: `/nickname config enabled:True`")
        elif not member.guild.me.guild_permissions.manage_nicknames:
            lines.append(f"{ICONS['warning']} {NO_NICKNAMES}")
        return lines


async def setup(bot) -> None:
    await bot.add_cog(Autoroles(bot))
