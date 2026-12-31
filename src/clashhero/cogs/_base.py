"""Common base for feature cogs, plus the friendly error replies used by the bot-wide handler
(``_which_clan.command_error``). Cogs don't add their own handler: Discord.py calls both, which
would answer an error twice."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Self

import aiohttp
import coc
import discord
from discord import app_commands
from discord.ext import commands, tasks

from clashhero.services.collector import ClashNotSignedIn, key_refused, unreachable
from clashhero.services.outbox import FAILURES, SHORT_PATIENCE, send_to_channel, take_down
from clashhero.utils.fmt import (
    MISSING,
    and_list,
    chunk_lines,
    maintenance_notice,
    make_embed,
    plain_name,
    player_link,
    shown_name,
)
from clashhero.utils.resolve import ResolveError, WrongKind, give_tag, parse_tag, tag_or_none
from clashhero.utils.style import ICONS, SEP, embed_pages, fail_embed, ok_embed

if TYPE_CHECKING:
    from clashhero.bot import ClashHeroBot
    from clashhero.db import Database
    from clashhero.services.collector import Collector

log = logging.getLogger(__name__)

LOOP_RESTART_SECONDS = 30


def keep_running(loop: tasks.Loop) -> tasks.Loop:
    """Above every ``tasks.loop`` of a cog: an error that escapes one would stop it for good, until the
    bot is restarted. This logs it and starts the loop again after half a minute, as the collector does
    with its own."""
    name, full_name = loop.coro.__name__, loop.coro.__qualname__

    async def failed(cog: commands.Cog, error: BaseException) -> None:
        log.error("%s failed; starting it again", full_name, exc_info=error)
        await asyncio.sleep(LOOP_RESTART_SECONDS)
        ended = getattr(cog, name)
        ended.get_task().add_done_callback(lambda task: task.cancelled() or task.exception())  # logged above
        ended.restart()

    loop.error(failed)
    return loop


class BaseCog(commands.Cog):
    def __init__(self, bot: ClashHeroBot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db

    @property
    def coc(self) -> coc.Client:
        return self.bot.coc

    @property
    def collector(self) -> Collector:
        return self.bot.collector

    parse_tag = staticmethod(parse_tag)

    async def _clan(self, clan_tag: str) -> str:
        """The clan's name for a sentence, or its tag when the bot has no name of it."""
        row = await self.db.get_clan_row(clan_tag)
        name = discord.utils.escape_markdown(shown_name(row["name"] if row else None, fallback=""))
        return f"**{name}**" if name else f"`{clan_tag}`"


REFRESH_EMOJI = "🔄"


def refresh_button(custom_id: str) -> discord.ui.Button:
    """The button that reads a view again: the 🔄 emoji (a "↻" label is drawn tiny)."""
    return discord.ui.Button(emoji=REFRESH_EMOJI, style=discord.ButtonStyle.secondary, custom_id=custom_id)


NOT_RESPONDING = (
    "The Clash of Clans API isn't responding right now. Try again in a minute; "
    "`/status` shows when it's back."
)


CLANS_NAMED = 12  # in one line about clans, at most


def clans_text(clans: Sequence[str]) -> str:
    """Clans (their names, ready to show) for one line, in which "and 28 more" stands for a long rest."""
    shown, more = [f"**{clan}**" for clan in clans[:CLANS_NAMED]], len(clans) - CLANS_NAMED
    return and_list([*shown, f"{more} more"] if more > 0 else shown)


def picked_line(tags: Sequence[str], names: Mapping[str, str]) -> str:
    """The first line of an answer about some of a server's clans (``names``: all of them, by tag): which
    ones. "" for all of them, and for a single one, which stands on top with its badge (``set_clan``)."""
    if len(tags) == 1 or set(tags) >= set(names):
        return ""
    return f"{clans_text([plain_name(names.get(t), t) for t in tags])}\n"


def make_log_public(clans: int) -> str:
    """What helps when the war logs of this many clans are private, behind the sentence that says so."""
    if clans == 1:
        return "Its leader can make it public in the clan's settings in the game."
    return "Their leaders can make them public in the clan settings in the game."


def private_log_line(clans: Sequence[str]) -> str:
    """What it means for these clans (their names, ready to show) that their war logs are private."""
    if len(clans) == 1:
        text = "has a private war log, so I can't see its wars and nothing is posted for it."
    else:
        text = "have private war logs, so I can't see their wars and nothing is posted for them."
    return f"{clans_text(clans)} {text} {make_log_public(len(clans))}"


# In place of the pings, when a command was asked to ping people and can reach none of them.
NOBODY_PINGED = "None of them have a linked Discord account on this server, so nobody was pinged."


def not_pinged_lines(away: Sequence[str], unlinked: int) -> list[str]:
    """Below the pings, whom they don't reach: the players (their names, ready to show) whose Discord user
    isn't on the server, and how many have no linked one."""
    lines = ["Not on this server: " + ", ".join(away)] if away else []
    return [*lines, f"({unlinked} more not linked)"] if unlinked else lines


def error_message(error: BaseException, client: Any = None) -> str | None:
    """User-facing text for an error, or None if it's unexpected (a bug)."""
    original = getattr(error, "original", error)
    if isinstance(original, coc.NotFound):
        return "Couldn't find that tag in Clash of Clans."
    if key_refused(original, client):
        return (
            "The Clash of Clans API refuses the bot's key, so nothing can be read from the game right "
            "now. The bot's owner has to fix it; `/status` shows when it works again."
        )
    if isinstance(original, coc.PrivateWarLog):
        return "That clan's war log is private."
    if isinstance(original, coc.Maintenance):
        return (
            "🛠️ The Clash of Clans API is down for maintenance (usually during a game update). "
            "ClashHero picks up automatically when it's back; check `/status`."
        )
    # The Clash API's own server errors and timeouts, or not signed in to it yet. Other network
    # errors and timeouts stay unexpected (logged), since they may not be the Clash API's.
    if isinstance(original, ClashNotSignedIn) or (
        isinstance(original, coc.HTTPException) and unreachable(original)
    ):
        return NOT_RESPONDING
    if isinstance(original, discord.Forbidden):
        return "I'm missing Discord permissions to do that here."
    if isinstance(error, app_commands.CheckFailure):
        return str(error) or "You don't have permission to use this command."
    if isinstance(original, app_commands.AppCommandError) and str(original):
        return str(original)
    return None


async def _drop_public_placeholder(interaction: discord.Interaction) -> None:
    """A command that deferred publicly still shows "ClashHero is thinking..." to everyone, and
    the first follow-up would replace it, so an error would be public whatever it asks for.
    Delete that placeholder first; the error then goes out as a private follow-up. A reply that
    already went out, or a private one, is left alone."""
    response = interaction.response
    if getattr(response, "type", None) is not discord.InteractionResponseType.deferred_channel_message:
        return
    try:
        original = await interaction.original_response()
        if original.flags.loading and not original.flags.ephemeral:
            await interaction.delete_original_response()
    except discord.HTTPException:
        pass


# What a question to the game can fail with (a timeout is an OSError too).
API_ERRORS = (coc.ClashOfClansException, aiohttp.ClientError, OSError)
# The options that take a tag, and what it has to be the tag of. The player first: a command with both
# that asks the game about a player (/war remaining) doesn't need the clan then.
TAG_OPTIONS = {"player": "player", "player_tag": "player", "clan": "clan", "clan_tag": "clan"}


def _typed_tag(interaction: discord.Interaction) -> tuple[str, str] | None:
    """The tag somebody typed in a command, and what it has to be the tag of."""
    typed = getattr(interaction, "namespace", None)
    for option, wanted in TAG_OPTIONS.items():
        if tag := tag_or_none(getattr(typed, option, None) or ""):
            return tag, wanted
    return None


async def _about_typed_tag(interaction: discord.Interaction, error: BaseException) -> str | None:
    """What is wrong with the tag somebody typed, when the game doesn't know it as what the command
    needs: it's often a player's tag where a clan's belongs, or the other way round, so the game is
    asked for that once. None for any other error, and when no tag was typed."""
    original = getattr(error, "original", error)
    typed = _typed_tag(interaction) if isinstance(original, coc.NotFound) else None
    if isinstance(original, WrongKind):
        typed = original.tag, original.wanted
    if typed is None:
        return None
    tag, wanted = typed
    if not interaction.response.is_done():  # the question may take longer than Discord waits
        await interaction.response.defer(ephemeral=True)
    kind = "player" if wanted == "clan" else "clan"
    try:
        found = await getattr(interaction.client.coc, f"get_{kind}")(tag)
    except API_ERRORS:
        if isinstance(original, WrongKind):
            return None
        return f"No {wanted} has that tag in Clash of Clans. Check it for typos."
    name = discord.utils.escape_markdown(found.name)
    return f"`{tag}` is the {kind} **{name}**, not a {wanted}. {give_tag(wanted)}"


async def send_error(interaction: discord.Interaction, error: BaseException) -> None:
    """The friendly error reply, always private (only whoever ran the command or clicked sees it)."""
    msg = error_message(error, interaction.client)
    name = getattr(interaction.command, "qualified_name", "?")
    if msg is None:
        log.error("Unhandled error in /%s", name, exc_info=error)
        msg = "Something went wrong running that command. It's been logged; try again in a moment."
    try:
        embed = fail_embed(await _about_typed_tag(interaction, error) or msg)
        await answer_privately(interaction, embed)
    except discord.HTTPException as e:
        # The user then sees "The application did not respond" (Discord waits 3 seconds for the
        # first reply), so say what they should have seen and how long after it was used.
        created = getattr(interaction, "created_at", None)
        age = f"{(discord.utils.utcnow() - created).total_seconds():.1f} s" if created else "?"
        log.warning(
            "Couldn't send the error reply for /%s (%s after it was used): %s. It said: %s", name, age, e, msg
        )


async def answer_privately(interaction: discord.Interaction, embed: discord.Embed) -> None:
    """Answer only the person who used the command, also when it deferred for everybody."""
    if interaction.response.is_done():
        await _drop_public_placeholder(interaction)
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def send_answer(interaction: discord.Interaction, **message: Any) -> None:
    """Send a command's answer: as the reply, or as a follow-up when the command already deferred."""
    response = interaction.response
    await (interaction.followup.send if response.is_done() else response.send_message)(**message)


async def send_embeds(
    interaction: discord.Interaction,
    embeds: list[discord.Embed],
    *,
    ephemeral: bool = False,
    notice: bool = False,
) -> None:
    """Send embeds (e.g. from ``style.list_embeds``) in as many messages as Discord's limits need:
    the first as the reply (or a follow-up when the command already deferred), the rest as
    follow-ups. ``notice``: show the API maintenance notice on them, as ``make_embed`` does."""
    if notice:
        embeds = [add_maintenance_notice(getattr(interaction, "client", None), e) for e in embeds]
    for page in embed_pages(embeds):
        await send_answer(interaction, embeds=page, ephemeral=ephemeral)


# ------------------------------------------------------------------ players ClashHero doesn't follow


NOT_FOLLOWED = "It follows members of linked clans and linked accounts."


def no_record(name: str, when: str = "yet", why: str = NOT_FOLLOWED) -> str:
    """What a page says of a player when ClashHero has nothing about the time it's for, and ``why``."""
    return f"ClashHero has no record of **{discord.utils.escape_markdown(name)}** {when}. {why}".rstrip()


async def answered_not_followed(interaction: discord.Interaction, tag: str) -> bool:
    """Instead of an empty page about a player ClashHero doesn't follow: say so, with their name from the
    game. False for one it does follow, and while the game can't be asked. A tag nobody has raises
    coc.NotFound, as in /player info. This may defer the command: send the page with ``send_answer``."""
    client = interaction.client
    if await client.db.knows_player(tag):
        return False
    if not interaction.response.is_done():  # the question may take longer than Discord waits
        await interaction.response.defer()
    try:
        name = (await client.coc.get_player(tag)).name
    except coc.NotFound:
        raise
    except API_ERRORS:
        return False
    title = f"{discord.utils.escape_markdown(name)} ({tag})"
    page = await make_embed(
        client, interaction.guild_id, title=title, url=player_link(tag), description=no_record(name)
    )
    await interaction.followup.send(embed=page)
    return True


# ------------------------------------------------------------------ shared reply helpers

FIELD_CHARS = 1024  # Discord's limit for a field value
EMBED_FIELDS = 25  # fields per embed
EMBED_CHARS = 5800  # an embed may hold 6,000 characters in all; keep a margin


def section_embeds(
    title: str,
    sections: Sequence[tuple[str, Sequence[str]]],
    *,
    color: discord.Color | int | None = None,
    description: str | None = None,
    empty: str = "Nothing here yet.",
    continued: str | None = None,
) -> list[discord.Embed]:
    """Headed lists as embed fields, never cut: each (name, lines) section in fields of whole
    lines ("Name (cont.)" when one field isn't enough), as many embeds as the 25 fields and
    6,000 characters an embed may hold need ("Title (2/3)"). Send them with ``send_embeds``.
    ``continued``: what to call a field in which a list only goes on from the one above it."""
    embeds = [discord.Embed(title=title, description=description, color=color)]
    if not any(lines for _, lines in sections):
        embeds[0].description = "\n\n".join(x for x in (description, empty) if x)
        return embeds
    for name, lines in sections:
        for i, chunk in enumerate(chunk_lines([ln[:FIELD_CHARS] for ln in lines], FIELD_CHARS)):
            field_name = name if i == 0 else f"{name} (cont.)"
            value = chunk.rstrip("\n") or MISSING
            e = embeds[-1]
            if len(e.fields) >= EMBED_FIELDS or len(e) + len(field_name) + len(value) > EMBED_CHARS:
                e = discord.Embed(title=title, color=color)
                embeds.append(e)
            elif i and continued:
                field_name = continued
            e.add_field(name=field_name, value=value, inline=False)
    if len(embeds) > 1:
        for n, e in enumerate(embeds, 1):
            e.title = f"{title} ({n}/{len(embeds)})"
    return embeds


def role_problems(guild: discord.Guild, roles: Iterable[discord.Role]) -> list[str]:
    """Why the bot can't give people these roles: a line for each reason, naming its roles.
    Empty when it can give all of them."""
    me, roles = guild.me, list(dict.fromkeys(roles))
    never = [r for r in roles if r.is_default() or r.managed or r == me.top_role]
    others = [r for r in roles if r not in never]
    lines = []
    if never:
        names = ", ".join("@everyone" if r.is_default() else r.mention for r in never)
        lines.append(f"{names} can't be given to people. Pick another role.")
    if others and not me.guild_permissions.manage_roles:
        lines.append("I need the Manage Roles permission to give roles.")
    elif above := [r for r in others if r > me.top_role]:
        they, them = ("it's", "it") if len(above) == 1 else ("they're", "them")
        lines.append(
            f"I can't give {', '.join(r.mention for r in above)}: {they} above my own role "
            f"{me.top_role.mention}. Move my role above {them} in Server Settings, Roles, then try again."
        )
    return lines


def check_can_give(interaction: discord.Interaction, *roles: discord.Role | None) -> None:
    """Refuse roles the bot could never give people, before any of them is saved."""
    if problems := role_problems(interaction.guild, [r for r in roles if r is not None]):
        raise ResolveError("\n".join(problems))


def cant_ping_line(roles: Sequence[discord.Role]) -> str:
    """What to do about roles the bot can't ping: one line for all of them."""
    them = "the role" if len(roles) == 1 else "the roles"
    return (
        f"{ICONS['warning']} I can't ping {and_list([role.mention for role in roles])} yet: make {them} "
        "mentionable, or give me Mention Everyone."
    )


def check_can_ping(interaction: discord.Interaction, role: discord.Role, channel: Any) -> str | None:
    """Refuse @everyone as the role to ping with posts: the bot never pings it. For a role it can't
    ping in ``channel`` (None: one it doesn't know), a line for the answer that says what to do about
    it: the posts come without the ping."""
    if role.id == interaction.guild_id:
        raise ResolveError("I never ping @everyone. Pick another role.")
    me = interaction.guild and interaction.guild.me
    if me is None:
        return None
    rights = me.guild_permissions if channel is None else channel.permissions_for(me)
    if rights.mention_everyone or role.mentionable:
        return None
    return cant_ping_line([role])


def add_maintenance_notice(client: Any, embed: discord.Embed) -> discord.Embed:
    """Show the API maintenance notice on an embed built without ``make_embed`` (as ``make_embed``
    does: in the author line). A clan already in the author line moves to the footer's start."""
    notice = maintenance_notice(client)
    if not notice or embed.author.name == notice:
        return embed
    if embed.author.name:
        footer = SEP.join(x for x in (embed.author.name, embed.footer.text) if x)
        embed.set_footer(text=footer, icon_url=embed.author.icon_url or embed.footer.icon_url)
    embed.set_author(name=notice)
    return embed


# What a post needs, by its name in Discord.
POST_PERMISSIONS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "send_messages_in_threads": "Send Messages in Threads",
    "manage_threads": "Manage Threads",
    "embed_links": "Embed Links",
    "attach_files": "Attach Files",
}


def missing_to_post(
    perms: discord.Permissions, channel: Any, *, embeds: bool = True, files: bool = False
) -> list[str]:
    """What's missing for posting in ``channel``, by its names in Discord. View Channel, else Send
    Messages, stands alone: without it Discord takes the others away too, so nobody can tell which of
    them is really missing. ``embeds=False``: the posts are plain text; ``files``: with a picture."""
    write = ["send_messages"]
    if isinstance(channel, discord.Thread):
        write = ["send_messages_in_threads"]
        if channel.locked:  # only those who may manage threads can write in it
            write.append("manage_threads")
    content = [p for p, there in (("embed_links", embeds), ("attach_files", files)) if there]
    for needed in (["view_channel"], write, content):
        if missing := [POST_PERMISSIONS[p] for p in needed if not getattr(perms, p)]:
            return missing
    return []


def check_can_post(
    interaction: discord.Interaction,
    channel: discord.abc.GuildChannel | discord.Thread | None,
    *,
    embeds: bool = True,
    files: bool = False,
    check_user: bool = True,
) -> None:
    """Raise unless both the caller and the bot can see ``channel`` (default: where the command
    was run) and post there, so a command can't be used to post where its caller can't, and never
    confirms posts that couldn't arrive. ``embeds`` and ``files``: see ``missing_to_post``.
    ``check_user=False``: the caller didn't pick the channel, so only the bot's rights count."""
    if channel is None:
        mine, bots = interaction.permissions, interaction.app_permissions
        where, there = "here", ""
    else:
        user, me = interaction.user, interaction.guild.me if interaction.guild else None
        mine = channel.permissions_for(user) if isinstance(user, discord.Member) else None
        bots = channel.permissions_for(me) if me is not None else None
        where, there = f"in {channel.mention}", " there"
    target = channel or interaction.channel
    if check_user and mine is not None and missing_to_post(mine, target, embeds=False):
        raise ResolveError(f"You can't send messages {where}, so I won't post there for you.")
    if bots is None:
        return
    if missing := missing_to_post(bots, target, embeds=embeds, files=files):
        that = "that permission" if len(missing) == 1 else "those permissions"
        raise ResolveError(
            f"I can't post {where}: I'm missing {and_list([f'**{name}**' for name in missing])}{there}. "
            f"Give the ClashHero role {that} in the channel's settings, then try again."
        )


HIDDEN = "deleted, or hidden from me"  # why a channel takes no posts, when the bot can't see it
THREADS = [
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
]
CHANNELS_AND_THREADS = [discord.ChannelType.text, discord.ChannelType.news, *THREADS]


NO_ANSWER = "Discord didn't answer in time. Try again in a moment."


async def picked_channel(bot: Any, picked: Any) -> Any:
    """The channel or thread somebody picked from a list of Discord's, which also has those the bot can't
    see, and archived threads, which it doesn't know."""
    rights = await rights_in(bot, [picked.id])
    if picked.id not in rights:
        raise ResolveError(NO_ANSWER)
    if (there := rights[picked.id]) is not None:
        return there[0]
    if picked.type in THREADS:
        raise ResolveError(
            f"I can't see <#{picked.id}>. I need **View Channel** in the channel it's in, and somebody has "
            "to mention me in it first if it's private."
        )
    raise ResolveError("I can't see that channel.")


async def picked_or_here(interaction: discord.Interaction, picked: Any) -> Any:
    """Where a command posts: the channel or thread that was picked, else the one it's used in. Commands
    work in a private thread the bot isn't in, too, but nothing it posts would arrive there."""
    if picked is not None:
        return picked
    here = interaction.channel
    if getattr(here, "type", None) == discord.ChannelType.private_thread:
        return await picked_channel(interaction.client, here)
    return here


async def post_here(interaction: discord.Interaction, embeds: list[discord.Embed], *, what: str) -> None:
    """Post for everyone in the channel that the pressed button's private message was opened in. It's a
    message of the bot's own: an answer to the private one would show everyone else a reply to something
    they can't see. ``what`` names it in the log."""
    await picked_or_here(interaction, None)
    check_can_post(interaction, None)
    message = await send_to_channel(
        interaction.client,
        interaction.channel_id,
        embeds=embeds,
        what=what,
        patience=SHORT_PATIENCE,
        # Discord can take a message and still answer with an error: then a second try finds it there.
        known_as=f"{what} {interaction.message.id}",
    )
    if message is None:
        raise ResolveError(
            "I couldn't post here. Check my permissions in this channel, then try again in a moment."
        )


class _ChannelOrThread(app_commands.Transformer):
    @property
    def type(self) -> discord.AppCommandOptionType:
        return discord.AppCommandOptionType.channel

    @property
    def channel_types(self) -> list[discord.ChannelType]:
        return CHANNELS_AND_THREADS

    async def transform(self, interaction: discord.Interaction, value: Any) -> Any:
        return await picked_channel(interaction.client, value)


# A command's option for a channel or a thread. discord.py's own fails for a thread that's archived.
ChannelOrThread = app_commands.Transform[discord.TextChannel | discord.Thread, _ChannelOrThread]


class ChannelMenu(discord.ui.ChannelSelect):
    """A menu for a channel or a thread to post in. ``prompt``: what it says while nothing is picked."""

    def __init__(self, prompt: str = "Channel or thread", *, row: int | None = None) -> None:
        super().__init__(placeholder=prompt, channel_types=CHANNELS_AND_THREADS, row=row)
        self.prompt = prompt

    def show(self, channel: Any) -> None:
        """Show ``channel`` as the one that's picked now (None: nothing is). A thread stands in the menu's
        own text: that a menu can hold one, as it holds a channel, isn't in Discord's documentation."""
        thread = getattr(channel, "type", None) in THREADS
        self.placeholder = f"Thread: {channel.name}" if thread else self.prompt
        kind = discord.SelectDefaultValueType.channel
        held = channel is not None and not thread
        self.default_values = [discord.SelectDefaultValue(id=channel.id, type=kind)] if held else []


ASK_TIMEOUT = 1.5  # seconds to wait for what Discord is asked: a reply has to go out within 3
CHANNELS_NAMED = 12  # in one line about closed channels, at most: a full page has no room for more


async def rights_in(
    bot: Any, channel_ids: Iterable[int]
) -> dict[int, tuple[Any, discord.Permissions] | None]:
    """Each of these channels with what the bot may do there, None for one that was deleted or is hidden
    from it. One the bot doesn't know may be an archived thread, which still takes posts, so Discord is
    asked about it; without an answer the channel is left out."""
    ids, found = list(dict.fromkeys(channel_ids)), {}

    async def look(channel_id: int) -> None:
        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
            me = getattr(getattr(channel, "guild", None), "me", None)
            known = me is not None and hasattr(channel, "permissions_for")
            perms = channel.permissions_for(me) if known else discord.Permissions.all()
            found[channel_id] = channel, perms
        except (discord.NotFound, discord.Forbidden):
            found[channel_id] = None
        except FAILURES:
            pass

    if ids:
        # Left to go on after that time: breaking a request off can leave discord.py holding back all
        # the others.
        await asyncio.wait([asyncio.create_task(look(c)) for c in ids], timeout=ASK_TIMEOUT)
    return {c: found[c] for c in ids if c in found}


async def closed_channels(
    bot: Any, channel_ids: Iterable[int], *, embeds: bool = True, files: bool = False
) -> dict[int, str]:
    """The channels among these that take no posts, each with the reason (``closed_lines`` says it).
    ``embeds`` and ``files``: see ``missing_to_post``."""
    return closed_among(await rights_in(bot, channel_ids), embeds=embeds, files=files)


async def readable(
    bot: Any, channel_ids: Iterable[int], who: discord.Member | discord.Role
) -> dict[int, bool]:
    """Whether a member, or everyone with a role, can read each of these channels and threads. One that
    Discord didn't tell about in time is left out. A private thread is only for those who were added to it,
    wherever it is: the bot takes nobody for one of them."""

    def can(channel: Any) -> bool:
        private = isinstance(channel, discord.Thread) and channel.is_private()
        return not private and channel.permissions_for(who).view_channel

    rights = await rights_in(bot, channel_ids)
    return {c: there is not None and can(there[0]) for c, there in rights.items()}


def closed_among(
    rights: Mapping[int, tuple[Any, discord.Permissions] | None], *, embeds: bool = True, files: bool = False
) -> dict[int, str]:
    """``closed_channels`` among those whose ``rights_in`` are known already: for posts of two kinds, Discord
    is asked about them once."""
    closed = {}
    for channel_id, there in rights.items():
        why = HIDDEN
        if there is not None:
            channel, perms = there
            missing = missing_to_post(perms, channel, embeds=embeds, files=files)
            if not missing:
                continue
            why = f"I need {missing[0]}"
        closed[channel_id] = why
    return closed


def closed_lines(
    closed: Mapping[int, str], channel_ids: Iterable[int] | None = None, *, what: str = "Nothing"
) -> list[str]:
    """The warnings for a list that names where the bot posts: a line for each reason why nothing
    arrives in the ``closed`` channels, or in those of them among ``channel_ids``."""
    reasons: dict[str, list[str]] = {}
    for channel_id in dict.fromkeys(closed if channel_ids is None else channel_ids):
        if channel_id in closed:
            reasons.setdefault(closed[channel_id], []).append(f"<#{channel_id}>")
    lines = []
    for why, channels in reasons.items():
        names, more = ", ".join(channels[:CHANNELS_NAMED]), len(channels) - CHANNELS_NAMED
        names += f" and {more} more" if more > 0 else ""
        lines.append(f"{ICONS['warning']} {what} arrives in {names}: {why}.")
    return lines


async def set_up_live(
    bot: Any,
    which: tuple[int, str, str],
    channel: Any,
    draw: Callable[..., Awaitable[int | None]],
    what: str,
    *notes: str,
    options: dict | None = None,
) -> discord.Embed:
    """Set a live message up in ``channel`` and return what to answer. One that's there already goes on, one
    in another channel is deleted. ``which``: its server, kind and scope. ``draw(row, again=True)`` draws it
    and returns the id of its message, None when Discord didn't take it. ``what`` names it in the answer,
    and ``notes`` are further lines."""
    async with bot.db.batch():  # in one step, as in delete_live_message
        old = await bot.db.live_message(*which)
        moved = old is not None and old["channel_id"] != channel.id
        before = None if old is None or moved else old["message_id"]
        await bot.db.upsert_live_message(*which, channel.id, before, options)
    stayed = stayed_line(await take_down(bot, [old]) if moved else [])
    here = partial(bot.db.live_message, *which, channel.id)  # None once somebody else stops or moves it
    row = await here()
    shown = await draw(row, again=True) if row is not None else None
    if shown is not None:
        done = "updated" if shown == before else "posted"
        text = f"{what} is {done} in {channel.mention} and keeps itself up to date."
    elif await here() is not None:
        text = (
            f"{what} is set up for {channel.mention}.\n{ICONS['warning']} Discord didn't take the message "
            "just now. I keep trying, so it shows up there by itself."
        )
    else:
        text = f"{what} isn't set up in {channel.mention}"
        if closed := closed_lines(await closed_channels(bot, [channel.id])):
            text = "\n".join([f"{text}.", *closed])
        else:
            text += ": somebody stopped or moved it meanwhile. See `/live list`."
        return fail_embed("\n".join(filter(None, [text, stayed])))
    return ok_embed("\n".join(filter(None, [text, *notes, stayed])))


def live_stopped(what: str, row: Any, stayed: Sequence[int]) -> str:
    """The answer to a command that stops the live message of a ``live_messages`` row. ``stayed``: what
    ``outbox.take_down`` said of it."""
    text = f"Stopped {what}"
    if row["message_id"] and not stayed:
        text += f" and removed its message in <#{row['channel_id']}>"
    return "\n".join(filter(None, [f"{text}.", stayed_line(stayed)]))


def stayed_line(channel_ids: Sequence[int]) -> str:
    """Under an answer: the old live messages in these channels couldn't be deleted; "" for none."""
    where = [f"<#{channel_id}>" for channel_id in dict.fromkeys(channel_ids)]
    if not where:
        return ""
    if len(channel_ids) == 1:
        text = "message in {}. Please delete it yourself: it isn't updated any more."
    else:
        text = "messages in {}. Please delete them yourself: they aren't updated any more."
    return f"{ICONS['warning']} I couldn't delete the old {text.format(and_list(where))}"


TOKEN_MARGIN = timedelta(minutes=1)  # grey out a view this long before the token editing it runs out
_UPDATES_IN_PLACE = (
    discord.InteractionResponseType.message_update,
    discord.InteractionResponseType.deferred_message_update,
)


class UpdatedReply:
    """The message a click updated in place, edited through that click's interaction token (the
    only way to edit a private reply)."""

    def __init__(self, interaction: discord.Interaction) -> None:
        self.interaction = interaction

    async def edit(self, **kwargs: Any) -> Any:
        return await self.interaction.edit_original_response(**kwargs)


def _bot_can_edit(interaction: Any, message: Any) -> bool:
    """Whether the bot's own token, which doesn't expire, can edit ``message``: a public message
    in a server channel the bot can see. (A private reply only takes an interaction's token.)"""
    flags = getattr(message, "flags", None)
    perms = getattr(interaction, "app_permissions", None)
    return (
        flags is not None
        and not flags.ephemeral
        and getattr(interaction, "guild_id", None) is not None
        and bool(getattr(perms, "view_channel", False))
    )


def owns_message(interaction: discord.Interaction) -> bool:
    """Whether a click may change the message it was made on: a private reply (only the clicker
    sees it), or the reply to a command the clicker ran. Anyone else gets their own
    private copy instead of changing a message everyone sees."""
    message = getattr(interaction, "message", None)
    if message is None or message.flags.ephemeral:
        return True
    meta = getattr(message, "interaction_metadata", None)
    runner = getattr(meta, "user", None)
    return runner is not None and runner.id == interaction.user.id


class ExpiringView(discord.ui.View):
    """A view whose buttons and menus are greyed out when it times out, instead of failing with
    "This interaction failed". ``remember`` keeps the message it's on, and every click refreshes
    that: a public message is then also edited with the bot's own token, which doesn't expire. A
    private one can only be edited through an interaction's token, which works for 15 minutes
    after that interaction, so such a view times out early rather than outlive the newest token
    that can edit it (its timeout restarts on every click). Persistent buttons (``DynamicItem``)
    beside its own keep working when it ends, see ``_keep_persistent``."""

    message: Any = None  # edited at the timeout: the reply, through an interaction's token
    message_expires: datetime | None = None  # when that token stops working (None: not known)
    channel_message: Any = None  # the same message when public, edited with the bot's own token
    _cutoff: asyncio.TimerHandle | None = None
    _greying: asyncio.Task | None = None
    _client: discord.Client | None = None  # the bot, from the interactions this view has seen
    _persistent: frozenset[type[discord.ui.DynamicItem]] = frozenset()  # every kind it has carried

    def add_item(self, item: discord.ui.Item) -> Self:
        super().add_item(item)
        if isinstance(item, discord.ui.DynamicItem):
            self._persistent |= {type(item)}
        return self

    def expiring_items(self) -> list[discord.ui.Item]:
        """The controls that stop working at the timeout (all of them; a view that also carries
        persistent buttons, which keep working, names just its own)."""
        return list(self.children)

    def _keep_persistent(self) -> None:
        """Register this view's persistent buttons again. discord.py registers each kind once, for
        every message, but takes that back when a view that also has controls of its own ends, or
        when an edit drops the button: it then fails on all messages until the bot next shows one
        or restarts."""
        if not self._persistent:
            return
        if self._client is None:
            log.warning(
                "%s ended before it saw an interaction (see remember), so its persistent buttons may "
                "fail on every message now: %s",
                type(self).__name__,
                ", ".join(sorted(cls.__name__ for cls in self._persistent)),
            )
            return
        self._client.add_dynamic_items(*self._persistent)

    def stop(self) -> None:
        super().stop()
        self._keep_persistent()

    def at_timeout(self) -> dict[str, Any]:
        """What the message is edited to at the timeout: the same, with greyed-out controls."""
        for item in self.expiring_items():
            if hasattr(item, "disabled"):
                item.disabled = True
        return {"view": self}

    async def on_timeout(self) -> None:
        self._keep_persistent()  # first: the edit below can take long, or fail
        self._cancel_cutoff()
        final = self.at_timeout()
        for target in self._edit_targets():
            try:
                await target.edit(**final)
                return
            except discord.HTTPException:
                continue

    def _edit_targets(self) -> list[Any]:
        """What can still edit the message: the interaction token while it works (whatever the
        bot may see), then the bot's own token."""
        out = []
        expires = self.message_expires
        if self.message is not None and (expires is None or discord.utils.utcnow() < expires):
            out.append(self.message)
        if self.channel_message is not None and self.channel_message is not self.message:
            out.append(self.channel_message)
        return out

    async def remember(self, interaction: discord.Interaction, sent: Any = None) -> None:
        """Keep the message this view was sent with: ``sent`` (what ``followup.send`` returned),
        else the interaction's original response."""
        self._client = interaction.client
        if sent is not None and hasattr(sent, "edit"):
            message = sent
        else:
            original = getattr(interaction, "original_response", None)
            if original is None:
                return
            try:
                message = await original()
            except discord.HTTPException:
                message = None
        self.message = message
        self.message_expires = getattr(interaction, "expires_at", None) if message is not None else None
        partial = getattr(getattr(interaction, "channel", None), "get_partial_message", None)
        mid = getattr(message, "id", None)
        if partial is not None and mid is not None and _bot_can_edit(interaction, message):
            self.channel_message = partial(mid)
        self._schedule_cutoff()

    async def _scheduled_task(self, item: discord.ui.Item, interaction: discord.Interaction) -> None:
        # discord.py runs each click through here (checks, timeout refresh, the item's callback).
        self._client = interaction.client  # first: the callback may end the view
        await super()._scheduled_task(item, interaction)
        self._keep_persistent()
        self._note_click(interaction)

    def _note_click(self, interaction: discord.Interaction) -> None:
        """After a click: the message it came from, when the bot's own token can edit that, and
        the click's token, when the click updated the message in place (it then edits it for the
        next 15 minutes)."""
        message = getattr(interaction, "message", None)
        if message is not None and _bot_can_edit(interaction, message):
            self.channel_message = message
        if getattr(getattr(interaction, "response", None), "type", None) in _UPDATES_IN_PLACE:
            self.message = UpdatedReply(interaction)
            self.message_expires = getattr(interaction, "expires_at", None)
        self._schedule_cutoff()

    def _schedule_cutoff(self) -> None:
        """When only an interaction token can edit the message, time the view out a minute before
        that token runs out (the usual timeout still comes first when it's sooner)."""
        self._cancel_cutoff()
        expires = self.message_expires
        if self.timeout is None or self.is_finished() or self.channel_message is not None:
            return
        if self.message is None or expires is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = (expires - TOKEN_MARGIN - discord.utils.utcnow()).total_seconds()
        self._cutoff = loop.call_later(max(delay, 0), self._time_out_now)

    def _cancel_cutoff(self) -> None:
        if self._cutoff is not None:
            self._cutoff.cancel()
            self._cutoff = None

    def _time_out_now(self) -> None:
        self._cutoff = None
        if self.is_finished():
            return
        self.stop()
        self._greying = asyncio.create_task(self.on_timeout())
