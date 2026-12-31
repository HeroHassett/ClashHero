"""``/requirements report``: who doesn't meet a clan's rules, and what leaders can do about it from there.

Every answer is a private message of its own and stays as it was sent. What's pressed under it goes by the
rules and the numbers as they are then.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain

import discord

from clashhero.cogs._accounts_ui import MAX_OPTIONS, shown_now, th_emoji
from clashhero.cogs._base import post_here, send_embeds, send_error
from clashhero.cogs._base_views import PanelView
from clashhero.cogs._log_embeds import clan_author, same_names
from clashhero.cogs._requirement_embeds import (
    Clan,
    clan_of,
    name_of,
    not_there_embeds,
    not_there_yet,
    report_embeds,
    season_line,
    still_on,
)
from clashhero.cogs._requirement_text import reason
from clashhero.cogs._roster_views import md_name, safe_name
from clashhero.cogs._war_embeds import bold_count, plural
from clashhero.repos import requirement_report as reports
from clashhero.repos import requirements as repo
from clashhero.repos.push_text import read_players
from clashhero.repos.requirement_facts import Member
from clashhero.repos.requirement_report import Person, Report, public
from clashhero.repos.requirement_rules import JOINING
from clashhero.repos.requirements import Setup
from clashhero.utils.checks import require
from clashhero.utils.fmt import and_list, clip, data_fresh, maintenance_notice, plain_text, ts
from clashhero.utils.resolve import ResolveError, tag_or_none
from clashhero.utils.seasons import Window, game_season, previous_game_season, season_label
from clashhero.utils.style import GOLD, ICONS, SEP, embed_pages, list_embeds, ok_embed

CLANS_PER_PAGE = MAX_OPTIONS - 1  # when they don't all fit: the last option turns the page
MORE_CLANS = "more"
JOIN, FOR_A_SEASON, FOR_GOOD, AGAIN = "join", "season", "good", "again"  # what the form can do
_MARKUP = re.compile(r"\*\*|<a?:\w+:\d+> ?")  # what a menu would show as it's written


def _now() -> datetime:
    return datetime.now(UTC)


async def open_report(interaction: discord.Interaction, clan_tag: str | None, *, last: bool = False) -> None:
    """Answer with a clan's report, or without one with how all of the server's clans stand."""
    await require(interaction)
    await interaction.response.defer(ephemeral=True, thinking=True)
    season = (previous_game_season if last else game_season)(_now())
    if clan_tag is None:
        clans = await repo.of_server(interaction.client.db, interaction.guild_id)
        if not clans:
            raise ResolveError("No clan here has rules yet. Set them with `/requirements setup`.")
        if len(clans) > 1:
            await _send_overview(interaction, clans, season)
            return
        [clan_tag] = clans
    await _send_report(interaction, *await _read(interaction, clan_tag, season))


async def _rules_of(interaction: discord.Interaction, clan_tag: str) -> tuple[Setup, Clan]:
    """A clan's rules as they are now. They, or the clan, may be gone since the message was sent."""
    db, server = interaction.client.db, interaction.guild_id
    clan = await clan_of(db, clan_tag)
    setup = (await repo.of_server(db, server)).get(clan_tag)
    if setup is not None:
        return setup, clan
    if clan_tag not in await db.get_guild_clans(server):
        raise ResolveError(f"{_bold(clan)} isn't linked to this server any more.")
    raise ResolveError(f"{_bold(clan)} has no rules yet. Set them with `/requirements setup`.")


async def _read(interaction: discord.Interaction, clan_tag: str, season: Window) -> tuple[Report, Clan]:
    setup, clan = await _rules_of(interaction, clan_tag)
    bot = interaction.client
    return await reports.read(bot.db, bot.coc, setup, season, _now()), clan


def _bold(clan: Clan) -> str:
    return f"**{md_name(clan.name, clan.tag)}**"


def old_data(bot) -> list[str]:
    """What to say above everything else after the bot or the game was down: everybody looks as if they had
    been away."""
    if data_fresh(bot, "clans", "players", "wars", "raids"):
        return []
    behind = f"{ICONS['warning']} ClashHero is still catching up with the game, so this may be out of date."
    return [maintenance_notice(bot) or behind]


async def _send(interaction: discord.Interaction, embeds: Sequence[discord.Embed], view: PanelView) -> None:
    """Answer privately in as many messages as it takes, the last one with the buttons."""
    *above, last = embed_pages(embeds)
    for page in above:
        await interaction.followup.send(embeds=page, ephemeral=True)
    if not view.children:
        await interaction.followup.send(embeds=last, ephemeral=True)
        return
    sent = await interaction.followup.send(embeds=last, view=view, ephemeral=True, wait=True)
    await view.remember(interaction, sent)


# ------------------------------------------------------------------ all of the clans


async def _send_overview(
    interaction: discord.Interaction, clans: Mapping[str, Setup], season: Window
) -> None:
    bot, found = interaction.client, []
    for tag, setup in clans.items():  # never at once: the whole bot works with the same database
        report = await reports.read(bot.db, bot.coc, setup, season, _now())
        found.append((await clan_of(bot.db, tag), report))
    found.sort(key=lambda x: safe_name(x[0].name, x[0].tag).casefold())
    lines = [f"{_bold(clan)}{SEP}{_at_a_glance(report)}" for clan, report in found]
    notes = [*old_data(bot), season_line(found[0][1].facts)]
    embeds = list_embeds("Requirements", lines, color=GOLD, notes=notes)
    await _send(interaction, embeds, OverviewView([clan for clan, _ in found], season))


def _at_a_glance(report: Report) -> str:
    """How many of a clan stand out, and for what. Then how many wouldn't get in today: that's no news, but
    without it a leader might not look for them."""
    if not report.facts.members:
        return "its members haven't been read yet"
    if report.facts.unseen and not report.broken:
        return "ClashHero didn't follow it yet"
    few = {p.member.tag for people in report.minimums.values() for p in people}
    others = "other member" if report.new else "member"
    counts = (
        (report.new, f"{bold_count(len(report.new), 'new member')} below the rules"),
        (report.below, f"{bold_count(len(report.below), others)} below the rules"),
        (report.limits, f"**{len(report.limits)}** reached a limit"),
        (few, f"**{len(few)}** below a minimum"),
        (report.cwl, f"**{len(report.cwl)}** not ready for CWL yet"),
    )
    parts = [text for people, text in counts if people] or ["nobody stands out"]
    if report.older:
        parts.append(f"{bold_count(len(report.older), 'older member')} below the rules to join")
    return SEP.join([*parts, *(["not final yet"] if still_on(report) else [])])


class OverviewView(PanelView):
    """A menu of the clans. A pick opens that clan's report below."""

    reopen = "report"

    def __init__(self, clans: Sequence[Clan], season: Window) -> None:
        super().__init__(timeout=840)
        self.clans, self.season, self.start = clans, season, 0
        self._fill()

    def _fill(self) -> None:
        total = len(self.clans)
        shown = self.clans if total <= MAX_OPTIONS else self.clans[self.start : self.start + CLANS_PER_PAGE]
        self.menu.options = [
            discord.SelectOption(label=clip(safe_name(c.name, c.tag), 100), value=c.tag, description=c.tag)
            for c in shown
        ]
        if len(shown) < total:
            now = shown_now(self.start, len(shown), total)
            self.menu.add_option(label="More clans", value=MORE_CLANS, description=now)

    @discord.ui.select(placeholder="Open a clan's report")
    async def menu(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        await require(interaction)
        [picked] = select.values
        if picked == MORE_CLANS:
            self.start += CLANS_PER_PAGE
            if self.start >= len(self.clans):
                self.start = 0
            self._fill()
        # Puts the menu back: Discord says nothing when what it shows is picked again.
        await interaction.response.edit_message(view=self)
        if picked != MORE_CLANS:
            await _send_report(interaction, *await _read(interaction, picked, self.season))


# ------------------------------------------------------------------ a clan's report


async def _send_report(
    interaction: discord.Interaction, report: Report, clan: Clan, *, changed: bool = False
) -> None:
    """``changed``: a leader wanted to post it, but it isn't what they had read."""
    view, notes = ReportView(report, clan), old_data(interaction.client)
    if changed:
        then = "Check it, then press the button below."
        if view.share not in view.children:
            then = "What it says now is only for leaders."
        what = f"Nothing was posted: the report has changed since you opened it. {then}"
        notes.insert(0, f"{ICONS['warning']} {what}")
    await _send(interaction, report_embeds(report, clan, notes=notes), view)


def _left_out(report: Report) -> list[str]:
    """What the version for everyone doesn't say."""
    named = [x.rule for p in report.limits for x in p.findings]
    strikes, bans = named.count("strikes"), named.count("ban")
    parts = {
        f"the strikes of {plural(strikes, 'player')}": strikes,
        f"the {'ban' if bans == 1 else 'bans'} of {plural(bans, 'player')}": bans,
        "new elders and co-leaders below the rules": report.elders,
        "longer-standing members below the rules to join": report.older,
        "what ClashHero can't tell": report.unknown,
        "who is excused": report.excused,
    }
    return [what for what, there in parts.items() if there]


class ReportView(PanelView):
    """What leaders can do from a clan's report: only what there's anything to do for."""

    reopen = "report"

    def __init__(self, report: Report, clan: Clan) -> None:
        super().__init__(timeout=840)
        self.report, self.clan = report, clan
        facts, everyone = report.facts, public(report)
        if facts.over:
            self.other.label = "This season"
        elif facts.late:  # the bot didn't follow the clan in the season before
            self.remove_item(self.other)
        if not not_there_yet(report):
            self.remove_item(self.missing)
        if not facts.members:
            self.remove_item(self.excuse)
        silent = everyone.hushed and not report_embeds(everyone, clan)[0].fields
        if silent or not facts.members or (facts.unseen and not everyone.broken):
            self.remove_item(self.share)  # there'd be nothing in it

    @discord.ui.button(label="Last season")
    async def other(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await self.once(interaction, partial(self._other, interaction))

    async def _other(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        facts = self.report.facts
        season = game_season(_now()) if facts.over else previous_game_season(facts.season.start)
        await _send_report(interaction, *await _read(interaction, self.clan.tag, season))

    @discord.ui.button(label="Who's not there yet")
    async def missing(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await self.once(interaction, partial(self._missing, interaction))

    async def _missing(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        report, clan = await _read(interaction, self.clan.tag, self.report.facts.season)
        if any(report.minimums.values()) and not not_there_yet(report):  # too late: this says who didn't
            await _send_report(interaction, report, clan)
            return
        embeds = not_there_embeds(report)
        first = clan_author(embeds[0], clan.name, clan.tag, clan.badge_url)
        first.description = "\n".join(filter(None, [*old_data(interaction.client), first.description]))
        await send_embeds(interaction, embeds, ephemeral=True)

    @discord.ui.button(label="Excuse somebody")
    async def excuse(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await interaction.response.send_modal(ExcuseForm(self.report, self.clan))

    @discord.ui.button(label="Post for everyone here")
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await self.once(interaction, partial(self._share, interaction))

    async def _share(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.share.disabled:  # pressed twice
            return
        report, clan = await _read(interaction, self.clan.tag, self.report.facts.season)
        everyone, seen = public(report), public(self.report)
        # Who is named for what, and whether it says that there's nobody. Numbers change by the minute.
        if (everyone.named, everyone.hushed) != (seen.named, seen.hushed):
            await _send_report(interaction, report, clan, changed=True)
        else:
            shown = report_embeds(everyone, clan, notes=old_data(interaction.client))
            for n, page in enumerate(embed_pages(shown), 1):
                await post_here(interaction, page, what=f"requirements report of {clan.tag}, part {n}")
            text = "Posted for everyone in this channel. It won't change by itself."
            if left_out := _left_out(report):
                text += f"\nLeft out: {and_list(left_out)}."
            await interaction.followup.send(embed=ok_embed(text), ephemeral=True)
        self.share.disabled = True  # posted, or there's a newer one below
        with suppress(discord.HTTPException):  # closed meanwhile
            await interaction.edit_original_response(view=self)


# ------------------------------------------------------------------ excusing somebody


def _named(report: Report) -> dict[str, Person]:
    """Whoever the report names, in its order, each with everything they're named for."""
    few = report.minimums.values()
    lists = [report.new, report.elders, report.below, report.limits, *few, report.cwl, report.older]
    if report.facts.over:
        lists = [report.limits, *few, report.below, report.new, report.elders, report.older]
    found: dict[str, Person] = {}
    for p in chain(*lists):
        before = found.get(p.member.tag, Person(p.member, ()))
        found[p.member.tag] = Person(p.member, (*before.findings, *p.findings))
    return found


def _options(report: Report) -> list[discord.SelectOption]:
    """Whoever stands out and for what, then whoever is excused, then who is named besides."""
    out = _named(replace(report, older=()))
    people = [(p.member, SEP.join(map(reason, p.findings))) for p in out.values()]
    people += [(m, "Excused now") for m, _ in report.excused if m.tag not in out]
    others = [p for p in report.older if p.member.tag not in out]
    people += [(p.member, SEP.join(map(reason, p.findings))) for p in others]
    twins = same_names((m.name, m.tag) for m, _ in people)
    return [
        discord.SelectOption(
            label=clip(safe_name(m.name, m.tag) + (f" ({m.tag})" if m.tag in twins else ""), 100),
            value=m.tag,
            description=clip(_MARKUP.sub("", why), 100),
            emoji=th_emoji(m.town_hall),
        )
        for m, why in people
    ]


def _choices(report: Report) -> list[discord.RadioGroupOption]:
    """What can happen to somebody, where it can."""
    choices = []
    below = report.new or report.elders or report.below or report.older
    if below or any(rule in JOINING for rule, _ in report.unknown):
        fine = "They're fine with us: the rules to join don't count"
        choices.append((JOIN, fine, "All the other rules still do."))
    if report.facts.over:
        out = f"Leave them out of the season {season_label(report.facts.season)}"
        choices.append((FOR_A_SEASON, out, "No rule counts for them in it."))
    else:
        out = "Leave them out this season"
        choices.append((FOR_A_SEASON, out, "No rule counts for them until it ends."))
    choices.append((FOR_GOOD, "Leave them out for good", "No rule counts for them any more."))
    if report.excused:
        choices.append((AGAIN, "Count the rules for them again", "For somebody who is excused now."))
    return [discord.RadioGroupOption(value=v, label=label, description=more) for v, label, more in choices]


class ExcuseForm(discord.ui.Modal):
    """One player whom some of the clan's rules, or all, aren't for (any more). It's opened from a report, and
    what's sent is checked against how things are then."""

    def __init__(self, report: Report, clan: Clan) -> None:
        title = f"Excuse somebody{SEP}{safe_name(clan.name, clan.tag)}"
        super().__init__(title=clip(title, 45), timeout=3600)
        self.clan_tag, self.season = clan.tag, report.facts.season
        self.names = {m.tag: m.name for m in report.facts.members}
        people, self.menu = _options(report), None
        if people:
            self.menu = discord.ui.Select(
                placeholder="Pick somebody", required=False, min_values=0, options=people[:MAX_OPTIONS]
            )
            more = f"The first {MAX_OPTIONS} of {len(people)}. For anybody else, use the field below."
            self.add_item(
                discord.ui.Label(
                    text="Somebody the report names",
                    description=more if len(people) > MAX_OPTIONS else None,
                    component=self.menu,
                )
            )
        self.typed = discord.ui.TextInput(required=not people, max_length=100, placeholder="#2PP0JCCL")
        self.choice = discord.ui.RadioGroup(options=_choices(report))
        self.add_item(
            discord.ui.Label(
                text="Or somebody else" if people else "Whom?",
                description="A member's exact name, their tag or a link to their profile",
                component=self.typed,
            )
        )
        self.add_item(discord.ui.Label(text="What should happen?", component=self.choice))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        report, clan = await _read(interaction, self.clan_tag, self.season)
        here = await interaction.client.db.clan_member_rows(clan.tag)
        m = self._member(report, clan, {r["player_tag"]: r["name"] for r in here})
        if self.choice.value == AGAIN:
            await repo.unskip(interaction.client.db, interaction.guild_id, clan.tag, m.tag)
            text = f"All rules of {_bold(clan)} count for **{name_of(m)}** now."
            await interaction.followup.send(embed=ok_embed(text), ephemeral=True)
            return
        text = await _excuse(interaction, report, clan, m, self.choice.value)
        await _send(interaction, [ok_embed(text)], UndoView(clan.tag, m))

    def _member(self, report: Report, clan: Clan, here: Mapping[str, str]) -> Member:
        """Who was picked or typed: one member of the clan. ``here``: who is in it now, but may not have been
        in a season that's over."""
        members, names = {m.tag: m for m in report.facts.members}, {**self.names, **here}
        read = read_players(self.typed.value, names)
        picked = set(self.menu.values) if self.menu else set()
        typed = {tag for tag, _ in read.players}
        if not typed and (tag := tag_or_none(self.typed.value)) in names:  # without its "#"
            typed = {tag}
        elif read.problems:
            raise ResolveError(plain_text(read.problems[0]))
        if not picked | typed:
            raise ResolveError("Pick somebody from the list, or type who you mean.")
        if picked and typed - picked:
            raise ResolveError(
                "You picked somebody from the list and typed somebody else. Excuse them one at a time."
            )
        if len(typed) > 1:
            raise ResolveError("Excuse them one at a time.")
        [tag] = picked | typed
        if tag in members:
            return members[tag]
        who = f"**{md_name(names[tag], tag)}**" if tag in names else f"`{tag}`"
        if report.facts.over:
            raise ResolveError(f"{who} wasn't in {_bold(clan)} when that season ended.")
        raise ResolveError(f"{who} isn't in {_bold(clan)}{' any more' if tag in self.names else ''}.")

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await send_error(interaction, error)


async def _excuse(
    interaction: discord.Interaction, report: Report, clan: Clan, m: Member, choice: str
) -> str:
    """Save it, and say what happens now and how to undo it later."""
    db, server, now, season = interaction.client.db, interaction.guild_id, _now(), report.facts.season
    already = (await repo.skips(db, server, clan.tag, now)).get(m.tag)
    if already and already.what == "join":
        already = None
    who, ours = f"**{name_of(m)}**", _bold(clan)
    text = f"No rule of {ours} counts for {who}"
    # The new one takes the other's place, which may have been for the season before as well.
    what, since, until = "all", already.added_at if already else now, None
    if choice == JOIN:
        what, others = "join", _besides_joining(report, m)
        text = f"The rules to join don't count for {who} as long as they stay in {ours}."
        if others:
            text += f"\nThe report still names them: {others}."
    elif choice == FOR_GOOD:
        text += " any more."
    elif not report.facts.over:
        until = season.end
        text += f" until {ts(until, 'D')}, when the season ends."
    else:
        since, until = season.end - timedelta(seconds=1), season.end
        text += f" in the season {season_label(season)}"
        if already:
            text += " and after it" + (f", until {ts(already.until, 'D')}" if already.until else "")
            if already.added_at < until:
                until = already.until
        text += "."
    await repo.skip(db, server, clan.tag, [m.tag], what, until, interaction.user.id, since)
    new = "a new report" + (" of that season" if report.facts.over else "")
    undo = f"press **Excuse somebody** under {new} and pick **Count the rules for them again**"
    if what == "all" and until is None:  # the setup page lists them, and says who changed something last
        await repo.save_rules(db, server, clan.tag, {}, interaction.user.id, now)
        undo = "take them off the list in `/requirements setup`, **Strikes and exceptions**"
    return f"{text}\n-# To undo it later, {undo}."


def _besides_joining(report: Report, m: Member) -> str:
    """What somebody is named for besides the rules to join. An error when excusing them from those makes no
    sense."""
    who = f"**{name_of(m)}**"
    if any(m.tag == x.tag for x, _ in report.excused):
        raise ResolveError(f"The rules to join don't count for {who} already.")
    findings = _named(report).get(m.tag, Person(m, ())).findings
    others = SEP.join(reason(x) for x in findings if x.rule not in JOINING)
    unread = (p for (rule, _), people in report.unknown.items() if rule in JOINING for p in people)
    if any(x.rule in JOINING for x in findings) or any(p.member.tag == m.tag for p in unread):
        return others
    if others:
        raise ResolveError(
            f"{who} isn't named for the rules to join, but for something else: {others}. Press "
            "**Excuse somebody** again and pick another choice."
        )
    raise ResolveError(f"{who} isn't named for the rules to join, so there's nothing to excuse them from.")


class UndoView(PanelView):
    """Under the answer that says who is excused now."""

    reopen = "report"

    def __init__(self, clan_tag: str, m: Member) -> None:
        super().__init__(timeout=840)
        self.clan_tag, self.member = clan_tag, m

    @discord.ui.button(label="Undo")
    async def undo(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await self.once(interaction, partial(self._undo, interaction))

    async def _undo(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        _, clan = await _rules_of(interaction, self.clan_tag)
        await repo.unskip(interaction.client.db, interaction.guild_id, clan.tag, self.member.tag)
        text = f"Undone: all rules of {_bold(clan)} count for **{name_of(self.member)}** again."
        await interaction.edit_original_response(embed=ok_embed(text), view=None)
        self.stop()
