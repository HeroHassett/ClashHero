"""/todo (what your accounts still have to do right now) and /inactive (members not seen lately)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import timedelta
from itertools import groupby
from typing import Any

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog, clans_text, make_log_public
from clashhero.cogs._info_embeds import ago
from clashhero.cogs._live_embeds import clan_row_header
from clashhero.cogs._log_embeds import player_ref, th_icon
from clashhero.cogs._options import CLAN_OPTION
from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH, name_room, rank_table
from clashhero.repos import todo as T
from clashhero.repos.capital import counted_since
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import not_on_server
from clashhero.utils.checks import require
from clashhero.utils.fmt import (
    MISSING,
    and_list,
    chunk_lines,
    make_embed,
    plain_name,
    plain_text,
    role_name,
    ts,
)
from clashhero.utils.resolve import ResolveError, clan_autocomplete, no_accounts, resolve_clan
from clashhero.utils.seasons import utcnow
from clashhero.utils.style import ICONS, fail_embed, ok_embed

MAX_PAGES = 5  # /todo messages at most (one embed each)
PAGE_LIMIT = 4000  # characters of an embed description
MAX_ROWS = 60
# What each kind of to-do counts, and its game icon (an ICONS key; ranked uses the league's icon).
KIND_NOUN = {"war": "war attack", "cwl": "CWL attack", "ranked": "attack", "raid": "raid attack"}
KIND_ICON = {"war": "war", "cwl": "cwl", "ranked": "trophy", "raid": "capital", "games": "games"}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def item_icon(item: T.TodoItem) -> str:
    if item.kind == "ranked" and (league := EMOJIS.league(item.label)):
        return league
    return ICONS[KIND_ICON[item.kind]] if item.kind in KIND_ICON else "•"


def item_line(item: T.TodoItem) -> str:
    """One line of /todo with the kind's game icon, e.g.
    "⚔ **1** of 2 war attacks left in **Main** · ends <t:..:R>"."""
    where = f" in **{discord.utils.escape_markdown(item.label)}**" if item.label else ""
    if item.kind == "games":
        text = f"**{item.done:,}**/{item.total:,} Clan Games points · ends {ts(item.ends_at)}"
    elif item.total is None:
        text = f"**{item.done}** {'attack' if item.done == 1 else 'attacks'} {item.period}".rstrip() + where
    else:
        noun = KIND_NOUN.get(item.kind, "attack")
        period = f" {item.period}" if item.period else ""
        verb = "resets" if item.kind == "ranked" else "ends"
        text = (
            f"**{item.left}** of {_plural(item.total, noun)} left{period}{where} · {verb} {ts(item.ends_at)}"
        )
    return f"{item_icon(item)} {text}"


def account_block(acc: T.AccountTodo) -> list[str]:
    """The account (Town Hall icon, name linked to the profile, tag), then what it has left."""
    head = " ".join(x for x in (th_icon(acc.town_hall), f"**{player_ref(acc.name, acc.player_tag)}**") if x)
    head += f" ({acc.player_tag})"
    if acc.all_done:
        head += f" · {ICONS['done']} All done"
    elif not acc.pending:
        head += " · nothing left that I can see"
    return [head, *(item_line(i) for i in acc.items)]


def small_lines(accounts: Sequence[T.AccountTodo]) -> list[str]:
    """What the page can't count, or not from the start: each thing once."""

    def names(part: str) -> str:
        return ", ".join(plain_name(a.name, a.player_tag) for a in accounts if part in a.unseen)

    lines = []
    if ranked := names("ranked"):
        lines.append(f"-# Not counted: ranked attacks below Dragon League 28 ({ranked}).")
    if elsewhere := names("clan"):
        lines.append(f"-# Not counted: wars and raids in clans ClashHero doesn't follow ({elsewhere}).")
    if hidden := list(dict.fromkeys(plain_name(a.clan) for a in accounts if "wars" in a.unseen)):
        why = "its war log is private" if len(hidden) == 1 else "their war logs are private"
        lines.append(f"-# Not counted: wars of {clans_text(hidden)}, {why}. {make_log_public(len(hidden))}")
    late = [(i.since, plain_name(a.name, a.player_tag)) for a in accounts for i in a.items if i.since]
    for _, day in groupby(sorted(late, key=lambda x: x[0]), lambda x: x[0].date()):
        since, who = zip(*day, strict=True)
        lines.append(
            f"-# Clan Games points count from {ts(since[0], 'D')}, when ClashHero began to follow "
            f"{and_list([f'**{name}**' for name in who])}."
        )
    return lines


def todo_pages(accounts: Sequence[T.AccountTodo], limit: int = PAGE_LIMIT) -> list[str]:
    """Account blocks (those with something left first) packed into descriptions of at most
    ``limit`` characters, a blank line between accounts."""
    pages: list[str] = []
    cur = ""
    for acc in sorted(accounts, key=lambda a: not a.pending):
        block = "\n".join(account_block(acc))[:limit]
        if cur and len(cur) + 2 + len(block) > limit:
            pages.append(cur)
            cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
    if cur:
        pages.append(cur)
    return pages


def inactive_table(rows: Sequence[Mapping[str, Any]], now, limit: int = 3600) -> str:
    """Last seen (left out when nobody was), Town Hall, role, then the name LAST (a name can't be lined
    up exactly in Discord's code font, so nothing comes after it). It fits a small phone."""
    data = [
        (ago(r["last_seen"], now), r["town_hall"] or MISSING, role_name(r["clan_role"]), r["name"])
        for r in rows
    ]
    heads, left = ["SEEN", "TH", "ROLE", "NAME"], (0, 2)
    if not any(r["last_seen"] for r in rows):
        data, heads, left = [r[1:] for r in data], heads[1:], (1,)
    room = name_room(data, heads, gap=1, width=SMALL_PHONE_WIDTH)
    return rank_table(data, heads, limit=limit, name_width=room, left=left, gap=1)


def ping_lines(
    rows: Sequence[Mapping[str, Any]], links: Mapping[str, int], absent: Collection[int] = ()
) -> tuple[list[str], list[str], int]:
    """Mentions grouped per Discord user (``<@id> Name, Name``), the names whose user is ``absent`` from
    the server, and how many rows aren't linked."""
    by_user: dict[int, list[str]] = {}
    away, unlinked = [], 0
    for r in rows:
        uid, name = links.get(r["player_tag"]), plain_name(r["name"], r["player_tag"])
        if uid is None:
            unlinked += 1
        else:
            (away if uid in absent else by_user.setdefault(uid, [])).append(name)
    return [f"<@{uid}> " + ", ".join(names) for uid, names in by_user.items()], away, unlinked


class Todo(BaseCog):
    @app_commands.command(name="todo", description="What your linked accounts still have to do right now")
    @app_commands.describe(user="Whose accounts to check (default: yours)")
    async def todo(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        target = user or interaction.user
        tags = await self.db.get_linked_tags(target.id)
        if not tags:
            raise ResolveError(no_accounts(interaction, target.id, "Use `/link create` first."))
        accounts = await T.account_todos(self.db, tags, utcnow())
        if left := sum(a.pending for a in accounts):
            summary = f"**{left}** of {_plural(len(accounts), 'account')} with something left to do."
        elif all(a.all_done for a in accounts):
            summary = f"{ICONS['done']} All done. Nothing left right now."
        else:
            summary = "Nothing left that I can see."
        small = "\n".join(small_lines(accounts))[: PAGE_LIMIT // 2]
        pages = todo_pages(accounts, PAGE_LIMIT - len(summary) - len(small) - 4)
        shown = pages[:MAX_PAGES]
        if small:
            shown[-1] += f"\n\n{small}"
        embeds = []
        for i, page in enumerate(shown, 1):
            suffix = f" ({i}/{len(shown)})" if len(shown) > 1 else ""
            embed = await make_embed(
                self.bot,
                interaction.guild_id,
                title=f"To-do · {plain_text(target.display_name)}{suffix}",
                description=f"{summary}\n\n{page}" if i == 1 else page,
            )
            embeds.append(embed)
        if len(pages) > MAX_PAGES:
            embeds[-1].set_footer(text=f"Some of the {len(accounts)} linked accounts aren't shown")
        await interaction.response.send_message(embed=embeds[0])
        for embed in embeds[1:]:
            await interaction.followup.send(embed=embed)

    @app_commands.command(name="inactive", description="Clan members who haven't been seen for a while")
    @app_commands.describe(
        clan=CLAN_OPTION,
        days="Not seen for at least this many days (default: 3)",
        ping="Ping their linked Discord users (Bot Managers only; default: no)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.guild_only()
    async def inactive(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        days: app_commands.Range[int, 1, 365] = 3,
        ping: bool = False,
    ) -> None:
        if ping:
            await require(interaction, "bot")
        tag = await resolve_clan(interaction, clan)
        clan_row = await self.db.get_clan_row(tag)
        clan_name = discord.utils.escape_markdown(clan_row["name"] if clan_row and clan_row["name"] else tag)
        now = utcnow()
        members = await T.clan_member_activity(self.db, tag)
        if not members:
            raise ResolveError(f"No member data for {clan_name} yet. Try again in a few minutes.")
        start = now - timedelta(days=days)
        tracked = await counted_since(self.db, tag, start)
        rows = T.pick_inactive(members, now, days, tracked)
        # Followed for less time than that: only what happened since then can be told.
        began = ts(tracked, "D") if tracked is not None and tracked > start else None
        period = f"since {began}, when ClashHero started tracking this clan" if began else ""
        if not rows:
            seen = period or f"in the last {_plural(days, 'day')}"
            await interaction.response.send_message(
                embed=ok_embed(f"Everyone in **{clan_name}** has been seen {seen}.")
            )
            return
        if began and now - tracked < timedelta(days=1):
            text = f"ClashHero started tracking **{clan_name}** {ts(tracked)}"
            embed = await make_embed(
                self.bot, interaction.guild_id, description=f"{text}, so it can't tell yet who's inactive."
            )
            await interaction.response.send_message(embed=embed)
            return
        body = inactive_table(rows[:MAX_ROWS], now)
        more = f" (showing {MAX_ROWS})" if len(rows) > MAX_ROWS else ""
        head = f"**{len(rows)}** of {_plural(len(members), 'member')} not seen "
        head += f"{period}{more}." if began else f"for **{days}+** days{more}"
        embed = await make_embed(
            self.bot,
            interaction.guild_id,
            title="Not seen yet" if began else f"Inactive {days}+ days",
            description=f"{head}\n{body}",
        )
        clan_row_header(embed, clan_row, tag)
        footer = "Last seen is estimated from observed activity."
        if any(r["last_seen"] for r in rows):  # else the table has no such column
            footer += " — means not seen since tracking began."
        embed.set_footer(text=footer)
        if not ping:
            await interaction.response.send_message(embed=embed)
            return
        links = await self.db.links_for_tags([r["player_tag"] for r in rows])
        absent = await not_on_server(interaction.guild, links.values())
        lines, away, unlinked = ping_lines(rows, links, absent)
        if not lines:
            why = "None of them have a linked Discord account on this server, so nobody was pinged."
            await interaction.response.send_message(embeds=[embed, fail_embed(why)])
            return
        head = f"Not seen in {clan_name} {f'since {began}' if began else f'for {days}+ days'}:"
        if away:
            lines.append("Not on this server: " + ", ".join(away))
        if unlinked:
            lines.append(f"({unlinked} more not linked)")
        chunks = chunk_lines([head, *lines], limit=1900)
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
        await interaction.response.send_message(chunks[0], embed=embed, allowed_mentions=mentions)
        for text in chunks[1:]:
            await interaction.followup.send(text, allowed_mentions=mentions)


async def setup(bot) -> None:
    await bot.add_cog(Todo(bot))
