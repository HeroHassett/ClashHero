from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_roster_flows import FakeInteraction

from clashhero.cogs import autoboards as cog
from clashhero.cogs.autoroles import Autoroles
from clashhero.cogs.setup import Setup
from clashhero.repos import autoboards as repo
from clashhero.repos import ranks
from clashhero.repos.autoboards import Schedule
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError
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
    s = Schedule("season_end", board="clan_games")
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
    """When a board is posted if the bot looks every five minutes, but on the days ``away``. And the times
    it named beforehand as those of its next post."""
    now, last = created, repo.initial_last_run(s, created)
    posts, named = [], set()
    while now < until:
        if now.date().isoformat() not in away:
            if (slot := repo.due_slot(s, now, last)) is not None:
                posts.append(now)
                last = slot
            named.add(repo.next_post_time(s, now, last))
        now += timedelta(minutes=5)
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
        (("legend_reset",), 24, ["Dec 27 05:25", "Dec 28 05:25", "Dec 29 05:25", "Jan 23 05:25"]),
    ],
)
def test_a_clan_games_board_rests_from_the_final_result_to_the_next_games(schedule, until, posts):
    s = Schedule(*schedule, board="clan_games")
    until = datetime(2027, 1, until, tzinfo=UTC)
    assert _play(s, at(26, 12, month=12), until) == (posts, posts)


def test_a_clan_games_board_created_between_two_games_starts_with_the_next():
    s = Schedule("daily", 18, 0, board="clan_games")
    now, until = datetime(2027, 1, 5, 12, tzinfo=UTC), datetime(2027, 1, 23, tzinfo=UTC)
    assert _play(s, now, until) == (["Jan 22 18:00"], ["Jan 22 18:00"])


def test_the_final_result_of_the_clan_games_comes_after_an_outage_too():
    s = Schedule("daily", 18, 0, board="clan_games")
    away = ("2026-12-28", "2026-12-29")
    posts, _ = _play(s, at(27, 12, month=12), datetime(2027, 1, 22, tzinfo=UTC), away)
    assert posts == ["Dec 27 18:00", "Dec 30 18:00"]


def test_other_boards_and_live_ones_dont_rest_between_two_clan_games():
    now, last = at(30, 18, month=12), at(29, 18, month=12)
    assert repo.due_slot(Schedule("daily", 18, 0), now, last) == now
    live = Schedule("live", interval_minutes=30, board="clan_games")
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
    for board in ("clan_games", "trophies"):  # they're about no season
        assert repo.reference_time(replace(weekly, board=board), slot, slot) == slot


@pytest.mark.parametrize(
    ("board", "hour", "minute", "posts"),
    [
        ("donations", 5, 0, ["Dec 21 05:00", "Dec 28 05:15", "Jan 04 05:00"]),
        ("donations", 4, 45, ["Dec 21 04:45", "Dec 28 04:45", "Jan 04 04:45"]),  # the season is still on
        ("trophies", 5, 0, ["Dec 21 05:00", "Dec 28 05:00", "Jan 04 05:00"]),  # they're the ones now
        ("clan_games", 5, 0, ["Dec 28 05:00", "Jan 04 05:00"]),  # they go by months
    ],
)
def test_a_weekly_board_waits_for_the_last_numbers_of_a_season_that_just_ended(board, hour, minute, posts):
    """As long as the season-end board does."""
    s = Schedule("weekly", hour, minute, 0, board=board)
    assert _play(s, at(20, 12, month=12), datetime(2027, 1, 5, tzinfo=UTC)) == (posts, posts)


def test_a_weekly_board_created_while_it_waits_still_posts():
    s, now = Schedule("weekly", 5, 10, 0), at(28, 5, 12, month=12)
    last = repo.initial_last_run(s, now)
    assert repo.next_post_time(s, now, last) == at(28, 5, 15, month=12)
    assert repo.due_slot(s, now, last) is None
    assert repo.due_slot(s, at(28, 5, 15, month=12), last) == at(28, 5, 10, month=12)


def test_a_weekly_board_thats_late_isnt_about_a_season_that_began_meanwhile():
    monday = Schedule("weekly", 4, 0, 0)
    ref = repo.reference_time(monday, at(28, 4, month=12), at(28, 5, 30, month=12))
    assert game_season(ref).id == "2026-11-30"


def test_legend_reset_created_just_after_reset_still_posts():
    s = Schedule("legend_reset")
    last = repo.initial_last_run(s, at(7, 5, 2))  # within the settle window
    assert last == at(6, 5)
    assert repo.due_slot(s, at(7, 5, 24), last) is None  # the game still takes off auto defenses
    assert repo.due_slot(s, at(7, 5, 25), last) == at(7, 5)
    ref = repo.reference_time(s, at(7, 5), at(7, 5, 25))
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
    row = await repo.get_board(db, 1, b1)
    assert repo.board_clans(row) == ["#A", "#B"]
    assert repo.Schedule.from_row(row) == replace(s, board="donations")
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


@pytest.mark.parametrize(
    ("now", "since", "games"),
    [
        (at(23, 12, month=12), "Nov 30", "No Clan Games points yet."),
        # The games end three hours into the first day of a season.
        (at(28, 12, month=12), "Dec 28", "ClashHero has no points recorded for December 2026."),
    ],
    ids=["during the Clan Games", "after them"],
)
async def test_boards_with_nothing_to_count_yet_say_what_and_since_when(db, now, since, games):
    """The first days of a season: one sentence, never bare column heads (or tables of zeros)."""
    await _seed(db, game_season(now).id)
    await db.execute("UPDATE season_stats SET donations = 0, received = 0, capital_gold = 0, activity = 0")
    names = {"#C1": "Alpha", "#C2": "Beta"}
    for board, text in (
        ("donations", f"No donations recorded since the season started on {since}."),
        ("capital", f"No capital gold contributions recorded since the season started on {since}."),
        ("activity", f"No activity recorded since the season started on {since}."),
        ("war_results", f"No regular war results recorded this season (wars started since {since})."),
        ("clan_games", games),
    ):
        for tags in (["#C1", "#C2"], ["#C1"]):
            body = await cog.render_body(db, board, tags, names, now)
            assert body.splitlines()[-1] == text and "```" not in body, board


async def test_a_trophies_board_without_members_says_so(db, that_monday):
    await _seed(db, "2026-11-30")
    await db.execute("DELETE FROM players")
    body = await cog.render_body(db, "trophies", list(ALPHA_BETA), ALPHA_BETA, at(30, 5, 15))
    assert body == "No members recorded yet."


@pytest.mark.parametrize(("tags", "clans"), [(["#C2"], "this clan"), (["#C1", "#C2"], "these clans")])
async def test_a_legend_board_of_clans_without_such_players(db, tags, clans):
    """In the words of /legends clan and /legends leaderboard."""
    now = datetime.now(UTC)
    await _seed(db, game_season(now).id)
    await db.execute("UPDATE players SET league = 'Titan League 27'")
    body = await cog.render_body(db, "legends", tags, ALPHA_BETA, now)
    _, text = body.split("\n", 1)
    assert text == f"Nobody in {clans} is in Dragon League 28 or higher at the moment."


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
    ("board", "footer"),
    [
        *((kind, "") for kind in ("donations", "trophies", "war_results", "clan_games", "capital")),
        ("activity", "Activity: how often ClashHero saw a member donate, attack or upgrade · "),
    ],
)
async def test_the_footer_leaves_the_clans_to_the_table(db, board, footer):
    await seed_three(db, datetime.now(UTC))
    embed = await _embed(db, board)
    assert embed.footer.text == f"{footer}Daily at 18:00 UTC"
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

    async def fetch_message(self, mid):
        if mid in self.deleted:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Message")
        message = _Message(self, mid)
        shown = [kw["embed"] for edited, kw in self.edits if edited == mid] or [
            self.sent[mid - 1001]["embed"]
        ]
        message.embeds = [shown[-1].copy()]
        return message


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
    assert embed.title == "🎯 Clan Games · December 2026" and "4,200" in embed.description
    assert embed.description.startswith(
        "**Final standings · Dec 22 – Dec 28, 2026**\n🎯 Next Clan Games start Jan 22, 2027\n"
    )
    assert embed.footer.text == "When the Clan Games end"
    row = await repo.get_board(db, 1, bid)
    assert await boards.run_board(row, at(28, 8, 6, month=12)) is None


async def test_a_final_result_that_couldnt_be_posted_comes_at_the_next_time(leader, tick):
    """The bot had no right to write in the channel. A month later the board would be about the next games."""
    daily = Schedule("daily", 18, 0)
    await repo.create_board(leader.db, 1, "clan_games", None, 100, daily, 9, at(27, 19, month=12))
    bot = leader.boards.bot
    room, bot.channels, bot.forbidden = bot.channels, {}, {100}
    await tick(leader.boards, at(28, 18, month=12))
    bot.channels, bot.forbidden = room, set()
    now = at(28, 18, 30, month=12)
    await tick(leader.boards, now)
    assert room[100].sent == []  # not again and again
    assert f" · next {ts(at(29, 18, month=12), 'f')}\n" in await leader("list_", now=now)
    await tick(leader.boards, at(29, 18, month=12))
    [post] = room[100].sent
    assert post["embed"].description.startswith("**Final standings · Dec 22 – Dec 28, 2026**\n")
    now = at(30, 18, month=12)
    await tick(leader.boards, now)
    assert len(room[100].sent) == 1  # now it rests
    assert f" · next {ts(datetime(2027, 1, 22, 18, tzinfo=UTC), 'f')}\n" in await leader("list_", now=now)


async def test_clan_games_that_are_over_have_no_points_yet_to_come(db):
    for now, text in (
        (at(27, month=12), "No Clan Games points yet."),
        (at(29, month=12), "ClashHero has no points recorded for December 2026."),
    ):
        body = await cog.render_body(db, "clan_games", ["#C1"], {"#C1": "Alpha"}, now)
        assert body.splitlines()[-1] == text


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
    assert await boards.run_board(await repo.get_board(db, 1, bid), at(7)) is None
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


@pytest.mark.parametrize(
    ("clan", "left", "left_one"),
    [("#C1", False, False), ("#C2", False, True), ("#ELSEWHERE", True, True), (None, True, True)],
)
async def test_the_hit_rate_board_marks_who_has_left_the_clans(db, clan, left, left_one):
    """As /stats attacks and the season boards do. Who is in another clan of the board hasn't left them. A
    board about one clan marks whoever has left that one."""
    await seed_three(db, datetime.now(UTC))
    await db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = '#P1'", (clan,))
    for clans, gone, which in ((None, left, "clans"), (["#C1"], left_one, "clan")):
        text = (await _embed(db, "war_stats", clans)).description
        [row] = [line for line in text.splitlines() if "Ann" in line]
        assert row.split()[-1] == ("Ann*" if gone else "Ann")
        assert text.endswith(f"```\n-# \\* = has left the {which} since" if gone else "```")


async def test_the_hit_rate_board_has_the_tag_for_a_name_that_shows_nothing(db):
    await seed_three(db, datetime.now(UTC))
    await db.execute("UPDATE players SET name = '\u3164'")
    assert (await _embed(db, "war_stats")).description.endswith(" 1 #P1\n```")


async def test_a_board_of_the_only_clan_says_who_has_left_it(db):
    await seed_three(db, datetime.now(UTC))
    await db.execute("DELETE FROM guild_clans WHERE clan_tag != '#C1'")
    await db.execute("UPDATE players SET clan_tag = NULL")
    assert (await _embed(db, "war_stats")).description.endswith("\n-# \\* = has left the clan since")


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


NOT_FINAL = (
    "⏱️ **Not final yet.** The game hasn't published its final ranking. These are the bot's own numbers.\n"
)


async def _season_ended(db) -> None:
    """The reset of November 30 is over. Ann ended the season with 5,611 trophies and has 4,960 now, Cid
    5,420 and 5,000; Bob's league has no stored days."""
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


async def _move(db, tag: str, old: str, new: str, when: datetime) -> None:
    """Somebody leaves a clan for another one."""
    await db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = ?", (new, tag))
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, ?, ?, ?)",
        [(old, tag, "leave", when.isoformat()), (new, tag, "join", when.isoformat())],
    )


async def _publish(db, **finishes: int) -> None:
    """The game's final ranking of that season, from the first place on: the trophies of ``P1``, ``P3``."""
    items = [{"tag": f"#{p}", "rank": 811 + i, "trophies": n} for i, (p, n) in enumerate(finishes.items())]
    await ranks.store_season_finishes(db, "v2-2026-11-23T05:00:00Z", items)


async def _posted_after_the_season(db, board: str, schedule: str, clans=None) -> str:
    """What a board posts after that reset (see :func:`_season_ended`), at the minute it's due."""
    await _season_ended(db)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    sched = Schedule(*{"daily": ("daily", 5, 15), "weekly": ("weekly", 5, 15, 0)}.get(schedule, (schedule,)))
    bid = await repo.create_board(db, 1, board, clans, 100, sched, 9, at(29, 12))
    due = at(30, 5, 25 if schedule == "legend_reset" else 15)
    assert await boards.run_board(await repo.get_board(db, 1, bid), due) == "ok"
    return ch.sent[0]["embed"].description


def _rows(body: str) -> list[list[str]]:
    """The cells of a board's table rows."""
    return [line.split() for line in body.splitlines() if line.strip()[:1].isdigit()]


@pytest.fixture
def that_monday(monkeypatch):
    """The time that ``_posted_after_the_season`` is about, for what's shown of now."""
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: at(30, 5, 15))


@pytest.mark.parametrize("schedule", ["season_end", "weekly"])
async def test_the_season_end_board_has_how_the_season_ended(db, schedule):
    """Not as its final standings: the game publishes its ranking about an hour later."""
    body = await _posted_after_the_season(db, "legends", schedule)
    assert body.startswith(
        f"**Season standings · Nov 2 – Nov 30, 2026**\n{NOT_FINAL}Legend League I only\n```\n"
    )
    assert _rows(body) == [["1", "5611", "Ann"], ["2", "5420", "Cid"]]
    assert "ATK" not in body  # what was won and lost is the last day's only


async def test_the_season_end_trophies_board_has_how_the_season_ended(db):
    """Bob isn't in it: the days of his league aren't stored, and the trophies he has now are of the new
    season."""
    body = await _posted_after_the_season(db, "trophies", "season_end")
    assert body.startswith(
        f"**Season standings · Nov 2 – Nov 30, 2026**\n{NOT_FINAL}Dragon League 28 or higher only\n```\n"
    )
    assert _rows(body)[:2] == [["1", "5,611", "5,611", "Alpha"], ["1", "5,420", "5,420", "Beta"]]
    assert _rows(body)[2:] == [["1", "5,611", "16", "Ann"], ["2", "5,420", "17", "Cid"]]


async def test_with_the_games_final_ranking_the_season_end_board_is_final(db):
    """As /legends clan is."""
    await _publish(db, P3=5630, P1=5608)
    body = await _posted_after_the_season(db, "legends", "season_end")
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\nLegend League I only\n```\n")
    assert _rows(body) == [["1", "5630", "Cid"], ["2", "5608", "Ann"]]


async def test_the_trophies_board_has_the_numbers_of_that_ranking_too(db):
    """It would contradict the legend board. Eve's league isn't in the ranking."""
    await _add_eve(db, "#C2")
    await _publish(db, P3=5630, P1=5608)
    body = await _posted_after_the_season(db, "trophies", "season_end")
    assert body.startswith(
        "**Final standings · Nov 2 – Nov 30, 2026**\nDragon League 28 or higher only\n```\n"
    )
    assert _rows(body)[:2] == [["2", "6,522", "3,261", "Beta"], ["1", "5,608", "5,608", "Alpha"]]
    assert _rows(body)[2:] == [
        ["1", "5,630", "17", "Cid"],
        ["2", "5,608", "16", "Ann"],
        ["3", "892", "17", "Eve"],
    ]


async def test_a_weekly_trophies_board_has_the_trophies_of_now_on_that_monday_too(db, that_monday):
    body = await _posted_after_the_season(db, "trophies", "weekly", ["#C2"])
    assert body.startswith("**Top players**\n")
    assert _rows(body) == [["1", "5,000", "17", "Cid"], ["2", "4,100", "15", "Bob"]]
    assert "\n**Legend League I**\n```\n#  CUPS   TH  NAME\n1  5,000" in body
    assert "\n**Unranked**\n```\n2  4,100" in body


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
async def test_a_final_board_without_numbers_names_its_season_once(db, board):
    """In its heading. And not "since the season started", as if it were still on."""
    body = await cog.render_body(db, board, ["#C1"], {"#C1": "Alpha"}, at(30, 4, 59, 59), final=True)
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")
    assert body.endswith(" recorded in that season.") and body.count("Nov 30") == 1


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


@pytest.mark.parametrize("board", ["war_stats", "war_results"])
async def test_a_board_at_the_daily_reset_doesnt_promise_the_last_wars_numbers(db, board):
    """Its next post comes a day later, before most of those wars are over, and ends the wait for them."""
    await add_war(db, at(29, 9), None, state="inWar")
    body = await _posted_after_the_season(db, board, "legend_reset")
    assert body.splitlines()[2] == "-# 1 war that started this season was still on and isn't fully counted."
    await add_war(db, at(29, 20), None, state="preparation", clan_tag="#C2")
    body = await cog.render_body(db, board, ["#C1", "#C2"], {}, at(29, 12), final=True, edited=False)
    line = "-# 2 wars that started this season were still on and aren't fully counted."
    assert body.splitlines()[2] == line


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


async def _season_ends_before_the_ranking(db, tick, board="legends", schedule=("season_end",)):
    """The board that is posted on November 30 while the game's final ranking isn't out, and its channel."""
    await _season_ended(db)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    await repo.create_board(db, 1, board, None, 100, Schedule(*schedule), 9, at(29, 12))
    await tick(boards, at(30, 5, 15))
    assert [NOT_FINAL in sent["embed"].description for sent in ch.sent] == [True]
    return boards, ch


@pytest.mark.parametrize(
    ("board", "schedule", "first"),
    [
        ("legends", ("season_end",), ["1", "5630", "Cid"]),
        ("legends", ("weekly", 5, 15, 0), ["1", "5630", "Cid"]),
        ("trophies", ("season_end",), ["1", "5,630", "17", "Cid"]),
    ],
)
async def test_the_final_post_is_edited_once_when_the_games_ranking_is_stored(
    db, tick, board, schedule, first
):
    boards, ch = await _season_ends_before_the_ranking(db, tick, board, schedule)
    await tick(boards, at(30, 6, 1))
    assert ch.edits == []  # until then nothing changes
    await _publish(db, P3=5630, P1=5608)
    await tick(boards, at(30, 6, 31))
    [(message, edit)] = ch.edits
    body = edit["embed"].description
    assert message == 1001 and body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")
    assert first in _rows(body) and NOT_FINAL not in body
    await tick(boards, at(30, 6, 32))
    assert (len(ch.edits), len(ch.sent)) == (1, 1)


@pytest.mark.parametrize(("board", "ann"), [("legends", "Ann*"), ("trophies", "Ann")])
async def test_the_edit_keeps_who_has_left_since_the_post(db, tick, board, ann):
    """Players visit other clans right after the reset, the best ones too."""
    boards, ch = await _season_ends_before_the_ranking(db, tick, board)
    await _move(db, "#P1", "#C1", "#ELSE", at(30, 5, 40))
    await _publish(db, P1=5608, P3=5419)
    await tick(boards, at(30, 6, 31))
    [(_, edit)] = ch.edits
    assert [row[-1] for row in _rows(edit["embed"].description)][-2:] == [ann, "Cid"]


async def test_without_a_ranking_from_the_game_the_final_post_stays_as_it_is(db, tick):
    boards, ch = await _season_ends_before_the_ranking(db, tick)
    await tick(boards, at(20, 12, month=12))
    await tick(boards, at(28, 5, 15, month=12))  # the next season's post, and the end of the wait
    await _publish(db, P3=5630, P1=5608)
    await tick(boards, at(28, 5, 16, month=12))
    assert (len(ch.sent), ch.edits) == (2, [])


async def test_a_weekly_legend_board_keeps_the_final_standings_it_was_posted_with(db, tick):
    """Most of its players were in Legend League I. It must not turn into the usual table when others join."""
    boards, ch = await _season_ends_before_the_ranking(db, tick, schedule=("weekly", 5, 15, 0))
    await db.executemany(
        "INSERT INTO players (player_tag, name, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'Flo', 12, 'Electro League 31', '#C1', 'x')",
        [(f"#F{n}",) for n in range(9)],
    )
    await _publish(db, P3=5630, P1=5608)
    await tick(boards, at(30, 6, 31))
    [(_, edit)] = ch.edits
    assert _rows(edit["embed"].description) == [["1", "5630", "Cid"], ["2", "5608", "Ann"]]


async def test_the_usual_legend_board_of_that_monday_isnt_edited(db, tick, that_monday):
    """It has nothing of the season that ended."""
    await db.add_guild_clan(1, "#C3")
    await _add_eve(db, "#C3")
    await _season_ended(db)
    ch = _Channel()
    boards = cog.Autoboards(_Bot(db, {100: ch}))
    await repo.create_board(db, 1, "legends", ["#C3"], 100, Schedule("weekly", 5, 15, 0), 9, at(29, 12))
    await tick(boards, at(30, 5, 15))
    await _publish(db, P3=5630, P1=5608)
    await tick(boards, at(30, 6, 31))
    assert (len(ch.sent), ch.edits) == (1, [])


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


async def test_the_final_trophies_are_those_of_the_clans_when_the_season_ended(db):
    """Ann went from Alpha to Beta after the reset. Her trophies were Alpha's."""
    await _season_ended(db)
    await _move(db, "#P1", "#C1", "#C2", at(30, 5, 10))
    body = await final_body(db, "trophies")
    assert _rows(body)[:2] == [["1", "5,611", "5,611", "Alpha"], ["1", "5,420", "5,420", "Beta"]]
    assert _rows(body)[2:] == [["1", "5,611", "16", "Ann"], ["2", "5,420", "17", "Cid"]]
    body = await cog.render_body(db, "trophies", ["#C2"], ALPHA_BETA, at(30, 4, 59, 59), final=True)
    assert _rows(body) == [["1", "5,420", "17", "Cid"]]


async def test_final_trophies_are_those_of_the_clans_that_were_followed_then(db):
    """The server added Gamma later, so who was in it isn't known: it had 0 members. And Ann, who had gone
    there after the reset, was on the board twice."""
    await _season_ended(db)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C3', 'Gamma', 'x')")
    await db.add_guild_clan(1, "#C3")
    await tracked_since(db, at(2, 12, month=12), "#C3")
    await db.execute("UPDATE players SET clan_tag = '#C3' WHERE player_tag = '#P1'")
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES "
        "('#C1', '#P1', 'leave', '2026-11-30T10:00:00+00:00')"
    )
    names = {**ALPHA_BETA, "#C3": "Gamma"}
    body = await cog.render_body(db, "trophies", list(names), names, at(30, 4, 59, 59), final=True)
    assert _rows(body) == [
        ["1", "5,611", "5,611", "Alpha"],
        ["1", "5,420", "5,420", "Beta"],
        ["1", "5,611", "16", "Ann"],
        ["2", "5,420", "17", "Cid"],
    ]


async def test_who_moves_at_the_reset_is_on_the_final_trophies_once(db):
    """The clans are read one after the other: Ann was seen in Beta before she was seen leaving Alpha."""
    await _season_ended(db)
    await db.execute("UPDATE players SET clan_tag = '#C2' WHERE player_tag = '#P1'")
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES "
        "('#C2', '#P1', 'join', '2026-11-30T04:59:55+00:00'), "
        "('#C1', '#P1', 'leave', '2026-11-30T05:00:05+00:00')"
    )
    body = await final_body(db, "trophies")
    assert _rows(body)[2:] == [["1", "5,611", "16", "Ann"], ["2", "5,420", "17", "Cid"]]
    assert sum(int(members) for members, *_ in _rows(body)[:2]) == 2


@pytest.mark.parametrize("board", ["legends", "trophies"])
async def test_equal_final_trophies_are_in_the_games_order(db, board):
    await _publish(db, P3=5608, P1=5608)
    body = await _posted_after_the_season(db, board, "season_end")
    assert [row[-1] for row in _rows(body)][-2:] == ["Cid", "Ann"]


async def test_a_single_clans_final_trophies_need_one_heading(db):
    await _publish(db, P1=5608)
    body = await _posted_after_the_season(db, "trophies", "season_end", ["#C1"])
    assert body.count("**") == 2 and "Final standings" in body
    assert _rows(body) == [["1", "5,608", "16", "Ann"]]


async def test_the_daily_reset_board_shows_the_day_that_ended(db):
    """It keeps its heading on the season's last day too."""
    body = await _posted_after_the_season(db, "legends", "legend_reset")
    assert body.startswith("**Legend day Nov 29**\n")
    assert _rows(body) == [["1", "5611", "+40", "0", "Ann"], ["2", "5420", "0", "0", "Cid"]]


async def test_the_daily_reset_trophies_board_says_which_day_it_is_about(db):
    body = await _posted_after_the_season(db, "trophies", "legend_reset", ["#C1"])
    assert "**Legend day Nov 29**" in body and _rows(body) == [["1", "5,611", "16", "Ann"]]


async def test_on_mondays_that_board_leaves_out_who_has_no_trophies_of_sunday(db):
    """Those they have now are of the new week."""
    body = await _posted_after_the_season(db, "trophies", "legend_reset", ["#C2"])
    assert body.startswith("**Legend day Nov 29**\nDragon League 28 or higher only\n")
    assert _rows(body) == [["1", "5,420", "17", "Cid"]]
    await db.execute("DELETE FROM legend_days")
    body = await cog.render_body(db, "trophies", ["#C2"], ALPHA_BETA, at(29, 12))
    assert body == "**Legend day Nov 29**\nNo trophies recorded for this day."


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


async def _add_dee(db):
    """Dee ended the season with 5,700 trophies and went to another clan ten minutes later."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) VALUES "
        "('#P4','Dee',17,5000,'Legend I','x')"
    )
    await db.executemany(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#P4', ?, ?, ?, ?)",
        [("2026-11-29", "2026-11-02", 5690, 5700), ("2026-11-30", "2026-11-30", 5000, 5000)],
    )
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES "
        "('#C1', '#P4', 'leave', '2026-11-30T05:10:00+00:00')"
    )


async def test_final_standings_have_a_star_for_who_has_left_since(db):
    """As on the page of /legends clan."""
    await _add_dee(db)
    body = await _posted_after_the_season(db, "legends", "season_end")
    assert _rows(body) == [["1", "5700", "Dee*"], ["2", "5611", "Ann"], ["3", "5420", "Cid"]]
    assert body.endswith("```\n-# \\* = not in the clans now")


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
    assert "\nLegend League I only\n" in body


async def test_final_standings_without_a_finish_in_legend_league_one(db):
    await db.add_guild_clan(1, "#C3")
    await _add_eve(db, "#C3")
    assert await _posted_after_the_season(db, "legends", "season_end", ["#C3"]) == (
        "**Season standings · Nov 2 – Nov 30, 2026**\nNo finishes in Legend League I recorded."
    )


async def test_a_weekly_legend_board_below_legend_league_one_is_the_usual_one_on_that_monday(db, that_monday):
    """There are no final standings of those leagues."""
    await db.add_guild_clan(1, "#C3")
    await _add_eve(db, "#C3")
    body = await _posted_after_the_season(db, "legends", "weekly", ["#C3"])
    assert body.startswith("**Legend day Nov 30**\n**Electro League 33**\n")
    assert _rows(body) == [["1", "0", "0", "0", "Eve"]]


@pytest.mark.parametrize(("below", "final"), [(1, True), (2, False)])
async def test_that_legend_board_is_the_usual_one_too_unless_most_were_in_legend_league_one(
    db, that_monday, below, final
):
    """Of the members, the final standings have Ann and Cid only."""
    await db.executemany(
        "INSERT INTO players (player_tag, name, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'Flo', 12, 'Electro League 31', '#C1', 'x')",
        [(f"#F{n}",) for n in range(below)],
    )
    await _add_dee(db)  # she's in the final standings too, but that says nothing about the clans
    body = await _posted_after_the_season(db, "legends", "weekly")
    assert ("Season standings" in body) == final and len(_rows(body)) == (3 if final else 4)


# ------------------------------------------------------------------ boards posted by hand


async def _by_hand(boards, monkeypatch, now: datetime) -> str:
    """What /autoboard post-now posts of the first board."""
    monkeypatch.setattr(cog, "_now", lambda: now)
    [board, *_] = await repo.all_boards(boards.db)
    await cog.Autoboards.post_now.callback(boards, FakeInteraction(boards.bot), str(board["id"]))
    return boards.bot.channels[100].sent[-1]["embed"].description


async def _board(db, board: str, schedule: Schedule, created: datetime) -> cog.Autoboards:
    """The boards of a server whose first one this is."""
    await repo.create_board(db, 1, board, None, 100, schedule, 9, created)
    return cog.Autoboards(_Bot(db, {100: _Channel()}))


@pytest.mark.parametrize("board", [*SEASONAL, "legends", "trophies"])
async def test_a_season_end_board_posted_by_hand_shows_the_last_season(db, monkeypatch, board):
    """As its scheduled posts do: the running season has no final standings yet."""
    await _seed(db, "2026-11-02")
    await _publish(db, P1=5608)
    now = at(10, 12, month=12)
    boards = await _board(db, board, Schedule("season_end"), now)
    body = await _by_hand(boards, monkeypatch, now)
    assert body.startswith("**Final standings · Nov 2 – Nov 30, 2026**\n")


async def test_final_trophies_posted_by_hand_are_never_todays(db, monkeypatch):
    """ClashHero wasn't there when that season ended."""
    await _seed(db, "2026-11-30")
    now = at(10, 12, month=12)
    boards = await _board(db, "trophies", Schedule("season_end"), now)
    assert await _by_hand(boards, monkeypatch, now) == (
        "**Season standings · Nov 2 – Nov 30, 2026**\nNo trophies recorded in that season."
    )


@pytest.mark.parametrize("followed", [at(1, month=9), at(3, month=12)])
async def test_final_trophies_need_the_seasons_last_day(db, monkeypatch, followed):
    """It isn't stored if the clans were added later, or if ClashHero was off that day. The game's ranking has
    only the players in Legend League I: the board was about a few, as if the clans had no others."""
    await _seed(db, "2026-11-30")
    await tracked_since(db, followed, "#C1", "#C2")
    await _publish(db, P1=5608)
    now = at(10, 12, month=12)
    boards = await _board(db, "trophies", Schedule("season_end"), now)
    assert await _by_hand(boards, monkeypatch, now) == (
        "**Final standings · Nov 2 – Nov 30, 2026**\nNo trophies recorded in that season."
    )


@pytest.mark.parametrize(
    ("followed", "whose"), [(at(1, month=9), ""), (at(3, month=12), "Today's members · ")]
)
async def test_final_standings_say_when_they_have_todays_members(db, monkeypatch, followed, whose):
    """Who was in the clans at its end isn't known if they were added later. /legends clan says it too."""
    await _seed(db, "2026-11-30")
    await tracked_since(db, followed, "#C1", "#C2")
    await _publish(db, P1=5608)
    now = at(10, 12, month=12)
    boards = await _board(db, "legends", Schedule("season_end"), now)
    body = await _by_hand(boards, monkeypatch, now)
    assert body.startswith(f"**Final standings · Nov 2 – Nov 30, 2026**\n{whose}Legend League I only\n")
    assert _rows(body) == [["1", "5608", "Ann"]]


@pytest.mark.parametrize("schedule", [("daily", 18, 0), ("weekly", 18, 0, 0), ("legend_reset",)])
async def test_other_boards_posted_by_hand_show_the_running_season(db, monkeypatch, schedule):
    await _seed(db, "2026-11-30")
    now = at(10, 12, month=12)
    boards = await _board(db, "donations", Schedule(*schedule), now)
    assert (await _by_hand(boards, monkeypatch, now)).startswith("Season Nov 30 – Dec 28, 2026\n")


@pytest.mark.parametrize(
    ("board", "now", "cups"),
    [
        ("legends", at(10, 12, month=12), "5300"),
        ("trophies", at(10, 12, month=12), "5300"),
        # On a Monday the count can be from before its reset, so it's what the day's battles lead to.
        ("legends", at(14, 12, month=12), "5250"),
    ],
)
async def test_a_reset_board_posted_by_hand_shows_today(db, monkeypatch, board, now, cups):
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: now)
    await _seed(db, game_season(now).id)
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#P1', ?, 'x', 5200, 5250)",
        (legend_day_bounds(now)[0].date().isoformat(),),
    )
    boards = await _board(db, board, Schedule("legend_reset"), now)
    body = await _by_hand(boards, monkeypatch, now)
    assert cups in body.replace(",", "")  # as the player's other pages say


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


@pytest.mark.parametrize(
    ("schedule", "before", "posted"),
    [(("season_end",), at(30, 5, 5), at(30, 5, 15)), (("weekly", 18, 0, 0), at(30, 12), at(30, 18))],
)
async def test_a_post_by_hand_leaves_the_scheduled_one_its_edit(
    db, tick, monkeypatch, schedule, before, posted
):
    """One comes before the scheduled post, one after it. They don't promise the last war's numbers."""
    await _seed(db, "2026-11-02")
    await add_war(db, at(29, 9), None, state="inWar")
    boards = await _board(db, "war_results", Schedule(*schedule), at(29, 12))
    ch = boards.bot.channels[100]
    was = "-# 1 war that started this season was still on and isn't fully counted."
    assert was in await _by_hand(boards, monkeypatch, before)
    await tick(boards, before + timedelta(minutes=1))
    assert ch.edits == []  # not the season before, which has no war left
    await tick(boards, posted)
    assert "still on and not fully counted yet." in ch.sent[-1]["embed"].description
    assert was in await _by_hand(boards, monkeypatch, at(30, 19))
    await _war_ends(db)
    await tick(boards, at(1, 8, 5, month=12))
    assert len(ch.sent) == 3 and [message for message, _ in ch.edits] == [1002]


async def test_a_weekly_legend_board_posted_by_hand_on_that_monday_is_completed_too(db, tick, monkeypatch):
    """Its scheduled post was on Sunday, before the season ended."""
    await _season_ended(db)
    boards = await _board(db, "legends", Schedule("weekly", 18, 0, 6), at(30, 5, 20))
    assert NOT_FINAL in await _by_hand(boards, monkeypatch, at(30, 5, 30))
    await _publish(db, P3=5630, P1=5608)
    await tick(boards, at(30, 6, 31))
    [(message, edit)] = boards.bot.channels[100].edits
    assert message == 1001 and _rows(edit["embed"].description)[0] == ["1", "5630", "Cid"]


async def test_a_weekly_legend_board_of_other_leagues_posted_by_hand_is_the_usual_one(
    db, monkeypatch, that_monday
):
    await _season_ended(db)
    await db.execute("DELETE FROM legend_days WHERE season_id = '2026-11-02'")
    boards = await _board(db, "legends", Schedule("weekly", 18, 0, 6), at(30, 5, 20))
    assert (await _by_hand(boards, monkeypatch, at(30, 5, 30))).startswith("**Legend day Nov 30**\n")


# ------------------------------------------------------------------ the commands


NOON = at(10, 12, month=12)


class _Room(_Channel, discord.abc.Messageable):
    """A channel that commands are run in."""

    def __init__(self, cid: int, name: str) -> None:
        super().__init__()
        self.id, self.name, self.mention = cid, name, f"<#{cid}>"

    def permissions_for(self, who):
        return discord.Permissions.all()


@pytest.fixture
async def leader(db, monkeypatch):
    """Runs a command of /autoboard in #leaderboards, at noon on Thursday, December 10, in a server with
    the clans Alpha and Beta (``a`` and ``b`` for short). Gives the text of the answer."""
    await _seed(db, "2026-11-30")
    await db.execute("UPDATE guild_clans SET alias = CASE clan_tag WHEN '#C1' THEN 'a' ELSE 'b' END")
    boards = cog.Autoboards(_Bot(db, {100: _Room(100, "leaderboards"), 200: _Room(200, "wars")}))
    choices = {
        "board": repo.BOARD_TYPES,
        "schedule": repo.SCHEDULES,
        "weekday": dict(enumerate(repo.WEEKDAYS)),
    }

    async def run(command: str, *, now: datetime = NOON, **options) -> str:
        monkeypatch.setattr(cog, "_now", lambda: now)
        for name in choices.keys() & options.keys():
            value = options[name]
            options[name] = discord.app_commands.Choice(name=choices[name][value], value=value)
        it = FakeInteraction(boards.bot, channel=boards.bot.channels[100])
        await getattr(cog.Autoboards, command).callback(boards, it, **options)
        [message] = [kw for kind, _, kw in it.response.calls if kind == "send"] + [
            kw for _, kw in it.followup.sent
        ]
        assert message["ephemeral"]
        [embed] = message.get("embeds") or [message["embed"]]
        return "\n".join(filter(None, (embed.title, embed.description))).rstrip()

    run.boards, run.channel, run.db = boards, boards.bot.channels[100], db
    return run


async def test_a_new_board_is_shown_with_its_clans_and_its_next_post(leader):
    soon = at(10, 18, month=12)
    assert await leader("create", board="war_results", schedule="daily", at="18:00", clans="a") == (
        "✅ Board created:\n"
        "`#1` ⚔️ **War results**\n"
        "⏱️ Daily at 18:00 UTC\n"
        "<#100> · **Alpha**\n\n"
        f"Next post {ts(soon, 'f')} ({ts(soon)}).\n"
        "-# See it now: `/autoboard post-now`"
    )


@pytest.mark.parametrize(
    ("options", "soon", "style"),
    [
        ({"schedule": "weekly", "weekday": 0, "at": "02:00"}, at(14, 2, month=12), "F"),  # with the weekday
        ({"schedule": "season_end"}, at(28, 5, 15, month=12), "f"),
        ({"schedule": "season_end", "board": "clan_games"}, at(28, 8, 15, month=12), "f"),
    ],
)
async def test_a_new_board_says_when_its_first_post_comes(leader, options, soon, style):
    """In the time zone of whoever reads it: the time is typed in UTC."""
    answer = await leader("create", **{"board": "donations", **options})
    assert f"\n\nNext post {ts(soon, style)} ({ts(soon)}).\n" in answer


@pytest.mark.parametrize(
    ("board", "hint"),
    [
        ("donations", "See it now, with the last season's numbers: "),  # the running one isn't over
        ("clan_games", "See it now: "),
    ],
)
async def test_the_answer_says_what_a_season_end_board_shows_right_now(leader, board, hint):
    answer = await leader("create", board=board, schedule="season_end")
    assert answer.endswith(f"\n-# {hint}`/autoboard post-now`")


async def test_a_new_live_board_is_there_already(leader):
    assert await leader("create", board="trophies", schedule="live") == (
        "✅ Board created:\n"
        "`#1` 🏆 **Trophies**\n"
        "⏱️ Live, every 30 min\n"
        "<#100> · all clans\n\n"
        f"Posted now; next update {ts(at(10, 12, 30, month=12))}."
    )
    assert len(leader.channel.sent) == 1


async def test_the_answers_commands_can_be_tapped(leader):
    leader.boards.bot.command_ids = {"autoboard": 77}
    for _ in range(2):
        answer = await leader("create", board="donations", schedule="daily", at="18:00")
    assert "See it now: </autoboard post-now:77>" in answer and "</autoboard delete:77> removes one" in answer


@pytest.mark.parametrize(
    ("schedule", "left_out"),
    [
        ({"schedule": "daily", "at": "18:00", "weekday": 2, "interval": 10}, ["weekday", "interval"]),
        ({"schedule": "weekly", "at": "18:00", "weekday": 2, "interval": 10}, ["interval"]),
        ({"schedule": "live", "at": "18:00", "weekday": 2, "interval": 10}, ["time", "weekday"]),
        ({"schedule": "season_end", "at": "18:00"}, ["time"]),
        ({"schedule": "legend_reset"}, []),
    ],
)
async def test_an_option_that_doesnt_count_is_left_out_with_a_word(leader, schedule, left_out):
    counts = {"time": "daily and weekly", "weekday": "weekly", "interval": "live"}
    answer = await leader("create", board="donations", **schedule)
    lines = [line for line in answer.splitlines() if "left out" in line]
    assert lines == [f"-# `{x}` only counts for {counts[x]} boards, so it was left out." for x in left_out]


@pytest.mark.parametrize(
    ("change", "same"),
    [
        ({}, True),
        ({"clans": "b a"}, True),
        ({"clans": "a"}, False),
        ({"at": "19:00"}, False),
        ({"schedule": "season_end", "at": None}, False),  # a sensible pair
        ({"board": "capital"}, False),
        ({"channel": 200}, False),
    ],
)
async def test_the_same_board_a_second_time_is_mentioned(leader, change, same):
    options = {"board": "donations", "schedule": "daily", "at": "18:00", "clans": None}
    assert "is the same" not in await leader("create", **options)
    if "channel" in change:
        change = {"channel": leader.boards.bot.channels[change["channel"]]}
    answer = await leader("create", **options | change)
    line = "⚠️ Board `#1` is the same. `/autoboard delete` removes one."
    assert (line in answer.splitlines()) == same and "`#2`" in answer


@pytest.mark.parametrize("given", [{}, {"at": "18:00"}, {"weekday": 2}])
async def test_a_weekly_board_asks_for_time_and_weekday_at_once(leader, given):
    with pytest.raises(ResolveError) as e:
        await leader("create", board="donations", schedule="weekly", **given)
    assert str(e.value) == "Weekly boards need a `time` (HH:MM, UTC) and a `weekday`."


async def _set_up(leader, *boards) -> None:
    """Boards of the kinds, on schedules, for clans, made at noon on December 10."""
    for kind, schedule, clans in boards:
        await repo.create_board(leader.db, 1, kind, clans, 100, Schedule(*schedule), 7, at(10, 12, month=12))


async def test_the_list_shows_each_board_as_the_answers_do(leader):
    await _set_up(
        leader, ("donations", ("daily", 18, 0), None), ("war_results", ("weekly", 2, 0, 0), ["#C1", "#C2"])
    )
    assert await leader("list_") == (
        "Boards (2)\n"
        "`#1` 🟣 **Donations**\n"
        f"⏱️ Daily at 18:00 UTC · next {ts(at(10, 18, month=12), 'f')}\n"
        "<#100> · all clans\n\n"
        "`#2` ⚔️ **War results**\n"
        f"⏱️ Mondays at 02:00 UTC · next {ts(at(14, 2, month=12), 'f')}\n"
        "<#100> · **Alpha**, **Beta**"
    )


async def test_the_list_says_how_soon_a_live_board_changes(leader):
    await leader("create", board="trophies", schedule="live")
    now = at(10, 12, 10, month=12)
    assert f"⏱️ Live, every 30 min · next {ts(at(10, 12, 30, month=12))}\n" in await leader("list_", now=now)


async def test_a_list_without_boards_says_how_to_make_one(leader):
    assert await leader("list_") == "Boards\nNo boards yet. Try `/autoboard create`."


async def test_the_list_marks_clans_that_were_removed(leader):
    await _set_up(leader, ("donations", ("daily", 18, 0), ["#C1", "#C2"]))
    await leader.db.remove_guild_clan(1, "#C2")
    assert await leader("list_") == (
        "Boards (1)\n"
        "`#1` 🟣 **Donations**\n"
        f"⏱️ Daily at 18:00 UTC · next {ts(at(10, 18, month=12), 'f')}\n"
        "<#100> · **Alpha**, **Beta** (removed)"
    )


async def test_a_board_whose_clans_were_all_removed_has_stopped(leader):
    await _set_up(leader, ("donations", ("daily", 18, 0), ["#C2"]), ("trophies", ("daily", 18, 0), None))
    await leader.db.remove_guild_clan(1, "#C2")
    first, second = (await leader("list_")).removeprefix("Boards (2)\n").split("\n\n")
    stopped = "\n⚠️ Stopped: no clan of this board is linked to the server any more"
    assert first == f"`#1` 🟣 **Donations**\n⏱️ Daily at 18:00 UTC\n<#100> · **Beta** (removed){stopped}"
    assert " · next " in second and "Stopped" not in second
    await leader.db.remove_guild_clan(1, "#C1")  # the last one: a board for all clans stops too
    assert (await leader("list_")).endswith(f"⏱️ Daily at 18:00 UTC\n<#100> · all clans{stopped}")


async def test_only_boards_that_run_count_toward_the_limit(leader):
    daily = ("daily", 18, 0)
    await _set_up(leader, *[("donations", daily, ["#C2"])] * 25)
    with pytest.raises(ResolveError, match="already has 25 boards"):
        await leader("create", board="donations", schedule="season_end")
    await leader.db.remove_guild_clan(1, "#C2")
    assert "Board created" in await leader("create", board="donations", schedule="season_end")


@pytest.mark.parametrize("typed", ["1", "#1", " 1 "])
async def test_a_deleted_board_is_shown_once_more(leader, typed):
    await _set_up(leader, ("donations", ("daily", 18, 0), ["#C1"]))
    assert await leader("delete", board_id=typed) == (
        "✅ Board deleted, its posts stay:\n`#1` 🟣 **Donations**\n⏱️ Daily at 18:00 UTC\n<#100> · **Alpha**"
    )
    assert await repo.guild_boards(leader.db, 1) == []


async def test_a_live_board_is_deleted_with_its_message(leader, monkeypatch):
    for _ in range(3):
        await leader("create", board="trophies", schedule="live")
    answer = await leader("delete", board_id="1")
    assert answer.startswith("✅ Board deleted, with its live message:\n`#1` 🏆 **Trophies**\n")
    assert leader.channel.deleted == {1001}
    leader.channel.deleted.add(1002)  # somebody was faster
    assert "with its live message" in await leader("delete", board_id="2")

    async def refused(self):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")

    monkeypatch.setattr(_Message, "delete", refused)
    assert (await leader("delete", board_id="3")).startswith("✅ Board deleted, but not its live message:\n")


async def test_a_board_posted_by_hand_is_shown_with_its_next_post(leader):
    await _set_up(leader, ("donations", ("daily", 18, 0), None))
    assert await leader("post_now", board_id="1") == (
        "✅ Board posted:\n"
        "`#1` 🟣 **Donations**\n"
        f"⏱️ Daily at 18:00 UTC · next {ts(at(10, 18, month=12), 'f')}\n"
        "<#100> · all clans"
    )
    await leader("create", board="trophies", schedule="live")
    assert (await leader("post_now", board_id="2")).startswith("✅ Board updated:\n`#2` 🏆 **Trophies**\n")
    assert len(leader.channel.sent) == 2 and len(leader.channel.edits) == 1
    leader.channel.deleted.add(1002)  # by hand: it's sent anew
    assert (await leader("post_now", board_id="2")).startswith("✅ Board posted:\n")
    assert len(leader.channel.sent) == 3


@pytest.mark.parametrize("command", ["delete", "post_now"])
@pytest.mark.parametrize(
    ("typed", "error"),
    [
        ("donations", "Pick a board from the list in the `board_id` option, or give its number from "),
        ("9", "No board `#9` in this server. See `/autoboard list`."),
        ("9" * 30, "No board `#999"),  # more than the database can look for
    ],
)
async def test_a_board_that_isnt_there(leader, command, typed, error):
    await _set_up(leader, ("donations", ("daily", 18, 0), None))
    with pytest.raises(ResolveError) as e:
        await leader(command, board_id=typed)
    assert str(e.value).startswith(error)


async def _suggested(leader, typed: str = "") -> dict[str, str]:
    choices = await cog.board_autocomplete(FakeInteraction(leader.boards.bot), typed)
    return {choice.value: choice.name for choice in choices}


async def test_suggested_boards_say_where_and_when(leader):
    await _set_up(
        leader,
        ("donations", ("daily", 18, 0), None),
        ("war_results", ("weekly", 2, 0, 0), ["#C1"]),
        ("war_results", ("weekly", 2, 0, 0), ["#C2"]),
    )
    assert await _suggested(leader) == {
        "1": "#1 Donations · #leaderboards · Daily at 18:00 UTC",
        "2": "#2 War results · #leaderboards · Mondays at 02:00 UTC · Alpha",
        "3": "#3 War results · #leaderboards · Mondays at 02:00 UTC · Beta",
    }
    await leader.db.remove_guild_clan(1, "#C2")
    assert (await _suggested(leader))["3"] == "#3 War results · #leaderboards · stopped · Beta"


async def test_a_clans_odd_name_breaks_no_line_of_a_board(leader):
    for tag, name in (("#C1", "\u3164"), ("#C2", "\u202e*Beta*")):  # shows nothing; turns the line around
        await leader.db.execute("UPDATE clans SET name = ? WHERE clan_tag = ?", (name, tag))
    await leader.db.execute("UPDATE guild_clans SET alias = NULL")
    await _set_up(leader, ("donations", ("daily", 18, 0), ["#C1", "#C2"]))
    assert "\n<#100> · `#C1`, **\\*Beta\\***" in await leader("list_")
    assert await _suggested(leader) == {
        "1": "#1 Donations · #leaderboards · Daily at 18:00 UTC · #C1, *Beta*"
    }


async def test_every_typed_word_finds_a_board_and_its_number_comes_first(leader):
    daily = ("daily", 12, 0)
    await _set_up(leader, ("donations", daily, None), ("war_results", daily, None), ("activity", daily, None))
    assert list(await _suggested(leader, "war leaderboards")) == ["2"]
    assert list(await _suggested(leader, "2")) == ["2", "1", "3"]  # 12:00 has one too
    assert list(await _suggested(leader, "#3")) == ["3"]
    assert await _suggested(leader, "capital") == {}


async def _times(typed: str = "", **chosen) -> list[str]:
    """What's suggested for the time of a new board, with the options picked so far."""
    return [c.name for c in await cog.time_autocomplete(FakeInteraction(None, namespace=NS(**chosen)), typed)]


async def test_suggested_times_say_how_long_it_is_until_then(monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: at(10, 10, 25, month=12))
    times = await _times(board="donations", schedule="daily")
    assert len(times) == 24
    assert (
        times[:2] == ["11:00 UTC · in 35m", "12:00 UTC · in 1h 35m"] and times[-1] == "10:00 UTC · in 23h 35m"
    )
    assert (await _times("18", schedule="weekly", weekday=0)) == ["18:00 UTC · in 4d 7h"]
    games = await _times("18", board="clan_games", schedule="daily")
    assert games == ["18:00 UTC · in 12d 7h"]  # they start on December 22


@pytest.mark.parametrize(
    "chosen", [{}, {"schedule": "weekly"}, {"schedule": "live"}, {"schedule": "season_end"}]
)
async def test_a_time_that_may_be_on_any_day_is_suggested_alone(monkeypatch, chosen):
    monkeypatch.setattr(cog, "_now", lambda: at(10, 10, 25, month=12))
    assert (await _times(**chosen))[:2] == ["11:00 UTC", "12:00 UTC"]


async def test_a_typed_time_is_suggested_too(monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: at(10, 10, 25, month=12))
    assert await _times("18:30") == await _times("1830 utc") == ["18:30 UTC"]
    picked = "18:00 UTC · in 7h 35m"
    assert await _times(picked, schedule="daily") == [picked]  # looked at again
    assert await _times("2") == ["02:00 UTC", "20:00 UTC", "21:00 UTC", "22:00 UTC", "23:00 UTC"]
    assert await _times("tea time") == []


# ------------------------------------------------------------------ a clan is taken off the server


async def _take_off(leader, clan: str) -> None:
    """The leader runs /setup remove-clan."""
    bot = leader.boards.bot
    bot.get_cog = {"Autoroles": Autoroles(bot)}.get
    await Setup.setup_remove.callback(Setup(bot), FakeInteraction(bot), clan)


async def test_a_live_board_without_clans_says_that_it_has_stopped(leader):
    for clans in ("a", "a b", None):
        await leader("create", board="trophies", schedule="live", clans=clans)
    shown = leader.channel.sent[0]["embed"]
    await _take_off(leader, "a")
    [(message, edit)] = leader.channel.edits  # the others still have Beta
    assert message == 1001 and edit["embed"].footer.text == "Stopped"
    assert (edit["embed"].description, edit["embed"].timestamp) == (shown.description, shown.timestamp)
    await _take_off(leader, "b")
    assert [message for message, _ in leader.channel.edits] == [1001, 1002, 1003]


async def test_a_stopped_live_board_goes_on_as_soon_as_its_clan_is_added_again(leader, tick):
    """Its message says "Stopped" until the next edit, and that would come a day later."""
    await leader("create", board="trophies", schedule="live", clans="a", interval=1440)
    await _take_off(leader, "a")
    await tick(leader.boards, at(10, 12, 1, month=12))
    with pytest.raises(ResolveError, match="None of this board's clans are linked to the server any more"):
        await leader("post_now", board_id="1", now=at(10, 12, 2, month=12))
    assert len(leader.channel.edits) == 1
    await leader.db.add_guild_clan(1, "#C1")
    await tick(leader.boards, at(10, 12, 3, month=12))
    message, edit = leader.channel.edits[-1]
    assert (message, edit["embed"].footer.text) == (1001, "Live, every 1440 min")
    assert (len(leader.channel.edits), len(leader.channel.sent)) == (2, 1)


async def test_a_stopped_board_is_still_due_when_its_clan_is_added_again(leader, tick):
    """Two hours late at most, as after an outage."""
    await _set_up(leader, ("donations", ("daily", 18, 0), ["#C1"]))
    await _take_off(leader, "a")
    await tick(leader.boards, at(10, 18, month=12))
    assert leader.channel.sent == []
    await leader.db.add_guild_clan(1, "#C1")
    await tick(leader.boards, at(10, 18, 30, month=12))
    assert len(leader.channel.sent) == 1


@pytest.mark.parametrize("trouble", ["deleted", "hidden", "not a live board"])
async def test_a_message_that_cant_be_marked_doesnt_stop_the_removal(leader, trouble):
    if trouble == "not a live board":
        await _set_up(leader, ("trophies", ("daily", 18, 0), ["#C1"]))
        await leader("post_now", board_id="1")
    else:
        await leader("create", board="trophies", schedule="live", clans="a")
        await leader("create", board="donations", schedule="live", clans="a")
    leader.channel.deleted |= {1001} if trouble == "deleted" else set()
    if trouble == "hidden":
        leader.boards.bot.channels.clear()
        leader.boards.bot.forbidden = {100}
    await _take_off(leader, "a")
    assert [message for message, _ in leader.channel.edits] == ([1002] if trouble == "deleted" else [])
