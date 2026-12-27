"""What a leader reads after giving a player a ban or a strike (the flag as it was saved, and whether
anybody is warned when that player joins), and how they find a flag again to delete it."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_closed_channels import SILENT, Bot, Channel
from test_event_to_post import used_by

from clashhero.cogs import flags as cog
from clashhero.repos import flags as repo
from clashhero.utils.fmt import player_link
from clashhero.utils.resolve import ResolveError

BAN, STRIKE = cog.TYPE_CHOICES
CLAN, OTHER_CLAN, ALICE, NOBODY = "#2PP", "#8QQ", "#2PY", "#9LL"
LOG = 50  # the channel of the "Flagged player joined" log
FLAGS_MANAGER = 70
THE_LOG = "**Flagged player joined** in `/logs panel` under **Server logs**."
SWITCH_ON = f"switch on {THE_LOG}"


@pytest.fixture
async def server(db):
    """Server 1 with a clan, and Alice, who was in it once."""
    await db.add_guild_clan(1, CLAN)
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES (?, 'Alice', 'x')", (ALICE,))
    return db


async def joined(db, clan):
    await db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = ?", (clan, ALICE))


async def give(db, kind, *, player=ALICE, manager=True, roles=(), channel=None, **options):
    """What somebody who gives Alice a ban or a strike reads."""
    i = used_by(Bot(db, [channel or Channel(LOG)]), 9, manager=manager)
    i.user.roles = [NS(id=role) for role in roles]
    flags = cog.Flags(i.client)
    await flags.create.callback(flags, i, kind, player, **options)
    return i.response.send_message.await_args.kwargs["embed"].description


async def test_a_ban_is_shown_as_it_was_saved(server):
    lines = (await give(server, BAN, reason="Took the war loot", expiry_days=30)).split("\n")
    assert lines[:4] == [
        "✅ Ban recorded.",
        "",
        f"`#1` ⛔ **Ban** · [Alice]({player_link(ALICE)}) `{ALICE}`",
        "> Took the war loot",
    ]
    assert lines[4].startswith("-# by <@9> <t:") and " · expires <t:" in lines[4]


async def test_a_long_reason_is_shown_whole(server):
    """Lists cut it: here a typing mistake at its end has to be seen."""
    assert f"\n> {'x' * 1000}\n" in await give(server, BAN, reason="x" * 1000)


async def test_a_strike_says_what_the_active_ones_add_up_to(server):
    await joined(server, CLAN)
    await give(server, STRIKE, weight=2)
    text = await give(server, STRIKE, reason="Late", weight=3)
    assert text.startswith("✅ Strike recorded.\n\n`#2` ⚠️ **Strike ×3** · [Alice]")
    assert text.endswith("\n\n⚠️ Their active strikes add up to **5**.")


@pytest.mark.parametrize("weight", [1, 4])
async def test_a_ban_with_a_weight_says_that_it_was_left_out(server, weight):
    left_out = "⚠️ A weight only counts for strikes, so it was left out."
    text = await give(server, BAN, weight=weight)
    assert "⛔ **Ban** ·" in text and f"\n\n{left_out}\n" in text
    assert left_out not in await give(server, BAN)
    assert left_out not in await give(server, STRIKE, weight=weight)


async def test_a_ban_says_that_nobody_is_warned_while_the_log_is_off(server):
    text = await give(server, BAN)
    assert text.endswith(f"\n\n🚩 Nobody is warned if they join one of the clans: {SWITCH_ON}")


async def test_somebody_who_cant_open_the_panel_reads_who_can(server):
    await server.set_guild_setting(1, "flags_manager_role", FLAGS_MANAGER)
    text = await give(server, BAN, manager=False, roles=[FLAGS_MANAGER])
    assert text.endswith(
        f"\n🚩 Nobody is warned if they join one of the clans: a bot manager can {SWITCH_ON}"
    )
    await server.set_server_log(1, "flag_alert", 99)  # its channel was deleted
    text = await give(server, BAN, manager=False, roles=[FLAGS_MANAGER])
    assert text.endswith(f" hidden from me.\nA bot manager can pick another channel for {THE_LOG}")


async def test_a_ban_says_where_a_warning_is_posted(server):
    """One channel for the whole server, wherever the clans' own logs go."""
    await server.add_guild_clan(1, OTHER_CLAN)
    for clan, channel in ((CLAN, 60), (OTHER_CLAN, 61)):
        await server.set_clan_log(1, clan, "join_leave", channel)
    await server.set_server_log(1, "flag_alert", LOG)
    await server.set_server_log(2, "flag_alert", 62)
    text = await give(server, BAN)
    assert text.endswith("\n\n🚩 If they join one of the clans, it's posted in <#50>.")


@pytest.mark.parametrize(
    ("channel", "why"),
    [
        (Channel(LOG, SILENT), "I need Send Messages."),
        (Channel(99), f"deleted, or hidden from me.\nPick another channel for {THE_LOG}"),
    ],
)
async def test_a_ban_says_when_the_logs_channel_takes_no_posts(server, channel, why):
    await server.set_server_log(1, "flag_alert", LOG)
    text = await give(server, BAN, channel=channel)
    assert text.endswith(
        f"\n\n🚩 Nobody is warned if they join one of the clans.\n⚠️ Nothing arrives in <#50>: {why}"
    )


async def test_an_archived_thread_isnt_taken_for_a_deleted_channel(server, monkeypatch):
    """The bot doesn't know it, but it's there: what's missing is a permission, not another channel."""
    await server.set_server_log(1, "flag_alert", LOG)

    async def fetch_channel(self, channel_id):
        return Channel(LOG, SILENT)

    monkeypatch.setattr(Bot, "fetch_channel", fetch_channel)
    text = await give(server, BAN, channel=Channel(99))
    assert text.endswith("⚠️ Nothing arrives in <#50>: I need Send Messages.")


async def test_without_clans_nobody_is_warned(db):
    await db.set_server_log(1, "flag_alert", LOG)
    text = await give(db, BAN)
    assert text.endswith(
        "\n\n🚩 Nobody is warned if they join: no clans are linked to this server yet. Use `/setup clan`."
    )


async def test_a_ban_of_a_member_is_about_their_coming_back(server):
    await joined(server, CLAN)
    assert "warned if they join one of the clans again: switch on" in await give(server, BAN)
    await server.set_server_log(1, "flag_alert", LOG)
    assert "🚩 If they join one of the clans again, it's posted in" in await give(server, BAN)


async def test_a_strike_says_who_is_warned_only_if_the_player_isnt_a_member(server):
    await server.set_server_log(1, "flag_alert", LOG)
    await joined(server, CLAN)
    assert "🚩" not in await give(server, STRIKE)
    for clan in (OTHER_CLAN, None):  # in somebody else's clan, or in none
        await joined(server, clan)
        text = await give(server, STRIKE)
        assert text.endswith("**.\n🚩 If they join one of the clans, it's posted in <#50>.")


# ------------------------------------------------------------------ /flag delete


async def flag(db, kind, reason=None, *, player=ALICE, server=1, days_ago=0, **options):
    """A flag that Alice got before."""
    then = datetime.now(UTC) - timedelta(days=days_ago)
    return await repo.create_flag(db, server, player, kind, reason, 9, then, **options)


async def offered(db, typed="", *, manager=True, roles=()):
    """The flags Discord lists while somebody types in /flag delete: what they read, what it stands for."""
    i = used_by(Bot(db), 9, manager=manager)
    i.user.roles = [NS(id=role) for role in roles]
    choices = await cog.Flags.delete._params["flag_id"].autocomplete(i, typed)
    return {choice.name: choice.value for choice in choices}


async def test_flags_are_offered_newest_first(server):
    await flag(server, "ban", "Took the war loot")
    await flag(server, "strike", "Missed both war attacks", weight=2)
    await flag(server, "strike", player=NOBODY)
    assert list((await offered(server)).items()) == [
        (f"#3 · Strike · {NOBODY}", "3"),
        ("#2 · Strike ×2 · Alice · Missed both war attacks", "2"),
        ("#1 · Ban · Alice · Took the war loot", "1"),
    ]


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("ali", ["3", "1"]),
        ("#2py", ["3", "1"]),
        ("WAR", ["2", "1"]),
        ("strike alice", ["3"]),
        ("ban", ["1"]),
        (" #2 ", ["2", "3", "1"]),  # the number first, then the tags with it in
        ("bob", []),
    ],
)
async def test_a_flag_is_found_by_player_tag_reason_or_number(server, typed, found):
    await flag(server, "ban", "Took the war loot")
    await flag(server, "strike", "Late to the war", player=NOBODY)
    await flag(server, "strike", "Insults")
    assert list((await offered(server, typed)).values()) == found


async def test_of_many_flags_the_newest_25_are_offered_and_the_rest_found(server):
    for n in range(1, 31):
        await flag(server, "strike", player=NOBODY if n <= 5 else ALICE, days_ago=30 - n)
    assert list((await offered(server)).values()) == [str(n) for n in range(30, 5, -1)]
    assert list((await offered(server, NOBODY)).values()) == ["5", "4", "3", "2", "1"]


async def test_expired_flags_are_offered_last(server):
    await flag(server, "ban", "Took the war loot", days_ago=9)
    await flag(server, "ban", "Insults", days_ago=5, expiry_days=2)
    assert list(await offered(server)) == [
        "#1 · Ban · Alice · Took the war loot",
        "#2 · Ban (expired) · Alice · Insults",
    ]


async def test_a_long_reason_is_cut_to_what_discord_takes_and_still_found_by_its_end(server):
    await flag(server, "strike", "Late to the war " * 9 + "again")
    [name] = await offered(server, "again")
    assert len(name) == 100 and name.startswith("#1 · Strike · Alice · Late") and name.endswith("…")


async def test_a_picked_flag_is_still_offered_when_its_text_is_opened_again(server):
    await flag(server, "ban", "Insults", days_ago=2, expiry_days=1)
    await flag(server, "strike", "Late to the war " * 9)
    for name, number in (await offered(server)).items():
        assert await offered(server, name) == {name: number}


async def test_another_servers_flags_are_never_offered(server):
    await flag(server, "ban", "Took the war loot", server=2)
    for typed in ("", "alice", "1", "loot"):
        assert await offered(server, typed) == {}


async def test_only_people_who_may_delete_flags_are_offered_any(server):
    """They show the reasons."""
    await server.set_guild_setting(1, "flags_manager_role", FLAGS_MANAGER)
    await flag(server, "ban", "Took the war loot")
    assert await offered(server, manager=False) == {}
    assert await offered(server, "alice", manager=False, roles=[71]) == {}
    assert len(await offered(server, manager=False, roles=[FLAGS_MANAGER])) == 1


async def delete(db, flag_id):
    """What a manager reads who deletes this flag."""
    i = used_by(Bot(db), 9, manager=True)
    flags = cog.Flags(i.client)
    await flags.delete.callback(flags, i, flag_id)
    return i.response.send_message.await_args.kwargs["embed"].description


@pytest.mark.parametrize("typed", ["1", "#1", " 1 "])
async def test_the_answer_shows_the_flag_that_was_deleted(server, typed):
    reason = "Missed both war attacks " * 40
    await flag(server, "strike", reason, weight=2, expiry_days=30)
    await flag(server, "ban")
    lines = (await delete(server, typed)).split("\n")
    assert lines[:4] == [
        "✅ Strike deleted.",
        "",
        f"`#1` ⚠️ **Strike ×2** · [Alice]({player_link(ALICE)}) `{ALICE}`",
        f"> {reason}",
    ]
    assert lines[4].startswith("-# by <@9> <t:") and " · expires <t:" in lines[4]
    assert list((await offered(server)).values()) == ["2"]


@pytest.mark.parametrize("typed", ["99", "#99", "0", "9" * 30])
async def test_an_unknown_number_deletes_nothing(server, typed):
    await flag(server, "ban")
    number = typed.lstrip("#")
    with pytest.raises(ResolveError, match=f"^No flag `#{number}` in this server. See `/flag list`.$"):
        await delete(server, typed)
    assert len(await offered(server)) == 1


async def test_another_servers_flag_cant_be_deleted(server):
    there = await flag(server, "ban", server=2)
    with pytest.raises(ResolveError, match="No flag `#1` in this server"):
        await delete(server, str(there))
    assert await repo.get_flag(server, 2, there)


@pytest.mark.parametrize("typed", ["Alice", "#", "-1", "1.0", "²"])
async def test_a_name_typed_without_picking_a_flag_deletes_nothing(server, typed):
    await flag(server, "ban")
    with pytest.raises(ResolveError, match="^Pick a flag from the list in the `flag_id` option"):
        await delete(server, typed)
    assert len(await offered(server)) == 1


async def test_a_flag_that_two_people_delete_at_once_is_deleted_once(server):
    await flag(server, "ban")
    answers = await asyncio.gather(delete(server, "1"), delete(server, "1"), return_exceptions=True)
    [refused] = [answer for answer in answers if isinstance(answer, ResolveError)]
    [done] = [answer for answer in answers if answer is not refused]
    assert str(refused).startswith("No flag `#1` in this server.") and done.startswith("✅ Ban deleted.")


async def test_nobody_else_sees_the_answers(server):
    """They show the reason."""
    i = used_by(Bot(server), 9, manager=True)
    flags = cog.Flags(i.client)
    await flags.create.callback(flags, i, BAN, ALICE, reason="Took the war loot")
    await flags.delete.callback(flags, i, "1")
    await flags.create.callback(flags, i, STRIKE, ALICE, reason="Late", dm=True)
    ways = (i.response.send_message, i.response.defer, i.followup.send)
    private = [answer.kwargs["ephemeral"] for way in ways for answer in way.await_args_list]
    assert private == [True] * 4
