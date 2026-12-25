"""/summary: 🔄 under every page (the same clans and season, read again) and /summary cwl-status
grouped by war league, with each clan's live round."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import coc as coc_lib
import discord
import pytest
from test_autoboards import seed_three, since_lines, tracked_since
from test_war_buttons import click

from clashhero.cogs import cwl
from clashhero.cogs import summary as S
from clashhero.repos import stats
from clashhero.repos import war as war_repo
from clashhero.utils.fmt import ts
from clashhero.utils.seasons import (
    cwl_season_id,
    game_season,
    latest_clan_games,
    previous_game_season,
    season_label,
)

END = "2099-12-08T08:07:42+00:00"  # a battle day still on, whenever the tests run
SEASON = cwl_season_id()


def group(state="inWar", announced=5, total=7):
    rounds = [["#W1", "#W2"]] * announced + [["#0", "#0"]] * (total - announced)
    return NS(state=state, rounds=rounds, number_of_rounds=total, season=SEASON)


def rnd(n, state="warEnded", result="win", end=END):
    return {"cwl_round": n, "state": state, "result": result, "end_time": end}


@pytest.fixture
def mid_month(monkeypatch):
    """Past the days on which a clan can still get a CWL group."""
    now = datetime.now(UTC).replace(day=15)
    for module in (S, cwl):
        monkeypatch.setattr(module, "utcnow", lambda: now)


def test_cwl_status_says_which_round_is_on_battle_day():
    stored = [rnd(1), rnd(2), rnd(3, result="lose"), rnd(4, "inWar", None)]
    spun, text = S.cwl_status_text(group(), stored)
    assert spun is True
    assert text == f"Round 4 battle day · ends {ts(END)} · round 5 in prep · 2 won, 1 lost"


def test_cwl_status_other_states(mid_month):
    assert S.cwl_status_text(None, []) == (False, "Not in CWL this season")
    assert S.cwl_status_text(group("groupNotFound", 0), []) == (False, "Not in CWL this season")
    assert S.cwl_status_text(group("preparation", 1), []) == (True, "Round 1 in preparation")
    over = [rnd(n, result="lose" if n in (2, 5) else "win") for n in range(1, 8)]
    assert S.cwl_status_text(group("ended", 7), over) == (True, "Season over · 5 won, 2 lost")
    last = [rnd(n) for n in range(1, 7)] + [rnd(7, "inWar", None)]
    assert S.cwl_status_text(group("inWar", 7), last)[1].startswith("Round 7 battle day · ends")
    assert S.cwl_status_text("private", []) == (None, "War log private")
    assert S.cwl_status_text("error", []) == (None, "Couldn't be read right now")
    # The stored rounds lag behind the game: what the group says still shows.
    assert S.cwl_status_text(group("inWar", 3), []) == (True, "3 of 7 rounds announced")


def test_cwl_status_groups_clans_by_league_best_first():
    body = S.cwl_status_body(
        [
            ("Harbor", "Crystal League II", True, "Round 7 of 7"),
            ("Juniors", "Unranked", False, "Not in CWL this season"),
            ("Sunflower", "Titan League I", True, "Round 4 battle day"),
            ("Comets", "Champion League III", True, "Season over"),
            ("Thistle", "Champion League III", None, "War log private"),
            ("Maple", "Master League I", True, "Round 7 battle day"),
        ]
    )
    headers = [line for line in body.split("\n") if line.startswith("**")]
    assert headers == [
        "**Titan League I**",
        "**Champion League III**",
        "**Master League I**",
        "**Crystal League II**",
        "**Unranked**",
    ]
    assert "✅ **Sunflower** · Round 4 battle day" in body
    assert "❌ **Juniors** · Not in CWL this season" in body
    assert "⚠️ **Thistle** · War log private" in body
    assert body.index("Comets") < body.index("Thistle")  # by name within a league


def test_summary_refresh_ids_round_trip():
    assert S.summary_id("cwl-status", None, None) == "sm:cwl:-:*"
    assert S.summary_id("donations", "previous", ["#2PP", "#9QQ"]) == "sm:don:p:2PP.9QQ"
    assert S.summary_id("wars", None, ["#2PPPPPPPP"] * 12) is None  # too many clans: no 🔄
    for custom_id in ("sm:cwl:-:*", "sm:don:p:2PP.9QQ", "sm:best:c:*"):
        assert re.fullmatch(S.SUMMARY_TEMPLATE, custom_id)
    assert S.PAGE_CODES.keys() == S.PAGES.keys()


class Groups:
    def __init__(self, groups):
        self.groups = groups

    async def get_league_group(self, tag):
        g = self.groups[tag]
        if isinstance(g, Exception):
            raise g
        return g


async def summary_cog(db, groups):
    bot = NS(db=db, coc=Groups(groups))
    cog = S.Summary(bot)
    bot.get_cog = {"Summary": cog}.get
    return cog


def guild_interaction(db, cog, user=5, runner=5):
    interaction, edited, sent, deferred = click(user, runner)
    interaction.client, interaction.guild_id = cog.bot, 1
    return interaction, edited, sent


async def test_cwl_status_one_clan_failing_doesnt_sink_the_rest(db, mid_month):
    for tag in ("#2PP", "#2QQ", "#2RR"):
        await db.add_guild_clan(1, tag)
    await db.execute(
        "INSERT OR IGNORE INTO clans (clan_tag, name, war_league) VALUES ('#2PP', 'Pine', 'Titan League I')"
    )
    await db.execute(
        "INSERT INTO wars (clan_tag, war_type, cwl_season, cwl_round, state, preparation_start, end_time) "
        "VALUES ('#2PP', 'cwl', ?, 4, 'inWar', 'p', ?)",
        (SEASON, END),
    )
    cog = await summary_cog(
        db,
        {"#2PP": group(), "#2QQ": coc_lib.GatewayError(504, "gateway"), "#2RR": coc_lib.NotFound(404, "nf")},
    )
    interaction, _, _ = guild_interaction(db, cog)
    e, view = await cog.render_page(interaction, "cwl-status", None, None)
    assert "Round 4 battle day" in e.description and "round 5 in prep" in e.description
    assert "Couldn't be read right now" in e.description and "Not in CWL this season" in e.description
    assert [c.custom_id for c in view.children] == ["sm:cwl:-:*"]


async def stored_round(db, tag, season, n, state="warEnded", result=None):
    await db.execute(
        "INSERT INTO wars (clan_tag, war_type, cwl_season, cwl_round, state, result, preparation_start, "
        "end_time) VALUES (?, 'cwl', ?, ?, ?, ?, ?, ?)",
        (tag, season, n, state, result, f"{season}-{n}", END),
    )


async def cwl_status(db, pine, quartz, league=None):
    """The page's lines when these are the two clans' league groups. ``league``: Pine's war league now."""
    groups = {"#2PP": pine, "#2QQ": quartz}
    for tag, name, war_league in (("#2PP", "Pine", league), ("#2QQ", "Quartz", None)):
        await db.add_guild_clan(1, tag)
        await db.execute(
            "INSERT INTO clans (clan_tag, name, war_league, updated_at) VALUES (?, ?, ?, 'x')",
            (tag, name, war_league),
        )
    cog = await summary_cog(db, groups)
    interaction, _, _ = guild_interaction(db, cog)
    e, _ = await cog.render_page(interaction, "cwl-status", None, None)
    return [line for line in e.description.split("\n") if line and "Unranked" not in line]


async def test_cwl_status_each_clan_has_its_own_seasons_record(db, monkeypatch):
    """Around the 1st one clan has spun and another still has last month's group. Both have rounds of
    both months here, so one of them was wrong whichever month was read last."""
    monkeypatch.setattr(S, "cwl_season_id", lambda: "2026-12")
    for tag in ("#2PP", "#2QQ"):
        await stored_round(db, tag, "2026-12", 1, result="win")
        await stored_round(db, tag, "2027-01", 1, result="lose")
    await db.execute(
        "UPDATE wars SET state = 'preparation' WHERE clan_tag = '#2QQ' AND cwl_season = '2027-01'"
    )
    old, new = group("ended", 7), group("preparation", 1)
    old.season, new.season = "2026-12", "2027-01"
    assert (await cwl_status(db, old, new))[1:] == [
        "✅ **Pine** · Season over · 1 won · only round 1 of 7 recorded",
        "✅ **Quartz** · Round 1 in preparation",
    ]


async def test_cwl_status_after_the_season_when_the_game_has_no_group(db, mid_month):
    for n in range(1, 8):
        await stored_round(db, "#2PP", SEASON, n, result="win")
    gone = coc_lib.NotFound(404, "notFound")
    head, played, absent = await cwl_status(db, gone, gone)
    assert head.endswith("**1** of 2 clans in CWL this season")
    assert played == "✅ **Pine** · Season over · 7 won"
    assert absent == "❌ **Quartz** · Not in CWL this season"


def last_months_group():
    g = group("ended", 7)
    g.season = "2026-01"
    return g


@pytest.mark.parametrize(
    ("answer", "recorded", "heading"),
    [
        (group("ended", 7), "Legend League", "Legend League"),
        (coc_lib.NotFound(404, "notFound"), "Legend League", "Legend League"),
        (group("ended", 7), None, "Titan League I"),
        (last_months_group(), "Legend League", "Titan League I"),
    ],
    ids=["over", "group gone", "nothing recorded", "not spun yet"],
)
async def test_cwl_status_a_finished_cwl_stands_under_the_league_it_was_played_in(
    db, mid_month, answer, recorded, heading
):
    """Pine was demoted to Titan League I after it. What it does next it does in its league of now."""
    if recorded:
        for season in (SEASON, "2026-01"):
            await war_repo.record_season_league(db, "#2PP", season, recorded)
    await stored_round(db, "#2PP", SEASON, 7, result="lose")
    lines = await cwl_status(db, answer, None, league="Titan League I")
    pine = next(i for i, line in enumerate(lines) if "**Pine**" in line)
    assert lines[pine - 1].endswith(f"**{heading}**")


def test_cwl_status_without_a_group_on_a_battle_day():
    stored = [rnd(1), rnd(2, "inWar", None)]
    for none in (None, group("groupNotFound", 0)):
        assert S.cwl_status_text(none, stored) == (True, f"Round 2 battle day · ends {ts(END)} · 1 won")
        assert S.cwl_status_text(none, [rnd(1, "preparation", None)])[0] is False


@pytest.mark.parametrize(
    ("name", "row"),
    [
        ("donations", ["0", "0", "Gamma"]),
        ("trophies", ["0", "0", "0", "Gamma"]),
        ("war-results", ["0", "0", "0", "—", "Gamma"]),
        ("clan-games", ["0", "0/6", "0", "Gamma"]),
        ("activity", ["0", "Gamma"]),
    ],
)
async def test_a_clan_without_numbers_has_a_row_too(db, name, row):
    """At the end. It isn't named anywhere else."""
    await seed_three(db, datetime.now(UTC))
    cog = await summary_cog(db, {})
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], name, None, None)
    assert len(table_rows(e, 0)) == 3 and table_rows(e, 0)[-1] == row


@pytest.mark.parametrize("name", ["donations", "trophies", "war-results"])
async def test_a_clan_typed_twice_is_counted_once(db, name):
    await seed_three(db, datetime.now(UTC))
    cog = await summary_cog(db, {})
    once, twice = [
        (await cog.render_page(guild_interaction(db, cog)[0], name, None, tags))[0].description
        for tags in (["#C1"], ["#C1", "#C1"])
    ]
    assert twice == once


@pytest.mark.parametrize("name", ["donations", "trophies", "war-results"])
async def test_a_page_about_hundreds_of_clans(db, name):
    """SQLite takes no more than 500 SELECTs in one query."""
    await seed_three(db, datetime.now(UTC))
    for n in range(500):
        await db.add_guild_clan(1, f"#D{n}")
    cog = await summary_cog(db, {})
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], name, None, None)
    assert "Alpha" in e.description and len(table_rows(e, 0)) > 3


@pytest.mark.parametrize("day", [None, "2026-11-29"])
async def test_the_trophies_of_a_clan_dont_need_a_look_at_every_player(db, day):
    """The table of players grows with every server."""
    queries: list[str] = []
    await db.conn.set_trace_callback(queries.append)
    await stats.clan_trophy_summary(db, ["#C1"], day)
    await db.conn.set_trace_callback(None)
    [query] = queries
    plan = [step["detail"] for step in await db.fetchall(f"EXPLAIN QUERY PLAN {query}")]
    assert any(step.startswith("SEARCH p USING INDEX idx_players_clan") for step in plan), plan


@pytest.mark.parametrize(
    ("page", "kind", "counted"),
    [
        ("war-results", None, "Counted"),
        ("war-results", "friendly", "Counted"),
        ("war-results", "all", "Regular and friendly wars counted"),
        ("war-results", "cwl", None),  # the rounds from before are loaded too
        ("missed-wars", None, "Counted"),
        ("missed-wars", "all", "Regular and friendly wars counted"),
        ("missed-wars", "cwl", None),
        ("activity", None, "Counted"),
        ("clan-games", None, "Counted"),
        ("donations", None, None),  # the game counts the whole season itself
    ],
)
async def test_a_page_says_since_when_a_new_clan_is_counted(db, page, kind, counted):
    await seed_three(db, datetime.now(UTC))
    cog = await summary_cog(db, {})

    async def small_print():
        e, _ = await cog.render_page(guild_interaction(db, cog)[0], page, None, ["#C1"], kind)
        return since_lines(e.description)

    assert await small_print() == []
    added = (latest_clan_games() if page == "clan-games" else game_season()).start + timedelta(hours=9)
    await tracked_since(db, added, "#C1")
    line = f"-# {counted} since {ts(added, 'D')}, when ClashHero started tracking this clan."
    assert await small_print() == ([line] if counted else [])


async def raided(db, tag, start, end, loot):
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, districts_destroyed) "
        "VALUES (?, ?, ?, 'ended', ?, 5)",
        (tag, f"{start}T07:00:00+00:00", f"{end}T07:00:00+00:00", loot),
    )


async def test_capital_compares_the_clans_on_one_weekend(db):
    """On Friday the clans begin their raids hours apart."""
    for tag, name in (("#2PP", "Pine"), ("#2QQ", "Quartz")):
        await db.add_guild_clan(1, tag)
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    e, _ = await cog.render_page(interaction, "capital", None, None)
    assert e.title.endswith("Capital raids")  # none on record
    await raided(db, "#2PP", "2026-10-30", "2026-11-02", 900_000)
    e, _ = await cog.render_page(interaction, "capital", None, None)
    assert table_rows(e, 0)[1] == ["0", "—", "—", "Quartz"]
    assert e.description.endswith("\n-# — = not in this Raid Weekend")
    await raided(db, "#2QQ", "2026-10-30", "2026-11-02", 700_000)
    e, _ = await cog.render_page(interaction, "capital", None, None)
    assert e.title.endswith("Capital raids · Oct 30 – Nov 2") and "Ends" not in e.description
    assert "not in" not in e.description
    assert [row[0] for row in table_rows(e, 0)] == ["900,000", "700,000"]
    await raided(db, "#2PP", "2099-12-25", "2099-12-28", 41_250)
    e, _ = await cog.render_page(interaction, "capital", None, None)
    assert e.title.endswith("Capital raids · Dec 25 – 28")
    assert f"Ends {ts('2099-12-28T07:00:00+00:00')}" in e.description
    assert "⚔️ **0** attacks · **5** districts destroyed" in e.description
    assert table_rows(e, 0) == [["41,250", "0", "0", "Pine"], ["0", "—", "—", "Quartz"]]
    assert e.description.endswith("\n-# — = not in this Raid Weekend yet")


def test_war_pages_carry_the_war_type_in_their_refresh_id():
    assert S.summary_id("war-results", "current", None, "cwl") == "sm:res:c:*:c"
    assert S.summary_id("missed-wars", "previous", ["#2PP"], "all") == "sm:mis:p:2PP:a"
    assert S.summary_id("war-results", "current", None) == "sm:res:c:*"
    assert S.summary_id("donations", "current", None, "cwl") == "sm:don:c:*"  # other pages have no type
    assert S.summary_id("war-results", None, ["#2PPPPPPPP"] * 12, "cwl") is None


async def test_an_old_war_results_button_shows_regular_wars(db):
    await db.add_guild_clan(1, "#2PP")
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    for custom_id, war_type in (
        ("sm:res:c:*", None),
        ("sm:res:c:*:c", "cwl"),
        ("sm:mis:c:2PP:f", "friendly"),
    ):
        button = await S.SummaryRefreshButton.from_custom_id(
            interaction, discord.ui.Button(custom_id=custom_id), re.fullmatch(S.SUMMARY_TEMPLATE, custom_id)
        )
        assert button.war_type == war_type
    e, view = await cog.render_page(interaction, "war-results", "current", None)
    assert e.footer.text.startswith("Regular wars · Wars started in the season")
    assert [c.custom_id for c in view.children] == ["sm:res:c:*"]
    e, view = await cog.render_page(interaction, "war-results", "current", None, "cwl")
    assert e.footer.text.startswith("CWL · ")
    assert [c.custom_id for c in view.children] == ["sm:res:c:*:c"]
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    assert e.footer.text.startswith("Regular wars · Season")
    e, _ = await cog.render_page(interaction, "donations", "current", None)
    assert "Regular wars" not in (e.footer.text or "")


async def ended_war(db, kind, result, minute, missers):
    """An ended war of ``kind`` this season (``minute`` after it starts) in which each of
    ``missers`` used none of their attacks."""
    start = game_season().start + timedelta(minutes=minute)
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, opponent_name, war_type, state, "
        "team_size, attacks_per_member, clan_attacks, result) "
        "VALUES ('#2PP', ?, '#OPP', 'Opp', ?, 'warEnded', 1, ?, 0, ?)",
        (start.isoformat(), kind, 1 if kind == "cwl" else 2, result),
    )
    for pos, name in enumerate(missers, 1):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, 16, ?, 0)",
            (war_id, f"#{name.upper()}", name, pos),
        )


def table_rows(e, n):
    """The rows (split on spaces, header left out) of the ``n``-th table on a page."""
    block = e.description.split("```")[1::2][n]
    return [row.split() for row in block.strip().splitlines()[1:]]


async def test_war_pages_count_only_the_war_type_picked(db):
    await db.add_guild_clan(1, "#2PP")
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    await ended_war(db, "random", "win", 1, ["Rex"])
    await ended_war(db, "cwl", "lose", 2, ["Cleo"])
    await ended_war(db, "friendly", "tie", 3, ["Fay"])
    results = {
        None: ["1", "0", "0"],
        "cwl": ["0", "1", "0"],
        "friendly": ["0", "0", "1"],
        "all": ["1", "1", "1"],
    }
    for kind, wins_losses_ties in results.items():
        e, _ = await cog.render_page(interaction, "war-results", "current", None, kind)
        assert table_rows(e, 0)[0][:3] == wins_losses_ties, kind
    missers = {None: ["Rex"], "cwl": ["Cleo"], "friendly": ["Fay"], "all": ["Fay", "Rex", "Cleo"]}
    for kind, names in missers.items():
        e, _ = await cog.render_page(interaction, "missed-wars", "current", None, kind)
        assert [row[-1] for row in table_rows(e, 1)] == names, kind


def day(moment):
    return f"{moment:%b} {moment.day}"


async def test_pages_with_nothing_to_count_yet_say_what_and_since_when(db):
    """The first days of a season: never bare column heads."""
    await db.add_guild_clan(1, "#2PP")
    await tracked_since(db, previous_game_season().start, "#2PP")
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    since = day(game_season().start)
    season = f"recorded this season (wars started since {since})."
    for page, kind, text in (
        ("donations", None, f"No donations recorded since the season started on {since}."),
        ("activity", None, f"No activity recorded since the season started on {since}."),
        ("best", None, f"Nothing recorded since the season started on {since}."),
        ("war-results", None, f"No regular war results {season}"),
        ("war-results", "cwl", f"No CWL war results {season}"),
        ("missed-wars", "friendly", f"No finished friendly wars {season}"),
        ("missed-wars", "all", f"No finished wars {season}"),
        ("trophies", None, "No members recorded yet."),
        ("capital", None, "No Raid Weekend recorded yet."),
    ):
        e, _ = await cog.render_page(interaction, page, "current", None, kind)
        assert (e.description, e.fields) == (text, []), page
    e, _ = await cog.render_page(interaction, "clan-games", None, None)
    assert e.description.startswith("No Clan Games points yet.\n") and "```" not in e.description
    last = season_label(previous_game_season())
    e, _ = await cog.render_page(interaction, "donations", "previous", None)
    assert e.description == f"No donations recorded in the season {last}."
    e, _ = await cog.render_page(interaction, "missed-wars", "previous", None)
    assert e.description == f"No finished regular wars recorded in the season {last}."


async def test_missed_attacks_when_nobody_missed_or_the_bot_cant_tell(db):
    await db.add_guild_clan(1, "#2PP")
    await tracked_since(db, previous_game_season().start, "#2PP")
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    await ended_war(db, "random", "win", 1, [])
    await db.execute("UPDATE wars SET clan_attacks = 5")  # the bot saw none of them
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    assert "didn't see every attack" in e.description and "No missed" not in e.description
    for minute in (2, 3):
        await ended_war(db, "random", "win", minute, [])
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    season = f"this season (wars started since {day(game_season().start)})"
    assert e.description == (
        f"▲ No missed attacks in **2** finished regular wars {season}.\n"
        "⚠️ **1** more finished war isn't counted: the bot didn't see every attack there, so it can't "
        "tell who missed."
    )
    await db.execute("UPDATE wars SET clan_attacks = 0")  # now it saw them all
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    assert e.description == f"▲ No missed attacks in **3** finished regular wars {season}."


async def test_missed_attacks_name_the_wars_they_leave_out(db):
    await db.add_guild_clan(1, "#2PP")
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    await ended_war(db, "random", "win", 1, ["Rex"])
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    assert e.description.endswith("```")
    for minute in (2, 3):  # no war log told how they ended: a private one
        await ended_war(db, "random", None, minute, ["Ann"])
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    assert [row[-1] for row in table_rows(e, 1)] == ["Rex"]
    assert "```\n⚠️ **2** more finished wars aren't counted: the bot didn't see every" in e.description


async def test_best_leaves_out_what_nobody_has_yet(db):
    await db.add_guild_clan(1, "#2PP")
    cog = await summary_cog(db, {})
    interaction, _, _ = guild_interaction(db, cog)
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) "
        "VALUES (?, '#ANN', '#2PP', 12)",
        (game_season().id,),
    )
    e, _ = await cog.render_page(interaction, "best", "current", None)
    assert [f.name for f in e.fields] == ["Donations"] and not e.description


async def test_summary_refresh_reads_the_page_again(db):
    await db.add_guild_clan(1, "#2PP")
    cog = await summary_cog(db, {})
    interaction, edited, _ = guild_interaction(db, cog)
    button = S.SummaryRefreshButton("wars", None, None)
    await button.callback(interaction)
    [edit] = edited
    assert isinstance(edit["embed"], discord.Embed) and "not in war" in edit["embed"].description
    assert [c.custom_id for c in edit["view"].children] == ["sm:war:-:*"]


def test_last_seasons_group_isnt_this_seasons_cwl():
    """Until a clan searches again, the API still gives last month's ended group."""
    old = group("ended", 7)
    old.season = "2026-11"
    over = [rnd(n) for n in range(1, 8)]
    assert S.cwl_status_text(old, over, "2026-12") == (False, "Not spun yet · last season over")
    this = group("ended", 7)
    this.season = "2026-12"
    assert S.cwl_status_text(this, over, "2026-12")[0] is True


def test_stale_or_missing_stored_rounds():
    """A stored round still marked on after its end isn't on; with no stored round on battle day the
    status says how far the group is, not which round is on."""
    stale = [rnd(1), rnd(2, "inWar", None, end="2026-12-01T08:00:00+00:00")]
    assert S.cwl_status_text(group("inWar", 3), stale)[1] == "3 of 7 rounds announced · 1 won"


def test_cwl_status_names_the_recorded_rounds():
    """The rounds won and lost are those the bot has."""
    late = [rnd(4), rnd(5, result="lose"), rnd(6), rnd(7)]
    assert S.cwl_status_text(group("ended", 7), late) == (
        True,
        "Season over · 3 won, 1 lost · only rounds 4–7 of 7 recorded",
    )
    battle = [rnd(1), rnd(2), rnd(4, "inWar", None)]
    text = S.cwl_status_text(group(), battle)[1]
    assert text.endswith(" · round 5 in prep · 2 won · only rounds 1–2 and 4 of 4 recorded")


async def test_cwl_status_counts_each_clans_own_season(db):
    """At the start of a month some clans have signed up, and the game still gives the others' last CWL."""
    old = group("ended", 7)
    old.season = "2026-01"
    for tag in ("#2PP", "#2QQ"):
        await db.add_guild_clan(1, tag)
        for season, rounds in (("2026-01", range(1, 8)), (SEASON, range(1, 3))):
            for n in rounds:
                await db.execute(
                    "INSERT INTO wars (clan_tag, war_type, cwl_season, cwl_round, state, result, "
                    "preparation_start, end_time) VALUES (?, 'cwl', ?, ?, 'warEnded', 'win', ?, ?)",
                    (tag, season, n, f"{season}-0{n}", f"{season}-0{n + 2}T08:00:00+00:00"),
                )
    cog = await summary_cog(db, {"#2PP": group("inWar", 3), "#2QQ": old})
    interaction, _, _ = guild_interaction(db, cog)
    e, _ = await cog.render_page(interaction, "cwl-status", None, None)
    assert "3 of 7 rounds announced · 2 won\n" in e.description
    assert "Not spun yet · last season over" in e.description


def test_a_refresh_id_must_match_its_template():
    for n in range(80, 101):
        clans = ["#" + "2" * 9] * 20
        custom_id = S.summary_id("clan-games", None, [c[: max(2, n - 80)] for c in clans[:9]])
        if custom_id is not None:
            assert re.fullmatch(S.SUMMARY_TEMPLATE, custom_id), custom_id
    nine = ["#" + "2" * 9] * 9  # "sm:cg:-:" + 9*9 + 8 dots = 97 characters
    assert S.summary_id("clan-games", None, nine) is not None
