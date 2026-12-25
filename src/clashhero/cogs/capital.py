"""Clan Capital: Raid Weekends, Capital Gold contributions and a player's raid history."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog, answered_not_followed, send_answer
from clashhero.cogs._live_embeds import clan_row_header, fit_names, fit_table, icon_text, since_lines
from clashhero.cogs._log_embeds import arrow, raid_medal_lines
from clashhero.cogs._options import CLAN_OPTION, PLAYERS_OPTION, SEASON_OPTION, USERS_OPTION
from clashhero.cogs._war_embeds import bold_count, escape, phone_table, resolve_player_tags
from clashhero.repos import capital as cap_repo
from clashhero.repos.autoboards import from_iso
from clashhero.repos.war import player_names
from clashhero.services.collector import api_down
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import make_embed, name_and_tag, player_link, saved_line, shown_name, ts
from clashhero.utils.resolve import clan_autocomplete, player_autocomplete, resolve_clan
from clashhero.utils.seasons import (
    day_range,
    game_season,
    previous_game_season,
    raid_weekend,
    season_label,
    season_reach,
    utcnow,
)
from clashhero.utils.style import SEP

LISTED_WEEKENDS = 12  # of a player's history; every one of them counts in the totals
SEASON_CHOICES = [
    app_commands.Choice(name="This season", value="current"),
    app_commands.Choice(name="Last season", value="last"),
]


def _stat(icon: str, value: Any, label: str) -> str:
    """``{icon} **12,345** label`` (no icon when it isn't uploaded)."""
    shown = f"{value:,}" if isinstance(value, int) else str(value)
    return icon_text(icon, f"**{shown}**", label)


def raid_weekend_lines(summary: Mapping[str, Any]) -> list[str]:
    """When the Raid Weekend ends or ended, then its loot, attacks, districts and (once paid) medals."""
    gold, sword = EMOJIS.get("res_capital_gold"), EMOJIS.get("ui_sword")
    end = ts(summary["end_time"])
    when = f"**Ongoing**{SEP}ends {end}" if summary.get("state") == "ongoing" else f"Ended {end}"
    return [
        icon_text(EMOJIS.get("ui_stopwatch"), when),
        _stat(gold, summary.get("total_loot") or 0, "Capital Gold looted"),
        icon_text(sword, bold_count(summary.get("attack_count") or 0, "attack"))
        + f" · {bold_count(summary.get('districts_destroyed') or 0, 'district')} destroyed",
        *raid_medal_lines(summary),
    ]


def raid_weekend_text(
    summary: Mapping[str, Any], members: Sequence[Mapping[str, Any]], same: Collection[str] = ()
) -> str:
    """The weekend's totals, then every raider by loot in a table (name last, with the tag behind the
    names of those in ``same``)."""
    head = "\n".join(raid_weekend_lines(summary))
    if not members:
        return f"{head}\n\nNobody has raided yet."
    data = [
        (i, f"{m['attacks']}/{m['attack_limit']}", f"{m['loot']:,}", m["name"])
        for i, m in enumerate(members, 1)
    ]
    heads, tails = ["#", "ATK", "LOOT", "NAME"], tag_tails(members, same)
    return f"{head}\n{phone_table(data, heads, limit=4090 - len(head), tails=tails)}"


def attacks_left(members: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The raiders who haven't made all the attacks the game gives them, who has most of them left first.
    Who hasn't made any isn't a raider yet."""
    left = [m for m in members if 0 < m["attacks"] < m["attack_limit"]]
    return sorted(left, key=lambda m: (m["attacks"] - m["attack_limit"], *cap_repo.by_name(m)))


def listed(player: Mapping[str, Any], same: Collection[str]) -> str:
    """A player's name in a list, with the tag if they're in ``same``."""
    name, tag = player["name"], player["player_tag"]
    return name_and_tag(name, tag) if tag in same else escape(name, tag)


def read_weekend(entry: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A raid weekend from the game's log as it would be stored: its totals, and its raiders by loot."""
    summary = {
        "start_time": entry.start_time.time.isoformat(),
        "end_time": entry.end_time.time.isoformat(),
        "state": str(getattr(entry.state, "value", entry.state)),
        "total_loot": entry.total_loot,
        "attack_count": entry.attack_count,
        "districts_destroyed": entry.destroyed_district_count,
        "offensive_reward": entry.offensive_reward,
        "defensive_reward": entry.defensive_reward,
    }
    members = [
        {
            "player_tag": m.tag,
            "name": m.name,
            "attacks": m.attack_count,
            "attack_limit": m.attack_limit + (m.bonus_attack_limit or 0),
            "loot": m.capital_resources_looted,
        }
        for m in entry.members or []
    ]
    return summary, sorted(members, key=lambda m: -m["loot"])


def weekend_dates(start: str, now: datetime | None = None) -> str:
    """The days of the Raid Weekend that began at ``start``: ``Dec 18 – 21``, or ``Dec 18 – 21, 2026``
    once that's another year. The same for every reader: a date that Discord converts would be a day
    early in America."""
    weekend = raid_weekend(from_iso(start))
    dates = day_range(weekend.start, weekend.end)
    this_year = (now or utcnow()).year
    return dates if this_year in (weekend.start.year, weekend.end.year) else f"{dates}, {weekend.end.year}"


def same_names(players: Iterable[tuple[str | None, str]]) -> set[str]:
    """The tags of those players (name, tag) who share their name with another one of them."""
    tags: dict[str, set[str]] = {}
    for name, tag in players:
        tags.setdefault(shown_name(name, tag), set()).add(tag)
    return {tag for group in tags.values() if len(group) > 1 for tag in group}


def tag_tails(rows: Iterable[Mapping[str, Any]], same: Collection[str]) -> list[str]:
    """For a table: the tag behind the name of each player in ``same``."""
    return [f" {r['player_tag']}" if r["player_tag"] in same else "" for r in rows]


def history_text(rows: Sequence[Mapping[str, Any]], one_player: bool) -> str:
    """What was done in all of the weekends (``rows``, newest first), then a table of the latest ones: a
    row for each, or with several accounts a row for each account under the weekend's dates."""
    head = [icon_text(EMOJIS.get("res_capital_gold"), "Raid history")]
    if not rows:
        return f"{head[0]}\nNo raids recorded yet."
    now = utcnow()
    weekends = list(dict.fromkeys(r["start_time"] for r in rows))
    head[0] += f"{SEP}{bold_count(len(weekends), 'Raid Weekend')}"
    attacks, loot = sum(r["attacks"] for r in rows), sum(r["loot"] for r in rows)
    head.append(
        icon_text(EMOJIS.get("ui_sword"), f"{bold_count(attacks, 'attack')}{SEP}**{loot:,}** Capital Gold")
    )
    latest = raid_weekend(from_iso(weekends[0]))
    if latest.contains(now):
        on = f"{weekend_dates(weekends[0], now)} is still on, ends {ts(latest.end)}"
        head.append(icon_text(EMOJIS.get("ui_stopwatch"), on))
    if len(weekends) > LISTED_WEEKENDS:
        head.append(f"-# The latest **{LISTED_WEEKENDS}** are listed.")
    text = "\n".join(head)
    listed = [r for r in rows if r["start_time"] in weekends[:LISTED_WEEKENDS]]
    dates = [weekend_dates(r["start_time"], now) for r in listed]
    done = [(f"{r['attacks']}/{r['attack_limit']}", f"{r['loot']:,}") for r in listed]
    room = 4090 - len(text)
    if one_player:
        data = [(when, *numbers) for when, numbers in zip(dates, done, strict=True)]
        table = fit_table(data, ["WEEKEND", "ATK", "LOOT"], room, left=(0,), named=False)
    else:
        data = [(*numbers, r["name"]) for numbers, r in zip(done, listed, strict=True)]
        tails = tag_tails(listed, same_names((r["name"], r["player_tag"]) for r in listed))
        table = phone_table(data, ["ATK", "LOOT", "NAME"], limit=room, groups=dates, tails=tails)
    return f"{text}\n{table}"


class Capital(BaseCog):
    capital = app_commands.Group(name="capital", description="Clan Capital raids and contributions")

    @capital.command(name="raids", description="Raid Weekend summary with each member's attacks and loot")
    @app_commands.describe(
        clan=CLAN_OPTION,
        weeks_back="0 = latest Raid Weekend (default), 1 = the one before, ...",
    )
    @app_commands.autocomplete(clan=clan_autocomplete)
    async def raids(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        weeks_back: app_commands.Range[int, 0, 9] = 0,
    ) -> None:
        tag = await resolve_clan(interaction, clan, must_be_tracked=False)
        await interaction.response.defer()
        weekend = await cap_repo.raid_weekend(self.db, tag, weeks_back)
        tracked = tag in await self.db.all_clan_tags()
        saved, entry = None, None
        if weekend is None or not tracked:  # not collected yet, or not any more: ask the game
            try:
                log = list(await self.coc.get_raid_log(tag, limit=weeks_back + 1))
            except Exception as e:
                if weekend is None or not api_down(e):
                    raise
                at = weekend["end_time" if weekend["state"] == "ended" else "start_time"]
                saved = saved_line(self.bot, at)
            else:
                if len(log) <= weeks_back:
                    await interaction.followup.send("No raid weekend found.")
                    return
                entry = log[weeks_back]
        missing = []
        if entry is not None:
            summary, members = read_weekend(entry)
        else:
            summary, members = weekend, await cap_repo.raid_members(self.db, tag, weekend["start_time"])
            if tracked:  # else the stored members aren't the clan's
                missing = await cap_repo.raid_non_participants(self.db, tag, weekend["start_time"])
        same = same_names((p["name"], p["player_tag"]) for p in [*members, *missing])
        text = raid_weekend_text(summary, members, same)
        clan_row = await self.db.get_clan_row(tag)
        title = f"Raid Weekend{SEP}{weekend_dates(summary['start_time'])}"
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=icon_text(EMOJIS.get("res_capital_gold"), title),
            description=f"{saved}\n{text}" if saved else text,
        )
        clan_row_header(e, clan_row, tag)
        ongoing, unused = summary["state"] == "ongoing", attacks_left(members)
        if ongoing:  # who has left the clan can't attack for it any more
            here = {r["player_tag"] for r in await self.db.clan_member_rows(tag)}
            unused = [m for m in unused if m["player_tag"] in here]
        if unused:
            names = [f"{listed(m, same)} {m['attacks']}/{m['attack_limit']}" for m in unused]
            e.add_field(
                name=f"{arrow('down')} Attacks {'left' if ongoing else 'missed'} ({len(unused)})",
                value=fit_names(names),
                inline=False,
            )
        if missing:
            names = [listed(m, same) for m in missing]
            label, note = "Not raided yet", ""
            if not ongoing:
                label, note = "Didn't raid", await self._members_note(tag, summary)
            e.add_field(
                name=f"{arrow('down')} {label} ({len(missing)})",
                value=fit_names(names, 1024 - len(note)) + note,
                inline=False,
            )
        await interaction.followup.send(embed=e)

    async def _members_note(self, tag: str, weekend: Mapping[str, Any]) -> str:
        """The line under who didn't raid in a weekend that ended before the clan was added: who joined or
        left in between isn't known, so they are the members of the day it was added."""
        since = await cap_repo.counted_since(self.db, tag, from_iso(weekend["start_time"]))
        if since is None or since <= from_iso(weekend["end_time"]):
            return ""
        return f"\n-# Members as of {ts(since, 'D')}, when ClashHero started tracking this clan."

    @capital.command(name="contributions", description="Capital Gold contributed per member this season")
    @app_commands.choices(season=SEASON_CHOICES)
    @app_commands.autocomplete(clan=clan_autocomplete)
    @app_commands.describe(
        clan=CLAN_OPTION,
        season=SEASON_OPTION,
    )
    async def contributions(
        self,
        interaction: discord.Interaction,
        clan: str | None = None,
        season: app_commands.Choice[str] | None = None,
    ) -> None:
        tag = await resolve_clan(interaction, clan)
        s = previous_game_season() if season and season.value == "last" else game_season()
        rows = await cap_repo.capital_contributions(self.db, tag, s.id)
        data = [(i + 1, f"{r['capital_gold']:,}", r["name"]) for i, r in enumerate(rows)]
        total = sum(r["capital_gold"] for r in rows)
        gold = EMOJIS.get("res_capital_gold")
        ended = s.end <= utcnow()
        givers = f"**{len(rows)}** member{'s' * (len(rows) != 1)}"
        when = [
            icon_text(EMOJIS.get("ui_stopwatch"), f"Season {'ended' if ended else 'ends'} {ts(s.end)}"),
            *since_lines(s, {tag: await cap_repo.counted_since(self.db, tag, s.start)}, {}),
        ]
        if ended and not rows:  # the bot may not have been there yet: no total of 0
            text = "\n".join([f"ClashHero has no contributions recorded {season_reach(s)}.", *when])
        else:
            head = "\n".join([_stat(gold, total, f"Capital Gold contributed by {givers}"), *when])
            none = "No contributions recorded yet."
            text = f"{head}\n{phone_table(data, ['#', 'GOLD', 'NAME'], limit=4090 - len(head), empty=none)}"
        clan_row = await self.db.get_clan_row(tag)
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=icon_text(gold, "Capital Gold contributions"),
            description=text,
        )
        e.set_footer(text=f"Season {season_label(s)}")
        clan_row_header(e, clan_row, tag)
        await interaction.response.send_message(embed=e)

    @capital.command(name="history", description="A player's Raid Weekends (attacks and loot)")
    @app_commands.autocomplete(player=player_autocomplete)
    @app_commands.describe(
        player=PLAYERS_OPTION,
        user=USERS_OPTION,
    )
    async def history(
        self, interaction: discord.Interaction, player: str | None = None, user: discord.User | None = None
    ) -> None:
        tags = await resolve_player_tags(interaction, player, user)
        rows = await cap_repo.player_raid_history(self.db, tags)
        if player and not rows and await answered_not_followed(interaction, tags[0]):
            return
        if len(tags) == 1:  # "Name (#TAG)" linked to their profile
            names = {r["player_tag"]: r["name"] for r in reversed(rows)}  # the newest
            names = names or await player_names(self.db, tags)
            title, url = name_and_tag(names.get(tags[0]), tags[0]), player_link(tags[0])
        else:
            title, url = f"{escape((user or interaction.user).display_name)} ({len(tags)} accounts)", None
        e = await make_embed(
            self.bot,
            interaction.guild_id,
            title=title[:256],
            url=url,
            description=history_text(rows, len(tags) == 1),
            timestamp=discord.utils.utcnow(),
        )
        await send_answer(interaction, embed=e)


async def setup(bot) -> None:
    await bot.add_cog(Capital(bot))
