"""The Clash API down for a reason other than maintenance (server errors, timeouts, no
connection): after a few failed reads in a row the bot treats it like maintenance, says so, and
holds what would otherwise run on stale data."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import aiohttp
import coc
import discord
import pytest
from test_collector import setup  # noqa: F401

from clashhero.cogs._log_embeds import maintenance_embed
from clashhero.cogs.status import presence_for, status_fields
from clashhero.services import collector as C
from clashhero.services.pace import CycleStats
from clashhero.utils.fmt import maintenance_notice, ts
from clashhero.utils.resolve import ResolveError


def gateway_error():
    return coc.GatewayError(NS(status=504, reason="Gateway Timeout"), {})


def maintenance():
    return coc.Maintenance(NS(status=503, reason="maintenance"), {})


def refused():
    return coc.Forbidden(NS(status=403, reason="Forbidden"), {"reason": "accessDenied"})


async def fail(error):
    raise error


async def ok():
    return "ok"


def outage_events(bot):
    return [e for n, e in bot.events if n == "clash_maintenance"]


class Clock:
    def __init__(self, monkeypatch):
        self.now = datetime(2026, 12, 8, 12, tzinfo=UTC)
        monkeypatch.setattr(C, "_utcnow", lambda: self.now)

    def tick(self, seconds):
        self.now += timedelta(seconds=seconds)


async def take_down(col, clock):
    """Failed reads for long enough that the API counts as down."""
    for _ in range(C.OUTAGE_AFTER):
        await col._guarded(fail(gateway_error()))
        clock.tick(20)
    await col._guarded(fail(gateway_error()))
    assert col.in_maintenance and col.outage


async def bring_back(col, clock):
    """Answers only, for long enough that the API counts as up again."""
    await col._guarded(ok())
    clock.tick(C.OUTAGE_CLEAR_SECONDS)
    for _ in range(C.OUTAGE_CLEAR_ANSWERS - 1):
        await col._guarded(ok())


async def test_failed_reads_in_a_row_mean_the_api_is_down(setup, monkeypatch):  # noqa: F811
    bot, _, col = setup
    clock = Clock(monkeypatch)
    for _ in range(C.OUTAGE_AFTER + 3):
        await col._guarded(fail(gateway_error()))
    assert not col.in_maintenance  # a burst of errors isn't an outage
    clock.tick(C.OUTAGE_AFTER_SECONDS)
    await col._guarded(fail(aiohttp.ClientConnectionError("no route")))
    assert col.in_maintenance and col.outage and col.maintenance_since is not None
    await col._guarded(fail(TimeoutError()))
    [started] = outage_events(bot)
    assert started.started and started.outage
    await bring_back(col, clock)
    ended = outage_events(bot)[-1]
    assert not ended.started and ended.outage and ended.since is not None
    assert ended.at == clock.now - timedelta(seconds=C.OUTAGE_CLEAR_SECONDS)  # its first answer
    assert not col.in_maintenance and not col.outage


async def test_a_flaky_connection_doesnt_flap(setup, monkeypatch):  # noqa: F811
    """One answer among failures doesn't end an outage, and a few failures among answers don't
    start one: each start and end is a post in every server's log."""
    bot, _, col = setup
    clock = Clock(monkeypatch)
    await take_down(col, clock)
    for _ in range(10):
        await col._guarded(ok())
        for _ in range(C.OUTAGE_AFTER):
            await col._guarded(fail(gateway_error()))
            clock.tick(15)
    assert col.in_maintenance and len(outage_events(bot)) == 1
    await bring_back(col, clock)
    for _ in range(10):
        for _ in range(C.OUTAGE_AFTER):
            await col._guarded(fail(gateway_error()))
        await col._guarded(ok())
        clock.tick(15)
    assert not col.in_maintenance and len(outage_events(bot)) == 2


async def test_answers_from_memory_dont_end_maintenance(setup, monkeypatch):  # noqa: F811
    """coc.py answers from memory for as long as the API said that an answer stays good."""
    bot, _, col = setup
    clock = Clock(monkeypatch)
    col.coc.http = NS(cache={"/clans/C": "from before"})
    await col._guarded(fail(maintenance()))
    assert not col.coc.http.cache
    await bring_back(col, clock)
    assert [e.started for e in outage_events(bot)] == [True, False]


async def test_maintenance_that_comes_and_goes_step_by_step_is_announced_once(setup, monkeypatch):  # noqa: F811
    """The API's servers go into maintenance and come back one after the other."""
    bot, _, col = setup
    clock = Clock(monkeypatch)
    start = clock.now
    for mixed in (True, False, True):  # a minute and a half, a quarter of an hour, a minute and a half
        for n in range(90 if mixed else 900):
            await col._guarded(ok() if mixed and n % 7 else fail(maintenance()))
            clock.tick(1)
    end = clock.now
    for _ in range(120):
        await col._guarded(ok())
        clock.tick(1)
    started, ended = outage_events(bot)
    assert started.started and started.at == start and not ended.started
    assert ended.at - end < timedelta(seconds=5) and ended.since == start


async def test_an_api_that_answers_most_reads_is_back(setup, monkeypatch):  # noqa: F811
    """With thousands of reads a minute there's always one that fails: that can't hold everything up."""
    bot, _, col = setup
    clock = Clock(monkeypatch)
    await take_down(col, clock)
    for n in range(100):
        await col._guarded(fail(gateway_error()) if n % 4 == 3 else ok())
        clock.tick(1)
    assert not col.in_maintenance and len(outage_events(bot)) == 2


async def test_a_refused_key_counts_as_down_and_is_named(setup, monkeypatch, caplog):  # noqa: F811
    """A key that was deleted, or belongs to another address: no read works until the owner acts."""
    bot, _, col = setup
    clock = Clock(monkeypatch)
    for _ in range(C.OUTAGE_AFTER):
        await col._guarded(fail(refused()))
        await col._guarded(fail(coc.PrivateWarLog(NS(status=403, reason="Forbidden"), "accessDenied")))
    assert not col.in_maintenance  # a few refused reads aren't it yet
    clock.tick(C.OUTAGE_AFTER_SECONDS)
    for _ in range(10):
        await col._guarded(fail(refused()))
    [started] = outage_events(bot)
    assert started.started and started.refused and col.in_maintenance and not col.fresh
    assert caplog.text.count("refuses the bot's key") == 1 and "COC_API_TOKENS" in caplog.text
    await bring_back(col, clock)
    ended = outage_events(bot)[-1]
    assert not ended.started and ended.refused and not col.in_maintenance and not col.refused


async def test_private_war_logs_are_answers(setup, monkeypatch):  # noqa: F811
    _, _, col = setup
    clock = Clock(monkeypatch)
    for _ in range(20):
        await col._guarded(fail(coc.PrivateWarLog(NS(status=403, reason="Forbidden"), "accessDenied")))
        clock.tick(60)
    assert not col.in_maintenance and not col.api_errors


async def test_the_reason_the_api_is_down_is_kept_up_to_date(setup, monkeypatch):  # noqa: F811
    bot, _, col = setup
    clock = Clock(monkeypatch)

    async def refuse():
        for _ in range(C.OUTAGE_AFTER):
            await col._guarded(fail(refused()))
            clock.tick(C.OUTAGE_AFTER_SECONDS / 4)

    await take_down(col, clock)
    await refuse()
    await col._guarded(fail(maintenance()))
    assert not col.refused and not col.outage
    await refuse()
    assert [(e.started, e.outage, e.refused) for e in outage_events(bot)] == [
        (True, True, False),
        (True, True, True),
        (True, False, False),
        (True, True, True),
    ]
    await col._guarded(fail(gateway_error()))
    assert col.refused  # a server error on top says less than what's known


async def test_a_war_that_ends_while_the_key_is_refused_waits_for_its_result(setup, monkeypatch):  # noqa: F811
    bot, api, col = setup
    clock = Clock(monkeypatch)
    ended = datetime.now(UTC) - timedelta(minutes=50)
    await bot.db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, war_type, state, preparation_start, end_time, clan_stars) "
        "VALUES ('#C', '#O', 'random', 'inWar', '2026-12-01T00:00:00+00:00', ?, 2)",
        (ended.isoformat(),),
    )
    war_log = coc.PrivateWarLog(NS(status=403, reason="Forbidden"), "accessDenied")
    api.get_clan = api.get_player = lambda tag: fail(refused())
    api.get_current_war = api.get_war_log = lambda tag, **kw: fail(war_log)
    for minutes in range(0, 60, 5):
        await col._poll_clans()
        await col._poll_war("#C", ended + timedelta(minutes=50 + minutes))
        clock.tick(300)
    assert (await bot.db.fetchone("SELECT state FROM wars"))["state"] == "inWar"


async def test_an_answer_from_the_api_isnt_an_outage(setup):  # noqa: F811
    """Not found, private war logs and processing errors are answers or bugs, not a down API."""
    _, _, col = setup
    for _ in range(C.OUTAGE_AFTER - 1):
        await col._guarded(fail(gateway_error()))
    await col._guarded(fail(coc.NotFound(NS(status=404, reason="notFound"), {})))
    for _ in range(C.OUTAGE_AFTER - 1):
        await col._guarded(fail(gateway_error()))
    await col._guarded(fail(ValueError("bad data")))
    assert not col.in_maintenance


async def test_maintenance_during_an_outage_is_maintenance(setup, monkeypatch):  # noqa: F811
    bot, _, col = setup
    await take_down(col, Clock(monkeypatch))
    await col._guarded(fail(maintenance()))
    assert col.in_maintenance and not col.outage
    first, switched = outage_events(bot)  # presence, live embeds and the log say maintenance now
    assert first.outage and switched.started and not switched.outage and switched.since == first.at


async def test_a_cycle_where_every_read_failed_isnt_an_update(setup):  # noqa: F811
    """Per loop: a war cycle whose reads all failed isn't an update even while clan reads are
    answered (one endpoint down); a cycle with nothing to read is."""
    _, _, col = setup
    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    C._LOOP.set("clans")
    await col._guarded(ok())
    col._cycle_done("clans", now)
    C._LOOP.set("wars")
    await col._guarded(ok())
    col._cycle_done("wars", now)
    await col._guarded(fail(gateway_error()))
    C._LOOP.set("clans")
    await col._guarded(ok())
    col._cycle_done("wars", now + timedelta(minutes=1))
    col._cycle_done("clans", now + timedelta(minutes=1))
    assert col.last_success["wars"] == now and col.last_success["clans"] == now + timedelta(minutes=1)
    C._LOOP.set("raids")
    col._cycle_done("raids", now)  # nothing to read: up to date
    assert col.last_success["raids"] == now
    C._LOOP.set(None)


async def test_slow_failing_reads_arent_falling_behind(setup, caplog, monkeypatch):  # noqa: F811
    _, _, col = setup
    await take_down(col, Clock(monkeypatch))
    col._record_cycle(CycleStats("players", 500, 60, oldest_read_age=9999, not_reached=40), datetime.now(UTC))
    assert col.pace.record(CycleStats("players", 5, 60), datetime.now(UTC)) is None
    assert "Falling behind" not in caplog.text and "falling behind" not in caplog.text


def test_outage_texts():
    since = datetime(2026, 12, 8, 12, tzinfo=UTC)
    client = NS(collector=NS(in_maintenance=True, outage=True, maintenance_since=since))
    assert maintenance_notice(client) == (
        "⚠️ Clash of Clans API hasn't responded since 12:00 UTC: data is paused and may be out of date"
    )
    status, activity = presence_for(True, 3, 1, 0, outage=True)
    assert status is discord.Status.idle and activity.name == "⚠️ Clash API not responding"
    fields = dict(status_fields(in_maintenance=True, outage=True, maintenance_since=since, last_success={}))
    assert fields["Clash of Clans API"].startswith("⚠️ **Not responding**")
    assert maintenance_embed(True, since, outage=True).title == "⚠️ Clash of Clans API isn't responding"
    back = maintenance_embed(False, since + timedelta(minutes=25), since, outage=True)
    assert back.title == "✅ Clash of Clans API is back" and "Not responding for 25m" in back.description


def test_refused_key_texts():
    """The owner has to act: nothing may say that it comes back by itself."""
    since = datetime(2026, 12, 8, 12, tzinfo=UTC)
    client = NS(collector=NS(in_maintenance=True, outage=True, refused=True, maintenance_since=since))
    assert maintenance_notice(client) == (
        "⚠️ Clash of Clans API has refused the bot's key since 12:00 UTC: data is paused and may be "
        "out of date"
    )
    status, activity = presence_for(True, 3, 1, 0, outage=True, refused=True)
    assert status is discord.Status.idle and activity.name == "⚠️ Clash API refuses the bot's key"
    fields = dict(
        status_fields(
            in_maintenance=True,
            outage=True,
            refused=True,
            maintenance_since=since,
            last_success={},
        )
    )
    assert fields["Clash of Clans API"] == (
        f"⚠️ **Refusing the bot's key** since <t:{int(since.timestamp())}:R>. "
        "Nothing updates until the bot's owner fixes it."
    )
    started = maintenance_embed(True, since, outage=True, refused=True)
    assert started.title == "⚠️ Clash of Clans API refuses the bot's key"
    assert started.description.endswith("Logs, alerts and stats pause until the bot's owner fixes it.")
    at = since + timedelta(minutes=25)
    back = maintenance_embed(False, at, since, outage=True, refused=True)
    assert back.title == "✅ Clash of Clans API is back"
    assert back.description == (
        f"The bot's key was accepted again {ts(at)} after 25m. Data collection has resumed."
    )


async def test_commands_name_a_refused_key(db):
    from clashhero.cogs._base import error_message

    assert "refuses the bot's key" in error_message(refused())
    private = coc.PrivateWarLog(NS(status=403, reason="Forbidden"), "accessDenied")
    assert error_message(private) == "That clan's war log is private."
    # coc.py calls every refused war read that: the stored war, as while the API is down.
    await store_full_war(db)
    cog = war_bot(db, private)
    cog.bot.collector.refused = True
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert "Rivals" in e.title and "has refused the bot's key" in e.author.name
    assert "refuses the bot's key" in error_message(private, cog.bot)


# ------------------------------------------------------------------ starting while the API is down


def bare_bot(coc_client, *, tokens=True):
    from clashhero.bot import ClashHeroBot

    bot = ClashHeroBot.__new__(ClashHeroBot)
    noted, started = [], []
    bot.config = NS(uses_api_tokens=tokens, coc_api_tokens=("t",), coc_email="e", coc_password="p")
    bot.coc = coc_client
    bot.collector = NS(
        note_maintenance=lambda now, announce=True, outage=False: noted.append((announce, outage)),
        clan_loop=NS(is_running=lambda: bool(started)),
        start=lambda: asyncio.sleep(0, started.append(True)),
    )

    async def tiers():
        pass

    bot._refresh_league_tiers = tiers
    bot.is_ready = lambda: True
    return bot, noted, started


class Clash:
    def __init__(self, login_errors=(), check_error=None):
        self.login_errors, self.check_error, self.logins = list(login_errors), check_error, 0

    async def login_with_tokens(self, *tokens):
        self.logins += 1
        if self.login_errors:
            raise self.login_errors.pop(0)

    async def search_locations(self, limit=1):
        if self.check_error:
            raise self.check_error


async def test_the_bot_starts_while_the_api_isnt_responding():
    bot, noted, _ = bare_bot(Clash(check_error=gateway_error()))
    await bot.connect_clash_api()  # no crash: Docker would restart it over and over
    assert noted == [(False, True)] and bot.clash_ready


async def test_the_bot_starts_while_it_cant_sign_in_and_keeps_trying(monkeypatch):
    from clashhero import bot as bot_module

    monkeypatch.setattr(bot_module, "LOGIN_RETRY_SECONDS", 0)
    clash = Clash(login_errors=[aiohttp.ClientConnectionError("down"), gateway_error()])
    old = clash.http = NS(closed=False)
    old.close = lambda: asyncio.sleep(0, setattr(old, "closed", True))
    bot, noted, started = bare_bot(clash)
    await bot.connect_clash_api()
    assert noted == [(False, True)] and not bot.clash_ready
    assert old.closed  # the half-made session is closed, not leaked
    try:  # commands meanwhile: "isn't responding", and stored wars
        await bot.coc.http.request(None)
    except C.ClashNotSignedIn:
        pass
    else:
        raise AssertionError("expected ClashNotSignedIn")
    await bot._login_task  # tries again until it's in
    assert clash.logins == 3 and bot.clash_ready and started == [True]


async def test_a_sign_in_that_cant_work_stops_the_bot(monkeypatch):
    """Wrong credentials found while retrying: stopping (with the error) beats waiting forever
    with every reminder and summary held."""
    from clashhero import bot as bot_module

    monkeypatch.setattr(bot_module, "LOGIN_RETRY_SECONDS", 0)
    wrong = coc.InvalidCredentials()
    bot, _, started = bare_bot(Clash(login_errors=[aiohttp.ClientConnectionError("down"), wrong]))
    closed = []
    bot.close = lambda: asyncio.sleep(0, closed.append(True))
    await bot.connect_clash_api()
    await bot._login_task
    assert closed == [True] and bot.fatal_error is wrong and started == []


# ------------------------------------------------------------------ war pages from stored wars

from clashhero.utils.seasons import cwl_season_id  # noqa: E402


async def store_full_war(
    db, *, state="inWar", war_type="random", rnd=None, opp="Rivals", prep="2099-01-01T08:00"
):
    """A stored war of #2QQ with both lineups: Alice (#A) attacked once, three stars."""
    per = 1 if war_type == "cwl" else 2
    await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, war_tag, cwl_season, "
        "cwl_round, state, team_size, attacks_per_member, preparation_start, start_time, end_time, "
        "clan_stars, clan_destruction, opponent_stars, opponent_destruction, clan_name) "
        "VALUES ('#2QQ', '#OPP', ?, ?, ?, ?, ?, ?, 2, ?, ?, "
        "'2099-01-02T08:00:00+00:00', '2099-01-03T08:00:00+00:00', 3, 50.0, 1, 20.0, 'Us')",
        (opp, war_type, f"#W{rnd}" if rnd else None, cwl_season_id() if rnd else None, rnd, state, per, prep),
    )
    war_id = (await db.fetchone("SELECT MAX(id) AS id FROM wars"))["id"]
    for tag, name, pos, opp_side in (
        ("#A", "Alice", 1, 0),
        ("#B", "Bob", 2, 0),
        ("#X", "Xeno", 1, 1),
        ("#Y", "Yan", 2, 1),
    ):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, 17, ?, ?)",
            (war_id, tag, name, pos, opp_side),
        )
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, is_opponent, seen_at, attacker_pos, defender_pos) "
        "VALUES (?, 1, '#A', '#X', 3, 100, 1, 0, 's', 1, 1)",
        (war_id,),
    )
    return war_id


class DownCoc:
    def __init__(self, error):
        self.error = error

    async def _down(self, *a, **k):
        raise self.error

    get_current_war = get_league_group = get_player = _down


def war_bot(db, error, *, flagged=True):
    from clashhero.cogs.cwl import CWL
    from clashhero.cogs.war import War

    since = datetime(2026, 12, 8, 12, tzinfo=UTC)
    collector = NS(in_maintenance=flagged, outage=False, maintenance_since=since if flagged else None)
    bot = NS(db=db, coc=DownCoc(error), collector=collector)
    cogs = {"CWL": CWL(bot)}
    bot.get_cog = cogs.get
    cogs["War"] = War(bot)
    return cogs["War"]


async def test_war_pages_show_the_stored_war_while_the_api_is_down(db):
    await store_full_war(db)
    cog = war_bot(db, maintenance())
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.title.startswith("War vs Rivals") and "maintenance" in e.author.name
    e, _ = await cog.render_page(1, "#2QQ", "attacks")
    assert "**1**/4 attacks used" in e.description
    above, e, _ = await cog.render_remaining(1, "#2QQ", mention=True)
    assert above == [
        "Nobody was pinged: these are the last attacks the bot saw, so somebody may have attacked since."
    ]
    assert "**3** attacks left" in e.description


async def test_the_stored_copy_of_a_war_whose_end_the_bot_missed(db):
    """Finished from the war log: its count of our attacks and none of theirs beside the final score,
    and nobody named for an attack the bot may just not have seen."""
    war = await store_full_war(db, state="warEnded")
    await db.execute(
        "UPDATE wars SET result = 'win', clan_attacks = 3, opponent_attacks = NULL WHERE id = ?", (war,)
    )
    cog = war_bot(db, maintenance())
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    ours, theirs = (f.value for f in e.fields)
    assert "**3**/4 attacks" in ours and "attacks" not in theirs
    assert ours.count("\n") == theirs.count("\n")  # both clans' Town Halls stay side by side
    attacks, _ = await cog.render_page(1, "#2QQ", "attacks")
    _, remaining, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    for e in (attacks, remaining):
        text = "\n".join([e.description, *(f.value for f in e.fields)])
        assert "**3**/4 attacks used, the bot saw **1** of them" in text
        assert "can't tell who missed" in text and "Bob" not in text


async def test_the_stored_copy_of_a_war_that_ended_unseen(db):
    """No war log told how it went either (a friendly war, or a private log): no winner, and the score
    and attacks are named as what the bot saw last."""
    await store_full_war(db, state="warEnded")  # we were ahead by then
    cog = war_bot(db, maintenance())
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.description.startswith("**War ended** · 2 vs 2\nEnded <t:")
    assert e.description.endswith("The bot didn't see the end: this is the last score it saw.")
    assert [f.value for f in e.fields] == [
        "★ **3** · 50.00%\n\nTH17 **2**",
        "★ **1** · 20.00%\n\nTH17 **2**",
    ]
    attacks, _ = await cog.render_page(1, "#2QQ", "attacks")
    _, remaining, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    for e in (attacks, remaining):
        text = "\n".join([e.description, *(f.value for f in e.fields)])
        assert "⚔️ **1** attack seen\n★★★ **1**\n" in text and "used" not in text
        assert "didn't see the end of this war, so it can't tell who missed" in text and "Bob" not in text


async def test_a_single_failed_read_still_says_where_the_page_came_from(db):
    await store_full_war(db)
    cog = war_bot(db, gateway_error(), flagged=False)
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.author.name == "⚠️ The Clash of Clans API didn't answer: shown from the bot's records"


async def test_cwl_pages_show_the_stored_rounds_while_the_api_is_down(db):
    await store_full_war(db, state="warEnded", war_type="cwl", rnd=1, opp="First", prep="2099-01-01T08:00")
    await store_full_war(db, war_type="cwl", rnd=2, opp="Second", prep="2099-01-02T08:00")
    cog = war_bot(db, maintenance())
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title.startswith("CWL round 2 vs Second")
    menu = view.children[-1].item
    assert [o.value for o in menu.options] == ["1", "2"]
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.description.startswith("CWL round 2 vs **Second**")
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False, round_no=1)
    assert "CWL round 1 vs **First** · ended" in e.description


async def test_a_round_the_bot_never_stored_isnt_called_yet_to_come_while_the_api_is_down(db):
    for rnd, state in ((4, "warEnded"), (6, "inWar")):  # added in round 4, and away on round 5's day
        await store_full_war(db, state=state, war_type="cwl", rnd=rnd, prep=f"2099-01-0{rnd}T08:00")
    cog = war_bot(db, maintenance()).bot.get_cog("CWL")
    for rnd in (1, 5):
        with pytest.raises(ResolveError, match=f"Couldn't load round {rnd} "):
            await cog.render_page(1, "#2QQ", "overview", rnd)
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title.startswith("CWL round 6") and "maintenance" in e.author.name
    assert [o.value for o in view.children[-1].item.options] == ["4", "6"]


async def test_the_stored_rounds_are_those_of_the_months_latest_cwl(db):
    """The game held two CWLs in June 2026."""
    for rnd in (1, 2, 3):
        prep = f"2098-12-0{rnd}T08:00"
        await store_full_war(db, state="warEnded", war_type="cwl", rnd=rnd, opp="Old", prep=prep)
    await store_full_war(db, state="warEnded", war_type="cwl", rnd=1, opp="First", prep="2099-01-01T08:00")
    await store_full_war(db, war_type="cwl", rnd=2, opp="Second", prep="2099-01-02T08:00")
    cog = war_bot(db, maintenance())
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title.startswith("CWL round 2 vs Second")
    assert [o.value for o in view.children[-1].item.options] == ["1", "2"]


async def test_with_no_stored_war_the_outage_error_stands(db):
    import pytest

    cog = war_bot(db, maintenance())
    with pytest.raises(coc.Maintenance):
        await cog.render_page(1, "#2QQ", "overview")


def test_errors_that_mean_the_api_cant_be_reached_say_so():
    from clashhero.cogs._base import error_message

    for error in (gateway_error(), C.ClashNotSignedIn()):
        assert "isn't responding" in error_message(error)
    # Not the Clash API: still a bug to log, not "the API isn't responding".
    for error in (OSError("cannot open resource"), TimeoutError(), aiohttp.ClientConnectionError("x")):
        assert error_message(error) is None


async def test_the_stored_war_must_be_recent(db):
    """A war that ended weeks ago isn't "the current war", even while the API is down."""
    import pytest

    await store_full_war(db, state="warEnded", prep="2020-01-01T08:00")
    await db.execute("UPDATE wars SET end_time = '2020-01-03T08:00:00+00:00'")
    cog = war_bot(db, maintenance())
    with pytest.raises(coc.Maintenance):
        await cog.render_page(1, "#2QQ", "overview")


# ------------------------------------------------------------------ holding what runs on stale data


async def test_data_is_fresh_again_once_every_loop_has_caught_up(setup, monkeypatch):  # noqa: F811
    _, _, col = setup
    clock = Clock(monkeypatch)
    col.started_at = clock.now - timedelta(days=1)
    col.last_success = dict.fromkeys(col.FRESH_LOOPS, clock.now)
    assert col.fresh
    await take_down(col, clock)
    assert not col.fresh
    await bring_back(col, clock)
    assert not col.fresh  # nothing has been read again yet
    for loop in ("clans", "players"):
        clock.tick(60)
        C._LOOP.set(loop)
        await col._guarded(ok())
        col._cycle_done(loop, clock.now)
    assert col.fresh_for("players") and not col.fresh
    clock.tick(60)
    C._LOOP.set("wars")
    await col._guarded(ok())
    col._cycle_done("wars", clock.now)
    assert col.fresh
    C._LOOP.set(None)


async def test_with_nobody_to_read_data_is_still_fresh_after_an_outage(setup, monkeypatch):  # noqa: F811
    _, _, col = setup
    clock = Clock(monkeypatch)
    await take_down(col, clock)
    await bring_back(col, clock)
    clock.tick(60)

    async def nobody():
        return set()

    col.player_tags_to_poll = nobody
    await col._poll_players()
    assert col.last_success.get("players") is not None


async def test_what_was_stored_before_a_restart_isnt_fresh(setup, monkeypatch):  # noqa: F811
    """A bot that was off for hours has old attacks and trophies until each loop has read again."""
    _, _, col = setup
    clock = Clock(monkeypatch)
    assert not col.fresh  # not started: the sign-in still fails, or the bot isn't connected yet
    began = []
    for loop in col._loops:
        loop.start = lambda: began.append(clock.now)
    await col.start()
    assert began and not col.fresh
    for loop in ("clans", "players", "wars"):
        col._cycle_done(loop, clock.now)  # as if begun in the same moment: not after the start
    assert not col.fresh
    clock.tick(1)
    col._cycle_done("players", clock.now)
    assert col.fresh_for("players") and not col.fresh
    for loop in ("clans", "wars"):
        col._cycle_done(loop, clock.now)
    assert col.fresh  # also when there's nothing to follow: a cycle without reads is up to date


def stale_bot(db, fresh):
    return NS(
        db=db, collector=NS(fresh=fresh, in_maintenance=not fresh, outage=False, maintenance_since=None)
    )


async def test_the_daily_legend_summary_waits_for_fresh_data(db, monkeypatch):
    from clashhero.cogs import legends as cog
    from clashhero.repos import legends as repo
    from clashhero.utils.seasons import legend_day_bounds

    start, _ = legend_day_bounds(datetime(2026, 12, 8, 12, tzinfo=UTC))
    monkeypatch.setattr(cog, "_now", lambda: start + timedelta(minutes=20))
    asked = []

    async def clans(db_):
        asked.append(True)
        return []

    monkeypatch.setattr(repo, "clans_with_daily_log", clans)
    legends = cog.Legends(stale_bot(db, fresh=False))
    await legends.daily_loop.coro(legends)
    assert asked == []  # held: the day's last battles may not be in yet
    legends.bot.collector.fresh = True
    await legends.daily_loop.coro(legends)
    assert asked == [True]


async def test_reminders_wait_for_fresh_data(db, monkeypatch):
    from clashhero.cogs import legends as cog
    from clashhero.cogs import reminders as rem_cog
    from clashhero.repos import legends as repo
    from clashhero.repos import reminders as R

    asked = []

    async def none(*a, **k):
        asked.append(True)
        return []

    monkeypatch.setattr(repo, "reminder_subscriptions", none)
    monkeypatch.setattr(R, "all_reminders", none)
    legends = cog.Legends(stale_bot(db, fresh=False))
    reminders = rem_cog.Reminders(stale_bot(db, fresh=False))
    await legends.reminder_loop.coro(legends)
    await reminders.reminder_loop.coro(reminders)
    assert asked == []  # stored attacks may be behind: nobody is reminded on them
    for c in (legends.bot.collector, reminders.bot.collector):
        c.fresh, c.in_maintenance = True, False
    await legends.reminder_loop.coro(legends)
    await reminders.reminder_loop.coro(reminders)
    assert asked == [True, True]


async def test_the_legend_one_ranking_skips_reads_that_failed(setup):  # noqa: F811
    from test_ranks import items

    from clashhero.repos import ranks

    bot, coc_client, col = setup
    tags = [f"#P{i}" for i in range(6)]
    await ranks.store_season_finishes(bot.db, "v2-new", items(*((t, i + 1) for i, t in enumerate(tags))))
    tries: dict[str, int] = {}

    class Http:
        base_url = "https://api.example"

        async def request(self, route):
            tag = "#" + route.url.split("%23")[-1]
            tries[tag] = tries.get(tag, 0) + 1
            if tag == "#P0" and tries[tag] == 1:
                raise gateway_error()  # answers when tried again
            if tag in down:
                raise gateway_error()
            return {"tag": tag, "trophies": 5000 + int(tag[2:]), "leagueTier": {"name": "Legend I"}}

    coc_client.http = Http()
    down: set[str] = set()
    ranked = await col.build_legend_ranking(datetime(2026, 11, 8, 4, 48, tzinfo=UTC))
    assert [t for t, _, _ in ranked] == ["#P5", "#P4", "#P3", "#P2", "#P1", "#P0"]  # #P0 read again
    down.update(tags[:3])  # half the reads fail: ranks would shift up, so none are stored
    assert await col.build_legend_ranking(datetime(2026, 11, 8, 4, 48, tzinfo=UTC)) == []


async def test_a_ranking_that_a_break_cut_off_isnt_stored(setup):  # noqa: F811
    """The API goes down for the last of six players: without them, others would move up."""
    from test_ranks import items

    from clashhero.repos import ranks

    bot, coc_client, col = setup
    await ranks.store_season_finishes(bot.db, "v2-new", items(*((f"#P{i}", i + 1) for i in range(6))))
    asked: list[str] = []

    class Http:
        base_url = "https://api.example"

        async def request(self, route):
            asked.append(route.url)
            if len(asked) == 6:
                raise coc.Maintenance(type("R", (), {"status": 503, "reason": "x"})(), {})
            return {"tag": "#P", "trophies": 5100, "leagueTier": {"name": "Legend I"}}

    coc_client.http = Http()
    assert await col.build_legend_ranking(datetime(2026, 11, 8, 4, 48, tzinfo=UTC)) == []
    assert len(asked) == 6


async def test_the_legend_one_ranking_waits_out_an_outage(setup, monkeypatch):  # noqa: F811
    _, _, col = setup
    called = []

    async def ranking(now):
        called.append(now)
        return []

    monkeypatch.setattr(col, "build_legend_ranking", ranking)
    await take_down(col, Clock(monkeypatch))
    await col._rank_legend_one()
    assert called == []


async def test_live_embeds_show_and_drop_the_notice_right_away(db):
    """They otherwise refresh on a war update or every 10-30 minutes: the notice would show late,
    and stay up long after the API came back. (What they wait for then: test_live_messages.py.)"""
    from clashhero import events as ev
    from clashhero.cogs.live import Live

    live = Live(NS(db=db))
    refreshed = []

    async def refresh_kind(kind, clan_tag=None):
        refreshed.append(kind)

    live.refresh_kind = refresh_kind
    await live.on_clash_maintenance(ev.MaintenanceChanged(started=True, at=datetime.now(UTC), outage=True))
    assert set(refreshed) == {"war_embed", "cwl_embed", "clan_games", "last_seen", "clan_embed"}


# ------------------------------------------------------------------ the bot's own log


async def test_the_log_isnt_flooded_while_the_api_is_down(setup, monkeypatch, caplog):  # noqa: F811
    _, _, col = setup
    clock = Clock(monkeypatch)
    for error in (gateway_error(), aiohttp.ClientConnectionError("no route"), refused()):
        caplog.clear()
        for _ in range(10 * 200):  # 200 players a minute
            await col._guarded(fail(error))
            clock.tick(60 / 200)
        assert 1 < len(caplog.records) < 20 and col.in_maintenance
        await bring_back(col, clock)


async def test_failures_among_the_answers_dont_flood_the_log(setup, monkeypatch, caplog):  # noqa: F811
    _, _, col = setup
    clock = Clock(monkeypatch)
    for n in range(10 * 200):
        await col._guarded(fail(gateway_error()) if n % 2 else ok())
        clock.tick(60 / 200)
    assert 10 <= len(caplog.records) <= 60 and not col.in_maintenance


async def test_the_log_says_when_the_api_went_down_and_came_back(setup, monkeypatch, caplog):  # noqa: F811
    _, _, col = setup
    clock = Clock(monkeypatch)
    await col._guarded(fail(maintenance()))
    clock.tick(95 * 60)
    await col._guarded(fail(maintenance()))
    await bring_back(col, clock)
    assert [r.getMessage() for r in caplog.records] == [
        "The Clash of Clans API is in maintenance: data collection pauses until it's back",
        "The Clash of Clans API is back after 95 min",
    ]
    caplog.clear()
    await take_down(col, clock)  # one of them after it counted as down
    for _ in range(1239):
        await col._guarded(fail(gateway_error()))
    clock.tick(5 * 60)
    await bring_back(col, clock)
    down, back = (r.getMessage() for r in caplog.records if r.getMessage().startswith("The Clash"))
    assert down == "The Clash of Clans API is not responding: data collection pauses until it's back"
    assert back == "The Clash of Clans API is back after 5 min (1,240 requests failed)"


def test_a_line_for_every_refused_answer_is_dropped(caplog):
    import logging

    from clashhero.__main__ import quiet_coc_log

    logger = logging.getLogger("coc.http")
    before = list(logger.filters)
    try:
        quiet_coc_log()
        with caplog.at_level("INFO", "coc.http"):
            logger.info("forbidden! resp: %s, msg: %s", "x", "y")
            logger.info("Successfully initialised keys for use.")
    finally:
        logger.filters[:] = before
    assert [r.getMessage() for r in caplog.records] == ["Successfully initialised keys for use."]
