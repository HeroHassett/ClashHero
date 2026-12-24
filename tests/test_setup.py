import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS

import discord
import pytest
from test_autoroles import ELDER, MEMBER, Server, role_ids

from clashhero.cogs.autoroles import Autoroles
from clashhero.cogs.setup import CHANNEL_PERMS, GUILD_PERMS, Setup, setup_list_embeds
from clashhero.repos import autoboards, autoroles, cwl_bases, reminders, rosters
from clashhero.utils.fmt import clan_link


def test_setup_list_embeds_one_per_clan_with_badge():
    rows = [
        {
            "clan_tag": "#A",
            "name": "Alpha",
            "badge_url": "https://b/a.png",
            "alias": "AH",
            "category": "Main",
        },
        {"clan_tag": "#B", "name": None, "badge_url": None, "alias": None, "category": None},
    ]
    logs = [
        {"clan_tag": "#A", "log_type": "war_attacks", "channel_id": 1},
        {"clan_tag": "#A", "log_type": "donations", "channel_id": 1},
        {"clan_tag": "#A", "log_type": "donations", "channel_id": 2},  # two channels: listed once
    ]
    live = [{"scope": "#A", "kind": "war_embed", "channel_id": 3}]
    channels = [{"clan_tag": "#A", "channel_id": 5}]
    server = [{"log_type": "roster_change", "channel_id": 7}, {"log_type": "flag_alert", "channel_id": 8}]
    embeds = setup_list_embeds(rows, logs, live, channels, server, discord.Color.blue())
    a, b, srv = embeds
    assert a.author.name == "Alpha (#A)" and a.author.icon_url == "https://b/a.png"
    assert a.author.url == clan_link("#A")
    assert a.description.split("\n") == [
        "Alias `AH` · Category **Main**",
        "📍 Default clan in <#5>",
        "📜 **2** logs: Donation log, War attack feed",
        "📡 Live: Current war",
    ]
    assert b.author.name == "#B (#B)" and b.author.icon_url is None
    assert b.description == "📜 No logs yet: `/logs panel`"
    assert srv.title == "Server logs"
    assert srv.description == "Flagged player joined → <#8>\nRoster changes → <#7>"


def test_setup_list_without_clans():
    (only,) = setup_list_embeds([], [], [], [], [], None)
    assert only.title == "Server setup" and "/setup clan" in only.description


# ------------------------------------------------------------------ /setup remove-clan


async def remove_clan(db, tag, server=None) -> str:
    """Runs /setup remove-clan on server 1 and returns the answer."""
    await db.add_guild_clan(1, tag)
    sent = []

    async def send_message(embed, **kw):
        sent.append(embed.description)

    bot = NS(db=db)
    roles = Autoroles(bot)
    bot.get_cog = {"Autoroles": roles}.get
    cog = Setup(bot)
    interaction = NS(
        client=bot,
        guild=server or Server(),
        guild_id=1,
        channel_id=None,
        response=NS(send_message=send_message),
    )
    await cog.setup_remove.callback(cog, interaction, tag)
    return sent[0]


async def set_everything_up(db, guild_id, tag):
    await db.set_clan_log(guild_id, tag, "donations", 99)
    await db.upsert_live_message(guild_id, "war_embed", tag, 5)
    now, daily = datetime.now(UTC), autoboards.Schedule("daily", 18, 0)
    await autoboards.create_board(db, guild_id, "donations", [tag], 5, daily, 7, now)
    await reminders.create_reminder(db, guild_id, "war", ["#2RR", tag], 3600, "Go!", 5, False, 7)
    await rosters.create_roster(db, guild_id, tag, "CWL", start_time="2027-01-01", autoping_start_hours=24)
    await autoroles.set_mapping(db, guild_id, "war", tag, "war", MEMBER)
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=5)
    await cwl_bases.save_settings(db, guild_id, tag, on, by=7)


async def test_removing_a_clan_names_what_has_stopped(db):
    await set_everything_up(db, 1, "#2PP")
    assert await remove_clan(db, "#2PP") == (
        "✅ Unlinked `#2PP`. Its logs, live messages, scheduled boards, reminders, roster pings, war role "
        "and CWL base layouts have stopped."
    )
    assert not (await cwl_bases.get_settings(db, 1, "#2PP")).enabled


async def test_removing_a_clan_doesnt_name_what_it_never_had(db):
    await set_everything_up(db, 1, "#2QQ")  # another clan of the server
    await set_everything_up(db, 2, "#2PP")  # the clan on another server
    assert await remove_clan(db, "#2PP") == "✅ Unlinked `#2PP`."
    await autoroles.set_mapping(db, 1, "war", "#2PP", "war", MEMBER)
    assert await remove_clan(db, "#2PP") == "✅ Unlinked `#2PP`. Its war role has stopped."


@pytest.mark.parametrize("clans", [["#2PP", "#2QQ"], None])  # None: every clan of the server
async def test_a_board_goes_on_with_the_other_clans_and_stops_with_the_last(db, clans):
    now, daily = datetime.now(UTC), autoboards.Schedule("daily", 18, 0)
    await autoboards.create_board(db, 1, "donations", clans, 5, daily, 7, now)
    await db.add_guild_clan(1, "#2QQ")
    assert await remove_clan(db, "#2PP") == "✅ Unlinked `#2PP`."
    assert await remove_clan(db, "#2QQ") == "✅ Unlinked `#2QQ`. Its scheduled boards have stopped."


async def family_of_two_clans(db):
    """Alice (10) is in #2PP, Bob (11) in #2QQ, Carol (12) has an account in both; everybody has
    @Elder for their Town Hall, the people of #2PP have @Member too. So has a bot."""
    server = Server()
    accounts = [(10, "#A", "#2PP"), (11, "#B", "#2QQ"), (12, "#C", "#2PP"), (12, "#D", "#2QQ")]
    for user_id, tag, clan in accounts:
        await db.link_player(tag, user_id)
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) "
            "VALUES (?, 'x', 18, ?, 'x')",
            (tag, clan),
        )
    for user_id, role in ((10, MEMBER), (11, None), (12, MEMBER), (13, MEMBER)):
        server.add(user_id, ELDER, *([role] if role else []), bot=user_id == 13)
    await db.add_guild_clan(1, "#2QQ")
    await autoroles.set_mapping(db, 1, "clan_role", "#2PP", "everyone", MEMBER)
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", ELDER)
    return server


async def test_removing_a_clan_says_how_many_lose_roles(db):
    server = await family_of_two_clans(db)
    answer = await remove_clan(db, "#2PP", server)
    assert answer.split("\n") == [
        "✅ Unlinked `#2PP`.",
        "⚠️ **2** people lose the roles they have through it within 10 minutes.",
    ]
    # And so it is.
    await Autoroles(NS(db=db)).sync_guild(server)
    assert [role_ids(m) for m in server.members] == [[], [ELDER], [ELDER], [MEMBER, ELDER]]


@pytest.mark.parametrize(
    ("settings", "when"),
    [
        ({"removal_delay_hours": 24}, "after **24h**"),
        ({"auto_update": 0}, "at the next `/autorole refresh everyone:True`"),
    ],
)
async def test_removing_a_clan_says_when_they_lose_them(db, settings, when):
    server = await family_of_two_clans(db)
    await autoroles.update_settings(db, 1, **settings)
    answer = await remove_clan(db, "#2PP", server)
    assert answer.split("\n")[1:] == [f"⚠️ **2** people lose the roles they have through it {when}."]


async def test_removing_a_clan_doesnt_promise_to_take_a_role_the_bot_cant_take(db):
    server = await family_of_two_clans(db)
    server.roles[MEMBER].position = 20  # above the bot's own role: Carol keeps it
    answer = await remove_clan(db, "#2PP", server)
    assert answer.split("\n")[1:] == [
        "⚠️ **1** person loses the roles they have through it within 10 minutes."
    ]


async def test_removing_a_clan_says_who_keeps_its_war_role(db):
    server = Server()
    for user_id in (10, 11, 12):
        server.add(user_id, MEMBER, bot=user_id == 12)
    await autoroles.set_mapping(db, 1, "war", "#2PP", "war", MEMBER)
    answer = await remove_clan(db, "#2PP", server)
    assert answer.split("\n") == [
        "✅ Unlinked `#2PP`. Its war role has stopped.",
        "⚠️ **2** people keep <@&50> until you remove it.",
    ]


@pytest.mark.parametrize("other", [("war", "#2QQ", "war"), ("town_hall", "", "18")])
async def test_a_war_role_that_is_still_looked_after_isnt_left_to_you(db, other):
    """The next war of another clan, or the next update, takes it from people who shouldn't have it."""
    server = Server()
    server.add(10, MEMBER)
    await db.add_guild_clan(1, "#2QQ")
    await autoroles.set_mapping(db, 1, "war", "#2PP", "war", MEMBER)
    await autoroles.set_mapping(db, 1, *other, MEMBER)
    assert await remove_clan(db, "#2PP", server) == "✅ Unlinked `#2PP`. Its war role has stopped."


# ------------------------------------------------------------------ /category set


@pytest.mark.parametrize("typed", [None, "   "])
async def test_an_empty_category_takes_the_clan_out_of_its_category(db, typed):
    await db.add_guild_clan(1, "#2PP")
    await db.set_clan_category(1, "#2PP", "Main", 0)
    sent = []

    async def send_message(*, embed, ephemeral):
        sent.append(embed.description)

    cog = Setup(NS(db=db))
    asked = NS(client=cog.bot, guild_id=1, channel_id=None, response=NS(send_message=send_message))
    await cog.category_set.callback(cog, asked, "#2PP", typed)
    assert sent == ["✅ Cleared the category for `#2PP`."]
    [row] = await db.get_guild_clan_rows(1)
    assert row["category"] is None


# ------------------------------------------------------------------ /config roles


def a_role(role_id):
    """A role of server 1. The one with the server's id is @everyone."""
    return NS(id=role_id, mention=f"<@&{role_id}>", is_default=lambda: role_id == 1)


async def config(db, command, **options) -> discord.Embed:
    """The answer of /config roles or /config show on server 1."""
    sent = []

    async def send_message(*, embed, ephemeral):
        sent.append(embed)

    cog = Setup(NS(db=db))
    asked = NS(guild_id=1, response=NS(send_message=send_message))
    await getattr(cog, command).callback(cog, asked, **options)
    return sent[0]


@pytest.mark.parametrize(
    ("option", "may"),
    [
        ("bot_manager", "change everything in ClashHero"),
        ("roster_manager", "manage rosters"),
        ("links_manager", "link and unlink other people's accounts"),
        ("flags_manager", "manage bans and strikes"),
    ],
)
async def test_everyone_as_a_manager_role_is_kept_and_says_what_it_means(db, option, may):
    answer = await config(db, "config_roles", **{option: a_role(1)})
    assert answer.description.split("\n") == [
        "✅ Manager roles updated.",
        f"{option.replace('_', ' ')} → @everyone",
        f"⚠️ That's everybody in this server: every member can now {may}. Undo it with `/config roles clear`.",
    ]
    shown = {f.name: f.value for f in (await config(db, "config_show")).fields}
    assert shown.pop(option.replace("_", " ").title()) == "@everyone (everybody)"
    assert "everybody" not in str(shown)


async def test_a_managers_role_like_any_other_gets_no_warning(db):
    answer = await config(db, "config_roles", bot_manager=a_role(60), roster_manager=a_role(61))
    assert answer.description.split("\n")[1:] == ["bot manager → <@&60>", "roster manager → <@&61>"]
    assert (await config(db, "config_show")).fields[0].value == "<@&60>"


async def test_everyone_in_several_manager_roles_is_one_warning(db):
    answer = await config(db, "config_roles", roster_manager=a_role(1), flags_manager=a_role(1))
    assert answer.description.count("That's everybody") == 1
    assert "every member can now manage rosters and manage bans and strikes." in answer.description
    answer = await config(db, "config_roles", bot_manager=a_role(1), flags_manager=a_role(1))
    assert "every member can now change everything in ClashHero." in answer.description
    cleared = NS(name="bot manager", value="bot_manager")
    answer = await config(db, "config_roles", bot_manager=a_role(1), clear=cleared)
    assert "everybody" not in answer.description  # and nobody has it now


async def debug_fields(db, in_channel, in_server):
    """/debug's answer to a member in #logs, as {field name: its lines}, for a bot with these permissions.
    What managers see beside that is in test_debug.py."""
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    me = NS(guild_permissions=in_server, top_role=NS(mention="<@&1>"))
    channel = NS(name="logs", permissions_for=lambda member: in_channel)
    cog = Setup(NS(db=db))
    response = NS(send_message=send_message, is_done=lambda: False)
    interaction = NS(guild=NS(id=1, me=me), channel=channel, user=None, response=response)
    await cog.debug.callback(cog, interaction)
    assert sent[0]["ephemeral"] is True
    return {f.name: f.value.split("\n") for f in sent[0]["embeds"][0].fields}


async def test_debug_names_what_is_missing_and_what_it_is_for(db):
    """The bot is missing Attach Files in the channel and Manage Nicknames in the server: /debug says
    that they are missing, by their names in Discord, with what needs them and where to give them, and
    asks for nothing the bot doesn't use."""
    in_channel = discord.Permissions(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        read_message_history=True,
        add_reactions=True,
        use_external_emojis=True,
        mention_everyone=True,
    )
    fields = await debug_fields(db, in_channel, discord.Permissions(manage_roles=True))
    assert fields["In #logs"] == [
        "Missing:",
        "❌ **Attach Files** (image cards)",
        "Give the ClashHero role this permission in the channel's settings.",
    ]
    assert fields["Server-wide"] == [
        "Missing:",
        "❌ **Manage Nicknames** (nicknames)",
        "Give the ClashHero role this permission in the server's settings, under Roles.",
    ]


async def test_debug_in_a_channel_the_bot_cant_use_at_all(db):
    fields = await debug_fields(db, discord.Permissions.none(), discord.Permissions.all())
    assert fields["In #logs"][:2] == ["Missing:", "❌ **View Channel** (every post)"]
    assert "**" not in fields["In #logs"][2]  # Discord doesn't tell about the others
    assert fields["Server-wide"] == ["All good ✅"]


async def test_debug_explains_the_top_role_beside_it(db):
    fields = await debug_fields(db, discord.Permissions.all(), discord.Permissions.all())
    assert fields["Top role"] == ["<@&1>", "The bot can only manage roles below its own top role."]


def test_the_invite_asks_for_exactly_what_debug_checks():
    """The Add to Discord links (README and website) ask for the permissions /debug checks: no more,
    no fewer."""
    root = Path(__file__).resolve().parents[1]
    texts = [(root / "README.md").read_text(), (root / "docs" / "_config.yml").read_text()]
    asked = {int(v) for text in texts for v in re.findall(r"permissions=(\d+)", text)}
    checked = discord.Permissions(**{attr: True for attr, *_ in (*CHANNEL_PERMS, *GUILD_PERMS)})
    assert asked == {checked.value}
