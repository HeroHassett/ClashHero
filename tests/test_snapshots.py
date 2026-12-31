from dataclasses import replace

import pytest

from clashhero.services.snapshots import (
    ClanSnap,
    MemberSnap,
    PlayerSnap,
    counter_delta,
    diff_clan,
    has_activity,
)


def member(tag="#P1", **kw):
    base = dict(
        tag=tag,
        name="Alice",
        role="member",
        town_hall=16,
        trophies=5000,
        league="Legend League",
        donations=0,
        received=0,
    )
    return MemberSnap(**{**base, **kw})


def player(**kw):
    base = dict(
        tag="#P1",
        name="Alice",
        town_hall=16,
        exp_level=200,
        trophies=5000,
        best_trophies=5500,
        league="Legend League",
        attack_wins=10,
        defense_wins=3,
        war_stars=1000,
        war_opted_in=True,
        clan_tag="#C",
        clan_role="member",
        games_points=10000,
        capital_contributions=500,
        heroes_total=300,
        donations=0,
        received=0,
    )
    return PlayerSnap(**{**base, **kw})


def clan(members, **kw):
    base = dict(tag="#C", name="Clan", level=10, war_league="Gold I", capital_league="Gold", capital_hall=8)
    return ClanSnap(**{**base, **kw}, members={m.tag: m for m in members})


def test_diff_clan_join_leave_role_donations():
    old = clan([member("#A"), member("#B", donations=10)])
    new = clan([member("#B", donations=25, role="admin"), member("#C")], level=11)
    d = diff_clan(old, new)
    assert [m.tag for m in d.joined] == ["#C"]
    assert [m.tag for m in d.left] == ["#A"]
    assert [(a.role, b.role) for a, b in d.role_changes] == [("member", "admin")]
    assert [(m.tag, don, rec) for m, don, rec in d.donations] == [("#B", 15, 0)]
    assert d.clan_changes == [("level", 10, 11)]


def test_counter_reset():
    assert counter_delta(100, 30) == 30
    assert counter_delta(30, 100) == 70


def test_clan_snapshot_json_roundtrip():
    c = clan([member()])
    assert ClanSnap.from_json(c.to_json()) == c


@pytest.mark.parametrize(
    ("change", "online"),
    [
        ({"name": "Alicia"}, True),
        ({"exp_level": 201}, True),
        ({"attack_wins": 11}, True),
        ({"war_stars": 1002}, True),
        ({"games_points": 10250}, True),
        ({"capital_contributions": 600}, True),
        ({"heroes_total": 301}, True),
        ({"builder_trophies": 3015}, True),
        ({"war_opted_in": False}, True),
        ({"attack_wins": 0, "donations": 0, "received": 0}, False),  # a new season
        ({"clan_tag": None, "clan_role": None, "war_opted_in": None, "donations": 0}, False),  # kicked
        ({"builder_trophies": 2985}, False),  # others attacked their Builder Base
        ({"trophies": 4970}, False),  # a defense
        ({"received": 90}, False),
        ({"donations": 45}, False),  # noted when the clan is read, as is joining it
    ],
)
def test_only_what_players_do_themselves_shows_they_were_online(change, online):
    old = player(donations=40, received=30, builder_trophies=3000)
    assert has_activity(old, replace(old, **change)) is online


def test_a_trophy_gain_alone_only_tells_of_an_attack_in_legend_one():
    """Below, defenses gain trophies too; and in Legend I Monday's reset lifts whoever is under 5000."""
    old = player(league="Legend League I", trophies=4949)
    assert has_activity(old, replace(old, trophies=5000))
    assert not has_activity(old, replace(old, trophies=5000), across_reset=True)
    lower = player(league="Legend League III", trophies=300)
    assert not has_activity(lower, replace(lower, trophies=315))
    assert not has_activity(lower, replace(old, trophies=5000))  # promoted


def test_the_battle_log_decides_when_it_was_read():
    old = player(league="Legend League I", trophies=4949)
    assert not has_activity(old, replace(old, trophies=5000), attacked=False)
    assert not has_activity(old, replace(old, attack_wins=11), attacked=False)  # it will show that too
    lower = player(league="Legend League III", trophies=300)
    assert has_activity(lower, lower, attacked=True)


def test_a_multiplayer_win_shows_it_where_no_battle_log_is_read():
    """Below Legend I the game's own count of wins says nothing about regular battles."""
    old = player(battles_won=500)
    won = replace(old, battles_won=501)
    assert has_activity(old, won)
    assert not has_activity(old, won, attacked=False)  # the log will show it
    assert not has_activity(replace(old, battles_won=None), won)  # not read before
    assert not has_activity(old, replace(old, battles_won=None))


# ------------------------------------------------------------------ roster scoring inputs


async def test_from_coc_reads_cwl_stars_and_strength():
    import coc

    c = coc.Client(raw_attribute=True)
    c._load_static()
    data = {
        "tag": "#2PP",
        "name": "Al",
        "townHallLevel": 16,
        "heroes": [{"name": "Barbarian King", "level": 90, "maxLevel": 100, "village": "home"}],
        "troops": [{"name": "Barbarian", "level": 1, "maxLevel": 12, "village": "home"}],
        "achievements": [
            {"name": "War League Legend", "value": 412, "village": "home"},
            {"name": "Conqueror", "value": 6120, "village": "home"},
        ],
    }
    snap = PlayerSnap.from_coc(coc.Player(data=data, client=c))
    assert (snap.cwl_stars, snap.battles_won) == (412, 6120)
    assert 0 < snap.hero_pct <= 1 and 0 < snap.rushed_pct <= 1
    values = snap.row_values()
    assert values["cwl_stars_total"] == 412
    assert (values["hero_pct"], values["rushed_pct"]) == (snap.hero_pct, snap.rushed_pct)


def test_old_snapshot_json_loads_with_defaults():
    d = player().to_json()
    for key in ("cwl_stars", "hero_pct", "rushed_pct", "battles_won"):
        d.pop(key, None)
    snap = PlayerSnap.from_json(d)
    assert (snap.cwl_stars, snap.hero_pct, snap.rushed_pct, snap.battles_won) == (0, None, None, None)
    assert snap.row_values()["name"] == "Alice"
