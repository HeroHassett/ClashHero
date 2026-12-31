"""Collector tests with fake coc.py objects (no network)."""

import asyncio
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc as coc_lib
import pytest

from clashhero.repos import cwl_bases
from clashhero.repos.war import record_season_league, season_league
from clashhero.services.collector import Collector
from clashhero.services.pace import CycleStats
from clashhero.services.snapshots import ClanSnap
from clashhero.utils.seasons import cwl_season_id

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


class FakeBot:
    def __init__(self, db, coc):
        self.db = db
        self.coc = coc
        self.config = NS(
            clan_poll_seconds=60,
            player_poll_seconds=60,
            war_poll_seconds=120,
            raid_poll_seconds=600,
            api_concurrency=10,
            quiet_warn_seconds=600,
        )
        self.events = []

    def dispatch(self, name, event):
        self.events.append((name, event))


def m(tag, name, **kw):
    base = dict(
        tag=tag,
        name=name,
        role=NS(value="member"),
        town_hall=16,
        trophies=5000,
        league=NS(name="Legend League"),
        donations=0,
        received=0,
        exp_level=200,
        builder_base_trophies=0,
    )
    return NS(**{**base, **kw})


def clan_obj(members, level=10):
    return NS(
        tag="#C",
        name="Clan",
        level=level,
        war_league=NS(name="Gold I"),
        capital_league=NS(name="Gold"),
        capital_districts=[],
        badge=NS(url="u"),
        members=members,
    )


def player_obj(trophies=5000, attack_wins=10, **kw):
    base = dict(
        tag="#A",
        name="Alice",
        town_hall=16,
        exp_level=200,
        trophies=trophies,
        best_trophies=5500,
        league=NS(name="Legend League"),
        attack_wins=attack_wins,
        defense_wins=0,
        war_stars=10,
        war_opted_in=True,
        clan=NS(tag="#C"),
        role=NS(value="member"),
        achievements=[NS(name="Games Champion", value=100)],
        clan_capital_contributions=0,
        heroes=[],
        donations=0,
        received=0,
    )
    return NS(**{**base, **kw})


class FakeCoc:
    def __init__(self):
        self.clan = None
        self.player = None
        self.players = {}
        self.calls = []
        self.war = None
        self.prep_war = None
        self.league_group = None

    async def get_clan(self, tag):
        return self.clan

    async def get_player(self, tag):
        self.calls.append(tag)
        return self.players.get(tag, self.player)

    async def get_current_war(self, tag, cwl_round=None):
        return self.prep_war if cwl_round is coc_lib.WarRound.current_preparation else self.war

    async def get_league_group(self, tag):
        return self.league_group


@pytest.fixture
async def setup(db):
    coc = FakeCoc()
    bot = FakeBot(db, coc)
    await db.add_guild_clan(1, "#C")
    return bot, coc, Collector(bot)


@pytest.fixture
def clock(monkeypatch):
    """The collector's clock, moved by hand (``clock.now``)."""
    hand = NS(now=NOW)
    monkeypatch.setattr("clashhero.services.collector._utcnow", lambda: hand.now)
    return hand


async def restarted(bot):
    """The collector of the bot's next run on the same database (its loops don't run)."""
    col = Collector(bot)
    for loop in col._loops:
        loop.start = lambda *a, **k: None
    await col.start()
    return col


async def test_clan_poll_baseline_then_events(setup):
    bot, coc, col = setup
    coc.clan = clan_obj([m("#A", "Alice"), m("#B", "Bob", donations=5)])
    await col._poll_clan("#C", NOW)
    assert bot.events == []  # first sight is a baseline
    coc.clan = clan_obj([m("#B", "Bob", donations=20, role=NS(value="admin")), m("#D", "Dan")])
    await col._poll_clan("#C", NOW)
    names = sorted(n for n, _ in bot.events)
    assert names == ["clash_donations", "clash_member_join", "clash_member_leave", "clash_role_change"]
    row = await bot.db.fetchone("SELECT * FROM season_stats WHERE player_tag = '#B'")
    assert row["donations"] == 20
    assert (await bot.db.get_player_row("#A"))["clan_tag"] is None
    assert (await bot.db.get_clan_row("#C"))["member_count"] == 2


async def test_player_poll_legend_battles(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.player = player_obj()
    await col._poll_player("#A", NOW)
    coc.http.items = [battle("20261107T120030.000Z", stars=2, pct=98)]
    coc.player = player_obj(trophies=5032, attack_wins=11)
    await col._poll_player("#A", NOW + timedelta(minutes=1))
    coc.http.items.insert(0, battle("20261107T120130.000Z", attack=False, opp="#D", stars=2, pct=77))
    coc.player = player_obj(trophies=5007, attack_wins=11)
    await col._poll_player("#A", NOW + timedelta(minutes=2))
    battles = [e for n, e in bot.events if n == "clash_legend_battle"]
    assert [(b.kind, b.trophies, b.trophies_after) for b in battles] == [
        ("attack", 32, 5032),
        ("defense", -25, 5007),
    ]
    day = await bot.db.fetchone("SELECT * FROM legend_days WHERE player_tag = '#A'")
    assert (day["start_trophies"], day["end_trophies"]) == (5000, 5007)
    assert (await bot.db.get_player_row("#A"))["last_seen"] is not None


async def test_snapshots_survive_restart(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.player = player_obj()
    await col._poll_player("#A", NOW)
    col2 = Collector(bot)
    for loop in col2._loops:
        loop.start = lambda *a, **k: None
    await col2.start()
    coc.http.items = [battle("20261107T120030.000Z")]
    coc.player = player_obj(trophies=5040, attack_wins=11)
    await col2._poll_player("#A", NOW + timedelta(minutes=1))
    assert any(n == "clash_legend_battle" for n, _ in bot.events)


def war_member(tag, name, pos, th=16):
    return NS(tag=tag, name=name, map_position=pos, town_hall=th)


def war_obj(state, attacks):
    ours = NS(
        tag="#C",
        name="Clan",
        stars=sum(a.stars for a in attacks if a.attacker_tag == "#A"),
        destruction=50.0,
        attacks_used=len(attacks),
        members=[war_member("#A", "Alice", 1)],
    )
    theirs = NS(
        tag="#O", name="Opp", stars=0, destruction=0.0, attacks_used=0, members=[war_member("#X", "Xeno", 1)]
    )
    t = NS(time=datetime(2026, 11, 6, tzinfo=UTC))
    return NS(
        state=state,
        is_cwl=False,
        type="random",
        clan=theirs,
        opponent=ours,
        preparation_start_time=t,
        start_time=t,
        end_time=t,
        team_size=1,
        attacks_per_member=2,
        war_tag=None,
        attacks=attacks,
    )


async def test_war_poll_records_attacks_and_states(setup):
    bot, coc, col = setup
    a1 = NS(
        order=1,
        attacker_tag="#A",
        defender_tag="#X",
        stars=2,
        destruction=80.0,
        duration=120,
        is_fresh_attack=True,
    )
    coc.war = war_obj("inWar", [])
    await col._poll_war("#C", NOW)
    coc.war = war_obj("inWar", [a1])
    await col._poll_war("#C", NOW)
    a2 = NS(
        order=2,
        attacker_tag="#A",
        defender_tag="#X",
        stars=3,
        destruction=100.0,
        duration=100,
        is_fresh_attack=False,
    )
    coc.war = war_obj("warEnded", [a1, a2])
    await col._poll_war("#C", NOW)
    attacks = [e for n, e in bot.events if n == "clash_war_attack"]
    assert [(a.attack["stars"], a.attack["new_stars"], a.attack["is_opponent"]) for a in attacks] == [
        (2, 2, 0),
        (3, 1, 0),
    ]
    states = [(e.old_state, e.new_state) for n, e in bot.events if n == "clash_war_state"]
    assert states == [(None, "inWar"), ("inWar", "warEnded")]
    war = await bot.db.fetchone("SELECT * FROM wars")
    assert war["opponent_tag"] == "#O" and war["result"] == "win" and war["clan_stars"] == 5
    members = await bot.db.fetchall("SELECT * FROM war_members ORDER BY is_opponent")
    assert [(r["player_tag"], r["is_opponent"]) for r in members] == [("#A", 0), ("#X", 1)]


async def test_cwl_round_from_league_group(setup):
    bot, coc, col = setup
    war = war_obj("inWar", [])
    war.is_cwl = True
    war.war_tag = "#W2"
    coc.war = war
    ours = NS(tag="#C", members=[NS(tag="#A")])

    async def get_league_group(tag):
        return NS(clans=[ours], rounds=[["#W1"], ["#W2", "#W3"]])

    coc.get_league_group = get_league_group
    await col._poll_war("#C", NOW)
    row = await bot.db.fetchone("SELECT * FROM wars")
    assert (row["war_type"], row["cwl_round"], row["cwl_season"]) == ("cwl", 2, "2026-11")


def attack(order, stars, attacker="#A", defender="#X", fresh=False):
    return NS(
        order=order,
        attacker_tag=attacker,
        defender_tag=defender,
        stars=stars,
        destruction=100.0 if stars == 3 else 60.0,
        duration=120,
        is_fresh_attack=fresh,
    )


SCORE = [f"{side}_{what}" for side in ("clan", "opponent") for what in ("stars", "destruction", "attacks")]


async def test_attacks_found_in_one_check_each_carry_the_score_they_left(setup):
    """Three attacks between two checks, by both sides: each post's score is true for its attack,
    not the one after the last of them."""
    bot, coc, col = setup
    coc.war = war_obj("inWar", [])
    await col._poll_war("#C", NOW)
    war = war_obj("inWar", [attack(1, 2), attack(2, 3, attacker="#X", defender="#A"), attack(3, 3)])
    for side, used in ((war.opponent, 2), (war.clan, 1)):  # ours, theirs
        side.stars, side.destruction, side.attacks_used = 3, 100.0, used
    coc.war = war
    await col._poll_war("#C", NOW)
    wars = [e.war for n, e in bot.events if n == "clash_war_attack"]
    assert [[w[key] for key in SCORE] for w in wars] == [
        [2, 60.0, 1, 0, 0.0, 0],
        [2, 60.0, 1, 3, 100.0, 1],
        [3, 100.0, 2, 3, 100.0, 1],
    ]
    assert wars[-1] == dict(await bot.db.fetchone("SELECT * FROM wars"))


async def signs_of(db, tag="#A"):
    """(activity counted, whether it's also when they were last seen)"""
    counted = await db.fetchval("SELECT SUM(count) FROM activity WHERE player_tag = ?", (tag,))
    return counted or 0, await db.fetchval("SELECT last_seen FROM players WHERE player_tag = ?", (tag,))


async def test_an_attack_in_a_war_shows_that_somebody_was_online(setup):
    """Also one without new stars: nothing in the player's own numbers tells of it."""
    bot, coc, col = setup
    await bot.db.execute(
        "INSERT INTO players (player_tag, name, updated_at) VALUES ('#A', 'Alice', ''), ('#X', 'Xeno', '')"
    )
    coc.war = war_obj("inWar", [])
    await col._poll_war("#C", NOW)
    coc.war = war_obj("inWar", [attack(1, 0), attack(2, 3, attacker="#X", defender="#A")])
    await col._poll_war("#C", NOW)
    await col._poll_war("#C", NOW + timedelta(minutes=2))
    assert await signs_of(bot.db) == (1, NOW.isoformat())
    assert await signs_of(bot.db, "#X") == (0, None)  # the other clan's


async def test_attacks_from_before_the_first_look_at_a_war_say_nothing_about_now(setup):
    bot, coc, col = setup
    await bot.db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#A', 'Alice', '')")
    coc.war = war_obj("inWar", [attack(1, 3)])  # its battle day began hours ago
    await col._poll_war("#C", NOW)
    assert await signs_of(bot.db) == (0, None)


@pytest.mark.parametrize("war_first", [True, False])
async def test_the_stars_of_a_war_attack_arent_a_second_sign_of_life(setup, war_first):
    """The attack is in the war and in the player's war stars; which of them is read first varies."""
    bot, coc, col = setup
    coc.players["#A"] = player_obj()
    await col._poll_player("#A", NOW)
    coc.war = war_obj("inWar", [])
    await col._poll_war("#C", NOW)
    coc.war = war_obj("inWar", [attack(1, 3)])
    coc.players["#A"] = player_obj(war_stars=13)
    polls = [
        col._poll_war("#C", NOW + timedelta(minutes=2)),
        col._poll_player("#A", NOW + timedelta(minutes=3)),
    ]
    for poll in polls if war_first else reversed(polls):
        await poll
    assert (await signs_of(bot.db))[0] == 1
    coc.war = war_obj("inWar", [attack(1, 3), attack(2, 1)])
    await col._poll_war("#C", NOW + timedelta(minutes=8))
    assert (await signs_of(bot.db))[0] == 2


async def test_a_single_new_attack_keeps_the_games_score(setup):
    bot, coc, col = setup
    coc.war = war_obj("inWar", [])
    await col._poll_war("#C", NOW)
    coc.war = war_obj("inWar", [attack(1, 2)])  # the API says 50%, its attack says 60%
    await col._poll_war("#C", NOW)
    [e] = [e for n, e in bot.events if n == "clash_war_attack"]
    assert (e.war["clan_stars"], e.war["clan_destruction"], e.war["clan_attacks"]) == (2, 50.0, 1)


async def test_another_clans_failed_poll_doesnt_repeat_this_clans_events(setup):
    """War polls run side by side: one clan's poll failing must not undo another's writes after
    that clan's events went out (they'd all be posted again on the next poll)."""
    bot, coc, col = setup
    await bot.db.add_guild_clan(1, "#B")
    wars = {"#C": war_obj("inWar", [attack(1, 2, fresh=True)])}

    async def current_war(tag, cwl_round=None):
        return wars.get(tag)

    coc.get_current_war = current_war
    await col._poll_wars()  # #C's baseline
    wars["#C"] = war_obj("warEnded", [attack(1, 2, fresh=True), attack(2, 3)])
    wars["#B"] = war_obj("inWar", [])
    wars["#B"].clan.tag = "#B"
    store_members = col._store_war_members

    async def fails_for_b(war_id, war, clan_tag):
        await store_members(war_id, war, clan_tag)
        if clan_tag == "#B":  # unexpected data, found while its batch is open
            await asyncio.sleep(0.05)
            raise RuntimeError("bad war data")

    col._store_war_members = fails_for_b
    bot.events.clear()
    await col._poll_wars()
    first = [(n, getattr(e, "new_state", None)) for n, e in bot.events if e.clan_tag == "#C"]
    assert first == [
        ("clash_war_attack", None),
        ("clash_war_state", "warEnded"),
        ("clash_war_update", None),
    ]
    bot.events.clear()
    await col._poll_wars()
    again = [n for n, e in bot.events if e.clan_tag == "#C" and n != "clash_war_update"]
    assert again == []  # nothing is posted twice
    row = await bot.db.fetchone("SELECT state, result FROM wars WHERE clan_tag = '#C'")
    assert (row["state"], row["result"]) == ("warEnded", "win")


# ------------------------------------------------------------------ the league a CWL season is played in


async def set_war_league(db, name):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES ('#C', 'Clan', ?, 'x') "
        "ON CONFLICT(clan_tag) DO UPDATE SET war_league = excluded.war_league",
        (name,),
    )


def running_cwl(coc, state="inWar"):
    war = war_obj("inWar", [])
    war.is_cwl = True
    war.war_tag = "#W1"
    coc.war = war
    coc.league_group = NS(
        state=state, season="2026-12-03", clans=[NS(tag="#C", members=[NS(tag="#A")])], rounds=[["#W1"]]
    )


async def test_cwl_season_league_is_recorded_once_and_first_wins(setup):
    bot, coc, col = setup
    running_cwl(coc)
    await set_war_league(bot.db, "Crystal League I")
    await col._poll_war("#C", NOW)
    assert await season_league(bot.db, "#C", "2026-12") == "Crystal League I"
    await set_war_league(bot.db, "Master League III")  # promoted after the season
    await col._poll_war("#C", NOW)
    assert await season_league(bot.db, "#C", "2026-12") == "Crystal League I"
    assert await season_league(bot.db, "#C", "2027-01") is None
    assert not [n for n, _ in bot.events if n == "clash_cwl_lineup_change"]


async def test_ended_cwl_group_records_no_league(setup):
    bot, coc, col = setup
    running_cwl(coc, state="ended")
    await set_war_league(bot.db, "Crystal League I")
    await col._poll_war("#C", NOW)
    assert await season_league(bot.db, "#C", "2026-12") is None


async def test_cwl_group_without_a_stored_league_records_nothing(setup):
    bot, coc, col = setup
    running_cwl(coc)
    await col._poll_war("#C", NOW)
    assert await season_league(bot.db, "#C", "2026-12") is None


# ------------------------------------------------------------------ CWL round in preparation


def group_obj(rounds, state="inWar"):
    return NS(state=state, clans=[NS(tag="#C", members=[NS(tag="#P1")])], rounds=rounds)


def prep_war_obj(state="preparation"):
    war = war_obj(state, [])
    war.is_cwl = True
    war.war_tag = "#W2"
    war.clan = NS(
        tag="#C",
        name="Clan",
        members=[war_member("#P2", "Ring", 2, th=15), war_member("#P1", "Alpha", 1, th=16)],
    )
    war.opponent = NS(tag="#O", name="Opp", members=[])
    war.preparation_start_time = NS(time=datetime(2026, 11, 7, 8, tzinfo=UTC))
    war.start_time = NS(time=datetime(2026, 11, 8, 8, tzinfo=UTC))
    return war


async def enable_bases(db, clan="#C"):
    settings = await cwl_bases.get_settings(db, 1, clan)
    await cwl_bases.save_settings(db, 1, clan, replace(settings, enabled=True), by=1)


def prepared(bot):
    return [e for n, e in bot.events if n == "clash_cwl_round_prepared"]


async def test_prepared_round_dispatched_once_for_opted_in_clans(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    await col._poll_cwl_preparation("#C")
    [event] = prepared(bot)
    assert event.round_no == 2 and event.season == "2026-11" and event.war_tag == "#W2"
    assert event.locks_at == coc.prep_war.start_time.time
    assert event.lineup == (("#P1", "Alpha", 16), ("#P2", "Ring", 15))


async def test_prepared_round_not_stored_as_a_war(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = prep_war_obj()
    await col._poll_wars()
    assert len(prepared(bot)) == 1
    assert await bot.db.fetchall("SELECT * FROM wars WHERE war_tag = '#W2'") == []
    assert not [n for n, _ in bot.events if n == "clash_war_state"]


async def record_league(db, league="Gold League I"):
    await record_season_league(db, "#C", cwl_season_id(), league)


async def store_regular_war(db, state="inWar", war_type="random"):
    await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, war_type, state) VALUES ('#C', 'p', ?, ?)",
        (war_type, state),
    )


async def test_round_one_preparation_fires_with_no_league_and_no_base_layouts(setup):
    """In round 1's preparation coc.py's current-war lookup answers nothing, so no league was
    recorded yet: the clan is polled (no regular war) and the group records the season's league."""
    bot, coc, col = setup
    await set_war_league(bot.db, "Crystal League I")
    coc.war = None
    coc.league_group = group_obj([["#W1"]], state="preparation")
    coc.league_group.season = "2026-12-03"
    coc.prep_war = prep_war_obj()
    await col._poll_wars()
    [event] = prepared(bot)
    assert event.round_no == 1
    assert await season_league(bot.db, "#C", "2026-12") == "Crystal League I"


async def test_clan_in_a_regular_war_is_not_looked_up_by_the_preparation_path(setup):
    bot, coc, col = setup
    await store_regular_war(bot.db)
    calls = []

    async def get_league_group(tag):
        calls.append(tag)

    coc.get_league_group = get_league_group
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    assert calls == [] and prepared(bot) == []


async def test_clan_with_neither_league_nor_base_layouts_is_not_looked_up(setup):
    bot, coc, col = setup
    await store_regular_war(bot.db, "preparation", "friendly")
    calls = []

    async def get_league_group(tag):
        calls.append(tag)

    coc.get_league_group = get_league_group
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    await col._poll_wars()
    assert calls == [] and prepared(bot) == []


async def test_clan_with_base_layouts_is_still_polled(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    assert len(prepared(bot)) == 1


async def test_clan_with_a_league_recorded_this_season_gets_the_prepared_round_with_opponent_details(setup):
    bot, coc, col = setup
    await record_league(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    war = prep_war_obj()
    war.opponent = NS(
        tag="#O",
        name="Opp",
        badge=NS(url="https://opp/badge"),
        members=[war_member("#X2", "Zed", 2, th=14), war_member("#X1", "Xeno", 1, th=15)],
    )
    war.team_size = 2
    coc.prep_war = war
    await col._poll_cwl_preparation("#C")
    [event] = prepared(bot)
    assert event.opponent_tag == "#O" and event.opponent_name == "Opp"
    assert event.opponent_badge_url == "https://opp/badge"
    assert event.opponent_lineup == (("#X1", "Xeno", 15), ("#X2", "Zed", 14))
    assert event.team_size == 2


async def test_new_round_dispatches_again(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.prep_war = prep_war_obj()
    for rounds in ([["#W1"], ["#W2"]], [["#W1"], ["#W2"], ["#W3"]]):
        coc.league_group = group_obj(rounds)
        await col._poll_cwl_preparation("#C")
    assert [e.round_no for e in prepared(bot)] == [2, 3]


async def test_round_not_in_preparation_is_not_dispatched(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"]])
    coc.prep_war = prep_war_obj(state="inWar")
    await col._poll_cwl_preparation("#C")
    assert prepared(bot) == []
    assert await col.fetch_cwl_preparation("#C") is None


async def test_negative_lookup_is_not_repeated_until_rounds_change(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"]])
    coc.prep_war = prep_war_obj(state="inWar")
    lookups = []
    orig = coc.get_current_war

    async def counting(tag, cwl_round=None):
        lookups.append(tag)
        return await orig(tag, cwl_round=cwl_round)

    coc.get_current_war = counting
    await col._poll_cwl_preparation("#C")
    await col._poll_cwl_preparation("#C")
    assert len(lookups) == 1
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    assert len(lookups) == 2 and len(prepared(bot)) == 1


async def test_failed_lookup_is_retried_next_cycle(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = prep_war_obj()
    orig, fail = coc.get_current_war, [True]

    async def flaky(tag, cwl_round=None):
        if fail.pop() if fail else False:
            raise coc_lib.HTTPException(NS(status=500, reason="x"), {})
        return await orig(tag, cwl_round=cwl_round)

    coc.get_current_war = flaky
    await col._poll_cwl_preparation("#C")
    assert prepared(bot) == [] and col._cwl_rounds_checked == {}
    await col._poll_cwl_preparation("#C")
    assert len(prepared(bot)) == 1


async def test_no_war_for_a_valid_group_is_retried_next_cycle(setup):
    """The league group is in a round, yet the war lookup found nothing (coc.py turns a failed
    inner group call into "no war"): looked up again next cycle, not remembered as settled."""
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = None
    await col._poll_cwl_preparation("#C")
    assert prepared(bot) == [] and col._cwl_rounds_checked == {}
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    [event] = prepared(bot)
    assert event.round_no == 2


async def test_incomplete_war_is_not_remembered(setup):
    bot, coc, col = setup
    await enable_bases(bot.db)
    coc.league_group = group_obj([["#W1"], ["#W2"]])
    coc.prep_war = prep_war_obj()
    coc.prep_war.start_time = None
    await col._poll_cwl_preparation("#C")
    assert prepared(bot) == [] and col._cwl_rounds_checked == {}
    coc.prep_war = prep_war_obj()
    await col._poll_cwl_preparation("#C")
    assert len(prepared(bot)) == 1


async def test_fetch_ignores_empty_rounds_and_regular_wars(setup):
    bot, coc, col = setup
    coc.league_group = group_obj([], state="preparation")
    coc.prep_war = prep_war_obj()
    assert await col.fetch_cwl_preparation("#C") is None
    coc.league_group = group_obj([["#W1"]])
    regular = war_obj("preparation", [])
    regular.clan = NS(tag="#C", name="Clan", members=[])
    coc.prep_war = regular
    assert await col.fetch_cwl_preparation("#C") is None
    assert prepared(bot) == []


async def lineup_now(setup, answer):
    """Round #W2's lineup when the game answers with this war, or fails with this error."""
    _, coc, col = setup

    async def get_league_war(war_tag, **_):
        assert war_tag == "#W2"
        if isinstance(answer, Exception):
            raise answer
        return answer

    coc.get_league_war = get_league_war
    return await col.cwl_lineup_in_preparation("#C", "#W2")


async def test_a_rounds_lineup_as_the_game_has_it_now(setup):
    assert await lineup_now(setup, prep_war_obj()) == (("#P1", "Alpha", 16), ("#P2", "Ring", 15))


def remembering(coc):
    """``get_league_war`` as coc.py's client has it: it repeats an answer for as long as the game said
    that it stays good (ten minutes for a war), unless it's told not to."""
    memory = {}

    async def get_league_war(war_tag, *, lookup_cache=True, update_cache=True):
        if lookup_cache and war_tag in memory:
            return memory[war_tag]
        if update_cache:
            memory[war_tag] = coc.prep_war
        return coc.prep_war

    coc.get_league_war = get_league_war


async def test_a_lineup_is_never_one_the_game_gave_earlier(setup):
    _, coc, col = setup
    remembering(coc)
    coc.prep_war = prep_war_obj()
    await coc.get_league_war("#W2")  # the war check, a moment ago
    coc.prep_war = prep_war_obj()
    coc.prep_war.clan.members = [war_member("#P3", "Charlie", 1, th=16)]
    assert await col.cwl_lineup_in_preparation("#C", "#W2") == (("#P3", "Charlie", 16),)


async def test_a_look_at_the_lineup_doesnt_hide_the_start_of_the_battle_day(setup):
    """Remembered, its answer would tell the war check that the round is still in preparation."""
    _, coc, col = setup
    remembering(coc)
    coc.prep_war = prep_war_obj()
    await col.cwl_lineup_in_preparation("#C", "#W2")
    coc.prep_war = prep_war_obj(state="inWar")
    assert (await coc.get_league_war("#W2")).state == "inWar"


async def test_no_lineup_once_the_battle_day_is_on(setup):
    assert await lineup_now(setup, prep_war_obj(state="inWar")) is None


@pytest.mark.parametrize("error", [coc_lib.HTTPException(NS(status=500, reason="x"), {}), coc_lib.NotFound()])
async def test_no_lineup_without_an_answer(setup, error):
    assert await lineup_now(setup, error) is None


async def test_no_lineup_from_a_war_of_other_clans_or_without_players(setup):
    """Everybody in the round would count as taken out."""
    war = prep_war_obj()
    war.clan.tag = "#X"
    assert await lineup_now(setup, war) is None
    war = prep_war_obj()
    war.clan.members = []
    assert await lineup_now(setup, war) is None


async def test_the_lineup_isnt_asked_for_while_the_api_is_down(setup):
    _, coc, col = setup
    col.note_maintenance(NOW)
    asked = []
    coc.get_league_war = asked.append
    assert await col.cwl_lineup_in_preparation("#C", "#W2") is None and asked == []


# ------------------------------------------------------------------ battle log, units, settings


class FakeHttp:
    base_url = "https://api.example"

    def __init__(self):
        self.items = []
        self.reads = 0

    async def request(self, route):
        self.reads += 1
        return {"items": list(self.items)}


def legend_player(trophies, units=None, supers=(), clan="#C"):
    raw = {
        "leagueTier": {"name": "Legend I"},
        "troops": [
            {"name": n, "level": lvl, "village": "home"} for n, lvl in (units or {"Barbarian": 11}).items()
        ]
        + [{"name": s, "level": 11, "village": "home", "superTroopIsActive": True} for s in supers],
    }
    p = player_obj(trophies=trophies, clan=NS(tag=clan, name="Clan") if clan else None)
    p._raw_data = raw
    return p


def battle(ts, attack=True, opp="#O", kind="legend", stars=3, pct=100):
    return {
        "battleTimestamp": ts,
        "battleType": kind,
        "attack": attack,
        "opponentPlayerTag": opp,
        "opponentName": "Opp",
        "opponentTownHallLevel": 17,
        "stars": stars,
        "destructionPercentage": pct,
        "armyShareCode": "u1x2",
    }


async def test_battle_log_records_exact_battles(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261107T110000.000Z", opp="#OLD")]
    coc.player = legend_player(5000)
    await col._poll_player("#A", NOW)  # first sight: old battle backfilled silently, no alert
    assert not [e for n, e in bot.events if n == "clash_legend_battle"]
    old = await bot.db.fetchone("SELECT * FROM legend_events WHERE opponent_tag = '#OLD'")
    assert (old["trophies"], old["trophies_after"]) == (40, 5000)
    coc.http.items = [battle("20261107T120030.000Z", opp="#NEW", stars=2, pct=88)] + coc.http.items
    coc.player = legend_player(5028)
    await col._poll_player("#A", NOW + timedelta(minutes=1))
    (e,) = [e for n, e in bot.events if n == "clash_legend_battle"]
    assert (e.kind, e.trophies, e.trophies_after, e.opponent_tag, e.stars) == ("attack", 28, 5028, "#NEW", 2)
    assert e.from_battle_log and e.event_id
    row = await bot.db.fetchone("SELECT * FROM legend_events WHERE opponent_tag = '#NEW'")
    assert (row["army_share_code"], row["legend_day"]) == ("u1x2", "2026-11-07")
    await col._poll_player("#A", NOW + timedelta(minutes=2))  # re-reading the log adds nothing
    assert await bot.db.fetchval("SELECT COUNT(*) FROM legend_events") == 2


async def test_trophies_before_battle_appears_are_carried(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [battle("20261107T110000.000Z")]
    coc.player = legend_player(5000)
    await col._poll_player("#A", NOW)
    coc.player = legend_player(4984)  # trophies dropped, battle log not updated yet
    await col._poll_player("#A", NOW + timedelta(minutes=1))
    assert not [e for n, e in bot.events if n == "clash_legend_battle"]
    coc.http.items = [
        battle("20261107T120000.000Z", attack=False, opp="#D", stars=2, pct=50)
    ] + coc.http.items
    await col._poll_player("#A", NOW + timedelta(minutes=12))  # periodic re-check finds it
    (e,) = [e for n, e in bot.events if n == "clash_legend_battle"]
    assert (e.kind, e.trophies, e.opponent_tag) == ("defense", -16, "#D")


async def test_units_boosts_and_clan_moves(setup):
    bot, coc, col = setup
    coc.player = legend_player(5000, units={"Barbarian": 11})
    await col._poll_player("#A", NOW)
    coc.player = legend_player(
        5000, units={"Barbarian": 12, "Archer": 1}, supers=("Super Minion",), clan="#X"
    )
    await col._poll_player("#A", NOW + timedelta(minutes=1))
    by = {n: e for n, e in bot.events}
    assert set(by["clash_units_upgraded"].changes) == {
        ("Troop", "Barbarian", 11, 12),
        ("Troop", "Archer", None, 1),
    }
    assert by["clash_super_troops_boosted"].troops == ("Super Minion",)
    moved = by["clash_player_clan_changed"]
    assert (moved.old_clan_tag, moved.new_clan_tag) == ("#C", "#X")


async def test_clan_settings_changes(setup):
    bot, coc, col = setup
    c = clan_obj([m("#A", "Alice")])
    c._raw_data = {"description": "old", "requiredTownhallLevel": 14, "labels": []}
    coc.clan = c
    await col._poll_clan("#C", NOW)
    c2 = clan_obj([m("#A", "Alice")])
    c2._raw_data = {"description": "new", "requiredTownhallLevel": 14, "labels": []}
    coc.clan = c2
    await col._poll_clan("#C", NOW)
    (e,) = [e for n, e in bot.events if n == "clash_clan_settings"]
    assert e.changes == (("description", "old", "new"),)


async def test_cycles_keep_at_most_api_concurrency_in_flight(db):
    coc = FakeCoc()
    bot = FakeBot(db, coc)
    bot.config.api_concurrency = 3
    for i in range(10):
        await db.add_guild_clan(1, f"#C{i}")
    running = peak = 0

    async def slow_clan(tag):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    coc.get_clan = slow_clan
    await Collector(bot)._poll_clans()
    assert peak == 3


def spy_writes(db):
    writes, orig = [], db.save_snapshot

    async def spy(key, data, now_iso):
        writes.append(key)
        await orig(key, data, now_iso)

    db.save_snapshot = spy
    return writes


async def test_unchanged_player_snapshot_only_updates_its_time(setup):
    bot, coc, col = setup
    coc.player = player_obj()
    await col._poll_player("#A", NOW)
    writes = spy_writes(bot.db)
    await col._poll_player("#A", NOW + timedelta(minutes=1))
    assert "player:#A" not in writes
    times = await bot.db.load_snapshot_times("player:")
    assert times["player:#A"] == (NOW + timedelta(minutes=1)).isoformat()
    coc.player = player_obj(trophies=5030, attack_wins=11)
    await col._poll_player("#A", NOW + timedelta(minutes=2))
    assert writes.count("player:#A") == 1
    saved = await bot.db.load_snapshots("player:")
    assert saved["player:#A"]["trophies"] == 5030


async def test_unchanged_clan_snapshot_isnt_rewritten_even_when_members_reorder(setup):
    bot, coc, col = setup
    coc.clan = clan_obj([m("#A", "Alice"), m("#B", "Bob")])
    await col._poll_clan("#C", NOW)
    writes = spy_writes(bot.db)
    coc.clan = clan_obj([m("#B", "Bob"), m("#A", "Alice")])
    await col._poll_clan("#C", NOW + timedelta(minutes=1))
    assert "clan:#C" not in writes


async def test_restart_doesnt_rewrite_unchanged_snapshots(setup):
    bot, coc, col = setup
    coc.player = player_obj()
    await col._poll_player("#A", NOW)
    col2 = Collector(bot)
    for loop in col2._loops:
        loop.start = lambda *a, **k: None
    await col2.start()
    writes = spy_writes(bot.db)
    await col2._poll_player("#A", NOW + timedelta(minutes=1))
    assert "player:#A" not in writes


async def test_unchanged_clan_snapshot_still_counts_as_read_for_the_cleanup(setup):
    # The privacy cleanup deletes snapshots not read for 30 days; a clan that's still tracked but
    # hasn't changed must keep a fresh time, or its baseline would be deleted while in use.
    bot, coc, col = setup
    coc.clan = clan_obj([m("#A", "Alice")])
    await col._poll_clan("#C", NOW)
    await col._poll_clan("#C", NOW + timedelta(days=40))
    times = await bot.db.load_snapshot_times("clan:")
    assert times["clan:#C"] == (NOW + timedelta(days=40)).isoformat()


async def clan_with(col, coc, members, when=NOW):
    coc.clan = clan_obj(members)
    await col._poll_clan("#C", when)


async def test_clan_read_flags_active_members_and_a_read_clears_it(setup):
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "A"), m("#B", "B"), m("#D", "D")])
    await clan_with(
        col,
        coc,
        [m("#A", "A", donations=3), m("#B", "B", received=40), m("#D", "D", trophies=4980)],
        NOW + timedelta(minutes=1),
    )
    assert col._active == {"#A"}
    coc.player = player_obj(tag="#A")
    await col._poll_player("#A", NOW + timedelta(minutes=2))
    assert col._active == set()


async def test_trophy_rise_across_reset_doesnt_flag(setup):
    bot, coc, col = setup
    before, after = NOW.replace(hour=4, minute=59), NOW.replace(hour=5, minute=1)
    await clan_with(col, coc, [m("#A", "A"), m("#B", "B")], before)
    await clan_with(col, coc, [m("#A", "A", trophies=5100), m("#B", "B", donations=2)], after)
    assert col._active == {"#B"}


async def test_promotion_seen_in_clan_read_makes_player_live(setup):
    bot, coc, col = setup
    coc.player = player_obj(league=NS(name="Legend II"))
    await col._poll_player("#A", NOW)
    await clan_with(col, coc, [m("#A", "Alice", league=NS(name="Legend I"))], NOW + timedelta(minutes=1))
    assert col._league_of("#A") == "Legend I"


async def test_live_players_read_even_with_no_budget_left(setup, monkeypatch):
    bot, coc, col = setup
    monkeypatch.setattr("clashhero.services.collector.QUIET_BUDGET_SHARE", 0)
    await clan_with(
        col, coc, [m("#L", "L", league=NS(name="Legend I")), m("#Q", "Q", league=NS(name="Gold"))]
    )
    col._player_seen["#Q"] = NOW - timedelta(minutes=30)

    async def follows():
        return {"#F"}

    col.register_player_source(follows)
    await col._poll_players()
    assert coc.calls == ["#F", "#L"]
    assert col._last_player_cycle.not_reached == 1


async def test_everyone_is_read_every_cycle_when_there_is_room(setup):
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "A", league=NS(name="Gold")), m("#B", "B", league=NS(name="Gold"))])
    await col._poll_players()
    await col._poll_players()
    assert sorted(coc.calls) == ["#A", "#A", "#B", "#B"]


async def test_quiet_reads_pause_during_the_daily_ranking(setup):
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "A", league=NS(name="Gold"))])
    col._player_seen["#A"] = NOW - timedelta(minutes=5)
    col.ranking_running = True
    col._busy = True  # the last cycle didn't reach everyone
    await col._poll_players()
    assert coc.calls == []


async def test_falling_behind_is_logged_once(setup, caplog):
    bot, coc, col = setup
    with caplog.at_level(logging.INFO):
        for i in range(7):
            col._record_cycle(CycleStats("clans", 75.0, 60.0), NOW + timedelta(minutes=i))
        col._record_cycle(CycleStats("clans", 5.0, 60.0), NOW + timedelta(minutes=8))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "API keys" in r.message]
    assert len(warnings) == 1
    assert any(r.levelno == logging.INFO and "caught up" in r.message for r in caplog.records)


async def test_restart_holds_the_warning(setup):
    bot, coc, col = setup
    for loop in col._loops:
        loop.start = lambda *a, **k: None
    await col.start()
    assert col.pace.record(CycleStats("players", 5, 60, oldest_read_age=9999, not_reached=3), NOW) is None


async def test_a_player_the_api_cant_find_doesnt_count_as_falling_behind(setup):
    # A deleted or banned linked account never reads successfully; its age must count from the
    # last attempt, or the bot would report falling behind forever.
    bot, coc, col = setup
    col.player_tags_to_poll = lambda: _tags({"#GONE"})
    col._player_seen["#GONE"] = NOW - timedelta(days=3)
    await col._poll_players()  # coc.player is None: the read finds nothing
    assert col.pace.last["players"].oldest_read_age < 60


async def _tags(v):
    return v


async def test_the_nightly_ranking_pause_isnt_falling_behind(setup, monkeypatch):
    # Quiet reads pause while the daily Legend I ranking runs (up to ~15 minutes): that pause, and
    # the catch-up right after it, must not be reported as falling behind.
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "A", league=NS(name="Gold"))])
    col._player_seen["#A"] = datetime.now(UTC) - timedelta(minutes=20)
    col._busy = True  # big enough that quiet reads pause for the ranking

    async def ranking(now):
        await col._poll_players()  # a player cycle while the ranking runs
        return []

    monkeypatch.setattr(col, "build_legend_ranking", ranking)
    monkeypatch.setattr("clashhero.services.collector.LEGEND_RANK_TAKES", timedelta(0))  # at any hour
    await col._rank_legend_one()
    assert not col.pace.behind
    after = CycleStats("players", 5, 60, oldest_read_age=1200, not_reached=1)
    assert col.pace.record(after, datetime.now(UTC)) is None  # the catch-up after it is held


async def test_quiet_reads_keep_going_during_the_ranking_while_there_is_room(setup):
    # At today's size every cycle reaches everyone, so the nightly ranking slows nobody down.
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "A", league=NS(name="Gold"))])
    col._player_seen["#A"] = NOW - timedelta(minutes=5)
    await col._poll_players()  # reaches everyone
    col.ranking_running = True
    coc.calls.clear()
    await col._poll_players()
    assert coc.calls == ["#A"]


async def test_battle_log_refresh_counts_from_the_last_battle_log_read(setup, monkeypatch):
    import clashhero.services.collector as collector_mod

    bot, coc, col = setup
    await clan_with(col, coc, [m("#D", "D", league=NS(name="Dragon League 28"))])
    now = datetime.now(UTC)
    col._player_seen["#D"] = now - timedelta(minutes=2)  # read as a quiet player 2 minutes ago
    col._battlelog_fetched["#D"] = now - timedelta(minutes=11)
    plans = []
    real_plan = collector_mod.plan_player_reads

    def spy(*a, **k):
        plans.append(real_plan(*a, **k))
        return plans[-1]

    monkeypatch.setattr(collector_mod, "plan_player_reads", spy)
    await col._poll_players()
    assert "#D" in plans[0].due


async def test_a_rolled_back_snapshot_is_written_again(setup):
    bot, coc, col = setup
    coc.player = player_obj()
    await col._poll_player("#A", NOW)
    coc.player = player_obj(trophies=5030, attack_wins=11)
    with pytest.raises(RuntimeError):
        async with bot.db.batch():  # something else in the same transaction fails: all of it rolls back
            await col._poll_player("#A", NOW + timedelta(minutes=1))
            raise RuntimeError("boom")
    await col._poll_player("#A", NOW + timedelta(minutes=2))
    saved = await bot.db.load_snapshots("player:")
    assert saved["player:#A"]["trophies"] == 5030


async def test_a_snapshot_deleted_by_the_cleanup_is_written_again(setup):
    bot, coc, col = setup
    coc.player = player_obj()
    await col._poll_player("#A", NOW)
    await bot.db.execute("DELETE FROM snapshot_cache WHERE key = 'player:#A'")
    await col._poll_player("#A", NOW + timedelta(minutes=1))
    assert "player:#A" in await bot.db.load_snapshots("player:")


async def test_cwl_positions_are_stored_one_to_n(setup):
    """The API numbers a CWL lineup with gaps (1, 2, 3, 5, ... 22): members and attacks are stored
    1-N on each side, as the game shows them."""
    bot, coc, col = setup
    hit = NS(
        order=1,
        attacker_tag="#B",
        defender_tag="#Y",
        stars=3,
        destruction=100.0,
        duration=90,
        is_fresh_attack=True,
    )
    war = war_obj("inWar", [hit])
    war.opponent.members = [war_member("#A", "Alice", 1), war_member("#B", "Bob", 17)]
    war.clan.members = [war_member("#X", "Xeno", 3), war_member("#Y", "Yan", 22)]
    coc.war = war
    await col._poll_war("#C", NOW)
    rows = await bot.db.fetchall("SELECT player_tag, map_position FROM war_members ORDER BY player_tag")
    assert [(r["player_tag"], r["map_position"]) for r in rows] == [
        ("#A", 1),
        ("#B", 2),
        ("#X", 1),
        ("#Y", 2),
    ]
    a = await bot.db.fetchone("SELECT attacker_pos, defender_pos FROM war_attacks")
    assert (a["attacker_pos"], a["defender_pos"]) == (2, 2)


# ------------------------------------------------------------------ when clans are read

RESET = datetime(2026, 11, 8, 5, tzinfo=UTC)
ALICE, BOB, DAN = m("#A", "Alice"), m("#B", "Bob"), m("#D", "Dan")


async def moves(db):
    """Every join and leave stored: (player, kind, when it was noticed, the clan's read before that)."""
    rows = await db.fetchall("SELECT * FROM clan_membership_events ORDER BY id")
    return [
        (
            r["player_tag"],
            r["kind"],
            datetime.fromisoformat(r["occurred_at"]),
            datetime.fromisoformat(r["last_read"]) if r["last_read"] else None,
        )
        for r in rows
    ]


async def test_moves_keep_when_the_clan_was_read_before(setup):
    """A long hole between two reads hides when a player came or went: each join and leave keeps
    the time of the read before the one that noticed it, whether or not that one saw a change."""
    bot, coc, col = setup
    at = [NOW + timedelta(minutes=i) for i in range(4)]
    await clan_with(col, coc, [ALICE, BOB], at[0])
    assert await moves(bot.db) == []  # the first read: nothing to compare with
    await clan_with(col, coc, [ALICE, BOB], at[1])
    await clan_with(col, coc, [BOB, DAN], at[2])
    await clan_with(col, coc, [DAN], at[3])
    assert await moves(bot.db) == [
        ("#D", "join", at[2], at[1]),
        ("#A", "leave", at[2], at[1]),
        ("#B", "leave", at[3], at[2]),
    ]


async def test_a_clan_answer_without_its_members_is_no_read(setup, caplog):
    """A clan always has somebody: taken at its word, that answer has everyone leaving at once."""
    bot, coc, col = setup
    at = [NOW + timedelta(minutes=i) for i in range(4)]
    await clan_with(col, coc, [ALICE, BOB], at[0])
    await clan_with(col, coc, [], at[1])
    assert await moves(bot.db) == [] and bot.events == []
    assert "without its members" in caplog.text
    await clan_with(col, coc, [BOB], at[2])
    assert await moves(bot.db) == [("#A", "leave", at[2], at[0])]
    await clan_with(col, coc, [], at[3])  # the last one can leave, though
    assert (await moves(bot.db))[1:] == [("#B", "leave", at[3], at[2])]


async def test_a_move_with_no_known_read_before_it_says_so(setup):
    bot, coc, col = setup
    col._clans["#C"] = ClanSnap.from_coc(clan_obj([ALICE, BOB]))  # nothing tells when this was read
    await clan_with(col, coc, [BOB, DAN])
    assert await moves(bot.db) == [("#D", "join", NOW, None), ("#A", "leave", NOW, None)]


async def test_the_read_before_is_known_after_a_restart(setup):
    """The bot being off is the longest hole there is: Bob left somewhere in those eight hours."""
    bot, coc, col = setup
    last = NOW - timedelta(hours=8)
    await clan_with(col, coc, [ALICE, BOB], last - timedelta(hours=1))
    await clan_with(col, coc, [ALICE, BOB], last)  # nothing new: only the read's time is stored
    col = await restarted(bot)
    await clan_with(col, coc, [ALICE, DAN], NOW)
    assert await moves(bot.db) == [("#D", "join", NOW, last), ("#B", "leave", NOW, last)]


def slow_clan(coc, clock, members, seconds):
    """The API answers clan reads with ``members``, this many seconds after it was asked."""

    async def get_clan(tag):
        clock.now += timedelta(seconds=seconds)
        return clan_obj(members)

    coc.get_clan = get_clan


async def read_dates(db):
    """What the last clan read is dated: (its joins and leaves, the snapshot, the clan's row)."""
    noticed = {at for _, _, at, _ in await moves(db)}
    stored = (
        (await db.load_snapshot_times("clan:"))["clan:#C"],
        (await db.get_clan_row("#C"))["updated_at"],
    )
    return noticed, *(datetime.fromisoformat(t) for t in stored)


async def test_a_clan_read_answered_after_the_reset_is_dated_after_it(setup, clock):
    """Alice left at 05:00:05, when the season was over. The cycle that noticed it began at
    04:59:58: dated then, she'd be out at the season's last reset and lose her prize."""
    bot, coc, col = setup
    clock.now = before = RESET - timedelta(seconds=62)
    slow_clan(coc, clock, [ALICE, BOB], 1)
    await col._poll_clans()
    clock.now = RESET - timedelta(seconds=2)
    slow_clan(coc, clock, [BOB, DAN], 12)
    await col._poll_clans()
    answered = RESET + timedelta(seconds=10)
    assert await read_dates(bot.db) == ({answered}, answered, answered)
    assert await moves(bot.db) == [("#D", "join", answered, before), ("#A", "leave", answered, before)]
    assert col.last_success["clans"] == RESET - timedelta(seconds=2)  # the cycle keeps its start
    clock.now = RESET + timedelta(seconds=58)
    slow_clan(coc, clock, [DAN], 1)
    await col._poll_clans()
    assert (await moves(bot.db))[-1] == ("#B", "leave", RESET + timedelta(seconds=58), answered)


async def test_a_clan_read_answered_before_the_reset_keeps_its_cycles_time(setup, clock):
    bot, coc, col = setup
    clock.now = RESET - timedelta(seconds=120)
    slow_clan(coc, clock, [ALICE, BOB], 1)
    await col._poll_clans()
    clock.now = began = RESET - timedelta(seconds=60)
    slow_clan(coc, clock, [BOB], 59)
    await col._poll_clans()
    assert await read_dates(bot.db) == ({began}, began, began)


async def test_a_clan_read_on_demand_is_dated_after_the_reset_too(setup, clock):
    """/setup clan reads the clan at once, outside the cycles."""
    bot, coc, col = setup
    await clan_with(col, coc, [ALICE, BOB], RESET - timedelta(minutes=1))
    clock.now = RESET - timedelta(seconds=1)
    slow_clan(coc, clock, [BOB], 3)
    await col.refresh_clan_now("#C")
    answered = RESET + timedelta(seconds=2)
    assert await read_dates(bot.db) == ({answered}, answered, answered)


async def test_an_answer_overtaken_by_another_read_is_dropped(setup, clock):
    """/setup clan reads the clan while the cycle's own read, answered with the list from before Alice
    left, is still under way. Stored under the time its cycle began, that older list would have her join
    before she left, and so be out at every reset of the season."""
    bot, coc, col = setup
    before, meanwhile = NOW - timedelta(minutes=1), NOW + timedelta(seconds=20)
    await clan_with(col, coc, [ALICE, BOB], before)

    async def slow_answer(tag):
        clock.now = meanwhile
        slow_clan(coc, clock, [BOB], 0)
        await col.refresh_clan_now(tag)
        clock.now += timedelta(seconds=20)
        return clan_obj([ALICE, BOB])

    coc.get_clan = slow_answer
    clock.now = NOW
    await col._poll_clans()
    assert await read_dates(bot.db) == ({meanwhile}, meanwhile, meanwhile)
    clock.now = NOW + timedelta(minutes=1)
    await col._poll_clans()
    assert await moves(bot.db) == [("#A", "leave", meanwhile, before)]


async def test_two_reads_of_a_clan_at_once_notice_a_move_once(setup, clock):
    bot, coc, col = setup
    await clan_with(col, coc, [ALICE, BOB], NOW - timedelta(minutes=1))
    asked, both = [], asyncio.Event()

    async def get_clan(tag):
        asked.append(tag)
        if len(asked) == 2:
            both.set()
        await both.wait()
        return clan_obj([BOB])

    coc.get_clan = get_clan
    await asyncio.wait_for(asyncio.gather(col._poll_clans(), col.refresh_clan_now("#C")), 5)
    assert await moves(bot.db) == [("#A", "leave", NOW, NOW - timedelta(minutes=1))]
    assert [name for name, _ in bot.events] == ["clash_member_leave"]


async def test_a_read_that_couldnt_be_stored_is_made_good_by_the_next(setup, monkeypatch):
    """The disk was full, say. If her leave were lost, Alice coming back later would look like her
    first day in the clan. Nothing is posted before it's stored, so nothing is posted twice."""
    bot, coc, col = setup
    at = [NOW + timedelta(minutes=i) for i in range(3)]
    await clan_with(col, coc, [ALICE, BOB], at[0])

    async def disk_full():
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(bot.db.conn, "commit", disk_full)
        with pytest.raises(sqlite3.OperationalError):
            await clan_with(col, coc, [BOB, DAN], at[1])
    await clan_with(col, coc, [BOB, DAN], at[2])
    assert await moves(bot.db) == [("#D", "join", at[2], at[0]), ("#A", "leave", at[2], at[0])]
    assert [name for name, _ in bot.events] == ["clash_member_join", "clash_member_leave"]


async def test_a_read_time_in_the_future_doesnt_stop_the_reads(setup, clock):
    """The computer's clock was a day ahead when the clan was last read, and has been set right."""
    bot, coc, col = setup
    await clan_with(col, coc, [ALICE, BOB], NOW + timedelta(days=1))
    coc.clan = clan_obj([BOB])
    await col._poll_clans()
    assert [(tag, kind, at) for tag, kind, at, _ in await moves(bot.db)] == [("#A", "leave", NOW)]


async def test_a_trophy_rise_counts_after_a_restart_unless_the_reset_came_between(setup):
    """The first read after a restart knows when the last one was: within a legend day only an
    attack raises trophies, across the 05:00 UTC reset the reset may have."""
    bot, coc, col = setup
    await clan_with(col, coc, [ALICE, BOB], RESET - timedelta(minutes=20))
    col = await restarted(bot)
    up = m("#A", "Alice", trophies=5030)
    await clan_with(col, coc, [up, BOB], RESET - timedelta(minutes=10))
    assert col._active == {"#A"}
    col = await restarted(bot)
    await clan_with(col, coc, [up, m("#B", "Bob", trophies=5030)], RESET + timedelta(minutes=1))
    assert col._active == set()


# ------------------------------------------------------------------ raids read on demand


class RaidLogs:
    """The game's raid logs, newest weekend first, as coc.py gives them out: it repeats an answer for as
    long as the game said that it stays good, unless it's told not to."""

    def __init__(self, coc, **logs):
        self.logs = {f"#{tag}": log for tag, log in logs.items()}
        self.memory, coc.get_raid_log = {}, self.answer

    async def answer(self, tag, *, limit, lookup_cache=True, update_cache=True):
        if lookup_cache and tag in self.memory:
            return self.memory[tag]
        if isinstance(self.logs[tag], Exception):
            raise self.logs[tag]
        found = self.logs[tag][:limit]
        if update_cache:
            self.memory[tag] = found
        return found


def raid_obj(attacks, start=NOW, state="ongoing"):
    alice = NS(
        tag="#A", name="Alice", attack_count=attacks, attack_limit=5, capital_resources_looted=900 * attacks
    )
    return NS(
        start_time=NS(time=start),
        end_time=NS(time=start + timedelta(days=3)),
        state=state,
        total_loot=900 * attacks,
        attack_count=attacks,
        destroyed_district_count=0,
        members=[alice],
    )


async def raids_of(db):
    return [tuple(r) for r in await db.fetchall("SELECT clan_tag, state, attack_count FROM raid_seasons")]


async def test_a_raid_weekend_read_on_demand_is_as_the_game_has_it_now(setup):
    """The bot's own read was a moment before the leader started it."""
    bot, coc, col = setup
    game = RaidLogs(coc, C=[])
    await col._poll_raid("#C")
    game.logs["#C"] = [raid_obj(1)]
    assert await col.refresh_raids_now(["#C"]) and await raids_of(bot.db) == [("#C", "ongoing", 1)]


async def test_attacks_in_a_raid_weekend_show_that_somebody_was_online(setup):
    bot, coc, col = setup
    await bot.db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#A', 'Alice', '')")
    game = RaidLogs(coc, C=[raid_obj(2)])
    await col._poll_raid("#C")  # made some time before the first look
    assert await signs_of(bot.db) == (0, None)
    game.logs["#C"] = [raid_obj(4)]
    await col.refresh_raids_now(["#C"])
    counted, last_seen = await signs_of(bot.db)
    assert counted == 1 and last_seen


async def test_a_raid_weekend_read_on_demand_isnt_repeated_to_the_next_cycle(setup):
    bot, coc, col = setup
    game = RaidLogs(coc, C=[raid_obj(1)])
    await col.refresh_raids_now(["#C"])
    game.logs["#C"] = [raid_obj(2)]
    await col._poll_raid("#C")
    assert await raids_of(bot.db) == [("#C", "ongoing", 2)]


@pytest.mark.parametrize(
    "failure",
    [coc_lib.GatewayError(NS(status=504, reason="Gateway Timeout"), {}), KeyError("startTime")],
    ids=["down", "unreadable"],
)
async def test_raids_read_on_demand_say_whether_the_game_answered_for_all_of_them(setup, failure):
    bot, coc, col = setup
    game = RaidLogs(coc, C=[raid_obj(1)], D=failure, E=[])
    assert not await col.refresh_raids_now(["#C", "#D", "#E"])
    assert await raids_of(bot.db) == [("#C", "ongoing", 1)]
    game.logs["#D"] = []  # it was in none so far
    assert await col.refresh_raids_now(["#C", "#D", "#E"])


async def test_raids_read_on_demand_dont_wait_minutes_for_the_game(setup, monkeypatch):
    bot, coc, col = setup

    async def silent(tag, **_):
        await asyncio.sleep(180)  # coc.py goes on trying for that long

    coc.get_raid_log = silent
    monkeypatch.setattr("clashhero.services.collector.ANSWER_SECONDS", 0.01)
    assert not await asyncio.wait_for(col.refresh_raids_now(["#C"]), 2)


# ------------------------------------------------------------------ last seen

SEASON_START = datetime(2026, 11, 30, 5, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def ranked_player(trophies, league="Legend League III", **kw):
    p = player_obj(trophies=trophies, **kw)
    p._raw_data = {"leagueTier": {"name": league}}
    return p


def ranked_battle(at, **kw):
    return battle(f"{at:%Y%m%dT%H%M%S}.000Z", kind="ranked", **kw)


async def read_player(col, coc, at, player):
    coc.player = player
    await col._poll_player("#A", at)


async def seen(db):
    """When Alice was last seen, and how often she was noticed playing."""
    at = (await db.get_player_row("#A"))["last_seen"]
    count = await db.fetchval("SELECT COALESCE(SUM(count), 0) FROM activity WHERE player_tag = '#A'")
    return datetime.fromisoformat(at) if at else None, count


@pytest.mark.parametrize("league", ["Legend League I", "Legend League III", "Witch League 17"])
async def test_the_season_reset_marks_nobody_as_seen(setup, league):
    """At 05:00 UTC the game sets donations and attack wins back to 0, trophies to 0 or 5000."""
    bot, coc, col = setup
    before = ranked_player(4949, league, attack_wins=12, donations=1200, received=300)
    await read_player(col, coc, SEASON_START - 2 * MINUTE, before)
    after = ranked_player(5000 if league == "Legend League I" else 0, league, attack_wins=0)
    await read_player(col, coc, SEASON_START + 2 * MINUTE, after)
    assert await seen(bot.db) == (None, 0)


async def test_a_weekly_floor_the_api_shows_late_marks_nobody_as_seen(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    for minute, trophies in ((-1, 4949), (1, 4949), (3, 5000)):
        alice = ranked_player(trophies, "Legend League I")
        await read_player(col, coc, SEASON_START + minute * MINUTE, alice)
    assert await seen(bot.db) == (None, 0)


async def test_being_kicked_doesnt_mark_a_player_as_seen(setup):
    bot, coc, col = setup
    await read_player(col, coc, NOW, player_obj(donations=50))
    await read_player(col, coc, NOW + MINUTE, player_obj(clan=None, role=None, war_opted_in=None))
    assert await seen(bot.db) == (None, 0)


async def test_a_defense_below_legend_one_doesnt_mark_a_player_as_seen(setup):
    """It wins trophies, like an attack. Only the battle log tells the two apart."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(300))
    coc.http.items = [ranked_battle(NOW, attack=False, stars=2, pct=75)]
    await read_player(col, coc, NOW + 3 * MINUTE, ranked_player(316))
    assert await seen(bot.db) == (None, 0)
    coc.http.items.insert(0, ranked_battle(NOW + 4 * MINUTE))
    await read_player(col, coc, NOW + 7 * MINUTE, ranked_player(356))
    assert await seen(bot.db) == (NOW + 7 * MINUTE, 1)


async def test_an_attack_counts_when_the_battle_log_couldnt_be_read_before(setup):
    """The first look at a battle log: its older battles are history, those since the last read aren't."""
    bot, coc, col = setup
    await read_player(col, coc, NOW, ranked_player(300))
    coc.http = FakeHttp()
    coc.http.items = [ranked_battle(NOW - timedelta(hours=5), opp="#OLD")]
    await read_player(col, coc, NOW + MINUTE, ranked_player(300))
    assert await seen(bot.db) == (None, 0)
    col._battle_cursors.clear()
    coc.http.items.insert(0, ranked_battle(NOW + MINUTE))
    await read_player(col, coc, NOW + 4 * MINUTE, ranked_player(340))
    assert await seen(bot.db) == (NOW + 4 * MINUTE, 1)


@pytest.mark.parametrize("trophies", [340, 300])  # while they stay the same, the log isn't read
async def test_an_attack_the_battle_log_shows_late_counts_once(setup, trophies):
    """The game's win counter, where it works, shows the attack minutes before the log does."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [ranked_battle(NOW - 60 * MINUTE, opp="#OLD")]
    await read_player(col, coc, NOW, ranked_player(300, attack_wins=5))
    won = ranked_player(trophies, attack_wins=6)
    await read_player(col, coc, NOW + 2 * MINUTE, won)
    coc.http.items.insert(0, ranked_battle(NOW + MINUTE))
    await read_player(col, coc, NOW + 12 * MINUTE, won)
    assert await seen(bot.db) == (NOW + 12 * MINUTE, 1)


async def test_an_attack_counts_though_the_battle_log_shows_a_newer_defense_first(setup):
    """Alice was still attacking when somebody began and finished an attack on her."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [ranked_battle(NOW - 60 * MINUTE, opp="#OLD")]
    await read_player(col, coc, NOW, ranked_player(300))
    defense = ranked_battle(NOW + 2 * MINUTE, attack=False, stars=1, pct=40)
    coc.http.items.insert(0, defense)
    await read_player(col, coc, NOW + 3 * MINUTE, ranked_player(331))
    assert await seen(bot.db) == (None, 0)
    coc.http.items.insert(1, ranked_battle(NOW + MINUTE))
    await read_player(col, coc, NOW + 4 * MINUTE, ranked_player(371))
    assert await seen(bot.db) == (NOW + 4 * MINUTE, 1)
    await read_player(col, coc, NOW + 15 * MINUTE, ranked_player(371))  # the log is read again
    assert await seen(bot.db) == (NOW + 4 * MINUTE, 1)


async def test_battles_in_a_lower_league_are_no_news_at_a_promotion(setup):
    """Alice's battle log was followed before she was relegated. She attacked the day after that."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    coc.http.items = [ranked_battle(NOW, opp="#OLD")]
    monday = datetime(2026, 11, 9, 5, tzinfo=UTC)
    await read_player(col, coc, monday - MINUTE, ranked_player(300, "Dragon League 28"))
    await read_player(col, coc, monday + MINUTE, ranked_player(0, "Titan League 27"))
    attack = monday + timedelta(days=1)
    coc.http.items.insert(0, ranked_battle(attack))
    await read_player(col, coc, attack + 2 * MINUTE, ranked_player(40, "Titan League 27"))
    monday += timedelta(days=7)
    await read_player(col, coc, monday - MINUTE, ranked_player(40, "Titan League 27"))
    await read_player(col, coc, monday + MINUTE, ranked_player(0, "Dragon League 28"))
    assert await seen(bot.db) == (attack + 2 * MINUTE, 1)
    assert "clash_legend_battle" not in [name for name, _ in bot.events]


async def test_below_dragon_league_28_the_battle_log_is_read_when_trophies_rise(setup):
    """Those leagues' battles aren't stored: the log only tells whether the player attacked."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Witch League 17"))
    await read_player(col, coc, NOW + MINUTE, ranked_player(100, "Witch League 17"))
    assert coc.http.reads == 0
    coc.http.items = [ranked_battle(NOW + MINUTE, attack=False, stars=1, pct=40)]
    await read_player(col, coc, NOW + 4 * MINUTE, ranked_player(131, "Witch League 17"))
    assert (await seen(bot.db), coc.http.reads) == ((None, 0), 1)
    coc.http.items.insert(0, ranked_battle(NOW + 20 * MINUTE))
    await read_player(col, coc, NOW + 23 * MINUTE, ranked_player(171, "Witch League 17"))
    assert (await seen(bot.db), coc.http.reads) == ((NOW + 23 * MINUTE, 1), 2)
    assert await bot.db.fetchall("SELECT * FROM legend_events") == []
    assert await bot.db.load_snapshots("battles:") == {}


async def test_below_dragon_league_28_a_battle_the_log_shows_late_is_looked_for_again(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Witch League 17"))
    await read_player(col, coc, NOW + 3 * MINUTE, ranked_player(140, "Witch League 17"))
    assert await seen(bot.db) == (None, 0)
    coc.http.items = [ranked_battle(NOW)]
    await read_player(col, coc, NOW + 4 * MINUTE, ranked_player(140, "Witch League 17"))
    assert await seen(bot.db) == (NOW + 4 * MINUTE, 1)
    reads = coc.http.reads
    await read_player(col, coc, NOW + 5 * MINUTE, ranked_player(140, "Witch League 17"))
    assert (await seen(bot.db), coc.http.reads) == ((NOW + 4 * MINUTE, 1), reads)


async def test_below_dragon_league_28_an_attack_counts_though_the_log_shows_a_defense_first(setup):
    """Both raised the trophies before the battle log showed either."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Witch League 17"))
    await read_player(col, coc, NOW + MINUTE, ranked_player(131, "Witch League 17"))
    coc.http.items = [ranked_battle(NOW - MINUTE, attack=False, stars=1, pct=40)]
    await read_player(col, coc, NOW + 2 * MINUTE, ranked_player(171, "Witch League 17"))
    assert await seen(bot.db) == (None, 0)
    coc.http.items.insert(0, ranked_battle(NOW))
    await read_player(col, coc, NOW + 4 * MINUTE, ranked_player(171, "Witch League 17"))
    assert await seen(bot.db) == (NOW + 4 * MINUTE, 1)


async def test_below_dragon_league_28_a_battle_that_never_shows_isnt_looked_for_forever(setup):
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Witch League 17"))
    for minute in range(1, 120):
        await read_player(col, coc, NOW + minute * MINUTE, ranked_player(140, "Witch League 17"))
    assert await seen(bot.db) == (None, 0)
    assert coc.http.reads <= 31


async def test_a_battle_that_never_showed_isnt_looked_for_after_a_stay_in_a_higher_league(setup):
    """What Alice did up there has counted already."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Titan League 27"))
    await read_player(col, coc, NOW + MINUTE, ranked_player(140, "Titan League 27"))  # never explained
    attack = NOW + timedelta(days=3)
    await read_player(col, coc, attack - MINUTE, ranked_player(0, "Dragon League 28"))
    coc.http.items = [ranked_battle(attack)]
    await read_player(col, coc, attack + MINUTE, ranked_player(40, "Dragon League 28"))
    for minute in (0, 1):
        relegated = attack + timedelta(days=4) + minute * MINUTE
        await read_player(col, coc, relegated, ranked_player(0, "Titan League 27"))
    assert await seen(bot.db) == (attack + MINUTE, 1)


@pytest.mark.parametrize("wins", [0, 1])  # whether the game's win counter shows the attack too
async def test_below_dragon_league_28_a_defense_soon_after_an_attack_doesnt_count_it_again(setup, wins):
    """The battle log is read for the defense's trophies, and still shows the attack."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Witch League 17", attack_wins=0))
    coc.http.items = [ranked_battle(NOW)]
    await read_player(col, coc, NOW + 2 * MINUTE, ranked_player(140, "Witch League 17", attack_wins=wins))
    coc.http.items.insert(0, ranked_battle(NOW + 5 * MINUTE, attack=False, stars=1, pct=40))
    await read_player(col, coc, NOW + 7 * MINUTE, ranked_player(171, "Witch League 17", attack_wins=wins))
    assert await seen(bot.db) == (NOW + 2 * MINUTE, 1)
    coc.http.items.insert(0, ranked_battle(NOW + 8 * MINUTE))
    await read_player(col, coc, NOW + 10 * MINUTE, ranked_player(211, "Witch League 17", attack_wins=wins))
    assert await seen(bot.db) == (NOW + 10 * MINUTE, 2)


async def test_below_dragon_league_28_a_win_counts_though_no_trophies_came_with_it(setup):
    """The battle log isn't read then: only the win counter shows the attack."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, NOW, ranked_player(100, "Witch League 17", attack_wins=5))
    await read_player(col, coc, NOW + MINUTE, ranked_player(100, "Witch League 17", attack_wins=6))
    assert (await seen(bot.db), coc.http.reads) == ((NOW + MINUTE, 1), 0)


@pytest.mark.parametrize("last_week_read", [SEASON_START - MINUTE, SEASON_START + MINUTE])
async def test_below_dragon_league_28_a_new_weeks_battle_counts_though_the_trophies_fell(
    setup, last_week_read
):
    """300 trophies last week, which the API may still show just after Monday's reset. An hour later 40."""
    bot, coc, col = setup
    coc.http = FakeHttp()
    await read_player(col, coc, last_week_read, ranked_player(300, "Witch League 17"))
    coc.http.items = [ranked_battle(SEASON_START + 30 * MINUTE)]
    late = SEASON_START + 60 * MINUTE
    await read_player(col, coc, late, ranked_player(40, "Witch League 17"))
    assert await seen(bot.db) == (late, 1)


async def test_a_donation_counts_as_one_sign_of_life(setup):
    """The clan's read notes it; the player's own read a moment later shows the same donation."""
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "Alice", donations=5)])
    await read_player(col, coc, NOW, player_obj(donations=5))
    await clan_with(col, coc, [m("#A", "Alice", donations=50)], NOW + MINUTE)
    await read_player(col, coc, NOW + 2 * MINUTE, player_obj(donations=50))
    assert await seen(bot.db) == (NOW + MINUTE, 1)


async def test_a_donation_in_a_clan_nobody_tracks_counts(setup):
    """Linked accounts elsewhere: only the player's own read shows it."""
    bot, coc, col = setup
    await read_player(col, coc, NOW, player_obj(donations=5, clan=NS(tag="#X")))
    await read_player(col, coc, NOW + MINUTE, player_obj(donations=50, clan=NS(tag="#X")))
    assert await seen(bot.db) == (NOW + MINUTE, 1)


async def test_joining_a_clan_counts_as_one_sign_of_life(setup):
    """Alice comes back: her last read, from before she left, already has her in the clan."""
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "Alice"), m("#B", "Bob")])
    await read_player(col, coc, NOW, player_obj(donations=50))
    back = NOW + timedelta(days=3)
    for at in (NOW + MINUTE, back - MINUTE):
        await clan_with(col, coc, [m("#B", "Bob")], at)
    await clan_with(col, coc, [m("#A", "Alice"), m("#B", "Bob")], back)
    await read_player(col, coc, back + MINUTE, player_obj())
    assert await seen(bot.db) == (back, 1)


async def test_joining_a_clan_nobody_tracks_counts(setup):
    bot, coc, col = setup
    alone = player_obj(clan=None, role=None, war_opted_in=None)
    await read_player(col, coc, NOW, alone)
    await read_player(col, coc, NOW + MINUTE, player_obj(clan=NS(tag="#X")))
    assert await seen(bot.db) == (NOW + MINUTE, 1)


@pytest.mark.parametrize("clan", ["#C", "#X"])
async def test_who_joined_while_the_bot_was_off_isnt_shown_as_just_seen(setup, clan):
    """Alice may have joined days ago and not played since. Nobody tracks #X."""
    bot, coc, col = setup
    bob = m("#B", "Bob")
    await clan_with(col, coc, [bob])
    await read_player(col, coc, NOW, player_obj(clan=NS(tag="#D")))
    back = NOW + timedelta(days=3)
    await clan_with(col, coc, [bob, m("#A", "Alice")] if clan == "#C" else [bob], back)
    await read_player(col, coc, back + MINUTE, player_obj(clan=NS(tag=clan)))
    assert await seen(bot.db) == (None, 0)


# ------------------------------------------------------------------ season donations


async def donated(db, season_id, tag="#A"):
    """(donated, received) stored for a member of #C in a season."""
    row = await db.fetchone(
        "SELECT donations, received FROM season_stats "
        "WHERE season_id = ? AND player_tag = ? AND clan_tag = '#C'",
        (season_id, tag),
    )
    return (row["donations"], row["received"]) if row else (0, 0)


async def test_the_first_read_of_a_clan_takes_over_the_games_donation_counts(setup):
    """The clan was added in the middle of the season: the game knows what was given before."""
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "Alice", donations=1200, received=300)])
    assert await donated(bot.db, "2026-11-02") == (1200, 300)
    assert (bot.events, await seen(bot.db)) == ([], (None, 0))  # nothing new to tell
    await clan_with(col, coc, [m("#A", "Alice", donations=1250, received=300)], NOW + MINUTE)
    assert await donated(bot.db, "2026-11-02") == (1250, 300)


async def test_what_a_joiner_gave_before_the_first_read_with_them_counts(setup):
    bot, coc, col = setup
    await clan_with(col, coc, [m("#B", "Bob")])
    await clan_with(col, coc, [m("#B", "Bob", received=80), m("#A", "Alice", donations=80)], NOW + MINUTE)
    assert await donated(bot.db, "2026-11-02") == (80, 0)
    given = {e.player_tag: (e.donated, e.received) for n, e in bot.events if n == "clash_donations"}
    assert given == {"#A": (80, 0), "#B": (0, 80)}
    assert await seen(bot.db) == (NOW + MINUTE, 1)


async def test_donations_of_several_stays_add_up(setup):
    """The game's own count starts again each time somebody joins."""
    bot, coc, col = setup
    bob = m("#B", "Bob")
    stays = ([bob, m("#A", "Alice", donations=100)], [bob], [bob, m("#A", "Alice", donations=20)])
    for minute, members in enumerate(stays):
        await clan_with(col, coc, members, NOW + minute * MINUTE)
    assert await donated(bot.db, "2026-11-02") == (120, 0)


async def test_donations_already_stored_never_fall(setup):
    """The game only knows the current stay in the clan: 900 given and 10 received may be from two."""
    bot, coc, col = setup
    await bot.db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, received) "
        "VALUES ('2026-11-02', '#A', '#C', 900, 10)"
    )
    await clan_with(col, coc, [m("#A", "Alice", donations=30, received=300)])
    assert await donated(bot.db, "2026-11-02") == (900, 300)


async def test_an_outage_over_a_season_change_loses_no_donations(setup):
    bot, coc, col = setup
    last_season = [m("#A", "Alice", donations=50, received=64)]
    await clan_with(col, coc, last_season, SEASON_START - timedelta(hours=9))
    back = [m("#A", "Alice", donations=150, received=192), m("#B", "Bob", donations=30)]  # Bob is new
    await clan_with(col, coc, back, SEASON_START + timedelta(hours=12))
    assert await donated(bot.db, "2026-11-30") == (150, 192)
    assert await donated(bot.db, "2026-11-30", "#B") == (30, 0)


async def test_last_seasons_donations_arent_taken_over_when_the_game_resets_them_late(setup):
    """The game's counts are only trusted from 12 hours into a season on."""
    bot, coc, col = setup
    alice, bob = m("#A", "Alice", donations=1200, received=300), m("#B", "Bob", donations=900)
    await clan_with(col, coc, [alice], SEASON_START - MINUTE)
    for minutes in (1, 60):  # not reset yet; Bob has just joined
        await clan_with(col, coc, [alice, bob], SEASON_START + minutes * MINUTE)
    alice, bob = m("#A", "Alice", donations=5), m("#B", "Bob")
    for hours in (2, 12):
        await clan_with(col, coc, [alice, bob], SEASON_START + timedelta(hours=hours))
    assert await donated(bot.db, "2026-11-30") == (5, 0)
    assert await donated(bot.db, "2026-11-30", "#B") == (0, 0)


# ------------------------------------------------------------------ whose season, whose clan


def giver(gold=0, wins=0, points=0, clan="#C", **kw):
    """Alice with lifetime counts: capital gold given, attacks won, Clan Games points."""
    return player_obj(
        clan_capital_contributions=1000 + gold,
        attack_wins=100 + wins,
        achievements=[NS(name="Games Champion", value=10000 + points)],
        clan=NS(tag=clan) if clan else None,
        **kw,
    )


async def booked(db, column):
    """Alice's stored gold or wins, by season and clan ("": none)."""
    rows = await db.fetchall(
        f"SELECT season_id, clan_tag, {column} FROM season_stats WHERE player_tag = '#A' AND {column} > 0"
    )
    return {(r["season_id"], r["clan_tag"]): r[column] for r in rows}


def posts(bot, name):
    """(clan, amount) of each event the logs post about."""
    return [
        (e.clan_tag, e.points if name == "clash_clan_games" else e.amount) for n, e in bot.events if n == name
    ]


async def test_gains_from_before_the_season_arent_booked_or_posted(setup):
    """The bot was off for weeks: which part of a gain is from this season can't be told."""
    bot, coc, col = setup
    await read_player(col, coc, datetime(2026, 11, 11, tzinfo=UTC), giver())
    back = SEASON_START + timedelta(hours=10)
    await read_player(col, coc, back, giver(gold=100_000, wins=150))
    assert await booked(bot.db, "capital_gold") == await booked(bot.db, "attack_wins") == {}
    assert posts(bot, "clash_capital_contribution") == []
    await read_player(col, coc, back + MINUTE, giver(gold=100_500, wins=151))
    assert await booked(bot.db, "capital_gold") == {("2026-11-30", "#C"): 500}
    assert await booked(bot.db, "attack_wins") == {("2026-11-30", "#C"): 1}


async def test_gains_around_the_season_start_count(setup):
    bot, coc, col = setup
    await read_player(col, coc, SEASON_START - 5 * MINUTE, giver())
    await read_player(col, coc, SEASON_START + MINUTE, giver(gold=500, wins=1))
    assert await booked(bot.db, "capital_gold") == {("2026-11-30", "#C"): 500}
    assert await booked(bot.db, "attack_wins") == {("2026-11-30", "#C"): 1}
    assert posts(bot, "clash_capital_contribution") == [("#C", 500)]


async def test_a_member_who_stayed_gets_everything_since_the_last_read(setup):
    bot, coc, col = setup
    await clan_with(col, coc, [m("#A", "Alice")], NOW - 5 * MINUTE)
    await read_player(col, coc, NOW, giver())
    await read_player(col, coc, NOW + timedelta(hours=9), giver(gold=60_000, wins=5))
    assert await booked(bot.db, "capital_gold") == {("2026-11-02", "#C"): 60_000}
    assert await booked(bot.db, "attack_wins") == {("2026-11-02", "#C"): 5}


@pytest.mark.parametrize("last_read_in", ["#C", None, "#D"])
async def test_what_a_member_gained_while_away_counts_for_no_clan(setup, last_read_in):
    """Alice left for some days and came back: she gave and won it for another clan, or alone."""
    bot, coc, col = setup
    bob = m("#B", "Bob")
    await clan_with(col, coc, [m("#A", "Alice"), bob], NOW - 5 * MINUTE)
    await clan_with(col, coc, [bob], NOW + MINUTE)
    await read_player(col, coc, NOW if last_read_in == "#C" else NOW + 2 * MINUTE, giver(clan=last_read_in))
    back = NOW + timedelta(days=3)
    await clan_with(col, coc, [m("#A", "Alice"), bob], back)
    await read_player(col, coc, back + MINUTE, giver(gold=60_000, wins=5))
    assert await booked(bot.db, "capital_gold") == {("2026-11-02", ""): 60_000}
    assert await booked(bot.db, "attack_wins") == {("2026-11-02", ""): 5}
    assert posts(bot, "clash_capital_contribution") == [(None, 60_000)]  # no clan: nobody is told


@pytest.mark.parametrize("now_in", [None, "#D"])
async def test_what_a_member_gained_just_before_leaving_counts_for_the_old_clan(setup, now_in):
    bot, coc, col = setup
    await read_player(col, coc, NOW, giver())
    await read_player(col, coc, NOW + 5 * MINUTE, giver(gold=500, wins=1, clan=now_in))
    assert await booked(bot.db, "capital_gold") == {("2026-11-02", "#C"): 500}
    assert await booked(bot.db, "attack_wins") == {("2026-11-02", "#C"): 1}
    assert posts(bot, "clash_capital_contribution") == [("#C", 500)]


GAMES = datetime(2026, 11, 24, 12, tzinfo=UTC)  # November's run from the 22nd to the 28th
HOUR = 60 * MINUTE


@pytest.mark.parametrize(
    ("reads", "stored"),
    [
        ([(0 * MINUTE, 0, "#D"), (MINUTE, 4000, "#C")], ("#D", 4000)),  # earned in D, then moved
        ([(0 * MINUTE, 0, "#D"), (HOUR, 4000, "#C")], ("", 4000)),  # who knows where
        ([(0 * MINUTE, 0, "#C"), (HOUR, 3800, "#C"), (HOUR + MINUTE, 4200, None)], ("#C", 4200)),
        ([(0 * MINUTE, 0, "#C"), (HOUR, 3800, "#C"), (HOUR + MINUTE, 4200, "#D")], ("#C", 4200)),
        ([(0 * MINUTE, 0, "#C"), (HOUR, 3800, "#C"), (9 * HOUR, 4200, None)], ("#C", 4200)),
        ([(0 * MINUTE, 0, None), (HOUR, 400, "#C"), (2 * HOUR, 1200, "#C")], ("#C", 1200)),
        # visiting C when the bot went off for hours: they may have been back in D meanwhile
        (
            [(0 * MINUTE, 0, "#D"), (MINUTE, 900, "#D"), (HOUR, 900, "#C"), (9 * HOUR, 4000, "#C")],
            ("#D", 4000),
        ),
    ],
)
async def test_clan_games_points_count_for_the_clan_they_were_earned_in(setup, reads, stored):
    """The game lets a player take part for one clan only: until another one is sure, their row keeps the
    first one known."""
    bot, coc, col = setup
    for after, points, clan in reads:
        await read_player(col, coc, GAMES + after, giver(points=points, clan=clan))
    row = await bot.db.fetchone("SELECT clan_tag, points FROM clan_games_points")
    assert tuple(row) == stored
    assert {clan for clan, _ in posts(bot, "clash_clan_games")} <= {stored[0], None}


async def test_surely_earned_clan_games_points_show_which_clan_all_of_them_are_for(setup):
    """Alice had just changed clans when the first points showed, so they went to the old one."""
    bot, coc, col = setup
    reads = [(0, 0, "#C"), (1, 1000, "#D"), (2, 1000, "#D"), (3, 4000, "#D")]
    for minute, points, clan in reads:
        await read_player(col, coc, GAMES + minute * MINUTE, giver(points=points, clan=clan))
    assert tuple(await bot.db.fetchone("SELECT clan_tag, points FROM clan_games_points")) == ("#D", 4000)
    assert posts(bot, "clash_clan_games") == [("#C", 1000), ("#D", 3000)]


async def test_points_from_a_short_absence_dont_move_the_others_to_another_clan(setup):
    """Alice earned hers for #D and is only visiting #C, which she left and joined again just now."""
    bot, coc, col = setup
    alice, bob = m("#A", "Alice"), m("#B", "Bob")
    for minute, points in ((0, 0), (1, 3800)):
        await read_player(col, coc, GAMES + minute * MINUTE, giver(points=points, clan="#D"))
    visit = GAMES + HOUR
    await clan_with(col, coc, [alice, bob], visit)
    await read_player(col, coc, visit + MINUTE, giver(points=3800))
    await clan_with(col, coc, [bob], visit + 2 * MINUTE)
    await clan_with(col, coc, [alice, bob], visit + 8 * MINUTE)
    await read_player(col, coc, visit + 9 * MINUTE, giver(points=4200))
    assert tuple(await bot.db.fetchone("SELECT clan_tag, points FROM clan_games_points")) == ("#D", 4200)


async def test_clan_games_points_earned_while_away_count_for_no_clan(setup):
    bot, coc, col = setup
    bob = m("#B", "Bob")
    await clan_with(col, coc, [m("#A", "Alice"), bob], GAMES - 5 * MINUTE)
    await read_player(col, coc, GAMES, giver())
    await clan_with(col, coc, [bob], GAMES + MINUTE)
    await clan_with(col, coc, [m("#A", "Alice"), bob], GAMES + 9 * HOUR)
    await read_player(col, coc, GAMES + 9 * HOUR + MINUTE, giver(points=4000))
    assert tuple(await bot.db.fetchone("SELECT clan_tag, points FROM clan_games_points")) == ("", 4000)
    assert posts(bot, "clash_clan_games") == [(None, 4000)]
