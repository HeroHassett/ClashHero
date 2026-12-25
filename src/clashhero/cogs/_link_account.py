"""Which player are you? Menus with a clan's players nobody has linked yet, a form for any other tag,
and a question before the link is made. A clan goes in and a linked account comes out: whoever asked
goes on from there in the same message (see ``Accounts.which_player``)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from clashhero.cogs._accounts_ui import MAX_OPTIONS
from clashhero.cogs._base import send_error
from clashhero.cogs._roster_views import EphemeralView, md_name, menu_name, player_options, player_text
from clashhero.services.emojis import EMOJIS
from clashhero.utils.checks import has_permission
from clashhero.utils.fmt import clip
from clashhero.utils.resolve import parse_tag
from clashhero.utils.tags import player_links_to_tags

if TYPE_CHECKING:
    from clashhero.cogs.accounts import Accounts

TIMEOUT = 600  # seconds: some have to look their tag up in the game
MAX_MENUS = 4  # the button needs the fifth row
TITLE_NAME = 40  # columns of each name in a menu's title


@dataclass(frozen=True)
class Asked:
    """What the pages ask and where they lead. ``after``: a sentence on what can be done then;
    ``then``: does it, answering in the message of the interaction it gets; ``too_late``: what a page
    says when nobody has answered in time."""

    cog: Accounts
    clan_tag: str
    clan_name: str
    color: discord.Color | None
    after: str
    then: Callable[[discord.Interaction], Awaitable[None]]
    too_late: str


class _Page(EphemeralView):
    """One page of the message; the next one takes its place."""

    def __init__(self, asked: Asked) -> None:
        super().__init__(timeout=TIMEOUT)
        self.asked = asked

    def embed(self) -> discord.Embed:
        raise NotImplementedError

    def at_timeout(self) -> dict[str, Any]:
        return {"embed": discord.Embed(description=self.asked.too_late, color=self.asked.color), "view": None}

    async def turn_to(self, interaction: discord.Interaction, page: _Page) -> None:
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=page.embed(), view=page)
        else:
            await interaction.response.edit_message(embed=page.embed(), view=page)
        page.origin = interaction
        self.stop()  # or its timeout would end the new page


class PlayerList(_Page):
    """The clan's players nobody has linked, and a button for whoever isn't among them."""

    def __init__(self, asked: Asked, players: Sequence[Mapping[str, Any]]) -> None:
        super().__init__(asked)
        self.players = {p["player_tag"]: p for p in players[: MAX_OPTIONS * MAX_MENUS]}
        listed = list(self.players.values())
        parts = [listed[i : i + MAX_OPTIONS] for i in range(0, len(listed), MAX_OPTIONS)]
        for part in parts:
            first, last = (clip(menu_name(p), TITLE_NAME) for p in (part[0], part[-1]))
            self.add_item(_PlayerMenu(part, f"{first} … {last}" if len(parts) > 1 else "Pick your player"))
        button: discord.ui.Button = discord.ui.Button(
            label="I'm not on the list" if listed else "Type my player tag",
            style=discord.ButtonStyle.secondary if listed else discord.ButtonStyle.primary,
        )
        button.callback = self._type_tag
        self.add_item(button)

    def embed(self) -> discord.Embed:
        ask = f"Which player in **{md_name(self.asked.clan_name)}** are you?"
        if not self.players:
            ask = "Which Clash of Clans account is yours?"
        return discord.Embed(
            description=f"{ask}\nYou only do this once. {self.asked.after}", color=self.asked.color
        )

    async def _type_tag(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TagForm(self))


class _PlayerMenu(discord.ui.Select):
    def __init__(self, players: Sequence[Mapping[str, Any]], title: str) -> None:
        super().__init__(placeholder=title, options=player_options(players))

    async def callback(self, interaction: discord.Interaction) -> None:
        page: PlayerList = self.view  # type: ignore[assignment]
        p = page.players[self.values[0]]
        about = await question(interaction, page.asked, p["player_tag"], p["name"], p["town_hall"])
        await page.turn_to(interaction, about)


class TagForm(discord.ui.Modal):
    """The tag of a player who isn't on the list."""

    def __init__(self, page: PlayerList) -> None:
        super().__init__(title="Which player are you?", timeout=3600)
        self.page = page
        # Long enough for the link the game shares, which some paste instead.
        self.tag = discord.ui.TextInput(placeholder="#TAG", max_length=100)
        self.add_item(
            discord.ui.Label(
                text="Your player tag",
                description="In the game, tap your name on your profile to copy it",
                component=self.tag,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        tag = parse_tag(player_links_to_tags(self.tag.value))
        await interaction.response.defer()  # the game may take a moment to answer
        player = await interaction.client.coc.get_player(tag)
        about = await question(interaction, self.page.asked, player.tag, player.name, player.town_hall)
        await self.page.turn_to(interaction, about)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await send_error(interaction, error)


async def question(
    interaction: discord.Interaction, asked: Asked, tag: str, name: str | None, town_hall: int | None
) -> Question:
    """Ask about that player. A Links Manager may take somebody's account over, so they hear whose it
    is; ``Accounts.link_account`` refuses it to everybody else."""
    link = await asked.cog.db.get_link(tag)
    owner = link["discord_user_id"] if link and not link["verified"] else interaction.user.id
    takes_it = (
        owner != interaction.user.id
        and await has_permission(interaction, "links")
        and await asked.cog._may_manage_link(interaction, owner)
    )
    return Question(asked, tag, name, town_hall, owner if takes_it else None)


class Question(_Page):
    """Is that you? A wrong name in a long list is tapped easily. ``owner``: who has the account now, if a
    yes takes it from them."""

    def __init__(
        self, asked: Asked, tag: str, name: str | None, town_hall: int | None, owner: int | None
    ) -> None:
        super().__init__(asked)
        self.tag, self.name, self.town_hall, self.owner = tag, name, town_hall, owner

    def embed(self) -> discord.Embed:
        who = f"{EMOJIS.town_hall(self.town_hall)} {player_text(self.name, self.tag)}".strip()
        if self.town_hall:
            who += f", Town Hall {self.town_hall}"
        text = f"Are you {who}?"
        if self.owner:
            text += f"\nIt's linked to <@{self.owner}> now. **Yes** moves it to you."
        return discord.Embed(description=text, color=self.asked.color)

    @discord.ui.button(label="Yes, that's me", style=discord.ButtonStyle.success)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        async def linked(player: Any, before: Any) -> None:
            self.stop()
            await self.asked.then(interaction)

        link = self.asked.cog.link_account
        await self.once(interaction, lambda: link(interaction, self.tag, interaction.user, linked))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_to(interaction, await player_list(self.asked))


async def player_list(asked: Asked) -> PlayerList:
    """The first page, with the players who are free now, by name."""
    db = asked.cog.db
    rows = await db.clan_member_rows(asked.clan_tag)
    linked = await db.links_for_tags(r["player_tag"] for r in rows)
    free = [r for r in rows if r["player_tag"] not in linked]
    return PlayerList(asked, sorted(free, key=lambda p: (menu_name(p).casefold(), p["player_tag"])))
