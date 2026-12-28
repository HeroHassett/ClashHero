import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from urllib.parse import unquote

import coc as coc_lib
import pytest
from test_collector import FakeHttp, clock, restarted, setup  # noqa: F401

from clashhero.repos import ranks
from clashhero.utils.seasons import legend_day_id

NOW = datetime(2026, 11, 8, 4, 40, tzinfo=UTC)  # legend day 2026-11-07 (resets at 05:00 UTC)


def items(*pairs):
    return [{"tag": tag, "rank": rank, "trophies": 6000 - rank} for tag, rank in pairs]


async def test_current_and_end_of_day_ranks(db):
    await ranks.store_rankings(db, items(("#A", 1), ("#B", 2)), "2026-11-07", NOW)
    await ranks.store_rankings(db, items(("#B", 1), ("#C", 2)), "2026-11-07", NOW + timedelta(minutes=15))
    assert await ranks.current_rank(db, "#B", NOW) == 1
    assert await ranks.current_rank(db, "#A", NOW) is None  # dropped out of the top 200
    assert await ranks.eod_rank(db, "#B", "2026-11-07") == 1  # the last fetch of the day wins
    assert await ranks.eod_rank(db, "#A", "2026-11-07") is None
    # Next day: the previous day's end-of-day rank stays.
    await ranks.store_rankings(db, items(("#C", 1)), "2026-11-08", NOW + timedelta(hours=1))
    assert await ranks.eod_rank(db, "#B", "2026-11-07") == 1
    assert await ranks.eod_rank(db, "#C", "2026-11-08") == 1


async def test_stale_or_empty_rankings(db):
    assert await ranks.store_rankings(db, [], "2026-11-07", NOW) == 0  # keeps whatever was there
    await ranks.store_rankings(db, items(("#A", 5)), "2026-11-07", NOW)
    assert await ranks.store_rankings(db, [{"tag": "#X"}], "2026-11-07", NOW) == 0  # no rank: ignored
    assert await ranks.current_rank(db, "#A", NOW + timedelta(hours=3)) is None  # too old
    assert await ranks.current_rank(db, "#A") == 5


async def test_last_seasons_ranking_after_the_reset(db):
    """ClashHero reads the top 200 every half hour, and the game may still give out the old one: beside this
    season's 5000 trophies stood last season's place."""
    reset = datetime(2026, 11, 30, 5, tzinfo=UTC)  # a season begins

    async def read(minutes, trophies):
        now = reset + timedelta(minutes=minutes)
        top = [{"tag": "#A", "rank": 3, "trophies": trophies}]
        await ranks.store_rankings(db, top, legend_day_id(now), now)

    async def known(minutes):
        """The rank now, and what the rankings say of the day so far."""
        now = reset + timedelta(minutes=minutes)
        rank, day = await ranks.current_rank(db, "#A", now), legend_day_id(now)
        return rank, await ranks.eod_rank(db, "#A", day), await ranks.eod_trophies(db, "#A", day)

    await read(-15, 6120)
    assert await known(-1) == (3, 3, 6120)
    assert await known(1) == (None, None, None)
    await read(12, 6120)
    assert await known(13) == (None, None, None)
    await read(42, 5320)  # eight attacks with three stars
    assert await known(43) == (3, 3, 5320)
    await read(26 * 60, 5400)
    assert await known(26 * 60) == (3, 3, 5400)
    assert await ranks.eod_rank(db, "#A", "2026-11-29") == 3


async def test_collector_polls_the_global_ranking(setup):  # noqa: F811
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = items(("#A", 3))
    await col._poll_ranks()
    assert await ranks.current_rank(bot.db, "#A") == 3


US = {"id": 32000249, "name": "United States", "countryCode": "US"}


async def test_country_rankings(db):
    await ranks.store_country_rankings(db, US, items(("#A", 57), ("#B", 3)), NOW)
    assert await ranks.country_rank(db, "#A", NOW) == ranks.CountryRank(57, "US", "United States")
    # Next fetch: #B dropped out, #A moved up; another country doesn't touch the US rows.
    await ranks.store_country_rankings(db, US, items(("#A", 50)), NOW + timedelta(hours=3))
    await ranks.store_country_rankings(
        db, {"id": 1, "name": "Japan", "countryCode": "JP"}, items(("#C", 1)), NOW
    )
    assert (await ranks.country_rank(db, "#A")).rank == 50
    assert await ranks.country_rank(db, "#B") is None
    assert (await ranks.country_rank(db, "#C")).country_code == "JP"
    assert await ranks.country_rank(db, "#A", NOW + timedelta(hours=12)) is None  # stale
    assert (
        await ranks.store_country_rankings(db, {"id": 2, "name": "X"}, items(("#D", 1)), NOW) == 0
    )  # no code


async def test_collector_polls_country_rankings(setup):  # noqa: F811
    bot, coc, col = setup

    class Http(FakeHttp):
        async def request(self, route):
            if "/locations?" in route.url:
                return {
                    "items": [
                        {**US, "isCountry": True},
                        {"id": 32000000, "name": "Europe", "isCountry": False},  # a region: skipped
                    ]
                }
            return {"items": items(("#A", 7))}

    coc.http = Http()
    await col._poll_country_ranks()
    assert (await ranks.country_rank(bot.db, "#A")).rank == 7


async def test_season_finishes_and_best_finish(db):
    await ranks.store_season_finishes(db, "v2-2026-09-28T05:00:00Z", items(("#A", 12000), ("#B", 4)))
    await ranks.store_season_finishes(db, "v2-2026-10-26T05:00:00Z", items(("#A", 9013)))
    assert await ranks.stored_seasons(db) == {"v2-2026-09-28T05:00:00Z", "v2-2026-10-26T05:00:00Z"}
    best = await ranks.best_finish(db, "#A")
    assert (best.rank, best.season_id) == (9013, "v2-2026-10-26T05:00:00Z")
    assert await ranks.best_finish(db, "#Z") is None


async def test_collector_fetches_each_finished_season_once(setup):  # noqa: F811
    bot, coc, col = setup
    calls = []

    class Http(FakeHttp):
        async def request(self, route, **kw):
            calls.append(route.url)
            if route.url.endswith("/seasons"):
                return {"items": [{"id": "2025-05"}, {"id": "v2-2026-10-26T05:00:00Z"}]}
            if "after=" not in route.url:
                return {"items": items(("#A", 1)), "paging": {"cursors": {"after": "p2"}}}
            return {"items": items(("#B", 2)), "paging": {"cursors": {}}}

    coc.http = Http()
    await col._poll_season_finishes()
    assert (await ranks.best_finish(bot.db, "#B")).rank == 2  # both pages stored
    assert not any("2025-05" in u for u in calls[1:])  # pre-ranked-era seasons skipped
    calls.clear()
    await col._poll_season_finishes()
    assert len(calls) == 1  # already stored: only the season list is read


# The game's ids name a season by the start of its last week. NEW is the Nov 2 - Nov 30 season.
OLDER, LAST, NEW = (f"v2-2026-{day}T05:00:00Z" for day in ("09-28", "10-26", "11-23"))
OVER = datetime(2026, 11, 30, 5, tzinfo=UTC)
PAGE = 4


def board(names):
    """A final ranking: these players (a letter each), first to last."""
    return items(*((f"#{name}", place) for place, name in enumerate(names, 1)))


class Game(FakeHttp):
    """The game's list of seasons and their final rankings, ``PAGE`` players a page, and a collector
    (``col``) that looks at them. Like coc.py's client, it answers what it was asked before from its
    cache, unless it's told not to."""

    def __init__(self, bot, col, clock):  # noqa: F811
        super().__init__()
        self.bot, self.db, self.col, self.clock = bot, bot.db, col, clock
        self.rankings = {}  # season id -> its players, as the game lists them now
        self.lost_page = None  # where a page starts that can't be read
        self.asked = []  # the requests that reached the game: "" for the list of seasons
        self.cache = {}

    async def request(self, route, *, lookup_cache=True):
        path = unquote(route.url.partition("/seasons")[2])
        if lookup_cache and path in self.cache:
            return self.cache[path]
        self.asked.append(path)
        if not path:
            answer = {"items": [{"id": "2025-05"}, *({"id": season} for season in self.rankings)]}
        else:
            season, _, query = path[1:].partition("?")
            start = int(query.partition("after=")[2] or 0)
            if start == self.lost_page:
                raise coc_lib.GatewayError(NS(status=504, reason="Gateway Timeout"), {})
            players, end = self.rankings[season], start + PAGE
            cursors = {"after": str(end)} if end < len(players) else {}
            answer = {"items": players[start:end], "paging": {"cursors": cursors}}
        self.cache[path] = answer
        return answer

    async def look(self, ranking):
        """The collector's next look, half an hour later, when the game lists ``ranking`` (names, or
        the players as it lists them) for NEW. Returns who NEW's stored ranking has, first to last."""
        self.rankings[NEW] = board(ranking) if isinstance(ranking, str) else ranking
        self.asked.clear()
        self.clock.now += timedelta(minutes=30)
        await self.col._poll_season_finishes()
        rows = await self.db.fetchall(
            "SELECT player_tag FROM season_finishes WHERE season_id = ? ORDER BY rank", (NEW,)
        )
        return "".join(r["player_tag"][1:] for r in rows)


@pytest.fixture
def game(setup, clock):  # noqa: F811
    bot, coc_client, col = setup
    clock.now = OVER  # the season has just ended
    coc_client.http = Game(bot, col, clock)
    return coc_client.http


async def test_final_rankings_are_looked_at_every_half_hour(game):
    loop = game.col.season_finish_loop
    assert timedelta(hours=loop.hours, minutes=loop.minutes, seconds=loop.seconds) == timedelta(minutes=30)


async def test_a_season_still_running_is_never_read(game):
    """The game may list a season early: only once it's over can its ranking be final."""
    game.clock.now = OVER - timedelta(minutes=61)
    for _ in range(2):  # at 04:29 and 04:59
        assert await game.look("ABCDE") == ""
        assert game.asked == [""]  # just the list of seasons
    assert await game.look("ABCDE") == ""  # 05:29, the first look at it
    assert await game.look("ABCDE") == "ABCDE"


async def test_a_new_ranking_is_stored_when_two_looks_in_a_row_agree(game):
    """In the hours after a season the game may still be building or correcting its ranking."""
    assert await game.look("ABCDE") == ""
    assert await game.look("BACDE") == ""
    assert await game.look("ABCDE") == ""  # as the first look, but not as the one before
    assert await game.look("ABCDE") == "ABCDE"


async def test_a_ranking_with_other_trophies_is_another_ranking(game):
    first = board("ABCDE")
    final = [{**player, "trophies": player["trophies"] - 9} for player in first]
    assert await game.look(first) == ""
    assert await game.look(final) == ""
    assert await game.look(final) == "ABCDE"
    assert await game.db.fetchval("SELECT MAX(trophies) FROM season_finishes") == final[0]["trophies"]


@pytest.mark.parametrize(
    ("ranking", "why"),
    [
        (board("ABCD") + board("ABCDEFGHIJ")[5:], "rank 6 where 5 should be"),
        (board("ABCDEFGHIJ")[4:], "rank 5 where 1 should be"),  # the first page is missing
        (board("ABCDEFGHI") + board("ABCDEFGHJ")[8:], "rank 9 where 10 should be"),
        (board("ABCDEFGHIA"), "a player twice"),
        (board("ABCDEFG"), "7 players, the last season had 10"),
        ([], "0 players, the last season had 10"),
    ],
)
async def test_an_incomplete_ranking_isnt_stored_while_its_new(game, caplog, ranking, why):
    """However often it looks the same. What's wrong with it goes to the log."""
    await ranks.store_season_finishes(game.db, LAST, board("JIHGFEDCBA"))
    for _ in range(3):
        assert await game.look(ranking) == ""
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3 and all(NEW in text and why in text for text in warnings)
    assert await game.look("ABCDEFGHIJ") == ""
    assert await game.look("ABCDEFGHIJ") == "ABCDEFGHIJ"


async def test_the_last_seasons_ranking_under_the_new_id_isnt_stored(game, caplog):
    """However complete it looks, and however long the game keeps serving it."""
    await ranks.store_season_finishes(game.db, LAST, board("JIHGFEDCBA"))
    for days in (0, 0, 3, 0, 6, 0):
        game.clock.now += timedelta(days=days)
        assert await game.look("JIHGFEDCBA") == ""
    assert "it's still the last season's" in caplog.text
    assert await game.look("ABCDEFGHIJ") == "ABCDEFGHIJ"  # after a week, the first look is enough


async def test_an_incomplete_ranking_between_two_looks_breaks_the_row(game):
    hole = board("ABC") + board("ABCDE")[4:]
    for ranking in ("ABCDE", hole, "ABCDE"):
        assert await game.look(ranking) == ""
    assert await game.look("ABCDE") == "ABCDE"


async def test_a_new_ranking_needs_80_percent_of_the_last_seasons_players(game):
    """Compared with the newest other season stored: not an older one, nor this one itself."""
    await ranks.store_season_finishes(game.db, OLDER, board("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
    await ranks.store_season_finishes(game.db, LAST, board("ABCDEFGHIJ"))
    assert await game.look("ABCDEFGHIJKLMNO") == ""
    assert await game.look("ABCDEFGHIJKLMNO") == "ABCDEFGHIJKLMNO"
    assert await game.look("ABCDEFGH") == "ABCDEFGHIJKLMNO"
    assert await game.look("ABCDEFGH") == "ABCDEFGH"  # the game's correction: 8 of LAST's 10


async def test_a_short_ranking_is_fine_with_no_other_season_to_compare_with(game):
    assert await game.look("A") == ""
    assert await game.look("A") == "A"


async def test_a_corrected_ranking_replaces_the_stored_one(game):
    """Seen twice in a row, like the first; seen once, it changes nothing."""
    for ranking, stored in (
        ("ABCDE", ""),
        ("ABCDE", "ABCDE"),
        ("BACDE", "ABCDE"),
        ("ABCDE", "ABCDE"),
        ("BACDE", "ABCDE"),
        ("BACDE", "BACDE"),
        ("BACDEF", "BACDE"),
        ("BACDEF", "BACDEF"),
    ):
        assert await game.look(ranking) == stored


async def test_a_ranking_already_stored_isnt_written_again(game):
    for _ in range(2):
        await game.look("ABCDE")
    await game.db.execute("DELETE FROM season_finishes WHERE player_tag = '#A'")  # shows a rewrite
    for _ in range(3):
        assert await game.look("ABCDE") == "BCDE"


async def test_a_ranking_that_couldnt_be_stored_is_stored_at_the_next_look(game, monkeypatch):
    async def disk_full(sql, rows):
        raise sqlite3.OperationalError("database or disk is full")

    assert await game.look("ABCDE") == ""
    with monkeypatch.context() as patch:
        patch.setattr(game.db, "executemany", disk_full)
        assert await game.look("ABCDE") == ""
    assert await game.look("ABCDE") == "ABCDE"


async def test_players_listed_without_a_place_or_a_tag_are_left_out(game):
    """They don't keep the others' ranking from being stored."""
    ranking = [*board("ABCDE"), {"tag": "#F", "trophies": 5000}, {"rank": 6, "trophies": 5000}]
    assert await game.look(ranking) == ""
    assert await game.look(ranking) == "ABCDE"


async def test_a_season_long_over_is_stored_at_the_first_look_and_never_read_again(game):
    """The game doesn't change it any more: it's stored as it is, even short or with a hole. After
    that a look costs one request."""
    await ranks.store_season_finishes(game.db, LAST, board("ABCDEFGHIJ"))
    game.clock.now = OVER + timedelta(days=7) - timedelta(minutes=30)
    assert await game.look(board("AB") + board("ABCD")[3:]) == "ABD"
    for _ in range(3):
        assert await game.look("ABCDEFGHIJ") == "ABD"
        assert game.asked == [""]


async def test_a_broken_ranking_isnt_stored_for_a_week(game):
    """Prizes are paid from it, and the game's are always whole: places 1 to N, each player once."""
    twice, hole = board("ABCDEFGHIA"), board("ABC") + board("ABCDE")[4:]
    for age in (timedelta(days=2), timedelta(days=7) - timedelta(minutes=121)):
        game.clock.now = OVER + age
        for ranking in (twice, twice, hole, hole):
            assert await game.look(ranking) == ""


async def test_a_much_shorter_ranking_is_the_seasons_after_two_days(game):
    """The game isn't still building it by then: there were just fewer players than last season."""
    await ranks.store_season_finishes(game.db, LAST, board("ABCDEFGHIJ"))
    game.clock.now = OVER + timedelta(days=2) - timedelta(minutes=61)
    assert await game.look("ABCDE") == ""
    assert await game.look("ABCDE") == ""
    assert await game.look("ABCDE") == "ABCDE"


async def test_a_player_listed_twice_keeps_the_better_place(game):
    game.clock.now = OVER + timedelta(days=7)
    assert await game.look(board("ABCAD")) == "ABCD"


async def test_a_new_ranking_is_read_for_two_days(game):
    for _ in range(2):
        await game.look("ABCDE")
    game.clock.now = OVER + timedelta(days=2) - timedelta(minutes=61)
    await game.look("BACDE")
    assert await game.look("BACDE") == "BACDE"  # corrected in the last hour
    for _ in range(2):
        assert await game.look("ABCDE") == "BACDE"
        assert game.asked == [""]


async def test_a_look_with_a_failed_page_doesnt_count(game):
    """What it did read is never stored, and it doesn't come between two looks that agree."""
    assert await game.look("ABCDEFGHIJ") == ""
    game.lost_page = PAGE
    for _ in range(3):
        assert await game.look("ABCDEFGHIJ") == ""
    game.lost_page = None
    assert await game.look("ABCDEFGHIJ") == "ABCDEFGHIJ"


async def test_every_look_asks_the_game_itself(game):
    """coc.py's client keeps answers: the same answer twice isn't two looks that agree."""
    season = f"/{NEW}?limit=1000"
    for _ in range(3):
        await game.look("ABCDE")
        assert game.asked == ["", season, f"{season}&after=4"]


async def test_a_restart_starts_over_with_the_looks(game):
    await game.look("ABCDE")
    game.col = await restarted(game.bot)
    assert await game.look("ABCDE") == ""  # the look before the restart is forgotten
    assert await game.look("ABCDE") == "ABCDE"
    game.col = await restarted(game.bot)
    for ranking, stored in (("ABCDE", "ABCDE"), ("ABCDE", "ABCDE"), ("BACDE", "ABCDE"), ("BACDE", "BACDE")):
        assert await game.look(ranking) == stored


async def test_a_season_it_cant_read_doesnt_stop_the_others(game):
    game.rankings = {"v2-soon": board("ABC")}  # sorts before NEW and says nothing of when it ends
    await game.look("ABCDE")
    assert await game.look("ABCDE") == "ABCDE"
    assert await ranks.stored_seasons(game.db) == {NEW}


def test_players_are_ranked_by_trophies():
    ranked = ranks.rank_by_trophies([("#C", 4995), ("#A", 5100), ("#B", 5000), ("#D", 4990)])
    assert ranked == [("#A", 1, 5100), ("#B", 2, 5000), ("#C", 3, 4995), ("#D", 4, 4990)]


def test_equal_trophies_get_the_middle_of_their_places():
    """The game gives each of them a rank of their own, in an order it doesn't publish."""
    cups = {"#TOP": 5100, "#A": 5000, "#B": 5000, "#C": 5000, "#D": 4990, "#E": 4990, "#LAST": 4980}
    ranked = {tag: rank for tag, rank, _ in ranks.rank_by_trophies(cups.items())}
    assert ranked == {"#TOP": 1, "#A": 3, "#B": 3, "#C": 3, "#D": 5, "#E": 5, "#LAST": 7}


def test_a_player_in_a_big_tie_isnt_ranked_as_the_first_of_it():
    """1,727 players had more, and 14 had the same: the game's rank was 1,733, the bot's 1,728."""
    players = [(f"#UP{i}", 5300) for i in range(1727)] + [(f"#T{i}", 5228) for i in range(14)]
    assert {rank for _, rank, trophies in ranks.rank_by_trophies(players) if trophies == 5228} == {1734}


def test_equal_trophies_are_in_the_games_order_where_it_tells():
    """Its top 200 was read some minutes before or after ours: a place outside the tie doesn't count, nor
    does the place of a player who had other trophies then."""
    players = [("#TOP", 6100), *((tag, 6000) for tag in ("#A", "#B", "#C")), ("#LAST", 5900)]
    tops = {"#C": (2, 6000), "#A": (3, 6000), "#B": (4, 6000), "#TOP": (1, 6090), "#LAST": (5, 5900)}
    ranked = {tag: rank for tag, rank, _ in ranks.rank_by_trophies(players, tops)}
    assert ranked == {"#TOP": 1, "#C": 2, "#A": 3, "#B": 4, "#LAST": 5}
    tops = {"#C": (7, 6000), "#A": (2, 5960)}
    ranked = {tag: rank for tag, rank, _ in ranks.rank_by_trophies(players, tops)}
    assert ranked == {"#TOP": 1, "#C": 3, "#A": 3, "#B": 3, "#LAST": 5}


async def test_full_ranking_wins_over_the_top_200(db):
    await ranks.store_rankings(db, items(("#A", 150)), "2026-11-07", NOW)
    assert await ranks.eod_rank(db, "#A", "2026-11-07") == 150
    await ranks.store_full_ranking(db, "2026-11-07", [("#A", 149, 5300), ("#B", 9013, 4961)])
    assert await ranks.eod_rank(db, "#A", "2026-11-07") == 149
    assert await ranks.eod_rank(db, "#B", "2026-11-07") == 9013
    # Old days are dropped after ~2 months.
    await ranks.store_full_ranking(db, "2027-01-20", [("#B", 1, 6000)])
    assert await ranks.eod_rank(db, "#B", "2026-11-07") is None


async def test_a_seasons_last_day_has_the_games_final_ranking(db):
    """Its id is the start of the season's last week. It wins over the ranking read before the reset."""
    first, last = "2026-11-28", "2026-11-29"
    for day in (first, last):
        await ranks.store_full_ranking(db, day, [("#A", 7010, 5031)])
    finals = [{"tag": "#A", "rank": 7199, "trophies": 5025}, {"tag": "#B", "rank": 12000, "trophies": 4700}]
    await ranks.store_season_finishes(db, "v2-2026-11-23T05:00:00Z", finals)
    assert (await ranks.eod_rank(db, "#A", last), await ranks.eod_trophies(db, "#A", last)) == (7199, 5025)
    assert (await ranks.eod_rank(db, "#A", first), await ranks.eod_trophies(db, "#A", first)) == (7010, 5031)
    assert await ranks.eod_ranks(db, "#A", first, last) == {first: 7010, last: 7199}
    assert await ranks.eod_trophies_by_day(db, "#A", first, last) == {first: 5031, last: 5025}
    assert await ranks.eod_ranks(db, "#B", "2026-11-02", "2026-12-31") == {last: 12000}  # nothing else known


async def test_trophies_of_every_night_ranked(db):
    await ranks.store_rankings(db, items(("#A", 150), ("#B", 160)), "2026-12-02", NOW)
    await ranks.store_full_ranking(db, "2026-12-02", [("#A", 149, 6015)])
    await ranks.store_full_ranking(db, "2026-12-03", [("#A", 1, 5900), ("#IDLE", 2, 5000)])
    nights = ("2026-12-01", "2026-12-31")
    assert await ranks.eod_trophies_by_day(db, "#A", *nights) == {"2026-12-02": 6015, "2026-12-03": 5900}
    assert await ranks.eod_trophies_by_day(db, "#A", "2026-12-03", "2026-12-03") == {"2026-12-03": 5900}
    assert await ranks.eod_trophies_by_day(db, "#B", *nights) == {"2026-12-02": 5840}
    assert await ranks.eod_trophies_by_day(db, "#IDLE", *nights) == {"2026-12-03": 5000}  # unranked


# An idle account is still at the 5,000 its season (or promotion) began with.
DAY = "2026-12-03"  # in the season of 2026-11-30


async def rank_day(db, legend_day, **trophies):
    """One night's ranking, as the collector stores it: ``A=5100`` is player #A."""
    ranked = ranks.rank_by_trophies((f"#{tag}", t) for tag, t in trophies.items())
    return await ranks.store_full_ranking(db, legend_day, ranked)


async def shown_ranks(db, legend_day, *tags):
    return [await ranks.eod_rank(db, f"#{tag}", legend_day) for tag in tags]


async def test_accounts_that_havent_played_arent_ranked(db):
    """The game leaves them out of its ranking: they don't push everyone under 5,000 down."""
    await rank_day(db, DAY, A=5100, IDLE=5000, IDLE2=5000, B=4990, C=4990, D=4800)
    assert await shown_ranks(db, DAY, "A", "B", "C", "D") == [1, 2, 2, 4]
    assert await shown_ranks(db, DAY, "IDLE", "IDLE2") == [None, None]
    assert await ranks.eod_ranks(db, "#IDLE", "2026-11-30", DAY) == {}  # not "#0" either
    assert await ranks.eod_ranks(db, "#B", "2026-11-30", DAY) == {DAY: 2}


async def test_an_account_that_came_back_to_5000_is_ranked(db):
    await rank_day(db, "2026-11-30", BACK=5000, B=4990)
    await rank_day(db, "2026-12-01", BACK=5100, B=4990)
    await rank_day(db, "2026-12-02", BACK=5000, B=4990)
    await rank_day(db, DAY, BACK=5000, B=4990)
    assert await shown_ranks(db, "2026-11-30", "BACK", "B") == [None, 1]
    assert await shown_ranks(db, "2026-12-02", "BACK", "B") == [1, 2]
    assert await shown_ranks(db, DAY, "BACK", "B") == [1, 2]


async def test_only_this_seasons_trophies_show_that_an_account_plays(db):
    await rank_day(db, "2026-11-29", A=5300, B=5200)  # the last day of the season before
    await rank_day(db, "2026-11-30", A=5000, B=4990)
    assert await shown_ranks(db, "2026-11-30", "A", "B") == [None, 1]


async def fought(db, tag, legend_day, battle_type):
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type) VALUES (?, ?, '2026-11-30', 'attack', 40, 5000, ?, ?)",
        (f"#{tag}", legend_day, f"{legend_day}T09:00:00+00:00", battle_type),
    )


async def test_a_followed_player_who_fought_is_ranked_at_5000_too(db):
    """The bot has their battles, so they aren't idle, even if the first day ended where it began."""
    await fought(db, "ME", "2026-11-30", "legend")
    await rank_day(db, "2026-11-30", ME=5000, IDLE=5000, B=4990)
    assert await shown_ranks(db, "2026-11-30", "ME", "IDLE", "B") == [1, None, 2]


async def test_a_weekly_leagues_battles_dont_count_as_playing(db):
    """UP came to Legend League I on Monday, at 5000, and hasn't fought there yet."""
    await fought(db, "UP", "2026-12-12", "ranked")
    await rank_day(db, "2026-12-14", UP=5000, B=4990)
    assert await shown_ranks(db, "2026-12-14", "UP", "B") == [None, 1]


async def test_idle_accounts_are_still_read_the_next_night(db):
    assert await rank_day(db, DAY, A=5100, IDLE=5000) == 2
    assert await ranks.legend_one_candidates(db, "2026-11-19") == {"#A", "#IDLE"}


async def test_idle_accounts_dont_count_when_a_day_end_moves(db):
    await rank_day(db, DAY, A=5100, IDLE=5000, B=4960, ME=4950, C=4940)
    assert await ranks.place(db, DAY, 4955, "#X") == 3
    await ranks.follow_day_end(db, "#ME", DAY, 4970)
    assert await shown_ranks(db, DAY, "ME") == [2]


async def test_an_idle_account_whose_day_end_moves_gets_a_rank(db):
    await rank_day(db, DAY, A=5100, IDLE=5000, ME=5000, B=4960, C=4940)
    assert await shown_ranks(db, DAY, "ME") == [None]
    await ranks.follow_day_end(db, "#ME", DAY, 4950)  # attacked in the last minutes
    assert await shown_ranks(db, DAY, "ME") == [3]


async def test_idle_accounts_arent_part_of_a_tie_at_5000(db):
    for tag in ("A", "B", "C"):
        await fought(db, tag, "2026-11-30", "legend")
    await rank_day(db, DAY, TOP=5100, IDLE=5000, IDLE2=5000, IDLE3=5000, A=5000, B=5000, C=5000, LAST=4990)
    assert await shown_ranks(db, DAY, "TOP", "A", "B", "C", "LAST") == [1, 3, 3, 3, 5]


async def test_a_day_end_that_moves_into_a_tie_gets_the_middle_of_it(db):
    await rank_day(db, DAY, TOP=5100, A=4990, B=4990, C=4990, D=4990, ME=4950)
    assert await ranks.place(db, DAY, 4990, "#X") == 4  # with the four there: 2 to 6
    assert await ranks.place(db, DAY, 4990, "#A") == 3  # themselves: 2 to 5
    assert await ranks.place(db, DAY, 4995, "#ME") == 2
    await ranks.follow_day_end(db, "#ME", DAY, 4990)
    assert await shown_ranks(db, DAY, "ME") == [4]


async def test_a_day_end_takes_the_games_place_in_a_tie(db):
    """The game's top 200 of that day has the player with these trophies."""
    await rank_day(db, DAY, TOP=5900, A=5880, B=5880, C=5880, ME=5840)
    await ranks.store_rankings(db, [{"tag": "#ME", "rank": 5, "trophies": 5880}], DAY, NOW)
    assert await ranks.place(db, DAY, 5880, "#ME") == 5
    await ranks.follow_day_end(db, "#ME", DAY, 5880)
    assert await ranks.eod_rank(db, "#ME", DAY) == 5
    await ranks.store_rankings(db, [{"tag": "#ME", "rank": 2, "trophies": 5890}], DAY, NOW)
    assert await ranks.place(db, DAY, 5880, "#ME") == 3  # they had others then
    await ranks.follow_day_end(db, "#ME", DAY, 5840)
    assert await ranks.eod_rank(db, "#ME", DAY) == 5  # last of five
    await ranks.follow_day_end(db, "#ME", DAY, 5900)
    assert await ranks.eod_rank(db, "#ME", DAY) == 1


async def test_the_count_from_before_the_reset_is_kept(db):
    """The ranking has one count until it's known what the day ended with. Corrections only change that."""
    await rank_day(db, DAY, TOP=5900, ME=5880)
    assert await ranks.around_reset(db, "#ME", DAY) == (None, None)
    await ranks.follow_day_end(db, "#ME", DAY, 5850)
    await ranks.follow_day_end(db, "#ME", DAY, 5860)
    assert await ranks.around_reset(db, "#ME", DAY) == (5880, 5860)
    assert await ranks.around_reset(db, "#NOBODY", DAY) == (None, None)


async def test_whose_day_end_is_still_open(db):
    """Not a followed player's whose day ended with the count that was read, nor an idle account's."""
    await rank_day(db, DAY, B=5890, TOP=5900, ME=5880, IDLE=5000)
    await ranks.follow_day_end(db, "#ME", DAY, 5880)
    assert list((await ranks.open_day_ends(db, DAY)).items()) == [
        ("#TOP", (5900, 5900)),
        ("#B", (5890, 5890)),
    ]


async def test_a_day_without_a_ranking_has_no_places(db):
    await rank_day(db, DAY, A=5100)
    assert await ranks.place(db, "2026-12-04", 5000, "#ME") is None
    await ranks.follow_day_end(db, "#ME", "2026-12-04", 5000)
    assert await ranks.eod_ranks(db, "#ME", "2026-11-30", "2026-12-31") == {}


async def test_legend_one_candidates(db):
    await ranks.store_season_finishes(db, "v2-2026-09-28T05:00:00Z", items(("#OLD", 1)))
    await ranks.store_season_finishes(db, "v2-2026-10-26T05:00:00Z", items(("#FIN", 1)))
    await ranks.store_country_rankings(
        db, US, [{"tag": "#US1", "rank": 1, "trophies": 5100, "leagueTier": {"name": "Legend I"}},
                 {"tag": "#US2", "rank": 2, "trophies": 900, "leagueTier": {"name": "Legend II"}}], NOW
    )  # fmt: skip
    await ranks.store_rankings(db, items(("#TOP", 1)), "2026-11-07", NOW)
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type, opponent_tag) VALUES ('#ME', '2026-11-07', 's', 'attack', 40, 5000, "
        "'x', 'legend', '#OPP')"
    )
    tags = await ranks.legend_one_candidates(db, "2026-11-01")
    assert {"#FIN", "#US1", "#TOP", "#OPP"} <= tags
    assert not {"#OLD", "#US2"} & tags  # an older season; a Legend II player


async def test_collector_ranks_legend_one(setup):  # noqa: F811
    from datetime import UTC, datetime

    import coc

    bot, coc_client, col = setup
    await ranks.store_season_finishes(bot.db, "v2-new", items(("#A", 1), ("#B", 2), ("#GONE", 3), ("#II", 4)))
    league = {"#A": ("Legend I", 5100), "#B": ("Legend I", 5200), "#II": ("Legend II", 1003)}

    class Http(FakeHttp):
        async def request(self, route):
            tag = "#" + route.url.split("%23")[-1]
            if tag not in league:
                raise coc.NotFound(type("R", (), {"status": 404, "reason": "nf"})(), {})
            name, trophies = league[tag]
            return {"tag": tag, "trophies": trophies, "leagueTier": {"name": name}}

    coc_client.http = Http()
    at = datetime(2026, 11, 8, 4, 48, tzinfo=UTC)
    ranked = await col.build_legend_ranking(at)
    assert ranked == [("#B", 1, 5200), ("#A", 2, 5100)]  # Legend II and missing players left out
    # Equal trophies are in the order of the day's top 200, as far as the game published it.
    league["#A"] = league["#B"]
    await ranks.store_rankings(bot.db, [{"tag": "#B", "rank": 2, "trophies": 5200}], "2026-11-07", at)
    assert sorted(await col.build_legend_ranking(at)) == [("#A", 1, 5200), ("#B", 2, 5200)]
    # Past the reset deadline nothing more is read.
    assert await col.build_legend_ranking(datetime(2026, 11, 8, 4, 59, 45, tzinfo=UTC)) == []


async def test_end_of_day_ranks_over_a_season(db):
    await ranks.store_rankings(db, items(("#A", 3)), "2026-11-03", NOW)
    await ranks.store_rankings(db, items(("#A", 5)), "2026-11-05", NOW)
    await ranks.store_full_ranking(db, "2026-11-05", [("#A", 4, 5900), ("#B", 9, 5100)])
    await ranks.store_full_ranking(db, "2026-12-01", [("#A", 1, 6000)])  # outside the range
    assert await ranks.eod_ranks(db, "#A", "2026-11-02", "2026-11-29") == {"2026-11-03": 3, "2026-11-05": 4}
    assert await ranks.eod_ranks(db, "#Z", "2026-11-02", "2026-11-29") == {}


JP = {"id": 32000122, "name": "Japan", "countryCode": "JP"}


async def test_countries_are_remembered_after_players_drop_out(db):
    """The API reveals a player's country only through its top 200: once seen, it's kept (for
    the flag), while the rank goes with the ranking."""
    await ranks.store_country_rankings(db, US, items(("#A", 57), ("#B", 3)), NOW)
    later = NOW + timedelta(days=30)
    await ranks.store_country_rankings(db, US, items(("#A", 50)), later)  # #B dropped out
    assert await ranks.country_rank(db, "#B") is None
    assert await ranks.player_country(db, "#B") == ranks.Country("US", "United States")
    assert await ranks.player_country(db, "#A") == ranks.Country("US", "United States")
    # Seen in another country's top 200 (changed in-game): the latest one counts.
    await ranks.store_country_rankings(db, JP, items(("#B", 9)), later + timedelta(hours=3))
    assert await ranks.player_country(db, "#B") == ranks.Country("JP", "Japan")
    assert await ranks.player_country(db, "#Z") is None  # never in a top 200


async def test_countries_already_ranked_are_remembered_once(db):
    """Rankings stored before countries were remembered seed them, once."""
    from clashhero.db.database import ONE_TIME_FIXES

    await db.execute(
        "INSERT INTO player_country_ranks (player_tag, location_id, country_code, country_name, rank, "
        "trophies, fetched_at) VALUES ('#OLD', 32000122, 'JP', 'Japan', 4, 5600, ?)",
        (NOW.isoformat(),),
    )
    assert await ranks.player_country(db, "#OLD") is None
    start = next(i for i, sql in enumerate(ONE_TIME_FIXES) if "player_countries" in sql)
    await db.execute(f"PRAGMA user_version = {start}")
    await db._run_one_time_fixes()
    assert await ranks.player_country(db, "#OLD") == ranks.Country("JP", "Japan")
