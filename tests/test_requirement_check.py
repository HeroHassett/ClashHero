"""Checking who wants to join (``/requirements check``): a real database, and a stand-in for the game."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from urllib.parse import unquote

import coc
import pytest
from test_push_flows import Channel, Followup, embeds, last_view, text
from test_roster_flows import FakeBot, FakeInteraction, FakeMessage
from test_war import add_member

from clashhero.cogs import _requirement_check as check
from clashhero.repos import requirements as repo
from clashhero.repos.flags import create_flag
from clashhero.repos.ranked_weeks import save_leagues
from clashhero.services.snapshots import PlayerSnap
from clashhero.services.units import heroes_short
from clashhero.utils import checks
from clashhero.utils.checks import MissingManagerRole
from clashhero.utils.fmt import clan_link, player_link, ts
from clashhero.utils.ranked import FIRST_TIER_ID, tier_number
from clashhero.utils.resolve import ResolveError

LEADER, PLAYER = 9, 5  # Discord users
RAVENS, CROWS, EAGLES, FALCONS, OWLS = "#2PP", "#28P", "#2QQ", "#2RR", "#2UU"
ALICE, BOB, CARA, DAN, EVE, FINN, GUS = "#PQ0", "#PQ2", "#PQ8", "#PQ9", "#PQL", "#PQY", "#PQG"
ONE, TWO, ELECTRO, TITAN = "Legend League I", "Legend League II", "Electro League 33", "Titan League 25"
NOW = datetime(2027, 1, 14, 12, tzinfo=UTC)  # a Thursday, in the season Dec 28 – Jan 25
# What only leaders read.
SECRETS = re.compile("ban|strike|⛔|Was in|How they stand|left out|fine with", re.IGNORECASE)
DOWN = coc.GatewayError(502, {"reason": "bad gateway"})
FOREVER = None


def ago(days, **more):
    return NOW - timedelta(days=days, **more)


class Game(coc.Client):
    """The game: who there is, what it's asked, and how it answers."""

    base_url = "https://game.test/v1"

    def __init__(self):
        super().__init__(raw_attribute=True)
        self._load_static()
        self.http = self  # the league history has no call of its own in coc.py
        self.players, self.clans, self.histories = {}, {}, {}
        self.asked, self.busy, self.most_busy = [], 0, 0
        self.trouble = {}  # tag, or "*" for all -> an error, or seconds until it answers

    def add(self, tag, name, th=17, league=ONE, *, rushed=0, clan=None, **more):
        """An account whose heroes are as high as the Town Hall before allows, but for ``rushed`` levels."""
        heroes = []
        for hero, (_, limit) in heroes_short(self, {}, th).items():
            missing = min(rushed, limit - 1)
            rushed -= missing
            heroes.append({"name": hero, "level": limit - missing, "maxLevel": 200, "village": "home"})
        self.players[tag] = {
            "tag": tag,
            "name": name,
            "townHallLevel": th,
            "heroes": heroes,
            "leagueTier": {"id": FIRST_TIER_ID + tier_number(league), "name": league},
            "clan": clan and {"tag": clan, "name": "A clan", "clanLevel": 5},
        } | more

    async def _answer(self, what):
        self.asked.append(what)
        self.busy += 1
        self.most_busy = max(self.most_busy, self.busy)
        try:
            trouble = self.trouble.get(what, self.trouble.get("*", 0))
            if isinstance(trouble, Exception):
                raise trouble
            await (asyncio.Event().wait() if trouble is FOREVER else asyncio.sleep(trouble))
        finally:
            self.busy -= 1

    async def get_player(self, tag):
        await self._answer(tag)
        if tag not in self.players:
            raise coc.NotFound(404, {"reason": "notFound"})
        return coc.Player(data=self.players[tag], client=self)

    async def get_clan(self, tag):
        await self._answer(tag)
        if tag not in self.clans:
            raise coc.NotFound(404, {"reason": "notFound"})
        return NS(tag=tag, name=self.clans[tag])

    async def request(self, route):
        """The league history. ``histories``: tag -> {the Monday a tournament began: its league}."""
        path = unquote(route.url.removeprefix(self.base_url))
        tag = re.fullmatch(r"/players/(#\w+)/leaguehistory", path)[1]
        await self._answer(f"leagues of {tag}")
        return {
            "items": [
                {
                    "leagueSeasonId": int(datetime.fromisoformat(f"{monday}T05:00:00+00:00").timestamp()),
                    "leagueTierId": FIRST_TIER_ID + tier_number(league),
                }
                for monday, league in self.histories.get(tag, {}).items()
            ]
        }


class World:
    """One server at a time the test sets, and the game."""

    def __init__(self, db, monkeypatch):
        self.db, self.monkeypatch = db, monkeypatch
        self.game, self.here = Game(), Channel(500)
        self.bot = FakeBot(db, [self.here])
        self.bot.coc = self.game
        self.managers = {LEADER}
        self.at(NOW)

    def at(self, now):
        self.monkeypatch.setattr(check, "_now", lambda: now)

    async def clan(self, tag, name, members=46, **rules):
        """A clan of the server, and its rules."""
        order = len(await self.db.get_guild_clans(1))
        await self.db.execute(
            "INSERT INTO guild_clans (guild_id, clan_tag, added_at, sort_order) VALUES (1, ?, ?, ?)",
            (tag, ago(400).isoformat(), order),
        )
        await self.db.execute(
            "INSERT INTO clans (clan_tag, name, member_count, updated_at) VALUES (?, ?, ?, ?)",
            (tag, name, members, NOW.isoformat()),
        )
        if rules:
            await self.rules(tag, **rules)

    async def rules(self, tag, **changes):
        await repo.save_rules(self.db, 1, tag, changes, LEADER, NOW)

    async def flag(self, tag, kind, reason=None, *, weight=1, days=None):
        await create_flag(self.db, 1, tag, kind, reason, LEADER, NOW, days, weight)

    async def excuse(self, clan, tag, what="all", until=None, at=NOW):
        await repo.skip(self.db, 1, clan, [tag], what, until, LEADER, at)

    async def member(self, tag, name, clan=RAVENS, th=17, read=NOW):
        """Somebody the bot follows, in a clan of the server when it ``read`` that last."""
        await self.db.execute(
            "INSERT INTO players (player_tag, name, town_hall, clan_tag, clan_role, last_seen, updated_at) "
            "VALUES (?, ?, ?, ?, 'member', ?, ?)",
            (tag, name, th, clan, ago(1).isoformat(), read.isoformat()),
        )

    async def move(self, tag, clan, kind, when, last_read=None):
        """``last_read``: when the bot had read the clan before it saw that."""
        await self.db.execute(
            "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at, last_read) "
            "VALUES (?, ?, ?, ?, ?)",
            (clan, tag, kind, when.isoformat(), last_read and last_read.isoformat()),
        )

    async def war(self, clan, opponent, ended, tag, *, missed, cwl=None, seen=True):
        """A war that's over, with the player in the lineup. ``cwl``: the season of a CWL round. ``seen``:
        whether the bot saw it to its end."""
        kind, allowed = ("cwl", 1) if cwl else ("random", 2)
        war_id = await self.db.execute(
            "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, state, "
            "team_size, attacks_per_member, preparation_start, end_time, result) "
            "VALUES (?, '#O', ?, ?, ?, 'warEnded', 5, ?, ?, ?, ?)",
            (
                *(clan, opponent, kind, cwl, allowed),
                *((ended - timedelta(days=2)).isoformat(), ended.isoformat()),
                "win" if seen else None,
            ),
        )
        await add_member(self.db, war_id, tag, "x", 17, 1)
        for n in range(allowed - missed):
            await self.db.execute(
                "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
                "destruction, is_fresh, attacker_th, defender_th, is_opponent, seen_at) "
                "VALUES (?, ?, ?, ?, 3, 100, 1, 17, 17, 0, ?)",
                (war_id, n, tag, f"#D{n}", ended.isoformat()),
            )

    def act(self, user):
        it = FakeInteraction(self.bot, user, channel=self.here, message=FakeMessage(None, 1))
        it.followup = Followup()
        return it

    async def check(self, players, user=PLAYER):
        """Run ``/requirements check`` and return its interaction."""
        it = self.act(user)
        await check.open_check(it, players)
        return it

    async def refused(self, players, user=PLAYER):
        """What the command says when there's nothing to show."""
        with pytest.raises(ResolveError) as error:
            await self.check(players, user)
        return str(error.value)

    async def share(self, view, user=LEADER):
        """Press **Post for everyone here**."""
        it = self.act(user)
        await view.share.callback(it)
        return it

    async def pick(self, view, tag, user=LEADER):
        """Pick an account in **Show one in full**."""
        it = self.act(user)
        view.show._values = [tag]
        await view.show.callback(it)
        return it

    @property
    def posted(self):
        return ["\n".join(text(e) for e in embeds(kw)) for _, kw in self.here.sent]


@pytest.fixture
async def world(db, monkeypatch):
    w = World(db, monkeypatch)

    async def managers(interaction, scope="bot"):
        return interaction.user.id in w.managers

    monkeypatch.setattr(checks, "has_permission", managers)
    return w


@pytest.fixture
async def server(world):
    """A server with five clans, as leaders set them up."""
    await world.clan(RAVENS, "Ravens", 46, town_hall=17, league=TWO, heroes=10, strikes=3)
    await world.clan(CROWS, "Crows", 50, town_hall=15)
    await world.clan(EAGLES, "Eagles", 49, town_hall=18, heroes=0)
    await world.clan(FALCONS, "Falcons", 30, war_missed=3)
    await world.clan(OWLS, "Owls", 20)
    return world


def answers(it):
    """What an interaction said, message by message. All of it is private."""
    assert all(kw["ephemeral"] for _, kw in it.followup.sent)
    return ["\n".join(text(e) for e in embeds(kw)) for _, kw in it.followup.sent]


def answer(it):
    [said] = answers(it)
    return said


def lines(it, *starts):
    """The lines of an answer that begin with one of these."""
    return [line for said in answers(it) for line in said.split("\n") if line.startswith(starts)]


# ------------------------------------------------------------------ what was typed

ALICES = "https://link.clashofclans.com/en?action=OpenPlayerProfile&tag=PQ0"


@pytest.mark.parametrize(
    ("typed", "tags", "clans", "unread", "words"),
    [
        ("#PQ0", [ALICE], [], [], []),
        ("  #pq0,#PQ2;#PQ8\n#PQ9 ", [ALICE, BOB, CARA, DAN], [], [], []),
        ("＃PQ0 (#PQ2), **#PQ8**.", [ALICE, BOB, CARA], [], [], []),
        ("#PQ0 #pq0 #PQO", [ALICE], [], [], []),  # the letter O isn't in tags, but gets typed for a zero
        ("2PP0JCCL 8QU8J9LP", ["#2PP0JCCL", "#8QU8J9LP"], [], [], []),
        ("2pp0jccl pylqgrjc Lucy", ["#2PP0JCCL", "#PYLQGRJC"], [], [], ["Lucy"]),
        ("#PQ0 8QU8J9LP", [ALICE, "#8QU8J9LP"], [], [], []),
        (f"[Alice]({ALICES}) <{player_link(BOB)}>", [ALICE, BOB], [], [], ["Alice"]),
        (f"check {ALICES}. {ALICES.replace('https', 'Https')}", [ALICE], [], [], ["check"]),
        (f"#PQ0 {clan_link(CROWS)}", [ALICE], [CROWS], [], []),
        (
            "#PQ0 #ABC ABC123 https://example.com/x",
            [ALICE],
            [],
            ["https://example.com/x", "#ABC", "ABC123"],
            [],
        ),
        ("#PQ0 and Lucy, 2nd", [ALICE], [], [], ["and", "Lucy", "2nd"]),
    ],
)
def test_tags_and_links_are_read_whatever_stands_around_them(typed, tags, clans, unread, words):
    assert check.read_accounts(typed) == check.Typed(tags, clans, unread, words)


@pytest.mark.parametrize("typed", ["Lucy", "2nd", "King Arthur 12345", "2PP0JCCL", "#ABC", ""])
def test_anything_else_may_be_one_name(typed):
    assert check.read_accounts(typed) == check.Typed([], [], [], [])


async def test_a_name_and_a_tag_without_its_sign_are_found_too(server):
    server.game.add(ALICE, "Alice", clan=RAVENS)
    server.game.add("#2PP0JCCL", "Bob")
    await server.member(ALICE, "Alice")
    assert answer(await server.check("alice")).startswith("Alice (#PQ0)\n")
    assert answer(await server.check("2pp0jccl")).startswith("Bob (#2PP0JCCL)\n")


async def test_a_mention_stands_for_all_accounts_of_that_person(server):
    server.game.add(ALICE, "Alice", clan=CROWS)
    server.game.add(BOB, "Bob", 14)
    server.game.add(CARA, "Cara")
    for tag in (ALICE, BOB):
        await server.db.link_player(tag, PLAYER)
    said = answer(await server.check(f"<@{PLAYER}> {CARA}"))
    assert said.startswith("Who may join · 3 accounts\n")
    assert "✅ May join: **Ravens** (**4** free places), **Crows** (you're in it)" in said
    assert "(already in it)" in answer(await server.check(ALICE, user=77))  # it's somebody else's account


async def test_whoever_is_mentioned_without_accounts_is_named(server):
    server.game.add(ALICE, "Alice")
    assert await server.refused("<@77>") == "<@77> has no linked accounts. Give a player tag instead."
    yours = "You have no linked accounts. Give a player tag or use `/link create`."
    assert await server.refused(f"<@{PLAYER}>") == yours
    said = answer(await server.check(f"{ALICE} <@77>"))
    assert "⚠️ <@77> has no linked accounts. Give a player tag instead.\n\nTown Hall **17**" in said
    everybody = " ".join(f"<@{n}>" for n in range(100, 200))
    assert len(await server.refused(everybody)) <= 4000  # Discord takes 4,096 characters


@pytest.mark.parametrize(
    ("typed", "says"),
    [
        ("#QQQ", "No player has the tag `#QQQ`. Check it for typos."),
        ("#QQQ #YYY", "No player has the tags `#QQQ`, `#YYY`. Check them for typos."),
        ("#28P", "`#28P` is the clan **Crows**, not a player."),  # the bot knows it
        ("#8GG", "`#8GG` is the clan **Foxes**, not a player."),  # the game does
        (clan_link("#8GG"), "`#8GG` is the clan **Foxes**, not a player."),
        (clan_link("#8YY"), "`#8YY` is a clan's tag, not a player's."),
        ("#ABC", "`#ABC` isn't a player tag. Give the player's tag (like `#2PP0JCCL`)."),
        (
            "https://example.com/x",
            "I couldn't read `https://example.com/x`. A tag looks like `#2PP0JCCL`; you find it on the "
            "player's profile in the game.",
        ),
        (
            "Zoe",
            "**Zoe** isn't a player tag, and no linked account or clan member here has that name. "
            "Give the tag (like `#2PP0JCCL`).",
        ),
    ],
)
async def test_what_isnt_a_player_is_said_so(server, typed, says):
    server.game.clans["#8GG"] = "Foxes"
    assert await server.refused(typed) == says


async def test_what_else_was_typed_stands_above_the_answer(server):
    server.game.add(ALICE, "Al 2ice99")
    said = answer(await server.check(f"{ALICE} #QQQ {CROWS} #ABC Bob"))
    assert said.startswith(
        "Al 2ice99 (#PQ0)\n"
        "⚠️ `#28P` is the clan **Crows**, not a player.\n"
        "⚠️ No player has the tag `#QQQ`. Check it for typos.\n"
        "⚠️ I couldn't read `#ABC`. A tag looks like `#2PP0JCCL`; you find it on the player's profile in the "
        "game.\n"
        "⚠️ I only read the tags and profile links, not the words beside them.\n"
        "\n"
        "Town Hall **17**"
    )
    assert "⚠️" not in answer(await server.check(f"al 2ICE99: {ALICE}"))  # that's their own name


async def test_an_account_is_checked_once(server):
    server.game.add(ALICE, "Alice")
    await server.db.link_player(ALICE, 77)
    said = answer(await server.check(f"{ALICE} pq0 #pq0 {player_link(ALICE)} <@77>"))
    assert said.startswith("Alice (#PQ0)\n") and server.game.asked == [ALICE]


# ------------------------------------------------------------------ one account, for everybody


async def test_an_account_that_fits(server):
    server.game.add(ALICE, "Alice")
    it = await server.check(ALICE)
    assert it.response.calls == [("defer", None, {"ephemeral": True, "thinking": True})]
    assert answer(it) == (
        "Alice (#PQ0)\n"
        "Town Hall **17** · **Legend League I** · no rushed hero levels\n"
        "\n"
        "✅ May join: **Ravens** (**4** free places), **Crows** (full)\n"
        "❌ **Eagles**: Town Hall **17**, needs **18**\n"
        "No rules to join: **Falcons**\n"
        "\n"
        "-# Checked with the game just now."
    )
    [(_, kw)] = it.followup.sent
    assert kw["embeds"][0].url == player_link(ALICE) and "view" not in kw  # there's nothing to press


async def test_an_account_reads_what_it_lacks(server):
    server.game.add(BOB, "Bob", 14, TITAN, rushed=12)
    await server.clan("#2LL", "Moles", 1, town_hall=15)
    assert lines(await server.check(BOB), "Town Hall", "✅", "❌") == [
        "Town Hall **14** · **Titan League 25** · **12** rushed hero levels",
        "❌ **Ravens**: Town Hall **14**, needs **17** · **Titan League 25**, needs **Legend League II** · "
        "**12** rushed hero levels, at most 10",
        "❌ **Crows** and **Moles**: Town Hall **14**, needs **15**",
        "❌ **Eagles**: Town Hall **14**, needs **18** · **12** rushed hero levels, none allowed",
    ]


async def test_what_the_game_doesnt_tell_is_left_open(server):
    """An account can fit all the same, and one that's surely below a rule doesn't."""
    server.game.add(ALICE, "Alice", 18, heroes=[], leagueTier=None)
    said = answer(await server.check(ALICE)).split("\n")
    assert said[1] == "Town Hall **18**"
    assert said[3:6] == [
        "✅ May join: **Crows** (full)",
        "⚠️ **Ravens**: can't tell yet: ranked league and rushed hero levels",
        "⚠️ **Eagles**: can't tell yet: rushed hero levels",
    ]
    server.game.add(BOB, "Bob", 17, heroes=[])
    assert lines(await server.check(BOB), "❌", "⚠️") == [
        "❌ **Eagles**: Town Hall **17**, needs **18**",
        "⚠️ **Ravens**: can't tell yet: rushed hero levels",
    ]


async def test_free_places(server):
    server.game.add(ALICE, "Alice", 18, clan=RAVENS)
    await server.clan("#2LL", "Moles", None, town_hall=1)  # not read yet
    assert lines(await server.check(ALICE), "✅") == [
        "✅ May join: **Ravens** (already in it), **Crows** (full), **Eagles** (**1** free place), **Moles**"
    ]


async def test_rules_that_are_only_for_new_members_dont_blame_the_others(server):
    server.game.add(ALICE, "Alice", rushed=3, clan=EAGLES)
    lacks = "Town Hall **17**, needs **18** · **3** rushed hero levels, none allowed"
    here = f"❌ **Eagles** (already in it): {lacks}"
    assert f"{here} · only asked of new members" in lines(await server.check(ALICE), "❌")
    await server.rules(EAGLES, keep=["heroes"])
    assert (
        "❌ **Eagles** (already in it): Town Hall **17**, needs **18** (only asked of new members) · "
        "**3** rushed hero levels, none allowed"
    ) in lines(await server.check(ALICE), "❌")
    await server.rules(EAGLES, keep=["heroes"], heroes=3, strikes=1)
    town_hall = "❌ **Eagles** (already in it): Town Hall **17**, needs **18**"
    assert f"{town_hall} · only asked of new members" in lines(await server.check(ALICE), "❌")
    await server.flag(ALICE, "strike")
    strike = f"{town_hall} (only asked of new members) · too many strikes"
    assert strike in lines(await server.check(ALICE, LEADER), "❌")


async def test_a_rule_for_everybody_that_isnt_known_changes_nothing_about_that(world):
    await world.clan(RAVENS, "Ravens", town_hall=18, league=ONE, keep=["league"])
    world.game.add(ALICE, "Alice", league=TWO, clan=RAVENS)
    world.game.trouble[f"leagues of {ALICE}"] = DOWN
    lacks = "❌ **Ravens** (already in it): Town Hall **17**, needs **18** · only asked of new members"
    assert lines(await world.check(ALICE), "❌") == [lacks]
    await world.rules(RAVENS, keep=None)
    assert lines(await world.check(ALICE), "❌") == [lacks]


async def test_without_rules_to_join_nobody_is_asked(world):
    await world.clan(FALCONS, "Falcons", war_missed=3)
    await world.clan(OWLS, "Owls")
    assert await world.refused(ALICE, LEADER) == (
        "No clan here has rules to join yet. Leaders can set them with `/requirements setup`."
    )
    assert world.game.asked == []


# ------------------------------------------------------------------ the best league of four weeks


@pytest.mark.parametrize(
    ("history", "fits"),
    [
        ({"2027-01-04": ONE}, True),  # last week
        ({"2026-12-21": ONE, "2026-12-28": TWO, "2027-01-04": TWO}, True),
        ({"2026-12-14": TWO, "2026-12-21": ELECTRO}, False),  # the first of these is too long ago
        ({"2026-11-30": ONE}, True),  # that tournament takes four weeks, so it was over on December 28
        ({"2026-11-30": ONE, "2026-12-14": TWO, "2026-12-21": TWO}, False),  # but they dropped out of it
        ({"2026-11-30": ONE, "2026-12-28": TWO}, True),
        ({}, False),
    ],
)
async def test_one_bad_week_doesnt_matter(world, history, fits):
    await world.clan(RAVENS, "Ravens", league=ONE)
    world.game.add(ALICE, "Alice", league=TWO)
    world.game.histories[ALICE] = history
    said = answer(await world.check(ALICE))
    if fits:
        assert "**Legend League I** (now **Legend League II**)" in said and "✅ May join: **Ravens**" in said
    else:
        assert "❌ **Ravens**: **Legend League II**, needs **Legend League I**" in said


async def test_past_leagues_are_only_looked_up_where_they_matter(server):
    server.game.add(ALICE, "Alice", league=TWO)
    await server.check(ALICE)
    assert server.game.asked == [ALICE]


async def test_without_an_answer_about_past_leagues_theyre_left_open(world):
    await world.clan(RAVENS, "Ravens", league=ONE)
    await world.clan(CROWS, "Crows", league=ONE, town_hall=18)
    world.game.add(ALICE, "Alice", league=TWO)
    world.game.trouble[f"leagues of {ALICE}"] = DOWN
    said = await world.check(ALICE)
    assert lines(said, "✅", "❌", "⚠️") == [
        "❌ **Crows**: Town Hall **17**, needs **18**",
        "⚠️ **Ravens**: can't tell yet: ranked league",
    ]
    assert "· **Legend League II** (past weeks not known yet) ·" in answer(said)
    await save_leagues(world.db, ALICE, {"2027-01-04": TWO}, NOW)  # the bot knows of last week
    world.game.add(ALICE, "Alice", league=TITAN)
    both = "**Legend League II** (now **Titan League 25**, past weeks not known yet)"
    assert f"· {both} ·" in answer(await world.check(ALICE))


async def test_a_league_left_open_isnt_held_against_a_member(world):
    """Neither against new members nor where every member has to keep to it."""
    await world.clan(RAVENS, "Ravens", league=ONE, town_hall=17)
    world.game.add(DAN, "Dan", league=TWO, clan=RAVENS)
    world.game.trouble[f"leagues of {DAN}"] = DOWN
    await world.member(DAN, "Dan")
    await world.move(DAN, RAVENS, "join", ago(3))
    league = "Ranked league: **Legend League II** (**Legend League I** or higher)"
    town_hall = "✅ Town Hall: **17** (17 or higher)"
    assert (await stands(world))[2:] == [town_hall, f"⚠️ {league} · past weeks not known yet"]
    await world.move(DAN, RAVENS, "join", ago(60))
    await world.rules(RAVENS, keep=["league"])
    assert (await stands(world))[2:] == [f"⚠️ {league} · past weeks not known yet"]
    await world.excuse(RAVENS, DAN, "join")
    assert (await stands(world))[2:] == [f"✅ {league} · fine with the leaders"]
    await repo.unskip(world.db, 1, RAVENS, DAN)
    await world.clan(CROWS, "Crows", league=ONE)
    await world.rules(RAVENS, league=TWO)
    met = "✅ Ranked league: **Legend League II** (**Legend League II** or higher)"
    assert (await stands(world))[2:] == [met]
    await world.rules(RAVENS, league=ONE)
    world.game.trouble.clear()
    assert (await stands(world))[2:] == [f"❌ {league}"]


# ------------------------------------------------------------------ the game


async def store(world, tag, read):
    """The profile of a player whom the bot follows, as it read it at a time."""
    snap = PlayerSnap.from_coc(coc.Player(data=world.game.players[tag], client=world.game))
    await world.db.save_snapshot(f"player:{tag}", snap.to_json(), read.isoformat())


async def test_a_profile_the_bot_has_just_read_is_as_good_as_a_new_one(server):
    server.game.add(ALICE, "Alice")
    server.game.add(BOB, "Bob")
    read = ago(0, minutes=9)
    await store(server, ALICE, read)
    await store(server, BOB, ago(0, minutes=11))
    alone = answer(await server.check(ALICE))
    assert server.game.asked == []
    assert "✅ May join: **Ravens**" in alone and alone.endswith(f"-# Checked with the game {ts(read)}.")
    both = answer(await server.check(f"{ALICE} {BOB}"))
    assert server.game.asked == [BOB] and both.endswith(f"-# Checked with the game {ts(read)}.")


async def test_nothing_is_saved(server):
    server.game.add(ALICE, "Alice", league=ELECTRO)
    server.game.add(BOB, "Bob")
    changes = server.db.conn.total_changes
    for user in (PLAYER, LEADER):
        await server.check(ALICE, user)
        view = last_view(await server.check(f"{ALICE} {BOB} #QQQ", user))
        await server.pick(view, ALICE, user)
    await server.share(view)
    assert server.posted and server.db.conn.total_changes == changes


@pytest.mark.parametrize(
    ("trouble", "why"),
    [
        (
            coc.Maintenance(503, {"reason": "inMaintenance"}),
            "🛠️ The Clash of Clans API is down for maintenance (usually during a game update). ClashHero "
            "picks up automatically when it's back; check `/status`.",
        ),
        (
            DOWN,
            "The Clash of Clans API isn't responding right now. Try again in a minute; `/status` shows when "
            "it's back.",
        ),
        (FOREVER, "Try again in a minute."),
    ],
)
async def test_the_game_is_down(server, quick_clock, trouble, why):
    server.game.trouble["*"] = trouble
    began = quick_clock()
    assert await server.refused(f"{ALICE} {BOB}") == f"No answer from the game for `#PQ0`, `#PQ2`. {why}"
    assert quick_clock() - began < 6


async def test_whoever_was_read_in_time_is_answered_for(server, quick_clock):
    server.game.add(ALICE, "Alice")
    server.game.trouble[BOB] = FOREVER
    said = answer(await server.check(f"{ALICE} {BOB}"))
    note = "⚠️ No answer from the game for `#PQ2`. Try again in a minute."
    assert said.startswith(f"Alice (#PQ0)\n{note}\n\nTown Hall **17**")


def many(n):
    """So many tags."""
    signs = "0289PYLQ"
    return [f"#QQ{signs[i // 8]}{signs[i % 8]}" for i in range(n)]


async def test_a_slow_game_is_asked_for_15_seconds(server, quick_clock):
    """Six at a time, each for four seconds: three rounds, and what's left of the 15 seconds isn't enough."""
    tags = many(25)
    for tag in tags:
        server.game.add(tag, f"Player {tag}")
    server.game.trouble["*"] = 4
    began = quick_clock()
    said = "\n".join(answers(await server.check(" ".join(tags))))
    assert 15 <= quick_clock() - began < 16 and server.game.most_busy == 6
    assert "Who may join · 18 accounts" in said
    silent = ", ".join(f"`{tag}`" for tag in tags[18:])
    assert f"⚠️ No answer from the game for {silent}. Try again in a minute." in said


async def test_after_six_failures_the_game_is_left_alone(server):
    server.game.trouble["*"] = DOWN
    said = await server.refused(" ".join(many(25)))
    assert all(f"`{tag}`" in said for tag in many(25))
    assert len(server.game.asked) < 12  # those that were on their way when the sixth failed


async def test_more_than_25_accounts(server):
    tags = many(27)
    for tag in tags:
        server.game.add(tag, f"Player {tag}")
    said = answers(await server.check(" ".join(tags)))
    assert said[0].startswith("Who may join · 25 accounts")
    assert f"⚠️ I check 25 accounts at once at most. Not checked: `{tags[25]}`, `{tags[26]}`." in said[0]
    assert len(server.game.asked) == 25


# ------------------------------------------------------------------ what only leaders read


async def test_a_banned_account(server):
    server.game.add(EVE, "Eve", 18, clan=CROWS)
    await server.flag(EVE, "ban", "Left in the middle of a *war*", days=30)
    assert answer(await server.check(EVE)) == (
        "Eve (#PQL)\nAsk a leader about this account before you invite them."
    )
    it = await server.check(EVE, LEADER)
    assert answer(it) == (
        "Eve (#PQL)\n"
        "Town Hall **18** · **Legend League I** · no rushed hero levels\n"
        "\n"
        f"⛔ **Banned here** until {ts(NOW + timedelta(days=30), 'd')}: Left in the middle of a \\*war\\*\n"
        "\n"
        "Would fit: **Ravens** (**4** free places), **Crows** (already in it), **Eagles** (**1** free "
        "place)\n"
        "No rules to join: **Falcons**\n"
        "\n"
        "-# Checked with the game just now."
    )


async def test_a_ban_without_a_reason_and_one_that_is_over(server):
    server.game.add(EVE, "Eve")
    await server.flag(EVE, "ban")
    assert "\n⛔ **Banned here**\n" in answer(await server.check(EVE, LEADER))
    server.game.add(FINN, "Finn")
    await server.flag(FINN, "ban", days=3)
    server.at(NOW + timedelta(days=4))
    assert not SECRETS.search(answer(await server.check(FINN, LEADER)))


async def test_strikes(server):
    """Below every clan's limit only leaders read of them; at one of them, somebody should ask a leader."""
    server.game.add(FINN, "Finn")
    await server.flag(FINN, "strike", "Idle", weight=2)
    few = answer(await server.check(FINN, LEADER))
    assert "\n\n⚠️ **2** strikes\n\n✅ May join: **Ravens** (**4** free places), **Crows** (full)\n" in few
    server.game.add(ALICE, "Alice")
    for typed in (FINN, f"{FINN} {ALICE}"):
        everybody = answer(await server.check(typed))
        assert "✅ May join: **Ravens**" in everybody and not SECRETS.search(everybody)

    await server.flag(FINN, "strike")
    await server.rules(CROWS, strikes=1)
    await server.rules(FALCONS, strikes=3)
    assert lines(await server.check(FINN, LEADER), "⚠️", "✅", "❌") == [
        "⚠️ **3** strikes · 3 are too many in **Ravens** and **Falcons** · 1 is too many in **Crows**",
        "❌ **Ravens** and **Crows**: too many strikes",
        "❌ **Eagles**: Town Hall **17**, needs **18**",
    ]
    assert answer(await server.check(FINN)) == (
        "Finn (#PQY)\nAsk a leader about this account before you invite them."
    )


async def test_an_account_that_was_here_before(server):
    server.game.add(GUS, "Gus", clan=EAGLES)
    for clan, came, left in (
        (CROWS, 90, 60),
        (CROWS, 40, 10),
        (EAGLES, 9, 8),  # they're back there now
        (OWLS, 7, 6.5),  # a visit
        ("#8GG", 200, 100),  # not a clan of this server
    ):
        await server.move(GUS, clan, "join", ago(came))
        await server.move(GUS, clan, "leave", ago(left))
    await server.move(GUS, RAVENS, "leave", ago(100))  # they were there before the bot was
    await server.war(CROWS, "Foxes *x*", ago(20), GUS, missed=2)  # last season
    await server.war(CROWS, "Moles", ago(13), GUS, missed=1)
    await server.war(CROWS, "Swans", ago(14), GUS, missed=1, seen=False)
    await server.war(CROWS, "Hares", ago(11), GUS, missed=0)
    await server.war(CROWS, "Wolves", ago(12), GUS, missed=1, cwl="2027-01")
    await server.war(CROWS, "Bears", ago(9), GUS, missed=2)  # they had left before it was over
    await server.war(CROWS, "Cubs", ago(42), GUS, missed=2)  # ... this one, too, and came back later
    await server.war(CROWS, "Geese", ago(65), GUS, missed=2)  # two seasons ago
    before = [
        f"Was in **Crows** until {ts(ago(10), 'd')} · **3** missed war attacks · **1** missed CWL attack",
        f"-# 2 against Foxes \\*x\\* ({ts(ago(20), 'd')}), 1 against Moles ({ts(ago(13), 'd')}), "
        f"1 against Wolves ({ts(ago(12), 'd')})",
        f"Was in **Ravens** until {ts(ago(100), 'd')}",
    ]
    said = answer(await server.check(GUS, LEADER))
    assert said.split("\n")[2:7] == ["", *before, ""]
    assert not SECRETS.search(answer(await server.check(GUS)))


async def test_a_day_of_leaving_nobody_saw_isnt_named(server):
    """As when the clan was off the server for months: they left some time in between."""
    server.game.add(GUS, "Gus")
    await server.move(GUS, CROWS, "join", ago(200))
    await server.move(GUS, EAGLES, "join", ago(300))
    await server.move(GUS, EAGLES, "leave", ago(3), last_read=ago(290))
    await server.move(GUS, OWLS, "join", ago(80))
    await server.move(GUS, OWLS, "leave", ago(5), last_read=ago(5, minutes=1))
    await server.war(OWLS, "Foxes", ago(5, seconds=30), GUS, missed=2)  # they left as it was over
    assert lines(await server.check(GUS, LEADER), "Was in") == [
        "Was in **Crows**",
        "Was in **Eagles**",
        f"Was in **Owls** until {ts(ago(5), 'd')} · **2** missed war attacks",
    ]


async def test_whoever_left_a_moment_ago(server):
    """The bot hasn't read the clan since, so it has no record of that yet."""
    server.game.add(GUS, "Gus")
    await server.member(GUS, "Gus", CROWS, read=ago(0, minutes=1))
    await server.move(GUS, CROWS, "join", ago(60))
    await server.war(CROWS, "Foxes", ago(8), GUS, missed=2)
    assert lines(await server.check(GUS, LEADER), "Was in") == [
        f"Was in **Crows** until {ts(NOW, 'd')} · **2** missed war attacks"
    ]


async def test_attacks_after_the_bot_last_saw_them_there(server):
    """It was off for days, and noticed only then that they had left: maybe before that war was over."""
    server.game.add(GUS, "Gus")
    await server.move(GUS, CROWS, "join", ago(60))
    await server.move(GUS, CROWS, "leave", ago(2), last_read=ago(6))
    await server.war(CROWS, "Foxes", ago(8), GUS, missed=1)
    await server.war(CROWS, "Wolves", ago(4), GUS, missed=2)
    surely = f"Was in **Crows** · **1** missed war attack\n-# 1 against Foxes ({ts(ago(8), 'd')})\n"
    assert surely in answer(await server.check(GUS, LEADER))
    # Off the server for longer, it finds the clan without them, and that's no leave.
    await server.db.execute("DELETE FROM clan_membership_events WHERE kind = 'leave'")
    await server.member(GUS, "Gus", CROWS, read=ago(6))
    assert surely in answer(await server.check(GUS, LEADER))


# ------------------------------------------------------------------ how a member stands


async def test_how_a_member_stands(server):
    await server.rules(
        RAVENS,
        keep=["town_hall", "league"],
        wars=4,
        war_missed=4,
        war_rate=50,
        cwl_missed=1,
        cwl_wars=2,
        donations=1000,
        away=14,
        strikes=3,
    )
    server.game.add(DAN, "Dan", clan=RAVENS)
    await server.member(DAN, "Dan", th=16)  # their Town Hall is a newer one than when the bot last looked
    await server.move(DAN, RAVENS, "join", ago(40))
    await server.war(RAVENS, "Foxes", ago(7), DAN, missed=1)
    await server.war(RAVENS, "Moles", ago(5), DAN, missed=2)
    await server.move(DAN, CROWS, "join", ago(12))  # helping out for a war
    await server.war(CROWS, "Hares", ago(9), DAN, missed=1)
    await server.move(DAN, CROWS, "leave", ago(8))
    it = await server.check(DAN, LEADER)
    assert answer(it) == (
        "Dan (#PQ9)\n"
        "Town Hall **17** · **Legend League I** · no rushed hero levels\n"
        "\n"
        f"Was in **Crows** until {ts(ago(8), 'd')} · **1** missed war attack\n"
        f"-# 1 against Hares ({ts(ago(9), 'd')})\n"
        "\n"
        "How they stand in **Ravens**, Dec 28 – Jan 25, 2027:\n"
        f"-# Member since {ts(ago(40), 'd')}\n"
        "✅ Town Hall: **17** (17 or higher)\n"
        "✅ Ranked league: **Legend League I** (**Legend League II** or higher)\n"
        "⏱️ Wars: **2** of 4\n"
        "❌ Missed war attacks: **4** (4 are too many)\n"
        f"-# 1 against Foxes ({ts(ago(7), 'd')}), 2 against Moles ({ts(ago(5), 'd')}), "
        f"1 against Hares ({ts(ago(9), 'd')}, for **Crows**)\n"
        "✅ Three-star rate: **100%** (2 of 2), needs 50%\n"
        "✅ Missed CWL attacks: **0** (1 is too many)\n"
        "✅ Wars before a first CWL: **3** (2 or more)\n"
        "⏱️ Donations: **0** of 1,000\n"
        "✅ Days without activity: **1** (14 are too many)\n"
        "✅ Strikes: **0** (3 are too many)\n"
        "\n"
        "✅ May join: **Ravens** (already in it), **Crows** (full)\n"
        "❌ **Eagles**: Town Hall **17**, needs **18**\n"
        "No rules to join: **Falcons**\n"
        "\n"
        "-# Checked with the game just now."
    )
    assert not SECRETS.search(answer(await server.check(DAN)))


async def stands(world, tag=DAN):
    """How somebody stands with the rules of the Ravens, without the lines around it."""
    said = answer(await world.check(tag, LEADER)).split("\n\n")
    return next((part.split("\n") for part in said if part.startswith("How they stand in")), None)


async def test_a_doubt_comes_with_its_reason(world):
    """And a ban or too many strikes, which stand above, aren't said twice."""
    await world.clan(RAVENS, "Ravens", town_hall=15, war_missed=2, league=TWO, keep=["league"], strikes=2)
    world.game.add(DAN, "Dan", clan=RAVENS, leagueTier=None)
    await world.member(DAN, "Dan")
    for kind, when in (("join", ago(50)), ("leave", ago(2)), ("join", ago(0, hours=5))):
        await world.move(DAN, RAVENS, kind, when)
    await world.war(RAVENS, "Foxes", ago(1), DAN, missed=2)
    await world.flag(DAN, "strike", weight=2)
    await world.flag(DAN, "ban")
    assert (await stands(world))[2:] == [
        "⚠️ Ranked league: not known yet",
        "⚠️ Missed war attacks: **2** (2 are too many) · too many only with wars that ended after they left",
        f"-# 2 against Foxes ({ts(ago(1), 'd')}, had left)",
    ]


async def test_attacks_the_bot_may_have_missed(world):
    await world.clan(RAVENS, "Ravens", town_hall=1, war_missed=2)
    world.game.add(DAN, "Dan", clan=RAVENS)
    await world.member(DAN, "Dan")
    await world.war(RAVENS, "Foxes", ago(3), DAN, missed=1)
    await world.war(RAVENS, "Moles", ago(1), DAN, missed=1, seen=False)
    assert (await stands(world))[1:] == [
        "⚠️ Missed war attacks: **1** (2 are too many) · may be more than ClashHero saw",
        f"-# 1 against Foxes ({ts(ago(3), 'd')})",
    ]


async def test_new_members_are_held_to_the_rules_to_join(world):
    await world.clan(RAVENS, "Ravens", town_hall=18, league=TWO)
    world.game.add(DAN, "Dan", clan=RAVENS)
    await world.member(DAN, "Dan")
    await world.move(DAN, RAVENS, "join", ago(3))
    below = "Town Hall: **17** (18 or higher)"
    league = "✅ Ranked league: **Legend League I** (**Legend League II** or higher)"
    assert (await stands(world))[2:] == [f"❌ {below}", league]
    await world.excuse(RAVENS, DAN, "join")
    await world.rules(RAVENS, war_missed=2)
    await world.war(RAVENS, "Foxes", ago(0, hours=6), DAN, missed=2)
    assert (await stands(world))[2:] == [
        f"✅ {below} · fine with the leaders",
        league,
        "❌ Missed war attacks: **2** (2 are too many)",  # that's another matter
        f"-# 2 against Foxes ({ts(ago(0, hours=6), 'd')})",
    ]


async def test_members_who_are_fine_with_the_leaders(server):
    """The rules to join don't count for them, but strikes do. It's over when they've left for four weeks."""
    server.game.add(DAN, "Dan", 14, TITAN, clan=RAVENS)
    await server.member(DAN, "Dan")
    for kind, when in (("join", ago(200)), ("leave", ago(70)), ("join", ago(50))):
        await server.move(DAN, RAVENS, kind, when)
    await server.excuse(RAVENS, DAN, "join", at=ago(100))
    excused = "✅ May join: **Ravens** (already in it, fine with the leaders)"
    assert lines(await server.check(DAN, LEADER), "✅ May join") == [excused]
    everybody = answer(await server.check(DAN))
    assert "✅ May join: **Ravens** (already in it)\n" in everybody

    server.game.add(DAN, "Dan", 14, TITAN)  # they've left, and ask to join again
    lacks = "**Ravens**: Town Hall **14**, needs **17** · **Titan League 25**, needs **Legend League II**"
    assert f"❌ {lacks}" in lines(await server.check(DAN, LEADER), "❌")
    server.game.add(DAN, "Dan", 14, TITAN, clan=RAVENS)
    await server.flag(DAN, "strike", weight=3)
    assert "❌ **Ravens** (already in it): too many strikes" in lines(await server.check(DAN, LEADER), "❌")
    for clan, kind, when in (
        (RAVENS, "leave", 40),
        (CROWS, "join", 40),
        (CROWS, "leave", 2),
        (RAVENS, "join", 2),
    ):
        await server.move(DAN, clan, kind, ago(when))
    back = await server.check(DAN, LEADER)
    assert "Town Hall **14**, needs **17**" in lines(back, "❌ **Ravens**")[0]
    assert "fine with the leaders" not in answer(back)


async def test_being_fine_with_the_leaders_is_only_said_where_it_matters(server):
    server.game.add(ALICE, "Alice", clan=RAVENS)  # she meets all of the rules
    await server.member(ALICE, "Alice")
    await server.excuse(RAVENS, ALICE, "join")
    assert "fine with the leaders" not in answer(await server.check(ALICE, LEADER))


async def test_rules_for_new_members_say_nothing_about_the_others(world):
    await world.clan(RAVENS, "Ravens", town_hall=18)
    world.game.add(DAN, "Dan", clan=RAVENS)
    await world.member(DAN, "Dan")
    await world.move(DAN, RAVENS, "join", ago(60))
    assert await stands(world) is None


async def test_somebody_the_bot_hasnt_seen_in_the_clan_yet(server):
    server.game.add(ALICE, "Alice", clan=RAVENS)
    assert await stands(server, ALICE) is None


async def test_accounts_left_out_of_a_clans_rules(server):
    """They fit, whatever the rules say and however many strikes they have. Why, only leaders read."""
    server.game.add(DAN, "Dan", 12, TITAN, clan=RAVENS)
    await server.member(DAN, "Dan")
    await server.flag(DAN, "strike", weight=5)
    end = NOW + timedelta(days=11)
    await server.excuse(RAVENS, DAN, until=end)
    said = await server.check(DAN, LEADER)
    assert lines(said, "✅") == ["✅ May join: **Ravens** (already in it, left out of its rules)"]
    head = "How they stand in **Ravens**, Dec 28 – Jan 25, 2027:"
    assert await stands(server) == [head, f"The leaders left them out of all rules until {ts(end, 'd')}."]
    public = answer(await server.check(DAN))
    assert "✅ May join: **Ravens** (already in it)\n" in public and not SECRETS.search(public)
    await server.excuse(RAVENS, DAN)
    assert await stands(server) == [head, "The leaders left them out of all rules."]


# ------------------------------------------------------------------ several accounts


@pytest.fixture
async def six(server):
    """Six accounts, one of each kind. Returns the tags as typed."""
    game = server.game
    game.add(CARA, "Cara", 14, TITAN)
    game.add(EVE, "Eve", 18)
    game.add(ALICE, "Alice")
    game.add(BOB, "Bob", 16, ELECTRO, rushed=12)
    game.add(FINN, "Finn")
    game.add(DAN, "Dan", 18, clan=RAVENS)
    await server.flag(EVE, "ban", "Spy")
    await server.flag(FINN, "strike", weight=3)
    return " ".join((CARA, EVE, ALICE, BOB, FINN, DAN))


async def test_several_accounts_for_everybody(server, six):
    it = await server.check(six)
    assert answer(it) == (
        "Who may join · 6 accounts\n"
        "Town Hall **17** · **Alice** `#PQ0`\n"
        "✅ May join: **Ravens** (**4** free places), **Crows** (full)\n"
        "\n"
        "Town Hall **16** · **Bob** `#PQ2`\n"
        "✅ May join: **Crows** (full)\n"
        "\n"
        "Town Hall **18** · **Dan** `#PQ9`\n"
        "✅ May join: **Ravens** (already in it), **Crows** (full), **Eagles** (**1** free place)\n"
        "\n"
        "Town Hall **14** · **Cara** `#PQ8`\n"
        "❌ Fits no clan with rules to join. Closest is **Crows**: Town Hall **14**, needs **15**\n"
        "\n"
        "Town Hall **18** · **Eve** `#PQL`\n"
        "Ask a leader about this account before you invite them.\n"
        "\n"
        "Town Hall **17** · **Finn** `#PQY`\n"
        "Ask a leader about this account before you invite them.\n"
        "\n"
        "-# Checked with the game just now."
    )
    [menu] = last_view(it).children
    assert menu.placeholder == "Show one in full"
    assert [(o.label, o.value) for o in menu.options][:2] == [("Alice", ALICE), ("Bob", BOB)]


async def test_several_accounts_for_leaders(server, six):
    it = await server.check(six, LEADER)
    assert answer(it).split("\n\n")[4:6] == [
        "Town Hall **18** · **Eve** `#PQL`\n"
        "⛔ **Banned here**\n"
        "Would fit: **Ravens** (**4** free places), **Crows** (full), **Eagles** (**1** free place)",
        "Town Hall **17** · **Finn** `#PQY`\n"
        "⚠️ **3** strikes · 3 are too many in **Ravens**\n"
        "✅ May join: **Crows** (full)",
    ]
    assert [getattr(item, "label", None) for item in last_view(it).children] == [
        None,
        "Post for everyone here",
    ]


async def test_the_clan_that_comes_closest(world):
    """A Town Hall takes longer than a league, and that longer than some hero levels."""
    await world.clan(RAVENS, "Ravens", town_hall=18)
    await world.clan(CROWS, "Crows", league=ONE, heroes=0)
    await world.clan(EAGLES, "Eagles", league=TWO, heroes=0)
    await world.clan(OWLS, "Owls", town_hall=17, league=ONE)
    world.game.add(ALICE, "Alice", league=ELECTRO, rushed=30)
    world.game.add(BOB, "Bob", heroes=[], league=ELECTRO)
    await world.rules(RAVENS, heroes=2)
    said = answer(await world.check(f"{ALICE} {BOB}")).split("\n\n")
    assert said[0].endswith(
        "\n❌ Fits no clan with rules to join. Closest is **Eagles**: **Electro League 33**, needs "
        "**Legend League II** · **30** rushed hero levels, none allowed"
    )


async def test_the_closest_clan_may_be_the_one_theyre_in(server):
    server.game.add(BOB, "Bob", 14, clan=CROWS)
    server.game.add(CARA, "Cara", 14)
    crows = "Town Hall **14**, needs **15**"
    assert lines(await server.check(f"{BOB} {CARA}"), "❌") == [
        f"❌ Fits no clan with rules to join. Closest is **Crows** (already in it): {crows} · "
        "only asked of new members",
        f"❌ Fits no clan with rules to join. Closest is **Crows**: {crows}",  # Falcons and Owls have none
    ]


async def test_an_account_nobody_can_tell_about_comes_after_those_that_fit(world):
    await world.clan(RAVENS, "Ravens", town_hall=17, heroes=0)
    world.game.add(BOB, "Bob", 16)
    world.game.add(ALICE, "Alice", heroes=[])
    world.game.add(CARA, "Cara")
    said = answer(await world.check(f"{BOB} {ALICE} {CARA}"))
    assert [line for line in said.split("\n") if line and "Town Hall **1" not in line[:14]][1:-1] == [
        "✅ May join: **Ravens** (**4** free places)",
        "⚠️ Can't tell yet: rushed hero levels",
        "❌ **Ravens**: Town Hall **16**, needs **17**",  # with one clan, there's no closest
    ]


async def test_clans_beyond_six_are_counted(world):
    world.game.add(ALICE, "Alice")
    world.game.add(BOB, "Bob")
    named = [f"**Clan {n}** (full)" for n in range(8)]
    for n in range(6):
        await world.clan(f"#2P{n}", f"Clan {n}", 50, town_hall=1)
    everything = f"✅ May join: {', '.join(named[:6])}"
    assert lines(await world.check(f"{ALICE} {BOB}"), "✅") == [everything] * 2
    for n in range(6, 8):
        await world.clan(f"#2P{n}", f"Clan {n}", 50, town_hall=1)
    shorter = f"✅ May join: {', '.join(named[:5])}, 3 more"
    assert lines(await world.check(f"{ALICE} {BOB}"), "✅") == [shorter] * 2
    assert lines(await world.check(ALICE), "✅") == [f"✅ May join: {', '.join(named)}"]


async def test_one_of_several_in_full(server, six):
    opened = await server.check(six, LEADER)
    it = await server.pick(last_view(opened), EVE)
    assert it.response.calls[0][0] == "edit" and it.response.last("edit") == {"view": last_view(opened)}
    assert answer(it) == answer(await server.check(EVE, LEADER))
    assert [item.label for item in last_view(it).children] == ["Post for everyone here"]
    theirs = await server.pick(last_view(await server.check(six)), EVE, PLAYER)
    assert answer(theirs) == "Eve (#PQL)\nAsk a leader about this account before you invite them."


async def test_the_menu_goes_by_the_rules_and_roles_of_now(server, six):
    view = last_view(await server.check(six, LEADER))
    asked = len(server.game.asked)
    await server.rules(CROWS, town_hall=17)
    server.managers.clear()  # a leader no longer
    server.at(NOW + timedelta(minutes=5))
    it = await server.pick(view, BOB)
    assert "❌ **Crows**: Town Hall **16**, needs **17**" in answer(it)
    assert answer(it).endswith(f"-# Checked with the game {ts(NOW)}.")
    assert "view" not in it.followup.sent[0][1]
    assert answer(await server.pick(view, EVE)).endswith(
        "Ask a leader about this account before you invite them."
    )
    assert len(server.game.asked) == asked  # the accounts are the same as above
    for clan in (RAVENS, CROWS, EAGLES):
        await repo.delete(server.db, 1, clan)
    with pytest.raises(ResolveError, match="No clan here has rules to join yet"):
        await server.pick(view, BOB)


async def test_the_controls_grey_out_when_their_time_is_up(server, six):
    it = await server.check(six, LEADER)
    view = last_view(it)
    await view.on_timeout()
    [message] = it.followup.messages
    assert message.edits == [{"view": view}] and all(item.disabled for item in view.children)


# ------------------------------------------------------------------ for everyone in the channel

DONE = "✅ Posted for everyone in this channel, without what only leaders read. It won't change by itself."


async def test_a_leader_posts_the_answer_for_everyone(server):
    server.game.add(FINN, "Finn", clan=RAVENS)
    await server.member(FINN, "Finn")
    await server.db.link_player(FINN, LEADER)
    await server.flag(FINN, "strike", weight=2)
    await server.move(FINN, CROWS, "join", ago(90))
    await server.move(FINN, CROWS, "leave", ago(60))
    opened = await server.check(FINN, LEADER)
    view = last_view(opened)
    assert SECRETS.search(answer(opened)) and "(you're in it)" in answer(opened)
    server.at(NOW + timedelta(minutes=3))
    it = await server.share(view)
    assert server.posted == [
        "Finn (#PQY)\n"
        "Town Hall **17** · **Legend League I** · no rushed hero levels\n"
        "\n"
        "✅ May join: **Ravens** (already in it), **Crows** (full)\n"
        "❌ **Eagles**: Town Hall **17**, needs **18**\n"
        "No rules to join: **Falcons**\n"
        "\n"
        f"-# Checked with the game on {ts(NOW, 'f')}."
    ]
    assert answer(it) == DONE
    assert view.share.disabled and it.original_edits == [{"view": view}]


async def test_a_post_says_nothing_of_strikes(server):
    server.game.add(ALICE, "Alice")
    server.game.add(FINN, "Finn")
    await server.flag(FINN, "strike", weight=2)
    opened = await server.check(f"{ALICE} {FINN}", LEADER)
    assert "⚠️ **2** strikes" in answer(opened)
    await server.share(last_view(opened))
    assert "`#PQY`" in server.posted[0] and not SECRETS.search(server.posted[0])


async def test_a_double_click_posts_once(server):
    server.game.add(ALICE, "Alice")
    view = last_view(await server.check(ALICE, LEADER))
    await asyncio.gather(server.share(view), server.share(view))
    await server.share(view)  # on a phone that still shows the old button
    assert len(server.posted) == 1


async def test_only_leaders_post(server):
    server.game.add(ALICE, "Alice")
    view = last_view(await server.check(ALICE, LEADER))
    server.managers.clear()
    with pytest.raises(MissingManagerRole):
        await server.share(view)
    assert server.posted == []


AGAIN = "Nothing was posted: this has changed since you opened it. Check it, then press the button below."


async def test_what_changed_meanwhile_isnt_posted_unseen(server):
    server.game.add(ALICE, "Alice")
    view = last_view(await server.check(ALICE, LEADER))
    await server.rules(RAVENS, town_hall=18)
    it = await server.share(view)
    assert server.posted == [] and answer(it).startswith(f"Alice (#PQ0)\n⚠️ {AGAIN}\n\nTown Hall **17**")
    assert "❌ **Ravens** and **Eagles**: Town Hall **17**, needs **18**" in answer(it)
    await server.flag(ALICE, "ban")
    it = await server.share(last_view(it))
    assert server.posted == [] and "⛔ **Banned here**" in answer(it)


async def test_strikes_that_came_meanwhile_are_shown_first(world):
    """Also where they only matter to a clan without rules to join."""
    await world.clan(RAVENS, "Ravens", town_hall=17)
    await world.clan(CROWS, "Crows", strikes=3)
    world.game.add(ALICE, "Alice")
    view = last_view(await world.check(ALICE, LEADER))
    await world.flag(ALICE, "strike", weight=3)
    it = await world.share(view)
    assert world.posted == [] and AGAIN in answer(it)


async def test_the_button_below_the_change_posts_it(server):
    """There are two then. The first one never posts what's on the second message."""
    server.game.add(ALICE, "Alice")
    view = last_view(await server.check(ALICE, LEADER))
    await server.rules(RAVENS, town_hall=18)
    changed = await server.share(view)
    assert AGAIN in answer(await server.share(view)) and server.posted == []
    assert answer(await server.share(last_view(changed))) == DONE
    assert "❌ **Ravens** and **Eagles**: Town Hall **17**, needs **18**" in server.posted[0]


async def test_free_places_change_all_the_time(server):
    server.game.add(ALICE, "Alice")
    view = last_view(await server.check(ALICE, LEADER))
    await server.db.execute("UPDATE clans SET member_count = 47 WHERE clan_tag = ?", (RAVENS,))
    await server.share(view)
    assert "**Ravens** (**3** free places)" in server.posted[0]


async def test_a_banned_account_isnt_posted(server, six):
    alone = last_view(await server.check(EVE, LEADER))
    with pytest.raises(ResolveError) as error:
        await server.share(alone)
    assert str(error.value) == "Nothing was posted, as only leaders see this: **Eve** (banned here)."
    assert server.posted == []

    it = await server.share(last_view(await server.check(six, LEADER)))
    assert answer(it) == (
        f"{DONE}\nNot in it, as only leaders see why: **Eve** (banned here), **Finn** (too many strikes)."
    )
    [posted] = server.posted
    assert posted.startswith("Who may join · 4 accounts\n") and not SECRETS.search(posted)
    assert not re.search("Eve|Finn|Ask a leader", posted)


async def test_a_channel_the_bot_may_not_write_in(server):
    server.game.add(ALICE, "Alice")
    view = last_view(await server.check(ALICE, LEADER))
    server.here.down = True
    with pytest.raises(ResolveError, match="I couldn't post here"):
        await server.share(view)
    server.here.down = False
    await server.share(view)  # the button still works
    assert len(server.posted) == 1


# ------------------------------------------------------------------ names and limits


async def test_names_with_signs_of_markdown(world):
    await world.clan(RAVENS, "~~Ravens~~", town_hall=17)
    await world.clan(CROWS, "[Crows](x)", town_hall=18)
    world.game.add(ALICE, "*Al_ice*")
    world.game.add(BOB, "**Bob**")
    one = await world.check(ALICE)
    assert answer(one).startswith("\\*Al\\_ice\\* (#PQ0)\n")
    assert "✅ May join: **\\~\\~Ravens\\~\\~** (**4** free places)" in answer(one)
    assert "❌ **\\[Crows](x)**: Town Hall" in answer(one)
    both = await world.check(f"{ALICE} {BOB}")
    assert "**\\*\\*Bob\\*\\*** `#PQ2`" in answer(both)
    assert [o.label for o in last_view(both).show.options] == ["*Al_ice*", "**Bob**"]


def within_limits(it):
    """What an interaction said, if Discord takes every message of it."""
    for _, kw in it.followup.sent:
        assert len(kw["embeds"]) <= 10 and sum(map(len, kw["embeds"])) <= 6000
        assert all(len(e.title) <= 256 and len(e.description) <= 4096 for e in kw["embeds"])
    return "\n".join(answers(it))


def long_name(n):
    """As long as the game allows, and full of signs that have to be escaped."""
    return f"_*{n:02}*_".center(15, "~")


@pytest.fixture
async def big(world):
    """25 clans, every one with rules of its own."""
    for n, tag in enumerate(many(25)):
        await world.clan(tag.replace("#QQ", "#2G"), long_name(n), n, town_hall=18, heroes=n, strikes=n + 1)
    return world


async def test_25_accounts_and_25_clans(big):
    for n, tag in enumerate(many(25)):
        big.game.add(tag, long_name(n), 18)
    for user in (PLAYER, LEADER):
        it = await big.check(" ".join(many(25)), user)
        said = within_limits(it)
        assert all(f"`{tag}`" in said for tag in many(25)) and said.count(", 20 more") == 25
        assert [bool(kw.get("view")) for _, kw in it.followup.sent] == [False, False, True]
        assert len(last_view(it).show.options) == 25
    done = await big.share(last_view(it))
    assert answer(done) == DONE and len(big.posted) == 3
    assert all(f"`{tag}`" in "\n".join(big.posted) for tag in many(25))


async def test_one_account_and_25_clans_that_each_say_something_else(big):
    big.game.add(BOB, long_name(0), 17, rushed=40)
    said = within_limits(await big.check(BOB))
    assert all(f"\\*{n:02}\\*" in said for n in range(25)) and said.count("❌") == 25
    await big.flag(BOB, "strike", weight=10)
    said = within_limits(await big.check(BOB, LEADER))
    assert said.count("too many in") == 10 and said.count("too many strikes") == 10
