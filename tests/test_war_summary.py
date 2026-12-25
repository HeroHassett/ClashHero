"""summarize_war: attacks used and missed, triples and the top attackers from stored rows."""

import pytest

from clashhero.repos.war import score_after, summarize_war


def member(tag, name, pos, th=15, opp=False):
    return {"player_tag": tag, "name": name, "town_hall": th, "map_position": pos, "is_opponent": int(opp)}


def attack(order, att, stars, new=None, dest=None, opp=False):
    return {
        "attack_order": order,
        "attacker_tag": att,
        "defender_tag": "#D",
        "stars": stars,
        "destruction": 100.0 if dest is None and stars == 3 else (dest or 0.0),
        "is_fresh": 1,
        "new_stars": stars if new is None else new,
        "is_opponent": int(opp),
    }


def war(**kw):
    base = {
        "team_size": 3,
        "attacks_per_member": 2,
        "war_type": "random",
        "clan_attacks": 3,
        "opponent_attacks": 2,
    }
    return base | kw


def test_regular_war_counts_and_top_three():
    members = [
        member("#A", "Alice", 1),
        member("#B", "Bob", 2),
        member("#C", "Cara", 3),
        member("#X", "Xavier", 1, opp=True),
    ]
    attacks = [
        attack(1, "#A", 3, new=3, dest=100.0),
        attack(2, "#A", 2, new=0, dest=70.0),
        attack(3, "#B", 3, new=2, dest=100.0),
        attack(4, "#X", 3, opp=True),
        attack(5, "#X", 1, dest=40.0, opp=True),
    ]
    s = summarize_war(war(), members, attacks)
    assert (s.used, s.possible, s.missed) == (3, 6, 3)
    assert s.triples == 2
    assert (s.opp_used, s.opp_triples) == (2, 1)
    assert [t.name for t in s.top] == ["Alice", "Bob"]
    assert s.top[0].stars == 5 and s.top[0].triples == 1


def test_cwl_one_attack_each():
    members = [member("#A", "Alice", 1), member("#B", "Bob", 2)]
    s = summarize_war(
        war(war_type="cwl", attacks_per_member=None, clan_attacks=1, opponent_attacks=0),
        members,
        [attack(1, "#A", 2)],
    )
    assert (s.used, s.possible, s.missed) == (1, 2, 1)


def test_incomplete_record_omits_triples_and_top():
    members = [member("#A", "Alice", 1), member("#B", "Bob", 2), member("#C", "Cara", 3)]
    attacks = [attack(1, "#A", 3), attack(2, "#B", 3), attack(3, "#C", 1)]
    s = summarize_war(war(clan_attacks=5), members, attacks)
    assert s.used == 5
    assert s.triples is None
    assert s.top == ()


def test_no_members_falls_back_to_team_size():
    s = summarize_war(war(war_type="cwl", attacks_per_member=None, team_size=15), [], [])
    assert s.possible == 15
    assert s.opp_possible == 15
    s = summarize_war(war(team_size=None, clan_attacks=0, opponent_attacks=0), [], [])
    assert (s.possible, s.missed) == (0, 0)


def test_ties_sorted_by_map_position():
    members = [member("#A", "Alice", 4), member("#B", "Bob", 2)]
    attacks = [attack(1, "#A", 3), attack(2, "#B", 3)]
    s = summarize_war(war(clan_attacks=2), members, attacks)
    assert [t.name for t in s.top] == ["Bob", "Alice"]


def test_only_the_top_three_attackers():
    names = (("#A", "Alice"), ("#B", "Bob"), ("#C", "Cara"), ("#D", "Dan"))
    members = [member(tag, name, pos) for pos, (tag, name) in enumerate(names, 1)]
    # Dan's 3★ was a cleanup on a base already tripled: no new stars, so he ranks last.
    attacks = [attack(1, "#D", 3, new=0), attack(2, "#A", 3), attack(3, "#B", 2), attack(4, "#C", 1)]
    s = summarize_war(war(team_size=4, clan_attacks=4), members, attacks)
    assert [t.name for t in s.top] == ["Alice", "Bob", "Cara"]


@pytest.mark.parametrize(
    ("stars", "level"),
    [
        ([3] * 11, 8),
        ([3] * 3, 0),
        ([3, 2, 2, 2, 2], 0),  # one was better than the others: "the same" as whom?
        ([3, 3, 2, 2, 1], 0),
        ([3, 3, 3, 3, 2], 1),
    ],
)
def test_how_many_did_as_well_as_the_three_named(stars, level):
    members = [member(f"#{i}", f"P{i}", i) for i in range(1, len(stars) + 1)]
    attacks = [attack(i, f"#{i}", n, dest=100.0) for i, n in enumerate(stars, 1)]
    s = summarize_war(war(team_size=15, clan_attacks=len(stars)), members, attacks)
    assert (len(s.top), s.level) == (3, level)


def test_the_same_stars_with_less_destruction_arent_the_same():
    members = [member(f"#{i}", f"P{i}", i) for i in range(1, 6)]
    attacks = [attack(i, f"#{i}", 2, dest=80.0 if i < 5 else 79.0) for i in range(1, 6)]
    assert summarize_war(war(team_size=5, clan_attacks=5), members, attacks).level == 1


def test_an_attacker_missing_from_the_members_shows_their_tag():
    s = summarize_war(war(clan_attacks=1), [member("#A", "Alice", 1)], [attack(1, "#GONE", 3)])
    [t] = s.top
    assert (t.tag, t.name, t.town_hall, t.map_position) == ("#GONE", "#GONE", None, None)


def test_equal_results_at_the_same_position_go_by_name():
    members = [member("#A", "Zed", None), member("#B", "Mia", None)]  # tag order is the reverse
    s = summarize_war(war(clan_attacks=2), members, [attack(1, "#A", 3), attack(2, "#B", 3)])
    assert [t.name for t in s.top] == ["Mia", "Zed"]


def test_an_incomplete_opponent_record_leaves_out_their_triples():
    attacks = [attack(1, "#A", 3), attack(2, "#X", 3, opp=True)]
    s = summarize_war(war(clan_attacks=1, opponent_attacks=4), [member("#A", "Alice", 1)], attacks)
    assert (s.opp_used, s.opp_triples) == (4, None)
    assert s.triples == 1  # our side is complete


def test_the_enemys_attacks_and_triples_are_unknown_when_the_war_log_ended_the_war():
    attacks = [attack(1, "#A", 3), attack(2, "#X", 3, opp=True)]
    s = summarize_war(war(clan_attacks=1, opponent_attacks=None), [member("#A", "Alice", 1)], attacks)
    assert (s.opp_used, s.opp_triples) == (None, None)
    assert (s.used, s.triples) == (1, 1)


def test_score_after_an_attack_counts_the_best_hit_on_each_base():
    def hit(order, base, stars, dest, opp=False):
        return {**attack(order, "#Q", stars, dest=dest, opp=opp), "defender_tag": base}

    attacks = [
        hit(1, "#X", 1, 90.0),
        hit(2, "#A", 3, 100.0, opp=True),
        hit(3, "#X", 2, 60.0),  # better: more stars, though less destruction
        hit(4, "#Y", 2, 70.0),
        hit(5, "#X", 1, 95.0),  # brings nothing
    ]
    scores = [score_after(attacks, order, 4) for order in range(1, 6)]
    assert [(s["clan_stars"], s["clan_destruction"], s["clan_attacks"]) for s in scores] == [
        (1, 22.5, 1),
        (1, 22.5, 1),
        (2, 15.0, 2),
        (4, 32.5, 3),
        (4, 32.5, 4),
    ]
    assert [(s["opponent_stars"], s["opponent_destruction"], s["opponent_attacks"]) for s in scores] == [
        (0, 0.0, 0),
        *[(3, 25.0, 1)] * 4,
    ]
