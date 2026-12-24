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


async def member(db, tag, name, clan, *, wins=0, now_in=None) -> None:
    """A player with a season row in ``clan``: ``wins`` are those the bot saw the game's counter gain."""
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, attack_wins) VALUES (?, ?, ?, ?)",
        (SEASON.id, tag, clan, wins),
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
    rows = await stats.top_season_players(db, clans, SEASON.id, "attack_wins", 5)
    return [(r["name"], r["value"]) for r in rows]


async def exported(db, *clans) -> dict[tuple[str, str], str]:
    header, *rows = parse((await export_season(db, clans, SEASON))[1])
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


async def test_the_best_attackers_have_the_number_of_their_card(db):
    """Members visit other clans all the time, and win there too."""
    await member(db, ALICE, "Alice", "#C")
    await member(db, ALICE, "Alice", "#D", wins=7)
    await battles(db, [3, 1, 2])
    assert await best(db, "#C") == [("Alice", 7)]
    assert await season_line(db, "Attacks Won") == "🗡️ **Attacks Won** 7"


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
    assert await exported(db, "#C") == {("Alice", "#C"): "6"}  # their only row: as on the card


async def test_the_season_export_leaves_unknown_wins_empty(db):
    await member(db, ALICE, "Alice", "#C")
    await battles(db, [0, 2])
    await member(db, BOB, "Bob", "#C", wins=7)
    for clan in ("#C", "#D"):
        await member(db, CAROL, "Carol", clan)
    shown = {("Alice", "#C"): "1", ("Bob", "#C"): "7", ("Carol", "#C"): "", ("Carol", "#D"): ""}
    assert await exported(db, "#C", "#D") == shown
