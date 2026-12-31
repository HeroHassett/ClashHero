"""``/requirements report`` as leaders use it: against a real (in-memory) database with fake Discord objects.
The overview of the server's clans, a clan's report and its buttons, the form that excuses somebody, and the
version for everybody."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_bases_after_restart import answers, restarted  # noqa: F401 (a fixture)
from test_push_flows import Bot, Channel, Followup, Guild, button, embeds
from test_requirement_embeds import AFTER, GAMES, member, missed, report, section, text
from test_requirement_facts import raid
from test_roster_flows import FakeInteraction
from test_war import add_attack, add_member, add_war

from clashhero.cogs import _requirement_report as page
from clashhero.cogs import requirements as cog_mod
from clashhero.cogs._requirement_embeds import report_embeds
from clashhero.repos import requirement_report as reports
from clashhero.repos import requirements as repo
from clashhero.repos.requirements import Skip
from clashhero.services.emojis import EMOJIS
from clashhero.utils import checks
from clashhero.utils.fmt import ts
from clashhero.utils.seasons import season_by_id
from clashhero.utils.style import GOLD

SERVER, LEADER, PLAYER = 1, 9, 5
HERE = 100  # the channel the command is used in
RAVENS, CROWS, EAGLES = "#2PP", "#28P", "#29P"
ALICE, BOB, CARA, DAN, EVE = "#PQ0", "#PQ2", "#PQ8", "#PQ9", "#PYL"
SEASON, BEFORE = season_by_id("2026-12-28"), season_by_id("2026-11-30")
NOW = datetime(2027, 1, 13, 12, tzinfo=UTC)  # day 17 of the season
RULES = {"town_hall": 17, "war_missed": 4, "donations": 100, "strikes": 3}
LAST, THIS, MISSING, EXCUSE = "Last season", "This season", "Who's not there yet", "Excuse somebody"
SHARE = "Post for everyone here"
FINE, SEASON_ONLY, FOR_GOOD = "They're fine with us", "Leave them out this season", "Leave them out for good"
LAST_SEASON, AGAIN = "Leave them out of the season", "Count the rules for them again"
UNDO_LATER = "press **Excuse somebody** under a new report and pick **Count the rules for them again**."
NOTHING_LEFT = "Who's not there yet\nNobody has anything left to do right now."
CHANGED = (
    "⚠️ Nothing was posted: the report has changed since you opened it. Check it, then press the button below."
)


class World:
    """A server whose leaders use the command, at a time the test sets."""

    def __init__(self, db, monkeypatch):
        self.db, self.monkeypatch = db, monkeypatch
        self.here = Channel(HERE)
        self.bot = Bot(db, [self.here])
        self.cog = cog_mod.Requirements(self.bot)
        self.at(NOW)

    def at(self, now):
        self.now = now
        self.monkeypatch.setattr(page, "_now", lambda: now)

    def act(self, user=LEADER, **data):
        it = FakeInteraction(self.bot, user, guild=Guild(SERVER), channel=self.here)
        it.followup, it._state, it.data = Followup(), None, data
        it.message = NS(id=6, flags=NS(ephemeral=True))
        return it

    async def clan(self, tag, name, rules=None, since="2026-10-01 00:00:00"):
        await self.db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')",
            (tag, name),
        )
        await self.db.execute(
            "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (?, ?, ?)", (SERVER, tag, since)
        )
        if rules:
            await repo.save_rules(self.db, SERVER, tag, rules, LEADER, self.now)

    async def member(self, tag, name, *, clan=RAVENS, th=17, days=None, role="member"):
        """``days``: how many days ago the bot saw them join. None: they were always there."""
        await self.db.execute(
            "INSERT INTO players (player_tag, name, town_hall, clan_tag, clan_role, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'x')",
            (tag, name, th, clan, role),
        )
        if days is not None:
            await self.db.execute(
                "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
                "VALUES (?, ?, 'join', ?)",
                (clan, tag, (self.now - timedelta(days=days)).isoformat()),
            )

    async def war(self, day, *idle):
        """A war of the Ravens in January in which these made no attack, and Dan both of his."""
        war, start = await add_war(self.db, RAVENS, opp=f"Owls {day}"), datetime(2027, 1, day, tzinfo=UTC)
        await self.db.execute(
            "UPDATE wars SET preparation_start = ?, end_time = ? WHERE id = ?",
            (start.isoformat(), (start + timedelta(days=2)).isoformat(), war),
        )
        for place, tag in enumerate((*idle, DAN), 1):
            await add_member(self.db, war, tag, "x", 17, place)
        for n in (1, 2):
            await add_member(self.db, war, f"#X{n}", "x", 17, n, opp=True)
            await add_attack(self.db, war, n, DAN, f"#X{n}", 2, 80, 17, 17)

    async def flag(self, tag, kind="strike", weight=1):
        await self.db.execute(
            "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at, weight) "
            "VALUES (?, ?, ?, ?, 'x', ?)",
            (SERVER, tag, kind, LEADER, weight),
        )

    async def donates(self, tag, n, season=SEASON):
        await self.db.execute(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) VALUES (?, ?, ?, ?)",
            (season.id, tag, RAVENS, n),
        )

    def shows(self, *found):
        """What reading the report gives from now on, each time the next of these and then the last one."""
        left = list(found)

        async def read(db, client, setup, season, now):
            return left.pop(0) if len(left) > 1 else left[0]

        self.monkeypatch.setattr(reports, "read", read)

    async def run(self, clan=None, season=None, user=LEADER):
        """``/requirements report``."""
        it = self.act(user)
        choice = season and NS(value=season)
        await self.cog.report.callback(self.cog, it, clan, choice)
        return it

    async def open(self, *found, **options):
        """The buttons under the Ravens' report; ``found``: as in ``shows``."""
        if found:
            self.shows(*found)
        return under(await self.run(RAVENS, **options))

    async def click(self, view, item, user=LEADER, **data):
        """A press or a pick, run as discord.py does it: what goes wrong is answered."""
        it = self.act(user, **data)
        await view._scheduled_task(button(view, item) if isinstance(item, str) else item, it)
        return it

    async def form(self, view):
        return (await self.click(view, EXCUSE)).response.last("modal")["modal"]

    async def submit(self, form, choice, *, pick=None, typed="", user=LEADER):
        """Send the form as Discord does: ``choice`` is how a label begins."""
        [value] = [o.value for o in form.choice.options if o.label.startswith(choice)]
        sent = [{"type": 21, "custom_id": form.choice.custom_id, "value": value}]
        sent.append({"type": 4, "custom_id": form.typed.custom_id, "value": typed})
        if form.menu is not None:
            sent.append({"type": 3, "custom_id": form.menu.custom_id, "values": [pick] if pick else []})
        it = self.act(user)
        await form._scheduled_task(it, [{"type": 18, "component": x} for x in sent], {})
        return it

    async def excuse(self, view, choice, **who):
        return await self.submit(await self.form(view), choice, **who)

    async def excused(self):
        """Whoever is, with what and until when."""
        rows = await self.db.fetchall("SELECT * FROM clan_requirement_skips ORDER BY player_tag, what")
        return [(r["player_tag"], r["what"], r["until"]) for r in rows]

    @property
    def posted(self):
        return ["\n".join([text(embeds(kw))]) for _, kw in self.here.sent]


@pytest.fixture
async def world(db, monkeypatch):
    async def managers(interaction, scope="bot"):
        return interaction.user.id == LEADER

    monkeypatch.setattr(checks, "has_permission", managers)
    monkeypatch.setattr(EMOJIS, "_by_name", {})
    w = World(db, monkeypatch)
    await w.clan(RAVENS, "Ravens", RULES)
    return w


async def fill(w):
    """The Ravens: Alice is new and below the rules, Bob misses war attacks, Cara has strikes."""
    await w.member(ALICE, "Alice", th=16, days=3)
    await w.member(BOB, "Bob")
    await w.member(CARA, "Cara")
    await w.member(DAN, "Dan")
    for day in (2, 5, 8):
        await w.war(day, BOB)
    await w.flag(CARA, weight=3)
    await w.donates(DAN, 250)
    await w.donates(BOB, 40)


def said(it):
    """Everything an answer shows, in order. Nobody else sees any of it."""
    sent = [kw for kind, _, kw in it.response.calls if kind == "send"] + [kw for _, kw in it.followup.sent]
    assert all(kw["ephemeral"] is True for kw in sent)
    return "\n".join(text(embeds(kw)) for kw in [*sent, *it.original_edits] if embeds(kw))


def answer(it):
    """The only message of an answer. Nobody else sees it."""
    [(_, kw)] = it.followup.sent
    assert kw["ephemeral"] is True
    return kw


def under(it):
    """The buttons, or the menu, under the last message of an answer; None without any."""
    return it.followup.sent[-1][1].get("view")


def labels(view):
    return [b.label for b in view.children if isinstance(b, discord.ui.Button)]


def options(menu):
    return [(o.label, o.description) for o in menu.options]


def reads(view, *wanted):
    """Whether a view has the buttons it needs, and no others."""
    assert labels(view) == list(wanted)
    return view


# ------------------------------------------------------------------ the whole way


async def test_from_the_command_to_the_post_for_everyone(world):
    await fill(world)
    it = await world.run()  # the only clan that has rules
    assert it.response.calls == [("defer", None, {"ephemeral": True, "thinking": True})]
    assert text(embeds(answer(it))) == "\n".join(
        [
            "Requirements",
            "Season Dec 28 – Jan 25, 2027 · day 17 of 28",
            "## New, below the rules to join (1)",
            "-# Needed: Town Hall **17**",
            "TH16 **[Alice]** · Town Hall **16**",
            f"-# joined {ts(NOW - timedelta(days=3))}",
            "## Reached a limit (2)",
            "-# Too many: 4 missed war attacks, 3 strikes",
            "TH17 **[Bob]** · **6** missed war attacks",
            "TH17 **[Cara]** · **3** strikes",
            "## So far this season",
            "Donations: **1** of 4 members reached 100",
        ]
    )
    view = reads(under(it), LAST, MISSING, EXCUSE, SHARE)

    it = await world.click(view, MISSING)
    [e] = embeds(answer(it))
    assert e.author.name == "Ravens"
    assert text([e]) == "\n".join(
        [
            "Who's not there yet",
            "## Donations: fewer than 100 (3)",
            "Alice **0**, Cara **0**, Bob **40**",
        ]
    )

    form = await world.form(view)
    assert options(form.menu) == [
        ("Alice", "Town Hall 16, needs 17"),
        ("Bob", "6 missed war attacks (4 are too many)"),
        ("Cara", "3 strikes (3 are too many)"),
    ]
    it = await world.submit(form, SEASON_ONLY, pick=BOB)
    assert it.response.calls == [("defer", None, {"ephemeral": True, "thinking": True})]
    assert await world.excused() == [(BOB, "all", SEASON.end.isoformat())]
    assert await world.db.fetchval("SELECT added_by FROM clan_requirement_skips") == LEADER
    assert said(it).splitlines()[0] == (
        f"✅ No rule of **Ravens** counts for **Bob** until {ts(SEASON.end, 'D')}, when the season ends."
    )

    # What the leader read isn't what would be posted any more.
    it = await world.click(view, SHARE)
    assert world.posted == []
    shown = text(embeds(answer(it)))
    assert shown.splitlines()[1] == CHANGED
    assert section(embeds(answer(it)), "Excused") == ["Bob (from all rules this season)"]

    it = await world.click(under(it), SHARE)
    [everybody] = world.posted
    assert everybody == "\n".join(
        [
            "Requirements",
            "Season Dec 28 – Jan 25, 2027 · day 17 of 28",
            "## New, below the rules to join (1)",
            "-# Needed: Town Hall **17**",
            "TH16 **[Alice]** · Town Hall **16**",
            f"-# joined {ts(NOW - timedelta(days=3))}",
            "## So far this season",
            "Donations: **1** of 3 members reached 100",
        ]
    )
    assert said(it) == (
        "✅ Posted for everyone in this channel. It won't change by itself.\n"
        "Left out: the strikes of 1 player and who is excused."
    )


async def test_the_last_season_and_back(world):
    await fill(world)
    await world.donates(DAN, 500, BEFORE)
    it = await world.click(await world.open(), LAST)
    assert "Season Nov 30 – Dec 28, 2026" in text(embeds(answer(it)))
    assert section(embeds(answer(it)), "Donations: fewer than 100") == ["Bob **0**, Cara **0**"]
    view = reads(under(it), THIS, EXCUSE, SHARE)
    it = await world.click(view, THIS)
    assert "day 17 of 28" in text(embeds(answer(it)))
    typed = under(await world.run(RAVENS, "last"))  # with the command's option
    assert labels(typed) == [THIS, EXCUSE, SHARE]


# ------------------------------------------------------------------ all of the clans


async def test_a_line_for_each_clan_that_has_rules(world):
    await fill(world)
    await world.clan(CROWS, "Crows", {"town_hall": 17, "keep": ["town_hall"], "cwl_wars": 2})
    await world.member("#PJ0", "Gus", clan=CROWS)
    await world.clan(EAGLES, "eagles", {"town_hall": 17})
    await world.clan("#22P", "Falcons")  # without rules
    it = await world.run()
    assert text(embeds(answer(it))) == "\n".join(
        [
            "Requirements",
            "Season Dec 28 – Jan 25, 2027 · day 17 of 28",
            "",
            "**Crows** · nobody stands out",
            "**eagles** · its members haven't been read yet",
            "**Ravens** · **1** new member below the rules · **2** reached a limit",
        ]
    )
    assert embeds(answer(it))[0].color == GOLD
    [menu] = under(it).children
    assert menu.placeholder == "Open a clan's report"
    assert options(menu) == [("Crows", CROWS), ("eagles", EAGLES), ("Ravens", RAVENS)]

    await world.member("#PJ2", "Finn", clan=CROWS, th=15)
    await world.member("#PJ8", "Finn 2", clan=CROWS, th=15)
    await world.member("#PJ9", "Finn 3", clan=CROWS, days=2)
    await world.member(EVE, "Eve", th=11, days=2)
    lines = said(await world.run()).splitlines()
    assert "**Crows** · **2** members below the rules · **1** not ready for CWL yet" in lines
    assert "**Ravens** · **2** new members below the rules · **2** reached a limit" in lines
    await repo.save_rules(world.db, SERVER, RAVENS, {"keep": ["town_hall"]}, LEADER, NOW)
    await world.member("#PYC", "Finn", th=16)
    assert (
        "**Ravens** · **2** new members below the rules · **1** other member below the rules · **2** reached "
        "a limit"
    ) in said(await world.run())


async def test_the_line_of_a_clan_also_counts_older_members_below_the_rules_to_join(world):
    """They don't stand out, but a leader who reads only this line wouldn't look for them."""
    await world.clan(CROWS, "Crows", {"town_hall": 17})
    await world.member("#PJ0", "Gus", clan=CROWS, th=15)
    crows = "**Crows** · nobody stands out · **1** older member below the rules to join"
    assert crows in said(await world.run()).splitlines()
    await world.member("#PJ2", "Finn", clan=CROWS, th=15)
    await world.member("#PJ8", "Hal", clan=CROWS, th=16, days=2)
    crows = "**Crows** · **1** new member below the rules · **2** older members below the rules to join"
    assert crows in said(await world.run()).splitlines()


async def test_the_clans_last_season(world):
    await fill(world)
    await world.db.execute("UPDATE wars SET preparation_start = '2026-12-0' || id || 'T00:00:00+00:00'")
    await world.clan(CROWS, "Crows", {"donations": 100, "raids": 1})
    await world.member("#PJ0", "Gus", clan=CROWS)
    await raid(world.db, datetime(2026, 12, 25, 7, tzinfo=UTC), {}, CROWS, state="ongoing")
    it = await world.run(season="last")
    assert text(embeds(answer(it))) == "\n".join(
        [
            "Requirements",
            "Season Nov 30 – Dec 28, 2026",
            "",
            "**Crows** · **1** below a minimum · not final yet",
            "**Ravens** · **1** reached a limit · **3** below a minimum",
        ]
    )
    it = await world.click(under(it), under(it).children[0], values=[RAVENS])
    assert "Season Nov 30 – Dec 28, 2026" in text(embeds(answer(it)))


async def test_picking_a_clan_opens_its_report_and_puts_the_menu_back(world):
    """Discord sends nothing when the option that's showing is picked again."""
    await fill(world)
    await world.clan(CROWS, "Crows", {"town_hall": 17})
    view = under(await world.run())
    [menu] = view.children
    for _ in range(2):
        it = await world.click(view, menu, values=[RAVENS])
        assert it.response.last("edit") == {"view": view} and not any(o.default for o in menu.options)
        [e] = embeds(answer(it))
        assert e.author.name == "Ravens" and labels(under(it)) == [LAST, MISSING, EXCUSE, SHARE]
    it = await world.click(view, menu, PLAYER, values=[RAVENS])
    assert "You need Manage Server" in said(it) and it.response.last("edit") is None
    await world.db.remove_guild_clan(SERVER, RAVENS)
    it = await world.click(view, menu, values=[RAVENS])
    assert said(it) == "❌ **Ravens** isn't linked to this server any more."


async def test_thirty_clans_are_read_one_after_the_other(world, monkeypatch):
    names = {f"#{a}{b}G": f"Clan {a}{b}" for a in "0289P" for b in "0289PY"}
    for tag, name in names.items():
        await world.clan(tag, name, {"town_hall": 17})
    at_once, most, real = 0, 0, reports.read

    async def read(*args):
        nonlocal at_once, most
        at_once += 1
        most = max(most, at_once)
        await asyncio.sleep(0)
        try:
            return await real(*args)
        finally:
            at_once -= 1

    monkeypatch.setattr(reports, "read", read)
    it = await world.run()
    assert it.response.calls == [("defer", None, {"ephemeral": True, "thinking": True})] and most == 1
    assert all(f"**{name}** · " in said(it) for name in names.values())
    view = under(it)
    [menu] = view.children
    seen = []
    for shown in ("1 to 24 of 31", "25 to 31 of 31"):
        *clans, more = options(menu)
        assert more == ("More clans", f"Shown now: {shown}")
        seen += clans
        it = await world.click(view, menu, values=[menu.options[-1].value])
        assert it.response.last("edit") == {"view": view} and it.followup.sent == []
    assert sorted(seen) == sorted([(name, tag) for tag, name in names.items()] + [("Ravens", RAVENS)])
    assert options(menu)[0] == seen[0]  # and from the start again


async def test_twenty_five_clans_fit_in_the_menu(world):
    for tag in [f"#{a}{b}G" for a in "0289P" for b in "0289PY"][:24]:
        await world.clan(tag, tag, {"town_hall": 17})
    [menu] = under(await world.run()).children
    assert len(menu.options) == 25 and "More clans" not in dict(options(menu))


async def test_long_overviews_take_several_messages(world):
    for n in range(100):
        await world.clan(f"#{n}", "*" * 14 + f"{n}", RULES)
    busy = [member(f"P{n}", new=True, joined=NOW, town_hall=1, wars=missed(9)) for n in range(50)]
    world.shows(report({"town_hall": 17, "war_missed": 4}, *busy))
    it = await world.run()
    assert len(it.followup.sent) > 1
    assert ["view" in kw for _, kw in it.followup.sent] == [False] * (len(it.followup.sent) - 1) + [True]
    for _, kw in it.followup.sent:
        assert sum(map(len, embeds(kw))) <= 6000


# ------------------------------------------------------------------ nothing to show


@pytest.mark.parametrize("left", [{}, {"keep": ["town_hall"]}])
async def test_no_clan_has_rules(world, left):
    """Not even with a tick "for every member" beside a rule that isn't there: "Everybody meets the rules"."""
    await repo.delete(world.db, SERVER, RAVENS)
    await repo.save_rules(world.db, SERVER, RAVENS, left, LEADER, NOW)
    for clan, who in ((None, "No clan here has"), (RAVENS, "**Ravens** has no")):
        with pytest.raises(page.ResolveError) as error:
            await world.run(clan)
        assert str(error.value).startswith(who)
        assert str(error.value).endswith(" rules yet. Set them with `/requirements setup`.")


async def test_a_clan_the_bot_only_just_follows(world):
    """There's nothing to press yet, nor was there a last season."""
    await world.clan(CROWS, "Crows", {"donations": 100}, since="2027-01-13 11:00:00")
    it = await world.run(CROWS)
    assert "ClashHero hasn't read this clan's members yet." in said(it) and under(it) is None
    await world.member("#PJ0", "Gus", clan=CROWS)
    it = await world.run(CROWS)
    assert "ClashHero didn't follow this clan before." in said(it)
    assert labels(under(it)) == [MISSING, EXCUSE, SHARE]


async def test_a_season_before_the_bot_followed_the_clan(world):
    await fill(world)
    rules = {"donations": 100, "town_hall": 17, "keep": ["town_hall"]}
    await world.clan(CROWS, "Crows", rules, since="2027-01-02 11:00:00")
    await world.member("#PJ0", "Gus", clan=CROWS)
    assert "**Crows** · ClashHero didn't follow it yet" in said(await world.run(season="last")).splitlines()
    it = await world.run(CROWS, "last")
    assert "Nobody broke a rule" not in said(it)
    reads(under(it), THIS, EXCUSE)
    await world.member("#PJ2", "Finn", clan=CROWS, th=16)  # his Town Hall can be seen all the same
    assert "**Crows** · **1** member below the rules" in said(await world.run(season="last")).splitlines()
    reads(under(await world.run(CROWS, "last")), THIS, EXCUSE, SHARE)


async def test_only_leaders_open_it(world):
    with pytest.raises(checks.MissingManagerRole):
        await world.run(RAVENS, user=PLAYER)  # as from the setup page, whose button this is as well


# ------------------------------------------------------------------ which buttons there are


@pytest.mark.parametrize(
    ("rules", "who", "more", "wanted"),
    [
        ({"war_missed": 4}, {}, {}, [LAST, EXCUSE, SHARE]),  # all is well: everybody may know
        ({"wars": 4}, {}, {}, [LAST, MISSING, EXCUSE, SHARE]),
        ({"games": 500}, {}, {}, [LAST, EXCUSE, SHARE]),  # they haven't begun
        ({"games": 500}, {}, {"now": GAMES.start}, [LAST, MISSING, EXCUSE, SHARE]),
        ({"war_missed": 4}, {}, {"now": AFTER}, [THIS, EXCUSE, SHARE]),
        ({"games": 500}, {}, {"now": AFTER, "running": {"games"}}, [THIS, MISSING, EXCUSE, SHARE]),
        # Only leaders may read why somebody stands out, and there's nothing else in it.
        ({"strikes": 1}, {"strikes": 1}, {}, [LAST, EXCUSE]),
        ({"war_missed": 4}, {"banned": True}, {}, [LAST, EXCUSE]),
        ({"town_hall": 18}, {"new": True, "joined": NOW, "elder": True}, {}, [LAST, EXCUSE]),
        ({"strikes": 1, "wars": 4}, {"strikes": 1}, {}, [LAST, MISSING, EXCUSE, SHARE]),
    ],
)
async def test_only_buttons_that_have_something_to_do(world, rules, who, more, wanted):
    reads(await world.open(report(rules, member("Alice", **who), **more)), *wanted)


async def test_a_long_report_has_its_buttons_at_the_end(world):
    people = [member(f"Player {n:02}", wars=missed(9)) for n in range(60)]
    world.shows(report({"war_missed": 4}, *people))
    it = await world.run(RAVENS)
    *above, last = [kw for _, kw in it.followup.sent]
    assert above and all("view" not in kw and kw["ephemeral"] for kw in above) and last["ephemeral"]
    everything = said(it)
    assert all(f"Player {n:02}" in everything for n in range(60))
    it = await world.click(last["view"], SHARE)
    assert len(world.posted) == len(above) + 1  # in as many messages for everyone
    everything = "\n".join(world.posted)
    assert all(f"Player {n:02}" in everything for n in range(60))
    assert said(it).startswith("✅ Posted for everyone in this channel.")


async def test_buttons_go_grey_with_the_message_they_are_on(world):
    it = await world.run(RAVENS)
    view = under(it)
    await view.on_timeout()
    [edit] = it.followup.messages[-1].edits
    assert edit == {"view": view} and all(b.disabled for b in view.children)


# ------------------------------------------------------------------ what happens meanwhile


async def test_after_a_restart_they_say_how_to_open_the_report_again(world, restarted):  # noqa: F811
    await fill(world)
    view = await world.open()
    undo = under(await world.excuse(view, SEASON_ONLY, pick=BOB))
    await world.clan(CROWS, "Crows", {"town_hall": 17})
    again = (
        "❌ ClashHero has restarted since this was opened, so its buttons don't work any more. "
        "Open the report again with `/requirements report`."
    )
    for old, controls in ((under(await world.run()), 1), (view, 4), (undo, 1)):
        told = await answers(restarted, old)
        assert len(told) == controls and all(answer == [(again, None, [])] for answer in told.values())


@pytest.mark.parametrize("label", [LAST, MISSING, SHARE])
async def test_every_press_reads_the_rules_as_they_are_now(world, label):
    await fill(world)
    view = await world.open()
    it = await world.click(view, label, PLAYER)
    assert said(it) == "❌ You need Manage Server or the Bot Manager role to do that."
    await repo.delete(world.db, SERVER, RAVENS)
    it = await world.click(view, label)
    assert said(it) == "❌ **Ravens** has no rules yet. Set them with `/requirements setup`."
    await world.db.remove_guild_clan(SERVER, RAVENS)
    it = await world.click(view, label)
    assert said(it) == "❌ **Ravens** isn't linked to this server any more."
    assert world.posted == []


async def test_so_does_the_form(world):
    await fill(world)
    view = await world.open()
    it = await world.click(view, EXCUSE, PLAYER)
    assert "You need Manage Server" in said(it) and it.response.last("modal") is None
    form = await world.form(view)
    assert "You need Manage Server" in said(await world.submit(form, FOR_GOOD, pick=BOB, user=PLAYER))
    await repo.delete(world.db, SERVER, RAVENS)
    assert "**Ravens** has no rules yet." in said(await world.submit(form, FOR_GOOD, pick=BOB))
    await world.db.remove_guild_clan(SERVER, RAVENS)
    assert "isn't linked to this server any more" in said(await world.submit(form, FOR_GOOD, pick=BOB))
    assert await world.excused() == []


async def test_who_isnt_there_yet_is_looked_up_again(world):
    await world.member(DAN, "Dan")
    view = await world.open()
    await world.donates(DAN, 100)
    assert said(await world.click(view, MISSING)) == NOTHING_LEFT


@pytest.mark.parametrize("rules", [{"games": 500}, {"town_hall": 17}])
async def test_nothing_is_left_to_do_until_the_clan_games_or_without_a_goal(world, rules):
    """It may not say that everybody is there: the Clan Games begin later, or there's nothing to reach."""
    dan = member("Dan")
    view = await world.open(report({"donations": 100, **rules}, dan), report(rules, dan))
    assert said(await world.click(view, MISSING)) == NOTHING_LEFT


async def test_who_can_still_get_there_after_the_season(world):
    """What began in it goes on for some days."""
    rep = report({"games": 500}, member("Alice", games=100), now=AFTER, running={"games"})
    it = await world.click(await world.open(rep), MISSING)
    assert said(it).splitlines() == [
        MISSING,
        "## Clan Games in January: fewer than 500 points (1)",
        "Alice **100**",
    ]


async def test_clan_games_that_are_over_before_their_season(world):
    """February's end three weeks before it: too late to get there then, though the season goes on."""
    await world.clan(CROWS, "Crows", {"games": 500, "donations": 100})
    for tag, name, points in ((ALICE, "Alice", 0), (BOB, "Bob", 4000)):
        await world.member(tag, name, clan=CROWS)
        await world.db.execute(
            "INSERT INTO clan_games_points (games_id, clan_tag, player_tag, points, updated_at) "
            "VALUES ('2027-02', ?, ?, ?, 'x')",
            (CROWS, tag, points),
        )
    world.at(datetime(2027, 2, 27, 12, tzinfo=UTC))
    view = under(await world.run(CROWS))
    assert "Clan Games in February: fewer than 500 points (1)\nAlice" in said(
        await world.click(view, MISSING)
    )
    world.at(datetime(2027, 3, 5, 12, tzinfo=UTC))
    assert "Clan Games" not in said(await world.click(view, MISSING))  # only donations count from now on
    for tag in (ALICE, BOB):
        await world.donates(tag, 100, season_by_id("2027-02-22"))
    it = await world.click(view, MISSING)
    below = "Clan Games in February: fewer than 500 points (1)"
    assert section(embeds(answer(it)), below) == ["Alice **0**"]
    form = await world.form(under(it))
    assert options(form.menu) == [("Alice", "0 of 500 Clan Games points")]


async def test_another_channel_doesnt_change_the_rules(world):
    """The report about last season is by the rules of now, but it can't say what was changed since."""
    await fill(world)
    world.at(NOW + timedelta(days=1))
    await repo.set_channel(world.db, SERVER, RAVENS, 55, LEADER, world.now)
    changed = f"By the rules as they are now. The setup was last changed on {ts(world.now, 'D')}."
    assert changed in said(await world.run(RAVENS, "last")).splitlines()


async def test_a_season_that_ended_meanwhile_is_still_the_one_that_was_opened(world):
    await fill(world)
    view = await world.open()
    world.at(SEASON.end + timedelta(minutes=1))
    it = await world.click(view, SHARE)
    shown = text(embeds(answer(it)))
    assert CHANGED in shown and "Season Dec 28 – Jan 25, 2027\n" in shown and world.posted == []
    assert "Nov 30 – Dec 28, 2026" in said(await world.click(view, LAST))
    # It's too late to get there: this says who didn't.
    late = await world.click(view, MISSING)
    assert "Season Dec 28 – Jan 25, 2027\n" in said(late)
    assert section(embeds(answer(late)), "Donations: fewer than 100")[0] == "Cara **0**, Bob **40**"
    assert "Jan 25 – Feb 22, 2027 · day 1 of 28" in said(await world.click(under(it), THIS))


# ------------------------------------------------------------------ for everyone


ON_LEAVE = [Skip("#DAN", "all", None, NOW)]


@pytest.mark.parametrize(
    ("who", "more", "left_out"),
    [
        ([], {}, ""),
        ([member("Bob", strikes=3), member("Cara", strikes=4)], {}, "the strikes of 2 players"),
        ([member("Bob", strikes=3, banned=True)], {}, "the strikes of 1 player and the ban of 1 player"),
        ([member("Bob", banned=True), member("Cara", banned=True)], {}, "the bans of 2 players"),
        ([member("Bob", heroes=None)], {}, "what ClashHero can't tell"),
        ([member("Dan")], {"skips": ON_LEAVE}, "who is excused"),
        (
            [member("Bob", new=True, joined=NOW, elder=True, town_hall=16)],
            {},
            "new elders and co-leaders below the rules",
        ),
        ([member("Bob", town_hall=16)], {}, "longer-standing members below the rules to join"),
        (
            [
                member("Bob", strikes=3, heroes=None),
                member("Cara", banned=True),
                member("Dan"),
                member("Eve", new=True, joined=NOW, elder=True, town_hall=16),
            ],
            {"skips": ON_LEAVE},
            "the strikes of 1 player, the ban of 1 player, new elders and co-leaders below the rules, what "
            "ClashHero can't tell and who is excused",
        ),
    ],
)
async def test_the_leader_hears_what_was_left_out(world, who, more, left_out):
    rules = {"town_hall": 17, "heroes": 0, "keep": ["heroes"], "war_missed": 4, "strikes": 3}
    view = await world.open(report(rules, member("Alice", wars=missed(4)), *who, **more))
    it = await world.click(view, SHARE)
    first, *rest = said(it).splitlines()
    assert first == "✅ Posted for everyone in this channel. It won't change by itself."
    assert rest == ([f"Left out: {left_out}."] if left_out else [])
    [everybody] = world.posted
    assert "**[Alice]** · **4** missed war attacks" in everybody
    assert not any(word in everybody for word in ("strike", "ban", "Bob", "Cara", "Dan", "Eve", "Excused"))


async def test_other_numbers_dont_hold_a_post_back(world):
    """Nor does what only leaders read."""
    rules = {"war_missed": 4, "strikes": 3}
    first = report(rules, member("Alice", wars=missed(4)), member("Bob"))
    more = report(rules, member("Alice", wars=missed(6), strikes=3), member("Bob"))
    it = await world.click(await world.open(first, more), SHARE)
    [everybody] = world.posted
    assert "**6** missed war attacks" in everybody and "Left out: the strikes of 1 player." in said(it)


async def test_other_people_do(world):
    """The button under the new report is the one to press then: only that is what they have read."""
    rules = {"war_missed": 4}
    first = report(rules, member("Alice", wars=missed(4)), member("Bob"))
    other = report(rules, member("Alice", wars=missed(4)), member("Bob", wars=missed(4)))
    view = await world.open(first, other)
    it = await world.click(view, SHARE)
    assert CHANGED in said(it) and "**[Bob]**" in said(it) and world.posted == []
    assert it.original_edits == [{"view": view}] and button(view, SHARE).disabled
    assert (await world.click(view, SHARE)).followup.sent == []
    await world.click(under(it), SHARE)
    assert ["**[Bob]**" in post for post in world.posted] == [True]


async def test_a_strike_that_came_meanwhile_doesnt_make_an_empty_post(world):
    """Nobody stood out, which everybody may know. Now somebody does, which only leaders may."""
    rules = {"strikes": 3}
    view = await world.open(report(rules, member("Alice")), report(rules, member("Alice", strikes=3)))
    it = await world.click(view, SHARE)
    assert said(it).splitlines()[1] == (
        "⚠️ Nothing was posted: the report has changed since you opened it. What it says now is only for "
        "leaders."
    )
    assert "**3** strikes" in said(it) and world.posted == []
    reads(under(it), LAST, EXCUSE)


async def test_a_double_click_posts_once(world):
    await fill(world)
    view = await world.open()
    first, second = await asyncio.gather(world.click(view, SHARE), world.click(view, SHARE))
    assert len(world.posted) == 1 and [len(it.followup.sent) for it in (first, second)] == [1, 0]
    third = await world.click(view, SHARE)  # sent before the button was seen to be grey
    assert len(world.posted) == 1 and third.followup.sent == []
    assert button(view, SHARE).disabled and not button(view, EXCUSE).disabled
    assert first.original_edits == [{"view": view}]


@pytest.mark.parametrize("label", [LAST, MISSING])
async def test_a_double_click_is_answered_once(world, label):
    await fill(world)
    view = await world.open()
    both = await asyncio.gather(world.click(view, label), world.click(view, label))
    assert [len(it.followup.sent) for it in both] == [1, 0]
    assert len((await world.click(view, label)).followup.sent) == 1  # it can be pressed again


async def test_the_report_was_closed_while_it_was_posted(world, monkeypatch):
    await fill(world)
    view = await world.open()

    async def gone(self, **kw):
        raise discord.HTTPException(NS(status=404, reason="Not Found"), "Unknown Message")

    monkeypatch.setattr(FakeInteraction, "edit_original_response", gone)
    it = await world.click(view, SHARE)
    assert len(world.posted) == 1 and said(it).startswith("✅ Posted for everyone") and "❌" not in said(it)


async def test_a_post_that_couldnt_be_sent_can_be_tried_again(world):
    await fill(world)
    view = await world.open()
    world.here.down = True
    assert "I couldn't post here." in said(await world.click(view, SHARE))
    world.here.down = False
    it = await world.click(view, SHARE)
    assert len(world.posted) == 1 and said(it).startswith("✅ Posted for everyone")


async def test_each_message_of_a_long_post_is_sent_once_whatever_discord_answers(world):
    """The posts are told apart by their nonces: two with the same one would arrive as one."""
    people = [member(f"Player {n:02}", wars=missed(9)) for n in range(60)]
    view = await world.open(report({"war_missed": 4}, *people))
    await world.click(view, SHARE)
    nonces = [kw["nonce"] for _, kw in world.here.sent]
    assert len(nonces) > 1 and len(set(nonces)) == len(nonces)


async def test_a_long_post_that_was_cut_off_goes_on(world, monkeypatch):
    """Trying again sends all of it, and Discord knows by the nonce which messages it has already."""
    people = [member(f"Player {n:02}", wars=missed(9)) for n in range(60)]
    view, send = await world.open(report({"war_missed": 4}, *people)), world.here.send

    async def once(content=None, **kw):
        message = await send(content, **kw)
        world.here.down = True
        return message

    monkeypatch.setattr(world.here, "send", once)
    assert "I couldn't post here." in said(await world.click(view, SHARE))
    monkeypatch.setattr(world.here, "send", send)
    world.here.down = False
    assert "✅ Posted for everyone" in said(await world.click(view, SHARE))
    first, again, *others = [kw["nonce"] for _, kw in world.here.sent]
    assert first == again and others and again not in others


# ------------------------------------------------------------------ the form


def check_limits(form):
    """What Discord takes; discord.py doesn't check it."""
    sent = form.to_dict()
    assert len(sent["title"]) <= 45 and 1 <= len(sent["components"]) <= 5
    for part in sent["components"]:
        assert len(part["label"]) <= 45 and len(part.get("description", "")) <= 100
        inside = part["component"]
        for option in inside.get("options", ()):
            assert 1 <= len(option["label"]) <= 100 and len(option.get("description") or "") <= 100
        values = [o["value"] for o in inside.get("options", ())]
        assert len(values) == len(set(values)) <= 25
    return [part["label"] for part in sent["components"]]


async def test_the_form(world):
    joined = {"new": True, "joined": NOW}
    form = await world.form(
        await world.open(
            report(
                {"town_hall": 18, "keep": ["town_hall"], "war_missed": 4, "cwl_wars": 1, "strikes": 1},
                member("Alice", wars=missed(5), strikes=1, **joined),
                member("Bob", wars=missed(4), town_hall=18),
                member("Cara", town_hall=18, first_cwl_after=0),
                member("Dan", elder=True, **joined),
                member("Eve", town_hall=18),
                member("Finn"),
            )
        )
    )
    assert form.title == "Excuse somebody · Ravens"
    assert check_limits(form) == ["Somebody the report names", "Or somebody else", "What should happen?"]
    assert options(form.menu) == [  # as they come in the report, each once
        (
            "Alice",
            "Town Hall 17, needs 18 · 5 missed war attacks (4 are too many) · 1 strike (1 is too many)",
        ),
        ("Dan", "Town Hall 17, needs 18"),
        ("Finn", "Town Hall 17, needs 18"),
        ("Bob", "4 missed war attacks (4 are too many)"),
        ("Cara", "0 of 1 war before a first CWL"),
    ]
    assert not form.menu.required and form.menu.min_values == 0 and not form.typed.required
    assert [o.label for o in form.choice.options] == [
        "They're fine with us: the rules to join don't count",
        "Leave them out this season",
        "Leave them out for good",
    ]


@pytest.mark.parametrize(
    ("who", "offered"),
    [
        ({"new": True, "joined": NOW, "town_hall": 16}, True),
        ({"new": True, "joined": NOW, "town_hall": 16, "elder": True}, True),
        ({"town_hall": 16}, True),  # somebody who's been here for long: these rules are for everybody
        ({"heroes": None}, True),  # not read yet
        ({"wars": missed(4)}, False),
    ],
)
async def test_the_rules_to_join_are_only_a_choice_when_somebody_is_below_them(world, who, offered):
    rules = {"town_hall": 17, "heroes": 0, "keep": ["town_hall", "heroes"], "war_missed": 4}
    form = await world.form(await world.open(report(rules, member("Alice", **who))))
    assert any(o.label.startswith(FINE) for o in form.choice.options) is offered


async def test_whoever_was_here_before_can_be_excused_from_the_rules_to_join(world):
    """They come after everybody who stands out or is excused."""
    rules = {"town_hall": 18, "war_missed": 4}
    form = await world.form(
        await world.open(
            report(
                rules,
                member("Alice"),
                member("Bob", wars=missed(4)),
                member("Cara", new=True, joined=NOW),
                member("Dan"),
                skips=ON_LEAVE,
            )
        )
    )
    assert options(form.menu) == [
        ("Cara", "Town Hall 17, needs 18"),
        ("Bob", "4 missed war attacks (4 are too many)"),
        ("Dan", "Excused now"),
        ("Alice", "Town Hall 17, needs 18"),
    ]
    form = await world.form(await world.open(report(rules, member("Alice"))))
    assert [o.label for o in form.choice.options][0].startswith(FINE)


async def test_somebody_who_is_excused_and_named_all_the_same(world):
    """Discord doesn't take a menu that has him twice."""
    bob = member("Bob", new=True, joined=NOW, wars=missed(4))
    rep = report({"town_hall": 18, "war_missed": 4}, bob, skips=[Skip("#BOB", "join", None, NOW)])
    form = await world.form(await world.open(rep))
    check_limits(form)
    assert options(form.menu) == [("Bob", "4 missed war attacks (4 are too many)")]


async def test_the_form_when_nobody_stands_out(world):
    form = await world.form(await world.open(report({"town_hall": 17, "war_missed": 4}, member("Alice"))))
    assert form.menu is None and form.typed.required
    assert check_limits(form) == ["Whom?", "What should happen?"]
    assert [o.label for o in form.choice.options] == [SEASON_ONLY, FOR_GOOD]  # nobody is below the others


async def test_the_form_under_the_report_of_a_season_thats_over(world):
    rules = {"war_missed": 4, "donations": 100, "town_hall": 18, "wars": 4}
    form = await world.form(
        await world.open(
            report(
                rules,
                member("Alice", donated=20, wars=missed(4), opted_in=False),
                member("Bob", donated=0),
                member("Cara", donated=100, new=True, joined=SEASON.start),
                now=AFTER,
            )
        )
    )
    check_limits(form)
    assert options(form.menu) == [
        ("Alice", "4 missed war attacks (4 are too many) · 0 of 4 wars · 20 of 100 donations"),
        ("Bob", "0 of 100 donations"),
        ("Cara", "Town Hall 17, needs 18"),
    ]
    assert [o.label for o in form.choice.options][1] == "Leave them out of the season Dec 28 – Jan 25, 2027"


async def test_more_people_than_a_menu_holds(world):
    people = [member(f"Player {n:02}", wars=missed(9)) for n in range(26)]
    form = await world.form(await world.open(report({"war_missed": 4}, *people)))
    check_limits(form)
    label = form.children[0]
    assert len(form.menu.options) == 25
    assert label.description == "The first 25 of 26. For anybody else, use the field below."
    it = await world.submit(form, FOR_GOOD, typed="Player 25")
    assert "**Player 25**" in said(it) and await world.excused() == [("#PLAYER 25", "all", None)]
    form = await world.form(await world.open(report({"war_missed": 4}, *people[:25])))
    assert len(form.menu.options) == 25 and form.children[0].description is None


async def test_names_and_reasons_in_the_menu(world, monkeypatch):
    """A menu shows no Markdown and none of the bot's icons in its text, and two of a name are told apart."""
    icons = {name: f"<:{name}:1316567890123456789>" for name in ("th17", "lt_electro_league_31")}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    given = {"new": True, "joined": NOW, "best_league": "Electro League 31", "town_hall": 17}
    nobody = member("Dan", **given)
    nobody.name = "\u3164"
    twin = member("Alice", **given)
    twin.tag = "#PYC"
    people = [member("Alice", **given), twin, member("*_Bob_*", **given), nobody]
    rep = report({"league": "Legend League III"}, *people)
    assert "<:lt_electro_league_31:" in text(report_embeds(rep, page.Clan(RAVENS, "Ravens")))
    form = await world.form(await world.open(rep))
    check_limits(form)
    assert [o.label for o in form.menu.options] == ["Alice (#ALICE)", "Alice (#PYC)", "*_Bob_*", "#DAN"]
    assert {o.description for o in form.menu.options} == {"Electro League 31, needs Legend League III"}
    assert {o.emoji.name for o in form.menu.options} == {"th17"}


async def test_everything_at_its_longest_fits(world):
    await world.db.execute("UPDATE clans SET name = ?", ("W" * 120,))
    worst = {"wars": missed(99), "strikes": 99, "banned": True, "town_hall": 1, "best_league": None}
    worst |= {"heroes": {f"Hero {n}": (1, 100) for n in range(6)}, "first_cwl_after": 0, "districts": 99}
    rules = {"town_hall": 18, "heroes": 0, "war_missed": 1, "strikes": 1, "cwl_wars": 9, "districts": 1}
    people = [member("W" * 120 + str(n), new=True, joined=NOW, **worst) for n in range(40)]
    form = await world.form(await world.open(report(rules, *people, skips=[Skip("#X", "all", None, NOW)])))
    check_limits(form)
    assert all(o.description.endswith("…") for o in form.menu.options)


# ------------------------------------------------------------------ what the form does


async def test_fine_with_us(world):
    """They're off the list of new members, but what they do in the clan still counts."""
    await fill(world)
    it = await world.excuse(await world.open(), FINE, pick=ALICE)
    assert said(it) == (
        "✅ The rules to join don't count for **Alice** as long as they stay in **Ravens**.\n"
        f"-# To undo it later, {UNDO_LATER}"
    )
    assert await world.excused() == [(ALICE, "join", None)]
    again = said(await world.run(RAVENS))
    assert "below the rules" not in again and "Alice (from the rules to join)" in again


async def test_fine_with_us_when_theres_more(world):
    await fill(world)
    await world.war(11, ALICE)
    await world.war(13, ALICE)
    world.at(datetime(2027, 1, 16, 12, tzinfo=UTC))
    it = await world.excuse(await world.open(), FINE, pick=ALICE)
    assert "\nThe report still names them: **4** missed war attacks (4 are too many)." in said(it)
    assert await world.excused() == [(ALICE, "join", None)]


@pytest.mark.parametrize(
    ("who", "why"),
    [
        (
            BOB,
            "**Bob** isn't named for the rules to join, but for something else: **6** missed war attacks (4 "
            "are too many). Press **Excuse somebody** again and pick another choice.",
        ),
        (DAN, "**Dan** isn't named for the rules to join, so there's nothing to excuse them from."),
        (EVE, "The rules to join don't count for **Eve** already."),
    ],
)
async def test_fine_with_us_makes_no_sense_for_everybody(world, who, why):
    await fill(world)
    await world.member(EVE, "Eve", th=11, days=2)
    await repo.skip(world.db, SERVER, RAVENS, [EVE], "join", None, LEADER, NOW)
    before = await world.excused()
    it = await world.excuse(await world.open(), FINE, typed=who)
    assert said(it) == f"❌ {why}" and await world.excused() == before


async def test_somebody_whose_account_wasnt_read_can_be_fine_all_the_same(world):
    await repo.save_rules(world.db, SERVER, RAVENS, {"heroes": 0, "town_hall": None}, LEADER, NOW)
    await world.member(ALICE, "Alice", days=2)
    view = await world.open()
    assert "Rushed hero levels: not known yet: Alice" in said(await world.run(RAVENS))
    await world.excuse(view, FINE, typed="Alice")
    assert await world.excused() == [(ALICE, "join", None)]
    it = await world.run(RAVENS)  # where the answer says that it can be undone
    assert section(embeds(answer(it)), "Excused") == ["Alice (from the rules to join)"]
    await world.excuse(under(it), AGAIN, pick=ALICE)
    assert await world.excused() == []


async def test_left_out_for_good(world):
    await fill(world)
    it = await world.excuse(await world.open(), FOR_GOOD, pick=CARA)
    assert said(it) == (
        "✅ No rule of **Ravens** counts for **Cara** any more.\n-# To undo it later, take them off the list "
        "in `/requirements setup`, **Strikes and exceptions**."
    )
    assert await world.excused() == [(CARA, "all", None)]
    for season in (None, "last"):
        assert section(embeds(answer(await world.run(RAVENS, season))), "Excused") == [
            "Cara (from all rules)"
        ]


async def test_who_changed_something_last(world):
    """The setup page says it, right below the list of accounts that are left out for good."""
    await fill(world)
    await world.db.execute("UPDATE clan_requirements SET updated_by = 8")
    before = await repo.get(world.db, SERVER, RAVENS)
    world.at(NOW + timedelta(hours=1))
    await world.excuse(await world.open(), SEASON_ONLY, pick=BOB)
    assert await repo.get(world.db, SERVER, RAVENS) == before
    await world.excuse(await world.open(), FOR_GOOD, pick=CARA)
    setup = await repo.get(world.db, SERVER, RAVENS)
    assert setup == replace(before, updated_by=LEADER, updated_at=world.now)


async def test_left_out_of_a_season_thats_over(world):
    """It's about the report they're reading. In the season that runs now the rules count."""
    await fill(world)
    it = await world.excuse(await world.open(season="last"), "Leave them out of the season Nov 30", pick=BOB)
    assert said(it) == (
        "✅ No rule of **Ravens** counts for **Bob** in the season Nov 30 – Dec 28, 2026.\n"
        f"-# To undo it later, {UNDO_LATER.replace('new report', 'new report of that season')}"
    )
    assert await world.excused() == [(BOB, "all", BEFORE.end.isoformat())]
    assert "Bob (from all rules this season)" in said(await world.run(RAVENS, "last"))
    assert "**[Bob]** · **6** missed war attacks" in said(await world.run(RAVENS))


async def test_fine_with_us_in_a_season_thats_over(world):
    """Eve was new then and isn't now. As they're still below the rules, both reports can undo it."""
    await world.member(EVE, "Eve", th=16, days=39)
    it = await world.excuse(await world.open(season="last"), FINE, pick=EVE)
    assert "❌" not in said(it)
    for season in (None, "last"):
        form = await world.form(await world.open(season=season))
        assert AGAIN in [o.label for o in form.choice.options]
    assert said(it).endswith(f"-# To undo it later, {UNDO_LATER.replace('report', 'report of that season')}")


async def test_left_out_of_a_season_thats_over_and_fine_with_us_since(world):
    await fill(world)
    await world.excuse(await world.open(), FINE, pick=ALICE)
    await world.db.execute("UPDATE clan_membership_events SET occurred_at = '2026-12-20T00:00:00+00:00'")
    it = await world.excuse(await world.open(season="last"), LAST_SEASON, typed="Alice")
    assert " in the season Nov 30 – Dec 28, 2026.\n" in said(it)
    assert [what for _, what, _ in await world.excused()] == ["all", "join"]


async def test_left_out_of_a_season_that_ended_while_the_form_was_open(world):
    await fill(world)
    form = await world.form(await world.open())
    world.at(SEASON.end + timedelta(minutes=1))
    it = await world.submit(form, SEASON_ONLY, pick=BOB)
    assert "counts for **Bob** in the season Dec 28 – Jan 25, 2027.\n" in said(it)
    assert "Bob (from all rules this season)" in said(await world.run(RAVENS, "last"))
    assert "Excused" not in said(await world.run(RAVENS))


async def test_left_out_this_season_and_not_the_one_before(world):
    await fill(world)
    await world.excuse(await world.open(), SEASON_ONLY, pick=BOB)
    assert "Bob (from all rules this season)" in said(await world.run(RAVENS))
    it = await world.run(RAVENS, "last")
    assert section(embeds(answer(it)), "Donations: fewer than 100") == ["Bob **0**, Cara **0**, Dan **0**"]
    assert "Excused" not in said(it)


async def test_left_out_of_one_season_after_the_other(world):
    """The last season's report may still have to go out: that they were left out of it has to stay."""
    await fill(world)
    world.at(BEFORE.end - timedelta(days=2))
    await world.excuse(await world.open(), SEASON_ONLY, typed="Bob")
    world.at(NOW)
    assert "**[Bob]** · **6** missed war attacks" in said(await world.run(RAVENS))  # it ended
    await world.excuse(await world.open(), SEASON_ONLY, pick=BOB)
    for season in (None, "last"):
        shown = embeds(answer(await world.run(RAVENS, season)))
        assert section(shown, "Excused") == ["Bob (from all rules this season)"]


@pytest.mark.parametrize(
    ("choice", "until"), [(SEASON_ONLY, f", until {ts(SEASON.end, 'D')}"), (FOR_GOOD, "")]
)
async def test_left_out_of_both_seasons(world, choice, until):
    """Somebody who's away over the end of a season. The later exception doesn't end with the other one."""
    await fill(world)
    await world.excuse(await world.open(), choice, pick=BOB)
    it = await world.excuse(await world.open(season="last"), LAST_SEASON, typed="Bob")
    assert said(it) == (
        "✅ No rule of **Ravens** counts for **Bob** in the season Nov 30 – Dec 28, 2026 and after it"
        f"{until}.\n-# To undo it later, press **Excuse somebody** under a new report of that season and "
        "pick **Count the rules for them again**."
    )
    for season in ("last", None):
        assert "Excused\nBob (from all rules" in said(await world.run(RAVENS, season))
    await world.excuse(await world.open(season="last"), AGAIN, pick=BOB)
    assert await world.excused() == []


async def test_for_good_since_the_season_before(world):
    """Leaving them out of that season too doesn't end it, and changing it later leaves that season alone."""
    await fill(world)
    world.at(BEFORE.end - timedelta(days=2))
    await world.excuse(await world.open(), FOR_GOOD, typed="Bob")
    world.at(NOW)
    it = await world.excuse(await world.open(season="last"), LAST_SEASON, typed="Bob")
    assert said(it) == (
        "✅ No rule of **Ravens** counts for **Bob** in the season Nov 30 – Dec 28, 2026 and after it.\n"
        "-# To undo it later, take them off the list in `/requirements setup`, **Strikes and exceptions**."
    )
    assert await world.excused() == [(BOB, "all", None)]
    for choice in (FOR_GOOD, SEASON_ONLY):
        await world.excuse(await world.open(), choice, pick=BOB)
    assert await world.excused() == [(BOB, "all", SEASON.end.isoformat())]
    for season in ("last", None):
        assert "Excused\nBob (from all rules this season)" in said(await world.run(RAVENS, season))


async def test_the_rules_count_again(world):
    """The Undo button is gone after a quarter of an hour, and somebody else may have excused them."""
    await fill(world)
    view = await world.open()
    assert AGAIN not in [o.label for o in (await world.form(view)).choice.options]
    await repo.skip(world.db, SERVER, RAVENS, [BOB], "all", SEASON.end, LEADER, NOW)
    await repo.skip(world.db, SERVER, RAVENS, [ALICE], "join", None, LEADER, NOW)
    form = await world.form(await world.open())
    check_limits(form)
    assert options(form.menu) == [
        ("Cara", "3 strikes (3 are too many)"),
        ("Alice", "Excused now"),
        ("Bob", "Excused now"),
    ]
    it = await world.submit(form, AGAIN, pick=BOB)
    assert said(it) == "✅ All rules of **Ravens** count for **Bob** now."
    assert await world.excused() == [(ALICE, "join", None)]
    it = await world.submit(form, AGAIN, typed="Dan")  # nobody had excused him: it's true all the same
    assert said(it) == "✅ All rules of **Ravens** count for **Dan** now."


async def test_a_wrong_choice_is_put_right_by_another_one(world):
    await fill(world)
    view = await world.open()
    await world.excuse(view, FOR_GOOD, pick=BOB)
    await world.excuse(view, SEASON_ONLY, pick=BOB)
    assert await world.excused() == [(BOB, "all", SEASON.end.isoformat())]


@pytest.mark.parametrize(
    "choices",
    [
        (LAST_SEASON, FOR_GOOD, SEASON_ONLY),
        (LAST_SEASON, SEASON_ONLY, FOR_GOOD, SEASON_ONLY),
        (FOR_GOOD, LAST_SEASON, FOR_GOOD, SEASON_ONLY),
    ],
)
async def test_putting_it_right_keeps_what_was_said_about_the_last_season(world, choices):
    """Somebody picks "for good" by mistake, and then what they meant."""
    await fill(world)
    for choice in choices:
        view = await world.open(season="last" if choice == LAST_SEASON else None)
        await world.excuse(view, choice, typed="Bob")
    for season in ("last", None):
        assert "Excused\nBob (from all rules this season)" in said(await world.run(RAVENS, season))


async def test_undo(world):
    await fill(world)
    it = await world.excuse(await world.open(), FOR_GOOD, pick=BOB)
    view = reads(under(it), "Undo")
    refused = await world.click(view, "Undo", PLAYER)
    assert "You need Manage Server" in said(refused) and len(await world.excused()) == 1
    done = await world.click(view, "Undo")
    [edit] = done.original_edits
    assert edit["view"] is None and view.is_finished() and await world.excused() == []
    assert text(embeds(edit)) == "✅ Undone: all rules of **Ravens** count for **Bob** again."

    view = under(await world.excuse(await world.open(), FOR_GOOD, pick=BOB))
    both = await asyncio.gather(world.click(view, "Undo"), world.click(view, "Undo"))
    assert [len(it.original_edits) for it in both] == [1, 0]


async def test_undo_when_the_clan_or_its_rules_are_gone(world):
    await fill(world)
    view = under(await world.excuse(await world.open(), FOR_GOOD, pick=BOB))
    await world.db.remove_guild_clan(SERVER, RAVENS)
    assert "**Ravens** isn't linked to this server any more." in said(await world.click(view, "Undo"))
    assert len(await world.excused()) == 1  # the rules and exceptions wait until it's back
    await world.db.add_guild_clan(SERVER, RAVENS)
    await repo.delete(world.db, SERVER, RAVENS)
    assert "**Ravens** has no rules yet." in said(await world.click(view, "Undo"))


async def test_undo_goes_grey_when_it_stops_working(world):
    await fill(world)
    it = await world.excuse(await world.open(), FOR_GOOD, pick=BOB)
    view = under(it)
    await view.on_timeout()
    assert it.followup.messages[-1].edits == [{"view": view}] and button(view, "Undo").disabled


# ------------------------------------------------------------------ whom the form is about


@pytest.mark.parametrize(
    "typed",
    ["Dan", " dan ", DAN, "PQ9", "pq9", "https://link.clashofclans.com/en?action=OpenPlayerProfile&tag=PQ9"],
)
async def test_somebody_else_by_name_tag_or_link(world, typed):
    await fill(world)
    it = await world.excuse(await world.open(), FOR_GOOD, typed=typed)
    assert "for **Dan** any more" in said(it) and await world.excused() == [(DAN, "all", None)]


async def test_a_name_comes_before_a_tag_without_its_sign(world):
    await fill(world)
    await world.member("#QQQ", "PQ9")
    await world.excuse(await world.open(), FOR_GOOD, typed="PQ9")
    assert await world.excused() == [("#QQQ", "all", None)]


@pytest.mark.parametrize(
    ("who", "why"),
    [
        ({}, "Pick somebody from the list, or type who you mean."),
        ({"typed": "  "}, "Pick somebody from the list, or type who you mean."),
        (
            {"pick": ALICE, "typed": "Dan"},
            "You picked somebody from the list and typed somebody else. Excuse them one at a time.",
        ),
        ({"typed": "Dan, Bob"}, "Excuse them one at a time."),
        (
            {"typed": "_Finn_"},
            r'Nobody in the clan is called "\_Finn\_". Names can change, so write the tag, like "#2PP0JCCL".',
        ),
        ({"typed": "#PYC"}, "`#PYC` isn't in **Ravens**."),
        ({"typed": "#ABC"}, "A tag has only the characters 0289PYLQGRJCUV, so"),
    ],
)
async def test_nobody_is_excused_by_mistake(world, who, why):
    await fill(world)
    it = await world.excuse(await world.open(), FOR_GOOD, **who)
    assert said(it).startswith(f"❌ {why}") and await world.excused() == []


async def test_the_same_person_picked_and_typed(world):
    await fill(world)
    await world.excuse(await world.open(), FOR_GOOD, pick=BOB, typed="bob")
    assert await world.excused() == [(BOB, "all", None)]


async def test_two_members_of_the_same_name(world):
    await fill(world)
    await world.member("#PYC", "Dan")
    it = await world.excuse(await world.open(), FOR_GOOD, typed="Dan")
    assert '"Dan" can be 2 players in the clan (#PQ9, #PYC).' in said(it) and await world.excused() == []


async def test_somebody_who_left_while_the_form_was_open(world):
    await fill(world)
    form = await world.form(await world.open())
    await world.db.execute("UPDATE players SET clan_tag = NULL WHERE player_tag = ?", (BOB,))
    it = await world.submit(form, FOR_GOOD, pick=BOB)
    assert said(it) == "❌ **Bob** isn't in **Ravens** any more." and await world.excused() == []


async def test_who_wasnt_there_in_a_season_thats_over(world):
    await fill(world)
    view = await world.open(season="last")
    for typed in ("alice", ALICE, "pq0"):  # she's in the clan now, so it can't say that nobody is called so
        it = await world.excuse(view, FOR_GOOD, typed=typed)
        assert said(it) == "❌ **Alice** wasn't in **Ravens** when that season ended."
    it = await world.excuse(view, FOR_GOOD, typed="#PYC")
    assert said(it) == "❌ `#PYC` wasn't in **Ravens** when that season ended."


# ------------------------------------------------------------------ old data


async def test_everything_says_when_the_bots_data_is_old(world):
    await fill(world)
    asked = []

    def fresh_for(*loops):
        asked.append(set(loops))
        return False

    world.bot.collector = NS(fresh_for=fresh_for, in_maintenance=False)
    old = "⚠️ ClashHero is still catching up with the game, so this may be out of date."
    it = await world.run(RAVENS)
    assert said(it).splitlines()[:2] == ["Requirements", old]
    assert asked[0] == {"clans", "players", "wars", "raids"}
    view = under(it)
    assert said(await world.click(view, MISSING)).splitlines()[:2] == [MISSING, old]
    await world.click(view, SHARE)
    assert world.posted[0].splitlines()[1] == old
    await world.flag(DAN)
    await world.donates(CARA, 1)
    view = under(await world.run(RAVENS))
    await world.war(11, CARA, ALICE)
    await world.war(13, CARA, ALICE)
    world.at(datetime(2027, 1, 16, 12, tzinfo=UTC))
    assert said(await world.click(view, SHARE)).splitlines()[1:3] == [CHANGED, old]
    world.at(NOW)
    await world.clan(CROWS, "Crows", {"donations": 100})
    assert said(await world.run()).splitlines()[1] == old

    world.bot.collector.in_maintenance = True
    world.bot.collector.maintenance_since = datetime(2027, 1, 13, 11, 5, tzinfo=UTC)
    assert said(await world.run(RAVENS)).splitlines()[1] == (
        "🛠️ Clash of Clans API maintenance since 11:05 UTC: data is paused and may be out of date"
    )


async def test_names_cant_break_the_answers(world):
    await world.db.execute("UPDATE clans SET name = '*The* Ravens'")
    await world.member(BOB, "_Bob_")
    it = await world.excuse(await world.open(), FOR_GOOD, typed=BOB)
    assert said(it).startswith(r"✅ No rule of **\*The\* Ravens** counts for **\_Bob\_** any more.")
    form = await world.form(await world.open())
    await world.db.execute("UPDATE players SET clan_tag = NULL")
    it = await world.submit(form, FOR_GOOD, typed=BOB)
    assert said(it) == r"❌ **\_Bob\_** isn't in **\*The\* Ravens** any more."
    await repo.delete(world.db, SERVER, RAVENS)
    with pytest.raises(page.ResolveError, match=r"^\*\*\\\*The\\\* Ravens\*\* has no rules yet"):
        await world.run(RAVENS)
