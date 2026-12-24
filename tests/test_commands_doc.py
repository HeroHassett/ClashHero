from pathlib import Path

from clashhero.commands_doc import build


async def test_commands_page_is_up_to_date():
    page = Path(__file__).resolve().parents[1] / "docs" / "commands.md"
    assert page.read_text() == await build(), (
        "docs/commands.md is out of date: run `uv run python -m clashhero.commands_doc`"
    )


async def test_renamed_options_show_their_discord_name():
    page = await build()
    assert "`/autoboard create board schedule [channel] [clans] [time] " in page  # renamed from `at`
    assert "[cwl_seasons] [scoring] [apply]`" in page  # /roster suggest, renamed from `preset`


async def test_bases_commands_are_listed():
    page = await build()
    assert "| `/bases panel [clan]` |" in page
    assert "| `/bases usage [clan] [season]` |" in page
    assert "| `/bases list [town_hall] [type] [unused_only] [clan]` |" in page
    assert "| `/bases use name [war_round] [player] [clan]` |" in page
    assert "| `/bases unuse name [war_round] [clan]` |" in page
