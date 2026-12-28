"""The live leaderboard of a server: who gets on it with /legendboard, and what it says without players."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from test_help import bot  # noqa: F401
from test_which_clan import (  # noqa: F401
    ALPHA,
    CLICK,
    MEMBER,
    OTHER_CHANNEL,
    SERVER,
    menu_of,
    server,
    text,
)

from clashhero.cogs.legends import board_option
from clashhero.repos import legends as repo
from clashhero.repos import ranks
from clashhero.services import cards
from clashhero.services import icons as unit_icons
from clashhero.utils.fmt import clan_link, player_link
from clashhero.utils.seasons import legend_day_id

ALICE, BOB, CAROL, DAVE, EVE = "#PYL", "#PQG", "#PRJ", "#PCU", "#PV0"
NAMES = {ALICE: "Alice", BOB: "Bob", CAROL: "Carol", DAVE: "Dave", EVE: "Eve"}
TOP, LOW = "Legend League I", "Titan League 27"
CLAN = f"[Alpha]({clan_link(ALPHA)})"
MAKE_ROOM = "Take some off with `/legendboard remove`. `mode: Replace` takes everybody off first."
EMPTY = (
    "Nobody is on this leaderboard yet. `/legendboard import` adds a clan's players, "
    "`/legendboard add` one player."
)


class Game:
    """The game, with a clan of these players: the league each of them is in."""

    def __init__(self, leagues):
        self.players = [
            NS(tag=tag, name=NAMES[tag], trophies=9 - i, _raw_data={"leagueTier": {"name": league}})
            for i, (tag, league) in enumerate(leagues.items())
        ]

    async def get_clan(self, tag):
        return NS(tag=tag, name="Alpha", members=self.players)

    async def get_player(self, tag):
        return next(p for p in self.players if p.tag == tag)


def typed(name, value):
    return {"name": name, "type": 3, "value": value}


async def do(server, command, *options):  # noqa: F811
    """What a leader gets for an answer; nobody else sees it."""
    [answer] = await server.use(f"legendboard {command}", *options)
    assert answer.private
    return text(answer)


def linked(tag):
    return f"[{NAMES[tag]}]({player_link(tag)}) `{tag}`"


async def on_it(server):  # noqa: F811
    return set(await repo.board_tags(server.bot.db, SERVER))


# ------------------------------------------------------------------ who gets on it


@pytest.mark.parametrize("mode", ["append", "replace"])
async def test_a_clan_without_such_players_leaves_the_leaderboard_as_it_is(server, mode):  # noqa: F811
    """ "Replace" took everybody off, and said that it had imported 0/0."""
    await repo.board_add(server.bot.db, SERVER, [CAROL, DAVE])
    server.bot.coc = Game({ALICE: LOW, BOB: "Unranked"})
    assert await do(server, "import", typed("clan", ALPHA), typed("mode", mode)) == (
        f"❌ Nobody in {CLAN} is in Dragon League 28 or higher. The leaderboard stays as it is."
    )
    assert await on_it(server) == {CAROL, DAVE}


async def test_replace_puts_a_clans_players_in_the_place_of_the_others(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "BOARD_LIMIT", 2)  # there's room for them once the others are off
    await repo.board_add(server.bot.db, SERVER, [CAROL, DAVE])
    server.bot.coc = Game({ALICE: TOP, BOB: TOP, EVE: LOW})
    assert await do(server, "import", typed("clan", ALPHA), typed("mode", "replace")) == (
        f"✅ Added {CLAN}'s **2** players in Dragon League 28 or higher."
    )
    assert await on_it(server) == {ALICE, BOB}


@pytest.mark.parametrize(
    ("before", "places", "answer"),
    [
        ([DAVE], 9, "✅ Added {all}."),
        ([ALICE], 9, "✅ Added **2** of {all}. 1 was on the leaderboard already."),
        ([ALICE, BOB], 9, "✅ Added **1** of {all}. 2 were on the leaderboard already."),
        ([ALICE, BOB, CAROL], 3, "✅ Nothing to add: {all} are on the leaderboard already."),
        (
            [DAVE],
            3,
            "✅ Added **2** of {all}. There was no room for 1: the leaderboard holds 3 players. {make_room}",
        ),
        (
            [ALICE, DAVE],
            3,
            "✅ Added **1** of {all}. 1 was on the leaderboard already. There was no room for 1: the "
            "leaderboard holds 3 players. {make_room}",
        ),
        (
            [DAVE, EVE],
            2,
            "❌ The leaderboard is full (2 players), so nobody was added. {make_room}",
        ),
        (
            [ALICE, DAVE],
            2,
            "❌ The leaderboard is full (2 players), so nobody was added. **1** of {all} is on it already. "
            "{make_room}",
        ),
        (
            [ALICE, BOB],
            2,
            "❌ The leaderboard is full (2 players), so nobody was added. **2** of {all} are on it already. "
            "{make_room}",
        ),
    ],
)
async def test_an_import_says_who_was_added_and_why_others_werent(
    server,  # noqa: F811
    monkeypatch,
    before,
    places,
    answer,
):
    """It said "Imported 2/3" with a green check mark, and "Imported 0/3" as well."""
    monkeypatch.setattr(repo, "BOARD_LIMIT", places)
    await repo.board_add(server.bot.db, SERVER, before)
    server.bot.coc = Game({ALICE: TOP, BOB: TOP, CAROL: TOP})
    assert await do(server, "import", typed("clan", ALPHA)) == answer.format(
        all=f"{CLAN}'s **3** players in Dragon League 28 or higher", make_room=MAKE_ROOM
    )


async def test_an_import_of_one_player(server):  # noqa: F811
    server.bot.coc = Game({ALICE: TOP, BOB: LOW})
    answers = [await do(server, "import", typed("clan", ALPHA)) for _ in range(2)]
    one = f"{CLAN}'s **1** player in Dragon League 28 or higher"
    assert answers == [f"✅ Added {one}.", f"✅ Nothing to add: {one} is on the leaderboard already."]


async def test_add_says_why_it_doesnt_add_a_player(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "BOARD_LIMIT", 2)
    await repo.board_add(server.bot.db, SERVER, [CAROL])
    server.bot.coc = Game({ALICE: TOP, BOB: TOP})
    alice, bob = linked(ALICE), linked(BOB)
    answers = [await do(server, "add", typed("player", tag)) for tag in (ALICE, ALICE, BOB)]
    assert answers == [
        f"✅ Added {alice} to the leaderboard.",
        f"❌ {alice} is on the leaderboard already.",
        "❌ The leaderboard is full (2 players). Take someone off with `/legendboard remove` to make room "
        f"for {bob}.",
    ]


async def test_add_says_when_a_players_battles_arent_recorded(server):  # noqa: F811
    """They're from Dragon League 28 up. The leaderboard takes everybody, and has only trophies of others."""
    server.bot.coc = Game({ALICE: "Dragon League 28", BOB: LOW})
    answers = [await do(server, "add", typed("player", tag)) for tag in (ALICE, BOB)]
    assert answers == [
        f"✅ Added {linked(ALICE)} to the leaderboard.",
        f"✅ Added {linked(BOB)} to the leaderboard.\n"
        "ℹ️ Their attacks and defenses show once they reach Dragon League 28 or higher.",
    ]


# ------------------------------------------------------------------ the menu below it


@pytest.mark.parametrize(
    ("league", "attacks", "facts"),
    [
        ("Dragon League 28", [], "Dragon 28 · 713 trophies · today 0"),
        (LOW, [], "Titan 27 · 713 trophies"),
        (LOW, [40], "Titan 27 · 713 trophies · today +40"),
    ],
)
def test_the_menu_leaves_out_a_today_that_isnt_known(league, attacks, facts):
    alice = repo.BoardEntry(ALICE, "Alice", 17, 713, repo.DayStats(ALICE, attacks), league)
    assert board_option(1, alice).description == f"#1 · TH17 · {facts}"


async def posted(server):  # noqa: F811
    """The leaderboard's message in the channel it's for."""
    before = set(server.messages)
    await server.use("legendboard setchannel", {"name": "channel", "type": 7, "value": str(OTHER_CHANNEL)})
    [board] = [m for i, m in server.messages.items() if i not in before and not m.answer]
    return board


async def test_a_player_picked_in_the_menu_comes_as_the_picture_of_their_day(server, monkeypatch):  # noqa: F811
    """As /legends day answers, but only to who picked. This was the last page of a day made of text."""
    drawn, db, today = [], server.bot.db, legend_day_id()

    async def nothing(*_):
        return None

    async def official(*_):
        return "v2"

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", nothing)
    monkeypatch.setattr(ranks, "counting_until", nothing)  # or a line above it says so, at some times
    monkeypatch.setattr(ranks, "final_ranking_id", official)
    monkeypatch.setattr(cards, "render_legend_day", lambda **kw: drawn.append(kw) or b"png")
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, updated_at) "
        "VALUES (?, 'Alice', 17, 5040, ?, ?)",
        (ALICE, TOP, datetime.now(UTC).isoformat()),
    )
    await db.execute("INSERT INTO legend_days VALUES (?, ?, 'x', 5000, 5040)", (ALICE, today))
    await repo.board_add(db, SERVER, [ALICE])
    board = await posted(server)
    pick = {"component_type": 3, "custom_id": menu_of(board)["custom_id"], "values": [ALICE]}
    [answer] = await server.event(CLICK, pick, MEMBER, board)
    assert [(kw["player_name"], kw["day"]) for kw in drawn] == [("Alice", today)]
    assert answer.private and text(answer) == "" and len(answer.data["attachments"]) == 1
    [buttons] = answer.data["components"]
    assert [b["label"] for b in buttons["components"]] == ["Yesterday", "Legend Logs"]


# ------------------------------------------------------------------ without players


async def shown(server):  # noqa: F811
    """The table of the leaderboard as it's posted, and as /legendboard list has it."""
    board = await posted(server)
    [listed] = await server.use("legendboard list")
    return [m.data["embeds"][0]["description"] for m in (board, listed)]


async def test_an_empty_leaderboard_says_how_players_get_on_it(server):  # noqa: F811
    assert await shown(server) == [EMPTY, EMPTY]


@pytest.mark.parametrize(("tags", "who"), [([ALICE], "1 player"), ([ALICE, BOB, CAROL], "3 players")])
async def test_a_leaderboard_of_players_who_havent_been_read_yet(server, tags, who):  # noqa: F811
    await repo.board_add(server.bot.db, SERVER, tags)
    waiting = f"{who} added. Their trophies follow within a few minutes."
    assert await shown(server) == [waiting, waiting]


@pytest.mark.parametrize(
    ("command", "options", "clans"),
    [
        ("legends clan", [typed("clan", ALPHA)], "this clan"),
        ("legends leaderboard", [typed("clans", ALPHA)], "this clan"),
        ("legends leaderboard", [], "these clans"),
    ],
)
async def test_todays_page_of_clans_without_such_players(server, command, options, clans):  # noqa: F811
    [page] = await server.use(command, *options)
    assert text(page).split("\n", 1)[1] == (
        f"Nobody in {clans} is in Dragon League 28 or higher at the moment."
    )
