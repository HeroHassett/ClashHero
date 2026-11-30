"""Clan Games caps: every display and reminder uses the usual 4,000 unless a cap was given, so
one over-counted total can't change it for everyone; and the collector doesn't book a gain that
may span an earlier Clan Games."""

import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from test_collector import FakeBot, FakeCoc, player_obj

from clashhero.cogs import autoboards
from clashhero.cogs import logs as logs_mod
from clashhero.cogs.logs import Logs
from clashhero.cogs.reminders import Reminders
from clashhero.services.collector import Collector, games_gain_is_this_event
from clashhero.services.snapshots import PlayerSnap
from clashhero.utils.seasons import clan_games

DURING = datetime(2026, 11, 24, 12, tzinfo=UTC)  # November's Clan Games: 22nd 08:00 to 28th 08:00
GAMES_ID = clan_games(DURING).id


async def seed(db, clan, points: dict[str, int]) -> None:
    for tag, pts in points.items():
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, town_hall, updated_at) "
            "VALUES (?, ?, ?, 16, 'x')",
            (tag, tag, clan),
        )
        await db.execute(
            "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
            "VALUES (?, ?, ?, ?, 'x')",
            (GAMES_ID, tag, clan, pts),
        )


async def test_another_clans_over_count_doesnt_stop_reminders(db):
    await seed(db, "#AAA", {"#X": 4000, "#Y": 1200})
    await seed(db, "#ZZZ", {"#Q": 4300})  # some other server's clan, over-counted
    _key, _end, pending = await Reminders(NS(db=db))._active_event("games", "#AAA", DURING)
    assert [(p.player_tag, p.detail) for p in pending] == [("#Y", "1200/4000")]  # #X is done


async def test_logs_show_the_usual_cap_whatever_is_stored(db, monkeypatch):
    await seed(db, "#ZZZ", {"#Q": 4600})
    await db.set_clan_log(1, "#C", "clan_games", 100)
    posted = []

    async def send_clan_log(bot, clan_tag, log_type, embed, **kw):
        posted.append(embed)

    monkeypatch.setattr(logs_mod, "send_clan_log", send_clan_log)
    await Logs(NS(db=db))._post_clan_games("#C", {"#A": ["Al", 200, 3900], "#B": ["Bo", 100, 4000]})
    [embed] = posted
    assert "3,900/4,000" in embed.description and "4,000/4,000 ▲" in embed.description


async def test_the_clan_games_board_counts_each_player_up_to_4000(db):
    await seed(db, "#C", {"#A": 4300, "#B": 3000})
    body = await autoboards._clan_games(db, ["#C"], {"#C": "Main"}, DURING)
    head, row = body.split("```")[1].strip().split("\n")[:2]
    assert head.split() == ["POINTS", "TIER", "PLAYERS", "MAXED", "CLAN"]
    assert row.split() == ["7,000", "1/6", "2", "1", "Main"]  # 4,000 + 3,000; the leader is maxed


# ------------------------------------------------------------------ collector


def test_a_gain_counts_when_the_last_snapshot_is_from_after_the_last_clan_games():
    games = clan_games(DURING)
    october_end = datetime(2026, 10, 28, 8, tzinfo=UTC)
    assert games_gain_is_this_event(DURING - timedelta(minutes=5), games)
    assert games_gain_is_this_event(datetime(2026, 11, 22, 7, 58, tzinfo=UTC), games)  # just before it began
    assert games_gain_is_this_event(october_end, games)  # between the two Clan Games
    assert not games_gain_is_this_event(october_end - timedelta(minutes=1), games)  # October's too
    assert not games_gain_is_this_event(None, games)  # can't tell
    january = clan_games(datetime(2027, 1, 23, tzinfo=UTC))
    assert games_gain_is_this_event(datetime(2026, 12, 28, 9, tzinfo=UTC), january)
    assert not games_gain_is_this_event(datetime(2026, 12, 27, tzinfo=UTC), january)


async def polled(db, before: datetime, gained: int) -> list:
    """Poll a player at ``before`` with 10,000 lifetime points, then during November's Clan Games
    with ``gained`` more: the points booked for November."""
    coc = FakeCoc()
    bot = FakeBot(db, coc)
    col = Collector(bot)
    coc.player = player_obj(achievements=[NS(name="Games Champion", value=10000)])
    await col._poll_player("#A", before)
    coc.player = player_obj(achievements=[NS(name="Games Champion", value=10000 + gained)])
    await col._poll_player("#A", DURING)
    rows = await db.fetchall("SELECT games_id, points FROM clan_games_points")
    return [(r["games_id"], r["points"]) for r in rows]


async def test_collector_books_a_gain_from_a_recent_snapshot(db):
    assert await polled(db, DURING - timedelta(minutes=10), 150) == [(GAMES_ID, 150)]


async def test_collector_books_a_gain_from_between_the_clan_games(db):
    assert await polled(db, datetime(2026, 11, 10, tzinfo=UTC), 2200) == [(GAMES_ID, 2200)]


async def test_collector_skips_a_gain_that_may_span_last_months_clan_games(db):
    # Last polled mid-October, back during November's Clan Games with October's 4,000 + 2,200.
    assert await polled(db, datetime(2026, 10, 24, tzinfo=UTC), 6200) == []


async def test_collector_skips_a_gain_from_a_snapshot_of_unknown_time(db):
    col = Collector(FakeBot(db, FakeCoc()))
    old = PlayerSnap.from_coc(player_obj(achievements=[NS(name="Games Champion", value=10000)]))
    await col._apply_player_diff(old, dataclasses.replace(old, games_points=16200), DURING)
    assert await db.fetchall("SELECT * FROM clan_games_points") == []
