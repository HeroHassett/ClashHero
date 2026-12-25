"""After a break (the bot was off, or the game's API was down) one read finds what happened over hours. The
posts about it say between which two times it was, instead of passing for news."""

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_collector import NOW, clan_obj, clock, m, player_obj, restarted, setup  # noqa: F401
from test_logs import M, cog, raid_weekend, sent  # noqa: F401

from clashhero import events as ev
from clashhero.cogs import _log_embeds as E
from clashhero.cogs import flags as flags_cog

HOURS = timedelta(hours=5)

MEMBER_EVENTS = {
    "join": ev.MemberJoined("#C", "Clan", M, 40),
    "leave": ev.MemberLeft("#C", "Clan", M, 39),
    "role": ev.RoleChanged("#C", "Clan", "#A", "Alice", "member", "admin"),
    "name": ev.NameChanged("#C", "#A", "Old", "Alice"),
    "town_hall": ev.TownHallUpgraded("#C", "#A", "Alice", 16, 17),
    "league": ev.LeagueChanged("#C", "#A", "Alice", "Electro League 32", "Electro League 33"),
    "war_preference": ev.WarPreferenceChanged("#C", "#A", "Alice", True),
    "capital": ev.CapitalContribution("#C", "#A", "Alice", 500),
    "clan_level": ev.ClanAttributeChanged("#C", "Clan", "level", 9, 10),
    "clan_settings": ev.ClanSettingsChanged("#C", "Clan", (("type", "open", "closed"),)),
    "raid_attacks": ev.RaidAttacksMade("#C", "#A", "Alice", 2, 4000, 4, 6, datetime.now(UTC) + HOURS),
}
COLLECTED_EVENTS = {
    "donations": ev.DonationsChanged("#C", "Clan", "#A", "Alice", 20, 5),
    "upgrades": ev.UnitsUpgraded("#C", "#A", "Alice", 16, (("Hero", "Barbarian King", 90, 91),)),
    "super_troops": ev.SuperTroopsBoosted("#C", "#A", "Alice", ("Super Archer",)),
    "clan_games": ev.ClanGamesProgress("#C", "#A", "Alice", 200, 1200),
}
ALL = {**MEMBER_EVENTS, **COLLECTED_EVENTS}
LISTENERS = {type(e): f"on_{e.event_name}" for e in ALL.values()}
LOGS = (
    "join_leave", "role_change", "name_change", "town_hall", "league_change", "war_preference",
    "capital_contributions", "clan_achievements", "clan_settings", "donations", "upgrades", "super_troops",
    "clan_games", "capital_raids",
)  # fmt: skip


@pytest.fixture
async def post(cog, sent, db, monkeypatch):  # noqa: F811
    """What the clan's log says about events that came together."""
    monkeypatch.setattr(E, "is_news", lambda *a: True)  # whenever the tests run, there are Clan Games
    for log_type in LOGS:
        await db.set_clan_log(1, "#C", log_type, 100)

    async def about(*events):
        sent.clear()
        for e in events:
            await getattr(cog, LISTENERS[type(e)])(e)
        await cog.flush_now()
        [call] = sent
        return call[3]

    return about


def times(embed) -> list[tuple[int, str]]:
    """The two times it says something happened between, and how Discord shows them."""
    lines = [line for line in (embed.description or "").split("\n") if "Some time between" in line]
    if not lines:
        return []
    [line] = lines
    assert line.startswith("-# ")
    return [(int(at), style) for at, style in re.findall(r"<t:(\d+):(\w)>", line)]


@pytest.mark.parametrize("event", ALL.values(), ids=ALL)
async def test_a_post_on_a_normal_day_says_nothing_about_the_time(post, event):
    embed = await post(event)
    assert times(embed) == [] and embed.timestamp is not None


@pytest.mark.parametrize("event", ALL.values(), ids=ALL)
async def test_a_post_after_a_break_says_between_which_times_it_was(post, event):
    now = datetime.now(UTC)
    embed = await post(replace(event, since=now - HOURS))
    [(since, shown), (until, _)] = times(embed)
    assert since == int((now - HOURS).timestamp()) and 0 <= until - now.timestamp() + 1 < 60
    assert shown == "t"  # the time of day is enough
    assert embed.timestamp is None  # the footer's time would pass for when it happened


@pytest.mark.parametrize("event", MEMBER_EVENTS.values(), ids=MEMBER_EVENTS)
async def test_the_line_stands_under_what_happened(post, event):
    usual = (await post(event)).description
    late = (await post(replace(event, since=datetime.now(UTC) - HOURS))).description
    assert late.split("\n")[:-1] == usual.split("\n") and "Some time between" in late.split("\n")[-1]


@pytest.mark.parametrize("event", COLLECTED_EVENTS.values(), ids=COLLECTED_EVENTS)
async def test_the_line_stands_once_above_a_list(post, event):
    usual = (await post(event)).description
    late = (await post(replace(event, since=datetime.now(UTC) - HOURS))).description
    head, gap, rest = late.partition("\n\n")
    assert "Some time between" in head and rest == usual


@pytest.mark.parametrize(("hours", "shown"), [(19, "t"), (21, "f")])
async def test_after_nearly_a_day_the_date_is_there_too(post, hours, shown):
    since = datetime.now(UTC) - timedelta(hours=hours)
    embed = await post(replace(MEMBER_EVENTS["leave"], since=since))
    assert [style for _, style in times(embed)] == [shown, shown]


async def test_a_list_says_since_when_the_earliest_may_be(post):
    """The bot is back within the minute: some of what's in the post was found right after the break, the
    rest a minute later."""
    since = datetime.now(UTC) - HOURS
    late = replace(COLLECTED_EVENTS["donations"], since=since)
    embed = await post(late, ev.DonationsChanged("#C", "Clan", "#B", "Bob", 9, 0))
    assert times(embed)[0][0] == int(since.timestamp()) and embed.timestamp is None


@pytest.mark.parametrize("kind", ["upgrades", "super_troops", "clan_games"])
async def test_a_member_who_was_away_doesnt_make_the_others_late(post, kind):
    """Bob comes back to the clan after hours elsewhere, where the bot doesn't read him. What he did there
    is found together with what Alice did just now."""
    since = datetime.now(UTC) - HOURS
    alice = COLLECTED_EVENTS[kind]
    embed = await post(alice, replace(alice, player_tag="#B", name="Bob", since=since))
    lines = embed.description.split("\n")
    assert times(embed)[0][0] == int(since.timestamp()) and embed.timestamp is not None
    [at] = [i for i, line in enumerate(lines) if "Some time between" in line]
    assert "Bob" in lines[at - 1]


async def test_a_long_list_says_it_on_its_first_page():
    now = datetime.now(UTC)
    entries = [
        (f"Player{i}", f"#P{i}", 16, [("Troop", f"Troop {j}", j, j + 1) for j in range(10)])
        for i in range(40)
    ]
    late = {f"#P{i}": now - HOURS for i in range(40)}
    first, *others = E.upgrades_embeds("Clan", entries, at=now, late=late)
    assert times(first) and others and not any(times(e) for e in others)
    assert all(e.timestamp is None and len(e.description) <= 4096 for e in (first, *others))


async def test_a_flagged_player_found_late(db, monkeypatch):
    alerts = []

    async def send_server_log(bot, guild_id, log_type, embed, view=None):
        alerts.append(embed)

    monkeypatch.setattr(flags_cog, "send_server_log", send_server_log)
    await db.add_guild_clan(1, "#C")
    await flags_cog.repo.create_flag(db, 1, "#A", "ban", "War dodging", 5, datetime.now(UTC))
    flags = flags_cog.Flags(NS(db=db))
    joined = MEMBER_EVENTS["join"]
    await flags.on_clash_member_join(joined)
    await flags.on_clash_member_join(replace(joined, since=datetime.now(UTC) - HOURS))
    usual, late = alerts
    assert times(usual) == [] and usual.timestamp is not None
    assert times(late) and late.timestamp is None


# ------------------------------------------------------------------ what the collector knows


def changed_clan():
    """The clan after Alice left and Dan joined; Bob gave troops and became an Elder."""
    return clan_obj(
        [m("#B", "Bob", donations=25, role=NS(value="admin")), m("#D", "Dan", donations=3)], level=11
    )


def alice(king, boosted=False, **profile):
    troop = {"name": "Super Archer", "village": "home", "level": 1, "superTroopIsActive": boosted}
    heroes = [{"name": "Barbarian King", "village": "home", "level": king}]
    return player_obj(_raw_data={"heroes": heroes, "troops": [troop]}, **profile)


def changed_player():
    return alice(
        91,
        boosted=True,
        name="Alicia",
        town_hall=17,
        league=NS(name="Electro League 33"),
        war_opted_in=False,
        clan_capital_contributions=500,
    )


async def read_twice(setup, away):  # noqa: F811
    """What a read of the clan and of Alice finds ``away`` after the one before."""
    bot, api, col = setup
    api.clan = clan_obj([m("#A", "Alice"), m("#B", "Bob", donations=5)])
    api.player = alice(90, league=NS(name="Electro League 32"))
    await col._poll_clan("#C", NOW)
    await col._poll_player("#A", NOW)
    assert bot.events == []
    api.clan, api.player = changed_clan(), changed_player()
    await col._poll_clan("#C", NOW + away)
    await col._poll_player("#A", NOW + away)
    return {name: e.since for name, e in bot.events}


FOUND = {
    "clash_member_join", "clash_member_leave", "clash_role_change", "clash_donations", "clash_clan_change",
    "clash_name_change", "clash_town_hall_upgrade", "clash_league_change", "clash_war_preference",
    "clash_capital_contribution", "clash_units_upgraded", "clash_super_troops_boosted",
}  # fmt: skip


@pytest.mark.parametrize("away", [timedelta(minutes=1), timedelta(minutes=10)])
async def test_what_a_read_finds_minutes_after_the_last_is_news(setup, away):  # noqa: F811
    assert await read_twice(setup, away) == dict.fromkeys(FOUND)


@pytest.mark.parametrize("away", [timedelta(minutes=11), HOURS])
async def test_what_a_read_finds_after_a_break_may_have_happened_since(setup, away):  # noqa: F811
    assert await read_twice(setup, away) == dict.fromkeys(FOUND, NOW)


async def test_after_a_restart_the_break_counts_from_the_last_read(setup):  # noqa: F811
    bot, api, col = setup
    api.clan = clan_obj([m("#A", "Alice"), m("#B", "Bob")])
    await col._poll_clan("#C", NOW)
    col = await restarted(bot)
    api.clan = clan_obj([m("#B", "Bob")])
    await col._poll_clan("#C", NOW + HOURS)
    [(_, left)] = bot.events
    assert left.since == NOW


async def test_the_next_read_finds_nothing_again(setup):  # noqa: F811
    bot, api, col = setup
    await read_twice(setup, HOURS)
    bot.events.clear()
    await col._poll_clan("#C", NOW + HOURS + timedelta(minutes=1))
    await col._poll_player("#A", NOW + HOURS + timedelta(minutes=1))
    assert bot.events == []


MINUTES = timedelta(minutes=1)


@pytest.mark.parametrize(
    ("restart", "gap", "since"),
    [
        (False, 10 * MINUTES + timedelta(seconds=1), None),  # as usual: it's read every ten minutes
        (False, 20 * MINUTES, None),  # one read had no answer
        (False, HOURS, NOW),
        (True, 2 * MINUTES, None),
        (True, HOURS, NOW - 10 * MINUTES),  # the last read of the run before was that long before at most
    ],
)
async def test_raid_attacks_found_after_a_break(setup, clock, restart, gap, since):  # noqa: F811
    bot, api, col = setup
    api.clan, hits = clan_obj([m("#A", "Alice")]), iter((1, 3))

    async def get_raid_log(tag, limit):
        return raid_weekend(NOW + timedelta(days=1), next(hits))

    api.get_raid_log = get_raid_log
    await col._poll_raid("#C")
    await col._poll_clan("#C", NOW)
    if restart:
        col = await restarted(bot)
    clock.now = NOW + gap
    await col._poll_raid("#C")
    [attack] = [e for name, e in bot.events if name == "clash_raid_attack"]
    assert attack.since == since


@pytest.mark.parametrize("raiders", [1, 6])
async def test_raid_attacks_found_after_the_weekend_were_before_its_end(cog, sent, db, raiders):  # noqa: F811
    """From one raider each has a post, from many there's one for all."""
    await db.set_clan_log(1, "#C", "capital_raids", 100)
    now = datetime.now(UTC)
    since, end = now - HOURS, now - timedelta(hours=2)
    found = [
        ev.RaidAttacksMade("#C", f"#P{i}", f"P{i}", 2, 4000, 4, 6, end, since=since) for i in range(raiders)
    ]
    await asyncio.gather(*(cog.on_clash_raid_attack(e) for e in found))
    [post] = [c[3] for c in sent]
    assert [at for at, _ in times(post)] == [int(since.timestamp()), int(end.timestamp())]
