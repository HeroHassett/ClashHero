"""/debug for managers: every channel the bot posts in and every role it gives, not only the channel the
command is used in."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

import discord
import pytest
from test_autoroles import ELDER, LEADER, MEMBER, OWN, Server
from test_channel_checks import without
from test_closed_channels import (
    ARCHIVED,
    CLAN,
    CLOSED,
    DELETED,
    FINE,
    Bot,
    Channel,
    alert,
    board,
    live_message,
    log,
    reminder,
    server_log,
)
from test_cwl_bases_service import add_bases, add_image
from test_roster_flows import FUTURE, FakeInteraction

from clashhero.cogs import _base
from clashhero.cogs import setup as setup_cog
from clashhero.repos import autoroles, cwl_bases, legends, push_events, requirements, rosters
from clashhero.repos import bases as base_repo
from clashhero.repos.push_rules import PushEvent
from clashhero.utils.seasons import game_season

HERE = 40
FIX = "Give the ClashHero role what's missing in that channel's settings, or in its category's."
AGAIN = (
    "Then run `/debug` again: without View Channel or Send Messages, Discord doesn't show what else is "
    "missing."
)


@pytest.fixture
async def bot(db, monkeypatch):
    """Run by a manager, in #bots."""

    async def is_manager(interaction, *capabilities):
        return True

    monkeypatch.setattr(setup_cog, "has_permission", is_manager)
    await db.add_guild_clan(1, CLAN)
    return Bot(db, [Channel(FINE), Channel(CLOSED, without("send_messages")), Channel(HERE)])


async def debug(bot, server=None, here=None) -> dict[str, list[str]]:
    """/debug's answer, as {field name: its lines}. A field that goes on in others is put together."""
    channel = bot.channels[HERE]
    channel.name, channel.perms = "bots", discord.Permissions.all() if here is None else here
    it = FakeInteraction(bot, guild=server or Server(), channel=channel)
    cog = setup_cog.Setup(bot)
    await cog.debug.callback(cog, it)
    fields: dict[str, list[str]] = {}
    for _, _, kw in it.response.calls:
        for embed in kw.get("embeds") or [kw["embed"]]:
            for f in embed.fields:
                assert len(f.value) <= 1024
                fields.setdefault(f.name.removesuffix(" (cont.)"), []).extend(f.value.split("\n"))
    return fields


async def posts(bot) -> list[str]:
    return (await debug(bot)).get("Where ClashHero posts", [])


# ------------------------------------------------------------------ everything that posts


async def roster(db, channel):
    rid = await rosters.create_roster(db, 1, CLAN, f"War {channel}")
    await rosters.update_roster(db, rid, channel_id=channel, message_id=500)


async def roster_ping(db, channel):
    rid = await rosters.create_roster(db, 1, CLAN, f"CWL {channel}", start_time=FUTURE)
    await rosters.set_autoping(db, rid, start_hours=2, channel_id=channel)


async def base(db, channel, *, picture=True):
    [base_id] = await add_bases(db, f"Ring {channel}")
    await base_repo.update_base(db, base_id, channel_id=channel, message_id=500)
    if picture:
        await add_image(db, base_id)


async def cwl_base(db, channel):
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=channel)
    await cwl_bases.save_settings(db, 1, CLAN, on, by=7)


async def requirement_reports(db, channel):
    now = datetime.now(UTC)
    await requirements.save_rules(db, 1, CLAN, {"wars": 4}, 7, now)
    await requirements.set_channel(db, 1, CLAN, channel, 7, now)


async def legend_board(db, channel):
    await db.upsert_live_message(1, "legend_board", "", channel)


async def push_event(db, standings, leaders):
    event = PushEvent(None, 1, CLAN, game_season(), 14, (), (), standings, leaders)
    return await push_events.create_event(db, event, [("#P1", "Alice")], 7, datetime.now(UTC))


async def standings(db, channel):
    await push_event(db, channel, FINE)


async def leaders_post(db, channel):
    await push_event(db, FINE, channel)


async def push_winners(db, channel):
    """Posted there before the standings moved to another channel; a later correction goes there."""
    await push_events.set_state(db, await push_event(db, FINE, FINE), winners_channel_id=channel)


EVERYTHING = {
    "1 log": log,
    "1 server log": server_log,
    "1 live message": live_message,
    "1 live message (the legend board)": legend_board,
    "1 reminder": reminder,
    "1 scheduled board": board,
    "1 roster": roster,
    "1 roster ping": roster_ping,
    "1 base layout": base,
    "CWL bases": cwl_base,
    "requirement reports": requirement_reports,
    "1 legend alert": alert,
    "1 push event": standings,
    "1 push event (the leaders' results)": leaders_post,
    "1 push event (the winners)": push_winners,
}


@pytest.mark.parametrize("what", EVERYTHING)
async def test_a_closed_channel_is_named_with_what_is_missing_and_what_posts_there(db, bot, what):
    await EVERYTHING[what](db, CLOSED)
    lines = await posts(bot)
    named = what.split(" (")[0]
    assert lines[0] == f"❌ <#{CLOSED}> · **Send Messages** missing · {named}"
    assert lines[-1] == f"{FIX} {AGAIN}"


async def test_what_posts_in_a_channel_is_counted(db, bot):
    await log(db, CLOSED)
    await db.set_clan_log(1, CLAN, "upgrades", CLOSED)
    await live_message(db, CLOSED)
    await reminder(db, CLOSED)
    await reminder(db, CLOSED)
    await log(db, FINE)
    assert await posts(bot) == [
        f"❌ <#{CLOSED}> · **Send Messages** missing · 2 logs, 1 live message, 2 reminders",
        "✅ 1 more channel fine",
        f"{FIX} {AGAIN}",
    ]


async def test_nothing_is_missed_that_isnt_needed(db, bot):
    """Reminders and roster pings are plain text; only bases have a picture, and not all of them."""
    bot.channels[CLOSED].perms = without("embed_links", "attach_files")
    await reminder(db, CLOSED)
    await roster_ping(db, CLOSED)
    assert await posts(bot) == ["1 channel good ✅"]
    await log(db, CLOSED)
    await base(db, CLOSED, picture=False)
    assert await posts(bot) == [
        f"❌ <#{CLOSED}> · **Embed Links** missing · 1 log, 1 base layout",
        FIX,
    ]
    await add_image(db, 1)
    assert (await posts(bot))[0] == (
        f"❌ <#{CLOSED}> · **Embed Links** and **Attach Files** missing · 1 log, 1 base layout"
    )
    bot.channels[CLOSED].perms = without("attach_files")
    assert (await posts(bot))[0] == f"❌ <#{CLOSED}> · **Attach Files** missing · 1 base layout"


async def test_the_attack_reminder_of_a_legend_alert_has_a_picture(db, bot):
    """The alerts themselves arrive without that right."""
    bot.channels[CLOSED].perms = without("attach_files")
    await alert(db, CLOSED)
    assert await posts(bot) == ["1 channel good ✅"]
    await alert(db, CLOSED, reminder=True)
    assert (await posts(bot))[0] == f"❌ <#{CLOSED}> · **Attach Files** missing · 1 legend reminder"


async def test_all_channels_good(db, bot):
    await log(db, FINE)
    await log(db, ARCHIVED)  # an archived thread, which only Discord still knows
    await alert(db, 0)  # by direct message
    await roster(db, None)  # not posted
    assert await posts(bot) == ["All 2 channels good ✅"]


async def test_a_deleted_channel(db, bot):
    await log(db, DELETED)
    await log(db, FINE)
    assert await posts(bot) == [
        f"❌ <#{DELETED}> · deleted, or hidden from me · 1 log",
        "✅ 1 more channel fine",
    ]


async def test_a_channel_discord_says_nothing_about_isnt_called_fine(db, bot):
    async def trouble(channel_id):
        raise OSError

    bot.fetch_channel = trouble
    await log(db, FINE)
    await log(db, ARCHIVED)
    assert await posts(bot) == [
        "⚠️ 1 channel not checked: Discord didn't answer in time.",
        "✅ 1 more channel fine",
    ]


async def test_many_closed_channels_are_all_named(db, bot):
    for n in range(100, 160):
        bot.channels[n] = Channel(n, without("view_channel"))
        await reminder(db, n)
    lines = await posts(bot)
    assert [line.split(" ")[1] for line in lines[:-1]] == [f"<#{n}>" for n in range(100, 160)]


async def test_a_push_event_that_is_over_posts_nothing_more(db, bot):
    await standings(db, CLOSED)
    await db.execute("UPDATE push_events SET season_id = '2025-09-08'")
    assert await posts(bot) == []


async def test_what_rests_since_its_clan_was_taken_off_the_server_posts_nothing(db, bot):
    await reminder(db, CLOSED)
    await board(db, CLOSED)  # for all clans, and that is the only one
    await requirement_reports(db, CLOSED)
    assert "1 reminder, 1 scheduled board, requirement reports" in (await posts(bot))[0]
    await db.remove_guild_clan(1, CLAN)
    assert await posts(bot) == []


async def test_requirements_need_no_channel_while_nothing_of_them_is_posted(db, bot):
    """All their posts are switched off, or the rules are gone."""
    await requirement_reports(db, CLOSED)
    now = datetime.now(UTC)
    await requirements.set_posts(db, 1, CLAN, {"joins"}, 7, now)
    assert "requirement reports" in (await posts(bot))[0]
    await requirements.set_posts(db, 1, CLAN, set(), 7, now)
    assert await posts(bot) == []
    await requirements.set_posts(db, 1, CLAN, {"joins"}, 7, now)
    await requirements.save_rules(db, 1, CLAN, {"wars": None}, 7, now)
    assert await posts(bot) == []


async def test_other_servers_arent_named(db, bot):
    await db.set_clan_log(2, CLAN, "donations", CLOSED)
    await legends.add_subscription(
        db, guild_id=2, user_id=7, player_tag="#2QQ", channel_id=CLOSED, created_by=7
    )
    assert await posts(bot) == []


# ------------------------------------------------------------------ here


async def test_only_what_is_really_missing_here_is_named(db, bot):
    """Discord takes the others away with it, so nobody can tell which of them are missing too."""
    for denied, named in (("view_channel", "View Channel"), ("send_messages", "Send Messages")):
        fields = await debug(bot, here=without(denied))
        assert fields["In #bots"] == [
            "Missing:",
            f"❌ **{named}** (every post)",
            "Give the ClashHero role this permission in the channel's settings. Then run `/debug` again: "
            "without it, Discord doesn't show what else is missing.",
        ]
    fields = await debug(bot, here=without("embed_links", "attach_files"))
    assert fields["In #bots"] == [
        "Missing:",
        "❌ **Embed Links** (every post)",
        "❌ **Attach Files** (image cards)",
        "Give the ClashHero role these permissions in the channel's settings.",
    ]


async def test_to_run_it_again_is_said_once(db, bot):
    await log(db, CLOSED)
    fields = await debug(bot, here=without("send_messages"))
    assert "again" in fields["In #bots"][-1]
    assert fields["Where ClashHero posts"][-1] == FIX


# ------------------------------------------------------------------ the roles it gives


async def test_a_role_above_the_bots_own_is_named(db, bot):
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    rid = await rosters.create_roster(db, 1, CLAN, "CWL", role_id=ELDER)
    assert (await debug(bot))["Roles it gives"] == ["All 2 roles good ✅"]
    await rosters.update_roster(db, rid, role_id=LEADER)
    assert (await debug(bot))["Roles it gives"] == [
        f"❌ I can't give <@&{LEADER}>: it's above my own role <@&{OWN}>. Move my role above it in Server "
        "Settings, Roles, then try again."
    ]


async def test_the_roles_of_a_clan_that_was_taken_off_the_server_arent_given(db, bot):
    await autoroles.set_mapping(db, 1, "clan_role", CLAN, "leader", LEADER)
    assert "above my own role" in (await debug(bot))["Roles it gives"][0]
    await db.remove_guild_clan(1, CLAN)
    assert "Roles it gives" not in await debug(bot)


async def test_autoroles_with_a_role_that_was_deleted_are_counted(db, bot):
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    await autoroles.set_mapping(db, 1, "town_hall", "", "17", 90)  # a role the server doesn't have
    assert (await debug(bot))["Roles it gives"] == [
        "❌ **1** autorole gives a role that was deleted in Discord. `/autorole list` shows which."
    ]
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", 91)
    assert (await debug(bot))["Roles it gives"] == [
        "❌ **2** autoroles give roles that were deleted in Discord. `/autorole list` shows which."
    ]


async def test_a_roster_whose_role_was_deleted_is_named_while_it_is_open(db, bot):
    await rosters.create_roster(db, 1, CLAN, "War")  # gives none, so none is missing
    rid = await rosters.create_roster(db, 1, CLAN, "CWL *1*", role_id=90)
    assert (await debug(bot))["Roles it gives"] == [
        r"❌ The roster **CWL \*1\*** gives a role that was deleted in Discord. Pick another with "
        "`/roster edit`."
    ]
    await rosters.update_roster(db, rid, closed=1)  # it takes no signups, so nobody misses the role
    assert "Roles it gives" not in await debug(bot)


async def test_the_permission_to_give_roles_is_missed_once(db, bot):
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    fields = await debug(bot, Server(manage_roles=False))
    assert "❌ **Manage Roles** (autoroles and roster roles)" in fields["Server-wide"]
    assert "Roles it gives" not in fields


# ------------------------------------------------------------------ what it can't see in the game


@pytest.mark.parametrize("public", [False, True, None], ids=["private", "public", "not read yet"])
async def test_a_private_war_log_is_named(db, bot, public):
    """War posts and Clan War reminders are set up, but nothing comes."""
    for tag, name in ((CLAN, "Night *Owls*"), ("#2QQ", "Foxes")):
        await db.add_guild_clan(1, tag)
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    if public is not None:
        await db.save_snapshot(f"clan:{CLAN}", {"settings": {"public_war_log": public}}, "x")
    said = [
        "⚠️ **Night \\*Owls\\*** has a private war log, so I can't see its wars and nothing is posted for it. "
        "Its leader can make it public in the clan's settings in the game."
    ]
    assert (await debug(bot)).get("Clan Wars") == (said if public is False else None)


async def test_one_line_names_every_private_war_log(db, bot):
    for n in range(10, 50):
        await db.add_guild_clan(1, f"#C{n}")
        await db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (f"#C{n}", f"Clan {n}")
        )
        await db.save_snapshot(f"clan:#C{n}", {"settings": {"public_war_log": False}}, "x")
    [line] = (await debug(bot))["Clan Wars"]
    assert line.startswith("⚠️ **Clan 10**, ") and " and 28 more have private war logs, so " in line


# ------------------------------------------------------------------ who sees it


async def test_nothing_is_set_up_yet(db, bot):
    assert list(await debug(bot)) == ["In #bots", "Server-wide"]


async def test_members_see_what_they_saw_before(db, bot, monkeypatch):
    """A private channel isn't named to them."""

    async def is_member(interaction, *capabilities):
        return False

    monkeypatch.setattr(setup_cog, "has_permission", is_member)
    await log(db, CLOSED)
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", LEADER)
    fields = await debug(bot)
    assert list(fields) == ["In #bots", "Server-wide", "Top role"]
    assert fields["Top role"] == [f"<@&{OWN}>", "The bot can only manage roles below its own top role."]


async def test_debug_doesnt_wait_long_for_discord(db, bot, monkeypatch):
    monkeypatch.setattr(_base, "ASK_TIMEOUT", 0.01)

    async def no_answer(channel_id):
        await asyncio.Event().wait()

    bot.fetch_channel = no_answer
    await log(db, DELETED)
    assert await posts(bot) == ["⚠️ 1 channel not checked: Discord didn't answer in time."]
