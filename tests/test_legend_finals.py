"""How a season ended: the game's final ranking, on every page that shows a season's end."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import coc
import pytest
from test_legend_not_followed import Api

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.services.emojis import EMOJIS

TAG = "#2PQ8VLYC0"
LAST_SEASON, SEASON = "2026-11-02", "2026-11-30"
LAST_DAY = "2026-11-29"  # of last season
NOW = datetime(2026, 12, 12, 18, tzinfo=UTC)
NBSP = "\xa0"


async def finish(db, rank, trophies, season="v2-2026-11-23T05:00:00Z", tag=TAG):
    """A place in the game's final ranking, whose id is the start of the season's last week."""
    await db.execute(
        "INSERT INTO season_finishes (season_id, player_tag, rank, trophies) VALUES (?, ?, ?, ?)",
        (season, tag, rank, trophies),
    )


async def days(db, season, **ends):
    """Recorded days: ``d1108=4980`` is November 8."""
    for day, end in ends.items():
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, ?, 5000, ?)",
            (TAG, f"2026-{day[1:3]}-{day[3:]}", season, end),
        )


async def history(db) -> list[tuple]:
    keys = ("season_id", "final_trophies", "official", "peak_trophies", "days")
    return [tuple(s[k] for k in keys) for s in await repo.player_seasons(db, TAG)]


async def test_history_has_the_official_final(db):
    """The bot last saw them on Nov 11, weeks before the season's end."""
    await days(db, LAST_SEASON, d1108=4980, d1111=4952)
    assert await history(db) == [(LAST_SEASON, 4952, False, 4980, 2)]
    await finish(db, 7199, 5025)
    await finish(db, 90, 5700, season="v2-2026-10-26T05:00:00Z")  # the season before
    await finish(db, 1, 6000, tag="#2YYLQ")
    assert await history(db) == [(LAST_SEASON, 5025, True, 5025, 2)]  # the peak can't be lower


async def test_history_of_the_running_season(db):
    await days(db, LAST_SEASON, d1129=5010)
    await days(db, SEASON, d1201=5210, d1212=5110)
    await finish(db, 7199, 5025)
    assert await history(db) == [(SEASON, 5110, False, 5210, 2), (LAST_SEASON, 5025, True, 5025, 1)]


async def test_history_of_a_player_who_changed_league(db):
    """The leagues below Legend I count each week from 0: those days are neither the end nor the peak of a
    season they were in Legend I for."""
    await days(db, SEASON, d1130=5094, d1201=4894, d1207=0, d1212=97)
    assert await history(db) == [(SEASON, 4894, False, 5094, 4)]
    await db.execute("DELETE FROM legend_days WHERE legend_day < '2026-12-07'")
    assert await history(db) == [(SEASON, 97, False, 97, 2)]


async def test_history_goes_on_with_the_nightly_ranking(db):
    """They left the linked clans after Dec 4."""
    await days(db, SEASON, d1203=5250, d1204=5206)
    for day, trophies in (
        ("2026-11-28", 5600),
        ("2026-12-04", 5199),
        ("2026-12-10", 5331),
        ("2026-12-11", 5324),
    ):
        await ranks.store_full_ranking(db, day, [(TAG, 538, trophies)])
    assert await history(db) == [(SEASON, 5324, False, 5331, 2)]


def test_history_marks_what_isnt_official():
    seasons = [
        dict(season_id=SEASON, final_trophies=5110, certain=False, peak_trophies=5210, days=12, attacks=90),
        dict(
            season_id=LAST_SEASON, final_trophies=5025, certain=True, peak_trophies=5025, days=8, attacks=60
        ),
        dict(
            season_id="2026-10-05", final_trophies=None, certain=False, peak_trophies=None, days=1, attacks=0
        ),
        dict(season_id="2026-09-07", final_trophies=571, certain=True, peak_trophies=640, days=9, attacks=70),
    ]
    e = E.history_embed(name="Amy", tag=TAG, seasons=seasons, best_trophies=None, names=[])
    assert e.description.split("\n")[2:-1] == [
        "SEASON        FINAL PEAK DAYS ATK",
        "2026",
        "Nov 30–Dec 28 ~5110 5210   12  90",
        "Nov 2–Nov 30   5025 5025    8  60",
        "Oct 5–Nov 2       —    —    1   0",
        "Sep 7–Oct 5     571  640    9  70",  # in a weekly league, which has no official final
    ]
    assert e.footer.text == "~ last count recorded, not the game's official final"


async def weekly_battles(db, season=LAST_SEASON, **won) -> None:
    """A player who isn't in Legend League I, and attacks there that ClashHero saw."""
    await db.execute("DELETE FROM season_finishes")
    await db.execute("UPDATE players SET league = 'Legend League II'")
    await db.execute("INSERT INTO player_names VALUES (?, 'Amy', '2026-11-01T12:00:00+00:00')", (TAG,))
    for day, trophies in won.items():
        day = f"2026-{day[1:3]}-{day[3:]}"
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES (?, ?, ?, 'attack', ?, 0, ?, 'ranked')",
            (TAG, day, season, trophies, f"{day}T09:00:00+00:00"),
        )


async def in_the_history(db) -> list[str]:
    """The newest season's final and peak, as /legends history shows them."""
    seasons = await cog._player_seasons(db, TAG)
    text = E.history_embed(name="Amy", tag=TAG, seasons=seasons, best_trophies=None, names=[]).description
    return text.split("\n")[4].split()[3:5]


@pytest.mark.parametrize(
    ("stored", "won", "final", "peak"),
    [
        pytest.param(dict(d1128=30, d1129=0), dict(d1128=30, d1129=35), "65", 65, id="read after the reset"),
        pytest.param(dict(d1128=30, d1129=65), dict(d1128=30, d1129=35), "65", 65, id="followed to the end"),
        # Nobody knows how the day they left ended: it's the last count of it, not where the day before ended.
        pytest.param(dict(d1124=38, d1125=70), dict(d1124=38, d1125=32), "~70", 70, id="left on a Wednesday"),
        pytest.param(dict(d1124=38, d1125=110), dict(d1124=38, d1125=32), "~110", 110, id="a battle missed"),
        pytest.param(dict(d1111=40), {}, "~40", 40, id="only a count of some hour"),
        pytest.param(
            dict(d1104=80, d1128=30, d1129=65), dict(d1104=80, d1128=30, d1129=35), "65", 80, id="came back"
        ),
        pytest.param(dict(d1128=5000, d1129=5000), {}, "0", 0, id="an idle account, which has 5000"),
    ],
)
async def test_a_weekly_seasons_final_is_the_one_of_its_page(db, pages, stored, won, final, peak):
    """The leagues below Legend I have no final ranking, and the count stored with a week's last day can be
    from after its reset: the history had 0 there and the season page 65."""
    await days(db, LAST_SEASON, **stored)
    await weekly_battles(db, **won)
    assert await in_the_history(db) == [final, str(peak)]
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    [card] = pages
    assert ("~" * card.trophies_estimated + str(card.trophies), card.peak) == (final, peak)
    assert [p.estimated for p in card.days if p.end is not None][-1] == card.trophies_estimated
    assert says_not_official(embed) == card.trophies_estimated == final.startswith("~")
    first, *_, last = embed.description.split("\n")
    assert f"**{final}** trophies" in first and last.replace("`", "").split()[4] == final


async def test_a_season_that_went_on_in_legend_one(db, pages):
    """They left the linked clans in a weekly league, and the nightly ranking had them later on."""
    await days(db, LAST_SEASON, d1104=80)
    await weekly_battles(db, d1104=80)
    await ranks.store_full_ranking(db, "2026-11-28", [(TAG, 538, 5200)])
    assert await in_the_history(db) == ["~5200", "5200"]
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    assert "**~5,200** trophies" in embed.description.split("\n")[0] and pages[-1].peak == 5200


async def test_a_season_that_went_on_below_legend_one(db):
    """Only its days in Legend League I count: below it each week begins at 0."""
    await days(db, LAST_SEASON, d1104=5100, d1124=40)
    await weekly_battles(db, d1124=40)
    await ranks.store_full_ranking(db, "2026-11-04", [(TAG, 538, 5100)])
    assert await in_the_history(db) == ["~5100", "5100"]


@pytest.mark.parametrize(
    ("now", "stored", "won", "count"),
    [
        # The count stored with a Sunday can be from after the reset, and Monday morning's from before it.
        ("2026-12-12T18:00", dict(d1205=30, d1206=0, d1212=20), dict(d1205=30, d1206=35, d1212=20), 20),
        ("2026-12-07T06:30", dict(d1205=30, d1206=65, d1207=65), dict(d1205=30, d1206=35), 0),
        ("2026-12-27T18:00", dict(d1206=65, d1227=20), dict(d1206=65, d1227=20), 20),  # until it's over
    ],
)
async def test_the_running_season_has_its_pages_numbers(db, pages, monkeypatch, now, stored, won, count):
    monkeypatch.setattr(cog, "_now", lambda: datetime.fromisoformat(now).replace(tzinfo=UTC))
    await days(db, SEASON, **stored)
    await weekly_battles(db, SEASON, **won)
    await db.execute("UPDATE players SET trophies = ?", ([*stored.values()][-1],))
    assert await in_the_history(db) == [f"~{count}", "65"]
    await cog.render_legend_view(bot_of(db), None, "season", TAG, now[:10])
    assert (pages[-1].trophies, pages[-1].peak) == (count, 65)


@pytest.fixture
async def pages(db, monkeypatch):
    """The data of every season card and day card drawn."""
    seen = []

    async def no_icon():
        return None

    season, day = cards.render_legend_season, cards.render_legend_day
    monkeypatch.setattr(cards, "render_legend_season", lambda card: (seen.append(card), season(card))[1])
    monkeypatch.setattr(cards, "render_legend_day", lambda **kw: (seen.append(NS(**kw)), day(**kw))[1])
    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
        "VALUES (?, 'Amy', 17, 5110, 'Legend League I', '2026-12-12T17:59:00+00:00')",
        (TAG,),
    )
    await finish(db, 7199, 5025)
    return seen


def bot_of(db):
    """While the API is down, so that a page has only what's stored."""
    return NS(db=db, coc=Api(error=coc.Maintenance()))


@pytest.mark.parametrize("followed", [True, False])
async def test_last_seasons_page_ends_with_the_official_final(db, pages, followed):
    await days(db, LAST_SEASON, d1111=4952)
    if followed:
        await days(db, LAST_SEASON, d1129=5031)
        await days(db, SEASON, d1130=5040)
    await ranks.store_full_ranking(db, LAST_DAY, [(TAG, 7010, 5031)])
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    [card] = pages
    assert (card.trophies, card.rank, card.days[-1].end, card.days[-1].rank) == (5025, 7199, 5025, 7199)
    assert card.peak == 5025
    lines = embed.description.replace(NBSP, "").split("\n")
    assert "**5,025** trophies" in lines[0]
    assert lines[-1].endswith("`5025` `#7199`")


def says_not_official(embed) -> bool:
    return E.FINAL_KEY in (embed.footer.text or "")


@pytest.mark.parametrize("followed", [True, False])
async def test_a_final_is_marked_until_the_games_own_is_stored(db, pages, followed):
    """The game's final ranking comes later than the reset and can say something else: the page called 5,031
    final while /legends history had ~5031."""
    await db.execute("DELETE FROM season_finishes")
    if followed:
        await days(db, LAST_SEASON, d1129=5031)
    await ranks.store_full_ranking(db, LAST_DAY, [(TAG, 7010, 5031)])
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    assert "**~5,031** trophies" in embed.description.split("\n")[0]
    assert says_not_official(embed)
    assert (pages[-1].trophies, pages[-1].trophies_estimated) == (5031, True)
    assert not followed or await in_the_history(db) == ["~5031", "5031"]
    await finish(db, 1, 6000, tag="#2YYLQ")  # it's stored, but they aren't in it: as in the history
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    assert "**~5,031** trophies" in embed.description.split("\n")[0] and pages[-1].trophies_estimated
    assert not followed or await in_the_history(db) == ["~5031", "5031"]
    await finish(db, 7199, 5025)
    assert not followed or await in_the_history(db) == ["5025", "5025"]
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    assert "**5,025** trophies" in embed.description.split("\n")[0]
    assert not says_not_official(embed)
    assert (pages[-1].trophies, pages[-1].trophies_estimated) == (5025, False)


async def test_the_running_seasons_trophies_are_not_marked(db, pages):
    """They are the trophies now: the season has no final yet."""
    await days(db, SEASON, d1212=5110)
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, "2026-12-12")
    assert "**5,110** trophies" in embed.description.split("\n")[0]
    assert not says_not_official(embed) and not pages[-1].trophies_estimated


@pytest.mark.parametrize(
    ("league", "recorded", "head", "on_card"),
    [
        ("Legend League II", None, "<:one:1> **5,025** trophies", "Legend League I"),  # the official final
        (None, None, "<:one:1> **5,025** trophies", "Legend League I"),
        ("Legend League II", 5060, "<:one:1> **~5,060** trophies", "Legend League I"),
        # The game has no final ranking of the leagues below Legend I.
        ("Legend League II", 1234, "<:two:2> **1,234** trophies", "Legend League II"),
        # A weekly count, but nobody knows of which league.
        ("Legend League I", 1234, "<:trophy:3> **1,234** trophies", None),
    ],
)
async def test_last_seasons_trophies_stand_beside_their_league(
    db, pages, monkeypatch, league, recorded, head, on_card
):
    """The player may have changed league since."""
    icons = {"lt_legend_league_i": "<:one:1>", "lt_legend_league_ii": "<:two:2>", "res_trophy": "<:trophy:3>"}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    await db.execute("UPDATE players SET trophies = 97, league = ?", (league,))
    if recorded:
        await db.execute("DELETE FROM season_finishes")
        await days(db, LAST_SEASON, d1129=recorded)
        await db.execute("INSERT INTO player_names VALUES (?, 'Amy', '2026-11-01T12:00:00+00:00')", (TAG,))
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES (?, '2026-11-29', ?, 'attack', 40, ?, "
            "'2026-11-29T09:00:00+00:00', ?)",
            (TAG, LAST_SEASON, recorded, "legend" if recorded > 5000 else "ranked"),
        )
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, LAST_DAY)
    assert embed.description.split("\n")[0].endswith(head)
    assert (pages[-1].league, pages[-1].trophies_estimated) == (on_card, "~" in head)
    assert says_not_official(embed) == ("~" in head)


async def test_the_running_seasons_trophies_stand_beside_the_league_now(db, pages, monkeypatch):
    """Even an idle account's 5,000 trophies in a weekly league: the game says so."""
    monkeypatch.setattr(EMOJIS, "_by_name", {"lt_legend_league_ii": "<:two:2>"})
    await db.execute("UPDATE players SET trophies = 5000, league = 'Legend League II'")
    embed, _ = await cog.render_legend_view(bot_of(db), None, "season", TAG, "2026-12-12")
    assert embed.description.split("\n")[0].endswith("<:two:2> **5,000** trophies")
    assert pages[-1].league == "Legend League II"


async def test_the_last_days_card_has_the_official_end_and_rank(db, pages):
    await days(db, LAST_SEASON, d1129=5031)
    await ranks.store_full_ranking(db, LAST_DAY, [(TAG, 7010, 5031)])
    await cog._day_reply(NS(db=db), TAG, LAST_DAY, None)
    assert (pages[-1].eod, pages[-1].eod_rank) == (5025, 7199)


async def test_the_first_day_of_a_season_began_without_a_rank(db, pages):
    """#7199 was the place of last season's 5025: everybody begins the new one at 5000."""
    await days(db, LAST_SEASON, d1129=5031)
    await days(db, SEASON, d1130=5040)
    await cog._day_reply(NS(db=db), TAG, SEASON, None)
    assert (pages[-1].bod, pages[-1].bod_rank, pages[-1].eod) == (5000, None, 5040)
