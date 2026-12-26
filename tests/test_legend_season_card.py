"""The /legends logs season card: builder, renderer and command."""

import itertools
import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from math import hypot
from types import SimpleNamespace as NS

import coc
import discord
import pytest
from PIL import ImageDraw
from test_cards import CYAN, LIME, PINK, contrast, open_png, picture, spot
from test_legend_not_followed import Api

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import season_by_id

SEASON = "2026-11-02"
TAG = "#2PQ8VLYC0"
NOW = datetime(2026, 11, 7, 18, tzinfo=UTC)  # day 6 of the season


def ev(day, kind, trophies, stars=None, battle_type=None):
    return {
        "player_tag": TAG,
        "legend_day": day,
        "kind": kind,
        "trophies": trophies,
        "occurred_at": f"{day}T10:00:00+00:00",
        "stars": stars,
        "destruction": None if stars is None else 90,
        "battle_type": battle_type,
    }


def build(days, *, season=SEASON, start=5000, skip=(), lower=False, inferred=()):
    """A season of ``days`` legend days: 8 attacks (3★, 3★, 2★ ...) and 8 defenses a day in
    Legend I; a few gains on defense below it."""
    first = date.fromisoformat(season)
    day_rows, events = [], []
    trophies = start
    for i in range(days):
        if i in skip:
            continue
        day = (first + timedelta(days=i)).isoformat()
        begin = trophies
        logged = i not in inferred
        hits = (
            [("attack", 30, 3), ("attack", 20, 2), ("defense", 8, 1), ("defense", 4, 0)]
            if lower
            else [("attack", 40, 3)] * 5
            + [("attack", 24, 2)] * 3
            + [("defense", -40, 3)] * 3
            + [("defense", -20, 2)] * 5
        )
        for kind, t, stars in hits:
            events.append(ev(day, kind, t, stars if logged else None))
            trophies += t
        day_rows.append(
            {"player_tag": TAG, "legend_day": day, "start_trophies": begin, "end_trophies": trophies}
        )
    return repo.build_season(day_rows, events), trophies


def card_for(summary, *, season=SEASON, now=NOW, name="Alice", trophies_now=None, **kw):
    return cog.season_card(
        name=name,
        tag=TAG,
        window=season_by_id(season),
        summary=summary,
        now=now,
        trophies_now=trophies_now,
        **kw,
    )


# ------------------------------------------------------------------ star breakdowns


def test_star_counts():
    s = cards.star_counts([3, 3, 2, None, 0, 5, -1])
    assert s.counts == (2, 0, 1, 3) and s.missing == 1 and s.total == 6
    assert s.share(3) == 0.5 and s.triple_rate == 0.5 and s.share(1) == 0
    empty = cards.star_counts([None, None])
    assert empty.total == 0 and empty.missing == 2 and empty.triple_rate is None and empty.share(3) == 0


def test_autofill_is_not_a_battle_and_inferred_battles_lack_stars():
    day = "2026-11-02"
    summary = repo.build_season(
        [{"player_tag": TAG, "legend_day": day, "start_trophies": 5000, "end_trophies": 4950}],
        [
            ev(day, "attack", 40, 3),
            ev(day, "attack", 30),  # inferred from a trophy change: no stars
            ev(day, "defense", -40, 3),
            ev(day, "defense", -50, battle_type="autofill"),
        ],
    )
    card = card_for(summary)
    assert card.attack_stars == cards.StarCounts((0, 0, 0, 1), missing=1)
    assert card.defense_stars == cards.StarCounts((0, 0, 0, 1), missing=0)
    assert (card.attacks, card.defenses, card.auto_defenses) == (2, 2, 1)


# ------------------------------------------------------------------ builder


def test_early_season():
    summary, trophies = build(6)
    card = card_for(summary, trophies_now=trophies)
    assert (
        len(card.days) == 28
        and card.days[0].day == date(2026, 11, 2)
        and card.days[-1].day == date(2026, 11, 29)
    )
    assert card.today == 5
    assert all(p.end is None and p.net is None for p in card.days[6:])  # the rest of the season
    assert len(card.shown) == 6 and card.shown[-1].day == date(2026, 11, 7)  # the season so far
    assert card.season == "Nov 2 – Nov 30, 2026"
    assert card.trophies == trophies == card.days[5].end  # today's point: the trophies now
    assert card.offense_per_day == 272 and card.defense_per_day == -220 and card.net_per_day == 52
    assert (card.attack_days, card.defense_days, card.net_days, card.cap) == (5, 5, 5, 8)  # not today
    first = card.days[0]
    assert (first.offense, first.defense, first.attacks, first.defenses, first.net) == (272, -220, 8, 8, 52)
    assert card.attack_stars.counts == (0, 0, 18, 30) and card.attack_stars.triple_rate == 30 / 48
    assert card.defense_stars.counts == (0, 0, 30, 18)


def test_full_past_season():
    summary, trophies = build(28, season="2026-10-05")
    card = card_for(summary, season="2026-10-05")
    assert card.today is None and card.net_days == 28 and len(card.shown) == 28
    assert card.trophies == trophies == card.days[-1].end  # final: the last day's end
    assert card.trophies == 5000 + 28 * 52


def averages(card):
    return (card.offense_per_day, card.defense_per_day, card.net_per_day)


def unfinished(days: int, *hits) -> repo.SeasonSummary:
    """A season with ``days`` full days, then today's ``hits`` so far."""
    summary, _ = build(days)
    today = (date.fromisoformat(SEASON) + timedelta(days=days)).isoformat()
    running = repo.build_season([], [ev(today, *hit) for hit in hits])
    return repo.SeasonSummary(summary.days + running.days)


def test_a_day_that_is_not_over_changes_no_average():
    """Three defenses in the morning counted as a whole day: +264 offense, -230 defense, net 0."""
    card = card_for(unfinished(5, *[("defense", -10, 1)] * 3))
    assert averages(card) == (272, -220, 52)  # attacks and defenses together give the net
    assert (card.attack_days, card.defense_days, card.net_days) == (5, 5, 5)
    assert card.shown[-1].net == -30  # today so far


def test_the_first_day_of_a_season_shows_its_running_numbers():
    now = datetime(2026, 11, 2, 18, tzinfo=UTC)
    card = card_for(unfinished(0, ("attack", 40, 3), ("attack", 24, 2), ("defense", -10, 1)), now=now)
    assert averages(card) == (64, -10, 54)
    assert (card.attack_days, card.defense_days, card.net_days) == (1, 1, 1)


def recorded_in_part(days: int, *hits, lower: bool = False) -> tuple[repo.SeasonSummary, str]:
    """A season with ``days`` full days, then one with only these ``hits``: (summary, that day)."""
    summary, _ = build(days, lower=lower)
    day = (date.fromisoformat(SEASON) + timedelta(days=days)).isoformat()
    [cut] = repo.build_season([], [ev(day, *hit) for hit in hits]).days
    cut.stats.weekly = lower
    return repo.SeasonSummary([*summary.days, cut]), day


def test_a_day_recorded_only_in_part_changes_no_average():
    """Alice left the clan after her attacks: +120 without the defenses that followed."""
    summary, day = recorded_in_part(4, *[("attack", 40, 3)] * 3)
    card = card_for(summary, cut_short={day})
    assert averages(card) == (272, -220, 52)
    assert (card.attack_days, card.defense_days, card.net_days) == (4, 4, 4)
    assert (card.attacks, card.attack_stars.counts[3]) == (35, 23)  # its battles stay
    assert [p.partial for p in card.shown] == [False] * 4 + [True, False]


def test_without_a_full_day_the_others_are_all_there_is():
    summary, day = recorded_in_part(0, ("attack", 40, 3), ("defense", -10, 1))
    card = card_for(summary, cut_short={day})
    assert averages(card) == (40, -10, 30) and card.net_days == 1


def test_a_weekly_leagues_day_recorded_in_part_counts():
    """The week's attacks are all on it: without it the net would be the defenses alone."""
    summary, day = recorded_in_part(4, *[("attack", 40, 3)] * 6, lower=True)
    for d in summary.days[:-1]:
        d.stats.attacks, d.stats.attack_hits = [], []
    card = card_for(summary, cut_short={day}, league="Legend League II")
    assert averages(card) == (240, 12, 57.6)
    assert (card.attack_days, card.defense_days, card.net_days) == (1, 4, 5)


def test_a_day_recorded_only_in_part_has_the_mark_of_the_text_page(monkeypatch):
    summary, day = recorded_in_part(4, *[("attack", 40, 3)] * 3)
    whole, cut = card_for(summary), card_for(summary, cut_short={day})
    assert _texts_in(monkeypatch, "_day_strip", whole).count("+120") == 1
    strip = _texts_in(monkeypatch, "_day_strip", cut)
    assert strip.count(f"+120{E.PART_MARK}") == 1 and "+120" not in strip
    heads = [" ".join(_texts_in(monkeypatch, "_season_trajectory", card)) for card in (whole, cut)]
    assert [E.PART_KEY in head for head in heads] == [False, True]
    last_day = replace(cut, days=cut.days[:5], today=None)
    assert f"+120{E.PART_MARK}" in _texts_in(monkeypatch, "_today_tile", last_day)


DATE_CHIP = (255, 255, 255, 8)  # what a date in the day strip stands on


@pytest.mark.parametrize("sunday_recorded", [True, False])
def test_a_weekly_reset_has_the_mark_of_the_text_page(monkeypatch, sunday_recorded):
    """The first week ended at 4,864: with +52, Monday ended at 5,052 and not at 4,916."""
    summary, _ = build(15, start=4500)
    summary.days[7].start, summary.days[7].end = 5000, 5052
    ends = {}
    if not sunday_recorded:
        ends = {"2026-11-08": summary.days.pop(6).end}  # known from the nightly ranking
    card = card_for(summary, now=datetime(2026, 11, 16, 18, tzinfo=UTC), day_ends=ends)
    [row] = [r for r in E.season_table(summary, season_by_id(SEASON), None, ends) if E.RESET_MARK in r]
    assert "11/09" in row and [p.day for p in card.shown if p.reset] == [date(2026, 11, 9)]
    [mark] = [t for t in _drawn_in(monkeypatch, "_day_strip", card) if t.text == E.RESET_MARK]
    chips = _boxes(monkeypatch, card, lambda kw: kw.get("fill") == DATE_CHIP)[-15:]
    (_, top, right, bottom), (left, *_) = chips[7:9]  # beside its own date
    assert right + 3 < mark.left and mark.right < left - 3 and top < mark.y < bottom
    assert " ".join(_texts_in(monkeypatch, "_season_trajectory", card)).count(E.RESET_KEY) == 1


def test_without_a_weekly_reset_there_is_no_mark_and_no_key(monkeypatch):
    """A season's first day began at 5000 for everybody, and a week that ended over it goes on from there."""
    card = card_for(build(15)[0], now=datetime(2026, 11, 16, 18, tzinfo=UTC))
    texts = _texts_in(monkeypatch, "_season_trajectory", card)
    assert not any(p.reset for p in card.shown) and not [t for t in texts if E.RESET_MARK in t]


def test_both_keys_and_the_rank_fit_the_line_above_the_chart(monkeypatch):
    card = card_for(build(1)[0])
    day = replace(card.days[0], rank=88888, reset=True, partial=True)
    drawn = _drawn_in(monkeypatch, "_season_trajectory", replace(card, days=(day,), today=None))
    [line] = [t for t in drawn if E.RESET_KEY in t.text]
    assert line.text == f"Trophies at the end of each day · global rank · {E.RESET_KEY} · {E.PART_KEY}"
    assert line.right <= cards.WIDTH - cards.PAD - 22


def test_untracked_days_are_gaps():
    summary, _ = build(22, skip=(4, 5, 6, 15), inferred=(9,))
    card = card_for(summary, now=datetime(2026, 11, 23, 18, tzinfo=UTC), trophies_now=9999)
    assert card.today == 21 and card.trophies == 9999
    assert [i for i, p in enumerate(card.days[:22]) if p.end is None] == [4, 5, 6, 15]
    assert card.net_days == 17  # 18 recorded, and today isn't over
    assert card.attack_stars.missing == 8 and card.defense_stars.missing == 8


def test_tracking_started_mid_season():
    summary, _ = build(8)
    late = repo.SeasonSummary(summary.days[3:])  # first tracked day: Nov 5
    card = card_for(late, now=datetime(2026, 11, 9, 18, tzinfo=UTC))
    assert [p.end is None for p in card.shown] == [True] * 3 + [False] * 5
    assert card.attack_days == 4 and card.net_days == 4


def known_from_the_ranking():
    """A season followed on Nov 8, 9 and 10 only. The nightly ranking has 20 other days, the peak among
    them: (summary, trophies by day, ranks by day)."""
    summary, _ = build(9, start=4900, skip=range(6))
    ends = {f"2026-11-{d:02d}": 5000 + 10 * d for d in (*range(4, 8), *range(11, 27))}
    ends["2026-11-20"] = 5400
    return summary, ends, {d: 6000 - t for d, t in ends.items()}


@pytest.mark.parametrize("nights", [{}, {"2026-11-09": 5031}])
def test_a_day_with_only_a_last_count(nights):
    """The table and the card below it say the same, and the nightly ranking knows better."""
    summary, _ = build(8, start=4900)
    summary.days[-1] = replace(summary.days[-1], end=None, about=5040)
    [*_, row] = E.season_table(summary, season_by_id(SEASON), None, nights)
    [*_, point] = [p for p in card_for(summary, day_ends=nights).days if p.end is not None]
    final = "5031" if nights else "~5040"
    assert row.replace("`", "").split()[4] == point.end_text.replace(",", "") == final


def test_days_only_the_nightly_ranking_knows():
    summary, ends, ranks = known_from_the_ranking()
    now = datetime(2026, 11, 27, 18, tzinfo=UTC)
    alone = card_for(summary, now=now)
    card = card_for(summary, now=now, day_ranks=ranks, day_ends={**ends, "2026-11-10": 5030})
    assert [p.end for p in card.shown[:2]] == [None, None]
    assert [p.end for p in card.shown[2:6]] == [5040, 5050, 5060, 5070]
    assert [p.end for p in card.shown[6:9]] == [4952, 5004, 5056]  # recorded: the bot's own count
    assert [p.end for p in card.shown[9:]] == [*list(ends.values())[4:], None]
    assert card.peak == 5400 and alone.peak == 5056
    assert (card.trophies, card.rank, card.rank_day) == (5260, 740, date(2026, 11, 26))
    averages = ("offense_per_day", "defense_per_day", "net_per_day", "attack_days", "net_days")
    assert all(getattr(card, a) == getattr(alone, a) for a in averages)


def test_ranks_live_or_the_latest_end_of_day():
    summary, trophies = build(6)
    ranks = {"2026-11-03": 900, "2026-11-05": 812, "2026-11-20": 1}  # a future day is never shown
    card = card_for(summary, trophies_now=trophies, day_ranks=ranks)
    assert [p.rank for p in card.shown] == [None, 900, None, 812, None, None]
    assert (card.rank, card.rank_day) == (812, date(2026, 11, 5))  # not live: from the end of a day
    live = card_for(summary, trophies_now=trophies, day_ranks=ranks, rank_now=150)
    assert (live.rank, live.rank_day) == (150, None)
    past = card_for(
        build(28, season="2026-10-05")[0], season="2026-10-05", rank_now=150, day_ranks={"2026-11-01": 77}
    )
    assert (past.rank, past.rank_day) == (77, date(2026, 11, 1))  # a past season ignores the live rank
    assert (card_for(summary).rank, card_for(summary).rank_day) == (None, None)


@pytest.mark.parametrize(
    ("now", "league", "trophies_now", "ends", "ranked"),
    [
        ("2026-11-09", "Legend League II", 231, {}, False),  # demoted this Monday, and a battle since
        ("2026-11-09", "Legend League II", 4870, {}, True),  # the game still has the count of before
        ("2026-12-01", "Legend League II", None, {"2026-11-29": 900}, False),  # the season ended there
        ("2026-11-16", "Legend League I", 5000, {"2026-11-15": 900}, False),  # promoted again
    ],
)
def test_a_rank_stands_beside_the_trophies_it_is_from(now, league, trophies_now, ends, ranked):
    """Those of a weekly league begin at 0, and had the global rank of the week before beside them."""
    card = card_for(
        repo.SeasonSummary([]),
        now=datetime.fromisoformat(f"{now}T18:00:00+00:00"),
        trophies_now=trophies_now,
        league=league,
        day_ends={"2026-11-08": 4870, **ends},
        day_ranks={"2026-11-08": 9000},
    )
    assert card.trophies == (trophies_now if trophies_now is not None else 900)
    assert (card.rank, card.rank_day) == ((9000, date(2026, 11, 8)) if ranked else (None, None))
    assert card.days[6].rank == 9000  # the day keeps its own


def test_battle_caps_follow_the_league():
    summary, _ = build(6)
    assert card_for(summary, league="Legend I").cap == 8
    assert card_for(summary, league="Legend II").cap is None  # weekly tournaments have no daily cap


def test_lower_tier_defenses_gain():
    summary, _ = build(10, start=3900, lower=True)
    card = card_for(summary, now=datetime(2026, 11, 11, 18, tzinfo=UTC))
    assert card.defense_per_day == 12 and card.offense_per_day == 50 and card.net_per_day == 62


def test_empty_season():
    card = card_for(repo.SeasonSummary([]))
    assert card.trophies is None and card.peak is None and card.net_days == 0
    assert (card.rank, card.attack_days) == (None, 0)
    assert card.offense_per_day is None and card.attack_stars.total == 0


# ------------------------------------------------------------------ renderer


@pytest.mark.parametrize(
    ("days", "kw", "now"),
    [
        (6, {}, NOW),  # early season
        (28, {"season": "2026-10-05"}, NOW),  # a full past season
        (22, {"skip": (4, 5, 6, 15), "inferred": (9, 10)}, datetime(2026, 11, 23, 18, tzinfo=UTC)),
        (12, {"start": 3900, "lower": True}, datetime(2026, 11, 13, 18, tzinfo=UTC)),
        (0, {}, NOW),  # nothing recorded yet
    ],
)
def test_render_is_a_png_of_the_expected_size(days, kw, now):
    summary, trophies = build(days, **kw)
    card = card_for(
        summary, season=kw.get("season", SEASON), now=now, trophies_now=trophies if days else None
    )
    im = open_png(cards.render_legend_season(card))
    assert im.size == (cards.WIDTH, cards.season_height(card))


@pytest.mark.parametrize("name", ["龍の騎士 Alice", "قراف Night Owl", "전설의 용사", "⚡🔥", ""])
def test_cjk_arabic_and_undrawable_names(name):
    summary, trophies = build(3)
    card = card_for(summary, name=name, trophies_now=trophies)
    im = open_png(cards.render_legend_season(card))
    assert im.size == (1000, cards.season_height(card))


def test_gaps_break_the_line():
    """No line is drawn across untracked days: the plot is empty between the days around a gap."""
    summary, _ = build(12, skip=(4, 5, 6))
    card = card_for(summary, now=datetime(2026, 11, 13, 18, tzinfo=UTC))
    im = open_png(cards.render_legend_season(card)).convert("RGB")
    slot = (cards.PLOT_R - cards.PLOT_L) / len(card.shown)  # the season so far: 12 days
    x = round(cards.PLOT_L + 5.5 * slot)  # the middle of the gap
    column = [im.getpixel((x, y)) for y in range(cards.PLOT_TOP, cards.PLOT_TOP + cards.PLOT_H)]
    assert not any(r > 180 and g > 120 and b < 120 for r, g, b in column)  # no gold line
    x = round(cards.PLOT_L + 1.0 * slot)  # between two tracked days: the line is there
    column = [im.getpixel((x, y)) for y in range(cards.PLOT_TOP, cards.PLOT_TOP + cards.PLOT_H)]
    assert any(r > 180 and g > 120 and b < 120 for r, g, b in column)


def test_each_row_of_the_strip_is_a_week(monkeypatch):
    """Ten days a row were too small to read on a phone. A season starts on a Monday."""
    assert [cards.strip_rows(n) for n in (0, 1, 7, 8, 14, 15, 28)] == [1, 1, 1, 2, 2, 3, 4]
    places = {}
    tracked = cards._tracked

    def spy(draw, x, baseline, text, *args):
        places[text] = (x, baseline)
        tracked(draw, x, baseline, text, *args)

    monkeypatch.setattr(cards, "_tracked", spy)
    cards.render_legend_season(card_for(build(28, season="2026-10-05")[0], season="2026-10-05"))
    days = [date(2026, 10, 5) + timedelta(i) for i in range(28)]
    at = [places[f"{d:%b %d}".upper()] for d in days]
    left = min(x for x, _ in at)
    assert [d.strftime("%a %d") for d, (x, _) in zip(days, at, strict=True) if x == left] == [
        "Mon 05",
        "Mon 12",
        "Mon 19",
        "Mon 26",
    ]
    assert len({x for x, _ in at}) == 7 and len({y for _, y in at}) == 4


def _boxes(monkeypatch, card, wanted) -> list[tuple[float, ...]]:
    """The boxes on the season card (left, top, right, bottom) whose drawing options are ``wanted``."""
    boxes = []
    draw_box = cards._Pen.rounded_rectangle

    def box(self, xy, *args, **kw):
        if wanted(kw):
            boxes.append(tuple(v / cards.SCALE for v in xy))
        return draw_box(self, xy, *args, **kw)

    with monkeypatch.context() as m:
        m.setattr(cards._Pen, "rounded_rectangle", box)
        cards.render_legend_season(card)
    return boxes


@pytest.mark.parametrize("days", [1, 2, 3, 7])
def test_todays_box_is_no_wider_than_in_a_full_week(monkeypatch, days):
    """On the first day of a season it ran across the whole card."""
    card = card_for(build(days)[0], now=datetime(2026, 11, 1 + days, 18, tzinfo=UTC))
    [(left, _, right, _)] = _boxes(monkeypatch, card, lambda kw: kw.get("outline") == (*cards.GOLD, 120))
    assert 100 < right - left <= 120


def _chart(monkeypatch, ends, rank: int | None = 88888) -> NS:
    """The chart of a season with these trophies and this rank every day: the boxes of each labelled day's
    trophies and rank, from left to right, the line as many points, and the dots."""
    first = date(2026, 11, 2)
    points = [cards.SeasonPoint(first + timedelta(i), end, rank=rank) for i, end in enumerate(ends)]
    card = replace(card_for(build(1)[0]), days=points, today=None)
    line, dots, smooth = [], [], cards._smooth

    def spy(points):
        dots.extend((x / cards.SCALE, y / cards.SCALE) for x, y in points)
        line.extend((x / cards.SCALE, y / cards.SCALE) for x, y in smooth(points, 200))
        return smooth(points)

    pills = sorted(_boxes(monkeypatch, card, lambda kw: kw.get("fill") == (*cards.SURFACE, 240)))
    chips = sorted(_boxes(monkeypatch, card, lambda kw: kw.get("fill") == (*cards.SURFACE, 235)))
    with monkeypatch.context() as m:
        m.setattr(cards, "_smooth", spy)
        cards.render_legend_season(card)
    return NS(labels=list(zip(pills, chips, strict=True) if rank else zip(pills)), line=line, dots=dots)


def _apart(labels) -> bool:
    """Whether the labels of two days that stand at the same height have a gap that can be seen."""
    return all(
        max(l1, l2) - min(r1, r2) >= 3 or min(b1, b2) <= max(t1, t2)
        for day, other in itertools.combinations(labels, 2)
        for (l1, t1, r1, b1), (l2, t2, r2, b2) in itertools.product(day, other)
    )


@pytest.mark.parametrize("days", [13, 14, 20, 23, 25, 26, 28])
@pytest.mark.parametrize("trophies", [(5190, 5197), (4444, 4444)])  # the second: the widest number there is
def test_no_label_on_the_chart_covers_another(monkeypatch, trophies, days):
    """The ones moved away from the edge of the chart did: 5,194 lay on 5,197. On day 13 most touched."""
    chart = _chart(monkeypatch, [trophies[i % 2] for i in range(days)])
    assert len(chart.labels) >= (6 if trophies == (5190, 5197) else 2)
    assert all(
        box[2] <= cards.WIDTH - cards.PAD - 8 for day in chart.labels for box in day
    )  # inside the panel
    assert _apart(chart.labels)


# A made-up season with rises, drops, flat stretches and turns. After 17, 22, 26 and 28 days its peak was
# yesterday.
UPS_AND_DOWNS = [
    *(5040, 5062, 5062, 4998, 5031, 5120, 5117, 5054, 5054, 5166, 5201, 5188, 5090, 5095),
    *(5173, 5260, 5181, 5180, 5182, 5240, 5312, 5305, 5222, 5236, 5341, 5290, 5355, 5330),
]


@pytest.mark.parametrize("days", [14, 17, 20, 22, 24, 26, 28])
def test_the_labels_of_a_long_season_leave_its_line_free(monkeypatch, days):
    """The trophies stood over their day and the rank under it, also where the line or another day was."""
    chart = _chart(monkeypatch, UPS_AND_DOWNS[:days])
    for left, top, right, bottom in itertools.chain(*chart.labels):
        assert not [1 for x, y in chart.line if left < x < right and top < y < bottom]
        away = [hypot(max(left - x, 0, x - right), max(top - y, 0, y - bottom)) for x, y in chart.dots]
        assert min(away) > 3  # a dot is 4 from its middle to its edge
    assert _apart(chart.labels)


def test_no_label_reaches_the_dates_under_the_chart(monkeypatch):
    """In the weekly leagues a week starts at 0 on the chart's lowest line: there is no room under it."""
    weeks = [[0, 40, 90, 700, 1300, 1900, 2500], [30, 60, 800, 1500, 1500, 2400, 2400]]
    for ends in (weeks[0], weeks[0] * 2 + weeks[1] * 2):
        labels = _chart(monkeypatch, ends, rank=None).labels
        assert labels and all(
            box[3] <= cards.PLOT_TOP + cards.PLOT_H + cards.STRIP_GAP - 10 for day in labels for box in day
        )


def test_labels_only_move_where_the_line_is_in_their_way(monkeypatch):
    """A peak has both of them over it and a low both under it, the rest one over and one under."""

    def places(ends, labelled) -> list[tuple[int, int]]:
        chart = _chart(monkeypatch, ends)
        return [
            tuple(round((top + bottom) / 2 - chart.dots[day][1]) for _, top, _, bottom in labels)
            for day, labels in zip(labelled, chart.labels, strict=True)
        ]

    ends = [*[5000] * 6, 5200, *[5000] * 6, 4800, *[5000] * 6]
    assert places(ends, (0, 6, 13, 19)) == [(-21, 21), (-42, -21), (21, 42), (-21, 21)]
    assert places([5044] * 13, range(13)) == [(-21, 21)] * 13  # as close as they get when all have one


def test_the_chart_has_no_trophies_below_zero():
    """Below Legend League I a week starts at 0: the axis went down to -1,000."""
    assert cards._chart_ticks([0, 800, 2800])[0] == 0
    assert cards._chart_ticks([0])[0] == 0
    assert cards._chart_ticks([4950, 5180])[0] < 4950


def test_point_labels():
    def x_at(i, col=60.0):
        return cards.PLOT_L + (i + 0.5) * col

    points = [
        (i, cards.SeasonPoint(date(2026, 11, 2 + i), end)) for i, end in enumerate((5000, 5100, 4950, 5050))
    ]
    assert cards._labelled(points, lambda i: x_at(i, 80)) == points  # few days: every point
    many = [(i, cards.SeasonPoint(date(2026, 10, 5) + timedelta(days=i), 5000 + 10 * i)) for i in range(28)]
    many[20] = (20, cards.SeasonPoint(many[20][1].day, 9999))  # the peak
    kept = [i for i, _ in cards._labelled(many, lambda i: x_at(i, 30))]
    assert kept == [27, 20, 0]  # latest, peak, low (also the first); spaced at least 64 px apart
    assert cards._labelled([], x_at) == []


# A real season so far: two flat stretches, a peak held for two days, then a bad start to today.
SEASON_ENDS = [
    4985,
    *[4971] * 4,
    4969,
    4992,
    *[5070] * 5,
    5039,
    5039,
    5044,
    5124,
    *[5123] * 4,
    5180,
    5180,
    5026,
]


def test_a_long_season_labels_each_rise_and_drop():
    points = [(i, cards.SeasonPoint(date(2026, 11, 30) + timedelta(i), v)) for i, v in enumerate(SEASON_ENDS)]
    slot = (cards.PLOT_R - cards.PLOT_L) / len(points)
    kept = cards._labelled(points, lambda i: cards.PLOT_L + (i + 0.5) * slot)
    # The peak is labelled on the day it was reached: the day after is too close to today's label.
    assert sorted(i for i, _ in kept) == [0, 5, 7, 12, 15, 20, 22]
    assert [i for i, _ in kept][:4] == [22, 20, 5, 0]  # the latest, peak, low and first come first


@pytest.mark.parametrize("days", [17, 22, 26, 28])
def test_the_peak_is_labelled_right_before_the_latest_day_too(days):
    """It was too close to the latest day's label, and the chart didn't say how high the player had been."""
    points = [
        (i, cards.SeasonPoint(date(2026, 11, 2) + timedelta(i), end))
        for i, end in enumerate(UPS_AND_DOWNS[:days])
    ]
    assert [i for i, _ in cards._labelled(points, cards._chart_x(days))][:2] == [days - 1, days - 2]


@pytest.mark.parametrize("last", [5190, 5180])  # 5,180: the peak was reached the day before and held
def test_a_steady_climb_only_labels_its_ends(last):
    ends = [*(5000 + 10 * i for i in range(19)), last]
    points = [(i, cards.SeasonPoint(date(2026, 11, 2) + timedelta(i), end)) for i, end in enumerate(ends)]
    assert [i for i, _ in cards._labelled(points, lambda i: 41.6 * i)] == [19, 0]


def _drawn(monkeypatch, card) -> list[str]:
    """Every text the season card draws."""
    texts = []
    real = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *args, **kw):
        texts.append(text)
        return real(self, xy, text, *args, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    cards.render_legend_season(card)
    return texts


def _season_texts(
    monkeypatch, days: int, ranks: dict[int, int], today: bool = True
) -> tuple[list[str], object]:
    """Every text the season card draws after ``days`` days, and the card. ``ranks``: by day index."""
    summary, trophies = build(days)
    first = date.fromisoformat(SEASON)
    now = datetime(2026, 11, 1, 18, tzinfo=UTC) + timedelta(days=days)
    by_day = {(first + timedelta(i)).isoformat(): rank for i, rank in ranks.items()}
    card = card_for(summary, now=now, trophies_now=trophies, day_ranks=by_day)
    return _drawn(monkeypatch, card), card


def test_the_season_over_new_year_fits_the_headline(monkeypatch):
    summary, trophies = build(8, season="2026-12-28")
    now = datetime(2027, 1, 4, 18, tzinfo=UTC)
    card = card_for(summary, season="2026-12-28", now=now, trophies_now=trophies)
    assert "Dec 28 – Jan 25, 2027" in _drawn(monkeypatch, card)


def test_the_rank_under_the_trophies_doesnt_cut_the_season(monkeypatch):
    """The longest season name there is, beside a five-digit rank with its day."""
    summary, _ = build(28, season="2026-11-30")
    now = datetime(2026, 12, 28, 18, tzinfo=UTC)
    card = card_for(summary, season="2026-11-30", now=now, day_ranks={"2026-12-27": 10234})
    texts = _drawn(monkeypatch, card)
    assert "Nov 30 – Dec 28, 2026" in texts and " · end of Dec 27" in texts


@pytest.mark.parametrize("trophies", [5303, 4444])  # the widest number there is
def test_a_final_that_isnt_the_games_own_is_marked(monkeypatch, trophies):
    """Also beside the longest season name there is: the mark took its room."""
    summary, _ = build(28, season="2026-11-30")
    now = datetime(2026, 12, 28, 18, tzinfo=UTC)
    card = replace(card_for(summary, season="2026-11-30", now=now), trophies=trophies)
    assert f"{trophies:,}" in _texts_in(monkeypatch, "_season_header", card)
    head = _texts_in(monkeypatch, "_season_header", replace(card, trophies_estimated=True))
    assert f"~{trophies:,}" in head and "Nov 30 – Dec 28, 2026" in head


@pytest.mark.parametrize(
    ("estimated", "said"),
    [(False, ["FINAL TROPHIES", "Final  ·  28 days"]), (True, ["LAST COUNT", "Season over  ·  28 days"])],
)
def test_a_marked_count_is_not_called_final(monkeypatch, estimated, said):
    """It said FINAL TROPHIES ~5,303, also under the page of a day, which has no key to the mark."""
    card = card_for(build(28, season="2026-10-05")[0], season="2026-10-05")
    head = "".join(_texts_in(monkeypatch, "_season_header", replace(card, trophies_estimated=estimated)))
    words = ("FINAL TROPHIES", "LAST COUNT", "Final  ·  28 days", "Season over  ·  28 days")
    assert [w for w in words if w in head] == said


def test_each_average_says_its_days(monkeypatch):
    texts, _ = _season_texts(monkeypatch, 6, {})
    assert texts.count("5 active days") == 3


@pytest.mark.parametrize(
    ("missing", "auto", "note"),
    [
        (0, 0, None),
        (0, 1, "1 Auto Defense"),
        (0, 14, "14 Auto Defenses"),
        (1, 0, "1 battle without star data (from trophy changes)"),
        (12, 14, "12 battles without star data (from trophy changes) · 14 Auto Defenses"),
    ],
)
def test_the_defenses_without_stars_are_explained(monkeypatch, missing, auto, note):
    """ "183 defenses" stood over star rows that add up to 182."""
    texts = []
    real = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *args, **kw):
        texts.append((text, kw["font"]))
        return real(self, xy, text, *args, **kw)

    day = "2026-11-02"
    hits = [("defense", -40, 3)] * 3 + [("defense", -30, None)] * missing
    fills = [("defense", -33, None, "autofill")] * auto
    card = card_for(repo.build_season([], [ev(day, *hit) for hit in hits + fills]))
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    cards.render_legend_season(card)
    notes = [(t, font) for t, font in texts if "star data" in t or "Auto Defense" in t]
    assert [t for t, _ in notes] == ([note] if note else [])
    room = cards._px((cards.WIDTH - 2 * cards.PAD - 12) / 2 - 2 * 22)
    assert all(font.getlength(t) <= room for t, font in notes)


@pytest.mark.parametrize(("days", "ranks"), [(6, {}), (6, {3: 900}), (20, {}), (20, {3: 900})])
def test_the_chart_promises_global_ranks_only_when_it_has_one(monkeypatch, days, ranks):
    """There are none in the leagues below Legend I, and on a season's first day."""
    texts, _ = _season_texts(monkeypatch, days, ranks)
    [said] = [t for t in texts if t.startswith("Trophies at the end of each day")]
    assert said == "Trophies at the end of each day" + " · global rank" * bool(ranks)


@pytest.mark.parametrize(("today", "yet"), [(5, " yet"), (None, "")])
def test_nothing_more_comes_in_a_season_that_is_over(monkeypatch, today, yet):
    empty = replace(card_for(repo.SeasonSummary([])), today=today, details=cards.SeasonDetails())
    texts = _drawn(monkeypatch, empty)
    assert f"No legend days recorded{yet}" in texts
    assert f"No attack armies recorded this season{yet}" in texts


def test_every_day_of_a_long_season_shows_its_trophies_and_rank(monkeypatch):
    ranks = {i: 9000 - 37 * i for i in range(1, 19)}  # none for the first day, or today's
    texts, card = _season_texts(monkeypatch, 20, ranks)
    assert len(card.shown) == 20
    for i, p in enumerate(card.shown):
        assert f"{p.end:,}" in texts, p.day
        assert i not in ranks or f"#{ranks[i]:,}" in " ".join(texts), p.day


def _drawn_in(monkeypatch, part: str, card) -> list[NS]:
    """What one part of the season card (a function of ``cards``) writes, with its place, size and colour."""
    texts, drawing = [], []
    draw_text, draw_part = ImageDraw.ImageDraw.text, getattr(cards, part)

    def text(self, xy, text, *args, **kw):
        if drawing and "anchor" in kw:  # without one it's a sign drawn aside, to see if a font has it
            font = kw["font"]
            width = font.getlength(text)
            left = xy[0] - {"l": 0, "m": width / 2, "r": width}[kw["anchor"][0]]
            left, right, y = (v / cards.SCALE for v in (left, left + width, xy[1]))
            size = font.size / cards.SCALE
            texts.append(NS(text=text, left=left, right=right, y=y, size=size, fill=kw["fill"]))
        return draw_text(self, xy, text, *args, **kw)

    def only_here(*args):
        drawing.append(part)
        draw_part(*args)
        drawing.clear()

    with monkeypatch.context() as m:
        m.setattr(ImageDraw.ImageDraw, "text", text)
        m.setattr(cards, part, only_here)
        cards.render_legend_season(card)
    return texts


def _texts_in(monkeypatch, part: str, card) -> list[str]:
    return [t.text for t in _drawn_in(monkeypatch, part, card)]


def _longest_days(days: int) -> cards.SeasonCard:
    """A card whose every day has the longest numbers there are: 30 attacks on one day of a weekly league,
    the defenses of a day in Legend League I and a five-digit rank, and the mark of a weekly reset."""
    first = date(2026, 11, 2)
    points = [
        cards.SeasonPoint(
            first + timedelta(i),
            6888 - i % 2 * 800,
            0,
            1102,
            -278,
            attacks=30,
            defenses=15,
            rank=88888,
            reset=days > 7,
        )
        for i in range(days)
    ]
    return replace(card_for(build(1)[0]), days=points, today=days - 1)


@pytest.mark.parametrize("days", [1, 5, 7, 8, 14, 28, 35])
def test_the_longest_numbers_fit_a_day_of_the_strip(monkeypatch, days):
    card = _longest_days(days)
    drawn = _drawn_in(monkeypatch, "_day_strip", card)
    assert "+1,102/−278" in [t.text for t in drawn]
    assert ("#88,888" in [t.text for t in drawn]) == (days > 13)
    assert (E.RESET_MARK in [t.text for t in drawn]) == (days > 7)
    boxes = _boxes(monkeypatch, card, lambda kw: kw.get("fill") == DATE_CHIP)[-days:]
    middles = sorted({(left + right) / 2 for left, _, right, _ in boxes})
    assert len(middles) == min(days, 7)
    room = min(b - a for a, b in itertools.pairwise(middles)) if days > 1 else 118
    for t in drawn:
        middle = min(middles, key=lambda x: abs(x - (t.left + t.right) / 2))
        assert max(middle - t.left, t.right - middle) <= room / 2 - 2.5, t.text  # 5 between two days
    assert cards.PAD + 4 < min(t.left for t in drawn) and max(t.right for t in drawn) < 1000 - cards.PAD - 4
    assert max(t.y for t in drawn) + 10 < cards.TRAJ_Y + cards.trajectory_height(card)


@pytest.mark.parametrize("days", [3, 13, 28])
def test_the_strip_can_be_read_on_a_phone(monkeypatch, days):
    """Its numbers were 10 and 11 pixels high, some of them dark grey on almost black."""
    drawn = [t for t in _drawn_in(monkeypatch, "_day_strip", _longest_days(days)) if t.text.strip() != "·"]
    assert min(t.size for t in drawn) >= 13
    assert min(contrast(t.fill, cards.PANEL_SURFACE) for t in drawn) >= 4.5


def test_the_strip_counts_attacks_and_defenses_with_the_games_pictures(monkeypatch):
    """8/8 under a day was 8 attacks and 8 defenses, in the tile above it 8 of 8."""
    plain = card_for(build(3)[0])
    sword, shield = picture(PINK), picture(CYAN)
    for icons in ({}, {"ui_sword": sword}, {"ui_sword": b"not a png", "ui_shield": shield}):
        card = replace(plain, icons=icons)
        assert _texts_in(monkeypatch, "_day_strip", card).count("8/8") == 3  # without both pictures
    card = replace(plain, icons={"ui_sword": sword, "ui_shield": shield})
    drawn = [t for t in _drawn_in(monkeypatch, "_day_strip", card) if t.text == "8"]
    assert "8/8" not in _texts_in(monkeypatch, "_day_strip", card) and len(drawn) == 6
    im = open_png(cards.render_legend_season(card)).convert("RGB")
    for i, t in enumerate(drawn):  # each picture stands before its number
        color = im.getpixel((round(t.left) - 11, round(t.y) - 5))
        assert contrast(color, CYAN if i % 2 else PINK) < 1.1, (i, color)


@pytest.mark.parametrize(
    ("days", "known", "in_strip"),
    [
        (13, range(13), False),
        (14, range(14), True),
        (20, (0, 19), False),  # followed on two days far from each other
        (20, (0, 1, 2), True),
    ],
)
def test_the_strip_has_what_the_chart_has_no_room_for(monkeypatch, days, known, in_strip):
    """Each known day's trophies and rank are on the card, and the strip doesn't repeat the chart."""
    first = date(2026, 11, 2)
    points = [
        cards.SeasonPoint(first + timedelta(i), 5000 + 11 * i, rank=900 + i)
        if i in known
        else cards.SeasonPoint(first + timedelta(i), tracked=False)
        for i in range(days)
    ]
    card = replace(card_for(build(1)[0]), days=points, today=None)
    strip = _texts_in(monkeypatch, "_day_strip", card)
    every = _drawn(monkeypatch, card)
    for i in known:
        assert (f"{5000 + 11 * i:,}" in strip) == (f"#{900 + i}" in strip) == in_strip
        assert f"{5000 + 11 * i:,}" in every and f"#{900 + i}" in every


@pytest.mark.parametrize("days", [7, 14])  # on the chart, and in the strip when that has no room
def test_a_last_count_isnt_shown_as_a_days_end(monkeypatch, days):
    """Nobody knows how the day ended on which a player left the clans."""
    points = [
        cards.SeasonPoint(date(2026, 11, 2) + timedelta(i), 1003 + 101 * i, weekly=True, estimated=i == 5)
        for i in range(days)
    ]
    drawn = _drawn(monkeypatch, replace(card_for(build(1)[0]), days=points, today=None))
    assert "~1,508" in drawn and "1,508" not in drawn and "1,407" in drawn


def test_a_day_only_the_ranking_knows_has_no_battles(monkeypatch):
    """Its trophies and rank, and a dash: nobody knows what was won and lost that day."""
    summary, ends, ranks = known_from_the_ranking()
    quiet = repo.SeasonDay("2026-11-11", 5056, 5056, repo.DayStats(TAG))  # followed, but no battles
    now = datetime(2026, 11, 27, 18, tzinfo=UTC)
    card = card_for(repo.SeasonSummary([*summary.days, quiet]), now=now, day_ranks=ranks, day_ends=ends)
    grid = _texts_in(monkeypatch, "_day_strip", card)
    assert grid.count("+0/−0") == grid.count("0/0") == 1  # Nov 11
    assert grid.count("—") == 26 - 4  # every day but the four recorded ones
    assert "5,400" in grid and "#600" in grid


def test_a_day_only_the_ranking_knows_has_its_trophies_right_under_the_dash(monkeypatch):
    """They stood where the other days have them: three empty lines lower, on top of the next week's dates."""
    summary, ends, ranks = known_from_the_ranking()
    now = datetime(2026, 11, 27, 18, tzinfo=UTC)
    card = card_for(summary, now=now, day_ranks=ranks, day_ends=ends)
    drawn = _drawn_in(monkeypatch, "_day_strip", card)
    chips = _boxes(monkeypatch, card, lambda kw: kw.get("fill") == DATE_CHIP)[-26:]

    def height(day: int, text: str) -> float:
        """How far under the top of its day ``text`` stands."""
        left, top, right, _ = chips[day - 2]
        here = [t for t in drawn if t.text == text and 0 < t.y - top < 120]
        [found] = [t for t in here if left - 25 < t.left and t.right < right + 25]
        return found.y - top

    assert height(6, "—") + 21 == height(6, "5,060") == height(9, "+272/−220")  # the line of the battles
    assert height(9, "8/8") + 21 == height(9, "5,004")  # a day with battles: under them, as before


@pytest.mark.parametrize("read_today", [True, False])
def test_todays_battles_are_only_known_of_a_player_read_today(monkeypatch, read_today):
    card = card_for(build(6 if read_today else 5)[0])
    tile = " ".join(_texts_in(monkeypatch, "_today_tile", card))
    assert ("8/8 attacks" in tile) == read_today and ("—" in tile) != read_today


@pytest.mark.parametrize(
    ("cap", "n", "said"),
    [
        (None, 0, ["0", "attacks", "0", "defenses"]),
        (None, 1, ["1", "attack", "1", "defense"]),
        (None, 2, ["2", "attacks", "2", "defenses"]),
        (8, 1, ["1/8", "attacks", "1/8", "defenses"]),
    ],
)
def test_one_attack_and_one_defense(monkeypatch, cap, n, said):
    """Below Legend League I, where a day has no limit, it said "1 defenses"."""
    today = cards.SeasonPoint(date(2026, 11, 2), 90, offense=30, attacks=n, defenses=n, weekly=cap is None)
    card = replace(card_for(build(1)[0]), days=[today], today=0, cap=cap)
    tile = _texts_in(monkeypatch, "_today_tile", card)
    assert [t for t in tile if t in {*said, "attack", "attacks", "defense", "defenses"}] == said


def test_a_day_of_a_thousand_trophies_has_a_comma(monkeypatch):
    """Below Legend League I there is no limit to a day's attacks. Its trophies had one already."""
    day = cards.SeasonPoint(date(2026, 11, 2), 1225, offense=1091, defense=1041, attacks=30, weekly=True)
    card = replace(card_for(build(1)[0]), days=[day], today=0, cap=None)
    grid = _texts_in(monkeypatch, "_day_strip", card)
    assert "+2,132" in grid and "+1,091/+1,041" in grid


def test_a_short_season_has_each_number_once(monkeypatch):
    """While the chart labels every day, the strip under it doesn't repeat them."""
    ranks = {i: 9000 - 37 * i for i in range(12)}
    texts, card = _season_texts(monkeypatch, 13, ranks)
    drawn = " ".join(texts)
    assert len(card.shown) == 13 and all(drawn.count(f"#{r:,}") == 1 for r in list(ranks.values())[:-1])


def with_pictures(card: cards.SeasonCard, data=None) -> cards.SeasonCard:
    """The card with a pink trophy, a cyan league's badge and lime stars."""
    colours = dict.fromkeys(card.icon_names(), CYAN) | {"res_trophy": PINK, "ui_cwl_star": LIME}
    colours |= {"ui_sword": PINK, "ui_shield": PINK}
    return replace(card, icons={name: data or picture(color) for name, color in colours.items()})


def test_the_card_has_the_games_trophy_and_the_leagues_badge(monkeypatch):
    """It drew a flat cup, and named the league without its badge."""
    card = with_pictures(card_for(build(3)[0], trophies_now=5100, league="Legend League I"))
    im = open_png(cards.render_legend_season(card))
    head = {t.text: t for t in _drawn_in(monkeypatch, "_season_header", card)}
    left, top, right, bottom = spot(im, PINK, (0, 0, 1000, cards.HEAD_RULE_Y))
    assert left > cards.SEASON_CENTER_X and bottom - top == pytest.approx(34, abs=1)
    left, top, right, bottom = spot(im, CYAN)
    assert head["|"].right < left and right < head["Legend League I"].left < right + 10
    assert bottom - top == pytest.approx(26, abs=1)
    x_at = cards._chart_x(len(card.shown))
    for i, _ in cards._chart_points(card):  # and in the label of each point
        x = round(x_at(i))
        left, top, right, bottom = spot(im, PINK, (x, cards.PLOT_TOP, x + 40, cards.PLOT_TOP + cards.PLOT_H))
        assert bottom - top == pytest.approx(12, abs=1)


def test_the_stars_on_the_season_card_are_the_games(monkeypatch):
    """Yellow for a star that was won, and drawn dark for one that wasn't."""
    card, drawn, star = card_for(build(3)[0]), [], cards._star
    monkeypatch.setattr(cards, "_star", lambda *a: drawn.append(a[-1]) or star(*a))
    plain = cards.render_legend_season(card)
    assert drawn.count(cards.GOLD_LIGHT) == drawn.count(cards.EMPTY_STAR) == 2 * (3 + 2 + 1)
    drawn.clear()
    im = open_png(cards.render_legend_season(with_pictures(card)))
    assert drawn == [cards.EMPTY_STAR] * 12
    middle, top = cards.WIDTH // 2, cards.stars_top(card)
    assert spot(im, LIME, (0, top, middle, im.height)) and spot(im, LIME, (middle, top, 1000, im.height))
    assert cards.render_legend_season(with_pictures(card, b"not a png")) == plain  # drawn, as without them


LEAGUES = ("Legend League III", "Electro League 33", "P.E.K.K.A League 24", "Barbarian League 6")


@pytest.mark.parametrize("league", LEAGUES)
def test_the_longest_tag_and_league_fit_with_the_badge(monkeypatch, league):
    card = with_pictures(replace(card_for(build(3)[0], league=league), player_tag="#QQQQQQQQQ"))
    head = {t.text: t for t in _drawn_in(monkeypatch, "_season_header", card)}
    assert "#QQQQQQQQQ" in head and head[league].right <= cards.SEASON_CENTER_X - 14


def test_the_line_on_the_card_has_no_steps(monkeypatch):
    """Between two days it went from one whole pixel to the next: a slow rise looked like stairs."""
    lines = []
    draw_line = cards._Pen.line

    def line(self, xy, *args, **kw):
        if kw.get("fill") == cards.GOLD:
            lines.append(xy)
        return draw_line(self, xy, *args, **kw)

    monkeypatch.setattr(cards._Pen, "line", line)
    points = [cards.SeasonPoint(date(2026, 11, 2) + timedelta(i), 5000 + 5 * i) for i in range(20)]
    cards.render_legend_season(replace(card_for(build(1)[0]), days=points, today=19))
    [xy] = lines
    slopes = [(y2 - y1) / (x2 - x1) for (x1, y1), (x2, y2) in itertools.pairwise(xy)]
    assert max(slopes) < 0 and max(slopes) - min(slopes) < 0.05


def test_the_line_is_smooth_but_never_overshoots():
    points = [(0.0, 10.0), (10.0, 0.0), (20.0, 0.0), (30.0, 5.0)]
    curve = cards._smooth(points, steps=10)
    assert curve[0] == points[0] and curve[-1] == points[-1] and len(curve) == 31
    assert all(pt in curve for pt in points)
    assert all(-1e-9 <= y <= 10 for _, y in curve)
    assert all(y == 0 for x, y in curve if 10 <= x <= 20)  # flat stays flat
    assert cards._smooth(points[:2]) == points[:2]


def test_nice_ticks():
    ticks = cards._nice_ticks(5012, 5421)
    assert ticks[0] <= 5012 and ticks[-1] >= 5421 and len(ticks) <= 6
    assert all(t % 100 == 0 for t in ticks)
    flat = cards._nice_ticks(5000, 5000)
    assert flat[0] < 5000 < flat[-1]


# ------------------------------------------------------------------ /legends logs


@pytest.fixture
async def season_db(db, monkeypatch):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES (?, 'Amy', 17, 5104, 'Legend I', '#C', '2026-11-03T17:55:00+00:00')",
        (TAG,),
    )
    summary_rows = [("2026-11-02", 5000, 5052), ("2026-11-03", 5052, 5104)]
    for day, start, end in summary_rows:
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, ?, ?, ?)",
            (TAG, day, SEASON, start, end),
        )
        for kind, t, stars in [("attack", 40, 3), ("attack", 32, 2), ("defense", -20, 2)]:
            await db.execute(
                "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, "
                "trophies_after, occurred_at, stars, destruction) VALUES (?, ?, ?, ?, ?, 0, ?, ?, 90)",
                (TAG, day, SEASON, kind, t, f"{day}T10:00:00+00:00", stars),
            )
    await db.execute(
        "INSERT INTO legend_day_full_ranks (player_tag, legend_day, rank, trophies) "
        "VALUES (?, '2026-11-02', 431, 5052)",
        (TAG,),
    )
    await db.execute(
        "INSERT INTO player_ranks (player_tag, rank, trophies, fetched_at) VALUES (?, 7, 5104, ?)",
        (TAG, datetime(2026, 11, 3, 17, tzinfo=UTC).isoformat()),
    )
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 3, 18, tzinfo=UTC))
    return db


class FakeResponse:
    def __init__(self):
        self.deferred = False

    async def defer(self, **kwargs):
        self.deferred = True


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


async def run_logs(db, season=None):
    """What /legends logs says while the API is down."""
    bot = NS(db=db, coc=Api(error=coc.Maintenance()))
    interaction = NS(
        client=bot, guild_id=None, user=NS(id=1), response=FakeResponse(), followup=FakeFollowup()
    )
    await cog.Legends.legends_logs.callback(cog.Legends(bot), interaction, TAG, None, season)
    assert interaction.response.deferred
    [msg] = interaction.followup.sent
    return msg


async def test_logs_attach_the_season_card(season_db, monkeypatch):
    seen = {}
    real = cards.render_legend_season

    def spy(card):
        seen["card"] = card
        return real(card)

    monkeypatch.setattr(cards, "render_legend_season", spy)
    msg = await run_logs(season_db)
    embed, file = msg["embed"], msg["file"]
    assert embed.image.url == "attachment://legend-season.png" and file.filename == "legend-season.png"
    card = seen["card"]
    assert open_png(file.fp.read()).size == (1000, cards.season_height(card))
    assert "Legend Season Logs" in embed.description  # the season's history, with the season card
    labels = [b.item.label for b in msg["view"].children]
    current = [b.item.label for b in msg["view"].children if b.item.style.name == "primary"]
    assert labels[0] == "Today" and current == ["Season history"]

    assert (card.player_name, card.today, card.trophies, card.league) == ("Amy", 1, 5104, "Legend I")
    assert [p.end for p in card.days[:3]] == [5052, 5104, None]
    assert [p.rank for p in card.days[:2]] == [431, None] and card.rank == 7  # live top-200 rank
    assert card.rank_day is None and card.cap == 8
    assert card.attack_stars.counts == (0, 0, 2, 2)


@pytest.mark.parametrize("season", ["last one", "2026-12-01", "2099-01-01"])
async def test_logs_of_a_season_that_cant_be_shown(season_db, season):
    """One that hasn't begun showed the running season, as if that were the one asked for."""
    with pytest.raises(ResolveError, match="Pick a season from the list, or type a date like 2026-11-02"):
        await run_logs(season_db, season)


async def suggested(db, **options):
    """The seasons Discord lists for user 1, who has filled in ``options`` of /legends logs."""
    interaction = NS(client=NS(db=db), guild_id=1, user=NS(id=1), namespace=NS(**options))
    season = cog.Legends.legends_logs._params["season"]
    return [c.value for c in await season.autocomplete(cog.Legends(interaction.client), interaction, "")]


@pytest.mark.parametrize(
    ("options", "seasons"),
    [
        ({}, [SEASON]),
        ({"user": discord.Object(2)}, [SEASON, "2026-09-07"]),  # while it asks, Discord gives the id alone
        ({"player": "<@2>"}, [SEASON, "2026-09-07"]),
        ({"player": "bo"}, [SEASON, "2026-09-07"]),
        ({"player": "#8PP"}, [SEASON, "2026-09-07"]),
    ],
)
async def test_the_seasons_suggested_are_those_of_the_player_meant(season_db, options, seasons):
    """As the command understands it: a user's default account, or a name typed out."""
    await season_db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Home', 'x')")
    await season_db.add_guild_clan(1, "#C")
    await season_db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#8PP', 'Bo', '#C', 'x')"
    )
    await season_db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies) "
        "VALUES ('#8PP', '2026-09-08', '2026-09-07', 5000)"
    )
    await season_db.link_player(TAG, 1)
    await season_db.link_player("#8PP", 2)
    assert await suggested(season_db, **options) == seasons


@pytest.mark.parametrize(
    "options",
    [
        {},  # with no account linked
        {"player": "Nobody"},
        {"player": "#!!"},
        {"player": "#8PP"},  # nothing is recorded for them
        {"player": TAG, "user": discord.Object(2)},  # not one of that user's accounts
    ],
)
async def test_the_season_before_is_suggested_when_it_isnt_clear_whose(season_db, options):
    """Not an empty list: right after a season ends, it's the one people look for."""
    assert await suggested(season_db, **options) == [SEASON, "2026-10-05"]


BADGES = {
    "Legend League I": "lt_legend_league_i",
    "Legend I": "lt_legend_league_i",  # stored before the game renamed it
    "Electro League 33": "lt_electro_league_33",
    None: None,
}


@pytest.mark.parametrize("league", BADGES)
async def test_the_season_card_gets_the_games_pictures(season_db, monkeypatch, league):
    async def icons(names):
        return {name: f"picture of {name}".encode() for name in names}

    seen = {}
    real = cards.render_legend_season
    monkeypatch.setattr(cards, "render_legend_season", lambda card: (seen.update(card=card), real(card))[1])
    monkeypatch.setattr(unit_icons, "fetch_icons", icons)
    await season_db.execute("UPDATE players SET league = ?", (league,))
    await run_logs(season_db)
    names = {"res_trophy", "ui_cwl_star", "ui_sword", "ui_shield", BADGES[league]} - {None}
    assert seen["card"].icons == {name: f"picture of {name}".encode() for name in names}


async def test_the_season_card_has_the_tag_of_a_clan_whose_name_shows_nothing(season_db):
    async def picture(clan):
        await season_db.execute(
            "INSERT OR REPLACE INTO clans (clan_tag, name, updated_at) VALUES ('#C', ?, 'x')", (clan,)
        )
        return (await run_logs(season_db))["file"].fp.read()

    assert await picture("\u3164") == await picture("#C")


async def test_logs_of_a_player_who_left_go_on_with_the_nightly_ranking(season_db, monkeypatch):
    """Nobody reads them any more, so the count stored with their profile is from the day they left. Trophies
    and rank come from the last ranking then, and the table has the days nobody followed too."""
    seen = {}
    real = cards.render_legend_season
    monkeypatch.setattr(cards, "render_legend_season", lambda card: (seen.update(card=card), real(card))[1])
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 6, 18, tzinfo=UTC))
    for day, rank, trophies in (("2026-11-04", 820, 5150), ("2026-11-05", 377, 5188)):
        await season_db.execute(
            "INSERT INTO legend_day_full_ranks (player_tag, legend_day, rank, trophies) VALUES (?, ?, ?, ?)",
            (TAG, day, rank, trophies),
        )
    msg = await run_logs(season_db)
    lines = msg["embed"].description.replace("\xa0", "").split("\n")
    assert "**5,188** trophies" in lines[0]
    assert lines[-3:] == [
        "`11/03` `+72²` `-20¹` `+52` `5104` `—`",
        "`11/04` `—` `—` `—` `5150` `#820`",
        "`11/05` `—` `—` `—` `5188` `#377`",
    ]
    card = seen["card"]
    assert (card.trophies, card.rank, card.rank_day) == (5188, 377, date(2026, 11, 5))
    assert [p.end for p in card.shown] == [5052, 5104, 5150, 5188]


@pytest.mark.parametrize(
    ("last_read", "trophies"), [("2026-11-03T14:00:00+00:00", 5030), ("2026-11-04T04:50:00+00:00", 5104)]
)
async def test_logs_have_the_newer_count_of_the_last_day(season_db, monkeypatch, last_read, trophies):
    """Read at 14:00 for the last time, then they left: they fought on, and the ranking read 5,030 before the
    reset. A player still read has the newer count."""
    seen = {}
    real = cards.render_legend_season
    monkeypatch.setattr(cards, "render_legend_season", lambda card: (seen.update(card=card), real(card))[1])
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 4, 5, 1, tzinfo=UTC))
    await season_db.execute("UPDATE players SET updated_at = ? WHERE player_tag = ?", (last_read, TAG))
    await season_db.execute("UPDATE legend_days SET end_trophies = 5030 WHERE legend_day = '2026-11-03'")
    await season_db.execute(
        "INSERT INTO legend_day_full_ranks (player_tag, legend_day, rank, trophies) "
        "VALUES (?, '2026-11-03', 700, 5030)",
        (TAG,),
    )
    msg = await run_logs(season_db)
    assert f"**{trophies:,}** trophies on Nov 3" in msg["embed"].description.replace("\xa0", "")
    assert seen["card"].trophies == trophies
    assert [p.end for p in seen["card"].shown] == [5052, trophies]


async def test_logs_fall_back_to_the_text_embed(season_db, monkeypatch, caplog):
    def broken(card):
        raise RuntimeError("no fonts")

    monkeypatch.setattr(cards, "render_legend_season", broken)
    with caplog.at_level(logging.ERROR):
        msg = await run_logs(season_db)
    assert "file" not in msg
    assert msg["embed"].image.url is None and "Legend Season Logs" in msg["embed"].description  # text alone
    assert any("legend season card" in r.getMessage() for r in caplog.records)


async def test_logs_for_a_past_season_by_date(season_db):
    msg = await run_logs(season_db, season="2026-10-20")
    e = msg["embed"]  # the history view
    assert e.description.endswith("No legend days recorded for this season.")
    assert "Legend Season Logs (5\xa0Oct – 2\xa0Nov\xa02026)" in e.description and e.footer.text is None
    assert msg["file"].filename == "legend-season.png"  # an empty season still gets its card
    current = [b.item for b in msg["view"].children if b.item.style.name == "primary"]
    assert [b.label for b in current] == ["Season history"]
    assert current[0].custom_id == f"lg:v:season:{TAG[1:]}:2026-11-01"  # the season's last day


async def to_other_seasons(db, season=None):
    """The buttons under a season's history that open another one: label and day."""
    buttons = [b.item for b in (await run_logs(db, season))["view"].children]
    seasons = [b for b in buttons if b.custom_id.startswith("lg:v:season:") and b.label != "Season history"]
    return [(b.label, b.custom_id.rpartition(":")[2]) for b in seasons]


@pytest.mark.parametrize(
    ("table", "columns", "row"),
    [
        ("legend_days", "legend_day, season_id, start_trophies", ("2026-10-20", "2026-10-05", 5200)),
        ("legend_day_full_ranks", "legend_day, rank, trophies", ("2026-10-30", 900, 5300)),
        ("season_finishes", "season_id, rank, trophies", ("v2-2026-10-26T05:00:00Z", 900, 5300)),
    ],
)
async def test_the_season_before_is_a_click_away(season_db, table, columns, row):
    """On a season's first Monday its history is one empty row, and no button led back."""
    assert await to_other_seasons(season_db) == []  # it would have nothing to show
    marks = ", ".join("?" * len(row))
    await season_db.execute(f"INSERT INTO {table} (player_tag, {columns}) VALUES (?, {marks})", (TAG, *row))
    assert await to_other_seasons(season_db) == [("Last season", "2026-11-01")]


async def test_a_past_season_leads_back_to_this_one(season_db):
    assert await to_other_seasons(season_db, "2026-10-20") == [("This season", "2026-11-03")]
    assert await to_other_seasons(season_db, "2026-05-20") == [("This season", "2026-11-03")]


async def test_logs_for_the_current_season_open_on_its_history_with_today_a_click_away(season_db):
    msg = await run_logs(season_db, season="2026-11-05")
    assert "Legend Season Logs" in msg["embed"].description
    today = msg["view"].children[0].item
    assert today.label == "Today" and today.custom_id.startswith("lg:v:day:")
