"""/privacy (see or delete your data), /about, and automatic data cleanup.

- Leaving a server deletes that server's data immediately, or at the next start if the bot was
  offline then. If most servers seem gone at once, it waits a week in case that's a mistake.
- A daily job applies the retention windows in services/privacy.py.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import commands, tasks

from clashhero import __version__
from clashhero.cogs._base import BaseCog, ExpiringView, keep_running
from clashhero.cogs._log_embeds import player_ref
from clashhero.constants import COMMANDS_URL, POLICIES_UPDATED, SUPERCELL_DISCLAIMER, WEBSITE_URL
from clashhero.services import privacy
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import make_embed, player_link
from clashhero.utils.style import SEP, chip, chip_width, ok_embed

log = logging.getLogger(__name__)


# What /privacy mydata calls the records of a table, one and several: those about the person, then
# those they set up for a server.
_MADE = privacy.MADE_BY
_CLAIMED = ("claimed war target", "claimed war targets")
_CLAIMED_FOR = ("war target you claimed for someone else", "war targets you claimed for someone else")
RECORD_NAMES = {
    "legend_subscriptions": ("ranked battle alert", "ranked battle alerts"),
    "roster_members": ("roster signup", "roster signups"),
    "war_calls": _CLAIMED,
    "war_callers": _CLAIMED,
    "autorole_pending_removals": ("role waiting to be removed", "roles waiting to be removed"),
    "reminders" + _MADE: ("reminder you set up", "reminders you set up"),
    "flags" + _MADE: ("flag you gave", "flags you gave"),
    "war_bases" + _MADE: ("base you added", "bases you added"),
    "autoboards" + _MADE: ("scheduled leaderboard you set up", "scheduled leaderboards you set up"),
    "legend_subscriptions" + _MADE: ("alert you set up", "alerts you set up"),
    "war_calls" + _MADE: _CLAIMED_FOR,
    "war_callers" + _MADE: _CLAIMED_FOR,
    "cwl_base_settings" + _MADE: ("CWL base setup you changed last", "CWL base setups you changed last"),
    "push_events" + _MADE: (
        "push event you set up or changed last",
        "push events you set up or changed last",
    ),
    "push_event_players" + _MADE: (
        "push event player you added or decided about",
        "push event players you added or decided about",
    ),
    "clan_requirements" + _MADE: (
        "clan's requirements you changed last",
        "clans' requirements you changed last",
    ),
    "clan_requirement_skips" + _MADE: (
        "exception you made to a clan's requirements",
        "exceptions you made to clans' requirements",
    ),
}
_OTHER, _OTHER_MADE = ("other record", "other records"), ("other setting", "other settings")


def record_lines(summary: dict[str, int]) -> list[str]:
    """/privacy mydata rows, in the order of :data:`RECORD_NAMES`: a right-aligned count chip, then
    what it counts."""
    counts: Counter[tuple[str, str]] = Counter()
    for table in [t for t in RECORD_NAMES if t in summary] + [t for t in summary if t not in RECORD_NAMES]:
        other = _OTHER_MADE if table.endswith(_MADE) else _OTHER
        counts[RECORD_NAMES.get(table, other)] += summary[table]
    width = chip_width(f"{n:,}" for n in counts.values())
    return [f"{chip(f'{n:,}', width)} {one if n == 1 else many}" for (one, many), n in counts.items()]


def account_line(r) -> str:
    """A linked account in /privacy mydata: Town Hall icon, name linked to the profile, tag."""
    tag = r["player_tag"]
    who = f"{player_ref(r['name'], tag)} `{tag}`" if r["name"] else f"[{tag}]({player_link(tag)})"
    th = EMOJIS.town_hall(r["town_hall"]) if r["town_hall"] else ""
    line = f"{th} {who}".strip()
    return line + (f"{SEP}✅ verified" if r["verified"] else "")


def fit_lines(lines: list[str], limit: int = 1024) -> str:
    """Lines joined, the last ones replaced by "… N more" to stay within ``limit`` characters."""
    for keep in range(len(lines), 0, -1):
        rest = len(lines) - keep
        text = "\n".join([*lines[:keep], *([f"… {rest} more"] if rest else [])])
        if len(text) <= limit:
            return text
    return f"{len(lines)} accounts"


class ConfirmDelete(ExpiringView):
    """Delete my data / Cancel; greyed out (nothing deleted) when it times out."""

    def __init__(self, cog: Privacy, user_id: int) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Delete my data", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        report = await privacy.purge_user(self.cog.db, self.user_id)
        self.stop()
        await interaction.response.edit_message(
            content=None,
            embed=ok_embed(
                f"Done. Removed or anonymized **{report.total:,}** record(s) linked to your Discord "
                "account across all servers. Public Clash of Clans game data is no longer associated "
                "with you."
            ),
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was deleted.", view=None)


class Privacy(BaseCog):
    privacy_group = app_commands.Group(name="privacy", description="See or delete the data stored about you")

    async def cog_load(self) -> None:
        self.retention_loop.start()

    async def cog_unload(self) -> None:
        self.retention_loop.cancel()

    # ------------------------------------------------------------------ commands

    @privacy_group.command(name="mydata", description="See what ClashHero stores that is linked to you")
    async def mydata(self, interaction: discord.Interaction) -> None:
        summary = await privacy.user_data_summary(self.db, interaction.user.id)
        links = await self.db.get_links(interaction.user.id)
        e = await make_embed(self.bot, interaction.guild_id, title="Your data in ClashHero")
        if links:  # in the description: a field holds only about eight of the 25 one can link
            heading = f"**Linked Clash accounts ({len(links)})**\n"
            e.description = heading + fit_lines([account_line(r) for r in links], 4096 - len(heading))
        made = {t: n for t, n in summary.items() if t.endswith(_MADE)}
        about = {t: n for t, n in summary.items() if t not in made and t != "player_links"}  # listed above
        if about or not made:
            nothing = "Nothing else stored." if links else "Nothing stored."
            e.add_field(
                name="Also stored about you" if links else "Stored about you",
                value=fit_lines(record_lines(about)) if about else nothing,
                inline=False,
            )
        if made:
            e.add_field(
                name="What you set up for servers (stays there without your name if you delete your data)",
                value=fit_lines(record_lines(made)),
                inline=False,
            )
        if summary:
            e.set_footer(text="Use /privacy delete to delete your data.")
        await interaction.response.send_message(embed=e, ephemeral=True)

    @privacy_group.command(name="delete", description="Delete all data linked to your Discord account")
    async def delete(self, interaction: discord.Interaction) -> None:
        if not await privacy.user_data_summary(self.db, interaction.user.id):
            await interaction.response.send_message("Nothing is stored about you.", ephemeral=True)
            return
        view = ConfirmDelete(self, interaction.user.id)
        await interaction.response.send_message(
            "This removes your linked accounts, alerts, roster signups and target calls in **every** "
            "server, and anonymizes things you configured for servers (such as reminders). "
            "It can't be undone.",
            view=view,
            ephemeral=True,
        )
        await view.remember(interaction)

    @app_commands.command(name="about", description="About ClashHero, its terms and privacy policy")
    async def about(self, interaction: discord.Interaction) -> None:
        cfg = self.bot.config
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title="ClashHero",
            description="Clan management for Clash of Clans: legend tracking, war and CWL tools, "
            "rosters, logs, reminders and more. Use `/help` to see every command.",
        )
        e.add_field(name="Version", value=__version__)
        e.add_field(name="Servers", value=str(len(self.bot.guilds)))
        your_data = "`/privacy mydata` · `/privacy delete`"
        if cfg.privacy_url.startswith(WEBSITE_URL):  # not another operator's own
            your_data += f"\nPrivacy policy and terms updated {POLICIES_UPDATED}"
        e.add_field(name="Your data", value=your_data, inline=False)
        view = discord.ui.View()
        for label, url in (
            ("Website", WEBSITE_URL),
            ("All commands", COMMANDS_URL),
            ("Terms of Service", cfg.terms_url),
            ("Privacy Policy", cfg.privacy_url),
            ("Support", cfg.support_url),
        ):
            if url:
                view.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url))
        e.set_footer(text=SUPERCELL_DISCLAIMER)
        await interaction.response.send_message(embed=e, view=view, ephemeral=True)

    # ------------------------------------------------------------------ server lifecycle

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        report = await privacy.purge_guild(self.db, guild.id)
        log.info("Removed from guild %s; purged %d rows", guild.id, report.total)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.db.execute("DELETE FROM guild_departures WHERE guild_id = ?", (guild.id,))

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        purged, waiting = await privacy.settle_departures(
            self.db, {g.id for g in self.bot.guilds}, datetime.now(UTC)
        )
        if purged:
            log.info("Removed from %d server(s) while offline; deleted their data: %s", len(purged), purged)
        if waiting:
            log.warning(
                "No longer in %d of the servers the bot has data for. That's most of them, so nothing is "
                "deleted yet: if the bot isn't back in them within %d days, their data is deleted then.",
                len(waiting),
                privacy.DEPARTURE_GRACE_DAYS,
            )

    # ------------------------------------------------------------------ retention

    @keep_running
    @tasks.loop(hours=24)
    async def retention_loop(self) -> None:
        now = datetime.now(UTC)
        report = await privacy.purge_old_data(self.db, now)
        purged = await privacy.purge_departed_guilds(self.db, now)
        log.info("Retention: removed %d old rows, purged %d departed server(s)", report.total, len(purged))

    @retention_loop.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot) -> None:
    await bot.add_cog(Privacy(bot))
