"""A day or battle with no trophy change, in every legends table and line: attacks read +0, a
defense -0 (a defense never gains trophies) and a net change 0."""

from datetime import UTC, datetime

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos.legends import BoardEntry, DayStats, Hit, SeasonDay, SeasonSummary, WeekDay
from clashhero.utils.fmt import defense_change, net_change


def code_rows(text: str) -> list[str]:
    inside = text.split("```")[1]
    return [line for line in inside.split("\n") if line]


def won_defense() -> Hit:
    return Hit("defense", 0, "2026-11-30T10:00:00+00:00", None, "#O", "Opp", 17, 0, 45)


def test_the_helpers():
    assert [net_change(n) for n in (70, -15, 0)] == ["+70", "-15", "0"]
    assert [defense_change(n) for n in (-175, 0)] == ["-175", "-0"]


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
    assert code_rows(cog.top_today_table(rows))[2].split()[:4] == ["1", "5000", "0", "0"]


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
