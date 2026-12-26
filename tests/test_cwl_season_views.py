"""CWL season pages: the API's dated season, the season picker, the ``user`` option, the stat
menu, clan menu and 🔄 under /cwl stars and /cwl attacks, and our rounds and 🔄 on /cwl stats."""

import asyncio
import io
import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import coc as coc_lib
import discord
import pytest
from coc.iterators import LeagueWarIterator
from test_cwl import GROUP, A, B, C, D, FakeCoc, add_cwl_season, coc_war, fake_interaction, run_stats, war
from test_war_buttons import NOT_LOADED, LeagueCoc, click, code_blocks

import clashhero.cogs.cwl as cwl_mod
from clashhero.cogs import _war_views as V
from clashhero.cogs._base import error_message, refresh_button
from clashhero.cogs._war_embeds import (
    SMALL_PHONE_WIDTH,
    cwl_round_results,
    cwl_stat_page,
    standings_description,
)
from clashhero.cogs.cwl import CWL, _season, season_title
from clashhero.repos import war as war_repo
from clashhero.repos.war import CWLMemberStats as M
from clashhero.services import cards
from clashhero.utils import seasons
from clashhero.utils.fmt import display_width
from clashhero.utils.resolve import ResolveError, resolve_clan_for
from clashhero.utils.seasons import cwl_season_key

# ------------------------------------------------------------------ the API's dated season


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("2026-12", "2026-12"),
        ("2026-12-03", "2026-12"),  # the league group's season since December 2026
        ("December 2026", "2026-12"),
        ("dec 2026", "2026-12"),
        (" 2026-11 ", "2026-11"),
        ("2026-13", None),
        ("soon", None),
        ("", None),
        (None, None),
    ],
)
def test_cwl_season_key(raw, key):
    assert cwl_season_key(raw) == key


def test_a_dated_season_still_reads_as_the_month():
    assert season_title("2026-12-03") == "December 2026"
    assert V.season_id("2026-12-03") == "2612"
    assert V.season_from_id(V.season_id("2026-12-03")) == "2026-12"


def test_season_option_takes_a_month_name():
    assert _season("November 2026") == "2026-11"
    assert _season("2026-11") == "2026-11"
    with pytest.raises(ResolveError, match="`2026-11` or `November 2026`"):
        _season("last month")


async def test_round_buttons_know_the_season_when_the_api_dates_it(db, monkeypatch):
    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    coc = LeagueCoc()
    coc.group.season = "2026-12-03"
    cog = CWL(NS(db=db, coc=coc))
    _, view = await cog.render_page(1, "#2QQ", "overview")
    assert view.children[0].item.custom_id == "cv:overview:2QQ:2612:2"  # not 0000
    await cog.render_page(1, "#2QQ", "overview", season="2026-12")  # same season: no complaint
    with pytest.raises(ResolveError, match="November 2026 CWL season, which is over"):
        await cog.render_page(1, "#2QQ", "overview", season="2026-11")
    assert cog._cache_season == "2026-12"  # remembered wars are kept by month, not by the API's date


# ------------------------------------------------------------------ the season picker


async def test_recorded_seasons_newest_first(db):
    await add_cwl_season(db)  # November 2026 for clan A
    await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, war_type, cwl_season, state, team_size, "
        "attacks_per_member, preparation_start) "
        "VALUES ('#2YY', '#2LL', 'cwl', '2026-10', 'warEnded', 1, 1, 'x')"
    )
    assert await war_repo.cwl_seasons(db, [A]) == ["2026-11"]
    assert await war_repo.cwl_seasons(db) == ["2026-11", "2026-10"]


async def test_a_round_in_preparation_isnt_a_recorded_season(db):
    await add_cwl_season(db)
    await add_round(db, "2026-12", "preparation")
    assert await war_repo.cwl_seasons(db, [A]) == ["2026-11"]


def season_interaction(db, clan=None, **namespace):
    interaction = fake_interaction(db)
    interaction.namespace = NS(clan=clan, **namespace)
    return interaction


async def test_season_picker_offers_this_season_and_recorded_ones(db, monkeypatch):
    monkeypatch.setattr(cwl_mod, "cwl_season_id", lambda: "2026-12")
    await add_cwl_season(db)
    choices = await cwl_mod.cwl_season_autocomplete(season_interaction(db), "")
    assert [(c.name, c.value) for c in choices] == [
        ("December 2026", "2026-12"),
        ("November 2026", "2026-11"),
    ]
    typed = await cwl_mod.cwl_season_autocomplete(season_interaction(db), "nov")
    assert [c.value for c in typed] == ["2026-11"]
    by_id = await cwl_mod.cwl_season_autocomplete(season_interaction(db), "2026-11")
    assert [c.value for c in by_id] == ["2026-11"]


async def test_season_picker_follows_the_clan_picked(db, monkeypatch):
    monkeypatch.setattr(cwl_mod, "cwl_season_id", lambda: "2026-12")
    await add_cwl_season(db)
    await db.add_guild_clan(1, "#2YY")
    choices = await cwl_mod.cwl_season_autocomplete(season_interaction(db, clan="#2YY"), "")
    assert [c.value for c in choices] == ["2026-12"]  # nothing recorded for that clan yet


async def test_season_typed_as_a_month_name_works_in_the_command(db):
    await add_cwl_season(db)
    interaction = fake_interaction(db)
    await CWL.stars_.callback(CWL(interaction.client), interaction, A, season="November 2026")
    assert interaction.response.sent[0]["embed"].title == "CWL stars · November 2026"


# ------------------------------------------------------------------ the season shown when none is picked


def at(monkeypatch, *when):
    """Move the clock the CWL pages read."""
    now = datetime(*when, tzinfo=UTC)
    for module in (seasons, cwl_mod, V):
        monkeypatch.setattr(module, "utcnow", lambda: now)


async def add_round(db, season, state, round_no=1, *, of=7):
    """A stored CWL round of clan A with Pat in the lineup. Round 1's preparation starts on the 1st.
    ``of``: how many rounds that CWL has, None when the bot doesn't know."""
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, cwl_round, "
        "cwl_round_count, state, team_size, attacks_per_member, preparation_start, end_time) "
        "VALUES (?, ?, 'Opp', 'cwl', ?, ?, ?, ?, 1, 1, ?, ?)",
        (A, B, season, round_no, of, state, *(f"{season}-0{round_no + d}T00:00:00+00:00" for d in (0, 2))),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, '#2PQ', 'Pat', 17, 1, 0)",
        (war_id,),
    )


async def pages_without_a_season(db):
    """/cwl stars and /cwl attacks without the season option: (title, first line, 🔄's id) each."""
    interaction = fake_interaction(db)
    cog = CWL(interaction.client)
    await CWL.stars_.callback(cog, interaction, A)
    await CWL.attacks.callback(cog, interaction, A)
    return [
        (m["embed"].title, m["embed"].description.split("\n")[0], ids(m["view"])[0])
        for m in interaction.response.sent
    ]


async def test_without_a_season_the_last_cwl_shows_until_a_round_is_fought(db, monkeypatch):
    await add_cwl_season(db)  # November 2026 for clan A
    at(monkeypatch, 2026, 12, 1, 0, 1)
    line = "⏱️ No round of December 2026 has been played yet."
    november = [
        ("CWL stars · November 2026", line, "cs:r:stars:2PP:2611"),
        ("CWL attacks · November 2026", line, "cs:r:attacks:2PP:2611"),
    ]
    assert await pages_without_a_season(db) == november
    await add_round(db, "2026-12", "preparation")  # nobody can attack yet
    assert await pages_without_a_season(db) == november


async def test_without_a_season_this_month_shows_from_round_ones_battle_day(db, monkeypatch):
    await add_cwl_season(db)
    at(monkeypatch, 2026, 12, 4, 9)
    await add_round(db, "2026-12", "inWar")
    stars, attacks = await pages_without_a_season(db)
    assert stars == (
        "CWL stars · December 2026",
        "★ **0** stars · ★★★ **0** triples · **0%** destruction",
        "cs:r:stars:2PP:2612",
    )
    assert attacks[:2] == ("CWL attacks · December 2026", "⚔️ **0**/1 attacks used")


async def test_a_month_the_clan_skipped_isnt_called_yet_to_come(db, monkeypatch):
    await add_cwl_season(db)
    at(monkeypatch, 2026, 12, 20)
    stars, _ = await pages_without_a_season(db)
    assert stars[:2] == ("CWL stars · November 2026", "⏱️ No round of December 2026 is recorded.")


NOTHING = "No CWL data recorded for this season."
NOTHING_YET = "No round of December 2026 is recorded yet."  # while it can still be played


async def added_on(db, day):
    """Clan A was linked at noon on this day."""
    await db.add_guild_clan(1, A)
    await db.execute("UPDATE guild_clans SET added_at = ?", (f"{day} 12:00:00",))


async def test_a_clan_without_any_cwl_still_gets_this_month(db, monkeypatch):
    await added_on(db, "2026-12-01")
    at(monkeypatch, 2026, 12, 2)
    assert await pages_without_a_season(db) == [
        ("CWL stars · December 2026", NOTHING_YET, "cs:r:stars:2PP:2612"),
        ("CWL attacks · December 2026", NOTHING_YET, "cs:r:attacks:2PP:2612"),
    ]


@pytest.mark.parametrize("day", ["2026-11-20", "2026-12-05"])  # before December's CWL, and during it
async def test_a_clan_the_bot_knew_during_cwl_has_nothing_recorded(db, monkeypatch, day):
    await added_on(db, day)
    at(monkeypatch, 2026, 12, 24)
    assert [line for _, line, _ in await pages_without_a_season(db)] == [NOTHING, NOTHING]


async def test_a_clan_added_after_cwl_says_so(db, monkeypatch):
    await added_on(db, "2026-12-22")
    at(monkeypatch, 2026, 12, 24)
    noon = int(datetime(2026, 12, 22, 12, tzinfo=UTC).timestamp())
    text = f"ClashHero started tracking this clan on <t:{noon}:D>, after this CWL."
    assert [line for _, line, _ in await pages_without_a_season(db)] == [text, text]
    at(monkeypatch, 2027, 1, 2)  # the page is about January now, which is only beginning
    january = "No round of January 2027 is recorded yet."
    assert [line for _, line, _ in await pages_without_a_season(db)] == [january, january]


async def test_a_clan_added_again_after_cwl_was_known_during_it(db, monkeypatch):
    await added_on(db, "2026-12-22")
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES (?, '#2PQ', 'join', '2026-12-04T10:00:00+00:00')",
        (A,),
    )
    at(monkeypatch, 2026, 12, 24)
    assert [line for _, line, _ in await pages_without_a_season(db)] == [NOTHING, NOTHING]


async def test_a_picked_season_is_never_replaced(db, monkeypatch):
    await add_cwl_season(db)
    await added_on(db, "2026-10-01")
    await add_round(db, "2026-10", "warEnded")
    at(monkeypatch, 2026, 12, 2)
    interaction = fake_interaction(db)
    cog = CWL(interaction.client)
    await CWL.stars_.callback(cog, interaction, A, season="December 2026")
    await CWL.stars_.callback(cog, interaction, A, season="October 2026")
    empty, october = (m["embed"] for m in interaction.response.sent)
    assert empty.title == "CWL stars · December 2026"
    assert empty.description == NOTHING_YET
    assert october.title == "CWL stars · October 2026"
    assert "No round of" not in october.description


async def test_a_picked_season_isnt_explained(db, monkeypatch):
    """Somebody who asks for the last CWL knows that it isn't this month's."""
    await add_cwl_season(db)
    at(monkeypatch, 2026, 12, 2)
    interaction = fake_interaction(db)
    cog = CWL(interaction.client)
    await CWL.stars_.callback(cog, interaction, A, season="November 2026")
    await CWL.attacks.callback(cog, interaction, A, season="November 2026")
    stars, attacks = (m["embed"] for m in interaction.response.sent)
    assert (stars.title, attacks.title) == ("CWL stars · November 2026", "CWL attacks · November 2026")
    assert "No round of" not in stars.description + attacks.description


async def test_missed_this_season_opens_the_last_cwl_with_battles(db, monkeypatch):
    await add_cwl_season(db)
    at(monkeypatch, 2026, 12, 2)
    cog = CWL(fake_interaction(db).client)
    interaction, _, sent = clicker(cog)
    await V.SeasonMissedButton(A, cwl=True).callback(interaction)
    assert sent[0]["embed"].title == "CWL attacks · November 2026"
    assert "▼ **1** missed" in sent[0]["embed"].description


# ------------------------------------------------------------------ rounds fought without the bot


@pytest.mark.parametrize(
    ("stored", "of", "line"),
    [
        ((4, 5, 6, 7), 7, "Only rounds 4–7 of 7 recorded"),  # the clan was added in round 4
        ((1, 2, 3, 5, 6, 7), 7, "Only rounds 1–3 and 5–7 of 7 recorded"),  # the bot was away for one
        ((1, 3, 5, 6), 7, "Only rounds 1, 3 and 5–6 of 7 recorded"),
        ((7,), 7, "Only round 7 of 7 recorded"),
        ((1, 2, 3, 4, 5, 6, 7), 7, None),
        ((1, 2, 3, 4, 5), 5, None),  # a group of six clans
        ((1, 2, 3, 4), 5, "Only rounds 1–4 of 5 recorded"),
        # Stored before the bot noted how many rounds a CWL has: only a gap is sure to be one.
        ((1, 2, 3, 4, 5), None, None),
        ((4, 5, 6, 7), None, "Only rounds 4–7 of 7 recorded"),
    ],
)
@pytest.mark.parametrize("stat", ["stars", "triples", "destruction", "defense", "attacks"])
async def test_season_pages_name_the_recorded_rounds(db, monkeypatch, stat, stored, of, line):
    await db.add_guild_clan(1, A)
    at(monkeypatch, 2026, 12, 20)
    for n in stored:
        await add_round(db, "2026-12", "warEnded", n, of=of)
    e, _ = await CWL(fake_interaction(db).client).render_season_page(1, A, stat, None)
    before_table = e.description.split("\n```")[0].split("\n")
    assert before_table[1:] == ([f"⚠️ {line}"] if line else [])  # under the totals it belongs to


async def test_the_rounds_still_to_come_arent_missing(db, monkeypatch):
    await db.add_guild_clan(1, A)
    cog = CWL(fake_interaction(db).client)
    at(monkeypatch, 2026, 12, 4, 9)  # round 3's battle day
    for n, state in ((2, "warEnded"), (3, "inWar")):
        await add_round(db, "2026-12", state, n)
    e, _ = await cog.render_season_page(1, A, "stars", None)
    assert "⚠️ Only rounds 2–3 of 3 recorded" in e.description
    await add_round(db, "2026-12", "warEnded", 1)
    e, _ = await cog.render_season_page(1, A, "stars", None)
    assert "recorded" not in e.description
    # The minutes after a battle day, before the bot has seen the next one begin.
    await db.execute("UPDATE wars SET state = 'warEnded'")
    at(monkeypatch, 2026, 12, 5, 0, 1)
    e, _ = await cog.render_season_page(1, A, "stars", None)
    assert "recorded" not in e.description


@pytest.mark.parametrize(
    ("day", "hour", "of", "line"),
    [
        (4, 6, 7, "Only rounds 1–2 of 3 recorded"),  # round 3 is on
        (5, 6, 7, "Only rounds 1–2 of 4 recorded"),  # and over by now
        (20, 0, 7, "Only rounds 1–2 of 7 recorded"),
        (4, 6, 2, None),  # there's no round 3
        (4, 6, None, None),  # the bot doesn't know whether there is
    ],
)
async def test_a_round_the_bot_couldnt_read_is_missing(db, monkeypatch, day, hour, of, line):
    """Round 2 ended on the 4th at midnight. All the bot has of the next one is its lineup, if anything."""
    await db.add_guild_clan(1, A)
    for n in (1, 2):
        await add_round(db, "2026-12", "warEnded", n, of=of)
    at(monkeypatch, 2026, 12, day, hour)
    cog = CWL(fake_interaction(db).client)
    pages = [await cog.render_season_page(1, A, "attacks", None)]
    if of == 7:
        await add_round(db, "2026-12", "preparation", 3)
        pages.append(await cog.render_season_page(1, A, "attacks", None))
    for e, _ in pages:
        assert e.description.split("\n```")[0].split("\n")[1:] == ([f"⚠️ {line}"] if line else [])


async def test_the_attacks_page_says_both_which_rounds_it_has_and_who_is_left(db, monkeypatch):
    await db.add_guild_clan(1, A)
    at(monkeypatch, 2026, 12, 4, 9)
    await add_round(db, "2026-12", "inWar", 3)
    await db.execute("UPDATE wars SET end_time = '2099-12-05T00:00:00+00:00'")  # it's still on
    e, _ = await CWL(fake_interaction(db).client).render_season_page(1, A, "attacks", None)
    totals, rounds, left = e.description.split("\n```")[0].split("\n")
    assert totals == "⚔️ **0**/1 attacks used"
    assert rounds == "⚠️ Only round 3 of 3 recorded"
    assert left.startswith("⏱️ **Round 3** ends") and left.endswith("still to attack: **1.** Pat")


async def test_history_names_the_recorded_rounds_of_each_season_and_clan(db, monkeypatch):
    """Pat sat round 3 of December out, which the bot has seen, so only November is incomplete."""
    await db.add_guild_clan(1, A)
    at(monkeypatch, 2026, 12, 20)
    for n in (4, 5, 6, 7):
        await add_round(db, "2026-11", "warEnded", n)
    for n in range(1, 8):
        await add_round(db, "2026-12", "warEnded", n)
    await db.execute(
        "DELETE FROM war_members WHERE war_id = "
        "(SELECT id FROM wars WHERE cwl_season = '2026-12' AND cwl_round = 3)"
    )
    interaction = fake_interaction(db)
    await CWL.history.callback(CWL(interaction.client), interaction, "#2PQ")
    [msg] = interaction.response.sent
    december, november = msg["embeds"][0].description.split("🏆 **Nov 2026**")
    assert "of 7 recorded" not in december
    assert november.split("\n")[-1] == "⚠️ Only rounds 4–7 of 7 recorded"


# ------------------------------------------------------------------ the user option


async def link(db, user_id, tag, clan_tag, *, default=False):
    await db.store_player_row(tag, {"name": f"P{tag}", "clan_tag": clan_tag}, "x")
    await db.link_player(tag, user_id)
    if default:
        await db.execute(
            "UPDATE player_links SET is_default = (player_tag = ?) WHERE discord_user_id = ?", (tag, user_id)
        )


USER = NS(id=5, mention="<@5>", display_name="Bo")


async def test_user_option_picks_the_clan_their_account_is_in(db):
    await db.add_guild_clan(1, A)
    await link(db, 5, "#2PQ", "#2ZZ", default=True)  # main account in a clan this server doesn't have
    await link(db, 5, "#2PR", A)
    interaction = fake_interaction(db)
    assert await resolve_clan_for(interaction, None, USER) == A  # this server's clan wins
    assert await resolve_clan_for(interaction, None, USER, must_be_tracked=False) == A


async def test_user_option_falls_back_to_their_main_accounts_clan_for_live_views(db):
    await link(db, 5, "#2PQ", "#2ZZ")
    interaction = fake_interaction(db)
    assert await resolve_clan_for(interaction, None, USER, must_be_tracked=False) == "#2ZZ"
    with pytest.raises(
        ResolveError, match="None of <@5>'s linked accounts are in a clan linked to this server"
    ):
        await resolve_clan_for(interaction, None, USER)


async def test_user_option_asks_the_game_when_the_clan_is_unknown(db):
    await db.link_player("#2PQ", 5)
    interaction = fake_interaction(db)

    async def get_player(tag):
        return NS(tag=tag, clan=NS(tag="#2ZZ"))

    interaction.client.coc.get_player = get_player
    assert await resolve_clan_for(interaction, None, USER, must_be_tracked=False) == "#2ZZ"


async def test_user_option_gives_up_on_a_slow_game_lookup(db, monkeypatch):
    import asyncio

    import clashhero.utils.resolve as resolve_mod

    monkeypatch.setattr(resolve_mod, "PLAYER_CLAN_TIMEOUT", 0.01)
    await db.link_player("#2PQ", 5)
    interaction = fake_interaction(db)

    async def slow(tag):
        await asyncio.sleep(1)

    interaction.client.coc.get_player = slow
    with pytest.raises(ResolveError, match="<@5>'s linked accounts aren't in a clan"):
        await resolve_clan_for(interaction, None, USER, must_be_tracked=False)


async def test_user_option_errors(db):
    interaction = fake_interaction(db)
    with pytest.raises(ResolveError, match="<@5> has no linked accounts"):
        await resolve_clan_for(interaction, None, USER)
    await link(db, 5, "#2PQ", None)

    async def clanless(tag):
        return NS(tag=tag, clan=None)

    interaction.client.coc.get_player = clanless
    with pytest.raises(ResolveError, match="<@5>'s linked accounts aren't in a clan"):
        await resolve_clan_for(interaction, None, USER, must_be_tracked=False)
    with pytest.raises(ResolveError, match="Pick a clan or a user, not both"):
        await resolve_clan_for(interaction, A, USER)
    assert await resolve_clan_for(interaction, A, None, must_be_tracked=False) == A


async def test_every_cwl_command_with_a_clan_takes_a_user():
    for command in CWL.cwl.commands:
        names = [p.name for p in command.parameters]
        if "clan" in names:
            assert names[: names.index("clan") + 2][-1] == "user", command.name


# ------------------------------------------------------------------ the stat pages

ROWS = [  # in the repo's order: stars, then destruction
    M(
        "#2A",
        "Ann",
        17,
        rounds=3,
        attacks=3,
        stars=8,
        destruction=290.0,
        triples=2,
        defenses=3,
        stars_allowed=6,
    ),
    M(
        "#2B",
        "Bea",
        17,
        rounds=3,
        attacks=2,
        stars=6,
        destruction=200.0,
        triples=2,
        missed=1,
        defenses=1,
        stars_allowed=1,
    ),  # fmt: skip
    M("#2C", "Cy", 16, rounds=2, attacks=1, stars=1, destruction=99.0, missed=1),
    M("#2D", "Di", 16, rounds=1, missed=1, defenses=2, stars_allowed=2),
]


def table(description):
    return code_blocks(description)[0]


def names(description):
    return [line.split()[-1] for line in table(description)[1:]]


def test_stars_page_keeps_the_season_table():
    description, footer = cwl_stat_page(ROWS, "stars")
    assert description.startswith("★ **15** stars · ★★★ **4** triples · **589%** destruction\n```")
    assert table(description)[0] == "# ★ DEST HIT TH NAME"
    assert names(description) == ["Ann", "Bea", "Cy", "Di"]
    assert "HIT = attacks / rounds in the lineup" in footer


def test_triples_page_ranks_by_triples_then_rate():
    description, footer = cwl_stat_page(ROWS, "triples")
    rows = table(description)
    assert rows[0].split() == ["#", "3★", "RATE", "HIT", "TH", "NAME"]
    assert [r.split() for r in rows[1:]] == [
        ["1", "2", "100%", "2/3", "17", "Bea"],
        ["2", "2", "67%", "3/3", "17", "Ann"],
        ["3", "0", "0%", "1/2", "16", "Cy"],
        ["4", "0", "—", "0/1", "16", "Di"],  # no attack: last
    ]
    assert "RATE = triples per attack" in footer


def test_destruction_page_ranks_by_average():
    description, footer = cwl_stat_page(ROWS, "destruction")
    assert description.startswith("⚔️ **6** attacks · **589%** destruction · **98.2%** on average\n")
    assert table(description)[0].split() == ["#", "AVG%", "DEST", "HIT", "TH", "NAME"]
    assert [r.split()[1] for r in table(description)[1:]] == ["100", "99.0", "96.7", "—"]
    assert names(description) == ["Bea", "Cy", "Ann", "Di"]
    assert footer.startswith("AVG% = average destruction per attack")


@pytest.mark.parametrize(("attacks", "destruction"), [(7, 699.0), (25, 2499.0)])
def test_destruction_page_doesnt_round_an_average_up_to_100(attacks, destruction):
    """99.86 and 99.96."""
    almost = M("#2A", "Ann", 17, rounds=25, attacks=attacks, stars=20, destruction=destruction, triples=6)
    description, _ = cwl_stat_page([almost], "destruction")
    assert "**99.9%** on average" in description
    assert table(description)[1].split()[1] == "99.9"


def test_defense_page_ranks_fewest_stars_against_first():
    description, footer = cwl_stat_page(ROWS, "defense")
    assert description.startswith("🛡️ **6** defenses · ★ **9** stars against · **1.50** per defense\n")
    rows = table(description)
    assert rows[0].split() == ["#", "DEF", "★", "AVG", "TH", "NAME"]
    assert [r.split()[1:] for r in rows[1:]] == [
        ["2", "2", "1.00", "16", "Di"],  # same average as Bea, attacked more often
        ["1", "1", "1.00", "17", "Bea"],
        ["3", "6", "2.00", "17", "Ann"],
        ["0", "0", "—", "16", "Cy"],  # never attacked: last
    ]
    assert footer == "DEF = times attacked · ★ = stars those attacks scored · AVG = stars per defense"


def test_attacks_page_has_who_missed_first():
    """Most missed, then most stars. No numbers in front: 1 to 4 would read like the best four."""
    rows = [*ROWS, M("#2E", "Eve", 15, rounds=3, attacks=1, stars=3, destruction=100.0, missed=2)]
    description, footer = cwl_stat_page(rows, "attacks")
    assert description.startswith("⚔️ **7**/12 attacks used · ▼ **5** missed\n```")
    assert table(description) == [
        "HIT  MISS  ★  TH  NAME",
        "1/3     2  3  15  Eve",
        "2/3     1  6  17  Bea",
        "1/2     1  1  16  Cy",
        "0/1     1  0  16  Di",
        "3/3        8  17  Ann",
    ]
    assert footer == "HIT = attacks / rounds in the lineup · MISS = rounds without an attack"


def test_attacks_page_without_a_missed_attack():
    description, footer = cwl_stat_page(ROWS[:1], "attacks")
    assert description.split("\n")[:3] == ["⚔️ **3**/3 attacks used", "▲ Nobody missed an attack.", "```"]
    assert table(description) == ["HIT  ★  TH  NAME", "3/3  8  17  Ann"]
    assert footer == "HIT = attacks / rounds in the lineup"
    # A round whose attacks the bot didn't all see, and rounds it knows nothing about.
    bo = M("#2F", "Bo", 17, rounds=3, attacks=2, stars=4, destruction=150.0)
    assert "missed" not in cwl_stat_page([bo], "attacks")[0]
    assert "missed" not in cwl_stat_page(ROWS[:1], "attacks", note="⚠️ Only rounds 1–3 of 7 recorded")[0]


@pytest.mark.parametrize("missed", [0, 1])
@pytest.mark.parametrize("stat", V.STAT_PAGES)
def test_no_name_is_torn_off_its_numbers_on_a_phone(stat, missed):
    """The longest names the game allows, thirty players, seven rounds."""
    n = 7 - missed
    rows = [
        M(f"#{i}", f"{i:02}{'W' * 13}", 19, rounds=7, attacks=n, missed=missed, stars=n * 3,
          destruction=n * 100 - 1, triples=n, defenses=12, stars_allowed=36)
        for i in range(30)
    ]  # fmt: skip
    head, *lines = table(cwl_stat_page(rows, stat)[0])
    assert max(map(display_width, [head, *lines])) <= SMALL_PHONE_WIDTH
    shown = "WWWWWWWWWW…" if stat == "destruction" else "WWWWWWWWWWWWW"  # its numbers are the longest
    assert [line.split()[-1] for line in lines] == [f"{i:02}{shown}" for i in range(30)]


# ------------------------------------------------------------------ the menus and 🔄


def ids(view):
    return [c.custom_id for c in view.children]


CLANS = [(A, "Heroes"), ("#2YY", "Other")]


def labels(view):
    """What the buttons say; 🔄 has only its emoji."""
    items = [c.item for c in view.children]
    return [i.label or str(i.emoji) for i in items if isinstance(i, discord.ui.Button)]


def test_stat_view_has_refresh_the_standings_the_stat_menu_and_the_clan_menu():
    view = V.cwl_stat_view("triples", A, "2026-11", V.clan_options(CLANS, A))
    assert ids(view) == [
        "cs:r:triples:2PP:2611",
        "cs:r:stats:2PP:2611",
        "cs:stat:2PP:2611",
        "cs:clan:triples:2611",
    ]
    assert labels(view) == ["🔄", "Standings"]
    _, _, stats, clans = (c.item for c in view.children)
    assert [(o.label, o.value, o.default) for o in stats.options] == [
        ("Stars", "stars", False),
        ("Triples", "triples", True),
        ("Destruction", "destruction", False),
        ("Defense", "defense", False),
        ("Attacks", "attacks", False),
    ]
    assert [(o.value, o.default) for o in clans.options] == [(A, True), ("#2YY", False)]


def test_the_stat_menu_picks_a_page():
    view = V.cwl_stat_view("attacks", A, "2026-11", [])
    assert view.children[-1].item.placeholder == "Pick a stat"  # the attacks page isn't a ranking


def test_the_standings_lead_to_our_round_the_players_and_the_town_halls():
    view = V.cwl_standings_view(A, "2026-11", V.clan_options(CLANS, A), 4)
    assert ids(view) == [
        "cs:r:stats:2PP:2611",
        "cv:overview:2PP:2611:4",
        "cs:r:stars:2PP:2611",
        "cm:group:2PP:2611",
        "cs:clan:stats:2611",
    ]
    assert labels(view) == ["🔄", "Round 4", "Players' stars", "Town Halls"]
    foreign = V.cwl_standings_view("#2CC", "2026-11", V.clan_options(CLANS, "#2CC"), 4)
    assert labels(foreign) == ["🔄", "Round 4", "Town Halls"]  # the bot has no numbers of its players
    recorded = V.cwl_standings_view(A, "2026-11", V.clan_options(CLANS, A), 7, recorded=True)
    assert labels(recorded) == ["Round 7", "Players' stars"]
    assert labels(V.cwl_standings_view(A, "2026-11", [], None)) == ["🔄", "Town Halls"]  # no war loaded


def test_the_shown_clan_stays_in_a_full_clan_menu():
    clans = [(f"#2{'P' * n}", f"C{n}") for n in range(1, 31)]
    options = V.clan_options(clans, "#2" + "P" * 28)
    assert len(options) == 25
    assert [o.label for o in options if o.default] == ["C28"]
    assert [o.label for o in options[:24]] == [f"C{n}" for n in range(1, 25)]


def test_one_clan_servers_get_no_clan_menu():
    only = V.clan_options(CLANS[:1], A)
    for view in (V.cwl_stat_view("stars", A, "2026-11", only), V.cwl_standings_view(A, "2026-11", only)):
        assert not any(i.startswith("cs:clan") for i in ids(view))
    other = V.clan_options(CLANS[:1], "#2YY")  # looking at a clan this server doesn't have
    assert ids(V.cwl_standings_view("#2YY", None, other))[-1] == "cs:clan:stats:0000"


def test_season_ids_round_trip():
    m = re.fullmatch(V.SEASON_REFRESH_TEMPLATE, "cs:r:defense:2PP:2611")
    assert (m["page"], m["tag"], m["season"]) == ("defense", "2PP", "2611")
    assert re.fullmatch(V.SEASON_REFRESH_TEMPLATE, "cs:r:stats:2PP:0000")
    assert re.fullmatch(V.STAT_TEMPLATE, "cs:stat:2PP:2611")
    assert re.fullmatch(V.CLAN_TEMPLATE, "cs:clan:stats:2611")
    assert not re.fullmatch(V.CWL_PAGE_TEMPLATE, "cs:r:stars:2PP:2611")


def clicker(cog, values=None):
    interaction, edited, sent, _ = click(5, runner=5)
    interaction.client = NS(get_cog=lambda name: cog if name == "CWL" else None, db=cog.db)
    interaction.guild_id, interaction.data = 1, {"values": values or []}
    return interaction, edited, sent


class Pages:
    def __init__(self, db):
        self.db, self.shown = db, []

    async def render_season_page(self, guild_id, tag, stat, season):
        self.shown.append((tag, stat, season))
        return discord.Embed(title=stat), discord.ui.View()

    async def render_standings(self, guild_id, tag, *, season=None, refresh=False):
        self.shown.append((tag, "stats again" if refresh else "stats", season))
        return discord.Embed(title="stats"), discord.ui.View(), [discord.File(io.BytesIO(b"png"), "cwl.png")]

    async def render_page(self, guild_id, tag, page, round_no=None, *, season=None):
        self.shown.append((tag, page, season))
        return discord.Embed(title=page), discord.ui.View()

    async def render_members(self, guild_id, tag, *, season=None):
        self.shown.append((tag, "group", season))
        return discord.Embed(title="group"), discord.ui.View()

    async def render_roster(self, guild_id, tag, roster_of, *, season=None):
        self.shown.append((roster_of, "roster", season))
        return discord.Embed(title="roster"), discord.ui.View()


def errors_to(monkeypatch):
    errors = []

    async def send_error(interaction, e):
        errors.append(str(e))

    monkeypatch.setattr(V, "send_error", send_error)
    return errors


async def test_the_stat_menu_and_refresh_show_what_they_name(db):
    await db.add_guild_clan(1, A)
    pages = Pages(db)
    interaction, edited, _ = clicker(pages, ["defense"])
    menu = await V.CwlStatSelect.from_custom_id(
        interaction, discord.ui.Select(), re.fullmatch(V.STAT_TEMPLATE, "cs:stat:2PP:2611")
    )
    await menu.callback(interaction)
    button = await V.SeasonRefreshButton.from_custom_id(
        interaction, None, re.fullmatch(V.SEASON_REFRESH_TEMPLATE, "cs:r:attacks:2PP:2611")
    )
    await button.callback(interaction)
    assert pages.shown == [(A, "defense", "2026-11"), (A, "attacks", "2026-11")]
    assert [e["embed"].title for e in edited] == ["defense", "attacks"]


async def test_standings_refresh_replaces_the_card(db):
    pages = Pages(db)
    interaction, edited, sent = clicker(pages)
    button = await V.SeasonRefreshButton.from_custom_id(
        interaction, None, re.fullmatch(V.SEASON_REFRESH_TEMPLATE, "cs:r:stats:2PP:2612")
    )
    await button.callback(interaction)
    assert pages.shown == [(A, "stats again", "2026-12")]
    assert [f.filename for f in edited[0]["attachments"]] == ["cwl.png"]  # the old image goes
    other, _, sent = clicker(pages)
    other.user = NS(id=6)  # someone else: a private copy, with its own image
    await button.callback(other)
    assert sent[0]["ephemeral"] is True and [f.filename for f in sent[0]["files"]] == ["cwl.png"]


@pytest.mark.parametrize("files", [([],), ()], ids=["standings without a card", "another page"])
async def test_a_page_without_a_picture_removes_the_old_one(files):
    interaction, edited, _, _ = click(5, runner=5)

    async def render():
        return discord.Embed(title="stars"), discord.ui.View(), *files

    await V.answer_click(interaction, render)
    assert edited[0]["attachments"] == []


async def test_the_standings_button_isnt_a_refresh(db):
    """After a restart too: it's known by its label, which Discord sends back with the click."""
    pages = Pages(db)
    interaction, edited, _ = clicker(pages)
    match = re.fullmatch(V.SEASON_REFRESH_TEMPLATE, "cs:r:stats:2PP:2612")
    for sent in (V.SeasonRefreshButton("stats", A, "2026-12", label="Standings").item, refresh_button("x")):
        button = await V.SeasonRefreshButton.from_custom_id(interaction, sent, match)
        assert button.item.label == sent.label
        await button.callback(interaction)
    assert pages.shown == [(A, "stats", "2026-12"), (A, "stats again", "2026-12")]


def december_standings(now):
    """A page of /cwl stats: ``now`` is what it says of how far the CWL is."""
    description = f"**Crystal League I** · {now}\n🏆 **1st** of 8"
    return discord.Embed(title="CWL standings · December 2026", description=description)


IN_ROUND_6 = december_standings("Round **6**/7").set_image(url="https://cdn/cwl.png")
FINAL = december_standings("**Final standings**").set_image(url="https://cdn/cwl.png")
FINAL_TEXT = december_standings("**Final standings**")  # the picture couldn't be drawn
TOWN_HALLS = discord.Embed(title="CWL group · December 2026")
ROUND_7 = discord.Embed(title="CWL round 7 vs Opp · December 2026")
OUR_ROUNDS = discord.Embed(title="CWL standings · December 2026", description="**Season over**")


@pytest.mark.parametrize("open_page", [
    V.CwlPageButton("overview", A, "2026-12", 7),
    V.SeasonRefreshButton("stars", A, "2026-12", label="Players' stars"),
    V.SeasonRefreshButton("stats", A, "2026-12", label="Standings"),
    V.CwlGroupButton(A, "2026-12", label="Town Halls"),
    V.CwlClanSelect("stats", "2026-12", V.clan_options(CLANS, A)),
    V.CwlRosterSelect(A, "2026-12", V.clan_options(CLANS, A)),
])  # fmt: skip
@pytest.mark.parametrize(
    ("when", "page", "stays"),
    [
        ((2026, 12, 8, 9), IN_ROUND_6, False),
        ((2026, 12, 8, 9), TOWN_HALLS, False),
        ((2026, 12, 10, 9), FINAL, True),  # soon after the last war
        ((2026, 12, 10, 9), FINAL_TEXT, True),
        ((2026, 12, 24, 9), IN_ROUND_6, True),  # nobody refreshed it since
        ((2026, 12, 24, 9), TOWN_HALLS, True),
        ((2027, 1, 5, 9), FINAL, True),
        ((2027, 1, 5, 9), TOWN_HALLS, True),
        ((2027, 1, 5, 9), ROUND_7, False),  # the bot has these recorded
        ((2027, 1, 5, 9), OUR_ROUNDS, False),
    ],
)
async def test_what_is_opened_from_a_finished_group_leaves_it_there(
    db, monkeypatch, open_page, when, page, stays
):
    """The game may not give that group again: the page is a private copy then, for its owner too."""
    await db.add_guild_clan(1, A)
    await db.add_guild_clan(1, "#2YY")
    at(monkeypatch, *when)
    interaction, edited, sent = clicker(Pages(db), ["#2YY"])
    interaction.message.embeds = [page]
    await open_page.callback(interaction)
    assert (len(edited), len(sent)) == ((0, 1) if stays else (1, 0))
    interaction.message.flags.ephemeral = True  # a private copy is gone soon anyway
    await open_page.callback(interaction)
    assert len(edited) == (1 if stays else 2)


@pytest.mark.parametrize(
    ("page", "template", "custom_id", "refresh"),
    [
        (FINAL, V.SEASON_REFRESH_TEMPLATE, "cs:r:stats:2PP:2612", V.SeasonRefreshButton),
        (TOWN_HALLS, V.MEMBERS_TEMPLATE, "cm:group:2PP:2612", V.CwlGroupButton),
    ],
)
async def test_refresh_stays_on_a_finished_groups_page(db, monkeypatch, page, template, custom_id, refresh):
    """As long as the game still gives the group. After a restart of the bot too."""
    at(monkeypatch, 2027, 1, 1, 3)
    interaction, edited, sent = clicker(Pages(db))
    interaction.message.embeds = [page]
    match = re.fullmatch(template, custom_id)
    button = await refresh.from_custom_id(interaction, refresh_button(custom_id), match)
    await button.callback(interaction)
    assert (len(edited), sent) == (1, [])


async def test_the_clan_menu_shows_the_same_page_for_another_clan(db):
    await db.add_guild_clan(1, A)
    await db.add_guild_clan(1, "#2YY")
    pages = Pages(db)
    interaction, _, _ = clicker(pages, ["#2YY"])
    item = discord.ui.Select(options=V.clan_options(CLANS, A))
    menu = await V.CwlClanSelect.from_custom_id(
        interaction, item, re.fullmatch(V.CLAN_TEMPLATE, "cs:clan:triples:2611")
    )
    await menu.callback(interaction)
    assert pages.shown == [("#2YY", "triples", "2026-11")]


async def test_old_buttons_wont_show_season_stats_of_a_clan_the_server_dropped(db, monkeypatch):
    errors = errors_to(monkeypatch)
    pages = Pages(db)
    interaction, _, _ = clicker(pages, ["defense"])
    for custom_id, item in (
        ("cs:r:stars:2PP:2611", V.SeasonRefreshButton),
        ("cs:stat:2PP:2611", V.CwlStatSelect),
    ):
        template = V.SEASON_REFRESH_TEMPLATE if item is V.SeasonRefreshButton else V.STAT_TEMPLATE
        found = await item.from_custom_id(interaction, discord.ui.Select(), re.fullmatch(template, custom_id))
        await found.callback(interaction)
    assert pages.shown == [] and errors == ["`#2PP` isn't linked to this server. Use `/setup clan`."] * 2


async def test_the_clan_menu_on_the_standings_shows_that_clans_group_now(db):
    pages = Pages(db)  # live standings: any clan, and its group as it is now
    interaction, _, _ = clicker(pages, ["#2YY"])
    menu = await V.CwlClanSelect.from_custom_id(
        interaction,
        discord.ui.Select(options=V.clan_options(CLANS, A)),
        re.fullmatch(V.CLAN_TEMPLATE, "cs:clan:stats:2611"),
    )
    await menu.callback(interaction)
    assert pages.shown == [("#2YY", "stats", None)]  # not "the season is over" for a clan not in CWL


async def test_the_clan_menu_wont_show_season_stats_of_a_clan_the_server_dropped(db, monkeypatch):
    errors = errors_to(monkeypatch)
    pages = Pages(db)
    interaction, _, _ = clicker(pages, ["#2YY"])
    menu = await V.CwlClanSelect.from_custom_id(
        interaction,
        discord.ui.Select(options=V.clan_options(CLANS, A)),
        re.fullmatch(V.CLAN_TEMPLATE, "cs:clan:stars:2611"),
    )
    await menu.callback(interaction)
    assert pages.shown == [] and errors == ["`#2YY` isn't linked to this server. Use `/setup clan`."]


# ------------------------------------------------------------------ the commands


async def test_stars_and_attacks_send_the_stat_view(db):
    await add_cwl_season(db)
    await added_on(db, "2026-10-01")
    interaction = fake_interaction(db)
    cog = CWL(interaction.client)
    await CWL.stars_.callback(cog, interaction, A, season="2026-11")
    await CWL.attacks.callback(cog, interaction, A, season="2026-11")
    stars, attacks = interaction.response.sent
    assert ids(stars["view"]) == ["cs:r:stars:2PP:2611", "cs:r:stats:2PP:2611", "cs:stat:2PP:2611"]
    assert ids(attacks["view"]) == ["cs:r:attacks:2PP:2611", "cs:r:stats:2PP:2611", "cs:stat:2PP:2611"]
    assert stars["embed"].timestamp is not None
    e, _ = await cog.render_season_page(1, A, "defense", "2026-11")
    assert e.title == "CWL defense · November 2026"
    assert (e.author.name, e.author.icon_url) == ("Heroes", "https://b/h.png")
    e, _ = await cog.render_season_page(1, A, "stars", "2026-10")
    assert e.description == NOTHING and e.footer.text is None


async def test_stars_for_a_user_uses_their_clan(db):
    await add_cwl_season(db)
    await link(db, 5, "#2PR", A)
    interaction = fake_interaction(db)
    await CWL.stars_.callback(CWL(interaction.client), interaction, None, USER, "2026-11")
    assert interaction.response.sent[0]["embed"].author.name == "Heroes"


# ------------------------------------------------------------------ /cwl stats: our rounds and 🔄


async def test_stats_lists_our_rounds_and_has_refresh(db, monkeypatch):
    async def no_badges(urls):
        return dict.fromkeys(urls)

    monkeypatch.setattr(cards, "fetch_badges", no_badges)
    msg = await run_stats(db)
    e = msg["embed"]
    rounds = e.description.split("\n\n")[-1].split("\n")
    assert rounds == [
        f"⚔️ **Clan {A} by round** · 5 vs 5",
        f"▲ **Round 1** · Victory vs **Clan {B}**",
        "★ **3**–1 · ⚔️ **5**–5 · **90.00%**–40.00%",
        f"▼ **Round 2** · Defeat vs **Clan {C}**",
        "★ **1**–3 · ⚔️ **5**–5 · **30.00%**–100.00%",
        f"▲ **Round 3** · Winning vs **Clan {D}**",
        "★ **3**–0 · ⚔️ **5**–5 · **100.00%**–0.00%",
    ]
    assert ids(msg["view"]) == ["cs:r:stats:2PP:2611", "cv:overview:2PP:2611:3", "cm:group:2PP:2611"]
    assert e.timestamp is not None


async def test_stats_refresh_from_an_old_season_says_it_is_over(db):
    interaction = fake_interaction(db)
    cog = CWL(interaction.client)
    with pytest.raises(ResolveError, match="from the October 2026 CWL season, which is over"):
        await cog.render_standings(1, A, season="2026-10")


# ------------------------------------------------------------------ no place before anybody has a star

BATTLE_DAY = datetime(2026, 11, 5, 9, tzinfo=UTC)
STAMP = f"<t:{int(BATTLE_DAY.timestamp())}:R>"


def in_round_one(state, us=(0, 0.0)):
    """The test group in round 1, B against A and D against C: nobody has attacked, except us with
    ``us`` (stars, destruction)."""
    coc = FakeCoc()
    rows = [war(B, A, 0, us[0], 0.0, us[1], state=state), war(D, C, 0, 0, 0.0, 0.0, state=state)]
    coc.wars = {f"#W0{i}": coc_war(w, f"#W0{i}") for i, w in enumerate(rows)}
    for w in coc.wars.values():
        w.start_time = w.end_time = BATTLE_DAY
        w.clan.members = w.opponent.members = []
    coc.group.rounds = [["#W00", "#W01"]]
    coc.group.clans.reverse()
    return coc


async def stats_page(db, monkeypatch, coc):
    """/cwl stats of the group ``coc`` serves: (the description's lines, what its picture was drawn
    from, None without a picture)."""
    drawn = []

    async def no_badges(urls):
        return dict.fromkeys(urls)

    monkeypatch.setattr(cards, "fetch_badges", no_badges)
    monkeypatch.setattr(cards, "render_cwl_standings", lambda **kwargs: drawn.append(kwargs) or b"png")
    interaction = fake_interaction(db)
    interaction.client.coc = coc
    await CWL.stats.callback(CWL(interaction.client), interaction, A)
    [msg] = interaction.followup.sent
    assert ("file" in msg) == bool(drawn)
    return msg["embed"].description.split("\n"), drawn[0] if drawn else None


async def members_page(db, coc):
    interaction = fake_interaction(db)
    interaction.client.coc = coc
    e, _ = await CWL(interaction.client).render_members(1, A)
    return e.description.split("\n")


BY_NAME = ["```", "CLAN", *(f"Clan {t}" for t in sorted(GROUP)), "```"]


async def test_no_place_spot_or_medals_before_the_first_battle_day(db, monkeypatch):
    lines, picture = await stats_page(db, monkeypatch, in_round_one("preparation"))
    assert lines == [
        "**Crystal League I** · Round **1**/7 in preparation",
        f"⏱️ Battle day starts {STAMP}. Everyone starts at 0 stars.",
        *BY_NAME,
        "▲ top 2 promoted · ▼ bottom 2 demoted",
        "",
        f"⚔️ **Clan {A} by round** · 5 vs 5",
        f"⏱️ **Round 1** · Preparation vs **Clan {B}**",
    ]
    assert picture["round_label"] == "1/7 in preparation" and picture["medals"] is None
    assert [(r.rank, r.zone, r.name) for r in picture["rows"]] == [(None, None, n) for n in BY_NAME[2:-1]]


async def test_no_place_on_battle_day_until_somebody_has_a_star(db, monkeypatch):
    coc = in_round_one("inWar")
    lines, picture = await stats_page(db, monkeypatch, coc)
    assert lines[:2] == [
        "**Crystal League I** · Round **1**/7",
        f"⏱️ Battle day ends {STAMP}. Nobody has a star yet.",
    ]
    assert lines[2:13] == BY_NAME
    assert picture["round_label"] == "1/7" and picture["medals"] is None
    assert {r.rank for r in picture["rows"]} == {None}
    assert not any(" of 8" in line for line in await members_page(db, coc))


@pytest.mark.parametrize("us", [(1, 40.0), (0, 12.0)])
async def test_the_first_star_or_destruction_brings_the_places(db, monkeypatch, us):
    coc = in_round_one("inWar", us)
    lines, picture = await stats_page(db, monkeypatch, coc)
    assert lines[1] == "🏆 **1st** of 8 · ▲ promotion spot"
    assert lines[2].startswith(f"★ **{us[0]}** star")
    assert any("medals for 1st" in line for line in lines)
    assert [r.rank for r in picture["rows"]] == list(range(1, 9)) and picture["medals"]
    assert (await members_page(db, coc))[0] == "🏆 **1st** of 8 · ▲ promotion spot"


# ------------------------------------------------------------------ a war of the group doesn't load


class PatchyCoc(FakeCoc):
    """The test group, its wars read through the library's own iterator, with an error for some."""

    def __init__(self, errors):
        super().__init__()
        self.errors, self.loop = errors, asyncio.get_running_loop()
        for w in self.wars.values():
            w.start_time = w.end_time = BATTLE_DAY
            w.clan.members = w.opponent.members = []

    def get_league_wars(self, tags):
        return LeagueWarIterator(self, tags)

    async def get_league_war(self, tag, **kwargs):
        if tag in self.errors:
            raise self.errors[tag]
        return self.wars[tag]


def with_round_4(coc):
    """The test group with round 4 in preparation too (our war is its only one)."""
    w = coc.wars["#W30"] = coc_war(war(A, B, 0, 0, 0, 0, state="preparation"), "#W30")
    w.start_time = w.end_time = BATTLE_DAY
    w.clan.members = w.opponent.members = []
    coc.group.rounds.append(["#W30"])
    return coc


async def store_our_war(db, round_no, war_tag, opponent, state, stars):
    """Our war of a round of the test group as the collector stored it, with every attack made."""
    result = ("lose" if stars == (1, 3) else "win") if state == "warEnded" else None
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, clan_name, opponent_tag, opponent_name, war_type, war_tag, cwl_season, "
        "cwl_round, state, team_size, attacks_per_member, preparation_start, clan_stars, opponent_stars, "
        "clan_destruction, opponent_destruction, result, clan_attacks, opponent_attacks) "
        "VALUES (?, ?, ?, ?, 'cwl', ?, '2026-11', ?, ?, 5, 1, ?, ?, ?, ?, ?, ?, 5, 5)",
        (A, f"Clan {A}", opponent, f"Clan {opponent}", war_tag, round_no, state, f"2026-11-0{round_no}",
         *stars, *((30.0, 100.0) if stars == (1, 3) else (100.0, 0.0)), result),
    )  # fmt: skip
    for order in range(1, 11):
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
            "is_fresh, is_opponent, seen_at) VALUES (?, ?, '#X', '#Y', 1, 50, 1, ?, 's')",
            (war_id, order, order % 2),
        )


@pytest.mark.parametrize("error", NOT_LOADED, ids=lambda e: type(e).__name__)
async def test_a_war_that_doesnt_load_takes_the_places_away(db, monkeypatch, error):
    lines, picture = await stats_page(db, monkeypatch, PatchyCoc({"#W11": error}))  # another pair's war
    assert lines[1] == (
        "⚠️ The game didn't answer for 1 of 6 wars, so the places may be wrong. Try again in a minute."
    )
    assert lines[3].split() == ["#", "★", "DEST%", "W-L", "CLAN"]  # the table stays
    text = "\n".join(lines)
    assert " of 8" not in text and "spot" not in text and "medals" not in text
    assert text.endswith("**100.00%**–0.00%")  # and so do our rounds
    assert picture is None
    first, second, *_ = await members_page(db, PatchyCoc({"#W11": error}))
    assert first == (
        "⚠️ The game didn't answer for 1 of 6 wars, so our place is left out. Try again in a minute."
    )
    assert second.startswith(f"⚔️ **Round 3** vs Clan {D}")


async def test_no_places_arent_called_wrong_ones(db, monkeypatch):
    """Round 1's battle day, the other pair's war doesn't load, and in ours nobody has a star yet."""
    coc, start = PatchyCoc({"#W01": coc_lib.GatewayError(504, "gateway")}), in_round_one("inWar")
    coc.group, coc.wars = start.group, start.wars
    lines, picture = await stats_page(db, monkeypatch, coc)
    assert lines[:2] == [
        "**Crystal League I** · Round **1**/7",
        "⚠️ The game didn't answer for 1 of 2 wars, so there are no places to show. Try again in a minute.",
    ]
    assert lines[2:13] == BY_NAME and picture is None


@pytest.mark.parametrize("error", NOT_LOADED, ids=lambda e: type(e).__name__)
async def test_standings_without_any_war_say_the_api_isnt_responding(db, error):
    """There's nothing to show then: neither the places nor the round, only the clans' names."""
    interaction = fake_interaction(db)
    interaction.client.coc = PatchyCoc(dict.fromkeys(FakeCoc().wars, error))
    with pytest.raises(ResolveError) as raised:
        await CWL.stats.callback(CWL(interaction.client), interaction, A)
    assert error_message(raised.value) == error_message(coc_lib.GatewayError(504, "gateway"))


NO_ROUND = "**Crystal League I**"
ROUND_3 = "**Crystal League I** · Round **3**/7"


@pytest.mark.parametrize(
    ("gone", "head"),
    [
        (("#W20",), ROUND_3),  # one of the wars on battle day
        (("#W10", "#W11"), ROUND_3),  # an older round
        (("#W30",), ROUND_3),  # round 4: while round 3 is on, it can only be in preparation
        (("#W00", "#W01", "#W10", "#W11", "#W20", "#W21"), ROUND_3),  # the one before round 4
        (("#W20", "#W21", "#W30"), NO_ROUND),  # round 2 has ended, so it isn't the one that's on
    ],
)
async def test_the_round_over_the_standings_is_never_an_older_one(db, monkeypatch, gone, head):
    coc = with_round_4(PatchyCoc(dict.fromkeys(gone, coc_lib.GatewayError(504, "gateway"))))
    lines, _ = await stats_page(db, monkeypatch, coc)
    assert lines[0] == head
    assert lines[1].startswith(f"⚠️ The game didn't answer for {len(gone)} of 7 wars")


async def test_rounds_that_arent_drawn_yet_dont_count(db, monkeypatch):
    coc = FakeCoc()
    coc.group.rounds += [["#0", "#0"]] * 4
    lines, _ = await stats_page(db, monkeypatch, coc)
    assert lines[0] == ROUND_3
    coc.group.rounds = [["#0", "#0"]] * 7  # signed up, and round 1 isn't drawn either
    lines, _ = await stats_page(db, monkeypatch, coc)
    assert lines[:2] == [f"{ROUND_3.replace('3', '1')} in preparation", "⏱️ Everyone starts at 0 stars."]
    assert lines[2:13] == BY_NAME


async def test_the_bots_copy_of_our_war_tells_the_round_thats_on(db, monkeypatch):
    coc = with_round_4(PatchyCoc(dict.fromkeys(("#W20", "#W21", "#W30"), coc_lib.NotFound(404, "gone"))))
    await store_our_war(db, 3, "#W20", D, "inWar", (3, 0))
    lines, _ = await stats_page(db, monkeypatch, coc)
    assert lines[0] == ROUND_3


async def test_our_rounds_that_dont_load_are_the_bots_copy_or_named(db, monkeypatch):
    """Under the standings: round 1 isn't stored, round 2 is, round 3 loads. The standings themselves
    need every clan's wars, so they stay as they are."""
    coc = PatchyCoc(dict.fromkeys(("#W00", "#W10"), coc_lib.GatewayError(504, "gateway")))
    before, _ = await stats_page(db, monkeypatch, coc)
    await store_our_war(db, 2, "#W10", C, "warEnded", (1, 3))
    lines, picture = await stats_page(db, monkeypatch, coc)
    assert lines[lines.index(f"⚔️ **Clan {A} by round** · 5 vs 5") + 1 :] == [
        "⚠️ **Round 1** · Couldn't be loaded",
        f"▼ **Round 2** · Defeat vs **Clan {C}**",
        "★ **1**–3 · ⚔️ **5**–5 · **30.00%**–100.00%",
        f"▲ **Round 3** · Winning vs **Clan {D}**",
        "★ **3**–0 · ⚔️ **5**–5 · **100.00%**–0.00%",
    ]
    assert picture is None and lines[: lines.index("```", 3)] == before[: before.index("```", 3)]


async def test_our_round_whose_end_the_bot_missed_claims_no_result(db, monkeypatch):
    """Its copy has only the score of the bot's last look, and no count of the attacks."""
    coc = PatchyCoc({"#W10": coc_lib.GatewayError(504, "gateway")})
    await store_our_war(db, 2, "#W10", C, "warEnded", (1, 3))
    await db.execute("UPDATE wars SET result = NULL")
    lines, _ = await stats_page(db, monkeypatch, coc)
    n = next(i for i, line in enumerate(lines) if "**Round 2**" in line)
    assert lines[n : n + 2] == [
        f"⚠️ **Round 2** · Ended vs **Clan {C}**, last score the bot saw:",
        "★ **1**–3 · **30.00%**–100.00%",
    ]


async def test_a_round_without_an_opponent_isnt_in_our_rounds(db, monkeypatch):
    coc = FakeCoc()
    del coc.wars["#W10"]  # round 2: only B against D
    coc.group.rounds[1] = ["#W11"]
    lines, _ = await stats_page(db, monkeypatch, coc)
    text = "\n".join(lines)
    assert "**Round 1**" in text and "**Round 3**" in text and "Round 2" not in text


def test_standings_without_a_league_or_a_round_start_with_the_reason():
    text = standings_description([], A, round_no=None, rounds=7, no_place="why", ranked=False)
    assert text.split("\n")[0] == "why"


def test_our_rounds_in_preparation():
    rows = [
        [{"clan_tag": "#2EE", "opp_tag": A, "clan_name": "Enemy", "state": "preparation", "team_size": 15}]
    ]
    assert cwl_round_results(rows, A, "Us") == [
        "⚔️ **Us by round** · 15 vs 15",
        "⏱️ **Round 1** · Preparation vs **Enemy**",
    ]


def test_rounds_of_different_sizes_keep_their_own():
    rounds = [
        [war(A, B, 3, 1, 90, 40)],
        [war(A, C, 1, 3, 30, 100)],
        [war(A, D, 0, 0, 0, 0, state="preparation")],
    ]
    rounds[1][0]["team_size"] = 15
    assert cwl_round_results(rounds, A, "Us") == [
        "⚔️ **Us by round**",
        f"▲ **Round 1** · Victory vs **Clan {B}**",
        "★ **3**–1 · ⚔️ **5**–5 of 5 · **90.00%**–40.00%",
        f"▼ **Round 2** · Defeat vs **Clan {C}**",
        "★ **1**–3 · ⚔️ **5**–5 of 15 · **30.00%**–100.00%",
        f"⏱️ **Round 3** · Preparation vs **Clan {D}**",
    ]
    assert cwl_round_results([[], []], A, "Us") == []
