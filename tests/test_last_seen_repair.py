"""The one-time repair of when players were last seen: attacks in wars didn't count before."""

from clashhero.db.database import ONE_TIME_FIXES

START = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "SET last_seen" in sql)


async def test_players_were_last_seen_at_their_last_attack_in_a_war_or_later(db):
    seen = {"#EARLY": "2026-12-10T08:00:00+00:00", "#LATE": "2026-12-20T08:00:00+00:00", "#NEVER": None}
    for tag, at in seen.items():
        await db.execute(
            "INSERT INTO players (player_tag, name, last_seen, updated_at) VALUES (?, 'Alice', ?, '')",
            (tag, at),
        )
    await db.execute(
        "INSERT INTO wars (id, clan_tag, war_type, state, preparation_start, end_time) "
        "VALUES (1, '#C', 'random', 'warEnded', '2026-12-14T12:00:00+00:00', '2026-12-16T12:00:00+00:00')"
    )
    # Two found after the war was over: it had ended by then. And one of the other clan.
    attacks = [
        (1, "#EARLY", "2026-12-15T09:00:00.5+00:00", 0),
        (2, "#LATE", "2026-12-15T09:00:00.5+00:00", 0),
        (3, "#NEVER", "2026-12-18T12:00:00.5+00:00", 0),
        (4, "#EARLY", "2026-12-15T11:00:00.5+00:00", 1),
    ]
    await db.executemany(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, seen_at, is_opponent) VALUES (1, ?, ?, '#X', 1, 50, 1, ?, ?)",
        attacks,
    )
    await db.execute(f"PRAGMA user_version = {START}")
    await db._run_one_time_fixes()
    rows = await db.fetchall("SELECT player_tag, last_seen FROM players")
    assert {r["player_tag"]: r["last_seen"] for r in rows} == {
        "#EARLY": "2026-12-15T09:00:00.5+00:00",
        "#LATE": seen["#LATE"],
        "#NEVER": "2026-12-16T12:00:00+00:00",
    }
