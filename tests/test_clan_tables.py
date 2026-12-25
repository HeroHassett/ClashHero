"""The lists of the clan pages: numbers lined up on the right with separators and the name last, lines that
fit a phone, and a word about what is left out or what a dash means."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_info import command_interaction, info_cog

from clashhero.cogs._info_embeds import compact, render_th_distribution
from clashhero.cogs._log_embeds import raid_summary_embed
from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.cogs.autoboards import RENDERERS
from clashhero.cogs.boosts import boosts_embeds
from clashhero.cogs.capital import history_text, raid_weekend_lines
from clashhero.cogs.summary import Summary
from clashhero.cogs.todo import Todo
from clashhero.repos.reminders import games_pending
from clashhero.services.privacy import HISTORY_DAYS
from clashhero.utils.fmt import display_width, ts
from clashhero.utils.seasons import game_season, previous_game_season

CLAN = "#2CC"
NOW = datetime.now(UTC)


@pytest.fixture
async def clan(db) -> str:
    """The server's clan with its three members."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Main', 'x')", (CLAN,))
    await db.add_guild_clan(1, CLAN)
    seen = [(NOW - timedelta(hours=3)).isoformat(), (NOW - timedelta(days=12)).isoformat(), None]
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, clan_role, heroes_total, war_opted_in, "
        "last_seen, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'x')",
        [
            ("#2PP", "Alice", 18, CLAN, "leader", 482, 1, seen[0]),
            ("#2QQ", "Bob", 9, CLAN, "admin", 95, 0, seen[1]),
            ("#2LL", "Carol", 4, CLAN, "member", None, None, seen[2]),
        ],
    )
    return CLAN


async def season_numbers(db, rows, season=None) -> None:
    """(tag, donations, received, activity) of this season, or of another one."""
    await db.executemany(
        "INSERT INTO season_stats (season_id, clan_tag, player_tag, donations, received, activity) "
        f"VALUES ('{(season or game_season()).id}', '{CLAN}', ?, ?, ?, ?)",
        rows,
    )


async def page(db, command: str, *options):
    """The embed a /clan command answers with."""
    cog = info_cog(db)
    interaction, sent = command_interaction(db)
    await getattr(cog, f"clan_{command}").callback(cog, interaction, CLAN, *options)
    return sent[0]["embed"]


def table_lines(embed) -> list[str]:
    [block] = embed.description.split("```")[1::2]
    return block.strip("\n").split("\n")


# ------------------------------------------------------------------ /clan donations


async def test_the_donations_line_up_on_the_right(db, clan):
    await season_numbers(db, [("#2PP", 14221, 9866, 0), ("#2QQ", 950, 1210, 0), ("#2LL", 8, 0, 0)])
    assert table_lines(await page(db, "donations")) == [
        "DON    REC   RATIO NAME",
        "14,221 9,866   1.4 Alice",
        "   950 1,210   0.8 Bob",
        "     8     0     ∞ Carol",
    ]


async def test_who_gave_and_took_nothing_is_on_the_donation_list(db, clan):
    """The ones a leader looks for."""
    await season_numbers(db, [("#2QQ", 8, 0, 0)])
    assert table_lines(await page(db, "donations")) == [
        "DON  REC  RATIO  NAME",
        "  8    0      ∞  Bob",
        "  0    0      —  Alice",
        "  0    0      —  Carol",
    ]


async def left(db, *players) -> None:
    """(tag, name) of players who are in no clan now."""
    await db.executemany("INSERT INTO players (player_tag, name, updated_at) VALUES (?, ?, 'x')", players)


async def test_who_has_left_the_clan_has_a_star_on_the_donation_list(db, clan):
    await left(db, ("#2RR", "Dan"))
    await season_numbers(
        db, [("#2PP", 90, 50, 0), ("#2QQ", 7, 6, 0), ("#2LL", 1, 2, 0), ("#2RR", 200, 10, 0)]
    )
    embed = await page(db, "donations")
    assert table_lines(embed)[1:3] == ["200   10   20.0  Dan*", " 90   50    1.8  Alice"]
    totals, *_, legend = embed.description.split("\n")
    assert "**298** donated" in totals and "**68** received" in totals
    assert legend == "-# \\* = has left the clan since"


async def test_the_members_dont_make_room_for_those_who_left(db, clan):
    """Ten of these have a line, those who gave most."""
    await season_numbers(db, [(f"#{i}", 1000 - i, 5, 0) for i in range(88)])
    embed = await page(db, "donations")
    _, *lines = table_lines(embed)
    names = [line.split()[-1] for line in lines]
    assert names == [*(f"#{i}*" for i in range(10)), "Alice", "Bob", "Carol"]
    assert embed.description.endswith(
        "```\n-# \\* = has left the clan since\n-# 78 more players who left: 74,217 donated · 390 received"
    )
    await db.execute("DELETE FROM season_stats WHERE donations < 990")
    assert (await page(db, "donations")).description.endswith(
        "\n-# 1 more player who left: 990 donated · 5 received"
    )


async def test_last_seasons_donations_are_of_those_who_were_members_at_its_end(db, clan):
    """Alice joined since and Bob has left since, Dan left while it was running."""
    last = previous_game_season()
    await left(db, ("#2RR", "Dan"))
    await db.execute("UPDATE players SET clan_tag = NULL WHERE name = 'Bob'")
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        f"VALUES ('{CLAN}', ?, ?, ?)",
        [
            ("#2RR", "leave", (last.end - timedelta(days=3)).isoformat()),
            ("#2PP", "join", (last.end + timedelta(minutes=1)).isoformat()),
            ("#2QQ", "leave", (last.end + timedelta(minutes=2)).isoformat()),
        ],
    )
    await season_numbers(db, [("#2QQ", 90, 50, 0), ("#2RR", 200, 10, 0)], last)
    embed = await page(db, "donations", NS(value="previous"))
    assert table_lines(embed)[1:] == [
        "200   10   20.0  Dan*",
        " 90   50    1.8  Bob",
        "  0    0      —  Carol",
    ]
    assert embed.description.endswith("```\n-# \\* = left before the season ended")


@pytest.mark.parametrize(
    ("donated", "received", "name", "with_star"),
    [
        (8, 4752, "Sir Lancelot 15", "Sir Lancelot 15*"),
        (9866, 4752, "Sir Lancelot 15", "Sir Lancelot …*"),
        (114221, 109866, "Sir Lancel…", "Sir Lance…*"),
    ],
)
async def test_the_donations_fit_a_phone(db, clan, donated, received, name, with_star):
    """The longest names are whole beside numbers of four figures; bigger ones take their last letters,
    and never the star."""
    await db.execute("UPDATE players SET name = 'Sir Lancelot 15'")
    await left(db, ("#2RR", "Sir Lancelot 15"))
    await season_numbers(db, [("#2PP", donated, received, 0), ("#2QQ", 9, 812, 0), ("#2RR", 7, 5, 0)])
    lines = table_lines(await page(db, "donations"))
    assert max(map(display_width, lines)) <= SMALL_PHONE_WIDTH
    assert lines[-2].endswith(f" {with_star}") and lines[-1].endswith(f" {name}")


# ------------------------------------------------------------------ /clan members and /clan lastseen


@pytest.mark.parametrize(
    ("view", "lines"),
    [
        ("role", ["ROLE    NAME", "Leader  Alice", "Elder   Bob", "Member  Carol"]),
        ("heroes", ["TH  HEROES  NAME", "18     482  Alice", " 9      95  Bob", " 4       —  Carol"]),
        ("war-pref", ["WAR  TH  NAME", "IN   18  Alice", "OUT   9  Bob", "—     4  Carol"]),
        ("join-date", ["JOINED  NAME", "    5d  Bob", "   40d  Alice", "     —  Carol"]),
    ],
)
async def test_every_view_of_the_members_is_the_same_kind_of_table(db, clan, view, lines):
    await moves(db, ("#2PP", "join", 40), ("#2QQ", "join", 5))
    assert table_lines(await page(db, "members", NS(value=view))) == lines


async def moves(db, *events) -> None:
    """Stores (tag, "join" or "leave", days ago) in the clan."""
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        f"VALUES ('{CLAN}', ?, ?, ?)",
        [(tag, kind, (NOW - timedelta(days=days)).isoformat()) for tag, kind, days in events],
    )


async def added(db, days: int) -> datetime:
    """The clan was added that many days ago, and by another server yesterday."""
    at = NOW - timedelta(days=days)
    await db.execute("UPDATE guild_clans SET added_at = ?", (at.isoformat(),))
    await db.add_guild_clan(2, CLAN)
    yesterday = (NOW - timedelta(days=1)).isoformat()
    await db.execute("UPDATE guild_clans SET added_at = ? WHERE guild_id = 2", (yesterday,))
    return at


async def test_who_was_away_for_an_hour_keeps_the_day_they_joined(db, clan):
    await moves(db, ("#2PP", "join", 40), ("#2PP", "leave", 2.5), ("#2PP", "join", 2.45), ("#2QQ", "join", 5))
    lines = table_lines(await page(db, "members", NS(value="join-date")))
    assert lines == ["JOINED  NAME", "    5d  Bob", "   40d  Alice", "     —  Carol"]


async def test_a_dash_among_the_join_dates_says_since_when_they_are_known(db, clan):
    since = await added(db, 60)
    await moves(db, ("#2PP", "join", 40), ("#2QQ", "leave", 5), ("#2QQ", "join", 4.99))
    note = (await page(db, "members", NS(value="join-date"))).description.split("```")[-1]
    assert note == (
        f"\n-# —: was already here when ClashHero started tracking this clan on {ts(since, 'D')}. "
        "Breaks shorter than a day don't count."
    )


async def test_joins_are_forgotten_after_a_year_and_the_note_knows_it(db, clan):
    await added(db, HISTORY_DAYS + 1)
    note = (await page(db, "members", NS(value="join-date"))).description.split("```")[-1]
    [day] = re.findall(r"\n-# —: joined before <t:(\d+):D>\. Breaks shorter than a day don't count\.$", note)
    assert -1 < int(day) - (NOW - timedelta(days=HISTORY_DAYS)).timestamp() < 600  # in whole seconds


async def test_join_dates_without_a_dash_need_no_note(db, clan):
    await moves(db, ("#2PP", "join", 40), ("#2QQ", "join", 5), ("#2LL", "join", 3))
    assert (await page(db, "members", NS(value="join-date"))).description.endswith("```")


async def test_last_seen_is_the_same_kind_of_table(db, clan):
    hour = f"{NOW:%Y-%m-%dT%H}"
    await db.execute("INSERT INTO activity (player_tag, hour, count) VALUES ('#2PP', ?, 1234)", (hour,))
    assert table_lines(await page(db, "lastseen")) == [
        "SEEN  24H    NAME",
        "  3h  1,234  Alice",
        " 12d      0  Bob",
        "   —      0  Carol",
    ]


async def test_last_seen_explains_its_column(db, clan):
    footer = (await page(db, "lastseen")).footer.text
    assert footer == "24H: how often ClashHero saw a member donate, attack or upgrade"


async def test_a_dash_among_the_last_seen_says_since_when_the_bot_looks(db, clan):
    since = await added(db, 60)
    text = f"\n-# —: not seen active since ClashHero started tracking this clan on {ts(since, 'D')}."
    assert (await page(db, "lastseen")).description.endswith("```" + text)
    await db.execute("UPDATE players SET last_seen = ?", (NOW.isoformat(),))
    assert (await page(db, "lastseen")).description.endswith("```")


# ------------------------------------------------------------------ activity


async def test_activity_has_separators(db, clan):
    await season_numbers(db, [("#2PP", 0, 0, 10183), ("#2QQ", 0, 0, 2831)])
    pages = Summary(NS(db=db, coc=None))
    summary = await pages._page_activity(1, [CLAN], {CLAN: "Main"}, None)
    board = await RENDERERS["activity"](db, [CLAN, "#2VV"], {CLAN: "Main"}, NOW)
    for text in (summary.description, board):
        assert "13,014  Main" in text and "10,183  Alice" in text and " 2,831  Bob" in text
    assert summary.footer.text.startswith(
        "Activity: how often ClashHero saw a member donate, attack or upgrade · Season "
    )


# ------------------------------------------------------------------ Town Halls


def test_a_full_clans_bar_has_at_most_twelve_blocks():
    lines = render_th_distribution([(19, 40), (18, 9), (17, 1)]).split("\n")
    assert [line.count("▰") for line in lines] == [12, 3, 1]


def test_a_small_clans_bar_has_a_block_for_each_member():
    lines = render_th_distribution([(18, 12), (17, 5)]).split("\n")
    assert [line.count("▰") for line in lines] == [12, 5]


def test_shares_are_rounded_to_the_nearest_percent():
    lines = render_th_distribution([(19, 46), (18, 1)]).split("\n")
    assert [line.split()[-1] for line in lines] == ["(98%)", "(2%)"]


# ------------------------------------------------------------------ one of something


async def test_one_member_is_one_member(db, clan):
    await db.execute("DELETE FROM players WHERE player_tag != '#2QQ'")
    await db.execute("UPDATE guild_clans SET added_at = ?", ((NOW - timedelta(days=30)).isoformat(),))
    assert (await page(db, "compo")).footer.text == "1 member · average TH 9.00"
    interaction, sent = command_interaction(db)
    await Todo.inactive.callback(Todo(interaction.client), interaction, CLAN)
    assert sent[0]["embed"].description.startswith("**1** of 1 member not seen for **3+** days\n")


@pytest.mark.parametrize(
    ("boosted", "members", "text"),
    [
        (1, 1, "**1** of 1 member has a super troop active."),
        (1, 48, "**1** of 48 members has a super troop active."),
        (2, 48, "**2** of 48 members have a super troop active."),
    ],
)
def test_boosts_count_in_plain_english(boosted, members, text):
    [embed] = boosts_embeds("Main", CLAN, {"Super Archer": [("Alice", 16)]}, boosted, members)
    assert embed.description == text


def test_one_raid_attack_is_one_attack():
    weekend = {
        "start_time": "2026-12-18",
        "end_time": "2026-12-21",
        "attack_count": 1,
        "districts_destroyed": 1,
    }
    page, post = raid_weekend_lines(weekend), raid_summary_embed("Main", weekend, []).description.split("\n")
    assert page[2] == post[2] == "**1** attack · **1** district destroyed"
    raided = {"start_time": "2026-12-18T07:00:00+00:00", "attacks": 1, "attack_limit": 6, "loot": 900}
    history = history_text([raided], one_player=True)
    assert history.split("\n")[1] == "**1** attack · **900** Capital Gold"


# ------------------------------------------------------------------ numbers


@pytest.mark.parametrize(
    ("n", "text"), [(999_949_999, "999.9M"), (999_960_000, "1B"), (1_000_000_000, "1B"), (999_960, "999,960")]
)
def test_almost_a_billion_is_a_billion(n, text):
    assert compact(n) == text


async def test_a_reminders_points_have_separators(db, clan):
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-12', '#2PP', ?, 1200, 'x')",
        (CLAN,),
    )
    assert {p.name: p.detail for p in await games_pending(db, CLAN, "2026-12")}["Alice"] == "1,200/4,000"
