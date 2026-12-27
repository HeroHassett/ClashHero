"""``/logs panel``: switching many logs on or off from menus, with the real views against a real
(in-memory) database and fake Discord objects; and the **Set up logs** button on ``/setup clan``'s
confirmation."""

import asyncio
import re
import sqlite3
from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import MANAGER, PostChannel, ServerGuild, act, button, buttons, managers
from test_roster_flows import FakeBot, FakeFollowup
from test_threads import quiet_thread

from clashhero.cogs import _base
from clashhero.cogs import setup as setup_cog
from clashhero.cogs._base import CHANNELS_AND_THREADS
from clashhero.cogs._log_panel import BUTTON_ICONS, CLAN_GROUPS, LOGS, SERVER_LOGS, USUAL_LOGS
from clashhero.cogs.logs import Logs, log_field_name
from clashhero.constants import CLAN_LOG_TYPES, SERVER_LOG_TYPES
from clashhero.repos import reminders
from clashhero.services.emojis import EMOJIS
from clashhero.utils import checks
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.fmt import clan_link
from clashhero.utils.resolve import ResolveError

ALPHA, BRAVO, CHARLIE = "#2PP", "#2QQ", "#2LL"
NAMES = {ALPHA: "Alpha", BRAVO: "Bravo", CHARLIE: "Charlie"}
HERE, WAR_LOG, CLAN_LOG, GONE = 10, 11, 12, 13  # channels
THREAD = 300
ARCHIVED = {"archived": True, "auto_archive_duration": 60, "archive_timestamp": "2026-12-20T00:00:00+00:00"}
PLAYER = 5  # someone without the Bot Manager role


@pytest.fixture(autouse=True)
def only_managers(monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    monkeypatch.setattr(setup_cog, "has_permission", managers)


class Bot(FakeBot):
    """Knows the given channels; Discord has never heard of others, except ``archived`` threads and
    ones ``closed`` to the bot."""

    def __init__(self, db, *channels, archived=(), closed=()):
        super().__init__(db, channels)
        self.archived, self.closed = archived, closed
        self.asked = []

    async def fetch_channel(self, channel_id):
        self.asked.append(channel_id)
        if channel_id in self.archived:
            return NS(id=channel_id)
        if channel_id in self.closed:
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Channel")


class Followup(FakeFollowup):
    """What it sends can be edited later, as a real one's can."""

    def __init__(self):
        super().__init__()
        self.edits = []

    async def send(self, content=None, **kw):
        message = await super().send(content, **kw)

        async def edit(**kw):
            self.edits.append(kw)

        message.edit = edit
        return message


def text_channel(cid, perms=None, kind=discord.ChannelType.text):
    channel = PostChannel(cid, perms)
    channel.type, channel.guild = kind, ServerGuild()
    return channel


def server_bot(db):
    return Bot(db, text_channel(HERE), text_channel(WAR_LOG), text_channel(CLAN_LOG))


async def link(db, *tags):
    for tag in tags:
        name = NAMES.get(tag, f"Clan {tag}")
        await db.execute(
            "INSERT INTO clans (clan_tag, name, badge_url, updated_at) VALUES (?, ?, ?, 'x')",
            (tag, name, f"https://badge/{name}.png"),
        )
        await db.add_guild_clan(1, tag)


async def open_panel(bot, clan=None, *, channel=None):
    """``/logs panel [clan]`` run by a manager: the panel, and the command's interaction."""
    it = act(bot, guild=ServerGuild(), channel=channel or bot.get_channel(HERE))
    await Logs.logs_panel.callback(Logs(bot), it, clan)
    return it.response.last("send")["view"], it


async def click(panel, item, user_id=MANAGER, **data):
    """A click, run as discord.py does: the item's state, its callback, the view's error reply."""
    it = act(panel.bot, user_id, guild=ServerGuild())
    it.data, it._state = data, None
    await panel._scheduled_task(item, it)
    return it


async def press(panel, label, user_id=MANAGER):
    return await click(panel, button(panel, label), user_id)


async def tick(panel, *kinds):
    return await click(panel, panel.log_select, values=list(kinds))


async def pick_clan(panel, value):
    return await click(panel, panel.clan_select, values=[value])


async def pick_channel(panel, channel_id, user_id=MANAGER, *, kind=discord.ChannelType.text, name="picked"):
    picked = {"id": str(channel_id), "name": name, "type": kind.value, "permissions": "0"}
    if kind is not discord.ChannelType.text:
        picked |= {"parent_id": str(HERE), "owner_id": "7", "member_count": 1, "message_count": 1}
        picked["thread_metadata"] = ARCHIVED
    data = {"values": [str(channel_id)], "resolved": {"channels": {str(channel_id): picked}}}
    return await click(panel, panel.channel_select, user_id, **data)


def page(it):
    """The page a click left in the message."""
    return it.response.last("edit")["embeds"][0]


NEXT = "\nNext: `/reminders create` pings members who still have attacks left."


def under_the_page(it):
    return [e.description for e in it.response.last("edit")["embeds"][1:]]


def said(it):
    """The answer a click put under the page, or None. Without what comes next (its own test is below)."""
    text = next((text for text in under_the_page(it) if text[0] in "✅❌"), None)
    return text and text.removesuffix(NEXT)


def way_back(it):
    """The lines over **Put those back**: what it puts back, and where. None when it isn't there."""
    shown = under_the_page(it)
    return shown[-1].splitlines() if shown and shown[-1][0] not in "✅❌" else None


def where(embed):
    """Each log's short name on the page, and where it says it posts."""
    return dict(re.findall(r"^(?!-#)\S+ ([^:*\n]+): (.+)$", embed.description, re.M))


def ticked(panel):
    return {o.value for o in panel.log_select.options if o.default}


def clan_options(panel):
    return [(o.label, o.value) for o in panel.clan_select.options]


async def stored(db, guild_id=1):
    """(clan, log type) -> channel, for the server's clan logs."""
    return {(r["clan_tag"], r["log_type"]): r["channel_id"] for r in await db.get_clan_logs(guild_id)}


# ------------------------------------------------------------------ the page


async def test_the_page_shows_where_each_log_of_a_clan_posts(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG)
    panel, it = await open_panel(server_bot(db))
    sent = it.response.last("send")
    assert sent["ephemeral"] is True and panel.origin is it
    author = sent["embed"].author
    assert (author.name, author.url) == ("Alpha (#2PP)", clan_link(ALPHA))
    assert author.icon_url == "https://badge/Alpha.png"
    logs = where(sent["embed"])
    assert list(logs) == [log_field_name(k) for group in CLAN_GROUPS.values() for k in group]
    assert logs.pop("War start / end") == "<#11>" and set(logs.values()) == {"—"}
    headings = re.findall(r"^\*\*(.+)\*\*$", sent["embed"].description, re.M)
    assert headings == list(CLAN_GROUPS)
    small_print = sent["embed"].description.splitlines()[-1]
    assert small_print == "-# For a ping role or another color, use `/logs clan`."


async def test_all_clans_says_where_they_differ(db):
    await link(db, ALPHA, BRAVO, CHARLIE)
    for tag in (ALPHA, BRAVO, CHARLIE):
        await db.set_clan_log(1, tag, "join_leave", CLAN_LOG)
        await db.set_clan_log(1, tag, "donations", CLAN_LOG if tag == ALPHA else WAR_LOG)
    for tag, channel in ((ALPHA, WAR_LOG), (BRAVO, WAR_LOG)):
        await db.set_clan_log(1, tag, "war_state", channel)
    for tag, channel in ((ALPHA, WAR_LOG), (BRAVO, CLAN_LOG)):
        await db.set_clan_log(1, tag, "war_missed", channel)
    _, it = await open_panel(server_bot(db))
    embed = it.response.last("send")["embed"]
    assert embed.author.name == "All 3 clans"
    logs = where(embed)
    assert logs["Member join / leave"] == "<#12>"
    assert logs["Donation log"] == "2 channels"
    assert logs["War start / end"] == "<#11> `2/3`"  # short: a phone breaks a longer line in two
    assert logs["War missed attacks"] == "2 channels `2/3`"
    assert logs["Role change"] == "—"
    assert "-# `2/3`: on for 2 of 3 clans." in embed.description.splitlines()


async def test_the_count_is_explained_only_when_a_line_has_one(db):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_logs(1, [ALPHA, BRAVO], ["war_state"], WAR_LOG)
    panel, it = await open_panel(server_bot(db))
    assert "clans." not in it.response.last("send")["embed"].description
    await db.set_clan_log(1, ALPHA, "donations", CLAN_LOG)
    it = await tick(panel)
    assert "-# `1/2`: on for 1 of 2 clans." in page(it).description.splitlines()
    it = await pick_clan(panel, BRAVO)  # off for this one, and that's all there is to say
    assert where(page(it))["Donation log"] == "—" and "clans." not in page(it).description


CWL_TOO = "-# War start / end covers CWL rounds too: preparation, battle day and result."
SAID_ONCE = (
    "-# In a channel that also has War start / end, its post names the CWL lineup changes and says when "
    "nobody missed."
)


async def test_the_page_of_clan_logs_says_where_the_cwl_results_are(db):
    await link(db, ALPHA)
    panel, it = await open_panel(server_bot(db))
    assert CWL_TOO in it.response.last("send")["embed"].description.splitlines()
    assert "CWL" not in page(await press(panel, "Server logs")).description


@pytest.mark.parametrize("kind", ["cwl_lineup_change", "war_missed", "cwl_missed"])
async def test_the_page_says_what_isnt_posted_twice_in_one_channel(db, kind):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG)
    await db.set_clan_log(1, ALPHA, kind, CLAN_LOG)
    await db.set_clan_log(1, BRAVO, kind, WAR_LOG)  # there it's another clan's War start / end
    panel, it = await open_panel(server_bot(db))
    assert SAID_ONCE not in it.response.last("send")["embed"].description
    await db.set_clan_log(1, ALPHA, kind, WAR_LOG)
    assert SAID_ONCE in page(await tick(panel)).description.splitlines()
    assert SAID_ONCE not in page(await pick_clan(panel, BRAVO)).description


async def test_a_log_whose_channel_was_deleted_is_marked(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", GONE)
    await db.set_clan_log(1, ALPHA, "join_leave", CLAN_LOG)
    bot = server_bot(db)
    panel, it = await open_panel(bot)
    embed = it.response.last("send")["embed"]
    logs = where(embed)
    assert logs["War start / end"] == "⚠️ <#13>" and logs["Member join / leave"] == "<#12>"
    lines = embed.description.splitlines()
    at = lines.index("⚠️ Nothing arrives in <#13>: deleted, or hidden from me.")
    assert "pick another channel and press **Switch on**" in lines[at + 1]
    # Moved to a channel that's there, the warning goes; Discord is asked about a channel only once.
    await tick(panel, "war_state")
    embed = page(await press(panel, "Switch on"))
    assert where(embed)["War start / end"] == "<#10>" and "⚠️" not in embed.description
    assert bot.asked == [GONE]


async def test_a_log_whose_channel_was_closed_to_the_bot_is_marked_until_its_open_again(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG)
    bot = server_bot(db)
    channel = bot.get_channel(WAR_LOG)
    channel.perms = discord.Permissions(view_channel=True, embed_links=True)
    panel, it = await open_panel(bot)
    embed = it.response.last("send")["embed"]
    assert where(embed)["War start / end"] == "⚠️ <#11>"
    assert "⚠️ Nothing arrives in <#11>: I need Send Messages." in embed.description.splitlines()
    channel.perms = discord.Permissions.all()
    embed = page(await tick(panel, "war_state"))
    assert where(embed)["War start / end"] == "<#11>" and "⚠️" not in embed.description


async def test_a_thread_the_bot_was_taken_out_of_is_marked_too(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", 14)  # it's there, but closed to the bot: no post arrives
    _, it = await open_panel(Bot(db, text_channel(HERE), closed=(14,)))
    embed = it.response.last("send")["embed"]
    assert where(embed)["War start / end"] == "⚠️ <#14>"
    assert "⚠️ Nothing arrives in <#14>: deleted, or hidden from me." in embed.description.splitlines()


async def test_an_archived_thread_isnt_marked_as_deleted(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", 14)  # /logs clan used in a thread
    _, it = await open_panel(Bot(db, text_channel(HERE), archived=(14,)))
    embed = it.response.last("send")["embed"]
    assert where(embed)["War start / end"] == "<#14>" and "⚠️" not in embed.description


async def test_the_page_opens_when_discord_is_slow_about_a_channel(db, monkeypatch):
    monkeypatch.setattr(_base, "ASK_TIMEOUT", 0.01)
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", 14)
    bot = server_bot(db)

    async def no_answer(channel_id):
        await asyncio.Event().wait()

    bot.fetch_channel = no_answer
    _, it = await asyncio.wait_for(open_panel(bot), 1)
    assert where(it.response.last("send")["embed"])["War start / end"] == "<#14>"


# ------------------------------------------------------------------ what it starts with


async def test_it_starts_with_the_clan_given_else_the_channels_own_else_all(db):
    await link(db, ALPHA, BRAVO)
    bot = server_bot(db)
    _, it = await open_panel(bot)
    assert it.response.last("send")["embed"].author.name == "All 2 clans"
    await db.set_channel_clan(HERE, 1, BRAVO)
    panel, it = await open_panel(bot)
    assert it.response.last("send")["embed"].author.name == "Bravo (#2QQ)"
    assert [o.value for o in panel.clan_select.options if o.default] == [BRAVO]
    _, it = await open_panel(bot, "2pp")
    assert it.response.last("send")["embed"].author.name == "Alpha (#2PP)"


async def test_one_clan_needs_no_clan_menu(db):
    await link(db, ALPHA)
    panel, it = await open_panel(server_bot(db))
    assert it.response.last("send")["embed"].author.name == "Alpha (#2PP)"
    assert panel.clan_select not in panel.children


@pytest.mark.parametrize(
    "channel, start",
    [
        (text_channel(HERE), [HERE]),
        (text_channel(HERE, kind=discord.ChannelType.news), [HERE]),
        (text_channel(HERE, kind=discord.ChannelType.voice), []),  # the menu can't hold it
    ],
)
async def test_the_channel_menu_starts_with_the_channel_it_was_used_in(db, channel, start):
    await link(db, ALPHA)
    panel, _ = await open_panel(server_bot(db), channel=channel)
    assert [v.id for v in panel.channel_select.default_values] == start
    assert panel.channel_select.placeholder == "Channel or thread to post in"
    assert panel.channel_select.channel_types == CHANNELS_AND_THREADS


async def test_used_in_a_thread_the_panel_posts_in_that_thread(db):
    """Whether Discord's menu shows a thread that was set for it isn't documented, so its own text does."""
    await link(db, ALPHA)
    bot, thread = server_bot(db), quiet_thread(THREAD, "War logs", parent_id=HERE)
    bot.channels[THREAD], thread.guild = thread, NS(id=1, get_channel=bot.get_channel)
    assert thread.parent.id == HERE  # where the panel doesn't post
    panel, _ = await open_panel(bot, channel=thread)
    assert (panel.channel_select.placeholder, panel.channel_select.default_values) == ("Thread: War logs", [])
    await tick(panel, "war_state")
    assert "**1** log now posts in <#300>" in said(await press(panel, "Switch on"))
    assert await stored(db) == {(ALPHA, "war_state"): THREAD}


async def test_an_archived_thread_can_be_picked_for_a_log(db):
    """The bot doesn't know it, but it takes posts, and the first one opens it."""
    await link(db, ALPHA)
    bot = server_bot(db)
    thread = quiet_thread(THREAD, "War logs", archived=True)

    async def fetch_channel(cid):
        assert cid == THREAD
        return thread

    bot.fetch_channel = fetch_channel
    panel, _ = await open_panel(bot)
    await tick(panel, "war_state")
    await pick_channel(panel, THREAD, kind=discord.ChannelType.public_thread, name="War logs")
    assert panel.channel_select.placeholder == "Thread: War logs"
    assert "**1** log now posts in <#300>" in said(await press(panel, "Switch on"))
    await pick_channel(panel, WAR_LOG)
    assert [v.id for v in panel.channel_select.default_values] == [WAR_LOG]
    assert panel.channel_select.placeholder == "Channel or thread to post in"


async def test_a_thread_the_bot_isnt_in_is_explained(db):
    await link(db, ALPHA)
    panel, _ = await open_panel(Bot(db, text_channel(HERE), closed=[THREAD]))
    await tick(panel, "war_state")
    await pick_channel(panel, THREAD, kind=discord.ChannelType.private_thread, name="Leaders")
    answer = said(await press(panel, "Switch on"))
    assert "somebody has to mention me in it first if it's private" in answer and await stored(db) == {}


async def test_the_panel_in_a_thread_starts_with_the_clan_of_its_channel(db):
    await link(db, ALPHA, BRAVO)
    thread = quiet_thread(THREAD, "War logs", parent_id=HERE)
    await db.set_channel_clan(HERE, 1, BRAVO)
    _, it = await open_panel(server_bot(db), channel=thread)
    assert it.response.last("send")["embed"].author.name == "Bravo (#2QQ)"


# ------------------------------------------------------------------ picking logs


async def test_ticked_logs_stay_ticked_when_the_page_changes(db):
    await link(db, ALPHA, BRAVO)
    panel, _ = await open_panel(server_bot(db))
    assert ticked(panel) == set() and panel.log_select.min_values == 0
    await tick(panel, "war_state", "donations")
    await pick_channel(panel, WAR_LOG)
    it = await pick_clan(panel, BRAVO)
    assert page(it).author.name == "Bravo (#2QQ)" and ticked(panel) == {"war_state", "donations"}
    await press(panel, "Switch on")
    assert ticked(panel) == {"war_state", "donations"}
    assert [v.id for v in panel.channel_select.default_values] == [WAR_LOG]
    await tick(panel)
    assert ticked(panel) == set()


async def test_the_usual_ones_are_ticked_by_a_button(db):
    await link(db, ALPHA)
    panel, _ = await open_panel(server_bot(db))
    await press(panel, "Pick the usual ones")
    assert ticked(panel) == set(USUAL_LOGS) and len(USUAL_LOGS) == 8
    assert await stored(db) == {}  # only ticked


def test_the_join_log_says_that_it_can_be_a_lot():
    """In a big clan it posts as often as the war attack feed. Nearly every clan wants it all the
    same: it's the only one of the usual ones that says so."""
    assert LOGS["join_leave"][2].startswith("Can be a lot: each join and leave")
    assert [k for k in USUAL_LOGS if "a lot" in LOGS[k][2]] == ["join_leave"]


def test_every_log_type_has_a_group_an_icon_and_a_short_description():
    grouped = [k for group in CLAN_GROUPS.values() for k in group]
    assert sorted(grouped) == sorted(CLAN_LOG_TYPES) and list(SERVER_LOGS) == list(SERVER_LOG_TYPES)
    assert len(grouped) <= 25  # a menu's options
    for kind, (_, _, about) in LOGS.items():
        assert 0 < len(about) <= 100, kind
    lots = {k for k, (_, _, about) in LOGS.items() if "a lot" in about}
    assert lots >= {"war_attacks", "cwl_attacks", "legend_battles", "donations", "upgrades"}


def test_the_lineup_log_says_that_a_round_can_have_two():
    """Leaders can change the lineup until the battle day starts."""
    about = "Up to twice a CWL round: who came in and who went out"
    assert LOGS["cwl_lineup_change"][2] == about


def test_the_servers_logs_say_all_that_they_post():
    about = {kind: text for kind, (_, _, text) in SERVER_LOGS.items()}
    assert "outage" in about["maintenance"]  # an API that stops answering is posted too
    for change in ("signup", "move", "removal", "lock", "scoring"):  # _roster_views._log_change
        assert change in about["roster_change"]
    assert "linked or verified" in about["welcome"]  # /verify posts it too


async def test_every_button_and_log_has_an_icon_discord_takes(db):
    await link(db, ALPHA)
    panel, _ = await open_panel(server_bot(db))  # without the game icons uploaded
    icons = {c.label: c.emoji.name for c in panel.children if c.type is discord.ComponentType.button}
    assert icons == {"Switch on": "➕", "Switch off": "➖", "Pick the usual ones": "☑️", "Server logs": "📜"}
    for fallback in (*(icon[1] for icon in BUTTON_ICONS.values()), *(log[1] for log in LOGS.values())):
        # Plain text symbols are refused, and the whole message with them.
        assert not fallback.isascii() and fallback not in "▲▼★☆"


# ------------------------------------------------------------------ switching on and off


async def test_switch_on_for_all_clans(db):
    await link(db, ALPHA, BRAVO)
    bot = server_bot(db)
    panel, _ = await open_panel(bot)
    await tick(panel, "war_state", "war_missed", "join_leave")
    await pick_channel(panel, WAR_LOG)
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **3** logs now post in <#11> for **2** clans."
    logs = where(page(it))
    assert {n for n, at in logs.items() if at == "<#11>"} == {
        "War start / end",
        "War missed attacks",
        "Member join / leave",
    }
    kinds = ("war_state", "war_missed", "join_leave")
    assert await stored(db) == {(tag, kind): WAR_LOG for tag in (ALPHA, BRAVO) for kind in kinds}
    # Nothing is posted anywhere: only the private message changed.
    assert [c.sent for c in bot.channels.values()] == [[], [], []]
    assert [c[0] for c in it.response.calls] == ["edit"] and it.followup.sent == []
    # The line belongs to the press: the next pick shows the page alone.
    assert said(await tick(panel, "war_state")) is None


async def test_after_the_logs_come_the_reminders(db):
    """While the server has none."""
    await reminders.create_reminder(db, 2, "clan_war", [ALPHA], 3600, "Attack!", HERE, False, MANAGER)
    await link(db, ALPHA)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")

    async def answer(label):
        return (await press(panel, label)).response.last("edit")["embeds"][1].description

    assert (await answer("Switch on")).endswith(f"for **Alpha**.{NEXT}")
    assert NEXT not in await answer("Switch off")
    await pick_channel(panel, 999)
    assert NEXT not in await answer("Switch on")  # refused: there is no such channel
    await pick_channel(panel, WAR_LOG)
    await reminders.create_reminder(db, 1, "clan_war", [ALPHA], 3600, "Attack!", HERE, False, MANAGER)
    assert (await answer("Switch on")).endswith("for **Alpha**.")


PRIVATE = (
    "⚠️ **Alpha** has a private war log, so I can't see its regular wars and nothing is posted about them. "
    "Its leader can make it public in the clan's settings in the game."
)


@pytest.mark.parametrize(
    ("kind", "public", "warned"),
    [
        ("war_state", False, True),
        ("war_attacks", False, True),
        ("war_missed", False, True),
        ("cwl_missed", False, False),  # whether it hides CWL rounds too isn't known
        ("war_state", True, False),
        ("war_state", None, False),  # not read yet
    ],
)
async def test_switch_on_says_that_it_cant_see_the_wars(db, kind, public, warned):
    await link(db, ALPHA, BRAVO)
    if public is not None:
        await db.save_snapshot(f"clan:{ALPHA}", {"settings": {"public_war_log": public}}, "x")
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, kind, "join_leave")
    lines = said(await press(panel, "Switch on")).splitlines()
    assert lines == ["✅ **2** logs now post in <#10> for **2** clans.", *([PRIVATE] if warned else [])]
    assert "private" not in said(await press(panel, "Switch off"))


async def test_switch_on_names_every_clan_whose_wars_it_cant_see(db):
    await link(db, ALPHA, BRAVO)
    for tag in (ALPHA, BRAVO):
        await db.save_snapshot(f"clan:{tag}", {"settings": {"public_war_log": False}}, "x")
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    assert said(await press(panel, "Switch on")).splitlines()[1:] == [
        "⚠️ **Alpha** and **Bravo** have private war logs, so I can't see their regular wars and nothing is "
        "posted about them. Their leaders can make them public in the clan settings in the game."
    ]


async def test_a_reminder_whose_clan_was_taken_off_the_server_is_none(db):
    await reminders.create_reminder(db, 1, "clan_war", [BRAVO], 3600, "Attack!", HERE, False, MANAGER)
    await link(db, ALPHA)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    it = await press(panel, "Switch on")
    assert it.response.last("edit")["embeds"][1].description.endswith(NEXT)


async def test_without_a_clan_nothing_leads_to_reminders(db):
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, *SERVER_LOGS)
    it = await press(panel, "Switch on")
    assert it.response.last("edit")["embeds"][1].description.startswith("✅")
    assert NEXT not in it.response.last("edit")["embeds"][1].description


async def test_switch_on_for_one_clan_leaves_the_others(db):
    await link(db, ALPHA, BRAVO)
    panel, _ = await open_panel(server_bot(db), "2QQ")
    await tick(panel, "war_state")
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **1** log now posts in <#10> for **Bravo**."
    assert await stored(db) == {(BRAVO, "war_state"): HERE}


async def test_a_clans_name_shows_as_it_is_written(db):
    await link(db, ALPHA)
    await db.execute("UPDATE clans SET name = '_Al_pha*'")
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    assert said(await press(panel, "Switch off")).endswith(r"for **\_Al\_pha\***.")


async def test_moving_a_log_keeps_its_ping_role_and_color(db):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG, 77, 0xFF0000)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    await pick_channel(panel, CLAN_LOG)
    await press(panel, "Switch on")
    rows = {
        r["clan_tag"]: (r["channel_id"], r["ping_role_id"], r["color"]) for r in await db.get_clan_logs(1)
    }
    assert rows == {ALPHA: (CLAN_LOG, 77, 0xFF0000), BRAVO: (CLAN_LOG, None, None)}


# ------------------------------------------------------------------ logs that posted elsewhere


PUT_BACK = "Put those back"


async def test_switch_on_names_the_logs_it_moved_and_can_put_them_back(db):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG, 77, 0xFF0000)
    await db.set_clan_log(1, BRAVO, "war_state", CLAN_LOG)
    await db.set_clan_log(1, ALPHA, "join_leave", HERE)
    panel, _ = await open_panel(server_bot(db))
    it = await tick(panel, "war_state", "join_leave", "donations")
    assert PUT_BACK not in buttons(panel) and way_back(it) is None
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **3** logs now post in <#10> for **2** clans."
    assert way_back(it) == [
        "Posted elsewhere before, for **2** clans:",
        "⚔️ War start / end: <#11>, <#12>",
    ]
    it = await press(panel, PUT_BACK)
    assert said(it) == "✅ Put back for **2** clans:\n⚔️ War start / end: <#11>, <#12>"
    assert where(page(it))["War start / end"] == "2 channels"
    assert PUT_BACK not in buttons(panel) and way_back(it) is None
    assert await stored(db) == {
        (ALPHA, "war_state"): WAR_LOG,
        (BRAVO, "war_state"): CLAN_LOG,
        **{(tag, kind): HERE for tag in (ALPHA, BRAVO) for kind in ("join_leave", "donations")},
    }
    [moved] = [r for r in await db.get_clan_logs(1) if r["ping_role_id"]]
    assert (moved["clan_tag"], moved["ping_role_id"], moved["color"]) == (ALPHA, 77, 0xFF0000)


async def test_three_channels_set_up_one_after_the_other(db):
    """What's ticked stays ticked, so each press moves the logs of those before it. The way back is to
    the channel each of them had first."""
    await link(db, ALPHA)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state", "war_missed")
    await pick_channel(panel, WAR_LOG)
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **2** logs now post in <#11> for **Alpha**." and way_back(it) is None
    await tick(panel, *ticked(panel), "join_leave")
    await pick_channel(panel, CLAN_LOG)
    wars = ["⚔️ War start / end: <#11>", "⚔️ War missed attacks: <#11>"]
    before = "Posted elsewhere before, for **Alpha**:"
    assert way_back(await press(panel, "Switch on")) == [before, *wars]
    await tick(panel, *ticked(panel), "donations")
    await pick_channel(panel, HERE)
    assert way_back(await press(panel, "Switch on")) == [before, "🚪 Member join / leave: <#12>", *wars]
    it = await press(panel, PUT_BACK)
    assert said(it).splitlines() == ["✅ Put back for **Alpha**:", "🚪 Member join / leave: <#12>", *wars]
    assert await stored(db) == {
        (ALPHA, "war_state"): WAR_LOG,
        (ALPHA, "war_missed"): WAR_LOG,
        (ALPHA, "join_leave"): CLAN_LOG,
        (ALPHA, "donations"): HERE,
    }


async def test_moved_a_second_time_they_still_go_back_to_their_first_channel(db):
    first = {(ALPHA, "war_state"): WAR_LOG, (ALPHA, "join_leave"): CLAN_LOG}
    await link(db, ALPHA)
    for (tag, kind), channel in first.items():
        await db.set_clan_log(1, tag, kind, channel)
    panel, _ = await open_panel(Bot(db, *(text_channel(c) for c in (HERE, WAR_LOG, CLAN_LOG, 14))))
    await tick(panel, "war_state", "join_leave")
    once = way_back(await press(panel, "Switch on"))
    await pick_channel(panel, 14)
    assert way_back(await press(panel, "Switch on")) == once
    assert way_back(await press(panel, "Switch on")) == once  # a double click
    await press(panel, PUT_BACK)
    assert await stored(db) == first


async def test_what_another_press_moved_goes_back_too(db):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG)
    await db.set_clan_log(1, BRAVO, "join_leave", CLAN_LOG)
    panel, _ = await open_panel(server_bot(db), "2PP")
    await tick(panel, "war_state")
    await press(panel, "Switch on")
    await pick_clan(panel, BRAVO)
    await tick(panel, "join_leave")
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **1** log now posts in <#10> for **Bravo**."
    both = ["🚪 Member join / leave: <#12>", "⚔️ War start / end: <#11>"]
    assert way_back(it) == ["Posted elsewhere before, for **2** clans:", *both]
    assert said(await press(panel, PUT_BACK)).splitlines() == ["✅ Put back for **2** clans:", *both]
    assert await stored(db) == {(ALPHA, "war_state"): WAR_LOG, (BRAVO, "join_leave"): CLAN_LOG}


@pytest.mark.parametrize("in_the_panel", [True, False], ids=["with the panel", "with /logs clan"])
async def test_one_put_back_by_hand_stays_there(db, in_the_panel):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG)
    await db.set_clan_log(1, ALPHA, "join_leave", CLAN_LOG)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state", "join_leave")
    await press(panel, "Switch on")
    await tick(panel, "join_leave")
    if in_the_panel:
        await pick_channel(panel, CLAN_LOG)
        it = await press(panel, "Switch on")
    else:
        await db.set_clan_log(1, ALPHA, "join_leave", CLAN_LOG)
        it = await tick(panel)
    war = "⚔️ War start / end: <#11>"
    assert way_back(it) == ["Posted elsewhere before, for **Alpha**:", war]
    assert said(await press(panel, PUT_BACK)) == f"✅ Put back for **Alpha**:\n{war}"
    assert await stored(db) == {(ALPHA, "war_state"): WAR_LOG, (ALPHA, "join_leave"): CLAN_LOG}


async def test_one_switched_off_since_stays_off(db):
    await link(db, ALPHA)
    await db.set_clan_logs(1, [ALPHA], ["war_state", "war_missed"], WAR_LOG)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state", "war_missed")
    await press(panel, "Switch on")
    await tick(panel, "war_state")
    it = await press(panel, "Switch off")
    missed = "⚔️ War missed attacks: <#11>"
    assert way_back(it) == ["Posted elsewhere before, for **Alpha**:", missed]
    # Switched on again it's a new log: it has no channel from before.
    assert way_back(await press(panel, "Switch on"))[1:] == [missed]
    await press(panel, "Switch off")
    assert said(await press(panel, PUT_BACK)) == f"✅ Put back for **Alpha**:\n{missed}"
    assert await stored(db) == {(ALPHA, "war_missed"): WAR_LOG}
    await tick(panel, "war_missed")
    await pick_channel(panel, HERE)
    await press(panel, "Switch on")
    assert PUT_BACK in buttons(panel)
    it = await press(panel, "Switch off")
    assert PUT_BACK not in buttons(panel) and way_back(it) is None


async def test_the_way_back_is_there_as_long_as_the_page_is(db):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_logs(1, [ALPHA], ["war_state"], WAR_LOG)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    await press(panel, "Switch on")
    those = ["Posted elsewhere before, for **Alpha**:", "⚔️ War start / end: <#11>"]
    assert way_back(await tick(panel, "donations")) == those
    assert way_back(await press(panel, "Switch on")) == those  # that one was off
    it = await press(panel, "Server logs")
    assert PUT_BACK not in buttons(panel) and way_back(it) is None  # those are clan logs
    await press(panel, "Clan logs")
    assert way_back(await pick_clan(panel, BRAVO)) == those  # whichever clan the page is about
    assert said(await press(panel, PUT_BACK)) == "✅ Put back for **Alpha**:\n⚔️ War start / end: <#11>"
    logs = await stored(db)
    assert [logs[tag, "war_state"] for tag in (ALPHA, BRAVO)] == [WAR_LOG, HERE]
    assert [logs[tag, "donations"] for tag in (ALPHA, BRAVO)] == [HERE, HERE]


async def test_a_log_that_somebody_changed_since_isnt_put_back(db):
    await link(db, ALPHA, BRAVO)

    async def moved():
        await db.set_clan_logs(1, [ALPHA, BRAVO], ["war_state"], WAR_LOG)
        panel, _ = await open_panel(server_bot(db))
        await tick(panel, "war_state")
        await press(panel, "Switch on")
        return panel

    panel = await moved()
    await db.set_clan_log(1, ALPHA, "war_state", CLAN_LOG)
    it = await press(panel, PUT_BACK)
    assert said(it) == (
        "✅ Put back for **Bravo**:\n⚔️ War start / end: <#11>\n\n"
        "The rest stays as it is: somebody changed it since."
    )
    assert await stored(db) == {(ALPHA, "war_state"): CLAN_LOG, (BRAVO, "war_state"): WAR_LOG}

    panel = await moved()
    await db.set_clan_log(1, ALPHA, "war_state", CLAN_LOG)
    await db.set_clan_log(1, BRAVO, "war_state", None)
    it = await press(panel, PUT_BACK)
    assert said(it) == "❌ Somebody changed them since, so they stay as they are."
    assert await stored(db) == {(ALPHA, "war_state"): CLAN_LOG} and PUT_BACK not in buttons(panel)

    panel = await moved()
    await db.set_clan_log(1, ALPHA, "war_state", CLAN_LOG)
    it = await tick(panel, "donations")  # the page is read again
    assert way_back(it) == ["Posted elsewhere before, for **Bravo**:", "⚔️ War start / end: <#11>"]


async def test_a_channel_where_nothing_arrived_is_no_way_back(db):
    """The page told the leader to move those logs."""
    await link(db, ALPHA)
    bot = Bot(db, text_channel(HERE), text_channel(CLAN_LOG, discord.Permissions(view_channel=True)))
    await db.set_clan_log(1, ALPHA, "war_state", GONE)
    await db.set_clan_log(1, ALPHA, "war_missed", CLAN_LOG)
    panel, _ = await open_panel(bot)
    await tick(panel, "war_state", "war_missed")
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **2** logs now post in <#10> for **Alpha**." and way_back(it) is None
    assert PUT_BACK not in buttons(panel)


async def test_only_the_first_eight_moved_logs_are_named(db):
    tags = many_tags(4)
    await link(db, *tags)
    for i, tag in enumerate(tags):
        await db.set_clan_logs(1, [tag], ["join_leave"], 100 + i)
    await db.set_clan_logs(1, tags, [k for k in CLAN_LOG_TYPES if k != "join_leave"], WAR_LOG)
    panel, _ = await open_panel(Bot(db, *(text_channel(c) for c in (HERE, WAR_LOG, 100, 101, 102, 103))))
    await tick(panel, *CLAN_LOG_TYPES)
    lines = way_back(await press(panel, "Switch on"))[1:]
    assert lines[:2] == ["🚪 Member join / leave: 4 channels", "🔼 Role change: <#11>"]
    assert len(lines) == 9 and lines[-1] == f"… and {len(CLAN_LOG_TYPES) - 8} more"
    assert said(await press(panel, PUT_BACK)).splitlines()[1:] == lines


async def test_the_servers_own_logs_can_be_put_back_too(db):
    await link(db, ALPHA)
    await db.set_server_log(1, "maintenance", WAR_LOG)
    panel, _ = await open_panel(server_bot(db))
    await press(panel, "Server logs")
    await tick(panel, "maintenance", "welcome")
    it = await press(panel, "Switch on")
    assert said(it) == "✅ **2** server logs now post in <#10>."
    before = "🛠️ API maintenance start / end: <#11>"
    assert way_back(it) == ["Posted elsewhere before:", before]
    await pick_channel(panel, CLAN_LOG)
    assert way_back(await press(panel, "Switch on")) == [
        "Posted elsewhere before:",
        before,
        "🔗 Account linked: <#10>",
    ]
    assert said(await press(panel, PUT_BACK)).splitlines() == [
        "✅ Put back:",
        before,
        "🔗 Account linked: <#10>",
    ]
    assert await db.server_log_channel(1, "maintenance") == WAR_LOG
    assert await db.server_log_channel(1, "welcome") == HERE


async def test_putting_logs_back_takes_the_role_and_works_once(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", WAR_LOG)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    await press(panel, "Switch on")
    it = await press(panel, PUT_BACK, PLAYER)
    assert "Bot Manager" in it.response.last("send")["embed"].description
    assert await stored(db) == {(ALPHA, "war_state"): HERE}
    put_back = button(panel, PUT_BACK)
    first, second = await asyncio.gather(click(panel, put_back), click(panel, put_back))  # a double click
    assert said(first) == said(second) == "✅ Put back for **Alpha**:\n⚔️ War start / end: <#11>"
    assert await stored(db) == {(ALPHA, "war_state"): WAR_LOG}
    late = await click(panel, put_back)  # so late that the first is done: its answer stays on the page
    assert [kind for kind, *_ in late.response.calls] == ["defer"]
    assert await stored(db) == {(ALPHA, "war_state"): WAR_LOG}


# ------------------------------------------------------------------ switching off, and what can go wrong


async def test_switch_off_removes_only_the_ticked_logs_of_the_clans_shown(db):
    await link(db, ALPHA, BRAVO)
    for tag in (ALPHA, BRAVO):
        for kind in ("war_state", "join_leave", "donations"):
            await db.set_clan_log(1, tag, kind, CLAN_LOG)
    panel, _ = await open_panel(server_bot(db), "2PP")
    await tick(panel, "war_state", "donations")
    it = await press(panel, "Switch off")
    assert said(it) == "✅ **2** logs are now off for **Alpha**."
    assert where(page(it))["War start / end"] == "—"
    left = {(ALPHA, "join_leave"), (BRAVO, "war_state"), (BRAVO, "join_leave"), (BRAVO, "donations")}
    assert set(await stored(db)) == left
    await pick_clan(panel, "all")
    assert said(await press(panel, "Switch off")) == "✅ **2** logs are now off for **2** clans."
    assert set(await stored(db)) == {(ALPHA, "join_leave"), (BRAVO, "join_leave")}


async def test_a_channel_the_bot_cant_post_in_is_refused_and_nothing_saved(db):
    await link(db, ALPHA)
    await db.set_clan_log(1, ALPHA, "war_state", CLAN_LOG)
    no_embeds = discord.Permissions(view_channel=True, send_messages=True)
    bot = Bot(db, text_channel(HERE), text_channel(CLAN_LOG), text_channel(WAR_LOG, no_embeds))
    panel, _ = await open_panel(bot)
    await tick(panel, "war_state", "donations")
    await pick_channel(panel, WAR_LOG)
    it = await press(panel, "Switch on")
    assert said(it).startswith("❌ I can't post in <#11>: I'm missing **Embed Links** there.")
    assert where(page(it))["War start / end"] == "<#12>"
    assert await stored(db) == {(ALPHA, "war_state"): CLAN_LOG}
    await pick_channel(panel, 999)
    assert "can't see that channel" in said(await press(panel, "Switch on"))


async def test_a_press_with_nothing_picked_says_what_to_pick(db):
    await link(db, ALPHA)
    voice = text_channel(HERE, kind=discord.ChannelType.voice)
    panel, _ = await open_panel(server_bot(db), channel=voice)
    for label in ("Switch on", "Switch off"):
        assert said(await press(panel, label)).startswith("❌ Tick")
    await tick(panel, "war_state")
    assert said(await press(panel, "Switch on")).startswith("❌ Pick a channel")
    assert await stored(db) == {}


async def test_one_press_is_saved_whole_or_not_at_all(db):
    await link(db, ALPHA, BRAVO)
    await db.execute(
        "CREATE TRIGGER full BEFORE INSERT ON clan_logs WHEN NEW.clan_tag = '#2QQ' "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state", "join_leave")
    it = await press(panel, "Switch on")
    assert "Something went wrong" in it.response.last("send")["embed"].description
    assert await stored(db) == {}
    with pytest.raises(sqlite3.IntegrityError):
        await db.set_clan_logs(1, [ALPHA, BRAVO], ["war_state"], HERE)
    assert await stored(db) == {}


async def test_so_are_the_servers_own_logs(db):
    await db.execute(
        "CREATE TRIGGER full BEFORE INSERT ON server_logs WHEN NEW.log_type = 'welcome' "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, *SERVER_LOGS)
    it = await press(panel, "Switch on")
    assert "Something went wrong" in it.response.last("send")["embed"].description
    assert await db.fetchall("SELECT * FROM server_logs") == []


async def test_another_servers_logs_for_the_same_clan_stay(db):
    await link(db, ALPHA)
    await db.add_guild_clan(2, ALPHA)
    await db.set_clan_log(2, ALPHA, "war_state", 21)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    await press(panel, "Switch on")
    await press(panel, "Switch off")
    assert await stored(db) == {} and await stored(db, 2) == {(ALPHA, "war_state"): 21}


async def test_two_managers_dont_undo_each_others_changes(db):
    await link(db, ALPHA, BRAVO)
    bot = server_bot(db)
    mine, _ = await open_panel(bot)
    theirs, _ = await open_panel(bot)
    await tick(mine, "war_state")
    await tick(theirs, "join_leave", "donations")
    await pick_channel(theirs, CLAN_LOG)
    await press(theirs, "Switch on")
    it = await press(mine, "Switch on")
    kept = {(tag, kind): CLAN_LOG for tag in (ALPHA, BRAVO) for kind in ("join_leave", "donations")}
    assert await stored(db) == kept | {(ALPHA, "war_state"): HERE, (BRAVO, "war_state"): HERE}
    assert where(page(it))["Donation log"] == "<#12>"  # and the page shows theirs too


@pytest.mark.parametrize(
    "use",
    [
        lambda panel: tick(panel, "war_state", "join_leave"),
        lambda panel: pick_channel(panel, WAR_LOG),
        lambda panel: press(panel, "Pick the usual ones"),
        lambda panel: press(panel, "Switch on"),
        lambda panel: press(panel, "Switch off"),
    ],
    ids=["tick", "channel", "usual", "on", "off"],
)
async def test_a_press_meant_for_a_clan_unlinked_meanwhile_never_changes_the_others(db, use):
    await link(db, ALPHA, BRAVO, CHARLIE)
    others = {(ALPHA, "war_state"): CLAN_LOG, (CHARLIE, "war_state"): CLAN_LOG}
    await db.set_clan_logs(1, [ALPHA, CHARLIE], ["war_state"], CLAN_LOG)
    panel, _ = await open_panel(server_bot(db), "2QQ")
    await tick(panel, "war_state")
    await db.remove_guild_clan(1, BRAVO)
    it = await use(panel)
    assert said(it) == "❌ **Bravo** isn't linked to this server any more. This page now shows **2** clans."
    assert page(it).author.name == "All 2 clans" and ticked(panel) == set()
    assert said(await press(panel, "Switch off")).startswith("❌ Tick")
    assert await stored(db) == others


async def test_a_clan_picked_after_it_was_unlinked(db):
    await link(db, ALPHA, BRAVO, CHARLIE)
    panel, _ = await open_panel(server_bot(db), "2PP")
    await tick(panel, "war_state")
    await db.remove_guild_clan(1, BRAVO)
    it = await pick_clan(panel, BRAVO)
    assert "**Bravo** isn't linked" in said(it) and page(it).author.name == "All 2 clans"
    assert ticked(panel) == set()


async def test_with_one_clan_left_it_says_whose_page_it_is_now(db):
    await link(db, ALPHA, BRAVO)
    panel, _ = await open_panel(server_bot(db), "2QQ")
    await db.remove_guild_clan(1, BRAVO)
    it = await tick(panel, "war_state")
    assert said(it) == "❌ **Bravo** isn't linked to this server any more. This page now shows **Alpha**."
    assert page(it).author.name == "Alpha (#2PP)" and ticked(panel) == set()


@pytest.mark.parametrize(
    "tags, label, line",
    [
        ((ALPHA,), "Switch off", "❌ **Alpha** isn't linked to this server any more."),
        ((ALPHA, BRAVO), "Switch off", "❌ None of those clans is linked to this server any more."),
        ((ALPHA, BRAVO), "Pick the usual ones", None),  # the page itself says that no clan is linked
    ],
)
async def test_with_no_clan_left_the_servers_own_logs_are_safe_too(db, tags, label, line):
    await link(db, *tags)
    await db.set_server_log(1, "maintenance", WAR_LOG)
    panel, _ = await open_panel(server_bot(db))
    await press(panel, "Server logs")
    await tick(panel, "maintenance")
    await press(panel, "Clan logs")
    await tick(panel, "war_state")
    for tag in tags:
        await db.remove_guild_clan(1, tag)
    it = await press(panel, label)
    assert said(it) == line and ticked(panel) == set()
    assert page(it).title == "Server logs" and "`/setup clan`" in page(it).description
    # The page is the server's now: the next press doesn't switch off what was ticked there before.
    assert said(await press(panel, "Switch off")).startswith("❌ Tick")
    assert await db.server_log_channel(1, "maintenance") == WAR_LOG


async def test_all_of_the_clans_replaced_by_another_meanwhile(db):
    await link(db, ALPHA, BRAVO)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    for tag in (ALPHA, BRAVO):
        await db.remove_guild_clan(1, tag)
    await link(db, CHARLIE)
    await db.set_clan_log(1, CHARLIE, "war_state", CLAN_LOG)
    it = await press(panel, "Switch off")
    assert said(it) == "❌ None of those clans is linked to this server any more."
    assert page(it).author.name == "Charlie (#2LL)"
    assert said(await press(panel, "Switch off")).startswith("❌ Tick")
    assert await stored(db) == {(CHARLIE, "war_state"): CLAN_LOG}


async def test_a_clan_unlinked_while_the_server_logs_show(db):
    await link(db, ALPHA, BRAVO, CHARLIE)
    panel, _ = await open_panel(server_bot(db), "2QQ")
    await tick(panel, "war_state")
    await press(panel, "Server logs")
    await db.remove_guild_clan(1, BRAVO)
    assert said(await tick(panel, "roster_change")) is None  # no matter for this page
    assert said(await press(panel, "Switch on")) == "✅ **1** server log now posts in <#10>."
    it = await press(panel, "Clan logs")
    assert "**Bravo** isn't linked" in said(it) and page(it).author.name == "All 2 clans"
    assert ticked(panel) == set()


async def test_a_press_is_for_the_page_it_was_made_on(db):
    await link(db, ALPHA, BRAVO)
    await db.set_clan_logs(1, [ALPHA, BRAVO], ["war_state"], CLAN_LOG)
    panel, _ = await open_panel(server_bot(db), "2PP")
    await tick(panel, "war_state")
    # The next pick arrives before the press has been dealt with.
    pressed, _ = await asyncio.gather(press(panel, "Switch off"), pick_clan(panel, "all"))
    assert said(pressed) == "✅ **1** log is now off for **Alpha**."
    assert await stored(db) == {(BRAVO, "war_state"): CLAN_LOG}


async def test_unlinking_a_clan_at_that_moment_leaves_none_of_its_logs_behind(db):
    await link(db, ALPHA, BRAVO)
    panel, _ = await open_panel(server_bot(db), "2PP")
    await tick(panel, "war_state")
    await asyncio.gather(press(panel, "Switch on"), db.remove_guild_clan(1, ALPHA))
    assert await stored(db) == {}


async def test_a_clan_linked_meanwhile_keeps_what_another_manager_set_for_it(db):
    await link(db, ALPHA, BRAVO)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    await link(db, CHARLIE)
    await db.set_clan_log(1, CHARLIE, "war_state", WAR_LOG)
    it = await press(panel, "Switch on")  # on the page of "All 2 clans"
    assert said(it) == "✅ **1** log now posts in <#10> for **2** clans."
    assert page(it).author.name == "All 3 clans"
    assert (await stored(db))[CHARLIE, "war_state"] == WAR_LOG


async def test_someone_without_the_role_cant_use_it(db):
    await link(db, ALPHA, BRAVO)
    bot = server_bot(db)
    [check] = Logs.logs_panel.checks
    with pytest.raises(MissingManagerRole):
        await check(act(bot, PLAYER, guild=ServerGuild()))
    panel, _ = await open_panel(bot)
    await tick(panel, "war_state")
    before = panel.embed().description
    clicks = [
        await click(panel, panel.clan_select, PLAYER, values=[BRAVO]),
        await click(panel, panel.log_select, PLAYER, values=["donations"]),
        await pick_channel(panel, CLAN_LOG, PLAYER),
        *[await press(panel, label, PLAYER) for label in buttons(panel)],
    ]
    assert len(clicks) == len(panel.children)
    for it in clicks:
        reply = it.response.last("send")
        assert reply["ephemeral"] is True and "Bot Manager" in reply["embed"].description
        assert it.response.last("edit") is None
    assert await stored(db) == {} and ticked(panel) == {"war_state"}
    assert panel.embed().description == before


async def test_it_greys_out_when_it_times_out(db):
    await link(db, ALPHA, BRAVO)
    panel, it = await open_panel(server_bot(db))
    await panel.on_timeout()
    assert len(panel.children) == 7 and all(item.disabled for item in panel.children)
    assert it.original_edits == [{"view": panel}]


# ------------------------------------------------------------------ the server's own logs


async def test_the_servers_own_logs_and_back(db):
    await link(db, ALPHA, BRAVO)
    await db.set_server_log(1, "maintenance", WAR_LOG)
    panel, _ = await open_panel(server_bot(db))
    await tick(panel, "war_state")
    it = await press(panel, "Server logs")
    assert page(it).title == "Server logs" and page(it).author.name is None
    assert where(page(it)) == {
        "Flagged player joined": "—",
        "Roster changes": "—",
        "API maintenance start / end": "<#11>",
        "Account linked": "—",
    }
    assert "`/logs clan`" not in page(it).description  # these have no ping role or color
    assert buttons(panel) == ["Switch on", "Switch off", "Clan logs"]
    assert panel.clan_select not in panel.children and ticked(panel) == set()
    await tick(panel, "flag_alert", "maintenance")
    it = await press(panel, "Switch on")
    assert said(it).splitlines()[0] == "✅ **2** server logs now post in <#10>."
    await tick(panel, "maintenance")
    assert said(await press(panel, "Switch off")) == "✅ **1** server log is now off."
    rows = await db.fetchall("SELECT log_type, channel_id FROM server_logs")
    assert [tuple(r) for r in rows] == [("flag_alert", HERE)] and await stored(db) == {}
    await press(panel, "Clan logs")
    assert ticked(panel) == {"war_state"} and panel.clan_select in panel.children


async def test_without_clans_it_still_offers_the_servers_own_logs(db):
    panel, it = await open_panel(server_bot(db))
    embed = it.response.last("send")["embed"]
    assert "`/setup clan`" in embed.description and "Roster changes" in where(embed)
    assert buttons(panel) == ["Switch on", "Switch off"]
    await tick(panel, "roster_change")
    assert said(await press(panel, "Switch on")) == "✅ **1** server log now posts in <#10>."
    # Once a clan is linked, the next click offers the clan logs.
    await link(db, ALPHA)
    await tick(panel, "roster_change")
    assert buttons(panel) == ["Switch on", "Switch off", "Clan logs"]


# ------------------------------------------------------------------ many clans, Discord's limits


def many_tags(n):
    letters = "0289PYLQGRJCUV"
    return [f"#2{letters[i // 14]}{letters[i % 14]}" for i in range(n)]


@pytest.mark.parametrize("n, pages", [(24, 1), (25, 2), (30, 2), (47, 3)])
async def test_every_clan_can_be_picked_past_the_menus_25(db, n, pages):
    await link(db, *many_tags(n))
    tags = await db.get_guild_clans(1)
    panel, it = await open_panel(server_bot(db))
    assert it.response.last("send")["embed"].author.name == f"All {n} clans"
    seen = []
    for _ in range(pages):
        options = clan_options(panel)
        assert len(options) <= 25 and options[0] == (f"All {n} clans", "all")
        seen += [value for _, value in options if value.startswith("#")]
        if pages > 1:
            assert options[-1] == ("More clans", "more")
            await pick_clan(panel, "more")
    assert seen == tags
    assert panel.clan_tag is None  # turning the page picks no clan
    assert clan_options(panel)[1][1] == tags[0]  # and after the last comes the first again


async def test_the_clan_menu_says_which_clans_it_shows(db):
    await link(db, *many_tags(47))
    panel, _ = await open_panel(server_bot(db))
    said = []
    for _ in range(3):
        said.append(panel.clan_select.options[-1].description)
        await pick_clan(panel, "more")
    assert said == ["Shown now: 1 to 23 of 47", "Shown now: 24 to 46 of 47", "Shown now: 47 of 47"]


async def test_a_clan_far_down_the_list_is_on_the_menu_when_its_shown(db):
    await link(db, *many_tags(30))
    tags = await db.get_guild_clans(1)
    panel, _ = await open_panel(server_bot(db), tags[28])
    assert [o.value for o in panel.clan_select.options if o.default] == [tags[28]]
    await tick(panel, "war_state")
    await press(panel, "Switch on")
    assert await stored(db) == {(tags[28], "war_state"): HERE}
    await pick_clan(panel, "more")  # from the last page to the first
    assert clan_options(panel)[1][1] == tags[0] and panel.clan_tag == tags[28]


async def test_the_fullest_page_is_within_discords_limits(db, monkeypatch):
    big = 10**18
    names = {name for name, _, _ in LOGS.values() if name}
    monkeypatch.setattr(EMOJIS, "_by_name", {name: f"<:{name}:{big}>" for name in names})
    tags = many_tags(99)
    await link(db, *tags)
    channels = [text_channel(big + i) for i in range(2)]
    kinds = list(CLAN_LOG_TYPES)
    for i, tag in enumerate(tags[1:]):
        for half in (0, 1):  # two channels for each clan, and most of them are gone
            await db.set_clan_logs(1, [tag], kinds[half::2], big + 2 * i + half)
    panel, it = await open_panel(Bot(db, *channels), channel=channels[0])
    embed = it.response.last("send")["embed"]
    assert where(embed)["War start / end"] == "⚠️ 98 channels `98/99`"
    assert " and 182 more: deleted, or hidden from me." in embed.description
    needed = [f"I need {name}" for name in _base.POST_PERMISSIONS.values()]
    panel.closed = {big + i: [*needed, "deleted, or hidden from me"][i % 5] for i in range(196)}
    embed = panel.embed()
    assert embed.description.count(" arrives in ") == 5 and len(embed.description) <= 4096
    rows = panel.to_components()
    assert len(rows) == 4 and all(len(row["components"]) <= 5 for row in rows)
    [menu] = rows[1]["components"]
    game_icons = {o["value"] for o in menu["options"] if o["emoji"]["id"]}
    assert game_icons == {kind for kind in CLAN_LOG_TYPES if LOGS[kind][0]}
    # Nor when an answer that names as many moved logs as it may stands under it.
    for i, tag in enumerate(tags):
        await db.set_clan_logs(1, [tag], CLAN_LOG_TYPES, big + i % 3)
    channels.append(text_channel(big + 2))
    panel, _ = await open_panel(Bot(db, *channels, text_channel(HERE)))
    await tick(panel, *CLAN_LOG_TYPES)
    it = await press(panel, "Switch on")
    assert sum(len(e) for e in it.response.last("edit")["embeds"]) <= 6000
    assert len(panel.to_components()) == 5


# ------------------------------------------------------------------ from /setup clan


async def linked(db, user_id=MANAGER, channel=None):
    """``/setup clan`` for Bravo, in a server that has Alpha: the interaction with its answer."""
    await link(db, ALPHA)
    bot = server_bot(db)

    async def get_clan(tag):
        return NS(tag=tag, name="Bravo", badge=None)

    async def refresh_clan_now(tag):
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Bravo', 'x')", (tag,))

    bot.coc = NS(get_clan=get_clan)
    bot.collector = NS(refresh_clan_now=refresh_clan_now)
    it = act(bot, user_id, guild=ServerGuild(), channel=bot.get_channel(HERE))
    it.followup = Followup()
    await setup_cog.Setup.setup_clan.callback(setup_cog.Setup(bot), it, BRAVO, channel)
    return it


async def test_setup_clan_offers_the_panel_for_the_clan_just_linked(db):
    answered = await linked(db)
    [(_, answer)] = answered.followup.sent
    assert answer["embed"].description.splitlines()[-1] == "Next: `/logs panel` to pick the logs you want."
    await db.set_channel_clan(HERE, 1, ALPHA)  # the channel's own clan doesn't win over it
    it = act(answered.client, guild=ServerGuild(), channel=answered.channel)
    await button(answer["view"], "Set up logs").callback(it)
    sent = it.response.last("send")
    assert sent["ephemeral"] is True and sent["embed"].author.name == "Bravo (#2QQ)"
    assert sent["view"].origin is it


async def test_setup_clan_says_when_the_clan_was_linked_before(db):
    """And offers its logs as long as it has none."""
    await db.add_guild_clan(1, BRAVO)
    [(_, answer)] = (await linked(db)).followup.sent
    assert answer["embed"].description.splitlines() == [
        "✅ **Bravo** is already linked to this server.",
        "Next: `/logs panel` to pick the logs you want.",
    ]
    assert button(answer["view"], "Set up logs")


async def test_setup_clan_offers_no_logs_to_a_clan_that_has_some(db):
    await db.add_guild_clan(1, BRAVO)
    await db.set_clan_log(1, BRAVO, "donations", CLAN_LOG)
    [(_, answer)] = (await linked(db, channel=text_channel(HERE))).followup.sent
    assert answer["embed"].description == (
        f"✅ **Bravo** is already linked to this server. Default clan for <#{HERE}>."
    )
    assert "view" not in answer
    assert await db.get_channel_clan(HERE) == BRAVO


async def test_the_set_up_button_checks_the_role_again(db):
    answered = await linked(db)
    [(_, answer)] = answered.followup.sent
    it = act(answered.client, PLAYER, guild=ServerGuild())
    with pytest.raises(MissingManagerRole):
        await button(answer["view"], "Set up logs").callback(it)
    assert it.response.calls == []


async def test_the_set_up_button_refuses_a_clan_unlinked_since(db):
    answered = await linked(db)
    [(_, answer)] = answered.followup.sent
    await db.remove_guild_clan(1, BRAVO)
    it = act(answered.client, guild=ServerGuild(), channel=answered.channel)
    with pytest.raises(ResolveError, match="`#2QQ` isn't linked to this server"):
        await button(answer["view"], "Set up logs").callback(it)
    assert it.response.calls == []


async def test_the_set_up_button_greys_out_when_it_times_out(db):
    answered = await linked(db)
    [(_, answer)] = answered.followup.sent
    await answer["view"].on_timeout()
    assert answered.followup.edits == [{"view": answer["view"]}]
    assert all(item.disabled for item in answer["view"].children)


async def test_setup_clan_offers_no_button_that_would_only_refuse(db, monkeypatch):
    async def leads_it(*args):
        return True

    monkeypatch.setattr(setup_cog, "is_clan_leader", leads_it)  # a verified leader, not a manager
    [(_, answer)] = (await linked(db, PLAYER)).followup.sent
    assert "view" not in answer
    # Nor does it send them to a command that would.
    first, then = answer["embed"].description.splitlines()
    assert "Linked **Bravo**" in first and then == "Next: a bot manager can pick its logs with `/logs panel`."
