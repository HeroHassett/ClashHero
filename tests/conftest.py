import sys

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
