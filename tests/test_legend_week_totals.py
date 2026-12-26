"""A weekly tournament's trophies, below Legend League I: the total is the player's own count, and the
days of /legends week lead from 0 on Monday to it."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_event_to_post import Channel, bot
from test_legend_phone_tables import week_rows, week_totals

from clashhero.cogs import legends as cog
from clashhero.events import LegendBattle
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.utils import seasons
from clashhero.utils.seasons import legend_day_bounds

TAG, OTHER = "#2PQ8VLYC0", "#8LQ2PYVGJ"
MON, TUE, WED, THU = (f"2026-12-{d}" for d in (21, 22, 23, 24))
NOW = datetime(2026, 12, 24, 10, tzinfo=UTC)  # that Thursday
BATTLES_MISSING = "ℹ️ Some battles of this week are missing here."
MAY_BE_MISSING = "ℹ️ Some battles of this week may be missing here."
PART_KEY = "* only part of this day was recorded"


async def add_player(
    db, trophies, league="Legend League II", first_read="2026-12-01T12:00:00+00:00", tag=TAG, name="Alice"
):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
        "VALUES (?, ?, 18, ?, ?, ?)",
        (tag, name, trophies, league, NOW.isoformat()),
    )
    await db.execute("INSERT INTO player_names VALUES (?, ?, ?)", (tag, name, first_read))


async def add_day(db, day, start, end, attacks=(), defenses=(), battle_type="ranked", tag=TAG):
    """A stored day: the count at its first and last read, and its battles."""
    if start is not None:
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES (?, ?, '2026-11-30', ?, ?)",
            (tag, day, start, end),
        )
    battles = [("attack", t) for t in attacks] + [("defense", t) for t in defenses]
    for i, (kind, trophies) in enumerate(battles):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at, battle_type, stars, destruction) VALUES (?, ?, '2026-11-30', ?, ?, ?, ?, ?, 2, 80)",
            (tag, day, kind, trophies, end or 0, f"{day}T{6 + i // 6:02d}:{i % 6}0:00+00:00", battle_type),
        )


async def quiet(db, first, last, trophies=0):
    """December days without a battle. Whoever ClashHero follows has them on record too."""
    for day in range(first, last + 1):
        await add_day(db, f"2026-12-{day}", trophies, trophies)


@pytest.fixture
def show(db, monkeypatch):
    """Runs a /legends command: the reply, with the ``total`` on the week's picture."""
    totals = []

    async def no_icon():
        return None

    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    monkeypatch.setattr(cards, "render_ranked_week", lambda **kw: totals.append(kw["trophies"]) or b"png")

    async def nothing(**kwargs):
        pass

    async def run(command, *args):
        sent = []

        async def send(**kwargs):
            sent.append(kwargs)

        inter = NS(client=NS(db=db), guild_id=None, user=NS(id=1))
        inter.response, inter.followup = NS(defer=nothing), NS(send=send)
        await command.callback(cog.Legends(NS(db=db)), inter, TAG, None, *args)
        [msg] = sent
        return NS(embed=msg.get("embed"), content=msg.get("content"), total=totals[-1] if totals else None)

    return run


def rows(embed) -> dict[str, list[str]]:
    """The table of /legends week: start, end and net by day."""
    return {day: [start, end, net] for day, (start, end, *_, net) in week_rows(embed).items()}


def finals(embed) -> dict[str, str]:
    """The FINAL column of /legends logs, by day."""
    table = [line.replace("`", "").split() for line in embed.description.split("\n")]
    return {row[0]: row[4] for row in table if row[0][:3] == "12/"}


# ------------------------------------------------------------------ the total


async def joined_midweek(db):
    """Joined a linked clan on Tuesday evening: the battle log still had 16 of 24 attacks."""
    await add_day(db, MON, 938, 938, defenses=[12, 12, 12, 12, 9])
    await add_day(db, TUE, 938, 938, attacks=[36] * 16, defenses=[7])
    await add_day(db, WED, 938, 995, defenses=[20, 20, 17])
    await add_day(db, THU, 995, 995)
    await add_player(db, 995)


async def test_the_total_has_the_battles_that_were_missed(db, show):
    """It said 697, the sum of the battles the bot knows."""
    await joined_midweek(db)
    assert (await show(cog.Legends.legends_week, 0)).total == 995
    assert (await show(cog.Legends.legends_day, 0)).total == 995


async def test_the_table_and_the_picture_have_the_same_total(db, show):
    await joined_midweek(db)
    week = await show(cog.Legends.legends_week, 0)
    assert rows(week.embed)["Dec 23"][1] == str(week.total)
    assert week_totals(week.embed)[-1] == f"🏆 ▲ **+{week.total}** net"
    today = await cog._logs_day_view(NS(db=db), TAG, THU, None)
    assert "Net +995" in today.footer.text
    assert re.search(r"^NET +\+995$", today.description, re.M)


async def test_the_day_card_works_the_week_out_once(db, show, monkeypatch):
    """It was done three times for one card, with 149 reads of the database."""
    weeks = []
    week_days = repo.week_days
    monkeypatch.setattr(repo, "week_days", lambda *a: weeks.append(a) or week_days(*a))
    await joined_midweek(db)
    await cog.stored_day_card(NS(db=db), TAG, THU, None)
    assert len(weeks) == 1


async def test_missed_battles_are_mentioned(db, show):
    await joined_midweek(db)
    week, day = await show(cog.Legends.legends_week, 0), await show(cog.Legends.legends_day, 0)
    assert week_totals(week.embed)[0] == day.content == BATTLES_MISSING
    today = await cog._logs_day_view(NS(db=db), TAG, THU, None)
    assert today.description.startswith(f"{BATTLES_MISSING}\n")
    assert "**995** trophies" in today.description


async def test_nothing_is_mentioned_when_the_battles_make_the_total(db, show):
    await add_day(db, MON, 0, 40, attacks=[40])
    await add_player(db, 40)
    week, day = await show(cog.Legends.legends_week, 0), await show(cog.Legends.legends_day, 0)
    assert (week.total, day.total, day.content) == (40, 40, None)
    assert week_totals(week.embed)[0].startswith("⚔️")


async def test_a_count_behind_the_battles_is_not_the_total(db, show):
    """The API lists a battle before it counts it."""
    await add_day(db, MON, 0, 40, attacks=[40, 40])
    await add_player(db, 40)
    shown = await show(cog.Legends.legends_week, 0)
    assert shown.total == 80 and BATTLES_MISSING not in shown.embed.description


async def test_last_weeks_count_after_the_reset(db, show, monkeypatch):
    """On Monday the API still shows last week's count until the first battle, or for some minutes."""
    reset = datetime(2026, 12, 21, 5, 20, tzinfo=UTC)
    monkeypatch.setattr(cog, "_now", lambda: reset)
    await add_day(db, "2026-12-20", 955, 995, attacks=[40])
    await add_day(db, MON, 995, 995)
    await add_player(db, 995)
    shown = await show(cog.Legends.legends_week, 0)
    assert shown.total == 0 and BATTLES_MISSING not in shown.embed.description
    assert rows(shown.embed)["Dec 21"] == ["0", "0", "0"]


async def test_last_weeks_count_of_somebody_new_on_a_monday(db, show, monkeypatch):
    """ClashHero has no Sunday of theirs to compare it with."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 9, tzinfo=UTC))
    await add_day(db, MON, 995, 995)
    await add_player(db, 995, first_read="2026-12-21T08:00:00+00:00")
    shown = await show(cog.Legends.legends_week, 0)
    assert shown.total == 0 and rows(shown.embed)["Dec 21"] == ["0", "0", "0"]


async def test_last_weeks_count_after_mondays_first_battle(db, show, monkeypatch):
    """The battle log can have that battle some minutes before the count starts again."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 17, 10, tzinfo=UTC))
    await add_day(db, "2026-12-20", 955, 995, attacks=[40])
    await add_day(db, MON, 0, 40, attacks=[40])
    await add_player(db, 995)
    shown = await show(cog.Legends.legends_week, 0)
    assert shown.total == 40 and BATTLES_MISSING not in shown.embed.description


async def test_the_count_in_legend_league_one_after_a_demotion(db, show, monkeypatch):
    reset = datetime(2026, 12, 21, 5, 40, tzinfo=UTC)
    monkeypatch.setattr(cog, "_now", lambda: reset)
    await add_day(db, MON, 4912, 4912, defenses=[12])
    await add_player(db, 4912)
    assert (await show(cog.Legends.legends_week, 0)).total == 12


async def test_a_past_weeks_total_is_its_own(db, show):
    """Not the player's count now, which is this week's."""
    await add_day(db, "2026-12-16", 0, 40, attacks=[40])
    await quiet(db, 17, 20, 40)
    await add_day(db, MON, 0, 995, attacks=[40] * 25)
    await quiet(db, 22, 24, 995)
    await add_player(db, 995)
    assert (await show(cog.Legends.legends_week, 1)).total == 40


async def missed_last_week(db):
    """The battles on record come to 697, and the player ended that week with 995."""
    await add_day(db, "2026-12-15", 938, 938, attacks=[40] * 16)
    await add_day(db, "2026-12-16", 938, 995, defenses=[20, 20, 17])
    await quiet(db, 17, 20, 995)
    await quiet(db, 21, 24)
    await add_player(db, 0)


async def test_a_past_week_keeps_the_battles_that_were_missed(db, show):
    """995 on Sunday can't become 697 on Monday."""
    await missed_last_week(db)
    shown = await show(cog.Legends.legends_week, 1)
    assert shown.total == 995 and BATTLES_MISSING in shown.embed.description


async def test_a_past_week_from_before_the_first_read(db, show):
    """The battle log still had some of its battles. They were stored with the count of that read,
    which is this week's."""
    await add_day(db, "2026-12-16", 638, 638, attacks=[40])
    await quiet(db, 23, 24, 638)
    await add_player(db, 638, first_read="2026-12-23T18:00:00+00:00")
    shown = await show(cog.Legends.legends_week, 1)
    assert shown.total == 40 and "missing" not in shown.embed.description


async def full_log(db, attacks):
    """The first read of a player, on Tuesday, with the battle log it stored. ``attacks``: how many by day,
    the log keeps the last 16."""
    await add_day(db, "2026-12-19", 638, 638, defenses=[20, 31])
    for day, n in {TUE: 0, **attacks}.items():
        await add_day(db, day, 638, 638, attacks=[40] * n)
    await db.execute("UPDATE legend_events SET trophies_after = 638")
    await quiet(db, 23, 24, 638)
    await add_player(db, 638, first_read="2026-12-22T18:00:00+00:00")


@pytest.mark.parametrize("attacks", [{"2026-12-20": 16}, {"2026-12-20": 7, MON: 9}, {MON: 7, TUE: 9}])
async def test_a_past_week_that_the_log_can_have_lost_battles_of(db, show, attacks):
    """There can have been more attacks before those 16. The page began with 0 on Saturday, and the total was
    the sum of what was left."""
    await full_log(db, attacks)
    shown = await show(cog.Legends.legends_week, 1)
    assert shown.total is None
    note, *totals = week_totals(shown.embed)  # the picture's total is a dash, and there's none here either
    assert note == MAY_BE_MISSING and [line[:2] for line in totals] == ["⚔️", "🛡️"]
    assert rows(shown.embed)["Dec 19"] == ["—", "—", "+51"]
    day = await show(cog.Legends.legends_day, 7)
    assert (day.total, day.content) == (None, MAY_BE_MISSING)


async def test_a_past_week_that_the_log_reaches_beyond(db, show):
    """The oldest of the 16 attacks are from the week before: all of the others are there."""
    await full_log(db, {"2026-12-13": 4, "2026-12-20": 12})
    shown = await show(cog.Legends.legends_week, 1)
    assert shown.total == 531 and "missing" not in shown.embed.description
    assert (await show(cog.Legends.legends_week, 2)).total is None


async def came_back(db):
    """Alice was away for weeks, until this Tuesday. The read then stored what the battle log still had,
    3 battles of last week and 4 of Monday, with the count of that moment: 140."""
    await add_day(db, "2026-12-20", 100, 140, attacks=[40, 40, 20])
    await add_day(db, MON, 100, 140, attacks=[40, 40, 40, 20])
    await db.execute("UPDATE legend_events SET trophies_after = 140")
    await add_day(db, THU, 140, 140)
    await add_player(db, 140)


async def test_last_weeks_total_of_somebody_who_came_back(db, show):
    await came_back(db)
    shown = await show(cog.Legends.legends_week, 1)
    assert shown.total == 100 and "missing" not in shown.embed.description


async def test_last_weeks_total_of_somebody_who_came_back_to_a_full_log(db, show):
    """It had another 12 attacks of Monday, and so had lost any from before."""
    await came_back(db)
    await add_day(db, MON, None, None, attacks=[40] * 12)
    await db.execute("UPDATE legend_events SET trophies_after = 140")
    shown = await show(cog.Legends.legends_week, 1)
    assert shown.total is None and MAY_BE_MISSING in shown.embed.description


async def test_the_season_page_of_somebody_who_came_back(db, monkeypatch):
    await came_back(db)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert finals(embed) == {"12/20": "100", "12/21": "140", "12/24": "140"}


# ------------------------------------------------------------------ the days


async def test_every_day_begins_where_the_one_before_ended(db, show):
    """The stored numbers are the API's count at the first and last read of the day, which gave
    380 → 409 (+230), 377 → 588 (+358), 588 → 629 (+41)."""
    await add_day(db, TUE, 380, 409, attacks=[40] * 5, defenses=[30])
    await add_day(db, WED, 377, 588, attacks=[40] * 8, defenses=[38])
    await add_day(db, THU, 588, 629, defenses=[40, 1])
    await add_player(db, 629)
    shown = await show(cog.Legends.legends_week, 0)
    assert rows(shown.embed) == {
        "Dec 21": ["—", "—", "—"],  # not recorded
        "Dec 22": ["0", "230", "+230"],
        "Dec 23": ["230", "588", "+358"],
        "Dec 24": ["588", "629", "+41"],
        "Dec 25": ["—", "—", "—"],  # still to come
        "Dec 26": ["—", "—", "—"],
        "Dec 27": ["—", "—", "—"],
    }
    assert shown.total == 629


@pytest.mark.parametrize(("start", "end"), [(1122, 0), (-25, 745), (0, 0)])
async def test_monday_begins_at_0(db, show, start, end):
    """The first read of the week can bring last week's count, or one behind the battle log."""
    await add_day(db, MON, start, end, attacks=[40] * (18 if end else 0), defenses=[25] if end else [])
    await add_player(db, end)
    assert rows((await show(cog.Legends.legends_week, 0)).embed)["Dec 21"][:2] == ["0", str(end)]


async def test_no_guess_where_battles_are_missing(db, show):
    """They came before the 16 attacks the log still had, so on Monday or Tuesday."""
    await joined_midweek(db)
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert shown["Dec 21"] == ["0", "—", "+57"]
    assert shown["Dec 22"] == ["—", "938", "+583"]
    assert shown["Dec 23"] == ["938", "995", "+57"]


async def test_a_log_full_of_other_battles(db, show):
    """Fewer than 16 of a kind, and still some are gone: before the first one there is."""
    await add_day(db, TUE, 787, 787, attacks=[40] * 4, defenses=[10] * 13)
    await add_day(db, WED, 787, 827, attacks=[40])
    await add_player(db, 827)
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert shown["Dec 22"] == ["—", "787", "+290"] and shown["Dec 23"] == ["787", "827", "+40"]


async def missed_on_tuesday(db):
    """Three of Tuesday's battles never came."""
    await add_day(db, MON, 0, 80, attacks=[40, 40])
    await add_day(db, TUE, 80, 760, attacks=[40] * 14)
    await add_day(db, WED, 760, 960, attacks=[40] * 5)
    await add_day(db, THU, 960, 960)
    await add_player(db, 960)


async def test_battles_missed_in_the_middle_of_a_week(db, show):
    """The counts of that day and the one before say where: it said that Monday ended at 200."""
    await missed_on_tuesday(db)
    embed = (await show(cog.Legends.legends_week, 0)).embed
    shown = rows(embed)
    assert [shown[day] for day in ("Dec 21", "Dec 22", "Dec 23")] == [
        ["0", "80", "+80"],
        ["80", "760*", "+560"],
        ["760", "960", "+200"],
    ]
    assert embed.footer.text.endswith(f" · {PART_KEY}")


async def test_a_count_ahead_of_the_battles_has_no_mark_today(db, show):
    """The log can lack a battle for some minutes that the count has."""
    await add_day(db, MON, 0, 80, attacks=[40, 40])
    await quiet(db, 22, 23, 80)
    await add_day(db, THU, 80, 160, attacks=[40])
    await add_player(db, 160)
    embed = (await show(cog.Legends.legends_week, 0)).embed
    assert rows(embed)["Dec 24"] == ["80", "160", "+40"] and PART_KEY not in embed.footer.text


async def test_an_outage_over_days(db, show):
    """From Monday evening to Thursday, when she had 800. What the battle log still had of it was stored
    with the count of that read, and nobody knows whether Alice fought again on Monday."""
    await add_day(db, MON, 0, 80, attacks=[40, 40])
    await add_day(db, TUE, 920, 960, attacks=[40] * 6)
    await add_day(db, WED, 920, 960, attacks=[40] * 10)
    await add_day(db, THU, 800, 960, attacks=[40] * 4)
    await add_player(db, 960)
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert [shown[f"Dec {d}"][:2] for d in (21, 22, 23, 24)] == [
        ["0", "—"],
        ["—", "—"],
        ["—", "800"],
        ["800", "960"],
    ]


async def test_battles_from_before_somebody_joined(db, show):
    """First read on Wednesday: the 16 attacks in the log went back to Monday, so only some of
    Monday's can be missing. They were stored with Wednesday's count."""
    await add_day(db, MON, 720, 760, attacks=[40] * 6)
    await add_day(db, TUE, 720, 760, attacks=[40] * 8)
    await add_day(db, WED, 680, 840, attacks=[40] * 4)
    await add_player(db, 840, first_read="2026-12-23T12:00:00+00:00")
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert [shown[f"Dec {d}"][:2] for d in (21, 22, 23)] == [["0", "360*"], ["360", "680"], ["680", "840"]]


async def test_battles_from_after_somebody_joined_do_not_count(db, show):
    """First read on Tuesday, when the log had 16 defenses since Monday. That there were 17 attacks on
    Wednesday says nothing about what was missing by then: Monday's end and Tuesday's start were a dash."""
    await add_day(db, MON, 171, 181, defenses=[10] * 8)
    await add_day(db, TUE, 171, 181, defenses=[10] * 8)
    await add_day(db, WED, 181, 861, attacks=[40] * 17)
    await add_player(db, 861, first_read="2026-12-22T19:00:00+00:00")
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert [shown[f"Dec {d}"][:2] for d in (21, 22, 23)] == [["0", "101*"], ["101", "181"], ["181", "861"]]


async def test_the_first_day_that_was_recorded(db, show):
    """First read on Wednesday with 720 trophies, 320 of them from that day's attacks."""
    await add_day(db, WED, 400, 720, attacks=[40] * 8)
    await add_player(db, 720, first_read="2026-12-23T12:00:00+00:00")
    week = await show(cog.Legends.legends_week, 0)
    assert rows(week.embed)["Dec 23"] == ["400", "720", "+320"]
    assert week.total == 720 and BATTLES_MISSING in week.embed.description


async def test_a_first_day_that_the_log_had_lost_part_of(db, show):
    """The 16 attacks it still had are all from that Wednesday, so there may have been more."""
    await add_day(db, WED, 80, 720, attacks=[40] * 16)
    await add_player(db, 720, first_read="2026-12-23T23:00:00+00:00")
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert shown["Dec 23"] == ["—", "720", "+640"]


async def test_a_past_week_begins_at_0(db, show):
    await add_day(db, "2026-12-14", 1409, 40, attacks=[40])
    await add_day(db, "2026-12-15", 40, 40)
    await add_day(db, "2026-12-20", 0, 120, attacks=[40, 40])
    await add_player(db, 0)
    shown = rows((await show(cog.Legends.legends_week, 1)).embed)
    assert shown["Dec 14"][:2] == ["0", "40"] and shown["Dec 15"][:2] == ["40", "40"]
    assert shown["Dec 20"][:2] == ["40", "120"]


async def test_a_week_in_legend_league_one_stays_as_recorded(db, show):
    """Its trophies aren't only its battles: auto defenses and the reset to 5000 come in between. A day that
    doesn't go on from the one before is marked, as on the season page."""
    await add_day(db, MON, 5000, 5012, attacks=[40], defenses=[-28], battle_type="legend")
    await add_day(db, TUE, 4980, 5020, attacks=[40], battle_type="legend")
    await add_player(db, 5020, league="Legend League I")
    shown = rows((await show(cog.Legends.legends_week, 0)).embed)
    assert shown["Dec 21"] == ["5000", "5012", "+12"] and shown["Dec 22"] == ["4980", "5020*", "+40"]


async def test_no_weekly_count_in_a_legend_league_one_week(db, show):
    """First read after a demotion: its last days in Legend League I were stored with the count of
    the league below."""
    await add_day(db, "2026-12-19", -56, 90, attacks=[40] * 4, defenses=[-14], battle_type="legend")
    await quiet(db, 20, 24, 774)
    await add_player(db, 774)
    shown = rows((await show(cog.Legends.legends_week, 1)).embed)
    assert shown["Dec 19"] == ["—", "—", "+146"]


async def first_read_after_a_demotion(db, ranked=(90, 129)):
    """A Legend League I weekend as it was stored on Monday, ranking included."""
    await add_day(db, "2026-12-19", -56, 90, attacks=[40] * 4, defenses=[-14], battle_type="legend")
    await add_day(db, "2026-12-20", 90, 129, attacks=[39], battle_type="legend")
    await quiet(db, 21, 23, 734)
    await add_day(db, THU, 734, 774, attacks=[40])
    await add_player(db, 774)
    for day, trophies in zip(("2026-12-19", "2026-12-20"), ranked, strict=True):
        await ranks.store_full_ranking(db, day, [(TAG, 12297, trophies)])


@pytest.fixture
def day_cards(monkeypatch):
    """What each day card was drawn from."""
    drawn = []

    async def no_icon():
        return None

    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    monkeypatch.setattr(cards, "render_legend_day", lambda **kw: drawn.append(kw) or b"png")
    return drawn


async def test_no_weekly_count_on_the_card_of_a_legend_league_one_day(db, day_cards):
    """It said "EOD: 129" and "BOD: 90 (#12297)"."""
    await first_read_after_a_demotion(db)
    await cog.stored_day_card(NS(db=db), TAG, "2026-12-20", None)
    [card] = day_cards
    assert (card["eod"], card["bod"], card["bod_rank"]) == (None, None, None)
    assert [battle.trophies for battle in card["attacks"]] == [39]


async def test_no_weekly_count_as_yesterdays_end_after_a_promotion(db, day_cards, monkeypatch):
    """Nobody has recorded the promotion."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 10, tzinfo=UTC))
    await add_day(db, "2026-12-20", 955, 995, attacks=[40])
    await add_day(db, MON, 5000, 5040, attacks=[40], battle_type="legend")
    await add_player(db, 5040, league="Legend League I")
    await cog.stored_day_card(NS(db=db), TAG, MON, None)
    [card] = day_cards
    assert (card["eod"], card["trophies"]) == (5000, 5040)


async def test_no_weekly_count_in_the_texts_of_a_legend_league_one_day(db, monkeypatch):
    await first_read_after_a_demotion(db)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    day = await cog._logs_day_view(NS(db=db), TAG, "2026-12-20", None)
    armies, _ = await cog._armies_card(NS(db=db), TAG, "2026-12-20", "attack", None)
    for embed in (day, armies):
        assert "39" in embed.description and "129" not in embed.description


async def test_no_weekly_count_for_a_legend_league_one_day_on_the_season_page(db, monkeypatch):
    await first_read_after_a_demotion(db)
    seen = {}
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(cards, "render_legend_season", lambda card: seen.update(card=card) or b"png")
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert [finals(embed)[day] for day in ("12/19", "12/20", "12/24")] == ["—", "—", "774"]
    assert [p.end for p in seen["card"].days[19:21]] == [None, None]


async def test_the_nightly_ranking_has_the_end_that_was_stored_too_late(db, monkeypatch):
    """It read them before the reset, still in Legend League I."""
    await first_read_after_a_demotion(db, ranked=(5090, 5129))
    seen = {}
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(cards, "render_legend_season", lambda card: seen.update(card=card) or b"png")
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert [finals(embed)[day] for day in ("12/19", "12/20", "12/24")] == ["5090", "5129", "774"]
    assert [p.end for p in seen["card"].days[19:21]] == [5090, 5129]


async def late_counts(db):
    """The counts at the reads were behind the battles: 380 → 409 on a day that brought 230."""
    await add_day(db, TUE, 380, 409, attacks=[40] * 5, defenses=[30])
    await add_day(db, WED, 377, 588, attacks=[40] * 8, defenses=[38])
    await add_day(db, THU, 588, 588)
    await add_player(db, 588)


async def test_armies_name_the_same_trophies_as_the_week(db, monkeypatch):
    await late_counts(db)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    embed, _ = await cog._armies_card(NS(db=db), TAG, TUE, "defense", None)
    assert "230" in embed.description and "409" not in embed.description


async def test_the_card_of_a_day_has_the_same_total_as_the_week(db, show):
    await late_counts(db)
    week, day = await show(cog.Legends.legends_week, 0), await show(cog.Legends.legends_day, 2)
    assert week.total == day.total == 588 and rows(week.embed)["Dec 22"] == ["0", "230", "+230"]


async def test_the_text_of_a_day_names_the_same_trophies_as_the_week(db, monkeypatch):
    """What /legends day says when its picture can't be drawn."""
    await late_counts(db)

    async def no_picture(*args):
        return None

    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(cog, "_week_image", no_picture)
    reply, _ = await cog._day_reply(NS(db=db), TAG, TUE, None)
    assert "**0** → **230**" in reply.description


async def test_the_season_page_names_the_same_trophies_as_the_week(db, monkeypatch):
    """In the FINAL column and on the card."""
    await late_counts(db)
    seen = {}
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(cards, "render_legend_season", lambda card: seen.update(card=card) or b"png")
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert finals(embed) == {"12/22": "230", "12/23": "588", "12/24": "588"}
    assert [p.end for p in seen["card"].days[22:25]] == [230, 588, 588]


@pytest.mark.parametrize("count", [1000, 4912])
async def test_the_season_page_on_a_monday_morning(db, monkeypatch, count):
    """Battles begin at 17:00 UTC. Until then the game shows last week's count, or the one in Legend League
    I: the page said 1,000 trophies, on the card too, above a day with 0."""
    seen = {}
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 12, 21, 10, tzinfo=UTC))
    monkeypatch.setattr(cards, "render_legend_season", lambda card: seen.update(card=card) or b"png")
    await add_day(db, "2026-12-20", 0, 1000, attacks=[40] * 25)
    await add_day(db, MON, count, count)
    await add_player(db, count)
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, MON)
    assert "**0** trophies" in embed.description and finals(embed)["12/21"] == "0"
    card = seen["card"]
    assert (card.trophies, card.days[21].end, card.peak) == (0, 0, 1000)


async def test_the_season_page_has_no_end_where_battles_are_missing(db, monkeypatch):
    await joined_midweek(db)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert finals(embed) == {"12/21": "—", "12/22": "938", "12/23": "995", "12/24": "995"}


async def test_the_season_page_marks_a_day_that_misses_battles(db, monkeypatch):
    """It said +560 beside an end of 760, after one of 80."""
    await missed_on_tuesday(db)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert finals(embed) == {"12/21": "80", "12/22": "*760", "12/23": "960", "12/24": "960"}
    assert embed.footer.text.endswith(f" · {PART_KEY}")


async def test_the_season_page_of_somebody_who_was_away_for_days(db, monkeypatch):
    """They left the linked clans on Monday and were back on Thursday. Nobody recorded the battles in
    between, worth 333, and the page said that Monday ended with 333."""
    await add_day(db, MON, 0, 0)
    await add_day(db, THU, 333, 603, attacks=[40] * 6, defenses=[30])
    await add_player(db, 603)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    embed, _ = await cog.render_legend_view(NS(db=db), None, "season", TAG, THU)
    assert finals(embed) == {"12/21": "—", "12/24": "603"}


# ------------------------------------------------------------------ the clan's daily post


@pytest.fixture
def daily_post(db, monkeypatch):
    """Sends the clan's summary of a day, 15 minutes after the reset that ended it: its rows, as name,
    end, defense and net, and its ``footer``."""

    async def run(day):
        posts = []

        async def send(bot, clan_tag, log_type, embed, **kwargs):
            posts.append(embed)

        _, reset = legend_day_bounds(cog._noon(day))
        for clock in ((cog, "_now"), (seasons, "utcnow")):
            monkeypatch.setattr(*clock, lambda: reset + timedelta(minutes=15))
        monkeypatch.setattr(cog, "send_clan_log", send)
        await db.execute("UPDATE players SET clan_tag = '#C'")
        await db.execute("INSERT INTO clan_logs VALUES (1, '#C', 'legend_daily', 2, NULL, NULL)")
        legends = cog.Legends(NS(db=db, collector=NS(fresh=True)))
        await legends.daily_loop.coro(legends)
        [embed] = posts
        run.footer = embed.footer.text
        tables = "".join(embed.description.split("```")[1::2])  # a box for each league
        rows = [line.split() for line in tables.split("\n") if line.strip()][1:]  # without the heads
        return [[row[-1], row[0], row[2], row[3]] for row in rows]

    return run


async def test_the_daily_post_names_the_same_trophies_as_the_week(db, daily_post):
    """It said 377 → 588 (+358), as stored."""
    await late_counts(db)
    assert await daily_post(WED) == [["Alice", "588", "+38", "+358"]]


async def test_a_monday_in_the_daily_post_begins_at_0(db, daily_post):
    """It said -25 → 745."""
    await add_day(db, MON, -25, 745, attacks=[40] * 18, defenses=[25])
    await add_player(db, 745)
    assert await daily_post(MON) == [["Alice", "745", "+25", "+745"]]
    assert daily_post.footer is None  # with -25 the battles wouldn't lead to its end


async def test_the_daily_post_has_no_guess_where_battles_are_missing(db, daily_post):
    await joined_midweek(db)
    assert await daily_post(MON) == [["Alice", "—", "+57", "+57"]]


async def test_the_daily_post_marks_a_day_that_misses_battles(db, daily_post):
    """It said 80 → 760 (+560)."""
    await missed_on_tuesday(db)
    assert await daily_post(TUE) == [["Alice", "760*", "+0", "+560"]]
    assert daily_post.footer == PART_KEY


async def test_the_daily_post_has_no_mark_when_the_battles_lead_to_the_end(db, daily_post):
    await missed_on_tuesday(db)
    assert await daily_post(WED) == [["Alice", "960", "+0", "+200"]]
    assert daily_post.footer is None


async def test_the_daily_post_is_in_the_order_of_the_trophies_it_names(db, daily_post):
    """Alice's day was stored with an end of 409."""
    await late_counts(db)
    await add_day(db, TUE, 0, 300, attacks=[40] * 7, defenses=[20], tag=OTHER)
    await add_player(db, 300, tag=OTHER, name="Bob")
    assert [row[:2] for row in await daily_post(TUE)] == [["Bob", "300"], ["Alice", "230"]]


async def test_the_daily_post_goes_by_league_first(db, daily_post):
    """Trophies start at 0 every week below Legend League I, so more of them say nothing about players
    in different leagues."""
    await late_counts(db)
    await add_day(db, TUE, 0, 300, attacks=[40] * 7, defenses=[20], tag=OTHER)
    await add_player(db, 300, league="Electro League 33", tag=OTHER, name="Bob")
    assert [row[:2] for row in await daily_post(TUE)] == [["Alice", "230"], ["Bob", "300"]]


async def test_no_weekly_count_in_the_daily_post_of_a_legend_league_one_day(db, daily_post):
    """It said 90 → 129."""
    await first_read_after_a_demotion(db)
    assert await daily_post("2026-12-20") == [["Alice", "—", "-0", "+39"]]


async def test_a_day_off_right_before_a_demotion_in_the_daily_post(db, daily_post):
    """The post goes out after the Monday reset, when the player is already in the league below: it
    said +0, as if defenses had earned trophies on Sunday."""
    await add_day(db, "2026-12-19", 5000, 5012, attacks=[40], defenses=[-28], battle_type="legend")
    await add_day(db, "2026-12-20", 5012, 5012)
    await add_player(db, 0)
    assert await daily_post("2026-12-20") == [["Alice", "5012", "-0", "0"]]


# ------------------------------------------------------------------ battle alerts


@pytest.fixture
def alert(db, monkeypatch):
    """Tells a channel about a stored battle: the ``number``-th of its day."""
    channel = Channel(5)

    async def tell(day, number=1, now=NOW):
        monkeypatch.setattr(cog, "_now", lambda: now)
        await repo.add_subscription(db, guild_id=1, user_id=10, player_tag=TAG, channel_id=5, created_by=10)
        b = (await repo.day_events(db, day, [TAG]))[number - 1]
        event = LegendBattle(
            player_tag=TAG,
            name="Alice",
            clan_tag=None,
            kind=b["kind"],
            trophies=b["trophies"],
            trophies_after=b["trophies_after"],
            occurred_at=datetime.fromisoformat(b["occurred_at"]),
            legend_day=day,
            event_id=b["id"],
            battle_type=b["battle_type"],
        )
        await cog.Legends(bot(db, channel)).on_clash_legend_battle(event)
        return channel.posts[-1]["embed"]

    return tell


def counts(embed) -> dict[str, str]:
    return {f.name: f.value for f in embed.fields}


async def test_an_alert_counts_the_week_as_the_card_behind_its_button_does(db, alert):
    """It counted the day: "Attacks 0, Defenses 1, Net today +20"."""
    await add_day(db, MON, 0, 160, attacks=[40] * 4)
    await add_day(db, TUE, 160, 200, attacks=[30], defenses=[10])
    await add_day(db, THU, 200, 220, defenses=[20])
    await add_player(db, 220)
    assert counts(await alert(THU)) == {
        "Attacks this week": "**5/30** · ▲ **+190**",
        "Defenses this week": "**2** · ▲ **+30**",
    }


async def test_weekly_battles_found_together_are_counted_one_after_the_other(db, alert):
    await add_day(db, MON, 0, 80, attacks=[40, 40])
    await add_day(db, THU, 80, 120, attacks=[25, 15])
    await add_player(db, 120)
    told = [counts(await alert(THU, n))["Attacks this week"] for n in (1, 2)]
    assert told == ["**3/30** · ▲ **+105**", "**4/30** · ▲ **+120**"]


async def test_the_first_battle_of_a_week_is_number_one(db, alert):
    await add_day(db, "2026-12-20", 0, 40, attacks=[40])
    await add_day(db, MON, 0, 36, attacks=[36])
    await add_player(db, 36)
    assert counts(await alert(MON))["Attacks this week"] == "**1/30** · ▲ **+36**"


@pytest.mark.parametrize(
    ("day", "told", "when"),
    [
        ("2026-12-26", datetime(2026, 12, 27, 5, 2, tzinfo=UTC), "this week"),
        ("2026-12-27", datetime(2026, 12, 28, 4, 59, tzinfo=UTC), "this week"),
        ("2026-12-27", datetime(2026, 12, 28, 5, 2, tzinfo=UTC), "that week"),
    ],
)
async def test_a_weekly_alert_says_which_week_it_counts(db, alert, day, told, when):
    await add_day(db, day, 0, 40, attacks=[40])
    await add_player(db, 40)
    assert list(counts(await alert(day, now=told))) == [f"Attacks {when}", f"Defenses {when}"]


async def test_an_alert_says_that_battles_of_the_week_are_missing(db, alert):
    """The count would look exact."""
    await joined_midweek(db)
    embed = await alert(WED)
    assert counts(embed)["Attacks this week"].startswith("**16/30**")
    assert embed.description.split("\n")[-1] == f"-# {BATTLES_MISSING}"


async def test_an_alert_told_after_its_week_says_that_week_everywhere(db, alert):
    """Below "Attacks that week" it said "Some battles of this week are missing here."."""
    await missed_last_week(db)
    embed = await alert("2026-12-16")
    assert list(counts(embed)) == ["Attacks that week", "Defenses that week"]
    assert embed.description.split("\n")[-1] == "-# ℹ️ Some battles of that week are missing here."


@pytest.mark.parametrize(
    ("now", "when"),
    [(datetime(2026, 12, 21, 4, 59, tzinfo=UTC), "this week"), (NOW, "that week")],
)
async def test_an_alert_says_that_battles_of_the_week_may_be_missing(db, alert, now, when):
    await full_log(db, {"2026-12-20": 16})
    embed = await alert("2026-12-20", now=now)
    assert embed.description.split("\n")[-1] == f"-# ℹ️ Some battles of {when} may be missing here."


async def test_an_alert_doesnt_miss_a_battle_that_the_log_lists_later(db, alert):
    """The count can have it some minutes before, and the post stays as it is."""
    await add_day(db, MON, 0, 80, attacks=[40, 40])
    await quiet(db, 22, 23, 80)
    await add_day(db, THU, 80, 160, attacks=[40])
    await add_player(db, 160)
    assert "missing" not in (await alert(THU)).description
