"""The members' side of a roster: signing up, saying no and taking an account off, each with one press on
the private page behind a button of the post, and what the answer and the leaders' log say then."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from test_accounts_links import api_player
from test_link_account import Pages
from test_roster_flows import (
    FUTURE,
    PAST,
    FakeBot,
    FakeGuild,
    FakeInteraction,
    FakeMember,
    add_player,
    group_ids,
    make,
    text_of,
)

from clashhero.cogs import _roster_views as views
from clashhero.cogs import rosters as cog_mod
from clashhero.cogs.accounts import Accounts
from clashhero.repos import rosters as repo
from clashhero.repos.roster_weights import preset_setting
from clashhero.utils.resolve import ResolveError
from clashhero.utils.style import FAILURE, SUCCESS

ME, OTHER, LEADER = 7, 8, 1
SEVEN, SUB, OUT = "Available all 7 days", "Available to sub", "Not participating"
GREEN, BLUE, GREY = discord.ButtonStyle.success, discord.ButtonStyle.primary, discord.ButtonStyle.secondary


class Member(Pages):
    """Somebody who presses the buttons below a roster's post."""

    def __init__(self, db, roster_id, user_id=ME):
        super().__init__(FakeBot(db), user_id)
        self.db, self.roster_id = db, roster_id

    async def _open(self, button):
        it = self.click()
        await button.callback(it)
        self.page = it.response.last("send")
        assert self.page["ephemeral"] is True
        return self.page

    async def sign_up(self):
        return await self._open(views.SignupButton(self.roster_id))

    async def opt_out(self):
        return await self._open(views.OptOutButton(self.roster_id))

    async def where(self):
        return await where(self.db, self.roster_id)

    async def asked_again(self):
        """Whether the ping for who hasn't answered still reaches them."""
        roster = await repo.get_roster(self.db, self.roster_id)
        return self.user_id in await views.unregistered_targets(self.db, roster)


async def put(db, rid, tag, group=None, *, user_id=None, by_manager=False):
    """A signup that is there already."""
    row = await db.get_player_row(tag)
    link = await db.get_link(tag)
    await repo.add_member(
        db,
        rid,
        tag,
        user_id=user_id or (link["discord_user_id"] if link else None),
        group_id=(await group_ids(db, rid))[group] if group else None,
        name=row["name"],
        town_hall=row["town_hall"],
        heroes_total=row["heroes_total"],
        placed_by_manager=by_manager,
    )


async def where(db, rid):
    """{tag: group} on the roster."""
    return {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}


async def fill(db, rid):
    """Take every slot of the roster."""
    await add_player(db, "#YYY", name="Somebody", link=OTHER)
    await repo.update_roster(db, rid, max_members=await repo.signed_up_count(db, rid) + 1)
    await put(db, rid, "#YYY", "Confirmed")


@pytest.fixture
async def january(db):
    await add_player(db, "#PQL", name="Alice", link=ME)
    return await make(db, "January CWL", end_time=FUTURE)


@pytest.fixture
async def two_accounts(db, january):
    await add_player(db, "#2PP", name="Ber_ta", link=ME)
    return january


# ------------------------------------------------------------------ signing up


async def test_one_press_on_a_group_signs_up(db, january):
    me = Member(db, january)
    page = await me.sign_up()
    assert me.text == (
        "Sign up for **January CWL** with **Alice** (`#PQL`).\nWhen can you play? One press and you're done."
    )
    assert me.menus() == [] and me.buttons() == [SEVEN, SUB, OUT]
    assert [me.button(b).style for b in me.buttons()] == [GREEN, BLUE, GREY]
    assert page["view"].origin is not None  # so that it can say when it ran out
    it = await me.press(SUB)
    assert await me.where() == {"#PQL": SUB}
    assert it.response.calls[0][0] == "defer"  # roles and log posts can take a while
    assert me.text == "✅ Signed up **Alice** for **January CWL** in **Available to sub**."
    assert me.page["view"] is None and page["view"].is_finished()


async def test_the_form_says_in_which_group_an_account_is(db, january):
    await put(db, january, "#PQL", SUB)
    me = Member(db, january)
    await me.sign_up()
    assert me.text.splitlines()[-1] == "-# Now: Available to sub"
    await me.press(SEVEN)
    assert await me.where() == {"#PQL": SEVEN} and me.text == f"✅ Moved **Alice** to **{SEVEN}**."


async def test_with_several_accounts_the_groups_wait_until_one_is_chosen(db, two_accounts):
    await add_player(db, "#LOW", name="Tiny", th=9, link=ME)
    await repo.update_roster(db, two_accounts, min_th=14)
    me = Member(db, two_accounts)
    await me.sign_up()
    assert me.text == (
        "Sign up for **January CWL**.\nChoose your accounts first, then say when you can play."
    )
    [menu] = me.menus()
    assert [o.label for o in menu.options] == ["Alice", "Ber_ta"] and menu.max_values == 2
    assert me.buttons() == [SEVEN, SUB, OUT] and all(me.button(b).disabled for b in me.buttons())
    reasons = me.page["embed"].fields[0]
    assert (reasons.name, reasons.value) == ("Not offered", "**Tiny**: needs TH14+ (is TH9).")

    await me.choose("#PQL", "#2PP")
    assert me.text == (
        "Sign up for **January CWL**.\n"
        "**Alice** and **Ber\\_ta**: when can you play? One press and you're done."
    )
    assert me.page["embed"].fields[0].value == reasons.value
    assert [o.value for o in me.menus()[0].options if o.default] == ["#PQL", "#2PP"]  # they stay ticked
    assert not any(me.button(b).disabled for b in me.buttons())
    assert await me.where() == {}

    await me.press(SEVEN)
    assert await me.where() == {"#PQL": SEVEN, "#2PP": SEVEN}
    assert me.text == f"✅ Signed up **Alice**, **Ber\\_ta** for **January CWL** in **{SEVEN}**."


async def test_the_accounts_chosen_last_are_the_ones_signed_up(db, two_accounts):
    me = Member(db, two_accounts)
    await me.sign_up()
    await me.choose("#PQL", "#2PP")
    await me.choose("#2PP")
    assert me.text.endswith("**Ber\\_ta**: when can you play? One press and you're done.")
    assert [o.value for o in me.menus()[0].options if o.default] == ["#2PP"]
    await me.press(OUT)
    assert await me.where() == {"#2PP": OUT}


async def test_a_war_roster_asks_for_the_group(db):
    await add_player(db, "#PQL", name="Alice", link=ME)
    rid = await make(db, "War", category="war")
    me = Member(db, rid)
    await me.sign_up()
    assert (
        me.text
        == "Sign up for **War** with **Alice** (`#PQL`).\nChoose your group. One press and you're done."
    )
    await add_player(db, "#2PP", name="Berta", link=ME)
    await me.sign_up()
    assert me.text.endswith("Choose your accounts first, then your group.")
    await me.choose("#2PP")
    assert me.text.endswith("**Berta**: choose your group. One press and you're done.")
    await me.press("Substitute")
    assert await me.where() == {"#2PP": "Substitute"}


async def test_without_a_choice_of_groups_one_button_signs_up(db, january):
    await repo.update_roster(db, january, allow_group_selection=0)
    me = Member(db, january)
    await me.sign_up()
    assert me.text == "Sign up for **January CWL** with **Alice** (`#PQL`)?\nOne press and you're done."
    assert me.buttons() == ["Sign up"] and me.button("Sign up").style is GREEN
    await me.press("Sign up")
    assert await me.where() == {"#PQL": SEVEN}  # the first group open to players
    await add_player(db, "#2PP", name="Berta", link=ME)
    await add_player(db, "#2QQ", name="Zoe", link=ME)
    await me.sign_up()
    assert me.text.endswith("Choose your accounts, then press **Sign up**.")
    await me.choose("#2PP")
    assert me.text.endswith("**Berta**: one press and you're done.")
    await me.press("Sign up")
    assert await me.where() == {"#PQL": SEVEN, "#2PP": SEVEN}


async def own_groups(db, rid, *names):
    """A leader's own groups in place of the two players may pick; new ones go to the end."""
    for name in (SEVEN, SUB):
        await repo.delete_group(db, (await group_ids(db, rid))[name])
    for name in names:
        await repo.create_group(db, rid, name)


async def test_not_participating_is_always_the_last_button(db, january):
    await own_groups(db, january, "I can play", "Maybe")
    me = Member(db, january)
    await me.sign_up()
    assert me.buttons() == ["I can play", "Maybe", OUT]
    assert [me.button(b).style for b in me.buttons()] == [GREEN, BLUE, GREY]
    assert me.text.endswith("Choose your group. One press and you're done.")


async def test_where_only_not_participating_is_open_one_can_still_sign_up(db, two_accounts):
    await own_groups(db, two_accounts)
    me = Member(db, two_accounts)
    await me.sign_up()
    assert me.text.endswith("Choose your accounts, then press **Sign up**.")
    assert me.buttons() == ["Sign up", OUT] and me.button("Sign up").style is GREEN
    await me.choose("#PQL")
    await me.press("Sign up")
    assert await me.where() == {"#PQL": None}  # the leaders choose the group
    assert me.text == "✅ Signed up **Alice** for **January CWL**."


async def test_the_most_groups_a_roster_can_have_fit(db, two_accounts):
    for i in range(repo.MAX_GROUPS - 6):
        await repo.create_group(db, two_accounts, f"Day {i} {'x' * 40}")
    for gid in (await group_ids(db, two_accounts)).values():
        await repo.set_group_managers_only(db, gid, False)
    me = Member(db, two_accounts)
    await me.sign_up()
    assert len(me.buttons()) == repo.MAX_GROUPS
    rows = me.page["view"].to_components()  # discord.py refuses what Discord wouldn't take
    assert [len(r["components"]) for r in rows] == [1, 5, 5, 5, 5]
    last = me.buttons()[-2]  # after it comes "Not participating"
    await me.choose("#PQL")
    await me.press(last)
    assert (await me.where())["#PQL"].startswith("Day 13 ")


async def test_the_limit_for_each_person_counts_in_the_form(db, two_accounts):
    await repo.update_roster(db, two_accounts, max_accounts_per_user=1)
    me = Member(db, two_accounts)
    await me.sign_up()
    assert me.menus()[0].max_values == 1


async def test_an_account_a_manager_placed_isnt_offered(db, two_accounts):
    """Its owner can't move it, so the form would end in a refusal."""
    await put(db, two_accounts, "#PQL", "Confirmed", by_manager=True)
    me = Member(db, two_accounts)
    await me.sign_up()
    assert "with **Ber\\_ta** (`#2PP`)" in me.text
    placed = "**Alice** was put in **Confirmed** by a roster manager; ask one to move it."
    assert me.page["embed"].fields[0].value == placed
    await me.press(SUB)
    await repo.set_member_group(
        db, two_accounts, "#2PP", (await group_ids(db, two_accounts))["Confirmed"], by_manager=True
    )
    await me.sign_up()
    assert me.text == "You're already on **January CWL**." and me.buttons() == []
    assert me.page["embed"].color != FAILURE
    assert me.page["embed"].fields[0].value.splitlines()[0] == placed


async def test_a_name_that_cant_be_seen_has_its_tag_in_the_menus_once(db, two_accounts):
    await add_player(db, "#2QQ", name="\u3164", link=ME)
    await put(db, two_accounts, "#2QQ", SUB)
    await put(db, two_accounts, "#PQL", SUB)
    me = Member(db, two_accounts)
    for start in (me.sign_up, me.opt_out):
        await start()
        [said] = [o.description for o in me.menus()[0].options if o.label == "#2QQ"]
        assert said == "signed up (Available to sub)"


async def test_a_form_that_ran_out_says_that_nothing_was_saved(db, two_accounts):
    for start, name in (("sign_up", "Sign up"), ("opt_out", "Opt out")):
        await put(db, two_accounts, "#PQL", SUB)
        me = Member(db, two_accounts)
        await getattr(me, start)()
        view = me.page["view"]
        origin = view.origin
        await view.on_timeout()
        [after] = origin.original_edits
        assert after["embed"].description.endswith(
            f" Nothing changed on the roster. Press **{name}** there again."
        )
        assert after["view"] is None and await me.where() == {"#PQL": SUB}


async def test_a_second_press_while_the_first_one_works_does_nothing(db, january, logged, monkeypatch):
    me = Member(db, january)
    await me.sign_up()
    real, again = views.signup, []

    async def slow(*args, **kw):
        if not again:
            again.append(None)
            again[0] = await me._run(me.button(OUT), me.click())
        return await real(*args, **kw)

    monkeypatch.setattr(views, "signup", slow)
    await me.press(SEVEN)
    assert await me.where() == {"#PQL": SEVEN} and len(logged) == 1  # not saved as the other one before
    assert [c[0] for c in again[0].response.calls] == ["defer"]  # no "This interaction failed"
    assert again[0].original_edits == []


async def test_a_roster_closed_or_deleted_while_the_form_was_open(db, january):
    me = Member(db, january)
    await me.sign_up()
    await repo.update_roster(db, january, closed=1)
    await me.press(SEVEN)
    assert me.text.startswith("❌ **January CWL** is closed") and await me.where() == {}
    await repo.update_roster(db, january, closed=0)
    await me.sign_up()
    await repo.delete_roster(db, january)
    await me.press(SEVEN)
    assert me.text == "❌ This roster no longer exists."


# ------------------------------------------------------------------ a full roster


async def test_a_full_roster_says_so_at_once_and_what_still_works(db, january):
    await fill(db, january)
    me = Member(db, january)
    await me.sign_up()
    assert me.text == (
        "**January CWL** is full (1 of 1). You can still tell the leaders that you're not playing."
    )
    assert me.buttons() == [OUT]
    await me.press(OUT)
    assert (await me.where())["#PQL"] == OUT
    assert me.text == "✅ **Alice** is down as **Not participating** for **January CWL**."
    await me.sign_up()  # answered: nothing left to press
    assert me.text == "**January CWL** is full (1 of 1).\n-# Now: Not participating" and me.buttons() == []


async def test_a_full_roster_with_several_accounts(db, two_accounts):
    await fill(db, two_accounts)
    me = Member(db, two_accounts)
    await me.sign_up()
    assert me.text == (
        "**January CWL** is full (1 of 1). You can still tell the leaders that **Alice** and "
        "**Ber\\_ta** aren't playing."
    )
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT, "#2PP": OUT, "#YYY": "Confirmed"}


async def test_a_full_roster_where_nobody_can_say_no(db):
    await add_player(db, "#PQL", name="Alice", link=ME)
    rid = await make(db, "War", category="war")
    await fill(db, rid)
    me = Member(db, rid)
    await me.sign_up()
    assert me.text == "**War** is full (1 of 1)." and me.buttons() == []


async def test_who_has_a_place_can_still_change_the_group_on_a_full_roster(db, two_accounts):
    await put(db, two_accounts, "#PQL", SEVEN)
    await fill(db, two_accounts)
    me = Member(db, two_accounts)
    await me.sign_up()
    await me.choose("#PQL")
    assert not any(me.button(b).disabled for b in me.buttons())
    await me.choose("#PQL", "#2PP")
    assert me.text == (
        "**January CWL** is full (2 of 2), so **Ber\\_ta** can't join. You can still tell the leaders that "
        "**Alice** and **Ber\\_ta** aren't playing."
    )
    assert [b for b in me.buttons() if not me.button(b).disabled] == [OUT]
    await me.choose("#PQL")
    await me.press(SUB)
    assert (await me.where())["#PQL"] == SUB


async def test_a_full_war_roster_names_who_cant_join(db):
    await add_player(db, "#PQL", name="Alice", link=ME)
    await add_player(db, "#2PP", name="Berta", link=ME)
    rid = await make(db, "War", category="war")
    await put(db, rid, "#PQL", "Confirmed")
    await fill(db, rid)
    me = Member(db, rid)
    await me.sign_up()
    assert "with **Alice** (`#PQL`)" in me.text
    assert me.page["embed"].fields[0].value == "**Berta**: the roster is full (2)."


async def test_a_place_taken_while_the_form_was_open(db, january):
    me = Member(db, january)
    await me.sign_up()
    await fill(db, january)
    await me.press(SEVEN)
    assert me.text == "❌ **Alice** (`#PQL`): the roster is full (1)."


# ------------------------------------------------------------------ not playing, taking an account off


async def test_opt_out_first_offers_to_say_no(db, january):
    me = Member(db, january)
    assert await me.asked_again()
    await me.opt_out()
    assert me.text == (
        "You aren't signed up for **January CWL**. Not playing this time? Press **Not participating**: the "
        "leaders see it, and you won't be asked again."
    )
    assert me.buttons() == [OUT]
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT} and not await me.asked_again()
    assert me.text == "✅ **Alice** is down as **Not participating** for **January CWL**."


async def test_saying_no_covers_every_account_that_would_be_asked_again(db, two_accounts):
    await add_player(db, "#AWAY", name="Away", clan="#D", link=ME)
    await add_player(db, "#LOW", name="Tiny", th=9, link=ME)
    await repo.update_roster(db, two_accounts, min_th=14)
    me = Member(db, two_accounts)
    await me.opt_out()
    assert "Not playing with **Alice** and **Ber\\_ta** this time? Press **Not participating**" in me.text
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT, "#2PP": OUT} and not await me.asked_again()
    assert me.text == ("✅ **Alice** and **Ber\\_ta** are down as **Not participating** for **January CWL**.")


async def test_after_an_opt_out_one_can_say_no_too(db, january):
    await put(db, january, "#PQL", SUB)
    me = Member(db, january)
    await me.opt_out()
    assert me.text == "Take **Alice** (`#PQL`) off **January CWL**?\n-# Now: Available to sub"
    assert me.buttons() == ["Take Alice off"] and me.menus() == []
    await me.press("Take Alice off")
    assert await me.where() == {} and await me.asked_again()
    assert me.text == (
        "✅ Removed **Alice** from **January CWL**.\nNot playing this time? Press **Not participating**: the "
        "leaders see it, and you won't be asked again."
    )
    view = me.page["view"]
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT} and not await me.asked_again()
    assert view.is_finished()


async def test_an_opt_out_stays_true_when_the_question_below_it_runs_out(db, january):
    await put(db, january, "#PQL", SUB)
    me = Member(db, january)
    await me.opt_out()
    it = await me.press("Take Alice off")
    await me.page["view"].on_timeout()
    after = it.original_edits[-1]
    assert (
        after["embed"].description == "✅ Removed **Alice** from **January CWL**." and after["view"] is None
    )


async def test_opt_out_with_several_accounts_has_a_menu(db, two_accounts):
    await add_player(db, "#2QQ", name="Zoe", link=ME)
    for tag, group in (("#PQL", SEVEN), ("#2PP", OUT), ("#2QQ", SUB)):
        await put(db, two_accounts, tag, group)
    me = Member(db, two_accounts)
    await me.opt_out()
    [menu] = me.menus()
    assert [(o.label, o.description) for o in menu.options] == [  # Ber_ta has said no already
        ("Alice", "#PQL · signed up (Available all 7 days)"),
        ("Zoe", "#2QQ · signed up (Available to sub)"),
    ]
    await me.choose("#PQL")
    assert await me.where() == {"#2PP": OUT, "#2QQ": SUB}
    assert "Removed **Alice** from **January CWL**." in me.text
    assert "Not playing with **Alice** this time?" in me.text


async def test_opt_out_after_a_no_asks_for_the_accounts_still_open(db, two_accounts):
    """The no stays: taking it off again would only bring the pings back."""
    await put(db, two_accounts, "#PQL", OUT)
    me = Member(db, two_accounts)
    assert await me.asked_again()
    await me.opt_out()
    assert me.text == (
        "**Alice** is already down as **Not participating** for **January CWL**. Not playing with "
        "**Ber\\_ta** this time? Press **Not participating**: the leaders see it, and you won't be asked "
        "again."
    )
    assert me.buttons() == [OUT] and me.menus() == []
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT, "#2PP": OUT} and not await me.asked_again()


async def test_opt_out_after_the_last_no_has_nothing_left_to_press(db, january):
    await put(db, january, "#PQL", OUT)
    me = Member(db, january)
    await me.opt_out()
    done = (
        "already down as **Not participating** for **January CWL**: the leaders see it, and you won't be "
        "asked again."
    )
    assert me.text == f"You're {done}" and me.page.get("view") is None
    assert await me.where() == {"#PQL": OUT} and not await me.asked_again()
    await add_player(db, "#2PP", name="Ber_ta", link=ME)
    await put(db, january, "#2PP", OUT)
    await me.opt_out()
    assert me.text == f"**Alice** and **Ber\\_ta** are {done}"


async def test_opt_out_where_one_account_for_each_person_may_play(db, two_accounts):
    """The Sign up form takes one of them, so this is the way to answer for the others."""
    await add_player(db, "#2QQ", name="Zoe", link=ME)
    await repo.update_roster(db, two_accounts, max_accounts_per_user=1)
    me = Member(db, two_accounts)
    await me.sign_up()
    await me.choose("#PQL")
    await me.press(OUT)
    await me.opt_out()
    assert "Not playing with **Ber\\_ta** and **Zoe** this time?" in me.text
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT, "#2PP": OUT, "#2QQ": OUT} and not await me.asked_again()


async def test_a_no_where_players_cant_give_one_themselves(db, two_accounts):
    """A leader put it there. There's no button to say no with, for the other account either."""
    await put(db, two_accounts, "#PQL", OUT, by_manager=True)
    await repo.update_roster(db, two_accounts, allow_group_selection=0)
    me = Member(db, two_accounts)
    await me.opt_out()
    assert me.text == (
        "**Alice** is already down as **Not participating** for **January CWL**, so there is nothing to "
        "take off."
    )
    assert me.buttons() == [] and await me.asked_again()


@pytest.mark.parametrize("groups", ["none to choose from", "only the no"])
async def test_sign_up_takes_a_no_back(db, january, groups):
    """Also where one can't pick another group instead."""
    await put(db, january, "#PQL", OUT)
    to = SEVEN
    if groups == "only the no":
        await own_groups(db, january)
        to = None
    else:
        await repo.update_roster(db, january, allow_group_selection=0)
    me = Member(db, january)
    await me.sign_up()
    assert me.text.splitlines()[-1] == "-# Now: Not participating"
    await me.press("Sign up")
    assert await me.where() == {"#PQL": to} and me.text.startswith("✅ ")
    assert "Not participating" not in me.text


async def test_a_no_a_leader_put_there_is_the_leaders_to_take_back(db, january):
    await put(db, january, "#PQL", OUT, by_manager=True)
    await repo.update_roster(db, january, allow_group_selection=0)
    placed = "**Alice** was put in **Not participating** by a roster manager; ask one to move it."
    me = Member(db, january)
    await me.sign_up()
    assert me.buttons() == [] and me.page["embed"].fields[0].value == placed
    said = await command(db, january, "signup_cmd", "#PQL")
    assert said.description == f"❌ {placed.replace('**Alice**', 'Alice')}"
    assert await me.where() == {"#PQL": OUT}


async def test_a_no_isnt_taken_back_where_theres_no_place(db, two_accounts):
    """The form would only end in a refusal."""
    await put(db, two_accounts, "#PQL", SEVEN)
    await put(db, two_accounts, "#2PP", OUT)
    me = Member(db, two_accounts)
    await repo.update_roster(db, two_accounts, max_accounts_per_user=1)
    await me.sign_up()
    assert "with **Alice** (`#PQL`)" in me.text
    why = "**Ber\\_ta**: you already have the most accounts allowed (1)."
    assert me.page["embed"].fields[0].value == why
    await repo.update_roster(
        db, two_accounts, max_accounts_per_user=0, max_members=1, allow_group_selection=0
    )
    await me.sign_up()
    assert me.buttons() == [] and "**Ber\\_ta**: the roster is full (1)." in me.page["embed"].fields[0].value


async def test_nothing_to_take_off(db):
    await add_player(db, "#PQL", name="Alice", link=ME)
    rid = await make(db, "War", category="war")  # without "Not participating"
    me = Member(db, rid)
    await me.opt_out()
    assert me.text == "You aren't signed up for **War**, so there is nothing to take off."
    assert me.buttons() == []
    await put(db, rid, "#PQL", "Confirmed")
    await me.opt_out()
    await me.press("Take Alice off")
    assert me.text == "✅ Removed **Alice** from **War**." and me.page["view"] is None


async def test_nobody_outside_the_clan_is_asked_to_say_no(db):
    """The leaders don't wait for them, and no ping reaches them."""
    await add_player(db, "#PQL", name="Alice", clan="#D", link=ME)
    me = Member(db, await make(db, "January CWL"))
    await me.opt_out()
    assert me.text == "You aren't signed up for **January CWL**, so there is nothing to take off."


async def test_a_closed_roster_takes_no_answers(db, january):
    me = Member(db, january)
    await me.opt_out()
    await repo.update_roster(db, january, closed=1)
    await me.press(OUT)
    assert me.text.startswith("❌ **January CWL** is closed") and await me.where() == {}
    await me.opt_out()
    assert me.text.startswith("❌ **January CWL** is closed") and me.buttons() == []


async def roster_optout(db, rid, account, user_id=ME):
    me = Member(db, rid, user_id)
    cog = cog_mod.Rosters(me.bot)
    it = me.click()
    it.permissions = discord.Permissions.none()  # no manager
    await cog.optout_cmd.callback(cog, it, str(rid), account)
    me.page = it.response.last("send") or it.original_edits[-1]
    return me


async def test_the_optout_command_offers_to_say_no_too(db, january):
    me = await roster_optout(db, january, "#PQL")
    assert me.text == (
        "**Alice** (`#PQL`) isn't on **January CWL**. Not playing this time? Press **Not participating**: "
        "the leaders see it, and you won't be asked again."
    )
    assert me.page["ephemeral"] is True and me.page["view"].origin is not None
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT}
    await repo.remove_member(db, january, "#PQL")
    await put(db, january, "#PQL", SUB)
    me = await roster_optout(db, january, "#PQL")
    assert me.text.startswith("✅ Removed **Alice** from **January CWL**.\nNot playing this time?")
    assert me.buttons() == [OUT]


async def test_the_optout_command_keeps_a_no_too(db, two_accounts, monkeypatch):
    await put(db, two_accounts, "#PQL", OUT)
    me = await roster_optout(db, two_accounts, "#PQL")
    assert me.text.startswith(
        "**Alice** is already down as **Not participating** for **January CWL**. Not playing with "
        "**Ber\\_ta** this time?"
    )
    assert me.page["ephemeral"] is True and me.page["view"].origin is not None
    await me.press(OUT)
    assert await me.where() == {"#PQL": OUT, "#2PP": OUT} and not await me.asked_again()
    me = await roster_optout(db, two_accounts, "#2PP")
    assert me.text.startswith("**Ber\\_ta** is already down as") and me.buttons() == []
    await repo.update_roster(db, two_accounts, closed=1)
    with pytest.raises(views.RosterError, match="is closed"):
        await roster_optout(db, two_accounts, "#2PP")

    async def yes(interaction):
        return True

    monkeypatch.setattr(views, "is_roster_manager", yes)
    await roster_optout(db, two_accounts, "#2PP", LEADER)  # who can still clear somebody's answer
    assert await me.where() == {"#PQL": OUT}


async def test_the_optout_command_for_somebody_elses_account(db, january):
    await add_player(db, "#2PP", name="Berta", link=OTHER)
    with pytest.raises(ResolveError, match=r"^\*\*Berta\*\* \(`#2PP`\) isn't on \*\*January CWL\*\*\.$"):
        await roster_optout(db, january, "#2PP")


# ------------------------------------------------------------------ several rosters of a category


async def test_a_no_on_one_roster_leaves_the_others_open(db, january):
    """An account plays on one of them, and "not here, but there" is a common answer. Opt out keeps the
    no, so that it can't be what bars the account elsewhere."""
    await put(db, january, "#PQL", OUT)
    second = await make(db, "Second CWL", end_time=FUTURE)
    me = Member(db, second)
    assert not await me.asked_again()  # who said no on one of them isn't pinged for the next
    await me.opt_out()
    assert me.buttons() == [OUT]  # but may say no there as well
    await me.sign_up()
    await me.press(SEVEN)
    assert await me.where() == {"#PQL": SEVEN} and await where(db, january) == {"#PQL": OUT}
    suggested = await views.build_suggestion(
        me.bot,
        await repo.get_roster(db, second),
        size=5,
        substitutes=0,
        cwl_seasons=1,
        setting=preset_setting("cwl_first"),
        now=datetime.now(UTC),
    )
    assert [s.candidate.tag for s in suggested.picked.confirmed] == ["#PQL"]


async def test_an_account_still_plays_on_one_roster_of_a_category_only(db, january):
    """Also when the no on the first one is taken back."""
    await put(db, january, "#PQL", OUT)
    second = await make(db, "Second CWL", end_time=FUTURE)
    await put(db, second, "#PQL", SEVEN)
    me = Member(db, january)
    await me.sign_up()
    assert me.buttons() == []
    assert me.page["embed"].fields[0].value == "**Alice** is already on **Second CWL**."
    refused = "**Alice** (`#PQL`): already on Second CWL."
    assert (await command(db, january, "signup_cmd", "#PQL", SUB)).description == f"❌ {refused}"
    assert (await manage_add(db, january, "#PQL", "Confirmed")).description == f"❌ {refused}"
    moved = await command(db, january, "manage_move", "#PQL", None, "Confirmed", user_id=LEADER)
    assert moved.description == f"❌ Nobody was moved to **January CWL** · **Confirmed**.\n\n{refused}"
    assert await where(db, january) == {"#PQL": OUT}
    await repo.update_roster(db, january, allow_multi_signup=1)
    await command(db, january, "signup_cmd", "#PQL", SUB)
    assert await where(db, january) == {"#PQL": SUB}


async def test_last_months_roster_keeps_nobody_off(db, january):
    """Neither from signing up nor from the ping and a suggested lineup, without a leader deleting it."""
    await repo.update_roster(db, january, start_time="2099-01-01T08:00:00+00:00")
    old = await make(db, "December CWL", start_time="2098-12-01T08:00:00+00:00", closed=1)
    await put(db, old, "#PQL", SEVEN)
    me = Member(db, january)
    assert await me.asked_again()
    await me.sign_up()
    await me.press(SEVEN)
    assert await me.where() == {"#PQL": SEVEN}
    suggested = await views.build_suggestion(
        me.bot,
        await repo.get_roster(db, january),
        size=1,
        substitutes=0,
        cwl_seasons=1,
        setting=preset_setting("cwl_first"),
        now=datetime(2098, 12, 20, tzinfo=UTC),
    )
    assert [s.candidate.tag for s in suggested.picked.confirmed] == ["#PQL"]


# ------------------------------------------------------------------ without a linked account


class Newcomer(Member):
    """Somebody the bot doesn't know yet, in a clan with one other player."""

    def __init__(self, db, roster_id, *players):
        super().__init__(db, roster_id)
        known = {p.tag: p for p in players}

        async def get_player(tag):
            return known[tag]

        self.bot.coc = NS(get_player=get_player)
        self.bot.cogs["Accounts"] = Accounts(self.bot)


@pytest.fixture
async def newcomer(db):
    await add_player(db, "#PQL", name="Alice")
    await add_player(db, "#2PP", name="Berta")
    rid = await make(db, "January CWL", end_time=FUTURE)
    return Newcomer(db, rid, api_player("#PQL", "Alice", 16, clan={"tag": "#C", "name": "Alpha"}))


async def test_from_no_account_to_signed_up_in_one_message(db, newcomer):
    await newcomer.sign_up()
    assert "Then you can sign up." in newcomer.text
    await newcomer.choose("#PQL")
    assert newcomer.text == "Are you **Alice** (`#PQL`), Town Hall 16?"
    question = newcomer.page["view"]
    await newcomer.press("Yes, that's me")
    assert newcomer.text.startswith("Sign up for **January CWL** with **Alice** (`#PQL`).")
    assert question.is_finished() and newcomer.page["view"].origin is not None
    await newcomer.press(SEVEN)
    assert await newcomer.where() == {"#PQL": SEVEN}
    assert await db.get_linked_tags(ME) == ["#PQL"]


@pytest.mark.parametrize("steps", [0, 1, 2])
@pytest.mark.parametrize(("start", "name"), [("sign_up", "Sign up"), ("opt_out", "Opt out")])
async def test_a_newcomer_who_stops_halfway_knows_how_to_go_on(db, newcomer, steps, start, name):
    """On the list, at the question, and after the link: that one is saved, and the roster unchanged."""
    await getattr(newcomer, start)()
    if steps > 0:
        await newcomer.choose("#PQL")
    if steps > 1:
        await newcomer.press("Yes, that's me")
    view = newcomer.page["view"]
    origin = view.origin
    await view.on_timeout()
    after = origin.original_edits[-1]
    assert after["embed"].description.endswith(
        f" Nothing changed on the roster. Press **{name}** there again."
    )
    assert after["view"] is None and await newcomer.where() == {}
    assert await db.get_linked_tags(ME) == (["#PQL"] if steps > 1 else [])


async def test_somebody_without_an_account_can_say_no(db, newcomer):
    await newcomer.opt_out()
    assert "Then you can tell the leaders that you're not playing." in newcomer.text
    await newcomer.choose("#PQL")
    await newcomer.press("Yes, that's me")
    assert newcomer.buttons() == [OUT]
    await newcomer.press(OUT)
    assert await newcomer.where() == {"#PQL": OUT}


async def test_a_newcomer_isnt_promised_a_place_on_a_full_roster(db, newcomer):
    await fill(db, newcomer.roster_id)
    await newcomer.sign_up()
    assert newcomer.text.endswith(
        "You only do this once. **January CWL** is full (1 of 1), but then you can tell the leaders that "
        "you're not playing."
    )
    await newcomer.choose("#PQL")
    await newcomer.press("Yes, that's me")
    assert newcomer.text.startswith("**January CWL** is full (1 of 1).") and newcomer.buttons() == [OUT]


async def test_a_newcomer_isnt_asked_who_they_are_for_nothing(db, newcomer):
    """Where nobody can say no, a link opens no way to opt out, nor onto a full roster."""
    newcomer.roster_id = await make(db, "War", category="war")
    await newcomer.opt_out()
    assert newcomer.text == "You aren't signed up for **War**, so there is nothing to take off."
    await fill(db, newcomer.roster_id)
    await newcomer.sign_up()
    assert newcomer.text == "**War** is full (1 of 1)." and newcomer.page.get("view") is None


async def test_a_roster_closed_during_the_link(db, newcomer):
    """The link is made all the same, with its roles and its log post."""
    await newcomer.sign_up()
    await newcomer.choose("#PQL")
    await repo.update_roster(db, newcomer.roster_id, closed=1)
    await newcomer.press("Yes, that's me")
    assert newcomer.text.startswith("❌ **January CWL** is closed") and newcomer.page["view"] is None
    assert await db.get_linked_tags(ME) == ["#PQL"]
    assert newcomer.bot.dispatched == [("clashhero_account_linked", 1, ME, "#PQL")]


async def test_a_closed_roster_asks_nobody_who_they_are(db, newcomer):
    await repo.update_roster(db, newcomer.roster_id, end_time=PAST)
    for press in (newcomer.sign_up, newcomer.opt_out):
        await press()
        assert newcomer.text.startswith("❌ Signups for **January CWL** closed")


async def test_who_was_signed_up_by_a_leader_can_opt_out_without_a_link(db, newcomer):
    """A signup keeps its owner when the account is unlinked."""
    await put(db, newcomer.roster_id, "#PQL", SUB, user_id=ME)
    await newcomer.opt_out()
    await newcomer.press("Take Alice off")
    assert await newcomer.where() == {}


# ------------------------------------------------------------------ what the answers and the log say


def answer(**results):
    return text_of(views.SignupResult(**results).embed("January *CWL*"))


def test_an_answer_names_the_roster_and_the_group():
    name = "**January \\*CWL\\***"
    assert answer(added=[("A", SUB)]) == f"✅ Signed up **A** for {name} in **{SUB}**."
    assert answer(added=[("A", None), ("B", None)]) == f"✅ Signed up **A**, **B** for {name}."
    assert answer(added=[("A", OUT)]) == f"✅ **A** is down as **{OUT}** for {name}."
    assert answer(moved=[("A", OUT), ("B", OUT), ("C", OUT)]) == (
        f"✅ **A**, **B** and **C** are down as **{OUT}** for {name}."
    )
    assert answer(moved=[("A", SUB)], moved_from=[SEVEN]) == f"✅ Moved **A** to **{SUB}**."
    assert answer(moved=[("A", SUB)], moved_from=[OUT]) == f"✅ Signed up **A** for {name} in **{SUB}**."
    assert answer(unchanged=[("A", OUT)]) == f"✅ **A** is already down as **{OUT}** for {name}."
    assert answer(unchanged=[("A", SUB), ("B", None)]) == f"✅ Already signed up: **A** ({SUB}), **B**."


async def command(db, rid, name, *options, user_id=ME):
    """What /roster <name> says."""
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot, user_id)
    await getattr(cog, name).callback(cog, it, str(rid), *options)
    return it.followup.sent[-1][1]["embed"] if it.followup.sent else it.original_edits[-1]["embed"]


async def test_the_signup_command_says_what_was_chosen(db, january):
    for group, said in (
        (OUT, "**Alice** is down as **Not participating** for **January CWL**."),
        (SUB, "Signed up **Alice** for **January CWL** in **Available to sub**."),
        (SEVEN, "Moved **Alice** to **Available all 7 days**."),
    ):
        assert (await command(db, january, "signup_cmd", "#PQL", group)).description == f"✅ {said}"


@pytest.fixture
def logged(monkeypatch):
    posts = []

    async def server_log(bot, guild_id, kind, embed):
        posts.append(embed)

    monkeypatch.setattr(views, "send_server_log", server_log)
    return posts


JOINS, LEAVES, STAYS = discord.Color.green(), discord.Color.red(), discord.Color.blue()  # the lineup


async def test_the_log_says_what_a_member_chose(db, january, logged):
    for group, line, color in (
        (SUB, "▲ **Alice** signed up: **Available to sub**", JOINS),
        (SEVEN, "**Alice** moved to **Available all 7 days**, was in **Available to sub**", STAYS),
        (OUT, "▼ **Alice** answered **Not participating**, was in **Available all 7 days**", LEAVES),
        (SUB, "▲ **Alice** signed up: **Available to sub**, was in **Not participating**", JOINS),
    ):
        await command(db, january, "signup_cmd", "#PQL", group)
        assert logged[-1].description == f"{line}\nby <@{ME}>" and logged[-1].color == color
    await command(db, january, "optout_cmd", "#PQL")
    assert logged[-1].description == f"▼ **Alice** left, was in **Available to sub**\nby <@{ME}>"
    assert logged[-1].color == LEAVES
    await command(db, january, "signup_cmd", "#PQL", OUT)
    assert logged[-1].description == f"**Alice** answered **Not participating**\nby <@{ME}>"
    assert logged[-1].color == STAYS and len(logged) == 6  # one post for each answer
    # on the roster without a group, since a leader deleted it
    await repo.set_member_group(db, january, "#PQL", None, by_manager=False)
    await command(db, january, "signup_cmd", "#PQL", OUT)
    assert logged[-1].description == f"▼ **Alice** answered **Not participating**\nby <@{ME}>"


async def test_the_log_says_who_was_removed_and_from_where(db, two_accounts, logged):
    await add_player(db, "#2QQ", name="Zoe", link=OTHER)
    await add_player(db, "#2YY", name="Lu", link=OTHER)
    for tag, group in (("#PQL", "Confirmed"), ("#2PP", "Confirmed"), ("#2QQ", SUB), ("#2YY", OUT)):
        await put(db, two_accounts, tag, group)
    bot, roster = FakeBot(db), await repo.get_roster(db, two_accounts)
    tags = ["#PQL", "#2QQ", "#2PP", "#2YY"]
    await views.opt_out(bot, FakeGuild(), roster, tags, actor=FakeMember(LEADER))
    [post] = logged  # one post for one action
    assert post.description.splitlines() == [
        "▼ **Alice**, **Ber\\_ta** were removed, were in **Confirmed**",
        "▼ **Zoe** was removed, was in **Available to sub**",
        "**Lu** was removed, was in **Not participating**",  # nobody is missing in the lineup
        f"by <@{LEADER}>",
    ]
    assert post.color == LEAVES


async def test_the_log_after_a_leader_added_players(db, january, logged):
    """Not participating isn't the player's answer then."""
    for group, line, color in (
        (OUT, "**Alice** was put in **Not participating**", STAYS),
        (SUB, "▲ **Alice** moved to **Available to sub**, was in **Not participating**", JOINS),
        ("Confirmed", "**Alice** moved to **Confirmed**, was in **Available to sub**", STAYS),
        (OUT, "▼ **Alice** was put in **Not participating**, was in **Confirmed**", LEAVES),
    ):
        await manage_add(db, january, "#PQL", group)
        assert logged[-1].description == f"{line}\nby <@{LEADER}>" and logged[-1].color == color
    await repo.remove_member(db, january, "#PQL")
    await manage_add(db, january, "#PQL", "Confirmed")
    assert logged[-1].description == f"▲ **Alice** signed up: **Confirmed**\nby <@{LEADER}>"


async def test_the_log_of_a_leaders_move(db, two_accounts, logged):
    await add_player(db, "#2QQ", name="Zoe", link=OTHER)
    await add_player(db, "#2YY", name="Lu", link=OTHER)
    for tag, group in (("#PQL", SEVEN), ("#2PP", SEVEN), ("#2QQ", SUB), ("#2YY", OUT)):
        await put(db, two_accounts, tag, group)

    async def move(tags, to=None, group="Confirmed"):
        await command(db, two_accounts, "manage_move", tags, to, group, user_id=LEADER)
        assert logged[-1].description.endswith(f"\nby <@{LEADER}>")
        return logged[-1].description.splitlines()[:-1]

    assert await move("#PQL #2PP #2QQ #2YY") == [
        "**Alice**, **Ber\\_ta** moved to **Confirmed**, were in **Available all 7 days**",
        "**Zoe** moved to **Confirmed**, was in **Available to sub**",
        "▲ **Lu** moved to **Confirmed**, was in **Not participating**",
    ]
    assert len(logged) == 1 and logged[0].color == JOINS  # one post for one action
    assert await move("#PQL", group=OUT) == [
        "▼ **Alice** was put in **Not participating**, was in **Confirmed**"
    ]
    assert logged[-1].color == LEAVES
    # to another roster, whose log post this is: it gains somebody
    second = str(await make(db, "Second *CWL*"))
    await repo.update_roster(db, two_accounts, name="January *CWL*")
    assert await move("#2PP", second) == ["▲ **Ber\\_ta** moved to **Confirmed** from **January \\*CWL\\***"]
    assert logged[-1].color == JOINS and logged[-1].title == r"Second \*CWL\*"
    assert await move("#2QQ", second, OUT) == [
        "**Zoe** moved to **Not participating** from **January \\*CWL\\***"
    ]
    assert logged[-1].color == STAYS


async def test_the_log_of_a_lineup_that_was_applied(db, two_accounts, logged):
    await put(db, two_accounts, "#PQL", "Confirmed")
    await put(db, two_accounts, "#2PP", SEVEN)
    roster = await repo.get_roster(db, two_accounts)
    await views.apply_suggestion(FakeBot(db), FakeGuild(), roster, ["#2PP"], [], actor=FakeMember(LEADER))
    assert [post.description for post in logged] == [
        f"**Ber\\_ta** moved to **Confirmed**, was in **Available all 7 days**\nby <@{LEADER}>",
        f"**Alice** moved to **Available all 7 days**, was in **Confirmed**\nby <@{LEADER}>",
    ]


def test_a_long_log_post_still_fits():
    names = [f"Player{i:02}_{'x' * 5}" for i in range(65)]
    groups = [f"Group {i % 20} {'*' * 40}" for i in range(65)]
    roster = {"id": 4, "name": "CWL", "clan_tag": "#C", "max_members": 65}
    e = views.change_embed(roster, "removed", names, "<@1>", groups=groups)
    assert len(e.description) <= 4096 and e.description.endswith("\nby <@1>")


# ------------------------------------------------------------------ players added by a leader


async def manage_add(db, rid, tags, group=None):
    return await command(db, rid, "manage_add", tags, None, group, user_id=LEADER)


async def test_manage_add_without_a_group_leaves_players_free_to_change_it(db, two_accounts):
    said = await manage_add(db, two_accounts, "#PQL #2PP")
    assert said.description == f"✅ Signed up **Alice**, **Ber\\_ta** for **January CWL** in **{SEVEN}**."
    await command(db, two_accounts, "signup_cmd", "#PQL", OUT)
    assert await where(db, two_accounts) == {"#PQL": OUT, "#2PP": SEVEN}


async def test_manage_add_into_a_group_is_the_leaders_word(db, january):
    said = await manage_add(db, january, "#PQL", "Confirmed")
    assert said.description == "✅ Signed up **Alice** for **January CWL** in **Confirmed**."
    assert (await repo.get_member(db, january, "#PQL"))["placed_by_manager"] == 1


@pytest.mark.parametrize(
    ("own", "to"),
    [((), "Confirmed"), (("I can play",), "I can play"), (("I can play", "Maybe"), "I can play")],
)
async def test_manage_add_never_answers_not_participating_for_somebody(db, january, own, to):
    """A new group stands after "Not participating", which was the first one open to players then."""
    await own_groups(db, january, *own)
    said = await manage_add(db, january, "#PQL")
    assert said.description == f"✅ Signed up **Alice** for **January CWL** in **{to}**."
    assert await where(db, january) == {"#PQL": to}
    assert (await repo.get_member(db, january, "#PQL"))["placed_by_manager"] == 0


async def test_manage_add_where_every_group_is_for_managers(db, january):
    for gid in (await group_ids(db, january)).values():
        await repo.set_group_managers_only(db, gid, True)
    said = await manage_add(db, january, "#PQL")
    assert said.description == "✅ Signed up **Alice** for **January CWL** in **Confirmed**."


async def test_manage_add_leaves_who_is_on_the_roster_where_they_are(db, january):
    await put(db, january, "#PQL", OUT)
    assert (await manage_add(db, january, "#PQL")).description == (
        "✅ **Alice** is already down as **Not participating** for **January CWL**."
    )


async def test_a_move_without_a_group_never_answers_for_somebody_either(db, january):
    g = await group_ids(db, january)
    await repo.create_group(db, january, "Lineup")
    for name in ("Confirmed", "Rotators", "Substitutes", SEVEN, SUB):
        await repo.delete_group(db, g[name])
    await put(db, january, "#PQL")
    said = await command(db, january, "manage_move", "#PQL", user_id=LEADER)
    assert said.description == "✅ Moved **Alice** to **January CWL** · **Lineup**."
    assert await where(db, january) == {"#PQL": "Lineup"}


def test_the_group_option_says_where_players_go_without_it():
    about = str(cog_mod.Rosters.manage_add._params["group"].description)
    assert "default" in about and len(about) <= 100


def test_a_green_answer_is_green():
    assert views.SignupResult(added=[("A", OUT)]).embed("X").color == SUCCESS
