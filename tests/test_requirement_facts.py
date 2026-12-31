"""What the bot gathers about a clan's members for its requirements: who is new, and who did what."""

import json
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import pytest
from test_war import add_attack, add_member, add_war

from clashhero.repos.ranked_weeks import note_league, save_leagues
from clashhero.repos.requirement_facts import Stay, accounts, arrivals, load, stays, together
from clashhero.utils.seasons import season_by_id

SEASON = season_by_id("2026-12-28")  # until January 25
NOW = datetime(2027, 1, 20, 12, tzinfo=UTC)
AFTER = SEASON.end + timedelta(days=5)  # and everything that began in it is over
RAVENS, CROWS, STRANGERS = "#RAVENS", "#CROWS", "#STRANGE"
SERVER = 1


def at(month, day, hour=12, minute=0):
    return datetime(2027 if month < 6 else 2026, month, day, hour, minute, tzinfo=UTC)


@pytest.fixture
async def clans(db):
    """Two clans of one server, followed since November, and one that belongs to another server."""
    for guild, tag, name in (
        (SERVER, RAVENS, "Ravens"),
        (SERVER, CROWS, "Crows"),
        (2, STRANGERS, "Strangers"),
    ):
        await db.execute(
            "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (?, ?, '2026-11-01 12:00:00')",
            (guild, tag),
        )
        await db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, ?)", (tag, name, NOW.isoformat())
        )
    return db


async def member(db, tag, *moves, clan=RAVENS, th=17, league="Legend League II", seen=None, role="member"):
    """A player who is in a clan now, with the joins and leaves the bot saw: (clan, kind, when)."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, league, clan_tag, clan_role, last_seen, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'x')",
        (tag, tag[1:].title(), th, league, clan, role, seen and seen.isoformat()),
    )
    for where, kind, when in moves:
        await db.execute(
            "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
            "VALUES (?, ?, ?, ?)",
            (where, tag, kind, when.isoformat()),
        )


async def facts(db, now=NOW, season=SEASON, client=None, clan=RAVENS):
    return await load(db, client, SERVER, clan, season, now)


async def one(db, tag, **kw):
    [found] = [m for m in (await facts(db, **kw)).members if m.tag == tag]
    return found


# ------------------------------------------------------------------ when somebody was in a clan


def test_a_stay_lasts_from_a_join_to_the_next_leave():
    moves = [(at(1, 2), True), (at(1, 5), False), (at(1, 9), True)]
    assert stays(moves, True, SEASON.start, NOW) == [Stay(at(1, 2), at(1, 5)), Stay(at(1, 9), NOW)]


def test_whoever_left_first_or_never_moved_was_there_all_along():
    assert stays([(at(1, 5), False)], False, SEASON.start, NOW) == [Stay(SEASON.start, at(1, 5))]
    assert stays([], True, SEASON.start, NOW) == [Stay(SEASON.start, NOW)]
    assert stays([], False, SEASON.start, NOW) == []
    assert stays([(at(1, 5), False)], False, at(1, 9), NOW) == []  # gone before it's about them


def test_moves_after_the_time_asked_about_tell_who_was_there():
    assert stays([(at(1, 30), False)], False, SEASON.start, SEASON.end) == [Stay(SEASON.start, SEASON.end)]
    assert stays([(at(1, 30), True)], True, SEASON.start, SEASON.end) == []


def test_stays_in_sister_clans_and_short_breaks_make_one():
    """The next clan may be read before the last one, and whoever is gone for less than a day hasn't left."""
    a, b, c = Stay(at(1, 2), at(1, 5)), Stay(at(1, 5, 11), at(1, 9)), Stay(at(1, 10, 11), at(1, 12))
    assert together([c, a, b]) == [Stay(at(1, 2), at(1, 12))]
    assert together([a, Stay(at(1, 3), at(1, 4))]) == [a]
    late = Stay(at(1, 13, 12), NOW)
    assert together([a, b, c, late]) == [Stay(at(1, 2), at(1, 12)), late]


# ------------------------------------------------------------------ whom it is about


async def present(db, **kw):
    return {m.tag: m for m in (await facts(db, **kw)).members}


async def test_whoever_was_out_for_a_moment_still_belongs_to_the_clan(clans):
    """Members visit other clans to donate or to fill up a war, and may be there when the report is opened."""
    await member(clans, "#A", (RAVENS, "leave", at(1, 20, 2)), (CROWS, "join", at(1, 20, 2)), clan=CROWS)
    await member(clans, "#B", (RAVENS, "leave", at(1, 20, 2)), clan=None)
    await member(clans, "#GONE", (RAVENS, "leave", at(1, 19, 2)), clan=CROWS)
    visit = [(RAVENS, "join", at(1, 20, 2)), (RAVENS, "leave", at(1, 20, 5))]
    await member(clans, "#VISITOR", *visit, clan=None)
    await member(clans, "#HERE")
    got = await present(clans)
    assert {tag: (m.clan_tag, m.clan_name) for tag, m in got.items()} == {
        "#A": (CROWS, "Crows"),
        "#B": (None, None),
        "#HERE": (RAVENS, "Ravens"),
    }


async def test_a_finished_season_is_about_who_was_there_at_its_end(clans):
    await member(clans, "#LEFT", (RAVENS, "leave", at(1, 28)), clan=CROWS)
    await member(clans, "#BEFORE", (RAVENS, "leave", at(1, 20)), clan=None)
    await member(clans, "#AFTER", (RAVENS, "join", at(1, 27)))
    await member(clans, "#STAYED", (RAVENS, "join", at(1, 5)))
    got = await present(clans, now=AFTER)
    assert set(got) == {"#LEFT", "#STAYED"}
    assert (got["#LEFT"].clan_name, got["#STAYED"].new) == ("Crows", True)


async def new(db, **kw):
    return {tag: m.joined for tag, m in (await present(db, **kw)).items() if m.new}


async def test_whoever_joined_in_the_last_four_weeks_is_new(clans):
    await member(clans, "#NEW", (RAVENS, "join", at(1, 10)))
    await member(clans, "#OLD", (RAVENS, "join", at(12, 10)))
    await member(clans, "#ALWAYS")
    await member(clans, "#SISTER", (CROWS, "leave", at(1, 12)), (RAVENS, "join", at(1, 12)))
    assert await new(clans) == {"#NEW": at(1, 10), "#SISTER": at(1, 12)}


async def test_whoever_comes_back_isnt_new(clans):
    """Also after weeks in another clan. After four weeks away they are."""
    await member(clans, "#BACK", (RAVENS, "leave", at(12, 20)), (RAVENS, "join", at(1, 11)))
    await member(clans, "#LONG", (RAVENS, "leave", at(12, 1)), (RAVENS, "join", at(1, 11)))
    assert await new(clans) == {"#LONG": at(1, 11)}
    assert (await present(clans))["#BACK"].joined is None  # they never left


async def test_whoever_is_new_stays_new_when_they_come_and_go(clans):
    hopper = [(RAVENS, kind, at(1, day)) for day, kind in ((3, "join"), (6, "leave"), (9, "join"))]
    await member(clans, "#HOPPER", *hopper)
    assert await new(clans) == {"#HOPPER": at(1, 3)}


async def test_whoever_was_in_the_clans_wars_or_raids_just_before_isnt_new(clans):
    """A clan that is added while its members are away for CWL sees them join when they come back. Whoever
    was in a war half a year ago is new all the same."""
    for tag in ("#WAR", "#RAID", "#SUNDAY", "#ENEMY", "#SUMMER"):
        await member(clans, tag, (RAVENS, "join", at(1, 11)))
    war = await add_war(clans, RAVENS)
    await clans.execute("UPDATE wars SET preparation_start = ? WHERE id = ?", (at(1, 1).isoformat(), war))
    await add_member(clans, war, "#WAR", "War", 17, 1)
    await add_member(clans, war, "#ENEMY", "Enemy", 17, 1, opp=True)
    old = await add_war(clans, RAVENS, days_ago=5)
    await clans.execute("UPDATE wars SET preparation_start = ? WHERE id = ?", (at(7, 1).isoformat(), old))
    await add_member(clans, old, "#SUMMER", "Summer", 17, 1)
    await raid(clans, at(1, 1, 7), {"#RAID": 5})
    await raid(clans, at(1, 8, 7), {"#SUNDAY": 5})  # over an hour before they were first seen here
    await raid(clans, at(1, 9, 7), {"#ENEMY": 5})  # not over yet when they joined
    assert set(await new(clans)) == {"#ENEMY", "#SUMMER"}
    assert (await present(clans))["#WAR"].joined is None


async def test_whoever_went_out_right_before_the_end_is_as_new_as_they_were(clans):
    """They're on the report for one more day, and aren't taken for somebody who was always there."""
    await member(
        clans, "#A", (RAVENS, "join", at(1, 15)), (RAVENS, "leave", at(1, 24, 20)), (CROWS, "join", at(1, 28))
    )
    a = await one(clans, "#A", now=AFTER)
    assert (a.joined, a.since, a.new) == (at(1, 15), at(1, 15), True)


async def test_leaders_know_whoever_is_elder_or_higher(clans):
    for tag, role in (("#A", "member"), ("#B", "admin"), ("#C", "coLeader"), ("#D", "leader")):
        await member(clans, tag, role=role)
    assert [m.elder for m in (await facts(clans)).members] == [False, True, True, True]


# ------------------------------------------------------------------ who joined just now


async def test_who_joined_in_a_time_and_is_still_there(clans):
    """Whoever only went away for a while has joined again, but not newly."""
    await member(clans, "#EARLY", (RAVENS, "join", at(1, 19, 9)))
    await member(clans, "#NEW", (RAVENS, "join", at(1, 20, 9)), th=16)
    await member(clans, "#GONE", (RAVENS, "join", at(1, 20, 9)), (RAVENS, "leave", at(1, 20, 10)), clan=None)
    await member(clans, "#BACK", (RAVENS, "leave", at(1, 18)), (RAVENS, "join", at(1, 20, 9)))
    await member(clans, "#LATE", (RAVENS, "join", at(1, 20, 11, 45)))
    await clans.execute(
        "INSERT INTO snapshot_cache (key, data, updated_at) VALUES ('player:#NEW', '{}', ?)",
        (at(1, 20, 10).isoformat(),),
    )
    got = await arrivals(clans, None, SERVER, RAVENS, at(1, 19, 12), at(1, 20, 11, 30), NOW)
    assert [(m.tag, m.town_hall, m.new, m.joined, m.last_join) for m in got] == [
        ("#BACK", 17, False, None, at(1, 20, 9)),
        ("#NEW", 16, True, at(1, 20, 9), at(1, 20, 9)),
    ]
    assert [m.read_at for m in got] == [None, at(1, 20, 10)]


# ------------------------------------------------------------------ the account


async def test_an_account_as_it_is_now(clans):
    client = coc.Client(raw_attribute=True)
    client._load_static()
    units = {"Hero:Barbarian King": 95, "Hero:Archer Queen": 90, "Hero:Minion Prince": 80}
    units |= {"Hero:Grand Warden": 70, "Hero:Royal Champion": 45, "Hero:Dragon Duke": 15}
    await member(clans, "#A", seen=at(1, 19))
    await clans.execute(
        "INSERT INTO snapshot_cache (key, data, updated_at) VALUES ('player:#A', ?, ?)",
        (json.dumps({"units": units}), NOW.isoformat()),
    )
    for kind, weight, until in (
        ("strike", 2, None),
        ("strike", 1, at(1, 1)),
        ("strike", 1, at(2, 1)),
        ("ban", 1, None),
    ):
        await clans.execute(
            "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at, expires_at, weight) "
            "VALUES (?, '#A', ?, 5, 'x', ?, ?)",
            (SERVER, kind, until and until.isoformat(), weight),
        )
    await clans.execute(
        "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at) "
        "VALUES (2, '#A', 'strike', 5, 'x')"
    )
    a = await one(clans, "#A", client=client)
    assert (a.name, a.town_hall, a.league, a.last_seen) == ("A", 17, "Legend League II", at(1, 19))
    assert a.heroes == {"Archer Queen": (90, 95)}
    assert (a.strikes, a.banned, a.joined, a.new) == (3, True, None, False)


async def test_heroes_nobody_has_read_yet_arent_known(clans):
    client = coc.Client(raw_attribute=True)
    client._load_static()
    await member(clans, "#A")
    assert (await one(clans, "#A", client=client)).heroes is None


async def test_the_best_league_of_the_last_four_weeks_counts(clans):
    """Leagues change on Mondays: nobody falls below the rule after one bad week."""
    await member(clans, "#A", league="Legend League III")
    await member(clans, "#B", league="Electro League 33")
    await member(clans, "#C", league=None)
    weeks = {
        "2026-12-21": "Legend League I",  # began over four weeks ago
        "2026-12-28": "Legend League II",
        "2027-01-11": "Electro League 33",
    }
    for week, league in weeks.items():
        await clans.execute(
            "INSERT INTO ranked_weeks (player_tag, week, league) VALUES ('#A', ?, ?)", (week, league)
        )
    for tag, day in (("#B", "2027-01-02"), ("#C", "2026-12-20")):
        await clans.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES (?, ?, 'x', 'defense', -10, 5000, 'x', 'legend')",
            (tag, day),
        )
    got = await present(clans)
    assert {tag: m.best_league for tag, m in got.items()} == {
        "#A": "Legend League II",
        "#B": "Legend League I",  # they had battles in it
        "#C": None,
    }
    assert got["#A"].league == "Legend League III"


async def test_only_battles_of_legend_league_i_tell_that_somebody_was_in_it(clans):
    """The bot also has the tournament attacks of the leagues below."""
    await member(clans, "#A", league="Electro League 33")
    await clans.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type) VALUES ('#A', '2027-01-12', 'x', 'attack', 0, 0, 'x', 'ranked')"
    )
    assert (await one(clans, "#A")).best_league == "Electro League 33"


async def test_the_four_weeks_of_a_league_end_with_the_running_one(clans):
    """That one lasts until Monday, 05:00."""
    await member(clans, "#A", league="Legend League III")
    await clans.execute(
        "INSERT INTO ranked_weeks (player_tag, week, league) VALUES ('#A', '2026-12-28', ?)",
        ("Legend League II",),
    )
    got = [(await one(clans, "#A", now=when)).best_league for when in (at(1, 25, 4, 59), at(1, 25, 5))]
    assert got == ["Legend League II", "Legend League III"]


async def test_who_may_have_been_in_a_higher_league(clans):
    """The bot only notes the leagues of players it follows. For the weeks before, it asks the game."""
    for tag in ("#A", "#B", "#C"):
        await member(clans, tag)
    for week in ("2026-12-28", "2027-01-04", "2027-01-11"):
        await note_league(clans, "#A", week, "Legend League II")
    await note_league(clans, "#C", "2027-01-11", "Legend League II")
    await save_leagues(clans, "#C", {"2027-01-04": None}, NOW)  # no tournament
    await clans.execute("INSERT INTO ranked_weeks (player_tag, week) VALUES ('#C', '2026-12-28')")
    got = await present(clans)
    assert {tag: m.league_unsure for tag, m in got.items()} == {"#A": False, "#B": True, "#C": True}
    await save_leagues(clans, "#C", {"2026-12-28": None}, NOW)
    assert not (await one(clans, "#C")).league_unsure


async def test_joining_is_a_sign_of_life(clans):
    await member(clans, "#A", (RAVENS, "join", at(1, 17)), seen=at(10, 3))
    await member(clans, "#B", (RAVENS, "join", at(1, 17)), seen=at(1, 19))
    await member(clans, "#C")
    assert [(await one(clans, t)).last_seen for t in ("#A", "#B", "#C")] == [at(1, 17), at(1, 19), None]


async def test_who_wants_to_be_in_wars_now(clans):
    for tag, wants in (("#A", 1), ("#B", 0), ("#C", None)):
        await member(clans, tag)
        await clans.execute("UPDATE players SET war_opted_in = ? WHERE player_tag = ?", (wants, tag))
    assert [m.opted_in for m in (await facts(clans)).members] == [True, False, None]


async def test_where_a_new_member_came_from(clans):
    await member(
        clans, "#A", (CROWS, "join", at(1, 1)), (CROWS, "leave", at(1, 10)), (RAVENS, "join", at(1, 10))
    )
    await member(clans, "#B", (CROWS, "leave", at(12, 10)), (RAVENS, "join", at(1, 10)))
    await member(clans, "#C", (STRANGERS, "leave", at(1, 10)), (RAVENS, "join", at(1, 10)))
    assert [(await one(clans, t)).came_from for t in ("#A", "#B", "#C")] == ["Crows", None, None]


# ------------------------------------------------------------------ the season


async def raid(db, start, attacks, clan=RAVENS, state="ended", left=()):
    """A Raid Weekend: who made how many attacks, and who left a district unfinished while the bot watched."""
    end = start + timedelta(days=3)
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES (?, ?, ?, ?)",
        (clan, start.isoformat(), end.isoformat(), state),
    )
    for tag, n in attacks.items():
        await db.execute(
            "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
            "VALUES (?, ?, ?, ?, ?, 6, 0)",
            (clan, start.isoformat(), tag, tag[1:], n),
        )
    for i, tag in enumerate(left):
        for n, destruction in enumerate((60, 100)):
            read = start + timedelta(hours=n)
            await db.execute(
                "INSERT INTO raid_attacks (clan_tag, start_time, enemy_tag, district_id, attack_no, "
                "attacker_tag, destruction, stars, last_read, seen_at) "
                "VALUES (?, ?, '#E', ?, 1, ?, ?, 1, ?, ?)",
                (
                    clan,
                    start.isoformat(),
                    10 * i + n,
                    tag,
                    destruction,
                    read.isoformat(),
                    (read + timedelta(minutes=10)).isoformat(),
                ),
            )


async def test_everybody_in_the_clan_is_on_the_list_and_nobody_else(clans):
    """Also who did nothing, which leaves no trace anywhere."""
    await member(clans, "#A")
    await member(clans, "#B", clan=CROWS)
    await member(clans, "#C", clan=None)
    got = await facts(clans)
    assert [m.tag for m in got.members] == ["#A"]
    a = got.members[0]
    assert (a.war_chances, dict(a.wars), a.raids, a.donated, a.points) == (0, {}, {}, 0, 0)


async def test_wars_count_in_all_of_the_servers_clans(clans):
    await member(clans, "#A", (CROWS, "leave", at(1, 12)), (RAVENS, "join", at(1, 12)))
    for clan, day in ((RAVENS, 1), (CROWS, 2), (CROWS, 5), (RAVENS, 14), (STRANGERS, 15), (RAVENS, 16)):
        war = await add_war(clans, clan, opp=f"{clan}{day}")
        await clans.execute(
            "UPDATE wars SET preparation_start = ? WHERE id = ?", (at(1, day).isoformat(), war)
        )
        if (clan, day) not in ((RAVENS, 1), (CROWS, 5)):
            await add_member(clans, war, "#A", "A", 17, 1)
            await add_member(clans, war, "#X", "X", 17, 1, opp=True)
            await add_attack(clans, war, 1, "#A", "#X", 3, 100, 17, 17)
    a = await one(clans, "#A")
    assert {clan: w.wars for clan, w in a.wars.items()} == {CROWS: 1, RAVENS: 2}
    assert a.war_chances == 3  # the Ravens had two since, but they were in three


async def test_wars_there_were_since_somebody_is_a_member(clans):
    """Whoever went away for some days could have been in them."""
    await member(
        clans, "#A", (RAVENS, "join", at(1, 5)), (RAVENS, "leave", at(1, 6)), (RAVENS, "join", at(1, 19))
    )
    await member(clans, "#B")
    for day in (4, 7, 10):
        war = await add_war(clans, RAVENS)
        await clans.execute(
            "UPDATE wars SET preparation_start = ?, team_size = 15 WHERE id = ?",
            (at(1, day).isoformat(), war),
        )
    got = await facts(clans)
    assert [m.war_chances for m in got.members] == [2, 3]
    assert (len(got.wars.starts), got.wars.places) == (3, 45)


async def test_what_somebody_did_wrong_elsewhere_before_they_came_isnt_this_clans_business(clans):
    await member(clans, "#A", (CROWS, "leave", at(1, 9)), (RAVENS, "join", at(1, 9)))
    for clan, day in ((CROWS, 2), (RAVENS, 12), (CROWS, 15)):
        war = await add_war(clans, clan)
        ends = (at(1, day) + timedelta(days=2)).isoformat()
        await clans.execute(
            "UPDATE wars SET preparation_start = ?, end_time = ? WHERE id = ?",
            (at(1, day).isoformat(), ends, war),
        )
        await add_member(clans, war, "#A", "A", 17, 1)
        for n in (1, 2):
            await add_member(clans, war, f"#X{n}", "X", 17, n, opp=True)
        for n, (base, stars) in enumerate((("#X1", 3), ("#X1", 1)), 1):
            await add_attack(clans, war, n, "#A", base, stars, 100, 17, 17)
        await clans.execute("UPDATE wars SET attacks_per_member = 3 WHERE id = ?", (war,))
        await clans.execute("UPDATE war_attacks SET seen_at = ? WHERE war_id = ?", (ends, war))
    a = await one(clans, "#A")
    assert {clan: (w.wars, len(w.missed), len(w.loot)) for clan, w in a.wars.items()} == {
        CROWS: (2, 1, 1),
        RAVENS: (1, 1, 1),
    }


async def test_wars_before_a_first_cwl(clans):
    """In any of the server's clans, at any time; friendly wars, CWL and other servers' wars don't count.
    Of whoever was there before the bot nobody knows what they did."""
    await member(clans, "#A", (RAVENS, "join", at(1, 11)))
    await member(clans, "#B")
    await member(clans, "#C", (RAVENS, "join", at(1, 11)))
    for clan, start, kind in (
        (RAVENS, at(1, 12), "random"),
        (CROWS, at(12, 9), "random"),
        (CROWS, at(12, 12), "friendly"),
        (STRANGERS, at(12, 15), "random"),
        (STRANGERS, at(12, 2), "cwl"),
    ):
        war = await add_war(clans, clan, war_type=kind)
        await clans.execute("UPDATE wars SET preparation_start = ? WHERE id = ?", (start.isoformat(), war))
        await add_member(clans, war, "#A", "A", 17, 1)
        await add_member(clans, war, "#B", "B", 17, 2)
    war = await add_war(clans, CROWS, war_type="cwl", season="2026-12", rnd=1)
    await add_member(clans, war, "#C", "C", 17, 1)
    assert [(await one(clans, t)).first_cwl_after for t in ("#A", "#B", "#C")] == [2, None, None]


async def test_raids_count_by_weekend_and_so_do_the_chances(clans):
    """A chance is a weekend of the clan that began while they were a member."""
    await member(clans, "#A", (RAVENS, "join", at(1, 3, 20)))  # on the Sunday
    await member(clans, "#B", (CROWS, "leave", at(1, 9)), (RAVENS, "join", at(1, 9)))
    await member(clans, "#C", (RAVENS, "leave", at(1, 4)), (RAVENS, "join", at(1, 12)))
    await raid(clans, at(1, 1, 7), {"#A": 6})
    await raid(clans, at(1, 8, 7), {"#A": 2})
    await raid(clans, at(1, 1, 7), {"#B": 5}, clan=CROWS)
    await raid(clans, at(1, 15, 7), {}, state="ongoing")
    got = await present(clans)
    first, second = (at(1, day, 7).isoformat() for day in (1, 8))
    assert {tag: (m.raids, m.raid_chances) for tag, m in got.items()} == {
        "#A": ({first: 6, second: 2}, 2),  # one of them began before, but they were in it
        "#B": ({first: 5}, 1),
        "#C": ({}, 2),  # away for a week
    }


async def test_a_weekend_the_clan_didnt_raid_in_is_no_chance(clans):
    """A sister clan may have raided alone. Nor is anything of it missing."""
    await member(clans, "#A")
    await raid(clans, at(1, 1, 7), {"#A": 6}, left=["#A"])
    await raid(clans, at(1, 8, 7), {"#X": 6}, clan=CROWS)
    got = await facts(clans)
    assert (got.members[0].raid_chances, got.unwatched) == (1, ())


async def test_the_raid_weekend_before_the_season_belongs_to_the_last_one(clans):
    await member(clans, "#A")
    await raid(clans, at(12, 25, 7), {"#A": 6})  # it ended two hours into this season
    await raid(clans, at(1, 22, 7), {"#A": 5})
    assert list((await one(clans, "#A", now=AFTER)).raids) == [at(1, 22, 7).isoformat()]


async def test_districts_left_unfinished_are_counted_where_the_order_is_known(clans):
    await member(clans, "#A")
    await raid(clans, at(1, 1, 7), {"#A": 6}, left=["#A"])
    await raid(clans, at(1, 8, 7), {"#A": 6}, left=["#A"])
    await clans.execute(
        "UPDATE raid_attacks SET last_read = NULL WHERE start_time = ?", (at(1, 8, 7).isoformat(),)
    )
    got = await facts(clans)
    [a] = got.members
    assert (a.districts, a.districts_unsure) == (1, 0)
    assert got.unwatched == (at(1, 8, 7),)


async def test_districts_left_unfinished_for_another_clan_before_they_came_dont_count(clans):
    await member(clans, "#A", (CROWS, "leave", at(1, 6)), (RAVENS, "join", at(1, 6)))
    for clan, day in ((CROWS, 1), (CROWS, 8), (RAVENS, 15)):
        await raid(clans, at(1, day, 7), {"#A": 6}, clan=clan, left=["#A"])
    assert (await one(clans, "#A")).districts == 2


async def test_clan_games_of_the_season_whichever_clan_they_were_for(clans):
    await member(clans, "#A")
    await member(clans, "#B", (RAVENS, "join", at(1, 24)))
    await member(clans, "#C", th=5)
    for games, tag, points in (("2026-12", "#A", 4000), ("2027-01", "#A", 300), ("2027-01", "#B", 900)):
        await clans.execute(
            "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
            "VALUES (?, ?, ?, ?, 'x')",
            (games, tag, CROWS, points),
        )
    got = await facts(clans, now=AFTER)
    assert got.games.id == "2027-01" and "games" not in got.running
    a, b, c = got.members
    assert [(m.games, m.games_whole) for m in (a, b, c)] == [(300, True), (900, False), (0, False)]


async def test_whoever_was_away_for_some_days_of_the_clan_games_wasnt_there_for_them(clans):
    await member(clans, "#A", (RAVENS, "leave", at(1, 26, 2)), (RAVENS, "join", at(1, 27, 12)))
    await member(clans, "#B", (RAVENS, "leave", at(1, 26, 2)), (RAVENS, "join", at(1, 26, 20)))
    assert [m.games_whole for m in (await facts(clans, now=AFTER)).members] == [False, True]


async def test_a_season_without_clan_games_has_none(clans):
    """They begin on the 22nd: between January 25 and February 22 there are none."""
    await member(clans, "#A")
    got = await facts(clans, season=season_by_id("2027-01-25"), now=at(2, 24))
    assert got.games is None and "games" not in got.running


async def test_donations_and_activity_in_all_of_the_servers_clans(clans):
    await member(clans, "#A")
    for season, clan, troops in (
        ("2026-12-28", RAVENS, 200),
        ("2026-12-28", CROWS, 50),
        ("2026-12-28", STRANGERS, 7),
        ("2026-11-30", RAVENS, 900),
    ):
        await clans.execute(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) VALUES (?, '#A', ?, ?)",
            (season, clan, troops),
        )
    for hour, n in {"2026-12-28T04": 9, "2026-12-28T05": 1, "2027-01-02T23": 2, "2027-01-25T05": 5}.items():
        await clans.execute("INSERT INTO activity (player_tag, hour, count) VALUES ('#A', ?, ?)", (hour, n))
    a = await one(clans, "#A", now=AFTER)
    assert (a.donated, a.points) == (250, 3)


async def wins(db, tag, season, first, last, first_at):
    await db.execute(
        "INSERT INTO battle_marks (player_tag, season_id, first_count, first_at, last_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (tag, season, first, first_at.isoformat(), last),
    )


async def test_attacks_won_and_how_many_more_there_can_be(clans):
    """Between the last count of a season and the first of the next one the bot can't tell which it was."""
    await member(clans, "#A")
    await wins(clans, "#A", "2026-11-30", 1000, 1035, at(12, 1))
    await wins(clans, "#A", "2026-12-28", 1040, 1052, at(12, 29))
    a = await one(clans, "#A")
    assert (a.wins, a.wins_most) == (12, 17)
    await wins(clans, "#A", "2027-01-25", 1056, 1090, at(1, 25))
    a = await one(clans, "#A", now=AFTER)
    assert (a.wins, a.wins_most) == (12, 21)


async def test_attacks_won_since_the_last_count_of_a_season_arent_known_before_the_next_one(clans):
    """For the first minutes after a season's end, and for good if somebody isn't read any more."""
    await member(clans, "#A")
    await wins(clans, "#A", "2026-11-30", 1000, 1035, at(12, 1))
    await wins(clans, "#A", "2026-12-28", 1040, 1052, at(12, 29))
    a = await one(clans, "#A", now=SEASON.end + timedelta(minutes=5))
    assert (a.wins, a.wins_most) == (12, math.inf)


async def test_attacks_won_when_the_count_began_during_the_season(clans):
    await member(clans, "#A")
    await member(clans, "#B")
    await wins(clans, "#A", "2026-12-28", 1040, 1052, SEASON.start + timedelta(days=7))
    a, b = [await one(clans, tag, now=AFTER) for tag in ("#A", "#B")]
    assert (a.wins, a.wins_most, a.wins_counted) == (12, None, 0.75)
    assert (b.wins, b.wins_most, b.wins_counted) == (0, None, 0)


async def test_a_count_that_began_with_the_season_is_whole(clans):
    await member(clans, "#A")
    await wins(clans, "#A", "2026-12-28", 1040, 1052, SEASON.start + timedelta(minutes=2))
    a = await one(clans, "#A")
    assert (a.wins, a.wins_most) == (12, 12)


# ------------------------------------------------------------------ since when, and what's still on


async def test_how_much_of_the_season_somebody_was_there_for(clans):
    """In any of the server's clans. A day outside them, or less, is nothing."""
    await member(clans, "#ALWAYS")
    await member(clans, "#MOVED", (CROWS, "leave", at(1, 9)), (RAVENS, "join", at(1, 9, 20)))
    await member(clans, "#AWAY", (RAVENS, "leave", at(1, 4, 5)), (RAVENS, "join", at(1, 18, 5)))
    await member(clans, "#LATE", (RAVENS, "join", at(1, 18, 5)))
    got = await present(clans, now=AFTER)
    assert {tag: m.counted for tag, m in got.items()} == {
        "#ALWAYS": 1,
        "#AWAY": 0.5,
        "#LATE": 0.25,
        "#MOVED": 1,
    }


async def test_what_happened_before_the_clan_was_added_isnt_known(clans):
    """Nor what did while it was off the server: then nobody's joins and leaves were seen."""
    await member(clans, "#A")
    got = await facts(clans, now=AFTER)
    assert (got.followed, got.late) == (at(11, 1), False)
    added = SEASON.start + timedelta(days=7)
    await clans.execute(
        "UPDATE guild_clans SET added_at = ? WHERE guild_id = ? AND clan_tag = ?",
        (added.strftime("%Y-%m-%d %H:%M:%S"), SERVER, RAVENS),
    )
    await clans.execute(
        "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (2, ?, '2026-11-01 12:00:00')",
        (RAVENS,),
    )
    got = await facts(clans, now=AFTER)
    assert (got.followed, got.late, got.members[0].counted) == (added, True, 0.75)


async def test_what_of_a_season_is_still_going_on(clans):
    """What began in a season belongs to it, and may end days after it."""
    await member(clans, "#A")
    assert (await facts(clans)).running == {"season", "wars", "raids", "games"}
    war = await add_war(clans, RAVENS, state="inWar")
    await clans.execute("UPDATE wars SET preparation_start = ? WHERE id = ?", (at(1, 24).isoformat(), war))
    assert (await facts(clans, now=at(1, 25))).running == {"wars", "games"}
    await clans.execute("UPDATE wars SET state = 'warEnded', result = 'win' WHERE id = ?", (war,))
    assert (await facts(clans, now=at(1, 27))).running == {"games"}
    assert (await facts(clans, now=at(1, 29))).running == set()


async def test_the_season_of_another_server_is_its_own(clans):
    await member(clans, "#A")
    got = await load(clans, NS(), 3, RAVENS, SEASON, NOW)
    assert got.clan_tags == (RAVENS,)


# ------------------------------------------------------------------ accounts from anywhere


async def test_an_account_that_was_never_in_any_of_the_clans(clans):
    client = coc.Client(raw_attribute=True)
    client._load_static()
    units = {"Hero:Barbarian King": 85, "Hero:Archer Queen": 90}
    snap = NS(tag="#NEW", name="New", town_hall=16, league="Legend League III", units=units)
    snap.war_opted_in, snap.clan_tag, snap.clan_name = True, STRANGERS, "Strangers"
    await clans.execute(
        "INSERT INTO flags (guild_id, player_tag, flag_type, created_by, created_at) "
        "VALUES (?, '#NEW', 'ban', 5, 'x')",
        (SERVER,),
    )
    [a] = (await accounts(clans, client, SERVER, [snap], NOW)).values()
    assert (a.town_hall, a.best_league, a.clan_name, a.banned) == (16, "Legend League III", "Strangers", True)
    assert a.heroes["Barbarian King"] == (85, 90) and "Archer Queen" not in a.heroes
    assert await accounts(clans, client, SERVER, [], NOW) == {}
