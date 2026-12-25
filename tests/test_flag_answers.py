"""What a leader reads after giving a player a ban or a strike: the flag as it was saved, and whether
anybody is warned when that player joins."""

from types import SimpleNamespace as NS

import pytest
from test_closed_channels import SILENT, Bot, Channel
from test_event_to_post import used_by

from clashhero.cogs import flags as cog
from clashhero.utils.fmt import player_link

BAN, STRIKE = cog.TYPE_CHOICES
CLAN, OTHER_CLAN, ALICE = "#2PP", "#8QQ", "#2PY"
LOG = 50  # the channel of the "Flagged player joined" log
FLAGS_MANAGER = 70
SWITCH_ON = "switch on **Flagged player joined** in `/logs panel` under **Server logs**."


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
    [(Channel(LOG, SILENT), "I need Send Messages"), (Channel(99), "deleted, or hidden from me")],
)
async def test_a_ban_says_when_the_logs_channel_takes_no_posts(server, channel, why):
    await server.set_server_log(1, "flag_alert", LOG)
    text = await give(server, BAN, channel=channel)
    assert text.endswith(
        f"\n\n🚩 Nobody is warned if they join one of the clans.\n⚠️ Nothing arrives in <#50>: {why}."
    )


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
