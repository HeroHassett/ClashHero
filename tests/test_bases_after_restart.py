"""The private panels of ``/bases`` after the bot was restarted: nothing stands behind their buttons and
menus any more, but they still look alive, so a press has to say how to open a new one. The presses go
through discord.py's own client."""

import asyncio
import importlib.util
import sys
from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import (
    WRONG_LINK,
    act,
    browse_to,
    button,
    edit_form,
    fill_in,
    leaders,
    open_change,
    open_panel,
    pick_player,
    submit,
)
from test_cwl_bases_service import add_bases, event, rows_by_tag, world
from test_reply_views import press

from clashhero.cogs import _base_views as views
from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.cogs._roster_views import EphemeralView
from clashhero.cogs.bases import Bases
from clashhero.repos import bases as base_repo


def running(monkeypatch, module):
    """The bot, started with these views. ``changed``: what the presses changed their messages to."""
    client = discord.Client(intents=discord.Intents.none())
    client.add_dynamic_items(*module.DYNAMIC_ITEMS)  # as cogs/cwl_bases.py does
    client.changed = []

    async def edit_message(self, **kw):
        client.changed.append(kw)

    monkeypatch.setattr(discord.InteractionResponse, "edit_message", edit_message)
    return client


@pytest.fixture
def restarted(monkeypatch):
    """The bot after a restart, which loads its code again."""
    spec = importlib.util.spec_from_file_location("views_after_the_restart", views.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return running(monkeypatch, module)


async def answers(client, view):
    """What each button and menu of ``view`` says when it's pressed (a link opens by itself)."""
    said = {}
    for item in view.children:
        if item.is_dispatchable():
            client.changed.clear()
            press(client, item, 7)
            await asyncio.sleep(0)
            said[getattr(item, "label", None) or item.placeholder] = [
                (kw["embed"].description, kw["view"], kw["attachments"]) for kw in client.changed
            ]
    return said


def panel_again(controls):
    """The one answer of each of ``controls``: the message becomes this text, without the buttons."""
    text = (
        "❌ ClashHero has restarted since this was opened, so its buttons don't work any more. "
        "Open a new panel with `/bases panel`."
    )
    return {control: [(text, None, [])] for control in controls}


async def test_an_old_panel_says_how_to_open_a_new_one(db, monkeypatch, restarted):
    leaders(monkeypatch)
    w = await world(db, monkeypatch)
    panel, _ = await open_panel(w.bot)
    controls = ["Clan", "Add base", "Browse", "Post", "Settings"]
    assert await answers(restarted, panel) == panel_again(controls)


async def test_so_does_everything_that_was_opened_from_it(db, monkeypatch, restarted):
    leaders(monkeypatch)
    w = await world(db, monkeypatch)
    ring, _ = await add_bases(db, "Ring", "Moat")
    panel, _ = await open_panel(w.bot)

    async def opened(view, label):
        it = act(w.bot)
        await button(view, label).callback(it)
        return (it.response.last("send") or it.response.last("edit"))["view"]

    add, settings = await opened(panel, "Add base"), await opened(panel, "Settings")
    assert await answers(restarted, add) == panel_again(["Town Hall of the new base"])
    assert len(settings.children) == 9
    for answer in (await answers(restarted, settings)).values():
        assert [answer] == list(panel_again(["it"]).values())

    pick, browser = await browse_to(w.bot, panel, 16, ring)
    assert await answers(restarted, browser) == panel_again(["Town Hall", "Base"])
    card = pick.followup.sent[-1][1]["view"]
    assert await answers(restarted, card) == panel_again(["Edit", "Delete", "Post"])
    post, delete = await opened(card, "Post"), await opened(card, "Delete")
    assert await answers(restarted, post) == panel_again(["Channel or thread"])
    assert await answers(restarted, delete) == panel_again(["Delete", "Cancel"])


async def test_so_does_a_refused_form(db, monkeypatch, restarted):
    leaders(monkeypatch)
    w = await world(db, monkeypatch)
    (ring,) = await add_bases(db, "Ring")
    _, form = await edit_form(db, w.bot, ring)
    fill_in(form, link=WRONG_LINK)
    refusal = (await submit(form, act(w.bot))).original_edits[-1]["view"]
    assert await answers(restarted, refusal) == panel_again(["Fill in again", "Cancel"])


async def test_so_does_post_below_a_new_base(db, monkeypatch, restarted):
    w = await world(db, monkeypatch)
    added = act(w.bot)
    await Bases.add.callback(Bases(w.bot), added, "Ring", 16)
    assert await answers(restarted, added.followup.sent[-1][1]["view"]) == panel_again(["Post"])


async def test_an_old_change_of_a_base_sends_leaders_back_to_the_round_panel(db, monkeypatch, restarted):
    leaders(monkeypatch)
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    flow = await open_change(w, rid)
    await pick_player(flow, (await rows_by_tag(db, rid))["#P1"]["id"], w.bot)
    said = await answers(restarted, flow)
    assert set(said) == {"Player", "Base"}
    for [(text, view, _)] in said.values():
        assert text.endswith("Press **Change a base** on the round's panel again.") and view is None


async def test_the_round_menu_of_a_usage_list_still_works(db, monkeypatch, restarted):
    await db.add_guild_clan(1, "#2PP")
    ring, moat = await add_bases(db, "Ring", "Moat")
    await base_repo.record_usage(db, ring, "2026-12", 1, "#P1", "#2PP")
    await base_repo.record_usage(db, moat, "2026-12", 2, "#P1", "#2PP")
    asked = act(NS(db=db))
    await Bases.usage.callback(Bases(asked.client), asked, season="2026-12")
    [menu] = asked.response.last("send")["view"].children
    shown = asyncio.get_running_loop().create_future()

    async def answer(interaction, render):
        interaction.guild_id = 1
        embeds, _ = await render()
        shown.set_result([e.description for e in embeds])

    monkeypatch.setattr(sys.modules["views_after_the_restart"], "answer_click", answer)
    restarted.db = db
    press(restarted, menu, 7, values=["1"])
    [text] = await asyncio.wait_for(shown, 10)
    assert text.startswith("**Round 1**") and "Ring" in text


async def test_a_panel_opened_since_the_restart_works(db, monkeypatch):
    leaders(monkeypatch)
    w = await world(db, monkeypatch)
    client, pressed = running(monkeypatch, views), []
    panel, _ = await open_panel(w.bot)
    client._connection.store_view(panel, 7)  # as sending it does

    async def callback(interaction):
        pressed.append(interaction.message.id)

    monkeypatch.setattr(button(panel, "Browse"), "callback", callback)
    press(client, button(panel, "Browse"), 7)
    await asyncio.sleep(0)
    assert pressed == [7] and client.changed == []
    panel.stop()


def test_no_private_view_of_the_bases_is_left_out():
    here = [cls for cls in vars(views).values() if isinstance(cls, type) and cls.__module__ == views.__name__]
    private = [cls for cls in here if issubclass(cls, EphemeralView)]
    assert len(private) > 8 and all(issubclass(cls, views.PanelView) for cls in private)
