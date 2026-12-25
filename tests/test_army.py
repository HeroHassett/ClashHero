from types import SimpleNamespace as NS

import coc
import pytest

from clashhero.cogs._info_embeds import army_link, army_param, summarize_army
from clashhero.cogs.army import Army, army_embed_fields

LINK = "https://link.clashofclans.com/en?action=CopyArmy&army="


async def shown(link, name=None):
    """What /army link answers, and where its button leads."""
    client, sent = coc.Client(), []
    client._load_static()

    async def send_message(**answer):
        sent.append(answer)

    cog = Army(NS(coc=client, db=None, collector=None))
    interaction = NS(guild_id=None, response=NS(send_message=send_message))
    await cog.army_link_cmd.callback(cog, interaction, link, name)
    [answer] = sent
    [button] = answer["view"].children
    return answer["embed"], button.url


def test_army_param():
    link = "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0-2x3s1x9-3x2"
    assert army_param(link) == "u10x0-2x3s1x9-3x2"
    assert army_param("u10x0s1x9") == "u10x0s1x9"
    with pytest.raises(ValueError):
        army_param("hello world")
    assert army_link("u1x0").endswith("army=u1x0")


async def test_heroes_have_the_whole_width_and_the_rest_stands_side_by_side():
    """In a third of the width a hero's equipment went to the next line, under the wrong picture."""
    embed, _ = await shown(LINK + "h0p8e14_8-1p9e48_39i1x188-2x26d2x5u1x75-1x58s5x98-1x9")
    assert [(f.name.split(" (")[0], f.inline) for f in embed.fields] == [
        ("Heroes", False),
        ("Troops", True),
        ("Spells", True),
        ("Clan Castle", True),
    ]


async def test_the_word_spell_isnt_said_twice():
    """Under Spells every row is one. In the Clan Castle they stand among troops."""
    embed, _ = await shown(LINK + "i1x0d2x0s9x0-1x2")
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Spells (11 space)"] == "`  9x` Lightning\n`  1x` Rage"
    assert fields["Clan Castle"] == "`  1x` Barbarian\n`  2x` Lightning Spell"


async def test_summarize_army_from_static_data():
    client = coc.Client()
    client._load_static()
    recipe = client.parse_army_link("u10x0-2x3s1x9-3x2")
    s = summarize_army(recipe)
    assert s.troops == [("Barbarian", 10, 1), ("Giant", 2, 5)]
    assert s.troop_space == 20
    assert s.spell_space == 1 + 6
    titles = [t for t, _ in army_embed_fields(s)]
    assert titles == ["Troops (20 space)", "Spells (7 space)"]


def test_army_fields_use_unit_icons(monkeypatch):
    from clashhero.cogs._info_embeds import ArmySummary
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(
        EMOJIS,
        "_by_name",
        {"thrower": "<:thrower:1>", "dragon_duke": "<:dragon_duke:2>", "phoenix": "<:phoenix:3>"},
    )
    s = ArmySummary(
        troops=[("Thrower", 9, 16), ("Mystery", 1, 1)],
        spells=[],
        cc_troops=[("Thrower", 1)],
        cc_spells=[],
        heroes=[("Dragon Duke", "Phoenix", ["Fire Heart"])],
    )
    fields = dict(army_embed_fields(s))
    # Icons stand close together. A name among them has a dot on each side, or it would read as the
    # name of the icon before it.
    assert fields["Heroes"] == "<:dragon_duke:2> **Dragon Duke** · <:phoenix:3> · Fire Heart"
    s.heroes = [("Dragon Duke", "Phoenix", ["Thrower"])]
    assert army_embed_fields(s)[0][1] == "<:dragon_duke:2> **Dragon Duke** · <:phoenix:3> <:thrower:1>"
    assert fields["Troops (145 space)"].split("\n") == ["<:thrower:1> ` 9x` Thrower", "`  1x` Mystery"]
    assert fields["Clan Castle"] == "<:thrower:1> ` 1x` Thrower"
