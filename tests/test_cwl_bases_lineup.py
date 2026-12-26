"""A CWL round's lineup can change until its bases lock: leaders swap players in the game. What becomes
of the bases then, against a real (in-memory) database with fake Discord objects: who comes in gets
one, who goes out is told once and left out of everything else, who comes back keeps theirs, and
without an answer from the game nothing changes."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_base_flows import in_dm, managers, press, refusal
from test_cwl_bases_service import (
    LINEUP,
    LOCKS,
    NOW,
    SEASON,
    SET_BY,
    Bot,
    add_bases,
    attack,
    event,
    lines_of,
    notices,
    row,
    rows_by_tag,
    summaries,
    war,
    world,
)

from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.repos import bases, cwl_bases
from clashhero.services.outbox import Undelivered

ALPHA, BRAVO = LINEUP
CHARLIE, DELTA = ("#P3", "Charlie", 16), ("#P4", "Delta", 16)
USERS = {"#P1": 101, "#P2": 102, "#P3": 103, "#P4": 104}
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


async def drafted(db, monkeypatch, *names, lineup=LINEUP, linked=USERS, **kw):
    """Round 1 drafted for ``lineup`` from the bases called ``names``, with every player linked.
    ``w.now`` is the round logic's clock."""
    w = await world(db, monkeypatch, **kw)
    w.db, w.now = db, NOW
    monkeypatch.setattr(rounds, "_now", lambda: w.now)
    for tag, user in linked.items():
        await db.link_player(tag, user)
    await add_bases(db, *names)
    w.rid = await rounds.prepare_round(w.bot, event(1, lineup))
    playing(w, *lineup)
    return w


async def sent(db, monkeypatch, *names, **kw):
    """The same with the bases sent, by a leader."""
    w = await drafted(db, monkeypatch, *names, **kw)
    await rounds.send_round(w.bot, w.rid, by=7)
    return w


def playing(w, *lineup):
    """The lineup as the game has it from now on."""
    w.bot.lineups["#W1"] = lineup


async def minute_check(w, when=None):
    """The minute check at ``when``; by default an hour later, so that the lineup is looked at."""
    w.now = when or w.now + HOUR
    await rounds.tick(w.bot, w.now)


async def held(w):
    """Who is in the round, with the name of their base."""
    names = {b["id"]: b["name"] for b in await bases.all_bases(w.db, 1)}
    rows = await cwl_bases.assignments(w.db, w.rid)
    return {a["player_name"]: names.get(a["base_id"]) for a in rows if a["status"] != "withdrawn"}


def got(w, player):
    """What the player got by direct message: a base's name, or another message's text."""
    return [c.embed.title or c.embed.description for c in w.dms.to(USERS[player[0]])]


async def panel_text(w):
    rnd = await cwl_bases.get_round(w.db, w.rid)
    panel = w.channel.messages[rnd["panel_message_id"]]
    return panel.edits[-1]["embed"].description if panel.edits else w.channel.sent[0][1]["embed"].description


# ------------------------------------------------------------------ swapped before the bases go out


async def test_a_player_swapped_in_before_the_bases_go_out_gets_one(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    await minute_check(w, NOW + 4 * HOUR)
    now = await held(w)
    assert set(now) == {"Bravo", "Charlie"}
    assert (got(w, ALPHA), got(w, BRAVO), got(w, CHARLIE)) == ([], [now["Bravo"]], [now["Charlie"]])
    assert "sent to 2 players" in summaries(w.channel)[0]


async def test_a_leader_who_sends_the_round_sends_it_to_the_lineup_of_that_moment(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    report = await rounds.send_round(w.bot, w.rid, by=7)
    assert report.sent == 2
    assert got(w, ALPHA) == [] and len(got(w, CHARLIE)) == 1


async def test_the_panel_shows_a_swap_before_the_round_is_sent_without_a_new_post(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    text = await panel_text(w)
    assert "Charlie" in text and "Bravo" in text and "Alpha" not in text
    assert len(w.channel.sent) == 1 and w.dms.calls == []


async def test_a_panel_the_leaders_deleted_stays_away(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    w.channel.messages[(await cwl_bases.get_round(db, w.rid))["panel_message_id"]].missing = True
    for lineup in ((BRAVO, CHARLIE), (ALPHA, BRAVO)):
        playing(w, *lineup)
        await minute_check(w)
    assert len(w.channel.sent) == 1 and set(await held(w)) == {"Alpha", "Bravo"}


async def test_two_players_swapped_at_once(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", "Box", auto_send=False)
    playing(w, CHARLIE, DELTA)
    await minute_check(w)
    now = await held(w)
    assert set(now) == {"Charlie", "Delta"} and set(now.values()) == {"Spiral", "Box"}


async def test_a_player_who_comes_in_while_everybody_keeps_theirs_gets_one_by_itself(db, monkeypatch):
    """No swaps are due in round 2, so there's nothing to send until the lineup changes."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", swap_every=2)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    await minute_check(w, NOW + 4 * HOUR)
    assert got(w, CHARLIE) == [] and len(got(w, BRAVO)) == 1  # round 1's
    w.bot.lineups["#W2"] = (BRAVO, CHARLIE)
    await minute_check(w)
    assert got(w, CHARLIE) == ["Spiral"] and len(got(w, BRAVO)) == 1
    assert (await rows_by_tag(db, w.rid))["#P3"]["status"] == "sent"


# ------------------------------------------------------------------ swapped after they went out


async def test_a_player_swapped_in_after_the_bases_went_out_gets_theirs_at_once(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w, NOW + 2 * HOUR)
    assert got(w, CHARLIE) == ["Spiral"] and len(got(w, BRAVO)) == 1
    assert (await rows_by_tag(db, w.rid))["#P3"]["status"] == "sent"
    text = await panel_text(w)
    assert "Charlie" in text and "Alpha" not in text
    assert len(w.channel.sent) == posts  # the panel is redrawn: no new post


async def test_whoever_left_the_lineup_isnt_counted_once_their_base_is_deleted(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    ring = (await rows_by_tag(db, w.rid))["#P1"]["base_id"]
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await bases.delete_base(db, ring)
    await rounds.refresh_panel(w.bot, w.rid)
    text = await panel_text(w)
    assert "\n2 players · 2 sent\n" in text and "no base" not in text
    report = await rounds.send_round(w.bot, w.rid, by=7)
    assert (report.without, report.missing) == (0, [])


async def test_a_player_swapped_in_whom_nobody_can_message_is_one_line(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", linked={})
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    for _ in range(2):
        await minute_check(w)
    (post,) = w.channel.sent[posts:]
    assert lines_of(post) == [f"🔁 New base for round **1**: {row('Charlie', 'Spiral')}", SET_BY]
    charlie = (await rows_by_tag(db, w.rid))["#P3"]
    assert (charlie["status"], charlie["delivered_via"]) == ("sent", "list")


async def test_two_players_swapped_in_whom_nobody_can_message_share_a_post(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", "Tower", linked={})
    posts = len(w.channel.sent)
    playing(w, CHARLIE, DELTA)
    await minute_check(w)
    now = await held(w)
    (post,) = w.channel.sent[posts:]
    assert lines_of(post) == [
        "🔁 New bases for round **1**:",
        row("Charlie", now["Charlie"]),
        row("Delta", now["Delta"]),
        SET_BY,
    ]


async def test_whoever_is_on_the_list_and_comes_back_is_still_on_it(db, monkeypatch):
    """Nobody could tell them that they were out, so nothing has changed for them; and no reminder
    with their base goes to the channel."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", linked={"#P2": 102, "#P3": 103})
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert (alpha["status"], alpha["delivered_via"]) == ("sent", "list")
    await minute_check(w, LOCKS - 4 * HOUR)
    assert len(w.channel.sent) == posts
    assert "Alpha" in await panel_text(w) and "1 not linked to Discord" in await panel_text(w)


async def test_whoever_got_a_base_and_is_taken_out_is_told_once(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    for _ in range(3):
        await minute_check(w)
    base, told = got(w, ALPHA)
    assert "**Alpha**" in told
    assert "you're not in round 1's lineup any more, so there's no base to set." in told
    assert len(w.channel.sent) == posts  # and no ping in the channel


@pytest.mark.parametrize(("name", "shown"), [("\u202ecilA", "cilA"), ("\u3164", "#P1"), ("*A*", r"\*A\*")])
async def test_an_odd_name_leaves_the_word_about_the_lineup_readable(db, monkeypatch, name, shown):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", lineup=(("#P1", name, 16), BRAVO))
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    assert f" **{shown}**: you're not in round 1's lineup" in got(w, ALPHA)[1]


async def test_whoever_is_taken_out_before_they_got_a_base_hears_nothing(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await minute_check(w)
    assert w.dms.calls == []


async def test_whoever_keeps_an_earlier_base_and_is_taken_out_hears_nothing(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", swap_every=2)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    w.bot.lineups["#W2"] = (BRAVO, CHARLIE)
    await minute_check(w)
    assert len(got(w, ALPHA)) == 1  # round 1's base


async def test_whoever_is_taken_out_and_has_closed_dms_isnt_pinged_in_the_channel(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", closed={101})
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await minute_check(w)
    assert len(got(w, ALPHA)) == 2 and len(w.channel.sent) == posts  # tried once, by direct message


async def test_somebody_elses_account_doesnt_tell_them_about_the_lineup(db, monkeypatch):
    """Linked, not verified, to somebody who isn't in this server: their base went to the channel."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", outsiders={101})
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    assert got(w, ALPHA) == []


async def test_a_person_with_two_accounts_is_told_which_one_is_out(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", linked={"#P1": 101, "#P2": 101})
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    *_, told = got(w, ALPHA)
    assert "Alpha" in told and "Bravo" not in told
    assert (await held(w))["Bravo"] is not None


# ------------------------------------------------------------------ and back


async def test_back_in_the_lineup_before_the_bases_went_out_they_keep_theirs(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    first = await held(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    assert await held(w) == first and w.dms.calls == []
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "draft"


async def alpha_has_set_theirs(w):
    alpha = (await rows_by_tag(w.db, w.rid))["#P1"]
    await cwl_bases.update_assignment(w.db, alpha["id"], status="set", set_at=NOW.isoformat())


@pytest.mark.parametrize("was_set", [False, True])
async def test_back_in_the_lineup_after_they_were_told_they_get_the_same_base_again(db, monkeypatch, was_set):
    """The last they heard is that there's no base to set."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    if was_set:
        await alpha_has_set_theirs(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    base, told, again = got(w, ALPHA)
    assert base == again == (await held(w))["Alpha"] and "not in round 1's lineup" in told
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert (alpha["status"], alpha["set_at"]) == ("sent", None)


@pytest.mark.parametrize("was_set", [False, True])
async def test_back_in_the_lineup_before_they_were_told_nothing_has_changed(db, monkeypatch, was_set):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    if was_set:
        await alpha_has_set_theirs(w)
    before = dict((await rows_by_tag(db, w.rid))["#P1"])
    playing(w, BRAVO, CHARLIE)
    await rounds.send_round(w.bot, w.rid, by=7)  # a leader's press finds it out, between two checks
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    after = dict((await rows_by_tag(db, w.rid))["#P1"])
    assert len(got(w, ALPHA)) == 1
    for column in ("status", "base_id", "sent_at", "set_at"):
        assert after[column] == before[column], column


async def test_back_in_the_lineup_while_the_bot_was_about_to_tell_them_they_hear_nothing(db, monkeypatch):
    """A leader's Send now finds them back in, while the minute check is busy telling others."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    await rounds.send_round(w.bot, w.rid, by=7)
    (alpha,) = await rounds._rows_to_tell(db, NOW)
    playing(w, ALPHA, BRAVO)
    await rounds.send_round(w.bot, w.rid, by=7)
    await rounds._tell_withdrawn(w.bot, alpha["id"])
    assert len(got(w, ALPHA)) == 1  # their base


async def test_back_in_the_lineup_after_closed_dms_kept_the_word_from_them_nothing_has_changed(
    db, monkeypatch
):
    """The last they heard is their base, in the channel: it isn't posted a second time."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", closed={101})
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    assert len(w.channel.sent) == posts
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "sent"


async def test_back_in_the_lineup_after_the_others_got_theirs(db, monkeypatch):
    """Taken out while the round was waiting to be sent, put back once it had gone out."""
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral")
    first = (await held(w))["Alpha"]
    playing(w, BRAVO, CHARLIE)
    await rounds.send_round(w.bot, w.rid, by=7)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    assert got(w, ALPHA) == [first]


async def test_a_leaders_pick_survives_a_swap_and_back(db, monkeypatch):
    """Even one that somebody else in the round has: that's the leader's decision."""
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    rows = await rows_by_tag(db, w.rid)
    await rounds.change_base(w.bot, w.rid, rows["#P1"]["id"], rows["#P2"]["base_id"])
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert (alpha["base_id"], alpha["reason"], alpha["status"]) == (rows["#P2"]["base_id"], "leader", "draft")


async def test_a_kept_base_is_kept_again(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", swap_every=2)
    first = (await held(w))["Alpha"]
    w.rid = await rounds.prepare_round(w.bot, event(2))
    for lineup in ((BRAVO, CHARLIE), (ALPHA, BRAVO)):
        w.bot.lineups["#W2"] = lineup
        await minute_check(w)
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert (await held(w))["Alpha"] == first
    assert (alpha["status"], alpha["reason"]) == ("kept", "kept") and len(got(w, ALPHA)) == 1


async def test_a_base_a_clanmate_has_by_now_isnt_theirs_any_more(db, monkeypatch):
    """Only two bases: Charlie, in for Alpha, has Alpha's. Alpha comes back for Bravo, and gets his."""
    w = await sent(db, monkeypatch, "Ring", "Moat")
    first = await held(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    assert await held(w) == {"Bravo": first["Bravo"], "Charlie": first["Alpha"]}
    playing(w, ALPHA, CHARLIE)
    await minute_check(w)
    assert await held(w) == {"Alpha": first["Bravo"], "Charlie": first["Alpha"]}
    assert got(w, ALPHA)[-1] == first["Bravo"]


async def test_a_kept_base_a_clanmate_was_given_meanwhile_isnt_theirs_any_more(db, monkeypatch):
    """Round 2 swaps nobody, and Charlie, in for Alpha, gets her base: with Reuse when out it's free.
    She comes back for Bravo, and gets his: nobody has a clanmate's base in a war."""
    w = await sent(db, monkeypatch, "Ring", "Moat", swap_every=2, reuse_when_out=True)
    first = await held(w)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    for lineup in ((BRAVO, CHARLIE), (ALPHA, CHARLIE)):
        w.bot.lineups["#W2"] = lineup
        await minute_check(w)
    assert await held(w) == {"Alpha": first["Bravo"], "Charlie": first["Alpha"]}


async def test_a_swap_because_a_clanmate_has_the_base_by_now_blames_no_three_star(db, monkeypatch):
    """Only 3-starred bases are swapped, and nobody's was. Alpha comes back when Charlie has her base, and
    waits for another one until a leader adds some and presses Re-pick."""
    w = await sent(db, monkeypatch, "Ring", "Moat", reuse_when_out=True, only_three_starred=True)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    for lineup in ((BRAVO, CHARLIE), (ALPHA, BRAVO, CHARLIE)):
        w.bot.lineups["#W2"] = lineup
        await minute_check(w)
    assert (await rows_by_tag(db, w.rid))["#P1"]["reason"] == "paused"
    await add_bases(db, "Spiral", "Tower")
    await rounds.repick_round(w.bot, w.rid)
    await rounds.send_round(w.bot, w.rid, by=7)
    assert "Time to swap: here's a fresh base." in w.dms.to(101)[-1].embed.description


async def charlie_gets_alphas_base(db, monkeypatch, *, leader=False):
    """Rounds 2 and 3 swap nobody. Alpha sits round 2 out, and Charlie, who plays in it, gets her base: from
    the bot, as it's free with Reuse when out, or from a ``leader``. Then there's a new base, Spiral."""
    names = ("Ring", "Moat", "Wall") if leader else ("Ring", "Moat")
    w = await sent(db, monkeypatch, *names, swap_every=3, reuse_when_out=True)
    first = await held(w)
    w.rid = await rounds.prepare_round(w.bot, event(2, (BRAVO, CHARLIE)))
    if leader:
        rows = await rows_by_tag(db, w.rid)
        ids = {b["name"]: b["id"] for b in await bases.all_bases(db, 1)}
        await rounds.change_base(w.bot, w.rid, rows["#P3"]["id"], ids[first["Alpha"]])
    await rounds.send_round(w.bot, w.rid, by=7)
    assert await held(w) == {"Bravo": first["Bravo"], "Charlie": first["Alpha"]}
    await add_bases(db, "Spiral")
    return w, first


async def test_a_base_handed_on_while_its_player_sat_out_isnt_shared(db, monkeypatch):
    """Both play round 3: Alpha gets another base, as Charlie set hers only yesterday."""
    w, first = await charlie_gets_alphas_base(db, monkeypatch)
    w.rid = await rounds.prepare_round(w.bot, event(3, (ALPHA, BRAVO, CHARLIE)))
    assert await held(w) == {"Alpha": "Spiral", "Bravo": first["Bravo"], "Charlie": first["Alpha"]}
    rows = await rows_by_tag(db, w.rid)
    assert [rows[tag]["reason"] for tag in ("#P1", "#P2", "#P3")] == ["schedule", "kept", "kept"]


async def test_a_base_handed_on_within_a_round_isnt_shared_in_the_next(db, monkeypatch):
    """Alpha has set her base when Charlie comes in for her, and there's no other one for him."""
    w = await sent(db, monkeypatch, "Ring", "Moat", swap_every=3)
    first = await held(w)
    await alpha_has_set_theirs(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    assert await held(w) == {"Bravo": first["Bravo"], "Charlie": first["Alpha"]}
    await add_bases(db, "Spiral")
    w.rid = await rounds.prepare_round(w.bot, event(2, (ALPHA, BRAVO, CHARLIE)))
    assert await held(w) == {"Alpha": "Spiral", "Bravo": first["Bravo"], "Charlie": first["Alpha"]}


async def test_whoever_comes_in_later_doesnt_share_a_base_that_was_handed_on(db, monkeypatch):
    """Alpha plays round 3 with her old base. Charlie comes in for Bravo, and gets another one."""
    w, first = await charlie_gets_alphas_base(db, monkeypatch)
    w.rid = await rounds.prepare_round(w.bot, event(3, (ALPHA, BRAVO)))
    w.bot.lineups["#W3"] = (ALPHA, CHARLIE)
    await minute_check(w)
    assert await held(w) == {"Alpha": first["Alpha"], "Charlie": "Spiral"}


async def test_picking_again_starts_with_whoever_shares_a_base_that_was_handed_on(db, monkeypatch):
    """Everybody's swap in round 4 is paused, as there are no more bases. The only new one goes to Alpha,
    whose base Charlie has since round 2, and not to Bravo, who has had his just as long."""
    w = await sent(db, monkeypatch, "Ring", "Moat", swap_every=3, reuse_when_out=True)
    first = await held(w)
    w.rid = await rounds.prepare_round(w.bot, event(2, (BRAVO, CHARLIE)))
    await rounds.send_round(w.bot, w.rid, by=7)
    w.rid = await rounds.prepare_round(w.bot, event(4, (BRAVO, ALPHA, CHARLIE)))
    assert await held(w) == {"Alpha": first["Alpha"], "Bravo": first["Bravo"], "Charlie": first["Alpha"]}
    await add_bases(db, "Spiral")
    await rounds.repick_round(w.bot, w.rid)
    assert await held(w) == {"Alpha": "Spiral", "Bravo": first["Bravo"], "Charlie": first["Alpha"]}


async def test_a_base_a_leader_handed_on_stays_with_both(db, monkeypatch):
    w, first = await charlie_gets_alphas_base(db, monkeypatch, leader=True)
    w.rid = await rounds.prepare_round(w.bot, event(3, (ALPHA, BRAVO, CHARLIE)))
    now = await held(w)
    assert now["Alpha"] == now["Charlie"] == first["Alpha"]


async def test_a_base_two_players_have_on_purpose_survives_a_swap_and_back(db, monkeypatch):
    """A leader gave Alpha the base that Bravo has in round 1, and round 2 swaps nobody."""
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False, swap_every=2)
    rows = await rows_by_tag(db, w.rid)
    await rounds.change_base(w.bot, w.rid, rows["#P1"]["id"], rows["#P2"]["base_id"])
    await rounds.send_round(w.bot, w.rid, by=7)
    both = await held(w)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    for lineup in ((BRAVO, CHARLIE), (ALPHA, BRAVO)):
        w.bot.lineups["#W2"] = lineup
        await minute_check(w)
    assert await held(w) == both == dict.fromkeys(("Alpha", "Bravo"), both["Bravo"])


# ------------------------------------------------------------------ which base


async def test_the_last_fresh_base_is_not_given_twice(db, monkeypatch):
    """Three bases, and two players come in one after the other for the third one."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, CHARLIE, DELTA)
    await minute_check(w)
    now = await held(w)
    assert now["Charlie"] == "Spiral" and now["Delta"] in {"Ring", "Moat"}


async def test_a_newcomer_never_reuses_the_base_a_clanmate_is_swapping_from(db, monkeypatch):
    """Round 2 swaps everybody. The bases of round 1 may be used again when no fresh one is left, but
    the clanmates still have them."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", "Box", reuse_when_out=True)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    w.bot.lineups["#W2"] = (ALPHA, BRAVO, CHARLIE)
    await minute_check(w)
    now = await held(w)
    assert {now["Alpha"], now["Bravo"]} == {"Spiral", "Box"} and now["Charlie"] is None


async def test_a_newcomer_leaves_the_base_of_whoever_went_out_alone_if_they_can(db, monkeypatch):
    """So that a player who is taken out and put back in finds it free."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    first = await held(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    playing(w, ALPHA, CHARLIE)
    await minute_check(w)
    assert await held(w) == {"Alpha": first["Alpha"], "Charlie": "Spiral"}


async def test_picking_again_leaves_the_base_of_whoever_went_out_alone(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", "Box", auto_send=False)
    first = await held(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await rounds.repick_round(w.bot, w.rid)
    playing(w, ALPHA, BRAVO)
    await minute_check(w)
    assert (await held(w))["Alpha"] == first["Alpha"]


async def test_a_three_star_swap_leaves_the_base_of_whoever_went_out_alone(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", "Box", only_three_starred=True)
    w.rid = await rounds.prepare_round(w.bot, event(2, (ALPHA, BRAVO, CHARLIE)))
    assert (await held(w))["Charlie"] == "Spiral"
    w.bot.lineups["#W2"] = (ALPHA, BRAVO)
    await minute_check(w)
    assert await rounds.on_three_star(w.bot, war(1), attack("#P1"), w.now)
    assert (await held(w))["Alpha"] == "Box"


async def test_no_base_left_for_the_newcomer_is_said_once(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat")
    playing(w, ALPHA, BRAVO, ("#P3", "Charlie", 15))
    for _ in range(3):
        await minute_check(w)
    (notice,) = notices(w.channel)
    assert "No fresh bases left for **TH15**. 1 TH15 player has no base for this round." in notice
    assert "Charlie" in await panel_text(w)
    assert got(w, CHARLIE) == []


async def test_the_leaders_already_know_that_a_town_hall_is_out_of_bases(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", auto_send=False)
    assert len(notices(w.channel)) == 1  # Bravo got none
    for lineup in ((ALPHA, BRAVO, CHARLIE), (ALPHA, CHARLIE), (ALPHA, BRAVO)):
        playing(w, *lineup)
        await minute_check(w)
        assert set((await held(w)).values()) == {"Ring", None}
    assert len(notices(w.channel)) == 1


# ------------------------------------------------------------------ when it looks


async def test_no_answer_from_the_game_changes_nothing(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral")
    before = await held(w)
    w.bot.lineups.clear()
    await minute_check(w, NOW + 4 * HOUR)
    assert await held(w) == before
    assert len(got(w, ALPHA)) == len(got(w, BRAVO)) == 1


async def test_a_game_that_takes_too_long_doesnt_hold_the_bases_up(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat")
    monkeypatch.setattr(rounds, "LOOK_SECONDS", 0.01)

    async def forever(clan_tag, war_tag):
        await asyncio.sleep(60)

    w.bot.collector.cwl_lineup_in_preparation = forever
    assert (await asyncio.wait_for(rounds.send_round(w.bot, w.rid, by=7), 30)).sent == 2


async def test_clans_dont_wait_for_each_others_lineups(db, monkeypatch):
    """Else a game that doesn't answer would hold the minute check up once for every clan."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    await db.add_guild_clan(1, "#D")
    await cwl_bases.save_settings(db, 1, "#D", await cwl_bases.get_settings(db, 1, "#C"), by=7)
    await rounds.prepare_round(w.bot, event(clan="#D"))
    monkeypatch.setattr(rounds, "LOOK_SECONDS", 5)
    both_asked = asyncio.Barrier(2)

    async def answer(clan_tag, war_tag):
        await both_asked.wait()
        return (BRAVO, CHARLIE)

    w.bot.collector.cwl_lineup_in_preparation = answer
    await minute_check(w)
    assert set(await held(w)) == {"Bravo", "Charlie"}


async def test_a_look_that_fails_doesnt_hold_the_bases_up(db, monkeypatch, caplog):
    w = await drafted(db, monkeypatch, "Ring", "Moat")

    async def broken(clan_tag, war_tag):
        raise RuntimeError("boom")

    w.bot.collector.cwl_lineup_in_preparation = broken
    assert (await rounds.send_round(w.bot, w.rid, by=7)).sent == 2
    assert any("boom" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)


async def test_the_lineup_is_looked_at_every_half_hour_and_every_five_minutes_at_the_end(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat")

    async def looks(start, minutes):
        w.bot.looked_up.clear()
        for n in range(minutes):
            await minute_check(w, start + n * MINUTE)
        return len(w.bot.looked_up)

    assert await looks(NOW + HOUR, 60) == 2
    assert await looks(LOCKS - HOUR, 60) == 12
    assert await looks(LOCKS, 60) == 0


async def test_after_a_send_the_lineup_is_soon_looked_at_again(db, monkeypatch):
    """The game's answers can be up to ten minutes old: Alpha was out already at the send."""
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    await minute_check(w)
    await rounds.send_round(w.bot, w.rid, by=7)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w, w.now + 11 * MINUTE)
    assert got(w, CHARLIE) == ["Spiral"]


async def test_without_an_answer_it_looks_again_the_next_minute(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    w.bot.lineups.clear()  # the game is down
    await minute_check(w, NOW + HOUR)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w, NOW + HOUR + MINUTE)
    assert got(w, CHARLIE) == ["Spiral"]


async def test_without_an_answer_at_the_send_it_looks_again_the_next_minute(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral", auto_send=False)
    await minute_check(w)
    w.bot.lineups.clear()  # the game is down
    await rounds.send_round(w.bot, w.rid, by=7)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w, w.now + MINUTE)
    assert got(w, CHARLIE) == ["Spiral"]


async def test_a_clan_turned_off_isnt_looked_at(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    settings = await cwl_bases.get_settings(db, 1, "#C")
    await cwl_bases.save_settings(db, 1, "#C", replace(settings, enabled=False), by=7)
    w.bot.looked_up.clear()
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    assert w.bot.looked_up == [] and got(w, CHARLIE) == []


async def test_no_reminder_for_whoever_was_taken_out_a_moment_ago(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    await minute_check(w, LOCKS - timedelta(hours=4, minutes=5))  # looked at: nothing has changed
    playing(w, BRAVO, CHARLIE)
    w.dms.calls.clear()
    await minute_check(w, LOCKS - timedelta(hours=4))
    reminded = [c.user_id for c in w.dms.calls if "Reminder" in (c.embed.description or "")]
    assert reminded == [102]
    assert "Reminder" not in "".join(got(w, ALPHA)) and len(got(w, ALPHA)) == 1  # that they're out


async def test_nobody_is_told_after_the_lock(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    await rounds.send_round(w.bot, w.rid, by=7)  # found out, and not told yet
    await minute_check(w, LOCKS)
    assert len(got(w, ALPHA)) == 1


# ------------------------------------------------------------------ at the same moment, and restarts


async def test_send_now_at_the_moment_it_goes_out_by_itself(db, monkeypatch):
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    w.now = NOW + 4 * HOUR
    await asyncio.gather(rounds.tick(w.bot, w.now), rounds.send_round(w.bot, w.rid, by=7))
    assert (len(got(w, ALPHA)), len(got(w, BRAVO)), len(got(w, CHARLIE))) == (0, 1, 1)
    assert len(summaries(w.channel)) == 1


async def test_send_now_at_the_moment_a_swap_is_found_out(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)
    w.now = NOW + HOUR
    await asyncio.gather(rounds.tick(w.bot, w.now), rounds.send_round(w.bot, w.rid, by=7))
    await minute_check(w, w.now + MINUTE)
    assert (len(got(w, ALPHA)), len(got(w, BRAVO)), len(got(w, CHARLIE))) == (2, 1, 1)


def restarted(w):
    """The bot's next run on the same database: nothing of the last one is in memory."""
    rounds._locks.clear()
    rounds._unpublished.clear()
    rounds._looked.clear()
    lineups = w.bot.lineups
    w.bot = Bot(w.db, [w.channel])
    w.bot.lineups = lineups


@pytest.mark.parametrize("user", [101, 103])
async def test_what_a_restart_cuts_off_goes_out_afterwards(db, monkeypatch, user):
    """The bot stops while it sends Charlie his base, or tells Alpha that she's out."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    dms, playing_now = w.dms, (BRAVO, CHARLIE)
    playing(w, *playing_now)

    async def stops(bot, user_id, **kw):
        if user_id == user:
            raise asyncio.CancelledError
        return await dms(bot, user_id, **kw)

    monkeypatch.setattr(rounds, "send_dm", stops)
    with pytest.raises(asyncio.CancelledError):
        await minute_check(w)
    restarted(w)
    monkeypatch.setattr(rounds, "send_dm", dms)
    await minute_check(w, w.now + MINUTE)
    await minute_check(w, w.now + MINUTE)
    assert got(w, CHARLIE) == ["Spiral"]
    base, told = got(w, ALPHA)
    assert "not in round 1's lineup" in told


async def test_a_swap_while_the_bot_was_off_is_found_out_at_once(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    await minute_check(w)
    playing(w, BRAVO, CHARLIE)
    restarted(w)
    await minute_check(w, w.now + MINUTE)
    assert got(w, CHARLIE) == ["Spiral"] and len(got(w, ALPHA)) == 2


async def swapped_while_discord_was_down(db, monkeypatch):
    """Charlie is in for Alpha, but no direct message got through. From now on they do."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    playing(w, BRAVO, CHARLIE)

    async def down(bot, user_id, **kw):
        raise Undelivered([user_id])

    monkeypatch.setattr(rounds, "send_dm", down)
    await minute_check(w)
    monkeypatch.setattr(rounds, "send_dm", w.dms)
    return w


async def test_what_discord_couldnt_take_is_tried_again_the_next_minute(db, monkeypatch):
    w = await swapped_while_discord_was_down(db, monkeypatch)
    await minute_check(w, w.now + MINUTE)
    await minute_check(w, w.now + MINUTE)
    assert got(w, CHARLIE) == ["Spiral"] and len(got(w, ALPHA)) == 2


async def test_a_base_deleted_before_discord_could_take_it_isnt_waited_for(db, monkeypatch):
    """Else the panel would be redrawn every minute until the round locks."""
    w = await swapped_while_discord_was_down(db, monkeypatch)
    await bases.delete_base(db, (await rows_by_tag(db, w.rid))["#P3"]["base_id"])
    panel = w.channel.messages[(await cwl_bases.get_round(db, w.rid))["panel_message_id"]]
    redrawn = len(panel.edits)
    for _ in range(3):
        await minute_check(w, w.now + MINUTE)
    assert len(panel.edits) == redrawn


async def test_leaders_are_told_when_the_newcomers_base_reaches_nobody(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", closed={103})
    real = rounds.send_to_channel

    async def no_bases(bot, channel_id, *, content=None, **kw):  # they come with the player's name
        return None if content else await real(bot, channel_id, **kw)

    monkeypatch.setattr(rounds, "send_to_channel", no_bases)
    posts = len(w.channel.sent)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    (_, post), *more = w.channel.sent[posts:]
    head, still = post["embed"].description.split("\n")
    assert "Round **1**: 1 base couldn't be sent" in head  # the others have theirs
    assert "Still to send" in still and "Charlie" in still
    assert more == []


# ------------------------------------------------------------------ battle day, and the old message


async def battle_day(db, *lineup, round_no=1):
    """The round as it's stored when its battle day starts."""
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, war_type, cwl_season, cwl_round, war_tag, state) "
        "VALUES ('#C', ?, 'cwl', ?, ?, ?, 'inWar')",
        ((LOCKS - timedelta(days=1)).isoformat(), SEASON, round_no, f"#W{round_no}"),
    )
    for n, (tag, name, th) in enumerate((*lineup, ("#E1", "Enemy", 16)), 1):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (war_id, tag, name, th, n, int(tag == "#E1")),
        )
    return dict(await db.fetchone("SELECT * FROM wars WHERE id = ?", (war_id,)))


async def test_only_who_plays_uses_up_their_base(db, monkeypatch):
    """Swapped in the last minute, too late for the bot to notice."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    first = await held(w)
    assert await rounds.record_round_usage(w.bot, await battle_day(db, BRAVO, CHARLIE)) == 1
    (use,) = await bases.usage_report(db, 1, SEASON)
    assert (use["player_tag"], use["base_name"]) == ("#P2", first["Bravo"])
    assert set(await held(w)) == {"Bravo"}
    await minute_check(w, LOCKS + HOUR)
    assert len(got(w, ALPHA)) == 1  # their base: nobody writes to them now


@pytest.mark.parametrize("was_set", [False, True])
async def test_whoever_was_put_back_too_late_to_notice_and_plays_uses_up_their_base(db, monkeypatch, was_set):
    """They may have it set all the same: in round 2, a swap round, they'd get it again."""
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", "Box")
    first = await held(w)
    if was_set:
        await alpha_has_set_theirs(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await rounds.record_round_usage(w.bot, await battle_day(db, ALPHA, BRAVO))
    assert await held(w) == first
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == ("set" if was_set else "sent")
    used = {(u["player_tag"], u["base_name"]) for u in await bases.usage_report(db, 1, SEASON)}
    assert used == {("#P1", first["Alpha"]), ("#P2", first["Bravo"])}


async def test_whoever_is_on_the_list_and_was_put_back_too_late_to_notice_is_still_on_it(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", linked={})
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await rounds.record_round_usage(w.bot, await battle_day(db, ALPHA, BRAVO))
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert (alpha["status"], alpha["delivered_via"]) == ("sent", "list")


async def test_whoever_kept_their_base_and_was_put_back_too_late_to_notice_still_has_it(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral", swap_every=2)
    first = await held(w)
    w.rid = await rounds.prepare_round(w.bot, event(2))
    w.bot.lineups["#W2"] = (BRAVO, CHARLIE)
    await minute_check(w)
    await rounds.record_round_usage(w.bot, await battle_day(db, ALPHA, BRAVO, round_no=2))
    assert await held(w) == first
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "kept"


async def test_whoever_was_put_back_too_late_to_get_a_base_uses_none_up(db, monkeypatch):
    """Taken out before the bases went out."""
    w = await drafted(db, monkeypatch, "Ring", "Moat", "Spiral")
    first = await held(w)
    playing(w, BRAVO)
    await rounds.send_round(w.bot, w.rid, by=7)
    await rounds.record_round_usage(w.bot, await battle_day(db, ALPHA, BRAVO))
    assert await held(w) == {"Bravo": first["Bravo"]}
    assert [u["player_tag"] for u in await bases.usage_report(db, 1, SEASON)] == ["#P2"]


async def test_the_base_of_whoever_was_taken_out_is_fresh_again(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    first = await held(w)
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    await rounds.record_round_usage(w.bot, await battle_day(db, BRAVO, CHARLIE))
    w.rid = await rounds.prepare_round(w.bot, event(2, [DELTA]))
    assert await held(w) == {"Delta": first["Alpha"]}


async def test_whoever_had_set_their_base_still_has_it_in_the_next_round(db, monkeypatch):
    """They set it before they were taken out, and no swap is due in round 2: a clanmate who is new
    doesn't get the same one."""
    w = await sent(db, monkeypatch, "Ring", "Moat", swap_every=2)
    first = await held(w)
    await alpha_has_set_theirs(w)
    playing(w, BRAVO)
    await minute_check(w)
    w.rid = await rounds.prepare_round(w.bot, event(2, [CHARLIE, ALPHA]))
    assert await held(w) == {"Alpha": first["Alpha"], "Charlie": None}


async def test_a_base_set_before_they_were_taken_out_replaces_a_three_starred_one(db, monkeypatch):
    """Only 3-starred bases are swapped: round 1's was, round 2's was set and never attacked."""
    names = ("Ring", "Moat", "Spiral", "Box")
    w = await sent(db, monkeypatch, *names, lineup=[ALPHA], only_three_starred=True)
    await cwl_bases.update_assignment(db, (await rows_by_tag(db, w.rid))["#P1"]["id"], three_starred=1)
    w.rid = await rounds.prepare_round(w.bot, event(2, [ALPHA]))
    await rounds.send_round(w.bot, w.rid, by=7)
    second = (await held(w))["Alpha"]
    await alpha_has_set_theirs(w)
    w.bot.lineups["#W2"] = (BRAVO,)
    await minute_check(w)
    w.rid = await rounds.prepare_round(w.bot, event(3, [ALPHA]))
    assert await held(w) == {"Alpha": second}


async def test_base_set_on_an_old_message_says_they_arent_in_the_lineup(db, monkeypatch):
    w = await sent(db, monkeypatch, "Ring", "Moat", "Spiral")
    monkeypatch.setattr(rounds, "has_permission", managers)
    message = w.dms.to(101)[0]
    playing(w, BRAVO, CHARLIE)
    await minute_check(w)
    it = await press(message.view, in_dm(w.bot, 101))
    assert refusal(it).endswith(
        "This player isn't in the round's lineup any more, so there's no base to set."
    )
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "withdrawn"
    playing(w, ALPHA, BRAVO)  # put back in, the first message's button works again
    await minute_check(w)
    it = await press(message.view, in_dm(w.bot, 101))
    assert "**Set ✅**" in it.response.last("edit")["embed"].description
