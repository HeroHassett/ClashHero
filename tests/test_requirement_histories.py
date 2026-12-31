"""Histories that are easy to judge wrongly: members who come and go or play for sister clans, and clans that
the bot didn't follow all the time."""

from datetime import timedelta

from test_requirement_facts import (
    AFTER,
    CROWS,
    NOW,
    RAVENS,
    SEASON,
    SERVER,
    at,
    facts,
    member,
    one,
    present,
    raid,
)
from test_requirement_facts import clans as clans  # the fixture
from test_war import add_attack, add_member, add_war

from clashhero.repos.cwl_lookups import SeasonElsewhere, save
from clashhero.repos.requirement_facts import arrivals, load
from clashhero.repos.requirement_rules import State, judge
from clashhero.utils.seasons import season_by_id


async def link(db, clan, when, server=SERVER):
    """A server's clan, added (again) then."""
    await db.execute(
        "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (?, ?, ?) "
        "ON CONFLICT DO UPDATE SET added_at = excluded.added_at",
        (server, clan, f"{when:%Y-%m-%d %H:%M:%S}"),
    )


async def war(db, clan, start, *lineup, **kw):
    """A war prepared then, over 47 hours later, in which nobody attacked."""
    war_id = await add_war(db, clan, opp=f"{start:%b %d}", **kw)
    await db.execute(
        "UPDATE wars SET preparation_start = ?, end_time = ? WHERE id = ?",
        (start.isoformat(), (start + timedelta(hours=47)).isoformat(), war_id),
    )
    for place, tag in enumerate(lineup, 1):
        await add_member(db, war_id, tag, tag[1:].title(), 17, place)
    return war_id


# ------------------------------------------------------------------ clans that weren't followed all the time


async def test_a_clan_linked_again_counts_from_then_for_everybody(clans):
    """Whoever joined before it was off the server isn't held to more than whoever was always there."""
    await member(clans, "#ALICE")
    await member(clans, "#BOB", (RAVENS, "join", at(12, 29)))
    await member(clans, "#CARA", (RAVENS, "leave", at(1, 2)), (RAVENS, "join", at(1, 18, 5)))
    await link(clans, RAVENS, at(1, 11, 5))
    got = await present(clans, now=AFTER)
    assert {tag: m.counted for tag, m in got.items()} == {"#ALICE": 0.5, "#BOB": 0.5, "#CARA": 0.25}


async def test_games_that_a_clan_wasnt_followed_through_arent_whole(clans):
    await member(clans, "#ALICE")
    await member(clans, "#BOB", (RAVENS, "join", at(1, 10)))
    await link(clans, RAVENS, at(1, 25))
    assert [m.games_whole for m in (await present(clans, now=AFTER)).values()] == [False, False]


async def test_nobody_could_have_been_in_what_began_before_the_clan_was_linked(clans):
    """The raid log and the war that is on tell of it, but not who was in the clan by then. Alice was."""
    await link(clans, RAVENS, at(1, 10))
    await member(clans, "#ALICE")
    await member(clans, "#BOB")
    await member(clans, "#CARA", (RAVENS, "join", at(1, 13)))
    await raid(clans, at(1, 8, 7), {"#ALICE": 6})
    await raid(clans, at(1, 15, 7), {})
    for day in (9, 12, 15):
        await war(clans, RAVENS, at(1, day), *["#ALICE"] * (day == 9))
    got = await present(clans)
    assert {tag: (m.war_chances, m.raid_chances) for tag, m in got.items()} == {
        "#ALICE": (2, 2),
        "#BOB": (2, 1),
        "#CARA": (1, 1),
    }


async def test_nobody_knows_the_wars_of_whoever_was_in_a_sister_clan_before_the_bot(clans):
    """Alice moved from the Crows, and nobody saw her join those."""
    await member(clans, "#ALICE", (CROWS, "leave", at(1, 5)), (RAVENS, "join", at(1, 5)))
    seen = [(CROWS, "join", at(1, 2)), (CROWS, "leave", at(1, 5)), (RAVENS, "join", at(1, 5))]
    await member(clans, "#BOB", *seen)
    await war(clans, CROWS, at(1, 3), "#ALICE", "#BOB")
    assert [(await one(clans, tag)).first_cwl_after for tag in ("#ALICE", "#BOB")] == [None, 1]


async def test_a_cwl_from_before_the_bot_that_was_looked_up_was_their_first(clans):
    """For a suggested lineup: it found that Alice, who is back, played one here, and Bob for the Crows."""
    played = {"#ALICE": RAVENS, "#BOB": CROWS, "#CARA": "#OWLS", "#DAN": None}  # and nothing about Dan
    for tag, clan in played.items():
        await member(clans, tag, (RAVENS, "join", at(1, 19)))
        rounds = ((3, 100.0, 17, 17), None) if clan else ()
        await save(clans, [SeasonElsewhere(tag, "2026-10", clan, rounds=rounds)], NOW)
    assert [(await one(clans, tag)).first_cwl_after for tag in played] == [None, None, 0, 0]


async def test_nobody_knows_the_wars_of_whoever_came_while_the_clan_was_off_the_server(clans):
    """Alice came before that, Bob meanwhile. The Crows were followed all along, for another server."""
    await member(clans, "#ALICE", (RAVENS, "join", at(12, 1)))
    await member(clans, "#BOB", (RAVENS, "join", at(1, 10, 13)))
    await clans.execute("UPDATE clan_membership_events SET last_read = ?", (at(12, 20).isoformat(),))
    await member(clans, "#CARA", (RAVENS, "join", at(1, 12)))
    await member(clans, "#DAN", (CROWS, "join", at(12, 1)), clan=CROWS)
    for clan in (RAVENS, CROWS):
        await link(clans, clan, at(1, 10))
    await link(clans, CROWS, at(11, 1), server=2)
    got = [await one(clans, tag) for tag in ("#ALICE", "#BOB", "#CARA")] + [
        await one(clans, "#DAN", clan=CROWS)
    ]
    assert [m.first_cwl_after for m in got] == [None, None, 0, 0]


# ------------------------------------------------------------------ the clan they're in now


async def test_the_role_in_another_clan_isnt_the_one_here(clans):
    """Alice went to the Crows after the season and leads them."""
    moves = [(RAVENS, "join", at(1, 5)), (RAVENS, "leave", at(1, 26)), (CROWS, "join", at(1, 26))]
    await member(clans, "#ALICE", *moves, clan=CROWS, role="leader")
    await member(clans, "#BOB", (RAVENS, "join", at(1, 5)), role="admin")
    got = await present(clans, now=AFTER)
    assert {tag: (m.new, m.elder) for tag, m in got.items()} == {
        "#ALICE": (True, False),
        "#BOB": (True, True),
    }


# ------------------------------------------------------------------ members who come and go


async def test_whoever_leaves_ten_times_a_day_for_a_donation_is_there_all_the_time(clans):
    hops = [
        (RAVENS, kind, at(1, day, 2 * hour, minute))
        for day in (5, 6, 7)
        for hour in range(10)
        for kind, minute in (("leave", 0), ("join", 40))
    ]
    await member(clans, "#ALICE", *hops)
    await member(clans, "#BOB", (RAVENS, "join", at(1, 4, 5)), *hops)
    for day in (2, 6, 9):
        await war(clans, RAVENS, at(1, day, 2, 20))  # while they were out
    alice, bob = (await present(clans, now=AFTER)).values()
    assert (alice.joined, alice.new, alice.counted, alice.war_chances) == (None, False, 1, 3)
    assert (bob.joined, bob.new, bob.counted, bob.war_chances) == (at(1, 4, 5), True, 0.75, 2)
    assert alice.last_join == bob.last_join == at(1, 7, 18, 40)


async def test_whoever_joins_ten_times_a_day_arrived_once(clans):
    """With the last join, and as a member since the first."""
    hops = [
        (RAVENS, kind, at(1, 19, 2 * hour, minute))
        for hour in range(10)
        for kind, minute in (("join", 0), ("leave", 40))
    ]
    await member(clans, "#ALICE", *hops, (RAVENS, "join", at(1, 19, 23)))
    await member(clans, "#BOB", *hops, clan=None)
    [alice] = await arrivals(clans, None, SERVER, RAVENS, at(1, 19, 0), NOW, NOW)
    assert (alice.tag, alice.new) == ("#ALICE", True)
    assert (alice.joined, alice.last_join) == (at(1, 19, 0), at(1, 19, 23))
    assert await arrivals(clans, None, SERVER, RAVENS, at(1, 19, 0), at(1, 19, 23), NOW) == []


async def test_a_look_around_settles_nobody(clans):
    """Alice came for good ten days after hers. Bob stayed for two days the first time, and Cara was there
    for months before."""
    look = [(RAVENS, "join", at(1, 2)), (RAVENS, "leave", at(1, 2, 13))]
    back = (RAVENS, "join", at(1, 12))
    await member(clans, "#ALICE", *look, back)
    await member(clans, "#BOB", (RAVENS, "join", at(1, 2)), (RAVENS, "leave", at(1, 4)), back)
    await member(clans, "#CARA", (RAVENS, "leave", at(12, 10)), *look, back)
    for day in (3, 7, 14):
        await war(clans, RAVENS, at(1, day))
    for day in (1, 8, 15):
        await raid(clans, at(1, day, 7), {})
    got = await present(clans, now=AFTER)
    assert {tag: (m.joined, m.settled, m.war_chances, m.raid_chances) for tag, m in got.items()} == {
        "#ALICE": (at(1, 2), at(1, 12), 1, 1),
        "#BOB": (at(1, 2), at(1, 2), 3, 2),
        "#CARA": (None, None, 3, 3),
    }
    states = {tag: judge({"raids": 2}, m, await facts(clans, now=AFTER))[0] for tag, m in got.items()}
    assert {tag: (x.state, x.why) for tag, x in states.items()} == {
        "#ALICE": (State.UNKNOWN, "late"),
        "#BOB": (State.BROKEN, ""),
        "#CARA": (State.BROKEN, ""),
    }


async def test_whoever_came_for_a_war_is_new_though_the_bot_saw_the_war_first(clans):
    """Alice joined and was in a war at once, before the clan was read again. Bob had been out of it for a
    while when the bot first read it."""
    for tag, last_read in (("#ALICE", at(1, 11, 11)), ("#BOB", at(1, 11, 13))):
        await member(clans, tag, (RAVENS, "join", at(1, 11, 14)))
        await clans.execute(
            "UPDATE clan_membership_events SET last_read = ? WHERE player_tag = ?",
            (last_read.isoformat(), tag),
        )
    for day in (2, 5, 11):
        await war(clans, RAVENS, at(1, day), *["#ALICE", "#BOB"] * (day == 11))
    got = await present(clans)
    assert {tag: (m.new, m.joined, m.war_chances) for tag, m in got.items()} == {
        "#ALICE": (True, at(1, 11, 14), 1),
        "#BOB": (False, None, 3),
    }


async def test_moving_to_a_sister_clan_in_the_middle_of_a_war(clans):
    """Alice couldn't attack for the Crows any more. Bob went back before that war was over."""
    moved = [(CROWS, "leave", at(1, 5)), (RAVENS, "join", at(1, 5))]
    helped = [(RAVENS, "leave", at(1, 6, 8)), (CROWS, "join", at(1, 6, 8))]
    helped += [(CROWS, "leave", at(1, 6, 14)), (RAVENS, "join", at(1, 6, 14))]
    await member(clans, "#ALICE", *moved)
    await member(clans, "#BOB", *moved, *helped)
    await war(clans, CROWS, at(1, 4), "#ALICE", "#BOB")  # until 11:00 on the 6th
    await war(clans, RAVENS, at(1, 5, 11))
    facts = await load(clans, None, SERVER, RAVENS, SEASON, AFTER)
    assert {m.tag: [(x.attacks, x.left) for x in m.wars[CROWS].missed] for m in facts.members} == {
        "#ALICE": [(2, True)],
        "#BOB": [(2, False)],
    }
    assert [(m.counted, m.war_chances) for m in facts.members] == [(1, 1)] * 2  # and none in the Ravens' war
    alice, bob = (judge({"war_missed": 2}, m, facts)[0] for m in facts.members)
    assert (alice.state, alice.why, bob.state) == (State.UNKNOWN, "left", State.BROKEN)


async def test_nobody_misses_attacks_in_a_war_they_had_left_before_the_bot_came(clans):
    """The Crows were added on the 5th, in the middle of a war. Alice and Bob had gone by then, so there's no
    record of that; Bob visited them later. Cara stayed until the war was over."""
    await link(clans, CROWS, at(1, 5))
    away = [(RAVENS, "leave", at(1, 3)), (RAVENS, "join", at(1, 4, 20))]
    visit = [(RAVENS, "leave", at(1, 8)), (CROWS, "join", at(1, 8)), (CROWS, "leave", at(1, 9))]
    await member(clans, "#ALICE", *away)
    await member(clans, "#BOB", *away, *visit, (RAVENS, "join", at(1, 9)))
    await member(
        clans, "#CARA", (RAVENS, "leave", at(1, 3)), (CROWS, "leave", at(1, 7)), (RAVENS, "join", at(1, 7))
    )
    await war(clans, CROWS, at(1, 4), "#ALICE", "#BOB", "#CARA")  # until 11:00 on the 6th
    facts = await load(clans, None, SERVER, RAVENS, SEASON, AFTER)
    found = [judge({"war_missed": 2}, m, facts)[0] for m in facts.members]
    assert [(x.state, x.why) for x in found] == [
        (State.UNKNOWN, "left"),
        (State.UNKNOWN, "left"),
        (State.BROKEN, ""),
    ]


async def test_rounds_for_two_of_the_clans_make_one_cwl(clans):
    """Alice belonged to the Ravens when she helped the Crows out. Bob came to them after that."""
    visit = [(RAVENS, "leave", at(1, 1, 5)), (CROWS, "join", at(1, 1, 5))]
    moved = [(CROWS, "leave", at(1, 5)), (RAVENS, "join", at(1, 5))]
    await member(clans, "#ALICE", *visit, *moved)
    await member(clans, "#BOB", *moved)
    for clan, day in ((CROWS, 1), (RAVENS, 6)):
        cwl = {"war_type": "cwl", "season": "2027-01", "per": 1}
        await war(clans, clan, at(1, day), "#ALICE", "#BOB", rnd=1, **cwl)
        second = await war(clans, clan, at(1, day + 1), "#ALICE", "#BOB", rnd=2, **cwl)
        for order, tag in enumerate(("#CARA", "#ALICE", "#BOB"), 1):
            await add_attack(clans, second, order, tag, "#ENEMY", 1, 60, 17, 17)
        seen = at(1, day + 2).isoformat()
        await clans.execute("UPDATE war_attacks SET seen_at = ? WHERE war_id = ?", (seen, second))
    facts = await load(clans, None, SERVER, RAVENS, SEASON, AFTER)
    rules = {"cwl_missed": 2, "cwl_repeats": 2}
    assert {m.tag: [(x.state, x.value) for x in judge(rules, m, facts)] for m in facts.members} == {
        "#ALICE": [(State.BROKEN, 2), (State.BROKEN, 2)],
        "#BOB": [(State.MET, 1), (State.MET, 1)],
    }


# ------------------------------------------------------------------ wars and accounts of another time


async def test_a_war_belongs_to_the_season_it_was_prepared_in(clans):
    """The first of these ends in the second season, and the other one in the third."""
    await member(clans, "#ALICE")
    for start in (SEASON.start - timedelta(hours=1), SEASON.end - timedelta(hours=1)):
        await war(clans, RAVENS, start, "#ALICE")
    missed = {}
    for season in ("2026-11-30", "2026-12-28", "2027-01-25"):
        alice = await one(clans, "#ALICE", season=season_by_id(season), now=AFTER)
        missed[season] = [x.opponent for w in alice.wars.values() for x in w.missed]
    assert missed == {"2026-11-30": ["Dec 28"], "2026-12-28": ["Jan 25"], "2027-01-25": []}


async def test_a_war_is_judged_by_the_town_hall_of_that_time(clans):
    """At Town Hall 18, which Alice reached later, her second attack would be a loot hit, and both on
    lower bases."""
    await member(clans, "#ALICE", th=18)
    old = await war(clans, RAVENS, at(1, 5))
    await add_member(clans, old, "#ALICE", "Her old name", 17, 1)
    for place, (base, th) in enumerate((("#X", 17), ("#Y", 18)), 1):
        await add_member(clans, old, base, "Enemy", th, place, opp=True)
    for order in (1, 2):
        await add_attack(clans, old, order, "#ALICE", "#X", 3, 100, 17, 17)
    alice = await one(clans, "#ALICE")
    facts = alice.wars[RAVENS]
    assert (alice.name, alice.town_hall, facts.loot) == ("Alice", 18, [])
    assert facts.hits.buckets == {"up": [0, 0], "even": [1, 1], "down": [0, 0]}


# ------------------------------------------------------------------ a clan that two servers have


async def test_each_server_has_its_own_numbers_of_a_clan(clans):
    """Its own other clans, strikes, and time since when it follows the clan."""
    await link(clans, RAVENS, at(1, 11, 5), server=3)
    await member(clans, "#ALICE", (CROWS, "leave", at(1, 4, 5)), (RAVENS, "join", at(1, 4, 5)))
    await war(clans, CROWS, at(1, 1), "#ALICE")
    await clans.execute(
        "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at) "
        "VALUES (3, '#ALICE', 'strike', 5, 'x')"
    )
    both = [await load(clans, None, server, RAVENS, SEASON, AFTER) for server in (SERVER, 3)]
    assert [f.followed for f in both] == [at(11, 1), at(1, 11, 5)]
    assert [(list(m.wars), m.counted, m.strikes) for f in both for m in f.members] == [
        ([CROWS], 1, 0),
        ([], 0.5, 1),
    ]


async def test_what_a_regular_did_for_a_sister_clan_before_the_bot_came_isnt_held_against_them(clans):
    """Nobody knows whether Alice was in the Ravens by then."""
    await link(clans, RAVENS, at(1, 5))
    await member(clans, "#ALICE")
    for day in (1, 8):
        await war(clans, CROWS, at(1, day), "#ALICE")
    alice = await one(clans, "#ALICE")
    assert [x.at for x in alice.wars[CROWS].missed] == [at(1, 10, 11).isoformat()]  # its end
