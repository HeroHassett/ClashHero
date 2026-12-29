"""Passing players who weren't picked on to the next clan's CWL roster: a page that shows who would go
where, moving them, **Undo**, and doing it by itself after every **Apply lineup**."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import Any

import discord

from clashhero.cogs import _roster_views as views
from clashhero.cogs._base import error_message
from clashhero.cogs._roster_views import Skipped, md_name, names_text, safe_name
from clashhero.cogs._war_embeds import bold_count, plural
from clashhero.repos import roster_pass_on as repo
from clashhero.repos import rosters
from clashhero.services.emojis import EMOJIS
from clashhero.utils.checks import require
from clashhero.utils.fmt import clip, guild_color
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import ICONS, SEP, fail_embed, ok_embed

log = logging.getLogger(__name__)

SETTING = "roster_pass_on"  # the server's setting: pass players on after every Apply lineup
MENU_LIMIT = 25  # options in one menu

Frame = Callable[[discord.Embed], list[discord.Embed]]  # the message an answer is shown in


def alone(embed: discord.Embed) -> list[discord.Embed]:
    return [embed]


def _league(r: repo.NextRoster) -> str:
    return r.league or "league not known"


def _state(r: repo.NextRoster) -> str:
    return "lineup made" if r.done else f"{r.available} available"


def _by_group(members: Iterable[Mapping[str, Any]], places: Mapping[str, Any]) -> list[str]:
    """A line of names for each group they go to, in the roster's order."""
    groups: dict[int, tuple[Any, list[str]]] = {}
    for m in members:
        group = places[m["player_tag"]]
        names = groups.setdefault(group["id"], (group, []))[1]
        names.append(md_name(safe_name(m["name"], m["player_tag"])))
    room = max(60, 1800 // max(1, len(groups)))  # characters of names for each
    return [
        f"**{md_name(g['name'])}** ({len(names)}): {names_text(names, room, bold=False)}"
        for g, names in sorted(groups.values(), key=lambda x: (x[0]["position"], x[0]["id"]))
    ]


class PassOn(views.EphemeralView):
    """Passing on whoever isn't in a roster's lineup, in one private message. ``start`` opens the page,
    ``menu`` picks another roster, ``move`` moves them there, ``undo`` takes that back, and ``always``
    turns doing it after every **Apply lineup** on or off. ``frame``: the message around the answers."""

    def __init__(self, roster_id: int, frame: Frame, color: discord.Color, *, always_on: bool) -> None:
        super().__init__(timeout=600)
        self.roster_id, self.frame, self.color = roster_id, frame, color
        self.shown: list[discord.Embed] = []
        self.src: Any = None
        self.nexts: list[repo.NextRoster] = []
        self.target: repo.NextRoster | None = None
        self.left = 0  # not in the lineup, and free to go
        self.going: list[Any] = []  # of those, whom the other roster's rules allow
        self.places: dict[str, Any] = {}  # where they go, by tag
        self.stay: list[Skipped] = []
        self.moved: dict[str, tuple[Any, int]] = {}  # tag -> (the signup as it was, the group it went to)
        self._always(always_on)
        self._show()

    def _show(self, *items: discord.ui.Item) -> None:
        self.clear_items()
        for item in items:
            self.add_item(item)

    def _always(self, on: bool) -> None:
        self.always_on, self.always.label = on, f"Always after Apply: {'on' if on else 'off'}"

    async def load(self, db, target: int | None = None) -> None:
        """Read who would go where as things are now. ``target``: a roster that was picked; without one
        it's the next in line."""
        self.src = await rosters.get_roster(db, self.roster_id)
        if self.src is None:
            raise ResolveError("That roster no longer exists.")
        self.nexts = await repo.others(db, self.src)
        self.target = next((r for r in self.nexts if r.id == target), None)
        if target is None:
            self.target = repo.next_in_line(self.nexts)
        elif self.target is None:
            raise ResolveError("That roster no longer exists.")
        self.going, locked = await repo.unpicked(db, self.roster_id)
        self.left, self.places, self.stay = len(self.going), {}, []
        if self.target is not None:
            dst = await rosters.get_roster(db, self.target.id)
            blocked = await views.cannot_move(db, self.src, dst, self.going)
            self.going = [m for m in self.going if m["player_tag"] not in blocked]
            self.places = await repo.places(db, self.going, self.target.id)
            if self.going and not self.places:
                raise ResolveError(
                    f"**{md_name(self.target.name)}** has no group that players can choose. "
                    "Add one with `/roster groups create`."
                )
            self.stay += blocked.values()
        for m in locked:
            reason = rosters.Reason(f"locked in {m['group_name'] or 'no group'}", "Locked")
            self.stay.append(Skipped(safe_name(m["name"], m["player_tag"]), m["player_tag"], reason))

    # ------------------------------------------------------------------ what it says

    def _where(self) -> str:
        assert self.target is not None
        icon = EMOJIS.war_league(self.target.league)
        return f"{icon} **{md_name(self.target.name)}**{SEP}{_league(self.target)}".lstrip()

    def _regrouped(self) -> list[str]:
        """A line for every group the other roster doesn't have."""
        assert self.target is not None
        gone = {}
        for m in self.going:
            name, place = m["group_name"], self.places[m["player_tag"]]["name"]
            if name and name.strip().casefold() != place.strip().casefold():
                gone[name] = place
        return [
            f"{ICONS['warning']} **{md_name(self.target.name)}** has no group **{md_name(name)}**. "
            f"Whoever is in it goes to **{md_name(place)}**."
            for name, place in gone.items()
        ]

    def _page(self) -> discord.Embed:
        name = md_name(self.src["name"])
        if not self.left:
            text = (
                f"Everybody on **{name}** is in the lineup, locked or not taking part. Nobody is left over."
            )
            return discord.Embed(description=text, color=self.color)
        weren = "wasn't" if self.left == 1 else "weren't"
        lines = [f"{bold_count(self.left, 'player')} {weren} picked for **{name}**."]
        if self.target is None:
            lines.append("No clan below still needs a lineup. You can pick a roster yourself.")
        elif self.going:
            lines += [f"Pass on to: {self._where()}", "", *_by_group(self.going, self.places)]
            lines += self._regrouped()
        else:
            lines.append(f"Nobody of them can go to {self._where()}.")
        text = views.with_skipped("\n".join(lines), f"Stay on **{name}**:", self.stay)
        text += "\n\n-# **Always after Apply** does this by itself, on every CWL roster of this server."
        return discord.Embed(description=text, color=self.color)

    def _controls(self) -> list[discord.ui.Item]:
        """The page's controls: the menu only where there's something to pick."""
        if not self.left:
            return [self.always]
        items: list[discord.ui.Item] = []
        if len(self.nexts) > 1 or self.target is None:
            self.menu.options = [
                discord.SelectOption(
                    label=clip(r.name, 100),
                    value=str(r.id),
                    description=clip(f"{_league(r)}{SEP}{_state(r)}", 100),
                    emoji=EMOJIS.war_league(r.league) or None,
                    default=self.target is not None and r.id == self.target.id,
                )
                for r in self.nexts[:MENU_LIMIT]
            ]
            items.append(self.menu)
        if self.target is not None and self.going:
            self.move.label = f"Move {plural(len(self.going), 'player')}"
            items.append(self.move)
        return [*items, self.always]

    async def answer(self, interaction: discord.Interaction, embed: discord.Embed, *items) -> None:
        """Show ``embed`` with these controls, in the message a deferred press was made on."""
        self._show(*items)
        self.shown = self.frame(embed)
        await interaction.edit_original_response(embeds=self.shown, view=self)

    async def open(self, interaction: discord.Interaction, target: int | None = None) -> None:
        await self.load(interaction.client.db, target)
        await self.answer(interaction, self._page(), *self._controls())

    # ------------------------------------------------------------------ moving

    async def pass_on(self, interaction: discord.Interaction) -> str:
        """Move whoever is on the page and still isn't picked; what that did. Raises when the roster is
        gone."""
        assert self.target is not None
        bot = interaction.client
        named = {m["player_tag"] for m in self.going}
        await self.load(bot.db, self.target.id)
        self.going = [m for m in self.going if m["player_tag"] in named]
        dst = await rosters.get_roster(bot.db, self.target.id)
        by_group: dict[int, list[str]] = {}
        for m in self.going:
            by_group.setdefault(self.places[m["player_tag"]]["id"], []).append(m["player_tag"])
        moved, errors = set(), [*self.stay]  # the page may never have been shown
        for gid, tags in by_group.items():
            res = await views.move_members(
                bot,
                interaction.guild,
                self.src,
                dst,
                tags,
                actor=interaction.user,
                group_id=gid,
                by_manager=False,
            )
            moved.update(res.tags)
            errors += res.errors
        gone = [m for m in self.going if m["player_tag"] in moved]
        self.moved = {m["player_tag"]: (m, self.places[m["player_tag"]]["id"]) for m in gone}
        if not gone:
            return views.with_skipped(f"Nobody was moved to {self._where()}.", "Not moved:", errors)
        lines = [f"Moved {bold_count(len(gone), 'player')} to {self._where()}", *_by_group(gone, self.places)]
        text = views.with_skipped("\n".join(lines), "Not moved:", errors)
        return f"{text}\n\n-# Next: `/roster suggest` for **{md_name(dst['name'])}**."

    async def take_back(self, interaction: discord.Interaction) -> discord.Embed:
        """Move them back to the groups they were in. Whoever was picked, locked or answered anew on the
        other roster stays there."""
        bot, db = interaction.client, interaction.client.db
        src = await rosters.get_roster(db, self.roster_id)
        dst = await rosters.get_roster(db, self.target.id) if self.target else None
        if src is None or dst is None:
            raise ResolveError("That roster no longer exists.")
        there = {m["player_tag"]: m for m in await rosters.list_members(db, dst["id"])}
        groups = {g["id"] for g in await rosters.list_groups(db, src["id"])}
        homes = await repo.places(db, [m for m, _ in self.moved.values()], src["id"])  # if theirs is gone
        back: dict[int | None, list[str]] = {}
        errors: list[str] = []
        for tag, (was, put_in) in self.moved.items():
            m = there.get(tag)
            if m is not None and (m["locked"] or m["group_id"] != put_in):
                reason = rosters.Reason(f"in {m['group_name'] or 'no group'} on {dst['name']} now")
                errors.append(Skipped(safe_name(was["name"], tag), tag, reason))
                continue
            home = (
                was["group_id"] if was["group_id"] in groups else homes[tag]["id"] if tag in homes else None
            )
            back.setdefault(home, []).append(tag)
        n = 0
        for gid, tags in back.items():
            res = await views.move_members(
                bot, interaction.guild, dst, src, tags, actor=interaction.user, group_id=gid, by_manager=False
            )
            n += len(res.moved)
            errors += res.errors
        name = md_name(src["name"])
        if not n:
            return fail_embed(
                views.with_skipped(f"Nobody was moved back to **{name}**.", "Not moved:", errors)
            )
        text = f"Moved {bold_count(n, 'player')} back to **{name}**."
        return ok_embed(views.with_skipped(text, "Not moved:", errors))

    # ------------------------------------------------------------------ its controls

    async def _press(self, interaction: discord.Interaction, work: Callable[[], Any]) -> None:
        await require(interaction, "roster")

        async def deferred() -> None:
            await interaction.response.defer()
            await work()

        await self.once(interaction, deferred)

    @discord.ui.select(placeholder="Another roster", row=0)
    async def menu(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        await self._press(interaction, partial(self.open, interaction, int(select.values[0])))

    @discord.ui.button(label="Pass on players", style=discord.ButtonStyle.primary, row=1)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._press(interaction, partial(self.open, interaction))

    @discord.ui.button(label="Move players", style=discord.ButtonStyle.success, row=1)
    async def move(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._press(interaction, partial(self._move, interaction))

    async def _move(self, interaction: discord.Interaction) -> None:
        text = await self.pass_on(interaction)
        if self.moved:
            await self.answer(interaction, ok_embed(text), self.undo, self.always)
        else:
            await self.answer(interaction, fail_embed(text), self.always)

    @discord.ui.button(label="Undo", style=discord.ButtonStyle.secondary, row=1)
    async def undo(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._press(interaction, partial(self._undo, interaction))

    async def _undo(self, interaction: discord.Interaction) -> None:
        embed = await self.take_back(interaction)
        going, _ = await repo.unpicked(interaction.client.db, self.roster_id)
        self.offer(len(going))
        await self.answer(interaction, embed, *([self.start] if going else []), self.always)

    @discord.ui.button(label="Always after Apply", style=discord.ButtonStyle.secondary, row=1)
    async def always(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await require(interaction, "roster")
        on = not self.always_on
        await interaction.client.db.set_guild_setting(interaction.guild_id, SETTING, int(on))
        self._always(on)
        await interaction.response.edit_message(embeds=self.shown, view=self)

    def offer(self, players: int) -> None:
        """Have the button that opens the page say how many it's about."""
        self.start.label = f"Pass on {plural(players, 'player')}"


async def _new(interaction: discord.Interaction, roster_id: int, frame: Frame) -> PassOn:
    settings = await interaction.client.db.get_guild_settings(interaction.guild_id)
    color = await guild_color(interaction.client, interaction.guild_id)
    return PassOn(roster_id, frame, color, always_on=bool(settings[SETTING]))


async def open_page(interaction: discord.Interaction, roster, target: Any = None) -> None:
    """Answer a deferred ``/roster manage passon``. ``target``: the roster that was asked for."""
    db, name = interaction.client.db, md_name(roster["name"])
    if roster["category"] != "cwl":
        raise ResolveError(f"Only CWL rosters pass players on, and **{name}** isn't one.")
    if target is not None and target["category"] != "cwl":
        raise ResolveError(f"**{md_name(target['name'])}** isn't a CWL roster.")
    if target is not None and target["id"] == roster["id"]:
        raise ResolveError("Pick another roster than the one they're on.")
    confirmed, _ = await rosters.find_suggestion_groups(db, roster["id"])
    members = await rosters.list_members(db, roster["id"])
    if confirmed is None or not any(m["group_id"] == confirmed for m in members):
        raise ResolveError(
            f"Nobody is in the lineup of **{name}** yet. Make it first, for example with `/roster suggest`."
        )
    if not await repo.others(db, roster):
        raise ResolveError("There's no other CWL roster on this server. Create one with `/roster create`.")
    view = await _new(interaction, roster["id"], alone)
    await view.open(interaction, target["id"] if target is not None else None)
    view.origin = interaction


async def offered(interaction: discord.Interaction, roster, frame: Frame) -> PassOn | None:
    """The button for passing on whoever isn't in the lineup that was just made. None when nobody is left
    over or there's nowhere to go."""
    db = interaction.client.db
    if roster["category"] != "cwl":
        return None
    going, _ = await repo.unpicked(db, roster["id"])
    if not going or not await repo.others(db, roster):
        return None
    view = await _new(interaction, roster["id"], frame)
    view.offer(len(going))
    view._show(view.start)
    return view


async def announcement(db, roster) -> str:
    """For the question before a lineup is applied: that the others are then passed on by themselves."""
    if roster["category"] != "cwl" or not (await db.get_guild_settings(roster["guild_id"]))[SETTING]:
        return ""
    target = repo.next_in_line(await repo.others(db, roster))
    if target is None:
        return ""
    return f"\n\nWhoever isn't picked then goes on to **{md_name(target.name)}** (always after Apply)."


async def after_apply(interaction, roster, result: discord.Embed, frame: Frame) -> PassOn | None:
    """What stands below an applied lineup: the button for passing the others on. Where the server has
    that done by itself it's done here, ``result`` says what happened, and the button is **Undo**. A
    failure is only said there: the lineup is applied."""
    try:
        view = await offered(interaction, roster, frame)
        if view is None or not view.always_on:
            return view
        await view.load(interaction.client.db)
        if view.target is None:
            below = f"There's no CWL roster below **{md_name(roster['name'])}** that still needs a lineup"
            result.description += f"\n\n{bold_count(view.left, 'player')} left over. {below}."
        else:
            result.description += f"\n\n{await view.pass_on(interaction)}"
        view._show(view.undo if view.moved else view.start, view.always)
        view.shown = frame(result)
        return view
    except Exception as e:
        text = error_message(e)
        if text is None:
            log.exception("Passing players on after Apply lineup failed")
            text = "something went wrong. It's been logged."
        result.description += f"\n\n{ICONS['warning']} The others weren't passed on: {text}"
        return None
