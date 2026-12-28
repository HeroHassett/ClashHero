"""Legend days that add up: every battle once and on its own day, no invented ones, and the right start, end
and totals, however late the battle log, the trophy count or the bot's own read is."""

import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import aiohttp
import pytest
from test_collector import FakeHttp, battle, setup  # noqa: F401
from test_legend_rules import ranked_player

from clashhero.cogs import legends as cog
from clashhero.repos import ranks, todo
from clashhero.repos.legends import board_entries, day_stats
from clashhero.services.battlelog import Cursor, parse_battles
from clashhero.services.legend_days import Days

ONE, TWO = "Legend League I", "Legend League II"


def utc(text):
    """``"12-08 10:00"`` or ``"12-08 05:00:40"``, in 2026."""
    return datetime.fromisoformat(f"2026-{text}").replace(tzinfo=UTC)


def next_day(day):
    return f"{utc(f'{day} 12:00') + timedelta(days=1):%m-%d}"


def hit(when, worth, *, attack=True, kind="legend"):
    """A battle that ended at ``when`` and is worth ``worth`` trophies by the game's rule (40, 16-32,
    5-15, or 0 for a base that held)."""
    if worth == 0:
        stars, pct = 0, 30
    elif worth == 40:
        stars, pct = 3, 100
    elif worth >= 16:
        stars, pct = 2, 50 + 3 * (worth - 16)
    else:
        stars, pct = 1, 1 + 9 * (worth - 5)
    stamp = f"{utc(when):%Y%m%dT%H%M%S}.000Z"
    return battle(stamp, attack, "#" + stamp[4:15].replace("T", "P"), kind, stars, pct)


def attacks(day, n, *, hour=10, worth=40, **kw):
    """``n`` attacks, three minutes apart, from ``hour`` UTC on ``day``."""
    return [hit(f"{day} {hour:02d}:{3 * i:02d}", worth, **kw) for i in range(n)]


def defenses(day, n, *, hour=12, worth=26, **kw):
    """``n`` defenses, five minutes apart, from ``hour`` UTC on ``day``."""
    return [hit(f"{day} {hour:02d}:{5 * i:02d}", worth, attack=False, **kw) for i in range(n)]


def worth(b):
    """What a battle made by :func:`hit` changes in Legend League I."""
    stars, pct = b["stars"], b["destructionPercentage"]
    got = {3: 40, 2: 16 + (pct - 50) // 3, 1: 5 + (pct - 1) // 9, 0: 0}[stars]
    return got if b["attack"] else -got


class Game:
    """Alice's account as the API shows it, and the bot that reads it."""

    def __init__(self, bot, coc, col):
        self.bot, self.coc, self.col = bot, coc, col
        self.count, self.league = 5000, ONE
        self.log = [battle("20261110T120000.000Z", kind="homeVillage")]
        coc.http = FakeHttp()

    async def read(self, when, count=None, *new, league=None):
        """The bot reads the account at ``when``: the count now shown, and the battles new in the log
        (which keeps the last 16 ranked attacks and the last 16 defenses)."""
        self.count = self.count if count is None else count
        self.league = league or self.league
        self.log += new
        listed = sorted(self.log, key=lambda b: b["battleTimestamp"], reverse=True)
        ranked = [b for b in listed if b["battleType"] != "homeVillage"]
        cut = [b for side in (True, False) for b in [r for r in ranked if r["attack"] is side][16:]]
        self.coc.http.items = [b for b in listed if b not in cut]
        self.coc.player = ranked_player(self.count, self.league)
        await self.col._poll_player("#A", utc(when))

    async def keep_reading(self, first, last, every=5):
        """Nothing changes from ``first`` to ``last``: the bot reads the account every few minutes."""
        at, end = utc(first), utc(last)
        while at <= end:
            await self.read(f"{at:%m-%d %H:%M}")
            at += timedelta(minutes=every)

    async def follow(self, day, start=5000, *, attacks=(), defenses=()):
        """The bot reads Alice through ``day``, which began at ``start``, until 04:50."""
        await self.read(f"{day} 05:30", start)
        battles = [*attacks, *defenses]
        await self.read(f"{next_day(day)} 04:50", start + sum(map(worth, battles)), *battles)

    async def day(self, day):
        """(start, end) as stored, or None."""
        row = await self.bot.db.fetchone(
            "SELECT * FROM legend_days WHERE player_tag = '#A' AND legend_day = ?", (f"2026-{day}",)
        )
        return (row["start_trophies"], row["end_trophies"]) if row else None

    async def _rows(self, day):
        return await self.bot.db.fetchall(
            "SELECT * FROM legend_events WHERE legend_day = ? "
            "ORDER BY battle_type IS 'autofill', occurred_at, id",
            (f"2026-{day}",),
        )

    async def battles(self, day):
        """The day's stored battles: (kind, trophies), in order, then the auto defenses as "auto"."""
        return [
            ("auto" if r["battle_type"] == "autofill" else r["kind"], r["trophies"])
            for r in await self._rows(day)
        ]

    async def totals(self, day):
        return [r["trophies_after"] for r in await self._rows(day)]

    async def invented(self):
        return await self.bot.db.fetchval("SELECT COUNT(*) FROM legend_events WHERE battle_type IS NULL")

    def alerts(self):
        """(kind, trophies, new total) of every battle alert sent."""
        sent = [e for name, e in self.bot.events if name == "clash_legend_battle"]
        return [(e.kind, e.trophies, e.trophies_after) for e in sent]


@pytest.fixture
def game(setup):  # noqa: F811
    return Game(*setup)


# ------------------------------------------------------------------ the count is behind the battle log


async def test_totals_are_right_while_the_count_is_one_battle_behind(game):
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:03", 5000, hit("12-08 10:02", 40))  # listed, but not counted yet
    await game.read("12-08 10:06", 5040, hit("12-08 10:05", 26))  # one behind
    await game.read("12-08 10:09", 5066)
    assert game.alerts() == [("attack", 40, 5040), ("attack", 26, 5066)]
    assert await game.totals("12-08") == [5040, 5066]
    assert await game.day("12-08") == (5000, 5066)


async def test_totals_are_right_while_the_count_is_two_battles_behind(game):
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:03", 5000, hit("12-08 10:02", 40))
    await game.read("12-08 10:06", 5000, hit("12-08 10:05", 26))
    await game.read("12-08 10:09", 5040, hit("12-08 10:08", 16, attack=False))
    await game.read("12-08 10:12", 5050)
    assert game.alerts() == [("attack", 40, 5040), ("attack", 26, 5066), ("defense", -16, 5050)]
    assert await game.totals("12-08") == [5040, 5066, 5050]
    assert await game.day("12-08") == (5000, 5050)


async def test_a_day_adds_up_at_every_read(game):
    """Also between two reads that bring the count up to date."""
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:11", 5000, hit("12-08 10:09", 40))
    assert await game.day("12-08") == (5000, 5040)
    await game.read("12-08 10:14", 5040, hit("12-08 10:13", 26))
    assert await game.day("12-08") == (5000, 5066)


async def test_a_count_behind_at_the_reset_leaves_both_days_right(game):
    """The last attack is listed at 05:01, and the count has it at 05:04: it's the ended day's, and the
    new day begins with it instead of getting an attack that never happened."""
    await game.follow("12-08", attacks=attacks("12-08", 7), defenses=defenses("12-08", 8))
    await game.read("12-09 05:01", None, hit("12-09 04:58", 40))
    await game.read("12-09 05:04", 5000 + 320 - 208)
    await game.keep_reading("12-09 05:05", "12-09 05:50")
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5112)
    assert await game.battles("12-09") == []
    assert game.alerts()[-1] == ("attack", 40, 5112)


async def test_a_battle_listed_after_a_newer_one_moves_its_total(game):
    """The defense was counted before the attack, but the log lists it 15 minutes later."""
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 5014, hit("12-08 10:05", 40))
    await game.read("12-08 10:20", 5014, hit("12-08 10:04", 26, attack=False))
    assert await game.battles("12-08") == [("defense", -26), ("attack", 40)]
    assert await game.totals("12-08") == [4974, 5014]
    assert await game.day("12-08") == (5000, 5014)


async def test_a_battle_listed_after_a_newer_one_is_told_once(game):
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 5014, hit("12-08 10:05", 40))
    await game.read("12-08 10:20", 5014, hit("12-08 10:04", 26, attack=False))
    await game.keep_reading("12-08 10:21", "12-08 11:10")
    assert [(kind, trophies) for kind, trophies, _ in game.alerts()] == [("attack", 40), ("defense", -26)]


async def test_a_count_45_minutes_late_brings_one_battle_and_one_alert(game):
    await game.read("12-08 12:00", 5000)
    await game.read("12-08 12:01", 5000, hit("12-08 12:00", 30, attack=False))
    await game.keep_reading("12-08 12:05", "12-08 12:45")
    await game.read("12-08 12:46", 4970)
    await game.keep_reading("12-08 12:50", "12-08 13:40")
    assert await game.battles("12-08") == [("defense", -30)]
    assert game.alerts() == [("defense", -30, 4970)]
    assert await game.day("12-08") == (5000, 4970)


async def test_a_count_45_minutes_late_at_the_reset_brings_no_battle(game):
    """Two defenses are missing as well: they're booked when the count shows everything at once."""
    await game.follow("12-08", attacks=attacks("12-08", 7), defenses=defenses("12-08", 6))
    await game.read("12-09 04:55", None, hit("12-09 04:54", 40))
    await game.keep_reading("12-09 05:01", "12-09 05:36")
    await game.read("12-09 05:39", 5000 + 320 - 8 * 26)
    await game.keep_reading("12-09 05:40", "12-09 06:20")
    day = [("attack", 40)] * 7 + [("defense", -26)] * 6 + [("attack", 40), ("auto", -26), ("auto", -26)]
    assert await game.battles("12-08") == day and await game.battles("12-09") == []
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5112)
    assert len(game.alerts()) == 14


async def test_a_held_base_never_takes_another_battles_trophies(game):
    """An attack on Alice without a star costs her nothing, also when the count just moved for a battle the
    log doesn't list yet."""
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 4974, hit("12-08 10:05", 0, attack=False))
    await game.read("12-08 10:17", 4974, hit("12-08 10:04", 26, attack=False))
    assert await game.battles("12-08") == [("defense", -26), ("defense", 0)]


async def test_a_battle_log_that_cant_be_read_invents_nothing(game):
    """The count moves while the log doesn't answer: the battle waits for it."""
    await game.read("12-08 10:00", 5000)
    working, game.coc.http.request = game.coc.http.request, _down
    await game.read("12-08 10:06", 5040, hit("12-08 10:05", 40))
    await game.read("12-08 10:07")
    game.coc.http.request = working
    await game.keep_reading("12-08 10:08", "12-08 11:00")
    assert await game.battles("12-08") == [("attack", 40)] and await game.invented() == 0
    assert game.alerts() == [("attack", 40, 5040)]


async def _down(route):
    raise aiohttp.ClientConnectionError("no answer")


async def test_a_battle_listed_an_hour_late_is_told_once(game):
    """After half an hour it is stored by what it changed, but people hear of it when the log has it."""
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 5030)
    await game.keep_reading("12-08 10:10", "12-08 11:00")
    assert await game.battles("12-08") == [("attack", 30)] and game.alerts() == []
    await game.read("12-08 11:12", 5030, hit("12-08 10:05", 30))
    assert await game.battles("12-08") == [("attack", 30)] and await game.invented() == 0
    assert game.alerts() == [("attack", 30, 5030)]


async def test_a_battle_is_told_once_it_is_stored(game, monkeypatch):
    """Saving a read can fail, as on a full disk. The next look at the log finds the battle again."""
    await game.read("12-08 10:00", 5000)
    conn = game.bot.db.conn
    with monkeypatch.context() as patch:
        patch.setattr(conn, "commit", _full)
        with pytest.raises(sqlite3.OperationalError):
            await game.read("12-08 10:06", 5040, hit("12-08 10:05", 40))
        with pytest.raises(sqlite3.OperationalError):
            await game.read("12-08 10:17")
    assert game.alerts() == [] and await game.battles("12-08") == []
    await game.keep_reading("12-08 10:18", "12-08 10:40")
    assert game.alerts() == [("attack", 40, 5040)] and await game.battles("12-08") == [("attack", 40)]


async def _full():
    raise sqlite3.OperationalError("database or disk is full")


# ------------------------------------------------------------------ which day a battle is on


@pytest.mark.parametrize(
    ("evening", "count", "ended", "day", "season"),
    [
        ("12-08", 5072, "12-09 05:00:40", "12-08", "2026-11-30"),  # a weekday
        ("12-13", 5072, "12-14 05:00:40", "12-13", "2026-11-30"),  # Monday's reset
        ("12-27", 5000, "12-28 05:00:40", "12-27", "2026-11-30"),  # the season change
        ("12-08", 5072, "12-09 05:08:00", "12-09", "2026-11-30"),  # the new day's first battle
    ],
)
async def test_an_attack_that_runs_over_the_reset_is_the_ended_days(game, evening, count, ended, day, season):
    """The battle log dates a battle by its end, and one begun at 04:59 is the eighth of its own day."""
    await game.follow(evening, attacks=attacks(evening, 7), defenses=defenses(evening, 8))
    morning = next_day(evening)
    await game.read(f"{morning} 05:01", count)
    await game.read(f"{morning} 05:12", count + (40 if count > 5000 else 0), hit(ended, 40))
    row = await game.bot.db.fetchone("SELECT * FROM legend_events ORDER BY occurred_at DESC, id DESC LIMIT 1")
    assert (row["legend_day"], row["season_id"]) == (f"2026-{day}", season)
    end = 5112 if day == evening else 5072
    assert await game.day(evening) == (5000, end)
    assert (await game.day(morning))[0] == (5000 if evening == "12-27" else end)


@pytest.mark.parametrize("last", ["attack at 04:57", "defense at 04:57", "attack over the reset"])
@pytest.mark.parametrize("listed_at", ["12-28 05:01", "12-28 05:03"])
@pytest.mark.parametrize("count_at", ["12-28 05:01", "12-28 05:12"])
async def test_a_seasons_last_minutes_are_kept(game, last, listed_at, count_at):
    """Read only after the season change, and the new count may come late as well."""
    late = {
        "attack at 04:57": hit("12-28 04:57", 40),
        "defense at 04:57": hit("12-28 04:57", 19, attack=False),
        "attack over the reset": hit("12-28 05:00:50", 40),
    }[last]
    await game.follow("12-27", attacks=attacks("12-27", 7), defenses=defenses("12-27", 7))
    for when in ("12-28 05:01", "12-28 05:03", "12-28 05:12", "12-28 05:50"):
        await game.read(when, 5000 if when >= count_at else None, *([late] if when == listed_at else []))
    before = 5000 + 7 * 40 - 7 * 26
    stats = await day_stats(game.bot.db, "#A", "2026-12-27")
    if late["attack"]:
        assert (len(stats.attacks), len(stats.defenses)) == (8, 8)
        assert await game.day("12-27") == (5000, before + 40 - 26)  # and one auto defense
    else:
        assert stats.defenses == [-26] * 7 + [-19]  # no auto defense in its place
        assert await game.day("12-27") == (5000, before - 19)
    assert await game.day("12-28") == (5000, 5000) and await game.battles("12-28") == []
    assert len(game.alerts()) == 15


# ------------------------------------------------------------------ auto defenses


async def test_auto_defenses_are_booked_when_the_count_drops_by_what_they_cost(game):
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 6))
    await game.read("12-09 05:01")
    await game.read("12-09 05:02", 5000 + 320 - 8 * 26)
    assert (await game.battles("12-08"))[-2:] == [("auto", -26), ("auto", -26)]
    assert await game.day("12-08") == (5000, 5112) and await game.day("12-09") == (5112, 5112)


async def test_another_drop_after_the_reset_still_waits_for_its_battle(game):
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 6))
    await game.read("12-09 05:01")
    await game.read("12-09 05:02", 5164 - 53)  # one more than two auto defenses cost
    await game.keep_reading("12-09 05:05", "12-09 05:30")
    assert ("auto", -27) not in await game.battles("12-08")
    await game.keep_reading("12-09 05:32", "12-09 05:40")
    assert (await game.battles("12-08"))[-2:] == [("auto", -27), ("auto", -26)]
    assert await game.day("12-08") == (5000, 5111) and await game.day("12-09") == (5111, 5111)


async def test_a_real_defense_listed_late_takes_an_auto_defenses_place(game):
    """Under 5,000 on a Monday the count can't say how many were filled in: with the last defense not listed
    yet, two are booked at first. Then one goes and the other is worked out again."""
    await game.follow("12-13", 4900, attacks=attacks("12-13", 2), defenses=defenses("12-13", 6))
    await game.read("12-14 05:01", 5000)
    assert (await game.battles("12-13"))[-2:] == [("auto", -26), ("auto", -26)]
    await game.read("12-14 05:12", 5000, hit("12-14 04:58", 9, attack=False))
    stats = await day_stats(game.bot.db, "#A", "2026-12-13")
    assert stats.defenses == [-26] * 6 + [-9, -23]  # (6 x 26 + 9) / 7 = 23.57
    assert await game.day("12-13") == (4900, 4980 - 6 * 26 - 9 - 23)
    assert await game.day("12-14") == (5000, 5000)


async def test_a_day_without_own_attacks_gets_its_auto_defenses(game):
    await game.follow("12-08", defenses=defenses("12-08", 6))
    await game.read("12-09 05:02", 5000 - 8 * 26)
    assert (await game.battles("12-08"))[-2:] == [("auto", -26), ("auto", -26)]


@pytest.mark.parametrize(("time", "posted"), [("05:24", False), ("05:25", True)])
async def test_the_daily_clan_summary_waits_for_the_auto_defenses(game, monkeypatch, time, posted):
    """The game takes them off one player after another, for about 20 minutes after the reset."""
    db, sent = game.bot.db, []

    async def send(_bot, clan_tag, _key, embed, **_):
        sent.append(clan_tag)

    monkeypatch.setattr(cog, "_now", lambda: utc(f"12-09 {time}"))
    monkeypatch.setattr(cog, "data_fresh", lambda *_: True)
    monkeypatch.setattr(cog, "send_clan_log", send)
    await db.set_clan_log(1, "#C", "legend_daily", 9)
    legends = cog.Legends(NS(db=db))
    await legends.daily_loop.coro(legends)
    assert sent == (["#C"] if posted else [])


# ------------------------------------------------------------------ normal battles


async def test_a_normal_win_doesnt_take_an_auto_defenses_place(game):
    """The profile counts won defenses outside the ranked leagues: that isn't a Legend defense."""
    await game.follow("12-08", attacks=attacks("12-08", 8), defenses=defenses("12-08", 7))
    game.coc.player.defense_wins = 1
    await game.col._poll_player("#A", utc("12-09 04:51"))
    await game.read("12-09 05:02", 5000 + 320 - 8 * 26)
    assert await game.battles("12-08") == [("attack", 40)] * 8 + [("defense", -26)] * 7 + [("auto", -26)]
    assert await game.day("12-08") == (5000, 5112)
    assert len(game.alerts()) == 15


# ------------------------------------------------------------------ the first days of a new player


async def rank(game, day, trophies):
    """The bot's own ranking of ``day``, read just before the reset, with Alice at ``trophies``."""
    others = [(f"#X{i}", 5900 - 10 * i) for i in range(300)]
    ranked = ranks.rank_by_trophies([("#A", trophies), *others])
    await ranks.store_full_ranking(game.bot.db, f"2026-{day}", ranked)


async def ranked(game, day):
    return await ranks.eod_trophies(game.bot.db, "#A", f"2026-{day}")


# Thursday Dec 10: 8 attacks and 8 defenses. Wednesday had as many, but the log only shows its last ones.
CUT = [*attacks("12-09", 8), *defenses("12-09", 8), *attacks("12-10", 8), *defenses("12-10", 8)]
TODAY = [*attacks("12-11", 3, hour=6), *defenses("12-11", 2, hour=7)]


async def test_a_day_the_log_shows_in_part_isnt_stored(game):
    await rank(game, "12-09", 5112)
    game.log += CUT + TODAY
    await game.read("12-11 12:00", 5224 + 120 - 52)
    assert await game.day("12-11") == (5224, 5292) and await game.day("12-10") == (5112, 5224)
    assert await game.day("12-09") is None and await game.battles("12-09") == []
    assert await ranked(game, "12-09") == 5112  # the right number the ranking had


async def test_later_reads_leave_the_cut_off_day_out_too(game):
    game.log += CUT + TODAY
    await game.read("12-11 12:00", 5224 + 120 - 52)
    await game.read("12-11 13:01", 5332, hit("12-11 13:00", 40))
    await game.read("12-12 05:03", 5332 - 6 * 26)
    assert await game.battles("12-09") == [] and await game.day("12-09") is None
    assert await game.day("12-11") == (5224, 5332 - 6 * 26)


async def test_a_first_look_adds_the_auto_defenses_of_the_days_before(game):
    """The log lists the real defenses only. Dec 10's two auto defenses cost the average of its 6 real ones
    and Dec 9's 4."""
    game.log += [*defenses("12-09", 4, worth=16), *attacks("12-10", 8), *defenses("12-10", 6), *TODAY]
    await game.read("12-11 12:00", 5000 + 68)
    assert await game.day("12-11") == (5000, 5068)
    assert (await game.battles("12-10"))[-2:] == [("auto", -22), ("auto", -22)]  # 220 / 10
    assert await game.day("12-10") == (5000 + 44 + 6 * 26 - 320, 5000)
    assert await game.battles("12-09") == [("defense", -16)] * 4 + [("auto", -16)] * 4


async def test_a_first_look_on_monday_takes_sundays_end_from_the_ranking(game):
    """Monday began at 5000 whatever Sunday ended with, but the bot's own ranking read Sunday's count."""
    await rank(game, "12-13", 4872)
    game.log += [*attacks("12-13", 4), *defenses("12-13", 6)]
    await game.read("12-14 12:00", 5040, hit("12-14 09:00", 40))
    assert await game.day("12-14") == (5000, 5040)
    assert (await game.battles("12-13"))[-2:] == [("auto", -26), ("auto", -26)]
    assert await game.day("12-13") == (4872 - 160 + 6 * 26, 4872 - 52)
    assert await ranked(game, "12-13") == 4872 - 52


async def test_a_first_look_with_a_ranking_that_was_read_after_the_reset_too(game):
    """Dec 10's two auto defenses are in its second count, not in its first. The count of now is behind."""
    await rank(game, "12-10", 5044)
    await ranks.store_day_ends(game.bot.db, "2026-12-10", {"#A": 5000})
    game.log += [*defenses("12-09", 4, worth=16), *attacks("12-10", 8), *defenses("12-10", 6)]
    await game.read("12-11 12:01", 5000, hit("12-11 12:00", 40))
    assert await game.day("12-11") == (5000, 5040)
    assert await game.day("12-10") == (5000 + 44 + 6 * 26 - 320, 5000)
    assert await ranked(game, "12-10") == 5000


async def test_a_first_look_on_monday_without_a_ranking_leaves_sunday_out(game):
    game.log += [*attacks("12-13", 4), *defenses("12-13", 6)]
    await game.read("12-14 12:00", 5040, hit("12-14 09:00", 40))
    assert await game.day("12-14") == (5000, 5040)
    assert await game.day("12-13") is None and await game.battles("12-13") == []


async def test_a_new_players_battles_of_today_show_at_once(game):
    """Alice links her account while she plays. The count doesn't have her last attack yet: where the day
    began is settled once it does, and nothing is made up from it."""
    game.log += attacks("12-11", 2, hour=6)
    await game.read("12-11 06:04", 5040)
    assert await game.battles("12-11") == [("attack", 40)] * 2
    await game.read("12-11 06:07", 5080, hit("12-11 06:06", 40))
    await game.read("12-11 06:10", 5120)
    await game.keep_reading("12-11 06:15", "12-11 07:10")
    assert await game.day("12-11") == (5000, 5120)
    assert await game.totals("12-11") == [5040, 5080, 5120]
    assert await game.battles("12-11") == [("attack", 40)] * 3
    assert [(kind, trophies) for kind, trophies, _ in game.alerts()] == [("attack", 40)]


async def test_battles_from_before_an_empty_first_look_are_no_news(game):
    """The API had an empty battle log for Alice at first."""
    game.log = []
    await game.read("12-11 09:00", 5080)
    await game.read("12-11 09:10", 5080, *attacks("12-11", 2, hour=6))
    await game.read("12-11 09:20", 5120, hit("12-11 09:19", 40))
    assert game.alerts() == [("attack", 40, 5120)]
    assert await game.totals("12-11") == [5040, 5080, 5120] and await game.day("12-11") == (5000, 5120)


async def test_the_first_battle_in_an_empty_log_is_told(game):
    game.log = []
    await game.read("12-11 09:00", 5000)
    await game.read("12-11 09:10", 5040, hit("12-11 09:09", 40))
    assert game.alerts() == [("attack", 40, 5040)]


async def test_a_first_look_just_before_the_reset_invents_nothing(game):
    """The count doesn't have Alice's last attack yet then, and is right only minutes before the reset."""
    await game.read("12-11 04:50", 5080, *attacks("12-10", 2), hit("12-11 04:47", 40))
    await game.read("12-11 04:58", 5120)
    await game.keep_reading("12-11 05:01", "12-11 05:41")
    assert await game.day("12-10") == (5000, 5120) and await game.day("12-11") == (5120, 5120)
    assert await game.battles("12-10") == [("attack", 40)] * 3


async def test_the_days_after_an_absence_are_worked_out_like_a_new_players(game):
    """Alice left the clan on Dec 8 and is back on Dec 11."""
    await game.read("12-08 05:30", 5000)
    await game.read("12-08 12:30", 5000 + 160, *attacks("12-08", 4))
    game.log += [*attacks("12-08", 4, hour=13), *defenses("12-08", 8, hour=14), *attacks("12-09", 2)]
    game.log += [*defenses("12-09", 6), *TODAY]
    end_9 = 5112 + 80 - 8 * 26
    await game.read("12-11 12:00", end_9 + 120 - 52)
    assert await game.day("12-08") == (5000, 5112)
    assert await game.day("12-09") == (5112, end_9) and len(await game.battles("12-09")) == 10
    assert await game.day("12-11") == (end_9, end_9 + 68)


# ------------------------------------------------------------------ in and out of Legend League I


@pytest.mark.parametrize("known", [True, False])
async def test_a_new_player_who_was_just_demoted_gets_no_impossible_day(game, known):
    """First read on Monday, in the league below, where the count starts at 0: Saturday's Legend battles
    aren't worked back from it. With the bot's ranking they have a place, without it they're left out."""
    if known:
        await rank(game, "12-19", 4228)
        await rank(game, "12-20", 4072)  # no battle on Sunday
    game.log += [*attacks("12-19", 2), *defenses("12-19", 2)]
    weekly = [hit("12-21 17:30", 40, kind="ranked"), hit("12-21 17:40", 14, attack=False, kind="ranked")]
    await game.read("12-21 19:00", 66, *weekly, league=TWO)
    assert await game.day("12-21") == (0, 66)
    if known:
        assert await game.day("12-19") == (4200, 4228 - 6 * 26)
        assert await ranked(game, "12-19") == await ranked(game, "12-20") == 4072
    else:
        assert await game.day("12-19") is None and await game.battles("12-19") == []


@pytest.mark.parametrize("seen", ["12-21 05:01", "12-21 05:03", "12-21 05:16"])
@pytest.mark.parametrize("floor_first", [False, True])
async def test_a_demotion_keeps_sundays_auto_defenses(game, seen, floor_first):
    """However late the API shows the new league, and whether or not it shows the weekly floor before."""
    await game.follow("12-20", 4600, attacks=attacks("12-20", 8, worth=16), defenses=defenses("12-20", 7))
    if seen != "12-21 05:01":
        await game.read("12-21 05:01")
    if floor_first and seen == "12-21 05:16":
        await game.read("12-21 05:05", 5000)
    await game.read(seen, 0, league=TWO)
    await game.keep_reading("12-21 05:20", "12-21 06:10")
    assert (await game.battles("12-20"))[-1] == ("auto", -26)
    assert await game.day("12-20") == (4600, 4600 + 128 - 8 * 26)
    assert await game.day("12-21") == (0, 0)


async def test_a_weekly_tournament_begins_at_0_on_monday(game):
    """The API still shows last week's count at the first read after the reset."""
    await game.read("12-20 12:00", 640, league=TWO)
    await game.read("12-21 05:01")
    await game.read("12-21 05:12", 0)
    await game.read("12-21 17:31", 40, hit("12-21 17:30", 40, kind="ranked"))
    assert await game.day("12-21") == (0, 40)


async def promote(game, n_attacks, n_defenses):
    """Alice is promoted on Monday Dec 14 and fights that many battles. Returns her count after them."""
    await game.read("12-13 20:00", 640, league=TWO)
    await game.read("12-14 05:20", 5000, league=ONE)
    battles = [*attacks("12-14", n_attacks), *defenses("12-14", n_defenses)]
    await game.read("12-14 15:00", 5000 + sum(map(worth, battles)), *battles)
    return game.count


async def limits(game, day):
    """The day's limit: on the player's day, in what a clan's list is made from, and in /todo."""
    db, at = game.bot.db, utc(f"{day} 16:00")
    (entry,) = await board_entries(db, ["#A"], f"2026-{day}")
    items = await todo.ranked_items(db, await todo.player_rows(db, ["#A"]), at)
    left = [(i.done, i.total) for i in items.get("#A", [])]
    return (await day_stats(db, "#A", f"2026-{day}")).cap, entry.stats.cap, left


async def test_a_promotion_day_has_7_attacks(game):
    await promote(game, 6, 7)
    assert await limits(game, "12-14") == (7, 7, [(6, 7)])


@pytest.mark.parametrize(("n_attacks", "n_defenses"), [(8, 6), (7, 8)])
async def test_a_promotion_day_with_8_battles_has_8(game, n_attacks, n_defenses):
    """The game doesn't always limit the first day to 7: 8 attacks or 8 defenses show that it didn't."""
    await promote(game, n_attacks, n_defenses)
    left = [] if n_attacks == 8 else [(7, 8)]
    assert await limits(game, "12-14") == (8, 8, left)


@pytest.mark.parametrize("filled", [2, 3])
async def test_a_promotion_days_auto_defenses_go_by_the_count(game, filled):
    """5 real defenses: the game fills up to 7, or to 8."""
    count = await promote(game, 7, 5)
    await game.read("12-15 05:02", count - filled * 26)
    assert (await game.battles("12-14"))[-filled:] == [("auto", -26)] * filled
    assert await game.day("12-14") == (5000, count - filled * 26)
    assert (await day_stats(game.bot.db, "#A", "2026-12-14")).cap == 5 + filled


async def test_a_promotion_days_eighth_defense_shows_minutes_after_the_reset(game):
    """7 real defenses can be all of them, or the game fills in one more: until the count shows the reset,
    nobody knows. It's no defense of the new day."""
    count = await promote(game, 7, 7)
    await game.read("12-15 05:01", count)
    await game.read("12-15 05:06", count - 26)
    await game.keep_reading("12-15 05:10", "12-15 05:50")
    assert (await game.battles("12-14"))[-1] == ("auto", -26) and await game.battles("12-15") == []
    assert await game.day("12-14") == (5000, count - 26)
    assert await game.day("12-15") == (count - 26, count - 26)


async def test_a_new_league_seen_after_weeks_is_no_promotion_day(game):
    """Alice's last read is three weeks old: nobody knows when she was promoted."""
    await game.read("11-24 20:00", 640, league=TWO)
    await game.read("12-14 12:00", 5000, league=ONE)
    assert (await day_stats(game.bot.db, "#A", "2026-12-14")).cap == 8


async def test_a_new_players_promotion_shows_in_the_battle_log(game):
    """First read on Tuesday: last week's battles are from the league below, Monday's from Legend League I."""
    game.log += attacks("12-12", 4, kind="ranked")
    game.log += [*attacks("12-14", 7), *defenses("12-14", 5)]
    await game.read("12-15 12:00", 5000 + 280 - 7 * 26)
    assert await game.day("12-14") == (5000, 5000 + 280 - 7 * 26)
    assert (await day_stats(game.bot.db, "#A", "2026-12-14")).cap == 7


# ------------------------------------------------------------------ the leagues below


@pytest.mark.parametrize(
    ("ended", "day"),
    [
        ("12-09 05:01:30", "12-09"),  # the weekly tournament goes on over a weekday's reset
        ("12-14 05:01:30", "12-13"),  # it ends on Monday: begun before, so last week's
    ],
)
async def test_a_weekly_battle_that_runs_over_the_reset(game, ended, day):
    await game.read(f"{ended[:5]} 04:40", 640, league=TWO)
    await game.read(f"{ended[:5]} 05:12", None, hit(ended, 40, kind="ranked"))
    assert await game.battles(day) == [("attack", 40)]


async def test_a_held_base_below_legend_league_one_gains_all_40(game):
    await game.read("12-08 10:00", 0, league=TWO)
    await game.read("12-08 10:11", 40, hit("12-08 10:10", 0, attack=False, kind="ranked"))
    assert await game.battles("12-08") == [("defense", 40)]
    assert game.alerts() == [("defense", 40, 40)]


async def test_a_weekly_battle_counted_before_its_listed(game):
    """First read on a Wednesday: Monday's three attacks are all there is of the week. A defense shows in
    the count at 11:02, and in the log ten minutes later."""
    await game.read("12-09 10:00", 120, *attacks("12-07", 3, kind="ranked"), league=TWO)
    await game.read("12-09 11:02", 140)
    assert await game.day("12-09") == (120, 140)
    await game.read("12-09 11:12", 140, hit("12-09 11:01", 20, attack=False, kind="ranked"))
    assert await game.day("12-09") == (120, 140)


async def test_a_first_look_below_legend_league_one_while_the_count_is_behind(game):
    """The log has lost the first of Monday's 17 attacks, so only the count says what Wednesday began with,
    and that doesn't have the last battle yet."""
    today = hit("12-09 10:03", 26, kind="ranked")
    await game.read("12-09 10:05", 680, *attacks("12-07", 17, kind="ranked"), today, league=TWO)
    assert await game.day("12-09") == (654, 680)
    await game.read("12-09 10:08", 706)
    await game.read("12-09 10:18", 706)
    assert await game.day("12-09") == (680, 706) and await game.day("12-07") is None


async def test_a_log_that_misses_battles_of_the_week_leaves_the_count_right(game):
    """The log isn't full, and still has only two of the week's battles."""
    seen = [*attacks("12-08", 1, kind="ranked"), hit("12-09 08:00", 40, kind="ranked")]
    await game.read("12-09 10:00", 640, *seen, league=TWO)
    assert await game.day("12-09") == (600, 640) and await game.day("12-08") is None
    await game.read("12-09 10:04", 660, hit("12-09 10:03", 20, attack=False, kind="ranked"))
    assert game.alerts() == [("defense", 20, 660)]


async def test_a_late_battle_leaves_monday_at_0(game):
    """First read on Tuesday: Monday's last attack is in the count, but not in the log yet."""
    await game.read("12-08 05:25", 106, *attacks("12-07", 2, kind="ranked"), league=TWO)
    await game.read("12-08 05:36", 106, hit("12-08 04:50", 26, kind="ranked"))
    assert await game.day("12-07") == (0, 106) and await game.day("12-08") == (106, 106)


async def test_a_weekly_count_that_stays_below_the_battles_is_right(game):
    """Whatever a battle is worth by the rule: the count is late for minutes, never for hours."""
    await game.read("12-08 10:00", 80, *attacks("12-07", 2, kind="ranked"), league=TWO)
    await game.read("12-08 10:06", 100, hit("12-08 10:05", 40, kind="ranked"))
    assert await game.day("12-08") == (80, 120)
    await game.keep_reading("12-08 10:16", "12-08 12:16", every=10)
    assert await game.day("12-08") == (60, 100)
    await game.read("12-08 13:06", 140, hit("12-08 13:05", 40, kind="ranked"))
    await game.read("12-09 05:10")
    assert game.alerts()[-1] == ("attack", 40, 140) and await game.day("12-09") == (140, 140)


async def test_a_weekly_day_with_more_than_8_attacks_can_be_cut_off(game):
    """There's no limit a day in the leagues below: of Tuesday's ten attacks the log still has eight."""
    days = [*attacks("12-08", 10, kind="ranked"), *attacks("12-09", 8, kind="ranked")]
    await game.read("12-09 12:00", 18 * 40, *days, league=TWO)
    assert await game.day("12-09") == (400, 720)
    assert await game.day("12-08") is None and await game.battles("12-08") == []


# ------------------------------------------------------------------ the first read after an update


async def older_version(game, day, start, end, *guesses):
    """What a version that read the days off the count left: its start and end of ``day``, battles it
    made up as (time, trophies), and a cursor that doesn't say which day is certain."""
    db, season, day = game.bot.db, "2026-12-28" if day >= "12-28" else "2026-11-30", f"2026-{day}"
    await db.execute("DELETE FROM legend_days WHERE legend_day = ?", (day,))
    await db.execute("INSERT INTO legend_days VALUES ('#A', ?, ?, ?, ?)", (day, season, start, end))
    for at, trophies in guesses:
        await db.execute(
            "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
            "occurred_at) VALUES ('#A', ?, ?, 'defense', ?, 0, ?)",
            (day, season, trophies, utc(at).isoformat()),
        )
    cursor = game.col._battle_cursors["#A"]
    game.col._battle_cursors["#A"] = Cursor(cursor.timestamp, cursor.keys)


async def test_a_day_stored_by_an_older_version_goes_on(game):
    """Its start was a battle off: the count was behind when it was read."""
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 5040, hit("12-08 10:05", 40))
    await older_version(game, "12-08", 5040, 5040)
    await game.read("12-08 11:06", 5014, hit("12-08 11:05", 26, attack=False))
    assert await game.day("12-08") == (5000, 5014) and await game.totals("12-08") == [5040, 5014]


async def test_a_change_an_older_version_still_carried(game):
    """It had stored the battle for it by then: the day adds up without that change."""
    await game.read("12-08 10:00", 5000)
    await game.read("12-08 10:06", 5040, hit("12-08 10:05", 40))
    await older_version(game, "12-08", 5000, 5040)
    game.col._battle_cursors["#A"].pending_delta = 40
    await game.read("12-08 11:06", 5080, hit("12-08 11:05", 40))
    await game.keep_reading("12-08 11:10", "12-08 11:50")
    assert await game.day("12-08") == (5000, 5080) and await game.invented() == 0
    assert game.alerts()[-1] == ("attack", 40, 5080)


async def test_a_monday_stored_with_last_weeks_trophies_starts_at_0(game):
    await game.read("12-13 20:00", 640, league=TWO)
    await game.read("12-14 08:00", 0)
    await older_version(game, "12-14", 640, 0)
    await game.read("12-14 10:06", 40, hit("12-14 10:05", 40, kind="ranked"))
    assert await game.day("12-14") == (0, 40)


async def test_a_weekly_day_an_older_version_began_with_too_much_is_put_right(game):
    """Its first look took a day's battles twice: until next Monday the count would be below the day."""
    await game.read("12-15 10:00", 120, *attacks("12-14", 3, kind="ranked"), league=TWO)
    await game.read("12-15 14:00", 390, *attacks("12-15", 9, worth=30, kind="ranked"))
    await older_version(game, "12-15", 360, 390)
    await game.read("12-15 20:06", 430, hit("12-15 20:05", 40, kind="ranked"))
    await game.read("12-16 06:00", 430)
    assert await game.day("12-15") == (120, 430) and await game.day("12-16") == (430, 430)
    assert game.alerts()[-1] == ("attack", 40, 430)


async def test_a_weekly_count_behind_at_the_update_moves_no_start(game):
    await game.read("12-15 10:00", 120, *attacks("12-14", 3, kind="ranked"), league=TWO)
    await game.read("12-15 12:06", 120, hit("12-15 12:05", 40, kind="ranked"))
    await older_version(game, "12-15", 120, 120)
    await game.read("12-15 12:09", 160)
    assert await game.day("12-15") == (120, 160)


async def test_defenses_an_older_version_made_up_for_a_season_change_go(game):
    await game.follow("12-27", 5240)
    await game.read("12-28 05:32", 5000)
    await older_version(game, "12-28", 5240, 5000, *[("12-28 05:31", -30)] * 8)
    await game.read("12-28 05:42", 5000)
    assert await game.battles("12-28") == [] and await game.day("12-28") == (5000, 5000)


async def test_an_update_hours_after_a_season_change(game):
    """The made-up defenses stay until the day has its 8 real ones, and leave nothing behind. What the last
    day's auto defense cost was read off the count: behind a reset nothing knows it better."""
    await game.follow("12-27", attacks=attacks("12-27", 8), defenses=defenses("12-27", 7))
    await game.read("12-28 05:32", 5000)
    await game.read("12-28 07:55", 5000)
    await game.bot.db.execute("UPDATE legend_events SET trophies = -40 WHERE battle_type = 'autofill'")
    await older_version(game, "12-27", 5000, 5098)
    await older_version(game, "12-28", 5098, 5000, *[("12-28 05:31", -40), ("12-28 05:31", -58)])
    await game.read("12-28 08:05", 5000)
    await game.read("12-28 20:00", 5000 + 80 - 208, *attacks("12-28", 2), *defenses("12-28", 8))
    await game.keep_reading("12-28 20:05", "12-28 20:50")
    assert await game.day("12-27") == (5000, 5098) and (await game.battles("12-27"))[-1] == ("auto", -40)
    assert await game.day("12-28") == (5000, 4872) and await game.invented() == 0


# ------------------------------------------------------------------ impossible numbers


async def test_an_impossible_legend_day_isnt_stored(game, caplog):
    """Whatever goes wrong before: a day of Legend League I can't begin with -56 trophies."""
    await rank(game, "12-08", 4900)
    days = Days("#A")
    (b,) = parse_battles([hit("12-08 10:00", 40)])
    days.add(b)
    days.set_start("2026-12-08", -56)
    await days.save(game.bot.db, "2026-12-08")
    assert await game.day("12-08") is None and await game.battles("12-08") == []
    assert await ranked(game, "12-08") == 4900
    assert "can't be" in caplog.text
