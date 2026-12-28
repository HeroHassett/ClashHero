"""The looks after the reset at everyone in the nightly Legend I ranking: it's made shortly before that, so
it misses what the last battles and the auto defenses still change. An early look a few minutes after the
reset, and the last one once the game has taken off everybody's auto defenses."""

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
    """Answers with each player's count (an exception: with that; a function: with what it returns) and
    their battle log."""

    base_url = "https://api.example"

    def __init__(self, **players):
        self.players = {f"#{tag}": count for tag, count in players.items()}
        self.logs: dict[str, list] = {}
        self.league: dict[str, str] = {}
        self.asked: list[str] = []
        self.from_memory = False  # whether coc.py was allowed to give an earlier answer again

    async def request(self, route, *, lookup_cache=True):
        self.from_memory = self.from_memory or lookup_cache
        path = route.url.split("%23")[-1]
        tag = "#" + path.removesuffix("/battlelog")
        self.asked.append(path)
        if path.endswith("/battlelog"):
            return {"items": self.logs.get(tag, [])}
        count = self.players.get(tag, gone())
        if isinstance(count, list):  # one answer after the other
            count = count.pop(0) if len(count) > 1 else count[0]
        if callable(count):
            count = count()
        if isinstance(count, Exception):
            raise count
        name = self.league.get(tag, "Legend League I")
        return {"tag": tag, "trophies": count, "leagueTier": {"name": name}}


@pytest.fixture
def night(setup, clock, monkeypatch):  # noqa: F811
    """``run(before, after)``: rank ``day`` by the counts ``before`` its reset, then read those after it.
    Waiting only moves the clock."""
    bot, fake, col = setup

    async def wait_until(when):
        clock.now = max(clock.now, when)

    monkeypatch.setattr(col, "_wait_until", wait_until, raising=False)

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

    run.bot, run.col, run.clock, run.fake = bot, col, clock, fake
    return run


async def ends(db, day=DAY):
    """(rank, trophies, the count before the reset) by player."""
    rows = await db.fetchall(
        "SELECT player_tag, rank, trophies, before_reset FROM legend_day_full_ranks WHERE legend_day = ?",
        (day,),
    )
    return {r["player_tag"][1:]: (r["rank"], r["trophies"], r["before_reset"]) for r in rows}


async def test_the_ranking_has_what_the_day_really_ended_with(night):
    """A's defenses were filled in, C won in the last minutes, and B, whom both pass, did nothing. D's were
    filled in too: only Monday's reset lifts anybody to 5000."""
    api = await night(
        {"A": 5228, "B": 5220, "C": 5200, "D": 4990}, {"A": 5210, "B": 5220, "C": 5240, "D": 4960}
    )
    assert await ends(night.bot.db) == {
        "C": (1, 5240, 5200),
        "B": (2, 5220, 5220),
        "A": (3, 5210, 5228),
        "D": (4, 4960, 4990),
    }
    assert sorted(api.asked) == ["A", "B", "C", "D"]  # nobody can have finished a new battle: no logs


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


async def test_the_last_look_finds_auto_defenses_that_came_after_the_early_one(night):
    """The game takes them off one player after another, for about 20 minutes. A, who is read first, still
    had them all at the early look. They fall behind B, and nobody is read again after that."""
    await night({"A": 5228, "B": 5220, "C": 5200}, {"A": 5228, "B": 5220, "C": 5190})
    assert await ends(night.bot.db) == {"A": (1, 5228, 5228), "B": (2, 5220, 5220), "C": (3, 5190, 5200)}
    await night(None, {"A": 5195, "B": 5220, "C": 5190}, minutes=30)
    final = {"B": (1, 5220, 5220), "A": (2, 5195, 5228), "C": (3, 5190, 5200)}
    assert await ends(night.bot.db) == final
    api = await night(None, {"A": 5100, "B": 5100, "C": 5100}, minutes=45)
    assert api.asked == [] and await ends(night.bot.db) == final


async def test_a_new_battle_that_the_log_shows_late_is_no_auto_defense(night):
    """The count and the battle log don't always have a new battle at the same moment. A's defense is only
    in the count at first, B's win only in the log: a second look a few minutes later has both in both. That
    settles it."""
    day = NEXT.replace("-", "")
    lost, won = battle(f"{day}T052400.000Z", attack=False, stars=2, pct=81), battle(f"{day}T052500.000Z")
    counts = {"A": [5174, 5174], "B": [5100, 5140]}  # -26 and +40
    api = Api(**counts)
    seen, logs = [], {"#A": [[], [lost]], "#B": [[won], [won]]}
    asked = api.request

    async def request(route, **kwargs):
        answer = await asked(route, **kwargs)
        if "items" in answer:
            tag = "#" + api.asked[-1].removesuffix("/battlelog")
            seen.append(tag)
            return {"items": logs[tag][min(seen.count(tag), 2) - 1]}
        return answer

    await night({"A": 5200, "B": 5100}, {"A": 5200, "B": 5100})
    api.request = request
    night.clock.now += timedelta(minutes=24)
    night.fake.http = api
    await night.col._read_day_ends()
    assert await ends(night.bot.db) == {"A": (1, 5200, 5200), "B": (2, 5100, 5100)}
    assert await ranks.open_day_ends(night.bot.db, DAY, last=True) == {}


async def test_a_count_that_lags_behind_the_log_is_no_auto_defense_either(night):
    """A has won twice since the reset, and the log has both. Their count has one of them for some minutes:
    asked twice in a row, it would say the same wrong end twice. So the second look waits."""
    day = NEXT.replace("-", "")
    won = [battle(f"{day}T052{minute}00.000Z", opp=f"#O{minute}") for minute in (5, 8)]
    late = datetime(2026, 12, 9, 5, 36, tzinfo=UTC)
    await night({"A": 5200, "B": 5190}, {"A": 5200, "B": 5190})
    api = await night(
        None, {"A": lambda: 5240 if night.clock.now < late else 5280, "B": 5190},
        minutes=30, logs={"A": won},
    )  # fmt: skip
    assert await ends(night.bot.db) == {"A": (1, 5200, 5200), "B": (2, 5190, 5190)}
    assert api.asked == ["A", "A/battlelog", "B", "A", "A/battlelog"] and not api.from_memory
    assert night.clock.now < datetime(2026, 12, 9, 5, 45, tzinfo=UTC)  # when the pages say it's done


async def test_a_win_that_makes_up_for_an_auto_defense_hides_nothing(night):
    """A lost 40 to auto defenses, which the early look saw, and has won 40 since: back at the same count."""
    await night({"A": 5200, "B": 5190}, {"A": 5160, "B": 5190})
    won = battle(f"{NEXT.replace('-', '')}T051500.000Z")
    await night(None, {"A": 5200, "B": 5190}, minutes=30, logs={"A": [won]})
    assert await ends(night.bot.db) == {"B": (1, 5190, 5190), "A": (2, 5160, 5200)}


async def test_on_a_monday_two_wrong_ends_below_5000_dont_agree(night):
    """B ended with 5013 and has won three times since. Their count has one of these at the first look and two
    at the second, so both come out below 5000, which isn't Monday's reset. C is really below it, by an auto
    defense, and the game hasn't lifted them yet. D was before the reset: it has lifted them to 5000, and
    they've lost a defense since that isn't in their log."""
    sunday, day = "2026-12-13", "20261214"
    won = [battle(f"{day}T052{minute}00.000Z", opp=f"#O{minute}") for minute in (1, 4, 7)]
    before = {"A": 5010, "B": 5013, "C": 5005, "D": 4990}
    await night(before, before, day=sunday)
    after = {"A": 5010, "B": [5053, 5093], "C": 4975, "D": 4974}
    await night(None, after, day=sunday, minutes=30, logs={"B": won})
    assert set(await ranks.open_day_ends(night.bot.db, sunday, last=True)) == {"#B"}
    await night(None, {"B": 5133}, day=sunday, minutes=45, logs={"B": won})
    assert await ends(night.bot.db, sunday) == {
        "B": (1, 5013, 5013),
        "A": (2, 5010, 5010),
        "D": (3, 4990, 4990),
        "C": (4, 4975, 5005),
    }


async def test_an_end_that_two_looks_dont_agree_on_is_asked_for_again(night):
    """Until it is, the ranking keeps what it has. The time after the last look asks for nobody else."""
    await night({"A": 5200, "B": 5100}, {"A": 5200, "B": 5100})
    await night(None, {"A": [5168, 5136], "B": 5100}, minutes=30)
    assert await ends(night.bot.db) == {"A": (1, 5200, 5200), "B": (2, 5100, 5100)}
    api = await night(None, {"A": 5136}, minutes=45)
    assert api.asked[0] == "A" and "B" not in api.asked
    assert await ends(night.bot.db) == {"A": (1, 5136, 5200), "B": (2, 5100, 5100)}


async def test_the_last_look_puts_a_wrong_early_one_right(night):
    """The early look counted a battle of the new day that wasn't in the log yet, A's and C's. C has made up
    for it since."""
    await night({"A": 5200, "B": 5190, "C": 5180}, {"A": 5174, "B": 5190, "C": 5154}, minutes=11)
    assert {tag: end for tag, (_, end, _) in (await ends(night.bot.db)).items()} == {
        "A": 5174, "B": 5190, "C": 5154
    }  # fmt: skip
    day = NEXT.replace("-", "")
    lost = battle(f"{day}T050900.000Z", attack=False, stars=2, pct=81)
    won = battle(f"{day}T051800.000Z", stars=2, pct=81)
    after = {"A": 5174, "B": 5190, "C": 5180}
    await night(None, after, minutes=30, logs={"A": [lost], "C": [won, lost]})
    assert await ends(night.bot.db) == {"A": (1, 5200, 5200), "B": (2, 5190, 5190), "C": (3, 5180, 5180)}


async def test_the_last_look_reads_everyone_without_an_early_one(night):
    """After a restart in between."""
    await night({"A": 5200, "B": 5190}, {"A": 5168, "B": 5190}, minutes=30)
    assert await ends(night.bot.db) == {"B": (1, 5190, 5190), "A": (2, 5168, 5200)}


async def test_the_last_look_leaves_a_followed_players_end_alone(night):
    """It's worked out from every battle, also when it's what the early look had."""
    await night({"ME": 5100, "YOU": 5050, "A": 5000}, {"ME": 5100, "YOU": 5050, "A": 5000})
    await ranks.follow_day_end(night.bot.db, "#ME", DAY, 5068)
    await ranks.follow_day_end(night.bot.db, "#YOU", DAY, 5050)
    api = await night(None, {"ME": 5009, "YOU": 5009, "A": 5000}, minutes=30)
    assert api.asked == ["A"]
    assert night.clock.now == datetime(
        2026, 12, 9, 5, 30, tzinfo=UTC
    )  # as before: no second look to wait for
    assert await ends(night.bot.db) == {
        "ME": (1, 5068, 5100), "YOU": (2, 5050, 5050), "A": (3, 5000, 5000)
    }  # fmt: skip


async def test_an_api_break_in_the_last_look_leaves_everything_for_later(night):
    await night({"A": 5200, "B": 5100}, {"A": 5200, "B": 5100})
    await night(None, {"A": [5168, gone(503, coc.Maintenance)], "B": 5100}, minutes=30)
    assert await ends(night.bot.db) == {"A": (1, 5200, 5200), "B": (2, 5100, 5100)}
    await night(None, {"A": 5168, "B": 5100}, minutes=45)
    assert await ends(night.bot.db) == {"A": (1, 5168, 5200), "B": (2, 5100, 5100)}


async def test_the_last_look_keeps_what_is_certain_at_once(night, monkeypatch):
    """Nearly everybody's end is what it was. They don't wait for the second look at the others, or for
    the next time when the API goes down before it."""
    db, still_open = night.bot.db, []

    async def wait_until(_):
        still_open.append(set(await ranks.open_day_ends(db, DAY, last=True)))

    monkeypatch.setattr(night.col, "_wait_until", wait_until)
    await night({"A": 5200, "B": 5100}, {"A": 5200, "B": 5100})
    await night(None, {"A": [5168, gone(503, coc.Maintenance)], "B": 5100}, minutes=30)
    api = await night(None, {"A": 5168, "B": 5100}, minutes=45)
    assert still_open == [{"#A"}, {"#A"}] and "B" not in api.asked


async def test_nobody_asks_for_the_battles_of_whoever_monday_lifted(night):
    """Whoever was below 5000 and is at exactly that now has no new battle, and what they ended with is
    hidden. That's a third of all players: too many to ask for one by one."""
    sunday, before = "2026-12-13", {"A": 5010, "B": 4990}
    await night(before, before, day=sunday)
    api = await night(None, {"A": 5000, "B": 5000}, day=sunday, minutes=30)
    assert "B/battlelog" not in api.asked and "A/battlelog" in api.asked
    assert await ends(night.bot.db, sunday) == {"A": (1, 5000, 5010), "B": (2, 4990, 4990)}


async def test_a_day_is_being_counted_until_the_last_look_is_through(night):
    """What the pages say about it (cogs/legends.py), with the time it should be done by."""
    db, reset = night.bot.db, datetime(2026, 12, 9, 5, tzinfo=UTC)

    async def until(minutes):
        return await ranks.counting_until(db, reset + timedelta(minutes=minutes))

    assert await until(-1) is None  # the day is still being played
    assert await until(0) == await until(44) == reset + timedelta(minutes=45)
    assert await until(45) is None  # without a ranking of that night nobody looks: the game itself is done
    await night({"A": 5200, "B": 5100}, {"A": 5200, "B": 5100})
    await ranks.follow_day_end(db, "#B", DAY, 5100)
    assert await until(8) == reset + timedelta(minutes=45)
    season_start = datetime(2026, 12, 28, 5, tzinfo=UTC)
    assert await ranks.counting_until(db, season_start + timedelta(minutes=8)) is None
    assert await until(45) == reset + timedelta(minutes=60)  # it takes longer today, or the API was down
    assert await until(60) == reset + timedelta(minutes=75)
    assert await until(75) is None  # nobody looks any more
    await night(None, {"A": 5200}, minutes=30)
    assert await until(41) is None


async def test_followed_players_can_get_auto_defenses_too(night):
    """Their own ends are known all the time, but only final once the game is done with everybody."""
    db, reset = night.bot.db, datetime(2026, 12, 9, 5, tzinfo=UTC)
    await night({"A": 5200}, {"A": 5200})
    await ranks.follow_day_end(db, "#A", DAY, 5200)
    assert await ranks.counting_until(db, reset + timedelta(minutes=19)) == reset + timedelta(minutes=45)
    assert await ranks.counting_until(db, reset + timedelta(minutes=20)) is None


async def test_a_last_look_that_got_through_only_half_isnt_the_end(night):
    """Of a hundred players one may be missing: that moves nobody by more than a place."""
    db, reset = night.bot.db, datetime(2026, 12, 9, 5, tzinfo=UTC)
    players = {f"P{i:03d}": 5500 - i for i in range(100)}
    await night(players, players)

    async def counting(minutes=41):
        return await ranks.counting_until(db, reset + timedelta(minutes=minutes)) is not None

    late = [f"P{i:03d}" for i in (0, 50)]
    await night(None, {**players, **dict.fromkeys(late, gone(503, coc.GatewayError))}, minutes=30)
    assert await counting()
    await night(None, {**players, late[0]: gone(503, coc.GatewayError)}, minutes=45)
    assert not await counting(56)


def test_the_looks_fit_what_the_game_does(setup):  # noqa: F811
    """A battle that ran over the reset still counts for the day that ended, and auto defenses came up to 20
    minutes after it. Each look is through before the next one, and by the time the pages name."""
    _, _, col = setup
    starts = [timedelta(hours=t.hour - 5, minutes=t.minute) for t in C.LEGEND_END_TIMES]
    assert starts == sorted(starts) and BATTLE_OVERRUN < starts[0] < C.AUTO_DEFENSES_TAKE
    assert all(start >= timedelta(minutes=30) for start in starts[1:])
    ends = [start + C.LEGEND_END_TAKES for start in starts]
    assert all(end < start for end, start in zip(ends, starts[1:], strict=False))
    assert all(end <= by for end, by in zip(ends[1:], ranks.COUNTED_BY, strict=True))
    assert col.day_end_loop in col._loops


async def test_quiet_reads_leave_the_api_to_it_as_they_do_to_the_first_read(night, monkeypatch):
    """Only on a busy bot (see test_collector.py), and not while the last look waits for its second one. The
    pause, and catching up after it, isn't falling behind."""
    col, waiting, request = night.col, [], Api.request

    async def watched(self, route, **kw):
        waiting.append(col.ranking_running)
        return await request(self, route, **kw)

    monkeypatch.setattr(Api, "request", watched)
    await night({"A": 5228, "B": 5220}, {"A": 5210, "B": 5220})
    assert waiting == [True, True] and not col.ranking_running

    async def wait_until(when):
        waiting.append(col.ranking_running)

    monkeypatch.setattr(col, "_wait_until", wait_until)
    waiting.clear()
    await night(None, {"A": 5180, "B": 5220}, minutes=30)
    assert waiting == [True] * 3 + [False] + [True] * 2  # A and B, A's log; then A again
    after = CycleStats("players", 5, 60, oldest_read_age=9999, not_reached=1)
    assert col.pace.record(after, datetime.now(UTC)) is None
