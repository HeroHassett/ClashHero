"""/boosts: which clan members have a super troop boosted right now (on-demand API read)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from itertools import islice

import discord
from discord import app_commands
from discord.utils import escape_markdown

from clashhero.cogs._base import BaseCog
from clashhero.cogs._clan_views import NOTHING, clan_page_view
from clashhero.cogs._info_embeds import sym, with_icon
from clashhero.cogs._log_embeds import clan_author, th_icon
from clashhero.cogs._options import CLAN_OPTION
from clashhero.cogs._war_embeds import BLANK, plural, with_notice
from clashhero.cogs._war_views import Page
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import active_super_troops
from clashhero.utils.fmt import guild_color, maintenance_notice, name_and_tag, shown_name
from clashhero.utils.resolve import clan_autocomplete, resolve_clan

# Discord caps a message at 6000 chars in its embeds; leave room for title/description/footer.
FIELDS_BUDGET = 5000
MAX_FIELDS = 25
LONG_LIST = 10  # more names than this stand in columns
COLUMNS = 3  # fields a computer shows beside each other


def group_boosts(players: Iterable[tuple[str, int, Sequence[str]]]) -> dict[str, list[tuple[str, int]]]:
    """players: (name, town hall, active super troops) -> {troop: [(name, town hall)]}.

    Troops are ordered by how many members boosted them; players by Town Hall, then name."""
    out: dict[str, list[tuple[str, int]]] = {}
    for name, th, troops in players:
        for troop in troops:
            out.setdefault(troop, []).append((name, th))
    for members in out.values():
        members.sort(key=lambda m: (-m[1], m[0].lower()))
    return dict(sorted(out.items(), key=lambda kv: (-len(kv[1]), kv[0])))


def troop_fields(
    troop: str, players: Sequence[tuple[str, int]], town_hall: Callable[[int], str]
) -> list[tuple[str, str]]:
    """A super troop's (icon, name and how many have it, their names). A long list is a row of its own:
    three even columns, which stand below each other on a phone."""
    names = iter([f"{town_hall(th)} {escape_markdown(shown_name(name))}".strip() for name, th in players])
    columns = COLUMNS if len(players) > LONG_LIST else 1
    parts = [islice(names, (len(players) + columns - 1 - i) // columns) for i in range(columns)]
    head = with_icon(EMOJIS.unit(troop), f"{troop} ({len(players)})")
    return [(BLANK if i else head, "\n".join(part)) for i, part in enumerate(parts)]


def boosts_embeds(
    clan_name: str,
    clan_tag: str,
    by_troop: Mapping[str, Sequence[tuple[str, int]]],
    boosted: int,
    members: int,
    color: discord.Color | int | None = None,
    *,
    badge_url: str | None = None,
    notice: str | None = None,
) -> list[discord.Embed]:
    """Every super troop with who has it active and their Town Hall icon; the clan (badge, linked) as the
    author. Always one message: when it's too much for that the icons become "TH16", and more fields than
    an embed may have go on in a second one."""
    troops = [troop_fields(troop, players, th_icon) for troop, players in by_troop.items()]
    if sum(len(name) + len(value) for fields in troops for name, value in fields) > FIELDS_BUDGET:
        troops = [troop_fields(troop, players, lambda th: f"TH{th}") for troop, players in by_troop.items()]

    if by_troop:
        have = "has" if boosted == 1 else "have"
        desc = f"**{boosted}** of {plural(members, 'member')} {have} a super troop active."
    else:
        desc = f"Nobody in **{escape_markdown(clan_name)}** has a super troop active right now."

    pages: list[list[tuple[str, str]]] = [[]]
    for fields in troops:
        if len(pages[-1]) + len(fields) > MAX_FIELDS:
            pages.append([])
        pages[-1] += fields

    embeds = []
    for i, page in enumerate(pages, 1):
        suffix = f" ({i}/{len(pages)})" if len(pages) > 1 else ""
        e = discord.Embed(
            title=with_icon(sym("super_barbarian"), f"Super troop boosts{suffix}"),
            description=desc if i == 1 else None,
            color=color,
        )
        clan_author(e, name_and_tag(clan_name, clan_tag, escape=False), clan_tag, badge_url)
        for name, value in page:
            e.add_field(name=name, value=value, inline=True)
        embeds.append(with_notice(e, notice))
    return embeds


class Boosts(BaseCog):
    """Super troop boosts."""

    @app_commands.command(name="boosts", description="Show which clan members have Super Troops boosted")
    @app_commands.describe(clan=CLAN_OPTION)
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def boosts(self, interaction: discord.Interaction, clan: str | None = None) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        embeds, view = await self.clan_page(interaction.guild_id, "boosts", tag)
        await interaction.followup.send(embeds=embeds, view=view)

    async def clan_page(self, guild_id: int | None, page: str, clan: str, arg: str = NOTHING) -> Page:
        """The page for the command and for each click under it (see ``_clan_views``). The game is asked
        for the clan and for each member; coc.py keeps the answers for as long as the game says."""
        c = await self.coc.get_clan(clan)
        tags = [m.tag for m in c.members]
        players = []
        async for p in self.coc.get_players(tags):
            players.append((p.name, p.town_hall or 0, active_super_troops(getattr(p, "_raw_data", None))))
        by_troop = group_boosts(players)
        boosted = sum(1 for _, _, troops in players if troops)
        color = await guild_color(self.bot, guild_id)
        badge = getattr(getattr(c, "badge", None), "url", None)
        notice = maintenance_notice(self.bot)
        embeds = boosts_embeds(
            c.name, c.tag, by_troop, boosted, len(players), color, badge_url=badge, notice=notice
        )
        embeds[-1].timestamp = discord.utils.utcnow()
        return embeds, await clan_page_view(self.db, guild_id, page, clan, arg)


async def setup(bot) -> None:
    await bot.add_cog(Boosts(bot))
