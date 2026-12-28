"""Push events: prizes for a clan's best finishes of a Legend I season. Leaders set one up with a
form; the standings then keep themselves up to date, and when the season is over the leaders get who
finished where, who won what and who didn't qualify, to check before the winners are posted.

The bot only reports: it never pays anyone.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta

import discord
from discord import app_commands
from discord.ext import tasks
from discord.utils import escape_markdown

from clashhero.cogs import _push_embeds as posts
from clashhero.cogs import _push_views as views
from clashhero.cogs._base import BaseCog, ChannelOrThread, check_can_post, keep_running
from clashhero.cogs._options import CLAN_OPTION, SEASON_OPTION
from clashhero.cogs._roster_views import clip_lines, md_name, names_text
from clashhero.cogs.rosters import _ask
from clashhero.repos import push_events as repo
from clashhero.repos.push_rules import COUNT, SKIP, Entrant, PushEvent
from clashhero.repos.push_text import read_players
from clashhero.services.collector import FINISH_SETTLED
from clashhero.utils.checks import manager, require
from clashhero.utils.fmt import clip
from clashhero.utils.resolve import ResolveError, clan_autocomplete, resolve_clan
from clashhero.utils.seasons import (
    Window,
    game_season,
    previous_game_season,
    season_for_date,
    season_label,
)
from clashhero.utils.style import SEP, ok_embed
from clashhero.utils.tags import player_links_to_tags

log = logging.getLogger(__name__)

LOOP_MINUTES = 5
ACT_WITHIN = timedelta(days=7)  # how long the leaders have to act on the results or the CWL check
EVENT_OPTION = "Which push event (default: the one that's running)"
RULES = "rules"
DECISIONS = [
    app_commands.Choice(name="Count them", value=COUNT),
    app_commands.Choice(name="Skip them", value=SKIP),
    app_commands.Choice(name="Let the rules decide", value=RULES),
]
STARTS = [
    app_commands.Choice(name="Everyone in the clan", value=views.EVERYONE),
    app_commands.Choice(name="Legend I only", value=views.LEGEND_ONE),
]


# ------------------------------------------------------------------ options


def seasons(now: datetime) -> dict[str, Window]:
    """The seasons an event can be for."""
    this = game_season(now)
    return {"this": this, "next": game_season(this.end), "last": previous_game_season(now)}


def pick_season(raw: str | None, now: datetime) -> Window:
    """The season picked from the list, or typed as "next", "last season" or a date in it."""
    choices = seasons(now)
    word = (raw or "this").strip().casefold().removesuffix(" season")
    found = choices.get(word) or season_for_date(word)
    if found not in choices.values():
        raise ResolveError("Pick this season, the next season or the last season.")
    return found


async def season_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    labels = {
        f"{word.capitalize()} season{SEP}{season_label(w)}": w.id for word, w in seasons(views._now()).items()
    }
    typed = current.strip().casefold()
    return [app_commands.Choice(name=n, value=v) for n, v in labels.items() if typed in n.casefold()]


async def _event_labels(db, events: list[PushEvent]) -> dict[int, str]:
    """``The clan · Nov 30 – Dec 28, 2026`` for each event id."""
    out = {}
    for e in events:
        row = await db.get_clan_row(e.clan_tag)
        season = season_label(e.season)
        out[e.id] = f"{clip(row['name'] if row else e.clan_tag, 60)}{SEP}{season}"
    return out


async def event_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    db = interaction.client.db
    labels = await _event_labels(db, await repo.list_events(db, interaction.guild_id))
    typed = current.strip().casefold()
    found = [app_commands.Choice(name=n, value=str(i)) for i, n in labels.items() if typed in n.casefold()]
    return found[:25]


def settled(event: PushEvent, now: datetime) -> bool:
    """Nothing more is coming, and nothing's left to do: the winners are posted, and their CWL check or
    the game's last corrections are behind them. Leaders without a public channel may announce the winners
    themselves, which the bot can't see: they get a while after the last post that asks them to act."""
    announced = event.posted is not None and not posts.not_public(event)
    if event.public and not announced:
        return False
    if event.cwl_check and (event.posted or event.results_shown) != "[]":
        return event.cwl_sent and now >= repo.cwl_check_at(event.season) + ACT_WITHIN
    if announced:
        return now >= event.season.end + FINISH_SETTLED
    return event.results_shown is not None and now >= event.season.end + ACT_WITHIN


async def _open_events(interaction: discord.Interaction) -> list[PushEvent]:
    """The events a command without its ``event`` option can mean. A settled one is still open for a
    while, but gives way to the others."""
    now = views._now()
    events = await repo.list_events(interaction.client.db, interaction.guild_id, open_at=now)
    return [e for e in events if not settled(e, now)] or events


async def pick_event(interaction: discord.Interaction, raw: str | None) -> PushEvent:
    """The event picked, or the only one it can be."""
    db, guild_id = interaction.client.db, interaction.guild_id
    if raw:
        event = await repo.get_event(db, guild_id, int(raw)) if raw.isdecimal() and len(raw) < 19 else None
        if event is None:
            raise ResolveError("Pick a push event from the list in the `event` option.")
        return event
    events = await _open_events(interaction)
    if not events:
        raise ResolveError("No push event is running here. Set one up with `/pushevent create`.")
    if len(events) > 1:
        labels = await _event_labels(db, events)
        listed = "\n".join(f"- {escape_markdown(label)}" for label in labels.values())
        raise ResolveError(f"Which push event? Pick one in the `event` option:\n{listed}")
    return events[0]


async def entrant_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """The event's players, or every open event's while none is picked."""
    db, raw = interaction.client.db, getattr(interaction.namespace, "event", None)
    try:
        events = [await pick_event(interaction, raw)] if raw else await _open_events(interaction)
    except ResolveError:
        return []
    typed = current.strip().casefold()
    entrants = [e for event in events for e in await repo.entrants(db, event.id)]
    labels = {e.tag: f"{clip(e.name, 80)} ({e.tag})" for e in entrants}
    found = [app_commands.Choice(name=n, value=t) for t, n in labels.items() if typed in n.casefold()]
    return found[:25]


async def pick_entrant(db, event: PushEvent, raw: str) -> Entrant:
    """One of the event's players, by tag or by exact name."""
    entrants, typed = await repo.entrants(db, event.id), raw.strip()
    found = [e for e in entrants if e.tag == typed.upper()]
    found = found or [e for e in entrants if e.name.casefold() == typed.casefold()]
    if not found:
        raise ResolveError(f"**{md_name(clip(typed, 40))}** isn't in that push event.")
    if len(found) > 1:
        tags = ", ".join(f"`{e.tag}`" for e in found)
        raise ResolveError(f"Several players in the event have that name ({tags}). Give the tag instead.")
    return found[0]


def _gone(entrant: Entrant) -> ResolveError:
    return ResolveError(f"**{md_name(entrant.name)}** isn't in that push event any more.")


# ------------------------------------------------------------------ commands


class PushEvents(BaseCog):
    pushevent = app_commands.Group(
        name="pushevent", description="Prizes for the clan's best season finishes", guild_only=True
    )

    async def cog_load(self) -> None:
        self.push_loop.start()

    async def cog_unload(self) -> None:
        self.push_loop.cancel()

    @keep_running
    @tasks.loop(minutes=LOOP_MINUTES)
    async def push_loop(self) -> None:
        try:
            await self.run(views._now())
        except Exception:
            log.exception("Push event loop failed")

    @push_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def run(self, now: datetime) -> None:
        """Bring every open event's posts up to date and send what's due."""
        for event in await repo.list_events(self.db, open_at=now):
            try:
                await views.keep_up(self.bot, event, now)
            except Exception:
                log.exception("Push event %s failed", event.id)

    # -------------------------------------------------------------- setup

    @pushevent.command(name="create", description="Set up prizes for a season's best finishes in the clan")
    @app_commands.describe(
        leaders_channel="Channel or thread where the leaders' results go when the season ends",
        channel="Channel or thread for the public standings and winners (default: only the leaders see them)",
        clan=CLAN_OPTION,
        season=SEASON_OPTION,
        players="Who the form's list starts with (default: everyone in the clan, or what you last typed)",
        cwl_check="Check the winners for missed CWL attacks before you pay (default: yes)",
    )
    @app_commands.choices(players=STARTS)
    @app_commands.autocomplete(clan=clan_autocomplete, season=season_autocomplete)
    @manager("bot")
    async def create(
        self,
        interaction: discord.Interaction,
        leaders_channel: ChannelOrThread,
        channel: ChannelOrThread | None = None,
        clan: str | None = None,
        season: str | None = None,
        players: str | None = None,
        cwl_check: bool = True,
    ) -> None:
        channel = channel or leaders_channel
        for picked in (channel, leaders_channel):
            check_can_post(interaction, picked)
        tag, now = await resolve_clan(interaction, clan), views._now()
        window = pick_season(season, now)
        if any(
            e.clan_tag == tag and e.season == window
            for e in await repo.list_events(self.db, interaction.guild_id)
        ):
            row = await self.db.get_clan_row(tag)
            raise ResolveError(views.exists_text(row["name"] if row else tag, window))
        event = PushEvent(
            id=None,
            guild_id=interaction.guild_id,
            clan_tag=tag,
            season=window,
            days_required=views.DEFAULT_DAYS,
            clan_prizes=(),
            rank_prizes=(),
            channel_id=channel.id,
            leaders_channel_id=leaders_channel.id,
            cwl_check=cwl_check,
        )
        text = views.draft(interaction.user.id, event)
        if text is None or players not in (None, text.start):  # a new pick changes the list, nothing else
            listed = await views.starting_players(self.db, event, now, players)
            text = replace(text or views.FormText(), players=listed, start=players)
        await interaction.response.send_modal(views.PushForm(event, text))

    @pushevent.command(name="edit", description="Change a push event's prizes, days, note or channels")
    @app_commands.describe(
        channel="Move the standings to another channel or thread (default: no change)",
        leaders_channel="Send the leaders' results to another channel or thread (default: no change)",
        cwl_check="Check the winners for missed CWL attacks before you pay (default: no change)",
        event=EVENT_OPTION,
    )
    @app_commands.autocomplete(event=event_autocomplete)
    @manager("bot")
    async def edit(
        self,
        interaction: discord.Interaction,
        channel: ChannelOrThread | None = None,
        leaders_channel: ChannelOrThread | None = None,
        cwl_check: bool | None = None,
        event: str | None = None,
    ) -> None:
        old = await pick_event(interaction, event)
        for picked in (channel, leaders_channel):
            if picked is not None:
                check_can_post(interaction, picked)
        leaders_id = leaders_channel.id if leaders_channel else old.leaders_channel_id
        # Standings that aren't public stay with the leaders.
        standings_id = old.channel_id if old.public else leaders_id
        new = replace(
            old,
            channel_id=channel.id if channel else standings_id,
            leaders_channel_id=leaders_id,
            cwl_check=old.cwl_check if cwl_check is None else cwl_check,
        )
        new = replace(new, **views.without_winners(old, new))  # for the preview
        await interaction.response.send_modal(views.PushForm(new, views.FormText.of(old)))

    @pushevent.command(name="delete", description="Delete a push event and its standings post")
    @app_commands.describe(event=EVENT_OPTION)
    @app_commands.autocomplete(event=event_autocomplete)
    @manager("bot")
    async def delete(self, interaction: discord.Interaction, event: str | None = None) -> None:
        found = await pick_event(interaction, event)
        label = escape_markdown((await _event_labels(self.db, [found]))[found.id])

        async def go(confirmed: discord.Interaction) -> discord.Embed:
            await require(confirmed)
            left = await views.delete_event(self.bot, found)
            return ok_embed("\n".join(filter(None, [f"Deleted the push event **{label}**.", left])))

        text = (
            f"Delete the push event **{label}**? Its players, decisions and standings post go with it. "
            "The winners and the leaders' results that were already posted stay."
        )
        await _ask(interaction, text, "Delete event", go)

    # -------------------------------------------------------------- players

    @pushevent.command(name="add", description="Add players to a push event")
    @app_commands.describe(
        players="Tags, or names of clan members, separated by commas",
        event=EVENT_OPTION,
    )
    @app_commands.autocomplete(event=event_autocomplete)
    @manager("bot")
    async def add(self, interaction: discord.Interaction, players: str, event: str | None = None) -> None:
        found = await pick_event(interaction, event)
        await interaction.response.defer(ephemeral=True, thinking=True)
        # Beside a tag, a comma is always between two players. Otherwise it can be part of a name.
        players = player_links_to_tags(players)
        lines = players.replace(",", "\n") if "#" in players else players
        typed = read_players(lines, await views.clan_members(self.db, found.clan_tag))
        already = {e.tag for e in await repo.entrants(self.db, found.id)}
        if (total := len(already.union(tag for tag, _ in typed.players))) > views.MAX_PLAYERS:
            raise ResolveError(
                f"Nobody was added: an event can have at most {views.MAX_PLAYERS} players. This one has "
                f"{len(already)}, and that would make {total}."
            )
        listed, unknown = await views.name_players(self.bot, typed.players)
        problems = [*map(escape_markdown, typed.problems), *unknown]
        if not (listed or problems):
            problems = ["Give tags, or names of clan members, separated by commas."]
        if problems:
            raise ResolveError("Nobody was added.\n" + clip_lines(problems, 3500))
        new = [(tag, name) for tag, name in listed if tag not in already]
        now = views._now()
        news = await views.untold(self.bot, found, now)
        try:
            await repo.add_players(self.db, found.id, new, interaction.user.id, now)
        except repo.EventGone:
            raise ResolveError(views.GONE) from None
        r = await views.keep_up(self.bot, found, now, leader=not news)
        if r is None:
            raise ResolveError(views.GONE)
        lines = [f"Added {names_text([name for _, name in new], 900)}."] if new else []
        if there := [name for tag, name in listed if tag in already]:
            lines.append(f"Already in the event: {names_text(there, 900)}.")
        text = "\n".join(lines) + (views.changed_text(r) if new else "")
        await interaction.followup.send(embed=views.done(found, text), ephemeral=True)

    @pushevent.command(name="remove", description="Take a player out of a push event")
    @app_commands.describe(
        player="The player to take out",
        event=EVENT_OPTION,
    )
    @app_commands.autocomplete(player=entrant_autocomplete, event=event_autocomplete)
    @manager("bot")
    async def remove(self, interaction: discord.Interaction, player: str, event: str | None = None) -> None:
        found = await pick_event(interaction, event)
        entrant = await pick_entrant(self.db, found, player)
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = views._now()
        news = await views.untold(self.bot, found, now)
        if not await repo.remove_player(self.db, found.id, entrant.tag):
            raise _gone(entrant)
        r = await views.keep_up(self.bot, found, now, leader=not news)
        if r is None:
            raise ResolveError(views.GONE)
        text = f"Took **{md_name(entrant.name)}** out of the push event." + views.changed_text(r)
        await interaction.followup.send(embed=views.done(found, text), ephemeral=True)

    # -------------------------------------------------------------- results

    @pushevent.command(
        name="results", description="Who won what, who didn't qualify and why (only you see it)"
    )
    @app_commands.describe(event=EVENT_OPTION)
    @app_commands.autocomplete(event=event_autocomplete)
    @manager("bot")
    async def results(self, interaction: discord.Interaction, event: str | None = None) -> None:
        found = await pick_event(interaction, event)
        await interaction.response.defer(ephemeral=True)
        now = views._now()
        await views.send_results(interaction, await views.read(self.bot, found, now), now)

    @pushevent.command(name="decide", description="Count or skip a player, whatever the rules say")
    @app_commands.describe(
        player="The player to decide on",
        decision="Count them, skip them, or go back to the rules",
        reason="Why (optional; only the leaders see it)",
        event=EVENT_OPTION,
    )
    @app_commands.choices(decision=DECISIONS)
    @app_commands.autocomplete(player=entrant_autocomplete, event=event_autocomplete)
    @manager("bot")
    async def decide(
        self,
        interaction: discord.Interaction,
        player: str,
        decision: str,
        reason: app_commands.Range[str, 1, 200] | None = None,
        event: str | None = None,
    ) -> None:
        found, now = await pick_event(interaction, event), views._now()
        entrant = await pick_entrant(self.db, found, player)
        if decision == COUNT and now < found.season.end:
            raise ResolveError(
                "You can count someone once the season is over: until then they could still leave the clan."
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        made = None if decision == RULES else decision
        news = await views.untold(self.bot, found, now)
        if not await repo.decide(self.db, found.id, entrant.tag, made, reason, interaction.user.id, now):
            raise _gone(entrant)
        r = await views.keep_up(self.bot, found, now, leader=not news)
        if r is None:
            raise ResolveError(views.GONE)
        text = views.decision_text(entrant, made, r)
        await interaction.followup.send(embed=views.done(found, text), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(PushEvents(bot))
