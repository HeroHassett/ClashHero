"""War base layouts: register and post base cards, and track
which layouts have already been used in the current CWL so the clan doesn't repeat them."""

from __future__ import annotations

import io
import sqlite3
from collections.abc import Mapping
from pathlib import PurePath
from typing import Any

import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog, send_embeds
from clashhero.cogs._log_embeds import player_ref
from clashhero.cogs._war_embeds import cwl_season_label
from clashhero.db.database import Database
from clashhero.repos import bases as repo
from clashhero.services.emojis import EMOJIS
from clashhero.utils.checks import manager
from clashhero.utils.fmt import MISSING, guild_color, player_link, ts
from clashhero.utils.resolve import ResolveError, player_autocomplete
from clashhero.utils.seasons import cwl_season_id
from clashhero.utils.style import ICONS, SEP, chip, chip_width, list_embeds, ok_embed

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # what any server may upload
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def check_can_post(
    interaction: discord.Interaction, channel: discord.abc.GuildChannel | None, *, files: bool = False
) -> None:
    """Raise unless both the caller and the bot can see ``channel`` (default: where the command
    was run) and post there, so a command can't be used to post where its caller can't."""
    if channel is None:
        mine, bots = interaction.permissions, interaction.app_permissions
        where = "here"
    else:
        user, me = interaction.user, interaction.guild.me if interaction.guild else None
        mine = channel.permissions_for(user) if isinstance(user, discord.Member) else None
        bots = channel.permissions_for(me) if me is not None else None
        where = f"in {channel.mention}"
    if mine is not None and not (mine.view_channel and mine.send_messages):
        raise ResolveError(f"You can't send messages {where}, so I won't post there for you.")
    if bots is not None and not (bots.view_channel and bots.send_messages and bots.embed_links):
        raise ResolveError(f"I need View Channel, Send Messages and Embed Links {where}.")
    if files and bots is not None and not bots.attach_files:
        raise ResolveError(f"I need Attach Files {where} to post the base's screenshot.")


async def read_image(image: discord.Attachment) -> tuple[str, bytes]:
    """(file name, bytes) of an uploaded screenshot, checked to be an image of a sane size."""
    ext = PurePath(image.filename).suffix.lower()
    if ext not in IMAGE_TYPES or not (image.content_type or "image/").startswith("image/"):
        raise ResolveError("The image should be a PNG, JPEG, WebP or GIF screenshot.")
    if image.size > MAX_IMAGE_BYTES:
        raise ResolveError("That image is too big (10 MB at most).")
    return f"base{ext}", await image.read()


async def save_image(db: Database, base_id: int, filename: str, data: bytes) -> None:
    await db.execute(
        "INSERT INTO base_images (base_id, filename, data) VALUES (?, ?, ?) "
        "ON CONFLICT (base_id) DO UPDATE SET filename = excluded.filename, data = excluded.data",
        (base_id, filename, data),
    )
    await repo.update_base(db, base_id, image_url=None)  # the stored file replaces any old link


async def load_image(db: Database, base_id: int) -> tuple[str, bytes] | None:
    row = await db.fetchone("SELECT filename, data FROM base_images WHERE base_id = ?", (base_id,))
    return (row["filename"], bytes(row["data"])) if row else None


def image_file(image: tuple[str, bytes] | None) -> discord.File | None:
    return discord.File(io.BytesIO(image[1]), filename=image[0]) if image else None


TYPE_CHOICES = [
    app_commands.Choice(name=t.upper() if t == "cwl" else t.title(), value=t) for t in repo.BASE_TYPES
]
VOTE_EMOJIS = ("👍", "❤️", "🔥", "👎")


async def base_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    rows = await repo.all_bases(interaction.client.db, interaction.guild_id)
    return [
        app_commands.Choice(name=f"{r['name']} (TH{r['town_hall']}, {r['type']})"[:100], value=r["name"])
        for r in repo.filter_bases(rows, current)
    ]


def _name(name: str) -> str:
    return escape_markdown(name)


async def get_base_or_fail(interaction: discord.Interaction, name: str):
    row = await repo.get_base_by_name(interaction.client.db, interaction.guild_id, name)
    if row is None:
        raise ResolveError(f"No base named **{_name(name)}**.")
    return row


TYPE_ICONS = {"war": "war", "cwl": "cwl", "legend": "legend"}  # keys into ICONS


def type_label(base_type: str) -> str:
    """The base type with its game icon: ``⚔️ War``, ``🏆 CWL``."""
    icon = ICONS[TYPE_ICONS[base_type]] if base_type in TYPE_ICONS else ""
    label = base_type.upper() if base_type == "cwl" else base_type.title()
    return f"{icon} {label}".strip()


def th_cell(level: int, width: int | None = None) -> str:
    """The Town Hall's game icon, else a ``TH16`` chip padded to ``width`` so a list lines up."""
    return EMOJIS.town_hall(level) or chip(f"TH{level}", width)


def base_list_line(r, th_width: int | None = None) -> str:
    """One /bases list row: ``<th16> **Ring** · ⚔️ War · used **2×** · [Copy base](link)``."""
    uses = r["uses"]
    parts = [
        f"{th_cell(r['town_hall'], th_width)} **{_name(r['name'])}**",
        type_label(r["type"]),
        f"used **{uses}×**" if uses else "unused",
    ]
    if repo.is_copy_link(r["link"]):
        parts.append(f"[Copy base]({r['link']})")
    return SEP.join(parts)


def usage_line(r, th_width: int | None = None) -> str:
    """One /bases usage row: round, base, who used it (linked to their profile) and when."""
    rnd = chip(f"R{r['war_round']}" if r["war_round"] else MISSING, 2)
    tag = r["player_tag"]
    if not tag:
        who = MISSING
    elif r["player_name"]:
        who = player_ref(r["player_name"], tag)
    else:
        who = f"[{tag}]({player_link(tag)})"
    head = f"{rnd} {th_cell(r['town_hall'], th_width)} **{_name(r['base_name'])}**"
    return SEP.join((head, who, ts(r["used_at"], "d")))


def _get(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def render_base_card(
    base, color: discord.Color, uses_this_cwl: int | None = None, *, image_name: str | None = None
) -> discord.Embed:
    """A posted base: its name as the title, the Town Hall (game icon) and type, notes and the
    screenshot (``image_name``: the file attached to the same message, else an older stored link)."""
    th = base["town_hall"]
    th_icon = EMOJIS.town_hall(th)
    head = f"{th_icon} **Town Hall {th}**" if th_icon else f"**Town Hall {th}**"
    embed = discord.Embed(
        title=_name(base["name"])[:256], description=f"{head}{SEP}{type_label(base['type'])}", color=color
    )
    if uses_this_cwl is not None:
        embed.add_field(name="Used this CWL", value=f"**{uses_this_cwl}×**")
    if base["notes"]:
        embed.add_field(name="Notes", value=base["notes"][:1024], inline=False)
    if image_name:
        embed.set_image(url=f"attachment://{image_name}")
    elif _get(base, "image_url"):
        embed.set_image(url=base["image_url"])
    embed.add_field(name="Added by", value=f"<@{base['added_by']}>")
    return embed


def base_view(base) -> discord.ui.View | None:
    """A "Copy base" link button (a link needs no listener, so the view never times out)."""
    if not repo.is_copy_link(base["link"]):
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Copy base", url=base["link"], style=discord.ButtonStyle.link))
    return view


class Bases(BaseCog):
    bases = app_commands.Group(name="bases", description="War base layouts and CWL usage", guild_only=True)

    # ------------------------------------------------------------------ registry

    @bases.command(name="add", description="Register a base layout")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.describe(
        link="In-game 'copy base' link", image="Screenshot of the base", town_hall="Town Hall level"
    )
    @manager()
    async def add(
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 60],
        town_hall: app_commands.Range[int, 1, 20],
        type: app_commands.Choice[str] | None = None,
        link: str | None = None,
        image: discord.Attachment | None = None,
        notes: app_commands.Range[str, 1, 500] | None = None,
    ) -> None:
        if link and not repo.is_copy_link(link):
            raise ResolveError(
                "The link should be the in-game share link (https://link.clashofclans.com/...)."
            )
        await interaction.response.defer(ephemeral=True)  # the screenshot may take a while to download
        picture = await read_image(image) if image else None
        try:
            base_id = await repo.add_base(
                self.db,
                interaction.guild_id,
                name,
                town_hall,
                added_by=interaction.user.id,
                type=type.value if type else "war",
                link=link,
                notes=notes,
            )
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"A base named **{_name(name)}** already exists.") from e
        if picture:
            await save_image(self.db, base_id, *picture)
        kind = type.name if type else "War"
        await interaction.followup.send(
            embed=ok_embed(
                f"Added base **{_name(name)}** (TH{town_hall}, {kind}). Post it with `/bases post`."
            ),
            ephemeral=True,
        )

    @bases.command(name="edit", description="Edit a base layout")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.autocomplete(name=base_autocomplete)
    @manager()
    async def edit(
        self,
        interaction: discord.Interaction,
        name: str,
        new_name: app_commands.Range[str, 1, 60] | None = None,
        town_hall: app_commands.Range[int, 1, 20] | None = None,
        type: app_commands.Choice[str] | None = None,
        link: str | None = None,
        image: discord.Attachment | None = None,
        notes: app_commands.Range[str, 1, 500] | None = None,
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        if link and not repo.is_copy_link(link):
            raise ResolveError(
                "The link should be the in-game share link (https://link.clashofclans.com/...)."
            )
        await interaction.response.defer(ephemeral=True)  # the screenshot may take a while to download
        picture = await read_image(image) if image else None
        fields = {
            k: v
            for k, v in dict(
                name=new_name,
                town_hall=town_hall,
                type=type.value if type else None,
                link=link,
                notes=notes,
            ).items()
            if v is not None
        }
        try:
            await repo.update_base(self.db, base["id"], **fields)
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"A base named **{_name(new_name or name)}** already exists.") from e
        if picture:
            await save_image(self.db, base["id"], *picture)
        await self._refresh_post(base["id"])
        await interaction.followup.send(
            embed=ok_embed(f"Updated base **{_name(fields.get('name', base['name']))}**."), ephemeral=True
        )

    @bases.command(name="delete", description="Delete a base layout and its usage history")
    @app_commands.autocomplete(name=base_autocomplete)
    @manager()
    async def delete(self, interaction: discord.Interaction, name: str) -> None:
        base = await get_base_or_fail(interaction, name)
        await repo.delete_base(self.db, base["id"])
        await interaction.response.send_message(
            embed=ok_embed(f"Deleted base **{_name(base['name'])}** and its usage history."), ephemeral=True
        )

    @bases.command(name="post", description="Post a base card with a copy-link button")
    @app_commands.autocomplete(name=base_autocomplete)
    @app_commands.describe(channel="Where to post it (default: here); you need to be able to post there")
    async def post(
        self, interaction: discord.Interaction, name: str, channel: discord.TextChannel | None = None
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        target = channel or interaction.channel
        picture = await load_image(self.db, base["id"])
        check_can_post(interaction, channel, files=picture is not None)
        await interaction.response.defer(ephemeral=True)
        color = await guild_color(self.bot, interaction.guild_id)
        kwargs: dict[str, Any] = {"embed": render_base_card(base, color, image_name=picture and picture[0])}
        if (view := base_view(base)) is not None:
            kwargs["view"] = view
        if picture:
            kwargs["file"] = image_file(picture)
        msg = await target.send(**kwargs)
        if await repo.get_voting(self.db, interaction.guild_id):
            for emoji in VOTE_EMOJIS:
                try:
                    await msg.add_reaction(emoji)
                except discord.HTTPException:
                    break
        await repo.update_base(self.db, base["id"], channel_id=target.id, message_id=msg.id)
        await interaction.followup.send(
            embed=ok_embed(f"Posted **{_name(base['name'])}** in {target.mention}."), ephemeral=True
        )

    @bases.command(name="voting", description="Turn vote reactions on base posts on or off")
    @manager()
    async def voting(self, interaction: discord.Interaction, enabled: bool) -> None:
        await repo.set_voting(self.db, interaction.guild_id, enabled)
        await interaction.response.send_message(
            embed=ok_embed(f"Vote reactions on base posts are now **{'on' if enabled else 'off'}**."),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ CWL usage

    @bases.command(name="use", description="Mark a base as used in this month's CWL")
    @app_commands.autocomplete(name=base_autocomplete, player=player_autocomplete)
    @app_commands.describe(war_round="CWL round 1-7", player="Who used it")
    @manager()
    async def use(
        self,
        interaction: discord.Interaction,
        name: str,
        war_round: app_commands.Range[int, 1, 7] | None = None,
        player: str | None = None,
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        tag = self.parse_tag(player) if player else None
        season = cwl_season_id()
        await repo.record_usage(self.db, base["id"], season, war_round, tag)
        uses = len(
            [
                r
                for r in await repo.usage_report(self.db, interaction.guild_id, season)
                if r["base_id"] == base["id"]
            ]
        )
        where = f" in round {war_round}" if war_round else ""
        warn = "\n⚠️ It had already been used this CWL." if uses > 1 else ""
        await interaction.response.send_message(
            embed=ok_embed(f"Marked **{_name(base['name'])}** as used{where}{SEP}**{uses}×** this CWL.{warn}")
        )

    @bases.command(name="unuse", description="Undo the latest usage of a base this CWL")
    @app_commands.autocomplete(name=base_autocomplete)
    @manager()
    async def unuse(
        self,
        interaction: discord.Interaction,
        name: str,
        war_round: app_commands.Range[int, 1, 7] | None = None,
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        if not await repo.remove_usage(self.db, base["id"], cwl_season_id(), war_round):
            raise ResolveError(
                f"**{_name(base['name'])}** has no recorded usage this CWL"
                + (f" in round {war_round}." if war_round else ".")
            )
        await interaction.response.send_message(
            embed=ok_embed(f"Removed the latest usage of **{_name(base['name'])}**."), ephemeral=True
        )

    @bases.command(name="list", description="List bases and how often each was used this CWL")
    @app_commands.choices(type=TYPE_CHOICES)
    async def list_(
        self,
        interaction: discord.Interaction,
        town_hall: app_commands.Range[int, 1, 20] | None = None,
        type: app_commands.Choice[str] | None = None,
        unused_only: bool = False,
    ) -> None:
        season = cwl_season_id()
        rows = await repo.list_bases_with_usage(
            self.db,
            interaction.guild_id,
            season,
            town_hall=town_hall,
            type=type.value if type else None,
            unused_only=unused_only,
        )
        width = chip_width(f"TH{r['town_hall']}" for r in rows)
        embeds = list_embeds(
            f"War bases · CWL {cwl_season_label(season)}",
            [base_list_line(r, width) for r in rows],
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No bases match. Add one with `/bases add`.",
        )
        await send_embeds(interaction, embeds)

    @bases.command(name="usage", description="Which bases were used in which CWL rounds, and by whom")
    async def usage(self, interaction: discord.Interaction) -> None:
        season = cwl_season_id()
        rows = await repo.usage_report(self.db, interaction.guild_id, season)
        width = chip_width(f"TH{r['town_hall']}" for r in rows)
        embeds = list_embeds(
            f"Base usage · CWL {cwl_season_label(season)}",
            [usage_line(r, width) for r in rows],
            color=await guild_color(self.bot, interaction.guild_id),
            empty="No bases used yet this CWL.",
        )
        await send_embeds(interaction, embeds)

    # ------------------------------------------------------------------ helpers

    async def _refresh_post(self, base_id: int) -> None:
        """Edit the base's last post to match it (the screenshot attached again)."""
        base = await repo.get_base(self.db, base_id)
        if base is None or not base["channel_id"] or not base["message_id"]:
            return
        channel = self.bot.get_channel(base["channel_id"])
        if channel is None:
            return
        picture = await load_image(self.db, base_id)
        color = await guild_color(self.bot, base["guild_id"])
        card = render_base_card(base, color, image_name=picture and picture[0])
        files = [image_file(picture)] if picture else []
        try:
            await channel.get_partial_message(base["message_id"]).edit(
                embed=card, view=base_view(base), attachments=files
            )
        except discord.NotFound:
            await repo.update_base(self.db, base_id, channel_id=None, message_id=None)
        except discord.HTTPException:
            pass


async def setup(bot) -> None:
    await bot.add_cog(Bases(bot))
