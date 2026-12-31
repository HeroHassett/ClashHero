import re
from dataclasses import fields, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS

import discord
import pytest
from test_autoroles import ELDER, MEMBER, Server, Tomorrow, role_ids
from test_channel_checks import without
from test_closed_channels import CLOSED, Bot, Channel
from test_roster_flows import FUTURE, FakeInteraction

from clashhero.cogs import autoroles as autoroles_cog
from clashhero.cogs.autoroles import Autoroles
from clashhero.cogs.setup import CHANNEL_PERMS, GUILD_PERMS, Setup, setup_list_embeds
from clashhero.constants import CLAN_LOG_TYPES
from clashhero.repos import autoboards, autoroles, cwl_bases, overview, reminders, requirements, rosters
from clashhero.utils.fmt import clan_link

NOTHING = overview.SetUp(*[[] for _ in fields(overview.SetUp)])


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
    there = replace(NOTHING, clans=["#A", "#B"], logs=logs, live=live, server_logs=server)
    a, b, whole, srv = setup_list_embeds(rows, there, channels, discord.Color.blue())
    assert a.author.name == "Alpha (#A)" and a.author.icon_url == "https://b/a.png"
    assert a.author.url == clan_link("#A")
    assert a.description.split("\n") == [
        "Alias `AH` · Category **Main**",
        "📍 Default clan in <#5>",
        "📜 **2** logs: Donation log, War attack feed",
        "📡 Live: Current war",
    ]
    assert b.author.name == "#B" and b.author.icon_url is None
    assert b.description == "📜 No logs yet: `/logs panel`"
    assert whole.title == "Whole server"
    assert whole.description == "🔔 No reminders yet: `/reminders create`"
    assert srv.title == "Server logs"
    assert srv.description == "Flagged player joined → <#8>\nRoster changes → <#7>"


def test_setup_list_without_clans():
    (only,) = setup_list_embeds([], NOTHING, [], None)
    assert only.title == "Server setup" and "/setup clan" in only.description


HERE = 10  # a channel that takes posts
DAILY = autoboards.Schedule("daily", 18, 0)


async def setup_list(db, *clans) -> dict[str, list[str]]:
    """/setup list in server 1 with these clans linked, as {clan or heading: its lines}."""
    for tag in clans:
        await db.add_guild_clan(1, tag)
    bot = Bot(db, [Channel(HERE), Channel(CLOSED, without("send_messages"))])
    it = FakeInteraction(bot)
    await Setup.setup_list.callback(Setup(bot), it)
    embeds = it.response.last("send")["embeds"]
    return {(e.title or e.author.name).split(" (")[0]: (e.description or "").splitlines() for e in embeds}


async def add_reminder(db, *clans, channel=HERE):
    return await reminders.create_reminder(db, 1, "clan_war", list(clans), 3600, "Attack!", channel, False, 7)


async def add_requirements(db, clan, channel=HERE, guild=1):
    await requirements.save_rules(db, guild, clan, {"wars": 4}, 7, datetime.now(UTC))
    await requirements.set_channel(db, guild, clan, channel, 7, datetime.now(UTC))


async def add_board(db, *clans, channel=HERE):
    now = datetime.now(UTC)
    return await autoboards.create_board(db, 1, "donations", list(clans) or None, channel, DAILY, 7, now)


async def test_setup_list_of_a_server_with_nothing_on(db):
    """What there is to start with is said once, not for each of the clans."""
    assert await setup_list(db, "#C", "#D") == {
        "#C": [],
        "#D": [],
        "Whole server": ["📜 No logs yet: `/logs panel`", "🔔 No reminders yet: `/reminders create`"],
    }


async def test_setup_list_names_everything_that_is_on(db):
    for kind in CLAN_LOG_TYPES:
        await db.set_clan_log(1, "#C", kind, HERE)
    await db.upsert_live_message(1, "war_embed", "#C", HERE)
    await db.upsert_live_message(1, "legend_board", "", HERE)
    for _ in range(2):
        await add_reminder(db, "#C", "#D")
    await add_board(db, "#C")
    await add_board(db)
    await add_board(db)
    await rosters.create_roster(db, 1, "#C", "War")
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True)
    await cwl_bases.save_settings(db, 1, "#C", on, by=7)
    await add_requirements(db, "#C")
    await autoroles.set_mapping(db, 1, "town_hall", "", "18", MEMBER)
    await autoroles.set_mapping(db, 1, "war", "#C", "war", ELDER)
    assert await setup_list(db, "#C", "#D") == {
        "#C": [
            f"📜 All **{len(CLAN_LOG_TYPES)}** logs",
            "📡 Live: Current war",
            "🔔 **2** reminders",
            "📅 **1** scheduled board",
            "📋 **1** roster",
            "🧱 CWL bases",
            "📏 Requirements",
        ],
        "#D": ["📜 No logs yet: `/logs panel`", "🔔 **2** reminders"],
        "Whole server": [
            "📡 Live: Legend leaderboard",
            "📅 **2** scheduled boards for all clans",
            "🏷️ **2** autoroles",
        ],
    }


async def test_setup_list_names_the_logs_that_are_off_when_most_are_on(db):
    half = len(CLAN_LOG_TYPES) // 2
    for n, kind in enumerate(CLAN_LOG_TYPES):
        if kind not in ("legend_battles", "war_attacks"):
            await db.set_clan_log(1, "#C", kind, HERE)
        if n < half:
            await db.set_clan_log(1, "#D", kind, HERE)
    await db.set_clan_log(1, "#E", "donations", HERE)
    lines = await setup_list(db, "#C", "#D", "#E")
    assert lines["#C"] == [
        f"📜 **{len(CLAN_LOG_TYPES) - 2}** logs, all except Legend battle feed, War attack feed"
    ]
    assert lines["#D"][0].startswith(f"📜 **{half}** logs: Clan achievements, Donation log, ")
    assert lines["#E"] == ["📜 **1** log: Donation log"]


async def test_setup_list_with_a_reminder_for_one_clan(db):
    await add_reminder(db, "#C")
    assert await setup_list(db, "#C", "#D") == {
        "#C": ["🔔 **1** reminder"],
        "#D": ["🔔 No reminders yet: `/reminders create`"],
        "Whole server": ["📜 No logs yet: `/logs panel`"],
    }


async def test_setup_list_with_a_board_for_some_and_for_all_clans(db):
    await add_board(db, "#C", "#D")
    await add_board(db)
    await db.set_clan_log(1, "#E", "donations", HERE)
    await add_reminder(db, "#C", "#D", "#E")
    lines = await setup_list(db, "#C", "#D", "#E")
    assert lines["#C"][1:] == lines["#D"][1:] == ["🔔 **1** reminder", "📅 **1** scheduled board"]
    assert lines["#E"] == ["📜 **1** log: Donation log", "🔔 **1** reminder"]
    assert lines["Whole server"] == ["📅 **1** scheduled board for all clans"]


async def test_setup_list_leaves_out_what_rests(db):
    """What was only for a clan that was taken off the server does nothing until that one is added again."""
    await add_reminder(db, "#E")
    await add_board(db, "#E")
    await add_requirements(db, "#E")
    await autoroles.set_mapping(db, 1, "war", "#E", "war", ELDER)
    nothing_on = ["📜 No logs yet: `/logs panel`", "🔔 No reminders yet: `/reminders create`"]
    assert await setup_list(db, "#C", "#D") == {"#C": [], "#D": [], "Whole server": nothing_on}
    assert await setup_list(db, "#E") == {
        "#C": ["🔔 No reminders yet: `/reminders create`"],
        "#D": ["🔔 No reminders yet: `/reminders create`"],
        "#E": ["🔔 **1** reminder", "📅 **1** scheduled board", "📏 Requirements"],
        "Whole server": ["📜 No logs yet: `/logs panel`", "🏷️ **1** autorole"],
    }


async def test_setup_list_without_a_clan_shows_no_board_for_all_clans(db):
    await add_board(db)
    assert list(await setup_list(db)) == ["Server setup"]


@pytest.mark.parametrize(
    "what", ["reminder", "board", "board for all", "roster", "roster ping", "requirements", "CWL bases"]
)
async def test_setup_list_says_where_nothing_arrives(db, what):
    if what == "reminder":
        await add_reminder(db, "#C", channel=CLOSED)
    elif what.startswith("board"):
        await add_board(db, *([] if what.endswith("all") else ["#C"]), channel=CLOSED)
    elif what.startswith("roster"):
        rid = await rosters.create_roster(db, 1, "#C", "War", start_time=FUTURE)
        if what == "roster":
            await rosters.update_roster(db, rid, channel_id=CLOSED, message_id=500)
        else:
            await rosters.set_autoping(db, rid, start_hours=2, channel_id=CLOSED)
    elif what == "requirements":
        await add_requirements(db, "#C", CLOSED)
    else:
        on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=CLOSED)
        await cwl_bases.save_settings(db, 1, "#C", on, by=7)
    lines = await setup_list(db, "#C", "#D")
    there = lines["Whole server" if what == "board for all" else "#C"]
    assert there[-1] == f"⚠️ Nothing arrives in <#{CLOSED}>: I need Send Messages."
    assert str(lines).count("Nothing arrives") == 1


async def test_setup_list_takes_a_text_channel_for_reminders(db):
    """They have no embeds; a log in the same channel does."""
    await add_reminder(db, "#C", channel=CLOSED)
    await add_reminder(db, "#D", channel=HERE)
    await db.set_clan_log(1, "#D", "donations", CLOSED)

    async def lines(tag):
        for c in ("#C", "#D"):
            await db.add_guild_clan(1, c)
        bot = Bot(db, [Channel(HERE), Channel(CLOSED, without("embed_links"))])
        it = FakeInteraction(bot)
        await Setup.setup_list.callback(Setup(bot), it)
        return next(e.description for e in it.response.last("send")["embeds"] if tag in (e.author.name or ""))

    assert "Nothing arrives" not in await lines("#C")
    assert f"⚠️ Nothing arrives in <#{CLOSED}>: I need Embed Links." in await lines("#D")


# ------------------------------------------------------------------ /setup remove-clan


async def remove_clan(db, tag, server=None) -> str:
    """Runs /setup remove-clan on server 1 and returns the answer."""
    await db.add_guild_clan(1, tag)
    bot = Bot(db)
    bot.get_cog = {"Autoroles": Autoroles(bot)}.get
    cog, interaction = Setup(bot), FakeInteraction(bot)
    interaction.guild = server or Server()
    await cog.setup_remove.callback(cog, interaction, tag)
    [(_, answer)] = interaction.followup.sent
    return answer["embed"].description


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
    await add_requirements(db, tag, 5, guild_id)


async def test_removing_a_clan_names_what_has_stopped(db):
    await set_everything_up(db, 1, "#2PP")
    assert await remove_clan(db, "#2PP") == (
        "✅ Unlinked `#2PP`. Its logs, live messages, scheduled boards, reminders, roster pings, war role, "
        "CWL bases and requirement reports have stopped."
    )
    assert not (await cwl_bases.get_settings(db, 1, "#2PP")).enabled


async def test_removing_a_clan_doesnt_name_what_it_never_had(db):
    await set_everything_up(db, 1, "#2QQ")  # another clan of the server
    await set_everything_up(db, 2, "#2PP")  # the clan on another server
    assert await remove_clan(db, "#2PP") == "✅ Unlinked `#2PP`."
    await autoroles.set_mapping(db, 1, "war", "#2PP", "war", MEMBER)
    await add_requirements(db, "#2PP", None)  # nothing was posted about them
    assert await remove_clan(db, "#2PP") == "✅ Unlinked `#2PP`. Its war role has stopped."
    await add_requirements(db, "#2PP")
    await requirements.set_posts(db, 1, "#2PP", set(), 7, datetime.now(UTC))  # all of it switched off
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


async def test_removing_a_clan_once_more_starts_the_delay_anew(db, monkeypatch):
    """It was removed yesterday and added again: the day the answer names is a day from now."""
    server = await family_of_two_clans(db)
    await autoroles.update_settings(db, 1, removal_delay_hours=24)
    roles = Autoroles(NS(db=db))
    await remove_clan(db, "#2PP", server)
    await roles.sync_guild(server)
    monkeypatch.setattr(autoroles_cog, "datetime", Tomorrow)
    assert "after **24h**" in await remove_clan(db, "#2PP", server)
    await roles.sync_guild(server)
    assert [role_ids(m) for m in server.members[:3]] == [[MEMBER, ELDER], [ELDER], [MEMBER, ELDER]]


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
        "⚠️ **2** people keep <@&50> until you take it from them.",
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


class ThreadHere(discord.Thread):
    def __init__(self, perms):
        self.name, self.locked, self.perms = "logs", False, perms

    def permissions_for(self, member):
        return self.perms


async def debug_fields(db, in_channel, in_server, *, thread=False):
    """/debug's answer to a member in #logs, as {field name: its lines}, for a bot with these permissions.
    What managers see beside that is in test_debug.py."""
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    me = NS(guild_permissions=in_server, top_role=NS(mention="<@&1>"))
    channel = NS(name="logs", permissions_for=lambda member: in_channel)
    if thread:
        channel = ThreadHere(in_channel)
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
        send_messages_in_threads=True,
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


async def test_debug_says_when_the_bot_cant_write_in_threads(db):
    """Everything it posts can go to a thread, and Send Messages does nothing there."""
    here = discord.Permissions.all()
    here.send_messages_in_threads = False
    fields = await debug_fields(db, here, discord.Permissions.all())
    assert fields["In #logs"][:2] == ["Missing:", "❌ **Send Messages in Threads** (posts in threads)"]
    in_thread = await debug_fields(db, here, discord.Permissions.all(), thread=True)
    assert in_thread["In #logs"][:2] == ["Missing:", "❌ **Send Messages in Threads** (every post)"]
    here.send_messages, here.send_messages_in_threads = False, True
    in_thread = await debug_fields(db, here, discord.Permissions.all(), thread=True)
    assert in_thread["In #logs"] == ["All good ✅"]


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
