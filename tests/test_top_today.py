"""/top today: Legend League I and the weekly leagues, each in a table of its own."""

from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import legends as cog
from clashhero.services.emojis import EMOJIS
from clashhero.utils.seasons import legend_day_id


async def battles(db, name, kind, battle_type, *trophies, start):
    """Today's battles of a player who began the day with ``start`` trophies."""
    tag, today = f"#{name}", legend_day_id()
    await db.execute(
        "INSERT OR IGNORE INTO players (player_tag, name, trophies, updated_at) VALUES (?, ?, ?, 'x')",
        (tag, name, start),
    )
    await db.execute(
        "INSERT OR IGNORE INTO legend_days (player_tag, legend_day, season_id, start_trophies) "
        "VALUES (?, ?, 's', ?)",
        (tag, today, start),
    )
    for n, value in enumerate(trophies):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "battle_type, occurred_at) VALUES (?, ?, 's', ?, ?, 0, ?, ?)",
            (tag, today, kind, value, battle_type, f"{today}T10:{n:02d}:00+00:00"),
        )


async def top_today(db, mode="offense", min_battles=0) -> list[tuple[str, list[tuple[str, str]]]]:
    """Each table shown: its heading, and the total and name of its rows."""
    sent = []

    async def send_message(**kw):
        sent.append(kw["embed"])

    interaction = NS(guild_id=None, response=NS(send_message=send_message))
    choice = discord.app_commands.Choice(name=f"Best {mode}", value=mode)
    await cog.Legends.top_today.callback(cog.Legends(NS(db=db)), interaction, choice, min_battles)
    parts = sent[0].description.split("```")
    if len(parts) == 1:
        return [(parts[0], [])]
    tables = [[line.split() for line in part.strip("\n").split("\n")[2:]] for part in parts[1::2]]
    assert all(row[0] == str(i) for rows in tables for i, row in enumerate(rows, 1))  # each from 1
    return [
        (heading.strip(), [(row[2], row[-1]) for row in rows])
        for heading, rows in zip(parts[::2], tables, strict=False)
    ]


async def test_each_kind_of_league_has_its_table(db):
    """A week's 30 attacks can all be played in one day, against 8 in Legend League I, and defenses earn
    trophies there instead of costing them."""
    await battles(db, "Alice", "attack", "legend", *[40] * 8, start=5100)
    await battles(db, "Bob", "attack", "legend", 40, 32, start=5300)
    await battles(db, "Carol", "attack", "ranked", *[38] * 30, start=0)
    await battles(db, "Alice", "defense", "legend", -40, -16, start=5100)
    await battles(db, "Bob", "defense", "legend", -5, start=5300)
    await battles(db, "Carol", "defense", "ranked", 12, 20, start=0)
    legend_one, weekly = "**Legend League I**", "**Weekly leagues**"
    assert await top_today(db) == [
        (legend_one, [("+320", "Alice"), ("+72", "Bob")]),
        (weekly, [("+1140", "Carol")]),
    ]
    assert await top_today(db, "defense") == [
        (legend_one, [("-5", "Bob"), ("-56", "Alice")]),
        (weekly, [("+32", "Carol")]),
    ]
    assert await top_today(db, min_battles=8) == [
        (legend_one, [("+320", "Alice")]),
        (weekly, [("+1140", "Carol")]),
    ]


async def test_a_battle_nobody_read_counts_in_its_players_league(db):
    """It was worked out from the trophies, so its type isn't known: a weekly player's defense without any
    isn't Legend League I's best."""
    await battles(db, "Alice", "defense", None, -8, start=5100)
    await battles(db, "Carol", "defense", None, 0, start=600)
    assert [rows for _, rows in await top_today(db, "defense")] == [[("-8", "Alice")], [("0", "Carol")]]


@pytest.mark.parametrize(("battle_type", "start"), [("legend", 5000), ("ranked", 0)])
async def test_the_only_table_has_all_the_rows(db, battle_type, start):
    for i in range(30):
        await battles(db, f"P{i}", "attack", battle_type, 10 + i, start=start)
    [(_, rows)] = await top_today(db)
    assert len(rows) == 25 and rows[0] == ("+39", "P29")
    other = ("ranked", 0) if battle_type == "legend" else ("legend", 5000)
    for i in range(30):
        await battles(db, f"Q{i}", "attack", other[0], 10 + i, start=other[1])
    assert [len(rows) for _, rows in await top_today(db)] == [12, 12]


async def test_no_battles_yet(db):
    assert await top_today(db) == [("No battles yet today.", [])]


async def test_top_today_shows_the_leagues_icons(db, monkeypatch):
    icons = ("lt_legend_league_i", "lt_electro_league_33")
    monkeypatch.setattr(EMOJIS, "_by_name", {name: f"<:{name}:1>" for name in icons})
    await battles(db, "Alice", "attack", "legend", 40, start=5100)
    await battles(db, "Carol", "attack", "ranked", 40, start=0)
    assert [heading for heading, _ in await top_today(db)] == [
        "<:lt_legend_league_i:1> **Legend League I**",
        "<:lt_electro_league_33:1> **Weekly leagues**",
    ]
