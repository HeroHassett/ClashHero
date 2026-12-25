"""Legend tables with the names players really use: the name is always the last column (a name
drawn wider than its width can't push other columns out of line), cleaned for the code block,
and nothing shows "None", "?" or a raw date."""

import dataclasses
from types import SimpleNamespace as NS

import pytest
from test_legend_phone_tables import week_rows

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH
from clashhero.repos.legends import BoardEntry, DayStats, Hit, SeasonDay, SeasonSummary, WeekDay
from clashhero.utils.fmt import display_width

SPARKLE = "Bo✨Butter"
FULLWIDTH = "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ"
POINTING = "☝POINTER☝"
BACKTICKS = "evil```name"
RTL = "‮evil"  # a right-to-left override: would reverse the rest of the line
NAMES = [SPARKLE, FULLWIDTH, POINTING, BACKTICKS, RTL, "Bob"]


def code_rows(text: str) -> list[str]:
    """The rows of the first code block in ``text`` (header included)."""
    inside = text.split("```")[1]
    return [line for line in inside.split("\n") if line]


def hit(kind, trophies, name="Opp", stars=3, pct=100):
    return Hit(kind, trophies, "2026-11-30T10:00:00+00:00", None, "#O", name, 17, stars, pct)


def entry(i: int, name: str, *, town_hall: int | None = 17) -> BoardEntry:
    stats = DayStats(
        f"#P{i}",
        [40] * 8,
        [-16] * 8,
        attack_hits=[hit("attack", 40) for _ in range(8)],
        defense_hits=[hit("defense", -16, stars=1, pct=55) for _ in range(8)],
    )
    return BoardEntry(f"#P{i}", name, town_hall, 5500 - i, stats)


def assert_name_last(rows: list[str], names: list[str]) -> None:
    """Each row ends with its player's name, cleaned for the code block (plain letters for
    fullwidth ones, no backticks or direction controls)."""
    for row, name in zip(rows[1:], names, strict=True):
        cleaned = name.replace("```", "'''").replace("\u202e", "")
        cleaned = cleaned.translate({cp: cp - 0xFEE0 for cp in range(0xFF01, 0xFF5F)})
        assert row.endswith(cleaned), row
    assert "\u202e" not in "".join(rows) and "```" not in "".join(rows)
    assert rows[0].endswith("NAME")


def test_board_puts_the_name_last():
    entries = [entry(i, n) for i, n in enumerate(NAMES)]
    e = E.board_embed(title="Legend leaderboard", entries=entries)
    rows = code_rows(e.description)
    assert rows[0].split() == ["#", "CUPS", "TODAY", "A/D", "NAME"]
    assert_name_last(rows, NAMES)
    # the columns before the name line up whatever the name: the battles end at the same place on every row
    assert len({display_width(r[: r.index("8/8")]) for r in rows[1:]}) == 1
    assert rows[2].endswith("H I M A W A R I")  # fullwidth letters as plain ones
    assert rows[4].endswith("evil'''name") and rows[5].endswith(" evil")


def test_board_of_fifty_fits_and_closes_its_code_block():
    entries = [entry(i, NAMES[i % len(NAMES)] * 3) for i in range(50)]
    e = E.board_embed(title="t", entries=entries, latest=8)
    assert e.description.count("```") == 2 and len(e.description) <= 4096 and len(e) <= 6000
    head, *rows = code_rows(e.description)
    assert len(rows) == 50 and all(display_width(r) <= SMALL_PHONE_WIDTH for r in rows)


def test_unknown_trophies_show_a_dash():
    [row] = E.board_lines([dataclasses.replace(entry(1, "Amy"), trophies=None)])
    assert row[1] == "—" and row[-1] == "Amy"


def test_clan_day_summary_names_last_and_no_none():
    rows = [
        dict(player_tag="#A", name=FULLWIDTH, start=5400, end=None, offense=120, defense=-40, net=80),
        dict(player_tag="#B", name=POINTING, start=None, end=None, offense=0, defense=0, net=0),
        dict(player_tag="#C", name=BACKTICKS, start=5300, end=5340, offense=80, defense=-40, net=40),
    ]
    e = E.clan_day_embed(clan_name="Clan", clan_tag="#C", day="2026-11-29", rows=rows)
    table = code_rows(e.description)
    assert table[0].split() == ["END", "OFF", "DEF", "NET", "NAME"]
    assert "None" not in e.description and "?" not in e.description
    assert [row.split()[0] for row in table[1:]] == ["—", "—", "5340"]  # an unknown end
    assert_name_last(table, [r["name"] for r in rows])


def test_top_players_and_clans_put_names_last():
    players = [
        NS(tag="#A", rank=1, name=SPARKLE, trophies=6000, clan=NS(name="Õʟɪᴠᴇ - x 厶")),
        NS(tag="#B", rank=2, name=FULLWIDTH, trophies=5990, clan=None),
        NS(tag="#C", rank=3, name=BACKTICKS, trophies=5980, clan=NS(name="a```b")),
    ]
    e = E.top_players_embed(title="t", players=players, page=0, pages=1, highlight={"#B"})
    rows = code_rows(e.description)
    assert rows[0].split() == ["#", "CUPS", "NAME"]
    assert_name_last(rows, [p.name for p in players])
    assert rows[2].startswith("★2") and rows[2].endswith("H I M A W A R I")
    e = E.top_players_embed(title="t", players=players, page=0, pages=1, highlight={"#B"}, show_clans=True)
    rows = code_rows(e.description)
    assert rows[1].endswith(f"{SPARKLE} · Õʟɪᴠᴇ - x 厶") and rows[3].endswith("evil'''name · a'''b")
    clans = [NS(tag="#A", rank=1, name=FULLWIDTH, points=50000, member_count=50)]
    c = E.top_clans_embed(title="t", clans=clans, page=0, pages=1, highlight={"#A"})
    assert code_rows(c.description)[1] == "★1   50000   50  H I M A W A R I"


@pytest.mark.parametrize("show_clans", [False, True])
def test_the_star_of_the_top_players_is_explained_where_there_is_one(show_clans):
    """Who is on the live leaderboard has one too, in whatever clan. There's none in a private chat."""
    players = [NS(tag="#A", rank=26, name="Alice", trophies=6000, clan=None)]
    pages = [
        E.top_players_embed(
            title="t", players=players, page=1, pages=8, highlight=stars, show_clans=show_clans
        ).footer.text
        for stars in ({"#A"}, {"#B"}, set())
    ]
    assert pages == ["Page 2/8 · ★ = in this server's clans or on its leaderboard", "Page 2/8", "Page 2/8"]


def test_the_star_of_the_top_clans_is_explained_where_there_is_one():
    clans = [NS(tag="#A", rank=1, name="Home", points=50000, member_count=50)]
    pages = [
        E.top_clans_embed(title="t", clans=clans, page=0, pages=8, highlight=stars).footer.text
        for stars in ({"#A"}, {"#B"}, set())
    ]
    assert pages == ["Page 1/8 · ★ = linked to this server", "Page 1/8", "Page 1/8"]


def test_a_location_without_a_ranking_says_so():
    text = "The game has no ranking for this location."
    assert E.top_players_embed(title="t", players=[], page=0, pages=1, highlight=set()).description == text
    assert E.top_clans_embed(title="t", clans=[], page=0, pages=1, highlight=set()).description == text


def test_top_today_table_and_title():
    rows = [
        {"player_tag": "#A", "name": RTL, "trophies": None, "total": 120, "battles": 3},
        {"player_tag": "#B", "name": None, "trophies": 5600, "total": 80, "battles": 2},
    ]
    table = code_rows(cog.top_today_table(rows, "offense"))
    assert table[0].split() == ["#", "CUPS", "TOTAL", "ATK", "NAME"]
    assert table[1].split()[:4] == ["1", "—", "+120", "3"] and table[1].endswith(" evil")
    assert table[2].endswith("#B")  # no stored name: the tag


def test_battle_lines_clean_names():
    lines = E.battle_lines(
        [hit("attack", 40, BACKTICKS), hit("attack", 32, RTL), hit("defense", -16, FULLWIDTH)]
    )
    assert lines[0].endswith("evil'''name") and lines[1].endswith("evil") and "‮" not in lines[1]
    assert lines[2].endswith("H I M A W A R I")


def test_markdown_lines_clip_by_width_and_escape():
    value = E.latest_battles_value(
        [(FULLWIDTH, hit("attack", 40, "x```y")), ("*_King_*", hit("defense", -8))]
    )
    assert "**Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ**" in value  # a 15-letter name in wide letters isn't cut
    assert "\\*\\_King\\_\\*" in value and "x\\`\\`\\`y" in value


def test_no_none_question_marks_or_iso_dates():
    days = [SeasonDay("2026-11-03", None, None, DayStats("#A", [40], [-20]))]
    rows = E.season_rows(SeasonSummary(days))
    assert rows[0][:3] == ["Nov 3", "—", "—"]
    week = E.week_embed(
        name="A",
        tag="#A",
        league=None,
        week_id="2026-11-23",
        days=[WeekDay("2026-11-23", None, None, DayStats("#A"))],
        weekly_cap=None,
    )
    assert "Nov 23" in week.description and "11-23" not in week.description and "-  " not in week.description
    seasons = [
        dict(
            season_id="2026-11-02", final_trophies=None, official=False, peak_trophies=None, days=3, attacks=0
        )
    ]
    hist = E.history_embed(name="A", tag="#A", seasons=seasons, best_trophies=None, names=["a", "b"])
    assert "\n2026\nNov 2–Nov 30 " in hist.description and "?" not in hist.description
    battle = dict(
        player_tag="#A",
        player_name=None,
        opponent_tag=None,
        opponent_name=None,
        kind="defense",
        trophies=-40,
        stars=3,
        destruction=100,
        opponent_th=None,
        occurred_at=None,
    )
    army = E.army_embed(battle=battle, fields=[])
    assert "?" not in army.title and "?" not in army.description


def _log_hits(n):
    return [
        Hit("defense", -28, f"2026-11-23T{6 + i:02d}:00:00+00:00", stars=2, destruction=86) for i in range(n)
    ]


def test_an_auto_defense_is_not_a_guess():
    """7 defenses from the battle log and the one the game filled in: nothing was inferred."""
    auto = Hit("defense", -28, "2026-11-24T04:59:59+00:00", autofill=True)
    assert E.source_note([*_log_hits(7), auto]) == "from the battle log"
    assert E.source_note([*_log_hits(6), Hit("defense", -30), auto]) == (
        "some battles inferred from trophy changes"
    )


def test_nothing_is_a_guess_in_a_week_without_battles():
    week = [WeekDay("2026-11-23", 0, 0, DayStats("#A"))]
    e = E.week_embed(
        name="A", tag="#A", league="Legend League II", week_id="2026-11-23", days=week, weekly_cap=30
    )
    assert e.footer.text == "from the battle log · days reset 05:00 UTC"


def test_days_to_come_are_dashes():
    """/legends week said "0 (+0)  0 (-0)  0" for days that haven't been played yet."""
    e = E.week_embed(
        name="A",
        tag="#A",
        league="Legend League II",
        week_id="2026-11-23",
        days=[
            WeekDay("2026-11-23", 0, 0, DayStats("#A")),
            WeekDay("2026-11-24", None, None, DayStats("#A", tracked=False)),
        ],
        weekly_cap=30,
    )
    assert week_rows(e) == {
        "Nov 23": ["0", "0", "+0⁰", "-0⁰", "0"],  # a day off that was recorded: nothing fought
        "Nov 24": ["—"] * 5,
    }


def test_a_day_with_battles_is_shown_without_its_trophies():
    day = WeekDay("2026-11-23", None, None, DayStats("#A", [40], [-20]))
    e = E.week_embed(name="A", tag="#A", league=None, week_id="2026-11-23", days=[day], weekly_cap=None)
    assert week_rows(e) == {"Nov 23": ["—", "—", "+40¹", "-20¹", "+20"]}


def test_name_history_keeps_the_newest():
    names = [f"Name number {i:03d}" for i in range(200)]
    e = E.history_embed(name="A", tag="#A", seasons=[], best_trophies=None, names=names)
    value = e.fields[0].value
    assert len(value) <= 1024 and value.startswith("… → ") and value.endswith("Name number 199")
