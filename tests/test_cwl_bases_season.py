"""A whole CWL season of base layouts through the real orchestration, on a fake clock: seven rounds,
where each round's battle start (recording its bases' use) and the next round's preparation
(drafting it) come in the same poll, handled at once or the draft first; "only if 3-starred" is
on, two 3-stars swap a player's next-round base while that round is in preparation, and a swapped
player leaves the lineup for a new one."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from test_cwl_bases_service import CHANNEL, LINK, Bot, FakeDMs
from test_roster_flows import FakeChannel

from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.events import CWLRoundPrepared
from clashhero.repos import bases, cwl_bases

T0 = datetime(2026, 12, 3, 8, tzinfo=UTC)  # round 1's preparation starts
DAY = timedelta(hours=24)
SEASON = "2026-12"
USERS = {"#P1": 101, "#P2": 102, "#P3": 103, "#P4": 104}
FIRST = (("#P1", "Alpha", 16), ("#P2", "Bravo", 16), ("#P3", "Charlie", 16))
LATER = (("#P1", "Alpha", 16), ("#P2", "Bravo", 16), ("#P4", "Delta", 16))  # from round 5
THREE_STARRED = {2: "#P1", 4: "#P3"}  # round n: whose round n-1 base is 3-starred during its preparation


def lineup(n):
    return FIRST if n < 5 else LATER


def prepared(n):
    """Round n's preparation, as the collector announces it: it locks a day after it starts."""
    return CWLRoundPrepared("#C", SEASON, n, f"#W{n}", T0 + DAY * n, lineup(n))


def battle(n):
    """Round n's ``wars`` row once its battle day has started."""
    return {"clan_tag": "#C", "war_type": "cwl", "cwl_season": SEASON, "cwl_round": n, "state": "inWar"}


def three_star(defender):
    return {"attacker_tag": "#E1", "defender_tag": defender, "stars": 3, "is_opponent": 1}


def expected_reasons(n):
    """(status, reason) per player: a new base on day 1 and for a new player, a 3-star swap sent at
    once, and everyone else keeps theirs."""
    rows = {tag: ("kept", "kept") for tag, _, _ in lineup(n)}
    if n == 1:
        return {tag: ("sent", "initial") for tag in rows}
    if n == 5:
        rows["#P4"] = ("sent", "initial")
    if n in THREE_STARRED:
        rows[THREE_STARRED[n]] = ("sent", "three_star")
    return rows


async def test_whole_season_hands_out_each_fresh_base_once_and_records_every_round(db, monkeypatch):
    clock = [T0]
    monkeypatch.setattr(rounds, "_now", lambda: clock[0])
    dms = FakeDMs()
    monkeypatch.setattr(rounds, "send_dm", dms)
    channel = FakeChannel(CHANNEL)
    bot = Bot(db, [channel])
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=CHANNEL, only_three_starred=True)
    await cwl_bases.save_settings(db, 1, "#C", on, by=7)
    for tag, user in USERS.items():
        await db.link_player(tag, user)
    for i in range(8):
        await bases.add_base(db, 1, f"Base {i}", 16, added_by=7, link=LINK)

    held = {}  # round -> {player: (status, reason, base)} once the round has gone out
    for n in range(1, 8):
        clock[0] = T0 + DAY * (n - 1) + timedelta(minutes=1)  # round n-1's battle day starts
        if n == 1:
            await rounds.prepare_round(bot, prepared(1))
        else:  # the same poll: round n-1's battle start and round n's preparation
            record = rounds.record_round_usage(bot, battle(n - 1))
            prepare = rounds.prepare_round(bot, prepared(n))
            if n % 2:  # round n drafted before round n-1's use is recorded
                await prepare
                await record
            else:  # both at once
                await asyncio.gather(record, prepare)
        if n in THREE_STARRED:  # round n-1's battle, while round n is in preparation
            clock[0] += timedelta(hours=1)
            assert await rounds.on_three_star(bot, battle(n - 1), three_star(THREE_STARRED[n]), clock[0])
        clock[0] = T0 + DAY * (n - 1) + timedelta(hours=3, minutes=2)  # past the auto-send delay
        await rounds.tick(bot, clock[0])
        rnd = await cwl_bases.round_for(db, 1, "#C", SEASON, n)
        rows = await cwl_bases.assignments(db, rnd["id"])
        held[n] = {a["player_tag"]: (a["status"], a["reason"], a["base_id"]) for a in rows}
    clock[0] = T0 + DAY * 7 + timedelta(minutes=1)
    await rounds.record_round_usage(bot, battle(7))

    for n, rows in held.items():
        assert {tag: (status, reason) for tag, (status, reason, _) in rows.items()} == expected_reasons(n), n
        # Every player holds a base, and no two hold the same one in a round.
        ids = [base_id for _, _, base_id in rows.values()]
        assert None not in ids and len(set(ids)) == len(ids), n
    # No fresh base was handed out twice in the season, not even Charlie's last one after they left.
    given = [base_id for rows in held.values() for status, _, base_id in rows.values() if status == "sent"]
    assert len(given) == 6 and len(set(given)) == 6
    # Each new base reached its player once, by DM.
    assert sorted(c.user_id for c in dms.calls) == [101, 101, 102, 103, 103, 104]
    # Every round's use is recorded once, kept bases included, with the base each player held.
    usages = await db.fetchall("SELECT war_round, player_tag, base_id, clan_tag FROM base_usages")
    assert len(usages) == 7 * 3 and {u["clan_tag"] for u in usages} == {"#C"}
    recorded = {n: {u["player_tag"]: u["base_id"] for u in usages if u["war_round"] == n} for n in held}
    assert recorded == {
        n: {tag: base_id for tag, (_, _, base_id) in rows.items()} for n, rows in held.items()
    }
    assert all(r["recorded_at"] for r in await db.fetchall("SELECT recorded_at FROM cwl_base_rounds"))
