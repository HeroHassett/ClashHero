"""/track: which alerts a command is about, what it changes in them, and what it answers."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from test_base_flows import PostChannel, ServerGuild, act
from test_channel_checks import without
from test_roster_flows import FakeBot

from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.services import outbox
from clashhero.utils.fmt import player_link, ts
from clashhero.utils.resolve import ResolveError

EVE, KAI = "#2PP", "#8QQ"  # players
ANN, SAM, LEA = 10, 20, 30  # people on both servers, which Lea manages
PEOPLE = {ANN: "Ann", SAM: "Sam", LEA: "Lea"}
HOME, AWAY = 1, 2  # the servers
GENERAL, LEGENDS, ABROAD = 100, 101, 200  # channels: two at home, and the other server's #legends
CHANNELS = {GENERAL: (HOME, "general"), LEGENDS: (HOME, "legends"), ABROAD: (AWAY, "legends")}
PING, AWAY_PING = 7, 8  # a role of each server
ON = "⚔️ on · 🛡️ on"
ELSEWHERE = "That alert was set up in a direct message or another server"
NOW = datetime(2026, 11, 26, 12, tzinfo=UTC)  # a Thursday; days end at 05:00 UTC, weeks on Monday then


class Server(ServerGuild):
    def __init__(self, gid, name):
        super().__init__(gid)
        self.name, self.me = name, NS(id=999, guild_permissions=discord.Permissions.all())
        self.roles = {PING: NS(name="Legends")} if gid == HOME else {AWAY_PING: NS(name="Night Watch")}

    def get_member(self, uid):
        return NS(id=uid, display_name=PEOPLE[uid]) if uid in PEOPLE else None


class Thread(discord.Thread):
    """One in the channel ``parent``, if the bot knows that."""

    def __init__(self, cid, name, parent, bot):
        self.id, self.name, self.parent_id, self.guild = cid, name, parent, NS(get_channel=bot.get_channel)


class Track:
    """/track as the people on the two servers use it."""

    def __init__(self, db):
        self.db, self.bot = db, FakeBot(db)
        self.servers = {HOME: Server(HOME, "Home"), AWAY: Server(AWAY, "Second Server")}
        self.bot.get_guild = self.servers.get
        for cid, (server, name) in CHANNELS.items():
            self.open(cid, name, server=server)
        self.legends, self.league = cog.Legends(self.bot), "Legend League I"
        self.bot.coc.get_player = self.get_player

    async def get_player(self, tag):
        """A player as the game knows them now."""
        return NS(tag=tag, name="Eve", league=NS(name=self.league))

    async def alert(self, who, channel=0, *, player=EVE, server=HOME, role=None, **options):
        """Somebody has an alert: to a channel, or to their DMs, set up on ``server``."""
        server = CHANNELS[channel][0] if channel in CHANNELS else server
        return await repo.add_subscription(
            self.db,
            guild_id=server,
            user_id=who,
            player_tag=player,
            channel_id=channel,
            ping_role_id=role,
            created_by=who,
            **options,
        )

    def asked(self, who, server):
        here = {"guild": self.servers[server], "channel": self.bot.channels[GENERAL]} if server else {}
        it = act(self.bot, who, **here)
        if not server:  # in a direct message with the bot
            it.guild = it.guild_id = None
        return it

    async def run(self, command, who, *player, server=HOME, **options):
        """The boxes the command answers with; ``server`` None: in a direct message with the bot."""
        it = self.asked(who, server)
        await getattr(cog.Legends, f"track_{command}").callback(self.legends, it, *player, **options)
        sent = [kw for kind, _, kw in it.response.calls if kind == "send"] + [
            kw for _, kw in it.followup.sent
        ]
        assert all(kw["ephemeral"] for kw in sent)
        return [e.description for kw in sent for e in kw.get("embeds") or [kw["embed"]]]

    async def offered(self, who, typed="", server=HOME):
        """The suggestions for /track edit and remove: what they say -> what is picked."""
        choices = await self.legends._sub_autocomplete(self.asked(who, server), typed)
        offers = {choice.name: choice.value for choice in choices}
        assert len(offers) == len(choices)  # nobody could tell two of the same apart
        return offers

    async def pick(self, who, name, server=HOME):
        return (await self.offered(who, server=server))[name]

    async def stored(self):
        """Every alert there is: whose, where to, for attacks, and the role it pings."""
        rows = await repo.list_subscriptions(self.db)
        return [(r["user_id"], r["channel_id"], r["attacks"], r["ping_role_id"]) for r in rows]

    async def switches(self):
        """What the alerts there are are for: attacks, defenses, the reminder, and the role."""
        rows = await repo.list_subscriptions(self.db)
        return [(r["attacks"], r["defenses"], r["day_end_reminder"], r["ping_role_id"]) for r in rows]

    def to(self, channel):
        return self.bot.channels[channel]

    def open(self, cid, name, category=None, server=HOME):
        """One more channel."""
        there = self.bot.channels[cid] = PostChannel(cid)
        there.name, there.guild = name, self.servers[server]
        there.category = NS(name=category) if category else None


@pytest.fixture
async def track(db, monkeypatch):
    async def managers(interaction, scope="bot"):
        return interaction.guild_id is not None and interaction.user.id == LEA

    monkeypatch.setattr(cog, "has_permission", managers)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    for tag, name in ((EVE, "Eve"), (KAI, "Kai")):
        await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    return Track(db)


def role(rid):
    return NS(id=rid, mentionable=True, mention=f"<@&{rid}>")


def block(where, switches=ON, *more, player=EVE, name="Eve"):
    """An alert as the list shows it."""
    return "\n".join([f"[{name}]({player_link(player)}) `{player}` → {where}", switches, *more])


# ------------------------------------------------------------------ adding one


async def test_a_new_alert_is_for_attacks_and_defenses(track):
    assert await track.run("add", ANN, EVE) == ["✅ Alert created:\n" + block("DM")]
    assert await track.switches() == [(1, 1, 0, None)]


@pytest.mark.parametrize(
    ("given", "switches", "shown"),
    [
        ({}, (0, 1, 1, PING), "⚔️ off · 🛡️ on · ⏱️ 1h reminder\nPings <@&7>"),
        ({"attacks": True}, (1, 1, 1, PING), "⚔️ on · 🛡️ on · ⏱️ 1h reminder\nPings <@&7>"),
        ({"defenses": False}, (0, 0, 1, PING), "⚔️ off · 🛡️ off · ⏱️ 1h reminder\nPings <@&7>"),
        ({"reminder": False}, (0, 1, 0, PING), "⚔️ off · 🛡️ on\nPings <@&7>"),
        ({"ping_role": 9}, (0, 1, 1, 9), "⚔️ off · 🛡️ on · ⏱️ 1h reminder\nPings <@&9>"),
    ],
)
async def test_adding_an_alert_again_changes_only_what_is_given(track, given, switches, shown):
    """The role and the reminder were gone, attacks came back, and the answer didn't tell."""
    given = {name: role(value) if name == "ping_role" else value for name, value in given.items()}
    await track.alert(LEA, LEGENDS, role=PING, attacks=False, reminder=True)
    [answer] = await track.run("add", LEA, EVE, channel=track.to(LEGENDS), **given)
    assert answer.split("\n\n")[0] == "✅ Alert updated:\n" + block("<#101>", shown)
    assert await track.switches() == [switches]


async def test_adding_an_alert_again_doesnt_leave_it_without_anything_to_tell(track):
    await track.alert(ANN, defenses=False)
    with pytest.raises(ResolveError, match="Turn on at least one of attacks, defenses or the reminder."):
        await track.run("add", ANN, EVE, attacks=False)
    assert await track.switches() == [(1, 0, 0, None)]


async def test_somebody_elses_alert_for_the_same_channel_is_another_one(track):
    await track.alert(SAM, LEGENDS, role=PING, attacks=False)
    assert "Alert created" in (await track.run("add", ANN, EVE, channel=track.to(LEGENDS)))[0]
    assert await track.switches() == [(0, 1, 0, PING), (1, 1, 0, None)]


def on_day(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("league", "now", "due"),
    [
        ("Legend League I", NOW, on_day(27, 4)),
        ("Legend League I", on_day(27, 3, 59), on_day(27, 4)),
        ("Legend League I", on_day(27, 4, 30), on_day(27, 4, 30)),  # it still goes out
        ("Legend League I", on_day(27, 4, 55), on_day(28, 4)),
        ("Electro League 33", NOW, on_day(30, 4)),
        ("Electro League 33", on_day(30, 4, 55), datetime(2026, 12, 7, 4, tzinfo=UTC)),
    ],
)
async def test_the_answer_says_when_the_next_reminder_comes(track, monkeypatch, league, now, due):
    """In the weekly leagues only on Mondays: "1 hour before the reset" sounded like every day."""
    monkeypatch.setattr(cog, "_now", lambda: now)
    track.league = league
    [answer] = await track.run("add", ANN, EVE, reminder=True)
    assert answer.endswith(f"\n\n⏱️ Next reminder {ts(due, 'f')}, if attacks are left.")


async def test_a_reminder_that_went_out_already_comes_next_the_day_after(track, monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: on_day(27, 4, 30))
    sent = await track.alert(ANN, reminder=True)
    await repo.mark_reminder_sent(track.db, sent, "2026-11-26")
    [answer] = await track.run("add", ANN, EVE)
    assert answer.endswith(f"\n\n⏱️ Next reminder {ts(on_day(28, 4), 'f')}, if attacks are left.")


async def test_a_channel_that_has_got_todays_reminder_gets_the_next_one_tomorrow(track, monkeypatch):
    """It's one for all alerts there. A direct message is another one."""
    monkeypatch.setattr(cog, "_now", lambda: on_day(27, 4, 30))
    await repo.mark_reminder_sent(track.db, await track.alert(SAM, LEGENDS, reminder=True), "2026-11-26")
    [there] = await track.run("add", ANN, EVE, channel=track.to(LEGENDS), reminder=True)
    [direct] = await track.run("add", ANN, EVE, reminder=True)
    assert f"Next reminder {ts(on_day(28, 4), 'f')}," in there
    assert f"Next reminder {ts(on_day(27, 4, 30), 'f')}," in direct


async def test_a_player_without_ranked_battles_yet_has_no_next_reminder(track):
    track.league = "Titan League 25"
    [answer] = await track.run("add", ANN, EVE, reminder=True)
    later = "ℹ️ Alerts start once the player reaches Dragon League 28 or higher."
    assert answer == f"✅ Alert created:\n{block('DM', f'{ON} · ⏱️ 1h reminder')}\n\n{later}"


async def test_an_edited_reminder_says_when_it_comes_next_too(track):
    await track.db.execute("UPDATE players SET league = 'Electro League 33' WHERE player_tag = ?", (EVE,))
    await track.alert(ANN)
    [answer] = await track.run("edit", ANN, EVE, reminder=True)
    assert answer.endswith(f"\n\n⏱️ Next reminder {ts(on_day(30, 4), 'f')}, if attacks are left.")
    assert "Next reminder" not in (await track.run("edit", ANN, EVE, reminder=False))[0]


async def test_nobody_gets_public_posts_who_picked_direct_messages(track):
    """The channel won without a word: everybody could read what was meant for one."""
    direct = cog.DESTINATIONS[0]
    with pytest.raises(ResolveError, match="^Pick your DMs or a channel, not both.$"):
        await track.run("add", ANN, EVE, destination=direct, channel=track.to(GENERAL))
    assert await track.stored() == []
    await track.run("add", ANN, EVE, destination=direct)
    await track.run("add", ANN, EVE, channel=track.to(GENERAL))  # a channel alone is enough
    await track.run("add", SAM, EVE, destination=cog.DESTINATIONS[1])  # this one
    assert [(who, where) for who, where, *_ in await track.stored()] == [(ANN, 0), (ANN, 100), (SAM, 100)]


# ------------------------------------------------------------------ picking one


async def test_each_alert_is_offered_with_its_place(track):
    await track.alert(ANN)
    await track.alert(ANN, LEGENDS)
    await track.alert(ANN, player=KAI)
    assert list(await track.offered(ANN)) == [
        "Eve (#2PP): your DMs",
        "Eve (#2PP): #legends",
        "Eve (#2PP): all 2 alerts",
        "Kai (#8QQ): your DMs",
    ]


async def test_a_manager_is_offered_everybodys_after_the_own_ones(track):
    """With who set them up. Those to other people's DMs are nobody else's business."""
    await track.alert(ANN)
    await track.alert(SAM, GENERAL, player=KAI)
    await track.alert(ANN, LEGENDS)
    await track.alert(LEA)
    assert list(await track.offered(LEA)) == [
        "Eve (#2PP): your DMs",
        "Eve (#2PP): #legends, set up by Ann",
        "Eve (#2PP): all 2 alerts",
        "Kai (#8QQ): #general, set up by Sam",
    ]
    assert list(await track.offered(SAM)) == ["Kai (#8QQ): #general"]


async def test_an_alert_on_another_server_is_offered_with_that_servers_name(track):
    await track.alert(ANN, LEGENDS)
    await track.alert(ANN, ABROAD)
    assert list(await track.offered(ANN))[:2] == [
        "Eve (#2PP): #legends",
        "Eve (#2PP): #legends on Second Server",
    ]
    assert list(await track.offered(ANN, server=AWAY))[:2] == [
        "Eve (#2PP): #legends on Home",
        "Eve (#2PP): #legends",
    ]


async def test_places_the_bot_doesnt_know_any_more_are_offered_too(track):
    """A deleted channel, a server it was removed from, somebody who left."""
    await track.alert(77, GENERAL)
    await track.alert(LEA, 999)
    await track.alert(LEA, 998, server=44)
    assert list(await track.offered(LEA))[:3] == [
        "Eve (#2PP): an unknown channel",
        "Eve (#2PP): an unknown channel on another server",
        "Eve (#2PP): #general, set up by somebody else",
    ]


async def test_long_names_fit_into_a_suggestion(track):
    track.to(ABROAD).name, track.servers[AWAY].name = "legend-battle-alerts-" * 4, "The Second Server " * 5
    track.servers[HOME].get_member = lambda uid: NS(display_name="Somebody With A Long Name " * 3)
    track.to(LEGENDS).name = "legend-battle-alerts-" * 4
    await track.alert(LEA, ABROAD)
    await track.alert(ANN, LEGENDS)
    abroad, anns, _ = await track.offered(LEA)
    assert abroad.startswith("Eve (#2PP): #legend-battle-alerts-") and "… on The Second Server" in abroad
    assert "…, set up by Somebody With" in anns
    assert max(len(abroad), len(anns)) <= 100


async def test_channels_of_the_same_name_are_offered_with_their_category(track):
    """All three were "#chat"."""
    await track.alert(ANN, LEGENDS)
    for cid, category in ((102, "Clan One"), (103, "Clan Two"), (104, None)):
        track.open(cid, "chat", category)
        await track.alert(ANN, cid)
    assert list(await track.offered(ANN))[:4] == [
        "Eve (#2PP): #legends",
        "Eve (#2PP): #chat in Clan One",
        "Eve (#2PP): #chat in Clan Two",
        "Eve (#2PP): #chat",
    ]
    [two] = (await track.offered(ANN, "chat two")).values()
    assert await track.run("remove", ANN, two) == ["✅ Alert removed:\n" + block("<#103>")]


async def test_a_channels_name_is_only_cut_where_theres_no_room(track):
    """Both were "#legend-battle-alerts-of-our-…"."""
    names = [f"legend-battle-alerts-of-our-{n}-clan" for n in ("first", "second")]
    for cid, name in enumerate(names, 102):
        track.open(cid, name)
        await track.alert(ANN, cid)
    assert list(await track.offered(ANN))[:2] == [f"Eve (#2PP): #{name}" for name in names]


async def test_threads_of_the_same_name_are_offered_with_their_channel(track):
    for cid, parent in ((102, GENERAL), (103, LEGENDS), (104, 999)):  # one in a channel nobody knows
        track.bot.channels[cid] = Thread(cid, "Pushing", parent, track.bot)
        await track.alert(ANN, cid)
    assert list(await track.offered(ANN))[:3] == [
        "Eve (#2PP): #Pushing in #general",
        "Eve (#2PP): #Pushing in #legends",
        "Eve (#2PP): #Pushing",
    ]


async def test_what_reads_the_same_even_so_has_a_number(track):
    """Two in one category, deleted ones, and those of people who left."""
    for cid in (102, 103):
        track.open(cid, "chat", "Clan One")
    for cid in (102, 103, 998, 999):
        await track.alert(LEA, cid)
    for left in (77, 78):
        await track.alert(left, GENERAL)
    assert list(await track.offered(LEA))[:6] == [
        "Eve (#2PP): #chat in Clan One",
        "Eve (#2PP): #chat in Clan One (2)",
        "Eve (#2PP): an unknown channel",
        "Eve (#2PP): an unknown channel (2)",
        "Eve (#2PP): #general, set up by somebody else",
        "Eve (#2PP): #general, set up by somebody else (2)",
    ]


async def test_long_names_that_are_the_same_fit_into_a_suggestion_too(track):
    for cid in (102, 103):
        track.open(cid, "legend-battle-alerts-" * 4, "Clan One")
        await track.alert(ANN, cid)
    one, two, _ = await track.offered(ANN)
    assert one.endswith("… in Clan One") and two.endswith("… in Clan One (2)")
    assert max(len(one), len(two)) <= 100


@pytest.mark.parametrize(
    ("typed", "names"),
    [
        ("eve legends", ["Eve (#2PP): #legends"]),
        ("DMS 2pp", ["Eve (#2PP): your DMs"]),
        ("Eve (#2PP): #legends", ["Eve (#2PP): #legends"]),  # picked, and the option is opened again
        ("nobody", []),
    ],
)
async def test_every_typed_word_narrows_the_suggestions_down(track, typed, names):
    await track.alert(ANN)
    await track.alert(ANN, LEGENDS)
    await track.alert(ANN, player=KAI)
    assert list(await track.offered(ANN, typed)) == names


async def test_only_the_picked_alert_is_changed(track):
    await track.alert(ANN)
    await track.alert(ANN, LEGENDS)
    picked = await track.pick(ANN, "Eve (#2PP): your DMs")
    [answer] = await track.run("edit", ANN, picked, attacks=False)
    assert answer == "✅ Alert updated:\n" + block("DM", "⚔️ off · 🛡️ on")
    assert await track.stored() == [(ANN, 0, 0, None), (ANN, LEGENDS, 1, None)]


async def test_only_the_picked_alert_is_removed(track):
    await track.alert(ANN)
    await track.alert(ANN, LEGENDS)
    picked = await track.pick(ANN, "Eve (#2PP): #legends")
    assert await track.run("remove", ANN, picked) == ["✅ Alert removed:\n" + block("<#101>")]
    assert await track.stored() == [(ANN, 0, 1, None)]


async def test_all_alerts_for_a_player_can_be_picked_together(track):
    """The answer names every one of them, and whose it is."""
    await track.alert(LEA)
    await track.alert(SAM, GENERAL)
    everybodys = await track.pick(LEA, "Eve (#2PP): all 2 alerts")
    off = "⚔️ off · 🛡️ on"
    assert await track.run("edit", LEA, everybodys, attacks=False) == [
        f"✅ 2 alerts updated:\n{block('DM', off)}\n\n{block('<#100>', off, 'Set up by <@20>')}"
    ]
    assert await track.stored() == [(LEA, 0, 0, None), (SAM, GENERAL, 0, None)]
    assert await track.run("remove", LEA, everybodys) == [
        f"✅ 2 alerts removed:\n{block('DM', off)}\n\n{block('<#100>', off, 'Set up by <@20>')}"
    ]
    assert await track.stored() == []


async def test_a_typed_tag_means_ones_own_alerts(track):
    """A manager who stops the alerts to his DMs used to stop everybody's for that player."""
    await track.alert(SAM, GENERAL)
    await track.alert(LEA)
    await track.alert(LEA, LEGENDS)
    assert "2 alerts updated" in (await track.run("edit", LEA, EVE, attacks=False))[0]
    assert "2 alerts removed" in (await track.run("remove", LEA, "2pp"))[0]
    assert await track.stored() == [(SAM, GENERAL, 1, None)]


async def test_a_typed_tag_means_the_servers_alerts_for_a_manager_without_own_ones(track):
    await track.alert(SAM, GENERAL)
    await track.alert(ANN)
    assert await track.run("remove", LEA, EVE) == [
        "✅ Alert removed:\n" + block("<#100>", ON, "Set up by <@20>")
    ]
    assert await track.stored() == [(ANN, 0, 1, None)]
    with pytest.raises(ResolveError, match="^You have no alerts for `#2PP` that you can remove.$"):
        await track.run("remove", LEA, EVE)


@pytest.mark.parametrize("command", ["edit", "remove"])
async def test_nobody_picks_an_alert_that_isnt_theirs_or_is_gone(track, command):
    anns = await track.alert(ANN, LEGENDS)
    options = {"attacks": False} if command == "edit" else {}
    for picked in (f"alert:{anns}", "alert:4711", "alert:" + "9" * 30):
        with pytest.raises(ResolveError, match="^That alert doesn't exist any more. See `/track list`.$"):
            await track.run(command, SAM, picked, **options)
    assert await track.stored() == [(ANN, LEGENDS, 1, None)]


async def test_an_answer_about_many_alerts_names_them_all(track):
    """Their lines take more than one box holds."""
    for user in range(10**18, 10**18 + 40):
        await track.alert(user, LEGENDS)
    boxes = await track.run("remove", LEA, EVE)
    assert len(boxes) > 1 and max(map(len, boxes)) <= 4096
    assert re.findall(r"Set up by <@(\d+)>", "\n".join(boxes)) == [str(10**18 + n) for n in range(40)]


async def test_the_list_says_who_set_an_alert_up_and_on_which_server_it_is(track):
    """A role of another server is named: its mention would only show "@unknown-role" here."""
    await track.alert(LEA)
    await track.alert(SAM, GENERAL, role=PING)
    await track.alert(ANN, LEGENDS)
    await track.alert(LEA, ABROAD, role=AWAY_PING)
    [listed] = await track.run("list", LEA)
    assert listed.rstrip().split("\n\n") == [
        block("DM"),
        block("<#100>", ON, "Pings <@&7> · set up by <@20>"),
        block("<#101>", ON, "Set up by <@10>"),
        block("<#200> on **Second Server**", ON, "Pings **@Night Watch**"),
    ]
    assert (await track.run("list", SAM))[0].rstrip() == block("<#100>", ON, "Pings <@&7>")


# ------------------------------------------------------------------ what belongs to a server


async def test_a_ping_role_goes_on_the_alerts_in_this_servers_channels(track):
    """The other server's alert lost its own role, and then pinged a role that isn't there. And an alert to
    one's DMs kept any role from being set."""
    await track.alert(LEA)
    await track.alert(LEA, LEGENDS)
    await track.alert(LEA, ABROAD, role=AWAY_PING)
    [answer] = await track.run("edit", LEA, EVE, ping_role=role(PING))
    assert answer == "✅ Alert updated:\n" + block("<#101>", ON, "Pings <@&7>")
    assert await track.stored() == [
        (LEA, 0, 1, None),
        (LEA, LEGENDS, 1, PING),
        (LEA, ABROAD, 1, AWAY_PING),
    ]


async def test_clearing_the_ping_role_leaves_the_other_servers_alone(track):
    await track.alert(LEA, LEGENDS, role=PING)
    await track.alert(LEA, ABROAD, role=AWAY_PING)
    await track.run("edit", LEA, EVE, clear_ping=True)
    assert await track.stored() == [(LEA, LEGENDS, 1, None), (LEA, ABROAD, 1, AWAY_PING)]


async def test_a_new_channel_is_for_this_servers_alerts(track):
    """One on another server, or one set up in a direct message, kept every alert from being moved."""
    await track.alert(ANN, server=None)
    await track.alert(ANN, LEGENDS)
    await track.alert(ANN, ABROAD)
    [answer] = await track.run("edit", ANN, EVE, channel=track.to(GENERAL))
    assert answer == "✅ Alert updated:\n" + block("<#100>")
    assert await track.stored() == [(ANN, 0, 1, None), (ANN, GENERAL, 1, None), (ANN, ABROAD, 1, None)]


async def test_other_changes_are_for_all_of_ones_own_alerts(track):
    """With a new channel for this server's in the same command."""
    await track.alert(ANN, LEGENDS)
    await track.alert(ANN, ABROAD)
    [answer] = await track.run("edit", ANN, EVE, channel=track.to(GENERAL), attacks=False)
    off = "⚔️ off · 🛡️ on"
    both = f"{block('<#100>', off)}\n\n{block('<#200> on **Second Server**', off)}"
    assert answer == f"✅ 2 alerts updated:\n{both}"
    assert await track.stored() == [(ANN, GENERAL, 0, None), (ANN, ABROAD, 0, None)]


async def test_a_dm_alert_that_moves_to_a_channel_can_ping_there(track):
    await track.alert(LEA)
    await track.run("edit", LEA, EVE, channel=track.to(GENERAL), ping_role=role(PING))
    assert await track.stored() == [(LEA, GENERAL, 1, PING)]


@pytest.mark.parametrize(
    ("alert", "changes", "why"),
    [
        ({"channel": ABROAD}, ["channel"], f"{ELSEWHERE}. Use `/track add` here instead."),
        ({"server": None}, ["channel"], f"{ELSEWHERE}. Use `/track add` here instead."),
        ({"server": None}, ["channel", "ping_role"], f"{ELSEWHERE}. Use `/track add` here instead."),
        ({"channel": ABROAD}, ["ping_role"], f"{ELSEWHERE}. Use `/track add` here instead."),
        ({"channel": ABROAD}, ["clear_ping"], f"{ELSEWHERE}, so its ping role can't be changed here."),
        ({}, ["ping_role"], "A ping role only applies to channel alerts."),
        ({"server": None}, ["ping_role"], "A ping role only applies to channel alerts."),
    ],
)
async def test_a_change_that_fits_none_of_the_alerts_is_refused(track, alert, changes, why):
    options = {"channel": track.to(GENERAL), "ping_role": role(PING), "clear_ping": True}
    await track.alert(LEA, **alert)
    before = await track.stored()
    with pytest.raises(ResolveError, match=f"^{re.escape(why)}$"):
        await track.run("edit", LEA, EVE, attacks=False, **{change: options[change] for change in changes})
    assert await track.stored() == before


async def test_no_alert_is_left_without_anything_to_tell(track):
    """Then the others stay as they are too."""
    await track.alert(ANN)
    await track.alert(ANN, LEGENDS, defenses=False)
    with pytest.raises(ResolveError, match="Turn on at least one of attacks, defenses or the reminder."):
        await track.run("edit", ANN, EVE, attacks=False)
    assert await track.stored() == [(ANN, 0, 1, None), (ANN, LEGENDS, 1, None)]


# ------------------------------------------------------------------ what doesn't arrive


NO_REMINDER = "⚠️ No reminder arrives in <#101>: I need Attach Files."


async def test_a_reminder_isnt_added_where_its_picture_cant_arrive(track):
    """It was accepted, and Discord refused it every day. The other alerts arrived there."""
    track.to(LEGENDS).perms = without("attach_files")
    with pytest.raises(
        ResolveError, match=r"^I can't post in <#101>: I'm missing \*\*Attach Files\*\* there."
    ):
        await track.run("add", ANN, EVE, channel=track.to(LEGENDS), reminder=True)
    assert await track.stored() == []
    assert await track.run("add", ANN, EVE, channel=track.to(LEGENDS)) == [
        "✅ Alert created:\n" + block("<#101>")
    ]


@pytest.mark.parametrize("server", [HOME, AWAY])
async def test_a_reminder_isnt_switched_on_where_its_picture_cant_arrive(track, server):
    """Wherever the command is used."""
    track.to(LEGENDS).perms = without("attach_files")
    await track.alert(ANN, LEGENDS)
    with pytest.raises(ResolveError, match=f"^Nothing was changed.\n{re.escape(NO_REMINDER)}$"):
        await track.run("edit", ANN, EVE, server=server, attacks=False, reminder=True)
    assert await track.switches() == [(1, 1, 0, None)]


async def test_an_alert_with_the_reminder_doesnt_move_where_its_picture_cant_arrive(track):
    track.to(LEGENDS).perms = without("attach_files")
    await track.alert(ANN, GENERAL, reminder=True)
    with pytest.raises(
        ResolveError, match=r"^I can't post in <#101>: I'm missing \*\*Attach Files\*\* there."
    ):
        await track.run("edit", ANN, EVE, channel=track.to(LEGENDS))
    assert await track.stored() == [(ANN, GENERAL, 1, None)]
    await track.run("edit", ANN, EVE, channel=track.to(LEGENDS), reminder=False)
    assert await track.stored() == [(ANN, LEGENDS, 1, None)]


async def test_only_the_alerts_that_move_need_their_picture_to_arrive(track):
    track.to(LEGENDS).perms = without("attach_files")
    await track.alert(ANN, GENERAL)
    await track.alert(ANN, ABROAD, reminder=True)
    await track.run("edit", ANN, EVE, channel=track.to(LEGENDS))
    assert await track.stored() == [(ANN, LEGENDS, 1, None), (ANN, ABROAD, 1, None)]


@pytest.mark.parametrize("command", ["add", "edit"])
async def test_other_changes_go_on_where_the_reminder_doesnt_arrive_any_more(track, command):
    """The right was taken away later: attack alerts can still be switched off there. And the answer names
    no time for a reminder that doesn't come."""
    await track.alert(ANN, LEGENDS, reminder=True)
    track.to(LEGENDS).perms = without("attach_files")
    where = {"channel": track.to(LEGENDS)} if command == "add" else {}
    [answer] = await track.run(command, ANN, EVE, attacks=False, **where)
    shown = block("<#101>", "⚔️ off · 🛡️ on · ⏱️ 1h reminder")
    assert answer == f"✅ Alert updated:\n{shown}\n\n{NO_REMINDER}"


async def test_the_list_says_where_no_reminder_arrives(track):
    await track.alert(ANN, LEGENDS, reminder=True)
    await track.alert(ANN, GENERAL)  # without one: all of it arrives
    for channel in (GENERAL, LEGENDS):
        track.to(channel).perms = without("attach_files")
    assert (await track.run("list", ANN))[0].split("\n\n")[0] == NO_REMINDER
    track.to(LEGENDS).perms = without("embed_links", "attach_files")  # nor anything else
    nothing = "⚠️ Nothing arrives in <#101>: I need Embed Links."
    assert (await track.run("list", ANN))[0].split("\n\n")[0] == nothing


NO_DMS = (
    "⚠️ Nothing arrives in your DMs: Discord refused my last message. "
    "Allow direct messages in the server's privacy settings, or pick a channel."
)
CLOSED = {"code": 50007, "message": "Cannot send messages to this user"}


async def message(track, who, answer=None):
    """The bot writes to somebody; ``answer``: the error that Discord answers with."""

    async def send(**kw):
        if answer:
            raise answer

    track.bot.get_user = lambda uid: NS(send=send)
    assert await outbox.send_dm(track.bot, who, embed=discord.Embed()) is (answer is None)


def refused(why):
    return discord.Forbidden(NS(status=403, reason="Forbidden"), why)


async def test_somebody_who_takes_no_dms_is_told(track):
    """Every alert was refused, and only the bot's own log said so."""
    await track.alert(ANN, reminder=True)
    await message(track, ANN, refused(CLOSED))
    assert (await track.run("list", ANN))[0].split("\n\n")[0] == NO_DMS
    for command, options in (("add", {}), ("edit", {"reminder": True})):  # neither is refused for that
        [answer] = await track.run(command, ANN, EVE, **options)
        assert answer == f"✅ Alert updated:\n{block('DM', f'{ON} · ⏱️ 1h reminder')}\n\n{NO_DMS}"
    await message(track, ANN)  # one gets through again
    for command, *player in (("list",), ("add", EVE)):
        assert "DMs" not in (await track.run(command, ANN, *player))[0]


async def test_only_alerts_to_the_dms_that_are_closed_are_warned_of(track):
    await track.alert(ANN, LEGENDS)
    await track.alert(SAM)
    await message(track, ANN, refused(CLOSED))
    assert "DMs" not in (await track.run("list", ANN))[0]  # hers go to a channel
    assert "DMs" not in (await track.run("list", SAM))[0]  # his arrive


@pytest.mark.parametrize(
    "trouble",
    [
        discord.NotFound(NS(status=404, reason="Not Found"), {"code": 10013, "message": "Unknown User"}),
        refused({"code": 20009, "message": "Explicit content cannot be sent to the desired recipient(s)"}),
    ],
)
async def test_other_trouble_with_a_message_doesnt_mean_closed_dms(track, trouble):
    await track.alert(ANN)
    await message(track, ANN, trouble)
    assert "DMs" not in (await track.run("list", ANN))[0]
