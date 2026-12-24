"""What the bot loads when it starts."""

import logging

from clashhero import bot as bot_module


def test_a_stray_copy_of_a_feature_is_skipped_and_named_in_the_log(tmp_path, monkeypatch, caplog):
    """A file sync can leave "boosts 2.py" next to boosts.py: loading both would stop the bot."""
    for name in ("boosts.py", "boosts 2.py", "_views.py"):
        (tmp_path / name).touch()
    monkeypatch.setattr(bot_module.cogs, "__path__", [str(tmp_path)])
    with caplog.at_level(logging.WARNING):
        assert bot_module.discover_extensions() == ["clashhero.cogs.boosts"]
    assert "boosts 2.py" in caplog.text
