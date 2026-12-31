"""What the bot tells a clan's leaders by itself: who joined and is below the rules to join, who reached a
limit, and the report of each season once it's over.

Every look reads the clan anew, and what Discord didn't take doesn't count as told. So whatever a restart, an
outage or a closed channel kept from the leaders is still due after it: a new member for a day, a limit as
long as the season runs, a report for two weeks. Nothing is posted while leaders are still changing the setup:
copied rules, for one, come with their channel at once."""

from __future__ import annotations

import asyncio
import logging
import math
import weakref
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import discord

from clashhero.cogs._base import readable
from clashhero.cogs._requirement_embeds import (
    arrivals_embeds,
    clan_of,
    limits_embeds,
    report_embeds,
    still_on,
)
from clashhero.cogs.flags import ALERT_LOG
from clashhero.db import Database
from clashhero.repos import flags, rosters
from clashhero.repos import requirements as repo
from clashhero.repos.autoboards import from_iso
from clashhero.repos.push_events import cwl_over
from clashhero.repos.requirement_facts import Member, arrivals
from clashhero.repos.requirement_report import SECRET, Person, public, read
from clashhero.repos.requirement_rules import Finding, Rules, State, below_joining, for_everybody, seasonal
from clashhero.repos.requirements import Setup
from clashhero.services.outbox import Undelivered, send_to_channel
from clashhero.utils.fmt import data_fresh
from clashhero.utils.seasons import cwl_season_id, game_season, next_cwl, previous_game_season
from clashhero.utils.style import embed_pages

log = logging.getLogger(__name__)

NEXT_ROUND, AN_HOUR = timedelta(), timedelta(hours=1)  # until a clan is looked at again
SETTLED = timedelta(minutes=10)  # since the last change of the setup: leaders fill in form after form
STAYED = timedelta(minutes=30)  # since they joined: whoever is gone again in a moment needs no post
JUST_JOINED = timedelta(days=1)
ALL_READ = timedelta(hours=2)  # the longest to wait for their profile and past leagues after they joined
LOOK_UP_AT_ONCE = 25  # players per round
REPORT_FROM = timedelta(hours=2, minutes=30)  # after a season's end: the hours before are busy ones
REPORT_UNTIL = timedelta(days=14)  # after it: later than that, nobody needs it any more

# Who is named and for what, each with the notes it's ticked off by: it's news as long as the first isn't.
News = tuple[Member, Mapping[Finding, Sequence[str]]]
Draw = Callable[[Sequence[Person]], list[discord.Embed]]

# When a clan is looked at next, by the post, the clan and the season: with a new one the reports of all clans
# are due at once. Per event loop (tests run several).
_NEXT: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, datetime]] = (
    weakref.WeakKeyDictionary()
)


async def run(bot: Any, now: datetime) -> None:
    """One round, every minute. Trouble with one clan's post doesn't keep the others from theirs."""
    if not data_fresh(bot, "clans", "players", "wars", "raids"):
        return
    await _look_up_leagues(bot, now)
    upcoming, season = _NEXT.setdefault(asyncio.get_running_loop(), {}), previous_game_season(now)
    for post, look in (("joins", _joins), ("limits", _limits), ("report", _report)):
        due = repo.due_reports(bot.db, season.id) if post == "report" else repo.wanting(bot.db, post)
        for n, setup in enumerate(await due):
            key = (post, setup.guild_id, setup.clan_tag, season.id)
            # Reading a whole clan takes a moment, so they come one after the other.
            first = now if post == "joins" else now + timedelta(minutes=n % 60)
            if now < upcoming.setdefault(key, first) or now - setup.updated_at < SETTLED:
                continue
            guild = bot.get_guild(setup.guild_id)
            if guild is None or guild.unavailable:
                continue
            upcoming[key] = now + AN_HOUR  # also when it fails
            try:
                upcoming[key] = now + await look(bot, setup, now)
            except Undelivered:
                upcoming[key] = now
            except Exception:
                log.exception("The %s post for %s (server %s) failed", post, setup.clan_tag, setup.guild_id)


async def _look_up_leagues(bot: Any, now: datetime) -> None:
    """The best league of four weeks counts, and the bot only knows those of players it followed."""
    if bot.clash_ready and not bot.collector.in_maintenance:
        try:
            tags = await repo.asked_about_leagues(bot.db)
            await bot.ranked_lookup.fill_leagues(tags, now, limit=LOOK_UP_AT_ONCE)
        except Exception:
            log.exception("Looking up the past leagues of clans' members failed")


# ------------------------------------------------------------------ who joined, who reached a limit


async def _joins(bot: Any, setup: Setup, now: datetime) -> timedelta:
    """Who joined and is below the rules to join, banned, or at the limit of strikes, once per stay: many
    members leave and come back several times a day."""
    db, rules = bot.db, setup.rules
    came = await arrivals(db, bot.coc, setup.guild_id, setup.clan_tag, now - JUST_JOINED, now - STAYED, now)
    skips = await repo.skips(db, setup.guild_id, setup.clan_tag, now) if came else {}
    found = []
    for m in came:
        skip = skips.get(m.tag)
        excused = skip.what if skip and skip.covers(m.joined) else ""
        if m.elder or excused == "all":
            continue
        stay, news = m.joined.isoformat() if m.joined else game_season(m.last_join).id, {}
        if m.banned:
            news[Finding("ban", State.BROKEN)] = [f"ban {stay}"]
        if m.strikes >= rules.get("strikes", math.inf):
            strikes = Finding("strikes", State.BROKEN, m.strikes, rules["strikes"])
            news[strikes] = [f"strikes {stay}", _limit_note(strikes, now)]
        if m.new and not excused:
            old = "heroes" in rules and (m.read_at is None or m.read_at <= m.last_join)  # an earlier visit's
            account = replace(m, heroes=None) if old else m
            if now - m.last_join >= ALL_READ:
                account = replace(account, league_unsure=False)  # by what's known, then
            lacks = below_joining(rules, account)
            waiting = (old or any(x.why == "weeks" for x in lacks)) and now - m.last_join < ALL_READ
            named = [] if waiting else [x for x in lacks if x.state is State.BROKEN]
            news |= {x: [f"join {stay}"] for x in named}
        found.append((m, news))
    if not (found := await _untold(db, setup, sorted(found, key=lambda one: not one[0].banned))):
        return NEXT_ROUND
    going = await _on_roster(db, setup, now)
    draw = partial(arrivals_embeds, await clan_of(db, setup.clan_tag), rostered=going)
    heard: set[tuple[str, str]] = set()
    if await db.server_log_channel(setup.guild_id, ALERT_LOG) == setup.channel_id:
        heard = {(m.tag, rule) for m, _ in found for rule in await _alerted(db, setup, m, now)}
    return NEXT_ROUND if await _tell(bot, "joins", setup, found, draw, now, heard=heard) else AN_HOUR


async def _alerted(db: Database, setup: Setup, m: Member, now: datetime) -> set[str]:
    """What the alert about a flagged player told as they joined: their ban and strikes, but none of later,
    nor that they're too many by a limit of later."""
    since = {"ban": [], "strikes": [setup.updated_at]}
    for r in await flags.active_flags(db, setup.guild_id, m.tag, now):
        since["ban" if r["flag_type"] == "ban" else "strikes"].append(from_iso(r["created_at"]))
    return {rule for rule, times in since.items() if all(at <= m.last_join for at in times)}


async def _on_roster(db: Database, setup: Setup, now: datetime) -> set[str]:
    """Who takes part in a CWL of the clan that isn't over. A roster doesn't say which one it's for: that's
    the first that wasn't over at its start or deadline or, without either, when somebody last signed up."""
    going: set[str] = set()
    for roster in await rosters.list_rosters(db, setup.guild_id, setup.clan_tag, "cwl"):
        signups = await rosters.list_members(db, roster["id"])
        last = max((s["signed_up_at"] for s in signups), default=None)
        at = rosters.as_dt(roster["start_time"] or roster["end_time"] or last)
        if at and _cwl_at(at) >= _cwl_at(now):
            going |= {s["player_tag"] for s in signups if rosters.participates(s)}
    return going


def _cwl_at(at: datetime) -> str:
    """The CWL that's on, or else the next one."""
    month = cwl_season_id(at)
    return month if at < cwl_over(month) else cwl_season_id(next_cwl(at))


async def _limits(bot: Any, setup: Setup, now: datetime) -> timedelta:
    """Who reached a limit in this season, once for each."""
    report, found = await read(bot.db, bot.coc, setup, game_season(now), now), []
    for p in report.limits:
        m = p.member
        # The post about who joined comes first with their strikes.
        just_now = m.last_join and now - m.last_join <= STAYED and "joins" in setup.posts
        elsewhere = {"strikes", "ban"} if just_now else {"ban"}
        found.append((m, {x: [_limit_note(x, now)] for x in p.findings if x.rule not in elsewhere}))
    if found := await _untold(bot.db, setup, found):
        draw = partial(limits_embeds, await clan_of(bot.db, setup.clan_tag))
        await _tell(bot, "limits", setup, found, draw, now)
    return AN_HOUR


def _limit_note(x: Finding, now: datetime) -> str:
    return f"{x.rule} {x.need} {game_season(now).id}"


async def _untold(db: Database, setup: Setup, found: Sequence[News]) -> list[News]:
    """Only what the leaders don't know yet."""
    every = [(m.tag, notes[0]) for m, news in found for notes in news.values()]
    fresh = set(await repo.untold(db, setup.guild_id, setup.clan_tag, every)) if every else ()
    left = [(m, {x: notes for x, notes in news.items() if (m.tag, notes[0]) in fresh}) for m, news in found]
    return [(m, news) for m, news in left if news]


async def _tell(
    bot: Any,
    post: str,
    setup: Setup,
    found: Sequence[News],
    draw: Draw,
    now: datetime,
    *,
    heard: Collection[tuple[str, str]] = (),
) -> bool:
    """Post who was found, and tick it off. ``heard``: the strikes and bans (tag, rule) that the leaders know
    of already. They're ticked off, too, and so are those that can't be told there. False: the channel
    refused it."""
    where = (setup.guild_id, setup.clan_tag)
    hidden = SECRET if await _for_everybody(bot, setup) else ()
    ticks = {m.tag: [(m.tag, note) for notes in news.values() for note in notes] for m, news in found}
    people = [
        Person(m, tuple(x for x in news if x.rule not in hidden and (m.tag, x.rule) not in heard))
        for m, news in found
    ]
    named = [p for p in people if p.findings]
    for some, embeds in _messages(named, draw) if named else ():
        told = [tick for p in some for tick in ticks.pop(p.member.tag)]
        name = f"{post} {where} {sorted(told)}"
        if await _send(bot, setup, embeds, once=name) is None:
            return False
        await repo.told(bot.db, *where, told, now)
    await repo.told(bot.db, *where, [tick for left in ticks.values() for tick in left], now)
    return True


def _messages(people: Sequence[Person], draw: Draw) -> list[tuple[Sequence[Person], list[discord.Embed]]]:
    """Who is in which message. It's one, unless Discord wouldn't take them all in it."""
    embeds, half = draw(people), len(people) // 2
    if not half or len(embed_pages(embeds)) == 1:
        return [(people, embeds)]
    return [*_messages(people[:half], draw), *_messages(people[half:], draw)]


# ------------------------------------------------------------------ the season's report


def reports_a_season(rules: Rules) -> bool:
    """Whether any of the rules says something about a season that's over. Those to join alone don't."""
    return bool(seasonal(rules) or for_everybody(rules))


async def _report(bot: Any, setup: Setup, now: datetime) -> timedelta:
    """The last season's, as soon as nothing goes on any more that the clan's rules are about."""
    db, season = bot.db, previous_game_season(now)
    if now < season.end + REPORT_FROM:
        return AN_HOUR
    if now >= season.end + REPORT_UNTIL or not reports_a_season(setup.rules):
        await repo.claim_report(db, setup, season.id)  # there won't be one
        return AN_HOUR
    report = await read(db, bot.coc, setup, season, now)
    if still_on(report):
        return AN_HOUR
    shown = public(report) if await _for_everybody(bot, setup) else report
    first, *others = embed_pages(report_embeds(shown, await clan_of(db, setup.clan_tag)))
    if not await repo.claim_report(db, setup, season.id) or shown.hushed:  # what there is isn't for everybody
        return AN_HOUR
    name, message = f"report {setup.guild_id} {setup.clan_tag} {season.id}", None
    try:
        message = await _send(bot, setup, first, once=name)
    finally:
        if message is None:  # refused, or Discord or the bot went down
            await repo.release_report(db, setup, season.id)
    if message is not None:
        for page in others:
            await _send(bot, setup, page)
    return AN_HOUR


# ------------------------------------------------------------------ sending


async def _for_everybody(bot: Any, setup: Setup) -> bool:
    """Whether everybody can read the clan's channel. To ask right before something is posted there: it
    raises ``Undelivered`` as long as Discord doesn't say, and when leaders have changed anything since the
    clan was read, so that it's read again with that."""
    guild = bot.get_guild(setup.guild_id)
    found = await readable(bot, [setup.channel_id], guild.default_role)
    if setup.channel_id not in found or await repo.get(bot.db, setup.guild_id, setup.clan_tag) != setup:
        raise Undelivered([setup.channel_id])
    return found[setup.channel_id]


async def _send(
    bot: Any, setup: Setup, embeds: list[discord.Embed], once: str | None = None
) -> discord.Message | None:
    what = f"requirements post about {setup.clan_tag} (server {setup.guild_id})"
    pings = discord.AllowedMentions.none()
    return await send_to_channel(
        bot, setup.channel_id, embeds=embeds, allowed_mentions=pings, what=what, once=once
    )
