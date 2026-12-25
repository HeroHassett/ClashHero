"""The day card's EOD bar and global ranks, Legend I star estimates for inferred battles, the
season history view, and the clan on the season card."""

import dataclasses
import io
import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import pytest
from PIL import Image, ImageDraw
from test_cards import open_png
from test_legend_not_followed import Api

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.repos.legends import Hit
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.services.battlelog import estimate_legend_result
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import display_width
from clashhero.utils.seasons import season_by_id

B = cards.ArmyBattle
TAG = "#2PQ8VLYC0"
DAY, PREV, SEASON = "2026-11-07", "2026-11-06", "2026-11-02"
NOW = datetime(2026, 11, 7, 18, tzinfo=UTC)


def badge_png() -> bytes:
    im = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(im).polygon(
        [(100, 8), (184, 40), (176, 130), (100, 192), (24, 130), (16, 40)], fill=(120, 60, 170)
    )
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


# ------------------------------------------------------------------ B. star estimates


@pytest.mark.parametrize(
    ("trophies", "result"),
    [
        (40, (3, 100)),
        (-40, (3, 100)),
        (39, None),  # 33-39: more than any 2-star can earn (99% = 32), less than a triple
        (33, None),
        (32, (2, 99)),  # 99%: two stars stay under 100
        (29, (2, 90)),  # 89-91% earn 29: the middle
        (-29, (2, 90)),
        (21, (2, 66)),
        (20, (2, 63)),  # 16-20 is two stars only (one star tops out at 15)
        (16, (2, 51)),
        (15, (1, 95)),  # 91-99%
        (5, (1, 5)),  # 1-9%
        (4, None),  # 0-4: not from the rule
        (0, None),
        (41, None),
    ],
)
def test_estimate_legend_result(trophies, result):
    assert estimate_legend_result(trophies) == result


def test_army_battles_estimate_only_inferred_legend_battles():
    hits = [
        Hit("defense", -29),
        Hit("defense", -3),  # not from the rule
        Hit("defense", -31, autofill=True),
        Hit("defense", -25, None, None, "#O", "Opp", 17, 2, 79),
    ]
    est = cog.army_battles(hits, armies=False, estimate=True)
    assert [(b.stars, b.destruction, b.estimated) for b in est] == [
        (2, 90, True),
        (None, None, False),
        (None, None, False),
        (2, 79, False),
    ]
    plain = cog.army_battles(hits, armies=False)
    assert [(b.stars, b.estimated) for b in plain][0] == (None, False)


def test_battle_lines_with_estimates():
    hits = [Hit("defense", -29), Hit("defense", -3), Hit("defense", -25, autofill=True)]
    assert E.battle_lines(hits, estimate=True) == [
        "-29  ★★☆  ~90%  inferred from trophies",
        " -3  ···   —    inferred from trophies",
        "-25  ···   —    Auto Defense",
    ]
    assert E.battle_lines(hits)[0] == "-29  ···   —    inferred from trophies"  # below Legend I
    wide = E.battle_lines(
        [Hit("attack", 40), Hit("attack", 28, None, None, "#O", "Zed", 17, 2, 86)], estimate=True
    )
    assert wide == ["+40  ★★★  ~100%  inferred from trophies", "+28  ★★☆    86%  Zed"]  # still aligned


def test_estimated_rows_on_the_day_card():
    inferred = [B(trophies=-29)]
    estimated = cog.army_battles([Hit("defense", -29)], armies=False, estimate=True)
    kw = dict(player_name="Amy", day=DAY, today=True, trophies=4990, cap=8, attacks=[])
    a = open_png(cards.render_legend_day(**kw, defenses=inferred)).convert("RGB")
    b = open_png(cards.render_legend_day(**kw, defenses=estimated)).convert("RGB")
    x0, y0, x1, y1 = (round(v) for v in cards.day_slot_box(1, 0))
    stars = (x0 + 250, y0 + 4, x0 + 345, y1 - 4)  # the % and stars area
    assert a.crop(stars).tobytes() != b.crop(stars).tobytes()
    assert a.crop((x0 + 400, y0, x1, y1)).tobytes() == b.crop((x0 + 400, y0, x1, y1)).tobytes()  # trophies


# ------------------------------------------------------------------ A. the EOD bar and ranks


def test_bar_shows_eod_and_ranks():
    kw = dict(player_name="Alice", day=DAY, today=True, trophies=4931, cap=8, attacks=[], defenses=[])
    plain = open_png(cards.render_legend_day(**kw)).convert("RGB")
    full = open_png(cards.render_legend_day(**kw, rank=7418, eod=5062, eod_rank=2451)).convert("RGB")
    no_rank = open_png(cards.render_legend_day(**kw, rank=7418, eod=5062)).convert("RGB")
    bar = tuple(round(v) for v in cards.DAY_BAR)
    left, middle = (bar[0], bar[1], 300, bar[3]), (360, bar[1], 640, bar[3])
    assert plain.crop(left).tobytes() != full.crop(left).tobytes()  # "#7418"
    assert plain.crop(middle).tobytes() != full.crop(middle).tobytes()  # "EOD: 5062 (#2451)"
    assert no_rank.crop(middle).tobytes() != full.crop(middle).tobytes()  # without "(#2451)"
    right = (680, bar[1], bar[2], bar[3])
    past = open_png(cards.render_legend_day(**{**kw, "today": False}, eod=5062)).convert("RGB")
    assert past.crop(right).tobytes() != full.crop(right).tobytes()  # "Day: Nov 07", not "Total: 4931"


def test_long_names_still_fit():
    im = open_png(
        cards.render_legend_day(
            player_name="戦Supercalifragilistic Expialidocious四" * 2,
            day=DAY,
            today=False,
            trophies=5027,
            cap=8,
            attacks=[],
            defenses=[],
            rank=199,
            eod=5027,
            eod_rank=4087,
        )
    )
    assert im.size == (1000, cards.legend_day_height(8))


async def _setup(db, monkeypatch, league="Legend I"):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'Alice', 17, 4931, ?, NULL, 'x')",
        (TAG, league),
    )
    for day, start, end in ((PREV, 5100, 5062), (DAY, 5062, 4931)):
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, ?, ?, ?)",
            (TAG, day, SEASON, start, end),
        )
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at) VALUES (?, ?, ?, 'defense', -29, 5033, ?)",
        (TAG, DAY, SEASON, f"{DAY}T09:00:00+00:00"),
    )
    await ranks.store_rankings(db, [{"tag": TAG, "rank": 2451, "trophies": 5062}], PREV, NOW)
    await ranks.store_rankings(db, [{"tag": TAG, "rank": 7418, "trophies": 4931}], DAY, NOW)
    monkeypatch.setattr(cog, "_now", lambda: NOW)

    async def no_trophy():
        return None

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_trophy)


@pytest.fixture
def spy(monkeypatch):
    seen = {}
    real_day, real_week = cards.render_legend_day, cards.render_ranked_week

    def day(**kwargs):
        seen["day"] = kwargs
        return real_day(**kwargs)

    def week(**kwargs):
        seen["week"] = kwargs
        return real_week(**kwargs)

    monkeypatch.setattr(cards, "render_legend_day", day)
    monkeypatch.setattr(cards, "render_ranked_week", week)
    return seen


async def test_today_shows_the_previous_days_end(db, monkeypatch, spy):
    await _setup(db, monkeypatch)
    embed, file = await cog._day_reply(NS(db=db), TAG, DAY, None)
    assert embed is None and file.filename == "legend-day.png"
    kw = spy["day"]
    assert (kw["today"], kw["trophies"], kw["rank"]) == (True, 4931, 7418)
    assert (kw["eod"], kw["eod_rank"]) == (5062, 2451)  # yesterday's end and rank
    [inferred] = kw["defenses"]
    assert (inferred.stars, inferred.destruction, inferred.estimated) == (2, 90, True)


async def test_a_past_day_shows_its_own_end(db, monkeypatch, spy):
    await _setup(db, monkeypatch)
    await cog._day_reply(NS(db=db), TAG, PREV, None)
    kw = spy["day"]
    assert (kw["today"], kw["eod"], kw["eod_rank"], kw["rank"]) == (False, 5062, 2451, 7418)


async def _reset_week(db, monkeypatch, now):
    """HeroHassett's week end (Dec 2026): Sunday Dec 6 began at 4969 and ended at 4992 after its two
    auto defenses; Monday's weekly floor lifted that to 5000, where Dec 7 began; 5070 now."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'HeroHassett', 17, 5070, 'Legend League I', NULL, 'x')",
        (TAG,),
    )
    for day, start, end in (("2026-12-06", 4969, 4992), ("2026-12-07", 5000, 5070)):
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, '2026-11-30', ?, ?)",
            (TAG, day, start, end),
        )
    await ranks.store_full_ranking(db, "2026-12-05", [(TAG, 8336, 4969)])
    await ranks.store_full_ranking(db, "2026-12-06", [(TAG, 6148, 4992)])
    monkeypatch.setattr(cog, "_now", lambda: now)

    async def no_trophy():
        return None

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_trophy)


async def test_today_after_a_reset_shows_yesterdays_end_before_it(db, monkeypatch, spy):
    """EOD on today's card is yesterday's end, as yesterday's card shows it: before Monday's
    floor (4992), not where today began after it (5000)."""
    await _reset_week(db, monkeypatch, datetime(2026, 12, 8, 4, tzinfo=UTC))
    await cog._day_reply(NS(db=db), TAG, "2026-12-07", None)
    kw = spy["day"]
    assert (kw["today"], kw["eod"], kw["eod_rank"], kw["trophies"]) == (True, 4992, 6148, 5070)


async def test_days_around_a_reset_show_its_both_sides(db, monkeypatch, spy):
    await _reset_week(db, monkeypatch, datetime(2026, 12, 8, 6, tzinfo=UTC))
    await cog._day_reply(NS(db=db), TAG, "2026-12-06", None)
    kw = spy["day"]
    assert (kw["eod"], kw["eod_rank"], kw["bod"], kw["bod_rank"]) == (4992, 6148, 4969, 8336)
    await cog._day_reply(NS(db=db), TAG, "2026-12-07", None)
    kw = spy["day"]  # began at the floor, ranked where the day before ended
    assert (kw["eod"], kw["bod"], kw["bod_rank"]) == (5070, 5000, 6148)


@pytest.mark.parametrize(
    ("day", "ended", "began", "reset"),
    [
        ("2026-12-07", 4992, 5000, True),  # a Monday after a week that ended under 5000
        ("2026-11-30", 5176, 5000, True),  # a season's first day, for everybody
        ("2026-12-07", 5034, 5034, False),  # a Monday that goes on where Sunday ended
        ("2026-12-07", None, 5000, False),  # nobody knows where Sunday ended
        ("2026-12-08", 5002, 5000, False),  # a Tuesday, after a reading that missed a battle
    ],
)
async def test_todays_card_says_that_the_trophies_were_reset(db, monkeypatch, spy, day, ended, began, reset):
    """EOD: 4992, +70 and Total: 5070 don't add up without it."""
    before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    await _setup(db, monkeypatch)
    await db.execute("DELETE FROM legend_days")
    for d, start, end in ((before, 5011, ended), (day, began, began + 70)):
        await db.execute("INSERT INTO legend_days VALUES (?, ?, ?, ?, ?)", (TAG, d, SEASON, start, end))
    monkeypatch.setattr(cog, "_now", lambda: datetime.fromisoformat(f"{day}T20:00:00+00:00"))
    await cog._day_reply(NS(db=db), TAG, day, None)
    assert spy["day"]["reset"] is reset


async def test_a_past_day_needs_no_word_about_a_reset(db, monkeypatch, spy):
    """BOD: 5000, +70 and EOD: 5070 add up."""
    await _reset_week(db, monkeypatch, datetime(2026, 12, 8, 6, tzinfo=UTC))
    await cog._day_reply(NS(db=db), TAG, "2026-12-07", None)
    assert (spy["day"]["bod"], spy["day"]["eod"], spy["day"]["reset"]) == (5000, 5070, False)


async def test_a_promotion_is_no_reset(db, monkeypatch, spy):
    """It begins at 5000 too, but the day before counted a tournament of the league below."""
    await _reset_week(db, monkeypatch, datetime(2026, 12, 8, 4, tzinfo=UTC))
    await db.execute("INSERT INTO legend_promotions VALUES (?, '2026-12-07')", (TAG,))
    await cog._day_reply(NS(db=db), TAG, "2026-12-07", None)
    assert (spy["day"]["eod"], spy["day"]["reset"]) == (5000, False)


@pytest.mark.parametrize(
    ("day", "count", "began", "total"),
    [
        ("2026-11-30", 5176, 5000, 5040),  # a season's first day: last season's count
        ("2026-12-07", 4992, 5000, 5040),  # after a week that ended under 5000
        ("2026-12-07", 5120, 5064, 5104),  # Sunday's auto defenses aren't counted yet
        ("2026-12-08", 5120, 5064, 5120),  # on any other day the count is the first to know
    ],
)
async def test_the_total_on_a_monday_is_where_its_battles_lead(
    db, monkeypatch, spy, day, count, began, total
):
    """The game can show the count from before the reset for minutes: "Total: 5176" stood on the card of a
    day that began at 5000, and the season's page said 5,176 trophies above a row with 5000."""
    await _setup(db, monkeypatch)
    await db.execute("DELETE FROM legend_days")
    await db.execute(
        "INSERT INTO legend_days VALUES (?, ?, '2026-11-30', ?, ?)", (TAG, day, began, began + 40)
    )
    await db.execute("UPDATE legend_events SET legend_day = ?, kind = 'attack', trophies = 40", (day,))
    now = datetime.fromisoformat(f"{day}T05:20:00+00:00")
    await db.execute("UPDATE players SET trophies = ?, updated_at = ?", (count, now.isoformat()))
    monkeypatch.setattr(cog, "_now", lambda: now)
    await cog._day_reply(NS(db=db), TAG, day, None)
    assert spy["day"]["trophies"] == total

    drawn = []
    monkeypatch.setattr(cards, "render_legend_season", lambda card: drawn.append(card) or b"png")
    for view in ("season", "day"):
        embed, _ = await cog.render_legend_view(NS(db=db), None, view, TAG, day)
        assert f"**{total:,}** trophies" in embed.description
        assert drawn[-1].trophies == total


def test_the_reset_is_written_in_the_right_half_of_the_band(monkeypatch):
    texts = {}
    real = cards._game_text

    def game_text(draw, x, cy, text, *args, **kw):
        width = real(draw, x, cy, text, *args, **kw)
        texts[str(text)] = (x, cy, width)
        return width

    monkeypatch.setattr(cards, "_game_text", game_text)
    card = dict(player_name="Alice", day=DAY, today=True, trophies=5070, eod=4992, cap=8)
    cards.render_legend_day(**card, attacks=[], defenses=[])
    assert not any("reset" in text for text in texts)
    cards.render_legend_day(**card, attacks=[], defenses=[], reset=True)
    x, cy, width = texts["\u21ba Beginning of day trophies reset to 5000"]
    left, right = cards.SUB_COLS[1]
    assert cards._px(left) < x and x + width < cards._px(right)
    assert cy == texts["Current League Day"][1]


async def test_promotion_day_shows_where_it_began(db, monkeypatch, spy):
    """The day before a promotion to Legend I counted a lower tier's tournament: today's EOD is
    where today began instead."""
    await _setup(db, monkeypatch)
    await db.execute("UPDATE legend_days SET end_trophies = 1003 WHERE legend_day = ?", (PREV,))
    await db.execute("INSERT INTO legend_promotions (player_tag, legend_day) VALUES (?, ?)", (TAG, DAY))
    await cog._day_reply(NS(db=db), TAG, DAY, None)
    assert spy["day"]["eod"] == 5062


async def test_no_ranks_outside_the_top_200(db, monkeypatch, spy):
    await _setup(db, monkeypatch)
    await db.execute("DELETE FROM player_ranks")
    await db.execute("DELETE FROM legend_day_ranks")
    await cog._day_reply(NS(db=db), TAG, DAY, None)
    kw = spy["day"]
    assert (kw["rank"], kw["eod"], kw["eod_rank"]) == (None, 5062, None)


async def test_weekly_tiers_get_the_rank_and_no_estimates(db, monkeypatch, spy):
    await _setup(db, monkeypatch, league="Legend II")
    await cog._day_reply(NS(db=db), TAG, DAY, None)
    kw = spy["week"]
    assert kw["rank"] == 7418
    assert [b.estimated for b in kw["defenses"]] == [False]


async def test_logs_today_lines_estimate_in_legend_one(db, monkeypatch):
    await _setup(db, monkeypatch)
    embed = await cog._logs_day_view(NS(db=db), TAG, DAY, None)
    assert "-29  ★★☆  ~90%  inferred from trophies" in embed.description


async def test_today_of_a_player_who_left_yesterday(db, monkeypatch, spy):
    """Nobody has read them since, so the nightly ranking has the newest count: not their trophies from
    before they left, beside yesterday's end."""
    await _setup(db, monkeypatch)
    await db.execute("DELETE FROM legend_events")
    for table in ("legend_days", "legend_day_ranks"):
        await db.execute(f"DELETE FROM {table} WHERE legend_day = ?", (DAY,))
    await db.execute("UPDATE players SET trophies = 5180, updated_at = ?", (f"{PREV}T14:00:00+00:00",))
    await cog._day_reply(NS(db=db), TAG, DAY, None)
    assert (spy["day"]["eod"], spy["day"]["trophies"]) == (5062, 5062)
    bot = NS(db=db, coc=Api(error=coc.Maintenance()))
    embed, _ = await cog.render_legend_view(bot, None, "season", TAG, DAY)
    assert "**5,062** trophies on Nov 6" in embed.description.replace("\xa0", " ")


# ------------------------------------------------------------------ C. the season history view


def _summary():
    days = [
        {"player_tag": TAG, "legend_day": "2026-11-02", "start_trophies": 5000, "end_trophies": 5018},
        {"player_tag": TAG, "legend_day": "2026-11-03", "start_trophies": 5018, "end_trophies": 4975},
    ]

    def ev(day, kind, trophies, stars, battle_type=None):
        return {
            "player_tag": TAG,
            "legend_day": day,
            "kind": kind,
            "trophies": trophies,
            "occurred_at": f"{day}T10:00:00+00:00",
            "stars": stars,
            "battle_type": battle_type,
        }

    events = [
        *(ev("2026-11-02", "attack", 40, 3) for _ in range(5)),
        *(ev("2026-11-02", "attack", 28, 2) for _ in range(2)),
        ev("2026-11-02", "attack", 2, 0),  # not won
        *(ev("2026-11-02", "defense", -40, 3) for _ in range(3)),
        ev("2026-11-02", "defense", 0, 0),  # won
        ev("2026-11-03", "attack", 31, None),  # no star data: not counted
        ev("2026-11-03", "defense", -74, None, "autofill"),  # not a battle
    ]
    return repo.build_season(days, events)


def history(**kw):
    args = dict(
        name="K!NG ALFRED",
        tag=TAG,
        town_hall=18,
        league="Legend I",
        trophies=4949,
        window=season_by_id(SEASON),
        summary=_summary(),
        today=5,
        now=NOW,
    )
    return E.season_logs_embed(**{**args, **kw})


NBSP = "\xa0"


def table_cells(e) -> list[list[str]]:
    """The season table: a line per row, each cell its own inline-code box (padded)."""
    lines = [line for line in e.description.split("\n") if line.startswith("`")]
    return [re.findall(r"`([^`]*)`", line) for line in lines]


def table_rows(e) -> list[list[str]]:
    return [[c.strip(NBSP) for c in row] for row in table_cells(e)]


def test_history_view_layout():
    e = history()
    assert e.title == f"K!NG ALFRED ({TAG})" and e.url.endswith("2PQ8VLYC0")
    lines = e.description.split("\n")
    assert lines[0] == "Town Hall 18 · **4,949** trophies"  # plain text until the emojis are uploaded
    assert lines[1] == "**Legend Season Logs (2\xa0Nov – 30\xa0Nov\xa02026)**"
    assert lines[2] == "⚔️ **7** attacks won · 🛡️ **1** defense won"
    assert "```" not in e.description  # boxed cells, not a code block
    rows = table_rows(e)
    assert rows[0] == ["DATE", "ATK", "DEF", "+/-", "FINAL", "RANK"]
    assert rows[1] == ["11/02", "+258⁸", "-120⁴", "+138", "5018", "—"]
    assert rows[2] == ["11/03", "+31¹", "-74¹", "-43", "4975", "—"]
    assert lines[3:] == [" ".join(f"`{c}`" for c in row) for row in table_cells(e)]
    cells = table_cells(e)
    for column in zip(*cells, strict=True):  # each column's boxes as wide as each other
        assert len({display_width(c) for c in column}) == 1
    assert all(c[0] == c[-1] == NBSP for row in cells for c in row)  # a space inside each box
    assert cells[2][1] == f"{NBSP * 2}+31¹{NBSP}"  # numbers right-aligned
    width = max(sum(display_width(c) for c in row) + len(row) - 1 for row in cells)
    assert width <= 46  # fits a phone without wrapping
    assert e.footer.text == "Day 6/28" and e.timestamp == NOW  # the dates are in the heading


def test_history_view_days_without_battles():
    """No defenses lost reads -0⁰ (a defense never gains), no change 0."""
    days = [{"player_tag": TAG, "legend_day": "2026-11-02", "start_trophies": 4971, "end_trophies": 4971}]
    e = history(summary=repo.build_season(days, []))
    assert table_rows(e)[1] == ["11/02", "+0⁰", "-0⁰", "0", "4971", "—"]


def test_history_view_ranks_each_day():
    """The end-of-day global rank where the bot has one; today's row, the live rank."""
    e = history(ranks={"2026-11-02": 7503}, rank_now=3270, today=1)
    rows = table_rows(e)
    assert rows[1][-1] == "#7503" and rows[2][-1] == "#3270"


def test_history_view_days_only_the_nightly_ranking_knows():
    """Their trophies and rank stand in the table, their battles don't: nobody knows them."""
    ends = {"2026-11-03": 9999, "2026-11-04": 5012}  # Nov 3 is recorded
    e = history(ends=ends, ranks={"2026-11-03": 7503, "2026-11-04": 5400})
    rows = table_rows(e)
    assert rows[2] == ["11/03", "+31¹", "-74¹", "-43", "4975", "#7503"]
    assert rows[3:] == [["11/04", "—", "—", "—", "5012", "#5400"]]
    e = history(summary=repo.SeasonSummary([]), ends=ends)
    assert [row[4] for row in table_rows(e)] == ["FINAL", "9999", "5012"]


RESET_KEY = "↺ beginning of day trophies reset to 5000"
PART_KEY = "* only part of this day was recorded"


def _days(*spans: tuple[str, int, int]) -> list[dict]:
    return [
        {"player_tag": TAG, "legend_day": day, "start_trophies": start, "end_trophies": end}
        for day, start, end in spans
    ]


def finals(e) -> list[str]:
    return [row[4] for row in table_rows(e)[1:]]


def test_history_view_marks_the_weekly_reset():
    """A Monday that began at 5000 though the week ended lower: the weekly reset, marked ↺ in
    that day's FINAL box (in its padding, so the column stays as wide) and explained in the
    footer; no note under the table."""
    days = _days(("2026-11-08", 4980, 4969), ("2026-11-09", 5000, 5070), ("2026-11-10", 5070, 5070))
    e = history(summary=repo.build_season(days, []), today=8)
    cells = table_cells(e)
    padded = [f"{NBSP * 2}4969{NBSP}", f"{NBSP}↺5070{NBSP}", f"{NBSP * 2}5070{NBSP}"]
    assert [row[4] for row in cells[1:]] == padded
    assert len({display_width(row[4]) for row in cells}) == 1
    assert e.description.split("\n")[-1].startswith("`")  # the table is the last thing
    assert e.footer.text == f"Day 9/28 · {RESET_KEY}"


def test_history_view_weekly_reset_after_a_day_only_the_ranking_knows():
    days = _days(("2026-11-06", 5010, 5030), ("2026-11-09", 5000, 5070))
    summary = repo.build_season(days, [])
    assert "↺" in history(summary=summary, ends={"2026-11-08": 4950}).description
    assert "↺" not in history(summary=summary, ends={"2026-11-08": 5000}).description


def test_history_view_marks_a_day_recorded_only_in_part():
    """The battles on record don't lead to its FINAL: marked * in that box and explained in the footer."""
    days = _days(("2026-11-06", 4980, 4985), ("2026-11-07", 4985, 4969))
    e = history(summary=repo.build_season(days, []), cut_short={"2026-11-07"})
    assert [row[4] for row in table_cells(e)[1:]] == [f"{NBSP * 2}4985{NBSP}", f"{NBSP}*4969{NBSP}"]
    assert e.footer.text == f"Day 6/28 · {PART_KEY}"


def test_history_view_both_marks_on_one_day():
    """A Monday after a week that ended under 5000, on which the player left: the column stays as wide."""
    days = _days(("2026-11-08", 4980, 4969), ("2026-11-09", 5000, 5070))
    e = history(summary=repo.build_season(days, []), cut_short={"2026-11-09"})
    assert table_cells(e)[2][4] == f"*↺5070{NBSP}"
    assert len({display_width(row[4]) for row in table_cells(e)}) == 1
    assert e.footer.text.endswith(f" · {RESET_KEY} · {PART_KEY}")


def test_history_view_no_reset_for_a_week_that_ended_at_5000_or_more():
    """The weekly reset only lifts a week that ended under 5000: one that ended at or above it
    carries on as it was."""
    days = _days(("2026-11-08", 5010, 5000), ("2026-11-09", 5000, 5040), ("2026-11-15", 5200, 5150))
    days += _days(("2026-11-16", 5150, 5180))
    e = history(summary=repo.build_season(days, []), today=14)
    assert finals(e) == ["5000", "5040", "5150", "5180"]
    assert "↺" not in e.footer.text


def test_history_view_weekly_reset_only_on_a_monday():
    """A day mid-week that began at 5000 after one under it isn't a reset (the weekly reset is
    Monday's): nothing is marked."""
    days = _days(("2026-11-04", 4995, 4990), ("2026-11-05", 5000, 5030))
    e = history(summary=repo.build_season(days, []))
    assert finals(e) == ["4990", "5030"]
    assert "↺" not in e.footer.text


def test_history_view_no_mark_on_the_season_start():
    """A page is one season, and everyone starts it at 5000: the season reset comes before the
    first row, never between two, so the first day isn't marked."""
    days = _days(("2026-11-02", 5000, 5040), ("2026-11-03", 5040, 5012))
    e = history(summary=repo.build_season(days, []))
    assert finals(e) == ["5040", "5012"]
    assert e.footer.text == "Day 6/28"


def test_history_view_keys_only_for_shown_marks():
    """The footer's keys only when a marked day is in the table (the oldest days may be left off)."""
    days = [
        {
            "player_tag": TAG,
            "legend_day": f"2026-11-{2 + i:02d}",
            "start_trophies": 5001,
            "end_trophies": 5001,
        }
        for i in range(28)
    ]
    days[6]["end_trophies"], days[7]["start_trophies"] = 4990, 5000  # 11/09: a weekly reset
    e = history(summary=repo.build_season(days, []), cut_short={"2026-11-09"}, limit=700)
    assert "11/09" not in [row[0] for row in table_rows(e)]
    assert "↺" not in e.description and "↺" not in e.footer.text and "*" not in e.footer.text
    e = history(summary=repo.build_season(days[:9], []))
    assert "↺" in e.description and "↺" in e.footer.text


def test_history_view_symbols_and_a_finished_season(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"th18": "<:th18:1>", "lt_legend_i": "<:lt_legend_i:2>"})
    e = history(today=None)
    assert e.description.split("\n")[0] == "<:th18:1> Town Hall 18 · <:lt_legend_i:2> **4,949** trophies"
    assert e.footer.text is None and e.timestamp == NOW


def test_history_view_of_a_finished_season_has_only_the_keys_in_its_footer():
    """It said "Day 28/28": every season has 28 days, and this one is over."""
    days = _days(("2026-11-08", 4980, 4969), ("2026-11-09", 5000, 5070))
    over = dict(summary=repo.build_season(days, []), today=None)
    assert history(**over).footer.text == RESET_KEY
    e = history(**over, trophies_estimated=True, cut_short={"2026-11-09"})
    assert e.footer.text == f"{E.FINAL_KEY} · {RESET_KEY} · {PART_KEY}"


def test_history_view_keeps_the_newest_days():
    days = [
        {
            "player_tag": TAG,
            "legend_day": f"2026-11-{2 + i:02d}",
            "start_trophies": 5000,
            "end_trophies": 5001,
        }
        for i in range(28)
    ]
    summary = repo.build_season(days, [])
    e = history(summary=summary, limit=700)
    assert len(e.description) <= 700
    rows = table_rows(e)
    assert rows[0][0] == "DATE" and rows[-1][0] == "11/29"  # the newest kept
    assert len(rows) < 29


def test_history_view_without_days():
    e = history(summary=repo.SeasonSummary([]))
    assert e.description.endswith("No legend days recorded for this season.")
    assert "⚔️ **0** attacks won · 🛡️ **0** defenses won" in e.description


def test_a_phone_does_not_break_a_date_in_two():
    """ "Week of Dec 28 – Jan" stood there with "4" on the next line."""
    assert E.season_span(season_by_id("2026-12-28")) == "28\xa0Dec\xa02026 – 25\xa0Jan\xa02027"
    assert E.week_span("2026-12-28") == "Dec\xa028 – Jan\xa04"


# ------------------------------------------------------------------ D. the clan on the season card


def _card(**kw):
    days = tuple(cards.SeasonPoint(datetime(2026, 11, 2 + i).date()) for i in range(28))
    base = cards.SeasonCard(
        player_name="K!NG ALFRED", player_tag=TAG, season="Nov 2 – Nov 30, 2026", days=days
    )
    return dataclasses.replace(base, **kw)


def test_the_clan_shows_over_the_name():
    plain = open_png(cards.render_legend_season(_card())).convert("RGB")
    with_clan = open_png(cards.render_legend_season(_card(clan_name="KiNG oF ClAn", clan_badge=badge_png())))
    name_only = open_png(cards.render_legend_season(_card(clan_name="KiNG oF ClAn"))).convert("RGB")
    eyebrow = (146, 36, 480, 66)  # right of the logo, over the player's name
    assert plain.crop(eyebrow).tobytes() != with_clan.convert("RGB").crop(eyebrow).tobytes()
    assert name_only.crop(eyebrow).tobytes() != with_clan.convert("RGB").crop(eyebrow).tobytes()
    badge = with_clan.convert("RGB").crop((146, 36, 172, 64))
    colours = [c for _, c in badge.getcolors(maxcolors=100_000)]
    assert any(r > 100 and b > 150 and g < 90 for r, g, b in colours)  # the purple badge
    long = _card(
        player_name="戦Supercalifragilistic Expialidocious" * 2, clan_name="龍の騎士団 of the north" * 3
    )
    assert open_png(cards.render_legend_season(long)).size == (1000, cards.season_height(long))


def test_no_clan_leaves_the_card_unchanged():
    assert cards.render_legend_season(_card()) == cards.render_legend_season(
        _card(clan_name=None, clan_badge=None)
    )
    assert cards.render_legend_season(_card()) == cards.render_legend_season(_card(clan_badge=badge_png()))


async def test_player_clan_from_the_stored_clan(db, monkeypatch):
    url = "https://api-assets.clashofclans.com/badges/200/x.png"
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, updated_at) VALUES ('#CLAN', 'KiNG oF ClAn', ?, 'x')",
        (url,),
    )
    asked = []

    async def badges(urls):
        urls = list(urls)
        asked.extend(urls)
        return {u: b"png" for u in urls}

    monkeypatch.setattr(cards, "fetch_badges", badges)
    assert await cog._player_clan(NS(db=db), {"clan_tag": "#CLAN"}) == ("KiNG oF ClAn", b"png")
    assert asked == [url]
    assert await cog._player_clan(NS(db=db), {"clan_tag": None}) == (None, None)
    assert await cog._player_clan(NS(db=db), None) == (None, None)


async def test_player_clan_from_the_api_and_failing_soft(db, monkeypatch):
    async def badges(urls):
        return dict.fromkeys(urls)  # the badge couldn't be downloaded

    monkeypatch.setattr(cards, "fetch_badges", badges)

    class Coc:
        async def get_clan(self, tag):
            return NS(name="Night Owls", badge=NS(medium="https://api-assets.clashofclans.com/b.png"))

    assert await cog._player_clan(NS(db=db, coc=Coc()), {"clan_tag": "#OWLS"}) == ("Night Owls", None)

    class Broken:
        async def get_clan(self, tag):
            raise RuntimeError("API down")

    assert await cog._player_clan(NS(db=db, coc=Broken()), {"clan_tag": "#OWLS"}) == (None, None)


async def test_the_season_view_shows_the_clan(db, monkeypatch):
    await _setup(db, monkeypatch)
    await db.execute("UPDATE players SET clan_tag = '#CLAN' WHERE player_tag = ?", (TAG,))
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, updated_at) VALUES "
        "('#CLAN', 'KiNG oF ClAn', 'https://api-assets.clashofclans.com/b.png', 'x')"
    )

    async def badges(urls):
        return {u: badge_png() for u in urls}

    seen = {}
    real = cards.render_legend_season

    def render(card):
        seen["card"] = card
        return real(card)

    monkeypatch.setattr(cards, "fetch_badges", badges)
    monkeypatch.setattr(cards, "render_legend_season", render)
    embed, file = await cog.render_legend_view(NS(db=db), None, "season", TAG, DAY)
    assert file.filename == "legend-season.png" and seen["card"].clan_name == "KiNG oF ClAn"
    assert seen["card"].clan_badge == badge_png()
    assert embed.title == f"Alice ({TAG})"
