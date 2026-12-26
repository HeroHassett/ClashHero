"""The legend pages of a player who has left the linked clans while the Clash API is down (else they're read
live, see test_legend_not_followed): only the nightly rankings know how they went on. Every page shows the
same count, and nothing nobody knows."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import coc
import pytest
from test_legend_not_followed import Api
from test_legend_phone_tables import week_rows

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.services.emojis import EMOJIS
from clashhero.utils.ranked import LEGEND_ONE_LOWEST
from clashhero.utils.seasons import ranked_week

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


def bot_without_api(db):
    return NS(db=db, coc=Api(error=coc.Maintenance()))


async def page(db, view: str, day: str = TODAY):
    embed, _ = await cog.render_legend_view(bot_without_api(db), None, view, TAG, day)
    return embed


def trophies_in(embed) -> int | None:
    """The trophies in the line under the player's name."""
    found = re.search(r"\*\*([\d,]+)\*\* trophies", embed.description)
    return int(found[1].replace(",", "")) if found else None


async def counts(db, drawn, day: str = TODAY) -> set[int | None]:
    """The player's trophies now: on /legends logs, in the text of the season page and on the card under both
    pages, and on today's card."""
    out = set()
    for view in ("day", "season"):
        embed = await page(db, view, day)
        out.add(drawn["season"].trophies)
    out.add(trophies_in(embed))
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
    for view, day in (("day", "2026-12-23"), ("season", TODAY)):
        embed = await page(back_in_legend_one, view, day)
        assert "<:one:1> **5,081** trophies" in embed.description
        assert "<:two:2>" not in embed.description
        assert (drawn["season"].league, drawn["season"].trophies) == ("Legend League I", 5081)
    embed = await page(back_in_legend_one, "day", "2026-12-23")
    assert embed.footer.text.startswith("LEGEND LEAGUE I · DEC 23")  # its place above has the notice


async def test_days_only_the_ranking_knows_are_legend_one_days(back_in_legend_one, drawn):
    """Each with the day card and its Yesterday button; the days up to the last read keep their week."""
    bot = NS(db=back_in_legend_one)
    for day, weekly in ((TODAY, False), ("2026-12-23", False), ("2026-12-20", True), ("2026-12-18", True)):
        drawn.clear()
        card = await cog.stored_day_card(bot, TAG, day, None)
        assert (card.weekly, list(drawn)) == (weekly, ["week" if weekly else "day"]), day
    embed = await page(back_in_legend_one, "day", "2026-12-18")
    assert embed.footer.text.startswith("LEGEND LEAGUE II · WEEK")


@pytest.mark.parametrize(
    ("last_read", "league"),
    [("2026-12-23T10:25", "Legend League I"), ("2026-12-24T05:02", "Legend League II")],
)
async def test_a_new_read_tells_the_league_again(back_in_legend_one, last_read, league):
    """The last ranking is that of December 23, read shortly before 05:00 on the 24th."""
    await back_in_legend_one.execute("UPDATE players SET updated_at = ?", (f"{last_read}:00+00:00",))
    assert await repo.player_league(back_in_legend_one, TAG) == league


# ------------------------------------------------------------------ days nobody recorded

NO_BATTLES, NO_BATTLES_WEEK = "No battles recorded for this day.", "No battles recorded for this week."
NO_RECORD = "ClashHero has no record of **Alice**"


def made_up(embed) -> list[str]:
    """What a page says about battles that nobody recorded: that there were none."""
    texts = [embed.description, embed.footer.text or "", *(f"{f.name}: {f.value}" for f in embed.fields)]
    text = "\n".join(texts).replace("**", "")
    return re.findall(r"\b0/\d+|[+-]0\b|· 0\b|\b0 \(|Net:? 0|No \w+ yet|\binferred\b", text)


async def test_a_day_only_the_ranking_knows(left, drawn):
    """December 20 has its trophies and ranks, and nothing about its battles."""
    card = await cog.stored_day_card(NS(db=left), TAG, "2026-12-20", None)
    day = drawn["day"]
    assert (day.bod, day.bod_rank, day.eod, day.eod_rank) == (5032, 6654, 4910, 10000)
    assert (day.tracked, card.note) == (False, f"ℹ️ {NO_BATTLES}")
    embed = await page(left, "day", "2026-12-20")
    assert trophies_in(embed) == 4910 and "5032 → 4910" in embed.description
    assert embed.description.count(NO_BATTLES) == 1 and not made_up(embed)
    assert embed.footer.text == "LEGEND LEAGUE I · DEC 20 · Dec 20"


@pytest.mark.parametrize(
    ("day", "night_before", "began"),
    [
        ("2026-12-16", 4910, 4910),
        ("2026-12-14", 5210, 5210),
        ("2026-12-14", 4910, 5000),  # Monday's reset lifts everyone below 5000
        ("2026-11-30", 5210, 5000),  # everyone starts a season at 5000
        ("2026-12-16", None, None),
    ],
)
async def test_where_a_day_nobody_recorded_began(left, drawn, day, night_before, began):
    if night_before is not None:
        before = (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()
        await ranks.store_full_ranking(left, before, [(TAG, 700, night_before)])
    await ranks.store_full_ranking(left, day, [(TAG, 800, 5046)])
    await cog._day_reply(NS(db=left), TAG, day, None)
    assert (drawn["day"].bod, drawn["day"].eod) == (began, 5046)


async def test_the_day_after_the_last_recorded_one_begins_where_that_ended(left, drawn):
    await ranks.store_full_ranking(left, "2026-12-05", [(TAG, 9000, 4990)])
    await cog._day_reply(NS(db=left), TAG, "2026-12-05", None)
    assert (drawn["day"].bod, drawn["day"].eod) == (4963, 4990)


async def test_today_of_a_player_nobody_reads(left, drawn):
    await ranks.store_full_ranking(left, "2026-12-23", [(TAG, 606, 5324)])
    card = await cog.stored_day_card(NS(db=left), TAG, TODAY, None)
    day = drawn["day"]
    assert (day.eod, day.eod_rank, day.trophies) == (5324, 606, 5324)
    assert (day.tracked, card.note) == (False, f"ℹ️ {NO_BATTLES}")
    assert (await page(left, "day")).description.startswith(f"{NO_RECORD} on Dec 24.")


async def test_today_of_a_new_member(left, drawn):
    """ClashHero often meets them in the middle of a day, so its start isn't where the night before ended."""
    await ranks.store_full_ranking(left, "2026-12-23", [(TAG, 7000, 5057)])
    await recorded(left, TODAY, 5288, 5089)
    await cog._day_reply(NS(db=left), TAG, TODAY, None)
    assert (drawn["day"].eod, drawn["day"].eod_rank) == (5057, 7000)


async def test_a_day_nobody_knows(left, drawn):
    card = await cog.stored_day_card(NS(db=left), TAG, "2026-12-10", None)
    day = drawn["day"]
    assert (day.bod, day.bod_rank, day.eod, day.eod_rank, day.tracked) == (None, None, None, None, False)
    assert card.note == f"ℹ️ {NO_BATTLES}"
    embed = await page(left, "day", "2026-12-10")
    assert embed.description.startswith(f"{NO_RECORD} on Dec 10.")


async def test_a_player_only_the_ranking_knows(db, drawn, monkeypatch):
    """ClashHero has never read them itself, so it doesn't even know their name, but the ranking says their
    league."""
    monkeypatch.setattr(EMOJIS, "_by_name", {"lt_legend_league_i": "<:one:1>"})
    now_is(monkeypatch, f"{TODAY}T10:25")
    for day, rank, trophies in (("2026-12-22", 1600, 5190), ("2026-12-23", 1553, 5231)):
        await ranks.store_full_ranking(db, day, [(TAG, rank, trophies)])
    embed = await page(db, "season")
    assert embed.title == TAG and "<:one:1> **5,231** trophies on Dec 23" in embed.description
    assert (drawn["season"].league, drawn["season"].trophies) == ("Legend League I", 5231)
    embed = await page(db, "day", "2026-12-23")
    assert "<:one:1> **5,231** trophies" in embed.description and "5190 → 5231" in embed.description
    for kind in ("def", "att"):
        assert "**5,231**" in (await page(db, kind, "2026-12-23")).description
    for view in ("day", "def", "att"):
        assert "has no record of" in (await page(db, view)).description


async def test_armies_of_a_day_nobody_recorded(left, drawn):
    for kind in ("def", "att"):
        embed = await page(left, kind, "2026-12-20")
        armies = drawn["armies"]
        assert (armies.trophies, armies.total, armies.count) == (4910, None, None)
        assert "**4,910**" in embed.description and not made_up(embed)


@pytest.fixture
async def left_in_a_weekly_league(left):
    """Alice was last read on December 18, in Legend League II: nobody knows her count of this week."""
    await left.execute("DELETE FROM legend_day_full_ranks")
    await left.execute(
        "UPDATE players SET trophies = 812, league = 'Legend League II', updated_at = "
        "'2026-12-18T09:45:08+00:00'"
    )
    await recorded(left, "2026-12-18", 780, 812)
    return left


async def test_a_week_nobody_recorded(left_in_a_weekly_league, drawn):
    bot = NS(db=left_in_a_weekly_league)
    card = await cog.stored_day_card(bot, TAG, TODAY, None)
    week = drawn["week"]
    assert (week.trophies, week.tracked, card.note) == (None, False, f"ℹ️ {NO_BATTLES_WEEK}")
    embed = await page(bot.db, "day")
    assert embed.description.startswith(f"{NO_RECORD} in the week of Dec 21.")


async def test_nothing_more_comes_on_a_day_or_in_a_week_that_is_over(left_in_a_weekly_league):
    """It said "No attacks yet" about a day of three weeks ago."""
    db = left_in_a_weekly_league
    await fought(db, "2026-12-09", 5069, -32, battle_type="legend")
    await recorded(db, "2026-12-10", 5069, 5069)
    for day, league in (("2026-12-10", "I · DEC 10"), ("2026-12-18", "II · WEEK")):
        embed = await page(db, "day", day)
        assert embed.footer.text.startswith(f"LEGEND LEAGUE {league}")
        text = embed.description
        assert "No attacks\n" in text and "No defenses\n" in text and " yet" not in text, day


async def test_no_battles_yet_is_not_the_same_as_none_recorded(left_in_a_weekly_league, drawn):
    """A player ClashHero follows has a day on record from the first minutes on, also without a battle."""
    db = left_in_a_weekly_league
    await db.execute("UPDATE players SET updated_at = ?", (f"{TODAY}T10:24:00+00:00",))
    await recorded(db, TODAY, 0, 0)
    card = await cog.stored_day_card(NS(db=db), TAG, TODAY, None)
    assert (drawn["week"].trophies, drawn["week"].tracked, card.note) == (0, True, None)
    assert "**Attacks 0/30**" in (await page(db, "day")).description

    await db.execute("UPDATE players SET league = 'Legend League I'")
    card = await cog.stored_day_card(NS(db=db), TAG, TODAY, None)
    assert (drawn["day"].tracked, card.note) == (True, None)
    embed = await page(db, "day")
    assert "**Attacks 0/8**" in embed.description and "No attacks yet" in embed.description


async def test_the_week_table_of_a_player_who_left(left):
    """The days after they left, and those still to come, have no battles to count."""

    async def table_of(monday: str):
        days = await repo.week_days(left, TAG, ranked_week(cog._noon(monday)).start)
        embed = E.week_embed(
            name="Alice", tag=TAG, league="Legend League I", week_id=monday, days=days, weekly_cap=None
        )
        return embed, week_rows(embed)

    _, rows = await table_of("2026-11-30")
    assert rows["Dec 3"] == ["5100", "5120", "+0⁰", "-0⁰", "0"]  # followed, without a battle
    embed, rows = await table_of("2026-12-14")
    assert rows["Dec 19"] == ["—", "5032", "—", "—", "—"]
    assert rows["Dec 20"] == ["5032", "4910", "—", "—", "—"]
    assert rows["Dec 14"] == ["—"] * 5
    assert not embed.fields and not made_up(embed)


async def test_the_days_recorded_only_in_part(left):
    """Those from the first day on, before the other one."""
    assert await repo.days_cut_short(left, TAG, SEASON, TODAY) == {"2026-12-04"}
    assert await repo.days_cut_short(left, TAG, "2026-12-05", TODAY) == set()
    assert await repo.days_cut_short(left, TAG, SEASON, "2026-12-04") == set()


async def test_the_tables_mark_the_day_a_player_left(left):
    """Alice's battles on December 4 don't lead to its end, which is from the nightly ranking. Today's
    don't either while the battle log is behind her trophies: that day isn't over."""
    await recorded(left, TODAY, 5000, 5040)
    logs = await page(left, "season")
    final = {
        row[0]: row[4]
        for line in logs.description.splitlines()
        if (row := re.findall(r"`\s*(\S+)\s*`", line))
    }
    assert {day: end for day, end in final.items() if "*" in end} == {"12/04": "*4963"}
    assert final["12/24"] == "5040" and logs.footer.text.count("only part of this day was recorded") == 1

    async def week(weeks_ago: int):
        sent = []
        interaction = NS(
            guild_id=None,
            user=NS(id=1),
            response=NS(defer=AsyncMock()),
            followup=NS(send=AsyncMock(side_effect=lambda **kw: sent.append(kw["embed"]))),
        )
        legends = cog.Legends(bot_without_api(left))
        await cog.Legends.legends_week.callback(legends, interaction, TAG, None, weeks_ago)
        return sent[0]

    embed = await week(3)
    assert week_rows(embed)["Dec 4"][:2] == ["5120", "4963*"] and embed.footer.text.endswith("recorded")
    embed = await week(0)
    assert week_rows(embed)["Dec 24"][:2] == ["5000", "5040"] and "*" not in embed.footer.text


async def test_the_season_card_leaves_the_day_a_player_left_out_of_the_averages(left, drawn):
    """She attacked on December 3, and once more on the 4th before she left."""
    for day, won, count in (("2026-12-03", 20, 5120), ("2026-12-04", 40, 5160)):
        await left.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at) VALUES (?, ?, ?, 'attack', ?, ?, ?)",
            (TAG, day, SEASON, won, count, f"{day}T09:00:00+00:00"),
        )
    await page(left, "season")
    card = drawn["season"]
    assert (card.offense_per_day, card.net_per_day, card.net_days) == (20, 20, 1)
    assert [p.day.isoformat() for p in card.shown if p.partial] == ["2026-12-04"]


async def fought(db, day: str, end: int, *battles: int, battle_type: str | None = None) -> None:
    """A day whose record begins with the first of these ``battles``: what each one won or lost."""
    await recorded(db, day, end - sum(battles), end)
    for i, n in enumerate(battles):
        kind, at = "attack" if n > 0 else "defense", f"{day}T20:{i:02d}:00+00:00"
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (TAG, day, SEASON, kind, n, 0, at, battle_type),
        )


@pytest.mark.parametrize(
    ("day", "before", "end", "battles", "in_part"),
    [
        pytest.param("2026-12-09", 5107, 5069, [-32] * 5, True, id="followed since the evening"),
        pytest.param("2026-12-09", 5107, 5137, [30] * 8 + [-30] * 7, False, id="all of it, with 7 defenses"),
        pytest.param("2026-12-09", 5107, 5104, [30] * 8 + [-30] * 8, False, id="every battle, but 3 off"),
        pytest.param("2026-12-09", None, 5069, [-32] * 5, False, id="nobody knows where it began"),
        pytest.param("2026-12-14", 4963, 5010, [40, -30], False, id="a Monday that began at 5000 again"),
        pytest.param("2026-12-14", 5107, 5117, [40, -30], False, id="a Monday that went on"),
        pytest.param("2026-12-14", 4963, 4973, [40, -30], True, id="a Monday with a battle too few"),
        pytest.param("2026-12-14", 40, 4993, [33] * 7 + [-34] * 7, False, id="promoted on Monday"),
        pytest.param("2026-12-14", 40, 4993, [40, -30], True, id="promoted on Monday, in part"),
        pytest.param(SEASON, 5300, 5010, [40, -30], False, id="the season's first day"),
        pytest.param(SEASON, 5010, 5020, [40, -30], True, id="the season's first day, in part"),
        pytest.param(TODAY, 5107, 5107, [40], False, id="today isn't over"),
    ],
)
async def test_a_day_that_doesnt_go_on_from_the_one_before_is_marked(
    left, drawn, day, before, end, battles, in_part
):
    """ClashHero began to follow Alice (again) in the middle of it: what it recorded adds up, but the
    day has more. A complete one has 8 defenses, as the game fills them up, or leads to its end."""
    eve = (cog._noon(day) - timedelta(days=1)).date().isoformat()
    if before is not None and before < LEGEND_ONE_LOWEST:  # in a weekly league, from one attack
        await fought(left, eve, before, before, battle_type="ranked")
    elif before is not None:
        await recorded(left, eve, before, before, season="2026-11-02" if day == SEASON else SEASON)
    await fought(left, day, end, *battles)
    embed = await page(left, "season")
    [row] = [line for line in embed.description.splitlines() if f"{day[5:7]}/{day[8:]}" in line]
    assert ("*" in row) is in_part
    assert [p.partial for p in drawn["season"].days if p.day.isoformat() == day] == [in_part]
    week = await cog.week_page(bot_without_api(left), TAG, ranked_week(cog._noon(day)), None)
    assert ("*" in week_rows(week["embed"])[E._date(day)][1]) is in_part
    note = "ℹ️ Only part of this day was recorded for **Alice**."  # above the day itself too
    assert (await cog.stored_day_card(NS(db=left), TAG, day, None)).note == (note if in_part else None)
    assert (note in (await page(left, "day", day)).description) is in_part


async def test_a_day_recorded_from_the_middle_on_is_in_no_average(left, drawn):
    """Where December 19 ended is known from the nightly ranking alone."""
    await left.execute("DELETE FROM legend_days")
    await fought(left, "2026-12-03", 5120, 40, -20)
    await fought(left, "2026-12-20", 4910, -32)
    await page(left, "season")
    card = drawn["season"]
    assert (card.defense_per_day, card.net_per_day, card.net_days) == (-20, 20, 1)
    assert [p.day.isoformat() for p in card.shown if p.partial] == ["2026-12-20"]


async def test_the_text_of_a_day_nobody_recorded(left, monkeypatch):
    """The reply when the image can't be drawn."""

    def broken(**kwargs):
        raise OSError

    monkeypatch.setattr(cards, "render_legend_day", broken)
    card = await cog.stored_day_card(NS(db=left), TAG, "2026-12-20", None)
    assert (card.file, card.note) == (None, f"ℹ️ {NO_BATTLES}")
    assert card.embed.description.endswith("**5,032** → **4,910** · —") and not card.embed.fields


@pytest.mark.parametrize("tracked", [True, False])
def test_the_cards_have_dashes_for_battles_nobody_recorded(monkeypatch, tracked):
    """Net, attacks and defenses on the day card; attacks and defenses on the week's."""
    texts = []
    real = cards._game_text
    monkeypatch.setattr(cards, "_game_text", lambda *a, **kw: texts.append(a[3]) or real(*a, **kw))
    common = dict(player_name="Alice", attacks=[], defenses=[], tracked=tracked)
    cards.render_legend_day(**common, day="2026-12-20", today=False, trophies=1, cap=8, eod=1, bod=1)
    counts = [texts.count(text) for text in ("—", "+0", "-0", "0")]
    assert counts == ([0, 1, 1, 1] if tracked else [3, 0, 0, 0])
    texts.clear()
    cards.render_ranked_week(**common, trophies=1, cap=30)
    assert (texts.count("—"), texts.count("+0")) == ((0, 2) if tracked else (2, 0))


def test_the_armies_card_has_a_dash_for_battles_nobody_recorded(monkeypatch):
    tiles = []
    real = cards._stat_tile
    monkeypatch.setattr(cards, "_stat_tile", lambda *a: tiles.append(a[3:6]) or real(*a))
    cards.render_legend_armies(
        kind="attack",
        player_name="Alice",
        player_tag=TAG,
        day="2026-12-20",
        trophies=4910,
        total=None,
        count=None,
        battles=[],
    )
    assert tiles == [("TROPHIES", None, "4,910"), ("ATTACKS", None, "—")]
