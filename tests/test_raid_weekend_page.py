"""/capital raids: which Raid Weekend the page shows, who raided in it, and who still can."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_capital import interaction
from test_name_last_tables import code_blocks
from test_phone_tables import widest

from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.cogs.capital import Capital
from clashhero.utils.fmt import ts

CLAN = "#2CC"
LAST, LIVE = datetime(2026, 12, 18, 7, tzinfo=UTC), datetime(2026, 12, 25, 7, tzinfo=UTC)
LENGTH = timedelta(days=3)


@pytest.fixture
def clock(monkeypatch):
    """The time the page reads (``clock.now``): Saturday evening, in the middle of a Raid Weekend."""
    hand = NS(now=datetime(2026, 12, 26, 20, tzinfo=UTC))
    for module in ("utils.seasons", "cogs.capital"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: hand.now)
    return hand


@pytest.fixture
async def clan(db):
    """The server's only clan, followed since October."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Main', 'x')", (CLAN,))
    await db.add_guild_clan(1, CLAN)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")


async def weekend(db, start: datetime, raiders=(), state: str = "ended", clan: str = CLAN) -> None:
    """A stored weekend. ``raiders``: (tag, name, attacks, limit), who loot less from one to the next."""
    begun = start.isoformat()
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, attack_count, "
        "districts_destroyed) VALUES (?, ?, ?, ?, 50000, 30, 12)",
        (clan, begun, (start + LENGTH).isoformat(), state),
    )
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(clan, begun, *raider, 30000 - 100 * i) for i, raider in enumerate(raiders)],
    )


async def raids(db, weeks_back: int = 0):
    """The page as it's sent."""
    inter, bot = interaction(db, guild_id=1)
    await Capital.raids.callback(Capital(bot), inter, None, weeks_back)
    [sent] = inter.followup.sent
    return sent["embed"]


# ------------------------------------------------------------------ when it was


async def test_the_days_of_the_weekend_are_in_the_title(db, clan, clock):
    """They're the game's days, the same for every reader: a date that Discord converts would be a day
    early in America."""
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    running, ended = await raids(db), await raids(db, 1)
    assert running.title == "Raid Weekend · Dec 25 – 28"
    assert running.description.startswith(f"**Ongoing** · ends {ts(LIVE + LENGTH)}\n")
    assert ended.title == "Raid Weekend · Dec 18 – 21"
    assert ended.description.startswith(f"Ended {ts(LAST + LENGTH)}\n")
    for e in (running, ended):
        assert set(re.findall(r"<t:\d+:(\w)>", e.description)) == {"R"}


async def test_a_weekend_of_another_year_says_which(db, clan, clock):
    clock.now = datetime(2027, 1, 6, tzinfo=UTC)
    await weekend(db, LAST)
    await weekend(db, datetime(2027, 1, 1, 7, tzinfo=UTC))
    assert (await raids(db)).title == "Raid Weekend · Jan 1 – 4"
    assert (await raids(db, 1)).title == "Raid Weekend · Dec 18 – 21, 2026"


# ------------------------------------------------------------------ who raided, and who still can


async def members(db, players, clan: str = CLAN) -> None:
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES (?, ?, 16, ?, 'x')",
        [(tag, name, clan) for tag, name in players.items()],
    )


def fields(e) -> list[tuple[str, str]]:
    return [(f.name, f.value) for f in e.fields]


RAIDERS = [
    ("#2PP", "Alice", 6, 6),
    ("#2QQ", "Bo_b", 4, 5),
    ("#2LL", "\u0633\u0627\u0631\u0629", 1, 5),
    ("#2GG", "Dan", 5, 5),
]
EVERYBODY = {tag: name for tag, name, *_ in RAIDERS} | {"#2RR": "Eve"}


async def test_who_has_attacks_left_is_named_before_who_hasnt_raided(db, clan, clock):
    """Whoever has most of them first, by the limit the game gives: 5, or 6 with the bonus attack."""
    await members(db, EVERYBODY)
    await weekend(db, LIVE, RAIDERS, state="ongoing")
    assert fields(await raids(db)) == [
        ("▼ Attacks left (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5"),
        ("▼ Not raided yet (1)", "Eve"),
    ]


async def test_after_the_end_the_same_attacks_were_missed(db, clan, clock):
    await members(db, EVERYBODY)
    await weekend(db, LAST, RAIDERS)
    assert fields(await raids(db)) == [
        ("▼ Attacks missed (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5"),
        ("▼ Didn't raid (1)", "Eve"),
    ]


async def test_a_clan_whose_attacks_are_all_used_has_no_such_list(db, clan, clock):
    await members(db, {"#2PP": "Alice", "#2GG": "Dan"})
    await weekend(db, LIVE, [RAIDERS[0], RAIDERS[3]], state="ongoing")
    assert fields(await raids(db)) == []


async def test_who_has_left_the_clan_cant_attack_for_it_any_more(db, clan, clock):
    await members(db, EVERYBODY)
    await db.execute("UPDATE players SET clan_tag = '#2VV' WHERE player_tag = '#2LL'")
    await weekend(db, LIVE, RAIDERS, state="ongoing")
    await weekend(db, LAST, RAIDERS)
    running, ended = await raids(db), await raids(db, 1)
    assert fields(running)[0] == ("▼ Attacks left (1)", "Bo\\_b 4/5")
    assert fields(ended)[0] == ("▼ Attacks missed (2)", "\u0633\u0627\u0631\u0629\u200e 1/5, Bo\\_b 4/5")


# ------------------------------------------------------------------ two players of one name


async def test_raiders_with_one_name_show_their_tags(db, clan, clock):
    raiders = [("#2PP", "Alice", 6, 6), ("#2QQ", "Bob", 6, 6), ("#2LL", "Alice", 2, 5)]
    await members(db, {tag: name for tag, name, *_ in raiders})
    await weekend(db, LIVE, raiders, state="ongoing")
    e = await raids(db)
    assert code_blocks(e.description) == [
        [
            "#  ATK  LOOT    NAME",
            "1  6/6  30,000  Alice #2PP",
            "2  6/6  29,900  Bob",
            "3  2/5  29,800  Alice #2LL",
        ]
    ]
    assert fields(e) == [("▼ Attacks left (1)", "Alice (#2LL) 2/5")]


async def test_a_name_that_stands_in_the_table_too_shows_its_tag_in_the_list(db, clan, clock):
    await members(db, {"#2PP": "Alice", "#2QQ": "Alice", "#2GG": "Dan", "#2JJ": "Dan", "#2RR": "Eve"})
    await weekend(db, LIVE, [("#2PP", "Alice", 6, 6)], state="ongoing")
    e = await raids(db)
    assert "Alice #2PP\n" in e.description
    assert fields(e) == [("▼ Not raided yet (4)", "Alice (#2QQ), Dan (#2GG), Dan (#2JJ), Eve")]


async def test_a_name_makes_room_for_its_tag_on_a_small_phone(db, clan, clock):
    raiders = [("#2PPLLQQ28", "Sir Lancelot 15", 6, 6), ("#2PPLLQQ29", "Sir Lancelot 15", 6, 6)]
    raiders += [(f"#2G{n}", f"Lady Guineve {n}", 6, 6) for n in range(10, 58)]
    await members(db, {tag: name for tag, name, *_ in raiders})
    await weekend(db, LAST, raiders)
    text = (await raids(db)).description
    assert " #2PPLLQQ28\n" in text and " #2PPLLQQ29\n" in text and "Lady Guineve 10\n" in text
    assert widest(text) <= SMALL_PHONE_WIDTH
