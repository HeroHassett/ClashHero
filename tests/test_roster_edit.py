"""Editing a roster's players as lists: ⚙️ on the post, **Edit players** under a new roster and
``/roster manage players`` open a form with a box per group; what would change is shown before it's saved."""

import pytest
from test_roster_flows import (  # noqa: F401  (fixtures)
    FakeBot,
    FakeChannel,
    FakeInteraction,
    add_player,
    buttons,
    click,
    group_ids,
    make,
    new_roster,
    press,
    roster_managers,
    settings,
    text_of,
)

from clashhero.cogs import _roster_edit as edit
from clashhero.cogs import _roster_views as views
from clashhero.repos import rosters as repo
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.resolve import ResolveError

ALL7, SUB, OUT = "Available all 7 days", "Available to sub", "Not participating"
A, B, C, D = "#PY", "#QY", "#LY", "#GY"  # the fake game knows none of them: they're in the database
A, B, C, D = (t + "2008" for t in (A, B, C, D))


# ------------------------------------------------------------------ comparing the lists


def test_who_was_deleted_moved_or_added():
    got = repo.read_edits({A: 1, B: 1, C: 2}, {1: [A, D], 2: [B]})
    assert got == repo.Edits(removed=(C,), placed={D: 1, B: 2}, twice=())
    assert repo.read_edits({A: 1}, {1: [A, A]}) == repo.Edits((), {}, ())


def test_a_player_copied_to_another_list_moves_there():
    """Whoever forgets to delete the line in the old box still means the new one, in either order."""
    assert repo.read_edits({A: 1}, {1: [A], 2: [A]}) == repo.Edits((), {A: 2}, (A,))
    assert repo.read_edits({A: 2}, {1: [A], 2: [A]}) == repo.Edits((), {A: 1}, (A,))
    assert repo.read_edits({}, {1: [A], 2: [A]}) == repo.Edits((), {A: 1}, (A,))


# ------------------------------------------------------------------ the form


async def filled(db, *, without=None, **kw):
    """A CWL roster of four players who may be added without a link: two for all days, one substitute.
    ``without``: a group it doesn't have. Six are one too many for a form."""
    rid = await make(db, allow_unlinked=True, **kw)
    if without:
        await repo.delete_group(db, (await group_ids(db, rid))[without])
    gids = await group_ids(db, rid)
    for tag, name in ((A, "Ann"), (B, "Bo"), (C, "Cy"), (D, "Di")):
        await add_player(db, tag, name=name)
    for tag, group in ((A, ALL7), (B, ALL7), (C, SUB)):
        await repo.add_member(
            db, rid, tag, user_id=None, group_id=gids[group], name=tag, town_hall=16, heroes_total=300
        )
    return rid, gids


def boxes(form) -> dict[str, str]:
    return {label.text: label.component.default or "" for label in form.children}


async def open_form(bot, rid, user_id=7):
    it = await press(views.EditButton(rid), FakeInteraction(bot, user_id))
    return it.response.last("modal")["modal"]


async def send(form, bot, **typed):
    """Send the form with some boxes changed (by the start of the group's name)."""
    for label in form.children:
        new = next(
            (text for start, text in typed.items() if label.text.startswith(start.replace("_", " "))), None
        )
        label.component._value = (label.component.default or "") if new is None else new
    it = FakeInteraction(bot)
    await form.on_submit(it)
    return it


async def where(db, rid) -> dict[str, str]:
    return {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}


async def test_the_gear_opens_a_box_per_group_with_its_players(db, roster_managers):  # noqa: F811
    rid, _ = await filled(db, closed=True)  # a closed roster can still be edited
    form = await open_form(FakeBot(db), rid)
    assert form.title == "Players · CWL"
    assert boxes(form) == {
        "Confirmed": "",
        "Rotators": "",
        "Substitutes": "",
        ALL7: f"{A} Ann\n{B} Bo",
        SUB: f"{C} Cy",
    }
    assert form.children[0].description == edit.HOW and form.children[1].description is None


async def test_only_roster_managers_can_edit(db, roster_managers):  # noqa: F811
    rid, _ = await filled(db)
    bot = FakeBot(db)
    it = await press(views.EditButton(rid), FakeInteraction(bot, 8))
    assert it.response.last("modal") is None and "Roster Manager" in text_of(
        it.response.last("send")["embed"]
    )
    form = await open_form(bot, rid)
    asked = await send(form, bot, Available_all="")
    roster_managers.clear()  # they lose the role before they press Save
    with pytest.raises(MissingManagerRole):
        await press_raw(asked.original_edits[-1]["view"].save, FakeInteraction(bot))
    assert len(await where(db, rid)) == 3


async def press_raw(button, it):
    """Press a button of a private page without its error handler."""
    await button.callback(it)
    return it


async def test_nothing_is_saved_before_the_press(db, roster_managers):  # noqa: F811
    rid, gids = await filled(db, without="Rotators")
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    asked = await send(
        await open_form(bot, rid), bot, Available_all=f"{A}\n{D}", Not=f"{C} Cy", Available_to=""
    )
    page = asked.original_edits[-1]
    text = text_of(page["embed"])
    assert asked.response.last("defer") == {"ephemeral": True, "thinking": True}
    assert "Save these changes to **CWL**?" in text
    assert "**Removed** · 1\n**Bo**" in text
    assert f"**Added to {ALL7}** · 1\n**Di**" in text and f"**Moved to {OUT}** · 1\n**Cy**" in text
    assert buttons(page["view"]) == ["Save", "Edit again"]
    assert await where(db, rid) == {A: ALL7, B: ALL7, C: SUB}

    done = (await click(page["view"], "Save", bot)).original_edits[-1]
    assert await where(db, rid) == {A: ALL7, D: ALL7, C: OUT}
    assert done["embed"].description == "✅ Saved **CWL**: 1 removed · 1 added · 1 moved."
    post = channel.messages[5000].edits[-1]
    assert " Di" in text_of(post["embed"]) and " Bo" not in text_of(post["embed"])


async def test_players_can_still_change_an_answer_that_was_typed_in(db, roster_managers):  # noqa: F811
    """A list of answers isn't a leader's decision; Confirmed and Substitutes are."""
    rid, _ = await filled(db)
    bot = FakeBot(db)
    asked = await send(
        await open_form(bot, rid), bot, Confirmed=A, Available_all="", Available_to=f"{B}\n{C}\n{D}"
    )
    await click(asked.original_edits[-1]["view"], "Save", bot)
    placed = {m["player_tag"]: bool(m["placed_by_manager"]) for m in await repo.list_members(db, rid)}
    assert placed == {A: True, B: False, C: False, D: False}


async def test_what_players_did_meanwhile_stays(db, roster_managers):  # noqa: F811
    rid, gids = await filled(db)
    bot = FakeBot(db)
    form = await open_form(bot, rid)
    await repo.add_member(
        db, rid, D, user_id=None, group_id=gids[ALL7], name="Di", town_hall=16, heroes_total=300
    )  # signs up
    await repo.remove_member(db, rid, C)  # opts out
    asked = await send(form, bot, Available_all=A, Available_to="", Confirmed=C)
    done = (await click(asked.original_edits[-1]["view"], "Save", bot)).original_edits[-1]
    assert await where(db, rid) == {A: ALL7, D: ALL7}
    assert "1 removed" in done["embed"].description and "not on CWL" in text_of(done["embed"])


async def test_who_cant_be_added_is_named_with_the_reason(db, roster_managers):  # noqa: F811
    rid, _ = await filled(db)
    other = await make(db, "Other", allow_unlinked=True)
    await repo.add_member(
        db, other, D, user_id=None, group_id=None, name="Di", town_hall=16, heroes_total=300
    )
    bot = FakeBot(db)
    asked = await send(await open_form(bot, rid), bot, Available_all=f"{A}\n{B}\n{D}\n#2PP0JCCL")
    done = (await click(asked.original_edits[-1]["view"], "Save", bot)).original_edits[-1]
    text = text_of(done["embed"])
    assert "already on Other" in text and "`#2PP0JCCL`: player not found" in text and text.startswith("❌")
    assert await where(db, rid) == {A: ALL7, B: ALL7, C: SUB}


async def test_a_list_pasted_from_another_post(db, roster_managers):  # noqa: F811
    """Place, Town Hall, name and trophies around the tag don't matter; what isn't a player is named."""
    rid, _ = await filled(db)
    bot = FakeBot(db)
    pasted = f"  # TH PLAYER  TAG  TROPHY\n 1 19 Ann ⚡   {A}   5169\n 2 19 Lucy {D} 0"
    asked = await send(await open_form(bot, rid), bot, Available_all=pasted)
    text = text_of(asked.original_edits[-1]["embed"])
    assert "**Removed** · 1\n**Bo**" in text and "**Di**" in text
    assert "**I couldn't read this**" in text and "TROPHY" in text
    await click(asked.original_edits[-1]["view"], "Save", bot)
    assert await where(db, rid) == {A: ALL7, D: ALL7, C: SUB}


async def test_edit_again_keeps_what_was_typed(db, roster_managers):  # noqa: F811
    rid, _ = await filled(db)
    bot = FakeBot(db)
    asked = await send(await open_form(bot, rid), bot, Available_all=f"{A}\n{D}", Available_to=f"{C}\n{A}")
    page = asked.original_edits[-1]
    assert "in two boxes" in text_of(page["embed"]) and f"**Moved to {SUB}** · 1\n**Ann**" in text_of(
        page["embed"]
    )
    again = (await click(page["view"], "Edit again", bot)).response.last("modal")["modal"]
    assert boxes(again)[ALL7] == f"{A}\n{D}"
    second = await send(again, bot, Available_all=f"{A}\n{B}", Available_to=C)
    assert page["view"].is_finished()  # its timeout would grey out the new page's buttons
    assert second.response.last("defer") == {}  # the same message shows the new page
    page = second.original_edits[-1]
    assert "Nothing would change on **CWL**." in text_of(page["embed"]) and buttons(page["view"]) == [
        "Edit again"
    ]


async def test_a_failed_save_can_be_tried_again(db, roster_managers, monkeypatch):  # noqa: F811
    rid, _ = await filled(db)
    bot = FakeBot(db)
    page = (await send(await open_form(bot, rid), bot, Available_all=A)).original_edits[-1]

    async def fails(*args):
        raise RuntimeError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(edit, "save_edits", fails)
        it = FakeInteraction(bot)
        with pytest.raises(RuntimeError):
            await press_raw(page["view"].save, it)
    assert it.original_edits[-1] == {"embed": page["embed"], "view": page["view"]}
    await click(page["view"], "Save", bot)
    assert await where(db, rid) == {A: ALL7, C: SUB}


async def test_who_steps_out_frees_a_place_for_who_comes_in(db, roster_managers):  # noqa: F811
    rid, _ = await filled(db, without="Rotators", max_members=3)  # full
    bot = FakeBot(db)
    asked = await send(await open_form(bot, rid), bot, Available_all=f"{A}\n{B}\n{D}", Available_to="", Not=C)
    done = (await click(asked.original_edits[-1]["view"], "Save", bot)).original_edits[-1]
    assert done["embed"].description == "✅ Saved **CWL**: 1 added · 1 moved."
    assert await where(db, rid) == {A: ALL7, B: ALL7, C: OUT, D: ALL7}


async def test_a_group_deleted_meanwhile_changes_nothing(db, roster_managers):  # noqa: F811
    rid, gids = await filled(db, without="Rotators")
    bot = FakeBot(db)
    asked = await send(await open_form(bot, rid), bot, Available_all="", Not=A)
    await repo.delete_group(db, gids[OUT])
    with pytest.raises(ResolveError, match="was deleted meanwhile"):
        await press_raw(asked.original_edits[-1]["view"].save, FakeInteraction(bot))
    assert await where(db, rid) == {A: ALL7, B: ALL7, C: SUB}


async def test_more_groups_than_boxes_are_picked_first(db, roster_managers):  # noqa: F811
    rid, gids = await filled(db)
    extra = await repo.create_group(db, rid, "Reserve")
    bot = FakeBot(db)
    it = await press(views.EditButton(rid), FakeInteraction(bot))
    (menu,) = it.response.last("send")["view"].children
    assert (menu.min_values, menu.max_values, len(menu.options)) == (1, 5, 7)
    menu._values = [str(gids[ALL7]), str(extra)]
    picked = FakeInteraction(bot)
    await menu.callback(picked)
    form = picked.response.last("modal")["modal"]
    assert boxes(form) == {ALL7: f"{A} Ann\n{B} Bo", "Reserve": ""}
    asked = await send(form, bot, Reserve=f"{A}\n{C}", Available_all=B)  # Cy's box isn't in this form
    await click(asked.original_edits[-1]["view"], "Save", bot)
    assert await where(db, rid) == {A: "Reserve", B: ALL7, C: "Reserve"}


async def test_players_without_a_group_can_be_edited_too(db, roster_managers):  # noqa: F811
    rid, gids = await filled(db)
    await repo.delete_group(db, gids[SUB])
    form = await open_form(FakeBot(db), rid)
    assert boxes(form)["No group"] == f"{C} Cy"


async def test_a_long_list_fits(db, roster_managers):  # noqa: F811
    players = {f"#{i:09d}": "Ｗ" * 15 for i in range(150)}
    text = edit.box_text(players)
    assert len(text) <= edit.BOX_MAX and text.splitlines() == list(players)
    assert edit.box_text({A: "Ann"}) == f"{A} Ann"


# ------------------------------------------------------------------ the other ways in


@pytest.mark.parametrize("how", ["create", "clone"])
async def test_a_new_roster_can_be_filled_from_its_answer(db, settings, roster_managers, how):  # noqa: F811
    answer = await new_roster(settings, how)
    assert buttons(answer["view"]) == ["Post", "Edit players"]
    form = (await click(answer["view"], "Edit players", settings.bot)).response.last("modal")["modal"]
    assert form.title == "Players · New" and set(boxes(form).values()) == {""}


async def test_the_command_opens_the_form(db, settings, roster_managers):  # noqa: F811
    rid, _ = await filled(db)
    it = FakeInteraction(settings.bot)
    await settings.manage_players.callback(settings, it, str(rid))
    assert boxes(it.response.last("modal")["modal"])[SUB] == f"{C} Cy"
