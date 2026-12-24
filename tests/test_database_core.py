import asyncio
import sqlite3

import pytest


async def test_guild_clans_alias_and_channel(db):
    await db.add_guild_clan(1, "#AAA")
    await db.set_clan_alias(1, "#AAA", "main")
    assert await db.clan_by_alias(1, "MAIN") == "#AAA"
    await db.set_channel_clan(55, 1, "#AAA")
    assert await db.get_channel_clan(55) == "#AAA"
    await db.set_clan_log(1, "#AAA", "donations", 99)
    await db.remove_guild_clan(1, "#AAA")
    assert await db.get_guild_clans(1) == []
    assert await db.get_channel_clan(55) is None
    assert await db.clan_log_targets("#AAA", "donations") == []


async def test_links_default_and_reassign(db):
    await db.link_player("#P1", 10)
    await db.link_player("#P2", 10)
    links = await db.get_links(10)
    assert [(r["player_tag"], r["is_default"]) for r in links] == [("#P1", 1), ("#P2", 0)]
    await db.set_default_account(10, "#P2")
    assert (await db.get_links(10))[0]["player_tag"] == "#P2"
    await db.link_player("#P1", 20, verified=True)
    assert await db.get_linked_tags(10) == ["#P2"]
    assert (await db.get_link("#P1"))["verified"] == 1


async def test_settings(db):
    s = await db.get_guild_settings(1)
    assert s["embed_color"] is None
    await db.set_guild_setting(1, "embed_color", 0xFF0000)
    assert (await db.get_guild_settings(1))["embed_color"] == 0xFF0000


async def test_batch_rolls_back(db):
    try:
        async with db.batch():
            await db.add_guild_clan(1, "#X")
            raise RuntimeError
    except RuntimeError:
        pass
    assert await db.get_guild_clans(1) == []


async def failing_batch(db, opened: asyncio.Event) -> None:
    """A batch that writes, waits (as a poll waits on the database) and then fails."""
    async with db.batch():
        await db.add_guild_clan(1, "#FAILS")
        opened.set()
        await asyncio.sleep(0.05)
        raise RuntimeError("bad data")


async def test_a_failing_batch_doesnt_undo_another_tasks_batch(db):
    opened = asyncio.Event()

    async def other_batch():
        await opened.wait()  # starts while the failing batch is open, and finishes first
        async with db.batch():
            await db.add_guild_clan(1, "#KEPT")
            await db.set_clan_alias(1, "#KEPT", "kept")

    results = await asyncio.gather(failing_batch(db, opened), other_batch(), return_exceptions=True)
    assert isinstance(results[0], RuntimeError) and results[1] is None
    assert await db.get_guild_clans(1) == ["#KEPT"]
    assert await db.clan_by_alias(1, "kept") == "#KEPT"


async def test_a_failing_batch_doesnt_undo_a_write_made_meanwhile(db):
    opened = asyncio.Event()

    async def command_write():  # e.g. a /caller claim while a war poll's batch is open
        await opened.wait()
        await db.set_guild_setting(1, "embed_color", 0x00FF00)

    await asyncio.gather(failing_batch(db, opened), command_write(), return_exceptions=True)
    assert (await db.get_guild_settings(1))["embed_color"] == 0x00FF00
    assert await db.get_guild_clans(1) == []


async def test_a_failed_write_leaves_nothing_for_the_next_transaction(db):
    with pytest.raises(sqlite3.IntegrityError):  # the second row fails after the first went in
        await db.executemany(
            "INSERT INTO guild_clans (guild_id, clan_tag) VALUES (?, ?)", [(1, "#HALF"), (1, "#HALF")]
        )
    async with db.batch():
        await db.add_guild_clan(2, "#NEXT")
    assert await db.get_guild_clans(1) == []


async def test_a_failed_commit_leaves_nothing_for_the_next_transaction(db, monkeypatch):
    commit = db.conn.commit

    async def disk_error():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db.conn, "commit", disk_error)
    with pytest.raises(sqlite3.OperationalError):
        async with db.batch():
            await db.add_guild_clan(1, "#BATCH")
    with pytest.raises(sqlite3.OperationalError):
        await db.add_guild_clan(1, "#SINGLE")
    monkeypatch.setattr(db.conn, "commit", commit)
    await asyncio.wait_for(db.add_guild_clan(2, "#NEXT"), 1)  # the lock was let go
    assert await db.get_guild_clans(1) == []


async def test_cancelling_a_batch_rolls_it_back_and_lets_go_of_the_lock(db):
    opened = asyncio.Event()

    async def stuck_batch():
        async with db.batch():
            await db.add_guild_clan(1, "#CANCELLED")
            opened.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(stuck_batch())
    await opened.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(db.add_guild_clan(2, "#NEXT"), 1)
    assert await db.get_guild_clans(1) == [] and await db.get_guild_clans(2) == ["#NEXT"]


async def test_reading_existing_settings_doesnt_wait_for_writes(db):
    await db.set_guild_setting(1, "embed_color", 0x123456)
    opened, release = asyncio.Event(), asyncio.Event()

    async def long_batch():
        async with db.batch():
            await db.add_guild_clan(1, "#SLOW")
            opened.set()
            await release.wait()

    task = asyncio.create_task(long_batch())
    await opened.wait()
    try:
        settings = await asyncio.wait_for(db.get_guild_settings(1), 0.2)  # most commands read these
    finally:
        release.set()
        await task
    assert settings["embed_color"] == 0x123456
    assert (await db.get_guild_settings(2))["embed_color"] is None  # a new server's row is still made
    assert await db.fetchval("SELECT COUNT(*) FROM guild_settings WHERE guild_id = 2") == 1


async def test_nested_batches_in_one_task_commit_or_roll_back_together(db):
    async with db.batch():
        await db.add_guild_clan(1, "#OUTER")
        async with db.batch():
            await db.add_guild_clan(1, "#INNER")
        await db.set_clan_alias(1, "#INNER", "inner")
    assert sorted(await db.get_guild_clans(1)) == ["#INNER", "#OUTER"]
    with pytest.raises(RuntimeError):
        async with db.batch():
            await db.add_guild_clan(2, "#OUTER")
            async with db.batch():
                await db.add_guild_clan(2, "#INNER")
                raise RuntimeError
    assert await db.get_guild_clans(2) == []
    assert db.rollbacks == 1


async def test_live_messages(db):
    await db.upsert_live_message(1, "war_embed", "#C", 5, options={"a": 1})
    await db.set_live_message_id(1, "war_embed", "#C", 777)
    rows = await db.live_messages("war_embed")
    assert rows[0]["message_id"] == 777


async def test_a_failed_start_closes_the_connection(monkeypatch):
    """Left open, its thread keeps the program (or the test run) from ending."""
    from clashhero.db import Database

    monkeypatch.setattr(Database, "_schema_scripts", staticmethod(lambda: ["CREATE TABLE broken ("]))
    db = Database(":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await db.connect()
        with pytest.raises(RuntimeError, match="not connected"):
            await db.fetchval("SELECT 1")
    finally:
        await db.close()


async def test_columns_added_to_existing_database(tmp_path):
    import aiosqlite

    from clashhero.db import Database

    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as conn:  # a database from before the columns existed
        await conn.execute(
            "CREATE TABLE legend_events (id INTEGER PRIMARY KEY, player_tag TEXT, legend_day TEXT, "
            "season_id TEXT, kind TEXT, trophies INTEGER, trophies_after INTEGER, occurred_at TEXT)"
        )
        await conn.commit()
    db = Database(path)
    await db.connect()
    cols = {r[1] for r in await db.fetchall("PRAGMA table_info(legend_events)")}
    assert {"opponent_tag", "army_share_code", "stars"} <= cols
    await db.close()
    db = Database(path)  # second start is a no-op
    await db.connect()
    await db.close()


async def test_stored_opponent_town_halls_raised_once(tmp_path):
    import aiosqlite

    from clashhero.db import Database

    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as conn:  # battles saved with the log's zero-based level
        await conn.execute(
            "CREATE TABLE legend_events (id INTEGER PRIMARY KEY, player_tag TEXT, legend_day TEXT, "
            "season_id TEXT, kind TEXT, trophies INTEGER, trophies_after INTEGER, occurred_at TEXT, "
            "opponent_th INTEGER)"
        )
        await conn.executemany(
            "INSERT INTO legend_events (id, kind, opponent_th) VALUES (?, 'defense', ?)",
            [(1, 17), (2, 16), (3, 0), (4, None)],
        )
        await conn.commit()
    for _ in range(2):  # the second start leaves them alone
        db = Database(path)
        await db.connect()
        try:
            rows = await db.fetchall("SELECT opponent_th FROM legend_events ORDER BY id")
        finally:
            await db.close()
        assert [r[0] for r in rows] == [18, 17, 0, None]


async def test_fresh_database_keeps_new_battles(tmp_path):
    from clashhero.db import Database

    path = tmp_path / "new.db"
    db = Database(path)
    await db.connect()
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, opponent_th) VALUES ('#A', '2026-11-11', '2026-11-02', 'attack', 40, 5040, "
        "'2026-11-11T12:00:00+00:00', 18)"
    )
    await db.close()
    db = Database(path)
    await db.connect()
    try:
        th = await db.fetchval("SELECT opponent_th FROM legend_events")
    finally:
        await db.close()
    assert th == 18
