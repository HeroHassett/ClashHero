"""The rules of a push event: who was in the clan at which reset, who counts, who wins what."""

import random
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise, permutations, product

import pytest

from clashhero.repos import push_rules as rules
from clashhero.repos.push_rules import (
    ASK,
    COUNT,
    COUNTS,
    DAY,
    GRACE,
    LONG_GAP,
    OUT,
    SKIP,
    Bracket,
    Entrant,
    Facts,
    Line,
    Move,
    Part,
    PushEvent,
    Standings,
)
from clashhero.utils.seasons import Window

SEASON = Window("2026-11-30", datetime(2026, 11, 30, 5, tzinfo=UTC), datetime(2026, 12, 28, 5, tzinfo=UTC))
END = SEASON.end
HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)


def dec(day, hour=5, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


def joined(at):
    return Move(True, at)


def left(at):
    return Move(False, at)


# ------------------------------------------------------------------ resets


def test_a_season_has_28_resets_a_day_apart():
    got = rules.resets(SEASON)
    assert len(got) == 28
    assert got[0] == dec(1)  # the reset the season starts with ends the one before
    assert got[-1] == END
    assert {b - a for a, b in pairwise(got)} == {DAY}


@pytest.mark.parametrize(
    "days_required, before",
    [(1, END), (2, dec(27)), (14, dec(15)), (28, dec(1)), (0, None)],
)
def test_the_last_moment_to_join(days_required, before):
    assert rules.last_join(SEASON, days_required) == before


def test_joining_before_the_last_moment_still_reaches_the_days():
    for days in range(1, 29):
        before = rules.last_join(SEASON, days)
        assert sum(r >= before for r in rules.resets(SEASON)) == days


# ------------------------------------------------------------------ in the clan at a reset

RESET = dec(10)


def present(*moves, in_clan=False, known_from=SEASON.start, known_until=END + HOUR, gaps=()):
    """Whether a player with these moves was in the clan at RESET (Dec 10, 05:00)."""
    return rules.present(RESET, moves, in_clan, known_from=known_from, known_until=known_until, gaps=gaps)


def test_a_reset_before_the_bot_read_the_clan_cant_be_told():
    assert present(joined(dec(5)), known_from=RESET + SECOND) is None
    assert present(joined(dec(5)), known_from=RESET) is True


def test_a_reset_after_the_clans_last_read_cant_be_told():
    assert present(joined(dec(5)), known_until=RESET - SECOND) is None
    assert present(joined(dec(5)), known_until=RESET) is True
    assert present(in_clan=True, known_until=RESET - SECOND, gaps=[(dec(10, 4), dec(10, 6))]) is None


def test_the_last_move_before_the_reset_decides():
    assert present(left(dec(3)), joined(dec(5)), left(dec(12))) is True
    assert present(joined(dec(3)), left(dec(5)), joined(dec(12))) is False
    # What the member list says now doesn't matter once there's a move.
    assert present(joined(dec(5)), in_clan=False) is True
    assert present(left(dec(5)), in_clan=True) is False


def test_a_move_exactly_at_the_reset_is_before_it():
    assert present(left(dec(5)), joined(RESET)) is True
    assert present(joined(dec(5)), left(RESET)) is False
    assert present(joined(dec(5)), left(RESET), joined(dec(10, 5, 1))) is True  # back a minute after it
    assert present(joined(dec(5)), left(RESET + SECOND)) is True


def test_without_an_earlier_move_the_next_one_tells():
    assert present(left(dec(12)), joined(dec(14)), in_clan=False) is True  # they were there to leave
    assert present(joined(dec(12)), left(dec(14)), in_clan=True) is False


def test_without_any_move_the_last_member_list_tells():
    assert present(in_clan=True) is True
    assert present(in_clan=False) is False


@pytest.mark.parametrize("earlier", [(), (left(dec(5)),)], ids=["first seen", "back again"])
def test_a_join_up_to_three_minutes_after_the_reset_counts(earlier):
    assert present(*earlier, joined(dec(10, 5, 1))) is True
    assert present(*earlier, joined(dec(10, 5, 3))) is True
    assert present(*earlier, joined(dec(10, 5, 3, 1))) is False
    assert present(*earlier, joined(dec(10, 5, 1)), left(dec(12))) is True


def test_only_the_next_move_can_be_a_late_seen_join():
    # Two leaves in a row (a join the bot missed): the join after them says nothing about the reset.
    assert present(left(dec(5)), left(dec(10, 5, 1)), joined(dec(10, 5, 2))) is False


# ------------------------------------------------------------------ gaps between two reads

GAP = (dec(10, 3), dec(10, 7))


def test_in_a_gap_someone_there_before_and_after_was_there():
    assert present(in_clan=True, gaps=[GAP]) is True
    assert present(joined(dec(5)), left(dec(12)), gaps=[GAP]) is True


def test_in_a_gap_someone_who_came_or_went_in_it_cant_be_told():
    assert present(left(GAP[1]), gaps=[GAP]) is None
    assert present(joined(GAP[1]), in_clan=True, gaps=[GAP]) is None
    assert present(left(GAP[1]), joined(dec(12)), gaps=[GAP]) is None


def test_in_a_gap_someone_who_wasnt_there_before_cant_be_told():
    assert present(left(dec(5)), gaps=[GAP]) is None
    assert present(in_clan=False, gaps=[GAP]) is None


def test_a_move_the_gap_started_after_isnt_in_it():
    assert present(joined(GAP[0]), gaps=[GAP]) is True  # seen by the read before the gap


def test_a_gap_that_starts_at_the_reset_doesnt_hide_it():
    assert present(left(dec(10, 7)), gaps=[(RESET, dec(10, 7))]) is True
    assert present(joined(dec(10, 7)), gaps=[(RESET, dec(10, 7))]) is False


def test_a_gap_that_ends_at_the_reset_hides_it():
    assert present(left(RESET), gaps=[(dec(10, 3), RESET)]) is None
    assert present(joined(RESET), gaps=[(dec(10, 3), RESET)]) is None


def test_a_gap_elsewhere_changes_nothing():
    before, after = (dec(8, 3), dec(8, 7)), (dec(12, 3), dec(12, 7))
    assert present(left(before[1]), gaps=[before, after]) is False
    assert present(left(after[1]), gaps=[before, after]) is True
    assert present(left(GAP[1]), gaps=[before, GAP, after]) is None


def test_a_join_right_after_the_reset_that_ends_a_gap_cant_be_told():
    assert present(joined(dec(10, 5, 1)), gaps=[(dec(10, 4), dec(10, 5, 1))]) is None


def maybe_there(*moves, in_clan=False, known_from=SEASON.start, gaps=(GAP,)):
    """Whether a list of who was in the clan at RESET should name a player with these moves."""
    return rules.maybe_there(RESET, moves, in_clan, known_from=known_from, known_until=END, gaps=gaps)


def test_a_list_names_everyone_who_was_there_or_may_have_been():
    assert maybe_there(in_clan=True, gaps=()) and maybe_there(left(dec(12)), gaps=())
    assert not maybe_there(joined(dec(12)), gaps=()) and not maybe_there(left(dec(5)), gaps=())
    assert maybe_there(joined(GAP[1]))  # came during the gap: before the reset or after it
    assert maybe_there(left(GAP[1]), joined(dec(12)))
    assert maybe_there(joined(dec(12)), known_from=dec(11))  # linked since


def test_a_list_leaves_out_who_was_first_seen_coming_after_a_gap():
    """They weren't there on either side of it. In a few weeks that's everyone who ever visited."""
    for moves in ([joined(dec(12))], [joined(dec(12)), left(dec(13))], [left(dec(5)), joined(dec(12))]):
        assert present(*moves, gaps=[GAP]) is None and not maybe_there(*moves)
    # The first minutes after a reset still count as the reset, with a gap or without.
    short = [(RESET - HOUR, RESET + SECOND)]
    assert maybe_there(joined(RESET + GRACE), gaps=short)
    assert not maybe_there(joined(RESET + GRACE + SECOND), gaps=short)


def test_only_gaps_the_grace_doesnt_cover_have_to_be_noted():
    # Reads are a minute or two apart. After a longer wait, a join before the reset is still seen
    # within the grace, or the wait was a gap.
    assert timedelta(minutes=2) < LONG_GAP <= GRACE
    assert present(joined(RESET + LONG_GAP)) is True


# ------------------------------------------------------------------ who counts

LAST_GAP = (END - HOUR, END + HOUR)  # nobody read the clan around the season's last reset


def dollars(amount):
    return (Part("$", amount * 100),)


def ranges(*boxes):
    """Brackets from (first, last, dollars)."""
    return tuple(Bracket(first, last, dollars(n)) for first, last, n in boxes)


def push(days=14, clan=(), ranks=()):
    """An event with these days and prizes, each (first, last, dollars)."""
    return PushEvent(1, 10, "#C", SEASON, days, ranges(*clan), ranges(*ranks), 20, 30)


def facts(
    *players, as_of=END, official=True, known_from=SEASON.start, known_until=END + HOUR, gaps=(), others=()
):
    return Facts(as_of, official, known_from, known_until, tuple(gaps), players, others=tuple(others))


def status(*moves, days=14, decision=None, in_clan=True, **seen):
    """(status, why, days, unseen, left) of a player with these moves: at the season's end, with 14
    days required, unless told otherwise."""
    alice = Entrant("#A", "Alice", moves, in_clan, decision=decision)
    return rules.status_of(push(days), facts(alice, **seen), alice)


def test_a_player_there_all_season_counts():
    assert status() == (COUNTS, "", 28, 0, 0)


def test_a_player_never_seen_in_the_clan_is_out():
    # Leaders can add anyone by tag: no join, no leave and not on the member list.
    assert status(in_clan=False) == (OUT, "days", 0, 0, 0)
    assert status(in_clan=False, days=0) == (OUT, "left", 0, 0, 0)


def test_days_exactly_the_requirement_are_enough():
    assert status(joined(dec(14, 12))) == (COUNTS, "", 14, 0, 0)
    assert status(joined(dec(15, 12))) == (OUT, "days", 13, 0, 0)


def test_the_resets_still_to_come_count_as_reachable():
    assert status(joined(dec(14, 12)), as_of=dec(20)) == (COUNTS, "", 6, 0, 8)
    assert status(joined(dec(15, 12)), as_of=dec(20)) == (OUT, "days", 5, 0, 8)


def test_a_player_who_left_at_the_last_reset_is_out_even_with_enough_days():
    assert status(left(END), in_clan=False) == (OUT, "left", 27, 0, 0)
    assert status(left(END + SECOND), in_clan=False) == (COUNTS, "", 28, 0, 0)


def test_a_player_not_in_the_clan_at_an_earlier_reset_is_out_as_of_it():
    away = left(dec(19, 12)), joined(dec(20, 12))
    assert status(*away, as_of=dec(20)) == (OUT, "left", 19, 0, 8)
    assert status(*away, as_of=dec(21)) == (COUNTS, "", 20, 0, 7)


def test_leaders_are_asked_when_the_last_reset_cant_be_told():
    assert status(left(LAST_GAP[1]), gaps=[LAST_GAP]) == (ASK, "unseen", 27, 1, 0)
    assert status(known_until=END - SECOND) == (ASK, "unseen", 27, 1, 0)  # not read since


def test_leaders_are_asked_when_days_nobody_saw_decide():
    assert status(known_from=dec(16)) == (ASK, "days_unseen", 13, 15, 0)
    assert status(known_from=dec(15)) == (COUNTS, "", 14, 14, 0)  # enough without them


def test_a_player_the_unseen_days_cant_save_is_out():
    # Dec 1 and 2 weren't seen, Dec 3 was; then away until the 17th or 18th.
    away = left(dec(3, 12))
    assert status(away, joined(dec(17, 12)), known_from=dec(3)) == (ASK, "days_unseen", 12, 2, 0)
    assert status(away, joined(dec(18, 12)), known_from=dec(3)) == (OUT, "days", 11, 2, 0)


def test_too_few_days_come_before_anything_about_the_last_reset():
    late = joined(dec(20, 12))
    assert status(late, left(dec(24, 12))) == (OUT, "days", 4, 0, 0)  # gone too
    assert status(late, left(LAST_GAP[1]), gaps=[LAST_GAP]) == (OUT, "days", 7, 1, 0)  # or not seen


def test_the_last_reset_comes_before_unseen_days():
    gone, unseen = left(dec(27, 12)), left(LAST_GAP[1])
    assert status(gone, known_from=dec(16)) == (OUT, "left", 12, 15, 0)
    assert status(unseen, known_from=dec(16), gaps=[LAST_GAP]) == (ASK, "unseen", 12, 16, 0)


def test_without_a_day_requirement_only_the_last_reset_counts():
    assert status(joined(dec(27, 12)), days=0) == (COUNTS, "", 1, 0, 0)
    assert status(left(dec(27, 12)), days=0) == (OUT, "left", 27, 0, 0)


def test_the_leaders_decision_beats_every_rule():
    # "count" and "skip" is what's stored.
    assert status(left(dec(5, 12)), decision="count") == (COUNTS, "decision", 5, 0, 0)
    assert status(decision="skip") == (OUT, "decision", 28, 0, 0)
    unseen = {"gaps": [LAST_GAP]}
    assert status(left(LAST_GAP[1]), decision="count", **unseen) == (COUNTS, "decision", 27, 1, 0)
    assert status(left(LAST_GAP[1]), decision="skip", **unseen) == (OUT, "decision", 27, 1, 0)


def rule_states(*moves, days=14, in_clan=True, **seen):
    """How a player with these moves stands with the days and with the last reset."""
    alice = Entrant("#A", "Alice", moves, in_clan)
    got = rules.attendance(push(days), facts(alice, **seen), alice)
    return rules.rule_states(push(days), list(got.values()))


def test_every_rule_of_the_clan_is_judged_by_itself():
    kept, broken, reachable, unknown = rules.KEPT, rules.BROKEN, rules.REACHABLE, rules.UNKNOWN
    assert rule_states() == (kept, kept)
    assert rule_states(joined(dec(20, 12)), left(dec(24, 12)), in_clan=False) == (broken, broken)
    assert rule_states(left(END), in_clan=False) == (kept, broken)
    assert rule_states(joined(dec(20, 12))) == (broken, kept)
    assert rule_states(joined(dec(14, 12)), as_of=dec(20)) == (reachable, kept)
    assert rule_states(joined(dec(15, 12)), as_of=dec(20)) == (broken, kept)  # 13 at most
    assert rule_states(known_from=dec(16), gaps=[LAST_GAP]) == (unknown, kept)
    assert rule_states(left(LAST_GAP[1]), known_from=dec(16), gaps=[LAST_GAP]) == (unknown, unknown)
    assert rule_states(joined(dec(27, 12)), days=0) == (kept, kept)


def test_a_players_status_follows_from_the_rules():
    """Out as soon as one is broken, and up to the leaders while one can't be told."""
    random.seed(7)
    for _ in range(400):
        moments = sorted(random.sample(range(1, 28 * 24), random.randint(0, 5)))
        first = random.random() < 0.5
        moves = [Move(first ^ bool(i % 2), SEASON.start + HOUR * h) for i, h in enumerate(moments)]
        days, as_of = random.choice([0, 5, 14, 28]), dec(random.randint(2, 28))
        seen = {
            "as_of": as_of,
            "known_from": random.choice([SEASON.start, dec(9)]),
            "known_until": as_of + HOUR,
            "gaps": [LAST_GAP],
            "in_clan": moves[-1].joined if moves else first,
        }
        enough, there = rule_states(*moves, days=days, **seen)
        got = status(*moves, days=days, **seen)[0]
        if rules.BROKEN in (enough, there):
            assert got == OUT
        elif rules.UNKNOWN in (enough, there):
            assert got == ASK
        else:
            assert got == COUNTS


def test_the_place_a_player_who_is_out_would_have():
    alice = Entrant("#A", "Alice", in_clan=True, rank=1, trophies=5500)
    late = Entrant("#L", "Late", (joined(dec(20, 12)),), True, rank=2, trophies=5400)
    skipped = Entrant("#S", "Skipped", in_clan=True, rank=3, trophies=5300, decision=SKIP)
    low = Entrant("#N", "Not ranked", in_clan=True)
    event = push(14, [(1, 1, 50), (2, 3, 20)])
    known = facts(skipped, late, alice, low)
    assert [x.entrant.tag for x in rules.evaluate(event, known).running] == ["#A"]
    line = rules.if_counted(event, known, late)
    assert (line.place, line.place_prize) == (2, dollars(20))
    assert rules.if_counted(event, known, skipped).place == 2  # Late is still out
    assert rules.if_counted(event, known, alice).place == 1  # nothing changes for who counts
    assert rules.if_counted(event, known, low) is None


# ------------------------------------------------------------------ prizes

GOLD_PASS = (Part(text="Gold Pass"),)
SCENERY = (Part(text="Scenery"),)


def test_the_innermost_range_holds_the_prize():
    top_ten = ranges((1, 10, 10), (1, 1, 50))
    assert [rules.prize_for(top_ten, n) for n in (1, 2, 10)] == [dollars(50), dollars(10), dollars(10)]
    assert rules.prize_for(top_ten[::-1], 1) == dollars(50)  # in whatever order they're typed


def test_a_range_inside_a_range_inside_a_range():
    box = ranges((1, 100, 5), (1, 10, 10), (3, 3, 50))
    got = {n: rules.prize_for(box, n) for n in (1, 2, 3, 4, 10, 11, 100)}
    ten, five = dollars(10), dollars(5)
    assert got == {1: ten, 2: ten, 3: dollars(50), 4: ten, 10: ten, 11: five, 100: five}


def test_no_prize_outside_the_ranges():
    box = ranges((2, 3, 20), (5, 10, 10))
    assert [n for n in range(13) if rules.prize_for(box, n)] == [2, 3, 5, 6, 7, 8, 9, 10]
    assert rules.prize_for(box, 4) == ()
    assert rules.prize_for((), 1) == ()


def test_prizes_that_arent_money():
    box = (Bracket(1, 3, GOLD_PASS), Bracket(1, 1, dollars(50) + GOLD_PASS))
    assert rules.prize_for(box, 1) == dollars(50) + GOLD_PASS
    assert rules.prize_for(box, 2) == GOLD_PASS
    assert rules.resolved(box) == (Bracket(1, 1, dollars(50) + GOLD_PASS), Bracket(2, 3, GOLD_PASS))


def test_a_worse_place_that_gets_more_money_is_noticed():
    first, second, third = (Bracket(n, n, dollars(d)) for n, d in ((1, 1400), (2, 2300), (3, 3200)))
    assert rules.upside_down([first, second, third]) == (first, second)
    assert rules.upside_down([third, Bracket(1, 2, dollars(40))]) == (Bracket(1, 2, dollars(40)), third)
    # As each place really gets it: "Top 10 $60" gives the 2nd $60, and "1st $50" the 1st only $50.
    assert rules.upside_down([Bracket(1, 10, dollars(60)), Bracket(1, 1, dollars(50))]) == (
        Bracket(1, 1, dollars(50)),
        Bracket(2, 10, dollars(60)),
    )
    # The same or less is fine, a gap is, and what can't be compared is too.
    euros = Bracket(2, 2, (Part("€", 9900),))
    for box in (
        [Bracket(1, 1, dollars(50)), Bracket(2, 2, dollars(50)), Bracket(5, 10, dollars(10))],
        [Bracket(1, 1, dollars(50)), euros],
        [Bracket(1, 1, dollars(5) + GOLD_PASS), Bracket(2, 2, dollars(10))],
        [Bracket(1, 1, GOLD_PASS), Bracket(2, 2, dollars(10))],
        [],
    ):
        assert rules.upside_down(box) is None, box


@pytest.mark.parametrize(
    "typed, shown",
    [
        (ranges((1, 10, 10), (1, 1, 50)), ranges((1, 1, 50), (2, 10, 10))),
        (
            ranges((1, 100, 25), (1, 250, 20), (1, 500, 15), (1, 1000, 10)),
            ranges((1, 100, 25), (101, 250, 20), (251, 500, 15), (501, 1000, 10)),
        ),
        (
            ranges((1, 100, 5), (1, 10, 10), (3, 3, 50)),
            ranges((1, 2, 10), (3, 3, 50), (4, 10, 10), (11, 100, 5)),
        ),
        (ranges((1, 10, 10), (10, 10, 30)), ranges((1, 9, 10), (10, 10, 30))),
        (ranges((20, 20, 5), (5, 10, 10), (1, 1, 50)), ranges((1, 1, 50), (5, 10, 10), (20, 20, 5))),
        ((), ()),
    ],
    ids=["in a range", "global ranks", "two deep", "at the end", "apart", "none"],
)
def test_prizes_are_shown_as_ranges_that_dont_overlap(typed, shown):
    assert rules.resolved(typed) == shown


def test_money_in_the_same_unit_is_added():
    assert rules.add_up(dollars(50), dollars(20)) == dollars(70)
    assert rules.add_up((Part("€", 1050),), (Part("€", 50),), (Part("€", 5),)) == (Part("€", 1105),)


def test_currencies_are_never_mixed():
    units = ["$", "US$", "USD", "€", "EUR", "£", "GBP"]
    fifty = [(Part(unit, 5000),) for unit in units]
    assert rules.add_up(*fifty) == tuple(Part(unit, 5000) for unit in units)
    assert rules.add_up(*fifty, *fifty[::-1]) == tuple(Part(unit, 10000) for unit in units)


def test_things_are_listed_and_the_same_one_is_counted():
    assert rules.add_up(GOLD_PASS, SCENERY) == GOLD_PASS + SCENERY
    assert rules.add_up(GOLD_PASS, SCENERY, GOLD_PASS) == (Part(text="Gold Pass", count=2), *SCENERY)
    two, three = (Part(text="Gold Pass", count=2),), (Part(text="Gold Pass", count=3),)
    assert rules.add_up(two, GOLD_PASS) == rules.add_up(GOLD_PASS, two) == three


def test_a_prize_of_several_parts_adds_up_in_the_order_seen():
    assert rules.add_up(dollars(50) + GOLD_PASS, dollars(20)) == dollars(70) + GOLD_PASS
    assert rules.add_up(GOLD_PASS, dollars(20) + GOLD_PASS) == (Part(text="Gold Pass", count=2), *dollars(20))


def test_nothing_adds_up_to_nothing():
    assert rules.add_up() == ()
    assert rules.add_up((), ()) == ()
    assert rules.add_up((), dollars(20)) == dollars(20)


@pytest.mark.parametrize(
    "prize, text",
    [
        (dollars(70), "$70"),
        (dollars(1250), "$1,250"),
        ((Part("$", 1050),), "$10.50"),
        ((Part("$", 5),), "$0.05"),
        ((Part("$", 123456789),), "$1,234,567.89"),
        ((Part("€", 5000),), "€50"),
        ((Part("£", 5000),), "£50"),
        ((Part("US$", 5000),), "US$50"),
        ((Part("USD", 5000),), "50 USD"),
        ((Part("EUR", 125000),), "1,250 EUR"),
        ((Part("GBP", 1050),), "10.50 GBP"),
        (GOLD_PASS, "Gold Pass"),
        ((Part(text="Gold Pass", count=2),), "2 × Gold Pass"),
        (dollars(70) + (Part("USD", 5000), Part(text="Gold Pass", count=2)), "$70 + 50 USD + 2 × Gold Pass"),
        ((), "–"),
    ],
)
def test_how_a_prize_reads(prize, text):
    assert rules.prize_text(prize) == text


# ------------------------------------------------------------------ standings

EVENT = push(clan=[(1, 1, 50), (2, 2, 40), (3, 3, 30)], ranks=[(1, 100, 25), (1, 250, 20)])
UNSURE = left(LAST_GAP[1])  # with LAST_GAP: gone before or after the last reset, so leaders decide


def player(name, rank, *moves, trophies=None, **more):
    """A player in the clan all season unless told otherwise, one trophy less for each rank."""
    if trophies is None and rank is not None:
        trophies = 6000 - rank
    return Entrant(f"#{name[0]}", name, moves, True, rank, trophies, **more)


def table(standings):
    """(place, name, place prize, rank prize) of everyone in the ranking."""
    text = rules.prize_text
    return [(x.place, x.entrant.name, text(x.place_prize), text(x.rank_prize)) for x in standings.lines]


def names(lines):
    return [x.entrant.name for x in lines]


def test_prizes_by_place_and_by_global_rank():
    season = facts(player("Dave", 2044), player("Bob", 219), player("Alice", 90), player("Carol", 551))
    assert table(rules.evaluate(EVENT, season)) == [
        (1, "Alice", "$50", "$25"),
        (2, "Bob", "$40", "$20"),
        (3, "Carol", "$30", "–"),
        (4, "Dave", "–", "–"),
    ]


def test_everyone_below_a_player_who_is_out_moves_up():
    alice = player("Alice", 90, left(dec(27, 12)))
    got = rules.evaluate(EVENT, facts(alice, player("Bob", 219), player("Carol", 551)))
    assert got.lines[0] == Line(alice, OUT, "left", 27, 0, 0)  # no place, no prizes
    assert table(got)[1:] == [(1, "Bob", "$50", "$20"), (2, "Carol", "$40", "–")]


def test_an_undecided_player_keeps_their_place_or_is_skipped():
    season = facts(player("Alice", 90, UNSURE), player("Bob", 219), player("Carol", 551), gaps=[LAST_GAP])
    kept = rules.evaluate(EVENT, season)
    assert table(kept) == [
        (1, "Alice", "$50", "$25"),
        (2, "Bob", "$40", "$20"),
        (3, "Carol", "$30", "–"),
    ]
    assert rules.evaluate(EVENT, season, "keep") == kept
    skipped = rules.evaluate(EVENT, season, undecided="skip")
    assert table(skipped) == [
        (None, "Alice", "–", "–"),
        (1, "Bob", "$50", "$20"),
        (2, "Carol", "$40", "–"),
    ]
    assert names(kept.undecided) == names(skipped.undecided) == ["Alice"]
    assert not skipped.out  # passed over, but not ruled out


def test_the_bots_own_ranking_goes_by_trophies():
    # Correcting a player's trophies later re-ranks only them, so a rank can be off.
    season = facts(
        player("Alice", 200, trophies=5500), player("Bob", 210, trophies=5600), official=False, as_of=dec(20)
    )
    assert names(rules.evaluate(EVENT, season).lines) == ["Bob", "Alice"]


def test_the_official_ranking_goes_by_rank():
    # The game has broken the ties itself.
    season = facts(player("Alice", 201, trophies=5500), player("Bob", 200, trophies=5500))
    assert names(rules.evaluate(EVENT, season).lines) == ["Bob", "Alice"]
    odd = facts(player("Alice", 200, trophies=5500), player("Bob", 210, trophies=5600))
    assert names(rules.evaluate(EVENT, odd).lines) == ["Alice", "Bob"]


def test_equal_trophies_go_by_rank_then_name_then_tag():
    tied = [
        player("dave", 7, trophies=5500),
        player("Erin", 7, trophies=5500),
        player("Alice", 8, trophies=5500),
        replace(player("Erin", 7, trophies=5500), tag="#A"),
    ]
    for order in permutations(tied):
        got = rules.evaluate(EVENT, facts(*order, official=False))
        assert [(x.entrant.name, x.entrant.tag) for x in got.lines] == [
            ("dave", "#d"),
            ("Erin", "#A"),
            ("Erin", "#E"),
            ("Alice", "#A"),
        ]


def test_players_not_in_the_ranking_are_listed_apart():
    bob, carol = player("Bob", None), player("Carol", None, legend_one=True)  # she wasn't read last night
    got = rules.evaluate(EVENT, facts(bob, player("Alice", 90), carol))
    assert names(got.lines) == ["Alice"]
    assert got.unranked == (bob, carol)


def test_before_the_first_standings_nobody_is_ranked():
    everyone = player("Alice", 90), player("Bob", None)
    assert rules.evaluate(EVENT, facts(*everyone, as_of=None, official=False)) == Standings((), everyone)


def test_who_has_a_place_who_wins_and_who_is_out():
    season = facts(
        player("Alice", 219, decision=SKIP),
        player("Bob", 300),
        player("Carol", 400, UNSURE),
        player("Dave", 500),
        player("Erin", 600),
        gaps=[LAST_GAP],
    )
    got = rules.evaluate(push(clan=[(1, 1, 50), (3, 3, 30)]), season)
    assert names(got.running) == ["Bob", "Carol", "Dave", "Erin"]
    assert names(got.winners) == ["Bob", "Dave"]
    assert names(got.undecided) == ["Carol"]
    assert names(got.out) == ["Alice"]


# ------------------------------------------------------------------ members who aren't in the event


def would_be(event, season):
    """(place, name, place prize, rank prize) of the ranked members leaders may have forgotten."""
    return table(rules.outside(event, season))


def test_a_member_who_isnt_in_the_event_is_placed_as_if_they_were():
    alice, bob, carol = player("Alice", 90), player("Bob", 219), player("Carol", 551)
    season = facts(alice, carol, others=[bob])
    assert would_be(EVENT, season) == [(2, "Bob", "$40", "$20")]
    # It only says so: the event's own players keep their places.
    assert table(rules.evaluate(EVENT, season)) == [(1, "Alice", "$50", "$25"), (2, "Carol", "$40", "–")]


def test_a_forgotten_player_whose_days_arent_certain_stays_undecided():
    season = facts(player("Alice", 90), others=[player("Bob", 219, UNSURE)], gaps=[LAST_GAP])
    (bob,) = rules.outside(EVENT, season).lines
    assert (bob.status, bob.why, bob.place) == (ASK, "unseen", 2)


def test_who_dropped_out_of_legend_one_isnt_a_forgotten_player_while_the_season_runs():
    """The leagues change on Mondays, and until the next reset the ranking is from before."""
    others = [player("Bob", 219, legend_one=False), player("Carol", 551, legend_one=True)]
    monday = facts(player("Alice", 90), others=others, as_of=dec(14), known_until=dec(14, 6), official=False)
    assert [(x.entrant.name, x.place) for x in rules.outside(EVENT, monday).lines] == [("Carol", 2)]
    # Once it's over, the rank they finished with is what counts.
    over = facts(player("Alice", 90), others=others)
    assert [x.entrant.name for x in rules.outside(EVENT, over).lines] == ["Bob", "Carol"]


def test_guests_who_came_after_a_gap_arent_forgotten_players():
    """Nor do they take the place of someone who may have been there."""
    guest = player("Guest", 100, joined(END + 3 * HOUR), left(END + 4 * HOUR))
    others = [guest, player("Bob", 219, UNSURE)]
    season = facts(player("Alice", 90), others=others, gaps=[LAST_GAP], known_until=END + 5 * HOUR)
    (bob,) = rules.outside(EVENT, season).lines
    assert (bob.entrant.name, bob.status, bob.place) == ("Bob", ASK, 2)


def test_a_forgotten_player_who_doesnt_qualify_has_no_place():
    late = player("Bob", 219, joined(dec(20, 12)))
    (bob,) = rules.outside(EVENT, facts(player("Alice", 90), others=[late])).lines
    assert (bob.status, bob.why, bob.place, bob.wins) == (OUT, "days", None, False)


def test_several_forgotten_players_get_the_places_they_would_have_together():
    """What they're promised is what adding all of them gives: nobody wins the prize of someone ahead."""
    event_players = player("Alice", 90), player("Carol", 551)
    forgotten = player("Bob", 219), player("Dave", 300), player("Erin", 400)
    promised = would_be(EVENT, facts(*event_players, others=forgotten))
    assert promised == [(2, "Bob", "$40", "$20"), (3, "Dave", "$30", "–"), (4, "Erin", "–", "–")]
    added = table(rules.evaluate(EVENT, facts(*event_players, *forgotten)))
    assert promised == [x for x in added if x[1] in ("Bob", "Dave", "Erin")]


def next_in_line(event, season):
    return [e.name for e in rules.next_in_line(event, rules.outside(event, season))]


def test_a_forgotten_player_isnt_hidden_by_the_others_ahead():
    """Leaders may have left those out on purpose: added alone, Erin would be 2nd."""
    late = player("Late", 95, joined(dec(20, 12)))  # doesn't qualify, so she takes nobody's place
    forgotten = [late, player("Bob", 219), player("Dave", 300), player("Erin", 400)]
    season = facts(player("Alice", 90), player("Carol", 551), others=forgotten)
    assert next_in_line(EVENT, season) == ["Erin"]  # Bob and Dave win a prize either way
    one = push(clan=[(1, 1, 50)])
    assert next_in_line(one, season) == []  # 2nd at best, and there's no prize for that


def test_after_the_season_only_who_was_there_at_its_last_reset_can_be_forgotten():
    season = facts(
        player("Alice", 90),
        others=[
            replace(player("Bob", 219, left(END + DAY)), in_clan=False),  # gone since
            player("Carol", 300, joined(END + HOUR)),  # new since
            replace(player("Dave", 400, left(END - HOUR)), in_clan=False),
            player("Erin", 500, left(END - HOUR), joined(END + HOUR)),  # back since
        ],
        known_until=END + 2 * DAY,
    )
    assert names(rules.outside(EVENT, season).lines) == ["Bob"]


def test_while_the_season_runs_whoever_is_in_the_clan_can_still_qualify():
    new = player("Bob", 219, joined(dec(10, 12)))
    season = facts(player("Alice", 90), others=[new], as_of=dec(10), official=False, known_until=dec(10, 13))
    (bob,) = rules.outside(EVENT, season).lines
    assert (bob.status, bob.why) == (OUT, "left")  # not there at the last reset, but can be at the next


def test_legend_one_members_without_a_rank_are_named_while_the_season_runs():
    legend, titan = player("Bob", None, legend_one=True), player("Carol", None, legend_one=False)
    running = {"official": False, "others": [legend, titan]}
    first = facts(player("Alice", None), as_of=None, known_until=dec(1, 4), **running)
    assert rules.outside(EVENT, first) == Standings((), (legend,))
    later = facts(player("Alice", 90), as_of=dec(10), known_until=dec(10, 6), **running)
    assert rules.outside(EVENT, later) == Standings((), (legend,))
    # Read after the season, a member's league is the next season's.
    assert rules.outside(EVENT, facts(player("Alice", 90), others=[legend])) == Standings((), ())


# ------------------------------------------------------------------ when the winners can be posted


def undecided_third(event):
    """Alice and Bob count, Carol is undecided in 3rd, Dave and Erin count below her."""
    return rules.undecided_matter(
        event,
        facts(
            player("Alice", 300),
            player("Bob", 400),
            player("Carol", 500, UNSURE),
            player("Dave", 600),
            player("Erin", 700),
            gaps=[LAST_GAP],
        ),
    )


def test_an_undecided_player_matters_when_they_would_win():
    assert undecided_third(push(clan=[(1, 3, 10)]))
    assert undecided_third(push(ranks=[(1, 500, 10)]))


def test_an_undecided_player_matters_when_only_someone_below_would_gain():
    # No prize for 3rd: with Carol in it Dave is 4th and wins, without her Erin is.
    assert undecided_third(push(clan=[(4, 4, 10)]))


def test_an_undecided_player_matters_when_the_same_players_win_something_else():
    # Dave and Erin win $5 by rank either way; $10 more goes to whichever of them is 4th.
    assert undecided_third(push(clan=[(4, 4, 10)], ranks=[(600, 700, 5)]))


def test_an_undecided_player_who_only_shifts_places_doesnt_matter():
    assert not undecided_third(push(clan=[(1, 2, 10)]))
    # Dave wins by rank, as 4th or as 3rd.
    assert not undecided_third(push(ranks=[(600, 600, 10)]))


def test_nobody_undecided_doesnt_matter():
    assert not rules.undecided_matter(EVENT, facts(player("Alice", 90), player("Bob", 219, decision=SKIP)))


def test_the_winners_wait_for_the_season_then_the_ranking_then_the_leaders():
    unsure = [player("Alice", 90, UNSURE), player("Bob", 219)]
    waiting = facts(*unsure, official=False, gaps=[LAST_GAP])
    ranked = facts(*unsure, gaps=[LAST_GAP])
    assert rules.blocked(EVENT, waiting, END - SECOND) == "season"
    assert rules.blocked(EVENT, waiting, END) == "ranking"
    assert rules.blocked(EVENT, ranked, END - SECOND) == "season"
    assert rules.blocked(EVENT, ranked, END) == "undecided"
    for decision in (COUNT, SKIP):
        decided = facts(replace(unsure[0], decision=decision), unsure[1], gaps=[LAST_GAP])
        assert rules.blocked(EVENT, decided, END) is None


def test_undecided_players_who_dont_matter_dont_hold_up_the_winners():
    season = facts(player("Alice", 90), player("Bob", 500, UNSURE), gaps=[LAST_GAP])
    assert rules.blocked(push(clan=[(1, 1, 50)]), season, END) is None


def test_the_official_ranking_isnt_enough_until_the_last_reset_was_seen():
    # The clan wasn't read since the season ended, so nobody knows who was there at its last reset.
    season = facts(player("Alice", 90), as_of=dec(27), known_until=dec(28, 4, 40))
    assert rules.blocked(EVENT, season, END + HOUR) == "ranking"
    assert rules.blocked(EVENT, replace(season, as_of=None), END + HOUR) == "ranking"


def test_an_event_stays_open_for_50_days_after_its_season():
    """Its last CWL can start a month after it. Leaders act on what the check of it found."""
    assert EVENT.open_until == datetime(2027, 2, 16, 5, tzinfo=UTC)


# ------------------------------------------------------------------ random events


def random_ranges(rng, first, last):
    """Ranges as leaders may type them: apart from each other, or one inside the other."""
    typed = []
    while first <= last:
        end = rng.randint(first, last)
        if rng.random() < 0.7:
            typed.append((first, end, rng.choice([5, 10, 20])))
            typed += random_ranges(rng, *rng.choice([(first, end - 1), (first + 1, end)]))
        first = end + 1
    return rng.sample(typed, len(typed))


def test_any_list_of_prizes_is_shown_without_changing_a_prize():
    rng = random.Random(1)
    for _ in range(300):
        typed = ranges(*random_ranges(rng, 1, 12))
        shown = rules.resolved(typed)
        assert all(a.last < b.first for a, b in pairwise(shown))
        for n in range(14):
            assert rules.prize_for(shown, n) == rules.prize_for(typed, n)


def test_the_winners_wait_exactly_while_a_decision_could_change_a_prize():
    """Checked against every way the leaders could decide about the players still undecided."""

    def won(standings):
        return {x.entrant.tag: rules.add_up(x.place_prize, x.rank_prize) for x in standings.winners}

    rng = random.Random(28)
    last_days = Window("2026-12-25", END - 3 * DAY, END)  # a short season keeps this quick
    seen = Counter()
    for _ in range(400):
        event = push(2, random_ranges(rng, 1, rng.randint(0, 6)), random_ranges(rng, 1, 30))
        event = replace(event, season=last_days)
        everyone = [
            player(name, rng.randint(1, 90), *rng.choice([(), (), (UNSURE,), (joined(dec(27, 12)),)]))
            for name in ("Alice", "Bob", "Carol", "Dave", "Erin")
        ]
        season = facts(*everyone, gaps=[LAST_GAP])
        unsure = [x.entrant for x in rules.evaluate(event, season).undecided]
        outcomes = []
        for ways in product((COUNT, SKIP), repeat=len(unsure)):
            told = {e.tag: replace(e, decision=way) for e, way in zip(unsure, ways, strict=True)}
            decided = facts(*(told.get(e.tag, e) for e in everyone), gaps=[LAST_GAP])
            outcomes.append(won(rules.evaluate(event, decided)))
        same = all(o == outcomes[0] for o in outcomes)
        assert rules.blocked(event, season, END) == (None if same else "undecided")
        if same:
            keep, skip = (rules.evaluate(event, season, way) for way in ("keep", "skip"))
            assert won(keep) == won(skip) == outcomes[0]
        seen[same, bool(unsure)] += 1
    assert seen[True, True] > 50 and seen[False, True] > 50  # both kinds came up
