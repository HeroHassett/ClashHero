"""Tables that are read on phones: ``phone_table`` keeps every line within the 33 letters that fit one
that's 375 points wide, so that no name falls onto a line of its own below its numbers. ``grouped_table`` is
one of them in boxes, one for each group of rows."""

from datetime import timedelta

import pytest
from test_autoboards import tracked_since
from test_name_last_tables import code_blocks
from test_summary_views import guild_interaction, summary_cog
from test_war import interaction_for

from clashhero.cogs import autoboards as boards
from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH, grouped_table, phone_table
from clashhero.utils.fmt import display_width
from clashhero.utils.seasons import game_season, latest_clan_games, legend_day_id, utcnow

# As long as the game allows.
CLANS = {"#2PP": "Fifteen Letters", "#2QQ": "Frozen Wolves 9"}
PLAYERS = {"#P1": "Sir Lancelot 15", "#P2": "Lady Guinevere!", "#P3": "Morgan le Fay 3"}


def widest(text: str) -> int:
    return max(display_width(line) for block in code_blocks(text) for line in block)


def test_two_spaces_between_the_columns_where_a_whole_name_still_fits():
    text = phone_table([(1, "1,234,567", "Sir Lancelot 15")], ["#", "GOLD", "NAME"])
    assert code_blocks(text) == [["#  GOLD       NAME", "1  1,234,567  Sir Lancelot 15"]]


def test_one_space_where_two_would_tear_the_name_off():
    text = phone_table([("241,314", "244,855", "Fifteen Letters")], ["DONATED", "RECEIVED", "CLAN"])
    assert code_blocks(text) == [["DONATED RECEIVED CLAN", "241,314  244,855 Fifteen Letters"]]


def test_wide_letters_count_as_two():
    text = phone_table([("1,234,567", 300, 48, "江" * 15)], ["LOOT", "ATK", "PLR", "CLAN"])
    assert widest(text) <= SMALL_PHONE_WIDTH and text.endswith(" 48 江江江江江江江…\n```")


def test_longer_numbers_take_their_room_from_the_name():
    text = phone_table([("1,241,314", "1,244,855", "Fifteen Letters")], ["DONATED", "RECEIVED", "CLAN"])
    assert code_blocks(text)[0][1] == "1,241,314 1,244,855 Fifteen Lett…"
    assert widest(text) == SMALL_PHONE_WIDTH


def test_without_names_every_column_stands_in_line():
    text = phone_table(
        [("Dec 21", 5261, "+50"), ("Dec 22", 5249, "-112")], ["DAY", "END", "NET"], left=(0,), named=False
    )
    assert code_blocks(text) == [["DAY     END   NET", "Dec 21  5261   +50", "Dec 22  5249  -112"]]


def test_without_names_one_space_where_two_are_too_wide():
    row = ("Nov 30–Dec 28", "~5110", 5210, 28, 224)
    text = phone_table([row], ["SEASON", "FINAL", "PEAK", "DAYS", "ATK"], left=(0,), named=False)
    assert code_blocks(text)[0][1] == "Nov 30–Dec 28 ~5110 5210   28 224"


# ------------------------------------------------------------------ what stands behind a name

RAID = ["#", "ATK", "LOOT", "NAME"]


def test_what_stands_behind_a_name_is_never_cut():
    rows = [(1, "5/6", "24,000", "Sir Lancelot 15"), (2, "5/6", "23,000", "Bob")]
    text = phone_table(rows, RAID, tails=[" #2PPLLQQ28", ""])
    assert code_blocks(text)[0][1:] == ["1 5/6 24,000 Sir Lanc… #2PPLLQQ28", "2 5/6 23,000 Bob"]
    assert widest(text) == SMALL_PHONE_WIDTH


def test_what_is_short_enough_leaves_two_spaces_between_the_columns():
    text = phone_table([(1, "5/6", "24,000", "Bob")], RAID, tails=[" #2PPLLQQ28"])
    assert code_blocks(text)[0][1] == "1  5/6  24,000  Bob #2PPLLQQ28"
    text = phone_table([(50, "10,450", "Sir Lancelot 15")], ["#", "POINTS", "NAME"], tails=["* ✅"])
    assert code_blocks(text)[0][1] == "50  10,450  Sir Lancelot 15* ✅"


def test_what_stands_behind_a_name_from_right_to_left_stays_on_its_right():
    """An invisible sign keeps it there."""
    text = phone_table([(1, "24,000", "\u0633\u0644\u0627\u0645")], ["#", "LOOT", "NAME"], tails=[" #2PP"])
    assert "\u0633\u0644\u0627\u0645\u200e #2PP" in text


# ------------------------------------------------------------------ in groups

PLAYERS_BY_LEAGUE = [(1, "5,120", "Alice"), (2, 173, "Eve"), (3, 0, "Carol"), (4, 847, "Bob")]
THEIR_LEAGUES = ["**Legend League I**", *["**Legend League II**"] * 2, "**Electro League 33**"]


def test_each_group_has_its_heading_its_size_and_its_box():
    """The columns stay in line over all of them; their heads stand in the first."""
    assert grouped_table(PLAYERS_BY_LEAGUE, ["#", "CUPS", "NAME"], THEIR_LEAGUES).splitlines() == [
        "**Legend League I** (1)",
        "```",
        "#  CUPS   NAME",
        "1  5,120  Alice",
        "```",
        "**Legend League II** (2)",
        "```",
        "2    173  Eve",
        "3      0  Carol",
        "```",
        "**Electro League 33** (1)",
        "```",
        "4    847  Bob",
        "```",
    ]


@pytest.mark.parametrize("cut", range(1, 4))
def test_rows_past_the_limit_are_counted_and_the_groups_keep_their_sizes(cut):
    whole = grouped_table(PLAYERS_BY_LEAGUE, ["#", "CUPS", "NAME"], THEIR_LEAGUES)
    names = [name for *_, name in PLAYERS_BY_LEAGUE]
    limit = len(whole) - 1 if cut == 1 else whole.index(names[-cut]) + 10  # without that player's name
    text = grouped_table(PLAYERS_BY_LEAGUE, ["#", "CUPS", "NAME"], THEIR_LEAGUES, limit=limit)
    assert len(text) <= limit and text.endswith(f"\n```\n… and {cut} more")
    assert [name for name in names if name in text] == names[:-cut]
    assert whole.startswith(text.removesuffix(f"\n```\n… and {cut} more"))


def test_without_groups_it_is_one_table():
    headers = ["#", "CUPS", "NAME"]
    assert grouped_table(PLAYERS_BY_LEAGUE, headers, []) == phone_table(PLAYERS_BY_LEAGUE, headers)
    assert grouped_table([], headers, [], empty="Nobody.") == "Nobody."


@pytest.mark.parametrize("name", ["Al\nice", "Al\r\nice", "Al\u2028ice"])
def test_a_name_with_a_line_break_stays_on_its_line(name):
    """The boxes count the lines of the table: one for each player."""
    text = grouped_table([(1, name), (2, "Bob")], ["#", "NAME"], ["**In**", "**Out**"])
    assert text == "**In** (1)\n```\n#  NAME\n1  Al ice\n```\n**Out** (1)\n```\n2  Bob\n```"


# ------------------------------------------------------------------ every page that uses it


async def big_family(db) -> None:
    """Two clans and three players with names of 15 letters, and six-digit numbers all over."""
    season = game_season()
    start = season.start.isoformat()
    for tag, name in CLANS.items():
        await db.add_guild_clan(1, tag)
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    await tracked_since(db, season.start - timedelta(weeks=8), *CLANS)
    for tag, name in PLAYERS.items():
        clan = "#2QQ" if tag == "#P3" else "#2PP"
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
            "VALUES (?, ?, 18, 5475, 'Legend League I', ?, 'x')",
            (tag, name, clan),
        )
        await db.execute(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, received, capital_gold, "
            "activity) VALUES (?, ?, ?, 114221, 109866, 312345, 123456)",
            (season.id, tag, clan),
        )
        await db.executemany(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at) VALUES (?, ?, ?, ?, ?, 5475, ?)",
            [
                (tag, legend_day_id(), season.id, kind, change, f"{kind}{n}")
                for kind, change in (("attack", 40), ("defense", -35))
                for n in range(8)
            ],
        )
    # Twelve wars, each won with two tripled and one missed attack of everybody.
    for n in range(12):
        war_id = await db.execute(
            "INSERT INTO wars (clan_tag, opponent_name, war_type, state, team_size, attacks_per_member, "
            "preparation_start, end_time, result, clan_stars, opponent_stars) "
            "VALUES (?, 'Rivals', 'random', 'warEnded', 3, 3, ?, ?, 'win', 6, 5)",
            ("#2QQ" if n else "#2PP", (season.start + timedelta(minutes=n)).isoformat(), start),
        )
        await db.executemany(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, 18, 1, ?)",
            [(war_id, tag, name, 0) for tag, name in PLAYERS.items()] + [(war_id, "#X", "Rival", 1)],
        )
        await db.executemany(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, ?, ?, 100, 0, ?, 'x')",
            [(war_id, 10 * i + j, tag, "#X", 3, 0) for i, tag in enumerate(PLAYERS) for j in range(2)]
            + [(war_id, 100 + i, "#X", tag, 2, 1) for i, tag in enumerate(PLAYERS)],
        )
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, ?, ?, 'x')",
        [(latest_clan_games().id, tag, "#2PP", 10450) for tag in PLAYERS]
        + [(latest_clan_games().id, f"{clan}G{n}", clan, 10000) for clan in CLANS for n in range(12)],
    )
    await db.executemany(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, attack_count, "
        "districts_destroyed) VALUES (?, '2026-12-18T07:00:00+00:00', '2026-12-21T07:00:00+00:00', 'ended', "
        "1234567, 300, 107)",
        [(tag,) for tag in CLANS],
    )
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES (?, '2026-12-18T07:00:00+00:00', ?, 'x', 6, 5, 24000)",
        [(clan, f"#R{n}") for clan in CLANS for n in range(50)],
    )


@pytest.mark.parametrize("board", sorted(boards.RENDERERS))
async def test_every_board_fits_a_small_phone_with_whole_names(db, board):
    await big_family(db)
    text = await boards.render_body(db, board, list(CLANS), CLANS, utcnow())
    assert widest(text) <= SMALL_PHONE_WIDTH, text
    clans = [] if board in ("legends", "war_stats") else CLANS.values()
    players = [] if board == "war_results" else PLAYERS.values()
    tables = "\n".join("\n".join(block) for block in code_blocks(text))
    assert all(name in tables for name in [*clans, *players]), text


@pytest.mark.parametrize(
    "name", ["donations", "trophies", "war-results", "missed-wars", "clan-games", "capital", "activity"]
)
async def test_every_summary_fits_a_small_phone_with_whole_names(db, name):
    await big_family(db)
    cog = await summary_cog(db, {})
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], name, None, None)
    assert widest(e.description) <= SMALL_PHONE_WIDTH, e.description
    players = [] if name in ("war-results", "capital") else PLAYERS.values()
    assert all(who in e.description for who in [*CLANS.values(), *players]), e.description


@pytest.mark.parametrize(
    ("name", "totals", "columns"),
    [
        ("clan-games", "**27** players took part · **27** reached **4,000**", "POINTS TIER 4K+ CLAN"),
        ("capital", "⚔️ **600** attacks · **214** districts destroyed", "LOOT ATK PLR CLAN"),
    ],
)
async def test_what_has_no_column_stands_above_the_table(db, name, totals, columns):
    """With five columns there was no room for a clan's name."""
    await big_family(db)
    cog = await summary_cog(db, {})
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], name, None, None)
    assert totals in e.description.splitlines()[:2]
    assert code_blocks(e.description)[0][0].split() == columns.split()


@pytest.mark.parametrize(
    ("name", "total"),
    [
        ("clan-games", "**15** players took part"),
        ("capital", "⚔️ **107** districts destroyed"),
        ("donations", "```"),  # nothing: the clan's row has both numbers
    ],
)
async def test_of_one_clan_only_that_stands_above_the_table(db, name, total):
    """Everything else is in its row."""
    await big_family(db)
    cog = await summary_cog(db, {})
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], name, None, ["#2PP"])
    assert e.description.splitlines()[0] == total


@pytest.mark.parametrize("mark", ["", "*"], ids=["in the clans", "gone"])
@pytest.mark.parametrize("command", ["stats_attacks", "stats_defense"])
async def test_the_war_statistics_fit_a_small_phone_with_whole_names(db, command, mark):
    await big_family(db)
    if mark:
        await db.execute("UPDATE players SET clan_tag = NULL")
    cog, interaction, sent = interaction_for(db)
    await getattr(cog, command).callback(cog, interaction)
    text = sent[0]["embed"].description
    assert widest(text) <= SMALL_PHONE_WIDTH, text
    assert all(f" {who}{mark}\n" in text for who in PLAYERS.values()), text
