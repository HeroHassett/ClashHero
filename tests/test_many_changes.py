"""Many changes of a kind at once: after a break, on the day of the weekly promotions, when half a clan moves.
Up to four in a clan are a post each. From five on they are one post, with one ping, which says all that the
others would have said."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from discord.ext import commands
from test_clan_moves import FAR, NEW, OLD, posts, start, world  # noqa: F401
from test_collector import m, player_obj
from test_logs import CWL_WAR, M, raid_weekend

from clashhero import events as ev
from clashhero.cogs import _log_embeds as E
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import clan_link, player_link

PING = "<@&9>"
HOURS = timedelta(hours=5)


def tag(i: int) -> str:
    letters = "0289PYLQGRJCUV"
    return f"#2{letters[i // 14]}{letters[i % 14]}"


def name(i: int) -> str:
    return f"Alice_{i}"


def who(i: int) -> str:
    """How a post about many names her: as the title of a post of her own, with the same link."""
    return f"**[Alice\\_{i} ({tag(i)})]({player_link(tag(i))})**"


def member(i: int):
    return replace(M, tag=tag(i), name=name(i), town_hall=16, trophies=5000 + i)


def raid(i: int):
    return ev.RaidAttacksMade(
        OLD, tag(i), name(i), 2, 24_000 + i, 4, 6, datetime.now(UTC) + timedelta(days=1)
    )


KINDS = {
    "joins": lambda i: ev.MemberJoined(OLD, "Old Clan", member(i), 40),
    "leaves": lambda i: ev.MemberLeft(OLD, "Old Clan", member(i), 40),
    "roles": lambda i: ev.RoleChanged(OLD, "Old Clan", tag(i), name(i), "member", "admin"),
    "names": lambda i: ev.NameChanged(OLD, tag(i), f"Old_{i}", name(i)),
    "town halls": lambda i: ev.TownHallUpgraded(OLD, tag(i), name(i), 15, 16),
    "leagues": lambda i: ev.LeagueChanged(OLD, tag(i), name(i), "Electro League 32", "Electro League 33"),
    "war preferences": lambda i: ev.WarPreferenceChanged(OLD, tag(i), name(i), True),
    "capital gold": lambda i: ev.CapitalContribution(OLD, tag(i), name(i), 1500 + i),
    "raid attacks": raid,
    "moves": lambda i: ev.PlayerClanChanged(tag(i), name(i), OLD, FAR, "Far Clan"),
}
OF_A_CLAN_READ = ("joins", "leaves", "roles", "raid attacks")
OF_PLAYER_READS = tuple(kind for kind in KINDS if kind not in OF_A_CLAN_READ)
TITLES = {
    "joins": "Joins and leaves",
    "leaves": "Joins and leaves",
    "roles": "Role changes",
    "names": "Name changes",
    "town halls": "Town Hall upgrades",
    "leagues": "League changes",
    "war preferences": "War preferences",
    "capital gold": "Capital Gold contributions",
    "raid attacks": "Raid attacks",
    "moves": "Clan moves",
}
# The words of a post about one member that stand in the title or a heading of the one about many.
SAID_ABOVE = {
    "roles": "▲ Promoted to",
    "names": "Changed their name from",
    "town halls": "▲ Upgraded to",
    "leagues": "▲ Promoted to",
    "war preferences": "▲ Opted in to war",
    "capital gold": "Contributed",
    "raid attacks": "this raid weekend",
    "moves": "Left Old Clan now",
}


@pytest.fixture
async def clan(world, db):  # noqa: F811
    """The server's clan with every log about members, each pinging a role."""
    for log_type in (
        "join_leave", "role_change", "name_change", "town_hall", "league_change", "war_preference",
        "capital_contributions", "capital_raids", "upgrades", "super_troops",
    ):  # fmt: skip
        await db.set_clan_log(1, OLD, log_type, 1, ping_role_id=9)
    world.channels[1].posts.clear()
    return world


@pytest.fixture
def icons(monkeypatch):
    """Every icon is there, as long as in Discord."""

    class Uploaded(dict):
        def get(self, key, default=None):
            return f"<:{key}:{10**18}>"

    monkeypatch.setattr(EMOJIS, "_by_name", Uploaded())


def dispatch(bot, *events):
    """One read found all of this."""
    for e in events:
        bot.dispatch(e.event_name, e)


async def happen(bot, *events):
    """What the log says about it by the end of the minute."""
    posts(bot).clear()
    dispatch(bot, *events)
    await bot.heard()
    await bot.get_cog("Logs").flush_now()
    return list(posts(bot))


def shown(message) -> dict:
    """An embed without its time."""
    return {k: v for k, v in message.embed.to_dict().items() if k != "timestamp"}


def entry(embed, i) -> list[str]:
    """Alice number i's lines in a post about many."""
    _, _, after = embed.description.partition(who(i) + "\n")
    return after.partition("\n**[")[0].partition("\n\n")[0].split("\n")


def listed(message) -> list[str]:
    """The members of a post about many, from top to bottom."""
    return [line for line in message.embed.description.split("\n") if line.startswith("**[")]


def words(*lines) -> set[str]:
    return set(" ".join(lines).replace("*", "").replace("·", " ").split())


# ------------------------------------------------------------------ how many are a crowd


@pytest.mark.parametrize("kind", KINDS)
async def test_up_to_four_are_a_post_each(clan, kind):
    [alone] = await happen(clan, KINDS[kind](0))
    four = await happen(clan, *map(KINDS[kind], range(4)))
    assert [p.embed.title for p in four] == [f"Alice\\_{i} ({tag(i)})" for i in range(4)]
    assert shown(four[0]) == shown(alone)
    assert all(p.content == PING and p.view.children[0].label == "Profile" for p in four)
    assert all(p.embed.timestamp is not None for p in four)


@pytest.mark.parametrize("kind", KINDS)
async def test_five_are_one_post_with_one_ping(clan, kind):
    [post] = await happen(clan, *map(KINDS[kind], range(5)))
    assert post.content == PING
    assert (post.embed.author.name, post.embed.author.icon_url) == ("Old Clan", "u")
    assert post.embed.title == TITLES[kind]
    assert post.embed.footer.text.startswith("5 ") and post.embed.timestamp is not None


@pytest.mark.parametrize("kind", KINDS)
async def test_it_says_all_that_the_others_would_have_said(clan, icons, kind):
    events = [KINDS[kind](i) for i in range(5)]
    for e in events:
        clan.coc.players[e.member.tag if hasattr(e, "member") else e.player_tag] = heroes()
    alone = [(await happen(clan, e))[0].embed for e in events]
    [post] = await happen(clan, *events)
    above = words(SAID_ABOVE.get(kind, "").replace("▲", EMOJIS.get("ui_arrow_up")))
    for i, single in enumerate(alone):
        assert words(single.description) - words(*entry(post.embed, i)) == above


def heroes():
    """A profile with six heroes: the longest that a post about a member gets."""
    levels = {"Barbarian King": 105, "Archer Queen": 104, "Grand Warden": 80, "Royal Champion": 55}
    raw = [{"name": n, "level": lvl, "village": "home"} for n, lvl in levels.items()]
    raw += [{"name": "Minion Prince", "level": 90, "village": "home"}]
    raw += [{"name": "Dragon Duke", "level": 20, "village": "home"}]
    return player_obj(_raw_data={"heroes": raw}, town_hall=18, trophies=5432, war_stars=3221)


@pytest.mark.parametrize("kind", KINDS)
async def test_all_fifty_members_fit(clan, icons, kind):
    events = [KINDS[kind](i) for i in range(50)]
    for i in range(50):
        clan.coc.players[tag(i)] = heroes()
    pages = await happen(clan, *events)
    assert sorted(line for p in pages for line in listed(p)) == sorted(who(i) for i in range(50))
    assert all(len(p.embed.description) <= 4096 and len(p.embed) <= 6000 for p in pages)
    assert [p.content for p in pages] == [PING] + [None] * (len(pages) - 1)
    if len(pages) > 1:
        assert [p.embed.title for p in pages] == [
            f"{TITLES[kind]} ({n}/{len(pages)})" for n in range(1, len(pages) + 1)
        ]


async def test_each_clan_and_each_log_counts_on_its_own(clan, db):
    await db.set_clan_log(1, NEW, "role_change", 1)
    roles = [KINDS["roles"](i) for i in range(6)]
    elsewhere = [replace(e, clan_tag=NEW, clan_name="New Clan") for e in roles[3:]]
    assert len(await happen(clan, *roles[:3], *elsewhere, *map(KINDS["joins"], range(3)))) == 9


async def test_what_two_reads_of_a_clan_find_isnt_added_up(clan):
    posts(clan).clear()
    dispatch(clan, *map(KINDS["roles"], range(3)))
    await clan.heard()
    dispatch(clan, *map(KINDS["roles"], range(3, 6)))
    await clan.heard()
    assert len(posts(clan)) == 6


async def test_a_log_nobody_follows_stays_quiet(clan, db):
    await db.set_clan_log(1, OLD, "role_change", None)
    assert await happen(clan, *map(KINDS["roles"], range(6))) == []


# ------------------------------------------------------------------ when they go out


@pytest.mark.parametrize("many", [1, 5])
@pytest.mark.parametrize("kind", OF_A_CLAN_READ)
async def test_what_a_clan_read_finds_goes_out_right_away(clan, kind, many):
    posts(clan).clear()
    dispatch(clan, *map(KINDS[kind], range(many)))
    await clan.heard()
    assert len(posts(clan)) == 1


@pytest.mark.parametrize("kind", OF_PLAYER_READS)
async def test_what_player_reads_find_is_collected_for_a_minute(clan, kind):
    """Every member is a read of its own, so nobody knows when the last one is through."""
    posts(clan).clear()
    for i in range(5):
        dispatch(clan, KINDS[kind](i))
        await clan.heard()
    assert posts(clan) == []
    await clan.get_cog("Logs").flush_now()
    assert len(posts(clan)) == 1
    await clan.get_cog("Logs").flush_now()
    assert len(posts(clan)) == 1


async def test_what_comes_while_a_batch_goes_out_is_in_the_next_one(clan, monkeypatch):
    cog = clan.get_cog("Logs")
    look_up = cog._player_context

    async def the_minute_ends(*args):
        found = await look_up(*args)
        await cog.flush_now()
        return found

    monkeypatch.setattr(cog, "_player_context", the_minute_ends)
    assert len(await happen(clan, KINDS["names"](0))) == 1


async def test_the_whole_way_from_a_read_of_the_clan(clan):
    """Three joined and two left between two reads of the clan."""
    clan.coc.clan(OLD, "Old Clan", *(m(tag(i), name(i)) for i in range(3)))
    await clan.read(OLD)
    [post] = posts(clan)
    assert post.embed.description.count("**[") == 5 and post.embed.footer.text == "5 changes · now 3/50"
    assert "**[Bob (#B)](" in post.embed.description


async def test_the_whole_way_from_a_read_of_the_raid_weekend(clan):
    """Five members attacked between two reads of it."""
    end = datetime.now(UTC) + timedelta(days=1)

    async def get_raid_log(tag, limit):
        return [weekend]

    clan.coc.get_raid_log = get_raid_log
    for attacks in (1, 3):
        [weekend] = raid_weekend(end, attacks)
        [one] = weekend.members
        weekend.members = [NS(**{**vars(one), "tag": tag(i), "name": name(i)}) for i in range(5)]
        await clan.collector._poll_raid(OLD)
        await clan.heard()
    [post] = posts(clan)
    assert post.embed.title == "Raid attacks" and post.embed.footer.text == "5 raiders"


# ------------------------------------------------------------------ what's in it


async def test_joins_and_leaves_are_under_their_headings(clan):
    events = [KINDS["leaves"](0), KINDS["joins"](1), KINDS["leaves"](2), KINDS["joins"](3), KINDS["joins"](4)]
    [post] = await happen(clan, *events)
    order = ["▲ **Joined**", who(1), who(3), who(4), "▼ **Left**", who(0), who(2)]
    assert [line for line in post.embed.description.split("\n") if line in order] == order
    assert post.embed.color == E.BLUE


@pytest.mark.parametrize(
    ("kind", "up", "down"),
    [
        ("roles", "Promoted", "Demoted"),
        ("leagues", "Promoted", "Dropped"),
        ("war preferences", "Opted in", "Opted out"),
    ],
)
async def test_ups_and_downs_are_under_their_headings(clan, kind, up, down):
    turned = {
        "roles": {"old_role": "admin", "new_role": "member"},
        "leagues": {"old_league": "Electro League 33", "new_league": "Electro League 32"},
        "war preferences": {"opted_in": False},
    }[kind]
    events = [KINDS[kind](i) for i in range(6)]
    events[1::2] = [replace(e, **turned) for e in events[1::2]]
    [post] = await happen(clan, *events)
    first, second = post.embed.description.split("\n\n")
    assert first.startswith(f"▲ **{up}**\n") and all(who(i) in first for i in (0, 2, 4))
    assert second.startswith(f"▼ **{down}**\n") and all(who(i) in second for i in (1, 3, 5))
    [post] = await happen(clan, *map(KINDS[kind], range(5)))
    assert down not in post.embed.description and post.embed.color == E.GREEN


async def test_a_first_league_is_neither_up_nor_down(clan):
    events = [replace(KINDS["leagues"](i), old_league=None) for i in range(2)]
    [post] = await happen(clan, *events, *map(KINDS["leagues"], range(2, 5)))
    _, last = post.embed.description.split("\n\n")
    assert last.startswith(f"**Now in**\n{who(0)}\n**Electro League 33** · was Unranked")


@pytest.mark.parametrize(
    ("kind", "most"),
    [
        ("joins", {"member": replace(member(3), town_hall=18)}),
        ("leaves", {"member": replace(member(3), town_hall=18)}),
        ("roles", {"new_role": "coLeader"}),
        ("town halls", {"new_level": 18}),
        ("leagues", {"new_league": "Legend League I"}),
        ("capital gold", {"amount": 9000}),
        ("raid attacks", {"loot": 90_000}),
    ],
)
async def test_the_most_comes_first(clan, kind, most):
    events = [KINDS[kind](i) for i in range(5)]
    events[3] = replace(events[3], **most)
    [post] = await happen(clan, *events)
    assert listed(post)[0] == who(3)


async def test_equals_go_by_name(clan):
    [post] = await happen(clan, *map(KINDS["roles"], (3, 1, 4, 0, 2)))
    assert listed(post) == [who(i) for i in range(5)]


async def test_a_page_that_goes_on_has_the_heading_again(clan, icons):
    for i in range(30):
        clan.coc.players[tag(i)] = heroes()
    pages = await happen(clan, *map(KINDS["joins"], range(30)), *map(KINDS["leaves"], range(30, 32)))
    assert len(pages) > 2
    joined = f"{EMOJIS.get('ui_arrow_up')} **Joined**\n"
    assert all(p.embed.description.startswith(joined) for p in pages[:-1])
    assert pages[-1].embed.description.count("**Left**") == 1


async def test_a_missing_profile_costs_only_its_own_heroes(clan, icons):
    for i in range(4):  # the fifth can't be fetched
        clan.coc.players[tag(i)] = heroes()
    [post] = await happen(clan, *map(KINDS["joins"], range(5)))
    assert "3,221" in " ".join(entry(post.embed, 0))
    assert words(*entry(post.embed, 4)) == {
        f"{EMOJIS.town_hall(16)}\u206016", f"{EMOJIS.league('Legend League')}\u20605,004"
    }  # fmt: skip


async def test_one_that_fails_doesnt_cost_the_others_their_place(clan, monkeypatch):
    real = clan.get_cog("Logs")._seen_elsewhere

    async def broken(e):
        if e.member.tag == tag(3):
            raise RuntimeError("no such luck")
        return await real(e)

    monkeypatch.setattr(clan.get_cog("Logs"), "_seen_elsewhere", broken)
    [post] = await happen(clan, *map(KINDS["leaves"], range(6)))
    assert [who(i) in post.embed.description for i in range(6)] == [True, True, True, False, True, True]


# ------------------------------------------------------------------ after a break


def late_lines(embed) -> list[int]:
    return [n for n, x in enumerate(embed.description.split("\n")) if x.startswith("-# Some time between")]


@pytest.mark.parametrize("kind", [k for k in KINDS if k != "raid attacks"])
async def test_after_a_break_it_says_so_once_on_top(clan, kind):
    since = datetime.now(UTC) - HOURS
    [post] = await happen(clan, *(replace(KINDS[kind](i), since=since) for i in range(5)))
    assert late_lines(post.embed) == [0] and post.embed.timestamp is None


@pytest.mark.parametrize("kind", OF_PLAYER_READS)
async def test_a_member_who_was_away_doesnt_make_the_others_late(clan, kind):
    events = [KINDS[kind](i) for i in range(5)]
    events[2] = replace(events[2], since=datetime.now(UTC) - HOURS)
    [post] = await happen(clan, *events)
    [at] = late_lines(post.embed)
    assert post.embed.timestamp is not None
    assert post.embed.description.split("\n")[at] in entry(post.embed, 2)


# ------------------------------------------------------------------ where leavers went


THERE = "-# Joined New Clan (#NEW)"
OWN = f"{THERE} · one of this server's clans"


def leavers_of(bot, many=5):
    """In the game, ``many`` members of the clan have left it."""
    for i in range(many):
        bot.coc.players[tag(i)] = player_obj(tag=tag(i), name=name(i), clan=None)
    return [KINDS["leaves"](i) for i in range(many)]


async def join(bot, clan_tag, *numbers):
    """The read of another clan, or of their own profiles if nobody follows it, finds them there."""
    for i in numbers:
        if clan_tag == NEW:
            dispatch(bot, ev.MemberJoined(NEW, "New Clan", member(i), 2))
        else:
            dispatch(bot, ev.PlayerClanChanged(tag(i), name(i), OLD, clan_tag, "Far_Clan"))
    await bot.heard()


async def test_where_they_went_is_in_there_from_the_start(clan, db):
    for i in (0, 1):
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, '')",
            (tag(i), name(i), NEW),
        )
    [post] = await happen(clan, *leavers_of(clan))
    assert [entry(post.embed, i)[1:] for i in range(3)] == [[OWN], [OWN], []]
    assert post.edits == 0
    [elsewhere] = posts(clan, 3)[-1:]  # in the other server it's just a clan
    assert entry(elsewhere.embed, 0)[1:] == [THERE]


async def test_where_they_went_is_added_to_the_post(clan):
    """Found within the next minutes: one change of the post for all of them, and no post of their own."""
    [post] = await happen(clan, *leavers_of(clan))
    await join(clan, NEW, 0, 2)
    await join(clan, FAR, 3)
    await clan.get_cog("Logs").flush_now()
    assert [entry(post.embed, i)[1:] for i in range(5)] == [
        [OWN], [], [OWN], ["-# Joined Far\\_Clan (#FAR)"], []
    ]  # fmt: skip
    assert (len(posts(clan)), post.edits) == (1, 1)
    assert entry(posts(clan, 3)[-1].embed, 0)[1:] == [THERE]
    await clan.get_cog("Logs").flush_now()
    assert post.edits == 1


async def test_where_they_went_is_added_while_the_post_is_on_its_way(clan):
    posts(clan).clear()
    clan.channels[1].takes = 0.1
    dispatch(clan, *leavers_of(clan))
    async with asyncio.timeout(5):
        while not any(leave.posts for leave in clan.get_cog("Logs")._left.values()):
            await asyncio.sleep(0.001)  # until the other server has it
    await join(clan, NEW, 1)
    await clan.get_cog("Logs").flush_now()
    [post] = posts(clan)
    assert entry(post.embed, 1)[1:] == [OWN]


async def test_there_is_room_for_where_everybody_went(clan, icons):
    events = leavers_of(clan, 50)
    pages = await happen(clan, *events)
    await join(clan, NEW, *range(50))
    await clan.get_cog("Logs").flush_now()
    assert sum(p.embed.description.count(OWN) for p in pages) == 50
    assert all(len(p.embed.description) <= 4096 and p.edits == 1 for p in pages)


@pytest.fixture
async def left_before_a_restart(clan, start):  # noqa: F811
    """So many have left, and the bot started again before it knew where they are: the last one in a clan that
    nobody follows, the others in the server's other clan."""

    async def left_before_a_restart(many):
        *most, last = people = [m(tag(i), name(i)) for i in range(many)]
        clan.coc.clan(OLD, "Old Clan", m("#B", "Bob"), *people)
        for p in people:
            clan.coc.players[p.tag] = player_obj(tag=p.tag, name=p.name, clan=NS(tag=OLD, name="Old Clan"))
        await clan.read(OLD, *(p.tag for p in people))
        clan.coc.clan(OLD, "Old Clan", m("#B", "Bob"))
        await clan.read(OLD)
        bot = await start()
        posts(bot).clear()
        posts(bot, 3).clear()
        bot.coc.clan(NEW, "New Clan", *most)
        bot.coc.players[last.tag] = player_obj(
            tag=last.tag, name=last.name, clan=NS(tag=FAR, name="Far_Clan")
        )
        return bot

    return left_before_a_restart


@pytest.mark.parametrize(("many", "messages"), [(4, 4), (5, 1)])
async def test_where_they_went_after_a_restart(left_before_a_restart, many, messages):
    """The posts about their leaves can't be changed any more."""
    bot = await left_before_a_restart(many)
    await bot.read(NEW, tag(many - 1))
    assert [p.content for p in posts(bot)] == [PING] * messages


async def test_what_the_post_about_many_moves_says(left_before_a_restart):
    bot = await left_before_a_restart(5)
    await bot.read(NEW, tag(4))
    [post], [elsewhere] = posts(bot), posts(bot, 3)
    new, far = (
        f"Now in **[New Clan]({clan_link(NEW)})** `#NEW`",
        f"Now in **[Far\\_Clan]({clan_link(FAR)})** `#FAR`",
    )
    assert post.embed.description.split("\n") == [
        "▲ **To this server's clans**",
        *(line for i in range(4) for line in (who(i), new)),
        "",
        "**To other clans**",
        *(who(4), far),
    ]
    assert elsewhere.embed.description.startswith(f"**To other clans**\n{who(0)}\n{new}\n")
    assert post.embed.footer.text == "5 moves"


async def test_a_deleted_post_isnt_replaced(clan):
    """Not five posts about where five leavers went in place of one that somebody deleted."""
    [post] = await happen(clan, *leavers_of(clan))

    async def gone(**kwargs):
        raise discord.NotFound(NS(status=404, reason="gone"), "Unknown Message")

    post.edit = gone
    await join(clan, NEW, *range(5))
    await clan.get_cog("Logs").flush_now()
    assert len(posts(clan)) == 1


async def test_where_they_went_isnt_lost_while_discord_has_trouble(clan, quick_clock):
    [post] = await happen(clan, *leavers_of(clan))
    edit, down = post.edit, True

    async def edit_when_up(**kwargs):
        if down:
            raise discord.DiscordServerError(NS(status=503, reason="Service Unavailable", headers={}), "")
        await edit(**kwargs)

    post.edit = edit_when_up
    await join(clan, NEW, 1)
    await clan.get_cog("Logs").flush_now()
    assert entry(post.embed, 1)[1:] == []
    down = False
    await clan.get_cog("Logs").flush_now()
    assert entry(post.embed, 1)[1:] == [OWN] and post.edits == 1


async def test_an_edit_that_hangs_doesnt_hold_up_the_next_batch_for_long(clan, quick_clock):
    [post] = await happen(clan, *leavers_of(clan))

    async def hang(**kwargs):
        await asyncio.Event().wait()

    post.edit = hang
    await join(clan, NEW, 1)
    began = quick_clock()
    await clan.get_cog("Logs").flush_now()
    assert quick_clock() - began < 120


# ------------------------------------------------------------------ the bot stops


@pytest.fixture
def disconnected(monkeypatch):
    async def close(self):
        pass

    monkeypatch.setattr(discord.AutoShardedClient, "close", close)


@pytest.mark.parametrize(("many", "messages"), [(4, 4), (5, 1)])
async def test_what_waits_for_the_minute_goes_out_when_the_bot_stops(clan, disconnected, many, messages):
    posts(clan).clear()
    dispatch(clan, *map(KINDS["leagues"], range(many)))
    await clan.close()
    said = "\n".join(f"{p.embed.title} {p.embed.description}" for p in posts(clan))
    assert len(posts(clan)) == messages and all(f"({tag(i)})" in said for i in range(many))


@pytest.mark.parametrize("many", [1, 5])
async def test_a_join_that_waits_for_the_profile_goes_out_when_the_bot_stops(clan, disconnected, many):
    """The game's API is slow: they go out with what the clan's member list says."""

    async def never(tag):
        await asyncio.Event().wait()

    clan.coc.get_player = never
    posts(clan).clear()
    dispatch(clan, *map(KINDS["joins"], range(many)))
    await asyncio.sleep(0.05)
    assert posts(clan) == []
    async with asyncio.timeout(2):
        await clan.close()
    [post] = posts(clan)
    assert post.embed.description.count("5,00") == many


async def test_a_place_that_takes_long_doesnt_hold_up_a_bot_that_stops(clan, db, disconnected):
    """The result itself is out already."""

    class Places(commands.Cog, name="CWL"):
        async def place_after_round(self, clan_tag, round_no):
            await asyncio.Event().wait()

    await clan.add_cog(Places())
    await db.set_clan_log(1, OLD, "war_state", 1)
    war = {**CWL_WAR, "clan_tag": OLD, "end_time": datetime.now(UTC).isoformat()}
    posts(clan).clear()
    dispatch(clan, ev.WarStateChanged(OLD, war, "inWar", "warEnded"))
    async with asyncio.timeout(5):
        while not posts(clan):
            await asyncio.sleep(0.001)
    async with asyncio.timeout(2):
        await clan.close()
    assert len(posts(clan)) == 1


async def test_the_new_clan_is_added_when_the_bot_stops(clan, disconnected):
    [post] = await happen(clan, *leavers_of(clan))
    await join(clan, NEW, 4)
    await clan.close()
    assert entry(post.embed, 4)[1:] == [OWN]


async def test_a_move_found_after_a_restart_goes_out_when_the_bot_stops(left_before_a_restart, disconnected):
    bot = await left_before_a_restart(6)
    await bot.collector._poll_clan(NEW, datetime.now(UTC))
    await bot.heard()
    assert posts(bot) == []
    await bot.close()
    assert len(posts(bot)) == 1


async def test_stopping_doesnt_wait_long_for_many_posts(clan, disconnected, quick_clock):
    """Docker kills the bot when it hasn't stopped after 10 seconds."""
    clan.channels[1].takes = 3600
    dispatch(clan, *(KINDS[kind](i) for kind in KINDS for i in range(5)))
    began = quick_clock()
    await clan.close()
    assert quick_clock() - began < 8


# ------------------------------------------------------------------ the posts that were about many before


async def test_only_the_first_page_of_a_post_pings(clan, icons):
    changes = tuple(("Troop", f"Troop {n}", n, n + 1) for n in range(1, 30))
    pages = await happen(clan, *(ev.UnitsUpgraded(OLD, tag(i), name(i), 16, changes) for i in range(5)))
    assert len(pages) > 1 and [p.content for p in pages] == [PING] + [None] * (len(pages) - 1)
