"""The guides on the website (docs/cwl-guide.md, docs/push-event-guide.md and docs/requirements-guide.md) say
what the bot really does: its commands and options, buttons, groups, numbers and examples."""

import asyncio
import functools
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path

import pytest
import test_requirement_check as checking
import test_requirement_embeds as reporting

from clashhero.bot import ClashHeroBot, discover_extensions
from clashhero.cogs._requirement_page import SWITCHES
from clashhero.commands_doc import GUIDES, sections
from clashhero.config import Config
from clashhero.repos import roster_scoring as scoring
from clashhero.repos import rosters as repo
from clashhero.repos.push_text import MAX_DAYS, read_prizes
from clashhero.repos.requirement_rules import GROUPS, RULES
from clashhero.repos.requirements import Skip
from clashhero.repos.roster_weights import FACTORS, LABELS, PRESETS, describe
from clashhero.repos.war_facts import Missed, WarFacts
from clashhero.utils import checks, cwl_leagues, ranked

ROOT = Path(__file__).resolve().parents[1]
CWL = (ROOT / "docs" / "cwl-guide.md").read_text()
PUSH = (ROOT / "docs" / "push-event-guide.md").read_text()
REQUIREMENTS = (ROOT / "docs" / "requirements-guide.md").read_text()
SOURCE = "\n".join(p.read_text() for p in (ROOT / "src" / "clashhero").rglob("*.py"))


async def read_topics():
    bot = ClashHeroBot(Config("-", "-", "-", "-", Path(":memory:"), None, 60, 60, 120, 600, "WARNING"))
    await bot._async_setup_hook()  # its loops then wait for the bot to be ready, which it never is
    await bot.db.connect()
    for ext in discover_extensions():
        await bot.load_extension(ext)
    found = {
        topic: {cmd.qualified_name: {p.display_name for p in cmd.parameters} for cmd in cmds}
        for topic, cmds in sections(bot).items()
    }
    for name in list(bot.cogs):
        await bot.remove_cog(name)
    await bot.db.close()
    return found


@functools.cache
def topics_once():
    return asyncio.run(read_topics())


@pytest.fixture
def topics():
    """{topic of /help: {command: its options}}. Read within a test, not in a fixture of the module's:
    only then are the cogs' modules put back afterwards (see conftest.py)."""
    return topics_once()


@pytest.fixture
def commands(topics):
    """{command: its options}"""
    return {name: options for cmds in topics.values() for name, options in cmds.items()}


def rows(page, heading):
    """{first cell: the rest} of the first table below a heading or a sentence."""
    table = re.search(r"\n\|.*?\n\n", page[page.index(heading) :] + "\n\n", re.DOTALL)[0]
    cells = [[c.strip() for c in line.strip("|").split(" | ")] for line in table.strip().split("\n")[2:]]
    return {first: " | ".join(rest).rstrip(" |") for first, *rest in cells}


def typed(page):
    """Every command a guide shows, in a sentence or a box of its own."""
    return re.findall(r"`(/[^`]+)`", page) + re.findall(r"^(/.+)$", page, re.MULTILINE)


@pytest.mark.parametrize("page", [CWL, PUSH, REQUIREMENTS], ids=["cwl", "push", "requirements"])
def test_every_command_in_a_guide_exists_with_its_options(commands, page):
    for text in typed(page):
        words = text[1:].split(" ")
        name = next((n for i in range(len(words), 0, -1) if (n := " ".join(words[:i])) in commands), None)
        assert name, text
        options = set(re.findall(r"\b([a-z_]+):", text))
        assert options <= commands[name], (text, options - commands[name])


def test_the_guides_leave_no_command_out(topics):
    for topic, (_, page) in GUIDES.items():
        text = (ROOT / "docs" / f"{page}.md").read_text()
        for name in topics[topic]:
            assert f"/{name}`" in text or f"/{name} " in text, name


@pytest.mark.parametrize(
    ("page", "heading", "command", "elsewhere"),
    [
        (CWL, "Everything else is optional:", "roster create", {"clan", "name"}),
        (PUSH, "### The command", "pushevent create", set()),
    ],
    ids=["cwl", "push"],
)
def test_the_tables_of_options_are_complete(commands, page, heading, command, elsewhere):
    named = {o for cell in rows(page, heading) for o in re.findall(r"`(\w+)`", cell)}
    assert named == commands[command] - elsewhere


BUTTONS = {
    CWL: "Post, Sign up, Opt out, Refresh, Save, Apply lineup, Post for everyone here, Change weights, Undo, "
    "Always after Apply, Switch on, Add base, Settings, Change a base, Re-pick, Send now, Base set ✅, "
    "Delivery, New bases, Only if 3-starred, Auto-send, Reminders, Reuse when out",
    PUSH: "Post it, Edit, Cancel, Post winners, Update winners, Post full results here, Copy as text, "
    "Count them, Skip them, Let the rules decide, Prizes by place in the clan, Prizes by global rank, "
    "Players, Days in the clan, Note",
    REQUIREMENTS: "Copy from another clan, Accounts to leave out, Who's not there yet, Excuse somebody, "
    "They're fine with us, Leave them out this season, Leave them out for good, "
    "Count the rules for them again, Post for everyone here",
}


@pytest.mark.parametrize("page", [CWL, PUSH, REQUIREMENTS], ids=["cwl", "push", "requirements"])
def test_the_buttons_have_the_names_they_have_in_discord(page):
    for label in BUTTONS[page].split(", "):
        assert f"**{label}" in page and f'"{label}' in SOURCE, label


# ------------------------------------------------------------------ CWL


def test_the_groups_are_a_new_rosters_groups():
    named = [cell.strip("*") for cell in rows(CWL, "### What the groups mean")]
    assert named == [name for name, _ in repo.CWL_GROUPS]


def test_the_names_the_bot_understands_as_backups():
    [names] = re.findall(r"The bot understands such names\. (.+?) all\nmean", CWL, re.DOTALL)
    assert all(repo.is_backup(name) for name in re.findall(r'"([^"]+)"', names))


def test_the_usual_size_of_a_lineup():
    assert scoring.default_rotators(15) == 2 and "**Rotators:** the next 2 " in CWL
    assert scoring.default_rotators(30) == 4 and "a team of 30 gets 4." in CWL


def test_the_weights_a_cwl_roster_starts_with():
    parts = rows(CWL, "They're made of seven parts")
    read = {m[1]: int(m[2]) for cell in parts if (m := re.fullmatch(r"\*\*(.+)\*\*, (\d+)%", cell))}
    _, first = PRESETS["cwl_first"]
    assert read == {LABELS[f]: first[f] for f in FACTORS}


def test_the_other_sets_of_weights():
    sets = {name: describe(weights) for key, (name, weights) in PRESETS.items() if key != "cwl_first"}
    assert {cell.strip("*"): text for cell, text in rows(CWL, "which\nyou choose with").items()} == sets


def shares(table):
    """{league: percent} of a table that names up to three leagues in a line, such as Titan I / II / III."""
    found = {}
    for cell, text in table.items():
        name, _, first = cell.partition(" ")
        numbers = [n.strip() for n in first.split("/")]
        for number, percent in zip(numbers, re.findall(r"(\d+)%", text), strict=True):
            found[f"{name} {number}".strip()] = int(percent)
    return found


def test_what_an_attack_counts_in_each_war_league():
    told = shares(rows(CWL, "What an attack counts in each league"))
    real = {k.replace(" League", ""): round(v * 100) for k, v in cwl_leagues.ATTACK_SHARES.items()}
    assert told == real


def test_what_an_attack_counts_in_each_ranked_league():
    told = shares(rows(CWL, "| Unranked | 43% |"))
    leagues = [*reversed(ranked.LEAGUE_TIERS)][: len(told)]
    assert told == {n.replace(" League", ""): round(ranked.attack_share(n) * 100) for n in leagues}


# ------------------------------------------------------------------ push events


def test_the_prizes_shown_can_be_typed_like_that():
    places, ranks = re.findall(r"```text\n((?:1st|Top).+?)\n```", PUSH, re.DOTALL)
    assert not read_prizes(places, ranks=False).problems and not read_prizes(ranks, ranks=True).problems
    for line in ("1st: $50 + Gold Pass", "4th-10th $10"):
        assert f"`{line}`" in PUSH and not read_prizes(line, ranks=False).problems


def test_a_season_has_as_many_resets_as_the_guide_says():
    assert f"the season's {MAX_DAYS} daily resets" in PUSH


# ------------------------------------------------------------------ requirements


def bold(table):
    """What stands in the first cells of a table."""
    return [cell.strip("*") for cell in table]


def test_every_box_of_the_forms_is_explained():
    for key, group in GROUPS.items():
        if key != "strikes":  # that one is told without a table
            asked = [RULES[rule].ask for rule in group.rules]
            assert bold(rows(REQUIREMENTS, f"### {group.name}")) == asked
        assert f"### {group.name}\n" in REQUIREMENTS


def test_the_switches_and_the_parts_of_a_report_have_their_names():
    assert bold(rows(REQUIREMENTS, "## What the bot posts by itself")) == [*SWITCHES.values()]
    for part in bold(rows(REQUIREMENTS, "| Part | Who stands there |\n")):
        assert f'"{part}"' in SOURCE, part


def figure(title):
    """The lines of an example in the guide, as they're read."""
    [shown] = [
        x for x in re.findall(r'<div class="post-card">(.*?)</div>', REQUIREMENTS, re.DOTALL) if title in x
    ]
    lines = re.sub(r"\s*(?:<br>|</p>)\s*", "\n", shown.replace("<br>\n", "<br>"))
    return [" ".join(unescape(re.sub(r"<[^>]+>", "", x)).split()) for x in lines.split("\n") if x.strip()]


def as_read(said):
    """What the bot says, without what a page on the web shows in another way."""
    said = re.sub(r"<t:\d+:R>", "2 days ago", re.sub(r"<t:\d+:d>", "November 15, 2026", said))
    said = re.sub(r"^(?:## |-# )|\*\*|TH\d+ |[\[\]]", "", said, flags=re.MULTILINE)
    return [line for line in said.split("\n") if line.strip()]


def test_the_report_that_is_shown_reads_as_the_bots():
    now = datetime(2027, 1, 13, 18, tzinfo=UTC)
    rules = {"town_hall": 17, "league": "Legend League III", "wars": 4, "war_missed": 4}
    rules |= {"cwl_missed": 1, "cwl_wars": 1}

    def fought(wars, **more):
        return {"wars": {reporting.RAVENS: WarFacts(wars=wars, played=wars, **more)}}

    member, new = reporting.member, {"new": True, "joined": now - timedelta(days=2), "came_from": "Crows"}
    report = reporting.report(
        rules,
        member("Alice", town_hall=16, **new),
        member("Bob", **fought(5, missed=[Missed(None, "Owls", 4)])),
        member("Cara", **fought(4, cwl_missed=[Missed(None, "Owls", 1)])),
        member("Dan", first_cwl_after=0),
        member("Eve", town_hall=16, **fought(4)),
        member("Finn", best_league="Electro League 33", **fought(2)),
        member("Gus"),
        now=now,
        skips=[Skip("#GUS", "all", None, now)],
    )
    assert figure("Reached a limit") == as_read(reporting.text(reporting.shown(report)))


async def test_the_check_that_is_shown_reads_as_the_bots(db, monkeypatch):
    world, alice, three = checking.World(db, monkeypatch), "#2PP0JCCL", "Legend League III"
    monkeypatch.setattr(checks, "has_permission", lambda interaction, scope="bot": asyncio.sleep(0, True))
    await world.clan(checking.RAVENS, "Ravens", members=48, town_hall=18, league=three, heroes=0)
    await world.clan(checking.CROWS, "Crows", members=41, town_hall=17, heroes=10)
    await world.clan(checking.OWLS, "Owls", members=44, town_hall=15)
    world.game.add(alice, "Alice", th=17, league=three, rushed=4)
    await world.move(alice, checking.RAVENS, "join", checking.ago(200))
    await world.move(alice, checking.RAVENS, "leave", checking.ago(60))
    await world.flag(alice, "strike")
    said = checking.answer(await world.check(alice, checking.LEADER))
    assert figure("Alice (#2PP0JCCL)") == as_read(said)
