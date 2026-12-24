"""What the bot loads when it starts."""

import logging
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from clashhero import bot as bot_module
from clashhero.config import Config


def test_a_stray_copy_of_a_feature_is_skipped_and_named_in_the_log(tmp_path, monkeypatch, caplog):
    """A file sync can leave "boosts 2.py" next to boosts.py: loading both would stop the bot."""
    for name in ("boosts.py", "boosts 2.py", "_views.py"):
        (tmp_path / name).touch()
    monkeypatch.setattr(bot_module.cogs, "__path__", [str(tmp_path)])
    with caplog.at_level(logging.WARNING):
        assert bot_module.discover_extensions() == ["clashhero.cogs.boosts"]
    assert "boosts 2.py" in caplog.text


@pytest.mark.parametrize("dev_guild", [None, 5])
async def test_the_bot_keeps_the_ids_discord_gives_its_commands(monkeypatch, dev_guild):
    """Discord shows a command to tap by its id, which only the sync at the start returns."""
    monkeypatch.setattr(bot_module, "discover_extensions", list)
    config = Config("-", "-", "-", "-", Path(":memory:"), dev_guild, 60, 60, 120, 600, "INFO")
    bot = bot_module.ClashHeroBot(config)

    async def nothing():
        pass

    async def sync(*, guild=None):
        return [NS(name="setup", id=42), NS(name="todo", id=43)]

    monkeypatch.setattr(bot, "connect_clash_api", nothing)
    monkeypatch.setattr(bot, "_sync_emojis", nothing)
    monkeypatch.setattr(bot.tree, "sync", sync)
    try:
        await bot.setup_hook()
        assert bot.command_ids == {"setup": 42, "todo": 43}
    finally:
        await bot.db.close()
