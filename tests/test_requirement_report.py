"""Who a clan's report names, and for what."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from clashhero.repos import requirements as repo
from clashhero.repos.requirement_facts import Facts, Member
from clashhero.repos.requirement_report import make, public, read
from clashhero.repos.requirement_rules import clean
from clashhero.repos.requirements import Setup, Skip
from clashhero.repos.war_facts import ClanWars, Missed, WarFacts
from clashhero.utils.seasons import season_by_id

RAVENS = "#2PP"
SEASON = season_by_id("2026-12-28")
CLIENT = None  # nobody's heroes are asked for
DURING, AFTER = datetime(2027, 1, 13, 12, tzinfo=UTC), datetime(2027, 1, 28, 12, tzinfo=UTC)
ALL = frozenset({"season", "wars", "raids", "games", "cwl"})
NEW = {"new": True, "joined": DURING - timedelta(days=3)}


def report(rules, *members, over=False, skips=()):
    facts = Facts(
        RAVENS,
        (RAVENS,),
        SEASON,
        AFTER if over else DURING,
        members,
        SEASON.start - timedelta(days=90),
        SEASON,
        ("2027-01",),
        frozenset() if over else ALL,
        ClanWars(),
    )
    return make(Setup(1, RAVENS, clean(rules)), {s.player_tag: s for s in skips}, facts)


def member(name, **kw):
    given = {"town_hall": 17, "best_league": "Legend League I", "heroes": {}, "games_whole": True}
    return Member(f"#{name.upper()}", name, **{**given, "war_chances": 9, "raid_chances": 4, **kw})


def missed(n):
    return {RAVENS: WarFacts(missed=[Missed(None, "Owls", n)])}


def names(people):
    return [(p.member.name, [x.rule for x in p.findings]) for p in people]


# ------------------------------------------------------------------ the rules to join


def test_only_new_members_are_held_to_the_rules_to_join():
    got = report({"town_hall": 18, "league": "Legend League I"}, member("Alice", **NEW), member("Bob"))
    assert names(got.new) == [("Alice", ["town_hall"])]
    assert got.below == () and got.elders == ()


def test_whoever_was_here_before_is_listed_apart():
    """They don't stand out, but leaders want to see who doesn't meet what's asked of new members."""
    rules, here = {"town_hall": 18, "heroes": 0, "keep": ["heroes"]}, {"clan_tag": RAVENS}
    short = {"Archer Queen": (80, 90)}
    got = report(
        rules,
        member("Alice", **here),
        member("Bob", heroes=short, town_hall=18, **here),
        member("Cara", heroes=short, **here),
        member("Dan", **here, **NEW),
        member("Eve", clan_tag="#OWLS"),  # has left since
        member("Finn", **here),
        member("Gus", town_hall=18, **here),
        skips=[Skip("#FINN", "join", None, DURING)],
    )
    assert names(got.older) == [("Alice", ["town_hall"]), ("Cara", ["town_hall"])]
    assert names(got.below) == [("Bob", ["heroes"]), ("Cara", ["heroes"])]  # what everybody is held to
    assert names(got.new) == [("Dan", ["town_hall"])]
    assert [(m.name, skip.what) for m, skip in got.excused] == [("Finn", "join")]
    alone = report({"town_hall": 18}, member("Alice", **here))
    assert names(alone.older) == [("Alice", ["town_hall"])] and not alone.broken and not alone.named


def test_whoever_was_here_before_may_turn_out_to_be_below_the_league():
    """Until the bot knows the leagues of the last four weeks, it says so of them, too."""
    unsure = {"clan_tag": RAVENS, "best_league": "Dragon League 28", "league_unsure": True}
    got = report(
        {"town_hall": 18, "league": "Legend League I"},
        member("Alice", **unsure),
        member("Bob", town_hall=18, **unsure),
        member("Cara", **{**unsure, "clan_tag": "#OWLS"}),  # has left since
        member("Dan", **unsure),
        member("Eve", **{**unsure, "best_league": "Legend League I"}, town_hall=18),
        member("Finn", town_hall=18, **unsure),
        skips=[Skip(tag, "join", None, DURING) for tag in ("#DAN", "#FINN")],
    )
    assert names(got.older) == [("Alice", ["town_hall"])]
    assert {key: names(people) for key, people in got.unknown.items()} == {
        ("league", "weeks"): [("Alice", ["league"]), ("Bob", ["league"])]
    }
    assert [(m.name, skip.what) for m, skip in got.excused] == [("Dan", "join"), ("Finn", "join")]


def test_new_members_the_leaders_gave_a_role_stand_apart():
    got = report({"town_hall": 18}, member("Alice", elder=True, **NEW), member("Bob", **NEW))
    assert names(got.new) == [("Bob", ["town_hall"])] and names(got.elders) == [("Alice", ["town_hall"])]


def test_what_every_member_has_to_keep_to():
    rules = {"town_hall": 18, "heroes": 0, "keep": ["town_hall"]}
    short = {"Archer Queen": (80, 90)}
    got = report(rules, member("Alice", heroes=short, **NEW), member("Bob", heroes=short))
    assert names(got.new) == [("Alice", ["town_hall", "heroes"])]  # once, with everything
    assert names(got.below) == [("Bob", ["town_hall"])]


def test_an_account_that_wasnt_read_yet():
    got = report(
        {"town_hall": 17, "heroes": 0}, member("Alice", heroes=None, **NEW), member("Bob", heroes=None)
    )
    assert got.new == ()
    assert [(rule, why, names(people)) for (rule, why), people in got.unknown.items()] == [
        ("heroes", "unread", [("Alice", ["heroes"])])
    ]


# ------------------------------------------------------------------ limits and minimums


def test_whoever_is_furthest_over_a_limit_comes_first():
    rules = {"war_missed": 4, "away": 10, "strikes": 3}
    got = report(
        rules,
        member("Alice", wars=missed(4), last_seen=DURING),
        member("Bob", last_seen=DURING - timedelta(days=30)),
        member("Cara", wars=missed(6), last_seen=DURING, strikes=3),
        member("Dan", last_seen=DURING, banned=True),
        member("Eve", wars=missed(3), last_seen=DURING),
    )
    assert names(got.limits) == [
        ("Dan", ["ban"]),
        ("Bob", ["away"]),
        ("Cara", ["war_missed", "strikes"]),
        ("Alice", ["war_missed"]),
    ]


def test_minimums_while_the_season_runs():
    rules = {"donations": 100, "points": 10}
    got = report(
        rules, member("Alice", donated=5, points=10), member("Bob", donated=0), member("Cara", donated=200)
    )
    assert got.minimums == {}
    assert names(got.open["donations"]) == [("Bob", ["donations"]), ("Alice", ["donations"])]
    assert names(got.open["points"]) == [("Bob", ["points"]), ("Cara", ["points"])]
    assert got.met == {"donations": 1, "points": 1}
    assert report(rules, member("Alice")).judged_by("donations")  # how she stands is known: not there yet


def test_minimums_after_the_season():
    late = {"joined": SEASON.start + timedelta(days=20)}
    got = report(
        {"donations": 100, "wars": 4},
        member("Alice", donated=50),
        member("Bob", donated=20),
        member("Cara", donated=0, **late),
        member("Dan", donated=100),
        over=True,
    )
    assert names(got.minimums["donations"]) == [("Bob", ["donations"]), ("Alice", ["donations"])]
    assert "wars" not in got.minimums
    assert {(rule, why): [p.member.name for p in people] for (rule, why), people in got.unknown.items()} == {
        ("donations", "late"): ["Cara"],
        ("wars", "late"): ["Cara"],
        ("wars", "picked"): ["Alice", "Bob", "Dan"],
    }
    assert got.met == {"donations": 1}


def test_minimums_come_in_the_order_of_the_forms():
    """Whoever is first by name may lack only the last one."""
    raided = member("Alice", raids={"January 1": 6, "January 8": 6, "January 15": 6})
    got = report({"raids": 3, "donations": 100}, raided, member("Bob"), over=True)
    assert [(rule, names(people)[0][0]) for rule, people in got.minimums.items()] == [
        ("raids", "Bob"),
        ("donations", "Alice"),
    ]


def test_rates_are_sorted_by_the_share():
    hits = lambda n, t: {RAVENS: _hits(n, t)}  # noqa: E731
    got = report(
        {"war_rate": 60}, member("Alice", wars=hits(10, 5)), member("Bob", wars=hits(6, 2)), over=True
    )
    assert [p.member.name for p in got.minimums["war_rate"]] == ["Bob", "Alice"]


def _hits(attacks, triples):
    facts = WarFacts()
    facts.hits.buckets = {"up": [0, 0], "even": [attacks, triples], "down": [0, 0]}
    return facts


def test_who_isnt_ready_for_cwl_yet():
    got = report(
        {"cwl_wars": 1}, member("Alice", first_cwl_after=0), member("Bob", first_cwl_after=1), member("Cara")
    )
    assert names(got.cwl) == [("Alice", ["cwl_wars"])] and got.broken
    assert got.named == {("cwl", "#ALICE", "cwl_wars")}


# ------------------------------------------------------------------ excused


def test_whoever_is_left_out_is_only_named_at_the_end():
    skips = [Skip("#ALICE", "all", None, DURING)]
    got = report({"town_hall": 18, "war_missed": 1}, member("Alice", wars=missed(5), **NEW), skips=skips)
    assert (got.new, got.limits, got.judged) == ((), (), 0)
    assert [(m.name, s.what) for m, s in got.excused] == [("Alice", "all")]


def test_whoever_is_fine_with_the_leaders_still_has_to_keep_to_the_other_rules():
    rules = {"town_hall": 18, "keep": ["town_hall"], "war_missed": 1}
    people = (member("Alice", wars=missed(5), **NEW), member("Bob"))
    skips = [Skip("#ALICE", "join", None, DURING), Skip("#BOB", "join", None, DURING)]
    got = report(rules, *people, skips=skips)
    assert (got.new, got.below) == ((), ()) and names(got.limits) == [("Alice", ["war_missed"])]
    assert [m.name for m, _ in got.excused] == ["Alice", "Bob"]
    # They left for months, and joined again.
    old = [Skip("#ALICE", "join", None, DURING - timedelta(days=90))]
    got = report(rules, people[0], skips=old)
    assert names(got.new) == [("Alice", ["town_hall"])] and got.excused == ()


def test_being_fine_with_them_is_only_said_where_it_changes_something():
    skips = [Skip("#ALICE", "join", None, DURING)]
    for rules, kw in (({"town_hall": 17}, NEW), ({"town_hall": 17, "keep": ["town_hall"]}, {})):
        assert report(rules, member("Alice", **kw), skips=skips).excused == ()
    # Without it she'd be among those the bot can't tell yet.
    got = report({"heroes": 0}, member("Alice", heroes=None, **NEW), skips=skips)
    assert [m.name for m, _ in got.excused] == ["Alice"] and got.unknown == {}


# ------------------------------------------------------------------ for everybody


def test_the_public_version_has_no_strikes_bans_or_doubts():
    rules = {"town_hall": 18, "war_missed": 1, "strikes": 1, "heroes": 0, "keep": ["heroes"]}
    got = report(
        rules,
        member("Alice", strikes=2, wars=missed(1)),
        member("Bob", strikes=2),
        member("Cara", banned=True),
        member("Dan", heroes=None),
        member("Eve", elder=True, **NEW),
        skips=[Skip("#FINN", "all", None, DURING)],
    )
    shown = public(replace(got, older=got.limits))
    assert names(shown.limits) == [("Alice", ["war_missed"])]
    assert (shown.unknown, shown.excused, shown.elders, shown.older) == ({}, (), (), ())
    assert shown.judged == got.judged == 5


def test_the_public_version_keeps_quiet_only_if_nothing_is_left_of_it():
    rules = {"war_missed": 1, "strikes": 1}
    for wars, hushed in ((missed(1), False), ({}, True)):
        got = report(rules, member("Alice", strikes=2), member("Bob", wars=wars))
        assert got.broken and public(got).hushed == hushed


def test_whether_the_same_people_are_named_for_the_same_things():
    """What a leader saw is what's posted, though numbers change by the minute."""
    rules, over = {"war_missed": 1, "donations": 100}, {"over": True}
    before = report(rules, member("Alice", wars=missed(1)), member("Bob"), **over)
    assert before.named == {
        ("limits", "#ALICE", "war_missed"),
        ("few donations", "#ALICE", "donations"),
        ("few donations", "#BOB", "donations"),
    }
    same = report(rules, member("Alice", wars=missed(2)), member("Bob", donated=9), **over)
    assert before.named == same.named
    met = report(rules, member("Alice", wars=missed(1)), member("Bob", donated=100), **over)
    assert before.named != met.named
    other = report(rules, member("Alice"), member("Bob", wars=missed(1)), **over)
    assert before.named != other.named
    running = report(rules, member("Alice"), member("Bob"))
    assert running.named == set()  # who isn't there yet is only counted


async def test_reading_a_clans_report(db):
    """Whoever was left out for a season is in its report, whenever it's read."""
    await db.execute(
        "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (1, ?, '2026-11-01')", (RAVENS,)
    )
    for n, name in enumerate(("Alice", "Bob")):
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, town_hall, updated_at) VALUES (?, ?, ?, 17, ?)",
            (f"#{name.upper()}", name, RAVENS, f"2026-12-0{n + 1}T00:00:00+00:00"),
        )
    await repo.save_rules(db, 1, RAVENS, {"town_hall": 18, "keep": ["town_hall"]}, 7, DURING)
    await repo.skip(db, 1, RAVENS, ["#BOB"], "all", SEASON.end, 7, DURING)
    setup = await repo.get(db, 1, RAVENS)
    for now in (DURING, AFTER):
        got = await read(db, CLIENT, setup, SEASON, now)
        assert (names(got.below), [m.name for m, _ in got.excused]) == ([("Alice", ["town_hall"])], ["Bob"])
    new = await read(db, CLIENT, setup, season_by_id("2027-01-25"), AFTER)
    assert [p.member.name for p in new.below] == ["Alice", "Bob"]


def test_a_clan_without_rules_or_members():
    got = report({}, member("Alice", banned=True))
    assert got.named == set() and got.judged == 1
    assert report({"wars": 4}).named == set()
