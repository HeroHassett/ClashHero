"""A past day looks the way it was played: Legend League I days as that league's battle log with its
8 attacks and 8 defenses, days below it as the weekly tournament, whatever league the player is in
now."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_legend_phone_tables import week_totals

from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.services import icons as unit_icons

TAG = "#2PQ8VLYC0"
NOW = datetime(2026, 12, 24, 10, tzinfo=UTC)  # a Thursday
MONDAY = "2026-12-21"  # this week began; the player changed leagues then


def days_from(day: str, n: int) -> list[str]:
    return [(date.fromisoformat(day) + timedelta(days=i)).isoformat() for i in range(n)]


async def add_player(db, league, trophies=5010):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
        "VALUES (?, 'Alice', 18, ?, ?, ?)",
        (TAG, trophies, league, NOW.isoformat()),
    )


async def add_battle(db, day, kind="attack", trophies=30, battle_type="legend", hour=8, **more):
    row = dict(
        player_tag=TAG,
        legend_day=day,
        season_id="2026-11-30",
        kind=kind,
        trophies=trophies,
        trophies_after=0,
        occurred_at=f"{day}T{hour:02d}:00:00+00:00",
        battle_type=battle_type,
    ) | (dict(stars=2, destruction=92, opponent_tag="#2YYLQ", opponent_name="Bob") | more)
    await db.execute(
        f"INSERT INTO legend_events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", [*row.values()]
    )


async def add_day(db, day, start=5000, end=5010):
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, '2026-11-30', ?, ?)",
        (TAG, day, start, end),
    )


async def legend_week(db, monday="2026-12-14"):
    """A week in Legend League I: 8 attacks and 7 defenses a day, the 8th filled in by the game."""
    for day in days_from(monday, 7):
        await add_day(db, day)
        for i in range(8):
            await add_battle(db, day, "attack", 30, hour=6 + i)
        for i in range(7):
            await add_battle(db, day, "defense", -28, hour=6 + i)
        await add_battle(db, day, "defense", -28, "autofill", hour=23, stars=None, destruction=None)


async def ranked_week(db, monday="2026-12-14", attacks=12):
    """A week below Legend League I: ``attacks`` on its Wednesday, a defense worth 12 every day."""
    for i, day in enumerate(days_from(monday, 7)):
        await add_day(db, day, 0, 100)
        await add_battle(db, day, "defense", 12, "ranked", hour=20)
        for k in range(attacks if i == 2 else 0):
            await add_battle(db, day, "attack", 30, "ranked", hour=6 + k)


# ------------------------------------------------------------------ which kind a day was


async def test_the_battles_of_the_week_say_it(db):
    await add_player(db, "Legend League II")
    await legend_week(db)
    await ranked_week(db, MONDAY)
    assert await repo.day_kind(db, TAG, "2026-12-16") == (False, "Legend League I")
    assert await repo.day_kind(db, TAG, MONDAY) == (True, "Legend League II")


async def test_a_week_below_legend_one_before_a_promotion(db):
    """Which of the lower leagues it was isn't stored, so none is named."""
    await add_player(db, "Legend League I")
    await ranked_week(db)
    await legend_week(db, MONDAY)
    assert await repo.day_kind(db, TAG, "2026-12-14") == (True, None)
    assert await repo.day_kind(db, TAG, "2026-12-22") == (False, "Legend League I")


async def test_a_day_off_is_like_the_rest_of_its_week(db):
    await add_player(db, "Legend League II")
    await add_battle(db, "2026-12-20")  # a day later is this week, in the league below
    await add_battle(db, MONDAY, battle_type="ranked")
    assert (await repo.day_kind(db, TAG, "2026-12-14"))[0] is False


async def test_an_auto_defense_alone_is_a_legend_league_one_day(db):
    await add_player(db, "Legend League II")
    await add_battle(db, "2026-12-16", "defense", -28, "autofill", stars=None)
    assert (await repo.day_kind(db, TAG, "2026-12-16"))[0] is False


async def test_a_battle_that_ran_past_the_reset_does_not_decide_the_week(db):
    """It was fought in the old league and counts for the first day in the new one."""
    await add_player(db, "Legend League II")
    await add_battle(db, MONDAY, battle_type="legend", hour=5)
    for hour in (8, 9):
        await add_battle(db, MONDAY, battle_type="ranked", hour=hour)
    assert (await repo.day_kind(db, TAG, MONDAY))[0] is True


async def test_without_battles_it_is_the_league_they_are_in_now(db):
    await add_player(db, "Legend League II")
    assert await repo.day_kind(db, TAG, "2026-12-24") == (True, "Legend League II")
    await legend_week(db)  # demoted on Monday, and no battle since
    assert await repo.day_kind(db, TAG, "2026-12-24") == (True, "Legend League II")
    await db.execute("UPDATE players SET league = NULL")
    assert await repo.day_kind(db, TAG, "2026-12-24") == (False, None)


async def test_an_idle_week_between_battles_goes_with_the_nearest(db):
    await add_player(db, "Legend League II")
    await add_battle(db, "2026-12-04")  # Legend League I, a week and a half before
    await add_battle(db, "2026-12-22", battle_type="ranked")
    assert (await repo.day_kind(db, TAG, "2026-12-08"))[0] is False
    assert (await repo.day_kind(db, TAG, "2026-12-18"))[0] is True


async def test_an_idle_week_is_all_of_one_kind(db):
    """A battle in Legend League I 4 days before it, one below 2 days after it."""
    await add_player(db, "Legend League II")
    await add_battle(db, "2026-12-10")
    await add_battle(db, "2026-12-22", battle_type="ranked")
    assert {await repo.day_kind(db, TAG, day) for day in days_from("2026-12-14", 7)} == {
        (True, "Legend League II")
    }


async def test_an_idle_week_in_the_nightly_ranking_is_legend_league_ones(db):
    """No other league has a ranking. The next battle, on Monday, was in the league below."""
    await add_player(db, "Legend League II")
    await add_battle(db, MONDAY, battle_type="ranked")
    await ranks.store_full_ranking(db, "2026-12-16", [(TAG, 900, 5010)])
    assert await repo.day_kind(db, TAG, "2026-12-15") == (False, "Legend League I")


async def test_battles_inferred_from_trophies_do_not_say(db):
    await add_player(db, "Legend League II")
    await add_battle(db, "2026-12-22", battle_type=None, stars=None)
    assert (await repo.day_kind(db, TAG, "2026-12-22"))[0] is True


# ------------------------------------------------------------------ limits


async def test_a_days_limit_is_the_leagues_it_was_played_in(db):
    await add_player(db, "Legend League II")
    await legend_week(db)
    stats = await repo.day_stats(db, TAG, "2026-12-16")
    assert (stats.cap, stats.weekly) == (8, False)
    assert (await repo.day_stats(db, TAG, "2026-12-23")).cap is None


async def test_no_daily_limit_on_a_weekly_day(db):
    await add_player(db, "Legend League I")
    await ranked_week(db)
    stats = await repo.day_stats(db, TAG, "2026-12-16")
    assert (stats.cap, stats.weekly) == (None, True)


async def test_board_limits(db):
    await add_player(db, "Legend League II")
    await legend_week(db)
    [entry] = await repo.board_entries(db, [TAG], "2026-12-20")
    assert entry.stats.cap == 8
    [entry] = await repo.board_entries(db, [TAG], "2026-12-24")
    assert entry.stats.cap is None


# ------------------------------------------------------------------ what people see


@pytest.fixture
def drawn(monkeypatch):
    """The cards drawn, as (which, the renderer's keyword arguments)."""
    seen = []

    async def no_icon():
        return None

    monkeypatch.setattr(cog, "_now", lambda: NOW)
    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    monkeypatch.setattr(cards, "render_legend_day", lambda **kw: seen.append(("day", kw)) or b"png")
    monkeypatch.setattr(cards, "render_ranked_week", lambda **kw: seen.append(("week", kw)) or b"png")
    return seen


def labels(day, card):
    return [i.item.label for i in cog.day_card_items(TAG, day, card, "2026-12-24")]


async def test_day_card_of_a_day_before_a_demotion(db, drawn):
    """It was the week's grid, with 56 attacks of "30" and a total that means nothing."""
    await add_player(db, "Legend League II")
    await legend_week(db)
    card = await cog.stored_day_card(NS(db=db), TAG, "2026-12-16", None)
    [(which, kw)] = drawn
    assert (which, kw["cap"], len(kw["attacks"]), len(kw["defenses"])) == ("day", 8, 8, 8)
    assert [b.autofill for b in kw["defenses"]] == [False] * 7 + [True]
    assert labels("2026-12-16", card) == ["This Week", "Legend Logs"]  # today's card is the week's grid


async def test_day_card_of_a_day_before_a_promotion(db, drawn):
    await add_player(db, "Legend League I")
    await ranked_week(db)
    card = await cog.stored_day_card(NS(db=db), TAG, "2026-12-16", None)
    [(which, kw)] = drawn
    assert (which, kw["cap"], len(kw["attacks"]), len(kw["defenses"])) == ("week", None, 12, 7)
    assert labels("2026-12-16", card) == ["Today", "Legend Logs"]  # today's card is one day


async def test_today_after_a_demotion_is_the_week(db, drawn):
    await add_player(db, "Legend League II")
    await legend_week(db)
    card = await cog.stored_day_card(NS(db=db), TAG, "2026-12-24", None)
    assert [which for which, _ in drawn] == ["week"] and drawn[0][1]["cap"] == 30
    assert labels("2026-12-24", card)[0] == "Dec 20"  # last week was shown day by day, up to that one


@pytest.mark.parametrize(("today", "label"), [(MONDAY, "Last Week"), ("2026-12-22", "Yesterday")])
async def test_the_first_days_after_a_promotion(db, drawn, monkeypatch, today, label):
    """On Monday, "Yesterday" was the grid of the week before."""
    monkeypatch.setattr(cog, "_now", lambda: datetime.fromisoformat(f"{today}T10:00:00+00:00"))
    await add_player(db, "Legend League I")
    await ranked_week(db)
    card = await cog.stored_day_card(NS(db=db), TAG, today, None)
    assert [i.item.label for i in cog.day_card_items(TAG, today, card)] == [label, "Legend Logs"]


async def run(db, command, *args):
    """The reply to a /legends command."""
    sent = []

    async def nothing(**kwargs):
        pass

    async def send(**kwargs):
        sent.append(kwargs)

    response, followup = NS(defer=nothing), NS(send=send)
    inter = NS(client=NS(db=db), guild_id=None, user=NS(id=1), response=response, followup=followup)
    await command.callback(cog.Legends(NS(db=db)), inter, *args)
    [msg] = sent
    return msg


async def test_the_account_menus_buttons_follow_the_card(db, drawn):
    """/legends day with a menu of accounts: the buttons under a switched card."""
    await add_player(db, "Legend League II")
    await legend_week(db)
    await add_day(db, "2026-12-24", 0, 0)
    await db.link_player(TAG, 1)
    await db.link_player("#2YYLQ", 1)
    msg = await run(db, cog.Legends.legends_day, None, None, 8)
    await msg["view"].render(TAG)
    items = await msg["view"].buttons(TAG)
    assert [i.item.label for i in items] == ["This Week", "Legend Logs"]


async def test_text_of_a_day_before_a_demotion(db, drawn):
    await add_player(db, "Legend League II")
    await legend_week(db)
    e = await cog._logs_day_view(NS(db=db), TAG, "2026-12-16", None)
    assert e.author.name == "LEGEND LEAGUE I · DEC 16"
    assert "Attacks 8/8" in e.description and "Defenses 8/8" in e.description


async def test_text_of_a_day_before_a_promotion(db, drawn):
    """It was a day of Legend League I, with "5,010 trophies" and 12 attacks of 8."""
    await add_player(db, "Legend League I")
    await ranked_week(db)
    e = await cog._logs_day_view(NS(db=db), TAG, "2026-12-16", None)
    assert e.author.name == "RANKED WEEK DEC\xa014 – DEC\xa021"
    assert "Attacks 12**" in e.description and "Defenses 7**" in e.description


async def test_week_before_a_demotion(db, drawn):
    """It said "Legend League II" and "56/30", with a grid the game never draws for that league."""
    await add_player(db, "Legend League II")
    await legend_week(db)
    msg = await run(db, cog.Legends.legends_week, TAG, None, 1)
    assert "**Legend League I** · Week of Dec\xa014 – Dec\xa021" in msg["embed"].description
    assert week_totals(msg["embed"])[0].startswith("⚔️ **56** attacks")
    assert "file" not in msg and not drawn


async def test_week_before_a_promotion(db, drawn):
    """It said "Legend League I" over a weekly tournament, and had no picture."""
    await add_player(db, "Legend League I")
    await ranked_week(db)
    msg = await run(db, cog.Legends.legends_week, TAG, None, 1)
    assert msg["embed"].description.startswith("**Ranked week of Dec\xa014 – Dec\xa021**\n")
    assert week_totals(msg["embed"])[0].startswith("⚔️ **12** attacks")
    assert msg["file"].filename == "ranked-week.png"


async def test_no_limit_on_a_past_week_with_more_attacks_than_the_league_now_allows(db, drawn):
    """22 of "18": the player has dropped a league since, and which one it was then isn't stored."""
    await add_player(db, "Electro League 33")
    await ranked_week(db, attacks=22)
    msg = await run(db, cog.Legends.legends_week, TAG, None, 1)
    assert week_totals(msg["embed"])[1].startswith("⚔️ **22** attacks")
    e = await cog._logs_day_view(NS(db=db), TAG, "2026-12-16", None)
    assert "Attacks 22**" in e.description
    await ranked_week(db, MONDAY, attacks=18)
    msg = await run(db, cog.Legends.legends_week, TAG, None, 0)
    assert week_totals(msg["embed"])[1].startswith("⚔️ **18/18** attacks")
