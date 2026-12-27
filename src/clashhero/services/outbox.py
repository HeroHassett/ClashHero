"""Sending to configured log channels and DMs, and maintaining live (auto-edited) messages.

Posts to one channel (or DMs to one user) go out one at a time. A post that Discord can't take right
now waits and tries again: when the bot is rate-limited, for example during the burst of alerts after
a restart, and when Discord has trouble of its own (errors, no answer, no connection). Such trouble
holds a post up for about two minutes at most, so a long outage doesn't end in a flood of old news.

A post that goes out once (``once``: a reminder, a summary) must not get lost that way: it's given up
within seconds with ``Undelivered``, and whoever sends it tries again later, while it's still of use.
Within a few minutes Discord recognises it and doesn't post it twice; after that it may (see ``_once``).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import secrets
import weakref
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, TypeVar

import aiohttp
import discord

if TYPE_CHECKING:
    from clashhero.bot import ClashHeroBot

log = logging.getLogger(__name__)

T = TypeVar("T")


def _now() -> datetime:
    return datetime.now(UTC)


# Seconds to wait before each further attempt at a post. discord.py already retries a 429 and some
# errors a few times on its own; these come after that (and for rate limits it doesn't retry, like
# opening DMs too fast). Discord's own Retry-After wins when it asks for longer.
RETRY_DELAYS = (2, 5, 15, 30, 60)
PATIENCE = 120  # seconds Discord's own trouble may hold up a post
SHORT_PATIENCE = 10  # the same when its sender comes back with it, or somebody waits for the answer
TRY_SECONDS = 60  # a try without an answer by then has failed
OWN_TRIES = 50  # seconds discord.py goes on by itself with a try's two requests while Discord has trouble
# Tries at the same time: Discord takes 50 requests a second, and shuts out who keeps on. One that's held
# up counts for ``SLOT_SECONDS`` only, or trouble in some places would hold up the posts for all others.
AT_ONCE = 25
SLOT_SECONDS = 1
# Rate limits Discord reports with an error code rather than (or as well as) a 429: slowmode, the
# channel write limit, opening direct messages too fast.
RATE_LIMIT_CODES = frozenset({20016, 20028, 40003})
# Too many edits of a message older than an hour: waiting would hold up all else that goes to its channel,
# and the message gets its next update soon enough.
TOO_MANY_EDITS = 30046
DMS_CLOSED = 50007  # "Cannot send messages to this user"
# A live message with nothing new to show is left alone for so many seconds, because of that limit. Then it's
# edited all the same: its time stays true, and one that somebody deleted comes back. (A little less than the
# ten minutes that some of them are refreshed in.)
UNCHANGED_SECONDS = 9.5 * 60
# What a request to Discord fails with; all but the first mean that it got no answer.
FAILURES = (discord.DiscordException, aiohttp.ClientError, OSError)  # OSError: also TimeoutError


class Undelivered(Exception):
    """Discord couldn't take a ``once`` post now. ``channels``: the ones it's still missing in;
    ``posts``: how many others have it."""

    def __init__(self, channels: Sequence[int] = (), posts: int = 0) -> None:
        super().__init__("Discord couldn't take the post")
        self.channels, self.posts = list(channels), posts


# A post was ticked off before it was sent, and didn't go out: Discord couldn't take it, or the bot is
# stopping. Whoever sent it takes the tick back, so that it's due again.
NOT_SENT = (Undelivered, asyncio.CancelledError)


@dataclass
class _Lane:
    """One destination: its posts go out one at a time."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    failing: bool = False  # Discord couldn't take the last try
    refusal_logged: date | None = None
    dms_closed: bool = False  # the person takes no direct messages from the bot, as Discord said last


class _Lanes(dict[tuple[str, int], _Lane]):
    """Every destination so far, the tries that may be made at the same time, and what each live message
    shows (``_apart_from_time``) since when."""

    def __init__(self) -> None:
        self.tries = asyncio.Semaphore(AT_ONCE)
        self.shown: dict[int, tuple[Any, datetime]] = {}

    def __missing__(self, key: tuple[str, int]) -> _Lane:
        lane = self[key] = _Lane()
        return lane


# Per event loop (tests run several loops).
_loops: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Lanes] = weakref.WeakKeyDictionary()


def _lanes() -> _Lanes:
    loop = asyncio.get_running_loop()
    if loop not in _loops:
        _loops[loop] = _Lanes()
    return _loops[loop]


def _retry_after(e: Exception) -> float | None:
    """Seconds Discord asked us to wait if ``e`` is a rate limit (0 when it didn't say), or None
    for any other error."""
    if not isinstance(e, discord.HTTPException) or e.code == TOO_MANY_EDITS:
        return None
    if e.status != 429 and e.code not in RATE_LIMIT_CODES:
        return None
    try:
        return max(0.0, float(e.response.headers.get("Retry-After") or 0))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def discord_down(e: Exception) -> bool:
    """Whether a request failed because of Discord or the connection to it, not because of what was
    asked for."""
    if isinstance(e, discord.HTTPException):
        return e.status >= 500
    return not isinstance(e, discord.DiscordException)


async def _one_at_a_time(
    key: tuple[str, int],
    send: Callable[[], Awaitable[T]],
    *,
    patience: float = PATIENCE,
    until: datetime | None = None,
) -> T:
    """Run ``send()`` alone for ``key``. While Discord rate-limits it, every further attempt is made,
    as late as Discord asks for; while Discord itself has trouble, only those within ``patience``
    seconds from now; and none from ``until`` on. A rate limit that discord.py sits out by itself for
    more than a minute counts as trouble too: from here it looks the same. Any other error, and the last
    one, is raised."""
    clock = asyncio.get_running_loop().time
    give_up = clock() + patience
    over = clock() + (until - _now()).total_seconds() if until else math.inf
    lanes = _lanes()
    lane = lanes[key]
    delays = iter(RETRY_DELAYS)

    def too_late(at: float) -> bool:
        return at >= give_up or at >= over - (OWN_TRIES if lane.failing else 0)

    async with lane.lock:
        if not lane.failing:
            give_up = clock() + patience  # so far it only waited for the posts before it
        while True:
            async with lanes.tries:
                if too_late(clock()):
                    lane.failing = lane.failing or clock() >= give_up  # nobody gets an answer
                    raise TimeoutError("held up for too long by other posts")
                trying = asyncio.ensure_future(send())
                trying.add_done_callback(lambda t: t.cancelled() or t.exception())  # read, also if given up
                await asyncio.wait({trying}, timeout=SLOT_SECONDS)
            try:
                async with asyncio.timeout(TRY_SECONDS):
                    # Shielded: broken off while it waits for a global rate limit to pass, discord.py
                    # would hold back every request from then on. If it arrives after all, the next
                    # try has the same nonce.
                    result = await asyncio.shield(trying)
            except FAILURES as e:
                asked = _retry_after(e)
                known, lane.failing = lane.failing, asked is None and discord_down(e)
                delay = next(delays, None)
                if delay is None or (asked is None and not lane.failing):
                    raise
                wait = max(delay, asked or 0)
                if asked is not None:
                    give_up += wait
                if too_late(clock() + wait):
                    raise
                level = logging.DEBUG if known else logging.INFO  # once for each time it has trouble
                log.log(level, "Couldn't send to %s %s (%s); trying again in %.0fs", *key, _reason(e), wait)
            else:
                lane.failing = lane.dms_closed = False
                return result
            await asyncio.sleep(wait)


def _reason(e: Exception) -> str:
    return str(e) or type(e).__name__


def _nonce(key: tuple[str, int], name: str | None) -> str:
    """What Discord knows a post by: within a few minutes it posts one nonce once, even if the answer
    to an earlier try got lost. A post with a name keeps its nonce when its sender comes back with it."""
    return secrets.token_hex(8) if name is None else hashlib.sha256(f"{key} {name}".encode()).hexdigest()[:16]


async def _once(
    bot: ClashHeroBot, key: tuple[str, int], nonce: str, send: Callable[[str], Awaitable[T]]
) -> T:
    """``send(nonce)`` for a post that goes out once. What Discord answers with an error may arrive all
    the same, and after a few minutes it has forgotten the nonce: the next try posts it a second time.
    So after trouble none is made until Discord answers another request. (While it fails at nothing but
    posting, that doesn't help.)"""
    if _lanes()[key].failing:
        with suppress(discord.NotFound, discord.Forbidden):  # an answer too
            await (bot.fetch_channel if key[0] == "channel" else bot.fetch_user)(key[1])
    try:
        return await send(nonce)
    except discord.NotFound:  # the nonce of a message that was deleted a moment ago
        return await send(_nonce(key, None))


def _log_failure(key: tuple[str, int], what: str, e: Exception) -> None:
    """Log a post that's lost. A channel that refuses posts does so for a while: once a day is enough."""
    level = logging.WARNING
    if _retry_after(e) is None and not discord_down(e):
        lane, today = _lanes()[key], _now().date()
        if key[0] == "user":  # their direct messages are closed: nobody here can change that
            level = logging.INFO
            lane.dms_closed |= getattr(e, "code", None) == DMS_CLOSED
        elif lane.refusal_logged == today:
            level = logging.DEBUG
        lane.refusal_logged = today
    log.log(level, "Could not send the %s to %s %s: %s", what, *key, _reason(e))


def refuses_dms(user_id: int) -> bool:
    """Whether Discord refused the last direct message to them because they take none from the bot. (Known
    until the next one gets through or the bot restarts.)"""
    lane = _lanes().get(("user", user_id))
    return lane is not None and lane.dms_closed


def not_updated(channel_id: int, what: str, e: Exception) -> None:
    """A message couldn't be edited, and that's tried again by itself: Discord's own trouble needs no
    line in the log, a channel that refuses it one a day."""
    if not discord_down(e):
        _log_failure(("channel", channel_id), what, e)


async def _post(
    bot: ClashHeroBot,
    key: tuple[str, int],
    what: str,
    send: Callable[[str], Awaitable[T]],
    once: str | None,
    until: datetime | None,
    patience: float,
    known_as: str | None = None,
) -> T | None:
    """``send(nonce)``, as often as it takes; None (and logged) when it can't be delivered."""
    nonce, known = _nonce(key, once or known_as), _lanes()[key].failing
    if once is not None:
        patience = SHORT_PATIENCE

    def attempt() -> Awaitable[T]:
        return send(nonce) if once is None else _once(bot, key, nonce, send)

    try:
        return await _one_at_a_time(key, attempt, patience=patience, until=until)
    except FAILURES as e:
        if once is not None and (_retry_after(e) is not None or discord_down(e)):
            level = logging.DEBUG if known else logging.INFO
            log.log(level, "Couldn't send the %s to %s %s (%s); trying again later", what, *key, _reason(e))
            raise Undelivered([key[1]]) from e
        _log_failure(key, what, e)
        return None


async def send_to_channel(
    bot: ClashHeroBot,
    channel_id: int,
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    embeds: list[discord.Embed] | None = None,
    view: discord.ui.View | None = None,
    file: discord.File | None = None,
    allowed_mentions: discord.AllowedMentions | None = None,
    what: str = "post",
    once: str | None = None,
    until: datetime | None = None,
    patience: float = PATIENCE,
    known_as: str | None = None,
) -> discord.Message | None:
    """Post to a channel. None (and logged as ``what``) when it can't be delivered. ``content`` may
    ping people and roles (never @everyone), unless ``allowed_mentions`` says otherwise. ``once``:
    names a post that goes out once, unlike any other in that channel; ``Undelivered`` is raised while
    Discord can't take it. ``until``: when it's of no use any more. ``patience``: SHORT_PATIENCE when
    somebody waits for the answer. ``known_as``: names any other post that isn't repeated if a restart
    cuts its sender off, who then starts over."""
    kwargs = {
        "content": content,
        "allowed_mentions": allowed_mentions
        or discord.AllowedMentions(everyone=False, roles=True, users=True),
    }
    if embeds:
        kwargs["embeds"] = embeds
    elif embed:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    if file is not None:
        kwargs["file"] = file

    async def post(nonce: str) -> discord.Message:
        ch = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        if file is not None:
            file.reset()  # a failed attempt may have read it already
        return await ch.send(nonce=nonce, **kwargs)  # type: ignore[union-attr]

    return await _post(bot, ("channel", channel_id), what, post, once, until, patience, known_as)


def is_archived(channel: Any) -> bool:
    """Whether it's a thread that Discord archived after some quiet days. Nothing in it can be edited until
    it's open again; a new message opens it by itself."""
    return isinstance(channel, discord.Thread) and channel.archived


async def reopened(channel: Any) -> Any:
    """The channel or thread of a post that's about to be edited, open again if it was archived. Whoever may
    write in a thread may open it, unless it's locked: then this raises what Discord says."""
    return await channel.edit(archived=False) if is_archived(channel) else channel


async def open_channel(bot: ClashHeroBot, channel_id: int) -> Any:
    """``reopened`` by its ID. One the bot doesn't know may be an archived thread, so Discord is asked.
    Raises what it says when the channel is gone or hidden too."""
    return await reopened(bot.get_channel(channel_id) or await bot.fetch_channel(channel_id))


async def is_member(guild: discord.Guild | None, user_id: int) -> bool:
    """Whether the user is in the server now: its member list first, then Discord itself. Links
    count in every server, and anyone can make a server and add any clan to it, so check this
    before a server's leaders or its plans reach the person an account is linked to. Somebody Discord
    can't tell about counts as not being there."""
    if guild is None:
        return False
    if guild.get_member(user_id) is not None:
        return True
    try:
        await guild.fetch_member(user_id)
    except FAILURES:
        return False
    return True


async def on_server(guild: discord.Guild | None, user_ids: Iterable[int]) -> dict[int, discord.Member]:
    """Those of these people who are in the server, by their ID. Its lists, downloads and results name
    nobody else: links count in every server, and anyone can add any clan to a server of theirs. Discord
    is asked only while the server's member list isn't complete, and whoever it can't tell about counts
    as not being there."""
    if guild is None:
        return {}
    wanted = set(user_ids)
    here = {u: member for u in wanted if (member := guild.get_member(u)) is not None}
    if guild.chunked:
        return here

    async def ask(user_id: int) -> None:
        try:
            here[user_id] = await guild.fetch_member(user_id)
        except FAILURES:
            pass

    await asyncio.gather(*map(ask, wanted - here.keys()))
    return here


async def not_on_server(guild: discord.Guild | None, user_ids: Iterable[int]) -> set[int]:
    """Who of these people isn't in the server. Links count in every server, and a mention of somebody
    who isn't there reaches nobody, though it looks as if it had. Discord is asked only while the
    server's member list isn't complete, and whoever it can't tell about counts as being there."""
    if guild is None:
        return set()
    unknown, missing = {u for u in user_ids if guild.get_member(u) is None}, set()
    if not unknown or guild.chunked:
        return unknown

    async def ask(user_id: int) -> None:
        try:
            await guild.fetch_member(user_id)
        except discord.NotFound:
            missing.add(user_id)
        except FAILURES:
            pass

    await asyncio.gather(*map(ask, unknown))
    return missing


async def send_dm(
    bot: ClashHeroBot,
    user_id: int,
    *,
    embed: discord.Embed,
    view: discord.ui.View | None = None,
    file: discord.File | None = None,
    what: str = "message",
    once: str | None = None,
    until: datetime | None = None,
    patience: float = PATIENCE,
) -> bool:
    """DM a user, tried again like a channel post (the same options too). False (and logged) when it
    can't be delivered: DMs closed, unknown user, or Discord couldn't take it."""

    async def post(nonce: str) -> bool:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        kwargs: dict[str, Any] = {"embed": embed, "view": view}
        if file is not None:
            file.reset()  # a failed attempt may have read it already
            kwargs["file"] = file
        await user.send(nonce=nonce, **kwargs)
        return True

    return bool(await _post(bot, ("user", user_id), what, post, once, until, patience))


async def send_clan_log(
    bot: ClashHeroBot,
    clan_tag: str,
    log_type: str,
    embed: discord.Embed,
    *,
    content: str | None = None,
    view: discord.ui.View | None = None,
    once: str | None = None,
    until: datetime | None = None,
    only: Collection[int] | None = None,
    ping: bool = True,
) -> list[tuple[Any, discord.Message, discord.Embed]]:
    """Send ``embed`` to every channel subscribed to ``log_type`` for ``clan_tag``, all at the same
    time: no server waits for trouble in another's. Applies each subscription's color override and
    ping role (``ping`` is False for the further pages of a post, and for old news). Returns (subscription,
    message, embed as sent) for each post that went out, so a caller can edit them later. ``once`` and
    ``until``: as ``send_to_channel``; when Discord couldn't take it for some channels, ``Undelivered``
    names them, for ``only`` in the next attempt."""

    async def send(target: Any) -> tuple[Any, discord.Message, discord.Embed] | None:
        e = embed.copy()
        if target["color"] is not None:
            e.color = discord.Color(target["color"])
        role = f"<@&{target['ping_role_id']}>" if ping and target["ping_role_id"] else None
        text = " ".join(x for x in (role, content) if x) or None
        what = f"{log_type} log of {clan_tag} (server {target['guild_id']})"
        try:
            msg = await send_to_channel(
                bot,
                target["channel_id"],
                content=text,
                embed=e,
                view=view,
                what=what,
                once=once and f"{what} {once}",  # several clans may post to one channel
                until=until,
            )
        except Undelivered as missed:
            missing.extend(missed.channels)
        except Exception:
            log.exception("Couldn't send the %s", what)
        else:
            return (target, msg, e) if msg is not None else None
        return None

    targets = await bot.db.clan_log_targets(clan_tag, log_type)
    missing: list[int] = []
    sent = await asyncio.gather(*(send(t) for t in targets if only is None or t["channel_id"] in only))
    posts = [post for post in sent if post is not None]
    if missing:
        raise Undelivered(missing, len(posts))
    return posts


async def edit_post(bot: ClashHeroBot, channel_id: int, message: Any, embed: discord.Embed) -> None:
    """Change a post, in turn with what else goes to its channel. Raises what it fails with (``FAILURES``):
    ``discord_down`` means that it's worth another try later."""

    async def edit() -> None:
        await open_channel(bot, channel_id)
        await message.edit(embed=embed)

    await _one_at_a_time(("channel", channel_id), edit, patience=SHORT_PATIENCE)


async def send_all(posts: Iterable[Awaitable[Any]]) -> None:
    """Send posts for different places at the same time: trouble with one neither holds up the others
    nor costs them theirs."""
    for result in await asyncio.gather(*posts, return_exceptions=True):
        if isinstance(result, Exception):
            log.error("A post failed", exc_info=result)


async def send_server_log(
    bot: ClashHeroBot,
    guild_id: int,
    log_type: str,
    embed: discord.Embed,
    *,
    view: discord.ui.View | None = None,
) -> None:
    channel_id = await bot.db.server_log_channel(guild_id, log_type)
    if channel_id:
        what = f"{log_type} log (server {guild_id})"
        # Whoever changed the roster gets their answer after this.
        patience = SHORT_PATIENCE if log_type == "roster_change" else PATIENCE
        await send_to_channel(bot, channel_id, embed=embed, view=view, what=what, patience=patience)


def _apart_from_time(embeds: Sequence[discord.Embed], view: discord.ui.View | None) -> Any:
    """What a live message shows, without when it was updated: its timestamp, or a field "Updated"."""
    said = [e.to_dict() for e in embeds]
    for e in said:
        e.pop("timestamp", None)
        e["fields"] = [f for f in e.get("fields", ()) if f["name"] != "Updated"]
    return said, None if view is None else view.to_components()


async def update_live_message(
    bot: ClashHeroBot,
    row,
    *,
    embeds: list[discord.Embed],
    view: discord.ui.View | None = None,
    again: bool = False,
) -> int | None:
    """Edit the live message described by a ``live_messages`` row, reposting it if it was deleted.
    Removes the row if the channel is gone. While only its time would change it's left alone for
    ``UNCHANGED_SECONDS``, and in an archived thread for good, unless somebody asked for it (``again``).
    Returns the id of the message that shows ``embeds`` now, None when there is none: Discord didn't take
    it, or it has no place any more."""
    channel_id, which = row["channel_id"], (row["guild_id"], row["kind"], row["scope"])
    key = ("channel", channel_id)
    what = f"live {row['kind']} of {row['scope'] or 'the server'} (server {row['guild_id']})"
    shown, now, news = _lanes().shown, _now(), _apart_from_time(embeds, view)
    before, since = shown.get(row["message_id"], (None, now))
    if before == news and not again and (now - since).total_seconds() < UNCHANGED_SECONDS:
        return row["message_id"]

    async def show() -> int | None:
        """The message that shows ``embeds`` now, or None when it has no place any more."""
        if (stored := await bot.db.live_message(*which, channel_id)) is None:
            return None
        ch = bot.get_channel(channel_id)
        if ch is None:
            try:
                ch = await bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden) as e:
                log.warning("Live message channel %s can't be reached: %s", channel_id, e)
                await bot.db.delete_live_message(*which, channel_id)
                return None
        if message_id := stored["message_id"]:
            if before == news and not again and is_archived(ch):
                return message_id
            try:
                ch = await reopened(ch)
                await ch.get_partial_message(message_id).edit(embeds=embeds, view=view)
                return message_id
            except discord.NotFound:  # somebody deleted it: /live list mustn't link it any more
                await bot.db.forget_live_message(message_id)

        async def post(nonce: str) -> discord.Message:
            return await ch.send(embeds=embeds, view=view, nonce=nonce)  # type: ignore[union-attr]

        # The same name in every round, so that a post whose answer got lost is found.
        return (await _once(bot, key, _nonce(key, what), post)).id

    shown.pop(row["message_id"], None)  # if this fails, the answer may have got lost: nobody knows
    try:
        message_id = await _one_at_a_time(key, show, patience=SHORT_PATIENCE)
    except FAILURES as e:  # it stays as it is until its next update
        not_updated(channel_id, what, e)
        return None
    if message_id is None:
        return None
    async with bot.db.batch():  # so that whoever stops or moves it at the same time knows the message
        stored = await bot.db.live_message(*which, channel_id)
        if stored is not None and stored["message_id"] != message_id:
            await bot.db.set_live_message_id(*which, message_id)
    if stored is None:  # stopped, or moved to another channel, while this was on its way
        await take_down(bot, [{"channel_id": channel_id, "message_id": message_id}])
        return None
    shown[message_id] = news, now
    return message_id


async def take_down(bot: ClashHeroBot, rows: Iterable[Any]) -> list[int]:
    """Delete the messages of ``live_messages`` rows that aren't kept up to date any more, so that nobody
    takes one for current. Take the rows out of the database first, or the next round posts them again.
    Returns the channels where one stayed, because Discord refused or had trouble. (One that somebody
    deleted before, or its whole channel, is gone.)"""

    async def delete(channel_id: int, message_id: int) -> int | None:
        async def ask() -> None:
            ch = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
            await ch.get_partial_message(message_id).delete()  # type: ignore[union-attr]

        try:
            await _one_at_a_time(("channel", channel_id), ask, patience=SHORT_PATIENCE)
        except discord.NotFound:
            pass
        except FAILURES as e:
            log.info("Couldn't delete live message %s in channel %s: %s", message_id, channel_id, _reason(e))
            return channel_id
        _lanes().shown.pop(message_id, None)
        return None

    posted = [(r["channel_id"], r["message_id"]) for r in rows if r["message_id"]]
    return [c for c in await asyncio.gather(*(delete(*place) for place in posted)) if c is not None]
