"""The attacks of a Raid Weekend as the raid log lists them, and between which two reads each was made."""

import copy
import sqlite3
from datetime import UTC, datetime, timedelta

import coc
import pytest
from test_collector import RaidLogs, raid_obj, setup  # noqa: F401 (fixture)

from clashhero.repos.raid_attacks import attack_rows, left_open, weekend_attacks
from clashhero.services import collector, privacy
from clashhero.utils.seasons import raid_weekend

START = raid_weekend(datetime(2026, 12, 26, tzinfo=UTC)).start


def raid_log(*districts, count=None, state="ongoing", newest_first=True, start=START):
    """A clan's Raid Weekend as the game answers it. ``districts``: (enemy, id, [(attacker, the district's
    destruction after the attack), ...]) with the first attack first; the game lists the newest first."""
    enemies = {}
    for enemy, number, made in districts:
        attacks = [
            {"attacker": {"tag": who, "name": who[1:]}, "destructionPercent": after, "stars": after // 50}
            for who, after in (reversed(made) if newest_first else made)
        ]
        enemies.setdefault(enemy, []).append(
            {
                "id": number,
                "name": "Wizard Valley",
                "districtHallLevel": 5,
                "destructionPercent": made[-1][1] if made else 0,
                "stars": 0,
                "attackCount": len(made),
                "totalLooted": 0,
                "attacks": attacks,
            }
        )
    listed = sum(len(made) for *_, made in districts)
    data = {
        "state": state,
        "startTime": f"{start:%Y%m%dT%H%M%S}.000Z",
        "endTime": f"{start + timedelta(days=3):%Y%m%dT%H%M%S}.000Z",
        "capitalTotalLoot": 0,
        "raidsCompleted": 0,
        "totalAttacks": listed if count is None else count,
        "enemyDistrictsDestroyed": 0,
        "offensiveReward": 0,
        "defensiveReward": 0,
        "members": [],
        "defenseLog": [],
        "attackLog": [
            {
                "defender": {"tag": enemy, "name": enemy, "level": 10, "badgeUrls": {}},
                "attackCount": sum(d["attackCount"] for d in found),
                "districtCount": len(found),
                "districtsDestroyed": 0,
                "districts": found,
            }
            for enemy, found in enemies.items()
        ],
    }
    return coc.RaidLogEntry(data=copy.deepcopy(data), client=None, clan_tag="#C")


ONE = ("#E1", 70000001, [("#A", 45), ("#B", 80), ("#A", 100)])
TWO = ("#E1", 70000002, [("#B", 30)])


@pytest.mark.parametrize("newest_first", [True, False])
def test_a_districts_attacks_are_numbered_from_the_first_one(newest_first):
    rows = attack_rows(raid_log(ONE, TWO, newest_first=newest_first))
    assert [(r.district_id, r.attack_no, r.attacker_tag, r.destruction) for r in rows] == [
        (70000001, 1, "#A", 45),
        (70000001, 2, "#B", 80),
        (70000001, 3, "#A", 100),
        (70000002, 1, "#B", 30),
    ]


@pytest.mark.parametrize("newest_first", [True, False])
def test_the_other_districts_tell_the_order_where_two_attacks_did_nothing(newest_first):
    idle = ("#E2", 70000003, [("#A", 20), ("#B", 20)])
    rows = attack_rows(raid_log(ONE, TWO, idle, newest_first=newest_first))
    assert [r.attacker_tag for r in rows if r.enemy_tag == "#E2"] == ["#A", "#B"]


def test_an_answer_that_lacks_attacks_isnt_used():
    """The game sometimes leaves a district's list out: they'd look as if they had been made later."""
    assert attack_rows(raid_log(ONE, TWO, count=5)) is None


def test_a_weekend_without_an_attack_so_far():
    assert attack_rows(raid_log()) == []


def test_an_answer_without_any_list_isnt_used():
    assert attack_rows(raid_obj(3)) is None


async def kept(bot, start=START):
    rows = await weekend_attacks(bot.db, "#C", start.isoformat())
    return [(r["district_id"] - 70000000, r["attack_no"], r["last_read"], r["seen_at"]) for r in rows]


async def test_each_attack_is_kept_once_with_the_reads_around_it(setup, monkeypatch):  # noqa: F811
    bot, coc_client, col = setup
    now = [START + timedelta(hours=1)]
    monkeypatch.setattr(collector, "_utcnow", lambda: now[0])
    first, second, third = (now[0] + timedelta(minutes=m) for m in (0, 10, 20))
    game = RaidLogs(coc_client, C=[raid_log((ONE[0], ONE[1], ONE[2][:1]))])
    await col._poll_raids()
    now[0] = second
    game.logs["#C"] = [raid_log(ONE, count=9)]  # incomplete: neither used nor a read to go by
    await col._poll_raids()
    now[0] = third
    game.logs["#C"] = [raid_log(ONE, TWO)]
    await col._poll_raids()
    times = first.isoformat(), third.isoformat()
    assert await kept(bot) == [
        (1, 1, None, first.isoformat()),
        (1, 2, *times),
        (1, 3, *times),
        (2, 1, *times),
    ]


async def test_the_loop_asks_the_game_itself(setup):  # noqa: F811
    """coc.py repeats an answer for as long as the game said it stays good: an attack in between would
    look as if it had been made after that read."""
    bot, coc_client, col = setup
    game = RaidLogs(coc_client, C=[raid_log(TWO)])
    await col._poll_raids()
    game.logs["#C"] = [raid_log(ONE, TWO)]
    await col._poll_raids()
    assert len(await kept(bot)) == 4


async def test_a_read_that_isnt_stored_is_no_read_to_go_by(setup, monkeypatch):  # noqa: F811
    bot, coc_client, col = setup
    now = [START + timedelta(hours=1)]
    monkeypatch.setattr(collector, "_utcnow", lambda: now[0])
    game = RaidLogs(coc_client, C=[raid_log(TWO)])

    async def full(*_):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as broken:
        broken.setattr(bot.db, "executemany", full)
        await col._poll_raids()
    now[0] += timedelta(minutes=10)
    game.logs["#C"] = [raid_log(ONE, TWO)]
    await col._poll_raids()
    assert {row[2:] for row in await kept(bot)} == {(None, now[0].isoformat())}


async def test_attacks_nobody_can_read_dont_stop_the_rest(setup):  # noqa: F811
    class Odd:
        def __getattr__(self, name):
            return getattr(raid_log(ONE), name)

        @property
        def attack_log(self):  # coc.py reads the list when it's asked for
            raise KeyError("attacker")

    bot, coc_client, col = setup
    RaidLogs(coc_client, C=[Odd()])
    await col._poll_raids()
    assert await bot.db.fetchval("SELECT attack_count FROM raid_seasons") == 3
    assert await kept(bot) == []


async def test_attacks_are_deleted_after_70_days(setup):  # noqa: F811
    bot, coc_client, col = setup
    now = datetime.now(UTC)
    old, new = (raid_weekend(now - timedelta(days=days)).start for days in (85, 40))
    for start in (old, new):
        RaidLogs(coc_client, C=[raid_log(TWO, start=start)])
        await col._poll_raids()
    report = await privacy.purge_old_data(bot.db, now)
    assert (len(await kept(bot, old)), len(await kept(bot, new))) == (0, 1)
    assert report.rows["raid_attacks"] == 1


# ------------------------------------------------------------------ districts left unfinished


def made(*attacks):
    """The stored attacks of a weekend that was read every ten minutes: (minute, player, district, the
    district's destruction after it), or with a fifth value for one whose last read isn't known."""
    rows, numbers = [], {}
    for minute, who, district, after, *unknown in attacks:
        read = START + timedelta(minutes=minute // 10 * 10)
        numbers[district] = numbers.get(district, 0) + 1
        rows.append(
            {
                "enemy_tag": "#E",
                "district_id": district,
                "attack_no": numbers[district],
                "attacker_tag": who,
                "destruction": after,
                "last_read": None if unknown else read.isoformat(),
                "seen_at": (read + timedelta(minutes=10)).isoformat(),
            }
        )
    return rows


@pytest.mark.parametrize(
    ("what", "attacks"),
    [
        ("finished", [(1, "#A", 1, 60), (5, "#A", 1, 100), (25, "#A", 2, 40)]),
        ("a teammate finished it first", [(1, "#A", 1, 60), (15, "#B", 1, 100), (25, "#A", 2, 40)]),
        ("a teammate took over", [(1, "#A", 1, 60), (15, "#B", 1, 80), (25, "#A", 2, 40)]),
        ("no attack after it", [(1, "#A", 1, 40), (5, "#A", 1, 60), (25, "#B", 2, 40)]),
        ("came back to it", [(1, "#A", 1, 60), (15, "#A", 2, 40), (25, "#A", 1, 100), (45, "#A", 2, 90)]),
    ],
)
def test_nobody_is_named_for_a_district_who_may_have_had_a_reason(what, attacks):
    last = [(60, "#A", 2, 100)] if what == "came back to it" else []
    proven, unsure = left_open(made(*attacks, *last))
    assert [x for x in proven if x[2] == 1] == [] == [x for x in unsure if x[2] == 1], what


def test_whoever_goes_on_elsewhere_and_leaves_a_district_open_is_named():
    """Also when a teammate cleans up later."""
    left = [(1, "#A", 1, 60), (25, "#A", 2, 40), (28, "#A", 2, 100)]
    assert left_open(made(*left)) == ([("#A", "#E", 1)], [])
    assert left_open(made(*left, (65, "#B", 1, 100))) == ([("#A", "#E", 1)], [])


def test_a_teammate_at_the_district_around_that_time_leaves_it_open_who_was_first():
    for minute in (22, 31):  # seen with the attack elsewhere, or right after it
        rows = made((1, "#A", 1, 60), (minute, "#B", 1, 100), (25, "#A", 2, 40))
        assert left_open(rows) == ([], [("#A", "#E", 1)])


def test_two_attacks_between_the_same_reads_have_no_known_order():
    assert left_open(made((1, "#A", 1, 60), (5, "#A", 2, 100))) == ([], [("#A", "#E", 1)])
    after_a_restart = made((1, "#A", 1, 60), (25, "#A", 2, 100, "unknown"))
    assert left_open(after_a_restart) == ([], [("#A", "#E", 1)])


def test_the_same_district_of_the_next_enemy_is_another_one():
    here, there = made((1, "#A", 1, 60)), made((25, "#A", 1, 100))
    assert left_open([*here, *({**a, "enemy_tag": "#F"} for a in there)]) == ([("#A", "#E", 1)], [])


def test_the_attacks_may_come_in_any_order():
    """Whoever came back and finished it isn't named for their first attack."""
    rows = made((1, "#A", 1, 60), (25, "#A", 2, 100), (45, "#A", 1, 100))
    assert left_open(rows) == left_open(rows[::-1]) == ([], [])


def test_a_weekend_without_attacks_has_no_open_districts():
    assert left_open([]) == ([], [])
