"""``/requirements check``: which of the server's clans an account may join.

Everybody reads which clans it fits, and what it lacks for the others. Only leaders also read whether it's
banned here, its strikes, when it was in one of the clans before, and how a member stands with the rules of
their clan. Nothing about the accounts is saved."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import quote

import coc
import discord

from clashhero.cogs._base import error_message, post_here
from clashhero.cogs._log_embeds import _icon_stat, player_ref
from clashhero.cogs._requirement_embeds import name_of
from clashhero.cogs._requirement_text import (
    NAMES,
    PAST_WEEKS,
    cant_tell,
    counted,
    league_text,
    more_about,
    reason,
    standing,
)
from clashhero.cogs._roster_views import EphemeralView, names_text, player_options
from clashhero.cogs._war_embeds import bold_count, escape
from clashhero.cogs.flags import FLAG_ICONS, REASON_SHOWN
from clashhero.db import Database
from clashhero.db.database import Row
from clashhero.repos import requirements as repo
from clashhero.repos.autoboards import from_iso
from clashhero.repos.flags import active_flags
from clashhero.repos.push_events import cwl_months
from clashhero.repos.push_text import CLAN_PLACES
from clashhero.repos.ranked_weeks import last_four
from clashhero.repos.requirement_facts import (
    MEMBER_BREAK,
    Member,
    accounts,
    load,
    stays,
    together,
)
from clashhero.repos.requirement_rules import JOINING, Finding, Rules, State, below_joining, judge
from clashhero.repos.stats import SHORT_BREAK, membership_history, stay_since
from clashhero.repos.war_facts import Missed, WarFacts, war_facts
from clashhero.services.emojis import EMOJIS
from clashhero.services.ranked_lookup import TROUBLE, leagues_by_week
from clashhero.services.snapshots import PlayerSnap
from clashhero.utils import checks
from clashhero.utils.fmt import and_list, clip, name_and_tag, plain_text, player_link, ts, typed_text
from clashhero.utils.ranked import tier_number
from clashhero.utils.resolve import ResolveError, mentioned_user, no_accounts, resolve_player
from clashhero.utils.seasons import game_season, previous_game_season, season_label
from clashhero.utils.style import GOLD, ICONS, SEP, chip, embed_pages, list_embeds, ok_embed
from clashhero.utils.tags import is_valid_tag, linked_tag, normalize_tag

log = logging.getLogger(__name__)

MOST = 25  # accounts at once: a menu holds no more
FRESH = timedelta(minutes=10)  # a stored profile that's younger is as good as asking the game
AT_ONCE, ANSWER_SECONDS, TOTAL_SECONDS, MAX_FAILURES = 6, 5, 15, 6  # questions to the game
JUST_NOW = timedelta(minutes=1)
NAMED = 6  # clans that one of several accounts fits: more are only counted

NO_RULES = "No clan here has rules to join yet. Leaders can set them with `/requirements setup`."
ASK_A_LEADER = "Ask a leader about this account before you invite them."
SHARE = "Post for everyone here"
CHECK_AGAIN = (
    "Nothing was posted: this has changed since you opened it. Check it, then press the button below."
)
MARKS = {State.MET: "done", State.BROKEN: "not_done", State.OPEN: "time", State.UNKNOWN: "warning"}  # icons
MISSED = {"war_missed": "missed", "cwl_missed": "cwl_missed"}  # rule -> where WarFacts has the attacks
EXCUSED = {"all": "left out of its rules", "join": "fine with the leaders"}  # Skip.what
NEW_ONLY = "only asked of new members"


def _now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------ what was typed

_LINK = re.compile(r"https?://[^\s<>()|,;]+", re.IGNORECASE)
_MENTION = re.compile(r"<@!?\d{1,21}>")
_WORD = re.compile(r"[#＃]?\w+")
# What may be a tag without its "#": it has a digit, or is as long as tags are. "Lucy" and "2nd" are names.
_BARE = re.compile(r"(?=\D*\d)\w{5,}|[PYLQGRJCUV]{7,}", re.IGNORECASE)


@dataclass(frozen=True)
class Typed:
    """What somebody asks about, and what else they typed."""

    tags: list[str]
    clans: list[str]  # the tags in links to clans
    unread: list[str]  # what looks like a tag, but can't be one, and links to something else
    words: list[str]  # the rest


def read_accounts(text: str) -> Typed:
    """The tags and profile links in a text, whatever stands around them. Without "#", a word is a tag only
    beside another one. No tags: the text may be one player's name."""
    clans: list[str] = []
    unread: list[str] = []

    def follow(link: re.Match[str]) -> str:
        kind, tag = linked_tag(link[0].rstrip(".!?")) or ("", link[0])
        if kind == "player":
            return f" {tag} "
        (clans if kind else unread).append(tag)
        return " "

    words = [w.replace("＃", "#") for w in _WORD.findall(_LINK.sub(follow, text))]
    maybe = [w for w in words if w[0] == "#" or _BARE.fullmatch(w)]
    tags = [w for w in maybe if is_valid_tag(w)]
    if len(tags) < 2 and not any(w[0] == "#" for w in tags):
        return Typed([], clans, unread, [])
    unread += [w for w in maybe if w not in tags]
    rest = [w for w in words if w not in maybe]
    return Typed(list(dict.fromkeys(map(normalize_tag, tags))), clans, unread, rest)


async def _read(interaction: discord.Interaction, text: str) -> tuple[Typed, list[str]]:
    """What was typed, with the linked accounts of whoever is mentioned in it, and who has none."""
    without = []
    for mention in dict.fromkeys(_MENTION.findall(text)):
        user_id = mentioned_user(mention)
        tags = await interaction.client.db.get_linked_tags(user_id)
        if not tags:
            yours, theirs = "Give a player tag or use `/link create`.", "Give a player tag instead."
            without.append(no_accounts(interaction, user_id, yours, theirs))
        text = text.replace(mention, f" {' '.join(tags)} ")
    typed = read_accounts(text)
    if not (typed.tags or typed.clans or typed.unread or without):
        typed.tags.append(await resolve_player(interaction, text))
    return typed, without


# ------------------------------------------------------------------ what the game says


class Asking:
    """Questions to the game for one answer: some at a time, for 15 seconds in all, and none after it has
    failed too often."""

    def __init__(self) -> None:
        self.until = asyncio.get_running_loop().time() + TOTAL_SECONDS
        self.failed: list[Exception] = []

    async def about(self, tags: Iterable[str], question: Callable[[str], Awaitable[Any]]) -> dict[str, Any]:
        """tag -> what the game says, None where it has nothing. Tags without an answer aren't in it."""
        answers: dict[str, Any] = {}
        waiting = iter(tags)

        async def work() -> None:
            for tag in waiting:
                if len(self.failed) >= MAX_FAILURES:
                    return
                try:
                    answers[tag] = await asyncio.wait_for(question(tag), ANSWER_SECONDS)
                except coc.NotFound:
                    answers[tag] = None
                except TROUBLE as e:
                    log.info("Checking %s: the game didn't answer: %r", tag, e)
                    self.failed.append(e)

        with suppress(TimeoutError):  # what it said by then stays
            async with asyncio.timeout_at(self.until), asyncio.TaskGroup() as group:
                for _ in range(AT_ONCE):
                    group.create_task(work())
        return answers


async def _past_league(client: Any, now: datetime, tag: str) -> str | None:
    """The best league an account was in during the last four weeks, by the game's list of its tournaments.
    The bot itself only knows those of players it follows."""
    path = f"/players/{quote(tag, safe='')}/leaguehistory"
    weeks = leagues_by_week(await client.http.request(coc.http.Route("GET", client.http.base_url, path)))
    return max((weeks[week] for week in last_four(now) if week in weeks), key=tier_number, default=None)


@dataclass(frozen=True)
class Found:
    """The accounts as the game shows them."""

    players: Mapping[str, PlayerSnap]
    read_at: Mapping[str, datetime]
    past: dict[str, str | None] = field(default_factory=dict)  # _past_league, for whom it was needed

    def only(self, tag: str) -> Found:
        return replace(self, players={tag: self.players[tag]})


async def _stored(db: Database, tags: Sequence[str], now: datetime) -> dict[str, tuple[PlayerSnap, datetime]]:
    """The profiles that the bot has read a moment ago anyway."""
    rows = await db.fetchall(
        f"SELECT data, updated_at FROM snapshot_cache WHERE key IN ({','.join('?' * len(tags))}) "
        "AND updated_at > ?",
        (*(f"player:{tag}" for tag in tags), (now - FRESH).isoformat()),
    )
    snaps = [(PlayerSnap.from_json(json.loads(r["data"])), from_iso(r["updated_at"])) for r in rows]
    return {snap.tag: (snap, at) for snap, at in snaps}


def _tags_text(tags: Iterable[str]) -> str:
    return names_text([chip(typed_text(tag)) for tag in tags], 800, bold=False)


async def _look_up(bot: Any, typed: Typed, asking: Asking, now: datetime) -> tuple[Found, list[str]]:
    """The accounts, and what to say about everything else that was typed."""
    tags, too_many = typed.tags[:MOST], typed.tags[MOST:]
    there = await _stored(bot.db, tags, now)
    answers = await asking.about([tag for tag in tags if tag not in there], bot.coc.get_player)
    there |= {tag: (PlayerSnap.from_coc(p), now) for tag, p in answers.items() if p}
    notes = []
    if silent := [tag for tag in tags if tag not in there and tag not in answers]:
        why = error_message(asking.failed[0], bot) if asking.failed else None
        notes.append(f"No answer from the game for {_tags_text(silent)}. {why or 'Try again in a minute.'}")
    nobody = [tag for tag in tags if tag not in there and tag in answers]
    notes += await _not_players(bot, asking, nobody, typed.clans)
    names = {word.casefold() for snap, _ in there.values() for word in _WORD.findall(snap.name)}
    if unread := [word for word in typed.unread if word.casefold() not in names]:
        looks = "A tag looks like `#2PP0JCCL`; you find it on the player's profile in the game."
        notes.append(f"I couldn't read {_tags_text(unread)}. {looks}")
    if any(word.casefold() not in names for word in typed.words):
        notes.append("I only read the tags and profile links, not the words beside them.")
    if too_many:
        notes.append(f"I check {MOST} accounts at once at most. Not checked: {_tags_text(too_many)}.")
    found = [tag for tag in tags if tag in there]
    return Found({tag: there[tag][0] for tag in found}, {tag: there[tag][1] for tag in found}), notes


async def _not_players(bot: Any, asking: Asking, tags: Sequence[str], clans: Sequence[str]) -> list[str]:
    """What to say about tags that no player has: they're often a clan's. ``clans`` surely are."""
    maybe = list(dict.fromkeys([*clans, *tags]))
    rows = {tag: await bot.db.get_clan_row(tag) for tag in maybe}
    names = {tag: row["name"] for tag, row in rows.items() if row}
    asked = await asking.about([tag for tag in maybe if tag not in names], bot.coc.get_clan)
    names |= {tag: clan.name for tag, clan in asked.items() if clan}
    notes = [
        f"`{tag}` is the clan **{escape(names[tag], tag)}**, not a player." for tag in maybe if tag in names
    ]
    notes += [
        f"`{tag}` is a clan's tag, not a player's." for tag in maybe if tag in clans and tag not in names
    ]
    if nobody := [tag for tag in tags if tag not in names]:
        s, them = ("s", "them") if len(nobody) > 1 else ("", "it")
        notes.append(f"No player has the tag{s} {_tags_text(nobody)}. Check {them} for typos.")
    return notes


# ------------------------------------------------------------------ what the clans say


@dataclass(frozen=True)
class Verdict:
    """How an account stands with a clan's rules to join."""

    clan_tag: str
    fits: bool | None  # None: that can't be told
    lacks: tuple[Finding, ...]  # why it doesn't fit, or why that can't be told
    inside: bool  # it's in the clan
    new_only: tuple[str, ...]  # ... and these of the rules it lacks are only for new members
    excused: str = field(compare=False)  # why it fits all the same, where it's below a rule
    name: str = field(compare=False)  # as it's shown
    free: int | None = field(compare=False)  # places


@dataclass(frozen=True)
class Checked:
    """An account, and what the server's clans say to it."""

    m: Member
    read_at: datetime
    clans: tuple[Verdict, ...]  # those with rules to join
    others: tuple[str, ...]  # the names of those whose rules are about something else
    limits: tuple[tuple[str, int], ...]  # of strikes that it has reached: a clan's name, and how many

    @property
    def held_back(self) -> bool:
        """Whether a leader should have a look before anybody invites them. Only leaders read why."""
        return self.m.banned or bool(self.limits)

    @property
    def outcome(self) -> tuple[Any, ...]:
        """What has to be the same when it's posted. A clan's free places change all the time."""
        return self.m.tag, self.m.banned, self.limits, self.clans

    @property
    def order(self) -> int:
        """Whoever fits a clan comes first."""
        fits = {v.fits for v in self.clans}
        return 3 if self.held_back else 0 if True in fits else 1 if None in fits else 2


def _clan_name(row: Row) -> str:
    return f"**{escape(row['name'], row['clan_tag'])}**"


def _asks(rules: Rules) -> bool:
    """Whether there's anything about joining in them."""
    return any(rule in rules for rule in JOINING)


async def _clans(db: Database, guild_id: int) -> list[tuple[Row, Rules]]:
    """The server's clans that have rules, in the server's order."""
    setups, rows = await repo.of_server(db, guild_id), await db.get_guild_clan_rows(guild_id)
    clans = [(row, setups[row["clan_tag"]].rules) for row in rows if row["clan_tag"] in setups]
    if not any(_asks(rules) for _, rules in clans):
        raise ResolveError(NO_RULES)
    return clans


def _too_many_strikes(rules: Rules, m: Member) -> bool:
    return m.strikes >= rules.get("strikes", math.inf)


def _verdict(row: Row, rules: Rules, m: Member, excused: str | None) -> Verdict:
    """``excused``: from all of the clan's rules, or from those to join ("all", "join")."""
    below = below_joining(rules, m)
    if _too_many_strikes(rules, m):
        below.append(Finding("strikes", State.BROKEN, m.strikes, rules["strikes"]))
    lacks = [x for x in below if not excused or (excused == "join" and x.rule == "strikes")]
    broken = [x for x in lacks if x.state is State.BROKEN]
    named, always = tuple(broken or lacks), ("strikes", *rules.get("keep", ()))
    inside, count = row["clan_tag"] == m.clan_tag, row["member_count"]
    return Verdict(
        row["clan_tag"],
        False if broken else None if lacks else True,
        named,
        inside,
        tuple(x.rule for x in named if inside and x.rule not in always),
        EXCUSED[excused] if excused and len(lacks) < len(below) else "",
        _clan_name(row),
        None if count is None else CLAN_PLACES - count,
    )


async def _fine(db: Database, clan_tag: str, m: Member, skip: repo.Skip) -> bool:
    """Whether what the leaders said about a member still counts: that they're fine without the rules to
    join. It ends when somebody leaves the clan, but less than four weeks away is only a break."""
    if m.clan_tag != clan_tag:
        return False
    moves = [e for e in reversed(await membership_history(db, m.tag)) if e["clan_tag"] == clan_tag]
    return skip.covers(from_iso(stay_since(moves, MEMBER_BREAK)))


async def _excused(
    db: Database, guild_id: int, clan_tag: str, members: Mapping[str, Member], now: datetime
) -> dict[str, str]:
    """Which of the accounts a clan's rules aren't for: "all" of them, or those to "join"."""
    return {
        tag: skip.what
        for tag, skip in (await repo.skips(db, guild_id, clan_tag, now)).items()
        if tag in members and (skip.what == "all" or await _fine(db, clan_tag, members[tag], skip))
    }


async def _judge(bot: Any, guild_id: int, found: Found, asking: Asking, now: datetime) -> list[Checked]:
    """The accounts by the rules, the flags and the exceptions of the server as they are now."""
    clans = await _clans(bot.db, guild_id)
    members = await accounts(bot.db, bot.coc, guild_id, found.players.values(), now)
    lacks = {
        tag: [x.why for _, rules in clans for x in below_joining(rules, m)] for tag, m in members.items()
    }
    unsure = [tag for tag, why in lacks.items() if "weeks" in why]
    to_ask = [tag for tag in unsure if tag not in found.past]
    found.past.update(await asking.about(to_ask, partial(_past_league, bot.coc, now)))
    excused = {
        row["clan_tag"]: await _excused(bot.db, guild_id, row["clan_tag"], members, now) for row, _ in clans
    }
    checked = []
    for tag, m in members.items():
        m.best_league = max(m.best_league, found.past.get(tag), key=lambda league: tier_number(league) or 0)
        m.league_unsure = tag in unsure and tag not in found.past
        judged = [
            _verdict(row, rules, m, excused[row["clan_tag"]].get(tag)) for row, rules in clans if _asks(rules)
        ]
        others = [_clan_name(row) for row, rules in clans if not _asks(rules)]
        limits = [
            (_clan_name(row), rules["strikes"])
            for row, rules in clans
            if excused[row["clan_tag"]].get(tag) != "all" and _too_many_strikes(rules, m)
        ]
        checked.append(Checked(m, found.read_at[tag], tuple(judged), tuple(others), tuple(limits)))
    return sorted(checked, key=lambda c: c.order)


# ------------------------------------------------------------------ the answer


def _apart(*groups: Sequence[str]) -> list[str]:
    """The lines of all groups, with an empty one between two of them."""
    lines: list[str] = []
    for group in filter(None, groups):
        lines += [*([""] if lines else []), *group]
    return lines


def _town_hall(m: Member) -> list[str]:
    return [_icon_stat(EMOJIS.town_hall(m.town_hall), m.town_hall, "Town Hall")] if m.town_hall else []


def _facts(c: Checked) -> str:
    """What the rules to join go by, as far as it's known."""
    m = c.m
    facts = _town_hall(m)
    if m.best_league:
        lower = m.league and (tier_number(m.league) or 0) < tier_number(m.best_league)
        notes = [f"now {league_text(m.league)}"] if lower else []
        notes += [PAST_WEEKS] if m.league_unsure else []
        facts.append(league_text(m.best_league) + (f" ({', '.join(notes)})" if notes else ""))
    if m.heroes is not None:
        rushed = sum(limit - level for level, limit in m.heroes.values())
        facts.append(counted("heroes", rushed) if rushed else "no rushed hero levels")
    return SEP.join(facts)


def _fitting(c: Checked, *, there: str, leader: bool, most: int | None = None) -> list[str]:
    """The clans that an account fits, each with what matters before it goes there. For a banned one, that
    doesn't say it may. ``most``: name so many clans, and count the others."""
    names = []
    for v in c.clans:
        if v.fits:
            free = "full" if v.free == 0 else bold_count(v.free, "free place") if v.free else ""
            notes = [there if v.inside else free, v.excused if leader else ""]
            names.append(f"{v.name} ({', '.join(filter(None, notes))})" if any(notes) else v.name)
    if most and len(names) > most:
        names[most - 1 :] = [f"{len(names) - most + 1} more"]
    may = "Would fit" if c.m.banned else f"{ICONS['done']} May join"
    return [f"{may}: {', '.join(names)}"] if names else []


def _place(v: Verdict, there: str) -> str:
    return f"{v.name} ({there})" if v.inside else v.name


def _why_not(v: Verdict) -> str:
    if v.fits is None:
        return f"can't tell yet: {and_list([NAMES[x.rule] for x in v.lacks])}"
    lacks = {x.rule: "too many strikes" if x.rule == "strikes" else reason(x) for x in v.lacks}
    if len(v.new_only) == len(lacks):
        return SEP.join([*lacks.values(), NEW_ONLY])
    return SEP.join(f"{why} ({NEW_ONLY})" if rule in v.new_only else why for rule, why in lacks.items())


def _clan_lines(c: Checked, *, there: str, leader: bool) -> list[str]:
    """What the clans say. Those that say the same share a line."""
    lines = _fitting(c, there=there, leader=leader)
    for fits, icon in ((False, "not_done"), (None, "warning")):
        alike = defaultdict(list)
        for v in c.clans:
            if v.fits is fits:
                alike[_why_not(v)].append(_place(v, there))
        lines += [f"{ICONS[icon]} {and_list(names)}: {why}" for why, names in alike.items()]
    if c.others:
        lines.append(f"No rules to join: {', '.join(c.others)}")
    return lines


def _distance(v: Verdict) -> tuple[int, ...]:
    """How far an account is from a clan's rules: a Town Hall takes longer than a league, and that longer
    than some hero levels."""
    lacks = {x.rule: x for x in v.lacks}

    def far(rule: str) -> int:
        if rule not in lacks:
            return 0
        value, need = lacks[rule].value, lacks[rule].need
        if rule == "league":
            value, need = tier_number(value), tier_number(need)
        return 1 + abs(need - value)

    return tuple(map(far, ("strikes", *JOINING)))


def _strikes(c: Checked) -> str:
    """As in "**3** strikes · 3 are too many in **Ravens**"."""
    alike = defaultdict(list)
    for name, limit in c.limits:
        alike[limit].append(name)
    limits = [f"{n} {'is' if n == 1 else 'are'} too many in {and_list(names)}" for n, names in alike.items()]
    return f"{FLAG_ICONS['strike']} {SEP.join([counted('strikes', c.m.strikes), *limits])}"


def _block(c: Checked, *, there: str, leader: bool) -> str:
    """One of several accounts, in a few lines."""
    lines = [SEP.join([*_town_hall(c.m), f"**{player_ref(c.m.name, c.m.tag)}** `{c.m.tag}`"])]
    if not leader and c.held_back:
        return "\n".join([*lines, ASK_A_LEADER])
    if leader:
        lines += [f"{FLAG_ICONS['ban']} **Banned here**"] if c.m.banned else []
        lines += [_strikes(c)] if c.m.strikes else []
    if fits := _fitting(c, there=there, leader=leader, most=NAMED):
        lines += fits
    elif unknown := dict.fromkeys(NAMES[x.rule] for v in c.clans if v.fits is None for x in v.lacks):
        lines.append(f"{ICONS['warning']} Can't tell yet: {and_list(list(unknown))}")
    else:
        closest = min(c.clans, key=_distance)
        which = "Fits no clan with rules to join. Closest is " if len(c.clans) > 1 else ""
        lines.append(f"{ICONS['not_done']} {which}{_place(closest, there)}: {_why_not(closest)}")
    return "\n".join(lines)


def check_embeds(
    checked: Sequence[Checked],
    now: datetime,
    *,
    known: Sequence[str] | None = None,
    yours: Collection[str] = (),
    notes: Collection[str] = (),
    post: bool = False,
) -> list[discord.Embed]:
    """The answer about one account in full, or about several in short. ``known``: what only leaders read
    about the one (None: for everybody else). ``yours``: the accounts of whoever asks. ``post``: for a
    message that stays, where "just now" would be wrong tomorrow."""
    leader, read = known is not None, min(c.read_at for c in checked)
    when = f"on {ts(read, 'f')}" if post else "just now" if now - read < JUST_NOW else ts(read)
    last = f"-# Checked with the game {when}."

    def there(c: Checked) -> str:
        return "you're in it" if c.m.tag in yours else "already in it"

    if len(checked) > 1:
        blocks = [f"{_block(c, there=there(c), leader=leader)}\n" for c in checked]
        title = f"Who may join{SEP}{len(checked)} accounts"
        return list_embeds(title, [*blocks, last], color=GOLD, notes=notes)
    [c] = checked
    lines = [ASK_A_LEADER]
    if leader or not c.held_back:
        facts = _facts(c)
        clans = _clan_lines(c, there=there(c), leader=leader)
        lines = _apart([facts] if facts else [], known or [], clans, [last])
    embeds = list_embeds(name_and_tag(c.m.name, c.m.tag), lines, color=GOLD, notes=notes)
    embeds[0].url = player_link(c.m.tag)
    return embeds


# ------------------------------------------------------------------ what only leaders read


async def _for_leaders(bot: Any, guild_id: int, c: Checked, now: datetime) -> list[str]:
    """What the server knows about an account, and how it stands with the rules of the clan it's in."""
    names = {row["clan_tag"]: _clan_name(row) for row in await bot.db.get_guild_clan_rows(guild_id)}
    flags = await active_flags(bot.db, guild_id, c.m.tag, now)
    lines = [_ban(flag) for flag in flags if flag["flag_type"] == "ban"]
    if c.m.strikes:
        lines.append(_strikes(c))
    lines += await _earlier(bot.db, c.m, names, now)
    return _apart(lines, await _standing(bot, guild_id, c, names, now))


def _ban(flag: Row) -> str:
    until = f" until {ts(flag['expires_at'], 'd')}" if flag["expires_at"] else ""
    why = f": {plain_text(clip(flag['reason'], REASON_SHOWN))}" if flag["reason"] else ""
    return f"{FLAG_ICONS['ban']} **Banned here**{until}{why}"


def _wars_text(missed: Iterable[Missed], where: str = "") -> list[str]:
    """As in "2 against Owls (12/29/2026)", for each war with missed attacks."""
    return [
        f"{x.attacks} against {escape(x.opponent, 'another clan')} "
        f"({ts(x.at, 'd')}{where}{', had left' if x.left else ''})"
        for x in missed
    ]


def _small(items: Sequence[str]) -> list[str]:
    return [f"-# {names_text(items, 900, bold=False)}"] if items else []


async def _earlier(db: Database, m: Member, names: Mapping[str, str], now: datetime) -> list[str]:
    """Which of the server's other clans an account was in before, for a day or longer, and the attacks it
    missed there this season and in the last one."""
    row = await db.fetchone("SELECT clan_tag, updated_at FROM players WHERE player_tag = ?", (m.tag,))
    # (clan, end of a stay) -> when the bot last saw them there. Until now: it hasn't seen them leave.
    seen = {(row["clan_tag"], now): from_iso(row["updated_at"])} if row else {}
    moves = defaultdict(list)
    for e in reversed(await membership_history(db, m.tag)):
        if e["clan_tag"] in names and e["clan_tag"] != m.clan_tag:
            at, before = from_iso(e["occurred_at"]), from_iso(e["last_read"])
            moves[e["clan_tag"]].append((at, e["kind"] == "join"))
            # A leave is noticed at the clan's next read: after a minute, or months if it was off the server.
            seen[e["clan_tag"], at] = before if before and at - before >= SHORT_BREAK else at
    left = {}
    for clan, theirs in moves.items():
        times = together(stays(theirs, False, datetime.min.replace(tzinfo=UTC), now))
        if long := [s for s in times if s.end - s.start >= SHORT_BREAK]:
            left[clan] = long[-1].end, seen.get((clan, long[-1].end), long[-1].start)
    last, season = previous_game_season(now), game_season(now)
    months = {*cwl_months(last)[:-1], *cwl_months(season)[:-1]}
    facts, _ = await war_facts(db, list(left), since=last.start, until=season.end, cwl_seasons=months)
    lines = []
    for clan, (end, there) in sorted(left.items(), key=lambda x: x[1], reverse=True):
        w, text, missed = facts.get((clan, m.tag), WarFacts()), [], []
        for rule, name in MISSED.items():
            until_then = [x for x in getattr(w, name) if x.at and from_iso(x.at) <= there]
            if sure := [x for x in until_then if x.seen and not x.left]:
                text.append(counted(rule, sum(x.attacks for x in sure)))
                missed += sure
        until = f" until {ts(end, 'd')}" if end - there < SHORT_BREAK else ""
        lines.append(SEP.join([f"Was in {names[clan]}{until}", *text]))
        lines += _small(_wars_text(missed))
    return lines


async def _standing(
    bot: Any, guild_id: int, c: Checked, names: Mapping[str, str], now: datetime
) -> list[str]:
    """How a member stands with each rule of their clan this season."""
    m = c.m
    rules = (await repo.get(bot.db, guild_id, m.clan_tag)).rules if m.clan_tag in names else {}
    if not rules:
        return []
    season = game_season(now)
    facts = await load(bot.db, bot.coc, guild_id, m.clan_tag, season, now)
    found = next((x for x in facts.members if x.tag == m.tag), None)
    if found is None:  # they joined a moment ago, and the bot hasn't read the clan since
        return []
    account = "town_hall", "league", "best_league", "league_unsure", "heroes"
    fresh = {name: getattr(m, name) for name in account}
    found = replace(found, **fresh)
    head = [f"How they stand in {names[m.clan_tag]}, {season_label(season)}:"]
    if found.joined:
        head.append(f"-# Member since {ts(found.joined, 'd')}")
    skip = (await repo.skips(bot.db, guild_id, m.clan_tag, now)).get(m.tag)
    if skip and skip.what == "all":
        until = f" until {ts(skip.until, 'd')}" if skip.until else ""
        return [*head, f"The leaders left them out of all rules{until}."]
    fine, lines = skip is not None and skip.covers(found.joined), []
    # As in the report, new members are held to all of the rules to join.
    for x in judge({**rules, "keep": JOINING} if found.new else rules, found, facts):
        if x.rule == "ban" or (x.rule == "strikes" and x.state is State.BROKEN):  # it's said above
            continue
        state, more = x.state, more_about(x, found)
        if fine and x.rule in JOINING and state is not State.MET:
            state, more = State.MET, EXCUSED["join"]
        elif state is State.UNKNOWN and x.value is not None:
            more = cant_tell(x.rule, x.why, x.need).partition(": ")[2]
        lines.append(f"{ICONS[MARKS[state]]} {SEP.join(filter(None, (standing(x), more)))}")
        if x.rule in MISSED:
            wars = [
                text
                for clan, w in found.wars.items()
                for text in _wars_text(
                    [a for a in getattr(w, MISSED[x.rule]) if a.seen],
                    "" if clan == m.clan_tag else f", for {names[clan]}",
                )
            ]
            lines += _small(wars)
    return [*head, *lines] if lines else []


# ------------------------------------------------------------------ the message


class CheckView(EphemeralView):
    """Under an answer: a menu that shows one of several accounts in full, and for leaders **Post for everyone
    here**. Both go by the rules as they are when they're used, and by the accounts as they were read."""

    def __init__(self, found: Found, checked: Sequence[Checked], *, leader: bool) -> None:
        super().__init__(timeout=840)
        self.found, self.outcomes = found, [c.outcome for c in checked]
        if len(checked) > 1:
            self.show.options = player_options(
                [{"player_tag": c.m.tag, "name": c.m.name, "town_hall": c.m.town_hall} for c in checked]
            )
        else:
            self.remove_item(self.show)
        if not leader:
            self.remove_item(self.share)

    @discord.ui.select(placeholder="Show one in full")
    async def show(self, interaction: discord.Interaction, menu: discord.ui.Select) -> None:
        await interaction.response.edit_message(view=self)  # with the menu put back
        await _answer(interaction, self.found.only(menu.values[0]), Asking())

    @discord.ui.button(label=SHARE, style=discord.ButtonStyle.secondary)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await checks.require(interaction)
        await self.once(interaction, partial(self._share, interaction))

    async def _share(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.share.disabled:  # pressed twice
            return
        now = _now()
        checked = await _judge(interaction.client, interaction.guild_id, self.found, Asking(), now)
        if [c.outcome for c in checked] != self.outcomes:
            await _answer(interaction, self.found, Asking(), [CHECK_AGAIN])
            return
        secret = [
            f"**{name_of(c.m)}** ({'banned here' if c.m.banned else 'too many strikes'})"
            for c in checked
            if c.held_back
        ]
        public = [c for c in checked if not c.held_back]
        if not public:
            raise ResolveError(f"Nothing was posted, as only leaders see this: {', '.join(secret)}.")
        for n, page in enumerate(embed_pages(check_embeds(public, now, post=True)), 1):
            await post_here(interaction, page, what=f"check of who may join, page {n}")
        self.share.disabled = True
        with suppress(discord.HTTPException):  # closed meanwhile
            await interaction.edit_original_response(view=self)
        text = (
            "Posted for everyone in this channel, without what only leaders read. It won't change by itself."
        )
        if secret:
            text += f"\nNot in it, as only leaders see why: {', '.join(secret)}."
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)


async def _answer(
    interaction: discord.Interaction, found: Found, asking: Asking, notes: Sequence[str] = ()
) -> None:
    """Tell whoever asks, privately."""
    bot, guild_id, now = interaction.client, interaction.guild_id, _now()
    leader, known = await checks.has_permission(interaction), None
    checked = await _judge(bot, guild_id, found, asking, now)
    if leader:
        known = await _for_leaders(bot, guild_id, checked[0], now) if len(checked) == 1 else []
    yours = await bot.db.get_linked_tags(interaction.user.id)
    warnings = [f"{ICONS['warning']} {note}" for note in notes]
    *pages, last = embed_pages(check_embeds(checked, now, known=known, yours=yours, notes=warnings))
    for page in pages:
        await interaction.followup.send(embeds=page, ephemeral=True)
    view = CheckView(found, checked, leader=leader)
    if not view.children:
        await interaction.followup.send(embeds=last, ephemeral=True)
        return
    sent = await interaction.followup.send(embeds=last, view=view, ephemeral=True, wait=True)
    await view.remember(interaction, sent)


async def open_check(interaction: discord.Interaction, players: str) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    bot = interaction.client
    await _clans(bot.db, interaction.guild_id)  # without rules there's nothing to ask the game for
    typed, without = await _read(interaction, players)
    asking = Asking()
    found, notes = await _look_up(bot, typed, asking, _now())
    if not found.players:
        raise ResolveError(clip("\n".join([*without, *notes]), 4000))
    await _answer(interaction, found, asking, [*without, *notes])
