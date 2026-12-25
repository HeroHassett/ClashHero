"""Attacks and defenses won in a season: counted from the battles, never the game's own counter."""

from datetime import datetime, timedelta

import pytest
from test_export import parse
from test_player_views import fake_client, profile_player

from clashhero.cogs.export import export_season
from clashhero.cogs.info import render_player_page
from clashhero.repos import stats
from clashhero.utils.seasons import game_season, previous_game_season

ALICE, BOB, CAROL = "#2PP", "#2QQ", "#2LL"
SEASON = game_season()
START = SEASON.start


async def battles(db, stars, *, tag=ALICE, kind="attack", season=SEASON.id, at: datetime = START) -> None:
    """Store a battle for each of these results, a minute apart (None: the stars weren't seen)."""
    await db.executemany(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, stars) VALUES (?, 'x', ?, ?, 0, 0, ?, ?)",
        [(tag, season, kind, (at + timedelta(minutes=i)).isoformat(), s) for i, s in enumerate(stars, 1)],
    )


async def member(db, tag, name, clan, *, wins=0, now_in=None, followed=True, season=SEASON.id) -> None:
    """A player with a season row in ``clan``: ``wins`` are those the bot saw the game's counter gain."""
    if followed:
        await db.add_guild_clan(1, clan)
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, attack_wins) VALUES (?, ?, ?, ?)",
        (season, tag, clan, wins),
    )
    await db.execute(
        "INSERT OR IGNORE INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
        (tag, name, now_in or clan),
    )


async def moved(db, tag, kind, clan, at: datetime) -> None:
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?,?,?,?)",
        (clan, tag, kind, at.isoformat()),
    )


async def best(db, *clans) -> list[tuple[str, int]]:
    rows = await stats.top_attackers(db, clans, SEASON.id, 5)
    return [(r["name"], r["value"]) for r in rows]


async def exported(db, *clans, season=SEASON) -> dict[tuple[str, str], str]:
    header, *rows = parse((await export_season(db, clans, season))[1])
    return {
        (r[header.index("name")], r[header.index("clan_tag")]): r[header.index("attack_wins")] for r in rows
    }


async def season_line(db, label, **counters) -> str:
    """The player card's line under Season Stats (the achievements have one of the same name below)."""
    [e], _ = await render_player_page(fake_client(profile_player(**counters), db), None, ALICE, "profile")
    return next(line for line in e.description.splitlines() if f"**{label}**" in line)


@pytest.mark.parametrize(
    ("counter", "stars", "counted", "shown"),
    [
        (1643, [2] * 183, 0, "183"),  # in Legend League I the game's counter runs on for seasons
        (0, [1, 2, 3, 3, 3], 0, "5"),  # for most players it stays at 0
        (30, [2] * 70, 77, "77"),  # below it's one week's; the bot saw it gain 77 in the season
        (0, [0, 0, None], 0, "0"),
        (30, [], 0, "—"),
        (30, [None], 0, "—"),
    ],
)
async def test_the_card_shows_the_attacks_won_this_season(db, counter, stars, counted, shown):
    await member(db, ALICE, "Alice", "#C", wins=counted)
    await battles(db, stars)
    assert await season_line(db, "Attacks Won", attack_wins=counter) == f"🗡️ **Attacks Won** {shown}"


@pytest.mark.parametrize(("stars", "shown"), [([0, 1, 0, 3], "2"), ([3, 2], "0"), ([None], "—"), ([], "—")])
async def test_the_card_shows_the_defenses_without_a_star(db, stars, shown):
    await battles(db, stars, kind="defense")
    assert await season_line(db, "Defense Won", defense_wins=85) == f"🛡️ **Defense Won** {shown}"
    assert await season_line(db, "Attacks Won") == "🗡️ **Attacks Won** —"  # the stars were somebody else's


async def test_only_this_seasons_battles_count(db):
    await battles(db, [3, 3], season=previous_game_season().id)
    assert await season_line(db, "Attacks Won") == "🗡️ **Attacks Won** —"


async def test_the_best_attackers_have_won_the_most_battles(db):
    await member(db, ALICE, "Alice", "#C")
    await battles(db, [3, 1, 2, 0, 3, 2])
    await member(db, BOB, "Bob", "#C", wins=4)
    await battles(db, [3, 3], tag=BOB)
    await member(db, CAROL, "Carol", "#C")
    assert await best(db, "#C") == [("Alice", 5), ("Bob", 4)]
    alice = {"player_tag": ALICE, "name": "Alice", "value": 5}
    assert await stats.top_attackers(db, ["#C"], SEASON.id, 1) == [alice]


async def test_the_best_attackers_have_the_number_of_their_card(db):
    """Members visit clans the bot doesn't follow all the time and win there too, like before they came."""
    await member(db, ALICE, "Alice", "#C")
    came, visit, back = (START + timedelta(days=n) for n in (3, 5, 6))
    await battles(db, [3, 1])
    await moved(db, ALICE, "join", "#C", came)
    await battles(db, [2], at=came)
    await moved(db, ALICE, "leave", "#C", visit)
    await battles(db, [3], at=visit)
    await moved(db, ALICE, "join", "#C", back)
    assert await best(db, "#C") == [("Alice", 4)]
    assert await season_line(db, "Attacks Won") == "🗡️ **Attacks Won** 4"


@pytest.mark.parametrize("followed", [True, False])
async def test_a_visitor_isnt_among_a_clans_best_attackers(db, followed):
    """All they won was in their own clan, whether the bot follows it or not."""
    await member(db, ALICE, "Alice", "#C", followed=followed)
    await member(db, ALICE, "Alice", "#D")
    visit, back = (START + timedelta(days=n) for n in (5, 6))
    await battles(db, [3, 2])
    await moved(db, ALICE, "join", "#D", visit)
    await moved(db, ALICE, "leave", "#D", back)
    if followed:
        await moved(db, ALICE, "leave", "#C", visit)
        await moved(db, ALICE, "join", "#C", back)
    await battles(db, [1], at=back)
    assert await best(db, "#D") == []
    assert await best(db, "#C", "#D") == [("Alice", 3)]


@pytest.mark.parametrize("join_seen", [-1, 1])  # the clans are read one after the other, in any order
async def test_the_season_export_splits_the_wins_of_who_changed_clans(db, join_seen):
    """Two in the first clan, then three in the second, and one on a visit elsewhere."""
    move, visit, back = (START + timedelta(days=n) for n in (5, 10, 11))
    await member(db, ALICE, "Alice", "#C", now_in="#D")
    await member(db, ALICE, "Alice", "#D")
    await battles(db, [3, 3])
    await moved(db, ALICE, "leave", "#C", move)
    await moved(db, ALICE, "join", "#D", move + timedelta(seconds=join_seen))
    await battles(db, [3, 1, 2], at=move)
    await moved(db, ALICE, "leave", "#D", visit)
    await battles(db, [3], at=visit)
    await moved(db, ALICE, "join", "#D", back)
    assert await exported(db, "#C", "#D") == {("Alice", "#C"): "2", ("Alice", "#D"): "4"}
    assert await exported(db, "#C") == {("Alice", "#C"): "2"}  # the same in the file of one clan


async def test_who_moved_on_before_their_clans_were_added_won_where_they_were(db):
    """The bot only saw them leave the first two clans, and never come."""
    for clan in ("#C", "#D", "#G"):
        await member(db, ALICE, "Alice", clan, now_in="#G")
    await battles(db, [3, 2, 1])
    await moved(db, ALICE, "leave", "#C", START + timedelta(days=5))
    await moved(db, ALICE, "leave", "#D", START + timedelta(days=10))
    shown = {("Alice", "#C"): "3", ("Alice", "#D"): "0", ("Alice", "#G"): "0"}
    assert await exported(db, "#C", "#D", "#G") == shown


async def test_who_left_keeps_what_they_won_in_the_clan(db):
    """Not what they won between two stays or since the last: many only drop in for some minutes."""
    await member(db, ALICE, "Alice", "#C", now_in="#G")
    left, back, gone = (START + timedelta(days=n) for n in (5, 6, 10))
    await battles(db, [3])
    await moved(db, ALICE, "leave", "#C", left)
    await battles(db, [3, 1], at=left)
    await moved(db, ALICE, "join", "#C", back)
    await battles(db, [2], at=back)
    await moved(db, ALICE, "leave", "#C", gone)
    await battles(db, [3, 3, 3], at=gone)
    assert await exported(db, "#C") == {("Alice", "#C"): "2"}


async def test_wins_in_a_clan_that_was_removed_count_for_the_one_they_are_in_now(db):
    """Like those of everybody who came from a clan the bot doesn't follow."""
    move = START + timedelta(days=5)
    await member(db, ALICE, "Alice", "#X", now_in="#C", followed=False)
    await member(db, ALICE, "Alice", "#C")
    await battles(db, [3, 3])
    await moved(db, ALICE, "leave", "#X", move)
    await moved(db, ALICE, "join", "#C", move)
    assert await exported(db, "#C") == {("Alice", "#C"): "2"}


async def test_last_seasons_wins_count_for_the_clan_they_were_in_when_it_ended(db):
    last = previous_game_season()
    await member(db, ALICE, "Alice", "#C", now_in="#D", season=last.id)
    await member(db, ALICE, "Alice", "#D")
    await battles(db, [3, 1], season=last.id, at=last.start)
    await moved(db, ALICE, "join", "#C", last.start + timedelta(days=5))
    await moved(db, ALICE, "leave", "#C", START + timedelta(days=1))
    await moved(db, ALICE, "join", "#D", START + timedelta(days=1))
    assert await exported(db, "#C", "#D", season=last) == {("Alice", "#C"): "2"}


async def test_what_the_counter_gained_counts_where_it_was_seen(db):
    """In a clan the bot doesn't follow it counts for the one they're in now."""
    await member(db, ALICE, "Alice", "#C", wins=3)
    await member(db, ALICE, "Alice", "#D", wins=4)
    await member(db, ALICE, "Alice", "#X", wins=5, followed=False)
    await battles(db, [3])
    assert await exported(db, "#C", "#D") == {("Alice", "#C"): "8", ("Alice", "#D"): "4"}


async def test_the_season_export_leaves_unknown_wins_empty(db):
    await member(db, ALICE, "Alice", "#C")
    await battles(db, [0, 2])
    await member(db, BOB, "Bob", "#C", wins=7)
    for clan in ("#C", "#D"):
        await member(db, CAROL, "Carol", clan)
    shown = {("Alice", "#C"): "1", ("Bob", "#C"): "7", ("Carol", "#C"): "", ("Carol", "#D"): ""}
    assert await exported(db, "#C", "#D") == shown
