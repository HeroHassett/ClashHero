"""The league each ranked week was played in, and the attacks the bot's own record lacks: noted while
reading players, and looked up in the game's own history and tournament logs."""

import asyncio
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from urllib.parse import unquote

import coc
import pytest
from test_collector import FakeBot, FakeCoc, FakeHttp, player_obj
from test_cwl_lookup import scored

from clashhero.cogs import _roster_views as views
from clashhero.repos import ranked_weeks as repo
from clashhero.repos import roster_scoring as scoring
from clashhero.repos import roster_weights as weights_mod
from clashhero.services import ranked_lookup
from clashhero.services.collector import Collector
from clashhero.services.privacy import purge_old_data

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)  # a Wednesday: the running week began on the 28th
WEEKS = ("2026-11-30", "2026-12-07", "2026-12-14", "2026-12-21", "2026-12-28")
ONE, TWO, THREE = "Legend League I", "Legend League II", "Legend League III"
ELECTRO = "Electro League 33"
TIER_IDS = {ELECTRO: 105000033, THREE: 105000034, TWO: 105000035, ONE: 105000036}


def season_id(week):
    return int(datetime.fromisoformat(f"{week}T05:00:00+00:00").timestamp())


def past(*seasons, **leagues):
    """An answer of the league history: ``d07="Legend League II"`` for the week of December 7, or
    ("2026-12-07", "Legend League II")."""
    named = [(f"2026-{'11' if name[0] == 'n' else '12'}-{name[1:]}", x) for name, x in leagues.items()]
    return {
        "items": [
            {"leagueSeasonId": season_id(week), "leagueTierId": TIER_IDS[league], "attackStars": 0}
            for week, league in (*seasons, *named)
        ]
    }


def profile(tag="#P", league=THREE, current=None, previous=None):
    data = {"tag": tag, "leagueTier": {"id": TIER_IDS[league], "name": league}}
    for which, week in (("current", current), ("previous", previous)):
        if week:
            data |= {f"{which}LeagueGroupTag": f"#G{which}", f"{which}LeagueSeasonId": season_id(week)}
    return data


def battle(at, stars, destruction):
    return {
        "opponentPlayerTag": "#O",
        "stars": stars,
        "destructionPercentage": destruction,
        "creationTime": at,
    }


def log_of(*attacks):
    """A tournament's log: attacks as (when, stars, destruction), and a defense, which never counts."""
    defense = battle("2026-12-29T09:00:00Z", 0, 9)
    return {"members": [], "attackLogs": [battle(*a) for a in attacks], "defenseLogs": [defense]}


NEVER = object()  # comes as an answer


class Game:
    """The Clash API: answers from ``pages`` (path -> data, an error to raise, or NEVER), for ``patience``
    requests. Notes what it's asked."""

    base_url = "https://game.test/v1"

    def __init__(self, pages=(), *, down=False, patience=math.inf):
        self.pages, self.down, self.patience, self.asked = dict(pages), down, patience, []

    @property
    def http(self):
        return self

    async def request(self, route):
        path = unquote(route.url.removeprefix(self.base_url))
        self.asked.append(path)
        if self.down:
            raise coc.Maintenance(503, {"reason": "inMaintenance"})
        answer = self.pages.get(path)
        if answer is NEVER or len(self.asked) > self.patience:
            await asyncio.Event().wait()
        if answer is None:
            raise coc.NotFound(404, {"reason": "notFound"})
        if isinstance(answer, Exception):
            raise answer
        return answer


def history_page(tag="#P", *seasons, **leagues):
    return {f"/players/{tag}/leaguehistory": past(*seasons, **leagues)}


def log_page(which, week, *attacks, tag="#P"):
    return {f"/leaguegroup/#G{which}/{season_id(week)}?playerTag={tag}": log_of(*attacks)}


async def attack(db, day, battle_type="ranked", stars=3, destruction=100, tag="#P"):
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type, stars, destruction) VALUES (?, ?, 's', 'attack', 30, 5000, ?, ?, ?, ?)",
        (tag, day, f"{day}T10:00:00+00:00", battle_type, stars, destruction),
    )


async def looked_up(db, tag="#P", at=NOW):
    """The game's log was read for them just now: it had nothing."""
    await repo.save_attacks(db, tag, {"2026-12-28": repo.Week(None, ())}, at)


async def leagues(db, tag="#P"):
    rows = await db.fetchall(
        "SELECT week, league FROM ranked_weeks WHERE player_tag = ? ORDER BY week", (tag,)
    )
    return {r["week"]: r["league"] for r in rows}


async def made(db, tag="#P", *, weeks=4, now=NOW):
    """What a suggestion counts: league -> (attacks, stars)."""
    histories, _ = await scoring.load_histories(db, [tag], now=now, ranked_weeks=weeks)
    h = histories.get(tag) or scoring.History()
    return {league: (a.count, a.stars) for league, a in h.ranked.items()}


def lookup(db, game):
    return ranked_lookup.RankedLookup(db, game)


# ------------------------------------------------------------------ noted while reading players


async def test_reading_a_player_notes_the_weeks_league(db):
    client = FakeCoc()
    client.http = FakeHttp()
    col = Collector(FakeBot(db, client))

    async def read(league, at):
        client.player = player_obj(trophies=300, league=None)
        client.player._raw_data = {"leagueTier": {"name": league}} if league else {}
        await col._poll_player("#A", at)

    monday = datetime(2026, 12, 21, 5, 0, 20, tzinfo=UTC)
    await read(TWO, monday - timedelta(hours=3))
    await read(TWO, monday)  # the API still shows last week's league
    await read(THREE, monday + timedelta(minutes=2))
    await read(THREE, monday + timedelta(days=6))
    await read(None, monday + timedelta(days=6, hours=1))  # not in the answer: nothing to note
    assert await leagues(db, "#A") == {"2026-12-14": TWO, "2026-12-21": THREE}
    await read(THREE, monday + timedelta(days=8))  # nothing about them changed, but the week did
    assert (await leagues(db, "#A"))["2026-12-28"] == THREE
    # A look-up saved an older answer of the game after that: the next day's first read puts it right.
    await repo.note_league(db, "#A", "2026-12-28", TWO)
    await read(THREE, monday + timedelta(days=9))
    assert (await leagues(db, "#A"))["2026-12-28"] == THREE


# ------------------------------------------------------------------ what an attack counts as


async def test_each_attack_counts_at_the_league_of_its_own_week(db):
    for day, battle_type in (
        ("2026-12-06", "ranked"),  # the last day of the week of November 30
        ("2026-12-07", "ranked"),
        ("2026-12-14", "legend"),  # promoted to Legend League I
        ("2026-12-21", "ranked"),  # and dropped out again
        ("2026-12-29", "ranked"),
        ("2026-12-30", "ranked"),  # today: not over yet
    ):
        await attack(db, day, battle_type)
    for week, league in zip(WEEKS, (ELECTRO, TWO, ONE, TWO, THREE), strict=True):
        await repo.note_league(db, "#P", week, league)
    assert await made(db) == {ELECTRO: (1, 3), TWO: (2, 6), ONE: (1, 3), THREE: (1, 3)}
    assert await made(db, weeks=1) == {THREE: (1, 3)}  # from December 23 on
    assert await made(db, weeks=2) == {TWO: (1, 3), THREE: (1, 3)}


async def test_a_week_nobody_knows_the_league_of_counts_as_the_nearest_known_one(db):
    await attack(db, "2026-12-08")
    assert await made(db) == {None: (1, 3)}  # the league they're in now decides
    await repo.note_league(db, "#P", "2026-12-28", THREE)
    await repo.note_league(db, "#P", "2026-12-14", ONE)  # no attack below it was made there
    assert await made(db) == {THREE: (1, 3)}
    await repo.note_league(db, "#P", "2026-12-14", TWO)
    assert await made(db) == {TWO: (1, 3)}
    looked_up = {"2026-12-21": repo.Week(None, (("2026-12-22", 2, 80),))}  # the same for the game's log
    await repo.save_attacks(db, "#P", looked_up, NOW)
    assert await made(db) == {TWO: (2, 5)}


async def test_the_games_log_fills_the_days_the_bots_own_record_lacks(db):
    friday = datetime(2026, 12, 25, 12, tzinfo=UTC)
    log = (("2026-12-22", 3, 100), ("2026-12-23", 2, 80))
    await repo.save_attacks(db, "#P", {"2026-12-21": repo.Week(TWO, log)}, friday)
    log = (("2026-12-29", 3, 100), ("2026-12-30", 0, 20))
    await repo.save_attacks(db, "#P", {"2026-12-28": repo.Week(THREE, log)}, NOW)
    assert await made(db) == {TWO: (2, 5), THREE: (1, 3)}  # today's isn't counted here either
    assert await made(db, weeks=1) == {TWO: (1, 2), THREE: (1, 3)}
    await attack(db, "2026-12-24", stars=1, destruction=60)
    assert await made(db) == {TWO: (3, 6), THREE: (1, 3)}
    # A day that's in both counts once: as the bot has it, unless it only saw a part of it.
    await attack(db, "2026-12-22", stars=1, destruction=60)
    assert await made(db) == {TWO: (3, 4), THREE: (1, 3)}
    log = tuple(("2026-12-24", 3, 100) for _ in range(2))
    await repo.save_attacks(db, "#P", {"2026-12-21": repo.Week(TWO, log)}, friday)
    assert await made(db) == {TWO: (3, 7), THREE: (1, 3)}


# ------------------------------------------------------------------ past leagues, from the game


async def test_past_leagues_are_looked_up_once(db):
    for day in ("2026-12-08", "2026-12-15", "2026-12-22"):
        await attack(db, day)
    await looked_up(db)
    game = Game(history_page(d07=THREE, d14=TWO, d21=TWO))
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert game.asked == ["/players/#P/leaguehistory"]
    past = {"2026-12-07": THREE, "2026-12-14": TWO, "2026-12-21": TWO}
    assert await leagues(db) == past | {"2026-12-28": None}
    assert await made(db) == {THREE: (1, 3), TWO: (2, 6)}
    later = NOW + timedelta(days=2)
    await looked_up(db, at=later)
    assert await lookup(db, game).fill_gaps(["#P"], 4, later) == 0
    assert len(game.asked) == 1


async def test_nothing_is_asked_when_the_leagues_are_known(db):
    await attack(db, "2026-12-08")
    await repo.note_league(db, "#P", "2026-12-07", TWO)
    await attack(db, "2026-12-15", "legend")  # its league needs no looking up
    await attack(db, "2026-12-29")  # this week's is the one they're in now
    await attack(db, "2026-11-25")  # before the weeks asked for
    await looked_up(db)
    game = Game()
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert game.asked == []
    await lookup(db, game).fill_gaps(["#P"], 6, NOW)
    assert game.asked == ["/players/#P/leaguehistory"]


async def test_a_week_the_game_doesnt_know_is_asked_about_again_the_next_day(db):
    await attack(db, "2026-12-08")
    await looked_up(db, at=NOW + timedelta(days=2))
    game = Game(history_page(d21=TWO))
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert await leagues(db) == {"2026-12-07": None, "2026-12-21": TWO, "2026-12-28": None}
    await lookup(db, game).fill_gaps(["#P"], 4, NOW + timedelta(hours=23))
    assert len(game.asked) == 1
    game.pages = history_page(d07=THREE)
    await lookup(db, game).fill_gaps(["#P"], 4, NOW + timedelta(hours=25))
    assert (await leagues(db))["2026-12-07"] == THREE and len(game.asked) == 2


def test_a_league_below_legend_league_i_wins_where_both_have_the_same_week():
    """Legend League I runs for four weeks: moved up in the middle, both may be dated the season's start."""
    both = past(("2026-11-30", ONE), ("2026-11-30", TWO), ("2026-11-30", ONE))
    assert ranked_lookup.past_leagues(both) == {"2026-11-30": TWO}
    assert ranked_lookup.past_leagues(past(n30=ONE)) == {"2026-11-30": ONE}
    assert ranked_lookup.past_leagues(None) == ranked_lookup.past_leagues({"items": []}) == {}


def test_a_league_added_to_the_game_later_is_skipped():
    answer = past(d07=TWO, d14=TWO)
    answer["items"][0]["leagueTierId"] = 105000099
    assert ranked_lookup.past_leagues(answer) == {"2026-12-14": TWO}


# ------------------------------------------------------------------ attacks, from the game


@pytest.mark.parametrize(
    ("on_record", "looks"),
    [
        ([], 5),
        (["2026-12-24"], 5),  # none since: the bot doesn't follow them any more
        (["2026-12-27"], 5),  # a day later that shows
        (["2026-12-24", "2026-12-29"], 3),  # Wednesday, then from Saturday on
        ([f"2026-12-{day}" for day in range(20, 32)], 2),  # Wednesday, and Monday: a new week
    ],
)
async def test_the_games_log_is_read_daily_or_once_a_week(db, on_record, looks):
    for day in on_record:
        await attack(db, day, "legend")
    game = Game(
        {
            "/players/#P": profile(league=ONE, previous="2026-11-30"),
            **history_page(n30=ONE),
            **log_page("previous", "2026-11-30", ("2026-12-26T10:00:00Z", 3, 100)),
        }
    )
    look = lookup(db, game)
    for days in (0, 1, 2, 3, 5):  # Wednesday to Saturday, and Monday
        if days == 5 and looks == 2:
            await attack(db, "2027-01-02", "legend")
        for weeks in (1, 4, 12):
            assert await look.fill_gaps(["#P"], weeks, NOW + timedelta(days=days)) == 0
    assert game.asked.count("/players/#P") == looks
    assert len(game.asked) == looks + 4  # the last tournament, with its league: this week and the next


@pytest.mark.parametrize("followed", [True, False])
@pytest.mark.parametrize("wrong", ["no log", "an empty log", "a part of it", "an older tournament", "a mix"])
async def test_last_weeks_log_is_asked_for_until_it_is_there(db, wrong, followed):
    """The game may need a while after a week's end, and only names a player's last tournament for a week."""
    if followed:
        for day in ("2026-12-26", "2026-12-27", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"):
            await attack(db, day, stars=1)
    days = [f"2026-12-{day}T10:00:00Z" for day in range(21, 28)]
    right = {
        "/players/#P": profile(previous="2026-12-21"),
        **history_page("#P", ("2026-11-30", TWO), ("2026-12-21", TWO)),
        **log_page("previous", "2026-12-21", *((day, 3, 100) for day in days)),
    }
    last, before = f"/leaguegroup/#Gprevious/{season_id('2026-12-21')}?playerTag=#P", "2026-11-30"
    older = {
        "/players/#P": profile(previous=before),
        **log_page("previous", before, (f"{before}T10:00:00Z", 3, 9)),
    }
    game = Game(
        right
        | {
            "no log": {last: None},
            "an empty log": {last: log_of()},
            "a part of it": {last: log_of((days[0], 3, 100))},
            "an older tournament": older,
            "a mix": older | {"/players/#P": profile(league=ONE, current="2026-12-21"), last: None},
        }[wrong]
    )
    look = lookup(db, game)
    monday = datetime(2026, 12, 28, 6, 5, tzinfo=UTC)
    assert await look.fill_gaps(["#P"], 4, monday) == 0  # the game did answer
    game.pages = right
    for n in range(1, 4):
        game.asked.clear()
        now = monday + timedelta(days=n)
        assert await look.fill_gaps(["#P"], 4, now) == 0
        week = (await repo.load(db, ["#P"]))["#P"]["2026-12-21"]
        assert week.league == TWO and len(week.attacks) == 7
        assert len(game.asked) == (3 if n == 1 else 0 if followed else 1)


async def test_somebody_the_bot_follows_since_this_week_gets_the_rest_from_the_game(db):
    for day in ("2026-12-28", "2026-12-29"):
        await attack(db, day, stars=1, destruction=60)
    this_week = [(f"2026-12-{at}:00:00Z", 1, 60) for at in ("28T08", "28T10", "29T10")]
    before = [(f"2026-12-{day}T10:00:00Z", 3, 100) for day in range(22, 28)]
    game = Game(
        {
            "/players/#P": profile(league=THREE, current="2026-12-28", previous="2026-12-21"),
            **history_page(d21=TWO),
            **log_page("current", "2026-12-28", *this_week),
            **log_page("previous", "2026-12-21", *before),
        }
    )
    look = lookup(db, game)
    assert await look.fill_gaps(["#P"], 4, NOW) == 0
    assert await made(db) == {TWO: (6, 18), THREE: (3, 3)}
    for day in ("2026-12-30", "2026-12-31", "2027-01-01", "2027-01-03"):
        await attack(db, day, stars=2, destruction=80)  # from now on the bot has them itself
    this_week += [(f"2026-12-30T1{n}:00:00Z", 2, 80) for n in range(3)]
    game.pages = {
        "/players/#P": profile(league=THREE, current="2027-01-04", previous="2026-12-28"),
        **history_page(d21=TWO, d28=THREE),
        **log_page("previous", "2026-12-28", *this_week),
    }
    game.asked.clear()
    monday = datetime(2027, 1, 4, 6, 10, tzinfo=UTC)
    assert await look.fill_gaps(["#P"], 4, monday - timedelta(hours=2)) == 0 and game.asked == []
    assert await look.fill_gaps(["#P"], 4, monday) == 0  # once more: they came during the week
    assert await made(db, now=monday) == {TWO: (6, 18), THREE: (9, 15)}
    await attack(db, "2027-01-05")
    assert await look.fill_gaps(["#P"], 4, monday + timedelta(days=1)) == 0  # to be sure it was all there
    game.asked.clear()
    assert await look.fill_gaps(["#P"], 4, monday + timedelta(days=3)) == 0 and game.asked == []


async def test_players_without_attacks_on_record_get_those_of_their_last_tournaments(db):
    game = Game(
        {
            "/players/#P": profile(league=THREE, current="2026-12-28", previous="2026-12-21"),
            **history_page(d21=TWO),
            **log_page(
                "current", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100), ("2026-12-30T10:00:00Z", 0, 9)
            ),
            **log_page(
                "previous", "2026-12-21", ("2026-12-22T10:00:00Z", 2, 80), ("2026-12-28T05:02:00Z", 3, 100)
            ),
        }
    )
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert sorted(game.asked) == sorted(game.pages)
    # The one that ended just after Monday's reset was still made in the week before it.
    assert await made(db) == {TWO: (2, 5), THREE: (1, 3)}

    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW + timedelta(hours=16)) == 0
    assert len(game.asked) == 4  # the same legend day: nothing new to count
    game.asked.clear()
    game.pages |= log_page(
        "current", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100), ("2026-12-30T10:00:00Z", 2, 90)
    )
    tomorrow = NOW + timedelta(days=1)
    assert await lookup(db, game).fill_gaps(["#P"], 4, tomorrow) == 0
    assert game.asked == ["/players/#P", f"/leaguegroup/#Gcurrent/{season_id('2026-12-28')}?playerTag=#P"]
    assert await made(db, now=tomorrow) == {TWO: (2, 5), THREE: (2, 5)}


async def test_a_running_tournament_is_read_once_more_after_its_end(db):
    log = log_page("current", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100))
    game = Game({"/players/#P": profile(current="2026-12-28"), **log})
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    game.pages = {
        "/players/#P": profile(league=TWO, previous="2026-12-28"),
        **log_page(
            "previous", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100), ("2027-01-03T10:00:00Z", 2, 70)
        ),
    }
    after = datetime(2027, 1, 5, 12, tzinfo=UTC)
    assert await lookup(db, game).fill_gaps(["#P"], 4, after) == 0
    assert await made(db, now=after) == {THREE: (2, 5)}  # they moved up since
    game.asked.clear()
    assert await lookup(db, game).fill_gaps(["#P"], 4, after + timedelta(days=1)) == 0
    assert game.asked == ["/players/#P"]


async def test_a_season_in_legend_league_i_is_split_into_its_weeks(db):
    log = log_page(
        "previous", "2026-11-30", ("2026-12-01T10:00:00Z", 3, 100), ("2026-12-15T10:00:00Z", 3, 100),
        ("2026-12-28T04:00:00Z", 2, 90),
    )  # fmt: skip
    game = Game({"/players/#P": profile(league=ONE, previous="2026-11-30"), **history_page(n30=ONE), **log})
    assert await lookup(db, game).fill_gaps(["#P"], 2, NOW) == 0
    assert await made(db) == {ONE: (2, 5)}
    assert await made(db, weeks=5) == {ONE: (3, 8)}


@pytest.fixture(params=["its start", "the Monday they came in"])
def season_of(request):
    """How the game dates a season in Legend League I that somebody came into later isn't known: both ways
    have to give the same."""
    return lambda came_in, began="2026-11-30": began if request.param == "its start" else came_in


@pytest.mark.parametrize("now_in", [ONE, THREE])
async def test_a_season_they_came_into_later_counts_as_legend_league_i(db, season_of, now_in):
    season = season_of("2026-12-14")
    game = Game(
        {
            "/players/#P": profile(league=now_in, previous=season),
            **history_page("#P", ("2026-11-30", TWO), ("2026-12-07", TWO), (season, ONE)),
            **log_page("previous", season, ("2026-12-15T10:00:00Z", 3, 100), ("2026-12-27T10:00:00Z", 2, 80)),
        }
    )
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert await made(db) == {ONE: (2, 5)}


@pytest.mark.parametrize("looked_before", [True, False])
async def test_moving_up_to_legend_league_i_keeps_the_attacks_from_before(db, season_of, looked_before):
    first = [("2026-12-01T10:00:00Z", 3, 100), ("2026-12-04T10:00:00Z", 3, 100)]
    game = Game({"/players/#P": profile(league=TWO, current="2026-11-30")})
    game.pages |= log_page("current", "2026-11-30", *first)
    look = lookup(db, game)
    if looked_before:
        assert await look.fill_gaps(["#P"], 4, datetime(2026, 12, 5, 12, tzinfo=UTC)) == 0
    season = season_of("2026-12-07")
    game.pages = {
        "/players/#P": profile(league=ONE, current=season, previous="2026-11-30"),
        **history_page(n30=TWO),
        **log_page("previous", "2026-11-30", *first, ("2026-12-06T20:00:00Z", 2, 80)),
        **log_page("current", season, ("2026-12-07T10:00:00Z", 1, 60), ("2026-12-08T10:00:00Z", 3, 100)),
    }
    wednesday = datetime(2026, 12, 9, 12, tzinfo=UTC)
    assert await look.fill_gaps(["#P"], 4, wednesday) == 0
    assert await made(db, now=wednesday) == {TWO: (3, 8), ONE: (2, 4)}


async def test_a_running_season_the_bot_never_saw_begin_counts_as_legend_league_i(db):
    """Only its tournaments run longer than a week. The history only has those that ended."""
    game = Game(
        {
            "/players/#P": profile(league=ONE, current="2026-12-28", previous="2026-12-21"),
            **history_page(d21=TWO),
            **log_page("current", "2026-12-28", ("2027-01-01T10:00:00Z", 3, 100)),
            **log_page("previous", "2026-12-21", ("2026-12-22T10:00:00Z", 2, 80)),
        }
    )
    monday = datetime(2027, 1, 4, 6, 3, tzinfo=UTC)
    assert await lookup(db, game).fill_gaps(["#P"], 4, monday) == 0
    assert await made(db, now=monday) == {ONE: (1, 3), TWO: (1, 2)}


async def test_a_promotion_alone_adds_nothing(db):
    """Group #0 is none: there's no log to ask for."""
    moved_up = profile(league=ONE, previous="2026-12-21")
    moved_up |= {"currentLeagueGroupTag": "#0", "currentLeagueSeasonId": season_id("2026-12-28")}
    log = log_page("previous", "2026-12-21", ("2026-12-22T10:00:00Z", 3, 100))
    game = Game({"/players/#P": moved_up, **history_page(d21=TWO), **log})
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert await made(db) == {TWO: (1, 3)} and sorted(game.asked) == sorted(game.pages)


async def test_right_after_a_reset_last_week_keeps_its_league(db):
    """The profile may already show the new league, and still last week's tournament as the running one."""
    log = [("2026-12-22T10:00:00Z", 3, 100)]
    game = Game({"/players/#P": profile(league=THREE, current="2026-12-21")})
    game.pages |= log_page("current", "2026-12-21", *log)
    look, monday = lookup(db, game), datetime(2026, 12, 28, 5, tzinfo=UTC)
    await look.fill_gaps(["#P"], 4, monday - timedelta(hours=12))
    game.pages["/players/#P"] = profile(league=TWO, current="2026-12-21")
    await look.fill_gaps(["#P"], 4, monday + timedelta(minutes=3))
    assert await made(db, now=monday + timedelta(minutes=3)) == {THREE: (1, 3)}


@pytest.mark.parametrize("late", [timedelta(minutes=30), timedelta(hours=3)])
@pytest.mark.parametrize("already", ["everything", "the league"])
async def test_moving_up_right_after_a_reset_leaves_last_weeks_attacks_alone(db, season_of, late, already):
    """They moved up to Legend League I on the season's second Monday. The profile shows that before the
    history has last week's league, and maybe before it shows the new tournament."""
    monday, week, log = datetime(2026, 12, 7, 5, tzinfo=UTC), "2026-11-30", [("2026-12-01T10:00:00Z", 3, 100)]
    before = profile(league=ONE, current=week)
    after = profile(league=ONE, current=season_of("2026-12-07"), previous=week)
    logs = {**log_page("current", week, *log), **log_page("previous", week, *log)}
    look = lookup(db, game := Game())
    for at in (timedelta(minutes=20), timedelta(hours=1, minutes=5), timedelta(days=1, hours=2)):
        now_named = after if already == "everything" or at > timedelta(hours=1) else before
        game.pages = {"/players/#P": now_named, **history_page(**{} if at < late else {"n30": TWO})}
        if now_named is before or season_of("other") != week:
            game.pages |= logs
        else:  # both tournaments have the same date, in different groups
            game.pages |= log_page("previous", week, *log)
        await look.fill_gaps(["#P"], 4, monday + at)
        await look.fill_gaps(["#P"], 4, monday + at + timedelta(minutes=5))
        assert (await leagues(db))[week] == (None if at < late else TWO)
    assert await made(db, now=monday + timedelta(days=2)) == {TWO: (1, 3)}


async def test_a_league_the_history_doesnt_have_yet_isnt_trouble(db):
    game = Game(
        {
            "/players/#P": profile(league=TWO, previous="2026-12-21"),
            **log_page("previous", "2026-12-21", ("2026-12-22T10:00:00Z", 3, 100)),
        }
    )
    look, monday = lookup(db, game), datetime(2026, 12, 28, 6, 5, tzinfo=UTC)
    assert await look.fill_gaps(["#P"], 4, monday) == 0
    assert await made(db) == {TWO: (1, 3)}  # until then the league they're in now decides
    game.asked.clear()
    game.pages |= history_page(d21=THREE)
    assert await look.fill_gaps(["#P"], 4, monday + timedelta(hours=1)) == 0 and game.asked == []
    assert await look.fill_gaps(["#P"], 4, monday + timedelta(days=1)) == 0
    assert await made(db) == {THREE: (1, 3)}


@pytest.mark.parametrize("answer", [None, log_of()])
async def test_an_empty_answer_doesnt_undo_what_was_read(db, answer):
    log = log_page("current", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100))
    game = Game({"/players/#P": profile(current="2026-12-28"), **log})
    look = lookup(db, game)
    await look.fill_gaps(["#P"], 4, NOW)
    for which, now in (("current", NOW + timedelta(days=1)), ("previous", NOW + timedelta(days=6))):
        game.pages = {"/players/#P": profile(**{which: "2026-12-28"})}
        if answer:
            game.pages[f"/leaguegroup/#G{which}/{season_id('2026-12-28')}?playerTag=#P"] = answer
        assert await look.fill_gaps(["#P"], 4, now) == 0
        assert await made(db, now=now) == {THREE: (1, 3)}


async def test_looking_at_a_few_weeks_doesnt_hide_an_older_tournament_from_a_longer_look(db):
    log = log_page("previous", "2026-10-19", ("2026-10-20T10:00:00Z", 3, 100))
    history = history_page("#P", ("2026-10-19", TWO))
    game = Game({"/players/#P": profile(previous="2026-10-19"), **history, **log})
    look = lookup(db, game)
    assert await look.fill_gaps(["#P"], 4, NOW) == await look.fill_gaps(["#P"], 12, NOW) == 0
    assert await made(db) == {} and await made(db, weeks=12) == {TWO: (1, 3)}


@pytest.mark.parametrize("answer", [profile(), profile(previous="2026-08-31"), None])
async def test_who_plays_no_ranked_is_asked_about_once_a_day(db, answer):
    game = Game({"/players/#P": answer} if answer else {})
    look = lookup(db, game)
    assert await look.fill_gaps(["#P"], 4, NOW) == await look.fill_gaps(["#P"], 4, NOW) == 0
    assert game.asked == ["/players/#P"] and await made(db) == {}
    await look.fill_gaps(["#P"], 4, NOW + timedelta(days=1))
    assert game.asked == ["/players/#P"] * 2


# ------------------------------------------------------------------ when the game doesn't answer


async def test_a_game_in_maintenance_changes_nothing_and_isnt_asked_again_right_away(db):
    tags = [f"#P{n}" for n in range(30)]
    for tag in tags[:10]:
        await looked_up(db, tag)
        await attack(db, "2026-12-08", tag=tag)
    saved = await db.fetchall("SELECT * FROM ranked_weeks")
    game = Game(down=True)
    look = lookup(db, game)
    assert await look.fill_gaps(tags, 4, NOW) == 30
    assert len(game.asked) < 10 and await db.fetchall("SELECT * FROM ranked_weeks") == saved
    asked = len(game.asked)
    game.down = False
    assert await look.fill_gaps(tags, 4, NOW + timedelta(seconds=30)) == 30 and len(game.asked) == asked
    assert await look.fill_gaps(tags, 4, NOW + timedelta(minutes=2)) == 0 and len(game.asked) == asked + 30


NOT_AN_ATTACK = battle("2026-12-29T10:00:00Z", 7, 100)


@pytest.mark.parametrize("bad", [coc.GatewayError(504, "late"), {"attackLogs": [NOT_AN_ATTACK]}, "nonsense"])
async def test_one_answer_that_fails_leaves_the_others_and_is_tried_again(db, bad):
    await looked_up(db, "#A")
    await attack(db, "2026-12-08", tag="#A")
    group = f"/leaguegroup/#Gcurrent/{season_id('2026-12-28')}?playerTag=#P"
    game = Game({**history_page("#A", d07=TWO), "/players/#P": profile(current="2026-12-28"), group: bad})
    look = lookup(db, game)
    assert await look.fill_gaps(["#A", "#P"], 4, NOW) == 1
    assert (await leagues(db, "#A"))["2026-12-07"] == TWO and await leagues(db) == {}
    game.pages |= log_page("current", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100))
    assert await look.fill_gaps(["#A", "#P"], 4, NOW + timedelta(minutes=2)) == 0
    assert await made(db) == {THREE: (1, 3)}


async def test_a_player_the_game_fails_for_doesnt_hold_up_the_others(db):
    good = {"#Q": profile("#Q"), "#R": profile("#R")}
    game = Game({f"/players/{tag}": page for tag, page in good.items()} | {"/players/#P": "nonsense"})
    look = lookup(db, game)
    assert await look.fill_gaps(["#P", "#Q"], 4, NOW) == 1
    assert await look.fill_gaps(["#P", "#R"], 4, NOW + timedelta(seconds=30)) == 1
    assert sorted(game.asked) == ["/players/#P", "/players/#Q", "/players/#R"]  # "again in a minute"
    game.asked.clear()
    for minutes in (5, 30):  # ahead of time they aren't asked about every few minutes
        await look.fill_gaps(["#P", "#Q", "#R"], 4, NOW + timedelta(minutes=minutes), limit=25)
    assert game.asked == []
    assert await look.fill_gaps(["#P", "#Q", "#R"], 4, NOW + timedelta(minutes=31)) == 1  # a suggestion does
    await look.fill_gaps(["#P", "#Q", "#R"], 4, NOW + timedelta(minutes=92), limit=25)
    assert game.asked == ["/players/#P"] * 2


def signups(count, bad=(), answer=None):
    """So many new players in a tournament with one attack each; ``bad``: whose profile gives ``answer``."""
    tags, pages = [f"#P{n:02}" for n in range(count)], {}
    for tag in tags:
        pages[f"/players/{tag}"] = profile(tag, current="2026-12-28")
        pages |= log_page("current", "2026-12-28", ("2026-12-29T10:00:00Z", 3, 100), tag=tag)
    return tags, pages | {f"/players/{tag}": answer for tag in bad}


async def test_who_was_read_when_the_time_is_up_stays(db, quick_clock):
    """Many new signups at once: a few at a time are read to their end, not all of them a bit."""
    tags, pages = signups(30)
    game = Game(pages, patience=40)  # answers: two for each player
    look, began = lookup(db, game), quick_clock()
    left = await look.fill_gaps(tags, 4, NOW)
    assert 10 <= left <= 13 and quick_clock() - began < 16
    assert sum([bool(await made(db, tag)) for tag in tags]) == 30 - left
    game.patience = math.inf
    assert await look.fill_gaps(tags, 4, NOW + timedelta(minutes=2)) == 0


@pytest.mark.parametrize("page", ["/players/#P01", "/players/#P01/leaguehistory"])
async def test_a_player_the_game_never_answers_for_doesnt_use_up_the_time(db, quick_clock, page):
    tags, pages = signups(30)
    for tag in tags:
        await attack(db, "2026-12-08", tag=tag)  # from before: its league has to be looked up as well
        pages |= history_page(tag, d07=TWO)
    game = Game(pages | {page: NEVER})
    look, began = lookup(db, game), quick_clock()
    assert await look.fill_gaps(tags, 4, NOW) == 1
    assert quick_clock() - began < 10 and await made(db, "#P02") == {TWO: (1, 3), THREE: (1, 3)}
    assert await look.fill_gaps(tags, 4, NOW + timedelta(minutes=2)) == 1


@pytest.mark.parametrize("count", [3, 8])
async def test_players_the_game_fails_for_come_last_the_next_time(db, count):
    """However many: the others' turn comes."""
    tags, pages = signups(20, [f"#P{n:02}" for n in range(count)], coc.GatewayError(504, "late"))
    look = lookup(db, game := Game(pages))
    first = await look.fill_gaps(tags, 4, NOW)
    assert first == (3 if count == 3 else 20)  # with so many in a row the rest isn't asked about
    assert len(game.asked) <= (3 + 2 * 17 if count == 3 else 12)
    assert await look.fill_gaps(tags, 4, NOW + timedelta(minutes=2)) == count


async def test_with_nothing_to_look_up_nobody_waits(db):
    await looked_up(db)
    look = lookup(db, Game())
    async with look._one_at_a_time:  # another look-up is going on
        assert await asyncio.wait_for(look.fill_gaps(["#P"], 4, NOW), 5) == 0


async def test_a_tournament_the_game_has_no_log_of_isnt_trouble(db):
    refused = coc.InvalidArgument(400, {"reason": "badRequest"})
    group = f"/leaguegroup/#Gcurrent/{season_id('2026-12-28')}?playerTag=#P"
    game = Game({"/players/#P": profile(current="2026-12-28"), group: refused})
    assert await lookup(db, game).fill_gaps(["#P"], 4, NOW) == 0
    assert await made(db) == {}


async def test_no_more_players_at_a_time_than_asked_for(db):
    game = Game()
    look = lookup(db, game)
    await look.fill_gaps(["#A", "#B", "#C"], 4, NOW, limit=2)
    assert sorted(game.asked) == ["/players/#A", "/players/#B"]
    await look.fill_gaps(["#A", "#B", "#C"], 4, NOW, limit=2)
    assert game.asked[2:] == ["/players/#C"]


async def test_old_weeks_are_deleted(db):
    for week in ("2025-06-02", "2026-12-21"):
        await repo.note_league(db, "#P", week, TWO)
    await purge_old_data(db, NOW)
    assert await leagues(db) == {"2026-12-21": TWO}


# ------------------------------------------------------------------ in a suggested lineup


@pytest.mark.parametrize(("weights", "asked"), [({"legend": 5}, 1), ({"cwl": 90, "reliability": 10}, 0)])
async def test_a_suggestion_asks_only_when_ranked_counts(weights, asked):
    calls = []

    class Lookup:
        async def fill_gaps(self, tags, weeks, now):
            calls.append((tags, weeks, now))
            return 1

    assert await views.look_up_ranked(NS(ranked_lookup=Lookup()), ["#P"], 2, weights, NOW) == asked
    assert calls == [(["#P"], 2, NOW)] * asked


async def test_a_suggestion_goes_on_when_looking_up_breaks(caplog):
    class Lookup:
        async def fill_gaps(self, *args):
            raise RuntimeError("broken")

    assert await views.look_up_ranked(NS(ranked_lookup=Lookup()), ["#P"], 4, {"legend": 5}, NOW) == 0
    assert "ranked weeks" in caplog.text


@pytest.mark.parametrize(
    ("unanswered", "for_managers", "shown"), [(5, True, True), (0, True, False), (5, False, False)]
)
def test_managers_see_when_the_game_didnt_answer(unanswered, for_managers, shown):
    embeds = views.render_suggestion_embeds(
        {"name": "January CWL", "clan_tag": "#C"},
        [scored()],
        [],
        size=15,
        substitutes=5,
        setting=weights_mod.preset_setting("legends"),
        counts=(0, 0),
        seasons=[],
        locked_confirmed=0,
        color=None,
        show_scoring=for_managers,
        ranked_unanswered=unanswered,
    )
    note = (
        "The game didn't answer for 5 players, so their Ranked score may lack attacks. "
        "Suggest again in a few minutes."
    )
    assert (note in embeds[0].description) is shown
