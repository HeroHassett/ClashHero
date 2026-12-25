"""Somebody without a linked account picks the player they are (cogs/_link_account.py): menus with the
clan's players nobody has linked, a form for a tag, and a question before the link is made with the
checks, the log and the roles of /link create."""

from types import SimpleNamespace as NS

import coc
import discord
import pytest
from test_accounts_links import api_player
from test_roster_flows import FakeBot, FakeGuild, FakeInteraction, add_player

from clashhero.cogs import _link_account as pages_mod
from clashhero.cogs import accounts as accounts_mod
from clashhero.cogs.accounts import MAX_ACCOUNTS, Accounts
from clashhero.services.emojis import EMOJIS

ME, OTHER = 7, 99


class Pages:
    """A person on the private pages behind a button: each press may turn the page in its place."""

    def __init__(self, bot, user_id=ME, guild=None):
        self.bot, self.user_id, self.guild = bot, user_id, guild or FakeGuild()
        self.page = {}

    def click(self):
        return FakeInteraction(self.bot, self.user_id, guild=self.guild)

    def _turn(self, it):
        if update := it.response.last("edit") or (it.original_edits[-1] if it.original_edits else None):
            self.page = {**self.page, **update}
        return it

    async def _run(self, item, it):
        view = item.view
        try:
            await item.callback(it)
        except Exception as e:  # as discord.py does
            await view.on_error(it, e, item)
        return self._turn(it)

    async def choose(self, *tags):
        menu = next(m for m in self.menus() if tags[0] in [o.value for o in m.options])
        menu._values = list(tags)
        return await self._run(menu, self.click())

    async def press(self, label):
        button = self.button(label)
        assert not button.disabled, f"{label} is grey"
        return await self._run(button, self.click())

    def _items(self, kind):
        view = self.page.get("view")
        return [c for c in view.children if isinstance(c, kind)] if view else []

    def menus(self):
        return self._items(discord.ui.Select)

    def button(self, label):
        return next(b for b in self._items(discord.ui.Button) if b.label == label)

    def buttons(self):
        return [b.label for b in self._items(discord.ui.Button)]

    @property
    def text(self):
        return self.page["embed"].description


class Way(Pages):
    """The pages that ask which player somebody is; ``done``: what whoever asked went on with."""

    def __init__(self, db, players=(), guild=None):
        super().__init__(FakeBot(db), guild=guild)
        self.players = {p.tag: p for p in players}
        self.bot.coc = NS(get_player=self._get_player)
        self.bot.cogs["Accounts"] = Accounts(self.bot)
        self.done = []

    async def _get_player(self, tag):
        if tag not in self.players:
            raise coc.NotFound(NS(status=404, reason="nf"), {"reason": "notFound", "message": ""})
        return self.players[tag]

    async def then(self, interaction):
        self.done.append(interaction)

    async def start(self):
        it = self.click()
        await self.bot.cogs["Accounts"].which_player(
            it, "#C", "Then you can sign up.", self.then, too_late="Too late, press **Sign up** again."
        )
        self.page = it.response.last("send")
        return self.page

    async def type_tag(self, text):
        form = (await self.press("I'm not on the list")).response.last("modal")["modal"]
        form.tag._value = text
        it = self.click()
        try:
            await form.on_submit(it)
        except Exception as e:
            await form.on_error(it, e)
        return self._turn(it)


def error_of(it):
    return it.followup.sent[-1][1]["embed"].description if it.followup.sent else ""


@pytest.fixture
async def clan(db):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Al_pha', 'x')")


async def test_offers_the_players_of_the_clan_nobody_has_linked(db, clan):
    for i in range(30):
        await add_player(db, f"#P{i:02}", name=f"{'abc'[i % 3]}{i:02}")
    await add_player(db, "#LINKED", name="Taken", link=OTHER)
    await add_player(db, "#AWAY", name="Away", clan="#D")
    page = await Way(db).start()
    assert page["ephemeral"] is True
    assert page["embed"].description == (
        "Which player in **Al\\_pha** are you?\nYou only do this once. Then you can sign up."
    )
    *menus, button = page["view"].children
    offered = [o.value for m in menus for o in m.options]
    assert len(offered) == 30 and not {"#LINKED", "#AWAY"} & set(offered)
    assert [len(m.options) for m in menus] == [25, 5]
    names = [o.label for m in menus for o in m.options]
    assert names == sorted(names)
    assert [m.placeholder for m in menus] == ["a00 … c14", "c17 … c29"]
    assert menus[0].options[0].description == "#P00 · TH16"
    assert button.label == "I'm not on the list"
    assert page["view"].origin is not None  # so that it can grey out


async def test_asks_before_it_links(db, clan):
    await add_player(db, "#PQL", name="Zo*e", th=18)
    way = Way(db, [api_player("#PQL", "Zo*e", 18)])
    await way.start()
    await way.choose("#PQL")
    assert way.text == "Are you **Zo\\*e** (`#PQL`), Town Hall 18?"
    assert way.buttons() == ["Yes, that's me", "Back"]
    assert await db.get_link("#PQL") is None and way.done == []
    await way.press("Back")
    assert way.text.startswith("Which player in **Al\\_pha** are you?") and len(way.menus()) == 1


async def test_yes_links_as_link_create_does_and_goes_on(db, clan, monkeypatch):
    logged = []

    async def log(bot, guild_id, kind, embed):
        logged.append((guild_id, kind, embed.title, embed.description))

    monkeypatch.setattr(accounts_mod, "send_server_log", log)
    await add_player(db, "#PQL", name="Old name")
    way = Way(db, [api_player("#PQL", "Zoe", 18)])
    await way.start()
    await way.choose("#PQL")
    question = way.page["view"]
    it = await way.press("Yes, that's me")
    link = await db.get_link("#PQL")
    assert (link["discord_user_id"], link["is_default"], link["verified"]) == (ME, 1, 0)
    assert (await db.get_player_row("#PQL"))["name"] == "Zoe"  # what the game says now is saved
    assert way.done == [it]  # whoever asked goes on, with the interaction to answer
    assert it.response.calls[0][0] == "defer" and question.is_finished()
    assert way.bot.dispatched == [("clashhero_account_linked", 1, ME, "#PQL")]  # the roles
    [(guild_id, kind, title, text)] = logged
    assert (guild_id, kind, title) == (1, "welcome", "Zoe (#PQL)") and f"<@{ME}>" in text


async def test_the_town_hall_is_shown_with_its_icon(db, clan, monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"th18": "<:th18:1316567890123456789>"})
    await add_player(db, "#PQL", name="Zoe", th=18)
    way = Way(db)
    await way.start()
    option = way.menus()[0].options[0]
    assert option.emoji.id == 1316567890123456789 and option.description == "#PQL"
    await way.choose("#PQL")
    assert way.text == "Are you <:th18:1316567890123456789> **Zoe** (`#PQL`), Town Hall 18?"


async def test_two_players_with_one_name(db, clan):
    await add_player(db, "#PQL", name="Zoe", th=18)
    await add_player(db, "#PQ2", name="Zoe", th=12)
    way = Way(db, [api_player("#PQL", "Zoe", 18), api_player("#PQ2", "Zoe", 12)])
    await way.start()
    assert [o.description for o in way.menus()[0].options] == ["#PQ2 · TH12", "#PQL · TH18"]
    await way.choose("#PQ2")
    assert way.text == "Are you **Zoe** (`#PQ2`), Town Hall 12?"
    await way.press("Yes, that's me")
    assert await db.get_linked_tags(ME) == ["#PQ2"]


async def test_a_name_without_a_letter_to_see(db, clan):
    await add_player(db, "#PQL", name="\u3164\u200b")
    way = Way(db)
    await way.start()
    [option] = way.menus()[0].options
    assert (option.label, option.description) == ("#PQL", "TH16")  # the tag stands there once
    await way.choose("#PQL")
    assert way.text == "Are you `#PQL`, Town Hall 16?"


@pytest.mark.parametrize(
    "typed",
    [
        " 2pp ",
        "https://link.clashofclans.com/en?action=OpenPlayerProfile&tag=2PP",  # what the game shares
        "https://link.clashofclans.com/de?action=OpenPlayerProfile&tag=%232PP",
    ],
)
async def test_a_typed_tag(db, clan, typed):
    await add_player(db, "#PQL")
    way = Way(db, [api_player("#2PP", "Al", 17)])
    await way.start()
    await way.type_tag(typed)
    assert way.text == "Are you **Al** (`#2PP`), Town Hall 17?"  # the game knows who that is
    await way.press("Yes, that's me")
    assert await db.get_linked_tags(ME) == ["#2PP"] and len(way.done) == 1


@pytest.mark.parametrize(
    ("typed", "answer"),
    [
        ("#2PP", "Couldn't find that tag in Clash of Clans."),
        ("Zoé", "`Zoé`"),
        ("https://link.clashofclans.com/en?action=OpenClanProfile&tag=2PP", "link.clashofclans.com"),
    ],
)
async def test_an_unknown_tag_leaves_the_list_where_it_is(db, clan, typed, answer):
    await add_player(db, "#PQL")
    way = Way(db)
    before = await way.start()
    it = await way.type_tag(typed)
    said = error_of(it) or it.response.last("send")["embed"].description
    assert answer in said
    assert way.page == before and not before["view"].is_finished()
    await way.choose("#PQL")  # still works
    assert way.text.startswith("Are you **PQL**")


async def test_the_form_still_works_when_the_list_has_run_out(db, clan):
    """Looking the tag up in the game can take longer than the buttons work."""
    await add_player(db, "#PQL")
    way = Way(db, [api_player("#2PP", "Al", 17)])
    await way.start()
    form = (await way.press("I'm not on the list")).response.last("modal")["modal"]
    way.page["view"].stop()
    form.tag._value = "#2PP"
    it = way.click()
    await form.on_submit(it)
    assert it.original_edits[-1]["embed"].description.startswith("Are you **Al**")
    assert not it.original_edits[-1]["view"].is_finished()


async def test_somebody_elses_account_stays_theirs(db, clan):
    await add_player(db, "#PQL")
    way = Way(db, [api_player("#PQL", "Zoe"), api_player("#2PP", "Al")])
    await way.start()
    await way.choose("#PQL")
    await db.link_player("#PQL", OTHER)  # while the question stood there
    it = await way.press("Yes, that's me")
    assert f"already linked to <@{OTHER}>" in it.response.last("send")["embed"].description
    assert "/verify" in it.response.last("send")["embed"].description
    assert (await db.get_link("#PQL"))["discord_user_id"] == OTHER and way.done == []
    await way.press("Back")  # to pick another one, among those who are still free
    assert way.menus() == [] and way.button("Type my player tag")


@pytest.fixture
def links_manager(monkeypatch):
    """Whoever presses may move the links of the server's members."""

    async def yes(interaction, scope="bot"):
        return scope == "links"

    for mod in (accounts_mod, pages_mod):
        monkeypatch.setattr(mod, "has_permission", yes)


async def test_a_links_manager_hears_whose_account_a_yes_takes(db, clan, links_manager):
    """/link create says it too, but this page goes on with something else."""
    await add_player(db, "#PQL")
    way = Way(db, [api_player("#2PP", "Berta", 17), api_player("#PQL", "Zoe")])
    await way.start()
    await db.link_player("#2PP", OTHER)
    await way.type_tag("#2PP")
    assert way.text == (
        f"Are you **Berta** (`#2PP`), Town Hall 17?\nIt's linked to <@{OTHER}> now. **Yes** moves it to you."
    )
    await way.press("Back")
    await db.link_player("#PQL", OTHER)  # since the list was made
    await way.choose("#PQL")
    assert way.text.endswith(f"\nIt's linked to <@{OTHER}> now. **Yes** moves it to you.")
    await way.press("Yes, that's me")
    assert (await db.get_link("#PQL"))["discord_user_id"] == ME and len(way.done) == 1


@pytest.mark.parametrize("why", ["verified", "not a member here"])
async def test_no_move_is_announced_where_a_yes_is_refused(db, clan, links_manager, why):
    way = Way(db, [api_player("#2PP", "Berta", 17)], FakeGuild(without=[OTHER] if why != "verified" else ()))
    await add_player(db, "#PQL")
    await way.start()
    await db.link_player("#2PP", OTHER, verified=why == "verified")
    await way.type_tag("#2PP")
    assert way.text == "Are you **Berta** (`#2PP`), Town Hall 17?"
    it = await way.press("Yes, that's me")
    said = error_of(it) or it.response.last("send")["embed"].description
    assert f"linked to <@{OTHER}>" in said and way.done == []
    assert (await db.get_link("#2PP"))["discord_user_id"] == OTHER


async def test_the_limit_of_accounts_counts_here_too(db, clan):
    await add_player(db, "#PQL")
    way = Way(db, [api_player("#PQL", "Zoe")])
    await way.start()
    await way.choose("#PQL")
    for i in range(MAX_ACCOUNTS):
        await db.link_player(f"#{'PYLQGRJCUV'[i % 10]}{'PYLQ'[i // 10]}Q", ME)
    it = await way.press("Yes, that's me")
    assert "25" in it.response.last("send")["embed"].description
    assert await db.get_link("#PQL") is None and way.done == []


async def test_a_second_press_does_nothing(db, clan):
    """The first one may still be asking the game."""
    await add_player(db, "#PQL")
    way = Way(db, [api_player("#PQL", "Zoe")])
    await way.start()
    await way.choose("#PQL")
    real = way.bot.coc.get_player

    async def slow(tag):
        await way.press("Yes, that's me")
        return await real(tag)

    way.bot.coc = NS(get_player=slow)
    await way.press("Yes, that's me")
    assert len(way.done) == 1 and len(way.bot.dispatched) == 1


async def test_everybody_in_the_clan_is_linked(db, clan):
    await add_player(db, "#PQL", link=OTHER)
    page = await Way(db).start()
    assert page["embed"].description == (
        "Which Clash of Clans account is yours?\nYou only do this once. Then you can sign up."
    )
    [button] = page["view"].children
    assert button.label == "Type my player tag"


async def test_a_page_that_ran_out_says_what_to_do_and_the_next_one_stays(db, clan):
    await add_player(db, "#PQL")
    way = Way(db)
    first = (await way.start())["view"]
    it = await way.choose("#PQL")
    assert first.is_finished()  # or its end would take the place of the question
    await way.page["view"].on_timeout()
    after = it.original_edits[-1]
    assert after["embed"].description == "Too late, press **Sign up** again." and after["view"] is None
