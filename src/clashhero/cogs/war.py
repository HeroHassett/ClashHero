"""Regular war views, war history, target calling and hit/defense rate stats.

/war current|lineup|remaining|log|history, /caller assign|clear|list, /stats attacks|defense
"""

from __future__ import annotations

import coc
import discord
from discord import app_commands

from clashhero.cogs import _war_views as war_views
from clashhero.cogs._base import BaseCog
from clashhero.cogs._war_embeds import (
    PERIOD_CHOICES,
    TOP_PLAYERS,
    WAR_TYPE_CHOICES,
    attack_rank_table,
    attack_totals,
    attacks_embed,
    calls_embed,
    defense_rank_table,
    defense_totals,
    history_embed,
    lineup_embed,
    matchup_embed,
    period_bounds,
    plural,
    remaining_embed,
    resolve_player_tags,
    set_clan,
    side_badge,
    state_value,
    stats_footer,
    war_log_embed,
    war_overview_embed,
    war_sides,
    with_notice,
)
from clashhero.cogs._war_views import WAR_ITEMS, remaining_view, war_page_view
from clashhero.repos import war as war_repo
from clashhero.utils.checks import has_permission, require
from clashhero.utils.fmt import chunk_lines, guild_color, maintenance_notice, make_embed
from clashhero.utils.resolve import (
    ResolveError,
    clan_autocomplete,
    clans_autocomplete,
    player_autocomplete,
    resolve_clan,
    resolve_clans,
    resolve_player,
)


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
            raise ResolveError(f"`{clan_tag}` isn't in a war right now.")
        return w

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*WAR_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(*WAR_ITEMS)

    async def render_page(
        self, guild_id: int | None, clan_tag: str, page: str
    ) -> tuple[discord.Embed, discord.ui.View]:
        """The clan's current war as the Overview, Lineup, Matchup or Attacks page, with the page
        buttons. During CWL it's the round's own page (/cwl round, /cwl lineup): the round number,
        the round menu, and the lineup and matchup of the round in preparation. That includes
        round 1's preparation day, when coc.py shows no current war yet."""
        try:
            w = await self._live_war(clan_tag)
        except ResolveError as not_in_war:
            cwl = self.bot.get_cog("CWL")
            if cwl is None:
                raise
            try:
                return await cwl.render_page(guild_id, clan_tag, page)
            except (ResolveError, coc.ClashOfClansException):
                raise not_in_war from None
        cwl = self.bot.get_cog("CWL") if getattr(w, "is_cwl", False) else None
        if cwl is not None:
            return await cwl.render_page(guild_id, clan_tag, page)
        color = await guild_color(self.bot, guild_id)
        if page == "overview":
            e = war_overview_embed(w, clan_tag, color)
        elif page == "attacks":
            e = attacks_embed(w, clan_tag, color)
        else:
            tags = [m.tag for side in (w.clan, w.opponent) for m in side.members]
            heroes = await war_views.HEROES.get(self.coc, tags)
            if page == "lineup":
                e = lineup_embed(w, clan_tag, color, heroes=heroes or None)
            else:
                e = matchup_embed(w, clan_tag, color, heroes=heroes)
        e.timestamp = discord.utils.utcnow()  # when it was read: 🔄 visibly updates it
        return with_notice(e, maintenance_notice(self.bot)), war_page_view(page, clan_tag)

    async def render_remaining(
        self, guild_id: int | None, clan_tag: str, mention: bool
    ) -> tuple[list[str], discord.Embed, discord.ui.View]:
        """(pings, embed, 🔄 view) for who still has attacks. With ``mention``, each player's linked
        Discord user is named in the embed (that never notifies) and returned in ``pings``."""
        w = await self._live_war(clan_tag)
        ours, _ = war_sides(w, clan_tag)
        per = getattr(w, "attacks_per_member", None) or (1 if w.is_cwl else 2)
        members = [
            {"tag": m.tag, "name": m.name, "map_position": m.map_position, "town_hall": m.town_hall}
            for m in ours.members
        ]
        attacks = [{"attacker_tag": a.attacker_tag} for a in (ours.attacks or [])]
        left = war_repo.remaining_attacks(members, attacks, per)
        links = await self.db.links_for_tags([m["tag"] for m, _ in left]) if mention else {}
        e = await make_embed(self.bot, guild_id, title="Remaining attacks")
        remaining_embed(e, w, clan_tag, left, links)
        pings = list(dict.fromkeys(f"<@{links[m['tag']]}>" for m, _ in left if m["tag"] in links))
        return pings, e, remaining_view(clan_tag, mention)

    # ------------------------------------------------------------------ /war

    @war.command(name="current", description="Score, timers and TH matchup of the current war")
    @app_commands.autocomplete(clan=clan_autocomplete)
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
    async def lineup(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        e, view = await self.render_page(interaction.guild_id, tag, "lineup")
        await interaction.followup.send(embed=e, view=view)

    @war.command(name="remaining", description="Members who still have war attacks left")
    @app_commands.describe(mention="Ping the linked Discord users (Bot Manager)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def remaining(
        self, interaction: discord.Interaction, clan: str | None = None, mention: bool = False
    ) -> None:
        if mention:
            await require(interaction, "bot")  # pings up to 50 people
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        pings, e, view = await self.render_remaining(interaction.guild_id, tag, mention)
        # Mentions inside an embed never notify anyone, so the pings go in the message itself
        # (whole mentions per message: one cut in half would show as raw text).
        chunks = [c.replace("\n", " ").strip() for c in chunk_lines(pings, 1990)] if pings else [""]
        allowed = discord.AllowedMentions(everyone=False, roles=False, users=mention)
        await interaction.followup.send(
            content=chunks[0] or None, embed=e, view=view, allowed_mentions=allowed
        )
        for text in chunks[1:]:
            await interaction.followup.send(content=text, allowed_mentions=allowed)

    @war.command(name="log", description="Recent war results from the in-game war log")
    @app_commands.autocomplete(clan=clan_autocomplete)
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

    @war.command(name="history", description="A player's war performance (hit rate, 3★%, defense)")
    @app_commands.describe(
        player="Player tag (default: your linked accounts)", user="A Discord user's accounts"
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
        since, until, label = period_bounds(period.value if period else "90d")
        h = await war_repo.player_war_history(
            self.db, tags, since=since, until=until, war_type=war_type.value if war_type else None
        )
        names = await war_repo.player_names(self.db, tags)
        name = (
            names.get(tags[0], tags[0])
            if len(tags) == 1
            else f"{(user or interaction.user).display_name} ({len(tags)} accounts)"
        )
        color = await guild_color(self.bot, interaction.guild_id)
        tag = tags[0] if len(tags) == 1 else None
        e = history_embed(name, label, h, color, tag=tag)
        await interaction.response.send_message(embed=with_notice(e, maintenance_notice(self.bot)))

    # ------------------------------------------------------------------ /caller

    async def _caller_war(self, interaction: discord.Interaction, clan: str | None) -> dict:
        tag = await resolve_clan(interaction, clan)
        w = await war_repo.current_war(self.db, tag)
        if w is None or w["state"] == "warEnded":
            raise ResolveError(
                "No active war found for that clan yet (it may take a couple of minutes to appear)."
            )
        return w

    @caller.command(name="assign", description="Claim an enemy base in the current war")
    @app_commands.describe(
        position="Enemy map position", player="Your attacking account (default: your main)"
    )
    @app_commands.autocomplete(clan=clan_autocomplete, player=player_autocomplete)
    async def caller_assign(
        self,
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1, 50],
        player: str | None = None,
        note: str | None = None,
        clan: str | None = None,
    ) -> None:
        w = await self._caller_war(interaction, clan)
        if position > (w["team_size"] or 50):
            raise ResolveError(f"This war only has {w['team_size']} bases.")
        if player:
            tag = await resolve_player(interaction, player)
        else:
            linked = await self.db.get_linked_tags(interaction.user.id)
            tag = linked[0] if linked else None
        link = await self.db.get_link(tag) if tag else None
        owner = link["discord_user_id"] if link else interaction.user.id
        await war_repo.set_caller(
            self.db,
            interaction.guild_id,
            w["id"],
            position,
            player_tag=tag,
            user_id=owner,
            note=note,
            assigned_by=interaction.user.id,
        )
        await interaction.response.send_message(embed=await self._callers_embed(interaction, w))

    @caller.command(name="clear", description="Remove a claim (or all claims) in the current war")
    @app_commands.describe(position="Enemy map position; omit to clear every claim (managers only)")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def caller_clear(
        self,
        interaction: discord.Interaction,
        position: app_commands.Range[int, 1, 50] | None = None,
        clan: str | None = None,
    ) -> None:
        w = await self._caller_war(interaction, clan)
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
                and existing[0]["user_id"] != interaction.user.id
                and not await has_permission(interaction, "bot")
            ):
                raise ResolveError("Only the person who claimed that base (or a manager) can clear it.")
        n = await war_repo.clear_caller(self.db, interaction.guild_id, w["id"], position)
        msg = f"Cleared {plural(n, 'claim')}."
        await interaction.response.send_message(msg, embed=await self._callers_embed(interaction, w))

    @caller.command(name="list", description="Show claimed bases in the current war")
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def caller_list(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        w = await self._caller_war(interaction, clan)
        await interaction.response.send_message(embed=await self._callers_embed(interaction, w))

    async def _callers_embed(self, interaction: discord.Interaction, w: dict) -> discord.Embed:
        callers = await war_repo.get_callers(self.db, interaction.guild_id, w["id"])
        enemies = {m["map_position"]: m for m in await war_repo.war_members(self.db, w["id"], opponent=True)}
        attacks = await war_repo.war_attacks(self.db, w["id"])
        best: dict[str, int] = {}
        for a in attacks:
            if not a["is_opponent"]:
                best[a["defender_tag"]] = max(best.get(a["defender_tag"], 0), a["stars"])
        names = await war_repo.player_names(self.db, [c["player_tag"] for c in callers if c["player_tag"]])
        e = await make_embed(self.bot, interaction.guild_id)
        calls_embed(e, w, callers, enemies, best, names)
        name, badge = w.get("clan_name"), w.get("clan_badge_url")
        if not name or not badge:  # wars stored before the clan's name and badge were
            row = await self.db.get_clan_row(w["clan_tag"])
            name = name or (row["name"] if row else None)
            badge = badge or (row["badge_url"] if row else None)
        return set_clan(e, name, w["clan_tag"], badge)

    async def _one_clan(self, e: discord.Embed, tags: list[str]) -> discord.Embed:
        """With a single clan, show it (badge and name) on the stats embed."""
        if len(tags) == 1 and (row := await self.db.get_clan_row(tags[0])):
            set_clan(e, row["name"], tags[0], row["badge_url"])
        return e

    # ------------------------------------------------------------------ /stats

    @stats.command(name="attacks", description="War 3★ hit rates per player")
    @app_commands.describe(
        clans="Clan tags/aliases separated by spaces (default: all)", town_hall="Only attackers of this TH"
    )
    @app_commands.choices(period=PERIOD_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def stats_attacks(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        period: app_commands.Choice[str] | None = None,
        war_type: app_commands.Choice[str] | None = None,
        town_hall: app_commands.Range[int, 1, 20] | None = None,
        min_attacks: app_commands.Range[int, 1, 100] = 1,
    ) -> None:
        tags = await resolve_clans(interaction, clans)
        since, until, label = period_bounds(period.value if period else None)
        kind = war_type.value if war_type else None
        rows = await war_repo.attack_leaderboard(
            self.db, tags, since=since, until=until, war_type=kind, town_hall=town_hall
        )
        rows = [r for r in rows if r[1].attacks >= min_attacks]
        wars = await war_repo.count_wars(self.db, tags, since=since, until=until, war_type=kind)
        top = rows[:TOP_PLAYERS]
        names = await war_repo.player_names(self.db, [t for t, _ in top])
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title="War hit rates (3★)",
            description=(
                attack_totals(rows) + "\n" + attack_rank_table(top, names)
                if rows
                else "No war attacks recorded for these filters."
            ),
        )
        e.set_footer(
            text=stats_footer(war_type.name if war_type else None, label, wars, town_hall, len(rows))
        )
        await interaction.response.send_message(embed=await self._one_clan(e, tags))

    @stats.command(name="defense", description="War defense hold rates per player")
    @app_commands.describe(
        clans="Clan tags/aliases separated by spaces (default: all)", town_hall="Only defenders of this TH"
    )
    @app_commands.choices(period=PERIOD_CHOICES, war_type=WAR_TYPE_CHOICES)
    @app_commands.autocomplete(clans=clans_autocomplete)
    async def stats_defense(
        self,
        interaction: discord.Interaction,
        clans: str | None = None,
        period: app_commands.Choice[str] | None = None,
        war_type: app_commands.Choice[str] | None = None,
        town_hall: app_commands.Range[int, 1, 20] | None = None,
    ) -> None:
        tags = await resolve_clans(interaction, clans)
        since, until, label = period_bounds(period.value if period else None)
        kind = war_type.value if war_type else None
        rows = await war_repo.defense_leaderboard(
            self.db, tags, since=since, until=until, war_type=kind, town_hall=town_hall
        )
        wars = await war_repo.count_wars(self.db, tags, since=since, until=until, war_type=kind)
        top = rows[:TOP_PLAYERS]
        names = await war_repo.player_names(self.db, [t for t, _ in top])
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title="War defense hold rates (not tripled)",
            description=(
                defense_totals(rows) + "\n" + defense_rank_table(top, names)
                if rows
                else "No war defenses recorded for these filters."
            ),
        )
        e.set_footer(
            text=stats_footer(war_type.name if war_type else None, label, wars, town_hall, len(rows))
        )
        await interaction.response.send_message(embed=await self._one_clan(e, tags))


async def setup(bot) -> None:
    await bot.add_cog(War(bot))
