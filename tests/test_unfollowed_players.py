"""A page about a player ClashHero has nothing on: a typo in the tag, or somebody it doesn't follow. An
empty page doesn't say which, and everybody in the channel reads it."""

from types import SimpleNamespace as NS

import coc
import pytest
from test_api_outage import maintenance
from test_which_clan import ALPHA, bot, server, text  # noqa: F401

from clashhero.utils.fmt import player_link

COMMANDS = [
    "legends logs",
    "legends history",
    "war history",
    "cwl history",
    "capital history",
    "clan history",
]
FROM_RECORDS = COMMANDS[1:]  # /legends logs reads them from the game: tests/test_legend_not_followed.py
ALICE, NOBODY = "#9LL8QQ2", "#9LL8QQ8"
FOLLOWED = ALPHA + "0"  # in a linked clan
NO_RECORD = (
    "ClashHero has no record of **\\*Alice\\*** yet. It follows members of linked clans and linked accounts."
)


class Game:
    """The game's API: it knows Alice, and remembers which players it was asked for."""

    def __init__(self, error=None):
        self.asked, self.error = [], error

    async def get_player(self, tag):
        self.asked.append(tag)
        if self.error is not None:
            raise self.error
        if tag != ALICE:
            raise coc.NotFound(NS(status=404, reason="nf"), {"reason": "notFound", "message": ""})
        return NS(tag=tag, name="*Alice*")

    async def get_clan(self, tag):
        raise coc.NotFound(NS(status=404, reason="nf"), {"reason": "notFound", "message": ""})


async def look_up(server, command, tag, *options):  # noqa: F811
    """The one page somebody gets who types this tag."""
    typed = {"name": "player", "type": 3, "value": tag}
    [page] = await server.use(command, typed, *options)
    return page


async def fought(db, tag, *, war_type="random", season=None, is_opponent=0):
    """A war long ago with this player in it."""
    war = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, state, team_size, "
        "preparation_start, start_time, end_time) VALUES (?, '#X', 'Them', ?, ?, 'warEnded', 1, "
        "'2026-01-05T00:00:00+00:00', '2026-01-06T00:00:00+00:00', '2026-01-07T00:00:00+00:00')",
        (ALPHA, war_type, season),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, 'Bob', 17, 1, ?)",
        (war, tag, is_opponent),
    )


@pytest.mark.parametrize("command", COMMANDS)
async def test_a_tag_nobody_has_is_refused_like_everywhere(server, command):  # noqa: F811
    server.bot.coc = Game()
    page = await look_up(server, command, NOBODY)
    assert page.private
    assert text(page) == "❌ No player has that tag in Clash of Clans. Check it for typos."


@pytest.mark.parametrize("command", FROM_RECORDS)
async def test_somebody_it_does_not_follow_has_a_name(server, command):  # noqa: F811
    game = server.bot.coc = Game()
    page = await look_up(server, command, ALICE)
    assert text(page) == f"\\*Alice\\* ({ALICE})\n{NO_RECORD}"
    assert page.data["embeds"][0]["url"] == player_link(ALICE)
    assert not page.private and game.asked == [ALICE]


@pytest.mark.parametrize("command", FROM_RECORDS)
async def test_a_followed_player_without_data_keeps_the_page(server, command):  # noqa: F811
    game = server.bot.coc = Game()
    page = await look_up(server, command, FOLLOWED)
    assert not page.private and "no record of" not in text(page)
    # Only /clan history needs the profile: it's a page of the player's card.
    assert game.asked == ([FOLLOWED] if command == "clan history" else [])


@pytest.mark.parametrize("command", FROM_RECORDS)
async def test_the_page_stays_while_the_game_is_down(server, command):  # noqa: F811
    server.bot.coc = Game(maintenance())
    page = await look_up(server, command, NOBODY)
    assert not page.private and "no record of" not in text(page)


async def test_somebody_who_left_long_ago_keeps_older_wars(server):  # noqa: F811
    """Their profile is deleted before their wars are."""
    game = server.bot.coc = Game()
    await fought(server.bot.db, ALICE, war_type="cwl", season="2026-01")
    page = await look_up(server, "war history", ALICE)
    assert text(page).endswith("No regular wars or CWL recorded in the last 90 days.")
    page = await look_up(server, "cwl history", ALICE, {"name": "season", "type": 3, "value": "2026-02"})
    assert text(page).endswith("No CWL wars recorded for these accounts.")
    assert not game.asked


async def test_an_opponent_in_a_war_is_not_followed(server):  # noqa: F811
    server.bot.coc = Game()
    await fought(server.bot.db, ALICE, is_opponent=1)
    assert text(await look_up(server, "war history", ALICE)).endswith(NO_RECORD)
