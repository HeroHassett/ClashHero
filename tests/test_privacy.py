from datetime import UTC, datetime, timedelta

from clashhero.services import privacy

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


async def seed_guild(db, guild_id):
    await db.add_guild_clan(guild_id, "#C")
    await db.set_clan_log(guild_id, "#C", "donations", 10)
    await db.get_guild_settings(guild_id)
    await db.execute(
        "INSERT INTO rosters (guild_id, clan_tag, name, category) VALUES (?, '#C', 'R', 'cwl')", (guild_id,)
    )
    rid = await db.fetchval("SELECT id FROM rosters WHERE guild_id = ?", (guild_id,))
    await db.execute(
        "INSERT INTO roster_members (roster_id, player_tag, user_id) VALUES (?, '#P', 42)", (rid,)
    )


async def test_purge_guild_removes_everything_for_that_guild_only(db):
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    report = await privacy.purge_guild(db, 1)
    assert report.total > 0
    for table in ("guild_clans", "clan_logs", "guild_settings", "rosters"):
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE guild_id = 1") == 0
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table} WHERE guild_id = 2") == 1
    # cascade removed guild 1's roster members, kept guild 2's
    assert await db.fetchval("SELECT COUNT(*) FROM roster_members") == 1


async def test_purge_user(db):
    await db.link_player("#P", 42)
    await db.link_player("#Q", 7)
    await db.execute(
        "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, created_by) "
        "VALUES (1, 42, '#P', 42)"
    )
    await db.execute(
        "INSERT INTO reminders (guild_id, type, clans, duration_seconds, message, channel_id, created_by) "
        "VALUES (1, 'war', '#C', 3600, 'hi', 5, 42)"
    )
    summary = await privacy.user_data_summary(db, 42)
    assert summary["player_links"] == 1 and summary["legend_subscriptions"] == 1
    await privacy.purge_user(db, 42)
    assert await db.get_linked_tags(42) == []
    assert await db.get_linked_tags(7) == ["#Q"]
    assert await db.fetchval("SELECT COUNT(*) FROM legend_subscriptions") == 0
    # server config they created stays, but anonymised
    assert await db.fetchval("SELECT created_by FROM reminders") == 0
    assert await privacy.user_data_summary(db, 42) == {}


async def test_departures_grace_period(db):
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    missing = await privacy.note_departures(db, {2}, NOW)
    assert missing == {1}
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=1)) == []
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=8)) == [1]
    assert await db.get_guild_clans(1) == []
    assert await db.get_guild_clans(2) == ["#C"]


async def test_rejoin_cancels_departure(db):
    await seed_guild(db, 1)
    await privacy.note_departures(db, set(), NOW)
    await privacy.note_departures(db, {1}, NOW + timedelta(days=1))
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=30)) == []


async def _alert(db, guild_id, channel_id, user_id=42, tag="#P"):
    await db.execute(
        "INSERT INTO legend_subscriptions (guild_id, user_id, player_tag, channel_id, created_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (guild_id, user_id, tag, channel_id, user_id),
    )


async def test_purge_guild_keeps_dm_alerts(db):
    """An alert sent to someone's DMs is theirs, not the server's: it outlives the server (detached
    from it); alerts posted in the server's channels go with it."""
    await _alert(db, 1, 0)  # DM, set up in server 1
    await _alert(db, 1, 55, tag="#Q")  # posted in a channel of server 1
    await _alert(db, 2, 0, tag="#R")
    await privacy.purge_guild(db, 1)
    rows = await db.fetchall(
        "SELECT guild_id, player_tag, channel_id FROM legend_subscriptions ORDER BY player_tag"
    )
    assert [tuple(r) for r in rows] == [(None, "#P", 0), (2, "#R", 0)]


async def test_alerts_set_up_in_dms_are_not_a_server(db):
    await seed_guild(db, 1)
    await _alert(db, None, 0)  # set up in DMs: no server
    assert await privacy.known_guild_ids(db) == {1}
    assert await privacy.note_departures(db, {1}, NOW) == set()
    assert await db.fetchval("SELECT COUNT(*) FROM guild_departures") == 0


async def test_removal_while_offline_is_cleared_at_startup(db):
    """Kicked while the bot was off: noticed at the next start and deleted then, as a live kick is,
    keeping the DM alerts."""
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    await _alert(db, 1, 0)
    assert await privacy.settle_departures(db, {2}, NOW) == ([1], set())
    assert await db.get_guild_clans(1) == [] and await db.get_guild_clans(2) == ["#C"]
    assert await db.fetchval("SELECT COUNT(*) FROM guild_departures") == 0
    assert await db.fetchval("SELECT guild_id FROM legend_subscriptions") is None  # the DM alert stays
    assert await privacy.settle_departures(db, {2}, NOW) == ([], set())  # nothing left to do


async def test_noticed_earlier_is_cleared_at_the_next_start(db):
    """A server already waiting out the old grace period is cleared at the next start too."""
    await seed_guild(db, 1)
    await seed_guild(db, 2)
    await privacy.note_departures(db, {2}, NOW - timedelta(days=2))
    assert await privacy.settle_departures(db, {2}, NOW) == ([1], set())


async def test_most_servers_gone_at_once_waits(db):
    """Missing from most of its servers at once is more likely a wrong token or a Discord problem
    than real removals: nothing is deleted until the grace period ends."""
    for gid in (1, 2, 3):
        await seed_guild(db, gid)
    assert await privacy.settle_departures(db, {3}, NOW) == ([], {1, 2})
    assert await db.get_guild_clans(1) == ["#C"]
    assert await privacy.purge_departed_guilds(db, NOW + timedelta(days=8)) == [1, 2]
    assert await privacy.settle_departures(db, set(), NOW) == ([], {3})  # in no server at all


async def test_retention(db):
    old = (NOW - timedelta(days=500)).isoformat()
    recent = (NOW - timedelta(days=5)).isoformat()
    await db.execute(
        "INSERT INTO activity (player_tag, hour, count) VALUES ('#A', ?, 1), ('#A', ?, 1)",
        ((NOW - timedelta(days=100)).strftime("%Y-%m-%dT%H"), NOW.strftime("%Y-%m-%dT%H")),
    )
    await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start) VALUES ('#C','random','warEnded',?),"
        " ('#C','random','warEnded',?)",
        (old, recent),
    )
    await db.execute(
        "INSERT INTO players (player_tag, name, updated_at) VALUES ('#OLD','x',?), ('#LINKED','y',?)",
        (old, old),
    )
    await db.link_player("#LINKED", 1)
    report = await privacy.purge_old_data(db, NOW)
    assert report.rows["activity"] == 1 and report.rows["wars"] == 1 and report.rows["players"] == 1
    assert await db.fetchval("SELECT COUNT(*) FROM players") == 1


def test_record_lines_align_counts():
    from clashhero.cogs.privacy import record_lines

    assert record_lines({"links": 3, "flags (created by you)": 1200}) == [
        "`1,200` flags (created by you)",
        "`    3` links",
    ]
    assert record_lines({}) == []


def test_account_line(monkeypatch):
    from clashhero.cogs.privacy import account_line, fit_lines
    from clashhero.services.emojis import EMOJIS
    from clashhero.utils.fmt import player_link

    row = {"player_tag": "#P", "name": "Ann", "town_hall": 16, "verified": 1}
    assert account_line(row) == f"[Ann]({player_link('#P')}) `#P` · ✅ verified"
    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1>"})
    assert account_line({**row, "verified": 0}) == f"<:th16:1> [Ann]({player_link('#P')}) `#P`"
    assert account_line({**row, "name": None, "town_hall": None}).startswith(f"[#P]({player_link('#P')}) ·")
    fitted = fit_lines([f"line {i:03}" for i in range(300)], 100)
    assert len(fitted) <= 100 and fitted.endswith("more") and fitted.startswith("line 000\n")
