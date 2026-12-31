"""/help: where to start, what each topic is for, and who can use a command."""

from pathlib import Path
from types import SimpleNamespace as NS

import discord
import pytest
from discord import app_commands

from clashhero import commands_doc as doc
from clashhero.bot import ClashHeroBot, discover_extensions
from clashhero.cogs import army
from clashhero.config import Config
from clashhero.constants import COMMANDS_URL, WEBSITE_URL
from clashhero.repos import reminders
from clashhero.utils.style import embed_pages

ME = 7


@pytest.fixture
async def bot():
    """The whole bot, offline."""
    b = ClashHeroBot(Config("-", "-", "-", "-", Path(":memory:"), None, 60, 60, 120, 600, "WARNING"))
    await b._async_setup_hook()  # its loops then wait for the bot to be ready, which it never is
    await b.db.connect()
    for ext in discover_extensions():
        await b.load_extension(ext)
    yield b
    for name in list(b.cogs):
        await b.remove_cog(name)
    await b.db.close()


class Person(discord.Member):
    """A member of a server, with or without Manage Server."""

    __slots__ = ("guild_permissions", "id", "roles")

    def __init__(self, *, manager):
        self.id, self.roles = ME, []
        self.guild_permissions = discord.Permissions(manage_guild=manager)


def interaction(bot, *, manager=False, in_server=True):
    it = NS(client=bot, guild_id=1 if in_server else None, sent=[], edits=[])
    it.user = Person(manager=manager) if in_server else NS(id=ME)
    it.channel_id = 5

    async def send_message(**kw):
        it.sent.append(kw)

    async def edit_message(**kw):
        it.edits.append(kw)

    async def original_response():
        return NS()

    it.response = NS(send_message=send_message, edit_message=edit_message)
    it.original_response = original_response
    return it


async def first_page(bot, **who):
    """/help's first page as {heading: lines}, for a bot that doesn't know its commands' ids."""
    it = interaction(bot, **who)
    await army.Army.help.callback(bot.get_cog("Army"), it)
    return {f.name: f.value.split("\n") for f in it.sent[0]["embed"].fields}


def named(lines):
    """The commands named in ``lines``."""
    return [line.split("`")[1].removeprefix("/") for line in lines]


# ------------------------------------------------------------------ the first page


async def test_a_manager_of_a_new_server_gets_the_steps_to_set_it_up(bot):
    page = await first_page(bot, manager=True)
    steps = page[doc.GET_STARTED_TITLE]
    assert [s[:3] for s in steps] == ["1. ", "2. ", "3. ", "4. "]
    assert named(steps) == ["setup clan", "logs panel", "reminders create", "link create"]
    assert "Start here" not in page


NEXT = "Next steps for your server"
SET_UP = ["What do you want to do?", "Everything else"]  # the page when there is nothing left to do


async def add_members(bot, clan, n, *, linked=0):
    """A clan of ``n``, the first ``linked`` of them with a Discord user."""
    for i in range(n):
        tag = f"{clan}{i}"
        await bot.db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, 'x', ?, 'x')",
            (tag, clan),
        )
        if i < linked:
            await bot.db.link_player(tag, 100 + i)


async def add_log(bot):
    await bot.db.set_clan_log(1, "#2PP", "war_state", 5)


async def add_server_log(bot):
    await bot.db.set_server_log(1, "welcome", 5)


async def add_live_message(bot):
    await bot.db.upsert_live_message(1, "war_embed", "#2PP", 5)


async def add_reminder(bot):
    await reminders.create_reminder(bot.db, 1, "clan_war", ["#2PP"], 3600, "Attack!", 5, False, ME)


async def test_with_a_clan_a_manager_sees_what_is_left_to_set_up(bot):
    await bot.db.add_guild_clan(1, "#2PP")
    await bot.db.add_guild_clan(1, "#2QQ")
    await add_members(bot, "#2PP", 20, linked=2)
    await add_members(bot, "#2QQ", 4, linked=1)
    await add_members(bot, "#2RR", 5, linked=5)  # not a clan of this server
    await bot.db.link_player("#PYY", ME)
    page = await first_page(bot, manager=True)
    assert list(page) == [NEXT, *SET_UP]
    assert page[NEXT] == [
        "`/logs panel` · post joins, donations and wars in a channel",
        "`/reminders create` · ping members with attacks left",
        "`/link create` · members link their accounts (**3** of 24 so far)",
    ]


@pytest.mark.parametrize("posts", [add_log, add_server_log, add_live_message])
async def test_the_next_steps_go_away_as_they_are_done(bot, posts):
    await bot.db.add_guild_clan(1, "#2PP")
    await add_members(bot, "#2PP", 3)
    await bot.db.link_player("#PYY", ME)
    await posts(bot)
    assert named((await first_page(bot, manager=True))[NEXT]) == ["reminders create", "link create"]
    await add_reminder(bot)
    assert list(await first_page(bot, manager=True)) == SET_UP


async def test_a_reminder_before_any_log(bot):
    await bot.db.add_guild_clan(1, "#2PP")
    await add_members(bot, "#2PP", 3)
    await bot.db.link_player("#PYY", ME)
    await add_reminder(bot)
    assert named((await first_page(bot, manager=True))[NEXT]) == ["logs panel", "link create"]


async def test_a_manager_without_an_account_reads_that_among_the_next_steps(bot):
    await bot.db.add_guild_clan(1, "#2PP")
    await add_members(bot, "#2PP", 44, linked=1)
    page = await first_page(bot, manager=True)
    assert list(page) == [NEXT, *SET_UP]
    assert page[NEXT][-1] == (
        "`/link create` · link your account, and ask your members to (**1** of 44 so far)"
    )
    await add_log(bot)
    await add_reminder(bot)
    page = await first_page(bot, manager=True)
    assert page["Start here"] == ["`/link create` · link your account"] and NEXT not in page


async def test_no_members_are_counted_before_the_first_look_at_a_clan(bot):
    await bot.db.add_guild_clan(1, "#2PP")
    await bot.db.link_player("#PYY", ME)
    assert (await first_page(bot, manager=True))[NEXT][-1] == "`/link create` · members link their accounts"


async def test_when_all_members_are_linked_that_step_is_done(bot):
    await bot.db.add_guild_clan(1, "#2PP")
    await add_members(bot, "#2PP", 2, linked=2)
    assert (await first_page(bot, manager=True))[NEXT][-1] == "`/link create` · link your account"
    await bot.db.link_player("#PYY", ME)
    assert named((await first_page(bot, manager=True))[NEXT]) == ["logs panel", "reminders create"]


async def test_other_servers_logs_and_reminders_dont_count(bot):
    await bot.db.add_guild_clan(1, "#2PP")
    await bot.db.set_clan_log(2, "#2PP", "war_state", 5)
    await reminders.create_reminder(bot.db, 2, "clan_war", ["#2PP"], 3600, "Attack!", 5, False, ME)
    steps = named((await first_page(bot, manager=True))[NEXT])
    assert steps == ["logs panel", "reminders create", "link create"]


async def test_a_reminder_whose_clan_was_taken_off_the_server_doesnt_count(bot):
    """It reminds nobody until that clan is added again."""
    for clan in ("#2PP", "#2QQ"):
        await bot.db.add_guild_clan(1, clan)
    await bot.db.link_player("#PYY", ME)
    await add_server_log(bot)
    await add_reminder(bot)
    await bot.db.remove_guild_clan(1, "#2PP")
    assert named((await first_page(bot, manager=True))[NEXT]) == ["reminders create", "link create"]
    await bot.db.add_guild_clan(1, "#2PP")
    assert list(await first_page(bot, manager=True)) == SET_UP


async def test_a_member_who_hasnt_linked_an_account_starts_with_that(bot):
    """And sees nothing about what a manager still has to do."""
    await bot.db.add_guild_clan(1, "#2PP")
    page = await first_page(bot)
    assert named(page["Start here"]) == ["link create"] and NEXT not in page
    await bot.db.link_player("#PYY", ME)
    assert list(await first_page(bot)) == SET_UP


async def test_a_member_of_a_new_server_learns_that_a_manager_links_the_clan(bot):
    start = (await first_page(bot))["Start here"]
    assert named(start) == ["setup clan", "link create"] and "manager" in start[0]
    await bot.db.link_player("#PYY", ME)
    assert named((await first_page(bot))["Start here"]) == ["setup clan"]


async def test_a_direct_message_offers_what_works_there(bot):
    page = await first_page(bot, in_server=False)
    assert named(page["Start here"]) == ["link create"]  # and nothing about a server's clan
    common = named(page["What do you want to do?"])
    server_only = {
        c.qualified_name for cmds in doc.sections(bot).values() for c in cmds if doc.server_only(c)
    }
    assert "todo" in common and not server_only & set(common)
    assert server_only & {name for name, _ in doc.COMMON}  # some were left out
    assert "can't tap" in page["Everything else"][0]  # as in the topics, where they are listed
    assert "can't tap" not in (await first_page(bot))["Everything else"][0]


async def test_a_direct_message_offers_nothing_that_only_asks_for_a_clan(bot):
    """With no clan typed, a command takes the channel's or the server's; a direct message has neither."""
    commands = {c.qualified_name: c for cmds in doc.sections(bot).values() for c in cmds}

    async def answer(name):
        """What it says when it's tapped and sent as it is, to somebody without a linked account."""
        with pytest.raises(app_commands.AppCommandError) as said:
            await commands[name].callback(commands[name].binding, interaction(bot, in_server=False))
        return str(said.value)

    offered = named((await first_page(bot, in_server=False))["What do you want to do?"])
    for name in offered:
        if not any(p.required for p in commands[name].parameters):  # those Discord itself asks for
            assert "Pick a clan" not in await answer(name), name
    assert "war remaining" not in offered
    assert await answer("war remaining") == "Pick a clan: type its tag in the `clan` option."


# ------------------------------------------------------------------ the topics


async def test_every_topic_says_what_it_is_for(bot):
    for title in doc.sections(bot):
        icon, about = doc.SECTION_ABOUT[title]
        assert icon and 0 < len(about) <= 60, title  # a menu's description on a phone


async def test_what_belongs_together_is_one_topic(bot):
    topics = {title: [c.qualified_name for c in cmds] for title, cmds in doc.sections(bot).items()}
    about = ["about", "help", "privacy delete", "privacy mydata", "status"]
    assert topics["About, status and privacy"] == about
    assert topics["Armies and Super Troops"] == ["army link", "boosts"]


async def test_the_commands_picked_by_hand_exist(bot):
    names = {c.qualified_name for cmds in doc.sections(bot).values() for c in cmds}
    picked = {*doc.FIRST, *doc.LEADERS_TOO, *(name for name, _ in doc.GET_STARTED + doc.COMMON)}
    assert picked <= names, picked - names


async def test_a_command_is_for_managers_when_it_refuses_everyone_else(bot):
    member = interaction(bot)

    async def refused(command):
        try:
            return not all([await check(member) for check in command.checks])
        except app_commands.CheckFailure:
            return True

    for command in (c for cmds in doc.sections(bot).values() for c in cmds):
        inside = command.qualified_name in doc.LEADERS_TOO
        assert doc.for_managers(command) == (await refused(command) or inside), command.qualified_name


async def test_a_topic_lists_everyones_commands_before_the_managers(bot):
    [embed] = army.HelpView(bot, doc.sections(bot)).page("Rosters")
    everyone, managers = embed.description.split("**🔒 Managers**")
    assert "**Everyone**" in everyone and "`/roster signup`" in everyone
    assert "`/roster create`" in managers and "`/roster signup`" not in managers


async def test_the_topics_menu_says_what_each_is_for(bot):
    view = army.HelpView(bot, doc.sections(bot))
    options = {o.value: o for select in view.selects for o in select.options}
    assert options["Logs"].description == doc.SECTION_ABOUT["Logs"][1] and str(options["Logs"].emoji) == "📜"
    assert view.page("Logs")[0].title == "📜 Logs"


async def test_a_topic_nobody_described_yet_still_works():
    async def callback(interaction: discord.Interaction): ...

    command = app_commands.Command(name="new", description="Does something new", callback=callback)
    view = army.HelpView(NS(), {"New topic": [command]})
    [option] = view.selects[0].options
    assert (option.label, option.description, option.emoji) == ("New topic", "1 command", None)
    assert "`/new`" in view.page("New topic")[0].description


async def test_a_direct_message_shows_which_commands_need_a_server(bot):
    bot.command_ids = {"legends": 41, "legendboard": 42}
    it = interaction(bot, in_server=False)
    await army.HelpView(bot, doc.sections(bot)).show(it, "Legends and ranked")
    text = it.edits[0]["embeds"][0].description
    assert "</legends day:41>" in text  # to tap
    assert "`/legendboard list`" in text  # not in a direct message


async def test_every_page_fits_one_message(bot):
    """With the longest descriptions Discord allows, and tappable names with real ids."""
    catalog = doc.sections(bot)
    for command in (c for cmds in catalog.values() for c in cmds):
        command.description = "x" * 100
    bot.command_ids = {c.name: 1301234567890123456 for c in bot.tree.get_commands()}
    view = army.HelpView(bot, catalog)
    for title in catalog:
        assert len(embed_pages(view.page(title))) == 1, title
    it = interaction(bot, manager=True)
    await army.Army.help.callback(bot.get_cog("Army"), it)
    embed = it.sent[0]["embed"]
    assert len(embed) <= 6000 and all(len(f.value) <= 1024 for f in embed.fields)


# ------------------------------------------------------------------ and back


def way_back(view):
    """The buttons that aren't the link to the website."""
    return [b for b in view.children if isinstance(b, discord.ui.Button) and not b.url]


async def test_a_topic_leads_back_to_the_first_page(bot):
    """Somebody setting up a server reads about a topic between two steps."""
    it = interaction(bot, manager=True)
    await army.Army.help.callback(bot.get_cog("Army"), it)
    first, view = it.sent[0]["embed"], it.sent[0]["view"]
    assert not way_back(view)  # it's there already
    for _ in range(2):  # there and back, as often as they like
        await view.show(it, "Server setup")
        [back] = way_back(it.edits[-1]["view"])
        await back.callback(it)
        assert it.edits[-1]["embed"] == first and it.edits[-1]["view"] is view
        assert not way_back(view)
        assert not any(o.default for select in view.selects for o in select.options)


async def test_the_way_back_drops_the_steps_done_meanwhile(bot):
    it, view = interaction(bot, manager=True), army.HelpView(bot, doc.sections(bot))
    await bot.db.link_player("#PYY", ME)
    await view.show(it, "Server setup")
    await bot.db.add_guild_clan(1, "#2PP")
    await way_back(view)[0].callback(it)
    assert doc.GET_STARTED_TITLE not in [f.name for f in it.edits[-1]["embed"].fields]


async def test_the_way_back_is_greyed_out_with_the_menu(bot):
    view = army.HelpView(bot, doc.sections(bot))
    await view.show(interaction(bot), "Logs")
    [back] = way_back(view)
    await view.on_timeout()
    assert back.disabled and all(select.disabled for select in view.selects)


# ------------------------------------------------------------------ links


async def test_commands_can_be_tapped_once_their_ids_are_known(bot):
    bot.command_ids = {"setup": 42}
    it = interaction(bot, manager=True)
    await army.Army.help.callback(bot.get_cog("Army"), it)
    steps = it.sent[0]["embed"].fields[0].value.split("\n")
    assert steps[0].startswith("1. </setup clan:42> · ") and steps[1].startswith("2. `/logs panel` · ")


@pytest.mark.parametrize("topic", [None, "Logs"])  # on the first page and on a topic's
async def test_the_link_to_the_website_outlives_the_menu(bot, topic):
    view = army.HelpView(bot, doc.sections(bot))
    if topic:
        await view.show(interaction(bot), topic)
    await view.on_timeout()
    link = view.children[-1]
    assert link.url == COMMANDS_URL and not link.disabled
    assert all(select.disabled for select in view.selects)


@pytest.mark.parametrize(
    ("topic", "guides"),
    [
        (None, ["CWL guide", "Push event guide", "Requirements guide"]),  # the first page
        ("Clan War League", ["CWL guide"]),
        ("Rosters", ["CWL guide"]),
        ("Bases", ["CWL guide"]),
        ("Push events", ["Push event guide"]),
        ("Clan requirements", ["Requirements guide"]),
        ("Logs", []),
    ],
)
async def test_a_guide_is_one_press_away(bot, topic, guides):
    view = army.HelpView(bot, doc.sections(bot))
    if topic:
        await view.show(interaction(bot), topic)
    links = [item for item in view.children if getattr(item, "url", None)]
    assert [b.label for b in links] == [*guides, "All commands on the website"]
    for button in links[:-1]:
        page = button.url.removeprefix(WEBSITE_URL)
        assert (Path(__file__).parents[1] / "docs" / f"{page}.md").is_file()
