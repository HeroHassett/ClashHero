"""Which month's Clan Games every page shows, and how /clangames reads its month option."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from test_capital import interaction

from clashhero.cogs import _live_embeds as L
from clashhero.cogs import clangames
from clashhero.cogs.autoboards import Autoboards, render_body
from clashhero.cogs.clangames import ClanGames
from clashhero.cogs.live import Live, board_options
from clashhero.cogs.summary import Summary
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import clan_games_by_id
from clashhero.utils.style import ICONS

ALICE, BOB, CAROL = "#2PP", "#2QQ", "#2LL"


def at(month: int, day: int, hour: int = 12, minute: int = 0, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch):
    """The time every Clan Games page reads (``clock.now``)."""
    hand = NS(now=at(12, 24))
    for module in ("utils.seasons", "cogs.clangames", "cogs._live_embeds", "cogs.summary"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: hand.now)
    return hand


@pytest.fixture
async def clan(db) -> str:
    """The server's only clan, with three members: Alice played in November and December, Bob only in
    December."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2CC', 'Main', 'x')")
    await db.add_guild_clan(1, "#2CC")
    await added(db, at(11, 1))
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) "
        "VALUES (?, ?, 16, '#2CC', 'x')",
        [(ALICE, "Alice"), (BOB, "Bob"), (CAROL, "Carol")],
    )
    await add_points(db, "2026-11", {ALICE: 2500})
    await add_points(db, "2026-12", {ALICE: 4000, BOB: 1200})
    return "#2CC"


async def added(db, when: datetime) -> None:
    """Pretend that the server added its clan at ``when``."""
    await db.execute("UPDATE guild_clans SET added_at = ?", (f"{when:%Y-%m-%d %H:%M:%S}",))


async def joined(db, when: datetime) -> None:
    """Pretend that the bot saw Alice join the clan at ``when``."""
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES ('#2CC', ?, 'join', ?)",
        (ALICE, when.isoformat()),
    )


async def add_points(db, month: str, points: dict[str, int], clan: str = "#2CC") -> None:
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, ?, ?, 'x')",
        [(month, tag, clan, pts) for tag, pts in points.items()],
    )


async def run_clangames(db, month: str | None = None, *, show_missing: bool = False):
    """The embed /clangames answers with."""
    inter, bot = interaction(db, guild_id=1)
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, month, None, show_missing)
    return inter.response.sent[0]["embed"]


async def live_message(db, options: dict | None = None):
    return await Live(NS(db=db))._render("clan_games", "#2CC", options, 1)


async def summary_page(db, page: str, season: str | None = None):
    pages = Summary(NS(db=db, coc=None))
    return await getattr(pages, f"_page_{page}")(1, ["#2CC"], {"#2CC": "Main"}, season)


async def board(db, now: datetime):
    """A daily Clan Games board as it's posted at ``now``."""
    row = {"id": 1, "guild_id": 1, "board_type": "clan_games", "clans": "", "schedule": "daily"}
    row |= {"hour": 9, "minute": 0, "weekday": None, "interval_min": None}
    return await Autoboards(NS(db=db)).build_embed(row, now, now)


# ------------------------------------------------------------------ the latest Clan Games

NEW_YEAR = [
    (at(12, 31, 23, 50), "December 2026"),
    (at(1, 1, 0, 10, year=2027), "December 2026"),
    (at(1, 22, 7, 59, year=2027), "December 2026"),
    (at(1, 22, 8, year=2027), "January 2027"),
]


@pytest.mark.parametrize(("now", "month"), NEW_YEAR)
async def test_clangames_keeps_a_result_until_the_next_games_start(db, clan, clock, now, month):
    clock.now = now
    e = await run_clangames(db)
    assert e.title.endswith(f"Clan Games · {month}")
    assert ("**5,200** clan points" in e.description) == (month == "December 2026")


@pytest.mark.parametrize(("now", "month"), NEW_YEAR)
async def test_the_live_message_keeps_a_result_and_names_the_month(db, clan, clock, now, month):
    clock.now = now
    e = await live_message(db)
    assert e.title.endswith(f"Clan Games · {month}")
    assert ("**5,200** clan points" in e.description) == (month == "December 2026")


async def test_a_cap_given_between_two_clan_games_is_for_the_next_ones(db, clan, clock):
    clock.now = at(1, 5, year=2027)
    options = board_options(12000)
    december = await live_message(db, options)
    assert december.title.endswith("December 2026") and "Up to **10,000** points" in december.description
    clock.now = at(1, 22, 8, year=2027)
    assert "Up to **12,000** points" in (await live_message(db, options)).description


@pytest.mark.parametrize("display", ["board", "summary", "clangames", "live"])
async def test_every_display_says_how_many_points_count_per_player(db, clan, clock, display):
    """The scorers' points can add up to more than their clan's."""
    if display == "board":
        e = await board(db, clock.now)
    elif display == "summary":
        e = await summary_page(db, "clan_games")
    else:
        e = await (run_clangames(db) if display == "clangames" else live_message(db))
    assert "-# Up to **10,000** points count per player" in e.description.split("\n")


@pytest.mark.parametrize(("now", "month"), NEW_YEAR)
async def test_a_board_keeps_a_result_and_names_the_month(db, clan, clock, now, month):
    clock.now = now
    e = await board(db, now)
    assert e.title.endswith(f"Clan Games · {month}")
    assert ("5,200" in e.description) == (month == "December 2026")


@pytest.mark.parametrize(("now", "month"), NEW_YEAR)
async def test_the_summary_keeps_a_result_until_the_next_games_start(db, clan, clock, now, month):
    clock.now = now
    e = await summary_page(db, "clan_games")
    assert e.title.endswith("Clan Games · Dec 2026" if month == "December 2026" else "Clan Games · Jan 2027")
    assert ("5,200" in e.description) == (month == "December 2026")


def test_the_line_between_two_clan_games_says_when_the_next_ones_start():
    games = clan_games_by_id("2026-12")
    line = L.games_window_line(games, at(1, 1, year=2027))
    assert line == f"Ended {ts(games.end)} · next Clan Games start {ts(at(1, 22, 8, year=2027))}"
    assert L.games_window_line(games, at(12, 24)) == f"Ends {ts(games.end)}"
    assert L.games_window_line(games, at(12, 21)) == f"Starts {ts(games.start)}"


async def test_an_older_months_page_has_no_such_line(db, clan, clock):
    assert "Ended" not in (await run_clangames(db, "November 2026")).description


async def test_tables_that_stay_up_say_when_the_next_games_start_once_theirs_are_over(db, clan, clock):
    following = f"{ICONS['games']} Next Clan Games start Jan 22, 2027"  # a line of its own
    for clock.now, shown in ((at(12, 24), False), (at(12, 29), True)):
        for e in (await board(db, clock.now), await summary_page(db, "clan_games")):
            assert "Dec 22 – Dec 28, 2026" in e.description
            assert (following in e.description.split("\n")) == shown


# ------------------------------------------------------------------ the Clan Games before


@pytest.mark.parametrize("now", [at(12, 24), at(12, 29), at(1, 5, year=2027)])
async def test_the_summary_can_show_the_clan_games_before(db, clan, clock, now):
    clock.now = now
    e = await summary_page(db, "clan_games", "previous")
    assert e.title.endswith("Clan Games · Nov 2026") and "2,500  Alice" in e.description
    assert "Nov 22 – Nov 28, 2026" in e.description
    assert "Next Clan Games" not in e.description  # those have been and gone, or are on
    assert (await summary_page(db, "clan_games", "current")).title.endswith("Clan Games · Dec 2026")


async def test_clan_games_that_are_over_without_points_arent_called_open(db, clan, clock):
    await db.execute("DELETE FROM clan_games_points")
    for clock.now, season, said in (
        (at(12, 24), None, "No Clan Games points yet."),
        (at(12, 29), None, "ClashHero has no points recorded for December 2026."),
        (at(12, 24), "previous", "ClashHero has no points recorded for November 2026."),
    ):
        assert (await summary_page(db, "clan_games", season)).description.splitlines()[0] == said


def test_the_summary_and_the_export_offer_the_same_clan_games():
    from clashhero.cogs.export import Exports

    offered = [
        [(choice.name, choice.value) for choice in command.get_parameter("games").choices]
        for command in (Summary.clan_games_summary, Exports.cmd_clangames)
    ]
    assert (
        offered[0]
        == offered[1]
        == [
            ("Latest Clan Games", "current"),
            ("The Clan Games before", "previous"),
        ]
    )


# ------------------------------------------------------------------ /summary best


@pytest.mark.parametrize(
    ("now", "season", "month"),
    [
        (at(12, 24), "previous", "Nov"),
        (at(12, 24), None, "Dec"),
        (at(12, 10), None, "Nov"),
        (at(12, 29), "previous", "Dec"),
        (at(12, 29), None, "Dec"),
        (at(1, 2, year=2027), "previous", "Dec"),
        (at(1, 2, year=2027), None, "Dec"),
    ],
)
async def test_the_best_of_a_season_are_from_its_latest_clan_games(db, clan, clock, now, season, month):
    clock.now = now
    field = (await summary_page(db, "best", season)).fields[-1]
    assert field.name.endswith(f"Clan Games ({month})")
    assert field.value.split("\n")[0] == ("`2,500` Alice" if month == "Nov" else "`4,000` Alice")


# ------------------------------------------------------------------ the month option


@pytest.mark.parametrize("typed", ["2026-12", "December 2026", "dec 2026", "2026-12-22"])
async def test_a_month_can_be_typed_by_name_or_number(db, clan, clock, typed):
    clock.now = at(1, 2, year=2027)
    e = await run_clangames(db, typed)
    assert e.title.endswith("Clan Games · December 2026") and "**5,200** clan points" in e.description


@pytest.mark.parametrize("typed", ["2026-13", "2026-00", "nope", "December"])
async def test_something_that_isnt_a_month_is_refused_with_an_example(db, clan, clock, typed):
    with pytest.raises(ResolveError, match=r"^Pick a month like `December 2026`\.$"):
        await run_clangames(db, typed)


@pytest.mark.parametrize("typed", ["2027-02", "2027-05", "May 2030"])
async def test_months_further_ahead_than_the_next_clan_games_are_refused(db, clan, clock, typed):
    with pytest.raises(ResolveError, match="haven't been played yet"):
        await run_clangames(db, typed)


@pytest.mark.parametrize("now", [at(12, 24), at(1, 2, year=2027), at(1, 22, 7, year=2027)])
async def test_the_next_clan_games_can_be_opened(db, clan, clock, now):
    clock.now = now
    e = await run_clangames(db, "January 2027", show_missing=True)
    assert e.title.endswith("Clan Games · January 2027")
    assert e.description == f"Starts {ts(at(1, 22, 8, year=2027))}"  # no points, no tier, nobody missing
    assert not e.fields and not e.footer.text


async def test_the_months_with_points_are_suggested_by_name(db, clan, clock):
    inter, _ = interaction(db, guild_id=1)
    inter.namespace = NS(clan=None)
    choices = await clangames.month_autocomplete(inter, "")
    assert [(c.name, c.value) for c in choices] == [
        ("December 2026", "2026-12"),
        ("November 2026", "2026-11"),
    ]
    assert [c.value for c in await clangames.month_autocomplete(inter, "nov")] == ["2026-11"]
    assert [c.value for c in await clangames.month_autocomplete(inter, "2026-12")] == ["2026-12"]


async def test_the_suggested_months_are_the_picked_clans(db, clan, clock):
    await db.add_guild_clan(1, "#2VV")
    await add_points(db, "2026-10", {"#2UU": 900}, clan="#2VV")
    inter, _ = interaction(db, guild_id=1)
    inter.namespace = NS(clan="#2VV")
    assert [c.value for c in await clangames.month_autocomplete(inter, "")] == ["2026-10"]
    inter.namespace = NS(clan=None)  # none picked: every clan of the server
    assert [c.value for c in await clangames.month_autocomplete(inter, "")] == [
        "2026-12",
        "2026-11",
        "2026-10",
    ]


async def test_the_command_offers_the_months():
    month = next(p for p in ClanGames.clangames.parameters if p.name == "month")
    assert month.autocomplete


async def moved(db, player: str, kind: str, when: datetime) -> None:
    """The bot saw the player join or leave the clan at ``when``."""
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES ('#2CC', ?, ?, ?)",
        (player, kind, when.isoformat()),
    )
    now_in = "#2CC" if kind == "join" else None
    await db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = ?", (now_in, player))


async def test_missing_from_finished_games_is_who_was_in_the_clan_at_their_end(db, clan, clock):
    """Bob only joined after the games of November, and Dan has left since."""
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#2GG', 'Dan', 'x')")
    await moved(db, BOB, "join", at(12, 2))
    await moved(db, "#2GG", "leave", at(12, 3))
    [field] = (await run_clangames(db, "2026-11", show_missing=True)).fields
    assert field.name == "▼ No points recorded (2)" and field.value == "Carol, Dan"


async def test_points_for_another_clan_go_by_who_was_in_the_clan_at_the_end_too(db, clan, clock):
    """Bob played for the clan he was in before."""
    await add_points(db, "2026-11", {BOB: 700, CAROL: 900}, clan="#2VV")
    await moved(db, BOB, "join", at(12, 2))
    [field] = (await run_clangames(db, "2026-11", show_missing=True)).fields[1:]
    assert field.name == "Points for another clan (1)" and field.value == "Carol (900)"


async def test_missing_members_while_the_games_run_can_still_score(db, clan, clock):
    [field] = (await run_clangames(db, "2026-12", show_missing=True)).fields
    assert field.name == "▼ No points yet (1)" and field.value == "Carol"


async def test_members_whose_points_arent_the_clans_are_listed_too(db, clan, clock):
    """The game counts a player's points for one clan only: Dan's and Eve's are another clan's, and for
    which clan Fay scored isn't known. None of them is on the leaderboard."""
    dan, eve, fay = "#2GG", "#2RR", "#2JJ"
    await db.executemany(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, '#2CC', 'x')",
        [(dan, "Dan"), (eve, "E_ve"), (fay, "Fay")],
    )
    await add_points(db, "2026-12", {dan: 850, eve: 1500}, clan="#2VV")
    await add_points(db, "2026-12", {fay: 300}, clan="")
    e = await run_clangames(db, "2026-12", show_missing=True)
    assert "Dan" not in e.description and "Fay" not in e.description
    assert [(f.name, f.value) for f in e.fields] == [
        ("▼ No points yet (1)", "Carol"),
        ("Points for another clan (2)", "E\\_ve (1,500), Dan (850)"),
        ("Points, clan not known (1)", "Fay (300)"),
    ]


# ------------------------------------------------------------------ Clan Games without points


async def test_a_month_from_before_the_clan_was_added_shows_no_tier_or_bar(db, clan, clock):
    e = await run_clangames(db, "January 2025", show_missing=True)
    assert e.title.endswith("Clan Games · January 2025")
    assert e.description.split("\n") == [
        "ClashHero has no points recorded for January 2025.",
        f"-# ClashHero started tracking this clan on {ts(at(11, 1), 'D')}, after these games.",
    ]
    assert not e.fields  # it would list everybody


async def test_the_latest_games_say_when_nobodys_points_were_recorded(db, clan, clock):
    await db.execute("DELETE FROM clan_games_points")
    clock.now = at(12, 29)
    for e in (await run_clangames(db), await live_message(db)):
        assert e.description.split("\n") == [
            "ClashHero has no points recorded for December 2026.",
            L.games_window_line(clan_games_by_id("2026-12"), clock.now),
        ]


async def test_games_that_can_still_bring_points_say_yet(db, clan, clock):
    clock.now = at(1, 22, 8, 10, year=2027)
    for e in (await run_clangames(db), await live_message(db)):
        assert "**0** clan points" in e.description and "took part" not in e.description
        assert e.description.endswith("\n\nNo points recorded yet.")


async def test_the_live_message_of_games_to_come_only_says_when_they_start(clock):
    games = clan_games_by_id("2027-01")
    assert L.clan_games_embed("Main", [], games).description == f"Starts {ts(games.start)}"


# ------------------------------------------------------------------ who took part


def scores(*points: int) -> list[dict]:
    return [{"player_tag": f"#P{n}", "name": f"Player {n}", "points": p} for n, p in enumerate(points)]


@pytest.mark.parametrize(
    ("points", "line"),
    [
        ((3999,), "**1** player took part"),
        ((4000,), "**1** player took part · ✅ **1** reached **4,000**"),
        ((9000, 4000, 150), "**3** players took part · ✅ **2** reached **4,000**"),
    ],
)
def test_the_check_mark_is_explained_once_somebody_has_it(clock, points, line):
    e = L.clan_games_embed("Main", scores(*points), clan_games_by_id("2026-12"))
    assert e.description.split("\n")[2] == line


def test_the_tier_and_the_bar_go_once_every_tier_is_unlocked(clock):
    games = clan_games_by_id("2026-12")
    almost = L.clan_games_embed("Main", scores(*[10_000] * 4, 9_850), games).description.split("\n")
    assert almost[:2] == ["**49,850** clan points · tier **5**/6", "▰▰▰▰▰▰▰▰▰▰▰▱ **150** to tier 6"]
    done = L.clan_games_embed("Main", scores(*[10_000] * 5), games).description.split("\n")
    assert done[:2] == ["**50,000** clan points", "▲ All 6 reward tiers unlocked"]


async def test_a_player_who_has_left_since_is_marked(db, clan, clock):
    await moved(db, ALICE, "leave", at(12, 23))
    for e in (await run_clangames(db), await live_message(db)):
        assert "1   4,000  Alice* ✅\n2   1,200  Bob\n```\n-# \\* = has left the clan since" in e.description
        assert "**5,200** clan points" in e.description  # the points still count
    await moved(db, ALICE, "join", at(12, 24))
    for e in (await run_clangames(db), await live_message(db)):
        assert "*" not in e.description.split("```")[1] and "has left" not in e.description


async def test_players_who_share_a_name_show_their_tags(db, clan, clock):
    await db.execute("UPDATE players SET name = 'Alice'")
    e = await run_clangames(db, show_missing=True)
    assert "Alice #2PP ✅\n" in e.description and "Alice #2QQ\n" in e.description
    assert e.fields[0].value == "Alice (#2LL)"


# ------------------------------------------------------------------ a clan added after the games began


async def test_a_clan_added_during_the_games_says_since_when_it_counts(db, clan, clock):
    late = at(12, 22, 17)
    await added(db, late)
    line = f"-# Counted since {ts(late, 'f')}, when ClashHero started tracking this clan."
    for clock.now in (at(12, 24), at(12, 29)):
        for e in (await run_clangames(db), await live_message(db)):
            assert line in e.description.split("\n")


async def test_a_clan_added_before_the_games_says_nothing(db, clan, clock):
    await added(db, at(12, 22, 8))
    for e in (await run_clangames(db), await live_message(db)):
        assert "tracking" not in e.description


async def test_games_from_before_a_clan_was_added_say_so(db, clan, clock):
    late = at(1, 5, year=2027)
    await added(db, late)
    clock.now = at(1, 6, year=2027)
    line = f"-# ClashHero started tracking this clan on {ts(late, 'D')}, after these games."
    for e in (await run_clangames(db), await live_message(db), await run_clangames(db, "November 2026")):
        assert line in e.description.split("\n")
    assert "tracking" not in (await run_clangames(db, "January 2027")).description


async def test_a_few_known_points_are_no_result(db, clan, clock):
    """The clan was added after the games: what its players of today had scored says nothing about it."""
    late = at(1, 5, year=2027)
    await added(db, late)
    clock.now = at(1, 6, year=2027)
    december = L.games_window_line(clan_games_by_id("2026-12"), clock.now)
    small = f"-# ClashHero started tracking this clan on {ts(late, 'D')}, after these games."
    known = "Only the points of **2** players are known.\n✅ **1** reached **4,000**"
    table = "```\n#  POINTS  NAME\n1   4,000  Alice ✅\n2   1,200  Bob\n```"
    for e in (await run_clangames(db, show_missing=True), await live_message(db)):
        assert e.description == f"{known}\n{december}\n{small}\n{table}" and not e.fields
    november = (await run_clangames(db, "November 2026")).description
    assert november.startswith(f"Only the points of **1** player are known.\n{small}\n```")


async def clans_compared(db, display: str, now: datetime, names: dict[str, str]) -> str:
    """The text of the scheduled board or of /summary clan-games about these clans (names by tag)."""
    if display == "board":
        return await render_body(db, "clan_games", list(names), names, now)
    return (await Summary(NS(db=db, coc=None))._page_clan_games(1, list(names), names, None)).description


@pytest.mark.parametrize("display", ["board", "summary"])
async def test_a_clan_added_after_the_games_has_no_result_beside_the_others(db, clan, clock, display):
    """Uma's points are known, but not those of the others in her clan."""
    await db.add_guild_clan(1, "#2VV")
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#2UU', 'Uma', '#2VV', 'x')"
    )
    await add_points(db, "2026-12", {"#2UU": 9000}, clan="#2VV")
    clock.now = late = at(1, 6, year=2027)
    await db.execute("UPDATE guild_clans SET added_at = '2027-01-06 12:00:00' WHERE clan_tag = '#2VV'")
    text = await clans_compared(db, display, clock.now, {"#2VV": "Other", "#2CC": "Main"})
    clans, players = text.split("```")[1::2]
    assert clans == "\nPOINTS TIER 4K+ CLAN\n 5,200  1/6   1 Main\n     —    —   — Other\n"
    assert players == "\n#  POINTS  NAME\n1   4,000  Alice\n2   1,200  Bob\n"
    assert f"-# ClashHero started tracking Other on {ts(late, 'D')}, after these games.\n" in text
    if display == "summary":
        assert text.startswith("**2** players took part · **1** reached **4,000**\n")


@pytest.mark.parametrize("display", ["board", "summary"])
async def test_without_a_followed_clan_the_games_have_no_result(db, clan, clock, display):
    clock.now = late = at(1, 6, year=2027)
    await added(db, late)
    small = f"-# ClashHero started tracking this clan on {ts(late, 'D')}, after these games."
    text = await clans_compared(db, display, clock.now, {"#2CC": "Main"})
    lines = text.split("\n")
    assert "Only the points of **2** players are known." in lines and small in lines
    assert "```" not in text and "Top scorers" not in text and "points count per player" not in text
    await db.execute("DELETE FROM clan_games_points WHERE games_id = '2026-12'")
    lines = (await clans_compared(db, display, clock.now, {"#2CC": "Main"})).split("\n")
    assert "ClashHero has no points recorded for December 2026." in lines and small in lines


async def test_the_best_of_a_season_leave_out_clans_added_after_its_games(db, clan, clock):
    """The same players' points aren't on /clangames either."""
    clock.now = at(1, 6, year=2027)
    assert (await summary_page(db, "best", "previous")).fields[-1].name.endswith("Clan Games (Dec)")
    await added(db, at(1, 5, year=2027))
    e = await summary_page(db, "best", "previous")
    assert not any("Clan Games" in f.name for f in e.fields)
    assert "started tracking" in e.description


async def test_a_clan_that_was_removed_and_added_again_was_counted_before(db, clan, clock):
    await joined(db, at(12, 3))
    await db.remove_guild_clan(1, clan)
    await db.add_guild_clan(1, clan)
    await added(db, at(12, 24, 5))
    for e in (await run_clangames(db), await live_message(db)):
        assert "tracking" not in e.description  # the points from before December 24 are in its total


async def test_a_clan_that_was_away_when_the_games_began_isnt_counted_from_the_start(db, clan, clock):
    await joined(db, at(11, 3))
    back = at(12, 23)
    await added(db, back)
    line = f"-# Counted since {ts(back, 'f')}, when ClashHero started tracking this clan."
    for e in (await run_clangames(db), await live_message(db)):
        assert line in e.description.split("\n")
