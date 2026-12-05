"""Clan War League views and season stats.

Live views (round, lineup, group standings, TH spread) query the league group on demand;
season stats and history come from wars the collector stored.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import coc
import discord
from discord import app_commands

from clashhero.cogs import _war_views as war_views
from clashhero.cogs._base import BaseCog
from clashhero.cogs._war_embeds import (
    add_fields,
    cwl_attacks_summary,
    cwl_group_fields,
    cwl_member_table,
    cwl_stars_summary,
    escape,
    fill_cwl_history,
    lineup_embed,
    matchup_embed,
    resolve_player_tags,
    set_clan,
    side_badge,
    standings_description,
    state_value,
    war_overview_embed,
    with_notice,
)
from clashhero.cogs._war_views import CWL_ITEMS, cwl_page_view, round_options
from clashhero.repos import war as war_repo
from clashhero.services import cards, icons
from clashhero.services.emojis import war_league_key
from clashhero.utils.fmt import MISSING, guild_color, maintenance_notice, make_embed, player_link
from clashhero.utils.resolve import ResolveError, clan_autocomplete, player_autocomplete, resolve_clan
from clashhero.utils.seasons import cwl_season_id
from clashhero.utils.style import ICONS

log = logging.getLogger(__name__)

SEASON_RE = re.compile(r"^\d{4}-\d{2}$")
NOT_STARTED = ("preparation", "notInWar", "None")


def _season(raw: str | None) -> str:
    if not raw:
        return cwl_season_id()
    if not SEASON_RE.match(raw.strip()):
        raise ResolveError("Season must look like `2026-11`.")
    return raw.strip()


def war_to_standing_row(war: Any) -> dict:
    """Flatten a coc ClanWar for repos.war.cwl_standings."""
    return {
        "clan_tag": war.clan.tag,
        "clan_name": war.clan.name,
        "clan_stars": war.clan.stars,
        "clan_destruction": war.clan.destruction,
        "clan_attacks": war.clan.attacks_used,
        "opp_tag": war.opponent.tag,
        "opp_name": war.opponent.name,
        "opp_stars": war.opponent.stars,
        "opp_destruction": war.opponent.destruction,
        "opp_attacks": war.opponent.attacks_used,
        "team_size": war.team_size,
        "state": state_value(war),
    }


def season_title(season: str | None) -> str:
    """``2026-11`` -> ``November 2026``."""
    try:
        return datetime.strptime(season or "", "%Y-%m").strftime("%B %Y")
    except ValueError:
        return season or MISSING


def current_round(rounds: Sequence[Sequence[dict]]) -> int:
    """Latest round (1-based) with a war that has started, 0 before the first battle day."""
    return max(
        (i + 1 for i, wars in enumerate(rounds) if any(w.get("state") not in NOT_STARTED for w in wars)),
        default=0,
    )


def cwl_movement(rounds: Sequence[Sequence[dict]]) -> dict[str, str]:
    """'up' / 'down' / 'same' per clan tag: its rank after the latest finished round against its
    rank one round earlier (cwl_standings order). Clans missing from either are left out; with
    fewer than two finished rounds there is nothing to compare."""
    finished = [
        i for i, wars in enumerate(rounds) if wars and all(w.get("state") == "warEnded" for w in wars)
    ]
    if not finished or finished[-1] < 1:
        return {}
    last = finished[-1]

    def ranks(upto: int) -> dict[str, int]:
        wars = [w for rnd in rounds[:upto] for w in rnd]
        return {s.tag: i for i, s in enumerate(war_repo.cwl_standings(wars))}

    now, before = ranks(last + 1), ranks(last)
    out = {}
    for tag, rank in now.items():
        if tag in before:
            out[tag] = "up" if rank < before[tag] else "down" if rank > before[tag] else "same"
    return out


def pick_round(
    rounds: Sequence[tuple[int, Any | None]], round_no: int | None, *, prefer_prep: bool
) -> tuple[int, Any]:
    """(round, our war) to show. ``rounds``: (round number, our war, or None when it couldn't be
    loaded) for every round that has started, oldest first. ``round_no`` when given; else the
    newest round when ``prefer_prep`` (the one in preparation while there is one: what a lineup
    is for), else the newest round whose battle has started."""
    if round_no:
        for r, w in rounds:
            if r == round_no:
                if w is None:
                    raise ResolveError(
                        f"Couldn't load round {r} from Clash of Clans right now. Try again soon."
                    )
                return r, w
        if not rounds:
            raise ResolveError("No CWL round has started yet.")
        so_far = f"{rounds[0][0]}–{rounds[-1][0]}" if len(rounds) > 1 else str(rounds[0][0])
        raise ResolveError(f"Round {round_no} hasn't started yet. Rounds so far: {so_far}.")
    wars = [(r, w) for r, w in rounds if w is not None]
    if not wars:
        if rounds:
            raise ResolveError(
                "Couldn't load this clan's CWL rounds from Clash of Clans right now. Try again soon."
            )
        raise ResolveError("No CWL round has started yet.")
    if prefer_prep:
        return wars[-1]
    started = [(r, w) for r, w in wars if state_value(w) != "preparation"]
    return started[-1] if started else wars[-1]


class CWL(BaseCog):
    cwl = app_commands.Group(name="cwl", description="Clan War League rounds, standings and stats")

    # ------------------------------------------------------------------ API helpers

    async def _group(self, clan_tag: str):
        try:
            group = await self.coc.get_league_group(clan_tag)
        except coc.NotFound:  # the API's answer outside CWL, not a bad tag
            group = None
        if group is None:
            raise ResolveError("That clan isn't in a CWL group right now.")
        return group

    @staticmethod
    def _round_tags(group: Any) -> list[list[str]]:
        return [[t for t in rnd if t and t != "#0"] for rnd in (group.rounds or [])]

    async def _round_wars(self, clan_tag: str, tags: list[str]) -> list[Any]:
        if not tags:
            return []
        return [w async for w in self.coc.get_league_wars(tags)]

    async def _with_clan(self, e: discord.Embed, clan_tag: str) -> discord.Embed:
        """The clan (badge and name, from the collector's copy) on ``e``."""
        row = await self.db.get_clan_row(clan_tag)
        return set_clan(e, row["name"] if row else clan_tag, clan_tag, row["badge_url"] if row else None)

    @staticmethod
    def _group_badge(group: Any, clan_tag: str) -> tuple[str | None, str | None]:
        """(name, badge URL) of a clan in the league group."""
        clan = next((c for c in group.clans if c.tag == clan_tag), None)
        return getattr(clan, "name", None), side_badge(clan)

    CACHE_SIZE = 2000  # remembered war tags and finished wars, before starting afresh

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._our_tags: dict[tuple[str, str, int], str] = {}  # (clan, season, round) -> our war's tag
        self._ended: dict[str, Any] = {}  # war tag -> a finished war (it never changes again)
        self._cache_season = ""  # the season both are from; a new one starts them afresh

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*CWL_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(*CWL_ITEMS)

    async def _round_war(self, clan_tag: str, season: str, round_no: int, tags: list[str]) -> Any | None:
        """Our war in one round. Which war tag is ours, and finished wars, are remembered, so
        after the first look only the rounds still in play are fetched again."""
        key = (clan_tag, season, round_no)
        war_tag = self._our_tags.get(key)
        try:
            if war_tag:
                if war_tag in self._ended:
                    return self._ended[war_tag]
                war = await self.coc.get_league_war(war_tag)
            else:
                war = next(
                    (
                        w
                        for w in await self._round_wars(clan_tag, tags)
                        if clan_tag in (w.clan.tag, w.opponent.tag)
                    ),
                    None,
                )
        except coc.ClashOfClansException as e:  # this round is left out; the others still show
            log.warning("Couldn't load CWL round %d of %s: %s", round_no, clan_tag, e)
            return None
        if war is None:
            return None
        war_tag = getattr(war, "war_tag", None) or war_tag
        if war_tag:
            if len(self._our_tags) > self.CACHE_SIZE:
                self._our_tags.clear()
            self._our_tags[key] = war_tag
            if state_value(war) == "warEnded":
                if len(self._ended) > self.CACHE_SIZE:
                    self._ended.clear()
                self._ended[war_tag] = war
        return war

    async def _season_wars(self, clan_tag: str, group: Any) -> list[tuple[int, Any | None]]:
        """(round number, our war or None when it couldn't be loaded) for every round that has
        started, oldest first."""
        season = str(getattr(group, "season", "") or "")
        if season != self._cache_season:  # last season's wars are never asked for again
            self._our_tags.clear()
            self._ended.clear()
            self._cache_season = season
        rounds = [(r, tags) for r, tags in enumerate(self._round_tags(group), 1) if tags]
        wars = await asyncio.gather(*(self._round_war(clan_tag, season, r, tags) for r, tags in rounds))
        return [(r, w) for (r, _), w in zip(rounds, wars, strict=True)]

    async def render_page(
        self,
        guild_id: int | None,
        clan_tag: str,
        page: str,
        round_no: int | None = None,
        *,
        season: str | None = None,
    ) -> tuple[discord.Embed, discord.ui.View]:
        """One CWL round as the Overview, Lineup or Matchup page, with the page buttons and the
        round menu. Default round: the one in preparation for the lineup and matchup, else the
        newest round whose battle has started. ``season`` (from a button): the season the
        message was about, so a click after it ended says so instead of showing another war."""
        over = ResolveError(
            f"That message is from the {season_title(season)} CWL season, which is over. "
            "Run `/cwl round` for this season's rounds."
        )
        try:
            group = await self._group(clan_tag)
        except ResolveError:
            if season:
                raise over from None
            raise
        group_season = str(getattr(group, "season", "") or "")
        if season and group_season and season != group_season:
            raise over
        rounds = await self._season_wars(clan_tag, group)
        r, war = pick_round(rounds, round_no, prefer_prep=page != "overview")
        wars = [(n, w) for n, w in rounds if w is not None]
        color = await guild_color(self.bot, guild_id)
        label = f"CWL round {r}"
        if page == "overview":
            e = war_overview_embed(war, clan_tag, color, label=label)
        else:
            tags = [m.tag for side in (war.clan, war.opponent) for m in side.members]
            heroes = await war_views.HEROES.get(self.coc, tags)
            if page == "lineup":
                e = lineup_embed(war, clan_tag, color, label=label, heroes=heroes or None)
            else:
                e = matchup_embed(war, clan_tag, color, label=label, heroes=heroes)
        e.timestamp = discord.utils.utcnow()  # when it was read: ↻ visibly updates it
        view = cwl_page_view(page, clan_tag, group_season or None, r, round_options(wars, clan_tag, r))
        return with_notice(e, maintenance_notice(self.bot)), view

    # ------------------------------------------------------------------ live views

    @cwl.command(name="round", description="Score and timers for a CWL round")
    @app_commands.describe(round="Round 1-7 (default: the latest round whose battle has started)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def round_(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        round: app_commands.Range[int, 1, 7] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "overview", round)
        await interaction.followup.send(embed=e, view=view)

    @cwl.command(name="lineup", description="Both lineups for a CWL round, with hero levels")
    @app_commands.describe(round="Round 1-7 (default: the round in preparation)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def lineup(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        round: app_commands.Range[int, 1, 7] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "lineup", round)
        await interaction.followup.send(embed=e, view=view)

    @cwl.command(name="stats", description="Group standings (stars incl. +10 per win, destruction)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def stats(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        group = await self._group(tag)
        round_tags = self._round_tags(group)
        round_of = {t: i for i, rnd in enumerate(round_tags) for t in rnd}
        by_round: list[list[dict]] = [[] for _ in round_tags]
        wars = []
        for w in await self._round_wars(tag, [t for rnd in round_tags for t in rnd]):
            row = war_to_standing_row(w)
            wars.append(row)
            if (i := round_of.get(getattr(w, "war_tag", None))) is not None:
                by_round[i].append(row)
        for c in group.clans:  # make sure every clan shows even before its first war
            wars.append(
                {
                    "clan_tag": c.tag,
                    "clan_name": c.name,
                    "opp_tag": c.tag,
                    "opp_name": c.name,
                    "state": "preparation",
                }
            )
        rows = war_repo.cwl_standings(wars)
        round_no, rounds = max(current_round(by_round), 1), group.number_of_rounds or 7
        round_label = f"{round_no}/{rounds}"
        movement = cwl_movement(by_round)
        try:
            league = await self._war_league(tag)
        except Exception:  # the standings still go out without the league
            log.exception("Couldn't look up the war league of %s", tag)
            league = None
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=f"CWL standings · {season_title(group.season)}",
            description=standings_description(
                rows, tag, round_no=round_no, rounds=rounds, league=league, movement=movement
            ),
        )
        name, badge = self._group_badge(group, tag)
        set_clan(e, name, tag, badge)
        card = await self._standings_card(group, tag, rows, movement, round_label, league)
        if card is None:
            await interaction.followup.send(embed=e)
            return
        e.set_image(url="attachment://cwl.png")
        await interaction.followup.send(embed=e, file=discord.File(io.BytesIO(card), filename="cwl.png"))

    async def _war_league(self, clan_tag: str) -> str | None:
        """The clan's war league name, from the collector's copy or else the API."""
        row = await self.db.get_clan_row(clan_tag)
        name = row["war_league"] if row else None
        if not name:
            try:
                clan = await self.coc.get_clan(clan_tag)
            except (coc.ClashOfClansException, TimeoutError):
                return None
            name = getattr(getattr(clan, "war_league", None), "name", None)
        return None if not name or name == "Unranked" else name

    async def _standings_card(
        self,
        group: Any,
        clan_tag: str,
        rows: Sequence[Any],
        movement: dict[str, str],
        round_label: str,
        league: str | None,
    ) -> bytes | None:
        """The standings as a PNG image, or None if it can't be drawn (the text embed still goes out)."""
        try:
            badge_urls = {}
            for c in group.clans:
                badge = getattr(c, "badge", None)
                badge_urls[c.tag] = getattr(badge, "medium", None) or getattr(badge, "url", None)
            badges = await cards.fetch_badges(badge_urls.values())
            key = war_league_key(league)
            league_icon = (await icons.fetch_icons([key])).get(key) if key else None
            card_rows = [
                cards.CardRow(
                    rank=i + 1,
                    movement=movement.get(s.tag, "same"),
                    name=s.name,
                    badge=badges.get(badge_urls.get(s.tag) or ""),
                    stars=s.total_stars,
                    destruction=s.destruction,
                    tag=s.tag,
                )
                for i, s in enumerate(rows)
            ]
            return await asyncio.to_thread(
                cards.render_cwl_standings,
                season=season_title(group.season),
                round_label=round_label,
                league=league,
                rows=card_rows,
                highlight=clan_tag,
                league_icon=league_icon,
            )
        except Exception:
            log.exception("Couldn't draw the CWL standings card for %s", clan_tag)
            return None

    @cwl.command(name="members", description="Town Hall spread of every clan in the CWL group")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def members(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        group = await self._group(tag)
        e = await make_embed(
            self.bot, interaction.guild_id, title=f"CWL group · {season_title(group.season)}"
        )
        name, badge = self._group_badge(group, tag)
        set_clan(e, name, tag, badge)
        add_fields(e, cwl_group_fields(group.clans, tag))
        await interaction.followup.send(embed=e)

    # ------------------------------------------------------------------ season stats (DB)

    @cwl.command(name="attacks", description="Season participation: attacks used and missed per member")
    @app_commands.describe(season="CWL season like 2026-11 (default: current)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def attacks(
        self, interaction: discord.Interaction, clan: str | None = None, season: str | None = None
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        s = _season(season)
        rows = await war_repo.cwl_member_stats(self.db, tag, s)
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=f"CWL attacks · {season_title(s)}",
            description=(
                cwl_attacks_summary(rows) + "\n" + cwl_member_table(rows, missed=True)
                if rows
                else "No CWL data recorded for this season."
            ),
        )
        await interaction.response.send_message(embed=await self._with_clan(e, tag))

    @cwl.command(name="stars", description="Season star leaderboard for the clan's CWL")
    @app_commands.describe(season="CWL season like 2026-11 (default: current)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def stars_(
        self, interaction: discord.Interaction, clan: str | None = None, season: str | None = None
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        s = _season(season)
        rows = await war_repo.cwl_member_stats(self.db, tag, s)
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=f"CWL stars · {season_title(s)}",
            description=(
                cwl_stars_summary(rows) + "\n" + cwl_member_table(rows)
                if rows
                else "No CWL data recorded for this season."
            ),
        )
        await interaction.response.send_message(embed=await self._with_clan(e, tag))

    @cwl.command(name="history", description="A player's round-by-round CWL attacks and defenses")
    @app_commands.describe(season="CWL season like 2026-11 (default: all recorded)")
    @app_commands.autocomplete(player=player_autocomplete)
    async def history(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        season: str | None = None,
    ) -> None:
        tags = await resolve_player_tags(interaction, player, user)
        rows = await war_repo.player_cwl_history(self.db, tags, _season(season) if season else None)
        if len(tags) == 1:
            latest = {r["player_tag"]: r["name"] for r in reversed(rows)}  # rows are newest first
            names = latest or await war_repo.player_names(self.db, tags)
            title, url = f"{escape(names.get(tags[0], tags[0]))} ({tags[0]})", player_link(tags[0])
        else:
            title, url = f"{escape((user or interaction.user).display_name)} ({len(tags)} accounts)", None
        which = season_title(_season(season)) if season else "every recorded season"
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=title[:256],
            url=url,
            description=f"{ICONS['cwl']} **CWL history** · {which}",
        )
        await interaction.response.send_message(embed=fill_cwl_history(e, rows))


async def setup(bot) -> None:
    await bot.add_cog(CWL(bot))
