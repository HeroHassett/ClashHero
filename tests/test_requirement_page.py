"""``/requirements setup``: the page a clan's rules are set on and its forms, with the real views and forms
against a real (in-memory) database. Presses, picks and sent forms go through discord.py's own handling, in
the shape in which Discord sends them."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import MANAGER, act, button, buttons, managers
from test_bases_after_restart import answers, restarted  # noqa: F401 (a fixture)
from test_push_flows import Bot, Channel, Guild
from test_requirement_embeds import text
from test_threads import quiet_thread
from test_war import add_member, add_war

from clashhero.cogs import _requirement_page as views
from clashhero.cogs._requirement_text import NAMES, change_text, keep_text, rules_by_group
from clashhero.cogs.requirements import Requirements
from clashhero.repos import requirements as repo
from clashhero.repos.ranked_weeks import last_four, save_leagues
from clashhero.repos.requirement_rules import GROUPS, JOINING, RULES, Kind, seasonal
from clashhero.utils import checks, ranked
from clashhero.utils.fmt import and_list, ts
from clashhero.utils.style import FAILURE, GOLD, SUCCESS

SERVER, RAVENS, CROWS = 1, "#2PP", "#28P"
PLAYER = 5  # somebody without the Bot Manager role
OTHER_LEADER = 8
LEADERS, OPEN, SILENT, THREAD = 500, 501, 502, 503  # channels: for leaders, for everyone, without rights
NOW = datetime(2027, 1, 12, 12, tzinfo=UTC)  # in the season from December 28 to January 25
SEASON_END = datetime(2027, 1, 25, 5, tzinfo=UTC)
TAGS = {
    "Alice": "#PQ0",
    "Bob": "#PQ2",
    "Cara": "#PQ8",
    "Dan": "#PQ9",
    "Eve": "#PQY",
}
ALL_RULES = {  # each at its longest
    "town_hall": 18,
    "league": "P.E.K.K.A League 22",
    "heroes": 500,
    "keep": ["town_hall", "league"],
    "wars": 28,
    "war_missed": 100,
    "war_rate": 100,
    "war_rate_on": "higher",
    "war_loot": 100,
    "cwl_missed": 7,
    "cwl_repeats": 7,
    "cwl_wars": 28,
    "games": 50_000,
    "raids": 4,
    "raid_attacks": 6,
    "districts": 100,
    "wins": 10_000,
    "donations": 1_000_000,
    "points": 10_000,
    "away": 90,
    "strikes": 100,
}
assert ALL_RULES.keys() == RULES.keys()


@pytest.fixture(autouse=True)
def only_managers(monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)


class Room(Channel):
    """A text channel, with what the bot may do in it."""

    guild, type = Guild(), discord.ChannelType.text

    def __init__(self, cid, *, private=True, may=None):
        super().__init__(cid, private=private)
        self.may = discord.Permissions.all() if may is None else may

    def permissions_for(self, who):
        return super().permissions_for(who) if who == "everyone" else self.may


class World:
    """A server with two clans that the bot has followed since November, and the page of one of them as a
    leader has it before them. It's drawn anew with every press."""

    def __init__(self, db, monkeypatch):
        self.db, self.monkeypatch = db, monkeypatch
        silent = discord.Permissions(view_channel=True, embed_links=True)
        rooms = [Room(LEADERS), Room(OPEN, private=False), Room(SILENT, may=silent)]
        self.bot = Bot(db, rooms)
        self.at(NOW)

    def at(self, now):
        self.now = now
        self.monkeypatch.setattr(views, "_now", lambda: now)

    async def link(self, tag, name, added="2026-11-01 12:00:00"):
        await self.db.execute(
            "INSERT OR REPLACE INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name)
        )
        await self.db.execute(
            "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (?, ?, ?)", (SERVER, tag, added)
        )

    async def member(self, name, *, th=17, joined=None):
        """Somebody in the clan: for longer than the bot knows, or since they joined."""
        await self.db.execute(
            "INSERT INTO players (player_tag, name, town_hall, league, clan_tag, clan_role, last_seen, "
            "updated_at) VALUES (?, ?, ?, 'Legend League II', ?, 'member', ?, 'x')",
            (TAGS[name], name, th, RAVENS, self.now.isoformat()),
        )
        if joined:
            await self.db.execute(
                "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
                "VALUES (?, ?, 'join', ?)",
                (RAVENS, TAGS[name], joined.isoformat()),
            )

    async def leaves(self, name, at):
        await self.db.execute(
            "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
            "VALUES (?, ?, 'leave', ?)",
            (RAVENS, TAGS[name], at.isoformat()),
        )
        await self.db.execute("UPDATE players SET clan_tag = NULL WHERE player_tag = ?", (TAGS[name],))

    async def listed(self, *names):
        """The clan's last member list, by which names are read."""
        members = {TAGS[name]: {"name": name} for name in names}
        await self.db.save_snapshot(f"clan:{RAVENS}", {"members": members}, self.now.isoformat())

    async def flag(self, name, kind, weight=1):
        await self.db.execute(
            "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at, weight) "
            "VALUES (?, ?, ?, 5, 'x', ?)",
            (SERVER, TAGS[name], kind, weight),
        )

    async def war(self, start, *missed):
        """A war that's over, in which these members didn't use their attacks."""
        war = await add_war(self.db, RAVENS)
        await self.db.execute(
            "UPDATE wars SET preparation_start = ?, end_time = ? WHERE id = ?",
            (start.isoformat(), (start + timedelta(days=2)).isoformat(), war),
        )
        for position, name in enumerate(missed, 1):
            await add_member(self.db, war, TAGS[name], name, 17, position)

    async def rules(self, clan=RAVENS, by=OTHER_LEADER, **rules):
        """What's saved from elsewhere: by another leader, or before the page was opened."""
        await repo.save_rules(self.db, SERVER, clan, rules, by, self.now)

    async def setup(self, clan=RAVENS):
        return await repo.get(self.db, SERVER, clan)

    async def left_out(self):
        return set(await repo.skips(self.db, SERVER, RAVENS, self.now))

    # ------------------------------------------------------------- what the leader does

    async def open(self, clan=RAVENS):
        """The command: the page."""
        it = act(self.bot, guild=Guild())
        await Requirements.setup_page.callback(Requirements(self.bot), it, clan)
        return self.see(it)

    def see(self, it):
        """What the message shows after ``it``, if that changed it."""
        if it.original_edits:
            self.embeds, self.page = it.original_edits[-1]["embeds"], it.original_edits[-1]["view"]
        return it

    async def click(self, item, *, user=MANAGER, page=None, **data):
        it = act(self.bot, user, guild=Guild())
        it.data, it._state = data, None
        await (page or self.page)._scheduled_task(item, it)
        return self.see(it)

    async def press(self, label, **kw):
        return await self.click(button(kw.get("page") or self.page, label), **kw)

    async def form(self, group):
        """Press a group's button: its form."""
        it = await self.press(group)
        return it.response.last("modal")["modal"]

    async def send(self, form, *, user=MANAGER, lost=(), **typed):
        """Send a form back as Discord does, with what's typed or picked in some of its fields. ``lost``:
        fields that don't come back at all."""
        it = act(self.bot, user, guild=Guild())
        it.data = {"components": sent_back(form, typed, lost)}
        await form._scheduled_task(it, it.data["components"], {})
        return self.see(it)

    async def fill_in(self, group, **typed):
        return await self.send(await self.form(group), **typed)

    async def pick_channel(self, *picked, **kw):
        """Pick one of the server's channels or threads in the menu, or none."""
        found = {}
        for cid in picked:
            thread = self.bot.channels.get(cid)
            kind = getattr(thread, "type", discord.ChannelType.text)
            found[str(cid)] = {"id": str(cid), "name": "picked", "type": kind.value, "permissions": "0"}
            if kind is not discord.ChannelType.text:
                found[str(cid)] |= {
                    "parent_id": str(LEADERS),
                    "owner_id": "7",
                    "member_count": 1,
                    "message_count": 1,
                    "thread_metadata": {
                        "archived": False,
                        "auto_archive_duration": 60,
                        "archive_timestamp": "2026-12-20T00:00:00+00:00",
                    },
                }
        menu = channel_menu(self.page)
        return await self.click(menu, values=list(found), resolved={"channels": found}, **kw)

    # ------------------------------------------------------------- what the leader sees

    @property
    def top(self):
        """The lines above the rules."""
        return (self.embeds[0].description or "").split("\n")

    @property
    def result(self):
        """What stands below the page."""
        [_, below] = self.embeds
        return below.description


def sent_back(form, typed, lost=()):
    """The parts of a form as Discord sends them: filled in as it was shown, unless something else was typed
    or picked."""
    assert typed.keys() <= form.parts.keys()
    components = []
    for field, label in zip(form.parts, form.to_dict()["components"], strict=True):
        part = label["component"]
        back = {"type": part["type"], "id": 1, "custom_id": part["custom_id"]}
        default = [o["value"] for o in part.get("options", ()) if o.get("default")]
        left = typed.get(field, default)
        match part["type"]:
            case 4:  # a text
                back["value"] = typed.get(field, part.get("value", ""))
            case 3 | 22:  # a menu, ticks
                back["values"] = left if isinstance(left, list) else [left]
            case 21:  # radio buttons
                back["value"] = left[0] if isinstance(left, list) else left
        if field not in lost:
            components.append({"type": 18, "id": 2, "component": back})
    return components


def channel_menu(page):
    [menu] = [item for item in page.children if isinstance(item, discord.ui.ChannelSelect)]
    return menu


def held(form):
    """What's in a form's fields when it opens."""
    back = [part["component"] for part in sent_back(form, {})]
    return {f: c.get("values", c.get("value")) for f, c in zip(form.parts, back, strict=True)}


@pytest.fixture
async def world(db, monkeypatch):
    w = World(db, monkeypatch)
    await w.link(RAVENS, "Ravens")
    await w.link(CROWS, "Crows", "2026-11-02 12:00:00")
    return w


# ------------------------------------------------------------------ the page


async def test_the_page_of_a_clan_without_rules(world):
    it = await world.open()
    assert it.response.calls == [("defer", None, {"ephemeral": True, "thinking": True})]
    [e] = world.embeds
    assert (e.title, e.color, e.author.name) == ("Requirements", GOLD, "Ravens")
    assert world.top == [
        "This clan has no rules yet. Press a group below to set some: every one of them is optional.",
        "Pick a leaders' channel below, or nothing is posted by itself.",
    ]
    assert e.fields == []
    rows = [[c.get("label") for c in row["components"]] for row in world.page.to_components()]
    assert rows == [
        ["To join", "War", "CWL", "Raids and Clan Games", "Activity"],
        ["Strikes and exceptions", "Open report", "Copy from another clan", "Delete all rules"],
        ["New members: on", "Reached limits: on", "Season report: on"],
        [None],
    ]
    greyed = [b.label for b in world.page.children if getattr(b, "label", None) and b.disabled]
    assert greyed == ["Open report", "Copy from another clan", "Delete all rules"]
    menu = channel_menu(world.page)
    assert (menu.placeholder, menu.default_values, menu.min_values) == ("Leaders' channel or thread", [], 0)
    assert world.page.timeout == 840 and world.page.origin is it


async def test_the_rules_stand_on_the_page_by_group(world):
    await world.rules(**{**ALL_RULES, "war_missed": 4, "strikes": 1}, by=7)
    await world.rules(CROWS, wars=4)
    await world.member("Alice")
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"], "#PQQ"], "all", None, 7, NOW)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Bob"]], "all", SEASON_END, 7, NOW)  # not for good
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Cara"]], "join", None, 7, NOW)  # not all rules
    await world.open()
    *groups, last = [(f.name, f.value) for f in world.embeds[0].fields]
    lines = rules_by_group((await world.setup()).rules)
    lines["strikes"].append("Left out of all rules: **Alice**, `#PQQ`")
    titles = {
        "accounts": "👑 To join",
        "war": "⚔️ War",
        "cwl": "🏆 CWL",
        "clan": "🏰 Raids and Clan Games",
        "activity": "⏱️ Activity",
        "strikes": "⚠️ Strikes and exceptions",
    }
    assert groups == [(title, "\n".join(lines[key])) for key, title in titles.items()]
    assert "**4** missed war attacks are too many" in groups[1][1]
    assert last == ("\u200b", f"-# Last changed by <@7> {ts(NOW)}")
    assert not any(getattr(b, "disabled", False) for b in world.page.children)


async def test_whoever_is_left_out_stands_there_without_a_rule_too(world):
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "all", None, 7, NOW)
    await world.open()
    [field] = world.embeds[0].fields
    assert (field.name, field.value) == ("⚠️ Strikes and exceptions", "Left out of all rules: `#PQ0`")
    assert button(world.page, "Delete all rules").disabled  # there's nothing to count


async def test_whoever_asked_for_their_data_to_be_deleted_isnt_named(world):
    await world.rules(wars=4, by=0)
    await world.open()
    assert "Last changed" not in text(world.embeds)


async def test_who_stands_out_right_now(world):
    await world.rules(town_hall=16, strikes=2, cwl_wars=3)
    await world.member("Alice")
    await world.open()
    assert world.top[0] == "Right now nobody stands out."
    await world.member("Bob", th=15, joined=NOW - timedelta(days=5))
    await world.member("Cara")
    await world.flag("Cara", "strike", 2)
    await world.open()
    assert world.top[0] == (
        "Right now: **1** new member below the rules to join, **1** member reached a limit, "
        "**1** member not ready for CWL yet."
    )
    await world.member("Dan", th=14, joined=NOW - timedelta(days=2))
    await world.flag("Alice", "strike", 3)
    await world.flag("Alice", "ban")
    await world.member("Eve")
    await world.flag("Eve", "ban")
    await world.open()
    assert world.top[0] == (
        "Right now: **2** new members below the rules to join, **2** members reached a limit, "
        "**2** banned members in the clan, **2** members not ready for CWL yet."
    )


async def test_whoever_was_kicked_doesnt_stand_out_any_more(world):
    """The report still has them for a day, as many are back soon, and says that they aren't there now."""
    await world.rules(town_hall=16, strikes=2)
    await world.member("Alice", th=15, joined=NOW - timedelta(days=5))
    await world.member("Bob", th=15)
    await world.member("Cara")
    await world.flag("Cara", "strike", 2)
    await world.member("Dan")
    await world.flag("Dan", "ban")
    await world.member("Eve")
    await world.open()
    assert world.top[:2] == [
        "Right now: **1** new member below the rules to join, **1** member reached a limit, "
        "**1** banned member in the clan.",
        "**1** member who was here before doesn't meet the rules to join either. "
        "The report lists them apart.",
    ]
    for name in ("Alice", "Cara", "Dan"):
        await world.leaves(name, NOW - timedelta(hours=1))
    await world.open()
    assert world.top[:2] == [
        "Right now nobody stands out.",
        "**1** member who was here before doesn't meet the rules to join. The report lists them apart.",
    ]
    await world.leaves("Bob", NOW - timedelta(hours=1))
    await world.open()
    assert "here before" not in text(world.embeds)


async def test_clan_games_are_over_before_their_season_is(world):
    """From then on whoever has too few points stands out."""
    world.at(datetime(2027, 3, 1, 12, tzinfo=UTC))
    await world.rules(games=500)
    await world.member("Alice")
    await world.member("Bob")
    await world.db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2027-02', ?, ?, 900, 'x')",
        (TAGS["Alice"], RAVENS),
    )
    await world.open()
    assert world.top[0] == "Right now: **1** member with too few Clan Games points."


async def test_a_clan_whose_members_the_bot_hasnt_read(world):
    await world.rules(town_hall=16)
    await world.open()
    assert world.top[0] == "ClashHero hasn't read this clan's members yet."


async def test_numbers_from_before_the_bot_or_the_game_was_down(world):
    """Everybody looks as if they had been away then."""
    await world.rules(away=14)
    await world.member("Alice")
    world.at(NOW + timedelta(days=14))
    since = datetime(2027, 1, 26, 9, 30, tzinfo=UTC)
    for behind in ("clans", "players", "wars", "raids"):  # one of them is enough
        world.bot.collector = NS(fresh_for=lambda *loops, behind=behind: behind not in loops)
        await world.open()
        assert world.top[:2] == [
            "⚠️ ClashHero is still catching up with the game, so this may be out of date.",
            "Right now: **1** member reached a limit.",
        ]
    world.bot.collector = NS(fresh_for=lambda *loops: False, in_maintenance=True, maintenance_since=since)
    await world.open()
    assert world.top[0].startswith("🛠️ Clash of Clans API maintenance since 09:30 UTC")
    world.bot.collector = NS(fresh_for=lambda *loops: True)
    await world.open()
    assert world.top[0] == "Right now: **1** member reached a limit."


async def test_members_from_before_who_dont_meet_the_rules_to_join(world):
    await world.rules(town_hall=16)
    await world.member("Alice", th=17)
    await world.member("Bob", th=15)
    await world.open()
    assert world.top[:2] == [
        "Right now nobody stands out.",
        "**1** member who was here before doesn't meet the rules to join. The report lists them apart.",
    ]
    await world.member("Cara", th=14)
    await world.member("Dan", th=14, joined=NOW - timedelta(days=2))
    await world.member("Eve", th=14)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Eve"]], "all", SEASON_END, 7, NOW)
    await world.open()
    assert world.top[1] == (
        "**2** members who were here before don't meet the rules to join either. The report lists them apart."
    )


async def test_rules_to_join_that_older_members_have_to_keep_to(world):
    """Whoever is below one of those stands out; the line is about the other ones."""
    await world.rules(town_hall=16, keep=["town_hall"])
    await world.member("Bob", th=15)
    await world.open()
    assert world.top[0] == "Right now: **1** member below the rules for every member."
    assert not world.top[1].startswith("**")
    await world.rules(league="Legend League I")
    await world.open()
    # It may have been higher in the weeks the bot doesn't know.
    assert world.top[1] == (
        "The past leagues of **1** member aren't known yet. Open this page again in a few minutes."
    )
    await save_leagues(world.db, TAGS["Bob"], dict.fromkeys(last_four(NOW)[:3]), NOW)
    await world.open()
    assert world.top[1] == (
        "**1** member who was here before doesn't meet the rules to join. The report lists them apart."
    )


async def test_what_is_posted_in_the_leaders_channel(world):
    await repo.set_channel(world.db, SERVER, RAVENS, LEADERS, 7, NOW)
    await world.open()
    assert world.top[1:] == [
        "ClashHero posts in <#500>: new members below the rules to join, members who reach a limit and a "
        "report after each season."
    ]
    [picked] = channel_menu(world.page).default_values
    assert picked.id == LEADERS
    await repo.set_posts(world.db, SERVER, RAVENS, {"limits"}, 7, NOW)
    await world.open()
    assert world.top[1:] == ["ClashHero posts in <#500>: members who reach a limit."]
    looks = {b.label: b.style for b in world.page.children if getattr(b, "row", None) == 2}
    green, grey = discord.ButtonStyle.success, discord.ButtonStyle.secondary
    assert looks == {"New members: off": grey, "Reached limits: on": green, "Season report: off": grey}
    await repo.set_posts(world.db, SERVER, RAVENS, set(), 7, NOW)
    await world.open()
    assert world.top[1:] == ["Nothing is posted in <#500>: all three switches are off."]


async def test_the_page_says_that_the_first_post_waits(world):
    """Leaders fill in one form after the other, and nobody is named by half of the rules."""
    waits = "-# Nothing is posted until 10 minutes after the last change, so you can finish first."
    await repo.set_channel(world.db, SERVER, RAVENS, LEADERS, 7, NOW)
    await world.open()
    assert waits not in world.top  # there's nothing to post about yet
    await world.rules(wars=4)
    await world.open()
    assert world.top[2] == waits
    world.at(world.now + timedelta(minutes=9))
    await repo.set_posts(world.db, SERVER, RAVENS, {"limits"}, 7, world.now)
    world.at(world.now + timedelta(minutes=9))
    await world.open()
    assert waits in world.top
    world.at(world.now + timedelta(minutes=1))
    await world.open()
    assert waits not in world.top


async def test_a_channel_in_which_nothing_arrives(world):
    await world.rules(wars=4)
    await repo.set_channel(world.db, SERVER, RAVENS, SILENT, 7, NOW)
    await world.open()
    assert world.top[-1] == "⚠️ Nothing arrives in <#502>: I need Send Messages."
    assert "report comes" not in text(world.embeds)
    await repo.set_channel(world.db, SERVER, RAVENS, 999, 7, NOW)  # deleted since
    await world.open()
    assert world.top[-1].startswith("⚠️ Nothing arrives in <#999>: ")
    assert channel_menu(world.page).default_values == []


async def test_a_channel_that_everyone_can_read(world):
    await repo.set_channel(world.db, SERVER, RAVENS, OPEN, 7, NOW)
    await world.open()
    assert world.top[-1] == (
        "⚠️ Everyone can read <#501>, so strikes, bans and longer-standing members below the rules to join "
        "are left out there."
    )


async def test_a_thread_for_the_leaders(world):
    thread = quiet_thread(THREAD, "council")
    thread.private = True
    world.bot.channels[THREAD] = thread
    await world.open()
    await world.pick_channel(THREAD)
    assert world.result == "✅ The leaders' channel is now <#503>."
    assert (await world.setup()).channel_id == THREAD
    assert channel_menu(world.page).placeholder == "Thread: council"
    assert not any("Everyone" in line for line in world.top)
    # After some quiet days it's archived. The bot has to ask Discord for it then, but it still takes posts.
    thread.archived = True
    await world.open()
    assert not any("Nothing arrives" in line for line in world.top)
    assert channel_menu(world.page).placeholder == "Thread: council"


async def test_discord_doesnt_answer_about_the_channel(world, monkeypatch):
    async def nothing(channel_id):
        raise discord.DiscordServerError(NS(status=503, reason="Unavailable"), "try later")

    monkeypatch.setattr(world.bot, "fetch_channel", nothing)
    await repo.set_channel(world.db, SERVER, RAVENS, 999, 7, NOW)
    await world.open()
    [line] = world.top[1:]
    assert line.startswith("ClashHero posts in <#999>: new members")


NO_REPORT = "There's no season report yet: no rule is about a whole season, like wars or donations."


@pytest.mark.parametrize(
    ("now", "rules", "said"),
    [
        ((1, 12), {"donations": 100}, "This season's report comes about {1-25}."),
        ((1, 12), {"war_missed": 4}, "This season's report comes about {1-25}, after its last wars."),
        ((1, 12), {"games": 500}, "This season's report comes about {1-28}, after its Clan Games."),
        (
            (1, 12),
            {"wars": 4, "games": 500, "cwl_missed": 1},  # its CWL is over long before the season is
            "This season's report comes about {1-28}, after its last wars and Clan Games.",
        ),
        ((7, 20), {"cwl_missed": 1}, "This season's report comes about {8-12}, after its CWL."),
        (
            (7, 20),
            {"wars": 4, "cwl_missed": 1, "games": 500},  # and here the Clan Games are
            "This season's report comes about {8-12}, after its last wars and CWL.",
        ),
        ((1, 12), {"town_hall": 17, "keep": ["town_hall"]}, "This season's report comes about {1-25}."),
        ((1, 12), {"town_hall": 17, "keep": ["league"]}, NO_REPORT),
        ((1, 12), {"strikes": 2, "away": 14, "cwl_wars": 3}, NO_REPORT),
    ],
)
async def test_when_the_next_report_comes(world, now, rules, said):
    world.at(datetime(2027, *now, 12, tzinfo=UTC))
    await world.rules(**rules)
    await repo.set_channel(world.db, SERVER, RAVENS, LEADERS, 7, world.now)
    await world.open()
    [line] = [line for line in world.top if "season report" in line or "season's report" in line]
    if day := re.search(r"<t:(\d+):D>", line):
        date = datetime.fromtimestamp(int(day[1]), UTC)
        line = line.replace(day[0], f"{{{date.month}-{date.day}}}")
    assert line == said
    await world.press("Season report: on")
    assert not any("season" in line for line in world.top)


async def test_the_report_of_the_last_season_comes_first(world):
    await world.rules(wars=4, games=500)
    await repo.set_channel(world.db, SERVER, RAVENS, LEADERS, 7, NOW)
    world.at(SEASON_END + timedelta(hours=5))
    await world.open()
    games_end = datetime(2027, 1, 28, 8, tzinfo=UTC)
    after = f"about {ts(games_end, 'D')}, after its last wars and Clan Games."
    assert world.top[-1] == f"Last season's report comes {after}"
    world.at(games_end + timedelta(hours=5))
    await world.open()
    assert world.top[-1] == "Last season's report is still to come."
    world.at(SEASON_END + timedelta(days=14))  # nobody needs it any more
    await world.open()
    assert world.top[-1].startswith("This season's report comes about ")
    world.at(games_end + timedelta(hours=5))
    await world.db.execute("UPDATE clan_requirements SET reported_season = '2026-12-28'")
    await world.open()
    assert world.top[-1].startswith("This season's report comes about ")
    await world.press("Season report: on")
    assert not any("season's report" in line for line in world.top)


async def test_the_page_never_outgrows_a_message(world):
    """Everything there can be, with the longest names: the whole page in one part, and room for an answer."""
    names = [f"{'*_|~`' * 2}{n:05}" for n in range(120)]
    tags = [f"#PQ{''.join('0289PYLQGR'[int(d)] for d in f'{n:09}')}" for n in range(120)]
    for tag, name in zip(tags, names, strict=True):
        await world.db.execute(
            "INSERT INTO players (player_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name)
        )
    await world.rules(**{**ALL_RULES, "strikes": None})
    await repo.skip(world.db, SERVER, RAVENS, tags, "all", None, 7, NOW)
    await repo.set_channel(world.db, SERVER, RAVENS, OPEN, 7, NOW)
    await world.open()
    typed = "\n".join(f"Nobody {n} {'*' * 25}" for n in range(100))
    await world.fill_in("Strikes and exceptions", strikes="no", left_out=typed[:4000])
    assert len(world.embeds) == 2 and sum(map(len, world.embeds)) <= 6000
    assert all(len(f.value) <= 1024 for f in world.embeds[0].fields)
    # Their form still opens: a text field starts with 4,000 characters at most.
    await world.open()
    form = await world.form("Strikes and exceptions")
    before = held(form)["left_out"]
    assert len(before) <= 4000 and before.count("\n") == views.MOST_LEFT_OUT - 1
    await world.send(form, left_out="\n".join(before.split("\n")[1:]))
    assert world.result.startswith("✅ Saved **Strikes and exceptions**.\nNo longer left out: **")
    assert len(await world.left_out()) == 119  # whoever didn't fit is still on the list


# ------------------------------------------------------------------ the forms


async def test_every_form_fits_discord(world):
    """With the longest values, and the longest name a clan can have."""
    await world.db.execute("UPDATE clans SET name = ? WHERE clan_tag = ?", ("W" * 15, RAVENS))
    await world.rules(**ALL_RULES)
    await world.open()
    for group in GROUPS.values():
        form = (await world.form(group.name)).to_dict()
        assert form["title"] == f"{group.name} · {'W' * 15}" and len(form["title"]) <= 45
        assert len(form["components"]) <= 5
        for label in form["components"]:
            part = label["component"]
            assert len(label["label"]) <= 45 and len(label["description"]) <= 100
            assert "{" not in label["description"]
            assert len(part.get("placeholder", "")) <= 100
            options = part.get("options", ())
            assert len(options) <= 25 and all(len(o["label"]) <= 100 for o in options)
            if part["type"] == 4:
                assert len(part.get("value", "")) <= part["max_length"]


async def test_a_forms_title_has_room_for_any_name(world):
    await world.db.execute("UPDATE clans SET name = ? WHERE clan_tag = ?", ("鳥" * 15, RAVENS))
    await world.open()
    title = (await world.form("Strikes and exceptions")).title
    assert title.startswith("Strikes and exceptions · 鳥") and title.endswith("…") and len(title) <= 45


async def test_the_forms_of_a_clan_without_rules(world):
    await world.open()
    asked = {}
    for key, group in GROUPS.items():
        form = await world.form(group.name)
        assert form.title == f"{group.name} · Ravens" and form.timeout == 3600  # an hour to think
        assert list(form.parts) == [*group.rules, *(["left_out"] if key == "strikes" else [])]
        for field, label in zip(form.parts, form.to_dict()["components"], strict=True):
            asked[field] = label
            if field in RULES:
                assert label["label"] == RULES[field].ask
    assert asked["wars"]["description"] == (
        "Only ones they attacked in, without CWL. A season is 28 days, now Dec 28 – Jan 25."
    )
    texts = {f: a["component"] for f, a in asked.items() if a["component"]["type"] == 4}
    assert all(not part.get("value") and not part["required"] for part in texts.values())
    grey = {f: part["placeholder"] for f, part in texts.items()}
    assert (grey.pop("raid_attacks"), grey.pop("left_out"), set(grey.values())) == (
        "1",
        "Nobody",
        {"No rule"},
    )
    assert asked["left_out"]["label"] == "Accounts to leave out"
    assert asked["left_out"]["description"] == (
        "One per line: the tag, or a member's name as in the game. No rule is checked for them."
    )
    ticks, radio = asked["keep"]["component"], asked["war_rate_on"]["component"]
    assert [o["label"] for o in ticks["options"]] == ["Town Hall", "Ranked league", "Rushed hero levels"]
    assert not any(o.get("default") for o in ticks["options"])
    assert (ticks["required"], ticks["min_values"], ticks["max_values"]) == (False, 0, 3)  # none, or all
    assert [(o["label"], o.get("default", False)) for o in radio["options"]] == [
        ("On the same Town Hall", True),
        ("On the same or a higher Town Hall", False),
        ("All attacks", False),
    ]


async def test_the_menu_of_leagues(world):
    await world.open()
    [menu] = [
        label["component"]
        for label in (await world.form("To join")).to_dict()["components"]
        if label["component"]["type"] == 3
    ]
    names = [o["label"] for o in menu["options"]]
    assert names[:4] == ["No rule", "Legend League I", "Legend League II", "Legend League III"]
    assert names[-1] == "Skeleton League 1" and "Skeleton League 2" not in names
    assert [o["label"] for o in menu["options"] if o.get("default")] == ["No rule"]
    lowest = {o["label"]: o.get("description") for o in menu["options"]}
    assert lowest["Golem League 19"] == "The lowest of its three" and not lowest["Electro League 31"]


def test_any_league_that_was_saved_stays_in_the_menu():
    """The ones on offer change with the leagues of the game."""
    for league in ranked.LEAGUE_TIERS[1:]:
        options = views.league_options(league)
        assert [o.value for o in options if o.default] == [league] and len(options) <= 25
        numbers = [ranked.tier_number(o.value) for o in options[1:]]
        assert numbers == sorted(numbers, reverse=True)


def typed_as(rule, value):
    return value if rule in ("league", "keep", "war_rate_on") else str(value)


@pytest.mark.parametrize("rule", RULES)
async def test_each_rule_is_set_shown_and_ended_again(world, rule):
    group = next(g for g in GROUPS.values() if rule in g.rules)
    await world.open()
    others = {"keep": ["heroes"], "war_rate_on": "all", "raid_attacks": 2}
    first, second = ALL_RULES[rule], others.get(rule, 1)
    second = "Legend League I" if rule == "league" else second
    await world.fill_in(group.name, **{rule: typed_as(rule, first)})
    assert (await world.setup()).rules == {rule: first}
    assert world.result.startswith(f"✅ Saved **{group.name}**: {NAMES[rule]} **")
    assert held(await world.form(group.name))[rule] in (typed_as(rule, first), [first])
    await world.fill_in(group.name, **{rule: typed_as(rule, second)})
    assert (await world.setup()).rules == {rule: second}
    empty = {"league": "none", "keep": [], "war_rate_on": "same"}.get(rule, "")
    await world.fill_in(group.name, **{rule: empty})
    assert (await world.setup()).rules == {}
    assert (await world.setup()).updated_by == MANAGER


def changes(*changed):
    """(rule, before, after) for each, as the page says it."""
    return and_list([change_text(*one) for one in changed])


async def test_what_a_form_saved_stands_below_the_page(world):
    await world.rules(war_missed=4)
    await world.open()
    it = await world.fill_in("War", war_missed="5")
    assert it.response.calls == [("defer", None, {})]
    assert (world.embeds[0].title, world.embeds[1].color) == ("Requirements", SUCCESS)
    assert world.result == "✅ Saved **War**: missed war attacks **4** → **5**."
    assert "**5** missed war attacks are too many" in text(world.embeds[:1])
    await world.fill_in("War", war_missed="", wars=" 4+ ", war_rate="50%", war_rate_on="all")
    saved = [("wars", None, 4), ("war_missed", 5, None), ("war_rate", None, 50), ("war_rate_on", None, "all")]
    assert world.result == f"✅ Saved **War**: {changes(*saved)}."
    await world.fill_in("To join", town_hall="17", league="Legend League III", keep=["league", "town_hall"])
    kept = ["town_hall", "league"]
    saved = [("town_hall", None, 17), ("league", None, "Legend League III"), ("keep", None, kept)]
    assert world.result == f"✅ Saved **To join**: {changes(*saved)}."
    assert f"-# {keep_text((await world.setup()).rules)}" in text(world.embeds[:1])


async def test_a_form_thats_sent_as_it_was_changes_nothing(world):
    await world.rules(**ALL_RULES)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "all", None, 7, NOW)
    await world.member("Alice")
    before = await world.setup()
    world.at(NOW + timedelta(hours=1))
    await world.open()
    for group in GROUPS.values():
        await world.fill_in(group.name)
        assert world.result == f"✅ There was nothing to save in **{group.name}**."
    assert await world.setup() == before  # also who changed it last, and when
    assert await world.left_out() == {TAGS["Alice"]}


async def test_a_mistake_saves_nothing_and_keeps_what_was_typed(world):
    await world.rules(war_missed=4, wars=3)
    await world.open()
    await world.fill_in("War", war_missed="many", war_loot="0 ", wars="5", war_rate_on="all", war_rate="0")
    assert world.embeds[1].color == FAILURE
    assert world.result == (
        "❌ **War** wasn't saved.\n"
        "Missed war attacks: type a number from 1 to 100.\n"
        "Three-star rate: type a number from 1 to 100. Leave it empty for no rule.\n"
        "Loot hits: type a number from 1 to 100. Type 1 if not even one is allowed.\n"
        "Press **War** again: what you typed is still there."
    )
    assert (await world.setup()).rules == {"war_missed": 4, "wars": 3}
    await world.press("Season report: on")  # something else in between
    form = await world.form("War")
    assert held(form) == {
        "wars": "5",
        "war_missed": "many",
        "war_rate": "0",
        "war_rate_on": "all",
        "war_loot": "0 ",
    }
    await world.send(form, war_missed="5", war_loot="1", war_rate="")
    assert (await world.setup()).rules == {"wars": 5, "war_missed": 5, "war_loot": 1, "war_rate_on": "all"}
    assert held(await world.form("War"))["war_missed"] == "5"  # and not what was typed before


async def test_every_number_says_what_it_can_be(world):
    await world.open()
    said = []
    for group in GROUPS.values():
        numbers = [r for r in group.rules if r not in ("league", "keep", "war_rate_on")]
        await world.fill_in(group.name, **dict.fromkeys(numbers, "9999999"))
        said += world.result.split("\n")[1:-1]
    assert said == [
        "Town Hall: type a number from 1 to 20.",
        "Rushed hero levels: type a number from 0 to 500.",
        "Wars: type a number from 1 to 28.",
        "Missed war attacks: type a number from 1 to 100.",
        "Three-star rate: type a number from 1 to 100.",
        "Loot hits: type a number from 1 to 100.",
        "Missed CWL attacks: type a number from 1 to 7.",
        "Repeated bases in CWL: type a number from 1 to 7.",
        "Wars before a first CWL: type a number from 1 to 28.",
        "Clan Games points: type a number from 1 to 50,000.",
        "Raid Weekends: type a number from 1 to 4.",
        "Attacks that make a Raid Weekend count: type a number from 1 to 6.",
        "Unfinished districts: type a number from 1 to 100.",
        "Multiplayer attacks won: type a number from 1 to 10,000.",
        "Donations: type a number from 1 to 1,000,000.",
        "Activity points: type a number from 1 to 10,000.",
        "Days without activity: type a number from 1 to 90.",
        "Strikes: type a number from 1 to 100.",
    ]
    assert (await world.setup()).rules == {}


async def test_a_field_that_doesnt_come_back_keeps_its_value(world):
    await world.rules(town_hall=17, league="Legend League II", heroes=5, keep=["town_hall"])
    await world.open()
    await world.send(await world.form("To join"), lost=["league", "keep", "heroes"], town_hall="18")
    assert world.result == "✅ Saved **To join**: Town Hall **17** → **18**."
    # But one that comes back empty was emptied.
    await world.fill_in("To join", league=[], keep=[], heroes="")
    assert (await world.setup()).rules == {"town_hall": 18}


async def test_two_leaders_with_the_same_form(world):
    """Each saves only what they changed, and hears what the other one did."""
    await world.rules(wars=4, war_missed=4, war_loot=3)
    await world.open()
    form = await world.form("War")
    await world.rules(wars=3, war_loot=None, war_rate=40)
    await world.send(form, war_missed="5", war_rate="50")
    assert (await world.setup()).rules == {"wars": 3, "war_missed": 5, "war_rate": 50}
    theirs = changes(("wars", 4, 3), ("war_loot", 3, None))
    assert world.result == (
        "✅ Saved **War**: missed war attacks **4** → **5** and three-star rate **40%** → **50%**.\n"
        f"⚠️ **War** was changed since you opened it: {theirs}. That stays."
    )


async def test_somebody_else_saved_the_same_already(world):
    await world.rules(wars=4)
    await world.open()
    form = await world.form("War")
    await world.rules(wars=3)
    await world.send(form, wars="3")
    assert world.result == (
        "✅ There was nothing to save in **War**.\n"
        "⚠️ **War** was changed since you opened it: wars **4** → **3**. That stays."
    )
    assert (await world.setup()).updated_by == OTHER_LEADER


async def test_a_mistake_doesnt_undo_what_somebody_changed_meanwhile(world):
    """The form opens again as it was sent, which may have been a while ago."""
    await world.rules(wars=4, war_missed=4)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "all", None, 7, NOW)
    await world.open()
    await world.fill_in("War", war_missed="x")
    await world.fill_in("Strikes and exceptions", strikes="x", left_out="#PQ0 Alice\n#PQ2")
    await world.rules(wars=3)
    await repo.leave_out(world.db, SERVER, RAVENS, [TAGS["Cara"]], [TAGS["Alice"]], 8, NOW)
    await world.fill_in("War", war_missed="5")
    assert (await world.setup()).rules == {"wars": 3, "war_missed": 5}
    assert "**War** was changed since you opened it: wars **4** → **3**. That stays." in world.result
    await world.fill_in("Strikes and exceptions", strikes="2")
    assert await world.left_out() == {TAGS["Bob"], TAGS["Cara"]}


async def test_a_detail_without_its_rule_is_pointed_out(world):
    await world.open()
    await world.fill_in("Raids and Clan Games", raid_attacks="5")
    assert world.result.split("\n")[1:] == [
        "⚠️ **Attacks that make a Raid Weekend count** has no effect without a rule on Raid Weekends."
    ]
    await world.fill_in("Raids and Clan Games", raids="2")
    assert "no effect" not in world.result
    await world.fill_in("War", war_rate_on="all")
    assert world.result.split("\n")[1:] == [
        "⚠️ **Attacks that count for the rate** has no effect without a three-star rate."
    ]
    await world.fill_in("To join", town_hall="16", keep=list(JOINING))
    assert world.result.split("\n")[1:] == [
        "⚠️ Ticked for every member, but there's no such rule: ranked league and rushed hero levels."
    ]
    await world.fill_in("CWL", cwl_missed="1")  # not in the forms that have nothing to do with it
    assert "\n" not in world.result


async def test_one_attack_makes_a_raid_weekend_count_anyway(world):
    await world.open()
    await world.fill_in("Raids and Clan Games", raid_attacks="1")
    assert world.result == "✅ There was nothing to save in **Raids and Clan Games**."
    await world.fill_in("Raids and Clan Games", raids="2", raid_attacks="5")
    await world.fill_in("Raids and Clan Games", raid_attacks="1")
    assert world.result.startswith(
        f"✅ Saved **Raids and Clan Games**: {changes(('raid_attacks', 5, None))}."
    )
    await world.fill_in("Raids and Clan Games", raid_attacks="0")
    assert "Attacks that make a Raid Weekend count: type a number from 1 to 6.\n" in world.result
    assert (await world.setup()).rules == {"raids": 2}


async def test_a_clan_with_nothing_but_details_has_no_rules(world):
    for clan in (RAVENS, CROWS):
        await world.rules(clan, raid_attacks=5, war_rate_on="all", keep=["town_hall"])
    await world.open()
    assert world.top[0].startswith("This clan has no rules yet.") and "Raid" not in text(world.embeds)
    for label in ("Open report", "Copy from another clan", "Delete all rules"):
        assert button(world.page, label).disabled


# ------------------------------------------------------------------ what a limit would have meant

LAST = datetime(2026, 12, 14, 12, tzinfo=UTC)  # in the season before


async def last_seasons_wars(world):
    """Alice missed 6 attacks, Bob 4 and Cara 2. Dan was in no war."""
    for name in ("Alice", "Bob", "Cara", "Dan"):
        await world.member(name)
    for n, missed in enumerate((["Alice", "Bob", "Cara"], ["Alice", "Bob"], ["Alice"])):
        await world.war(LAST + timedelta(days=3 * n), *missed)


async def test_what_a_limit_would_have_meant_last_season(world):
    await last_seasons_wars(world)
    await world.open()
    await world.fill_in("War", war_missed="4")
    assert world.result == (
        f"✅ Saved **War**: {changes(('war_missed', None, 4))}.\n"
        "Last season **2** of 4 members would have been listed for missed war attacks."
    )
    await world.fill_in("War", war_missed="2", war_loot="1", wars="4")
    assert world.result.split("\n")[1:] == [
        "Last season **3** of 4 members would have been listed for missed war attacks."
    ]
    await world.fill_in("War", war_missed="7")
    assert "\n" not in world.result  # nobody
    await world.fill_in("War", war_missed="")
    assert "\n" not in world.result


async def test_it_names_every_limit_and_minimum_that_was_changed(world):
    await last_seasons_wars(world)
    for name, donated in (("Alice", 500), ("Bob", 20)):
        await world.db.execute(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) VALUES (?, ?, ?, ?)",
            ("2026-11-30", TAGS[name], RAVENS, donated),
        )
    await world.rules(war_missed=2)  # stays as it is, so nothing is said of it
    await world.open()
    await world.fill_in("Activity", donations="100", away="5")  # how long somebody is away is about today
    assert world.result.split("\n")[1:] == [
        "Last season **3** of 4 members would have been listed for too few donations."
    ]
    await world.fill_in("Activity", donations="50", points="1")
    assert world.result.split("\n")[1:] == [
        "Last season **3** of 4 members would have been listed for too few donations and **4** for too few "
        "activity points."
    ]


async def test_it_says_nothing_of_a_season_the_bot_hardly_saw(world):
    await last_seasons_wars(world)
    half = datetime(2026, 12, 14, 5, tzinfo=UTC)  # 14 days before that season's end
    for added, said in ((half, True), (half + timedelta(minutes=1), False)):
        await world.db.execute(
            "UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?", (f"{added:%Y-%m-%d %H:%M:%S}", RAVENS)
        )
        await world.rules(war_missed=None)
        await world.open()
        await world.fill_in("War", war_missed="2")
        assert ("Last season" in world.result) is said


async def test_a_detail_counts_like_a_change_of_its_rule(world):
    for name in ("Alice", "Bob"):
        await world.member(name)
    for week in range(4):
        start = datetime(2026, 12, 4, 7, tzinfo=UTC) + timedelta(days=7 * week)
        await world.db.execute(
            "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES (?, ?, ?, 'ended')",
            (RAVENS, start.isoformat(), (start + timedelta(days=3)).isoformat()),
        )
        for name, attacks in (("Alice", 6), ("Bob", 4)):
            await world.db.execute(
                "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, "
                "loot) VALUES (?, ?, ?, ?, ?, 6, 0)",
                (RAVENS, start.isoformat(), TAGS[name], name, attacks),
            )
    await world.open()
    await world.fill_in("Raids and Clan Games", raids="3")
    assert "\n" not in world.result
    await world.fill_in("Raids and Clan Games", raid_attacks="5")
    assert world.result.split("\n")[1:] == [
        "Last season **1** of 2 members would have been listed for too few Raid Weekends."
    ]


# ------------------------------------------------------------------ accounts to leave out


async def test_accounts_to_leave_out_by_tag_and_by_name(world):
    await world.listed("Alice", "Bob", "Cara")
    for name in ("Alice", "Bob", "Cara"):
        await world.member(name)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Dan"]], "all", SEASON_END, 7, NOW)
    await world.open()
    await world.fill_in("Strikes and exceptions", left_out="alice\n#pq2 whatever\n", strikes="3")
    assert world.result == (
        f"✅ Saved **Strikes and exceptions**: {changes(('strikes', None, 3))}.\n"
        "Left out of all rules from now on: **Alice**, **Bob**."
    )
    assert "Left out of all rules: **Alice**, **Bob**" in text(world.embeds[:1])
    form = await world.form("Strikes and exceptions")
    assert held(form) == {"strikes": "3", "left_out": "#PQ0 Alice\n#PQ2 Bob"}
    await world.send(form, left_out="#PQ2 Bob\nCara")
    assert world.result == (
        "✅ Saved **Strikes and exceptions**.\n"
        "Left out of all rules from now on: **Cara**.\n"
        "No longer left out: **Alice**."
    )
    skips = await repo.skips(world.db, SERVER, RAVENS, NOW)
    assert {tag: skip.until for tag, skip in skips.items()} == {
        TAGS["Bob"]: None,
        TAGS["Cara"]: None,
        TAGS["Dan"]: SEASON_END,  # only for this season: not in the form, and not touched by it
    }
    await world.fill_in("Strikes and exceptions", left_out="")
    assert world.result.endswith("\nNo longer left out: **Bob**, **Cara**.")
    assert await world.left_out() == {TAGS["Dan"]}


async def test_whoever_changed_who_is_left_out_changed_it_last(world):
    """Or the page would name another leader for it."""
    await world.rules(strikes=3)
    for day, typed in enumerate(("#PQ0", ""), 1):
        world.at(NOW + timedelta(days=day))
        await world.open()
        await world.fill_in("Strikes and exceptions", left_out=typed)
        assert world.embeds[0].fields[-1].value == f"-# Last changed by <@{MANAGER}> {ts(world.now)}"
    assert (await world.setup()).rules == {"strikes": 3}


async def test_a_name_that_nobody_has_and_a_tag_that_cant_be_one(world):
    await world.listed("Alice")
    await world.open()
    await world.fill_in("Strikes and exceptions", left_out="Alice\n*Zed*\n#ABC", strikes="2")
    head, *problems, again = world.result.split("\n")
    assert head == "❌ **Strikes and exceptions** wasn't saved."
    assert again == "Press **Strikes and exceptions** again: what you typed is still there."
    assert problems[0].startswith('Accounts to leave out: Nobody in the clan is called "\\*Zed\\*".')
    assert problems[1].startswith("Accounts to leave out: A tag has only the characters 0289PYLQGRJCUV")
    assert (await world.setup()).rules == {} and await world.left_out() == set()
    form = await world.form("Strikes and exceptions")
    assert held(form) == {"strikes": "2", "left_out": "Alice\n*Zed*\n#ABC"}
    await world.send(form, left_out="Alice")
    assert await world.left_out() == {TAGS["Alice"]} and (await world.setup()).rules == {"strikes": 2}


async def test_a_tag_the_bot_has_never_seen_may_be_a_typo(world):
    await world.open()
    await world.fill_in("Strikes and exceptions", left_out="#PQ0")
    assert world.result.split("\n")[1:] == [
        "Left out of all rules from now on: `#PQ0`.",
        "⚠️ ClashHero hasn't seen `#PQ0` before. Check that it's right.",
    ]
    await world.fill_in("Strikes and exceptions", left_out="#PQ0\n#PQ2\n#PQ8")
    assert world.result.endswith("hasn't seen `#PQ2`, `#PQ8` before. Check that they're right.")


async def test_two_leaders_who_leave_somebody_out(world):
    for name in ("Alice", "Bob", "Cara"):
        await world.member(name)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "all", None, 7, NOW)
    await world.open()
    form = await world.form("Strikes and exceptions")
    await repo.leave_out(world.db, SERVER, RAVENS, [TAGS["Bob"]], [], OTHER_LEADER, NOW)
    await world.send(form, left_out="#PQ8")
    assert await world.left_out() == {TAGS["Bob"], TAGS["Cara"]}
    assert world.result == (  # Cara isn't on the clan's list, but the bot knows whose tag it is
        "✅ Saved **Strikes and exceptions**.\n"
        "Left out of all rules from now on: **Cara**.\n"
        "No longer left out: **Alice**."
    )


async def test_a_form_that_still_lists_whom_another_leader_took_off(world):
    """Whoever sends it would think that no rule is for them."""
    group = "Strikes and exceptions"
    for name in ("Alice", "Bob"):
        await world.member(name)
    await world.rules(strikes=3)
    await repo.leave_out(world.db, SERVER, RAVENS, [TAGS["Alice"]], [], OTHER_LEADER, NOW)
    await world.open()
    form = await world.form(group)
    await repo.leave_out(world.db, SERVER, RAVENS, [], [TAGS["Alice"]], OTHER_LEADER, NOW)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "join", None, OTHER_LEADER, NOW)
    since = f"⚠️ **{group}** was changed since you opened it: "
    await world.send(form)
    assert world.result == (
        f"✅ There was nothing to save in **{group}**.\n{since}**Alice** no longer left out. That stays."
    )
    await world.rules(strikes=4)
    await world.send(form, left_out="#PQ0 Alice\n#PQ2")
    assert world.result == (
        f"✅ Saved **{group}**.\nLeft out of all rules from now on: **Bob**.\n"
        f"{since}{changes(('strikes', 3, 4))} and **Alice** no longer left out. That stays."
    )
    assert await world.left_out() == {TAGS["Bob"], TAGS["Alice"]}
    assert (await repo.skips(world.db, SERVER, RAVENS, NOW))[TAGS["Alice"]].what == "join"
    # For the rest of the season she still is.
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "all", SEASON_END, OTHER_LEADER, NOW)
    await world.send(form)
    assert "Alice" not in world.result


# ------------------------------------------------------------------ what's posted, and where


async def test_the_switches(world):
    await world.open()
    it = await world.press("Reached limits: on")
    assert it.response.calls == [("defer", None, {})]
    assert world.result == "✅ **Reached limits** is now off."
    assert (await world.setup()).posts == {"joins", "report"}
    await world.press("Reached limits: off")
    assert world.result == "✅ **Reached limits** is now on."
    await world.press("New members: on")
    await world.press("Season report: on")
    assert (await world.setup()).posts == {"limits"}


async def test_a_double_tap_switches_once(world):
    await world.open()
    page, switch = world.page, button(world.page, "Season report: on")
    first, second = await asyncio.gather(world.click(switch, page=page), world.click(switch, page=page))
    assert (await world.setup()).posts == {"joins", "limits"}
    assert len(first.original_edits) == 1 and second.original_edits == []
    assert second.response.calls == [("defer", None, {})]  # answered, or Discord says that it failed
    await world.click(switch, page=page)  # a page that another one has replaced
    assert (await world.setup()).posts == {"joins", "limits"}


async def test_two_leaders_with_the_switches(world):
    """One after the other, or at the same moment: what the first one did stays."""
    await world.open()
    await repo.set_posts(world.db, SERVER, RAVENS, {"joins", "limits"}, OTHER_LEADER, NOW)
    await world.press("New members: on")
    assert (await world.setup()).posts == {"limits"}
    pages = []
    for _ in range(2):
        await world.open()
        pages.append(world.page)
    ours, theirs = pages
    await asyncio.gather(
        world.press("New members: off", page=ours),
        world.press("Season report: off", page=theirs),
    )
    assert (await world.setup()).posts == set(repo.POSTS)


async def test_the_leaders_channel_is_picked_and_emptied(world):
    await world.open()
    it = await world.pick_channel(LEADERS)
    assert it.response.calls == [("defer", None, {})]
    assert world.result == "✅ The leaders' channel is now <#500>."
    assert (await world.setup()).channel_id == LEADERS
    await world.pick_channel()
    assert world.result == "✅ There's no leaders' channel any more, so nothing is posted by itself."
    assert (await world.setup()).channel_id is None and channel_menu(world.page).default_values == []


async def test_a_thread_or_a_channel_thats_gone_can_be_forgotten(world):
    """The menu can't show either as picked, so there's nothing in it to empty."""
    forget = "Forget the channel"
    world.bot.channels[THREAD] = quiet_thread(THREAD, "council", archived=False)
    await world.open()
    assert forget not in buttons(world.page)
    for channel in (THREAD, 999):
        await repo.set_channel(world.db, SERVER, RAVENS, channel, 7, NOW)
        await world.open()
        await world.press(forget)
        assert world.result == "✅ There's no leaders' channel any more, so nothing is posted by itself."
        assert (await world.setup()).channel_id is None and forget not in buttons(world.page)
    await world.pick_channel(LEADERS)
    assert forget not in buttons(world.page)


async def test_a_channel_the_bot_cant_post_in_is_refused(world):
    """The menu goes back to the one that's saved."""
    await world.open()
    await world.pick_channel(LEADERS)
    await world.pick_channel(SILENT)
    assert world.result.startswith("❌ I can't post in <#502>: I'm missing **Send Messages** there.")
    await world.pick_channel(999)
    assert world.result == "❌ I can't see that channel."
    assert (await world.setup()).channel_id == LEADERS
    [picked] = channel_menu(world.page).default_values
    assert picked.id == LEADERS


# ------------------------------------------------------------------ copy and delete


async def test_copying_into_a_clan_without_rules(world):
    await world.rules(CROWS, wars=4, war_missed=4, war_rate_on="all")
    await repo.set_channel(world.db, SERVER, CROWS, LEADERS, 7, NOW)
    await world.open()
    it = await world.press("Copy from another clan")
    assert it.response.calls == [("defer", None, {})]
    assert (world.result, world.embeds[1].color) == ("Whose rules should **Ravens** get?", GOLD)
    [menu, cancel] = world.page.children
    assert [(o.label, o.value, o.description) for o in menu.options] == [("Crows", CROWS, "2 rules · #28P")]
    assert (menu.placeholder, cancel.label) == ("Pick a clan", "Cancel")
    await world.click(menu, values=[CROWS])
    assert world.result == "✅ Copied the **2** rules of **Crows**, and its leaders' channel <#500>."
    setup = await world.setup()
    assert setup.rules == (await world.setup(CROWS)).rules and setup.channel_id == LEADERS
    assert setup.updated_by == MANAGER and "War" in buttons(world.page)


async def test_copying_asks_before_it_replaces_rules(world):
    await world.rules(wins=30)
    await world.rules(CROWS, wars=4, war_missed=4, games=500)
    await repo.set_channel(world.db, SERVER, RAVENS, OPEN, 7, NOW)
    await repo.set_channel(world.db, SERVER, CROWS, LEADERS, 7, NOW)
    await world.open()
    await world.press("Copy from another clan")
    await world.click(world.page.children[0], values=[CROWS])
    assert world.result == "Replace the **1** rule of **Ravens** with the **3** of **Crows**?"
    assert buttons(world.page) == ["Copy", "Cancel"] and world.embeds[0].title == "Requirements"
    await world.press("Cancel")
    assert len(world.embeds) == 1 and "War" in buttons(world.page)
    assert (await world.setup()).rules == {"wins": 30}
    await world.press("Copy from another clan")
    await world.click(world.page.children[0], values=[CROWS])
    await world.press("Copy")
    assert world.result == "✅ Copied the **3** rules of **Crows**."
    setup = await world.setup()
    assert setup.rules == {"wars": 4, "war_missed": 4, "games": 500} and setup.channel_id == OPEN


async def test_rules_that_change_while_the_question_is_open(world):
    await world.rules(wins=30)
    await world.rules(CROWS, wars=4)
    await world.open()
    await world.press("Copy from another clan")
    await world.click(world.page.children[0], values=[CROWS])
    await world.rules(points=100, donations=100)
    await world.press("Copy")
    again = "Somebody has changed the rules just now. "
    assert world.result == f"{again}Replace the **3** rules of **Ravens** with the **1** of **Crows**?"
    assert (await world.setup()).rules == {"wins": 30, "points": 100, "donations": 100}
    await world.press("Copy")
    assert (await world.setup()).rules == {"wars": 4}
    await world.press("Delete all rules")
    await world.rules(wars=3)
    await world.press("Delete")
    question = "Delete the only rule of **Ravens**, and who is excused from it? This can't be undone."
    assert world.result == again + question
    await world.press("Delete")
    assert (await world.setup()).rules == {}


@pytest.mark.parametrize("gone", [repo.delete, lambda db, *clan: db.remove_guild_clan(*clan)])
async def test_a_clan_whose_rules_are_gone_when_theyre_to_be_copied(world, gone):
    await world.rules(CROWS, wars=4)
    await world.open()
    await world.press("Copy from another clan")
    menu = world.page.children[0]
    await gone(world.db, SERVER, CROWS)
    await world.click(menu, values=[CROWS])
    assert world.result == "❌ That clan was unlinked, or has no rules any more."
    assert button(world.page, "Copy from another clan").disabled


async def test_no_clan_is_left_to_copy_from(world):
    await world.rules(CROWS, wars=4)
    await world.open()
    page = world.page
    await repo.delete(world.db, SERVER, CROWS)
    await world.press("Copy from another clan", page=page)
    assert world.result == "❌ No other clan here has rules any more."


async def test_the_menu_of_many_clans_turns_its_pages(world):
    tags = [f"#2{a}{b}" for a in "LQY" for b in "0289PYLQGR"][:30]
    for n, tag in enumerate(tags):
        await world.link(tag, f"Owls {n:02}", f"2026-11-03 12:00:{n:02}")
        await world.rules(tag, wars=4)
    await world.open()
    await world.press("Copy from another clan")

    def shown():
        *clans, more = world.page.children[0].options
        assert len(clans) <= 24 and (more.label, more.value) == ("More clans", "more")
        return clans[0].label, clans[-1].label, more.description

    assert shown() == ("Owls 00", "Owls 23", "Shown now: 1 to 24 of 30")
    await world.click(world.page.children[0], values=["more"])
    assert shown() == ("Owls 24", "Owls 29", "Shown now: 25 to 30 of 30")
    await world.click(world.page.children[0], values=["more"])
    assert shown()[0] == "Owls 00"
    await world.click(world.page.children[0], values=["more"])
    await world.click(world.page.children[0], values=[tags[29]])
    assert world.result == "✅ Copied the **1** rule of **Owls 29**."


async def test_25_clans_fit_on_one_page(world):
    tags = [f"#2{a}{b}" for a in "LQY" for b in "0289PYLQGR"][:26]
    for n, tag in enumerate(tags):
        await world.link(tag, f"Owls {n:02}", f"2026-11-03 12:00:{n:02}")
        await world.rules(tag, wars=4)
    await world.open()
    await world.press("Copy from another clan")
    await world.db.remove_guild_clan(SERVER, tags[0])  # 25 are left when the page is turned
    await world.click(world.page.children[0], values=["more"])
    assert [o.label for o in world.page.children[0].options] == [f"Owls {n:02}" for n in range(1, 26)]


async def test_deleting_asks_first(world):
    await world.rules(wars=4, war_missed=4, raid_attacks=5)
    await repo.set_channel(world.db, SERVER, RAVENS, LEADERS, 7, NOW)
    await repo.skip(world.db, SERVER, RAVENS, [TAGS["Alice"]], "all", None, 7, NOW)
    await world.open()
    await world.press("Delete all rules")
    assert world.result == (
        "Delete all **2** rules of **Ravens**, and who is excused from them? This can't be undone. "
        "ClashHero also forgets that <#500> is the leaders' channel."
    )
    assert [(b.label, b.style.name) for b in world.page.children] == [
        ("Delete", "danger"),
        ("Cancel", "secondary"),
    ]
    await world.press("Cancel")
    assert len((await world.setup()).rules) == 3
    await world.press("Delete all rules")
    await world.press("Delete")
    assert world.result == "✅ Deleted all rules of **Ravens**."
    assert await world.setup() == repo.Setup(SERVER, RAVENS) and await world.left_out() == set()
    assert world.top[0].startswith("This clan has no rules yet.")


async def test_rules_that_somebody_else_has_deleted_already(world):
    await world.rules(wars=4)
    await world.open()
    await world.press("Delete all rules")
    await repo.delete(world.db, SERVER, RAVENS)
    await world.press("Delete")
    assert world.result == "❌ **Ravens** has no rules any more."


async def test_what_was_typed_is_gone_with_the_rules(world):
    for work in ("copy", "delete"):
        await world.rules(wars=4)
        await world.rules(CROWS, war_missed=4)
        await world.open()
        await world.fill_in("War", wars="many")
        if work == "delete":
            await world.press("Delete all rules")
            await world.press("Delete")
        else:
            await world.press("Copy from another clan")
            await world.click(world.page.children[0], values=[CROWS])
            await world.press("Copy")
        saved = (await world.setup()).rules.get("wars")
        assert saved is None and held(await world.form("War"))["wars"] == ""


# ------------------------------------------------------------------ the report


async def test_open_report(world, monkeypatch):
    opened = []

    async def open_report(interaction, clan_tag, *, last=False):
        opened.append((interaction, clan_tag, last))
        await interaction.response.defer(ephemeral=True, thinking=True)

    monkeypatch.setattr(views.report_page, "open_report", open_report)
    await world.rules(wars=4)
    await world.open()
    page = world.page
    it = await world.press("Open report")
    assert opened == [(it, RAVENS, False)] and it.original_edits == []  # it answers by itself
    assert not page.is_finished()  # and the page stays as it is
    refused = await world.press("Open report", user=PLAYER)
    assert len(opened) == 1 and said(refused) == NOT_ALLOWED


# ------------------------------------------------------------------ what can go wrong around it

NOT_ALLOWED = "❌ You need Manage Server or the Bot Manager role to do that."
GONE = "❌ **Ravens** isn't linked to this server any more. Link it again with `/setup clan`."


def said(it):
    """The private answer to a press that didn't change the page."""
    assert it.original_edits == []
    [(kind, _, kw)] = [call for call in it.response.calls if call[0] == "send"]
    assert kind == "send" and kw["ephemeral"]
    return kw["embed"].description


async def everything(world, **kw):
    """One press after the other on everything there is to press, each on a page of its own."""
    await world.rules(CROWS, wars=4)
    await world.rules(wars=4)
    await world.open()
    page = world.page
    for item in list(page.children):
        data = {"values": [], "resolved": {}} if isinstance(item, discord.ui.ChannelSelect) else {}
        yield getattr(item, "label", "menu"), await world.click(item, page=page, **data, **kw)
    form = await world.form("War")
    yield "form", await world.send(form, wars="5", **kw)
    for label, inside in (("Copy from another clan", "values"), ("Delete all rules", "Delete")):
        await world.open()
        await world.press(label)
        item = world.page.children[0]
        yield inside, await world.click(item, values=[CROWS], **kw)
        await world.open()
        await world.press(label)
        yield "Cancel", await world.press("Cancel", **kw)


async def test_nothing_works_without_the_role(world):
    """It can be taken from somebody while they have the page open."""
    async for what, it in everything(world, user=PLAYER):
        assert said(it) == NOT_ALLOWED, what
        assert it.response.last("modal") is None
    setup = await world.setup()
    assert setup.rules == {"wars": 4} and setup.posts == set(repo.POSTS)


async def test_the_clan_was_taken_off_the_server(world, monkeypatch):
    async def open_report(interaction, clan_tag, *, last=False):
        await interaction.response.defer(ephemeral=True, thinking=True)

    monkeypatch.setattr(views.report_page, "open_report", open_report)
    await world.rules(wars=4)
    await world.rules(CROWS, wars=4)
    await world.open()
    page, form = world.page, await world.form("War")
    await world.press("Delete all rules")
    question = world.page
    await world.db.remove_guild_clan(SERVER, RAVENS)
    before = await world.setup()
    for item in [*page.children, *question.children]:
        if getattr(item, "label", "") == "Open report":
            continue
        data = {"values": [], "resolved": {}} if isinstance(item, discord.ui.ChannelSelect) else {}
        it = await world.click(item, page=item.view, **data)
        assert it.response.calls == [("defer", None, {})]
        assert [e.description for e in world.embeds] == [GONE] and world.page is None
    await world.send(form, wars="5")
    assert [e.description for e in world.embeds] == [GONE] and await world.setup() == before
    # Also between the command and its answer.
    it = act(world.bot, guild=Guild())
    await views.open_page(it, RAVENS)
    assert world.see(it) and [e.description for e in world.embeds] == [GONE]


async def test_a_form_thats_sent_after_the_page_timed_out(world):
    await world.open()
    form, page = await world.form("War"), world.page
    page.stop()
    await page.on_timeout()
    assert all(item.disabled for item in page.children)
    it = await world.send(form, wars="4")
    assert (await world.setup()).rules == {"wars": 4}
    assert world.page is not page and not world.page.is_finished()  # which can be pressed again
    assert world.page.origin is it


async def test_presses_wait_while_a_form_is_saved(world):
    await world.open()
    form, page = await world.form("War"), world.page
    switch = button(page, "New members: on")
    sent, pressed = await asyncio.gather(world.send(form, wars="4"), world.click(switch, page=page))
    assert len(sent.original_edits) == 1 and pressed.original_edits == []
    assert (await world.setup()).posts == set(repo.POSTS)


async def test_after_a_restart_it_says_how_to_open_the_page_again(world, restarted):  # noqa: F811
    await world.rules(wars=4)
    await world.rules(CROWS, wars=4)
    again = (
        "❌ ClashHero has restarted since this was opened, so its buttons don't work any more. "
        "Open the page again with `/requirements setup`."
    )
    await world.open()
    pages = [(world.page, 13)]
    await world.press("Copy from another clan")
    pages.append((world.page, 2))
    await world.click(world.page.children[0], values=[CROWS])
    pages.append((world.page, 2))
    for page, controls in pages:
        told = await answers(restarted, page)
        assert len(told) == controls and all(answer == [(again, None, [])] for answer in told.values())


async def test_an_old_page_gives_way_to_the_new_one(world):
    """Only one of them may grey out its buttons when nothing is pressed any more."""
    await world.open()
    first = world.page
    await world.press("New members: on")
    assert first.is_finished() and not world.page.is_finished()


async def test_a_name_with_signs_of_markdown(world):
    await world.db.execute("UPDATE clans SET name = '*Ravens*' WHERE clan_tag = ?", (RAVENS,))
    await world.db.execute("UPDATE clans SET name = '_Crows_' WHERE clan_tag = ?", (CROWS,))
    await world.rules(wars=4)
    await world.rules(CROWS, wars=4)
    await world.open()
    assert world.embeds[0].author.name == "*Ravens*"
    assert (await world.form("War")).title == "War · *Ravens*"
    await world.press("Copy from another clan")
    assert world.result == "Whose rules should **\\*Ravens\\*** get?"
    assert world.page.children[0].options[0].label == "_Crows_"
    await world.click(world.page.children[0], values=[CROWS])
    assert world.result.endswith("of **\\*Ravens\\*** with the **1** of **\\_Crows\\_**?")


async def test_a_name_that_shows_nothing(world):
    """The tag stands for it: Discord takes no author without a name."""
    await world.db.execute("UPDATE clans SET name = '\u200b' WHERE clan_tag = ?", (RAVENS,))
    await world.rules(wars=4)
    await world.open()
    assert world.embeds[0].author.name == "#2PP"
    assert (await world.form("War")).title == "War · #2PP"
    await world.press("Delete all rules")
    assert world.result.startswith("Delete the only rule of **\\#2PP**, ")


def test_the_kinds_of_rules_the_page_tells_apart():
    """What a rule is about decides whether a report is due and whether the last season says anything."""
    assert seasonal(RULES) == [
        rule
        for rule in RULES
        if RULES[rule].kind in (Kind.MINIMUM, Kind.LIMIT, Kind.RATE) and rule not in ("away", "strikes")
    ]
    assert set(views.NEEDS) | {"keep"} == {rule for rule in RULES if RULES[rule].kind is Kind.DETAIL}
