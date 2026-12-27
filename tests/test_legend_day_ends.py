"""The second look at everyone in the nightly Legend I ranking: it's made shortly before the reset, so it
misses what the last battles and the auto defenses still change."""

from datetime import UTC, datetime, timedelta

import coc
import pytest
from test_collector import battle, clock, setup  # noqa: F401

from clashhero.repos import ranks
from clashhero.services import collector as C
from clashhero.services.pace import CycleStats
from clashhero.utils.seasons import BATTLE_OVERRUN

DAY, NEXT = "2026-12-08", "2026-12-09"  # a Tuesday that ends on Wednesday, 05:00 UTC


def gone(status=404, error=coc.NotFound):
    return error(type("R", (), {"status": status, "reason": "x"})(), {})


class Api:
    """Answers with each player's count (an exception: with that) and their battle log."""

    base_url = "https://api.example"

    def __init__(self, **players):
        self.players = {f"#{tag}": count for tag, count in players.items()}
        self.logs: dict[str, list] = {}
        self.league: dict[str, str] = {}
        self.asked: list[str] = []

    async def request(self, route, **_):
        path = route.url.split("%23")[-1]
        tag = "#" + path.removesuffix("/battlelog")
        self.asked.append(path)
        if path.endswith("/battlelog"):
            return {"items": self.logs.get(tag, [])}
        count = self.players.get(tag, gone())
        if isinstance(count, list):  # one answer after the other
            count = count.pop(0) if len(count) > 1 else count[0]
        if isinstance(count, Exception):
            raise count
        name = self.league.get(tag, "Legend League I")
        return {"tag": tag, "trophies": count, "leagueTier": {"name": name}}


@pytest.fixture
def night(setup, clock):  # noqa: F811
    """``run(before, after)``: rank ``day`` by the counts ``before`` its reset, then read those after it."""
    bot, fake, col = setup

    async def run(before, after, *, day=DAY, minutes=6, logs=None, league=None):
        if before is not None:
            for tag in before:  # they play: none of them is an idle account
                await bot.db.execute(
                    "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
                    "trophies_after, occurred_at, battle_type) "
                    "VALUES (?, ?, 's', 'attack', 40, 0, 'x', 'legend')",
                    (f"#{tag}", day),
                )
            ranked = ranks.rank_by_trophies((f"#{tag}", n) for tag, n in before.items())
            await ranks.store_full_ranking(bot.db, day, ranked)
        reset = datetime.fromisoformat(f"{day}T05:00:00+00:00") + timedelta(days=1)
        clock.now = reset + timedelta(minutes=minutes)
        fake.http = Api(**after)
        fake.http.logs = {f"#{tag}": log for tag, log in (logs or {}).items()}
        fake.http.league = {f"#{tag}": name for tag, name in (league or {}).items()}
        await col._read_day_ends()
        return fake.http

    run.bot, run.col, run.clock = bot, col, clock
    return run


async def ends(db, day=DAY):
    """(rank, trophies, the count before the reset) by player."""
    rows = await db.fetchall(
        "SELECT player_tag, rank, trophies, before_reset FROM legend_day_full_ranks WHERE legend_day = ?",
        (day,),
    )
    return {r["player_tag"][1:]: (r["rank"], r["trophies"], r["before_reset"]) for r in rows}


async def test_the_ranking_has_what_the_day_really_ended_with(night):
    """A's defenses were filled in, C won in the last minutes, and B, whom both pass, did nothing."""
    api = await night({"A": 5228, "B": 5220, "C": 5200}, {"A": 5210, "B": 5220, "C": 5240})
    assert await ends(night.bot.db) == {
        "C": (1, 5240, 5200),
        "B": (2, 5220, 5220),
        "A": (3, 5210, 5228),
    }
    assert sorted(api.asked) == ["A", "B", "C"]  # nobody can have finished a new battle: no logs


async def test_battles_of_the_new_day_dont_count(night):
    """A quarter of an hour in, A has won one of the new day after two auto defenses (-30) and B's only
    change is one. C's count hasn't moved, so nobody asks for their log."""
    won = battle(f"{NEXT.replace('-', '')}T051300.000Z")
    old = battle(f"{NEXT.replace('-', '')}T050200.000Z", opp="#LATE")  # ran over the reset: the day's own
    lost = battle(f"{NEXT.replace('-', '')}T051400.000Z", attack=False, stars=2, pct=81)  # -26
    api = await night(
        {"A": 5200, "B": 5190, "C": 5180}, {"A": 5210, "B": 5164, "C": 5180},
        minutes=15, logs={"A": [won, old], "B": [lost]},
    )  # fmt: skip
    assert await ends(night.bot.db) == {
        "B": (1, 5190, 5190),
        "C": (2, 5180, 5180),
        "A": (3, 5170, 5200),
    }
    assert sorted(api.asked) == ["A", "A/battlelog", "B", "B/battlelog", "C"]


async def test_mondays_reset_hides_the_end_of_whoever_is_below_5000(night):
    """It lifts them to 5000. D was above it and is at 5000 now: they ended the day there or lower. E won
    their last battle and got past it by themselves."""
    before = {"A": 5100, "D": 5010, "E": 4990, "F": 4980, "G": 4970}
    await night(before, {"A": 5090, "D": 5000, "E": 5030, "F": 5000, "G": 5000}, day="2026-12-13")
    assert await ends(night.bot.db, "2026-12-13") == {
        "A": (1, 5090, 5100),
        "E": (2, 5030, 4990),
        "D": (3, 5000, 5010),
        "F": (4, 4980, 4980),
        "G": (5, 4970, 4970),
    }


async def test_whoever_left_the_league_keeps_the_count_from_before(night):
    """Monday's reset demotes players, and accounts disappear: their new count says nothing."""
    await night(
        {"A": 5100, "II": 4700, "GONE": 4600}, {"A": 5100, "II": 0}, league={"II": "Legend League II"}
    )
    assert await ends(night.bot.db) == {
        "A": (1, 5100, 5100),
        "II": (2, 4700, 4700),
        "GONE": (3, 4600, 4600),
    }


async def test_no_answer_is_asked_for_again(night):
    """B's comes at the second try, C's not at all: only C is read the next time."""
    down = gone(502, coc.GatewayError)
    before = {"A": 5100, "B": 5090, "C": 5080}
    await night(before, {"A": 5070, "B": [down, 5060], "C": down})
    assert await ends(night.bot.db) == {
        "C": (1, 5080, None),
        "A": (2, 5070, 5100),
        "B": (3, 5060, 5090),
    }
    api = await night(None, {"A": 1, "B": 1, "C": 5050}, minutes=8)
    assert api.asked == ["C"]
    assert (await ends(night.bot.db))["C"] == (3, 5050, 5080)
    api = await night(None, {"A": 1, "B": 1, "C": 1}, minutes=9)
    assert api.asked == []  # everybody's is known


async def test_nothing_to_read_at_a_seasons_end(night):
    """Everyone is back at 5000, and the game publishes the final ranking itself."""
    api = await night({"A": 5100}, {"A": 5000}, day="2026-12-27")
    assert api.asked == []
    assert await ends(night.bot.db, "2026-12-27") == {"A": (1, 5100, None)}


async def test_nothing_to_read_without_a_ranking(night):
    assert (await night(None, {"A": 5000})).asked == []


async def test_an_api_break_leaves_everything_for_later(night):
    await night({"A": 5100, "B": 5000}, {"A": gone(503, coc.Maintenance), "B": 5010})
    assert await ends(night.bot.db) == {"A": (1, 5100, None), "B": (2, 5000, None)}
    night.col.in_maintenance = True
    api = await night(None, {"A": 5090, "B": 5010}, minutes=7)
    assert api.asked == []  # known to be down
    night.col.in_maintenance = False
    await night(None, {"A": 5090, "B": 5010}, minutes=8)
    assert await ends(night.bot.db) == {"A": (1, 5090, 5100), "B": (2, 5010, 5000)}


async def test_answers_from_just_before_a_break_dont_count(night):
    """A's comes, then the API goes down: both are read once it's back."""
    await night({"A": 5100, "B": 5000}, {"A": 5090, "B": gone(503, coc.Maintenance)})
    assert await ends(night.bot.db) == {"A": (1, 5100, None), "B": (2, 5000, None)}


async def test_a_followed_players_own_day_end_stays(night):
    """It's worked out from every battle. Their read after the reset came in between."""
    before = {"A": 5100, "ME": 5000}
    asked = Api.request

    async def request(self, route, **kwargs):
        await ranks.follow_day_end(night.bot.db, "#ME", DAY, 4966)
        return await asked(self, route, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Api, "request", request)
        await night(before, {"A": 5100, "ME": 4980})
    assert await ends(night.bot.db) == {"A": (1, 5100, 5100), "ME": (2, 4966, 5000)}


async def test_a_day_followed_until_they_left_ends_as_read_again(night):
    """A left the clans at noon: their day ended with the nightly count, and now with the real one. B was
    read after the reset."""
    db, col = night.bot.db, night.col
    for tag, end in (("#A", 5100), ("#B", 5050)):
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, '2026-11-30', 5000, ?)",
            (tag, DAY, end),
        )
    col._player_seen["#A"] = datetime(2026, 12, 8, 12, tzinfo=UTC)
    col._player_seen["#B"] = datetime(2026, 12, 9, 5, 3, tzinfo=UTC)
    await night({"A": 5100, "B": 5050}, {"A": 5072, "B": 5040})
    rows = await db.fetchall("SELECT player_tag, end_trophies FROM legend_days ORDER BY player_tag")
    assert [tuple(r) for r in rows] == [("#A", 5072), ("#B", 5050)]


def test_the_reads_wait_for_the_last_battles(setup):  # noqa: F811
    """One that ran over the reset still counts for the day that ended."""
    _, _, col = setup
    first = min(C.LEGEND_END_TIMES)
    after = timedelta(hours=first.hour - 5, minutes=first.minute)
    assert BATTLE_OVERRUN < after < timedelta(hours=1)
    assert col.day_end_loop in col._loops


async def test_quiet_reads_leave_the_api_to_it_as_they_do_to_the_first_read(night, monkeypatch):
    """Only on a busy bot (see test_collector.py). The pause, and catching up after it, isn't falling
    behind."""
    col, waiting, request = night.col, [], Api.request

    async def watched(self, route, **kw):
        waiting.append(col.ranking_running)
        return await request(self, route, **kw)

    monkeypatch.setattr(Api, "request", watched)
    await night({"A": 5228, "B": 5220}, {"A": 5210, "B": 5220})
    assert waiting == [True, True] and not col.ranking_running
    after = CycleStats("players", 5, 60, oldest_read_age=9999, not_reached=1)
    assert col.pace.record(after, datetime.now(UTC)) is None
