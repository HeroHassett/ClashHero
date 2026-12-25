"""Which clan? What a command answers when it needs a clan, none was typed and the server has several:
a menu of them, which goes on with the command."""

from __future__ import annotations

import copy
import logging
from collections.abc import Mapping, Sequence
from typing import Any

import discord

from clashhero.cogs._base import send_error
from clashhero.utils.fmt import make_embed
from clashhero.utils.resolve import PickClan
from clashhero.utils.style import ICONS, SEP

log = logging.getLogger(__name__)

MAX_OPTIONS = 25  # Discord's limit for a menu
_OPTION = discord.AppCommandOptionType
_INNER = (_OPTION.subcommand.value, _OPTION.subcommand_group.value)


def _with_clan(typed: dict[str, Any], clan_tag: str) -> dict[str, Any]:
    """A command as Discord sent it, with ``clan_tag`` in its ``clan`` option."""
    typed = copy.deepcopy(typed)
    options = typed.setdefault("options", [])
    while options and options[0]["type"] in _INNER:  # /war remaining: "remaining" is inside "war"
        options = options[0].setdefault("options", [])
    options.append({"name": "clan", "type": _OPTION.string.value, "value": clan_tag})
    return typed


class WhichClan(discord.ui.View):
    """The server's clans in a menu, for whoever used the command ``asked``."""

    def __init__(self, asked: discord.Interaction, clans: Sequence[Mapping[str, Any]]) -> None:
        super().__init__(timeout=300)
        self.asked = asked
        options = [
            discord.SelectOption(
                label=(c["name"] or c["clan_tag"])[:100],
                value=c["clan_tag"],
                description=SEP.join(x for x in (c["alias"], c["clan_tag"]) if x)[:100],
                emoji=ICONS["clan"],
            )
            for c in clans[:MAX_OPTIONS]
        ]
        self.menu = discord.ui.Select(placeholder="Choose a clan", options=options)
        self.menu.callback = self.picked
        self.add_item(self.menu)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.asked.user.id

    async def picked(self, interaction: discord.Interaction) -> None:
        self.stop()
        # The click becomes the command with that clan typed. As a click, "thinking..." would have no
        # message of its own, and an answer meant to be private after it would be seen by everyone.
        interaction.type = discord.InteractionType.application_command
        interaction.data = _with_clan(self.asked.data, self.menu.values[0])
        interaction.message = None
        await interaction.client.tree._call(interaction)
        try:
            await self.asked.delete_original_response()
        except discord.HTTPException:
            pass  # they dismissed it themselves

    async def on_timeout(self) -> None:
        command = self.asked.command.qualified_name
        text = f"This menu ran out of time. Use `/{command}` again, or type a clan in its `clan` option."
        embed = await make_embed(
            self.asked.client, self.asked.guild_id, title="Which clan?", description=text
        )
        try:
            await self.asked.edit_original_response(embed=embed, view=None)
        except discord.HTTPException:
            pass


async def ask_which_clan(asked: discord.Interaction) -> None:
    clans = await asked.client.db.get_guild_clan_rows(asked.guild_id)
    text = "Pick one below. A manager can give each channel its own clan with `/setup channel`."
    if len(clans) > MAX_OPTIONS:
        text += (
            f"\nThese are the first {MAX_OPTIONS} of {len(clans)} clans. The `clan` option takes any of them."
        )
    embed = await make_embed(asked.client, asked.guild_id, title="Which clan?", description=text)
    await asked.response.send_message(embed=embed, view=WhichClan(asked, clans), ephemeral=True)


async def command_error(interaction: discord.Interaction, error: Exception) -> None:
    """What the bot does with every error of a command: ask which clan if that's all that's missing,
    else say what went wrong."""
    if isinstance(getattr(error, "original", error), PickClan) and not interaction.response.is_done():
        try:
            await ask_which_clan(interaction)
            return
        except discord.HTTPException as e:
            log.warning("Couldn't ask which clan /%s is for: %s", interaction.command.qualified_name, e)
    await send_error(interaction, error)
