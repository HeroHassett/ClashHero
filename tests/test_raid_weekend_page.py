"""/capital raids: which Raid Weekend the page shows, who raided in it, and who still can."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_capital import interaction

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
        [(clan, begun, *raider, 30000 - 1000 * i) for i, raider in enumerate(raiders)],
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
