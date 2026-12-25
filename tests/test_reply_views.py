"""Replies and their menus: errors stay private, menus grey out when they time out (persistent
buttons beside them keep working everywhere), buttons on a shared message answer privately for
anyone but the person who ran the command, long lists are paged instead of cut, and alerts can't be
edited into a state /track add refuses."""

import ast
import asyncio
import importlib
import inspect
import pkgutil
from datetime import timedelta
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero import cogs, commands_doc
from clashhero.cogs import _base, autoboards, bases, rosters
from clashhero.cogs import army as army_cog
from clashhero.cogs import legends as cog
from clashhero.cogs import reminders as rem
from clashhero.cogs import setup as setup_cog
from clashhero.cogs._roster_views import EphemeralView
from clashhero.cogs.autoroles import Autoroles, list_sections
from clashhero.cogs.privacy import ConfirmDelete
from clashhero.repos import reminders as R
from clashhero.repos.autoroles import Mapping
from clashhero.repos.legends import BoardEntry, DayStats
from clashhero.services.emojis import EMOJIS
from clashhero.utils.ranked import LEAGUE_TIERS
from clashhero.utils.resolve import ResolveError, parse_color, parse_tag, resolve_player


class Response:
    def __init__(self, *, deferred_type=None):
        self.type = deferred_type
        self.sent, self.edits, self.deferred = [], [], []

    def is_done(self):
        return self.type is not None or bool(self.sent)

    async def defer(self, **kw):
        self.deferred.append(kw)
        self.type = discord.InteractionResponseType.deferred_channel_message

    async def send_message(self, **kw):
        self.sent.append(kw)

    async def edit_message(self, **kw):
        self.edits.append(kw)


class Followup:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kw):
        self.sent.append(kw)


def interaction(user_id=1, *, message=None, response=None, original=None, client=None):
    i = NS(
        client=client or NS(),
        guild_id=None,
        command=None,
        user=NS(id=user_id),
        message=message,
        response=response or Response(),
        followup=Followup(),
        edits=[],
        deleted=[],
    )

    async def edit_original_response(**kw):
        i.edits.append(kw)

    async def original_response():
        return original

    async def delete_original_response():
        i.deleted.append(True)

    i.edit_original_response = edit_original_response
    i.original_response = original_response
    i.delete_original_response = delete_original_response
    return i


def shared_message(runner_id):
    """A public message posted by a command ``runner_id`` ran."""
    return NS(flags=NS(ephemeral=False), interaction_metadata=NS(user=NS(id=runner_id)))


# ------------------------------------------------------------------ errors stay private


async def test_errors_after_a_public_defer_replace_the_placeholder_privately():
    thinking = NS(flags=NS(loading=True, ephemeral=False))
    i = interaction(
        response=Response(deferred_type=discord.InteractionResponseType.deferred_channel_message),
        original=thinking,
    )
    await _base.send_error(i, ResolveError("Nope."))
    assert i.deleted == [True]  # the public "thinking..." placeholder is gone
    [sent] = i.followup.sent
    assert sent["ephemeral"] and "Nope." in sent["embed"].description


async def test_errors_leave_a_reply_already_sent_alone():
    posted = NS(flags=NS(loading=False, ephemeral=False))
    i = interaction(
        response=Response(deferred_type=discord.InteractionResponseType.deferred_channel_message),
        original=posted,
    )
    await _base.send_error(i, ResolveError("Nope."))
    assert i.deleted == [] and i.followup.sent[0]["ephemeral"]
    fresh = interaction()
    await _base.send_error(fresh, ResolveError("Nope."))
    assert fresh.response.sent[0]["ephemeral"]


async def test_an_error_reply_that_cant_be_sent_is_logged(caplog):
    """Discord only waits 3 seconds for a reply: when even the error reply is too late (or fails
    otherwise) the user sees "The application did not respond", so the log must say why."""

    class Late(Response):
        async def send_message(self, **kw):
            raise discord.NotFound(
                NS(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown interaction"}
            )

    i = interaction(response=Late())
    i.command = NS(qualified_name="bases add")
    i.created_at = discord.utils.utcnow() - timedelta(seconds=3.5)
    with caplog.at_level("WARNING", logger="clashhero.cogs._base"):
        await _base.send_error(i, ResolveError("Nope."))
    [record] = [r for r in caplog.records if r.name == "clashhero.cogs._base"]
    text = record.getMessage()
    assert record.levelname == "WARNING" and "/bases add" in text and "Unknown interaction" in text
    assert "Nope." in text and "3.5 s" in text


# ------------------------------------------------------------------ menus that time out


class Message:
    def __init__(self):
        self.edits = []

    async def edit(self, **kw):
        self.edits.append(kw)


async def test_menus_grey_out_when_they_time_out():
    for view in (
        ConfirmDelete(NS(), 1),
        cog.Pager(1, 3, None),
    ):
        view.message = Message()
        await view.on_timeout()
        assert all(item.disabled for item in view.children)
        assert view.message.edits == [{"view": view}]


async def test_the_account_menu_greys_out_but_day_buttons_keep_working():
    view = cog.AltSelectView(1, [("#2PQ", "Amy"), ("#2PR", "Bob")], None)
    view.add_item(cog.LegendLogsButton("#2PQ"))
    view.message = Message()
    await view.on_timeout()
    assert view.select.disabled and not view.children[1].item.disabled


async def test_remember_keeps_the_sent_message():
    view = _base.ExpiringView()
    sent = Message()
    await view.remember(interaction(), sent)
    assert view.message is sent
    later = _base.ExpiringView()
    i = interaction(original=sent)
    await later.remember(i)
    assert later.message is sent


class Clicky(_base.ExpiringView):
    """A view whose button updates its message in place, or (``reply``) answers with a new one."""

    reply = False

    @discord.ui.button(label="Go")
    async def go(self, interaction, _button) -> None:
        if self.reply:
            await interaction.response.send_message(content="hi", ephemeral=True)
        else:
            await interaction.response.edit_message(view=self)


class UpdatingResponse(Response):
    async def edit_message(self, **kw):
        self.edits.append(kw)
        self.type = discord.InteractionResponseType.message_update


def reply_message(*, private: bool, mid: int = 7):
    m = Message()
    m.flags, m.id = NS(ephemeral=private), mid
    return m


def from_server(i, *, expires_in=timedelta(minutes=15), channel=None):
    """``i`` as an interaction in a server channel the bot can see, its token valid ``expires_in``."""
    i.guild_id, i.app_permissions, i.data = 1, discord.Permissions.all(), {}
    i.expires_at = discord.utils.utcnow() + expires_in
    i.channel = channel
    return i


async def test_a_click_on_a_private_reply_greys_it_out_through_the_newest_token():
    view = Clicky(timeout=600)
    first = reply_message(private=True)
    await view.remember(from_server(interaction(original=first)))
    assert view.message is first and view.channel_message is None
    click = from_server(interaction(message=reply_message(private=True), response=UpdatingResponse()))
    await view._scheduled_task(view.go, click)
    assert view.message_expires == click.expires_at  # the click's token: 15 minutes from the click
    other = from_server(interaction(message=reply_message(private=True)))  # answered with a new reply
    view.reply = True
    await view._scheduled_task(view.go, other)
    assert view.message_expires == click.expires_at  # its token can't edit this message
    await view.on_timeout()
    assert click.edits == [{"view": view}] and first.edits == [] and view.go.disabled
    view.stop()


async def test_a_public_reply_greys_out_with_the_bots_own_token_once_the_interactions_ran_out():
    by_bot = Message()
    channel = NS(get_partial_message=lambda mid: by_bot if mid == 7 else None)
    view = Clicky(timeout=600)
    sent = reply_message(private=False)
    await view.remember(from_server(interaction(original=sent), channel=channel))
    assert view.channel_message is by_bot and view._cutoff is None  # nothing to cut short
    view.message_expires = discord.utils.utcnow() - timedelta(seconds=1)  # 15 minutes later
    await view.on_timeout()
    assert sent.edits == [] and by_bot.edits == [{"view": view}]
    # A click on it keeps the message itself, which the bot's token edits.
    clicked = Clicky(timeout=600)
    on_public = reply_message(private=False)
    await clicked._scheduled_task(clicked.go, from_server(interaction(message=on_public)))
    assert clicked.channel_message is on_public
    clicked.stop()


async def test_a_private_reply_times_out_before_its_token_runs_out():
    view = Clicky(timeout=600)  # longer than the token has left
    sent = reply_message(private=True)
    left = _base.TOKEN_MARGIN + timedelta(milliseconds=50)  # it greys out 50 ms from now
    await view.remember(from_server(interaction(original=sent), expires_in=left))
    assert view._cutoff is not None and not view.is_finished()
    await asyncio.sleep(0.2)
    assert view.is_finished() and view.go.disabled and sent.edits == [{"view": view}]


# ------------------------------------------------------------------ persistent buttons on a view that ends


def press(client, item, mid, values=()):
    """A click on ``item`` on message ``mid`` (``values``: what was picked in a menu), as Discord reports
    it: ``client``'s own view store finds what answers it."""
    client._connection.parse_interaction_create(
        {
            "type": 3,
            "id": "1",
            "application_id": "2",
            "token": "token",
            "version": 1,
            "attachment_size_limit": 0,
            "data": {
                "component_type": item.type.value,
                "custom_id": item.custom_id,
                "values": list(values),
            },
            "message": {
                "id": str(mid),
                "type": 0,
                "content": "",
                "components": [{"type": 1, "components": [item.to_component_dict()]}],
            },
        }
    )


class Stays(discord.ui.DynamicItem[discord.ui.Button], template="test:stays"):
    """A persistent button: registered once, it answers on every message."""

    def __init__(self) -> None:
        super().__init__(discord.ui.Button(label="Stays", custom_id="test:stays"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction) -> None:
        interaction.client.pressed.append(interaction.message.id)


class Mixed(EphemeralView):
    """A view with buttons of its own beside a persistent one."""

    def __init__(self, timeout: float = 600) -> None:
        super().__init__(timeout=timeout)
        self.add_item(Stays())

    @discord.ui.button(label="Done")
    async def done(self, _interaction, _button) -> None:
        self.stop()

    @discord.ui.button(label="Drop")
    async def drop(self, interaction, _button) -> None:
        self.remove_item(self.children[-1])
        interaction.client._connection.store_view(self, 7)  # as response.edit_message(view=self) does


def showing(view):
    """A real discord.py client with ``view`` on message 7."""
    client = discord.Client(intents=discord.Intents.none())
    client.pressed = []
    client.add_dynamic_items(Stays)  # when the bot starts
    client._connection.store_view(view, 7)  # as sending it does
    return client


async def answers_elsewhere(client):
    """Whether the persistent button still answers on another message."""
    press(client, Stays(), 999)
    await asyncio.sleep(0)
    return client.pressed == [999]


async def test_a_persistent_button_outlives_a_view_that_times_out():
    """discord.py registers a persistent button once, for every message, but takes that back when
    a view that also has controls of its own ends: the button then failed everywhere, not just on
    that view's message."""
    view = Mixed(timeout=0.02)
    client = showing(view)
    await view.remember(interaction(client=client), reply_message(private=True))
    assert await view.wait()  # timed out: on_timeout runs next
    await asyncio.sleep(0)
    assert await answers_elsewhere(client)


async def test_a_persistent_button_answers_while_its_view_is_still_greying_out():
    """The edit that greys the view out can take long or lose its connection, so the button is
    back before that edit starts."""
    view = Mixed(timeout=0.02)
    client = showing(view)
    sent, edits = reply_message(private=True), []

    async def edit(**kw):
        edits.append(kw)
        await asyncio.Event().wait()  # never gets there

    sent.edit = edit
    await view.remember(interaction(client=client), sent)
    assert await view.wait()
    await asyncio.sleep(0)
    assert edits == [{"view": view}] and await answers_elsewhere(client)


async def test_a_persistent_button_outlives_a_view_its_own_button_stops():
    view = Mixed()
    client = showing(view)
    press(client, view.done, 7)
    await asyncio.sleep(0)
    assert view.is_finished() and await answers_elsewhere(client)


async def test_a_persistent_button_outlives_a_private_view_stopped_from_outside():
    view = Mixed()
    client = showing(view)
    view.origin = interaction(client=client)
    view.stop()
    assert await answers_elsewhere(client)


async def test_a_persistent_button_outlives_an_edit_that_drops_it():
    view = Mixed()
    client = showing(view)
    press(client, view.drop, 7)
    await asyncio.sleep(0)
    assert len(view.children) == 2 and await answers_elsewhere(client)
    view.stop()


async def test_a_view_that_cant_keep_its_persistent_button_says_so(caplog):
    showing(view := Mixed())
    view.stop()  # it never saw an interaction, so it has no bot to register the button with
    [record] = [r for r in caplog.records if r.name == "clashhero.cogs._base"]
    assert record.levelname == "WARNING" and "Mixed" in record.getMessage() and "Stays" in record.getMessage()
    caplog.clear()
    Clicky(timeout=600).stop()  # nothing persistent on it: nothing to say
    assert not caplog.records


# ------------------------------------------------------------------ names a view can't use


def attributes_set(cls: type) -> set[str]:
    """Every attribute a class sets itself, in its body or on ``self`` in its methods."""
    body = ast.parse(inspect.getsource(cls)).body[0]
    names = {
        target.id
        for node in body.body
        for target in getattr(node, "targets", [getattr(node, "target", None)])
        if isinstance(target, ast.Name)
    }
    return names | {
        node.attr
        for node in ast.walk(body)
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    }


def every_view(cls: type) -> set[type]:
    return {cls}.union(*(every_view(sub) for sub in cls.__subclasses__()))


def test_no_view_uses_a_name_its_base_class_needs():
    """The base classes keep the message a view is on in ``message`` and so on: a view storing its own
    text there would post the inside of the bot instead of it."""
    for module in pkgutil.iter_modules(cogs.__path__):
        importlib.import_module(f"{cogs.__name__}.{module.name}")
    bases = {_base.ExpiringView, EphemeralView}
    reserved = set().union(*map(attributes_set, bases))
    assert {"message", "message_expires", "channel_message", "_client", "_origin"} <= reserved
    views = [v for v in every_view(_base.ExpiringView) - bases if v.__module__.startswith(cogs.__name__)]
    assert len(views) > 15
    assert {v.__name__: used for v in views if (used := attributes_set(v) & reserved)} == {}


# ------------------------------------------------------------------ shared messages


async def test_pager_turns_for_its_owner_and_answers_others_privately():
    async def render(page):
        return discord.Embed(title=f"page {page}")

    pager = cog.Pager(1, 3, render)
    mine = interaction(1, message=shared_message(1))
    await pager._turn(mine, 1)
    assert pager.page == 1 and mine.response.edits[0]["embed"].title == "page 1"
    other = interaction(2, message=shared_message(1))
    await pager._turn(other, 1)
    assert pager.page == 1  # the shared message didn't move
    [reply] = other.response.sent
    assert reply["ephemeral"] and reply["embed"].title == "page 2"
    assert reply["view"].owner_id == 2 and reply["view"].page == 2


async def test_account_switcher_options_and_private_copies(monkeypatch):
    monkeypatch.setitem(EMOJIS._by_name, "th17", "<:th17:1234567890123456789>")
    rows = [{"player_tag": f"#P{i:02d}", "name": f"Acct {i}", "town_hall": 17} for i in range(30)]

    async def render(tag):
        return discord.Embed(title=tag), None

    view = cog.AltSelectView(1, rows, render, current="#P28")
    options = view.select.options
    assert len(options) == 25 and any(o.value == "#P28" and o.default for o in options)
    assert options[0].emoji.id == 1234567890123456789 and options[0].description == "#P00"
    other = interaction(2, message=shared_message(1))
    view.select._values = ["#P03"]
    await view._on_select(other)
    assert other.edits == [] and other.response.deferred[0]["ephemeral"]
    assert other.followup.sent[0]["ephemeral"] and other.followup.sent[0]["embed"].title == "#P03"
    mine = interaction(1, message=shared_message(1))
    await view._on_select(mine)
    assert mine.edits[0]["embed"].title == "#P03"
    assert [o.value for o in view.select.options if o.default] == ["#P03"]  # ticked


async def test_legend_view_buttons_answer_others_privately(db, monkeypatch):
    async def render(*args, **kwargs):
        return discord.Embed(title="day"), None

    monkeypatch.setattr(cog, "render_legend_view", render)
    await db.execute(
        "INSERT INTO players (player_tag, name, league, updated_at) "
        "VALUES ('#2PQ', 'Alice', 'Legend League I', 'x')"
    )
    button = cog.LegendViewButton("season", "#2PQ", "2026-11-30")
    other = interaction(2, message=shared_message(1), client=NS(db=db))
    await button.callback(other)
    assert other.edits == [] and other.response.deferred[0] == {"ephemeral": True, "thinking": True}
    assert other.followup.sent[0]["ephemeral"] and other.followup.sent[0]["embed"].title == "day"
    runner = interaction(1, message=shared_message(1), client=NS(db=db))
    await button.callback(runner)
    assert runner.edits[0]["embed"].title == "day" and runner.followup.sent == []
    private = interaction(2, message=NS(flags=NS(ephemeral=True)), client=NS(db=db))
    await button.callback(private)
    assert private.edits  # a private reply: only the clicker sees it, so it switches in place


def test_leaderboard_menus_list_all_fifty(monkeypatch):
    monkeypatch.setitem(EMOJIS._by_name, "th17", "<:th17:1234567890123456789>")
    entries = [BoardEntry(f"#P{i}", f"Player {i}", 17, 5500 - i, DayStats(f"#P{i}", [40])) for i in range(50)]
    view = cog.board_view(7, entries)
    selects = [c.item for c in view.children]
    assert [len(s.options) for s in selects] == [25, 25]
    assert [s.custom_id for s in selects] == ["lg:board:7", "lg:board:7:1"]
    assert all(cog.BoardSelect.__discord_ui_compiled_template__.fullmatch(s.custom_id) for s in selects)
    assert selects[1].placeholder.endswith("(#26–50)")
    first = selects[0].options[0]
    assert first.label == "Player 0" and first.description == "#1 · 5,500 trophies · today +40"


# ------------------------------------------------------------------ /help


def command(name):
    async def callback(interaction: discord.Interaction): ...

    return discord.app_commands.Command(name=name, description=f"about {name}", callback=callback)


class FakeCog:
    def __init__(self, *names):
        self.names = names

    def walk_app_commands(self):
        return [command(n) for n in self.names]


def test_help_uses_section_titles_in_page_order():
    bot = NS(
        cogs={
            "War": FakeCog("war"),
            "Setup": FakeCog("setup"),
            "Legends": FakeCog("legends"),
        }
    )
    assert list(commands_doc.sections(bot)) == ["Server setup", "Legends and ranked", "War"]


async def test_help_ticks_the_chosen_category_and_keeps_every_one():
    categories = {f"Category {i:02d}": [command("x")] for i in range(30)}
    view = army_cog.HelpView(NS(), categories)
    assert [len(s.options) for s in view.selects] == [25, 5]  # none dropped past 25
    i = interaction()
    i.guild_id = None
    await view.show(i, "Category 27")
    ticked = [o.value for s in view.selects for o in s.options if o.default]
    assert ticked == ["Category 27"]
    assert i.response.edits[0]["embeds"][0].title == "Category 27"


# ------------------------------------------------------------------ /track edit


def sub(**kw):
    base = {
        "attacks": 1,
        "defenses": 1,
        "ping_role_id": None,
        "channel_id": 0,
        "day_end_reminder": 0,
        "guild_id": 5,
    }
    return {**base, **kw}


def test_track_edit_follows_the_add_rules():
    def edited(alert, changes):
        [(_, edit)] = cog.alert_edits([alert], changes, 5)
        return edit == changes

    assert edited(sub(), {"attacks": 0})
    with pytest.raises(ResolveError, match="at least one"):
        edited(sub(defenses=0), {"attacks": 0})
    assert edited(sub(defenses=0, day_end_reminder=1), {"attacks": 0})  # the reminder is on
    with pytest.raises(ResolveError, match="channel alerts"):
        edited(sub(), {"ping_role_id": 9})  # a DM alert can't ping a role
    assert edited(sub(channel_id=3), {"ping_role_id": 9})
    with pytest.raises(ResolveError, match="another server"):
        edited(sub(guild_id=None), {"channel_id": 3})


def used_in(channel, *, person, bot):
    """A command used in ``channel``, with what the person and the bot may do there."""
    return NS(channel=channel, permissions=perms(*person), app_permissions=perms(*bot))


def perms(*names):
    return discord.Permissions(**dict.fromkeys(names, True))


WRITER = ("view_channel", "send_messages", "embed_links")


def test_plain_text_posts_need_no_embed_links():
    here = used_in(NS(), person=WRITER, bot=("view_channel", "send_messages"))
    _base.check_can_post(here, None, embeds=False)
    with pytest.raises(ResolveError, match=r"I can't post here: I'm missing \*\*Embed Links\*\*\."):
        _base.check_can_post(here, None)


def test_a_thread_has_its_own_permission_to_write():
    """Send Messages does nothing in a thread: Send Messages in Threads is what counts there."""
    thread = discord.Thread.__new__(discord.Thread)
    writer = ("view_channel", "send_messages_in_threads", "embed_links")
    _base.check_can_post(used_in(thread, person=writer, bot=writer), None)
    with pytest.raises(ResolveError, match="You can't send messages here"):
        _base.check_can_post(used_in(thread, person=WRITER, bot=writer), None)
    with pytest.raises(ResolveError, match=r"I'm missing \*\*Send Messages in Threads\*\*\."):
        _base.check_can_post(used_in(thread, person=writer, bot=WRITER), None)


def test_a_channel_nobody_picked_is_only_checked_for_the_bot():
    here = used_in(NS(), person=("view_channel",), bot=WRITER)
    _base.check_can_post(here, None, check_user=False)
    with pytest.raises(ResolveError, match="You can't send messages here"):
        _base.check_can_post(here, None)


# ------------------------------------------------------------------ very long typed text

# A whole page pasted into an option, which Discord allows. An answer repeating all of it is over
# Discord's limit: the person would only see "The application did not respond".
PAGE = "x" * 5900


@pytest.mark.parametrize(
    "read",
    [
        parse_tag,
        rosters.parse_time,
        lambda text: parse_color(text, "gold"),
        rem.Reminders._roles,
        lambda text: rem.Reminders._duration("war", text),
    ],
)
def test_an_error_repeats_only_the_start_of_a_long_text(read):
    with pytest.raises(ResolveError) as e:
        read(PAGE)
    assert f"`{PAGE[:99]}…`" in str(e.value)


@pytest.mark.parametrize(
    "find",
    [
        lambda i: resolve_player(i, f"#{PAGE}"),
        lambda i: bases.get_base_or_fail(i, PAGE),
        lambda i: rosters.get_roster_or_fail(i, PAGE),
        lambda i: rosters.group_or_fail(i, {"id": 1, "name": "CWL"}, PAGE),
        lambda i: cog.Legends(i.client)._location(PAGE),
        lambda i: autoboards.Autoboards.create.callback(None, i, NS(), NS(value="daily"), at=PAGE),
    ],
)
async def test_not_found_repeats_only_the_start_of_a_long_text(db, find):
    async def no_countries(limit=None):
        return []

    i = interaction(client=NS(db=db, coc=NS(search_locations=no_countries)))
    with pytest.raises(ResolveError) as e:
        await find(i)
    assert "xxx…" in str(e.value) and len(str(e.value)) < 200


@pytest.mark.parametrize(
    ("command", "option"),
    [
        (army_cog.Army.army_link_cmd, "name"),
        (setup_cog.Setup.category_set, "category"),
        (Autoroles.leagues, "league"),
        (Autoroles.builder_leagues, "league"),
        (Autoroles.nickname_config, "family_format"),
        (Autoroles.nickname_config, "non_family_format"),
    ],
)
def test_a_text_the_answer_shows_has_a_limit(command, option):
    assert command._params[option].max_value == 100


# ------------------------------------------------------------------ lists paged, never cut


def test_section_embeds_split_by_fields_and_characters():
    lines = [f"line {i} " + "x" * 90 for i in range(200)]
    embeds = _base.section_embeds("Roles", [("Town Hall", lines), ("Settings", ["on"])])
    assert len(embeds) > 1 and embeds[0].title == f"Roles (1/{len(embeds)})"
    assert all(len(e) <= 6000 and len(e.fields) <= 25 for e in embeds)
    values = "\n".join(f.value for e in embeds for f in e.fields)
    assert all(f"line {i} " in values for i in range(200))


def test_a_section_can_go_on_without_its_name_until_the_next_embed():
    lines = [f"line {i} " + "x" * 90 for i in range(200)]
    first, *more = _base.section_embeds("Roles", [("Town Hall", lines)], continued="\u200b")
    assert more
    for name, e in [("Town Hall", first), *(("Town Hall (cont.)", e) for e in more)]:
        assert [f.name for f in e.fields] == [name, *["\u200b"] * (len(e.fields) - 1)]


def test_autorole_list_shows_every_mapping_within_limits(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {f"th{t}": f"<:th{t}:1234567890123456789>" for t in range(1, 20)})
    maps = [Mapping("town_hall", "", str(t), 900000000000000000 + t) for t in range(3, 20)]
    clans = [f"#CL{i}" for i in range(10)]
    for c in clans:
        maps += [
            Mapping("clan_role", c, k, 910000000000000000) for k in ("leader", "coLeader", "admin", "member")
        ]
        maps.append(Mapping("war", c, "war", 920000000000000000))
    maps += [Mapping("league", "", lg.lower(), 930000000000000000) for lg in LEAGUE_TIERS]
    maps += [Mapping("trophy_band", "", f"{b}-{b + 99}", 940000000000000000) for b in range(5000, 6000, 100)]
    settings = {
        "auto_update": 1,
        "removal_delay_hours": 0,
        "allow_not_linked": 0,
        "allow_non_family": 0,
        "only_verified_clan_roles": 0,
        "nick_enabled": 0,
    }
    names = {c: f"**Clan {i}**" for i, c in enumerate(clans)}
    embeds = _base.section_embeds("Autoroles", list_sections(maps, names, settings))
    assert all(len(e) <= 6000 and len(e.fields) <= 25 for e in embeds)
    values = "\n".join(f.value for e in embeds for f in e.fields)
    assert all(name in values for name in names.values())
    assert all(
        f"<:th{t}:1234567890123456789>**{t}** → <@&{900000000000000000 + t}>" in values for t in range(3, 20)
    )
    assert all(f"**{league}**" in values for league in LEAGUE_TIERS)
    assert all(f"**{b:,}–{b + 99:,}**" in values for b in range(5000, 6000, 100))


def test_alias_and_category_lists():
    rows = [
        {"clan_tag": "#A", "name": "*Alpha*", "alias": "AH1", "category": "Main"},
        {"clan_tag": "#B", "name": None, "alias": "B", "category": None},
        *(
            {"clan_tag": f"#C{i}", "name": f"Clan {i}", "alias": None, "category": f"Cat {i:02d}"}
            for i in range(40)
        ),
    ]
    assert setup_cog.alias_lines(rows) == ["`AH1` → **\\*Alpha\\*** `#A`", "`B  ` → `#B`"]  # no "?"
    lines = setup_cog.category_lines(rows)
    assert lines[0] == "**Cat 00** · 1 clan" and lines[-2:] == ["\n**Uncategorized** · 1 clan", "• `#B`"]
    assert sum(1 for line in lines if line.lstrip("\n").startswith("**")) == 42  # all 42 categories


# ------------------------------------------------------------------ reminders


def test_reminder_pings_are_plain_text_and_fit():
    pending = [R.Pending("#A", "*_King_*", "0/2"), R.Pending("#B", "@everyone", "0/2")]
    war = rem.Section("__Clan__", rem.Event("war:1", None, None, "@here"), pending)
    text = "".join(rem.build_messages("war", "Go!", [war], {"#A": 1}))
    assert "<@1> \\*\\_King\\_\\*\n" in text and "**\\_\\_Clan\\_\\_**" in text
    assert "@everyone" not in text and "@here" not in text  # a name can't ping anyone
    long = rem.build_messages("war", "x" * 2500, [war], {})
    assert all(len(m) <= 2000 for m in long) and len(long) == 2
    many = [R.Pending(f"#P{i}", f"Player number {i:02d}", "0/2") for i in range(200)]
    crowd = [war._replace(pending=many)]
    pieces = rem.build_messages("war", "Go!", crowd, {f"#P{i}": 1 for i in range(200)})
    assert all(len(m) <= 2000 for m in pieces) and "".join(pieces).count("Player number") == 200


def test_reminder_list_blocks_quote_one_clipped_line():
    row = {
        "id": 1,
        "type": "war",
        "duration_seconds": 3600,
        "channel_id": 5,
        "clans": "",
        "message": "a\n" + "b" * 200,
        "exclude_participant_list": 0,
    }
    quote = rem.reminder_block(row).split("\n")[-1]
    assert quote.startswith("> a b") and quote.endswith("…") and len(quote) <= 84


async def test_games_reminders_list_who_is_below_the_goal(db):
    for tag, points in (("#A", 4000), ("#B", 4600), ("#C", 100)):
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, town_hall, updated_at) "
            "VALUES (?, ?, '#CLAN', 16, 'x')",
            (tag, tag),
        )
        await db.execute(
            "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
            "VALUES ('2026-11', ?, '#CLAN', ?, 'x')",
            (tag, points),
        )
    usual = await R.games_pending(db, "#CLAN", "2026-11")
    assert sorted(p.player_tag for p in usual) == ["#C"]
    raised = await R.games_pending(db, "#CLAN", "2026-11", 5000)
    assert sorted(p.player_tag for p in raised) == ["#A", "#B", "#C"]  # 4,000 isn't done in a 5,000 event
    assert next(p.detail for p in raised if p.player_tag == "#A") == "4,000/5,000"


# ------------------------------------------------------------------ maintenance notice


def test_maintenance_notice_moves_the_clan_to_the_footer():
    from datetime import UTC, datetime

    client = NS(collector=NS(in_maintenance=True, maintenance_since=datetime(2026, 11, 30, 8, tzinfo=UTC)))
    e = discord.Embed(title="Legends today")
    e.set_author(name="Clan", icon_url="https://badge")
    e.set_footer(text="Updated")
    _base.add_maintenance_notice(client, e)
    assert e.author.name.startswith("🛠️ Clash of Clans API maintenance since 08:00 UTC")
    assert (e.footer.text, e.footer.icon_url) == ("Clan · Updated", "https://badge")
    calm = discord.Embed(title="t")
    assert _base.add_maintenance_notice(NS(), calm).author.name is None


async def test_paged_lists_can_carry_the_maintenance_notice():
    from datetime import UTC, datetime

    i = interaction()
    i.client = NS(collector=NS(in_maintenance=True, maintenance_since=datetime(2026, 11, 30, 8, tzinfo=UTC)))
    await _base.send_embeds(i, [discord.Embed(title="Reminders")], ephemeral=True, notice=True)
    [sent] = i.response.sent
    assert sent["ephemeral"] and sent["embeds"][0].author.name.startswith("🛠️")
