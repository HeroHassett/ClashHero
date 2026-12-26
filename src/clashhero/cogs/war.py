"""Regular war views, war history, target calling and hit/defense rate stats.

/war current|lineup|remaining|log|history, /caller assign|clear|list, /stats attacks|defense
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import coc
import discord
from discord import app_commands

from clashhero.cogs import _war_views as war_views
from clashhero.cogs._base import (
    API_ERRORS,
    NOBODY_PINGED,
    BaseCog,
    answered_not_followed,
    make_log_public,
    not_pinged_lines,
    picked_line,
    send_answer,
)
from clashhero.cogs._live_embeds import since_text
from clashhero.cogs._log_embeds import war_label
from clashhero.cogs._options import CLAN_OPTION, CLANS_OPTION, PLAYERS_OPTION, USERS_OPTION
from clashhero.cogs._stats_views import STATS_ITEMS, Shown, stats_view
from clashhero.cogs._war_embeds import (
    AN_OUTSIDER,
    DEFAULT_TYPE_HELP,
    DESCRIPTION_LIMIT,
    PER_PAGE,
    PERIOD_CHOICES,
    STATS_KEYS,
    WAR_TYPE_CHOICES,
    AccountWar,
    account_war_line,
    accounts_remaining_embed,
    attack_rank_table,
    attack_totals,
    attacks_embed,
    calls_embed,
    defense_rank_table,
    defense_totals,
    escape,
    fit_lines,
    history_embed,
    left_note,
    lineup_embed,
    matchup_embed,
    name_marks,
    never_attacked_line,
    no_history_text,
    period_bounds,
    plural,
    remaining_embed,
    resolve_player_tags,
    same_names,
    set_clan,
    side_badge,
    state_value,
    stats_footer,
    stored_remaining_embed,
    war_choice_name,
    war_log_embed,
    war_overview_embed,
    war_sides,
    war_type_label,
    with_notice,
)
from clashhero.cogs._war_views import WAR_ITEMS, accounts_view, remaining_view, war_page_view
from clashhero.constants import MAX_TOWN_HALL
from clashhero.repos import stats as stats_repo
from clashhero.repos import war as war_repo
from clashhero.services.collector import api_down
from clashhero.services.outbox import not_on_server, on_server
from clashhero.utils.checks import has_permission, require
from clashhero.utils.fmt import (
    MISSING,
    STORED_NOTICE,
    chunk_lines,
    guild_color,
    maintenance_notice,
    make_embed,
    plain_name,
    stored_notice,
)
from clashhero.utils.resolve import (
    ResolveError,
    RoundNotLoaded,
    clan_autocomplete,
    clans_autocomplete,
    mentioned_user,
    no_accounts,
    player_autocomplete,
    player_choice_label,
    resolve_clan,
    resolve_clans,
    resolve_player,
    tag_or_none,
)
from clashhero.utils.style import SEP

PERIOD_OPTION = "Which time to count (default: the last 30 days)"
REMAINING_TYPES = [
    app_commands.Choice(name="Still to attack", value="left"),
    app_commands.Choice(name="Missed in the last war", value="missed"),
]
# Why /war remaining pings nobody although it was asked to.
FOR_ATTACKS_LEFT = "`mention` is for attacks that are left."
NOT_ON_STORED = (
    "Nobody was pinged: these are the last attacks the bot saw, so somebody may have attacked since."
)
# About a war that's on while the game shows another one of the clan, or none: when a war log is private,
# the library goes on to the clan's CWL and may come back with its last round.
NOT_SHOWN = "I can't see that war right now. The clan's war log may be private."


def refuse_once_over(state: str) -> None:
    """``mention`` was asked for, and the war may be over. Only the command refuses that: the 🔄 of an
    older message keeps its mark and has to go on working after the war."""
    if state == "warEnded":
        raise ResolveError(f"{FOR_ATTACKS_LEFT} This war is over.")


async def war_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """The stored wars of the clan picked in the command (else of the server's clans), newest
    first, by name ("CWL round 3 vs Rivals · ended Dec 6"), matching what's typed."""
    db = interaction.client.db
    gid = interaction.guild_id
    raw = getattr(getattr(interaction, "namespace", None), "clan", None)
    clans: list[str] = []
    if raw:
        tag = (await db.clan_by_alias(gid, raw) if gid is not None else None) or tag_or_none(raw)
        clans = [tag] if tag else []
    if not clans and gid is not None:
        clans = await db.get_guild_clans(gid)
    rows = await war_repo.recent_wars(db, clans, limit=50)
    typed = current.strip().lower()
    names = [(war_choice_name(r, with_clan=len(clans) > 1), r["id"]) for r in rows]
    return [app_commands.Choice(name=n, value=str(i)) for n, i in names if typed in n.lower()][:25]


async def attacker_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Who can still attack in the war a claim is for, as the command finds it (in every war of the
    server's clans, while it can't know the clan yet): the caller's own accounts first, then from the
    top of the map."""
    db, gid = interaction.client.db, interaction.guild_id
    if gid is None:
        return []
    try:
        clans = [await resolve_clan(interaction, getattr(interaction.namespace, "clan", None))]
    except ResolveError:
        clans = await db.get_guild_clans(gid)
    names = {
        m["player_tag"]: player_choice_label(m["name"], m["town_hall"], m["player_tag"])
        for m in await war_repo.can_attack(db, clans)
    }
    own = [tag for tag in await db.get_linked_tags(interaction.user.id) if tag in names]
    typed = current.strip().casefold()
    return [
        app_commands.Choice(name=names[tag], value=tag)
        for tag in dict.fromkeys([*own, *names])
        if typed in names[tag].casefold()
    ][:25]


@dataclass(frozen=True)
class ReadWar:
    """The war a /war remaining page is about, as it was just read; in CWL with its round, the season
    and the round menu's options, and the notice when a newer round didn't load."""

    war: Any
    label: str | None = None
    round_no: int | None = None
    season: str | None = None
    rounds: Sequence[discord.SelectOption] = ()
    notice: str | None = None


class War(BaseCog):
    war = app_commands.Group(name="war", description="Current war, lineups and war history")
    caller = app_commands.Group(
        name="caller", description="Claim enemy bases in the current war", guild_only=True
    )
    stats = app_commands.Group(
        name="stats", description="War hit rates and defense hold rates", guild_only=True
    )

    async def _live_war(self, clan_tag: str):
        w = await self.coc.get_current_war(clan_tag)
        if w is None or state_value(w) == "notInWar":
            raise ResolveError(f"{await self._clan(clan_tag)} isn't in a war right now.")
        return w

    async def _war_or_stored(self, clan_tag: str) -> tuple[Any, bool]:
        """(the clan's current war, whether it's the bot's stored copy). While the API is down
        (maintenance, or it didn't answer), the latest war the bot stored, if it has one."""
        try:
            return await self._live_war(clan_tag), False
        except ResolveError:
            raise
        except Exception as e:
            if not api_down(e, self.bot):
                raise
            row = await war_repo.latest_stored_war(self.db, clan_tag)
            if row is None or row["state"] == "notInWar" or not war_repo.recent_war(row):
                raise  # nothing current to show: a war that ended long ago isn't "the current war"
            return await war_repo.stored_war_object(self.db, row), True

    def _from_records(self, war: Mapping[str, Any], failed: Exception | None) -> dict[str, Any]:
        """A stored war the game doesn't show (``failed``: why it couldn't be asked), for a page from the
        bot's records. While it's on, only under the notice that the API is down: a clan can make its war
        log private during a war, and the attacks from before that would look like all there are."""
        war = war_repo.by_the_clock(war)
        if war["state"] != "warEnded" and maintenance_notice(self.bot) is None:
            raise failed or ResolveError(NOT_SHOWN)
        return war

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*WAR_ITEMS, *STATS_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(*WAR_ITEMS, *STATS_ITEMS)

    async def render_page(
        self, guild_id: int | None, clan_tag: str, page: str, *, read: tuple[Any, bool] | None = None
    ) -> tuple[discord.Embed, discord.ui.View]:
        """The clan's current war (``read`` just now with ``_war_or_stored``, else read here) as the
        Overview, Lineup, Matchup or Attacks page, with the page buttons. During CWL it's the round's
        own page (/cwl round, /cwl lineup): the round number, the round menu, and the lineup and
        matchup of the round in preparation. That includes round 1's preparation day, when coc.py
        shows no current war yet."""
        try:
            w, stored = read or await self._war_or_stored(clan_tag)
        except ResolveError as not_in_war:
            cwl = self.bot.get_cog("CWL")
            if cwl is None:
                raise
            try:
                return await cwl.render_page(guild_id, clan_tag, page)
            except RoundNotLoaded:  # in a war, but it can't be read
                raise
            except (ResolveError, coc.ClashOfClansException):
                raise not_in_war from None
        cwl = self.bot.get_cog("CWL") if getattr(w, "is_cwl", False) else None
        if cwl is not None:
            return await cwl.render_page(guild_id, clan_tag, page)
        color = await guild_color(self.bot, guild_id)
        if page == "overview":
            e = war_overview_embed(w, clan_tag, color)
        elif page == "attacks":
            outside = await war_views.lineup_outside(self.db, w, clan_tag)
            e = attacks_embed(w, clan_tag, color, outside=outside)
        else:
            tags = [m.tag for side in (w.clan, w.opponent) for m in side.members]
            heroes = {} if stored else await war_views.HEROES.get(self.coc, tags)  # no API to ask
            if page == "lineup":
                e = lineup_embed(w, clan_tag, color, heroes=heroes or None)
            else:
                e = matchup_embed(w, clan_tag, color, heroes=heroes)
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        return with_notice(e, stored_notice(self.bot, stored)), war_page_view(page, clan_tag)

    async def render_attacks(
        self, guild_id: int | None, clan_tag: str, start: int | None
    ) -> tuple[discord.Embed, discord.ui.View]:
        """The Attacks page of the war that began at ``start`` (``war_views.war_start``; None: the
        clan's current war), for the button under /war remaining. Once the game has another war for
        the clan, or none, it's what the bot recorded (:meth:`_from_records`), without the buttons to the
        current war's pages."""
        if start is None:
            return await self.render_page(guild_id, clan_tag, "attacks")
        failed: Exception | None = None
        try:
            read = await self._war_or_stored(clan_tag)
            if war_views.war_start(read[0]) == start:
                return await self.render_page(guild_id, clan_tag, "attacks", read=read)
        except ResolveError:  # in no war now
            pass
        except API_ERRORS as e:
            failed = e
        ours = guild_id is not None and clan_tag in await self.db.get_guild_clans(guild_id)
        row = await war_repo.war_begun_at(self.db, clan_tag, start) if ours else None
        if row is None:
            raise failed or ResolveError("That war is over, and I have no record of its attacks.")
        w = await war_repo.stored_war_object(self.db, self._from_records(row, failed))
        outside = await war_views.lineup_outside(self.db, w, clan_tag)
        color = await guild_color(self.bot, guild_id)
        e = attacks_embed(w, clan_tag, color, label=war_label(row), outside=outside)
        return with_notice(e, maintenance_notice(self.bot)), discord.ui.View()

    async def _cwl_war(self, clan_tag: str) -> tuple[Any, ...] | None:
        """The clan's CWL round (as ``CWL.round_war`` gives it) when coc.py has no current war for
        it: during round 1's preparation day, in the minutes between two rounds, or when the round
        didn't load. None when the clan isn't in CWL either."""
        cwl = self.bot.get_cog("CWL")
        if cwl is None:
            return None
        try:
            return await cwl.round_war(clan_tag)
        except RoundNotLoaded:
            raise
        except (ResolveError, coc.ClashOfClansException):
            return None

    async def _read_war(
        self, clan_tag: str, round_no: int | None = None, season: str | None = None
    ) -> ReadWar:
        """The clan's war for /war remaining: during CWL the round on battle day, or ``round_no`` of
        the ``season``."""
        w, cwl_round = None, None
        if round_no is None:
            try:
                w, _ = await self._war_or_stored(clan_tag)
            except ResolveError:
                cwl_round = await self._cwl_war(clan_tag)
                if cwl_round is None:
                    raise
        if round_no is not None or getattr(w, "is_cwl", False):
            cwl = self.bot.get_cog("CWL")
            if cwl is None:
                raise ResolveError("CWL rounds can't be read right now. Try again soon.")
            cwl_round = await cwl.round_war(clan_tag, round_no, season=season, live=w)
        if cwl_round is None:
            return ReadWar(w)
        r, w, group_season, rounds, notice = cwl_round
        return ReadWar(w, f"CWL round {r}", r, group_season, rounds, notice)

    async def _pings(
        self, guild_id: int | None, left: Sequence[tuple[Mapping[str, Any], int]]
    ) -> tuple[dict[str, int], list[str]]:
        """For players with attacks left: the Discord user of each one who is on the server, and the lines
        that ping them and say whom that doesn't reach."""
        links = await self.db.links_for_tags([m["tag"] for m, _ in left])
        absent = await not_on_server(self.bot.get_guild(guild_id), links.values()) if links else set()
        here = {tag: user for tag, user in links.items() if user not in absent}
        if not here:
            return here, [NOBODY_PINGED]
        pings = dict.fromkeys(f"<@{here[m['tag']]}>" for m, _ in left if m["tag"] in here)
        away = [plain_name(m["name"], m["tag"]) for m, _ in left if links.get(m["tag"]) in absent]
        return here, [" ".join(pings), *not_pinged_lines(away, len(left) - len(links))]

    async def render_remaining(
        self,
        guild_id: int | None,
        clan_tag: str,
        mention: bool,
        *,
        round_no: int | None = None,
        season: str | None = None,
        read: ReadWar | None = None,
    ) -> tuple[list[str], discord.Embed, discord.ui.View]:
        """(lines, embed, view) for who still has attacks in the clan's war (who missed, once it
        has ended). During CWL: the round on battle day, or ``round_no`` from the round menu, with
        the menu. ``read``: that war, when it was read just now. With ``mention`` on battle day, each
        player's linked Discord user is named in the embed, which never notifies, and the ``lines`` for
        the message above it ping them; without ``mention`` there are none."""
        read = read or await self._read_war(clan_tag, round_no, season)
        w, r = read.war, read.round_no
        ours, _ = war_sides(w, clan_tag)
        state = state_value(w)
        per = getattr(w, "attacks_per_member", None) or (1 if w.is_cwl else 2)
        pos = war_repo.war_ranks(ours.members)
        members = [
            {"tag": m.tag, "name": m.name, "map_position": pos[m.tag], "town_hall": m.town_hall}
            for m in ours.members
        ]
        attacks = [
            {"attacker_tag": a.attacker_tag}
            for a in getattr(w, "attacks", None) or []
            if a.attacker_tag in pos
        ]
        left = war_repo.remaining_attacks(members, attacks, per)
        # Pings only while there's something to do: not before battle day, not once it's over, and
        # not from the bot's stored copy while the API is down (its attacks may be behind).
        stored = getattr(w, "stored", False)
        links, lines = {}, []
        if mention and state == "inWar" and left:
            links, lines = ({}, [NOT_ON_STORED]) if stored else await self._pings(guild_id, left)
        title = "Missed attacks" if state == "warEnded" else "Remaining attacks"
        e = await make_embed(self.bot, guild_id, title=title)
        outside = await war_views.lineup_outside(self.db, w, clan_tag)
        remaining_embed(e, w, clan_tag, left, links, label=read.label, outside=outside)
        if maintenance_notice(self.bot) is None:  # make_embed shows an outage itself
            with_notice(e, read.notice or (STORED_NOTICE if stored else None))
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        server = guild_id is not None and clan_tag in await self.db.get_guild_clans(guild_id)
        view = remaining_view(
            clan_tag,
            mention and state == "inWar" and not stored,
            season=read.season,
            picked_round=r if round_no is not None else None,
            cwl_round=r,
            start=war_views.war_start(w),
            attacks=state != "preparation",
            season_missed=server,
            rounds=read.rounds,
        )
        return lines, e, view  # make_embed already shows any maintenance notice

    async def _account(self, tag: str, *, typed: bool) -> AccountWar:
        """An account with its name, Town Hall and clan; while the game can't be asked, as the bot last
        read them. ``typed``: a tag nobody has raises ``coc.NotFound``, which ``send_error`` explains."""
        try:
            p = await self.coc.get_player(tag)
        except coc.NotFound:
            if typed:
                raise
            return AccountWar(tag, why="couldn't be found")
        except API_ERRORS:
            p = await self.db.get_player_row(tag)
            if p is None:
                return AccountWar(tag, state="unseen", why="couldn't be read right now")
            clan = await self.db.get_clan_row(p["clan_tag"]) if p["clan_tag"] else None
            name = clan["name"] if clan else p["clan_tag"]
            return AccountWar(tag, p["name"], p["town_hall"], p["clan_tag"], name, stored=True)
        clan = p.clan
        return AccountWar(
            tag,
            p.name,
            getattr(p, "town_hall", None),
            clan.tag if clan else None,
            clan.name if clan else None,
        )

    async def _account_wars(self, tags: Sequence[str], *, typed: bool = False) -> list[AccountWar]:
        """Where each account is at war right now (its clan's current war: during CWL, the round
        on battle day) and how many attacks it has left. One read per account and per clan; while the
        API is down, what the bot has stored of them. ``typed``: see :meth:`_account`."""

        async def current(clan: str) -> tuple[Any, int | None] | str | None:
            """(the clan's war, its CWL round if that's known), None when it isn't in one, or why the bot
            can't tell."""
            unread = "its war couldn't be read right now"
            try:
                try:
                    w, _ = await self._war_or_stored(clan)
                    return w, None
                except ResolveError:  # no current war
                    cwl_war = await self._cwl_war(clan)
            except coc.PrivateWarLog:
                return "war log is private"
            except (RoundNotLoaded, *API_ERRORS):
                return unread
            if cwl_war is None:
                return None
            round_no, w, _, _, not_loaded = cwl_war
            return unread if not_loaded else (w, round_no)

        accounts = await asyncio.gather(*(self._account(t, typed=typed) for t in tags))
        clans = list(dict.fromkeys(a.clan_tag for a in accounts if a.clan_tag))
        wars = dict(zip(clans, await asyncio.gather(*(current(c) for c in clans)), strict=True))
        for a in accounts:
            if a.why:
                continue
            if a.clan_tag is None:
                a.why = "not in a clan"
                continue
            read = wars[a.clan_tag]
            if read is None:
                a.why = "not in a war"
                continue
            if isinstance(read, str):
                a.state, a.why = "unseen", read
                continue
            w, round_no = read
            a.stored = a.stored or getattr(w, "stored", False)
            ranks = war_repo.war_ranks(war_sides(w, a.clan_tag)[0].members)
            if a.tag not in ranks:
                a.why = "not in this war's lineup"
                continue
            a.position, a.war = ranks[a.tag], account_war_line(w, a.clan_tag, a.clan, round_no)
            per = getattr(w, "attacks_per_member", None) or (1 if getattr(w, "is_cwl", False) else 2)
            used = sum(1 for x in getattr(w, "attacks", None) or [] if x.attacker_tag == a.tag)
            a.left = max(per - used, 0)
            state = state_value(w)
            if state == "preparation":
                a.state = "prep"
            elif state == "inWar":
                a.state = "left" if a.left else "done"
            else:
                a.state = "over"
                if not getattr(w, "all_seen", True):  # it may have attacked
                    a.left = 0
        return accounts

    async def render_accounts(
        self,
        guild_id: int | None,
        tags: Sequence[str],
        *,
        user_id: int | None = None,
        typed: bool = False,
    ) -> tuple[discord.Embed, discord.ui.View]:
        """/war remaining player/user: the accounts' attacks left wherever they're at war, with 🔄.
        ``typed``: see :meth:`_account`."""
        accounts = await self._account_wars(tags, typed=typed)
        e = await make_embed(self.bot, guild_id, title="Remaining attacks")
        accounts_remaining_embed(e, accounts, user_id)
        if maintenance_notice(self.bot) is None:  # make_embed shows an outage itself
            with_notice(e, STORED_NOTICE if any(a.stored for a in accounts) else None)
        e.timestamp = discord.utils.utcnow()
        return e, accounts_view(user_id, None if user_id else tags[0])

    async def _picked_war(self, guild_id: int | None, war_id: int) -> dict[str, Any]:
        """The stored war with this number, which has to be one of the server's clans'."""
        w = await war_repo.stored_war(self.db, war_id)
        if w is None:
            raise ResolveError("That war isn't stored. Pick one from the list.")
        if guild_id is None or w["clan_tag"] not in await self.db.get_guild_clans(guild_id):
            raise ResolveError("That war isn't one of this server's clans'. Pick one from the list.")
        return w

    async def _as_the_game_has_it(self, w: Mapping[str, Any]) -> tuple[ReadWar | None, Exception | None]:
        """(a stored war as the game shows it, None): the clan's war that's on, or a round of its CWL
        season, also one that's over. (None, None) when the game no longer has it, (None, the error) when
        it can't be asked."""
        if w["war_type"] == "cwl":
            round_no, season = w["cwl_round"], w["cwl_season"]
        elif w["state"] == "warEnded":
            return None, None
        else:
            round_no = season = None
        try:
            read = await self._read_war(w["clan_tag"], round_no, season)
        except ResolveError:  # in no war now
            return None, None
        except API_ERRORS as e:
            return None, e
        return (read if war_views.war_start(read.war) == war_repo.stored_war_start(w) else None), None

    async def render_picked(
        self, guild_id: int | None, war_id: int, mention: bool
    ) -> tuple[list[str], discord.Embed, discord.ui.View]:
        """(lines, embed, view) for a war picked from the list, as :meth:`render_remaining` gives them:
        the live page with its buttons while the game has the war, else what the bot recorded."""
        w = await self._picked_war(guild_id, war_id)
        read, failed = await self._as_the_game_has_it(w)
        state = state_value(read.war) if read else self._from_records(w, failed)["state"]
        if mention:
            refuse_once_over(state)
        if read is None:
            e, view = await self.render_stored(guild_id, war_id)
            return [NOT_ON_STORED] if mention and state == "inWar" else [], e, view
        return await self.render_remaining(
            guild_id, w["clan_tag"], mention, round_no=w["cwl_round"], read=read
        )

    async def render_stored(self, guild_id: int | None, war_id: int) -> tuple[discord.Embed, discord.ui.View]:
        """/war remaining for a stored war: who missed once it has ended (or who's left), from what
        the bot recorded."""
        w = war_repo.by_the_clock(await self._picked_war(guild_id, war_id))
        lineup = await war_repo.war_members(self.db, war_id, opponent=False)
        members = [
            {"tag": m["player_tag"], "name": m["name"], "map_position": i, "town_hall": m["town_hall"]}
            for i, m in enumerate(lineup, 1)
        ]
        made = [a for a in await war_repo.war_attacks(self.db, war_id) if not a["is_opponent"]]
        per = war_repo.attacks_per(w)
        left = war_repo.remaining_attacks(members, [{"attacker_tag": a["attacker_tag"]} for a in made], per)
        title = "Missed attacks" if w["state"] == "warEnded" else "Remaining attacks"
        e = await make_embed(self.bot, guild_id, title=title)
        ended = w["end_time"] if w["state"] == "warEnded" else None
        outside = await war_repo.outside_clan(self.db, w["clan_tag"], [m["tag"] for m, _ in left], ended)
        stored_remaining_embed(e, w, left, [a["stars"] for a in made], outside)
        view = discord.ui.View(timeout=None)
        if w["state"] != "preparation":
            view.add_item(war_views.WarAttacksButton(w["clan_tag"], war_repo.stored_war_start(w)))
        view.add_item(war_views.SeasonMissedButton(w["clan_tag"], cwl=w.get("war_type") == "cwl"))
        return e, view

    async def render_last_missed(
        self, guild_id: int | None, clan_tag: str
    ) -> tuple[discord.Embed, discord.ui.View]:
        """Who missed attacks in the clan's latest ended war."""
        w = await war_repo.last_ended_war(self.db, clan_tag)
        if w is None:
            raise ResolveError(f"No ended war of {await self._clan(clan_tag)} is stored yet.")
        return await self.render_stored(guild_id, w["id"])

    # ------------------------------------------------------------------ /war

    @war.command(name="current", description="Score, timers and Town Hall matchup of the current war")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(clan=CLAN_OPTION)
    async def current(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "overview")
        await interaction.followup.send(embed=e, view=view)

    @war.command(
        name="lineup",
        description="Both lineups with hero levels and the best attack on each base (CWL: the next round)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(clan=CLAN_OPTION)
    async def lineup(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "lineup")
        await interaction.followup.send(embed=e, view=view)

    @war.command(name="remaining", description="Who still has war attacks left, or who missed them")
    @app_commands.describe(
        clan=CLAN_OPTION,
        kind="Who still has attacks (default), or who missed in the clan's last war",
        war_id="One of the clan's recent wars: who missed, or still has attacks (default: the current war)",
        player="One account's attacks left, wherever it's at war (default: the whole clan)",
        user="This user's linked accounts and their attacks left (default: the whole clan)",
        mention="Ping the linked Discord users on battle day (Bot Managers only; default: no)",
    )
    @app_commands.rename(kind="type", war_id="war")
    @app_commands.choices(kind=REMAINING_TYPES)
    @app_commands.autocomplete(clan=clan_autocomplete, war_id=war_autocomplete, player=player_autocomplete)
    async def remaining(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        kind: app_commands.Choice[str] | None = None,
        war_id: str | None = None,
        player: str | None = None,
        user: discord.User | None = None,
        mention: bool = False,
    ) -> None:
        missed = kind is not None and kind.value == "missed"
        if mention:
            await require(interaction, "bot")  # pings up to 50 people
            if player or user:
                raise ResolveError(
                    "`mention` pings a clan's players. Leave out `player` and `user` to use it."
                )
            if missed:
                raise ResolveError(f"{FOR_ATTACKS_LEFT} Nobody can make up a missed one.")
        if player or user:  # accounts, wherever they're at war
            if missed or war_id:
                raise ResolveError(
                    "`type` and `war` are for a whole clan. "
                    "One player's missed attacks are in `/war history`."
                )
            tags = await resolve_player_tags(interaction, player, user)
            await interaction.response.defer()
            user_id = None if player else (user or interaction.user).id
            e, view = await self.render_accounts(
                interaction.guild_id, tags, user_id=user_id, typed=bool(player)
            )
            await interaction.followup.send(
                embed=e, view=view, allowed_mentions=discord.AllowedMentions.none()
            )
            return
        lines: list[str] = []
        if war_id:  # a stored war picked from the list
            if not war_id.isdigit():
                raise ResolveError("Pick a war from the list.")
            await interaction.response.defer()
            lines, e, view = await self.render_picked(interaction.guild_id, int(war_id), mention)
        else:
            tag = await resolve_clan(interaction, clan, must_be_tracked=False)
            await interaction.response.defer()
            if missed:
                e, view = await self.render_last_missed(interaction.guild_id, tag)
            else:
                read = await self._read_war(tag)
                if mention:
                    refuse_once_over(state_value(read.war))
                lines, e, view = await self.render_remaining(interaction.guild_id, tag, mention, read=read)
        # Mentions inside an embed never notify anyone, so the pings go in the message itself.
        chunks = [c.rstrip("\n") for c in chunk_lines(lines, 1990)]
        allowed = discord.AllowedMentions(everyone=False, roles=False, users=bool(lines))
        await interaction.followup.send(
            content=chunks[0] or None, embed=e, view=view, allowed_mentions=allowed
        )
        for text in chunks[1:]:
            await interaction.followup.send(content=text, allowed_mentions=allowed)

    @war.command(name="log", description="Recent war results from the in-game war log")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(
        clan=CLAN_OPTION,
        count="How many wars to show (default: 10)",
    )
    async def log(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        count: app_commands.Range[int, 1, 25] = 10,
    ) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        entries = list(await self.coc.get_war_log(tag, limit=count))[:count]
        clan_row = await self.db.get_clan_row(tag)
        ours = entries[0].clan if entries else None  # the log's own clan
        name = (clan_row["name"] if clan_row else None) or getattr(ours, "name", None) or tag
        badge = (clan_row["badge_url"] if clan_row else None) or side_badge(ours)
        e = await make_embed(self.bot, interaction.guild_id, title="War log")
        war_log_embed(e, entries)
        await interaction.followup.send(embed=set_clan(e, name, tag, badge))

    @war.command(
        name="history",
        description="A player's war attacks and defenses: stars, three-star rate, recent attacks",
    )
    @app_commands.describe(
        player=PLAYERS_OPTION,
        user=USERS_OPTION,
        period="Which time to count (default: the last 90 days)",
        war_type=DEFAULT_TYPE_HELP,
    )
    @app_commands.choices(period=PERIOD_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(player=player_autocomplete)
    async def history(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        period: app_commands.Choice[str] | None = None,
        war_type: app_commands.Choice[str] | None = None,
    ) -> None:
        tags = await resolve_player_tags(interaction, player, user)
        time = period_bounds(period.value if period else "90d")
        kind = war_type.value if war_type else war_repo.COMPETITIVE
        h = await war_repo.player_war_history(
            self.db,
            tags,
            since=time.since,
            until=time.until,
            war_type=kind,
        )
        if player and not h.wars and await answered_not_followed(interaction, tags[0]):
            return
        names = await war_repo.player_names(self.db, tags)
        name = (
            names.get(tags[0], tags[0])
            if len(tags) == 1
            else f"{escape((user or interaction.user).display_name)} ({len(tags)} accounts)"
        )
        color = await guild_color(self.bot, interaction.guild_id)
        tag = tags[0] if len(tags) == 1 else None
        accounts = {t: names.get(t, t) for t in tags}
        e = history_embed(name, time, h, color, accounts=accounts, tag=tag, kind_label=war_type_label(kind))
        await send_answer(interaction, embed=with_notice(e, maintenance_notice(self.bot)))

    # ------------------------------------------------------------------ /caller

    async def _caller_war(
        self, interaction: discord.Interaction, clan: str | None, *, claims: bool = False
    ) -> dict:
        """The clan's war that is on or in preparation. ``claims``: the command is about those already
        made, so once the war is over it says what became of them."""
        tag = await resolve_clan(interaction, clan)
        w = await war_repo.current_war(self.db, tag)
        if w is not None and w["state"] != "warEnded":
            return w
        if await war_repo.private_war_logs(self.db, [tag]):
            raise ResolveError(
                f"{await self._clan(tag)} has a private war log, so I can't see its wars. "
                + make_log_public(1)
            )
        if w is not None and claims:
            opponent = escape(w["opponent_name"], w["opponent_tag"] or MISSING)
            raise ResolveError(f"The war against **{opponent}** is over, and its claims with it.")
        raise ResolveError(
            "No active war found for that clan yet (it may take a couple of minutes to appear)."
        )

    async def _check_claim(self, interaction: discord.Interaction, w: dict, position: int) -> dict | None:
        """Refuse a base with three stars, or one somebody else claimed: until that claim is over, only
        they, whoever claimed it for them or a manager may change it. Returns the claim that may be
        replaced, if there is one."""
        enemies = await war_repo.war_members(self.db, w["id"], opponent=True)
        base = {m["player_tag"] for m in enemies if m["map_position"] == position}
        hits = [a for a in await war_repo.war_attacks(self.db, w["id"]) if a["defender_tag"] in base]
        if any(a["stars"] == 3 for a in hits):
            raise ResolveError(f"Base {position} already has three stars.")
        callers = await war_repo.get_callers(self.db, interaction.guild_id, w["id"])
        claim = next((c for c in callers if c["position"] == position), None)
        if claim is None or interaction.user.id in (claim["user_id"], claim["assigned_by"]):
            return claim
        attacked = await war_repo.attacked_bases(self.db, w["id"])
        if war_repo.claim_over(claim, attacked, war_repo.attacks_per(w)):
            return claim
        if not await has_permission(interaction, "bot"):
            whose = await self._claimed_by(interaction.guild, claim)
            raise ResolveError(f"Base {position} is already claimed {whose}")
        return claim

    async def _claimed_by(self, guild: discord.Guild | None, claim: dict) -> str:
        """Whose claim it is and who can clear it. A player nobody in the server has linked can't do that
        themselves: whoever claimed the base for them can (nobody, once they left or deleted their data)."""
        user, maker, tag = claim["user_id"], claim["assigned_by"], claim["player_tag"]
        here = await on_server(guild, [u for u in (user, maker) if u])
        if user in here:
            return f"by <@{user}>. They or a manager can clear it."
        whose = f"by {AN_OUTSIDER}"
        if tag:
            whose = f"for **{escape((await war_repo.player_names(self.db, [tag])).get(tag), tag)}**"
        return f"{whose}. {f'<@{maker}> or a' if maker in here else 'A'} manager can clear it."

    async def _attacker(
        self, interaction: discord.Interaction, w: dict, position: int, player: str
    ) -> tuple[str | None, int | None]:
        """(the account that will attack the base, its Discord user if it's linked): the ``player``
        typed, or the first account of whoever is asking (or of the user they mention) that can.
        Somebody without a linked account claims as themselves."""
        members = await war_repo.war_members(self.db, w["id"], opponent=False)
        lineup = {m["player_tag"]: m["name"] for m in members}
        user = mentioned_user(player) if player else interaction.user.id
        if user is None:  # a name means the player in this war, whoever else is called that
            tags = [tag for tag, name in lineup.items() if (name or "").casefold() == player.casefold()]
            if len(tags) != 1:
                tags = [await resolve_player(interaction, player)]
        else:
            tags = await self.db.get_linked_tags(user)
            if not tags and user == interaction.user.id:
                return None, user
            if not tags:
                raise ResolveError(no_accounts(interaction, user, "", "Give a player tag instead."))
        attacked, per = await war_repo.attacked_bases(self.db, w["id"]), war_repo.attacks_per(w)
        names = {**await war_repo.player_names(self.db, tags), **lineup}
        clan = await self._clan(w["clan_tag"])
        why = {}
        for tag in tags:
            name, made = f"**{escape(names.get(tag), tag)}**", attacked.get(tag, [])
            if tag not in lineup:
                why[tag] = f"{name} isn't in the lineup of {clan}'s war, so it can't attack there."
            elif len(made) >= per:
                why[tag] = f"{name} has no attack left in this war."
            elif position in made:
                why[tag] = (
                    f"{name} has already attacked base {position}. "
                    "Nobody can attack the same base twice in a war."
                )
            else:
                return tag, (await self.db.links_for_tags([tag])).get(tag)
        here = [tag for tag in tags if tag in lineup]
        if user is None or len(here) == 1:
            raise ResolveError(why[(here or tags)[0]])
        whose = "your" if user == interaction.user.id else f"<@{user}>'s"
        if here:
            raise ResolveError(
                f"None of {whose} accounts in this war can attack base {position}: "
                "they have no attack left or attacked it already."
            )
        raise ResolveError(
            f"None of {whose} linked accounts is in the lineup of {clan}'s war. "
            "Pick the attacking account with `player`."
        )

    @caller.command(name="assign", description="Claim an enemy base in the current war")
    @app_commands.describe(
        position="Enemy map position",
        player="Who attacks (default: your own account in this war)",
        note="Short note for the others (optional)",
        clan=CLAN_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete, player=attacker_autocomplete)
    async def caller_assign(
        self,
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1, 50],
        player: str | None = None,
        note: app_commands.Range[str, 1, 200] | None = None,
        clan: str | None = None,
    ) -> None:
        w = await self._caller_war(interaction, clan)
        if position > (w["team_size"] or 50):
            raise ResolveError(f"This war only has {w['team_size']} bases.")
        claim = await self._check_claim(interaction, w, position)
        tag, owner = await self._attacker(interaction, w, position, (player or "").strip())
        while not await war_repo.set_caller(
            self.db,
            interaction.guild_id,
            w["id"],
            position,
            player_tag=tag,
            user_id=owner,
            note=note,
            assigned_by=interaction.user.id,
            replaces=claim,
        ):  # somebody was quicker: whose is it now?
            claim = await self._check_claim(interaction, w, position)
        await self._show_callers(interaction, w)

    @caller.command(name="clear", description="Remove a claim (or all claims) in the current war")
    @app_commands.describe(
        position="Enemy map position (leave empty to clear every claim: Bot Managers only)",
        clan=CLAN_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def caller_clear(
        self,
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1, 50] | None = None,
        clan: str | None = None,
    ) -> None:
        w = await self._caller_war(interaction, clan, claims=True)
        if position is None:
            await require(interaction, "bot")
        else:
            existing = [
                c
                for c in await war_repo.get_callers(self.db, interaction.guild_id, w["id"])
                if c["position"] == position
            ]
            if (
                existing
                and interaction.user.id not in (existing[0]["user_id"], existing[0]["assigned_by"])
                and not await has_permission(interaction, "bot")
            ):
                raise ResolveError("Only the person who claimed that base (or a manager) can clear it.")
        n = await war_repo.clear_caller(self.db, interaction.guild_id, w["id"], position)
        await self._show_callers(interaction, w, f"Cleared {plural(n, 'claim')}.")

    @caller.command(name="list", description="Show claimed bases in the current war")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(clan=CLAN_OPTION)
    async def caller_list(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        w = await self._caller_war(interaction, clan, claims=True)
        await self._show_callers(interaction, w)

    async def _show_callers(self, interaction: discord.Interaction, w: dict, text: str | None = None) -> None:
        await interaction.response.defer()  # Discord may have to say who is in the server
        await interaction.followup.send(text, embed=await self._callers_embed(interaction, w))

    async def _callers_embed(self, interaction: discord.Interaction, w: dict) -> discord.Embed:
        callers = await war_repo.get_callers(self.db, interaction.guild_id, w["id"])
        here = await on_server(interaction.guild, [c["user_id"] for c in callers if c["user_id"]])
        callers = [c if c["user_id"] in here else {**c, "user_id": None} for c in callers]
        enemies = {m["map_position"]: m for m in await war_repo.war_members(self.db, w["id"], opponent=True)}
        attacks = await war_repo.war_attacks(self.db, w["id"])
        best: dict[str, int] = {}
        for a in attacks:
            if not a["is_opponent"]:
                best[a["defender_tag"]] = max(best.get(a["defender_tag"], 0), a["stars"])
        attacked, per = await war_repo.attacked_bases(self.db, w["id"]), war_repo.attacks_per(w)
        over = {c["position"] for c in callers if war_repo.claim_over(c, attacked, per)}
        names = await war_repo.player_names(self.db, [c["player_tag"] for c in callers if c["player_tag"]])
        name, badge = w.get("clan_name"), w.get("clan_badge_url")
        if not name or not badge:  # wars stored before the clan's name and badge were
            row = await self.db.get_clan_row(w["clan_tag"])
            name = name or (row["name"] if row else None)
            badge = badge or (row["badge_url"] if row else None)
        e = await make_embed(self.bot, interaction.guild_id)
        w = {**w, "clan_name": name, "clan_badge_url": badge}
        return calls_embed(e, w, callers, enemies, best, names, over)

    # ------------------------------------------------------------------ /stats

    @stats.command(name="attacks", description="Three-star rate of each player's war attacks")
    @app_commands.describe(
        clans=CLANS_OPTION,
        period=PERIOD_OPTION,
        war_type=DEFAULT_TYPE_HELP,
        town_hall="Only attackers of this Town Hall (default: every Town Hall)",
        min_attacks="Only players with at least this many attacks (default: everyone)",
    )
    @app_commands.choices(period=PERIOD_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def stats_attacks(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        period: app_commands.Choice[str] | None = None,
        war_type: app_commands.Choice[str] | None = None,
        town_hall: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        min_attacks: app_commands.Range[int, 1, 100] | None = None,
    ) -> None:
        await self._stats(interaction, "attacks", clans, period, war_type, town_hall, min_attacks)

    @stats.command(name="defense", description="How often each player's base held in war (not tripled)")
    @app_commands.describe(
        clans=CLANS_OPTION,
        period=PERIOD_OPTION,
        war_type=DEFAULT_TYPE_HELP,
        town_hall="Only defenders of this Town Hall (default: every Town Hall)",
    )
    @app_commands.choices(period=PERIOD_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def stats_defense(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        period: app_commands.Choice[str] | None = None,
        war_type: app_commands.Choice[str] | None = None,
        town_hall: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
    ) -> None:
        await self._stats(interaction, "defense", clans, period, war_type, town_hall)

    async def _stats(
        self,
        interaction: discord.Interaction,
        board: str,
        clans: str | None,
        period: app_commands.Choice[str] | None,
        war_type: app_commands.Choice[str] | None,
        town_hall: int | None,
        least: int | None = None,
    ) -> None:
        """Answer /stats attacks or defense with the first page of its list."""
        tags = await resolve_clans(interaction, clans)  # says so before deferring when one is unknown
        await interaction.response.defer()
        shown = Shown(
            board,
            tuple(tags) if clans else (),
            period_bounds(period.value if period else None).id,
            war_type.value if war_type else war_repo.COMPETITIVE,
            town_hall or 0,
            least or 0,
        )
        e, view = await self.render_stats(interaction.guild_id, shown)
        await interaction.followup.send(embed=e, view=view)

    async def render_stats(self, guild_id: int | None, shown: Shown) -> tuple[discord.Embed, discord.ui.View]:
        """A page of /stats attacks or defense, for the command as for a press under it: the totals of
        everybody, up to :data:`PER_PAGE` players, and since when their wars are counted."""
        here = {r["clan_tag"]: r for r in await self.db.get_guild_clan_rows(guild_id)}
        clan_names = {tag: r["name"] for tag, r in here.items()}
        if here.keys() <= set(shown.clans):  # each of them was picked by hand
            shown = shown._replace(clans=())
        tags, period = list(shown.clans or here), period_bounds(shown.period)
        kind, attacks = war_type_label(shown.war_type), shown.board == "attacks"
        counted = {"since": period.since, "until": period.until, "war_type": shown.war_type}
        ranking = war_repo.attack_leaderboard if attacks else war_repo.defense_leaderboard
        everyone = await ranking(self.db, tags, **counted, town_hall=shown.town_hall or None)
        wars = await war_repo.count_wars(self.db, tags, **counted)
        names = await war_repo.player_names(self.db, [t for t, _ in everyone])
        known = [{"player_tag": t, "name": names.get(t)} for t, _ in everyone]
        players = {p["player_tag"]: p for p in await stats_repo.with_gone(self.db, tags, known)}
        same = same_names(players.values())

        listed = [r for r in everyone if r[1].attacks >= shown.least] if shown.least else everyone
        pages = max(1, math.ceil(len(listed) / PER_PAGE))
        turns = shown.has_buttons(pages)  # else only the first page can be seen
        shown = shown._replace(page=min(max(shown.page, 1), pages) if turns else 1)
        start = (shown.page - 1) * PER_PAGE
        rows = listed[start : start + PER_PAGE]

        above = []
        if everyone:  # the totals count them all, whoever a minimum or the page leaves out
            above.append(attack_totals(everyone) if attacks else defense_totals(everyone))
        elif wars:
            above.append(f"No war {'attacks' if attacks else 'defenses'} recorded for these filters.")
        else:
            above.append(no_history_text(kind, period.reach))
        on_page = [players[t] for t, _ in rows]
        named: list[Mapping[str, Any]] = []
        idle = [(players[t], s) for t, s in everyone if not s.attacks] if attacks else []
        if idle and (pages > 1 or shown.least):  # else the table shows them all
            line, named = never_attacked_line(idle, same, shown.town_hall)
            above.append(line)
        text = picked_line(tags, clan_names) + "\n".join(above)

        table, note = "", left_note([*on_page, *named], "the clan" if len(tags) == 1 else "the clans")
        if rows:
            draw = attack_rank_table if attacks else defense_rank_table
            table = draw(
                rows,
                names,
                first=start + 1,
                limit=DESCRIPTION_LIMIT - len(text) - len(note) - 1,
                tails=name_marks(on_page, same),
            )
        elif everyone:
            table = f"Nobody made {plural(shown.least, 'attack')} or more."
        table += note
        since = await since_text(self.db, tags, clan_names, period.window, shown.war_type)
        small = fit_lines(since.splitlines(), DESCRIPTION_LIMIT - len(text) - len(table) - 2)

        e = await make_embed(
            self.bot,
            guild_id,
            title="War hit rates (3★)" if attacks else "War defense hold rates (not tripled)",
            description="\n".join(part for part in (text, table, small) if part),
        )
        view = stats_view(shown, pages, list(clan_names.items()))
        count = ""
        if pages > 1:
            count = f"{len(listed)} players{SEP}Page {shown.page}/{pages}"
            if not turns:
                count = f"top {PER_PAGE} of {len(listed)} players"
        if wars:  # else the page has only a sentence, which names the time and the kind of wars
            e.set_footer(
                text=stats_footer(
                    kind,
                    period.label,
                    wars,
                    shown.town_hall,
                    least=shown.least,
                    key=STATS_KEYS[shown.board] if rows else "",
                    players=count,
                )
            )
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        if len(tags) == 1:
            set_clan(e, clan_names.get(tags[0]), tags[0], here[tags[0]]["badge_url"])
        return e, view


async def setup(bot) -> None:
    await bot.add_cog(War(bot))
