import sys

import pytest

from clashhero.db import Database


@pytest.fixture(autouse=True)
def same_cog_modules():
    """Rendering the command page loads every cog, which puts a second copy of each module into
    sys.modules. Put the first ones back: what a test patches in a module must be what it runs."""
    before = {name: module for name, module in sys.modules.items() if name.startswith("clashhero.cogs.")}
    yield
    sys.modules.update(before)


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.connect()
    yield d
    await d.close()
