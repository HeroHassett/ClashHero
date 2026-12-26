"""Clan Capital: Raid Weekends, Capital Gold contributions and a player's raid history."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import discord
from discord import app_commands

from clashhero.cogs._base import BaseCog, answered_not_followed, send_answer
from clashhero.cogs._capital_views import CAPITAL_ITEMS, LATEST, Shown, menu_ids, page_view
from clashhero.cogs._live_embeds import (
    PAGE_LIMIT,
    RAID_STARTER,
    clan_header,
    clan_row_header,
    fit_names,
    fit_table,
    icon_text,
    raid_not_started,
    since_lines,
)
from clashhero.cogs._log_embeds import arrow, raid_medal_lines
from clashhero.cogs._options import CLAN_OPTION, PLAYERS_OPTION, SEASON_OPTION, USERS_OPTION
from clashhero.cogs._war_embeds import (
    bold_count,
    escape,
    left_note,
    listed,
    name_marks,
    phone_table,
    plural,
    resolve_player_tags,
    same_names,
)
from clashhero.cogs._war_views import Page
from clashhero.repos import capital as cap_repo
from clashhero.repos.autoboards import from_iso
from clashhero.repos.war import player_names
from clashhero.services.collector import ANEW, ANSWER_SECONDS, api_down
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import maintenance_notice, make_embed, name_and_tag, player_link, saved_line, ts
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

WEEK = timedelta(days=7)
LISTED_WEEKENDS = 12  # of a player's history; every one of them counts in the totals
LAST_SEASON = "1"  # what the buttons under the contributions call it (see Shown.when)
SEASON_CHOICES = [
    app_commands.Choice(name="This season", value="current"),
    app_commands.Choice(name="Last season", value="last"),
]


def _stat(icon: str, value: Any, label: str) -> str:
    """``{icon} **12,345** label`` (no icon when it isn't uploaded)."""
    shown = f"{value:,}" if isinstance(value, int) else str(value)
    return icon_text(icon, f"**{shown}**", label)


def is_on(summary: Mapping[str, Any]) -> bool:
    return from_iso(summary["end_time"]) > utcnow()


def is_final(summary: Mapping[str, Any]) -> bool:
    """Whether a weekend's numbers are its last ones: the game closes it some minutes after its end, and
    while the game can't be asked the stored ones are from before."""
    return summary.get("state") != "ongoing"


def raid_weekend_lines(summary: Mapping[str, Any]) -> list[str]:
    """When the Raid Weekend ends or ended, then its loot, attacks, districts and (once paid) medals."""
    gold, sword = EMOJIS.get("res_capital_gold"), EMOJIS.get("ui_sword")
    end, on = ts(summary["end_time"]), is_on(summary)
    return [
        icon_text(EMOJIS.get("ui_stopwatch"), f"**Ongoing**{SEP}ends {end}" if on else f"Ended {end}"),
        *([] if on or is_final(summary) else ["-# The final numbers aren't in yet."]),
        _stat(gold, summary.get("total_loot") or 0, "Capital Gold looted"),
        icon_text(sword, bold_count(summary.get("attack_count") or 0, "attack"))
        + f" · {bold_count(summary.get('districts_destroyed') or 0, 'district')} destroyed",
        *raid_medal_lines(summary),
    ]


def raid_weekend_text(
    summary: Mapping[str, Any],
    members: Sequence[Mapping[str, Any]],
    same: Collection[str] = (),
    notes: Sequence[str] = (),
) -> str:
    """The weekend's totals (under the ``notes``), then every raider by loot in a table (name last, with
    the tag behind the names of those in ``same``)."""
    head = "\n".join([*notes, *raid_weekend_lines(summary)])
    if not members:
        nobody = "Nobody raided." if is_final(summary) else "Nobody has raided yet."
        return f"{head}\n\n{nobody}" if is_on(summary) or is_final(summary) else head
    data = [
        (i, f"{m['attacks']}/{m['attack_limit']}", f"{m['loot']:,}", m["name"])
        for i, m in enumerate(members, 1)
    ]
    heads, tails = ["#", "ATK", "LOOT", "NAME"], name_marks(members, same)
    return f"{head}\n{phone_table(data, heads, limit=PAGE_LIMIT - len(head), tails=tails)}"


def attacks_left(members: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The raiders who haven't made all the attacks the game gives them, who has most of them left first.
    Who hasn't made any isn't a raider yet."""
    left = [m for m in members if 0 < m["attacks"] < m["attack_limit"]]
    return sorted(left, key=lambda m: (m["attacks"] - m["attack_limit"], *cap_repo.by_name(m)))


def read_weekend(entry: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A Raid Weekend from the game's log as it would be stored: its totals, and its raiders by loot."""
    summary = {
        "start_time": entry.start_time.time.replace(tzinfo=UTC).isoformat(),
        "end_time": entry.end_time.time.replace(tzinfo=UTC).isoformat(),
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


def weekend_id(summary: Mapping[str, Any]) -> str:
    """The day a Raid Weekend began (``2026-12-18``), which its buttons and menus know it by."""
    return summary["start_time"][:10]


def weekend_options(
    weekends: Iterable[Mapping[str, Any]], shown: Mapping[str, Any] | None
) -> list[discord.SelectOption]:
    """The menu of a clan's stored Raid Weekends and the shown one, which may come from the game."""
    rows = {weekend_id(w): w for w in [*weekends, *([shown] if shown else [])]}
    current, options = weekend_id(shown) if shown else "", []
    for day in menu_ids(rows, current):
        w = rows[day]
        done = f"{w['total_loot'] or 0:,} looted{SEP}{plural(w['attack_count'] or 0, 'attack')}"
        options.append(
            discord.SelectOption(
                label=weekend_dates(w["start_time"]),
                value=day,
                description=f"Ongoing{SEP}{done}" if is_on(w) else done,
                default=day == current,
            )
        )
    return options


def history_table(rows: Sequence[Mapping[str, Any]], one_player: bool, room: int) -> str:
    """A row for each weekend, or with several accounts a row for each account under the weekend's dates."""
    now = utcnow()
    dates = [weekend_dates(r["start_time"], now) for r in rows]
    done = [(f"{r['attacks']}/{r['attack_limit']}", f"{r['loot']:,}") for r in rows]
    if one_player:
        data = [(when, *numbers) for when, numbers in zip(dates, done, strict=True)]
        return fit_table(data, ["WEEKEND", "ATK", "LOOT"], room, left=(0,), named=False)
    data = [(*numbers, r["name"]) for numbers, r in zip(done, rows, strict=True)]
    return phone_table(data, ["ATK", "LOOT", "NAME"], limit=room, groups=dates, tails=name_marks(rows))


def history_text(rows: Sequence[Mapping[str, Any]], one_player: bool) -> str:
    """What was done in all of the weekends (``rows``, newest first), then a table of the latest ones."""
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
    text = "\n".join(head)
    if len(weekends) > LISTED_WEEKENDS:
        note = f"-# The latest **{LISTED_WEEKENDS}** are listed."
        recent = [r for r in rows if r["start_time"] in weekends[:LISTED_WEEKENDS]]
        table = history_table(recent, one_player, 4090 - len(text) - len(note))
        if table.endswith("```"):  # else fewer of them fit, and the table says how much is missing
            return f"{text}\n{note}\n{table}"
    return f"{text}\n{history_table(rows, one_player, 4090 - len(text))}"


class FoundWeekend(NamedTuple):
    """What /capital raids has to show."""

    summary: Mapping[str, Any] | None  # None: there is no such weekend
    members: Sequence[Mapping[str, Any]]
    notes: Sequence[str] = ()  # the lines above it
    saved: bool = False  # what's stored of a clan the bot doesn't follow: the game couldn't be asked


class RaidingClan(NamedTuple):
    name: str
    badge: str | None
    members: set[str]  # their tags


class Capital(BaseCog):
    capital = app_commands.Group(name="capital", description="Clan Capital raids and contributions")

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*CAPITAL_ITEMS)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(*CAPITAL_ITEMS)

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
        embed, view = await self.render_raids(interaction.guild_id, Shown("raids", tag, str(weeks_back)))
        await interaction.followup.send(embed=embed, view=view)

    async def render_raids(self, guild_id: int | None, shown: Shown) -> Page:
        """One of a clan's Raid Weekends, with its buttons and menus."""
        tag = shown.tag
        followed = tag in await self.db.all_clan_tags()
        weekends = await cap_repo.raid_weekends(self.db, tag)
        found = await self._find_weekend(shown, weekends, followed)
        clan = await self._raiding_clan(tag, followed, ask=not found.saved)
        summary, members, missing = found.summary, found.members, []
        if summary is None:
            title, text = "Raid Weekend", "\n".join(found.notes)
        else:
            title = f"Raid Weekend{SEP}{weekend_dates(summary['start_time'])}"
            on, final = is_on(summary), is_final(summary)
            if followed and (on or final):  # else who was in the clan, or who raided, isn't known
                raided = {m["player_tag"] for m in members if m["attacks"]}
                absent = await cap_repo.raid_non_participants(self.db, tag, summary["start_time"])
                missing = [m for m in absent if m["player_tag"] not in raided]
            same = same_names([*members, *missing])
            text = raid_weekend_text(summary, members, same, found.notes)
        e = await make_embed(
            self.bot,
            guild_id,
            title=icon_text(EMOJIS.get("res_capital_gold"), title),
            description=text,
            timestamp=discord.utils.utcnow(),
        )
        clan_header(e, clan.name, tag, clan.badge)
        if summary is not None and not shown.picked and shown.when != LATEST:
            shown = shown._replace(when=weekend_id(summary))  # counted back it's another one next week
        menu = weekend_options(weekends, summary)
        view = await page_view(self.db, guild_id, shown, menu="weekend", options=menu)
        if summary is None or not (on or final):
            return e, view
        unused = attacks_left(members)
        if on:  # who has left the clan can't attack for it any more
            unused = [] if found.saved else [m for m in unused if m["player_tag"] in clan.members]
        if unused:
            names = [f"{listed(m, same)} {m['attacks']}/{m['attack_limit']}" for m in unused]
            e.add_field(
                name=f"{arrow('down')} Attacks {'left' if on else 'missed'} ({len(unused)})",
                value=fit_names(names),
                inline=False,
            )
        if missing:
            names = [listed(m, same) for m in missing]
            label, note = "Not raided yet", ""
            if not on:
                label, note = "Didn't raid", await self._members_note(tag, summary)
            e.add_field(
                name=f"{arrow('down')} {label} ({len(missing)})",
                value=fit_names(names, 1024 - len(note)) + note,
                inline=False,
            )
        return e, view

    async def _find_weekend(
        self, shown: Shown, weekends: Sequence[Mapping[str, Any]], followed: bool
    ) -> FoundWeekend:
        """The weekend that's asked for, from the stored ones if it can be. The clans the bot follows are
        read every ten minutes. When that can be too old, it asks the game once, unless that's known to be
        down: a leader may just have started the weekend that is on, or the stored one has ended since. It
        also asks for what isn't stored, and about every other clan."""
        now = utcnow()
        live = raid_weekend(now)  # by the calendar: a clan is only in it once a leader has started it
        tag, picked = shown.tag, shown.picked
        back = 0 if picked else int(shown.when)
        if picked == live.id and live.contains(now):
            picked = None  # that's the latest one: a clan that isn't in it yet reads why
        asked = [w for w in weekends if weekend_id(w) == picked] if picked else weekends[back:]
        stored = asked[0] if asked else None
        begun = weekend_id(stored) if stored else None
        waiting = live.contains(now) and not picked and not back and (begun is None or begun < live.id)
        closing = stored is not None and not is_on(stored) and not is_final(stored)
        members = await cap_repo.raid_members(self.db, tag, stored["start_time"]) if stored else []
        if followed and stored and (maintenance_notice(self.bot) or not (waiting or closing)):
            return FoundWeekend(stored, members)
        # Counted back, the stored one can have another place in the game's log.
        day = picked or (begun if followed and back else None)
        back = (live.start - from_iso(day)) // WEEK if day else back
        question = self.coc.get_raid_log(tag, limit=back + 1, **ANEW)
        try:
            answer = await asyncio.wait_for(question, ANSWER_SECONDS if stored else None)
        except Exception as error:
            if stored and followed:  # whatever is wrong there: what the bot has read is better than nothing
                return FoundWeekend(stored, members)
            if not stored or not api_down(error, self.bot):
                raise
            at = stored["end_time" if is_final(stored) else "start_time"]
            return FoundWeekend(stored, members, [saved_line(self.bot, at)], saved=True)
        log = [read_weekend(w) for w in answer]
        found = [w for w in log if weekend_id(w[0]) == day] if day else log[back:]
        if found:
            stored, members = found[0]
        if waiting and (not stored or weekend_id(stored) < live.id):
            notes = [icon_text(EMOJIS.get("ui_stopwatch"), raid_not_started(live)), f"-# {RAID_STARTER}"]
            if stored:
                notes = [notes[0], f"{notes[1]} Below is the last one.", ""]
        elif not stored and picked:
            dates = weekend_dates(f"{picked}T07:00:00+00:00")
            notes = [f"The game has no Raid Weekend of this clan from **{dates}**."]
        elif not stored and log:
            notes = [f"The game only has {bold_count(len(log), 'Raid Weekend')} of this clan."]
        else:
            notes = [] if stored else ["This clan hasn't been in a Raid Weekend yet."]
        return FoundWeekend(stored, members, notes)

    async def _raiding_clan(self, tag: str, followed: bool, *, ask: bool) -> RaidingClan:
        """The clan's name, badge and members. For one that the bot doesn't follow they come from the
        game, unless that just couldn't be asked."""
        if ask and not followed:
            try:
                clan = await asyncio.wait_for(self.coc.get_clan(tag), ANSWER_SECONDS)
            except Exception as error:
                if not api_down(error):
                    raise
            else:
                badge = getattr(getattr(clan, "badge", None), "url", None)
                return RaidingClan(clan.name, badge, {m.tag for m in clan.members})
        row = await self.db.get_clan_row(tag)
        members = {r["player_tag"] for r in await self.db.clan_member_rows(tag)}
        name, badge = (row["name"], row["badge_url"]) if row else (None, None)
        return RaidingClan(name or tag, badge, members)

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
        tag, last = await resolve_clan(interaction, clan), season is not None and season.value == "last"
        shown = Shown("gold", tag, LAST_SEASON if last else LATEST)
        embed, view = await self.render_contributions(interaction.guild_id, shown)
        await interaction.response.send_message(embed=embed, view=view)

    async def render_contributions(self, guild_id: int | None, shown: Shown) -> Page:
        """The Capital Gold a clan was given in this season or the last one, with the buttons and the menu."""
        tag, last = shown.tag, shown.when != LATEST
        s = previous_game_season() if last else game_season()
        rows = await cap_repo.capital_contributions(self.db, tag, s.id)
        data = [(i, f"{r['capital_gold']:,}", r["name"]) for i, r in enumerate(rows, 1)]
        ended = s.end <= utcnow()
        when = [
            icon_text(EMOJIS.get("ui_stopwatch"), f"Season {'ended' if ended else 'ends'} {ts(s.end)}"),
            *since_lines(s, {tag: await cap_repo.counted_since(self.db, tag, s.start)}, {}),
        ]
        if ended and not rows:  # the bot may not have been there yet: no total of 0
            text = "\n".join([f"ClashHero has no contributions recorded {season_reach(s)}.", *when])
        elif not rows:
            text = "\n".join([*when, "", "No contributions recorded yet."])
        else:
            total = f"**{sum(r['capital_gold'] for r in rows):,}** from {bold_count(len(rows), 'player')}"
            head, note = "\n".join([total, *when]), left_note(rows)
            room = PAGE_LIMIT - len(head) - len(note)
            table = phone_table(data, ["#", "GOLD", "NAME"], limit=room, tails=name_marks(rows))
            text = f"{head}\n{table}{note}"
        clan_row = await self.db.get_clan_row(tag)
        e = await make_embed(
            self.bot,
            guild_id,
            title=icon_text(EMOJIS.get("res_capital_gold"), "Capital Gold contributions"),
            description=text,
            timestamp=discord.utils.utcnow(),
        )
        e.set_footer(text=f"Season {season_label(s)}")
        clan_row_header(e, clan_row, tag)
        label, when = ("This season", LATEST) if last else ("Last season", LAST_SEASON)
        return e, await page_view(self.db, guild_id, shown, other=(label, shown._replace(when=when)))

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
