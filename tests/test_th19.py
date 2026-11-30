"""The Town Hall 19 update (Nov 2026): Legend tiers renamed and Squads added."""

from types import SimpleNamespace as NS

import pytest
from test_ranks import NOW, US

from clashhero.cogs._info_embeds import GROUP_TITLES, LAB_CATEGORIES, group_units, unit_levels
from clashhero.repos import ranks
from clashhero.repos.autoroles import Account, Mapping, desired_roles
from clashhero.services import snapshots
from clashhero.services.army import housing_space, parse_army
from clashhero.utils import ranked

LIVE_TIERS = [*ranked.LEAGUE_TIERS[:-3], "Legend League III", "Legend League II", "Legend League I"]
SQUADS = [
    "Barch Squad", "Giant Wizard Squad", "Wall Breaker Squad", "Minion Squad", "Balloon Squad",
    "Golem Witch Squad", "Hog Rider Squad", "Miner Squad", "Healer Squad", "P.E.K.K.A Titan Squad",
    "Dragons Squad", "Baby Dragon Squad",
]  # fmt: skip


@pytest.fixture
def restore_tiers():
    saved = (ranked.LEAGUE_TIERS, dict(ranked._TIER_INDEX), ranked.MIN_TRACKED_TIER)
    yield
    ranked.LEAGUE_TIERS, ranked._TIER_INDEX, ranked.MIN_TRACKED_TIER = saved


@pytest.mark.parametrize("live", [False, True])
def test_renamed_legend_tiers(live, restore_tiers):
    if live:  # the bot loads GET /leaguetiers at startup
        assert ranked.set_tiers(LIVE_TIERS) == []  # a rename isn't a new tier
    for one, two, three in (
        ("Legend League I", "Legend League II", "Legend League III"),
        ("Legend I", "Legend II", "Legend III"),  # names stored before the update
    ):
        assert ranked.tier_number(one) == 36 and ranked.tier_number(three) == 34
        assert ranked.is_legend_one(one) and not ranked.is_legend_one(two)
        assert ranked.is_tracked_ranked(three) and ranked.is_legend_tier(two)
        assert ranked.daily_attack_cap(one) == 8 and ranked.daily_attack_cap(two) is None
        assert ranked.weekly_attack_cap(two) == 30 and ranked.weekly_attack_cap(three) == 24
        assert ranked.weekly_attack_cap(one) is None
        assert not ranked.defenses_gain(one) and ranked.defenses_gain(two)
    assert ranked.LEGEND_ONE == "Legend League I"


async def test_legend_one_candidates_under_the_new_name(db):
    await ranks.store_country_rankings(
        db, US, [{"tag": "#NEW", "rank": 1, "trophies": 5100, "leagueTier": {"name": "Legend League I"}},
                 {"tag": "#TWO", "rank": 2, "trophies": 900, "leagueTier": {"name": "Legend League II"}}], NOW
    )  # fmt: skip
    await db.execute(
        "INSERT INTO players (player_tag, name, league, updated_at) "
        "VALUES ('#ME', 'me', 'Legend League I', 'x')"
    )
    tags = await ranks.legend_one_candidates(db, "2026-11-01")
    assert {"#NEW", "#ME"} <= tags and "#TWO" not in tags


def test_squads_in_army_codes():
    army = parse_army("u3x205-17x199-1x204s1x120")
    assert [(u.name, u.count) for u in army.troops] == [
        ("Dragons Squad", 3),
        ("Balloon Squad", 17),
        ("P.E.K.K.A Titan Squad", 1),
    ]
    assert [parse_army(f"u1x{i}").troops[0].name for i in range(195, 207)] == SQUADS
    assert housing_space("troop", 199) == 16 and housing_space("troop", 205) == 85
    assert parse_army("u1x999").unknown() == {("troop", 999)}
    assert not army.unknown()


RAW = {
    "troops": [
        {"name": "Barbarian", "level": 14, "maxLevel": 14, "village": "home"},
        {"name": "Barch Squad", "level": 2, "maxLevel": 3, "village": "home"},
        {"name": "L.A.S.S.I", "level": 15, "maxLevel": 15, "village": "home"},
    ],
    "spells": [{"name": "Heroic Spell", "level": 4, "maxLevel": 4, "village": "home"}],
}


def test_squads_on_player_pages():
    units = {u.name: u for u in unit_levels(NS(town_hall=19, _raw_data=RAW))}
    assert units["Heroic Spell"].category == "spells"
    assert units["Barch Squad"].category == "squads" and "squads" not in LAB_CATEGORIES
    assert GROUP_TITLES["squads"] == "Squads"
    assert [g for g, _ in group_units(units.values())] == ["troops", "squads", "spells", "pets"]


def test_squads_in_snapshots():
    levels = snapshots.unit_levels(RAW)
    assert levels["Spell:Heroic Spell"] == 4 and levels["Squad:Barch Squad"] == 2
    assert "Troop:Barch Squad" not in levels
    p = NS(_raw_data=RAW)
    assert snapshots.home_units(p, "spells") == [("Heroic Spell", 4)]
    assert snapshots.home_units(p, "troops") == [("Barbarian", 14)]


@pytest.mark.parametrize("configured", ["legend i", "legend league i"])
def test_league_autoroles_survive_the_rename(configured):
    def account(league):
        return Account("#A", "a", True, True, "#C", "member", 19, 10, 5100, league, None)

    roles = [Mapping("league", "", configured, 7)]
    assert desired_roles([account("Legend League I")], {"#C"}, roles) == {7}
    assert desired_roles([account("Legend I")], {"#C"}, roles) == {7}
    assert desired_roles([account("Legend League II")], {"#C"}, roles) == set()
