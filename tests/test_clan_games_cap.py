"""Clan Games points: for the clan each player counts up to 10,000 (or the cap that was given), so
one over-counted total can't change it for everyone. 4,000 is the personal goal: reminders and the
"goal reached" marks go by it. And the collector doesn't book a gain that may span an earlier Clan
Games."""

import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from test_collector import FakeBot, FakeCoc, player_obj

from clashhero.cogs import autoboards
from clashhero.cogs import logs as logs_mod
from clashhero.cogs.logs import Logs
from clashhero.cogs.reminders import Reminders
from clashhero.cogs.summary import Summary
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
    event = await Reminders(NS(db=db))._active_event("games", "#AAA", DURING)
    left = [(p.player_tag, p.detail) for p in await event.pending()]
    assert left == [("#Y", "1,200/4,000")]  # #X is done


async def test_reminders_stop_at_the_personal_goal(db):
    await seed(db, "#C", {"#A": 3900, "#B": 4000, "#D": 9000})
    event = await Reminders(NS(db=db))._active_event("games", "#C", DURING)
    assert [(p.player_tag, p.detail) for p in await event.pending()] == [("#A", "3,900/4,000")]


async def test_the_log_shows_the_way_to_the_goal_and_then_the_points(db, monkeypatch):
    await db.set_clan_log(1, "#C", "clan_games", 100)
    posted = []

    async def send_clan_log(bot, clan_tag, log_type, embed, **kw):
        posted.append(embed)

    monkeypatch.setattr(logs_mod, "send_clan_log", send_clan_log)
    gains = {"#A": ["Al", 300, 3900], "#B": ["Bo", 200, 4000], "#D": ["Cy", 100, 10450]}
    await Logs(NS(db=db))._post_clan_games("#C", gains)
    [embed] = posted
    assert [line.split(" · ")[1] for line in embed.description.split("\n")] == [
        "3,900/4,000",
        "4,000 ▲",
        "10,450 ▲",  # not 10,450/4,000
    ]


async def test_the_clan_games_board_counts_each_player_up_to_10000(db):
    await seed(db, "#C", {"#A": 10450, "#B": 4000, "#D": 1500})
    body = await autoboards._clan_games(db, ["#C"], {"#C": "Main"}, DURING)
    head, row = body.split("```")[1].strip().split("\n")[:2]
    assert head.split() == ["POINTS", "TIER", "PLR", "4K+", "CLAN"]
    assert row.split() == ["15,500", "3/6", "3", "2", "Main"]  # two reached the goal


async def test_the_clan_games_summary_counts_each_player_up_to_10000(db, monkeypatch):
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: DURING)
    await seed(db, "#C", {"#A": 10450, "#B": 4000, "#D": 1500})
    await db.execute(  # a member who didn't play: PLR counts who took part
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#E', 'Eve', '#C', 'x')"
    )
    e = await Summary(NS(db=db, coc=None))._page_clan_games(1, ["#C"], {"#C": "Main"}, None)
    head, row = e.description.split("```")[1].strip().split("\n")[:2]
    assert head.split() == ["POINTS", "TIER", "PLR", "4K+", "CLAN"]
    assert row.split() == ["15,500", "3/6", "3", "2", "Main"]  # two reached the goal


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
