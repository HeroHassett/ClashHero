"""CWL base layouts, run for a clan: when a round's preparation starts, draft every lineup
player's base and post the round panel for leaders; later send each player their base (DM,
channel or both, falling back to the channel), by a leader or by itself after a delay; mark it
set when the player presses **Base set ✅**, and remind them once 4 hours before the lock if they
haven't; swap a 3-starred player's next-round base at once; record every base held in a round as
used when its battle day starts; let leaders change a player's base, draft the round again and
send it from the panel until the round locks; and turn the feature on for a clan."""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.utils import escape_markdown

from clashhero.cogs._base_views import (
    BaseSetButton,
    auto_send_at,
    parse_time,
    round_locked,
    round_panel_message,
)
from clashhero.cogs._war_embeds import plural
from clashhero.cogs.bases import copy_button, image_file, load_image, render_base_card
from clashhero.constants import DEFAULT_EMBED_COLOR
from clashhero.events import CWLRoundPrepared
from clashhero.repos import bases as base_repo
from clashhero.repos import cwl_bases as repo
from clashhero.repos.base_rounds import (
    UNKNOWN,
    Draft,
    LibraryBase,
    LineupPlayer,
    draft_round,
    is_swap_round,
    pick_fresh,
)
from clashhero.services.outbox import (
    FAILURES,
    Undelivered,
    is_member,
    not_updated,
    send_dm,
    send_to_channel,
)
from clashhero.utils.checks import has_permission
from clashhero.utils.fmt import guild_color, ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import ICONS, SEP, fail_embed

log = logging.getLogger(__name__)

ALREADY_MANAGED = "Already managed in another server."
NEEDS_CHANNEL = "Pick a channel for base messages first."
NOT_LINKED = "This clan isn't linked to this server any more. Link it again with `/setup clan`."
NOT_YOURS = "Only the player this base is for, or a manager, can mark it set."
REPLACED = "This base was replaced; use your newer message."
ROUND_GONE = "This round's bases were deleted."
HELD = ("sent", "set", "kept")  # a base the player was given or kept
GIVEN = ("sent", "set")  # a new base the player was given
# ``delivered_via`` of a draft that Discord couldn't take: ``tick`` sends it again. Its ``sent_at`` is
# only part of the post's name then, so that Discord knows it again.
LATER = "later"
KEPT_REASONS = ("kept", "unknown", "paused")  # drafted as ``kept``: paused is a swap with nothing fresh
WARN_BEFORE_LOCK = timedelta(minutes=30)
REMIND_BEFORE_LOCK = timedelta(hours=4)
NOT_RECORDED_YET = "9999"  # sorts after every recorded ``used_at`` time
REASON_TEXTS = {
    "initial": "Your base for this CWL.",
    "schedule": "Time to swap: here's a fresh base.",
    "three_star": "Your base was 3-starred, so here's a fresh one.",
    "leader": "Your leader picked this base for you.",
}

# One lock per clan (drafting) or round (sending), per event loop (tests run several loops), so
# the same round announced twice at once, or sent twice at once, is handled once.
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[object, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


# Per event loop too: rounds with a panel or a notice that Discord couldn't take, for ``tick`` to post
# (after a restart the collector announces the round again).
_unpublished: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, set[int]] = weakref.WeakKeyDictionary()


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


def previous_bases(history: Sequence[Mapping[str, Any]]) -> dict[str, int | None]:
    """Each player's base as of their latest round this season: the one they were sent or kept
    (UNKNOWN when it isn't known). Unsent drafts and withdrawn bases don't count."""
    previous: dict[str, int | None] = {}
    for r in history:  # in round order, so a later round wins
        if r["status"] in HELD:
            previous[r["player_tag"]] = r["base_id"]  # None (UNKNOWN) for an unknown base
    return previous


def three_starred_players(history: Sequence[Mapping[str, Any]]) -> set[str]:
    """Players whose current base conceded 3 stars: on any round since they were last given a
    new base (a 3-star on a base they've swapped away from doesn't count)."""
    given: dict[str, int] = {}
    for r in history:
        if r["status"] in GIVEN:
            given[r["player_tag"]] = r["round_no"]
    return {
        r["player_tag"]
        for r in history
        if r["three_starred"] and r["round_no"] >= given.get(r["player_tag"], 0)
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


async def _draft(
    db, guild_id: int, event: CWLRoundPrepared, lineup: Sequence[LineupPlayer], settings: repo.CwlBaseSettings
) -> Draft:
    history = [
        r
        for r in await repo.season_history(db, guild_id, event.clan_tag, event.season)
        if r["round_no"] < event.round_no
    ]
    # Turned on mid-season: nobody's base is known, and nobody is swapped this round.
    mid_season = not history and event.round_no > 1
    library = await base_repo.all_bases(db, guild_id)
    used, past_uses, last_used = await _freshness(db, guild_id, event.clan_tag, event.season, event.round_no)
    return draft_round(
        lineup,
        round_no=event.round_no,
        previous={p.tag: UNKNOWN for p in lineup} if mid_season else previous_bases(history),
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
    )


def add_bases_text(town_hall: int) -> str:
    """What leaders do about a swap paused for lack of fresh bases."""
    return f"Add TH{town_hall} war or CWL bases to the library, then press **Re-pick** on the round panel."


def out_of_fresh_text(town_hall: int, without_base: int) -> str:
    th = f"TH{town_hall}"
    text = f"No fresh {th} bases left; {th} swaps are paused."
    if without_base:
        text += f" {plural(without_base, f'{th} player')} got no base this round."
    return f"{text} {add_bases_text(town_hall)}"


async def prepare_round(bot, event: CWLRoundPrepared) -> int | None:
    """Draft the round's bases (kept, unknown and paused bases as ``kept``, fresh picks as ``draft``),
    then post the round panel and one notice per Town Hall that ran out of fresh bases. Returns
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
            await _draft_round(db, rnd["id"], guild_id, event)
        await publish_round(bot, rnd["id"])
    return rnd["id"]


async def _draft_round(db, round_id: int, guild_id: int, event: CWLRoundPrepared) -> None:
    """Draft and save the round, with the Town Halls whose out-of-fresh notice is to be posted."""
    settings = await repo.get_settings(db, guild_id, event.clan_tag)
    lineup = [LineupPlayer(tag, name, th) for tag, name, th in event.lineup]
    draft = await _draft(db, guild_id, event, lineup, settings)
    players = {p.tag: p for p in lineup}
    async with db.batch():
        for pick in draft.picks:
            p = players[pick.player_tag]
            await repo.save_assignment(
                db,
                round_id,
                p.tag,
                player_name=p.name,
                town_hall=p.town_hall,
                base_id=pick.base_id,
                reason=pick.reason,
                status="kept" if pick.reason in KEPT_REASONS else "draft",
                reused=int(pick.reused),
            )
        await _update_round(
            db,
            round_id,
            prepared_at=_now().isoformat(),
            pending_notices=",".join(str(th) for th in sorted(draft.out_of_fresh, reverse=True)) or None,
        )


async def publish_round(bot, round_id: int) -> None:
    """Post what a drafted round still owes the clan's channel: its panel (unless it has one) and
    the out-of-fresh notices not posted yet. Whatever fails to post is tried again next time, and
    within a minute when it was Discord's fault."""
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
    pending = [int(th) for th in (rnd["pending_notices"] or "").split(",") if th]
    if not pending:
        return
    without = Counter(  # new players who got no base at all
        a["town_hall"]
        for a in await repo.assignments(db, round_id)
        if a["status"] == "draft" and a["base_id"] is None
    )
    color = await guild_color(bot, rnd["guild_id"])
    left = []
    for th in pending:
        notice = discord.Embed(
            description=f"{ICONS['warning']} {out_of_fresh_text(th, without[th])}", color=color
        )
        once = f"cwl round {round_id} out of TH{th}"
        try:
            posted = await send_to_channel(bot, settings.channel_id, embed=notice, once=once)
        except Undelivered:
            posted = None
            unpublished.add(round_id)
        if posted is None:
            left.append(th)
    await _update_round(db, round_id, pending_notices=",".join(map(str, left)) or None)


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


def reason_text(assignment: Mapping[str, Any]) -> str:
    """Why the player gets this base, for their message."""
    text = REASON_TEXTS.get(assignment["reason"], "Your base for this round.")
    if assignment["reused"]:
        text += " No fresh bases were left, so it was used earlier this season."
    return text


def reminder_text() -> str:
    """The line on a player's reminder, in place of why they got the base."""
    return (
        f"{ICONS['time']} **Reminder**: set this base in the game before the round locks, "
        "then press **Base set ✅**."
    )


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


def _deadline(locks_at: str | None, now: datetime) -> str | None:
    locks = parse_time(locks_at)
    if locks is None:
        return None
    if now >= locks:
        return f"{ICONS['warning']} **Too late**: this round's bases locked {ts(locks, 'R')}."
    text = f"{ICONS['lock']} Set it before {ts(locks, 'f')} ({ts(locks, 'R')})"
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
) -> tuple[discord.Embed, discord.ui.View, discord.File | None]:
    """A player's base for a round: the base card with whose it is, why, and the deadline (a
    warning under 30 minutes, "too late" after it), a **Copy base** button and **Base set ✅**.
    ``image``: the stored screenshot, attached as a new file each time. ``set_at``: when the player
    marked it set, shown in place of the deadline (and the button is done with)."""
    card = render_base_card(
        base, color or discord.Color(DEFAULT_EMBED_COLOR), image_name=image[0] if image else None
    )
    who = escape_markdown(assignment["player_name"] or assignment["player_tag"])
    head = f"{ICONS['cwl']} **CWL round {round_row['round_no']}**{SEP}base for **{who}**"
    if set_at is not None:
        status = f"**Set {ICONS['done']}** {ts(set_at, 'f')}"
    else:
        status = _deadline(round_row["locks_at"], now)
    card.description = "\n".join(x for x in (head, card.description, reason_text, status) if x)
    view = discord.ui.View(timeout=None)
    if (copy := copy_button(base)) is not None:  # as on base cards and posts
        view.add_item(copy)
    view.add_item(BaseSetButton(assignment["id"], base["id"], disabled=set_at is not None))
    return card, view, image_file(image)


@dataclass
class SendReport:
    """Player names by outcome. ``unlinked`` and ``outsiders`` are facts about the player; the
    others say where their base went."""

    sent: int = 0
    dm_failed: list[str] = field(default_factory=list)  # DM failed, pinged in the channel instead
    unlinked: list[str] = field(default_factory=list)  # no linked Discord account
    outsiders: list[str] = field(default_factory=list)  # linked to someone who isn't in this server
    undelivered: list[str] = field(default_factory=list)  # reached nobody: still to send (draft)
    held_up: list[str] = field(default_factory=list)  # Discord couldn't take it: sent again by itself
    locked: bool = False  # nothing was sent: the round had locked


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
        return f"**{escape_markdown(name)}**, here's {what} ({why})."
    if dm_failed:
        return f"<@{user_id}> I couldn't DM you, so here's {what}."
    return f"<@{user_id}> here's {what}."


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
) -> str:
    """Send one player their base per the delivery setting; returns how it went out (dm,
    channel, both, none or LATER). A failed DM, or a player with no linked account in this server,
    goes to the channel; "none" means it reached nobody, LATER that Discord couldn't take it now.
    ``now`` (default: the clock) sets the deadline line. ``reminder``: the base again, as their
    reminder to set it."""
    name = a["player_name"] or a["player_tag"]
    link = await bot.db.get_link(a["player_tag"])
    user_id = link["discord_user_id"] if link else None
    # Anyone, an opponent too, can link an account nobody has linked yet: only a member of this
    # server, or someone who proved the account is theirs, gets to see its base.
    outsider = (
        user_id is not None
        and not link["verified"]
        and not await is_member(bot.get_guild(rnd["guild_id"]), user_id)
    )
    if outsider:
        user_id = None
    image = await load_image(bot.db, base["id"])
    text = reminder_text() if reminder else reason_text(a)
    now = now or _now()

    def message() -> tuple[discord.Embed, discord.ui.View, discord.File | None]:
        return assignment_message(base, a, rnd, reason_text=text, now=now, color=color, image=image)

    what = "CWL base reminder" if reminder else "CWL base"
    post = {
        "what": f"{what} of {a['player_tag']}",
        "once": f"{what} {a['id']} {base['id']} {a['sent_at'] or ''}",
        "until": parse_time(rnd["locks_at"]),
    }
    dm = dm_failed = held_up = False
    if outsider:
        report.outsiders.append(name)
    elif user_id is None:
        report.unlinked.append(name)
    elif settings.delivery in ("dm", "both"):
        embed, view, file = message()
        try:
            dm = await send_dm(bot, user_id, embed=embed, view=view, file=file, **post)
            dm_failed = not dm
        except Undelivered:
            held_up = True
    posted = False
    if settings.channel_id and (settings.delivery in ("channel", "both") or not (dm or held_up)):
        embed, view, file = message()
        content = _channel_text(
            name, user_id, rnd["round_no"], dm_failed=dm_failed, outsider=outsider, reminder=reminder
        )
        try:
            msg = await send_to_channel(
                bot, settings.channel_id, content=content, embed=embed, view=view, file=file, **post
            )
            posted = msg is not None
        except Undelivered:
            held_up = True
    if dm_failed and posted:
        report.dm_failed.append(name)
    if not (dm or posted):
        (report.held_up if held_up else report.undelivered).append(name)
        return LATER if held_up else "none"
    return "both" if dm and posted else "dm" if dm else "channel"


async def _save_delivery(db, a: Mapping[str, Any], via: str, now: datetime) -> bool:
    """Record what ``_deliver`` did with a drafted base. False when it reached nobody: it stays a
    draft, to send again (``tick`` does that for LATER, as the same post)."""
    if via == LATER:
        await repo.update_assignment(db, a["id"], delivered_via=via, sent_at=a["sent_at"])
    elif via == "none":
        await repo.update_assignment(db, a["id"], delivered_via=None)
    else:
        await repo.update_assignment(db, a["id"], status="sent", sent_at=now.isoformat(), delivered_via=via)
    return via not in ("none", LATER)


def send_summary(rnd: Mapping[str, Any], report: SendReport, by: int | None) -> str:
    """What a send did, posted in the clan's channel (and the leader's reply to **Send now**)."""
    sender = f"by <@{by}>" if by else "automatically"
    round_no = rnd["round_no"]
    if report.sent:
        head = f"📨 Round **{round_no}** bases sent to {plural(report.sent, 'player')}"
    else:
        head = f"{ICONS['warning']} Round **{round_no}** bases couldn't be sent"
    lines = [head + SEP + sender]
    if report.dm_failed:
        names = ", ".join(escape_markdown(n) for n in report.dm_failed)
        lines.append(f"{ICONS['warning']} Couldn't DM (pinged here instead): {names}")
    if report.unlinked:
        names = ", ".join(escape_markdown(n) for n in report.unlinked)
        lines.append(
            f"{ICONS['warning']} Not linked to Discord: {names}. Tell them their base, "
            "or ask them to link with `/link create`."
        )
    if report.outsiders:
        names = ", ".join(escape_markdown(n) for n in report.outsiders)
        lines.append(
            f"{ICONS['warning']} Linked to someone who isn't in this server, so not sent to them: {names}. "
            "Tell them their base; if the link is wrong, they can take it back with `/verify`."
        )
    if report.undelivered:
        names = ", ".join(escape_markdown(n) for n in report.undelivered)
        lines.append(
            f"{ICONS['warning']} Still to send (no DM and no post here): {names}. Check that I can "
            "post here with Embed Links and Attach Files, then send again."
        )
    if report.held_up:
        names = ", ".join(escape_markdown(n) for n in report.held_up)
        lines.append(
            f"{ICONS['time']} Discord can't take these right now, so I keep trying until the round "
            f"locks: {names}."
        )
    return "\n".join(lines)


async def send_round(bot, round_id: int, *, by: int | None, held_up: bool = False) -> SendReport:
    """Send every drafted base (``kept`` ones never) and mark each ``sent`` as it goes out; one
    that reached nobody stays a draft and is reported as undelivered. Then mark the round sent,
    update its panel and post a summary in the clan's channel. Nothing is sent once the round has
    locked, as it is when this send gets its turn (``report.locked``). ``by``: the leader who sent
    it, which sends whatever drafts are left even after an earlier send, or None when it goes by
    itself, which only sends a round not sent yet (a leader may have sent it meanwhile).
    ``held_up``: send only the bases that Discord couldn't take before, whether or not the rest of
    the round has gone out."""
    db = bot.db
    report = SendReport()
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
        for a in await repo.assignments(db, round_id):
            if a["status"] != "draft" or a["base_id"] is None:
                continue
            if held_up and a["delivered_via"] != LATER:
                continue
            base = await base_repo.get_base(db, a["base_id"])
            if base is None:
                continue
            via = await _deliver(bot, rnd, a, base, settings, color, report)
            report.sent += await _save_delivery(db, a, via, _now())
        if not held_up:
            await db.execute(
                "UPDATE cwl_base_rounds SET sent_at = COALESCE(sent_at, ?) WHERE id = ?",
                (_now().isoformat(), round_id),
            )
    await refresh_panel(bot, round_id)
    if settings.channel_id and (report.sent or report.undelivered):
        summary = discord.Embed(description=send_summary(rnd, report, by), color=color)
        await send_to_channel(bot, settings.channel_id, embed=summary)
    return report


# ------------------------------------------------------------------ a leader's changes


PLAYER_GONE = "That player isn't in this round any more."
BASE_GONE = "That base was deleted."


async def refresh_clan_panels(bot, guild_id: int, clan_tag: str) -> None:
    """Redraw the panels of the clan's rounds in this server that haven't locked yet (after its
    settings changed: a panel shows the delivery and when it sends by itself)."""
    for rnd in await repo.open_rounds(bot.db, guild_id, clan_tag):
        if rnd["panel_message_id"] and not is_locked(rnd):
            await refresh_panel(bot, rnd["id"])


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
        a["base_id"]: a["player_name"] or a["player_tag"]
        for a in await repo.assignments(db, rnd["id"])
        if a["status"] != "withdrawn" and a["base_id"] is not None and a["id"] != row["id"]
    }
    choices = [
        BaseChoice(b.id, b.name, b.id not in used, b.id == row["base_id"], holders.get(b.id)) for b in pool
    ]
    return sorted(choices, key=lambda c: (not c.fresh, c.holder is not None, c.name.lower(), c.id))


@dataclass(frozen=True)
class BaseChange:
    """What a leader's base change did. ``outcome``: ``same`` (the player had it already),
    ``draft`` (saved, to go out with the round), ``sent`` (sent at once, ``via`` dm, channel or
    both), ``undelivered`` (sent at once but it reached nobody: kept as a draft to send again) or
    LATER (Discord couldn't take it: ``tick`` sends it again)."""

    player: str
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
        player = a["player_name"] or a["player_tag"]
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
            unsent = {
                "status": "draft",
                "sent_at": None,
                "set_at": None,
                "reminded_at": None,
                "delivered_via": None,
            }
            await repo.update_assignment(db, a["id"], **pick, **unsent)
            settings = await repo.get_settings(db, rnd["guild_id"], rnd["clan_tag"])
            color = await guild_color(bot, rnd["guild_id"])
            now = _now()
            # The time tells this post from an earlier one: changed back, a base goes out a second time.
            row = {**a, **pick, **unsent, "sent_at": now.isoformat()}
            via = await _deliver(bot, rnd, row, base, settings, color, SendReport(), now=now)
            if await _save_delivery(db, row, via, _now()):
                change = BaseChange(player, base["name"], "sent", via)
            else:
                change = BaseChange(player, base["name"], LATER if via == LATER else "undelivered")
    await refresh_panel(bot, round_id)
    return change


@dataclass(frozen=True)
class Repicked:
    """A player whose base a re-pick changed (base names; None for no base). ``kept``: nothing
    fresh was left, so their swap is paused and they keep the base they had before this round, as
    drafting does."""

    player: str
    old: str | None
    new: str | None
    kept: bool = False


@dataclass
class RepickReport:
    redrafted: int = 0  # bot-picked drafts drafted again
    changes: list[Repicked] = field(default_factory=list)


def _repickable(a: Mapping[str, Any]) -> bool:
    """A base the bot picked that hasn't gone out (not a leader's pick), or a swap paused because
    no fresh base was left."""
    if a["status"] == "draft":
        return a["reason"] != "leader"
    return a["status"] == "kept" and a["reason"] == "paused"


def _swap_reason(
    a: Mapping[str, Any], previous: Mapping[str, int | None], town_halls: Mapping[int, int], three_star: bool
) -> str:
    """Why a paused swap was due, as drafting says it: a new Town Hall, else the clan's swaps."""
    prev = previous.get(a["player_tag"])
    if prev is not None and town_halls.get(prev, a["town_hall"]) != a["town_hall"]:
        return "schedule"
    return "three_star" if three_star else "schedule"


async def repick_round(bot, round_id: int) -> RepickReport:
    """Draft again the bases the bot picked that haven't gone out (``draft`` rows other than a
    leader's picks) and the swaps paused for lack of fresh bases, by the drafting rules and with
    the library and the season's use as they are now, in the order they were first drafted. A
    paused swap that gets a base becomes a draft, to go out with the round (or with **Send now**
    once the round went out). A leader's picks and the bases players were sent, set or keep stay as
    they are, and nobody else can be given them; nor anyone's base from before this round. A swap
    left with nothing fresh is paused: the player keeps their earlier base. Refused once the round
    has locked."""
    db = bot.db
    report = RepickReport()
    async with _lock(("send", round_id)):
        rnd = await repo.get_round(db, round_id)
        if rnd is None:
            raise ResolveError(ROUND_GONE)
        if is_locked(rnd):
            raise ResolveError(locked_text(rnd))
        guild_id, clan_tag = rnd["guild_id"], rnd["clan_tag"]
        rows = [a for a in await repo.assignments(db, round_id) if a["status"] != "withdrawn"]
        redo = sorted((a for a in rows if _repickable(a)), key=lambda a: a["id"])
        report.redrafted = len(redo)
        if not redo:
            return report
        history = [
            r
            for r in await repo.season_history(db, guild_id, clan_tag, rnd["season_id"])
            if r["round_no"] < rnd["round_no"]
        ]
        previous = previous_bases(history)
        players = {a["player_tag"] for a in rows}
        redo_ids = {a["id"] for a in redo}
        taken = {a["base_id"] for a in rows if a["id"] not in redo_ids and a["base_id"] is not None}
        taken |= {b for tag, b in previous.items() if tag in players and b is not None}
        library = await base_repo.all_bases(db, guild_id)
        names, pool = {b["id"]: b["name"] for b in library}, _library(library)
        town_halls = {b["id"]: b["town_hall"] for b in library}
        used, past_uses, last_used = await _freshness(
            db, guild_id, clan_tag, rnd["season_id"], rnd["round_no"]
        )
        settings = await repo.get_settings(db, guild_id, clan_tag)
        async with db.batch():
            for a in redo:
                base_id, reused = pick_fresh(
                    a["town_hall"],
                    pool,
                    taken=taken,
                    used=used,
                    past_uses=past_uses,
                    last_used=last_used,
                    reuse_when_out=settings.reuse_when_out,
                )
                kept = base_id is None and a["reason"] != "initial"
                if base_id is not None:
                    taken.add(base_id)
                    fields = {"base_id": base_id, "reused": int(reused)}
                    if a["status"] == "kept":  # a paused swap goes ahead, to send with the round
                        reason = _swap_reason(a, previous, town_halls, settings.only_three_starred)
                        fields |= {"reason": reason, "status": "draft"}
                elif kept:  # a swap with nothing fresh left is paused: they keep their base
                    base_id = previous.get(a["player_tag"])
                    fields = {"base_id": base_id, "reused": 0, "reason": "paused", "status": "kept"}
                else:  # a new player with nothing fresh left gets no base
                    fields = {"base_id": None, "reused": 0}
                if all(a[k] == v for k, v in fields.items()):
                    continue
                await repo.update_assignment(db, a["id"], **fields)
                report.changes.append(
                    Repicked(
                        a["player_name"] or a["player_tag"], names.get(a["base_id"]), names.get(base_id), kept
                    )
                )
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
    too. Pressed again, it shows the first time it was set."""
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
    if base is None or a is None or a["base_id"] != base_id or a["status"] != "set":
        await _refuse(interaction, REPLACED)
        return
    embed, view, file = assignment_message(
        base,
        a,
        rnd,
        reason_text=reason_text(a),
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


async def _rounds_held_up(db, now: datetime) -> list[Mapping[str, Any]]:
    """Rounds of clans that are on, not locked, with a base that Discord couldn't take."""
    rows = await db.fetchall(
        "SELECT r.* FROM cwl_base_rounds r "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND r.recorded_at IS NULL AND EXISTS (SELECT 1 FROM cwl_base_assignments a "
        "WHERE a.round_id = r.id AND a.status = 'draft' AND a.delivered_via = ?)",
        (LATER,),
    )
    return [r for r in rows if _before_lock(r["locks_at"], now)]


async def _rows_to_remind(db, now: datetime) -> list[Mapping[str, Any]]:
    """Bases sent and not marked set, not reminded yet, of clans with reminders on, now due."""
    rows = await db.fetchall(
        "SELECT a.*, r.locks_at FROM cwl_base_assignments a "
        "JOIN cwl_base_rounds r ON r.id = a.round_id "
        "JOIN cwl_base_settings s ON s.guild_id = r.guild_id AND s.clan_tag = r.clan_tag "
        "WHERE s.enabled = 1 AND s.reminders = 1 AND r.recorded_at IS NULL "
        "AND a.status = 'sent' AND a.reminded_at IS NULL AND a.base_id IS NOT NULL"
    )
    return [a for a in rows if _reminder_due(a["locks_at"], a["sent_at"], now)]


async def _remind(bot, assignment_id: int, now: datetime) -> bool:
    """Send the player their base again as their one reminder to set it, by the same delivery,
    if it's still due once it's this round's turn to send. It's marked reminded first, so a crash
    doesn't repeat it; one that Discord couldn't take is due again. Returns True when a reminder went
    out."""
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
        if base is None:
            return False
        claimed = await db.execute_rowcount(
            "UPDATE cwl_base_assignments SET reminded_at = ? "
            "WHERE id = ? AND status = 'sent' AND reminded_at IS NULL",
            (now.isoformat(), assignment_id),
        )
        if not claimed:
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


async def tick(bot, now: datetime) -> None:
    """Run once a minute, from stored times only, so a restart neither skips nor repeats
    anything: send each round whose auto-send time has come, then remind each player who hasn't
    marked their base set, 4 hours before their round locks. What Discord couldn't take is posted
    and sent again. A failure is logged and the rest carry on."""
    db = bot.db
    for round_id in list(_unpublished.get(asyncio.get_running_loop(), ())):
        try:
            await publish_round(bot, round_id)
        except Exception:
            log.exception("Posting the panel of CWL base round %s failed", round_id)
    due = [(rnd["id"], True) for rnd in await _rounds_held_up(db, now)]
    due += [(rnd["id"], False) for rnd in await _rounds_to_send(db, now)]
    for round_id, held_up in due:
        try:
            await send_round(bot, round_id, by=None, held_up=held_up)
        except Exception:
            log.exception("Auto-sending CWL base round %s failed", round_id)
    for a in await _rows_to_remind(db, now):
        try:
            await _remind(bot, a["id"], now)
        except Exception:
            log.exception("The CWL base reminder for assignment %s failed", a["id"])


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
    channel is told once. Returns True when their base was swapped. A round N+1 not drafted yet
    reads the mark when it is; after its lock nothing is sent."""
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
        first = not hit["three_starred"]  # later 3-stars on the same base don't repeat a notice
        await repo.update_assignment(db, hit["id"], three_starred=1)
        if not is_swap_round(round_no + 1, settings.swap_every):
            return False  # remembered for the next swap round
        nxt = await repo.round_for(db, guild_id, clan_tag, season, round_no + 1)
    if nxt is None:
        return False  # round N+1's drafting swaps them
    async with _lock(("send", nxt["id"])):
        return await _three_star_swap(bot, nxt, hit["player_tag"], settings, now, notify=first)


async def _three_star_swap(
    bot,
    rnd: Mapping[str, Any],
    player_tag: str,
    settings: repo.CwlBaseSettings,
    now: datetime,
    *,
    notify: bool,
) -> bool:
    """Give a 3-starred player a fresh base for ``rnd`` in place of the one they'd keep, and send
    it. One that reaches nobody stays a draft for leaders to send again, and the channel is told.
    With no fresh base left the swap is paused (they keep theirs, and Re-pick retries it), and the
    channel is told if ``notify``."""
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
    )
    base = await base_repo.get_base(db, base_id) if base_id is not None else None
    color = await guild_color(bot, guild_id)
    if base is None:  # nothing fresh left: paused, and the 3-star still counts at the next swap
        if row["reason"] != "paused":
            await repo.update_assignment(db, row["id"], reason="paused")
            await refresh_panel(bot, rnd["id"])
        if notify and settings.channel_id:
            who = escape_markdown(row["player_name"] or player_tag)
            text = (
                f"{ICONS['warning']} No fresh TH{row['town_hall']} base left for **{who}**'s "
                f"round {rnd['round_no']} swap; they keep their base. {add_bases_text(row['town_hall'])}"
            )
            await send_to_channel(
                bot, settings.channel_id, embed=discord.Embed(description=text, color=color)
            )
        return False
    swap = {"base_id": base_id, "reason": "three_star", "reused": int(reused)}
    # Saved as a draft first, so a send cut short leaves it for leaders to send. Recording use
    # waits for this round's send lock, so it never sees the row half-way.
    await repo.update_assignment(db, row["id"], **swap, status="draft")
    report = SendReport()
    via = await _deliver(bot, rnd, {**row, **swap}, base, settings, color, report, now=now)
    await _save_delivery(db, row, via, now)
    await refresh_panel(bot, rnd["id"])
    if report.undelivered and settings.channel_id:
        summary = discord.Embed(description=send_summary(rnd, report, None), color=color)
        await send_to_channel(bot, settings.channel_id, embed=summary)
    return True


# ------------------------------------------------------------------ recording use


async def record_round_usage(bot, war: Mapping[str, Any]) -> int:
    """A CWL round's battle day started (``war`` is its ``wars`` row): every base held in it
    (``sent``, ``set`` or ``kept``, and known) becomes a usage for the clan, in the server that
    drafted the round, even if the clan was turned off since, and its panel is redrawn locked. A
    round is recorded once. Returns the number of usages added."""
    if not _is_cwl_round(war) or war.get("state") not in ("inWar", "warEnded"):
        return 0
    rows = await bot.db.fetchall(
        "SELECT * FROM cwl_base_rounds WHERE clan_tag = ? AND season_id = ? AND round_no = ? "
        "AND recorded_at IS NULL",
        (war["clan_tag"], war["cwl_season"], war["cwl_round"]),
    )
    return sum([await _record_round(bot, rnd) for rnd in rows])


async def _record_round(bot, rnd: Mapping[str, Any]) -> int:
    db = bot.db
    # Under the round's send lock: never in the middle of sending its bases or a 3-star swap.
    async with _lock(("send", rnd["id"])), db.batch():
        claimed = await db.execute_rowcount(
            "UPDATE cwl_base_rounds SET recorded_at = ? WHERE id = ? AND recorded_at IS NULL",
            (_now().isoformat(), rnd["id"]),
        )
        if not claimed:
            return 0  # recorded already
        held = [
            a
            for a in await repo.assignments(db, rnd["id"])
            if a["status"] in HELD and a["base_id"] is not None
        ]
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
