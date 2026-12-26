from datetime import UTC, datetime, timedelta

from clashhero.services.battlelog import (
    BATTLE_LOG_SIZE,
    Battle,
    Cursor,
    army_link,
    even_split,
    log_reaches,
    parse_battles,
    parse_timestamp,
    take_new,
)


def item(ts, attack=True, kind="legend", opp="#O", stars=3, pct=100):
    return {
        "battleTimestamp": ts,
        "battleType": kind,
        "attack": attack,
        "opponentPlayerTag": opp,
        "opponentName": "Opp",
        "opponentTownHallLevel": 17,
        "stars": stars,
        "destructionPercentage": pct,
        "armyShareCode": "u1x2",
    }


def b(ts, attack=True, kind="legend", opp="#O"):
    return parse_battles([item(ts, attack, kind, opp)])[0]


def test_parse():
    (x,) = parse_battles([item("20261104T020237.000Z", attack=False, kind="ranked", stars=1, pct=55)])
    assert (x.kind, x.ranked, x.stars, x.destruction) == ("defense", True, 1, 55)
    assert x.occurred_at == datetime(2026, 11, 4, 2, 2, 37, tzinfo=UTC)
    assert not b("20261104T020237.000Z", kind="homeVillage").ranked
    assert parse_timestamp("20261104T020237.000Z").tzinfo is UTC


def test_opponent_town_hall_counts_from_one():
    # The log's opponentTownHallLevel counts from zero: a Town Hall 18 opponent reads 17.
    (x,) = parse_battles([item("20261104T020237.000Z")])
    assert x.opponent_th == 18
    raw = item("20261104T020237.000Z")
    del raw["opponentTownHallLevel"]
    assert parse_battles([raw])[0].opponent_th is None


MONDAY, TUESDAY, THURSDAY = (datetime(2026, 11, d, 5, tzinfo=UTC) for d in (2, 3, 5))  # day starts


def played(day: datetime, attacks: int, defenses: int, kind: str = "ranked") -> list[Battle]:
    """That many battles in the hours after ``day`` began."""
    at = [day + timedelta(minutes=30 * i) for i in range(max(attacks, defenses))]
    stamps = [t.strftime("%Y%m%dT%H%M%S.000Z") for t in at]
    return [b(ts, a, kind) for a, n in ((True, attacks), (False, defenses)) for ts in stamps[:n]]


def reaches(battles, start, *day, items=None) -> bool:
    return log_reaches(battles, start, len(battles) if items is None else items, *day)


def test_a_full_side_only_goes_back_to_its_oldest_battle():
    """Of the ranked battles the API lists the last 16 attacks and the last 16 defenses. Those 32
    passed for a complete log, which was thought to hold 50."""
    assert not reaches(played(THURSDAY, 16, 0) + played(TUESDAY, 0, 16), MONDAY)
    assert reaches(played(THURSDAY, 15, 15) + played(MONDAY, 1, 1), TUESDAY)


def test_one_full_side_is_enough_to_miss_battles():
    assert not reaches(played(TUESDAY, 12, 16), MONDAY)
    assert reaches(played(TUESDAY, 12, 15), MONDAY)  # the API listed all there were


def test_an_almost_empty_log_is_complete():
    assert reaches([], MONDAY)
    assert reaches(played(TUESDAY, 1, 0), MONDAY)


def test_other_battles_push_ranked_ones_out():
    """The log ends at 50 battles of all kinds: after enough of the others, fewer than 16 ranked ones
    are left of a week that had more."""
    log = played(TUESDAY, 4, 13) + played(THURSDAY, 33, 0, "homeVillage")
    assert len(log) == BATTLE_LOG_SIZE and not reaches(log, MONDAY)
    assert reaches(log[1:], MONDAY)
    assert reaches(log, THURSDAY)  # it goes back to Tuesday


def test_a_day_with_all_its_battles_is_complete():
    """8 a side today and 8 yesterday fill the log, and none of yesterday's is missing."""
    today, yesterday, before = (THURSDAY - timedelta(days=i) for i in range(3))
    log = played(today, 8, 8, "legend") + played(yesterday, 8, 8, "legend")
    assert reaches(log, yesterday, today, 8)
    assert not reaches(log, before, yesterday, 8)
    assert not reaches(played(today, 9, 8, "legend") + played(yesterday, 7, 8, "legend"), yesterday, today, 8)


def test_first_look_is_baseline():
    fresh, cur = take_new([b("20261104T020000.000Z"), b("20261104T010000.000Z")], None)
    assert fresh == [] and cur.timestamp == "20261104T020000.000Z"


def test_take_new_oldest_first_and_same_second():
    cur = Cursor("20261104T020000.000Z", [b("20261104T020000.000Z", opp="#A").key])
    log = [
        b("20261104T030000.000Z", opp="#C"),
        b("20261104T020000.000Z", attack=False, opp="#B"),  # same second, different battle
        b("20261104T020000.000Z", opp="#A"),  # already seen
        b("20261104T010000.000Z", opp="#Z"),
    ]
    fresh, cur2 = take_new(log, cur)
    assert [x.opponent_tag for x in fresh] == ["#B", "#C"]
    assert cur2.timestamp == "20261104T030000.000Z"
    assert take_new(log, cur2)[0] == []


def test_even_split():
    assert even_split(-52, 2) == [-26, -26]
    assert even_split(-53, 2) == [-27, -26]
    assert even_split(75, 2) == [38, 37]
    assert even_split(40, 0) == []


def test_cursor_json_roundtrip():
    c = Cursor("20261104T010000.000Z", ["k"], -12)
    assert Cursor.from_json(c.to_json()) == c


def test_army_link():
    assert army_link("u1x2").endswith("action=CopyArmy&army=u1x2")
    assert army_link(None) is None


def test_battle_is_hashable():
    assert len({b("20261104T010000.000Z"), b("20261104T010000.000Z")}) == 1 and isinstance(
        b("20261104T010000.000Z"), Battle
    )


# The game's Legend II battle log: attacker earns rate x destruction (0-4 at 0 stars), the defender
# gains what's left of 40 (0 against a triple), and all 40 for a base that held.
RANKED_CASES = [
    (True, 3, 100, 40),
    (True, 2, 81, 26),
    (True, 1, 75, 13),  # 5 + 74 // 9
    (True, 0, 18, 1),
    (False, 3, 100, 0),
    (False, 1, 60, 29),  # 40 - (5 + 59 // 9)
    (False, 2, 91, 11),
    (False, 0, 49, 40),
]


def test_ranked_trophies_below_legend_one():
    from clashhero.services.battlelog import parse_battles, ranked_trophies, rule_trophies

    for attack, stars, pct, expected in RANKED_CASES:
        (battle,) = parse_battles([item("20261107T120000.000Z", attack, "ranked", stars=stars, pct=pct)])
        assert ranked_trophies(battle) == rule_trophies(battle) == expected, (attack, stars, pct)
    (legend,) = parse_battles([item("20261107T120000.000Z", False, "legend", stars=1, pct=56)])
    assert ranked_trophies(legend) is None and rule_trophies(legend) == -11


async def test_fixes_sql_matches_the_ranked_rule(db):
    """db/fixes.sql re-scores stored lower-tier battles with the same rule."""
    from importlib import resources

    for i, (attack, stars, pct, _) in enumerate(RANKED_CASES):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
            "trophies_after, occurred_at, battle_type, stars, destruction) "
            "VALUES ('#A', 'd', 's', ?, 0, 0, ?, 'ranked', ?, ?)",
            ("attack" if attack else "defense", f"t{i:02d}", stars, pct),
        )
    await db.conn.executescript(resources.files("clashhero.db").joinpath("fixes.sql").read_text())
    rows = await db.fetchall("SELECT trophies FROM legend_events ORDER BY occurred_at")
    assert [r["trophies"] for r in rows] == [c[3] for c in RANKED_CASES]


# (attack, stars, %, trophies) from the game's Legend I battle log
LEGEND_GAME_CASES = [
    (True, 2, 83, 27),
    (True, 2, 92, 30),
    (True, 2, 69, 22),
    (True, 2, 97, 31),
    (True, 3, 100, 40),
    (False, 1, 88, -14),
    (False, 2, 86, -28),
    (False, 2, 99, -32),
    (False, 1, 56, -11),
    (False, 3, 100, -40),
]


def test_legend_rule_matches_the_game():
    from clashhero.services.battlelog import legend_trophies, parse_battles

    for attack, stars, pct, expected in LEGEND_GAME_CASES:
        (battle,) = parse_battles([item("20261108T120000.000Z", attack, "legend", stars=stars, pct=pct)])
        assert legend_trophies(battle) == expected, (attack, stars, pct)


async def test_fixes_sql_rescores_legend_battles(db):
    from importlib import resources

    for i, (attack, stars, pct, _) in enumerate(LEGEND_GAME_CASES):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
            "trophies_after, occurred_at, battle_type, stars, destruction) "
            "VALUES ('#A', 'd', 's', ?, 99, 0, ?, 'legend', ?, ?)",
            ("attack" if attack else "defense", f"t{i:02d}", stars, pct),
        )
    await db.execute(  # inferred rows (no stars) are left alone
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
        "trophies_after, occurred_at) VALUES ('#A', 'd', 's', 'defense', -13, 0, 'z')"
    )
    await db.conn.executescript(resources.files("clashhero.db").joinpath("fixes.sql").read_text())
    rows = await db.fetchall("SELECT trophies FROM legend_events ORDER BY occurred_at")
    assert [r["trophies"] for r in rows] == [c[3] for c in LEGEND_GAME_CASES] + [-13]
