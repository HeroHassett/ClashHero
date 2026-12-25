"""The Legends tables on a phone: 33 letters fit beside each other on one that's 375 points wide, and a
longer row goes on in a second one, under the wrong heads. What has no room beside a player's numbers
stands above them, or on another page."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from test_final_standings import clan, family_page, member  # noqa: F401
from test_name_last_tables import code_blocks

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.repos.legends import BoardEntry, DayStats, Hit, SeasonDay, SeasonSummary, Standing, WeekDay
from clashhero.utils.fmt import display_width
from clashhero.utils.seasons import season_by_id

LONG = "Sir Lancelot 15"  # as long as the game allows
WIDE = "✨Sir Lancelot✨✨"  # just as long, and 18 columns wide: the most that any table leaves whole
DAYS = [f"2026-11-{day}" for day in range(23, 30)]  # Monday to Sunday
ESTIMATE = Hit("defense", -40, autofill=True, estimated=True)


def fought(attacks=(), defenses=(), **kw) -> DayStats:
    return DayStats("#A", list(attacks), list(defenses), **kw)


UNKNOWN = DayStats("#A", tracked=False)


def week(*days: tuple[int | None, int | None, DayStats], **kw) -> str:
    """The text of /legends week with a (start, end, battles) for each day from Monday on."""
    kw = dict(name="Alice", tag="#A", league="Legend League I", week_id=DAYS[0], weekly_cap=None) | kw
    of_day = [WeekDay(day, *values) for day, values in zip(DAYS, days, strict=False)]
    return E.week_embed(days=of_day, **kw).description


def week_rows(embed) -> dict[str, list[str]]:
    """The table of /legends week by day: start, end, attacks, defenses and net. A day starts where the line
    above it ends, unless that line says otherwise; a day without any numbers has no start either."""
    [lines] = code_blocks(embed.description)
    start, days = "—", {}
    for line in lines[1:]:
        month, *cells = line.split()
        if month == "Start":
            [start] = cells
            continue
        day, *cells = cells
        days[f"{month} {day}"] = [start if set(cells) != {"—"} else "—", *cells]
        start = cells[0].rstrip("*")
    return days


def week_totals(embed) -> list[str]:
    """The lines under that table."""
    return embed.description.split("```")[-1].split("\n")[1:]


# ------------------------------------------------------------------ /legends week


def test_a_day_of_the_week_is_one_row():
    text = week(
        (5211, 5261, fought([34] * 8, [-28] * 7 + [-26])),
        (5261, 5249, fought([32] * 7 + [29], [-33] * 7 + [-34])),
    )
    assert code_blocks(text) == [
        [
            "DAY     END   ATK    DEF    NET",
            "Start   5211",
            "Nov 23  5261  +272⁸  -222⁸  +50",
            "Nov 24  5249  +253⁸  -265⁸  -12",
        ]
    ]


def test_a_day_that_starts_somewhere_else_says_so():
    """The weekly reset, or battles from before a player was followed."""
    [lines] = code_blocks(week((4950, 4990, fought([40])), (5000, 5040, fought([40]))))
    assert [line.split()[:3] for line in lines[1:]] == [
        ["Start", "4950"],
        ["Nov", "23", "4990"],
        ["Start", "5000"],
        ["Nov", "24", "5040"],
    ]


@pytest.mark.parametrize(
    ("monday_end", "starts"),
    [
        (5040, ["Start   5000", "Start      —"]),  # nobody knows how it went on from 5040
        (None, ["Start   5000"]),  # the dash above says it
    ],
)
def test_a_start_nobody_knows(monday_end, starts):
    [lines] = code_blocks(week((5000, monday_end, fought([40])), (None, 5100, fought([40]))))
    assert [line for line in lines if line.startswith("Start")] == starts


def test_the_first_start_nobody_knows():
    """Else it could be read from the end and the net, and battles may be missing."""
    [lines] = code_blocks(week((None, 5040, fought([40]))))
    assert lines[1:] == ["Start      —", "Nov 23  5040  +40¹  -0⁰  +40"]


def test_days_nobody_recorded_and_days_to_come_have_no_start():
    [lines] = code_blocks(week((None, None, UNKNOWN), (5000, 5040, fought([40])), (None, None, UNKNOWN)))
    assert [" ".join(line.split()) for line in lines[1:]] == [
        "Nov 23 — — — —",
        "Start 5000",
        "Nov 24 5040 +40¹ -0⁰ +40",
        "Nov 25 — — — —",
    ]


def test_a_mark_moves_no_number_out_of_line():
    """ "*" for a day recorded only in part, "~" for what isn't certain."""
    guess = fought([40] * 8, [-40] * 8, defense_hits=[ESTIMATE] * 8)
    [lines] = code_blocks(week((5000, 5010, fought([40])), (5010, 5300, guess), cut_short={DAYS[1]}))
    assert lines == [
        "DAY     END    ATK    DEF     NET",
        "Start   5000",
        "Nov 23  5010    +40¹     -0⁰  +40",
        "Nov 24  5300*  +320⁸  ~-320⁸   ~0",
    ]


def test_ten_battles_a_day_move_no_number_out_of_line():
    """Below Legend League I somebody can play a week's attacks on one day."""
    text = week((0, 400, fought([40] * 10, weekly=True)), (400, 440, fought([40], weekly=True)))
    assert code_blocks(text)[0][2:] == [
        "Nov 23  400  +400¹⁰  +0⁰  +400",
        "Nov 24  440   +40¹   +0⁰   +40",
    ]


# ------------------------------------------------------------------ leaderboards


def entry(name, trophies, attacks=(), defenses=(), league="Legend League I") -> BoardEntry:
    stats = fought(attacks, defenses, weekly=league != "Legend League I")
    return BoardEntry(f"#{name}", name, 17, trophies, stats, league)


def board(*entries: BoardEntry) -> str:
    return E.board_embed(title="Legends today", entries=entries).description


def test_a_board_has_today_beside_the_trophies_and_the_battles_together():
    text = board(
        entry("Alice", 5320, [40] * 8, [-20] * 8),
        entry("Bob", 5100, [40]),
        entry("Carol", 640, [40] * 16, [12] * 4, league="Legend League II"),
    )
    assert code_blocks(text) == [
        ["# CUPS TODAY A/D  NAME", "1 5320  +160  8/8 Alice", "2 5100   +40  1/0 Bob"],
        ["3  640  +688 16/4 Carol"],  # a box for each league, the columns in line over both
    ]


def test_a_board_has_dashes_where_battles_arent_recorded():
    """Below Dragon League 28. It said "0" and "0/0" there, after a day full of attacks as well."""
    text = board(
        entry("Alice", 640, league="Dragon League 28"),
        entry("Bob", 713, league="Titan League 27"),
        entry("Carol", 553, [40], league="Titan League 27"),
    )
    assert code_blocks(text) == [
        ["# CUPS TODAY A/D NAME", "1  640     0 0/0 Alice"],
        ["2  713     —   — Bob", "3  553   +40 1/0 Carol"],
    ]


def test_a_board_that_is_too_long_counts_who_is_left_out():
    text = board(*[entry("Alice", 5500, [40] * 8, [-16] * 8)] * 300)
    shown = text.count("Alice")
    assert 100 < shown < 300 and len(text) <= E.TABLE_LIMIT
    assert text.endswith(f"\n```\n… and {300 - shown} more")


async def test_the_leaderboard_has_all_players(clan):  # noqa: F811
    """It stopped at 50 without saying so."""
    for i in range(60):
        await member(clan, f"#P{i}", f"Player {i}", {})
    text = (await family_page(clan, season=None)).description
    assert all(f" Player {i}\n" in text for i in range(60)) and text.endswith("```")


def test_the_final_standings_are_one_row_each():
    standings = [Standing("Alice", 5611, 5640, 28), Standing("Carol", None, 5700, 9)]
    e = E.standings_embed(season=season_by_id("2026-11-30"), standings=standings, official=True)
    assert code_blocks(e.description) == [
        ["# CUPS PEAK DAYS NAME", "1 5611 5640   28 Alice", "—    — 5700    9 Carol"]
    ]


def test_the_lines_around_the_standings_take_their_room_from_the_table():
    """Discord allows 4,096 characters for all of it."""
    standings = [Standing(LONG, 5611, 5640, 28)] * 300
    kw = dict(season=season_by_id("2026-11-30"), standings=standings)
    for official in (True, False):
        text = E.standings_embed(official=official, **kw).description
        assert len(text) <= E.TABLE_LIMIT and text.endswith(" more")
    kw["standings"] = [Standing(LONG, 5611, 5640, 28, gone=True)] * 300
    text = E.standings_embed(official=False, **kw).description
    assert len(text) <= E.TABLE_LIMIT and text.endswith(" more\n-# \\* = not in the clan now")


# ------------------------------------------------------------------ a clan's daily post


def of_day(name, start, end, offense, defense, league="Legend League I") -> dict:
    row = dict(player_tag="#A", name=name, start=start, end=end, offense=offense, defense=defense)
    return row | dict(net=offense + defense, league=league, weekly=league != "Legend League I")


def daily_post(*rows: dict) -> str:
    return E.clan_day_embed(clan_name="Clan", clan_tag="#C", day=DAYS[0], rows=rows).description


def test_the_daily_post_has_what_the_day_brought_beside_the_name():
    text = daily_post(
        of_day("Alice", 5414, 5410, 308, -312),
        of_day("Bob", 5000, 5000, 0, 0),
        of_day("Carol", 12, 700, 528, 160, league="Legend League II"),
    )
    assert code_blocks(text) == [
        ["END  OFF DEF  NET  NAME", "5410 308 -312   -4 Alice", "5000   0   -0    0 Bob"],
        [" 700 528 +160 +688 Carol"],
    ]


def test_a_mark_in_the_daily_post_moves_no_number_out_of_line():
    [lines] = code_blocks(
        daily_post(
            of_day("Alice", 5000, 5040, 40, 0),
            of_day("Bob", 5000, 5020, 40, 0),
            of_day("Carol", 9, None, 0, 0),
        )
    )
    assert lines[1:] == ["5040   40  -0 +40 Alice", "5020*  40  -0 +40 Bob", "   —    0  -0   0 Carol"]


def test_names_of_fourteen_letters_stay_whole_in_the_daily_post():
    """A fifteenth only fits when nobody has a three-digit net: with it a row had 34 letters."""
    long, longer = "Fourteen chars", LONG
    assert long in daily_post(of_day(long, 5000, 5119, 320, -201))
    assert longer in daily_post(of_day(longer, 5000, 5099, 300, -201))


# ------------------------------------------------------------------ /legends history


def season(first_day, final, peak, days, attacks, official=True) -> dict:
    row = dict(season_id=first_day, final_trophies=final, official=official)
    return row | dict(peak_trophies=peak, days=days, attacks=attacks)


def history(*seasons: dict) -> str:
    e = E.history_embed(name="Alice", tag="#A", seasons=seasons, best_trophies=None, names=[])
    return e.description


def test_a_season_is_one_row_below_the_year_it_ended_in():
    text = history(
        season("2026-12-28", 5344, 5402, 27, 210),
        season("2026-11-30", 5110, 5210, 28, 224, official=False),
        season("2026-11-02", None, None, 1, 0, official=False),
    )
    assert code_blocks(text) == [
        [
            "SEASON        FINAL PEAK DAYS ATK",
            "2027",
            "Dec 28–Jan 25  5344 5402   27 210",
            "2026",
            "Nov 30–Dec 28 ~5110 5210   28 224",
            "Nov 2–Nov 30      —    —    1   0",
        ]
    ]


# ------------------------------------------------------------------ /top players and /top clans


def ranked(rank, name, trophies=6000, clan_name=None, tag="#A") -> NS:
    return NS(tag=tag, rank=rank, name=name, trophies=trophies, clan=clan_name and NS(name=clan_name))


def top_players(*players: NS, **kw) -> str:
    e = E.top_players_embed(title="t", players=players, page=0, pages=1, highlight={"#2"}, **kw)
    return e.description


def top_clans(*clans: NS) -> str:
    return E.top_clans_embed(title="t", clans=clans, page=0, pages=1, highlight={"#2"}).description


def test_the_top_players_have_their_trophies_and_name():
    text = top_players(ranked(1, "Alice", clan_name="Fifteen Letters"), ranked(2, "Bob", 5990, tag="#2"))
    assert code_blocks(text) == [["#   CUPS  NAME", " 1  6000  Alice", "★2  5990  Bob"]]


def test_with_their_clans_the_trophies_make_room():
    players = ranked(1, "Alice", clan_name="Fifteen Letters"), ranked(2, "Bob", tag="#2")
    assert code_blocks(top_players(*players, show_clans=True)) == [
        ["#  NAME · CLAN", " 1 Alice · Fifteen Letters", "★2 Bob"]
    ]


async def test_the_clans_are_an_option_of_the_command(db):
    api = NS(get_location_players=AsyncMock(return_value=[ranked(1, "Alice", clan_name="Home")]))
    bot = NS(db=db, coc=api)
    interaction = NS(client=bot, guild_id=None, user=NS(id=1), response=AsyncMock(), followup=AsyncMock())
    legends = cog.Legends(bot)
    for options, row in (({}, "1  6000  Alice"), ({"show_clans": True}, "1 Alice · Home")):
        await cog.Legends.top_players.callback(legends, interaction, None, **options)
        embed = interaction.followup.send.await_args.kwargs["embed"]
        assert code_blocks(embed.description)[0][1] == row


def test_a_clan_gets_what_the_name_leaves():
    text = top_players(ranked(200, LONG, clan_name="Fifteen Letters"), show_clans=True)
    assert code_blocks(text)[0][1] == "200 Sir Lancelot 15 · Fifteen Le…"


@pytest.mark.parametrize(
    ("clan_name", "row"), [("Fifteen Letters", f"200 {WIDE} · Fifteen…"), (None, f"200 {WIDE}")]
)
def test_with_their_clans_names_with_emoji_stay_whole(clan_name, row):
    """They were cut after 15 columns, also where no clan needed the room."""
    [[_, shown]] = code_blocks(top_players(ranked(200, WIDE, clan_name=clan_name), show_clans=True))
    assert shown == row and display_width(row) <= SMALL_PHONE_WIDTH


# ------------------------------------------------------------------ no row is wider than a phone

WIDEST = {
    "a week": lambda: week(
        *[(5000 + i, 5491, fought([40] * 8, [-20] * 8, defense_hits=[ESTIMATE] * 8)) for i in range(7)],
        cut_short=set(DAYS),
    ),
    "a week below Legend League I": lambda: week(
        (0, 1200, fought([40] * 30, weekly=True)),
        (1200, 2160, fought([], [40] * 24, weekly=True)),
        league="Legend League II",
        cut_short=set(DAYS),
    ),
    "the days of a season": lambda: (
        E.season_embed(
            name="Alice",
            tag="#A",
            season_id="2026-11-30",
            summary=SeasonSummary([SeasonDay(DAYS[0], 0, 2160, fought([40] * 30, [40] * 24, weekly=True))]),
        ).description
    ),
    "seasons": lambda: history(season("2026-11-30", 5110, 5210, 28, 224, official=False)),
    "a board": lambda: board(*[entry(LONG, 5500, [40] * 8, [-16] * 8)] * 99),
    "a board below Legend League I": lambda: board(
        *[entry(LONG, 2160, [40] * 30, [40] * 24, league="Legend II")] * 99
    ),
    "final standings": lambda: (
        E.standings_embed(
            season=season_by_id("2026-11-30"), standings=[Standing(LONG, 5611, 5640, 28)] * 99, official=True
        ).description
    ),
    "final standings with a star": lambda: (
        E.standings_embed(
            season=season_by_id("2026-11-30"),
            standings=[Standing(LONG, 5611, 5640, 28, gone=True)] * 99,
            official=False,
        ).description
    ),
    "the top players": lambda: top_players(ranked(200, LONG, tag="#2")),
    "the top players with their clans": lambda: top_players(
        ranked(200, LONG, 6000, LONG, "#2"), show_clans=True
    ),
    "the top clans": lambda: top_clans(NS(tag="#2", rank=200, name=LONG, points=112345, member_count=50)),
    "a daily post": lambda: daily_post(*[of_day(LONG, 5000, 5350, 320, -201)] * 50),
    "a daily post below Legend League I": lambda: daily_post(
        *[of_day(LONG, 0, 2170, 1200, 960, league="Legend II")] * 50
    ),
}


@pytest.mark.parametrize("table", WIDEST)
def test_no_row_is_wider_than_a_small_phone(table):
    longest = max((line for block in code_blocks(WIDEST[table]()) for line in block), key=display_width)
    assert display_width(longest) <= SMALL_PHONE_WIDTH, longest


@pytest.mark.parametrize(
    "table",
    ["a board", "final standings", "the top players", "the top players with their clans", "the top clans"],
)
def test_the_longest_names_stay_whole(table):
    [[_, *rows]] = code_blocks(WIDEST[table]())
    assert all(LONG in row for row in rows)
