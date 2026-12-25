"""/capital history: what somebody did in the Raid Weekends that are stored, for each of their accounts."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_capital import interaction
from test_name_last_tables import code_blocks
from test_phone_tables import widest

from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.cogs.capital import Capital
from clashhero.utils.fmt import ts

ACCOUNTS = {"#2PP": "Alice", "#2QQ": "Alina", "#2LL": "Alfred"}  # Robin's
LAST = datetime(2026, 12, 18, 7, tzinfo=UTC)  # the latest weekend that's over


@pytest.fixture
def clock(monkeypatch):
    """The time the page reads (``clock.now``): the Tuesday after that weekend."""
    hand = NS(now=datetime(2026, 12, 22, 12, tzinfo=UTC))
    for module in ("utils.seasons", "cogs.capital"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: hand.now)
    return hand


async def links(db, accounts) -> None:
    for tag, name in accounts.items():
        await db.execute(
            "INSERT INTO players (player_tag, name, updated_at) VALUES (?, ?, 'x')",
            (tag, name),
        )
        await db.link_player(tag, 1)


async def raided(db, accounts, weeks: int, latest: datetime = LAST) -> None:
    """Each account looted 20,000 with 6 attacks in each of the ``weeks`` weekends up to ``latest``."""
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#2CC', ?, ?, ?, 6, 6, 20000)",
        [
            ((latest - timedelta(weeks=week)).isoformat(), tag, name)
            for week in range(weeks)
            for tag, name in accounts.items()
        ],
    )


async def history(db, player: str | None = None, user=None):
    """The embed that Robin gets."""
    inter, bot = interaction(db, guild_id=1)
    inter.user = NS(id=1, display_name="Rob_in")
    await Capital.history.callback(Capital(bot), inter, player, user)
    return inter.response.sent[0]["embed"]


async def test_every_account_counts_in_every_weekend(db, clock):
    await links(db, ACCOUNTS)
    await raided(db, ACCOUNTS, weeks=5)
    e = await history(db)
    head = e.description.split("\n")[:2]
    assert head == ["Raid history · **5** Raid Weekends", "**90** attacks · **300,000** Capital Gold"]
    assert e.description.count("20,000") == 15


async def test_a_long_history_lists_the_latest_weekends_and_counts_them_all(db, clock):
    await links(db, {"#2PP": "Alice"})
    await raided(db, {"#2PP": "Alice"}, weeks=12)
    whole = (await history(db)).description
    assert whole.startswith(
        "Raid history · **12** Raid Weekends\n**72** attacks · **240,000** Capital Gold\n```"
    )
    await raided(db, {"#2PP": "Alice"}, weeks=2, latest=LAST - timedelta(weeks=12))
    head, table = (await history(db)).description.split("\n```\n", 1)
    assert head.split("\n") == [
        "Raid history · **14** Raid Weekends",
        "**84** attacks · **280,000** Capital Gold",
        "-# The latest **12** are listed.",
    ]
    assert table.count("20,000") == 12


@pytest.mark.parametrize("weeks", [12, 16])
async def test_a_table_too_long_for_a_message_still_counts_everything(db, clock, weeks):
    """It says at its end how much is missing, also of the weekends that wouldn't be listed anyway."""
    many = {f"#2P{a}{b}": f"Alice {a}{b}" for a in "PYLQG" for b in "PYLQG"}
    await links(db, many)
    await raided(db, many, weeks=weeks)
    text = (await history(db)).description
    assert f"**{weeks}** Raid Weekends\n**{150 * weeks:,}** attacks · **{weeks * 500_000:,}** Cap" in text
    shown = text.count("20,000")
    assert len(text) <= 4096 and text.endswith(f"… and {25 * weeks - shown} more")
    assert "are listed" not in text


async def test_the_weekend_stands_once_above_its_accounts(db, clock):
    await links(db, ACCOUNTS)
    await raided(db, ACCOUNTS, weeks=2)
    [table] = code_blocks((await history(db)).description)
    assert table == [
        "ATK  LOOT    NAME",
        "Dec 18 – 21",
        "6/6  20,000  Alfred",  # equal ones always in the same order
        "6/6  20,000  Alice",
        "6/6  20,000  Alina",
        "Dec 11 – 14",
        "6/6  20,000  Alfred",
        "6/6  20,000  Alice",
        "6/6  20,000  Alina",
    ]


async def test_one_account_has_the_weekends_in_a_column(db, clock):
    await links(db, {"#2PP": "Alice"})
    await raided(db, {"#2PP": "Alice"}, weeks=2)
    [table] = code_blocks((await history(db)).description)
    assert table == ["WEEKEND      ATK  LOOT", "Dec 18 – 21  6/6  20,000", "Dec 11 – 14  6/6  20,000"]


@pytest.mark.parametrize("accounts", [1, 3])
async def test_a_weekend_of_another_year_says_which(db, clock, accounts):
    mine = dict(list(ACCOUNTS.items())[:accounts])
    await links(db, mine)
    await raided(db, mine, weeks=2, latest=datetime(2027, 1, 1, 7, tzinfo=UTC))
    clock.now = datetime(2027, 1, 5, tzinfo=UTC)
    text = (await history(db)).description
    assert "Dec 25 – 28, 2026" in text and "Jan 1 – 4" in text and "Jan 1 – 4, " not in text


@pytest.mark.parametrize("accounts", [1, 3])
async def test_the_history_fits_a_small_phone(db, clock, accounts):
    long = dict(
        list({"#2PP": "Sir Lancelot 15", "#2QQ": "江" * 15, "#2LL": "Lady Guinevere!"}.items())[:accounts]
    )
    await links(db, long)
    await raided(db, long, weeks=8)  # one of them from October 30 to November 2
    clock.now = datetime(2027, 2, 1, tzinfo=UTC)
    text = (await history(db)).description
    assert "Oct 30 – Nov 2, 2026" in text and widest(text) <= SMALL_PHONE_WIDTH


async def test_accounts_with_one_name_show_their_tags(db, clock):
    twins = {"#2PP": "Alice", "#2QQ": "Alice", "#2LL": "Alfred"}
    await links(db, twins)
    await raided(db, twins, weeks=1)
    text = (await history(db)).description
    assert "Alice #2PP\n" in text and "Alice #2QQ\n" in text and "Alfred\n" in text


@pytest.mark.parametrize("weeks", [0, 1])
async def test_the_title_says_whose_history_it_is(db, clock, weeks):
    """Also without any raids."""
    await links(db, {"#2PP": "Al_ice"})
    await raided(db, {"#2PP": "Al_ice"}, weeks)
    for player in (None, "#2PP"):
        one = await history(db, player)
        assert one.title == "Al\\_ice (#2PP)" and one.url.endswith("tag=2PP")
    await links(db, {"#2QQ": "Alina"})
    several = await history(db)
    assert several.title == "Rob\\_in (2 accounts)" and several.url is None
    if not weeks:
        assert one.description == several.description == "Raid history\nNo raids recorded yet."


async def test_the_history_of_somebody_else_has_their_name(db, clock):
    for tag in ("#2GG", "#2JJ"):
        await db.link_player(tag, 2)
    assert (await history(db, user=NS(id=2, display_name="S_am"))).title == "S\\_am (2 accounts)"


async def test_a_weekend_that_is_on_is_named(db, clock):
    """Or its row looks like a finished one with an attack missed."""
    await links(db, {"#2PP": "Alice"})
    await raided(db, {"#2PP": "Alice"}, weeks=2, latest=LAST + timedelta(weeks=1))
    line = f"Dec 25 – 28 is still on, ends {ts(datetime(2026, 12, 28, 7, tzinfo=UTC))}"
    clock.now = datetime(2026, 12, 27, 12, tzinfo=UTC)
    assert (await history(db)).description.split("\n")[2] == line
    clock.now = datetime(2026, 12, 28, 7, tzinfo=UTC)
    assert "still on" not in (await history(db)).description


async def test_the_history_says_when_it_was_made(db, clock):
    await links(db, ACCOUNTS)
    await raided(db, ACCOUNTS, weeks=1)
    assert (await history(db)).timestamp is not None
