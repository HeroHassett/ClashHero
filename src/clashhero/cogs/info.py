"""Clan and player lookups: /clan and /player."""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._accounts_ui import account_options
from clashhero.cogs._base import (
    API_ERRORS,
    BaseCog,
    answered_not_followed,
    owns_message,
    refresh_button,
    send_error,
)
from clashhero.cogs._clan_views import (
    ALL,
    CLAN_ITEMS,
    LAST,
    MEMBER_LISTS,
    NOTHING,
    NOW,
    clan_page_view,
    clans_of,
)
from clashhero.cogs._info_embeds import (
    PAGE_LABELS,
    PLAYER_ACCOUNT_TEMPLATE,
    PLAYER_PAGE_TEMPLATE,
    _enum,
    activity_days,
    activity_histogram,
    ago,
    busiest_hours,
    fit,
    history_blocks,
    membership_lines,
    number,
    pack_blocks,
    player_account_id,
    player_page_id,
    previous_names,
    profile_text,
    render_histogram,
    render_th_distribution,
    requirements,
    rushed_blocks,
    sym,
    th_distribution,
    unit_levels,
    units_blocks,
    upgrades_blocks,
    with_icon,
    zone_label,
)
from clashhero.cogs._live_embeds import ACTIVITY, clan_header, since_lines, trophy_table
from clashhero.cogs._log_embeds import arrow, result_arrow
from clashhero.cogs._options import CLAN_OPTION, PLAYER_OPTION, SEASON_OPTION, USER_OPTION
from clashhero.cogs._war_embeds import grouped_table, phone_table, plural, rank_table
from clashhero.cogs._war_views import Page, Shown, shown_as
from clashhero.constants import CLAN_TYPE_LABELS, WAR_FREQUENCY_LABELS
from clashhero.repos import ranks, stats
from clashhero.repos.capital import counted_since
from clashhero.services import cards
from clashhero.services.collector import ANSWER_SECONDS, api_down
from clashhero.services.country_flags import flag_emoji
from clashhero.services.emojis import EMOJIS
from clashhero.services.privacy import HISTORY_DAYS
from clashhero.services.units import locked_units
from clashhero.utils.fmt import (
    MISSING,
    clan_link,
    clip,
    maintenance_notice,
    make_embed,
    name_and_tag,
    plain_text,
    player_link,
    saved_line,
    shown_name,
    ts,
)
from clashhero.utils.ranked import league_name, short_league, trophy_order
from clashhero.utils.resolve import (
    clan_autocomplete,
    player_autocomplete,
    resolve_clan,
    resolve_player,
)
from clashhero.utils.seasons import (
    Window,
    game_season,
    previous_game_season,
    season_by_id,
    season_label,
    season_reach,
)
from clashhero.utils.style import ICONS, SEP, header

__all__ = ["membership_lines"]  # /clan history's list, shared with the player card's Clan History

log = logging.getLogger(__name__)

SEASON_CHOICES = [
    app_commands.Choice(name="This season", value="current"),
    app_commands.Choice(name="Last season", value="previous"),
]

MEMBER_VIEWS = [app_commands.Choice(name=name, value=view) for view, (name, _) in MEMBER_LISTS.items()]

# The views with a box for each group of members: the column that tells it, and for each value the group's
# heading (and icon). None: it isn't known.
MEMBER_GROUPS: dict[str, tuple[str, dict[Any, tuple[str, ...]]]] = {
    "role": (
        "clan_role",
        {
            "leader": ("Leader",),
            "coLeader": ("Co-Leaders",),
            "admin": ("Elders",),
            "member": ("Members",),
            None: ("Role not known",),
        },
    ),
    "war-pref": ("war_opted_in", {1: ("In", "done"), 0: ("Out", "not_done"), None: ("Not known",)}),
}

# What the game doesn't tell with a clan's members: only known of clans the bot reads itself.
TRACKED_ONLY = {"heroes": "Hero levels", "war-pref": "War preferences", "join-date": "Join dates"}


def season_window(choice: app_commands.Choice[str] | None):
    if choice is not None and choice.value == "previous":
        return previous_game_season()
    return game_season()


DONORS_WHO_LEFT = 10  # how many of them have a line in /clan donations, those who gave most


# ------------------------------------------------------------------ display helpers


def clan_heading(e: discord.Embed, name: str | None, tag: str, badge_url: str | None) -> discord.Embed:
    """As ``clan_header``, with the tag: the clan's badge beside "Name (#TAG)"."""
    return clan_header(e, name_and_tag(name, tag, escape=False), tag, badge_url)


def badge_of(clan: Any) -> str | None:
    """A coc.py clan's badge URL, if it has one."""
    return getattr(getattr(clan, "badge", None), "url", None)


def _icon_text(icon: str, value: str) -> str:
    return f"{icon} {value}" if icon else value


def _bold_icon(icon: str, value: str) -> str:
    return f"{icon} **{value}**" if icon else f"**{value}**"


def clan_info_fields(c: Any) -> list[tuple[str, str, bool]]:
    """(name, value, inline) fields for /clan info from a coc.py Clan: numbers in bold beside
    their game icons, the war record with a sign in front of every line, one fact per line."""
    trophy = EMOJIS.get("res_trophy", "🏆")
    war_league = getattr(getattr(c, "war_league", None), "name", None)
    capital_league = getattr(getattr(c, "capital_league", None), "name", None)
    loc = getattr(c, "location", None)
    location = " ".join(
        x for x in (flag_emoji(getattr(loc, "country_code", None)), getattr(loc, "name", None)) if x
    )
    record = [f"{arrow('up')} **{c.war_wins or 0:,}** won"]
    if c.public_war_log:
        record += [
            f"{arrow('down')} **{c.war_losses or 0:,}** lost",
            f"{result_arrow('tie')} **{c.war_ties or 0:,}** tied",
        ]
    record.append(f"{ICONS['war']} **{c.war_win_streak or 0}** win streak")
    asks = ("required_townhall", "required_trophies", "required_builder_base_trophies")
    fields = [
        ("Level", f"**{c.level}**", True),
        ("Members", f"**{c.member_count}**/50", True),
        ("Type", CLAN_TYPE_LABELS.get(_enum(c.type), _enum(c.type) or MISSING), True),
        ("War League", _icon_text(EMOJIS.war_league(war_league), war_league or "—"), True),
        ("Capital League", _icon_text(EMOJIS.capital_league(capital_league), capital_league or "—"), True),
        ("Location", location or "—", True),
        ("War Record", "\n".join(record), True),
        (
            "War Frequency",
            WAR_FREQUENCY_LABELS.get(_enum(c.war_frequency), _enum(c.war_frequency) or MISSING),
            True,
        ),
        ("War Log", "Public" if c.public_war_log else "Private", True),
        ("Requirements", requirements(*(getattr(c, need, None) for need in asks)), True),
        ("Clan Points", _bold_icon(trophy, f"{c.points or 0:,}"), True),
        ("Capital Trophies", _bold_icon(trophy, f"{getattr(c, 'capital_points', 0) or 0:,}"), True),
    ]
    labels = (getattr(c, "_raw_data", None) or {}).get("labels") or []
    if labels:
        value = " · ".join(f"{EMOJIS.label(lb.get('name'))} {lb.get('name')}".strip() for lb in labels)
        fields.append(("Labels", value, False))
    dist = th_distribution(getattr(m, "town_hall", None) for m in c.members)
    fields.append(("Town Hall Spread", fit(render_th_distribution(dist), 1024, "\n"), False))
    return fields


def tracking_began(since: datetime) -> str:
    return f"ClashHero started tracking this clan on {ts(since, 'D')}"


def unknown_joins(since: datetime | None, now: datetime) -> str:
    """The small line under join dates with a dash among them: what it means. ``since``: when the clan was
    added (None: no server has it now)."""
    forgotten = now - timedelta(days=HISTORY_DAYS)  # joins and leaves before that are deleted
    if since is None:
        meaning = "joins are only seen in clans ClashHero tracks"
    elif since < forgotten:
        meaning = f"joined before {ts(forgotten, 'D')}"
    else:
        meaning = f"was already here when {tracking_began(since)}"
    return f"-# {MISSING}: {meaning}. Breaks shorter than a day don't count."


def donation_totals(donated: int, received: int) -> str:
    """Donated (blue ▲) and received (red ▼), coloured as in the donation log."""
    return f"{arrow('up', 'blue')} **{donated:,}** donated · {arrow('down')} **{received:,}** received"


def donation_list(rows: Sequence[Mapping[str, Any]], *, over: bool) -> str:
    """A clan's season (``stats.clan_donations``): the totals, a line for every member and for some of
    those who left, and the sum of the others. ``over``: the season has ended."""
    gone = [r["player_tag"] for r in rows if not r["here"]]
    without = set(gone[DONORS_WHO_LEFT:])
    shown = [r for r in rows if r["player_tag"] not in without]
    rest = [r for r in rows if r["player_tag"] in without]
    # Without the places, which the order shows: on a phone the longest names need the room.
    lines = [
        (number(r["donations"]), number(r["received"]), ratio(r["donations"], r["received"]), r["name"])
        for r in shown
    ]
    stars = ["" if r["here"] else "*" for r in shown]
    parts = [
        donation_totals(sum(r["donations"] for r in rows), sum(r["received"] for r in rows)),
        phone_table(lines, ["DON", "REC", "RATIO", "NAME"], tails=stars),
    ]
    if gone:
        parts.append(f"-# \\* = {'left before the season ended' if over else 'has left the clan since'}")
    if rest:
        given, taken = sum(r["donations"] for r in rest), sum(r["received"] for r in rest)
        parts.append(
            f"-# {plural(len(rest), 'more player')} who left: {given:,} donated · {taken:,} received"
        )
    return "\n".join(parts)


def ratio(donated: int, received: int) -> str:
    if received:
        return f"{donated / received:,.1f}"
    return "∞" if donated else MISSING


def town_hall_heading(level: int | None) -> str:
    return header(f"Town Hall {level}", EMOJIS.town_hall(level)) if level else header("Town Hall not known")


@dataclass(frozen=True)
class Members:
    """A clan's members for a page, with the clan's name and badge."""

    rows: list[dict]
    clan_name: str | None
    badge: str | None
    tracked: bool
    saved: str | None = None  # the line to start with when they are saved data instead of live


class Info(BaseCog):
    """Clan and player information."""

    clan = app_commands.Group(name="clan", description="Clan information", guild_only=True)
    player = app_commands.Group(name="player", description="Player information")

    async def cog_load(self) -> None:
        # The page buttons and menus are persistent: register them so they keep working after a restart.
        self.bot.add_dynamic_items(PlayerPageButton, PlayerAccountSelect, *CLAN_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(PlayerPageButton, PlayerAccountSelect, *CLAN_ITEMS)

    # ------------------------------------------------------------------ helpers

    async def _clan_name_badge(self, clan_tag: str) -> tuple[str | None, str | None]:
        """The clan's stored name and badge URL (None for a clan the bot doesn't track)."""
        row = await self.db.get_clan_row(clan_tag)
        return (row["name"], row["badge_url"]) if row else (None, None)

    async def _members(self, clan_tag: str) -> Members:
        """A tracked clan's members from collected data, any other clan's (or one's that was only just
        linked) from the game. What's stored of a clan that isn't tracked is old, or only the players
        who were seen moving there: it's for when the game can't be asked."""
        rows = [dict(r) for r in await self.db.clan_member_rows(clan_tag)]
        tracked = clan_tag in await self.db.all_clan_tags()
        saved = None
        if not (tracked and rows):
            try:
                c = await asyncio.wait_for(self.coc.get_clan(clan_tag), ANSWER_SECONDS if rows else None)
                return Members(self._live_member_rows(c), c.name, badge_of(c), tracked)
            except Exception as e:
                if not (rows and api_down(e)):
                    raise
                saved = saved_line(self.bot, min(r["updated_at"] for r in rows))
        name, badge = await self._clan_name_badge(clan_tag)
        return Members(rows, name, badge, tracked, saved)

    @staticmethod
    def _live_member_rows(c: Any) -> list[dict]:
        return [
            {
                "player_tag": m.tag,
                "name": m.name,
                "town_hall": getattr(m, "town_hall", None),
                "trophies": m.trophies,
                "clan_role": _enum(m.role),
                "heroes_total": None,
                "war_opted_in": None,
                "league": league_name(m),
            }
            for m in c.members
        ]

    # ------------------------------------------------------------------ /clan

    async def clan_page(self, guild_id: int | None, page: str, clan: str, arg: str = NOTHING) -> Page:
        """A /clan page (see ``_clan_views``), read again for its command and for each click under it."""
        if page == "activity":
            shown, files = await self._page_activity(guild_id, clan)
            return shown, await clan_page_view(self.db, guild_id, page, clan, arg), files
        if page == "donations" and arg in (NOW, LAST):
            season = game_season() if arg == NOW else previous_game_season()
            arg = season.id  # 🔄 stays with this season when the next one begins
        e = await getattr(self, f"_page_{page}")(guild_id, clan, arg)
        e.timestamp = discord.utils.utcnow()
        return e, await clan_page_view(self.db, guild_id, page, clan, arg)

    @clan.command(name="info", description="Clan overview: leagues, war record, requirements, Town Halls")
    @app_commands.describe(clan=CLAN_OPTION)
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def clan_info(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.clan_page(interaction.guild_id, "info", tag)
        await interaction.followup.send(embed=e, view=view)

    async def _page_info(self, guild_id: int | None, tag: str, _: str) -> discord.Embed:
        c = await self.coc.get_clan(tag)
        e = await make_embed(
            self.bot,
            guild_id,
            title=clip(name_and_tag(c.name, c.tag), 256),
            url=clan_link(c.tag),
            description=plain_text(c.description)[:1000] or None,
        )
        badge = badge_of(c)
        if badge:
            e.set_thumbnail(url=badge)
        for name, value, inline in clan_info_fields(c):
            e.add_field(name=name, value=value, inline=inline)
        return e

    @clan.command(name="members", description="Member list with a chosen view")
    @app_commands.describe(
        clan=CLAN_OPTION,
        view="What to list (default: Town Hall)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.choices(view=MEMBER_VIEWS)
    async def clan_members(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        view: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, items = await self.clan_page(interaction.guild_id, "members", tag, view.value if view else "th")
        await interaction.followup.send(embed=e, view=items)

    async def _page_members(self, guild_id: int | None, tag: str, mode: str) -> discord.Embed:
        members = await self._members(tag)
        if mode in TRACKED_ONLY and not (members.tracked or members.saved):
            parts = [f"{TRACKED_ONLY[mode]} are only known for clans ClashHero tracks."]
        else:
            parts = [members.saved, await self._members_table(tag, members.rows, mode)]
        name, icon = MEMBER_LISTS[mode]
        e = await make_embed(
            self.bot,
            guild_id,
            title=with_icon(ICONS[icon], f"Members ({len(members.rows)}) · {name}"),
            description="\n".join(p for p in parts if p),
        )
        return clan_heading(e, members.clan_name, tag, members.badge)

    async def _members_table(self, tag: str, rows: list[dict], mode: str) -> str:
        """The /clan members table for a view, names last (unknown values as "—"): in one box, or in one for
        each Town Hall, league, role or war preference."""

        def th(r: dict) -> object:
            return r["town_hall"] or MISSING

        if mode == "trophies":
            rows.sort(key=lambda r: trophy_order(r["league"], r["trophies"]))
            return trophy_table(rows, whole_clan=True)
        if mode in MEMBER_GROUPS:
            column, headings = MEMBER_GROUPS[mode]
            order = list(headings)

            def group(r: dict) -> int:
                return order.index(r[column] if r[column] in headings else None)

            rows.sort(key=lambda r: (group(r), -(r["town_hall"] or 0), (r["name"] or "").casefold()))
            lines = [(th(r), r["name"]) for r in rows]
            groups = [header(*headings[order[group(r)]]) for r in rows]
            return grouped_table(lines, ["TH", "NAME"], groups)
        if mode == "heroes":
            rows.sort(key=lambda r: r["heroes_total"] or 0, reverse=True)
            lines = [(th(r), number(r["heroes_total"]), r["name"]) for r in rows]
            return rank_table(lines, ["TH", "HEROES", "NAME"])
        if mode == "join-date":
            now = datetime.now(UTC)
            joins = await stats.join_dates(self.db, tag)
            rows.sort(key=lambda r: joins.get(r["player_tag"]) or "", reverse=True)
            lines = [(ago(joins.get(r["player_tag"]), now), r["name"]) for r in rows]
            table = rank_table(lines, ["JOINED", "NAME"])
            if all(r["player_tag"] in joins for r in rows):
                return table
            return f"{table}\n{unknown_joins(await counted_since(self.db, tag, now), now)}"
        rows.sort(key=lambda r: (-(r["town_hall"] or 0), *trophy_order(r["league"], r["trophies"])))
        lines = [(number(r["trophies"]), short_league(r["league"] or MISSING), r["name"]) for r in rows]
        groups = [town_hall_heading(r["town_hall"]) for r in rows]
        return grouped_table(lines, ["CUPS", "LEAGUE", "NAME"], groups, left=[1])

    @clan.command(name="compo", description="Town Hall composition of a clan")
    @app_commands.describe(clan=CLAN_OPTION)
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def clan_compo(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.clan_page(interaction.guild_id, "compo", tag)
        await interaction.followup.send(embed=e, view=view)

    async def _page_compo(self, guild_id: int | None, tag: str, _: str) -> discord.Embed:
        members = await self._members(tag)
        rows = members.rows
        dist = th_distribution(r["town_hall"] for r in rows)
        ths = [r["town_hall"] for r in rows if r["town_hall"]]
        avg = sum(ths) / len(ths) if ths else 0
        e = await make_embed(
            self.bot,
            guild_id,
            title=with_icon(ICONS["clan"], "Town Hall composition"),
            description="\n".join(p for p in (members.saved, render_th_distribution(dist)) if p),
        )
        clan_heading(e, members.clan_name, tag, members.badge)
        e.set_footer(text=plural(len(rows), "member") + (f" · average TH {avg:.2f}" if ths else ""))
        return e

    @clan.command(name="donations", description="Season donation leaderboard for a clan")
    @app_commands.describe(
        clan=CLAN_OPTION,
        season=SEASON_OPTION,
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.choices(season=SEASON_CHOICES)
    async def clan_donations(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        e, view = await self.clan_page(interaction.guild_id, "donations", tag, season_window(season).id)
        await interaction.response.send_message(embed=e, view=view)

    async def _page_donations(self, guild_id: int | None, tag: str, season_id: str) -> discord.Embed:
        window, now = season_by_id(season_id), datetime.now(UTC)
        rows = await stats.clan_donations(self.db, tag, window.id, min(window.end, now))
        if any(r["donations"] or r["received"] for r in rows):
            body = donation_list(rows, over=window.end <= now)
        else:
            body = f"No donations recorded {season_reach(window)}."
        title = with_icon(sym("ui_castle"), "Donations")
        e = await make_embed(self.bot, guild_id, title=title, description=body)
        name, badge = await self._clan_name_badge(tag)
        clan_heading(e, name, tag, badge)
        e.set_footer(text=f"Season · {season_label(window)}")
        return e

    @clan.command(name="lastseen", description="When each member was last active (estimated)")
    @app_commands.describe(clan=CLAN_OPTION)
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def clan_lastseen(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan)
        e, view = await self.clan_page(interaction.guild_id, "lastseen", tag)
        await interaction.response.send_message(embed=e, view=view)

    async def _page_lastseen(self, guild_id: int | None, tag: str, _: str) -> discord.Embed:
        now = datetime.now(UTC)
        rows = await stats.lastseen_rows(self.db, tag, now)
        lines = [(ago(r["last_seen"], now), number(r["day_activity"]), r["name"]) for r in rows]
        body = rank_table(lines, ["SEEN", "24H", "NAME"])
        if not all(r["last_seen"] for r in rows) and (since := await counted_since(self.db, tag, now)):
            body += f"\n-# {MISSING}: not seen active since {tracking_began(since)}."
        title = with_icon(ICONS["time"], "Last seen")
        e = await make_embed(self.bot, guild_id, title=title, description=body)
        name, badge = await self._clan_name_badge(tag)
        clan_heading(e, name, tag, badge)
        e.set_footer(text=f"24H: {ACTIVITY}")
        return e

    @clan.command(name="activity", description="Hourly activity graph over the last 7 days")
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(clan="Clan tag or alias (default: every clan)")
    async def clan_activity(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        everyone = not clan and len(await self.db.get_guild_clans(interaction.guild_id)) > 1
        tag = ALL if everyone else await resolve_clan(interaction, clan)
        shown, view, files = await self.clan_page(interaction.guild_id, "activity", tag)
        await interaction.response.send_message(**shown_as(shown), view=view, files=files)

    async def _page_activity(self, guild_id: int | None, clan: str) -> tuple[Shown, list[discord.File]]:
        """The lines above the picture and the picture, or an embed with both as text when it can't be
        drawn."""
        tags = await clans_of(self.db, guild_id, clan)
        settings = await self.db.get_guild_settings(guild_id)
        offset, now = settings["timezone_offset_min"] or 0, datetime.now(UTC)
        rows = await stats.activity_week(self.db, tags, now)
        buckets, tz = activity_histogram(rows, offset), zone_label(offset)
        days = activity_days(rows, now.replace(minute=0, second=0, microsecond=0))
        busiest, counted = busiest_hours(buckets, offset, now), f"Activity: {ACTIVITY}"
        since = await self._linked_this_week(tags, now)
        image = await self._activity_image(tags, buckets, tz, days=days)
        if image is not None:
            notice = maintenance_notice(self.bot)
            small = SEP.join([counted, f"Updated {ts(now)}"])
            above = [f"-# {notice}" if notice else None, busiest, *since, f"-# {small}"]
            return "\n".join(filter(None, above)), [image]
        chart = render_histogram(buckets) if any(buckets) else cards.NO_ACTIVITY
        e = await make_embed(
            self.bot,
            guild_id,
            title=await self._activity_title(tags),
            description="\n".join(filter(None, [busiest, chart, *since])),
            timestamp=now,
        )
        e.set_footer(text=f"Last {plural(days, 'day')}, hours in {tz} · {counted}")
        return e, []

    async def _linked_this_week(self, tags: list[str], now: datetime) -> list[str]:
        """Small print for the clans that were only added in the last seven days: since when they count."""
        week = Window("", now - timedelta(days=7), now + timedelta(days=1))
        since = {tag: await counted_since(self.db, tag, week.start) for tag in tags}
        names = {tag: (await self._clan_name_badge(tag))[0] or tag for tag in tags}
        return since_lines(week, since, names)

    async def _activity_title(self, tags: list[str]) -> str:
        """ "Activity · Clan name" for one clan, "Activity · 12 clans" for several (within the
        256 characters a title may have)."""
        if len(tags) != 1:
            return f"Activity · {len(tags)} clans"
        name = shown_name((await self._clan_name_badge(tags[0]))[0], "")
        return clip(f"Activity · {escape_markdown(name) if name else tags[0]}", 256)

    async def _activity_image(
        self, tags: list[str], buckets: list[int], tz: str, *, days: int = 7
    ) -> discord.File | None:
        """The activity chart as an image, or None (logged) if it can't be drawn."""
        try:
            found = {tag: await self.db.get_clan_row(tag) for tag in tags}
            names = tuple(shown_name(row["name"] if row else None, tag) for tag, row in found.items())
            title, clans, badge = f"{len(tags)} clans", names, None
            if len(tags) == 1:
                [title], clans = names, (tags[0],)
                url = found[tags[0]]["badge_url"] if found[tags[0]] else None
                badge = (await cards.fetch_badges([url])).get(url) if url else None
            card = cards.ActivityCard(title, clans, tuple(buckets), tz, days, badge, tags=tuple(found))
            png = await asyncio.to_thread(cards.render_activity, card)
        except Exception:
            log.exception("Couldn't draw the activity chart for %s", tags)
            return None
        return discord.File(io.BytesIO(png), filename="clan-activity.png")

    @clan.command(name="history", description="A player's join/leave history across tracked clans")
    @app_commands.describe(player=PLAYER_OPTION, user=USER_OPTION)
    @app_commands.autocomplete(player=player_autocomplete)
    async def clan_history(
        self, interaction: discord.Interaction, player: str | None = None, user: discord.User | None = None
    ) -> None:
        tag = await resolve_player(interaction, player, user)
        rows = await stats.membership_history(self.db, tag)
        if player and not rows and await answered_not_followed(interaction, tag):
            return
        if not interaction.response.is_done():
            await interaction.response.defer()
        try:
            embeds, view = await render_player_page(self.bot, interaction.guild_id, tag, "history")
        except API_ERRORS:  # also an account that was deleted or banned: what's stored of it stays
            await interaction.followup.send(embed=await self._stored_history(interaction.guild_id, tag, rows))
        else:
            await interaction.followup.send(embeds=embeds, view=view)

    async def _stored_history(self, guild_id: int | None, tag: str, rows: Sequence[Any]) -> discord.Embed:
        """A player's joins and leaves, without what only their profile tells."""
        known = await self.db.get_player_row(tag)
        lines = membership_lines(rows) or ["No join/leave events recorded for this player."]
        e = await make_embed(
            self.bot,
            guild_id,
            title=name_and_tag(known["name"] if known else None, tag),
            url=player_link(tag),
            description="\n".join(lines),
        )
        e.set_footer(text="Clan history · joins and leaves seen in tracked clans")
        return e

    # ------------------------------------------------------------------ /player

    async def _send_page(
        self, interaction: discord.Interaction, player: str | None, user: discord.User | None, page: str
    ) -> None:
        tag = await resolve_player(interaction, player, user)
        await interaction.response.defer()
        embeds, view = await render_player_page(self.bot, interaction.guild_id, tag, page)
        await interaction.followup.send(embeds=embeds, view=view)

    @player.command(name="info", description="Player profile, linked user, name history and activity")
    @app_commands.describe(player=PLAYER_OPTION, user=USER_OPTION)
    @app_commands.autocomplete(player=player_autocomplete)
    async def player_info(
        self, interaction: discord.Interaction, player: str | None = None, user: discord.User | None = None
    ) -> None:
        await self._send_page(interaction, player, user, "profile")

    @player.command(
        name="units", description="Troop, spell, hero and pet levels compared with the Town Hall's max"
    )
    @app_commands.describe(player=PLAYER_OPTION, user=USER_OPTION)
    @app_commands.autocomplete(player=player_autocomplete)
    async def player_units(
        self, interaction: discord.Interaction, player: str | None = None, user: discord.User | None = None
    ) -> None:
        await self._send_page(interaction, player, user, "units")

    @player.command(name="upgrades", description="Remaining upgrades for the current Town Hall")
    @app_commands.describe(player=PLAYER_OPTION, user=USER_OPTION)
    @app_commands.autocomplete(player=player_autocomplete)
    async def player_upgrades(
        self, interaction: discord.Interaction, player: str | None = None, user: discord.User | None = None
    ) -> None:
        await self._send_page(interaction, player, user, "upgrades")

    @player.command(name="rushed", description="Units below the previous Town Hall's max levels")
    @app_commands.describe(player=PLAYER_OPTION, user=USER_OPTION)
    @app_commands.autocomplete(player=player_autocomplete)
    async def player_rushed(
        self, interaction: discord.Interaction, player: str | None = None, user: discord.User | None = None
    ) -> None:
        await self._send_page(interaction, player, user, "rushed")


# ------------------------------------------------------------------ player pages


def league_thumbnail(p: Any) -> str | None:
    """The player's league icon at its small size (72 px), for the card's thumbnail."""
    raw = getattr(p, "_raw_data", None)
    if isinstance(raw, dict) and isinstance(raw.get("leagueTier"), dict):
        return (raw["leagueTier"].get("iconUrls") or {}).get("small")
    icon = getattr(getattr(p, "league", None), "icon", None)
    return getattr(icon, "small", None) or getattr(icon, "url", None)


async def render_player_page(
    client, guild_id: int | None, tag: str, page: str
) -> tuple[list[discord.Embed], discord.ui.View]:
    """Fetch a player and build one page of their card (embeds plus the page buttons, and the
    menu of their owner's other linked accounts)."""
    p = await client.coc.get_player(tag)
    db = client.db
    link = await db.get_link(p.tag)
    title, url = name_and_tag(p.name, p.tag), player_link(p.tag)
    if page == "profile":
        row = await db.get_player_row(p.tag)
        season = game_season().id
        totals = await stats.player_season_totals(db, p.tag, season)
        tracked = None
        if totals and totals["donations"] is not None:
            tracked = (totals["donations"] or 0, totals["received"] or 0)
        names = [name for name, _ in previous_names(await db.name_history(p.tag), p.name)]
        description = profile_text(
            p,
            discord_id=link["discord_user_id"] if link else None,
            verified=bool(link and link["verified"]),
            last_seen=row["last_seen"] if row else None,
            season=tracked,
            wins=await stats.player_season_wins(db, p.tag, season),
            names=names,
            country=await ranks.player_country(db, p.tag),
            best_finish=await ranks.best_finish(db, p.tag),
        )
        embed = await make_embed(client, guild_id, title=title, url=url, description=description)
        icon = league_thumbnail(p)
        if icon:
            embed.set_thumbnail(url=icon)
        embeds = [embed]
    else:
        if page == "history":
            clan = getattr(p, "clan", None)
            current = (clan.name, clan.tag, _enum(getattr(p, "role", None)) or None) if clan else None
            events = await stats.membership_history(db, p.tag)
            blocks = history_blocks(current, events, await db.player_clan_seasons(p.tag))
        else:
            units, th = unit_levels(p), p.town_hall or 0
            if page == "units":
                blocks = units_blocks(units, th)
            elif page == "upgrades":
                blocks = upgrades_blocks(units, th, locked_units(p, units, th))
            else:  # rushed compares with the Town Hall before
                blocks = rushed_blocks(units, th, locked_units(p, units, th - 1))
        pages = pack_blocks(blocks)
        first = await make_embed(client, guild_id, title=title, url=url, description=pages[0])
        embeds = [first, *(discord.Embed(color=first.color, description=d) for d in pages[1:])]
    clan = getattr(p, "clan", None)
    if clan is not None:  # the player's clan above their name, with its badge
        clan_heading(embeds[0], clan.name, clan.tag, badge_of(clan))
    embeds[-1].set_footer(text=f"{PAGE_LABELS[page]} · TH{p.town_hall or MISSING}")
    embeds[-1].timestamp = datetime.now(UTC)
    accounts = await db.get_links(link["discord_user_id"]) if link else []
    return embeds, player_page_view(page, p.tag, accounts)


def player_page_view(page: str, tag: str, accounts: Sequence[Any] = ()) -> discord.ui.View:
    """Profile · Units · Upgrades, and below them Rushed · Clan History · 🔄 (the current page's
    button highlighted and disabled): two rows, as a phone has no room for more than three of them.
    Then a menu of the owner's linked accounts (when the player is linked and the owner has more
    than one)."""
    view = discord.ui.View(timeout=None)
    for i, name in enumerate(("profile", "units", "upgrades", "rushed", "history")):
        view.add_item(PlayerPageButton(name, tag, current=name == page, row=i // 3))
    view.add_item(PlayerPageButton(page, tag, refresh=True, row=1))
    if len(accounts) > 1:
        view.add_item(PlayerAccountSelect(page, account_options(accounts, tag), row=2))
    return view


async def show_player_page(interaction: discord.Interaction, tag: str, page: str) -> None:
    """Answer a page button or the account menu: switch the card in place for whoever ran the
    command, else send the page as a private reply."""
    try:
        in_place = owns_message(interaction)
        if in_place:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        embeds, view = await render_player_page(interaction.client, interaction.guild_id, tag, page)
        if in_place:
            await interaction.edit_original_response(embeds=embeds, view=view)
        else:
            await interaction.followup.send(embeds=embeds, view=view, ephemeral=True)
    except Exception as e:  # buttons and menus have no command error handler
        await send_error(interaction, e)


class PlayerPageButton(discord.ui.DynamicItem[discord.ui.Button], template=PLAYER_PAGE_TEMPLATE):
    """Switches a player card to another page (or refreshes it), fetching the player again.
    Persistent: works on old messages after a restart. See ``owns_message`` for who switches the
    card itself."""

    def __init__(
        self, page: str, tag: str, *, current: bool = False, refresh: bool = False, row: int | None = None
    ) -> None:
        if refresh:
            button = refresh_button(player_page_id(page, tag, refresh=True))
        else:
            button = discord.ui.Button(
                label=PAGE_LABELS[page],
                style=discord.ButtonStyle.primary if current else discord.ButtonStyle.secondary,
                disabled=current,
                custom_id=player_page_id(page, tag),
            )
        super().__init__(button, row=row)
        self.page, self.tag = page, f"#{tag.lstrip('#')}"

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["page"], match["tag"], refresh=bool(match["refresh"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await show_player_page(interaction, self.tag, self.page)


class PlayerAccountSelect(discord.ui.DynamicItem[discord.ui.Select], template=PLAYER_ACCOUNT_TEMPLATE):
    """The owner's linked accounts under a player card (Town Hall icon, name, tag; the shown one
    ticked): picking one shows it on the same page. Persistent like the page buttons."""

    def __init__(
        self, page: str, options: Sequence[discord.SelectOption] = (), *, row: int | None = None
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=player_account_id(page),
                placeholder="Switch account",
                options=list(options) or [discord.SelectOption(label=MISSING, value="none")],
            ),
            row=row,
        )
        self.page = page

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match):
        return cls(match["page"], getattr(item, "options", None) or ())

    async def callback(self, interaction: discord.Interaction) -> None:
        values = self.item.values or (interaction.data or {}).get("values") or []
        if not values or values[0] == "none":
            await interaction.response.defer()
            return
        await show_player_page(interaction, values[0], self.page)


async def setup(bot) -> None:
    await bot.add_cog(Info(bot))
