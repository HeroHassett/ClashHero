"""What has to hold for every slash command, also for the next one."""

import asyncio
from pathlib import Path
from unittest.mock import create_autospec

import discord
import pytest
from discord import app_commands

from clashhero.bot import ClashHeroBot, discover_extensions
from clashhero.config import Config
from clashhero.utils.checks import MissingManagerRole

# The commands anyone may use; some of them ask inside for more. All others refuse people without a
# manager role.
FOR_EVERYONE = """
about
alias: list
army: link
autoboard: list
autorole: list, refresh
bases: list, post, usage
boosts
caller: assign, clear, list
capital: contributions, history, raids
category: list
clan: activity, compo, donations, history, info, lastseen, members
clangames
config: show
cwl: attacks, history, lineup, members, round, stars, stats
debug
flag: list, summary
help
inactive
legendboard: list
legends: armies, clan, day, history, leaderboard, logs, week
link: create, default, delete, list
live: list
logs: list
nickname: preview
player: info, rushed, units, upgrades
privacy: delete, mydata
profile
reminders: list
roster: export, groups list, list, optout, show, signup, suggest
setup: clan, list
stats: attacks, defense
status
summary: activity, best, capital, clan-games, cwl-status, donations, missed-wars, trophies, war-results, wars
todo
top: clans, players, today
track: add, edit, list, remove
verify
war: current, history, lineup, log, remaining
whois
"""


def for_everyone():
    groups = (line.partition(": ")[::2] for line in FOR_EVERYONE.strip().splitlines())
    return {f"{group} {name}".strip() for group, names in groups for name in names.split(", ")}


@pytest.fixture
async def bot():
    b = ClashHeroBot(Config("-", "-", "-", "-", Path(":memory:"), None, 60, 60, 120, 600, "WARNING"))
    b.wait_until_ready = asyncio.Event().wait  # it never connects, so the cogs' jobs don't begin
    await b.db.connect()
    for ext in discover_extensions():
        await b.load_extension(ext)
    yield b
    for name in list(b.cogs):
        await b.remove_cog(name)
    await b.db.close()


def commands(bot):
    return [c for c in bot.tree.walk_commands() if not isinstance(c, app_commands.Group)]


async def open_to(bot, *, role=None, manage_guild=False):
    """The commands that let somebody in who has this role, or Manage Server."""
    member = create_autospec(discord.Member, instance=True)
    member.guild_permissions = discord.Permissions(manage_guild=manage_guild)
    member.roles = [] if role is None else [discord.Object(id=role)]
    who = create_autospec(discord.Interaction, instance=True)
    who.user, who.guild_id, who.client = member, 1, bot
    names = set()
    for command in commands(bot):
        try:
            for check in command.checks:
                assert await check(who)
        except MissingManagerRole:
            continue
        names.add(command.qualified_name)
    return names


async def test_only_managers_can_use_what_isnt_for_everyone(bot):
    anyone = await open_to(bot)
    new, gone = sorted(anyone - for_everyone()), sorted(for_everyone() - anyone)
    assert not new, (
        f"Anyone can use {new}. A command that changes a server's settings needs `@manager()`; one that "
        "really is for everyone goes on the list FOR_EVERYONE in this file."
    )
    assert not gone, f"{gone}: renamed, removed or for managers now. Take it off the list FOR_EVERYONE."
    assert await open_to(bot, manage_guild=True) == {c.qualified_name for c in commands(bot)}


async def test_a_manager_role_opens_its_own_commands_only(bot):
    columns = ("bot_manager_role", "roster_manager_role", "links_manager_role", "flags_manager_role")
    for role, column in enumerate(columns, 1):
        await bot.db.set_guild_setting(1, column, role)
    everyone = await open_to(bot)
    more = [await open_to(bot, role=role) - everyone for role in range(1, len(columns) + 1)]
    assert more[0] == {c.qualified_name for c in commands(bot)} - everyone
    assert [{name.split()[0] for name in names} for names in more[1:]] == [{"roster"}, set(), {"flag"}]
