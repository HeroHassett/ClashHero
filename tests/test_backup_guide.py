"""The backup commands in docs/self-hosting.md, run as they are written there."""

import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import clashhero
from clashhero.db import Database

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "self-hosting.md"
OLD, NEW = "#2PP", "#8QQ"  # an account linked before the backup, one linked after it

# A bot that links an account and is killed right after, so that its newest changes stay in the
# second file next to the database (the write-ahead log).
KILLED_BOT = """
import asyncio, os, signal, sys
from clashhero.db import Database

async def main():
    db = Database(sys.argv[1])
    await db.connect()
    await db.link_player(sys.argv[2], 1)
    os.kill(os.getpid(), signal.SIGKILL)

asyncio.run(main())
"""


@pytest.fixture
def commands():
    """The guide's lines that write a backup and that put one back."""
    section = GUIDE.read_text().split("## Backups")[1].split("\n## ")[0]
    lines = list(dict.fromkeys(re.findall(r'python -c "(.+)"$', section, re.MULTILINE)))
    assert len(lines) == 2, "one line to back up and one to restore, the same with and without Docker"
    return lines


@pytest.fixture
def bot_folder(tmp_path):
    (tmp_path / "data").mkdir()
    return tmp_path


def run(line, folder):
    return subprocess.run([sys.executable, "-c", line], cwd=folder, capture_output=True, text=True)


def killed_bot(folder, tag):
    env = {**os.environ, "PYTHONPATH": str(Path(clashhero.__file__).parents[1])}
    bot = [sys.executable, "-c", KILLED_BOT, "data/clashhero.db", tag]
    assert subprocess.run(bot, cwd=folder, env=env).returncode == -signal.SIGKILL
    assert (folder / "data/clashhero.db-wal").stat().st_size  # not in the database file yet


async def linked(path):
    db = Database(path)
    await db.connect()
    try:
        return {r["player_tag"] for r in await db.fetchall("SELECT player_tag FROM player_links")}
    finally:
        await db.close()


async def test_a_backup_made_while_the_bot_runs_has_the_newest_changes(commands, bot_folder):
    db = Database(bot_folder / "data/clashhero.db")
    await db.connect()
    try:
        await db.link_player(NEW, 1)
        assert run(commands[0], bot_folder).returncode == 0
        shutil.copy(bot_folder / "data/backup.db", bot_folder / "alone.db")  # as `docker compose cp` does
        assert await linked(bot_folder / "alone.db") == {NEW}
    finally:
        await db.close()


async def test_a_backup_replaces_what_a_killed_bot_left_behind(commands, bot_folder):
    killed_bot(bot_folder, OLD)
    assert run(commands[0], bot_folder).returncode == 0
    killed_bot(bot_folder, NEW)
    assert run(commands[1], bot_folder).returncode == 0
    assert await linked(bot_folder / "data/clashhero.db") == {OLD}


async def test_restoring_without_a_backup_in_place_changes_nothing(commands, bot_folder):
    killed_bot(bot_folder, NEW)
    assert run(commands[1], bot_folder).returncode != 0
    assert await linked(bot_folder / "data/clashhero.db") == {NEW}


def test_git_leaves_out_the_backup_in_the_project_folder(tmp_path):
    """It holds members' Discord IDs: in a public fork, `git add .` would publish them."""
    [name] = re.findall(r"^docker compose cp clashhero:/app/data/(\S+) \.$", GUIDE.read_text(), re.MULTILINE)
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    shutil.copy(ROOT / ".gitignore", tmp_path)
    (tmp_path / name).touch()
    found = subprocess.run(["git", "status", "--short"], cwd=tmp_path, capture_output=True, text=True)
    assert found.stdout == "?? .gitignore\n"
