"""A day or battle with no trophy change, in every legends table, line and card: attacks read +0 and
a net change 0. A defense reads -0 in Legend League I, where it costs trophies, and +0 in every league
below it, where it earns them."""

from datetime import UTC, date, datetime

import pytest
from PIL import ImageDraw

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos.legends import BoardEntry, DayStats, Hit, SeasonDay, SeasonSummary, WeekDay
from clashhero.services import cards
from clashhero.utils.fmt import defense_change, net_change


def code_rows(text: str) -> list[str]:
    inside = text.split("```")[1]
    return [line for line in inside.split("\n") if line]


def won_defense() -> Hit:
    return Hit("defense", 0, "2026-11-30T10:00:00+00:00", None, "#O", "Opp", 17, 0, 45)


def test_the_helpers():
    assert [net_change(n) for n in (70, -15, 0)] == ["+70", "-15", "0"]
    assert [defense_change(n) for n in (-175, 0)] == ["-175", "-0"]
    assert [defense_change(n, gains=True) for n in (175, 0)] == ["+175", "+0"]


def test_season_rows():
    days = [SeasonDay("2026-11-03", 4971, 4971, DayStats("#A"))]
    assert E.season_rows(SeasonSummary(days))[0][3:5] == ["+0", "-0"]


def test_week_table():
    week = E.week_embed(
        name="A",
        tag="#A",
        league=None,
        week_id="2026-11-23",
        days=[WeekDay("2026-11-23", 5000, 5000, DayStats("#A"))],
        weekly_cap=None,
    )
    row = next(r for r in code_rows(week.description) if r.startswith("Nov 23"))
    assert row.split()[4:] == ["0", "(+0)", "0", "(-0)", "0"]


def test_board_and_its_menu():
    entry = BoardEntry("#A", "Amy", 17, 5000, DayStats("#A"))
    assert E.board_lines([entry])[0][3] == "0"
    assert "today 0" in cog.board_option(1, entry).description


def test_clan_day_summary():
    row = dict(player_tag="#A", name="Amy", start=5000, end=5000, offense=0, defense=0, net=0, triples=None)
    e = E.clan_day_embed(clan_name="Clan", clan_tag="#C", day="2026-11-29", rows=[row])
    assert code_rows(e.description)[2].split()[3:6] == ["+0", "-0", "0"]


def test_top_today():
    rows = [{"player_tag": "#A", "name": "Amy", "trophies": 5000, "total": 0, "battles": 0}]
    assert code_rows(cog.top_today_table(rows, "offense"))[1].split() == ["1", "5000", "0", "0", "Amy"]


def test_day_view_summary_battles_and_footer():
    e = E.legends_today_embed(
        author="Legend I · Today",
        name="Amy",
        tag="#A",
        town_hall=18,
        trophies=5000,
        attacks=[],
        defenses=[won_defense()],
        cap=8,
        start=5000,
        end=5000,
        footer="Nov 07",
        now=datetime(2026, 11, 7, 18, tzinfo=UTC),
    )
    blocks = [b.strip("\n").split("\n") for b in e.description.split("```")[1::2]]
    summary, _attacks, defenses = blocks
    assert [line.split()[:2] for line in summary[:3]] == [["ATTACK", "+0"], ["DEFENSE", "-0"], ["NET", "0"]]
    assert defenses[0].split()[0] == "-0"
    assert e.footer.text.startswith("Nov 07 · Net 0")
    assert E.hit_line(won_defense()).startswith("`  -0`")


# ------------------------------------------------------------------ below Legend League I


def weekly_day() -> DayStats:
    return DayStats("#A", cap=None, weekly=True)


def lost_defense() -> Hit:
    """A triple against you: 0 of 40 trophies earned."""
    return Hit("defense", 0, "2026-11-30T10:00:00+00:00", None, "#O", "Opp", 17, 3, 100, battle_type="ranked")


def test_season_table_below_legend_one():
    """It read -0¹ between +47³ and +116⁷."""
    lost = DayStats("#A", defenses=[0], defense_hits=[lost_defense()], weekly=True)
    summary = SeasonSummary(
        [SeasonDay("2026-11-03", 0, 0, lost), SeasonDay("2026-11-04", 0, 0, weekly_day())]
    )
    _head, first, second = E.season_table(summary, cog.season_by_id("2026-11-02"))
    assert "+0¹" in first and "+0⁰" in second and "-0" not in first + second
    assert E.season_rows(summary)[0][3:5] == ["+0", "+0"]


def test_week_table_below_legend_one():
    week = E.week_embed(
        name="A",
        tag="#A",
        league="Legend League II",
        week_id="2026-11-23",
        days=[WeekDay("2026-11-23", 0, 0, weekly_day())],
        weekly_cap=30,
    )
    row = next(r for r in code_rows(week.description) if r.startswith("Nov 23"))
    assert row.split()[4:] == ["0", "(+0)", "0", "(+0)", "0"]


def test_clan_day_summary_below_legend_one():
    row = dict(player_tag="#A", name="Amy", start=0, end=0, offense=0, defense=0, net=0, weekly=True)
    e = E.clan_day_embed(clan_name="Clan", clan_tag="#C", day="2026-11-29", rows=[row])
    assert code_rows(e.description)[2].split()[3:6] == ["+0", "+0", "0"]


@pytest.mark.parametrize("defenses", [[], [lost_defense()]])
def test_day_view_below_legend_one(defenses):
    e = E.legends_today_embed(
        author="Legend League II · Week Nov 30 – Dec 7",
        name="Amy",
        tag="#A",
        town_hall=18,
        trophies=0,
        attacks=[],
        defenses=defenses,
        cap=30,
        start=None,
        end=None,
        footer="Nov 30 – Dec 7",
        weekly=True,
    )
    blocks = [b.strip("\n").split("\n") for b in e.description.split("```")[1::2]]
    assert blocks[0][1].split()[:2] == ["DEFENSE", "+0"]
    assert not defenses or blocks[2][0].split()[0] == "+0"


def test_battle_lines_below_legend_one():
    assert E.hit_line(lost_defense()).startswith("`  +0`")


@pytest.mark.parametrize(("battle_type", "sign"), [("legend", "-0"), ("ranked", "+0")])
def test_alert_of_a_defense_worth_nothing(battle_type, sign):
    e = E.alert_embed(
        name="Amy",
        tag="#A",
        kind="defense",
        trophies=0,
        trophies_after=5000,
        stats=DayStats("#A", defenses=[0]),
        battle_type=battle_type,
    )
    assert f"· **{sign}** →" in e.description


async def test_each_day_has_the_sign_of_its_own_league(db):
    """A player who dropped out of Legend League I on Monday: a day off last week still reads -0."""
    await db.execute(
        "INSERT INTO players (player_tag, name, league, clan_tag, updated_at) "
        "VALUES ('#A', 'Amy', 'Legend League II', '#C', 'x')"
    )
    for day in ("2026-12-19", "2026-12-20", "2026-12-21", "2026-12-22"):
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies) "
            "VALUES ('#A', ?, '2026-11-30', 5000)",
            (day,),
        )
    for day, battle_type in (("2026-12-19", "legend"), ("2026-12-22", "ranked")):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type) VALUES ('#A', ?, '2026-11-30', 'defense', 0, 0, ?, ?)",
            (day, f"{day}T10:00:00+00:00", battle_type),
        )
    summary = await repo.season_summary(db, "#A", "2026-11-30")
    assert [d.stats.weekly for d in summary.days] == [False, False, True, True]
    [row] = await repo.clan_day_rows(db, "#C", "2026-12-19")
    assert row["weekly"] is False
    [row] = await repo.clan_day_rows(db, "#C", "2026-12-22")
    assert row["weekly"] is True


# ------------------------------------------------------------------ on the cards


def test_day_card_of_a_day_without_battles(monkeypatch):
    """The picture said "Defenses +0" beside the text's "DEFENSE -0"."""
    texts = []
    real = cards._game_text
    monkeypatch.setattr(
        cards,
        "_game_text",
        lambda c, x, y, text, *a, **kw: texts.append(text) or real(c, x, y, text, *a, **kw),
    )
    common = dict(player_name="Amy", trophies=5000, attacks=[], defenses=[])
    cards.render_legend_day(day="2026-11-07", today=True, cap=8, **common)
    assert "+0" in texts and "-0" in texts
    texts.clear()
    held = cards.ArmyBattle(trophies=0, opponent="Opp", opponent_th=17, stars=0, destruction=40)
    lost = cards.ArmyBattle(trophies=0, opponent="Opp", opponent_th=17, stars=0, destruction=0)
    cards.render_legend_day(
        day="2026-11-07", today=True, cap=8, **{**common, "attacks": [lost], "defenses": [held]}
    )
    assert texts.count("+0") == 2 and texts.count("-0") == 2  # each total, and each battle's row
    texts.clear()
    cards.render_ranked_week(cap=30, **common)
    assert texts.count("+0") == 2 and "-0" not in texts  # below Legend League I both only gain


@pytest.mark.parametrize(("weekly", "sign"), [(False, "−0"), (True, "+0")])
def test_season_card_of_a_day_without_battles(monkeypatch, weekly, sign):
    texts = []
    real = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *args, **kw):
        texts.append(text)
        return real(self, xy, text, *args, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    day = cards.SeasonPoint(date(2026, 11, 2), 0, weekly=weekly)
    cards.render_legend_season(cards.SeasonCard("Amy", "#A", "Nov 2 – Nov 30, 2026", (day,), today=0))
    assert f"+0/{sign}" in texts and sign in texts  # the day's cell, and "Today so far"


def test_season_card_points_know_their_league():
    days = [SeasonDay("2026-11-02", 0, 0, weekly_day()), SeasonDay("2026-11-03", 5000, 5000, DayStats("#A"))]
    card = cog.season_card(
        name="Amy",
        tag="#A",
        window=cog.season_by_id("2026-11-02"),
        summary=SeasonSummary(days),
        now=datetime(2026, 11, 3, 18, tzinfo=UTC),
    )
    assert [p.weekly for p in card.shown] == [True, False]


async def test_season_card_of_a_new_day_is_in_the_league_now():
    """Nothing is recorded for today yet: the sign comes from the league, not from yesterday."""
    card = cog.season_card(
        name="Amy",
        tag="#A",
        window=cog.season_by_id("2026-11-02"),
        summary=SeasonSummary([]),
        now=datetime(2026, 11, 3, 18, tzinfo=UTC),
        trophies_now=0,
        league="Legend League II",
    )
    assert card.shown[-1].weekly
