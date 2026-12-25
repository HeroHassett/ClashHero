"""/top today: only players of the same league are ranked together, each league in a box of its own."""

from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import legends as cog
from clashhero.services.emojis import EMOJIS
from clashhero.utils.seasons import legend_day_id


async def battles(db, name, kind, battle_type, *trophies, start, league="Electro League 33"):
    """Today's battles of a player who began the day with ``start`` trophies (from 4,000 on: in Legend
    League I)."""
    tag, today = f"#{name}", legend_day_id()
    await db.execute(
        "INSERT OR IGNORE INTO players (player_tag, name, trophies, league, updated_at) "
        "VALUES (?, ?, ?, ?, 'x')",
        (tag, name, start, league if start < 4000 else "Legend League I"),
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


async def top_today(db, mode="offense", min_battles=0) -> list[tuple[str, list]]:
    """Each league's box: its heading, and the total and name of its rows."""
    sent = []

    async def send_message(**kw):
        sent.append(kw["embed"])

    interaction = NS(guild_id=None, response=NS(send_message=send_message))
    choice = discord.app_commands.Choice(name=f"Best {mode}", value=mode)
    await cog.Legends.top_today.callback(cog.Legends(NS(db=db)), interaction, choice, min_battles)
    parts = sent[0].description.split("```")
    if len(parts) == 1:
        return [(parts[0], [])]
    heads = ["#", "CUPS", "TOTAL", {"offense": "ATK", "defense": "DEF"}[mode], "NAME"]
    assert parts[1].strip().split("\n")[0].split() == heads
    boxes = []
    for heading, box in zip(parts[::2], parts[1::2], strict=False):
        rows = [line.split() for line in box.strip("\n").split("\n") if line.split() != heads]
        assert [cells[0] for cells in rows] == [str(place) for place in range(1, len(rows) + 1)]
        boxes.append((heading.strip(), [(cells[2], cells[-1]) for cells in rows]))
    return boxes


async def test_each_kind_of_league_has_its_table(db):
    """A week's 30 attacks can all be played in one day, against 8 in Legend League I, and defenses earn
    trophies there instead of costing them."""
    await battles(db, "Alice", "attack", "legend", *[40] * 8, start=5100)
    await battles(db, "Bob", "attack", "legend", 40, 32, start=5300)
    await battles(db, "Carol", "attack", "ranked", *[38] * 30, start=0)
    await battles(db, "Alice", "defense", "legend", -40, -16, start=5100)
    await battles(db, "Bob", "defense", "legend", -5, start=5300)
    await battles(db, "Carol", "defense", "ranked", 12, 20, start=0)
    legend_one, electro = "**Legend League I**", "**Electro League 33**"
    assert await top_today(db) == [
        (legend_one, [("+320", "Alice"), ("+72", "Bob")]),
        (electro, [("+1140", "Carol")]),
    ]
    assert await top_today(db, "defense") == [
        (legend_one, [("-5", "Bob"), ("-56", "Alice")]),
        (electro, [("+32", "Carol")]),
    ]
    assert await top_today(db, min_battles=8) == [
        (legend_one, [("+320", "Alice")]),
        (electro, [("+1140", "Carol")]),
    ]


async def test_only_players_of_the_same_league_are_ranked_together(db):
    """Ten attacks in Dragon League 28 came before everybody in Legend League II."""
    await battles(db, "Alice", "attack", "ranked", *[40] * 3, start=0, league="Legend League II")
    await battles(db, "Bob", "attack", "ranked", *[40] * 5, start=0, league="Legend League II")
    await battles(db, "Carol", "attack", "ranked", *[40] * 10, start=0, league="Dragon League 28")
    assert await top_today(db) == [
        ("**Legend League II**", [("+200", "Bob"), ("+120", "Alice")]),
        ("**Dragon League 28**", [("+400", "Carol")]),
    ]


async def test_a_league_with_many_players_leaves_room_for_the_others(db):
    for i in range(30):
        await battles(db, f"P{i}", "attack", "ranked", 40, i, start=0, league="Dragon League 28")
    await battles(db, "Alice", "attack", "ranked", 12, start=0, league="Legend League II")
    first, (second, rows) = await top_today(db)
    assert first == ("**Legend League II**", [("+12", "Alice")])
    assert second == "**Dragon League 28**" and rows[0] == ("+69", "P29") and len(rows) == 24


async def test_a_battle_nobody_read_counts_in_its_players_league(db):
    """It was worked out from the trophies, so its type isn't known: a weekly player's defense without any
    isn't Legend League I's best."""
    await battles(db, "Alice", "defense", None, -8, start=5100)
    await battles(db, "Carol", "defense", None, 0, start=600)
    assert [rows for _, rows in await top_today(db, "defense")] == [
        [("-8", "Alice")],
        [("0", "Carol")],
    ]


@pytest.mark.parametrize(("battle_type", "start"), [("legend", 5000), ("ranked", 0)])
async def test_the_only_table_has_all_the_rows(db, battle_type, start):
    for i in range(30):
        await battles(db, f"P{i}", "attack", battle_type, 10 + i, start=start)

    async def places():
        """The players of each league."""
        return [rows for _, rows in await top_today(db)]

    [rows] = await places()
    assert len(rows) == 25 and rows[0] == ("+39", "P29")
    other = ("ranked", 0) if battle_type == "legend" else ("legend", 5000)
    for i in range(30):
        await battles(db, f"Q{i}", "attack", other[0], 10 + i, start=other[1])
    assert [len(rows) for rows in await places()] == [12, 12]


@pytest.mark.parametrize(
    ("mode", "min_battles", "answer"),
    [
        ("offense", 0, "No attacks yet today."),
        ("defense", 1, "No defenses yet today."),
        ("offense", 8, "Nobody has 8 attacks yet today."),
        ("defense", 2, "Nobody has 2 defenses yet today."),
    ],
)
async def test_nobody_to_rank(db, mode, min_battles, answer):
    """It said "No battles yet today." too when only nobody had enough of them, or none of that kind."""
    kind = "attack" if mode == "defense" else "defense"
    await battles(db, "Alice", kind, "legend", 8, start=5100)
    if min_battles > 1:
        await battles(db, "Bob", "attack" if mode == "offense" else "defense", "legend", 8, start=5100)
    assert await top_today(db, mode, min_battles) == [(answer, [])]


async def test_top_today_shows_the_leagues_icons(db, monkeypatch):
    icons = ("lt_legend_league_i", "lt_electro_league_33")
    monkeypatch.setattr(EMOJIS, "_by_name", {name: f"<:{name}:1>" for name in icons})
    await battles(db, "Alice", "attack", "legend", 40, start=5100)
    await battles(db, "Carol", "attack", "ranked", 40, start=0)
    assert [heading for heading, _ in await top_today(db)] == [
        "<:lt_legend_league_i:1> **Legend League I**",
        "<:lt_electro_league_33:1> **Electro League 33**",
    ]


async def test_players_whose_league_isnt_known_stand_below_the_weekly_leagues(db):
    await battles(db, "Alice", "attack", "legend", 40, start=5100)
    await battles(db, "Carol", "attack", "ranked", 32, start=0, league=None)
    assert await top_today(db) == [
        ("**Legend League I**", [("+40", "Alice")]),
        ("**Weekly leagues**", [("+32", "Carol")]),
    ]
