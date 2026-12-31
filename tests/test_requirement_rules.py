"""A clan's requirements: what leaders type in, and who meets them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from clashhero.repos.requirement_facts import Facts, Member
from clashhero.repos.requirement_rules import (
    ENOUGH_ATTACKS,
    GROUPS,
    RULES,
    State,
    below_joining,
    clean,
    fits,
    judge,
    read_number,
)
from clashhero.repos.war import AttackSummary
from clashhero.repos.war_facts import ClanWars, Missed, WarFacts
from clashhero.utils.seasons import season_by_id

RAVENS, CROWS = "#2PP", "#2QQ"
SEASON = season_by_id("2026-12-28")
DURING, AFTER = datetime(2027, 1, 13, 12, tzinfo=UTC), datetime(2027, 1, 28, 12, tzinfo=UTC)
ALL = frozenset({"season", "wars", "raids", "games", "cwl"})


def facts(*members: Member, running: frozenset[str] = frozenset(), **kw) -> Facts:
    given = {
        "clan_tag": RAVENS,
        "clan_tags": (RAVENS, CROWS),
        "season": SEASON,
        "now": DURING if running else AFTER,
        "followed": SEASON.start - timedelta(days=90),
        "games": SEASON,
        "cwl": ("2027-01",),
        "wars": ClanWars(),
    }
    return Facts(members=members, running=running, **{**given, **kw})


def member(**kw) -> Member:
    """Somebody who was in the clan the whole season."""
    return Member("#A", "Alice", **{"games_whole": True, "war_chances": 9, "raid_chances": 4, **kw})


def missed(*attacks: int, **kw) -> list[Missed]:
    return [Missed("2027-01-05T12:00:00+00:00", "Owls", n, **kw) for n in attacks]


def found(rules: dict, m: Member, f: Facts | None = None) -> dict:
    """rule -> (state, value, why)"""
    return {x.rule: (x.state, x.value, x.why) for x in judge(clean(rules), m, f or facts(m))}


def hits(even: tuple[int, int] = (0, 0), up: tuple[int, int] = (0, 0), down: tuple[int, int] = (0, 0)):
    return AttackSummary(buckets={"up": list(up), "even": list(even), "down": list(down)})


# ------------------------------------------------------------------ what leaders type


@pytest.mark.parametrize(
    ("rule", "typed", "value"),
    [("wars", "4", 4), ("wars", " 4+ ", 4), ("war_rate", "50%", 50), ("games", "4,000", 4000)]
    + [("heroes", "0", 0), ("away", "14 days", 14), ("wins", "", None), ("wins", "  ", None)],
)
def test_numbers_as_people_type_them(rule, typed, value):
    assert read_number(rule, typed) == value


@pytest.mark.parametrize(
    ("rule", "typed"),
    [
        ("wars", "0"),
        ("wars", "-1"),
        ("wars", "four"),
        ("war_rate", "101"),
        ("raids", "5"),
        ("town_hall", "99"),
    ]
    + [("wars", "3.5"), ("wars", "3-5"), ("heroes", "-1")],
)
def test_what_isnt_a_number_for_that_rule(rule, typed):
    with pytest.raises(ValueError, match="from"):
        read_number(rule, typed)


def test_whats_stored_is_read_rule_by_rule():
    """One value that's broken or unknown mustn't switch the others off."""
    stored = {
        "wars": 4,
        "war_missed": "x",
        "wins": -3,
        "made_up": 1,
        "league": "Legend II",
        "heroes": 0,
        "days": 9,
    }
    stored |= {"keep": ["town_hall", "nonsense"], "war_rate": 50, "war_rate_on": "sideways", "raids": True}
    assert clean(stored) == {
        "wars": 4,
        "league": "Legend League II",
        "heroes": 0,
        "keep": ["town_hall"],
        "war_rate": 50,
    }


def test_a_league_the_game_has_no_more_of_ends_no_other_rule():
    assert clean({"league": "Moon League 99", "town_hall": 17}) == {"town_hall": 17}


def test_the_names_of_the_rules_are_saved_in_databases():
    """So one may be added, but never renamed: a clan would lose it without a word."""
    assert set(RULES) >= {
        *("town_hall", "league", "heroes", "keep"),
        *("wars", "war_missed", "war_rate", "war_rate_on", "war_loot"),
        *("cwl_missed", "cwl_repeats", "cwl_wars"),
        *("games", "raids", "raid_attacks", "districts"),
        *("wins", "donations", "points", "away"),
        "strikes",
    }


def test_every_rule_is_in_one_form_and_no_form_holds_more_than_discord_allows():
    fields = [key for group in GROUPS.values() for key in group.rules]
    assert sorted(fields) == sorted(RULES)
    assert all(len(group.rules) <= 5 for group in GROUPS.values())
    assert all(len(RULES[key].ask) <= 45 and len(RULES[key].hint) <= 100 for key in RULES)


# ------------------------------------------------------------------ joining


def account(**kw) -> Member:
    given = {"town_hall": 17, "league": "Legend League III", "best_league": "Legend League III", "heroes": {}}
    return Member("#A", "Alice", **{**given, **kw})


def test_an_account_below_the_rules_to_join():
    rules = clean({"town_hall": 17, "league": "Legend League III", "heroes": 10})
    heroes = {"Archer Queen": (70, 80), "Grand Warden": (60, 65)}
    m = account(town_hall=16, best_league="Electro League 33", heroes=heroes)
    assert [(x.rule, x.state, x.value) for x in below_joining(rules, m)] == [
        ("town_hall", State.BROKEN, 16),
        ("league", State.BROKEN, "Electro League 33"),
        ("heroes", State.BROKEN, 15),
    ]
    assert fits(rules, m) is False


def test_an_account_that_fits():
    rules = clean({"town_hall": 17, "league": "Legend League III", "heroes": 10})
    m = account(heroes={"Archer Queen": (80, 90)})
    assert below_joining(rules, m) == [] and fits(rules, m) is True


def test_what_isnt_known_about_an_account_isnt_held_against_it():
    m, rules = Member("#A", "Alice"), clean({"town_hall": 17, "league": "Legend League III", "heroes": 0})
    assert {(x.state, x.why) for x in below_joining(rules, m)} == {(State.UNKNOWN, "unread")}
    assert fits(rules, m) is None
    assert fits(rules, account(town_hall=16, heroes=None)) is False  # one rule is enough


def test_no_league_at_all_is_below_every_league():
    [x] = below_joining(clean({"league": "Skeleton League 1"}), account(best_league="Unranked"))
    assert x.state is State.BROKEN


def test_the_best_league_of_the_last_weeks_counts():
    """A week without a tournament, or a bad one, sets people back."""
    rules = clean({"league": "Legend League III"})
    assert below_joining(rules, account(league="Electro League 33")) == []


def test_a_league_in_past_weeks_that_arent_known_may_have_been_higher():
    rules = clean({"league": "Legend League III"})
    m = account(best_league="Titan League 26", league_unsure=True)
    [x] = below_joining(rules, m)
    assert (x.state, x.value, x.why) == (State.UNKNOWN, "Titan League 26", "weeks")
    assert fits(rules, m) is None and fits(rules, account(league_unsure=True)) is True


def test_only_what_members_have_to_keep_counts_for_the_others():
    rules = {"town_hall": 17, "league": "Legend League I", "keep": ["town_hall"]}
    m = member(town_hall=16, best_league="Legend League II")
    assert found(rules, m) == {"town_hall": (State.BROKEN, 16, "")}
    assert found({"town_hall": 17}, m) == {}


# ------------------------------------------------------------------ limits


@pytest.mark.parametrize(("attacks", "state"), [(3, State.MET), (4, State.BROKEN), (5, State.BROKEN)])
def test_a_limit_is_reached_at_its_number(attacks, state):
    """Three are fine, the fourth is too many."""
    m = member(wars={RAVENS: WarFacts(missed=missed(attacks))})
    assert found({"war_missed": 4}, m) == {"war_missed": (state, attacks, "")}


def test_a_limit_counts_from_the_moment_its_reached():
    m = member(wars={RAVENS: WarFacts(missed=missed(2, 2))})
    assert found({"war_missed": 4}, m, facts(m, running=ALL))["war_missed"][0] is State.BROKEN


def test_missed_attacks_for_all_of_the_servers_clans_count_together():
    m = member(wars={RAVENS: WarFacts(missed=missed(2, 1)), CROWS: WarFacts(missed=missed(1))})
    assert found({"war_missed": 4}, m)["war_missed"][:2] == (State.BROKEN, 4)


def test_attacks_that_nobody_can_be_sure_about_arent_held_against_them():
    m = member(wars={RAVENS: WarFacts(missed=[*missed(2, 1), *missed(1, seen=False)])})
    assert found({"war_missed": 4}, m) == {"war_missed": (State.UNKNOWN, 3, "unseen")}
    m = member(wars={RAVENS: WarFacts(missed=[*missed(1), *missed(1, seen=False)])})
    assert found({"war_missed": 4}, m)["war_missed"] == (State.MET, 1, "")


def test_attacks_missed_after_leaving_dont_put_anybody_over_the_limit_by_themselves():
    """They may have been asked to go, or to fill up another war."""
    m = member(wars={RAVENS: WarFacts(missed=[*missed(2), *missed(2, left=True)])})
    assert found({"war_missed": 4}, m) == {"war_missed": (State.UNKNOWN, 4, "left")}
    m = member(wars={RAVENS: WarFacts(missed=[*missed(2, 2), *missed(1, left=True)])})
    assert found({"war_missed": 4}, m) == {"war_missed": (State.BROKEN, 4, "")}
    assert found({"war_missed": 6}, m) == {"war_missed": (State.MET, 4, "")}


def test_the_other_limits():
    w = WarFacts(cwl_missed=missed(1), loot=[{}, {}], repeats=[{}])
    m = member(wars={RAVENS: w}, districts=1, districts_unsure=2, strikes=2)
    rules = {"cwl_missed": 1, "war_loot": 2, "cwl_repeats": 2, "districts": 2, "strikes": 2}
    assert found(rules, m, facts(m, running=ALL)) == {
        "war_loot": (State.BROKEN, 2, ""),
        "cwl_missed": (State.BROKEN, 1, ""),
        "cwl_repeats": (State.MET, 1, ""),
        "districts": (State.UNKNOWN, 1, "unseen"),
        "strikes": (State.BROKEN, 2, ""),
    }


def test_a_ban_always_counts():
    m = member(banned=True, strikes=1)
    running = facts(m, running=ALL)
    assert found({"strikes": 3}, m, running) == {
        "strikes": (State.MET, 1, ""),
        "ban": (State.BROKEN, None, ""),
    }
    assert found({"war_missed": 4}, m, running)["ban"][0] is State.BROKEN  # also without a rule on strikes
    assert found({}, m, running) == {}


def test_away_for_too_long():
    m = member(last_seen=DURING - timedelta(days=16))
    assert found({"away": 14}, m, facts(m, running=ALL)) == {"away": (State.BROKEN, 16, "")}
    m = member(last_seen=DURING - timedelta(days=13, hours=23))
    assert found({"away": 14}, m, facts(m, running=ALL)) == {"away": (State.MET, 13, "")}


def test_nobody_is_away_from_before_the_bot_began_to_look():
    for last_seen in (None, DURING - timedelta(days=60)):
        m = member(last_seen=last_seen)
        got = found({"away": 14}, m, facts(m, running=ALL, followed=DURING - timedelta(days=3)))
        assert got == {"away": (State.MET, 3, "")}


def test_what_is_about_today_isnt_in_a_finished_season():
    m = member(last_seen=DURING - timedelta(days=60), strikes=3, banned=True, first_cwl_after=0)
    assert found({"away": 14, "strikes": 1, "cwl_wars": 1}, m) == {}


# ------------------------------------------------------------------ minimums


def wars(played: int, lineups: int | None = None) -> dict[str, WarFacts]:
    return {RAVENS: WarFacts(wars=played if lineups is None else lineups, played=played)}


LATE = SEASON.start + timedelta(days=7, hours=1)


def test_a_minimum_isnt_held_against_anybody_while_the_season_runs():
    m = member(wars=wars(2), opted_in=False)
    assert found({"wars": 4}, m, facts(m, running=ALL)) == {"wars": (State.OPEN, 2, "")}
    assert found({"wars": 2}, m, facts(m, running=ALL)) == {"wars": (State.MET, 2, "")}
    assert found({"wars": 4}, m) == {"wars": (State.BROKEN, 2, "opted")}


def test_a_war_that_began_in_the_season_and_isnt_over_keeps_it_open():
    m = member(wars=wars(3))
    assert found({"wars": 4}, m, facts(m, running=frozenset({"wars"})))["wars"][0] is State.OPEN


def test_nobody_is_blamed_for_wars_they_werent_picked_for():
    """Leaders pick the lineups. Whoever wants to be in wars can't do more."""
    for wants in (True, None):
        assert found({"wars": 4}, member(wars=wars(2), opted_in=wants))["wars"] == (
            State.UNKNOWN,
            2,
            "picked",
        )
    assert found({"wars": 4}, member(wars=wars(2), opted_in=False))["wars"] == (State.BROKEN, 2, "opted")


def test_a_war_without_an_attack_isnt_one_they_fought():
    m = member(wars=wars(played=2, lineups=4), opted_in=True)
    assert found({"wars": 4}, m)["wars"] == (State.BROKEN, 2, "idle")
    assert found({"wars": 2}, m)["wars"] == (State.MET, 2, "")


def test_nobody_is_blamed_for_wars_there_werent():
    few = member(wars=wars(2), war_chances=3, opted_in=False)
    assert found({"wars": 4}, few) == {"wars": (State.UNKNOWN, 2, "few")}


def test_nobody_is_blamed_for_what_the_bot_couldnt_see_before_it_followed_their_clan():
    """With a clan that's added, only the war and the Raid Weekend that are on are read."""
    rules, idle = {"wars": 4, "raids": 3}, {"wars": wars(1, lineups=4), "raids": {"w3": 6}}

    def since(days, **kw):
        m = member(**idle, **kw)
        return found(rules, m, facts(m, followed=SEASON.start + timedelta(days=days)))

    assert since(15) == {"wars": (State.UNKNOWN, 1, "partly"), "raids": (State.UNKNOWN, 1, "partly")}
    # At most three wars are over in the first week, and its Raid Weekend isn't.
    assert since(7) == {"wars": (State.UNKNOWN, 1, "partly"), "raids": (State.BROKEN, 1, "")}
    assert since(5) == {"wars": (State.BROKEN, 1, "idle"), "raids": (State.BROKEN, 1, "")}
    # Whoever joined after that has been seen all the time.
    joined = SEASON.start + timedelta(days=6)
    assert since(6, joined=joined) == {"wars": (State.BROKEN, 1, "idle"), "raids": (State.BROKEN, 1, "")}


def test_whoever_came_after_the_first_week_is_too_new_for_every_minimum():
    rules = {"wars": 4, "raids": 3, "games": 500, "wins": 30, "donations": 100, "points": 30}
    m = member(joined=LATE, wars=wars(1, lineups=4), opted_in=False, wins_most=3, points=0)
    assert {x[::2] for x in found(rules, m).values()} == {(State.UNKNOWN, "late")}
    m.joined = SEASON.start + timedelta(days=6)
    assert {x[0] for x in found(rules, m).values()} == {State.BROKEN}
    m = member(joined=LATE, points=30)
    assert found({"points": 30}, m)["points"][0] is State.MET  # and whoever made it all the same did


def test_raid_weekends_with_enough_attacks():
    m = member(raids={"w1": 6, "w2": 5, "w3": 1}, raid_chances=4)
    assert found({"raids": 3}, m)["raids"] == (State.MET, 3, "")
    assert found({"raids": 3, "raid_attacks": 5}, m)["raids"] == (State.BROKEN, 2, "")
    m.raid_chances = 2
    assert found({"raids": 3, "raid_attacks": 5}, m)["raids"] == (State.UNKNOWN, 2, "few")


def test_a_raid_weekend_without_an_attack_isnt_one_they_were_in():
    m = member(raids={"w1": 6, "w2": 0}, raid_chances=4)
    assert found({"raids": 2}, m)["raids"] == (State.BROKEN, 1, "")


def test_clan_games_only_count_for_whoever_was_there_from_first_to_last():
    m = member(games=320)
    assert found({"games": 500}, m)["games"] == (State.BROKEN, 320, "")
    m.games_whole = False
    assert found({"games": 500}, m)["games"] == (State.UNKNOWN, 320, "partly")
    assert found({"games": 300}, m)["games"][0] is State.MET


def test_a_season_without_clan_games_has_no_such_rule():
    m = member()
    assert found({"games": 500}, m, facts(m, games=None)) == {}


def test_low_town_halls_cant_raid_or_play_clan_games():
    m = member(town_hall=5)
    assert found({"games": 500, "raids": 4, "districts": 1}, m) == {"districts": (State.MET, 0, "")}


@pytest.mark.parametrize(("rule", "field"), [("donations", "donated"), ("points", "points")])
def test_counters_are_held_to_the_part_of_the_season_that_was_counted(rule, field):
    """Somebody who was elsewhere for a few days, or whose clan was added late, still has to do their part.
    They're only named if they'd be below it with twice their usual pace on the other days, too."""
    m = member(**{field: 89})
    assert found({rule: 100}, m)[rule] == (State.BROKEN, 89, "")
    assert found({rule: 100}, m, facts(m, running=ALL))[rule] == (State.OPEN, 89, "")
    m.counted = 0.9
    assert found({rule: 100}, m)[rule] == (State.UNKNOWN, 89, "partly")
    m = member(**{field: 81}, counted=0.9)  # and 9 for each tenth of the season
    assert found({rule: 100}, m)[rule] == (State.BROKEN, 81, "")
    m = member(**{field: 82}, counted=0.9)
    assert found({rule: 100}, m)[rule] == (State.UNKNOWN, 82, "partly")
    m = member(**{field: 0}, counted=0.7)
    assert found({rule: 100}, m)[rule] == (State.UNKNOWN, 0, "partly")  # too little of it to say anything


def test_attacks_won():
    m = member(wins=24, wins_most=29)
    assert found({"wins": 30}, m)["wins"] == (State.BROKEN, 24, "")
    m = member(wins=24, wins_most=30)
    assert found({"wins": 30}, m)["wins"] == (State.UNKNOWN, 24, "unseen")
    m = member(wins=24, wins_counted=0.9)
    assert found({"wins": 30}, m)["wins"] == (State.BROKEN, 24, "")
    m = member(wins=24, wins_counted=0.8)
    assert found({"wins": 30}, m)["wins"] == (State.UNKNOWN, 24, "partly")
    m = member(wins=0)  # never read
    assert found({"wins": 30}, m)["wins"] == (State.UNKNOWN, 0, "partly")


# ------------------------------------------------------------------ the three-star rate


def test_the_rate_goes_by_attacks_on_the_same_town_hall_unless_asked_otherwise():
    m = member(wars={RAVENS: WarFacts(hits=hits(even=(5, 2), up=(3, 3), down=(2, 2)))})
    assert found({"war_rate": 50}, m)["war_rate"] == (State.BROKEN, (2, 5), "")
    assert found({"war_rate": 50, "war_rate_on": "higher"}, m)["war_rate"] == (State.MET, (5, 8), "")
    assert found({"war_rate": 50, "war_rate_on": "all"}, m)["war_rate"] == (State.MET, (7, 10), "")


def test_the_rate_over_several_clans():
    m = member(wars={RAVENS: WarFacts(hits=hits((3, 1))), CROWS: WarFacts(hits=hits((3, 1)))})
    assert found({"war_rate": 50}, m)["war_rate"] == (State.BROKEN, (2, 6), "")


def test_a_few_attacks_say_nothing_about_a_rate():
    m = member(wars={RAVENS: WarFacts(hits=hits((ENOUGH_ATTACKS - 1, 0)))})
    assert found({"war_rate": 50}, m)["war_rate"] == (State.UNKNOWN, (0, ENOUGH_ATTACKS - 1), "attacks")
    m = member(wars={RAVENS: WarFacts(hits=hits((2, 2)))})
    assert found({"war_rate": 50}, m)["war_rate"][0] is State.MET


def test_a_rate_of_just_what_is_asked_for_is_enough():
    m = member(wars={RAVENS: WarFacts(hits=hits((8, 4)))})
    assert found({"war_rate": 50}, m)["war_rate"] == (State.MET, (4, 8), "")
    assert found({"war_rate": 51}, m)["war_rate"][0] is State.BROKEN


@pytest.mark.parametrize("still_on", ["wars", "cwl"])
def test_a_rate_can_still_change_in_the_wars_after_the_season(still_on):
    m = member(wars={RAVENS: WarFacts(hits=hits((8, 1)))})
    after = facts(m, running=frozenset({still_on}), now=AFTER)
    assert found({"war_rate": 50}, m, after)["war_rate"][0] is State.OPEN


def test_a_rate_can_still_change_while_the_season_runs():
    m = member(wars={RAVENS: WarFacts(hits=hits((6, 2)))})
    assert found({"war_rate": 50}, m, facts(m, running=ALL))["war_rate"][0] is State.OPEN


# ------------------------------------------------------------------ ready for CWL


def test_wars_before_a_first_cwl():
    m = member(first_cwl_after=0)
    running = facts(m, running=ALL)
    assert found({"cwl_wars": 1}, m, running)["cwl_wars"] == (State.OPEN, 0, "")
    assert found({"cwl_wars": 1}, member(first_cwl_after=1), running)["cwl_wars"][0] is State.MET
    assert found({"cwl_wars": 1}, member(first_cwl_after=None), running) == {}  # they've played one


def test_no_rules_no_findings():
    assert judge({}, member(banned=False), facts()) == []


def test_findings_come_in_the_order_of_the_forms():
    m = member(town_hall=17, strikes=1)
    rules = {"strikes": 3, "wins": 30, "wars": 4, "town_hall": 17, "keep": ["town_hall"], "games": 1}
    assert [x.rule for x in judge(clean(rules), m, facts(m, running=ALL))] == [
        "town_hall",
        "wars",
        "games",
        "wins",
        "strikes",
    ]
