"""What has to hold for every slash command, also for the next one."""

import asyncio
import re
from pathlib import Path
from unittest.mock import create_autospec

import discord
import pytest
from discord import app_commands

from clashhero import commands_doc
from clashhero.bot import ClashHeroBot, discover_extensions
from clashhero.cogs import _options
from clashhero.cogs._base import CHANNELS_AND_THREADS
from clashhero.config import Config
from clashhero.constants import MAX_TOWN_HALL
from clashhero.repos import capital, reminders
from clashhero.utils.checks import MissingManagerRole

# The commands anyone may use. All others refuse people without a manager role. Some of these keep a
# part for managers, which needs a test of its own: see "who may do what" in test_event_to_post.py.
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
pushevent: place
reminders: list
requirements: check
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
    for names, group in zip(more[1:], ("roster", "", "flag"), strict=True):
        assert names == {name for name in more[0] if name.split()[0] == group}


# ------------------------------------------------------------------ what people read while they fill one in

# Names the game doesn't use (it says Town Hall, Clan Castle, Raid Weekend, Capital Gold, Super Troop) and
# technical words. A text doesn't need to say who may use the command: /help marks those for managers.
OTHER_WORDS = re.compile(
    r"(?<!\{)\b(TH|CC)\b|[Rr]aid weekend|[Cc]apital gold|[Ss]uper troop"
    r"|\b[Ee]mbeds?\b|3★|\b[Hh]it rate|\((Bot|Flags) Manager\)"
)

# How an option that may be left out says what happens then: "(default: this channel)", "0 = today
# (default)", "(0 = any; default: no change)", "(leave empty to remove it)", "(optional)", "(needed for
# weekly boards)".
WITHOUT_IT = re.compile(r"\(default\)|[(; ]default: |\bleave empty\b|\(optional\b|\bneeded\b")


def option_texts(bot):
    """{(command, option): what Discord shows next to it}"""
    return {
        (c.qualified_name, o.display_name): str(o.description) for c in commands(bot) for o in c.parameters
    }


async def test_every_command_and_option_says_what_it_does(bot):
    """An option without a text is sent as "…"."""
    texts = {c.qualified_name: str(c.description) for c in bot.tree.walk_commands()} | option_texts(bot)
    silent = [name for name, text in texts.items() if not text.strip("….- ")]
    assert not silent, f"{silent}: give it a text with description= or @app_commands.describe"


async def test_the_texts_use_the_words_of_the_game(bot):
    texts = {c.qualified_name: str(c.description) for c in commands(bot)} | option_texts(bot)
    # /help and the Commands page show these right above the texts of the commands.
    texts |= {topic: f"{topic}: {about}" for topic, (_, about) in commands_doc.SECTION_ABOUT.items()}
    assert not {name: text for name, text in texts.items() if OTHER_WORDS.search(text)}


async def test_live_remove_calls_a_message_what_its_own_command_calls_it(bot):
    live = {c.name: c for c in commands(bot) if c.qualified_name.startswith("live ")}
    [choices] = [option.choices for option in live["remove"].parameters if option.name == "kind"]
    names = [choice.name.lower() for choice in choices]
    for command in ("war", "cwl", "clan-games", "clan"):  # `last-seen` says it in the command's name
        text = live[command].description.lower()
        assert any(name in text for name in names), (text, names)


async def test_no_text_is_longer_than_discord_takes(bot):
    """discord.py cuts an option's text to 100 characters by itself, and ends it with "…"."""
    texts = {c.qualified_name: str(c.description) for c in bot.tree.walk_commands()} | option_texts(bot)
    long = {name: text for name, text in texts.items() if len(text) > 100 or text.endswith("…")}
    assert not long


# Discord shows a command's text in its list, and an option's text, on one line. This much of it fits on a
# phone, more or less.
ON_A_PHONE = 45


async def test_no_two_commands_look_the_same_on_a_phone(bot):
    shown = {}
    for command in commands(bot):
        shown.setdefault(command.description[:ON_A_PHONE], []).append(command.qualified_name)
    assert not {text: names for text, names in shown.items() if len(names) > 1}


def shared_texts():
    """The texts of cogs/_options.py."""
    texts = {text for name, text in vars(_options).items() if name.endswith("_OPTION")}
    return texts | {_options.games_cap_option()}


async def test_a_phone_shows_the_default_of_what_many_commands_ask_for(bot):
    """How to type it and other details come after the default, or a phone cuts that off."""
    clans = {text for (_, option), text in option_texts(bot).items() if option == "clans"}
    texts = {text for text in shared_texts() | clans if "(default: " in text}
    assert _options.CLANS_OPTION in texts  # it does find them
    assert not {text for text in texts if not re.search(r"\(default: \w+", text[:ON_A_PHONE])}


async def test_an_option_says_what_happens_without_it(bot):
    optional = {
        (c.qualified_name, o.display_name) for c in commands(bot) for o in c.parameters if not o.required
    }
    unsaid = {name: text for name, text in option_texts(bot).items() if name in optional}
    unsaid = {name: text for name, text in unsaid.items() if not WITHOUT_IT.search(text)}
    assert not unsaid, f"{unsaid}: say what happens when it's left out, like `(default: this channel)`"


def named(default):
    """How a text names what a bool or a number is without somebody's choice, as a pattern."""
    if isinstance(default, bool):
        return r"default: (yes|on)\b" if default else r"default: no\b(?! change)"
    return rf"default: {default}\b|\b{default} = [^,]*\(default\)"


async def test_the_default_that_a_text_names_is_the_real_one(bot):
    defaults = {
        (c.qualified_name, o.display_name): o.default
        for c in commands(bot)
        for o in c.parameters
        if not o.required and o.default is not None
    }
    assert len(defaults) > 30  # it does find them
    texts = option_texts(bot)
    wrong = {
        name: (default, texts[name])
        for name, default in defaults.items()
        if not re.search(named(default), texts[name])
    }
    assert not wrong


# Options with these names have one text in all commands, from cogs/_options.py. In the commands listed here
# they mean something else, so there the text is their own.
OTHER_MEANING = {
    "cap": "",
    "channel": "bases post, legendboard setchannel, logs clan, pushevent create, pushevent edit, "
    "reminders edit, roster autoping set, roster ping, setup channel, setup clan, track add, track edit",
    "clan": "autorole disable, bases list, bases panel, bases unuse, bases usage, bases use, clan activity, "
    "logs panel, requirements report, roster edit, roster list, setup channel",
    "clans": "flag list, flag summary, reminders create, reminders edit",
    "player": "bases use, caller assign, flag list, pushevent decide, pushevent place, pushevent remove, "
    "roster manage lock, roster manage unlock, track edit, track remove, war remaining",
    "season": "bases usage, cwl attacks, cwl history, cwl stars, export cwl, legends clan, "
    "legends leaderboard, legends logs",
    "user": "autorole refresh, cwl attacks, cwl lineup, cwl members, cwl round, cwl stars, cwl stats, "
    "link create, nickname preview, profile, roster manage add, roster manage remove, todo, war remaining",
}


async def test_the_same_option_has_the_same_text_in_every_command(bot):
    shared = shared_texts()
    own = {name: set() for name in OTHER_MEANING}
    for (command, option), text in option_texts(bot).items():
        if option in own and text not in shared:
            own[option].add(command)
    listed = {option: set(filter(None, names.split(", "))) for option, names in OTHER_MEANING.items()}
    assert own == listed, "use the text from cogs/_options.py, or list the command in OTHER_MEANING"


def characters(sent):
    """What counts towards Discord's limit for one command: all names, texts and values."""
    own = sum(len(str(sent[key])) for key in ("name", "description", "value") if key in sent)
    return own + sum(characters(part) for key in ("options", "choices") for part in sent.get(key, ()))


async def test_whoever_asks_for_a_channel_takes_a_thread_too(bot):
    """And says so, or nobody would look for one in Discord's list."""
    channel = discord.AppCommandOptionType.channel
    asks = {
        (c.qualified_name, o.display_name): o
        for c in commands(bot)
        for o in c.parameters
        if o.type is channel
    }
    assert len(asks) > 15  # it does find them
    assert not {
        name for name, option in asks.items() if set(option.channel_types) != set(CHANNELS_AND_THREADS)
    }
    assert not {name: text for name in asks if "thread" not in (text := option_texts(bot)[name])}


async def test_no_command_is_longer_than_discord_takes(bot):
    sizes = {command.name: characters(command.to_dict(bot.tree)) for command in bot.tree.get_commands()}
    assert sizes["roster"] > 4000  # its groups, their commands, options and choices count too
    assert {name: size for name, size in sizes.items() if size > 8000} == {}


async def test_seasons_have_the_same_name_in_every_command(bot):
    offered = {
        choice.name
        for command in commands(bot)
        for option in command.parameters
        if option.display_name in ("season", "period")
        for choice in option.choices
        if "season" in choice.name.lower()
    }
    assert offered == {"This season", "Last season"}


async def test_every_town_hall_option_goes_up_to_the_newest_one(bot):
    about_town_halls = re.compile(r"town.?hall|(\b|_)th\b", re.IGNORECASE)
    highest = {
        f"/{command.qualified_name} {option.display_name}": option.max_value
        for command in commands(bot)
        for option in command.parameters
        if option.type is discord.AppCommandOptionType.integer
        and about_town_halls.search(f"{command.qualified_name} {option.display_name} {option.description}")
    }
    assert len(highest) > 10  # it does find them
    stuck = {option: top for option, top in highest.items() if top != MAX_TOWN_HALL}
    assert not stuck, f"{stuck}: a Town Hall option ends at MAX_TOWN_HALL (constants.py), not at a number"


async def test_options_follow_the_numbers_of_clan_games_and_raids(bot, monkeypatch):
    """After a game update only the numbers change that the self-hosting guide names."""
    monkeypatch.setattr(capital, "GAMES_PLAYER_CAP", 12_500)
    monkeypatch.setattr(reminders, "RAID_BASE_ATTACKS", 7)
    for cog in ("clangames", "live", "reminders"):
        await bot.reload_extension(f"clashhero.cogs.{cog}")
    options = {(command.qualified_name, o.name): o for command in commands(bot) for o in command.parameters}
    for command in ("reminders create", "reminders edit"):
        assert options[command, "games_below"].max_value == 12_500
        # Nobody ever has more left: the bonus attack is earned with one of them.
        assert options[command, "raid_min_left"].max_value == 7
    for command in ("clangames", "live clan-games"):
        assert "(default: 12,500)" in options[command, "cap"].description
