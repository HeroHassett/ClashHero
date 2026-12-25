"""The CWL pages of a clan the game gives no league group for: it isn't in a CWL, or the game is still
looking for its opponents."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS

import coc
import pytest
from coc.wars import ClanWarLeagueGroup
from test_api_outage import gateway_error
from test_cwl import A, fake_interaction
from test_cwl_season_views import add_round, at, clicker, errors_to
from test_summary_views import cwl_status, stored_round

from clashhero.cogs import _war_views as V
from clashhero.cogs import summary
from clashhero.cogs.cwl import CWL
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
    assert pine == "❌ **Pine** · Not in CWL this season"


async def test_the_status_page_still_says_what_it_couldnt_read(db, monkeypatch):
    """A clan that has a round this month isn't searching any more."""
    await stored_round(db, "#2PP", "2027-01", 1, state="preparation")
    answers = gateway_error(), gateway_error()
    _, pine, quartz = await status_at(db, monkeypatch, SIGNUP, *answers)
    assert (pine, quartz) == ("⚠️ **Pine** · Couldn't be read right now", "❌ **Quartz** · No group yet")
