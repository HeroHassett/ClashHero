"""War base layouts: register and post base cards, and track
which layouts have already been used in the current CWL so the clan doesn't repeat them."""

from __future__ import annotations

import io
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from functools import partial
from itertools import groupby
from pathlib import PurePath
from typing import Any

import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import (
    BaseCog,
    ChannelOrThread,
    check_can_post,
    picked_or_here,
    send_answer,
    send_embeds,
)
from clashhero.cogs._base_views import (
    CC_TROOPS_MAX,
    LINK_MAX,
    LIST_NAME_WIDTH,
    BaseCardView,
    ConfirmDelete,
    LibraryPanel,
    PostNewBase,
    PostPicker,
    UsageRoundSelect,
    delete_question,
    short_names,
)
from clashhero.cogs._log_embeds import player_ref, war_stars
from clashhero.cogs._roster_views import clip_items
from clashhero.cogs._war_embeds import cwl_season_label, plural
from clashhero.cogs.autoroles import NOTHING_GIVEN
from clashhero.cogs.cwl import _season, cwl_season_autocomplete, season_title
from clashhero.constants import MAX_TOWN_HALL
from clashhero.db.database import Database
from clashhero.repos import bases as repo
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import FAILURES, open_channel
from clashhero.utils.checks import manager
from clashhero.utils.fmt import chunk_lines, guild_color, shown_name, ts, typed_text
from clashhero.utils.resolve import ResolveError, clan_autocomplete, player_autocomplete, resolve_clan
from clashhero.utils.seasons import cwl_season_id
from clashhero.utils.style import (
    ICONS,
    LIST_CHUNK,
    MAX_MESSAGE_CHARS,
    SEP,
    chip,
    chip_width,
    list_embeds,
    ok_embed,
)

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # what any server may upload
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
LINK_ERROR = (
    "The link should be the in-game share link of a base: "
    "`https://link.clashofclans.com/en?action=OpenLayout…`"
)


def checked_link(link: str | None) -> str | None:
    """A pasted copy link without the blanks around it (None: there is none), refused unless it
    opens a base in the game."""
    link = (link or "").strip()
    if link and not repo.is_copy_link(link):
        raise ResolveError(LINK_ERROR)
    return link or None


async def read_image(image: discord.Attachment) -> tuple[str, bytes]:
    """(file name, bytes) of an uploaded screenshot, checked to be an image of a sane size."""
    ext = PurePath(image.filename).suffix.lower()
    if ext not in IMAGE_TYPES or not (image.content_type or "image/").startswith("image/"):
        raise ResolveError("The image should be a PNG, JPEG, WebP or GIF screenshot.")
    if image.size > MAX_IMAGE_BYTES:
        raise ResolveError("That image is too big (10 MB at most).")
    try:
        data = await image.read()
    except FAILURES as e:
        raise ResolveError("I couldn't get the screenshot from Discord. Please choose it again.") from e
    return f"base{ext}", data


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
BASE_OPTION = "Which base"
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
        raise ResolveError(f"No base named **{_name(typed_text(name))}**.")
    return row


async def player_clan_here(db: Database, guild_id: int, player_tag: str | None) -> str | None:
    """The player's clan, when this server tracks it (else None)."""
    row = await db.get_player_row(player_tag) if player_tag else None
    clan = row["clan_tag"] if row else None
    return clan if clan and clan in await db.get_guild_clans(guild_id) else None


async def clan_label(db: Database, clan_tag: str) -> str:
    row = await db.get_clan_row(clan_tag)
    return row["name"] if row and row["name"] else clan_tag


TYPE_ICONS = {"war": "war", "cwl": "cwl", "legend": "legend"}  # keys into ICONS


def type_label(base_type: str) -> str:
    """The base type with its game icon: ``⚔️ War``, ``🏆 CWL``."""
    icon = ICONS[TYPE_ICONS[base_type]] if base_type in TYPE_ICONS else ""
    label = base_type.upper() if base_type == "cwl" else base_type.title()
    return f"{icon} {label}".strip()


def th_cell(level: int, width: int | None = None) -> str:
    """The Town Hall's game icon, else a ``TH16`` chip padded to ``width`` so a list lines up."""
    return EMOJIS.town_hall(level) or chip(f"TH{level}", width)


def base_link(base, name: str) -> str:
    """The base's ``name``, as a line calls it, which opens it in the game when it has a copy link."""
    name = escape_markdown(shown_name(name))
    if not repo.is_copy_link(base["link"]):
        return name
    return f"[{name.replace('[', '(').replace(']', ')')}]({base['link']})"  # a lone [ would break the link


def base_list_line(r) -> str:
    """One /bases list row: the base's name, which opens it in the game, and what isn't as usual:
    ``Ring · ⚔️ War · used **2×**``."""
    parts = [base_link(r, r["name"])]
    if r["type"] != "cwl":
        parts.append(type_label(r["type"]))
    if r["uses"] > 1:
        parts.append(f"used **{r['uses']}×**")
    return SEP.join(parts)


def base_list_blocks(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """The /bases list rows (in the order of ``list_bases_with_usage``) below a heading for each Town
    Hall's unused and used bases. A block fits an embed; more bases than that go on below their heading
    in the next one."""
    blocks = []
    for (th, used), group in groupby(rows, key=lambda r: (r["town_hall"], r["uses"] > 0)):
        lines = [base_list_line(r) for r in group]
        what = f"{len(lines)} {'used' if used else 'not used yet'}"
        heading = f"{EMOJIS.town_hall(th) or ''} **Town Hall {th}{SEP}{what}**".strip()
        blocks += [f"{heading}\n{text}" for text in chunk_lines(lines, LIST_CHUNK - len(heading) - 2)]
    return blocks


def usage_line(r, name: str, th_width: int | None = None, *, linked: bool = True) -> str:
    """One /bases usage row: ``<th16> ★★☆ Ring · Alice``, the stars against the base (``name``: what the
    list calls it) and who had it, linked to their profile."""
    stars, tag = r["stars_conceded"], r["player_tag"]
    head = [th_cell(r["town_hall"], th_width), *([war_stars(stars)] if stars is not None else [])]
    parts = [" ".join((*head, _name(name)))]
    if tag:
        parts.append(player_ref(r["player_name"], tag, linked))
    if not r["war_round"]:
        parts.append(ts(r["used_at"], "d"))  # a round's date is above its rows
    elif stars is None and r["war_ended"] and tag:
        parts.append("not attacked")
    return SEP.join(parts)


def _usage_title(who: str | None, season: str) -> str:
    return SEP.join(("Base usage", *([who] if who else []), f"CWL {cwl_season_label(season)}"))


async def usage_page(
    bot,
    guild_id: int,
    clan_tag: str | None,
    season: str,
    rows: Sequence[Mapping[str, Any]],
    round_no: int | None = None,
    *,
    note: str | None = None,
) -> tuple[list[discord.Embed], discord.ui.View]:
    """The bases a clan used in one round of a CWL (0: those marked without a round; the newest one
    unless ``round_no`` has any), and a menu of its rounds. ``rows``: all of the clan's that season, as
    ``usage_report`` has them; no ``clan_tag``: those marked without a clan. ``note`` stands above."""
    color, view = await guild_color(bot, guild_id), discord.ui.View(timeout=None)
    title = _usage_title(_name(await clan_label(bot.db, clan_tag)) if clan_tag else "No clan", season)
    if not rows:
        return [discord.Embed(title=title, description=_no_usage(season), color=color)], view
    rounds: dict[int, list[Mapping[str, Any]]] = {}
    for r in rows:
        rounds.setdefault(r["war_round"] or 0, []).append(r)
    shown = round_no if round_no in rounds else max(rounds)
    if len(rounds) > 1:
        options = [
            discord.SelectOption(
                label=_round_label(n),
                value=str(n),
                description=plural(len(rounds[n]), "base"),
                default=n == shown,
            )
            for n in rounds
        ]
        view.add_item(UsageRoundSelect(clan_tag, season, options))
    here = rounds[shown]
    names = short_names(await repo.all_bases(bot.db, guild_id), {r["base_id"] for r in here}, LIST_NAME_WIDTH)
    day = f"{SEP}{ts(min(r['used_at'] for r in here), 'd')}" if shown else ""
    top = [*([note, ""] if note else []), f"**{_round_label(shown)}**{day}"]
    stars = any(r["stars_conceded"] is not None for r in here)
    end = [f"-# {EMOJIS.get('ui_star_new', '★')} stars against"] if stars else []
    width = chip_width(f"TH{r['town_hall']}" for r in here)
    # All in one message, as the menu changes only that: the links to the profiles give way first.
    for linked, room in ((True, LIST_CHUNK), (False, MAX_MESSAGE_CHARS)):
        lines = [usage_line(r, names.get(r["base_id"], r["base_name"]), width, linked=linked) for r in here]
        room -= len("\n".join((title, *top, *end))) + 2
        if len("\n".join(lines)) <= room:
            break
    first, *more = chunk_lines([*top, *clip_items(lines, room), *end], LIST_CHUNK)
    embeds = [discord.Embed(title=title, description=first.rstrip(), color=color)]
    return embeds + [discord.Embed(description=text.rstrip(), color=color) for text in more], view


def _round_label(round_no: int) -> str:
    return f"Round {round_no}" if round_no else "Without a round"


def _no_usage(season: str) -> str:
    return "No bases used yet this CWL." if season == cwl_season_id() else "No bases used in that CWL."


def _get(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def render_base_card(
    base,
    color: discord.Color,
    uses_this_cwl: int | None = None,
    *,
    image_name: str | None = None,
    clan_uses: tuple[str, int] | None = None,
) -> discord.Embed:
    """A posted base: its name as the title, the Town Hall (game icon) and type, the clan castle
    troops to defend with, notes and the screenshot (``image_name``: the file attached to the same
    message, else an older stored link). ``clan_uses``: a clan's name, and how often it used the base
    this season."""
    th = base["town_hall"]
    th_icon = EMOJIS.town_hall(th)
    head = f"{th_icon} **Town Hall {th}**" if th_icon else f"**Town Hall {th}**"
    embed = discord.Embed(
        title=_name(base["name"])[:256], description=f"{head}{SEP}{type_label(base['type'])}", color=color
    )
    if uses_this_cwl is not None:
        embed.add_field(name="Used this CWL", value=f"**{uses_this_cwl}×**")
    if clan_uses is not None:
        clan, uses = clan_uses
        embed.add_field(name=f"Used by {_name(clan)} this season", value=f"**{uses}×**")
    if cc_troops := _get(base, "cc_troops"):
        embed.add_field(name="CC troops", value=f"{ICONS['clan']} {cc_troops}"[:1024], inline=False)
    if base["notes"]:
        notes = base["notes"].replace("](", "]\\(")  # no link that hides where it leads
        embed.add_field(name="Notes", value=notes[:1024], inline=False)
    if image_name:
        embed.set_image(url=f"attachment://{image_name}")
    elif _get(base, "image_url"):
        embed.set_image(url=base["image_url"])
    if base["added_by"]:  # 0 once they asked for their data to be deleted
        embed.add_field(name="Added by", value=f"<@{base['added_by']}>")
    return embed


def copy_button(base) -> discord.ui.Button | None:
    """The "Copy base" link button, when the base has an in-game link."""
    if not repo.is_copy_link(base["link"]):
        return None
    return discord.ui.Button(label="Copy base", url=base["link"], style=discord.ButtonStyle.link)


def base_view(base) -> discord.ui.View | None:
    """A "Copy base" link button (a link needs no listener, so the view never times out)."""
    button = copy_button(base)
    if button is None:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(button)
    return view


async def post_base(bot, base, target) -> discord.Message:
    """Post a base's card in ``target`` with its screenshot and copy button, add the vote
    reactions when the server has them on, and remember the post so edits update it."""
    picture = await load_image(bot.db, base["id"])
    color = await guild_color(bot, base["guild_id"])
    kwargs: dict[str, Any] = {"embed": render_base_card(base, color, image_name=picture and picture[0])}
    if (view := base_view(base)) is not None:
        kwargs["view"] = view
    if picture:
        kwargs["file"] = image_file(picture)
    msg = await target.send(**kwargs)
    if await repo.get_voting(bot.db, base["guild_id"]):
        for emoji in VOTE_EMOJIS:
            try:
                await msg.add_reaction(emoji)
            except discord.HTTPException:
                break
    await repo.update_base(bot.db, base["id"], channel_id=target.id, message_id=msg.id)
    return msg


async def refresh_post(bot, base_id: int) -> None:
    """Edit the base's last post to match it (the screenshot attached again)."""
    base = await repo.get_base(bot.db, base_id)
    if base is None or not base["channel_id"] or not base["message_id"]:
        return
    picture = await load_image(bot.db, base_id)
    color = await guild_color(bot, base["guild_id"])
    card = render_base_card(base, color, image_name=picture and picture[0])
    files = [image_file(picture)] if picture else []
    try:
        channel = await open_channel(bot, base["channel_id"])
        await channel.get_partial_message(base["message_id"]).edit(
            embed=card, view=base_view(base), attachments=files
        )
    except discord.NotFound:
        await repo.update_base(bot.db, base_id, channel_id=None, message_id=None)
    except FAILURES:
        pass


class Bases(BaseCog):
    bases = app_commands.Group(name="bases", description="War base layouts and CWL usage", guild_only=True)

    # ------------------------------------------------------------------ registry

    @bases.command(
        name="panel",
        description="Your base library and each CWL round's bases, with buttons (only you see it)",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(clan="Whose fresh bases to count (default: the server's first clan)")
    @manager()
    async def panel(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan) if clan else None
        panel = await LibraryPanel.open(self.bot, interaction.guild_id, tag)
        await interaction.response.send_message(embed=panel.embed(), view=panel, ephemeral=True)
        panel.origin = interaction

    @bases.command(name="add", description="Add a base to the library")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.describe(
        name="Name of the base",
        town_hall="Town Hall level",
        type="What the base is for (default: War)",
        link="In-game 'copy base' link (optional)",
        image="Screenshot of the base (optional)",
        notes="Notes shown on the base (optional)",
        cc_troops="Clan Castle troops to defend with, e.g. 2 Ice Golems, 2 Witches (optional)",
    )
    @manager()
    async def add(
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 60],
        town_hall: app_commands.Range[int, 1, MAX_TOWN_HALL],
        type: app_commands.Choice[str] | None = None,
        link: app_commands.Range[str, 1, LINK_MAX] | None = None,
        image: discord.Attachment | None = None,
        notes: app_commands.Range[str, 1, 500] | None = None,
        cc_troops: app_commands.Range[str, 1, CC_TROOPS_MAX] | None = None,
    ) -> None:
        link = checked_link(link)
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
                cc_troops=cc_troops,
            )
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"A base named **{_name(name)}** already exists.") from e
        if picture:
            await save_image(self.db, base_id, *picture)
        kind = type.name if type else "War"
        view = PostNewBase(partial(PostPicker.open, base_id))
        await interaction.followup.send(
            embed=ok_embed(
                f"Added base **{_name(name)}** (TH{town_hall}, {kind}). Post it with `/bases post`."
            ),
            view=view,
            ephemeral=True,
        )
        view.origin = interaction

    @bases.command(name="edit", description="Edit a base (what you leave empty stays as it is)")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.autocomplete(name=base_autocomplete)
    @app_commands.describe(
        name=BASE_OPTION,
        new_name="New name (default: no change)",
        town_hall="New Town Hall level (default: no change)",
        type="What the base is for (default: no change)",
        link="New 'copy base' link from the game (default: no change)",
        image="New screenshot of the base (default: no change)",
        notes="New notes (default: no change)",
        cc_troops="Clan Castle troops to defend with, e.g. 2 Ice Golems, 2 Witches (default: no change)",
    )
    @manager()
    async def edit(
        self,
        interaction: discord.Interaction,
        name: str,
        new_name: app_commands.Range[str, 1, 60] | None = None,
        town_hall: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        type: app_commands.Choice[str] | None = None,
        link: app_commands.Range[str, 1, LINK_MAX] | None = None,
        image: discord.Attachment | None = None,
        notes: app_commands.Range[str, 1, 500] | None = None,
        cc_troops: app_commands.Range[str, 1, CC_TROOPS_MAX] | None = None,
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        fields = {
            k: v
            for k, v in dict(
                name=new_name,
                town_hall=town_hall,
                type=type.value if type else None,
                link=checked_link(link),
                notes=notes,
                cc_troops=cc_troops,
            ).items()
            if v is not None
        }
        if not fields and image is None:
            raise ResolveError(NOTHING_GIVEN)
        await interaction.response.defer(ephemeral=True)  # the screenshot may take a while to download
        picture = await read_image(image) if image else None
        try:
            await repo.update_base(self.db, base["id"], **fields)
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"A base named **{_name(new_name or name)}** already exists.") from e
        if picture:
            await save_image(self.db, base["id"], *picture)
        await refresh_post(self.bot, base["id"])
        await interaction.followup.send(
            embed=ok_embed(f"Updated base **{_name(fields.get('name', base['name']))}**."), ephemeral=True
        )

    @bases.command(name="delete", description="Delete a base and its usage history")
    @app_commands.autocomplete(name=base_autocomplete)
    @manager()
    @app_commands.describe(name=BASE_OPTION)
    async def delete(self, interaction: discord.Interaction, name: str) -> None:
        base = await get_base_or_fail(interaction, name)
        card = await BaseCardView.open(self.bot, base["id"])
        confirm = ConfirmDelete(card)
        await interaction.response.send_message(
            embeds=[await delete_question(self.db, base), card.card],
            **card.message_files(),
            view=confirm,
            ephemeral=True,
        )
        confirm.origin = interaction

    @bases.command(name="post", description="Post a base card with a copy-link button")
    @app_commands.autocomplete(name=base_autocomplete)
    @app_commands.describe(
        name=BASE_OPTION,
        channel="Channel or thread to post in (default: this one); you need to be able to post there",
    )
    async def post(
        self, interaction: discord.Interaction, name: str, channel: ChannelOrThread | None = None
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        target = await picked_or_here(interaction, channel)
        has_picture = await load_image(self.db, base["id"]) is not None
        check_can_post(interaction, channel, files=has_picture)
        await interaction.response.defer(ephemeral=True)
        await post_base(self.bot, base, target)
        await interaction.followup.send(
            embed=ok_embed(f"Posted **{_name(base['name'])}** in {target.mention}."), ephemeral=True
        )

    @bases.command(name="voting", description="Turn vote reactions on base posts on or off")
    @manager()
    @app_commands.describe(enabled="Whether posted bases get vote reactions")
    async def voting(self, interaction: discord.Interaction, enabled: bool) -> None:
        await repo.set_voting(self.db, interaction.guild_id, enabled)
        await interaction.response.send_message(
            embed=ok_embed(f"Vote reactions on base posts are now **{'on' if enabled else 'off'}**."),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ CWL usage

    @bases.command(name="use", description="Mark a base as used in this month's CWL")
    @app_commands.autocomplete(name=base_autocomplete, player=player_autocomplete, clan=clan_autocomplete)
    @app_commands.describe(
        name=BASE_OPTION,
        war_round="CWL round 1-7 (optional)",
        player="Who used it (optional)",
        clan="Whose use it is (default: the player's clan, if this server tracks it)",
    )
    @manager()
    async def use(
        self,
        interaction: discord.Interaction,
        name: str,
        war_round: app_commands.Range[int, 1, 7] | None = None,
        player: str | None = None,
        clan: str | None = None,
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        tag = self.parse_tag(player) if player else None
        if clan:
            clan_tag = await resolve_clan(interaction, clan)
        else:
            clan_tag = await player_clan_here(self.db, interaction.guild_id, tag)
        season = cwl_season_id()
        await repo.record_usage(self.db, base["id"], season, war_round, tag, clan_tag=clan_tag)
        # A clan's uses count its own and the clan-less ones, as drafting does; with no clan, all.
        uses = len(
            [
                r
                for r in await repo.usage_report(self.db, interaction.guild_id, season)
                if r["base_id"] == base["id"] and (clan_tag is None or r["clan_tag"] in (clan_tag, None))
            ]
        )
        whose = f" for **{_name(await clan_label(self.db, clan_tag))}**" if clan_tag else ""
        where = f" in round {war_round}" if war_round else ""
        warn = f"\n{ICONS['warning']} It had already been used this CWL." if uses > 1 else ""
        await interaction.response.send_message(
            embed=ok_embed(
                f"Marked **{_name(base['name'])}** as used{whose}{where}{SEP}**{uses}×** this CWL.{warn}"
            ),
            ephemeral=True,
        )

    @bases.command(name="unuse", description="Undo the latest usage of a base this CWL")
    @app_commands.autocomplete(name=base_autocomplete, clan=clan_autocomplete)
    @app_commands.describe(
        name=BASE_OPTION,
        war_round="Only its use in this CWL round (default: the latest use)",
        clan="Only this clan's latest usage (default: the latest of any clan)",
    )
    @manager()
    async def unuse(
        self,
        interaction: discord.Interaction,
        name: str,
        war_round: app_commands.Range[int, 1, 7] | None = None,
        clan: str | None = None,
    ) -> None:
        base = await get_base_or_fail(interaction, name)
        clan_tag = await resolve_clan(interaction, clan) if clan else None
        who = _name(await clan_label(self.db, clan_tag)) if clan_tag else None
        if not await repo.remove_usage(self.db, base["id"], cwl_season_id(), war_round, clan_tag=clan_tag):
            raise ResolveError(
                f"**{_name(base['name'])}** has no recorded usage this CWL"
                + (f" for **{who}**" if who else "")
                + (f" in round {war_round}." if war_round else ".")
            )
        what = f"**{who}**'s latest usage" if who else "the latest usage"
        await interaction.response.send_message(
            embed=ok_embed(f"Removed {what} of **{_name(base['name'])}**."), ephemeral=True
        )

    @bases.command(name="list", description="List bases and how often each was used this CWL")
    @app_commands.choices(type=TYPE_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(
        town_hall="Only bases for this Town Hall (default: every Town Hall)",
        type="Only this kind of base (default: every kind)",
        unused_only="Only bases not used yet in this month's CWL (default: no)",
        clan="Count only this clan's uses (default: every use)",
    )
    async def list_(
        self,
        interaction: discord.Interaction,
        town_hall: app_commands.Range[int, 1, MAX_TOWN_HALL] | None = None,
        type: app_commands.Choice[str] | None = None,
        unused_only: bool = False,
        clan: str | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan) if clan else None
        season = cwl_season_id()
        rows = await repo.list_bases_with_usage(
            self.db,
            interaction.guild_id,
            season,
            town_hall=town_hall,
            type=type.value if type else None,
            unused_only=unused_only,
            clan_tag=tag,
        )
        who = [_name(await clan_label(self.db, tag))] if tag else []
        empty = "No bases match these filters."
        if not rows and not await repo.all_bases(self.db, interaction.guild_id):
            empty = "No bases yet. Add them with `/bases panel`."
        embeds = list_embeds(
            SEP.join(("War bases", *who, f"CWL {cwl_season_label(season)}")),
            base_list_blocks(rows),
            color=await guild_color(self.bot, interaction.guild_id),
            empty=empty,
        )
        await send_embeds(interaction, embeds)

    @bases.command(name="usage", description="Which bases were used in which CWL rounds, and by whom")
    @app_commands.autocomplete(clan=clan_autocomplete, season=cwl_season_autocomplete)
    @app_commands.describe(
        clan="Show only this clan's usage (default: every clan)",
        season="A CWL season, like November 2026 (default: the newest one with bases)",
    )
    async def usage(
        self, interaction: discord.Interaction, clan: str | None = None, season: str | None = None
    ) -> None:
        tag = await resolve_clan(interaction, clan) if clan else None
        this = cwl_season_id()
        if season:
            shown = _season(season)
        else:
            shown = await repo.newest_used_season(self.db, interaction.guild_id, tag) or this
        gid = interaction.guild_id
        rows = await repo.usage_report(self.db, gid, shown, tag)
        who = _name(await clan_label(self.db, tag)) if tag else None
        if not rows:
            empty = discord.Embed(
                title=_usage_title(who, shown),
                description=_no_usage(shown),
                color=await guild_color(self.bot, gid),
            )
            await send_embeds(interaction, [empty])
            return
        note = None
        if not season and shown != this:
            note = (
                f"{season_title(this).split()[0]}'s CWL has no bases{f' for **{who}**' if who else ''} yet."
            )
        order = {t: n for n, t in enumerate(await self.db.get_guild_clans(gid))}
        used_by = {r["clan_tag"] for r in rows}
        for clan_tag in sorted(used_by, key=lambda t: (t is None, order.get(t, len(order)), t)):
            theirs = [r for r in rows if r["clan_tag"] == clan_tag]
            embeds, view = await usage_page(self.bot, gid, clan_tag, shown, theirs, note=note)
            await send_answer(interaction, embeds=embeds, view=view)
            note = None  # above the first list only


async def setup(bot) -> None:
    await bot.add_cog(Bases(bot))
