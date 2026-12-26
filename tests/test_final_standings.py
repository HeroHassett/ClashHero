"""A finished season in /legends clan and /legends leaderboard: how the players of the clans finished it."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from test_autoboards import tracked_since

from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import season_by_id

SEASON = "2026-11-30"  # ended on December 28
LAST_DAY, NEXT_DAY = "2026-12-27", "2026-12-28"  # the reset at 05:00 UTC ends the one and begins the other
OFFICIAL = "v2-2026-12-21T05:00:00Z"  # the game names a season's final ranking after its last week
CLAN, OTHER = "#2PP", "#8QQ"
ALICE, BOB, CAROL, DAVE, EVE = "#2P", "#8P", "#9P", "#UP", "#VP"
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
    await tracked_since(db, datetime(2026, 12, 3, 19, tzinfo=UTC), CLAN, OTHER)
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


def rows(embed, heads=HEADERS):
    _, table, _ = embed.description.split("```")
    header, *lines = table.strip("\n").split("\n")
    assert header.split() == heads
    return [" ".join(line.split()) for line in lines]


async def publish(db, *finishes):
    """The game's final ranking: (tag, trophies) from the first place on."""
    items = [{"tag": tag, "rank": 7001 + i, "trophies": n} for i, (tag, n) in enumerate(finishes)]
    await ranks.store_season_finishes(db, OFFICIAL, items)


async def test_a_finished_season_shows_how_it_ended(clan):
    e = await clan_page(clan)
    assert e.title == "Season standings · Nov 30 – Dec 28, 2026" and e.author.name == "Home"
    assert rows(e) == ["1 5611 5640 2 Alice", "2 5524 5524 1 Bob"]
    assert e.footer.text == "Legend League I only · DAYS = days on record"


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


NOT_HERE = "\n-# \\* = not in the clan now"


async def moved(db, tag, *moves, clan=CLAN):
    """The joins and leaves the bot saw in a clan, the last of which says whether the player is in it."""
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES (?, ?, ?, ?)",
        [(clan, tag, kind, f"{at}+00:00") for kind, at in moves],
    )
    here = clan if moves[-1][0] == "join" else None
    await db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = ?", (here, tag))


async def read_since(db, tag):
    """The bot has read the player after the reset: that completes their last day."""
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?1, ?2, ?2, 5000, 5000)",
        (tag, NEXT_DAY),
    )


async def test_who_visits_another_clan_afterwards_keeps_their_place(clan):
    assert NOT_HERE not in (await clan_page(clan)).description
    await read_since(clan, ALICE)
    await moved(clan, ALICE, ("leave", "2026-12-28T05:20:00"))
    e = await clan_page(clan)
    assert rows(e) == ["1 5611 5640 2 Alice*", "2 5524 5524 1 Bob"]
    assert e.description.endswith("```" + NOT_HERE)
    await moved(clan, ALICE, ("join", "2026-12-28T07:00:00"))
    e = await clan_page(clan)
    assert rows(e)[0] == "1 5611 5640 2 Alice" and NOT_HERE not in e.description


async def test_who_was_there_on_the_last_day_is_listed_but_nobody_from_before(clan):
    """Players are often away over the reset itself. Carol left on Sunday evening, Dave the day before."""
    await member(clan, CAROL, "Carol", {"2026-12-26": 5600, LAST_DAY: 5700})
    await moved(clan, CAROL, ("leave", "2026-12-27T22:30:00"))
    await member(clan, DAVE, "Dave", {"2026-12-26": 5650, LAST_DAY: 5690})
    await moved(clan, DAVE, ("leave", "2026-12-27T04:59:00"))
    await member(clan, EVE, "Eve", {LAST_DAY: 5400})
    await moved(clan, EVE, ("join", "2026-12-27T10:00:00"), ("leave", "2026-12-27T11:00:00"))
    # Nobody read Carol and Eve to the end: their last battles are missing.
    assert rows(await clan_page(clan))[2:] == ["— — 5600 2 Carol*", "— — — 1 Eve*"]
    await publish(clan, (CAROL, 5655), (DAVE, 5650), (ALICE, 5611), (BOB, 5524), (EVE, 5390))
    assert rows(await clan_page(clan)) == [
        "1 5655 5655 2 Carol*",
        "2 5611 5640 2 Alice",
        "3 5524 5524 1 Bob",
        "4 5390 5390 1 Eve*",
    ]


async def test_who_leaves_before_the_bot_has_read_them_after_the_reset_has_no_place_yet(clan):
    """The game fills in the last day's missing defenses at the reset, which costs trophies."""
    await moved(clan, ALICE, ("leave", "2026-12-28T05:00:40"))
    assert rows(await clan_page(clan)) == ["1 5524 5524 1 Bob", "— — 5640 2 Alice*"]


async def test_who_went_to_another_clan_of_the_server_is_read_to_the_end(clan):
    await read_since(clan, ALICE)
    await moved(clan, ALICE, ("leave", "2026-12-27T22:30:00"))
    await moved(clan, ALICE, ("join", "2026-12-27T22:31:00"), clan=OTHER)
    assert rows(await clan_page(clan)) == ["1 5611 5640 2 Alice*", "2 5524 5524 1 Bob"]
    e = await family_page(clan)  # of both clans: she's there once, and she's there now
    assert rows(e) == ["1 5611 5640 2 Alice", "2 5524 5524 1 Bob"] and e.description.endswith("```")
    await moved(clan, ALICE, ("leave", "2026-12-28T06:00:00"), clan=OTHER)
    e = await family_page(clan)
    assert rows(e)[0] == "1 5611 5640 2 Alice*"
    assert e.description.endswith("\n-# \\* = not in the clans now")


async def steps(db, read) -> int:
    """How much work the season's standings of Alice and Bob are for the database, on any computer. All other
    queries wait meanwhile."""
    done = []
    await db.conn.set_progress_handler(lambda: done.append(1), 1)
    assert len(await read(db, [CLAN], season_by_id(SEASON))) == 2
    await db.conn.set_progress_handler(None, 1)
    return len(done)


@pytest.mark.parametrize("read", [repo.final_standings, repo.final_trophies])
async def test_the_standings_dont_look_through_the_players_of_other_clans(clan, read):
    """The bot knows those of every server."""
    alone = await steps(clan, read)
    for i in range(500):
        await member(clan, f"#{i}", "Other", {LAST_DAY: 5000}, OTHER)
        await moved(clan, f"#{i}", ("join", "2026-12-27T20:00:00"), clan=OTHER)
    assert await steps(clan, read) - alone < 500  # not even one step for each of them


@pytest.mark.parametrize("read", [repo.final_standings, repo.final_trophies])
async def test_the_standings_dont_look_through_all_later_visits_for_each_visitor(clan, read):
    """Some clans have thousands a year: the oldest season took half a second."""

    async def with_visitors(numbers) -> int:
        for i in numbers:
            await member(clan, f"#{i}", "Visitor", {LAST_DAY: 5000})
            await moved(clan, f"#{i}", ("join", "2026-12-29T12:00:00"), ("leave", "2026-12-29T13:00:00"))
        return await steps(clan, read)

    few, twice_as_many = await with_visitors(range(150)), await with_visitors(range(150, 300))
    assert twice_as_many < 2.5 * few  # not four times the work


async def test_a_season_from_before_the_clan_was_followed_has_the_members_of_now(clan):
    """Nobody knows who was there. Alice left after the clan was added."""
    await read_since(clan, ALICE)
    await moved(clan, ALICE, ("leave", "2026-12-30T12:00:00"))
    await tracked_since(clan, datetime(2026, 12, 29, 12, tzinfo=UTC), CLAN, OTHER)
    await publish(clan, (ALICE, 5611), (BOB, 5524))
    e = await clan_page(clan)
    assert rows(e) == ["1 5524 5524 1 Bob"]
    assert e.footer.text.startswith("Today's members · Legend League I only")
    e = await family_page(clan)
    assert e.footer.text.startswith("Today's members of 2 clans · Legend League I only")


async def test_a_season_whose_days_are_deleted_has_the_members_of_now(clan):
    """The joins and leaves of that time are deleted with them, so a later one would tell wrong things."""
    await publish(clan, (ALICE, 5611), (BOB, 5524))
    await moved(clan, ALICE, ("leave", "2028-03-01T12:00:00"))
    await clan.execute("DELETE FROM legend_days")
    assert rows(await clan_page(clan), ["#", "CUPS", "NAME"]) == ["1 5524 Bob"]


async def test_peak_and_days_are_left_out_when_most_players_have_none(clan):
    """In a season from before the bot followed them there's hardly anything but dashes."""
    await member(clan, CAROL, "Carol", {})
    await member(clan, DAVE, "Dave", {})
    await publish(clan, (CAROL, 5703), (ALICE, 5611), (DAVE, 5600), (BOB, 5524))
    e = await clan_page(clan)  # half of them have some
    assert rows(e) == ["1 5703 — — Carol", "2 5611 5640 2 Alice", "3 5600 — — Dave", "4 5524 5524 1 Bob"]
    assert e.footer.text == "Legend League I only · DAYS = days on record"
    await member(clan, EVE, "Eve", {})
    await publish(clan, (CAROL, 5703), (ALICE, 5611), (DAVE, 5600), (BOB, 5524), (EVE, 5390))
    e = await clan_page(clan)
    assert rows(e, ["#", "CUPS", "NAME"]) == [
        "1 5703 Carol",
        "2 5611 Alice",
        "3 5600 Dave",
        "4 5524 Bob",
        "5 5390 Eve",
    ]
    assert e.footer.text == "Legend League I only"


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


@pytest.mark.parametrize("page", [clan_page, family_page])
async def test_todays_pages_say_at_what_hour_the_season_ends(clan, page):
    """For America that's midnight or the evening before, so the date alone looked like a day too many."""
    [end] = (await page(clan, None)).fields
    at = int(datetime(2027, 1, 25, 5, tzinfo=UTC).timestamp())
    assert (end.name, end.value) == ("Season ends", f"<t:{at}:F> (<t:{at}:R>)")


async def test_the_final_standings_of_several_clans(clan):
    await member(clan, CAROL, "Carol", {LAST_DAY: 5570}, clan=OTHER)
    e = await family_page(clan)
    assert e.title == "Season standings · Nov 30 – Dec 28, 2026" and not e.fields
    assert [r.split()[-1] for r in rows(e)] == ["Alice", "Carol", "Bob"]
    assert e.footer.text.startswith("2 clans · Legend League I only")
    e = await family_page(clan, clans=OTHER)
    assert [r.split()[-1] for r in rows(e)] == ["Carol"]
    assert e.footer.text.startswith("Legend League I only")


async def test_a_season_without_a_recorded_finish(clan):
    e = await clan_page(clan, "2026-11-02")
    assert e.title == "Season standings · Nov 2 – Nov 30, 2026"
    assert e.description == "No finishes in Legend League I recorded for this clan."
    assert e.footer.text is None
    e = await family_page(clan, "2026-11-02")
    assert e.description == "No finishes in Legend League I recorded for these clans."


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
    assert await offered(page, clan, clan="#LLL") == [running, last]  # not a clan of this server
    assert await offered(family, clan) == [running, last, first]
    assert await offered(family, clan, clans=OTHER) == [running, first]
    assert await offered(family, clan, "dec 28,") == [last]
    assert await offered(family, clan, "December") == [running, last]


async def test_seasons_of_which_only_the_games_final_ranking_is_stored_are_offered_too(clan):
    """They're from before the bot followed the clan, and the page has their final standings."""
    finish = {"tag": ALICE, "rank": 7001, "trophies": 5300}
    await ranks.store_season_finishes(clan, "v2-2026-10-26T05:00:00Z", [finish])
    await ranks.store_season_finishes(clan, "v2-2026-09-28T05:00:00Z", [{**finish, "tag": CAROL}])
    running, last, older = "Dec 28 – Jan 25, 2027", "Nov 30 – Dec 28, 2026", "Oct 5 – Nov 2, 2026"
    page = cog.Legends.legends_clan
    assert await offered(page, clan, clan=CLAN) == [running, last, older]
    assert await offered(page, clan, clan=OTHER) == [running]
    assert rows(await clan_page(clan, "2026-10-05"), ["#", "CUPS", "NAME"]) == ["1 5300 Alice"]
