"""Generate docs/commands.md (the website's Commands page) from the bot's real slash commands.

    uv run python -m clashhero.commands_doc        # rewrite docs/commands.md

tests/test_commands_doc.py fails if the page is out of date, so it can't drift from the code.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from discord import app_commands

SECTION_TITLES = {
    "Setup": "Server setup",
    "Accounts": "Accounts",
    "Logs": "Logs",
    "Live": "Live messages",
    "Reminders": "Reminders",
    "Todo": "To-do and activity",
    "Autoboards": "Scheduled boards",
    "Legends": "Legends and ranked",
    "PushEvents": "Push events",
    "War": "War",
    "CWL": "Clan War League",
    "Capital": "Clan Capital",
    "ClanGames": "Clan Games",
    "Info": "Clan and player info",
    "Summary": "Family summaries",
    "Army": "Armies and Super Troops",
    "Boosts": "Armies and Super Troops",
    "Rosters": "Rosters",
    "Bases": "Bases",
    "Requirements": "Clan requirements",
    "Flags": "Bans and strikes",
    "Autoroles": "Autoroles and nicknames",
    "Export": "Exports",
    "Status": "About, status and privacy",
    "Privacy": "About, status and privacy",
}
MOVED = {"help": "About, status and privacy"}  # a command in a cog that is about something else
# Topic -> (icon: a key of utils.style.ICONS, or an emoji; what it's for, kept to 60 characters for the
# menu on a phone). Shown by /help and on the Commands page.
SECTION_ABOUT = {
    "Server setup": ("⚙️", "Link clans, choose manager roles, check permissions"),
    "Accounts": ("🔗", "Link and verify accounts, see who owns one"),
    "Logs": ("📜", "Joins, donations, upgrades and wars, posted as they happen"),
    "Live messages": ("📡", "One message that keeps itself up to date: clan, war, CWL"),
    "Reminders": ("🔔", "Ping members who still have attacks left"),
    "To-do and activity": ("done", "What you still have to do, and who has gone quiet"),
    "Scheduled boards": ("📅", "Rankings posted every day, week or season"),
    "Legends and ranked": ("legend", "Legend days and seasons, armies, alerts, leaderboards"),
    "Push events": ("trophy", "Prizes for the clan's best finishes of a legend season"),
    "War": ("war", "The current war, target calls, three-star rates, past wars"),
    "Clan War League": ("cwl", "Standings, rounds, stars and missed attacks"),
    "Clan Capital": ("capital", "Raid Weekends and Capital Gold"),
    "Clan Games": ("games", "Everyone's points"),
    "Clan and player info": ("clan", "Clan and player profiles, upgrades, activity, donations"),
    "Family summaries": ("📊", "All your clans side by side"),
    "Armies and Super Troops": ("troops", "What's in an army link, and who has a Super Troop active"),
    "Rosters": ("📋", "Signups for CWL and wars, suggested lineups, pings"),
    "Bases": ("🧱", "Your base library, and a new base for each player in CWL"),
    "Clan requirements": ("📏", "What it takes to join and stay, and who doesn't meet it"),
    "Bans and strikes": ("warning", "Notes on players, and a warning when one joins"),
    "Autoroles and nicknames": ("🏷️", "Roles and nicknames that follow the game"),
    "Exports": ("📁", "Spreadsheets of members, wars, CWL and more"),
    "About, status and privacy": ("ℹ️", "Is everything running? See or delete the data about you"),
}
# The commands most people want first; the rest of a topic follows alphabetically.
FIRST = (
    "setup clan",
    "setup list",
    "debug",
    "config roles",
    "link create",
    "logs panel",
    "live war",
    "live clan",
    "reminders create",
    "todo",
    "autoboard create",
    "legends day",
    "legends logs",
    "legends leaderboard",
    "track add",
    "pushevent create",
    "pushevent results",
    "pushevent place",
    "war current",
    "war remaining",
    "stats attacks",
    "cwl stats",
    "cwl stars",
    "capital raids",
    "clan info",
    "clan members",
    "player info",
    "roster create",
    "roster post",
    "roster suggest",
    "roster show",
    "roster ping",
    "bases panel",
    "requirements setup",
    "requirements check",
    "requirements report",
    "flag create",
    "autorole clan-roles",
    "autorole town-hall",
    "autorole refresh",
    "nickname config",
    "export members",
)
# (command, what it does): what a manager of a new server does first, on the first page of /help and at
# the top of the Commands page.
GET_STARTED = (
    ("setup clan", "link your clan"),
    ("logs panel", "post joins, donations and wars in a channel"),
    ("reminders create", "ping members with attacks left"),
    ("link create", "members link their accounts"),
)
# Topics that a guide on the website goes through step by step: (its name, its page in docs/).
CWL_GUIDE, PUSH_GUIDE = ("CWL guide", "cwl-guide"), ("Push event guide", "push-event-guide")
REQUIREMENTS_GUIDE = ("Requirements guide", "requirements-guide")
GUIDES = {
    "Clan War League": CWL_GUIDE,
    "Rosters": CWL_GUIDE,
    "Bases": CWL_GUIDE,
    "Push events": PUSH_GUIDE,
    "Clan requirements": REQUIREMENTS_GUIDE,
}
GET_STARTED_TITLE = f"Set up your server in {len(GET_STARTED)} steps"
COMMON = (  # what people mostly come for, on the first page of /help
    ("todo", "what you still have to do"),
    ("war remaining", "who hasn't attacked yet"),
    ("war current", "the war right now"),
    ("stats attacks", "who triples most"),
    ("cwl stats", "the CWL standings"),
    ("roster list", "CWL rosters and signups"),
    ("legends day", "your legend attacks today"),
    ("track add", "alerts for legend battles"),
    ("player info", "look up a player"),
)
# These refuse ordinary members inside the command: a clan's own verified leader can use them too.
LEADERS_TOO = frozenset({"setup clan"})

HEADER = """---
title: ClashHero Commands
---

# ClashHero commands

Type `/` in Discord to use these. `<options>` are needed, `[options]` are not. Times you type are in
UTC unless the option says otherwise. 🔒 marks commands for managers: they need **Manage Server** or the
matching role set with `/config roles`.

"""

FOOTER = """
---

This page is generated from the bot's code, so it always matches what the bot can do.
"""


def _usage(cmd: app_commands.Command) -> str:
    parts = [f"/{cmd.qualified_name}"]
    for p in cmd.parameters:
        parts.append(f"<{p.display_name}>" if p.required else f"[{p.display_name}]")
    return " ".join(parts)


def for_managers(cmd: app_commands.Command) -> bool:
    """Whether ordinary members can't use it."""
    checked = any(getattr(check, "managers_only", False) for check in cmd.checks)
    return checked or cmd.qualified_name in LEADERS_TOO


def server_only(cmd: app_commands.Command) -> bool:
    """Whether it can't be used in a direct message. Discord goes by the first word's setting alone."""
    return (cmd.root_parent or cmd).guild_only


def _rank(cmd: app_commands.Command) -> tuple[int, str]:
    name = cmd.qualified_name
    return (FIRST.index(name) if name in FIRST else len(FIRST), name)


def sections(bot) -> dict[str, list[app_commands.Command]]:
    """{topic: its commands} for every loaded command, in the order /help and the Commands page list
    them."""
    found: dict[str, list[app_commands.Command]] = {}
    for cog_name, cog in bot.cogs.items():
        topic = SECTION_TITLES.get(cog_name, cog_name)
        for cmd in cog.walk_app_commands():
            if not isinstance(cmd, app_commands.Group):
                found.setdefault(MOVED.get(cmd.qualified_name, topic), []).append(cmd)
    order = list(SECTION_TITLES.values())
    titles = sorted(found, key=lambda t: (order.index(t) if t in order else len(order), t))
    return {title: sorted(found[title], key=_rank) for title in titles}


def _anchor(title: str) -> str:
    """The id a heading gets on the website and on GitHub."""
    return title.lower().replace(",", "").replace(" ", "-")


def render(bot) -> str:
    topics = sections(bot)
    out = [HEADER, f"**{GET_STARTED_TITLE}**\n\n"]
    out += [f"{i}. `/{name}`: {text}\n" for i, (name, text) in enumerate(GET_STARTED, 1)]
    # In columns: one below the other, the links would fill a screen. The class is for the website's
    # style sheet; GitHub shows a plain list.
    out.append('\n**All commands by topic**\n\n<div class="topics">\n<ul style="columns: 3 8.5em">\n')
    for i, title in enumerate(topics):
        top = "" if i else ' style="margin-top: 0"'  # level with the other columns, which start without
        out.append(f'<li{top}><a href="#{_anchor(title)}">{title}</a></li>\n')
    out.append("</ul>\n</div>\n\n")
    for title, cmds in topics.items():
        about = SECTION_ABOUT.get(title, ("", ""))[1]
        out.append(f"## {title}\n\n" + (f"{about}\n\n" if about else ""))
        if title in GUIDES:
            name, page = GUIDES[title]
            out.append(f"New to this? The [{name}]({page}.md) goes through it step by step.\n\n")
        out.append("| Command | What it does |\n| --- | --- |\n")
        for cmd in cmds:
            lock = "🔒 " if for_managers(cmd) else ""
            out.append(f"| `{_usage(cmd)}` | {lock}{cmd.description.replace('|', '/')} |\n")
        out.append("\n")
    out.append(FOOTER)
    return "".join(out).rstrip() + "\n"


async def build() -> str:
    """Load every cog offline (no Discord or Clash login) and render the page."""
    from clashhero.bot import ClashHeroBot, discover_extensions
    from clashhero.config import Config

    bot = ClashHeroBot(Config("-", "-", "-", "-", Path(":memory:"), None, 60, 60, 120, 600, "WARNING"))
    await bot.db.connect()
    try:
        for ext in discover_extensions():
            await bot.load_extension(ext)
        return render(bot)
    finally:
        for name in list(bot.cogs):
            await bot.remove_cog(name)
        await bot.db.close()


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("docs/commands.md")
    path.write_text(asyncio.run(build()))
    print(f"Wrote {path}")


if __name__ == "__main__":
    main()
