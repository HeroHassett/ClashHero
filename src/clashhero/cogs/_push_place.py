"""One player's place in a push event (``/pushevent place``): where they are and what that wins, or
every rule they broke, and the button with which a leader shows it to everyone.

Whoever asks reads the same as in the standings, with the days behind it. Only leaders also read who
decided about a player and why, and places that aren't final yet.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from functools import partial

import discord

from clashhero.cogs import _push_views as views
from clashhero.cogs._base import post_here
from clashhero.cogs._push_embeds import (
    _cwl_lines,
    _decided,
    _finish,
    _linked,
    _post,
    _state_lines,
    _when,
    _won,
)
from clashhero.cogs._push_views import Reading
from clashhero.cogs._roster_views import EphemeralView, md_name
from clashhero.cogs._war_embeds import ordinal
from clashhero.repos import push_events as repo
from clashhero.repos.push_rules import (
    ASK,
    BROKEN,
    COUNT,
    KEPT,
    OUT,
    REACHABLE,
    SKIP,
    UNKNOWN,
    Entrant,
    Facts,
    Line,
    PushEvent,
    attendance,
    if_counted,
    last_join,
    resets,
    rule_states,
)
from clashhero.utils.checks import require
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import ICONS, ok_embed

SHARE = "Post for everyone here"
CHECK_AGAIN = (
    "Nothing was posted: this has changed since you opened it. Check it, then press the button below."
)
MARKS = {KEPT: "done", REACHABLE: "time", BROKEN: "not_done", UNKNOWN: "warning"}  # icons

Rule = tuple[str, str]  # how a player stands with it, and what to say about that


# ------------------------------------------------------------------ the rules


def _league(facts: Facts, e: Entrant, *, over: bool) -> Rule:
    if facts.official:
        ranking = "the game's final ranking of Legend League I"
        return (KEPT, f"In {ranking}") if e.rank else (BROKEN, f"Not in {ranking}")
    if e.rank and over:  # the league they're in since then doesn't matter
        return KEPT, "In Legend League I when the season ended"
    if e.rank and e.legend_one is False:  # leagues change on Mondays, the ranking at the next reset
        gone = "No longer in Legend League I, so they drop out of the standings at the next reset"
        return UNKNOWN, gone
    if e.rank:
        return KEPT, "In Legend League I"
    if e.legend_one:
        return UNKNOWN, "In Legend League I, but not in the last ranking"
    if e.legend_one is None:
        return UNKNOWN, "The bot hasn't read their league yet"
    return BROKEN, "Not in Legend League I"


def _days(event: PushEvent, seen: Mapping[datetime, bool | None], state: str) -> Rule:
    """At how many daily resets they were in the clan, and at which where that's the trouble."""
    there = [reset for reset, was in seen.items() if was]
    unseen = [reset for reset, was in seen.items() if was is None]
    over = len(seen) == len(resets(event.season))
    if len(unseen) == len(seen):  # "0" would read as if they hadn't been there
        text = f"**{event.days_required}** daily resets in the clan needed. "
        if over:
            return state, text + "The bot didn't read this clan that season, so it can't count them."
        return state, text + f"The bot can't tell about the **{len(unseen)}** so far."
    text = f"In the clan at {'only ' * (state == BROKEN)}**{len(there)}** daily reset"
    text += f"{'s' * (len(there) != 1)}{'' if over else ' so far'}, **{event.days_required}** needed"
    if state in (KEPT, REACHABLE):
        return state, text
    if state == BROKEN and not over:
        most = len(resets(event.season)) - sum(was is False for was in seen.values())
        text += f": **{most}** is the most they can reach"
    elif unseen and state == BROKEN:
        text += f". The **{len(unseen)}** that the bot doesn't know about wouldn't be enough."
    elif unseen:
        text += f". The bot can't tell about **{len(unseen)}** more."
    if state == BROKEN and there:
        text += f"\n-# There at the reset{'s' * (len(there) != 1)} of {_when(there)}"
    if unseen:
        text += f"\n-# Not known: {_when(unseen)}"
    return state, text


def _rules(event: PushEvent, facts: Facts, e: Entrant, now: datetime) -> list[Rule]:
    """Every rule of the event, whatever the leaders decided."""
    seen = attendance(event, facts, e)
    was_there = list(seen.values())
    enough, last = rule_states(event, was_there)
    rules = [_league(facts, e, over=now >= event.season.end)]
    if event.days_required:
        rules.append(_days(event, seen, enough))
    ended = facts.as_of == event.season.end
    when = "when the season ended" if ended else f"at the {ts(facts.as_of, 'd')} reset"
    text = {
        KEPT: f"In the clan {when}",
        BROKEN: f"Not in the clan {when}",
        UNKNOWN: f"The bot can't tell whether they were in the clan {when}",
    }[last]
    there = [reset for reset, was in seen.items() if was]
    hope = e.decision != SKIP and not _broken(rules) and e.legend_one is not False
    if last == BROKEN and hope and now < event.season.end:
        maybe = was_there.count(None) if enough == UNKNOWN else 0
        text += _way_back(event, e, len(there) + maybe, now)
    if last == BROKEN and there and not (event.days_required and enough == BROKEN):  # not listed yet
        text += f"\n-# Last there at the {ts(there[-1], 'd')} reset"
        if since := [reset for reset, was in seen.items() if was is None and reset > there[-1]]:
            text += f". Not known: {_when(since)}"
    return [*rules, (last, text)]


def _way_back(event: PushEvent, e: Entrant, days: int, now: datetime) -> str:
    """What still helps a player who wasn't there at the last reset, but at up to ``days`` before it."""
    if e.in_clan:
        return ". They're in the clan now: if they stay, they can count from the next one on."
    by = last_join(event.season, max(event.days_required - days, 1))
    if by <= now:  # that night's ranking is missing, so the standings don't know yet
        return ""
    end = by == event.season.end
    at = f"the season ends, {ts(by)}" if end else f"the {ts(by, 'f')} reset and stay"
    return f". They can still count if they're back before {at}."


def _broken(rules: Sequence[Rule]) -> list[Rule]:
    return [rule for rule in rules if rule[0] == BROKEN]


def _judged(event: PushEvent, facts: Facts) -> bool:
    """Whether the season's last reset is in: until a while after it, it's still about the day before."""
    return facts.as_of == event.season.end


# ------------------------------------------------------------------ the answer


def _with_prize(line: Line, verb: str, otherwise: str) -> str:
    return f" and {verb} {_won(line)}" if line.wins else otherwise


def _place(r: Reading, e: Entrant, line: Line | None, status: str, *, places: bool) -> str:
    """Where a player is and what that wins, or that they have no place. ``places``: whether to say
    which places they are."""
    name, final, over = _linked(e), r.facts.official, _judged(r.event, r.facts)
    if line is None:
        return f"{name} has no place{'' if status == OUT else ' yet'}: they have no rank."
    if status == OUT:
        why = "they didn't qualify" if over else "they don't qualify"
        if not over and line.why == "days":
            why = "they can't qualify any more"
        elif not over and line.why == "left":
            why += " right now"
        text = f"{name} has no place: {why}."
        if places:
            other = if_counted(r.event, r.facts, e)
            be, win = ("have finished", "won") if final else ("be", "win")
            text += f"\nOtherwise they'd {be} **{ordinal(other.place)}**"
            text += _with_prize(other, win, ", without a prize") + "."
        return text
    if not places:
        if status == ASK:
            return f"{name} has no place yet. The leaders still have to decide whether they count."
        come = "Their place, and whether it wins a prize, comes with the game's final ranking."
        return f"{name} qualifies{'' if over else ' so far'}. {come}"
    place = f"**{ordinal(line.place)}**"
    if status == ASK:
        prize = _with_prize(line, "win", ", without a prize")
        return f"{name} would be {place}{prize}, if the leaders count them."
    prize = _with_prize(line, "wins" if final else "would win", ", which wins no prize")
    return f"{name} {'finished' if final else 'is'} {place} of {len(r.standings.running)}{prize}."


def _verdict(e: Entrant, status: str, rules: Sequence[Rule], *, over: bool, leader: bool) -> tuple[str, str]:
    """Whether a player qualifies, and by which rules. For someone who's out that's every one they
    broke, not only the first, and what else isn't certain yet."""
    marked = [(state, f"{ICONS[MARKS[state]]} {text}") for state, text in rules]
    if e.decision == SKIP:
        marked = [m for m in marked if m[0] == BROKEN]
    lines = [line for state, line in marked if status != OUT or state != KEPT]
    if e.decision == COUNT:
        if not leader:
            _, league = marked[0]  # whatever the leaders decided, there's no place without a rank
            public = [f"{ICONS['done']} Whatever the rules say", *([] if e.rank else [league])]
            return "Counted by the leaders", "\n".join(public)
        return "Counted by the leaders", "\n".join([f"{ICONS['done']} {_decided(e, 'Counted')}", *lines])
    if e.decision == SKIP:
        by = _decided(e, "Skipped") if leader else "Skipped by the leaders"
        lines.insert(0, f"{ICONS['not_done']} {by}")
    if status == OUT:
        title = "Didn't qualify" if over else "Doesn't qualify"
    elif status == ASK:
        title = "Not certain"
    else:
        title = "Qualified" if over else "Qualifies so far"
    return title, "\n".join(lines)


def place_embed(r: Reading, e: Entrant, now: datetime, *, leader: bool) -> discord.Embed:
    """The answer about one player of the event. ``leader``: with what only leaders may read."""
    event, facts = r.event, r.facts
    embed = _post("Push event", event, r.clan, r.color)
    state = _state_lines(event, facts, now)
    if facts.official and not (event.public or leader):  # the winners' post is where only leaders read
        state = [f"{ICONS['trophy']} **Final**, from the game's official ranking."]
    if facts.as_of is None:
        text = [f"{_linked(e)} is in the event, but there are no standings yet."]
        if e.decision == SKIP:
            text.append(
                f"{ICONS['not_done']} {_decided(e, 'Skipped') if leader else 'Skipped by the leaders'}"
            )
        elif e.decision == COUNT:
            by = _decided(e, "Counted") if leader else "Counted by the leaders, whatever the rules say"
            text.append(f"{ICONS['done']} {by}")
        embed.description = "\n".join([*text, *state])
        return embed
    rules = _rules(event, facts, e, now)
    line = next((x for x in r.standings.lines if x.entrant.tag == e.tag), None)
    if line is not None:
        status = line.status
    else:
        status = OUT if e.decision == SKIP or _broken(rules) else ASK
    # Between the season's end and the final ranking, the standings show no places either.
    places = leader or facts.official or now < event.season.end
    text = [_place(r, e, line, status, places=places)]
    text.append(f"-# {ICONS['trophy']} {_finish(e)}" if line else f"-# {e.tag}")
    if facts.official and line and line.wins:
        text += [f"-# {x}" for x in _cwl_lines(event)]
    embed.description = "\n".join([*text, "", *state])
    title, why = _verdict(e, status, rules, over=_judged(event, facts), leader=leader)
    return embed.add_field(name=title, value=why, inline=False)


# ------------------------------------------------------------------ the button


class PlaceView(EphemeralView):
    """**Post for everyone here**, under a leader's answer: the same as anybody else reads it. If that has
    changed since, nothing is posted and the leader gets the answer as it is now."""

    def __init__(self, event: PushEvent, who: Entrant, public: discord.Embed) -> None:
        super().__init__(timeout=840)
        self.event_id, self.who, self.public = event.id, who, public

    @discord.ui.button(label=SHARE, style=discord.ButtonStyle.secondary)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        await self.once(interaction, partial(self._share, interaction))

    async def _share(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.share.disabled:  # pressed twice
            return
        bot, now = interaction.client, views._now()
        event = await repo.get_event(bot.db, interaction.guild_id, self.event_id)
        if event is None:
            raise ResolveError(views.GONE)
        r = await views.read(bot, event, now)
        e = one_of(r, self.who)
        if place_embed(r, e, now, leader=False) != self.public:
            await send_place(interaction, r, e, now, leader=True, notice=CHECK_AGAIN)
            return
        await post_here(interaction, [self.public], what=f"place in push event {self.event_id}")
        self.share.disabled = True
        with suppress(discord.HTTPException):  # closed meanwhile
            await interaction.edit_original_response(view=self)
        text = (
            "Posted for everyone in this channel, without what only leaders read. It won't change by itself."
        )
        await interaction.followup.send(embed=ok_embed(text), ephemeral=True)


def gone(who: Entrant) -> ResolveError:
    return ResolveError(f"**{md_name(who.name)}** isn't in that push event any more.")


def one_of(r: Reading, who: Entrant) -> Entrant:
    """The player with the facts about them, unless they were taken out of the event meanwhile."""
    found = next((e for e in r.facts.entrants if e.tag == who.tag), None)
    if found is None:
        raise gone(who)
    return found


async def send_place(
    interaction: discord.Interaction,
    r: Reading,
    e: Entrant,
    now: datetime,
    *,
    leader: bool,
    notice: str | None = None,
) -> None:
    """Answer whoever asked, privately. ``e``: with the facts (``one_of``)."""
    embed = place_embed(r, e, now, leader=leader)
    if not leader:
        await interaction.followup.send(embed=embed, ephemeral=True)
        return
    view = PlaceView(r.event, e, place_embed(r, e, now, leader=False))
    if notice:
        embed.description = f"{ICONS['warning']} {notice}\n\n{embed.description}"
    sent = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
    await view.remember(interaction, sent)
