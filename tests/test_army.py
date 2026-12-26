from types import SimpleNamespace as NS
from urllib.parse import quote

import coc
import pytest
from discord import app_commands

from clashhero.cogs._info_embeds import army_link, army_param, summarize_army
from clashhero.cogs.army import Army, army_embed_fields

LINK = "https://link.clashofclans.com/en?action=CopyArmy&army="
CODE = "u4x58-6x7s2x5"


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


@pytest.mark.parametrize(
    "typed",
    [
        f"{LINK}{CODE} try this in the next war",
        f"({LINK}{CODE})",
        f"<{LINK}{CODE}>",
        f"**{LINK}{CODE}**",
        f"_{LINK}{CODE}_",
        f'"{LINK}{CODE}"',
        f"{LINK}{CODE}%20hello",
        f"{LINK}{CODE}\ngood luck!",
        f"Our army 2: {LINK}{CODE}&utm_source=x",
        quote(LINK + CODE, safe=""),
        f"{CODE} is my army",
        f" {CODE}\n",
        # Words that could be taken for more of the code, or for the start of it.
        f"{LINK}{CODE} 5 stars",
        f"{LINK}{CODE} 3x3 wars",
        f"{LINK}{CODE} 2026-12-25",
        f"{LINK}{CODE} v2b1",
        f"{LINK}{CODE} - 5 stars",
        f"My army= {LINK}{CODE}",
        f"army={LINK}{CODE}",
        f"army=th17 {LINK}{CODE}",
        f"{LINK} {CODE}",
    ],
)
def test_only_the_code_is_taken_from_what_was_pasted(typed):
    """What stood behind it went into the button too, and "Copy army in game" led nowhere."""
    assert army_param(typed) == CODE


@pytest.mark.parametrize("blank", [" ", "\n", "\u200b"], ids=["blank", "line", "invisible"])
@pytest.mark.parametrize(
    "broken",
    [
        "u4x58-|6x7s2x5",  # behind a sign or a letter, where no code ends
        "u4x58-6x7s|2x5",
        "h0p8e14_|8",
        "u4x58|-6x7s2x5",  # before more of the code
        "u4x58-6x7|s2x5",
        "u4x5|8-6x7s2x5",
        "h0p8e14_8|-1p7e4_32|-6m1p9",
        "h0|p8e14_8|-1e4_32",
    ],
)
def test_a_code_with_a_blank_in_it_opens_whole(broken, blank):
    """As in a link that was broken into two lines: only half the army opened, without a word."""
    typed = broken.replace("|", blank)
    assert army_param(LINK + typed) == army_param(typed) == broken.replace("|", "")


@pytest.mark.parametrize(
    "typed", ["", "army", "hello world 5", "a 5 star army", "https://example.com/5", LINK, f"{LINK}(u1x0)"]
)
def test_without_a_code_it_doesnt_look_like_an_army_link(typed):
    with pytest.raises(ValueError, match="doesn't look like an army link"):
        army_param(typed)


@pytest.mark.parametrize(
    ("name", "title"),
    [
        (None, "Army"),
        ("**Boom** _x_", r"\*\*Boom\*\* \_x\_"),
        # Neither of the two becomes a link that hides where it leads.
        ("[a](https://x.y) and [b](https://x.y)", r"[a]\(https://x.y) and [b]\(https://x.y)"),
    ],
)
async def test_the_name_is_shown_as_it_was_typed(name, title):
    embed, _ = await shown(LINK + CODE, name)
    assert embed.title == title


async def test_a_link_with_only_clan_castle_spells_opens():
    embed, url = await shown(LINK + "d2x0")
    assert [(f.name, f.value) for f in embed.fields] == [("Clan Castle", "`  2x` Lightning Spell")]
    assert url == army_link("d2x0")


async def test_a_link_without_any_unit_is_refused():
    with pytest.raises(app_commands.AppCommandError, match="empty or unrecognized"):
        await shown(LINK + "x5")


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


async def test_units_the_bot_doesnt_know_yet_are_called_new():
    """A game update brings them before a newer ClashHero does."""
    embed, _ = await shown(LINK + "h99p98e97_96-0p8e14_96i1x998d1x997u5x999-10x0s1x999-2x2")
    fields = {f.name: f.value for f in embed.fields}
    assert fields == {
        "Heroes": "**New hero** · New pet · New equipment · New equipment\n"
        "**Barbarian King** · Diggy · Spiky Ball · New equipment",
        # How much room a new unit takes isn't known, so no sum is given.
        "Troops": "`  5x` New troop\n` 10x` Barbarian",
        "Spells": "`  1x` New spell\n`  2x` Rage",
        "Clan Castle": "`  1x` New troop\n`  1x` New spell",
    }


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
