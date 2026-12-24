import asyncio
import sys

import aiosqlite
import pytest

from clashhero import cogs
from clashhero.db import Database


def cog_modules():
    return {name: module for name, module in sys.modules.items() if name.startswith("clashhero.cogs.")}


@pytest.fixture(autouse=True)
def same_cog_modules():
    """Every test starts with the same cog modules: what it patches in one must be what it runs. Loading
    the cogs as the bot does puts a second copy of each into sys.modules, without telling the package."""
    modules, package = cog_modules(), dict(vars(cogs))
    yield
    for name in cog_modules():
        del sys.modules[name]
    sys.modules.update(modules)
    vars(cogs).clear()
    vars(cogs).update(package)


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.connect()
    yield d
    await d.close()


@pytest.fixture
async def quick_clock(monkeypatch):
    """The event loop's clock jumps over waiting, so that what takes hours is tested in no time. It
    stands still while the database works. Returns that clock (seconds)."""
    loop = asyncio.get_running_loop()
    real_time, real_select = loop.time, loop._selector.select
    skipped, working = 0.0, 0

    def counted(call):
        async def counting(*args, **kw):
            nonlocal working
            working += 1
            try:
                return await call(*args, **kw)
            finally:
                working -= 1

        return counting

    def select(timeout=None):
        nonlocal skipped
        if not timeout or working:
            return real_select(timeout)
        events = real_select(0)
        if not events:
            skipped += timeout
        return events

    for name in ("_execute", "close"):
        monkeypatch.setattr(aiosqlite.Connection, name, counted(getattr(aiosqlite.Connection, name)))
    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)
    monkeypatch.setattr(loop._selector, "select", select)
    return loop.time
