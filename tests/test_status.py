from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import discord
import pytest
from test_collector import NOW, setup  # noqa: F401

from clashhero.cogs._log_embeds import maintenance_embed
from clashhero.cogs.status import presence_for, status_fields, tracking_text
from clashhero.services.pace import CycleStats, PaceMonitor
from clashhero.utils.fmt import duration, maintenance_notice, make_embed


def test_duration():
    assert duration(45) == "0m"
    assert duration(4320) == "1h 12m"
    assert duration(3 * 86400 + 7200 + 60) == "3d 2h"


def test_presence():
    status, activity = presence_for(True, 3, 2, 1)
    assert status is discord.Status.idle and "maintenance" in activity.name
    status, activity = presence_for(False, 1, 1, 0)
    assert status is discord.Status.online and activity.name == "/help for commands"
    status, activity = presence_for(False, 1, 1, 1)
    assert activity.name == "1 clan in 1 server"
    assert presence_for(False, 12, 1234, 1)[1].name == "12 clans in 1,234 servers"


def test_status_fields():
    now = datetime(2026, 11, 8, 12, tzinfo=UTC)
    fields = dict(
        status_fields(
            in_maintenance=True,
            maintenance_since=now - timedelta(minutes=72),
            last_success={"clans": now},
            now=now,
        )
    )
    assert "maintenance" in fields["Clash of Clans API"] and "1h 12m" in fields["Clash of Clans API"]
    assert "waiting for first update" in fields["Last updated"]
    assert fields["Last updated"].split("\n")[0] == f"🏰 Clans & donations: <t:{int(now.timestamp())}:R>"
    assert fields["Last updated"].split("\n")[2] == "⚔️ Wars & CWL: waiting for first update"
    fields = dict(status_fields(in_maintenance=False, maintenance_since=None, last_success={}, now=now))
    assert fields["Clash of Clans API"] == "✅ Online"


async def test_embeds_carry_a_notice_during_maintenance(db):
    collector = NS(in_maintenance=True, maintenance_since=datetime(2026, 11, 8, 9, 30, tzinfo=UTC))
    client = NS(db=db, collector=collector)
    e = await make_embed(client, 1, title="x")
    assert e.author.name and "09:30 UTC" in e.author.name
    collector.in_maintenance = False
    assert maintenance_notice(client) is None
    assert (await make_embed(client, 1, title="x")).author.name is None


def test_maintenance_ended_embed_shows_duration():
    at = datetime(2026, 11, 8, 12, tzinfo=UTC)
    e = maintenance_embed(False, at, at - timedelta(minutes=95))
    assert "1h 35m" in e.description


async def test_collector_tracks_maintenance_window(setup, monkeypatch):  # noqa: F811
    bot, coc_fake, col = setup
    monkeypatch.setattr("clashhero.services.collector.OUTAGE_CLEAR_SECONDS", 0)

    async def down():
        raise coc.Maintenance(NS(status=503, reason="maintenance"), {})

    async def up():
        return "ok"

    try:
        await col._guarded(down())
    except Exception as e:  # pragma: no cover - constructor differences across coc versions
        pytest.skip(f"couldn't build coc.Maintenance: {e!r}")
    assert col.in_maintenance and col.maintenance_since is not None
    await col._guarded(down())  # still down: no second "started" event
    for _ in range(3):
        await col._guarded(up())
    events = [e for n, e in bot.events if n == "clash_maintenance"]
    assert [e.started for e in events] == [True, False]
    assert events[1].since is not None and not col.in_maintenance
    stats = CycleStats("players", 5, 60, oldest_read_age=9999, not_reached=3)
    assert col.pace.record(stats, datetime.now(UTC)) is None  # the catch-up after maintenance is held


def test_tracking_text():
    assert tracking_text(12, 3400) == "🏰 **12** clans · **3,400** players"


def test_status_shows_stretching_and_falling_behind():
    now = datetime(2026, 11, 8, 12, tzinfo=UTC)
    pace = PaceMonitor(600)
    plain = dict(
        status_fields(in_maintenance=False, maintenance_since=None, last_success={}, now=now, pace=pace)
    )
    assert len(plain["Last updated"].split("\n")) == 4
    pace.record(CycleStats("players", 10, 60, oldest_read_age=660), now)
    lines = dict(
        status_fields(in_maintenance=False, maintenance_since=None, last_success={}, now=now, pace=pace)
    )["Last updated"].split("\n")
    assert lines[4:] == ["⏱️ Quiet players every ~11 min", "⚠️ Falling behind: add API keys or a bigger server"]
