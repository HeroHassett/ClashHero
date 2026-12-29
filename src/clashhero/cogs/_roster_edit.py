"""Editing a roster's players as lists. ⚙️ on the post, **Edit players** under a new roster and
``/roster manage players`` open a form with a box per group that starts with the group's players: a
deleted line removes a player, a line in another box moves them, a new tag adds them. What would
change is shown first and saved on a press.

What a manager sends back is compared with what the form started with, not with the roster: whoever
signs up or opts out while they're typing stays as they chose.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import discord

from clashhero.cogs import _roster_pass_on as pass_on
from clashhero.cogs import _roster_views as views
from clashhero.cogs._base import send_error
from clashhero.cogs._log_embeds import arrow
from clashhero.cogs._push_views import clan_members
from clashhero.cogs._roster_views import EphemeralView, md_name, names_text, safe_name, show_private
from clashhero.repos import rosters as repo
from clashhero.repos import war as war_repo
from clashhero.repos.push_text import players_text, read_players
from clashhero.repos.roster_pass_on import lineup_made
from clashhero.utils.checks import require
from clashhero.utils.fmt import clip, guild_color
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import SEP, fail_embed, ok_embed

BOXES = 5  # in one form (Discord's limit)
BOX_MAX = 4000  # characters in a box (Discord's limit)
LABEL_MAX = 45  # characters of a form's title and of a box's label (Discord's limit)
NAMES_ROOM = 2400  # characters of names in the page that asks, shared by its lists
HOW = "One tag per line. Delete a line to remove that player, or move it to another group's box."
NO_GROUP = {"id": 0, "name": "No group", "managers_only": 0}  # who is left of a deleted group


@dataclass(frozen=True)
class Lists:
    """The groups in a form, who was in which when it was opened (tag → group), and what's in the boxes."""

    roster_id: int
    groups: tuple[Mapping[str, Any], ...]
    start: Mapping[str, int]
    text: Mapping[int, str]
    without: str | None = None  # a group there was no box left for


def box_text(players: Mapping[str, str]) -> str:
    """A "#TAG Name" line for each player; only the tags when the names don't fit in a box."""
    text = players_text(players)
    return text if len(text.encode("utf-16-le")) // 2 <= BOX_MAX else "\n".join(players)


async def _groups(db, roster_id: int) -> list[Mapping[str, Any]]:
    """The roster's groups, and "No group" when somebody is in none."""
    groups: list[Mapping[str, Any]] = list(await repo.list_groups(db, roster_id))
    if None in await repo.group_counts(db, roster_id):
        groups.append(NO_GROUP)
    return groups


async def _lists(db, roster, groups: Sequence[Mapping[str, Any]]) -> Lists:
    ids = {g["id"] for g in groups}
    members = repo.sort_members(await repo.list_members(db, roster["id"]), roster["sort_by"])
    start = {m["player_tag"]: gid for m in members if (gid := m["group_id"] or 0) in ids}
    names = {m["player_tag"]: safe_name(m["name"], "") for m in members}
    text = {gid: box_text({t: names[t] for t, g in start.items() if g == gid}) for gid in ids}
    return Lists(roster["id"], tuple(groups), start, text)


async def _roster(interaction: discord.Interaction, roster_id: int):
    """The roster, for a roster manager."""
    await require(interaction, "roster")
    roster = await repo.get_roster(interaction.client.db, roster_id)
    if roster is None:
        raise ResolveError("That roster no longer exists.")
    return roster


async def open_form(interaction: discord.Interaction, roster_id: int) -> None:
    """Open the form for a roster manager; with more groups than it has boxes, ask which ones first. If
    only "Not participating" is too many (a CWL roster's groups are six), the form goes without: that's
    an answer players give themselves."""
    roster = await _roster(interaction, roster_id)
    groups = await _groups(interaction.client.db, roster_id)
    if not groups:
        raise ResolveError(
            f"**{md_name(roster['name'])}** has no groups. Add one with `/roster groups create`."
        )
    sitting = [g for g in groups if repo.is_not_participating(g["name"])]
    without = sitting[0]["name"] if len(groups) - 1 == BOXES and sitting else None
    if without is not None:
        groups.remove(sitting[0])
    if len(groups) > BOXES:
        color = await guild_color(interaction.client, interaction.guild_id)
        text = f"Which groups of **{md_name(roster['name'])}** do you want to edit? Pick up to {BOXES}."
        await show_private(
            interaction, discord.Embed(description=text, color=color), GroupsMenu(roster_id, groups)
        )
        return
    lists = replace(await _lists(interaction.client.db, roster, groups), without=without)
    await interaction.response.send_modal(PlayersForm(roster["name"], lists))


class GroupsMenu(EphemeralView):
    """The groups to edit, of a roster with more than a form has boxes."""

    def __init__(self, roster_id: int, groups: Sequence[Mapping[str, Any]]) -> None:
        super().__init__(timeout=600)
        self.roster_id = roster_id
        options = [
            discord.SelectOption(label=clip(safe_name(g["name"]), 100), value=str(g["id"])) for g in groups
        ]
        self.menu = discord.ui.Select(placeholder="Pick groups", max_values=BOXES, options=options)
        self.menu.callback = self._picked
        self.add_item(self.menu)

    async def _picked(self, interaction: discord.Interaction) -> None:
        roster = await _roster(interaction, self.roster_id)
        db = interaction.client.db
        groups = [g for g in await _groups(db, self.roster_id) if str(g["id"]) in self.menu.values]
        if not groups:
            raise ResolveError("Those groups no longer exist.")
        await interaction.response.send_modal(PlayersForm(roster["name"], await _lists(db, roster, groups)))


class PlayersForm(discord.ui.Modal):
    """A box per group. Sending it saves nothing: it leads to a page that says what would change.
    ``page``: the one it was opened from, which the next one replaces."""

    def __init__(self, name: str, lists: Lists, page: ChangesPage | None = None) -> None:
        super().__init__(title=clip(f"Players{SEP}{safe_name(name)}", LABEL_MAX), timeout=3600)
        self.lists, self.page = lists, page
        self.boxes: dict[int, discord.ui.TextInput] = {}
        for g in lists.groups:
            box = discord.ui.TextInput(
                style=discord.TextStyle.paragraph,
                required=False,
                max_length=BOX_MAX,
                default=lists.text[g["id"]] or None,
                placeholder="#2PP0JCCL",
            )
            label = clip(safe_name(g["name"]), LABEL_MAX)
            how = None if self.boxes else HOW  # said once, above the first
            if lists.without and g is lists.groups[-1]:
                how = clip(f"For {safe_name(lists.without)}, use /roster manage move.", 100)
            self.add_item(discord.ui.Label(text=label, description=how, component=box))
            self.boxes[g["id"]] = box

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await require(interaction, "roster")
        lists = replace(self.lists, text={gid: box.value for gid, box in self.boxes.items()})
        if self.page is not None:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        await _show_changes(interaction, lists)
        if self.page is not None:
            self.page.stop()  # or its timeout would grey out the new page's buttons

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await send_error(interaction, error)


async def _show_changes(interaction: discord.Interaction, lists: Lists) -> None:
    db = interaction.client.db
    roster = await _roster(interaction, lists.roster_id)
    names = await clan_members(db, roster["clan_tag"])
    names |= {m["player_tag"]: m["name"] or "" for m in await repo.list_members(db, roster["id"])}
    read = {gid: read_players(text, names) for gid, text in lists.text.items()}
    edits = repo.read_edits(lists.start, {gid: [t for t, _ in r.players] for gid, r in read.items()})
    names |= await war_repo.player_names(db, [t for t in edits.placed if t not in names])
    embed = changes_embed(
        roster,
        lists,
        edits,
        names,
        [problem for r in read.values() for problem in r.problems],
        color=await guild_color(interaction.client, interaction.guild_id),
    )
    page = ChangesPage(lists, edits, embed)
    await interaction.edit_original_response(embed=embed, view=page)
    page.origin = interaction


def changes_embed(
    roster,
    lists: Lists,
    edits: repo.Edits,
    names: Mapping[str, str | None],
    unread: Sequence[str],
    *,
    color: discord.Color | None,
) -> discord.Embed:
    """Who would be removed, added and moved, and what in the boxes couldn't be read."""
    parts: list[tuple[str, Sequence[str]]] = [(f"{arrow('down')} **Removed**", edits.removed)]
    for g in lists.groups:
        here = [t for t, gid in edits.placed.items() if gid == g["id"]]
        group = md_name(g["name"])
        parts.append((f"{arrow('up')} **Added to {group}**", [t for t in here if t not in lists.start]))
        parts.append((f"**Moved to {group}**", [t for t in here if t in lists.start]))
    parts = [(heading, tags) for heading, tags in parts if tags]

    def named(tags: Sequence[str]) -> str:
        return names_text([safe_name(names.get(t), t) for t in tags], NAMES_ROOM // max(1, len(parts)))

    name = md_name(roster["name"])
    lines = [f"Save these changes to **{name}**?" if parts else f"Nothing would change on **{name}**."]
    for heading, tags in parts:
        lines += ["", f"{heading} · {len(tags)}", named(tags)]
    if edits.twice:
        verb = "is" if len(edits.twice) == 1 else "are"
        lines += ["", f"-# {named(edits.twice)} {verb} in two boxes, so check the group above."]
    if unread:
        lines += ["", "⚠️ **I couldn't read this**", views.clip_lines(list(unread), 700)]
    return discord.Embed(description="\n".join(lines), color=color)


class ChangesPage(EphemeralView):
    """What would change, with **Save** and a way back to the form."""

    def __init__(self, lists: Lists, edits: repo.Edits, embed: discord.Embed) -> None:
        super().__init__(timeout=600)
        self.lists, self.edits, self.embed = lists, edits, embed
        if not (edits.removed or edits.placed):
            self.remove_item(self.save)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.success)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.once(interaction, lambda: self._save(interaction))

    async def _save(self, interaction: discord.Interaction) -> None:
        roster = await _roster(interaction, self.lists.roster_id)
        groups = {g["id"]: g for g in await repo.list_groups(interaction.client.db, roster["id"])}
        groups[0] = NO_GROUP
        if not groups.keys() >= set(self.edits.placed.values()):
            raise ResolveError("A group of this roster was deleted meanwhile. Open the lists again.")
        saving = discord.Embed(description=f"Saving **{md_name(roster['name'])}**…", color=self.embed.color)
        await interaction.response.edit_message(embed=saving, view=None)
        try:
            done = await save_edits(interaction, roster, self.edits, self.lists.start, groups)
        except Exception:  # said below the page, which can be sent again
            await interaction.edit_original_response(embed=self.embed, view=self)
            raise
        self.stop()
        await interaction.edit_original_response(embed=done)
        if await lineup_made(interaction.client.db, roster["id"]):
            rest = await pass_on.offered(interaction, roster, pass_on.alone)
            if rest is not None:
                await interaction.edit_original_response(embed=done, view=rest)
                rest.origin = interaction

    @discord.ui.button(label="Edit again", style=discord.ButtonStyle.secondary)
    async def again(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        roster = await _roster(interaction, self.lists.roster_id)
        await interaction.response.send_modal(PlayersForm(roster["name"], self.lists, self))


async def save_edits(
    interaction: discord.Interaction,
    roster,
    edits: repo.Edits,
    start: Collection[str],
    groups: Mapping[int, Mapping[str, Any]],
) -> discord.Embed:
    """Remove, move and add players by the same rules as the commands. Only a place in a group that
    managers fill is a manager's placement: any other is an answer the player can still change."""
    bot, guild, actor = interaction.client, interaction.guild, interaction.user
    removed = await views.opt_out(bot, guild, roster, edits.removed, actor=actor) if edits.removed else []
    added = moved = 0
    errors: list[str] = []
    out = views.sitting_out_ids(groups.values())
    for gid in sorted(set(edits.placed.values()), key=lambda gid: gid not in out):  # they free places
        tags = [t for t, g in edits.placed.items() if g == gid]
        by_manager = bool(groups[gid]["managers_only"])
        if here := [t for t in tags if t in start]:
            res = await views.move_members(
                bot, guild, roster, roster, here, actor=actor, group_id=gid or None, by_manager=by_manager
            )
            moved += len(res.moved)
            errors += res.errors
        if new := [t for t in tags if t not in start]:
            signed = await views.signup(
                bot,
                guild,
                roster,
                new,
                actor=actor,
                group_id=gid or None,
                as_manager=True,
                placed_by_manager=by_manager,
            )
            added += len(signed.added)
            moved += len(signed.moved)
            errors += signed.errors
    counts = ((len(removed), "removed"), (added, "added"), (moved, "moved"))
    done = SEP.join(f"{n} {what}" for n, what in counts if n)
    name = md_name(roster["name"])
    if not done:
        why = f"\n\n{views.skipped_text(errors)}" if errors else ""
        return fail_embed(f"Nothing changed on **{name}**.{why}")
    return ok_embed(views.with_skipped(f"Saved **{name}**: {done}.", "Not changed:", errors))
