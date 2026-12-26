"""CWL base layouts, run for a clan: when a round's preparation starts, draft every lineup
player's base and post the round panel for leaders; follow the lineup until the round locks, as
leaders can swap players in the game: who comes in gets a base, who goes out is told; send each
player their base (DM, channel or both, falling back to the channel, where the players nobody can
message share one list), by a leader or by itself after a delay; mark it set when the player presses
**Base set ✅**, and remind them once 4 hours before the lock if they haven't; swap a 3-starred
player's next-round base at once; record every base held in a round as used when its battle day
starts; let leaders change a player's base, draft the round again and send it from the panel until
the round locks; and turn the feature on for a clan."""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import discord
from discord.utils import escape_markdown

from clashhero.cogs._base_views import (
    LIST_NAME_WIDTH,
    LISTED,
    BaseSetButton,
    auto_send_at,
    count_without_base,
    missing_base_text,
    panel_link,
    parse_time,
    repickable,
    round_locked,
    round_panel_message,
    row_state,
    short_names,
    without_base_line,
)
from clashhero.cogs._war_embeds import plural
from clashhero.cogs.bases import (
    base_link,
    copy_button,
    image_file,
    load_image,
    render_base_card,
    th_cell,
)
from clashhero.constants import DEFAULT_EMBED_COLOR
from clashhero.events import CWLRoundPrepared
from clashhero.repos import bases as base_repo
from clashhero.repos import cwl_bases as repo
from clashhero.repos import war as war_repo
from clashhero.repos.base_rounds import (
    UNKNOWN,
    Draft,
    LibraryBase,
    LineupPlayer,
    Pick,
    draft_round,
    is_swap_round,
    pick_fresh,
    turn,
)
from clashhero.services.outbox import (
    FAILURES,
    NOT_SENT,
    Undelivered,
    is_member,
    not_on_server,
    not_updated,
    send_dm,
    send_to_channel,
)
from clashhero.utils.checks import has_permission
from clashhero.utils.fmt import and_list, guild_color, plain_name, plain_text, shown_name, ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import ICONS, LIST_CHUNK, SEP, chip_width, fail_embed, ok_embed

log = logging.getLogger(__name__)

ALREADY_MANAGED = "Already managed in another server."
NEEDS_CHANNEL = "Pick a channel for base messages first."
NOT_LINKED = "This clan isn't linked to this server any more. Link it again with `/setup clan`."
NOT_YOURS = "Only the player this base is for, or a manager, can mark it set."
REPLACED = "This base was replaced; use your newer message."
DELETED = "That base was deleted. Ask a leader for another one."
NOT_PLAYING = "This player isn't in the round's lineup any more, so there's no base to set."
ROUND_GONE = "This round's bases were deleted."
HELD = ("sent", "set", "kept")  # a base the player was given or kept
GIVEN = ("sent", "set")  # a new base the player was given
# The row of a base that takes the place of one a player had: nothing of the old one counts any more.
UNSENT = {"status": "draft", "sent_at": None, "set_at": None, "reminded_at": None, "delivered_via": None}
# ``delivered_via`` of what ``tick`` still has to send. A draft that Discord couldn't take, or whose
# player came in after the round went out: its ``sent_at`` is only part of the post's name then, so that
# Discord knows it again. For a withdrawn player: the word that there's no base to set any more.
LATER = "later"
KEPT_REASONS = ("kept", "unknown", "paused")  # drafted as ``kept``: paused is a swap with nothing fresh
WARN_BEFORE_LOCK = timedelta(minutes=30)
REMIND_BEFORE_LOCK = timedelta(hours=4)
LOOK_EVERY = timedelta(minutes=30)  # how often a round's lineup is looked at again until it locks
LAST_LOOKS = timedelta(hours=1)  # from this long before the lock on, more often
LAST_LOOKS_EVERY = timedelta(minutes=5)
LOOK_AGAIN = timedelta(minutes=11)  # after a send: the lineup the game gave may have been ten minutes old
LOOK_SECONDS = 20  # how long the game may take to answer: a round, or a leader, waits for it
NOT_RECORDED_YET = "9999"  # sorts after every recorded ``used_at`` time
REASON_TEXTS = {  # a first base needs none: the message says whose it is and for which round
    "schedule": "Time to swap: here's a fresh base.",
    "three_star": "Your base was 3-starred, so here's a fresh one.",
    "leader": "Your leader picked this base for you.",
    "deleted": "Your earlier base was deleted: set this one instead.",
}
REUSED_TEXTS = {  # no fresh base was left for the swap
    "schedule": "Time to swap. No fresh base was left, so this one was used earlier this season.",
    "three_star": "Your base was 3-starred. No fresh base was left, so here's one used earlier this season.",
}
FOR_GOOD = "You keep this base for the whole CWL."
THEN_PRESS = ", then press **Base set ✅**"  # as the button is called

# One lock per clan (drafting) or round (sending), per event loop (tests run several loops), so
# the same round announced twice at once, or sent twice at once, is handled once.
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[object, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


# Per event loop too: rounds with a panel or a notice that Discord couldn't take, for ``tick`` to post
# (after a restart the collector announces the round again).
_unpublished: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, set[int]] = weakref.WeakKeyDictionary()
# And when each round's lineup was last looked at (after a restart, at the first ``tick``).
_looked: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, datetime]] = (
    weakref.WeakKeyDictionary()
)


def _lock(key: object) -> asyncio.Lock:
    locks = _locks.setdefault(asyncio.get_running_loop(), {})
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock


def _now() -> datetime:
    return datetime.now(UTC)


async def _update_round(db, round_id: int, **fields: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    await db.execute(f"UPDATE cwl_base_rounds SET {sets} WHERE id = ?", (*fields.values(), round_id))


# ------------------------------------------------------------------ drafting


def _set_all_the_same(r: Mapping[str, Any]) -> bool:
    """Whether a player who was taken out of a round's lineup had set its base before that: they
    still have it."""
    return r["status"] == "withdrawn" and bool(r["set_at"])


def previous_bases(history: Sequence[Mapping[str, Any]]) -> dict[str, int | None]:
    """Each player's base as of their latest round this season: the one they were sent or kept
    (UNKNOWN when it isn't known). Unsent drafts and withdrawn bases don't count, unless they'd set
    theirs. Whoever had one that was deleted has none."""
    previous: dict[str, int | None] = {}
    for r in history:  # in round order, so a later round wins
        if not (r["status"] in HELD or _set_all_the_same(r)):
            continue
        if r["base_id"] is None and r["reason"] not in ("paused", "unknown"):
            previous.pop(r["player_tag"], None)
        else:
            previous[r["player_tag"]] = r["base_id"]  # None (UNKNOWN) for an unknown base
    return previous


def held_since(history: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The round in which each player was last given a new base."""
    # In round order, so a later round wins.
    return {r["player_tag"]: r["round_no"] for r in history if r["status"] in GIVEN or _set_all_the_same(r)}


def given_away(
    history: Sequence[Mapping[str, Any]],
    players: Collection[str],
    staying: Sequence[Mapping[str, Any]] = (),
) -> set[str]:
    """Those of these players who can't keep their base, as the bot gave it to a clanmate while one of the
    two sat out, and both play now. Whoever got it last keeps it, or whoever has it in the round already
    (``staying``). Where a leader gave it to the second one, both keep it: they wanted it so."""
    # In round order, so a later round wins.
    got = {r["player_tag"]: r for r in history if r["status"] in GIVEN or _set_all_the_same(r)}
    here = {a["player_tag"]: a["base_id"] for a in staying}
    previous = previous_bases(history)
    holds = {tag: previous.get(tag) for tag in players} | here
    gone = set()
    for tag in players:
        for other in holds.keys() - {tag}:
            if holds[tag] is None or holds[other] != holds[tag] or not {tag, other} <= got.keys():
                continue
            last = max(got[tag], got[other], key=_given_when)
            if last["reason"] != "leader" and (other in here or last["player_tag"] == other):
                gone.add(tag)
    return gone


def _given_when(r: Mapping[str, Any]) -> tuple[int, bool, int]:
    """Sorts who got a base first. Within a round, the bot gives it to somebody else only once its player
    is out, and that player's row is the older one; where a leader gave it to one of them, that came last."""
    return r["round_no"], r["reason"] == "leader", r["id"]


def three_starred_players(history: Sequence[Mapping[str, Any]]) -> set[str]:
    """Players whose current base conceded 3 stars: on any round since they were last given a
    new base (a 3-star on a base they've swapped away from doesn't count)."""
    since = held_since(history)
    return {
        r["player_tag"]
        for r in history
        if r["three_starred"] and r["round_no"] >= since.get(r["player_tag"], 0)
    }


def _library(rows: Sequence[Mapping[str, Any]]) -> list[LibraryBase]:
    """The bases drafting and swaps pick from: war and CWL layouts only (never farming, legend,
    hybrid or fun ones)."""
    return [
        LibraryBase(b["id"], b["town_hall"], b["name"], b["added_at"])
        for b in rows
        if b["type"] in base_repo.CWL_BASE_TYPES
    ]


async def _freshness(
    db, guild_id: int, clan_tag: str, season: str, round_no: int
) -> tuple[set[int], dict[int, int], dict[int, str]]:
    """What a fresh pick for the round goes by: the bases this clan used this season, each base's
    past uses, and when each was last used. Bases held in earlier rounds count as used even before
    their usage is recorded (that happens at a round's battle start, the same moment the next
    round's preparation is seen), as the most recently used, for reuse."""
    assigned = await repo.assigned_this_season(db, guild_id, clan_tag, season, before_round=round_no)
    used = await base_repo.used_this_season(db, guild_id, clan_tag, season)
    last_used = await base_repo.last_used(db, guild_id, clan_tag, season)
    for base_id in assigned - last_used.keys():
        last_used[base_id] = NOT_RECORDED_YET
    return used | assigned, await base_repo.past_use_counts(db, guild_id, clan_tag), last_used


async def _earlier_rounds(db, rnd: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Who had which base in the season's rounds before this one."""
    history = await repo.season_history(db, rnd["guild_id"], rnd["clan_tag"], rnd["season_id"])
    return [r for r in history if r["round_no"] < rnd["round_no"]]


async def _draft(
    db,
    rnd: Mapping[str, Any],
    lineup: Sequence[LineupPlayer],
    settings: repo.CwlBaseSettings,
    *,
    staying: Sequence[Mapping[str, Any]] = (),
    avoid: Collection[int] = (),
) -> Draft:
    """``staying``: the round's other players, when ``lineup`` is only who came in later. ``avoid``:
    as ``pick_fresh``."""
    guild_id, clan_tag = rnd["guild_id"], rnd["clan_tag"]
    season, round_no = rnd["season_id"], rnd["round_no"]
    history = await _earlier_rounds(db, rnd)
    # Turned on mid-season: nobody's base is known, and nobody is swapped this round.
    mid_season = not history and round_no > 1
    previous = previous_bases(history)
    library = await base_repo.all_bases(db, guild_id)
    used, past_uses, last_used = await _freshness(db, guild_id, clan_tag, season, round_no)
    return draft_round(
        lineup,
        round_no=round_no,
        previous={p.tag: UNKNOWN for p in lineup} if mid_season else previous,
        previous_th={b["id"]: b["town_hall"] for b in library},
        library=_library(library),
        used=used,
        past_uses=past_uses,
        last_used=last_used,
        swap_every=settings.swap_every,
        only_three_starred=settings.only_three_starred,
        three_starred=three_starred_players(history),
        reuse_when_out=settings.reuse_when_out,
        mid_season_start=mid_season,
        others={b for a in staying for b in (a["base_id"], previous.get(a["player_tag"])) if b is not None},
        given=_given(staying),
        given_away=given_away(history, {p.tag for p in lineup}, staying),
        avoid=avoid,
        held_since=held_since(history),
    )


def _given(rows: Iterable[Mapping[str, Any]]) -> set[int]:
    """The bases that these players got in their round, rather than kept from an earlier one."""
    return {a["base_id"] for a in rows if a["base_id"] is not None and a["reason"] not in KEPT_REASONS}


def out_of_fresh_text(
    rnd: Mapping[str, Any], town_halls: Collection[int], rows: Iterable[Mapping[str, Any]]
) -> str:
    """What leaders read when these Town Halls have no fresh base left in a round: what it means for
    their players (``rows``: the round's), and what to do about it."""
    theirs = [a for a in rows if a["status"] != "withdrawn" and a["town_hall"] in town_halls]
    text = f"No fresh bases left for {and_list([f'**TH{th}**' for th in town_halls])}"
    paused = sum(a["reason"] == "paused" for a in theirs)  # some of them may have got the last fresh ones
    if paused:
        text += f", so {plural(paused, 'player')} {'keeps' if paused == 1 else 'keep'} the base they have"
    without = Counter(a["town_hall"] for a in theirs if a["status"] == "draft" and a["base_id"] is None)
    if without:
        who = and_list([plural(without[th], f"TH{th} player") for th in town_halls if without[th]])
        text += f". {who} {'has' if without.total() == 1 else 'have'} no base for this round"
    panel = panel_link(rnd, f"round {rnd['round_no']}'s panel")
    return f"{text}. Add bases with `/bases panel`, then press **Re-pick** on {panel}."


async def prepare_round(bot, event: CWLRoundPrepared) -> int | None:
    """Draft the round's bases (kept, unknown and paused bases as ``kept``, fresh picks as ``draft``),
    then post the round panel and one notice about the Town Halls that ran out of fresh bases. Returns
    the round id, or None when no server has the clan turned on. A round drafted already isn't
    drafted again (it's announced again after a restart, and on the poll after the clan was
    turned on); only what it couldn't post the first time is posted."""
    db = bot.db
    guild_id = await repo.enabled_guild_for(db, event.clan_tag)
    if guild_id is None:
        return None
    async with _lock(("prepare", event.clan_tag)):
        rnd = await repo.get_or_create_round(
            db,
            guild_id,
            event.clan_tag,
            event.season,
            event.round_no,
            event.war_tag,
            event.locks_at.isoformat(),
        )
        if not (rnd["prepared_at"] or await repo.assignments(db, rnd["id"])):
            await _draft_round(db, rnd, [LineupPlayer(*p) for p in event.lineup])
        await publish_round(bot, rnd["id"])
    return rnd["id"]


async def _draft_round(db, rnd: Mapping[str, Any], lineup: Sequence[LineupPlayer]) -> None:
    """Draft and save the round, with the Town Halls whose out-of-fresh notice is to be posted."""
    settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
    draft = await _draft(db, rnd, lineup, settings)
    async with db.batch():
        for player, pick in zip(lineup, draft.picks, strict=True):
            await _save_pick(db, rnd["id"], player, pick)
        await _update_round(
            db, rnd["id"], prepared_at=_now().isoformat(), pending_notices=_join_notices(draft.out_of_fresh)
        )


async def _save_pick(
    db, round_id: int, player: LineupPlayer, pick: Pick, *, send_at: str | None = None
) -> None:
    """Save a player's drafted base, in place of whatever they had in the round. ``send_at``: now, when
    the round has gone out already, so that a new base goes out by itself."""
    status = "kept" if pick.reason in KEPT_REASONS else "draft"
    at_once = send_at is not None and status == "draft" and pick.base_id is not None
    await repo.save_assignment(
        db,
        round_id,
        player.tag,
        player_name=player.name,
        town_hall=player.town_hall,
        base_id=pick.base_id,
        reason=pick.reason,
        status=status,
        reused=int(pick.reused),
        sent_at=send_at if at_once else None,
        set_at=None,
        reminded_at=None,
        delivered_via=LATER if at_once else None,
    )


def _join_notices(town_halls: Iterable[int]) -> str | None:
    """Town Halls as a round's ``pending_notices`` stores them, highest first."""
    return ",".join(str(th) for th in sorted(town_halls, reverse=True)) or None


def _pending_notices(rnd: Mapping[str, Any]) -> list[int]:
    return [int(th) for th in (rnd["pending_notices"] or "").split(",") if th]


async def publish_round(bot, round_id: int) -> None:
    """Post what a drafted round still owes the clan's channel: its panel (unless it has one) and
    the notice about Town Halls that ran out of fresh bases. Whatever fails to post is tried again next
    time, and within a minute when it was Discord's fault."""
    db = bot.db
    unpublished = _unpublished.setdefault(asyncio.get_running_loop(), set())
    unpublished.discard(round_id)
    rnd = await repo.get_round(db, round_id)
    if rnd is None or is_locked(rnd):
        return
    settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
    if not settings.channel_id:
        return
    if not rnd["panel_message_id"]:
        try:
            await post_panel(bot, round_id)
        except Undelivered:
            unpublished.add(round_id)
    rnd = await repo.get_round(db, round_id) or rnd  # the notice links to the panel
    pending = _pending_notices(rnd)
    if not pending:
        return
    text = out_of_fresh_text(rnd, pending, await repo.assignments(db, round_id))
    notice = discord.Embed(
        description=f"{ICONS['warning']} {text}", color=await guild_color(bot, rnd["guild_id"])
    )
    once = f"cwl round {round_id} out of {rnd['pending_notices']}"
    try:
        posted = await send_to_channel(bot, settings.channel_id, embed=notice, once=once)
    except Undelivered:
        unpublished.add(round_id)
        return
    if posted is not None:  # unless another Town Hall ran out while it was being posted
        await db.execute(
            "UPDATE cwl_base_rounds SET pending_notices = NULL WHERE id = ? AND pending_notices = ?",
            (round_id, rnd["pending_notices"]),
        )


# ------------------------------------------------------------------ the round panel


async def _panel(
    bot, rnd: Mapping[str, Any], settings: repo.CwlBaseSettings
) -> tuple[discord.Embed, discord.ui.View]:
    db = bot.db
    library = {b["id"]: b for b in await base_repo.all_bases(db, rnd["guild_id"])}
    clan = await db.get_clan_row(rnd["clan_tag"])
    return round_panel_message(
        rnd,
        await repo.assignments(db, rnd["id"]),
        library,
        settings,
        clan_name=clan["name"] if clan else None,
        color=await guild_color(bot, rnd["guild_id"]),
    )


async def post_panel(bot, round_id: int) -> None:
    """Post the round panel in the clan's channel and remember where it is."""
    rnd = await repo.get_round(bot.db, round_id)
    if rnd is None:
        return
    settings = await repo.get_settings(bot.db, rnd["guild_id"], rnd["clan_tag"])
    if not settings.channel_id:
        return
    embed, view = await _panel(bot, rnd, settings)
    once = f"cwl round {round_id} panel"
    msg = await send_to_channel(bot, settings.channel_id, embed=embed, view=view, once=once)
    if msg is not None:
        await _update_round(bot.db, round_id, panel_channel_id=settings.channel_id, panel_message_id=msg.id)


async def refresh_panel(bot, round_id: int) -> None:
    """Edit the round panel to match the round now (forgotten if it was deleted)."""
    rnd = await repo.get_round(bot.db, round_id)
    if rnd is None or not rnd["panel_channel_id"] or not rnd["panel_message_id"]:
        return
    channel = bot.get_channel(rnd["panel_channel_id"])
    if channel is None:
        return
    settings = await repo.get_settings(bot.db, rnd["guild_id"], rnd["clan_tag"])
    embed, view = await _panel(bot, rnd, settings)
    try:
        await channel.get_partial_message(rnd["panel_message_id"]).edit(embed=embed, view=view)
    except discord.NotFound:
        await _update_round(bot.db, round_id, panel_channel_id=None, panel_message_id=None)
    except FAILURES as e:
        what = f"panel of CWL base round {round_id} (server {rnd['guild_id']})"
        not_updated(rnd["panel_channel_id"], what, e)


# ------------------------------------------------------------------ sending


def reason_text(assignment: Mapping[str, Any], settings: repo.CwlBaseSettings) -> str:
    """Why the player gets this base, for their message, and whether it's the only one they get."""
    reason = assignment["reason"]
    text = REASON_TEXTS.get(reason, "")
    if assignment["reused"]:
        used = f"{text} No fresh base was left, so this one was used earlier this season."
        text = REUSED_TEXTS.get(reason, used)
    if reason == "initial" and not settings.swap_every:
        text += f" {FOR_GOOD}"
    return text.strip()


def _changed_text(a: Mapping[str, Any], old: Mapping[str, Any] | None) -> str | None:
    """Why a player gets the base that a leader picked in place of the one they have (``old``). None
    when they had none, or it isn't known."""
    if a["status"] not in HELD:
        return None
    if old is not None:
        name = escape_markdown(old["name"])
        return f"Your leader changed your base: set this one instead of **{name}**."
    return REASON_TEXTS["deleted"] if row_state(a) == "none" else None


def reminder_text() -> str:
    """The line on a player's reminder, in place of why they got the base."""
    return f"{ICONS['time']} **Reminder**: this base isn't marked as set yet."


def _before_lock(locks_at: str | None, now: datetime) -> bool:
    locks = parse_time(locks_at)
    return locks is not None and now < locks


def is_locked(rnd: Mapping[str, Any]) -> bool:
    """Whether the round's bases are locked now: its battle day has started (by the clock, or its
    use was recorded at battle start)."""
    return round_locked(rnd, _now())


def locked_text(rnd: Mapping[str, Any]) -> str:
    """Why a leader can't change or send a locked round's bases any more."""
    locks = parse_time(rnd["locks_at"])
    when = f" {ts(locks, 'R')}" if locks else ""
    return (
        f"Round {rnd['round_no']}'s bases locked{when}: its battle day has started, so they can't be "
        "changed or sent any more."
    )


def _deadline(locks_at: str | None, now: datetime, then: str) -> str | None:
    """Until when a base has to be set. ``then``: how the sentence goes on."""
    locks = parse_time(locks_at)
    if locks is None:
        return None
    if now >= locks:
        return f"{ICONS['warning']} **Too late**: this round's bases locked {ts(locks, 'R')}."
    text = f"{ICONS['lock']} Set it in the game before {ts(locks, 'f')} ({ts(locks, 'R')}){then}."
    if locks - now < WARN_BEFORE_LOCK:
        text += f"\n{ICONS['warning']} **Under 30 minutes left**: set it now."
    return text


def assignment_message(
    base: Mapping[str, Any],
    assignment: Mapping[str, Any],
    round_row: Mapping[str, Any],
    *,
    reason_text: str,
    now: datetime,
    color: discord.Color | None = None,
    image: tuple[str, bytes] | None = None,
    set_at: datetime | None = None,
    linked: bool = True,
) -> tuple[discord.Embed, discord.ui.View, discord.File | None]:
    """A player's base for a round: the base card with whose it is, why, and the deadline (a
    warning under 30 minutes, "too late" after it), a **Copy base** button and **Base set ✅**.
    ``image``: the stored screenshot, attached as a new file each time. ``set_at``: when the player
    marked it set, shown in place of the deadline (and the button is done with). ``linked``: whether the
    player can press it."""
    card = render_base_card(
        {**base, "added_by": None},  # the leaders' business
        color or discord.Color(DEFAULT_EMBED_COLOR),
        image_name=image[0] if image else None,
    )
    who = plain_name(assignment["player_name"], assignment["player_tag"])
    head = f"{ICONS['cwl']} **CWL round {round_row['round_no']}**{SEP}base for **{who}**"
    if set_at is not None:
        status = f"**Set {ICONS['done']}** {ts(set_at, 'f')}"
    else:
        status = _deadline(round_row["locks_at"], now, THEN_PRESS if linked else "")
    card.description = "\n".join(x for x in (head, card.description, reason_text, status) if x)
    view = discord.ui.View(timeout=None)
    if (copy := copy_button(base)) is not None:  # as on base cards and posts
        view.add_item(copy)
    view.add_item(BaseSetButton(assignment["id"], base["id"], disabled=set_at is not None))
    return card, view, image_file(image)


@dataclass(frozen=True)
class Listed:
    """A player in a list of bases. ``outsider``: their account is linked to somebody who isn't in this
    server."""

    a: Mapping[str, Any]
    base: Mapping[str, Any]
    outsider: bool = False

    @property
    def name(self) -> str:
        return plain_name(self.a["player_name"], self.a["player_tag"])


@dataclass
class SendReport:
    """Player names by outcome, as a message shows them. ``unlinked`` and ``outsiders`` are facts about
    a player whose base was posted; the others say where a base went."""

    messaged: int = 0  # got a DM, or a post of their own
    listed: list[Listed] = field(default_factory=list)  # nobody can message them: a list has their base
    dm_failed: list[str] = field(default_factory=list)  # DM failed, pinged in the channel instead
    unlinked: list[str] = field(default_factory=list)  # no linked Discord account
    outsiders: list[str] = field(default_factory=list)  # linked to someone who isn't in this server
    undelivered: list[str] = field(default_factory=list)  # reached nobody: still to send (draft)
    held_up: list[str] = field(default_factory=list)  # Discord couldn't take it: sent again by itself
    without: int = 0  # how many players of the round have no base, for lack of one
    missing: list[str] = field(default_factory=list)  # have none, though there is one for them
    locked: bool = False  # nothing was sent: the round had locked
    summary_in: int | None = None  # the channel that has the summary

    @property
    def sent(self) -> int:
        return self.messaged + len(self.listed)

    @property
    def cards(self) -> int:
        """How many players nobody can message got a post of their own."""
        return len(self.unlinked) + len(self.outsiders)


def _channel_text(
    name: str,
    user_id: int | None,
    round_no: int,
    *,
    dm_failed: bool,
    outsider: bool = False,
    reminder: bool = False,
) -> str:
    what = f"your base for CWL round {round_no}"
    if reminder:
        what = f"a reminder to set {what}"
    if user_id is None:
        why = "the linked Discord user isn't in this server" if outsider else "not linked to Discord"
        return f"**{name}**, here's {what} ({why})."
    if dm_failed:
        return f"<@{user_id}> I couldn't DM you, so here's {what}."
    return f"<@{user_id}> here's {what}."


async def _recipient(bot, rnd: Mapping[str, Any], player_tag: str) -> tuple[int | None, bool]:
    """(who gets a player's messages, None for nobody; whether the account is linked to an outsider).
    Anyone, an opponent too, can link an account nobody has linked yet: only a member of this
    server, or someone who proved the account is theirs, gets to see its base. An outsider who did
    gets direct messages only: the channel doesn't name them, and a mention there wouldn't reach them."""
    link = await bot.db.get_link(player_tag)
    if link is None:
        return None, False
    user_id, guild = link["discord_user_id"], bot.get_guild(rnd["guild_id"])
    if link["verified"]:
        return user_id, bool(await not_on_server(guild, [user_id]))
    here = await is_member(guild, user_id)
    return user_id if here else None, not here


async def _deliver(
    bot,
    rnd: Mapping[str, Any],
    a: Mapping[str, Any],
    base: Mapping[str, Any],
    settings: repo.CwlBaseSettings,
    color: discord.Color,
    report: SendReport,
    *,
    now: datetime | None = None,
    reminder: bool = False,
    why: str | None = None,
) -> str:
    """Send one player their base per the delivery setting; returns how it went out (dm,
    channel, both, none, LATER or LISTED). A failed DM goes to the channel; "none" means it reached
    nobody, LATER that Discord couldn't take it now. A player nobody can message is only noted in the
    report (LISTED: ``_send_drafts`` lists their bases, which a copy link opens), unless each player
    gets a post anyway. ``now`` (default: the clock) sets the deadline line. ``reminder``: the base
    again, as their reminder to set it, which reaches nobody when nobody can message them. ``why``: why
    they get it (default: the row's reason)."""
    name = plain_name(a["player_name"], a["player_tag"])
    user_id, outsider = await _recipient(bot, rnd, a["player_tag"])
    if user_id is None and reminder:
        return "none"  # the channel has their base already, and the post would ping nobody
    list_it = settings.delivery == "dm" and settings.channel_id
    if user_id is None and list_it and base_repo.is_copy_link(base["link"]):
        report.listed.append(Listed(a, base, outsider))
        return LISTED
    image = await load_image(bot.db, base["id"])
    text = reminder_text() if reminder else why or reason_text(a, settings)
    now = now or _now()

    def message(linked: bool) -> tuple[discord.Embed, discord.ui.View, discord.File | None]:
        return assignment_message(
            base, a, rnd, reason_text=text, now=now, color=color, image=image, linked=linked
        )

    what = "CWL base reminder" if reminder else "CWL base"
    post = {
        "what": f"{what} of {a['player_tag']}",
        "once": f"{what} {a['id']} {base['id']} {a['sent_at'] or ''}",
        "until": parse_time(rnd["locks_at"]),
    }
    dm = dm_failed = held_up = False
    if user_id is not None and settings.delivery in ("dm", "both"):
        embed, view, file = message(True)
        try:
            dm = await send_dm(bot, user_id, embed=embed, view=view, file=file, **post)
            dm_failed = not dm
        except Undelivered:
            held_up = True
    posted = False
    pinged = None if outsider else user_id
    # An outsider doesn't see the channel: with "both" it gets their base along with their message.
    in_channel = settings.delivery in ("channel", "both") and not (outsider and held_up)
    to_channel = settings.channel_id and (in_channel or not (dm or held_up))
    if to_channel and (pinged or not reminder):
        embed, view, file = message(pinged is not None)
        content = _channel_text(
            name, pinged, rnd["round_no"], dm_failed=dm_failed, outsider=outsider, reminder=reminder
        )
        try:
            msg = await send_to_channel(
                bot, settings.channel_id, content=content, embed=embed, view=view, file=file, **post
            )
            posted = msg is not None
        except Undelivered:
            held_up = True
    if posted and pinged is None and not dm:
        (report.outsiders if outsider else report.unlinked).append(name)
    elif posted and dm_failed:
        report.dm_failed.append(name)
    if not (dm or posted):
        (report.held_up if held_up else report.undelivered).append(name)
        return LATER if held_up else "none"
    return "both" if dm and posted else "dm" if dm else "channel"


async def _save_delivery(db, a: Mapping[str, Any], via: str, now: datetime) -> bool:
    """Record how a drafted base went out (as ``_deliver`` says it). False when it reached nobody: it
    stays a draft, to send again (``tick`` does that for LATER, as the same post)."""
    if via == LATER:
        await repo.update_assignment(db, a["id"], delivered_via=via, sent_at=a["sent_at"])
    elif via == "none":
        await repo.update_assignment(db, a["id"], delivered_via=None)
    else:
        await repo.update_assignment(db, a["id"], status="sent", sent_at=now.isoformat(), delivered_via=via)
    return via not in ("none", LATER)


def send_summary(rnd: Mapping[str, Any], report: SendReport, by: int | None) -> str:
    """What a send did, posted in the clan's channel (above the list of ``report.listed``, whose first
    line counts everybody nobody can message)."""
    sender = f"by <@{by}>" if by else "automatically"
    round_no = rnd["round_no"]
    messaged = report.messaged - (report.cards if report.listed else 0)
    if messaged:
        head = f"📨 Round **{round_no}** bases sent to {plural(messaged, 'player')}"
    elif report.listed:
        head = f"📨 Round **{round_no}** bases are out"
    else:
        failed = plural(len(report.undelivered) + len(report.held_up), "base")
        head = f"{ICONS['warning']} Round **{round_no}**: {failed} couldn't be sent"
    lines = [head + SEP + sender]
    if report.missing:
        lines.append(f"{ICONS['warning']} {missing_base_text(report.missing, report.without)}")
    elif report.without:
        lines.append(without_base_line(report.without))
    if report.dm_failed:
        lines.append(f"{ICONS['warning']} Couldn't DM (pinged here instead): {', '.join(report.dm_failed)}")
    if report.unlinked and not report.listed:
        lines.append(
            f"{ICONS['warning']} Not linked to Discord: {', '.join(report.unlinked)}. Tell them their base, "
            "or ask them to link with `/link create`."
        )
    if report.outsiders and not report.listed:
        lines.append(
            f"{ICONS['warning']} Linked to someone who isn't in this server, so not sent to them: "
            f"{', '.join(report.outsiders)}. Tell them their base; if the link is wrong, they can take it "
            "back with `/verify`."
        )
    return "\n".join(lines + _not_out(report))


def _not_out(report: SendReport) -> list[str]:
    """Whose base reached nobody, and what becomes of it."""
    lines = []
    if report.undelivered:
        lines.append(
            f"{ICONS['warning']} Still to send (no DM and no post here): {', '.join(report.undelivered)}. "
            "Check that I can post here with Embed Links and Attach Files, then send again."
        )
    if report.held_up:
        lines.append(
            f"{ICONS['time']} Discord can't take these right now, so I keep trying until the round "
            f"locks: {', '.join(report.held_up)}."
        )
    return lines


def send_answer(
    rnd: Mapping[str, Any], report: SendReport, by: int, *, color: discord.Color
) -> discord.Embed:
    """The leader's private answer to **Send now**. The summary is in the clan's channel, so it only
    repeats whose base reached nobody."""
    if not report.sent or report.summary_in is None:
        return discord.Embed(description=send_summary(rnd, report, by), color=color)
    text = f"Round **{rnd['round_no']}** went out. Who got what is in <#{report.summary_in}>."
    return ok_embed("\n".join([text, *_not_out(report)]))


def _base_lines(
    player: Listed, names: Mapping[int, str], th_width: int | None = None, *, troops: bool = True
) -> str:
    """``<th16> **Alpha** · [14 | box](copy link)``, and below it what goes into the clan castle.
    ``names``: what the list calls the bases."""
    a, base = player.a, player.base
    link = base_link(base, names.get(base["id"], base["name"]))  # it may have been deleted meanwhile
    text = f"{th_cell(a['town_hall'], th_width)} **{player.name}**{SEP}{link}"
    if player.outsider:
        text += " (linked to somebody who isn't in this server)"
    if troops and base["cc_troops"]:
        text += f"\n-# {ICONS['clan']} {plain_text(' '.join(base['cc_troops'].split()))}"
    return text


def _list_posts(
    players: Sequence[Listed], names: Mapping[int, str], top: str, end: str = "", *, troops: bool = True
) -> list[tuple[str, list[Listed]]]:
    """The posts it takes to list these players' bases: the text of each, and who is in it. A player's
    lines stay together. ``top`` stands above the first, ``end`` below the last."""
    width = chip_width(f"TH{p.a['town_hall']}" for p in players)
    posts: list[tuple[list[str], list[Listed]]] = [([top], [])]
    for player in players:
        text, listed = posts[-1]
        lines = _base_lines(player, names, width, troops=troops)
        if listed and len("\n".join((*text, lines, end))) > LIST_CHUNK:  # this may be the last post
            text, listed = [], []
            posts.append((text, listed))
        text.append(lines)
        listed.append(player)
    posts[-1][0].append(end)
    return [("\n".join(filter(None, text)), listed) for text, listed in posts]


async def _names(db, guild_id: int, players: Iterable[Listed]) -> dict[int, str]:
    """What a list calls these players' bases."""
    library = await base_repo.all_bases(db, guild_id)
    return short_names(library, {p.base["id"] for p in players}, LIST_NAME_WIDTH)


def _list_name(what: str, players: Iterable[Listed]) -> str:
    """What Discord knows a post with these bases by (its ``once``)."""
    return " ".join((what, *(f"{p.a['id']}:{p.base['id']}:{p.a['sent_at'] or ''}" for p in players)))


def _not_messaged(report: SendReport) -> tuple[str, str]:
    """What stands above and below the list of the players nobody can message. Those whose base has no
    copy link aren't on it: they got a post of their own."""
    players, cards = len(report.listed) + report.cards, report.cards
    outsiders = len(report.outsiders) + sum(p.outsider for p in report.listed)
    one = players == 1
    who = "1 player isn't" if one else f"{players} players aren't"
    more = f"; {cards} more {'is' if cards == 1 else 'are'} above" if cards else ""
    top = (
        f"{ICONS['warning']} **{who} linked to {'anybody in this server' if outsiders else 'Discord'}**, so "
        f"I can't message them. {'Their base (tap it' if one else 'Their bases (tap one'} to open it in "
        f"the game{more}):"
    )
    hints = []
    if outsiders < players:
        hints.append("Once linked with `/link create`, a player gets their next base by DM.")
    if outsiders:
        hints.append(f"If {'the' if one else 'a'} link is wrong, they can take it back with `/verify`.")
    return top, f"-# {' '.join(hints)}"


async def _send_drafts(
    bot,
    rnd: Mapping[str, Any],
    drafts: Iterable[Mapping[str, Any]],
    settings: repo.CwlBaseSettings,
    color: discord.Color,
    report: SendReport,
    *,
    now: datetime | None = None,
    summary: Callable[[SendReport], str] | None = None,
    why: str | None = None,
) -> dict[int, str]:
    """Send these drafts, those that have a base, and mark each ``sent`` as it goes out; last, in one
    list, the bases of the players nobody can message. ``summary`` writes what stands above that list
    (without one it's what's new since the round went out). ``why``: as ``_deliver``. Returns how each
    went out, by assignment."""
    went: dict[int, str] = {}
    for a in drafts:
        base = await base_repo.get_base(bot.db, a["base_id"]) if a["base_id"] is not None else None
        if base is None:
            continue
        via = went[a["id"]] = await _deliver(bot, rnd, a, base, settings, color, report, now=now, why=why)
        if via != LISTED:
            report.messaged += await _save_delivery(bot.db, a, via, now or _now())
    if report.listed:
        went |= await _post_list(bot, rnd, settings, color, report, now=now, summary=summary)
    return went


async def _post_list(
    bot,
    rnd: Mapping[str, Any],
    settings: repo.CwlBaseSettings,
    color: discord.Color,
    report: SendReport,
    *,
    now: datetime | None,
    summary: Callable[[SendReport], str] | None,
) -> dict[int, str]:
    """Post the bases of the players nobody can message (``report.listed``) in the clan's channel, in one
    go, and mark them ``sent`` once they're out. The other arguments and the answer: ``_send_drafts``."""
    players, went = report.listed, {}
    names = await _names(bot.db, rnd["guild_id"], players)
    until = _deadline(rnd["locks_at"], now or _now(), "") or ""
    if summary is not None:
        intro, hint = _not_messaged(report)
        posts = _list_posts(players, names, f"{summary(report)}\n{intro}", f"{until}\n{hint}")
    elif len(players) == 1:
        lines = _base_lines(players[0], names)
        posts = [(f"🔁 New base for round **{rnd['round_no']}**: {lines}\n{until}", players)]
    else:
        posts = _list_posts(players, names, f"🔁 New bases for round **{rnd['round_no']}**:", until)
    report.listed = []
    for n, (text, listed) in enumerate(posts):
        try:
            post = await send_to_channel(
                bot,
                settings.channel_id,
                embed=discord.Embed(description=text, color=color),
                what=f"bases of CWL round {rnd['id']} (server {rnd['guild_id']})",
                once=_list_name("CWL bases", listed),
                until=parse_time(rnd["locks_at"]),
            )
            via = "none" if post is None else LISTED
        except Undelivered:
            via = LATER
        async with bot.db.batch():
            for p in listed:
                await _save_delivery(bot.db, p.a, via, now or _now())
        went |= {p.a["id"]: via for p in listed}
        if via == LISTED:
            report.listed += listed
            if n == 0 and summary is not None:
                report.summary_in = settings.channel_id
        else:
            reached_nobody = report.held_up if via == LATER else report.undelivered
            reached_nobody += [p.name for p in listed]
    return went


async def _post_summary(
    bot,
    rnd: Mapping[str, Any],
    settings: repo.CwlBaseSettings,
    color: discord.Color,
    report: SendReport,
    by: int | None = None,
) -> None:
    """What a send did, in the clan's channel."""
    if settings.channel_id:
        summary = discord.Embed(description=send_summary(rnd, report, by), color=color)
        if await send_to_channel(bot, settings.channel_id, embed=summary) is not None:
            report.summary_in = settings.channel_id


async def _without_base(
    db, rnd: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], settings: repo.CwlBaseSettings
) -> tuple[int, list[str]]:
    """The round's players who have no base (``rows``: everybody's): how many there is none for, and the
    names of those to whom ``repick_round`` would give one. Theirs was deleted, or bases were added since."""
    none = [a for a in rows if row_state(a) == "none"]
    if not none:
        return 0, []
    guild_id = rnd["guild_id"]
    previous = previous_bases(await _earlier_rounds(db, rnd))
    taken = {
        b for a in rows if a["status"] != "withdrawn" for b in (a["base_id"], previous.get(a["player_tag"]))
    }
    if not settings.reuse_when_out:
        used, _, _ = await _freshness(db, guild_id, rnd["clan_tag"], rnd["season_id"], rnd["round_no"])
        taken |= used
    spare = Counter(
        b.town_hall for b in _library(await base_repo.all_bases(db, guild_id)) if b.id not in taken
    )
    names = []
    for a in none:
        if spare[a["town_hall"]]:
            spare[a["town_hall"]] -= 1
            names.append(plain_name(a["player_name"], a["player_tag"]))
    return len(none) - len(names), names


async def send_round(bot, round_id: int, *, by: int | None, held_up: bool = False) -> SendReport:
    """Send every drafted base (``kept`` ones never) to the lineup as it is now, and mark each ``sent``
    as it goes out; one that reached nobody stays a draft and is reported as undelivered. Then mark
    the round sent (if there was a base to send), update its panel and post a summary in the clan's
    channel. Nothing is sent once the round has locked, as it is when this send gets its turn
    (``report.locked``). ``by``: the leader who sent it, which sends whatever drafts are left even after
    an earlier send, or None when it goes by itself, which only sends a round not sent yet (a leader may
    have sent it meanwhile). ``held_up``: send only what's left over (``LATER``), whether or not the rest
    of the round has gone out."""
    db = bot.db
    report = SendReport()
    if not held_up:
        await _look(bot, round_id, _now(), send=False)
    async with _lock(("send", round_id)):
        rnd = await repo.get_round(db, round_id)
        if rnd is None:
            return report
        if is_locked(rnd):
            report.locked = True
            return report
        if by is None and rnd["sent_at"] and not held_up:
            return report
        settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
        color = await guild_color(bot, rnd["guild_id"])
        rows = await repo.assignments(db, round_id)
        drafts = [a for a in rows if a["status"] == "draft"]
        if held_up:
            drafts = [a for a in drafts if a["delivered_via"] == LATER]
        else:
            report.without, report.missing = await _without_base(db, rnd, rows, settings)
        summary = partial(send_summary, rnd, by=by)
        await _send_drafts(bot, rnd, drafts, settings, color, report, summary=summary)
        # With no base to send yet the round hasn't gone out: bases picked later still go by themselves.
        if not held_up and any(a["base_id"] is not None for a in drafts):
            await db.execute(
                "UPDATE cwl_base_rounds SET sent_at = COALESCE(sent_at, ?) WHERE id = ?",
                (_now().isoformat(), round_id),
            )
    await refresh_panel(bot, round_id)
    if (report.sent or report.undelivered) and report.summary_in is None:  # else it's above the list
        await _post_summary(bot, rnd, settings, color, report, by)
    return report


# ------------------------------------------------------------------ changes of the lineup


async def _lineup_now(bot, rnd: Mapping[str, Any]) -> list[LineupPlayer]:
    """The round's lineup as the game has it now; empty when it doesn't answer (soon enough)."""
    collector = getattr(bot, "collector", None)
    if collector is None or not rnd["war_tag"]:
        return []
    answer = collector.cwl_lineup_in_preparation(rnd["clan_tag"], rnd["war_tag"])
    try:
        lineup = await asyncio.wait_for(answer, LOOK_SECONDS)
    except TimeoutError:
        return []
    return [LineupPlayer(*p) for p in lineup or ()]


async def follow_lineup(bot, round_id: int, *, send: bool = True) -> bool:
    """Bring a drafted round in line with the lineup the game has now: leaders can swap players until
    it locks. Whoever was taken out is withdrawn; ``tick`` tells them, if they'd been given a base.
    Whoever came in gets a base by the drafting rules, never one that a clanmate in the round has, and
    whoever is back has theirs again. Once the round went out, these bases go out at once (``send``
    False: the caller sends them). The panel is redrawn in place; leaders get a post only when a
    newcomer gets no base, or it reaches nobody. Returns whether the game answered: without an answer
    nothing changes."""
    db = bot.db
    rnd = await repo.get_round(db, round_id)
    if rnd is None or not rnd["prepared_at"] or is_locked(rnd):
        return False
    lineup = await _lineup_now(bot, rnd)
    if not lineup:
        return False
    report = SendReport()
    async with _lock(("send", round_id)):
        rnd = await repo.get_round(db, round_id)
        if rnd is None or is_locked(rnd):
            return False
        settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
        came_in = await _change_lineup(db, rnd, lineup, settings)
        if came_in is None:
            return True
        color = await guild_color(bot, rnd["guild_id"])
        if send:
            rows = await repo.assignments(db, round_id)
            due = [a for a in rows if a["player_tag"] in came_in and a["delivered_via"] == LATER]
            await _send_drafts(bot, rnd, due, settings, color, report)
    rnd = await repo.get_round(db, round_id) or rnd
    if _pending_notices(rnd):  # else a panel that the leaders deleted would be posted again
        await publish_round(bot, round_id)
    await refresh_panel(bot, round_id)
    if report.undelivered:
        await _post_summary(bot, rnd, settings, color, report)
    return True


async def _look(bot, round_id: int, now: datetime, *, send: bool = True) -> None:
    """``follow_lineup``, whose failure stops nothing: the bases go out to the lineup that's known. When
    it was is kept for ``_rounds_to_look_at``; without an answer it's due again the next minute."""
    looked = _looked.setdefault(asyncio.get_running_loop(), {})
    looked.pop(round_id, None)
    try:
        if await follow_lineup(bot, round_id, send=send):
            looked[round_id] = now if send else now - LOOK_EVERY + LOOK_AGAIN
    except Exception:
        log.exception("Following the lineup of CWL base round %s failed", round_id)


async def _change_lineup(
    db, rnd: Mapping[str, Any], lineup: Sequence[LineupPlayer], settings: repo.CwlBaseSettings
) -> set[str] | None:
    """Save what this lineup changes in the round. Returns who came in, or None when nothing changed."""
    rows = {a["player_tag"]: a for a in await repo.assignments(db, rnd["id"])}
    tags = {p.tag for p in lineup}
    out, staying = [], []
    for tag, a in rows.items():
        if a["status"] != "withdrawn":
            (staying if tag in tags else out).append(a)
    came_in = tags - {a["player_tag"] for a in staying}
    if not (out or came_in):
        return None
    back, new = [], []
    for player in lineup:
        if player.tag in came_in:
            a = rows.get(player.tag)
            if a is not None and _still_theirs(a, {x["base_id"] for x in (*staying, *back)}):
                back.append(a)
            else:
                new.append(player)
    away = {a["base_id"] for tag, a in rows.items() if tag not in tags and a["base_id"] is not None}
    draft = await _draft(db, rnd, new, settings, staying=[*staying, *back], avoid=away)
    picks = list(zip(new, draft.picks, strict=True))
    # A Town Hall that ran out of bases is news, unless a player of it got none before.
    without = {p.town_hall for p, pick in picks if pick.reason == "initial" and pick.base_id is None}
    without -= {a["town_hall"] for a in rows.values() if _got_none(a)}
    now, went_out = _now().isoformat(), rnd["sent_at"] is not None
    async with db.batch():
        for a in out:
            await repo.update_assignment(db, a["id"], **_taken_out(a))
        for a in back:
            await repo.update_assignment(db, a["id"], **_put_back(a, now, went_out=went_out))
        for player, pick in picks:
            await _save_pick(db, rnd["id"], player, pick, send_at=now if went_out else None)
        if without:
            notices = _join_notices(without.union(_pending_notices(rnd)))
            await _update_round(db, rnd["id"], pending_notices=notices)
    return came_in


def _got_none(a: Mapping[str, Any]) -> bool:
    """Whether a player got no base in the round, for lack of fresh ones."""
    return a["reason"] == "initial" and a["base_id"] is None


def _still_theirs(a: Mapping[str, Any], taken: Collection[int | None]) -> bool:
    """Whether a player who is back in the lineup has the base they had: a new one that nobody else in
    the round has by now, or one a leader picked for them. (Whoever kept theirs keeps it by the
    drafting rules.)"""
    if a["base_id"] is None or a["reason"] in KEPT_REASONS:
        return False
    return a["reason"] == "leader" or a["base_id"] not in taken


def _taken_out(a: Mapping[str, Any]) -> dict[str, Any]:
    """The row of a player who isn't in the lineup any more. They keep the base in case they come back,
    and are told only if they'd been given it (and somebody could tell them that)."""
    if a["status"] in GIVEN:
        return {"status": "withdrawn", "delivered_via": LISTED if a["delivered_via"] == LISTED else LATER}
    return {"status": "withdrawn", "delivered_via": None, "sent_at": None}


def _had(a: Mapping[str, Any]) -> str | None:
    """What a withdrawn player's status was while they had their base; None when they never got it."""
    if a["reason"] in KEPT_REASONS:
        return "kept"
    return ("set" if a["set_at"] else "sent") if a["sent_at"] else None


def _put_back(a: Mapping[str, Any], now: str, *, went_out: bool) -> dict[str, Any]:
    """The row of a player who is back in the lineup with the base they had. Told that there's none to
    set (``dm``), they get it again; if they never heard of it, nothing has changed for them."""
    had = _had(a)
    if had and a["delivered_via"] != "dm":
        return _as_before(a, had)
    if had or went_out:
        unset = {"set_at": None, "reminded_at": None}
        return {"status": "draft", "sent_at": now, "delivered_via": LATER, **unset}
    return {"status": "draft"}


def _as_before(a: Mapping[str, Any], had: str) -> dict[str, Any]:
    """The row of a withdrawn player for whom nothing has changed. ``had``: as ``_had`` says."""
    return {"status": had, "delivered_via": LISTED if a["delivered_via"] == LISTED else None}


async def _tell_withdrawn(bot, assignment_id: int) -> None:
    """Tell a player who was given a base that they were taken out of the lineup: by direct message
    only, once. It's marked first, so a crash doesn't repeat it; one that Discord couldn't take is due
    again."""
    db = bot.db
    a = await repo.get_assignment(db, assignment_id)
    if a is None:
        return
    async with _lock(("send", a["round_id"])):
        a = await repo.get_assignment(db, assignment_id)
        rnd = await repo.get_round(db, a["round_id"]) if a is not None else None
        if a is None or rnd is None or is_locked(rnd):
            return
        if a["status"] != "withdrawn" or a["delivered_via"] != LATER:
            return  # back in the lineup meanwhile
        user_id, _ = await _recipient(bot, rnd, a["player_tag"])
        await repo.update_assignment(db, a["id"], delivered_via="dm" if user_id else None)
        if user_id is None:
            return
        who = plain_name(a["player_name"], a["player_tag"])  # they may have several accounts
        text = (
            f"{ICONS['cwl']} **{who}**: you're not in round {rnd['round_no']}'s lineup any more, so "
            "there's no base to set."
        )
        try:
            told = await send_dm(
                bot,
                user_id,
                embed=discord.Embed(description=text, color=await guild_color(bot, rnd["guild_id"])),
                what=f"CWL lineup change of {a['player_tag']}",
                once=f"CWL lineup change {a['id']} {a['sent_at']}",
                until=parse_time(rnd["locks_at"]),
            )
        except NOT_SENT:
            await repo.update_assignment(db, a["id"], delivered_via=LATER)
            raise
        if not told:
            await repo.update_assignment(db, a["id"], delivered_via=None)


# ------------------------------------------------------------------ a leader's changes


PLAYER_GONE = "That player isn't in this round any more."
BASE_GONE = "That base was deleted."


async def refresh_clan_panels(bot, guild_id: int, clan_tag: str) -> None:
    """Redraw the panels of the clan's rounds in this server that haven't locked yet (after its
    settings changed: a panel shows the delivery and when it sends by itself)."""
    await refresh_open_panels(bot, [r["id"] for r in await repo.open_rounds(bot.db, guild_id, clan_tag)])


async def refresh_open_panels(bot, round_ids: Iterable[int]) -> None:
    """Redraw the panels of those of these rounds that haven't locked yet."""
    for round_id in round_ids:
        rnd = await repo.get_round(bot.db, round_id)
        if rnd is not None and not is_locked(rnd):
            await refresh_panel(bot, round_id)


@dataclass(frozen=True)
class BaseChoice:
    """A base a leader can give a player: of their Town Hall, in the CWL pool."""

    id: int
    name: str
    fresh: bool  # as drafting means it: not used nor handed out in an earlier round this season
    current: bool  # the player has it now
    holder: str | None  # another player who has it in this round


async def change_choices(db, rnd: Mapping[str, Any], row: Mapping[str, Any]) -> list[BaseChoice]:
    """The bases a leader can give the player in ``row``: war and CWL layouts of their Town Hall,
    fresh ones first (by the same rule as drafting), then the ones used this season; within
    each, the ones no clanmate has this round first, then by name."""
    guild_id = rnd["guild_id"]
    pool = [b for b in _library(await base_repo.all_bases(db, guild_id)) if b.town_hall == row["town_hall"]]
    used, _, _ = await _freshness(db, guild_id, rnd["clan_tag"], rnd["season_id"], rnd["round_no"])
    holders = {
        a["base_id"]: shown_name(a["player_name"], a["player_tag"])
        for a in await repo.assignments(db, rnd["id"])
        if a["status"] != "withdrawn" and a["base_id"] is not None and a["id"] != row["id"]
    }
    choices = [
        BaseChoice(b.id, b.name, b.id not in used, b.id == row["base_id"], holders.get(b.id)) for b in pool
    ]
    order = base_repo.name_order
    return sorted(choices, key=lambda c: (not c.fresh, c.holder is not None, order(c.name)))


@dataclass(frozen=True)
class BaseChange:
    """What a leader's base change did. ``outcome``: ``same`` (the player had it already),
    ``draft`` (saved, to go out with the round), ``sent`` (sent at once, ``via`` dm, channel, both
    or LISTED), ``undelivered`` (sent at once but it reached nobody: kept as a draft to send again) or
    LATER (Discord couldn't take it: ``tick`` sends it again)."""

    player: str  # as a message shows it
    base: str
    outcome: str
    via: str | None = None


async def change_base(bot, round_id: int, assignment_id: int, base_id: int) -> BaseChange:
    """A leader gives a player another base for the round (``reason`` leader). Before the round
    went out it's saved as a draft. Once it went out (or the player's base did), the player's
    row takes the new base in place and it's sent at once, so their old message's **Base set ✅**
    refuses; whether they had set or been reminded about the old one is cleared. Refused once the
    round has locked."""
    db = bot.db
    async with _lock(("send", round_id)):
        rnd = await repo.get_round(db, round_id)
        a = await repo.get_assignment(db, assignment_id)
        if rnd is None:
            raise ResolveError(ROUND_GONE)
        if a is None or a["round_id"] != round_id or a["status"] == "withdrawn":
            raise ResolveError(PLAYER_GONE)
        if is_locked(rnd):
            raise ResolveError(locked_text(rnd))
        base = await base_repo.get_base(db, base_id)
        if base is None or base["guild_id"] != rnd["guild_id"]:
            raise ResolveError(BASE_GONE)
        player = plain_name(a["player_name"], a["player_tag"])
        if base["town_hall"] != a["town_hall"] or base["type"] not in base_repo.CWL_BASE_TYPES:
            raise ResolveError(
                f"**{escape_markdown(base['name'])}** isn't a TH{a['town_hall']} war or CWL base."
            )
        if a["base_id"] == base_id:
            return BaseChange(player, base["name"], "same")
        pick = {"base_id": base_id, "reason": "leader", "reused": 0}
        if not (rnd["sent_at"] or a["status"] in GIVEN):
            await repo.update_assignment(db, a["id"], **pick, status="draft")
            change = BaseChange(player, base["name"], "draft")
        else:
            # Saved as a draft first, so a send cut short leaves it for leaders to send.
            await repo.update_assignment(db, a["id"], **pick, **UNSENT)
            settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
            color = await guild_color(bot, rnd["guild_id"])
            # The time tells this post from an earlier one: changed back, a base goes out a second time.
            row = {**a, **pick, **UNSENT, "sent_at": _now().isoformat()}
            report = SendReport()
            old = await base_repo.get_base(db, a["base_id"]) if a["base_id"] is not None else None
            why = _changed_text(a, old)
            went = await _send_drafts(bot, rnd, [row], settings, color, report, why=why)
            if report.sent:
                via = LISTED if report.cards else went[a["id"]]  # posted, but it could mention nobody
                change = BaseChange(player, base["name"], "sent", via)
            else:
                change = BaseChange(player, base["name"], LATER if report.held_up else "undelivered")
    await refresh_panel(bot, round_id)
    return change


@dataclass(frozen=True)
class Repicked:
    """A player whose base a re-pick changed (base names; None for no base). ``kept``: nothing
    fresh was left, so their swap is paused and they keep the base they had before this round, as
    drafting does."""

    player: str  # as a message shows it
    old: str | None
    new: str | None
    kept: bool = False


@dataclass
class RepickReport:
    redrafted: int = 0  # bot-picked drafts drafted again
    changes: list[Repicked] = field(default_factory=list)
    without: int = 0  # how many players of the round still have no base


def _withdrawn_bases(rows: Iterable[Mapping[str, Any]]) -> set[int]:
    """What the players who were taken out of the lineup had: they may be put back in."""
    return {a["base_id"] for a in rows if a["status"] == "withdrawn" and a["base_id"] is not None}


def _new_reason(
    a: Mapping[str, Any],
    previous: Mapping[str, int | None],
    town_halls: Mapping[int, int],
    starred: Collection[str],
) -> str:
    """Why a re-pick gives a base to a player whose base, or leader's pick, was deleted or whose swap
    was paused: a swap is said to be due as drafting says it. ``starred``: the players who are swapped
    because their base was 3-starred."""
    if a["status"] in GIVEN or a["reason"] == "deleted":
        return "deleted"
    if a["player_tag"] not in previous:
        return "initial"
    prev = previous[a["player_tag"]]
    if prev is not None and town_halls.get(prev, a["town_hall"]) != a["town_hall"]:
        return "schedule"
    return "three_star" if a["player_tag"] in starred else "schedule"


async def repick_round(bot, round_id: int) -> RepickReport:
    """Draft again the bases the bot picked that haven't gone out (``draft`` rows other than a
    leader's picks), the swaps paused for lack of fresh bases, and those of players whose base was
    deleted, by the drafting rules and with the library and the season's use as they are now. A paused
    swap or a deleted base that gets a base becomes a draft, to go out with the round (or with **Send
    now** once the round went out). A leader's picks and the bases players were sent, set or keep stay
    as they are, and nobody else can be given them; nor anyone's base from before this round. A swap
    left with nothing fresh is paused: the player keeps their earlier base. Refused once the round has
    locked."""
    db = bot.db
    report = RepickReport()
    async with _lock(("send", round_id)):
        rnd = await repo.get_round(db, round_id)
        if rnd is None:
            raise ResolveError(ROUND_GONE)
        if is_locked(rnd):
            raise ResolveError(locked_text(rnd))
        guild_id, clan_tag = rnd["guild_id"], rnd["clan_tag"]
        everybody = await repo.assignments(db, round_id)
        rows = [a for a in everybody if a["status"] != "withdrawn"]
        redo = sorted((a for a in rows if repickable(a)), key=lambda a: a["id"])
        report.redrafted = len(redo)
        if not redo:
            return report
        history = await _earlier_rounds(db, rnd)
        previous = previous_bases(history)
        players = {a["player_tag"] for a in rows}
        redo_ids = {a["id"] for a in redo}
        taken = {a["base_id"] for a in rows if a["id"] not in redo_ids and a["base_id"] is not None}
        taken |= {b for tag, b in previous.items() if tag in players and b is not None}
        library = await base_repo.all_bases(db, guild_id)
        pool = _library(library)
        town_halls = {b["id"]: b["town_hall"] for b in library}
        used, past_uses, last_used = await _freshness(
            db, guild_id, clan_tag, rnd["season_id"], rnd["round_no"]
        )
        settings = await repo.get_settings(db, guild_id, clan_tag)
        since, given, away = held_since(history), _given(rows), given_away(history, players)
        starred = three_starred_players(history) if settings.only_three_starred else set()

        def picks_at(a: Mapping[str, Any]) -> tuple[int, int]:
            if a["status"] in GIVEN:  # what they were sent was deleted
                return 0, 0
            player = LineupPlayer(a["player_tag"], a["player_name"], a["town_hall"])
            return turn(player, previous, town_halls, given, since, away)

        changes: dict[int, tuple[Mapping[str, Any], int | None, bool]] = {}  # their new base, if they keep it
        async with db.batch():
            for a in sorted(redo, key=picks_at):
                base_id, reused = pick_fresh(
                    a["town_hall"],
                    pool,
                    taken=taken,
                    used=used,
                    past_uses=past_uses,
                    last_used=last_used,
                    reuse_when_out=settings.reuse_when_out,
                    avoid=_withdrawn_bases(everybody),
                )
                kept = base_id is None and a["player_tag"] in previous
                if base_id is not None:
                    taken.add(base_id)
                    fields = {"base_id": base_id, "reused": int(reused)}
                    if a["status"] != "draft" or a["reason"] == "leader":
                        reason = _new_reason(a, previous, town_halls, starred)
                        fields |= {"reason": reason, **UNSENT}
                elif a["status"] in GIVEN:  # they were told to swap the base from before this round
                    continue
                elif kept:  # a swap with nothing fresh left is paused: they keep their base
                    base_id = previous.get(a["player_tag"])
                    fields = {"base_id": base_id, "reused": 0, "reason": "paused", "status": "kept"}
                else:  # nor is there one for a new player, or in place of a deleted one
                    fields = {"base_id": None, "reused": 0}
                if all(a[k] == v for k, v in fields.items()):
                    continue
                await repo.update_assignment(db, a["id"], **fields)
                changes[a["id"]] = (a, base_id, kept)
        changed = [changes[a["id"]] for a in redo if a["id"] in changes]
        shown = {b for a, new, _ in changed for b in (a["base_id"], new)}
        names = short_names(library, shown, LIST_NAME_WIDTH)
        report.changes = [
            Repicked(
                plain_name(a["player_name"], a["player_tag"]), names.get(a["base_id"]), names.get(new), kept
            )
            for a, new, kept in changed
        ]
        report.without = count_without_base(await repo.assignments(db, round_id))
    if report.changes:
        await refresh_panel(bot, round_id)
    return report


# ------------------------------------------------------------------ Base set ✅


async def _refuse(interaction: discord.Interaction, text: str) -> None:
    await interaction.response.send_message(embed=fail_embed(text), ephemeral=True)


async def _may_mark_set(
    interaction: discord.Interaction, a: Mapping[str, Any], rnd: Mapping[str, Any]
) -> bool:
    """The player's linked Discord account, or a manager of the server running the round."""
    link = await interaction.client.db.get_link(a["player_tag"])
    if link is not None and link["discord_user_id"] == interaction.user.id:
        return True
    return interaction.guild_id == rnd["guild_id"] and await has_permission(interaction)


async def press_base_set(interaction: discord.Interaction, assignment_id: int, base_id: int) -> None:
    """**Base set ✅** pressed on a base message: the player it's for, or a manager, marks it set
    and the message shows when; anyone else is refused privately. A message whose base was
    replaced since (the assignment now holds another base, or isn't sent any more) is refused
    too, and so is one whose base was deleted, or of a player who isn't in the lineup any more.
    Pressed again, it shows the first time it was set."""
    bot = interaction.client
    db = bot.db
    a = await repo.get_assignment(db, assignment_id)
    rnd = await repo.get_round(db, a["round_id"]) if a is not None else None
    if a is None or rnd is None:
        await _refuse(interaction, ROUND_GONE)
        return
    if not await _may_mark_set(interaction, a, rnd):
        await _refuse(interaction, NOT_YOURS)
        return
    base = await base_repo.get_base(db, base_id)
    if base is not None:  # in one statement, so a base swapped in at the same moment isn't marked
        await db.execute(
            "UPDATE cwl_base_assignments SET status = 'set', set_at = ? "
            "WHERE id = ? AND base_id = ? AND status = 'sent'",
            (_now().isoformat(), assignment_id, base_id),
        )
        a = await repo.get_assignment(db, assignment_id)
    if a is not None and a["status"] == "withdrawn":
        await _refuse(interaction, NOT_PLAYING)
        return
    if base is None and (a is None or a["base_id"] is None or a["status"] not in GIVEN):
        await _refuse(interaction, DELETED)
        return
    if base is None or a is None or a["base_id"] != base_id or a["status"] != "set":
        await _refuse(interaction, REPLACED)
        return
    embed, view, file = assignment_message(
        base,
        a,
        rnd,
        reason_text=reason_text(a, await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])),
        now=_now(),
        color=await guild_color(bot, rnd["guild_id"]),
        image=await load_image(db, base_id),
        set_at=parse_time(a["set_at"]),
    )
    await interaction.response.edit_message(embed=embed, view=view, attachments=[file] if file else [])
    await refresh_panel(bot, rnd["id"])


# ------------------------------------------------------------------ by itself, once a minute


def _auto_send_due(rnd: Mapping[str, Any], minutes: int, now: datetime) -> bool:
    """From its auto-send time (``auto_send_at``: an hour before the lock at the latest) until it
    locks."""
    due = auto_send_at(rnd, minutes)
    return due is not None and due <= now and _before_lock(rnd["locks_at"], now)


def _reminder_due(locks_at: str | None, sent_at: str | None, now: datetime) -> bool:
    """From 4 hours before the lock until it, for a base sent before those 4 hours began (one sent
    since, such as a late 3-star swap, was only just sent)."""
    locks = parse_time(locks_at)
    if locks is None:
        return False
    start = locks - REMIND_BEFORE_LOCK
    sent = parse_time(sent_at)
    return start <= now < locks and (sent is None or sent < start)


async def _rounds_to_send(db, now: datetime) -> list[Mapping[str, Any]]:
    """Rounds of clans with auto-send on whose auto-send time has come, not sent and not locked,
    with a base to send (a round where everyone keeps theirs isn't marked sent)."""
    rows = await db.fetchall(
        "SELECT r.*, s.auto_send_after_minutes FROM cwl_base_rounds r "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND s.auto_send = 1 AND r.sent_at IS NULL AND r.prepared_at IS NOT NULL "
        "AND r.recorded_at IS NULL AND EXISTS (SELECT 1 FROM cwl_base_assignments a "
        "WHERE a.round_id = r.id AND a.status = 'draft' AND a.base_id IS NOT NULL)"
    )
    return [r for r in rows if _auto_send_due(r, r["auto_send_after_minutes"], now)]


async def _rounds_to_look_at(db, looked: Mapping[int, datetime], now: datetime) -> list[int]:
    """Rounds of clans that are on, drafted and not locked, whose lineup is to be looked at now: every
    half hour, every five minutes in the last hour, and before a reminder goes out. ``looked``: when
    each was last."""
    rows = await db.fetchall(
        "SELECT r.* FROM cwl_base_rounds r "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND r.prepared_at IS NOT NULL AND r.recorded_at IS NULL"
    )
    reminded = {a["round_id"] for a in await _rows_to_remind(db, now)}

    def due(rnd: Mapping[str, Any]) -> bool:
        last = looked.get(rnd["id"])
        if last is None or rnd["id"] in reminded:
            return True
        late = not _before_lock(rnd["locks_at"], now + LAST_LOOKS)
        return now - last >= (LAST_LOOKS_EVERY if late else LOOK_EVERY)

    return [r["id"] for r in rows if _before_lock(r["locks_at"], now) and due(r)]


async def _rows_to_tell(db, now: datetime) -> list[Mapping[str, Any]]:
    """Players taken out of a lineup after they were given a base, and not told yet, of clans that are
    on, until the round locks."""
    rows = await db.fetchall(
        "SELECT a.*, r.locks_at FROM cwl_base_assignments a "
        "JOIN cwl_base_rounds r ON r.id = a.round_id "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND r.recorded_at IS NULL AND a.status = 'withdrawn' AND a.delivered_via = ?",
        (LATER,),
    )
    return [a for a in rows if _before_lock(a["locks_at"], now)]


async def _rounds_held_up(db, now: datetime) -> list[Mapping[str, Any]]:
    """Rounds of clans that are on, not locked, with a base left over to send (``LATER``)."""
    rows = await db.fetchall(
        "SELECT r.* FROM cwl_base_rounds r "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND r.recorded_at IS NULL AND EXISTS (SELECT 1 FROM cwl_base_assignments a "
        "WHERE a.round_id = r.id AND a.status = 'draft' AND a.delivered_via = ? AND a.base_id IS NOT NULL)",
        (LATER,),
    )
    return [r for r in rows if _before_lock(r["locks_at"], now)]


async def _rows_to_remind(db, now: datetime) -> list[Mapping[str, Any]]:
    """Bases sent and not marked set, not reminded yet, of clans with reminders on, now due. Nobody can
    message the players on a list, so they aren't reminded: the channel would get the same list again."""
    rows = await db.fetchall(
        "SELECT a.*, r.locks_at, s.delivery FROM cwl_base_assignments a "
        "JOIN cwl_base_rounds r ON r.id = a.round_id "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND s.reminders = 1 AND r.recorded_at IS NULL "
        "AND a.status = 'sent' AND a.reminded_at IS NULL AND a.base_id IS NOT NULL "
        "AND a.delivered_via IS NOT ?",
        (LISTED,),
    )
    return [a for a in rows if _reminder_due(a["locks_at"], a["sent_at"], now)]


async def _claim_reminder(db, assignment_id: int, now: datetime) -> bool:
    """Mark a player reminded, unless they've set their base or were reminded meanwhile."""
    claimed = await db.execute_rowcount(
        "UPDATE cwl_base_assignments SET reminded_at = ? "
        "WHERE id = ? AND status = 'sent' AND reminded_at IS NULL",
        (now.isoformat(), assignment_id),
    )
    return bool(claimed)


async def _remind(bot, assignment_id: int, now: datetime) -> bool:
    """Send the player their base again as their one reminder to set it, by direct message (else in the
    channel), if it's still due once it's this round's turn to send. It's marked reminded first, so a
    crash doesn't repeat it; one that Discord couldn't take is due again. Returns True when a reminder
    went out."""
    db = bot.db
    a = await repo.get_assignment(db, assignment_id)
    if a is None:
        return False
    async with _lock(("send", a["round_id"])):
        now = max(now, _now())  # the given time may be from before waiting for the lock
        a = await repo.get_assignment(db, assignment_id)
        rnd = await repo.get_round(db, a["round_id"]) if a is not None else None
        if a is None or rnd is None or not _reminder_due(rnd["locks_at"], a["sent_at"], now):
            return False
        base = await base_repo.get_base(db, a["base_id"])
        if base is None or not await _claim_reminder(db, assignment_id, now):
            return False
        settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
        color = await guild_color(bot, rnd["guild_id"])
        try:
            via = await _deliver(bot, rnd, a, base, settings, color, SendReport(), now=now, reminder=True)
        except asyncio.CancelledError:  # the bot is stopping
            await repo.update_assignment(db, assignment_id, reminded_at=None)
            raise
        if via == LATER:
            await repo.update_assignment(db, assignment_id, reminded_at=None)
    if via == "none":
        log.info("The CWL base reminder for %s reached nobody", a["player_tag"])
    return via != LATER


async def _pings(bot, rnd: Mapping[str, Any], players: Iterable[Listed]) -> str:
    """Mentions of whoever among these players is in the server, each person once."""
    found = [await _recipient(bot, rnd, p.a["player_tag"]) for p in players]
    users = dict.fromkeys(user_id for user_id, outsider in found if not outsider)
    return " ".join(f"<@{user_id}>" for user_id in users if user_id is not None)


async def _reminded_by_dm(
    bot,
    rnd: Mapping[str, Any],
    player: Listed,
    settings: repo.CwlBaseSettings,
    color: discord.Color,
    now: datetime,
) -> bool:
    """Whether the player got their base again by direct message."""
    only_dm = replace(settings, channel_id=None)
    try:
        via = await _deliver(
            bot, rnd, player.a, player.base, only_dm, color, SendReport(), now=now, reminder=True
        )
    except Exception:  # the others still get theirs
        log.exception("The CWL base reminder for %s failed", player.a["player_tag"])
        return False
    return via == "dm"


async def _remind_in_channel(bot, round_id: int, due: Collection[int], now: datetime) -> None:
    """Remind these players of a round whose bases go to the channel: in one post, which pings them and
    names their bases, after the direct message that each gets as well with delivery "both". As in
    ``_remind`` they're marked first; while Discord can't take the post, whoever got no message is due
    again."""
    db = bot.db
    async with _lock(("send", round_id)):
        now = max(now, _now())  # the given time may be from before waiting for the lock
        rnd = await repo.get_round(db, round_id)
        players = []
        for a in await repo.assignments(db, round_id) if rnd is not None else ():
            if a["id"] in due and _reminder_due(rnd["locks_at"], a["sent_at"], now):
                base = await base_repo.get_base(db, a["base_id"]) if a["base_id"] is not None else None
                if base is not None and await _claim_reminder(db, a["id"], now):
                    players.append(Listed(a, base))
        if not players:
            return
        settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
        color = await guild_color(bot, rnd["guild_id"])
        posts = _list_posts(
            players,
            await _names(db, rnd["guild_id"], players),
            f"{ICONS['time']} **Reminder**: these bases aren't marked as set yet.",
            _deadline(rnd["locks_at"], now, f"{THEN_PRESS} on the post with your base") or "",
            troops=False,
        )
        left = {p.a["id"] for p in players}
        try:
            for p in players if settings.delivery == "both" else ():
                if await _reminded_by_dm(bot, rnd, p, settings, color, now):
                    left.discard(p.a["id"])
            for text, listed in posts:
                pings = await _pings(bot, rnd, listed)
                await send_to_channel(
                    bot,
                    settings.channel_id,
                    content=f"{pings} here's a reminder to set your base for CWL round {rnd['round_no']}."
                    if pings
                    else None,
                    embed=discord.Embed(description=text, color=color),
                    what=f"reminder of CWL base round {round_id} (server {rnd['guild_id']})",
                    once=_list_name("CWL base reminder", listed),
                    until=parse_time(rnd["locks_at"]),
                )
                left.difference_update(p.a["id"] for p in listed)
        except NOT_SENT:
            for assignment_id in left:
                await repo.update_assignment(db, assignment_id, reminded_at=None)
            raise


async def tick(bot, now: datetime) -> None:
    """Run once a minute, from stored times only, so a restart neither skips nor repeats
    anything: look at the lineups again, send each round whose auto-send time has come, tell whoever
    was taken out of a lineup after they got a base, then remind each player who hasn't marked their
    base set, 4 hours before their round locks. What Discord couldn't take is posted and sent again. A
    failure is logged and the rest carry on."""
    db = bot.db
    for round_id in list(_unpublished.get(asyncio.get_running_loop(), ())):
        try:
            await publish_round(bot, round_id)
        except Exception:
            log.exception("Posting the panel of CWL base round %s failed", round_id)
    looked = _looked.setdefault(asyncio.get_running_loop(), {})
    to_look_at = await _rounds_to_look_at(db, looked, now)
    # All at once: a game that doesn't answer holds the rest up once, not for every clan.
    await asyncio.gather(*(_look(bot, round_id, now) for round_id in to_look_at))
    due = [(rnd["id"], True) for rnd in await _rounds_held_up(db, now)]
    due += [(rnd["id"], False) for rnd in await _rounds_to_send(db, now)]
    for round_id, held_up in due:
        try:
            await send_round(bot, round_id, by=None, held_up=held_up)
        except Exception:
            log.exception("Auto-sending CWL base round %s failed", round_id)
    for a in await _rows_to_tell(db, now):
        try:
            await _tell_withdrawn(bot, a["id"])
        except Undelivered:
            pass  # next minute again
        except Exception:
            log.exception("Telling %s about the lineup failed", a["player_tag"])
    in_channel: dict[int, set[int]] = {}
    for a in await _rows_to_remind(db, now):
        if a["delivery"] != "dm":
            in_channel.setdefault(a["round_id"], set()).add(a["id"])
            continue
        try:
            await _remind(bot, a["id"], now)
        except Exception:
            log.exception("The CWL base reminder for assignment %s failed", a["id"])
    for round_id, due_ids in in_channel.items():
        try:
            await _remind_in_channel(bot, round_id, due_ids, now)
        except Undelivered:
            pass  # next minute again
        except Exception:
            log.exception("The reminders of CWL base round %s failed", round_id)


# ------------------------------------------------------------------ 3-star swaps


def _is_cwl_round(war: Mapping[str, Any]) -> bool:
    return war.get("war_type") == "cwl" and bool(war.get("cwl_season")) and bool(war.get("cwl_round"))


async def _assignment(db, round_id: int, player_tag: str) -> Mapping[str, Any] | None:
    return next((a for a in await repo.assignments(db, round_id) if a["player_tag"] == player_tag), None)


async def on_three_star(bot, war: Mapping[str, Any], attack: Mapping[str, Any], now: datetime) -> bool:
    """An attack in a CWL war (``war`` and ``attack`` are ``wars`` and ``war_attacks`` rows). When
    it 3-starred one of our players in round N and the clan swaps only 3-starred players, it's
    marked on their round-N row. Then, if round N+1 is a swap round, is drafted, still has them
    keeping that base and hasn't locked, they get a fresh base in place and it's sent at once (no
    leader step); with no fresh base left the swap is paused (a re-pick retries it) and the
    channel is told, once for each Town Hall. Returns True when their base was swapped. A round N+1
    not drafted yet reads the mark when it is; after its lock nothing is sent."""
    if not _is_cwl_round(war) or attack.get("stars") != 3:
        return False
    db = bot.db
    clan_tag, season, round_no = war["clan_tag"], war["cwl_season"], war["cwl_round"]
    guild_id = await repo.enabled_guild_for(db, clan_tag)
    if guild_id is None:
        return False
    settings = await repo.get_settings(db, guild_id, clan_tag)
    if not settings.only_three_starred:
        return False
    # Under the drafting lock, round N+1 is either drafted already or drafted after the mark.
    async with _lock(("prepare", clan_tag)):
        rnd = await repo.round_for(db, guild_id, clan_tag, season, round_no)
        hit = await _assignment(db, rnd["id"], attack.get("defender_tag")) if rnd else None
        if hit is None:
            return False  # the defender isn't one of our round-N players
        await repo.update_assignment(db, hit["id"], three_starred=1)
        if not is_swap_round(round_no + 1, settings.swap_every):
            return False  # remembered for the next swap round
        nxt = await repo.round_for(db, guild_id, clan_tag, season, round_no + 1)
    if nxt is None:
        return False  # round N+1's drafting swaps them
    async with _lock(("send", nxt["id"])):
        return await _three_star_swap(bot, nxt, hit["player_tag"], settings, now)


async def _three_star_swap(
    bot,
    rnd: Mapping[str, Any],
    player_tag: str,
    settings: repo.CwlBaseSettings,
    now: datetime,
) -> bool:
    """Give a 3-starred player a fresh base for ``rnd`` in place of the one they'd keep, and send
    it. One that reaches nobody stays a draft for leaders to send again, and the channel is told.
    With no fresh base left the swap is paused (they keep theirs, and Re-pick retries it), and the
    channel is told unless it knows that this Town Hall is out of them."""
    # The caller's time may be from before waiting for the locks (other sends for this round).
    now = max(now, _now())
    db = bot.db
    rows = await repo.assignments(db, rnd["id"])
    row = next((a for a in rows if a["player_tag"] == player_tag), None)
    # Only a player keeping the base that was 3-starred: a draft, sent or set row already gives
    # them another one (a second 3-star on the same base changes nothing).
    if row is None or row["status"] != "kept":
        return False
    locks = parse_time(rnd["locks_at"])
    if locks is None or now >= locks:
        return False  # locked: the base can't be changed any more
    guild_id, clan_tag = rnd["guild_id"], rnd["clan_tag"]
    used, past_uses, last_used = await _freshness(db, guild_id, clan_tag, rnd["season_id"], rnd["round_no"])
    base_id, reused = pick_fresh(
        row["town_hall"],
        _library(await base_repo.all_bases(db, guild_id)),
        taken={a["base_id"] for a in rows if a["status"] != "withdrawn" and a["base_id"] is not None},
        used=used,
        past_uses=past_uses,
        last_used=last_used,
        reuse_when_out=settings.reuse_when_out,
        avoid=_withdrawn_bases(rows),
    )
    base = await base_repo.get_base(db, base_id) if base_id is not None else None
    if base is None:  # nothing fresh left: paused, and the 3-star still counts at the next swap
        if row_state(row) in ("none", "paused"):
            return False
        known = {a["town_hall"] for a in rows if a["reason"] == "paused" or _got_none(a)}
        await repo.update_assignment(db, row["id"], reason="paused")
        await refresh_panel(bot, rnd["id"])
        if row["town_hall"] not in known:
            rnd = await repo.get_round(db, rnd["id"]) or rnd
            notices = _join_notices({row["town_hall"], *_pending_notices(rnd)})
            await _update_round(db, rnd["id"], pending_notices=notices)
            await publish_round(bot, rnd["id"])
        return False
    swap = {"base_id": base_id, "reason": "three_star", "reused": int(reused)}
    # Saved as a draft first, so a send cut short leaves it for leaders to send. Recording use
    # waits for this round's send lock, so it never sees the row half-way.
    await repo.update_assignment(db, row["id"], **swap, status="draft")
    report, color = SendReport(), await guild_color(bot, guild_id)
    await _send_drafts(bot, rnd, [{**row, **swap}], settings, color, report, now=now)
    await refresh_panel(bot, rnd["id"])
    if report.undelivered:
        await _post_summary(bot, rnd, settings, color, report)
    return True


# ------------------------------------------------------------------ recording use


async def record_round_usage(bot, war: Mapping[str, Any]) -> int:
    """A CWL round's battle day started (``war`` is its ``wars`` row): every base held in it
    (``sent``, ``set`` or ``kept``, and known) by a player of its stored lineup becomes a usage for
    the clan, in the server that drafted the round, even if the clan was turned off since, and its
    panel is redrawn locked. A round is recorded once. Returns the number of usages added."""
    if not _is_cwl_round(war) or war.get("state") not in ("inWar", "warEnded"):
        return 0
    rows = await bot.db.fetchall(
        "SELECT * FROM cwl_base_rounds WHERE clan_tag = ? AND season_id = ? AND round_no = ? "
        "AND recorded_at IS NULL",
        (war["clan_tag"], war["cwl_season"], war["cwl_round"]),
    )
    members = await war_repo.war_members(bot.db, war["id"], opponent=False) if war.get("id") else []
    playing = {m["player_tag"] for m in members}
    return sum([await _record_round(bot, rnd, playing) for rnd in rows])


async def _record_round(bot, rnd: Mapping[str, Any], playing: Collection[str]) -> int:
    """``playing``: the round's stored lineup (empty: not known, so everybody counts)."""
    db = bot.db
    # Under the round's send lock: never in the middle of sending its bases or a 3-star swap.
    async with _lock(("send", rnd["id"])), db.batch():
        claimed = await db.execute_rowcount(
            "UPDATE cwl_base_rounds SET recorded_at = ? WHERE id = ? AND recorded_at IS NULL",
            (_now().isoformat(), rnd["id"]),
        )
        if not claimed:
            return 0  # recorded already
        for a in await repo.assignments(db, rnd["id"]) if playing else ():
            # Swapped so late that ``follow_lineup`` never saw it.
            if a["player_tag"] not in playing:
                await repo.update_assignment(db, a["id"], status="withdrawn")
            elif a["status"] == "withdrawn" and (had := _had(a)):
                await repo.update_assignment(db, a["id"], **_as_before(a, had))
        rows = await repo.assignments(db, rnd["id"])
        held = [a for a in rows if a["status"] in HELD and a["base_id"] is not None]
        for a in held:
            await base_repo.record_usage(
                db, a["base_id"], rnd["season_id"], rnd["round_no"], a["player_tag"], clan_tag=rnd["clan_tag"]
            )
    await refresh_panel(bot, rnd["id"])  # its buttons grey out, but for Settings
    return len(held)


# ------------------------------------------------------------------ turning it on


async def enable_clan(bot, guild_id: int, clan_tag: str, by: int) -> str | None:
    """Turn CWL base layouts on for a clan in this server, and draft the round in preparation
    now, if there is one (mid-season: everyone keeps their unknown base). Returns why it was
    refused (the clan isn't linked to this server any more, another server runs it for the clan,
    or no channel is set for its messages), else None."""
    db = bot.db
    if clan_tag not in await db.get_guild_clans(guild_id):
        return NOT_LINKED  # e.g. a settings view left open while the clan was removed
    owner = await repo.enabled_guild_for(db, clan_tag)
    if owner is not None and owner != guild_id:
        return ALREADY_MANAGED
    settings = await repo.get_settings(db, guild_id, clan_tag)
    if not settings.channel_id:
        return NEEDS_CHANNEL
    if not settings.enabled:
        await repo.save_settings(db, guild_id, clan_tag, replace(settings, enabled=True), by)
        if await repo.enabled_guild_for(db, clan_tag) != guild_id:  # another server got there first
            await repo.save_settings(db, guild_id, clan_tag, settings, by)
            return ALREADY_MANAGED
        await refresh_clan_panels(bot, guild_id, clan_tag)  # they said it was turned off
    collector = getattr(bot, "collector", None)
    event = await collector.fetch_cwl_preparation(clan_tag) if collector is not None else None
    if event is not None:
        await prepare_round(bot, event)
    return None
