from __future__ import annotations

from clashhero.cogs._log_embeds import CLAN_LEAGUES
from clashhero.cogs.summary import league_order
from clashhero.utils import cwl_leagues
from clashhero.utils.cwl_leagues import RULES, bonuses, league_rules, place_medals, zone

LEAGUES = (
    [
        f"{tier} League {n}"
        for tier in ("Bronze", "Silver", "Gold", "Crystal", "Master")
        for n in ("III", "II", "I")
    ]
    + [f"{tier} League {n}" for tier in ("Champion", "Titan") for n in ("III", "II", "I")]
    + ["Legend League"]
)


def test_every_league_is_there():
    assert len(LEAGUES) == 22
    assert set(RULES) == set(LEAGUES)
    assert len(RULES) == 22
    assert league_rules("Legend League") is RULES["Legend League"]
    assert league_rules("Mystery League") is None
    assert league_rules(None) is None


def test_the_other_lists_have_every_league():
    """A new one goes into all of them: docs/self-hosting.md, "What to change after a game update"."""
    assert [name for name in CLAN_LEAGUES if name in RULES] == list(RULES)  # the arrow in the clan log
    assert sorted(RULES, key=league_order) == list(RULES)  # /summary cwl-status


def test_medal_rows_are_the_wikis():
    for name, rules in RULES.items():
        assert len(rules.medals) == 8, name
        steps = {a - b for a, b in zip(rules.medals, rules.medals[1:], strict=False)}
        assert len(steps) == 1 and steps.pop() > 0, name
    assert RULES["Titan League I"].medals[0] == 490
    assert RULES["Crystal League I"].medals == (274, 269, 264, 259, 254, 249, 244, 239)
    assert RULES["Legend League"].medals_per_bonus == 105
    assert RULES["Bronze League III"].medals == (46, 44, 42, 40, 38, 36, 34, 32)


def test_zones():
    assert zone("Crystal League I", 2) == "up"
    assert zone("Crystal League I", 3) is None
    assert zone("Crystal League I", 7) == "down"
    assert zone("Legend League", 1) is None
    assert zone("Legend League", 7) == "down"
    assert zone("Bronze League III", 8) is None
    assert zone("Silver League III", 7) is None
    assert zone("Silver League III", 8) == "down"
    assert zone("Titan League II", 1) == "up"
    assert zone("Mystery League", 1) is None
    assert zone(None, 1) is None


def test_a_smaller_group_has_no_zones():
    """It promotes and demotes fewer clans than eight do. How many isn't known for today's leagues."""
    assert [zone("Crystal League I", place, clans=6) for place in range(1, 7)] == [None] * 6
    assert [zone("Crystal League I", place, clans=7) for place in range(1, 8)] == [None] * 7


def test_medals_and_bonuses():
    assert place_medals("Titan League I", 1) == 490
    assert place_medals("Titan League I", 9) is None
    assert place_medals("Titan League I", 0) is None
    assert place_medals("Mystery League", 1) is None
    assert bonuses("Titan League I", 15, wins=5) == (5, 10)
    assert bonuses("Master League I", 5, wins=2) == (1, 3)
    assert bonuses("Champion League I", 30, wins=0) is None
    assert bonuses(None, 15, wins=1) is None
    assert bonuses("Gold League I", None, wins=1) is None
    assert bonuses("Bronze League III", 5, wins=1) == (0, 1)
    assert bonuses("Legend League", 15, wins=0) == (6, 6)


def test_guaranteed_bonuses_by_league_band():
    expected = {
        "Bronze League III": {5: 0, 15: 1, 30: 2},
        "Silver League I": {5: 0, 15: 1, 30: 2},
        "Gold League III": {5: 0, 15: 2, 30: 4},
        "Crystal League I": {5: 0, 15: 2, 30: 4},
        "Master League III": {5: 1, 15: 3, 30: 6},
        "Master League I": {5: 1, 15: 3, 30: 6},
        "Champion League II": {15: 4},
        "Titan League III": {15: 5},
        "Legend League": {15: 6},
    }
    for name, sizes in expected.items():
        assert dict(RULES[name].guaranteed) == sizes, name


def test_eighth_place_and_promotion_rows_match_the_table():
    eighth = {
        "Bronze League III": 32, "Bronze League II": 44, "Bronze League I": 56,
        "Silver League III": 67, "Silver League II": 85, "Silver League I": 103,
        "Gold League III": 120, "Gold League II": 144, "Gold League I": 168,
        "Crystal League III": 192, "Crystal League II": 216, "Crystal League I": 239,
        "Master League III": 269, "Master League II": 299, "Master League I": 329,
        "Champion League III": 360, "Champion League II": 384, "Champion League I": 408,
        "Titan League III": 433, "Titan League II": 451, "Titan League I": 469,
        "Legend League": 487,
    }  # fmt: skip
    for name, last in eighth.items():
        assert RULES[name].medals[7] == last, name
    assert [(r.promoted, r.demoted) for r in (RULES["Bronze League III"], RULES["Bronze League I"])] == [
        (3, 0),
        (3, 1),
    ]
    assert (RULES["Master League II"].promoted, RULES["Master League I"].promoted) == (2, 1)
    assert (RULES["Legend League"].promoted, RULES["Legend League"].demoted) == (0, 2)


def test_what_an_attack_counts_in_each_league():
    """Less the lower the league, by more where only the winner of a group moves up than where two or
    three clans do."""
    shares = [cwl_leagues.attack_share(league) for league in ["Unranked", *cwl_leagues.RULES]]
    assert shares == sorted(set(shares)) and shares[-1] == 1

    def gap(league):
        """How much less an attack counts there than one league up."""
        names = list(cwl_leagues.RULES)
        above = cwl_leagues.attack_share(names[names.index(league) + 1])
        return 1 - cwl_leagues.attack_share(league) / above

    assert [round(gap(x), 3) for x in ("Titan League I", "Master League I")] == [0.06, 0.06]
    assert [round(gap(x), 3) for x in ("Master League II", "Silver League III", "Bronze League I")] == [
        0.03,
        0.03,
        0.02,
    ]
    unranked, lowest = cwl_leagues.attack_share("Unranked"), cwl_leagues.attack_share("Bronze League III")
    assert 0.97 * lowest < unranked < lowest  # a clan in no league: just below the lowest
    assert cwl_leagues.attack_share("Diamond League") is None and cwl_leagues.attack_share(None) is None
