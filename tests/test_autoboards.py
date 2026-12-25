from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from clashhero.cogs import autoboards as cog
from clashhero.repos import autoboards as repo
from clashhero.repos import ranks
from clashhero.repos.autoboards import Schedule
from clashhero.utils.fmt import ts
from clashhero.utils.seasons import game_season, latest_clan_games, legend_day_bounds

ANCHOR = datetime(2026, 11, 2, 5, tzinfo=UTC)  # a Monday season start


def at(day: int, hour: int = 0, minute: int = 0, second: int = 0, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, minute, second, tzinfo=UTC)


# ------------------------------------------------------------------ pure schedule logic


def test_parse_hhmm():
    assert repo.parse_hhmm("18:30") == (18, 30)
    assert repo.parse_hhmm(" 9:05 ") == (9, 5)
    assert repo.parse_hhmm("0930") == (9, 30)
    assert repo.parse_hhmm("7") == (7, 0)
    assert repo.parse_hhmm("23:59 UTC") == (23, 59)
    for bad in ("24:00", "12:60", "ab", "", "1:2:3", "-1:00", "12345"):
        with pytest.raises(ValueError):
            repo.parse_hhmm(bad)


def test_schedule_validation_and_describe():
    for args in (("daily",), ("weekly", 1, 0), ("live", None, None, None, 5), ("hourly",)):
        with pytest.raises(ValueError):
            Schedule(*args)
    assert Schedule("daily", 18, 0).describe() == "Daily at 18:00 UTC"
    assert Schedule("weekly", 9, 5, 6).describe() == "Sundays at 09:05 UTC"
    assert Schedule("live", interval_minutes=15).describe() == "Live, every 15 min"
    assert Schedule("season_end").describe() == "At season end"


def test_slots_daily_weekly():
    daily = Schedule("daily", 18, 0)
    assert repo.previous_slot(daily, at(7, 17, 59)) == at(6, 18)
    assert repo.previous_slot(daily, at(7, 18)) == at(7, 18)
    assert repo.next_slot(daily, at(7, 18)) == at(8, 18)
    monday = Schedule("weekly", 12, 30, 0)  # 2026-11-07 is a Saturday
    assert repo.previous_slot(monday, at(7, 10)) == at(2, 12, 30)
    assert repo.next_slot(monday, at(7, 10)) == at(9, 12, 30)
    assert repo.previous_slot(monday, at(9, 12, 29)) == at(2, 12, 30)
    assert repo.previous_slot(monday, at(9, 12, 30)) == at(9, 12, 30)


def test_slots_season_and_legend_reset():
    season = Schedule("season_end")
    assert repo.previous_slot(season, at(7), ANCHOR) == ANCHOR
    assert repo.next_slot(season, at(7), ANCHOR) == at(30, 5)
    reset = Schedule("legend_reset")
    assert repo.previous_slot(reset, at(7, 4, 59)) == at(6, 5)
    assert repo.next_slot(reset, at(7, 4, 59)) == at(7, 5)
    assert repo.previous_slot(reset, at(7, 5)) == at(7, 5)


def test_daily_due_once_with_grace():
    s = Schedule("daily", 18, 0)
    last = repo.initial_last_run(s, at(7, 10))
    assert last == at(6, 18)  # today's 18:00 is the first post
    assert repo.due_slot(s, at(7, 17, 59), last) is None
    assert repo.due_slot(s, at(7, 18), last) == at(7, 18)
    assert repo.due_slot(s, at(7, 19, 59), last) == at(7, 18)  # late but within grace
    assert repo.due_slot(s, at(7, 20, 1), last) is None  # missed while offline
    assert repo.due_slot(s, at(7, 18, 1), at(7, 18)) is None  # already posted
    assert repo.due_slot(s, at(8, 18), at(7, 18)) == at(8, 18)
    # Created right after the slot: wait for tomorrow.
    assert repo.initial_last_run(s, at(7, 18, 0, 30)) == at(7, 18)


def test_season_end_waits_for_final_polls():
    s = Schedule("season_end")
    last = repo.initial_last_run(s, at(7), ANCHOR)
    assert last == ANCHOR
    assert repo.due_slot(s, at(30, 5, 14), last, ANCHOR) is None  # the last battles are still coming in
    slot = repo.due_slot(s, at(30, 5, 15), last, ANCHOR)
    assert slot == at(30, 5)
    assert repo.due_slot(s, at(30, 20), last, ANCHOR) == at(30, 5)  # 24h grace
    assert repo.due_slot(s, at(1, 6, month=12), last, ANCHOR) is None
    # The post describes the season that just ended.
    ref = repo.reference_time(s, slot, at(30, 5, 15))
    assert ref < at(30, 5) and game_season(ref, ANCHOR).id == "2026-11-02"
    assert repo.next_post_time(s, at(7), last, ANCHOR) == at(30, 5, 15)


def test_a_clan_games_board_ends_with_the_clan_games():
    s = Schedule("season_end", clan_games=True)
    december = at(28, 8, month=12)
    assert s.describe() == "When the Clan Games end"
    assert repo.previous_slot(s, at(24, month=12)) == at(28, 8)  # November's
    assert repo.next_slot(s, at(24, month=12)) == december
    assert repo.previous_slot(s, december) == december
    assert repo.next_slot(s, december) == datetime(2027, 1, 28, 8, tzinfo=UTC)
    last = repo.initial_last_run(s, at(24, month=12))
    assert repo.next_post_time(s, at(24, month=12), last) == at(28, 8, 15, month=12)
    assert repo.due_slot(s, at(28, 5, 15, month=12), last) is None  # only the season has ended
    assert repo.due_slot(s, at(28, 8, 14, month=12), last) is None
    assert repo.due_slot(s, at(28, 8, 15, month=12), last) == december


def _play(s: Schedule, created: datetime, until: datetime, away=()) -> tuple[list[str], list[str]]:
    """When a board is posted if the bot looks every quarter of an hour, but on the days ``away``. And the
    times it named beforehand as those of its next post."""
    now, last = created, repo.initial_last_run(s, created)
    posts, named = [], set()
    while now < until:
        if now.date().isoformat() not in away:
            if (slot := repo.due_slot(s, now, last)) is not None:
                posts.append(now)
                last = slot
            named.add(repo.next_post_time(s, now, last))
        now += timedelta(minutes=15)
    named = sorted(time for time in named if time < until)
    return [f"{t:%b %d %H:%M}" for t in posts], [f"{t:%b %d %H:%M}" for t in named]


@pytest.mark.parametrize(
    ("schedule", "until", "posts"),
    [
        (
            ("daily", 18, 0),
            24,
            ["Dec 26 18:00", "Dec 27 18:00", "Dec 28 18:00", "Jan 22 18:00", "Jan 23 18:00"],
        ),
        # They start and end at 08:00.
        (("daily", 8, 0), 24, ["Dec 27 08:00", "Dec 28 08:00", "Dec 29 08:00", "Jan 23 08:00"]),
        (("weekly", 18, 0, 1), 27, ["Dec 29 18:00", "Jan 26 18:00"]),  # Tuesdays
        (("legend_reset",), 24, ["Dec 27 05:15", "Dec 28 05:15", "Dec 29 05:15", "Jan 23 05:15"]),
    ],
)
def test_a_clan_games_board_rests_from_the_final_result_to_the_next_games(schedule, until, posts):
    s = Schedule(*schedule, clan_games=True)
    until = datetime(2027, 1, until, tzinfo=UTC)
    assert _play(s, at(26, 12, month=12), until) == (posts, posts)


def test_a_clan_games_board_created_between_two_games_starts_with_the_next():
    s = Schedule("daily", 18, 0, clan_games=True)
    now, until = datetime(2027, 1, 5, 12, tzinfo=UTC), datetime(2027, 1, 23, tzinfo=UTC)
    assert _play(s, now, until) == (["Jan 22 18:00"], ["Jan 22 18:00"])


def test_the_final_result_of_the_clan_games_comes_after_an_outage_too():
    s = Schedule("daily", 18, 0, clan_games=True)
    away = ("2026-12-28", "2026-12-29")
    posts, _ = _play(s, at(27, 12, month=12), datetime(2027, 1, 22, tzinfo=UTC), away)
    assert posts == ["Dec 27 18:00", "Dec 30 18:00"]


def test_other_boards_and_live_ones_dont_rest_between_two_clan_games():
    now, last = at(30, 18, month=12), at(29, 18, month=12)
    assert repo.due_slot(Schedule("daily", 18, 0), now, last) == now
    live = Schedule("live", interval_minutes=30, clan_games=True)
    assert repo.due_slot(live, now, last) == now


@pytest.mark.parametrize(
    ("slot", "season"),
    [
        (at(28, 2, month=12), "2026-11-30"),  # three hours before it ends
        (at(28, 5, month=12), "2026-11-30"),
        (at(28, 18, month=12), "2026-11-30"),
        (at(29, 4, 59, month=12), "2026-11-30"),
        (at(31, 18, month=12), "2026-12-28"),
        (datetime(2027, 1, 4, 18, tzinfo=UTC), "2026-12-28"),
    ],
)
def test_a_weekly_board_on_the_first_day_of_a_season_is_about_the_one_before(slot, season):
    """The new one has nothing to show yet, and the last week of the old one was on no weekly board."""
    weekly = Schedule("weekly", slot.hour, slot.minute, slot.weekday())
    assert game_season(repo.reference_time(weekly, slot, slot)).id == season
    daily = Schedule("daily", slot.hour, slot.minute)
    assert repo.reference_time(daily, slot, slot) == slot
    games = Schedule("weekly", slot.hour, slot.minute, slot.weekday(), clan_games=True)
    assert repo.reference_time(games, slot, slot) == slot


def test_a_weekly_board_thats_late_isnt_about_a_season_that_began_meanwhile():
    monday = Schedule("weekly", 4, 0, 0)
    ref = repo.reference_time(monday, at(28, 4, month=12), at(28, 5, 30, month=12))
    assert game_season(ref).id == "2026-11-30"


def test_legend_reset_created_just_after_reset_still_posts():
    s = Schedule("legend_reset")
    last = repo.initial_last_run(s, at(7, 5, 2))  # within the settle window
    assert last == at(6, 5)
    assert repo.due_slot(s, at(7, 5, 14), last) is None
    assert repo.due_slot(s, at(7, 5, 15), last) == at(7, 5)
    ref = repo.reference_time(s, at(7, 5), at(7, 5, 15))
    assert legend_day_bounds(ref)[0] == at(6, 5)


def test_live_interval():
    s = Schedule("live", interval_minutes=10)
    now = at(7, 12)
    assert repo.initial_last_run(s, now) is None
    assert repo.due_slot(s, now, None) == now
    assert repo.due_slot(s, now + timedelta(minutes=9), now) is None
    assert repo.due_slot(s, now + timedelta(minutes=9, seconds=31), now) is not None  # loop drift
    assert repo.due_slot(s, now + timedelta(minutes=10), now) is not None
    assert repo.next_post_time(s, now, now) == now + timedelta(minutes=10)
    assert repo.next_post_time(s, now, None) == now
    assert repo.reference_time(s, now, now) == now


def test_iso_roundtrip():
    assert repo.from_iso(repo.to_iso(at(7, 1, 2, 3))) == at(7, 1, 2, 3)
    assert repo.from_iso(None) is None
    assert repo.to_iso(datetime(2026, 11, 7, 1, 2, 3, 999)) == "2026-11-07T01:02:03+00:00"


# ------------------------------------------------------------------ storage


async def test_board_crud_and_claim(db):
    now = at(7, 10)
    s = Schedule("daily", 18, 0)
    b1 = await repo.create_board(db, 1, "donations", ["#A", "#B"], 100, s, 9, now)
    b2 = await repo.create_board(db, 1, "trophies", None, 100, Schedule("live", interval_minutes=10), 9, now)
    await repo.create_board(db, 2, "activity", None, 200, s, 9, now)
    with pytest.raises(ValueError):
        await repo.create_board(db, 1, "nope", None, 100, s, 9, now)
    assert await repo.count_boards(db, 1) == 2
    row = await repo.get_board(db, 1, b1)
    assert repo.board_clans(row) == ["#A", "#B"]
    assert repo.Schedule.from_row(row) == s
    assert repo.from_iso(row["last_run"]) == at(6, 18)
    live = await repo.get_board(db, 1, b2)
    assert live["last_run"] is None and repo.board_clans(live) == []
    assert await repo.get_board(db, 2, b1) is None
    # Compare-and-swap: only the first claim of a slot wins.
    assert await repo.claim_run(db, b1, row["last_run"], at(7, 18))
    assert not await repo.claim_run(db, b1, row["last_run"], at(7, 18))
    assert await repo.claim_run(db, b2, None, now)
    assert not await repo.claim_run(db, b2, None, now)
    await repo.set_message_id(db, b2, 555)
    assert (await repo.get_board(db, 1, b2))["message_id"] == 555
    assert not await repo.delete_board(db, 2, b1)
    assert await repo.delete_board(db, 1, b1)
    assert [r["id"] for r in await repo.guild_boards(db, 1)] == [b2]


# ------------------------------------------------------------------ rendering


async def tracked_since(db, when: datetime, *tags: str) -> None:
    """These clans were added to the server then."""
    await db.executemany(
        "UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?",
        [(f"{when:%Y-%m-%d %H:%M:%S}", tag) for tag in tags],
    )


async def _seed(db, season_id: str):
    await db.add_guild_clan(1, "#C1")
    await db.add_guild_clan(1, "#C2")
    await tracked_since(db, at(1, month=9), "#C1", "#C2")
    await db.execute(
        "INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C1','Alpha','x'), ('#C2','Beta','x')"
    )
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) VALUES "
        "('#P1','Ann',16,5300,'Legend I','#C1','x'), ('#P2','Bob',15,4100,'Unranked','#C2','x')"
    )
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, received, capital_gold, "
        "activity) VALUES (?, '#P1', '#C1', 1200, 300, 5000, 40), (?, '#P2', '#C2', 800, 100, 0, 12)",
        (season_id, season_id),
    )


async def test_render_every_board_type(db):
    now = datetime.now(UTC)
    season = game_season(now)
    await _seed(db, season.id)
    names = {"#C1": "Alpha", "#C2": "Beta"}
    tags = ["#C1", "#C2"]
    assert set(cog.RENDERERS) == set(repo.BOARD_TYPES)
    for board_type in repo.BOARD_TYPES:
        body = await cog.render_body(db, board_type, tags, names, now)
        assert body and len(body) <= 4096, board_type
    donations = await cog.render_body(db, "donations", tags, names, now)
    assert "Ann" in donations and "1,200" in donations and "Alpha" in donations
    single = await cog.render_body(db, "donations", ["#C1"], names, now)
    assert "Bob" not in single and "CLAN" not in single
    assert "Ann" in await cog.render_body(db, "capital", tags, names, now)
    assert "5,300" in await cog.render_body(db, "trophies", tags, names, now)
    legends = await cog.render_body(db, "legends", tags, names, now)
    assert "Ann" in legends and "Bob" not in legends  # only ranked-tracked players
    assert "No war attacks" in await cog.render_body(db, "war_stats", tags, names, now)


async def test_render_war_boards(db):
    now = datetime.now(UTC)
    season = game_season(now)
    await _seed(db, season.id)
    start = (season.start + timedelta(hours=1)).isoformat()
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
        "preparation_start, clan_stars, opponent_stars, clan_destruction, opponent_destruction, result) "
        "VALUES ('#C1', 'Rivals', 'random', 'warEnded', 2, 2, ?, 5, 3, 90.0, 60.0, 'win')",
        (start,),
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, 16, ?, ?)",
        [(war_id, "#P1", "Ann", 1, 0), (war_id, "#P2", "Bob", 2, 0), (war_id, "#X1", "Opp", 1, 1)],
    )
    await db.executemany(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#X1', ?, ?, 1, 0, 'x')",
        [(war_id, 1, "#P1", 3, 100.0), (war_id, 2, "#P1", 2, 80.0), (war_id, 3, "#P2", 3, 100.0)],
    )
    names = {"#C1": "Alpha", "#C2": "Beta"}
    stats_body = await cog.render_body(db, "war_stats", ["#C1"], names, now)
    assert "\n**67%** tripled (2/3) · ▼ **1** missed\n" in stats_body
    assert stats_body.index("Bob") < stats_body.index("Ann")  # 100% before 50%
    results = await cog.render_body(db, "war_results", ["#C1"], names, now)
    assert "**Recent wars**\n▲ ★ **5**–3 · vs Rivals" in results
    assert "100%" in results


async def test_the_hit_rate_board_before_anybody_attacked(db):
    """The season's first war can end without an attack: no rate of nothing, and no empty table."""
    now = datetime.now(UTC)
    season = game_season(now)
    await _seed(db, season.id)
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
        "preparation_start, result) VALUES ('#C1', 'Rivals', 'random', 'warEnded', 2, 2, ?, 'lose')",
        ((season.start + timedelta(hours=1)).isoformat(),),
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, 16, ?, 0)",
        [(war_id, "#P1", "Ann", 1), (war_id, "#P2", "Bob", 2)],
    )
    body = await cog.render_body(db, "war_stats", ["#C1"], {"#C1": "Alpha"}, now)
    assert body.splitlines()[2:] == ["No attacks yet · ▼ **4** missed"]


async def test_boards_with_nothing_to_count_yet_say_what_and_since_when(db):
    """The first days of a season: one sentence, never bare column heads (or tables of zeros)."""
    now = datetime.now(UTC)
    season = game_season(now)
    await _seed(db, season.id)
    since = f"{season.start:%b} {season.start.day}"
    await db.execute("UPDATE season_stats SET donations = 0, received = 0, capital_gold = 0, activity = 0")
    names = {"#C1": "Alpha", "#C2": "Beta"}
    for board, text in (
        ("donations", f"No donations recorded since the season started on {since}."),
        ("capital", f"No capital gold contributions recorded since the season started on {since}."),
        ("activity", f"No activity recorded since the season started on {since}."),
        ("war_results", f"No regular war results recorded this season (wars started since {since})."),
        ("clan_games", "No Clan Games points yet."),
    ):
        for tags in (["#C1", "#C2"], ["#C1"]):
            body = await cog.render_body(db, board, tags, names, now)
            assert body.splitlines()[-1] == text and "```" not in body, board
    await db.execute("DELETE FROM players")
    assert await cog.render_body(db, "trophies", ["#C1", "#C2"], names, now) == "No members recorded yet."


WON = {
    "war_type": "random",
    "result": "win",
    "opponent_name": "Rivals",
    "clan_stars": 60,
    "opponent_stars": 36,
    "clan_destruction": 100.0,
    "opponent_destruction": 73.0,
}
EVEN = {**WON, "clan_stars": 44, "opponent_stars": 44}


@pytest.mark.parametrize(
    ("war", "line"),
    [
        (WON, "▲ ★ **60**–36 · **Alpha** vs Rivals"),
        ({**WON, "war_type": "cwl"}, "▲ ★ **60**–36 · CWL · **Alpha** vs Rivals"),
        ({**WON, "war_type": "friendly"}, "▲ ★ **60**–36 · Friendly · **Alpha** vs Rivals"),
        ({**WON, "result": "lose", "clan_stars": 20}, "▼ ★ **20**–36 · **Alpha** vs Rivals"),
        ({**EVEN, "result": "tie", "opponent_destruction": 100.0}, "➖ ★ **44**–44 · **Alpha** vs Rivals"),
        ({**WON, "opponent_name": None}, "▲ ★ **60**–36 · **Alpha**"),
    ],
)
def test_a_recent_war_has_its_result_first(war, line):
    assert cog.recent_war_line(war, "Alpha") == line


def test_a_recent_war_has_the_percentages_that_decided_it():
    """Only then: the stars were even."""
    lost = {**EVEN, "result": "lose", "clan_destruction": 99.1, "opponent_destruction": 99.34}
    assert cog.recent_war_line(lost, "A") == "▼ ★ **44**–44 · 99.1%–99.3% · **A** vs Rivals"
    close = {**EVEN, "clan_destruction": 99.13, "opponent_destruction": 99.07}  # both 99.1
    assert cog.recent_war_line(close, "A") == "▲ ★ **44**–44 · 99.13%–99.07% · **A** vs Rivals"


def test_a_recent_war_without_a_known_result_has_no_score():
    """The bot missed the end, and no war log told it: what it saw last isn't the final score."""
    unseen = {**WON, "result": None, "war_type": "cwl"}
    assert cog.recent_war_line(unseen, "Alpha") == "• Final score not known · CWL · **Alpha** vs Rivals"


def test_a_recent_war_has_the_bots_own_signs(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    names = ("ui_arrow_down", "ui_war_star", "ui_draw")
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in names})
    lost = {**WON, "result": "lose", "clan_stars": 20}
    assert cog.recent_war_line(lost, "A").startswith("<:ui_arrow_down:1> <:ui_war_star:1> **20**–36 · ")
    assert cog.recent_war_line({**EVEN, "result": "tie"}, "A").startswith("<:ui_draw:1> <:ui_war_star:1> ")


async def test_a_board_of_one_clan_leaves_its_name_out_of_the_recent_wars(db):
    now = datetime.now(UTC)
    await seed_three(db, now)
    await db.execute("UPDATE wars SET clan_stars = 60, opponent_stars = 36 WHERE id = 1")
    several = await cog.render_body(db, "war_results", list(THREE), THREE, now)
    assert "\n▲ ★ **60**–36 · **Alpha** vs Rivals" in several
    one = await cog.render_body(db, "war_results", ["#C1"], THREE, now)
    assert one.endswith("**Recent wars**\n▲ ★ **60**–36 · vs Rivals")


# ------------------------------------------------------------------ titles, footers, a row for every clan

THREE = {"#C1": "Alpha", "#C2": "Beta", "#C3": "Gamma"}


async def seed_three(db, now: datetime) -> None:
    """``_seed`` with a won war of Alpha, a lost one of Beta and Clan Games points of both, and a third
    clan without any numbers."""
    start = game_season(now).start.isoformat()
    await _seed(db, game_season(now).id)
    await db.add_guild_clan(1, "#C3")
    await tracked_since(db, at(1, month=9), "#C3")
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C3', 'Gamma', 'x')")
    await db.executemany(
        "INSERT INTO wars (id, clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
        "preparation_start, end_time, result) VALUES (?, ?, 'Rivals', 'random', 'warEnded', 1, 2, ?, ?, ?)",
        [(1, "#C1", start, start, "win"), (2, "#C2", start, start, "lose")],
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (1, '#P1', 'Ann', 16, 1, 0)"
    )
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, is_opponent, seen_at) VALUES (1, 1, '#P1', '#X1', 3, 100, 1, 0, 'x')"
    )
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, ?, ?, 'x')",
        [(latest_clan_games(now).id, "#P1", "#C1", 4200), (latest_clan_games(now).id, "#P2", "#C2", 800)],
    )


async def _embed(db, board: str, clans=None, **bot) -> discord.Embed:
    """What a board shows now."""
    now = datetime.now(UTC)
    bid = await repo.create_board(db, 1, board, clans, 100, Schedule("daily", 18, 0), 9, now)
    boards = cog.Autoboards(NS(db=db, **bot))
    return await boards.build_embed(await repo.get_board(db, 1, bid), now, now)


@pytest.mark.parametrize(
    ("board", "row"),
    [
        ("donations", ["0", "0", "Gamma"]),
        ("trophies", ["0", "0", "0", "Gamma"]),
        ("war_results", ["0", "0", "0", "—", "Gamma"]),
        ("clan_games", ["0", "0/6", "0", "Gamma"]),
        ("capital", ["0", "Gamma"]),
        ("activity", ["0", "Gamma"]),
    ],
)
async def test_a_clan_without_numbers_has_a_row_too(db, board, row):
    """At the end. It isn't named anywhere else."""
    now = datetime.now(UTC)
    await seed_three(db, now)
    body = await cog.render_body(db, board, ["#C3", "#C1", "#C2"], THREE, now)
    clans = [line.split() for line in body.split("```")[1].strip().splitlines()]
    assert len(clans) == 4 and clans[-1] == row


@pytest.mark.parametrize(
    ("board", "title"),
    [
        ("donations", "🟣 Donations"),
        ("trophies", "🏆 Trophies"),
        ("legends", "🏅 Ranked / legend leaderboard"),
        ("war_stats", "⚔️ War attacks"),
        ("war_results", "⚔️ War results"),
        ("capital", "🏰 Capital Gold contributions"),
        ("activity", "⏱️ Activity"),
    ],
)
async def test_a_boards_title_has_its_icon_and_leaves_the_season_to_the_line_below(db, board, title):
    await seed_three(db, datetime.now(UTC))
    embed = await _embed(db, board)
    assert embed.title == title
    assert not any(line.startswith(title[0]) for line in embed.description.splitlines())  # nor inside again


def test_the_choices_say_which_boards_are_about_the_season():
    seasonal = [c.value for c in cog.BOARD_CHOICES if c.name.endswith(" (season)")]
    assert seasonal == ["donations", "war_stats", "war_results", "capital", "activity"]


@pytest.mark.parametrize(
    "board", ["donations", "trophies", "war_results", "clan_games", "capital", "activity"]
)
async def test_the_footer_leaves_the_clans_to_the_table(db, board):
    await seed_three(db, datetime.now(UTC))
    embed = await _embed(db, board)
    assert embed.footer.text == "Daily at 18:00 UTC"
    assert all(name in embed.description for name in THREE.values())


@pytest.mark.parametrize("board", ["legends", "war_stats"])
async def test_the_footer_names_the_clans_of_a_board_that_lists_only_players(db, board):
    await seed_three(db, datetime.now(UTC))
    await db.execute("UPDATE players SET name = 'CLAN'")  # not the heading of a table of clans
    assert (await _embed(db, board)).footer.text == "Alpha, Beta, Gamma · Daily at 18:00 UTC"


async def test_the_footer_names_the_clans_while_there_is_nothing_to_list(db):
    await seed_three(db, datetime.now(UTC))
    await db.execute("DELETE FROM season_stats")
    embed = await _embed(db, "donations")
    assert "No donations recorded" in embed.description
    assert embed.footer.text == "Alpha, Beta, Gamma · Daily at 18:00 UTC"


async def test_a_single_clan_is_named_once(db):
    await seed_three(db, datetime.now(UTC))
    embed = await _embed(db, "legends", ["#C1"])
    assert (embed.author.name, embed.footer.text) == ("Alpha", "Daily at 18:00 UTC")
    # The notice that the game's data is paused takes the line at the top.
    down = NS(in_maintenance=True, maintenance_since=None)
    embed = await _embed(db, "legends", ["#C1"], collector=down)
    assert "maintenance" in embed.author.name and embed.footer.text == "Alpha · Daily at 18:00 UTC"


# ------------------------------------------------------------------ since when it's counted


def since_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("-#") and "points count" not in line]


async def _small_print(db, board: str, clans, now: datetime) -> list[str]:
    return since_lines(await cog.render_body(db, board, clans, THREE, now))


@pytest.mark.parametrize(
    ("board", "counted"),
    [
        ("war_stats", "Regular wars counted"),  # the CWL rounds from before are loaded too
        ("war_results", "Counted"),
        ("capital", "Counted"),
        ("activity", "Counted"),
    ],
)
async def test_a_board_says_since_when_a_new_clan_is_counted(db, board, counted):
    """Added in the middle of the season, a clan has far fewer wars than its players remember."""
    now = at(20)
    await seed_three(db, now)
    assert await _small_print(db, board, ["#C1"], now) == []  # added before the season
    await tracked_since(db, at(9, 12), "#C1")
    since = ts(at(9, 12), "D")
    assert await _small_print(db, board, ["#C1"], now) == [
        f"-# {counted} since {since}, when ClashHero started tracking this clan."
    ]
    await tracked_since(db, at(12, 12), "#C2", "#C3")
    assert await _small_print(db, board, list(THREE), now) == [
        f"-# Alpha: {counted.lower()} since {since}",
        f"-# Beta, Gamma: {counted.lower()} since {ts(at(12, 12), 'D')}",
    ]


async def test_a_clan_games_board_says_since_when_a_new_clan_is_counted(db):
    await seed_three(db, at(24))
    await tracked_since(db, at(10), "#C1")  # in the middle of the season, but before the games
    assert await _small_print(db, "clan_games", ["#C1"], at(24)) == []
    await tracked_since(db, at(23, 12), "#C1")
    assert await _small_print(db, "clan_games", ["#C1"], at(24)) == [
        f"-# Counted since {ts(at(23, 12), 'D')}, when ClashHero started tracking this clan."
    ]
    await tracked_since(db, at(29), "#C1")
    assert await _small_print(db, "clan_games", ["#C1"], at(29, 12)) == [
        f"-# ClashHero started tracking this clan on {ts(at(29), 'D')}, after these games."
    ]


@pytest.mark.parametrize("board", ["donations", "trophies", "legends"])
async def test_boards_that_miss_nothing_of_a_new_clan_dont_say_when_it_was_added(db, board):
    """The game counts the donations of the whole season itself, the other two show today."""
    await seed_three(db, at(20))
    await tracked_since(db, at(9), "#C1")
    assert await _small_print(db, board, ["#C1"], at(20)) == []


# ------------------------------------------------------------------ posting


class _Message:
    def __init__(self, channel, mid):
        self.channel, self.id = channel, mid

    async def edit(self, **kw):
        if self.id in self.channel.deleted:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Message")
        self.channel.edits.append((self.id, kw))

    async def delete(self):
        self.channel.deleted.add(self.id)


class _Channel:
    def __init__(self):
        self.sent, self.edits, self.deleted = [], [], set()

    async def send(self, **kw):
        self.sent.append(kw)
        return _Message(self, 1000 + len(self.sent))

    def get_partial_message(self, mid):
        return _Message(self, mid)


class _Bot:
    def __init__(self, db, channels, forbidden=()):
        self.db, self.channels, self.forbidden = db, channels, set(forbidden)

    def get_channel(self, cid):
        return self.channels.get(cid)

    async def fetch_channel(self, cid):
        if cid in self.forbidden:
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Channel")


async def test_run_fixed_board_posts_once(db):
    await _seed(db, game_season(at(7)).id)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    bid = await repo.create_board(db, 1, "donations", None, 100, Schedule("daily", 18, 0), 9, at(7, 10))
    stale = await repo.get_board(db, 1, bid)
    assert await boards.run_board(stale, at(7, 17)) is None
    assert await boards.run_board(stale, at(7, 18)) == "ok"
    assert await boards.run_board(stale, at(7, 18, 1)) is None  # stale row: claim fails
    fresh = await repo.get_board(db, 1, bid)
    assert await boards.run_board(fresh, at(7, 18, 1)) is None
    assert len(ch.sent) == 1
    embed = ch.sent[0]["embed"]
    assert embed.title == "🟣 Donations" and embed.footer.text == "Daily at 18:00 UTC"
    assert embed.author.name is None  # several clans: no single badge
    assert "**Top donors**" in embed.description


async def _due_board(db, schedule, created, *, kind="trophies", fresh=()):
    """A board, its channel, and the bot's collector, which has read only the ``fresh`` loops lately."""
    await _seed(db, game_season(created).id)
    ch = _Channel()
    bot = _Bot(db, {100: ch})
    bot.collector = NS(in_maintenance=False, fresh=set(fresh))
    bot.collector.fresh_for = lambda *loops: bot.collector.fresh >= set(loops)
    bid = await repo.create_board(db, 1, kind, None, 100, schedule, 9, created)
    return cog.Autoboards(bot), await repo.get_board(db, 1, bid), ch


async def test_the_final_standings_wait_for_the_seasons_last_battles(db):
    """The API was down over the reset: what is stored is from before it."""
    boards, row, ch = await _due_board(db, Schedule("season_end"), at(27, month=12), fresh=["wars"])
    assert await boards.run_board(row, at(28, 5, 15, month=12)) is None
    assert await boards.run_board(row, at(28, 9, 0, month=12)) is None and ch.sent == []
    boards.bot.collector.fresh = {"clans", "players"}
    assert await boards.run_board(row, at(28, 9, 1, month=12)) == "ok" and len(ch.sent) == 1


async def test_a_board_shows_what_there_is_before_its_time_is_over(db):
    """A daily board may be two hours late, no more. It says itself that its numbers may be old."""
    boards, row, ch = await _due_board(db, Schedule("daily", 18, 0), at(7, 10))
    vars(boards.bot.collector).update(in_maintenance=True, outage=True, maintenance_since=at(7, 17))
    assert await boards.run_board(row, at(7, 19, 54)) is None
    assert await boards.run_board(row, at(7, 19, 55)) == "ok"
    [embed] = [sent["embed"] for sent in ch.sent]
    assert "hasn't responded since 17:00 UTC: data is paused" in embed.author.name


@pytest.mark.parametrize(
    ("kind", "loops"),
    [("trophies", ["clans", "players"]), ("war_stats", ["wars"]), ("war_results", ["wars"])],
)
async def test_a_board_waits_only_for_the_numbers_it_shows(db, kind, loops):
    others = {"clans", "players", "wars"} - set(loops)
    daily = Schedule("daily", 18, 0)
    boards, row, _ = await _due_board(db, daily, at(7, 10), kind=kind, fresh=others)
    assert await boards.run_board(row, at(7, 18)) is None
    boards.bot.collector.fresh = set(loops)
    assert await boards.run_board(row, at(7, 18, 1)) == "ok"


async def test_a_live_board_doesnt_wait(db):
    """It is edited again soon."""
    boards, row, _ = await _due_board(db, Schedule("live", interval_minutes=10), at(7, 12))
    assert await boards.run_board(row, at(7, 12)) == "ok"


async def test_a_clan_games_board_posts_the_final_result(db):
    await _seed(db, game_season(at(24, month=12)).id)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    season_end = Schedule("season_end")  # as boards made before this rule are stored
    bid = await repo.create_board(db, 1, "clan_games", None, 100, season_end, 9, at(24, month=12))
    row = await repo.get_board(db, 1, bid)
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-12', '#P1', '#C1', 3900, 'x')"
    )
    now = at(28, 5, 16, month=12)
    assert await boards.run_board(row, now) is None  # three hours to go
    running = (await boards.build_embed(row, now, now)).description
    assert running.startswith("⏱️ Dec 22 – Dec 28, 2026\n")
    await db.execute("UPDATE clan_games_points SET points = 4200")
    assert await boards.run_board(row, at(28, 8, 15, month=12)) == "ok"
    [embed] = [sent["embed"] for sent in ch.sent]
    assert embed.title == "🎯 Clan Games December 2026" and "4,200" in embed.description
    assert embed.description.startswith(
        "**Final standings · Dec 22 – Dec 28, 2026**\n🎯 Next Clan Games start Jan 22, 2027\n"
    )
    assert embed.footer.text == "When the Clan Games end"
    row = await repo.get_board(db, 1, bid)
    assert await boards.run_board(row, at(28, 8, 6, month=12)) is None


async def test_clan_games_that_are_over_have_no_points_yet_to_come(db):
    for now, text in (
        (at(27, month=12), "No Clan Games points yet."),
        (at(29, month=12), "ClashHero has no points recorded for December 2026."),
    ):
        body = await cog.render_body(db, "clan_games", ["#C1"], {"#C1": "Alpha"}, now)
        assert body.splitlines()[-1] == text


async def test_creating_a_clan_games_board_says_when_it_posts(db, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(24, 12, month=12)

    monkeypatch.setattr(cog, "datetime", Clock)
    monkeypatch.setattr(cog, "check_can_post", lambda *a: None)
    await _seed(db, game_season(at(24, month=12)).id)
    channel = NS(id=100)
    monkeypatch.setattr(cog.discord.abc, "Messageable", NS)
    for board, when, nxt in (
        ("clan_games", "When the Clan Games end", at(28, 8, 15, month=12)),
        ("donations", "At season end", at(28, 5, 15, month=12)),
    ):
        inter = NS(client=NS(db=db), guild_id=1, user=NS(id=9), channel=channel, response=AsyncMock())
        inter.followup = AsyncMock()
        choice = NS(name=repo.BOARD_TYPES[board], value=board)
        await cog.Autoboards.create.callback(
            cog.Autoboards(inter.client), inter, choice, NS(name="At season end", value="season_end")
        )
        text = inter.followup.send.call_args.kwargs["embed"].description
        assert f"**{choice.name}** · {when} → <#100>.\nNext post {ts(nxt)}." in text


async def test_run_live_board_edits_and_reposts(db):
    await _seed(db, game_season(at(7)).id)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    s = Schedule("live", interval_minutes=10)
    bid = await repo.create_board(db, 1, "trophies", ["#C1"], 100, s, 9, at(7, 12))
    assert await boards.run_board(await repo.get_board(db, 1, bid), at(7, 12)) == "ok"
    row = await repo.get_board(db, 1, bid)
    assert row["message_id"] == 1001 and len(ch.sent) == 1
    assert ch.sent[0]["embed"].footer.text == "Live, every 10 min"
    assert ch.sent[0]["embed"].author.name == "Alpha"  # one clan: shown with its badge
    assert await boards.run_board(row, at(7, 12, 5)) is None
    assert await boards.run_board(row, at(7, 12, 10)) == "ok"
    assert ch.edits and ch.edits[0][0] == 1001 and len(ch.sent) == 1
    ch.deleted.add(1001)  # someone deleted the live message: repost it
    row = await repo.get_board(db, 1, bid)
    assert await boards.run_board(row, at(7, 12, 20)) == "ok"
    assert len(ch.sent) == 2 and (await repo.get_board(db, 1, bid))["message_id"] == 1002


async def test_missing_and_hidden_channels(db):
    await _seed(db, game_season(at(7)).id)
    boards = cog.Autoboards(_Bot(db, {}, forbidden={300}))
    live = Schedule("live", interval_minutes=10)
    gone = await repo.create_board(db, 1, "trophies", None, 200, live, 9, at(7))
    hidden = await repo.create_board(db, 1, "trophies", None, 300, live, 9, at(7))
    assert await boards.run_board(await repo.get_board(db, 1, gone), at(7)) == "gone"
    assert await repo.get_board(db, 1, gone) is None
    assert await boards.run_board(await repo.get_board(db, 1, hidden), at(7)) == "failed"
    assert await repo.get_board(db, 1, hidden) is not None


async def test_removed_clans_are_skipped(db):
    await _seed(db, game_season(at(7)).id)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    live = Schedule("live", interval_minutes=10)
    bid = await repo.create_board(db, 1, "trophies", ["#C2", "#GONE"], 100, live, 9, at(7))
    assert await boards._clan_tags(await repo.get_board(db, 1, bid)) == ["#C2"]
    await db.remove_guild_clan(1, "#C2")
    assert await boards.run_board(await repo.get_board(db, 1, bid), at(7)) == "failed"
    assert ch.sent == []


async def test_war_stats_board_skips_friendly_wars_but_counts_cwl_and_regular(db):
    now = datetime.now(UTC)
    season = game_season(now)
    await _seed(db, season.id)
    start = (season.start + timedelta(hours=1)).isoformat()
    for kind, prep in (("random", start), ("cwl", start + "1"), ("friendly", start + "2")):
        war_id = await db.execute(
            "INSERT INTO wars (clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
            "preparation_start, result) VALUES ('#C1', 'Rivals', ?, 'warEnded', 1, 1, ?, 'win')",
            (kind, prep),
        )
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, '#P1', 'Ann', 16, 1, 0)",
            (war_id,),
        )
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
            "destruction, is_fresh, is_opponent, seen_at) VALUES (?, 1, '#P1', '#X1', 3, 100.0, 1, 0, 'x')",
            (war_id,),
        )
    body = await cog.render_body(db, "war_stats", ["#C1"], {"#C1": "Alpha"}, now)
    assert "tripled (2/2)" in body  # the friendly war's third hit isn't counted


async def test_the_war_boards_say_which_wars_they_count(db):
    now = datetime.now(UTC)
    await _seed(db, game_season(now).id)
    names = {"#C1": "Alpha"}
    results = await cog.render_body(db, "war_results", ["#C1"], names, now)
    assert results.splitlines()[1] == "Regular wars"
    war_stats = await cog.render_body(db, "war_stats", ["#C1"], names, now)
    assert war_stats.splitlines()[1] == "Regular wars and CWL"
    trophies = await cog.render_body(db, "trophies", ["#C1"], names, now)
    assert "Regular wars" not in trophies


# ------------------------------------------------------------------ boards about a day that's over


async def _posted_after_the_season(db, board: str, schedule: str, clans=None) -> str:
    """What a board posts a quarter of an hour after the reset of November 30. Ann ended the season with 5,611
    trophies and has 4,960 now, Cid 5,420 and 5,000; Bob's league has no stored days."""
    await _seed(db, "2026-11-02")
    await db.execute("UPDATE players SET trophies = 4960 WHERE player_tag = '#P1'")
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) VALUES "
        "('#P3','Cid',17,5000,'Legend I','#C2','x')"
    )
    await db.executemany(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, '2026-11-29', '2026-11-02', ?, ?)",
        [("#P1", 5571, 5611), ("#P3", 5400, 5420)],
    )
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at) VALUES ('#P1', '2026-11-29', '2026-11-02', 'attack', 40, 5611, 'x')"
    )
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    sched = Schedule(*{"daily": ("daily", 5, 15), "weekly": ("weekly", 5, 15, 0)}.get(schedule, (schedule,)))
    bid = await repo.create_board(db, 1, board, clans, 100, sched, 9, at(29, 12))
    assert await boards.run_board(await repo.get_board(db, 1, bid), at(30, 5, 15)) == "ok"
    return ch.sent[0]["embed"].description


def _rows(body: str) -> list[list[str]]:
    """The cells of a board's table rows."""
    return [line.split() for line in body.splitlines() if line.strip()[:1].isdigit()]


ON_THAT_MONDAY = pytest.mark.parametrize("schedule", ["season_end", "weekly"])


@ON_THAT_MONDAY
async def test_the_season_end_board_has_the_final_standings(db, schedule):
    body = await _posted_after_the_season(db, "legends", schedule)
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")
    assert _rows(body) == [["1", "5611", "Ann"], ["2", "5420", "Cid"]]
    assert "ATK" not in body  # what was won and lost is the last day's only


@ON_THAT_MONDAY
async def test_the_season_end_trophies_board_has_the_final_trophies(db, schedule):
    body = await _posted_after_the_season(db, "trophies", schedule)
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")
    # Beta's total: Cid's final trophies and Bob's current ones
    assert _rows(body)[:2] == [["2", "9,520", "4,760", "Beta"], ["1", "5,611", "5,611", "Alpha"]]
    top = [["1", "5,611", "16", "Ann"], ["2", "5,420", "17", "Cid"], ["3", "4,100", "15", "Bob"]]
    assert _rows(body)[2:] == top


SEASONAL = ["donations", "war_stats", "war_results", "capital", "activity"]


@pytest.mark.parametrize("board", SEASONAL)
async def test_a_season_has_the_same_dates_for_every_reader(db, board):
    """It starts at midnight in New York: as a Discord timestamp that's the day before in Chicago."""
    await _seed(db, "2026-11-02")
    body = await cog.render_body(db, board, ["#C1"], {"#C1": "Alpha"}, at(7))
    assert body.splitlines()[0] == "Season Nov 2 – Nov 30, 2026"


@pytest.mark.parametrize("schedule", ["season_end", "weekly", "legend_reset"])
@pytest.mark.parametrize("board", SEASONAL)
async def test_every_board_about_a_season_thats_over_says_that_its_standings_are_final(db, board, schedule):
    body = await _posted_after_the_season(db, board, schedule)
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n") and "Season" not in body


@pytest.mark.parametrize("board", SEASONAL)
async def test_a_final_board_without_numbers_names_its_season(db, board):
    """Not "since the season started", as if it were still on."""
    body = await cog.render_body(db, board, ["#C1"], {"#C1": "Alpha"}, at(30, 4, 59, 59), final=True)
    assert body.endswith(" recorded in the season Nov 2 – Nov 30, 2026.")


@pytest.mark.parametrize("board", SEASONAL)
async def test_the_first_board_after_a_season_isnt_final(db, board):
    """Posted at the reset too, but it's about the season that has just begun."""
    body = await _posted_after_the_season(db, board, "daily")
    assert body.startswith("Season Nov 30 – Dec 28, 2026\n")


# ------------------------------------------------------------------ the season's last war

ALPHA_BETA = {"#C1": "Alpha", "#C2": "Beta"}


async def add_war(db, start: datetime, result: str | None = "win", *, state="warEnded", kind="random", **row):
    """A war of Alpha's with one attack by Ann, who has another. It takes 47 hours."""
    row = {
        "clan_tag": "#C1",
        "opponent_name": "Rivals",
        "end_time": (start + timedelta(hours=47)).isoformat(),
        "clan_stars": 3,
        **row,
    }
    war_id = await db.execute(
        f"INSERT INTO wars (preparation_start, result, state, war_type, team_size, attacks_per_member, "
        f"{', '.join(row)}) VALUES (?, ?, ?, ?, 1, 2, {', '.join('?' * len(row))})",
        (start.isoformat(), result, state, kind, *row.values()),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, '#P1', 'Ann', 16, 1, 0)",
        (war_id,),
    )
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, is_opponent, seen_at) VALUES (?, 1, '#P1', '#X1', 3, 100, 1, 0, 'x')",
        (war_id,),
    )
    return war_id


async def final_body(db, board: str) -> str:
    """What is posted at the reset of November 30."""
    return await cog.render_body(db, board, list(ALPHA_BETA), ALPHA_BETA, at(30, 4, 59, 59), final=True)


@pytest.mark.parametrize("board", ["war_stats", "war_results"])
async def test_a_final_war_board_says_that_wars_are_still_on(db, board):
    """They started this season, so no other season's board has them."""
    await _seed(db, "2026-11-02")
    await add_war(db, at(10))
    assert (await final_body(db, board)).startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")
    await add_war(db, at(29, 9), None, state="inWar")
    body = await final_body(db, board)
    assert body.startswith("Season Nov 2 – Nov 30, 2026\n")  # not final yet
    line = "-# 1 war that started this season is still on and not fully counted yet."
    assert body.splitlines()[2] == line
    await add_war(db, at(29, 20), None, state="preparation", clan_tag="#C2")
    line = "-# 2 wars that started this season are still on and not fully counted yet."
    assert (await final_body(db, board)).splitlines()[2] == line
    during = await cog.render_body(db, board, list(ALPHA_BETA), ALPHA_BETA, at(29, 23))
    assert "still on" not in during  # there's always one, and the season goes on


@pytest.mark.parametrize(("kind", "boards"), [("cwl", ["war_stats"]), ("friendly", [])])
async def test_a_final_war_board_waits_only_for_wars_it_counts(db, kind, boards):
    await _seed(db, "2026-11-02")
    await add_war(db, at(29, 9), None, state="inWar", kind=kind)
    waiting = [b for b in ("war_stats", "war_results") if "still on" in await final_body(db, b)]
    assert waiting == boards


@pytest.fixture
def tick(monkeypatch):
    """A round of the boards' loop at some time."""

    async def tick(boards, now: datetime) -> None:
        monkeypatch.setattr(cog, "_now", lambda: now)
        await cog.Autoboards.board_loop.coro(boards)

    return tick


async def _season_ends_during_a_war(db, tick, board="war_results", schedule=("season_end",)):
    """The board that is posted on November 30 while a war of Alpha is on, and its channel."""
    await _seed(db, "2026-11-02")
    await add_war(db, at(29, 9), None, state="inWar")
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    await repo.create_board(db, 1, board, ["#C1"], 100, Schedule(*schedule), 9, at(29, 12))
    await tick(boards, at(30, 5, 15))
    assert ["still on" in sent["embed"].description for sent in ch.sent] == [True]
    return boards, ch


async def _war_ends(db) -> None:
    await db.execute("UPDATE wars SET state = 'warEnded', result = 'win', clan_stars = 45")


@pytest.mark.parametrize(
    ("board", "result"),
    [("war_results", "1  0  0  100%  Alpha"), ("war_stats", "**100%** tripled (1/1) · ▼ **1** missed")],
)
async def test_the_final_post_is_edited_once_when_the_last_war_is_over(db, tick, board, result):
    boards, ch = await _season_ends_during_a_war(db, tick, board)
    await tick(boards, at(1, 8, month=12))
    assert ch.edits == []  # until then nothing changes
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    [(message, edit)] = ch.edits
    body = edit["embed"].description
    assert message == 1001 and body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")
    assert result in body and "still on" not in body
    await tick(boards, at(1, 8, 6, month=12))
    assert (len(ch.edits), len(ch.sent)) == (1, 1)


async def test_the_final_post_of_a_weekly_board_is_edited_too(db, tick):
    boards, ch = await _season_ends_during_a_war(db, tick, schedule=("weekly", 5, 15, 0))
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    [(_, edit)] = ch.edits
    assert edit["embed"].description.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")


async def test_a_final_post_that_was_deleted_is_left_alone(db, tick):
    boards, ch = await _season_ends_during_a_war(db, tick)
    ch.deleted.add(1001)
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    [row] = await repo.all_boards(db)
    assert len(ch.sent) == 1 and row["message_id"] is None  # nor tried again


@pytest.mark.parametrize("hidden", [False, True], ids=["deleted", "hidden"])
async def test_a_final_post_in_a_channel_thats_gone_is_left_alone(db, tick, caplog, hidden):
    boards, ch = await _season_ends_during_a_war(db, tick)
    boards.bot.channels.clear()
    boards.bot.forbidden = {100} if hidden else set()
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    [row] = await repo.all_boards(db)  # the board stays until its next post, like any other
    assert row["message_id"] is None and not caplog.records


async def test_the_next_post_ends_the_wait_for_the_last_war(db, tick):
    """A war whose end the bot never learned doesn't have it edit the wrong post."""
    boards, ch = await _season_ends_during_a_war(db, tick)
    await tick(boards, at(28, 5, 15, month=12))
    await _war_ends(db)
    await tick(boards, at(28, 5, 16, month=12))
    assert (len(ch.sent), ch.edits) == (2, [])


async def test_the_recent_wars_are_the_last_ten_that_ended(db):
    """In whichever season they started: the one won on the first day of a season is on that day's board."""
    await _seed(db, "2026-11-02")
    for day in range(1, 12):
        await add_war(db, at(day), opponent_name=f"W{day}")
    await add_war(db, at(29, 7), opponent_name="Last")
    short = {"kind": "friendly", "end_time": at(29, 9).isoformat()}  # started later, over long before
    await add_war(db, at(29, 8), opponent_name="Short", **short)
    now = at(1, 18, month=12)
    body = await cog.render_body(db, "war_results", ["#C1"], ALPHA_BETA, now)
    assert "No regular war results recorded this season" in body
    recent = [line.rsplit(" ", 1)[1] for line in body.split("**Recent wars**\n")[1].splitlines()]
    assert recent == ["Last", "Short", *(f"W{day}" for day in range(11, 3, -1))]


async def test_final_standings_list_no_war_of_the_next_season(db):
    await _seed(db, "2026-11-02")
    await add_war(db, at(20), opponent_name="Old")
    await add_war(db, at(30, 6), opponent_name="New")
    assert "New" not in await final_body(db, "war_results") and "Old" in await final_body(db, "war_results")


async def test_a_single_clans_final_trophies_need_one_heading(db):
    body = await _posted_after_the_season(db, "trophies", "season_end", ["#C1"])
    assert body.count("**") == 2 and "Final standings" in body
    assert _rows(body) == [["1", "5,611", "16", "Ann"]]


async def test_the_daily_reset_board_shows_the_day_that_ended(db):
    """It keeps its heading on the season's last day too."""
    body = await _posted_after_the_season(db, "legends", "legend_reset")
    assert body.startswith("**Legend day Nov 29**\n")
    assert _rows(body) == [["1", "5611", "+40", "0", "Ann"], ["2", "5420", "0", "0", "Cid"]]


async def test_the_daily_reset_trophies_board_says_which_day_it_is_about(db):
    body = await _posted_after_the_season(db, "trophies", "legend_reset", ["#C1"])
    assert "**Legend day Nov 29**" in body and _rows(body) == [["1", "5,611", "16", "Ann"]]


async def test_final_standings_leave_out_who_wasnt_seen_on_the_last_day(db):
    """Their trophies now are of the new season."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) VALUES "
        "('#P4','Dee',17,5000,'Legend I','#C1','x')"
    )
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#P4', '2026-11-28', '2026-11-02', 5690, 5700)"
    )
    assert "Dee" not in await _posted_after_the_season(db, "legends", "season_end")


async def _add_eve(db, clan: str):
    """Eve ended the season's last week with 892 trophies in a league below: they count from 0 there."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) VALUES "
        "('#P5','Eve',17,0,'Electro League 33',?,'x')",
        (clan,),
    )
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#P5', '2026-11-29', '2026-11-02', 850, 892)"
    )


async def test_final_standings_leave_out_the_leagues_below_and_say_so(db):
    await _add_eve(db, "#C1")
    body = await _posted_after_the_season(db, "legends", "season_end")
    assert [r[-1] for r in _rows(body)] == ["Ann", "Cid"]
    assert body.splitlines()[1] == "Legend League I only"


async def test_final_standings_without_a_finish_in_legend_league_one(db):
    await db.add_guild_clan(1, "#C3")
    await _add_eve(db, "#C3")
    assert await _posted_after_the_season(db, "legends", "season_end", ["#C3"]) == (
        "**Final standings · Nov 2 – Nov 30, 2026**\nNo finishes in Legend League I recorded."
    )


async def test_a_season_end_board_posted_late_has_the_games_final_ranking(db):
    """As /legends clan has for the season, once the game's ranking is stored."""
    finishes = [{"tag": "#P3", "rank": 811, "trophies": 5630}, {"tag": "#P1", "rank": 902, "trophies": 5608}]
    await ranks.store_season_finishes(db, "v2-2026-11-23T05:00:00Z", finishes)
    body = await _posted_after_the_season(db, "legends", "season_end")
    assert _rows(body) == [["1", "5630", "Cid"], ["2", "5608", "Ann"]]


# ------------------------------------------------------------------ boards posted by hand


async def _by_hand(boards, monkeypatch, now: datetime) -> str:
    """What /autoboard post-now posts of the first board."""
    monkeypatch.setattr(cog, "_now", lambda: now)
    [board, *_] = await repo.all_boards(boards.db)
    inter = NS(guild_id=1, client=boards.bot, response=AsyncMock(), followup=AsyncMock())
    await cog.Autoboards.post_now.callback(boards, inter, board["id"])
    return boards.bot.channels[100].sent[-1]["embed"].description


async def _board(db, board: str, schedule: Schedule, created: datetime) -> cog.Autoboards:
    """The boards of a server whose first one this is."""
    await repo.create_board(db, 1, board, None, 100, schedule, 9, created)
    return cog.Autoboards(_Bot(db, {100: _Channel()}))


@pytest.mark.parametrize("board", [*SEASONAL, "legends", "trophies"])
async def test_a_season_end_board_posted_by_hand_shows_the_last_season(db, monkeypatch, board):
    """As its scheduled posts do: the running season has no final standings yet."""
    await _seed(db, "2026-11-02")
    now = at(10, 12, month=12)
    boards = await _board(db, board, Schedule("season_end"), now)
    body = await _by_hand(boards, monkeypatch, now)
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")


@pytest.mark.parametrize("schedule", [("daily", 18, 0), ("weekly", 18, 0, 0), ("legend_reset",)])
async def test_other_boards_posted_by_hand_show_the_running_season(db, monkeypatch, schedule):
    await _seed(db, "2026-11-30")
    now = at(10, 12, month=12)
    boards = await _board(db, "donations", Schedule(*schedule), now)
    assert (await _by_hand(boards, monkeypatch, now)).startswith("Season Nov 30 – Dec 28, 2026\n")


@pytest.mark.parametrize("board", ["legends", "trophies"])
async def test_a_reset_board_posted_by_hand_shows_today(db, monkeypatch, board):
    now = datetime.now(UTC)
    await _seed(db, game_season(now).id)
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#P1', ?, 'x', 5200, 5250)",
        (legend_day_bounds(now)[0].date().isoformat(),),
    )
    boards = await _board(db, board, Schedule("legend_reset"), now)
    body = await _by_hand(boards, monkeypatch, now)
    assert "5300" in body.replace(",", "")  # as the player's other pages say


async def test_a_final_board_posted_by_hand_is_completed_too(db, tick, monkeypatch):
    """The board was only created when the season was over, so there is no scheduled post."""
    await _seed(db, "2026-11-02")
    await add_war(db, at(29, 9), None, state="inWar")
    boards = await _board(db, "war_results", Schedule("season_end"), at(30, 12))
    assert "still on" in await _by_hand(boards, monkeypatch, at(30, 12, 5))
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    [(message, edit)] = boards.bot.channels[100].edits
    assert message == 1001 and "still on" not in edit["embed"].description


async def test_a_post_by_hand_leaves_the_scheduled_one_its_edit(db, tick, monkeypatch):
    """One comes before the scheduled post, one after it."""
    await _seed(db, "2026-11-02")
    await add_war(db, at(29, 9), None, state="inWar")
    boards = await _board(db, "war_results", Schedule("season_end"), at(29, 12))
    ch = boards.bot.channels[100]
    assert "still on" in await _by_hand(boards, monkeypatch, at(30, 5, 5))
    await tick(boards, at(30, 5, 6))
    assert ch.edits == []  # not the season before, which has no war left
    await tick(boards, at(30, 5, 15))
    await _by_hand(boards, monkeypatch, at(30, 9))
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    assert len(ch.sent) == 3 and [message for message, _ in ch.edits] == [1002]
