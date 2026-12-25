"""A typed color: read the same way by /config color, /roster create, /roster edit and /logs clan."""

from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs.logs import Logs
from clashhero.cogs.setup import Setup
from clashhero.utils.fmt import guild_color
from clashhero.utils.resolve import ResolveError, parse_color
from clashhero.utils.style import GOLD


@pytest.mark.parametrize("typed", ["#FF8800", "ff8800", " #ff8800 ", "0xFF8800"])
def test_a_color_code_has_six_digits(typed):
    assert parse_color(typed, "gold") == 0xFF8800


@pytest.mark.parametrize("typed", ["red", "-00001", "+FF880", "1_2_34", "#FF880011", "#F80", "# FF880", "#"])
def test_anything_else_is_refused(typed):
    with pytest.raises(ResolveError) as said:
        parse_color(typed, "the server's color")
    assert str(said.value) == (
        f"`{typed}` isn't a color code. Use one like `#FF8800`, or `none` for the server's color."
    )


@pytest.mark.parametrize("typed", ["none", " None ", "clear", "off", "-", "default", "", None])
def test_words_that_take_a_color_away(typed):
    assert parse_color(typed, "gold") is None


async def set_color(db, typed) -> discord.Embed:
    """/config color's answer."""
    sent = []

    async def send_message(*, embed, ephemeral):
        sent.append(embed)

    cog = Setup(NS(db=db))
    await cog.config_color.callback(cog, NS(guild_id=1, response=NS(send_message=send_message)), typed)
    return sent[0]


async def test_black_is_used_like_any_other_color(db):
    answer = await set_color(db, "#000000")
    assert answer.description == "✅ Embed color set to `#000000`." and answer.color.value == 0
    assert (await guild_color(NS(db=db), 1)).value == 0


@pytest.mark.parametrize("before", ["#123456", None])
async def test_default_brings_the_gold_back(db, before):
    if before:
        await set_color(db, before)
    answer = await set_color(db, "default")
    assert answer.description == "✅ Embed color is back to ClashHero's gold." and answer.color == GOLD
    assert await guild_color(NS(db=db), 1) == GOLD
    assert (await db.get_guild_settings(1))["embed_color"] is None


async def test_the_answer_to_a_wrong_color_names_the_way_back(db):
    with pytest.raises(ResolveError, match="or `none` for ClashHero's gold"):
        await set_color(db, "gold")


async def test_a_log_takes_no_color_that_would_come_out_as_another(db):
    """#FF880011 used to lose its first two digits: the log was #880011."""
    await db.add_guild_clan(1, "#2PP")
    cog, here = Logs(NS(db=db)), NS(id=5, mention="#war")
    asked = NS(client=cog.bot, guild_id=1, guild=None, user=NS(id=7), channel_id=5, channel=here)
    with pytest.raises(ResolveError, match="`#FF880011` isn't a color code"):
        await cog.logs_clan.callback(cog, asked, "#2PP", NS(name="War", value="war"), color="#FF880011")
    assert not await db.get_clan_logs(1)
