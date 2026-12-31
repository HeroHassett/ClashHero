"""Where clans' requirements are kept."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from clashhero.repos import requirements as repo
from clashhero.utils.seasons import previous_game_season, season_by_id

NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)  # in the season that began on December 28
SERVER, RAVENS, CROWS = 1, "#RAVENS", "#CROWS"
LAST, THIS = "2026-11-30", "2026-12-28"
LEADER = 7


@pytest.fixture
async def clans(db):
    for guild, tag in ((SERVER, RAVENS), (SERVER, CROWS), (2, RAVENS)):
        await db.execute(
            "INSERT INTO guild_clans (guild_id, clan_tag, added_at) VALUES (?, ?, '2026-11-01')", (guild, tag)
        )
    return db


async def save(db, rules, clan=RAVENS, guild=SERVER, now=NOW, by=LEADER):
    await repo.save_rules(db, guild, clan, rules, by, now)


async def test_a_clan_without_rules(clans):
    setup = await repo.get(clans, SERVER, RAVENS)
    assert setup.rules == {} and setup.channel_id is None and setup.updated_by is None
    assert setup.posts == set(repo.POSTS)  # once there's a channel for them
    assert await repo.of_server(clans, SERVER) == {}


async def test_a_form_saves_its_own_rules_and_leaves_the_others(clans):
    await save(clans, {"wars": 4, "war_missed": 4})
    await save(clans, {"games": 500}, by=8)
    await save(clans, {"wars": None, "war_missed": 5, "keep": ["town_hall"]})
    setup = await repo.get(clans, SERVER, RAVENS)
    assert setup.rules == {"war_missed": 5, "games": 500, "keep": ["town_hall"]}
    assert setup.updated_by == LEADER and setup.updated_at == NOW
    assert (await repo.get(clans, SERVER, CROWS)).rules == {}
    assert (await repo.get(clans, 2, RAVENS)).rules == {}


async def test_leaders_who_save_at_the_same_time_lose_nothing(clans):
    keys = ["wars", "war_missed", "cwl_missed", "games", "raids", "wins", "donations", "points"]
    await asyncio.gather(*(save(clans, {key: 1}) for key in keys))
    assert set((await repo.get(clans, SERVER, RAVENS)).rules) == set(keys)


async def test_a_list_is_replaced_and_never_added_to(clans):
    await save(clans, {"keep": ["town_hall", "league"]})
    await save(clans, {"keep": ["heroes"]})
    assert (await repo.get(clans, SERVER, RAVENS)).rules == {"keep": ["heroes"]}


async def test_a_broken_value_doesnt_switch_the_other_rules_off(clans):
    await save(clans, {"wars": 4})
    await clans.execute("UPDATE clan_requirements SET rules = ?", (json.dumps({"wars": 4, "games": "x"}),))
    assert (await repo.get(clans, SERVER, RAVENS)).rules == {"wars": 4}
    await clans.execute("UPDATE clan_requirements SET rules = 'nonsense'")
    assert (await repo.get(clans, SERVER, RAVENS)).rules == {}


async def test_the_channel_and_whats_posted_there(clans):
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW)
    await repo.set_posts(clans, SERVER, RAVENS, {"report"}, LEADER, NOW)
    setup = await repo.get(clans, SERVER, RAVENS)
    assert (setup.channel_id, setup.posts) == (55, {"report"})
    await save(clans, {"wars": 4})
    setup = await repo.get(clans, SERVER, RAVENS)
    assert (setup.channel_id, setup.posts, setup.rules) == (55, {"report"}, {"wars": 4})
    await repo.set_posts(clans, SERVER, RAVENS, set(), LEADER, NOW)
    await repo.set_channel(clans, SERVER, RAVENS, None, LEADER, NOW)
    setup = await repo.get(clans, SERVER, RAVENS)
    assert (setup.channel_id, setup.posts) == (None, set())


async def test_the_servers_clans_that_have_rules(clans):
    await save(clans, {"wars": 4})
    await save(clans, {"wars": 3}, guild=2)
    await repo.set_channel(clans, SERVER, CROWS, 55, LEADER, NOW)  # a channel, but no rule yet
    assert {tag: s.rules for tag, s in (await repo.of_server(clans, SERVER)).items()} == {RAVENS: {"wars": 4}}
    await clans.execute("DELETE FROM guild_clans WHERE guild_id = ? AND clan_tag = ?", (SERVER, RAVENS))
    assert await repo.of_server(clans, SERVER) == {}
    assert (await repo.get(clans, SERVER, RAVENS)).rules == {"wars": 4}  # for when it's linked again


async def test_a_detail_isnt_a_rule_by_itself(clans):
    """A leader may tick "for every member" and leave the rule itself empty."""
    for detail in ({"keep": ["town_hall"]}, {"raid_attacks": 5}, {"war_rate_on": "all"}):
        await repo.delete(clans, SERVER, RAVENS)
        await save(clans, detail)
        assert await repo.of_server(clans, SERVER) == {}
        assert (await repo.get(clans, SERVER, RAVENS)).rules == detail  # the form still has it


async def test_copying_another_clans_rules_replaces_them_all(clans):
    await save(clans, {"wars": 4, "games": 500})
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#FILLER"], "all", None, LEADER, NOW)
    await save(clans, {"wins": 30}, clan=CROWS)
    await repo.copy(clans, SERVER, RAVENS, CROWS, 8, NOW + timedelta(hours=1))
    setup = await repo.get(clans, SERVER, CROWS)
    assert (setup.rules, setup.channel_id, setup.updated_by) == ({"wars": 4, "games": 500}, 55, 8)
    assert await repo.skips(clans, SERVER, CROWS, NOW) == {}  # those are accounts in the other clan


async def test_copying_keeps_a_channel_of_its_own(clans):
    """And what's posted there."""
    await save(clans, {"wars": 4})
    await repo.set_channel(clans, SERVER, CROWS, 66, LEADER, NOW)
    await repo.set_posts(clans, SERVER, CROWS, {"report"}, LEADER, NOW)
    await repo.copy(clans, SERVER, RAVENS, CROWS, 8, NOW)
    setup = await repo.get(clans, SERVER, CROWS)
    assert (setup.rules, setup.channel_id, setup.posts) == ({"wars": 4}, 66, {"report"})


async def test_deleting_a_clans_rules_takes_everything_with_it(clans):
    await save(clans, {"wars": 4})
    await save(clans, {"wars": 4}, clan=CROWS)
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "all", None, LEADER, NOW)
    await repo.told(clans, SERVER, RAVENS, [("#A", "join x")], NOW)
    await repo.delete(clans, SERVER, RAVENS)
    for table in ("clan_requirements", "clan_requirement_skips", "clan_requirement_notes"):
        left = await clans.fetchall(f"SELECT clan_tag FROM {table}")
        assert [r["clan_tag"] for r in left] == ([CROWS] if table == "clan_requirements" else [])


# ------------------------------------------------------------------ accounts left out


async def test_accounts_left_out_for_good_or_for_a_while(clans):
    end = NOW + timedelta(days=5)
    await repo.skip(clans, SERVER, RAVENS, ["#FILLER"], "all", None, LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#AWAY"], "all", end, LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#FRIEND"], "join", None, LEADER, NOW)
    now = await repo.skips(clans, SERVER, RAVENS, NOW)
    assert {(s.player_tag, s.what, s.until) for s in now.values()} == {
        ("#FILLER", "all", None),
        ("#AWAY", "all", end),
        ("#FRIEND", "join", None),
    }
    assert set(await repo.skips(clans, SERVER, RAVENS, end)) == {"#FILLER", "#FRIEND"}


async def test_leaving_somebody_out_of_everything_counts_more_than_out_of_the_joining_rules(clans):
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "join", None, LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "all", NOW + timedelta(days=5), LEADER, NOW)
    assert (await repo.skips(clans, SERVER, RAVENS, NOW))["#A"].what == "all"
    assert (await repo.skips(clans, SERVER, RAVENS, NOW + timedelta(days=6)))["#A"].what == "join"


async def test_the_list_of_accounts_left_out_for_good(clans):
    """A form changes only what a leader added or took off, so two of them don't undo each other. Whoever is
    excused in another way stays so."""
    await repo.skip(clans, SERVER, RAVENS, ["#OLD", "#STAYS"], "all", None, LEADER, NOW - timedelta(days=9))
    await repo.skip(clans, SERVER, RAVENS, ["#AWAY"], "all", NOW + timedelta(days=5), LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#OLD", "#FRIEND"], "join", None, LEADER, NOW)
    await repo.leave_out(clans, SERVER, RAVENS, ["#NEW"], ["#OLD", "#AWAY"], 8, NOW)
    found = await repo.skips(clans, SERVER, RAVENS, NOW)
    assert {tag: s.what for tag, s in found.items()} == {
        "#STAYS": "all",
        "#NEW": "all",
        "#AWAY": "all",
        "#OLD": "join",
        "#FRIEND": "join",
    }
    assert found["#STAYS"].added_at == NOW - timedelta(days=9)


async def test_whoever_is_left_out_for_a_season_still_is_in_its_report(clans):
    """The report goes out days after the season, and can be opened much later."""
    end = datetime(2027, 1, 25, 5, tzinfo=UTC)
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "all", end, LEADER, NOW)
    assert set(await repo.skips(clans, SERVER, RAVENS, end - timedelta(seconds=1))) == {"#A"}
    assert await repo.skips(clans, SERVER, RAVENS, end) == {}


async def test_every_season_is_one_to_be_left_out_of_by_itself(clans):
    """The report about a season goes out days into the next one, when somebody may be excused from that."""
    moment = timedelta(seconds=1)
    last, this = season_by_id(LAST).end - moment, season_by_id(THIS).end - moment

    async def out(at):
        return set(await repo.skips(clans, SERVER, RAVENS, at))

    async def leave_out(tag, at, now):
        await repo.skip(clans, SERVER, RAVENS, [tag], "all", at + moment, LEADER, now)

    await leave_out("#THIS", this, NOW)
    await leave_out("#LAST", last, last)
    assert (await out(last), await out(this)) == ({"#LAST"}, {"#THIS"})
    await leave_out("#THIS", last, last)
    await leave_out("#LAST", this, NOW)
    assert await out(last) == await out(this) == {"#LAST", "#THIS"}
    await repo.unskip(clans, SERVER, RAVENS, "#LAST")
    assert await out(last) == await out(this) == {"#THIS"}


async def test_the_last_choice_is_what_counts(clans):
    """A leader who picked the wrong one in the report picks again."""
    end, hour = season_by_id(THIS).end, timedelta(hours=1)

    async def out():
        return {tag: s.until for tag, s in (await repo.skips(clans, SERVER, RAVENS, end - hour)).items()}

    await repo.skip(clans, SERVER, RAVENS, ["#A"], "all", None, LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#A", "#B"], "all", end, LEADER, NOW + hour)
    await repo.skip(clans, SERVER, RAVENS, ["#B"], "all", None, LEADER, NOW + 2 * hour)
    assert await out() == {"#A": end, "#B": None}
    await repo.leave_out(clans, SERVER, RAVENS, [], ["#A", "#B"], LEADER, NOW + 3 * hour)
    assert await out() == {"#A": end}


async def test_taking_somebody_back_in(clans):
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "all", None, LEADER, NOW)
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "join", None, LEADER, NOW)
    await repo.unskip(clans, SERVER, RAVENS, "#A")
    assert await repo.skips(clans, SERVER, RAVENS, NOW) == {}


async def test_being_fine_with_the_leaders_lasts_as_long_as_they_stay(clans):
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "join", None, LEADER, NOW)
    skip = (await repo.skips(clans, SERVER, RAVENS, NOW))["#A"]
    assert skip.covers(None) and skip.covers(NOW - timedelta(days=2))
    assert not skip.covers(NOW + timedelta(days=40))  # they left and joined again


async def test_being_left_out_of_all_rules_lasts_when_they_leave_and_come_back(clans):
    await repo.skip(clans, SERVER, RAVENS, ["#A"], "all", None, LEADER, NOW)
    assert (await repo.skips(clans, SERVER, RAVENS, NOW))["#A"].covers(NOW + timedelta(days=40))


async def test_a_clan_thats_taken_off_the_server_keeps_its_rules_but_not_its_channel(clans):
    await save(clans, {"wars": 4})
    await save(clans, {"wars": 4}, guild=2)
    for guild in (SERVER, 2):
        await repo.set_channel(clans, guild, RAVENS, 55, LEADER, NOW)
    await clans.remove_guild_clan(SERVER, RAVENS)
    setup = await repo.get(clans, SERVER, RAVENS)
    assert (setup.rules, setup.channel_id) == ({"wars": 4}, None)
    assert (await repo.get(clans, 2, RAVENS)).channel_id == 55


# ------------------------------------------------------------------ what's posted once


async def test_a_seasons_report_is_due_once(clans):
    """The first one is about the season in which the rules were made."""
    await save(clans, {"wars": 4})
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW)
    assert await repo.due_reports(clans, LAST) == []
    [due] = await repo.due_reports(clans, THIS)
    assert (due.guild_id, due.clan_tag, due.rules) == (SERVER, RAVENS, {"wars": 4})
    claims = [repo.claim_report(clans, due, THIS) for _ in range(5)]
    assert sorted(await asyncio.gather(*claims)) == [False] * 4 + [True]
    assert await repo.due_reports(clans, THIS) == []
    await repo.release_report(clans, due, THIS)
    assert len(await repo.due_reports(clans, THIS)) == 1


async def test_a_new_channel_doesnt_get_reports_about_seasons_before_it(clans):
    await save(clans, {"wars": 4}, now=NOW - timedelta(days=30))
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW)
    assert await repo.due_reports(clans, LAST) == []
    [due] = await repo.due_reports(clans, THIS)
    await repo.set_channel(clans, SERVER, RAVENS, 66, LEADER, NOW + timedelta(days=28))  # only another one
    assert [s.channel_id for s in await repo.due_reports(clans, THIS)] == [66]
    await save(clans, {"wars": 3}, clan=CROWS, now=NOW - timedelta(days=30))
    await repo.copy(clans, SERVER, RAVENS, CROWS, LEADER, NOW)  # and with it the channel
    assert await repo.due_reports(clans, LAST) == []
    assert {s.clan_tag for s in await repo.due_reports(clans, THIS)} == {RAVENS, CROWS}


async def test_new_rules_dont_get_reports_about_seasons_before_them(clans):
    """The channel may have been picked long before, or the clan went without rules for a while."""
    season, later = timedelta(days=28), NOW + timedelta(days=56)
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW - season)
    await repo.set_channel(clans, SERVER, CROWS, 66, LEADER, NOW - season)
    await save(clans, {"wars": 4})
    await repo.copy(clans, SERVER, RAVENS, CROWS, LEADER, NOW)
    assert await repo.due_reports(clans, LAST) == []
    assert {s.clan_tag for s in await repo.due_reports(clans, THIS)} == {RAVENS, CROWS}
    await save(clans, {"wars": 3})  # only another one
    await save(clans, {"wars": None}, clan=CROWS)
    await save(clans, {"wars": 3}, clan=CROWS, now=later)
    assert [s.clan_tag for s in await repo.due_reports(clans, previous_game_season(later).id)] == [RAVENS]


async def test_no_report_without_a_channel_a_linked_clan_or_the_wish_for_one(clans):
    await save(clans, {"wars": 4})
    assert await repo.due_reports(clans, THIS) == []
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW)
    await repo.set_posts(clans, SERVER, RAVENS, {"joins"}, LEADER, NOW)
    assert await repo.due_reports(clans, THIS) == []
    await repo.set_posts(clans, SERVER, RAVENS, {"report"}, LEADER, NOW)
    assert len(await repo.due_reports(clans, THIS)) == 1
    await clans.execute("DELETE FROM guild_clans WHERE guild_id = ?", (SERVER,))
    assert await repo.due_reports(clans, THIS) == []


async def test_whose_leagues_matter(clans):
    """The members of linked clans with a rule about them, whoever the bot met last first."""
    for tag, clan in (("#A", RAVENS), ("#B", CROWS), ("#C", RAVENS), ("#D", None), ("#E", "#OWLS")):
        await clans.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, 'x', ?, 'x')",
            (tag, clan),
        )
    assert await repo.asked_about_leagues(clans) == []
    await save(clans, {"league": "Legend League II"})
    await save(clans, {"league": "Legend League II"}, guild=2)
    await save(clans, {"town_hall": 17}, clan=CROWS)
    await save(clans, {"league": "Legend League II"}, clan="#OWLS")  # not linked any more
    assert await repo.asked_about_leagues(clans) == ["#C", "#A"]


async def test_whoever_wants_notes_and_what_they_were_told(clans):
    await save(clans, {"wars": 4})
    await repo.set_channel(clans, SERVER, RAVENS, 55, LEADER, NOW)
    await repo.set_channel(clans, SERVER, CROWS, 66, LEADER, NOW)  # it has no rules
    assert [s.clan_tag for s in await repo.wanting(clans, "joins")] == [RAVENS]
    await repo.set_posts(clans, SERVER, RAVENS, {"report"}, LEADER, NOW)
    assert await repo.wanting(clans, "joins") == []
    await repo.told(clans, SERVER, RAVENS, [("#A", "join x"), ("#B", "join x")], NOW)
    again = [("#A", "join x"), ("#A", "join y"), ("#A", "war_missed 2026-12-28")]
    assert await repo.untold(clans, SERVER, RAVENS, again) == again[1:]
    await repo.told(clans, SERVER, RAVENS, again, NOW)
    assert await repo.untold(clans, SERVER, RAVENS, again) == []
    assert await repo.untold(clans, SERVER, CROWS, again) == again
