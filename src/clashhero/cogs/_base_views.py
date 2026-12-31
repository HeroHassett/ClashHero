"""War base panels and buttons: the leaders' base library panel (``/bases panel``: add, browse,
edit, delete and post bases), the CWL round panel leaders work from (change a base, re-pick,
send, settings), a clan's CWL base settings, and the player's **Base set ✅** button on the base
they were sent.

``cogs.bases`` and ``cogs._cwl_base_rounds`` import this module, so it imports them only inside
functions."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Self

import discord
from discord.utils import escape_markdown

from clashhero.cogs._accounts_ui import MAX_OPTIONS, shown_now, th_emoji
from clashhero.cogs._base import (
    ChannelMenu,
    check_can_post,
    closed_among,
    closed_lines,
    picked_channel,
    rights_in,
    send_error,
)
from clashhero.cogs._log_embeds import star_icon
from clashhero.cogs._roster_views import ChannelPicker, EphemeralView, PostButton
from clashhero.cogs._war_embeds import bold_count, cwl_season_label, plural
from clashhero.cogs._war_views import answer_click, season_from_id, season_id
from clashhero.constants import NEWEST_TOWN_HALL
from clashhero.repos import bases as base_repo
from clashhero.repos import cwl_bases as cwl_repo
from clashhero.repos.cwl_bases import CwlBaseSettings
from clashhero.services.emojis import EMOJIS
from clashhero.services.units import static_top_town_hall
from clashhero.utils.checks import require
from clashhero.utils.fmt import (
    MISSING,
    and_list,
    cell_text,
    clip,
    display_width,
    guild_color,
    plain_name,
    shown_name,
    ts,
)
from clashhero.utils.resolve import NO_CLANS, ResolveError
from clashhero.utils.seasons import cwl_season_id
from clashhero.utils.style import FAILURE, ICONS, SEP, chip, chip_width, fail_embed, ok_embed

BASE_WIDTH = 12  # columns of a base name in a round panel row: on a phone the player still fits beside it
LIST_NAME_WIDTH = 40  # and at most in a list, where names aren't in a column
NAME_WIDTH = 20  # columns of a player name (game names are at most 15 characters)
PLAYERS_NAMED = 3  # in one line about players without a base, at most: more are only counted
AUTO_SEND_BEFORE_LOCK = timedelta(hours=1)  # a round drafted late still sends by itself this early

# ``delivered_via`` of a base that only a list in the channel names: nobody can message the player.
LISTED = "list"
# A round panel row's state: (icon, an ICONS key or emoji; what it means).
ROW_STATES = {
    "draft": ("📝", "to send"),
    "none": ("warning", "no base"),
    "sent": ("📨", "sent"),
    "listed": ("🔗", "not linked to Discord"),
    "set": ("done", "set"),
    "kept": ("📌", "kept"),
    "paused": ("⏸️", "swap paused"),  # no fresh base was left for their swap: Re-pick retries it
    "unknown": ("❔", "unknown base"),
}
REUSED = "♻️"  # behind the player's name: the base was used before
DELIVERY_LABELS = {"dm": "DM", "channel": "channel", "both": "DM and channel"}
# A word of a base's name: a number with the few letters before it ("TH19", "v2"), or letters.
WORD = re.compile(r"[(\[{#]*([^\W\d_]{0,3}\d+|[^\W\d_]+(?:[-'’][^\W\d_]+)*)")


def _icon(key: str) -> str:
    return ICONS.get(key, key)


def parse_time(value: str | datetime | None) -> datetime | None:
    """A stored ISO time as an aware UTC datetime (stored times without a zone are UTC)."""
    if not value:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _field(row: Mapping[str, Any], key: str) -> Any:
    """A row's column, or None when the row has no such column."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def round_locked(round_row: Mapping[str, Any], now: datetime) -> bool:
    """Whether a round's bases are locked as of ``now``: its battle day has started (its lock time
    has passed, or its use was recorded at battle start)."""
    locks = parse_time(round_row["locks_at"])
    return locks is None or now >= locks or _field(round_row, "recorded_at") is not None


def panel_link(round_row: Mapping[str, Any], text: str) -> str:
    """``text``, as a link to the round's panel when it has one."""
    channel_id, message_id = round_row["panel_channel_id"], round_row["panel_message_id"]
    if not (channel_id and message_id):
        return text
    return f"[{text}](https://discord.com/channels/{round_row['guild_id']}/{channel_id}/{message_id})"


def row_state(a: Mapping[str, Any]) -> str:
    """The ROW_STATES key for an assignment row."""
    status = a["status"]
    if status == "kept" and a["reason"] in ("paused", "unknown"):
        return a["reason"]
    if a["base_id"] is None and status != "withdrawn":
        return "none"  # there was none for them, or it was deleted
    if status == "sent" and _field(a, "delivered_via") == LISTED:
        return "listed"
    return status


def repickable(a: Mapping[str, Any]) -> bool:
    """Whether **Re-pick** picks this player's base again: one the bot picked that hasn't gone out (not a
    leader's pick), a swap paused because no fresh base was left, or no base at all: there was none, or
    it was deleted."""
    return row_state(a) in ("none", "paused") or (a["status"] == "draft" and a["reason"] != "leader")


def count_without_base(rows: Iterable[Mapping[str, Any]]) -> int:
    """How many of a round's players have no base."""
    return sum(row_state(a) == "none" for a in rows)


def no_bases_text(without: int) -> str:
    """Why nothing is sent or picked while players have no base."""
    who = plural(without, "player")
    return f"There are no bases for {who}. Add some with `/bases panel`, then press **Re-pick**."


def without_base_line(without: int) -> str:
    """The same, below what did go out or was picked."""
    who = plural(without, "player")
    return f"{_icon('warning')} No base for {who}: add some with `/bases panel`, then press **Re-pick**."


def missing_base_text(names: Sequence[str], without: int) -> str:
    """What to do for the players who have no base though there is one for them (``names``: as a line
    shows them). ``without``: how many more there is none for."""
    if without:
        there = "There's a base" if len(names) == 1 else "There are bases"
        return (
            f"{there} for {len(names)} of the {len(names) + without} players without one: press "
            "**Re-pick**, or add more with `/bases panel` first."
        )
    if len(names) > PLAYERS_NAMED:
        return f"There are bases for all {len(names)} players without one: press **Re-pick**."
    return f"No base: {and_list(names)}. Give them one with **Re-pick** or **Change a base**."


def short_names(bases: Iterable[Mapping[str, Any]], shown: Iterable[int], width: int) -> dict[int, str]:
    """What stands for each of the ``shown`` bases in at most ``width`` columns. A name that fits a round
    panel stays whole. The names of a pack start alike ("Pack CWL | 14 | box"), so a longer one loses the
    words that another base of its Town Hall starts with too, except its last two. Where that makes two
    bases read the same (two packs with a "14 | box"), the first word that tells them apart goes in
    front."""
    names = {b["id"]: cell_text(b["name"]) for b in bases}
    words = {i: list(WORD.finditer(name)) for i, name in names.items()}
    keys = {i: tuple(m[1].casefold() for m in found) for i, found in words.items()}
    halls = {b["id"]: b["town_hall"] for b in bases}
    starts = Counter((halls[i], key[:n]) for i, key in keys.items() for n in range(1, len(key) + 1))
    drop, texts = {}, {}  # how many words each loses, and what is left

    def rest(i: int) -> str:
        return names[i][words[i][drop[i]].start() :] if drop[i] else names[i]

    for i in set(shown) & names.keys():
        shared = sum(starts[halls[i], keys[i][:n]] > 1 for n in range(1, len(keys[i]) + 1))
        whole = display_width(names[i]) <= BASE_WIDTH
        drop[i] = 0 if whole else max(0, min(shared, len(keys[i]) - 2))
        texts[i] = clip(rest(i), width)
    for _ in range(3):  # what tells the bases apart may be the same again for some of them
        alike: dict[tuple[int, str], list[int]] = {}
        for i, text in texts.items():
            alike.setdefault((halls[i], text), []).append(i)
        for group in alike.values():
            if len(group) == 1:
                continue
            first = len(os.path.commonprefix([keys[i] for i in group]))
            for i in group:
                if first < drop[i]:
                    lead = clip(words[i][first][1], max(4, width - display_width(rest(i)) - 1))
                    texts[i] = clip(f"{lead} {rest(i)}", width)
                else:
                    texts[i] = _clip_start(names[i], width)
    return texts


def _clip_start(text: str, width: int) -> str:
    """The end of ``text`` in at most ``width`` columns, after an ellipsis when it's cut."""
    if display_width(text) <= width:
        return text
    while display_width(text) >= width:
        text = text[1:]
    return f"…{text}"


def _th_text(level: int | None) -> str:
    return f"TH{level}" if level else MISSING


def panel_row(a: Mapping[str, Any], names: Mapping[int, str], *, th_width: int, base_width: int) -> str:
    """``<th16> 📝 `Ring    ` Alpha``: the Town Hall, the state, the base in a padded chip, and
    the player's name last, so a wide name can't push the other columns out of line. ``names``: as
    ``short_names`` gives them."""
    th = a["town_hall"]
    th_txt = EMOJIS.town_hall(th) or chip(_th_text(th), th_width, right=False)
    icon = _icon(ROW_STATES[row_state(a)][0])
    base = chip(names.get(a["base_id"], MISSING), base_width, right=False)
    name = escape_markdown(cell_text(shown_name(a["player_name"], a["player_tag"]), NAME_WIDTH))
    return " ".join((th_txt, icon, base, name, *([REUSED] if a["reused"] else [])))


def auto_send_at(round_row: Mapping[str, Any], minutes: int) -> datetime | None:
    """When a round sends by itself: ``minutes`` after it was drafted, but an hour before it locks
    at the latest (a round drafted late in its preparation), and never before it was drafted (one
    drafted under an hour before its lock goes at once). None until it's drafted."""
    prepared = parse_time(round_row["prepared_at"])
    if prepared is None:
        return None
    due = prepared + timedelta(minutes=minutes)
    locks = parse_time(round_row["locks_at"])
    if locks is not None:
        due = max(prepared, min(due, locks - AUTO_SEND_BEFORE_LOCK))
    return due


def _auto_send_due(round_row: Mapping[str, Any], settings: CwlBaseSettings) -> datetime | None:
    """When the round's bases go out by themselves; None when they wait for a leader."""
    if not (settings.enabled and settings.auto_send):
        return None
    return auto_send_at(round_row, settings.auto_send_after_minutes)


def _send_line(
    round_row: Mapping[str, Any], settings: CwlBaseSettings, states: Mapping[str, int], *, locked: bool
) -> str:
    """Whether the round's bases went out, when they will, or why there's nothing to send. ``states``:
    how many of its players are in each of the ROW_STATES."""
    given = states["sent"] + states["listed"] + states["set"]
    went_out = given and round_row["sent_at"]
    if not (states["draft"] or went_out):
        if states["none"]:
            have = "had" if locked else "has" if states["none"] == 1 else "have"
            return f"{_icon('warning')} Nothing to send: {plural(states['none'], 'player')} {have} no base"
        # A swap after a 3-star goes out at once, also in a round where nobody else gets a new base.
        return f"{_icon('done')} Nothing to send: everyone {'else ' if given else ''}keeps their base"
    if locked and not went_out:
        return f"{_icon('warning')} Never sent: the round locked first"
    if went_out:
        text = f"📨 Sent {ts(round_row['sent_at'], 'R')}"
    elif round_row["sent_at"]:  # it reached nobody, or the bases that did go out were deleted
        text = f"{_icon('warning')} Still to send: a leader can press **Send now**"
    elif not settings.enabled:
        text = f"{_icon('warning')} CWL bases are off: no auto-send (a leader can still send it)"
    elif (due := _auto_send_due(round_row, settings)) is not None:
        text = f"{_icon('time')} Auto-send {ts(due, 'R')} unless a leader sends it sooner"
    else:
        text = f"{_icon('time')} Waiting for a leader to send it"
    return f"{text}{SEP}Delivery: {DELIVERY_LABELS[settings.delivery]}"


def round_panel_message(
    round_row: Mapping[str, Any],
    assignments: Sequence[Mapping[str, Any]],
    bases: Mapping[int, Mapping[str, Any]],
    settings: CwlBaseSettings,
    *,
    clan_name: str | None = None,
    color: discord.Color | None = None,
    now: datetime | None = None,
) -> tuple[discord.Embed, discord.ui.View]:
    """The round panel: the season and round, when the bases lock, whether they went out, then one
    row per player (Town Hall, state, base, name last) and what the state icons mean; with the
    leaders' buttons (change a base, re-pick, send, settings), greyed out while there's nothing to do
    with them. Once the round has locked (as of ``now``, default the clock), only Settings still
    works."""
    rows = [a for a in assignments if a["status"] != "withdrawn"]
    states = Counter(row_state(a) for a in rows)
    locks, locked = parse_time(round_row["locks_at"]), round_locked(round_row, now or datetime.now(UTC))
    meanings = {key: meaning for key, (_, meaning) in ROW_STATES.items()}
    if locked:
        meanings["draft"] = "not sent"
    season = cwl_season_label(round_row["season_id"])
    lines = [
        f"{_icon('cwl')} **CWL {season}**{SEP}Round **{round_row['round_no']}**",
        f"{_icon('lock')} Bases {'locked' if locked else 'lock'} {ts(locks, 'f')} ({ts(locks, 'R')})",
        _send_line(round_row, settings, states, locked=locked),
        SEP.join(
            [plural(len(rows), "player")]
            + [f"{n} {meaning}" for key, meaning in meanings.items() if (n := states[key])]
        ),
        "",
    ]
    names = short_names(bases.values(), {a["base_id"] for a in rows}, BASE_WIDTH)
    th_width = chip_width(_th_text(a["town_hall"]) for a in rows)
    base_width = chip_width(names.get(a["base_id"], MISSING) for a in rows)
    lines += [panel_row(a, names, th_width=th_width, base_width=base_width) for a in rows]
    if rows:
        legend = [f"{_icon(ROW_STATES[key][0])} {text}" for key, text in meanings.items() if states[key]]
        if any(a["reused"] for a in rows):
            legend.append(f"{REUSED} used earlier this season")
        lines += ["", "-# " + SEP.join(legend)]
    title = f"Round {round_row['round_no']} bases"
    if clan_name:
        title += f"{SEP}{escape_markdown(clan_name)}"
    embed = discord.Embed(title=title[:256], description="\n".join(lines), color=color)
    works = {
        "change": True,
        "repick": any(repickable(a) for a in rows),
        "send": bool(states["draft"] or states["none"]),  # without a base to send it says what to do
        "settings": True,
    }
    view = discord.ui.View(timeout=None)
    for action in ROUND_ACTIONS:
        off = not works[action] or (locked and action != "settings")
        view.add_item(RoundButton(round_row["id"], action, disabled=off))
    return embed, view


class BaseSetButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"cwlbase:set:(?P<id>\d+):(?P<base>\d+)"
):
    """On a player's CWL base message: pressed once they've set the base in the game. It names the
    base as well as the assignment: a base swapped in place keeps the assignment, and the old
    message's button mustn't mark the new base set."""

    def __init__(self, assignment_id: int, base_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Base set ✅",
                style=discord.ButtonStyle.success,
                custom_id=f"cwlbase:set:{assignment_id}:{base_id}",
                disabled=disabled,
            )
        )
        self.assignment_id = assignment_id
        self.base_id = base_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: Any
    ) -> BaseSetButton:
        return cls(int(match["id"]), int(match["base"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        # Imported here: that module builds these buttons, so it imports this one.
        from clashhero.cogs._cwl_base_rounds import press_base_set

        try:
            await press_base_set(interaction, self.assignment_id, self.base_id)
        except Exception as e:  # buttons have no command error handler
            await send_error(interaction, e)


# The round panel's buttons: (label, style, icon). All but Settings stop when the round locks.
ROUND_ACTIONS = {
    "change": ("Change a base", discord.ButtonStyle.primary, "🔁"),
    "repick": ("Re-pick", discord.ButtonStyle.secondary, "🎲"),
    "send": ("Send now", discord.ButtonStyle.success, "📨"),
    "settings": ("Settings", discord.ButtonStyle.secondary, "⚙️"),
}
OTHER_SERVER = "This round belongs to another server."


class RoundButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"cwlbase:round:(?P<id>\d+):(?P<action>change|repick|send|settings)",
):
    """A button on a CWL round panel, for the managers of the server running the round: change a
    player's base, draft the bot's picks again, send the drafts now, or the clan's settings. Each
    answers privately."""

    def __init__(self, round_id: int, action: str, *, disabled: bool = False) -> None:
        label, style, icon = ROUND_ACTIONS[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                emoji=icon,
                custom_id=f"cwlbase:round:{round_id}:{action}",
                disabled=disabled,
            )
        )
        self.round_id, self.action = round_id, action

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: Any
    ) -> RoundButton:
        return cls(int(match["id"]), match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        # Imported here: that module builds the panel, so it imports this one.
        from clashhero.cogs import _cwl_base_rounds as rounds

        try:
            await require(interaction)
            bot = interaction.client
            rnd = await cwl_repo.get_round(bot.db, self.round_id)
            if rnd is None:
                raise ResolveError(rounds.ROUND_GONE)
            if rnd["guild_id"] != interaction.guild_id:
                raise ResolveError(OTHER_SERVER)
            if self.action != "settings" and rounds.is_locked(rnd):
                await interaction.response.send_message(
                    embed=fail_embed(rounds.locked_text(rnd)), ephemeral=True
                )
                await rounds.refresh_panel(bot, rnd["id"])  # its buttons grey out
                return
            await getattr(self, f"_{self.action}")(interaction, rnd)
        except Exception as e:  # buttons have no command error handler
            await send_error(interaction, e)

    async def _change(self, interaction: discord.Interaction, rnd: Mapping[str, Any]) -> None:
        flow = ChangeBaseFlow(
            interaction.client, rnd, color=await guild_color(interaction.client, rnd["guild_id"])
        )
        await flow.reload()
        if not flow.player_selects:
            raise ResolveError("This round has no players.")
        await interaction.response.send_message(embed=flow.embed(), view=flow, ephemeral=True)
        flow.origin = interaction

    async def _repick(self, interaction: discord.Interaction, rnd: Mapping[str, Any]) -> None:
        from clashhero.cogs._cwl_base_rounds import repick_round

        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = interaction.client
        report = await repick_round(bot, rnd["id"])
        rnd = await cwl_repo.get_round(bot.db, rnd["id"]) or rnd  # it may have gone out meanwhile
        settings = await cwl_repo.get_settings(bot.db, rnd["guild_id"], rnd["clan_tag"])
        await interaction.followup.send(embed=repick_embed(report, rnd, settings), ephemeral=True)

    async def _send(self, interaction: discord.Interaction, rnd: Mapping[str, Any]) -> None:
        from clashhero.cogs import _cwl_base_rounds as rounds

        await interaction.response.defer(ephemeral=True, thinking=True)  # DMs take a while
        bot = interaction.client
        report = await rounds.send_round(bot, rnd["id"], by=interaction.user.id)
        if report.locked:  # it locked while this waited for another send
            await interaction.followup.send(embed=fail_embed(rounds.locked_text(rnd)), ephemeral=True)
            await rounds.refresh_panel(bot, rnd["id"])
            return
        if report.sent or report.undelivered or report.held_up:
            embed = rounds.send_answer(
                rnd, report, interaction.user.id, color=await guild_color(bot, rnd["guild_id"])
            )
        elif report.missing:
            embed = fail_embed(missing_base_text(report.missing, report.without))
        elif report.without:
            embed = fail_embed(no_bases_text(report.without))
        else:
            embed = ok_embed("Nothing to send: every base drafted for this round has gone out.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _settings(self, interaction: discord.Interaction, rnd: Mapping[str, Any]) -> None:
        await SettingsView.show(interaction, interaction.client, rnd["guild_id"], rnd["clan_tag"])


def _going_out(round_row: Mapping[str, Any], settings: CwlBaseSettings) -> str:
    """When the bases picked again for a round reach the players."""
    if round_row["sent_at"]:
        return "Press **Send now** to send them."
    due = _auto_send_due(round_row, settings)
    if due is None:
        return "They go out when a leader presses **Send now**."
    if due <= datetime.now(UTC):
        return "They go out within a minute."
    return f"They go out at {ts(due, 't')}, or now with **Send now**."


def repick_embed(report: Any, round_row: Mapping[str, Any], settings: CwlBaseSettings) -> discord.Embed:
    """What a re-pick changed (``report``: a ``RepickReport``), and when the new bases go out."""
    if not report.redrafted:
        return ok_embed(
            "Nothing to re-pick: no base the bot picked is waiting to be sent, and no swap is paused."
        )
    if not report.changes and report.without:
        return fail_embed(no_bases_text(report.without))
    if not report.changes:
        return ok_embed("Nothing changed: the bot's picks are still the best fresh bases.")
    lines = [f"Re-picked {plural(len(report.changes), 'base')}:"]
    for c in report.changes:
        new = f"keeps {_md(c.new)} (no fresh base left)" if c.kept else _md(c.new)
        lines.append(f"**{c.player}**: {_md(c.old)} → {new}")
    if any(c.new and not c.kept for c in report.changes):
        lines.append(_going_out(round_row, settings))
    if report.without:
        lines.append(without_base_line(report.without))
    lines.append("-# A leader's picks and bases sent, set or kept stay as they are.")
    return ok_embed("\n".join(lines))


# ------------------------------------------------------------------ private panels, and a restart

RUN = secrets.token_hex(4)  # this run of the bot
REOPEN = {  # how leaders get back to a private view, by the word in the ids of its controls
    "panel": "Open a new panel with `/bases panel`.",
    "report": "Open the report again with `/requirements report`.",
    "round": "Press **Change a base** on the round's panel again.",
    "requirements": "Open the page again with `/requirements setup`.",
}


class PanelView(EphemeralView):
    """A private view. After a restart nothing stands behind it any more, though its buttons and menus
    still look alive. So their ids name the run of the bot that made them, and ``OldControl`` answers
    for those of an earlier one."""

    reopen = "panel"  # a key of REOPEN

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for item in self.children:  # its decorated buttons, which don't come by ``add_item``
            self._name_run(item)

    def add_item(self, item: discord.ui.Item) -> Self:
        self._name_run(item)
        return super().add_item(item)

    def _name_run(self, item: discord.ui.Item) -> None:
        if item.is_dispatchable() and not item.custom_id.startswith("bases:"):
            item.custom_id = f"bases:{RUN}:{self.reopen}:{item.custom_id}"


class OldControl(
    discord.ui.DynamicItem[discord.ui.Item], template=rf"bases:(?!{RUN}:)\w+:(?P<reopen>\w+):.+"
):
    """A button or menu of a private view that an earlier run of the bot made: the message turns into
    how to open a new one."""

    def __init__(self, item: discord.ui.Item, reopen: str) -> None:
        super().__init__(item)
        self.reopen = reopen

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item, match: Any
    ) -> OldControl:
        return cls(item, match["reopen"])

    async def callback(self, interaction: discord.Interaction) -> None:
        text = (
            "ClashHero has restarted since this was opened, so its buttons don't work any more. "
            + REOPEN.get(self.reopen, REOPEN["panel"])
        )
        await interaction.response.edit_message(embed=fail_embed(text), view=None, attachments=[])


class UsageRoundSelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"cwlbase:usage:(?P<tag>[0289PYLQGRJCUV]*):(?P<season>\d{4})",
):
    """The rounds in which a clan used bases (no tag: uses recorded without a clan), below its list in
    ``/bases usage``. Picking one shows it there, or in private to anybody who didn't ask for the list."""

    def __init__(
        self, clan_tag: str | None, season: str, options: Sequence[discord.SelectOption] = ()
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=f"cwlbase:usage:{(clan_tag or '').lstrip('#')}:{season_id(season)}",
                placeholder="Pick a round",
                options=list(options) or [discord.SelectOption(label=MISSING, value="0")],
            )
        )
        self.clan_tag, self.season = clan_tag, season

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Select, match: Any
    ) -> UsageRoundSelect:
        return cls(
            f"#{match['tag']}" if match["tag"] else None, season_from_id(match["season"]), item.options
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        from clashhero.cogs.bases import usage_page

        async def render() -> tuple[list[discord.Embed], discord.ui.View]:
            bot, guild_id = interaction.client, interaction.guild_id
            rows = await base_repo.usage_report(bot.db, guild_id, self.season)
            theirs = [r for r in rows if r["clan_tag"] == self.clan_tag]
            picked = int(self.item.values[0])
            return await usage_page(bot, guild_id, self.clan_tag, self.season, theirs, picked)

        await answer_click(interaction, render)


DYNAMIC_ITEMS = (BaseSetButton, RoundButton, UsageRoundSelect, OldControl)


# ------------------------------------------------------------------ changing a base


PLAYER_MENUS = 2  # menus of 25 players: a CWL lineup is at most 30
MORE_BASES = "more"  # the last option of a menu that can't hold every base
BASES_PER_PAGE = MAX_OPTIONS - 1  # beside it


class BaseSelect(discord.ui.Select):
    """A menu of bases. When they don't all fit, its last option turns the page; the view offers them
    again then (``turn``), as they may have changed. After the last page comes the first."""

    def __init__(self, *, row: int) -> None:
        super().__init__(placeholder="Base", row=row)
        self.start = 0

    @property
    def turned(self) -> bool:
        return self.values == [MORE_BASES]

    def offer(self, options: Sequence[discord.SelectOption], *, turn: bool = False) -> None:
        total = len(options)
        if total <= MAX_OPTIONS:
            self.options, self.placeholder = list(options), "Base"
            return
        after = self.start + BASES_PER_PAGE
        self.start = after if turn and after < total else 0
        shown = options[self.start : self.start + BASES_PER_PAGE]
        more = discord.SelectOption(
            label="More bases",
            value=MORE_BASES,
            description=shown_now(self.start, len(shown), total),
            emoji="➡️",
        )
        self.options, self.placeholder = [*shown, more], f"Base ({total})"


def _choice_text(choice: Any) -> str:
    """Why a base is offered as it is (``choice``: a ``BaseChoice``)."""
    parts = ["Fresh" if choice.fresh else "Used this season"]
    if choice.current:
        parts.append("current base")
    if choice.holder:
        parts.append(f"{choice.holder} has it this round")
    return clip(SEP.join(parts), 100)


class _PlayerSelect(discord.ui.Select):
    async def callback(self, interaction: discord.Interaction) -> None:
        flow: ChangeBaseFlow = self.view  # type: ignore[assignment]
        await flow.pick_player(interaction, int(self.values[0]))


class ChangeBaseFlow(PanelView):
    """**Change a base** on a round panel: pick a player (two menus for a lineup over 25), then a
    base for their Town Hall: fresh ones first, then the ones the clan used this season (marked),
    and one another player has this round named (the leader may still give it). Picking one saves
    it as the leader's pick; once the round went out, it's sent to the player at once. The menus
    stay, for the next change."""

    reopen = "round"

    def __init__(self, bot, rnd: Mapping[str, Any], *, color: discord.Color | None) -> None:
        super().__init__(timeout=900)
        self.bot, self.round_id, self.round_no, self.color = bot, rnd["id"], rnd["round_no"], color
        self.row: Mapping[str, Any] | None = None  # the player being changed
        self.bases: dict[int, Mapping[str, Any]] = {}
        self.player_selects: list[discord.ui.Select] = []
        self.base_select = BaseSelect(row=PLAYER_MENUS)
        self.base_select.callback = self.pick_base

    async def reload(self) -> None:
        """Read the round's players and their bases again, for the player menus."""
        db = self.bot.db
        rnd = await cwl_repo.get_round(db, self.round_id)
        rows = [a for a in await cwl_repo.assignments(db, self.round_id) if a["status"] != "withdrawn"]
        self.bases = {b["id"]: b for b in await base_repo.all_bases(db, rnd["guild_id"])} if rnd else {}
        for select in self.player_selects:
            self.remove_item(select)
        chunks = [rows[i : i + MAX_OPTIONS] for i in range(0, len(rows), MAX_OPTIONS)][:PLAYER_MENUS]
        self.player_selects = []
        for n, chunk in enumerate(chunks):
            placeholder = (
                "Player"
                if len(chunks) == 1
                else f"Players {n * MAX_OPTIONS + 1}–{n * MAX_OPTIONS + len(chunk)}"
            )
            select = _PlayerSelect(
                placeholder=placeholder, options=[self._player_option(a) for a in chunk], row=n
            )
            self.player_selects.append(select)
            self.add_item(select)

    def _player_option(self, a: Mapping[str, Any]) -> discord.SelectOption:
        base = self.bases.get(a["base_id"])
        state = ROW_STATES[row_state(a)][1]
        text = SEP.join((_th_text(a["town_hall"]), base["name"] if base else MISSING, state))
        return discord.SelectOption(
            label=clip(shown_name(a["player_name"], a["player_tag"]), 100),
            value=str(a["id"]),
            description=clip(text, 100),
            emoji=th_emoji(a["town_hall"]),
        )

    def embed(self) -> discord.Embed:
        if self.row is None:
            text = "Pick a player, then their new base."
        else:
            base = self.bases.get(self.row["base_id"])
            text = (
                f"**{plain_name(self.row['player_name'], self.row['player_tag'])}** "
                f"({_th_text(self.row['town_hall'])}) has **{_md(base['name'] if base else None)}**. "
                "Pick their new base: fresh ones come first."
            )
        text += "\n-# Once the round's bases went out, a new base is sent to the player at once."
        return discord.Embed(
            title=f"Change a base{SEP}Round {self.round_no}", description=text, color=self.color
        )

    async def pick_player(
        self, interaction: discord.Interaction, assignment_id: int, *, turn: bool = False
    ) -> None:
        """Offer the bases for this player (``turn``: the next page of them)."""
        from clashhero.cogs import _cwl_base_rounds as rounds

        await require(interaction)
        db = self.bot.db
        rnd = await cwl_repo.get_round(db, self.round_id)
        row = await cwl_repo.get_assignment(db, assignment_id)
        if rnd is None:
            raise ResolveError(rounds.ROUND_GONE)
        if row is None or row["round_id"] != self.round_id or row["status"] == "withdrawn":
            raise ResolveError(rounds.PLAYER_GONE)
        if rounds.is_locked(rnd):
            raise ResolveError(rounds.locked_text(rnd))
        choices = await rounds.change_choices(db, rnd, row)
        if not choices:
            th = _th_text(row["town_hall"])
            raise ResolveError(
                f"There are no {th} war or CWL bases in the library. Add some with `/bases panel`."
            )
        self.row = row
        options = [
            discord.SelectOption(label=clip(c.name, 100), value=str(c.id), description=_choice_text(c))
            for c in choices
        ]
        self.base_select.offer(options, turn=turn)
        if self.base_select not in self.children:
            self.add_item(self.base_select)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def pick_base(self, interaction: discord.Interaction) -> None:
        from clashhero.cogs._cwl_base_rounds import change_base

        await require(interaction)
        if self.row is None:
            raise ResolveError("Pick a player first.")
        if self.base_select.turned:
            await self.pick_player(interaction, self.row["id"], turn=True)
            return
        await interaction.response.defer()  # a base changed after sending is sent at once
        change = await change_base(self.bot, self.round_id, self.row["id"], int(self.base_select.values[0]))
        self.row = None
        self.remove_item(self.base_select)
        await self.reload()
        await interaction.edit_original_response(embeds=[change_embed(change), self.embed()], view=self)


VIA_TEXTS = {"dm": "by DM", "channel": "in the clan's channel", "both": "by DM and in the clan's channel"}


def change_embed(change: Any) -> discord.Embed:
    """What a leader's base change did (``change``: a ``BaseChange``)."""
    who, base = change.player, _md(change.base)
    if change.outcome == "same":
        return ok_embed(f"**{who}** already has **{base}**: nothing changed.")
    if change.outcome == "draft":
        return ok_embed(f"**{who}** gets **{base}**. It goes out with the round's other bases.")
    if change.outcome == "sent" and change.via == LISTED:
        return ok_embed(
            f"**{who}** now has **{base}**. I can't message them, so I posted it in the clan's channel."
        )
    if change.outcome == "sent":
        return ok_embed(
            f"Sent **{base}** to **{who}** {VIA_TEXTS[change.via]}. The **Base set ✅** button on "
            "their old base's message no longer works."
        )
    if change.outcome == "later":
        return fail_embed(
            f"**{who}** now has **{base}**, but Discord can't take the message right now. I keep trying "
            "until the round locks."
        )
    return fail_embed(
        f"**{who}** now has **{base}**, but it reached nobody (no DM and no post in the clan's "
        "channel). Check that I can post there with Embed Links and Attach Files, then press "
        "**Send now** on the round panel."
    )


# ------------------------------------------------------------------ the base library panel

NAME_MAX = 60  # characters of a base name (as /bases add)
CC_TROOPS_MAX = 200  # characters of a base's clan castle troops
NOTES_MAX = 500  # characters of a base's notes (as /bases add)
LINK_MAX = 500  # characters of its copy link: Discord takes at most 512 on a button
NO_BASES = "No bases yet. Press **Add base** to add one."
GONE = "This base was deleted."
ALL_ROUNDS = 100  # above any CWL round number: "handed out in an earlier round" then means any round
SWAP_LABELS = {0: "never", 1: "every round"}
# The panel's button icons: (app emoji, Unicode stand-in until it's uploaded).
PANEL_ICONS = {
    "add_base": ("ui_arrow_up", "➕"),
    "browse": ("", "🔎"),
    "post": ("", "📨"),
    "settings": ("", "⚙️"),
}


def top_town_hall(client: Any) -> int:
    """The highest Town Hall a base can be for: the newest one coc.py's game data knows, but
    never below the newest one in the game when this was written (the game data lags behind)."""
    return max(static_top_town_hall(getattr(client, "coc", None)) or 0, NEWEST_TOWN_HALL)


def _md(name: str | None) -> str:
    return escape_markdown(name or MISSING)


def _button_emoji(name: str, fallback: str) -> discord.PartialEmoji | str:
    """A button's game icon once it's uploaded as an app emoji, else ``fallback``."""
    raw = EMOJIS.get(name) if name else ""
    emoji = discord.PartialEmoji.from_str(raw) if raw else None
    return emoji if emoji is not None and emoji.id else fallback


def in_cwl_pool(base: Mapping[str, Any]) -> bool:
    """Whether CWL drafting and swaps can hand the base out (a war or CWL layout)."""
    return base["type"] in base_repo.CWL_BASE_TYPES


@dataclass
class Library:
    """A server's bases, and how one clan used them this CWL season. Fresh means what the next
    draft can pick: a war or CWL layout the clan hasn't used this season (a use recorded without
    a clan counts for every clan) nor been handed in any round of it, recorded yet or not."""

    bases: list[Any]
    clan_tag: str | None = None
    used: set[int] = field(default_factory=set)  # used or handed out this season
    uses: Counter[int] = field(default_factory=Counter)  # recorded uses this season
    cwl: str | None = None  # whether the clan's players get CWL bases (``cwl_line``)

    def town_halls(self) -> list[int]:
        """The Town Halls that have bases, highest first."""
        return sorted({b["town_hall"] for b in self.bases}, reverse=True)

    def is_fresh(self, base: Mapping[str, Any]) -> bool:
        return in_cwl_pool(base) and base["id"] not in self.used

    def at(self, town_hall: int) -> list[Any]:
        """A Town Hall's bases: fresh ones first, then the clan's used ones, then the layouts CWL
        never hands out; by name within each."""
        rows = [b for b in self.bases if b["town_hall"] == town_hall]
        order = base_repo.name_order
        return sorted(rows, key=lambda b: (not self.is_fresh(b), not in_cwl_pool(b), order(b["name"])))

    def fresh(self, rows: Sequence[Mapping[str, Any]]) -> int:
        return sum(self.is_fresh(b) for b in rows)


async def clan_use_counts(db, guild_id: int, clan_tag: str) -> Counter[int]:
    """How often the clan used each base this CWL season (as ``used_this_season`` counts)."""
    rows = await base_repo.usage_report(db, guild_id, cwl_season_id())
    return Counter(r["base_id"] for r in rows if r["clan_tag"] in (clan_tag, None))


async def cwl_line(db, guild_id: int, clan_tag: str) -> str:
    """Whether the clan's players get CWL bases from the bot, and where to see those of the round in
    preparation."""
    if await managed_elsewhere(db, guild_id, clan_tag):
        return f"{ICONS['cwl']} **CWL bases** for this clan are handed out in another server."
    s = await cwl_repo.get_settings(db, guild_id, clan_tag)
    line = f"{ICONS['cwl']} **CWL bases: {'on' if s.enabled else 'off'}**{SEP}"
    if not s.enabled:
        return f"{line}turn them on under **Settings**, and I pick every player a base for each round"
    now = datetime.now(UTC)
    for rnd in reversed(await cwl_repo.open_rounds(db, guild_id, clan_tag)):
        if rnd["panel_message_id"] and not round_locked(rnd, now):
            return line + panel_link(rnd, f"Round {rnd['round_no']}'s bases")
    return f"{line}each round's bases come to <#{s.channel_id}> when its preparation starts"


async def load_library(db, guild_id: int, clan_tag: str | None) -> Library:
    """The library, with ``clan_tag``'s use this season counted as drafting counts it."""
    bases = list(await base_repo.all_bases(db, guild_id))
    if clan_tag is None:
        return Library(bases)
    season = cwl_season_id()
    used = await base_repo.used_this_season(db, guild_id, clan_tag, season)
    used |= await cwl_repo.assigned_this_season(db, guild_id, clan_tag, season, before_round=ALL_ROUNDS)
    uses = await clan_use_counts(db, guild_id, clan_tag)
    return Library(bases, clan_tag, used, uses, await cwl_line(db, guild_id, clan_tag))


def library_embed(lib: Library, *, clan_name: str | None, color: discord.Color | None) -> discord.Embed:
    """The panel: the totals, then per Town Hall (highest first) its bases and how many are fresh
    for the clan, in padded chips so the columns line up, and whether its players get CWL bases."""
    title = "Base library" + (f"{SEP}{escape_markdown(clan_name)}" if clan_name else "")
    about_cwl = ["", lib.cwl] if lib.cwl else []
    if not lib.bases:
        text = f"{NO_BASES} A base takes a screenshot, a name, its copy link, CC troops and notes."
        return discord.Embed(title=title, description="\n".join([text, *about_cwl]), color=color)
    ths = lib.town_halls()
    rows = {th: lib.at(th) for th in ths}
    counts = {th: plural(len(rows[th]), "base") for th in ths}
    fresh = {th: f"{lib.fresh(rows[th])} fresh" for th in ths}
    th_width = chip_width(f"TH{th}" for th in ths)
    count_width = chip_width(counts.values())
    fresh_width = chip_width(fresh.values())
    total = bold_count(len(lib.bases), "base")
    if clan_name:
        season = cwl_season_label(cwl_season_id())
        total += f"{SEP}**{lib.fresh(lib.bases)}** fresh for **{escape_markdown(clan_name)}** in CWL {season}"
    lines = [f"{ICONS['cwl']} {total}", ""]
    for th in ths:
        icon = EMOJIS.town_hall(th) or chip(f"TH{th}", th_width, right=False)
        parts = [f"{icon} {chip(counts[th], count_width, right=False)}"]
        if clan_name:
            parts.append(chip(fresh[th], fresh_width))
        lines.append(SEP.join(parts))
    lines += about_cwl
    if clan_name:
        lines += [
            "",
            "-# Fresh: a war or CWL layout this clan hasn't used or been handed this CWL season. "
            "Pick a clan below to count for it.",
        ]
    return discord.Embed(title=title, description="\n".join(lines), color=color)


def _clan_label(row: Mapping[str, Any]) -> str:
    return row["name"] or row["clan_tag"]


class _ClanSelect(discord.ui.Select):
    """The server's tracked clans; the one picked is whose fresh bases are counted."""

    def __init__(self, clans: Sequence[Mapping[str, Any]], current: str | None) -> None:
        super().__init__(placeholder="Clan", row=0)
        self.refresh(clans, current)

    def refresh(self, clans: Sequence[Mapping[str, Any]], current: str | None) -> None:
        shown = list(clans[:MAX_OPTIONS])
        if current and all(c["clan_tag"] != current for c in shown):
            extra = next((c for c in clans if c["clan_tag"] == current), None)
            if extra is not None:
                shown[-1] = extra
        self.options = [
            discord.SelectOption(
                label=clip(_clan_label(c), 100),
                value=c["clan_tag"],
                description=c["clan_tag"],
                default=c["clan_tag"] == current,
            )
            for c in shown
        ]

    async def callback(self, interaction: discord.Interaction) -> None:
        panel: LibraryPanel = self.view  # type: ignore[assignment]
        await panel.select_clan(interaction, self.values[0])


class LibraryPanel(PanelView):
    """``/bases panel``: how many bases the server has per Town Hall and how many are fresh for a
    clan this CWL season, a menu to pick that clan, and buttons to add, browse and post bases and
    to change the clan's CWL base settings. Private, for managers; every control checks again."""

    def __init__(
        self,
        bot,
        guild_id: int,
        clans: Sequence[Mapping[str, Any]],
        clan_tag: str | None,
        library: Library,
        *,
        color: discord.Color | None,
    ) -> None:
        super().__init__(timeout=900)
        self.bot, self.guild_id, self.clans, self.clan_tag = bot, guild_id, list(clans), clan_tag
        self.library, self.color = library, color
        buttons = {
            "add_base": self.add_base,
            "browse": self.browse,
            "post": self.post,
            "settings": self.settings,
        }
        for key, button in buttons.items():
            button.emoji = _button_emoji(*PANEL_ICONS[key])
        self.clan_select = _ClanSelect(self.clans, clan_tag) if self.clans else None
        if self.clan_select is not None:  # the menu first, above the buttons
            items = [self.clan_select, *self.children]
            self.clear_items()
            for item in items:
                self.add_item(item)

    @classmethod
    async def open(cls, bot, guild_id: int, clan_tag: str | None = None) -> LibraryPanel:
        """The panel for ``clan_tag``, else the server's first clan (or none, with no clans)."""
        clans = list(await bot.db.get_guild_clan_rows(guild_id))
        if clan_tag is None and clans:
            clan_tag = clans[0]["clan_tag"]
        library = await load_library(bot.db, guild_id, clan_tag)
        return cls(bot, guild_id, clans, clan_tag, library, color=await guild_color(bot, guild_id))

    @property
    def clan_name(self) -> str | None:
        if self.clan_tag is None:
            return None
        row = next((c for c in self.clans if c["clan_tag"] == self.clan_tag), None)
        return _clan_label(row) if row is not None else self.clan_tag

    def embed(self) -> discord.Embed:
        return library_embed(self.library, clan_name=self.clan_name, color=self.color)

    async def reload(self) -> None:
        self.library = await load_library(self.bot.db, self.guild_id, self.clan_tag)

    async def refresh(self) -> None:
        """Show a change made from another message (a base added, edited or deleted)."""
        await self.reload()
        if self.message is None or self.is_finished():
            return
        try:
            await self.message.edit(embed=self.embed(), view=self)
        except discord.HTTPException:
            pass  # the panel's token ran out; it's out of date until reopened

    async def select_clan(self, interaction: discord.Interaction, clan_tag: str) -> None:
        await require(interaction)
        self.clan_tag = clan_tag
        if self.clan_select is not None:
            self.clan_select.refresh(self.clans, clan_tag)
        await self.reload()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Add base", style=discord.ButtonStyle.success, row=1)
    async def add_base(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        flow = AddBaseFlow(self)
        await interaction.response.send_message(embed=flow.embed(), view=flow, ephemeral=True)
        flow.origin = interaction

    @discord.ui.button(label="Browse", style=discord.ButtonStyle.secondary, row=1)
    async def browse(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open_browser(interaction, "browse")

    @discord.ui.button(label="Post", style=discord.ButtonStyle.secondary, row=1)
    async def post(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open_browser(interaction, "post")

    @discord.ui.button(label="Settings", style=discord.ButtonStyle.secondary, row=1)
    async def settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        if self.clan_tag is None:
            raise ResolveError(NO_CLANS)
        await SettingsView.show(
            interaction,
            self.bot,
            self.guild_id,
            self.clan_tag,
            clan_name=self.clan_name,
            color=self.color,
            panel=self,
        )

    async def _open_browser(self, interaction: discord.Interaction, mode: str) -> None:
        await require(interaction)
        await self.reload()
        if not self.library.bases:
            raise ResolveError(NO_BASES)
        browser = BaseBrowser(self, mode)
        await interaction.response.send_message(embed=browser.embed(), view=browser, ephemeral=True)
        browser.origin = interaction


def swap_label(every: int) -> str:
    return SWAP_LABELS.get(every, f"every {every} rounds")


def delay_label(minutes: int) -> str:
    return plural(minutes // 60, "hour") if minutes % 60 == 0 else plural(minutes, "minute")


def turned_on_text(s: CwlBaseSettings) -> str:
    """What happens next, once a clan's CWL bases are turned on."""
    if s.auto_send:
        then = f"**{delay_label(s.auto_send_after_minutes)}** later they go out by themselves."
    else:
        then = "They go out when a leader presses **Send now**."
    return (
        "CWL bases are **on**. When a round's preparation starts, I post who gets which base in "
        f"<#{s.channel_id}>, for you to change. {then}"
    )


def settings_embed(
    s: CwlBaseSettings, *, clan_name: str, color: discord.Color | None, closed: Sequence[str] = ()
) -> discord.Embed:
    """What the bot does, then a clan's CWL base settings, one line each, and who changed them last and
    when (left out until they're first saved). ``closed``: why the channel takes no posts."""

    def switch(key: str) -> str:  # by the name on its button
        return f"{TOGGLES[key][0]}: **{'on' if getattr(s, key) else 'off'}**"

    channel = f"<#{s.channel_id}>" if s.channel_id else f"**{NOT_SET}**"
    no_effect = []
    if s.only_three_starred and s.swap_every == 0:  # it picks who is swapped on a swap round
        no_effect = [
            f"-# {ICONS['warning']} Only if 3-starred has no effect until a swap schedule is chosen: "
            "with New bases **never**, nobody is swapped."
        ]
    lines = [
        "Before each CWL round I post who gets which base. You can change any of them before they go out.",
        "",
        f"{ICONS['cwl']} {switch('enabled')}",
        f"📨 Delivery: **{DELIVERY_LABELS.get(s.delivery, s.delivery)}**",
        f"💬 Channel: {channel} ({CHANNEL_GETS.get(s.delivery, CHANNEL_GETS['both'])})",
        *closed,
        f"🔄 New bases: **{swap_label(s.swap_every)}**",
        f"{star_icon()} {switch('only_three_starred')}",
        *no_effect,
        f"{ICONS['time']} {switch('auto_send')}{SEP}after **{delay_label(s.auto_send_after_minutes)}**",
        f"🔔 {switch('reminders')}",
        f"♻️ {switch('reuse_when_out')}{SEP}sends a used base again when no fresh one is left",
    ]
    if s.updated_by:  # 0 once the person asked for their data to be deleted
        when = parse_time(s.updated_at)  # stored by SQLite as UTC without an offset
        lines += ["", f"-# Last changed by <@{s.updated_by}>" + (f" {ts(when, 'R')}" if when else "")]
    title = f"CWL base settings{SEP}{escape_markdown(clan_name)}"
    return discord.Embed(title=title[:256], description="\n".join(lines), color=color)


# The settings view's switches, one row of buttons: (label, icon: an ICONS key, "star" or an emoji).
TOGGLES = {
    "enabled": ("CWL bases", "cwl"),
    "only_three_starred": ("Only if 3-starred", "star"),
    "reminders": ("Reminders", "🔔"),
    "auto_send": ("Auto-send", "time"),
    "reuse_when_out": ("Reuse when out", "♻️"),
}
DELIVERY_TEXTS = {
    "dm": "By DM. Closed DMs: pinged in the channel. Not linked: listed there.",
    "channel": "In the channel, pinging each player",
    "both": "By DM and in the channel",
}
CHANNEL_GETS = {
    "dm": "round panels, and the bases of players I can't message",
    "channel": "round panels and everybody's base",
    "both": "round panels and everybody's base",
}
SWAP_CHOICES = (0, 1, 2, 3)
DELAY_CHOICES = (60, 120, 180, 240, 360)  # minutes after a round's preparation starts
SETTING_LABELS = {
    **{key: label for key, (label, _) in TOGGLES.items()},
    "delivery": "Delivery",
    "channel_id": "Channel",
    "swap_every": "New bases",
    "auto_send_after_minutes": "Auto-send delay",
}
NOT_SET = "not set"  # the channel


def _setting_text(key: str, value: Any) -> str:
    """A setting's value as the settings view's reply shows it."""
    if key in TOGGLES:
        return "on" if value else "off"
    if key == "delivery":
        return DELIVERY_LABELS.get(value, value)
    if key == "channel_id":
        return f"<#{value}>" if value else NOT_SET
    if key == "swap_every":
        return swap_label(value)
    return delay_label(value)


async def managed_elsewhere(db, guild_id: int, clan_tag: str) -> bool:
    """Whether another server runs the clan's CWL bases (only one server may)."""
    owner = await cwl_repo.enabled_guild_for(db, clan_tag)
    return owner is not None and owner != guild_id


def _toggle_emoji(icon: str) -> discord.PartialEmoji | str:
    """A switch's icon. "star" is the game's war star (as ``star_icon()``) once it's uploaded; a
    button can't show the plain ★ that stands in for it in text, so until then it's ⭐."""
    if icon == "star":
        emoji = discord.PartialEmoji.from_str(star_icon())
        return emoji if emoji.id else "⭐"
    return discord.PartialEmoji.from_str(_icon(icon))


class _Toggle(discord.ui.Button):
    """One on/off setting: green when on."""

    def __init__(self, key: str) -> None:
        label, icon = TOGGLES[key]
        super().__init__(emoji=_toggle_emoji(icon), row=0)
        self.key = key

    def show(self, on: bool) -> None:
        self.label = f"{TOGGLES[self.key][0]}: {'on' if on else 'off'}"
        self.style = discord.ButtonStyle.success if on else discord.ButtonStyle.secondary

    async def callback(self, interaction: discord.Interaction) -> None:
        view: SettingsView = self.view  # type: ignore[assignment]
        await view.toggle(interaction, self.key)


class SettingsView(PanelView):
    """A clan's CWL base settings, for managers: the switches (``TOGGLES``) and menus for the
    delivery, the channel, how often bases are swapped and the auto-send delay. Every change is
    saved at once and the reply says what changed. Turning it on goes through the same checks as
    anywhere (a channel first; one server per clan). In a server other than the one running the
    clan's bases it offers nothing. ``panel``: the library panel it was opened from, which says whether
    CWL bases are on, and in which channel."""

    def __init__(
        self,
        bot,
        guild_id: int,
        clan_tag: str,
        settings: CwlBaseSettings,
        *,
        clan_name: str,
        color: discord.Color | None,
        panel: LibraryPanel | None = None,
        channel: Any = None,
    ) -> None:
        super().__init__(timeout=900)
        self.bot, self.guild_id, self.clan_tag, self.settings = bot, guild_id, clan_tag, settings
        self.clan_name, self.color, self.panel = clan_name, color, panel
        self.channel = channel  # the one that's set, as far as the bot can see it
        self.closed: dict[int, str] = {}  # the channel, when it takes no posts, and why
        self.toggles = {key: _Toggle(key) for key in TOGGLES}
        self.delivery_select = discord.ui.Select(placeholder="Delivery", row=1)
        self.channel_select = ChannelMenu("Channel or thread for CWL bases", row=2)
        self.swap_select = discord.ui.Select(placeholder="New bases", row=3)
        self.delay_select = discord.ui.Select(placeholder="Auto-send delay", row=4)
        self.delivery_select.callback = self.pick_delivery
        self.channel_select.callback = self.pick_channel
        self.swap_select.callback = self.pick_swap
        self.delay_select.callback = self.pick_delay
        for item in (
            *self.toggles.values(),
            self.delivery_select,
            self.channel_select,
            self.swap_select,
            self.delay_select,
        ):
            self.add_item(item)
        self._draw()

    @classmethod
    async def show(
        cls,
        interaction: discord.Interaction,
        bot,
        guild_id: int,
        clan_tag: str,
        *,
        clan_name: str | None = None,
        color: discord.Color | None = None,
        panel: LibraryPanel | None = None,
    ) -> None:
        """Answer ``interaction`` privately with the clan's settings view (or, when another server
        runs the clan's bases, only that)."""
        from clashhero.cogs._cwl_base_rounds import ALREADY_MANAGED

        db = bot.db
        if await managed_elsewhere(db, guild_id, clan_tag):
            await interaction.response.send_message(embed=fail_embed(ALREADY_MANAGED), ephemeral=True)
            return
        if clan_name is None:
            clan = await db.get_clan_row(clan_tag)
            clan_name = clan["name"] if clan and clan["name"] else clan_tag
        settings = await cwl_repo.get_settings(db, guild_id, clan_tag)
        color = color if color is not None else await guild_color(bot, guild_id)
        rights = await rights_in(bot, filter(None, [settings.channel_id]))
        channel, _ = rights.get(settings.channel_id) or (None, None)
        view = cls(
            bot, guild_id, clan_tag, settings, clan_name=clan_name, color=color, panel=panel, channel=channel
        )
        view.closed = closed_among(rights)
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)
        view.origin = interaction

    def embed(self) -> discord.Embed:
        closed = closed_lines(self.closed, [self.settings.channel_id])
        return settings_embed(self.settings, clan_name=self.clan_name, color=self.color, closed=closed)

    def _draw(self) -> None:
        """Show the settings on the controls."""
        s = self.settings
        for key, button in self.toggles.items():
            button.show(getattr(s, key))
        self.delivery_select.options = [
            discord.SelectOption(
                label=f"Delivery: {label}",
                value=key,
                description=DELIVERY_TEXTS[key],
                default=key == s.delivery,
            )
            for key, label in DELIVERY_LABELS.items()
        ]
        there = self.channel if self.channel is not None and self.channel.id == s.channel_id else None
        self.channel_select.show(there or self.bot.get_channel(s.channel_id))
        self.swap_select.options = [
            discord.SelectOption(
                label=f"New bases: {swap_label(n)}",
                value=str(n),
                description="Everyone keeps their first base" if n == 0 else None,
                default=n == s.swap_every,
            )
            for n in SWAP_CHOICES
        ]
        self.delay_select.options = [
            discord.SelectOption(
                label=f"Auto-send after {delay_label(m)}",
                value=str(m),
                description="After the round's preparation starts",
                default=m == s.auto_send_after_minutes,
            )
            for m in DELAY_CHOICES
        ]

    async def _answer(self, interaction: discord.Interaction, head: discord.Embed) -> None:
        """Show ``head`` above the settings, with the controls redrawn, in place."""
        self._draw()
        embeds = [head, self.embed()]
        if interaction.response.is_done():
            await interaction.edit_original_response(embeds=embeds, view=self)
        else:
            await interaction.response.edit_message(embeds=embeds, view=self)

    async def _refuse_managed(self, interaction: discord.Interaction, text: str) -> None:
        """Another server runs the clan's bases now: nothing more to offer here."""
        self.stop()
        if interaction.response.is_done():
            await interaction.edit_original_response(embeds=[fail_embed(text)], view=None)
        else:
            await interaction.response.edit_message(embeds=[fail_embed(text)], view=None)

    async def _set(self, interaction: discord.Interaction, key: str, value: Any) -> None:
        """Save one setting, as it is now plus this change, and say what changed."""
        from clashhero.cogs._cwl_base_rounds import ALREADY_MANAGED, refresh_clan_panels

        db = self.bot.db
        if await managed_elsewhere(db, self.guild_id, self.clan_tag):
            await self._refuse_managed(interaction, ALREADY_MANAGED)
            return
        current = await cwl_repo.get_settings(db, self.guild_id, self.clan_tag)
        old = getattr(current, key)
        await cwl_repo.save_settings(
            db, self.guild_id, self.clan_tag, replace(current, **{key: value}), interaction.user.id
        )
        self.settings = await cwl_repo.get_settings(db, self.guild_id, self.clan_tag)  # with who saved it
        await self._answer(interaction, ok_embed(self._change_text(key, old, value)))
        if self.panel is not None and key in ("enabled", "channel_id"):
            await self.panel.refresh()
        await refresh_clan_panels(self.bot, self.guild_id, self.clan_tag)

    @staticmethod
    def _change_text(key: str, old: Any, new: Any) -> str:
        what, was, now = SETTING_LABELS[key], _setting_text(key, old), _setting_text(key, new)
        return f"{what}: **{now}** (unchanged)" if old == new else f"{what}: **{was}** → **{now}**"

    async def toggle(self, interaction: discord.Interaction, key: str) -> None:
        await require(interaction)
        current = await cwl_repo.get_settings(self.bot.db, self.guild_id, self.clan_tag)
        on = not getattr(current, key)
        if key == "enabled" and on:
            await self._enable(interaction)
        else:
            await self._set(interaction, key, on)

    async def _enable(self, interaction: discord.Interaction) -> None:
        """Turn it on as ``enable_clan`` does (it drafts a round in preparation now), showing
        its refusal as it is."""
        from clashhero.cogs._cwl_base_rounds import ALREADY_MANAGED, enable_clan

        await interaction.response.defer()  # drafting the round in preparation takes a moment
        refusal = await enable_clan(self.bot, self.guild_id, self.clan_tag, interaction.user.id)
        if refusal == ALREADY_MANAGED:
            await self._refuse_managed(interaction, refusal)
            return
        self.settings = await cwl_repo.get_settings(self.bot.db, self.guild_id, self.clan_tag)
        head = fail_embed(refusal) if refusal else ok_embed(turned_on_text(self.settings))
        await self._answer(interaction, head)
        if self.panel is not None:
            await self.panel.refresh()

    async def pick_delivery(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        await self._set(interaction, "delivery", self.delivery_select.values[0])

    async def pick_swap(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        await self._set(interaction, "swap_every", int(self.swap_select.values[0]))

    async def pick_delay(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        await self._set(interaction, "auto_send_after_minutes", int(self.delay_select.values[0]))

    async def pick_channel(self, interaction: discord.Interaction) -> None:
        """A channel or thread the bot can post base messages in (with their screenshots)."""
        await require(interaction)
        try:
            channel = await picked_channel(interaction.client, self.channel_select.values[0])
            check_can_post(interaction, channel, files=True)
        except ResolveError as e:
            await self._answer(interaction, fail_embed(str(e)))  # the menu shows the saved channel again
            return
        self.channel = channel
        await self._set(interaction, "channel_id", channel.id)


# ------------------------------------------------------------------ adding and editing a base


class AddBaseFlow(PanelView):
    """Adding a base, step one: its Town Hall (a form holds at most five fields), highest first.
    Picking one opens the form."""

    def __init__(self, panel: LibraryPanel) -> None:
        super().__init__(timeout=600)
        self.panel = panel
        have = Counter(b["town_hall"] for b in panel.library.bases)
        top = top_town_hall(panel.bot)
        self.th_select = discord.ui.Select(
            placeholder="Town Hall of the new base",
            options=[
                discord.SelectOption(
                    label=f"Town Hall {th}",
                    value=str(th),
                    description=f"{plural(have[th], 'base')} in the library" if have[th] else None,
                    emoji=th_emoji(th),
                )
                for th in range(top, max(top - MAX_OPTIONS, 0), -1)
            ],
        )
        self.th_select.callback = self.pick
        self.add_item(self.th_select)

    def embed(self) -> discord.Embed:
        return discord.Embed(
            title="Add a base",
            description="Pick its Town Hall, then fill in the form: the screenshot, a name, the "
            "in-game copy link, the CC troops to defend with and any notes.",
            color=self.panel.color,
        )

    async def pick(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        modal = AddBaseModal(int(self.th_select.values[0]), panel=self.panel)
        await interaction.response.send_modal(modal)
        # Put the menu back: Discord sends nothing when the option already showing is picked
        # again, so a form closed unsaved couldn't be reopened for the same Town Hall.
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@dataclass(frozen=True)
class FilledIn:
    """What somebody filled in the base form with."""

    name: str
    link: str
    cc_troops: str
    notes: str
    picture: tuple[str, bytes] | None  # the screenshot, as ``read_image`` gives it


class AddBaseModal(discord.ui.Modal):
    """The base form: screenshot, name, copy link, CC troops and notes. Adding needs the
    screenshot, and the new base is a CWL layout. Editing (``base`` given) starts filled in, keeps
    the screenshot when no new one is uploaded, and updates the card it was opened from. Optional
    fields left empty store nothing. The screenshot is checked like ``/bases add``'s (type and
    size). What's refused can be filled in again: ``again``, the answer that this form was opened from."""

    def __init__(
        self,
        town_hall: int,
        *,
        base: Mapping[str, Any] | None = None,
        panel: LibraryPanel | None = None,
        card: BaseCardView | None = None,
        again: FillInAgain | None = None,
    ) -> None:
        title = f"Edit {base['name']}" if base else f"Add a TH{town_hall} base"
        super().__init__(title=clip(title, 45), timeout=1800)
        self.town_hall, self.base, self.panel, self.card = town_hall, base, panel, card
        self.again = again
        self.picture = again.filled.picture if again else None

        def now(key: str) -> str | None:  # what was typed before, else the base's value when editing
            if again:
                return getattr(again.filled, key)
            return base[key] if base else None

        needed = base is None and self.picture is None
        self.upload = discord.ui.FileUpload(min_values=int(needed), max_values=1, required=needed)
        self.base_name = discord.ui.TextInput(max_length=NAME_MAX, default=now("name"))
        self.link = discord.ui.TextInput(
            required=False,
            max_length=LINK_MAX,
            placeholder="https://link.clashofclans.com/...",
            default=now("link"),
        )
        self.cc_troops = discord.ui.TextInput(
            required=False,
            max_length=CC_TROOPS_MAX,
            placeholder="2 Ice Golems, 2 Witches, Archers",
            default=now("cc_troops"),
        )
        self.notes = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=NOTES_MAX, default=now("notes")
        )
        shot = "PNG, JPEG, WebP or GIF, at most 10 MB"
        if not needed:
            shot = f"Leave empty to keep the {'one you chose' if self.picture else 'current one'}"
        for text, description, item in (
            ("Screenshot", shot, self.upload),
            ("Name", None, self.base_name),
            ("Copy link", "The in-game share link (optional)", self.link),
            ("CC troops", "Clan Castle troops to defend with (optional)", self.cc_troops),
            ("Notes", "Optional", self.notes),
        ):
            self.add_item(discord.ui.Label(text=text, description=description, component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from clashhero.cogs.bases import checked_link, read_image  # that module imports this one

        await require(interaction)
        if self.base is not None and await base_repo.get_base(interaction.client.db, self.base["id"]) is None:
            raise ResolveError(GONE)
        if self.base is None and self.again is None:
            await interaction.response.defer(ephemeral=True, thinking=True)  # the download may be slow
        else:
            await interaction.response.defer()  # updates the card or the answer it was opened from
        if self.upload.values:  # read before anything is refused, to have it for the next try
            self.picture = None
            self.picture = await read_image(self.upload.values[0])
        name = self.base_name.value.strip()
        if not name:
            raise ResolveError("Give the base a name.")
        fields = {
            "name": name,
            "link": checked_link(self.link.value),
            "cc_troops": self.cc_troops.value.strip() or None,
            "notes": self.notes.value.strip() or None,
        }
        await (self._add if self.base is None else self._edit)(interaction, fields)
        if self.again is not None:
            self.again.stop()

    async def _add(self, interaction: discord.Interaction, fields: dict[str, Any]) -> None:
        from clashhero.cogs.bases import save_image

        db = interaction.client.db
        if self.picture is None:
            raise ResolveError("Upload a screenshot of the base.")
        name = fields.pop("name")
        try:
            base_id = await base_repo.add_base(
                db,
                interaction.guild_id,
                name,
                self.town_hall,
                added_by=interaction.user.id,
                type="cwl",
                **fields,
            )
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"A base named **{_md(name)}** already exists.") from e
        await save_image(db, base_id, *self.picture)
        card = await BaseCardView.open(interaction.client, base_id, panel=self.panel)
        ok = ok_embed(
            f"Added base **{_md(name)}** (TH{self.town_hall}). Edit or post it here, "
            "or later from **Browse**."
        )
        await card.show(interaction, above=ok)
        if self.panel is not None:
            await self.panel.refresh()

    async def _edit(self, interaction: discord.Interaction, fields: dict[str, Any]) -> None:
        from clashhero.cogs.bases import refresh_post, save_image

        db = interaction.client.db
        base_id = self.base["id"]
        try:
            await base_repo.update_base(db, base_id, **fields)
        except sqlite3.IntegrityError as e:
            raise ResolveError(f"A base named **{_md(fields['name'])}** already exists.") from e
        if self.picture:
            await save_image(db, base_id, *self.picture)
        await refresh_post(interaction.client, base_id)  # its last post shows the change too
        card = self.card
        if card is None or card.is_finished():
            card = await BaseCardView.open(interaction.client, base_id, panel=self.panel)
        else:
            await card.reload(interaction.client)
        await card.show(interaction)
        if self.panel is not None:
            await self.panel.refresh()

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        if not (isinstance(error, ResolveError) and interaction.response.is_done()):
            await send_error(interaction, error)  # nothing they filled in: they may not, or it's gone
            return
        typed = (i.value for i in (self.base_name, self.link, self.cc_troops, self.notes))
        view = FillInAgain(self, FilledIn(*typed, picture=self.picture))
        refusal = [fail_embed(str(error))]
        if self.card is not None:
            refusal.append(self.card.card)
            self.card.stop()  # or its timeout would grey out the refusal's buttons
        await interaction.edit_original_response(embeds=refusal, view=view)
        view.origin = interaction
        if self.again is not None:
            self.again.stop()


class FillInAgain(PanelView):
    """Below an answer that refuses a base form: **Fill in again** opens it with everything that was
    filled in. That includes the screenshot itself, as Discord may not have the file any more. **Cancel**
    goes back to the card of the base that was to be edited."""

    def __init__(self, form: AddBaseModal, filled: FilledIn) -> None:
        super().__init__(timeout=900)
        self.form, self.filled = form, filled
        if form.base is None:
            self.remove_item(self.cancel)

    @discord.ui.button(label="Fill in again", style=discord.ButtonStyle.primary)
    async def fill_in(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction)
        f = self.form
        modal = AddBaseModal(f.town_hall, base=f.base, panel=f.panel, card=f.card, again=self)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        card = await BaseCardView.open(interaction.client, self.form.base["id"], panel=self.form.panel)
        self.stop()
        await interaction.response.defer()  # the card comes with its screenshot
        await card.show(interaction)


# ------------------------------------------------------------------ browsing and posting bases


class BaseBrowser(PanelView):
    """Pick a Town Hall, then one of its bases (fresh ones first). ``browse`` shows the base's card
    privately, with Edit, Delete and Post; ``post`` asks at once where to post it. The menus are
    put back after each pick, so the browser can be used again."""

    def __init__(self, panel: LibraryPanel, mode: str = "browse") -> None:
        super().__init__(timeout=900)
        self.panel, self.mode = panel, mode
        self.town_hall: int | None = None
        self.th_select = discord.ui.Select(placeholder="Town Hall", options=self._th_options(), row=0)
        self.th_select.callback = self.pick_town_hall
        self.base_select = BaseSelect(row=1)  # shown once a Town Hall is picked
        self.base_select.callback = self.pick_base
        self.add_item(self.th_select)

    def embed(self) -> discord.Embed:
        what = "see, edit or delete it" if self.mode == "browse" else "post it"
        text = f"Pick a Town Hall, then a base to {what}."
        if self.panel.clan_name:
            text += f" Bases fresh for **{escape_markdown(self.panel.clan_name)}** come first."
        title = "Browse bases" if self.mode == "browse" else "Post a base"
        return discord.Embed(title=title, description=text, color=self.panel.color)

    def _th_options(self) -> list[discord.SelectOption]:
        lib = self.panel.library
        options = []
        for th in lib.town_halls()[:MAX_OPTIONS]:
            rows = lib.at(th)
            text = plural(len(rows), "base") + (f"{SEP}{lib.fresh(rows)} fresh" if lib.clan_tag else "")
            options.append(
                discord.SelectOption(
                    label=f"Town Hall {th}",
                    value=str(th),
                    description=text,
                    emoji=th_emoji(th),
                    default=th == self.town_hall,
                )
            )
        return options

    def _base_line(self, base: Mapping[str, Any]) -> str | None:
        """Why the base is or isn't fresh for the panel's clan."""
        lib, clan = self.panel.library, self.panel.clan_name
        if not in_cwl_pool(base):
            return f"A {base['type']} layout: never handed out in CWL"
        if lib.clan_tag is None or clan is None:
            return None
        if lib.is_fresh(base):
            return clip(f"Fresh for {clan}", 100)
        if uses := lib.uses[base["id"]]:
            return clip(f"Used {uses}× by {clan} this season", 100)
        return clip(f"Handed out to {clan} this season", 100)  # its use isn't recorded yet

    async def pick_town_hall(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        await self._offer(interaction, int(self.th_select.values[0]))

    async def _offer(self, interaction: discord.Interaction, th: int, *, turn: bool = False) -> None:
        """Offer the Town Hall's bases (``turn``: the next page of them)."""
        self.town_hall = th
        await self.panel.reload()
        rows = self.panel.library.at(th)
        if not rows:
            raise ResolveError(f"There are no TH{th} bases any more.")
        self.th_select.options = self._th_options()
        options = [
            discord.SelectOption(
                label=clip(b["name"], 100), value=str(b["id"]), description=self._base_line(b)
            )
            for b in rows
        ]
        self.base_select.offer(options, turn=turn)
        if self.base_select not in self.children:
            self.add_item(self.base_select)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def pick_base(self, interaction: discord.Interaction) -> None:
        await require(interaction)
        if self.base_select.turned:
            await self._offer(interaction, self.town_hall, turn=True)
            return
        base_id = int(self.base_select.values[0])
        if self.mode == "post":
            base = await base_repo.get_base(interaction.client.db, base_id)
            if base is None:
                raise ResolveError(GONE)
            picker = PostPicker(base, color=self.panel.color)
            await interaction.response.edit_message(view=self)  # the menu put back
            sent = await interaction.followup.send(embed=picker.embed(), view=picker, ephemeral=True)
            await picker.remember(interaction, sent)
            return
        card = await BaseCardView.open(interaction.client, base_id, panel=self.panel)
        await interaction.response.edit_message(view=self)  # the menu put back
        sent = await interaction.followup.send(
            embeds=[card.card], **card.message_files(), view=card, ephemeral=True
        )
        await card.remember(interaction, sent)


class BaseCardView(PanelView):
    """A base's card, privately, with its copy link, **Edit** (the base form, filled in),
    **Delete** (asks first) and **Post** (pick a channel)."""

    def __init__(
        self, base: Mapping[str, Any], *, panel: LibraryPanel | None, color: discord.Color | None
    ) -> None:
        super().__init__(timeout=900)
        self.base, self.panel, self.color = base, panel, color
        self.image: tuple[str, bytes] | None = None
        self.card = discord.Embed()
        self._copy: discord.ui.Button | None = None

    @classmethod
    async def open(cls, bot, base_id: int, *, panel: LibraryPanel | None = None) -> BaseCardView:
        base = await base_repo.get_base(bot.db, base_id)
        if base is None:
            raise ResolveError(GONE)
        color = panel.color if panel is not None else await guild_color(bot, base["guild_id"])
        view = cls(base, panel=panel, color=color)
        await view.reload(bot)
        return view

    async def reload(self, bot) -> None:
        """Read the base again and redraw the card (the copy button follows its link)."""
        from clashhero.cogs.bases import copy_button, load_image, render_base_card

        base = await base_repo.get_base(bot.db, self.base["id"])
        if base is None:
            raise ResolveError(GONE)
        self.base = base
        self.image = await load_image(bot.db, base["id"])
        clan_tag = self.panel.clan_tag if self.panel is not None else None
        uses = None
        if clan_tag:
            counts = await clan_use_counts(bot.db, base["guild_id"], clan_tag)
            uses = self.panel.clan_name, counts[base["id"]]
        self.card = render_base_card(
            base, self.color, image_name=self.image[0] if self.image else None, clan_uses=uses
        )
        if self._copy is not None:
            self.remove_item(self._copy)
        self._copy = copy_button(base)
        if self._copy is not None:  # first, before Edit, Delete and Post
            items = [self._copy, *self.children]
            self.clear_items()
            for item in items:
                self.add_item(item)

    def attachments(self) -> list[discord.File]:
        from clashhero.cogs.bases import image_file

        file = image_file(self.image)
        return [file] if file is not None else []

    async def show(self, interaction: discord.Interaction, *, above: discord.Embed | None = None) -> None:
        """Put the card (below ``above``) on the message that ``interaction`` deferred."""
        embeds = [self.card] if above is None else [above, self.card]
        await interaction.edit_original_response(embeds=embeds, attachments=self.attachments(), view=self)
        self.origin = interaction

    def message_files(self) -> dict[str, Any]:
        """The screenshot for a new message (``file`` is left out when there's none)."""
        files = self.attachments()
        return {"file": files[0]} if files else {}

    async def _current(self, interaction: discord.Interaction) -> Mapping[str, Any]:
        await require(interaction)
        base = await base_repo.get_base(interaction.client.db, self.base["id"])
        if base is None:
            raise ResolveError(GONE)
        return base

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary)
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        base = await self._current(interaction)
        modal = AddBaseModal(base["town_hall"], base=base, panel=self.panel, card=self)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        question = await delete_question(interaction.client.db, await self._current(interaction))
        confirm = ConfirmDelete(self)
        await interaction.response.edit_message(embeds=[question, self.card], view=confirm)
        confirm.origin = interaction

    @discord.ui.button(label="Post", style=discord.ButtonStyle.secondary)
    async def post(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        base = await self._current(interaction)
        picker = PostPicker(base, color=self.color)
        await interaction.response.send_message(embed=picker.embed(), view=picker, ephemeral=True)
        picker.origin = interaction


async def delete_question(db, base: Mapping[str, Any]) -> discord.Embed:
    """What is asked before a base is deleted: what goes with it and what stays, and who would lose it."""
    text = (
        f"{ICONS['warning']} Delete **{_md(base['name'])}**? Its usage history goes with it, and "
        "this can't be undone."
    )
    if base["channel_id"] and base["message_id"]:
        text += f" Its post in <#{base['channel_id']}> stays."
    if holders := await cwl_repo.open_round_holders(db, base["id"]):
        names = ", ".join(
            f"**{plain_name(h['player_name'], h['player_tag'])}** (round {h['round_no']})" for h in holders
        )
        has = "has" if len(holders) == 1 else "have"
        text += f"\n{names} {has} it in an open CWL round and will lose it."
    return discord.Embed(description=clip(text, 4096), color=FAILURE)


class ConfirmDelete(PanelView):
    """Below ``delete_question``: **Delete** deletes the card's base, **Cancel** goes back to the card."""

    def __init__(self, card: BaseCardView) -> None:
        super().__init__(timeout=300)
        self.card = card

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from clashhero.cogs._cwl_base_rounds import refresh_open_panels

        await require(interaction)
        db = interaction.client.db
        base = await base_repo.get_base(db, self.card.base["id"])
        holders = await cwl_repo.open_round_holders(db, self.card.base["id"])
        if base is not None:
            await base_repo.delete_base(db, base["id"])
        text = f"Deleted base **{_md(self.card.base['name'])}** and its usage history."
        await interaction.response.edit_message(
            embeds=[ok_embed(text) if base is not None else fail_embed(GONE)], view=None, attachments=[]
        )
        self.stop()
        self.card.stop()
        if self.card.panel is not None:
            await self.card.panel.refresh()
        await refresh_open_panels(interaction.client, {h["round_id"] for h in holders})

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(embeds=[self.card.card], view=self.card)
        self.card.origin = interaction


class PostNewBase(PanelView, PostButton):
    """**Post** below the answer to ``/bases add``."""


class PostPicker(PanelView, ChannelPicker):
    """Where to post a base (as ``/bases post``)."""

    def __init__(self, base: Mapping[str, Any], *, color: discord.Color | None) -> None:
        super().__init__(_md(base["name"]), color=color)
        self.base_id = base["id"]

    @classmethod
    async def open(cls, base_id: int, interaction: discord.Interaction) -> PostPicker:
        await require(interaction)
        base = await base_repo.get_base(interaction.client.db, base_id)
        if base is None:
            raise ResolveError(GONE)
        return cls(base, color=await guild_color(interaction.client, interaction.guild_id))

    async def post(self, interaction: discord.Interaction, channel) -> str:
        from clashhero.cogs.bases import load_image, post_base

        db = interaction.client.db
        base = await base_repo.get_base(db, self.base_id)
        if base is None:
            raise ResolveError(GONE)
        check_can_post(interaction, channel, files=await load_image(db, base["id"]) is not None)
        await interaction.response.defer()  # posting uploads the screenshot
        await post_base(interaction.client, base, channel)
        return f"Posted **{_md(base['name'])}** in {channel.mention}."
