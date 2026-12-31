"""Roster flows against a real (in-memory) database with fake Discord objects: the persistent
buttons and their pickers, slash command callbacks, confirmations, concurrency, deadlines,
moves, deletion and the post refresh loop."""

import asyncio
import csv
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import discord
import pytest
from test_autoroles import LEADER, Server

from clashhero.cogs import _roster_views as views
from clashhero.cogs import rosters as cog_mod
from clashhero.cogs._base import CHANNELS_AND_THREADS
from clashhero.cogs._log_embeds import arrow
from clashhero.repos import rosters as repo
from clashhero.services.emojis import EMOJIS
from clashhero.utils import checks
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError
from clashhero.utils.seasons import legend_day_id
from clashhero.utils.style import ICONS

FUTURE = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()
PAST = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat()


# ------------------------------------------------------------------ fakes


class FakeMember:
    def __init__(self, uid):
        self.id = uid
        self.mention = f"<@{uid}>"
        self.roles = []

    def __str__(self):
        return f"user{self.id}"

    async def add_roles(self, role, reason=None):
        self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        self.roles.remove(role)


BOT = 999


class FakeGuild:
    """A server everyone is a member of, except ``without``."""

    chunked = True  # and the bot knows them all
    unavailable = False  # as during an outage at Discord

    def __init__(self, gid=1, roles=(), without=()):
        self.id = gid
        self.roles = {rid: NS(id=rid) for rid in roles}
        self.without = set(without)
        self.members = {}
        self.me = FakeMember(BOT)

    def get_role(self, rid):
        return self.roles.get(rid)

    def get_member(self, uid):
        if uid in self.without:
            return None
        return self.members.setdefault(uid, FakeMember(uid))

    async def fetch_member(self, uid):
        if uid in self.without:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")
        return self.get_member(uid)

    def has_role(self, uid, rid):
        return any(r.id == rid for r in self.get_member(uid).roles)


class FakeMessage:
    def __init__(self, channel, mid, missing=False):
        self.channel, self.id, self.missing = channel, mid, missing
        self.edits = []
        self.deleted = False

    def _check(self):
        if self.missing or self.deleted:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "gone")

    async def edit(self, **kw):
        self._check()
        self.edits.append(kw)

    async def delete(self):
        self._check()
        self.deleted = True


class FakeChannel:
    message_type = FakeMessage

    def __init__(self, cid, closed_to=()):
        self.id = cid
        self.mention = f"<#{cid}>"
        self.messages = {}
        self.sent = []
        self.closed_to = set(closed_to)  # who can see it but not write there

    def permissions_for(self, member):
        perms = discord.Permissions.all()
        perms.send_messages = member.id not in self.closed_to
        return perms

    async def send(self, content=None, **kw):
        msg = self.message_type(self, 5000 + len(self.messages))
        self.messages[msg.id] = msg
        self.sent.append((content, kw))
        return msg

    def get_partial_message(self, mid):
        return self.messages.get(mid) or self.message_type(self, mid, missing=True)


class FakeBot:
    def __init__(self, db, channels=()):
        self.db = db
        self.channels = {c.id: c for c in channels}
        self.outsiders = set()  # who isn't in its servers
        self.coc = NS(get_player=self._get_player)
        self.cogs = {}
        self.dispatched = []

    def get_cog(self, name):
        return self.cogs.get(name)

    def dispatch(self, *event):
        self.dispatched.append(event)

    def get_guild(self, gid):
        return FakeGuild(gid, without=self.outsiders)

    def get_channel(self, cid):
        return self.channels.get(cid)

    async def fetch_channel(self, cid):
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Channel")

    async def _get_player(self, tag):
        raise coc.NotFound()


class FakeResponse:
    def __init__(self):
        self.calls = []

    def is_done(self):
        return bool(self.calls)

    async def send_message(self, content=None, **kw):
        self.calls.append(("send", content, kw))

    async def defer(self, **kw):
        self.calls.append(("defer", None, kw))

    async def edit_message(self, **kw):
        self.calls.append(("edit", kw.get("content"), kw))

    async def send_modal(self, modal):
        self.calls.append(("modal", None, {"modal": modal}))

    def last(self, kind=None):
        calls = [c for c in self.calls if kind is None or c[0] == kind]
        return calls[-1][2] if calls else None


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kw):
        self.sent.append((content, kw))
        return NS(id=1)


class FakeInteraction:
    def __init__(self, bot, user_id=7, *, guild=None, namespace=None, channel=None, message=None):
        self.client = bot
        self.user = FakeMember(user_id)
        self.guild = guild or FakeGuild()
        self.guild_id = self.guild.id
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.namespace = namespace or NS()
        self.channel = channel
        self.channel_id = channel.id if channel else 99
        self.message = message
        self.command = None
        self.original_edits = []
        self.permissions = self.app_permissions = discord.Permissions.all()  # in this channel

    async def edit_original_response(self, **kw):
        self.original_edits.append(kw)


@pytest.fixture
def still_manager(monkeypatch):
    """Whoever presses the button is (still) a roster manager."""

    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)


@pytest.fixture
def roster_managers(monkeypatch):
    """The ids of the roster managers; every press asks again."""
    ids = {7}

    async def has_permission(interaction, scope="bot"):
        return scope == "roster" and interaction.user.id in ids

    monkeypatch.setattr(checks, "has_permission", has_permission)
    return ids


@pytest.fixture
def moves(monkeypatch):
    """The posts about moved players in the server's log: [[(name, old group, new group)]]."""
    entries = []

    async def log_change(bot, guild, roster, actor, what, names, *, groups=(), was_in=(), **kw):
        if what == "moved":
            entries.append(list(zip(names, was_in, groups, strict=True)))

    monkeypatch.setattr(views, "_log_change", log_change)
    return entries


def text_of(embed: discord.Embed) -> str:
    return "\n".join([embed.description or ""] + [f"{f.name}\n{f.value}" for f in embed.fields])


async def add_player(db, tag, *, th=16, heroes=300, clan="#C", link=None, trophies=5000, name=None):
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, heroes_total, clan_tag, trophies, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'x')",
        (tag, name or tag[1:], th, heroes, clan, trophies),
    )
    if link:
        await db.link_player(tag, link)


async def make(db, name="CWL", **kw):
    return await repo.create_roster(db, 1, "#C", name, **kw)


async def group_ids(db, rid):
    return {g["name"]: g["id"] for g in await repo.list_groups(db, rid)}


def actor(uid=7):
    return FakeMember(uid)


async def press(button, it):
    await button.callback(it)
    return it


# ------------------------------------------------------------------ Sign up button (R1, R20, R21)


async def test_signup_button_offers_accounts_meeting_hero_minimum(db, monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1316567890123456789>"})
    await add_player(db, "#MAIN", th=16, heroes=400, link=7)
    await add_player(db, "#MINI", th=16, heroes=200, link=7)
    await add_player(db, "#WEAK", th=16, heroes=100, link=7)
    await add_player(db, "#LOW", th=11, heroes=50, link=7)
    rid = await make(db, min_th=14, min_heroes=200)
    it = await press(views.SignupButton(rid), FakeInteraction(FakeBot(db)))
    kw = it.response.last("send")
    assert kw["ephemeral"] is True
    form = kw["view"]
    assert [o.value for o in form.menu.options] == ["#MAIN", "#MINI"]  # R1: hero levels are checked
    option = form.menu.options[0]
    assert option.emoji.id == 1316567890123456789 and option.description == "#MAIN"  # TH icon, not "TH16"
    notes = kw["embed"].fields[0].value
    assert "**WEAK**: needs 200+ combined hero levels (has 100)." in notes
    assert "**LOW**: needs TH14+ (is TH11)." in notes
    assert form.origin is it


async def test_signup_button_refusals(db):
    rid = await make(db, min_th=14)
    bot = FakeBot(db)
    await add_player(db, "#A", th=10, link=7)
    it = await press(views.SignupButton(rid), FakeInteraction(bot))
    kw = it.response.last("send")
    assert kw["ephemeral"] and "can sign up" in kw["embed"].description and "view" not in kw
    await repo.update_roster(db, rid, closed=1)
    it = await press(views.SignupButton(rid), FakeInteraction(bot))
    assert "is closed" in it.response.last("send")["embed"].description
    # R21: the buttons only work in the roster's own server
    it = await press(views.SignupButton(rid), FakeInteraction(bot, guild=FakeGuild(gid=2)))
    assert "another server" in it.response.last("send")["embed"].description
    await repo.delete_roster(db, rid)
    it = await press(views.OptOutButton(rid), FakeInteraction(bot))
    assert "no longer exists" in it.response.last("send")["embed"].description


async def test_signup_button_after_deadline(db):
    await add_player(db, "#A", link=7)
    rid = await make(db, end_time=PAST)
    it = await press(views.SignupButton(rid), FakeInteraction(FakeBot(db)))
    assert "Signups for **CWL** closed <t:" in it.response.last("send")["embed"].description
    res = await views.signup(FakeBot(db), FakeGuild(), await repo.get_roster(db, rid), ["#A"], actor=actor())
    assert res.added == [] and "closed" in res.errors[0]  # R4
    res = await views.signup(
        FakeBot(db), FakeGuild(), await repo.get_roster(db, rid), ["#A"], actor=actor(), as_manager=True
    )
    assert res.added == [("A", "Available all 7 days")]  # managers aren't held to the deadline


async def test_signup_form_cwl_groups_and_marks_signed_accounts(db):
    await add_player(db, "#A", link=7)
    await add_player(db, "#B", link=7)
    await add_player(db, "#OTHER", link=7)
    rid = await make(db, max_accounts_per_user=2)
    other = await make(db, "Other CWL")
    g = await group_ids(db, rid)
    await repo.add_member(
        db, other, "#OTHER", user_id=7, group_id=None, name="OTHER", town_hall=16, heroes_total=1
    )
    bot = FakeBot(db)
    await views.signup(bot, FakeGuild(), await repo.get_roster(db, rid), ["#A"], actor=actor())
    assert (await repo.get_member(db, rid, "#A"))["group_id"] == g["Available all 7 days"]  # R20 default
    it = await press(views.SignupButton(rid), FakeInteraction(bot))
    kw = it.response.last("send")
    menu, *groups = kw["view"].children
    # players only see the groups they may pick (R20)
    assert [b.label for b in groups] == ["Available all 7 days", "Available to sub", "Not participating"]
    assert [o.value for o in menu.options] == ["#A", "#B"]
    assert menu.options[0].description == "#A · signed up (Available all 7 days)"  # R21
    assert menu.max_values == 2
    assert "**OTHER** is already on **Other CWL**." in kw["embed"].fields[0].value

    # choose the accounts, then a group: #A switches group, #B signs up there; the result replaces the form
    menu._values = ["#A", "#B"]
    await menu.callback(FakeInteraction(bot))
    choose = FakeInteraction(bot)
    await groups[1].callback(choose)
    result = choose.original_edits[-1]
    assert result["view"] is None
    assert "Signed up **B** for **CWL** in **Available to sub**." in result["embed"].description
    assert "Moved **A** to **Available to sub**." in result["embed"].description
    now = {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}
    assert now == {"#A": "Available to sub", "#B": "Available to sub"}


async def test_form_with_a_group_deleted_meanwhile(db):  # R14
    await add_player(db, "#A", link=7)
    rid = await make(db)
    bot = FakeBot(db)
    it = await press(views.SignupButton(rid), FakeInteraction(bot))
    sub_button = it.response.last("send")["view"].children[1]
    await repo.delete_group(db, (await group_ids(db, rid))[sub_button.label])
    choose = FakeInteraction(bot)
    await sub_button.callback(choose)
    assert "That group no longer exists" in choose.original_edits[-1]["embed"].description
    assert await repo.member_count(db, rid) == 0


async def test_ephemeral_views_answer_errors_and_grey_out_on_timeout(db):
    async def boom(interaction):
        raise RuntimeError("boom")

    view = cog_mod._Confirm("Go", boom)
    failing = FakeInteraction(FakeBot(db))
    await view.on_error(failing, RuntimeError("boom"), view.children[0])  # R14: no hang
    assert "Something went wrong" in failing.response.last("send")["embed"].description
    it = FakeInteraction(FakeBot(db))
    view.origin = it
    await view.on_timeout()  # R21
    assert all(item.disabled for item in view.children)
    assert it.original_edits[-1]["view"] is view


# ------------------------------------------------------------ re-signup never undoes a manager (R2, R15)


async def test_self_resignup_keeps_manager_placement(db, monkeypatch):
    logs = []

    async def fake_log(bot, guild, roster, who, verb, names, **groups):
        logs.append((verb, list(names)))

    monkeypatch.setattr(views, "_log_change", fake_log)
    await add_player(db, "#A", link=7)
    rid = await make(db, category="war", allow_group_selection=0)
    g = await group_ids(db, rid)
    bot, guild = FakeBot(db), FakeGuild()
    await views.signup(bot, guild, await repo.get_roster(db, rid), ["#A"], actor=actor())
    assert logs == [("joined", ["A"])]
    mgr = FakeMember(1)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(bot, guild, roster, ["#A"], actor=mgr, group_id=g["Substitute"], as_manager=True)
    assert res.moved == [("A", "Substitute")]
    again = await views.signup(bot, guild, roster, ["#A"], actor=actor())
    assert again.unchanged == [("A", "Substitute")] and not again.changed  # R15: not "updated"
    assert (await repo.get_member(db, rid, "#A"))["group_id"] == g["Substitute"]  # R2
    assert again.embed("CWL").description == "✅ Already signed up: **A** (Substitute)."
    assert logs == [("joined", ["A"]), ("moved", ["A"])]  # nothing logged for a no-op
    # even with group picking on, a player can't move out of a manager's placement
    await repo.update_roster(db, rid, allow_group_selection=1)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(bot, guild, roster, ["#A"], actor=actor(), group_id=g["Confirmed"])
    assert "by a roster manager" in res.errors[0]
    # a manager's add without a group leaves the group alone too
    res = await views.signup(bot, guild, roster, ["#A"], actor=mgr, as_manager=True)
    assert res.unchanged == [("A", "Substitute")]


async def test_players_cant_pick_manager_groups(db):
    await add_player(db, "#A", link=7)
    rid = await make(db)
    g = await group_ids(db, rid)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(FakeBot(db), FakeGuild(), roster, ["#A"], actor=actor(), group_id=g["Confirmed"])
    assert res.errors == ["Only roster managers can put players in **Confirmed**."]
    await repo.update_roster(db, rid, allow_group_selection=0)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(
        FakeBot(db), FakeGuild(), roster, ["#A"], actor=actor(), group_id=g["Available to sub"]
    )
    assert res.errors == ["This roster doesn't let players pick a group."]
    # every group managers-only: a player's own signup lands under "No group"
    for gid in g.values():
        await repo.set_group_managers_only(db, gid, True)
    res = await views.signup(FakeBot(db), FakeGuild(), roster, ["#A"], actor=actor())
    assert res.added == [("A", None)] and (await repo.get_member(db, rid, "#A"))["group_id"] is None


async def test_signup_command_group_rules(db):
    await add_player(db, "#PQL", link=7)
    rid = await make(db, allow_group_selection=0)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    with pytest.raises(ResolveError, match="doesn't let players pick a group"):
        await cog.signup_cmd.callback(cog, it, str(rid), "#PQL", "Available to sub")
    await repo.update_roster(db, rid, allow_group_selection=1)
    with pytest.raises(ResolveError, match="Only roster managers"):
        await cog.signup_cmd.callback(cog, it, str(rid), "#PQL", "confirmed")
    await cog.signup_cmd.callback(cog, it, str(rid), "#PQL", "available to sub")
    assert "Signed up **PQL**" in it.followup.sent[-1][1]["embed"].description
    assert (await repo.list_members(db, rid))[0]["group_name"] == "Available to sub"


# ------------------------------------------------------------------ concurrency (R3)


async def test_concurrent_signups_respect_limits(db):
    for i in range(6):
        await add_player(db, f"#P{i}", link=100 + i)
    bot, guild = FakeBot(db), FakeGuild()
    rid = await make(db, max_members=3)
    roster = await repo.get_roster(db, rid)
    await asyncio.gather(
        *(views.signup(bot, guild, roster, [f"#P{i}"], actor=FakeMember(100 + i)) for i in range(6))
    )
    assert await repo.member_count(db, rid) == 3

    await add_player(db, "#Z", link=55)
    a, b = await make(db, "CWL B", max_members=10), await make(db, "CWL C", max_members=10)
    ra, rb = await repo.get_roster(db, a), await repo.get_roster(db, b)
    await asyncio.gather(
        views.signup(bot, guild, ra, ["#Z"], actor=FakeMember(55)),
        views.signup(bot, guild, rb, ["#Z"], actor=FakeMember(55)),
    )
    assert [await repo.get_member(db, r, "#Z") is not None for r in (a, b)].count(True) == 1

    for t in ("#U1", "#U2", "#U3"):
        await add_player(db, t, link=77)
    d = await make(db, "CWL D", max_members=10, max_accounts_per_user=1)
    rd = await repo.get_roster(db, d)
    await asyncio.gather(
        *(views.signup(bot, guild, rd, [t], actor=FakeMember(77)) for t in ("#U1", "#U2", "#U3"))
    )
    assert await repo.count_user_accounts(db, d, 77) == 1


async def test_concurrent_refreshes_dont_race(db):
    rid = await make(db)
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    active = 0
    peak = 0
    msg = next(iter(channel.messages.values()))
    original = msg.edit

    async def slow_edit(**kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        await original(**kw)

    msg.edit = slow_edit
    await asyncio.gather(*(views.refresh_post(bot, rid) for _ in range(5)))
    assert peak == 1 and len(msg.edits) == 5  # R19: one at a time


# ------------------------------------------------------------------ opt-out (R17, R21)


async def test_opt_out_button_and_picker(db):
    await add_player(db, "#A", link=7)
    await add_player(db, "#B", link=7)
    rid = await make(db, role_id=500)
    bot, guild = FakeBot(db), FakeGuild(roles=[500])
    await views.signup(bot, guild, await repo.get_roster(db, rid), ["#A", "#B"], actor=actor())
    assert guild.has_role(7, 500)
    it = await press(views.OptOutButton(rid), FakeInteraction(bot, guild=guild))
    picker = it.response.last("send")["view"]
    select = picker.children[0]
    assert [o.value for o in select.options] == ["#A", "#B"]
    assert select.options[0].description == "#A · signed up (Available all 7 days)"
    choose = FakeInteraction(bot, guild=guild)
    select._values = ["#A"]
    await select.callback(choose)
    assert choose.original_edits[-1]["embed"].description.startswith("✅ Removed **A** from **CWL**.\n")
    assert guild.has_role(7, 500)  # still has #B on the roster
    await repo.update_roster(db, rid, closed=1)
    it = await press(views.OptOutButton(rid), FakeInteraction(bot, guild=guild))
    assert "is closed" in it.response.last("send")["embed"].description  # R21: locked lineup
    choose = FakeInteraction(bot, guild=guild)
    select._values = ["#B"]
    await select.callback(choose)  # a picker opened before it closed
    assert "is closed" in choose.original_edits[-1]["embed"].description
    assert await repo.member_count(db, rid) == 1
    await repo.update_roster(db, rid, closed=0)
    await select.callback(choose)
    assert not guild.has_role(7, 500)  # last account gone: role taken back


async def test_optout_command(db):
    await add_player(db, "#PQL", link=7)
    await add_player(db, "#YRG", link=8)
    rid = await make(db)
    bot = FakeBot(db)
    await views.signup(
        bot, FakeGuild(), await repo.get_roster(db, rid), ["#PQL", "#YRG"], actor=actor(), as_manager=True
    )
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot)
    with pytest.raises(ResolveError, match="isn't yours"):
        await cog.optout_cmd.callback(cog, it, str(rid), "#YRG")
    await repo.update_roster(db, rid, closed=1)
    with pytest.raises(views.RosterError, match="is closed"):
        await cog.optout_cmd.callback(cog, FakeInteraction(bot), str(rid), "#PQL")
    await repo.update_roster(db, rid, closed=0)
    it = FakeInteraction(bot)
    await cog.optout_cmd.callback(cog, it, str(rid), "#PQL")
    assert it.response.calls[0][0] == "defer"  # R17: role calls happen after deferring
    assert "Removed **PQL**" in it.original_edits[-1]["embed"].description


# ------------------------------------------------------------------ manage move (R9, R16)


async def test_group_autocomplete_uses_destination_roster(db):
    a = await make(db, "A", category="war")
    b = await make(db, "B", category="war")
    await repo.create_group(db, b, "Day 1-3")
    await repo.create_group(db, b, "Leaders", managers_only=True)
    it = FakeInteraction(FakeBot(db), namespace=NS(roster=str(a), to_roster=str(b)))
    names = [c.name for c in await cog_mod.group_autocomplete(it, "")]
    assert names == ["Confirmed", "Substitute", "Day 1-3", "Leaders (managers only)"]
    it = FakeInteraction(FakeBot(db), namespace=NS(roster=str(b)))
    assert [c.value for c in await cog_mod.self_group_autocomplete(it, "")] == [
        "Confirmed",
        "Substitute",
        "Day 1-3",
    ]
    assert await cog_mod.group_autocomplete(FakeInteraction(FakeBot(db)), "") == []
    other_guild = FakeInteraction(FakeBot(db), guild=FakeGuild(gid=2), namespace=NS(roster=str(a)))
    assert await cog_mod.group_autocomplete(other_guild, "") == []


async def test_move_applies_destination_rules_and_swaps_roles(db):
    await add_player(db, "#LOW", th=10, link=7)
    await add_player(db, "#OK", th=16, link=8)
    await add_player(db, "#NL", th=16)
    feeder = await make(db, "Feeder", role_id=111, allow_unlinked=1)
    main = await make(db, "Main", min_th=16, role_id=222, max_members=2)
    bot, guild = FakeBot(db), FakeGuild(roles=[111, 222])
    src = await repo.get_roster(db, feeder)
    await views.signup(bot, guild, src, ["#LOW", "#OK", "#NL"], actor=FakeMember(1), as_manager=True)
    assert guild.has_role(8, 111)
    dst = await repo.get_roster(db, main)
    g = await group_ids(db, main)
    res = await views.move_members(
        bot, guild, src, dst, ["#LOW", "#OK", "#NL", "#GONE"], actor=FakeMember(1), group_id=g["Confirmed"]
    )
    assert res.moved == ["OK"]
    assert any("needs TH16+" in e for e in res.errors)
    assert any("not linked" in e for e in res.errors)
    assert any("not on Feeder" in e for e in res.errors)
    assert (await repo.get_member(db, main, "#OK"))["group_id"] == g["Confirmed"]
    assert await repo.get_member(db, feeder, "#OK") is None
    assert guild.has_role(8, 222) and not guild.has_role(8, 111)  # roles swapped
    # same category, multi-signup off: leaving the source roster doesn't count against the move
    await add_player(db, "#X", th=16, link=9)
    await views.signup(bot, guild, src, ["#X"], actor=FakeMember(1), as_manager=True)
    res = await views.move_members(bot, guild, src, dst, ["#X"], actor=FakeMember(1), group_id=None)
    assert res.moved == ["X"]
    # destination full
    await add_player(db, "#Y", th=16, link=10)
    await views.signup(bot, guild, src, ["#Y"], actor=FakeMember(1), as_manager=True)
    res = await views.move_members(bot, guild, src, dst, ["#Y"], actor=FakeMember(1), group_id=None)
    assert res.moved == [] and "Main is full (2)" in res.errors[0]
    # within one roster: a group change; already there is reported as such
    res = await views.move_members(
        bot, guild, dst, dst, ["#X"], actor=FakeMember(1), group_id=g["Substitutes"]
    )
    assert res.moved == ["X"] and (await repo.get_member(db, main, "#X"))["group_id"] == g["Substitutes"]
    res = await views.move_members(
        bot, guild, dst, dst, ["#OK", "#X"], actor=FakeMember(1), group_id=g["Confirmed"]
    )
    assert res.moved == ["X"] and res.unchanged == ["OK"]


async def test_manage_move_command(db):
    await add_player(db, "#PQL", link=7)
    a = await make(db, "A", category="war")
    b = await make(db, "B", category="war")
    bot = FakeBot(db)
    await views.signup(
        bot, FakeGuild(), await repo.get_roster(db, a), ["#PQL"], actor=actor(), as_manager=True
    )
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot)
    await cog.manage_move.callback(cog, it, str(a), "#PQL", str(b), "Substitute")
    assert it.followup.sent[-1][1]["embed"].description == "✅ Moved **PQL** to **B** · **Substitute**."
    with pytest.raises(ResolveError, match="no group"):
        await cog.manage_move.callback(cog, FakeInteraction(bot), str(b), "#PQL", str(a), "Nope")


# ------------------------------------------------------------------ deadline, loop and posts (R4, R19, R21)


async def test_loop_closes_past_deadlines_and_refreshes_changed_posts(db):
    now = datetime.now(UTC)
    await add_player(db, "#A", link=7)
    rid = await make(db, end_time=(now + timedelta(minutes=10)).isoformat())
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    roster = await repo.get_roster(db, rid)
    await views.signup(bot, FakeGuild(), roster, ["#A"], actor=actor())
    msg, _ = await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    cog = cog_mod.Rosters(bot)
    assert await cog.refresh_posts(now) == 0  # nothing changed since it was posted
    await db.execute("UPDATE players SET town_hall = 17, name = 'A2' WHERE player_tag = '#A'")
    assert await cog.refresh_posts(now) == 1  # R19: a Town Hall upgrade / rename shows up
    assert "#A        ` A2" in msg.edits[-1]["embed"].description
    assert await cog.refresh_posts(now) == 0
    later = now + timedelta(minutes=11)
    assert await cog.close_deadlines(later) == [rid]  # R4
    assert (await repo.get_roster(db, rid))["closed"] == 1
    edit = msg.edits[-1]
    assert edit["view"].children[0].item.disabled  # Sign up greyed out
    assert "🔒 **Signups closed** <t:" in edit["embed"].description
    assert await cog.close_deadlines(later) == []


async def test_the_post_notices_the_deadline_and_the_start(db):
    now = datetime.now(UTC)
    starts = {"start_time": (now + timedelta(hours=2)).isoformat()}
    rid = await make(db, end_time=(now + timedelta(hours=1)).isoformat(), **starts)
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    msg, _ = await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    for minutes, edits, line in ((59, 0, None), (61, 1, "🔒 **Signups closed**"), (121, 1, "Started <t:")):
        assert await views.refresh_posts(bot, now + timedelta(minutes=minutes)) == edits
        assert line is None or line in msg.edits[-1]["embed"].description


async def test_stale_and_missing_posts(db):
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    rid = await make(db, start_time=old)
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    msg, _ = await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    await db.execute("UPDATE rosters SET name = 'Renamed' WHERE id = ?", (rid,))
    assert await views.refresh_posts(bot, datetime.now(UTC)) == 0  # started over a week ago: left alone
    msg.deleted = True
    assert not await views.refresh_post(bot, rid)
    assert (await repo.get_roster(db, rid))["message_id"] is None  # deleted post forgotten


async def test_repost_removes_the_old_post(db):
    rid = await make(db)
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot, channel=channel)
    await cog.post.callback(cog, it, str(rid))
    first = next(iter(channel.messages.values()))
    it = FakeInteraction(bot, channel=channel)
    await cog.post.callback(cog, it, str(rid))
    assert first.deleted  # R21: only one set of live buttons
    assert "The earlier post was removed." in it.followup.sent[-1][1]["embed"].description
    row = await repo.get_roster(db, rid)
    assert row["message_id"] != first.id and not channel.messages[row["message_id"]].deleted


async def test_refresh_button_edits_the_post(db):
    rid = await make(db)
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    msg, _ = await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    it = await press(views.RefreshButton(rid), FakeInteraction(bot, message=msg))
    assert [c[0] for c in it.response.calls] == ["defer"]  # answered first
    kw = it.original_edits[-1]
    assert kw["embed"].title == "CWL" and "-# Updated <t:" in kw["embed"].description
    assert [c.custom_id for c in kw["view"].children] == [
        f"roster:{a}:{rid}" for a in ("signup", "optout", "refresh", "edit")
    ]


async def test_refresh_button_answers_while_the_post_is_busy(db):
    """During a signup rush the post lock can be held for a while: the button still answers
    within Discord's 3 seconds, then edits the post once the lock is free."""
    rid = await make(db)
    channel = FakeChannel(77)
    bot = FakeBot(db, [channel])
    msg, _ = await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    it = FakeInteraction(bot, message=msg)
    async with views.post_lock(rid):
        task = asyncio.create_task(views.RefreshButton(rid).callback(it))
        for _ in range(100):  # up to a second (not a fixed 10 ms a garbage collection can outlast)
            if it.response.calls:
                break
            await asyncio.sleep(0.01)
        assert [c[0] for c in it.response.calls] == ["defer"] and it.original_edits == []
    await task
    assert len(it.original_edits) == 1 and "-# Updated <t:" in it.original_edits[0]["embed"].description


async def test_open_clears_a_passed_deadline(db):
    rid = await make(db, end_time=PAST, closed=1)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    await cog.open_.callback(cog, it, str(rid))
    row = await repo.get_roster(db, rid)
    assert row["closed"] == 0 and row["end_time"] is None
    assert "had passed, so it was removed" in it.followup.sent[-1][1]["embed"].description


# ------------------------------------------------------------------ settings (R13, R20, R21)


async def test_create_and_edit_validation(db, monkeypatch):
    async def fake_resolve(interaction, raw, **kw):
        return "#C"

    monkeypatch.setattr(cog_mod, "resolve_clan", fake_resolve)
    cog = cog_mod.Rosters(FakeBot(db))
    with pytest.raises(ResolveError, match="minimum Town Hall"):
        await cog.create.callback(cog, FakeInteraction(cog.bot), "#C", "X", min_th=16, max_th=14)
    with pytest.raises(ResolveError, match="already passed"):
        await cog.create.callback(cog, FakeInteraction(cog.bot), "#C", "X", end_time=PAST)
    it = FakeInteraction(cog.bot)
    await cog.create.callback(cog, it, "#C", "X", start_time=FUTURE, end_time=FUTURE, color="#ff8800")
    assert "Groups: **Confirmed** 🔒 · **Rotators** 🔒 · **Substitutes** 🔒 · **Available all 7 days**" in (
        it.response.last("send")["embed"].description
    )
    rid = (await repo.get_roster_by_name(db, 1, "X"))["id"]
    with pytest.raises(ResolveError, match="minimum Town Hall"):
        await cog.edit.callback(cog, FakeInteraction(cog.bot), str(rid), min_th=18, max_th=17)
    await cog.edit.callback(
        cog, FakeInteraction(cog.bot), str(rid), start_time="none", end_time="clear", color="none"
    )
    row = await repo.get_roster(db, rid)
    assert (row["start_time"], row["end_time"], row["color"]) == (None, None, None)  # R21: can clear
    assert cog_mod.parse_time("2026-12-01T10:00+02:00") == "2026-12-01T08:00:00+00:00"


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("2027-01-03 18:00", "2027-01-03T18:00:00+00:00"),
        ("2027-01-03 8:00", "2027-01-03T08:00:00+00:00"),
        ("2027-01-03 6pm", "2027-01-03T18:00:00+00:00"),
        ("2027-01-03 6:30 PM", "2027-01-03T18:30:00+00:00"),
        ("2027-01-03 12am", "2027-01-03T00:00:00+00:00"),
        ("2027-01-03T18:00-05:00", "2027-01-03T23:00:00+00:00"),
        ("1799000000", "2027-01-03T18:13:20+00:00"),
    ],
)
def test_a_typed_time_is_read_as_meant(typed, stored):
    assert cog_mod.parse_time(typed) == stored


@pytest.mark.parametrize(
    "typed",
    ["2027", "1800", "20270103", "202701031800", "1799000000000", "9" * 20, "tomorrow", "2027-01-03 13pm"],
)
def test_a_time_that_cant_be_read_is_refused(typed):
    """Digits alone were taken as a unix time: 20270103 is August 1970, 202701031800 the year 8393."""
    with pytest.raises(ResolveError) as e:
        cog_mod.parse_time(typed)
    assert str(e.value) == (
        f"Couldn't read time `{typed}`. Use `2027-01-03 18:00` (UTC) or a unix timestamp."
    )


@pytest.fixture
def settings(db, monkeypatch):
    async def fake_resolve(interaction, raw, **kw):
        return "#C"

    monkeypatch.setattr(cog_mod, "resolve_clan", fake_resolve)
    return cog_mod.Rosters(FakeBot(db))


@pytest.mark.parametrize(
    ("option", "name", "on_create", "on_edit"),
    [
        (
            "start_time",
            "start time",
            "leave the start time empty if it's already running",
            "clear the start time with `none` if it's already running",
        ),
        (
            "end_time",
            "signup deadline",
            "leave the deadline empty",
            "use `/roster close` to close signups now",
        ),
    ],
)
async def test_a_time_in_the_past_is_refused(db, settings, option, name, on_create, on_edit):
    """In January many still type last year: nobody would ever be pinged for that roster. The answer
    says what to do instead: on edit an option left empty changes nothing, on create there's nothing
    to close yet."""
    passed = f"That {name} ({ts(PAST, 'f')}) has already passed. Check the year, or "
    with pytest.raises(ResolveError) as e:
        await settings.create.callback(settings, FakeInteraction(settings.bot), "#C", "X", **{option: PAST})
    assert str(e.value) == f"{passed}{on_create}."
    assert await repo.get_roster_by_name(db, 1, "X") is None
    rid = await make(db, **{option: FUTURE})
    with pytest.raises(ResolveError) as e:
        await settings.edit.callback(settings, FakeInteraction(settings.bot), str(rid), **{option: PAST})
    assert str(e.value) == f"{passed}{on_edit}."
    assert (await repo.get_roster(db, rid))[option] == FUTURE


async def test_a_roster_that_already_started_can_still_be_edited(db, settings):
    rid = await make(db, start_time=PAST)
    await settings.edit.callback(settings, FakeInteraction(settings.bot), str(rid), end_time=FUTURE)
    row = await repo.get_roster(db, rid)
    assert (row["start_time"], row["end_time"]) == (PAST, FUTURE)


async def edited(cog, roster, **typed) -> list[str]:
    """The lines of the answer to ``/roster edit``."""
    it = FakeInteraction(cog.bot)
    await cog.edit.callback(cog, it, str(roster), **typed)
    return it.followup.sent[-1][1]["embed"].description.split("\n")


async def test_create_and_edit_read_the_times_back(db, settings):
    at = ts(FUTURE, "f")
    it = FakeInteraction(settings.bot)
    await settings.create.callback(settings, it, "#C", "X", start_time=FUTURE, end_time=FUTURE)
    # a line each, and short: longer ones would break in the middle of a date on a phone
    assert it.response.last("send")["embed"].description.split("\n")[1:3] == [
        f"{ICONS['time']} Starts {at}",
        f"{ICONS['time']} Closes {at}",
    ]
    # also when it's the time the roster had
    same = await edited(settings, "X", start_time=FUTURE, end_time=FUTURE)
    assert same[1:] == [f"Starts: **{at}** (unchanged)", f"Closes: **{at}** (unchanged)"]


async def test_edit_lists_what_changed_old_and_new(db, settings):
    rid = await make(db, "January_CWL", max_members=65)
    assert await edited(settings, rid, max_members=30) == [
        "✅ Updated roster **January\\_CWL**.",
        "Limit: **65** → **30**",
    ]
    several = await edited(
        settings, rid, name="Jan CWL", min_th=17, allow_unlinked=True, sort_by=NS(value="trophies"),
        end_time=FUTURE, max_members=30,
    )  # fmt: skip
    assert several == [
        "✅ Updated roster **Jan CWL**.",
        "Name: **January\\_CWL** → **Jan CWL**",
        "Limit: **30** (unchanged)",
        "Minimum Town Hall: **none** → **17**",
        "Players without a link: **not allowed** → **allowed**",
        "Sorted by: **Town Hall + heroes** → **Trophies**",
        "Closes: **none**",
        f"→ **{ts(FUTURE, 'f')}**",  # below, as two dates in a line would be torn on a phone
    ]
    assert (await edited(settings, rid, max_members=30))[0] == "✅ Nothing changed on **Jan CWL**."


@pytest.mark.parametrize(
    ("before", "typed", "line"),
    [
        ({}, {"min_heroes": 200}, "Minimum hero levels: **none** → **200**"),
        ({"max_th": 17}, {"max_th": 0}, "Maximum Town Hall: **17** → **none**"),
        ({}, {"max_accounts_per_user": 2}, "Accounts per player: **no limit** → **2**"),
        ({}, {"allow_multi_signup": True}, "Being on several rosters: **not allowed** → **allowed**"),
        ({}, {"allow_group_selection": False}, "Picking a group: **allowed** → **not allowed**"),
        ({}, {"roster_role": NS(id=500)}, "Role: **none** → **<@&500>**"),
        ({"role_id": 500}, {"remove_role": True}, "Role: **<@&500>** → **none**"),
        ({}, {"color": "#0f8800"}, "Color: **the server's** → **#0f8800**"),
        ({"start_time": FUTURE}, {"start_time": "none"}, f"Starts: **{ts(FUTURE, 'f')}**\n→ **none**"),
        ({}, {"preset": NS(value="legends")}, "Scoring: **CWL first** → **Ranked first**"),
    ],
)
async def test_edit_reads_back_every_setting(db, settings, monkeypatch, before, typed, line):
    monkeypatch.setattr(cog_mod, "check_can_give", lambda interaction, role: None)
    assert "\n".join((await edited(settings, await make(db, **before), **typed))[1:]) == line


async def test_edit_names_the_old_and_the_new_clan(db, settings):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'New_Clan', 'x')")
    rid = await repo.create_roster(db, 1, "#OLD", "CWL")
    assert (await edited(settings, rid, clan="#C"))[1:] == ["Clan: **#OLD** → **New\\_Clan (#C)**"]


async def test_edit_says_that_another_category_keeps_the_groups(db, settings):
    rid = await make(db, category="cwl")
    before = await group_ids(db, rid)
    changed = await edited(settings, rid, category=NS(value="war"))
    assert changed[1:] == [
        f"Category: **{views.category_label('cwl')}** → **{views.category_label('war')}**",
        "Scoring: **CWL first** → **Balanced**",  # nobody had chosen one: it follows the category
        "-# Its groups stay as they are: see `/roster groups list`.",
    ]
    assert await group_ids(db, rid) == before
    assert len(await edited(settings, rid, category=NS(value="war"))) == 2  # nothing changed, no note


async def cloned(cog, **settings) -> list[str]:
    """The lines of the answer to ``/roster clone`` for a roster with these settings."""
    it = FakeInteraction(cog.bot)
    await cog.clone.callback(cog, it, str(await make(cog.db, **settings)), "Next")
    return it.response.last("send")["embed"].description.split("\n")


async def test_clone_names_the_times_and_the_role_it_copied(db, settings):
    at = ts(FUTURE, "f")
    assert await cloned(settings, start_time=FUTURE, end_time=FUTURE, role_id=500) == [
        "✅ Cloned **CWL** → **Next** `#2`. Post it with `/roster post`.",
        "Copied too, change it with `/roster edit`:",
        f"{ICONS['time']} Starts {at}",
        f"{ICONS['time']} Closes {at}",
        "Role <@&500>",
    ]


async def test_clone_only_names_what_there_is(db, settings):
    assert len(await cloned(settings)) == 1
    await repo.delete_roster(db, 2)
    assert (await cloned(settings, name="Passed", start_time=PAST, end_time=FUTURE))[1:] == [
        "Copied too, change it with `/roster edit`:",
        f"{ICONS['time']} Closes {ts(FUTURE, 'f')}",
        "-# Times that had already passed weren't copied; set new ones with `/roster edit`.",
    ]
    await repo.delete_roster(db, 4)
    assert (await cloned(settings, name="All passed", start_time=PAST, end_time=PAST))[1:] == [
        "-# Times that had already passed weren't copied; set new ones with `/roster edit`.",
    ]


async def new_roster(cog, how) -> dict:
    """The answer to the command that made the roster "New"."""
    it = FakeInteraction(cog.bot)
    if how == "clone":
        await cog.clone.callback(cog, it, str(await make(cog.db, "Old")), "New")
    else:
        await cog.create.callback(cog, it, "#C", "New", import_members=how == "import")
    return it.followup.sent[-1][1] if it.followup.sent else it.response.last("send")


async def pick_channel(picker, channel_id, bot, user=None):
    it = FakeInteraction(bot)
    it.user = user or it.user
    (menu,) = picker.children
    menu._values = [NS(id=channel_id, type=discord.ChannelType.text)]
    await menu.callback(it)
    return it


@pytest.mark.parametrize("how", ["create", "import", "clone"])
async def test_a_new_roster_can_be_posted_from_its_answer(db, settings, roster_managers, how):
    """With the words and the steps of a base layout's Post button."""
    here, bot = FakeChannel(60), settings.bot
    bot.channels[60] = here
    answer = await new_roster(settings, how)
    assert "Post it with `/roster post`." in answer["embed"].description  # the way for later
    assert buttons(answer["view"]) == ["Post", "Edit players"]
    asked = (await click(answer["view"], "Post", bot)).response.last("send")
    assert asked["ephemeral"] is True
    assert asked["embed"].description == "📨 Where should I post **New**?" and here.sent == []
    menu = asked["view"].channel_select
    assert menu.channel_types == CHANNELS_AND_THREADS and menu.placeholder == "Channel or thread"
    done = (await pick_channel(asked["view"], 60, bot)).original_edits[-1]
    assert done["embed"].description == "✅ Posted **New** in <#60>." and done["view"] is None
    ((_, post),) = here.sent
    assert post["embed"].title == "New" and post["view"] is not None
    row = await repo.get_roster_by_name(db, 1, "New")
    assert (row["channel_id"], row["message_id"]) == (60, 5000)


async def test_a_roster_is_only_posted_where_both_can_write(db, settings, roster_managers):
    bots, mine, open_to_both = (
        FakeChannel(61, closed_to=[BOT]),
        FakeChannel(62, closed_to=[7]),
        FakeChannel(63),
    )
    bot = settings.bot
    bot.channels |= {c.id: c for c in (bots, mine, open_to_both)}
    answer = await new_roster(settings, "create")
    picker = (await click(answer["view"], "Post", bot)).response.last("send")["view"]
    leader = discord.Member.__new__(discord.Member)  # a real one: the channel check applies
    leader._user, leader.guild = FakeMember(7), FakeGuild()
    with pytest.raises(ResolveError, match=r"I can't post in <#61>: I'm missing \*\*Send Messages\*\* there"):
        await pick_channel(picker, 61, bot, leader)
    with pytest.raises(ResolveError, match="You can't send messages in <#62>"):
        await pick_channel(picker, 62, bot, leader)
    with pytest.raises(ResolveError, match="I can't see that channel"):
        await pick_channel(picker, 64, bot, leader)
    assert bots.sent == mine.sent == []
    await pick_channel(picker, 63, bot, leader)  # and the menu still works
    assert len(open_to_both.sent) == 1


async def test_posting_a_new_roster_checks_the_roster_and_the_role_again(db, settings, roster_managers):
    here, bot = FakeChannel(60), settings.bot
    bot.channels[60] = here
    answer = await new_roster(settings, "create")
    picker = (await click(answer["view"], "Post", bot)).response.last("send")["view"]
    roster_managers.clear()
    with pytest.raises(MissingManagerRole):
        await click(answer["view"], "Post", bot)
    with pytest.raises(MissingManagerRole):
        await pick_channel(picker, 60, bot)
    roster_managers.add(7)
    await repo.delete_roster(db, (await repo.get_roster_by_name(db, 1, "New"))["id"])
    with pytest.raises(ResolveError, match="That roster no longer exists"):
        await click(answer["view"], "Post", bot)
    with pytest.raises(ResolveError, match="That roster no longer exists"):
        await pick_channel(picker, 60, bot)
    assert here.sent == []


# ------------------------------------------------------------------ who was left out


LINK_HINT = (
    "-# Link them with `/link create`, or let players in without a link: `/roster edit allow_unlinked:True`."
)


async def add(db, rid, *tags) -> discord.Embed:
    """The answer when a roster manager adds these players."""
    roster = await repo.get_roster(db, rid)
    res = await views.signup(FakeBot(db), FakeGuild(), roster, tags, actor=actor(), as_manager=True)
    return res.embed((await repo.get_roster(db, rid))["name"])


async def test_players_left_out_are_listed_once_per_reason(db):
    unlinked = [f"#U{i:02}" for i in range(45)]
    for i, tag in enumerate(unlinked):
        await add_player(db, tag, name=f"Valkyrie {i:02}")
    for i in range(3):
        await add_player(db, f"#H{i}", th=18, link=20 + i, name=f"Go_lem {i}")
    await add_player(db, "#OK", link=7, name="Alice")
    rid = await make(db, max_th=17, max_members=65)
    answer = await add(db, rid, "#H0", *unlinked, "#H1", "#H2", "#OK")
    assert not answer.fields
    assert answer.description.split("\n") == [
        "✅ Signed up **Alice** for **CWL** in **Available all 7 days**.",
        "",
        "Not added:",
        "**Not linked to a Discord user (45)**",
        ", ".join(f"Valkyrie {i:02}" for i in range(45)),
        LINK_HINT,
        "**Town Hall above 17 (3)**",
        "Go\\_lem 0, Go\\_lem 1, Go\\_lem 2",
    ]


async def test_one_or_two_players_left_out_get_a_sentence_each(db):
    await add_player(db, "#2PP", name="Bob")
    await add_player(db, "#8QU", th=18, link=8, name="Carol")
    await add_player(db, "#9PQ", link=7, name="Alice")
    rid = await make(db, max_th=17)
    answer = await add(db, rid, "#2PP", "#8QU", "#9PQ")
    assert answer.description.split("\n") == [
        "✅ Signed up **Alice** for **CWL** in **Available all 7 days**.",
        "",
        "Not added:",
        "**Bob** (`#2PP`): not linked to a Discord user.",
        LINK_HINT,
        "**Carol** (`#8QU`): max TH17 (is TH18).",
    ]
    alone = await add(db, rid, "#2PP")
    assert alone.description == f"❌ **Bob** (`#2PP`): not linked to a Discord user.\n{LINK_HINT}"


async def test_when_nobody_was_added_the_reason_stands_there_once(db):
    for tag in ("#A", "#B", "#C", "#D"):
        await add_player(db, tag, link=7)
    other = await make(db, "Fe_b")
    await add(db, other, "#A", "#B", "#C")
    rid = await make(db, "CWL", max_members=1)
    answer = await add(db, rid, "#A", "#B", "#C")
    assert answer.description == "❌ Nobody was signed up.\n\n**Already on Fe\\_b (3)**\nA, B, C"
    await repo.delete_roster(db, other)
    await add(db, rid, "#D")
    full = await add(db, rid, "#A", "#B", "#C")
    assert full.description == "❌ Nobody was signed up.\n\n**The roster is full (3)**\nA, B, C"


async def test_players_not_moved_are_listed_the_same_way(db):
    for i, tag in enumerate(("#A", "#B", "#C", "#D")):
        await add_player(db, tag, name=f"Bowler {i}")
    await add_player(db, "#OK", link=7, name="Alice")
    for i in range(3):
        await add_player(db, f"#N{i}", name=f"Yeti {i}")
    feeder, main = await make(db, "Feeder", allow_unlinked=1), await make(db, "Main")
    await add(db, feeder, "#A", "#B", "#C", "#D", "#OK")
    src, dst = await repo.get_roster(db, feeder), await repo.get_roster(db, main)
    tags = ["#A", "#B", "#C", "#D", "#OK", "#N0", "#N1", "#N2"]
    res = await views.move_members(FakeBot(db), FakeGuild(), src, dst, tags, actor=actor(), group_id=None)
    answer = views.move_embed(res, "Main", None)
    assert answer.description.split("\n") == [
        "✅ Moved **Alice** to **Main**.",
        "",
        "Not moved:",
        "**Not linked to a Discord user (4)**",
        "Bowler 0, Bowler 1, Bowler 2, Bowler 3",
        LINK_HINT,
        "**Not on Feeder (3)**",  # their names are known, though they aren't on the roster
        "Yeti 0, Yeti 1, Yeti 2",
    ]


async def test_an_import_says_who_is_missing_and_why(db, settings):
    for i in range(4):
        await add_player(db, f"#U{i}", name=f"Witch {i}")
    await add_player(db, "#A", link=7)
    it = FakeInteraction(settings.bot)
    await settings.create.callback(settings, it, "#C", "New", import_members=True)
    text = it.followup.sent[-1][1]["embed"].description
    assert text.endswith(
        "\nImported **1** member into **Available all 7 days**.\n\nNot added:\n"
        f"**Not linked to a Discord user (4)**\nWitch 0, Witch 1, Witch 2, Witch 3\n{LINK_HINT}"
    )


async def test_a_suggestion_lists_who_isnt_eligible_by_reason(db, monkeypatch):
    for i in range(4):
        await add_player(db, f"#U{i}", name=f"Witch {i}")
    await add_player(db, "#A", link=7)
    await make(db, max_members=10)
    _, cog, answer = await suggested(db, monkeypatch)
    field = answer["embeds"][-1].fields[-1]
    names = "**Not linked to a Discord user (4)**\nWitch 0, Witch 1, Witch 2, Witch 3"
    assert (field.name, field.value) == ("Not eligible", f"{names}\n{LINK_HINT}")
    # members can look at a suggestion too: what only a manager can do isn't for them
    monkeypatch.setattr(cog_mod, "has_permission", checks.has_permission)
    it = FakeInteraction(cog.bot)
    await cog.suggest.callback(cog, it, "CWL")
    assert it.followup.sent[-1][1]["embeds"][-1].fields[-1].value == names


async def test_a_suggestion_names_who_said_no_once(db, monkeypatch):
    rid = await make(db, category="cwl")
    out = (await group_ids(db, rid))["Not participating"]
    for i in range(3):
        await add_player(db, f"#N{i}", link=7, name=f"Yeti {i}")
        await repo.add_member(
            db, rid, f"#N{i}", user_id=7, group_id=out, name=f"Yeti {i}", town_hall=16, heroes_total=300
        )
    _, _, answer = await suggested(db, monkeypatch)
    assert answer["embeds"][-1].fields[-1].value == "**Not participating (3)**\nYeti 0, Yeti 1, Yeti 2"


@pytest.mark.parametrize("group, min_th", [("Not participating", None), ("Available all 7 days", 17)])
async def test_who_signed_up_but_cant_be_picked_is_named(db, monkeypatch, group, min_th):
    """Bo has signed up, but only Alice can be picked."""
    await add_player(db, "#A", link=7, name="Alice", th=17)
    await add_player(db, "#B", link=8, name="Bo", th=16)
    rid = await make(db, category="cwl", min_th=min_th)
    gid = (await group_ids(db, rid))[group]
    await repo.add_member(db, rid, "#B", user_id=8, group_id=gid, name="Bo", town_hall=16, heroes_total=1)
    _, _, answer = await suggested(db, monkeypatch)
    top = answer["embeds"][0].description.split("\n\n")[0].split("\n")
    assert top[0] == "**1** player to choose from"
    assert "**Bo** (`#B`)" in answer["embeds"][-1].fields[-1].value


async def test_why_doesnt_call_an_import_an_answer(db, settings, monkeypatch):
    """Nothing that is stored tells an imported player from one who signed up."""
    await add_player(db, "#A", link=7)
    await settings.create.callback(settings, FakeInteraction(settings.bot), "#C", "New", import_members=True)
    _, _, answer = await suggested(db, monkeypatch)
    why = answer["view"].breakdown("#A").description.split("\n")
    assert why[1] == "Signed up: **Available all 7 days**"


def test_the_list_of_who_was_left_out_always_fits():
    def left_out(reasons: int, players: int) -> list[str]:
        return [
            views.Skipped("_*" * 7 + str(i % 10), f"#{r}Q{i}", repo.Reason(f"already on {'_' * 50}{r}"))
            for r in range(reasons)
            for i in range(players)
        ]

    for reasons, players in ((1, 500), (4, 100), (30, 20), (1, 2), (100, 1)):
        errors = left_out(reasons, players)
        for limit in (1000, 3000):
            text = views.skipped_text(errors, limit)
            assert 0 < len(text) <= limit
    some = views.skipped_text(left_out(4, 100), 1000)
    assert some.count("(100)**") == 4 and some.count(" more") == 4  # every reason, with some of its names
    unknown = [views.Skipped(tag, tag, repo.Reason("player not found")) for tag in ("#A", "#B", "#C")]
    assert views.skipped_text(unknown) == "**Player not found (3)**\n`#A`, `#B`, `#C`"
    assert unknown[0] == "`#A`: player not found."


async def test_a_new_deadline_doesnt_open_a_closed_roster(db):
    rid = await make(db, closed=1)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    await cog.edit.callback(cog, it, str(rid), end_time=FUTURE)
    assert "still closed; use `/roster open`" in it.followup.sent[-1][1]["embed"].description
    assert (await repo.get_roster(db, rid))["closed"] == 1


async def test_groups_create_edit_and_list(db):
    rid = await make(db, category="war")
    cog = cog_mod.Rosters(FakeBot(db))
    await cog.group_create.callback(cog, FakeInteraction(cog.bot), str(rid), "Leads", True)
    g = await repo.get_group_by_name(db, rid, "leads")
    assert g["managers_only"] == 1
    with pytest.raises(ResolveError, match="already exists"):  # R13: no IntegrityError
        await cog.group_edit.callback(
            cog, FakeInteraction(cog.bot), str(rid), "Substitute", new_name="confirmed"
        )
    await cog.group_edit.callback(
        cog, FakeInteraction(cog.bot), str(rid), "Substitute", new_name="SUBSTITUTE"
    )
    await cog.group_edit.callback(cog, FakeInteraction(cog.bot), str(rid), "Leads", managers_only=False)
    assert (await repo.get_group(db, g["id"]))["managers_only"] == 0
    with pytest.raises(ResolveError, match="Give"):
        await cog.group_edit.callback(cog, FakeInteraction(cog.bot), str(rid), "Leads")
    for i in range(repo.MAX_GROUPS - 3):
        await repo.create_group(db, rid, f"G{i}")
    with pytest.raises(ResolveError, match="at most"):
        await cog.group_create.callback(cog, FakeInteraction(cog.bot), str(rid), "One too many")
    it = FakeInteraction(cog.bot)
    await cog.group_list.callback(cog, it, str(rid))
    lines = it.response.last("send")["embeds"][0].description.split("\n")
    assert lines[:3] == ["`0` **Confirmed**", "`0` **SUBSTITUTE**", "`0` **Leads**"]


async def test_roster_list_pages_instead_of_cutting(db):
    for i in range(80):
        await make(db, f"Roster {i:02} " + "x" * 40)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    await cog.list_.callback(cog, it)
    embeds = it.response.last("send")["embeds"] + [e for _, kw in it.followup.sent for e in kw["embeds"]]
    text = "\n".join(e.description for e in embeds)
    assert all(f"Roster {i:02}" in text for i in range(80))
    assert all(len(e.description) <= 4096 for e in embeds)


async def listed(cog, **filters) -> discord.Embed:
    it = FakeInteraction(cog.bot)
    await cog.list_.callback(cog, it, **filters)
    (embed,) = it.response.last("send")["embeds"]
    return embed


async def test_a_filtered_list_without_a_hit_says_what_else_there_is(db, settings):
    war = NS(value="war", name="War")
    assert (await listed(settings, category=war)).description == "No rosters yet. Use `/roster create`."
    await repo.create_roster(db, 1, "#OLD", "One")
    only = (await listed(settings, category=war)).description
    assert only == "No War rosters. This server has 1 other: `/roster list`."
    await repo.create_roster(db, 1, "#OLD", "Two")
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'New_Clan', 'x')")
    clan = (await listed(settings, clan="#C")).description
    assert clan == "No rosters for **New\\_Clan**. This server has 2 others: `/roster list`."
    both = (await listed(settings, clan="#C", category=war)).description
    assert both.startswith("No War rosters for **New\\_Clan**.")


async def test_the_list_only_explains_a_mark_it_has(db, settings):
    await make(db, "Quiet 🔔", closed=1)
    # that bell is only its name, and "closed" stands beside its lock
    assert (await listed(settings)).footer.text is None
    await make(db, "Over", autoping_end_hours=6, end_time="2026-01-01T00:00:00+00:00")
    assert (await listed(settings)).footer.text is None  # nobody is pinged any more
    await make(db, "Loud", autoping_end_hours=6, end_time="2099-01-01T00:00:00+00:00")
    assert (await listed(settings)).footer.text == "🔔 auto-ping on"


async def test_the_roster_file_shows_names_in_any_script(db):
    """Excel takes a file for Western text unless it starts with this mark, as the /export files do."""
    rid = await make(db)
    await repo.add_member(
        db, rid, "#A", user_id=7, group_id=None, name="Zoë 名前", town_hall=16, heroes_total=300
    )
    data = (await exported(db, rid)).fp.read()
    assert data.startswith(b"\xef\xbb\xbf")
    header, player = data.decode("utf-8-sig").splitlines()
    assert header.startswith("player_tag,name,") and player.startswith("#A,Zoë 名前,16,300,")


async def export_answer(db, rid, **guild) -> dict:
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot, guild=FakeGuild(**guild))
    await cog.export.callback(cog, it, str(rid))
    if not it.followup.sent:
        return it.response.last("send")
    assert it.response.last("defer") == {"ephemeral": True}  # Discord may have to say who is there
    return it.followup.sent[-1][1]


async def exported(db, rid, **guild) -> discord.File:
    return (await export_answer(db, rid, **guild))["file"]


async def signed_up(db, rid, tag="#A", user=None):
    await repo.add_member(
        db, rid, tag, user_id=user, group_id=None, name=tag[1:], town_hall=16, heroes_total=300
    )


@pytest.mark.parametrize(("players", "count"), [("A", "**1** member"), ("AB", "**2** members")])
async def test_the_answer_to_a_roster_export_is_the_one_of_the_other_exports(db, players, count):
    rid = await make(db, "January *CWL*")
    for name in players:
        await signed_up(db, rid, f"#{name}")
    answer = await export_answer(db, rid)
    assert answer["embed"].description == f"✅ **January \\*CWL\\*** · {count}\n-# Times in UTC"
    assert answer["ephemeral"]


async def test_an_empty_roster_has_no_file(db):
    answer = await export_answer(db, await make(db, "January CWL"))
    assert "file" not in answer and answer["ephemeral"]
    assert answer["embed"].description == "❌ **January CWL** has no signups."


async def test_the_roster_file_has_ids_and_times_a_spreadsheet_takes(db):
    rid = await make(db)
    await signed_up(db, rid, user=710000000000007001)
    await db.execute("UPDATE roster_members SET signed_up_at = '2026-12-24 09:08:07'")
    [row] = csv.DictReader(io.StringIO((await exported(db, rid)).fp.read().decode("utf-8-sig")))
    assert row["discord_user_id"] == "'710000000000007001"  # as a number it would lose its last digits
    assert row["signed_up_at"] == "2026-12-24 09:08"


async def test_the_roster_file_names_the_discord_users(db):
    rid = await make(db)
    for tag, trophies, user in (("#A", 5100, 7), ("#B", 4900, 8), ("#C", 4800, None)):
        await add_player(db, tag, trophies=trophies)
        await repo.add_member(
            db, rid, tag, user_id=user, group_id=None, name=tag[1:], town_hall=16, heroes_total=300
        )
    assert "Not named" not in (await export_answer(db, rid))["embed"].description
    answer = await export_answer(db, rid, without=[8])  # one of them isn't in the server (any more)
    assert answer["embed"].description.endswith("UTC\n-# Not named: 1 person who isn't in this server")
    rows = list(csv.DictReader(io.StringIO(answer["file"].fp.read().decode("utf-8-sig"))))
    assert list(rows[0]) == [
        "player_tag", "name", "town_hall", "heroes_total", "trophies", "group",
        "discord_user_id", "discord_name", "signed_up_at",
    ]  # fmt: skip
    people = {r["player_tag"]: (r["trophies"], r["discord_user_id"], r["discord_name"]) for r in rows}
    assert people == {"#A": ("5100", "7", "user7"), "#B": ("4900", "", ""), "#C": ("4800", "", "")}


@pytest.mark.parametrize(
    ("name", "file_name"),
    [
        ("January CWL", "January CWL.csv"),
        ("Jan/Feb: CWL?", "Jan-Feb- CWL.csv"),
        ("一月联赛 🏆", "一月联赛 🏆.csv"),
        ("CWL\u202evsc.exe", "CWLvsc.exe.csv"),  # no direction controls: they'd hide the ending
        ("../..", "roster-1.csv"),
    ],
)
async def test_the_roster_file_is_called_like_the_roster(db, name, file_name):
    rid = await make(db, name)
    await signed_up(db, rid)
    assert (await exported(db, rid)).filename == file_name


# ------------------------------------------------------------------ autoping (R7, R11)


async def test_autoping_set_keeps_the_other_ping_and_message(db):
    rid = await make(db, start_time=FUTURE, end_time=FUTURE)
    cog = cog_mod.Rosters(FakeBot(db, [FakeChannel(99)]))
    await cog.autoping_set.callback(
        cog, FakeInteraction(cog.bot), str(rid), hours_before_start=24, message="go"
    )
    await cog.autoping_set.callback(cog, FakeInteraction(cog.bot), str(rid), hours_before_end=2)
    row = await repo.get_roster(db, rid)
    assert (row["autoping_start_hours"], row["autoping_end_hours"], row["autoping_message"]) == (24, 2, "go")
    assert row["autoping_channel_id"] == 99
    it = FakeInteraction(cog.bot)
    await cog.autoping_off.callback(cog, it, str(rid), NS(value="start"))
    row = await repo.get_roster(db, rid)
    assert row["autoping_start_hours"] is None and row["autoping_end_hours"] == 2
    assert "2h before signups close" in it.followup.sent[-1][1]["embed"].description
    await cog.autoping_off.callback(cog, FakeInteraction(cog.bot), str(rid))
    assert repo.describe_autoping(await repo.get_roster(db, rid)) is None


@pytest.mark.parametrize(("given", "missing"), [("start_time", "end time"), ("end_time", "start time")])
async def test_autoping_says_which_time_the_roster_doesnt_have(db, given, missing):
    rid = await make(db, **{given: FUTURE})
    it = await set_autoping(FakeBot(db, [FakeChannel(99)]), rid, hours_before_start=24)
    warnings = [w for w in it.followup.sent[-1][1]["embed"].description.splitlines() if "has no" in w]
    assert [w.split(" yet;")[0] for w in warnings] == [f"⚠️ This roster has no {missing}"]


async def test_autoping_before_a_time_that_passed_is_refused(db):
    rid = await make(db, start_time=PAST, end_time=PAST)
    cog = cog_mod.Rosters(FakeBot(db))
    with pytest.raises(ResolveError, match=r"already started \(<t:\d+:f>\).*`/roster edit start_time`"):
        await cog.autoping_set.callback(cog, FakeInteraction(cog.bot), str(rid), hours_before_start=24)
    with pytest.raises(ResolveError, match=r"already closed \(<t:\d+:f>\).*`/roster edit end_time`"):
        await cog.autoping_set.callback(cog, FakeInteraction(cog.bot), str(rid), hours_before_end=2)
    assert repo.describe_autoping(await repo.get_roster(db, rid)) is None


async def set_autoping(bot, rid, **options):
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot)
    await cog.autoping_set.callback(cog, it, str(rid), hours_before_end=2, **options)
    return it


async def test_autoping_needs_a_channel_the_bot_can_write_in(db):
    rid = await make(db, end_time=FUTURE)
    closed = FakeChannel(80, closed_to=[BOT])
    with pytest.raises(ResolveError, match=r"I can't post in <#80>: I'm missing \*\*Send Messages\*\* there"):
        await set_autoping(FakeBot(db, [closed]), rid, channel=closed)
    assert (await repo.get_roster(db, rid))["autoping_end_hours"] is None


async def test_autoping_checks_the_rosters_own_channel_too(db):
    """No channel picked: the pings go where the roster is posted, so the bot must still get in there."""
    rid = await make(db, end_time=FUTURE)
    posted_in = FakeChannel(80)
    bot = FakeBot(db, [posted_in])
    await views.post_roster(bot, await repo.get_roster(db, rid), posted_in)
    posted_in.closed_to = {BOT}
    with pytest.raises(ResolveError, match=r"I can't post in <#80>: I'm missing \*\*Send Messages\*\* there"):
        await set_autoping(bot, rid)
    del bot.channels[80]
    with pytest.raises(ResolveError, match="I can't see <#80> any more. Pick another channel."):
        await set_autoping(bot, rid)
    assert (await repo.get_roster(db, rid))["autoping_end_hours"] is None
    bot.channels[80] = FakeChannel(80, closed_to=[7])  # who can't write there didn't pick it: fine
    it = await set_autoping(bot, rid)
    assert "in <#80>" in it.followup.sent[-1][1]["embed"].description


async def test_autoping_here_is_a_channel_you_picked(db):
    """No channel named and the roster isn't posted anywhere: the pings go where the command was run."""
    rid = await make(db, end_time=FUTURE)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    it.permissions = discord.Permissions(view_channel=True)
    with pytest.raises(ResolveError, match="You can't send messages here"):
        await cog.autoping_set.callback(cog, it, str(rid), hours_before_end=2)
    assert (await repo.get_roster(db, rid))["autoping_end_hours"] is None


async def test_autoping_says_when_the_clan_is_gone(db):
    """A roster outlives its clan on the server; its pings wait until the clan is added again."""
    rid = await make(db, end_time=FUTURE)
    bot = FakeBot(db, [FakeChannel(99)])
    gone = "clan was taken off this server, so nothing is sent"
    it = await set_autoping(bot, rid)
    assert gone in it.followup.sent[-1][1]["embed"].description
    await db.add_guild_clan(1, "#C")
    it = await set_autoping(bot, rid)
    assert gone not in it.followup.sent[-1][1]["embed"].description


async def test_unregistered_ping_follows_signup_rules(db):
    await add_player(db, "#MAIN", th=16, link=1)
    await add_player(db, "#ALT", th=9, link=1)  # user 1's other account is below the minimum
    await add_player(db, "#LOW", th=9, link=2)  # user 2 can't sign up at all
    await add_player(db, "#ELSE", th=16, link=3)  # user 3 is on another CWL roster
    await add_player(db, "#FREE", th=16, link=4)
    await add_player(db, "#FREE2", th=16, link=5)
    await add_player(db, "#FULL", th=16, link=5)  # user 5 already has the most accounts allowed
    rid = await make(db, min_th=14, max_accounts_per_user=1)
    other = await make(db, "Other")
    bot = FakeBot(db)
    await views.signup(bot, FakeGuild(), await repo.get_roster(db, rid), ["#MAIN"], actor=FakeMember(1))
    await views.signup(bot, FakeGuild(), await repo.get_roster(db, rid), ["#FULL"], actor=FakeMember(5))
    await views.signup(bot, FakeGuild(), await repo.get_roster(db, other), ["#ELSE"], actor=FakeMember(3))
    roster = await repo.get_roster(db, rid)
    assert await views.unregistered_targets(db, roster) == {4}  # R11
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot, channel=FakeChannel(5))
    await cog.ping.callback(cog, it, str(rid), NS(value="unregistered"))
    _, question = it.followup.sent[-1]
    assert question["view"].users == [4] and "**1** person" in question["embed"].description
    assert cog_mod.Rosters.ping._params["message"].max_value == 1500  # R10


@pytest.mark.parametrize("command", ["create", "edit"])
def test_min_heroes_has_room_for_the_hero_levels_of_later_updates(command):
    option = getattr(cog_mod.Rosters, command)._params["min_heroes"]
    assert option.max_value == 1000  # maxed accounts have 510 already (Dec 2026)


async def ask_to_ping(db, channel, **options):
    """/roster ping for a roster only user 7 signed up on, up to its question."""
    await add_player(db, "#A", link=7)
    rid = await make(db, "CWL January")
    bot = FakeBot(db, [channel])
    await views.signup(bot, FakeGuild(), await repo.get_roster(db, rid), ["#A"], actor=actor())
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot, channel=channel)
    await cog.ping.callback(cog, it, str(rid), **options)
    assert it.response.last("defer") == {"ephemeral": True}  # Discord may have to say who is there
    return it.followup.sent[-1][1]


@pytest.mark.parametrize(
    ("typed", "header"),
    [
        ("Please sign up before Friday!", "**CWL January**: Please sign up before Friday!"),
        (None, "You're on the roster **CWL January**."),
    ],
)
async def test_roster_ping_posts_what_was_typed(db, still_manager, typed, header):
    """From the command through the click, as a leader does it."""
    channel = FakeChannel(5)
    question = await ask_to_ping(db, channel, message=typed)
    await question["view"].confirm.callback(FakeInteraction(FakeBot(db), channel=channel))
    assert [content for content, _ in channel.sent] == [f"{header}\n<@7>"]


@pytest.mark.parametrize(
    ("typed", "shown"),
    [("Sign up!", "**CWL January**: Sign up!"), (None, "You're on the roster **CWL January**.")],
)
async def test_the_ping_question_shows_what_will_be_posted(db, typed, shown):
    question = await ask_to_ping(db, FakeChannel(5), message=typed)
    asked = "Ping **1** person who is signed up for **CWL January** here in <#5>?"
    assert question["embed"].description == f"{asked}\n\n>>> {shown}"


async def test_the_ping_button_asks_for_the_role_again(db):
    """Someone who lost the role in the meantime pings nobody, and the question stays usable."""
    channel = FakeChannel(5)
    view = (await ask_to_ping(db, channel))["view"]
    with pytest.raises(MissingManagerRole):
        await view.confirm.callback(FakeInteraction(FakeBot(db), channel=channel))
    assert channel.sent == [] and not view.is_finished()


async def test_roster_ping_checks_the_channel_before_it_asks(db):
    it = FakeInteraction(FakeBot(db), channel=FakeChannel(5))
    it.app_permissions = discord.Permissions(view_channel=True)
    await add_player(db, "#A", link=7)
    rid = await make(db)
    await views.signup(it.client, it.guild, await repo.get_roster(db, rid), ["#A"], actor=actor())
    cog = cog_mod.Rosters(it.client)
    with pytest.raises(ResolveError, match=r"^I can't post here: I'm missing \*\*Send Messages\*\*\."):
        await cog.ping.callback(cog, it, str(rid))
    assert it.response.last("send") is None and it.followup.sent == []


async def test_confirm_ping_sends_chunks_and_answers_errors(db, still_manager):
    channel = FakeChannel(5)
    bot = FakeBot(db)
    everyone = views.PingPlan(set(range(10**17, 10**17 + 150)), text="Hello " + "x" * 1500)
    view = cog_mod._ConfirmPing("CWL*", everyone, channel)
    it = FakeInteraction(bot, channel=channel)
    await view.confirm.callback(it)
    assert it.response.last("edit")["view"] is None
    said = it.response.last("edit")["embed"].description
    assert said == r"✅ Pinging **150** people in <#5> for **CWL\***."
    assert len(channel.sent) >= 3 and all(len(c) <= 2000 for c, _ in channel.sent)
    assert channel.sent[0][0].startswith("Hello x")
    assert sum(c.count("<@") for c, _ in channel.sent) == 150
    assert all(kw["allowed_mentions"].users is True for _, kw in channel.sent)
    failing = FakeInteraction(bot)
    await view.on_error(failing, discord.Forbidden(NS(status=403, reason="Forbidden"), "no"), view.confirm)
    assert "missing Discord permissions" in failing.response.last("send")["embed"].description
    cancel = cog_mod._ConfirmPing("CWL", views.PingPlan({1}), channel)
    it = FakeInteraction(bot, channel=channel)
    await cancel.cancel.callback(it)
    assert it.response.last("edit")["embed"].description == "❌ Cancelled."


async def test_roster_ping_pings_only_the_signed_up_players(db, still_manager):
    """A role or @everyone typed into the ping's message is shown but never pings: only the
    roster's players are mentioned (the bot can ping roles nobody else can)."""
    channel = FakeChannel(5)
    plan = views.PingPlan({11}, text="@everyone <@&42> war starts soon")
    view = cog_mod._ConfirmPing("CWL", plan, channel)
    await view.confirm.callback(FakeInteraction(FakeBot(db), channel=channel))
    [(content, kw)] = channel.sent
    mentions = kw["allowed_mentions"]
    assert (mentions.everyone, mentions.roles, mentions.users) == (False, False, True)
    assert "<@11>" in content


async def test_the_automatic_ping_pings_only_players_too(db):
    await add_player(db, "#A", link=7)
    rid = await make(db, end_time=FUTURE)
    await repo.set_autoping(db, rid, channel_id=80, end_hours=2, message="@everyone <@&42> sign up")
    channel = FakeChannel(80)
    roster = await repo.get_roster(db, rid)
    assert await views.send_autoping(FakeBot(db, [channel]), roster, "end", FUTURE) == 1
    [(content, kw)] = channel.sent
    mentions = kw["allowed_mentions"]
    assert (mentions.everyone, mentions.roles, mentions.users) == (False, False, True)
    assert "@everyone <@&42> sign up" in content and "<@7>" in content


# ------------------------------------------------------------------ clear and delete (R17, R18)


async def test_clear_asks_first_then_clears(db, monkeypatch):
    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)
    await add_player(db, "#A", link=7)
    rid = await make(db, role_id=500)
    guild = FakeGuild(roles=[500])
    bot = FakeBot(db)
    await views.signup(bot, guild, await repo.get_roster(db, rid), ["#A"], actor=actor())
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot, guild=guild)
    await cog.clear.callback(cog, it, str(rid))
    kw = it.response.last("send")
    assert kw["ephemeral"] and "Remove all **1** signup(s) from **CWL**?" in kw["embed"].description
    assert await repo.member_count(db, rid) == 1  # nothing happens until confirmed
    view = kw["view"]
    assert view.confirm.label == "Clear roster"
    click = FakeInteraction(bot, guild=guild)
    await view.confirm.callback(click)
    assert click.original_edits[-1]["embed"].description == "✅ Cleared **1** signup(s) from **CWL**."
    assert await repo.member_count(db, rid) == 0 and not guild.has_role(7, 500)
    it = FakeInteraction(bot, guild=guild)
    await cog.clear.callback(cog, it, str(rid))
    assert "has no signups" in it.response.last("send")["embed"].description


async def delete_group(cog, group: str, players: int) -> tuple[int, dict]:
    """``/roster groups delete`` with this many players in the group: (roster id, the answer)."""
    rid = await make(cog.db, category="cwl")
    gid = (await group_ids(cog.db, rid))[group]
    for i in range(players):
        await repo.add_member(
            cog.db, rid, f"#P{i}", user_id=7, group_id=gid, name=f"P{i}", town_hall=16, heroes_total=300
        )
    it = FakeInteraction(cog.bot)
    await cog.group_delete.callback(cog, it, str(rid), group)
    return rid, it.followup.sent[-1][1] if it.followup.sent else it.response.last("send")


async def test_a_group_with_players_is_only_deleted_after_a_question(db, settings, roster_managers):
    rid, asked = await delete_group(settings, "Available all 7 days", 3)
    assert asked["ephemeral"] and asked["embed"].description == (
        "Delete the group **Available all 7 days**? Its **3** players stay on the roster under **No group**, "
        "and their answer is lost. This can't be undone."
    )
    assert buttons(asked["view"]) == ["Delete group", "Cancel"]
    assert "Available all 7 days" in await group_ids(db, rid)  # nothing happens before the answer
    done = await click(asked["view"], "Delete group", settings.bot)
    assert "Available all 7 days" not in await group_ids(db, rid)
    assert await lineup(db, rid) == {"#P0": None, "#P1": None, "#P2": None}
    assert done.original_edits[-1]["embed"].description == (
        "✅ Deleted group **Available all 7 days**. Its **3** players are now under **No group**."
    )


async def test_a_group_stays_when_the_question_isnt_confirmed(db, settings, roster_managers):
    rid, asked = await delete_group(settings, "Available to sub", 1)
    assert "Its **1** player stays on the roster" in asked["embed"].description
    roster_managers.clear()  # the role went meanwhile
    refused = await click(asked["view"], "Delete group", settings.bot)
    assert "Manager role" in refused.original_edits[-1]["embed"].description
    cancelled = await click(asked["view"], "Cancel", settings.bot)
    assert cancelled.response.last("edit")["embed"].description == "❌ Cancelled."
    assert await lineup(db, rid) == {"#P0": "Available to sub"}


async def test_the_question_says_what_deleting_this_group_does(db, settings):
    _, lineup_group = await delete_group(settings, "Confirmed", 2)  # filled by managers: nobody's answer
    assert "stay on the roster under **No group**. This can't" in lineup_group["embed"].description
    await repo.delete_roster(db, 1)
    _, sitting_out = await delete_group(settings, "Not participating", 2)
    assert "under **No group** and count as signed up. This can't" in sitting_out["embed"].description


async def test_an_empty_group_is_deleted_at_once(db, settings, roster_managers):
    rid, answer = await delete_group(settings, "Substitutes", 0)
    assert answer["embed"].description == "✅ Deleted group **Substitutes**."
    assert "Substitutes" not in await group_ids(db, rid)


async def test_a_group_that_went_meanwhile_is_said_to_be_gone(db, settings, roster_managers):
    rid, asked = await delete_group(settings, "Substitutes", 1)
    await repo.delete_group(db, (await group_ids(db, rid))["Substitutes"])
    gone = await click(asked["view"], "Delete group", settings.bot)
    assert gone.original_edits[-1]["embed"].description == "❌ That group no longer exists."


async def test_delete_asks_first_takes_roles_back_and_retires_the_post(db, monkeypatch):
    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)
    await add_player(db, "#A", link=7)
    await add_player(db, "#B", link=8)
    rid = await make(db, role_id=500)
    keep = await make(db, "Also gives the role", role_id=500, allow_multi_signup=1)
    channel = FakeChannel(77)
    guild = FakeGuild(roles=[500])
    bot = FakeBot(db, [channel])
    await views.signup(
        bot, guild, await repo.get_roster(db, rid), ["#A", "#B"], actor=FakeMember(1), as_manager=True
    )
    await views.signup(
        bot, guild, await repo.get_roster(db, keep), ["#B"], actor=FakeMember(1), as_manager=True
    )
    msg, _ = await views.post_roster(bot, await repo.get_roster(db, rid), channel)
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot, guild=guild)
    await cog.delete.callback(cog, it, str(rid))
    view = it.response.last("send")["view"]
    cancel = FakeInteraction(bot, guild=guild)
    await view.cancel.callback(cancel)
    assert await repo.get_roster(db, rid) is not None
    it = FakeInteraction(bot, guild=guild)
    await cog.delete.callback(cog, it, str(rid))
    click = FakeInteraction(bot, guild=guild)
    await it.response.last("send")["view"].confirm.callback(click)
    assert (
        click.original_edits[-1]["embed"].description == "✅ Deleted roster **CWL** and its **2** signup(s)."
    )
    assert await repo.get_roster(db, rid) is None
    assert not guild.has_role(7, 500) and guild.has_role(8, 500)  # #B is still on another roster with it
    final = msg.edits[-1]
    assert final["view"] is None and "🗑️ **Deleted**" in final["embed"].description
    assert "#A        ` A" in final["embed"].description  # the final lineup stays readable
    # confirming again after it's gone
    click = FakeInteraction(bot, guild=guild)
    await it.response.last("send")["view"].confirm.callback(click)
    assert "already deleted" in click.original_edits[-1]["embed"].description


async def test_confirm_reports_errors_in_place(db):
    async def boom(interaction):
        raise views.RosterError("This roster no longer exists.")

    view = cog_mod._Confirm("Go", boom)
    click = FakeInteraction(FakeBot(db))
    await view.confirm.callback(click)
    assert click.original_edits[-1]["embed"].description == "❌ This roster no longer exists."


async def test_manage_remove_defers(db):
    await add_player(db, "#PQL", link=7)
    rid = await make(db)
    bot = FakeBot(db)
    await views.signup(bot, FakeGuild(), await repo.get_roster(db, rid), ["#PQL"], actor=actor())
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot)
    await cog.manage_remove.callback(cog, it, str(rid), None, FakeMember(7))
    assert it.response.calls[0][0] == "defer"
    assert "Removed **PQL**" in it.followup.sent[-1][1]["embed"].description
    with pytest.raises(ResolveError):
        await cog.manage_remove.callback(cog, FakeInteraction(bot), str(rid))


# ------------------------------------------------------------------ suggestions (R20)


async def test_not_participating_is_left_out_of_suggestions(db):
    from clashhero.repos import roster_scoring as scoring

    await add_player(db, "#IN", link=1)
    await add_player(db, "#OUT", link=2)
    rid = await make(db)
    g = await group_ids(db, rid)
    roster = await repo.get_roster(db, rid)
    for uid, tag, group in ((1, "#IN", "Available to sub"), (2, "#OUT", "Not participating")):
        await views.signup(FakeBot(db), FakeGuild(), roster, [tag], actor=FakeMember(uid), group_id=g[group])
    cands = [scoring.Candidate.from_row(r) for r in await repo.suggestion_candidate_rows(db, roster)]
    ok, excluded = scoring.split_eligible(roster, cands, linked=["#IN", "#OUT"], other_rosters={})
    assert [c.tag for c in ok] == ["#IN"]
    assert [(c.tag, why) for c, why in excluded] == [("#OUT", "signed up as not participating")]


# ------------------------------------------------------------------ "Not participating"


async def test_not_participating_takes_no_slot_and_no_role(db, monkeypatch):
    logged = []

    async def fake_server_log(bot, guild_id, kind, embed):
        logged.append(embed)

    monkeypatch.setattr(views, "send_server_log", fake_server_log)
    for tag, uid in (("#A", 7), ("#A2", 7), ("#B", 8), ("#C", 9)):
        await add_player(db, tag, link=uid)
    rid = await make(db, role_id=500, max_members=1, max_accounts_per_user=1)
    g = await group_ids(db, rid)
    out, sub = g["Not participating"], g["Available to sub"]
    channel = FakeChannel(77)
    bot, guild = FakeBot(db, [channel]), FakeGuild(roles=[500])
    roster = await repo.get_roster(db, rid)
    msg, _ = await views.post_roster(bot, roster, channel)
    # A sits out: no role and no slot
    res = await views.signup(bot, guild, roster, ["#A"], actor=actor(7), group_id=out)
    assert res.added == [("A", "Not participating")] and not guild.has_role(7, 500)
    assert (await repo.signed_up_count(db, rid), await repo.member_count(db, rid)) == (0, 1)
    assert logged[-1].footer.text.endswith("0/1 signed up")
    # so B can take the one slot, and C can still say they're out on a full roster
    res = await views.signup(bot, guild, roster, ["#B"], actor=actor(8))
    assert res.added == [("B", "Available all 7 days")] and guild.has_role(8, 500)
    res = await views.signup(bot, guild, roster, ["#C"], actor=actor(9), group_id=out)
    assert res.added == [("C", "Not participating")] and not guild.has_role(9, 500)
    assert "`1/1` signed up" in msg.edits[-1]["embed"].description
    assert logged[-1].footer.text.endswith("1/1 signed up")
    assert (await repo.list_rosters(db, 1))[0]["member_count"] == 1  # /roster list
    # the per-player limit (1) counts A2 only once it takes part
    res = await views.signup(bot, guild, roster, ["#A2"], actor=actor(7), group_id=out)
    assert res.added == [("A2", "Not participating")]
    # coming back in needs a free slot
    res = await views.signup(bot, guild, roster, ["#A"], actor=actor(7), group_id=sub)
    assert "the roster is full (1)" in res.errors[0]
    # B sits out: the slot frees up and B loses the role
    res = await views.signup(bot, guild, roster, ["#B"], actor=actor(8), group_id=out)
    assert res.moved == [("B", "Not participating")] and not guild.has_role(8, 500)
    # A comes back in and gets the role; A2 then can't, even with room (the limit is 1)
    res = await views.signup(bot, guild, roster, ["#A"], actor=actor(7), group_id=sub)
    assert res.moved == [("A", "Available to sub")] and guild.has_role(7, 500)
    await repo.update_roster(db, rid, max_members=2)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(bot, guild, roster, ["#A2"], actor=actor(7), group_id=sub)
    assert res.errors == ["A2: you can sign up at most 1 account(s)."]
    # saying no again doesn't hand the role out; signing up takes the no back
    res = await views.signup(bot, guild, roster, ["#C"], actor=actor(9), group_id=out)
    assert res.unchanged == [("C", "Not participating")] and not guild.has_role(9, 500)
    res = await views.signup(bot, guild, roster, ["#C"], actor=actor(9))
    assert res.moved == [("C", "Available all 7 days")] and guild.has_role(9, 500)


async def test_not_participating_and_pings(db):
    for tag, uid in (("#A", 7), ("#B", 8), ("#C", 9), ("#D", 10)):
        await add_player(db, tag, link=uid)
    await add_player(db, "#GONE", link=11, clan="#ELSEWHERE")
    rid = await make(db)
    g = await group_ids(db, rid)
    out = g["Not participating"]
    bot, guild = FakeBot(db), FakeGuild()
    roster = await repo.get_roster(db, rid)
    await views.signup(bot, guild, roster, ["#A"], actor=actor(7))
    await views.signup(bot, guild, roster, ["#B", "#GONE"], actor=actor(1), group_id=out, as_manager=True)
    members = await repo.list_members(db, rid)
    clan = [r["player_tag"] for r in await db.clan_member_rows("#C")]
    links = await db.links_for_tags(clan + ["#GONE"])
    assert repo.compute_ping_targets("everyone", members, clan, links) == {7}
    assert repo.compute_ping_targets("missing", members, clan, links) == set()  # #GONE sits out
    assert repo.compute_ping_targets("everyone", members, clan, links, group_id=out) == {8, 11}
    # B has answered: only the clan members who haven't (C and D) are "unregistered"
    assert await views.unregistered_targets(db, roster) == {9, 10}
    cog = cog_mod.Rosters(bot)
    it = FakeInteraction(bot, channel=FakeChannel(5))
    await cog.ping.callback(cog, it, str(rid), NS(value="everyone"))
    assert it.followup.sent[-1][1]["view"].users == [7]


async def test_not_participating_keeps_the_role_from_another_roster(db):
    await add_player(db, "#B", link=8)
    await add_player(db, "#B2", link=8)
    x = await make(db, "X", role_id=500)
    y = await make(db, "Y", role_id=500, allow_multi_signup=1)
    gx, gy = await group_ids(db, x), await group_ids(db, y)
    bot, guild = FakeBot(db), FakeGuild(roles=[500])
    rx, ry = await repo.get_roster(db, x), await repo.get_roster(db, y)
    await views.signup(bot, guild, rx, ["#B"], actor=actor(8))
    await views.signup(bot, guild, ry, ["#B2"], actor=actor(8))
    await views.signup(bot, guild, rx, ["#B"], actor=actor(8), group_id=gx["Not participating"])
    assert guild.has_role(8, 500)  # B2 still takes part on Y, which gives the same role
    assert await repo.user_keeps_role(db, 1, 500, 8)
    await views.signup(bot, guild, ry, ["#B2"], actor=actor(8), group_id=gy["Not participating"])
    assert not guild.has_role(8, 500) and not await repo.user_keeps_role(db, 1, 500, 8)
    # opting out of a roster where the user's only other account sits out takes the role too
    await views.signup(bot, guild, ry, ["#B2"], actor=actor(8), group_id=gy["Available to sub"])
    assert guild.has_role(8, 500)
    await views.opt_out(bot, guild, ry, ["#B2"], actor=actor(8), as_manager=False)
    assert not guild.has_role(8, 500)


async def test_manager_moves_into_and_out_of_not_participating(db):
    await add_player(db, "#A", link=7)
    await add_player(db, "#B", link=8)
    rid = await make(db, role_id=500, max_members=1)
    g = await group_ids(db, rid)
    bot, guild = FakeBot(db), FakeGuild(roles=[500])
    roster = await repo.get_roster(db, rid)
    await views.signup(bot, guild, roster, ["#A"], actor=actor(7))
    await views.signup(bot, guild, roster, ["#B"], actor=actor(8), group_id=g["Not participating"])
    mgr = FakeMember(1)
    res = await views.move_members(bot, guild, roster, roster, ["#B"], actor=mgr, group_id=g["Confirmed"])
    assert res.moved == [] and "CWL is full (1)" in res.errors[0]
    res = await views.move_members(
        bot, guild, roster, roster, ["#A"], actor=mgr, group_id=g["Not participating"]
    )
    assert res.moved == ["A"] and not guild.has_role(7, 500)
    res = await views.move_members(bot, guild, roster, roster, ["#B"], actor=mgr, group_id=g["Confirmed"])
    assert res.moved == ["B"] and guild.has_role(8, 500)
    # to another roster: sitting out there needs no free slot and gives no role
    full = await make(db, "Full", role_id=600, max_members=1, allow_multi_signup=1)
    await add_player(db, "#F", link=9)
    await views.signup(bot, guild, await repo.get_roster(db, full), ["#F"], actor=actor(9))
    guild.roles[600] = NS(id=600)
    dst = await repo.get_roster(db, full)
    dg = await group_ids(db, full)
    res = await views.move_members(bot, guild, roster, dst, ["#B"], actor=mgr, group_id=dg["Confirmed"])
    assert res.moved == [] and "Full is full (1)" in res.errors[0]
    res = await views.move_members(
        bot, guild, roster, dst, ["#B"], actor=mgr, group_id=dg["Not participating"]
    )
    assert res.moved == ["B"] and not guild.has_role(8, 500) and not guild.has_role(8, 600)


async def test_form_limit_ignores_accounts_sitting_out(db):
    for tag in ("#A", "#B", "#C"):
        await add_player(db, tag, link=7)
    rid = await make(db, max_accounts_per_user=1)
    g = await group_ids(db, rid)
    bot = FakeBot(db)
    roster = await repo.get_roster(db, rid)
    await views.signup(bot, FakeGuild(), roster, ["#A"], actor=actor(), group_id=g["Not participating"])
    it = await press(views.SignupButton(rid), FakeInteraction(bot))
    kw = it.response.last("send")
    menu = kw["view"].menu
    assert [o.value for o in menu.options] == ["#A", "#B", "#C"]  # A sitting out uses no slot
    assert menu.max_values == 2  # one new account, plus A to switch


# ------------------------------------------------------------------ import, channels


async def test_import_members_lets_players_pick_their_availability(db, monkeypatch):
    async def fake_resolve(interaction, raw, **kw):
        return "#C"

    monkeypatch.setattr(cog_mod, "resolve_clan", fake_resolve)
    await add_player(db, "#A", link=7)
    await add_player(db, "#B", link=8)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    await cog.create.callback(cog, it, "#C", "CWL Dec", import_members=True)
    text = it.followup.sent[-1][1]["embed"].description
    assert text.endswith("\nImported **2** members into **Available all 7 days**.")
    rid = (await repo.get_roster_by_name(db, 1, "CWL Dec"))["id"]
    rows = {
        m["player_tag"]: (m["group_name"], m["placed_by_manager"]) for m in await repo.list_members(db, rid)
    }
    assert rows == {"#A": ("Available all 7 days", 0), "#B": ("Available all 7 days", 0)}
    # not locked: a player can still say they're sitting this one out
    g = await group_ids(db, rid)
    roster = await repo.get_roster(db, rid)
    res = await views.signup(
        cog.bot, FakeGuild(), roster, ["#A"], actor=actor(7), group_id=g["Not participating"]
    )
    assert res.moved == [("A", "Not participating")]
    # a war roster's first group is open to players too
    it = FakeInteraction(cog.bot)
    await cog.create.callback(cog, it, "#C", "War", category=NS(value="war"), import_members=True)
    war = (await repo.get_roster_by_name(db, 1, "War"))["id"]
    assert {m["group_name"] for m in await repo.list_members(db, war)} == {"Confirmed"}


async def test_post_and_autoping_channels_must_be_ones_you_can_post_in(db):
    rid = await make(db, start_time=FUTURE, end_time=FUTURE)
    hidden = FakeChannel(80, closed_to=[7])
    bot = FakeBot(db, [hidden])
    cog = cog_mod.Rosters(bot)

    def member_interaction():
        it = FakeInteraction(bot)
        it.user = discord.Member.__new__(discord.Member)  # a real one: the channel check applies
        it.user._user, it.user.guild = FakeMember(7), it.guild
        return it

    with pytest.raises(ResolveError, match="can't send messages in <#80>"):
        await cog.post.callback(cog, member_interaction(), str(rid), hidden)
    with pytest.raises(ResolveError, match="can't send messages in <#80>"):
        await cog.autoping_set.callback(
            cog, member_interaction(), str(rid), hours_before_end=2, channel=hidden
        )
    assert not hidden.sent and (await repo.get_roster(db, rid))["autoping_channel_id"] is None
    open_channel = FakeChannel(81)
    bot.channels[81] = open_channel
    await cog.post.callback(cog, member_interaction(), str(rid), open_channel)
    assert len(open_channel.sent) == 1
    await cog.autoping_set.callback(
        cog, member_interaction(), str(rid), hours_before_end=2, channel=open_channel
    )
    assert (await repo.get_roster(db, rid))["autoping_channel_id"] == 81


# ------------------------------------------------------------------ roster scoring


def api_player(tag="#NEW", th=16, name="Newbie"):
    data = {
        "tag": tag,
        "name": name,
        "townHallLevel": th,
        "heroes": [{"name": "Barbarian King", "level": 80, "maxLevel": 100, "village": "home"}],
        "achievements": [{"name": "War League Legend", "value": 40, "village": "home"}],
        "leagueTier": {"id": 105000035, "name": "Legend League II"},
    }
    client = coc.Client(raw_attribute=True)  # makes it inside the running event loop
    client._load_static()
    return coc.Player(data=data, client=client)


async def test_player_info_does_not_cache_players_nobody_follows(db):
    bot = FakeBot(db)

    async def get_player(tag):
        return api_player(tag)

    bot.coc = NS(get_player=get_player)
    info = await views.player_info(bot, "#NEW")
    assert info["name"] == "Newbie" and info["town_hall"] == 16
    assert await db.get_player_row("#NEW") is None  # a cached row would never be refreshed


async def test_candidate_rows_carry_scoring_inputs(db):
    rid = await make(db)
    roster = await repo.get_roster(db, rid)
    await db.store_player_row(
        "#A", {"name": "A", "town_hall": 16, "clan_tag": roster["clan_tag"],
               "league": "Legend League I", "hero_pct": 0.8, "rushed_pct": 0.1}, "x",
    )  # fmt: skip
    gid = (await repo.list_groups(db, rid))[0]["id"]
    await repo.add_member(db, rid, "#A", user_id=1, group_id=gid, name="A", town_hall=16, heroes_total=1)
    await repo.set_locked(db, rid, "#A", True)
    (row,) = await repo.suggestion_candidate_rows(db, roster)
    c = views.scoring.Candidate.from_row(row)
    assert (c.league, c.hero_pct, c.rushed_pct, c.locked, c.group_id) == (
        "Legend League I", 0.8, 0.1, True, gid,
    )  # fmt: skip


async def test_fill_missing_strength_reads_unread_players(db):
    bot = FakeBot(db)
    calls = []

    async def get_player(tag):
        calls.append(tag)
        return api_player(tag, name=tag[1:])

    bot.coc = NS(get_player=get_player)
    S = views.scoring
    known = S.Candidate("#KNOWN", "Known", 16, hero_pct=0.5, rushed_pct=0.0)
    unread = [S.Candidate(f"#U{i}", f"U{i}", 16) for i in range(3)]
    assert await views.fill_missing_strength(bot, [known, *unread], limit=2) == 2
    assert calls == ["#U0", "#U1"]  # at most `limit` lookups, players already read are skipped
    assert 0 < unread[0].hero_pct <= 1 and unread[0].rushed_pct is not None
    assert unread[0].league == "Legend League II" and known.league is None
    assert unread[2].hero_pct is None
    assert await db.get_player_row("#U0") is None  # not followed: nothing cached that would go stale


async def test_fill_missing_strength_gives_up_on_a_slow_api(db):
    bot = FakeBot(db)

    async def get_player(tag):
        await asyncio.sleep(30)  # coc.py retrying a failing API inside its own semaphore

    bot.coc = NS(get_player=get_player)
    c = views.scoring.Candidate("#U", "U", 15)
    loop = asyncio.get_running_loop()
    start = loop.time()
    assert await views.fill_missing_strength(bot, [c], timeout=0.05) == 0
    assert loop.time() - start < 1 and c.hero_pct is None
    assert views.STRENGTH_LOOKUP_SECONDS <= 10


async def test_fill_missing_strength_survives_api_errors(db):  # Review Focus 5
    bot = FakeBot(db)

    async def get_player(tag):
        raise coc.HTTPException()

    bot.coc = NS(get_player=get_player)
    S = views.scoring
    c = S.Candidate("#U", "U", 15)
    assert await views.fill_missing_strength(bot, [c]) == 0
    assert c.hero_pct is None and c.rushed_pct is None
    now = datetime(2026, 11, 7, tzinfo=UTC)
    weights = {f: (100 if f == "strength" else 0) for f in S.FACTORS}
    pool = [c, S.Candidate("#T", "T", 17, hero_pct=1.0, rushed_pct=0.0)]
    s = next(x for x in S.score_candidates(pool, {}, now, weights, roster_clan_tag="#C", clan_tracked=False)
             if x.candidate.tag == "#U")  # fmt: skip
    assert s.parts["strength"] == pytest.approx(0.4 * 0 + 0.4 * 0.5 + 0.2 * 0.5)  # TH part, neutral rest


async def test_suggest_with_a_scoring_choice_does_not_save_it(db, monkeypatch):
    from clashhero.repos.roster_weights import ScoringSetting, encode, read_text

    for tag in ("#A", "#B"):
        await add_player(db, tag, link=7)
    rid = await make(db, max_members=10)
    custom = ScoringSetting("cwl_first", read_text("CWL: 50\nWar: 50"))
    await repo.set_scoring(db, rid, custom)
    before = (await repo.get_roster(db, rid))["scoring_weights"]
    cog = cog_mod.Rosters(FakeBot(db))
    monkeypatch.setattr(cog_mod, "has_permission", manager_permission)
    it = FakeInteraction(cog.bot)
    choice = discord.app_commands.Choice(name="Ranked first", value="legends")
    await cog.suggest.callback(cog, it, str(rid), preset=choice)
    (content, kw) = it.followup.sent[-1]
    how = kw["embeds"][-1].fields[0].value
    assert "Ranked first" in how and "Custom" not in how
    assert (await repo.get_roster(db, rid))["scoring_weights"] == before == encode(custom.weights)
    await cog.suggest.callback(cog, it, str(rid))
    assert "Custom (from CWL first)" in it.followup.sent[-1][1]["embeds"][-1].fields[0].value


async def manager_permission(interaction, scope="bot"):
    return True


async def test_suggest_hides_the_scoring_from_members(db):
    from clashhero.repos.roster_weights import describe, preset_setting

    for tag in ("#A", "#B"):
        await add_player(db, tag, link=7)
    rid = await make(db, max_members=10)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)  # not a roster manager
    await cog.suggest.callback(cog, it, str(rid))
    kw = it.followup.sent[-1][1]
    how = kw["embeds"][-1].fields[0].value
    assert "CWL first" not in how and describe(preset_setting("cwl_first").weights) not in how
    assert "roster managers" in how
    assert kw.get("view") is None  # no Why? breakdowns either


async def test_suggest_why_menu_answers_privately(db, monkeypatch):
    for tag in ("#A", "#B"):
        await add_player(db, tag, link=7)
    rid = await make(db, max_members=10)
    await all_sign_up(db, rid)
    monkeypatch.setattr(cog_mod, "has_permission", manager_permission)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    await cog.suggest.callback(cog, it, str(rid))
    view = it.followup.sent[-1][1]["view"]
    (why,) = [c for c in view.children if isinstance(c, discord.ui.Select)]
    assert [o.value for o in why.options] == ["#A", "#B"] and why.placeholder == "Why? Pick a player"
    pick = FakeInteraction(cog.bot)
    why._values = ["#B"]
    await why.callback(pick)
    kw = pick.response.last("send")
    assert kw["ephemeral"] is True and "B" in kw["embed"].title and "Strength" in kw["embed"].description
    assert it.original_edits == []  # the suggestion itself isn't edited

    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)  # a roster manager
    applying = FakeInteraction(cog.bot)
    await cog.suggest.callback(cog, applying, str(rid), apply=True)
    question = applying.followup.sent[-1][1]
    assert buttons(question["view"]) == ["Apply lineup", "Back"]
    assert any(isinstance(c, discord.ui.Select) for c in question["view"].children)
    assert question["embeds"][-1].description.startswith("Apply this lineup to **CWL**?")


def buttons(view) -> list[str]:
    return [c.label for c in view.children if isinstance(c, discord.ui.Button)]


async def click(view, label, bot):
    """Press the view's button with this label; returns the interaction."""
    it = FakeInteraction(bot)
    button = next(c for c in view.children if getattr(c, "label", None) == label)
    await button.callback(it)
    return it


async def all_sign_up(db, rid):
    """Whoever is in the clan and not on the roster yet signs up for all days."""
    there, gid = await lineup(db, rid), (await group_ids(db, rid)).get("Available all 7 days")
    for p in await db.fetchall("SELECT player_tag, name FROM players WHERE clan_tag = '#C' ORDER BY rowid"):
        if p["player_tag"] not in there:
            await repo.add_member(
                db,
                rid,
                p["player_tag"],
                user_id=None,
                group_id=gid,
                name=p["name"],
                town_hall=16,
                heroes_total=1,
            )


async def suggested(db, monkeypatch, *, everyone=True, **options):
    """``/roster suggest`` run by a roster manager: (roster id, the cog, the reply's arguments).
    ``everyone``: the whole clan has signed up by then."""
    monkeypatch.setattr(cog_mod, "has_permission", manager_permission)
    rid = await db.fetchval("SELECT MAX(id) FROM rosters", ())
    if everyone:
        await all_sign_up(db, rid)
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    await cog.suggest.callback(cog, it, str(rid), **options)
    return rid, cog, it.followup.sent[-1][1]


async def test_only_who_signed_up_is_suggested(db, monkeypatch):
    """The clan's best player may not want to play: whoever isn't on the roster isn't mentioned at all."""
    rid = await make(db)
    await best_first(db, "Ace", "Bo", "Cy")
    await place(db, rid, Bo="Available all 7 days", Cy="Not participating")
    _, _, reply = await suggested(db, monkeypatch, everyone=False)
    text = "\n".join(text_of(e) for e in reply["embeds"])
    assert "**1** player to choose from" in text and "**Confirmed** · 1 of 15" in text
    assert "Bo" in text and "Cy" in text and "Ace" not in text


async def test_an_empty_roster_has_nobody_to_suggest(db, monkeypatch):
    await make(db)
    await best_first(db, "Ace")
    _, _, reply = await suggested(db, monkeypatch, everyone=False)
    assert "Nobody has signed up yet." in text_of(reply["embeds"][0])
    assert buttons(reply["view"]) == [WEIGHTS]  # nothing to apply or to post


async def test_applying_a_lineup_never_adds_anybody(db, monkeypatch, still_manager):
    """Bo opts out while the suggestion is open: neither the question nor Apply brings them back."""
    rid = await make(db)
    await best_first(db, "Ace", "Bo")
    await place(db, rid, Ace="Available all 7 days", Bo="Available all 7 days")
    _, cog, reply = await suggested(db, monkeypatch, size=2)
    await repo.remove_member(db, rid, "#BO")
    asked = (await click(reply["view"], "Apply lineup", cog.bot)).response.last("edit")["embeds"][-1]
    assert "**1** → Confirmed" in asked.description
    assert "No longer on the roster, so left out: **Bo**" in asked.description
    done = (await click(reply["view"], "Apply lineup", cog.bot)).original_edits[-1]["embeds"][-1]
    assert await lineup(db, rid) == {"#ACE": "Confirmed"}
    assert "Not moved:" in done.description and "Bo" in done.description


async def lineup(db, rid):
    return {m["player_tag"]: m["group_name"] for m in await repo.list_members(db, rid)}


async def best_first(db, *names):
    """Players who can be picked, the best first: Ace is #ACE."""
    for i, name in enumerate(names):
        await add_player(db, f"#{name.upper()}", link=7, name=name, th=17 - i)


async def place(db, rid, **groups):
    """Put players on the roster: Ace="Confirmed". Whoever is on it already changes groups."""
    ids = await group_ids(db, rid)
    for name, group in groups.items():
        await repo.set_member_group(db, rid, f"#{name.upper()}", ids[group], by_manager=False)
        await repo.add_member(
            db,
            rid,
            f"#{name.upper()}",
            user_id=7,
            group_id=ids[group],
            name=name,
            town_hall=16,
            heroes_total=1,
        )


async def apply_lineup(view, bot) -> tuple[list[str], list[str]]:
    """Press Apply lineup and confirm it: the lines of the question and of the result."""
    asked = (await click(view, "Apply lineup", bot)).response.last("edit")
    done = (await click(view, "Apply lineup", bot)).original_edits[-1]
    question, result = (message["embeds"][-1].description.split("\n") for message in (asked, done))
    return question, result


async def test_a_suggestion_is_applied_with_its_button(db, monkeypatch, still_manager):
    for tag in ("#A", "#B"):
        await add_player(db, tag, link=7)
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    view, suggestion = first["view"], first["embeds"]
    assert buttons(view) == PAGE
    rows = {(type(c).__name__, c.row) for c in view.children if c.row is not None}
    assert rows == {("Button", 3)}  # below up to three "Why?" menus

    asked = (await click(view, "Apply lineup", cog.bot)).response.last("edit")  # the same message
    assert asked["embeds"][:-1] == suggestion  # the question stands below it, next to the buttons
    assert asked["embeds"][-1].description.startswith("Apply this lineup to **CWL**?\n**2** → Confirmed")
    assert buttons(asked["view"]) == ["Apply lineup", "Back"]
    assert set((await lineup(db, rid)).values()) == {"Available all 7 days"}  # not before the answer

    back = (await click(asked["view"], "Back", cog.bot)).response.last("edit")
    assert back["embeds"] == suggestion and buttons(back["view"]) == PAGE

    await click(back["view"], "Apply lineup", cog.bot)
    done = await click(back["view"], "Apply lineup", cog.bot)
    assert await lineup(db, rid) == {"#A": "Confirmed", "#B": "Confirmed"}
    working = done.response.last("edit")
    assert working["view"] is None and working["embeds"][-1].description == "Applying to **CWL**…"
    (result,) = done.original_edits
    assert result["embeds"][:-1] == suggestion
    assert result["embeds"][-1].description.split("\n")[0] == "✅ Applied to **CWL**: **2** Confirmed."
    assert done.followup.sent == []  # one message, which says it once


SHARE, WEIGHTS = "Post for everyone here", "Change weights"
PAGE = ["Apply lineup", SHARE, WEIGHTS]


async def share(view, bot, here, *, user_id=7, rights=None):
    """Press the button that posts the suggestion in the channel ``here``, where the command was run."""
    bot.channels[here.id] = here
    it = FakeInteraction(bot, user_id, channel=here, message=NS(id=1))
    it.app_permissions = rights or it.app_permissions
    await next(c for c in view.children if getattr(c, "label", None) == SHARE).callback(it)
    return it


def all_text(message) -> str:
    return "\n".join(str(e.to_dict()) for e in message["embeds"])


async def test_a_suggestion_can_be_posted_for_everyone(db, monkeypatch, still_manager):
    """Only the leader sees it until they press the button. Everyone then gets what a member would see."""
    await best_first(db, "Ace", "Bo")
    await add_player(db, "#LOOSE", name="Loose")  # not linked to a Discord user
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    before, here = await lineup(db, rid), FakeChannel(99)
    assert first["ephemeral"] and buttons(first["view"]) == PAGE
    it = await share(first["view"], cog.bot, here)
    ((_, posted),) = here.sent
    public, private = all_text(posted), all_text(first)
    assert all(name in public for name in ("Ace", "Bo", "Loose", "Only a suggestion"))
    for leaders_only in ("CWL first", LINK_HINT.split("\n")[0]):
        assert leaders_only in private and leaders_only not in public
    assert "view" not in posted and await lineup(db, rid) == before  # nothing to press, nothing applied
    ((_, answer),) = it.followup.sent
    assert answer["ephemeral"] and "everyone in this channel" in answer["embed"].description
    left = it.original_edits[-1]["view"]  # the leader can still apply it, but not post it twice
    assert [(c.label, c.disabled) for c in left.children if isinstance(c, discord.ui.Button)] == [
        ("Apply lineup", False),
        (SHARE, True),
        (WEIGHTS, False),
    ]
    again = await share(left, cog.bot, here)
    assert len(here.sent) == 1 and again.followup.sent == []


async def test_a_member_cant_post_a_suggestion_for_everyone(db, monkeypatch, roster_managers):
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    monkeypatch.setattr(cog_mod, "has_permission", checks.has_permission)
    member = FakeInteraction(cog.bot, 8)
    await cog.suggest.callback(cog, member, str(rid))
    ((_, reply),) = member.followup.sent
    assert reply["ephemeral"] and "view" not in reply  # they see it alone, without buttons
    here = FakeChannel(99)
    with pytest.raises(MissingManagerRole):
        await share(first["view"], cog.bot, here, user_id=8)
    assert here.sent == []


async def test_the_leader_sees_a_changed_suggestion_before_everyone_does(db, monkeypatch, still_manager):
    """Ace opts out while it's open: nobody who isn't signed up is ever named in the post."""
    await best_first(db, "Ace", "Bo", "Cy")
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch, size=2, substitutes=0)
    await repo.remove_member(db, rid, "#ACE")
    here = FakeChannel(99)
    it = await share(first["view"], cog.bot, here)
    page = it.original_edits[-1]
    text = all_text(page)
    assert here.sent == [] and "Nothing was posted: the suggestion has changed" in text and "Ace" not in text
    assert buttons(page["view"]) == PAGE
    await share(page["view"], cog.bot, here)
    ((_, posted),) = here.sent
    assert "Ace" not in all_text(posted) and "Bo" in all_text(posted) and "Cy" in all_text(posted)
    await apply_lineup(page["view"], cog.bot)  # and it's the new one that can be applied
    assert await lineup(db, rid) == {"#BO": "Confirmed", "#CY": "Confirmed"}


async def test_a_suggestion_nobody_is_left_in_isnt_posted(db, monkeypatch, still_manager):
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    await repo.remove_member(db, rid, "#ACE")
    here = FakeChannel(99)
    page = (await share(first["view"], cog.bot, here)).original_edits[-1]
    assert here.sent == [] and "Nobody has signed up yet." in all_text(page)
    assert buttons(page["view"]) == [WEIGHTS]


async def test_a_suggestion_that_cant_be_posted_says_why(db, monkeypatch, still_manager):
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    _, cog, first = await suggested(db, monkeypatch)
    here = FakeChannel(99)
    with pytest.raises(ResolveError, match="I can't post here"):
        await share(first["view"], cog.bot, here, rights=discord.Permissions(view_channel=True))
    assert here.sent == []
    await share(first["view"], cog.bot, here)  # it can be pressed again
    assert len(here.sent) == 1


async def test_a_double_press_posts_a_suggestion_once(db, monkeypatch, still_manager):
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    _, cog, first = await suggested(db, monkeypatch)
    here = FakeChannel(99)
    await asyncio.gather(share(first["view"], cog.bot, here), share(first["view"], cog.bot, here))
    assert len(here.sent) == 1


async def weigh(view, bot, text, label=WEIGHTS):
    """Press the button that opens the form with all weights and send it with ``text``."""
    form = (await click(view, label, bot)).response.last("modal")["modal"]
    before, form.box._value = form.box.default, text
    it = FakeInteraction(bot)
    await form.on_submit(it)
    return before, it


async def test_a_suggestion_looks_at_the_ranked_weeks_asked_for(db, monkeypatch, still_manager):
    """Ace's only ranked attack is ten days old: it counts in the usual four weeks, but not in one."""
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    day = legend_day_id(datetime.now(UTC) - timedelta(days=10))
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type, stars, destruction) "
        "VALUES ('#ACE', ?, 's', 'attack', 40, 5000, ?, 'legend', 3, 100)",
        (day, f"{day}T10:00:00+00:00"),
    )

    def seen(page):
        (ace,) = page["view"].suggestion.ranked
        return ace.history.ranked_total.count, all_text(page), page["view"].breakdown("#ACE").description

    _, cog, usual = await suggested(db, monkeypatch)
    count, table, why = seen(usual)
    assert count == 1 and "ranked attacks of the last 4 weeks, without today" in table
    assert "ranked attacks: last 4 weeks" in why
    _, cog, one = await suggested(db, monkeypatch, ranked_weeks=1)
    count, table, why = seen(one)
    assert count == 0 and "ranked attacks of the last 7 days, without today" in table
    assert "ranked attacks: last 7 days" in why
    _, sent = await weigh(one["view"], cog.bot, "Ranked: 100")
    assert "of the last 7 days, without today" in all_text(sent.original_edits[-1])  # still the same options


async def test_ranked_weeks_of_recent_signups_are_looked_up_in_the_background(db):
    rid = await make(db)
    await best_first(db, "Ace", "Bo", "Cy")
    await place(db, rid, Ace="Available all 7 days", Bo="Available all 7 days", Cy="Not participating")
    calls, now = [], datetime(2026, 12, 30, 12, tzinfo=UTC)
    for tag, signed_up in (("#ACE", "2026-12-20 08:00:00"), ("#BO", "2026-10-20 08:00:00")):
        await db.execute("UPDATE roster_members SET signed_up_at = ? WHERE player_tag = ?", (signed_up, tag))

    class Lookup:
        async def fill_gaps(self, tags, weeks, now, *, limit):
            calls.append((tags, weeks, limit))
            return 0

    bot = FakeBot(db)
    bot.clash_ready, bot.collector, bot.ranked_lookup = True, NS(in_maintenance=False), Lookup()
    cog = cog_mod.Rosters(bot)
    await cog.look_up_ranked(now)
    assert calls == [(["#ACE"], 4, cog_mod.LOOK_UP_AT_ONCE)]
    bot.collector.in_maintenance = True
    await cog.look_up_ranked(now)
    bot.collector.in_maintenance, bot.clash_ready = False, False  # not signed in yet
    await cog.look_up_ranked(now)
    bot.clash_ready = True
    for hour, minute in ((5, 0), (5, 55)):  # the ranks at the reset come first
        await cog.look_up_ranked(now.replace(hour=hour, minute=minute))
    assert len(calls) == 1
    await cog.look_up_ranked(now.replace(hour=6))
    assert len(calls) == 2


async def test_all_weights_can_be_typed_on_the_suggestion(db, monkeypatch, still_manager):
    """Ace has the higher Town Hall, Bo the Legend attacks: with other weights they change places."""
    await best_first(db, "Ace", "Bo")
    for tag, league in (("#ACE", "Titan League 27"), ("#BO", "Legend League I")):
        await db.execute("UPDATE players SET league = ? WHERE player_tag = ?", (league, tag))
    await db.execute(
        "INSERT INTO legend_events (player_tag, legend_day, season_id, kind, trophies, trophies_after, "
        "occurred_at, battle_type, stars, destruction) "
        "VALUES ('#BO', ?, 's', 'attack', 40, 5040, 'x', 'legend', 3, 100)",
        (legend_day_id(datetime.now(UTC) - timedelta(days=1)),),
    )
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch, size=1, substitutes=0)
    assert [s.candidate.name for s in first["view"].suggestion.picked.confirmed] == ["Ace"]
    before, it = await weigh(first["view"], cog.bot, "Legend: 200\nStrength: 50")
    assert before.split("\n")[:3] == ["CWL: 35", "War: 25", "Strength: 20"]  # the form starts as it is now
    page = it.original_edits[-1]
    assert [s.candidate.name for s in page["view"].suggestion.picked.confirmed] == ["Bo"]
    assert "Strength 20% · Ranked 80%" in page["embeds"][-1].description and buttons(page["view"]) == PAGE
    assert "Strength 20% · Ranked 80%" in all_text({"embeds": page["embeds"][:-1]})  # how the score works
    _, _, again = await suggested(db, monkeypatch, size=1, substitutes=0)  # the roster keeps them
    assert [s.candidate.name for s in again["view"].suggestion.picked.confirmed] == ["Bo"]
    assert (await weigh(page["view"], cog.bot, "CWL: 100"))[0].split("\n")[4] == "Ranked: 80"


async def test_the_weights_can_be_set_before_anybody_signs_up(db, monkeypatch, still_manager):
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    assert "Nobody has signed up yet." in all_text(first) and buttons(first["view"]) == [WEIGHTS]
    page = (await weigh(first["view"], cog.bot, "CWL: 60\nWar: 40"))[1].original_edits[-1]
    assert page["embeds"][-1].description.startswith("✅ Saved for **CWL**:")
    assert '"cwl": 60, "war": 40' in (await repo.get_roster(db, rid))["scoring_weights"]
    _, _, asked = await suggested(db, monkeypatch, apply=True)  # there's nothing to apply
    assert buttons(asked["view"]) == [WEIGHTS]


async def test_changed_weights_are_in_the_roster_log(db, monkeypatch, still_manager):
    logged = []

    async def log_change(bot, guild, roster, actor, verb, names):
        logged.append((roster["name"], actor.id, verb, names))

    monkeypatch.setattr(views, "_log_change", log_change)
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    _, cog, first = await suggested(db, monkeypatch)
    _, it = await weigh(first["view"], cog.bot, "CWL: 60\nWar: 40")
    entry = ("CWL", 7, "scoring changed", ["Custom (from CWL first) · CWL 60% · War 40%"])
    assert logged == [entry]
    await weigh(it.original_edits[-1]["view"], cog.bot, "War: 40\nCWL: 60")  # the same again
    assert logged == [entry]


async def test_weights_that_cant_be_read_change_nothing(db, monkeypatch, still_manager):
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    with pytest.raises(ResolveError, match="Speed: 5.*Nothing was changed"):
        await weigh(first["view"], cog.bot, "CWL: 95\nSpeed: 5")
    assert (await repo.get_roster(db, rid))["scoring_weights"] is None


async def test_only_roster_managers_can_change_the_weights(db, monkeypatch, roster_managers):
    await best_first(db, "Ace")
    await make(db, max_members=10, category="cwl")
    rid, cog, first = await suggested(db, monkeypatch)
    form = (await click(first["view"], WEIGHTS, cog.bot)).response.last("modal")["modal"]
    roster_managers.clear()  # while the form is open
    with pytest.raises(MissingManagerRole):
        await click(first["view"], WEIGHTS, cog.bot)
    form.box._value = "CWL: 100"
    with pytest.raises(MissingManagerRole):
        await form.on_submit(FakeInteraction(cog.bot))
    assert (await repo.get_roster(db, rid))["scoring_weights"] is None


async def test_each_press_of_apply_needs_a_roster_manager(db, monkeypatch):
    await add_player(db, "#A", link=7)
    await make(db, max_members=10)

    async def refused(interaction, scope="bot"):
        raise MissingManagerRole(scope)

    rid, cog, first = await suggested(db, monkeypatch)
    monkeypatch.setattr(cog_mod, "require", refused)
    with pytest.raises(MissingManagerRole):
        await click(first["view"], "Apply lineup", cog.bot)

    async def allowed(interaction, scope="bot"):
        return None

    monkeypatch.setattr(cog_mod, "require", allowed)
    await click(first["view"], "Apply lineup", cog.bot)
    monkeypatch.setattr(cog_mod, "require", refused)
    with pytest.raises(MissingManagerRole):
        await click(first["view"], "Apply lineup", cog.bot)
    assert await lineup(db, rid) == {"#A": "Available all 7 days"}


async def test_the_question_names_who_only_offered_to_sub(db, monkeypatch, still_manager):
    """Ace and Bo are the best, but backups. Only one of them is needed to fill the team."""
    for i, name in enumerate(("Ace", "Bo", "Cy", "Dee", "Eve", "Finn")):
        await add_player(db, f"#{name.upper()}", link=7, name=name, heroes=400 - 20 * i, th=17 - i // 2)
    rid = await make(db, max_members=6, category="cwl")
    g = await group_ids(db, rid)
    groups = {
        "#ACE": "Available to sub",
        "#BO": "Available to sub",
        "#CY": "Not participating",
        "#DEE": "Not participating",
        "#EVE": "Available all 7 days",
        "#FINN": "Confirmed",
    }
    for tag, group in groups.items():
        await repo.add_member(
            db, rid, tag, user_id=7, group_id=g[group], name=tag, town_hall=16, heroes_total=1
        )
    _, cog, first = await suggested(db, monkeypatch, size=3, substitutes=1)
    asked = (await click(first["view"], "Apply lineup", cog.bot)).response.last("edit")
    assert asked["embeds"][-1].description.split("\n") == [
        "Apply this lineup to **CWL**?",
        "**3** → Confirmed · **1** → Substitutes",
        "",
        "🔁 **1** for Confirmed signed up as backup: **Ace**",
        "-# Nobody is removed, and locked players stay where they are.",
    ]


async def test_everybody_who_leaves_confirmed_is_named(db, monkeypatch, still_manager, moves):
    """Better players have signed up for the war since Cy and Dee were confirmed: Cy is a substitute now and
    Dee isn't picked at all, but both lose their place."""
    await best_first(db, "Ace", "Bo", "Cy", "Dee")
    rid = await make(db, max_members=6, category="war")
    await place(db, rid, Cy="Confirmed", Dee="Confirmed")
    _, cog, first = await suggested(db, monkeypatch, size=2, substitutes=1)
    question, result = await apply_lineup(first["view"], cog.bot)
    assert await lineup(db, rid) == {
        "#ACE": "Confirmed",
        "#BO": "Confirmed",
        "#CY": "Substitute",
        "#DEE": "Substitute",
    }
    down = arrow("down")
    assert f"{down} **2** move from Confirmed to Substitute: **Cy**, **Dee**" in question
    assert f"{down} From Confirmed to Substitute: **Cy**, **Dee**" in result
    up = [(name, "", "Confirmed") for name in ("Ace", "Bo")]
    assert moves == [  # nobody twice
        [*up, ("Cy", "Confirmed", "Substitute")],
        [("Dee", "Confirmed", "Substitute")],
    ]


async def test_a_changed_mind_is_respected_when_a_lineup_is_applied(db, monkeypatch, still_manager):
    """A suggestion can be some minutes old when it's applied. Since then Ace has said no and a leader has
    locked Bo where he is: the question already counts without them."""
    await best_first(db, "Ace", "Bo", "Cy")
    rid = await make(db, max_members=10, category="cwl")
    _, cog, first = await suggested(db, monkeypatch)
    await place(db, rid, Ace="Not participating", Bo="Available to sub")
    await repo.set_locked(db, rid, "#BO", True)
    question, result = await apply_lineup(first["view"], cog.bot)
    assert await lineup(db, rid) == {
        "#ACE": "Not participating",
        "#BO": "Available to sub",
        "#CY": "Confirmed",
    }
    why = [
        "**Ace** (`#ACE`): signed up as not participating.",
        "**Bo** (`#BO`): locked in Available to sub.",
    ]
    assert question == [
        "Apply this lineup to **CWL**?",
        "**1** → Confirmed",
        "**2** stay where they are:",
        *why,
        "",
        "-# Nobody is removed, and locked players stay where they are.",
    ]
    assert result[0] == "✅ Applied to **CWL**: **1** Confirmed." and result[-3:] == ["Not moved:", *why]


async def test_a_question_has_no_numbers_when_nobody_would_go_anywhere(db, monkeypatch, still_manager):
    await best_first(db, "Ace")
    rid = await make(db, max_members=10, category="cwl")
    _, cog, first = await suggested(db, monkeypatch)
    await place(db, rid, Ace="Not participating")
    question, result = await apply_lineup(first["view"], cog.bot)
    why = "**Ace** (`#ACE`): signed up as not participating."
    assert question[:4] == ["Apply this lineup to **CWL**?", "**1** stays where they are:", why, ""]
    assert result == ["❌ Nothing changed on **CWL**.", "", "Not moved:", why]


async def test_a_lineup_goes_by_the_names_of_the_rosters_groups(db, monkeypatch, still_manager):
    await best_first(db, "Ace", "Bo", "Cy", "Dee")
    rid = await make(db, max_members=6, category="cwl")
    await place(db, rid, Ace="Available to sub", Cy="Confirmed")
    ids = await group_ids(db, rid)
    await repo.rename_group(db, ids["Confirmed"], "Line_up")
    await repo.rename_group(db, ids["Substitutes"], "Bench")
    await repo.delete_group(db, ids["Rotators"])
    await repo.create_group(db, rid, "Rotation", managers_only=True)
    _, cog, first = await suggested(db, monkeypatch, size=1, substitutes=1)
    question, result = await apply_lineup(first["view"], cog.bot)
    placed = {"#ACE": "Bench", "#BO": "Line_up", "#CY": "Rotation", "#DEE": "Available all 7 days"}
    assert await lineup(db, rid) == placed
    assert question[1:] == [
        "**1** → Line\\_up · **1** → Rotation · **1** → Bench",
        "",
        f"{arrow('down')} **1** moves from Line\\_up to Rotation: **Cy**",
        "-# Nobody is removed, and locked players stay where they are.",
    ]
    assert result[0] == "✅ Applied to **CWL**: **1** Line\\_up, **1** Rotation, **1** Bench."
    assert result[-1] == f"{arrow('down')} From Line\\_up to Rotation: **Cy**"


async def test_a_lineup_that_goes_to_one_group_has_one_number(db, monkeypatch, still_manager, moves):
    """Without a group called Confirmed the team goes to Substitutes too: nobody moves up or down there."""
    await best_first(db, "Ace", "Bo", "Cy", "Dee")
    rid = await make(db, max_members=6, category="cwl")
    await repo.delete_group(db, (await group_ids(db, rid))["Confirmed"])
    await place(db, rid, Ace="Available to sub", Dee="Available all 7 days")
    await place(db, rid, Dee="Substitutes")
    options = {"size": 3, "rotators": 0, "substitutes": 1}
    _, cog, first = await suggested(db, monkeypatch, **options)
    question, result = await apply_lineup(first["view"], cog.bot)
    assert set((await lineup(db, rid)).values()) == {"Substitutes"}
    assert question[1:] == [
        "**4** → Substitutes",
        "",
        "-# Nobody is removed, and locked players stay where they are.",
    ]
    assert result == ["✅ Applied to **CWL**: **4** Substitutes."]
    others = [(name, "Available all 7 days", "Substitutes") for name in ("Bo", "Cy")]
    assert moves == [[*others, ("Ace", "Available to sub", "Substitutes")]]  # Dee was there already
    _, cog, first = await suggested(db, monkeypatch, **options)
    assert (await apply_lineup(first["view"], cog.bot))[1] == ["✅ **CWL** already has this lineup."]


async def test_the_question_names_a_group_that_is_still_to_be_made(db, monkeypatch, still_manager):
    await best_first(db, "Ace", "Bo", "Cy")
    rid = await make(db, max_members=6, category="cwl")
    for gid in (await group_ids(db, rid)).values():
        await repo.delete_group(db, gid)
    _, cog, first = await suggested(db, monkeypatch, size=2, substitutes=1)
    question, result = await apply_lineup(first["view"], cog.bot)
    assert question[1] == "**2** → Confirmed · **1** → Rotators"
    assert result[0] == "✅ Applied to **CWL**: **2** Confirmed, **1** Rotators."
    assert await lineup(db, rid) == {"#ACE": "Confirmed", "#BO": "Confirmed", "#CY": "Rotators"}


async def test_applying_to_a_roster_that_is_gone_or_fails_says_so(db, monkeypatch, still_manager):
    await add_player(db, "#A", link=7)
    await make(db, max_members=10)
    rid, cog, first = await suggested(db, monkeypatch)
    await click(first["view"], "Apply lineup", cog.bot)

    async def broken(*args, **kw):
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr(views, "apply_suggestion", broken)
        failed = await click(first["view"], "Apply lineup", cog.bot)
    assert "Something went wrong" in failed.original_edits[-1]["embeds"][-1].description

    _, cog, first = await suggested(db, monkeypatch)
    await repo.delete_roster(db, rid)
    gone = (await click(first["view"], "Apply lineup", cog.bot)).response.last("edit")
    assert gone["view"] is None and gone["embeds"][-1].description == "❌ That roster no longer exists."


def test_a_question_always_fits_below_a_suggestion():
    def embeds(text, notes):
        e = discord.Embed(title="Suggested lineup", description="x" * text)
        return [e.add_field(name="How the score works", value="y" * notes)]

    question = discord.Embed(description="z" * 900)
    small, notes, big = embeds(3000, 500), embeds(4090, 1000), [*embeds(4090, 10), *embeds(1700, 10)]
    assert views.below_suggestion(small, question) == [*small, question]
    shorter = views.below_suggestion(notes, question)  # the notes make room, the lineup stays
    assert [e.description for e in shorter] == ["x" * 4090, "z" * 900] and not shorter[0].fields
    assert notes[0].fields  # a copy: Back shows them again
    assert views.below_suggestion(big, question) == [question]


async def cwl_stars_behind_why(db, now):
    """The CWL stars /roster suggest lists behind "Why?" with cwl_seasons:1. Only December's CWL is on
    record, with #A in the lineup; both won 15 stars that month, and #B 6 more in January."""
    from clashhero.repos import cwl_stars
    from clashhero.repos.roster_weights import preset_setting

    for tag, january in (("#A", 40), ("#B", 46)):
        await add_player(db, tag, link=7)
        marks = (("2026-11-20", 25), ("2026-12-20", 40), ("2027-01-02", january), ("2027-02-01", january))
        for seen, value in marks:
            if (at := datetime.fromisoformat(f"{seen}T00:00+00:00")) <= now:
                await cwl_stars.record(db, tag, value, at)
    war = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, cwl_season, state, preparation_start) "
        "VALUES ('#2PP', 'cwl', '2026-12', 'warEnded', '2026-12-02T09:00:00+00:00')"
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, '#A', 'A', 0)", (war,)
    )
    roster = await repo.get_roster(db, await make(db, max_members=10))
    await all_sign_up(db, roster["id"])
    result = await views.build_suggestion(
        FakeBot(db),
        roster,
        size=5,
        substitutes=0,
        cwl_seasons=1,
        setting=preset_setting("cwl_first"),
        now=now,
    )
    return result.elsewhere


@pytest.mark.parametrize(
    "now, stars",
    [
        # December's CWL counts for both; January's only for who has stars in it already
        (datetime(2027, 1, 3, 6, tzinfo=UTC), {"#A": ["2026-12"], "#B": ["2027-01", "2026-12"]}),
        # over: no stars means #A didn't play it
        (datetime(2027, 1, 20, tzinfo=UTC), {"#A": ["2027-01", "2026-12"], "#B": ["2027-01", "2026-12"]}),
    ],
)
async def test_a_cwl_nobody_could_have_stars_in_yet_isnt_listed_as_none(db, now, stars):
    listed = await cwl_stars_behind_why(db, now)
    assert {t: [month for month, _ in found] for t, found in listed.items()} == stars


async def test_stars_from_a_cwl_we_have_no_lineup_of_are_listed(db):
    """January was played in a clan the bot doesn't follow: only the in-game achievement knows."""
    listed = await cwl_stars_behind_why(db, datetime(2027, 2, 1, 9, tzinfo=UTC))
    assert listed["#B"] == [("2027-01", 6), ("2026-12", 15)]


async def test_a_suggestion_takes_the_league_that_was_read_last(db):
    """It counts for players without ranked attacks. The bot only keeps reading players it follows; the
    look-up of ranked weeks reads everybody on the roster."""
    from clashhero.repos import ranked_weeks
    from clashhero.repos.roster_weights import preset_setting

    now, top, low = datetime(2026, 12, 30, 12, tzinfo=UTC), "Legend League I", "Electro League 33"

    class Lookup:
        async def fill_gaps(self, tags, weeks, now):
            for tag in tags:
                await ranked_weeks.save_attacks(db, tag, {"2026-12-28": ranked_weeks.Week(top, ())}, now)
            return 0

    for tag, read_at in (("#LEFT", "2026-10-01T12:00:00+00:00"), ("#HERE", "2026-12-30T12:01:00+00:00")):
        await add_player(db, tag)
        await db.execute(
            "UPDATE players SET league = ?, hero_pct = 1, updated_at = ? WHERE player_tag = ?",
            (low, read_at, tag),
        )
    roster = await repo.get_roster(db, await make(db, allow_unlinked=True))
    await place(db, roster["id"], Left="Confirmed", Here="Confirmed", New="Confirmed")
    bot = FakeBot(db)
    bot.ranked_lookup = Lookup()
    legends = preset_setting("legends")
    s = await views.build_suggestion(
        bot, roster, size=5, substitutes=0, cwl_seasons=1, setting=legends, now=now
    )
    assert {x.candidate.tag: x.candidate.league for x in s.ranked} == {
        "#LEFT": top,
        "#HERE": low,
        "#NEW": top,
    }


async def test_create_and_edit_take_a_scoring_preset(db):
    from clashhero.repos.roster_weights import scoring_setting

    await db.add_guild_clan(1, "#2PP")
    cog = cog_mod.Rosters(FakeBot(db))
    it = FakeInteraction(cog.bot)
    legends = discord.app_commands.Choice(name="Ranked first", value="legends")
    await cog.create.callback(cog, it, "#2PP", "Top", preset=legends)
    assert "Scoring · Ranked first" in it.response.last("send")["embed"].description
    top = await repo.get_roster_by_name(db, 1, "Top")
    assert scoring_setting(top).preset == "legends"
    it = FakeInteraction(cog.bot)
    await cog.create.callback(cog, it, "#2PP", "Main")
    assert "Scoring · CWL first" in it.response.last("send")["embed"].description

    it = FakeInteraction(cog.bot)
    strength = discord.app_commands.Choice(name="Strength first", value="strength_first")
    await cog.edit.callback(cog, it, str(top["id"]), preset=strength)
    assert "Scoring: **Ranked first** → **Strength first**" in it.followup.sent[-1][1]["embed"].description
    assert scoring_setting(await repo.get_roster(db, top["id"])).label == "Strength first"


async def test_a_roster_role_the_bot_cant_give_is_refused(db):
    """Players would read "Signed up" and never get the role."""
    await db.add_guild_clan(1, "#2PP")
    cog = cog_mod.Rosters(FakeBot(db))
    server = Server()
    leader = server.get_role(LEADER)  # above the bot's own role
    with pytest.raises(ResolveError, match="above my own role"):
        await cog.create.callback(
            cog, FakeInteraction(cog.bot, guild=server), "#2PP", "Main", roster_role=leader
        )
    assert await repo.get_roster_by_name(db, 1, "Main") is None
    rid = await make(db, "Main")
    with pytest.raises(ResolveError, match="above my own role"):
        await cog.edit.callback(cog, FakeInteraction(cog.bot, guild=server), str(rid), roster_role=leader)
    assert (await repo.get_roster(db, rid))["role_id"] is None


async def test_manage_lock_and_unlock(db, monkeypatch):
    logs, active = [], []

    async def fake_log(bot, guild, roster, actor, verb, names, **groups):
        assert active[-1].response.last("defer") is not None  # answered before the server log
        logs.append((verb, list(names)))

    monkeypatch.setattr(views, "_log_change", fake_log)
    await add_player(db, "#2PP", link=7, name="Ace")
    await add_player(db, "#2QQ", link=8)
    rid = await make(db, max_members=10)
    g = await group_ids(db, rid)
    await repo.add_member(
        db, rid, "#2PP", user_id=7, group_id=g["Confirmed"], name="Ace", town_hall=16, heroes_total=1
    )
    cog = cog_mod.Rosters(FakeBot(db))

    it = FakeInteraction(cog.bot)
    active.append(it)
    await cog.manage_lock.callback(cog, it, str(rid), "2pp")  # tags in any format
    assert it.response.last("defer")["ephemeral"] is True
    kw = it.followup.sent[-1][1]
    assert kw["ephemeral"] is True
    assert (
        "🔒 Locked **Ace** in **Confirmed**: suggestions and Apply won't move them."
        in kw["embed"].description
    )
    assert (await repo.get_member(db, rid, "#2PP"))["locked"] == 1

    roster = await repo.get_roster(db, rid)
    await views.apply_suggestion(cog.bot, FakeGuild(), roster, ["#2QQ"], [], actor=actor())
    assert (await repo.get_member(db, rid, "#2PP"))["group_id"] == g["Confirmed"]  # Apply left them

    it = FakeInteraction(cog.bot)
    active.append(it)
    await cog.manage_unlock.callback(cog, it, str(rid), "#2PP")
    assert "Unlocked **Ace**." in it.followup.sent[-1][1]["embed"].description
    assert (await repo.get_member(db, rid, "#2PP"))["locked"] == 0
    assert [v for v, _ in logs if v in ("locked", "unlocked")] == ["locked", "unlocked"]
    assert ("locked", ["Ace"]) in logs

    with pytest.raises(ResolveError, match=r"\*\*#2YY\*\* isn't signed up for this roster\."):
        active.append(FakeInteraction(cog.bot))
        await cog.manage_lock.callback(cog, active[-1], str(rid), "#2YY")


async def test_signup_autocomplete_lists_the_rosters_signups(db):
    await add_player(db, "#A", link=7, name="Ace")
    rid = await make(db, max_members=10)
    g = await group_ids(db, rid)
    await repo.add_member(
        db, rid, "#A", user_id=7, group_id=g["Confirmed"], name="Ace", town_hall=16, heroes_total=1
    )
    it = FakeInteraction(FakeBot(db), namespace=NS(roster=str(rid)))
    choices = await cog_mod.signup_autocomplete(it, "ac")
    assert [(c.name, c.value) for c in choices] == [("Ace (#A) · Confirmed", "#A")]
    assert await cog_mod.signup_autocomplete(it, "zzz") == []
