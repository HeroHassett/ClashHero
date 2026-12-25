"""The live war and CWL views: hero levels and stars in the lineups, the matchup table, the
Overview · Lineup · Matchup · Attacks · 🔄 buttons, the CWL round menu (and which round each view opens on),
and 🔄 under /war remaining."""

import asyncio
import io
import re
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import aiohttp
import coc as coc_lib
import discord
import pytest
from test_roster_flows import FakeGuild

from clashhero.cogs import _war_views as V
from clashhero.cogs._war_embeds import lineup_embed, matchup_embed, with_notice
from clashhero.services.emojis import EMOJIS
from clashhero.services.snapshots import home_hero_total
from clashhero.utils.resolve import ResolveError

NOW = NS(time=datetime(2026, 12, 5, 9, tzinfo=UTC))
COLOR = discord.Color.blue()


def code_blocks(text: str) -> list[list[str]]:
    assert text.count("```") % 2 == 0, text
    return [b.strip("\n").split("\n") for b in text.split("```")[1::2]]


def side(tag, name, members, stars=0, destruction=0.0, used=0):
    return NS(
        tag=tag,
        name=name,
        badge=None,
        stars=stars,
        destruction=destruction,
        attacks_used=used,
        members=[NS(tag=t, name=n, town_hall=th, map_position=i) for i, (t, n, th) in enumerate(members, 1)],
    )


def make_war(
    state="inWar", attacks=(), *, ours="#2QQ", theirs="#THEM", war_tag=None, stars=(0, 0), us_first=False
):
    us = side(ours, "Us", [("#A", "Alice", 19), ("#B", "Bob", 18)], stars=stars[0])
    them = side(theirs, f"Them{war_tag or ''}", [("#X", "Xeno", 19), ("#Y", "Yan", 19)], stars=stars[1])
    return NS(
        state=state,
        clan=us if us_first else them,  # the API may list either clan first
        opponent=them if us_first else us,
        team_size=2,
        attacks_per_member=1,
        is_cwl=True,
        war_tag=war_tag,
        start_time=NOW,
        end_time=NOW,
        attacks=[NS(attacker_tag=a, defender_tag=d, stars=s) for a, d, s in attacks],
    )


HEROES = {"#A": 510, "#B": 488, "#X": 502, "#Y": 496}


# ------------------------------------------------------------------ hero totals


def test_home_hero_total_leaves_out_the_builder_base():
    heroes = [{"level": 100, "village": "home"}, {"level": 95}, {"level": 35, "village": "builderBase"}]
    raw = {"heroes": heroes}
    assert home_hero_total(NS(_raw_data=raw)) == 195
    heroes = [NS(level=90, is_home_base=True), NS(level=30, is_home_base=False)]
    assert home_hero_total(NS(_raw_data=None, heroes=heroes)) == 90


class Players:
    """coc.get_player: the players it knows; NotFound for the rest (or ``errors[tag]``)."""

    def __init__(self, levels, errors=None):
        self.levels = levels
        self.errors = errors or {}
        self.asked: list[str] = []
        self.gate: asyncio.Event | None = None  # set: hold every fetch until it's opened

    async def get_player(self, tag):
        self.asked.append(tag)
        if self.gate is not None:
            await self.gate.wait()
        if tag in self.errors:
            raise self.errors[tag]
        if tag not in self.levels:
            raise coc_lib.NotFound(404, "notFound")
        return NS(tag=tag, _raw_data={"heroes": [{"level": self.levels[tag], "village": "home"}]})


async def test_hero_totals_are_fetched_once_and_kept(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(V.time, "monotonic", lambda: clock[0])
    coc = Players({"#A": 510, "#B": 488})
    cache = V.HeroTotals(ttl=600)
    assert await cache.get(coc, ["#A", "#B", "#GONE"]) == {"#A": 510, "#B": 488}
    assert await cache.get(coc, ["#A", "#B"]) == {"#A": 510, "#B": 488}
    assert coc.asked == ["#A", "#B", "#GONE"]  # the second view cost no calls
    clock[0] += 601
    coc.levels["#A"] = 515
    assert (await cache.get(coc, ["#A"]))["#A"] == 515


async def test_one_failed_player_does_not_lose_the_others():
    coc = Players({"#A": 510, "#B": 488}, errors={"#B": coc_lib.GatewayError(503, "down")})
    cache = V.HeroTotals()
    assert await cache.get(coc, ["#A", "#B"]) == {"#A": 510}
    coc.asked.clear()
    del coc.errors["#B"]
    assert await cache.get(coc, ["#A", "#B"]) == {"#A": 510, "#B": 488}
    assert coc.asked == ["#B"]  # only the one that failed is asked again


async def test_clicks_at_the_same_time_share_one_fetch():
    coc = Players(HEROES)
    coc.gate = asyncio.Event()
    cache = V.HeroTotals()
    first = asyncio.create_task(cache.get(coc, ["#A", "#B"]))
    second = asyncio.create_task(cache.get(coc, ["#B", "#X"]))
    await asyncio.sleep(0)
    coc.gate.set()
    assert await first == {"#A": 510, "#B": 488}
    assert await second == {"#B": 488, "#X": 502}
    assert sorted(coc.asked) == ["#A", "#B", "#X"]  # #B fetched once for both


async def test_slow_players_are_left_out_after_the_timeout(monkeypatch):
    monkeypatch.setattr(V, "HERO_FETCH_TIMEOUT", 0.01)
    coc = Players(HEROES)
    coc.gate = asyncio.Event()  # never opened
    cache = V.HeroTotals()
    assert await cache.get(coc, ["#A"]) == {}
    assert cache._pending == {}  # nothing left waiting forever


# ------------------------------------------------------------------ lineup and matchup tables


def test_lineup_has_hero_levels_and_the_best_attack_on_every_base():
    # They took 2 stars on our #1; we hit their #2 for 0 stars and left their #1 alone.
    war = make_war(attacks=[("#X", "#A", 2), ("#A", "#Y", 0)])
    e = lineup_embed(war, "#2QQ", COLOR, label="CWL round 2", heroes=HEROES)
    ours, theirs = code_blocks(e.description)
    assert ours[0] == "#  TH  HERO  ★    NAME"
    assert ours[1:] == ["1  19   510  ★★☆  Alice", "2  18   488       Bob"]
    assert theirs[1:] == ["1  19   502       Xeno", "2  19   496  ☆☆☆  Yan"]  # a 0-star hit isn't blank
    heads = [line for line in e.description.split("\n") if "**" in line]
    assert heads[0].endswith("**Us** · 2 players · 👑 **998**")
    assert heads[1].endswith("**Them** · 2 players · 👑 **998**")
    assert e.footer.text == "★ best attack on each base · HERO = hero levels added up"
    assert e.title == "CWL round 2 lineup vs Them"


def test_lineup_in_preparation_has_no_star_column():
    e = lineup_embed(make_war("preparation"), "#2QQ", COLOR, heroes=HEROES)
    assert [b[0] for b in code_blocks(e.description)] == ["#  TH  HERO  NAME"] * 2
    assert e.footer.text == "HERO = hero levels added up"


def test_lineup_with_unknown_heroes_shows_a_dash_and_no_total():
    e = lineup_embed(make_war("preparation"), "#2QQ", COLOR, heroes={"#A": 510})
    ours = code_blocks(e.description)[0]
    assert ours[2] == "2  18     —  Bob"
    assert "👑" not in e.description  # a total missing players would mislead


def test_lineup_without_heroes_keeps_the_old_columns():
    e = lineup_embed(make_war(), "#2QQ", COLOR)
    assert [b[0] for b in code_blocks(e.description)] == ["#  TH  ★  NAME"] * 2
    assert e.footer.text == "★ best attack on each base"


def test_matchup_lines_up_each_position_with_the_hero_gap():
    e = matchup_embed(make_war("preparation"), "#2QQ", COLOR, label="CWL round 3", heroes=HEROES)
    [table] = code_blocks(e.description)
    assert table == [
        "#  TH  HERO      TH  HERO  GAP",
        "1  19   510  vs  19   502   +8",
        "2  18   488  vs  19   496   -8",
    ]
    assert e.title == "CWL round 3 matchup vs Them"
    lines = e.description.split("\n")
    assert lines[0].endswith("**Us** · 👑 **998**") and lines[1].endswith("**Them** · 👑 **998**")
    assert lines[2] == "Even on hero levels"
    assert e.footer.text == "Us on the left · GAP = our hero levels minus theirs"


def test_matchup_says_who_is_ahead_and_marks_unknowns():
    e = matchup_embed(make_war(), "#2QQ", COLOR, heroes={**HEROES, "#X": 400})
    assert "**102** hero levels ahead" in e.description
    e = matchup_embed(make_war(), "#2QQ", COLOR, heroes={"#A": 510, "#X": 502})
    [table] = code_blocks(e.description)
    assert table[2] == "2  18     —  vs  19     —    —"
    assert "ahead" not in e.description and "Even" not in e.description


def test_matchup_without_hero_levels_has_no_columns_of_dashes():
    e = matchup_embed(make_war(), "#2QQ", COLOR, heroes={})
    assert code_blocks(e.description) == [["#  TH      TH", "1  19  vs  19", "2  18  vs  19"]]
    assert "\nHero levels couldn't be read right now. Try 🔄 in a moment.\n" in e.description
    assert e.footer.text == "Us on the left"


@pytest.mark.parametrize(
    ("heroes", "footer"),
    [({}, "Us on the left"), (HEROES, "Us on the left · GAP = our hero levels minus theirs")],
)
def test_matchup_names_our_clan_once_under_a_notice(heroes, footer):
    """The notice takes the clan's line at the top, and this footer has its name already."""
    war = make_war()
    war.opponent.badge = NS(url="https://badge/us.png")
    e = with_notice(matchup_embed(war, "#2QQ", COLOR, heroes=heroes), "⚠️ Round 3 couldn't be loaded")
    assert (e.author.name, e.footer.text) == ("⚠️ Round 3 couldn't be loaded", footer)
    assert e.footer.icon_url == "https://badge/us.png"


def test_a_clan_called_like_a_word_of_the_footer_is_still_named():
    e = discord.Embed().set_author(name="BASE").set_footer(text="BASE = the enemy base attacked")
    assert with_notice(e, "Maintenance").footer.text == "BASE · BASE = the enemy base attacked"


def test_matchup_fits_fifty_a_side():
    war = make_war()
    for s, prefix in ((war.opponent, "#O"), (war.clan, "#T")):
        s.members = [NS(tag=f"{prefix}{i}", name="x", town_hall=19, map_position=i) for i in range(1, 51)]
    heroes = {f"{p}{i}": 500 for p in ("#O", "#T") for i in range(1, 51)}
    e = matchup_embed(war, "#2QQ", COLOR, heroes=heroes)
    assert len(code_blocks(e.description)[0]) == 51 and len(e) <= 6000


# ------------------------------------------------------------------ buttons and the round menu


def ids(view):
    return [c.custom_id for c in view.children]


def test_war_buttons_round_trip():
    view = V.war_page_view("lineup", "#2PP")
    assert ids(view) == [
        "wv:overview:2PP",
        "wv:lineup:2PP",
        "wv:matchup:2PP",
        "wv:attacks:2PP",
        "wv:lineup:2PP:r",
    ]
    labels = [(c.item.label or str(c.item.emoji), c.item.disabled) for c in view.children]
    assert labels == [
        ("Overview", False),
        ("Lineup", True),
        ("Matchup", False),
        ("Attacks", False),
        ("🔄", False),
    ]
    cases = (("wv:matchup:2PP", "matchup", False), ("wv:overview:2PP:r", "overview", True))
    for custom_id, page, refresh in cases:
        m = re.fullmatch(V.WAR_PAGE_TEMPLATE, custom_id)
        assert (m["page"], m["tag"], bool(m["refresh"])) == (page, "2PP", refresh)


def test_remaining_refresh_round_trip():
    [button] = V.remaining_view("#2PP", mention=True).children
    m = re.fullmatch(V.REMAINING_TEMPLATE, button.custom_id)
    assert (button.item.label, str(button.item.emoji), m["tag"], bool(m["mention"])) == (
        None,
        "🔄",
        "2PP",
        True,
    )
    assert not re.fullmatch(V.WAR_PAGE_TEMPLATE, button.custom_id)


def season_wars():
    return [
        (1, make_war("warEnded", war_tag="#W1", stars=(30, 25))),
        (2, make_war("inWar", war_tag="#W3", stars=(17, 20))),
        (3, make_war("preparation", war_tag="#W5")),
    ]


def test_round_menu_describes_every_round():
    options = V.round_options(season_wars(), "#2QQ", shown=3)
    assert [(o.label, o.value, o.default) for o in options] == [
        ("Round 1", "1", False),
        ("Round 2", "2", False),
        ("Round 3", "3", True),
    ]
    assert [o.description for o in options] == [
        "Victory · vs Them#W1 · 30–25",
        "Battle day · Losing · vs Them#W3 · 17–20",
        "Preparation · vs Them#W5",
    ]


def test_the_round_menu_keeps_the_score_after_an_arabic_name():
    """Without the invisible mark behind the name Discord turns the numbers around: 29–39, a defeat."""
    war = make_war("warEnded", stars=(39, 29))
    war.clan.name = "ملوك الحرب"  # the API may list either clan first
    [option] = V.round_options([(1, war)], "#2QQ", shown=1)
    assert option.description == "Victory · vs ملوك الحرب\u200e · 39–29"


def test_the_round_menu_names_a_clan_whose_name_shows_nothing_by_its_tag():
    war = make_war("warEnded", stars=(39, 29))
    war.clan.name = "\u200b"
    [option] = V.round_options([(1, war)], "#2QQ", shown=1)
    assert option.description == "Victory · vs #THEM · 39–29"


def test_clan_menus_name_a_clan_whose_name_shows_nothing_by_its_tag():
    clans = [NS(tag="#2PP", name="\u200b\u2060", members=[])]
    assert [o.label for o in V.roster_options(clans, None)] == ["#2PP"]
    assert [o.label for o in V.clan_options([("#2PP", "\u200b\u2060"), ("#2QQ", "Us")], "#2QQ")] == [
        "#2PP",
        "Us",
    ]


def test_the_round_menu_has_a_sign_for_every_result(monkeypatch):
    names = ("ui_arrow_up", "ui_arrow_down", "ui_draw")
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:{10**18}>" for n in names})
    wars = [(n, make_war("warEnded", stars=s)) for n, s in enumerate([(30, 25), (20, 25), (25, 25)], 1)]
    assert [o.emoji.name for o in V.round_options(wars, "#2QQ", shown=1)] == list(names)


def test_round_menu_names_no_winner_of_a_round_that_ended_unseen(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_arrow_up": f"<:ui_arrow_up:{10**18}>"})
    seen, unseen = (make_war("warEnded", stars=(30, 25)) for _ in range(2))
    unseen.end_unseen = True  # a stored round: the score is from the bot's last look
    options = V.round_options([(1, seen), (2, unseen)], "#2QQ", shown=1)
    assert [o.description for o in options] == [
        "Victory · vs Them · 30–25",
        "War ended · vs Them · last seen 30–25",
    ]
    assert [bool(o.emoji) for o in options] == [True, False]


def test_cwl_view_has_the_pages_and_the_round_menu():
    options = V.round_options(season_wars(), "#2QQ", shown=3)
    view = V.cwl_page_view("matchup", "#2PP", "2026-12", 3, options)
    assert ids(view) == [
        "cv:overview:2PP:2612:3",
        "cv:lineup:2PP:2612:3",
        "cv:matchup:2PP:2612:3",
        "cv:attacks:2PP:2612:3",
        "cv:matchup:2PP:2612:3:r",
        "cs:r:stats:2PP:2612",
        "cv:round:matchup:2PP:2612",
    ]
    rows = [[c.get("label") for c in row["components"]] for row in view.to_components()]
    assert rows == [["Overview", "Lineup", "Matchup", "Attacks", None], ["Standings"], [None]]
    m = re.fullmatch(V.CWL_PAGE_TEMPLATE, "cv:lineup:2PP:2612:3:r")
    assert (m["page"], m["tag"], m["season"], m["round"], bool(m["refresh"])) == (
        "lineup",
        "2PP",
        "2612",
        "3",
        True,
    )
    assert not re.fullmatch(V.CWL_PAGE_TEMPLATE, "cv:round:matchup:2PP:2612")
    assert V.season_from_id("2612") == "2026-12"
    one_round = V.cwl_page_view(
        "overview", "#2PP", "2026-12", 1, V.round_options(season_wars()[:1], "#2QQ", shown=1)
    )
    assert len(one_round.children) == 6  # no menu with a single round to pick


# ------------------------------------------------------------------ the CWL cog


class LeagueCoc(Players):
    """A CWL group of four clans, three rounds in: ours ended, on battle day, in preparation."""

    def __init__(self):
        super().__init__(HEROES)
        self.calls = Counter()
        self.wars = {}
        for _, w in season_wars():
            self.wars[w.war_tag] = w
        for other, state in (("#W2", "warEnded"), ("#W4", "inWar"), ("#W6", "preparation")):
            self.wars[other] = make_war(state, ours="#C3", theirs="#C4", war_tag=other)
        self.group = NS(
            season="2026-12",
            rounds=[["#W1", "#W2"], ["#W3", "#W4"], ["#W5", "#W6"], ["#0", "#0"]],
            clans=[],
            number_of_rounds=7,
        )

        self.war_errors: dict[str, Exception] = {}
        self.group_error: Exception | None = None

    async def get_league_group(self, tag):
        if self.group_error:
            raise self.group_error
        return self.group

    async def get_league_wars(self, tags):
        for t in tags:
            self.calls[t] += 1
            if t in self.war_errors:
                raise self.war_errors[t]
            yield self.wars[t]

    async def get_league_war(self, tag):
        self.calls[tag] += 1
        if tag in self.war_errors:
            raise self.war_errors[tag]
        return self.wars[tag]


@pytest.fixture
def cwl_cog(db, monkeypatch):
    from clashhero.cogs.cwl import CWL

    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    coc = LeagueCoc()
    return CWL(NS(db=db, coc=coc)), coc


async def test_overview_opens_on_battle_day_and_the_lineup_on_preparation(cwl_cog):
    cog, _ = cwl_cog
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 2 vs Them#W3"
    assert view.children[-1].item.options[1].default  # round 2 ticked in the menu
    e, view = await cog.render_page(1, "#2QQ", "lineup")
    assert e.title == "CWL round 3 lineup vs Them#W5"
    assert "HERO" in e.description and ids(view)[1] == "cv:lineup:2QQ:2612:3"
    assert e.timestamp is not None  # when the page was read: 🔄 shows it changing
    e, _ = await cog.render_page(1, "#2QQ", "matchup", 1)
    assert e.title == "CWL round 1 matchup vs Them#W1"


async def test_a_round_that_has_not_started_says_which_have(cwl_cog):
    cog, _ = cwl_cog
    with pytest.raises(ResolveError, match="Round 5 hasn't started yet. Rounds so far: 1–3."):
        await cog.render_page(1, "#2QQ", "overview", 5)


@pytest.mark.parametrize(("state", "word"), [("inWar", "has"), ("ended", "had")])
async def test_a_round_beyond_the_last_says_how_many_there_are(cwl_cog, state, word):
    """A group of six clans plays five rounds."""
    cog, coc = cwl_cog
    coc.group.number_of_rounds, coc.group.state = 5, state
    with pytest.raises(ResolveError) as raised:
        await cog.render_page(1, "#2QQ", "overview", 6)
    assert str(raised.value) == f"This CWL {word} 5 rounds."
    with pytest.raises(ResolveError, match="Round 5 hasn't started yet"):
        await cog.render_page(1, "#2QQ", "overview", 5)


async def test_ended_rounds_and_our_war_tags_are_remembered(cwl_cog):
    cog, coc = cwl_cog
    await cog.render_page(1, "#2QQ", "overview")
    assert coc.calls == Counter({t: 1 for t in ("#W1", "#W2", "#W3", "#W4", "#W5", "#W6")})
    coc.calls.clear()
    await cog.render_page(1, "#2QQ", "overview")
    assert coc.calls == Counter({"#W3": 1, "#W5": 1})  # only our rounds that can still change


async def test_a_round_that_fails_to_load_does_not_break_the_others(cwl_cog):
    cog, coc = cwl_cog
    coc.war_errors["#W1"] = coc_lib.GatewayError(503, "down")
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 2 vs Them#W3"
    assert [o.value for o in view.children[-1].item.options] == ["2", "3"]  # round 1 left out
    assert e.author.name == "Us"  # the round to show loaded: no notice above it
    with pytest.raises(ResolveError, match="Couldn't load round 1"):
        await cog.render_page(1, "#2QQ", "overview", 1)  # not "hasn't started"


async def store_round(db, round_no, war_tag, *, opponent, state="inWar", season="2026-12"):
    """A CWL round of ours as the collector stored it."""
    await db.execute(
        "INSERT INTO wars (clan_tag, clan_name, opponent_tag, opponent_name, war_type, war_tag, cwl_season, "
        "cwl_round, state, team_size, attacks_per_member, preparation_start, start_time, end_time) "
        "VALUES ('#2QQ', 'Us', '#THEM', ?, 'cwl', ?, ?, ?, ?, 2, 1, ?, ?, ?)",
        (opponent, war_tag, season, round_no, state, f"{season}-0{round_no}T08:00:00+00:00",
         f"{season}-0{round_no + 1}T08:00:00+00:00", f"{season}-0{round_no + 2}T08:00:00+00:00"),
    )  # fmt: skip


NOT_LOADED = [
    coc_lib.NotFound(404, "notFound"),
    coc_lib.Maintenance(503, "inMaintenance"),
    coc_lib.GatewayError(504, "gateway"),
    aiohttp.ClientConnectionError("dropped"),
]


@pytest.mark.parametrize("error", NOT_LOADED, ids=lambda e: type(e).__name__)
async def test_a_current_round_that_doesnt_load_is_named_over_the_one_before(cwl_cog, error):
    cog, coc = cwl_cog
    for known in (False, True):  # whether our war's tag is remembered from an earlier look
        if known:
            coc.war_errors.clear()
            await cog.render_page(1, "#2QQ", "overview")
        coc.war_errors["#W3"] = error
        e, _ = await cog.render_page(1, "#2QQ", "overview")
        assert e.title == "CWL round 1 vs Them#W1"
        assert e.author.name == (
            "⚠️ Round 2 couldn't be loaded right now, so this is round 1. Try again in a minute."
        )
        assert "Us" in e.footer.text  # the clan moves down, as under every notice


async def test_a_current_round_that_doesnt_load_shows_the_bots_copy_of_it(cwl_cog):
    cog, coc = cwl_cog
    await store_round(cog.db, 2, "#W3", opponent="Rivals")
    coc.war_errors["#W3"] = coc_lib.NotFound(404, "notFound")
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 2 vs Rivals"
    assert e.author.name == "⚠️ The Clash of Clans API didn't answer: shown from the bot's records"
    assert [o.value for o in view.children[-1].item.options] == ["1", "2", "3"]
    e, _ = await cog.render_page(1, "#2QQ", "overview", 1)
    assert e.author.name == "Us"  # round 1 loaded


async def test_a_stored_round_of_another_cwl_isnt_shown_for_one_that_doesnt_load(cwl_cog):
    """The game held two CWLs in one month before: same season, same round, another war."""
    cog, coc = cwl_cog
    await store_round(cog.db, 2, "#OLD", opponent="First CWL")
    coc.war_errors["#W3"] = coc_lib.NotFound(404, "notFound")
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 1 vs Them#W1"


async def test_a_next_round_that_doesnt_load_is_named_over_the_lineup(cwl_cog):
    cog, coc = cwl_cog
    coc.war_errors["#W5"] = coc_lib.NotFound(404, "notFound")
    for page in ("lineup", "matchup"):
        e, _ = await cog.render_page(1, "#2QQ", page)
        assert e.title.startswith(f"CWL round 2 {page}")
        assert e.author.name.startswith("⚠️ Round 3 couldn't be loaded right now, so this is round 2.")
    e, _ = await cog.render_page(1, "#2QQ", "lineup", 2)
    assert e.author.name == "Us"  # round 2 is the one that was picked
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.author.name == "Us"  # on battle day: the next round can only be in preparation


async def test_two_rounds_that_dont_load_are_both_named(cwl_cog):
    cog, coc = cwl_cog
    for tag in ("#W3", "#W5"):
        coc.war_errors[tag] = coc_lib.NotFound(404, "notFound")
    e, _ = await cog.render_page(1, "#2QQ", "lineup")
    assert e.author.name.startswith("⚠️ Rounds 2 and 3 couldn't be loaded right now, so this is round 1.")


async def test_a_missing_round_is_named_over_the_bots_copy_of_the_one_before(cwl_cog):
    """That this isn't the round that's on matters more than where the copy comes from."""
    cog, coc = cwl_cog
    await store_round(cog.db, 1, "#W1", opponent="First", state="warEnded")
    for tag in ("#W1", "#W3"):
        coc.war_errors[tag] = coc_lib.GatewayError(504, "gateway")
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 1 vs First"
    assert e.author.name.startswith("⚠️ Round 2 couldn't be loaded right now, so this is round 1.")


async def test_a_round_without_an_opponent_isnt_called_one_that_doesnt_load(cwl_cog):
    """In a group with an odd number of clans one of them sits out each round."""
    cog, coc = cwl_cog
    coc.wars["#W3"] = make_war("inWar", ours="#C5", theirs="#C6", war_tag="#W3")
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 1 vs Them#W1" and e.author.name == "Us"
    assert [o.value for o in view.children[-1].item.options] == ["1", "3"]
    with pytest.raises(ResolveError, match="This clan has no opponent in CWL round 2."):
        await cog.render_page(1, "#2QQ", "overview", 2)
    coc.war_errors["#W4"] = coc_lib.NotFound(404, "notFound")  # it can be that one
    with pytest.raises(ResolveError, match="Couldn't load round 2"):
        await cog.render_page(1, "#2QQ", "overview", 2)


async def test_a_second_cwl_in_the_same_month_shows_its_own_rounds(cwl_cog):
    """The game held one in June 2026: same month, same round numbers, other wars."""
    cog, coc = cwl_cog
    await cog.render_page(1, "#2QQ", "overview")
    coc.group.season = "2026-12-17"
    coc.group.rounds = [["#N1", "#N2"], ["#0", "#0"]]
    coc.wars["#N1"] = make_war("preparation", war_tag="#N1")
    coc.wars["#N2"] = make_war("preparation", ours="#C3", theirs="#C4", war_tag="#N2")
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 1 vs Them#N1"


async def test_a_round_that_ends_between_views_shows_its_result(cwl_cog):
    cog, coc = cwl_cog
    await cog.render_page(1, "#2QQ", "overview", 2)
    coc.wars["#W3"].state = "warEnded"
    e, _ = await cog.render_page(1, "#2QQ", "overview", 2)
    assert "**Defeat**" in e.description  # refetched, not an old copy
    coc.calls.clear()
    await cog.render_page(1, "#2QQ", "overview", 2)
    assert coc.calls["#W3"] == 0  # finished now, so remembered


async def test_our_clan_listed_first_by_the_api(cwl_cog):
    cog, coc = cwl_cog
    coc.wars["#W3"] = make_war("inWar", war_tag="#W3", stars=(17, 20), us_first=True)
    e, view = await cog.render_page(1, "#2QQ", "matchup", 2)
    assert e.author.name == "Us" and e.title == "CWL round 2 matchup vs Them#W3"
    assert "Battle day · Losing · vs Them#W3 · 17–20" in [
        o.description for o in view.children[-1].item.options
    ]


async def test_an_old_season_message_says_the_season_is_over(cwl_cog):
    cog, coc = cwl_cog
    with pytest.raises(ResolveError, match="from the November 2026 CWL season, which is over"):
        await cog.render_page(1, "#2QQ", "overview", 2, season="2026-11")
    coc.group_error = coc_lib.NotFound(404, "notFound")  # the group is gone after the season
    with pytest.raises(ResolveError, match="from the November 2026 CWL season, which is over"):
        await cog.render_page(1, "#2QQ", "overview", 2, season="2026-11")


async def test_without_hero_levels_the_lineup_drops_the_column(cwl_cog):
    cog, coc = cwl_cog
    coc.levels = {}
    e, _ = await cog.render_page(1, "#2QQ", "lineup")
    assert "HERO" not in e.description and "HERO" not in (e.footer.text or "")
    e, _ = await cog.render_page(1, "#2QQ", "matchup")
    assert "Hero levels couldn't be read right now" in e.description


async def test_buttons_and_the_menu_show_the_round_they_name(cwl_cog):
    cog, _ = cwl_cog
    shown = []

    async def render_page(guild_id, tag, page, round_no=None, season=None):
        shown.append((tag, page, round_no, season))
        return discord.Embed(title=page), discord.ui.View()

    cog.render_page = render_page
    bot = NS(get_cog=lambda name: cog if name == "CWL" else None)
    interaction, edited, _, _ = click(5, runner=5)
    interaction.client, interaction.guild_id, interaction.data = bot, 1, {"values": ["1"]}

    match = re.fullmatch(V.CWL_PAGE_TEMPLATE, "cv:matchup:2QQ:2612:3:r")
    button = await V.CwlPageButton.from_custom_id(interaction, None, match)
    await button.callback(interaction)
    item = discord.ui.Select(custom_id="cv:round:lineup:2QQ:2612", options=[discord.SelectOption(label="1")])
    menu = await V.CwlRoundSelect.from_custom_id(
        interaction, item, re.fullmatch(V.CWL_ROUND_TEMPLATE, item.custom_id)
    )
    await menu.callback(interaction)
    assert shown == [("#2QQ", "matchup", 3, "2026-12"), ("#2QQ", "lineup", 1, "2026-12")]
    assert [e["embed"].title for e in edited] == ["matchup", "lineup"]


async def test_cwl_lineup_command_sends_the_view(cwl_cog):
    from clashhero.cogs.cwl import CWL

    cog, _ = cwl_cog
    sent = []

    async def send(**kwargs):
        sent.append(kwargs)

    async def defer(**kwargs):
        pass

    interaction = NS(
        client=cog.bot,
        guild_id=1,
        channel_id=10,
        user=NS(id=5),
        response=NS(defer=defer),
        followup=NS(send=send),
    )
    await CWL.lineup.callback(cog, interaction, "#2QQ", None)
    [msg] = sent
    assert msg["embed"].title == "CWL round 3 lineup vs Them#W5"
    assert isinstance(msg["view"], discord.ui.View)


# ------------------------------------------------------------------ clicks


def click(user, runner):
    edited, sent, deferred = [], [], {}

    async def defer(**kwargs):
        deferred.update(kwargs)

    async def edit(**kwargs):
        edited.append(kwargs)

    async def send(**kwargs):
        sent.append(kwargs)

    message = NS(flags=NS(ephemeral=False), embeds=[], interaction_metadata=NS(user=NS(id=runner)))
    interaction = NS(
        user=NS(id=user),
        message=message,
        response=NS(defer=defer, is_done=lambda: True),
        edit_original_response=edit,
        followup=NS(send=send),
    )
    return interaction, edited, sent, deferred


async def test_the_runner_changes_the_message_and_old_pings_are_cleared():
    interaction, edited, sent, _ = click(1, runner=1)
    e = discord.Embed(title="x")

    async def render():
        return e, discord.ui.View()

    await V.answer_click(interaction, render)
    assert sent == [] and edited[0]["embed"] is e
    assert edited[0]["content"] is None  # a refreshed /war remaining doesn't keep the old pings
    assert edited[0]["allowed_mentions"].users is False


async def test_others_get_a_private_copy():
    interaction, edited, sent, deferred = click(2, runner=1)

    async def render():
        return discord.Embed(title="x"), discord.ui.View()

    await V.answer_click(interaction, render)
    assert edited == [] and sent[0]["ephemeral"] is True
    assert deferred == {"ephemeral": True, "thinking": True}


async def test_a_page_may_have_several_embeds():
    embeds = [discord.Embed(title="1/2"), discord.Embed(title="2/2")]

    async def render():
        return embeds, discord.ui.View()

    own, edited, _, _ = click(1, runner=1)
    await V.answer_click(own, render)
    assert edited[0]["embeds"] == embeds and edited[0]["content"] is None and "embed" not in edited[0]
    other, _, sent, _ = click(2, runner=1)
    await V.answer_click(other, render)
    assert sent[0]["embeds"] == embeds and sent[0]["ephemeral"] is True and "embed" not in sent[0]


async def test_a_page_may_be_a_text_above_a_picture():
    picture = discord.File(io.BytesIO(b"png"), "x.png")

    async def render():
        return "Busiest at 8 PM", discord.ui.View(), [picture]

    own, edited, _, _ = click(1, runner=1)
    await V.answer_click(own, render)
    assert edited[0]["content"] == "Busiest at 8 PM" and edited[0]["attachments"] == [picture]
    assert edited[0]["embeds"] == []  # when the message had one
    other, _, sent, _ = click(2, runner=1)
    await V.answer_click(other, render)
    assert sent[0]["content"] == "Busiest at 8 PM" and sent[0]["files"] == [picture]


# ------------------------------------------------------------------ the war cog


class WarCoc(Players):
    def __init__(self, war):
        super().__init__(HEROES)
        self.war = war

    async def get_current_war(self, tag):
        return self.war


def regular_war():
    w = make_war(attacks=[("#A", "#X", 3)])
    w.is_cwl, w.attacks_per_member = False, 2
    w.opponent.attacks = [NS(attacker_tag="#A")]  # Alice has 1 attack left, Bob 2
    return w


async def test_war_pages_carry_the_buttons(db, monkeypatch):
    from clashhero.cogs.war import War

    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    cog = War(NS(db=db, coc=WarCoc(regular_war())))
    e, view = await cog.render_page(1, "#2QQ", "matchup")
    assert e.title == "War matchup vs Them" and "+8" in e.description
    assert ids(view) == [
        "wv:overview:2QQ",
        "wv:lineup:2QQ",
        "wv:matchup:2QQ",
        "wv:attacks:2QQ",
        "wv:matchup:2QQ:r",
    ]
    e, _ = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "War vs Them"


async def test_war_pages_during_cwl_are_the_round_pages(db, monkeypatch):
    """/war current and /war lineup during CWL show the round's own pages: its number, the round
    menu, and the lineup of the round in preparation (the next opponent)."""
    from clashhero.cogs.cwl import CWL
    from clashhero.cogs.war import War

    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    coc = LeagueCoc()
    coc.get_current_war = lambda tag: asyncio.sleep(0, coc.wars["#W3"])  # the round on battle day
    bot = NS(db=db, coc=coc)
    cogs = {"CWL": CWL(bot)}
    bot.get_cog = cogs.get
    cog = War(bot)
    e, view = await cog.render_page(1, "#2QQ", "overview")
    assert e.title == "CWL round 2 vs Them#W3"
    assert ids(view)[:5] == [
        "cv:overview:2QQ:2612:2",
        "cv:lineup:2QQ:2612:2",
        "cv:matchup:2QQ:2612:2",
        "cv:attacks:2QQ:2612:2",
        "cv:overview:2QQ:2612:2:r",
    ]
    assert view.children[-1].item.options[1].default  # the round menu, round 2 ticked
    e, view = await cog.render_page(1, "#2QQ", "lineup")
    assert e.title == "CWL round 3 lineup vs Them#W5"
    assert ids(view)[3] == "cv:attacks:2QQ:2612:2"  # its attacks: the round on battle day


async def test_war_lineup_on_round_one_preparation_day_shows_the_cwl_round(db, monkeypatch):
    """coc.py has no current war while round 1 is in preparation: the CWL pages still show it."""
    from clashhero.cogs.cwl import CWL
    from clashhero.cogs.war import War

    monkeypatch.setattr(V, "HEROES", V.HeroTotals())
    coc = LeagueCoc()
    coc.get_current_war = lambda tag: asyncio.sleep(0, None)
    coc.group.rounds = [["#W5", "#W6"], ["#0", "#0"]]  # round 1 in preparation
    bot = NS(db=db, coc=coc)
    bot.get_cog = {"CWL": CWL(bot)}.get
    e, _ = await War(bot).render_page(1, "#2QQ", "lineup")
    assert e.title == "CWL round 1 lineup vs Them#W5"
    coc.war_errors = dict.fromkeys(coc.wars, coc_lib.NotFound(404, "notFound"))
    with pytest.raises(ResolveError, match="Couldn't load this clan's CWL rounds"):  # it is in a war
        await War(bot).render_page(1, "#2QQ", "lineup")
    coc.group_error = coc_lib.NotFound(404, "notFound")  # not in CWL either: the war error stands
    with pytest.raises(ResolveError, match="isn't in a war right now"):
        await War(bot).render_page(1, "#2QQ", "lineup")


async def test_remaining_mentions_nobody_who_isnt_on_the_server(db):
    from clashhero.cogs.war import War

    await db.link_player("#B", 77)
    elsewhere = FakeGuild(without=[77])
    cog = War(NS(db=db, coc=WarCoc(regular_war()), get_guild=lambda gid: elsewhere))
    above, e, _ = await cog.render_remaining(1, "#2QQ", mention=True)
    assert above == [
        "None of them have a linked Discord account on this server, so nobody was pinged."  # as /inactive
    ]
    assert "Bob" in e.description and "<@" not in e.description


async def test_remaining_refresh_shows_who_is_left_without_pinging_again(db):
    from clashhero.cogs.war import War

    await db.link_player("#B", 77)
    cog = War(NS(db=db, coc=WarCoc(regular_war()), get_guild=lambda gid: FakeGuild(gid)))
    above, e, view = await cog.render_remaining(1, "#2QQ", mention=True)
    assert above == ["<@77>", "(1 more not linked)"] and "Bob <@77>" in e.description
    assert ids(view) == ["wv:left:2QQ:m", "wv:atk:2QQ"]
    interaction, edited, _, _ = click(5, runner=5)
    interaction.client = cog.bot
    interaction.guild_id = 1
    button = V.RemainingRefreshButton("#2QQ", mention=True)
    cog.bot.get_cog = lambda name: cog
    await button.callback(interaction)
    [edit] = edited
    assert edit["content"] is None and "Bob <@77>" in edit["embed"].description
    assert edit["allowed_mentions"].users is False
