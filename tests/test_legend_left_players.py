"""The legend pages of a player who has left the linked clans: nobody reads them any more, so only the nightly
rankings know how they go on. Every page shows the same count, and nothing nobody knows."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.services.emojis import EMOJIS

TAG = "#2PQ8VLYC0"
SEASON, NEXT_SEASON = "2026-11-30", "2026-12-28"
TODAY = "2026-12-24"  # a Thursday


@pytest.fixture
async def left(db, monkeypatch):
    """Alice: last read on December 4 with 5,146 trophies, in the nightly rankings until December 20."""

    async def no_icon():
        return None

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    now_is(monkeypatch, f"{TODAY}T10:25")
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
        "VALUES (?, 'Alice', 17, 5146, 'Legend League I', '2026-12-04T09:49:54+00:00')",
        (TAG,),
    )
    await recorded(db, "2026-12-03", 5100, 5120)
    await recorded(db, "2026-12-04", 5120, 4963)
    for day, rank, trophies in (("2026-12-19", 6654, 5032), ("2026-12-20", 10000, 4910)):
        await ranks.store_full_ranking(db, day, [(TAG, rank, trophies)])
    return db


def now_is(monkeypatch, time: str) -> None:
    monkeypatch.setattr(cog, "_now", lambda: datetime.fromisoformat(time).replace(tzinfo=UTC))


async def recorded(db, day: str, start: int, end: int | None, season: str = SEASON) -> None:
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, ?, ?, ?)",
        (TAG, day, season, start, end),
    )


@pytest.fixture
def drawn(monkeypatch):
    """What the last image of each kind was drawn from."""
    seen = {}

    def season(card):
        seen["season"] = card
        return b""

    def keep(kind):
        def draw(**kwargs):
            seen[kind] = NS(**kwargs)
            return b""

        return draw

    monkeypatch.setattr(cards, "render_legend_season", season)
    monkeypatch.setattr(cards, "render_legend_day", keep("day"))
    monkeypatch.setattr(cards, "render_ranked_week", keep("week"))
    monkeypatch.setattr(cards, "render_legend_armies", keep("armies"))
    return seen


async def page(db, view: str, day: str = TODAY):
    embed, _ = await cog.render_legend_view(NS(db=db), None, view, TAG, day)
    return embed


def trophies_in(embed) -> int | None:
    """The trophies in the line under the player's name."""
    found = re.search(r"\*\*([\d,]+)\*\* trophies", embed.description)
    return int(found[1].replace(",", "")) if found else None


async def counts(db, drawn, day: str = TODAY) -> set[int | None]:
    """The player's trophies now: on /legends logs, in the text of both pages and on the card under each, and
    on today's card."""
    out = set()
    for view in ("day", "season"):
        out.add(trophies_in(await page(db, view, day)))
        out.add(drawn["season"].trophies)
    await cog._day_reply(NS(db=db), TAG, day, None)
    return out | {drawn["day"].trophies}


# ------------------------------------------------------------------ the newest count


async def test_every_page_has_the_newest_count_of_the_season(left, drawn):
    """The last night that had them was days ago: still newer than their last read."""
    assert await counts(left, drawn) == {4910}


async def test_todays_top_200_is_newer_than_last_night(left, drawn):
    await ranks.store_rankings(left, [{"tag": TAG, "rank": 150, "trophies": 5633}], TODAY, cog._now())
    assert await counts(left, drawn) == {5633}


async def test_last_seasons_count_is_over_with_it(left, drawn, monkeypatch):
    """Everyone starts a season at 5000, so nobody knows their count until its first night."""
    now_is(monkeypatch, f"{NEXT_SEASON}T10:25")
    assert await counts(left, drawn, NEXT_SEASON) == {None}
    await ranks.store_full_ranking(left, NEXT_SEASON, [(TAG, 7000, 5020)])
    now_is(monkeypatch, "2026-12-29T10:25")
    assert await counts(left, drawn, "2026-12-29") == {5020}


async def test_a_player_read_in_the_new_season_has_that_count(left, drawn, monkeypatch):
    now_is(monkeypatch, f"{NEXT_SEASON}T10:25")
    read = f"{NEXT_SEASON}T10:24:00+00:00"
    await left.execute("UPDATE players SET trophies = 5000, updated_at = ?", (read,))
    assert await counts(left, drawn, NEXT_SEASON) == {5000}


# ------------------------------------------------------------------ the league


@pytest.fixture
async def back_in_legend_one(left):
    """Alice was last read on December 18, in Legend League II, and is in the ranking of Legend League I
    again since that Monday's reset."""
    await left.execute("DELETE FROM legend_day_full_ranks")
    await left.execute(
        "UPDATE players SET trophies = 1386, league = 'Legend League II', updated_at = "
        "'2026-12-18T09:45:08+00:00'"
    )
    await recorded(left, "2026-12-18", 1340, 1386)
    for day, rank, trophies in (("2026-12-21", 8663, 4998), ("2026-12-23", 5393, 5081)):
        await ranks.store_full_ranking(left, day, [(TAG, rank, trophies)])
    return left


async def test_a_count_from_the_ranking_stands_beside_its_league(back_in_legend_one, drawn, monkeypatch):
    """Only players in Legend League I are in the nightly ranking."""
    icons = {"lt_legend_league_i": "<:one:1>", "lt_legend_league_ii": "<:two:2>"}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    for view in ("day", "season"):
        embed = await page(back_in_legend_one, view)
        assert "<:one:1> **5,081** trophies" in embed.description
        assert "<:two:2>" not in embed.description
        assert (drawn["season"].league, drawn["season"].trophies) == ("Legend League I", 5081)
    assert (await page(back_in_legend_one, "day")).author.name == "LEGEND LEAGUE I · TODAY"


async def test_days_only_the_ranking_knows_are_legend_one_days(back_in_legend_one, drawn):
    """Each with the day card and its Yesterday button; the days up to the last read keep their week."""
    bot = NS(db=back_in_legend_one)
    for day, weekly in ((TODAY, False), ("2026-12-23", False), ("2026-12-20", True), ("2026-12-18", True)):
        drawn.clear()
        card = await cog.stored_day_card(bot, TAG, day, None)
        assert (card.weekly, list(drawn)) == (weekly, ["week" if weekly else "day"]), day
    embed = await page(back_in_legend_one, "day", "2026-12-18")
    assert embed.author.name.startswith("LEGEND LEAGUE II · WEEK")


@pytest.mark.parametrize(
    ("last_read", "league"),
    [("2026-12-23T10:25", "Legend League I"), ("2026-12-24T05:02", "Legend League II")],
)
async def test_a_new_read_tells_the_league_again(back_in_legend_one, last_read, league):
    """The last ranking is that of December 23, read shortly before 05:00 on the 24th."""
    await back_in_legend_one.execute("UPDATE players SET updated_at = ?", (f"{last_read}:00+00:00",))
    assert await repo.player_league(back_in_legend_one, TAG) == league
