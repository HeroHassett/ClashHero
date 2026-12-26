"""CWL base rounds end to end against a real (in-memory) database with fake Discord objects:
drafting a round when its preparation starts, the round panel, sending each player their base
(DM, channel or both, with fallbacks), 3-star swaps, recording use at battle start, sending by
itself and reminding once a minute, the cog that wires it to the collector's events, and turning
the feature on for a clan."""

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import aiohttp
import discord
import pytest
from test_roster_flows import FakeBot, FakeChannel, FakeGuild

from clashhero import events as ev
from clashhero.cogs import _base_views as views
from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.cogs import cwl_bases as cwl_cog
from clashhero.events import CWLRoundPrepared
from clashhero.repos import bases, cwl_bases
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import Undelivered
from clashhero.utils.fmt import display_width, ts
from clashhero.utils.resolve import ResolveError

NOW = datetime.now(UTC).replace(microsecond=0)
LOCKS = NOW + timedelta(hours=20)
SET_BY = f"🔒 Set it in the game before {ts(LOCKS, 'f')} ({ts(LOCKS, 'R')})."
SET_IT = f"{SET_BY.removesuffix('.')}, then press **Base set ✅**."
# Player names that would spoil a message, and how it shows them.
ODD_NAMES = [("\u3164", "#P1"), ("\u202ecilA", "cilA"), ("*A* @here", "\\*A\\* @\u200bhere")]
SEASON = "2026-12"
CHANNEL = 50
LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH16%3AWB%3AAAAA"
LINEUP = (("#P1", "Alpha", 16), ("#P2", "Bravo", 16))


# ------------------------------------------------------------------ fakes


class Bot(FakeBot):
    """The roster flows' fake bot, plus the collector's look-ups: the round in preparation, and a
    round's lineup now (``lineups``, by war tag; the game doesn't answer for any other)."""

    def __init__(self, db, channels=(), prepared=None):
        super().__init__(db, channels)
        self.prepared = prepared
        self.fetched = []
        self.lineups = {}
        self.looked_up = []
        self.collector = NS(fetch_cwl_preparation=self._fetch, cwl_lineup_in_preparation=self._lineup)

    async def _fetch(self, clan_tag):
        self.fetched.append(clan_tag)
        return self.prepared

    async def _lineup(self, clan_tag, war_tag):
        self.looked_up.append(war_tag)
        return self.lineups.get(war_tag)

    async def fetch_channel(self, cid):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "gone")


class NoFilesChannel(FakeChannel):
    """A channel where the bot lacks Attach Files: posts with a file are refused."""

    async def send(self, content=None, **kw):
        if kw.get("file") is not None:
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Permissions")
        return await super().send(content, **kw)


class FakeDMs:
    """Stands in for ``outbox.send_dm``: records each DM; users in ``closed`` can't be reached."""

    def __init__(self, closed=()):
        self.calls = []
        self.closed = set(closed)

    async def __call__(self, bot, user_id, *, embed, view=None, file=None, **kw):
        self.calls.append(NS(user_id=user_id, embed=embed, view=view, file=file))
        return user_id not in self.closed

    def to(self, user_id):
        return [c for c in self.calls if c.user_id == user_id]


async def world(
    db,
    monkeypatch,
    *,
    guild=1,
    clan="#C",
    closed=(),
    outsiders=(),
    prepared=None,
    channel=None,
    **settings,
):
    """A server with the clan turned on, its channel, and DMs faked. ``outsiders`` aren't in it."""
    channel = channel or FakeChannel(CHANNEL)
    bot = Bot(db, [channel], prepared)
    bot.outsiders.update(outsiders)
    dms = FakeDMs(closed)
    monkeypatch.setattr(rounds, "send_dm", dms)
    s = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=CHANNEL, **settings)
    for linked in {1, guild}:  # linked in this server (and in the one running it)
        await db.add_guild_clan(linked, clan)
    await cwl_bases.save_settings(db, guild, clan, s, by=7)
    return NS(bot=bot, channel=channel, dms=dms)


def event(round_no=1, lineup=LINEUP, *, clan="#C", season=SEASON, locks_at=LOCKS):
    return CWLRoundPrepared(
        clan_tag=clan,
        season=season,
        round_no=round_no,
        war_tag=f"#W{round_no}",
        locks_at=locks_at,
        lineup=tuple(lineup),
    )


async def add_bases(db, *names, th=16, guild=1):
    return [await bases.add_base(db, guild, n, th, added_by=7, link=LINK) for n in names]


async def add_image(db, base_id):
    await db.execute(
        "INSERT INTO base_images (base_id, filename, data) VALUES (?, 'base.png', ?)", (base_id, b"png")
    )


async def rows_by_tag(db, round_id):
    return {r["player_tag"]: r for r in await cwl_bases.assignments(db, round_id)}


def war(round_no, *, clan="#C", war_type="cwl", state="inWar", season=SEASON):
    """A ``wars`` row as the collector dispatches it."""
    return {
        "clan_tag": clan,
        "war_type": war_type,
        "cwl_season": season,
        "cwl_round": round_no,
        "state": state,
        "start_time": NOW.isoformat(),
    }


def attack(defender, *, stars=3, attacker="#E1"):
    """A ``war_attacks`` row as the collector dispatches it."""
    return {"attacker_tag": attacker, "defender_tag": defender, "stars": stars, "is_opponent": 1}


def plain(rows):
    return {tag: dict(r) for tag, r in rows.items()}


def embeds_sent(channel):
    return [kw["embed"] for _, kw in channel.sent if kw.get("embed") is not None]


def notices(channel):
    return [e.description for e in embeds_sent(channel) if "No fresh" in (e.description or "")]


def out_of(what, round_no=1, panel=5000):
    """The notice about Town Halls with no fresh base left, which links to the round's panel."""
    link = f"https://discord.com/channels/1/{CHANNEL}/{panel}"
    return (
        f"⚠️ No fresh bases left for {what}. Add bases with `/bases panel`, then press **Re-pick** on "
        f"[round {round_no}'s panel]({link})."
    )


def item_ids(view):
    return [getattr(i, "custom_id", None) for i in view.children]


def labels(view):
    """Button labels, looking inside DynamicItems."""
    return [getattr(i, "item", i).label for i in view.children]


# ------------------------------------------------------------------ drafting


async def test_round_one_drafted_and_panel_posted(db, monkeypatch):
    w = await world(db, monkeypatch)
    ids = set(await add_bases(db, "Ring", "Moat", "Spiral"))
    rid = await rounds.prepare_round(w.bot, event())
    rows = await rows_by_tag(db, rid)
    assert set(rows) == {"#P1", "#P2"}
    assert {(r["status"], r["reason"]) for r in rows.values()} == {("draft", "initial")}
    picked = {r["base_id"] for r in rows.values()}
    assert len(picked) == 2 and picked <= ids  # distinct bases from the library
    assert (rows["#P1"]["player_name"], rows["#P1"]["town_hall"]) == ("Alpha", 16)
    rnd = await cwl_bases.get_round(db, rid)
    assert (rnd["round_no"], rnd["season_id"], rnd["war_tag"]) == (1, SEASON, "#W1")
    assert datetime.fromisoformat(rnd["locks_at"]) == LOCKS
    assert rnd["prepared_at"] is not None and rnd["sent_at"] is None
    # The panel went to the clan's channel and its ids are stored; nobody was messaged yet.
    assert len(w.channel.sent) == 1
    panel = w.channel.sent[0][1]["embed"]
    assert "Alpha" in panel.description and "Bravo" in panel.description
    assert (rnd["panel_channel_id"], rnd["panel_message_id"]) == (CHANNEL, 5000)
    assert w.dms.calls == []


async def test_prepare_round_ignores_clans_nobody_turned_on(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring")
    assert await rounds.prepare_round(w.bot, event(clan="#OFF")) is None
    assert w.channel.sent == []


async def test_prepare_round_twice_drafts_once(db, monkeypatch):
    """The same round can be announced again: after a restart, or on the poll after the clan was
    turned on. The draft and the panel stay as they were."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat", "Spiral")
    rid = await rounds.prepare_round(w.bot, event())
    (newer,) = await add_bases(db, "Newer")
    alpha = (await rows_by_tag(db, rid))["#P1"]
    await cwl_bases.update_assignment(db, alpha["id"], base_id=newer, reason="leader")  # a leader's change
    assert await rounds.prepare_round(w.bot, event()) == rid
    alpha = (await rows_by_tag(db, rid))["#P1"]
    assert (alpha["base_id"], alpha["reason"]) == (newer, "leader")  # not redrafted
    assert len(w.channel.sent) == 1  # no second panel


async def test_failed_panel_post_is_retried_on_the_next_announcement(db, monkeypatch):
    """The panel and the out-of-fresh notice couldn't be posted when the round was drafted: the
    next announcement (after a restart) posts them, once."""
    w = await world(db, monkeypatch)
    lineup = (("#P1", "Alpha", 16), ("#P2", "Bravo", 16))
    await add_bases(db, "Ring")  # one TH16 base for two players
    w.bot.channels.clear()  # the channel can't be reached at first
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    rnd = await cwl_bases.get_round(db, rid)
    assert rnd["prepared_at"] is not None and rnd["panel_message_id"] is None
    assert w.channel.sent == []
    w.bot.channels[CHANNEL] = w.channel
    assert await rounds.prepare_round(w.bot, event(1, lineup)) == rid
    panels = [e for e in embeds_sent(w.channel) if e.title and e.title.startswith("Round 1 bases")]
    assert len(panels) == 1
    assert notices(w.channel) == [out_of("**TH16**. 1 TH16 player has no base for this round")]
    assert (await cwl_bases.get_round(db, rid))["panel_message_id"] == 5000
    assert await rounds.prepare_round(w.bot, event(1, lineup)) == rid  # and again: nothing new
    assert len(w.channel.sent) == 2


async def test_kept_rows_are_never_sent(db, monkeypatch):
    w = await world(db, monkeypatch, swap_every=2)  # round 2 isn't a swap round
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    first = {t: r["base_id"] for t, r in (await rows_by_tag(db, r1)).items()}
    w.dms.calls.clear()
    r2 = await rounds.prepare_round(w.bot, event(2))
    rows = await rows_by_tag(db, r2)
    assert {t: (r["status"], r["reason"], r["base_id"]) for t, r in rows.items()} == {
        t: ("kept", "kept", base_id) for t, base_id in first.items()
    }
    report = await rounds.send_round(w.bot, r2, by=7)
    assert (report.sent, w.dms.calls) == (0, [])
    assert {r["status"] for r in (await rows_by_tag(db, r2)).values()} == {"kept"}


async def test_three_starred_since_last_pick_swaps_at_draft(db, monkeypatch):
    """With "only if 3-starred", a player is swapped when the base they hold conceded 3 stars,
    even on an earlier round; a 3-star on a base they've since swapped away from doesn't count."""
    w = await world(db, monkeypatch, only_three_starred=True)
    lineup = (("#P1", "Alpha", 16), ("#P2", "Bravo", 16), ("#P3", "Charlie", 16))
    a, b, c, d, e, f = await add_bases(db, "A", "B", "C", "D", "E", "F")
    r1 = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 1, "#W1", LOCKS.isoformat()))["id"]
    r2 = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 2, "#W2", LOCKS.isoformat()))["id"]
    # #P1: sent A in round 1, 3-starred in round 1, kept A in round 2 -> swapped in round 3.
    await cwl_bases.save_assignment(
        db, r1, "#P1", base_id=a, reason="initial", status="sent", three_starred=1
    )
    await cwl_bases.save_assignment(db, r2, "#P1", base_id=a, reason="kept", status="kept")
    # #P2: 3-starred on B in round 1, then swapped to D in round 2 -> keeps D.
    await cwl_bases.save_assignment(
        db, r1, "#P2", base_id=b, reason="initial", status="sent", three_starred=1
    )
    await cwl_bases.save_assignment(db, r2, "#P2", base_id=d, reason="three_star", status="set")
    # #P3: no 3-star -> keeps C.
    await cwl_bases.save_assignment(db, r1, "#P3", base_id=c, reason="initial", status="sent")
    await cwl_bases.save_assignment(db, r2, "#P3", base_id=c, reason="kept", status="kept")
    for base_id, rnd in ((a, 1), (b, 1), (c, 1), (d, 2)):
        await bases.record_usage(db, base_id, SEASON, rnd, None, clan_tag="#C")
    rows = await rows_by_tag(db, await rounds.prepare_round(w.bot, event(3, lineup)))
    assert (rows["#P1"]["reason"], rows["#P1"]["status"]) == ("three_star", "draft")
    assert rows["#P1"]["base_id"] in {e, f}
    assert (rows["#P2"]["reason"], rows["#P2"]["base_id"]) == ("kept", d)
    assert (rows["#P3"]["reason"], rows["#P3"]["base_id"]) == ("kept", c)


async def test_one_notice_names_every_town_hall_without_a_fresh_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    lineup = [
        ("#P1", "Alpha", 16),
        ("#P2", "Bravo", 16),
        ("#P3", "Charlie", 16),
        ("#P4", "Delta", 15),
        ("#P5", "Echo", 15),
        ("#P6", "Foxtrot", 14),
    ]
    await add_bases(db, "Ring")  # one TH16 base for three TH16 players
    await add_bases(db, "Moat", th=15)  # one TH15 base for two TH15 players
    await add_bases(db, "Spiral", "Box", th=14)
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    rows = await rows_by_tag(db, rid)
    assert sum(r["base_id"] is None for r in rows.values()) == 3  # never the same base twice
    without = "2 TH16 players and 1 TH15 player have no base for this round"
    assert notices(w.channel) == [out_of(f"**TH16** and **TH15**. {without}")]
    await rounds.prepare_round(w.bot, event(1, lineup))  # seen again: nothing posted twice
    assert len(notices(w.channel)) == 1


async def test_the_notice_says_that_swapped_players_keep_their_base(db, monkeypatch):
    """Nothing fresh for any swap: everybody keeps theirs, and each round says it once."""
    w = await world(db, monkeypatch)
    lineup = (("#P1", "Alpha", 16), ("#P2", "Bravo", 15))
    await add_bases(db, "Ring")
    await add_bases(db, "Moat", th=15)
    await next_round(w, 1, lineup)
    assert notices(w.channel) == []
    r2 = await rounds.prepare_round(w.bot, event(2, lineup))
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    keep = "**TH16** and **TH15**, so 2 players keep the base they have"
    assert notices(w.channel) == [out_of(keep, 2, panel)]
    r3 = await rounds.prepare_round(w.bot, event(3, lineup))
    panel = (await cwl_bases.get_round(db, r3))["panel_message_id"]
    assert notices(w.channel)[1:] == [out_of(keep, 3, panel)]


async def test_the_notice_tells_who_keeps_their_base_from_who_has_none(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    await next_round(w, 1)
    r2 = await rounds.prepare_round(w.bot, event(2, (*LINEUP, ("#P3", "Charlie", 16))))
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    keep = "**TH16**, so 2 players keep the base they have"
    expected = out_of(f"{keep}. 1 TH16 player has no base for this round", 2, panel)
    assert notices(w.channel) == [expected]


@pytest.mark.parametrize(
    ("spare", "keep"), [(1, "2 players keep the base they have"), (2, "1 player keeps the base they have")]
)
async def test_the_notice_counts_only_those_who_keep_their_base(db, monkeypatch, spare, keep):
    """The last fresh bases go to some of the three."""
    w = await world(db, monkeypatch)
    lineup = (*LINEUP, ("#P3", "Charlie", 16))
    await add_bases(db, "Ring", "Moat", "Island")
    await next_round(w, 1, lineup)
    await add_bases(db, *("Spiral", "Box")[:spare])
    r2 = await rounds.prepare_round(w.bot, event(2, lineup))
    got_one = [a for a in (await rows_by_tag(db, r2)).values() if a["status"] == "draft"]
    assert len(got_one) == spare
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    assert notices(w.channel) == [out_of(f"**TH16**, so {keep}", 2, panel)]


async def test_a_notice_beside_a_panel_that_isnt_out_yet_has_no_link(db, monkeypatch):
    """Discord couldn't take the panel, then took the notice."""
    w = await world(db, monkeypatch)
    send = rounds.send_to_channel

    async def no_panels(*args, view=None, **kw):
        if view is not None:
            raise Undelivered("Discord has trouble")
        return await send(*args, view=view, **kw)

    monkeypatch.setattr(rounds, "send_to_channel", no_panels)
    await rounds.prepare_round(w.bot, event(1))
    (notice,) = notices(w.channel)
    assert notice.endswith("then press **Re-pick** on round 1's panel.")


async def test_draft_picks_only_war_and_cwl_layouts(db, monkeypatch):
    """Farming, legend, hybrid and fun layouts stay in the library but are never handed out in CWL,
    even when they'd come first: three TH16 players, and only one war and one CWL base for them."""
    w = await world(db, monkeypatch)
    for name, kind in (("Farm", "farming"), ("Trophy", "legend"), ("Mix", "hybrid"), ("Joke", "fun")):
        await bases.add_base(db, 1, name, 16, added_by=7, type=kind, link=LINK)
    ring = await bases.add_base(db, 1, "Ring", 16, added_by=7, type="cwl", link=LINK)
    moat = await bases.add_base(db, 1, "Moat", 16, added_by=7, type="war", link=LINK)
    rid = await rounds.prepare_round(w.bot, event(1, (*LINEUP, ("#P3", "Charlie", 16))))
    picked = [r["base_id"] for r in (await rows_by_tag(db, rid)).values()]
    assert sorted(picked, key=lambda b: b or 0) == [None, ring, moat]
    # Only other kinds left: out of fresh.
    assert notices(w.channel) == [out_of("**TH16**. 1 TH16 player has no base for this round")]


async def test_reused_pick_shown_in_panel_without_notice(db, monkeypatch):
    w = await world(db, monkeypatch, reuse_when_out=True)
    a, b, c, d = await add_bases(db, "A", "B", "C", "D")
    r1 = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 1, "#W1", LOCKS.isoformat()))["id"]
    for tag, base_id in (("#P1", a), ("#P2", b), ("#P3", d)):
        await cwl_bases.save_assignment(db, r1, tag, player_name=tag, base_id=base_id, status="sent")
        await bases.record_usage(db, base_id, SEASON, 1, tag, clan_tag="#C")
    rid = await rounds.prepare_round(w.bot, event(2))  # a swap round; only C is fresh
    rows = await rows_by_tag(db, rid)
    assert (rows["#P1"]["base_id"], rows["#P1"]["reused"]) == (c, 0)
    assert (rows["#P2"]["base_id"], rows["#P2"]["reused"]) == (d, 1)  # #P3's old base, not in the lineup
    panel = w.channel.sent[0][1]["embed"].description
    assert panel.splitlines()[-3:] == [
        "`TH16` 📝 `D` Bravo ♻️",
        "",
        "-# 📝 to send · ♻️ used earlier this season",
    ]
    assert notices(w.channel) == []


async def test_base_held_last_round_is_not_fresh_before_its_usage_is_recorded(db, monkeypatch):
    """Round 2's preparation is announced as round 1's battle starts, possibly before round 1's
    usage is recorded: a base sent in round 1 is still not fresh, even for a player who left."""
    w = await world(db, monkeypatch)
    a, x = await add_bases(db, "A", "X")
    r1 = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 1, "#W1", LOCKS.isoformat()))["id"]
    await cwl_bases.save_assignment(db, r1, "#P1", base_id=a, reason="initial", status="sent")
    await cwl_bases.save_assignment(
        db, r1, "#P3", base_id=x, reason="initial", status="sent"
    )  # not in round 2
    assert await bases.used_this_season(db, 1, "#C", SEASON) == set()  # nothing recorded yet
    rid = await rounds.prepare_round(w.bot, event(2))  # a swap round; #P2 is new
    rows = await rows_by_tag(db, rid)
    assert x not in {r["base_id"] for r in rows.values()}
    assert (rows["#P1"]["status"], rows["#P1"]["reason"], rows["#P1"]["base_id"]) == ("kept", "paused", a)
    assert (rows["#P2"]["status"], rows["#P2"]["reason"], rows["#P2"]["base_id"]) == (
        "draft",
        "initial",
        None,
    )
    keep = "**TH16**, so 1 player keeps the base they have"
    assert notices(w.channel) == [out_of(f"{keep}. 1 TH16 player has no base for this round", 2)]


async def next_round(w, round_no, lineup=LINEUP):
    """Draft the round, then send it: who has which base in it."""
    rid = await rounds.prepare_round(w.bot, event(round_no, lineup))
    await rounds.send_round(w.bot, rid, by=7)
    return {tag: r["base_id"] for tag, r in (await rows_by_tag(w.bot.db, rid)).items()}


async def test_a_newcomer_gets_the_last_fresh_base_before_anybody_is_swapped(db, monkeypatch):
    w = await world(db, monkeypatch)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    await next_round(w, 1)
    held = await next_round(w, 2, (*LINEUP, ("#P3", "Charlie", 16)))
    assert held == {"#P1": ring, "#P2": moat, "#P3": spiral}


async def test_swaps_take_turns_while_fresh_bases_are_short(db, monkeypatch):
    """Round 2 has one fresh base, for Alpha. Round 3 has one too: it's Bravo's turn."""
    w = await world(db, monkeypatch)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    await next_round(w, 1)
    assert await next_round(w, 2) == {"#P1": spiral, "#P2": moat}
    (tower,) = await add_bases(db, "Tower")
    assert await next_round(w, 3) == {"#P1": spiral, "#P2": tower}


async def test_reuse_takes_recorded_bases_before_ones_not_recorded_yet(db, monkeypatch):
    """Out of fresh bases with reuse on: a base handed out last round whose usage isn't recorded
    yet is the most recently used, not the least."""
    w = await world(db, monkeypatch, reuse_when_out=True)
    a, x, y = await add_bases(db, "A", "X", "Y")
    r1 = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 1, "#W1", LOCKS.isoformat()))["id"]
    r2 = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 2, "#W2", LOCKS.isoformat()))["id"]
    await cwl_bases.save_assignment(db, r1, "#P3", base_id=y, status="sent")
    await bases.record_usage(db, y, SEASON, 1, "#P3", clan_tag="#C")
    await cwl_bases.save_assignment(db, r2, "#P1", base_id=a, status="sent")
    await cwl_bases.save_assignment(db, r2, "#P4", base_id=x, status="sent")  # round 2 not recorded yet
    rid = await rounds.prepare_round(w.bot, event(3, [("#P1", "Alpha", 16)]))
    alpha = (await rows_by_tag(db, rid))["#P1"]
    assert (alpha["base_id"], alpha["reused"]) == (y, 1)


# ------------------------------------------------------------------ sending


async def test_send_round_dms_each_draft_once_and_marks_sent(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    rows = await rows_by_tag(db, rid)
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.sent, report.dm_failed, report.unlinked) == (2, [], [])
    assert len(w.dms.to(101)) == 1 and len(w.dms.to(102)) == 1
    dm = w.dms.to(101)[0]
    base = await bases.get_base(db, rows["#P1"]["base_id"])
    assert dm.embed.title == base["name"]
    assert f"<t:{int(LOCKS.timestamp())}:f>" in dm.embed.description
    buttons = dm.view.children
    assert labels(dm.view) == ["Copy base", "Base set ✅"]
    assert buttons[0].url == LINK
    assert buttons[1].custom_id == f"cwlbase:set:{rows['#P1']['id']}:{rows['#P1']['base_id']}"
    after = await rows_by_tag(db, rid)
    for r in after.values():
        assert (r["status"], r["delivered_via"]) == ("sent", "dm")
        assert r["sent_at"] is not None
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is not None
    # The panel shows them as sent, and a summary went to the channel.
    panel = w.channel.messages[5000]
    assert "📨" in panel.edits[-1]["embed"].description
    assert "sent to 2 players" in embeds_sent(w.channel)[-1].description
    # Sending again sends nothing new.
    again = await rounds.send_round(w.bot, rid, by=7)
    assert again.sent == 0 and len(w.dms.calls) == 2


async def test_closed_dm_falls_back_to_channel(db, monkeypatch):
    w = await world(db, monkeypatch, closed={101})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.sent, report.dm_failed, report.unlinked) == (2, ["Alpha"], [])
    pings = [(content, kw) for content, kw in w.channel.sent if content and "<@101>" in content]
    assert len(pings) == 1
    content, kw = pings[0]
    assert "couldn't DM" in content
    alpha = (await rows_by_tag(db, rid))["#P1"]
    assert f"cwlbase:set:{alpha['id']}:{alpha['base_id']}" in item_ids(kw["view"])
    assert not any(content and "<@102>" in content for content, _ in w.channel.sent)  # DM went through
    rows = await rows_by_tag(db, rid)
    assert (rows["#P1"]["status"], rows["#P1"]["delivered_via"]) == ("sent", "channel")
    assert rows["#P2"]["delivered_via"] == "dm"
    assert report.undelivered == []
    summary = embeds_sent(w.channel)[-1].description
    assert "Alpha" in summary and "pinged here instead" in summary


def lines_of(post):
    """The lines of a channel post without a ping, a picture or a button."""
    content, kw = post
    assert content is None and kw.get("file") is None and kw.get("view") is None
    return kw["embed"].description.split("\n")


def row(player, base):
    """A player in a list of bases: the base's name opens it in the game."""
    return f"`TH16` **{player}** · [{base}]({LINK})"


NOT_LINKED = "so I can't message them. Their bases (tap one to open it in the game):"
LINK_HINT = "-# Once linked with `/link create`, a player gets their next base by DM."


async def test_players_nobody_can_message_share_one_post_with_the_summary(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)  # the only one who is linked
    names = [f"Base {n:02}" for n in range(1, 16)]
    await add_bases(db, *names)
    lineup = [(f"#P{n}", f"Player {n:02}", 16) for n in range(1, 16)]
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    report = await rounds.send_round(w.bot, rid, by=None)
    assert report.sent == 15 and [c.user_id for c in w.dms.calls] == [101]
    panel, post = w.channel.sent
    assert lines_of(post) == [
        "📨 Round **1** bases sent to 1 player · automatically",
        f"⚠️ **14 players aren't linked to Discord**, {NOT_LINKED}",
        *(row(f"Player {n:02}", f"Base {n:02}") for n in range(2, 16)),
        SET_BY,
        LINK_HINT,
    ]
    stored = await rows_by_tag(db, rid)
    assert {t: (r["status"], r["delivered_via"]) for t, r in stored.items()} == {
        tag: ("sent", "dm" if tag == "#P1" else "list") for tag, *_ in lineup
    }


async def test_a_list_leaves_out_what_the_names_of_a_pack_have_in_common(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Oak December CWL | 1 | box", "Oak December CWL | 2 | ring")
    rid = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, rid, by=None)
    players = [line for line in lines_of(w.channel.sent[-1]) if line.startswith("`TH16`")]
    assert players == [row("Alpha", "1 \\| box"), row("Bravo", "2 \\| ring")]


async def test_a_base_deleted_while_its_round_goes_out_holds_nobody_up(db, monkeypatch):
    """A leader deletes Alpha's base while Bravo's message is being sent."""
    w = await world(db, monkeypatch)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    alphas = (await rows_by_tag(db, rid))["#P1"]["base_id"]

    async def dm_while_a_leader_deletes(*args, **kw):
        await bases.delete_base(db, alphas)
        return await w.dms(*args, **kw)

    monkeypatch.setattr(rounds, "send_dm", dm_while_a_leader_deletes)
    await rounds.send_round(w.bot, rid, by=7)
    assert len(w.dms.to(102)) == 1
    assert any("**Alpha** · " in (e.description or "") for e in embeds_sent(w.channel)[1:])


async def test_a_list_says_what_goes_into_the_clan_castle(db, monkeypatch):
    w = await world(db, monkeypatch)
    ring, _ = await add_bases(db, "Ring", "Moat")
    await bases.update_base(db, ring, cc_troops="2 Ice Golems,\n*1* witch")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    assert lines_of(w.channel.sent[-1]) == [
        "📨 Round **1** bases are out · by <@7>",
        f"⚠️ **2 players aren't linked to Discord**, {NOT_LINKED}",
        row("Alpha", "Ring"),
        r"-# 🏰 2 Ice Golems, \*1\* witch",
        row("Bravo", "Moat"),
        SET_BY,
        LINK_HINT,
    ]


async def test_one_player_nobody_can_message(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=None)
    assert lines_of(w.channel.sent[-1])[1:] == [
        "⚠️ **1 player isn't linked to Discord**, so I can't message them. "
        "Their base (tap it to open it in the game):",
        row("Bravo", "Moat"),
        SET_BY,
        LINK_HINT,
    ]


async def test_a_long_list_takes_several_posts_and_keeps_each_player_together(db, monkeypatch):
    w = await world(db, monkeypatch)
    lineup = [(f"#P{n}", f"Player {n:02}", 16) for n in range(1, 31)]
    for base_id in await add_bases(db, *(f"Base {n:02}" for n in range(1, 31))):
        await bases.update_base(db, base_id, cc_troops=f"{base_id:03} " + "ice golem " * 19)
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, lineup)), by=None)
    first, *more = pages = [lines_of(post) for post in w.channel.sent[1:]]
    assert len(pages) > 1 and all(len("\n".join(page)) <= 4096 for page in pages)
    assert first[0].startswith("📨") and first[1].startswith("⚠️ **30 players")
    assert not any(line.startswith(("📨", "⚠️")) for page in more for line in page)
    assert pages[-1][-2:] == [SET_BY, LINK_HINT] and sum(page.count(SET_BY) for page in pages) == 1
    around = ("📨", "⚠️", SET_BY, LINK_HINT)
    listed = [line for page in pages for line in page if not line.startswith(around)]
    assert listed[::2] == [row(f"Player {n:02}", f"Base {n:02}") for n in range(1, 31)]
    for page in pages:  # the troops are below their player, not on the next post
        rows = [line for line in page if not line.startswith(around)]
        assert [line.startswith("-# 🏰") for line in rows] == [False, True] * (len(rows) // 2)


async def test_a_full_list_leaves_room_for_the_lines_below_it(db, monkeypatch):
    """Below it stand the lock time, that it's close, and what to do about a missing and a wrong link."""
    w = await world(db, monkeypatch, outsiders={101})
    await db.link_player("#P1", 101)
    monkeypatch.setattr(rounds, "_now", lambda: LOCKS - timedelta(minutes=10))
    lineup = [(f"#P{n}", f"Player {n:02}", 16) for n in range(1, 21)]
    for base_id in await add_bases(db, *(f"Base {n:02}" for n in range(1, 21))):
        await bases.update_base(db, base_id, cc_troops="x" * 74)  # they'd just fit without those lines
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, lineup)), by=7)
    first, last = (kw["embed"].description for _, kw in w.channel.sent[1:])
    assert "Under 30 minutes left" in last and last.endswith("take it back with `/verify`.")
    assert max(len(first), len(last)) <= 4096


async def test_whoever_is_only_on_the_list_gets_no_reminder(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=None)
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    assert [c.user_id for c in w.dms.calls] == [101] and len(w.channel.sent) == posts


async def test_a_base_without_a_copy_link_keeps_its_card(db, monkeypatch):
    """There'd be nothing to tap in the list: they need the picture."""
    w = await world(db, monkeypatch)
    ring = await bases.add_base(db, 1, "Ring", 16, added_by=7)
    await add_image(db, ring)
    await add_bases(db, "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.sent, report.unlinked) == (2, ["Alpha"])
    _, (content, card), post = w.channel.sent
    assert content == "**Alpha**, here's your base for CWL round 1 (not linked to Discord)."
    assert card["embed"].title == "Ring" and card["file"].filename == "base.png"
    assert lines_of(post) == [
        "📨 Round **1** bases are out · by <@7>",
        "⚠️ **2 players aren't linked to Discord**, so I can't message them. Their bases (tap one to open it "
        "in the game; 1 more is above):",
        row("Bravo", "Moat"),
        SET_BY,
        LINK_HINT,
    ]
    stored = await rows_by_tag(db, rid)
    assert (stored["#P1"]["delivered_via"], stored["#P2"]["delivered_via"]) == ("channel", "list")


async def test_everybody_nobody_can_message_is_counted_once(db, monkeypatch):
    """Bravo isn't linked and Charlie is linked to an outsider: their bases have no copy link. Those of
    Delta and Echo have one."""
    w = await world(db, monkeypatch, outsiders={103})
    await db.link_player("#P1", 101)
    await db.link_player("#P3", 103)
    names = ("Alpha", "Bravo", "Charlie", "Delta", "Echo")
    for n, name in enumerate(names):
        await bases.add_base(db, 1, f"Base {name}", 16, added_by=7, link=None if 0 < n < 3 else LINK)
    lineup = [(f"#P{n}", name, 16) for n, name in enumerate(names, 1)]
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, lineup)), by=7)
    assert [content for content, _ in w.channel.sent] == [
        None,
        "**Bravo**, here's your base for CWL round 1 (not linked to Discord).",
        "**Charlie**, here's your base for CWL round 1 (the linked Discord user isn't in this server).",
        None,
    ]
    assert lines_of(w.channel.sent[-1]) == [
        "📨 Round **1** bases sent to 1 player · by <@7>",
        "⚠️ **4 players aren't linked to anybody in this server**, so I can't message them. Their bases (tap "
        "one to open it in the game; 2 more are above):",
        row("Delta", "Base Delta"),
        row("Echo", "Base Echo"),
        SET_BY,
        f"{LINK_HINT} If a link is wrong, they can take it back with `/verify`.",
    ]


@pytest.mark.parametrize(
    ("outsiders", "line"),
    [
        ((), "Not linked to Discord: Bravo. Tell them their base, or ask them to link with `/link create`."),
        (
            {102},
            "Linked to someone who isn't in this server, so not sent to them: Bravo. Tell them their base; "
            "if the link is wrong, they can take it back with `/verify`.",
        ),
    ],
)
async def test_the_summary_names_whoever_only_got_a_card(db, monkeypatch, outsiders, line):
    """No base has a copy link, so there's no list."""
    w = await world(db, monkeypatch, outsiders=outsiders)
    await db.link_player("#P1", 101)
    for user_id in outsiders:
        await db.link_player("#P2", user_id)
    for name in ("Ring", "Moat"):
        await bases.add_base(db, 1, name, 16, added_by=7)
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    assert [c.user_id for c in w.dms.calls] == [101]
    assert lines_of(w.channel.sent[-1]) == [
        "📨 Round **1** bases sent to 2 players · by <@7>",
        f"⚠️ {line}",
    ]


async def test_a_card_the_channel_refuses_isnt_said_to_be_there(db, monkeypatch):
    """The bot can't attach files: Alpha's base, which has no copy link, stays to send."""
    w = await world(db, monkeypatch, channel=NoFilesChannel(CHANNEL))
    await add_image(db, await bases.add_base(db, 1, "Ring", 16, added_by=7))
    await add_bases(db, "Moat")
    report = await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    assert (report.sent, report.unlinked, report.undelivered) == (1, [], ["Alpha"])
    head, still, about, bravo, *_ = lines_of(w.channel.sent[-1])
    assert head == "📨 Round **1** bases are out · by <@7>"
    assert still.startswith("⚠️ Still to send (no DM and no post here): Alpha. ")
    assert about.startswith("⚠️ **1 player isn't linked to Discord**") and bravo == row("Bravo", "Moat")


@pytest.mark.parametrize("outsiders", [(), {101}])
async def test_whoever_nobody_can_message_gets_no_reminder_of_their_card(db, monkeypatch, outsiders):
    """The channel has their card already, and nobody would be pinged."""
    w = await world(db, monkeypatch, outsiders=outsiders)
    for user_id in outsiders:
        await db.link_player("#P1", user_id)
    await bases.add_base(db, 1, "Ring", 16, added_by=7)
    rid = await rounds.prepare_round(w.bot, event(1, LINEUP[:1]))
    await rounds.send_round(w.bot, rid, by=7)
    posts = len(w.channel.sent)
    for hours in (4, 1):
        await rounds.tick(w.bot, LOCKS - timedelta(hours=hours))
    assert w.dms.calls == [] and len(w.channel.sent) == posts


async def test_the_panel_shows_who_nobody_can_message(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    lines = w.channel.messages[5000].edits[-1]["embed"].description.split("\n")
    assert "2 players · 1 sent · 1 not linked to Discord" in lines
    assert next(line for line in lines if line.endswith("Alpha")).split()[1] == "📨"
    assert next(line for line in lines if line.endswith("Bravo")).split()[1] == "🔗"
    assert lines[-1] == "-# 📨 sent · 🔗 not linked to Discord"


async def test_a_list_the_channel_refuses_leaves_the_bases_to_send(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    w.bot.channels.clear()  # the channel can't be reached any more
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.sent, report.undelivered) == (1, ["Bravo"])
    bravo = (await rows_by_tag(db, rid))["#P2"]
    assert (bravo["status"], bravo["sent_at"], bravo["delivered_via"]) == ("draft", None, None)
    w.bot.channels[CHANNEL] = w.channel
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.sent, report.undelivered) == (1, [])
    assert row("Bravo", "Moat") in lines_of(w.channel.sent[-1])


# Anyone can link an account nobody has linked yet, so a link says nothing about who gets to see
# the clan's bases: 102 linked Bravo's account and isn't in the server.


async def test_a_base_isnt_sent_to_someone_outside_the_server(db, monkeypatch):
    w = await world(db, monkeypatch, outsiders={102})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    report = await rounds.send_round(w.bot, rid, by=None)
    assert [c.user_id for c in w.dms.calls] == [101]
    assert not any("102" in f"{content} {kw['embed'].description}" for content, kw in w.channel.sent)
    assert report.sent == 2
    assert (await rows_by_tag(db, rid))["#P2"]["delivered_via"] == "list"


async def test_the_summary_names_who_is_linked_to_an_outsider(db, monkeypatch):
    w = await world(db, monkeypatch, outsiders={102})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=None)
    assert lines_of(w.channel.sent[-1])[1:] == [
        "⚠️ **1 player isn't linked to anybody in this server**, so I can't message them. "
        "Their base (tap it to open it in the game):",
        row("Bravo", "Moat") + " (linked to somebody who isn't in this server)",
        SET_BY,
        "-# If the link is wrong, they can take it back with `/verify`.",
    ]


async def test_a_list_with_and_without_a_wrong_link(db, monkeypatch):
    w = await world(db, monkeypatch, outsiders={102})
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=None)
    assert lines_of(w.channel.sent[-1])[1:] == [
        f"⚠️ **2 players aren't linked to anybody in this server**, {NOT_LINKED}",
        row("Alpha", "Ring"),
        row("Bravo", "Moat") + " (linked to somebody who isn't in this server)",
        SET_BY,
        f"{LINK_HINT} If a link is wrong, they can take it back with `/verify`.",
    ]


async def test_a_verified_player_outside_the_server_gets_their_base(db, monkeypatch):
    """They proved the account is theirs, and may not be on the clan's Discord at all."""
    w = await world(db, monkeypatch, outsiders={102})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102, verified=True)
    await add_bases(db, "Ring", "Moat")
    report = await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=None)
    assert [c.user_id for c in w.dms.calls] == [101, 102]
    assert report.outsiders == []


@pytest.mark.parametrize(
    ("delivery", "closed", "dms", "reached"),
    [("channel", (), 0, False), ("both", (), 1, True), ("dm", {102}, 1, False)],
)
async def test_the_channel_doesnt_name_a_verified_player_outside_the_server(
    db, monkeypatch, delivery, closed, dms, reached
):
    """A mention would reach nobody there and only show who they are: they can get a direct message."""
    w = await world(db, monkeypatch, delivery=delivery, outsiders={102}, closed=closed)
    await db.link_player("#P2", 102, verified=True)
    await add_bases(db, "Ring")
    rid = await rounds.prepare_round(w.bot, event(1, LINEUP[1:]))
    await rounds.send_round(w.bot, rid, by=7)
    ((content, card),) = [(content, kw) for content, kw in w.channel.sent if content]
    assert content == (
        "**Bravo**, here's your base for CWL round 1 (the linked Discord user isn't in this server)."
    )
    assert "Base set ✅" not in card["embed"].description  # they don't see this button
    assert all("then press **Base set ✅**" in c.embed.description for c in w.dms.calls)
    summary = lines_of(w.channel.sent[-1])
    assert any(line.startswith("⚠️ Linked to someone who isn't in this server") for line in summary) != reached
    posts = len(w.channel.sent)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    assert [c.user_id for c in w.dms.calls] == [102] * 2 * dms  # their base, then the reminder
    assert len(w.channel.sent) == posts + (delivery != "dm")  # none that would ping nobody instead of a DM
    assert not any("102" in f"{content} {kw['embed'].description}" for content, kw in w.channel.sent)


@pytest.mark.parametrize(
    "error",
    [
        discord.DiscordServerError(NS(status=503, reason="Service Unavailable"), "x"),
        aiohttp.ClientConnectionError("dropped"),
    ],
    ids=["refused", "dropped"],
)
async def test_a_verified_player_gets_their_base_while_discord_cant_say_who_is_there(db, monkeypatch, error):
    """The bot's own list of the members isn't complete, and lacks them."""

    async def fetch(guild, uid):
        raise error

    monkeypatch.setattr(FakeGuild, "chunked", False)
    monkeypatch.setattr(FakeGuild, "fetch_member", fetch)
    w = await world(db, monkeypatch, delivery="both", outsiders={102})
    await db.link_player("#P2", 102, verified=True)
    await add_bases(db, "Ring")
    rid = await rounds.prepare_round(w.bot, event(1, LINEUP[1:]))
    await rounds.send_round(w.bot, rid, by=None)
    assert [c.user_id for c in w.dms.calls] == [102]
    assert [content for content, _ in w.channel.sent if content] == [
        "<@102> here's your base for CWL round 1."
    ]


async def test_a_message_held_up_for_somebody_outside_the_server_is_sent_later(db, monkeypatch):
    """The channel gets their base with it: a post there alone would reach nobody. Alpha is in the server
    and gets a mention there at once."""

    async def trouble(*args, **kw):
        raise Undelivered()

    w = await world(db, monkeypatch, delivery="both", outsiders={102})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102, verified=True)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    monkeypatch.setattr(rounds, "send_dm", trouble)
    report = await rounds.send_round(w.bot, rid, by=None)
    assert (report.sent, report.held_up) == (1, ["Bravo"])
    monkeypatch.setattr(rounds, "send_dm", w.dms)
    await rounds.tick(w.bot, NOW)
    assert [c.user_id for c in w.dms.calls] == [102]
    assert [content.split()[0] for content, _ in w.channel.sent if content] == ["<@101>", "**Bravo**,"]
    assert {t: r["delivered_via"] for t, r in (await rows_by_tag(db, rid)).items()} == {
        "#P1": "channel",
        "#P2": "both",
    }


ONLY_POSTED = "**Bravo** now has **Moat**. I can't message them, so I posted it in the clan's channel."


@pytest.mark.parametrize(
    ("user", "answer"), [(None, ONLY_POSTED), (102, ONLY_POSTED), (103, "Sent **Moat** to **Bravo** in ")]
)
async def test_a_leader_reads_whether_the_channel_could_mention_the_player(db, monkeypatch, user, answer):
    """103 is in the server. This clan's bases go to the channel only."""
    w = await world(db, monkeypatch, delivery="channel", outsiders={102})
    if user:
        await db.link_player("#P2", user, verified=True)
    _, moat = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1, LINEUP[1:]))
    await rounds.send_round(w.bot, rid, by=7)
    bravo = (await rows_by_tag(db, rid))["#P2"]
    change = await rounds.change_base(w.bot, rid, bravo["id"], moat)
    assert views.change_embed(change).description.startswith(f"✅ {answer}")


async def test_a_changed_base_isnt_sent_outside_the_server(db, monkeypatch):
    w = await world(db, monkeypatch, outsiders={102})
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await rounds.send_round(w.bot, rid, by=7)
    (newer,) = await add_bases(db, "Newer")
    bravo = (await rows_by_tag(db, rid))["#P2"]
    posts = len(w.channel.sent)
    change = await rounds.change_base(w.bot, rid, bravo["id"], newer)
    assert (change.outcome, change.via) == ("sent", "list")
    assert w.dms.calls == []
    (post,) = w.channel.sent[posts:]
    assert lines_of(post) == [
        f"🔁 New base for round **1**: {row('Bravo', 'Newer')} (linked to somebody who isn't in this server)",
        SET_BY,
    ]


async def test_a_changed_base_is_one_line_for_a_player_nobody_can_message(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await rounds.send_round(w.bot, rid, by=7)
    (newer,) = await add_bases(db, "Newer")
    posts = len(w.channel.sent)
    alpha = (await rows_by_tag(db, rid))["#P1"]
    change = await rounds.change_base(w.bot, rid, alpha["id"], newer)
    assert (change.outcome, change.via) == ("sent", "list")
    (post,) = w.channel.sent[posts:]
    assert lines_of(post) == [f"🔁 New base for round **1**: {row('Alpha', 'Newer')}", SET_BY]
    alpha = (await rows_by_tag(db, rid))["#P1"]
    assert (alpha["base_id"], alpha["status"], alpha["delivered_via"]) == (newer, "sent", "list")


async def test_a_changed_base_the_channel_refuses_is_still_to_send(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await rounds.send_round(w.bot, rid, by=7)
    (newer,) = await add_bases(db, "Newer")
    w.bot.channels.clear()
    alpha = (await rows_by_tag(db, rid))["#P1"]
    change = await rounds.change_base(w.bot, rid, alpha["id"], newer)
    assert (change.outcome, change.via) == ("undelivered", None)
    alpha = (await rows_by_tag(db, rid))["#P1"]
    assert (alpha["base_id"], alpha["status"], alpha["delivered_via"]) == (newer, "draft", None)


async def test_undelivered_base_stays_draft_when_nothing_reaches_the_player(db, monkeypatch):
    """A closed DM and no channel to fall back on: the base reached nobody, so it isn't sent,
    isn't the player's base for later rounds, and is reported."""
    w = await world(db, monkeypatch, closed={101})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    w.bot.channels.clear()  # the channel can't be reached any more
    report = await rounds.send_round(w.bot, rid, by=None)
    assert (report.sent, report.dm_failed, report.unlinked, report.undelivered) == (1, [], [], ["Alpha"])
    rows = await rows_by_tag(db, rid)
    alpha = rows["#P1"]
    assert (alpha["status"], alpha["sent_at"], alpha["delivered_via"]) == ("draft", None, None)
    assert (rows["#P2"]["status"], rows["#P2"]["delivered_via"]) == ("sent", "dm")
    held = await cwl_bases.assigned_this_season(db, 1, "#C", SEASON, before_round=2)
    assert held == {rows["#P2"]["base_id"]}


async def test_summary_names_players_whose_channel_post_failed(db, monkeypatch):
    """The bot can post in the channel but not attach files: the fallback posts fail, so the
    summary says who is still to send instead of claiming they were pinged."""
    w = await world(db, monkeypatch, closed={101, 102}, channel=NoFilesChannel(CHANNEL))
    for tag, user in (("#P1", 101), ("#P2", 102), ("#P3", 103)):
        await db.link_player(tag, user)
    for base_id in await add_bases(db, "Ring", "Moat", "Spiral"):
        await add_image(db, base_id)
    lineup = (("#P1", "Alpha", 16), ("#P2", "Bravo", 16), ("#P3", "Charlie", 16))
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.sent, report.dm_failed, report.undelivered) == (1, [], ["Alpha", "Bravo"])
    rows = await rows_by_tag(db, rid)
    assert [rows[t]["status"] for t in ("#P1", "#P2", "#P3")] == ["draft", "draft", "sent"]
    summary = embeds_sent(w.channel)[-1].description
    assert "pinged here instead" not in summary
    still = next(line for line in summary.splitlines() if "Still to send" in line)
    assert "Alpha" in still and "Bravo" in still


@pytest.mark.parametrize(
    ("undelivered", "held_up", "count"),
    [(["Alpha"], [], "1 base"), (["Alpha", "Bravo"], [], "2 bases"), (["Alpha"], ["Bravo"], "2 bases")],
)
def test_the_summary_counts_the_bases_that_reached_nobody(undelivered, held_up, count):
    report = rounds.SendReport(undelivered=undelivered, held_up=held_up)
    head = rounds.send_summary({"round_no": 3}, report, by=7).split("\n")[0]
    assert head == f"⚠️ Round **3**: {count} couldn't be sent · by <@7>"


@pytest.mark.parametrize(("delivery", "dm_count", "via"), [("channel", 0, "channel"), ("both", 2, "both")])
async def test_delivery_channel_and_both(db, monkeypatch, delivery, dm_count, via):
    w = await world(db, monkeypatch, delivery=delivery)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    report = await rounds.send_round(w.bot, rid, by=None)
    assert (report.sent, report.dm_failed, report.unlinked) == (2, [], [])
    assert len(w.dms.calls) == dm_count
    for uid in (101, 102):
        posts = [kw for content, kw in w.channel.sent if content and f"<@{uid}>" in content]
        assert len(posts) == 1
        assert "Base set ✅" in labels(posts[0]["view"])
    assert {r["delivered_via"] for r in (await rows_by_tag(db, rid)).values()} == {via}
    assert "automatically" in embeds_sent(w.channel)[-1].description


async def test_send_round_attaches_the_stored_screenshot(db, monkeypatch):
    w = await world(db, monkeypatch, delivery="both")
    await db.link_player("#P1", 101)
    (ring,) = await add_bases(db, "Ring")
    await db.execute(
        "INSERT INTO base_images (base_id, filename, data) VALUES (?, 'base.png', ?)", (ring, b"png")
    )
    rid = await rounds.prepare_round(w.bot, event(1, [("#P1", "Alpha", 16)]))
    await rounds.send_round(w.bot, rid, by=7)
    dm = w.dms.calls[0]
    assert dm.file.filename == "base.png" and dm.embed.image.url == "attachment://base.png"
    post = next(kw for content, kw in w.channel.sent if content and "<@101>" in content)
    assert post["file"] is not dm.file  # each message gets its own copy of the file


# ------------------------------------------------------------------ 3-star swaps


async def test_three_star_swaps_next_round_immediately(db, monkeypatch):
    """Round 2 is drafted (a swap round, gated on 3-stars) when Alpha's round-1 base is 3-starred:
    their round-2 row gets a fresh base in place and it's DMed at once, warning that under 30
    minutes are left. Another 3-star on the same base swaps nothing more."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    ring, moat, spiral, box, wall, _ = await add_bases(db, "Ring", "Moat", "Spiral", "Box", "Wall", "Tower")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    # Round 1's battle starts and round 2's preparation is seen.
    await rounds.record_round_usage(w.bot, war(1))
    r2 = await rounds.prepare_round(w.bot, event(2, (*LINEUP, ("#P3", "Charlie", 16))))
    before = await rows_by_tag(db, r2)
    assert {t: (r["status"], r["base_id"]) for t, r in before.items()} == {
        "#P1": ("kept", ring),
        "#P2": ("kept", moat),
        "#P3": ("draft", spiral),
    }
    await bases.record_usage(db, box, SEASON, 1, "#P9", clan_tag="#C")  # used this season
    w.dms.calls.clear()
    now = LOCKS - timedelta(minutes=10)
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), now) is True
    assert (await rows_by_tag(db, r1))["#P1"]["three_starred"] == 1
    after = await rows_by_tag(db, r2)
    alpha = after["#P1"]
    assert alpha["id"] == before["#P1"]["id"]  # the same row, updated in place
    # Not their own base, nor one held or drafted in round 2, nor one used this season.
    assert (alpha["base_id"], alpha["reason"], alpha["status"], alpha["delivered_via"]) == (
        wall,
        "three_star",
        "sent",
        "dm",
    )
    assert alpha["sent_at"] is not None
    assert plain(after) | {"#P1": None} == plain(before) | {"#P1": None}  # nobody else changed
    (dm,) = w.dms.calls
    assert dm.user_id == 101 and dm.embed.title == "Wall"
    assert "CWL round 2" in dm.embed.description and "3-starred" in dm.embed.description
    assert "Under 30 minutes left" in dm.embed.description
    assert labels(dm.view) == ["Copy base", "Base set ✅"]
    panel = w.channel.messages[(await cwl_bases.get_round(db, r2))["panel_message_id"]]
    assert "Wall" in panel.edits[-1]["embed"].description
    # A second 3-star on the same round-1 base: Alpha already has a fresh base for round 2 (Tower
    # is still fresh, but isn't taken).
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1", attacker="#E2"), now) is False
    assert len(w.dms.calls) == 1 and (await rows_by_tag(db, r2))["#P1"]["base_id"] == wall


async def test_three_star_swap_isnt_sent_outside_the_server(db, monkeypatch):
    w = await world(db, monkeypatch, outsiders={101}, only_three_starred=True)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat", "Spiral")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1)), by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    posts = len(w.channel.sent)
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is True
    assert w.dms.calls == []
    (post,) = w.channel.sent[posts:]
    outsider = "(linked to somebody who isn't in this server)"
    assert lines_of(post) == [f"🔁 New base for round **2**: {row('Alpha', 'Spiral')} {outsider}", SET_BY]
    alpha = (await rows_by_tag(db, r2))["#P1"]
    assert (alpha["status"], alpha["delivered_via"]) == ("sent", "list")


async def test_a_late_swap_for_a_player_nobody_can_message_says_to_hurry(db, monkeypatch):
    w = await world(db, monkeypatch, only_three_starred=True)
    await add_bases(db, "Ring", "Moat", "Spiral")
    await next_round(w, 1)
    await rounds.prepare_round(w.bot, event(2))
    await rounds.on_three_star(w.bot, war(1), attack("#P1"), LOCKS - timedelta(minutes=10))
    assert lines_of(w.channel.sent[-1])[1:] == [SET_BY, "⚠️ **Under 30 minutes left**: set it now."]


async def test_three_star_only_marks_when_next_round_not_swap_round(db, monkeypatch):
    """Round 2 isn't a swap round: the 3-star is only remembered, and round 3 (the next swap
    round) swaps the player at drafting."""
    w = await world(db, monkeypatch, only_three_starred=True, swap_every=2)  # swap rounds 3, 5, 7
    await db.link_player("#P1", 101)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is False
    assert (await rows_by_tag(db, r1))["#P1"]["three_starred"] == 1
    assert plain(await rows_by_tag(db, r2)) == before
    assert {r["status"] for r in before.values()} == {"kept"}
    assert w.dms.calls == []
    rows = await rows_by_tag(db, await rounds.prepare_round(w.bot, event(3)))
    assert (rows["#P1"]["reason"], rows["#P1"]["status"], rows["#P1"]["base_id"]) == (
        "three_star",
        "draft",
        spiral,
    )
    assert (rows["#P2"]["reason"], rows["#P2"]["base_id"]) == ("kept", moat)


async def test_three_star_after_lock_sends_nothing(db, monkeypatch):
    """Round 2 has locked: nothing is sent and its rows stay as they are; the 3-star is still
    remembered for a later swap round."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    for now in (LOCKS, LOCKS + timedelta(hours=1)):
        assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), now) is False
    assert (await rows_by_tag(db, r1))["#P1"]["three_starred"] == 1
    assert plain(await rows_by_tag(db, r2)) == before
    assert w.dms.calls == [] and len(w.channel.sent) == posts


async def test_three_star_before_next_round_seen_applies_at_draft(db, monkeypatch):
    """Round 2's preparation hasn't been seen yet: the 3-star is remembered and round 2's
    drafting swaps the player."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    w.dms.calls.clear()
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is False
    assert (await rows_by_tag(db, r1))["#P1"]["three_starred"] == 1
    assert await cwl_bases.round_for(db, 1, "#C", SEASON, 2) is None
    assert w.dms.calls == []
    rows = await rows_by_tag(db, await rounds.prepare_round(w.bot, event(2)))
    assert (rows["#P1"]["reason"], rows["#P1"]["status"], rows["#P1"]["base_id"]) == (
        "three_star",
        "draft",
        spiral,
    )
    assert (rows["#P2"]["reason"], rows["#P2"]["status"], rows["#P2"]["base_id"]) == ("kept", "kept", moat)


async def test_three_star_ignored_when_gate_off(db, monkeypatch):
    w = await world(db, monkeypatch)  # "only if 3-starred" is off: round 2 swaps by schedule
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat", "Spiral", "Box")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is False
    assert (await rows_by_tag(db, r1))["#P1"]["three_starred"] == 0
    assert plain(await rows_by_tag(db, r2)) == before
    assert w.dms.calls == []


@pytest.mark.parametrize(
    ("war_kw", "attack_kw"),
    [
        ({}, {"stars": 2}),  # not a 3-star
        ({}, {"defender": "#E1", "attacker": "#P2"}),  # our player attacked: the defender isn't ours
        ({"war_type": "random"}, {}),  # not a CWL war
        ({"clan": "#OFF"}, {}),  # a clan nobody turned on
    ],
)
async def test_three_star_ignores_other_attacks(db, monkeypatch, war_kw, attack_kw):
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    a = attack(attack_kw.pop("defender", "#P1"), **attack_kw)
    assert await rounds.on_three_star(w.bot, war(1, **war_kw), a, NOW) is False
    assert {r["three_starred"] for r in (await rows_by_tag(db, r1)).values()} == {0}
    assert plain(await rows_by_tag(db, r2)) == before
    assert w.dms.calls == []


async def test_three_star_swap_that_reaches_nobody_stays_draft(db, monkeypatch):
    """The swap's DM fails and its channel post can't attach the screenshot: the new base stays
    a draft for leaders to send again, and the channel is told."""
    w = await world(db, monkeypatch, only_three_starred=True, channel=NoFilesChannel(CHANNEL))
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    for base_id in (ring, moat, spiral):
        await add_image(db, base_id)
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    w.dms.closed.add(101)  # Alpha has closed their DMs since
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is True
    alpha = (await rows_by_tag(db, r2))["#P1"]
    assert (alpha["base_id"], alpha["reason"], alpha["status"]) == (spiral, "three_star", "draft")
    assert (alpha["sent_at"], alpha["delivered_via"]) == (None, None)
    still = next(
        line for line in embeds_sent(w.channel)[-1].description.splitlines() if "Still to send" in line
    )
    assert "Alpha" in still
    assert await cwl_bases.assigned_this_season(db, 1, "#C", SEASON, before_round=3) == {ring, moat}


async def test_three_star_swap_checks_the_clock_after_waiting_for_its_turn(db, monkeypatch):
    """The 3-star's time was before the lock, but by the time the swap gets its turn (after other
    sends for the round) round 2 has locked: nothing is sent and the row stays kept."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    monkeypatch.setattr(rounds, "_now", lambda: LOCKS + timedelta(seconds=1))
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), LOCKS - timedelta(minutes=5)) is False
    assert (await rows_by_tag(db, r1))["#P1"]["three_starred"] == 1
    assert plain(await rows_by_tag(db, r2)) == before
    assert before["#P1"]["status"] == "kept"
    assert w.dms.calls == [] and len(w.channel.sent) == posts


async def test_three_star_with_no_fresh_base_left_says_so_once(db, monkeypatch):
    """The 3-star swap finds no fresh base: it's paused (Alpha keeps their base) and the channel
    is told once, not for every clanmate of that Town Hall; once a base is added, Re-pick gives it to
    them as their 3-star swap."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    ring, _ = await add_bases(db, "Ring", "Moat")  # nothing spare for TH16
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is False
    after = plain(await rows_by_tag(db, r2))
    assert after["#P1"] == {**before["#P1"], "reason": "paused"}  # still kept, with their base
    assert (after["#P1"]["status"], after["#P1"]["base_id"]) == ("kept", ring)
    assert after["#P2"] == before["#P2"] and w.dms.calls == []
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    said = [out_of("**TH16**, so 1 player keeps the base they have", 2, panel)]
    assert notices(w.channel) == said
    # Another 3-star on the same base: not said twice.
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1", attacker="#E2"), NOW) is False
    assert notices(w.channel) == said
    assert await rounds.on_three_star(w.bot, war(1), attack("#P2"), NOW) is False  # nor for a clanmate
    assert (await rows_by_tag(db, r2))["#P2"]["reason"] == "paused"  # the panel shows it
    assert notices(w.channel) == said
    (spiral,) = await add_bases(db, "Spiral")
    report = await rounds.repick_round(w.bot, r2)
    assert [(c.player, c.new) for c in report.changes] == [("Alpha", "Spiral")]
    alpha = (await rows_by_tag(db, r2))["#P1"]
    assert (alpha["base_id"], alpha["status"], alpha["reason"]) == (spiral, "draft", "three_star")


async def test_picking_again_never_gives_out_a_clanmates_last_base(db, monkeypatch):
    """Alpha has this round's new base; Bravo's was deleted before it went out. With nothing fresh
    left Bravo keeps their own, also where bases may be used again: Ring was Alpha's until now."""
    w = await world(db, monkeypatch, reuse_when_out=True)
    *_, spiral, tower = await add_bases(db, "Ring", "Moat", "Spiral", "Tower")
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1)), by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    alpha, bravo = (await rows_by_tag(db, r2)).values()
    assert (alpha["base_id"], bravo["base_id"]) == (spiral, tower)
    await cwl_bases.update_assignment(db, alpha["id"], status="sent")
    await bases.delete_base(db, tower)
    report = await rounds.repick_round(w.bot, r2)
    assert [(c.player, c.new, c.kept) for c in report.changes] == [("Bravo", "Moat", True)]


async def test_three_star_swap_never_hands_out_other_kinds_of_layout(db, monkeypatch):
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await bases.add_base(db, 1, "Farm", 16, added_by=7, type="farming", link=LINK)  # the only spare
    r1 = await rounds.prepare_round(w.bot, event(1))
    assert "Farm" not in {r["base_id"] for r in (await rows_by_tag(db, r1)).values()}
    await rounds.send_round(w.bot, r1, by=7)
    r2 = await rounds.prepare_round(w.bot, event(2))
    before = plain(await rows_by_tag(db, r2))
    w.dms.calls.clear()
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW) is False
    after = plain(await rows_by_tag(db, r2))
    assert after == before | {"#P1": {**before["#P1"], "reason": "paused"}} and w.dms.calls == []
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    assert notices(w.channel) == [out_of("**TH16**, so 1 player keeps the base they have", 2, panel)]


async def test_each_town_hall_out_of_bases_after_a_three_star_is_said(db, monkeypatch):
    w = await world(db, monkeypatch, only_three_starred=True)
    lineup = (("#P1", "Alpha", 16), ("#P2", "Bravo", 15))
    await add_bases(db, "Ring")
    await add_bases(db, "Moat", th=15)
    await next_round(w, 1, lineup)
    r2 = await rounds.prepare_round(w.bot, event(2, lineup))
    for tag in ("#P1", "#P2"):
        await rounds.on_three_star(w.bot, war(1), attack(tag), NOW)
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    assert notices(w.channel) == [
        out_of(f"**TH{th}**, so 1 player keeps the base they have", 2, panel) for th in (16, 15)
    ]


async def test_a_notice_after_a_three_star_that_couldnt_be_posted_is_posted_later(db, monkeypatch):
    w = await world(db, monkeypatch, only_three_starred=True)
    await add_bases(db, "Ring", "Moat")
    await next_round(w, 1)
    r2 = await rounds.prepare_round(w.bot, event(2))
    w.bot.channels.clear()  # the channel can't be reached
    for tag in ("#P1", "#P2"):
        assert await rounds.on_three_star(w.bot, war(1), attack(tag), NOW) is False
    w.bot.channels[CHANNEL] = w.channel
    await rounds.prepare_round(w.bot, event(2))  # announced again
    panel = (await cwl_bases.get_round(db, r2))["panel_message_id"]
    assert notices(w.channel) == [out_of("**TH16**, so 2 players keep the base they have", 2, panel)]


# ------------------------------------------------------------------ recording use


async def test_usage_recorded_after_the_clan_is_turned_off(db, monkeypatch):
    """Turned off between sending and battle start: the bases were still handed out, so the
    round's usage is recorded in the server that drafted it."""
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    ring, moat = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, rid, by=7)
    settings = await cwl_bases.get_settings(db, 1, "#C")
    await cwl_bases.save_settings(db, 1, "#C", replace(settings, enabled=False), by=7)
    assert await cwl_bases.enabled_guild_for(db, "#C") is None
    assert await rounds.record_round_usage(w.bot, war(1)) == 2
    rows = await db.fetchall("SELECT base_id, player_tag, clan_tag FROM base_usages ORDER BY player_tag")
    assert [tuple(r) for r in rows] == [(ring, "#P1", "#C"), (moat, "#P2", "#C")]
    assert await rounds.record_round_usage(w.bot, war(1)) == 0


async def test_usage_waits_for_a_swap_in_progress(db, monkeypatch):
    """Round 2's battle starts while a 3-star swap's DM is going out: its usage is recorded once
    the swap is done, with the new base, rather than skipping the player half-way through."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=7)
    await rounds.record_round_usage(w.bot, war(1))
    await rounds.prepare_round(w.bot, event(2))
    started, go = asyncio.Event(), asyncio.Event()

    async def slow_dm(bot, user_id, **kw):
        started.set()
        await go.wait()
        return await w.dms(bot, user_id, **kw)

    monkeypatch.setattr(rounds, "send_dm", slow_dm)
    swap = asyncio.create_task(rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW))
    await started.wait()
    record = asyncio.create_task(rounds.record_round_usage(w.bot, war(2)))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not record.done()
    go.set()
    assert await swap is True
    assert await record == 2
    rows = await db.fetchall("SELECT player_tag, base_id FROM base_usages WHERE war_round = 2")
    assert {r["player_tag"]: r["base_id"] for r in rows} == {"#P1": spiral, "#P2": moat}


async def test_usage_recorded_once_at_battle_start_including_kept(db, monkeypatch):
    w = await world(db, monkeypatch)
    a, b, c, d, e = await add_bases(db, "A", "B", "C", "D", "E")
    rid = (await cwl_bases.get_or_create_round(db, 1, "#C", SEASON, 2, "#W2", LOCKS.isoformat()))["id"]
    for tag, base_id, status in (
        ("#P1", a, "sent"),
        ("#P2", b, "set"),
        ("#P3", c, "kept"),
        ("#P4", d, "draft"),  # never reached the player
        ("#P5", e, "withdrawn"),
    ):
        await cwl_bases.save_assignment(db, rid, tag, base_id=base_id, reason="schedule", status=status)
    assert await rounds.record_round_usage(w.bot, war(2, state="preparation")) == 0  # not started yet
    assert await rounds.record_round_usage(w.bot, war(2)) == 3
    rows = await db.fetchall(
        "SELECT base_id, season_id, war_round, player_tag, clan_tag FROM base_usages ORDER BY player_tag"
    )
    assert [tuple(r) for r in rows] == [
        (a, SEASON, 2, "#P1", "#C"),
        (b, SEASON, 2, "#P2", "#C"),
        (c, SEASON, 2, "#P3", "#C"),
    ]
    assert (await cwl_bases.get_round(db, rid))["recorded_at"] is not None
    # Seen again (the next poll, or after a restart): nothing is recorded twice.
    assert await rounds.record_round_usage(w.bot, war(2)) == 0
    assert await db.fetchval("SELECT COUNT(*) FROM base_usages") == 3
    assert await bases.used_this_season(db, 1, "#C", SEASON) == {a, b, c}


async def test_battle_start_locks_the_round_and_greys_out_its_panel(db, monkeypatch):
    """Recording a round's use at its battle start redraws its panel with only Settings working,
    and a recorded round counts as locked even before the clock reaches its stored lock time."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())  # locks in 20 hours
    assert not rounds.is_locked(await cwl_bases.get_round(db, rid))
    await rounds.record_round_usage(w.bot, war(1))
    rnd = await cwl_bases.get_round(db, rid)
    assert rnd["recorded_at"] is not None and rounds.is_locked(rnd)
    (edit,) = w.channel.messages[rnd["panel_message_id"]].edits
    disabled = {i.action: i.item.disabled for i in edit["view"].children if isinstance(i, views.RoundButton)}
    assert disabled == {"change": True, "repick": True, "send": True, "settings": False}
    with pytest.raises(ResolveError, match="Round 1's bases locked"):
        await rounds.repick_round(w.bot, rid)
    assert (await rounds.send_round(w.bot, rid, by=7)).locked
    await rounds.record_round_usage(w.bot, war(1))  # seen again: recorded once, redrawn once
    assert len(w.channel.messages[rnd["panel_message_id"]].edits) == 1


async def test_unknown_rows_record_nothing(db, monkeypatch):
    """Turned on mid-season: everyone's base is unknown, so there's nothing to record. Neither is
    there for a round the feature never drafted, or a clan it never ran for."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(3))
    assert {r["reason"] for r in (await rows_by_tag(db, rid)).values()} == {"unknown"}
    assert await rounds.record_round_usage(w.bot, war(3)) == 0
    assert (await cwl_bases.get_round(db, rid))["recorded_at"] is not None
    assert await rounds.record_round_usage(w.bot, war(4)) == 0
    assert await rounds.record_round_usage(w.bot, war(3, clan="#OFF")) == 0
    assert await db.fetchval("SELECT COUNT(*) FROM base_usages") == 0


# ------------------------------------------------------------------ auto-send and reminders


async def due_time(db, round_id, minutes=180):
    """When the round sends by itself: its stored preparation time plus the delay."""
    rnd = await cwl_bases.get_round(db, round_id)
    return views.parse_time(rnd["prepared_at"]) + timedelta(minutes=minutes)


def summaries(channel):
    """The round summaries posted (sent, or couldn't be sent)."""
    texts = [e.description or "" for e in embeds_sent(channel)]
    heads = (" bases sent to ", " bases are out", " couldn't be sent")
    return [t for t in texts if any(head in t for head in heads)]


async def test_auto_send_after_delay(db, monkeypatch):
    w = await world(db, monkeypatch, auto_send_after_minutes=120)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    due = await due_time(db, rid, 120)
    await rounds.tick(w.bot, due - timedelta(minutes=1))
    assert w.dms.calls == [] and (await cwl_bases.get_round(db, rid))["sent_at"] is None
    await rounds.tick(w.bot, due)
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]
    assert {r["status"] for r in (await rows_by_tag(db, rid)).values()} == {"sent"}
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is not None
    (summary,) = summaries(w.channel)
    assert "automatically" in summary
    await rounds.tick(w.bot, due + timedelta(minutes=1))  # the next minute: nothing again
    assert len(w.dms.calls) == 2 and len(summaries(w.channel)) == 1


async def test_auto_send_comes_before_the_lock_when_drafted_late(db, monkeypatch):
    """Drafted 2 hours before the lock (turned on late in preparation, or its start was missed),
    with the default 3-hour delay: it sends by itself an hour before the lock, not never, and the
    panel says so."""
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    locks = NOW + timedelta(hours=2)
    rid = await rounds.prepare_round(w.bot, event(locks_at=locks))
    due = locks - timedelta(hours=1)
    assert f"Auto-send {ts(due, 'R')}" in w.channel.sent[0][1]["embed"].description
    await rounds.tick(w.bot, due - timedelta(minutes=1))
    assert w.dms.calls == [] and (await cwl_bases.get_round(db, rid))["sent_at"] is None
    await rounds.tick(w.bot, due)
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is not None
    assert "automatically" in summaries(w.channel)[0]


async def test_auto_send_on_the_next_tick_when_drafted_under_an_hour_before_the_lock(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    locks = NOW + timedelta(minutes=30)
    rid = await rounds.prepare_round(w.bot, event(locks_at=locks))
    prepared = views.parse_time((await cwl_bases.get_round(db, rid))["prepared_at"])
    assert f"Auto-send {ts(prepared, 'R')}" in w.channel.sent[0][1]["embed"].description
    await rounds.tick(w.bot, prepared + timedelta(minutes=1))
    assert [c.user_id for c in w.dms.calls] == [101]
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is not None


async def test_panel_says_a_turned_off_clan_wont_send_by_itself(db, monkeypatch):
    """Turned off, the round panel no longer promises to send by itself; turned on again, it does."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    settings = await cwl_bases.get_settings(db, 1, "#C")
    await cwl_bases.save_settings(db, 1, "#C", replace(settings, enabled=False), by=7)
    await rounds.refresh_clan_panels(w.bot, 1, "#C")  # as the settings view does after a change
    panel = w.channel.messages[(await cwl_bases.get_round(db, rid))["panel_message_id"]]
    text = panel.edits[-1]["embed"].description
    assert "CWL bases are off: no auto-send" in text and "unless a leader sends it sooner" not in text
    assert await rounds.enable_clan(w.bot, 1, "#C", by=7) is None
    assert "Auto-send <t:" in panel.edits[-1]["embed"].description


async def test_auto_send_off_waits_for_leader(db, monkeypatch):
    w = await world(db, monkeypatch, auto_send=False)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    for now in (await due_time(db, rid), LOCKS - timedelta(minutes=1)):
        await rounds.tick(w.bot, now)
    assert w.dms.calls == [] and (await cwl_bases.get_round(db, rid))["sent_at"] is None
    assert {r["status"] for r in (await rows_by_tag(db, rid)).values()} == {"draft"}
    report = await rounds.send_round(w.bot, rid, by=7)  # a leader sends it
    assert report.sent == 2 and len(w.dms.calls) == 2


async def test_auto_send_after_restart_sends_once(db, monkeypatch):
    """Drafted, then the bot restarted before the auto-send time: a fresh bot, with nothing in
    memory, sends from the stored times, once."""
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    due = await due_time(db, rid)
    rounds._locks.clear()  # a new process: no locks or state from before
    restarted = Bot(db, [w.channel])
    await rounds.tick(restarted, due + timedelta(hours=2))  # it was down past the auto-send time
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]
    await rounds.tick(restarted, due + timedelta(hours=2, minutes=1))
    await rounds.tick(Bot(db, [w.channel]), due + timedelta(hours=2, minutes=2))  # and restarted again
    assert len(w.dms.calls) == 2 and len(summaries(w.channel)) == 1


async def test_auto_send_and_a_leader_at_once_send_once(db, monkeypatch):
    """A leader presses Send as the auto-send time comes: the round goes out once, and the base
    that reached nobody (closed DMs, and the channel refuses its screenshot) isn't tried again by
    the auto-send waiting behind the leader's send."""
    w = await world(db, monkeypatch, closed={102}, channel=NoFilesChannel(CHANNEL))
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    for base_id in await add_bases(db, "Ring", "Moat"):
        await add_image(db, base_id)
    rid = await rounds.prepare_round(w.bot, event())
    await asyncio.gather(rounds.send_round(w.bot, rid, by=7), rounds.tick(w.bot, await due_time(db, rid)))
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]
    (summary,) = summaries(w.channel)
    assert "by <@7>" in summary and "Still to send" in summary
    assert (await rows_by_tag(db, rid))["#P2"]["status"] == "draft"


async def test_auto_send_skips_a_round_with_nothing_to_send(db, monkeypatch):
    """Everyone keeps their base (turned on mid-season): the round isn't marked sent, so its panel
    keeps saying there's nothing to send."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(3))
    await rounds.tick(w.bot, await due_time(db, rid))
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is None
    assert len(w.channel.sent) == 1 and w.channel.messages[5000].edits == []


async def test_no_auto_send_after_lock(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    posts = len(w.channel.sent)
    for now in (LOCKS, LOCKS + timedelta(hours=1)):
        await rounds.tick(w.bot, now)
    # Due before the lock, but the lock passed before its turn to send came.
    monkeypatch.setattr(rounds, "_now", lambda: LOCKS + timedelta(seconds=1))
    await rounds.tick(w.bot, LOCKS - timedelta(minutes=1))
    assert w.dms.calls == [] and len(w.channel.sent) == posts
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is None
    assert {r["status"] for r in (await rows_by_tag(db, rid)).values()} == {"draft"}


async def test_no_reminder_after_lock(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await rounds.send_round(w.bot, rid, by=7)
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    for now in (LOCKS, LOCKS + timedelta(hours=1)):
        await rounds.tick(w.bot, now)
    # Due before the lock, but the lock passed before its turn to send came.
    monkeypatch.setattr(rounds, "_now", lambda: LOCKS + timedelta(seconds=1))
    await rounds.tick(w.bot, LOCKS - timedelta(hours=1))
    assert w.dms.calls == [] and len(w.channel.sent) == posts
    assert {r["reminded_at"] for r in (await rows_by_tag(db, rid)).values()} == {None}


async def test_reminder_once_four_hours_before_lock(db, monkeypatch):
    w = await world(db, monkeypatch, closed={102})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)  # DMs closed: reminded in the channel, like their base
    await db.link_player("#P3", 103)  # has pressed Base set already
    await add_bases(db, "Ring", "Moat", "Spiral")
    rid = await rounds.prepare_round(w.bot, event(1, (*LINEUP, ("#P3", "Charlie", 16))))
    await rounds.send_round(w.bot, rid, by=7)
    rows = await rows_by_tag(db, rid)
    await cwl_bases.update_assignment(db, rows["#P3"]["id"], status="set", set_at=NOW.isoformat())
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4, minutes=1))
    assert w.dms.calls == [] and len(w.channel.sent) == posts
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]  # Bravo's DM was tried and failed
    dm = w.dms.to(101)[0]
    assert (
        "Reminder" in dm.embed.description
        and dm.embed.title == (await bases.get_base(db, rows["#P1"]["base_id"]))["name"]
    )
    assert f"<t:{int(LOCKS.timestamp())}:f>" in dm.embed.description
    alpha = rows["#P1"]
    assert f"cwlbase:set:{alpha['id']}:{alpha['base_id']}" in item_ids(dm.view)
    (content, kw) = w.channel.sent[posts]
    assert content == "<@102> I couldn't DM you, so here's a reminder to set your base for CWL round 1."
    assert "Reminder" in kw["embed"].description and "Base set ✅" in labels(kw["view"])
    after = await rows_by_tag(db, rid)
    assert after["#P1"]["reminded_at"] and after["#P2"]["reminded_at"]
    assert after["#P3"]["reminded_at"] is None
    assert {after[t]["status"] for t in ("#P1", "#P2")} == {"sent"}
    # At most one reminder per base.
    for now in (LOCKS - timedelta(hours=1), LOCKS - timedelta(minutes=1)):
        await rounds.tick(w.bot, now)
    assert len(w.dms.calls) == 2 and len(w.channel.sent) == posts + 1


async def test_a_reminder_isnt_sent_outside_the_server(db, monkeypatch):
    """The player left the server after they got their base."""
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring")
    rid = await rounds.prepare_round(w.bot, event(1, [("#P1", "Alpha", 16)]))
    await rounds.send_round(w.bot, rid, by=7)
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    w.bot.outsiders.add(101)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    assert w.dms.calls == [] and len(w.channel.sent) == posts


async def in_the_channel(db, monkeypatch, delivery):
    """A round sent with this delivery. Alpha and Bravo are linked, Charlie isn't, and Delta, who is
    too, has set his base. Returns the round and how much was posted by then."""
    w = await world(db, monkeypatch, delivery=delivery)
    for tag, user in (("#P1", 101), ("#P2", 102), ("#P4", 104)):
        await db.link_player(tag, user)
    await add_bases(db, "Ring", "Moat", "Spiral", "Tower")
    ring = await bases.get_base_by_name(db, 1, "Ring")
    await bases.update_base(db, ring["id"], cc_troops="2 Ice Golems")
    lineup = (*LINEUP, ("#P3", "Charlie", 16), ("#P4", "Delta", 16))
    w.rid = await rounds.prepare_round(w.bot, event(1, lineup))
    await rounds.send_round(w.bot, w.rid, by=7)
    delta = (await rows_by_tag(db, w.rid))["#P4"]
    await cwl_bases.update_assignment(db, delta["id"], status="set", set_at=NOW.isoformat())
    w.dms.calls.clear()
    return w, len(w.channel.sent)


REMINDER = [
    "⏱️ **Reminder**: these bases aren't marked as set yet.",
    row("Alpha", "Ring"),
    row("Bravo", "Moat"),
    row("Charlie", "Spiral"),
    f"{SET_IT.removesuffix('.')} on the post with your base.",
]


@pytest.mark.parametrize(("delivery", "by_dm"), [("channel", []), ("both", [101, 102])])
async def test_the_channel_gets_one_reminder_for_everybody(db, monkeypatch, delivery, by_dm):
    w, posts = await in_the_channel(db, monkeypatch, delivery)
    for now in (LOCKS - timedelta(hours=4), LOCKS - timedelta(hours=1)):
        await rounds.tick(w.bot, now)
    assert sorted(c.user_id for c in w.dms.calls) == by_dm
    assert all("Reminder" in c.embed.description for c in w.dms.calls)
    ((content, post),) = w.channel.sent[posts:]
    assert content == "<@101> <@102> here's a reminder to set your base for CWL round 1."
    assert post["embed"].description.split("\n") == REMINDER
    assert post.get("file") is None and post.get("view") is None
    reminded = {t for t, r in (await rows_by_tag(db, w.rid)).items() if r["reminded_at"]}
    assert reminded == {"#P1", "#P2", "#P3"}


async def test_a_dropped_connection_doesnt_cost_the_others_their_reminder(db, monkeypatch):
    """Discord is asked about Alpha, who has left and never proved that the account is theirs."""

    async def fetch(guild, uid):
        raise aiohttp.ClientConnectionError("dropped")

    w, posts = await in_the_channel(db, monkeypatch, "channel")
    w.bot.outsiders.add(101)
    monkeypatch.setattr(FakeGuild, "fetch_member", fetch)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    ((content, _),) = w.channel.sent[posts:]
    assert content == "<@102> here's a reminder to set your base for CWL round 1."


async def test_a_reminder_that_pings_nobody(db, monkeypatch):
    w = await world(db, monkeypatch, delivery="channel")
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    assert lines_of(w.channel.sent[-1])[:3] == [REMINDER[0], row("Alpha", "Ring"), row("Bravo", "Moat")]


async def test_a_reminder_for_a_big_lineup_takes_several_posts(db, monkeypatch):
    """Everybody is pinged once, in the post with their name."""
    w = await world(db, monkeypatch, delivery="channel")
    lineup = [(f"#P{n}", f"Player {n:02}", 16) for n in range(1, 31)]
    for n, (tag, *_) in enumerate(lineup, 101):
        await db.link_player(tag, n)
    for n in range(1, 31):
        await bases.add_base(db, 1, f"Base {n:02}", 16, added_by=7, link=f"{LINK}{n:02}{'A' * 120}")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, lineup)), by=7)
    posts = len(w.channel.sent)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    pages = [(content, kw["embed"].description) for content, kw in w.channel.sent[posts:]]
    assert len(pages) == 2 and all(len(text) <= 4096 for _, text in pages)
    for content, text in pages:
        named = [f"<@{100 + int(n)}>" for n in re.findall(r"Player (\d+)", text)]
        assert named and re.findall(r"<@\d+>", content) == named
    assert sum(content.count("<@") for content, _ in pages) == 30


async def test_no_reminder_right_after_a_late_swap(db, monkeypatch):
    """A 3-star swap sent 2 hours before the lock was just sent: no reminder on top of it."""
    w = await world(db, monkeypatch, only_three_starred=True)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat", "Spiral")
    r1 = await rounds.prepare_round(w.bot, event(1, locks_at=NOW + timedelta(hours=1)))
    await rounds.send_round(w.bot, r1, by=7)
    await rounds.record_round_usage(w.bot, war(1))  # round 1's battle started
    r2 = await rounds.prepare_round(w.bot, event(2))
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), LOCKS - timedelta(hours=2)) is True
    alpha = (await rows_by_tag(db, r2))["#P1"]
    assert alpha["status"] == "sent"
    w.dms.calls.clear()
    await rounds.tick(w.bot, LOCKS - timedelta(hours=1))
    assert w.dms.calls == []
    assert (await rows_by_tag(db, r2))["#P1"]["reminded_at"] is None


async def test_no_reminders_when_off(db, monkeypatch):
    w = await world(db, monkeypatch, reminders=False)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await rounds.send_round(w.bot, rid, by=7)
    w.dms.calls.clear()
    posts = len(w.channel.sent)
    for now in (LOCKS - timedelta(hours=4), LOCKS - timedelta(hours=1)):
        await rounds.tick(w.bot, now)
    assert w.dms.calls == [] and len(w.channel.sent) == posts
    assert {r["reminded_at"] for r in (await rows_by_tag(db, rid)).values()} == {None}


async def test_nothing_goes_out_by_itself_for_a_clan_turned_off(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat", "Spiral", "Box")
    sent = await rounds.prepare_round(w.bot, event(1, [("#P1", "Alpha", 16)]))
    await rounds.send_round(w.bot, sent, by=7)
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=CHANNEL)
    await cwl_bases.save_settings(db, 1, "#D", on, by=7)
    drafted = await rounds.prepare_round(w.bot, event(1, [("#P2", "Bravo", 16)], clan="#D"))
    for clan in ("#C", "#D"):  # both turned off since
        await cwl_bases.save_settings(db, 1, clan, replace(on, enabled=False), by=7)
    w.dms.calls.clear()
    for now in (await due_time(db, drafted), LOCKS - timedelta(hours=3)):
        await rounds.tick(w.bot, now)
    assert w.dms.calls == []
    assert (await cwl_bases.get_round(db, drafted))["sent_at"] is None


# ------------------------------------------------------------------ a deleted base


async def panel_after(w, rid):
    """The lines of the round's panel once it's redrawn."""
    await rounds.refresh_panel(w.bot, rid)
    panel = (await cwl_bases.get_round(w.bot.db, rid))["panel_message_id"]
    return w.channel.messages[panel].edits[-1]["embed"].description.split("\n")


def had(rows):
    return {tag: (r["status"], r["reason"], r["base_id"]) for tag, r in rows.items()}


async def test_a_sent_base_that_was_deleted_counts_as_no_base(db, monkeypatch):
    w = await world(db, monkeypatch, closed={102})
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    ring, _ = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await rounds.send_round(w.bot, rid, by=7)
    await bases.delete_base(db, ring)
    _, _, _, counts, _, alpha, bravo, _, legend = await panel_after(w, rid)
    assert counts == "2 players · 1 no base · 1 sent"
    assert (alpha, bravo) == ("`TH16` ⚠️ `—   ` Alpha", "`TH16` 📨 `Moat` Bravo")
    assert legend == "-# ⚠️ no base · 📨 sent"


@pytest.mark.parametrize("fresh", [(), ("Spiral", "Tower")])
async def test_a_kept_base_that_was_deleted_counts_as_no_base(db, monkeypatch, fresh):
    """Also where the player's swap was paused: nothing says any more that they have one."""
    w = await world(db, monkeypatch, swap_every=0 if fresh else 1)
    ring, _ = await add_bases(db, "Ring", "Moat")
    await next_round(w, 1)
    await add_bases(db, *fresh)
    rid = await rounds.prepare_round(w.bot, event(2))
    assert {r["status"] for r in (await rows_by_tag(db, rid)).values()} == {"kept"}
    await bases.delete_base(db, ring)
    lines = await panel_after(w, rid)
    assert "`TH16` ⚠️ `—   ` Alpha" in lines and "1 no base" in lines[3]


async def test_a_deleted_base_isnt_marked_as_used_earlier(db, monkeypatch):
    w = await world(db, monkeypatch, reuse_when_out=True)
    lineup = LINEUP[:1]
    ring, moat = await add_bases(db, "Ring", "Moat")
    await next_round(w, 1, lineup)
    await next_round(w, 2, lineup)
    rid = await rounds.prepare_round(w.bot, event(3, lineup))
    assert (await rows_by_tag(db, rid))["#P1"]["reused"] == 1
    await bases.delete_base(db, ring)
    assert "♻️" not in "\n".join(await panel_after(w, rid))


async def test_the_summary_names_whoever_has_no_base_though_there_is_one(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P2", 102)
    ring, _, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    rid = await rounds.prepare_round(w.bot, event())
    await bases.delete_base(db, ring)
    await rounds.send_round(w.bot, rid, by=7)
    assert summaries(w.channel) == [
        "📨 Round **1** bases sent to 1 player · by <@7>\n"
        "⚠️ No base: Alpha. Give them one with **Re-pick** or **Change a base**."
    ]


async def test_the_summary_counts_who_can_get_a_base_by_now(db, monkeypatch):
    """One TH16 base for four players, so three have none. Then a TH16 and a TH14 base are added."""
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    lineup = (*LINEUP, ("#P3", "Charlie", 16), ("#P4", "Delta", 15))
    await add_bases(db, "Ring")
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    await add_bases(db, "Moat")
    await add_bases(db, "Spiral", th=14)
    await rounds.send_round(w.bot, rid, by=None)
    assert summaries(w.channel) == [
        "📨 Round **1** bases sent to 1 player · automatically\n"
        "⚠️ There's a base for 1 of the 3 players without one: press **Re-pick**, or add more with "
        "`/bases panel` first."
    ]


async def test_a_clanmates_last_base_isnt_offered(db, monkeypatch):
    """With "Reuse when out", Re-pick never gives out what a clanmate had until this round."""
    w = await world(db, monkeypatch, reuse_when_out=True)
    ring, _, spiral, tower = await add_bases(db, "Ring", "Moat", "Spiral", "Tower")
    await next_round(w, 1)
    lineup = (*LINEUP, ("#P3", "Charlie", 16))
    rid = await rounds.prepare_round(w.bot, event(2, lineup))
    rows = await rows_by_tag(db, rid)
    assert (rows["#P1"]["base_id"], rows["#P3"]["base_id"]) == (tower, spiral)  # Ring was Alpha's
    await bases.delete_base(db, spiral)
    report = await rounds.send_round(w.bot, rid, by=7)
    assert (report.without, report.missing) == (1, [])
    assert (await rounds.repick_round(w.bot, rid)).without == 1


@pytest.mark.parametrize(
    ("spare", "reuse", "line"),
    [
        ("nothing", False, "No base for 1 player: add some"),
        ("another Town Hall's", False, "No base for 1 player: add some"),
        ("one of another kind", False, "No base for 1 player: add some"),
        ("a used one", False, "No base for 1 player: add some"),
        ("a used one", True, "No base: Alpha. Give them one"),
    ],
)
async def test_a_base_nobody_would_be_given_isnt_offered(db, monkeypatch, spare, reuse, line):
    w = await world(db, monkeypatch, reuse_when_out=reuse)
    await db.link_player("#P2", 102)
    ring, _ = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event())
    await bases.delete_base(db, ring)
    if spare == "another Town Hall's":
        await add_bases(db, "Spiral", th=15)
    elif spare == "one of another kind":
        await bases.add_base(db, 1, "Farm", 16, added_by=7, type="farming", link=LINK)
    elif spare == "a used one":
        (used,) = await add_bases(db, "Used")
        await bases.record_usage(db, used, SEASON, None, None, clan_tag="#C")
    await rounds.send_round(w.bot, rid, by=7)
    assert line in summaries(w.channel)[0]


async def test_whoever_lost_a_deleted_base_gets_another_one_in_the_next_round(db, monkeypatch):
    """Also in a clan that never swaps bases, and when it was deleted one round later."""
    w = await world(db, monkeypatch, swap_every=0)
    ring, moat, spiral, tower = await add_bases(db, "Ring", "Moat", "Spiral", "Tower")
    await next_round(w, 1)
    await bases.delete_base(db, ring)
    r2 = await rounds.prepare_round(w.bot, event(2))
    assert had(await rows_by_tag(db, r2)) == {
        "#P1": ("draft", "initial", spiral),
        "#P2": ("kept", "kept", moat),
    }
    await bases.delete_base(db, moat)
    r3 = await rounds.prepare_round(w.bot, event(3))
    assert had(await rows_by_tag(db, r3))["#P2"] == ("draft", "initial", tower)


async def test_a_base_that_isnt_known_stays_so_when_others_are_deleted(db, monkeypatch):
    """Turned on in round 3: nobody's base is known. It isn't a deleted one, in the round after it
    (no fresh base for a swap) and in the next."""
    w = await world(db, monkeypatch)
    (box,) = await add_bases(db, "Box", th=15)
    r3 = await rounds.prepare_round(w.bot, event(3))
    r4 = await rounds.prepare_round(w.bot, event(4))
    await bases.delete_base(db, box)
    assert "2 unknown base" in (await panel_after(w, r3))[3]
    assert "2 swap paused" in (await panel_after(w, r4))[3]
    r5 = await rounds.prepare_round(w.bot, event(5))
    for rid, reason in ((r3, "unknown"), (r4, "paused"), (r5, "paused")):
        assert set(had(await rows_by_tag(db, rid)).values()) == {("kept", reason, None)}


async def test_a_three_star_on_a_deleted_base_pauses_no_swap(db, monkeypatch):
    """There's nothing to keep, and no fresh base for them."""
    w = await world(db, monkeypatch, only_three_starred=True)
    ring, _ = await add_bases(db, "Ring", "Moat")
    await next_round(w, 1)
    r2 = await rounds.prepare_round(w.bot, event(2))
    await bases.delete_base(db, ring)
    await rounds.on_three_star(w.bot, war(1), attack("#P1"), NOW)
    assert "1 no base" in (await panel_after(w, r2))[3]
    (spiral,) = await add_bases(db, "Spiral")
    r3 = await rounds.prepare_round(w.bot, event(3))
    assert had(await rows_by_tag(db, r3))["#P1"] == ("draft", "initial", spiral)


# ------------------------------------------------------------------ the cog


async def test_cog_registers_the_button_and_handles_clash_events(db, monkeypatch):
    w = await world(db, monkeypatch, only_three_starred=True)
    registered = []
    w.bot.add_dynamic_items = lambda *items: registered.extend(items)
    cog = cwl_cog.CwlBases(w.bot)
    cog.tick_loop = NS(start=lambda: None)  # no background loop in a test
    await cog.cog_load()
    assert views.BaseSetButton in registered
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat", "Spiral")
    await cog.on_clash_cwl_round_prepared(event(1))
    r1 = await cwl_bases.round_for(db, 1, "#C", SEASON, 1)
    assert len(await cwl_bases.assignments(db, r1["id"])) == 2
    await rounds.send_round(w.bot, r1["id"], by=7)
    for state in ("preparation", "inWar"):
        await cog.on_clash_war_state(ev.WarStateChanged("#C", war(1, state=state), None, state))
        recorded = (await cwl_bases.get_round(db, r1["id"]))["recorded_at"]
        assert (recorded is not None) is (state == "inWar")
    await cog.on_clash_war_attack(ev.WarAttackMade("#C", war(1), attack("#P1"), "Enemy", "Alpha"))
    assert (await rows_by_tag(db, r1["id"]))["#P1"]["three_starred"] == 1


async def test_cog_logs_errors_and_carries_on(db, monkeypatch, caplog):
    w = await world(db, monkeypatch)
    cog = cwl_cog.CwlBases(w.bot)

    async def boom(*args, **kw):
        raise RuntimeError("boom")

    for name in ("prepare_round", "on_three_star", "record_round_usage", "tick"):
        monkeypatch.setattr(rounds, name, boom)
    await cog.on_clash_cwl_round_prepared(event(1))
    await cog.on_clash_war_attack(ev.WarAttackMade("#C", war(1), attack("#P1"), "Enemy", "Alpha"))
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war(1), "preparation", "inWar"))
    await cwl_cog.CwlBases.tick_loop.coro(cog)
    assert [r.levelname for r in caplog.records].count("ERROR") == 4


async def test_tick_carries_on_after_a_failed_send(db, monkeypatch, caplog):
    """One round's auto-send fails: the other clan's reminders still go out."""
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    sent = await rounds.prepare_round(w.bot, event(1, [("#P1", "Alpha", 16)]))
    await rounds.send_round(w.bot, sent, by=7)
    s = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=CHANNEL)
    await cwl_bases.save_settings(db, 1, "#D", s, by=7)
    await rounds.prepare_round(w.bot, event(1, [("#P2", "Bravo", 16)], clan="#D"))
    w.dms.calls.clear()

    async def failing_send(*args, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(rounds, "send_round", failing_send)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=3))  # #D is due to send, #C to remind
    assert [c.user_id for c in w.dms.calls] == [101]
    assert any("boom" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)


# ------------------------------------------------------------------ turning it on


async def test_enable_refused_when_another_server_manages_the_clan(db, monkeypatch):
    w = await world(db, monkeypatch, guild=2)
    text = await rounds.enable_clan(w.bot, 1, "#C", by=7)
    assert text == "Already managed in another server."
    assert not (await cwl_bases.get_settings(db, 1, "#C")).enabled
    assert w.bot.fetched == []
    assert await rounds.enable_clan(w.bot, 2, "#C", by=7) is None  # its own server may


async def test_enable_mid_season_drafts_current_round_without_messages(db, monkeypatch):
    lineup = (("#P1", "Alpha", 16), ("#P2", "Bravo", 15))
    w = await world(db, monkeypatch, prepared=event(3, lineup))
    await cwl_bases.save_settings(db, 1, "#C", cwl_bases.CwlBaseSettings(channel_id=CHANNEL), by=7)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await add_bases(db, "Spiral", th=15)
    assert await rounds.enable_clan(w.bot, 1, "#C", by=7) is None
    assert (await cwl_bases.get_settings(db, 1, "#C")).enabled
    assert w.bot.fetched == ["#C"]
    rnd = await cwl_bases.round_for(db, 1, "#C", SEASON, 3)
    rows = await rows_by_tag(db, rnd["id"])
    assert {t: (r["status"], r["reason"], r["base_id"]) for t, r in rows.items()} == {
        "#P1": ("kept", "unknown", None),
        "#P2": ("kept", "unknown", None),
    }
    assert len(w.channel.sent) == 1 and notices(w.channel) == []  # the panel, nothing else
    report = await rounds.send_round(w.bot, rnd["id"], by=None)
    assert (report.sent, w.dms.calls) == (0, [])
    # The collector's next poll announces the same round: still one panel and no messages.
    assert await rounds.prepare_round(w.bot, event(3, lineup)) == rnd["id"]
    assert len(w.channel.sent) == 1 and w.dms.calls == []


async def test_enable_refused_for_a_clan_the_server_no_longer_links(db, monkeypatch):
    w = await world(db, monkeypatch, prepared=event(1))
    await db.remove_guild_clan(1, "#C")  # which turns it off
    assert not (await cwl_bases.get_settings(db, 1, "#C")).enabled
    text = await rounds.enable_clan(w.bot, 1, "#C", by=7)  # e.g. from a settings view left open
    assert text == "This clan isn't linked to this server any more. Link it again with `/setup clan`."
    assert not (await cwl_bases.get_settings(db, 1, "#C")).enabled
    assert w.bot.fetched == [] and w.channel.sent == []


async def test_enable_requires_a_channel(db, monkeypatch):
    w = await world(db, monkeypatch, guild=1, prepared=event(1))
    await cwl_bases.save_settings(db, 1, "#C", cwl_bases.CwlBaseSettings(), by=7)  # off, no channel
    assert await rounds.enable_clan(w.bot, 1, "#C", by=9) == "Pick a channel for base messages first."
    assert not (await cwl_bases.get_settings(db, 1, "#C")).enabled
    assert w.bot.fetched == [] and w.channel.sent == []


async def test_enable_with_no_round_in_preparation_only_saves(db, monkeypatch):
    w = await world(db, monkeypatch, guild=1)
    await cwl_bases.save_settings(db, 1, "#C", cwl_bases.CwlBaseSettings(channel_id=CHANNEL), by=7)
    assert await rounds.enable_clan(w.bot, 1, "#C", by=9) is None
    assert (await cwl_bases.get_settings(db, 1, "#C")).enabled
    assert w.channel.sent == []


# ------------------------------------------------------------------ messages


def test_round_panel_table_names_last(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1316567890123456789>"})
    rnd = {
        "id": 1,
        "guild_id": 1,
        "clan_tag": "#C",
        "season_id": SEASON,
        "round_no": 2,
        "locks_at": LOCKS.isoformat(),
        "prepared_at": NOW.isoformat(),
        "sent_at": None,
    }

    def row(i, name, th, base_id, status, reason="schedule", reused=0):
        return {
            "id": i,
            "player_tag": f"#P{i}",
            "player_name": name,
            "town_hall": th,
            "base_id": base_id,
            "reason": reason,
            "status": status,
            "reused": reused,
        }

    rows = [
        row(1, "Alpha", 16, 10, "draft"),
        row(2, "abc`*def", 16, 11, "kept", "kept"),
        row(3, "Charlie", 15, None, "kept", "unknown"),
        row(4, "Delta", 15, 12, "sent", reused=1),
        row(5, "Echo", 15, 13, "set"),
        row(6, "Gone", 15, 14, "withdrawn"),
        row(7, "Foxtrot", 15, None, "draft", "initial"),
        row(8, "Golf", 15, 15, "kept", "paused"),
    ]
    library = {
        10: {"id": 10, "name": "Ring", "town_hall": 16},
        11: {"id": 11, "name": "Moat", "town_hall": 16},
        12: {"id": 12, "name": "A very long base name indeed", "town_hall": 15},
        13: {"id": 13, "name": "Box", "town_hall": 15},
        14: {"id": 14, "name": "Old", "town_hall": 15},
        15: {"id": 15, "name": "Wall", "town_hall": 15},
    }
    embed, view = views.round_panel_message(
        rnd, rows, library, cwl_bases.CwlBaseSettings(), clan_name="Ring*"
    )
    assert isinstance(view, discord.ui.View)
    text = embed.description
    assert f"<t:{int(LOCKS.timestamp())}:f>" in text  # the lock time
    lines = text.splitlines()
    expected = {
        "Alpha": ("📝", "Ring"),
        "abc'\\*def": ("📌", "Moat"),
        "Charlie": ("❔", "—"),
        "Delta ♻️": ("📨", "A very long…"),  # a base that was used before
        "Echo": ("✅", "Box"),
        "Foxtrot": ("⚠️", "—"),
        "Golf": ("⏸️", "Wall"),  # a swap paused for lack of fresh bases
    }
    for name, (icon, base) in expected.items():
        line = next(line for line in lines if line.endswith(f" {name}"))
        head = line[: -len(name)]
        assert icon in head and base in head  # Town Hall, status icon, base, then the name last
        assert head.index(icon) < head.index(base)
    assert not any("Gone" in line for line in lines)  # withdrawn rows aren't shown
    alpha = next(line for line in lines if line.endswith(" Alpha"))
    assert alpha.startswith("<:th16:1316567890123456789> ")
    delta = next(line for line in lines if line.endswith(" Delta ♻️"))
    assert delta.startswith("`TH15` ")
    chips = [re.findall(r"`[^`]*`", line)[-1] for line in lines if line.endswith((" Alpha", " Delta ♻️"))]
    assert len({len(c) for c in chips}) == 1  # base names padded to one width
    assert "Ring\\*" in embed.title


def short(*names, width=views.BASE_WIDTH, halls=None):
    """What stands for each of these bases, all of one Town Hall unless ``halls`` names theirs."""
    library = [
        {"id": i, "name": name, "town_hall": halls[i] if halls else 19} for i, name in enumerate(names)
    ]
    texts = views.short_names(library, range(len(names)), width)
    assert all(display_width(text) <= width for text in texts.values())
    return [texts[i] for i in range(len(names))]


STYLES = (
    "logger or long shot",
    "long shot or smasher",
    "anti rocket loon",
    "anti root rider",
    "box",
    "ring",
    "anti fireball",
    "island",
    "anti dragon",
    "teaser",
    "anti hog",
    "spread",
    "anti blimp",
    "troll",
)


def test_bases_of_one_pack_read_differently_in_the_panel():
    texts = short(*(f"Oak December CWL | {n} | {style}" for n, style in enumerate(STYLES, 1)))
    assert len(set(texts)) == 14
    assert texts[:2] == ["1 | logger …", "2 | long sh…"] and texts[4:6] == ["5 | box", "6 | ring"]


def test_a_base_name_that_fits_stays_whole():
    assert short("Ring", "TH19 box 1", "TH19 box 2", "TH19 box number three") == [
        "Ring",
        "TH19 box 1",
        "TH19 box 2",
        "number three",
    ]


def test_two_packs_with_the_same_endings_read_differently():
    pack = ("14 | box", "15 | ring")
    names = [f"{name} | {end}" for name in ("Oak December CWL", "Ox December legends CWL") for end in pack]
    assert short(*names) == ["Oak 14 | box", "Oak 15 | ri…", "Ox 14 | box", "Ox 15 | ring"]


def test_two_months_of_one_pack_read_differently():
    names = [f"Oak {month} CWL | {n} | box" for month in ("December", "November") for n in (14, 15)]
    assert short(*names) == ["Dec… 14 | b…", "Dec… 15 | b…", "Nov… 14 | b…", "Nov… 15 | b…"]


def test_base_names_that_differ_only_at_the_end_keep_two_words():
    names = [f"War base pack December {n}" for n in (1, 2, 13)]
    assert short(*names) == ["December 1", "December 2", "December 13"]


def test_long_words_dont_hide_the_end_that_tells_two_bases_apart():
    names = [f"anti-rider-and-smasher {n}" for n in (1, 2)]
    assert short(*names) == ["…d-smasher 1", "…d-smasher 2"]


@pytest.mark.parametrize("name", ["OakDecemberCWL{}logger", "Oak_December_CWL_{}logger"])
def test_base_names_without_spaces_read_differently(name):
    assert short(name.format(14), name.format(15)) == ["14logger", "15logger"]


def test_a_base_name_that_begins_like_another_one_keeps_two_words():
    assert short("Oak December CWL pack", "Oak December CWL pack | 2") == ["CWL pack", "pack | 2"]


def test_a_base_of_another_town_hall_takes_no_words_away():
    names = ("Oak December | box", "Oak December | ring")
    assert short(*names, halls=(19, 18)) == ["Oak Decembe…", "Oak Decembe…"]


def test_a_list_has_room_for_the_whole_end_of_a_base_name():
    names = [f"Oak December CWL | {n} | {STYLES[0]}" for n in (14, 15)]
    assert short(*names, width=views.LIST_NAME_WIDTH) == [
        "14 | logger or long shot",
        "15 | logger or long shot",
    ]


def top_of_panel(*players, sent_at=None, locked=False, auto_send=False):
    """What a round panel says above its players: (status, reason, whether they have a base) each."""
    rnd = {
        "id": 1,
        "season_id": SEASON,
        "round_no": 2,
        "locks_at": LOCKS.isoformat(),
        "prepared_at": NOW.isoformat(),
        "sent_at": sent_at,
    }
    rows = [
        {
            "id": i,
            "player_tag": f"#P{i}",
            "player_name": f"Player {i}",
            "town_hall": 16,
            "base_id": 10 if has_base else None,
            "reason": reason,
            "status": status,
            "reused": 0,
        }
        for i, (status, reason, has_base) in enumerate(players)
    ]
    settings = cwl_bases.CwlBaseSettings(enabled=True, auto_send=auto_send)
    library = {10: {"id": 10, "name": "Ring", "town_hall": 16}}
    now = LOCKS + timedelta(minutes=1) if locked else NOW
    embed, _ = views.round_panel_message(rnd, rows, library, settings, now=now)
    return embed.description.split("\n\n")[0].splitlines()[1:]


NONE = ("draft", "initial", False)
KEPT = ("kept", "kept", True)
DRAFT = ("draft", "schedule", True)
SENT = ("sent", "three_star", True)
LOCK = f"{ts(LOCKS, 'f')} ({ts(LOCKS, 'R')})"


@pytest.mark.parametrize("sent", [False, True])
def test_the_panel_says_that_there_are_no_bases(sent):
    """Also where nothing went out although a leader pressed Send now. It stays true when bases are
    added, until Re-pick redraws the panel."""
    assert top_of_panel(*[NONE] * 14, KEPT, sent_at=NOW.isoformat() if sent else None) == [
        f"🔒 Bases lock {LOCK}",
        "⚠️ Nothing to send: 14 players have no base",
        "15 players · 14 no base · 1 kept",
    ]
    assert top_of_panel(NONE, KEPT)[1] == "⚠️ Nothing to send: 1 player has no base"


def test_the_panel_says_that_everyone_keeps_their_base():
    paused, unknown = ("kept", "paused", True), ("kept", "unknown", False)
    assert top_of_panel(KEPT, paused, unknown)[1] == "✅ Nothing to send: everyone keeps their base"


def test_the_panel_tells_a_swap_that_went_out_from_those_who_keep_their_base():
    """Round 2 has no swaps but for a player who was 3-starred: theirs went out at once."""
    assert top_of_panel(SENT, KEPT, KEPT)[1] == "✅ Nothing to send: everyone else keeps their base"


@pytest.mark.parametrize("auto_send", [True, False])
def test_the_panel_says_sent_only_when_somebody_got_their_base(auto_send):
    """The round was sent, but its bases reached nobody: the auto-send is over, too."""
    top = top_of_panel(DRAFT, DRAFT, sent_at=NOW.isoformat(), auto_send=auto_send)
    assert top[1:] == [
        "⚠️ Still to send: a leader can press **Send now** · Delivery: DM",
        "2 players · 2 to send",
    ]


def test_the_locked_panel_says_that_the_bases_were_never_sent():
    assert top_of_panel(DRAFT, DRAFT, locked=True) == [
        f"🔒 Bases locked {LOCK}",
        "⚠️ Never sent: the round locked first",
        "2 players · 2 not sent",
    ]


def test_the_locked_panel_says_that_there_were_no_bases():
    top = top_of_panel(NONE, NONE, locked=True)
    assert top[1] == "⚠️ Nothing to send: 2 players had no base"


def test_the_locked_panel_says_when_the_bases_went_out():
    lock, sent, players = top_of_panel(SENT, DRAFT, sent_at=NOW.isoformat(), locked=True)
    assert lock == f"🔒 Bases locked {LOCK}"
    assert sent == f"📨 Sent {ts(NOW, 'R')} · Delivery: DM"
    assert players == "2 players · 1 not sent · 1 sent"


async def test_the_summary_counts_the_players_without_a_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring")  # one base for three players
    rid = await rounds.prepare_round(w.bot, event(1, (*LINEUP, ("#P3", "Charlie", 16))))
    await rounds.send_round(w.bot, rid, by=None)
    assert summaries(w.channel) == [
        "📨 Round **1** bases sent to 1 player · automatically\n"
        "⚠️ No base for 2 players: add some with `/bases panel`, then press **Re-pick**."
    ]


def test_assignment_message_deadline_reason_and_buttons(monkeypatch):
    base = {
        "id": 3,
        "name": "Ring",
        "town_hall": 16,
        "type": "war",
        "link": LINK,
        "notes": None,
        "image_url": None,
        "added_by": 7,
    }
    rnd = {"id": 1, "round_no": 4, "locks_at": LOCKS.isoformat()}
    a = {"id": 9, "player_tag": "#P1", "player_name": "Alpha", "reason": "schedule", "reused": 0}
    embed, view, file = rounds.assignment_message(base, a, rnd, reason_text="Time to swap.", now=NOW)
    assert file is None
    assert embed.title == "Ring"
    assert "Time to swap." in embed.description and "Alpha" in embed.description
    assert embed.description.endswith(f"\n{SET_IT}")
    assert labels(view) == ["Copy base", "Base set ✅"]
    button = view.children[1]
    assert isinstance(button, views.BaseSetButton) and (button.assignment_id, button.base_id) == (9, 3)
    assert button.custom_id == "cwlbase:set:9:3"  # the base too: a base swapped in place gets a new button
    assert re.fullmatch(views.BaseSetButton.__discord_ui_compiled_template__, "cwlbase:set:9:3")
    assert not button.item.disabled
    soon, _, _ = rounds.assignment_message(
        base, a, rnd, reason_text="x", now=LOCKS - timedelta(minutes=10), image=("base.png", b"png")
    )
    assert "30 minutes" in soon.description and soon.image.url == "attachment://base.png"
    late, _, _ = rounds.assignment_message(base, a, rnd, reason_text="x", now=LOCKS + timedelta(minutes=1))
    assert "Too late" in late.description
    done, view, _ = rounds.assignment_message(base, a, rnd, reason_text="x", now=NOW, set_at=NOW)
    assert f"**Set ✅** <t:{int(NOW.timestamp())}:f>" in done.description
    assert "🔒" not in done.description
    assert labels(view) == ["Copy base", "Base set ✅"] and view.children[1].item.disabled
    no_link, view, _ = rounds.assignment_message({**base, "link": None}, a, rnd, reason_text="x", now=NOW)
    assert labels(view) == ["Base set ✅"]


def why(reason, *, reused=0, **settings):
    row = {"reason": reason, "reused": reused}
    return rounds.reason_text(row, replace(cwl_bases.CwlBaseSettings(), **settings))


def test_a_first_base_needs_no_reason():
    """The card says whose it is, for which round, and what to do with it."""
    assert why("initial") == why("initial", swap_every=2) == ""


@pytest.mark.parametrize("reused", [0, 1])
def test_a_first_base_is_for_the_whole_cwl_when_bases_are_never_swapped(reused):
    earlier = "No fresh base was left, so this one was used earlier this season. " * reused
    text = why("initial", reused=reused, swap_every=0)
    assert text == f"{earlier}You keep this base for the whole CWL."
    assert why("leader", swap_every=0) == "Your leader picked this base for you."


def test_later_bases_say_why_they_come():
    assert why("schedule") == "Time to swap: here's a fresh base."
    assert why("three_star") == "Your base was 3-starred, so here's a fresh one."
    assert why("deleted") == "Your earlier base was deleted: set this one instead."


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        ("schedule", "Time to swap. No fresh base was left, so this one was used earlier this season."),
        (
            "three_star",
            "Your base was 3-starred. No fresh base was left, so here's one used earlier this season.",
        ),
        ("initial", "No fresh base was left, so this one was used earlier this season."),
    ],
)
def test_a_reused_base_is_never_called_fresh(reason, text):
    assert why(reason, reused=1) == text


async def test_the_first_message_says_what_to_do_with_the_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    assert w.dms.to(101)[0].embed.description.split("\n") == [
        "🏆 **CWL round 1** · base for **Alpha**",
        "**Town Hall 16** · ⚔️ War",
        SET_IT,
    ]


async def test_a_players_message_leaves_out_who_added_the_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    (ring,) = await add_bases(db, "Ring")
    await bases.update_base(db, ring, notes="Anti-root")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, LINEUP[:1])), by=7)
    assert [f.name for f in w.dms.to(101)[0].embed.fields] == ["Notes"]


async def test_only_whoever_can_mark_their_base_is_asked_to(db, monkeypatch):
    """The button would refuse a player whose account isn't linked."""
    w = await world(db, monkeypatch, delivery="channel")
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    alpha, bravo = (kw["embed"].description.split("\n")[-1] for content, kw in w.channel.sent if content)
    assert alpha == SET_IT and SET_IT.startswith(f"{bravo[:-1]}, then press")


async def test_a_reminder_says_that_the_base_isnt_marked_yet(db, monkeypatch):
    w = await world(db, monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event()), by=7)
    await rounds.tick(w.bot, LOCKS - timedelta(hours=4))
    *_, why, deadline = w.dms.to(101)[-1].embed.description.split("\n")
    assert (why, deadline) == ("⏱️ **Reminder**: this base isn't marked as set yet.", SET_IT)


@pytest.mark.parametrize(("name", "shown"), ODD_NAMES)
async def test_a_base_for_a_player_with_an_odd_name(db, monkeypatch, name, shown):
    w = await world(db, monkeypatch, delivery="both")
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, [("#P1", name, 16)])), by=7)
    post = next(
        kw["embed"] for content, kw in w.channel.sent if content == "<@101> here's your base for CWL round 1."
    )
    for card in (w.dms.to(101)[0].embed, post):
        assert card.description.split("\n")[0] == f"🏆 **CWL round 1** · base for **{shown}**"
