"""The line above a player's legend pages while what the last legend day ended with isn't final: until
ClashHero's last look after the reset, and after a season until the game's own ranking is stored."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from test_legend_alert_buttons import NO_API, OPP, TAG, add_player, attacks, click, drawn, fake_coc  # noqa: F401

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import ranks
from clashhero.utils.seasons import ranked_week

SUN, MON, TUE, WED = "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"  # a season begins on Monday


def line(when: str) -> str:
    at = int(datetime.fromisoformat(when).replace(tzinfo=UTC).timestamp())
    return (
        "⚠️ **Not final yet.** Auto Defenses can still change yesterday's trophies and rank until about "
        f"<t:{at}:t> (<t:{at}:R>)."
    )


COUNTING = line(f"{WED}T05:45")
LAST_SEASON = E.last_season_open()


@pytest.fixture
def now(monkeypatch):
    """Sets the time: some minutes after Wednesday's reset unless a test says otherwise."""

    def at(when: str) -> None:
        monkeypatch.setattr(cog, "_now", lambda: datetime.fromisoformat(when).replace(tzinfo=UTC))

    at(f"{WED}T05:08")
    return at


async def note(db, day, tag=TAG, coc=NO_API) -> str | None:
    return (await cog.player_day_card(NS(db=db, coc=coc), tag, day, None)).note


async def a_day(db, day, end=5100, start=5060):
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, '2026-11-30', ?, ?)",
        (TAG, day, start, end),
    )


async def ranking(db, day=TUE, *, last_look=False):
    await ranks.store_full_ranking(db, day, [("#A", 1, 5200), ("#B", 2, 5150)])
    if last_look:
        await ranks.store_day_ends(db, day, {"#A": 5200, "#B": 5150}, last=True)


async def test_the_day_that_ended_isnt_final_yet(db, now, drawn):  # noqa: F811
    """Today's card has its trophies and rank too. After the last look nothing changes any more."""
    await add_player(db, day=WED)
    await a_day(db, MON, end=5060, start=5000)
    await a_day(db, TUE)
    await ranking(db)
    assert [await note(db, day) for day in (WED, TUE, MON)] == [COUNTING, COUNTING, None]
    now(f"{WED}T05:48")  # it takes longer, or the API was down
    assert await note(db, WED) == line(f"{WED}T06:00")
    await ranking(db, last_look=True)
    assert [await note(db, day) for day in (WED, TUE)] == [None, None]


async def test_it_isnt_said_for_the_rest_of_the_day(db, now, drawn):  # noqa: F811
    """Not even when no look came through."""
    await add_player(db, day=WED)
    await a_day(db, TUE)
    for when in (f"{WED}T06:15", f"{WED}T18:00", f"{WED}T04:59"):
        now(when)
        assert await note(db, cog.legend_day_id(cog._now())) is None


async def test_it_stands_above_what_else_a_card_says(db, now, drawn):  # noqa: F811
    """Of a player who left the clans during the day."""
    await add_player(db, day=TUE)  # began at 4990
    await attacks(db, 1, day=TUE)
    await db.execute("UPDATE legend_days SET end_trophies = 5012")
    said = await note(db, TUE)
    assert said == f"{COUNTING}\nℹ️ Only part of this day was recorded for **Hero**."


async def test_the_buttons_say_it_too(db, now, drawn):  # noqa: F811
    await add_player(db, day=WED)
    await a_day(db, TUE)
    inter = click(NS(db=db, coc=NO_API))
    await cog.LegendDayButton(TAG, TUE).callback(inter)
    assert inter.followup.sent[0]["content"] == COUNTING


async def test_a_day_that_nobody_knows_has_no_such_line(db, now, drawn):  # noqa: F811
    card = await cog.player_day_card(NS(db=db, coc=fake_coc([])), OPP, TUE, None)
    assert card.file is None and card.note is None


async def test_a_weekly_tournament_has_no_ranks_to_count(db, now, drawn):  # noqa: F811
    await add_player(db, day=WED, league="Dragon League 28")
    await db.execute("UPDATE legend_days SET start_trophies = 0, end_trophies = 97")
    assert COUNTING not in (await note(db, WED) or "")


async def test_a_mondays_card_goes_by_what_sunday_was(db, now, drawn):  # noqa: F811
    """Leagues change at Monday's reset: whoever was promoted then had a week of ranked battles before, which
    has no rank. Whoever was demoted had a day in Legend League I."""
    before, today = "2026-12-06", "2026-12-07"
    now(f"{today}T05:08")
    await add_player(db, day=today)
    await a_day(db, before)
    battles = (
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type) VALUES (?, ?, '2026-11-30', 'attack', 40, 0, ?, ?)"
    )
    await db.execute(battles, (TAG, before, f"{before}T12:00:00+00:00", "ranked"))
    assert await note(db, today) is None
    await db.execute("UPDATE legend_events SET battle_type = 'legend'")
    said = line(f"{today}T05:45")
    assert await note(db, today) == said
    await db.execute("UPDATE players SET league = 'Legend League II'")
    embed, _ = await cog.render_legend_view(NS(db=db, coc=NO_API), None, "season", TAG, today)
    assert embed.description.startswith(said + "\n")
    assert [await note(db, day) for day in (today, before)] == [None, said]  # today's has only the new week


async def test_a_season_ends_with_the_games_own_ranking(db, now, drawn):  # noqa: F811
    """Everyone is back at 5000 then, so there's no look after that reset. Today's card has the end of last
    season's last day on it, too. The new season's page has nothing of it."""
    await add_player(db, day=MON)
    await a_day(db, SUN)

    async def season(day):
        embed, _ = await cog.render_legend_view(NS(db=db, coc=NO_API), None, "season", TAG, day)
        return embed.description

    for when in (f"{MON}T05:08", f"{MON}T14:00"):
        now(when)
        assert [await note(db, day) for day in (MON, SUN)] == [LAST_SEASON, LAST_SEASON]
        assert (await season(SUN)).startswith(LAST_SEASON + "\n") and LAST_SEASON not in await season(MON)
    await db.execute(
        "INSERT INTO season_finishes (season_id, player_tag, rank, trophies) "
        "VALUES ('v2-2026-11-23T05:00:00Z', ?, 7199, 5100)",
        (TAG,),
    )
    assert [await note(db, day) for day in (MON, SUN)] == [None, None]
    assert LAST_SEASON not in await season(SUN)


async def test_the_season_pages_say_it_too(db, now, drawn):  # noqa: F811
    """They have each day's rank, on the picture and in the table. Last season's has another mark."""
    await add_player(db, day=WED)
    await a_day(db, TUE)
    bot = NS(db=db, coc=NO_API)

    async def says(view, day=WED):
        embed, _ = await cog.render_legend_view(bot, None, view, TAG, day)
        first, *others = embed.description.split("\n")
        assert not any("can still change" in other for other in others)
        assert first == COUNTING or "can still change" not in first
        return first == COUNTING

    assert await says("season") and await says("day") and await says("day", TUE)
    assert not await says("season", SUN)
    await db.execute("UPDATE players SET league = 'Dragon League 28'")
    assert not await says("season")  # their week has no ranks
    await db.execute("UPDATE players SET league = 'Legend League I'")
    now(f"{MON}T05:08")
    assert not await says("season", MON)  # the season has only begun
    now(f"{WED}T05:43")
    assert await says("season") and await says("day")
    await ranking(db, last_look=True)
    assert not await says("season") and not await says("day")


async def test_the_week_and_yesterdays_armies_say_it_too(db, now, drawn):  # noqa: F811
    """They have the day's end as well. Today's armies only have today's trophies."""
    await add_player(db, day=WED)
    await a_day(db, SUN)
    await a_day(db, TUE)
    await attacks(db, 2, day=TUE)
    await attacks(db, 1, day=WED)
    bot = NS(db=db, coc=NO_API)

    async def week(of=WED):
        page = await cog.week_page(
            bot, TAG, ranked_week(datetime.fromisoformat(f"{of}T12:00:00+00:00")), None
        )
        return page["embed"].description or ""

    async def armies(day):
        return (await cog._armies_card(bot, TAG, day, "attack", None))[0].description

    assert (await week()).startswith(COUNTING) and COUNTING not in await week(of=SUN)
    assert COUNTING in await armies(TUE) and COUNTING not in await armies(WED)
    now(f"{WED}T05:43")
    await ranking(db, last_look=True)
    assert COUNTING not in await week() and COUNTING not in await armies(TUE)
