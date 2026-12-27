"""Pressing the buttons on war base messages, against a real (in-memory) database with fake
Discord objects: the player's **Base set ✅** on the CWL base they were sent, the leaders'
library panel (``/bases panel``): adding a base through its form, browsing, editing, deleting
and posting bases, and the base card; and the CWL round panel's buttons (change a base, re-pick,
send, settings) with the per-clan settings view."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_cwl_bases_service import CHANNEL as CLAN_CHANNEL
from test_cwl_bases_service import (
    LINEUP,
    LINK,
    NOW,
    ODD_NAMES,
    SEASON,
    SET_IT,
    NoFilesChannel,
    add_bases,
    add_image,
    due_time,
    event,
    labels,
    notices,
    out_of,
    rows_by_tag,
    summaries,
    war,
    world,
)
from test_roster_flows import FakeBot, FakeChannel, FakeGuild, FakeInteraction, text_of
from test_threads import THREAD, quiet_thread

from clashhero.cogs import _base_views as views
from clashhero.cogs import _cwl_base_rounds as rounds
from clashhero.cogs import bases as bases_cog
from clashhero.cogs import cwl_bases as cwl_cog
from clashhero.cogs._base import CHANNELS_AND_THREADS
from clashhero.cogs._base_views import settings_embed
from clashhero.cogs._war_embeds import cwl_season_label
from clashhero.cogs.bases import MAX_IMAGE_BYTES, Bases, render_base_card
from clashhero.constants import NEWEST_TOWN_HALL
from clashhero.repos import bases as base_repo
from clashhero.repos import cwl_bases
from clashhero.services import privacy
from clashhero.services.emojis import EMOJIS
from clashhero.services.outbox import Undelivered
from clashhero.utils import checks, seasons
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.fmt import player_link, ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import cwl_season_id

MANAGER = 9
NOT_YOURS = "Only the player this base is for, or a manager, can mark it set."
REPLACED = "This base was replaced; use your newer message."


async def managers(interaction, scope="bot"):
    """Stands in for ``has_permission``: only MANAGER is a manager (in any server)."""
    return interaction.user.id == MANAGER


async def sent_round(db, monkeypatch, **kw):
    """Round 1 sent: Alpha (#P1, user 101) by DM; Bravo (#P2, user 102) has closed DMs, so their
    base is in the clan's channel."""
    w = await world(db, monkeypatch, closed={102}, **kw)
    monkeypatch.setattr(rounds, "has_permission", managers)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    w.rid = await rounds.prepare_round(w.bot, event(1, LINEUP))
    await rounds.send_round(w.bot, w.rid, by=7)
    return w


def in_dm(bot, user_id):
    it = FakeInteraction(bot, user_id)
    it.guild = it.guild_id = None
    return it


def channel_post(w, user_id):
    return next(kw for content, kw in w.channel.sent if content and f"<@{user_id}>" in content)


async def press(view, it):
    """Press the message's Base set button the way discord.py does: rebuilt from its custom id."""
    sent = next(i for i in view.children if isinstance(i, views.BaseSetButton))
    match = views.BaseSetButton.__discord_ui_compiled_template__.fullmatch(sent.custom_id)
    button = await views.BaseSetButton.from_custom_id(it, sent.item, match)
    await button.callback(it)
    return it


def refusal(it):
    kw = it.response.last("send")
    assert kw["ephemeral"] is True and it.response.last("edit") is None
    return kw["embed"].description


def set_button(view):
    return next(i for i in view.children if isinstance(i, views.BaseSetButton)).item


async def test_base_set_by_owner_manager_and_refused_for_others(db, monkeypatch):
    w = await sent_round(db, monkeypatch)
    alpha_dm = w.dms.to(101)[0]
    bravo_post = channel_post(w, 102)
    # Anyone else: another player, in DMs or in the server, or a manager of another server.
    for it in (in_dm(w.bot, 555), FakeInteraction(w.bot, 555), FakeInteraction(w.bot, 102)):
        await press(alpha_dm.view, it)
        assert NOT_YOURS in refusal(it)
    it = await press(bravo_post["view"], FakeInteraction(w.bot, MANAGER, guild=FakeGuild(gid=2)))
    assert NOT_YOURS in refusal(it)
    rows = await rows_by_tag(db, w.rid)
    assert {r["status"] for r in rows.values()} == {"sent"}
    assert {r["set_at"] for r in rows.values()} == {None}

    # The owner, in their DMs: the row is set and the message shows when.
    it = await press(alpha_dm.view, in_dm(w.bot, 101))
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert alpha["status"] == "set" and alpha["set_at"] is not None
    edit = it.response.last("edit")
    text = edit["embed"].description
    assert f"**Set ✅** {ts(alpha['set_at'], 'f')}" in text and "🔒" not in text
    assert edit["embed"].title == alpha_dm.embed.title
    assert labels(edit["view"]) == ["Copy base", "Base set ✅"] and set_button(edit["view"]).disabled
    assert edit["attachments"] == []  # the base has no screenshot
    # The round panel shows it as set.
    panel = w.channel.messages[(await cwl_bases.get_round(db, w.rid))["panel_message_id"]]
    line = next(x for x in panel.edits[-1]["embed"].description.splitlines() if x.endswith(" Alpha"))
    assert "✅" in line

    # Pressed again (on another message for the same base): still set, at the first time.
    it = await press(alpha_dm.view, in_dm(w.bot, 101))
    again = (await rows_by_tag(db, w.rid))["#P1"]
    assert (again["status"], again["set_at"]) == ("set", alpha["set_at"])
    assert f"**Set ✅** {ts(alpha['set_at'], 'f')}" in it.response.last("edit")["embed"].description

    # A manager, on Bravo's post in the clan's channel.
    it = await press(bravo_post["view"], FakeInteraction(w.bot, MANAGER))
    bravo = (await rows_by_tag(db, w.rid))["#P2"]
    assert bravo["status"] == "set" and bravo["set_at"] is not None
    assert "**Set ✅**" in it.response.last("edit")["embed"].description


async def test_base_set_refused_for_a_replaced_base(db, monkeypatch):
    """A leader gave Alpha another base in place (the same row) and it was sent again: the old
    message's button refuses, the new one works. A row no longer sent (back to a draft) refuses
    too, and so does a round that was deleted."""
    w = await sent_round(db, monkeypatch)
    old = w.dms.to(101)[0]
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    (spiral,) = await add_bases(db, "Spiral")
    await cwl_bases.update_assignment(db, alpha["id"], base_id=spiral, reason="leader", status="draft")
    await rounds.send_round(w.bot, w.rid, by=7)
    new = w.dms.to(101)[-1]
    assert new.embed.title == "Spiral"
    it = await press(old.view, in_dm(w.bot, 101))
    assert REPLACED in refusal(it)
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "sent"

    await cwl_bases.update_assignment(db, alpha["id"], status="draft")
    it = await press(new.view, in_dm(w.bot, 101))
    assert REPLACED in refusal(it)
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "draft"

    await cwl_bases.update_assignment(db, alpha["id"], status="sent")
    it = await press(new.view, in_dm(w.bot, 101))
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "set"
    assert "**Set ✅**" in it.response.last("edit")["embed"].description

    await db.execute("DELETE FROM cwl_base_assignments WHERE round_id = ?", (w.rid,))
    await db.execute("DELETE FROM cwl_base_rounds WHERE id = ?", (w.rid,))
    it = await press(new.view, in_dm(w.bot, 101))
    assert "deleted" in refusal(it)


async def test_the_button_of_a_deleted_base_says_so_until_there_is_a_newer_one(db, monkeypatch):
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    old = w.dms.to(101)[0]
    await base_repo.delete_base(db, (await rows_by_tag(db, w.rid))["#P1"]["base_id"])
    deleted = "❌ That base was deleted. Ask a leader for another one."
    assert refusal(await press(old.view, in_dm(w.bot, 101))) == deleted
    (spiral,) = await add_bases(db, "Spiral")
    await press_round(await panel_view(w, w.rid), "repick", act(w.bot))  # not sent yet
    assert refusal(await press(old.view, in_dm(w.bot, 101))) == deleted
    await rounds.send_round(w.bot, w.rid, by=MANAGER)
    assert REPLACED in refusal(await press(old.view, in_dm(w.bot, 101)))


async def test_base_set_reattaches_the_screenshot(db, monkeypatch):
    w = await sent_round(db, monkeypatch)
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    await db.execute(
        "INSERT INTO base_images (base_id, filename, data) VALUES (?, 'base.png', ?)",
        (alpha["base_id"], b"png"),
    )
    it = await press(w.dms.to(101)[0].view, in_dm(w.bot, 101))
    edit = it.response.last("edit")
    (file,) = edit["attachments"]
    assert file.filename == "base.png" and edit["embed"].image.url == "attachment://base.png"


# ------------------------------------------------------------------ the library panel

SHOT = b"\x89PNG fake"
CHANNEL = 60
ALPHA, BRAVO = "#2PP", "#2QQ"  # the server's clans


class Upload:
    """A file uploaded in a form, as discord.py hands it over (the parts of ``discord.Attachment``
    the bot reads); counts its downloads."""

    def __init__(self, filename="ring.png", data=SHOT, content_type="image/png", size=None):
        self.filename, self.data, self.content_type = filename, data, content_type
        self.size = len(data) if size is None else size
        self.downloads = 0

    async def read(self):
        self.downloads += 1
        return self.data


class ServerGuild(FakeGuild):
    me = NS(id=999)


class PostChannel(FakeChannel):
    """A server channel with the bot's permissions in it; its messages take reactions."""

    def __init__(self, cid, perms=None):
        super().__init__(cid)
        self.perms = discord.Permissions.all() if perms is None else perms
        self.reactions = []

    def permissions_for(self, who):
        return self.perms

    async def send(self, content=None, **kw):
        msg = await super().send(content, **kw)

        async def add_reaction(emoji):
            self.reactions.append(emoji)

        msg.add_reaction = add_reaction
        return msg


def act(bot, user_id=MANAGER, **kw):
    """An interaction that can also answer with a form (recorded as a "modal" call)."""
    it = FakeInteraction(bot, user_id, **kw)

    async def send_modal(modal):
        it.response.calls.append(("modal", None, {"modal": modal}))

    it.response.send_modal = send_modal
    return it


async def clans(db):
    """The server tracks two clans: Alpha first, then Bravo."""
    for tag, name in ((ALPHA, "Alpha"), (BRAVO, "Bravo")):
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
        await db.add_guild_clan(1, tag)


async def open_panel(bot, clan=None):
    """``/bases panel [clan]`` run by a manager: the panel and the command's interaction."""
    it = act(bot)
    await Bases.panel.callback(Bases(bot), it, clan)
    kw = it.response.last("send")
    assert kw["ephemeral"] is True
    return kw["view"], it


def header(embed):
    """The panel's Town Hall rows by Town Hall (``TH16``)."""
    return {
        line.split(" ", 1)[0].strip("`"): line for line in embed.description.splitlines() if "`TH" in line
    }


def button(view, label):
    return next(i for i in view.children if getattr(i, "label", None) == label)


def buttons(view):
    return [i.label for i in view.children if isinstance(i, discord.ui.Button)]


async def test_add_base_through_form_stores_image_and_cc_troops(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    await clans(db)
    bot = FakeBot(db)
    panel, opened = await open_panel(bot)
    assert buttons(panel) == ["Add base", "Browse", "Post", "Settings"]
    assert isinstance(panel.children[0], discord.ui.Select)  # the clan menu, above them

    it = act(bot)
    await button(panel, "Add base").callback(it)
    kw = it.response.last("send")
    assert kw["ephemeral"] is True
    flow = kw["view"]
    assert isinstance(flow, views.AddBaseFlow)
    # Highest Town Hall first; the newest one we know when the game data doesn't know a higher one.
    assert [o.value for o in flow.th_select.options] == [str(th) for th in range(NEWEST_TOWN_HALL, 0, -1)]
    monkeypatch.setattr(views, "static_top_town_hall", lambda client: NEWEST_TOWN_HALL + 1)
    assert views.AddBaseFlow(panel).th_select.options[0].value == str(NEWEST_TOWN_HALL + 1)

    pick = act(bot)
    flow.th_select._values = ["16"]
    await flow.th_select.callback(pick)
    modal = pick.response.last("modal")["modal"]
    assert isinstance(modal, views.AddBaseModal) and len(modal.children) == 5
    assert modal.upload.required and (modal.upload.min_values, modal.upload.max_values) == (1, 1)
    # The menu is put back, so the same Town Hall can be picked again after closing the form.
    assert it.original_edits[-1]["view"] is flow

    shot = Upload()
    modal.upload._values = [shot]
    modal.base_name._value = "Ring"
    modal.link._value = f" {LINK} "
    modal.cc_troops._value = "2 Ice Golems, 2 Witches"
    modal.notes._value = "Anti-root"
    submit = act(bot)
    await modal.on_submit(submit)

    base = await base_repo.get_base_by_name(db, 1, "Ring")
    assert (base["town_hall"], base["link"], base["cc_troops"], base["notes"], base["type"]) == (
        16,
        LINK,
        "2 Ice Golems, 2 Witches",
        "Anti-root",
        "cwl",  # a CWL layout (/bases add defaults to war)
    )
    assert base["added_by"] == MANAGER
    assert await bases_cog.load_image(db, base["id"]) == ("base.png", SHOT)
    assert submit.response.last("defer") == {"ephemeral": True, "thinking": True}
    reply = submit.original_edits[-1]
    ok, card = reply["embeds"]
    assert "Added base **Ring** (TH16)" in ok.description
    assert card.title == "Ring" and card.image.url == "attachment://base.png"
    assert [f.filename for f in reply["attachments"]] == ["base.png"]
    assert "CC troops\n🏰 2 Ice Golems, 2 Witches" in text_of(card)
    assert "Used by Alpha this season\n**0×**" in text_of(card)
    assert labels(reply["view"]) == ["Copy base", "Edit", "Delete", "Post"]
    # The panel's counts include it.
    assert "`1 base`" in header(opened.original_edits[-1]["embed"])["TH16"]

    # Optional fields left empty are stored as nothing.
    modal = views.AddBaseModal(15, panel=panel)
    modal.upload._values = [Upload()]
    modal.base_name._value = "Box"
    await modal.on_submit(act(bot))
    box = await base_repo.get_base_by_name(db, 1, "Box")
    assert (box["town_hall"], box["link"], box["cc_troops"], box["notes"]) == (15, None, None, None)


async def test_slash_add_and_edit_take_cc_troops(db):
    bot = FakeBot(db)
    cog = Bases(bot)
    await Bases.add.callback(cog, act(bot), "Ring", 16, None, None, None, None, "2 Witches")
    assert (await base_repo.get_base_by_name(db, 1, "Ring"))["cc_troops"] == "2 Witches"
    await Bases.edit.callback(cog, act(bot), "Ring", None, None, None, None, None, None, "Archers")
    assert (await base_repo.get_base_by_name(db, 1, "Ring"))["cc_troops"] == "Archers"


async def test_a_new_base_can_be_posted_from_its_answer(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    here = PostChannel(CHANNEL)
    bot = FakeBot(db, [here])
    added = act(bot)
    await Bases.add.callback(Bases(bot), added, "Ring", 16)
    answer = added.followup.sent[-1][1]
    assert "Post it with `/bases post`." in answer["embed"].description  # the way for later
    with pytest.raises(checks.MissingManagerRole):
        await button(answer["view"], "Post").callback(act(bot, 7))
    press = act(bot)
    await button(answer["view"], "Post").callback(press)
    asked = press.response.last("send")
    assert asked["ephemeral"] is True and "Where should I post **Ring**?" in asked["embed"].description
    menu = asked["view"].channel_select
    assert menu.channel_types == CHANNELS_AND_THREADS and menu.placeholder == "Channel or thread"
    menu._values = [NS(id=CHANNEL)]
    where = act(bot, guild=ServerGuild())
    await asked["view"].channel_select.callback(where)
    assert [post["embed"].title for _, post in here.sent] == ["Ring"]
    assert f"Posted **Ring** in <#{CHANNEL}>" in where.original_edits[-1]["embed"].description
    await base_repo.delete_base(db, (await base_repo.get_base_by_name(db, 1, "Ring"))["id"])
    with pytest.raises(ResolveError, match="This base was deleted"):
        await button(answer["view"], "Post").callback(act(bot))


async def test_slash_add_and_edit_take_only_links_to_a_base(db):
    bot = FakeBot(db)
    cog = Bases(bot)
    army = "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0"
    with pytest.raises(ResolveError, match="in-game share link"):
        await Bases.add.callback(cog, act(bot), "Ring", 16, None, army)
    assert await base_repo.get_base_by_name(db, 1, "Ring") is None
    await Bases.add.callback(cog, act(bot), "Ring", 16, None, LINK)
    with pytest.raises(ResolveError, match="in-game share link"):
        await Bases.edit.callback(cog, act(bot), "Ring", None, None, None, "https://free-gems.example/")
    assert (await base_repo.get_base_by_name(db, 1, "Ring"))["link"] == LINK


@pytest.mark.parametrize("pasted", [f" {LINK}", f"{LINK} ", f"{LINK}\n"])
async def test_slash_add_and_edit_take_a_link_pasted_with_a_blank(db, pasted):
    bot = FakeBot(db)
    cog = Bases(bot)
    await Bases.add.callback(cog, act(bot), "Ring", 16, None, pasted)
    await Bases.add.callback(cog, act(bot), "Box", 16)
    await Bases.edit.callback(cog, act(bot), "Box", None, None, None, pasted)
    for name in ("Ring", "Box"):
        assert (await base_repo.get_base_by_name(db, 1, name))["link"] == LINK


@pytest.mark.parametrize("command", [Bases.add, Bases.edit])
def test_a_link_is_never_longer_than_a_button_can_hold(command):
    """Discord refuses an address of more than 512 characters."""
    [link] = [p for p in command.parameters if p.name == "link"]
    assert link.max_value == views.LINK_MAX == 500


async def test_add_base_rejects_wrong_type_and_too_big(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    bot = FakeBot(db)
    modal = views.AddBaseModal(16)
    modal.base_name._value = "Ring"
    for bad, error in (
        (Upload("notes.txt", b"hi", "text/plain"), "PNG, JPEG, WebP or GIF"),
        (Upload("ring.png", content_type="text/html"), "PNG, JPEG, WebP or GIF"),
        (Upload(size=MAX_IMAGE_BYTES + 1), "too big"),
    ):
        modal.upload._values = [bad]
        with pytest.raises(ResolveError, match=error):
            await modal.on_submit(act(bot))
        assert bad.downloads == 0
    modal.upload._values = [Upload()]
    modal.link._value = "copy this"
    with pytest.raises(ResolveError, match="in-game share link"):
        await modal.on_submit(act(bot))
    modal.link._value = ""
    with pytest.raises(MissingManagerRole):
        await modal.on_submit(act(bot, 555))
    assert await db.fetchone("SELECT * FROM war_bases") is None

    (ring,) = await add_bases(db, "Ring", th=15)
    modal.base_name._value = "RING"
    with pytest.raises(ResolveError, match="already exists"):
        await modal.on_submit(act(bot))
    assert [r["id"] for r in await base_repo.all_bases(db, 1)] == [ring]
    assert await db.fetchone("SELECT * FROM base_images") is None


# ------------------------------------------------------------------ a form that was refused


WRONG_LINK = "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0"
LINK_REFUSED = f"❌ {bases_cog.LINK_ERROR}"
RING_EXISTS = "❌ A base named **Ring** already exists."


def fill_in(modal, *, shot=None, **typed):
    """Fill in the form; a field that isn't named keeps what it opened with, as in Discord."""
    modal.upload._values = [shot] if shot else []
    for field in ("base_name", "link", "cc_troops", "notes"):
        item = getattr(modal, field)
        item._value = typed.get(field, item.default or "")


async def submit(modal, it):
    """Send the form as discord.py does: an error goes to the form itself."""
    try:
        await modal.on_submit(it)
    except Exception as e:
        await modal.on_error(it, e)
    return it


async def again(answer, bot):
    """Press **Fill in again** below a refusal; returns the form that opens."""
    it = act(bot)
    await button(answer.original_edits[-1]["view"], "Fill in again").callback(it)
    return it.response.last("modal")["modal"]


def shown_in(modal):
    """What the form's text fields hold when it opens, and what it says about the screenshot."""
    fields = (modal.base_name, modal.link, modal.cc_troops, modal.notes)
    about_shot = next(i.description for i in modal.children if i.component is modal.upload)
    return [f.default for f in fields], (modal.upload.required, modal.upload.min_values, about_shot)


NEW_SHOT = (True, 1, "PNG, JPEG, WebP or GIF, at most 10 MB")
KEEP_CHOSEN = (False, 0, "Leave empty to keep the one you chose")
KEEP_CURRENT = (False, 0, "Leave empty to keep the current one")


@pytest.mark.parametrize(
    ("wrong", "refused"),
    [
        ({"link": WRONG_LINK}, LINK_REFUSED),
        ({"base_name": "ring"}, "❌ A base named **ring** already exists."),
        ({"base_name": "  "}, "❌ Give the base a name."),
    ],
)
async def test_a_refused_form_opens_again_with_everything_in_it(db, monkeypatch, wrong, refused):
    leaders(monkeypatch)
    await clans(db)
    await add_bases(db, "Ring", th=15)
    bot = FakeBot(db)
    panel, _ = await open_panel(bot)
    typed = {"base_name": "Moat", "link": LINK, "cc_troops": "2 Witches", "notes": "Anti-root", **wrong}
    modal = views.AddBaseModal(16, panel=panel)
    fill_in(modal, shot=Upload(), **typed)
    answer = await submit(modal, act(bot))
    assert answer.response.last("defer") == {"ephemeral": True, "thinking": True}  # nobody else sees it
    (edit,) = answer.original_edits
    assert [e.description for e in edit["embeds"]] == [refused] and labels(edit["view"]) == ["Fill in again"]
    second = await again(answer, bot)
    assert second.title == "Add a TH16 base"
    assert shown_in(second) == (list(typed.values()), KEEP_CHOSEN)


async def test_the_second_try_adds_the_base_with_the_screenshot_of_the_first(db, monkeypatch):
    """The refusal turns into the new base's card. The file is read once, while Discord still has it."""
    leaders(monkeypatch)
    await clans(db)
    bot = FakeBot(db)
    panel, opened = await open_panel(bot)
    modal, shot = views.AddBaseModal(16, panel=panel), Upload()
    fill_in(modal, shot=shot, base_name="Ring", link=WRONG_LINK, notes="Anti-root")
    refused = await submit(modal, act(bot))
    second = await again(refused, bot)
    fill_in(second, link=LINK)
    done = await submit(second, act(bot))
    base = await base_repo.get_base_by_name(db, 1, "Ring")
    assert (base["town_hall"], base["link"], base["notes"]) == (16, LINK, "Anti-root")
    assert await bases_cog.load_image(db, base["id"]) == ("base.png", SHOT) and shot.downloads == 1
    assert done.response.last("defer") == {} and done.followup.sent == []  # in place
    (edit,) = done.original_edits
    ok, card = edit["embeds"]
    assert "Added base **Ring** (TH16)" in ok.description and card.title == "Ring"
    assert [f.filename for f in edit["attachments"]] == ["base.png"]
    assert labels(edit["view"]) == ["Copy base", "Edit", "Delete", "Post"]
    assert refused.original_edits[-1]["view"].is_finished()  # its timeout won't grey out the card
    assert "`1 base`" in header(opened.original_edits[-1]["embed"])["TH16"]


async def test_a_new_screenshot_in_the_second_try_replaces_the_first(db, monkeypatch):
    leaders(monkeypatch)
    bot = FakeBot(db)
    modal = views.AddBaseModal(16)
    fill_in(modal, shot=Upload(), base_name="Ring", link=WRONG_LINK)
    second = await again(await submit(modal, act(bot)), bot)
    fill_in(second, shot=Upload("new.webp", b"webp"), link="")
    await submit(second, act(bot))
    ring = await base_repo.get_base_by_name(db, 1, "Ring")
    assert await bases_cog.load_image(db, ring["id"]) == ("base.webp", b"webp")


class LostUpload(Upload):
    async def read(self):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "gone")


@pytest.mark.parametrize(
    ("shot", "refused"),
    [
        (Upload("ring.heic", content_type="image/heic"), "should be a PNG, JPEG, WebP or GIF"),
        (Upload(size=MAX_IMAGE_BYTES + 1), "too big"),
        (LostUpload(), "I couldn't get the screenshot from Discord. Please choose it again."),
    ],
)
async def test_only_a_wrong_file_has_to_be_chosen_again(db, monkeypatch, shot, refused):
    leaders(monkeypatch)
    bot = FakeBot(db)
    modal = views.AddBaseModal(16)
    fill_in(modal, shot=shot, base_name="Ring", link=LINK, notes="Anti-root")
    answer = await submit(modal, act(bot))
    assert refused in answer.original_edits[-1]["embeds"][0].description
    second = await again(answer, bot)
    assert shown_in(second) == (["Ring", LINK, "", "Anti-root"], NEW_SHOT)


async def test_a_form_that_is_refused_twice_keeps_everything(db, monkeypatch):
    leaders(monkeypatch)
    bot = FakeBot(db)
    await add_bases(db, "Ring")
    modal = views.AddBaseModal(16)
    fill_in(modal, shot=Upload(), base_name="Moat", link=WRONG_LINK, cc_troops="2 Witches")
    first = await submit(modal, act(bot))
    second = await again(first, bot)
    fill_in(second, base_name="Ring", link=LINK)
    answer = await submit(second, act(bot))
    (edit,) = answer.original_edits  # the same message, now with the other reason
    assert [e.description for e in edit["embeds"]] == [RING_EXISTS]
    assert first.original_edits[-1]["view"].is_finished() and not edit["view"].is_finished()
    third = await again(answer, bot)
    assert shown_in(third) == (["Ring", LINK, "2 Witches", ""], KEEP_CHOSEN)
    fill_in(third, base_name="Moat")
    await submit(third, act(bot))
    moat = await base_repo.get_base_by_name(db, 1, "Moat")
    assert await bases_cog.load_image(db, moat["id"]) == ("base.png", SHOT)


async def edit_form(db, bot, base_id):
    """**Edit** pressed on the base's card: the card's view and the form."""
    pick, _ = await browse_to(bot, (await open_panel(bot))[0], 16, base_id)
    card = pick.followup.sent[-1][1]["view"]
    it = act(bot)
    await button(card, "Edit").callback(it)
    return card, it.response.last("modal")["modal"]


async def test_a_refused_edit_can_be_filled_in_again(db, monkeypatch):
    """The refusal stands above the card, which stays as it is until the base is saved."""
    leaders(monkeypatch)
    await clans(db)
    ring, moat = await add_bases(db, "Ring", "Moat")
    await add_image(db, moat)
    bot = FakeBot(db)
    card, modal = await edit_form(db, bot, moat)
    fill_in(modal, base_name="Ring", cc_troops="2 Witches")
    answer = await submit(modal, act(bot))
    assert answer.response.last("defer") == {} and answer.followup.sent == []
    (edit,) = answer.original_edits
    assert [e.description or e.title for e in edit["embeds"][:1]] == [RING_EXISTS]
    assert edit["embeds"][1].title == "Moat" and labels(edit["view"]) == ["Fill in again", "Cancel"]
    second = await again(answer, bot)
    assert second.title == "Edit Moat"
    assert shown_in(second) == (["Ring", LINK, "2 Witches", ""], KEEP_CURRENT)
    fill_in(second, base_name="Moat II")
    done = await submit(second, act(bot))
    row = await base_repo.get_base(db, moat)
    assert (row["name"], row["cc_troops"]) == ("Moat II", "2 Witches")
    assert await bases_cog.load_image(db, moat) == ("base.png", b"png")
    (edit,) = done.original_edits
    assert [e.title for e in edit["embeds"]] == ["Moat II"]
    assert labels(edit["view"]) == ["Copy base", "Edit", "Delete", "Post"] and not edit["view"].is_finished()
    assert card.is_finished()  # its timeout would have greyed out the refusal
    assert (await base_repo.get_base(db, ring))["name"] == "Ring"


async def test_a_new_screenshot_is_kept_when_an_edit_is_refused(db, monkeypatch):
    leaders(monkeypatch)
    await clans(db)
    _, moat = await add_bases(db, "Ring", "Moat")
    await add_image(db, moat)
    bot = FakeBot(db)
    _, modal = await edit_form(db, bot, moat)
    fill_in(modal, shot=Upload("new.webp", b"webp"), base_name="Ring")
    second = await again(await submit(modal, act(bot)), bot)
    assert shown_in(second)[1] == KEEP_CHOSEN
    fill_in(second, base_name="Moat")
    await submit(second, act(bot))
    assert await bases_cog.load_image(db, moat) == ("base.webp", b"webp")


async def test_cancelling_a_refused_edit_goes_back_to_the_card(db, monkeypatch):
    leaders(monkeypatch)
    await clans(db)
    (ring,) = await add_bases(db, "Ring")
    bot = FakeBot(db)
    _, modal = await edit_form(db, bot, ring)
    fill_in(modal, base_name="Moat", link=WRONG_LINK)
    answer = await submit(modal, act(bot))
    refusal = answer.original_edits[-1]["view"]
    it = act(bot)
    await button(refusal, "Cancel").callback(it)
    (back,) = it.original_edits
    assert [e.title for e in back["embeds"]] == ["Ring"]
    assert labels(back["view"]) == ["Copy base", "Edit", "Delete", "Post"]
    assert refusal.is_finished() and (await base_repo.get_base(db, ring))["name"] == "Ring"


async def test_a_form_that_cant_be_saved_anyway_isnt_offered_again(db, monkeypatch):
    leaders(monkeypatch)
    await clans(db)
    (ring,) = await add_bases(db, "Ring")
    bot = FakeBot(db)
    _, modal = await edit_form(db, bot, ring)
    fill_in(modal, base_name="Moat")
    it = await submit(modal, act(bot, 555))  # they were a manager when they opened it
    assert it.original_edits == [] and "manager" in it.response.last("send")["embed"].description.lower()
    await base_repo.delete_base(db, ring)
    it = await submit(modal, act(bot))
    assert (
        it.original_edits == [] and "This base was deleted" in it.response.last("send")["embed"].description
    )


async def test_only_managers_can_fill_in_again(db, monkeypatch):
    leaders(monkeypatch)
    bot = FakeBot(db)
    modal = views.AddBaseModal(16)
    fill_in(modal, shot=Upload(), base_name="Ring", link=WRONG_LINK)
    answer = await submit(modal, act(bot))
    with pytest.raises(MissingManagerRole):
        await button(answer.original_edits[-1]["view"], "Fill in again").callback(act(bot, 555))


async def test_library_header_counts_fresh_per_clan(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    await clans(db)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    (box,) = await add_bases(db, "Box", th=15)
    season = cwl_season_id()
    await base_repo.record_usage(db, ring, season, 1, "#P1", ALPHA)
    await base_repo.record_usage(db, ring, season, 2, "#P2", ALPHA)
    await base_repo.record_usage(db, moat, season, 1, "#P3", BRAVO)
    await base_repo.record_usage(db, spiral, season, None, None)  # no clan: used for every clan
    await base_repo.record_usage(db, box, "2020-01", 1, "#P1", ALPHA)  # another season
    bot = FakeBot(db)

    panel, it = await open_panel(bot)  # the server's first clan
    embed = it.response.last("send")["embed"]
    assert embed.title == "Base library · Alpha"
    rows = header(embed)
    assert list(rows) == ["TH16", "TH15"]  # highest first
    assert "`3 bases`" in rows["TH16"] and "`1 fresh`" in rows["TH16"]
    assert "`1 base `" in rows["TH15"] and "`1 fresh`" in rows["TH15"]
    assert "**4** bases · **2** fresh for **Alpha**" in embed.description
    clan_select = panel.children[0]
    assert [(o.label, o.value, o.default) for o in clan_select.options] == [
        ("Alpha", ALPHA, True),
        ("Bravo", BRAVO, False),
    ]

    # Switching clans changes the fresh counts.
    pick = act(bot)
    clan_select._values = [BRAVO]
    await clan_select.callback(pick)
    edit = pick.response.last("edit")
    assert edit["view"] is panel and edit["embed"].title == "Base library · Bravo"
    assert "`1 fresh`" in header(edit["embed"])["TH16"]  # Ring
    assert [o.default for o in clan_select.options] == [False, True]

    # Opened for a clan.
    _, it = await open_panel(bot, BRAVO)
    assert it.response.last("send")["embed"].title == "Base library · Bravo"

    # Settings: that clan's CWL base settings, privately.
    press = act(bot)
    await button(panel, "Settings").callback(press)
    kw = press.response.last("send")
    assert kw["ephemeral"] is True and "Bravo" in kw["embed"].title
    assert "**off**" in kw["embed"].description

    # Only managers.
    for item in panel.children:
        with pytest.raises(MissingManagerRole):
            await item.callback(act(bot, 555))

    # No bases and no clans yet.
    await db.execute("DELETE FROM war_bases")
    await db.execute("DELETE FROM guild_clans")
    panel, it = await open_panel(bot)
    embed = it.response.last("send")["embed"]
    assert embed.title == "Base library" and "No bases yet" in embed.description
    assert buttons(panel) == ["Add base", "Browse", "Post", "Settings"]  # no clan menu
    assert not any(isinstance(i, discord.ui.Select) for i in panel.children)
    for label in ("Browse", "Post"):
        with pytest.raises(ResolveError, match="No bases yet"):
            await button(panel, label).callback(act(bot))
    with pytest.raises(ResolveError, match="/setup clan"):
        await button(panel, "Settings").callback(act(bot))


async def test_panel_fresh_count_matches_the_draft(db, monkeypatch):
    """Fresh in the panel is what the next draft can pick: war and CWL layouts the clan hasn't used
    this season, counting bases already handed out in a round whose use isn't recorded yet."""
    monkeypatch.setattr(checks, "has_permission", managers)
    season = cwl_season_id()
    w = await world(db, monkeypatch, clan=ALPHA)
    await clans(db)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    farm = await base_repo.add_base(db, 1, "Farm", 16, added_by=7, type="farming", link=LINK)
    r1 = await rounds.prepare_round(w.bot, event(1, LINEUP[:1], clan=ALPHA, season=season))
    await rounds.send_round(w.bot, r1, by=7)  # Alpha holds Ring; its use isn't recorded yet
    assert (await rows_by_tag(db, r1))["#P1"]["base_id"] == ring

    panel, it = await open_panel(w.bot)
    rows = header(it.response.last("send")["embed"])
    assert "`4 bases`" in rows["TH16"] and "`2 fresh`" in rows["TH16"]
    library = await views.load_library(db, 1, ALPHA)
    fresh = {b["id"] for b in library.bases if library.is_fresh(b)}
    assert fresh == {moat, spiral}
    bravo = await views.load_library(db, 1, BRAVO)
    assert {b["id"] for b in bravo.bases if bravo.is_fresh(b)} == {ring, moat, spiral}

    # The browser says why each base is or isn't fresh, fresh ones first.
    it = act(w.bot)
    await button(panel, "Browse").callback(it)
    browser = it.response.last("send")["view"]
    browser.th_select._values = ["16"]
    await browser.th_select.callback(act(w.bot))
    assert [(o.label, o.description) for o in browser.base_select.options] == [
        ("Moat", "Fresh for Alpha"),
        ("Spiral", "Fresh for Alpha"),
        ("Ring", "Handed out to Alpha this season"),
        ("Farm", "A farming layout: never handed out in CWL"),
    ]

    # The next draft picks exactly the bases the panel calls fresh.
    lineup = (("#P2", "Bravo", 16), ("#P3", "Charlie", 16), ("#P4", "Delta", 16))
    r2 = await rounds.prepare_round(w.bot, event(2, lineup, clan=ALPHA, season=season))
    drafted = {r["base_id"] for r in (await rows_by_tag(db, r2)).values()}
    assert drafted == fresh | {None} and farm not in drafted


CWL_OFF = (
    "🏆 **CWL bases: off** · turn them on under **Settings**, and I pick every player a base for each round"
)
CWL_ON = f"🏆 **CWL bases: on** · each round's bases come to <#{CLAN_CHANNEL}> when its preparation starts"


def about_cwl(embed):
    (line,) = [x for x in embed.description.split("\n") if "**CWL bases" in x]
    return line


async def test_the_panel_says_whether_a_clan_gets_cwl_bases(db, monkeypatch):
    w = await world(db, monkeypatch, clan=ALPHA)
    leaders(monkeypatch)
    await clans(db)
    await add_bases(db, "Ring")
    panel, it = await open_panel(w.bot)
    lines = it.response.last("send")["embed"].description.split("\n")
    assert lines[-4:-1] == ["", CWL_ON, ""] and lines[-1].startswith("-# Fresh: ")
    pick = act(w.bot)
    panel.children[0]._values = [BRAVO]
    await panel.children[0].callback(pick)
    assert about_cwl(pick.response.last("edit")["embed"]) == CWL_OFF


async def test_the_panel_says_that_another_server_hands_out_the_cwl_bases(db, monkeypatch):
    """Not which one: its leaders decide who knows."""
    w = await world(db, monkeypatch, clan=ALPHA, guild=2)
    leaders(monkeypatch)
    await clans(db)
    await add_bases(db, "Ring")
    await rounds.prepare_round(w.bot, event(1, clan=ALPHA))
    panel, _ = await open_panel(w.bot)
    assert about_cwl(panel.embed()) == "🏆 **CWL bases** for this clan are handed out in another server."


async def test_during_a_round_the_panel_leads_to_its_bases(db, monkeypatch):
    w = await world(db, monkeypatch, clan=ALPHA)
    leaders(monkeypatch)
    await clans(db)
    await add_bases(db, "Ring", "Moat", "Spiral", "Tower")
    for round_no in (1, 2):
        rid = await rounds.prepare_round(w.bot, event(round_no, clan=ALPHA))
        post = (await cwl_bases.get_round(db, rid))["panel_message_id"]
        link = f"https://discord.com/channels/1/{CLAN_CHANNEL}/{post}"
        panel, _ = await open_panel(w.bot)
        assert about_cwl(panel.embed()) == f"🏆 **CWL bases: on** · [Round {round_no}'s bases]({link})"
    # Its battle day has started: nothing can be changed any more.
    await db.execute("UPDATE cwl_base_rounds SET locks_at = ?", ((NOW - timedelta(minutes=1)).isoformat(),))
    await panel.reload()
    assert about_cwl(panel.embed()) == CWL_ON


async def test_a_deleted_round_panel_isnt_linked(db, monkeypatch):
    w = await world(db, monkeypatch, clan=ALPHA)
    leaders(monkeypatch)
    await clans(db)
    rid = await rounds.prepare_round(w.bot, event(1, clan=ALPHA))
    await db.execute("UPDATE cwl_base_rounds SET panel_message_id = NULL WHERE id = ?", (rid,))
    panel, _ = await open_panel(w.bot)
    assert about_cwl(panel.embed()) == CWL_ON


async def test_an_empty_library_says_what_it_is_for(db, monkeypatch):
    leaders(monkeypatch)
    await clans(db)
    panel, _ = await open_panel(FakeBot(db))
    first, *rest = panel.embed().description.split("\n")
    assert first.startswith("No bases yet.") and rest == ["", CWL_OFF]


async def test_the_panel_follows_the_settings_opened_from_it(db, monkeypatch):
    w = await world(db, monkeypatch, clan=ALPHA, channel=PostChannel(CLAN_CHANNEL))
    w.bot.channels[61] = PostChannel(61)
    leaders(monkeypatch)
    await clans(db)
    panel, opened = await open_panel(w.bot)
    it = act(w.bot)
    await button(panel, "Settings").callback(it)
    view = it.response.last("send")["view"]

    async def shown(control, *values):
        control._values = list(values)
        await control.callback(act(w.bot, guild=ServerGuild()))
        return about_cwl(opened.original_edits[-1]["embed"])

    assert await shown(view.channel_select, NS(id=61)) == CWL_ON.replace(f"{CLAN_CHANNEL}", "61")
    assert await shown(view.toggles["enabled"]) == CWL_OFF
    assert await shown(view.toggles["enabled"]) == CWL_ON.replace(f"{CLAN_CHANNEL}", "61")


async def browse_to(bot, panel, th, base_id, *, label="Browse"):
    """Open the browser from the panel, pick the Town Hall then the base; returns the interaction
    that picked the base and the browser."""
    it = act(bot)
    await button(panel, label).callback(it)
    browser = it.response.last("send")["view"]
    pick = act(bot)
    browser.th_select._values = [str(th)]
    await browser.th_select.callback(pick)
    pick = act(bot)
    browser.base_select._values = [str(base_id)]
    await browser.base_select.callback(pick)
    return pick, browser


async def test_browse_edit_and_delete_confirm(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    await clans(db)
    ring, moat = await add_bases(db, "Ring", "Moat")
    await add_bases(db, "Box", th=15)
    await add_image(db, ring)
    await base_repo.update_base(db, ring, cc_troops="2 Witches", notes="Old notes")
    for n in (1, 2):
        await base_repo.record_usage(db, ring, cwl_season_id(), n, f"#P{n}", ALPHA)
    bot = FakeBot(db)
    panel, opened = await open_panel(bot)

    it = act(bot)
    await button(panel, "Browse").callback(it)
    kw = it.response.last("send")
    browser = kw["view"]
    assert kw["ephemeral"] is True
    assert [(o.value, o.description) for o in browser.th_select.options] == [
        ("16", "2 bases · 1 fresh"),
        ("15", "1 base · 1 fresh"),
    ]
    pick = act(bot)
    browser.th_select._values = ["16"]
    await browser.th_select.callback(pick)
    assert pick.response.last("edit")["view"] is browser
    # Fresh bases first.
    assert [(o.label, o.description) for o in browser.base_select.options] == [
        ("Moat", "Fresh for Alpha"),
        ("Ring", "Used 2× by Alpha this season"),
    ]

    pick, browser = await browse_to(bot, panel, 16, ring)
    assert pick.response.last("edit")["view"] is browser  # put back, to pick again
    _, kw = pick.followup.sent[-1]
    assert kw["ephemeral"] is True
    (card,) = kw["embeds"]
    assert card.title == "Ring" and "Used by Alpha this season\n**2×**" in text_of(card)
    assert "2 Witches" in text_of(card) and kw["file"].filename == "base.png"
    view = kw["view"]
    assert labels(view) == ["Copy base", "Edit", "Delete", "Post"]

    # Edit: the same form, filled in; the screenshot is optional and kept when none is given.
    press = act(bot)
    await button(view, "Edit").callback(press)
    modal = press.response.last("modal")["modal"]
    assert isinstance(modal, views.AddBaseModal)
    assert not modal.upload.required and modal.upload.min_values == 0
    assert (modal.base_name.default, modal.link.default, modal.cc_troops.default, modal.notes.default) == (
        "Ring",
        LINK,
        "2 Witches",
        "Old notes",
    )
    modal.base_name._value = "Ring II"
    modal.cc_troops._value = "2 Ice Golems"
    modal.notes._value = ""  # cleared
    submit = act(bot)
    await modal.on_submit(submit)
    row = await base_repo.get_base(db, ring)
    assert (row["name"], row["town_hall"], row["link"], row["cc_troops"], row["notes"]) == (
        "Ring II",
        16,
        LINK,
        "2 Ice Golems",
        None,
    )
    assert await bases_cog.load_image(db, ring) == ("base.png", b"png")
    assert submit.response.last("defer") == {}  # the card is updated in place
    edit = submit.original_edits[-1]
    assert edit["embeds"][0].title == "Ring II" and "2 Ice Golems" in text_of(edit["embeds"][0])
    assert [f.filename for f in edit["attachments"]] == ["base.png"]
    view = edit["view"]

    # A new screenshot replaces the old one.
    press = act(bot)
    await button(view, "Edit").callback(press)
    modal = press.response.last("modal")["modal"]
    modal.upload._values = [Upload("new.webp", b"webp")]
    await modal.on_submit(act(bot))
    assert await bases_cog.load_image(db, ring) == ("base.webp", b"webp")

    # Delete asks first; Cancel puts the card back.
    press = act(bot)
    await button(view, "Delete").callback(press)
    confirm = press.response.last("edit")
    warning, shown = confirm["embeds"]
    assert "Delete **Ring II**?" in warning.description and shown.title == "Ring II"
    assert labels(confirm["view"]) == ["Delete", "Cancel"]
    assert await base_repo.get_base(db, ring) is not None
    cancel = act(bot)
    await button(confirm["view"], "Cancel").callback(cancel)
    back = cancel.response.last("edit")
    assert [e.title for e in back["embeds"]] == ["Ring II"] and back["view"] is view
    with pytest.raises(MissingManagerRole):
        await button(confirm["view"], "Delete").callback(act(bot, 555))

    yes = act(bot)
    await button(confirm["view"], "Delete").callback(yes)
    assert await base_repo.get_base(db, ring) is None
    assert await bases_cog.load_image(db, ring) is None
    done = yes.response.last("edit")
    assert "Deleted base **Ring II**" in done["embeds"][0].description
    assert done["view"] is None and done["attachments"] == []
    assert "`1 base`" in header(opened.original_edits[-1]["embed"])["TH16"]

    # The card's buttons refuse a base that's gone.
    with pytest.raises(ResolveError, match="deleted"):
        await button(view, "Edit").callback(act(bot))


def page(select):
    """The bases a menu offers now, and what its option for the other ones says."""
    names = [o.label for o in select.options if o.label != "More bases"]
    return names, next((o.description for o in select.options if o.label == "More bases"), None)


async def next_page(bot, select):
    select._values = [next(o.value for o in select.options if o.label == "More bases")]
    it = act(bot)
    await select.callback(it)
    return it


async def base_menu(db, monkeypatch, where, count):
    """A menu of ``count`` bases of a Town Hall, the first ten of them used by now: the one for a round's
    player, or the one of the panel. Returns the bot, the menu, and the ids in the order to offer them."""
    w = await world(db, monkeypatch, clan=ALPHA)
    leaders(monkeypatch)
    names = [f"Pack | {n} | box" for n in range(1, count + 1)]
    ids = dict(zip(names, await add_bases(db, *names), strict=True))
    for name in names[:10]:
        await base_repo.record_usage(db, ids[name], cwl_season_id(), 1, None, ALPHA)
    if where == "round":
        rnd = event(1, (("#P1", "Alpha", 16),), clan=ALPHA, season=cwl_season_id())
        rid = await rounds.prepare_round(w.bot, rnd)
        flow = await open_change(w, rid)
        await pick_player(flow, (await rows_by_tag(db, rid))["#P1"]["id"], w.bot)
        select = flow.base_select
    else:
        panel, _ = await open_panel(w.bot, ALPHA)
        _, browser = await browse_to(w.bot, panel, 16, ids[names[0]])
        select = browser.base_select
    return w, select, [*names[10:], *names[:10]], ids


@pytest.mark.parametrize("where", ["round", "panel"])
async def test_every_base_of_a_town_hall_can_be_picked(db, monkeypatch, where):
    w, select, names, ids = await base_menu(db, monkeypatch, where, 61)
    assert select.placeholder == "Base (61)"
    assert page(select) == (names[:24], "Shown now: 1 to 24 of 61")
    await next_page(w.bot, select)
    assert page(select) == (names[24:48], "Shown now: 25 to 48 of 61")
    turned = await next_page(w.bot, select)
    assert page(select) == (names[48:], "Shown now: 49 to 61 of 61")
    assert turned.response.last("edit")["view"] is select.view
    assert [int(o.value) for o in select.options[:-1]] == [ids[n] for n in names[48:]]
    await next_page(w.bot, select)
    assert page(select) == (names[:24], "Shown now: 1 to 24 of 61")


@pytest.mark.parametrize("where", ["round", "panel"])
async def test_a_menu_that_holds_every_base_has_one_page(db, monkeypatch, where):
    w, select, names, _ = await base_menu(db, monkeypatch, where, 25)
    assert select.placeholder == "Base" and page(select) == (names, None)


async def test_a_last_page_with_one_base_gives_its_number_once(db, monkeypatch):
    w, select, names, _ = await base_menu(db, monkeypatch, "round", 49)
    await next_page(w.bot, select)
    await next_page(w.bot, select)
    assert page(select) == (names[48:], "Shown now: 49 of 49")


async def test_a_base_from_a_later_page_is_given_to_the_player(db, monkeypatch):
    w, select, names, ids = await base_menu(db, monkeypatch, "round", 61)
    await next_page(w.bot, select)
    select._values = [str(ids[names[30]])]
    await select.callback(act(w.bot))
    (row,) = await cwl_bases.assignments(db, 1)
    assert (row["base_id"], row["reason"]) == (ids[names[30]], "leader")


async def test_the_menu_starts_at_its_first_page_for_the_next_player(db, monkeypatch):
    w, select, names, _ = await base_menu(db, monkeypatch, "round", 61)
    flow = select.view
    await next_page(w.bot, select)
    await pick_player(flow, flow.row["id"], w.bot)
    assert page(select)[1] == "Shown now: 1 to 24 of 61"


async def test_the_menu_keeps_working_when_bases_are_deleted_meanwhile(db, monkeypatch):
    w, select, names, ids = await base_menu(db, monkeypatch, "round", 61)
    await next_page(w.bot, select)
    for name in names[30:]:
        await base_repo.delete_base(db, ids[name])
    await next_page(w.bot, select)
    assert page(select) == (names[:24], "Shown now: 1 to 24 of 30")


async def test_delete_warns_who_holds_the_base_in_an_open_round(db, monkeypatch):
    """Deleting a base handed out in a round that hasn't started its battle day names the players
    who have it, who would lose it; once the round's use is recorded, nobody is named."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.add_guild_clan(1, "#C")
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    rid = await rounds.prepare_round(w.bot, event(1))
    assert {t: r["base_id"] for t, r in (await rows_by_tag(db, rid)).items()} == {"#P1": ring, "#P2": moat}
    panel, _ = await open_panel(w.bot)

    async def warning(base_id):
        pick, _ = await browse_to(w.bot, panel, 16, base_id)
        press = act(w.bot)
        await button(pick.followup.sent[-1][1]["view"], "Delete").callback(press)
        return press.response.last("edit")["embeds"][0].description

    text = await warning(ring)
    assert "Delete **Ring**?" in text
    assert "**Alpha** (round 1) has it in an open CWL round and will lose it." in text
    assert "Bravo" not in text
    assert "open CWL round" not in await warning(spiral)  # nobody has Spiral
    await rounds.record_round_usage(w.bot, war(1))  # round 1's battle day started
    assert "open CWL round" not in await warning(ring)


async def slash_delete(bot, name):
    """``/bases delete``: what it answers."""
    it = act(bot)
    await Bases.delete.callback(Bases(bot), it, name)
    return it.response.last("send")


async def test_slash_delete_asks_first_and_says_what_goes_with_the_base(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    (ring,) = await add_bases(db, "Ring")
    await add_image(db, ring)
    bot = FakeBot(db)
    asked = await slash_delete(bot, "Ring")
    question, card = asked["embeds"]
    assert question.description == (
        "⚠️ Delete **Ring**? Its usage history goes with it, and this can't be undone."
    )
    assert card.title == "Ring" and asked["file"].filename == "base.png" and asked["ephemeral"] is True
    assert labels(asked["view"]) == ["Delete", "Cancel"]
    assert await base_repo.get_base(db, ring) is not None
    yes = act(bot)
    await button(asked["view"], "Delete").callback(yes)
    assert await base_repo.get_base(db, ring) is None
    [done] = yes.response.last("edit")["embeds"]
    assert done.description == "✅ Deleted base **Ring** and its usage history."


async def test_slash_delete_can_be_cancelled(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    (ring,) = await add_bases(db, "Ring")
    bot = FakeBot(db)
    asked, no = await slash_delete(bot, "Ring"), act(bot)
    await button(asked["view"], "Cancel").callback(no)
    back = no.response.last("edit")
    assert [e.title for e in back["embeds"]] == ["Ring"]
    assert labels(back["view"]) == ["Copy base", "Edit", "Delete", "Post"]
    assert await base_repo.get_base(db, ring) is not None


async def test_slash_delete_names_who_would_lose_the_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    await rounds.prepare_round(w.bot, event(1))
    question = (await slash_delete(w.bot, "Ring"))["embeds"][0].description
    assert "**Alpha** (round 1) has it in an open CWL round and will lose it." in question


async def test_the_question_before_deleting_says_that_the_post_stays(db, monkeypatch):
    ring, _ = await add_bases(db, "Ring", "Moat")
    await base_repo.update_base(db, ring, channel_id=CHANNEL, message_id=5)
    bot = FakeBot(db)
    question = (await slash_delete(bot, "Ring"))["embeds"][0].description
    assert question.endswith(f"this can't be undone. Its post in <#{CHANNEL}> stays.")
    assert "post" not in (await slash_delete(bot, "Moat"))["embeds"][0].description


@pytest.mark.parametrize(("name", "shown"), ODD_NAMES)
async def test_the_question_before_deleting_shows_odd_names_plainly(db, monkeypatch, name, shown):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring")
    await rounds.prepare_round(w.bot, event(1, [("#P1", name, 16)]))
    question = (await slash_delete(w.bot, "Ring"))["embeds"][0].description
    assert question.endswith(f"\n**{shown}** (round 1) has it in an open CWL round and will lose it.")


@pytest.mark.parametrize("where", ["panel", "slash"])
async def test_deleting_a_base_redraws_the_round_in_which_somebody_has_it(db, monkeypatch, where):
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    await db.add_guild_clan(1, "#C")
    if where == "slash":
        asked = await slash_delete(w.bot, "Ring")
    else:
        panel, _ = await open_panel(w.bot)
        ring = (await base_repo.get_base_by_name(db, 1, "Ring"))["id"]
        pick, _ = await browse_to(w.bot, panel, 16, ring)
        it = act(w.bot)
        await button(pick.followup.sent[-1][1]["view"], "Delete").callback(it)
        asked = it.response.last("edit")
    await button(asked["view"], "Delete").callback(act(w.bot))
    text = await panel_text(w, w.rid)
    assert "2 players · 1 no base · 1 sent" in text and "`TH16` ⚠️ `—   ` Alpha" in text


async def test_deleting_a_base_leaves_the_panel_of_a_locked_round_alone(db, monkeypatch):
    """It's the record of who had which base."""
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    started = (NOW - timedelta(minutes=5)).isoformat()
    await db.execute("UPDATE cwl_base_rounds SET locks_at = ? WHERE id = ?", (started, w.rid))
    before = await panel_text(w, w.rid)
    asked = await slash_delete(w.bot, "Ring")
    await button(asked["view"], "Delete").callback(act(w.bot))
    assert await panel_text(w, w.rid) == before and "`Ring` Alpha" in before


async def test_post_from_the_panel_checks_the_channel(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    await clans(db)
    (ring,) = await add_bases(db, "Ring")
    await add_image(db, ring)
    here, locked = PostChannel(CHANNEL), PostChannel(61, discord.Permissions.none())
    bot = FakeBot(db, [here, locked])
    panel, _ = await open_panel(bot)

    # From the panel's Post button: Town Hall, base, then where.
    pick, _ = await browse_to(bot, panel, 16, ring, label="Post")
    _, kw = pick.followup.sent[-1]
    assert kw["ephemeral"] is True and "Where should I post **Ring**?" in kw["embed"].description
    picker = kw["view"]
    where = act(bot, guild=ServerGuild())
    picker.channel_select._values = [NS(id=61)]
    with pytest.raises(ResolveError, match=r"I'm missing \*\*View Channel\*\* there"):
        await picker.channel_select.callback(where)
    assert locked.sent == []

    where = act(bot, guild=ServerGuild())
    picker.channel_select._values = [NS(id=CHANNEL)]
    await picker.channel_select.callback(where)
    ((_, post),) = here.sent
    assert post["embed"].title == "Ring" and post["file"].filename == "base.png"
    assert labels(post["view"]) == ["Copy base"]
    assert here.reactions == list(bases_cog.VOTE_EMOJIS)
    row = await base_repo.get_base(db, ring)
    assert (row["channel_id"], row["message_id"]) == (CHANNEL, 5000)
    done = where.original_edits[-1]
    assert f"Posted **Ring** in <#{CHANNEL}>" in done["embed"].description and done["view"] is None

    # From a card in the browser.
    pick, _ = await browse_to(bot, panel, 16, ring)
    press = act(bot)
    await button(pick.followup.sent[-1][1]["view"], "Post").callback(press)
    assert isinstance(press.response.last("send")["view"], views.PostPicker)


async def test_an_edit_that_names_nothing_to_change_says_so(db, monkeypatch):
    leaders(monkeypatch)
    await add_bases(db, "Ring")
    it = act(FakeBot(db))
    with pytest.raises(ResolveError, match=r"^Nothing changed\. Fill in at least one option\.$"):
        await Bases.edit.callback(Bases(it.client), it, "Ring")
    assert it.followup.sent == []


def test_base_card_shows_cc_troops_and_clan_uses():
    base = {
        "town_hall": 16,
        "name": "Ring",
        "type": "war",
        "notes": "Anti-root",
        "image_url": None,
        "added_by": 9,
        "cc_troops": "2 Ice Golems",
    }
    card = render_base_card(base, discord.Color.blue(), clan_uses=("Alpha_1", 2))
    assert [(f.name, f.value) for f in card.fields] == [
        ("Used by Alpha\\_1 this season", "**2×**"),
        ("CC troops", "🏰 2 Ice Golems"),
        ("Notes", "Anti-root"),
        ("Added by", "<@9>"),
    ]
    assert "**0×**" in text_of(render_base_card(base, discord.Color.blue(), clan_uses=("Alpha", 0)))
    # Older rows have no CC troops, and outside a clan there are no clan uses.
    old = {k: v for k, v in base.items() if k != "cc_troops"}
    assert [f.name for f in render_base_card(old, discord.Color.blue()).fields] == ["Notes", "Added by"]
    assert [f.name for f in render_base_card({**base, "cc_troops": None}, discord.Color.blue()).fields] == [
        "Notes",
        "Added by",
    ]


# ------------------------------------------------------------------ the round panel's buttons

ROUND_ACTIONS = ["change", "repick", "send", "settings"]


def leaders(monkeypatch):
    """Only MANAGER is a manager, for the panels' buttons and for Base set."""
    monkeypatch.setattr(checks, "has_permission", managers)
    monkeypatch.setattr(rounds, "has_permission", managers)


def round_buttons(view):
    return {i.action: i for i in view.children if isinstance(i, views.RoundButton)}


async def press_round(view, action, it):
    """Press a round panel button the way discord.py does: rebuilt from its custom id."""
    sent = round_buttons(view)[action]
    match = views.RoundButton.__discord_ui_compiled_template__.fullmatch(sent.custom_id)
    button = await views.RoundButton.from_custom_id(it, sent.item, match)
    await button.callback(it)
    return it


async def panel_view(w, rid):
    """The round panel's view as it was last posted or edited."""
    rnd = await cwl_bases.get_round(w.bot.db, rid)
    msg = w.channel.messages[rnd["panel_message_id"]]
    return msg.edits[-1]["view"] if msg.edits else w.channel.sent[msg.id - 5000][1]["view"]


async def panel_text(w, rid):
    rnd = await cwl_bases.get_round(w.bot.db, rid)
    msg = w.channel.messages[rnd["panel_message_id"]]
    return msg.edits[-1]["embed"].description


async def open_change(w, rid):
    """Press **Change a base**: the private flow, with its player menus."""
    it = await press_round(await panel_view(w, rid), "change", act(w.bot))
    kw = it.response.last("send")
    assert kw["ephemeral"] is True and isinstance(kw["view"], views.ChangeBaseFlow)
    return kw["view"]


async def pick_player(flow, row_id, bot):
    select = next(s for s in flow.player_selects if str(row_id) in [o.value for o in s.options])
    select._values = [str(row_id)]
    it = act(bot)
    await select.callback(it)
    return it


async def change_to(w, rid, player_tag, base_id):
    """Change a player's base from the panel; returns the interaction that picked the base."""
    flow = await open_change(w, rid)
    await pick_player(flow, (await rows_by_tag(w.bot.db, rid))[player_tag]["id"], w.bot)
    flow.base_select._values = [str(base_id)]
    it = act(w.bot)
    await flow.base_select.callback(it)
    return it


def reply(it):
    """The private answer after a deferred click: the edited message's first embed, else the
    follow-up's."""
    if it.original_edits:
        return it.original_edits[-1]["embeds"][0].description
    _, kw = it.followup.sent[-1]
    assert kw["ephemeral"] is True
    return kw["embed"].description


async def test_change_base_before_send(db, monkeypatch):
    """Before the round's bases go out, a leader picks a player, then a base for their Town Hall:
    fresh ones first, then ones the clan used this season (marked), and a base a clanmate has
    this round named. The pick is saved as the leader's draft; nobody is messaged until the round
    is sent, and then the player hears it was their leader's pick."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    ring, moat = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    rows = await rows_by_tag(db, rid)
    assert (rows["#P1"]["base_id"], rows["#P2"]["base_id"]) == (ring, moat)
    tower, spiral = await add_bases(db, "Tower", "Spiral")
    await base_repo.record_usage(db, spiral, SEASON, 1, "#P9", "#C")  # used this season
    await add_bases(db, "Box", th=15)  # another Town Hall
    await base_repo.add_base(db, 1, "Farm", 16, added_by=7, type="farming")  # never handed out in CWL

    flow = await open_change(w, rid)
    (players,) = flow.player_selects  # one menu for up to 25 players
    assert [(o.label, o.value) for o in players.options] == [
        ("Alpha", str(rows["#P1"]["id"])),
        ("Bravo", str(rows["#P2"]["id"])),
    ]
    assert players.options[0].description == "TH16 · Ring · to send"
    it = await pick_player(flow, rows["#P1"]["id"], w.bot)
    assert it.response.last("edit")["view"] is flow
    assert [(o.label, o.description) for o in flow.base_select.options] == [
        ("Ring", "Fresh · current base"),
        ("Tower", "Fresh"),
        ("Moat", "Fresh · Bravo has it this round"),
        ("Spiral", "Used this season"),
    ]

    flow.base_select._values = [str(tower)]
    done = act(w.bot)
    await flow.base_select.callback(done)
    alpha = (await rows_by_tag(db, rid))["#P1"]
    assert (alpha["base_id"], alpha["status"], alpha["reason"], alpha["reused"]) == (
        tower,
        "draft",
        "leader",
        0,
    )
    assert w.dms.calls == []
    assert "**Alpha** gets **Tower**" in reply(done)
    line = next(x for x in (await panel_text(w, rid)).splitlines() if x.endswith(" Alpha"))
    assert "Tower" in line

    # The base they have already: nothing changes.
    done = await change_to(w, rid, "#P1", tower)
    assert "already has **Tower**" in reply(done)
    assert dict((await rows_by_tag(db, rid))["#P1"]) == dict(alpha)

    await rounds.send_round(w.bot, rid, by=MANAGER)
    (dm,) = w.dms.to(101)
    assert dm.embed.title == "Tower" and "Your leader picked this base for you." in dm.embed.description


async def test_change_base_after_send_resends_and_withdraws(db, monkeypatch):
    """Once the round went out, a change is sent at once in place of the old base (whose message's
    Base set button then refuses); its set and reminded marks are cleared. A new base that reaches
    nobody is kept to send again, and the leader is told."""
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    old = w.dms.to(101)[0]
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    await cwl_bases.update_assignment(db, alpha["id"], reminded_at=NOW.isoformat())
    await press(old.view, in_dm(w.bot, 101))
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "set"
    spiral, tower = await add_bases(db, "Spiral", "Tower")

    done = await change_to(w, w.rid, "#P1", spiral)
    alpha = (await rows_by_tag(db, w.rid))["#P1"]
    assert (alpha["base_id"], alpha["status"], alpha["reason"], alpha["delivered_via"]) == (
        spiral,
        "sent",
        "leader",
        "dm",
    )
    assert alpha["set_at"] is None and alpha["reminded_at"] is None and alpha["sent_at"] is not None
    assert len(w.dms.to(101)) == 2
    new = w.dms.to(101)[-1]
    assert new.embed.title == "Spiral"
    assert new.embed.description.split("\n")[2:] == [instead_of("Ring"), SET_IT]
    assert "Sent **Spiral** to **Alpha** by DM" in reply(done)
    assert done.response.last("defer") == {}  # the flow's message is updated with the result
    # The old base is withdrawn: its message's button refuses; the new one works.
    it = await press(old.view, in_dm(w.bot, 101))
    assert REPLACED in refusal(it)
    await press(new.view, in_dm(w.bot, 101))
    assert (await rows_by_tag(db, w.rid))["#P1"]["status"] == "set"

    # Bravo has closed DMs and the channel can't be reached: the new base reaches nobody.
    w.bot.channels.clear()
    done = await change_to(w, w.rid, "#P2", tower)
    bravo = (await rows_by_tag(db, w.rid))["#P2"]
    assert (bravo["base_id"], bravo["status"], bravo["reason"]) == (tower, "draft", "leader")
    assert "reached nobody" in reply(done) and "Send now" in reply(done)


def instead_of(base):
    return f"Your leader changed your base: set this one instead of **{base}**."


def last_why(w, user_id=101):
    """Why the player's newest message says that they get the base."""
    return w.dms.to(user_id)[-1].embed.description.split("\n")[2]


@pytest.mark.parametrize(("swap_every", "reason"), [(2, "kept"), (1, "paused")])
async def test_a_changed_base_replaces_the_one_from_an_earlier_round(db, monkeypatch, swap_every, reason):
    """They still have it in the game: no new one was due, or there was none (Charlie got the last)."""
    w = await sent_round(db, monkeypatch, swap_every=swap_every)
    leaders(monkeypatch)
    await add_bases(db, "Spiral")
    rid = await rounds.prepare_round(w.bot, event(2, (*LINEUP, ("#P3", "Charlie", 16))))
    await rounds.send_round(w.bot, rid, by=7)
    assert (await rows_by_tag(db, rid))["#P1"]["reason"] == reason
    tower, box = await add_bases(db, "*Tower*", "Box")
    await change_to(w, rid, "#P1", tower)
    assert last_why(w) == instead_of("Ring")
    await change_to(w, rid, "#P1", box)
    assert last_why(w) == instead_of("\\*Tower\\*")


async def test_a_change_after_a_deleted_base_says_so(db, monkeypatch):
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    await base_repo.delete_base(db, (await rows_by_tag(db, w.rid))["#P1"]["base_id"])
    (spiral,) = await add_bases(db, "Spiral")
    await change_to(w, w.rid, "#P1", spiral)
    assert last_why(w) == "Your earlier base was deleted: set this one instead."


async def test_a_first_base_picked_after_the_round_went_out_replaces_nothing(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring")
    rid = await rounds.prepare_round(w.bot, event(1, [("#P2", "Bravo", 16), ("#P1", "Alpha", 16)]))
    await rounds.send_round(w.bot, rid, by=7)
    assert w.dms.to(101) == []
    (moat,) = await add_bases(db, "Moat")
    await change_to(w, rid, "#P1", moat)
    assert last_why(w) == "Your leader picked this base for you."


async def test_a_message_marked_as_set_still_says_how_long_the_base_is_for(db, monkeypatch):
    w = await sent_round(db, monkeypatch, swap_every=0)
    assert last_why(w) == "You keep this base for the whole CWL."
    it = await press(w.dms.to(101)[0].view, in_dm(w.bot, 101))
    *_, why, when = it.response.last("edit")["embed"].description.split("\n")
    assert why == "You keep this base for the whole CWL." and when.startswith("**Set ✅**")


@pytest.mark.parametrize(("name", "shown"), ODD_NAMES)
async def test_leaders_see_odd_names_plainly(db, monkeypatch, name, shown):
    """Formatting shows in a menu as it is; a name that shows nothing gives way to the tag."""
    typed = shown.replace("\\", "").replace("\u200b", "")
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    ring, moat = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1, [("#P1", name, 16), ("#P2", "Bravo", 16)]))
    lines = w.channel.sent[0][1]["embed"].description.split("\n")
    in_panel = next(x for x in lines if "Ring" in x).replace("\\#", "#")
    assert in_panel.endswith(f" {shown}".replace("\u200b", ""))
    flow = await open_change(w, rid)
    bravo, alpha = sorted(flow.player_selects[0].options, key=lambda o: o.label != "Bravo")
    assert alpha.label == typed
    it = await pick_player(flow, int(alpha.value), w.bot)
    assert it.response.last("edit")["embed"].description.startswith(f"**{shown}** (TH16) has **Ring**.")
    await pick_player(flow, int(bravo.value), w.bot)
    assert flow.base_select.options[-1].description == f"Fresh · {typed} has it this round"
    await base_repo.delete_base(db, ring)
    it = await press_round(await panel_view(w, rid), "repick", act(w.bot))
    assert f"**{shown}**: — → Moat" in reply(it)
    it = await change_to(w, rid, "#P1", moat)
    assert reply(it) == f"✅ **{shown}** already has **Moat**: nothing changed."


async def test_repick_touches_only_drafts(db, monkeypatch):
    """Re-pick drafts again only the bases the bot picked that haven't gone out; a leader's pick,
    and bases sent, set or kept, stay as they are and count as taken."""
    lineup = (
        ("#P1", "Alpha", 16),
        ("#P2", "Bravo", 16),
        ("#P3", "Charlie", 16),
        ("#P4", "Delta", 16),
        ("#P5", "Echo", 15),
    )
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    ring, moat, spiral, box = await add_bases(db, "Ring", "Moat", "Spiral", "Box")
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    rows = await rows_by_tag(db, rid)
    drafted = {t: r["base_id"] for t, r in rows.items()}
    assert drafted == {"#P1": ring, "#P2": moat, "#P3": spiral, "#P4": box, "#P5": None}  # no TH15 base
    await change_to(w, rid, "#P2", ring)  # the leader gives Bravo Alpha's base
    await cwl_bases.update_assignment(db, rows["#P3"]["id"], status="sent", sent_at=NOW.isoformat())
    await cwl_bases.update_assignment(db, rows["#P4"]["id"], status="kept", reason="kept")
    (tower,) = await add_bases(db, "Tower")
    (pit,) = await add_bases(db, "Pit", th=15)
    before = {t: dict(r) for t, r in (await rows_by_tag(db, rid)).items()}

    it = await press_round(await panel_view(w, rid), "repick", act(w.bot))
    assert it.response.last("defer") == {"ephemeral": True, "thinking": True}
    after = await rows_by_tag(db, rid)
    # Alpha's base is Bravo's now, so Alpha gets the best fresh base nobody has: Bravo's old one.
    assert (after["#P1"]["base_id"], after["#P1"]["status"], after["#P1"]["reason"]) == (
        moat,
        "draft",
        "initial",
    )
    assert (after["#P5"]["base_id"], after["#P5"]["status"]) == (pit, "draft")
    for tag in ("#P2", "#P3", "#P4"):
        assert dict(after[tag]) == before[tag]
    text = reply(it)
    assert "**Alpha**: Ring → Moat" in text and "**Echo**: — → Pit" in text
    assert "Bravo" not in text and tower not in {r["base_id"] for r in after.values()}
    line = next(x for x in (await panel_text(w, rid)).splitlines() if x.endswith(" Echo"))
    assert "Pit" in line

    it = await press_round(await panel_view(w, rid), "repick", act(w.bot))
    assert "Nothing changed" in reply(it)
    assert {t: dict(r) for t, r in (await rows_by_tag(db, rid)).items()} == {
        t: dict(r) for t, r in after.items()
    }


async def test_repick_fills_a_swap_paused_for_lack_of_fresh_bases(db, monkeypatch):
    """Round 2's swaps found no fresh base, so they're paused (the players keep their bases) and
    the notice says to add bases and press Re-pick. A leader adds one base and presses Re-pick:
    the first paused swap gets it, to go out with the round; the other stays paused."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    ring, moat = await add_bases(db, "Ring", "Moat")
    r1 = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, r1, by=MANAGER)
    await rounds.record_round_usage(w.bot, war(1))
    rid = await rounds.prepare_round(w.bot, event(2))
    rows = await rows_by_tag(db, rid)
    assert {t: (r["status"], r["reason"], r["base_id"]) for t, r in rows.items()} == {
        "#P1": ("kept", "paused", ring),
        "#P2": ("kept", "paused", moat),
    }
    panel = (await cwl_bases.get_round(db, rid))["panel_message_id"]
    assert notices(w.channel) == [out_of("**TH16**, so 2 players keep the base they have", 2, panel)]
    panel = w.channel.sent[(await cwl_bases.get_round(db, rid))["panel_message_id"] - 5000][1]["embed"]
    line = next(x for x in panel.description.splitlines() if x.endswith(" Alpha"))
    assert "⏸️" in line and "swap paused" in panel.description  # the panel shows the paused swap

    (spiral,) = await add_bases(db, "Spiral")
    it = await press_round(await panel_view(w, rid), "repick", act(w.bot))
    after = await rows_by_tag(db, rid)
    assert (after["#P1"]["base_id"], after["#P1"]["status"], after["#P1"]["reason"]) == (
        spiral,
        "draft",
        "schedule",
    )
    assert dict(after["#P2"]) == dict(rows["#P2"])  # nothing fresh left for Bravo: still paused
    assert "**Alpha**: Ring → Spiral" in reply(it) and "Bravo" not in reply(it)
    w.dms.calls.clear()
    await rounds.send_round(w.bot, rid, by=MANAGER)
    (dm,) = w.dms.calls
    assert dm.user_id == 101 and dm.embed.title == "Spiral" and "Time to swap" in dm.embed.description


async def out_of_bases(db, monkeypatch, *newcomers):
    """Round 3 with nothing fresh left: Alpha has had their base since round 2, Bravo since round 1.
    Returns the world, the round and the leader's press on Re-pick."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await add_bases(db, "Ring", "Moat", "Spiral")
    for n in (1, 2):
        await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(n)), by=MANAGER)
    w.rid = await rounds.prepare_round(w.bot, event(3, (*LINEUP, *newcomers)))

    async def repick():
        return reply(await press_round(await panel_view(w, w.rid), "repick", act(w.bot)))

    return w, repick


async def test_repick_serves_the_player_without_a_base_first(db, monkeypatch):
    w, repick = await out_of_bases(db, monkeypatch, ("#P3", "Charlie", 16))
    (tower,) = await add_bases(db, "Tower")
    assert "**Charlie**: — → Tower" in await repick()
    rows = await rows_by_tag(db, w.rid)
    assert rows["#P3"]["base_id"] == tower
    assert (rows["#P1"]["reason"], rows["#P2"]["reason"]) == ("paused", "paused")


async def test_repick_serves_whoever_has_had_their_base_the_longest_first(db, monkeypatch):
    w, repick = await out_of_bases(db, monkeypatch)
    (tower,) = await add_bases(db, "Tower")
    await repick()
    rows = await rows_by_tag(db, w.rid)
    assert (rows["#P1"]["reason"], rows["#P2"]["base_id"]) == ("paused", tower)


async def test_repick_answers_in_the_order_of_the_lineup(db, monkeypatch):
    """Bravo is served first, but is still listed below Alpha."""
    _, repick = await out_of_bases(db, monkeypatch)
    await add_bases(db, "Tower", "Box")
    text = await repick()
    assert text.index("**Alpha**: Spiral → Box") < text.index("**Bravo**: Moat → Tower")


async def test_repick_replaces_a_base_that_was_deleted_after_it_went_out(db, monkeypatch):
    """Even one that the player has set already. They hear why there's another one."""
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    await press(w.dms.to(101)[0].view, in_dm(w.bot, 101))
    before = await rows_by_tag(db, w.rid)
    assert before["#P1"]["status"] == "set"
    await base_repo.delete_base(db, before["#P1"]["base_id"])
    (spiral,) = await add_bases(db, "Spiral")
    text = reply(await press_round(await panel_view(w, w.rid), "repick", act(w.bot)))
    assert "**Alpha**: — → Spiral\nPress **Send now** to send them." in text and "Bravo" not in text
    alpha, bravo = (await rows_by_tag(db, w.rid)).values()
    assert (alpha["base_id"], alpha["status"], alpha["set_at"]) == (spiral, "draft", None)
    assert dict(bravo) == dict(before["#P2"])
    await rounds.send_round(w.bot, w.rid, by=MANAGER)
    new = w.dms.to(101)[-1]
    assert new.embed.title == "Spiral"
    assert "Your earlier base was deleted: set this one instead." in new.embed.description


async def test_repick_serves_whoever_lost_a_deleted_base_first(db, monkeypatch):
    """Before the swaps that are paused, though Alpha has had a base in every round."""
    w, repick = await out_of_bases(db, monkeypatch)
    rows = await rows_by_tag(db, w.rid)
    await base_repo.delete_base(db, rows["#P1"]["base_id"])
    (tower,) = await add_bases(db, "Tower")
    assert "**Alpha**: — → Tower" in await repick()
    assert (await rows_by_tag(db, w.rid))["#P2"]["reason"] == "paused"


async def test_repick_without_a_base_for_a_deleted_one_changes_nothing(db, monkeypatch):
    """Alpha doesn't get the base back that this one was sent instead of."""
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    await add_bases(db, "Spiral", "Tower")
    rid = await rounds.prepare_round(w.bot, event(2))
    await rounds.send_round(w.bot, rid, by=MANAGER)
    await base_repo.delete_base(db, (await rows_by_tag(db, rid))["#P1"]["base_id"])
    before = {tag: dict(r) for tag, r in (await rows_by_tag(db, rid)).items()}
    text = reply(await press_round(await panel_view(w, rid), "repick", act(w.bot)))
    assert text == NO_BASES.format("1 player")
    assert {tag: dict(r) for tag, r in (await rows_by_tag(db, rid)).items()} == before


async def test_repick_replaces_a_leaders_pick_that_was_deleted(db, monkeypatch):
    """The panel says to press Re-pick for players without a base."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    ring, _, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    rid = await rounds.prepare_round(w.bot, event(1))
    await change_to(w, rid, "#P1", spiral)
    await base_repo.delete_base(db, spiral)
    text = reply(await press_round(await panel_view(w, rid), "repick", act(w.bot)))
    assert "**Alpha**: — → Ring" in text
    await rounds.send_round(w.bot, rid, by=MANAGER)
    [dm] = w.dms.to(101)
    assert dm.embed.title == "Ring" and "leader" not in dm.embed.description


async def test_send_now_names_whoever_has_no_base_though_there_is_one(db, monkeypatch):
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    await base_repo.delete_base(db, (await rows_by_tag(db, w.rid))["#P1"]["base_id"])
    await add_bases(db, "Spiral")
    it = await press_round(await panel_view(w, w.rid), "send", act(w.bot))
    assert reply(it) == "❌ No base: Alpha. Give them one with **Re-pick** or **Change a base**."


@pytest.mark.parametrize(
    ("added", "answer"),
    [
        (1, "There's a base for 1 of the 5 players without one: press **Re-pick**, or add more with"),
        (3, "There are bases for 3 of the 5 players without one: press **Re-pick**, or add more with"),
        (9, "There are bases for all 5 players without one: press **Re-pick**."),
    ],
)
async def test_send_now_says_how_many_can_get_a_base_by_now(db, monkeypatch, added, answer):
    """There was none for the round; a leader added some since. Re-pick does what the answer says."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    names = ("Alpha", "Bravo", "Charlie", "Delta", "Echo")
    lineup = [(f"#P{n}", name, 16) for n, name in enumerate(names, 1)]
    rid = await rounds.prepare_round(w.bot, event(1, lineup))
    await add_bases(db, *(f"Base {n}" for n in range(added)))
    text = reply(await press_round(await panel_view(w, rid), "send", act(w.bot)))
    assert text.startswith(f"❌ {answer}") and "\n" not in text
    await press_round(await panel_view(w, rid), "repick", act(w.bot))
    got = [r["base_id"] for r in (await rows_by_tag(db, rid)).values() if r["base_id"] is not None]
    assert len(got) == min(added, 5)


async def test_send_button_requires_manager(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    registered = []
    w.bot.add_dynamic_items = lambda *items: registered.extend(items)
    cog = cwl_cog.CwlBases(w.bot)
    cog.tick_loop = NS(start=lambda: None)  # no background loop in a test
    await cog.cog_load()
    assert views.RoundButton in registered  # the panel's buttons work after a restart
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    view = await panel_view(w, rid)
    assert labels(view) == ["Change a base", "Re-pick", "Send now", "Settings"]
    assert [b.custom_id for b in round_buttons(view).values()] == [
        f"cwlbase:round:{rid}:{a}" for a in ROUND_ACTIONS
    ]

    for action in ROUND_ACTIONS:  # not a manager
        it = await press_round(view, action, act(w.bot, 555))
        assert "Manage Server" in refusal(it)
    it = await press_round(view, "send", act(w.bot, guild=FakeGuild(gid=2)))  # a manager elsewhere
    assert "another server" in refusal(it)
    assert w.dms.calls == []
    assert {r["status"] for r in (await rows_by_tag(db, rid)).values()} == {"draft"}

    it = await press_round(view, "send", act(w.bot))
    assert it.response.last("defer") == {"ephemeral": True, "thinking": True}
    assert reply(it) == f"✅ Round **1** went out. Who got what is in <#{CLAN_CHANNEL}>."
    assert f"bases sent to 2 players · by <@{MANAGER}>" in summaries(w.channel)[0]
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]
    assert {r["status"] for r in (await rows_by_tag(db, rid)).values()} == {"sent"}

    it = await press_round(view, "send", act(w.bot))  # nothing left
    assert "Nothing to send" in reply(it) and len(w.dms.calls) == 2


async def test_send_after_an_earlier_send_sends_the_remaining_draft(db, monkeypatch):
    """A base that reached nobody stays a draft after the round was sent; Send sends it later."""
    w = await world(db, monkeypatch, closed={102})
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    view = await panel_view(w, rid)
    del w.bot.channels[CLAN_CHANNEL]  # Bravo's DMs are closed and the channel can't be reached
    it = await press_round(view, "send", act(w.bot))
    rows = await rows_by_tag(db, rid)
    assert (rows["#P1"]["status"], rows["#P2"]["status"]) == ("sent", "draft")
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is not None
    assert "Still to send" in reply(it) and "Bravo" in reply(it)

    w.bot.channels[CLAN_CHANNEL] = w.channel
    it = await press_round(view, "send", act(w.bot))
    bravo = (await rows_by_tag(db, rid))["#P2"]
    assert (bravo["status"], bravo["delivered_via"]) == ("sent", "channel")
    assert "went out" in reply(it) and "bases sent to 1 player" in summaries(w.channel)[-1]
    assert len(w.dms.to(101)) == 1  # Alpha isn't sent theirs again


async def test_send_now_names_whose_base_reached_nobody(db, monkeypatch):
    """Bravo's DMs are closed and the channel takes no pictures; Discord can't take Charlie's now."""
    w = await world(db, monkeypatch, closed={102}, channel=NoFilesChannel(CLAN_CHANNEL))
    leaders(monkeypatch)
    for tag, user in (("#P1", 101), ("#P2", 102), ("#P3", 103)):
        await db.link_player(tag, user)
    for base_id in await add_bases(db, "Ring", "Moat", "Spiral"):
        await add_image(db, base_id)
    dms = w.dms

    async def busy(bot, user_id, **kw):
        if user_id == 103:
            raise Undelivered([user_id])
        return await dms(bot, user_id, **kw)

    monkeypatch.setattr(rounds, "send_dm", busy)
    rid = await rounds.prepare_round(w.bot, event(1, (*LINEUP, ("#P3", "Charlie", 16))))
    it = await press_round(await panel_view(w, rid), "send", act(w.bot))
    out, still, later = reply(it).split("\n")
    assert out == f"✅ Round **1** went out. Who got what is in <#{CLAN_CHANNEL}>."
    assert "Still to send" in still and "Bravo" in still
    assert "keep trying" in later and "Charlie" in later


async def test_send_now_says_it_all_when_the_channel_has_no_summary(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    view = await panel_view(w, rid)
    w.bot.channels.clear()
    head, still = reply(await press_round(view, "send", act(w.bot))).split("\n")
    assert head == f"📨 Round **1** bases sent to 1 player · by <@{MANAGER}>"
    assert "Still to send" in still and "Bravo" in still


async def test_a_change_for_a_player_nobody_can_message_is_posted_in_the_channel(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, rid, by=MANAGER)
    (spiral,) = await add_bases(db, "Spiral")
    assert reply(await change_to(w, rid, "#P1", spiral)) == (
        "✅ **Alpha** now has **Spiral**. I can't message them, so I posted it in the clan's channel."
    )


async def test_send_now_without_any_base_leaves_the_round_to_the_auto_send(db, monkeypatch):
    """There was nothing to send, so the round hasn't gone out: bases added and picked afterwards go
    out by themselves."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await db.link_player("#P2", 102)
    rid = await rounds.prepare_round(w.bot, event(1))
    await press_round(await panel_view(w, rid), "send", act(w.bot))
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is None
    await add_bases(db, "Ring", "Moat")
    await press_round(await panel_view(w, rid), "repick", act(w.bot))
    await rounds.tick(w.bot, await due_time(db, rid))
    assert sorted(c.user_id for c in w.dms.calls) == [101, 102]
    assert (await cwl_bases.get_round(db, rid))["sent_at"] is not None


NO_BASES = "❌ There are no bases for {}. Add some with `/bases panel`, then press **Re-pick**."


@pytest.mark.parametrize("action", ["send", "repick"])
async def test_leaders_hear_that_there_are_no_bases(db, monkeypatch, action):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    rid = await rounds.prepare_round(w.bot, event(1))
    it = await press_round(await panel_view(w, rid), action, act(w.bot))
    assert reply(it) == NO_BASES.format("2 players")


async def test_send_now_after_the_round_went_out_says_who_is_left_without_a_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Ring")  # one base for two players
    rid = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, rid, by=None)
    it = await press_round(await panel_view(w, rid), "send", act(w.bot))
    assert reply(it) == NO_BASES.format("1 player")


async def test_repick_leaves_out_what_the_names_of_a_pack_have_in_common(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    ring, _ = await add_bases(db, "Oak December CWL | 1 | ring", "Oak December CWL | 2 | box")
    rid = await rounds.prepare_round(w.bot, event(1))
    await base_repo.update_base(db, ring, type="farming")  # not one for CWL any more
    await add_bases(db, "Oak December CWL | 3 | spread")
    text = reply(await press_round(await panel_view(w, rid), "repick", act(w.bot)))
    assert "**Alpha**: 1 \\| ring → 2 \\| box\n**Bravo**: 2 \\| box → 3 \\| spread" in text


async def test_repick_says_how_many_still_have_no_base(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    rid = await rounds.prepare_round(w.bot, event(1, (*LINEUP, ("#P3", "Charlie", 16))))
    text = await repicked(w, rid)
    assert "**Alpha**: — → Ring" in text
    assert "⚠️ No base for 2 players: add some with `/bases panel`, then press **Re-pick**." in text


async def test_send_now_with_nothing_left_keeps_when_the_round_went_out(db, monkeypatch):
    w = await sent_round(db, monkeypatch)
    leaders(monkeypatch)
    earlier = (NOW - timedelta(hours=1)).isoformat()
    await db.execute("UPDATE cwl_base_rounds SET sent_at = ? WHERE id = ?", (earlier, w.rid))
    await press_round(await panel_view(w, w.rid), "send", act(w.bot))
    assert (await cwl_bases.get_round(db, w.rid))["sent_at"] == earlier


async def repicked(w, rid):
    """The answer to **Re-pick** after a base was added for a round that had none."""
    await add_bases(w.bot.db, "Ring")
    return reply(await press_round(await panel_view(w, rid), "repick", act(w.bot)))


async def test_repick_says_when_the_new_picks_go_out(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    rid = await rounds.prepare_round(w.bot, event(1))
    due = await due_time(db, rid)
    assert f"They go out at {ts(due, 't')}, or now with **Send now**." in await repicked(w, rid)


async def test_repick_after_the_auto_send_time_says_that_they_go_out_now(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    rid = await rounds.prepare_round(w.bot, event(1))
    drafted = (NOW - timedelta(hours=4)).isoformat()
    await db.execute("UPDATE cwl_base_rounds SET prepared_at = ? WHERE id = ?", (drafted, rid))
    text = await repicked(w, rid)
    assert "They go out within a minute." in text and "Send now" not in text


@pytest.mark.parametrize("off", ["auto_send", "enabled"])
async def test_repick_without_auto_send_leaves_the_sending_to_leaders(db, monkeypatch, off):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    rid = await rounds.prepare_round(w.bot, event(1))
    settings = await cwl_bases.get_settings(db, 1, "#C")
    await cwl_bases.save_settings(db, 1, "#C", replace(settings, **{off: False}), by=7)
    assert "They go out when a leader presses **Send now**." in await repicked(w, rid)


async def test_repick_after_the_round_went_out_says_to_send_them(db, monkeypatch):
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    await add_bases(db, "Moat")  # one base for two players
    rid = await rounds.prepare_round(w.bot, event(1))
    await press_round(await panel_view(w, rid), "send", act(w.bot))
    assert "Press **Send now** to send them." in await repicked(w, rid)


async def test_repick_that_finds_no_new_base_promises_no_sending(db, monkeypatch):
    """The only base left for Alpha's swap was deleted: they keep theirs, so nothing goes out."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    lineup = LINEUP[:1]
    ring, moat = await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1, lineup)), by=MANAGER)
    rid = await rounds.prepare_round(w.bot, event(2, lineup))
    await base_repo.delete_base(db, moat)
    text = reply(await press_round(await panel_view(w, rid), "repick", act(w.bot)))
    assert "keeps Ring (no fresh base left)" in text and "go out" not in text


async def test_change_refused_after_lock(db, monkeypatch):
    """After the round locks (its battle day started), changing, re-picking and sending are
    refused, even from a picker opened before; the panel's buttons then grey out, except
    Settings, and send_round itself refuses whoever calls it."""
    w = await world(db, monkeypatch)
    leaders(monkeypatch)
    await db.link_player("#P1", 101)
    ring, moat, spiral = await add_bases(db, "Ring", "Moat", "Spiral")
    rid = await rounds.prepare_round(w.bot, event(1))
    view = await panel_view(w, rid)
    assert not any(b.item.disabled for b in round_buttons(view).values())
    flow = await open_change(w, rid)
    await pick_player(flow, (await rows_by_tag(db, rid))["#P1"]["id"], w.bot)
    before = {t: dict(r) for t, r in (await rows_by_tag(db, rid)).items()}

    locked_at = NOW - timedelta(minutes=1)
    await db.execute("UPDATE cwl_base_rounds SET locks_at = ? WHERE id = ?", (locked_at.isoformat(), rid))
    flow.base_select._values = [str(spiral)]
    with pytest.raises(ResolveError, match="Round 1's bases locked .*can't be changed or sent any more"):
        await flow.base_select.callback(act(w.bot))
    for action in ("change", "repick", "send"):
        it = await press_round(view, action, act(w.bot))
        assert f"Round 1's bases locked {ts(locked_at, 'R')}" in refusal(it)
    assert {t: dict(r) for t, r in (await rows_by_tag(db, rid)).items()} == before
    assert w.dms.calls == []
    disabled = {a: b.item.disabled for a, b in round_buttons(await panel_view(w, rid)).items()}
    assert disabled == {"change": True, "repick": True, "send": True, "settings": False}
    it = await press_round(await panel_view(w, rid), "settings", act(w.bot))
    assert isinstance(it.response.last("send")["view"], views.SettingsView)

    report = await rounds.send_round(w.bot, rid, by=MANAGER)
    assert report.locked and report.sent == 0 and w.dms.calls == []


async def pressable(w, rid):
    """Which of the round panel's buttons can be pressed."""
    return [a for a, b in round_buttons(await panel_view(w, rid)).items() if not b.item.disabled]


async def test_send_now_and_repick_grey_out_once_everybody_has_their_base(db, monkeypatch):
    """They come back by themselves when there is something to do again."""
    w = await world(db, monkeypatch)
    ring, _ = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    assert await pressable(w, rid) == ["change", "repick", "send", "settings"]
    await rounds.send_round(w.bot, rid, by=MANAGER)
    assert await pressable(w, rid) == ["change", "settings"]
    await base_repo.delete_base(db, ring)
    await rounds.refresh_open_panels(w.bot, [rid])
    assert await pressable(w, rid) == ["change", "repick", "send", "settings"]


async def test_send_now_and_repick_stay_while_somebody_has_no_base(db, monkeypatch):
    """They say how to get one: leaders press Re-pick after they added bases."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring")  # one for two players
    rid = await rounds.prepare_round(w.bot, event(1))
    await rounds.send_round(w.bot, rid, by=MANAGER)
    assert await pressable(w, rid) == ["change", "repick", "send", "settings"]


async def test_repick_stays_while_a_swap_is_paused(db, monkeypatch):
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat")
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1)), by=MANAGER)
    rid = await rounds.prepare_round(w.bot, event(2))  # no fresh base: both keep theirs
    assert await pressable(w, rid) == ["change", "repick", "settings"]


async def test_repick_greys_out_when_only_a_leaders_picks_wait(db, monkeypatch):
    w = await world(db, monkeypatch)
    _, moat = await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1, LINEUP[:1]))
    row = (await rows_by_tag(db, rid))["#P1"]
    await rounds.change_base(w.bot, rid, row["id"], moat)
    assert await pressable(w, rid) == ["change", "send", "settings"]


async def test_the_settings_name_a_thread_that_discord_archived(db, monkeypatch):
    """The bot no longer knows it, so the menu can only have its name from the settings themselves."""
    w = await world(db, monkeypatch, channel=PostChannel(CLAN_CHANNEL))
    leaders(monkeypatch)

    async def fetch_channel(cid):
        assert cid == THREAD and w.bot.get_channel(cid) is None
        return quiet_thread(THREAD, "CWL bases", archived=True)

    w.bot.fetch_channel = fetch_channel
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))

    async def settings():
        it = await press_round(await panel_view(w, rid), "settings", act(w.bot))
        return it.response.last("send")["view"]

    view = await settings()
    view.channel_select._values = [NS(id=THREAD)]
    await view.channel_select.callback(act(w.bot, guild=ServerGuild()))
    assert (await cwl_bases.get_settings(db, 1, "#C")).channel_id == THREAD
    assert view.channel_select.placeholder == "Thread: CWL bases"  # just picked
    view = await settings()
    assert view.channel_select.placeholder == "Thread: CWL bases"  # opened again
    # Another leader moves the posts to a channel meanwhile: the next change shows that one.
    await db.execute("UPDATE cwl_base_settings SET channel_id = ? WHERE clan_tag = '#C'", (CLAN_CHANNEL,))
    await view.toggles["reminders"].callback(act(w.bot, guild=ServerGuild()))
    assert view.channel_select.placeholder == "Channel or thread for CWL bases"
    assert [v.id for v in view.channel_select.default_values] == [CLAN_CHANNEL]


async def test_settings_save_each_toggle(db, monkeypatch):
    """The settings view: every switch and menu saves at once (by whoever changed it) and the
    private reply says what changed; a channel the bot can't post in is refused. It opens from the
    round panel and from the library panel."""
    w = await world(db, monkeypatch, channel=PostChannel(CLAN_CHANNEL))
    leaders(monkeypatch)
    other, locked = PostChannel(61), PostChannel(62, discord.Permissions.none())
    w.bot.channels.update({61: other, 62: locked})
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Keep', 'x')")
    await add_bases(db, "Ring", "Moat")
    rid = await rounds.prepare_round(w.bot, event(1))
    it = await press_round(await panel_view(w, rid), "settings", act(w.bot))
    kw = it.response.last("send")
    view = kw["view"]
    assert kw["ephemeral"] is True and isinstance(view, views.SettingsView)
    assert kw["embed"].title == "CWL base settings · Keep"
    assert [i.label for i in view.toggles.values()] == [
        "CWL bases: on",
        "Only if 3-starred: off",
        "Reminders: on",
        "Auto-send: on",
        "Reuse when out: off",
    ]
    # The page above them calls each setting the same.
    assert view.channel_select.placeholder == "Channel or thread for CWL bases"  # short enough for a phone
    assert view.channel_select.channel_types == CHANNELS_AND_THREADS
    menus = (view.delivery_select, view.swap_select)
    for label in [i.label for i in view.toggles.values()] + [m.options[0].label for m in menus]:
        assert f"{label.partition(': ')[0]}: **" in kw["embed"].description
    expected = await cwl_bases.get_settings(db, 1, "#C")

    async def change(control, value=None):
        it = act(w.bot, guild=ServerGuild())
        if value is not None:
            control._values = [value]
        await control.callback(it)
        return it

    async def saved(it, field, text):
        assert await cwl_bases.get_settings(db, 1, "#C") == expected
        edit = it.response.last("edit")
        assert edit["view"] is view and text in edit["embeds"][0].description
        assert edit["embeds"][1].title == "CWL base settings · Keep"
        by = await db.fetchval(
            "SELECT updated_by FROM cwl_base_settings WHERE guild_id = 1 AND clan_tag = '#C'"
        )
        assert by == MANAGER

    for key, label in (
        ("only_three_starred", "Only if 3-starred"),
        ("reminders", "Reminders"),
        ("auto_send", "Auto-send"),
        ("reuse_when_out", "Reuse when out"),
    ):
        was = getattr(expected, key)
        expected = replace(expected, **{key: not was})
        it = await change(view.toggles[key])
        await saved(it, key, f"{label}: **{'on' if was else 'off'}** → **{'off' if was else 'on'}**")
        assert view.toggles[key].label == f"{label}: {'off' if was else 'on'}"

    expected = replace(expected, delivery="both")
    await saved(
        await change(view.delivery_select, "both"), "delivery", "Delivery: **DM** → **DM and channel**"
    )
    expected = replace(expected, swap_every=2)
    await saved(
        await change(view.swap_select, "2"), "swap_every", "New bases: **every round** → **every 2 rounds**"
    )
    expected = replace(expected, auto_send_after_minutes=60)
    it = await change(view.delay_select, "60")
    await saved(it, "auto_send_after_minutes", "Auto-send delay: **3 hours** → **1 hour**")
    expected = replace(expected, channel_id=61)
    await saved(
        await change(view.channel_select, NS(id=61)),
        "channel_id",
        f"Channel: **<#{CLAN_CHANNEL}>** → **<#61>**",
    )
    it = await change(view.channel_select, NS(id=62))
    assert "I'm missing **View Channel** there" in it.response.last("edit")["embeds"][0].description
    assert (await cwl_bases.get_settings(db, 1, "#C")).channel_id == 61
    assert [v.id for v in view.channel_select.default_values] == [61]  # the menu shows the saved one
    w.bot.channels[THREAD] = quiet_thread(THREAD, "CWL bases")
    expected = replace(expected, channel_id=THREAD)
    it = await change(view.channel_select, NS(id=THREAD))
    await saved(it, "channel_id", f"Channel: **<#61>** → **<#{THREAD}>**")
    assert (view.channel_select.placeholder, view.channel_select.default_values) == ("Thread: CWL bases", [])
    it = await press_round(await panel_view(w, rid), "settings", act(w.bot))  # opened again
    again = it.response.last("send")
    assert again["view"].channel_select.placeholder == "Thread: CWL bases" and "⚠️" not in str(
        again["embed"].to_dict()
    )

    # The round panel shows the new delivery.
    assert "Delivery: DM and channel" in await panel_text(w, rid)

    # Turning it off, then on again (through the same checks as turning it on anywhere).
    expected = replace(expected, enabled=False)
    await saved(await change(view.toggles["enabled"]), "enabled", "CWL bases: **on** → **off**")
    expected = replace(expected, enabled=True)
    it = await change(view.toggles["enabled"])
    assert (await cwl_bases.get_settings(db, 1, "#C")).enabled and w.bot.fetched == ["#C"]
    assert it.original_edits[-1]["embeds"][0].description.startswith("✅ CWL bases are **on**. ")
    assert view.toggles["enabled"].label == "CWL bases: on"

    # Only managers.
    for item in view.children:
        with pytest.raises(MissingManagerRole):
            await item.callback(act(w.bot, 555))

    # The library panel's Settings button opens the same view.
    await db.add_guild_clan(1, "#C")
    panel, _ = await open_panel(w.bot)
    it = act(w.bot)
    await button(panel, "Settings").callback(it)
    assert isinstance(it.response.last("send")["view"], views.SettingsView)


@pytest.mark.parametrize(
    ("settings", "then"),
    [
        ({}, "**3 hours** later they go out by themselves."),
        ({"auto_send_after_minutes": 60}, "**1 hour** later they go out by themselves."),
        ({"auto_send": False}, "They go out when a leader presses **Send now**."),
    ],
)
async def test_turning_cwl_bases_on_says_what_happens_next(db, monkeypatch, settings, then):
    leaders(monkeypatch)
    await clans(db)
    ready = replace(cwl_bases.CwlBaseSettings(), channel_id=CLAN_CHANNEL, **settings)
    await cwl_bases.save_settings(db, 1, ALPHA, ready, by=7)
    bot = FakeBot(db)
    it = act(bot)
    await views.SettingsView.show(it, bot, 1, ALPHA)
    turn_on = act(bot)
    await it.response.last("send")["view"].toggles["enabled"].callback(turn_on)
    assert turn_on.original_edits[-1]["embeds"][0].description == (
        "✅ CWL bases are **on**. When a round's preparation starts, I post who gets which base in "
        f"<#{CLAN_CHANNEL}>, for you to change. {then}"
    )


async def test_settings_refuse_second_server(db, monkeypatch):
    """Another server runs the clan's bases: the settings view here offers nothing, and a view
    opened before that refuses every change, turning it on included (with enable_clan's text)."""
    w = await world(db, monkeypatch, guild=2)  # server 2 runs #C's bases
    leaders(monkeypatch)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Keep', 'x')")
    await db.add_guild_clan(1, "#C")
    mine = cwl_bases.CwlBaseSettings(channel_id=CLAN_CHANNEL)
    await cwl_bases.save_settings(db, 1, "#C", mine, by=7)  # off here, with a channel
    panel, _ = await open_panel(w.bot)
    it = act(w.bot)
    await button(panel, "Settings").callback(it)
    kw = it.response.last("send")
    assert kw["ephemeral"] is True and kw.get("view") is None
    assert kw["embed"].description == "❌ Already managed in another server."

    # Opened while server 2 had it off; then server 2 turns it on again.
    theirs = await cwl_bases.get_settings(db, 2, "#C")
    await cwl_bases.save_settings(db, 2, "#C", replace(theirs, enabled=False), by=7)
    it = act(w.bot)
    await button(panel, "Settings").callback(it)
    view = it.response.last("send")["view"]
    assert isinstance(view, views.SettingsView)
    await cwl_bases.save_settings(db, 2, "#C", theirs, by=7)

    it = act(w.bot)
    await view.toggles["enabled"].callback(it)
    edit = it.original_edits[-1]
    assert [e.description for e in edit["embeds"]] == ["❌ Already managed in another server."]
    assert edit["view"] is None
    it = act(w.bot)
    await view.toggles["reminders"].callback(it)
    assert it.response.last("edit")["embeds"][0].description == "❌ Already managed in another server."
    assert await cwl_bases.get_settings(db, 1, "#C") == mine


async def test_settings_name_who_changed_them_last(db, monkeypatch):
    """The settings show who changed them last and when (stored as UTC by SQLite), so other
    leaders see it too; a clan whose settings were never saved has no such line."""
    leaders(monkeypatch)
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#N', 'Keep', 'x')")
    await db.add_guild_clan(1, "#N")
    bot = FakeBot(db)
    panel, _ = await open_panel(bot)
    it = act(bot)
    await button(panel, "Settings").callback(it)
    kw = it.response.last("send")
    assert "Last changed" not in kw["embed"].description

    change = act(bot)
    await kw["view"].toggles["reminders"].callback(change)
    head, settings = change.response.last("edit")["embeds"]
    assert "Reminders: **on** → **off**" in head.description
    stored = await db.fetchval(
        "SELECT updated_at FROM cwl_base_settings WHERE guild_id = 1 AND clan_tag = '#N'"
    )
    when = datetime.fromisoformat(stored).replace(tzinfo=UTC)
    assert abs((datetime.now(UTC) - when).total_seconds()) < 60  # UTC, not local time
    line = f"-# Last changed by <@{MANAGER}> {ts(when, 'R')}"
    assert settings.description.endswith(line)

    # Another leader opening the settings later sees it too.
    async def two_managers(interaction, scope="bot"):
        return interaction.user.id in (MANAGER, 10)

    monkeypatch.setattr(checks, "has_permission", two_managers)
    it = act(bot, 10)
    await button(panel, "Settings").callback(it)
    assert it.response.last("send")["embed"].description.endswith(line)


async def add_cwl_war(db, clan, round_no, state, attacks=()):
    """A CWL war row for ``clan``; ``attacks`` are (attacker, defender, stars, by_opponent)."""
    wid = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, cwl_season, cwl_round, state, preparation_start) "
        "VALUES (?, 'cwl', ?, ?, ?, ?)",
        (clan, cwl_season_id(), round_no, state, f"2026-11-0{round_no}T00:00:00+00:00"),
    )
    for order, (attacker, defender, stars, opponent) in enumerate(attacks, 1):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, ?, ?, 50, 1, ?, 'x')",
            (wid, order, attacker, defender, stars, int(opponent)),
        )


async def test_usage_report_filters_clan_and_shows_stars_conceded(db, monkeypatch):
    monkeypatch.setattr(checks, "has_permission", managers)
    await clans(db)
    ring, moat, spiral, wall = await add_bases(db, "Ring", "Moat", "Spiral", "Wall")
    season = cwl_season_id()
    await base_repo.record_usage(db, ring, season, 1, "#P1", ALPHA)  # attacked twice: 2 and 3 stars
    await base_repo.record_usage(db, moat, season, 1, "#P2", ALPHA)  # war ended, never attacked
    await base_repo.record_usage(db, spiral, season, 2, "#P3", ALPHA)  # no war row for round 2: unknown
    await base_repo.record_usage(db, wall, season, None, None)  # no clan, no round: unknown
    await base_repo.record_usage(db, wall, season, 1, "#P4", BRAVO)  # the other clan's war is still on
    await add_cwl_war(
        db,
        ALPHA,
        1,
        "warEnded",
        [("#X1", "#P1", 2, True), ("#X2", "#P1", 3, True), ("#P2", "#X3", 3, False), ("#X4", "#P9", 3, True)],
    )
    await add_cwl_war(db, BRAVO, 1, "inWar")
    rows = await base_repo.usage_report(db, 1, season)
    stars = {(r["base_name"], r["clan_tag"]): (r["stars_conceded"], r["war_ended"]) for r in rows}
    assert stars == {
        ("Ring", ALPHA): (3, 1),
        ("Moat", ALPHA): (None, 1),
        ("Spiral", ALPHA): (None, 0),
        ("Wall", None): (None, 0),
        ("Wall", BRAVO): (None, 0),
    }
    assert {r["base_name"] for r in await base_repo.usage_report(db, 1, season, ALPHA)} == {
        "Ring",
        "Moat",
        "Spiral",
    }

    bot = FakeBot(db)
    await db.execute("UPDATE base_usages SET used_at = '2026-12-07 08:00:00'")
    day = f" · {ts('2026-12-07 08:00:00', 'd')}"
    [alpha] = await usage_lists(bot, clan=ALPHA)  # only Alpha's
    assert alpha.text.splitlines() == ["**Round 2**" + day, "`TH16` Spiral · " + tagged("#P3")]
    page = (await pick_round(bot, alpha, 1)).original_edits[-1]["embeds"][0].description
    assert page.splitlines() == [
        "**Round 1**" + day,
        "`TH16` Moat · " + tagged("#P2") + " · not attacked",
        "`TH16` ★★★ Ring · " + tagged("#P1"),
        "-# ★ stars against",
    ]


def tagged(tag):
    """A player without a name to show, linked to their profile."""
    return rf"[\{tag}]({player_link(tag)})"


async def usage_lists(bot, **options):
    """What ``/bases usage`` answers: the title, the text and the menu of each message."""
    it = act(bot)
    await Bases.usage.callback(Bases(bot), it, **options)
    first = it.response.last("send")
    return [
        NS(
            title=kw["embeds"][0].title,
            text="\n".join(e.description for e in kw["embeds"]),
            embeds=kw["embeds"],
            menu=next(iter(kw["view"].children), None) if kw.get("view") else None,
        )
        for kw in [first, *(kw for _, kw in it.followup.sent)]
    ]


async def pick_round(bot, shown, value, *, it=None):
    """Pick a round in the menu of a usage list the way discord.py does: rebuilt from its custom id."""
    match = views.UsageRoundSelect.__discord_ui_compiled_template__.fullmatch(shown.menu.custom_id)
    it = it or act(bot)
    menu = await views.UsageRoundSelect.from_custom_id(it, shown.menu.item, match)
    menu.item._values = [str(value)]
    await menu.callback(it)
    return it


def choices(menu):
    return [(o.label, o.description, o.default) for o in menu.item.options]


async def test_usage_is_one_list_per_clan(db, monkeypatch):
    await clans(db)
    ring, moat, wall = await add_bases(db, "Ring", "Moat", "Wall")
    season, label = cwl_season_id(), cwl_season_label(cwl_season_id())
    await base_repo.record_usage(db, moat, season, 1, "#P2", BRAVO)
    await base_repo.record_usage(db, wall, season, 1, None, None)  # marked by hand, without a clan
    await base_repo.record_usage(db, ring, season, 1, "#P1", ALPHA)
    lists = await usage_lists(FakeBot(db))
    assert [x.title for x in lists] == [
        f"Base usage · Alpha · CWL {label}",
        f"Base usage · Bravo · CWL {label}",
        f"Base usage · No clan · CWL {label}",
    ]
    assert [[n for n in ("Ring", "Moat", "Wall") if n in x.text] for x in lists] == [
        ["Ring"],
        ["Moat"],
        ["Wall"],
    ]


async def played(db, *rounds, clan=ALPHA):
    """These rounds of the clan's CWL, each with the bases "Pack | 1 | box", "Pack | 2 | box" … used."""
    await clans(db)
    for n, count in rounds:
        for base in range(1, count + 1):
            name = f"Pack December CWL | {base} | box"
            row = await base_repo.get_base_by_name(db, 1, name)
            base_id = row["id"] if row else (await add_bases(db, name))[0]
            await base_repo.record_usage(db, base_id, cwl_season_id(), n, f"#P{base}", clan)


async def test_usage_shows_the_newest_round_and_a_menu_of_the_others(db, monkeypatch):
    await played(db, (1, 12), (3, 1), (2, 2))
    bot = FakeBot(db)
    [shown] = await usage_lists(bot)
    assert shown.text.startswith("**Round 3** · <t:") and shown.text.count("TH16") == 1
    assert shown.menu.item.placeholder == "Pick a round"
    assert choices(shown.menu) == [
        ("Round 1", "12 bases", False),
        ("Round 2", "2 bases", False),
        ("Round 3", "1 base", True),
    ]
    edit = (await pick_round(bot, shown, 1)).original_edits[-1]
    heading, *rows = edit["embeds"][0].description.splitlines()
    assert heading.startswith("**Round 1** · <t:") and "<t:" not in "".join(rows)
    assert [row.split(" · ")[0] for row in rows] == [f"`TH16` {n} \\| box" for n in range(1, 13)]
    assert [o.default for o in edit["view"].children[0].item.options] == [True, False, False]


async def test_a_round_is_dated_by_the_first_base_used_in_it(db, monkeypatch):
    """A leader marked another one the day after."""
    await played(db, (1, 2))
    await db.execute("UPDATE base_usages SET used_at = '2026-12-07 08:00:00' WHERE player_tag = '#P2'")
    [shown] = await usage_lists(FakeBot(db))
    assert shown.text.startswith(f"**Round 1** · {ts('2026-12-07 08:00:00', 'd')}\n")


async def test_usage_of_one_round_needs_no_menu(db, monkeypatch):
    await played(db, (2, 3))
    [shown] = await usage_lists(FakeBot(db))
    assert shown.menu is None


async def test_another_member_gets_the_round_in_private(db, monkeypatch):
    """The list stays as whoever asked for it sees it."""
    await played(db, (1, 2), (2, 3))
    bot = FakeBot(db)
    [shown] = await usage_lists(bot)
    public = NS(flags=NS(ephemeral=False), interaction_metadata=NS(user=NS(id=MANAGER)))
    it = await pick_round(bot, shown, 1, it=act(bot, 555, message=public))
    assert it.original_edits == []
    [(_, kw)] = it.followup.sent
    assert kw["ephemeral"] is True and kw["embeds"][0].description.startswith("**Round 1**")


async def test_uses_without_a_round_have_a_page_with_their_dates(db, monkeypatch):
    await played(db, (1, 1))
    (ring,) = await add_bases(db, "Ring")
    await base_repo.record_usage(db, ring, cwl_season_id(), None, None, ALPHA)
    bot = FakeBot(db)
    [shown] = await usage_lists(bot)
    assert choices(shown.menu) == [("Round 1", "1 base", True), ("Without a round", "1 base", False)]
    text = (await pick_round(bot, shown, 0)).original_edits[-1]["embeds"][0].description
    assert text.startswith("**Without a round**\n`TH16` Ring · <t:")


async def test_a_round_whose_bases_were_deleted_shows_the_newest_one(db, monkeypatch):
    await played(db, (1, 2), (2, 1))
    bot = FakeBot(db)
    [shown] = await usage_lists(bot)
    await db.execute("DELETE FROM base_usages WHERE war_round = 1")
    edit = (await pick_round(bot, shown, 1)).original_edits[-1]
    assert edit["embeds"][0].description.startswith("**Round 2**") and edit["view"].children == []
    await db.execute("DELETE FROM war_bases")
    edit = (await pick_round(bot, shown, 1)).original_edits[-1]
    assert edit["embeds"][0].description == "No bases used yet this CWL." and edit["view"].children == []


async def test_usage_names_players_whose_names_are_odd(db, monkeypatch):
    await played(db, (1, 3))
    for tag, name in (("#P1", "\u3164"), ("#P2", "\u202ecilA"), ("#P3", "*A*")):
        await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    [shown] = await usage_lists(FakeBot(db))
    who = [line.split(" · ")[1] for line in shown.text.splitlines()[1:]]
    assert who == [tagged("#P1"), f"[cilA]({player_link('#P2')})", rf"[\*A\*]({player_link('#P3')})"]


def game_icons(monkeypatch):
    """Uploaded icons: what they are in a text counts, and that's long."""
    ids = {name: f"<:{name}:1300000000000000000>" for name in ("th16", "ui_star_new", "ui_star_none")}
    monkeypatch.setattr(EMOJIS, "_by_name", ids)


async def test_a_round_of_thirty_is_one_message(db, monkeypatch):
    """With the game's icons a row is long: the links to the profiles give way first."""
    game_icons(monkeypatch)
    await played(db, (1, 30), (2, 15))
    hits = [(f"#X{n}", f"#P{n}", 2, True) for n in range(1, 31)]
    for round_no in (1, 2):
        await add_cwl_war(db, ALPHA, round_no, "warEnded", hits)
    bot = FakeBot(db)
    [shown] = await usage_lists(bot)
    assert len(shown.embeds) == 1 and shown.text.count("OpenPlayerProfile") == 15
    embeds = (await pick_round(bot, shown, 1)).original_edits[-1]["embeds"]
    assert sum(len(e) for e in embeds) <= 6000 and all(len(e.description) <= 4096 for e in embeds)
    text = "\n".join(e.description for e in embeds)
    assert [f" {n} \\| box · \\#P{n}\n" in text for n in range(1, 31)] == [True] * 30
    assert "OpenPlayerProfile" not in text and [e.title for e in embeds[1:]] == [None]


async def test_more_uses_than_a_message_holds_are_counted(db, monkeypatch):
    """Marked by hand, without a round."""
    game_icons(monkeypatch)
    await played(db, (None, 120))
    [shown] = await usage_lists(FakeBot(db))
    rows = shown.text.count("<:th16")
    assert sum(len(e) for e in shown.embeds) <= 6000 and 60 < rows < 120
    assert shown.text.endswith(f"… {120 - rows} more")


async def base_list(bot, **options):
    """What ``/bases list`` answers: the title and the lines."""
    it = act(bot)
    await Bases.list_.callback(Bases(bot), it, **options)
    [e] = it.response.last("send")["embeds"]
    return e.title, e.description.splitlines()


async def test_an_empty_list_says_why_it_is_empty(db, monkeypatch):
    bot = FakeBot(db)
    none = ["No bases yet. Add them with `/bases panel`."]
    assert (await base_list(bot))[1] == none and (await base_list(bot, town_hall=17))[1] == none
    await add_bases(db, "Ring")
    assert (await base_list(bot, town_hall=17))[1] == ["No bases match these filters."]


async def test_the_list_has_a_heading_for_each_town_hall_and_what_was_used(db, monkeypatch):
    await clans(db)
    ring, moat, wall, spiral = await add_bases(db, "Ring", "Moat", "Wall", "Spiral")
    (box,) = await add_bases(db, "Box", th=15)
    for base_id in (ring, moat, wall, box):
        await base_repo.update_base(db, base_id, type="cwl")
    await base_repo.update_base(db, moat, link=None)
    season = cwl_season_id()
    for base_id, clan in ((ring, ALPHA), (ring, None), (spiral, ALPHA), (wall, BRAVO)):
        await base_repo.record_usage(db, base_id, season, 1, None, clan)
    bot, label = FakeBot(db), cwl_season_label(season)
    title, lines = await base_list(bot)
    assert title == f"War bases · CWL {label}"
    assert lines == [
        "**Town Hall 16 · 1 not used yet**",
        "Moat",
        "",
        "**Town Hall 16 · 3 used**",
        f"[Spiral]({LINK}) · ⚔️ War",
        f"[Wall]({LINK})",
        f"[Ring]({LINK}) · used **2×**",
        "",
        "**Town Hall 15 · 1 not used yet**",
        f"[Box]({LINK})",
    ]
    title, lines = await base_list(bot, clan=ALPHA)  # the clan's own uses, and those without a clan
    assert title == f"War bases · Alpha · CWL {label}"
    assert lines[:3] == ["**Town Hall 16 · 2 not used yet**", "Moat", f"[Wall]({LINK})"]


async def test_the_list_doesnt_tell_which_bases_are_in_the_next_round(db, monkeypatch):
    """Everybody in the server can ask for it."""
    w = await world(db, monkeypatch)
    await add_bases(db, "Ring", "Moat", "Wall")
    before = await base_list(w.bot)
    await rounds.send_round(w.bot, await rounds.prepare_round(w.bot, event(1)), by=None)
    assert await base_list(w.bot) == before


async def new_year_usage(db, monkeypatch):
    """January 1: Ring was used in December's CWL (by Alpha), Moat in November's (by Bravo). Returns what
    ``/bases usage`` answers for its options, as (title, text)."""
    monkeypatch.setattr(seasons, "utcnow", lambda: datetime(2027, 1, 1, 0, 10, tzinfo=UTC))
    await clans(db)
    ring, moat = await add_bases(db, "Ring", "Moat")
    await base_repo.record_usage(db, ring, "2026-12", 1, "#P1", ALPHA)
    await base_repo.record_usage(db, moat, "2026-11", 1, "#P1", BRAVO)

    async def usage(**options):
        it = act(FakeBot(db))
        await Bases.usage.callback(Bases(it.client), it, **options)
        [e] = it.response.last("send")["embeds"]
        return e.title, e.description

    return usage


async def test_usage_shows_the_last_cwl_with_bases_until_the_new_one_has_some(db, monkeypatch):
    usage = await new_year_usage(db, monkeypatch)
    title, text = await usage()
    assert title == "Base usage · Alpha · CWL Dec 2026"
    assert text.startswith("January's CWL has no bases yet.\n\n**Round 1**") and "Ring" in text
    title, text = await usage(clan=BRAVO)  # that clan's last one
    assert title == "Base usage · Bravo · CWL Nov 2026"
    assert text.startswith("January's CWL has no bases for **Bravo** yet.\n") and "Moat" in text
    moat = await db.fetchval("SELECT id FROM war_bases WHERE name = 'Moat'")
    await base_repo.record_usage(db, moat, "2027-01", 1, "#P1", ALPHA)
    title, text = await usage()
    assert title == "Base usage · Alpha · CWL Jan 2027" and "no bases" not in text


async def test_another_servers_bases_dont_choose_the_season_shown(db, monkeypatch):
    """Both servers have Alpha, and the other one has already used a base for it in January."""
    usage = await new_year_usage(db, monkeypatch)
    (theirs,) = await add_bases(db, "Theirs", guild=2)
    await base_repo.record_usage(db, theirs, "2027-01", 1, "#P1", ALPHA)
    for options in ({}, {"clan": ALPHA}):
        title, text = await usage(**options)
        assert title == "Base usage · Alpha · CWL Dec 2026" and "Theirs" not in text


async def test_usage_of_a_picked_season(db, monkeypatch):
    usage = await new_year_usage(db, monkeypatch)
    title, text = await usage(season="November 2026")
    assert title == "Base usage · Bravo · CWL Nov 2026" and "Moat" in text and "January" not in text
    assert await usage(season="2027-01") == ("Base usage · CWL Jan 2027", "No bases used yet this CWL.")
    assert await usage(season="2026-10") == ("Base usage · CWL Oct 2026", "No bases used in that CWL.")
    title, _ = await usage(clan=BRAVO, season="2026-10")
    assert title == "Base usage · Bravo · CWL Oct 2026"
    with pytest.raises(ResolveError, match="Season must look like"):
        await usage(season="last winter")


async def test_marking_a_base_as_used_is_answered_privately(db, monkeypatch):
    """Like everything else that changes the library: which bases a clan has used is its own business."""
    leaders(monkeypatch)
    await add_bases(db, "Ring")
    it = act(FakeBot(db))
    await Bases.use.callback(Bases(it.client), it, "Ring", 1)
    assert it.response.last("send")["ephemeral"] is True


async def test_use_records_the_clan_and_unuse_removes_only_that_clans_use(db, monkeypatch):
    """``/bases use`` records the clan given, else the player's clan when it's tracked here, else
    none as before; ``/bases unuse`` with a clan removes only that clan's latest use of the base,
    and without one the latest of any, as before."""
    monkeypatch.setattr(checks, "has_permission", managers)
    await clans(db)
    (ring,) = await add_bases(db, "Ring")
    ring_player, other_player, elsewhere = "#2YY", "#2LL", "#9QQ"  # elsewhere: a clan not in this server
    for tag, clan in ((ring_player, BRAVO), (other_player, elsewhere)):
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, 'x', ?, 'x')",
            (tag, clan),
        )
    bot = FakeBot(db)
    cog = Bases(bot)

    async def use(war_round, player, clan):
        it = act(bot)
        await Bases.use.callback(cog, it, "Ring", war_round, player, clan)
        return it.response.last("send")["embed"].description

    assert "for **Bravo**" in await use(1, ring_player, None)  # the player's clan, tracked here
    assert "for **Alpha**" in await use(1, ring_player, ALPHA)  # the clan given wins
    await use(2, other_player, None)  # the player's clan isn't tracked here: no clan
    await use(3, None, None)  # nobody named: no clan, as before
    with pytest.raises(ResolveError, match="isn't linked to this server"):
        await use(3, None, elsewhere)

    async def usages():
        rows = await db.fetchall("SELECT war_round, player_tag, clan_tag FROM base_usages ORDER BY id")
        return [tuple(r) for r in rows]

    assert await usages() == [
        (1, ring_player, BRAVO),
        (1, ring_player, ALPHA),
        (2, other_player, None),
        (3, None, None),
    ]
    # Bravo's uses this CWL, the clan-less ones included (as drafting counts them): 1, 2, 3 and 4.
    assert "**4×** this CWL" in await use(4, None, BRAVO)
    await db.execute("DELETE FROM base_usages WHERE war_round = 4")

    async def unuse(war_round, clan):
        it = act(bot)
        await Bases.unuse.callback(cog, it, "Ring", war_round, clan)
        return it.response.last("send")["embed"].description

    assert "Removed **Alpha**'s latest usage" in await unuse(1, ALPHA)
    assert await usages() == [(1, ring_player, BRAVO), (2, other_player, None), (3, None, None)]
    with pytest.raises(ResolveError, match="no recorded usage this CWL for \\*\\*Alpha\\*\\*"):
        await unuse(None, ALPHA)  # Alpha has none left; a clan-less use isn't Alpha's to remove
    assert "Removed the latest usage" in await unuse(None, None)  # any clan, as before
    assert await usages() == [(1, ring_player, BRAVO), (2, other_player, None)]
    assert await base_repo.remove_usage(db, ring, cwl_season_id(), 1, clan_tag=BRAVO)
    assert await usages() == [(2, other_player, None)]


def test_three_star_switch_and_setting_use_the_game_star(monkeypatch):
    """The "Only if 3-starred" switch and its settings line show the game's war star once it's
    uploaded; until then the switch shows a plain star a button can take."""
    star = "<:ui_war_star:1316567890123456789>"
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_war_star": star})
    assert views._Toggle("only_three_starred").emoji.id == 1316567890123456789
    text = settings_embed(cwl_bases.CwlBaseSettings(), clan_name="Alpha", color=None).description
    assert f"{star} Only if 3-starred: **off**" in text
    monkeypatch.setattr(EMOJIS, "_by_name", {})
    assert str(views._Toggle("only_three_starred").emoji) == "⭐"


def test_every_switch_has_a_settings_line_of_its_own():
    """Two on one line: a phone broke "Only if 3-starred" in the middle."""
    text = settings_embed(cwl_bases.CwlBaseSettings(), clan_name="Alpha", color=None).description
    names = [line.partition(" ")[2].partition(":")[0] for line in text.split("\n")]  # after the icon
    assert {name for name, _ in views.TOGGLES.values()} <= set(names)


def settings_lines(**settings):
    s = replace(cwl_bases.CwlBaseSettings(), **settings)
    return settings_embed(s, clan_name="Alpha", color=None).description.split("\n")


def test_settings_start_with_what_the_bot_does():
    assert settings_lines()[:3] == [
        "Before each CWL round I post who gets which base. You can change any of them before they go out.",
        "",
        "🏆 CWL bases: **off**",
    ]


@pytest.mark.parametrize(
    ("delivery", "label", "gets"),
    [
        ("dm", "DM", "round panels, and the bases of players I can't message"),
        ("channel", "channel", "round panels and everybody's base"),
        ("both", "DM and channel", "round panels and everybody's base"),
    ],
)
def test_settings_say_what_the_channel_gets(delivery, label, gets):
    lines = settings_lines(delivery=delivery, channel_id=5)
    assert lines[3:5] == [f"📨 Delivery: **{label}**", f"💬 Channel: <#5> ({gets})"]


def test_settings_say_that_no_channel_is_set():
    assert "💬 Channel: **not set** (" in settings_lines()[4]
    assert views.SettingsView._change_text("channel_id", None, 5) == "Channel: **not set** → **<#5>**"


def test_settings_say_what_reuse_when_out_does():
    text = settings_embed(cwl_bases.CwlBaseSettings(), clan_name="Alpha", color=None).description
    assert "Reuse when out: **off** · sends a used base again when no fresh one is left" in text


def test_settings_say_the_three_star_switch_needs_a_swap_schedule():
    """ "Only if 3-starred" picks who is swapped on a swap round, so with "New bases: never" it
    does nothing: the settings say so."""
    never = replace(cwl_bases.CwlBaseSettings(), swap_every=0, only_three_starred=True)
    lines = settings_embed(never, clan_name="Alpha", color=None).description.split("\n")
    (at,) = [i for i, line in enumerate(lines) if "Only if 3-starred: **on**" in line]
    assert "Only if 3-starred has no effect until a swap schedule is chosen" in lines[at + 1]
    for other in (replace(never, swap_every=1), replace(never, only_three_starred=False)):
        assert "no effect" not in settings_embed(other, clan_name="Alpha", color=None).description


async def test_settings_do_not_name_a_deleted_user(db):
    """After the person who last changed the settings used /privacy delete, nobody is named."""
    await cwl_bases.save_settings(db, 1, "#C", cwl_bases.CwlBaseSettings(), by=MANAGER)
    before = settings_embed(await cwl_bases.get_settings(db, 1, "#C"), clan_name="Alpha", color=None)
    assert f"Last changed by <@{MANAGER}>" in before.description
    await privacy.purge_user(db, MANAGER)
    after = settings_embed(await cwl_bases.get_settings(db, 1, "#C"), clan_name="Alpha", color=None)
    assert "Last changed" not in after.description and "<@0>" not in after.description
