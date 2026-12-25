"""A finished season in /legends clan and /legends leaderboard: how today's members finished it."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from clashhero.cogs import legends as cog
from clashhero.repos import ranks
from clashhero.utils.resolve import ResolveError

SEASON = "2026-11-30"  # ended on December 28
LAST_DAY = "2026-12-27"
OFFICIAL = "v2-2026-12-21T05:00:00Z"  # the game names a season's final ranking after its last week
CLAN, OTHER = "#2PP", "#8QQ"
ALICE, BOB, CAROL, DAVE = "#2P", "#8P", "#9P", "#UP"
HEADERS = ["#", "CUPS", "PEAK", "DAYS", "NAME"]
NOT_FINAL = (
    "⏱️ **Not final yet.** The game hasn't published its final ranking. These are the bot's own numbers.\n"
)


async def member(db, tag, name, days, clan=CLAN, season=SEASON):
    """A Legend League I player of today, back at 5,000, and the trophies at the end of each stored day."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, ?, 18, 5000, 'Legend League I', ?, 'x')",
        (tag, name, clan),
    )
    await db.executemany(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, ?, 5000, ?)",
        [(tag, day, season, end) for day, end in days.items()],
    )


@pytest.fixture
async def clan(db, monkeypatch):
    """December 28 at noon, seven hours into the new season: Alice and Bob finished the last one."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 28, 12, tzinfo=UTC))
    for tag, name in ((CLAN, "Home"), (OTHER, "Away")):
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
        await db.add_guild_clan(1, tag)
    await member(db, BOB, "Bob", {LAST_DAY: 5524})
    await member(db, ALICE, "Alice", {"2026-12-26": 5640, LAST_DAY: 5611})
    return db


class FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)


def fake_interaction(db, **typed):
    return NS(
        client=NS(db=db),
        guild_id=1,
        channel_id=10,
        user=NS(id=1),
        namespace=NS(**typed),
        response=FakeResponse(),
    )


async def run(command, db, clans, season=None):
    interaction = fake_interaction(db)
    await command.callback(cog.Legends(interaction.client), interaction, clans, season)
    [message] = interaction.response.sent
    return message["embed"]


async def clan_page(db, season=SEASON, clan=CLAN):
    return await run(cog.Legends.legends_clan, db, clan, season)


async def family_page(db, season=SEASON, clans=None):
    return await run(cog.Legends.legends_leaderboard, db, clans, season)


def rows(embed):
    _, table, _ = embed.description.split("```")
    header, *lines = table.strip("\n").split("\n")
    assert header.split() == HEADERS
    return [" ".join(line.split()) for line in lines]


async def publish(db, *finishes):
    """The game's final ranking: (tag, trophies) from the first place on."""
    items = [{"tag": tag, "rank": 7001 + i, "trophies": n} for i, (tag, n) in enumerate(finishes)]
    await ranks.store_season_finishes(db, OFFICIAL, items)


async def test_a_finished_season_shows_how_it_ended(clan):
    e = await clan_page(clan)
    assert e.title == "Season standings · Nov 30 – Dec 28, 2026" and e.author.name == "Home"
    assert rows(e) == ["1 5611 5640 2 Alice", "2 5524 5524 1 Bob"]
    assert e.footer.text == "Today's members · Legend League I only"


@pytest.mark.parametrize("page", [clan_page, family_page])
async def test_only_the_games_final_ranking_makes_the_standings_final(clan, page):
    e = await page(clan)
    assert e.title == "Season standings · Nov 30 – Dec 28, 2026"
    assert e.description.startswith(NOT_FINAL + "```")
    await publish(clan, (ALICE, 5611), (BOB, 5524))
    e = await page(clan)
    assert e.title == "Final standings · Nov 30 – Dec 28, 2026" and e.description.startswith("```")


async def test_who_wasnt_recorded_to_the_end_has_no_place(clan):
    await member(clan, CAROL, "Carol", {"2026-12-19": 5700, "2026-12-20": 5650})
    assert rows(await clan_page(clan))[2:] == ["— — 5700 2 Carol"]


async def test_who_finished_in_another_league_isnt_listed(clan):
    # the leagues below count a week's trophies from 0; Dave was promoted after the reset
    await member(clan, DAVE, "Dave", {"2026-12-20": 1980, LAST_DAY: 2310})
    assert [r.split()[-1] for r in rows(await clan_page(clan))] == ["Alice", "Bob"]


async def test_the_games_final_ranking_decides_once_its_stored(clan):
    await member(clan, CAROL, "Carol", {"2026-12-20": 5650})
    await member(clan, DAVE, "Dave", {})
    await publish(clan, (CAROL, 5703), (DAVE, 5608), (ALICE, 5608))
    e = await clan_page(clan)
    # Bob isn't in it: he finished in another league. Equal trophies are in the game's order.
    assert rows(e) == ["1 5703 5703 1 Carol", "2 5608 — — Dave", "3 5608 5640 2 Alice"]
    assert "700" not in str(e.to_dict())  # no global ranks on this page


@pytest.mark.parametrize("season", [None, "2026-12-28", "2027-01-10"])
async def test_the_running_season_is_todays_board(clan, season):
    e = await clan_page(clan, season)
    assert e.title == "Legends today" and "5611" not in e.description and e.footer.text is None
    e = await family_page(clan, season)
    assert e.title == "Family legend leaderboard" and [f.name for f in e.fields] == ["Season ends"]


async def test_the_final_standings_of_several_clans(clan):
    await member(clan, CAROL, "Carol", {LAST_DAY: 5570}, clan=OTHER)
    e = await family_page(clan)
    assert e.title == "Season standings · Nov 30 – Dec 28, 2026" and not e.fields
    assert [r.split()[-1] for r in rows(e)] == ["Alice", "Carol", "Bob"]
    assert e.footer.text == "Today's members of 2 clans · Legend League I only"
    e = await family_page(clan, clans=OTHER)
    assert [r.split()[-1] for r in rows(e)] == ["Carol"]
    assert e.footer.text == "Today's members · Legend League I only"


async def test_a_season_without_a_recorded_finish(clan):
    e = await clan_page(clan, "2026-11-02")
    assert e.title == "Season standings · Nov 2 – Nov 30, 2026"
    assert e.description == "No finishes in Legend League I recorded for today's members."
    assert e.footer.text is None


@pytest.mark.parametrize("page", [clan_page, family_page])
@pytest.mark.parametrize("season", ["last one", "2027-02-01", "9999-12-31"])
async def test_a_season_that_cant_be_shown(clan, page, season):
    with pytest.raises(ResolveError, match="Pick a season from the list, or type a date like 2026-11-02"):
        await page(clan, season)


async def offered(command, db, current="", **typed):
    choices = await command._params["season"].autocomplete(fake_interaction(db, **typed), current)
    return [c.name for c in choices]


async def test_the_seasons_offered_are_those_of_the_clans(clan):
    await member(clan, CAROL, "Carol", {"2026-11-29": 5300}, clan=OTHER, season="2026-11-02")
    running, last, first = "Dec 28 – Jan 25, 2027", "Nov 30 – Dec 28, 2026", "Nov 2 – Nov 30, 2026"
    page, family = cog.Legends.legends_clan, cog.Legends.legends_leaderboard
    assert await offered(page, clan, clan=CLAN) == [running, last]
    assert await offered(page, clan, clan=OTHER) == [running, first]
    assert await offered(page, clan) == [running, last, first]  # no clan picked yet: all the server's
    assert await offered(page, clan, clan="#LLL") == []  # not a clan of this server
    assert await offered(family, clan) == [running, last, first]
    assert await offered(family, clan, clans=OTHER) == [running, first]
    assert await offered(family, clan, "dec 28,") == [last]
