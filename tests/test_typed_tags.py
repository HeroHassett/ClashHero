"""What people type where a tag belongs: a name, the other kind of tag, the game's own link, a typo."""

from types import SimpleNamespace as NS

import coc
import discord
import pytest

from clashhero.cogs import _base
from clashhero.cogs.setup import Setup
from clashhero.repos.push_text import read_players
from clashhero.repos.rosters import parse_tags
from clashhero.utils import resolve
from clashhero.utils.fmt import clan_link, player_link
from clashhero.utils.resolve import ResolveError, parse_tag, resolve_clan, resolve_clans, resolve_player

CLAN, PLAYER = "#2PP0JCCL", "#9LL8QQ2"  # Night Owls and Alice
NOBODY = "#2PP0JCC8"


class Game:
    """The Clash of Clans API: it knows one clan and one player, and keeps what it was asked."""

    def __init__(self, *, error=None):
        self.asked, self.error = [], error

    def _answer(self, kind, tag, known, name):
        self.asked.append((kind, tag))
        if self.error is not None and len(self.asked) > 1:
            raise self.error
        if tag != known:
            raise not_found()
        return NS(tag=tag, name=name)

    async def get_clan(self, tag):
        return self._answer("clan", tag, CLAN, "Night *Owls*")

    async def get_player(self, tag):
        return self._answer("player", tag, PLAYER, "Alice")


def not_found():
    return coc.NotFound(NS(status=404, reason="nf"), {"reason": "notFound", "message": ""})


def maintenance():
    return coc.Maintenance(NS(status=503, reason="m"), {"reason": "inMaintenance", "message": ""})


class Asked:
    """A command somebody used with these options, and what it answers."""

    def __init__(self, game=None, **typed):
        self.client = NS(coc=game or Game())
        self.namespace = NS(**typed)
        self.command, self.guild_id, self.channel_id = None, 5, None
        self.answers, self.type = [], None
        self.response = self
        self.followup = NS(send=self.send_message)

    def is_done(self):
        return self.type is not None or bool(self.answers)

    async def defer(self, *, ephemeral=False, **kw):
        assert ephemeral, "everybody would see the bot thinking about somebody's typo"
        self.type = discord.InteractionResponseType.deferred_channel_message

    async def original_response(self):
        return NS(flags=NS(loading=True, ephemeral=True))

    async def send_message(self, *, embed, ephemeral):
        assert ephemeral
        self.answers.append(embed.description)


async def answer(error, game=None, **typed):
    """What the person reads when a command they used with these options fails with ``error``."""
    asked = Asked(game, **typed)
    await _base.send_error(asked, error)
    [text] = asked.answers
    return text.removeprefix("❌ ")


# ------------------------------------------------------------------ the game doesn't know it


@pytest.mark.parametrize("option", ["clan", "clan_tag"])
async def test_a_players_tag_where_a_clans_belongs_is_named(option):
    assert await answer(not_found(), **{option: PLAYER}) == (
        f"`{PLAYER}` is the player **Alice**, not a clan. Give the clan's tag (like `#2PP0JCCL`)."
    )


@pytest.mark.parametrize("option", ["player", "player_tag"])
async def test_a_clans_tag_where_a_players_belongs_is_named(option):
    assert await answer(not_found(), **{option: " 2pp0jccl "}) == (  # as typed, and * is no bold text
        f"`{CLAN}` is the clan **Night \\*Owls\\***, not a player. Give the player's tag (like `#2PP0JCCL`)."
    )


async def test_a_tag_nobody_has_says_what_was_looked_for():
    text = "No {} has that tag in Clash of Clans. Check it for typos."
    assert await answer(not_found(), clan=NOBODY) == text.format("clan")
    assert await answer(not_found(), player=NOBODY) == text.format("player")


async def test_with_a_clan_and_a_player_typed_it_is_the_player_that_was_looked_for():
    """/war remaining: a player is looked up wherever they are, so the clan isn't what's wrong."""
    text = "No player has that tag in Clash of Clans. Check it for typos."
    assert await answer(not_found(), clan=CLAN, player=NOBODY) == text


async def test_the_other_kind_is_only_asked_for_once_and_only_after_an_error():
    game = Game()
    await answer(not_found(), game, clan=PLAYER)
    assert game.asked == [("player", PLAYER)]
    game = Game()
    assert "down for maintenance" in await answer(maintenance(), game, clan=PLAYER)
    assert "Nope." in await answer(ResolveError("Nope."), game, clan=PLAYER)
    assert not game.asked


@pytest.mark.parametrize("trouble", [maintenance(), coc.GatewayError(504, "gateway"), TimeoutError()])
async def test_when_the_second_question_fails_the_first_answer_stands(trouble):
    game = Game(error=trouble)
    game.asked.append("the command's own question")
    assert await answer(not_found(), game, clan=PLAYER) == (
        "No clan has that tag in Clash of Clans. Check it for typos."
    )


async def test_without_a_typed_tag_the_old_sentence_stays():
    """A button, a clan the channel stands for, or an alias: there is no typo to speak of."""
    game = Game()
    for typed in ({}, {"clan": None}, {"clan": "Owls"}, {"member": PLAYER}):
        assert await answer(not_found(), game, **typed) == "Couldn't find that tag in Clash of Clans."
    asked = Asked(game)
    del asked.namespace
    await _base.send_error(asked, not_found())
    assert asked.answers and not game.asked


# ------------------------------------------------------------------ no tag at all


def test_a_name_is_answered_with_what_a_tag_looks_like():
    with pytest.raises(ResolveError) as said:
        parse_tag("Night Owls", "clan")
    assert str(said.value) == "`Night Owls` isn't a clan tag. Give the clan's tag (like `#2PP0JCCL`)."
    with pytest.raises(ResolveError) as said:
        parse_tag("Alice!")
    assert str(said.value) == "`Alice!` isn't a player tag. Give the player's tag (like `#2PP0JCCL`)."


async def test_every_command_says_so_the_same_way(db):
    asked = Asked()
    asked.client.db, asked.user = db, NS(id=1)
    with pytest.raises(ResolveError, match="`Night Owls` isn't a clan tag. Give the clan's tag"):
        await resolve_clan(asked, "Night Owls")
    with pytest.raises(ResolveError, match="`#hello` isn't a player tag. Give the player's tag"):
        await resolve_player(asked, "#hello")


async def test_setup_clan_asks_for_a_clans_tag(db):
    cog = Setup(NS(db=db))
    for typed, said in (("Night Owls", "isn't a clan tag"), (player_link(PLAYER), "a player, not a clan")):
        with pytest.raises(ResolveError, match=said):
            await cog.setup_clan.callback(cog, Asked(), typed)


async def test_a_clan_typed_twice_counts_once(db):
    """By its tag, its alias and once more by its tag: the others keep the order they were typed in."""
    asked = Asked()
    asked.client.db = db
    for tag, alias in ((CLAN, "owls"), (NOBODY, "foxes")):
        await db.add_guild_clan(5, tag)
        await db.set_clan_alias(5, tag, alias)
    assert await resolve_clans(asked, f"foxes {CLAN}, owls {NOBODY} {CLAN}") == [NOBODY, CLAN]


# ------------------------------------------------------------------ the game's own links


async def test_a_link_counts_as_the_tag_in_it(db):
    asked = Asked()
    asked.client.db, asked.user = db, NS(id=1)
    await db.add_guild_clan(5, CLAN)
    assert parse_tag(clan_link(CLAN), "clan") == await resolve_clan(asked, clan_link(CLAN)) == CLAN
    assert parse_tag(player_link(PLAYER)) == await resolve_player(asked, player_link(PLAYER)) == PLAYER


async def test_a_link_to_the_other_kind_is_named_too(db):
    """The link itself says what it leads to: a clan and a player can have the same tag."""
    asked = Asked()
    asked.client.db, asked.user = db, NS(id=1)
    with pytest.raises(resolve.WrongKind) as clan:
        await resolve_clan(asked, player_link(PLAYER))
    assert await answer(clan.value, clan=player_link(PLAYER)) == (
        f"`{PLAYER}` is the player **Alice**, not a clan. Give the clan's tag (like `#2PP0JCCL`)."
    )
    with pytest.raises(resolve.WrongKind) as player:
        await resolve_player(asked, clan_link(NOBODY))
    assert await answer(player.value, player=clan_link(NOBODY)) == (  # the game can't say its name
        "That link leads to a clan, not a player. Give the player's tag (like `#2PP0JCCL`)."
    )


async def test_another_link_is_refused_as_it_was(db):
    asked = Asked()
    asked.client.db, asked.user = db, NS(id=1)
    army = "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0-2x3"
    for link in (army, "https://example.com/en?action=OpenClanProfile&tag=2PP0JCCL"):
        with pytest.raises(ResolveError, match="isn't a clan tag"):
            await resolve_clan(asked, link)
        with pytest.raises(ResolveError, match="isn't a player tag"):
            await resolve_player(asked, link)


def test_links_in_a_list_of_players():
    alice, bob = player_link(PLAYER), "https://link.clashofclans.com/en?action=OpenPlayerProfile&tag=%238QQ2"
    assert parse_tags(f"{alice}, {bob}\n#2LL2 {clan_link(CLAN)}") == [PLAYER, "#8QQ2", "#2LL2"]
    read = read_players(f"1. {alice}\nBob <{bob}>", {"#8QQ2": "Bob"})
    assert read.players == ((PLAYER, None), ("#8QQ2", "Bob")) and not read.problems
    [problem] = read_players(clan_link(CLAN), {}).problems  # a clan can't take part
    assert problem.startswith('Nobody in the clan is called "https://link.clashofclans.com/"')
