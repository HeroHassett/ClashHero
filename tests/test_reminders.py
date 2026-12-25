import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_help import bot  # noqa: F401
from test_which_clan import LEADERS, MEMBER, SERVER, server, text  # noqa: F401

from clashhero.cogs import reminders as reminders_cog
from clashhero.cogs.reminders import Event, Reminders, build_messages, nobody_text, reminder_block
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


class Interaction:
    def __init__(self, db):
        self.client = NS(db=db)
        self.guild_id, self.guild = 1, NS(me=member(BOT))
        self.user = member(PERSON)
        self.channel, self.channel_id = Channel(50), 50
        self.permissions = self.app_permissions = discord.Permissions.all()
        self.answers = []
        self.response = NS(send_message=self._answer, is_done=lambda: bool(self.answers))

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
    for bad in ("", "abc", "2x", "h2", "2h junk"):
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


def left(tag, name, attacks):
    """Somebody with this many attacks left."""
    return R.Pending(tag, name, "", done=0, total=attacks)


def points(tag, name, so_far):
    return R.Pending(tag, name, "", done=so_far, total=4000)


def posts(sections, links, type_="war", **options):
    return build_messages(type_, "Attack!", sections, links, **options)


def test_a_war_reminder_says_who_has_what_left_and_until_when():
    pending = [left("#A", "Alice", 2), left("#B", "Bob", 2), left("#A2", "Alina", 1), left("#C", "Cara", 1)]
    war = Event("war:1", END, pending, "Rivals")
    [post] = posts([("Clan", war)], {"#A": 1, "#A2": 1, "#B": 2})
    assert post.splitlines() == [
        "Attack!",
        "",
        f"{ICONS['war']} **Clan** vs **Rivals** · ends {ENDS}",
        "**4** accounts have attacks left",
        "<@1> Alice (2 attacks left), Alina (1 attack left)",
        "<@2> Bob (2 attacks left)",
        "Not linked: Cara (1 attack left)",
        "",
        HINT,
    ]


def test_a_war_against_a_clan_without_a_name_yet():
    [post] = posts([("Clan", Event("war:1", END, [left("#A", "Alice", 1)]))], {"#A": 1}, "cwl")
    assert post.splitlines()[2:] == [
        f"{ICONS['cwl']} **Clan** · ends {ENDS}",
        "**1** account has attacks left",
        "<@1> Alice (1 attack left)",
    ]


def test_a_raid_weekend_ends_for_every_clan_at_once():
    raid = [("One", Event("raid:1", END, [left("#A", "Alice", 5)]))]
    raid += [("Two", Event("raid:2", END, [left("#B", "Bob", 1), left("#C", "Cara", 6)]))]
    [post] = posts(raid, {"#A": 1}, "raid")
    assert post.splitlines() == [
        "Attack!",
        f"{ICONS['time']} Ends {ENDS}",
        "",
        f"{ICONS['capital']} **One**",
        "**1** account has attacks left",
        "<@1> Alice (5 attacks left)",
        "",
        f"{ICONS['capital']} **Two**",
        "**2** accounts have attacks left",
        "Not linked: Bob (1 attack left), Cara (6 attacks left)",
        "",
        HINT,
    ]


def test_a_clan_games_reminder_counts_points():
    games = Event("games:1", END, [points("#A", "Alice", 1200), points("#B", "Bob", 0)])
    [post] = posts([("Clan", games)], {"#A": 1, "#B": 1}, "games")
    assert post.splitlines() == [
        "Attack!",
        f"{ICONS['time']} Ends {ENDS}",
        "",
        f"{ICONS['games']} **Clan**",
        "**2** accounts are under 4,000 points",
        "<@1> Alice (1,200 points), Bob (no points yet)",
    ]


@pytest.mark.parametrize(
    ("with_the_role", "count", "listed"),
    [
        ({1, 2}, "**3** accounts have attacks left", ["Alice", "Bob", "Cara"]),
        ({2}, "**2** accounts have attacks left", ["Bob", "Cara"]),
        (set(), "**1** account has attacks left", ["Cara"]),
    ],
)
def test_a_reminder_counts_who_it_lists(with_the_role, count, listed):
    """A role decides who is pinged. Cara isn't linked, so nobody knows whether she has it."""
    names = ["Alice", "Bob", "Cara"]
    war = Event("war:1", END, [left(f"#{n}", n, 2) for n in names])
    links = {"#Alice": 1, "#Bob": 2}
    [post] = posts([("Clan", war)], links, allowed_user=with_the_role.__contains__)
    assert count in post and [n for n in names if n in post] == listed


def test_nobody_left_to_list_is_no_post():
    """Everybody is done, or their role keeps them out of it. A clan like that isn't in it either."""
    alice = Event("war:1", END, [left("#A", "Alice", 2)])
    nobody = Event("war:2", END, [])
    out = {"allowed_user": lambda uid: False}
    assert posts([("Clan", alice)], {"#A": 1}, **out) == posts([("Clan", nobody)], {}) == []
    [post] = posts([("One", nobody), ("Two", alice)], {"#A": 1})
    assert "One" not in post and "Two" in post


def test_a_reminder_that_lists_nobody_is_only_its_message():
    """An announcement: it also goes out when everybody is done."""
    for pending in ([left("#A", "Alice", 2)], []):
        assert posts([("Clan", Event("war:1", END, pending))], {}, include_list=False) == ["Attack!"]


def test_fifty_players_without_a_link_fit_and_hear_once_how_to_get_one():
    pending = [left(f"#P{n}", f"A player's name {n:02}", 2) for n in range(50)]
    pieces = posts([("Clan", Event("war:1", END, pending, "Rivals"))], {})
    assert max(map(len, pieces)) <= 2000 and "".join(pieces).count("A player's name") == 50
    assert "".join(pieces).count(HINT) == 1 and pieces[-1].endswith(HINT)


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
    [post] = posts([("Clan", Event("war:1", END, pending))], {"#A": 1, "#K": 1})
    assert "<@1> Alice (2 attacks left · outside the clan), Cara (2 attacks left)" in post
    assert "Not linked: Bob (2 attacks left · outside the clan), New (2 attacks left)" in post


def test_reminder_block():
    row = {
        "id": 3,
        "type": "war",
        "duration_seconds": 7200,
        "channel_id": 55,
        "clans": "#A #B",
        "message": "Attack!",
    }
    assert (
        reminder_block(row) == "`#3` ⚔️ **Clan War** · ⏱️ **2h** before the end\n<#55> · `#A`, `#B`\n> Attack!"
    )
    named = reminder_block(row, {"#A": "Alpha_1"})
    assert named.splitlines()[1] == "<#55> · **Alpha\\_1**, `#B`"
    filtered = reminder_block({**row, "type": "raid", "clans": "", "min_th": 14})
    assert filtered.splitlines()[0].startswith("`#3` 🏰 **Capital Raid Weekend**")
    assert filtered.splitlines()[1] == "<#55>"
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
    assert it.answers[0].splitlines()[1] == "<#50> · **Alpha** (removed), **Beta**"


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


# ------------------------------------------------------------------ when nobody is left to ping


@pytest.mark.parametrize(("role", "posts"), [(77, 1), (78, 0)])
async def test_a_reminder_stays_quiet_when_its_role_leaves_nobody(db, role, posts):
    await one_left(db)
    await R.set_config(db, 1, "war", 77, "optin")
    channel, guild = Posts(), NS(get_member=lambda uid: NS(roles=[NS(id=role)]))
    cog = Reminders(NS(db=db, get_channel=lambda cid: channel, get_guild=lambda gid: guild))
    await cog.reminder_loop()
    assert len(channel.posts) == posts


# ------------------------------------------------------------------ /reminders now


def option(name, value):
    return {"name": name, "type": 3, "value": value}


async def test_reminders_now_is_for_everybody(server):  # noqa: F811
    [post] = await server.use("reminders now", option("type", "war"), option("clans", "a1"))
    assert not post.private
    assert text(post).splitlines()[:4] == [
        "Reminder: please use your attacks!",
        "",
        f"{ICONS['war']} **Alpha** vs **Them** · ends <t:4100284800:R>",
        "**1** account has attacks left",
    ]


@pytest.fixture
def clan_games(monkeypatch):
    """They end within the hour."""
    end = datetime.now(UTC) + timedelta(minutes=59)
    window = NS(id="2026-11", end=end, contains=lambda now: True)
    monkeypatch.setattr(reminders_cog, "clan_games", lambda now: window)


async def test_clan_games_have_a_message_of_their_own(server, clan_games):  # noqa: F811
    [post] = await server.use("reminders now", option("type", "games"))
    assert text(post).startswith("Reminder: please finish your Clan Games!\n")


async def test_only_the_leader_hears_that_nothing_is_on(server):  # noqa: F811
    [answer] = await server.use("reminders now", option("type", "cwl"))
    assert answer.private and text(answer) == "❌ No active Clan War League for those clans."


async def test_only_the_leader_hears_that_everybody_is_done(server):  # noqa: F811
    await server.bot.db.execute("DELETE FROM war_members")
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer) == "✅ Everyone is done. 🎉"


async def test_only_the_leader_hears_that_a_role_leaves_nobody(server):  # noqa: F811
    db = server.bot.db
    await R.set_config(db, SERVER, "war", LEADERS, "optin")
    for row in await db.fetchall("SELECT player_tag FROM war_members"):
        await db.link_player(row["player_tag"], MEMBER)
    [answer] = await server.use("reminders now", option("type", "war"))
    assert answer.private and text(answer) == "❌ " + nobody_text("war", 2, f"<@&{LEADERS}>", True)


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
    assert it.answers[0].splitlines()[1:] == [
        "Only linked accounts can be pinged: **1** of 3 members so far, the others are listed by name. "
        "Members link themselves with `/link create`."
    ]


@pytest.mark.parametrize(
    ("linked", "options"),
    [(["Alice", "Bob"], {}), ([], {"exclude_participant_list": True})],
    ids=["everybody is linked", "it pings nobody anyway"],
)
async def test_a_new_reminder_says_nothing_of_links_when_there_is_nothing_to_say(db, linked, options):
    await members(db, "#C", "Alice", "Bob", linked=linked)
    it = Interaction(db)
    await create(db, it, **options)
    assert len(it.answers[0].splitlines()) == 1


async def test_a_new_clan_without_known_members_isnt_counted(db):
    it = Interaction(db)
    await create(db, it)
    assert len(it.answers[0].splitlines()) == 1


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
    assert "**1** account is under 1,000 points\nNot linked: Alice (no points yet)" in post


# ------------------------------------------------------------------ where a reminder goes


async def test_a_reminder_needs_no_more_than_a_channel_to_write_in(db):
    it = Interaction(db)
    await create(db, it, channel=Channel(60))
    [reminder] = await R.list_reminders(db, 1)
    assert reminder["channel_id"] == 60 and "in <#60>" in it.answers[0]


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
