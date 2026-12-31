"""``/requirements setup``: the page a clan's rules are set on, and its forms.

Several leaders can have it open, and for a while. So whatever is pressed works on the rules as they are
then, a form saves only what was changed in it, and every answer draws the page anew."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial, wraps
from itertools import islice
from typing import Any

import discord

from clashhero.cogs import _requirement_report as report_page
from clashhero.cogs._accounts_ui import MAX_OPTIONS, shown_now
from clashhero.cogs._base import (
    ChannelMenu,
    check_can_post,
    closed_among,
    closed_lines,
    picked_channel,
    readable,
    rights_in,
    section_embeds,
    send_error,
)
from clashhero.cogs._base_views import PanelView
from clashhero.cogs._log_embeds import CONTINUED, clan_author
from clashhero.cogs._push_views import clan_members
from clashhero.cogs._requirement_embeds import ABOUT, Clan, clan_of
from clashhero.cogs._requirement_posts import REPORT_UNTIL, SETTLED, reports_a_season
from clashhero.cogs._requirement_text import NAMES, RATE_ON, change_text, first_up, rules_by_group
from clashhero.cogs._roster_views import clip_lines, md_name, names_text
from clashhero.cogs._war_embeds import bold_count, plural
from clashhero.db import Database
from clashhero.repos import requirement_report
from clashhero.repos import requirements as repo
from clashhero.repos.push_events import cwl_months, cwl_over
from clashhero.repos.push_text import PlayersRead, players_text, read_players
from clashhero.repos.requirement_facts import Member, season_games
from clashhero.repos.requirement_report import Report
from clashhero.repos.requirement_rules import (
    ATTACKS_ON,
    GROUPS,
    JOINING,
    RULES,
    Kind,
    Rules,
    read_number,
    seasonal,
)
from clashhero.repos.requirements import POSTS, Setup, Skip
from clashhero.repos.war import player_names
from clashhero.services.emojis import EMOJIS
from clashhero.utils import ranked
from clashhero.utils.checks import require
from clashhero.utils.fmt import and_list, clip, plain_text, shown_name, ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import day_range, game_season, previous_game_season
from clashhero.utils.style import GOLD, ICONS, SEP, fail_embed, ok_embed

PAGE_TIMEOUT = 840  # seconds: after 15 minutes without a press a private message can't be changed any more
FORM_TIMEOUT = 3600
SWITCHES = {"joins": "New members", "limits": "Reached limits", "report": "Season report"}
POSTED = {  # what a switch is about
    "joins": "new members below the rules to join",
    "limits": "members who reach a limit",
    "report": "a report after each season",
}
NEEDS = {  # a detail -> the rule it belongs to
    "raid_attacks": ("raids", "a rule on Raid Weekends"),
    "war_rate_on": ("war_rate", "a three-star rate"),
}
NO_RULE = "none"  # in the menu of leagues
MORE = "more"  # in the menu of clans
LEFT_OUT = "left_out"  # the one field of the forms that isn't a rule
LEAVE_OUT = (
    "Accounts to leave out",
    "One per line: the tag, or a member's name as in the game. No rule is checked for them.",
)
MOST_LEFT_OUT = 90  # as many always fit into its 4,000 characters
SEEN_ENOUGH = timedelta(days=14)  # of a season, to say who would have been listed in it

Values = dict[str, Any]  # by field: a rule, or LEFT_OUT
Drafts = dict[str, tuple[Values, Values]]  # forms that were refused: see RulesForm


def _now() -> datetime:
    return datetime.now(UTC)


def _count(rules: Rules) -> int:
    """How many rules there are; a detail isn't one by itself."""
    return sum(RULES[rule].kind is not Kind.DETAIL for rule in rules)


# ------------------------------------------------------------------ the fields of the forms

# What a field holds is kept as Discord sends it back: a text, the option that's picked or those ticked.


def league_options(picked: str) -> list[discord.SelectOption]:
    """There's no room in a menu for all leagues: below the 15 highest, only the lowest of each three. One
    that was picked when the menu offered others stays."""
    leagues = ranked.LEAGUE_TIERS[1:]
    lowest = {ranked.split_tier(name)[0]: name for name in reversed(leagues[:-15])}.values()
    names = {*leagues[-15:], *lowest, picked} - {NO_RULE}
    return [discord.SelectOption(label="No rule", value=NO_RULE, default=picked == NO_RULE)] + [
        discord.SelectOption(
            label=name,
            value=name,
            emoji=EMOJIS.league(name) or None,
            description="The lowest of its three" if name in lowest else None,
            default=name == picked,
        )
        for name in sorted(names, key=ranked.tier_number, reverse=True)
    ]


def _holds(field: str, value: Any) -> Any:
    """What a field holds for the value that's saved, None without the rule."""
    if field == "league":
        return value or NO_RULE
    if field == "keep":
        return list(value or ())
    if field == "war_rate_on":
        return value or ATTACKS_ON[0]
    if field == LEFT_OUT:
        return players_text(value)
    return "" if value is None else str(value)


def _part(field: str, holds: Any) -> discord.ui.Item:
    """The part of a form for a field, filled in with what it holds."""
    if field == "league":
        return discord.ui.Select(options=league_options(holds))
    if field == "keep":
        ticks = [
            discord.CheckboxGroupOption(label=first_up(NAMES[rule]), value=rule, default=rule in holds)
            for rule in JOINING
        ]
        return discord.ui.CheckboxGroup(options=ticks, required=False, min_values=0, max_values=len(ticks))
    if field == "war_rate_on":
        choices = [
            discord.RadioGroupOption(label=first_up(RATE_ON[on]), value=on, default=on == holds)
            for on in ATTACKS_ON
        ]
        return discord.ui.RadioGroup(options=choices)
    look, longest, empty = discord.TextStyle.short, 10, "No rule"
    if field == LEFT_OUT:
        look, longest, empty = discord.TextStyle.paragraph, 4000, "Nobody"
    elif field == "raid_attacks":
        empty = "1"
    return discord.ui.TextInput(
        style=look, required=False, max_length=longest, placeholder=empty, default=holds or None
    )


def _left_in(part: Any) -> Any:
    """What a part of a form that was sent holds."""
    if isinstance(part, discord.ui.CheckboxGroup):
        return list(part.values)
    if isinstance(part, discord.ui.Select):
        return next(iter(part.values), NO_RULE)
    return part.value


def _to_save(rule: str, holds: Any) -> Any:
    """The rule that a field holds; None: no such rule. ValueError says what's wrong."""
    if rule == "league":
        return None if holds == NO_RULE else holds
    if rule == "keep":
        return [r for r in JOINING if r in holds] or None
    if rule == "war_rate_on":
        return holds if holds in ATTACKS_ON[1:] else None
    try:
        number = read_number(rule, holds)
    except ValueError as e:
        problem, zero = f"{first_up(NAMES[rule])}: type a number {e}.", holds.strip() == "0"
        if zero and RULES[rule].kind is Kind.LIMIT:
            problem += " Type 1 if not even one is allowed."
        elif zero and RULES[rule].kind is not Kind.DETAIL:
            problem += " Leave it empty for no rule."
        raise ValueError(problem) from None
    return None if rule == "raid_attacks" and number == 1 else number  # one is enough without it, too


class RulesForm(discord.ui.Modal):
    """The rules of a group. ``before``: what was saved when it was opened, and only what differs from that
    is saved. ``holds``: what the fields are filled in with; after a mistake, that's what was typed."""

    def __init__(self, page: SetupPage, group: str, before: Values, holds: Values) -> None:
        name = shown_name(page.clan.name, page.clan.tag)
        super().__init__(title=clip(f"{GROUPS[group].name}{SEP}{name}", 45), timeout=FORM_TIMEOUT)
        self.page, self.group, self.before, self.holds = page, group, before, holds
        self.parts = {field: _part(field, held) for field, held in holds.items()}
        season = game_season(_now())
        for field, part in self.parts.items():
            ask, hint = LEAVE_OUT if field == LEFT_OUT else (RULES[field].ask, RULES[field].hint)
            hint = hint.format(season=day_range(season.start, season.end))
            self.add_item(discord.ui.Label(text=ask, description=hint, component=part))

    def typed(self, data: Mapping[str, Any]) -> Values:
        """What the fields hold now. One that Discord didn't send back still holds what it did; one that
        came back empty was emptied."""
        sent = {part["component"]["custom_id"] for part in data["components"] if "component" in part}
        return {
            field: _left_in(part) if part.custom_id in sent else self.holds[field]
            for field, part in self.parts.items()
        }

    async def on_submit(self, interaction: discord.Interaction) -> None:
        typed = self.typed(interaction.data)
        save = partial(self.page.save, interaction, self.group, self.before, typed)
        await self.page.once(interaction, save)  # what's pressed on the page meanwhile changes nothing

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await send_error(interaction, error)


# ------------------------------------------------------------------ what the page says


@dataclass(frozen=True)
class Other:
    """Another clan of the server that has rules."""

    tag: str
    name: str
    rules: Rules


@dataclass(frozen=True)
class Shown:
    """All that the page says about a clan, as it is at a moment."""

    at: datetime
    clan: Clan
    setup: Setup
    left_out: Mapping[str, str]  # the accounts that no rule is for, for good: tag -> name, "" if not known
    others: Sequence[Other]
    report: Report | None  # about the running season; None without rules
    old: Sequence[str]  # what to say above its numbers when they're from before an outage
    channel: Any  # the leaders' channel or thread; None: there's none, or the bot can't see it
    closed: Sequence[str]  # why nothing arrives there
    public: bool  # everyone can read it


async def _linked(interaction: discord.Interaction, clan_tag: str) -> bool:
    """Whether the clan is (still) one of the server's."""
    return clan_tag in await interaction.client.db.get_guild_clans(interaction.guild_id)


async def _left_out(db: Database, skips: Mapping[str, Skip]) -> dict[str, str]:
    """Who is left out of all rules for good: tag -> name."""
    tags = [tag for tag, skip in skips.items() if skip.what == "all" and skip.until is None]
    names = await player_names(db, tags)
    return {tag: names.get(tag) or "" for tag in tags}


async def _others(db: Database, guild_id: int, clan_tag: str) -> list[Other]:
    """In the order in which the server's clans are shown."""
    setups = await repo.of_server(db, guild_id)
    return [
        Other(tag, shown_name(row["name"], tag), setups[tag].rules)
        for row in await db.get_guild_clan_rows(guild_id)
        if (tag := row["clan_tag"]) != clan_tag and tag in setups and _count(setups[tag].rules)
    ]


def _there(report: Report, m: Member) -> bool:
    """Whether somebody is in the clan now. A report has whoever left it for one more day."""
    return m.clan_tag == report.facts.clan_tag


async def _look_up(interaction: discord.Interaction, clan_tag: str) -> Shown:
    bot, guild_id, at = interaction.client, interaction.guild_id, _now()
    setup = await repo.get(bot.db, guild_id, clan_tag)
    skips = await repo.skips(bot.db, guild_id, clan_tag, at)
    report = None
    if _count(setup.rules):
        report = await requirement_report.read(bot.db, bot.coc, setup, game_season(at), at)
    channels = [] if setup.channel_id is None else [setup.channel_id]
    rights, everyone = await asyncio.gather(
        rights_in(bot, channels), readable(bot, channels, interaction.guild.default_role)
    )
    there = rights.get(setup.channel_id)
    return Shown(
        at=at,
        clan=await clan_of(bot.db, clan_tag),
        setup=setup,
        left_out=await _left_out(bot.db, skips),
        others=await _others(bot.db, guild_id, clan_tag),
        report=report,
        old=report_page.old_data(bot),
        channel=there[0] if there else None,
        closed=closed_lines(closed_among(rights)),
        public=everyone.get(setup.channel_id, False),
    )


def _who(players: Mapping[str, str | None]) -> str:
    """Tag -> name, as a list: the tag stands for a player without a known name."""
    shown = [f"**{md_name(name)}**" if name else f"`{tag}`" for tag, name in players.items()]
    return names_text(shown, 600, bold=False)


def _right_now(report: Report) -> str:
    """How many the report names, as things are."""
    if not report.facts.members:
        return "ClashHero hasn't read this clan's members yet."
    banned = [p for p in report.limits if any(x.rule == "ban" for x in p.findings)]
    over = [p for p in report.limits if any(x.rule != "ban" for x in p.findings)]
    lists = [
        (report.new, "new member", "below the rules to join"),
        (report.below, "member", "below the rules for every member"),
        (over, "member", "reached a limit"),
        (banned, "banned member", "in the clan"),
        *((few, "member", f"with too few {NAMES[rule]}") for rule, few in report.minimums.items()),
        (report.cwl, "member", "not ready for CWL yet"),
    ]
    counted = [(sum(_there(report, p.member) for p in people), who, what) for people, who, what in lists]
    parts = [f"{bold_count(n, who)} {what}" for n, who, what in counted if n]
    return f"Right now: {', '.join(parts)}." if parts else "Right now nobody stands out."


def _older_line(report: Report) -> str:
    n = len(report.older)
    who = "member who was here before doesn't" if n == 1 else "members who were here before don't"
    either = " either" if any(_there(report, p.member) for p in report.new) else ""
    return f"**{n}** {who} meet the rules to join{either}. The report lists them apart."


def _leagues_to_come(report: Report) -> list[str]:
    """Right after a rule about leagues was set, more members may turn out to be below it."""
    n = sum(_there(report, p.member) for p in report.unknown.get(("league", "weeks"), ()))
    whose = f"The past leagues of {bold_count(n, 'member')} aren't known yet."
    return [f"{whose} Open this page again in a few minutes."] if n else []


def _next_report(setup: Setup, now: datetime) -> str:
    """When the next one comes: not before everything is over that the clan's rules are about."""
    season, last, whose = game_season(now), previous_game_season(now), "This"
    if setup.reported_season != last.id and now < last.end + REPORT_UNTIL:
        season, whose = last, "Last"
    ends, waits = season.end, []
    if any(rule in setup.rules for rule in ABOUT["wars"]):
        waits.append("last wars")
    months, games = cwl_months(season)[:-1], season_games(season)
    if months and any(rule in setup.rules for rule in ABOUT["cwl"]) and cwl_over(months[-1]) > season.end:
        waits.append("CWL")
        ends = cwl_over(months[-1])
    if games and "games" in setup.rules and games.end > season.end:
        waits.append("Clan Games")
        ends = games.end
    if ends < now:
        return f"{whose} season's report is still to come."
    after = f", after its {and_list(waits)}" if waits else ""
    return f"{whose} season's report comes about {ts(ends, 'D')}{after}."


def _posting(shown: Shown) -> list[str]:
    """What the bot posts by itself, and what's in its way."""
    setup, where = shown.setup, f"<#{shown.setup.channel_id}>"
    if setup.channel_id is None:
        return ["Pick a leaders' channel below, or nothing is posted by itself."]
    if not setup.posts:
        return [f"Nothing is posted in {where}: all three switches are off."]
    lines = [f"ClashHero posts in {where}: {and_list([POSTED[p] for p in POSTS if p in setup.posts])}."]
    if shown.closed:
        return [*lines, *shown.closed]
    if _count(setup.rules) and shown.at - setup.updated_at < SETTLED:
        minutes = SETTLED // timedelta(minutes=1)
        until = f"until {minutes} minutes after the last change"
        lines.append(f"-# Nothing is posted {until}, so you can finish first.")
    if shown.public:
        hidden = "strikes, bans and longer-standing members below the rules to join"
        lines.append(f"{ICONS['warning']} Everyone can read {where}, so {hidden} are left out there.")
    if "report" in setup.posts and reports_a_season(setup.rules):
        lines.append(_next_report(setup, shown.at))
    elif "report" in setup.posts and _count(setup.rules):
        lines.append("There's no season report yet: no rule is about a whole season, like wars or donations.")
    return lines


def page_embed(shown: Shown) -> discord.Embed:
    setup, report = shown.setup, shown.report
    if report is None:
        top = ["This clan has no rules yet. Press a group below to set some: every one of them is optional."]
    else:
        top = [*shown.old, _right_now(report)]
        if report.older:
            top.append(_older_line(report))
        top += _leagues_to_come(report)
    groups = dict(rules_by_group(setup.rules))
    if shown.left_out:
        who = f"Left out of all rules: {_who(shown.left_out)}"
        groups["strikes"] = [*groups.get("strikes", ()), who]
    sections = [(f"{ICONS[GROUPS[key].icon]} {GROUPS[key].name}", lines) for key, lines in groups.items()]
    if setup.updated_by:
        sections.append((CONTINUED, [f"-# Last changed by <@{setup.updated_by}> {ts(setup.updated_at)}"]))
    [e] = section_embeds(
        "Requirements",
        sections,
        color=GOLD,
        description="\n".join([*top, *_posting(shown)]),
        empty="",
        continued=CONTINUED,
    )
    clan = shown.clan
    return clan_author(e, shown_name(clan.name, clan.tag), clan.tag, clan.badge_url)


# ------------------------------------------------------------------ its buttons and menus


class _Button(discord.ui.Button):
    """Does ``work`` with the page it's on."""

    def __init__(self, label: str, work: Callable[..., Awaitable[None]], **look: Any) -> None:
        super().__init__(label=label, **look)
        self.work = work

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.once(interaction, partial(self.work, self.view, interaction))


class _LeadersChannel(ChannelMenu):
    def __init__(self, channel: Any) -> None:
        super().__init__("Leaders' channel or thread", row=3)
        self.min_values = 0  # emptied: there's none any more
        self.show(channel)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.once(interaction, partial(self.view.pick_channel, interaction, self.values))


class _SourceMenu(discord.ui.Select):
    """Whose rules to copy. When the clans don't all fit, the last option turns the page."""

    def __init__(self, others: Sequence[Other], start: int) -> None:
        super().__init__(placeholder="Pick a clan")
        self.next = start + MAX_OPTIONS - 1
        shown = others if len(others) <= MAX_OPTIONS else others[start : self.next]
        for clan in shown:
            rules = plural(_count(clan.rules), "rule")
            self.add_option(label=clip(clan.name, 100), value=clan.tag, description=f"{rules}{SEP}{clan.tag}")
        if len(shown) < len(others):
            now = shown_now(start, len(shown), len(others))
            self.add_option(label="More clans", value=MORE, description=now)

    async def callback(self, interaction: discord.Interaction) -> None:
        [picked] = self.values
        if picked == MORE:
            work = partial(self.view.pick_source, interaction, self.next)
        else:
            work = partial(self.view.copy, interaction, picked)
        await self.view.once(interaction, work)


def _controls(shown: Shown) -> list[discord.ui.Item]:
    look, there = discord.ButtonStyle, _count(shown.setup.rules) > 0
    items: list[discord.ui.Item] = [
        _Button(
            group.name,
            partial(SetupPage.open_form, group=key),
            style=look.primary,
            emoji=discord.PartialEmoji.from_str(ICONS[group.icon]),
            row=n // 5,
        )
        for n, (key, group) in enumerate(GROUPS.items())
    ]
    items += [
        _Button("Open report", SetupPage.open_report, row=1, disabled=not there),
        _Button("Copy from another clan", SetupPage.pick_source, row=1, disabled=not shown.others),
        _Button("Delete all rules", SetupPage.delete, style=look.danger, row=1, disabled=not there),
    ]
    for post in POSTS:
        on = post in shown.setup.posts
        text, style = f"{SWITCHES[post]}: {'on' if on else 'off'}", look.success if on else look.secondary
        items.append(_Button(text, partial(SetupPage.switch, post=post, on=not on), style=style, row=2))
    menu = _LeadersChannel(shown.channel)
    if shown.setup.channel_id is not None and not menu.default_values:
        # The menu can't show a thread, or a channel that's gone, as picked: there's nothing in it to empty.
        items.append(_Button("Forget the channel", partial(SetupPage.pick_channel, picked=()), row=2))
    return [*items, menu]


# ------------------------------------------------------------------ the page


@dataclass(frozen=True)
class Below:
    """What stands below the page: what came of a press, or a question, whose controls take the place of
    the page's until it's answered."""

    embed: discord.Embed
    controls: Sequence[discord.ui.Item] = ()


def _question(text: str, *controls: discord.ui.Item) -> Below:
    cancel = _Button("Cancel", SetupPage.back)
    return Below(discord.Embed(description=text, color=GOLD), (*controls, cancel))


async def _show(
    interaction: discord.Interaction, clan_tag: str, drafts: Drafts, below: Below | None = None
) -> None:
    """Put the page, as things are now, in the message that answers ``interaction``."""
    if not await _linked(interaction, clan_tag):
        clan = await clan_of(interaction.client.db, clan_tag)
        gone = f"**{md_name(clan.name, clan_tag)}** isn't linked to this server any more."
        e = fail_embed(f"{gone} Link it again with `/setup clan`.")
        await interaction.edit_original_response(embeds=[e], view=None)
        return
    shown = await _look_up(interaction, clan_tag)
    page = SetupPage(interaction, shown.clan, drafts, (below and below.controls) or _controls(shown))
    embeds = [page_embed(shown), *([below.embed] if below else [])]
    await interaction.edit_original_response(embeds=embeds, view=page)
    page.origin = interaction


def _redraws(work: Callable[..., Awaitable[Below | None]]) -> Callable[..., Awaitable[None]]:
    """For a press that changes or asks something: ``work`` is done with the rules as they are now, and the
    page is drawn anew, with what ``work`` returns below it."""

    @wraps(work)
    async def press(page: SetupPage, interaction: discord.Interaction, *args: Any, **kwargs: Any) -> None:
        await require(interaction)
        await interaction.response.defer()  # the rest can take longer than the 3 seconds for an answer
        below = None
        if await _linked(interaction, page.clan.tag):
            try:
                below = await work(page, interaction, *args, **kwargs)
            except ResolveError as e:
                below = Below(fail_embed(str(e)))
        await _show(interaction, page.clan.tag, page.drafts, below)
        page.stop()

    return press


class SetupPage(PanelView):
    """The page as it was drawn once. Every press puts a new one in its place: a form can come back after
    this one has timed out, and nothing listens to it then."""

    reopen = "requirements"

    def __init__(
        self,
        interaction: discord.Interaction,
        clan: Clan,
        drafts: Drafts,
        controls: Iterable[discord.ui.Item],
    ) -> None:
        super().__init__(timeout=PAGE_TIMEOUT)
        self.bot, self.db, self.guild_id = interaction.client, interaction.client.db, interaction.guild_id
        self.clan, self.drafts = clan, drafts
        self.clan_name = f"**{md_name(clan.name, clan.tag)}**"
        self.where = self.db, self.guild_id, clan.tag  # of the rules
        for item in controls:
            self.add_item(item)

    async def setup(self) -> Setup:
        """The clan's rules as they are now."""
        return await repo.get(*self.where)

    @_redraws
    async def back(self, interaction: discord.Interaction) -> None:
        """Out of a question."""

    async def open_report(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        await report_page.open_report(interaction, self.clan.tag)

    # -------------------------------------------------------------- forms

    async def open_form(self, interaction: discord.Interaction, group: str) -> None:
        await require(interaction)
        if not await _linked(interaction, self.clan.tag):
            await self.back(interaction)  # which says so
            return
        if group in self.drafts:
            before, holds = self.drafts[group]
        else:
            rules = (await self.setup()).rules
            before = {rule: rules.get(rule) for rule in GROUPS[group].rules}
            if group == "strikes":
                left_out = await _left_out(self.db, await repo.skips(*self.where, _now()))
                before[LEFT_OUT] = dict(islice(left_out.items(), MOST_LEFT_OUT))
            holds = {field: _holds(field, value) for field, value in before.items()}
        await interaction.response.send_modal(RulesForm(self, group, before, holds))

    @_redraws
    async def save(
        self, interaction: discord.Interaction, group: str, before: Values, typed: Values
    ) -> Below:
        """What was changed in a form. Another leader may have changed the same rules since it was opened:
        that stays, unless this form sets them as well."""
        name, now, by = f"**{GROUPS[group].name}**", _now(), interaction.user.id
        values, problems = await self._read(typed)
        if problems:
            self.drafts[group] = before, typed
            again = f"Press {name} again: what you typed is still there."
            text = "\n".join([f"{name} wasn't saved.", clip_lines(problems, 1500), again])
            return Below(fail_embed(text))
        self.drafts.pop(group, None)

        listed, saved = values.pop(LEFT_OUT, None), (await self.setup()).rules
        changes = {rule: v for rule, v in values.items() if v not in (before[rule], saved.get(rule))}
        lines = await self._leave_out(before[LEFT_OUT], listed, by, now) if listed else []
        if changes or lines:  # also for the accounts alone: it says who changed something last
            await repo.save_rules(*self.where, changes, by, now)
        if changes:
            text = and_list([change_text(rule, saved.get(rule), v) for rule, v in changes.items()])
            lines.insert(0, f"Saved {name}: {text}.")
        else:
            lines.insert(0, f"Saved {name}." if lines else f"There was nothing to save in {name}.")
        rules = {rule: v for rule, v in {**saved, **changes}.items() if v is not None}
        lines += await self._last_season(changes, rules, now)
        others = [rule for rule in values if rule not in changes and saved.get(rule) != before[rule]]
        theirs = [change_text(rule, before[rule], saved.get(rule)) for rule in others]
        if listed and (off := await self._taken_off(before[LEFT_OUT], listed, now)):
            theirs.append(f"{_who(off)} no longer left out")
        notes = _without_effect(group, rules)
        if theirs:
            notes.insert(0, f"{name} was changed since you opened it: {and_list(theirs)}. That stays.")
        return Below(ok_embed("\n".join([*lines, *(f"{ICONS['warning']} {note}" for note in notes)])))

    async def _read(self, typed: Values) -> tuple[Values, list[str]]:
        """The rules and accounts that a form holds, and what's wrong with it."""
        values, problems = {}, []
        for field, holds in typed.items():
            if field == LEFT_OUT:
                values[field] = read_players(holds, await clan_members(self.db, self.clan.tag))
                problems += [f"{LEAVE_OUT[0]}: {plain_text(p)}" for p in values[field].problems]
                continue
            try:
                values[field] = _to_save(field, holds)
            except ValueError as e:
                problems.append(str(e))
        return values, problems

    async def _leave_out(self, before: Values, listed: PlayersRead, by: int, now: datetime) -> list[str]:
        """Save whom a form added to the accounts to leave out and whom it took off them, and say so."""
        tags = [tag for tag, _ in listed.players]
        added, removed = [t for t in tags if t not in before], [t for t in before if t not in tags]
        if not added and not removed:
            return []
        await repo.leave_out(*self.where, added, removed, by, now)
        names = dict(listed.players) | await player_names(self.db, added)
        lines = []
        if added:
            lines.append(f"Left out of all rules from now on: {_who({tag: names[tag] for tag in added})}.")
        if removed:
            lines.append(f"No longer left out: {_who({tag: before[tag] for tag in removed})}.")
        if unknown := {tag: None for tag in added if not names[tag]}:
            right = "it's right" if len(unknown) == 1 else "they're right"
            seen = f"ClashHero hasn't seen {_who(unknown)} before. Check that {right}."
            lines.append(f"{ICONS['warning']} {seen}")
        return lines

    async def _taken_off(self, before: Values, listed: PlayersRead, now: datetime) -> Values:
        """Whom a form still lists, although another leader took them off since it was opened."""
        skips, tags = await repo.skips(*self.where, now), dict(listed.players)
        out = {tag for tag, skip in skips.items() if skip.what == "all"}  # or only for this season
        return {tag: name for tag, name in before.items() if tag in tags and tag not in out}

    async def _last_season(self, changes: Values, rules: Rules, now: datetime) -> list[str]:
        """What the limits and minimums that a form set or changed would have meant for the season before, if
        they had meant anything."""
        about = {NEEDS[rule][0] if rule in NEEDS else rule for rule in changes}
        asked = [rule for rule in seasonal(RULES) if rule in about and rule in rules]
        if not asked:
            return []
        only = {rule: v for rule, v in rules.items() if rule in asked or rule in NEEDS}
        season, setup = previous_game_season(now), Setup(self.guild_id, self.clan.tag, only)
        report = await requirement_report.read(self.db, self.bot.coc, setup, season, now)
        if report.facts.followed > season.end - SEEN_ENOUGH:
            return []
        named = Counter(
            x.rule
            for people in (report.limits, *report.minimums.values())
            for p in people
            for x in p.findings
        )
        if not (listed := [(named[rule], _blamed_for(rule)) for rule in asked if named[rule]]):
            return []
        (n, why), *more = listed
        first = f"**{n}** of {report.judged} members would have been listed for {why}"
        return [f"Last season {and_list([first, *(f'**{n}** for {why}' for n, why in more)])}."]

    # -------------------------------------------------------------- what's posted, and where

    @_redraws
    async def switch(self, interaction: discord.Interaction, post: str, on: bool) -> Below:
        async with self.db.batch():  # two leaders at a time: neither one's switch is lost
            posts = set((await self.setup()).posts)
            posts = posts | {post} if on else posts - {post}
            await repo.set_posts(*self.where, posts, interaction.user.id, _now())
        return Below(ok_embed(f"**{SWITCHES[post]}** is now {'on' if on else 'off'}."))

    @_redraws
    async def pick_channel(self, interaction: discord.Interaction, picked: Sequence[Any]) -> Below:
        channel = await picked_channel(self.bot, picked[0]) if picked else None
        if channel is not None:
            check_can_post(interaction, channel, check_user=False)
        await repo.set_channel(*self.where, channel and channel.id, interaction.user.id, _now())
        if channel is None:
            return Below(ok_embed("There's no leaders' channel any more, so nothing is posted by itself."))
        return Below(ok_embed(f"The leaders' channel is now {channel.mention}."))

    # -------------------------------------------------------------- questions

    @_redraws
    async def pick_source(self, interaction: discord.Interaction, start: int = 0) -> Below:
        others = await _others(*self.where)
        if not others:
            raise ResolveError("No other clan here has rules any more.")
        menu = _SourceMenu(others, start if start < len(others) else 0)  # after the last page, the first
        return _question(f"Whose rules should {self.clan_name} get?", menu)

    @_redraws
    async def copy(self, interaction: discord.Interaction, source: str, asked: Any = None) -> Below:
        """``asked``: the rules that the question was about. It comes again if somebody changed them since."""
        others = {clan.tag: clan for clan in await _others(*self.where)}
        if source not in others:
            raise ResolveError("That clan was unlinked, or has no rules any more.")
        theirs, ours = others[source], await self.setup()
        name, n = f"**{md_name(theirs.name)}**", _count(theirs.rules)
        if _count(ours.rules) and asked != (ours.rules, theirs.rules):
            again = "Somebody has changed the rules just now. " if asked else ""
            of = f"the {bold_count(_count(ours.rules), 'rule')} of {self.clan_name}"
            sure = partial(SetupPage.copy, source=source, asked=(ours.rules, theirs.rules))
            return _question(
                f"{again}Replace {of} with the **{n}** of {name}?",
                _Button("Copy", sure, style=discord.ButtonStyle.primary),
            )
        await repo.copy(self.db, self.guild_id, source, self.clan.tag, interaction.user.id, _now())
        self.drafts.clear()
        channel = (await self.setup()).channel_id
        came = f", and its leaders' channel <#{channel}>" if channel != ours.channel_id else ""
        return Below(ok_embed(f"Copied the {bold_count(n, 'rule')} of {name}{came}."))

    @_redraws
    async def delete(self, interaction: discord.Interaction, asked: Any = None) -> Below:
        """``asked``: as for ``copy``."""
        setup = await self.setup()
        n = _count(setup.rules)
        if not n:
            raise ResolveError(f"{self.clan_name} has no rules any more.")
        if asked != setup.rules:
            again = "Somebody has changed the rules just now. " if asked else ""
            what, them = ("the only rule", "it") if n == 1 else (f"all **{n}** rules", "them")
            text = (
                f"{again}Delete {what} of {self.clan_name}, and who is excused from {them}? "
                "This can't be undone."
            )
            if setup.channel_id is not None:
                text += f" ClashHero also forgets that <#{setup.channel_id}> is the leaders' channel."
            sure = partial(SetupPage.delete, asked=setup.rules)
            return _question(text, _Button("Delete", sure, style=discord.ButtonStyle.danger))
        await repo.delete(*self.where)
        self.drafts.clear()
        return Below(ok_embed(f"Deleted all rules of {self.clan_name}."))


def _without_effect(group: str, rules: Rules) -> list[str]:
    """What a form sets beside rules that there aren't."""
    notes = [
        f"**{first_up(NAMES[detail])}** has no effect without {what}."
        for detail, (rule, what) in NEEDS.items()
        if detail in GROUPS[group].rules and detail in rules and rule not in rules
    ]
    ticked = [NAMES[rule] for rule in rules.get("keep", ()) if rule not in rules]
    if group == "accounts" and ticked:
        notes.append(f"Ticked for every member, but there's no such rule: {and_list(ticked)}.")
    return notes


def _blamed_for(rule: str) -> str:
    if rule == "war_rate":
        return "their three-star rate"
    return NAMES[rule] if RULES[rule].kind is Kind.LIMIT else f"too few {NAMES[rule]}"


async def open_page(interaction: discord.Interaction, clan_tag: str) -> None:
    """A clan's page as a new private message."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    await _show(interaction, clan_tag, {})
