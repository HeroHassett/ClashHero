"""Push events in the database: the events themselves, and the facts the rules get from what the
collector stored."""

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_collector import FakeBot, FakeCoc, clan_obj, m, restarted

from clashhero.repos import push_events as repo
from clashhero.repos import ranks
from clashhero.repos.push_events import CwlRecord, OtherAccount
from clashhero.repos.push_rules import (
    COUNT,
    SKIP,
    Bracket,
    Entrant,
    Move,
    Part,
    PushEvent,
    blocked,
    present,
    resets,
)
from clashhero.services import privacy
from clashhero.services.snapshots import ClanSnap, MemberSnap
from clashhero.utils.seasons import Window, season_by_id

SEASON = season_by_id("2026-11-30")  # Nov 30 to Dec 28, 05:00 UTC
NEXT = season_by_id("2026-12-28")
NOW = datetime(2026, 12, 24, 7, tzinfo=UTC)
LEADER, OTHER = 42, 43  # Discord users
PLAYERS = [("#A", "Alice"), ("#B", "Bob")]
EVENT = PushEvent(
    id=None,
    guild_id=1,
    clan_tag="#C",
    season=SEASON,
    days_required=14,
    clan_prizes=(Bracket(1, 1, (Part("$", 5000),)), Bracket(5, 10, (Part("$", 1000),))),
    rank_prizes=(Bracket(1, 100, (Part("$", 2500),)),),
    channel_id=10,
    leaders_channel_id=11,
    clan_text="1st $50\n5th-10th $10",
    rank_text="Top 100 $25",
    note="Good luck",
)


async def create(db, event=EVENT, players=PLAYERS) -> int:
    return await repo.create_event(db, event, players, LEADER, NOW)


async def names(db, event_id) -> list[str]:
    return [p.name for p in await repo.entrants(db, event_id)]


# ------------------------------------------------------------------ events


async def test_an_event_comes_back_as_it_was_saved(db):
    eid = await create(db)
    assert await repo.get_event(db, 1, eid) == replace(EVENT, id=eid)
    assert await repo.entrants(db, eid) == [Entrant("#A", "Alice"), Entrant("#B", "Bob")]
    row = await db.fetchone("SELECT * FROM push_events")
    assert (row["created_by"], row["created_at"]) == (LEADER, "2026-12-24T07:00:00+00:00")
    assert (row["updated_by"], row["updated_at"]) == (None, None)  # nobody has edited it yet


async def test_a_new_event_starts_without_posts(db):
    state = {"message_id": 100, "winners_message_id": 102, "posted": "[]", "winners_changed_at": NOW}
    old = replace(EVENT, **state, results_shown="[]", results_changed_at=NOW, updated_at=NOW)
    eid = await create(db, old)
    assert await repo.get_event(db, 1, eid) == replace(EVENT, id=eid)


async def test_another_servers_event_is_never_found(db):
    eid = await create(db)
    assert await repo.get_event(db, 2, eid) is None
    assert await repo.get_event(db, 1, eid + 1) is None


async def test_prizes_are_stored_as_understood(db):
    """A saved event is never parsed again, so every part of a prize must come back exactly."""
    prizes = (
        Bracket(1, 1, (Part("$", 5000), Part(text='A "Gold Pass", ½ price 🏆', count=2))),
        Bracket(2, 4, (Part("US$", 1050), Part("€", 1), Part("GBP", 200000))),
        Bracket(5, 50, ()),
    )
    eid = await create(db, replace(EVENT, clan_prizes=prizes, rank_prizes=()))
    event = await repo.get_event(db, 1, eid)
    assert event.clan_prizes == prizes and event.rank_prizes == ()
    assert hash(event.clan_prizes) == hash(prizes)  # tuples all the way down, not lists

    await repo.update_event(db, eid, LEADER, NOW, rank_prizes=EVENT.rank_prizes)
    # Events outlive releases: this text must stay readable.
    assert await db.fetchval("SELECT rank_prizes FROM push_events") == '[[1,100,[["$",2500,"",1]]]]'
    assert (await repo.get_event(db, 1, eid)).rank_prizes == EVENT.rank_prizes


async def test_one_event_per_server_clan_and_season(db):
    eid = await create(db)
    with pytest.raises(repo.DuplicateEvent):
        await create(db, replace(EVENT, note="Again"), [("#Z", "Zoe")])
    assert not db.conn.in_transaction
    assert await repo.list_events(db) == [replace(EVENT, id=eid)]
    assert await db.fetchval("SELECT COUNT(*) FROM push_event_players") == 2  # Zoe wasn't stored anywhere

    for other in (replace(EVENT, guild_id=2), replace(EVENT, clan_tag="#D"), replace(EVENT, season=NEXT)):
        await create(db, other)
    assert len(await repo.list_events(db)) == 4


async def test_two_presses_of_post_it_make_one_event(db):
    first, second = await asyncio.gather(create(db), create(db), return_exceptions=True)
    assert isinstance(second, repo.DuplicateEvent)
    assert [e.id for e in await repo.list_events(db)] == [first]
    assert await names(db, first) == ["Alice", "Bob"]


async def test_an_event_is_saved_whole_or_not_at_all(db):
    with pytest.raises(sqlite3.IntegrityError):  # not a duplicate: a player without a name
        await create(db, players=[("#A", "Alice"), ("#B", None)])
    with pytest.raises(sqlite3.IntegrityError):
        await create(db, replace(EVENT, channel_id=None))
    assert await repo.list_events(db) == []
    eid = await create(db)
    with pytest.raises(sqlite3.IntegrityError):  # players added later: all of them or none
        await repo.add_players(db, eid, [("#D", "Dan"), ("#E", None)], LEADER, NOW)
    assert await names(db, eid) == ["Alice", "Bob"]


async def test_events_are_listed_newest_season_first(db):
    old = await create(db)
    new = await create(db, replace(EVENT, season=NEXT))
    clan = await create(db, replace(EVENT, clan_tag="#D"))
    elsewhere = await create(db, replace(EVENT, guild_id=2, season=NEXT))
    assert [e.id for e in await repo.list_events(db, 1)] == [new, old, clan]
    assert [e.id for e in await repo.list_events(db)] == [new, elsewhere, old, clan]


async def test_only_events_still_open_are_listed(db):
    """Until exactly ``PushEvent.open_until`` (tests/test_push_rules.py has how long after the season)."""
    eid, closes = await create(db), EVENT.open_until

    async def open_at(when, guild=1):
        return [e.id for e in await repo.list_events(db, guild, open_at=when)]

    assert await open_at(closes - timedelta(seconds=1)) == [eid]
    assert await open_at(closes) == []
    assert await open_at(closes, guild=None) == []  # every server's, as the bot's loop asks
    assert await open_at(NOW, guild=2) == []
    assert [e.id for e in await repo.list_events(db, 1)] == [eid]  # still there for who asks for all
    upcoming = await create(db, replace(EVENT, season=NEXT))  # made before its season starts
    assert await open_at(NOW) == [upcoming, eid]


# ------------------------------------------------------------------ changes


async def test_an_edit_changes_only_what_it_names_and_says_who(db):
    eid, other = await create(db), await create(db, replace(EVENT, clan_tag="#D"))
    later = NOW + timedelta(hours=1)
    changes = {"days_required": 10, "clan_prizes": (), "clan_text": "", "note": None, "cwl_check": False}
    await repo.update_event(db, eid, OTHER, later, channel_id=20, leaders_channel_id=21, **changes)
    assert await repo.get_event(db, 1, eid) == replace(
        EVENT, id=eid, channel_id=20, leaders_channel_id=21, updated_at=later, **changes
    )
    row = await db.fetchone("SELECT * FROM push_events WHERE id = ?", (eid,))
    assert (row["created_by"], row["updated_by"], row["updated_at"]) == (LEADER, OTHER, later.isoformat())
    assert (await repo.get_event(db, 1, other)).days_required == 14


async def test_message_ids_and_flags_are_kept_without_an_editor(db):
    eid = await create(db)
    state = {
        "message_id": 100,
        "leaders_message_id": 101,
        "winners_channel_id": 10,
        "winners_message_id": 102,
        "posted": '[["#A",1]]',
        "winners_changed_at": datetime(2026, 12, 29, 9, 30, tzinfo=UTC),
        "results_shown": '[["#A",2]]',
        "results_changed_at": datetime(2026, 12, 28, 11, tzinfo=UTC),
        "cwl_sent": True,
    }
    await repo.set_state(db, eid, **state)
    assert await repo.get_event(db, 1, eid) == replace(EVENT, id=eid, **state)
    assert await db.fetchval("SELECT updated_by FROM push_events") is None
    await repo.set_state(db, eid, message_id=None)  # the post was deleted
    assert await repo.get_event(db, 1, eid) == replace(EVENT, id=eid, **{**state, "message_id": None})


@pytest.mark.parametrize(
    "column", ["clan_tag", "season_id", "guild_id", "history_from", "created_by", "id", "note = '' --"]
)
async def test_no_other_column_can_be_changed(db, column):
    eid = await create(db)
    with pytest.raises(ValueError):
        await repo.update_event(db, eid, LEADER, NOW, days_required=1, **{column: 2})
    with pytest.raises(ValueError):
        await repo.set_state(db, eid, cwl_sent=True, **{column: 2})
    assert await repo.get_event(db, 1, eid) == replace(EVENT, id=eid)


async def test_setup_and_state_are_changed_separately(db):
    """What leaders set up always records who changed it; what the bot keeps never does."""
    eid = await create(db)
    with pytest.raises(ValueError):
        await repo.update_event(db, eid, LEADER, NOW, message_id=5)
    with pytest.raises(ValueError):
        await repo.set_state(db, eid, note="Changed")
    await repo.update_event(db, eid, LEADER, NOW)  # nothing to change
    assert await db.fetchval("SELECT updated_by FROM push_events") is None


async def test_deleting_an_event_deletes_its_players(db):
    eid, kept = await create(db), await create(db, replace(EVENT, clan_tag="#D"))
    await repo.delete_event(db, eid)
    assert await repo.get_event(db, 1, eid) is None
    rows = await db.fetchall("SELECT DISTINCT event_id FROM push_event_players")
    assert [r["event_id"] for r in rows] == [kept]


# ------------------------------------------------------------------ players and decisions


async def test_adding_a_player_again_keeps_their_decision(db):
    eid = await create(db)
    assert await repo.decide(db, eid, "#A", SKIP, "Missed CWL", LEADER, NOW)
    skipped = Entrant("#A", "Alice", decision=SKIP, reason="Missed CWL", decided_by=LEADER, decided_at=NOW)
    again = [("#0", "Abe"), ("#A", "Alice"), ("#0", "Abe")]
    assert await repo.add_players(db, eid, again, OTHER, NOW + timedelta(hours=1)) == 1  # only Abe is new
    assert await repo.entrants(db, eid) == [skipped, Entrant("#B", "Bob"), Entrant("#0", "Abe")]  # last in
    assert await repo.add_players(db, eid, [], OTHER, NOW) == 0


async def test_players_go_by_their_current_name(db):
    """The posts show it, so a leader who picks a player finds them by it."""
    eid = await create(db)
    await db.store_player_row("#A", {"name": "Alicia"}, NOW.isoformat())
    assert await names(db, eid) == ["Alicia", "Bob"]


async def test_adding_a_player_to_an_event_deleted_meanwhile(db):
    eid = await create(db)
    await repo.delete_event(db, eid)
    with pytest.raises(repo.EventGone):
        await repo.add_players(db, eid, [("#D", "Dan")], LEADER, NOW)
    assert await db.fetchval("SELECT COUNT(*) FROM push_event_players") == 0


async def test_removing_a_player(db):
    eid, other = await create(db), await create(db, replace(EVENT, clan_tag="#D"))
    assert await repo.remove_player(db, eid, "#A") is True
    assert await repo.remove_player(db, eid, "#A") is False
    assert await names(db, eid) == ["Bob"] and await names(db, other) == ["Alice", "Bob"]


async def test_leaders_decide_and_take_it_back(db):
    eid, other = await create(db), await create(db, replace(EVENT, clan_tag="#D"))
    assert await repo.decide(db, eid, "#Z", COUNT, None, LEADER, NOW) is False  # not in the event
    assert await repo.decide(db, eid, "#A", COUNT, "Was there", LEADER, NOW) is True
    later = NOW + timedelta(hours=1)
    assert await repo.decide(db, eid, "#A", SKIP, None, OTHER, later) is True
    alice = (await repo.entrants(db, eid))[0]
    assert (alice.decision, alice.reason, alice.decided_by, alice.decided_at) == (SKIP, None, OTHER, later)
    assert (await repo.entrants(db, other))[0].decision is None
    # Taken back: the rules decide again, and nothing of the decision is left to show.
    assert await repo.decide(db, eid, "#A", None, "A mistake", LEADER, later) is True
    assert (await repo.entrants(db, eid))[0] == Entrant("#A", "Alice")
    with pytest.raises(ValueError):
        await repo.decide(db, eid, "#A", "maybe", None, LEADER, NOW)


# ------------------------------------------------------------------ facts: what the collector stored

ENTRANTS = [Entrant(tag, name) for tag, name in PLAYERS]
LINKED = datetime(2026, 11, 1, 10, tzinfo=UTC)  # long before the season
LIST = "v2-2026-12-21T05:00:00Z"  # the season's official list: named after its last week


def dec(day, hour=5, minute=0, second=0) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


async def link(db, when, guild=1):
    await db.add_guild_clan(guild, "#C")
    await db.execute(
        "UPDATE guild_clans SET added_at = ? WHERE guild_id = ?", (when.strftime("%Y-%m-%d %H:%M:%S"), guild)
    )


def member(tag, name="Someone", trophies=5000, league="Legend League I") -> MemberSnap:
    return MemberSnap(tag, name, "member", 18, trophies, league, 0, 0)


async def read_clan(db, when, *members, clan="#C"):
    """The clan's latest read, as the collector stores it."""
    snap = ClanSnap(clan, "The clan", 10, None, None, None, {m.tag: m for m in members})
    await db.save_snapshot(f"clan:{clan}", snap.to_json(), when.isoformat())


async def move(db, tag, kind, when, last_read=None, clan="#C"):
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
        "VALUES (?, ?, ?, ?, ?)",
        (clan, tag, kind, when.isoformat(), last_read.isoformat() if last_read else None),
    )


async def rank_day(db, legend_day, *ranked):
    """ClashHero's own ranking of a day: (tag, rank, trophies)."""
    await ranks.store_full_ranking(db, legend_day, ranked)


async def store_list(db, *ranked, season_id=LIST):
    """The game's final ranking of a season: (tag, rank, trophies)."""
    items = [{"tag": tag, "rank": rank, "trophies": trophies} for tag, rank, trophies in ranked]
    await ranks.store_season_finishes(db, season_id, items)


def finishes(facts) -> dict:
    return {e.tag: (e.rank, e.trophies) for e in facts.entrants}


@pytest.fixture
async def clan(db):
    """The clan on Dec 24: linked and read since before the season, Alice and Bob in it, ranked at the
    last two resets."""
    await link(db, LINKED)
    await read_clan(db, dec(24, 6, 59), member("#A", "Alice"), member("#B", "Bob"))
    await rank_day(db, "2026-12-22", ("#A", 230, 5380), ("#B", 540, 5310))
    await rank_day(db, "2026-12-23", ("#A", 219, 5414), ("#B", 551, 5333))
    return db


# ------------------------------------------------------------------ whom a new event's list starts with


async def known(db, tag, name, league="Legend League I"):
    """What the bot keeps of a player, wherever they are now."""
    await db.execute(
        "INSERT INTO players (player_tag, name, league, updated_at) VALUES (?, ?, ?, 'x')",
        (tag, name, league),
    )


async def test_a_list_starts_with_the_clan_and_who_was_there_at_the_last_reset(clan):
    """People switch clans for a few hours all the time."""
    for tag, name in (("#C1", "Cara"), ("#D1", "Dan"), ("#E1", "Eve")):
        await known(clan, tag, name)
    await move(clan, "#D1", "leave", dec(24, 4))  # before the reset
    await move(clan, "#E1", "join", dec(24, 5, 20))  # came and went since
    await move(clan, "#B", "leave", dec(24, 5, 30))  # back already
    await move(clan, "#C1", "leave", dec(24, 5, 40))
    await move(clan, "#E1", "leave", dec(24, 5, 50))
    await move(clan, "#B", "join", dec(24, 6, 30))
    await move(clan, "#F1", "join", dec(24, 6, 40))  # new, and still there
    await read_clan(clan, dec(24, 6, 59), member("#F1", "Finn"), member("#A", "Alice"), member("#B", "Bob"))
    found = await repo.starting_list(clan, "#C", SEASON, NOW)
    assert list(found.items()) == [("#F1", "Finn"), ("#A", "Alice"), ("#B", "Bob"), ("#C1", "Cara")]


async def test_a_list_can_start_with_the_legend_one_players_only(clan):
    below = member("#B", "Bob", league="Legend League II")
    await read_clan(clan, dec(24, 6, 59), member("#A", "Alice"), below, member("#N", "Nia", league=None))
    await known(clan, "#C1", "Cara")
    await known(clan, "#D1", "Dan", "Legend League II")
    for tag in ("#C1", "#D1", "#X1"):  # nothing else is known of the last one
        await move(clan, tag, "leave", dec(24, 6))
    found = await repo.starting_list(clan, "#C", SEASON, NOW, legend_one=True)
    assert found == {"#A": "Alice", "#C1": "Cara"}
    everyone = await repo.starting_list(clan, "#C", SEASON, NOW)
    assert list(everyone) == ["#A", "#B", "#N", "#C1", "#D1", "#X1"] and everyone["#X1"] == "#X1"


async def test_whoever_may_have_been_there_is_on_the_list(db):
    """Leaders can take them out, but nobody would notice who's missing."""
    await link(db, dec(24, 5, 30))  # after the last reset
    await read_clan(db, dec(24, 6, 59), member("#A", "Alice"))
    await known(db, "#C1", "Cara")
    await move(db, "#C1", "join", dec(24, 5, 50))  # she may only have been away for a while
    await move(db, "#C1", "leave", dec(24, 6))
    assert list(await repo.starting_list(db, "#C", SEASON, NOW)) == ["#A", "#C1"]
    await db.execute("UPDATE guild_clans SET added_at = '2026-11-01 00:00:00'")
    assert list(await repo.starting_list(db, "#C", SEASON, NOW)) == ["#A"]
    await db.execute("DELETE FROM clan_membership_events")
    await move(db, "#C1", "join", dec(24, 5, 50), last_read=dec(24, 4))  # not read around the reset
    await move(db, "#C1", "leave", dec(24, 6))
    assert list(await repo.starting_list(db, "#C", SEASON, NOW)) == ["#A", "#C1"]


async def test_whoever_was_seen_again_after_a_hole_may_have_been_there(clan):
    """The game often takes a break when a season ends, and nobody saw who came back during it."""
    end, later = SEASON.end, SEASON.end + timedelta(hours=3)
    await read_clan(clan, later, member("#A", "Alice"), member("#B", "Bob"))
    await move(clan, "#B", "join", end + timedelta(minutes=20), last_read=end + timedelta(minutes=19))
    assert await repo.starting_list(clan, "#C", SEASON, later) == {"#A": "Alice"}
    await move(clan, "#A", "leave", end + timedelta(minutes=20), last_read=end - timedelta(minutes=5))
    await move(clan, "#A", "join", end + timedelta(minutes=40))
    assert await repo.starting_list(clan, "#C", SEASON, later) == {"#A": "Alice", "#B": "Bob"}


async def test_guests_who_came_after_a_hole_arent_on_the_list(clan):
    """They'd be the ones to crowd out who was there and has left since: an event can only have so many."""
    end, later = SEASON.end, SEASON.end + timedelta(days=3)
    await read_clan(clan, later, member("#A", "Alice"), member("#N", "Nia"))
    await known(clan, "#C1", "Cara")
    await move(clan, "#D1", "join", end + timedelta(minutes=6), last_read=end - timedelta(minutes=2))
    for tag, kind, hours in (
        ("#D1", "leave", 1),  # may have come just before the end
        ("#E1", "join", 2),
        ("#E1", "leave", 3),
        ("#C1", "leave", 30),
        ("#N", "join", 40),
    ):
        await move(clan, tag, kind, end + timedelta(hours=hours))
    assert list(await repo.starting_list(clan, "#C", SEASON, later)) == ["#A", "#D1", "#C1"]


async def test_the_list_for_a_season_thats_over_is_who_was_there_at_its_end(clan):
    later = SEASON.end + timedelta(days=2, hours=3)
    await read_clan(clan, later, member("#A", "Alice"), member("#B", "Bob"))
    await known(clan, "#C1", "Cara")
    await known(clan, "#D1", "Dan")
    await move(clan, "#D1", "leave", SEASON.end - timedelta(hours=1))
    await move(clan, "#B", "join", SEASON.end + timedelta(hours=7))
    await move(clan, "#C1", "leave", SEASON.end + timedelta(hours=30))
    assert await repo.starting_list(clan, "#C", SEASON, later) == {"#A": "Alice", "#C1": "Cara"}
    new = season_by_id("2026-12-28")
    assert await repo.starting_list(clan, "#C", new, later) == {"#A": "Alice", "#B": "Bob"}
    # Not read since the season ended: whoever was there last may still have been there then.
    await clan.execute("DELETE FROM clan_membership_events")
    await read_clan(clan, SEASON.end - timedelta(minutes=9), member("#A", "Alice"), member("#B", "Bob"))
    assert await repo.starting_list(clan, "#C", SEASON, later) == {"#A": "Alice", "#B": "Bob"}


async def test_a_clan_linked_after_the_season_starts_its_list_with_whoever_is_known(db):
    """Nobody can tell who was there at its end. Someone who came later may have been away for a while."""
    later = SEASON.end + timedelta(days=2, hours=3)
    await link(db, SEASON.end + timedelta(days=1))
    await read_clan(db, later, member("#A", "Alice"), member("#B", "Bob"))
    await move(db, "#B", "join", SEASON.end + timedelta(days=1, hours=5))
    assert await repo.starting_list(db, "#C", SEASON, later) == {"#A": "Alice", "#B": "Bob"}


async def test_legend_one_in_a_season_thats_over_is_who_had_a_rank(clan):
    """The leagues change on the Monday it ends."""
    later = SEASON.end + timedelta(hours=3)
    down, up = member("#A", "Alice", league="Legend League II"), member("#C1", "Cara")
    await read_clan(clan, later, down, member("#B", "Bob"), up)

    async def listed():
        return list(await repo.starting_list(clan, "#C", SEASON, later, legend_one=True))

    assert await listed() == ["#B", "#C1"]  # no ranking at all: the leagues are all there is
    await rank_day(clan, "2026-12-27", ("#A", 230, 5380))  # Bob couldn't be read that night
    assert await listed() == ["#A", "#B", "#C1"]
    await store_list(clan, ("#B", 551, 5333))  # without Alice, by the game's mistake
    assert await listed() == ["#A", "#B"]


async def test_nobody_with_a_rank_in_the_final_ranking_is_nobody(clan):
    """Someone who only moved up when the season ended had no rank in it."""
    later = SEASON.end + timedelta(hours=3)
    await read_clan(clan, later, member("#A", "Alice"), member("#B", "Bob", league="Legend League II"))
    await rank_day(clan, "2026-12-27", ("#Z", 1, 6100))  # the bot's own may not know this clan's players
    assert list(await repo.starting_list(clan, "#C", SEASON, later, legend_one=True)) == ["#A"]
    await store_list(clan, ("#Z", 1, 6100))
    assert await repo.starting_list(clan, "#C", SEASON, later, legend_one=True) == {}


async def test_a_clan_that_was_never_read_has_no_list(db):
    await link(db, dec(24, 6, 58))
    assert await repo.starting_list(db, "#C", SEASON, NOW) == {}
    assert await repo.starting_list(db, "#C", SEASON, NOW, legend_one=True) == {}


# ------------------------------------------------------------------ since when the clan is read


async def test_history_starts_when_a_server_first_linked_the_clan(db):
    assert await repo.history_start(db, "#C") is None
    await link(db, dec(10, 8, 30), guild=2)
    await link(db, dec(3, 19, 6, 53), guild=1)
    assert await repo.history_start(db, "#C") == dec(3, 19, 6, 53)  # stored without an offset: it's UTC
    assert await repo.history_start(db, "#D") is None


async def test_history_is_kept_when_the_clan_is_linked_again(clan):
    """Linking the clan again restarts guild_clans.added_at; what was seen before still counts for an
    event made before that."""
    event = await repo.get_event(clan, 1, await create(clan))
    assert event.history_from == LINKED
    await clan.remove_guild_clan(1, "#C")
    assert (await repo.load_facts(clan, event, ENTRANTS, NOW)).known_from == LINKED
    await link(clan, dec(20, 12))
    assert (await repo.get_event(clan, 1, event.id)).history_from == LINKED
    assert (await repo.load_facts(clan, event, ENTRANTS, NOW)).known_from == LINKED
    # An event made only now can't know what was missed while nobody read the clan.
    assert (await repo.load_facts(clan, EVENT, ENTRANTS, NOW)).known_from == dec(20, 12)
    new = await repo.get_event(clan, 1, await create(clan, replace(EVENT, season=NEXT)))
    assert new.history_from == dec(20, 12)
    # What the preview was worked out with is what's saved.
    previewed = replace(EVENT, guild_id=2, history_from=LINKED)
    assert (await repo.get_event(clan, 2, await create(clan, previewed))).history_from == LINKED


async def test_history_is_todays_start_when_thats_earlier(clan):
    late = replace(EVENT, history_from=dec(10))
    assert (await repo.load_facts(clan, late, ENTRANTS, NOW)).known_from == LINKED


async def test_nothing_is_known_of_a_clan_nobody_linked(db):
    await move(db, "#A", "join", dec(5, 12))
    facts = await repo.load_facts(db, EVENT, ENTRANTS, NOW)
    assert (facts.known_from, facts.known_until, facts.as_of) == (NOW, SEASON.start, None)
    assert facts.entrants[0].moves == ()


async def test_a_clan_linked_today_has_its_first_standings_after_the_next_reset(db):
    """At the resets before that nobody was seen in the clan: standings of those would have a "?" for
    everyone, with nothing for the leaders to decide yet."""
    await link(db, dec(24, 6))
    await read_clan(db, dec(24, 6, 59), member("#A"), member("#B"))
    await rank_day(db, "2026-12-23", ("#A", 219, 5414))
    assert (await repo.load_facts(db, EVENT, ENTRANTS, NOW)).as_of is None
    await read_clan(db, dec(25, 6, 59), member("#A"), member("#B"))
    await rank_day(db, "2026-12-24", ("#A", 219, 5414))
    assert (await repo.load_facts(db, EVENT, ENTRANTS, dec(25, 7))).as_of == dec(25)


async def test_a_clan_linked_after_the_season_still_gets_its_final_standings(db):
    await link(db, dec(29, 6))
    await read_clan(db, dec(29, 6, 59), member("#A"), member("#B"))
    await store_list(db, ("#A", 231, 5530))
    facts = await repo.load_facts(db, EVENT, ENTRANTS, dec(29, 7))
    assert (facts.as_of, facts.official) == (dec(28), True)
    assert blocked(EVENT, facts, dec(29, 7)) == "undecided"


async def test_moves_from_before_the_history_starts_are_dropped(db):
    """They're from an earlier time the clan was linked: who came and went after them wasn't seen."""
    start = dec(3, 19, 6, 53)
    await link(db, start)
    await move(db, "#A", "join", start - timedelta(microseconds=1), last_read=dec(2))
    await move(db, "#A", "leave", start)
    await move(db, "#B", "join", start + timedelta(microseconds=1), last_read=dec(2))
    facts = await repo.load_facts(db, EVENT, ENTRANTS, NOW)
    assert [e.moves for e in facts.entrants] == [
        (Move(False, start),),
        (Move(True, start + timedelta(microseconds=1)),),
    ]
    # Bob's join shows a hole that began back then: it counts. The one Alice's join showed is gone with it.
    assert facts.gaps == ((dec(2), start + timedelta(microseconds=1)),)


# ------------------------------------------------------------------ joins, leaves and holes


async def test_moves_are_this_clans_oldest_first(clan):
    """All of them, whatever the season: one from before it says who was in at its first reset, one
    from after it who was in at its last."""
    await move(clan, "#A", "leave", dec(12, 9))
    await move(clan, "#A", "join", datetime(2026, 11, 20, 8, tzinfo=UTC))
    await move(clan, "#A", "join", datetime(2027, 1, 3, tzinfo=UTC))
    await move(clan, "#A", "join", dec(12, 10), clan="#D")
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, datetime(2027, 1, 4, tzinfo=UTC))
    assert facts.entrants[0].moves == (
        Move(True, datetime(2026, 11, 20, 8, tzinfo=UTC)),
        Move(False, dec(12, 9)),
        Move(True, datetime(2027, 1, 3, tzinfo=UTC)),
    )
    assert facts.entrants[1].moves == ()


async def test_holes_show_in_anyones_moves(clan):
    """Zoe isn't in the event, but her leave shows the clan wasn't read for six hours: that hides
    everyone's moves."""
    await move(clan, "#Z", "leave", dec(20, 9), last_read=dec(20, 3))
    await move(clan, "#Y", "leave", dec(20, 9), last_read=dec(20, 3))  # noticed by the same read
    await move(clan, "#A", "join", dec(9, 6, 3, 1), last_read=dec(9, 6))
    await move(clan, "#B", "join", dec(8, 6, 3), last_read=dec(8, 6))  # 3 minutes: an ordinary read
    await move(clan, "#B", "leave", dec(7, 6))  # from before the bot noted the read before
    await move(clan, "#B", "leave", dec(6, 9), last_read=dec(6, 3), clan="#D")
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, NOW)
    assert facts.gaps == ((dec(9, 6), dec(9, 6, 3, 1)), (dec(20, 3), dec(20, 9)))


async def test_the_last_member_list_says_whos_in_the_clan(clan):
    """players.clan_tag follows each player's own reads, before or after the clan's."""
    await clan.store_player_row("#A", {"name": "Alice", "clan_tag": "#D"}, NOW.isoformat())
    await clan.store_player_row("#D", {"name": "Dan", "clan_tag": "#C"}, NOW.isoformat())
    facts = await repo.load_facts(clan, EVENT, [*ENTRANTS, Entrant("#D", "Dan")], NOW)
    assert {e.tag: e.in_clan for e in facts.entrants} == {"#A": True, "#B": True, "#D": False}
    assert facts.known_until == dec(24, 6, 59)


async def test_a_clan_poll_is_seen_whole_or_not_at_all(clan):
    """Every task shares one connection, so a read in the middle of a poll would see Alice's leave
    but not yet the member list without her."""
    halfway, go_on = asyncio.Event(), asyncio.Event()

    async def poll():
        async with clan.batch():
            await move(clan, "#A", "leave", dec(24, 7), last_read=dec(24, 6, 59))
            halfway.set()
            await go_on.wait()
            await read_clan(clan, dec(24, 7), member("#B", "Bob"))

    polling = asyncio.create_task(poll())
    await halfway.wait()
    loading = asyncio.create_task(repo.load_facts(clan, EVENT, ENTRANTS, dec(24, 7)))
    await asyncio.sleep(0.05)
    go_on.set()
    facts = await loading
    await polling
    alice = facts.entrants[0]
    assert (alice.moves, alice.in_clan) == ((Move(False, dec(24, 7)),), False)
    assert facts.known_until == dec(24, 7)


# ------------------------------------------------------------------ what the collector writes


def days_in(facts, tag) -> str:
    """The season's daily resets for one player: in the clan (x), not (.) or unknown (?)."""
    e = next(e for e in facts.entrants if e.tag == tag)
    known = {"known_from": facts.known_from, "known_until": facts.known_until, "gaps": facts.gaps}
    seen = (present(reset, e.moves, e.in_clan, **known) for reset in resets(SEASON))
    return "".join({True: "x", False: ".", None: "?"}[s] for s in seen)


async def test_a_clan_unlinked_for_a_month_leaves_a_hole(db):
    """Bob joined and Cara left while no server had the clan linked; then the cleanup ran, the bot was
    restarted and the clan was linked again. The first read can't tell when they came and went, but it
    must show that there's something nobody saw."""
    bot, away, back = FakeBot(db, FakeCoc()), dec(4, 12), dec(4, 12) + timedelta(days=32)

    async def read(col, when, *tags):
        bot.coc.clan = clan_obj([m(tag, "x") for tag in tags])
        await col._poll_clan("#C", when)

    col = await restarted(bot)
    await link(db, LINKED)
    await read(col, LINKED, "#A", "#Q")
    await read(col, away, "#A", "#Q")
    everyone = [*PLAYERS, ("#Q", "Cara")]
    event = await repo.get_event(db, 1, await create(db, players=everyone))
    await db.remove_guild_clan(1, "#C")
    await privacy.purge_old_data(db, back)
    col = await restarted(bot)
    await link(db, back)
    await read(col, back, "#A", "#B")
    facts = await repo.load_facts(db, event, await repo.entrants(db, event.id), back)
    assert facts.gaps == ((away, back),)
    assert {tag: days_in(facts, tag) for tag, _ in everyone} == {
        "#A": "x" * 28,  # there before and after it
        "#B": "." * 4 + "?" * 24,
        "#Q": "x" * 4 + "?" * 24,
    }


async def test_days_in_the_clan_dont_come_from_the_rankings(clan):
    """Which nights have a ranking says nothing about whether the clan was read then."""
    await move(clan, "#B", "join", dec(5, 12), last_read=dec(5, 11, 59))
    await move(clan, "#B", "leave", dec(20, 9), last_read=dec(20, 3))
    before = await repo.load_facts(clan, EVENT, ENTRANTS, NOW)
    for day in ("2026-12-01", "2026-12-02", "2026-12-19"):
        await rank_day(clan, day, ("#A", 230, 5380), ("#B", 540, 5310))
    after = await repo.load_facts(clan, EVENT, ENTRANTS, NOW)
    assert [days_in(after, tag) for tag in ("#A", "#B")] == [days_in(before, tag) for tag in ("#A", "#B")]
    assert after == before


# ------------------------------------------------------------------ as of which reset


@pytest.mark.parametrize(
    ("now", "last_read", "ranked", "as_of"),
    [
        pytest.param(dec(24, 7), dec(24, 6, 59), ("12-22", "12-23"), dec(24), id="this morning"),
        pytest.param(dec(24, 5, 4), dec(24, 5, 3), ("12-22", "12-23"), dec(23), id="a reset 4 minutes ago"),
        pytest.param(dec(24, 5, 5), dec(24, 5, 4), ("12-22", "12-23"), dec(24), id="a reset 5 minutes ago"),
        pytest.param(dec(24, 5, 30), dec(24, 4, 59), ("12-22", "12-23"), dec(23), id="clan not read since"),
        pytest.param(dec(24, 5, 30), dec(24, 5), ("12-22", "12-23"), dec(24), id="clan read at the reset"),
        pytest.param(dec(24, 7), dec(24, 6, 59), ("12-21", "12-22"), dec(23), id="a day without a ranking"),
        pytest.param(dec(24, 7), dec(24, 6, 59), ("12-10",), dec(11), id="two weeks without one"),
        pytest.param(dec(24, 7), dec(24, 6, 59), (), None, id="never ranked"),
        pytest.param(dec(24, 7), None, ("12-22", "12-23"), None, id="clan never read"),
        pytest.param(dec(1, 4), dec(1, 3, 59), (), None, id="no reset yet"),
        pytest.param(dec(1, 5, 4), dec(1, 5, 3), ("11-30",), None, id="the first reset 4 minutes ago"),
        pytest.param(dec(1, 5, 5), dec(1, 5, 4), ("11-30",), dec(1), id="the first reset 5 minutes ago"),
    ],
)
async def test_as_of_the_newest_reset_with_everything_in(db, now, last_read, ranked, as_of):
    await link(db, LINKED)
    for day in ("11-28", "11-29", *ranked):  # the first two are the season before's
        rank = int(day[-2:])
        await rank_day(db, f"2026-{day}", ("#A", rank, 5000 + rank))
    if last_read:
        await read_clan(db, last_read, member("#A"))
    facts = await repo.load_facts(db, EVENT, ENTRANTS, now)
    assert (facts.as_of, facts.official, facts.dropped) == (as_of, False, ())
    # Ranks and trophies are those of the legend day that ended at that reset.
    ended = (as_of - timedelta(days=1)).day if as_of else None
    assert finishes(facts) == {"#A": (ended, 5000 + ended) if as_of else (None, None), "#B": (None, None)}


async def test_nothing_of_another_season_is_used(db):
    """On Jan 26 the rankings of January and the lists of two other seasons are there too."""
    january = datetime(2027, 1, 26, 12, tzinfo=UTC)
    await link(db, LINKED)
    await read_clan(db, january, member("#A"))
    for day, rank in (("2026-12-26", 26), ("2026-12-27", 27), ("2026-12-28", 28), ("2027-01-25", 125)):
        await rank_day(db, day, ("#A", rank, 5000 + rank))
    await store_list(db, ("#A", 11, 5911), season_id="v2-2026-11-23T05:00:00Z")
    await store_list(db, ("#A", 13, 5913), season_id="v2-2027-01-18T05:00:00Z")
    facts = await repo.load_facts(db, EVENT, ENTRANTS[:1], january)
    assert (facts.as_of, facts.official, finishes(facts)) == (SEASON.end, False, {"#A": (27, 5027)})
    await store_list(db, ("#A", 12, 5912))
    facts = await repo.load_facts(db, EVENT, ENTRANTS[:1], january)
    assert (facts.as_of, facts.official, finishes(facts)) == (SEASON.end, True, {"#A": (12, 5912)})
    facts = await repo.load_facts(db, replace(EVENT, season=NEXT), ENTRANTS[:1], january)
    assert (facts.as_of, facts.official, finishes(facts)) == (NEXT.end, True, {"#A": (13, 5913)})


@pytest.mark.parametrize(
    ("start", "season"), [("2026-11-30", SEASON), ("2026-12-28", NEXT)], ids=["its first day", "its end"]
)
async def test_a_list_belongs_to_the_season_that_contains_its_date(db, start, season):
    await link(db, LINKED)
    await store_list(db, ("#Z", 1, 6000), season_id=f"v2-{start}T05:00:00Z")  # none of the event's players
    for event in (EVENT, replace(EVENT, season=NEXT)):
        facts = await repo.load_facts(db, event, ENTRANTS, NEXT.end)
        assert facts.official is (event.season == season)


# ------------------------------------------------------------------ the official list


async def test_the_official_list_stands_in_for_the_last_days_ranking(clan):
    """The bot's ranking of the last day was skipped: only the game's list has standings for the last
    reset."""
    await rank_day(clan, "2026-12-26", ("#A", 240, 5500), ("#B", 560, 5400))
    now = dec(28, 6)
    await read_clan(clan, now, member("#A"), member("#B"))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, now)
    assert (facts.as_of, facts.official) == (dec(27), False)
    assert finishes(facts) == {"#A": (240, 5500), "#B": (560, 5400)}
    await store_list(clan, ("#A", 231, 5530), ("#B", 602, 5390))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, now)
    assert (facts.as_of, facts.official) == (dec(28), True)
    assert finishes(facts) == {"#A": (231, 5530), "#B": (602, 5390)}


async def test_after_the_season_ranks_come_only_from_the_official_list(clan):
    """Bob is in the bot's ranking of the last day but not in the game's: he has no rank then, and
    leaders hear about it. Cara was in neither."""
    everyone = [*ENTRANTS, Entrant("#Q", "Cara")]
    now = dec(28, 6)
    await read_clan(clan, now, member("#A"), member("#B"), member("#Q"))
    await rank_day(clan, "2026-12-27", ("#A", 240, 5500), ("#B", 560, 5400), ("#Z", 1, 6000))
    facts = await repo.load_facts(clan, EVENT, everyone, now)
    assert (facts.official, facts.dropped) == (False, ())
    await store_list(clan, ("#A", 231, 5530), ("#Z", 2, 5990))
    facts = await repo.load_facts(clan, EVENT, everyone, now)
    assert (facts.official, facts.dropped) == (True, ("#B",))
    assert finishes(facts) == {"#A": (231, 5530), "#B": (None, None), "#Q": (None, None)}


async def test_an_account_that_hasnt_played_has_no_finish(clan):
    """Cara is in Legend I but still at the 5,000 trophies she started with. The game doesn't rank her,
    so she takes nobody's place, and the final ranking isn't missing her either."""
    everyone = [*ENTRANTS, Entrant("#Q", "Cara")]
    await rank_day(
        clan,
        "2026-12-23",
        ("#A", 1, 5414),
        ("#X", 2, 5100),
        ("#Q", 3, 5000),
        ("#Y", 4, 4995),
        ("#B", 5, 4990),
    )
    facts = await repo.load_facts(clan, EVENT, everyone, NOW)
    assert finishes(facts) == {"#A": (1, 5414), "#B": (4, 4990), "#Q": (None, None)}
    await read_clan(clan, dec(28, 6), member("#A"), member("#B"), member("#Q"))
    await rank_day(clan, "2026-12-27", ("#A", 240, 5500), ("#Q", 7100, 5000), ("#B", 8400, 4990))
    await store_list(clan, ("#A", 231, 5530), ("#B", 8390, 4990))
    facts = await repo.load_facts(clan, EVENT, everyone, dec(28, 6))
    assert (facts.official, facts.dropped) == (True, ())


async def test_a_list_from_before_the_season_ended_isnt_final(clan):
    await store_list(clan, ("#A", 1, 6000))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, NOW)
    assert (facts.as_of, facts.official) == (dec(24), False)
    assert finishes(facts) == {"#A": (219, 5414), "#B": (551, 5333)}


async def test_a_clan_that_cant_be_read_any_more_still_gets_its_final_standings(clan):
    """Unlinked on Dec 25: the final ranks are known, who was still in the clan on Dec 28 isn't. The
    leaders decide that, or the event could never be finished."""
    await read_clan(clan, dec(25, 6, 59), member("#A"), member("#B"))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, dec(28, 6))
    assert (facts.as_of, facts.official) == (dec(24), False)  # the 25th's, never ranked, are missing
    await store_list(clan, ("#A", 231, 5530))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, dec(28, 6))
    assert (facts.as_of, facts.official, facts.known_until) == (dec(28), True, dec(25, 6, 59))
    assert finishes(facts) == {"#A": (231, 5530), "#B": (None, None)}
    assert facts.dropped == ()  # Bob was ranked on the 23rd; nobody knows if he still was on the last day
    assert blocked(EVENT, facts, dec(28, 6)) == "undecided"


# ------------------------------------------------------------------ players


async def test_what_is_known_about_each_player(clan):
    await clan.store_player_row("#A", {"name": "Alicia", "league": "Legend League I"}, NOW.isoformat())
    await clan.store_player_row("#B", {"name": "Bob", "league": "Legend League II"}, NOW.isoformat())
    await clan.link_player("#A", 7, verified=True)
    await clan.link_player("#B", 8)  # only a manager's word that it's theirs
    decided = {"decision": SKIP, "reason": "Missed CWL", "decided_by": LEADER, "decided_at": NOW}
    players = [Entrant("#Q", "Cara"), Entrant("#B", "Bob", **decided), Entrant("#A", "Alice")]
    cara, bob, alice = (await repo.load_facts(clan, EVENT, players, NOW)).entrants
    assert (alice.name, alice.legend_one) == ("Alicia", True)  # renamed since
    assert (alice.linked_to, alice.link_verified) == (7, True)
    assert (bob.legend_one, bob.linked_to, bob.link_verified) == (False, 8, False)
    assert {k: getattr(bob, k) for k in decided} == decided
    assert (bob.in_clan, bob.rank, bob.trophies) == (True, 551, 5333)  # what they decided on stays visible
    # Nothing stored about her: the name she was added with, and no claim about her league.
    assert cara == Entrant("#Q", "Cara") and cara.legend_one is None


async def test_the_clans_other_players_are_read_too(clan):
    """Leaders may have forgotten someone, so everyone else in the clan gets the same numbers: from the
    ranking, not the trophies they have by now."""
    await read_clan(
        clan, dec(24, 6, 59), member("#A", "Alice"), member("#B", "Bob"), member("#D", "Dan", 5000)
    )
    await move(clan, "#D", "join", dec(12, 9))
    await rank_day(clan, "2026-12-23", ("#A", 219, 5414), ("#B", 551, 5333), ("#D", 300, 5390))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, NOW)
    (dan,) = facts.others
    assert (dan.tag, dan.name, dan.rank, dan.trophies) == ("#D", "Dan", 300, 5390)
    assert (dan.moves, dan.in_clan, dan.legend_one) == ((Move(True, dec(12, 9)),), True, True)
    assert [e.tag for e in facts.entrants] == ["#A", "#B"]


async def test_someone_who_left_after_the_season_is_still_read(clan):
    """They were there at its last reset, so they can have been forgotten too."""
    now = dec(30, 7)
    await clan.store_player_row("#D", {"name": "Dan", "league": "Legend League I"}, now.isoformat())
    await move(clan, "#D", "leave", dec(29, 9))
    await move(clan, "#E", "leave", dec(29, 9))  # nothing else is stored about them
    await move(clan, "#F", "leave", dec(27, 9))
    await move(clan, "#A", "leave", dec(29, 9))  # in the event
    await read_clan(clan, dec(30, 6, 59), member("#B", "Bob"))
    await store_list(clan, ("#A", 231, 5530), ("#B", 551, 5333), ("#D", 300, 5390), ("#E", 310, 5380))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, now)
    assert [(e.tag, e.name, e.rank, e.in_clan) for e in facts.others] == [
        ("#D", "Dan", 300, False),
        ("#E", "#E", 310, False),
    ]


async def test_only_the_events_own_players_can_be_missing_from_the_final_ranking(clan):
    await read_clan(clan, dec(28, 6), member("#A", "Alice"), member("#B", "Bob"), member("#D", "Dan"))
    await rank_day(clan, "2026-12-27", ("#A", 219, 5414), ("#B", 551, 5333), ("#D", 300, 5390))
    await store_list(clan, ("#A", 231, 5530))
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, dec(28, 7))
    assert facts.dropped == ("#B",)


async def test_an_event_that_isnt_saved_yet(clan):
    """The preview: nothing is written."""
    changes = clan.conn.total_changes
    facts = await repo.load_facts(clan, EVENT, ENTRANTS, NOW)
    assert (facts.as_of, facts.known_from) == (dec(24), LINKED)
    assert finishes(facts) == {"#A": (219, 5414), "#B": (551, 5333)}
    assert clan.conn.total_changes == changes and await repo.list_events(clan) == []
    assert (await repo.load_facts(clan, EVENT, [], NOW)).entrants == ()


@pytest.mark.parametrize("now", [NOW, dec(28, 6)], ids=["during", "after"])
async def test_big_tables_are_read_through_their_indexes(clan, now):
    """Rankings hold thousands of players a day, and the loader runs every few minutes per event."""
    await read_clan(clan, now, member("#A"))
    await store_list(clan, ("#A", 231, 5530))
    queries: list[str] = []
    await clan.conn.set_trace_callback(queries.append)
    await repo.load_facts(clan, EVENT, ENTRANTS, now)
    await clan.conn.set_trace_callback(None)
    big = ("legend_day_full_ranks", "clan_membership_events", *(["season_finishes"] if now != NOW else []))
    for table in big:
        plans = [
            step["detail"]
            for q in queries
            if f"FROM {table} " in q
            for step in await clan.fetchall(f"EXPLAIN QUERY PLAN {q}")
        ]
        assert plans and all(p.startswith("SEARCH") for p in plans), plans  # a SCAN reads all of it


# ------------------------------------------------------------------ CWL, other accounts, who's missing


def window(start, end) -> Window:
    return Window(start.date().isoformat(), start, end)


@pytest.mark.parametrize(
    ("season", "months"),
    [
        pytest.param(SEASON, ("2026-12", "2027-01"), id="ends Dec 28"),
        pytest.param(NEXT, ("2027-01", "2027-02"), id="ends Jan 25"),
        # Oct 4 to Nov 1, 05:00: October's CWL began before it, November's begins 3 hours after it.
        pytest.param(season_by_id("2027-10-04"), ("2027-11",), id="ends on the 1st at 05:00"),
        pytest.param(season_by_id("2027-11-01"), ("2027-11", "2027-12"), id="starts on the 1st at 05:00"),
        pytest.param(
            window(datetime(2027, 10, 4, 8, tzinfo=UTC), datetime(2027, 11, 1, 8, tzinfo=UTC)),
            ("2027-11",),
            id="ends as CWL starts",
        ),
        pytest.param(
            window(datetime(2027, 10, 1, 8, tzinfo=UTC), datetime(2027, 11, 1, 8, 1, tzinfo=UTC)),
            ("2027-10", "2027-11", "2027-12"),
            id="starts as one CWL does and ends after the next has",
        ),
    ],
)
def test_the_cwls_of_a_season_and_the_one_after_it(season, months):
    assert repo.cwl_months(season) == months


def test_when_a_cwl_is_over_and_the_leaders_check_comes():
    assert repo.cwl_over("2026-12") == datetime(2026, 12, 12, 12, tzinfo=UTC)
    assert repo.cwl_check_at(SEASON) == repo.cwl_over("2027-01") == datetime(2027, 1, 12, 12, tzinfo=UTC)


async def cwl_war(db, lineup, *, round_no=1, missed=(), unseen=0, against=("#X",), **columns):
    """A CWL war of the clan, seen to its end unless ``columns`` say otherwise. Everyone in the lineup
    attacked but those in ``missed``; ``unseen``: attacks of the clan the bot has no record of."""
    made = [t for t in lineup if t not in missed]
    war = {
        "clan_tag": "#C",
        "war_type": "cwl",
        "cwl_season": "2026-12",
        "cwl_round": round_no,
        "state": "warEnded",
        "attacks_per_member": 1,
        "clan_attacks": len(made) + unseen,
        "result": "win",
        **columns,
    }
    war["preparation_start"] = f"{war['cwl_season']}-{round_no:02}T08:00:00+00:00"
    war_id = await db.execute(
        f"INSERT INTO wars ({', '.join(war)}) VALUES ({', '.join('?' * len(war))})", war.values()
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, ?, 'x', ?)",
        [*((war_id, t, 0) for t in lineup), *((war_id, t, 1) for t in against)],
    )
    await db.executemany(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#X', 2, 80, 1, 0, 'x')",
        [(war_id, i, t) for i, t in enumerate(made, 1)],
    )


async def test_cwl_records(db):
    await cwl_war(db, ["#A", "#B"], round_no=1)
    await cwl_war(db, ["#A", "#B"], round_no=2, missed=["#A"], attacks_per_member=None)
    await cwl_war(db, ["#A"], round_no=3, missed=["#A"], unseen=1)  # the one not on record may be hers
    await cwl_war(db, ["#A"], round_no=4, missed=["#A"], result=None)  # its end wasn't seen
    await cwl_war(db, ["#A"], round_no=5, missed=["#A"], state="inWar", result=None)  # still has time
    await cwl_war(db, ["#A"], round_no=6, missed=["#A"], state="preparation", result=None)
    await cwl_war(db, ["#A"], round_no=7, missed=["#A"], war_type="random")
    await cwl_war(db, ["#A"], missed=["#A"], cwl_season="2026-11")
    assert await repo.cwl_records(db, ["#A", "#B", "#Q"], ("2026-12", "2027-01")) == {
        "#A": CwlRecord("#A", rounds=4, missed=1, unsure=2),
        "#B": CwlRecord("#B", rounds=2, missed=0, unsure=0),
        "#Q": CwlRecord("#Q", rounds=0, missed=0, unsure=0),  # in no lineup the bot saw
    }
    assert (await repo.cwl_records(db, ["#A"], ("2026-11",)))["#A"] == CwlRecord("#A", 1, 1, 0)
    assert await repo.cwl_records(db, [], ("2026-12",)) == {}


async def test_cwl_records_add_up_the_clans_a_player_was_in(db):
    """December for one clan and January for another, which met a third linked clan: that war is stored
    from both sides."""
    await cwl_war(db, ["#A"], missed=["#A"])
    await cwl_war(db, ["#A"], clan_tag="#D", cwl_season="2027-01", against=["#B"])
    await cwl_war(db, ["#B"], clan_tag="#E", cwl_season="2027-01", against=["#A"], missed=["#B"])
    assert await repo.cwl_records(db, ["#A", "#B"], repo.cwl_months(SEASON)) == {
        "#A": CwlRecord("#A", rounds=2, missed=1, unsure=0),
        "#B": CwlRecord("#B", rounds=1, missed=1, unsure=0),
    }


async def test_other_accounts_of_the_same_discord_user(db):
    await db.store_player_row("#D", {"name": "Dan"}, NOW.isoformat())
    await db.link_player("#A", 7, verified=True)
    await db.link_player("#D", 7, verified=True)
    await db.link_player("#E", 7)  # only a manager's word that it's theirs
    await db.link_player("#B", 8)
    assert await repo.other_accounts(db, ["#A", "#B", "#Q"]) == {
        "#A": [OtherAccount("#D", "Dan", verified=True), OtherAccount("#E", "#E", verified=False)],
        "#B": [],  # linked, but the only account
        "#Q": [],  # not linked
    }
    # When the player's own link is the unproven one, the others may be a stranger's just the same.
    assert [a.verified for a in (await repo.other_accounts(db, ["#E"]))["#E"]] == [False, False]
