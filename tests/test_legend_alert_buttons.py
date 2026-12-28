"""Legend alert buttons (Legend Day, Opponent Day), day card buttons, live opponent days and the
one-hour reminder."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import discord
import pytest
import test_legend_week_totals as week
from test_roster_flows import FakeGuild

from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards, privacy
from clashhero.services import icons as unit_icons
from clashhero.services.battlelog import BATTLE_LOG_SIZE, Battle, log_reaches


def battle(when: str, *, attack=True, stars=3, pct=100, kind="legend", opp="#OPP", name="Opp") -> Battle:
    """A battle at ``when`` (``2026-11-30T06:00``, UTC)."""
    stamp = datetime.fromisoformat(when).strftime("%Y%m%dT%H%M%S.000Z")
    return Battle(stamp, kind, attack, opp, name, 18, stars, pct, None)


# ------------------------------------------------------------------ live battle log days


def test_live_day_stats_filters_by_day_and_type():
    battles = [
        battle("2026-11-30T05:01", stars=2, pct=80),  # begun before the reset (05:00 UTC): the day before's
        battle("2026-11-30T05:08", stars=2, pct=80),  # 16 + 30 // 3 = 26
        battle("2026-11-30T09:00", attack=False, stars=1, pct=71),  # 5 + 70 // 9 = 12
        battle("2026-11-30T10:00", kind="homeVillage"),  # not ranked
        battle("2026-11-30T11:00", attack=False, stars=0, pct=40),  # 0 stars: unknown -> 0
        battle("2026-12-01T05:01", name="Late"),
    ]
    stats = repo.live_day_stats("#ME", list(reversed(battles)), "2026-11-30")
    assert stats.player_tag == "#ME" and stats.cap == 8
    assert stats.attacks == [26, 40] and stats.defenses == [-12, 0]
    first = stats.hits("attack")[0]
    assert (first.stars, first.destruction, first.opponent_tag, first.opponent_th) == (2, 80, "#OPP", 18)
    assert first.occurred_at.startswith("2026-11-30T05:08")
    assert stats.hits("attack")[1].opponent_name == "Late"
    assert repo.live_day_stats("#ME", battles, "2026-11-28").attacks == []


def test_live_day_stats_lower_tiers():
    """Below Legend I both sides gain (the defender keeps what's left of 40)."""
    battles = [battle("2026-11-30T06:00", kind="ranked", stars=2, pct=80, attack=False)]
    assert repo.live_day_stats("#ME", battles, "2026-11-30", cap=None).defenses == [40 - 26]


def short_day(day="2026-11-30", before="2026-11-29") -> list[Battle]:
    """``before``: 8 defenses at -26 (2★ 80%). ``day``: 2 attacks and 6 defenses at -12 (1★ 71%),
    2 short. Newest first, as the API lists them."""
    log = [battle(f"{before}T{6 + i:02d}:00", attack=False, stars=2, pct=80) for i in range(8)]
    log += [battle(f"{day}T06:00"), battle(f"{day}T07:00")]
    log += [battle(f"{day}T{8 + i:02d}:00", attack=False, stars=1, pct=71) for i in range(6)]
    return list(reversed(log))


def test_live_day_stats_fill_an_ended_days_missing_defenses():
    """The battle log doesn't list the game's auto defenses: an ended day that ran short gets them
    at what the game charges, the average of its and the day before's defenses (-280 / 14)."""
    stats = repo.live_day_stats("#ME", short_day(), "2026-11-30", ended=True)
    assert stats.defenses == [-12] * 6 + [-20, -20]
    assert [h.autofill for h in stats.hits("defense")] == [False] * 6 + [True, True]
    assert stats.hits("defense")[-1].occurred_at.startswith("2026-12-01T04:59:59")
    assert repo.live_day_stats("#ME", short_day(), "2026-11-30").defenses == [-12] * 6  # not over yet
    weekly = repo.live_day_stats("#ME", short_day(), "2026-11-30", cap=None, ended=True)
    assert len(weekly.defenses) == 6


def test_a_day_without_attacks_is_filled_too():
    log = [b for b in short_day() if b.kind == "defense"]
    assert repo.live_day_stats("#ME", log, "2026-11-30", ended=True).defenses == [-12] * 6 + [-20, -20]


def test_a_day_without_any_battle_is_not_filled():
    assert repo.live_day_stats("#ME", short_day(), "2026-12-01", ended=True).defenses == []


def test_a_held_defense_counts_as_0_in_the_average():
    log = [battle("2026-11-30T06:00", attack=False, stars=0, pct=45), *short_day()[1:]]
    # 8 x -26, 5 x -12 and the held one: -268 / 14, not -268 / 13 = -20
    assert repo.live_day_stats("#ME", log, "2026-11-30", ended=True).defenses[-2:] == [-19, -19]


def test_defenses_of_a_lower_league_do_not_count_in_the_average():
    """After a promotion the day before was in Legend League II, where defenses bring trophies."""
    log = [replace(b, battle_type="ranked") if b.timestamp.startswith("20261129") else b for b in short_day()]
    assert repo.live_day_stats("#ME", log, "2026-11-30", ended=True).defenses == [-12] * 8


def test_log_reaches():
    start = datetime(2026, 11, 30, 5, tzinfo=UTC)
    after = [battle("2026-11-30T06:00"), battle("2026-11-30T07:00")]
    assert log_reaches(after, start, items=12)  # the API sent everything it had
    assert not log_reaches(after, start, items=BATTLE_LOG_SIZE)  # full log starting after the day
    assert log_reaches([battle("2026-11-30T04:00"), *after], start, items=BATTLE_LOG_SIZE)
    assert not log_reaches([], start, items=BATTLE_LOG_SIZE)


# ------------------------------------------------------------------ reminder window

RESET = datetime(2026, 12, 1, 5, tzinfo=UTC)  # a Tuesday: legend day reset, not a week reset


@pytest.mark.parametrize(
    ("before", "due"),
    [
        (timedelta(minutes=61), False),
        (timedelta(minutes=60), True),
        (timedelta(minutes=50), True),
        (timedelta(minutes=10), True),  # late, after trouble: there's still time for an attack
        (timedelta(minutes=5), False),
    ],
)
def test_reminder_window_legend_one(before, due):
    window = repo.reminder_window(RESET - before, "Legend League I")
    assert (window is not None) == due
    if window:
        assert (window.period, window.ends_at, window.weekly) == ("2026-11-30", RESET, False)


def test_reminder_window_weekly_tiers():
    week_end = datetime(2026, 11, 30, 5, tzinfo=UTC)  # Monday 05:00 UTC
    window = repo.reminder_window(week_end - timedelta(minutes=55), "Legend League II")
    assert window == repo.ReminderWindow("2026-11-23", week_end, weekly=True)
    assert repo.reminder_window(RESET - timedelta(minutes=55), "Legend League II") is None  # not week end
    assert repo.reminder_window(week_end - timedelta(minutes=55), "Electro League 33") is not None
    assert repo.reminder_window(RESET - timedelta(minutes=55), "Crystal League 12") is None  # untracked
    assert repo.reminder_window(RESET - timedelta(minutes=55), None) is None


# ------------------------------------------------------------------ reminder storage


async def _sub(db, *, reminder=True, player="#P", user=1, channel=0) -> int:
    return await repo.add_subscription(
        db,
        guild_id=None,
        user_id=user,
        player_tag=player,
        channel_id=channel,
        reminder=reminder,
        created_by=user,
    )


async def test_reminder_storage_and_cascade(db):
    on = await _sub(db)
    await _sub(db, reminder=False, player="#Q")
    assert [r["id"] for r in await repo.reminder_subscriptions(db)] == [on]
    assert not await repo.reminder_sent(db, on, "2026-11-30")
    await repo.mark_reminder_sent(db, on, "2026-11-30")
    await repo.mark_reminder_sent(db, on, "2026-11-30")  # no duplicate error
    assert await repo.reminder_sent(db, on, "2026-11-30")
    await repo.update_subscription(db, on, day_end_reminder=0)
    assert await repo.reminder_subscriptions(db) == []
    await repo.delete_subscription(db, on)
    assert await db.fetchval("SELECT COUNT(*) FROM legend_reminders_sent") == 0  # removed with the alert


async def test_old_reminder_records_are_purged(db):
    sub = await _sub(db)
    for period in ("2026-10-01", "2026-11-29"):
        await repo.mark_reminder_sent(db, sub, period)
    await privacy.purge_old_data(db, datetime(2026, 11, 30, tzinfo=UTC))
    rows = await db.fetchall("SELECT period FROM legend_reminders_sent")
    assert [r["period"] for r in rows] == ["2026-11-29"]


async def test_has_day_data(db):
    assert not await repo.has_day_data(db, "#P", "2026-11-30")
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies) "
        "VALUES ('#P', '2026-11-30', 's', 5000)"
    )
    assert await repo.has_day_data(db, "#P", "2026-11-30")
    assert not await repo.has_day_data(db, "#P", "2026-11-29")


# ------------------------------------------------------------------ day card buttons

TAG, OPP = "#80PPLLQQ2", "#8QQLLGGR0"
NOW = datetime(2026, 11, 30, 18, tzinfo=UTC)  # a Monday: a new ranked week started at 05:00
TODAY, YESTERDAY = "2026-11-30", "2026-11-29"


@pytest.fixture
async def clock(monkeypatch, db):
    """Monday evening. The season that ended in the morning has its final ranking."""
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    await db.execute("INSERT INTO season_finishes VALUES ('v2-2026-11-23T05:00:00Z', '#2PP', 1, 6000)")


@pytest.fixture
def drawn(monkeypatch):
    """Every Legend I card drawn (the renderer's keyword arguments); the real image is still made."""
    seen = []

    async def no_icon():
        return None

    real = cards.render_legend_day

    def spy(**kw):
        seen.append(kw)
        return real(**kw)

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    monkeypatch.setattr(cards, "render_legend_day", spy)
    return seen


class Response:
    def __init__(self):
        self.deferred = None

    async def defer(self, **kw):
        self.deferred = kw

    def is_done(self):
        return self.deferred is not None


class Followup:
    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)


def click(bot, *, private=False, posted=NOW):
    """An interaction on a button that sits on a private (ephemeral) message or a shared one."""
    i = NS(
        client=bot,
        guild_id=None,
        command=None,
        response=Response(),
        followup=Followup(),
        message=NS(flags=NS(ephemeral=private), created_at=posted),
        edits=[],
    )

    async def edit(**kw):
        i.edits.append(kw)

    i.edit_original_response = edit
    return i


def ids(view):
    return [c.custom_id for c in view.children] if view else []


async def no_answer(tag):
    raise coc.Maintenance()


NO_API = NS(get_player=no_answer, http=None)


async def add_player(db, tag=TAG, name="Hero", league="Legend League I", day=TODAY):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
        "VALUES (?, ?, 18, 5000, ?, 'x')",
        (tag, name, league),
    )
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies) "
        "VALUES (?, ?, 's', 4990)",
        (tag, day),
    )


def test_toggle_target():
    assert cog.toggle_target(TODAY, TODAY, weekly=False) == (YESTERDAY, "Yesterday")
    assert cog.toggle_target(YESTERDAY, TODAY, weekly=False) == (TODAY, "Today")
    assert cog.toggle_target("2026-11-20", TODAY, weekly=False) == (TODAY, "Today")
    assert cog.toggle_target("2026-12-02", TODAY, weekly=True) == (YESTERDAY, "Last Week")
    assert cog.toggle_target("2026-11-25", TODAY, weekly=True) == (TODAY, "This Week")


@pytest.mark.parametrize(
    ("shown", "weekly", "target"),
    [
        (TODAY, True, (YESTERDAY, "Nov 29")),  # down from Legend League I: the day last week ended with
        (YESTERDAY, False, (TODAY, "This Week")),
        (TODAY, False, (YESTERDAY, "Last Week")),  # up into it
        (YESTERDAY, True, (TODAY, "Today")),
    ],
)
def test_after_a_change_of_league_the_toggle_says_what_it_opens(shown, weekly, target):
    """ "Last Week" opened a single day of it, its Monday on a Monday, and "This Week" one day."""
    assert cog.toggle_target(shown, TODAY, weekly=weekly, other=not weekly) == target


def test_day_card_items():
    def row(card, shown=TODAY, tag=TAG):
        return [i.custom_id for i in cog.day_card_items(tag, shown, card, TODAY)]

    day, week = cog.DayCard(None, None), cog.DayCard(None, None, weekly=True)
    assert row(day) == [f"lg:dc:80PPLLQQ2:{YESTERDAY}", f"lg:logs:80PPLLQQ2:{TODAY}"]
    assert row(day, shown=YESTERDAY) == [f"lg:dc:80PPLLQQ2:{TODAY}", f"lg:logs:80PPLLQQ2:{YESTERDAY}"]
    # Legend Logs under a week's grid has the week's last day.
    assert row(week) == [f"lg:dc:80PPLLQQ2:{YESTERDAY}", "lg:logs:80PPLLQQ2:2026-12-06"]
    assert row(week, shown="2026-11-25") == [f"lg:dc:80PPLLQQ2:{TODAY}", "lg:logs:80PPLLQQ2:2026-11-29"]
    assert row(cog.DayCard(None, None, live=True)) == [f"lg:dcl:80PPLLQQ2:{YESTERDAY}"]  # no season history
    assert row(cog.DayCard(None, None, live=True, weekly=True)) == []  # the log can't reach last week
    assert row(cog.DayCard(None, None), tag="#A") == []  # not a real tag: no buttons rather than an error
    assert cog.day_card_view(TAG, TODAY, cog.DayCard(None, None, live=True, weekly=True), TODAY) is None
    labels = [i.item.label for i in cog.day_card_items(TAG, TODAY, cog.DayCard(None, None), TODAY)]
    assert labels == ["Yesterday", "Legend Logs"]


@pytest.mark.parametrize(
    "item",
    [
        cog.LegendDayButton(TAG, TODAY),
        cog.OpponentDayButton(OPP, TODAY),
        cog.DayCardToggle(TAG, TODAY),
        cog.DayCardToggle(TAG, TODAY, live=True),
        cog.LegendLogsButton(TAG),
        cog.LegendLogsButton(TAG, TODAY),
        cog.LegendWeekButton(TAG, TODAY),
    ],
)
async def test_buttons_survive_a_restart(clock, item):
    again = await rebuilt(item)
    assert again.custom_id == item.custom_id and len(item.custom_id) <= 100


async def rebuilt(item):
    """From the custom_id and the button on the message, as discord.py does for every press."""
    match = type(item).__discord_ui_compiled_template__.fullmatch(item.custom_id)
    return await type(item).from_custom_id(None, item.item, match)


@pytest.mark.parametrize(
    ("label", "day", "opens"),
    [
        ("Today", YESTERDAY, TODAY),
        ("This Week", "2026-11-25", TODAY),
        ("Yesterday", YESTERDAY, YESTERDAY),
        ("Last Week", "2026-11-20", "2026-11-20"),
    ],
)
async def test_today_under_an_older_message_is_today(clock, label, day, opens):
    """It opened the day its message was posted on: at 00:12 in New York, yesterday."""
    assert (await rebuilt(cog.DayCardToggle(TAG, day, label=label))).day == opens


async def test_today_under_older_logs_is_today(clock, monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: NOW - timedelta(days=1))
    today, armies = (cog.LegendViewButton(view, TAG, YESTERDAY) for view in ("day", "def"))
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    assert (await rebuilt(today)).day == TODAY
    assert (await rebuilt(armies)).day == YESTERDAY  # they don't say which day they're of
    this_season = cog.LegendViewButton("season", TAG, YESTERDAY, label="This season")
    assert (await rebuilt(this_season)).day == TODAY
    for weekly, label in ((False, "Nov 29"), (True, "Week of Nov 23")):
        named = cog.LegendViewButton("day", TAG, YESTERDAY, weekly=weekly)
        assert named.item.label == label and (await rebuilt(named)).day == YESTERDAY


async def test_last_season_is_the_one_that_is_over_by_now(clock):
    """Under a history from the season's last evening it led to the season before that one."""
    button = cog.LegendViewButton("season", TAG, "2026-11-01", label="Last season")
    assert (await rebuilt(button)).day == YESTERDAY


async def test_legend_day_button_replies_privately(db, clock, drawn):
    await add_player(db)
    inter = click(NS(db=db))
    await cog.LegendDayButton(TAG, TODAY).callback(inter)
    assert inter.response.deferred == {"ephemeral": True, "thinking": True}
    [msg] = inter.followup.sent
    assert msg["ephemeral"] and msg["file"].filename == "legend-day.png"
    assert ids(msg["view"]) == [f"lg:dc:80PPLLQQ2:{YESTERDAY}", f"lg:logs:80PPLLQQ2:{TODAY}"]
    assert (drawn[-1]["player_name"], drawn[-1]["today"]) == ("Hero", True)


async def test_toggle_switches_a_private_reply_in_place(db, clock, drawn):
    await add_player(db, day=YESTERDAY)
    inter = click(NS(db=db, coc=NO_API), private=True)
    await cog.DayCardToggle(TAG, YESTERDAY).callback(inter)
    assert inter.response.deferred == {} and not inter.followup.sent
    [edit] = inter.edits
    assert edit["attachments"][0].filename == "legend-day.png"
    assert edit["content"] is None and edit["embed"] is None
    assert ids(edit["view"])[0] == f"lg:dc:80PPLLQQ2:{TODAY}"  # and back to today
    assert (drawn[-1]["day"], drawn[-1]["today"]) == (YESTERDAY, False)


async def test_toggle_on_a_shared_message_answers_privately(db, clock, drawn):
    """On a reminder or a public /legends day the message stays as everyone else sees it."""
    await add_player(db, day=YESTERDAY)
    inter = click(NS(db=db, coc=NO_API), private=False)
    await cog.DayCardToggle(TAG, YESTERDAY).callback(inter)
    assert not inter.edits
    [msg] = inter.followup.sent
    assert msg["ephemeral"] and msg["file"].filename == "legend-day.png"


async def test_a_day_recorded_only_in_part_says_so(db, clock, drawn):
    """#TAG left the clans during the day: it ends where the nightly ranking read them, which isn't
    where the battles seen until then lead."""

    async def shown(day=YESTERDAY):
        inter = click(NS(db=db, coc=NO_API))
        await cog.LegendDayButton(TAG, day).callback(inter)
        return inter.followup.sent[0].get("content")

    await add_player(db, name="Al*ce", day=YESTERDAY)  # began at 4990
    await attacks(db, 1, day=YESTERDAY)
    await db.execute("UPDATE legend_days SET end_trophies = 5030")
    assert await shown() is None  # where the battles lead
    await db.execute("UPDATE legend_days SET end_trophies = 5012")
    assert await shown() == "ℹ️ Only part of this day was recorded for **Al\\*ce**."
    embed, _ = await cog.render_legend_view(NS(db=db, coc=NO_API), None, "day", TAG, YESTERDAY)
    assert embed.description.startswith("ℹ️ Only part of this day was recorded for **Al\\*ce**.\n")
    await db.execute("UPDATE legend_days SET start_trophies = 0, end_trophies = 97")
    assert await shown() is None  # a league below Legend I: that's the week's count
    await db.execute("UPDATE legend_days SET start_trophies = 4990, end_trophies = 5012")
    # Followed on the next day too, or not over yet: the bot saw all of it.
    await db.execute("INSERT INTO legend_days SELECT player_tag, ?, 's', 5000, 5000 FROM players", (TODAY,))
    assert (await shown(), await shown(TODAY)) == (None, None)


async def test_today_has_no_note_while_its_battles_dont_add_up(db, clock):
    """The trophies are read before the battle log, so they can be ahead of the battles on record."""
    await add_player(db)  # began at 4990
    await db.execute("UPDATE legend_days SET end_trophies = 5030")
    assert (await cog.stored_day_card(NS(db=db), TAG, TODAY, None)).note is None


async def test_a_week_has_no_note_about_one_of_its_days(db, clock):
    """#TAG fell out of Legend I since: its card has the whole week, no day the note could mean."""
    await add_player(db, league="Legend League II", day=YESTERDAY)
    await db.execute("UPDATE legend_days SET end_trophies = 5012")
    card = await cog.stored_day_card(NS(db=db), TAG, YESTERDAY, None)
    assert (card.weekly, card.note) == (True, None)


@pytest.fixture
def logs_of(db, monkeypatch):
    """Presses a Legend Logs button on a message of ``posted``: the answer."""

    async def fake_view(bot, guild_id, view, tag, day, **_):
        return discord.Embed(title=f"{view} {tag} {day}"), None

    async def press(button, posted=NOW):
        inter = click(NS(db=db, coc=fake_coc([])), posted=posted)
        await (await rebuilt(button)).callback(inter)
        [msg] = inter.followup.sent
        return msg

    monkeypatch.setattr(cog, "render_legend_view", fake_view)
    return press


async def test_legend_logs_button(db, clock, logs_of):
    await add_player(db, day=YESTERDAY)
    await db.execute("UPDATE legend_days SET season_id = '2026-11-02'")
    msg = await logs_of(cog.LegendLogsButton(TAG, TODAY))
    # Opens where /legends logs does: the season's history, with today a click away.
    assert msg["ephemeral"] and msg["embed"].title == f"season {TAG} {TODAY}"
    assert ids(msg["view"])[:2] == [f"lg:v:day:80PPLLQQ2:{TODAY}", f"lg:v:season:80PPLLQQ2:{TODAY}"]
    assert ids(msg["view"])[4:] == [f"lg:v:season:80PPLLQQ2:{YESTERDAY}"]  # and the season before it


@pytest.mark.parametrize(
    ("day", "opens"),
    [
        (YESTERDAY, YESTERDAY),  # the last day of the season before
        ("2026-11-10", "2026-11-10"),
        ("2026-12-06", TODAY),  # under the grid of the running week, which ends on Sunday
    ],
)
async def test_legend_logs_stay_with_the_day_of_the_card(clock, logs_of, day, opens):
    """They opened the season of now, and Defense Armies in it the armies of today."""
    msg = await logs_of(cog.LegendLogsButton(TAG, day))
    assert msg["embed"].title == f"season {TAG} {opens}"
    assert ids(msg["view"])[2] == f"lg:v:def:80PPLLQQ2:{opens}"


@pytest.mark.parametrize(
    ("posted", "now", "opens"),
    [
        ("2026-11-30T04:10", "2026-11-30T05:05", YESTERDAY),  # a reminder of the season's last hour
        ("2026-11-10T12:00", "2026-11-30T18:00", YESTERDAY),
        ("2026-11-30T12:00", "2026-12-10T18:00", "2026-12-10"),  # the season is still on
    ],
)
async def test_legend_logs_from_before_their_button_had_a_day(monkeypatch, logs_of, posted, now, opens):
    """They go by the date of their message: once its season has ended, they open how it ended."""
    posted, now = (datetime.fromisoformat(when).replace(tzinfo=UTC) for when in (posted, now))
    monkeypatch.setattr(cog, "_now", lambda: now)
    msg = await logs_of(cog.LegendLogsButton(TAG), posted)
    assert msg["embed"].title == f"season {TAG} {opens}"


# ------------------------------------------------------------------ Opponent Day


class FakeHttp:
    base_url = "https://api.test/v1"

    def __init__(self, items):
        self.items, self.calls = items, 0

    async def request(self, route):
        self.calls += 1
        return {"items": self.items}


def api_battle(when, *, attack=True, stars=3, pct=100, kind="legend"):
    return {
        "battleTimestamp": datetime.fromisoformat(when).strftime("%Y%m%dT%H%M%S.000Z"),
        "battleType": kind,
        "attack": attack,
        "opponentPlayerTag": TAG,
        "opponentName": "Hero",
        "opponentTownHallLevel": 17,
        "stars": stars,
        "destructionPercentage": pct,
    }


def fake_coc(items, *, league="Legend League I", trophies=5035):
    async def get_player(tag):
        return NS(tag=tag, name="덴컨", trophies=trophies, _raw_data={"leagueTier": {"name": league}})

    return NS(get_player=get_player, http=FakeHttp(items))


async def test_opponent_day_reads_untracked_players_live(db, clock, drawn):
    items = [
        api_battle("2026-11-30T17:00", stars=1, pct=71),  # +12
        api_battle("2026-11-30T09:00", kind="homeVillage"),
        api_battle("2026-11-30T08:00", attack=False),  # -40
        api_battle("2026-11-29T20:00", stars=2, pct=80),  # yesterday
    ]
    bot = NS(db=db, coc=fake_coc(items, trophies=4972))
    inter = click(bot)
    await cog.OpponentDayButton(OPP, TODAY).callback(inter)
    [msg] = inter.followup.sent
    assert msg["ephemeral"] and msg["file"].filename == "legend-day.png"
    assert "content" not in msg  # the log reaches back past the reset: nothing is missing
    kw = drawn[-1]
    assert (kw["player_name"], kw["today"], kw["trophies"]) == ("덴컨", True, 4972)
    assert [b.trophies for b in kw["attacks"]] == [12] and [b.trophies for b in kw["defenses"]] == [-40]
    assert kw["eod"] == 4972 - (12 - 40)  # what the day started from, worked out from its battles
    assert ids(msg["view"]) == [f"lg:dcl:8QQLLGGR0:{YESTERDAY}"]  # Yesterday, but no Legend Logs
    for table in ("players", "legend_events", "legend_days"):
        assert await db.fetchval(f"SELECT COUNT(*) FROM {table}") == 0  # nothing about them is stored


async def test_live_yesterday(db, monkeypatch, drawn):
    monkeypatch.setattr(cog, "_now", lambda: NOW + timedelta(days=1))
    items = [api_battle("2026-12-01T17:00", stars=1, pct=71), api_battle("2026-11-30T20:00", stars=2, pct=80)]
    inter = click(NS(db=db, coc=fake_coc(items)), private=True)
    await cog.DayCardToggle(OPP, TODAY, live=True).callback(inter)
    kw = drawn[-1]
    assert (kw["day"], kw["today"]) == (TODAY, False)
    assert [b.trophies for b in kw["attacks"]] == [26]
    assert kw["eod"] == kw["trophies"] == 5035 - 12  # yesterday ended where today started
    assert kw["bod"] == 5035 - 12 - 26
    assert ids(inter.edits[0]["view"]) == [f"lg:dcl:{OPP[1:]}:2026-12-01"]


def short_day_items(day=YESTERDAY, before="2026-11-28"):
    """short_day() as the API sends it."""
    log = [api_battle(f"{before}T{6 + i:02d}:00", attack=False, stars=2, pct=80) for i in range(8)]
    log += [api_battle(f"{day}T06:00"), api_battle(f"{day}T07:00")]
    log += [api_battle(f"{day}T{8 + i:02d}:00", attack=False, stars=1, pct=71) for i in range(6)]
    return list(reversed(log))


async def test_live_past_day_shows_its_auto_defenses(db, clock, drawn):
    """Sunday ran 2 defenses short: its card shows the game's two Auto Defense rows. ClashHero's
    ranking read its count before the reset, so its end loses them and takes its place again, on
    Sunday's card and as EOD on today's."""
    await ranks.store_full_ranking(db, YESTERDAY, [(OPP, 2, 4990), ("#X", 1, 5100), ("#Y", 3, 4970)])
    await ranks.store_full_ranking(db, "2026-11-28", [(OPP, 7, 4990 - 80 + 72)])
    inter = click(NS(db=db, coc=fake_coc(short_day_items())), private=True)
    await cog.DayCardToggle(OPP, YESTERDAY, live=True).callback(inter)
    kw = drawn[-1]
    assert [(b.trophies, b.autofill) for b in kw["defenses"]] == [(-12, False)] * 6 + [(-20, True)] * 2
    assert (kw["eod"], kw["eod_rank"]) == (4950, 3)  # 4990 - 40: behind #Y now
    assert (kw["bod"], kw["bod_rank"]) == (4982, 7)

    inter = click(NS(db=db, coc=fake_coc(short_day_items())))
    await cog.OpponentDayButton(OPP, TODAY).callback(inter)
    assert (drawn[-1]["eod"], drawn[-1]["eod_rank"]) == (4950, 3)  # today: yesterday's end


async def test_a_seasons_official_final_has_the_auto_defenses_already(db, clock, drawn):
    """Sunday was the season's last day. The game's final ranking has the trophies from after the reset, so
    nothing comes off them."""
    await ranks.store_full_ranking(db, YESTERDAY, [(OPP, 2, 4990), ("#X", 1, 5100)])
    await ranks.store_season_finishes(
        db, "v2-2026-11-23T05:00:00Z", [{"tag": OPP, "rank": 2345, "trophies": 4966}]
    )
    inter = click(NS(db=db, coc=fake_coc(short_day_items())), private=True)
    await cog.DayCardToggle(OPP, YESTERDAY, live=True).callback(inter)
    assert (drawn[-1]["eod"], drawn[-1]["eod_rank"]) == (4966, 2345)


async def test_partial_battle_log_says_so(db, clock, drawn):
    items = [api_battle("2026-11-30T12:00", kind="homeVillage")] * BATTLE_LOG_SIZE
    inter = click(NS(db=db, coc=fake_coc(items)))
    await cog.OpponentDayButton(OPP, TODAY).callback(inter)
    [msg] = inter.followup.sent
    assert msg["content"] == "ℹ️ Only part of this day is still in **덴컨**'s battle log."


def log_of(days, kind="legend"):
    """A log with so many attacks and as many defenses on each day (from 06:00, one of each an hour)."""
    return [
        api_battle(f"{day}T{6 + i:02d}:00", attack=attack, kind=kind)
        for day, n in days.items()
        for i in range(n)
        for attack in (True, False)
    ]


async def test_a_cut_off_day_says_so(db, clock, drawn):
    """The API lists the last 16 attacks and 16 defenses: two whole days, but only a part of the one
    before when there are battles since."""

    async def notes(log, *days):
        bot = NS(db=db, coc=fake_coc(log_of(log)))
        return [(await cog.live_day_card(bot, OPP, day, None)).note for day in days]

    assert await notes({TODAY: 8, YESTERDAY: 8}, TODAY, YESTERDAY) == [None, None]
    log = {TODAY: 6, YESTERDAY: 8, "2026-11-28": 2}
    assert await notes(log, YESTERDAY, "2026-11-28") == [
        None,
        "ℹ️ Only part of this day is still in **덴컨**'s battle log.",
    ]


@pytest.fixture
def week_card(monkeypatch):
    """What each weekly card was drawn from."""
    seen = []

    async def no_icon():
        return None

    real = cards.render_ranked_week
    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    monkeypatch.setattr(cards, "render_ranked_week", lambda **kw: seen.append(kw) or real(**kw))
    return seen


async def live_week(db, items, trophies):
    bot = NS(db=db, coc=fake_coc(items, league="Legend League II", trophies=trophies))
    return await cog.live_day_card(bot, OPP, TODAY, None)


def ranked_items(attacks, defenses, day=TODAY):
    """3-star attacks (+40) and defenses against 86% with 2 stars (+12) below Legend League I."""
    log = [api_battle(f"{day}T06:{i:02d}", kind="ranked") for i in range(attacks)]
    return log + [
        api_battle(f"{day}T07:{i:02d}", kind="ranked", attack=False, stars=2, pct=86) for i in range(defenses)
    ]


async def test_a_cut_off_week_has_the_real_total_and_says_so(db, clock, week_card):
    """28 attacks and 20 defenses made 1,360 trophies. The log still has 16 and 16 of them, which read
    "Total: 832" as if that were all."""
    card = await live_week(db, ranked_items(16, 16), trophies=1360)
    assert week_card[-1]["trophies"] == 1360
    assert card.note == "ℹ️ Only part of this week is still in **덴컨**'s battle log."


async def test_a_whole_week_needs_no_note(db, clock, week_card):
    card = await live_week(db, ranked_items(10, 6), trophies=472)
    assert week_card[-1]["trophies"] == 472 and card.note is None


async def test_16_attacks_that_make_the_total_are_all_of_them(db, clock, week_card):
    """The log can't tell whether it had a 17th, the player's trophies can."""
    card = await live_week(db, ranked_items(16, 3), trophies=676)
    assert week_card[-1]["trophies"] == 676 and card.note is None


async def test_live_weekly_opponent(db, clock, monkeypatch):
    async def no_icon():
        return None

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    items = [api_battle("2026-11-30T17:00", kind="ranked", stars=2, pct=80)]
    inter = click(NS(db=db, coc=fake_coc(items, league="Legend League II")))
    await cog.OpponentDayButton(OPP, TODAY).callback(inter)
    [msg] = inter.followup.sent
    assert msg["file"].filename == "ranked-week.png" and "view" not in msg  # no toggle, no history


async def test_opponent_day_uses_records_when_tracked(db, clock, drawn):
    await add_player(db, tag=OPP, name="Tracked")
    inter = click(NS(db=db, coc=None))  # any API call would fail
    await cog.OpponentDayButton(OPP, TODAY).callback(inter)
    [msg] = inter.followup.sent
    assert drawn[-1]["player_name"] == "Tracked"
    assert ids(msg["view"])[-1] == f"lg:logs:8QQLLGGR0:{TODAY}"


async def test_opponent_day_during_maintenance(db, clock):
    inter = click(NS(db=db, coc=NO_API))
    await cog.OpponentDayButton(OPP, TODAY).callback(inter)
    [msg] = inter.followup.sent
    assert msg["ephemeral"] and "maintenance" in msg["embed"].description


# ------------------------------------------------------------------ one-hour reminder

DUE = datetime(2026, 12, 1, 4, 5, tzinfo=UTC)  # 55 minutes before Tuesday's reset
DUE_DAY = "2026-11-30"


async def attacks(db, n, tag=TAG, day=DUE_DAY):
    for i in range(n):
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at) VALUES (?, ?, 's', 'attack', 40, 5000, ?)",
            (tag, day, f"{day}T{10 + i:02d}:00:00+00:00"),
        )


class Sent:
    """Records DMs and channel posts instead of sending them."""

    def __init__(self, monkeypatch):
        self.dms, self.posts = [], []

        async def dm(bot, user_id, *, embed, view=None, file=None, what="message", **kw):
            self.dms.append(NS(user_id=user_id, embed=embed, view=view, file=file, what=what))
            return True

        async def post(bot, channel_id, *, content=None, embed=None, view=None, file=None, **kw):
            self.posts.append(NS(channel_id=channel_id, content=content, embed=embed, view=view, file=file))

        monkeypatch.setattr(cog, "send_dm", dm)
        monkeypatch.setattr(cog, "send_to_channel", post)


@pytest.fixture
def sent(monkeypatch, drawn):
    return Sent(monkeypatch)


async def reminders(db, now=DUE, guild=None):
    """The bot's round at that moment."""
    legends = cog.Legends(NS(db=db, get_guild=lambda gid: guild))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cog, "_now", lambda: now)
        await legends.reminder_loop.coro(legends)


async def test_reminder_dm_when_attacks_are_left(db, sent):
    await add_player(db, day=DUE_DAY)
    await attacks(db, 5)
    await _sub(db, player=TAG, user=10)
    await reminders(db)
    [dm] = sent.dms
    assert dm.user_id == 10 and dm.what == "legend reminder"
    reset = int(datetime(2026, 12, 1, 5, tzinfo=UTC).timestamp())
    assert dm.embed.description.split("\n") == [
        "⚔️ **3** of **8** attacks left",
        f"⏱️ Legend day reset: <t:{reset}:R>",
    ]
    assert dm.embed.title == f"Hero ({TAG})"
    assert dm.file.filename == "legend-day.png" and dm.embed.image.url == "attachment://legend-day.png"
    assert ids(dm.view) == [f"lg:dc:80PPLLQQ2:{YESTERDAY}", f"lg:logs:80PPLLQQ2:{DUE_DAY}"]


async def test_reminder_goes_out_once(db, sent):
    await add_player(db, day=DUE_DAY)
    await _sub(db, player=TAG)
    await reminders(db)
    await reminders(db, DUE + timedelta(minutes=5))  # the next minute, or after a restart
    assert len(sent.dms) == 1


async def test_no_reminder_when_done_or_off_or_not_due(db, sent):
    await add_player(db, day=DUE_DAY)
    await attacks(db, 8)
    await _sub(db, player=TAG)  # all 8 attacks done
    await _sub(db, player="#P", reminder=False)
    await reminders(db)
    await reminders(db, DUE - timedelta(hours=3))
    assert sent.dms == [] and sent.posts == []


async def test_reminder_in_a_channel_mentions_the_linked_account(db, sent):
    await add_player(db, day=DUE_DAY)
    await _sub(db, player=TAG, user=10, channel=55)
    await reminders(db)
    await db.execute("INSERT INTO player_links (player_tag, discord_user_id) VALUES (?, 77)", (TAG,))
    await reminders(db, DUE.replace(day=2))  # the next day
    first, second = sent.posts
    assert (first.channel_id, first.content) == (55, None)  # nobody linked: no mention
    assert second.content == "<@77>"  # not the subscriber (10)


async def test_reminder_in_a_channel_mentions_nobody_who_isnt_on_the_server(db, sent):
    """The post names the player already."""
    await add_player(db, day=DUE_DAY)
    await _sub(db, player=TAG, user=10, channel=55)
    await db.link_player(TAG, 77)
    await reminders(db, guild=FakeGuild(without=[77]))
    [post] = sent.posts
    assert post.content is None and post.embed.title == f"Hero ({TAG})"


async def test_weekly_tier_reminder(db, sent, monkeypatch):
    async def no_icon():
        return None

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", no_icon)
    await add_player(db, league="Legend League II", day="2026-11-29")
    await db.execute("INSERT INTO player_names VALUES (?, 'Hero', '2026-11-01T12:00:00+00:00')", (TAG,))
    await attacks(db, 26, day="2026-11-27")
    await _sub(db, player=TAG)
    week_end = datetime(2026, 11, 30, 5, tzinfo=UTC)
    await reminders(db, week_end - timedelta(minutes=50))
    [dm] = sent.dms
    assert dm.embed.description.split("\n") == [
        "⚔️ **4** of **30** attacks left",
        f"⏱️ End of the ranked week: <t:{int(week_end.timestamp())}:R>",
    ]
    assert dm.file.filename == "ranked-week.png"


async def test_a_weekly_reminder_doesnt_count_too_exactly_when_battles_are_missing(db, sent):
    """Somebody who was done read that 14 attacks are left. The card says already that some are missing."""
    await week.joined_midweek(db)
    await _sub(db, player=week.TAG)
    await reminders(db, SEASON_END - timedelta(minutes=50))
    [dm] = sent.dms
    assert dm.embed.description.split("\n")[::2] == [
        "⚔️ At most **14** of **30** attacks left",
        f"-# {week.BATTLES_MISSING}",
    ]


SEASON_END = datetime(2026, 12, 28, 5, tzinfo=UTC)  # a Monday: the ranked week ends with it


@pytest.mark.parametrize(
    ("league", "ends", "says"),
    [
        ("Legend League I", SEASON_END - timedelta(days=1), "Legend day reset"),
        ("Legend League I", SEASON_END, "End of the legend season"),
        ("Legend League II", SEASON_END - timedelta(days=7), "End of the ranked week"),
        ("Legend League II", SEASON_END, "End of the ranked week"),  # the season is Legend League I's
    ],
)
async def test_a_reminder_says_what_ends_for_the_player(db, sent, league, ends, says):
    """In words that are still right when somebody reads it the next morning."""
    await add_player(db, league=league, day=(ends - timedelta(days=1)).date().isoformat())
    await _sub(db, player=TAG)
    await reminders(db, ends - timedelta(minutes=55))
    [dm] = sent.dms
    assert dm.embed.description.split("\n")[1] == f"⏱️ {says}: <t:{int(ends.timestamp())}:R>"


async def test_reminder_only_subscription_gets_no_battle_alerts(db, sent):
    await repo.add_subscription(
        db,
        guild_id=None,
        user_id=1,
        player_tag=TAG,
        attacks=False,
        defenses=False,
        reminder=True,
        created_by=1,
    )
    event = NS(
        player_tag=TAG,
        name="Hero",
        clan_tag=None,
        kind="attack",
        trophies=40,
        trophies_after=5040,
        occurred_at=NOW,
        legend_day=TODAY,
        event_id=None,
        opponent_tag=None,
        opponent_name=None,
        opponent_th=None,
        stars=None,
        destruction=None,
        battle_type="legend",
        army_share_code=None,
    )
    await cog.Legends(NS(db=db)).on_clash_legend_battle(event)
    assert sent.dms == [] and sent.posts == []
