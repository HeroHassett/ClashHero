from types import SimpleNamespace as NS

import pytest

from clashhero.cogs._war_embeds import BLANK
from clashhero.cogs.boosts import Boosts, boosts_embeds, group_boosts
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import active_super_troops


def test_active_super_troops_from_raw_payload():
    raw = {
        "troops": [
            {"name": "Super Archer", "level": 10, "superTroopIsActive": True},
            {"name": "Sneaky Goblin", "level": 4, "superTroopIsActive": False},
            {"name": "Archer", "level": 12},
        ]
    }
    assert active_super_troops(raw) == ("Super Archer",)


def test_group_boosts_orders_troops_and_players():
    grouped = group_boosts(
        [
            ("bob", 15, ("Super Archer",)),
            ("Alice", 16, ("Super Archer", "Sneaky Goblin")),
            ("Carl", 16, ("Super Archer",)),
            ("Dan", 14, ()),
        ]
    )
    assert list(grouped) == ["Super Archer", "Sneaky Goblin"]
    assert grouped["Super Archer"] == [("Alice", 16), ("Carl", 16), ("bob", 15)]
    assert grouped["Sneaky Goblin"] == [("Alice", 16)]


def test_boosts_embed():
    grouped = group_boosts([("Alice", 16, ("Super Archer",)), ("Bob", 15, ("Super Archer", "Super Wizard"))])
    [embed] = boosts_embeds("Clan", "#C", grouped, 2, 48, 0x123456, badge_url="https://badge/c.png")
    assert embed.title == "Super troop boosts"
    assert embed.author.name == "Clan (#C)" and embed.author.icon_url == "https://badge/c.png"
    assert embed.author.url.endswith("tag=C")
    assert "**2** of 48 members" in embed.description
    assert [f.name for f in embed.fields] == ["Super Archer (2)", "Super Wizard (1)"]
    assert embed.fields[0].value == "TH16 Alice\nTH15 Bob"
    assert embed.color.value == 0x123456


def test_boosts_embed_game_icons(monkeypatch):
    icons = {
        "super_archer": "<:super_archer:1>",
        "th16": "<:th16:2>",
        "super_barbarian": "<:super_barbarian:3>",
    }
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    [embed] = boosts_embeds("Clan", "#C", group_boosts([("Alice", 16, ("Super Archer",))]), 1, 2)
    assert embed.title == "<:super_barbarian:3> Super troop boosts"
    assert (embed.fields[0].name, embed.fields[0].value) == (
        "<:super_archer:1> Super Archer (1)",
        "<:th16:2> Alice",
    )


def test_boosts_embed_empty():
    [embed] = boosts_embeds("Clan", "#C", {}, 0, 50)
    assert "Nobody in **Clan**" in embed.description
    assert not embed.fields


@pytest.mark.parametrize(
    ("players", "columns"),
    [(10, [10]), (11, [4, 4, 3]), (27, [9, 9, 9]), (28, [10, 9, 9]), (50, [17, 17, 16])],
)
def test_more_than_ten_names_stand_in_three_even_columns(players, columns):
    """27 names were a column of 26 and one with a single name."""
    boosts = group_boosts([(f"Player {i:02d}", 16, ("Super Archer",)) for i in range(players)])
    [embed] = boosts_embeds("Clan", "#C", boosts, players, 50)
    assert [f.name for f in embed.fields] == [f"Super Archer ({players})", BLANK, BLANK][: len(columns)]
    assert [len(f.value.split("\n")) for f in embed.fields] == columns
    listed = [name for f in embed.fields for name in f.value.split("\n")]
    assert listed == [f"TH16 Player {i:02d}" for i in range(players)]


def test_the_longest_names_fit_a_column(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"th18": "<:th18:1300000000000000321>"})
    boosts = group_boosts([("*" * 15, 18, ("Super Archer",))] * 50)
    [embed] = boosts_embeds("Clan", "#C", boosts, 50, 50)
    assert sum(f.value.count("<:th18:") for f in embed.fields) == 50
    assert all(len(f.value) <= 1024 for f in embed.fields)


def test_the_boosts_of_a_full_clan_are_one_message(monkeypatch):
    """Two each, which is all a player can have, and the longest names: too much for the icons."""
    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1300000000000000321>"})
    players = [("*" * 15, 16, (f"Troop {i % 9}", f"Troop {(i + 1) % 9}")) for i in range(50)]
    embeds = boosts_embeds("Clan", "#C", group_boosts(players), 50, 50)
    assert sum(len(e) for e in embeds) <= 6000
    listed = [name for e in embeds for f in e.fields for name in f.value.split("\n")]
    assert listed == ["TH16 " + r"\*" * 15] * 100


def test_the_columns_of_a_troop_stay_in_one_embed():
    """Discord allows 25 fields."""
    players = [(f"Player {i:02d}", 16, (f"Troop {i % 9}",)) for i in range(99)]
    first, second = boosts_embeds("Clan", "#C", group_boosts(players), 50, 50)
    assert len(first.fields) == 24 and [f.name for f in second.fields] == ["Troop 8 (11)", BLANK, BLANK]
    assert (first.title, second.title) == ("Super troop boosts (1/2)", "Super troop boosts (2/2)")


class FakeCoc:
    def __init__(self, players):
        self.players = players
        self.requested = None

    async def get_clan(self, tag):
        return NS(tag=tag, name="Clan", members=[NS(tag=p.tag) for p in self.players])

    async def get_players(self, tags):
        self.requested = list(tags)
        for p in self.players:
            yield p


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class FakeResponse:
    def __init__(self):
        self.deferred = False

    async def defer(self, **kwargs):
        self.deferred = True

    def is_done(self):
        return self.deferred


def player(tag, name, th, *active):
    troops = [{"name": t, "level": 1, "superTroopIsActive": True} for t in active]
    return NS(tag=tag, name=name, town_hall=th, _raw_data={"troops": [{"name": "Archer"}, *troops]})


async def test_boosts_command_reads_raw_payloads(db):
    coc = FakeCoc([player("#A", "Alice", 16, "Super Archer"), player("#B", "Bob", 15)])
    bot = NS(db=db, coc=coc)
    interaction = NS(client=bot, guild_id=1, channel_id=10, response=FakeResponse(), followup=FakeFollowup())
    await Boosts.boosts.callback(Boosts(bot), interaction, "#2PP")
    assert interaction.response.deferred
    assert coc.requested == ["#A", "#B"]
    [msg] = interaction.followup.sent
    [embed] = msg["embeds"]
    assert "**1** of 2 members" in embed.description
    assert [(f.name, f.value) for f in embed.fields] == [("Super Archer (1)", "TH16 Alice")]
