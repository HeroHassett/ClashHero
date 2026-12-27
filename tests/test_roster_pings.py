"""A roster's pings: what they say and where, who can't be reached, and that nobody is told about a ping
that won't go out."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import aiohttp
import discord
import pytest
from test_roster_flows import (
    FakeBot,
    FakeChannel,
    FakeGuild,
    FakeInteraction,
    FakeMember,
    add_player,
    group_ids,
    make,
    still_manager,  # noqa: F401  (a fixture)
)

from clashhero.cogs import _roster_views as views
from clashhero.cogs import rosters as cog_mod
from clashhero.repos import rosters as repo
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError

LEADER, ALICE, BOB, CARA = 1, 7, 8, 9
NOW = datetime.now(UTC).replace(microsecond=0)
LINK = "https://discord.com/channels/1/80/5000"
START, DEADLINE = 100, 88  # hours from now: signups close the evening before


def at(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


class Leader:
    """A roster manager who types commands in <#5>; the roster is posted in <#80>."""

    def __init__(self, db, roster_id):
        self.db, self.roster_id = db, roster_id
        self.here, self.rosters = FakeChannel(5), FakeChannel(80)
        self.bot = FakeBot(db, [self.here, self.rosters])
        self.cog = cog_mod.Rosters(self.bot)
        self.answer = None

    def click(self):
        return FakeInteraction(self.bot, LEADER, channel=self.here, guild=self.bot.get_guild(1))

    async def run(self, command, *args, it=None, **options):
        """What the bot answers."""
        it = it or self.click()
        await getattr(self.cog, command).callback(self.cog, it, str(self.roster_id), *args, **options)
        self.answer = it.followup.sent[-1][1] if it.followup.sent else it.response.last("send")
        return self.answer["embed"].description

    async def ping(self, option=None, **options):
        """What the bot asks before the ping, or why there's none."""
        return await self.run("ping", NS(value=option) if option else None, **options)

    async def send(self):
        """Press "Send ping"."""
        it = self.click()
        await self.answer["view"].confirm.callback(it)
        return it.response.last("edit")["embed"].description

    async def loop(self, hours=0):
        """The bot's own run some hours from now. Returns how many people it pinged."""
        return await self.cog.run_autopings(NOW + timedelta(hours=hours))

    async def roster(self):
        return await repo.get_roster(self.db, self.roster_id)

    async def on_the_post(self, hours=0):
        """The post's line about automatic pings."""
        lines = views.roster_info(await self.roster(), 0, now=NOW + timedelta(hours=hours))
        return next((line.removeprefix("🔔 ") for line in lines if line.startswith("🔔")), None)


@pytest.fixture
async def leader(db):
    """January's roster, posted. Alice has two accounts in the clan and signed one of them up, Bob has
    answered for his, Cara hasn't, and nobody linked #2YY and #2UU."""
    await db.add_guild_clan(1, "#C")
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Alpha', 'x')")
    for tag, name, link in (
        ("#PQL", "Alice", ALICE),
        ("#2PP", "Berta", ALICE),
        ("#2QQ", "Zoe", BOB),
        ("#2LL", "Lu", CARA),
        ("#2YY", "Kim", None),
        ("#2UU", "Ada", None),
    ):
        await add_player(db, tag, name=name, link=link)
    rid = await make(db, "January CWL", start_time=at(START), end_time=at(DEADLINE))
    await repo.update_roster(db, rid, channel_id=80, message_id=5000)
    await put(db, rid, "#PQL", "Available all 7 days", ALICE)
    await put(db, rid, "#2QQ", "Not participating", BOB)
    return Leader(db, rid)


async def put(db, rid, tag, group, user_id):
    await repo.add_member(
        db,
        rid,
        tag,
        user_id=user_id,
        group_id=(await group_ids(db, rid))[group],
        name=(await db.get_player_row(tag))["name"],
        town_hall=16,
        heroes_total=300,
    )


# ------------------------------------------------------------------ automatic pings that can't go out


def too_late(roster, ping):
    return (
        f"⚠️ Signups close {ts(roster['end_time'], 'f')}, so the ping {ping} before start won't go out: a "
        "closed roster isn't pinged."
    )


async def test_a_ping_after_the_deadline_is_announced_as_what_it_is(leader):
    """The normal case for CWL: signups close the evening before the start."""
    said = await leader.run("autoping_set", hours_before_start=2)
    line = too_late(await leader.roster(), "2h") + " Use `/roster autoping set hours_before_end` instead."
    assert line in said.splitlines()
    assert await leader.on_the_post() is None
    assert await leader.loop(START - 1) == 0  # also in the minutes before the bot has closed it


async def test_a_ping_that_goes_out_at_the_deadline_comes_too_late(leader):
    said = await leader.run("autoping_set", hours_before_start=START - DEADLINE)
    assert "won't go out" in said
    said = await leader.run("autoping_set", hours_before_start=START - DEADLINE + 1)
    assert "won't go out" not in said
    assert await leader.on_the_post() == "Auto-ping unregistered members 13h before start"
    assert await leader.loop(DEADLINE - 0.5) == 2


async def test_only_the_ping_that_goes_out_stands_on_the_post(leader):
    await leader.run("autoping_set", hours_before_start=2)
    said = await leader.run("autoping_set", hours_before_end=6)
    assert "6h before signups close and 2h before start" in said  # so it needs the warning again
    assert too_late(await leader.roster(), "2h") in said.splitlines()  # the other ping is set already
    assert await leader.on_the_post() == "Auto-ping unregistered members 6h before signups close"


async def test_switching_one_ping_off_says_so_when_the_other_wont_go_out(leader):
    await leader.run("autoping_set", hours_before_start=2, hours_before_end=6)
    said = await leader.run("autoping_off", NS(value="end"))
    assert "2h before start" in said and too_late(await leader.roster(), "2h") in said
    assert "won't go out" not in await leader.run("autoping_off")


async def test_moving_a_time_says_when_a_ping_wont_go_out_any_more(leader):
    await leader.run("autoping_set", hours_before_start=24)
    said = await leader.run("edit", end_time=at(70))
    assert too_late(await leader.roster(), "24h") in said and await leader.on_the_post() is None
    assert "won't go out" not in await leader.run("edit", name="CWL in January")  # no news
    assert "won't go out" not in await leader.run("edit", end_time=at(90))
    assert await leader.on_the_post() == "Auto-ping unregistered members 24h before start"
    assert "won't go out" in await leader.run("edit", start_time=at(120))
    assert "won't go out" not in await leader.run("edit", end_time="none")


@pytest.mark.parametrize("closed", [1, 0])
async def test_a_closed_roster_isnt_told_about_its_deadline_too(leader, closed):
    """Its deadline goes when it's opened again, and then the ping does go out. ``closed`` is set by the
    bot's next run after the deadline."""
    await repo.update_roster(leader.db, leader.roster_id, end_time=at(-1), closed=closed)
    said = await leader.run("autoping_set", hours_before_start=2)
    assert "nothing is sent until it's opened again" in said and "won't go out" not in said


@pytest.mark.parametrize(("kind", "time"), [("start", START), ("end", DEADLINE)])
async def test_a_later_ping_for_the_same_time_goes_out_too(leader, kind, time):
    await repo.update_roster(leader.db, leader.roster_id, end_time=at(DEADLINE) if kind == "end" else None)
    option = f"hours_before_{kind}"
    await leader.run("autoping_set", **{option: 24})
    assert await leader.on_the_post() is not None
    assert await leader.loop(time - 24) == 2
    assert await leader.on_the_post() is None  # no other one follows
    said = await leader.run("autoping_set", **{option: 6})
    assert "already" not in said and await leader.on_the_post() is not None
    assert await leader.loop(time - 23) == 0
    assert await leader.loop(time - 6) == 2 and await leader.loop(time - 5) == 0
    first, second = (kw["nonce"] for _, kw in leader.rosters.sent)
    assert first != second  # Discord posts one nonce only once within a few minutes


@pytest.mark.parametrize(("kind", "word"), [("start", "start"), ("end", "deadline")])
async def test_a_ping_whose_time_has_come_and_gone_isnt_repeated(leader, kind, word):
    """Switching it off and on again, as before."""
    soon = at(5)
    await repo.update_roster(leader.db, leader.roster_id, start_time=None, end_time=None)
    await repo.update_roster(leader.db, leader.roster_id, **{f"{kind}_time": soon})
    await repo.mark_autoping_sent(leader.db, leader.roster_id, kind, soon)
    said = await leader.run("autoping_set", **{f"hours_before_{kind}": 24})
    assert f"The ping for this {word} is already done, there won't be a second one." in said.splitlines()
    assert "That window is already open" not in said
    assert await leader.loop() == 0 and await leader.on_the_post() is None


async def test_the_post_command_says_where_the_ping_goes(leader):
    await repo.update_roster(leader.db, leader.roster_id, channel_id=None, message_id=None)
    said = await leader.run("autoping_set", hours_before_end=6)
    assert "in <#5>." in said  # not posted yet, and no channel named
    elsewhere = "\n-# Its auto-ping goes to <#5>. Change it with `/roster autoping set`."
    assert (await leader.run("post", leader.rosters)).endswith(elsewhere)
    assert "auto-ping" not in await leader.run("post", leader.here)
    await repo.mark_autoping_sent(leader.db, leader.roster_id, "end", at(DEADLINE))  # it has gone out
    assert "auto-ping" not in await leader.run("post", leader.rosters)


# ------------------------------------------------------------------ a copy of a roster


async def test_a_copy_doesnt_ping_everybody_a_second_time(leader):
    await leader.run("autoping_set", hours_before_end=6, message="Sign up, please!")
    said = await leader.run("clone", "Second team")
    assert said.splitlines()[-1] == (
        "🔔 Its auto-ping is off, so that nobody is pinged twice. Switch it on with `/roster autoping set`."
    )
    copy = await repo.get_roster_by_name(leader.db, 1, "Second team")
    assert (copy["start_time"], copy["end_time"]) == (at(START), at(DEADLINE))
    assert not [k for k in copy.keys() if k.startswith("autoping") and copy[k] is not None]
    assert await leader.loop(DEADLINE - 6) == 2
    [(content, _)] = leader.here.sent + leader.rosters.sent
    assert content.count("<@") == 2


async def test_a_copy_of_a_roster_without_pings_says_nothing_about_them(leader):
    assert "ping" not in await leader.run("clone", "Second team")


# ------------------------------------------------------------------ what the automatic ping says

ASK = "You have an account in the clan that hasn't answered yet."


async def autoping_text(leader, kind="end", hours=DEADLINE - 6):
    """What it posts above the names."""
    await repo.set_autoping(leader.db, leader.roster_id, **{f"{kind}_hours": 24, "channel_id": 80})
    assert await leader.loop(hours) == 2
    text, names = leader.rosters.sent[-1][0].rsplit("\n", 1)
    assert names == f"<@{ALICE}> <@{CARA}>"  # Alice too: one of her accounts has signed up, one hasn't
    return text


async def test_the_automatic_ping_is_true_and_says_what_to_do(leader):
    assert await autoping_text(leader) == (
        f"⏱️ Signups for **January CWL** close {ts(at(DEADLINE), 'R')}. {ASK} Sign up or choose "
        f"**Not participating**: {LINK}"
    )
    await repo.update_roster(leader.db, leader.roster_id, end_time=None)
    assert await autoping_text(leader, "start", START - 6) == (
        f"⏱️ **January CWL** starts {ts(at(START), 'R')}. {ASK} Sign up or choose "
        f"**Not participating**: {LINK}"
    )


async def test_the_automatic_ping_names_only_what_one_can_choose(leader):
    await repo.update_roster(leader.db, leader.roster_id, allow_group_selection=0)
    assert (await autoping_text(leader)).endswith(f"{ASK} Sign up: {LINK}")


async def test_the_automatic_ping_of_a_roster_that_isnt_posted(leader):
    await repo.update_roster(leader.db, leader.roster_id, channel_id=None, message_id=None)
    assert (await autoping_text(leader)).endswith(f"{ASK} Sign up with `/roster signup`.")


async def test_a_leaders_own_words_take_the_place_of_the_sentence(leader):
    await repo.set_autoping(leader.db, leader.roster_id, message="We need 30 this time!")
    text = await autoping_text(leader)
    assert text.endswith(f"We need 30 this time!\nSign up here: {LINK}") and ASK not in text


async def test_the_automatic_ping_leaves_out_who_isnt_in_the_server(leader):
    """A mention reaches nobody there, and shows the server somebody it doesn't know."""
    leader.bot.outsiders = {CARA}
    said = await leader.run("autoping_set", hours_before_end=6)
    line = "-# 1 person with an account that hasn't answered isn't in this server, so they can't be pinged."
    assert line in said.splitlines()
    assert await leader.loop(DEADLINE - 6) == 1
    [(text, _)] = leader.rosters.sent
    assert text.endswith(f"\n<@{ALICE}>")


async def test_the_automatic_ping_isnt_sent_when_nobody_is_in_the_server(leader):
    """Alice has signed another account up."""
    leader.bot.outsiders = {ALICE, CARA}
    said = await leader.run("autoping_set", hours_before_end=6)
    line = "-# 2 people with an account that hasn't answered aren't in this server, so they can't be pinged."
    assert line in said.splitlines()
    assert await leader.loop(DEADLINE - 6) == 0 and leader.rosters.sent == []


async def test_the_automatic_ping_goes_out_when_discord_cant_say_who_is_there(leader, monkeypatch):
    """Whoever it can't tell about is pinged: nothing would make up for a ping that's left out."""

    async def no_answer(guild, uid):
        raise aiohttp.ClientConnectionError("dropped")

    monkeypatch.setattr(FakeGuild, "chunked", False)  # its member list isn't complete ...
    monkeypatch.setattr(FakeGuild, "fetch_member", no_answer)
    leader.bot.outsiders = {ALICE, CARA}  # ... and lacks these two
    await leader.run("autoping_set", hours_before_end=6)
    assert await leader.loop(DEADLINE - 6) == 2


# ------------------------------------------------------------------ /roster ping


async def test_a_ping_leaves_out_who_isnt_in_the_server(leader, still_manager):  # noqa: F811
    await put(leader.db, leader.roster_id, "#2LL", "Confirmed", CARA)
    leader.bot.outsiders = {CARA}
    question = await leader.ping()
    assert question.splitlines()[:2] == [
        "Ping **1** person who is signed up for **January CWL** here in <#5>?",
        "-# 1 more person isn't in this server, so they can't be pinged.",
    ]
    assert await leader.send() == "✅ Pinging **1** person in <#5> for **January CWL**."
    assert leader.here.sent[-1][0].endswith(f"\n<@{ALICE}>")


async def test_a_ping_goes_to_whoever_has_the_account_now(leader, still_manager):  # noqa: F811
    """Cara signed it up. Since then Bob has proved that the account is theirs."""
    await put(leader.db, leader.roster_id, "#2LL", "Substitutes", CARA)
    await leader.db.link_player("#2LL", BOB, verified=True)
    await leader.ping(group="Substitutes")
    await leader.send()
    assert leader.here.sent[-1][0].endswith(f"\n<@{BOB}>")


async def test_a_ping_for_players_linked_to_nobody_in_the_server(leader):
    """Some are linked to people outside it, some not at all: the text is true for both."""
    await put(leader.db, leader.roster_id, "#2LL", "Confirmed", CARA)
    await put(leader.db, leader.roster_id, "#2YY", "Confirmed", None)
    leader.bot.outsiders = {ALICE, CARA}
    unlinked = "are linked to anybody in this server, so nobody can be pinged."
    assert await leader.ping() == f"❌ None of the players signed up for **January CWL** {unlinked}"
    assert await leader.ping(group="Confirmed") == (
        f"❌ None of the players in **Confirmed** on **January CWL** {unlinked}"
    )
    await leader.db.execute("UPDATE players SET clan_tag = '#D' WHERE player_tag IN ('#2LL', '#2YY')")
    assert await leader.ping("missing") == (
        f"❌ None of the players signed up for **January CWL** but not in **Alpha** {unlinked}"
    )


async def test_a_ping_for_those_who_havent_answered_says_who_it_cant_reach(leader):
    unlinked = "-# 2 more members haven't signed up but aren't linked, so they can't be pinged."
    leader.bot.outsiders = {CARA}
    assert (await leader.ping("unregistered")).splitlines()[1:3] == [
        "-# 1 more person isn't in this server, so they can't be pinged.",
        unlinked,
    ]
    await put(leader.db, leader.roster_id, "#2PP", "Confirmed", ALICE)  # so only Cara hasn't answered
    assert await leader.ping("unregistered") == (
        "❌ The **1** person who is in the clan with an account that hasn't answered for **January CWL** "
        f"isn't in this server, so nobody can be pinged.\n{unlinked}"
    )


async def test_the_ping_command_says_why_and_where(leader, still_manager):  # noqa: F811
    await put(leader.db, leader.roster_id, "#2LL", "Confirmed", CARA)
    await leader.db.execute("UPDATE players SET clan_tag = '#D' WHERE player_tag = '#2LL'")
    signups = f"⏱️ Signups for **January CWL** close {ts(at(DEADLINE), 'R')}."
    for ask, who, text, users in (
        (
            {},
            "**2** people who are signed up for **January CWL**",
            f"You're on the roster **January CWL**: {LINK}",
            [ALICE, CARA],
        ),
        (
            {"group": "confirmed"},
            "**1** person who is in **Confirmed** on **January CWL**",
            f"You're in **Confirmed** on the roster **January CWL**: {LINK}",
            [CARA],
        ),
        (
            {"option": "missing"},
            "**1** person who is signed up for **January CWL** but not in **Alpha**",
            f"You're signed up for **January CWL** but not in **Alpha** yet: {LINK}",
            [CARA],
        ),
        (
            {"option": "unregistered"},
            "**1** person who is in the clan with an account that hasn't answered for **January CWL**",
            f"{signups} {ASK} Sign up or choose **Not participating**: {LINK}",
            [ALICE],
        ),
    ):
        question = await leader.ping(**ask)
        assert question.splitlines()[0] == f"Ping {who} here in <#5>?"
        assert question.endswith(f"\n\n>>> {text}")
        said = await leader.send()
        people = who.split(" who ")[0]
        assert said == f"✅ Pinging {people} in <#5> for **January CWL**."
        names = " ".join(f"<@{u}>" for u in users)
        assert leader.here.sent[-1][0] == f"{text}\n{names}"


async def test_a_ping_in_another_channel(leader, still_manager):  # noqa: F811
    question = await leader.ping(channel=leader.rosters, message="War starts in an hour")
    text = f"**January CWL**: War starts in an hour\n{LINK}"
    assert question == (f"Ping **1** person who is signed up for **January CWL** in <#80>?\n\n>>> {text}")
    assert await leader.send() == "✅ Pinging **1** person in <#80> for **January CWL**."
    assert leader.rosters.sent[-1][0] == f"{text}\n<@{ALICE}>" and leader.here.sent == []


async def test_a_ping_goes_only_where_both_can_write(leader):
    it = leader.click()
    it.user = discord.Member.__new__(discord.Member)  # a real one: the channel check applies
    it.user._user, it.user.guild = FakeMember(LEADER), it.guild
    leader.rosters.closed_to = {LEADER}
    with pytest.raises(ResolveError, match="can't send messages in <#80>"):
        await leader.run("ping", it=it, channel=leader.rosters)
    leader.rosters.closed_to = {it.guild.me.id}
    with pytest.raises(ResolveError, match="^I .*Send Messages") as refused:
        await leader.ping(channel=leader.rosters)
    assert "<#80>" in str(refused.value)


async def test_no_ping_in_a_private_thread_the_bot_isnt_in(leader):
    """Commands work there, but the ping would never arrive."""
    leader.here.type = discord.ChannelType.private_thread
    del leader.bot.channels[5]
    with pytest.raises(ResolveError, match="I can't see <#5>.*somebody has to mention me in it first"):
        await leader.ping()


async def test_a_ping_for_a_roster_that_isnt_posted_has_no_link(leader):
    await repo.update_roster(leader.db, leader.roster_id, channel_id=None, message_id=None)
    assert (await leader.ping()).endswith(">>> You're on the roster **January CWL**.")
    assert (await leader.ping(message="Hello")).endswith(">>> **January CWL**: Hello")


async def test_a_link_in_the_leaders_words_isnt_repeated(leader):
    assert (await leader.ping(message=f"Look: {LINK}")).count(LINK) == 1


async def test_the_question_says_who_cant_be_reached(leader):
    """Only when it's for those who haven't answered: the others are on the roster."""
    assert (await leader.ping("unregistered")).splitlines()[1] == (
        "-# 2 more members haven't signed up but aren't linked, so they can't be pinged."
    )
    assert "linked" not in await leader.ping("everyone")
    await leader.db.link_player("#2YY", BOB)
    assert (await leader.ping("unregistered")).splitlines()[1] == (
        "-# 1 more member hasn't signed up but isn't linked, so they can't be pinged."
    )
    await leader.db.link_player("#2UU", BOB)
    assert "linked" not in await leader.ping("unregistered")


async def test_setting_the_automatic_ping_says_who_it_wont_reach(leader):
    said = await leader.run("autoping_set", hours_before_end=6)
    assert said.splitlines()[-1] == (
        "-# 2 members haven't signed up but aren't linked, so they can't be pinged."
    )
    await repo.update_roster(leader.db, leader.roster_id, min_th=17)  # none of them could sign up
    assert "linked" not in await leader.run("autoping_set", hours_before_end=6)


async def test_a_ping_for_nobody_says_why(leader):
    db, rid = leader.db, leader.roster_id
    assert await leader.ping("missing") == "❌ Everybody who signed up is in the clan."
    assert await leader.ping(group="Confirmed") == "❌ Nobody is in **Confirmed** yet."
    await repo.remove_member(db, rid, "#PQL")
    for option in ("everyone", "missing"):
        assert await leader.ping(option) == "❌ Nobody is signed up for **January CWL** yet."
    for tag, user in (("#PQL", ALICE), ("#2PP", ALICE), ("#2LL", CARA)):
        await put(db, rid, tag, "Not participating", user)
    assert await leader.ping("unregistered") == (
        "❌ Everybody in the clan who can sign up and has a linked account has answered.\n"
        "-# 2 more members haven't signed up but aren't linked, so they can't be pinged."
    )


async def test_a_ping_for_players_nobody_linked_says_so(leader):
    db, rid = leader.db, leader.roster_id
    await repo.remove_member(db, rid, "#PQL")
    await put(db, rid, "#2YY", "Confirmed", None)
    unlinked = "are linked, so nobody can be pinged."
    assert await leader.ping() == f"❌ None of the players signed up for **January CWL** {unlinked}"
    assert await leader.ping(group="Confirmed") == (
        f"❌ None of the players in **Confirmed** on **January CWL** {unlinked}"
    )
    assert await leader.ping("missing") == "❌ Everybody who signed up is in the clan."
    await db.execute("UPDATE players SET clan_tag = '#D' WHERE player_tag = '#2YY'")
    assert await leader.ping("missing") == (
        f"❌ None of the players signed up for **January CWL** but not in **Alpha** {unlinked}"
    )


@pytest.mark.parametrize("option", ["unregistered", "missing"])
async def test_a_ping_before_the_clan_has_been_read(leader, option):
    """Nobody would be in it, or everybody missing from it."""
    await leader.db.execute("DELETE FROM players")
    for typed in (None, "Come back!"):
        assert await leader.ping(option, message=typed) == (
            "❌ I haven't read the members of **Alpha** yet. Try again in a few minutes."
        )
    assert "Ping **1** person" in await leader.ping("everyone")


async def test_nobody_is_asked_to_sign_up_where_they_cant(leader):
    """Only a leader's own words make sense then."""
    db, rid = leader.db, leader.roster_id
    await repo.update_roster(db, rid, max_members=1)
    assert await leader.ping("unregistered") == (
        "❌ **January CWL** is full (1 of 1), so nobody else can sign up. Write a `message` to ping them "
        "anyway."
    )
    await repo.update_roster(db, rid, closed=1)
    assert await leader.ping("unregistered") == (
        "❌ Signups for **January CWL** are closed, so nobody can answer. Use `/roster open` first, or write "
        "a `message` to ping them anyway."
    )
    assert "Can you still play?" in await leader.ping("unregistered", message="Can you still play?")


@pytest.mark.parametrize(
    ("times", "opening"),
    [
        ({"end_time": None}, f"**January CWL** starts {ts(at(START), 'R')}."),
        ({"end_time": None, "start_time": None}, "Signups for **January CWL** are open."),
        ({"end_time": None, "start_time": at(-3)}, "Signups for **January CWL** are open."),
    ],
    ids=["only a start", "no times", "started"],
)
async def test_a_ping_for_answers_names_the_time_that_is_ahead(leader, times, opening):
    await repo.update_roster(leader.db, leader.roster_id, **times)
    assert f">>> ⏱️ {opening} {ASK}" in await leader.ping("unregistered")
