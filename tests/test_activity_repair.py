"""The one-time repair of past activity: attacks in wars that brought no new stars didn't count before."""

from clashhero.db.database import ONE_TIME_FIXES

START = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "attack_fix" in sql)


async def test_past_attacks_without_new_stars_count_as_activity(db):
    """In the hour they were made, and in the total of that season."""
    for war, clan, end in (
        (1, "#C", "2026-12-16T12:00:00+00:00"),
        (2, "#D", "2026-12-28T12:00:00+00:00"),
        (3, "#C", "2027-01-01T12:00:00+00:00"),
    ):
        await db.execute(
            "INSERT INTO wars (id, clan_tag, war_type, state, preparation_start, end_time) "
            "VALUES (?, ?, 'random', 'warEnded', ?, ?)",
            (war, clan, end, end),
        )
    attacks = [
        (1, 1, "#A", 3, 3, "2026-12-15T09:01:00.5+00:00", 0),  # its stars told of it
        (1, 2, "#A", 0, 0, "2026-12-15T09:05:00.5+00:00", 0),
        (1, 3, "#B", 3, 0, "2026-12-15T10:05:00.5+00:00", 0),
        (1, 4, "#B", 1, 0, "2026-12-18T12:00:00.5+00:00", 0),  # found after the war was over
        (1, 5, "#X", 0, 0, "2026-12-15T10:09:00.5+00:00", 1),  # the other clan's
        (2, 1, "#A", 2, 0, "2026-12-28T04:59:59.5+00:00", 0),
        (2, 2, "#A", 2, 0, "2026-12-28T05:00:00.5+00:00", 0),  # in the next season
        (2, 3, "#A", 2, 0, "", 0),  # nobody knows when
        (3, 1, "#A", 2, 0, "2026-12-31T14:00:59.5+00:00", 0),
        (3, 2, "#A", 2, 0, "2026-12-31T14:08:00.5+00:00", 0),  # counted when it was found
    ]
    await db.executemany(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, new_stars, "
        "destruction, is_fresh, seen_at, is_opponent) VALUES (?, ?, ?, '#Y', ?, ?, 50, 1, ?, ?)",
        attacks,
    )
    await db.execute("INSERT INTO activity VALUES ('#A', '2026-12-15T09', '#C', 1)")
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, activity) "
        "VALUES ('2026-11-30', '#A', '#C', 70, 1)"
    )
    await db.execute(f"PRAGMA user_version = {START}")
    await db._run_one_time_fixes()
    hours = await db.fetchall("SELECT player_tag, hour, count FROM activity ORDER BY 1, 2")
    assert [tuple(r) for r in hours] == [
        ("#A", "2026-12-15T09", 2),
        ("#A", "2026-12-28T04", 1),
        ("#A", "2026-12-28T05", 1),
        ("#A", "2026-12-31T14", 1),
        ("#B", "2026-12-15T10", 1),
        ("#B", "2026-12-16T12", 1),
    ]
    totals = await db.fetchall(
        "SELECT player_tag, season_id, clan_tag, donations, activity FROM season_stats ORDER BY 1, 2, 3"
    )
    assert [tuple(r) for r in totals] == [
        ("#A", "2026-11-30", "#C", 70, 2),
        ("#A", "2026-11-30", "#D", 0, 1),
        ("#A", "2026-12-28", "#C", 0, 1),
        ("#A", "2026-12-28", "#D", 0, 1),
        ("#B", "2026-11-30", "#C", 0, 2),
    ]
