"""Discord <-> Clash account links: /link, /verify, /profile, /whois.

Linking fires ``bot.dispatch("clashhero_account_linked", guild_id, user_id, player_tag)`` so
autoroles/nicknames update immediately, and posts the "welcome" server log.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import aiohttp
import coc
import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog, send_embeds
from clashhero.cogs._info_embeds import fit, previous_names
from clashhero.cogs._link_account import Asked, player_list
from clashhero.cogs._log_embeds import _profile_line, player_ref, th_icon
from clashhero.cogs._options import ACCOUNT_OPTION, CLAN_OPTION
from clashhero.cogs.info import badge_of, clan_heading
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import is_member, on_server, send_server_log
from clashhero.services.snapshots import PlayerSnap
from clashhero.utils.checks import has_permission, require
from clashhero.utils.fmt import (
    MISSING,
    clan_link,
    guild_color,
    maintenance_notice,
    make_embed,
    name_and_tag,
    player_link,
    role_name,
    ts,
)
from clashhero.utils.ranked import league_name
from clashhero.utils.resolve import (
    ResolveError,
    clan_autocomplete,
    like_pattern,
    linked_autocomplete,
    no_accounts,
    player_autocomplete,
    player_choice_label,
    resolve_clan,
    resolve_player,
    resolve_typed_player,
    to_link_autocomplete,
    to_verify_autocomplete,
)
from clashhero.utils.style import SEP, header, list_embeds, ok_embed

log = logging.getLogger(__name__)

MAX_ACCOUNTS = 25
SPACED_ACCOUNTS = 8  # /profile sets this many apart with blank lines; a longer list stays compact
PREVIOUS_NAMES = 15  # listed in /whois, the newest first
TAG_OPTION = "Player name or tag (in game: tap your name on your profile to copy the tag)"
NO_CLAN = "Not in a clan"


def _field(row: Any, key: str) -> Any:
    """``row[key]`` for a dict or sqlite Row, None when it has no such column."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def town_hall_stat(level: int | None) -> str:
    """``<th18> **18**`` (``TH **18**`` until the icon is uploaded); "" when unknown."""
    return f"{EMOJIS.town_hall(level) or 'TH'} **{level}**" if level else ""


def trophy_stat(trophies: int | None, league: str | None = None) -> str:
    """Trophies in bold beside the league's icon (the trophy icon when it has none)."""
    if trophies is None:
        return ""
    return f"{EMOJIS.league(league) or EMOJIS.get('res_trophy', '🏆')} **{trophies:,}**"


def clan_text(clan_tag: str | None, role: str | None, clan_names: Mapping[str, str]) -> str:
    """``Clan (Elder)``: the clan's name, or its tag linked to it in game while the bot has no
    name for it, and the role in it."""
    if not clan_tag:
        return NO_CLAN
    name = clan_names.get(clan_tag)
    clan = escape_markdown(name) if name else f"[{clan_tag}]({clan_link(clan_tag)})"
    return f"{clan} ({role_name(role)})" if role else clan


def account_label(name: str, tag: str, town_hall: int | None = None) -> str:
    """``<th18> **[dev](link)** (#20LGL8GV0)`` for result messages: the Town Hall's icon (TH18
    until it's uploaded), then the name linked to the in-game profile."""
    return " ".join(x for x in (th_icon(town_hall), f"**{player_ref(name, tag)}** ({tag})") if x)


def saved_label(tag: str, player: Any) -> str:
    """:func:`account_label` from what's saved about the player; just the tag while nothing is."""
    if player and player["name"]:
        return account_label(player["name"], tag, player["town_hall"])
    return f"`{tag}`"


def account_block(r, clan_names: Mapping[str, str], *, only: bool = False) -> list[str]:
    """An account in /profile, as two short lines: who it is, with ⭐ for the default account (an
    ``only`` one goes without saying) and ✅ when verified; then the trophies beside the league's
    icon, and the clan with the role in it."""
    tag, known = r["player_tag"], bool(r["name"])
    who = account_label(r["name"], tag, r["town_hall"]) if known else f"**[{tag}]({player_link(tag)})**"
    who += " ⭐" if r["is_default"] and not only else ""
    who += " ✅" if r["verified"] else ""
    if not known:  # nothing is saved about the player yet
        return [who]
    clan = clan_text(r["clan_tag"], r["clan_role"], clan_names)
    return [who, SEP.join(x for x in (trophy_stat(r["trophies"], r["league"]), clan) if x)]


def link_list_lines(members, links: Mapping[str, Any], here: Collection[int] | None) -> list[str]:
    """Clan members (Town Hall icon, name and tag, ✅ when verified), each group under its header: those
    with their linked user, those linked to somebody who isn't in the server and so isn't named, and the
    unlinked ones. ``links``: tag -> link. ``here``: who of the linked users is in the server; None in a
    DM, which names nobody."""
    linked, unnamed, unlinked = [], [], []
    for m in members:
        who = " ".join(
            x for x in (th_icon(_field(m, "town_hall")), name_and_tag(m["name"], m["player_tag"])) if x
        )
        link = links.get(m["player_tag"])
        if not link:
            unlinked.append(who)
            continue
        who += " ✅" if link["verified"] else ""
        if link["discord_user_id"] in (here or ()):  # the arrow stays with the person on a phone
            linked.append(f"{who} →\u00a0<@{link['discord_user_id']}>")
        else:
            unnamed.append(who)
    lines = []
    for title, icon, group in (
        ("Linked", "🔗", linked),
        ("Linked" if here is None else "Linked, but not in this server", "🔗", unnamed),
        ("Not linked", "❌", unlinked),
    ):
        if group:
            lines += [*([""] if lines else []), header(title, icon, f"({len(group)})"), *group]
    return lines


def whois_fields(link: Any, player: Any, history: Any) -> list[tuple[str, str, bool]]:
    """(name, value, inline) fields for /whois: who the account is linked to and since when; its
    Town Hall, trophies (with their game icons) and clan role; and the names it had before."""
    if link:
        owner = f"<@{link['discord_user_id']}> since {ts(link['linked_at'], 'D')}"
        fields = [("Linked to", owner + ("\n✅ verified" if link["verified"] else ""), False)]
    else:
        fields = [("Linked to", "Nobody", False)]
    if player:
        in_clan = _field(player, "clan_tag")
        fields += [
            ("Town Hall", town_hall_stat(player["town_hall"]) or MISSING, True),
            ("Trophies", trophy_stat(player["trophies"], _field(player, "league")) or MISSING, True),
            ("Role", role_name(player["clan_role"]), True) if in_clan else ("Clan", NO_CLAN, True),
        ]
    # Without the current name, the last stored one may well be it.
    names = previous_names(history, player["name"]) if player and player["name"] else []
    if names:
        lines = [
            escape_markdown(name) + (f"{SEP}until {ts(until, 'D')}" if until else "")
            for name, until in reversed(names[-PREVIOUS_NAMES:])
        ]
        fields.append(("Previous names", fit("\n".join(lines), 1024, "\n"), False))
    return fields


def whois_player(player: Any) -> dict[str, Any]:
    """What /whois shows of a player fetched from the API, shaped like a ``players`` row."""
    snap = PlayerSnap.from_coc(player)
    return {
        "name": snap.name,
        "town_hall": snap.town_hall or None,
        "trophies": snap.trophies,
        "league": snap.league,
        "clan_role": snap.clan_role,
        "clan_tag": snap.clan_tag,
    }


def saved_note(error: Exception, saved_at: str | None, *, told: bool) -> str | None:
    """What /whois says when asking the game ended with ``error``: that it doesn't know the tag any
    more or can't be reached (not when the page has ``told`` that), and how old the page is."""
    if isinstance(error, coc.NotFound):
        why = "Clash of Clans doesn't know this tag any more."
    else:
        why = "" if told else "The Clash of Clans API couldn't be reached."
    text = " ".join(x for x in (why, f"Saved data from {ts(saved_at)}." if saved_at else "") if x)
    return f"-# {text}" if text else None


def player_row_values(player: Any) -> dict[str, Any]:
    """``players`` columns for a player just fetched from the API (see Database.store_player_row)."""
    return PlayerSnap.from_coc(player).row_values()


def takeover_error(tag: str, link: Any, guild: discord.Guild | None) -> ResolveError:
    """Refusal for linking an account someone else has linked, without proof of ownership. Besides
    /verify, a Links Manager can help in a server the owner is a member of (see
    ``Accounts._may_manage_link``): with a verified account only by unlinking it first."""
    owner = link["discord_user_id"]
    text = (
        f"`{tag}` is already linked to <@{owner}>{' and verified' if link['verified'] else ''}. If it's "
        "your account, take it over with `/verify` (it needs the account's API token from the game)."
    )
    if guild and guild.get_member(owner):
        text += " A Links Manager of this server can move it too"
        text += ", after unlinking it with `/link delete`." if link["verified"] else "."
    return ResolveError(text)


def _check_takeover(
    tag: str, existing: Any, target_id: int, is_manager: bool, guild: discord.Guild | None
) -> bool:
    """Whether linking ``tag`` to ``target_id`` takes it from someone else; raises when that
    isn't allowed: a verified link moves only through /verify, an unverified one only for a
    Links Manager (who also needs its owner in their server)."""
    if existing is None or existing["discord_user_id"] == target_id:
        return False
    if existing["verified"] or not is_manager:
        raise takeover_error(tag, existing, guild)
    return True


def previous_owner(link: Any, user_id: int) -> int | None:
    """Who else had the account until now, given its ``link`` before ``user_id`` got it."""
    owner = link["discord_user_id"] if link else user_id
    return owner if owner != user_id else None


def out_of_reach_error(tag: str, owner_id: int, action: str) -> ResolveError:
    """Refusal for a Links Manager moving or removing a link from a server the account and its
    owner have nothing to do with (``action``: "moved" or "unlinked")."""
    return ResolveError(
        f"`{tag}` is linked to <@{owner_id}>, who isn't a member of this server, so it can't be "
        f"{action} from here. <@{owner_id}> can unlink it, and whoever owns the account in game can "
        "take it over with `/verify`."
    )


def linked_post(
    player: Any, user_mention: str, *, previous: str | None = None, verified: bool = False
) -> tuple[str, list[str]]:
    """(title, description lines) for the "Account linked" server log: the player as "Name (#TAG)",
    who linked or ``verified`` it, the ``previous`` owner it was moved from (as the post says it), and
    their Town Hall and trophies as in the other posts about players."""
    lines = [f"✅ Verified by {user_mention}" if verified else f"🔗 Linked to {user_mention}"]
    if previous:
        lines.append(f"Moved from {previous}")
    lines.append(_profile_line(player.town_hall, league_name(player), player.trophies))
    return name_and_tag(player.name, player.tag), lines


class Accounts(BaseCog):
    link = app_commands.Group(name="link", description="Link Clash accounts to Discord users")

    async def _clan_names(self, accounts: Sequence[Any]) -> dict[str, str]:
        """{clan tag: name} for the clans these accounts are in, as far as the bot knows them."""
        rows = await self.db.fetchall("SELECT clan_tag, name FROM clans")
        names = {r["clan_tag"]: r["name"] for r in rows}
        for r in accounts:
            if r["clan_tag"] and r["clan_tag"] not in names:
                name = await self._clan_name_last_read(r["player_tag"], r["clan_tag"])
                if name:
                    names[r["clan_tag"]] = name
        return names

    async def _clan_name_last_read(self, player_tag: str, clan_tag: str) -> str | None:
        """The name of a clan no server has added: the bot has it only from the player's last read,
        when they were in that clan then."""
        seen = await self.db.load_snapshot(f"player:{player_tag}") or {}
        return seen.get("clan_name") if seen.get("clan_tag") == clan_tag else None

    async def _store(self, player: Any) -> None:
        """Save the account's details now, so lists show it before the collector's next pass."""
        try:
            await self.db.store_player_row(
                player.tag, player_row_values(player), datetime.now(UTC).isoformat()
            )
        except Exception:  # only a cache: the link itself already succeeded
            log.exception("Couldn't save player %s after linking", player.tag)

    async def _may_manage_link(self, interaction: discord.Interaction, owner_id: int) -> bool:
        """A Links Manager may make, move or remove someone else's link only when its owner is a
        member of this server. Links are shared by every server, and anyone can make a server and
        add any clan to it, so neither managing a server nor having the account's clan proves
        anything; anyone else must prove ownership with /verify."""
        return await is_member(interaction.guild, owner_id)

    async def _check_room(self, interaction: discord.Interaction, user_id: int, tag: str) -> None:
        owned = await self.db.get_linked_tags(user_id)
        if tag in owned or len(owned) < MAX_ACCOUNTS:
            return
        if user_id != interaction.user.id:
            raise ResolveError(f"<@{user_id}> already has {MAX_ACCOUNTS} linked accounts, the most possible.")
        raise ResolveError(
            f"You already have {MAX_ACCOUNTS} linked accounts, the most possible. "
            "Unlink one first with `/link delete`."
        )

    async def _after_link(
        self,
        interaction: discord.Interaction,
        user: discord.abc.User,
        player: Any,
        before: Any,
        *,
        verified: bool = False,
    ) -> None:
        """Update the user's roles, and post to the "Account linked" log unless nothing changed
        (``before``: the account's link until now)."""
        if interaction.guild_id is None:
            return
        self.bot.dispatch("clashhero_account_linked", interaction.guild_id, user.id, player.tag)
        previous = previous_owner(before, user.id)
        if before and previous is None and (before["verified"] or not verified):
            return
        whom = None
        if previous is not None:
            here = await is_member(interaction.guild, previous)
            whom = f"<@{previous}>" if here else "somebody who isn't in this server"
        title, lines = linked_post(player, user.mention, previous=whom, verified=verified)
        embed = await make_embed(
            self.bot,
            interaction.guild_id,
            title=title,
            url=player_link(player.tag),
            description="\n".join(x for x in lines if x),
        )
        clan = getattr(player, "clan", None)
        # The player's clan with its badge in the footer, as on the clan log's player posts.
        embed.set_footer(text=clan.name if clan else NO_CLAN, icon_url=badge_of(clan) if clan else None)
        embed.timestamp = datetime.now(UTC)
        await send_server_log(self.bot, interaction.guild_id, "welcome", embed)

    # ------------------------------------------------------------------ /link

    @link.command(
        name="create", description="Link a Clash account to yourself (Links Managers: or to someone else)"
    )
    @app_commands.describe(
        player_tag=TAG_OPTION,
        user="Who to link it to (Links Managers only; default: you)",
        is_default="Make it the default account (default: no, except for the first one)",
    )
    @app_commands.autocomplete(player_tag=to_link_autocomplete)
    async def link_create(
        self,
        interaction: discord.Interaction,
        player_tag: str,
        user: discord.User | None = None,
        is_default: bool = False,
    ) -> None:
        target = user or interaction.user
        tag = await resolve_typed_player(interaction, player_tag)

        async def answer(player: Any, existing: Any) -> None:
            # An only account is the default anyway: nothing to say about it.
            say_default = is_default and len(await self.db.get_linked_tags(target.id)) > 1
            whose = "your" if target.id == interaction.user.id else "their"
            label = account_label(player.name, player.tag, player.town_hall)
            if existing and existing["discord_user_id"] == target.id:
                text = f"{label} is already linked to {target.mention}"
                if say_default:
                    since = "already" if existing["is_default"] else "is now"
                    text += f" and {since} {whose} default account"
                text += "."
            else:
                moved = f" (moved from <@{existing['discord_user_id']}>)" if existing else ""
                text = f"Linked {label} to {target.mention}{moved}."
                text += f" It's now {whose} default account." if say_default else ""
            await interaction.followup.send(embed=ok_embed(text))

        await self.link_account(interaction, tag, target, answer, is_default=is_default)

    async def link_account(
        self,
        interaction: discord.Interaction,
        tag: str,
        target: discord.abc.User,
        answer: Callable[[Any, Any], Awaitable[None]],
        *,
        is_default: bool = False,
    ) -> None:
        """Link ``tag`` to ``target`` for whoever asks, or raise why that isn't allowed. ``answer`` gets
        the player and the link there was before; the roles and the log come after it."""
        is_manager = await has_permission(interaction, "links")
        if target.id != interaction.user.id and not is_manager:
            raise app_commands.CheckFailure(
                "You need Manage Server or the Links Manager role to link for others."
            )
        _check_takeover(tag, await self.db.get_link(tag), target.id, is_manager, interaction.guild)
        await self._check_room(interaction, target.id, tag)
        await interaction.response.defer(ephemeral=True)  # the check may ask Discord
        if target.id != interaction.user.id and not await self._may_manage_link(interaction, target.id):
            raise ResolveError(
                f"{target.mention} isn't in this server. They can use `/link create` themselves."
            )
        player = await self.coc.get_player(tag)
        existing = await self.db.get_link(player.tag)  # again: it may have changed meanwhile
        moving = _check_takeover(tag, existing, target.id, is_manager, interaction.guild)
        if moving and not await self._may_manage_link(interaction, existing["discord_user_id"]):
            raise out_of_reach_error(tag, existing["discord_user_id"], "moved")
        await self.db.link_player(player.tag, target.id)
        await self._store(player)
        if is_default:
            await self.db.set_default_account(target.id, player.tag)
        await answer(player, existing)
        await self._after_link(interaction, target, player, existing)

    async def which_player(
        self,
        interaction: discord.Interaction,
        clan_tag: str,
        after: str,
        then: Callable[[discord.Interaction], Awaitable[None]],
        *,
        too_late: str,
    ) -> None:
        """Ask somebody without a linked account, in a private message, which player of the clan they
        are, and link that. ``after``: a sentence on what they can do then; ``then`` does it;
        ``too_late``: what the message says when they don't answer in time."""
        clan = await self.db.get_clan_row(clan_tag)
        color = await guild_color(self.bot, interaction.guild_id)
        page = await player_list(
            Asked(self, clan_tag, clan["name"] if clan else clan_tag, color, after, then, too_late)
        )
        await interaction.response.send_message(embed=page.embed(), view=page, ephemeral=True)
        page.origin = interaction

    async def _delete_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """The caller's linked accounts; for Links Managers also accounts linked by members of
        the server's clans, except those of people who have left the server: a manager can't
        unlink them (see ``_may_manage_link``)."""
        choices = await linked_autocomplete(interaction, current)
        guild = interaction.guild
        if len(choices) >= 25 or guild is None or not await has_permission(interaction, "links"):
            return choices
        seen = {c.value for c in choices}
        typed = current.strip()
        rows = await self.db.fetchall(
            "SELECT p.player_tag, p.name, p.town_hall, l.discord_user_id FROM players p "
            "JOIN player_links l ON l.player_tag = p.player_tag WHERE p.clan_tag IN "
            "(SELECT clan_tag FROM guild_clans WHERE guild_id = ?) AND "
            "(p.name LIKE ? ESCAPE '\\' OR p.player_tag LIKE ? ESCAPE '\\') ORDER BY p.name",
            (guild.id, like_pattern(typed), like_pattern(typed.upper())),
        )
        for r in rows:
            left = guild.chunked and guild.get_member(r["discord_user_id"]) is None
            if r["player_tag"] not in seen and not left:
                seen.add(r["player_tag"])
                label = player_choice_label(r["name"], r["town_hall"], r["player_tag"])
                choices.append(app_commands.Choice(name=label, value=r["player_tag"]))
        return choices[:25]

    @link.command(name="delete", description="Unlink a Clash account")
    @app_commands.describe(
        player_tag="One of your linked accounts (Links Managers: this server's members or clans)"
    )
    @app_commands.autocomplete(player_tag=_delete_autocomplete)
    async def link_delete(self, interaction: discord.Interaction, player_tag: str) -> None:
        # Only a Links Manager can also mean a clan member's account of that name.
        is_manager = await has_permission(interaction, "links")
        tag = await resolve_typed_player(interaction, player_tag, own_first=not is_manager)
        link = await self.db.get_link(tag)
        if link is None:
            raise ResolveError(f"`{tag}` isn't linked.")
        owner = link["discord_user_id"]
        if owner != interaction.user.id:
            await require(interaction, "links")
            await interaction.response.defer(ephemeral=True)  # the check may ask Discord
            if not await self._may_manage_link(interaction, owner):
                raise out_of_reach_error(tag, owner, "unlinked")
        await self.db.unlink_player(tag)
        text = f"Unlinked {saved_label(tag, await self.db.get_player_row(tag))} from <@{owner}>."
        others = await self.db.get_links(owner) if link["is_default"] else []
        if others:  # one of them became the default instead: it comes first
            whose = "Your" if owner == interaction.user.id else "Their"
            text += f"\n{whose} default account is now {saved_label(others[0]['player_tag'], others[0])}."
        embed = ok_embed(text)
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    @link.command(name="default", description="Choose which account is shown when you don't name one")
    @app_commands.describe(player_tag=ACCOUNT_OPTION)
    @app_commands.autocomplete(player_tag=linked_autocomplete)
    async def link_default(self, interaction: discord.Interaction, player_tag: str) -> None:
        tag = await resolve_typed_player(interaction, player_tag, own_first=True)
        account = {r["player_tag"]: r for r in await self.db.get_links(interaction.user.id)}.get(tag)
        if account is None:
            raise ResolveError(f"`{tag}` isn't linked to you.")
        await self.db.set_default_account(interaction.user.id, tag)
        when = "already" if account["is_default"] else "now"
        await interaction.response.send_message(
            embed=ok_embed(f"{saved_label(tag, account)} is {when} your default account."), ephemeral=True
        )

    @link.command(name="list", description="Show which clan members are linked")
    @app_commands.describe(clan=CLAN_OPTION)
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def link_list(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan)
        await interaction.response.defer(ephemeral=True)  # Discord may have to say who is in the server
        members = await self.db.clan_member_rows(tag)
        links = await self.db.link_rows(m["player_tag"] for m in members)
        here = None
        if interaction.guild is not None:
            here = await on_server(interaction.guild, (r["discord_user_id"] for r in links.values()))
        clan_row = await self.db.get_clan_row(tag)
        lines = link_list_lines(members, links, here)
        color = await guild_color(self.bot, interaction.guild_id)
        embeds = list_embeds("Linked accounts", lines, color=color, empty="No members known yet.")
        notes = ["✅ verified with /verify"] if any(r["verified"] for r in links.values()) else []
        if links and here is None:
            notes.append("Discord users are only named in a server they're in.")
        if notes:
            embeds[-1].set_footer(text=SEP.join(notes))
        # The clan with its badge above the list.
        clan_heading(
            embeds[0],
            clan_row["name"] if clan_row else None,
            tag,
            clan_row["badge_url"] if clan_row else None,
        )
        await send_embeds(interaction, embeds, ephemeral=True)

    # ------------------------------------------------------------------ /verify

    @app_commands.command(name="verify", description="Verify you own an account with its API token")
    @app_commands.describe(
        player_tag="Your player name or tag",
        token="In-game: Settings → More Settings → API Token (one-time)",
    )
    @app_commands.autocomplete(player_tag=to_verify_autocomplete)
    async def verify(self, interaction: discord.Interaction, player_tag: str, token: str) -> None:
        tag = await resolve_typed_player(interaction, player_tag)
        await self._check_room(interaction, interaction.user.id, tag)
        await interaction.response.defer(ephemeral=True)
        ok = await self.coc.verify_player_token(tag, token.strip())
        if not ok:
            raise ResolveError("That token is invalid or expired. Generate a fresh one in-game.")
        player = await self.coc.get_player(tag)
        existing = await self.db.get_link(player.tag)
        await self.db.link_player(player.tag, interaction.user.id, verified=True)
        await self._store(player)
        label = account_label(player.name, player.tag, player.town_hall)
        previous = previous_owner(existing, interaction.user.id)
        moved = f" (moved from <@{previous}>)" if previous else ""
        await interaction.followup.send(embed=ok_embed(f"{label} is verified and linked to you{moved}."))
        await self._after_link(interaction, interaction.user, player, existing, verified=True)

    # ------------------------------------------------------------------ /profile, /whois

    @app_commands.command(name="profile", description="Show a user's linked accounts")
    @app_commands.describe(user="Whose accounts (default: yours)")
    async def profile(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        target = user or interaction.user
        rows = await self.db.get_links(target.id)
        color = await guild_color(self.bot, interaction.guild_id)
        if rows:
            names, only = await self._clan_names(rows), len(rows) == 1
            blocks = ["\n".join(account_block(r, names, only=only)) for r in rows]
            notice = maintenance_notice(self.bot)
            embeds = list_embeds(
                f"{len(rows)} linked account{'' if only else 's'}",
                ["\n\n".join(blocks)] if len(rows) <= SPACED_ACCOUNTS else blocks,
                color=color,
                notes=[f"-# {notice}"] if notice else (),
            )
            marks = ["⭐ default"] if any(r["is_default"] for r in rows) and not only else []
            marks += ["✅ verified"] if any(r["verified"] for r in rows) else []
            if marks:
                embeds[-1].set_footer(text=SEP.join(marks))
        else:
            text = no_accounts(interaction, target.id, "Link one with `/link create`.")
            embeds = [discord.Embed(description=text, color=color)]
        embeds[0].set_author(name=target.display_name, icon_url=target.display_avatar.url)
        await send_embeds(interaction, embeds)

    @app_commands.command(name="whois", description="Who owns a Clash account, plus its previous names")
    @app_commands.describe(player_tag="Player tag or name")
    @app_commands.autocomplete(player_tag=player_autocomplete)
    async def whois(self, interaction: discord.Interaction, player_tag: str) -> None:
        tag = await resolve_player(interaction, player_tag)
        await interaction.response.defer()
        link = await self.db.get_link(tag)
        row = await self.db.get_player_row(tag)
        history = await self.db.name_history(tag)
        fetched, failed = None, None
        try:
            fetched = await self.coc.get_player(tag)
        except (coc.ClashOfClansException, aiohttp.ClientError, OSError) as e:  # OSError: also TimeoutError
            if row is None and link is None:
                raise
            failed = e
        info = whois_player(fetched) if fetched is not None else (dict(row) if row else None)
        embed = await make_embed(
            self.bot,
            interaction.guild_id,
            title=name_and_tag(info["name"] if info else None, tag),
            url=player_link(tag),
        )
        if failed:
            told = maintenance_notice(self.bot) is not None  # make_embed put it on the page
            embed.description = saved_note(failed, row["updated_at"] if row else None, told=told)
        for field_name, value, inline in whois_fields(link, info, history):
            embed.add_field(name=field_name, value=value, inline=inline)
        clan = getattr(fetched, "clan", None)
        if clan is not None:  # the player's clan with its badge above their name
            clan_heading(embed, clan.name, clan.tag, badge_of(clan))
        elif failed and info and info["clan_tag"]:
            clan_tag = info["clan_tag"]
            saved = await self.db.get_clan_row(clan_tag)
            clan_name = saved["name"] if saved else await self._clan_name_last_read(tag, clan_tag)
            clan_heading(embed, clan_name, clan_tag, saved["badge_url"] if saved else None)
        await interaction.followup.send(embed=embed)


async def setup(bot) -> None:
    await bot.add_cog(Accounts(bot))
