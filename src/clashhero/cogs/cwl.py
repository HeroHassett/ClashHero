"""Clan War League views and season stats.

Live views (round, lineup, group standings, Town Halls and rosters) query the league group on demand;
season stats and history come from wars the collector stored.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

import coc
import discord
from discord import app_commands

from clashhero.cogs import _war_views as war_views
from clashhero.cogs._base import NOT_RESPONDING, BaseCog, answered_not_followed, send_answer
from clashhero.cogs._options import CLAN_OPTION, PLAYERS_OPTION, USERS_OPTION
from clashhero.cogs._war_embeds import (
    CWL_STAT_TITLES,
    _when,
    attacks_embed,
    cwl_next_round_line,
    cwl_place_line,
    cwl_roster_text,
    cwl_round_results,
    cwl_stat_page,
    cwl_th_table,
    escape,
    fill_cwl_history,
    league_line,
    lineup_embed,
    matchup_embed,
    missing_wars_line,
    no_stars_line,
    recorded_rounds_text,
    resolve_player_tags,
    set_clan,
    side_badge,
    standings_description,
    state_value,
    still_to_attack_line,
    war_overview_embed,
    with_notice,
)
from clashhero.cogs._war_views import CWL_ITEMS, cwl_page_view, round_options
from clashhero.repos import war as war_repo
from clashhero.repos.capital import counted_since
from clashhero.repos.push_events import cwl_over
from clashhero.services import cards, icons
from clashhero.services.collector import ANSWER_SECONDS, api_down, unreachable
from clashhero.services.emojis import war_league_key
from clashhero.utils.cwl_leagues import group_rules, place_medals, zone
from clashhero.utils.fmt import (
    MISSING,
    STORED_NOTICE,
    guild_color,
    maintenance_notice,
    make_embed,
    name_and_tag,
    player_link,
    ts,
)
from clashhero.utils.resolve import (
    ResolveError,
    RoundNotLoaded,
    clan_autocomplete,
    player_autocomplete,
    resolve_clan_for,
    tag_or_none,
)
from clashhero.utils.seasons import cwl_search, cwl_season_id, cwl_season_key, next_cwl, utcnow
from clashhero.utils.style import ICONS

log = logging.getLogger(__name__)

NOT_STARTED = ("preparation", "notInWar", "None")
# In place of our war in a round: all of its wars loaded and none is ours, as in a group with an odd
# number of clans.
FREE_DAY = object()
USER_OPTION = "Show the clan this user's linked accounts are in, instead of picking one (optional)"
SEASON_OPTION = "A CWL season, like November 2026 (default: the latest one with battles)"


def _season(raw: str | None) -> str | None:
    """The season typed in a command, None when it was left out."""
    if not raw:
        return None
    key = cwl_season_key(raw)
    if key is None:
        raise ResolveError("Season must look like `2026-11` or `November 2026`.")
    return key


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
        "end_unseen": getattr(war, "end_unseen", False),  # only the bot's own copy of a war
    }


def our_next_round(wars_by_round: Sequence[Sequence[Any]], clan_tag: str) -> tuple[int, Any] | None:
    """(round number, our war) for the round in preparation, else the newest round on its battle
    day; None once the season's last battle is over."""
    ours = [
        (r, w)
        for r, wars in enumerate(wars_by_round, 1)
        for w in wars
        if clan_tag in (w.clan.tag, w.opponent.tag)
    ]
    for state in ("preparation", "inWar"):
        found = [(r, w) for r, w in ours if state_value(w) == state]
        if found:
            return found[-1]
    return None


def season_title(season: str | None) -> str:
    """``2026-11`` (or the API's ``2026-11-03``) -> ``November 2026``."""
    key = cwl_season_key(season)
    return datetime.strptime(key, "%Y-%m").strftime("%B %Y") if key else season or MISSING


def with_newer_line(text: str, season: str | None, *, no_group: bool = False) -> str:
    """``text`` about the clan's latest CWL, which is over. Once another month has begun, a line over it
    says why it isn't that month's ("yet" only while that CWL can still be played). ``no_group``: the game
    gives no group of it, as while it looks for opponents."""
    month, now = cwl_season_id(), utcnow()
    if not season or season >= month:
        return text
    line = f"{ICONS['time']} No round of {season_title(month)} "
    line += "has been played yet." if now < cwl_over(month) else "is recorded."
    if no_group and cwl_search().contains(now):
        line += " If CWL was just started, opponents are still being looked for."
    return f"{line}\n{text}"


async def cwl_season_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """This season, then the seasons recorded for the clan picked in the command (else for the
    server's clans), newest first, by name ("November 2026"), matching what's typed."""
    db = interaction.client.db
    gid = interaction.guild_id
    raw = getattr(getattr(interaction, "namespace", None), "clan", None)
    clans: list[str] | None = None
    if raw:
        tag = (await db.clan_by_alias(gid, raw) if gid is not None else None) or tag_or_none(raw)
        clans = [tag] if tag else None
    if clans is None and gid is not None:
        clans = await db.get_guild_clans(gid)
    seasons = dict.fromkeys([cwl_season_id(), *await war_repo.cwl_seasons(db, clans)])
    typed = current.strip().lower()
    choices = [
        app_commands.Choice(name=season_title(s), value=s)
        for s in seasons
        if typed in season_title(s).lower() or typed in s
    ]
    return choices[:25]


def current_round(rounds: Sequence[Sequence[dict]]) -> int | None:
    """Latest round (1-based) with a war that has started, 0 before the first battle day. ``rounds``:
    the wars that loaded of each round announced so far; a round is announced once the one before is
    on battle day. None when nothing of the newest one loaded and it can have started."""
    if not rounds:
        return 0
    *_, before, newest = [[], *rounds]
    if newest:
        started = any(w.get("state") not in NOT_STARTED for w in newest)
        return len(rounds) if started else len(rounds) - 1
    return len(rounds) - 1 if any(w.get("state") == "inWar" for w in before) else None


def our_newest_round(by_round: Sequence[Sequence[dict]], clan_tag: str) -> int | None:
    """The clan's newest round whose battle has started, else the one in preparation (as /cwl round shows
    it), of the wars that loaded. None without any."""
    ours = [
        (w.get("state") not in NOT_STARTED, r)
        for r, wars in enumerate(by_round, 1)
        for w in wars
        if _our_side(w, clan_tag) is not None
    ]
    return max(ours)[1] if ours else None


def cwl_movement(rounds: Sequence[Sequence[dict]]) -> dict[str, str]:
    """'up' / 'down' / 'same' per clan tag (cwl_standings order): while a round is being fought, its
    rank now against its rank when the round before ended, so that it fits the live place it stands
    under; between rounds, its rank after the latest finished round against its rank one round
    earlier. Clans missing from either are left out; empty with no earlier standing."""
    finished = [
        i for i, wars in enumerate(rounds) if wars and all(w.get("state") == "warEnded" for w in wars)
    ]
    ended = finished[-1] + 1 if finished else 0  # rounds up to the latest finished one
    fighting = any(w.get("state") not in NOT_STARTED for wars in rounds[ended:] for w in wars)
    upto, earlier = (len(rounds), ended) if fighting else (ended, ended - 1)
    if earlier < 1:
        return {}

    def ranks(upto: int) -> dict[str, int]:
        wars = [w for rnd in rounds[:upto] for w in rnd]
        return {s.tag: i for i, s in enumerate(war_repo.cwl_standings(wars))}

    now, before = ranks(upto), ranks(earlier)
    out = {}
    for tag, rank in now.items():
        if tag in before:
            out[tag] = "up" if rank < before[tag] else "down" if rank > before[tag] else "same"
    return out


def _our_side(row: dict, clan_tag: str) -> tuple[int, int, float, float] | None:
    """(our stars, their stars, our destruction, their destruction) in a standing row, or None
    when the clan isn't in that war."""
    if row.get("clan_tag") == clan_tag:
        a, b = "clan", "opp"
    elif row.get("opp_tag") == clan_tag:
        a, b = "opp", "clan"
    else:
        return None
    return (
        row.get(f"{a}_stars") or 0,
        row.get(f"{b}_stars") or 0,
        row.get(f"{a}_destruction") or 0.0,
        row.get(f"{b}_destruction") or 0.0,
    )


def wars_won(by_round: Sequence[Sequence[dict]], clan_tag: str) -> tuple[int, bool]:
    """(how many of its wars the clan has won, whether it's ahead in the one that is on)."""
    ahead = [
        w.get("state")
        for wars in by_round
        for w in wars
        if (side := _our_side(w, clan_tag)) is not None and war_repo.war_result(*side) == "win"
    ]
    return ahead.count("warEnded"), "inWar" in ahead


def our_war_size(by_round: Sequence[Sequence[dict]], clan_tag: str) -> int | None:
    """The team size of the clan's wars (any round), or None when none is known."""
    for wars in by_round:
        for w in wars:
            if _our_side(w, clan_tag) is not None and w.get("team_size"):
                return int(w["team_size"])
    return None


class RoundPlace(NamedTuple):
    """The clan's place in its CWL group after a round: ``line`` (``cwl_place_line``), or "" while it isn't
    known. Then ``over_at`` is when the last of the wars that are still on ends, if that's why. ``final``:
    it was the season's last round."""

    line: str = ""
    over_at: datetime | None = None
    final: bool = False


def group_ended(group: Any) -> bool:
    """Whether the league group's season is over."""
    return str(getattr(group.state, "value", group.state) if getattr(group, "state", None) else "") == "ended"


def season_over(group: Any, round_tags: Sequence[Sequence[str]], by_round: Sequence[Sequence[dict]]) -> bool:
    """Whether every war of the group's last round is over: the game may call the season ended later.
    ``round_tags`` and ``by_round``: the war tags of each round so far, and those that loaded."""
    if group_ended(group):
        return True
    last = getattr(group, "number_of_rounds", None)  # 7, or 5 with six clans
    if not last or len(round_tags) < last:
        return False
    wars = by_round[last - 1]
    return len(wars) == len(round_tags[last - 1]) and all(w["state"] == "warEnded" for w in wars)


async def league_group(bot: Any, clan_tag: str) -> Any:
    """The clan's league group, None when the game has none: the clan isn't in a CWL, or the game is still
    looking for its opponents. Only this request times out then, and the library repeats it for half a
    minute, so while that may be it a page doesn't wait for long."""
    searching = await _may_be_searching(bot, clan_tag)
    try:
        return await asyncio.wait_for(
            bot.coc.get_league_group(clan_tag), ANSWER_SECONDS if searching else None
        )
    except coc.NotFound:  # the API's answer outside CWL, not a bad tag
        return None
    except (coc.GatewayError, TimeoutError):
        if not searching:
            raise
        return None


async def _may_be_searching(bot: Any, clan_tag: str) -> bool:
    """Whether the game may be looking for the clan's opponents: on the days on which CWL is started, until
    the clan has a round of this month's. Not while the game answers nothing at all."""
    return (
        cwl_search().contains(utcnow())
        and not getattr(getattr(bot, "collector", None), "in_maintenance", False)
        and not await war_repo.stored_cwl_rounds(bot.db, clan_tag, cwl_season_id())
    )


class NoGroup(ResolveError):
    """The game doesn't give the CWL group asked for: the clan has none, or already a ``newer`` one."""

    def __init__(self, text: str, *, newer: bool = False) -> None:
        super().__init__(text)
        self.newer = newer


@dataclass(frozen=True)
class SeasonRounds:
    """Our rounds of one CWL that have started, oldest first."""

    wars: list[tuple[int, Any | None]]  # (round number, our war, or None when it couldn't be loaded)
    season: str | None
    group: Any = None  # None: the wars are the bot's own copies
    total: int | None = None  # how many this CWL has: 7, or 5 in a group of six clans; None: unknown
    over: bool = False  # the CWL is, by the group or else by the copies
    gone: bool = False  # the game gives no group of it (any more)
    latest: bool = True  # the clan's latest CWL, as far as known

    @property
    def past(self) -> bool:
        """Whether what isn't recorded of this CWL is gone, and not just out of reach right now."""
        return self.over and self.gone


def pick_round(found: SeasonRounds, round_no: int | None, *, prefer_prep: bool) -> tuple[int, Any]:
    """(round, our war) to show: ``round_no`` when given; else the newest round when ``prefer_prep``
    (the one in preparation while there is one: what a lineup is for), else the newest round whose
    battle has started."""
    rounds = found.wars
    if round_no:
        if found.total and round_no > found.total:
            raise ResolveError(f"This CWL {'had' if found.over else 'has'} {found.total} rounds.")
        if found.past and not dict(rounds).get(round_no):
            raise ResolveError(
                f"Round {round_no} of {season_title(found.season)} isn't recorded, and the game no longer "
                "gives it."
            )
        for r, w in rounds:
            if r == round_no:
                if w is None:
                    raise RoundNotLoaded(
                        f"Couldn't load round {r} from Clash of Clans right now. Try again soon."
                    )
                return r, w
        if not rounds:
            raise ResolveError("No CWL round has started yet.")
        if round_no < rounds[-1][0]:
            raise ResolveError(f"This clan has no opponent in CWL round {round_no}.")
        so_far = f"{rounds[0][0]}–{rounds[-1][0]}" if len(rounds) > 1 else str(rounds[0][0])
        raise ResolveError(f"Round {round_no} hasn't started yet. Rounds so far: {so_far}.")
    wars = [(r, w) for r, w in rounds if w is not None]
    if not wars:
        if rounds:
            raise RoundNotLoaded(
                "Couldn't load this clan's CWL rounds from Clash of Clans right now. Try again soon."
            )
        raise ResolveError("No CWL round has started yet.")
    if prefer_prep:
        return wars[-1]
    started = [(r, w) for r, w in wars if state_value(w) != "preparation"]
    return started[-1] if started else wars[-1]


def not_loaded_notice(
    rounds: Sequence[tuple[int, Any | None]], shown: int, war: Any, *, prefer_prep: bool
) -> str | None:
    """The notice over a page that opened on round ``shown`` (:func:`pick_round`) because a newer
    one didn't load. None when it's the round to show anyway: while it's being fought the next one
    can only be in preparation."""
    newer = [str(r) for r, w in rounds if w is None and r > shown]
    if not newer or (not prefer_prep and state_value(war) == "inWar"):
        return None
    which = f"Round{'s' if len(newer) > 1 else ''} {' and '.join(newer)}"
    return f"⚠️ {which} couldn't be loaded right now, so this is round {shown}. Try again in a minute."


@dataclass(frozen=True)
class GroupWars:
    """Every war of a CWL group so far, as far as the game gave them."""

    standings: list[war_repo.Standing]
    by_round: list[list[dict]]  # each round's wars, as standing rows
    wars: list[list[Any]]  # each round's wars, as the API's
    asked: int
    missing: int  # how many of those asked for didn't load

    @property
    def fought(self) -> bool:
        """Whether anybody has a star or some destruction: until then every place is a tie at 0."""
        return any(s.total_stars or s.destruction for s in self.standings)


class CWL(BaseCog):
    cwl = app_commands.Group(name="cwl", description="Clan War League rounds, standings and stats")

    # ------------------------------------------------------------------ API helpers

    async def _group(self, clan_tag: str, season: str | None = None):
        """The clan's league group. ``season``: as for :meth:`_no_group`."""
        group = await league_group(self.bot, clan_tag)
        if group is None or state_value(group) in ("notInWar", "groupNotFound"):
            raise await self._no_group(clan_tag, season)
        return group

    async def _no_group(self, clan_tag: str, season: str | None) -> NoGroup:
        """What to say when the game gives no league group for the clan. ``season``: of the message whose
        button was pressed, so the clan had one then."""
        clan, now, month = await self._clan(clan_tag), utcnow(), cwl_season_id()
        playing = now < cwl_over(month) and (
            season == month or await war_repo.stored_cwl_rounds(self.db, clan_tag, month)
        )
        if playing or cwl_search().contains(now):
            return NoGroup(
                f"The game gives no CWL group for {clan} right now. If CWL was just started, opponents are "
                "still being looked for; try again in a few minutes."
            )
        return NoGroup(f"{clan} isn't in a CWL group. The next CWL starts {ts(next_cwl())}.")

    @staticmethod
    def _round_tags(group: Any) -> list[list[str]]:
        """The war tags of each round announced so far."""
        rounds = [[t for t in rnd if t and t != "#0"] for rnd in (group.rounds or [])]
        return [tags for tags in rounds if tags]

    async def _round_wars(self, clan_tag: str, tags: list[str]) -> list[Any]:
        """The wars that load. One the game doesn't answer for is left out, whatever the error (the
        library itself only skips some), so it doesn't take the others with it."""

        async def load(tag: str) -> list[Any]:
            try:
                return [w async for w in self.coc.get_league_wars([tag])]
            except Exception as e:
                if not isinstance(e, coc.ClashOfClansException) and not unreachable(e):
                    raise
                log.warning("Couldn't load CWL war %s of %s: %r", tag, clan_tag, e)
                return []

        return [w for wars in await asyncio.gather(*map(load, tags)) for w in wars]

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
    PLACE_CACHE_SIZE = 20_000  # finished group wars' standing rows kept for place lookups (oldest go first)

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self._our_tags: dict[tuple[str, str, int], str] = {}  # (clan, season, round) -> our war's tag
        self._ended: dict[str, Any] = {}  # war tag -> a finished war (it never changes again)
        self._place_rows: OrderedDict[str, dict] = OrderedDict()  # war tag -> a finished war's standing row
        self._cache_season = ""  # the season they are from; a new one starts them afresh

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*CWL_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(*CWL_ITEMS)

    async def _round_war(self, clan_tag: str, season: str, round_no: int, tags: list[str]) -> Any | None:
        """Our war in one round, None when it didn't load, FREE_DAY when there is none. Which war tag
        is ours, and finished wars, are remembered, so after the first look only the rounds still in
        play are fetched again."""
        key = (clan_tag, season, round_no)
        war_tag = self._our_tags.get(key)
        if war_tag not in tags:  # none yet, or from the month's CWL before this one
            war_tag = None
        try:
            if war_tag:
                if war_tag in self._ended:
                    return self._ended[war_tag]
                war = await self.coc.get_league_war(war_tag)
            else:
                wars = await self._round_wars(clan_tag, tags)
                war = next((w for w in wars if clan_tag in (w.clan.tag, w.opponent.tag)), None)
                if war is None and len(wars) == len(tags):
                    return FREE_DAY
        except Exception as e:  # this round is left out; the others still show
            if not isinstance(e, coc.ClashOfClansException) and not unreachable(e):
                raise
            log.warning("Couldn't load CWL round %d of %s: %r", round_no, clan_tag, e)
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

    def _sync_season(self, group: Any) -> str:
        """The group's season; a new one starts the remembered wars afresh (last season's are
        never asked for again)."""
        season = cwl_season_key(getattr(group, "season", None)) or str(getattr(group, "season", "") or "")
        if season != self._cache_season:
            self._our_tags.clear()
            self._ended.clear()
            self._place_rows.clear()
            self._cache_season = season
        return season

    async def _season_wars(self, clan_tag: str, group: Any) -> list[tuple[int, Any | None]]:
        """(round number, our war or None when it couldn't be loaded) for every round of ours that
        has started, oldest first. A round that doesn't load is the bot's own copy, if it has one."""
        season = self._sync_season(group)
        tags = dict(enumerate(self._round_tags(group), 1))
        wars = await asyncio.gather(*(self._round_war(clan_tag, season, r, t) for r, t in tags.items()))
        rounds = {r: w for r, w in zip(tags, wars, strict=True) if w is not FREE_DAY}
        gone = {r: tags[r] for r, w in rounds.items() if w is None}
        return list((rounds | await self._own_copies(clan_tag, season, gone)).items())

    async def _own_copies(
        self, clan_tag: str, season: str | None, rounds: Mapping[int, Sequence[str]]
    ) -> dict[int, Any]:
        """The bot's own copy of our war in these rounds (number: war tags), of those it has."""
        if not rounds:
            return {}
        rows = await war_repo.stored_cwl_rounds(self.db, clan_tag, season)
        ours = {r: next((row for row in rows if row["war_tag"] in tags), None) for r, tags in rounds.items()}
        return {r: await war_repo.stored_war_object(self.db, row) for r, row in ours.items() if row}

    async def _current_group(self, clan_tag: str, season: str | None, run: str) -> tuple[Any, str | None]:
        """The clan's league group and its season ("YYYY-MM"). ``season`` (from a button): the
        season the message was about; once it's over, says so (``run``: how to see this
        season's) instead of showing another season."""
        over = f"That message is from the {season_title(season)} CWL season, which is over. {run}"
        try:
            group = await self._group(clan_tag, season)
        except NoGroup:
            if season and season < cwl_season_id():
                raise NoGroup(over) from None
            raise
        group_season = cwl_season_key(getattr(group, "season", None))
        if season and group_season and season < group_season:
            raise NoGroup(over, newer=True)
        if season and group_season and season > group_season:  # the game still gives the one before
            raise await self._no_group(clan_tag, season)
        return group, group_season

    async def _latest_season(self, clan_tag: str) -> str:
        """The clan's latest CWL with battles on record, this month's without any."""
        return next(iter(await war_repo.cwl_seasons(self.db, [clan_tag])), cwl_season_id())

    async def _clan_options(self, guild_id: int | None, clan_tag: str) -> list[discord.SelectOption]:
        """The server's clans for the clan menu (the shown one ticked)."""
        if guild_id is None:
            return []
        rows = await self.db.get_guild_clan_rows(guild_id)
        return war_views.clan_options([(r["clan_tag"], r["name"]) for r in rows], clan_tag)

    async def _rounds(
        self, clan_tag: str, season: str | None, run: str, *, records: bool = False
    ) -> SeasonRounds:
        """Our rounds of the clan's CWL. While the API is down: the bot's own copies of this season's.
        ``records``: also when the game doesn't give the group (any more), those of ``season`` or else of
        the clan's latest CWL, instead of saying so."""
        try:
            group, group_season = await self._current_group(clan_tag, season, run)
            wars = await self._season_wars(clan_tag, group)
            total = getattr(group, "number_of_rounds", None)
            return SeasonRounds(wars, group_season, group, total, over=group_ended(group))
        except Exception as e:
            gone = records and isinstance(e, NoGroup)
            if not gone and (isinstance(e, ResolveError) or not api_down(e, self.bot)):
                raise
            latest = await self._latest_season(clan_tag)
            key = season or (latest if gone else cwl_season_id())
            rows = await war_repo.stored_cwl_rounds(self.db, clan_tag, key)
            if not rows:
                raise
            copies = {r["cwl_round"]: await war_repo.stored_war_object(self.db, r) for r in rows}
            newest, over = max(copies), war_repo.cwl_is_over(rows, utcnow())
            if not (gone and over):  # one may have begun since: it's only out of reach right now
                begun = war_repo.cwl_rounds_begun(rows, utcnow()) + 1  # with the one in preparation
                newest = max(newest, min(begun, war_repo.cwl_round_count(rows)))
            return SeasonRounds(
                [(n, copies.get(n)) for n in range(1, newest + 1)],
                key,
                total=max(r["cwl_round_count"] or 0 for r in rows) or None,
                over=over,
                gone=gone,
                latest=gone and key == latest and not e.newer,
            )

    async def round_war(
        self,
        clan_tag: str,
        round_no: int | None = None,
        *,
        season: str | None = None,
        live: Any = None,
    ) -> tuple[int, Any, str | None, list[discord.SelectOption], str | None]:
        """(round, our war in it, the season, the round menu's options, the notice when a newer
        round didn't load) for /war remaining: ``round_no``, else ``live`` (the clan's current war:
        its round found by its war tag), else the newest round whose battle has started.
        ``season`` (from a button): the season the message was about."""
        found = await self._rounds(clan_tag, season, "Run `/war remaining` for this season's rounds.")
        rounds = found.wars
        live_tag = getattr(live, "war_tag", None)
        if found.group is not None:
            tags_by_round = list(enumerate(self._round_tags(found.group), 1))
        else:  # stored rounds: their own war tags
            tags_by_round = [(n, [getattr(w, "war_tag", None)]) for n, w in rounds]
        live_round = next((i for i, tags in tags_by_round if live_tag and live_tag in tags), None)
        if round_no is None and live_round is not None:
            # The live war as read just now: its round's league war may not have loaded.
            rounds = [(n, live if n == live_round else w) for n, w in rounds]
            r, war = live_round, live
        else:
            r, war = pick_round(found, round_no, prefer_prep=False)
        notice = None if round_no else not_loaded_notice(rounds, r, war, prefer_prep=False)
        wars = [(n, w) for n, w in rounds if w is not None]
        return r, war, found.season, round_options(wars, clan_tag, r), notice

    async def render_page(
        self,
        guild_id: int | None,
        clan_tag: str,
        page: str,
        round_no: int | None = None,
        *,
        season: str | None = None,
        finished: bool = False,
    ) -> tuple[discord.Embed, discord.ui.View]:
        """One CWL round as the Overview, Lineup, Matchup or Attacks page, with the page buttons
        and the round menu. Default round: the one in preparation for the lineup and matchup,
        else the newest round whose battle has started. ``season`` (from a button): the season the
        message was about; once the game doesn't give it any more, its rounds as the bot recorded them,
        or that it's over. ``finished``: a clan without a group gets its latest CWL in the same way (not
        on /war current, where it just has no war)."""
        found = await self._rounds(
            clan_tag,
            season,
            "Run `/cwl round` for this season's rounds.",
            records=finished or season is not None,
        )
        prefer_prep = page in ("lineup", "matchup")
        r, war = pick_round(found, round_no, prefer_prep=prefer_prep)
        wars = [(n, w) for n, w in found.wars if w is not None]
        color = await guild_color(self.bot, guild_id)
        label = f"CWL round {r}"
        if page == "overview":
            e = war_overview_embed(war, clan_tag, color, label=label)
        elif page == "attacks":
            outside = await war_views.lineup_outside(self.db, war, clan_tag)
            e = attacks_embed(war, clan_tag, color, label=label, outside=outside)
        else:
            tags = [m.tag for side in (war.clan, war.opponent) for m in side.members]
            down = found.group is None and not found.past  # no API to ask
            heroes = {} if down else await war_views.HEROES.get(self.coc, tags)
            if page == "lineup":
                e = lineup_embed(war, clan_tag, color, label=label, heroes=heroes or None)
            else:
                e = matchup_embed(war, clan_tag, color, label=label, heroes=heroes)
        if found.over:  # a running CWL needs no month
            e.title = f"{e.title} · {season_title(found.season)}"
            if found.latest:
                e.description = with_newer_line(e.description, found.season, no_group=found.group is None)
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        attacks_round = None
        if state_value(war) == "preparation":  # its attacks are the round on its battle day
            attacks_round = pick_round(found, None, prefer_prep=False)[0]
        view = cwl_page_view(page, clan_tag, found.season, r, round_options(wars, clan_tag, r), attacks_round)
        notice = None if round_no else not_loaded_notice(found.wars, r, war, prefer_prep=prefer_prep)
        stored = STORED_NOTICE if getattr(war, "stored", False) and not found.past else None
        return with_notice(e, maintenance_notice(self.bot) or notice or stored), view

    # ------------------------------------------------------------------ live views

    @cwl.command(name="round", description="One round's war: score, lineups, matchup and attacks")
    @app_commands.describe(
        clan=CLAN_OPTION,
        user=USER_OPTION,
        round="Round 1-7 (default: the latest round whose battle has started)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def round_(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        user: discord.User | None = None,
        round: app_commands.Range[int, 1, 7] | None = None,
    ) -> None:
        tag = await resolve_clan_for(interaction, clan, user, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "overview", round, finished=True)
        await interaction.followup.send(embed=e, view=view)

    @cwl.command(name="lineup", description="Both lineups of a round, with Town Halls and hero levels")
    @app_commands.describe(
        clan=CLAN_OPTION,
        user=USER_OPTION,
        round="Round 1-7 (default: the round in preparation)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def lineup(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        user: discord.User | None = None,
        round: app_commands.Range[int, 1, 7] | None = None,
    ) -> None:
        tag = await resolve_clan_for(interaction, clan, user, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "lineup", round, finished=True)
        await interaction.followup.send(embed=e, view=view)

    @cwl.command(
        name="stats",
        description="How we're doing: the group's standings, medals and the result of each round",
    )
    @app_commands.describe(
        clan=CLAN_OPTION,
        user=USER_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def stats(
        self, interaction: discord.Interaction, clan: str | None = None, user: discord.User | None = None
    ) -> None:
        tag = await resolve_clan_for(interaction, clan, user, must_be_tracked=False)
        await interaction.response.defer()
        e, view, files = await self.render_standings(interaction.guild_id, tag)
        await interaction.followup.send(embed=e, view=view, **({"file": files[0]} if files else {}))

    async def render_standings(
        self, guild_id: int | None, clan_tag: str, *, season: str | None = None, refresh: bool = False
    ) -> tuple[discord.Embed, discord.ui.View, list[discord.File]]:
        """The group's standings (with our rounds under them), the buttons and the clan menu, and the
        standings card when it can be drawn. ``season`` (from a button): the season the message was about.
        Once the game doesn't give its group, only our rounds of it (without a season: of the clan's
        latest CWL). A ``refresh`` says that the season is over instead, so that the full table stays."""
        try:
            group, group_season = await self._current_group(
                clan_tag, season, "Run `/cwl stats` for this season's standings."
            )
        except NoGroup as e:
            page = None if refresh else await self._recorded_results(guild_id, clan_tag, season, e.newer)
            if page is None:
                raise
            return page
        wars = await self._group_wars(clan_tag, group)
        if wars.asked and wars.missing == wars.asked:
            raise ResolveError(NOT_RESPONDING)
        rows, by_round = wars.standings, wars.by_round
        ours, not_loaded = await self._our_rounds(clan_tag, group, by_round)
        round_no, rounds = current_round(ours), group.number_of_rounds or 7
        round_label = f"{round_no or 1}/{rounds}{'' if round_no else ' in preparation'}"
        no_place = ""
        if wars.missing:
            so = "the places may be wrong" if wars.fought else "there are no places to show"
            no_place = missing_wars_line(wars.missing, wars.asked, so)
        elif not wars.fought:
            first = next(iter(wars.wars), [])  # nobody has a star: round 1
            no_place = no_stars_line(
                next((w for w in first if clan_tag in (w.clan.tag, w.opponent.tag)), None)
            )
        final = season_over(group, self._round_tags(group), by_round)
        try:
            league = await self._season_league(clan_tag, group_season, running=not group_ended(group))
        except Exception:  # the standings still go out without the league
            log.exception("Couldn't look up the war league of %s", clan_tag)
            league = None
        won, winning = wars_won(by_round, clan_tag)
        description = standings_description(
            rows,
            clan_tag,
            round_no=round_no,
            rounds=rounds,
            league=league,
            movement=None if final else cwl_movement(by_round),
            final=final,
            war_size=our_war_size(by_round, clan_tag),
            won=won,
            winning=winning,
            no_place=no_place,
            ranked=wars.fought,
        )
        name, badge = self._group_badge(group, clan_tag)
        results = cwl_round_results(ours, clan_tag, name or clan_tag, not_loaded)
        if results:
            description += "\n\n" + "\n".join(results)
        if final:
            description = with_newer_line(description, group_season)
        e = await make_embed(
            self.bot, guild_id, title=f"CWL standings · {season_title(group.season)}", description=description
        )
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        set_clan(e, name, clan_tag, badge)
        clans = await self._clan_options(guild_id, clan_tag)
        view = war_views.cwl_standings_view(clan_tag, group_season, clans, our_newest_round(ours, clan_tag))
        card = None
        if not wars.missing:
            card = await self._standings_card(
                group, clan_tag, rows, round_label, league, final, ranked=wars.fought
            )
        if card is None:
            return e, view, []
        e.set_image(url="attachment://cwl.png")
        return e, view, [discord.File(io.BytesIO(card), filename="cwl.png")]

    async def _recorded_results(
        self, guild_id: int | None, clan_tag: str, season: str | None, newer: bool
    ) -> tuple[discord.Embed, discord.ui.View, list[discord.File]] | None:
        """/cwl stats once the game no longer gives the group: our rounds of ``season`` (None: of the clan's
        latest CWL), as the bot recorded them. None without any, or while that CWL is still on. ``newer``:
        the game already gives a newer group."""
        latest = await self._latest_season(clan_tag)
        season = season or latest
        rows = await war_repo.stored_cwl_rounds(self.db, clan_tag, season)
        if not rows or not war_repo.cwl_is_over(rows, utcnow()):
            return None
        wars = {r["cwl_round"]: await war_repo.stored_war_object(self.db, r) for r in rows}
        rounds = [[war_to_standing_row(wars[n])] if n in wars else [] for n in range(1, max(wars) + 1)]
        league = await self._season_league(clan_tag, season, running=False)
        head = [
            league_line(league, "**Season over**"),
            "The game no longer gives this group's standings, so here are our own rounds.",
            (await self._recorded_rounds([clan_tag], season)).get(clan_tag, ""),
        ]
        row = await self.db.get_clan_row(clan_tag)
        name = row["name"] if row else wars[max(wars)].clan.name
        text = "\n".join([*(x for x in head if x), "", *cwl_round_results(rounds, clan_tag, name)])
        if season == latest and not newer:
            text = with_newer_line(text, season, no_group=True)
        title = f"CWL standings · {season_title(season)}"
        e = await make_embed(self.bot, guild_id, title=title, description=text)
        e.timestamp = discord.utils.utcnow()
        clans = await self._clan_options(guild_id, clan_tag)
        view = war_views.cwl_standings_view(
            clan_tag, season, clans, our_newest_round(rounds, clan_tag), recorded=True
        )
        return await self._with_clan(e, clan_tag), view, []

    async def _group_wars(self, clan_tag: str, group: Any) -> GroupWars:
        """Every war in the group so far."""
        round_tags = self._round_tags(group)
        round_of = {t: i for i, rnd in enumerate(round_tags) for t in rnd}
        by_round: list[list[dict]] = [[] for _ in round_tags]
        wars_by_round: list[list[Any]] = [[] for _ in round_tags]
        wars = []
        for w in await self._round_wars(clan_tag, list(round_of)):
            row = war_to_standing_row(w)
            wars.append(row)
            if (i := round_of.get(getattr(w, "war_tag", None))) is not None:
                by_round[i].append(row)
                wars_by_round[i].append(w)
        standings = war_repo.cwl_standings(self._with_every_clan(wars, group))
        return GroupWars(standings, by_round, wars_by_round, len(round_of), len(round_of) - len(wars))

    async def _our_rounds(
        self, clan_tag: str, group: Any, by_round: Sequence[Sequence[dict]]
    ) -> tuple[list[Sequence[dict]], list[int]]:
        """(``by_round`` with the bot's own copy of our wars that didn't load, the numbers of the rounds
        it has none of)."""
        gone = {
            r: tags
            for r, (tags, wars) in enumerate(zip(self._round_tags(group), by_round, strict=True), 1)
            if len(wars) < len(tags) and not any(_our_side(w, clan_tag) for w in wars)
        }
        copies = await self._own_copies(clan_tag, cwl_season_key(getattr(group, "season", None)), gone)
        rounds = [
            [*wars, war_to_standing_row(copies[r])] if r in copies else wars
            for r, wars in enumerate(by_round, 1)
        ]
        return rounds, [r for r in gone if r not in copies]

    @staticmethod
    def _with_every_clan(wars: list[dict], group: Any) -> list[dict]:
        """``wars`` plus a placeholder per group clan, so every clan shows even before its first war."""
        return wars + [
            {
                "clan_tag": c.tag,
                "clan_name": c.name,
                "opp_tag": c.tag,
                "opp_name": c.name,
                "state": "preparation",
            }
            for c in group.clans
        ]

    async def place_after_round(self, clan_tag: str, round_no: int) -> RoundPlace:
        """The clan's place in the group after rounds 1..``round_no``. It isn't known when the group can't be
        read, the round is out of range or any war of those rounds hasn't ended. Finished wars' rows are
        remembered (their own cache); never raises."""
        try:
            group = await self._group(clan_tag)
            self._sync_season(group)
            round_tags = self._round_tags(group)[:round_no]
            if round_no < 1 or len(round_tags) < round_no:
                return RoundPlace()
            needed = [t for rnd in round_tags for t in rnd]
            rows_by_tag = {t: self._place_rows[t] for t in needed if t in self._place_rows}
            for t in rows_by_tag:
                self._place_rows.move_to_end(t)
            still_on = []
            for w in await self._round_wars(clan_tag, [t for t in needed if t not in rows_by_tag]):
                if state_value(w) != "warEnded":
                    still_on.append(w)
                elif (tag := getattr(w, "war_tag", None)) in needed:
                    rows_by_tag[tag] = self._place_rows[tag] = war_to_standing_row(w)
            while len(self._place_rows) > self.PLACE_CACHE_SIZE:
                self._place_rows.popitem(last=False)
            if any(t not in rows_by_tag for t in needed):
                ends = [end for w in still_on if (end := _when(getattr(w, "end_time", None)))]
                return RoundPlace(over_at=max(ends, default=None))
            by_round = [[rows_by_tag[t] for t in rnd] for rnd in round_tags]
            wars = self._with_every_clan([r for rnd in by_round for r in rnd], group)
            try:
                league = await self._season_league(
                    clan_tag, cwl_season_key(getattr(group, "season", None)), running=not group_ended(group)
                )
            except Exception:  # the place still goes out without zones
                league = None
            final = round_no == getattr(group, "number_of_rounds", None)
            standings, movement = war_repo.cwl_standings(wars), cwl_movement(by_round)
            line = cwl_place_line(standings, clan_tag, movement, league, final=final, narrow=True)
            return RoundPlace(line, final=final)
        except Exception as e:
            log.debug("No CWL place for %s after round %s: %r", clan_tag, round_no, e)
            return RoundPlace()

    async def _season_league(self, clan_tag: str, group_season: str | None, running: bool) -> str | None:
        """The league the season was played in (as recorded), else, only while the season is
        running, the clan's current war league."""
        if group_season and (league := await war_repo.season_league(self.db, clan_tag, group_season)):
            return league
        return await self._war_league(clan_tag) if running else None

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
        round_label: str,
        league: str | None,
        final: bool = False,
        *,
        ranked: bool = True,
    ) -> bytes | None:
        """The standings as a PNG image, or None if it can't be drawn (the text embed still goes
        out). ``ranked``: False while nobody has fought: no places, zones or medals."""
        zones = ranked and group_rules(league, len(rows)) is not None
        try:
            badge_urls = {}
            for c in group.clans:
                badge = getattr(c, "badge", None)
                badge_urls[c.tag] = getattr(badge, "medium", None) or getattr(badge, "url", None)
            badges = await cards.fetch_badges(badge_urls.values())
            key = war_league_key(league)
            pictures = await icons.fetch_icons([key, icons.STAR_ICON])
            card_rows = [
                cards.CardRow(
                    rank=i + 1 if ranked else None,
                    zone=(zone(league, i + 1, len(rows)) or "same") if zones else None,
                    name=s.name,
                    badge=badges.get(badge_urls.get(s.tag) or ""),
                    stars=s.total_stars,
                    destruction=s.destruction,
                    tag=s.tag,
                )
                for i, s in enumerate(rows)
            ]
            place = next((i + 1 for i, s in enumerate(rows) if s.tag == clan_tag), None)
            medals = place_medals(league, place) if ranked and place else None
            return await asyncio.to_thread(
                cards.render_cwl_standings,
                season=season_title(group.season),
                round_label=round_label,
                league=league,
                rows=card_rows,
                highlight=clan_tag,
                league_icon=pictures.get(key),
                star_icon=pictures.get(icons.STAR_ICON),
                final=final,
                medals=None if medals is None else f"{'Medals' if final else 'Medals projected'}: {medals:,}",
            )
        except Exception:
            log.exception("Couldn't draw the CWL standings card for %s", clan_tag)
            return None

    async def render_members(
        self, guild_id: int | None, clan_tag: str, *, season: str | None = None
    ) -> tuple[discord.Embed, discord.ui.View]:
        """The CWL group's Town Halls in one table (strongest clan first), our place and our war
        in the next round, with 🔄, a button to that round's lineup and the roster menu.
        ``season``: as for :meth:`render_page`. When some of the group's wars don't load, a line
        says so in place of our place."""
        group, group_season = await self._current_group(
            clan_tag, season, "Run `/cwl members` for this season's group."
        )
        lines = []
        wars = await self._group_wars(clan_tag, group)
        if wars.missing:
            lines.append(missing_wars_line(wars.missing, wars.asked, "our place is left out"))
        elif wars.fought:
            final = group_ended(group)
            try:
                league = await self._season_league(clan_tag, group_season, running=not final)
            except Exception:  # the place still goes out without zones
                log.exception("Couldn't look up the war league of %s", clan_tag)
                league = None
            final = season_over(group, self._round_tags(group), wars.by_round)
            movement = None if final else cwl_movement(wars.by_round)
            lines.append(cwl_place_line(wars.standings, clan_tag, movement, league, final=final))
        next_round = our_next_round(wars.wars, clan_tag)
        if next_round:
            lines.append(cwl_next_round_line(*next_round, clan_tag))
        lines.append(cwl_th_table(group.clans, clan_tag))
        text = "\n".join(line for line in lines if line)
        if group_ended(group):
            text = with_newer_line(text, group_season)
        title = f"{war_views.GROUP_TITLE} · {season_title(group.season)}"
        e = await make_embed(self.bot, guild_id, title=title, description=text)
        e.set_footer(text="Players at each Town Hall level · » this clan")
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        name, badge = self._group_badge(group, clan_tag)
        set_clan(e, name, clan_tag, badge)
        view = war_views.cwl_members_view(
            clan_tag,
            group_season,
            war_views.roster_options(group.clans),
            next_round[0] if next_round else None,
        )
        return e, view

    async def render_roster(
        self, guild_id: int | None, our_tag: str, clan_tag: str, *, season: str | None = None
    ) -> tuple[discord.Embed, discord.ui.View]:
        """One clan's CWL roster (from the /cwl members menu of ``our_tag``): Town Halls and hero
        levels, with "All clans" and the roster menu."""
        group, group_season = await self._current_group(
            our_tag, season, "Run `/cwl members` for this season's group."
        )
        clan = next((c for c in group.clans if c.tag == clan_tag), None)
        if clan is None:
            raise ResolveError("That clan isn't in this CWL group.")
        members = list(clan.members)
        heroes = await war_views.HEROES.get(self.coc, [m.tag for m in members])
        e = await make_embed(
            self.bot,
            guild_id,
            title=f"CWL roster · {season_title(group.season)}",
            description=cwl_roster_text(members, heroes or None),
        )
        if heroes:
            e.set_footer(text="HERO = hero levels added up")
        e.timestamp = discord.utils.utcnow()
        set_clan(e, clan.name, clan.tag, side_badge(clan))
        view = war_views.cwl_roster_view(
            our_tag, group_season, war_views.roster_options(group.clans, clan.tag)
        )
        return e, view

    @cwl.command(
        name="members",
        description="The clans in our group: Town Halls and every clan's roster",
    )
    @app_commands.describe(
        clan=CLAN_OPTION,
        user=USER_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def members(
        self, interaction: discord.Interaction, clan: str | None = None, user: discord.User | None = None
    ) -> None:
        tag = await resolve_clan_for(interaction, clan, user, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_members(interaction.guild_id, tag)
        await interaction.followup.send(embed=e, view=view)

    # ------------------------------------------------------------------ season stats (DB)

    async def render_season_page(
        self, guild_id: int | None, clan_tag: str, stat: str, season: str | None, *, picked: bool = False
    ) -> tuple[discord.Embed, discord.ui.View]:
        """The clan's CWL season ranked by ``stat`` (a /cwl stars page), with 🔄, the stat menu
        and the clan menu. ``season``: None for the clan's latest CWL with battles, which says why
        it isn't this month's unless somebody ``picked`` it. The attacks page also says who's still
        to attack in the round on its battle day, with a button to that round's Attacks page."""
        latest = await self._latest_season(clan_tag)
        season = season or latest
        rows = await war_repo.cwl_member_stats(self.db, clan_tag, season)
        title = f"{CWL_STAT_TITLES.get(stat, CWL_STAT_TITLES['stars'])} · {season_title(season)}"
        battle = await war_repo.cwl_round_in_battle(self.db, clan_tag, season) if stat == "attacks" else None
        left = ""
        if battle:
            outside = await war_repo.outside_clan(self.db, clan_tag, [m["tag"] for m, _ in battle.left])
            left = still_to_attack_line(battle.round_no, battle.end_time, battle.left, outside)
        if rows:
            recorded = (await self._recorded_rounds([clan_tag], season)).get(clan_tag, "")
            note = "\n".join(x for x in (recorded, left) if x)
            description, footer = cwl_stat_page(rows, stat, note=note)
            if season == latest and not picked:
                description = with_newer_line(description, season)
        else:
            description, footer = await self._why_empty(clan_tag, season), None
        e = await make_embed(self.bot, guild_id, title=title, description=description)
        if footer:
            e.set_footer(text=footer)
        e.timestamp = discord.utils.utcnow()
        clans = await self._clan_options(guild_id, clan_tag)
        view = war_views.cwl_stat_view(
            stat, clan_tag, season, clans, battle.round_no if battle else None, empty=not rows
        )
        return await self._with_clan(e, clan_tag), view

    async def _why_empty(self, clan_tag: str, season: str) -> str:
        """What a CWL season without any numbers says: whether it's still to come, and whether the clan
        was only added after it."""
        over = cwl_over(season)
        if utcnow() < over:
            return f"No round of {season_title(season)} is recorded yet."
        since = await counted_since(self.db, clan_tag, over.replace(day=1, hour=0))
        if since is None or since < over:
            return "No CWL data recorded for this season."
        return f"ClashHero started tracking this clan on {ts(since, 'D')}, after this CWL."

    async def _recorded_rounds(self, clan_tags: Sequence[str], season: str) -> dict[str, str]:
        """The line over a CWL season's numbers of each clan with rounds fought without the bot, the one
        that's on now included: which ones they come from."""
        stored = await war_repo.cwl_season_rounds(self.db, clan_tags, season)
        texts = {
            tag: recorded_rounds_text(rounds, over=True, total=war_repo.cwl_rounds_begun(rounds, utcnow()))
            for tag, rounds in stored.items()
        }
        return {tag: f"{ICONS['warning']} {text}" for tag, text in texts.items() if text}

    @cwl.command(
        name="attacks",
        description="Who has attacked, who missed and who still has to attack this round",
    )
    @app_commands.describe(
        clan=CLAN_OPTION,
        user=USER_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete, season=cwl_season_autocomplete)
    async def attacks(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        user: discord.User | None = None,
        season: str | None = None,
    ) -> None:
        tag = await resolve_clan_for(interaction, clan, user)
        e, view = await self.render_season_page(
            interaction.guild_id, tag, "attacks", _season(season), picked=bool(season)
        )
        await interaction.response.send_message(embed=e, view=view)

    @cwl.command(
        name="stars", description="Each player's stars, triples, destruction and defense in a CWL season"
    )
    @app_commands.describe(
        clan=CLAN_OPTION,
        user=USER_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete, season=cwl_season_autocomplete)
    async def stars_(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        user: discord.User | None = None,
        season: str | None = None,
    ) -> None:
        tag = await resolve_clan_for(interaction, clan, user)
        e, view = await self.render_season_page(
            interaction.guild_id, tag, "stars", _season(season), picked=bool(season)
        )
        await interaction.response.send_message(embed=e, view=view)

    @cwl.command(name="history", description="A player's CWL attacks and defenses, round by round")
    @app_commands.describe(
        player=PLAYERS_OPTION,
        user=USERS_OPTION,
        season="A CWL season, like November 2026 (default: every recorded season)",
    )
    @app_commands.autocomplete(player=player_autocomplete, season=cwl_season_autocomplete)
    async def history(
        self,
        interaction: discord.Interaction,
        player: str | None = None,
        user: discord.User | None = None,
        season: str | None = None,
    ) -> None:
        tags = await resolve_player_tags(interaction, player, user)
        season = _season(season)
        rows = await war_repo.player_cwl_history(self.db, tags, season)
        if player and not rows and await answered_not_followed(interaction, tags[0]):
            return
        if len(tags) == 1:
            latest = {r["player_tag"]: r["name"] for r in reversed(rows)}  # rows are newest first
            names = latest or await war_repo.player_names(self.db, tags)
            title, url = name_and_tag(names.get(tags[0]), tags[0]), player_link(tags[0])
        else:
            title, url = f"{escape((user or interaction.user).display_name)} ({len(tags)} accounts)", None
        which = season_title(season) if season else "every recorded season"
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=title[:256],
            url=url,
            description=f"{ICONS['cwl']} **CWL history** · {which}",
        )
        notes = {}
        for month in {r["cwl_season"] for r in rows}:
            clans = sorted({r["clan_tag"] for r in rows if r["cwl_season"] == month})
            for clan_tag, line in (await self._recorded_rounds(clans, month)).items():
                notes[month, clan_tag] = line
        await send_answer(interaction, embeds=fill_cwl_history(e, rows, notes))


async def setup(bot) -> None:
    await bot.add_cog(CWL(bot))
