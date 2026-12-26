"""Lists that rank players by trophies follow the game: the league first, then the trophies. Below
Legend League I those count from 0 every week, so 847 in Electro League 33 comes after 0 in Legend
League II, and each league's players have a box of their own under its name."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from test_capital import interaction

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import _roster_views as roster_views
from clashhero.cogs import autoboards as boards
from clashhero.cogs import legends as legends_cog
from clashhero.cogs.info import Info
from clashhero.cogs.summary import Summary
from clashhero.repos import autoroles, legends, rosters
from clashhero.repos.legends import BoardEntry, DayStats, Hit
from clashhero.services.emojis import EMOJIS
from clashhero.utils.ranked import trophy_order

CLAN = "#2CC"
# As the game lists them. "Legend II" is how the league was called when Eve was read last.
MEMBERS = [
    ("Alice", 17, "Legend League I", 5120),
    ("Eve", 18, "Legend II", 173),
    ("Carol", 17, "Legend League II", 0),
    ("Bob", 18, "Electro League 33", 847),
    ("Dave", 18, "Unranked", 0),
]
ORDER = [name for name, *_ in MEMBERS]
BY_TIER = [
    "Legend League I (1)",
    "Alice",
    "Legend League II (2)",  # its name today, for Eve too
    "Eve",
    "Carol",
    "Electro League 33 (1)",
    "Bob",
    "Unranked (1)",
    "Dave",
]
# The best of several clans: the tiers are a column, and a number would only be of those who made the list.
BEST = [re.sub(r"( \d+)? \(\d+\)$", "", line) for line in BY_TIER]


@pytest.fixture
def clock(monkeypatch):
    """A Thursday: the week's leagues are the same since Monday, December 21."""
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: datetime(2026, 12, 24, 12, tzinfo=UTC))


@pytest.fixture
async def clan(db, clock) -> str:
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Main', 'x')", (CLAN,))
    await db.add_guild_clan(1, CLAN)
    for name, town_hall, league, trophies in sorted(MEMBERS):
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, league, trophies, clan_tag, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'x')",
            (f"#{name}", name, town_hall, league, trophies, CLAN),
        )
    return CLAN


async def ended(db, day: str, trophies: dict[str, int]) -> None:
    """The trophies the players had at the end of a legend day."""
    await db.executemany(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, 'x', 0, ?)",
        [(f"#{name}", day, end) for name, end in trophies.items()],
    )


def lines(text: str, start: str = "") -> list[str]:
    """The headings and the lines of the tables in ``text``, from ``start`` on."""
    return [line for line in text[text.index(start) :].split("\n") if line != "```"]


def leagues_and_names(text: str) -> list[str]:
    """The leagues, with their sizes if they have one, and the players in a list, from top to bottom."""
    found = []
    for line in lines(text):
        heading = re.fullmatch(r"\*\*(.*(?:League|Unranked).*)\*\*( \(\d+\))?", line)
        if heading or line.split()[-1] in ORDER:
            found.append("".join(filter(None, heading.groups())) if heading else line.split()[-1])
    return found


def names(text: str) -> list[str]:
    """The players in a list, from top to bottom."""
    return [x for x in leagues_and_names(text) if x in ORDER]


# ------------------------------------------------------------------ the order


def test_the_league_counts_before_the_trophies():
    assert trophy_order("Legend League II", 0) < trophy_order("Electro League 33", 847)
    assert trophy_order("Electro League 33", 847) < trophy_order("Electro League 33", 846)


def test_a_league_read_under_its_old_name_is_the_same_league():
    assert trophy_order("Legend II", 5) == trophy_order("Legend League II", 5)


@pytest.mark.parametrize("league", ["Unranked", None, "Crystal League I"])
def test_players_without_a_ranked_league_come_last(league):
    assert trophy_order(league, 3000) > trophy_order("Skeleton League 1", 0)
    assert trophy_order(league, None) > trophy_order(league, 1)


def test_players_whose_league_isnt_known_come_after_the_unranked_ones():
    """They'd stand between them otherwise, and the unranked ones in two boxes."""
    assert trophy_order(None, 3000) > trophy_order("Unranked", 0)


# ------------------------------------------------------------------ /clan members


async def members_page(db, view: str | None) -> str:
    inter, bot = interaction(db, 1)
    cog = Info(bot)
    await cog.clan_members.callback(cog, inter, CLAN, NS(value=view) if view else None)
    [reply] = inter.followup.sent
    return reply["embed"].description


async def test_the_trophies_view_goes_by_league_and_shows_it(db, clan):
    assert lines(await members_page(db, "trophies")) == [
        "**Legend League I** (1)",
        "#  CUPS   TIER  NAME",
        "1  5,120        Alice",
        "**Legend League II** (2)",
        "2    173        Eve",
        "3      0        Carol",
        "**Electro League** (1)",
        "4    847    33  Bob",
        "**Unranked** (1)",
        "5      0        Dave",
    ]


async def test_the_tiers_of_a_league_share_a_box(db, clan):
    """A clan of beginners has players in a dozen leagues, and three tiers in each."""
    await db.execute("UPDATE players SET league = 'Electro League 31' WHERE name IN ('Carol', 'Eve')")
    assert lines(await members_page(db, "trophies"))[2:] == [
        "1  5,120        Alice",
        "**Electro League** (3)",
        "2    847    33  Bob",
        "3    173    31  Eve",
        "4      0    31  Carol",
        "**Unranked** (1)",
        "5      0        Dave",
    ]


async def test_a_league_has_the_icon_of_the_highest_tier_somebody_is_in(db, clan, monkeypatch):
    icons = {f"lt_electro_league_{tier}": f"<:tier{tier}:1>" for tier in (31, 32, 33)}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    await db.execute("UPDATE players SET league = 'Electro League 31' WHERE name IN ('Carol', 'Eve')")
    assert "<:tier33:1> **Electro League** (3)" in lines(await members_page(db, "trophies"))
    await db.execute("UPDATE players SET league = 'Electro League 32' WHERE name = 'Bob'")
    assert "<:tier32:1> **Electro League** (3)" in lines(await members_page(db, "trophies"))


async def test_a_clan_without_numbered_tiers_has_no_column_for_them(db, clan):
    await db.execute("UPDATE players SET league = 'Legend League III' WHERE name = 'Bob'")
    assert lines(await members_page(db, "trophies"))[1] == "#  CUPS   NAME"


async def test_the_town_hall_view_goes_by_league_within_a_town_hall(db, clan):
    assert lines(await members_page(db, None)) == [
        "**Town Hall 18** (3)",
        "CUPS  LEAGUE     NAME",
        "  173 Legend II  Eve",
        "  847 Electro 33 Bob",
        "    0 Unranked   Dave",
        "**Town Hall 17** (2)",
        "5,120 Legend I   Alice",
        "    0 Legend II  Carol",
    ]


async def test_the_member_lists_fit_a_small_phone(db, clan):
    """It shows 33 letters in a line, and the game allows 15 in a name."""
    await db.execute(
        "UPDATE players SET name = 'Fifteen Letters', league = 'Valkyrie League 13' WHERE town_hall = 18"
    )
    for view in (None, "trophies"):
        shown = lines(await members_page(db, view))
        assert max(map(len, shown)) <= 33 and sum(line.endswith("Fifteen Letters") for line in shown) == 3


# ------------------------------------------------------------------ /summary trophies and the scheduled board


async def test_the_trophy_summary_goes_by_league_and_shows_it(db, clan):
    page = await Summary(NS(db=db, coc=None))._page_trophies(1, [CLAN], {CLAN: "Main"}, None)
    assert lines(page.description, "**Top players**")[1:4] == [
        "**Legend League I**",
        "# CUPS  TIER TH NAME",
        "1 5,120      17 Alice",
    ]
    assert leagues_and_names(page.description) == BEST


async def test_the_trophy_summary_lists_the_best_of_all_members(db, clan):
    """Not of those with the most trophies: fifteen fit, and a league counts more."""
    await db.executemany(
        "INSERT INTO players (player_tag, name, league, trophies, clan_tag, updated_at) "
        "VALUES (?, ?, 'Electro League 32', 900, ?, 'x')",
        [(f"#E{i}", f"Extra {i}", CLAN) for i in range(15)],
    )
    page = await Summary(NS(db=db, coc=None))._page_trophies(1, [CLAN], {CLAN: "Main"}, None)
    assert names(page.description) == ["Alice", "Eve", "Carol", "Bob"]


async def trophies_board(db, ref: datetime) -> str:
    return await boards.render_body(db, "trophies", [CLAN], {CLAN: "Main"}, ref)


async def test_the_trophies_board_goes_by_league_and_shows_it(db, clan):
    body = await trophies_board(db, datetime(2026, 12, 24, 12, tzinfo=UTC))
    assert leagues_and_names(body) == BEST


async def test_a_day_of_this_week_goes_by_league_too(db, clan):
    await ended(db, "2026-12-23", {"Bob": 800, "Eve": 160})
    body = await trophies_board(db, datetime(2026, 12, 23, 12, tzinfo=UTC))
    assert leagues_and_names(body) == BEST and "\n4   800   33 18 Bob" in body


async def test_a_day_of_an_earlier_week_shows_no_leagues(db, clan):
    """Leagues change at the reset on Monday, and only the ones now are stored: Eve may have earned her
    1,300 trophies in another."""
    await ended(db, "2026-12-20", {"Alice": 5300, "Eve": 1300, "Bob": 1200, "Carol": 40, "Dave": 0})
    body = await trophies_board(db, datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert lines(body)[1:4] == [
        "Dragon League 28 or higher only",
        "#  CUPS   TH  NAME",
        "1  5,300  17  Alice",
    ]
    assert names(body) == ["Alice", "Eve", "Bob", "Carol", "Dave"]


# ------------------------------------------------------------------ legend boards


def entry(name: str, league: str | None, trophies: int) -> BoardEntry:
    return BoardEntry(f"#{name}", name, 17, trophies, DayStats(f"#{name}"), league)


ENTRIES = [entry(name, league, trophies) for name, _, league, trophies in MEMBERS]


def test_the_legend_board_goes_by_league():
    assert [e.name for e in legends.sort_board(sorted(ENTRIES, key=lambda e: e.name))] == ORDER


def test_the_legend_board_names_each_league_above_its_players():
    assert leagues_and_names(E.board_embed(title="t", entries=ENTRIES).description) == BY_TIER


def test_the_legend_board_says_when_a_league_isnt_known():
    """They'd read as members of the league above otherwise."""
    text = E.board_embed(title="t", entries=[ENTRIES[0], entry("Dave", None, 10)]).description
    assert "\n**League not known** (1)\n```\n2" in text


def test_a_full_legend_board_counts_the_leagues_lines_too():
    """With the longest names not everybody fits."""
    leagues = ["Legend League I", "Legend League II", "Legend League III", "Electro League 33", "Unranked"]
    hits = [Hit("attack", 40, stars=3)] * 8
    stats = DayStats("#P", [40] * 8, [-16] * 8, attack_hits=hits)
    entries = [BoardEntry("#P", "👨‍👩‍👧‍👦" * 7, 17, 5000 - i, stats, leagues[i // 20]) for i in range(99)]
    text = E.board_embed(title="t", entries=entries).description
    shown = sum(line.split()[0].isdigit() for line in lines(text))
    assert shown < 99 and text.endswith(f"\n```\n… and {99 - shown} more")
    assert 3900 < len(text) <= E.TABLE_LIMIT


async def test_the_scheduled_legend_board_names_each_league(db, clan):
    now = datetime(2026, 12, 24, 12, tzinfo=UTC)
    body = await boards.render_body(db, "legends", [CLAN], {CLAN: "Main"}, now)
    assert lines(body)[1:] == [
        "**Legend League I**",
        "# CUPS ATK DEF NAME",
        "1 5120   0   0 Alice",
        "**Legend League II**",
        "2  173   0   0 Eve",
        "3    0   0   0 Carol",
        "**Electro League 33**",
        "4  847   0   0 Bob",
    ]


async def leaderboard(db) -> str:
    """/legends leaderboard, which lists the first fifty."""
    inter, bot = interaction(db, 1)
    cog = legends_cog.Legends(bot)
    await cog.legends_leaderboard.callback(cog, inter)
    return inter.response.sent[0]["embed"].description


async def test_the_leaderboard_says_how_many_are_in_each_league(db, clan):
    """It lists everybody, also past the fifty where it used to stop."""
    assert leagues_and_names(await leaderboard(db)) == BY_TIER[:-2]
    await db.executemany(
        "INSERT INTO players (player_tag, name, league, trophies, clan_tag, updated_at) "
        "VALUES (?, 'Extra', 'Electro League 33', 900, ?, 'x')",
        [(f"#E{i}", CLAN) for i in range(50)],
    )
    assert leagues_and_names(await leaderboard(db)) == [*BY_TIER[:-4], "Electro League 33 (51)", "Bob"]


async def test_the_boards_entries_of_an_earlier_week_have_no_league(db, clan):
    await ended(db, "2026-12-20", {"Bob": 1200, "Carol": 40})
    tags = ["#Bob", "#Carol"]
    assert [(e.name, e.league) for e in await legends.board_entries(db, tags, "2026-12-20")] == [
        ("Bob", None),
        ("Carol", None),
    ]
    assert [(e.name, e.league) for e in await legends.board_entries(db, tags, "2026-12-24")] == [
        ("Carol", "Legend League II"),
        ("Bob", "Electro League 33"),
    ]


def test_the_menu_under_the_board_says_the_league():
    option = legends_cog.board_option(4, ENTRIES[3])
    assert option.description == "#4 · TH17 · Electro 33 · 847 trophies · today 0"


async def test_the_daily_legend_summary_goes_by_league(db, clan):
    await ended(db, "2026-12-23", {"Bob": 800, "Carol": 0, "Alice": 5100})
    rows = await legends.clan_day_rows(db, CLAN, "2026-12-23")
    text = E.clan_day_embed(clan_name="Main", clan_tag=CLAN, day="2026-12-23", rows=rows).description
    assert names(text) == ["Alice", "Carol", "Bob"]
    assert "\n**Electro League 33** (1)\n```\n 800" in text


async def test_an_import_fills_the_legend_board_with_the_best_first(db, monkeypatch):
    """The board has a number of places."""
    monkeypatch.setattr(legends, "BOARD_LIMIT", 2)
    members = [
        NS(tag=f"#{name}", trophies=trophies, _raw_data={"leagueTier": {"name": league}})
        for name, _, league, trophies in sorted(MEMBERS, key=lambda m: -m[3])
    ]
    inter, bot = interaction(db, 1)
    bot.coc = NS(get_clan=lambda tag: _done(NS(name="Main", tag=tag, members=members)))
    cog = legends_cog.Legends(bot)
    await cog.board_import.callback(cog, inter, CLAN)
    assert set(await legends.board_tags(db, 1)) == {"#Alice", "#Eve"}


async def _done(value):
    return value


# ------------------------------------------------------------------ nicknames, rosters, the member list


def account(tag: str, league: str, trophies: int) -> autoroles.Account:
    return autoroles.Account(tag, tag, False, False, CLAN, "member", 18, 10, trophies, league, None)


def test_the_best_account_is_the_one_in_the_higher_league():
    """By trophies alone it changed every week: they start at 0 on Mondays."""
    accounts = [account("#A", "Electro League 33", 847), account("#B", "Legend League II", 0)]
    assert autoroles.pick_account(accounts, {CLAN}, "best")[0].tag == "#B"


def test_a_roster_sorted_by_trophies_goes_by_league():
    members = [{"name": name, "league": lg, "trophies": cups} for name, _, lg, cups in sorted(MEMBERS)]
    ranked = rosters.sort_members(members, "trophies")
    assert [m["name"] for m in ranked] == ORDER


async def test_a_roster_sorted_by_trophies_names_the_league(db, clan):
    rid = await rosters.create_roster(db, 1, CLAN, "War", sort_by="trophies")
    signup = {"user_id": None, "group_id": None, "name": "Bob", "town_hall": 18, "heroes_total": 400}
    await rosters.add_member(db, rid, "#Bob", **signup)
    roster, members = await rosters.get_roster(db, rid), await rosters.list_members(db, rid)
    post = roster_views.render_roster_embed(roster, [], members, "Alpha", discord.Color.blue())
    [above, row] = post.description.split("\n")[-2:]
    assert above == "-# Electro League 33" and " 847 #Bob" in row


async def test_the_member_list_of_a_clan_goes_by_league(db, clan):
    """/export members and the reminders are in this order."""
    assert [r["name"] for r in await db.clan_member_rows(CLAN)] == ORDER
