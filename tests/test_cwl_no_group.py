"""The CWL pages of a clan the game gives no league group for: it isn't in a CWL, or the game is still
looking for its opponents."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import coc
import pytest
from coc.wars import ClanWarLeagueGroup
from test_api_outage import gateway_error
from test_cwl import A, FakeCoc, fake_interaction
from test_cwl_season_views import add_round, at, clicker, errors_to, ids
from test_summary_views import cwl_status, stored_round
from test_war_buttons import LeagueCoc

from clashhero.cogs import _war_views as V
from clashhero.cogs import summary
from clashhero.cogs.cwl import CWL
from clashhero.services import cards
from clashhero.utils import seasons
from clashhero.utils.fmt import ts
from clashhero.utils.resolve import ResolveError

SIGNUP = (2027, 1, 1, 9, 30)  # a leader has just started CWL
PAGES = ("stats", "round_", "lineup", "members")
SEARCHING = (
    "The game gives no CWL group for **Heroes** right now. If CWL was just started, opponents are still "
    "being looked for; try again in a few minutes."
)


def bare_group(state):
    """All the game says then: no clans, no rounds, no month."""
    return ClanWarLeagueGroup(data={"state": state}, client=None)


NO_GROUP = {
    "not found": coc.NotFound(404, "notFound"),
    "notInWar": bare_group("notInWar"),
    "groupNotFound": bare_group("groupNotFound"),
}
SEARCH = {**NO_GROUP, "time-out": gateway_error()}


async def cwl_with(db, answer, *, down=False):
    """The CWL cog while the game answers like this when it's asked for clan A's group."""
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Heroes', 'x')", (A,))
    cog = CWL(fake_interaction(db).client)

    async def get_league_group(tag):
        if isinstance(answer, Exception):
            raise answer
        return answer

    cog.bot.coc.get_league_group = get_league_group
    cog.bot.collector = NS(in_maintenance=down, maintenance_since=None)
    return cog


async def answer_of(cog, page):
    """What the command says when it has nothing to show."""
    with pytest.raises(ResolveError) as raised:
        await getattr(CWL, page).callback(cog, fake_interaction(cog.db), A)
    return str(raised.value)


@pytest.mark.parametrize("answer", SEARCH.values(), ids=SEARCH)
@pytest.mark.parametrize("page", PAGES)
async def test_while_the_game_looks_for_opponents_every_page_says_so(db, monkeypatch, page, answer):
    at(monkeypatch, *SIGNUP)
    assert await answer_of(await cwl_with(db, answer), page) == SEARCHING


@pytest.mark.parametrize("answer", NO_GROUP.values(), ids=NO_GROUP)
@pytest.mark.parametrize("page", PAGES)
async def test_a_clan_without_cwl_learns_when_the_next_one_starts(db, monkeypatch, page, answer):
    at(monkeypatch, 2026, 12, 24, 9)
    text = await answer_of(await cwl_with(db, answer), page)
    next_cwl = datetime(2027, 1, 1, 8, tzinfo=UTC)
    assert text == f"**Heroes** isn't in a CWL group. The next CWL starts {ts(next_cwl)}."


@pytest.mark.parametrize(
    ("when", "down"),
    [
        ((2026, 12, 24, 9), False),
        ((2027, 1, 1, 7, 59), False),  # no CWL can be started yet
        ((2027, 1, 4, 8), False),  # nor since yesterday
        (SIGNUP, True),  # the game answers nothing at all
    ],
)
@pytest.mark.parametrize("page", PAGES)
async def test_any_other_time_out_stays_an_error_of_the_api(db, monkeypatch, page, when, down):
    at(monkeypatch, *when)
    cog = await cwl_with(db, gateway_error(), down=down)
    with pytest.raises(coc.GatewayError):
        await getattr(CWL, page).callback(cog, fake_interaction(db), A)


async def slow_cwl(db, monkeypatch):
    """The CWL cog while the game needs longer for a group than a page waits when opponents may still be
    looked for, and the clans it has answered for."""
    monkeypatch.setattr("clashhero.cogs.cwl.ANSWER_SECONDS", 0.01, raising=False)
    cog, answered = await cwl_with(db, None), []

    async def get_league_group(tag):
        await asyncio.sleep(0.1)
        answered.append(tag)
        return bare_group("notInWar")

    cog.bot.coc.get_league_group = get_league_group
    return cog, answered


@pytest.mark.parametrize("page", PAGES)
async def test_no_page_waits_long_while_opponents_may_be_looked_for(db, monkeypatch, page):
    """The request times out then, and the library repeats it for half a minute."""
    at(monkeypatch, *SIGNUP)
    cog, answered = await slow_cwl(db, monkeypatch)
    assert await answer_of(cog, page) == SEARCHING and not answered


@pytest.mark.parametrize(("when", "round_on"), [((2026, 12, 24, 9), False), ((2027, 1, 2, 9), True)])
async def test_any_other_time_a_page_waits_for_the_group(db, monkeypatch, when, round_on):
    at(monkeypatch, *when)
    cog, answered = await slow_cwl(db, monkeypatch)
    if round_on:
        await add_round(db, "2027-01", "inWar")
    with pytest.raises(ResolveError):
        await cog.render_standings(1, A)
    assert answered == [A]


async def test_a_clan_with_a_round_this_month_isnt_searching(db, monkeypatch):
    at(monkeypatch, 2027, 1, 2, 9)
    cog = await cwl_with(db, gateway_error())
    await add_round(db, "2027-01", "inWar")
    with pytest.raises(coc.GatewayError):
        await cog.render_standings(1, A)
    e, _ = await cog.render_page(1, A, "overview")
    assert e.title == "CWL round 1 vs Opp"  # from the bot's records, as during any outage


@pytest.mark.parametrize("answer", SEARCH.values(), ids=SEARCH)
async def test_refresh_leaves_last_months_standings_as_they_are(db, monkeypatch, answer):
    errors = errors_to(monkeypatch)
    at(monkeypatch, *SIGNUP)
    interaction, edited, sent = clicker(await cwl_with(db, answer))
    await stored_december(db)
    await V.SeasonRefreshButton("stats", A, "2026-12").callback(interaction)
    assert (edited, sent) == ([], [])
    assert errors == [
        "That message is from the December 2026 CWL season, which is over. "
        "Run `/cwl stats` for this season's standings."
    ]


@pytest.mark.parametrize("day", [2, 5])
async def test_a_running_cwl_is_never_called_over(db, monkeypatch, day):
    """Refresh under January's own message while the game gives no group, or still last month's."""
    at(monkeypatch, 2027, 1, day, 9)
    cog = await cwl_with(db, NO_GROUP["not found"])
    last_month = NS(state="ended", season="2026-12", rounds=[], clans=[], number_of_rounds=7)
    for answer in (NO_GROUP["not found"], last_month):

        async def get_league_group(tag, answer=answer):
            if isinstance(answer, Exception):
                raise answer
            return answer

        cog.bot.coc.get_league_group = get_league_group
        with pytest.raises(ResolveError) as raised:
            await cog.render_standings(1, A, season="2027-01")
        assert str(raised.value) == SEARCHING


# ------------------------------------------------------------------ the bot's own records

JANUARY = NS(state="inWar", season="2027-01", rounds=[], clans=[], number_of_rounds=7)
NO_ROUND_YET = "⏱️ No round of January 2027 has been played yet."


async def stored_december(db, rounds=range(1, 8)):
    for n in rounds:
        await add_round(db, "2026-12", "warEnded", n)


@pytest.mark.parametrize("answer", NO_GROUP.values(), ids=NO_GROUP)
@pytest.mark.parametrize(
    ("page", "round_no", "title"),
    [
        ("round_", None, "CWL round 7 vs Opp · December 2026"),
        ("round_", 5, "CWL round 5 vs Opp · December 2026"),
        ("lineup", None, "CWL round 7 lineup vs Opp · December 2026"),
    ],
)
async def test_a_finished_cwl_opens_from_the_records(db, monkeypatch, answer, page, round_no, title):
    at(monkeypatch, 2026, 12, 24, 9)
    cog = await cwl_with(db, answer)
    await stored_december(db)
    interaction = fake_interaction(db)
    await getattr(CWL, page).callback(cog, interaction, A, None, round_no)
    [msg] = interaction.followup.sent
    e, view = msg["embed"], msg["view"]
    assert e.title == title
    assert e.author.name == A  # no notice: these numbers don't change any more
    assert "No round of" not in e.description
    assert [o.value for o in view.children[-1].item.options] == list("1234567")


async def test_old_round_messages_keep_working_once_the_next_cwl_is_on(db, monkeypatch):
    at(monkeypatch, 2027, 1, 3, 9)
    cog = await cwl_with(db, JANUARY)
    await stored_december(db)
    await add_round(db, "2027-01", "inWar")
    interaction, edited, sent = clicker(cog, ["4"])
    await V.CwlPageButton("lineup", A, "2026-12", 5).callback(interaction)
    await V.CwlPageButton("overview", A, "2026-12", 5, refresh=True).callback(interaction)
    await V.CwlRoundSelect("overview", A, "2026-12").callback(interaction)
    assert [m["embed"].title for m in edited] == [
        "CWL round 5 lineup vs Opp · December 2026",
        "CWL round 5 vs Opp · December 2026",
        "CWL round 4 vs Opp · December 2026",
    ]
    assert not any("No round of" in m["embed"].description for m in edited)  # January's is on


async def test_january_first_shows_decembers_rounds_and_says_so(db, monkeypatch):
    """Whether the game no longer gives December's group, or still does."""
    await stored_december(db)
    at(monkeypatch, 2027, 1, 1, 3)
    cog = await cwl_with(db, NO_GROUP["not found"])
    e, _ = await cog.render_page(1, A, "overview", finished=True)
    assert e.title == "CWL round 7 vs Opp · December 2026"
    assert e.description.split("\n")[0] == NO_ROUND_YET
    at(monkeypatch, *SIGNUP)
    e, _ = await cog.render_page(1, A, "overview", finished=True)
    assert e.description.split("\n")[0] == (
        f"{NO_ROUND_YET} If CWL was just started, opponents are still being looked for."
    )


async def test_the_records_of_a_running_cwl_arent_an_old_ones(db, monkeypatch):
    """The game gives no group for a moment, in the middle of January's CWL."""
    at(monkeypatch, 2027, 1, 5, 9)
    cog = await cwl_with(db, NO_GROUP["not found"])
    for n, state in ((1, "warEnded"), (2, "warEnded"), (3, "warEnded"), (4, "inWar")):
        await add_round(db, "2027-01", state, n)
    e, _ = await cog.render_page(1, A, "overview", finished=True)
    assert e.title == "CWL round 4 vs Opp"
    assert e.author.name == "⚠️ The Clash of Clans API didn't answer: shown from the bot's records"


async def test_a_round_without_a_record_isnt_one_to_try_again(db, monkeypatch):
    at(monkeypatch, 2026, 12, 24, 9)
    cog = await cwl_with(db, NO_GROUP["not found"])
    await stored_december(db, (4, 5, 6))
    for round_no in (2, 7):
        with pytest.raises(ResolveError) as raised:
            await cog.render_page(1, A, "overview", round_no, finished=True)
        assert str(raised.value) == (
            f"Round {round_no} of December 2026 isn't recorded, and the game no longer gives it."
        )


@pytest.mark.parametrize(("when", "season"), [((2026, 12, 24, 9), None), (SIGNUP, "2026-12")])
async def test_a_finished_cwl_names_its_month_while_the_game_is_down_too(db, monkeypatch, when, season):
    """/cwl round after December's last round, and a button under that message on January 1st."""
    at(monkeypatch, *when)
    cog = await cwl_with(db, gateway_error(), down=True)
    await stored_december(db, range(3, 8))
    e, _ = await cog.render_page(1, A, "overview", season=season)
    assert e.title == "CWL round 7 vs Opp · December 2026"
    assert "No round of" not in e.description  # nobody can tell now
    with pytest.raises(ResolveError) as raised:
        await cog.render_page(1, A, "overview", 2, season=season)
    assert str(raised.value) == "Couldn't load round 2 from Clash of Clans right now. Try again soon."


async def test_a_round_the_game_has_begun_since_isnt_called_yet_to_come(db, monkeypatch):
    """🔄 under round 5's lineup while the game is down: the bot's newest copy is of round 4, on its
    battle day."""
    at(monkeypatch, 2027, 1, 5, 9)
    errors = errors_to(monkeypatch)
    cog = await cwl_with(db, gateway_error(), down=True)
    for n in range(1, 5):
        await add_round(db, "2027-01", "inWar" if n == 4 else "warEnded", n)
    interaction, edited, _ = clicker(cog)
    await V.CwlPageButton("lineup", A, "2027-01", 5, refresh=True).callback(interaction)
    await V.CwlPageButton("lineup", A, "2027-01", 6).callback(interaction)
    assert errors == [
        "Couldn't load round 5 from Clash of Clans right now. Try again soon.",
        "Round 6 hasn't started yet. Rounds so far: 1–5.",
    ]
    await V.CwlPageButton("lineup", A, "2027-01", 4).callback(interaction)
    [msg] = edited
    assert [o.value for o in msg["view"].children[-1].item.options] == list("1234")


async def test_a_recorded_cwl_of_five_rounds_had_no_sixth(db, monkeypatch):
    at(monkeypatch, 2026, 12, 24, 9)
    cog = await cwl_with(db, NO_GROUP["not found"])
    for n in range(1, 6):
        await add_round(db, "2026-12", "warEnded", n, of=5)
    with pytest.raises(ResolveError) as raised:
        await cog.render_page(1, A, "overview", 6, finished=True)
    assert str(raised.value) == "This CWL had 5 rounds."


async def test_stats_without_the_groups_table_show_our_rounds(db, monkeypatch):
    at(monkeypatch, 2026, 12, 24, 9)
    cog = await cwl_with(db, NO_GROUP["not found"])
    await stored_december(db, (1, 3))
    await db.execute("UPDATE wars SET result = 'win', clan_stars = 3, clan_destruction = 100")
    await db.execute(
        "INSERT INTO cwl_season_leagues (clan_tag, season, league, recorded_at) "
        "VALUES (?, '2026-12', 'Master League I', 'x')",
        (A,),
    )
    e, view, files = await cog.render_standings(1, A)
    assert e.title == "CWL standings · December 2026"
    lines = e.description.split("\n")
    assert lines[:6] == [
        "**Master League I** · **Season over**",
        "The game no longer gives this group's standings, so here are our own rounds.",
        "⚠️ Only rounds 1 and 3 of 7 recorded",
        "",
        "⚔️ **Heroes by round** · 1 vs 1",
        "▲ **Round 1** · Victory vs **Opp**",
    ]
    assert "▲ **Round 3** · Victory vs **Opp**" in lines
    assert (e.author.name, files, e.image.url) == ("Heroes", [], None)
    assert ids(view) == ["cv:overview:2PP:2612:3"]  # 🔄 could only refuse, and it has no Town Halls


@pytest.mark.parametrize(
    ("season", "answer", "first"),
    [
        ("2026-12", NO_GROUP["not found"], NO_ROUND_YET),
        ("2026-12", JANUARY, "**Season over**"),
        ("2026-11", JANUARY, "**Season over**"),
        ("2026-11", NO_GROUP["not found"], "**Season over**"),  # not the latest
    ],
)
async def test_the_way_to_old_standings_ends_at_our_rounds(db, monkeypatch, season, answer, first):
    """The button under the players' stars of a CWL the game no longer gives. 🔄 under the table
    itself says that it's over instead, so that the table stays."""
    at(monkeypatch, 2027, 1, 5, 9)
    errors = errors_to(monkeypatch)
    interaction, edited, _ = clicker(await cwl_with(db, answer))
    button = V.SeasonRefreshButton("stats", A, season, label="Standings")
    await button.callback(interaction)
    assert edited == [] and "which is over" in errors.pop()  # nothing recorded of it
    await stored_december(db)
    await add_round(db, "2026-11", "warEnded", 6)
    await button.callback(interaction)
    [msg] = edited
    month = "December 2026" if season == "2026-12" else "November 2026"
    assert msg["embed"].title == f"CWL standings · {month}" and errors == []
    lines = msg["embed"].description.split("\n")
    assert lines[0] == first
    assert "The game no longer gives this group's standings, so here are our own rounds." in lines
    last = 7 if season == "2026-12" else 6
    assert ids(msg["view"])[0] == f"cv:overview:2PP:{V.season_id(season)}:{last}"


@pytest.mark.parametrize(
    ("page", "opened"),
    [
        ("render_standings", ["CWL round 3 vs Opp · December 2026", "CWL stars · December 2026"]),
        ("render_members", ["CWL standings · December 2026"]),
    ],
)
async def test_a_finished_groups_page_outlives_the_group(db, monkeypatch, page, opened):
    """December 24: the final standings, or the Town Halls, stand in the channel as the game stops giving
    the group. Nothing could bring them back, so whatever their poster presses there, they stay."""
    at(monkeypatch, 2026, 12, 24, 9)
    errors = errors_to(monkeypatch)
    monkeypatch.setattr(cards, "render_cwl_standings", lambda **kwargs: b"png")
    for clan in (A, "#2YY"):
        await db.add_guild_clan(1, clan)
    e, view, *_ = await getattr(CWL(NS(db=db, coc=finished(FakeCoc()))), page)(1, A)
    interaction, edited, sent = clicker(await cwl_with(db, NO_GROUP["not found"]), ["#2YY"])
    await stored_december(db)
    interaction.message.embeds = [e]
    for item in view.children:
        await item.callback(interaction)
    assert edited == []
    assert [m["embed"].title for m in sent] == opened and all(m["ephemeral"] for m in sent)
    assert len(errors) == len(view.children) - len(opened)  # what needs the group says that it's gone


async def test_the_standings_of_a_month_without_a_cwl_are_those_of_cwl_stats(db, monkeypatch):
    """The button under the players' stars when nothing of the month is recorded: the clan may have been
    in no group at all, so nobody still looks for its opponents."""
    at(monkeypatch, 2027, 1, 5, 9)
    errors = errors_to(monkeypatch)
    cog = await cwl_with(db, NO_GROUP["not found"])
    interaction, edited, _ = clicker(cog)
    _, view = await cog.render_season_page(1, A, "stars", "2027-01")
    [button] = [b for b in view.children if getattr(b.item, "label", None) == "Standings"]
    await button.callback(interaction)
    assert edited == [] and errors == [await answer_of(cog, "stats")]
    assert errors[0].startswith("**Heroes** isn't in a CWL group. The next CWL starts ")


async def test_stars_before_the_first_battle_arent_missing(db, monkeypatch):
    """The page behind "Players' stars" while round 1 is in preparation."""
    at(monkeypatch, 2027, 1, 2, 9)
    cog = await cwl_with(db, JANUARY)
    await add_round(db, "2027-01", "preparation")
    e, _ = await cog.render_season_page(1, A, "stars", "2027-01")
    assert e.description == "No round of January 2027 is recorded yet."
    e, _ = await cog.render_season_page(1, A, "stars", "2026-10")
    assert e.description == "No CWL data recorded for this season."


def finished(coc):
    """The group after its last round, for as long as the game still gives it."""
    coc.group.season, coc.group.state = "2026-12", "ended"
    for w in coc.wars.values():
        w.state = "warEnded"
    return coc


async def every_page(db, monkeypatch, round_coc, group_coc):
    """{page: (title, first line)} of the four round pages, the standings and the group."""
    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    rounds, group = (CWL(NS(db=db, coc=coc)) for coc in (round_coc, group_coc))
    pages = {page: await rounds.render_page(1, "#2QQ", page) for page in V.PAGES}
    pages |= {"stats": await group.render_standings(1, A), "members": await group.render_members(1, A)}
    return {page: (p[0].title, p[0].description.split("\n")[0]) for page, p in pages.items()}


@pytest.mark.parametrize(("when", "new_month"), [((2026, 12, 24, 9), False), ((2027, 1, 1, 9), True)])
async def test_a_finished_cwl_names_its_month_on_every_page(db, monkeypatch, when, new_month):
    at(monkeypatch, *when)
    pages = await every_page(db, monkeypatch, finished(LeagueCoc()), finished(FakeCoc()))
    assert [title for title, _ in pages.values()] == [
        "CWL round 3 vs Them#W5 · December 2026",
        "CWL round 3 lineup vs Them#W5 · December 2026",
        "CWL round 3 matchup vs Them#W5 · December 2026",
        "CWL round 3 attacks vs Them#W5 · December 2026",
        "CWL standings · December 2026",
        "CWL group · December 2026",
    ]
    assert {line == NO_ROUND_YET for _, line in pages.values()} == {new_month}


async def test_a_running_cwl_needs_neither_the_month_nor_the_line(db, monkeypatch):
    at(monkeypatch, 2026, 12, 5, 9)
    pages = await every_page(db, monkeypatch, LeagueCoc(), FakeCoc())
    assert pages["overview"][0] == "CWL round 2 vs Them#W3"
    assert not any("No round of" in line for _, line in pages.values())


async def test_the_war_pages_dont_take_an_old_cwl_for_a_war(db, monkeypatch):
    from clashhero.cogs.war import War

    at(monkeypatch, 2026, 12, 24, 9)
    cog = await cwl_with(db, NO_GROUP["not found"])
    await stored_december(db)

    async def get_current_war(tag):
        return None

    cog.bot.coc.get_current_war = get_current_war
    cog.bot.get_cog = {"CWL": cog}.get
    war = War(cog.bot)
    for page in (war.render_page(1, A, "overview"), war.render_page(1, A, "lineup")):
        with pytest.raises(ResolveError, match="isn't in a war right now"):
            await page
    with pytest.raises(ResolveError, match="isn't in a war right now"):
        await war.render_remaining(1, A, False)


# ------------------------------------------------------------------ /summary cwl-status


async def status_at(db, monkeypatch, when, pine, quartz):
    """The page's lines at this time, with these answers for the two clans' league groups."""
    at(monkeypatch, *when)
    monkeypatch.setattr(summary, "utcnow", seasons.utcnow)
    return await cwl_status(db, pine, quartz)


@pytest.mark.parametrize("answer", SEARCH.values(), ids=SEARCH)
async def test_the_status_page_waits_for_the_group_too(db, monkeypatch, answer):
    head, pine, quartz = await status_at(db, monkeypatch, SIGNUP, answer, answer)
    assert head.endswith("**0** of 2 clans in CWL this season")
    assert (pine, quartz) == ("❌ **Pine** · No group yet", "❌ **Quartz** · No group yet")


@pytest.mark.parametrize("answer", NO_GROUP.values(), ids=NO_GROUP)
async def test_the_status_page_says_who_skips_a_month(db, monkeypatch, answer):
    _, pine, _ = await status_at(db, monkeypatch, (2027, 1, 4, 8), answer, answer)
    assert pine == "❌ **Pine** · Not in CWL"


async def test_the_status_page_still_says_what_it_couldnt_read(db, monkeypatch):
    """A clan that has a round this month isn't searching any more."""
    await stored_round(db, "#2PP", "2027-01", 1, state="preparation")
    answers = gateway_error(), gateway_error()
    _, pine, note, quartz = await status_at(db, monkeypatch, SIGNUP, *answers)
    assert (pine, note) == ("✅ **Pine**", "-# Couldn't be read right now")
    assert quartz == "❌ **Quartz** · No group yet"
