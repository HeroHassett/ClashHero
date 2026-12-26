import asyncio
import re
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_api_outage import gateway_error, maintenance
from test_help import bot  # noqa: F401
from test_odd_names import TAG, odd_names
from test_roster_flows import FakeGuild
from test_which_clan import ALPHA, BETA, LEADERS, MEMBER, SERVER, server, text  # noqa: F401

from clashhero.cogs import reminders as reminders_cog
from clashhero.cogs.reminders import (
    Event,
    Reminders,
    Section,
    build_messages,
    nobody_text,
    reminder_block,
)
from clashhero.repos import reminders as R
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import ICONS

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)
PERSON, BOT = 7, 99


def member(uid):
    """Someone in the server: Discord only knows what a real member may do in a channel."""
    m = discord.Member.__new__(discord.Member)
    m._user = NS(id=uid)
    return m


class Channel:
    """A text channel where the given people can read but not write; nobody may embed links."""

    def __init__(self, cid, *closed_to):
        self.id, self.mention, self.closed_to = cid, f"<#{cid}>", closed_to

    def permissions_for(self, who):
        return discord.Permissions(view_channel=True, send_messages=who.id not in self.closed_to)


class Role:
    def __init__(self, rid, mentionable=True):
        self.id, self.mention, self.mentionable = rid, f"<@&{rid}>", mentionable


class Interaction:
    def __init__(self, db, *roles):
        self.client = NS(db=db, get_guild=lambda gid: None, get_channel=Channel)
        self.guild_id, self.guild = 1, NS(me=member(BOT), get_role={r.id: r for r in roles}.get)
        self.user = member(PERSON)
        self.channel, self.channel_id = Channel(50), 50
        self.permissions = self.app_permissions = discord.Permissions.all()
        self.answers, self.deferred = [], None
        self.response = NS(
            send_message=self._answer, defer=self._defer, is_done=lambda: bool(self.answers or self.deferred)
        )
        self.followup = NS(send=self._answer)

    async def _defer(self, *, ephemeral=False):
        self.deferred = "private" if ephemeral else "public"

    async def _answer(self, **kw):
        self.answers.append((kw.get("embed") or kw["embeds"][0]).description)


class Posts:
    """A channel that keeps what is posted in it."""

    def __init__(self):
        self.posts = []

    async def send(self, content, **kwargs):
        self.posts.append(content)


WAR = NS(name="Clan War", value="war")
GAMES = NS(name="Clan Games", value="games")
CLOSED = [
    (PERSON, "You can't send messages in <#60>, so I won't post there for you."),
    (BOT, "I can't post in <#60>: I'm missing **Send Messages** there."),
]


async def create(db, it, **options):
    await db.add_guild_clan(1, "#C")
    cog = Reminders(it.client)
    await cog.create.callback(cog, it, WAR, "2h", "Attack!", **options)


def test_parse_duration():
    assert R.parse_duration("2h30m") == timedelta(hours=2, minutes=30)
    assert R.parse_duration("1d") == timedelta(days=1)
    assert R.parse_duration("1h 15m") == timedelta(hours=1, minutes=15)
    assert R.parse_duration("12") == R.parse_duration("12 hours") == R.parse_duration("12 Hrs")
    assert R.parse_duration("1 day 30 min") == timedelta(days=1, minutes=30)
    for bad in ("", "abc", "2x", "h2", "2h junk", "1 month", "9" * 30 + "h"):
        with pytest.raises(ValueError):
            R.parse_duration(bad)
    assert R.format_duration(9000) == "2h30m"


def test_is_due():
    end = NOW + timedelta(hours=1)
    assert R.is_due(NOW, end, 3600, False)
    assert not R.is_due(NOW, end, 1800, False)  # too early
    assert not R.is_due(NOW, end, 3600, True)  # already sent
    assert not R.is_due(end, end, 3600, False)  # already over


# ------------------------------------------------------------------ what a reminder says

END = datetime(2026, 11, 8, tzinfo=UTC)
ENDS = "<t:1794096000:R>"
HINT = "-# Not linked yet? `/link create` gets you pinged."


def left(tag, name, attacks, **more):
    """Somebody with this many attacks left."""
    return R.Pending(tag, name, "", done=0, total=attacks, **more)


def points(tag, name, so_far):
    return R.Pending(tag, name, "", done=so_far, total=4000)


def clan(name, pending, opponent=None, goal=4000, note=""):
    """A clan's part of a reminder: its event and who is left in it."""
    return Section(name, Event(f"war:{name}", END, None, opponent, goal), pending, note)


def posts(sections, links, type_="war", **options):
    return build_messages(type_, "Attack!", sections, links, **options)


def test_a_war_reminder_says_who_has_what_left_and_until_when():
    """Grouped by the attacks left. Whoever has accounts in both groups stands in both."""
    pending = [left("#A", "Alice", 2), left("#B", "Bob", 2), left("#A2", "Alina", 1), left("#A3", "Ally", 2)]
    pending += [left("#C", "Cara", 1), left("#D", "Dan", 1)]
    [post] = posts([clan("Clan", pending, "Rivals")], {"#A": 1, "#A2": 1, "#A3": 1, "#B": 2})
    assert post.splitlines() == [
        "Attack!",
        "",
        f"{ICONS['war']} **Clan** vs **Rivals**",
        f"{ICONS['time']} Ends {ENDS}",
        "**2 attacks left (3)**",
        "<@1> Alice, Ally",
        "<@2> Bob",
        "**1 attack left (3)**",
        "<@1> Alina",
        "Not linked: Cara, Dan",
        "",
        HINT,
    ]


def test_a_war_against_a_clan_without_a_name_yet():
    [post] = posts([clan("Clan", [left("#A", "Alice", 1)])], {"#A": 1}, "cwl")
    assert post.splitlines()[2:] == [
        f"{ICONS['cwl']} **Clan**",
        f"{ICONS['time']} Ends {ENDS}",
        "**1 attack left (1)**",
        "<@1> Alice",
    ]


def test_a_raid_weekend_ends_for_every_clan_at_once():
    raid = [clan("One", [left("#A", "Alice", 5)])]
    raid += [clan("Two", [left("#B", "Bob", 1), left("#C", "Cara", 5), left("#D", "Dan", 3)])]
    [post] = posts(raid, {"#A": 1}, "raid")
    assert post.splitlines() == [
        "Attack!",
        f"{ICONS['time']} Ends {ENDS}",
        "",
        f"{ICONS['capital']} **One**",
        "**5 attacks left (1)**",
        "<@1> Alice",
        "",
        f"{ICONS['capital']} **Two**",
        "**5 attacks left (1)**",
        "Not linked: Cara",
        "**3 attacks left (1)**",
        "Not linked: Dan",
        "**1 attack left (1)**",
        "Not linked: Bob",
        "",
        HINT,
    ]


def test_a_clan_games_reminder_counts_points():
    """The nearest to the goal first, and who hasn't begun on their own."""
    pending = [points("#A", "Alice", 1200), points("#B", "Bob", 0), points("#C", "Cara", 3900)]
    [post] = posts([clan("Clan", pending)], {"#A": 1, "#B": 1, "#C": 1}, "games")
    assert post.splitlines() == [
        "Attack!",
        f"{ICONS['time']} Ends {ENDS}",
        "",
        f"{ICONS['games']} **Clan**",
        "**Under 4,000 points (2)**",
        "<@1> Cara 3,900, Alice 1,200",
        "**No points yet (1)**",
        "<@1> Bob",
    ]


def test_a_heading_names_the_limit_the_leader_chose():
    [post] = posts([clan("Clan", [points("#A", "Alice", 5250)], goal=6000)], {"#A": 1}, "games")
    assert "**Under 6,000 points (1)**\n<@1> Alice 5,250" in post


@pytest.mark.parametrize(
    ("with_the_role", "heading", "listed"),
    [
        ({1, 2}, "**2 attacks left (3)**", ["Alice", "Bob", "Cara"]),
        ({2}, "**2 attacks left (2)**", ["Bob", "Cara"]),
        (set(), "**2 attacks left (1)**", ["Cara"]),
    ],
)
def test_a_reminder_counts_who_it_lists(with_the_role, heading, listed):
    """A role decides who is pinged. Cara isn't linked, so nobody knows whether she has it."""
    names = ["Alice", "Bob", "Cara"]
    war = clan("Clan", [left(f"#{n}", n, 2) for n in names])
    links = {"#Alice": 1, "#Bob": 2}
    [post] = posts([war], links, allowed_user=with_the_role.__contains__)
    assert heading in post and [n for n in names if n in post] == listed


def test_nobody_left_to_list_is_no_post():
    """Everybody is done, or their role keeps them out of it. A clan like that isn't in it either."""
    alice, nobody = clan("Two", [left("#A", "Alice", 2)]), clan("One", [])
    out = {"allowed_user": lambda uid: False}
    assert posts([alice], {"#A": 1}, **out) == posts([nobody], {}) == []
    [post] = posts([nobody, alice], {"#A": 1})
    assert "One" not in post and "Two" in post


def test_a_reminder_that_lists_nobody_is_only_its_message():
    """And it stays quiet as well when everybody is done."""
    alice, nobody = clan("One", [left("#A", "Alice", 2)]), clan("Two", [])
    assert posts([nobody, alice], {}, include_list=False) == ["Attack!"]
    assert posts([nobody], {}, include_list=False) == []


def test_fifty_players_fit_in_one_message():
    pending = [left(f"#P{n}", f"Player {n:02}", 2 if n < 44 else 1) for n in range(50)]
    links = {p.player_tag: 10**17 + n for n, p in enumerate(pending)}
    for linked in (links, {}):
        [post] = posts([clan("A long clan name", pending, "A long clan name")], linked)
        assert len(post) <= 2000 and post.count("Player ") == 50 and "**1 attack left (6)**" in post


def test_a_long_list_hears_once_how_to_be_pinged():
    pending = [left(f"#P{n}", f"A player's name {n:02}", 2) for n in range(200)]
    pieces = posts([clan("Clan", pending, "Rivals")], {})
    assert max(map(len, pieces)) <= 2000 and "".join(pieces).count("A player's name") == 200
    assert "".join(pieces).count(HINT) == 1 and pieces[-1].endswith(HINT)


def test_a_line_too_long_for_one_message_goes_on_in_the_next():
    """Which says again whose names these are. The number was said above all of them."""
    pending = [left(f"#P{n}", f"A player's name {n:02}", 2) for n in range(200)]
    [first, *others] = posts([clan("Clan", pending, "Rivals")], {})
    heading = f"{ICONS['war']} **Clan** vs **Rivals**\n{ICONS['time']} Ends {ENDS}\n**2 attacks left"
    assert f"{heading} (200)**\nNot linked: A player's name 00, " in first
    assert len(others) == 2 and all(p.startswith(f"{heading}**\nNot linked: A player's ") for p in others)


def told(post):
    """What a message says on its own: each name with the clan and the attacks left that stand above it."""
    out, clan, attacks = [], None, None
    for line in post.splitlines():
        if heading := re.fullmatch(r"\S+ \*\*(\w+)\*\*", line):
            clan, attacks = heading[1], None
        elif heading := re.fullmatch(r"\*\*(\d) attacks left(?: \(\d+\))?\*\*", line):
            attacks = int(heading[1])
        out += [(clan, attacks, name) for name in re.findall(r"Player \d\d", line)]
    return out


def test_every_message_says_whose_names_these_are():
    """Wherever a post for several clans has to be split."""
    people = [left(f"#P{n}", f"Player {n:02}", 5 if n % 3 else 2) for n in range(40)]
    clans, links = [clan(name, people) for name in ("One", "Two", "Six")], {f"#P{n}": n for n in range(20)}
    everybody = {(c.clan, p.left, p.name) for c in clans for p in people}
    ends = set()
    for longer in range(0, 700, 7):
        pieces = build_messages("raid", "x" * longer, clans, links)
        assert max(map(len, pieces)) <= 2000 and not [p for p in pieces if p.endswith("**")]
        listed = [x for p in pieces for x in told(p)]
        assert len(listed) == len(everybody) and set(listed) == everybody
        assert "".join(pieces).count("attacks left (") == 3 * 2  # how many, once for each group
        ends |= {told(p)[-1] for p in pieces[:-1]}
    assert len(ends) > 20


def test_an_invisible_name_shows_its_tag():
    pending = [left("#A", "\u3164", 2), left("#B", "ملوك", 2)]
    [post] = posts([clan("Clan", pending)], {"#A": 1})
    assert "<@1> #A\nNot linked: ملوك\u200e" in post


def test_whoever_isnt_on_the_server_is_named_and_not_pinged():
    """Their account is linked, but a mention would reach nobody."""
    pending = [left("#A", "Alice", 2), left("#B", "Bob", 2), left("#C", "Cara", 2)]
    [post] = posts([clan("Clan", pending)], {"#A": 1, "#B": 2}, absent={2})
    assert post.splitlines()[4:-2] == [
        "**2 attacks left (3)**",
        "<@1> Alice",
        "Not linked: Cara",
        "Not on this server: Bob",
    ]


def test_a_note_stands_below_the_names_of_its_clan():
    clans = [clan("One", [points("#A", "Alice", 0)], note="-# Counted since then."), clan("Two", [])]
    clans.append(clan("Six", [points("#B", "Bob", 0)]))
    [post] = posts(clans, {"#A": 1, "#B": 2}, "games")
    assert "<@1> Alice\n-# Counted since then.\n\n" in post and post.count("Counted") == 1


def test_a_note_stays_with_the_names_of_its_clan():
    """Also where the message ends."""
    note = "-# Counted since then."
    clans = [clan(name, [points(f"#{name}", f"Player {name}", 0)], note=note) for name in ("One", "Two")]
    for longer in range(1600, 1900):
        pieces = build_messages("games", "x" * longer, clans, {})
        assert max(map(len, pieces)) <= 2000
        assert sum(p.count(f"Player {name}\n{note}") for p in pieces for name in ("One", "Two")) == 2


async def test_reminder_crud_and_sent(db):
    rid = await R.create_reminder(db, 1, "war", ["#C"], 3600, "go", 5, False, 9)
    assert [r["id"] for r in await R.list_reminders(db, 1)] == [rid]
    assert await R.update_reminder(db, 1, rid, message="hurry")
    assert (await R.get_reminder(db, 1, rid))["message"] == "hurry"
    assert not await R.was_sent(db, rid, "war:1")
    await R.mark_sent(db, rid, "war:1")
    await R.mark_sent(db, rid, "war:1")
    assert await R.was_sent(db, rid, "war:1")
    await R.set_config(db, 1, "war", 77, "optout")
    assert (await R.get_config(db, 1, "war"))["mode"] == "optout"
    assert await R.delete_reminder(db, 1, rid)
    assert not await R.delete_reminder(db, 1, rid)


async def test_pending_queries(db):
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, attacks_per_member, end_time) "
        "VALUES ('#C', 'random', 'inWar', '2026-11-06', 2, '2026-11-08T00:00:00+00:00')"
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, 16, ?, ?)",
        [(war_id, "#A", "Alice", 1, 0), (war_id, "#B", "Bob", 2, 0), (war_id, "#X", "X", 1, 1)],
    )
    for order in (1, 2):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
            "destruction, is_fresh, is_opponent, seen_at) VALUES (?, ?, '#A', '#X', 3, 100, 1, 0, 'x')",
            (war_id, order),
        )
    war = await R.active_war(db, "#C", cwl=False)
    assert war is not None and await R.active_war(db, "#C", cwl=True) is None
    assert [(p.player_tag, p.detail) for p in await R.war_pending(db, war)] == [("#B", "0/2")]

    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES "
        "('#A', 'Alice', '#C', 'x'), ('#B', 'Bob', '#C', 'x')"
    )
    await db.execute(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', 's', '#A', 'Alice', 6, 6, 100)"
    )
    assert [p.player_tag for p in await R.raid_pending(db, "#C", "s")] == ["#B"]
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', '#A', '#C', 4000, 'x')"
    )
    assert [p.player_tag for p in await R.games_pending(db, "#C", "2026-11")] == ["#B"]


async def test_whoever_raided_for_another_clan_isnt_asked_to_raid_again(db):
    """The game lets a player raid for one clan per weekend: what's left is left in that clan."""
    await members(db, "#New", "Alice", "Bob", "Cara")
    await db.executemany(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES (?, 's', 'e', 'ongoing')",
        [("#New",), ("#Old",)],
    )
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES (?, ?, ?, ?, ?, 6, 100)",
        [
            ("#Old", "s", "#Alice", "Alice", 6),
            ("#Old", "s", "#Bob", "Bob", 3),
            ("#Old", "last week", "#Cara", "Cara", 6),
        ],
    )

    async def asked(clan):
        return [(p.name, p.left, p.outside) for p in await R.raid_pending(db, clan, "s")]

    assert await asked("#New") == [("Cara", 5, False)]
    assert await asked("#Old") == [("Bob", 3, True)]


@pytest.mark.parametrize(("town_hall", "asked"), [(5, []), (6, ["#A"]), (None, ["#A"])])
async def test_whoever_is_too_low_for_raids_and_clan_games_isnt_asked(db, town_hall, asked):
    """Both begin at Town Hall 6."""
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, town_hall, updated_at) "
        "VALUES ('#A', 'Alice', '#C', ?, 'x')",
        (town_hall,),
    )
    assert [p.player_tag for p in await R.raid_pending(db, "#C", "s")] == asked
    assert [p.player_tag for p in await R.games_pending(db, "#C", "2026-11")] == asked


async def test_whoever_takes_part_is_never_too_low(db):
    """What the game says about them counts more than a rule that may have changed."""
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, town_hall, updated_at) "
        "VALUES ('#A', 'Alice', '#C', 5, 'x')"
    )
    await db.execute(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', 's', '#A', 'Alice', 2, 5, 100)"
    )
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', '#A', '#C', 300, 'x')"
    )
    assert [p.left for p in await R.raid_pending(db, "#C", "s")] == [3]
    assert [p.done for p in await R.games_pending(db, "#C", "2026-11")] == [300]


def test_parse_roles():
    assert R.parse_roles("elder, co-leader") == ["admin", "coLeader"]
    assert R.parse_roles("Leader Co Leader member") == ["member", "coLeader", "leader"]
    assert R.parse_roles("coLeader,admin") == ["admin", "coLeader"]
    assert R.parse_roles("any") is None and R.parse_roles("  ") is None
    with pytest.raises(ValueError):
        R.parse_roles("elder, boss")


def _p(tag, th, role, done, total):
    return R.Pending(tag, tag, f"{done}/{total}", th, role, done, total)


def test_filters_apply():
    people = [
        _p("#A", 16, "leader", 0, 5),
        _p("#B", 12, "member", 3, 5),
        _p("#C", None, None, 1200, 4000),
        _p("#D", 14, "admin", 4, 6),
    ]
    # no filters: everyone (existing behaviour)
    assert R.Filters().apply(people, "war") == people
    assert R.Filters().describe() == ""

    def tags(f, type_="war"):
        return [p.player_tag for p in f.apply(people, type_)]

    assert tags(R.Filters(min_th=13)) == ["#A", "#D"]  # unknown TH never passes a TH filter
    assert tags(R.Filters(max_th=14)) == ["#B", "#D"]
    assert tags(R.Filters(min_th=12, max_th=14)) == ["#B", "#D"]
    assert tags(R.Filters(clan_roles=frozenset({"admin", "member"}))) == ["#B", "#D"]
    # games_below only applies to Clan Games, raid_min_left only to raids
    assert tags(R.Filters(games_below=1000), "games") == ["#A", "#B", "#D"]
    assert tags(R.Filters(games_below=1000), "war") == ["#A", "#B", "#C", "#D"]
    assert tags(R.Filters(raid_min_left=3), "raid") == ["#A", "#C"]
    assert tags(R.Filters(raid_min_left=3), "games") == ["#A", "#B", "#C", "#D"]
    desc = R.Filters(
        min_th=12, max_th=15, clan_roles=frozenset({"coLeader", "admin"}), war_type="cwl", games_below=1000
    ).describe()
    assert desc == "TH12-15 · Elder, Co-Leader · CWL wars · below 1,000 pts"
    assert R.Filters(min_th=13).describe() == "TH13+"
    assert R.Filters(raid_min_left=2).describe() == "2+ raid attacks left"


async def test_filter_storage(db):
    f = R.Filters(min_th=12, clan_roles=frozenset({"coLeader", "admin"}), war_type="random")
    rid = await R.create_reminder(db, 1, "war", ["#C"], 3600, "go", 5, False, 9, f)
    rem = await R.get_reminder(db, 1, rid)
    assert rem["clan_roles"] == "admin coLeader"
    assert R.Filters.from_row(rem) == f
    # None leaves a column alone, CLEAR resets it
    assert await R.update_reminder(db, 1, rid, min_th=R.CLEAR, max_th=15, war_type=None)
    assert R.Filters.from_row(await R.get_reminder(db, 1, rid)) == R.Filters(
        max_th=15, clan_roles=frozenset({"admin", "coLeader"}), war_type="random"
    )
    assert not await R.update_reminder(db, 1, rid, min_th=None)
    # reminders created without filters have none
    plain = await R.create_reminder(db, 1, "raid", ["#C"], 3600, "go", 5, False, 9)
    assert R.Filters.from_row(await R.get_reminder(db, 1, plain)) == R.Filters()


def test_check_filters():
    from clashhero.cogs.reminders import Reminders
    from clashhero.utils.resolve import ResolveError

    Reminders._check_filters("war", R.Filters(war_type="friendly", min_th=10, max_th=10))
    Reminders._check_filters("games", R.Filters(games_below=500))
    for type_, f in [
        ("cwl", R.Filters(war_type="random")),
        ("war", R.Filters(games_below=500)),
        ("games", R.Filters(raid_min_left=2)),
        ("raid", R.Filters(min_th=15, max_th=12)),
    ]:
        with pytest.raises(ResolveError):
            Reminders._check_filters(type_, f)


async def test_roles_autocomplete():
    from clashhero.cogs.reminders import Reminders

    async def values(current):
        return [c.value for c in await Reminders._roles_autocomplete(None, None, current)]

    assert await values("") == ["any", "member", "elder", "co-leader", "leader"]
    assert await values("el") == ["elder"]
    assert await values("member, ") == ["member, elder", "member, co-leader", "member, leader"]
    assert await values("member, elder, l") == ["member, elder, leader"]


async def test_war_type_and_pending_details(db):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, clan_role, updated_at) VALUES "
        "('#A', 'Alice', 16, '#C', 'coLeader', 'x'), ('#B', 'Bob', 13, '#OTHER', 'leader', 'x'), "
        "('#M', 'Mia', 11, '#C', 'member', 'x')"
    )
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, attacks_per_member, end_time) "
        "VALUES ('#C', 'friendly', 'inWar', '2026-11-06', 2, '2026-11-08T00:00:00+00:00')"
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, ?, ?, 0)",
        [(war_id, "#A", "Alice", 15, 1), (war_id, "#B", "Bob", None, 2)],
    )
    assert (await R.active_war(db, "#C", cwl=False))["id"] == war_id
    assert await R.active_war(db, "#C", cwl=False, war_type="random") is None
    assert await R.active_war(db, "#C", cwl=False, war_type="cwl") is None
    war = await R.active_war(db, "#C", cwl=False, war_type="friendly")
    pending = await R.war_pending(db, war)
    # TH from the war lineup (else the player row); role only when they're in the war's clan
    assert [(p.player_tag, p.town_hall, p.role, p.left) for p in pending] == [
        ("#A", 15, "coLeader", 2),
        ("#B", 13, None, 2),
    ]
    assert [p.player_tag for p in R.Filters(clan_roles=frozenset({"coLeader"})).apply(pending, "war")] == [
        "#A"
    ]

    await db.execute(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', 's', '#A', 'Alice', 4, 6, 100)"
    )
    raid = await R.raid_pending(db, "#C", "s")
    assert [(p.player_tag, p.town_hall, p.role, p.left) for p in raid] == [
        ("#A", 16, "coLeader", 2),
        ("#M", 11, "member", 5),
    ]
    assert [p.player_tag for p in R.Filters(raid_min_left=3).apply(raid, "raid")] == ["#M"]
    games = await R.games_pending(db, "#C", "2026-11")
    assert [(p.player_tag, p.town_hall, p.role, p.done) for p in games] == [
        ("#A", 16, "coLeader", 0),
        ("#M", 11, "member", 0),
    ]


async def test_war_reminders_say_who_is_outside_the_clan(db):
    """They stay in the list, and keep their ping: most come back and attack."""
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, attacks_per_member, end_time) "
        "VALUES ('#C', 'random', 'inWar', '2026-11-06', 2, '2026-11-08T00:00:00+00:00')"
    )
    lineup = [("#A", "Alice"), ("#B", "Bob"), ("#K", "Cara"), ("#N", "New")]
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, 16, ?, 0)",
        [(war_id, tag, name, i) for i, (tag, name) in enumerate(lineup, 1)],
    )
    await db.executemany(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
        [("#A", "Alice", "#OTHER"), ("#B", "Bob", None), ("#K", "Cara", "#C")],  # New isn't known yet
    )
    pending = await R.war_pending(db, await R.active_war(db, "#C", cwl=False))
    [post] = posts([clan("Clan", pending)], {"#A": 1, "#K": 1})
    assert "**2 attacks left (4)**\n<@1> Alice (outside the clan), Cara\n" in post
    assert "Not linked: Bob (outside the clan), New\n" in post


def test_reminder_block():
    row = {
        "id": 3,
        "type": "war",
        "duration_seconds": 7200,
        "channel_id": 55,
        "clans": "#A #B",
        "message": "Attack!",
        "exclude_participant_list": 0,
    }
    assert reminder_block(row).splitlines() == [
        "`#3` ⚔️ **Clan War**",
        "⏱️ **2h** before the end",
        "<#55> · `#A`, `#B`",
        "> Attack!",
    ]
    named = reminder_block(row, {"#A": "Alpha_1"})
    assert named.splitlines()[2] == "<#55> · **Alpha\\_1**, `#B`"
    filtered = reminder_block({**row, "type": "raid", "clans": "", "min_th": 14})
    assert filtered.splitlines()[0] == "`#3` 🏰 **Capital Raid Weekend**"
    assert filtered.splitlines()[2] == "<#55>"
    assert filtered.splitlines()[-1] == "> Only: TH14+"


async def test_a_clan_taken_off_the_server_is_marked_in_the_list(db):
    """By name, not only as a tag nobody knows: the reminder is kept for if the clan comes back."""
    await db.add_guild_clan(1, "#C")
    await db.add_guild_clan(1, "#D")
    await db.execute(
        "INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Alpha', 'x'), ('#D', 'Beta', 'x')"
    )
    await R.create_reminder(db, 1, "war", ["#C", "#D"], 3600, "go", 50, False, 9)
    await db.remove_guild_clan(1, "#C")
    it = Interaction(db)
    cog = Reminders(it.client)
    await cog.list_.callback(cog, it)
    assert it.answers[0].splitlines()[2] == "<#50> · **Alpha** (removed), **Beta**"


@odd_names
async def test_a_clan_with_an_odd_name(db, name, shown):
    """One that shows nothing would leave a gap: its tag stands there."""
    await named(db, C=name)
    await R.create_reminder(db, 1, "war", ["#C"], 3600, "go", 50, False, 9)
    listed = (await ask(Interaction(db), "list_")).splitlines()[2]
    assert listed == ("<#50> · `#C`" if shown == TAG else f"<#50> · **{shown}**")
    [offer] = await offered(db, "id", command="delete")
    assert offer == f"#1 Clan War · 1h before the end · {'#C' if shown == TAG else shown}"


async def test_war_pending_without_an_attack_count_uses_the_game_rule(db):
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, end_time) "
        "VALUES ('#C', 'random', 'inWar', '2026-11-06', '2026-11-08T00:00:00+00:00')"
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, '#B', 'Bob', 16, 1, 0)",
        (war_id,),
    )
    war = await R.active_war(db, "#C", cwl=False)
    assert [(p.player_tag, p.detail) for p in await R.war_pending(db, war)] == [("#B", "0/2")]


# ------------------------------------------------------------------ a clan taken off the server


async def one_left(db):
    """A war that ends within the hour, and Alice still has both attacks."""
    end = datetime.now(UTC) + timedelta(minutes=59)
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, end_time) "
        "VALUES ('#C', 'random', 'inWar', '2026-11-06', ?)",
        (end.isoformat(),),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, '#A', 'Alice', 0)",
        (war_id,),
    )
    await db.link_player("#A", PERSON)
    await db.add_guild_clan(1, "#C")
    await R.create_reminder(db, 1, "war", ["#C"], 3600, "Attack!", 50, False, 9)


async def test_reminders_stop_with_the_clan_and_come_back_with_it(db):
    await one_left(db)
    await db.add_guild_clan(2, "#C")  # another server's clan stays another server's
    channel = Posts()
    cog = Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: None))

    await db.remove_guild_clan(1, "#C")
    await cog.reminder_loop()
    assert channel.posts == []

    await db.add_guild_clan(1, "#C")
    await cog.reminder_loop()
    [post] = channel.posts
    assert f"<@{PERSON}>" in post


# ------------------------------------------------------------------ one post for all its clans


@pytest.fixture
def channel():
    return Posts()


@pytest.fixture
def minute(db, channel):
    """What the bot does every minute."""
    cog = Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: None))
    return cog.reminder_loop


def within(**more):
    return datetime.now(UTC) + timedelta(**more)


async def raiding(db, end, **clans):
    """A raid weekend for each clan, in which these members haven't attacked yet."""
    for name, people in clans.items():
        await db.add_guild_clan(1, f"#{name}")
        await db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (f"#{name}", name)
        )
        await db.execute(
            "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES (?, 's', ?, 'ongoing')",
            (f"#{name}", end.isoformat()),
        )
        await members(db, f"#{name}", *people)


async def remind(db, type_, *clans, names=True, filters=None):
    """A reminder an hour before the end."""
    return await R.create_reminder(db, 1, type_, list(clans), 3600, "Go!", 50, not names, 9, filters)


async def test_clans_whose_raids_end_together_share_a_post(db, channel, minute):
    await raiding(db, within(minutes=50), One=["Alice"], Two=["Bob"], Six=["Cara"])
    await remind(db, "raid", "#One", "#Two", "#Six")
    await minute()
    await minute()  # nothing new
    [post] = channel.posts
    assert re.findall(r"\*\*(One|Two|Six)\*\*|(Alice|Bob|Cara)", post) == [
        ("One", ""),
        ("", "Alice"),
        ("Two", ""),
        ("", "Bob"),
        ("Six", ""),
        ("", "Cara"),
    ]


async def test_a_reminder_without_names_comes_once_for_all_its_clans(db, channel, minute):
    await raiding(db, within(minutes=50), One=["Alice"], Two=["Bob"], Six=["Cara"])
    await remind(db, "raid", "#One", "#Two", "#Six", names=False)
    await minute()
    await minute()
    assert channel.posts == ["Go!"]


async def fight(db, tag, end, *names, kind="random", state="inWar"):
    """A war in which these players have both attacks left."""
    await db.add_guild_clan(1, tag)
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start, start_time, end_time) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (tag, kind, state, end.isoformat(), (end - timedelta(days=1)).isoformat(), end.isoformat()),
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, is_opponent) VALUES (?, ?, ?, 5, 0)",
        [(war_id, f"#{name}", name) for name in names],
    )


async def test_wars_that_end_at_other_times_have_posts_of_their_own(db, channel, minute, monkeypatch):
    await fight(db, "#One", within(minutes=50), "Alice")
    await fight(db, "#Two", within(minutes=110), "Bob")
    await remind(db, "war", "#One", "#Two")
    await minute()
    assert ["Alice" in p for p in channel.posts] == [True]
    monkeypatch.setattr(reminders_cog, "_now", lambda: within(minutes=55))
    await minute()
    assert ["Bob" in p for p in channel.posts] == [False, True]


async def test_a_clan_stored_twice_is_reminded_once(db, channel, minute):
    """An older reminder has it twice when it was typed by its tag and by its alias."""
    await fight(db, "#One", within(minutes=50), "Alice")
    await remind(db, "war", "#One", "#One")
    await minute()
    [post] = channel.posts
    assert post.count("Alice") == 1


async def test_an_error_in_one_clan_doesnt_stop_the_others(db, channel, minute, monkeypatch):
    """And its own reminder isn't lost: it comes once its names can be read."""
    await raiding(db, within(minutes=50), One=["Alice"], Two=["Bob"], Six=["Cara"])
    await remind(db, "raid", "#One", "#Two", "#Six")
    read = R.raid_pending

    async def broken(db, clan_tag, start):
        if clan_tag == "#Two":
            raise OSError("the disk is busy")
        return await read(db, clan_tag, start)

    monkeypatch.setattr(R, "raid_pending", broken)
    await minute()
    [post] = channel.posts
    assert "Alice" in post and "Cara" in post and "Two" not in post
    monkeypatch.setattr(R, "raid_pending", read)
    await minute()
    [_, late] = channel.posts
    assert "Bob" in late and "Alice" not in late


async def test_names_are_only_read_when_a_reminder_is_due(db, channel, minute, clan_games, monkeypatch):
    """Every minute there are many that aren't, or that are out already."""
    await raiding(db, within(minutes=90), One=["Alice"])
    await fight(db, "#One", within(minutes=90), "Alice")
    for type_ in ("war", "raid"):
        await remind(db, type_, "#One")
    await remind(db, "games", "#One")
    await minute()  # only Clan Games end within the hour
    assert len(channel.posts) == 1
    read = []
    for query in ("war_pending", "raid_pending", "games_pending"):
        monkeypatch.setattr(R, query, lambda *a: read.append(a))
    await minute()
    assert not read and len(channel.posts) == 1


@pytest.mark.parametrize(("games_below", "listed"), [(6000, ["Alice 5,250"]), (None, [])])
async def test_a_clan_games_reminder_goes_by_its_own_limit(
    db, channel, minute, clan_games, games_below, listed
):
    """Without one it's 4,000, and nobody above that hears anything."""
    await members(db, "#C", "Alice", "Bob")
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', ?, '#C', ?, 'x')",
        [("#Alice", 5250), ("#Bob", 6100)],
    )
    await db.add_guild_clan(1, "#C")
    await remind(db, "games", "#C", filters=R.Filters(games_below=games_below))
    await minute()
    assert re.findall(r"(?:Alice|Bob).*", "".join(channel.posts)) == listed


@pytest.mark.parametrize(("days", "lines"), [(-1, 0), (1, 1)], ids=["before the games", "during them"])
async def test_a_clan_games_reminder_says_since_when_points_count(
    db, channel, minute, clan_games, days, lines
):
    """What was scored before the clan was added isn't known, and may well have been enough."""
    began = reminders_cog.clan_games(None).start
    for tag, name in (("#C", "Alice"), ("#D", "Bob")):
        await db.add_guild_clan(1, tag)
        await members(db, tag, name)
    await db.execute("UPDATE guild_clans SET added_at = ?", ((began - timedelta(days=60)).isoformat(),))
    added = began + timedelta(days=days)
    await db.execute("UPDATE guild_clans SET added_at = ? WHERE clan_tag = '#C'", (added.isoformat(),))
    await remind(db, "games", "#C", "#D")
    await minute()
    [post] = channel.posts
    said = f"-# Counted since <t:{int(added.timestamp())}:f>, when ClashHero started tracking this clan."
    assert post.count("Counted since") == lines == post.count(f"Alice\n{said}\n\n")


# ------------------------------------------------------------------ only the message


@pytest.mark.parametrize("names", [True, False], ids=["with names", "only its message"])
@pytest.mark.parametrize(
    ("left", "min_th", "comes"),
    [([], None, 0), (["Alice"], None, 1), (["Alice"], 6, 0)],
    ids=["nobody", "somebody", "nobody it's for"],
)
async def test_a_reminder_comes_when_somebody_it_is_for_has_something_left(
    db, channel, minute, names, left, min_th, comes
):
    """Alice is Town Hall 5."""
    await fight(db, "#One", within(minutes=50), *left)
    await remind(db, "war", "#One", names=names, filters=R.Filters(min_th=min_th))
    await minute()
    assert len(channel.posts) == comes


# ------------------------------------------------------------------ when nobody is left to ping


@pytest.mark.parametrize(("role", "posts"), [(77, 1), (78, 0)])
async def test_a_reminder_stays_quiet_when_its_role_leaves_nobody(db, role, posts):
    await one_left(db)
    await R.set_config(db, 1, "war", 77, "optin")
    channel, guild = Posts(), NS(get_member=lambda uid: NS(roles=[NS(id=role)]))
    cog = Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: guild))
    await cog.reminder_loop()
    assert len(channel.posts) == posts


# ------------------------------------------------------------------ people who aren't on the server


async def test_a_reminder_pings_nobody_who_isnt_on_the_server(db, channel):
    await one_left(db)
    guild = FakeGuild(without=[PERSON])
    cog = Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: guild))
    await cog.reminder_loop()
    [post] = channel.posts
    assert "Not on this server: Alice" in post and "<@" not in post


async def test_whoever_left_the_server_no_longer_has_the_role(db, channel):
    await one_left(db)
    await R.set_config(db, 1, "war", 77, "optin")
    guild = FakeGuild(without=[PERSON])
    await Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: guild)).reminder_loop()
    assert not channel.posts


async def test_reminders_now_pings_nobody_who_isnt_on_the_server(server, caught_up):  # noqa: F811
    await server.bot.db.link_player(ALPHA + "0", 4321)
    [post] = await server.use("reminders now", option("type", "war"), option("clans", "a1"))
    assert "Not on this server: x" in text(post) and "<@" not in text(post)


# ------------------------------------------------------------------ /reminders now


def option(name, value):
    return {"name": name, "type": 3, "value": value}


@pytest.fixture
def caught_up(server, monkeypatch):  # noqa: F811
    """The bot has read everything since it was started."""
    collector = server.bot.collector
    monkeypatch.setattr(collector, "fresh_for", lambda *loops: not collector.in_maintenance)


async def test_reminders_now_is_for_everybody(server, caught_up):  # noqa: F811
    [post] = await server.use("reminders now", option("type", "war"), option("clans", "a1"))
    assert not post.private
    assert text(post).splitlines()[:5] == [
        "Reminder: please use your attacks!",
        "",
        f"{ICONS['war']} **Alpha** vs **Them**",
        f"{ICONS['time']} Ends <t:4100284800:R>",
        "**2 attacks left (1)**",
    ]


@pytest.fixture
def clan_games(monkeypatch):
    """They end within the hour."""
    end = datetime.now(UTC) + timedelta(minutes=59)
    window = NS(id="2026-11", start=end - timedelta(days=6), end=end, contains=lambda now: True)
    # The bot that `server` starts runs a copy of its own: patching the imported one would leave the real
    # dates in place, and the test would only pass while the game has Clan Games on.
    in_use = sys.modules["clashhero.cogs.reminders"]
    monkeypatch.setattr(in_use, "clan_games", lambda now: window)


async def test_clan_games_have_a_message_of_their_own(server, caught_up, clan_games):  # noqa: F811
    [post] = await server.use("reminders now", option("type", "games"))
    assert text(post).startswith("Reminder: please finish your Clan Games!\n")


async def test_only_the_leader_hears_that_nothing_is_on(server, caught_up):  # noqa: F811
    [answer] = await server.use("reminders now", option("type", "cwl"))
    assert answer.private and text(answer) == "❌ No active Clan War League for those clans."


class RaidLog:
    """The game's word on the Raid Weekend that has just begun: ``started`` holds the clans whose leaders
    have started it, ``down`` what it answers with instead."""

    def __init__(self, window):
        self.window, self.started, self.down, self.asked = window, set(), None, []

    async def get_raid_log(self, tag, **_):
        self.asked.append(tag)
        if self.down:
            raise self.down
        if tag not in self.started:
            return []
        zoe = NS(tag=tag + "0", name="Zoe", attack_count=1, attack_limit=5, capital_resources_looted=900)
        times = {"start_time": NS(time=self.window.start), "end_time": NS(time=self.window.end)}
        return [NS(**times, state="ongoing", total_loot=900, attack_count=1, destroyed_district_count=0,
                   members=[zoe])]  # fmt: skip


@pytest.fixture
def raids(server, caught_up, monkeypatch):  # noqa: F811
    """A Raid Weekend that began a moment ago, which none of the clans was in when the bot last looked."""
    start = datetime.now(UTC) - timedelta(minutes=5)
    window = NS(start=start, end=start + timedelta(days=3), contains=lambda now: True)
    monkeypatch.setattr(sys.modules["clashhero.cogs.reminders"], "raid_weekend", lambda now: window)
    server.bot.collector.coc = RaidLog(window)
    return server.bot.collector.coc


FOR_RAIDS = option("type", "raid")
NOT_RESPONDING = "❌ The Clash of Clans API isn't responding right now."


async def test_who_has_just_started_the_raid_weekend_can_call_everybody(server, raids):  # noqa: F811
    """The bot looks every ten minutes, so it asks the game once."""
    raids.started = {ALPHA}
    [post] = await server.use("reminders now", FOR_RAIDS, option("clans", "a1"))
    assert not post.private and raids.asked == [ALPHA]
    assert text(post).splitlines()[3:] == [
        f"{ICONS['capital']} **Alpha**",
        "**5 attacks left (1)**",
        "Not linked: Ann",
        "**4 attacks left (1)**",
        "Not linked: Zoe",
        "",
        "-# Not linked yet? `/link create` gets you pinged.",
    ]


async def test_a_clan_that_was_just_started_is_called_with_the_others(server, raids):  # noqa: F811
    raids.started = {ALPHA}
    await server.use("reminders now", FOR_RAIDS)
    raids.started, raids.asked = {ALPHA, BETA}, []
    [post] = await server.use("reminders now", FOR_RAIDS)
    assert "**Alpha**" in text(post) and "**Beta**" in text(post)
    assert raids.asked == [BETA]  # the bot knows of the other one


@pytest.mark.parametrize(("clans", "whose"), [((), "those clans aren't"), (("a1",), "that clan isn't")])
async def test_a_raid_weekend_nobody_has_started_says_who_can(server, raids, monkeypatch, clans, whose):  # noqa: F811
    start = datetime(2026, 12, 25, 7, tzinfo=UTC)
    raids.window.start, raids.window.end = start, start + timedelta(days=3)
    asked = [FOR_RAIDS, *(option("clans", c) for c in clans)]
    [answer] = await server.use("reminders now", *asked)
    assert answer.private and len(raids.asked) == (1 if clans else 2)
    assert text(answer) == (
        f"❌ The Raid Weekend **Dec 25 – 28** is on, but {whose} in it yet. A leader or co-leader starts it "
        "in the game. If somebody just did, try again in a few minutes."
    )
    raids.window.contains, raids.asked = lambda now: False, []
    [answer] = await server.use("reminders now", *asked)
    assert text(answer) == "❌ No active Capital Raid Weekend for those clans." and not raids.asked


@pytest.mark.parametrize(
    ("down", "said"),
    [
        (gateway_error(), NOT_RESPONDING),
        (maintenance(), "❌ 🛠️ The Clash of Clans API is down for maintenance"),
    ],
)
async def test_nobody_reads_that_a_clan_isnt_in_it_while_the_game_cant_be_asked(server, raids, down, said):  # noqa: F811
    raids.down = down
    [answer] = await server.use("reminders now", FOR_RAIDS, option("clans", "a1"))
    assert answer.private and text(answer).startswith(said)


async def test_a_game_that_cant_be_asked_about_one_clan_holds_up_no_other(server, raids):  # noqa: F811
    raids.started = {ALPHA}
    await server.use("reminders now", FOR_RAIDS)
    raids.down = gateway_error()
    [post] = await server.use("reminders now", FOR_RAIDS)
    assert not post.private and "**Alpha**" in text(post) and "Beta" not in text(post)


async def test_a_leader_doesnt_wait_minutes_for_the_game(server, raids, monkeypatch):  # noqa: F811
    async def silent(tag, **_):
        await asyncio.sleep(180)

    monkeypatch.setattr(raids, "get_raid_log", silent)
    monkeypatch.setattr("clashhero.services.collector.ANSWER_SECONDS", 0.01)
    [answer] = await asyncio.wait_for(server.use("reminders now", FOR_RAIDS, option("clans", "a1")), 5)
    assert answer.private and text(answer).startswith(NOT_RESPONDING)


async def test_only_the_leader_hears_that_everybody_is_done(server, caught_up):  # noqa: F811
    await server.bot.db.execute("DELETE FROM war_members")
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer) == "✅ Everyone is done. 🎉"


async def test_only_the_leader_hears_that_a_role_leaves_nobody(server, caught_up):  # noqa: F811
    db = server.bot.db
    await R.set_config(db, SERVER, "war", LEADERS, "optin")
    for row in await db.fetchall("SELECT player_tag FROM war_members"):
        await db.link_player(row["player_tag"], MEMBER)
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer) == "❌ " + nobody_text("war", 2, f"<@&{LEADERS}>", True)


@pytest.mark.parametrize("linked", [[ALPHA, BETA], [ALPHA]], ids=["all linked", "some linked"])
async def test_only_the_leader_hears_that_the_role_is_gone(server, caught_up, linked):  # noqa: F811
    """A post with only those who aren't linked would look as if all the others were done."""
    db = server.bot.db
    await R.set_config(db, SERVER, "war", 77, "optin")
    for tag in linked:
        await db.link_player(tag + "0", MEMBER)
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer) == (
        "❌ Nobody to ping: the role these reminders were limited to is gone. Pick another with "
        "`/reminders config`."
    )


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ({}, "I'm still catching up. Try again in a few minutes."),
        ({"in_maintenance": True}, "The Clash of Clans API is down for maintenance"),
        ({"in_maintenance": True, "outage": True}, "The Clash of Clans API isn't responding right now."),
        ({"in_maintenance": True, "refused": True}, "The Clash of Clans API refuses the bot's key"),
    ],
    ids=["just restarted", "maintenance", "outage", "refused"],
)
async def test_nobody_is_pinged_from_old_data(server, monkeypatch, state, said):  # noqa: F811
    """Like the automatic reminders: who has attacked since isn't known."""
    for name, value in state.items():
        monkeypatch.setattr(server.bot.collector, name, value)
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and said in text(answer)


async def test_reminders_now_waits_only_for_what_it_reads(server, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(server.bot.collector, "fresh_for", lambda *loops: asked.append(loops) or True)
    await server.use("reminders now", option("type", "raid"))
    assert set(asked) == {("raids",)}


@pytest.mark.parametrize(
    ("type_", "accounts", "optin", "said"),
    [
        ("war", 9, True, "**9** accounts still have attacks, but none of their owners has @Ping."),
        ("raid", 1, True, "**1** account still has attacks, but its owner doesn't have @Ping."),
        ("cwl", 9, False, "**9** accounts still have attacks, but all their owners have @Ping."),
        ("games", 9, False, "**9** accounts are still under 4,000 points, but all their owners have @Ping."),
        ("games", 1, False, "**1** account is still under 4,000 points, but its owner has @Ping."),
    ],
)
def test_why_a_role_leaves_nobody(type_, accounts, optin, said):
    assert nobody_text(type_, accounts, "@Ping", optin) == f"Nobody to ping: {said}"


# ------------------------------------------------------------------ what a new reminder can do


async def members(db, clan, *names, linked=()):
    for name in names:
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
            (f"#{name}", name, clan),
        )
        if name in linked:
            await db.link_player(f"#{name}", PERSON)


async def test_a_new_reminder_says_how_many_it_can_ping(db):
    """In all its clans together."""
    await members(db, "#C", "Alice", "Bob", linked=["Alice"])
    await db.add_guild_clan(1, "#D")
    await members(db, "#D", "Cara")
    it = Interaction(db)
    await create(db, it)
    assert it.answers[0].splitlines()[-1] == (
        "Only linked accounts can be pinged: **1** of 3 members so far, the others are listed by name. "
        "Members link themselves with `/link create`."
    )


@pytest.mark.parametrize(
    ("linked", "options"),
    [(["Alice", "Bob"], {}), ([], {"exclude_participant_list": True})],
    ids=["everybody is linked", "it pings nobody anyway"],
)
async def test_a_new_reminder_says_nothing_of_links_when_there_is_nothing_to_say(db, linked, options):
    await members(db, "#C", "Alice", "Bob", linked=linked)
    it = Interaction(db)
    await create(db, it, **options)
    assert "linked" not in it.answers[0]


async def test_a_new_clan_without_known_members_isnt_counted(db):
    it = Interaction(db)
    await create(db, it)
    assert "linked" not in it.answers[0]


@pytest.mark.parametrize(
    ("type_", "message"),
    [(WAR, "Reminder: please use your attacks!"), (GAMES, "Reminder: please finish your Clan Games!")],
)
async def test_a_reminder_needs_no_message(db, type_, message):
    await db.add_guild_clan(1, "#C")
    it = Interaction(db)
    cog = Reminders(it.client)
    await cog.create.callback(cog, it, type_, "2h")
    [reminder] = await R.list_reminders(db, 1)
    assert reminder["message"] == message


async def test_a_clan_games_reminder_names_its_own_limit(db, clan_games):
    """Its leader wants to hear only of those below 1,000 points, so 4,000 would count too many."""
    await members(db, "#C", "Alice", "Bob")
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', '#Bob', '#C', 1200, 'x')"
    )
    await db.add_guild_clan(1, "#C")
    below = R.Filters(games_below=1000)
    await R.create_reminder(db, 1, "games", ["#C"], 3600, "Go!", 50, False, 9, below)
    channel = Posts()
    await Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: None)).reminder_loop()
    [post] = channel.posts
    assert "**No points yet (1)**\nNot linked: Alice\n" in post and "Bob" not in post


# ------------------------------------------------------------------ what a leader sees of a reminder

CWL, RAID = NS(name="Clan War League", value="cwl"), NS(name="Capital Raid Weekend", value="raid")
ALL = [WAR, CWL, RAID, GAMES]


async def named(db, **clans):
    """The server's clans, each with its name."""
    for tag, name in clans.items():
        await db.add_guild_clan(1, f"#{tag}")
        await db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (f"#{tag}", name)
        )


async def ask(it, command, *args, **options):
    """What the leader reads after this command."""
    it.answers, cog = [], Reminders(it.client)
    await getattr(cog, command).callback(cog, it, *args, **options)
    [answer] = it.answers
    return answer


def next_time(answer):
    """What a reminder says behind its time."""
    return answer.splitlines()[2].partition(" before the end")[2]


async def test_the_answers_show_all_that_is_set(db):
    """So nobody has to open the list to see whether a reminder is right."""
    await named(db, **{"2PP": "Alpha", "2QQ": "Beta"})
    it = Interaction(db)
    created = await ask(it, "create", WAR, "12h", "Attack!", min_th=17, max_th=19)
    assert created.splitlines() == [
        "✅ Reminder created:",
        f"`#1` {ICONS['war']} **Clan War**",
        f"{ICONS['time']} **12h** before the end · no war now",
        "<#50> · **Alpha**, **Beta**",
        "> Attack!",
        "> Only: TH17-19",
    ]
    updated = await ask(it, "edit", 1, "6h", "Last call!", clans="#2QQ", max_th=0)
    assert updated.splitlines() == [
        "✅ Reminder updated:",
        f"`#1` {ICONS['war']} **Clan War**",
        f"{ICONS['time']} **6h** before the end · no war now",
        "<#50> · **Beta**",
        "> Last call!",
        "> Only: TH17+",
    ]
    deleted = await ask(it, "delete", 1)
    assert deleted.splitlines() == [
        "✅ Reminder deleted:",
        *updated.replace(" · no war now", "").splitlines()[1:],
    ]


async def test_the_list_shows_the_same_as_the_answers(db):
    await named(db, C="Alpha")
    it = Interaction(db)
    created = await ask(it, "create", RAID, "1d", "Raid!", raid_min_left=2)
    assert created == "✅ Reminder created:\n" + (await ask(it, "list_")).strip()
    assert created == (await ask(it, "edit", 1, "1d")).replace("updated", "created")


async def test_a_reminder_for_hundreds_of_clans_still_has_an_answer(db):
    """Discord takes 4,096 characters, and by then the reminder is stored."""
    await named(db, **{f"C{n}": f"Clan Number {n}" for n in range(100, 400)})
    answer = await ask(Interaction(db), "create", WAR, "2h", "go")
    assert "**Clan Number 198**, **Clan Number 199** and 200 more\n> go" in answer
    assert len(answer) < 4096


async def test_the_list_may_take_longer_than_discord_waits(db, monkeypatch):
    """Three seconds. When a reminder goes out next is worked out for each clan of each reminder."""
    it, waits = Interaction(db), []

    async def reading(*_):
        waits.append(it.deferred)
        return []

    monkeypatch.setattr(R, "list_reminders", reading)
    await ask(it, "list_")
    assert waits == ["private"]


async def test_the_list_goes_by_the_menu_and_then_by_time(db):
    for type_, hours in (("games", 48), ("raid", 24), ("cwl", 3), ("war", 2), ("war", 12)):
        await R.create_reminder(db, 1, type_, ["#C"], hours * 3600, "go", 50, False, 9)
    order = [(r["type"], r["duration_seconds"] // 3600) for r in await R.list_reminders(db, 1)]
    assert order == [("war", 12), ("war", 2), ("cwl", 3), ("raid", 24), ("games", 48)]


async def test_a_reminder_says_when_it_goes_out_next(db):
    """For the war that ends first."""
    late, soon = within(hours=22), within(hours=20)
    await fight(db, "#One", late)
    await fight(db, "#Two", soon)
    answer = await ask(Interaction(db), "create", WAR, "12h")
    assert next_time(answer) == f" · next <t:{int((soon - timedelta(hours=12)).timestamp())}:R>"


async def test_a_reminder_waits_for_the_battle_day(db):
    """A friendly war can be shorter than the reminder's time."""
    end = within(hours=30)
    await fight(db, "#One", end, state="preparation")
    await db.execute("UPDATE wars SET start_time = ?", ((begins := end - timedelta(hours=1)).isoformat(),))
    answer = await ask(Interaction(db), "create", WAR, "12h")
    assert next_time(answer) == f" · next <t:{int(begins.timestamp())}:R>"


@pytest.mark.parametrize(
    ("names", "options", "said"),
    [
        (["Alice"], {}, " · goes out now"),
        ([], {}, ""),
        (["Alice"], {"min_th": 6}, ""),
        (["Alice"], {"exclude_participant_list": True}, " · goes out now"),
    ],
    ids=["somebody has attacks left", "nobody has", "nobody it's for has", "only the message"],
)
async def test_a_reminder_whose_time_has_come_goes_out_now(db, names, options, said):
    """Made nine hours before the end: its leader may not expect that. Alice is Town Hall 5."""
    await fight(db, "#One", within(hours=9), *names)
    assert next_time(await ask(Interaction(db), "create", WAR, "12h", **options)) == said


async def test_a_reminder_that_is_due_waits_for_the_game(db):
    """During maintenance, and after a restart until the wars were read: who has attacked isn't known."""
    await fight(db, "#One", within(hours=9), "Alice")
    it = Interaction(db)
    it.client.collector = NS(fresh_for=lambda *loops: loops != ("wars",))
    created = await ask(it, "create", WAR, "12h")
    assert next_time(created) == " · goes out once the game can be read again"
    it.client.collector = NS(fresh_for=lambda *loops: loops == ("wars",))
    assert next_time("\n" + await ask(it, "list_")) == " · goes out now"


async def test_a_reminder_that_went_out_doesnt_go_out_again(db, channel, minute):
    """There is a war, so it doesn't say that there's none."""
    await fight(db, "#One", within(minutes=50), "Alice")
    await remind(db, "war", "#One")
    await minute()
    assert len(channel.posts) == 1
    assert next_time("\n" + await ask(Interaction(db), "list_")) == ""


@pytest.mark.parametrize(
    ("type_", "options", "said"),
    [
        (WAR, {}, "no war now"),
        (CWL, {}, "no CWL now"),
        (WAR, {"war_type": NS(value="friendly")}, "no friendly war now"),
        (WAR, {"war_type": NS(value="cwl")}, "no CWL now"),
    ],
)
async def test_a_reminder_says_that_there_is_no_war(db, type_, options, said):
    await fight(db, "#One", within(hours=-1), "Alice")  # over, and its result not read yet
    if options:
        await fight(db, "#Two", within(hours=20), "Bob")  # a random war is none of its wars
    assert next_time(await ask(Interaction(db), "create", type_, "12h", **options)) == f" · {said}"


@pytest.mark.parametrize(
    ("type_", "now", "time", "next_"),
    [
        (RAID, (11, 7, 12), "1d", (11, 8, 7)),
        (RAID, (11, 8, 12), "1d", (11, 15, 7)),  # its time has passed for this weekend
        (RAID, (11, 11, 12), "3d", (11, 13, 7)),
        (GAMES, (11, 7, 12), "2d", (11, 26, 8)),
        (GAMES, (11, 27, 12), "2d", (12, 26, 8)),
        (GAMES, (11, 29, 12), "6d", (12, 22, 8)),
    ],
)
async def test_raid_weekends_and_clan_games_go_by_the_calendar(db, monkeypatch, type_, now, time, next_):
    monkeypatch.setattr(reminders_cog, "_now", lambda: datetime(2026, *now, tzinfo=UTC))
    await named(db, C="Alpha")
    answer = await ask(Interaction(db), "create", type_, time)
    assert next_time(answer) == f" · next <t:{int(datetime(2026, *next_, tzinfo=UTC).timestamp())}:R>"


async def test_a_reminder_without_a_clan_on_the_server_has_no_next_time(db):
    await R.create_reminder(db, 1, "raid", ["#C"], 3600, "go", 50, False, 9)
    assert next_time("\n" + await ask(Interaction(db), "list_")) == ""


async def test_a_reminder_that_posts_only_its_message_says_so(db):
    await named(db, C="Alpha")
    it = Interaction(db)
    answer = await ask(it, "create", WAR, "2h", "Attack!", exclude_participant_list=True, min_th=17)
    assert answer.splitlines()[-2:] == [
        "> Only this message, no names or pings",
        "> Goes out while somebody at TH17+ has attacks left",
    ]


@pytest.mark.parametrize(
    ("type_", "filters", "said"),
    [
        ("war", {"min_th": 17, "max_th": 19}, "somebody at TH17-19 has attacks left"),
        ("war", {"war_type": "friendly"}, "somebody has attacks left in a friendly war"),
        ("war", {"war_type": "cwl", "max_th": 15}, "somebody at TH15 and below has attacks left in CWL"),
        ("cwl", {"clan_roles": {"leader", "coLeader"}}, "somebody (Co-Leader, Leader) has attacks left"),
        ("raid", {"raid_min_left": 2}, "somebody has 2+ attacks left"),
        ("raid", {"min_th": 12, "clan_roles": {"member"}}, "somebody at TH12+ (Member) has attacks left"),
        ("games", {"min_th": 12}, "somebody at TH12+ is under 4,000 points"),
        ("games", {"games_below": 1000}, "somebody is under 1,000 points"),
        ("games", {}, ""),
        ("war", {}, ""),
    ],
)
def test_a_message_says_what_it_waits_for(type_, filters, said):
    assert R.Filters(**filters).waits_for(type_) == said


async def test_a_reminder_can_begin_to_list_names_and_stop_again(db):
    await named(db, C="Alpha")
    it = Interaction(db)
    await ask(it, "create", WAR, "2h", "Attack!")
    only = "> Only this message, no names or pings"
    assert only in await ask(it, "edit", 1, exclude_participant_list=True)
    assert (await R.get_reminder(db, 1, 1))["exclude_participant_list"] == 1
    assert only not in await ask(it, "edit", 1, exclude_participant_list=False)
    assert (await R.get_reminder(db, 1, 1))["exclude_participant_list"] == 0


async def test_an_edit_that_changes_nothing_says_so(db):
    await R.create_reminder(db, 1, "war", ["#C"], 3600, "go", 50, False, 9)
    with pytest.raises(ResolveError, match="Nothing to change"):
        await ask(Interaction(db), "edit", 1)


async def test_a_reminder_that_isnt_there_cant_be_deleted(db):
    await R.create_reminder(db, 2, "war", ["#C"], 3600, "go", 50, False, 9)  # another server's
    with pytest.raises(ResolveError, match="No reminder `#1`"):
        await ask(Interaction(db), "delete", 1)
    assert await R.get_reminder(db, 2, 1)


# ------------------------------------------------------------------ what Discord suggests while typing


async def offered(db, option, typed="", *, command="create", **filled_in):
    """What somebody reads who types this, and what it stands for. ``filled_in``: the options before."""
    it = Interaction(db)
    it.namespace = NS(**filled_in)
    choices = await getattr(Reminders, command)._params[option].autocomplete(it, typed)
    return {choice.name: choice.value for choice in choices}


@pytest.mark.parametrize(
    ("type_", "times"),
    [
        ("war", ["12h", "6h", "4h", "2h", "1h", "30m"]),
        ("cwl", ["12h", "6h", "3h", "2h", "1h", "30m"]),
        ("raid", ["2d", "1d", "12h", "6h", "3h", "1h"]),
        ("games", ["3d", "2d", "1d", "12h", "6h", "3h"]),
    ],
)
async def test_the_usual_times_are_offered(db, type_, times):
    offer = await offered(db, "duration", type=type_)
    assert list(offer.values()) == times
    assert [R.format_duration(Reminders._duration(type_, time)) for time in times] == times  # all accepted


async def test_a_time_is_offered_in_words(db):
    assert list(await offered(db, "duration", type="war"))[-2:] == [
        "1 hour before the end",
        "30 minutes before the end",
    ]


@pytest.mark.parametrize(
    ("type_", "typed", "offer"),
    [
        ("war", "12", {"12 hours before the end": "12h"}),
        ("war", "12 hours", {"12 hours before the end": "12h"}),
        ("war", "1h30m", {"1 hour 30 minutes before the end": "1h30m"}),
        ("war", "2", {"2 hours before the end": "2h", "12 hours before the end": "12h"}),
        ("raid", "2", {"2 hours before the end": "2h", "2 days before the end": "2d",
                       "12 hours before the end": "12h"}),
        ("war", "30", {"30 minutes before the end": "30m"}),  # 30 hours are longer than a war
        ("war", "2d", {}),
        ("games", "4 days", {"4 days before the end": "4d"}),
        ("war", "5m", {}),
        ("war", "soon", {}),
    ],
)  # fmt: skip
async def test_a_typed_time_is_offered_first(db, type_, typed, offer):
    """Unless it isn't one that a reminder can have."""
    assert list((await offered(db, "duration", typed, type=type_)).items()) == list(offer.items())


async def test_a_reminder_that_is_edited_has_the_times_of_its_type(db):
    rid = await R.create_reminder(db, 1, "games", ["#C"], 3600, "go", 50, False, 9)
    offer = await offered(db, "duration", command="edit", id=rid)
    assert next(iter(offer)) == "3 days before the end"


@pytest.mark.parametrize("filled_in", [{}, {"id": 5}], ids=["no type yet", "no such reminder"])
async def test_times_are_offered_without_a_type_too(db, filled_in):
    """Those every event is long enough for."""
    command = "edit" if filled_in else "create"
    assert "12h" in (await offered(db, "duration", command=command, **filled_in)).values()


@pytest.mark.parametrize("command", ["edit", "delete"])
async def test_the_servers_reminders_are_offered(db, command):
    await named(db, C="Alpha", D="Beta")
    await R.create_reminder(db, 1, "raid", ["#C"], 86400, "go", 50, False, 9)
    await R.create_reminder(db, 2, "war", ["#C"], 3600, "go", 50, False, 9)  # another server's
    await R.create_reminder(db, 1, "war", ["#C", "#D"], 43200, "go", 50, False, 9)
    assert await offered(db, "id", command=command) == {
        "#3 Clan War · 12h before the end · Alpha, Beta": 3,
        "#1 Capital Raid Weekend · 1d before the end · Alpha": 1,
    }


@pytest.mark.parametrize(
    ("typed", "found"),
    [("beta", [2]), ("war 12h", [1]), ("#2", [2]), ("1", [1, 2]), ("cwl", [])],
)
async def test_a_reminder_is_found_by_what_its_line_says(db, typed, found):
    """The number that was typed comes first: 12 hours have a 1 in them too."""
    await named(db, C="Alpha", D="Beta")
    await R.create_reminder(db, 1, "war", ["#C"], 43200, "go", 50, False, 9)
    await R.create_reminder(db, 1, "war", ["#D"], 86400, "go", 50, False, 9)
    assert list((await offered(db, "id", typed, command="delete")).values()) == found


async def test_a_long_line_still_fits_in_a_suggestion(db):
    """Discord shows none of them when one has more than 100 letters."""
    await named(db, **{f"C{n}": f"A clan with a long name {n}" for n in range(9)})
    await R.create_reminder(db, 1, "war", [f"#C{n}" for n in range(9)], 3600, "go", 50, False, 9)
    [line] = await offered(db, "id", command="delete")
    assert len(line) == 100 and line.endswith("…")


# ------------------------------------------------------------------ the role of /reminders config

PING = Role(77)
GONE = "The role it was limited to is gone, so nobody is pinged. Pick another with `/reminders config`."


async def stored_role(db):
    row = await R.get_config(db, 1, "war")
    return row and (row["role_id"], row["mode"])


@pytest.mark.parametrize(
    ("mode", "roles", "said"),
    [
        ("optin", [PING], "> Only members with <@&77>"),
        ("optout", [PING], "> Everyone except members with <@&77>"),
        ("optin", [], f"> {GONE}"),
        ("optout", [], "> Attack!"),  # nobody has a role that's gone: everybody is pinged
    ],
)
async def test_a_reminder_names_the_role_that_decides(db, mode, roles, said):
    await named(db, C="Alpha")
    await R.set_config(db, 1, "war", 77, mode)
    it = Interaction(db, *roles)
    assert (await ask(it, "create", WAR, "2h", "Attack!")).splitlines()[-1] == said
    assert (await ask(it, "list_")).strip().splitlines()[-1] == said
    assert (await ask(it, "create", CWL, "2h", "Attack!")).splitlines()[-1] == "> Attack!"


async def test_no_role_is_named_when_nobody_is_pinged_anyway(db):
    await named(db, C="Alpha")
    await R.set_config(db, 1, "war", 77, "optin")
    answer = await ask(Interaction(db, PING), "create", WAR, "2h", "Go!", exclude_participant_list=True)
    assert "<@&77>" not in answer


@pytest.mark.parametrize(
    ("stored", "roles", "said"),
    [
        (None, [], "ping everyone."),
        ("optin", [PING], "ping only members with <@&77>."),
        ("optout", [PING], "ping everyone except members with <@&77>."),
        ("optin", [], "ping nobody: the role they were limited to is gone."),
        ("optout", [], "ping everyone."),
    ],
)
async def test_looking_at_the_role_changes_nothing(db, stored, roles, said):
    if stored:
        await R.set_config(db, 1, "war", 77, stored)
    before = await stored_role(db)
    assert (await ask(Interaction(db, *roles), "config", WAR)).splitlines() == [
        f"{ICONS['war']} **Clan War** reminders {said}",
        "-# Pick a role or a mode to change it.",
    ]
    assert await stored_role(db) == before


@pytest.mark.parametrize(
    ("before", "options", "after", "said"),
    [
        (None, {"role": PING}, (77, "optin"), "only members with <@&77>"),
        (None, {"role": PING, "mode": "optout"}, (77, "optout"), "everyone except members with <@&77>"),
        ("optin", {"mode": "optout"}, (77, "optout"), "everyone except members with <@&77>"),
        ("optout", {"mode": "optin"}, (77, "optin"), "only members with <@&77>"),
        ("optout", {"role": Role(78)}, (78, "optout"), "everyone except members with <@&78>"),
        ("optin", {"mode": "everyone"}, None, "everyone"),
        (None, {"mode": "everyone"}, None, "everyone"),
    ],
)
async def test_what_isnt_picked_stays_as_it_is(db, before, options, after, said):
    if before:
        await R.set_config(db, 1, "war", 77, before)
    if "mode" in options:
        options = {**options, "mode": NS(value=options["mode"])}
    answer = await ask(Interaction(db, PING, Role(78)), "config", WAR, **options)
    assert answer == f"✅ **Clan War** reminders ping {said}."
    assert await stored_role(db) == after


@pytest.mark.parametrize("stored", [False, True], ids=["none yet", "gone"])
async def test_a_mode_needs_a_role(db, stored):
    if stored:
        await R.set_config(db, 1, "war", 77, "optin")
    before = await stored_role(db)
    with pytest.raises(ResolveError, match="Pick a role too: the mode says what to do with its members."):
        await ask(Interaction(db), "config", WAR, mode=NS(value="optout"))
    assert await stored_role(db) == before


# ------------------------------------------------------------------ a private war log

PRIVATE = (
    "**Alpha** has a private war log, so I can't see its wars and nothing is posted for it. "
    "Its leader can make it public in the clan's settings in the game."
)
BOTH_PRIVATE = (
    "**Alpha** and **Beta** have private war logs, so I can't see their wars and nothing is posted for them. "
    "Their leaders can make them public in the clan settings in the game."
)


async def war_log(db, public, tag="#C"):
    """What the bot read of the clan's settings; ``None``: nothing yet."""
    if public is not None:
        await db.save_snapshot(f"clan:{tag}", {"settings": {"public_war_log": public}}, "x")


@pytest.mark.parametrize(("public", "warned"), [(False, True), (True, False), (None, False)])
@pytest.mark.parametrize("command", ["create", "edit", "list_"])
async def test_a_reminder_says_that_it_cant_see_the_wars(db, public, warned, command):
    await named(db, C="Alpha", D="Beta")
    await war_log(db, public)
    if command != "create":
        await R.create_reminder(db, 1, "war", ["#C", "#D"], 7200, "go", 50, False, 9)
    args = {"create": (WAR, "2h"), "edit": (1, "3h"), "list_": ()}[command]
    answer = await ask(Interaction(db), command, *args)
    assert answer.count("private war log") == answer.count(f"{ICONS['warning']} {PRIVATE}") == warned


@pytest.mark.parametrize("command", ["create", "edit", "list_"])
async def test_one_line_names_every_private_war_log(db, command):
    """With a sentence for each of them, Discord wouldn't take the answer for a few dozen clans."""
    clans = {f"C{n}": f"Clan {n}" for n in range(10, 50)}
    await named(db, **clans)
    for tag in clans:
        await war_log(db, public=False, tag=f"#{tag}")
    if command != "create":
        await R.create_reminder(db, 1, "war", [f"#{tag}" for tag in clans], 7200, "go", 50, False, 9)
    args = {"create": (WAR, "2h"), "edit": (1, "3h"), "list_": ()}[command]
    answer = await ask(Interaction(db), command, *args)
    [line] = [line for line in answer.splitlines() if "private" in line]
    assert line.startswith(f"{ICONS['warning']} **Clan 10**, **Clan 11**, **Clan 12**, ")
    assert "**Clan 21** and 28 more have private war logs, so I can't see their wars" in line
    assert len(answer) < 4096


@pytest.mark.parametrize(
    ("private", "said"),
    [
        ([ALPHA], f"❌ No active Clan War for those clans.\n{ICONS['warning']} {PRIVATE}"),
        ([ALPHA, BETA], f"❌ {BOTH_PRIVATE}"),
    ],
    ids=["one of them", "all of them"],
)
async def test_only_the_leader_hears_that_a_war_log_is_private(server, caught_up, private, said):  # noqa: F811
    """What was stored of a war before says nothing about who still has attacks."""
    if BETA not in private:
        await server.bot.db.execute("DELETE FROM wars WHERE clan_tag = ?", (BETA,))
    for tag in private:
        await war_log(server.bot.db, public=False, tag=tag)
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer) == said


async def test_everyone_is_done_as_far_as_it_can_see(server, caught_up):  # noqa: F811
    await war_log(server.bot.db, public=False, tag=ALPHA)
    await server.bot.db.execute("DELETE FROM war_members")
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private
    assert text(answer) == f"✅ Everyone I can see is done.\n{ICONS['warning']} {PRIVATE}"


async def test_the_leader_hears_which_clan_the_post_leaves_out(server, caught_up):  # noqa: F811
    await war_log(server.bot.db, public=False, tag=ALPHA)
    post, note = await server.use("reminders now", option("type", "war"))
    assert not post.private and "**Beta**" in text(post) and "Alpha" not in text(post)
    assert note.private and text(note) == f"{ICONS['warning']} {PRIVATE}"


@pytest.mark.parametrize("role", [LEADERS, 77], ids=["nobody has it", "gone"])
async def test_a_role_that_leaves_nobody_doesnt_hide_a_private_war_log(server, caught_up, role):  # noqa: F811
    db = server.bot.db
    await war_log(db, public=False, tag=ALPHA)
    await R.set_config(db, SERVER, "war", role, "optin")
    await db.link_player(BETA + "0", MEMBER)
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer).startswith("❌ Nobody to ping: ")
    assert text(answer).splitlines()[1:] == [f"{ICONS['warning']} {PRIVATE}"]


async def test_a_war_that_went_private_pings_nobody(db, channel, minute):
    """Who has attacked since can't be seen any more."""
    await fight(db, "#One", within(minutes=50), "Alice")
    await war_log(db, public=False, tag="#One")
    await remind(db, "war", "#One")
    await minute()
    assert channel.posts == []


async def test_a_private_war_log_is_named_once_in_the_list(db):
    await named(db, C="Alpha")
    await war_log(db, public=False)
    for hours in (1, 2):
        await R.create_reminder(db, 1, "war", ["#C"], hours * 3600, "go", 50, False, 9)
    assert (await ask(Interaction(db), "list_")).count(PRIVATE) == 1


async def test_a_reminder_for_a_private_war_log_has_no_next_time(db):
    """It isn't that there's no war: the bot can't see it."""
    await named(db, C="Alpha")
    await war_log(db, public=False)
    assert next_time(await ask(Interaction(db), "create", WAR, "2h")) == ""


@pytest.mark.parametrize(
    ("type_", "options"),
    [(CWL, {}), (RAID, {}), (GAMES, {}), (WAR, {"war_type": NS(value="cwl")})],
    ids=["CWL", "raids", "Clan Games", "CWL rounds as wars"],
)
async def test_a_private_war_log_only_matters_for_clan_wars(db, type_, options):
    """Whether it hides CWL rounds too isn't known."""
    await named(db, C="Alpha")
    await war_log(db, public=False)
    answer = await ask(Interaction(db), "create", type_, "2h", **options)
    assert "private" not in answer and next_time(answer)


# ------------------------------------------------------------------ everybody in the text

NOT_EVERYONE = "-# I never ping @everyone. To reach members who aren't linked, put a role in the text."
MUTED = Role(78, mentionable=False)


@pytest.mark.parametrize(
    ("message", "said"),
    [
        ("@everyone attack!", [NOT_EVERYONE]),
        ("Attack, @here", [NOT_EVERYONE]),
        ("<@&1> attack!", [NOT_EVERYONE]),
        ("<@&77> attack!", []),
        (
            "<@&78> <@&78> attack!",
            [
                f"{ICONS['warning']} I can't ping <@&78> yet: make the role mentionable, or give me "
                "Mention Everyone."
            ],
        ),
        (
            "<@&78> and <@&80> attack!",
            [
                f"{ICONS['warning']} I can't ping <@&78> and <@&80> yet: make the roles mentionable, or give "
                "me Mention Everyone."
            ],
        ),
        ("<@&79> attack!", []),  # not a role of this server
    ],
    ids=[
        "everyone",
        "here",
        "the role of everybody",
        "a role",
        "a role it can't ping",
        "two",
        "no role here",
    ],
)
async def test_the_answer_says_whom_the_text_doesnt_ping(db, message, said):
    """Nothing is refused: the rest of the reminder works."""
    await named(db, C="Alpha")
    it = Interaction(db, PING, MUTED, Role(80, mentionable=False), Role(1))
    created = await ask(it, "create", WAR, "2h", message)
    updated = await ask(it, "edit", 1, "3h", channel=Channel(60))
    for answer in (created, updated):
        assert answer.split("\n\n")[1:] == said  # below what is set


async def test_each_note_stands_on_its_own(db):
    """Without a line between them, three notes are one block of ten lines on a phone."""
    await named(db, C="Alpha")
    await war_log(db, public=False)
    await members(db, "#C", "Alice", "Bob")
    answer = await ask(Interaction(db), "create", WAR, "2h", "@everyone attack!")
    set_up, *notes = answer.split("\n\n")
    assert len(notes) == 3 and not any("\n" in note for note in notes)
    assert set_up.endswith("> @everyone attack!")


# ------------------------------------------------------------------ where a reminder goes


async def test_a_reminder_needs_no_more_than_a_channel_to_write_in(db):
    it = Interaction(db)
    await create(db, it, channel=Channel(60))
    [reminder] = await R.list_reminders(db, 1)
    assert reminder["channel_id"] == 60 and "\n<#60> · " in it.answers[0]


@pytest.mark.parametrize(("closed_to", "refusal"), CLOSED)
async def test_no_reminder_is_created_for_a_closed_channel(db, closed_to, refusal):
    it = Interaction(db)
    with pytest.raises(ResolveError, match=re.escape(refusal)):
        await create(db, it, channel=Channel(60, closed_to))
    assert await R.list_reminders(db, 1) == [] and it.answers == []


async def test_no_reminder_is_created_here_when_here_is_closed(db):
    it = Interaction(db)
    it.app_permissions = discord.Permissions(view_channel=True)
    with pytest.raises(ResolveError, match=r"I can't post here: I'm missing \*\*Send Messages\*\*\."):
        await create(db, it)
    assert await R.list_reminders(db, 1) == []


@pytest.mark.parametrize(("closed_to", "refusal"), CLOSED)
async def test_no_reminder_moves_to_a_closed_channel(db, closed_to, refusal):
    rid = await R.create_reminder(db, 1, "war", ["#C"], 3600, "go", 50, False, 9)
    it = Interaction(db)
    cog = Reminders(it.client)
    with pytest.raises(ResolveError, match=re.escape(refusal)):
        await cog.edit.callback(cog, it, rid, channel=Channel(60, closed_to))
    assert (await R.get_reminder(db, 1, rid))["channel_id"] == 50 and it.answers == []
