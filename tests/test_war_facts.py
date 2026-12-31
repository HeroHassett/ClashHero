"""What each member did in a period's wars, as far as a clan's requirements need it."""

from datetime import timedelta

import pytest
from test_war import NOW, add_attack, add_member, add_war, in_clan

from clashhero.repos.war_facts import ClanWars, Missed, WarFacts, war_facts

CLAN, OTHER = "#C", "#D"
SINCE, UNTIL = NOW - timedelta(days=20), NOW + timedelta(days=8)


async def _war(db, *us, them=(15, 15), clan=CLAN, ended=True, seen=True, **kw):
    """A war with our players (tag, Town Hall) against bases #X1, #X2, ... of these Town Halls."""
    war = await add_war(db, clan, state="warEnded" if ended else "inWar", **kw)
    for n, (tag, th) in enumerate(us, 1):
        await add_member(db, war, tag, tag[1:], th, n)
    for n, th in enumerate(them, 1):
        await add_member(db, war, f"#X{n}", f"X{n}", th, n, opp=True)
    if not seen:  # the war log counted more attacks of ours than the bot saw
        await db.execute("UPDATE wars SET clan_attacks = 99 WHERE id = ?", (war,))
    return war


async def _facts(db, *clans, **kw):
    return await war_facts(db, clans or (CLAN,), since=SINCE, until=UNTIL, **kw)


def attacks(missed):
    return sum(m.attacks for m in missed)


async def test_wars_and_missed_attacks_are_counted_per_clan_and_player(db):
    for days in (3, 1):
        war = await _war(db, ("#A", 15), ("#B", 15), days_ago=days)
        await add_attack(db, war, 1, "#A", "#X1", 3, 100, 15, 15)
    war = await _war(db, ("#A", 15), clan=OTHER)
    facts, fought = await _facts(db, CLAN, OTHER)
    a, b, away = facts[CLAN, "#A"], facts[CLAN, "#B"], facts[OTHER, "#A"]
    assert (a.wars, a.played, [m.attacks for m in a.missed]) == (2, 2, [1, 1])
    assert (b.wars, b.played, [m.attacks for m in b.missed]) == (2, 0, [2, 2])
    assert (away.wars, attacks(away.missed)) == (1, 2)
    starts = {clan: wars.starts for clan, wars in fought.items()}
    assert [len(starts[c]) for c in (CLAN, OTHER)] == [2, 1] and starts[CLAN] == sorted(starts[CLAN])


async def test_missed_attacks_say_in_which_war(db):
    """The first thing somebody asks who is told that they missed too many."""
    for days, opponent in ((3, "Owls"), (9, "Eagles")):
        await _war(db, ("#A", 15), days_ago=days, opp=opponent)
    facts, _ = await _facts(db)
    ended = [r["end_time"] for r in await db.fetchall("SELECT end_time FROM wars ORDER BY end_time")]
    assert facts[CLAN, "#A"].missed == [Missed(ended[0], "Eagles", 2), Missed(ended[1], "Owls", 2)]


async def test_how_many_places_the_wars_had(db):
    for days, (size, kind) in enumerate(((15, "random"), (10, "random"), (30, "friendly"), (15, "cwl")), 1):
        war = await _war(db, ("#A", 15), war_type=kind, days_ago=days, season="2026-12", rnd=1)
        await db.execute("UPDATE wars SET team_size = ? WHERE id = ?", (size, war))
    _, fought = await _facts(db, cwl_seasons=("2026-12",))
    assert (len(fought[CLAN].starts), fought[CLAN].places, fought[CLAN].rounds) == (2, 25, 1)


async def test_only_what_began_in_the_period_counts(db):
    await _war(db, ("#A", 15), days_ago=21)
    await _war(db, ("#A", 15), days_ago=20)  # its preparation began with the period
    await _war(db, ("#A", 15), days_ago=-8)  # with the next one
    facts, fought = await _facts(db)
    assert facts[CLAN, "#A"].wars == 1 and len(fought[CLAN].starts) == 1


async def test_a_friendly_war_and_one_in_preparation_dont_count(db):
    await _war(db, ("#A", 15), war_type="friendly")
    war = await _war(db, ("#A", 15), ended=False, days_ago=0)
    await db.execute("UPDATE wars SET state = 'preparation' WHERE id = ?", (war,))
    assert await _facts(db) == ({}, {CLAN: ClanWars()})


async def test_a_running_war_counts_but_nothing_in_it_is_missed_yet(db):
    await _war(db, ("#A", 15), ended=False)
    await _war(db, ("#A", 15), ended=False, war_type="cwl", per=1, season="2026-12", rnd=1, days_ago=2)
    facts, fought = await _facts(db, cwl_seasons=("2026-12",))
    a = facts[CLAN, "#A"]
    assert (a.wars, a.played, a.missed, a.cwl_missed, fought[CLAN].rounds) == (1, 0, [], [], 0)


async def test_attacks_the_bot_may_not_have_seen_arent_missed(db):
    war = await _war(db, ("#A", 15), ("#B", 15), seen=False)
    for order, base in enumerate(("#X1", "#X2"), 1):
        await add_attack(db, war, order, "#A", base, 3, 100, 15, 15)
    facts, _ = await _facts(db)
    a, b = facts[CLAN, "#A"], facts[CLAN, "#B"]
    assert a.missed == []
    assert [(m.attacks, m.seen) for m in b.missed] == [(2, False)] and b.played == 1  # they may have


async def test_a_war_with_one_attack_each_has_one_to_miss(db):
    await _war(db, ("#A", 15), per=1)
    assert attacks((await _facts(db))[0][CLAN, "#A"].missed) == 1


async def test_cwl_counts_whole_and_apart_from_regular_wars(db):
    """By its month: a round prepared after the period belongs to it, an earlier CWL doesn't."""
    await _war(db, ("#A", 15), war_type="cwl", per=1, season="2026-12", rnd=1, days_ago=1)
    await _war(db, ("#A", 15), war_type="cwl", per=1, season="2026-12", rnd=2, days_ago=-9)
    await _war(db, ("#A", 15), war_type="cwl", per=1, season="2026-11", rnd=7, days_ago=2)
    facts, fought = await _facts(db, cwl_seasons=("2026-12",))
    a = facts[CLAN, "#A"]
    assert (a.wars, a.missed, a.cwl_rounds, attacks(a.cwl_missed)) == (0, [], 2, 2)
    assert (fought[CLAN].starts, fought[CLAN].rounds) == ([], 2)
    assert (await _facts(db))[0] == {}


async def test_the_three_star_rate_leaves_out_attacks_on_bases_already_at_three_stars(db):
    war = await _war(db, ("#A", 15), ("#B", 15), them=(15, 16))
    await add_attack(db, war, 1, "#A", "#X1", 3, 100, 15, 15)
    await add_attack(db, war, 2, "#B", "#X2", 2, 80, 15, 16)
    await add_attack(db, war, 3, "#A", "#X2", 3, 100, 15, 16)  # cleans up: it counts
    await add_attack(db, war, 4, "#B", "#X1", 0, 10, 15, 15)  # everything is cleared: for loot
    facts, _ = await _facts(db)
    a, b = facts[CLAN, "#A"], facts[CLAN, "#B"]
    assert (a.hits.attacks, a.hits.triples, a.hits.buckets) == (
        2,
        2,
        {"up": [1, 1], "even": [1, 1], "down": [0, 0]},
    )
    assert (b.hits.attacks, b.hits.triples) == (1, 0)
    assert a.loot == b.loot == []


async def test_a_hit_on_a_cleared_base_counts_while_a_base_in_reach_was_open(db):
    """In reach: at the attacker's Town Hall or lower."""
    war = await _war(db, ("#A", 15), ("#B", 16), them=(15, 16))
    await add_attack(db, war, 1, "#A", "#X1", 3, 100, 15, 15)
    await add_attack(db, war, 2, "#A", "#X1", 1, 40, 15, 15)  # only a higher one was left for them
    await add_attack(db, war, 3, "#B", "#X1", 1, 40, 16, 15)
    facts, _ = await _facts(db)
    assert facts[CLAN, "#A"].loot == []
    [hit] = facts[CLAN, "#B"].loot
    assert (hit["defender_tag"], hit["opponent_name"], hit["war_id"]) == ("#X1", "Opp", war)


async def test_a_base_they_attacked_before_isnt_open_to_them(db):
    """The game lets nobody attack a base twice in a war. Whoever left the last one at two stars has nowhere
    to go with their other attack but to a cleared one. For a clanmate it's open."""
    war = await _war(db, ("#A", 15), ("#B", 15), ("#E", 15), them=(15, 15), ended=False)
    at = [NOW - timedelta(hours=n) for n in range(5)]
    await add_attack(db, war, 1, "#B", "#X2", 3, 100, 15, 15, seen=at[4])
    await add_attack(db, war, 2, "#A", "#X1", 2, 90, 15, 15, seen=at[3])
    await add_attack(db, war, 3, "#A", "#X2", 1, 10, 15, 15, seen=at[2])
    await add_attack(db, war, 4, "#E", "#X2", 1, 10, 15, 15, seen=at[1])
    facts, _ = await _facts(db)
    assert [len(facts[CLAN, tag].loot) for tag in ("#A", "#E")] == [0, 1]


@pytest.mark.parametrize(("minutes", "loot"), [(-6, 1), (-4, 0), (0, 0), (4, 0), (6, 1)])
async def test_a_base_that_a_clanmate_may_have_been_attacking_wasnt_open(db, minutes, loot):
    """The game lets nobody attack it at the same time. #X2, the last one, has two stars before and after."""
    war = await _war(db, ("#A", 15), ("#B", 15), ("#E", 15), them=(15, 15), ended=False)
    await add_attack(db, war, 1, "#B", "#X1", 3, 100, 15, 15, seen=NOW - timedelta(hours=9))
    await add_attack(db, war, 2, "#B", "#X2", 2, 80, 15, 15, seen=NOW - timedelta(hours=8))
    mate, hit = (3, 4) if minutes < 0 else (4, 3)
    await add_attack(db, war, mate, "#E", "#X2", 2, 90, 15, 15, seen=NOW + timedelta(minutes=minutes))
    await add_attack(db, war, hit, "#A", "#X1", 1, 10, 15, 15)
    facts, _ = await _facts(db)
    assert len(facts[CLAN, "#A"].loot) == loot


async def test_the_base_they_take_themselves_a_moment_later_was_open(db):
    """First a cleared one for loot, then the last open one."""
    war = await _war(db, ("#A", 15), ("#B", 15), them=(15, 15), ended=False)
    await add_attack(db, war, 1, "#B", "#X1", 3, 100, 15, 15, seen=NOW - timedelta(hours=9))
    await add_attack(db, war, 2, "#A", "#X1", 1, 4, 15, 15)
    await add_attack(db, war, 3, "#A", "#X2", 3, 100, 15, 15, seen=NOW + timedelta(minutes=2))
    facts, _ = await _facts(db)
    assert [a["attack_order"] for a in facts[CLAN, "#A"].loot] == [2]


async def test_a_repeated_cwl_attack_is_one_on_a_base_with_a_clanmates_star(db):
    war = await _war(
        db,
        ("#A", 15),
        ("#B", 15),
        ("#E", 15),
        them=(15, 15, 15),
        war_type="cwl",
        per=1,
        season="2026-12",
        rnd=1,
    )
    await add_attack(db, war, 1, "#A", "#X1", 0, 30, 15, 15)
    await add_attack(db, war, 2, "#B", "#X1", 1, 60, 15, 15)  # after no star: fine
    await add_attack(db, war, 3, "#E", "#X1", 3, 100, 15, 15)
    facts, _ = await _facts(db, cwl_seasons=("2026-12",))
    assert [len(facts[CLAN, t].repeats) for t in ("#A", "#B", "#E")] == [0, 0, 1]
    assert facts[CLAN, "#E"].loot == []


async def test_cleaning_up_in_a_regular_war_is_neither_for_loot_nor_a_repeat(db):
    war = await _war(db, ("#A", 15), ("#B", 15))
    await add_attack(db, war, 1, "#A", "#X1", 2, 80, 15, 15)
    await add_attack(db, war, 2, "#B", "#X1", 3, 100, 15, 15)
    b = (await _facts(db))[0][CLAN, "#B"]
    assert (b.loot, b.repeats, b.hits.triples) == ([], [], 1)


async def test_an_attack_on_a_cleared_base_in_cwl_is_a_repeat_and_not_for_loot(db):
    war = await _war(db, ("#A", 15), ("#B", 15), war_type="cwl", per=1, season="2026-12", rnd=1)
    for order, tag in enumerate(("#A", "#B"), 1):
        await add_attack(db, war, order, tag, "#X1", 3, 100, 15, 15)  # and #X2 stays open
    b = (await _facts(db, cwl_seasons=("2026-12",)))[0][CLAN, "#B"]
    assert (len(b.repeats), b.loot) == (1, [])


async def test_who_missed_attacks_after_leaving_the_clan_is_marked(db):
    war = await _war(db, ("#A", 15), ("#B", 15), days_ago=3)
    ended = NOW - timedelta(days=1)
    left = (CLAN, "#B", "leave", (ended - timedelta(hours=5)).isoformat())
    await db.execute("UPDATE wars SET end_time = ? WHERE id = ?", (ended.isoformat(), war))
    await db.execute("INSERT INTO guild_clans (guild_id, clan_tag) VALUES (1, ?)", (CLAN,))
    await db.execute(
        "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'C', ?)", (CLAN, NOW.isoformat())
    )
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, ?, ?, ?)",
        left,
    )
    await in_clan(db, ("#A", "A"))
    facts, _ = await _facts(db)
    found = [(m.attacks, m.left) for t in ("#A", "#B") for m in facts[CLAN, t].missed]
    assert found == [(2, False), (2, True)]


async def test_two_linked_clans_against_each_other_are_two_wars(db):
    for clan, us, them in ((CLAN, "#A", "#Z"), (OTHER, "#Z", "#A")):
        war = await add_war(db, clan)
        await add_member(db, war, us, "us", 15, 1)
        await add_member(db, war, them, "them", 15, 1, opp=True)
        await add_attack(db, war, 1, "#A", "#Z", 3, 100, 15, 15, opp=clan == OTHER)
    facts, _ = await _facts(db, CLAN, OTHER)
    assert set(facts) == {(CLAN, "#A"), (OTHER, "#Z")}
    assert (attacks(facts[CLAN, "#A"].missed), attacks(facts[OTHER, "#Z"].missed)) == (1, 2)


async def test_no_clans_and_no_wars_have_no_facts(db):
    assert await war_facts(db, (), since=SINCE, until=UNTIL) == ({}, {})
    assert await _facts(db) == ({}, {CLAN: ClanWars()})
    assert WarFacts().hits.triple_rate == 0
