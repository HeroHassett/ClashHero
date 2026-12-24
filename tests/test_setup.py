import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

import discord

from clashhero.cogs.setup import CHANNEL_PERMS, GUILD_PERMS, Setup, setup_list_embeds
from clashhero.repos import cwl_bases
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
        {"clan_tag": "#A", "log_type": "war_attacks"},
        {"clan_tag": "#A", "log_type": "donations"},
        {"clan_tag": "#A", "log_type": "donations"},  # two channels: listed once
    ]
    live = [{"scope": "#A", "kind": "war_embed"}]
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


async def test_removing_a_clan_turns_its_cwl_base_layouts_off(db):
    await db.add_guild_clan(1, "#2PP")
    on = replace(cwl_bases.CwlBaseSettings(), enabled=True, channel_id=5)
    await cwl_bases.save_settings(db, 1, "#2PP", on, by=7)
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    cog = Setup(NS(db=db))
    interaction = NS(client=cog.bot, guild_id=1, channel_id=None, response=NS(send_message=send_message))
    await cog.setup_remove.callback(cog, interaction, "#2PP")
    assert not (await cwl_bases.get_settings(db, 1, "#2PP")).enabled
    assert sent[0]["embed"].description == (
        "✅ Unlinked `#2PP`. Its logs, live messages, reminders, war role and CWL base layouts have stopped."
    )
    # A clan that never had them on isn't told about them.
    await db.add_guild_clan(1, "#2QQ")
    await cog.setup_remove.callback(cog, interaction, "#2QQ")
    assert sent[1]["embed"].description == (
        "✅ Unlinked `#2QQ`. Its logs, live messages, reminders and war role have stopped."
    )


async def test_debug_names_what_is_missing_and_what_it_is_for(db):
    """The bot is missing Attach Files in the channel and Manage Nicknames in the server: /debug says
    so by their names in Discord, with what needs them, and asks for nothing the bot doesn't use."""
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    in_channel = discord.Permissions(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        read_message_history=True,
        add_reactions=True,
        use_external_emojis=True,
        mention_everyone=True,
    )
    me = NS(guild_permissions=discord.Permissions(manage_roles=True), top_role=NS(mention="<@&1>"))
    channel = NS(name="logs", permissions_for=lambda member: in_channel)
    cog = Setup(NS(db=db))
    interaction = NS(guild=NS(id=1, me=me), channel=channel, response=NS(send_message=send_message))
    await cog.debug.callback(cog, interaction)
    fields = {f.name: f.value for f in sent[0]["embed"].fields}
    assert fields["In #logs"] == "**Attach Files** (image cards)"
    assert fields["Server-wide"] == "**Manage Nicknames** (nicknames)"


def test_the_invite_asks_for_exactly_what_debug_checks():
    """The Add to Discord links (README and website) ask for the permissions /debug checks: no more,
    no fewer."""
    root = Path(__file__).resolve().parents[1]
    texts = [(root / "README.md").read_text(), (root / "docs" / "_config.yml").read_text()]
    asked = {int(v) for text in texts for v in re.findall(r"permissions=(\d+)", text)}
    checked = discord.Permissions(**{attr: True for attr, *_ in (*CHANNEL_PERMS, *GUILD_PERMS)})
    assert asked == {checked.value}
