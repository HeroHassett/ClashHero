"""/war remaining: the attacks used and their stars, who's left (battle day only for pings), who
missed (the last war, or any stored war picked from a list), the round menu during CWL, and the
Attacks button that stays with its war."""

import asyncio
import re
from datetime import datetime
from types import SimpleNamespace as NS

import coc as coc_lib
import discord
import pytest
from test_api_outage import gateway_error, maintenance, war_bot
from test_roster_flows import FakeGuild
from test_war import interaction_for
from test_war_buttons import WarCoc, click, ids, regular_war, store_round

from clashhero.cogs import _war_views as V
from clashhero.cogs.war import War
from clashhero.repos import war as war_repo
from clashhero.utils.resolve import ResolveError


def cog_for(db, war):
    return War(NS(db=db, coc=WarCoc(war), get_guild=lambda gid: None, get_cog=lambda name: None))


async def store_war(
    db,
    *,
    clan="#2QQ",
    opp="Rivals",
    state="warEnded",
    war_type="random",
    rnd=None,
    prep="2026-12-01T08:00:00+00:00",
    members=(),
    attacks=(),
    seen=True,
    per=2,
):
    """A stored war: ``members`` (tag, name, th) in lineup order; ``attacks`` (attacker, stars).
    ``seen``: the bot saw every attack of ours (else the war log counts one more)."""
    ours = sum(1 for _ in attacks)
    await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_round, state, team_size, "
        "attacks_per_member, preparation_start, start_time, end_time, clan_attacks, result, clan_name) "
        "VALUES (?, '#OPP', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Us')",
        (clan, opp, war_type, rnd, state, len(members), per, prep, prep, "2026-12-02T08:00:00+00:00",
         ours + (0 if seen else 1), "win" if state == "warEnded" else None),
    )  # fmt: skip
    war_id = (await db.fetchone("SELECT MAX(id) AS id FROM wars"))["id"]
    for i, (tag, name, th) in enumerate(members, 1):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            (war_id, tag, name, th, i),
        )
    for order, (tag, stars) in enumerate(attacks, 1):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#X', ?, 50, 1, 0, 's')",
            (war_id, order, tag, stars),
        )
    return war_id


LINEUP = (("#A", "Alice", 18), ("#B", "Bob", 17), ("#C", "Cy", 16))


async def test_remaining_counts_the_attacks_used_and_their_stars(db):
    _, e, _ = await cog_for(db, regular_war()).render_remaining(1, "#2QQ", mention=False)
    assert "**1**/4 attacks used" in e.description
    assert "**3** attacks left · **2** players" in e.description


async def test_remaining_in_preparation_lists_and_pings_nobody(db):
    await db.link_player("#B", 77)
    w = regular_war()
    w.state, w.attacks, w.opponent.attacks = "preparation", [], []
    above, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=True)
    assert above == []
    assert "battle day starts" in e.description and "until battle day" in e.description
    assert "attack left" not in e.description and "Bob" not in e.description


async def test_remaining_after_the_war_ended_names_who_missed_and_pings_nobody(db):
    await db.link_player("#B", 77)
    w = regular_war()
    w.state = "warEnded"
    above, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=True)
    assert above == []
    assert "ended" in e.description and "**2 attacks missed**" in e.description
    assert "left" not in e.description


# ------------------------------------------------------------------ mention


@pytest.fixture
def manager(monkeypatch):
    """Whoever runs the command may ping."""
    from clashhero.utils import checks

    async def may(interaction, scope="bot"):
        return True

    monkeypatch.setattr(checks, "has_permission", may)


async def remaining(cog, **options):
    """/war remaining with these options: the messages it sends."""
    _, interaction, sent = interaction_for(cog.bot.db)
    interaction.client = cog.bot
    await War.remaining.callback(cog, interaction, **options)
    return sent


async def test_mention_says_when_nobody_could_be_pinged(db, manager):
    """The answer looked just like the one without mention."""
    [message] = await remaining(cog_for(db, regular_war()), clan="#2QQ", mention=True)
    assert message["content"] == (
        "None of them have a linked Discord account on this server, so nobody was pinged."
    )
    assert "Bob" in message["embed"].description


async def test_mention_names_whom_it_could_not_ping(db, manager):
    w = regular_war()
    w.opponent.members.append(NS(tag="#C", name="Cy", town_hall=17, map_position=3))  # not linked
    w.opponent.members[0].name = "@everyone"
    await db.link_player("#A", 66)  # has left the server
    await db.link_player("#B", 77)
    cog = cog_for(db, w)
    cog.bot.get_guild = lambda gid: FakeGuild(gid, without=[66])
    [message] = await remaining(cog, clan="#2QQ", mention=True)
    assert message["content"] == "<@77>\nNot on this server: @\u200beveryone\n(1 more not linked)"
    assert message["allowed_mentions"].users is True and message["allowed_mentions"].everyone is False


async def test_mention_adds_nothing_when_everybody_has_attacked(db, manager):
    w = regular_war()
    w.attacks_per_member = 1
    w.attacks = [NS(attacker_tag=t, defender_tag="#X", stars=3) for t in ("#A", "#B")]
    [message] = await remaining(cog_for(db, w), clan="#2QQ", mention=True)
    assert message["content"] is None and "Everyone has used all" in message["embed"].description


async def test_mention_pings_for_a_picked_war_that_is_on(db, manager):
    await db.add_guild_clan(1, "#2QQ")
    await db.link_player("#B", 77)
    war_id = await store_war(db, state="inWar", members=LINEUP)
    cog = cog_for(db, begun(regular_war()))
    cog.bot.get_guild = FakeGuild
    [message] = await remaining(cog, war_id=str(war_id), mention=True)
    assert message["content"] == "<@77>\n(1 more not linked)"
    assert message["allowed_mentions"].users is True


async def test_mention_with_a_picked_war_the_game_no_longer_shows(db, manager):
    """Its log went private on battle day: somebody may have attacked since the bot last saw it."""
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, state="inWar", members=LINEUP)
    [message] = await remaining(cog_for(db, None), war_id=str(war_id), mention=True)
    assert message["content"].startswith("Nobody was pinged: these are the last attacks the bot saw")


ACCOUNTS = "`mention` pings a clan's players. Leave out `player` and `user` to use it."


@pytest.mark.parametrize(
    ("options", "why"),
    [
        ({"player": "#2PP"}, ACCOUNTS),
        ({"user": NS(id=77)}, ACCOUNTS),
        (
            {"kind": NS(value="missed")},
            "`mention` is for attacks that are left. Nobody can make up a missed one.",
        ),
    ],
    ids=["player", "user", "missed"],
)
async def test_mention_is_refused_where_there_is_nobody_to_ping(db, manager, options, why):
    await db.link_player("#A", 77)
    with pytest.raises(ResolveError) as refused:
        await remaining(cog_for(db, regular_war()), clan="#2QQ", mention=True, **options)
    assert str(refused.value) == why


@pytest.mark.parametrize("picked", [False, True], ids=["the newest", "picked"])
async def test_mention_is_refused_once_the_war_is_over(db, manager, picked):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=LINEUP)
    w = regular_war()
    w.state = "warEnded"
    with pytest.raises(ResolveError) as refused:
        await remaining(cog_for(db, w), war_id=str(war_id) if picked else None, mention=True)
    assert str(refused.value) == "`mention` is for attacks that are left. This war is over."


async def test_refresh_goes_on_after_the_war_under_a_message_with_pings(db):
    w = regular_war()
    w.state = "warEnded"
    cog = cog_for(db, w)
    cog.bot.get_cog = {"War": cog}.get
    interaction, edited, _, _ = click(5, runner=5)
    interaction.client, interaction.guild_id = cog.bot, 1
    await V.RemainingRefreshButton("#2QQ", mention=True).callback(interaction)
    [edit] = edited
    assert edit["content"] is None and edit["embed"].title == "Missed attacks"


# ------------------------------------------------------------------ who missed


async def test_missed_in_the_clans_last_ended_war(db):
    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, prep="2026-11-20T08:00:00+00:00", members=LINEUP, attacks=[("#A", 3)], per=1)
    war_id = await store_war(
        db, opp="Latest", war_type="cwl", rnd=3, members=LINEUP, attacks=[("#A", 3), ("#B", 2)], per=1
    )
    await store_war(db, opp="Ongoing", state="inWar", prep="2026-12-03T08:00:00+00:00", members=LINEUP)
    assert (await war_repo.last_ended_war(db, "#2QQ"))["id"] == war_id
    e, view = await cog_for(db, None).render_stored(1, war_id)
    assert e.description.startswith("CWL round 3 vs **Latest** · ended")
    assert "**2**/3 attacks used" in e.description
    assert "**1 attack missed**" in e.description and "**3.**" in e.description and "Cy" in e.description
    assert "Alice" not in e.description and "Bob" not in e.description


async def test_a_stored_war_whose_attacks_werent_all_seen_names_nobody(db):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=LINEUP, attacks=[("#A", 3)], seen=False)
    e, _ = await cog_for(db, None).render_stored(1, war_id)
    assert "didn't see every attack" in e.description and "Bob" not in e.description
    # The war log's count of our attacks, not only of those the bot saw.
    assert "**2**/6 attacks used, the bot saw **1** of them\n★★★ **1**\n" in e.description


async def test_a_stored_war_that_ended_unseen(db):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=LINEUP, attacks=[("#A", 3), ("#B", 2)])
    await db.execute("UPDATE wars SET result = NULL")
    e, _ = await cog_for(db, None).render_stored(1, war_id)
    assert "⚔️ **2** attacks seen\n★★★ **1** · ★★☆ **1**\n" in e.description
    assert "didn't see the end of this war, so it can't tell who missed" in e.description
    assert "/6" not in e.description and "Bob" not in e.description


# ------------------------------------------------------------------ who has left the clan


async def membership(db, *events, read="2026-12-31T08:00:00+00:00"):
    """Joins and leaves as the bot noted them, oldest first: (clan, tag, kind, time), maybe with the
    time of the clan's read before. ``read``: when #2QQ was last read."""
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
        "VALUES (?, ?, ?, ?, ?)",
        [(*e, None)[:5] for e in events],
    )
    await db.execute(
        "INSERT OR REPLACE INTO clans (clan_tag, name, updated_at) VALUES ('#2QQ', 'Us', ?)", (read,)
    )


def line_of(e, name):
    text = "\n".join([e.description, *(f.value for f in e.fields)])
    return next(line for line in text.split("\n") if name in line)


FIVE = [("#A", "Alice", 18), ("#B", "Bob", 17), ("#C", "Cy", 16), ("#D", "Dee", 15), ("#E", "Eve", 14)]


def gone(e):
    """Who of the five has " · left the clan" after their name."""
    return [name for _, name, _ in FIVE if line_of(e, name).endswith(" · left the clan")]


async def test_a_stored_war_marks_who_had_left_the_clan_when_it_ended(db):
    await db.add_guild_clan(1, "#2QQ")
    await db.add_guild_clan(1, "#ELSE")
    war_id = await store_war(db, members=FIVE)  # it ended on December 2 at 08:00
    await membership(
        db,
        ("#2QQ", "#A", "leave", "2026-12-01T20:00:00+00:00"),  # left and stayed away
        ("#2QQ", "#B", "leave", "2026-12-01T10:00:00+00:00"),  # left and came back
        ("#2QQ", "#B", "join", "2026-12-02T07:00:00+00:00"),
        ("#ELSE", "#C", "join", "2026-12-01T21:00:00+00:00"),  # moved away: the join noted first
        ("#2QQ", "#C", "leave", "2026-12-01T21:05:00+00:00"),
        ("#2QQ", "#D", "join", "2026-12-01T09:00:00+00:00"),  # moved here: the join noted first
        ("#ELSE", "#D", "leave", "2026-12-01T09:05:00+00:00"),
        ("#2QQ", "#E", "leave", "2026-12-02T09:00:00+00:00"),  # left after the end
    )
    e, _ = await cog_for(db, None).render_stored(1, war_id)
    assert gone(e) == ["Alice", "Cy"]
    assert "▼ **10** attacks missed · **5** players (**2** had left the clan)" in e.description


async def test_nobody_is_marked_who_may_have_been_back_when_the_war_ended(db):
    """The bot can be down around the end of a war, or the clan not be followed for a while: people
    come back then without the bot seeing when."""
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=FIVE)  # it ended on December 2 at 08:00
    left, noted = "2026-12-01T20:00:00+00:00", "2026-12-02T10:00:00+00:00"
    await membership(
        db,
        *(("#2QQ", tag, "leave", left) for tag, _, _ in FIVE),
        ("#2QQ", "#A", "join", noted, "2026-12-02T03:00:00+00:00"),  # the clan not read for seven hours
        ("#2QQ", "#B", "join", noted, "2026-12-02T09:59:00+00:00"),  # still away a minute before
        ("#2QQ", "#C", "join", noted),  # from before the bot kept when the read before was
        ("#2QQ", "#D", "leave", noted, "2026-12-02T09:59:00+00:00"),  # so she had come back, unseen
    )
    await db.execute(  # Eve is in the clan again too: her join went unseen
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#E', 'Eve', '#2QQ', 'x')"
    )
    e, _ = await cog_for(db, None).render_stored(1, war_id)
    assert gone(e) == ["Bob", "Cy"]


@pytest.mark.parametrize(("read", "marked"), [("03:00", []), ("07:58", ["Alice"]), ("08:01", ["Alice"])])
async def test_the_marks_wait_until_the_clan_was_read_around_the_end(db, read, marked):
    """After an outage a war's end can be found before the clan is read again. Without one its last
    read is a minute or two old when the war ends, which is good enough."""
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=FIVE)  # it ended on December 2 at 08:00
    leave = ("#2QQ", "#A", "leave", "2026-12-01T20:00:00+00:00")
    await membership(db, leave, read=f"2026-12-02T{read}:00+00:00")
    e, _ = await cog_for(db, None).render_stored(1, war_id)
    assert gone(e) == marked


async def test_the_live_war_marks_who_is_outside_the_clan(db):
    """On battle day by the clan each player is in now; once it's over, by when it ended."""
    await db.add_guild_clan(1, "#2QQ")
    await db.executemany(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
        [("#A", "Alice", None), ("#B", "Bob", "#2QQ")],
    )
    await db.link_player("#A", 77)
    w = regular_war()  # it ends on December 5 at 09:00
    above, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=True)
    assert line_of(e, "Alice").endswith("<@77> · outside the clan") and "clan" not in line_of(e, "Bob")
    assert "**3** attacks left · **2** players (**1** outside the clan)" in e.description
    assert above == ["<@77>", "(1 more not linked)"]  # still pinged: most come back
    await membership(db, ("#2QQ", "#B", "leave", "2026-12-05T08:00:00+00:00"))
    await db.execute("UPDATE players SET clan_tag = NULL WHERE player_tag = '#B'")
    w.state = "warEnded"
    _, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=False)
    assert line_of(e, "Bob").endswith(" · left the clan") and "clan" not in line_of(e, "Alice")


async def test_the_attacks_page_marks_who_is_outside_the_clan(db):
    await db.add_guild_clan(1, "#2QQ")
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#B', 'Bob', 'x')")
    w = regular_war()
    w.attacks[0].destruction = 100
    e, _ = await cog_for(db, w).render_page(1, "#2QQ", "attacks")
    assert "**2 attacks left (1)**\n**2.** TH18 Bob · outside the clan\n" in e.description
    assert e.description.endswith("**1 attack left (1)**\n**1.** TH19 Alice")


async def test_the_attacks_page_of_a_cwl_round_marks_them_too(db):
    await db.add_guild_clan(1, "#2QQ")
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#B', 'Bob', 'x')")
    await membership(db, ("#2QQ", "#A", "leave", "2026-12-05T08:00:00+00:00"))
    cwl = cwl_war_cog(db).bot.get_cog("CWL")
    e, _ = await cwl.render_page(1, "#2QQ", "attacks")  # round 2, on its battle day
    assert line_of(e, "Bob").endswith("Bob · outside the clan") and "clan" not in line_of(e, "Alice")
    e, _ = await cwl.render_page(1, "#2QQ", "attacks", 1)  # round 1 ended on December 5 at 09:00
    assert line_of(e, "Alice").endswith("Alice · left the clan") and "clan" not in line_of(e, "Bob")


async def test_nobody_is_marked_in_a_clan_the_bot_doesnt_follow(db):
    """/war remaining takes any clan by its tag; where the bot doesn't look, what it has is old."""
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES ('#A', 'Alice', 'x')")
    await membership(db, ("#2QQ", "#B", "leave", "2026-12-01T08:00:00+00:00"))
    w = regular_war()
    for w.state in ("inWar", "warEnded"):
        _, e, _ = await cog_for(db, w).render_remaining(1, "#2QQ", mention=False)
        assert "Alice" in e.description and "Bob" in e.description and "the clan" not in e.description


# ------------------------------------------------------------------ the Attacks button and its war


def begun(w, prep="2026-12-01T08:00:00+00:00"):
    """The war with the start of its preparation day, by which a clan's wars are told apart."""
    w.preparation_start_time = NS(time=datetime.fromisoformat(prep))
    for a in w.attacks:
        a.destruction = 100
    return w


START = int(datetime.fromisoformat("2026-12-01T08:00:00+00:00").timestamp())
NEXT_WAR = "2026-12-03T08:00:00+00:00"


async def press(cog, custom_id):
    """Somebody else presses an Attacks button, after a restart: the private answer."""
    button = await V.WarAttacksButton.from_custom_id(
        None, None, re.fullmatch(V.WAR_ATTACKS_TEMPLATE, custom_id)
    )
    assert button.item.custom_id == custom_id
    cog.bot.get_cog = {"War": cog}.get
    interaction, _, sent, _ = click(9, runner=5)
    interaction.client, interaction.guild_id, interaction.command = cog.bot, 1, None
    await button.callback(interaction)
    [private] = sent
    assert private["ephemeral"]
    return private


async def test_the_attacks_button_names_its_war(db):
    w = begun(regular_war())
    _, _, view = await cog_for(db, w).render_remaining(1, "#2QQ", mention=False)
    assert ids(view) == ["wv:left:2QQ", f"wv:atk:2QQ:{START}"]


@pytest.mark.parametrize("custom_id", [f"wv:atk:2QQ:{START}", "wv:atk:2QQ"], ids=["now", "of an old message"])
async def test_the_attacks_button_while_its_war_is_on(db, custom_id):
    private = await press(cog_for(db, begun(regular_war())), custom_id)
    assert private["embed"].title == "War attacks vs Them"
    assert ids(private["view"])[-1] == "wv:attacks:2QQ:r"  # with the page buttons


async def test_the_attacks_button_after_the_next_war_was_found(db):
    """It opened the next war, where nobody could attack yet."""
    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, members=LINEUP, attacks=[("#A", 3), ("#A", 2), ("#B", 3)])
    cog = cog_for(db, begun(regular_war(), NEXT_WAR))
    private = await press(cog, f"wv:atk:2QQ:{START}")
    e = private["embed"]
    assert (e.title, e.author.name) == ("War attacks vs Rivals", "Us")
    assert e.description.startswith("**Ended** <t:") and "**3**/6 attacks used" in e.description
    assert "**2 attacks missed (1)**\n**3.** TH16 Cy" in e.description
    assert ids(private["view"]) == []  # the page buttons are about the clan's current war


async def test_the_attacks_button_names_the_round_of_a_stored_cwl_war(db):
    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, members=LINEUP, war_type="cwl", rnd=3, per=1)
    private = await press(cog_for(db, None), f"wv:atk:2QQ:{START}")
    assert private["embed"].title == "CWL round 3 attacks vs Rivals"


async def test_the_attacks_button_during_maintenance(db):
    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, members=LINEUP, attacks=[("#A", 3)])
    await store_war(db, opp="Next", state="preparation", prep=NEXT_WAR, members=LINEUP)
    e = (await press(war_bot(db, maintenance()), f"wv:atk:2QQ:{START}"))["embed"]
    assert e.title == "War attacks vs Rivals" and "maintenance" in e.author.name


NO_RECORD = "That war is over, and I have no record of its attacks."


async def test_the_attacks_button_of_a_war_the_bot_never_stored(db):
    await db.add_guild_clan(1, "#2QQ")
    for current in (begun(regular_war(), NEXT_WAR), None):  # the next war, or no war at all
        private = await press(cog_for(db, current), f"wv:atk:2QQ:{START}")
        assert private["embed"].description.endswith(NO_RECORD)


async def test_the_attacks_button_keeps_to_this_servers_clans(db):
    """As the list of wars does: what the bot stored is for the servers that follow the clan."""
    await store_war(db, members=LINEUP)
    private = await press(cog_for(db, None), f"wv:atk:2QQ:{START}")
    assert private["embed"].description.endswith(NO_RECORD)


async def test_the_attacks_button_says_when_the_api_is_down_and_nothing_is_stored(db):
    await db.add_guild_clan(1, "#2QQ")
    private = await press(war_bot(db, gateway_error(), flagged=False), f"wv:atk:2QQ:{START}")
    assert "isn't responding right now" in private["embed"].description


# ------------------------------------------------------------------ a war picked from the list


async def test_a_picked_war_that_is_on_is_the_live_page(db):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, state="inWar", members=LINEUP)
    cog = cog_for(db, begun(regular_war()))
    _, e, view = await cog.render_picked(1, war_id, mention=False)
    assert "**1**/4 attacks used" in e.description  # as the game has it: the bot stored none yet
    assert ids(view) == ["wv:left:2QQ", f"wv:atk:2QQ:{START}", "wv:miss:2QQ"]


async def test_a_picked_war_in_preparation_is_the_live_page(db):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, state="preparation", members=LINEUP)
    w = begun(regular_war())
    w.state, w.attacks = "preparation", []
    _, e, view = await cog_for(db, w).render_picked(1, war_id, mention=False)
    assert "Nobody can attack until battle day starts." in e.description
    assert ids(view) == ["wv:left:2QQ", "wv:miss:2QQ"]


@pytest.mark.parametrize("state", ["warEnded", "inWar"])
async def test_a_picked_war_the_game_no_longer_has_is_the_stored_page(db, state):
    """Also in the minute before the bot has noted its end, when the next war is found already."""
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, state=state, members=LINEUP, attacks=[("#A", 3)])
    cog = cog_for(db, begun(regular_war(), NEXT_WAR))
    _, e, view = await cog.render_picked(1, war_id, mention=False)
    assert e.description.startswith("War vs **Rivals** · ")
    assert ids(view) == [f"wv:atk:2QQ:{START}", "wv:miss:2QQ"]


async def test_a_picked_war_during_maintenance(db):
    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, state="inWar", members=LINEUP, attacks=[("#A", 3)])
    await db.execute("UPDATE wars SET end_time = '2099-01-01T08:00:00+00:00'")  # still on
    _, e, view = await war_bot(db, maintenance()).render_picked(1, war_id, mention=False)
    assert "maintenance" in e.author.name and "**1**/6 attacks used" in e.description
    assert ids(view) == ["wv:left:2QQ", f"wv:atk:2QQ:{START}", "wv:miss:2QQ"]


async def picked_round(db, cog, round_no, war_tag, **stored):
    """Round ``round_no`` picked from the list of wars, as the bot stored it."""
    await db.add_guild_clan(1, "#2QQ")
    await store_round(db, round_no, war_tag, opponent="Stored", **stored)
    war_id = (await db.fetchone("SELECT MAX(id) AS id FROM wars"))["id"]
    _, e, view = await cog.render_picked(1, war_id, mention=False)
    return e, view


@pytest.mark.parametrize(("round_no", "war_tag"), [(1, "#W1"), (2, "#W3")], ids=["over", "on now"])
async def test_a_picked_cwl_round_has_the_round_menu(db, round_no, war_tag):
    cog = cwl_war_cog(db)
    for n, w in enumerate(("#W1", "#W3", "#W5"), 1):
        begun(cog.bot.coc.wars[w], f"2026-12-0{n}T08:00:00+00:00")
    e, view = await picked_round(db, cog, round_no, war_tag, state="warEnded" if round_no == 1 else "inWar")
    assert e.description.startswith(f"CWL round {round_no} vs **Them{war_tag}**")
    this = f"2QQ:2612:{round_no}"
    assert ids(view) == [f"wv:left:{this}", f"cs:round:{this}", "wv:miss:2QQ:c", "wv:lr:2QQ:2612"]


async def test_a_picked_round_of_an_older_season_is_the_stored_page(db):
    e, view = await picked_round(db, cwl_war_cog(db), 1, "#OLD", state="warEnded", season="2026-11")
    assert e.description.startswith("CWL round 1 vs **Stored**")
    start = int(datetime.fromisoformat("2026-11-01T08:00:00+00:00").timestamp())
    assert ids(view) == [f"wv:atk:2QQ:{start}", "wv:miss:2QQ:c"]


async def test_a_picked_round_of_the_months_first_cwl_isnt_the_second_ones(db):
    """Two in one month: the game shows round 1 of the later one."""
    cog = cwl_war_cog(db)
    begun(cog.bot.coc.wars["#W1"], "2026-12-15T08:00:00+00:00")
    e, _ = await picked_round(db, cog, 1, "#FIRST", state="warEnded")
    assert e.description.startswith("CWL round 1 vs **Stored**")


async def test_missed_in_the_last_war_leads_to_its_attacks(db):
    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, members=LINEUP, attacks=[("#A", 3)])
    _, view = await cog_for(db, None).render_last_missed(1, "#2QQ")
    assert ids(view) == [f"wv:atk:2QQ:{START}", "wv:miss:2QQ"]


async def test_no_ended_war_stored_yet(db):
    with pytest.raises(ResolveError, match="No ended war"):
        await cog_for(db, None).render_last_missed(1, "#2QQ")


@pytest.mark.parametrize(("name", "clan"), [("Red_Rocks", r"**Red\_Rocks**"), (None, "`#2QQ`")])
async def test_refusals_name_the_clan(db, name, clan):
    if name:  # a clan the bot knows
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2QQ', ?, '')", (name,))
    # it isn't in a war or in CWL, and no war of it is stored
    cog = War(NS(db=db, coc=WarCoc(None), get_cog=lambda name: None))
    with pytest.raises(ResolveError) as current:
        await cog.render_page(1, "#2QQ", "overview")
    with pytest.raises(ResolveError) as missed:
        await cog.render_last_missed(1, "#2QQ")
    assert str(current.value) == f"{clan} isn't in a war right now."
    assert str(missed.value) == f"No ended war of {clan} is stored yet."


async def test_recent_wars_for_the_war_option(db):
    old = await store_war(db, opp="Old", prep="2026-11-20T08:00:00+00:00", members=LINEUP)
    new = await store_war(db, opp="New", war_type="cwl", rnd=2, members=LINEUP)
    await store_war(db, clan="#OTHER", opp="Elsewhere", members=LINEUP)
    rows = await war_repo.recent_wars(db, ["#2QQ"])
    assert [r["id"] for r in rows] == [new, old]


# ------------------------------------------------------------------ the war option's list


def test_war_choice_names_say_which_war():
    from clashhero.cogs._war_embeds import war_choice_name

    row = {"war_type": "cwl", "cwl_round": 3, "opponent_name": "Rivals", "state": "warEnded",
           "end_time": "2026-12-06T08:00:00+00:00", "clan_name": "Sunflower"}  # fmt: skip
    assert war_choice_name(row) == "CWL round 3 vs Rivals · ended Dec 6"
    assert war_choice_name(row, with_clan=True) == "CWL round 3 vs Rivals · ended Dec 6 · Sunflower"
    live = {**row, "war_type": "random", "state": "inWar", "opponent_name": "R" * 120}
    name = war_choice_name(live)
    assert name.startswith("War vs RRR") and name.endswith("· on now") and len(name) <= 100
    prep = {**row, "war_type": "random", "state": "preparation", "clan_name": "Us"}
    assert war_choice_name(prep, with_clan=True) == "War vs Rivals · in preparation · Us"


async def test_war_autocomplete_offers_the_picked_clans_wars(db):
    from clashhero.cogs.war import war_autocomplete

    await db.add_guild_clan(1, "#2QQ")
    await store_war(db, opp="Old", prep="2026-11-20T08:00:00+00:00", members=LINEUP)
    new = await store_war(db, opp="New", war_type="cwl", rnd=2, members=LINEUP)
    await store_war(db, clan="#OTHER", opp="Elsewhere", members=LINEUP)
    interaction = NS(client=NS(db=db), guild_id=1, namespace=NS(clan="#2QQ"))
    choices = await war_autocomplete(interaction, "")
    assert [c.name.split(" · ")[0] for c in choices] == ["CWL round 2 vs New", "War vs Old"]
    assert choices[0].value == str(new)
    assert [c.name for c in await war_autocomplete(interaction, "old")] == [choices[1].name]
    interaction.namespace = NS(clan=None)  # no clan picked: the server's clans
    assert len(await war_autocomplete(interaction, "")) == 2


# ------------------------------------------------------------------ player / user


def account(tag, name, th, clan=None):
    return NS(tag=tag, name=name, town_hall=th, clan=NS(tag=clan, name=f"Clan{clan}") if clan else None)


class AccountsCoc:
    def __init__(self, players, wars):
        self.players, self.wars = players, wars

    async def get_player(self, tag):
        import coc as coc_lib

        if tag not in self.players:
            raise coc_lib.NotFound(404, "notFound")
        return self.players[tag]

    async def get_current_war(self, tag):
        w = self.wars.get(tag)
        if isinstance(w, Exception):
            raise w
        return w


async def test_attacks_left_for_a_users_accounts_wherever_they_are(db):
    import coc as coc_lib
    from test_war_buttons import make_war

    regular = regular_war()  # clan #2QQ: Alice (#A) 1 of 2 left, Bob (#B) 2 left
    cwl = make_war(ours="#CWL", attacks=[("#A2", "#X", 3)])  # Alice2 attacked; #ZZ isn't in this round
    cwl.opponent.members[0].tag, cwl.opponent.members[0].name = "#A2", "Alice2"  # our side
    players = {
        "#A": account("#A", "Alice", 18, "#2QQ"),
        "#A2": account("#A2", "Alice2", 17, "#CWL"),
        "#ZZ": account("#ZZ", "Zed", 16, "#CWL"),
        "#P": account("#P", "Pat", 15, "#PRIV"),
        "#N": account("#N", "Nomad", 14),
    }
    wars = {"#2QQ": regular, "#CWL": cwl, "#PRIV": coc_lib.PrivateWarLog(403, "private")}
    cog = War(NS(db=db, coc=AccountsCoc(players, wars)))
    e, view = await cog.render_accounts(1, ["#A", "#A2", "#ZZ", "#P", "#N", "#GONE"], user_id=77)
    text = e.description
    assert "<@77>" in text.split("\n")[0]
    assert "**1** attack left across **1** account" in text
    left = text.split("**Attacks left**")[1].split("\n\n")[0]
    assert "Alice" in left and "War vs **Them**" in left and "Clan#2QQ" in left
    used = text.split("**All attacks used**")[1].split("\n\n")[0]
    assert "Alice2" in used
    out = text.split("**Not attacking**")[1]
    for bit in ("Zed", "not in this war's lineup", "Pat", "war log is private", "Nomad", "not in a clan",
                "#GONE", "couldn't be found"):  # fmt: skip
        assert bit in out
    assert ids(view) == ["wv:acct:u:77"]


async def test_attacks_left_for_one_account_and_its_refresh(db):
    w = regular_war()
    w.opponent.members[0].tag = w.attacks[0].attacker_tag = "#2Y"  # Alice, with a real tag
    players = {"#2Y": account("#2Y", "Alice", 18, "#2QQ")}
    cog = War(NS(db=db, coc=AccountsCoc(players, {"#2QQ": w})))
    e, view = await cog.render_accounts(1, ["#2Y"])
    assert "**1** attack left" in e.description
    assert ids(view) == ["wv:acct:p:2Y"]
    [button] = view.children
    assert re.fullmatch(button.__discord_ui_compiled_template__, "wv:acct:p:2Y")


# ------------------------------------------------------------------ buttons and the round menu


async def test_remaining_buttons_under_a_regular_war(db):
    cog = cog_for(db, regular_war())
    _, _, view = await cog.render_remaining(1, "#2QQ", mention=False)
    assert ids(view) == ["wv:left:2QQ", "wv:atk:2QQ"]  # not a server clan: no season to look back on
    await db.add_guild_clan(1, "#2QQ")
    _, _, view = await cog.render_remaining(1, "#2QQ", mention=False)
    assert ids(view) == ["wv:left:2QQ", "wv:atk:2QQ", "wv:miss:2QQ"]
    assert [c.item.label for c in view.children[1:]] == ["Attacks", "Missed this season"]


def cwl_war_cog(db):
    from test_war_buttons import LeagueCoc

    from clashhero.cogs.cwl import CWL

    coc = LeagueCoc()
    coc.get_current_war = lambda tag: asyncio.sleep(0, coc.wars["#W3"])  # round 2, on battle day
    bot = NS(db=db, coc=coc)
    cogs = {"CWL": CWL(bot)}
    bot.get_cog = cogs.get
    cogs["War"] = War(bot)
    return cogs["War"]


async def test_remaining_during_cwl_names_the_round_and_offers_the_others(db):
    await db.add_guild_clan(1, "#2QQ")
    cog = cwl_war_cog(db)
    _, e, view = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.description.startswith("CWL round 2 vs **Them#W3** · ends")
    assert ids(view) == ["wv:left:2QQ", "cs:round:2QQ:2612:2", "wv:miss:2QQ:c", "wv:lr:2QQ:2612"]
    menu = view.children[-1].item
    assert [(o.value, o.default) for o in menu.options] == [("1", False), ("2", True), ("3", False)]
    _, e, view = await cog.render_remaining(1, "#2QQ", mention=True, round_no=1, season="2026-12")
    assert e.title == "Missed attacks" and "CWL round 1 vs **Them#W1** · ended" in e.description
    assert "**1 attack missed**" in e.description
    assert ids(view)[:2] == ["wv:left:2QQ:2612:1", "cs:round:2QQ:2612:1"]
    _, e, view = await cog.render_remaining(1, "#2QQ", mention=False, round_no=3, season="2026-12")
    assert "battle day starts" in e.description and ids(view)[1] == "wv:miss:2QQ:c"  # no attacks yet


def test_remaining_ids_round_trip():
    for custom_id, want in (
        ("wv:left:2QQ", ("#2QQ", False, None, None)),
        ("wv:left:2QQ:m", ("#2QQ", True, None, None)),
        ("wv:left:2QQ:2612:3", ("#2QQ", False, "2026-12", 3)),
    ):
        m = re.fullmatch(V.REMAINING_TEMPLATE, custom_id)
        season = V.season_from_id(m["season"]) if m["season"] else None
        round_no = int(m["round"]) if m["round"] else None
        b = V.RemainingRefreshButton(m["tag"], mention=bool(m["mention"]), season=season, round_no=round_no)
        assert (b.tag, b.mention, b.season, b.round_no) == want and b.item.custom_id == custom_id
    for custom_id in ("wv:atk:2QQ", "wv:miss:2QQ", "wv:miss:2QQ:c", "wv:lr:2QQ:2612"):
        assert any(
            re.fullmatch(t, custom_id)
            for t in (V.WAR_ATTACKS_TEMPLATE, V.MISSED_TEMPLATE, V.REMAINING_ROUND_TEMPLATE)
        )


async def test_the_round_menu_shows_the_picked_round(db):
    cog = cwl_war_cog(db)
    _, _, view = await cog.render_remaining(1, "#2QQ", mention=False)
    menu = view.children[-1]
    interaction, edited, _, _ = click(5, runner=5)
    interaction.client, interaction.guild_id, interaction.data = cog.bot, 1, {"values": ["1"]}
    await menu.callback(interaction)
    [edit] = edited
    assert "CWL round 1" in edit["embed"].description and edit["allowed_mentions"].users is False


async def test_missed_this_season_opens_the_season_privately(db):
    """Outside CWL: this season's missed war attacks for the clan; during CWL: its CWL season."""
    from clashhero.cogs.summary import Summary

    await db.add_guild_clan(1, "#2QQ")
    war_id = await store_war(db, members=LINEUP, attacks=[("#A", 3)], per=1)
    cog = cog_for(db, None)
    e, view = await cog.render_stored(1, war_id)
    assert ids(view) == [f"wv:atk:2QQ:{START}", "wv:miss:2QQ"]
    summary = Summary(cog.bot)
    seen = []

    async def season_page(interaction, page, tag, season):
        seen.append((page, tag, season))
        return e, discord.ui.View()

    cogs = {"War": cog, "Summary": summary}
    cog.bot.get_cog = cogs.get
    interaction, edited, sent, deferred = click(9, runner=5)
    interaction.client, interaction.guild_id = cog.bot, 1
    await view.children[1].callback(interaction)
    [private] = sent
    assert private["ephemeral"] and "Missed attacks" in private["embed"].title
    cwl_button = V.SeasonMissedButton("#2QQ", cwl=True)
    import clashhero.cogs._war_views as views

    original = views._season_page
    views._season_page = season_page
    try:
        await cwl_button.callback(interaction)
    finally:
        views._season_page = original
    assert seen == [("attacks", "#2QQ", None)] and len(sent) == 2


async def test_during_cwl_the_live_round_shows_even_when_its_league_war_cant_be_read(db):
    """The round on battle day comes from the clan's current war: a failed read of that round's
    league war mustn't show the round before it (ended: "Missed attacks", and no pings)."""
    cog = cwl_war_cog(db)
    cog.bot.coc.war_errors["#W3"] = coc_lib.GatewayError(504, "gateway")
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.title == "Remaining attacks" and e.description.startswith("CWL round 2 vs **Them#W3**")


def no_current_war(cog):
    """What the library answers during round 1's preparation day, in the minutes between two rounds,
    and when the round on battle day doesn't load."""
    cog.bot.coc.get_current_war = lambda tag: asyncio.sleep(0, None)
    return cog


async def test_remaining_on_round_ones_preparation_day_shows_the_round(db):
    await db.link_player("#B", 77)
    cog = no_current_war(cwl_war_cog(db))
    cog.bot.coc.group.rounds = [["#W5", "#W6"], ["#0", "#0"]]
    above, e, view = await cog.render_remaining(1, "#2QQ", mention=True)
    assert above == []
    assert e.description.startswith("CWL round 1 vs **Them#W5** · battle day starts")
    assert "Nobody can attack until battle day starts." in e.description
    assert ids(view) == ["wv:left:2QQ"]


async def test_remaining_between_two_rounds_says_who_missed_the_last_one(db):
    cog = no_current_war(cwl_war_cog(db))
    cog.bot.coc.wars["#W3"].state = "warEnded"  # round 3's battle day starts in a few minutes
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.title == "Missed attacks"
    assert e.description.startswith("CWL round 2 vs **Them#W3** · ended")


async def test_remaining_names_a_round_that_doesnt_load(db):
    cog = no_current_war(cwl_war_cog(db))
    cog.bot.coc.war_errors["#W3"] = coc_lib.NotFound(404, "notFound")
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.description.startswith("CWL round 1 vs **Them#W1** · ended")
    missing = "⚠️ Round 2 couldn't be loaded right now, so this is round 1."
    assert e.author.name.startswith(missing)
    await store_round(db, 1, "#W1", opponent="First", state="warEnded")
    cog.bot.coc.war_errors["#W1"] = coc_lib.GatewayError(504, "gateway")
    cog.bot.get_cog("CWL")._ended.clear()
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.description.startswith("CWL round 1 vs **First** · ended")  # the bot's copy
    assert e.author.name.startswith(missing)
    await store_round(db, 2, "#W3", opponent="Rivals")
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert e.description.startswith("CWL round 2 vs **Rivals** · ends")
    assert e.author.name.endswith("shown from the bot's records")


async def test_remaining_outside_a_war_and_cwl_still_says_so(db):
    cog = no_current_war(cwl_war_cog(db))
    cog.bot.coc.group_error = coc_lib.NotFound(404, "notFound")
    with pytest.raises(ResolveError, match="isn't in a war right now"):
        await cog.render_remaining(1, "#2QQ", mention=False)


async def test_an_accounts_war_is_the_cwl_round_when_there_is_no_current_war(db):
    """Round 1's preparation day and the minutes between two rounds."""
    alice = account("#A", "Alice", 19, "#2QQ")

    async def page(change):
        cog = no_current_war(cwl_war_cog(db))
        cog.bot.coc.get_player = lambda tag: asyncio.sleep(0, alice)
        change(cog.bot.coc)
        e, _ = await cog.render_accounts(1, ["#A"], user_id=77)
        return e.description

    text = await page(lambda coc: setattr(coc.group, "rounds", [["#W5", "#W6"], ["#0", "#0"]]))
    assert text.split("\n")[1] == "Nobody can attack until battle day starts."
    assert "**Battle day not started**" in text
    assert "CWL vs **Them#W5** (Clan#2QQ) · battle day starts" in text
    text = await page(lambda coc: setattr(coc.wars["#W3"], "state", "warEnded"))
    assert "**War over**" in text and "CWL vs **Them#W3**" in text


async def test_an_accounts_round_that_doesnt_load_isnt_replaced_by_the_one_before(db):
    cog = no_current_war(cwl_war_cog(db))
    coc = cog.bot.coc
    alice = account("#A", "Alice", 19, "#2QQ")
    coc.get_player = lambda tag: asyncio.sleep(0, alice)
    coc.war_errors["#W3"] = coc_lib.NotFound(404, "notFound")
    e, _ = await cog.render_accounts(1, ["#A"], user_id=77)
    assert "its war couldn't be read right now" in e.description and "Them" not in e.description
    coc.war_errors = dict.fromkeys(coc.wars, coc_lib.NotFound(404, "notFound"))
    cog.bot.get_cog("CWL")._our_tags.clear()
    cog.bot.get_cog("CWL")._ended.clear()
    e, _ = await cog.render_accounts(1, ["#A"], user_id=77)
    assert "its war couldn't be read right now" in e.description
    coc.group_error = coc_lib.NotFound(404, "notFound")
    e, _ = await cog.render_accounts(1, ["#A"], user_id=77)
    assert "not in a war" in e.description


async def test_the_war_option_only_reads_this_servers_wars(db):
    war_id = await store_war(db, clan="#OTHER", members=LINEUP)
    cog = cog_for(db, None)
    with pytest.raises(ResolveError, match="isn't one of this server's"):
        await cog.render_picked(1, war_id, mention=False)
    with pytest.raises(ResolveError, match="isn't stored. Pick one from the list."):
        await cog.render_picked(1, war_id + 1, mention=False)


async def test_remaining_under_maintenance_shows_the_notice_once(db):
    from datetime import UTC, datetime

    cog = cog_for(db, regular_war())
    cog.bot.collector = NS(in_maintenance=True, maintenance_since=datetime(2026, 12, 8, 12, tzinfo=UTC))
    _, e, _ = await cog.render_remaining(1, "#2QQ", mention=False)
    assert "maintenance" in e.author.name and "maintenance" not in (e.footer.text or "")
