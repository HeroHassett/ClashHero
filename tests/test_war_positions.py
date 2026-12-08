"""CWL map positions: the API numbers a CWL lineup with gaps (PineappleSxpres's round 4 side was
1, 2, 3, 5, 6, 7, 9, 10, 12-17, 22). Every view shows them 1-N, as the game does."""

from types import SimpleNamespace as NS

from clashhero.db.database import ONE_TIME_FIXES
from clashhero.repos.war import war_ranks

FIX_START = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "war_rank_fix" in sql)  # the position fix


def test_war_ranks_number_a_gapped_lineup_from_one():
    members = [NS(tag=t, map_position=p) for t, p in (("#E", 22), ("#A", 1), ("#C", 5), ("#B", 2))]
    assert war_ranks(members) == {"#A": 1, "#B": 2, "#C": 3, "#E": 4}
    assert war_ranks([]) == {}


async def test_stored_cwl_positions_are_renumbered_once(db):
    """Rows stored before the fix keep the API's numbers: the one-time fix renumbers each side
    of each war 1-N and resets attack positions from them."""
    await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, war_type, state) VALUES ('#C', 'p', 'cwl', 'inWar')"
    )
    war_id = (await db.fetchone("SELECT id FROM wars"))["id"]
    for tag, pos, opp in (("#A", 1, 0), ("#B", 17, 0), ("#C2", 22, 0), ("#X", 2, 1), ("#Y", 9, 1)):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, 16, ?, ?)",
            (war_id, tag, tag, pos, opp),
        )
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "attacker_pos, defender_pos, is_opponent, is_fresh, seen_at) "
        "VALUES (?, 1, '#C2', '#Y', 2, 80, 22, 9, 0, 1, 's')",
        (war_id,),
    )
    await db.execute(f"PRAGMA user_version = {FIX_START}")
    await db._run_one_time_fixes()
    rows = await db.fetchall("SELECT player_tag, map_position FROM war_members ORDER BY player_tag")
    assert [(r["player_tag"], r["map_position"]) for r in rows] == [
        ("#A", 1), ("#B", 2), ("#C2", 3), ("#X", 1), ("#Y", 2),
    ]  # fmt: skip
    a = await db.fetchone("SELECT attacker_pos, defender_pos FROM war_attacks")
    assert (a["attacker_pos"], a["defender_pos"]) == (3, 2)


async def test_war_remaining_numbers_a_gapped_lineup_from_one(db):
    from test_war_buttons import WarCoc, regular_war

    from clashhero.cogs._war_embeds import war_sides
    from clashhero.cogs.war import War

    w = regular_war()
    us, _ = war_sides(w, "#2QQ")
    us.members[1].map_position = 17  # Bob: the API's 17, second in the lineup
    _, e, _ = await War(NS(db=db, coc=WarCoc(w))).render_remaining(1, "#2QQ", mention=False)
    assert "**2.**" in e.description and "17." not in e.description


async def test_the_position_fix_is_quick_on_a_big_database(db):
    """It runs before the bot starts: on a database with many wars it must take seconds, not hours
    (a lookup per member in an unindexed table grew with the square of the rows)."""
    import time

    rows = []
    for war in range(1, 1001):
        await db.execute(
            "INSERT INTO wars (id, clan_tag, preparation_start, war_type, state) "
            "VALUES (?, '#C', ?, 'cwl', 'warEnded')",
            (war, f"p{war}"),
        )
        rows += [(war, f"#M{war}_{i}", f"M{i}", 16, i * 2, i % 2) for i in range(1, 21)]
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    await db.execute(f"PRAGMA user_version = {FIX_START}")
    started = time.monotonic()
    await db._run_one_time_fixes()
    assert time.monotonic() - started < 2
    top = await db.fetchone("SELECT MAX(map_position) AS top FROM war_members")
    assert top["top"] == 10  # 20 members per war, 10 a side
