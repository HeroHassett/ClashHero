import re
from pathlib import Path

from clashhero.commands_doc import GUIDES, build

ROOT = Path(__file__).resolve().parents[1]


def heading_id(title):
    """The id the website and GitHub give a heading: lowercase, hyphens for spaces, no other signs."""
    return re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")


async def test_commands_page_is_up_to_date():
    page = ROOT / "docs" / "commands.md"
    assert page.read_text() == await build(), (
        "docs/commands.md is out of date: run `uv run python -m clashhero.commands_doc`"
    )


async def test_every_topic_can_be_reached_from_the_top_of_the_page():
    page = await build()
    topics = re.findall(r"^## (.+)$", page, re.MULTILINE)
    links = re.findall(r'^<li.*?><a href="#(.+)">(.+)</a></li>$', page, re.MULTILINE)
    assert links == [(heading_id(t), t) for t in topics]


async def test_the_links_to_the_topics_stand_side_by_side():
    """One below the other they'd fill a screen before the first command."""
    [style] = re.findall(r'^<ul style="(.+)">$', await build(), re.MULTILINE)
    assert style.startswith("columns: ")


async def test_commands_for_managers_have_a_lock():
    page = await build()
    assert re.search(r"^\| `/roster create .*` \| 🔒 ", page, re.MULTILINE)
    assert re.search(r"^\| `/roster signup .*` \| (?!🔒)", page, re.MULTILINE)


async def test_a_topic_with_a_guide_links_to_it():
    page = await build()
    for topic, (name, file) in GUIDES.items():
        section = page.split(f"\n## {topic}\n")[1].split("\n## ")[0]
        assert f"[{name}]({file}.md)" in section and (ROOT / "docs" / f"{file}.md").is_file()


async def test_every_command_named_in_the_guides_exists():
    """Written out in full: `/live` alone is a group of commands, not one to use."""
    commands = set(re.findall(r"^\| `/([a-z -]+?)(?: [<\[].*)?` \|", await build(), re.MULTILINE))
    legal = ("docs/privacy-policy.md", "docs/terms-of-service.md")
    for guide in ("README.md", "docs/index.html", "docs/self-hosting.md", *legal):
        named = re.findall(r"(?:`|<code>)/([a-z][a-z -]*)(?:`|</code>)", (ROOT / guide).read_text())
        assert named and set(named) <= commands, (guide, set(named) - commands)


def test_links_to_a_heading_in_the_guides_lead_to_one():
    for page in (ROOT / "CONTRIBUTING.md", ROOT / "README.md", *(ROOT / "docs").glob("*.md")):
        for path, anchor in re.findall(r"\]\(([\w./-]*)#([\w-]+)\)", page.read_text()):
            text = (page.parent / path if path else page).read_text()
            headings = re.findall(r"^#+ (.+)$", text, re.MULTILINE)
            assert anchor in map(heading_id, headings), (page.name, path, anchor)


async def test_renamed_options_show_their_discord_name():
    page = await build()
    assert "`/autoboard create <board> <schedule> [channel] [clans] [time] " in page  # renamed from `at`
    assert "[cwl_seasons] [ranked_weeks] [scoring] [apply]`" in page  # /roster suggest, renamed from `preset`


async def test_bases_commands_are_listed():
    page = await build()
    assert "| `/bases panel [clan]` |" in page
    assert "| `/bases usage [clan] [season]` |" in page
    assert "| `/bases list [town_hall] [type] [unused_only] [clan]` |" in page
    assert "| `/bases use <name> [war_round] [player] [clan]` |" in page
    assert "| `/bases unuse <name> [war_round] [clan]` |" in page
