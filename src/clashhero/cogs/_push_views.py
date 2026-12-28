"""Push events in Discord: the posts that keep themselves up to date, the form an event is set up
with, and the leaders' buttons.

The rules are in repos/push_rules.py, what the posts say in _push_embeds.py. An event's posts are
written under its lock (``event_lock``), so the loop, a command and a button can't cross. Whatever a
leader clicks or submits checks their role again, and finds the event through their own server.
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import coc
import discord
from discord.utils import escape_markdown

from clashhero.cogs import _push_embeds as posts
from clashhero.cogs._base import check_can_post, picked_or_here, rights_in, send_error
from clashhero.cogs._roster_views import ChannelPicker, EphemeralView, md_name, names_text
from clashhero.repos import push_events as repo
from clashhero.repos.push_rules import (
    OUT,
    SKIP,
    Entrant,
    Facts,
    Line,
    PushEvent,
    Standings,
    blocked,
    evaluate,
    finished,
    resets,
    status_of,
)
from clashhero.repos.push_text import players_text, read_days, read_players, read_prizes
from clashhero.services.collector import api_down
from clashhero.services.outbox import (
    FAILURES,
    SHORT_PATIENCE,
    Undelivered,
    not_updated,
    on_server,
    open_channel,
    send_to_channel,
)
from clashhero.utils.checks import require
from clashhero.utils.fmt import guild_color, ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import Window, season_label
from clashhero.utils.style import ICONS, MAX_MESSAGE_CHARS, SEP, embed_pages, fail_embed, ok_embed

log = logging.getLogger(__name__)

MAX_PLAYERS = 75
PRIZES_MAX, NOTE_MAX, PLAYERS_MAX = 600, 500, 4000  # characters
DEFAULT_DAYS = 14
RETRY_AFTER = timedelta(hours=1)  # after a post that was refused
NO_PINGS = discord.AllowedMentions.none()
DRAFTS = 100  # filled-in forms kept in memory
EVERYONE, LEGEND_ONE = "everyone", "legend"  # whom the list of a new event can start with
GONE = "That push event no longer exists."
CHANGED = "The results have changed since you opened them."
CHECK_AGAIN = f"{CHANGED} Check them, then press the button again."
SHARED = (
    "Posted the full results in this channel.\nThat message stays as it is: if something changes, delete it "
    "and run `/pushevent results` again to post a new one."
)
UNCONFIRMED = "The standings still say that the winners aren't confirmed: **Post winners** changes that."


def _now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------ state


class _State:
    def __init__(self) -> None:
        self.locks: dict[int, asyncio.Lock] = {}
        self.shown: dict[tuple[int, str], tuple[int, str]] = {}  # (event, post) -> message, content
        self.retry: dict[tuple[int, str], datetime] = {}  # when a refused post may go out again
        self.drafts: dict[tuple[int, int, str, str], FormText] = {}


# Per event loop (tests run several).
_STATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _State] = weakref.WeakKeyDictionary()


def _state() -> _State:
    return _STATES.setdefault(asyncio.get_running_loop(), _State())


def event_lock(event_id: int) -> asyncio.Lock:
    """Held while an event's posts are written."""
    return _state().locks.setdefault(event_id, asyncio.Lock())


# ------------------------------------------------------------------ reading an event


@dataclass(frozen=True)
class Reading:
    """An event with everything its posts need."""

    event: PushEvent
    facts: Facts
    standings: Standings
    clan: posts.Clan
    color: discord.Color


async def read(bot, event: PushEvent, now: datetime, players: Sequence[Entrant] | None = None) -> Reading:
    """``players``: of an event that isn't saved yet."""
    if players is None:
        players = await repo.entrants(bot.db, event.id)
    facts = await repo.load_facts(bot.db, event, players, now)
    standings = await _only_members(bot.get_guild(event.guild_id), evaluate(event, facts))
    row = await bot.db.get_clan_row(event.clan_tag)
    clan = posts.Clan(event.clan_tag, row["name"] if row else None, row["badge_url"] if row else None)
    color = await guild_color(bot, event.guild_id)
    return Reading(event, facts, standings, clan, color)


async def _only_members(guild: discord.Guild | None, standings: Standings) -> Standings:
    """The standings with only those Discord users who are in the server. It's about the winners: nobody
    else's user is shown, and Discord isn't asked about them every few minutes."""
    here = await on_server(guild, [x.entrant.linked_to for x in standings.winners if x.entrant.linked_to])

    def shown(x: Line) -> Line:
        if x.entrant.linked_to is None or x.entrant.linked_to in here:
            return x
        return replace(x, entrant=replace(x.entrant, linked_to=None, linked_outside=x.wins))

    return replace(standings, lines=tuple(map(shown, standings.lines)))


async def clan_members(db, clan_tag: str) -> dict[str, str]:
    """Tag → name of everyone on the clan's last member list, in the game's order."""
    snap = await db.load_snapshot(f"clan:{clan_tag}")
    return {tag: m["name"] for tag, m in snap["members"].items()} if snap else {}


async def starting_players(db, event: PushEvent, now: datetime, start: str | None = None) -> str:
    """What the form's list of players starts with: no more than an event can have, members first.
    ``start``: what the leader picked. A pick that finds nobody gets an answer; without one the form opens
    empty, and tags can still be pasted."""
    legend_one = start == LEGEND_ONE
    found = await repo.starting_list(db, event.clan_tag, event.season, now, legend_one=legend_one)
    if start and not found:
        row = await db.get_clan_row(event.clan_tag)
        clan = f"**{md_name(row['name'] if row else event.clan_tag)}**"
        if not await clan_members(db, event.clan_tag):
            raise ResolveError(f"I haven't read the members of {clan} yet. Try again in a few minutes.")
        if legend_one:
            when = " when that season ended" if now >= event.season.end else ""
            raise ResolveError(
                f"I found no Legend I players in {clan}{when}. Pick **Everyone in the clan** in `players` "
                "instead."
            )
    return players_text(dict(list(found.items())[:MAX_PLAYERS]))


async def cwl_flags(db, r: Reading, now: datetime) -> list[posts.CwlMonth]:
    """The winners' CWL, month by month: only once it's over, or everyone who hasn't attacked yet would
    look fine."""
    if not r.event.cwl_check:
        return []
    tags = [x.entrant.tag for x in r.standings.winners]
    others = await repo.other_accounts(db, tags)
    every = list({*tags, *(o.tag for accounts in others.values() for o in accounts)})
    over = [m for m in repo.cwl_months(r.event.season) if now >= repo.cwl_over(m)]
    clan = r.event.clan_tag
    return [
        (m, await repo.cwl_records(db, every, [m]), others, await repo.cwl_wars_seen(db, clan, every, m))
        for m in over
    ]


# ------------------------------------------------------------------ posts


def _content(embeds: Sequence[discord.Embed]) -> str:
    return json.dumps([e.to_dict() for e in embeds], sort_keys=True)


async def _send(
    bot, key: tuple[int, str], channel_id: int, embeds: list[discord.Embed], *, once: str | None = None
) -> discord.Message | None:
    """Post ``embeds``, remembering what the message shows; None when it couldn't be sent."""
    what = f"{key[1]} post of push event {key[0]}"
    message = await send_to_channel(
        bot, channel_id, embeds=embeds, what=what, once=once, patience=SHORT_PATIENCE
    )
    if message is not None:
        _state().shown[key] = (message.id, _content(embeds))
    return message


async def _send_or_wait(
    bot, key: tuple[int, str], channel_id: int, embeds: list[discord.Embed], now: datetime, news: str = ""
) -> discord.Message | None:
    """``_send`` for what's due by itself: once refused, the next try is an hour later; what Discord
    couldn't take is tried again on the next round. ``news``: tells two posts of one kind apart."""
    retry = _state().retry
    if now < retry.get(key, now):
        return None
    try:
        message = await _send(bot, key, channel_id, embeds, once=f"push {key} {news}")
    except Undelivered:
        return None
    if message is None:
        retry[key] = now + RETRY_AFTER
    else:
        retry.pop(key, None)
    return message


async def _edit(
    bot,
    key: tuple[int, str],
    channel_id: int,
    message_id: int,
    embeds: list[discord.Embed],
    *,
    lost: tuple[type[discord.HTTPException], ...] = (discord.NotFound,),
    unreachable: bool | None = None,
) -> bool | None:
    """Make a posted message show ``embeds`` (nothing to do when it already does). False: it was
    deleted, or whatever else ``lost`` names. None: it couldn't be edited now. ``unreachable``: what it
    is when the bot can't get into its channel or thread, which may be deleted, hidden or locked."""
    shown, content = _state().shown, _content(embeds)
    if shown.get(key) == (message_id, content):
        return True
    shown.pop(key, None)  # it shows something else until the edit below went through
    try:
        try:
            channel = await open_channel(bot, channel_id)
        except (discord.NotFound, discord.Forbidden):
            return unreachable
        await channel.get_partial_message(message_id).edit(embeds=embeds)
    except lost:
        return False
    except FAILURES as e:
        not_updated(channel_id, f"{key[1]} post of push event {key[0]}", e)
        return None
    shown[key] = (message_id, content)
    return True


async def _show(
    bot,
    key: tuple[int, str],
    at: tuple[int | None, int | None],
    channel_id: int | None,
    embeds: list[discord.Embed],
) -> tuple[int | None, int | None]:
    """For a leader who asked for it: make the post ``at`` (channel, message) show ``embeds``, or send
    it to ``channel_id`` when there's none (any more), or when its own channel doesn't let the bot edit
    it and that's another one. Returns where it is; without a message, that channel refused it. Without
    a channel either, it had to be sent and ``channel_id`` is None."""
    _state().shown.pop(key, None)  # look at the post itself: it may have been deleted since
    old_channel, message_id = at
    if message_id is not None:
        locked = (discord.Forbidden,) if old_channel != channel_id else ()
        lost = (discord.NotFound, *locked)
        edited = await _edit(bot, key, old_channel, message_id, embeds, lost=lost, unreachable=False)
        if edited is not False:
            return old_channel, message_id if edited else None
    if channel_id is None:
        return None, None
    message = await _send(bot, key, channel_id, embeds)
    return channel_id, message.id if message else None


async def _delete(bot, *old: tuple[int | None, int | None]) -> str:
    """Delete old posts, each given as its channel and message. What to tell the leader about those that
    are still there, or ""."""
    left: Counter[int] = Counter()
    for channel_id, message_id in old:
        if channel_id is None or message_id is None:
            continue
        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
            await channel.get_partial_message(message_id).delete()  # works in an archived thread as well
        except discord.NotFound:
            pass  # someone else deleted it, or the whole channel
        except FAILURES as e:
            log.info("Couldn't delete an old push event post: %s", e)
            left[channel_id] += 1
    lines = []
    for channel_id, n in left.items():
        what, it = ("the old post", "it") if n == 1 else (f"{n} old posts", "them")
        lines.append(f"I couldn't delete {what} in <#{channel_id}>: please delete {it} yourself.")
    return "\n".join(lines)


def _standings(r: Reading, now: datetime, **kw) -> discord.Embed:
    return posts.standings_embed(r.event, r.facts, r.standings, r.clan, color=r.color, now=now, **kw)


async def show_standings(bot, r: Reading, now: datetime) -> None:
    event = r.event
    if event.message_id is None:
        return
    key = (event.id, "standings")
    if await _edit(bot, key, event.channel_id, event.message_id, [_standings(r, now)]) is False:
        await repo.set_state(bot.db, event.id, message_id=None)


async def show_results(bot, r: Reading, now: datetime) -> None:
    """The leaders' post: sent once the final ranking is in, then kept up to date. When the winners
    change by themselves, because the game corrected its ranking, it's sent again: nobody would notice
    an edit, and someone may already have been paid."""
    event, key = r.event, (r.event.id, "results")
    if not finished(event, r.facts, now):
        return

    def post(event: PushEvent) -> list[discord.Embed]:
        return [posts.leaders_embed(event, r.facts, r.standings, r.clan, color=r.color, now=now)]

    winners = posts.winners_json(r.standings)
    first = event.results_shown is None
    if first or posts.winners_changes(event.results_shown, r.standings):
        state = {"results_shown": winners}
        if not first:
            # Always the first ones: the posts in between are gone, and what they said changed with them.
            before = event.results_before or event.results_shown
            state |= {"results_changed_at": now, "results_before": before}
        embeds, news = post(replace(event, **state)), f"{event.results_shown} {winners}"
        message = await _send_or_wait(bot, key, event.leaders_channel_id, embeds, now, news)
        if message is not None:
            await repo.set_state(bot.db, event.id, leaders_message_id=message.id, **state)
            await _delete(bot, (event.leaders_channel_id, event.leaders_message_id))
            return
    if event.leaders_message_id is not None:
        edited = await _edit(bot, key, event.leaders_channel_id, event.leaders_message_id, post(event))
        if edited is False:
            await repo.set_state(bot.db, event.id, leaders_message_id=None)


async def check_cwl(bot, r: Reading, now: datetime) -> None:
    """The leaders' CWL check, sent once after the last CWL that matters."""
    event = r.event
    if not event.cwl_check or event.cwl_sent or now < repo.cwl_check_at(event.season):
        return
    if not finished(event, r.facts, now) or not r.standings.winners:
        return
    # It's sent only once: what ended while the bot or the API was down must be read first.
    collector = getattr(bot, "collector", None)
    if collector and collector.last_success.get("wars", event.season.end) < repo.cwl_check_at(event.season):
        return
    embed = posts.cwl_embed(event, r.standings, r.clan, await cwl_flags(bot.db, r, now), color=r.color)
    if await _send_or_wait(bot, (event.id, "cwl"), event.leaders_channel_id, [embed], now) is not None:
        await repo.set_state(bot.db, event.id, cwl_sent=True)


async def untold(bot, event: PushEvent, now: datetime) -> bool:
    """Whether the game has changed who wins what and the leaders haven't been told yet. To ask before
    making a leader's own change: after it, nobody could tell the two apart."""
    async with event_lock(event.id):  # the loop may be telling them right now
        fresh = await repo.get_event(bot.db, event.guild_id, event.id)
        if fresh is None or fresh.results_shown is None:
            return False
        return bool(posts.winners_changes(fresh.results_shown, (await read(bot, fresh, now)).standings))


async def keep_up(bot, event: PushEvent, now: datetime, *, leader: bool = False) -> Reading | None:
    """Bring an event's standings and its leaders' post up to date, and send what's due. The winners'
    post isn't touched: it changes only when a leader presses its button. ``leader``: only a leader's
    own change can have changed the winners (nothing was ``untold`` before it). Returns how the event
    stands now, or None when it's gone."""
    async with event_lock(event.id):
        fresh = await repo.get_event(bot.db, event.guild_id, event.id)
        if fresh is None:
            return None
        r = await read(bot, fresh, now)
        if leader and fresh.results_shown is not None:
            # They know what they changed: their post is edited, not sent again.
            winners = posts.winners_json(r.standings)
            await repo.set_state(bot.db, event.id, results_shown=winners)
            r = replace(r, event=replace(fresh, results_shown=winners))
        for step in (show_standings, show_results, check_cwl):
            try:
                await step(bot, r, now)
            except Exception:
                log.exception("Push event %s: %s failed", event.id, step.__name__)
        fresh = await repo.get_event(bot.db, event.guild_id, event.id)
        return replace(r, event=fresh) if fresh else None


async def _post_winners(
    bot, r: Reading, now: datetime, picked: int | None = None
) -> tuple[int | None, int | None, str]:
    """Post the winners, or bring the post that's already there up to date. ``picked``: the channel a
    leader wants them in, for an event without a public one. Returns where, as ``_show`` (no channel:
    ask a leader), and what to tell the leader about an old post that's still there."""
    event, winners = r.event, posts.winners_json(r.standings)
    if event.posted and posts.winners_key(event.posted) != posts.winners_key(winners):
        event = replace(event, winners_changed_at=now)
    embeds = posts.winners_embeds(event, r.standings, r.clan, color=r.color)
    old = (event.winners_channel_id, event.winners_message_id)
    to = picked or (event.channel_id if event.public else None)
    # In the leaders' channel they aren't public yet: they stay there only if that's what a leader wants.
    at = (None, None) if posts.not_public(event) and to != old[0] else old
    channel_id, message_id = await _show(bot, (event.id, "winners"), at, to, embeds)
    if message_id is None:
        return channel_id, None, ""
    await repo.set_state(
        bot.db,
        event.id,
        winners_channel_id=channel_id,
        winners_message_id=message_id,
        posted=winners,
        cwl_noted=posts.cwl_noted(event, r.standings),
        winners_changed_at=event.winners_changed_at,
    )
    return channel_id, message_id, "" if channel_id == old[0] else await _delete(bot, old)


async def delete_event(bot, event: PushEvent) -> str:
    """Delete an event and its standings post. The winners stay: they're the public record. Returns
    what to tell the leader about a post that couldn't be deleted, or ""."""
    async with event_lock(event.id):
        fresh = await repo.get_event(bot.db, event.guild_id, event.id)
        if fresh is None:
            return ""
        await repo.delete_event(bot.db, event.id)
        return await _delete(bot, (fresh.channel_id, fresh.message_id))


# ------------------------------------------------------------------ the form


@dataclass(frozen=True)
class FormText:
    """What a leader typed into the form."""

    clan_prizes: str = ""
    rank_prizes: str = ""
    players: str = ""
    days: str = str(DEFAULT_DAYS)
    note: str = ""
    start: str | None = None  # what the leader picked for the list of players to start with

    @classmethod
    def of(cls, event: PushEvent) -> FormText:
        return cls(event.clan_text, event.rank_text, "", str(event.days_required), event.note or "")


@dataclass(frozen=True)
class Setup:
    """A filled-in form as understood: the event it makes, and what to fix or look at first."""

    event: PushEvent
    text: FormText
    players: tuple[tuple[str, str], ...]  # (tag, name)
    problems: tuple[str, ...]
    warnings: tuple[str, ...]


def _draft_key(user_id: int, event: PushEvent) -> tuple[int, int, str, str]:
    return (event.guild_id, user_id, event.clan_tag, event.season.id)


def draft(user_id: int, event: PushEvent) -> FormText | None:
    """What this leader last typed for this clan and season, if they haven't posted it."""
    return _state().drafts.get(_draft_key(user_id, event))


def _keep_draft(user_id: int, event: PushEvent, text: FormText) -> None:
    """For a new event only: an edit starts from what's saved."""
    if event.id is not None:
        return
    drafts, key = _state().drafts, _draft_key(user_id, event)
    drafts.pop(key, None)
    drafts[key] = text
    while len(drafts) > DRAFTS:
        del drafts[next(iter(drafts))]


async def name_players(
    bot, players: Sequence[tuple[str, str | None]]
) -> tuple[list[tuple[str, str]], list[str]]:
    """(tag, name) of each player, and a problem for each one that can't be found."""
    unnamed = [tag for tag, name in players if not name]
    marks = ", ".join("?" * len(unnamed))
    rows = await bot.db.fetchall(
        f"SELECT player_tag, name FROM players WHERE player_tag IN ({marks})", tuple(unnamed)
    )
    names: dict[str, str] = {tag: name for tag, name in players if name}
    names.update((r["player_tag"], r["name"]) for r in rows)

    async def look_up(tag: str) -> str | None:
        try:
            names[tag] = (await bot.coc.get_player(tag)).name
        except coc.NotFound:
            return f"`{tag}` isn't a player in Clash of Clans."
        except Exception as e:
            if not api_down(e):
                raise
            return f"`{tag}` couldn't be checked: Clash of Clans isn't answering. Please try again."
        return None

    problems = await asyncio.gather(*(look_up(tag) for tag, _ in players if tag not in names))
    return [(tag, names[tag]) for tag, _ in players if tag in names], [p for p in problems if p]


async def read_form(bot, guild, event: PushEvent, text: FormText, now: datetime) -> tuple[Setup, Reading]:
    """What a filled-in form comes to. Nothing is stored."""
    clan_prizes = read_prizes(text.clan_prizes, ranks=False)
    rank_prizes = read_prizes(text.rank_prizes, ranks=True)
    problems = [escape_markdown(p) for p in (*clan_prizes.problems, *rank_prizes.problems)]
    if not problems and not (clan_prizes.brackets or rank_prizes.brackets):
        problems.append("Give at least one prize, by clan place or by global rank.")
    days = read_days(text.days)
    if days is None:
        problems.append(f"The days in the clan have to be a number from 0 to {len(resets(event.season))}.")
    event = replace(
        event,
        clan_prizes=tuple(clan_prizes.brackets),
        rank_prizes=tuple(rank_prizes.brackets),
        clan_text=text.clan_prizes.strip(),
        rank_text=text.rank_prizes.strip(),
        days_required=DEFAULT_DAYS if days is None else days,
        note=text.note.strip() or None,
    )
    listed: list[tuple[str, str]] = []
    repeated: list[str] = []
    entrants = None
    if event.id is None:
        event = replace(event, history_from=await repo.history_start(bot.db, event.clan_tag))
        typed = read_players(text.players, await clan_members(bot.db, event.clan_tag))
        problems += map(escape_markdown, typed.problems)
        if len(typed.players) > MAX_PLAYERS:
            problems.append(f"That's {len(typed.players)} players: an event can have at most {MAX_PLAYERS}.")
        elif typed.players:
            listed, unknown = await name_players(bot, typed.players)
            problems += unknown
        elif not typed.problems:
            problems.append("List at least one player.")
        repeated = [name for tag, name in listed if tag in typed.repeated]
        entrants = [Entrant(tag, name) for tag, name in listed]
    r = await read(bot, event, now, entrants)
    warnings = _warnings(r, repeated, now, new=event.id is None)
    if await _open_to_all(bot, guild, event.leaders_channel_id):
        warnings.append(f"Everyone can read <#{event.leaders_channel_id}>, where the leaders' results go.")
    return Setup(event, text, tuple(listed), tuple(problems), tuple(warnings)), r


async def _open_to_all(bot, guild: discord.Guild, channel_id: int) -> bool:
    """Whether everyone in the server can read a channel or thread. A private thread is only for those who
    were added to it, wherever it is."""
    there = (await rights_in(bot, [channel_id])).get(channel_id)
    if there is None:
        return False
    channel, _ = there
    private = isinstance(channel, discord.Thread) and channel.is_private()
    return not private and channel.permissions_for(guild.default_role).view_channel


def _warnings(r: Reading, repeated: Sequence[str], now: datetime, *, new: bool) -> list[str]:
    """What's worth a second look, though it can be right."""
    event, facts = r.event, r.facts
    out = posts.upside_down_lines(event)
    if new and facts.entrants:
        # Someone who was never read (None) may well be in it.
        elsewhere = all(e.legend_one is False and e.rank is None for e in facts.entrants)
        if elsewhere and now < event.season.end:
            out.append("None of these players is in Legend I, so nobody has a place or a prize yet.")
        if repeated:
            out.append(f"Listed twice, counted once: {names_text(repeated, 200)}.")
        over = facts.known_until >= event.season.end  # then it's who was there at its end that counts
        if away := [e.name for e in facts.entrants if not e.in_clan]:
            still = " They still count if they were there when the season ended." if over else ""
            out.append(f"Not in the clan now: {names_text(away, 200)}.{still}")
        if missing := posts.missing_names(event, facts):
            who = "Ranked, and in the clan when the season ended" if over else "In the clan and in Legend I"
            out.append(f"{who}, but not on the list: {names_text(missing, 200, bold=False)}.")
    every = resets(event.season)
    known = sum(reset >= facts.known_from for reset in every)  # the last ones, if any
    if known < len(every) and (event.days_required or not known):
        some = known >= max(event.days_required, 1)
        out.append(
            f"The bot has read this clan since {ts(facts.known_from, 'f')}. It can't tell who was in the "
            f"clan at {len(every) - known} of the season's {len(every)} daily resets, so the leaders "
            + ("may have to decide on some players." if some else "will have to decide on every player.")
        )
    return out


class PushForm(discord.ui.Modal):
    """The prizes, players, days and note of an event. Submitting it never saves anything: it leads
    to a private preview. An event that's already set up keeps its players (``/pushevent add``).
    ``preview``: the one it was opened from, which the next one replaces."""

    def __init__(self, event: PushEvent, text: FormText, preview: PreviewView | None = None) -> None:
        title = "Push event" if event.id is None else "Edit push event"
        super().__init__(title=f"{title}{SEP}{season_label(event.season)}", timeout=3600)
        self.event, self.preview, self.start = event, preview, text.start
        long = discord.TextStyle.paragraph
        self.clan_prizes = discord.ui.TextInput(
            style=long,
            required=False,
            max_length=PRIZES_MAX,
            default=text.clan_prizes,
            placeholder="1st $50\n2nd $40\n3rd: Gold Pass\n4th-10th $10",
        )
        self.rank_prizes = discord.ui.TextInput(
            style=long,
            required=False,
            max_length=PRIZES_MAX,
            default=text.rank_prizes,
            placeholder="Top 100 $25\nTop 250 $20",
        )
        self.players = None
        if event.id is None:
            self.players = discord.ui.TextInput(
                style=long,
                max_length=PLAYERS_MAX,
                default=text.players,
                placeholder="#2PP0JCCL\n#8QQ2LYGR",
            )
        self.days = discord.ui.TextInput(max_length=2, default=text.days)
        self.note = discord.ui.TextInput(style=long, required=False, max_length=NOTE_MAX, default=text.note)
        for label, description, item in (
            ("Prizes by place in the clan", "One per line", self.clan_prizes),
            ("Prizes by global rank", "One per line. They add up with the ones above.", self.rank_prizes),
            ("Players", "One tag per line is enough. The names only show whose tag it is.", self.players),
            ("Days in the clan", "Daily resets (05:00 UTC) a player must be there for", self.days),
            ("Note", "Shown with the rules (optional). A preview comes next.", self.note),
        ):
            if item is not None:
                self.add_item(discord.ui.Label(text=label, description=description, component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        text = FormText(
            self.clan_prizes.value,
            self.rank_prizes.value,
            self.players.value if self.players else "",
            self.days.value,
            self.note.value,
            self.start,
        )
        _keep_draft(interaction.user.id, self.event, text)
        if self.preview is not None:  # opened from that one, which this updates
            # Its Edit button keeps this too, should the new preview fail.
            self.preview.setup = replace(self.preview.setup, text=text)
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        await show_preview(interaction, self.event, text)
        if self.preview is not None:
            self.preview.stop()  # or its timeout would grey out the new one's buttons

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await send_error(interaction, error)


async def show_preview(interaction: discord.Interaction, event: PushEvent, text: FormText) -> None:
    """The post as it would look, and what to fix or check before it goes out."""
    bot, now = interaction.client, _now()
    setup, r = await read_form(bot, interaction.guild, event, text, now)
    checks = posts.checks_embed(
        r.event,
        r.facts,
        r.standings,
        old=None if event.id is None else await repo.get_event(bot.db, event.guild_id, event.id),
        problems=setup.problems,
        warnings=setup.warnings,
        color=r.color,
        now=now,
    )
    view = PreviewView(setup)
    post = _standings(r, now, room=MAX_MESSAGE_CHARS - len(checks))
    await interaction.edit_original_response(embeds=[post, checks], view=view)
    view.origin = interaction


class PreviewView(EphemeralView):
    """**Post it** (or **Save**), **Edit** and **Cancel** under a preview."""

    def __init__(self, setup: Setup) -> None:
        super().__init__(timeout=840)
        self.setup, self.saving = setup, False
        self.save.label = "Post it" if setup.event.id is None else "Save"
        self.save.disabled = bool(setup.problems)

    @discord.ui.button(label="Post it", style=discord.ButtonStyle.success)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await interaction.response.defer()
        if self.saving:  # pressed twice
            return
        self.saving = True
        write = _save_new if self.setup.event.id is None else _save_changes
        try:
            text = await write(interaction.client, self.setup, interaction.user.id, _now())
        except ResolveError as e:
            await interaction.followup.send(embed=fail_embed(str(e)), ephemeral=True)
            return
        finally:
            self.saving = False
        self.stop()
        _state().drafts.pop(_draft_key(interaction.user.id, self.setup.event), None)
        await interaction.edit_original_response(embeds=[ok_embed(text)], view=None)

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await interaction.response.send_modal(PushForm(self.setup.event, self.setup.text, self))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        text = (
            "Cancelled. Nothing was posted." if self.setup.event.id is None else "Cancelled. Nothing changed."
        )
        await interaction.response.edit_message(embeds=[fail_embed(text)], view=None)


def done(event: PushEvent, text: str) -> discord.Embed:
    """The reply to a change. It names the season: last season's event stays open beside this one's."""
    return ok_embed(text).set_footer(text=f"Push event{SEP}{season_label(event.season)}")


def _results_stuck(event: PushEvent) -> list[str]:
    """For a leader whose change the leaders' post, the list they pay from, doesn't show."""
    if event.leaders_message_id is None or (event.id, "results") in _state().shown:
        return []
    where = f"<#{event.leaders_channel_id}>"
    return [f"I couldn't update the leaders' results in {where}: check my permissions there."]


def changed_text(r: Reading, *, seen: bool = True) -> str:
    """What the public posts make of a change to the players or a decision. ``seen``: whether the
    standings show it at all."""
    event, lines = r.event, []
    if seen and event.message_id is not None:
        standings = f"standings in <#{event.channel_id}>"
        if (event.id, "standings") in _state().shown:
            lines.append(f"The {standings} show it now.")
        else:
            lines.append(f"I couldn't update the {standings}: check my permissions there.")
    lines += _results_stuck(event)
    now = posts.winners_json(r.standings)
    if event.posted is not None and posts.winners_key(event.posted) != posts.winners_key(now):
        lines.append(
            "The winners' post still has the old list: press **Update winners** in `/pushevent results`."
        )
    return "".join(f"\n{x}" for x in lines)


def _saved(r: Reading, now: datetime, old: PushEvent | None = None) -> str:
    """What saving an event did. ``old``: as it was before an edit."""
    event, leaders = r.event, f"<#{r.event.leaders_channel_id}>"
    if old is None:
        updates = " They update after each daily reset." if now < event.season.end else ""
        lines = [f"Posted the standings in <#{event.channel_id}>.{updates}"]
    else:
        lines = [f"Saved. The standings in <#{event.channel_id}> are up to date."]
    if event.results_shown is not None:
        if old is None or old.results_shown is None or old.leaders_channel_id != event.leaders_channel_id:
            lines.append(f"The leaders' results are in {leaders}.")
        lines += _results_stuck(event)
    elif finished(event, r.facts, now):
        lines.append(
            f"I couldn't post the leaders' results in {leaders}: check my permissions there, or pick "
            "another channel with `/pushevent edit`."
        )
    elif old is None:
        where = f"to {leaders}" if event.public else "there too"
        when = "once the game has published the season's final ranking"
        lines.append(f"The leaders' results go {where} {when}.")
    if event.posted is not None:
        lines.append(
            "The winners' post stays as it is until you press **Update winners** in `/pushevent results`."
        )
    elif old is not None and old.posted is not None:
        lines.append("The winners aren't posted any more: `/pushevent results` posts them again.")
    return "\n".join(lines)


def without_winners(old: PushEvent, new: PushEvent) -> dict[str, None]:
    """What an edit forgets about the winners' post when it takes that post down."""
    return dict.fromkeys(repo.WINNERS) if posts.takes_winners_down(old, new) else {}


def _cant_post(channel_id: int, command: str) -> ResolveError:
    return ResolveError(
        f"I couldn't post in <#{channel_id}>, so nothing was saved. Check that I have View Channel, Send "
        "Messages and Embed Links there (in a thread also Send Messages in Threads, and Manage Threads if "
        f"it's locked), then try again. To pick another channel, run `/pushevent {command}` again."
    )


def exists_text(clan: str, season: Window) -> str:
    return (
        f"There's already a push event for **{md_name(clan)}**, {season_label(season)}. Change it with "
        "`/pushevent edit`, or delete it first with `/pushevent delete`."
    )


async def _save_new(bot, setup: Setup, by: int, now: datetime) -> str:
    """Save an event and post its standings; returns the reply. An event whose post can't be sent isn't
    kept. ``ResolveError``: what went wrong."""
    try:
        event_id = await repo.create_event(bot.db, setup.event, setup.players, by, now)
    except repo.DuplicateEvent:
        row = await bot.db.get_clan_row(setup.event.clan_tag)
        name = row["name"] if row else setup.event.clan_tag
        raise ResolveError(exists_text(name, setup.event.season)) from None
    message = None
    async with event_lock(event_id):
        try:
            r = await read(bot, replace(setup.event, id=event_id), now)
            message = await _send(bot, (event_id, "standings"), r.event.channel_id, [_standings(r, now)])
        finally:
            if message is None:
                await repo.delete_event(bot.db, event_id)
        if message is None:
            raise _cant_post(setup.event.channel_id, "create")
        await repo.set_state(bot.db, event_id, message_id=message.id)
    r = await keep_up(bot, r.event, now, leader=True)  # with the results, if the season is already over
    if r is None:
        raise ResolveError(GONE)
    return _saved(r, now)


async def _save_changes(bot, setup: Setup, by: int, now: datetime) -> str:
    """Save an event's new settings and move its posts when their channel changed; returns the reply. A
    standings post that was deleted comes back. ``ResolveError``: what went wrong."""
    fields = {name: getattr(setup.event, name) for name in repo.SETUP}
    gone = []  # posts that are somewhere else now
    news = await untold(bot, setup.event, now)
    async with event_lock(setup.event.id):
        old = await repo.get_event(bot.db, setup.event.guild_id, setup.event.id)
        if old is None:
            raise ResolveError(GONE)
        if old.updated_at != setup.event.updated_at:
            raise ResolveError(
                "Someone changed this event since you opened the form, so nothing was saved. Run "
                "`/pushevent edit` again."
            )
        new = replace(old, **fields)
        no_winners = without_winners(old, new)
        new = replace(new, **no_winners)
        r = await read(bot, new, now)
        moved = new.channel_id != old.channel_id
        at = (None, None) if moved else (old.channel_id, old.message_id)
        key = (new.id, "standings")
        channel_id, message_id = await _show(bot, key, at, new.channel_id, [_standings(r, now)])
        if message_id is None:
            raise _cant_post(channel_id, "edit")
        await repo.update_event(bot.db, new.id, by, now, **fields)
        await repo.set_state(bot.db, new.id, message_id=message_id)
        if moved:
            gone.append((old.channel_id, old.message_id))
        if new.leaders_channel_id != old.leaders_channel_id:
            again = {"results_shown": None, "results_changed_at": None, "leaders_message_id": None}
            if news:
                again["results_before"] = old.results_before or old.results_shown
            await repo.set_state(bot.db, new.id, **again, **no_winners)
            gone.append((old.leaders_channel_id, old.leaders_message_id))
        if no_winners:
            gone.append((old.winners_channel_id, old.winners_message_id))
        left = await _delete(bot, *gone)
        for post in ("results", "cwl"):  # they may have failed for what was just fixed: try them now
            _state().retry.pop((new.id, post), None)
    r = await keep_up(bot, new, now, leader=not news)
    if r is None:
        raise ResolveError(GONE)
    return "\n".join(filter(None, [_saved(r, now, old), left]))


# ------------------------------------------------------------------ results


async def _results(bot, r: Reading, now: datetime, notice: str | None = None) -> list[list[discord.Embed]]:
    """The leaders' results: the embeds of each message they take."""
    cwl = await cwl_flags(bot.db, r, now)
    embeds = posts.results_embeds(r.event, r.facts, r.standings, r.clan, color=r.color, now=now, cwl=cwl)
    if notice:
        embeds.insert(0, discord.Embed(description=f"{ICONS['warning']} {notice}", color=r.color))
    return embed_pages(embeds)


async def send_results(
    interaction: discord.Interaction, r: Reading, now: datetime, *, notice: str | None = None
) -> None:
    """The leaders' private results, with the button that posts the winners under the last message."""
    view = ResultsView(r, now)
    *above, last = await _results(interaction.client, r, now, notice)
    for page in above:
        view.above.append(await interaction.followup.send(embeds=page, ephemeral=True, wait=True))
    sent = await interaction.followup.send(embeds=last, view=view, ephemeral=True, wait=True)
    await view.remember(interaction, sent)


def _full_results(r: Reading) -> discord.Embed:
    return posts.shared_results_embed(r.event, r.facts, r.standings, r.clan, color=r.color)


class ResultsView(EphemeralView):
    """**Post winners**: the list goes public exactly as the leader saw it, or not at all. **Post full
    results here**: everyone's place, for everyone in the channel the command was run in. **Copy as
    text**: the winners for a post of the leader's own."""

    def __init__(self, r: Reading, now: datetime) -> None:
        super().__init__(timeout=840)
        self.event = r.event
        self.above: list[discord.Message] = []  # the results' other messages, from the top down
        self.shared = False  # the full results were posted for everyone
        self._show(r, now)

    def _show(self, r: Reading, now: datetime) -> None:
        """Make the buttons fit the results they're under: green only when it changes something."""
        self.seen = posts.winners_json(r.standings)
        self.post.label = "Update winners" if r.event.posted else "Post winners"
        self.post.disabled = self.copy.disabled = blocked(r.event, r.facts, now) is not None
        self.share.disabled = self.post.disabled or self.shared
        self.public = None if self.post.disabled else _content([_full_results(r)])
        due = r.event.posted is None or posts.winners_due(r.event, r.standings)
        green = due and not self.post.disabled
        self.post.style = discord.ButtonStyle.success if green else discord.ButtonStyle.secondary

    async def _read(self, interaction: discord.Interaction, now: datetime) -> tuple[Reading, bool]:
        """How the event stands now, and whether its winners are still those the leader saw."""
        event = await repo.get_event(interaction.client.db, interaction.guild_id, self.event.id)
        if event is None:
            raise ResolveError(GONE)
        r = await read(interaction.client, event, now)
        same = posts.winners_key(posts.winners_json(r.standings)) == posts.winners_key(self.seen)
        return r, same and blocked(event, r.facts, now) is None

    async def _redraw(self, interaction: discord.Interaction, r: Reading, now: datetime) -> None:
        """Show how things are after a press: on every message of the results, or on new ones."""
        *above, last = await _results(interaction.client, r, now)
        if not await self._edit_above(above):
            await send_results(interaction, r, now)
            return
        self._show(r, now)
        await interaction.edit_original_response(embeds=last, view=self)

    async def _edit_above(self, pages: list[list[discord.Embed]]) -> bool:
        """Put ``pages`` on the messages above the button's. False when they can't show them."""
        spare = len(self.above) - len(pages)
        if spare < 0:
            return False  # a new message would go below the button
        extra, self.above = self.above[:spare], self.above[spare:]
        try:
            for message in extra:
                await message.delete()
            for message, page in zip(self.above, pages, strict=True):
                await message.edit(embeds=page)
        except discord.HTTPException:  # Discord takes changes of a private message for 15 minutes only
            return False
        return True

    @discord.ui.button(label="Post winners", style=discord.ButtonStyle.success)
    async def post(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await interaction.response.defer()
        try:
            text = await self.publish(interaction)
        except ResolveError as e:
            await interaction.followup.send(embed=fail_embed(str(e)), ephemeral=True)
            return
        if text is not None:
            await interaction.followup.send(embed=done(self.event, text), ephemeral=True)

    async def publish(self, interaction: discord.Interaction, picked: int | None = None) -> str | None:
        """Post or update the winners for a press of the button (``interaction``). ``picked``: the
        channel a leader was asked for. Returns the answer; None when the leader got something else to
        look at first: the results as they are now, or the question where to post them."""
        bot, now = interaction.client, _now()
        async with event_lock(self.event.id):
            r, same = await self._read(interaction, now)
            event, due = r.event, []
            if same:
                due = posts.winners_due(event, r.standings) if event.posted else []
                channel_id, message_id, left = await _post_winners(bot, r, now, picked)
        if not same and picked is not None:
            raise ResolveError(f"{CHANGED} Nothing was posted: run `/pushevent results` again.")
        if not same:
            await send_results(interaction, r, now, notice=CHECK_AGAIN)
            return None
        if channel_id is None:
            picker = WinnersPicker(self, interaction, r.color)
            sent = await interaction.followup.send(
                embed=picker.embed(), view=picker, ephemeral=True, wait=True
            )
            await picker.remember(interaction, sent)
            return None
        if message_id is None:
            text = f"I couldn't post in <#{channel_id}>. Check my permissions there, then try again"
            if picked is not None:
                text += ", or pick another channel"
            elif event.posted is None:
                text += ", or pick another channel with `/pushevent edit`"
            raise ResolveError(f"{text}.")
        after = await keep_up(bot, event, now)  # the standings link to the winners
        if after is not None:
            try:
                await self._redraw(interaction, after, now)
            except discord.HTTPException as e:  # closed while the leader was asked for a channel
                log.info("Couldn't show the results of push event %s again: %s", event.id, e)
        if event.posted is None:
            text = f"Posted the winners in <#{channel_id}>."
        elif posts.not_public(event) and channel_id != event.winners_channel_id:
            text = f"Moved the winners to <#{channel_id}>."
        elif due:
            text = f"Updated the winners in <#{channel_id}>."
        elif message_id != event.winners_message_id:  # it had been deleted
            text = f"Posted the winners in <#{channel_id}> again."
        else:
            text = f"The winners' post in <#{channel_id}> is up to date."
        return "\n".join(filter(None, [text, left, posts.pay_note(event, r.standings, now)]))

    @discord.ui.button(label="Post full results here", style=discord.ButtonStyle.secondary)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await interaction.response.defer()
        try:
            text = await self._share(interaction, _now())
        except ResolveError as e:
            await interaction.followup.send(embed=fail_embed(str(e)), ephemeral=True)
            return
        if self.shared:
            try:
                await interaction.edit_original_response(view=self)
            except discord.HTTPException as e:  # closed meanwhile
                log.info("Couldn't change the button of push event %s's results: %s", self.event.id, e)
        if text is not None:
            await interaction.followup.send(embed=done(self.event, text), ephemeral=True)

    async def _share(self, interaction: discord.Interaction, now: datetime) -> str | None:
        """Post the full results for everyone; returns the answer. None when there's nothing to say: they
        were posted already, or the leader got the results as they are now to look at first."""
        async with event_lock(self.event.id):
            if self.shared:  # pressed twice
                return None
            r, same = await self._read(interaction, now)
            if same and _content([_full_results(r)]) == self.public:
                await self._post_here(interaction, r)
                unconfirmed = r.event.posted is None and r.event.message_id is not None
                return f"{SHARED}\n{UNCONFIRMED}" if unconfirmed else SHARED
        await send_results(interaction, r, now, notice=CHECK_AGAIN)
        return None

    async def _post_here(self, interaction: discord.Interaction, r: Reading) -> None:
        """Send them as a message of the bot's own: an answer to this private one would show everyone else
        a reply to something they can't see."""
        await picked_or_here(interaction, None)
        check_can_post(interaction, None)
        message = await send_to_channel(
            interaction.client,
            interaction.channel_id,
            embeds=[_full_results(r)],
            what=f"full results of push event {r.event.id}",
            patience=SHORT_PATIENCE,
            # Discord can take a message and still answer with an error: then a second try finds it there.
            known_as=f"full results {interaction.message.id}",
        )
        if message is None:
            raise ResolveError(
                "I couldn't post here. Check my permissions in this channel, then try again in a moment."
            )
        self.shared = self.share.disabled = True

    @discord.ui.button(label="Copy as text", style=discord.ButtonStyle.secondary)
    async def copy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await interaction.response.defer()
        now = _now()
        try:
            r, same = await self._read(interaction, now)
        except ResolveError as e:
            await interaction.followup.send(embed=fail_embed(str(e)), ephemeral=True)
            return
        if not same:
            await send_results(interaction, r, now, notice=CHECK_AGAIN)
            return
        *above, last = posts.winners_text(r.event, r.standings, r.clan)
        for page in above:
            await interaction.followup.send(page, ephemeral=True, allowed_mentions=NO_PINGS)
        it = "each text" if above else "the text"
        how = f"📋 For your own post, right-click {it} above (or hold it on a phone) and pick **Copy Text**."
        hint = discord.Embed(description=how, color=r.color)
        await interaction.followup.send(last, embed=hint, ephemeral=True, allowed_mentions=NO_PINGS)


class WinnersPicker(ChannelPicker):
    """Where to post the winners of an event without a public channel. ``pressed``: the press of the
    button under ``results`` that asked."""

    def __init__(self, results: ResultsView, pressed: discord.Interaction, color: discord.Color) -> None:
        super().__init__("the winners", color=color)
        self.results, self.pressed = results, pressed

    async def post(self, interaction: discord.Interaction, channel) -> str:
        check_can_post(interaction, channel)
        await interaction.response.defer()
        return await self.results.publish(self.pressed, channel.id) or ""


def decision_text(entrant: Entrant, decision: str | None, r: Reading) -> str:
    """What a leader's decision did. ``entrant``: as they were before it. Someone without a rank has no
    place to gain or lose, and neither does someone who was out already."""
    name = f"**{md_name(entrant.name)}**"
    unranked = any(e.tag == entrant.tag for e in r.standings.unranked)
    line = next((x for x in r.standings.lines if x.entrant.tag == entrant.tag), None)
    before = line and replace(line.entrant, decision=entrant.decision)
    no_place = unranked or (before and status_of(r.event, r.facts, before)[0] == OUT)
    missing = "isn't in the game's final ranking" if r.facts.official else "has no rank yet"
    if decision is None:
        text = f"The rules decide about {name} again."
    elif decision == SKIP:
        text = f"{name} is {'skipped' if no_place else posts.skipped(r.event)}."
    elif unranked:
        text = f"{name} counts, but {missing}, so there's no place or prize to give."
    else:
        text = f"{name} counts, whatever the rules say."
    return text + changed_text(r, seen=not unranked)
