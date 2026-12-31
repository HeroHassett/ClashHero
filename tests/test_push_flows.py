"""Push events from setup to payout against a real (in-memory) database with fake Discord objects:
the form and its preview, the posts that keep themselves up to date, the leaders' decisions, posting
the winners, and the CWL check."""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import discord
import pytest
from test_roster_flows import (
    FakeBot,
    FakeChannel,
    FakeFollowup,
    FakeGuild,
    FakeInteraction,
    FakeMember,
    FakeMessage,
)

from clashhero.cogs import _base
from clashhero.cogs import _push_embeds as posts
from clashhero.cogs import _push_views as views
from clashhero.cogs import push_events as cog_mod
from clashhero.repos import push_events as repo
from clashhero.repos.push_rules import resets
from clashhero.repos.push_text import read_prizes
from clashhero.utils import checks
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.fmt import player_link, ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import game_season, legend_day_id

LEADER, PLAYER = 9, 5  # Discord users
CLAN = "#CLAN"
POST, LEADERS = 100, 200  # channels
SEASON = game_season(datetime(2026, 12, 10, tzinfo=UTC))  # Nov 30 – Dec 28, 2026
MID = datetime(2026, 12, 24, 6, tzinfo=UTC)  # an hour after a reset
OVER = SEASON.end + timedelta(hours=3)
FINAL = "v2-2026-12-21T05:00:00Z"  # the API's id of the season's final ranking
PRIZES = "1st $50\n2nd $40\n3rd $30"
RANKS = "Top 250 $20\nTop 1000 $10"
# tag: (name, rank, trophies) in the nightly ranking; None: not in Legend I
MEMBERS = {
    "#PQ0": ("Alice", 219, 5414),
    "#PQ2": ("Bob", 551, 5333),
    "#PQ8": ("Cara", 1367, 5244),
    "#PQ9": ("Dan", None, 3100),
}


# ------------------------------------------------------------------ fakes


def _forbidden():
    return discord.Forbidden(NS(status=403, reason="Forbidden"), "missing access")


class Channel(FakeChannel):
    """A server channel: what the bot (and everyone) may do there, and whether Discord refuses."""

    def __init__(self, cid, *, private=False):
        super().__init__(cid)
        self.private, self.down = private, False

    def permissions_for(self, who):
        if who == "everyone" and self.private:
            return discord.Permissions.none()
        return discord.Permissions.none() if self.down else discord.Permissions.all()

    async def send(self, content=None, **kw):
        if self.down:
            raise _forbidden()
        message = await super().send(content, **kw)
        del self.messages[message.id]
        message.id += self.id * 1000  # as on Discord, no two channels share an id
        self.messages[message.id] = message
        return message


class Guild(FakeGuild):
    me, default_role = NS(id=999), "everyone"


class Followup(FakeFollowup):
    """Keeps the messages it sent: those of a private page are edited later."""

    def __init__(self):
        super().__init__()
        self.messages = []

    async def send(self, content=None, **kw):
        await super().send(content, **kw)
        self.messages.append(FakeMessage(None, len(self.messages)))
        return self.messages[-1]


class ThreadMessage(FakeMessage):
    """Can't be edited while its thread is archived, nor deleted while that's locked too."""

    def _refuse(self):
        e = discord.HTTPException(NS(status=400, reason="Bad Request"), "Thread is archived")
        e.code = 50083
        raise e

    async def edit(self, **kw):
        if self.channel.archived:
            self._refuse()
        await super().edit(**kw)

    async def delete(self):
        if self.channel.archived and self.channel.locked:
            self._refuse()
        await super().delete()


class Thread(Channel, discord.Thread):
    """A thread as Discord treats it. After some quiet days it's archived: the bot no longer knows it,
    and nothing in it can be changed until it's opened again, which a new message does by itself."""

    mention = None  # set for each, as for the other channels
    message_type = ThreadMessage

    def __init__(self, cid, *, private=False, parent_private=False):
        super().__init__(cid, private=private)
        self.parent_private = parent_private
        self.archived = self.locked = self.hidden = False
        self.opened = 0

    def is_private(self):
        return self.private

    def permissions_for(self, who):  # those of the channel it's in
        if who == "everyone" and self.parent_private:
            return discord.Permissions.none()
        perms = discord.Permissions.none() if self.down else discord.Permissions.all()
        perms.manage_threads = False
        return perms

    async def edit(self, *, archived):
        assert archived is False
        if self.locked:
            raise _forbidden()
        self.archived, self.opened = False, self.opened + 1
        return self

    async def send(self, content=None, **kw):
        if self.locked:
            raise _forbidden()
        self.archived = False
        return await super().send(content, **kw)


class Bot(FakeBot):
    def get_channel(self, cid):
        known = super().get_channel(cid)
        return None if getattr(known, "archived", False) or getattr(known, "hidden", False) else known

    async def fetch_channel(self, cid):
        found = self.channels.get(cid)
        if found is None:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "unknown channel")
        if getattr(found, "hidden", False):
            raise _forbidden()
        return found


class World:
    """One server that tracks one clan, at a time the test sets."""

    def __init__(self, db, monkeypatch):
        self.db, self.monkeypatch = db, monkeypatch
        self.post, self.leaders = Channel(POST), Channel(LEADERS, private=True)
        self.bot = Bot(db, [self.post, self.leaders])
        self.cog = cog_mod.PushEvents(self.bot)
        self.leaders_only = False  # events are set up without a public channel
        self.at(MID)

    def at(self, now):
        self.now = now
        self.monkeypatch.setattr(views, "_now", lambda: now)

    async def read_clan(self, members=None, at=None):
        """The clan as the collector stores it: its member list and when it was read."""
        members = MEMBERS if members is None else members
        listed = {
            tag: {
                "tag": tag,
                "name": name,
                "role": "member",
                "town_hall": 17,
                "trophies": trophies,
                "league": "Legend League I" if rank else "Titan League I",
                "donations": 0,
                "received": 0,
                "exp_level": 200,
                "builder_trophies": 0,
            }
            for tag, (name, rank, trophies) in members.items()
        }
        data = {
            "tag": CLAN,
            "name": "Test Clan",
            "level": 20,
            "war_league": None,
            "capital_league": None,
            "capital_hall": None,
            "members": listed,
            "settings": {},
        }
        await self.db.save_snapshot(f"clan:{CLAN}", data, (at or self.now).isoformat())

    async def nightly(self, reset, members=None):
        """The bot's own ranking, read just before ``reset``."""
        for tag, (_, rank, trophies) in (members or MEMBERS).items():
            if rank:
                await self.db.execute(
                    "INSERT OR REPLACE INTO legend_day_full_ranks (player_tag, legend_day, rank, trophies) "
                    "VALUES (?, ?, ?, ?)",
                    (tag, legend_day_id(reset - timedelta(seconds=1)), rank, trophies),
                )

    async def final(self, members=None):
        """The game's official final ranking of the season."""
        await self.db.execute("DELETE FROM season_finishes")
        for tag, (_, rank, trophies) in (members or MEMBERS).items():
            if rank:
                await self.db.execute(
                    "INSERT INTO season_finishes (season_id, player_tag, rank, trophies) VALUES (?, ?, ?, ?)",
                    (FINAL, tag, rank, trophies),
                )

    async def end_season(self, **kw):
        """Three hours after the season's last reset, with its final ranking stored."""
        self.at(OVER)
        await self.read_clan(**kw)
        await self.nightly(SEASON.end)
        await self.final()

    async def tick(self, now=None):
        """One pass of the five-minute loop."""
        if now is not None:
            self.at(now)
        await self.cog.run(self.now)

    def act(self, user=LEADER, guild=None, **options):
        it = FakeInteraction(self.bot, user, guild=guild or Guild(), namespace=NS(**options))
        it.followup = Followup()

        async def send_modal(modal):
            it.response.calls.append(("modal", None, {"modal": modal}))

        it.response.send_modal = send_modal
        return it

    async def run(self, command, *args, user=LEADER, guild=None, **options):
        """Run ``/pushevent <command>`` and return its interaction."""
        it = self.act(user, guild)
        await getattr(self.cog, command).callback(self.cog, it, *args, **options)
        return it

    async def form(self, **options):
        channels = () if self.leaders_only else (self.post,)
        it = await self.run("create", self.leaders, *channels, **options)
        return it.response.last("modal")["modal"]

    async def preview(self, **typed):
        """The preview after the form was filled in: (its interaction, its view)."""
        form = await self.form()
        it = await self.submit(form, **{"clan_prizes": PRIZES, "rank_prizes": RANKS, **typed})
        return it, it.original_edits[-1]["view"]

    async def submit(self, form, *, message=None, **typed):
        """Send the form. ``message``: it was opened from a button on one."""
        for name, text in typed.items():
            getattr(form, name)._value = text
        it = self.act()
        it.message = message
        await form.on_submit(it)
        return it

    async def create(self, **typed):
        """A saved event with its standings posted; returns its id."""
        _, view = await self.preview(**typed)
        await self.press(view, "Post it")
        return (await repo.list_events(self.db, 1))[0].id

    async def press(self, view, label, user=LEADER):
        it = self.act(user)
        await button(view, label).callback(it)
        return it

    async def event(self, eid):
        return await repo.get_event(self.db, 1, eid)


def button(view, label):
    return next(b for b in view.children if b.label == label)


def said(it):
    """Everything an interaction showed the leader."""
    shown = [kw for _, _, kw in it.response.calls] + [kw for _, kw in it.followup.sent] + it.original_edits
    return "\n".join(text(e) for kw in shown for e in embeds(kw))


def embeds(kw):
    return [e for e in [kw.get("embed"), *(kw.get("embeds") or [])] if e]


def text(e):
    """What an embed says, without the links to the players' profiles behind their names."""
    parts = (e.title, e.description, *(x for f in e.fields for x in (f.name, f.value)))
    profile = r"\[([^]]+)\]\(https://link\.clashofclans\.com/\?action=OpenPlayerProfile&tag=\w+\)"
    return re.sub(profile, r"\1", "\n".join(x for x in parts if x))


def last_view(it):
    shown = [kw for _, kw in it.followup.sent] + it.original_edits
    return next(kw["view"] for kw in reversed(shown) if kw.get("view") is not None)


def shows(message):
    """What a posted message shows now."""
    return "\n".join(text(e) for e in embeds(message.edits[-1])) if message.edits else None


@pytest.fixture
async def world(db, monkeypatch):
    async def managers(interaction, scope="bot"):
        return interaction.user.id == LEADER

    monkeypatch.setattr(checks, "has_permission", managers)
    w = World(db, monkeypatch)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Test Clan', 'x')", (CLAN,))
    await db.add_guild_clan(1, CLAN)
    await db.execute("UPDATE guild_clans SET added_at = '2026-11-01 00:00:00'")
    for tag, (name, rank, trophies) in MEMBERS.items():
        league = "Legend League I" if rank else "Titan League I"
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, clan_tag, trophies, league, updated_at) "
            "VALUES (?, ?, 17, ?, ?, ?, 'x')",
            (tag, name, CLAN, trophies, league),
        )
    await w.read_clan()
    for reset in resets(SEASON):
        if reset < MID:
            await w.nightly(reset)
    return w


# ------------------------------------------------------------------ setting one up


async def test_create_opens_a_form_filled_in_with_the_clans_members(world):
    form = await world.form()
    assert form.players.default.split("\n") == ["#PQ0 Alice", "#PQ2 Bob", "#PQ8 Cara", "#PQ9 Dan"]
    assert form.days.default == "14" and len(form.children) == 5
    assert form.title == "Push event · Nov 30 – Dec 28, 2026"


async def _moved(world, tag, kind, at):
    await world.db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, ?, ?, ?)",
        (CLAN, tag, kind, at.isoformat()),
    )


async def _left(world, tag, name, league="Legend League I"):
    """Someone who left the clan half an hour ago, after the last daily reset."""
    await world.db.execute(
        "INSERT INTO players (player_tag, name, league, updated_at) VALUES (?, ?, ?, 'x')",
        (tag, name, league),
    )
    await _moved(world, tag, "leave", world.now - timedelta(minutes=30))


async def test_the_form_starts_with_who_just_left_too_and_the_preview_says_so(world):
    await _left(world, "#PYL", "Eve")
    form = await world.form()
    assert form.players.default.split("\n")[3:] == ["#PQ9 Dan", "#PYL Eve"]
    shown = said(await world.submit(form, clan_prizes=PRIZES, players=form.players.default))
    assert "Not in the clan now: **Eve**." in shown
    assert "still count" not in shown and "not on the list" not in shown


async def test_the_form_can_start_with_legend_one_players_only(world):
    await _left(world, "#PYL", "Eve")
    await _left(world, "#PYQ", "Finn", "Legend League II")
    names = {c.name: c.value for c in world.cog.create._params["players"].choices}
    assert list(names) == ["Everyone in the clan", "Legend I only"]
    form = await world.form(players=names["Legend I only"])
    assert form.players.default.split("\n") == ["#PQ0 Alice", "#PQ2 Bob", "#PQ8 Cara", "#PYL Eve"]
    everyone = await world.form(players=names["Everyone in the clan"])
    assert everyone.players.default == (await world.form()).players.default
    assert "Dan" in everyone.players.default and "Finn" in everyone.players.default


async def test_who_dropped_out_of_legend_one_isnt_missing_from_the_list(world):
    """The leagues change on Mondays. Until the next reset, the last ranking still has them."""
    await world.read_clan({**MEMBERS, "#PQ8": ("Cara", None, 5000)})
    await world.db.execute("UPDATE players SET league = 'Titan League I' WHERE player_tag = '#PQ8'")
    form = await world.form(players="legend")
    assert form.players.default.split("\n") == ["#PQ0 Alice", "#PQ2 Bob"]
    it = await world.submit(form, clan_prizes=PRIZES, players=form.players.default)
    assert "not on the list" not in said(it)
    it = await world.submit(await world.form(), clan_prizes=PRIZES, players="Alice")
    assert "In the clan and in Legend I, but not on the list: **Bob** (would be 2nd)." in said(it)


async def test_picking_who_the_list_starts_with_keeps_the_rest_of_a_draft(world):
    await world.preview(clan_prizes="1st $88", players="Dan")
    assert (await world.form()).players.default == "Dan"
    form = await world.form(players="legend")
    assert form.clan_prizes.default == "1st $88"
    assert form.players.default.split("\n") == ["#PQ0 Alice", "#PQ2 Bob", "#PQ8 Cara"]
    assert (await world.form(players="everyone")).players.default.endswith("\n#PQ9 Dan")


async def test_the_same_pick_again_brings_back_the_list_as_it_was_corrected(world):
    """A leader whose preview is gone runs the same command again."""
    it = await world.submit(await world.form(players="legend"), clan_prizes="1st $88", players="Alice")
    again = await world.form(players="legend")
    assert (again.clan_prizes.default, again.players.default) == ("1st $88", "Alice")
    opened = await world.press(last_view(it), "Edit")
    form = opened.response.last("modal")["modal"]
    await world.submit(form, clan_prizes=PRIZES, players="Alice\nBob", message=True)
    for pick, lines in (("legend", 2), (None, 2), ("everyone", 4)):  # the last one is another list
        assert len((await world.form(players=pick)).players.default.split("\n")) == lines


async def test_the_form_for_another_season_starts_with_who_matters_for_it(world):
    await _left(world, "#PYL", "Eve")
    assert "Eve" in (await world.form(season="next")).players.default
    await world.end_season()
    # Bob and Cara left since, Dan moved up on the Monday, and Finn came after the end.
    now_there = {"#PQ0": MEMBERS["#PQ0"], "#PQ9": ("Dan", 900, 5000), "#PQV": ("Finn", 901, 5000)}
    await world.read_clan(now_there)
    for tag, kind in (("#PQ2", "leave"), ("#PQ8", "leave"), ("#PQV", "join")):
        await _moved(world, tag, kind, SEASON.end + timedelta(hours=1))
    for pick, there in ((None, ["Alice", "Dan", "Bob", "Cara"]), ("legend", ["Alice", "Bob", "Cara"])):
        lines = (await world.form(season="last", players=pick)).players.default.split("\n")
        assert [line.split()[1] for line in lines] == there


async def test_a_pick_that_finds_nobody_is_an_answer_and_not_an_empty_form(world):
    await world.preview(clan_prizes="1st $88", players="Dan")
    await world.read_clan({"#PQ9": MEMBERS["#PQ9"]})
    none = r"no Legend I players in \*\*Test Clan\*\*{}\. Pick \*\*Everyone in the clan\*\* in `players`"
    with pytest.raises(ResolveError, match=none.format("")):
        await world.form(players="legend")
    assert (await world.form(players="everyone")).players.default == "#PQ9 Dan"
    await world.db.execute("DELETE FROM snapshot_cache")
    for pick in ("legend", "everyone"):
        with pytest.raises(ResolveError, match=r"haven't read the members of \*\*Test Clan\*\* yet"):
            await world.form(players=pick)
    assert (await world.form()).players.default == "Dan"  # still as it was typed
    assert not (await world.form(season="next")).players.default  # tags can still be pasted
    await world.end_season(members={"#PQ9": MEMBERS["#PQ9"]})
    with pytest.raises(ResolveError, match=none.format(" when that season ended")):
        await world.form(season="last", players="legend")


async def test_the_form_never_starts_with_more_players_than_an_event_can_have(world):
    alphabet = "0289PYLQGRJCUV"
    tags = [f"#P{a}{b}0" for a in alphabet for b in alphabet[:6]]  # 84
    await world.read_clan({tag: (f"Member {n}", 500 + n, 5000) for n, tag in enumerate(tags[:50])})
    for n, tag in enumerate(tags[50:]):
        await _left(world, tag, f"Gone {n}")
    lines = (await world.form()).players.default.split("\n")
    assert len(lines) == 75 and [line.split()[0] for line in lines[:50]] == tags[:50]


async def test_the_form_opens_while_the_bot_is_storing_a_ranking(world):
    """Discord only waits three seconds for a form."""
    storing, stored = asyncio.Event(), asyncio.Event()

    async def store():
        async with world.db.batch():
            storing.set()
            await stored.wait()

    task = asyncio.create_task(store())
    await storing.wait()
    try:
        assert await asyncio.wait_for(world.form(players="legend"), 5)
    finally:
        stored.set()
        await task


async def test_the_form_shows_how_to_write_prizes_and_that_a_preview_comes_next(world):
    form = await world.form()
    places = read_prizes(form.clan_prizes.placeholder, ranks=False)
    ranks = read_prizes(form.rank_prizes.placeholder, ranks=True)
    assert places.brackets and ranks.brackets and not (places.problems or ranks.problems)
    assert any(b.last > b.first for b in places.brackets)  # one prize for several places
    assert any(part.text for b in places.brackets for part in b.prize)  # and one that isn't money
    players = next(label for label in form.children if label.component is form.players)
    assert players.description.startswith("One tag per line is enough.")
    assert all(re.fullmatch(r"#[0289PYLQGRJCUV]+", line) for line in form.players.placeholder.split("\n"))
    assert form.children[-1].description.endswith("A preview comes next.")
    assert all(len(label.description) <= 100 for label in form.children)


async def test_the_forms_name_the_season_and_fit_discord(world):
    """With two events open, a leader has to see which one they're changing."""
    event = (await world.form(season="next")).event
    edit = views.PushForm(views.replace(event, id=1), views.FormText())
    assert edit.title == "Edit push event · Dec 28 – Jan 25, 2027" and len(edit.title) <= 45


async def test_create_refuses_channels_the_bot_cant_post_in(world):
    world.leaders.down = True
    with pytest.raises(ResolveError, match="<#200>"):
        await world.form()


async def test_create_refuses_a_second_event_for_the_same_clan_and_season(world):
    await world.create()
    with pytest.raises(ResolveError, match="already"):
        await world.form()
    assert await world.form(season="next")  # another season is fine


async def test_seasons_can_be_picked_by_word_or_date(world):
    assert (await world.form(season="last")).event.season.id == "2026-11-02"
    assert (await world.form(season="2026-12-28")).event.season.id == "2026-12-28"
    for bad in ("soon", "2026-06-01", "2027-06-01"):
        with pytest.raises(ResolveError, match="season"):
            await world.form(season=bad)


async def test_a_filled_in_form_shows_a_private_preview_and_stores_nothing(world):
    it, view = await world.preview()
    assert it.response.calls[0] == ("defer", None, {"ephemeral": True, "thinking": True})
    assert [b.label for b in view.children] == ["Post it", "Edit", "Cancel"]
    assert not button(view, "Post it").disabled
    shown = said(it)
    assert "Alice" in shown and "$70" in shown  # $50 for 1st + $20 for the Top 250
    assert "**$150** to 3 players" in shown  # 70 + 50 + 30
    assert await repo.list_events(world.db, 1) == [] and world.post.sent == []


async def test_what_cant_be_read_has_to_be_fixed_first_and_isnt_lost(world):
    it, view = await world.preview(clan_prizes="1st $50\n2nd 40", days="many")
    assert "2nd 40" in said(it) and "0 to 28" in said(it)
    assert button(view, "Post it").disabled
    # Edit opens the form again with what was typed, right on the same message.
    form = (await world.press(view, "Edit")).response.last("modal")["modal"]
    assert form.clan_prizes.default == "1st $50\n2nd 40" and form.days.default == "many"
    # So does running the command again.
    assert (await world.form()).clan_prizes.default == "1st $50\n2nd 40"
    again = world.act()
    again.message = NS(id=1)  # opened from the preview's button
    form.clan_prizes._value, form.days._value = PRIZES, "14"
    form.rank_prizes._value, form.players._value, form.note._value = RANKS, "Alice", ""
    await form.on_submit(again)
    assert again.response.calls[0] == ("defer", None, {})  # updates the preview in place
    assert not button(again.original_edits[-1]["view"], "Post it").disabled


async def test_an_event_needs_a_prize_and_a_player_and_not_too_many(world):
    it, view = await world.preview(clan_prizes=" ", rank_prizes="", players="")
    assert button(view, "Post it").disabled
    assert "at least one prize" in said(it) and "at least one player" in said(it)
    alphabet = "0289PYLQGRJCUV"
    many = "\n".join(f"#P{a}{b}0" for a in alphabet for b in alphabet[:6])  # 84
    world.bot.coc.get_player = lambda tag: _answer(NS(name=tag))
    it, view = await world.preview(players=many)
    assert "75" in said(it) and button(view, "Post it").disabled


async def _answer(value):
    return value


async def test_players_the_bot_doesnt_know_are_looked_up(world):
    async def get_player(tag):
        if tag == "#PYL":
            return NS(name="Newbie")
        raise coc.NotFound()

    world.bot.coc.get_player = get_player
    it, view = await world.preview(players="Alice\n#PYL")
    assert "Newbie" in said(it) and not button(view, "Post it").disabled
    it, view = await world.preview(players="Alice\n#PYY")
    assert "`#PYY`" in said(it) and button(view, "Post it").disabled


async def test_an_api_outage_isnt_mistaken_for_an_unknown_player(world):
    async def get_player(tag):
        raise coc.Maintenance(NS(status=503, reason="down"), "maintenance")

    world.bot.coc.get_player = get_player
    it, view = await world.preview(players="Alice\n#PYL")
    assert "try again" in said(it) and button(view, "Post it").disabled


async def test_the_preview_warns_about_what_looks_odd(world):
    await world.db.execute(
        "INSERT INTO players (player_tag, name, league, updated_at) VALUES ('#PYL', 'Away', 'x', 'x')"
    )
    await world.db.execute("UPDATE guild_clans SET added_at = '2026-12-03 19:06:53'")
    world.leaders.private = False
    it, view = await world.preview(players="Alice\nAlice\n#PYL\nBob")
    shown = said(it)
    assert "Listed twice" in shown and "**Alice**" in shown
    assert "Not in the clan" in shown and "**Away**" in shown
    assert "**Cara**" in shown  # in Legend I, but not listed
    assert "3 of the season's 28" in shown  # Dec 1-3: before the bot read the clan
    assert "Everyone can read <#200>" in shown
    assert not button(view, "Post it").disabled  # warnings don't stop it


async def test_the_preview_says_when_nobody_on_the_list_is_in_legend_one(world):
    """Otherwise it reads as if they only had to stay long enough."""
    told = "None of these players is in Legend I, so nobody has a place or a prize yet."
    it, view = await world.preview(players="Dan")
    assert told in said(it) and "can still reach" not in said(it)
    assert not button(view, "Post it").disabled
    later = await world.form(season="next")
    assert told in said(await world.submit(later, clan_prizes=PRIZES, players="Dan"))
    assert told not in said((await world.preview(players="Dan\nAlice"))[0])
    # Someone the bot has never read may well be.
    world.bot.coc.get_player = lambda tag: _answer(NS(name="Newbie"))
    assert told not in said((await world.preview(players="Dan\n#PYL"))[0])
    # Once the season is over it's the final ranking that counts.
    await world.end_season()
    over = await world.form(season="last")
    assert told not in said(await world.submit(over, clan_prizes=PRIZES, players="Dan"))


async def test_the_preview_says_who_would_win_but_isnt_on_the_list(world):
    await world.db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES (?, '#PQ8', 'join', '2026-12-20T12:00:00+00:00')",
        (CLAN,),
    )
    it, _ = await world.preview(players="Alice\nDan")
    # Cara came too late to win anything.
    assert "In the clan and in Legend I, but not on the list: **Bob** (would be 2nd), **Cara**." in said(it)
    await world.db.execute("UPDATE guild_clans SET added_at = '2026-12-15 12:00:00'")
    it, _ = await world.preview(players="Alice\nDan", days="24")
    assert "not on the list: **Bob** (may be 2nd), **Cara**." in said(it)


async def test_the_preview_of_a_season_thats_over_goes_by_who_was_there_at_its_end(world):
    """Someone who left since then still wins, so nothing should sound like taking them out."""
    await world.end_season()
    await world.read_clan({tag: m for tag, m in MEMBERS.items() if tag != "#PQ8"})
    await _moved(world, "#PQ8", "leave", SEASON.end + timedelta(hours=1))

    async def shown(players):
        form = await world.form(season="last")
        return said(await world.submit(form, clan_prizes=PRIZES, players=players))

    still = "Not in the clan now: **Cara**. They still count if they were there when the season ended."
    assert still in await shown("#PQ0\n#PQ2\n#PQ8")
    missing = "Ranked, and in the clan when the season ended, but not on the list: **Cara** (would be 3rd)."
    assert missing in await shown("#PQ0\n#PQ2")


async def test_the_preview_warns_when_a_worse_place_pays_more(world):
    # "🥇1,400€" may have been meant as "1, 400€".
    it, view = await world.preview(clan_prizes="🥇1,400€, 🥈2,300€", rank_prizes="Top 100 $20\nTop 250 $25")
    shown = said(it)
    assert "2nd pays more than 1st: €2,300 and €1,400." in shown
    assert "101–250 pays more than Top 100: $25 and $20." in shown
    assert not button(view, "Post it").disabled
    it, _ = await world.preview()
    assert "pays more" not in said(it)


async def test_post_it_saves_the_event_and_posts_the_standings(world):
    _, view = await world.preview(note="Be active.")
    it = await world.press(view, "Post it")
    (event,) = await repo.list_events(world.db, 1)
    assert (event.clan_tag, event.season.id, event.days_required) == (CLAN, "2026-11-30", 14)
    assert (event.channel_id, event.leaders_channel_id, event.note) == (POST, LEADERS, "Be active.")
    assert [e.tag for e in await repo.entrants(world.db, event.id)] == list(MEMBERS)
    ((_, sent),) = world.post.sent
    assert event.message_id == next(iter(world.post.messages))
    assert "Alice" in text(embeds(sent)[0]) and world.leaders.sent == []
    assert "<#100>" in said(it) and it.original_edits[-1]["view"] is None
    # The form starts empty again next time.
    await repo.delete_event(world.db, event.id)
    assert not (await world.form()).clan_prizes.default


async def test_an_event_for_a_season_thats_over_sends_the_results_at_once(world):
    await world.end_season()
    form = await world.form(season="last")
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes=RANKS, players="Alice\nBob")
    it = await world.press(last_view(it), "Post it")
    assert "<#200>" in said(it) and "after each daily reset" not in said(it)
    ((_, sent),) = world.leaders.sent
    assert "**$120** to 2 players" in text(embeds(sent)[0])
    await world.tick()
    assert len(world.leaders.sent) == 1


async def test_pressing_post_it_twice_posts_once(world):
    _, view = await world.preview()
    await asyncio.gather(world.press(view, "Post it"), world.press(view, "Post it"))
    assert len(world.post.sent) == 1 and len(await repo.list_events(world.db, 1)) == 1


async def test_two_leaders_setting_up_the_same_event_post_one(world):
    (_, first), (_, second) = await world.preview(), await world.preview()
    await world.press(first, "Post it")
    it = await world.press(second, "Post it")
    assert "already" in said(it) and len(world.post.sent) == 1


async def test_when_the_post_cant_be_sent_nothing_is_saved_and_it_can_be_tried_again(world):
    _, view = await world.preview()
    world.post.down = True
    it = await world.press(view, "Post it")
    assert "<#100>" in said(it) and await repo.list_events(world.db, 1) == []
    world.post.down = False
    await world.press(view, "Post it")
    assert len(world.post.sent) == 1


async def test_a_new_preview_retires_the_one_it_replaces(world):
    """Its timeout would grey out the message, and with it the new preview's buttons."""
    _, view = await world.preview(clan_prizes="first fifty")
    opened = await world.press(view, "Edit")
    form = opened.response.last("modal")["modal"]
    assert not view.is_finished()  # the form can still be closed without sending it
    it = await world.submit(form, clan_prizes=PRIZES, message=True)
    assert view.is_finished() and not last_view(it).is_finished()


async def test_cancel_posts_nothing(world):
    _, view = await world.preview()
    it = await world.press(view, "Cancel")
    assert it.response.last("edit")["view"] is None and await repo.list_events(world.db, 1) == []


async def test_tags_are_enough_and_the_post_shows_what_people_are_called_now(world):
    """People change their names, so what a list says beside a tag doesn't count."""
    eid = await world.create(players="#PQ0\nAn Old Name #PQ2")
    post = world.post.messages[(await world.event(eid)).message_id]
    assert [(e.tag, e.name) for e in await repo.entrants(world.db, eid)] == [
        ("#PQ0", "Alice"),
        ("#PQ2", "Bob"),
    ]
    await world.db.execute("UPDATE players SET name = 'Alicia' WHERE player_tag = '#PQ0'")
    await world.tick()
    assert "Alicia" in shows(post) and "Alice" not in shows(post)


async def test_only_managers_can_use_the_form_and_the_buttons(world):
    form = await world.form()
    with pytest.raises(MissingManagerRole):
        await form.on_submit(world.act(PLAYER))
    _, view = await world.preview()
    for label in ("Post it", "Edit"):
        with pytest.raises(MissingManagerRole):
            await world.press(view, label, user=PLAYER)
    assert world.post.sent == []


@pytest.mark.parametrize("typed", [{"rank_prizes": "Top 100 25"}, {"players": "Alice\nBobb"}])
async def test_nothing_misread_can_be_posted(world, typed):
    it, view = await world.preview(**typed)
    assert "Fix first (1)" in said(it) and button(view, "Post it").disabled


async def test_what_was_typed_is_quoted_as_typed(world):
    it, view = await world.preview(players="_Neo_\nAlice", clan_prizes="1st ||fifty||")
    assert r'"\_Neo\_"' in said(it) and r"\|\|fifty\|\|" in said(it)
    assert view.origin is it  # its buttons go grey when they stop working
    await world.create()
    with pytest.raises(ResolveError, match=r'"\\_Neo\\_"'):
        await world.run("add", "_Neo_")


async def test_a_clans_name_cant_break_the_reply(world):
    await world.db.execute("UPDATE clans SET name = '*The* Clan' WHERE clan_tag = ?", (CLAN,))
    await world.create()
    with pytest.raises(ResolveError, match=r"\*\*\\\*The\\\* Clan\*\*"):
        await world.form()


async def test_both_channels_are_checked_before_the_form_opens(world):
    for channel in (world.post, world.leaders):
        channel.down = True
        with pytest.raises(ResolveError, match=f"<#{channel.id}>"):
            await world.form()
        channel.down = False
    await world.create()
    other = Channel(300)
    other.down = True
    for option in ("channel", "leaders_channel"):
        with pytest.raises(ResolveError, match="<#300>"):
            await world.run("edit", **{option: other})


async def test_a_draft_is_one_leaders_for_one_clan_and_season_until_its_posted(world):
    await world.preview(clan_prizes="1st $88")
    event = (await world.form()).event
    assert (await world.form()).clan_prizes.default == "1st $88"
    other = await world.form(season="next")
    assert views.draft(PLAYER, event) is None and views.draft(LEADER, other.event) is None
    assert views.draft(LEADER, views.replace(event, clan_tag="#OTHER")) is None
    await repo.delete_event(world.db, await world.create(clan_prizes="1st $77"))
    assert not (await world.form()).clan_prizes.default  # posted: the form starts empty again
    for user in range(views.DRAFTS + 1):
        views._keep_draft(1000 + user, event, views.FormText())
    assert views.draft(1000, event) is None and len(views._state().drafts) == views.DRAFTS


async def test_pressing_post_it_twice_says_nothing_about_a_second_event(world):
    _, view = await world.preview()
    pressed = await asyncio.gather(world.press(view, "Post it"), world.press(view, "Post it"))
    assert not any("already" in said(it) for it in pressed)


async def test_the_preview_leaves_room_for_the_checks(world, monkeypatch):
    monkeypatch.setattr(views, "MAX_MESSAGE_CHARS", 1800)
    members = {f"#P{a}{b}0": ("M" * 15, 100, 5000) for a in "0289PYLQGRJCUV" for b in "0289P"}
    await world.read_clan(members)
    await world.nightly(datetime(2026, 12, 24, 5, tzinfo=UTC), members)
    it, _ = await world.preview(players="\n".join(members))
    assert sum(map(len, embeds(it.original_edits[-1]))) <= 1800


async def test_results_that_everyone_could_read_are_pointed_out(world):
    warning = "Everyone can read <#200>, where the leaders' results go."
    assert warning not in said((await world.preview())[0])
    world.leaders.private = False
    assert warning in said((await world.preview())[0])
    world.leaders_only = True
    assert warning in said((await world.preview())[0])


def _slow_posts(monkeypatch):
    """New posts wait for ``go_on``; ``sending`` is set once one is on its way."""
    real, sending, go_on = views.send_to_channel, asyncio.Event(), asyncio.Event()

    async def slow(*args, **kw):
        sending.set()
        await go_on.wait()
        return await real(*args, **kw)

    monkeypatch.setattr(views, "send_to_channel", slow)
    return sending, go_on


async def test_the_loop_leaves_an_event_alone_until_its_post_is_out(world, monkeypatch):
    await world.end_season()
    view = last_view(await world.submit(await world.form(season="last"), clan_prizes=PRIZES))
    sending, go_on = _slow_posts(monkeypatch)
    save = asyncio.create_task(world.press(view, "Post it"))
    await sending.wait()  # the standings are on their way, to a channel that refuses them
    world.post.down = True
    loop = asyncio.create_task(world.tick())
    await asyncio.sleep(0.05)
    go_on.set()
    await asyncio.gather(save, loop)
    assert world.leaders.sent == [] and await repo.list_events(world.db, 1) == []


async def test_a_form_whose_preview_failed_can_be_opened_again_as_typed(world, monkeypatch):
    _, view = await world.preview(clan_prizes="first fifty")
    form = (await world.press(view, "Edit")).response.last("modal")["modal"]

    async def boom(*args):
        raise RuntimeError("Discord is down")

    monkeypatch.setattr(views, "show_preview", boom)
    with pytest.raises(RuntimeError):
        await world.submit(form, clan_prizes="1st $77", message=True)
    form = (await world.press(view, "Edit")).response.last("modal")["modal"]
    assert form.clan_prizes.default == "1st $77"


async def test_what_the_bot_cant_know_about_the_season_is_said_first(world):
    async def warning(linked, days):
        await world.db.execute("UPDATE guild_clans SET added_at = ?", (linked,))
        it, _ = await world.preview(days=days)
        return next((x for x in said(it).split("\n") if "can't tell who was in the clan" in x), None)

    assert "may have to decide on some players" in await warning("2026-12-03 19:06:53", "14")
    # Only eight resets can be seen: nobody's 14 days, nor (from Dec 28 on) who was there at the last.
    assert "will have to decide on every player" in await warning("2026-12-20 12:00:00", "14")
    assert await warning("2026-12-20 12:00:00", "0") is None  # only the last reset matters


async def test_the_reply_says_where_everything_went(world):
    it = await world.press((await world.preview())[1], "Post it")
    assert "They update after each daily reset." in said(it) and "go to <#200> once" in said(it)
    await repo.delete_event(world.db, (await repo.list_events(world.db, 1))[0].id)
    await world.end_season()
    it = await world.submit(await world.form(season="last"), clan_prizes=PRIZES)
    assert "**Result**" not in said(it) and "Result" in said(it)
    view = last_view(it)
    world.leaders.down = True
    assert "couldn't post the leaders' results in <#200>" in said(await world.press(view, "Post it"))


async def test_a_channel_that_refuses_the_standings_can_be_changed(world):
    """The reply names the command that can: there's no event to edit yet."""
    _, view = await world.preview()
    world.post.down = True
    assert "`/pushevent create` again" in said(await world.press(view, "Post it"))


# ------------------------------------------------------------------ keeping the posts up to date


async def test_the_loop_edits_the_standings_only_when_they_change(world):
    eid = await world.create()
    message = world.post.messages[(await world.event(eid)).message_id]
    await world.tick(MID + timedelta(minutes=5))
    await world.tick(MID + timedelta(minutes=10))
    assert message.edits == []  # nothing new since it was posted
    new = {**MEMBERS, "#PQ2": ("Bob", 100, 5500)}
    now = MID + timedelta(days=1)
    world.at(now)
    await world.read_clan(new)
    await world.nightly(datetime(2026, 12, 25, 5, tzinfo=UTC), new)
    await world.tick()
    assert len(message.edits) == 1
    assert shows(message).index("Bob") < shows(message).index("Alice")


async def test_a_deleted_post_stays_deleted_until_a_leader_brings_it_back(world):
    eid = await world.create()
    message = next(iter(world.post.messages.values()))
    await message.delete()
    views._state().shown.clear()
    await world.tick()
    assert (await world.event(eid)).message_id is None
    await world.tick()
    assert len(world.post.sent) == 1
    await _save_edit(world)
    assert len(world.post.sent) == 2 and (await world.event(eid)).message_id is not None


async def test_an_edit_brings_back_a_post_whose_deletion_went_unnoticed(world):
    eid = await world.create()
    await next(iter(world.post.messages.values())).delete()
    await _save_edit(world)  # the same settings, so the post wouldn't have changed
    event = await world.event(eid)
    assert len(world.post.sent) == 2 and not world.post.messages[event.message_id].deleted


async def test_a_channel_the_bot_lost_keeps_the_event_and_its_post(world):
    eid = await world.create()
    before = (await world.event(eid)).message_id
    del world.bot.channels[POST]
    views._state().shown.clear()
    await world.tick()
    assert (await world.event(eid)).message_id == before


async def test_one_broken_event_doesnt_stop_the_others(world, monkeypatch):
    first = await world.create()
    form = await world.form(season="last")
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes="", players="Alice")
    await world.press(last_view(it), "Post it")
    seen = []
    real = views.keep_up

    async def flaky(bot, event, now):
        seen.append(event.id)
        if event.id == first:
            raise RuntimeError("boom")
        return await real(bot, event, now)

    monkeypatch.setattr(views, "keep_up", flaky)
    await world.tick()
    assert len(seen) == 2


async def test_the_leaders_get_the_results_once_when_the_final_ranking_is_in(world):
    eid = await world.create()
    world.at(OVER)
    await world.read_clan()
    await world.nightly(SEASON.end)
    await world.tick()
    assert world.leaders.sent == [] and not (await world.event(eid)).results_shown
    await world.final()
    await world.tick()
    await world.tick(OVER + timedelta(minutes=5))
    ((_, sent),) = world.leaders.sent
    assert "**$150** to 3 players" in text(embeds(sent)[0])
    assert (await world.event(eid)).results_shown
    # It changes when a decision does.
    await world.run("decide", "#PQ0", "skip")
    message = next(iter(world.leaders.messages.values()))
    assert "**Alice** · skipped by <@" in shows(message) and "**$150**" not in shows(message)


async def test_the_leaders_results_only_name_people_of_the_server(world):
    """Links count in every server: a winner's account can be linked to somebody nobody here knows."""
    await world.db.link_player("#PQ0", 42, verified=True)
    await world.db.link_player("#PQ2", 43, verified=True)
    await world.create()
    world.bot.outsiders = {43}
    await world.end_season()
    await world.tick()
    ((_, sent),) = world.leaders.sent
    for shown in (text(embeds(sent)[0]), said(await world.run("results"))):
        assert "#PQ0 · <@42>" in shown and "<@43>" not in shown
        assert "#PQ2 · linked to somebody who isn't in this server" in shown


async def test_discord_is_only_asked_about_the_winners(world, monkeypatch):
    """The event is read every few minutes, and nobody else's user is shown."""
    asked = []

    async def fetch(guild, uid):
        asked.append(uid)
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")

    monkeypatch.setattr(FakeGuild, "chunked", False)  # its member list isn't complete
    monkeypatch.setattr(FakeGuild, "fetch_member", fetch)
    for user, tag in enumerate(("#PQ0", "#PQ2", "#PQ8"), 42):
        await world.db.link_player(tag, user)
    world.bot.outsiders = {42, 43, 44}
    await world.create(clan_prizes="1st $100", rank_prizes="Top 100 $5")  # Alice wins, nobody else
    await world.end_season()
    await world.tick()
    assert set(asked) == {42}
    ((_, sent),) = world.leaders.sent
    assert "#PQ0 · linked to somebody who isn't in this server" in text(embeds(sent)[0])


FORGOTTEN = "Not in the event, but on a prize place: **Bob** (would be 2nd, **$50**)."
# The new season has begun: the game put everyone back to 5,000 trophies.
NEW_SEASON = {tag: (name, rank, min(cups, 5000)) for tag, (name, rank, cups) in MEMBERS.items()}


async def test_a_winner_who_isnt_in_the_event_is_pointed_out_until_a_leader_adds_them(world):
    eid = await world.create(players="Alice\nCara")
    await world.end_season(members=NEW_SEASON)
    await world.tick()
    ((_, sent),) = world.leaders.sent
    post, page = text(embeds(sent)[0]), said(await world.run("results"))
    for shown in (post, page):
        assert FORGOTTEN in shown and "add them with `/pushevent add`: #PQ2" in shown
    assert "**2nd** **Cara**" in post and "5,333 · global #551 · #PQ2" in page  # as the season ended
    standings = world.post.messages[(await world.event(eid)).message_id]
    assert "Alice" in shows(standings) and "Bob" not in shows(standings)

    await world.run("add", "#PQ2")
    post = shows(world.leaders.messages[(await world.event(eid)).leaders_message_id])
    for shown in (post, said(await world.run("results"))):
        assert "ot in the event" not in shown
        assert "**2nd** **Bob**" in shown and "**3rd** **Cara**" in shown  # everyone below moved down
    assert len(world.leaders.sent) == 1 and "Bob" in shows(standings)


async def test_a_forgotten_winner_who_has_left_since_is_still_pointed_out(world):
    await world.create(players="Alice\nCara")
    await world.end_season()
    world.at(OVER + timedelta(days=1))
    await world.db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
        "VALUES (?, '#PQ2', 'leave', ?, ?)",
        (CLAN, world.now.isoformat(), (world.now - timedelta(minutes=1)).isoformat()),
    )
    await world.read_clan({tag: m for tag, m in NEW_SEASON.items() if tag != "#PQ2"})
    await world.tick()
    assert FORGOTTEN in text(embeds(world.leaders.sent[0][1])[0])
    it = await world.run("results")
    assert FORGOTTEN in said(it)
    await world.press(last_view(it), "Post winners")
    winners = world.post.sent[-1][1]
    assert "Cara" in text(embeds(winners)[0]) and "Bob" not in text(embeds(winners)[0])
    await world.run("add", "#PQ2")  # by name it wouldn't work any more
    assert "**2nd** **Bob**" in said(await world.run("results"))


async def test_results_that_couldnt_be_sent_are_tried_again_an_hour_later(world):
    eid = await world.create()
    await world.end_season()
    world.leaders.down = True
    await world.tick()
    assert not (await world.event(eid)).results_shown
    world.leaders.down = False
    await world.tick(OVER + timedelta(minutes=30))
    assert world.leaders.sent == []
    await world.tick(OVER + timedelta(minutes=65))
    assert len(world.leaders.sent) == 1 and (await world.event(eid)).results_shown


async def test_the_cwl_check_is_sent_once_after_the_next_cwl(world):
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await world.tick(datetime(2027, 1, 12, 11, 55, tzinfo=UTC))
    assert len(world.leaders.sent) == 1  # the results only
    await world.tick(datetime(2027, 1, 12, 12, tzinfo=UTC))
    await world.tick(datetime(2027, 1, 12, 12, 5, tzinfo=UTC))
    assert len(world.leaders.sent) == 2 and (await world.event(eid)).cwl_sent
    assert "Push event CWL check" in text(embeds(world.leaders.sent[-1][1])[0])


async def test_without_the_cwl_check_none_is_sent(world):
    form = await world.form(cwl_check=False)
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes="", players="Alice")
    await world.press(last_view(it), "Post it")
    await world.end_season()
    await world.tick()
    await world.tick(datetime(2027, 1, 13, tzinfo=UTC))
    assert len(world.leaders.sent) == 1


async def test_the_cwl_check_still_comes_when_the_season_ends_early_in_a_month(world):
    # Oct 5 – Nov 2: its last CWL is December's, checked 40 days after the season.
    season = game_season(datetime(2026, 10, 10, tzinfo=UTC))
    assert season.end.date().isoformat() == "2026-11-02"
    form = await world.form()
    event = views.replace(form.event, season=season)
    assert repo.cwl_check_at(season) == datetime(2026, 12, 12, 12, tzinfo=UTC)
    assert event.open_until > repo.cwl_check_at(season)


async def test_the_loop_runs_while_the_cog_is_loaded_and_outlives_an_error(world, monkeypatch):
    done = []
    loop = world.cog.push_loop
    monkeypatch.setattr(loop, "start", lambda: done.append("start"))
    monkeypatch.setattr(loop, "cancel", lambda: done.append("cancel"))
    await world.cog.cog_load()
    await world.cog.cog_unload()
    assert done == ["start", "cancel"]

    async def list_events(*args, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(repo, "list_events", list_events)
    await loop.coro(world.cog)  # tasks.loop stops for good when this raises


async def test_a_step_that_fails_doesnt_stop_the_others(world, monkeypatch):
    await world.create()
    await world.end_season()

    async def show_standings(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(views, "show_standings", show_standings)
    await world.tick()
    assert len(world.leaders.sent) == 1


async def test_a_closed_event_is_left_alone(world):
    event = await world.event(await world.create())
    world.at(event.open_until)
    await world.read_clan()
    await world.final()
    await world.tick()
    assert next(iter(world.post.messages.values())).edits == [] and world.leaders.sent == []
    with pytest.raises(ResolveError, match="No push event"):
        await world.run("results")


def _refuse(message, what):
    async def refused(**kw):
        raise _forbidden()

    setattr(message, what, refused)


def _refuse_edits(message):
    _refuse(message, "edit")


async def test_a_post_that_cant_be_edited_now_is_edited_later(world):
    eid = await world.create()
    message = next(iter(world.post.messages.values()))
    _refuse_edits(message)
    await world.run("remove", "#PQ8")
    assert (await world.event(eid)).message_id == message.id
    del message.edit  # allowed again
    await world.tick()
    assert "Cara" not in shows(message)


async def test_a_deleted_leaders_post_isnt_sent_again(world):
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await next(iter(world.leaders.messages.values())).delete()
    await world.run("decide", "#PQ0", "skip")
    await world.tick()
    assert (await world.event(eid)).leaders_message_id is None and len(world.leaders.sent) == 1


async def test_the_leaders_post_goes_out_while_players_are_undecided(world):
    await world.db.execute("UPDATE guild_clans SET added_at = '2026-12-20 12:00:00'")
    await world.create()
    await world.end_season()
    await world.tick()
    post = text(embeds(world.leaders.sent[0][1])[0])
    assert "Undecided (3)" in post and "**Alice** · would be 1st, **$70**" in post


# The game corrected its ranking: Bob finished ahead of Alice.
CORRECTED = {**MEMBERS, "#PQ2": ("Bob", 210, 5420)}


async def test_a_corrected_ranking_sends_the_leaders_their_results_again(world):
    """An edit of a post from yesterday goes unnoticed, and by then someone may have been paid."""
    eid = await world.create()
    await world.end_season()
    await world.tick()
    (first,) = world.leaders.messages.values()
    await world.final(CORRECTED)
    await world.tick(OVER + timedelta(hours=1))
    post = text(embeds(world.leaders.sent[-1][1])[0])
    assert len(world.leaders.sent) == 2 and first.deleted
    assert "Sent again" in post and "**1st** **Bob**" in post
    # The first post is gone, so this one says whose money it changed.
    changed = (
        "Changed since the first results\n"
        "**Bob** 2nd, $50 → 1st, **$70**\n"
        "**Alice** 1st, $70 → 2nd, **$60**\n"
    )
    assert changed in post and changed in said(await world.run("results"))
    await world.tick(OVER + timedelta(hours=2))
    second = world.leaders.messages[(await world.event(eid)).leaders_message_id]
    assert len(world.leaders.sent) == 2 and second.edits == []  # once per correction
    await second.delete()  # also when a leader has deleted the last one
    await world.final()
    await world.tick(OVER + timedelta(hours=3))
    assert len(world.leaders.sent) == 3


async def test_a_second_correction_still_says_what_the_first_one_changed(world):
    """Only the last post is left, and someone may have been paid from the first."""
    await world.create()
    await world.end_season()
    await world.tick()
    await world.final(CORRECTED)
    await world.tick(OVER + timedelta(hours=1))
    await world.final({**CORRECTED, "#PQ8": ("Cara", 215, 5418)})  # now ahead of Alice too
    await world.tick(OVER + timedelta(hours=2))
    assert len(world.leaders.sent) == 3
    changed = (
        "Changed since the first results\n"
        "**Bob** 2nd, $50 → 1st, **$70**\n"
        "**Cara** 3rd, $30 → 2nd, **$60**\n"
        "**Alice** 1st, $70 → 3rd, **$50**\n"
    )
    assert changed in text(embeds(world.leaders.sent[-1][1])[0])
    assert changed in said(await world.run("results"))


async def test_a_correction_the_game_takes_back_says_so(world):
    await world.create()
    await world.end_season()
    first = dict(MEMBERS)
    await world.tick()
    await world.final(CORRECTED)
    await world.tick(OVER + timedelta(hours=1))
    await world.final(first)
    await world.tick(OVER + timedelta(hours=2))
    post = text(embeds(world.leaders.sent[-1][1])[0])
    assert "The winners are the same as in the first results again." in post and "Changed since" not in post


async def test_a_leaders_own_change_doesnt_hide_what_the_game_changed(world):
    """The winners were posted from the corrected list, so the two lists aren't the same."""
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await world.final(CORRECTED)
    await world.tick(OVER + timedelta(hours=1))
    await world.press(last_view(await world.run("results")), "Post winners")
    await world.run("decide", "#PQ8", "skip")
    post = shows(world.leaders.messages[(await world.event(eid)).leaders_message_id])
    for shown in (post, said(await world.run("results"))):
        own, all_of_it = shown.split("Changed since the winners were posted\n")[1].split(
            "Changed since the first"
        )
        assert own.startswith("**Cara** no longer wins (was 3rd, $30)\n") and "Bob" not in own
        assert "**Cara** no longer wins" in all_of_it and "**Bob** 2nd, $50 → 1st, **$70**" in all_of_it


async def test_a_leaders_change_while_a_correction_is_being_sent_only_edits_it(world, monkeypatch):
    await world.create()
    await world.end_season()
    await world.tick()
    await world.final(CORRECTED)
    sending, go_on = _slow_posts(monkeypatch)
    loop = asyncio.create_task(world.tick(OVER + timedelta(hours=1)))
    await sending.wait()  # the correction is on its way
    decide = asyncio.create_task(world.run("decide", "#PQ8", "skip"))
    await asyncio.sleep(0.05)
    go_on.set()
    await asyncio.gather(loop, decide)
    assert len(world.leaders.sent) == 2  # the results and the correction, nothing sent a third time
    assert "**Bob** 2nd, $50 → 1st" in shows(list(world.leaders.messages.values())[-1])


async def test_a_correction_after_the_winners_were_posted_is_listed_once(world):
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await world.press(last_view(await world.run("results")), "Post winners")
    await world.final(CORRECTED)
    await world.tick(OVER + timedelta(hours=1))
    post = text(embeds(world.leaders.sent[-1][1])[0])
    for shown in (post, said(await world.run("results"))):
        assert "Changed since the winners were posted\n**Bob** 2nd, $50 → 1st" in shown
        assert "first results" not in shown
    await world.press(last_view(await world.run("results")), "Update winners")
    post = shows(world.leaders.messages[(await world.event(eid)).leaders_message_id])
    for shown in (post, said(await world.run("results"))):
        assert "Changed since the first results\n**Bob** 2nd, $50 → 1st" in shown
        assert "were posted\n" not in shown


async def test_a_correction_that_changes_no_winner_only_edits_the_leaders_post(world):
    await world.create(clan_prizes="1st $50", rank_prizes="")
    await world.end_season()
    await world.tick()
    await world.final({**MEMBERS, "#PQ8": ("Cara", 1368, 5243)})
    await world.tick(OVER + timedelta(hours=1))
    (post,) = world.leaders.messages.values()
    assert "#1,368" in shows(post)


async def test_a_correction_that_only_moves_global_ranks_edits_the_leaders_post(world):
    """The game drops a banned player from the top: everyone below moves up a global rank, and nobody
    has to be paid anything else."""
    await world.create()
    await world.end_season()
    await world.tick()
    await world.final({tag: (name, rank and rank - 1, cups) for tag, (name, rank, cups) in MEMBERS.items()})
    await world.tick(OVER + timedelta(hours=1))
    (post,) = world.leaders.messages.values()
    assert "#218" in shows(post) and "Sent again" not in shows(post)


@pytest.mark.parametrize("change", ["decide", "remove", "add", "edit", "post the winners"])
async def test_a_correction_isnt_hidden_by_a_leaders_own_change(world, change):
    """It comes in between two passes of the loop, and a leader changes something before the next."""
    await world.create(players="Alice\nBob\nCara")
    await world.end_season()
    await world.tick()
    await world.final(CORRECTED)
    runs = {"decide": ("decide", "#PQ8", "skip"), "remove": ("remove", "#PQ8"), "add": ("add", "Dan")}
    if change == "edit":
        await _save_edit(world, typed={"note": "Thanks for playing"})
    elif change in runs:
        await world.run(*runs[change])
    else:
        await world.press(last_view(await world.run("results")), "Post winners")
    await world.tick()
    assert len(world.leaders.sent) == 2
    post = text(embeds(world.leaders.sent[-1][1])[0])
    assert "Sent again" in post and "**1st** **Bob**" in post


async def test_a_correction_that_couldnt_be_sent_yet_isnt_hidden_by_a_leaders_own_change(world):
    await world.create()
    await world.end_season()
    await world.tick()
    await world.final(CORRECTED)
    world.leaders.down = True
    await world.tick(OVER + timedelta(minutes=5))
    world.leaders.down = False
    world.at(OVER + timedelta(minutes=20))
    await world.run("decide", "#PQ8", "skip")
    await world.tick(OVER + timedelta(minutes=66))
    assert len(world.leaders.sent) == 2
    assert "Sent again" in text(embeds(world.leaders.sent[-1][1])[0])


@pytest.mark.parametrize("corrected", [False, True])
async def test_results_that_are_due_arent_sent_to_the_channel_a_leader_moves_them_from(world, corrected):
    """They may be moving them because the wrong people can read the old one."""
    await world.create()
    await world.end_season()
    if corrected:
        await world.tick()
        await world.final(CORRECTED)
    before = len(world.leaders.sent)
    other = world.bot.channels[300] = Channel(300, private=True)
    await _save_edit(world, leaders_channel=other)
    await world.tick()
    assert len(world.leaders.sent) == before and len(other.sent) == 1
    post = text(embeds(other.sent[0][1])[0])
    assert ("**Bob** 2nd, $50 → 1st, **$70**" in post) is corrected


async def test_a_leaders_own_changes_only_edit_their_post(world):
    await world.create()
    await world.end_season()
    await world.tick()
    for run in (("decide", "#PQ0", "skip"), ("remove", "#PQ2"), ("add", "Bob"), ("decide", "#PQ0", "rules")):
        await world.run(*run)
        await world.tick()
    await _save_edit(world, typed={"clan_prizes": "1st $99"})
    await world.tick()
    await world.press(last_view(await world.run("results")), "Post winners")
    await world.tick()
    assert len(world.leaders.sent) == 1


async def test_a_correction_that_cant_be_sent_shows_in_the_old_post_until_it_can(world):
    await world.create()
    await world.end_season()
    await world.tick()
    (post,) = world.leaders.messages.values()
    await world.final(CORRECTED)
    world.leaders.down = True
    await world.tick(OVER + timedelta(minutes=5))
    assert "**1st** **Bob**" in shows(post)
    world.leaders.down = False
    await world.tick(OVER + timedelta(minutes=30))
    assert len(world.leaders.sent) == 1 and len(post.edits) == 1
    await world.tick(OVER + timedelta(minutes=66))
    assert len(world.leaders.sent) == 2 and post.deleted


async def _cwl_war(db, day, clan, *, attacked=(), missed=()):
    """An ended CWL war, seen in full: who attacked and who didn't."""
    war = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, cwl_season, state, attacks_per_member, preparation_start, "
        "clan_attacks, result) VALUES (?, 'cwl', ?, 'warEnded', 1, ?, ?, 'win')",
        (clan, day[:7], f"{day}T08:00:00+00:00", len(attacked)),
    )
    for tag in (*attacked, *missed):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, ?, 'x', 0)",
            (war, tag),
        )
    for n, tag in enumerate(attacked):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#OPP', 3, 100, 1, 0, 'x')",
            (war, n, tag),
        )


async def test_missed_cwl_attacks_reach_the_leaders(world):
    db = world.db
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#PYL', 'Alice Two', 'x')")
    for tag in ("#PQ0", "#PYL"):
        await db.link_player(tag, 42)
    await _cwl_war(db, "2026-12-05", CLAN, attacked=["#PQ0", "#PQ2", "#PQ8"])
    await _cwl_war(db, "2027-01-05", CLAN, attacked=["#PQ0", "#PQ8"], missed=["#PQ2"])
    await _cwl_war(db, "2027-01-06", "#OTHER", missed=["#PYL"])  # the other account, in another clan
    await world.create()
    await world.end_season()
    december = said(await world.run("results"))
    assert (
        "\nDecember: " in december.split("CWL: no missed attacks")[1]
        and "January" not in (december.split("CWL: not known")[1])
    )
    await world.tick()
    await world.tick(repo.cwl_check_at(SEASON))
    post = text(embeds(world.leaders.sent[-1][1])[0])
    assert "**2 of 3 winners** missed an attack in December's or January's CWL" in post
    for shown in (post, said(await world.run("results"))):
        assert "**Bob** · January: 1 of 1" in shown
        assert "**Alice**'s account **Alice Two** (link not verified) · January: 1 of 1" in shown
        assert "\nJanuary: **Cara**" in shown.split("CWL: no missed attacks")[1]
    await _save_edit(world, cwl_check=False)
    assert "CWL:" not in said(await world.run("results"))


@pytest.mark.parametrize("seen", [0, 4, 7])
async def test_cwl_wars_the_bot_never_saw_are_said(world, seen):
    """From before the clan was added, or while the bot was away: a miss there would look like none."""
    for day in range(1, 1 + seen):
        await _cwl_war(world.db, f"2026-12-{day:02}", CLAN, attacked=["#PQ0", "#PQ2", "#PQ8"])
    await _cwl_war(world.db, "2026-12-09", "#OTHER", attacked=["#PQ0"])
    await world.db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#OTHER', 'Other', 'x')")
    await world.create()
    await world.end_season()
    shown = said(await world.run("results"))
    assert (f"December: the bot saw only {seen} of the 7 wars of **Test Clan**." in shown) is (seen == 4)
    # Alice's one war for another clan: six more of its wars may hold a miss of hers.
    assert "December: the bot saw only 1 of the 7 wars of **Other**." in shown


@pytest.mark.parametrize("seen", [3, 5])
async def test_a_cwl_of_six_clans_has_five_wars(world, seen):
    for day in range(1, 1 + seen):
        await _cwl_war(world.db, f"2026-12-{day:02}", CLAN, attacked=["#PQ0", "#PQ2", "#PQ8"])
    await world.db.execute("UPDATE wars SET cwl_round_count = 5")
    await world.create()
    await world.end_season()
    shown = said(await world.run("results"))
    assert ("the bot saw only 3 of the 5 wars of **Test Clan**." in shown) is (seen == 3)
    assert ("wars of **Test Clan**" in shown) is (seen == 3)


async def test_the_cwl_check_waits_until_the_wars_are_read_again(world):
    """The bot comes back an hour after the check was due: the last war is still stored as running."""
    await world.create()
    await world.end_season()
    await world.tick()
    await _cwl_war(world.db, "2027-01-09", CLAN, attacked=["#PQ0", "#PQ8"], missed=["#PQ2"])
    await world.db.execute("UPDATE wars SET state = 'inWar'")
    back = repo.cwl_check_at(SEASON) + timedelta(hours=1)
    world.bot.collector = NS(last_success={"clans": back})
    await world.tick(back)
    assert len(world.leaders.sent) == 1
    await world.db.execute("UPDATE wars SET state = 'warEnded'")
    world.bot.collector.last_success["wars"] = back
    await world.tick(back + timedelta(minutes=5))
    assert "**Bob** · January: 1 of 1" in text(embeds(world.leaders.sent[-1][1])[0])


@pytest.mark.parametrize("prizes, official", [(RANKS, False), ("Top 10 $5", True)])
async def test_no_cwl_check_without_a_final_ranking_or_a_winner(world, prizes, official):
    await world.create(clan_prizes="", rank_prizes=prizes)
    await world.end_season()
    if not official:
        await world.db.execute("DELETE FROM season_finishes")
    await world.tick(repo.cwl_check_at(SEASON))
    assert len(world.leaders.sent) == official  # the results, but no CWL check


async def test_a_cwl_that_is_still_going_isnt_judged_yet(world):
    await _cwl_war(world.db, "2026-12-05", CLAN, attacked=["#PQ0", "#PQ2", "#PQ8"])
    await world.create()
    await world.end_season()
    for now, there in ((datetime(2027, 1, 1, 12, tzinfo=UTC), False), (repo.cwl_check_at(SEASON), True)):
        world.at(now)
        shown = said(await world.run("results"))
        assert "\nDecember: **Alice**" in shown.split("CWL: no missed attacks")[1]
        assert ("January, not in a lineup the bot saw: **Alice**" in shown) is there


async def test_the_cwl_post_names_the_button_that_is_there(world):
    await world.create()
    await world.end_season()
    await world.tick(repo.cwl_check_at(SEASON))
    post = text(embeds(world.leaders.sent[-1][1])[0])
    label = last_view(await world.run("results")).children[0].label
    assert "CWL check" in post and f"**{label}**" in post


# ------------------------------------------------------------------ results and winners


async def test_results_before_the_season_ends_cant_be_posted(world):
    await world.create()
    it = await world.run("results")
    assert it.response.calls[0] == ("defer", None, {"ephemeral": True})
    assert all(kw["ephemeral"] for _, kw in it.followup.sent)
    assert "If it ended now" in said(it)
    assert button(last_view(it), "Post winners").disabled


async def test_posting_the_winners_and_updating_them(world):
    eid = await world.create()
    await world.end_season()
    it = await world.run("results")
    done = await world.press(last_view(it), "Post winners")
    assert "<#100>" in said(done)
    event = await world.event(eid)
    winners = world.post.messages[event.winners_message_id]
    assert "winners" in text(embeds(world.post.sent[-1][1])[0])
    assert [w["name"] for w in json.loads(event.posted)] == ["Alice", "Bob", "Cara"]
    # The standings link to it.
    standings = world.post.messages[event.message_id]
    assert str(event.winners_message_id) in shows(standings)
    # A decision afterwards doesn't touch the public list until a leader says so.
    it = await world.run("decide", "#PQ0", "skip", "missed CWL hits")
    assert "Update winners" in said(it) and winners.edits == []
    it = await world.run("results")
    assert "**Alice** no longer wins" in said(it) and "missed CWL hits" in said(it)
    await world.press(last_view(it), "Update winners")
    assert "Alice" not in shows(winners) and "missed CWL" not in shows(winners)
    assert [w["name"] for w in json.loads((await world.event(eid)).posted)] == ["Bob", "Cara"]
    assert len(world.post.sent) == 2  # the standings and the winners: edited, not sent again


def page_now(opened, pressed):
    """What the messages of a results page show after its button was pressed, from the top down."""
    *above, last = zip(opened.followup.sent, opened.followup.messages, strict=True)
    shown = [m.edits[-1] if m.edits else kw for (_, kw), m in above if not m.deleted]
    shown.append(pressed.original_edits[-1] if pressed.original_edits else last[0][1])
    return ["\n".join(map(text, embeds(kw))) for kw in shown]


async def test_the_page_shows_what_its_button_did(world):
    await world.create()
    await world.end_season()
    first = await world.run("results")
    post = button(last_view(first), "Post winners")
    assert post.style is discord.ButtonStyle.success and "aren't posted yet" in said(first)
    (page,) = page_now(first, await world.press(last_view(first), "Post winners"))
    assert "are posted in <#100>, and nothing has changed since." in page and "aren't posted" not in page
    assert (post.label, post.style, post.disabled) == ("Update winners", discord.ButtonStyle.secondary, False)
    # The leaders skip someone: the page says what has changed, until its button is pressed.
    await world.run("decide", "#PQ0", "skip")
    opened = await world.run("results")
    view = last_view(opened)
    assert button(view, "Update winners").style is discord.ButtonStyle.success
    assert "Changed since the winners were posted" in said(opened)
    (page,) = page_now(opened, await world.press(view, "Update winners"))
    assert "Changed since the winners were posted" not in page and "nothing has changed since" in page
    assert button(view, "Update winners").style is discord.ButtonStyle.secondary


def _pages(world, monkeypatch, count):
    """The results take this many messages: the same embeds on each."""
    monkeypatch.setattr(views, "embed_pages", lambda embeds: [embeds] * count)


@pytest.mark.parametrize("before, after", [(3, 3), (3, 2), (2, 1)])
async def test_every_message_of_the_page_shows_what_its_button_did(world, monkeypatch, before, after):
    await world.create()
    await world.end_season()
    _pages(world, monkeypatch, before)
    opened = await world.run("results")
    _pages(world, monkeypatch, after)
    pressed = await world.press(last_view(opened), "Post winners")
    shown = page_now(opened, pressed)
    assert len(shown) == after and all("nothing has changed since" in page for page in shown)
    assert [m.deleted for m in opened.followup.messages] == [True] * (before - after) + [False] * after
    assert pressed.original_edits[-1]["view"] is last_view(opened)  # the button stays under the last one
    assert len(pressed.followup.sent) == 1  # only the answer


@pytest.mark.parametrize("before", [1, 2])
async def test_a_page_that_cant_be_redrawn_is_sent_again(world, monkeypatch, before):
    """A new message can't go above the button's, and one of an old page can't be edited any more."""
    await world.create()
    await world.end_season()
    _pages(world, monkeypatch, before)
    opened = await world.run("results")
    _refuse_edits(opened.followup.messages[0])
    _pages(world, monkeypatch, 2)
    pressed = await world.press(last_view(opened), "Post winners")
    *pages, answer = ["\n".join(map(text, embeds(kw))) for _, kw in pressed.followup.sent]
    assert len(pages) == 2 and all("nothing has changed since" in page for page in pages)
    assert "Posted the winners in <#100>." in answer
    assert button(last_view(pressed), "Update winners")


async def test_updating_winners_who_havent_changed_says_so(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    again = said(await world.press(last_view(await world.run("results")), "Update winners"))
    assert "The winners' post in <#100> is up to date." in again and "Updated the winners" not in again
    await world.post.messages[(await world.event(eid)).winners_message_id].delete()
    again = said(await world.press(last_view(await world.run("results")), "Update winners"))
    assert "Posted the winners in <#100> again." in again and "up to date" not in again


async def test_the_page_offers_to_take_the_cwl_note_off_once(world):
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await world.press(last_view(await world.run("results")), "Post winners")
    assert (await world.event(eid)).cwl_noted is True
    await world.tick(repo.cwl_check_at(SEASON))
    offer = "**Update winners** takes the CWL note off the post."
    opened = await world.run("results")
    assert offer in said(opened)
    assert button(last_view(opened), "Update winners").style is discord.ButtonStyle.success
    pressed = await world.press(last_view(opened), "Update winners")
    assert "Updated the winners in <#100>." in said(pressed) and offer not in page_now(opened, pressed)[0]
    views._STATES.clear()  # a restart: what the post says has to be in the database
    assert offer not in said(await world.run("results"))


async def test_an_event_of_the_version_before_keeps_its_posts(world):
    """After an update its posts are edited, never sent a second time."""
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await world.press(last_view(await world.run("results")), "Post winners")
    sent = (len(world.post.sent), len(world.leaders.sent))
    await world.db.execute("ALTER TABLE push_events DROP COLUMN cwl_noted")
    await world.db._add_missing_columns()
    views._STATES.clear()
    event = await world.event(eid)
    assert event.cwl_noted is None and event.posted
    await world.tick(OVER + timedelta(hours=1))
    assert (len(world.post.sent), len(world.leaders.sent)) == sent
    assert "nothing has changed since" in said(await world.run("results"))
    await world.run("decide", "#PQ0", "skip")
    await world.press(last_view(await world.run("results")), "Update winners")
    assert (len(world.post.sent), len(world.leaders.sent)) == sent
    assert "Alice" not in shows(world.post.messages[event.winners_message_id])


async def test_a_list_that_changed_since_it_was_shown_is_shown_again_first(world):
    await world.create()
    await world.end_season()
    it = await world.run("results")
    view = last_view(it)
    await world.run("decide", "#PQ0", "skip")
    pressed = await world.press(view, "Post winners")
    assert len(world.post.sent) == 1  # only the standings
    assert "changed" in said(pressed)
    await world.press(last_view(pressed), "Post winners")
    assert len(world.post.sent) == 2


async def test_undecided_players_who_matter_come_first(world):
    # The bot began reading the clan on Dec 20: nobody's 14 days can be told.
    await world.db.execute("UPDATE guild_clans SET added_at = '2026-12-20 12:00:00'")
    await world.create()
    await world.end_season()
    it = await world.run("results")
    assert "Undecided (3)" in said(it) and button(last_view(it), "Post winners").disabled
    for tag in ("#PQ0", "#PQ2", "#PQ8"):
        await world.run("decide", tag, "count")
    it = await world.run("results")
    assert not button(last_view(it), "Post winners").disabled


async def test_winners_that_couldnt_be_posted_say_so(world):
    eid = await world.create()
    await world.end_season()
    it = await world.run("results")
    world.post.down = True
    pressed = await world.press(last_view(it), "Post winners")
    assert "<#100>" in said(pressed) and (await world.event(eid)).posted is None


async def test_a_deleted_winners_post_is_sent_again(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    await world.post.messages[(await world.event(eid)).winners_message_id].delete()
    await world.press(last_view(await world.run("results")), "Update winners")
    assert len(world.post.sent) == 3
    assert not world.post.messages[(await world.event(eid)).winners_message_id].deleted


async def test_winners_whose_channel_is_gone_go_to_the_events_new_one(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    other = Channel(300)
    world.bot.channels = {300: other, LEADERS: world.leaders}
    form = (await world.run("edit", other)).response.last("modal")["modal"]
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes=RANKS, days="14", note="")
    await world.press(last_view(it), "Save")
    it = await world.press(last_view(await world.run("results")), "Update winners")
    event = await world.event(eid)
    assert event.winners_channel_id == 300 and event.winners_message_id in other.messages
    assert "<#300>" in said(it)


async def test_only_managers_can_post_the_winners(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    with pytest.raises(MissingManagerRole):
        await world.press(view, "Post winners", user=PLAYER)
    assert len(world.post.sent) == 1


async def test_two_leaders_posting_the_winners_at_once_post_one(world):
    await world.create()
    await world.end_season()
    first, second = [last_view(await world.run("results")) for _ in range(2)]
    await asyncio.gather(world.press(first, "Post winners"), world.press(second, "Post winners"))
    assert len(world.post.sent) == 2  # the standings and one list of winners


async def test_every_page_of_the_results_is_private(world, monkeypatch):
    await world.create()
    monkeypatch.setattr(views, "embed_pages", lambda embeds: [embeds, embeds])  # a long one: two messages
    it = await world.run("results")
    assert len(it.followup.sent) == 2 and all(kw["ephemeral"] for _, kw in it.followup.sent)


async def test_a_winners_post_that_failed_is_only_told_to_the_leader(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    world.post.down = True
    it = await world.press(view, "Post winners")
    assert all(kw.get("ephemeral") for _, kw in it.followup.sent)
    world.post.down = False
    await world.press(view, "Post winners")
    assert button(view, "Update winners")


async def test_no_winners_before_the_final_ranking(world):
    eid = await world.create()
    world.at(OVER)
    await world.read_clan()
    await world.nightly(SEASON.end)
    view = last_view(await world.run("results"))
    assert button(view, "Post winners").disabled
    await world.press(view, "Post winners")  # the press checks it too
    assert len(world.post.sent) == 1 and (await world.event(eid)).posted is None


async def test_other_prizes_for_the_same_winners_are_shown_again_first(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    await _save_edit(world, typed={"clan_prizes": "1st $99\n2nd $40\n3rd $30"})
    pressed = await world.press(view, "Post winners")
    assert "changed" in said(pressed) and "$119" in said(pressed) and len(world.post.sent) == 1


async def test_winners_that_couldnt_be_updated_say_so_and_arent_sent_twice(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    before = await world.event(eid)
    _refuse_edits(world.post.messages[before.winners_message_id])
    await world.run("decide", "#PQ0", "skip")
    it = await world.press(last_view(await world.run("results")), "Update winners")
    assert "couldn't" in said(it) and len(world.post.sent) == 2
    assert (await world.event(eid)).posted == before.posted  # /pushevent results still lists the change


async def test_winners_are_updated_where_they_were_posted(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    other = world.bot.channels[300] = Channel(300)
    await _save_edit(world, other)  # the standings move, the winners stay
    await world.run("decide", "#PQ0", "skip")
    await world.press(last_view(await world.run("results")), "Update winners")
    event = await world.event(eid)
    assert event.winners_channel_id == POST and len(other.sent) == 1  # only the standings
    assert "Alice" not in shows(world.post.messages[event.winners_message_id])


async def test_winners_the_old_channel_locked_away_go_to_the_new_one(world):
    """Otherwise nobody could correct them any more."""
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    old = world.post.messages[(await world.event(eid)).winners_message_id]
    _refuse_edits(old)
    _refuse(old, "delete")
    other = world.bot.channels[300] = Channel(300)
    await _save_edit(world, other)
    await world.run("decide", "#PQ0", "skip")
    it = await world.press(last_view(await world.run("results")), "Update winners")
    event = await world.event(eid)
    assert event.winners_channel_id == 300 and "Alice" not in event.posted
    assert "Updated the winners in <#300>." in said(it)
    assert "couldn't delete the old post in <#100>" in said(it)


async def test_a_new_list_of_winners_says_when_it_changed(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    winners = world.post.messages[(await world.event(eid)).winners_message_id]
    await world.press(last_view(await world.run("results")), "Update winners")
    assert "Updated" not in (shows(winners) or "")  # the same list
    world.at(OVER + timedelta(days=1))
    await world.run("decide", "#PQ0", "skip")
    await world.press(last_view(await world.run("results")), "Update winners")
    assert f"-# Updated {ts(OVER + timedelta(days=1), 'f')}" in shows(winners)


async def test_the_public_posts_stop_warning_about_a_cwl_that_was_checked(world):
    eid = await world.create()
    await world.end_season()
    await world.tick()
    await world.press(last_view(await world.run("results")), "Post winners")
    await world.tick(repo.cwl_check_at(SEASON))
    await world.tick()
    await world.press(last_view(await world.run("results")), "Update winners")
    event = await world.event(eid)
    for post in (event.message_id, event.winners_message_id):
        assert "can still cost a prize" not in shows(world.post.messages[post])


async def test_leaders_hear_when_their_results_couldnt_be_posted(world):
    await world.create()
    await world.end_season()
    world.leaders.down = True
    await world.tick()
    assert "aren't in <#200> yet" in said(await world.run("results"))
    world.leaders.down = False
    await world.tick(OVER + timedelta(hours=1))
    assert "aren't in <#200> yet" not in said(await world.run("results"))


async def test_leaders_read_when_to_pay_as_they_post_the_winners(world):
    await world.create()
    await world.end_season()
    it = await world.press(last_view(await world.run("results")), "Post winners")
    assert f"Pay after January's CWL check in <#{world.leaders.id}> on <t:" in said(it)


async def test_nobody_winning_can_be_posted_too(world):
    eid = await world.create(clan_prizes="", rank_prizes="Top 10 $5")
    await world.end_season()
    it = await world.press(last_view(await world.run("results")), "Post winners")
    assert (await world.event(eid)).posted == "[]" and "Pay" not in said(it)
    assert "Nobody who qualifies" in text(embeds(world.post.sent[-1][1])[0])


async def test_buttons_of_a_deleted_event_say_so(world):
    eid = await world.create()
    await world.end_season()
    results = last_view(await world.run("results"))
    form = (await world.run("edit")).response.last("modal")["modal"]
    preview = last_view(await world.submit(form))
    await repo.delete_event(world.db, eid)
    assert views.GONE in said(await world.press(results, "Post winners"))
    assert views.GONE in said(await world.press(preview, "Save"))


# ------------------------------------------------------------------ decisions, players, settings


async def test_counting_someone_waits_for_the_season_to_end(world):
    await world.create()
    with pytest.raises(ResolveError, match="season"):
        await world.run("decide", "#PQ0", "count")
    it = await world.run("decide", "#PQ0", "skip")  # skipping works any time
    assert "**Alice**" in said(it)
    message = next(iter(world.post.messages.values()))
    assert "Skipped by the leaders: **Alice**" in shows(message)
    await world.run("decide", "#PQ0", "rules")
    assert "Skipped" not in shows(message)


async def test_deciding_about_a_player_without_a_rank_says_it_gives_no_place(world):
    await world.create()
    await world.end_season()
    assert "Dan" in said(await world.run("results"))  # not in the final ranking
    it = await world.run("decide", "#PQ9", "count")
    nothing = "so there's no place or prize to give."
    assert f"**Dan** counts, but isn't in the game's final ranking, {nothing}" in said(it)
    assert "**Dan** · counted by <@9>" in said(await world.run("results"))  # it's kept, and listed
    assert "moves up" not in said(await world.run("decide", "#PQ9", "skip"))
    assert "whatever the rules say" in said(await world.run("decide", "#PQ0", "count"))
    it = await world.run("decide", "#PQ0", "skip")
    assert "**Alice** is skipped, and everyone below moves up a place." in said(it)
    await world.db.execute("DELETE FROM season_finishes")  # before the game has published it
    it = await world.run("decide", "#PQ9", "count")
    assert f"**Dan** counts, but has no rank yet, {nothing}" in said(it)


async def test_decide_and_remove_need_a_player_in_the_event(world):
    await world.create()
    for run in (("decide", "#PYL", "skip"), ("remove", "#PYL")):
        with pytest.raises(ResolveError, match="isn't in"):
            await world.run(*run)


async def test_adding_and_removing_players(world):
    await world.create(players="Alice")
    it = await world.run("add", "Bob, Cara, Alice")
    assert "**Bob**" in said(it) and "Already" in said(it) and "**Alice**" in said(it)
    message = next(iter(world.post.messages.values()))
    assert "Cara" in shows(message)
    await world.run("remove", "#PQ8")
    assert "Cara" not in shows(message)
    with pytest.raises(ResolveError, match="nobody"):
        await world.run("add", "nobody at all")


async def test_a_link_from_the_game_stands_for_its_player_beside_a_name(world):
    await world.create(players="Alice")
    it = await world.run("add", f"{player_link('#PQ2')}, Cara")
    assert "**Bob**" in said(it) and "**Cara**" in said(it)


async def _save_edit(world, *channels, typed=None, **options):
    it = await world.run("edit", *channels, **options)
    it = await world.submit(it.response.last("modal")["modal"], **(typed or {}))
    return await world.press(last_view(it), "Save")


async def test_a_change_after_the_winners_were_posted_says_their_post_stays(world):
    await world.create()
    old = "The winners' post still has the old list: press **Update winners** in `/pushevent results`."
    assert old not in said(await world.run("remove", "#PQ9"))
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    for run in (("decide", "#PQ0", "skip"), ("remove", "#PQ0")):
        assert old in said(await world.run(*run)), run
    assert old not in said(await world.run("add", "Alice"))  # as they were posted again
    assert "**Update winners**" in said(await _save_edit(world))


async def test_editing_starts_from_what_was_typed_and_keeps_the_players(world):
    eid = await world.create(note="Old note")
    form = (await world.run("edit")).response.last("modal")["modal"]
    assert (form.clan_prizes.default, form.rank_prizes.default) == (PRIZES, RANKS)
    assert (form.days.default, form.note.default, form.players) == ("14", "Old note", None)
    typed = dict(clan_prizes="1st $99", rank_prizes="", days="7", note="New note")
    it = await world.submit(form, **typed)
    assert (await world.event(eid)).days_required == 14  # not before Save
    await world.press(last_view(it), "Save")
    event = await world.event(eid)
    assert (event.days_required, event.note, event.rank_prizes) == (7, "New note", ())
    assert len(await repo.entrants(world.db, eid)) == 4
    message = next(iter(world.post.messages.values()))
    assert "$99" in shows(message) and len(world.post.sent) == 1


async def test_a_new_channel_moves_the_standings(world):
    eid = await world.create()
    old = next(iter(world.post.messages.values()))
    other = Channel(300)
    world.bot.channels[300] = other
    form = (await world.run("edit", other)).response.last("modal")["modal"]
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes=RANKS, days="14", note="")
    await world.press(last_view(it), "Save")
    event = await world.event(eid)
    assert event.channel_id == 300 and event.message_id in other.messages and old.deleted


async def test_when_the_new_channel_refuses_the_old_post_stays(world):
    eid = await world.create()
    before = await world.event(eid)
    other = Channel(300)
    world.bot.channels[300] = other
    form = (await world.run("edit", other)).response.last("modal")["modal"]
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes=RANKS, days="14", note="")
    other.down = True
    pressed = await world.press(last_view(it), "Save")
    assert "<#300>" in said(pressed)
    after = await world.event(eid)
    assert (after.channel_id, after.message_id) == (before.channel_id, before.message_id)
    assert not world.post.messages[before.message_id].deleted


async def test_delete_asks_first_and_keeps_the_winners(world):
    eid = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    event = await world.event(eid)
    it = await world.run("delete")
    assert await world.event(eid) is not None
    await world.press(it.response.last("send")["view"], "Delete event")
    assert await world.event(eid) is None
    assert world.post.messages[event.message_id].deleted
    assert not world.post.messages[event.winners_message_id].deleted


async def test_every_command_but_a_players_place_is_for_managers_only(world):
    """The other tests call the commands directly, which skips @manager."""
    commands = list(cog_mod.PushEvents.pushevent.walk_commands())
    assert len(commands) == 8
    for command in commands:
        if command.name == "place":
            assert not command.checks
            continue
        assert command.checks, command.name
        with pytest.raises(MissingManagerRole):
            for check in command.checks:
                await check(world.act(PLAYER))


async def test_only_managers_can_confirm_a_deletion(world):
    eid = await world.create()
    view = (await world.run("delete")).response.last("send")["view"]
    await world.press(view, "Delete event", user=PLAYER)
    assert await world.event(eid) is not None


async def test_decide_says_what_it_did_and_the_results_who_did_it(world):
    await world.create()
    await world.end_season()
    assert "**Alice** counts" in said(await world.run("decide", "#PQ0", "count"))
    assert "rules decide about **Alice**" in said(await world.run("decide", "#PQ0", "rules"))
    assert "**Alice** is skipped" in said(await world.run("decide", "#PQ0", "skip"))
    assert "**Alice** · skipped by <@9>" in said(await world.run("results"))


async def test_a_decision_says_where_it_shows_and_for_which_season(world):
    """It's public at once, and with two events open it could have been the wrong one."""
    await world.create()
    shown = "The standings in <#100> show it now."
    it = await world.run("decide", "#PQ0", "skip")
    assert shown in said(it)
    assert "Nov 30 – Dec 28, 2026" in embeds(it.followup.sent[-1][1])[0].footer.text
    assert shown not in said(await world.run("decide", "#PQ9", "skip"))  # no rank: nothing to see there
    assert shown in said(await world.run("remove", "#PQ9"))
    await next(iter(world.post.messages.values())).delete()
    assert shown not in said(await world.run("add", "Dan"))


async def test_a_change_the_standings_couldnt_show_says_so(world):
    await world.create()
    shown = "The standings in <#100> show it now."
    failed = "I couldn't update the standings in <#100>: check my permissions there."
    message = next(iter(world.post.messages.values()))
    _refuse_edits(message)
    it = await world.run("remove", "#PQ8")
    assert failed in said(it) and shown not in said(it)
    del message.edit  # allowed again
    assert shown in said(await world.run("remove", "#PQ2"))
    del world.bot.channels[POST]
    it = await world.run("decide", "#PQ0", "skip")
    assert failed in said(it) and shown not in said(it)


async def test_a_change_the_leaders_post_couldnt_show_says_so(world):
    """It's the list they pay from."""
    await world.create()
    await world.end_season()
    await world.tick()
    failed = "I couldn't update the leaders' results in <#200>: check my permissions there."
    message = next(iter(world.leaders.messages.values()))
    _refuse_edits(message)
    assert failed in said(await world.run("decide", "#PQ0", "skip"))
    assert failed in said(await _save_edit(world, typed={"clan_prizes": "1st $99"}))
    del message.edit  # allowed again
    assert failed not in said(await world.run("decide", "#PQ0", "rules"))
    assert failed not in said(await _save_edit(world, typed={"clan_prizes": "1st $50"}))


async def test_skipping_someone_who_was_out_anyway_moves_nobody_up(world):
    await world.create()
    await world.end_season(members={tag: m for tag, m in MEMBERS.items() if tag != "#PQ0"})
    await world.db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
        "VALUES (?, '#PQ0', 'leave', '2026-12-26T12:00:00+00:00', '2026-12-26T11:58:00+00:00')",
        (CLAN,),
    )
    assert "**Alice** · not in the clan at the" in said(await world.run("results"))
    it = await world.run("decide", "#PQ0", "skip", reason="Left on Saturday")
    assert "**Alice** is skipped." in said(it)
    assert "everyone below moves up a place" in said(await world.run("decide", "#PQ2", "skip"))
    it = await world.run("decide", "#PQ2", "skip", reason="Asked to be left out")  # skipped already
    assert "**Bob** is skipped." in said(it)


async def test_players_are_picked_by_tag_or_whole_name(world):
    eid = await world.create()
    await repo.add_players(world.db, eid, [("#PYL", "alice")], LEADER, MID)
    event = await world.event(eid)
    assert (await cog_mod.pick_entrant(world.db, event, "bob")).tag == "#PQ2"
    assert (await cog_mod.pick_entrant(world.db, event, " #pyl ")).tag == "#PYL"
    with pytest.raises(ResolveError, match="#PQ0.*#PYL"):  # two of that name
        await cog_mod.pick_entrant(world.db, event, "Alice")
    with pytest.raises(ResolveError, match="isn't in"):
        await cog_mod.pick_entrant(world.db, event, "Bo")


async def test_add_is_all_or_nothing_and_has_a_limit(world, monkeypatch):
    eid = await world.create(players="Alice")
    shown = said(await world.run("results"))
    assert "In Legend I but not in the event (2)" in shown and "**Bob**" in shown and "**Cara**" in shown
    with pytest.raises(ResolveError, match="#PYL"):  # the fake API knows nobody
        await world.run("add", "#PQ2 #PYL")
    monkeypatch.setattr(views, "MAX_PLAYERS", 2)
    with pytest.raises(ResolveError, match="2 players"):
        await world.run("add", "Bob, Cara")
    assert len(await repo.entrants(world.db, eid)) == 1


async def test_adding_names_and_tags_together(world):
    eid = await world.create(players="Alice")
    await world.run("add", "Bob, #PQ8")
    assert {e.name for e in await repo.entrants(world.db, eid)} == {"Alice", "Bob", "Cara"}


async def test_add_nobody(world):
    await world.create()
    for typed in (",", " "):
        with pytest.raises(ResolveError, match="Nobody was added"):
            await world.run("add", typed)


async def test_a_wrong_list_of_players_is_told_whole_and_a_long_one_looks_nobody_up(world):
    await world.create(players="Alice")
    with pytest.raises(ResolveError) as e:
        await world.run("add", ", ".join(f"#PY{a}" for a in "0289PYLQGRJC"))  # unknown to the game
    assert str(e.value).count("isn't a player") == 12
    looked_up = []
    world.bot.coc.get_player = looked_up.append
    many = ",".join(f"#P{a}{b}0" for a in "0289PYLQGRJCUV" for b in "0289PY")  # 84
    with pytest.raises(ResolveError, match="75 players"):
        await world.run("add", many)
    assert looked_up == []


async def test_a_player_or_an_event_that_is_gone_meanwhile(world, monkeypatch):
    """Two leaders at once: the second hears that nothing happened, not that it did."""
    real = repo.entrants

    async def then_gone(db, event_id):
        found = await real(db, event_id)
        await repo.delete_event(db, event_id)
        return found

    for run in (("remove", "#PQ0"), ("decide", "#PQ0", "skip"), ("add", "#PQ0"), ("add", "#PQ8")):
        await world.create(players="Alice\nBob")
        monkeypatch.setattr(repo, "entrants", then_gone)
        with pytest.raises(ResolveError, match="no longer exists|any more"):
            await world.run(*run)
        monkeypatch.setattr(repo, "entrants", real)

    async def then_taken_out(db, event_id):
        found = await real(db, event_id)
        await repo.remove_player(db, event_id, "#PQ0")
        return found

    eid = await world.create(players="Alice\nBob")
    for run in (("remove", "#PQ0"), ("decide", "#PQ0", "skip")):
        await repo.add_players(world.db, eid, [("#PQ0", "Alice")], LEADER, MID)
        monkeypatch.setattr(repo, "entrants", then_taken_out)
        with pytest.raises(ResolveError, match="Alice.*any more"):
            await world.run(*run)
        monkeypatch.setattr(repo, "entrants", real)


async def test_the_form_opens_with_what_was_last_saved(world):
    await world.create()
    await _save_edit(world, typed={"clan_prizes": "1st $99", "rank_prizes": "Top 10 $5"})
    form = (await world.run("edit")).response.last("modal")["modal"]
    assert (form.clan_prizes.default, form.rank_prizes.default) == ("1st $99", "Top 10 $5")


async def test_the_preview_of_an_edit_knows_the_event_is_public(world):
    await world.create()
    shown = said(await world.submit((await world.run("edit")).response.last("modal")["modal"]))
    assert "**Save** updates the standings in <#100>." in shown and "**Post it**" not in shown
    other = world.bot.channels[300] = Channel(300)
    shown = said(await world.submit((await world.run("edit", other)).response.last("modal")["modal"]))
    assert "**Save** moves the standings from <#100> to <#300>." in shown


async def test_an_edit_that_wasnt_saved_isnt_the_next_events_draft(world):
    eid = await world.create()
    await world.submit((await world.run("edit")).response.last("modal")["modal"], note="Hi")
    await repo.delete_event(world.db, eid)
    assert "#PQ0 Alice" in (await world.form()).players.default


async def test_leaders_cant_take_back_each_others_changes_unseen(world):
    eid = await world.create()
    late = (await world.run("edit")).response.last("modal")["modal"]
    await _save_edit(world, typed={"clan_prizes": "1st $99"})
    it = await world.press(last_view(await world.submit(late, note="Hi")), "Save")
    event = await world.event(eid)
    assert (event.clan_text, event.note) == ("1st $99", None) and "so nothing was saved" in said(it)


async def test_editing_the_leaders_channel_and_the_cwl_check(world):
    eid = await world.create()
    await world.end_season()
    await world.tick()
    old = next(iter(world.leaders.messages.values()))
    other = world.bot.channels[300] = Channel(300, private=True)
    await _save_edit(world, leaders_channel=other)
    event = await world.event(eid)
    assert (event.channel_id, event.leaders_channel_id, event.cwl_check) == (POST, 300, True)
    assert old.deleted and len(other.sent) == 1 and event.leaders_message_id in other.messages
    await _save_edit(world, cwl_check=False)
    assert not (await world.event(eid)).cwl_check
    await _save_edit(world)  # left out: it stays off
    assert not (await world.event(eid)).cwl_check


@pytest.mark.parametrize("moved", [True, False])
async def test_saving_sends_results_that_had_failed(world, moved):
    await world.create()
    await world.end_season()
    world.leaders.down = True
    await world.tick()
    other = world.bot.channels[300] = Channel(300, private=True)
    world.leaders.down = False
    world.at(OVER + timedelta(minutes=5))
    it = await _save_edit(world, **({"leaders_channel": other} if moved else {}))
    channel = other if moved else world.leaders
    assert len(channel.sent) == 1 and f"The leaders' results are in <#{channel.id}>." in said(it)


async def test_a_leaders_channel_changed_while_the_results_are_being_sent(world, monkeypatch):
    eid = await world.create()
    await world.end_season()
    other = world.bot.channels[300] = Channel(300, private=True)
    sending, go_on = _slow_posts(monkeypatch)
    loop = asyncio.create_task(world.tick())
    await sending.wait()  # on their way to the old channel
    save = asyncio.create_task(_save_edit(world, leaders_channel=other))
    await asyncio.sleep(0.05)
    go_on.set()
    await asyncio.gather(loop, save)
    assert all(m.deleted for m in world.leaders.messages.values()) and len(other.sent) == 1
    assert (await world.event(eid)).leaders_message_id in other.messages


async def test_an_event_deleted_while_its_post_moves_leaves_no_post(world, monkeypatch):
    event = await world.event(await world.create())
    other = world.bot.channels[300] = Channel(300)
    sending, go_on = _slow_posts(monkeypatch)
    save = asyncio.create_task(_save_edit(world, other))
    await sending.wait()  # the standings are on their way to the new channel
    delete = asyncio.create_task(views.delete_event(world.bot, event))
    await asyncio.sleep(0.05)
    go_on.set()
    await asyncio.gather(save, delete)
    assert len(other.sent) == 1
    assert all(m.deleted for c in (world.post, other) for m in c.messages.values())


async def test_an_old_post_that_cant_be_deleted_is_left_to_the_leader(world):
    await world.create()
    (old,) = world.post.messages.values()
    _refuse(old, "delete")
    left = "I couldn't delete the old post in <#100>: please delete it yourself."
    other = world.bot.channels[300] = Channel(300)
    assert left in said(await _save_edit(world, other))
    (moved,) = other.messages.values()
    _refuse(moved, "delete")
    it = await world.run("delete")
    done = await world.press(it.response.last("send")["view"], "Delete event")
    assert left.replace("100", "300") in said(done)


async def test_an_old_post_someone_else_deleted_is_no_problem(world):
    await world.create()
    await next(iter(world.post.messages.values())).delete()
    other = world.bot.channels[300] = Channel(300)
    assert "delete it yourself" not in said(await _save_edit(world, other))


async def test_a_failed_deletion_is_logged_as_one(world, monkeypatch, caplog):
    await world.create()
    it = await world.run("delete")

    async def boom(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(views, "delete_event", boom)
    await world.press(it.response.last("send")["view"], "Delete event")
    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert logged == ["Delete event: the confirmed action failed"]


# ------------------------------------------------------------------ which event


async def test_commands_need_an_event_of_this_server(world):
    eid = await world.create()
    elsewhere = Guild(gid=2)
    for run in (("results",), ("remove", "#PQ0"), ("add", "Bob"), ("decide", "#PQ0", "skip"), ("delete",)):
        with pytest.raises(ResolveError):
            await world.run(*run, guild=elsewhere, event=str(eid))
        with pytest.raises(ResolveError, match="No push event"):
            await world.run(*run, guild=elsewhere)
    assert len(await repo.entrants(world.db, eid)) == 4


async def test_with_several_open_events_it_asks_which_one(world):
    first = await world.create()
    form = await world.form(season="next")
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes="", players="Alice")
    await world.press(last_view(it), "Post it")
    with pytest.raises(ResolveError, match="Nov 30 – Dec 28") as e:
        await world.run("results")
    assert "Dec 28 – Jan 25" in str(e.value) and "event" in str(e.value)
    assert "If it ended now" in said(await world.run("results", event=str(first)))
    choices = await cog_mod.event_autocomplete(world.act(), "")
    assert [c.name for c in choices] == [
        "Test Clan · Dec 28 – Jan 25, 2027",
        "Test Clan · Nov 30 – Dec 28, 2026",
    ]
    assert choices[1].value == str(first)


async def test_a_settled_event_gives_way_to_the_running_one(world):
    first = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    form = await world.form(season="this")  # the season that has just begun
    it = await world.submit(form, clan_prizes=PRIZES, rank_prizes="", players="Alice")
    await world.press(last_view(it), "Post it")
    with pytest.raises(ResolveError, match="Which"):  # January's CWL can still cost someone a prize
        await world.run("results")
    await world.tick(repo.cwl_check_at(SEASON))
    assert (await world.event(first)).cwl_sent
    with pytest.raises(ResolveError, match="Which"):  # its CWL check says to skip someone with this
        await world.run("decide", "#PQ0", "skip")
    world.at(repo.cwl_check_at(SEASON) + timedelta(days=7))
    assert "Dec 28 – Jan 25" in said(await world.run("results"))
    second = next(e.id for e in await repo.list_events(world.db, 1) if e.id != first)
    await repo.delete_event(world.db, second)
    assert "Nov 30 – Dec 28" in said(await world.run("results"))


async def test_player_choices_are_the_events_players(world):
    await world.create(players="Alice\nBob")
    choices = await cog_mod.entrant_autocomplete(world.act(event=None), "")
    assert [(c.name, c.value) for c in choices] == [("Alice (#PQ0)", "#PQ0"), ("Bob (#PQ2)", "#PQ2")]
    assert [c.value for c in await cog_mod.entrant_autocomplete(world.act(event=None), "bo")] == ["#PQ2"]
    assert await cog_mod.entrant_autocomplete(world.act(event="999"), "") == []


async def test_choices_are_of_this_server_and_event(world):
    choices = await cog_mod.season_autocomplete(world.act(), "next")
    assert [c.value for c in choices] == ["2026-12-28"]
    event = await world.event(await world.create())
    eve = [(f"#Q{i}", f"Eve {i}") for i in range(30)]
    await repo.delete_event(world.db, event.id)
    other = await repo.create_event(world.db, views.replace(event, id=None, clan_tag="#OTHER"), eve, 9, MID)
    await world.create()  # another clan's event for this season isn't in the way
    assert await cog_mod.event_autocomplete(world.act(guild=Guild(gid=2)), "") == []
    choices = await cog_mod.entrant_autocomplete(world.act(event=str(other)), "")
    assert len(choices) == 25 and all(c.name.startswith("Eve") for c in choices)
    (mine,) = [e.id for e in await repo.list_events(world.db) if e.clan_tag == CLAN]
    choices = await cog_mod.entrant_autocomplete(world.act(event=str(mine)), "")
    assert [c.name.split()[0] for c in choices] == ["Alice", "Bob", "Cara", "Dan"]


async def test_player_choices_are_everyones_while_the_event_isnt_picked(world):
    """Two events are open: picking the player first mustn't show an empty list."""
    await world.create(players="Alice\nBob")
    it = await world.submit(await world.form(season="next"), clan_prizes=PRIZES, players="Cara\nAlice")
    await world.press(last_view(it), "Post it")
    choices = await cog_mod.entrant_autocomplete(world.act(event=None), "")
    assert sorted(c.value for c in choices) == ["#PQ0", "#PQ2", "#PQ8"]


async def test_the_cwl_posts_advice_doesnt_hit_the_next_seasons_event(world):
    """Every season: December's CWL check comes out while January's event is running."""
    old = await world.create()
    await world.end_season()
    await world.press(last_view(await world.run("results")), "Post winners")
    form = await world.form()  # the season that has just begun
    await world.press(last_view(await world.submit(form, clan_prizes=PRIZES)), "Post it")
    await world.tick(repo.cwl_check_at(SEASON))
    assert "`/pushevent decide`" in text(embeds(world.leaders.sent[-1][1])[0])
    with pytest.raises(ResolveError, match="Which push event"):
        await world.run("decide", "#PQ2", "skip")
    for event in await repo.list_events(world.db, 1):
        assert {e.decision for e in await repo.entrants(world.db, event.id)} == {None}
    it = await world.run("decide", "#PQ2", "skip", event=str(old))
    (reply,) = embeds(it.followup.sent[-1][1])
    assert "Nov 30 – Dec 28" in reply.footer.text


async def test_what_makes_an_event_settled(world):
    event = await world.event(await world.create())
    check, week, day = repo.cwl_check_at(SEASON), timedelta(days=7), timedelta(days=1)
    for posted, cwl_check, cwl_sent, now, done in (
        (None, True, True, check + week, False),
        ("[1]", True, False, check + week, False),
        ("[1]", True, True, check + 6 * day, False),  # leaders may still have to act on it
        ("[1]", True, True, check + week, True),
        ("[]", True, False, SEASON.end + 2 * day, True),  # nobody won, so no check comes
        ("[1]", False, False, SEASON.end + day, False),  # the game may still correct its ranking
        ("[1]", False, False, SEASON.end + 2 * day, True),
    ):
        event = views.replace(event, posted=posted, cwl_check=cwl_check, cwl_sent=cwl_sent)
        assert cog_mod.settled(event, now) is done, (posted, cwl_check, cwl_sent, now)


# ------------------------------------------------------------------ without a public channel


@pytest.fixture
async def private(world):
    """The same server, whose leaders set events up without a public channel."""
    world.leaders_only = True
    return world


async def _pick(world, asked, channel, user=LEADER):
    """Pick a channel in the menu that ``asked`` where to post the winners."""
    picker, it = last_view(asked), world.act(user)
    picker.channel_select._values = [NS(id=channel.id, type=discord.ChannelType.text)]
    await picker.pick(it)
    return it


async def _ask(world, label="Post winners"):
    """Press the button under the results of an event without a public channel."""
    it = await world.press(last_view(await world.run("results")), label)
    assert "📨 Where should I post **the winners**?" in said(it)
    return it


async def test_without_a_public_channel_everything_goes_to_the_leaders(private):
    it, view = await private.preview()
    assert "**Post it** puts the standings in <#200>. The results go there too after the season." in said(it)
    assert "Whoever can read <#200> sees everything, with the reasons and Discord names." in said(it)
    assert "The winners' post only goes out when you press **Post winners**." in said(it)
    assert "Worth a look" not in said(it)
    done = await private.press(view, "Post it")
    assert "Posted the standings in <#200>." in said(done) and "The leaders' results go there too" in said(
        done
    )
    await private.end_season()
    await private.tick()
    await private.tick(SEASON.end + timedelta(days=40))
    titles = [embeds(kw)[0].title for _, kw in private.leaders.sent]
    assert [t.split(" · ")[0] for t in titles] == ["Push event", "Push event results", "Push event CWL check"]
    assert private.post.sent == []


@pytest.mark.parametrize(
    ("now", "says"),
    [
        (
            SEASON.end + timedelta(minutes=5),
            "go there too once the game has published the season's final rank",
        ),
        (OVER, "**Post it** puts the standings and the leaders' results in <#200>."),
    ],
)
async def test_the_preview_says_where_the_results_of_a_season_thats_over_go(private, now, says):
    if now == OVER:
        await private.end_season()
    private.at(now)
    form = await private.form(season="last")
    it = await private.submit(form, clan_prizes=PRIZES)
    assert says in said(it) and "Whoever can read <#200> sees everything" in said(it)


async def test_the_winners_go_where_a_leader_says(private):
    eid = await private.create()
    await private.end_season()
    await private.tick()
    before = len(private.leaders.sent)
    it = await private.run("results")
    assert "The winners aren't posted yet. **Post winners** asks you where they go, and **Copy as" in said(it)
    results = text(embeds(private.leaders.sent[-1][1])[0])
    assert "Check the winners, then post them from `/pushevent results` or copy them for your own" in results
    asked = await private.press(last_view(it), "Post winners")
    assert "📨 Where should I post **the winners**?" in said(asked)
    assert (await private.event(eid)).posted is None and private.post.sent == []
    done = await _pick(private, asked, private.post)
    assert "Posted the winners in <#100>." in said(done) and done.original_edits[-1]["view"] is None
    event = await private.event(eid)
    assert (event.winners_channel_id, event.channel_id) == (POST, LEADERS)
    assert "Alice" in text(embeds(private.post.sent[-1][1])[0]) and len(private.leaders.sent) == before
    # The standings link to it, and the results it was asked from say where it is.
    assert str(event.winners_message_id) in shows(private.leaders.messages[event.message_id])
    assert "are posted in <#100>, and nothing has changed since" in said(asked)
    labels = [b.label for b in asked.original_edits[-1]["view"].children]
    assert labels == ["Update winners", "Post full results here", "Copy as text"]


async def test_public_winners_are_updated_without_asking_again(private):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.post)
    await private.run("decide", "#PQ0", "skip")
    it = await private.press(last_view(await private.run("results")), "Update winners")
    assert "Updated the winners in <#100>." in said(it) and len(private.post.sent) == 1
    event = await private.event(eid)
    assert "Alice" not in shows(private.post.messages[event.winners_message_id])
    # Deleted: a leader says where it goes, as for the first one.
    private.post.messages[event.winners_message_id].deleted = True
    it = await private.run("results")
    assert "If the post was deleted, **Update winners** asks you where to post it." in said(it)
    it = await _pick(private, await _ask(private, "Update winners"), private.post)
    assert "Posted the winners in <#100> again." in said(it) and len(private.post.sent) == 2


async def test_winners_whose_channel_is_gone_are_asked_about_again(private):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.post)
    del private.bot.channels[POST]
    other = private.bot.channels[300] = Channel(300)
    await _pick(private, await _ask(private, "Update winners"), other)
    assert (await private.event(eid)).winners_channel_id == 300 and len(other.sent) == 1


async def test_winners_in_the_leaders_channel_can_still_go_public(private):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.leaders)
    first = await private.event(eid)
    assert first.winners_channel_id == LEADERS
    it = await private.run("results")
    assert "**Update winners** asks you for a channel, so they can still go public." in said(it)
    # A correction can stay there too: it's edited in place.
    await private.run("decide", "#PQ0", "skip")
    it = await private.run("results")
    assert "**Update winners** asks you for a channel, then corrects the post or moves it there." in said(it)
    done = await _pick(private, await _ask(private, "Update winners"), private.leaders)
    assert "Updated the winners in <#200>." in said(done)
    assert (await private.event(eid)).winners_message_id == first.winners_message_id
    done = await _pick(private, await _ask(private, "Update winners"), private.post)
    event = await private.event(eid)
    assert event.winners_channel_id == POST and "Moved the winners to <#100>." in said(done)
    assert private.leaders.messages[first.winners_message_id].deleted


async def test_winners_in_the_leaders_channel_follow_the_standings_when_those_go_public(private):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.leaders)
    first = await private.event(eid)
    await _save_edit(private, private.post)
    it = await private.run("results")
    view = last_view(it)
    assert "**Update winners** moves the post to <#100>." in said(it)
    assert button(view, "Update winners").style is discord.ButtonStyle.success
    done = await private.press(view, "Update winners")
    assert "Moved the winners to <#100>." in said(done)
    assert (await private.event(eid)).winners_channel_id == POST
    assert private.leaders.messages[first.winners_message_id].deleted


async def test_a_channel_that_wont_do_can_be_replaced_by_another(private):
    eid = await private.create()
    await private.end_season()
    asked = await _ask(private)
    private.post.down = True
    with pytest.raises(ResolveError, match="<#100>"):
        await _pick(private, asked, private.post)
    with pytest.raises(ResolveError, match="can't see that channel"):
        await _pick(private, asked, Channel(400))
    assert (await private.event(eid)).posted is None
    other = private.bot.channels[300] = Channel(300)
    await _pick(private, asked, other)
    assert (await private.event(eid)).winners_channel_id == 300


async def test_the_winners_only_go_where_the_leader_and_the_bot_may_post(private, monkeypatch):
    eid = await private.create()
    await private.end_season()
    asked = await _ask(private)
    private.post.down = True
    with pytest.raises(ResolveError, match=r"I can't post in <#100>: I'm missing \*\*View Channel"):
        await _pick(private, asked, private.post)
    private.post.down = False

    # The leader can't write there, but the bot can.
    monkeypatch.setattr(discord, "Member", FakeMember)
    rights, none = private.post.permissions_for, discord.Permissions.none()
    monkeypatch.setattr(
        private.post, "permissions_for", lambda who: none if isinstance(who, FakeMember) else rights(who)
    )
    with pytest.raises(
        ResolveError, match="You can't send messages in <#100>, so I won't post there for you"
    ):
        await _pick(private, asked, private.post)
    assert (await private.event(eid)).posted is None and private.post.sent == []


async def test_the_winners_are_posted_even_when_the_results_were_closed_meanwhile(private):
    """The leader is asked for a channel in a message of its own, and may close the results before."""
    eid = await private.create()
    await private.end_season()
    asked = await _ask(private)

    async def closed(**kw):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Message")

    asked.edit_original_response = closed
    done = await _pick(private, asked, private.post)
    assert "Posted the winners in <#100>." in said(done) and done.original_edits[-1]["view"] is None
    assert (await private.event(eid)).winners_channel_id == POST and len(private.post.sent) == 1


async def test_only_managers_can_say_where(private):
    eid = await private.create()
    await private.end_season()
    asked = await _ask(private)
    with pytest.raises(MissingManagerRole):
        await _pick(private, asked, private.post, user=PLAYER)
    assert (await private.event(eid)).posted is None


async def test_winners_that_changed_while_a_leader_was_asked_arent_posted(private):
    eid = await private.create()
    await private.end_season()
    asked = await _ask(private)
    await private.run("decide", "#PQ0", "skip")
    with pytest.raises(ResolveError, match="The results have changed since you opened them"):
        await _pick(private, asked, private.post)
    assert (await private.event(eid)).posted is None and private.post.sent == []


async def test_a_new_leaders_channel_takes_the_standings_along(private):
    eid = await private.create()
    old = (await private.event(eid)).message_id
    other = private.bot.channels[300] = Channel(300, private=True)
    await _save_edit(private, leaders_channel=other)
    event = await private.event(eid)
    assert (event.channel_id, event.leaders_channel_id) == (300, 300)
    assert len(other.sent) == 1 and private.leaders.messages[old].deleted


async def test_the_standings_can_go_public_and_back(private):
    eid = await private.create()
    await _save_edit(private, private.post)
    event = await private.event(eid)
    assert (event.channel_id, event.leaders_channel_id) == (POST, LEADERS) and event.public
    other = private.bot.channels[300] = Channel(300, private=True)
    await _save_edit(private, leaders_channel=other)  # public standings stay where they are
    event = await private.event(eid)
    assert (event.channel_id, event.leaders_channel_id) == (POST, 300)
    await _save_edit(private, other)
    assert not (await private.event(eid)).public


async def test_an_event_leaders_announce_themselves_gives_way_to_the_next_one(private):
    """Nobody presses Post winners for it, so nothing else would tell that it's done."""
    event = await private.event(await private.create())
    checked = views.replace(event, cwl_sent=True)
    late = repo.cwl_check_at(event.season) + cog_mod.ACT_WITHIN
    assert cog_mod.settled(checked, late) and not cog_mod.settled(checked, late - timedelta(minutes=1))
    assert not cog_mod.settled(event, late)  # the CWL check hasn't been sent
    public = views.replace(checked, channel_id=POST)
    assert not cog_mod.settled(public, late)  # its winners are still to be posted
    shown = views.replace(public, posted="[1]", winners_channel_id=LEADERS)
    assert not cog_mod.settled(shown, late)  # only the leaders have seen them


@pytest.mark.parametrize(("cwl_check", "results"), [(False, "[1]"), (True, "[]")])
@pytest.mark.parametrize("posted", [False, True])
async def test_leaders_get_a_week_when_no_cwl_check_comes(private, cwl_check, results, posted):
    """It's off, or nobody won: the results are the last thing that asks them to announce the winners."""
    event = views.replace(await private.event(await private.create()), cwl_check=cwl_check)
    if posted:  # only for the leaders so far
        event = views.replace(event, posted=results, winners_channel_id=LEADERS)
    week = SEASON.end + cog_mod.ACT_WITHIN
    assert not cog_mod.settled(event, week)  # the results aren't out
    out = views.replace(event, results_shown=results)
    assert cog_mod.settled(out, week) and not cog_mod.settled(out, week - timedelta(minutes=1))


async def test_last_seasons_decision_doesnt_hit_the_next_event_when_no_cwl_check_comes(private):
    form = await private.form(cwl_check=False)
    await private.press(last_view(await private.submit(form, clan_prizes=PRIZES)), "Post it")
    await private.end_season()
    await private.tick()
    private.leaders_only = False
    form = await private.form()  # the season that has just begun
    await private.press(last_view(await private.submit(form, clan_prizes=PRIZES)), "Post it")
    private.at(SEASON.end + timedelta(days=3))  # nobody has posted the winners yet
    with pytest.raises(ResolveError, match="Which push event"):
        await private.run("decide", "#PQ2", "skip")
    private.at(SEASON.end + cog_mod.ACT_WITHIN)
    assert "Dec 28 – Jan 25" in said(await private.run("results"))


async def test_a_leaders_channel_everyone_reads_isnt_called_private(private):
    private.leaders.private = False
    it, _ = await private.preview()
    assert "Everyone can read <#200>, where the leaders' results go." in said(it)
    assert "Nothing is public" not in said(it)
    await private.press(last_view(it), "Post it")
    await private.end_season()
    assert "Nothing is public" not in said(await private.run("results"))


async def test_an_edit_says_who_will_see_the_results(world):
    async def preview(*channels, **options):
        it = await world.run("edit", *channels, **options)
        return said(await world.submit(it.response.last("modal")["modal"]))

    await world.create()
    other = world.bot.channels[300] = Channel(300, private=True)
    who = "Whoever can read <#300> sees everything, with the reasons and Discord names."
    assert who not in await preview(leaders_channel=other)  # the standings stay where everyone reads them
    both = await preview(other, leaders_channel=other)
    assert who in both and "To leave the standings" not in both
    await _save_edit(world, other, leaders_channel=other)
    assert "sees everything" not in await preview()  # nothing moves
    new = world.bot.channels[400] = Channel(400, private=True)
    moves = "**Save** moves the standings from <#300> to <#400>, and the leaders' results go there too. "
    stays = " To leave the standings in <#300>, pick it as `channel` too."
    assert moves + who.replace("300", "400") + stays in await preview(leaders_channel=new)
    apart = "from <#300> to <#100>; the leaders' results go to <#400> instead of <#300>."
    assert f"**Save** moves the standings {apart}" in await preview(world.post, leaders_channel=new)


@pytest.mark.parametrize("public", [True, False])
async def test_winners_only_the_leaders_saw_can_be_posted_after_their_channel_changed(private, public):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.leaders)
    first = await private.event(eid)
    other = private.bot.channels[300] = Channel(300, private=True)
    it = await private.run("edit", *([private.post] if public else []), leaders_channel=other)
    it = await private.submit(it.response.last("modal")["modal"])
    assert "It also deletes the winners' post in <#200>, so that you can post them again." in said(it)
    assert "The leaders still have to confirm the winners." in said(it) and "See the winners" not in said(it)
    done = await private.press(last_view(it), "Save")
    assert private.leaders.messages[first.winners_message_id].deleted
    assert "The winners aren't posted any more: `/pushevent results` posts them again." in said(done)
    event = await private.event(eid)
    kept = (event.posted, event.winners_channel_id, event.winners_message_id, event.winners_changed_at)
    assert kept == (None,) * 4 and event.cwl_noted is None
    if public:
        await private.press(last_view(await private.run("results")), "Post winners")
    else:
        await _pick(private, await _ask(private), private.post)
    assert (await private.event(eid)).winners_channel_id == POST


@pytest.mark.parametrize("leaders", [POST, LEADERS, 300])
@pytest.mark.parametrize("public", [POST, LEADERS, 300])
async def test_the_winners_stay_wherever_the_event_still_is(private, public, leaders):
    """They were posted in the only channel it had. If that's the public one now, that's where they belong."""
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.leaders)
    first = await private.event(eid)
    private.bot.channels[300] = Channel(300)
    at = private.bot.channels
    await _save_edit(private, at[public], leaders_channel=at[leaders])
    stays, event = LEADERS in (public, leaders), await private.event(eid)
    assert private.leaders.messages[first.winners_message_id].deleted is not stays
    assert event.winners_message_id == (first.winners_message_id if stays else None)
    assert (event.posted is not None) is stays


async def test_old_posts_that_cant_be_deleted_are_counted(private):
    eid = await private.create()
    await private.end_season()
    await private.tick()
    await _pick(private, await _ask(private), private.leaders)
    event = await private.event(eid)
    for mid in (event.message_id, event.leaders_message_id, event.winners_message_id):
        _refuse(private.leaders.messages[mid], "delete")
    other = private.bot.channels[300] = Channel(300, private=True)
    done = await _save_edit(private, leaders_channel=other)
    assert said(done).count("I couldn't delete 3 old posts in <#200>: please delete them yourself.") == 1


async def test_the_leaders_post_says_how_to_move_the_winners_once_theres_a_public_channel(private):
    eid = await private.create()
    await private.end_season()
    await private.tick()
    await _pick(private, await _ask(private), private.leaders)
    mine = (await private.event(eid)).leaders_message_id
    assert "The winners](" in shows(private.leaders.messages[mine])
    await _save_edit(private, private.post)
    now = shows(private.leaders.messages[mine])
    assert re.search(
        r"Press \*\*Update winners\*\* in `/pushevent results` to move \[their post\]\(\S+\) to <#100>\.", now
    )
    await private.press(last_view(await private.run("results")), "Update winners")
    assert "The winners](" in shows(private.leaders.messages[mine])


async def test_public_winners_stay_when_the_leaders_channel_changes(private):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.post)
    first = await private.event(eid)
    other = private.bot.channels[300] = Channel(300, private=True)
    done = await _save_edit(private, leaders_channel=other)
    assert "The winners' post stays as it is" in said(done)
    event = await private.event(eid)
    assert (event.posted, event.winners_message_id) == (first.posted, first.winners_message_id)
    assert not private.post.messages[first.winners_message_id].deleted


async def test_public_standings_dont_link_to_winners_only_the_leaders_can_see(private):
    eid = await private.create()
    await private.end_season()
    await _pick(private, await _ask(private), private.leaders)
    event = await private.event(eid)
    assert "See the winners" in shows(private.leaders.messages[event.message_id])
    await _save_edit(private, private.post)
    standings = text(embeds(private.post.sent[-1][1])[0])
    assert "The leaders still have to confirm the winners." in standings
    assert "See the winners" not in standings
    await private.press(last_view(await private.run("results")), "Update winners")
    event = await private.event(eid)
    assert "See the winners" in shows(private.post.messages[event.message_id])


async def test_the_cwl_check_suggests_copying_while_nothing_was_posted(private, world):
    await private.create()
    await private.end_season()
    await private.tick()
    await private.tick(repo.cwl_check_at(SEASON))
    said_ = text(embeds(private.leaders.sent[-1][1])[0])
    assert "then press **Post winners** or **Copy as text** in `/pushevent results`." in said_


async def test_nobody_won_can_be_posted_where_a_leader_says(private):
    await private.create()
    await private.end_season()
    for tag in MEMBERS:
        await private.db.execute(
            "UPDATE push_event_players SET decision = 'skip' WHERE player_tag = ?", (tag,)
        )
    it = await private.run("results")
    assert "**Post winners** asks you where to post that nobody won." in said(it)
    done = await _pick(private, await _ask(private), private.post)
    assert "Posted the winners in <#100>." in said(done)
    assert "Nobody who qualifies finished on a prize." in text(embeds(private.post.sent[-1][1])[0])


# ------------------------------------------------------------------ the winners as text


async def test_the_winners_can_be_copied_as_text(world):
    await world.create()
    it = await world.run("results")
    assert button(last_view(it), "Copy as text").disabled  # there are no winners yet
    await world.end_season()
    await world.db.execute("UPDATE players SET name = '@everyone' WHERE player_tag = '#PQ2'")
    it = await world.press(last_view(await world.run("results")), "Copy as text")
    ((copy, kw),) = it.followup.sent
    assert kw[
        "ephemeral"
    ] and "right-click the text above (or hold it on a phone) and pick **Copy Text**" in said(it)
    assert copy.startswith("**Test Clan · Push event winners · Nov 30 – Dec 28, 2026**\n")
    assert "🥇 **Alice** · **$70** ($50 + $20)\n-# 🏆 5,414 · global #219 · #PQ0" in copy
    assert "@everyone" not in copy and "@\u200beveryone" in copy  # it would ping the whole server
    assert "http" not in copy and "<:" not in copy and "<t:" not in copy
    assert world.post.sent[1:] == [] and (await world.db.fetchval("SELECT posted FROM push_events")) is None


async def test_the_copied_text_works_outside_the_bots_own_posts(world, monkeypatch):
    """Without the bot's own icons, which nobody else can use, and it pings nobody here either."""
    monkeypatch.setattr(posts, "ICONS", {**posts.ICONS, "trophy": "<:trophy:123>"})
    await world.create()
    await world.end_season()
    it = await world.press(last_view(await world.run("results")), "Copy as text")
    ((copy, kw),) = it.followup.sent
    assert "🏆 5,414" in copy and "<:trophy" not in copy
    pings = kw["allowed_mentions"]
    assert (pings.everyone, pings.users, pings.roles) == (False, False, False)


async def test_winners_with_endless_prizes_can_be_copied_too(world):
    base, pass_ = "a hand made base and a video about it " * 13, "one month of a very nice subscription " * 13
    await world.create(clan_prizes=f"1st-10th: $50 + {base}", rank_prizes=f"Top 1000: $20 + {pass_}")
    await world.end_season()
    many = "A name as long as they get in the game " * 14
    await world.db.execute("UPDATE players SET name = ?", (many,))
    it = await world.press(last_view(await world.run("results")), "Copy as text")
    copies = [content for content, _ in it.followup.sent]
    assert all(0 < len(c) <= 2000 for c in copies) and "**$70 + a hand made base" in "".join(copies)


async def test_text_of_other_winners_than_the_leader_saw_isnt_given(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    await world.run("decide", "#PQ0", "skip")
    it = await world.press(view, "Copy as text")
    assert "The results have changed since you opened them." in said(it)
    assert not any(content for content, _ in it.followup.sent)


async def test_only_managers_can_copy_the_winners(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    with pytest.raises(MissingManagerRole):
        await world.press(view, "Copy as text", user=PLAYER)


async def test_a_long_list_to_copy_comes_in_several_messages(world):
    await world.create()
    await world.end_season()
    many = "A name as long as they get in the game " * 14  # so that three winners fill more than one message
    await world.db.execute("UPDATE players SET name = ?", (many,))
    it = await world.press(last_view(await world.run("results")), "Copy as text")
    copies = [content for content, _ in it.followup.sent]
    assert len(copies) > 1 and all(0 < len(c) <= 2000 for c in copies)
    assert "right-click each text above" in said(it)
    assert all(kw["ephemeral"] for _, kw in it.followup.sent)


# ------------------------------------------------------------------ threads

A_CHANNEL = {discord.ChannelType.text, discord.ChannelType.news}
A_THREAD = {
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
}


@pytest.fixture
async def threads(world):
    """The same server, where both places are threads."""
    world.post, world.leaders = Thread(500), Thread(600, private=True)
    world.bot.channels |= {500: world.post, 600: world.leaders}
    return world


def _option(command, name):
    return next(p for p in command.parameters if p.name == name)


async def _picks(world, command, name, kind, cid):
    """What the command gets for the channel or thread that was picked for its option."""
    picked = NS(id=cid, type=kind)
    return await _option(command, name)._Parameter__parent.transform(world.act(), picked)


async def test_every_place_can_be_a_channel_or_a_thread(private):
    for command in (private.cog.create, private.cog.edit):
        for name in ("channel", "leaders_channel"):
            assert set(_option(command, name).channel_types) == A_CHANNEL | A_THREAD
            assert "thread" in str(_option(command, name).description)
    await private.create()
    await private.end_season()
    menu = last_view(await _ask(private)).channel_select
    assert set(menu.channel_types) == A_CHANNEL | A_THREAD and menu.placeholder == "Channel or thread"


async def test_an_archived_thread_can_be_picked_and_one_the_bot_cant_see_is_explained(threads):
    thread = discord.ChannelType.private_thread
    threads.leaders.archived = True
    assert await _picks(threads, threads.cog.create, "leaders_channel", thread, 600) is threads.leaders
    threads.leaders.hidden = True
    with pytest.raises(ResolveError, match="somebody has to mention me in it first if it's private"):
        await _picks(threads, threads.cog.create, "leaders_channel", thread, 600)
    with pytest.raises(ResolveError, match=r"I can't see that channel\.$"):
        await _picks(threads, threads.cog.edit, "channel", discord.ChannelType.text, 700)


async def test_a_thread_discord_is_too_slow_about_can_be_picked_again(threads, monkeypatch):
    answered = asyncio.Event()
    found = threads.bot.fetch_channel

    async def slow(cid):
        await answered.wait()
        return await found(cid)

    monkeypatch.setattr(_base, "ASK_TIMEOUT", 0.01)
    monkeypatch.setattr(threads.bot, "fetch_channel", slow)
    threads.leaders.archived = True
    thread = discord.ChannelType.private_thread
    with pytest.raises(ResolveError, match="Discord didn't answer in time"):
        await _picks(threads, threads.cog.create, "leaders_channel", thread, 600)
    answered.set()
    monkeypatch.setattr(_base, "ASK_TIMEOUT", 5)
    assert await _picks(threads, threads.cog.create, "leaders_channel", thread, 600) is threads.leaders


async def test_an_event_runs_in_two_threads(threads):
    eid = await threads.create()
    await threads.end_season()
    await threads.tick()
    await threads.press(last_view(await threads.run("results")), "Post winners")
    event = await threads.event(eid)
    assert (event.channel_id, event.leaders_channel_id, event.winners_channel_id) == (500, 600, 500)
    assert [embeds(kw)[0].title.split(" · ")[0] for _, kw in threads.post.sent] == [
        "Push event",
        "Push event winners",
    ]
    assert [embeds(kw)[0].title.split(" · ")[0] for _, kw in threads.leaders.sent] == ["Push event results"]


async def test_posts_in_archived_threads_are_kept_up_to_date(threads):
    eid = await threads.create()
    await threads.end_season()
    await threads.tick()
    await threads.press(last_view(await threads.run("results")), "Post winners")
    before = await threads.event(eid)
    threads.post.archived = threads.leaders.archived = True
    await threads.run("decide", "#PQ0", "skip")
    assert "Alice" not in shows(threads.post.messages[before.message_id]).split("Not counted")[0]
    assert threads.leaders.messages[before.leaders_message_id].edits
    threads.post.archived = True
    done = await threads.press(last_view(await threads.run("results")), "Update winners")
    assert "Updated the winners in <#500>." in said(done)
    assert "Alice" not in shows(threads.post.messages[before.winners_message_id])
    # Edited where they were, not sent again.
    after = await threads.event(eid)
    ids = ("message_id", "leaders_message_id", "winners_message_id")
    assert [getattr(after, x) for x in ids] == [getattr(before, x) for x in ids]
    assert len(threads.post.sent) == 2 and len(threads.leaders.sent) == 1


async def test_a_thread_isnt_opened_when_nothing_changes(threads):
    await threads.create()
    threads.post.archived = True
    await threads.tick()
    await threads.tick()
    assert threads.post.archived and threads.post.opened == 0


@pytest.mark.parametrize("locked", [False, True])
async def test_posts_move_out_of_an_archived_thread(threads, locked):
    """Nobody needs to see that thread again, so it stays archived."""
    eid = await threads.create()
    old = (await threads.event(eid)).message_id
    threads.post.archived, threads.post.locked = True, locked
    other = threads.bot.channels[300] = Channel(300)
    done = await _save_edit(threads, other)
    assert len(other.sent) == 1 and threads.post.archived and threads.post.opened == 0
    assert threads.post.messages[old].deleted is not locked
    left = "I couldn't delete the old post in <#500>: please delete it yourself."
    assert (left in said(done)) is locked


async def test_a_locked_thread_needs_the_right_to_manage_it(threads):
    await threads.create()
    locked = threads.bot.channels[700] = Thread(700)
    locked.locked = True
    with pytest.raises(ResolveError, match="<#700>"):
        await threads.run("edit", locked)
    # Locked later: the leader hears that nothing arrives there any more.
    threads.post.archived = threads.post.locked = True
    it = await threads.run("remove", "#PQ8")
    assert "I couldn't update the standings in <#500>: check my permissions there." in said(it)


async def test_a_refused_save_says_what_a_thread_needs(threads):
    await threads.create()
    threads.post.archived = threads.post.locked = True
    it = await _save_edit(threads, typed={"note": "New"})
    assert "I couldn't post in <#500>, so nothing was saved." in said(it)
    assert "in a thread also Send Messages in Threads, and Manage Threads if it's locked" in said(it)


async def test_a_thread_the_bot_was_taken_out_of_keeps_its_post(threads):
    """It may be let in again. Until then the leader hears that nothing arrives there."""
    eid = await threads.create()
    before = (await threads.event(eid)).message_id
    threads.post.hidden = True
    it = await threads.run("remove", "#PQ8")
    assert "I couldn't update the standings in <#500>: check my permissions there." in said(it)
    threads.post.hidden = False
    await threads.tick()
    assert (await threads.event(eid)).message_id == before and threads.post.messages[before].edits


async def test_a_private_thread_isnt_open_to_everyone(threads):
    warning = "Everyone can read <#600>, where the leaders' results go."
    assert warning not in said((await threads.preview())[0])
    threads.leaders.private = False
    assert warning in said((await threads.preview())[0])
    threads.leaders.archived = True  # the bot has to ask Discord about it
    assert warning in said((await threads.preview())[0])
    threads.leaders.parent_private = True
    assert warning not in said((await threads.preview())[0])


async def test_the_winners_can_go_to_an_archived_thread(private):
    eid = await private.create()
    await private.end_season()
    asked = await _ask(private)
    thread = private.bot.channels[500] = Thread(500)
    thread.archived = True
    done = await _pick(private, asked, thread)
    assert "Posted the winners in <#500>." in said(done)
    assert (await private.event(eid)).winners_channel_id == 500 and len(thread.sent) == 1


# ------------------------------------------------------------------ the full results for everyone

SHARE = "Post full results here"


async def share(world, view, *, user=LEADER, channel=None, rights=None, message=1):
    """Press the button that posts the full results in the channel the command was run in. ``message``:
    the id of the private message it's under."""
    it = world.act(user)
    it.message = NS(id=message)
    it.channel = channel or world.post
    it.channel_id = it.channel.id
    it.app_permissions = rights or it.app_permissions
    await button(view, SHARE).callback(it)
    return it


async def test_the_full_results_can_be_posted_for_everyone(world):
    await world.create()
    await world.end_season()
    await world.run("decide", "#PQ0", "skip", "missed CWL hits")
    opened = await world.run("results")
    assert SHARE in said(opened) and "missed CWL hits" in said(opened)
    before = len(world.post.sent)
    it = await share(world, last_view(opened))
    ((_, kw),) = world.post.sent[before:]  # a message of the bot's own, not an answer only one person sees
    seen = "\n".join(text(e) for e in embeds(kw))
    assert "Push event results" in seen and "skipped by the leaders" in seen and "missed CWL" not in seen
    assert all(x["ephemeral"] for _, x in it.followup.sent)
    assert "stays as it is" in said(it) and "run `/pushevent results` again" in said(it)


async def test_the_full_results_go_where_the_command_was_run(world):
    await world.create()
    await world.end_season()
    other = Channel(300)
    world.bot.channels[300] = other
    await share(world, last_view(await world.run("results")), channel=other)
    assert len(other.sent) == 1 and len(world.post.sent) == 1


async def test_the_full_results_are_posted_once(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    first, second = await asyncio.gather(share(world, view), share(world, view))
    assert len(world.post.sent) == 2  # the standings and the results
    assert button(view, SHARE).disabled and first.original_edits[-1]["view"] is view
    assert second.followup.sent == []
    await world.press(view, "Post winners")  # it stays off when the results are shown anew
    assert button(view, SHARE).disabled
    # Opening the results again offers it again.
    assert not button(last_view(await world.run("results")), SHARE).disabled


async def test_only_managers_can_post_the_full_results(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    with pytest.raises(MissingManagerRole):
        await share(world, view, user=PLAYER)
    assert len(world.post.sent) == 1


async def test_no_full_results_for_everyone_before_the_final_ranking(world):
    await world.create()
    world.at(OVER)
    await world.read_clan()
    await world.nightly(SEASON.end)
    opened = await world.run("results")
    view = last_view(opened)
    assert button(view, SHARE).disabled and "so the buttons below don't work yet" in said(opened)
    await share(world, view)  # the press checks it too
    assert len(world.post.sent) == 1


async def test_winners_that_changed_since_are_shown_to_the_leader_first(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    await world.run("decide", "#PQ0", "skip")
    it = await share(world, view)
    assert views.CHECK_AGAIN in said(it) and len(world.post.sent) == 1
    await share(world, last_view(it))
    assert len(world.post.sent) == 2


async def test_where_the_bot_cant_post_it_says_why_and_the_button_stays(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    rights = discord.Permissions.all()
    rights.update(embed_links=False)
    assert "**Embed Links**" in said(await share(world, view, rights=rights))
    world.post.down = True  # Discord refuses it all the same
    assert "I couldn't post here" in said(await share(world, view))
    world.post.down = False
    assert len(world.post.sent) == 1 and not button(view, SHARE).disabled
    await share(world, view)
    assert len(world.post.sent) == 2


async def test_the_full_results_of_a_deleted_event_arent_posted(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    (event,) = await repo.list_events(world.db, 1)
    await repo.delete_event(world.db, event.id)
    assert views.GONE in said(await share(world, view)) and len(world.post.sent) == 1


async def test_after_the_full_results_the_leader_hears_that_the_winners_arent_posted(world):
    await world.create()
    await world.end_season()
    note = "The standings still say that the winners aren't confirmed: **Post winners** changes that."
    assert note in said(await share(world, last_view(await world.run("results"))))
    await world.press(last_view(await world.run("results")), "Post winners")
    assert "**Post winners**" not in said(await share(world, last_view(await world.run("results"))))


async def test_a_change_below_the_prizes_is_shown_to_the_leader_first(world):
    await world.create(clan_prizes="1st $50", rank_prizes="")
    await world.end_season()
    opened = await world.run("results")
    assert "**3rd** **Cara**" in said(opened)
    await world.run("decide", "#PQ8", "skip")  # the same winner, but Cara isn't 3rd any more
    it = await share(world, last_view(opened))
    assert views.CHECK_AGAIN in said(it) and "**3rd** **Cara**" not in said(it) and len(world.post.sent) == 1
    await share(world, last_view(it))
    assert len(world.post.sent) == 2


async def test_in_a_private_thread_the_bot_isnt_in_it_says_what_helps(world):
    await world.create()
    await world.end_season()
    thread = Channel(500)
    thread.type, thread.hidden, thread.parent = discord.ChannelType.private_thread, True, world.post
    world.bot.channels[500] = thread
    view = last_view(await world.run("results"))
    it = await share(world, view, channel=thread)
    assert "mention me in it first" in said(it) and thread.sent == [] and not button(view, SHARE).disabled


async def test_the_leader_hears_of_the_post_when_the_button_cant_be_changed(world):
    await world.create()
    await world.end_season()
    view = last_view(await world.run("results"))
    act = world.act

    def closed(user=LEADER, **kw):
        it = act(user, **kw)

        async def gone(**kw):
            raise discord.NotFound(NS(status=404, reason="Not Found"), "unknown message")

        it.edit_original_response = gone
        return it

    world.act = closed
    assert "Posted the full results" in said(await share(world, view))
    world.act = act
    again = await share(world, view)  # it still looked as if it worked: now it's gray
    assert again.original_edits[-1]["view"] is view and button(view, SHARE).disabled
    assert len(world.post.sent) == 2 and again.followup.sent == []


async def test_a_second_try_is_known_to_discord_as_the_same_post(world):
    """Discord can take a message and still answer with an error."""
    await world.create()
    await world.end_season()
    nonces, send = [], world.post.send

    async def fails(content=None, **kw):
        nonces.append(kw["nonce"])
        if len(nonces) == 1:
            raise _forbidden()
        return await send(content, **kw)

    world.post.send = fails
    view = last_view(await world.run("results"))
    assert "try again in a moment" in said(await share(world, view, message=7))
    await share(world, view, message=7)
    await share(world, last_view(await world.run("results")), message=8)  # a new post on purpose
    assert nonces[0] == nonces[1] != nonces[2]


# ------------------------------------------------------------------ one player's place

FOR_ALL = "Post for everyone here"


def answer(it):
    """The private answer, and whether it has a button."""
    ((_, kw),) = it.followup.sent
    assert kw["ephemeral"] is True
    return text(kw["embed"]), "view" in kw


async def test_a_leader_looks_up_a_player(world):
    await world.create()
    shown, button = answer(await world.run("place", "Bob"))
    assert "is **2nd** of 3 and would win **$50** ($40 + $10)." in shown
    assert "Qualifies so far" in shown and button


@pytest.mark.parametrize(
    "typed",
    ["#PQ2", "pq2", " #pq2 ", "bob", "https://link.clashofclans.com/en?action=OpenPlayerProfile&tag=PQ2"],
)
async def test_a_player_is_found_by_tag_link_or_name(world, typed):
    await world.create()
    assert "Bob" in answer(await world.run("place", typed))[0]


async def test_a_name_made_of_tag_letters_is_looked_up_as_a_name_first(world):
    eid = await world.create()
    await repo.add_players(world.db, eid, [("#LUCY", "Someone"), ("#PYL", "Lucy")], LEADER, world.now)
    event = await world.event(eid)
    assert (await cog_mod.pick_entrant(world.db, event, "Lucy")).tag == "#PYL"
    assert (await cog_mod.pick_entrant(world.db, event, "#Lucy")).tag == "#LUCY"


async def test_anyone_can_look_up_a_player_but_not_what_leaders_noted(world):
    eid = await world.create()
    await world.run("decide", "Bob", "skip", reason="sold his account")
    leader, _ = answer(await world.run("place", "Bob"))
    assert f"Skipped by <@{LEADER}>" in leader and "sold his account" in leader
    shown, button = answer(await world.run("place", "Bob", user=PLAYER, event=str(eid)))
    assert "❌ Skipped by the leaders" in shown and not button
    assert "sold" not in shown and f"<@{LEADER}>" not in shown


async def test_whoever_isnt_in_the_event_is_told_so(world):
    await world.create(players="Alice")
    for typed, named in (("Bob", "Bob"), ("#PQ2", "#PQ2"), ("#2PP0JCCL", "#2PP0JCCL")):
        with pytest.raises(ResolveError, match="isn't in that push event") as e:
            await world.run("place", typed, user=PLAYER)
        assert named in str(e.value) and "`/pushevent add`" in str(e.value)


async def test_an_event_only_the_leaders_see_stays_with_them(private):
    eid = await private.create()
    assert "is **2nd**" in answer(await private.run("place", "Bob"))[0]
    for event in (None, str(eid)):
        with pytest.raises(ResolveError) as e:
            await private.run("place", "Bob", user=PLAYER, event=event)
        assert "Test Clan" not in str(e.value) and "create" not in str(e.value)
    assert await cog_mod.event_autocomplete(private.act(PLAYER), "") == []
    assert await cog_mod.entrant_autocomplete(private.act(PLAYER, event=None), "") == []
    assert await cog_mod.entrant_autocomplete(private.act(PLAYER, event=str(eid)), "") == []
    assert len(await cog_mod.entrant_autocomplete(private.act(LEADER, event=str(eid)), "")) == 4


async def test_standings_somebody_cant_read_arent_told_to_them(world):
    eid = await world.create()

    def permissions_for(who):
        hidden = getattr(who, "id", None) == PLAYER
        return discord.Permissions.none() if hidden else discord.Permissions.all()

    world.post.permissions_for = permissions_for
    assert "Bob" in answer(await world.run("place", "Bob"))[0]
    with pytest.raises(ResolveError, match="no push event here that you can look up. Ask a leader."):
        await world.run("place", "Bob", user=PLAYER)
    with pytest.raises(ResolveError, match="I can't find that push event"):
        await world.run("place", "Bob", user=PLAYER, event=str(eid))
    assert "Bob" in answer(await world.run("place", "Bob", user=77))[0]
    world.bot.channels.pop(world.post.id)  # deleted
    with pytest.raises(ResolveError):
        await world.run("place", "Bob", user=77)


async def test_standings_in_a_private_thread_arent_told_to_everyone(threads):
    await threads.create()
    assert "Bob" in answer(await threads.run("place", "Bob", user=PLAYER))[0]
    threads.post.private = True
    with pytest.raises(ResolveError):
        await threads.run("place", "Bob", user=PLAYER)
    assert "Bob" in answer(await threads.run("place", "Bob"))[0]


async def test_whoever_is_in_the_private_thread_can_look_up_places_there(threads):
    """The standings in it point to the command."""
    await threads.create()
    threads.post.private = True
    it = threads.act(PLAYER, event=None)
    it.channel_id = threads.post.id
    await threads.cog.place.callback(threads.cog, it, "Bob")
    assert "Bob" in answer(it)[0]
    assert len(await cog_mod.event_autocomplete(it, "")) == 1
    assert len(await cog_mod.entrant_autocomplete(it, "")) == 4


async def _ask_about_archived_threads(world, monkeypatch, *, answers):
    """Two events with their standings in archived threads, which the bot has to ask Discord about."""
    await world.create()
    event = (await repo.list_events(world.db, 1))[0]
    other = views.replace(event, id=None, clan_tag="#OTHER", channel_id=700)
    await repo.create_event(world.db, other, [("#2PP", "Alice")], 9, MID)
    asked, archived = [], {POST: world.bot.channels.pop(POST), 700: Channel(700)}
    both = asyncio.Barrier(2 if answers else 99)

    async def fetch_channel(channel_id):
        asked.append(channel_id)
        await both.wait()
        return archived[channel_id]

    monkeypatch.setattr(world.bot, "fetch_channel", fetch_channel, raising=False)
    monkeypatch.setattr("clashhero.cogs._base.ASK_TIMEOUT", 0.05)
    return asked


async def test_archived_threads_are_all_asked_about_at_once(world, monkeypatch):
    """One after the other would take longer than the 3 seconds an answer may take."""
    asked = await _ask_about_archived_threads(world, monkeypatch, answers=True)
    assert len(await cog_mod.event_autocomplete(world.act(PLAYER), "")) == 2
    assert sorted(asked) == [POST, 700]


async def test_a_player_who_has_to_wait_for_discord_isnt_told_the_event_is_missing(world, monkeypatch):
    await _ask_about_archived_threads(world, monkeypatch, answers=False)
    with pytest.raises(ResolveError, match="Discord didn't answer in time"):
        await world.run("place", "Bob", user=PLAYER)
    with pytest.raises(ResolveError, match="or try again in a moment"):  # nor that there's a hidden one
        await world.run("place", "Bob", user=PLAYER, event="1")
    assert await cog_mod.event_autocomplete(world.act(PLAYER), "") == []
    assert "Bob" in answer(await world.run("place", "Bob", event="1"))[0]  # leaders don't have to wait


async def test_the_answer_is_announced_before_anything_is_looked_up(world, monkeypatch):
    """Whoever asks for an old event may have to wait for Discord twice."""
    await world.create()
    it = world.act()

    async def pick_event(interaction, raw):
        assert interaction.response.calls == [("defer", None, {"ephemeral": True, "thinking": True})]
        raise ResolveError("enough")

    monkeypatch.setattr(cog_mod, "pick_event", pick_event)
    with pytest.raises(ResolveError, match="enough"):
        await world.cog.place.callback(world.cog, it, "Bob")


async def test_a_past_events_place_is_final(world):
    eid = await world.create(rank_prizes="")
    await world.end_season()
    await world.run("remove", "Cara", event=str(eid))
    shown, _ = answer(await world.run("place", "Alice", user=PLAYER))
    assert "finished **1st** of 2 and wins **$50**." in shown and "Final standings" in shown
    assert "✅ In the clan when the season ended" in shown
    shown, _ = answer(await world.run("place", "Dan", user=PLAYER))
    assert "Didn't qualify" in shown and "❌ Not in the game's final ranking" in shown


async def test_an_event_long_past_has_to_be_picked(world):
    eid = await world.create()
    await world.end_season()
    world.at(SEASON.end + timedelta(days=60))
    with pytest.raises(ResolveError, match="No push event is running here") as e:
        await world.run("place", "Alice")
    assert "`event`" in str(e.value)
    assert "finished **1st**" in answer(await world.run("place", "Alice", event=str(eid)))[0]


async def test_posting_the_answer_for_everyone(world):
    await world.create()
    await world.run("decide", "Bob", "skip", reason="sold his account")
    view = last_view(await world.run("place", "Bob"))
    here = Channel(500)
    world.bot.channels[500] = here
    it = world.act()
    it.channel, it.channel_id, it.message = here, 500, FakeMessage(None, 1)
    await button(view, FOR_ALL).callback(it)
    posted = "\n".join(text(e) for e in embeds(here.sent[-1][1]))
    assert "❌ Skipped by the leaders" in posted and "sold" not in posted
    assert "Posted for everyone in this channel" in said(it)
    assert button(view, FOR_ALL).disabled
    await button(view, FOR_ALL).callback(it)
    assert len(here.messages) == 1


async def _post_answer(world, view):
    """Press the button in an open channel; returns the interaction and the channel."""
    here, it = Channel(500), world.act()
    world.bot.channels[500] = here
    it.channel, it.channel_id, it.message = here, 500, FakeMessage(None, 1)
    await button(view, FOR_ALL).callback(it)
    return it, here


async def test_an_answer_that_has_changed_isnt_posted(world):
    """It can be 14 minutes old. The leader gets the new one, with a button of its own."""
    await world.create()
    view = last_view(await world.run("place", "Bob"))
    await world.run("decide", "Bob", "skip")
    it, here = await _post_answer(world, view)
    assert here.sent == [] and "Nothing was posted: this has changed since you opened it." in said(it)
    assert "❌ Skipped by the leaders" not in said(it) and "Skipped by <@" in said(it)
    it, here = await _post_answer(world, last_view(it))
    assert "❌ Skipped by the leaders" in "\n".join(text(e) for e in embeds(here.sent[-1][1]))


async def test_a_place_isnt_posted_after_the_season_has_ended_without_a_ranking(world):
    await world.create()
    view = last_view(await world.run("place", "Bob"))
    world.at(SEASON.end + timedelta(minutes=20))
    await world.read_clan()
    await world.nightly(SEASON.end)
    it, here = await _post_answer(world, view)
    assert here.sent == [] and "Nothing was posted: this has changed since you opened it." in said(it)


async def test_nothing_is_posted_about_a_player_or_an_event_that_is_gone(world):
    eid = await world.create()
    view = last_view(await world.run("place", "Bob"))
    await world.run("remove", "Bob")
    with pytest.raises(ResolveError, match="Bob.* isn't in that push event any more"):
        await _post_answer(world, view)
    view = last_view(await world.run("place", "Cara"))
    await repo.delete_event(world.db, eid)
    with pytest.raises(ResolveError, match="That push event no longer exists"):
        await _post_answer(world, view)
    assert world.bot.channels[500].sent == []


async def test_only_managers_can_post_the_answer(world):
    await world.create()
    view = last_view(await world.run("place", "Bob"))
    with pytest.raises(MissingManagerRole):
        await world.press(view, FOR_ALL, user=PLAYER)


async def test_with_several_events_it_asks_which_one_only_among_those_they_may_see(world):
    await world.create()
    world.leaders_only = True
    form = await world.form(season="next")
    await world.press(last_view(await world.submit(form, clan_prizes=PRIZES, players="Alice")), "Post it")
    with pytest.raises(ResolveError, match="Which push event"):
        await world.run("place", "Alice")
    assert "**1st** of 3" in answer(await world.run("place", "Alice", user=PLAYER))[0]
    choices = await cog_mod.event_autocomplete(world.act(PLAYER), "")
    assert [c.name for c in choices] == ["Test Clan · Nov 30 – Dec 28, 2026"]


async def test_another_servers_event_isnt_found(world):
    eid = await world.create()
    with pytest.raises(ResolveError):
        await world.run("place", "Alice", guild=Guild(gid=2), event=str(eid))
    assert await cog_mod.event_autocomplete(world.act(PLAYER, guild=Guild(gid=2)), "") == []


async def test_the_standings_say_where_to_look_up_a_place(world):
    await world.create()
    (posted,) = [kw for _, kw in world.post.sent]
    assert "`/pushevent place`" in "\n".join(text(e) for e in embeds(posted))
