"""The /player card as a whole: its buttons, the account menu, and who a click changes."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc
import discord
import pytest
from test_api_outage import maintenance
from test_info import command_interaction

from clashhero.cogs._info_embeds import PLAYER_ACCOUNT_TEMPLATE, player_account_id
from clashhero.cogs.info import (
    Info,
    PlayerAccountSelect,
    PlayerPageButton,
    owns_message,
    player_page_view,
    render_player_page,
    show_player_page,
)
from clashhero.services.collector import ClashNotSignedIn
from clashhero.utils.fmt import clan_link

TAGS = [f"#{c}" for c in ("2PP", "8QQ", "9YY", "LLL", "CCC")]


def card_player(tag="#2PP", **extra):
    fields = dict(
        name="Al_ex", tag=tag, town_hall=18, exp_level=200, trophies=5000, best_trophies=5300,
        war_stars=500, attack_wins=3, defense_wins=1, war_opted_in=True, donations=10, received=2,
        clan=NS(name="Best", tag="#2QQ", badge=None), role=NS(value="admin"),
        _raw_data={"troops": [{"name": "Archer", "level": 5, "maxLevel": 13, "village": "home"}]},
    )  # fmt: skip
    return NS(**{**fields, **extra})


def client(db, players):
    async def get_player(tag):
        return players[tag]

    return NS(coc=NS(get_player=get_player), db=db, collector=None)


async def link_accounts(db, user_id, tags, *, names=True):
    for i, tag in enumerate(tags):
        await db.link_player(tag, user_id)
        if names:
            await db.store_player_row(
                tag, {"name": f"Acc {i}", "town_hall": 10 + i}, "2026-11-30T00:00:00+00:00"
            )


def menu(view):
    return next((c for c in view.children if isinstance(c, PlayerAccountSelect)), None)


async def test_account_menu_lists_the_owners_accounts(db):
    await link_accounts(db, 7, TAGS[:3])
    players = {t: card_player(t) for t in TAGS}
    embeds, view = await render_player_page(client(db, players), None, TAGS[1], "upgrades")
    select = menu(view).item
    assert select.custom_id == "pl:acct:upgrades"
    assert [o.value for o in select.options] == TAGS[:3]
    assert [o.value for o in select.options if o.default] == [TAGS[1]]  # the shown account ticked
    assert select.options[0].label == "Acc 0" and select.options[0].description == f"{TAGS[0]} · TH10"
    assert [len(row["components"]) for row in view.to_components()] == [3, 3, 1]


async def test_account_menu_hidden_when_unlinked_or_alone(db):
    players = {t: card_player(t) for t in TAGS}
    _, view = await render_player_page(client(db, players), None, TAGS[0], "units")
    assert menu(view) is None and len(view.to_components()) == 2  # not linked to anyone
    await link_accounts(db, 7, TAGS[:1])
    _, view = await render_player_page(client(db, players), None, TAGS[0], "units")
    assert menu(view) is None  # a menu with only the shown account would switch nothing


async def test_account_menu_keeps_the_shown_account_past_25(db):
    tags = [f"#{a}{b}Q" for a in "PYLQGRJCUV" for b in "PYL"][:30]
    await link_accounts(db, 7, tags, names=False)
    view = player_page_view("profile", tags[-1], await db.get_links(7))
    options = menu(view).item.options
    assert len(options) == 25 and options[-1].value == tags[-1] and options[-1].default
    assert options[0].label == tags[0]  # no saved name yet: the tag


async def test_history_page(db):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C1', 'Alpha', 'x')")
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES ('#C1', '#2PP', 'join', '2026-11-03T00:00:00+00:00')"
    )
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, activity) VALUES "
        "('2026-11-02', '#2PP', '#C1', 5), ('2026-11-02', '#2PP', '', 1)"
    )
    [e], view = await render_player_page(client(db, {"#2PP": card_player()}), None, "#2PP", "history")
    assert e.description.startswith("🏰 **Clan History**\n🏰 **Now** [Best](")
    assert "**Nov 2 – Nov 30, 2026** [Alpha](" in e.description
    assert "Joined **Alpha** <t:1793664000:d>" in e.description  # linked once, above
    assert e.footer.text == "Clan History · TH18"
    history = [c.item for c in view.children if isinstance(c, PlayerPageButton)][4]
    assert history.label == "Clan History" and history.disabled


async def clan_history(bot, tag="#2PP") -> dict:
    """What /clan history answers."""
    cog = Info(bot)
    interaction, sent = command_interaction(bot.db)
    await cog.clan_history.callback(cog, interaction, tag)
    [answer] = sent
    return answer


async def test_clan_history_is_that_page_of_the_card(db):
    """With the clan now, the seasons, the buttons and the menu of the owner's accounts."""
    await link_accounts(db, 7, TAGS[:2])
    await moved(db, 3)
    bot = client(db, {"#2PP": card_player()})
    answer = await clan_history(bot)
    embeds, view = await render_player_page(bot, None, "#2PP", "history")
    assert [(e.author, e.title, e.description, e.footer) for e in answer["embeds"]] == [
        (e.author, e.title, e.description, e.footer) for e in embeds
    ]
    assert answer["view"].to_components() == view.to_components() and menu(answer["view"])


async def moved(db, times: int) -> datetime:
    """A player who joined and left the same clan, an hour apart each time; when the last one was."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2J8', 'Best Clan', 'x')")
    first = datetime(2026, 11, 1, tzinfo=UTC)
    at = [first + timedelta(hours=i) for i in range(times)]
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES ('#2J8', '#2PP', ?, ?)",
        [("leave" if i % 2 else "join", when.isoformat()) for i, when in enumerate(at)],
    )
    return at[-1]


def no_profile(db, error: Exception, **collector):
    """The bot while the game gives ``error`` instead of a profile."""

    async def get_player(tag):
        raise error

    return NS(coc=NS(get_player=get_player), db=db, collector=NS(**collector) if collector else None)


DELETED = coc.NotFound(NS(status=404, reason="nf"), {"reason": "notFound", "message": ""})


@pytest.mark.parametrize("error", [DELETED, maintenance(), ClashNotSignedIn(), TimeoutError()], ids=repr)
async def test_the_stored_joins_and_leaves_stay_when_the_profile_cant_be_read(db, error):
    """Also of an account that the game has deleted or banned."""
    await db.store_player_row("#2PP", {"name": "Al_ex"}, "x")
    newest = int((await moved(db, 121)).timestamp())
    embed = (await clan_history(no_profile(db, error)))["embed"]
    lines = embed.description.splitlines()
    assert embed.title == "Al\\_ex (#2PP)"
    assert lines[:2] == [
        f"▲ Joined **[Best Clan]({clan_link('#2J8')})** <t:{newest}:d>",
        f"▼ Left **Best Clan** <t:{newest - 3600}:d>",
    ]
    assert len(lines) == 21 and lines[-1] == "-# and 101 earlier ones"


async def test_the_stored_joins_and_leaves_come_with_the_maintenance_notice(db):
    await db.store_player_row("#2PP", {"name": "Al_ex"}, "x")
    bot = no_profile(db, maintenance(), in_maintenance=True, maintenance_since=None)
    embed = (await clan_history(bot))["embed"]
    assert embed.author.name.startswith("🛠️ Clash of Clans API maintenance")
    assert embed.description == "No join/leave events recorded for this player."


async def test_profile_page_has_no_dead_fields(db):
    [e], _ = await render_player_page(client(db, {"#2PP": card_player()}), None, "#2PP", "profile")
    assert e.fields == [] and "**Season Stats**" in e.description and len(e.description) <= 4096


async def test_profile_page_lists_the_names_a_player_had_before(db):
    for day, name in enumerate(("One", "Al_ex", "Two"), 1):
        await db.execute(
            "INSERT INTO player_names VALUES ('#2PP', ?, ?)", (name, f"2026-11-0{day}T00:00:00+00:00")
        )
    [e], _ = await render_player_page(client(db, {"#2PP": card_player()}), None, "#2PP", "profile")
    assert e.description.endswith("**Previous Names** One, Two")


# ------------------------------------------------------------------ persistence


def test_account_menu_custom_id():
    assert player_account_id("rushed") == "pl:acct:rushed"
    template = PlayerAccountSelect.__discord_ui_compiled_template__
    assert template.pattern == PLAYER_ACCOUNT_TEMPLATE
    assert template.fullmatch("pl:acct:history") and not template.fullmatch("pl:acct:army")
    assert not PlayerPageButton.__discord_ui_compiled_template__.fullmatch("pl:acct:units")
    with pytest.raises(ValueError):
        player_account_id("army")


async def test_account_menu_rebuilt_after_restart():
    options = [discord.SelectOption(label="A", value="#2PP"), discord.SelectOption(label="B", value="#8QQ")]
    base = discord.ui.Select(custom_id="pl:acct:units", options=options)
    match = PlayerAccountSelect.__discord_ui_compiled_template__.fullmatch(base.custom_id)
    rebuilt = await PlayerAccountSelect.from_custom_id(None, base, match)
    assert rebuilt.page == "units" and [o.value for o in rebuilt.item.options] == ["#2PP", "#8QQ"]
    view = player_page_view("units", "#2PP", [{"player_tag": t, "name": t, "town_hall": 9} for t in TAGS[:2]])
    assert view.timeout is None and view.is_persistent()


# ------------------------------------------------------------------ who a click changes


class Response:
    def __init__(self):
        self.deferred = None

    async def defer(self, **kwargs):
        self.deferred = kwargs

    def is_done(self):
        return self.deferred is not None


def click(db, players, user_id, *, runner=None, ephemeral=False, values=None):
    sent, edited = [], []

    async def send(**kwargs):
        sent.append(kwargs)

    async def edit(**kwargs):
        edited.append(kwargs)

    message = NS(
        flags=NS(ephemeral=ephemeral),
        interaction_metadata=NS(user=NS(id=runner)) if runner else None,
    )
    interaction = NS(
        client=client(db, players),
        guild_id=None,
        user=NS(id=user_id),
        message=message,
        response=Response(),
        followup=NS(send=send),
        edit_original_response=edit,
        data={"values": values or []},
    )
    return interaction, sent, edited


def test_owns_message():
    def inter(user, runner=None, ephemeral=False, message=True):
        meta = NS(user=NS(id=runner)) if runner else None
        msg = NS(flags=NS(ephemeral=ephemeral), interaction_metadata=meta) if message else None
        return NS(user=NS(id=user), message=msg)

    assert owns_message(inter(1, runner=1))
    assert not owns_message(inter(2, runner=1))  # someone else's public card
    assert owns_message(inter(2, ephemeral=True))  # a private copy: only the clicker sees it
    assert not owns_message(inter(2))  # unknown who ran it: don't change it for everyone


async def test_runner_switches_the_card_in_place(db):
    interaction, sent, edited = click(db, {"#2PP": card_player()}, 1, runner=1)
    await show_player_page(interaction, "#2PP", "units")
    assert interaction.response.deferred == {} and sent == []
    assert edited[0]["embeds"][0].footer.text == "Units · TH18"


async def test_others_get_a_private_copy(db):
    interaction, sent, edited = click(db, {"#2PP": card_player()}, 2, runner=1)
    await show_player_page(interaction, "#2PP", "rushed")
    assert interaction.response.deferred == {"ephemeral": True, "thinking": True}
    assert edited == [] and sent[0]["ephemeral"] is True
    assert sent[0]["embeds"][0].footer.text == "Rushed · TH18"


async def test_picking_an_account_shows_it_on_the_same_page(db):
    await link_accounts(db, 7, TAGS[:2])
    players = {t: card_player(t, name=f"N{i}") for i, t in enumerate(TAGS[:2])}
    interaction, _, edited = click(db, players, 7, runner=7, values=[TAGS[1]])
    select = PlayerAccountSelect("upgrades", [discord.SelectOption(label="x", value=t) for t in TAGS[:2]])
    await select.callback(interaction)
    embed = edited[0]["embeds"][0]
    assert embed.title == f"N1 ({TAGS[1]})" and embed.footer.text == "Upgrades · TH18"
    new_menu = menu(edited[0]["view"]).item
    assert [o.value for o in new_menu.options if o.default] == [TAGS[1]]


async def test_errors_are_reported_privately(db):
    async def broken(tag):
        raise RuntimeError("boom")

    interaction, sent, _ = click(db, {}, 1, runner=1)
    interaction.client.coc.get_player = broken
    interaction.command = None
    await show_player_page(interaction, "#2PP", "units")
    assert sent[-1]["ephemeral"] is True and "Something went wrong" in sent[-1]["embed"].description


async def test_long_history_stays_within_discord_limits(db):
    clans = [f"#{a}{b}Q" for a in "PYLQGRJCUV" for b in "PYL"]
    for i, tag in enumerate(clans):
        await db.execute(
            "INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, f"青竹 Clan_{i} 👑")
        )
    events = [
        (clans[i % 30], "join" if i % 2 else "leave", f"2026-11-{1 + i % 28:02d}T00:00:00+00:00")
        for i in range(60)
    ]
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES (?, '#2PP', ?, ?)",
        events,
    )
    seasons = [(f"2026-{m:02d}-01", c) for m in range(1, 12) for c in clans[:12]]
    await db.executemany(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, activity) VALUES (?, '#2PP', ?, 1)",
        seasons,
    )
    embeds, _ = await render_player_page(client(db, {"#2PP": card_player()}), None, "#2PP", "history")
    assert len(embeds) <= 10 and sum(len(e) for e in embeds) <= 6000
    assert all(len(e.description) <= 4096 for e in embeds)
    text = "\n".join(e.description for e in embeds)
    assert "and 40 earlier ones" in text and "too long" not in text  # nothing is cut off


async def test_profile_keeps_the_country_of_a_player_out_of_its_top_200(db):
    """/player shows the country (flag and name) once seen in its top 200, even after they drop out."""
    from clashhero.repos import ranks

    us = {"id": 32000249, "name": "United States", "countryCode": "US"}
    then = datetime.now(UTC) - timedelta(days=9)
    await ranks.store_country_rankings(db, us, [{"tag": TAGS[0], "rank": 150, "trophies": 5100}], then)
    await ranks.store_country_rankings(db, us, [{"tag": TAGS[1], "rank": 1, "trophies": 6100}], then)
    players = {t: card_player(t) for t in TAGS}
    embeds, _ = await render_player_page(client(db, players), None, TAGS[0], "profile")
    assert embeds[0].description.splitlines()[1].endswith("🇺🇸 United States")
