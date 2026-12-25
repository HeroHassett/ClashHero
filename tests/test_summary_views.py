"""/summary: 🔄 under every page (the same clans and season, read again) and /summary cwl-status
grouped by war league, with each clan's live round."""

import asyncio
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
from clashhero.cogs._war_views import SeasonMissedButton
from clashhero.repos import stats
from clashhero.repos import war as war_repo
from clashhero.utils import seasons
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


def rnd(n, state="warEnded", result="win", end=END, total=None):
    """A stored round; ``total``: how many rounds that CWL has, where the bot noted it."""
    return {"cwl_round": n, "state": state, "result": result, "end_time": end, "cwl_round_count": total}


def nb(text):
    """``text`` as one word that no line breaks apart."""
    return text.replace(" ", "\u00a0")


@pytest.fixture
def mid_month(monkeypatch):
    """Past the days on which a clan can still get a CWL group."""
    now = datetime.now(UTC).replace(day=15)
    for module in (S, cwl):
        monkeypatch.setattr(module, "utcnow", lambda: now)


def test_cwl_status_says_which_round_is_on_battle_day():
    stored = [rnd(1), rnd(2), rnd(3, result="lose"), rnd(4, "inWar", None)]
    assert S.cwl_status_text(group(), stored) == (
        True,
        f"{nb('2 won')}, {nb('1 lost')}",
        f"Round 4 ends {ts(END)} · {nb('round 5 in prep')}",
        "",
    )


def test_cwl_status_on_the_last_battle_day():
    last = [rnd(n) for n in range(1, 7)] + [rnd(7, "inWar", None)]
    assert S.cwl_status_text(group("inWar", 7), last) == (True, nb("6 won"), f"Round 7 ends {ts(END)}", "")


def test_cwl_status_other_states(mid_month):
    assert S.cwl_status_text(None, []) == (False, "Not in CWL", "", "")
    assert S.cwl_status_text(group("groupNotFound", 0), []) == (False, "Not in CWL", "", "")
    assert S.cwl_status_text(group("preparation", 1), []) == (True, "", "Round 1 in preparation", "")
    over = [rnd(n, result="lose" if n in (2, 5) else "win") for n in range(1, 8)]
    record = f"{nb('5 won')}, {nb('2 lost')}"
    assert S.cwl_status_text(group("ended", 7), over) == (True, record, "Season over", "")
    # The stored rounds lag behind the game: what the group says still shows.
    assert S.cwl_status_text(group("inWar", 3), []) == (True, "", "3 of 7 rounds announced", "")


def test_a_clan_that_cant_be_read_is_only_unknown_without_stored_rounds():
    """The rounds say that it's in CWL, how it's doing and until when its round goes on."""
    assert S.cwl_status_text("private", []) == (None, "War log private", "", "")
    assert S.cwl_status_text("error", []) == (None, "Couldn't be read right now", "", "")
    battle = [rnd(1), rnd(2, result="lose"), rnd(3, "inWar", None), rnd(4, "preparation", None)]
    assert S.cwl_status_text("error", battle) == (
        True,
        f"{nb('1 won')}, {nb('1 lost')}",
        f"Round 3 ends {ts(END)} · {nb('round 4 in prep')}",
        "Couldn't be read right now",
    )
    # Its end has passed, and the bot doesn't know what came after it.
    late = [rnd(1), rnd(2, "inWar", None, end="2026-12-01T08:00:00+00:00")]
    assert S.cwl_status_text("private", [*late, rnd(3, "preparation", None)]) == (
        True,
        nb("1 won"),
        "",
        "War log private",
    )


def test_a_finished_cwl_is_known_even_when_the_clan_cant_be_read():
    ended = "2026-12-09T08:00:00+00:00"
    over = [rnd(n, end=ended) for n in range(1, 8)]
    for unread in ("private", "error"):
        assert S.cwl_status_text(unread, over) == (True, nb("7 won"), "Season over", "")
    assert S.cwl_status_text("error", over[3:]) == (
        True,
        nb("4 won"),
        "Season over",
        "Only rounds 4–7 of 7 recorded",
    )


def test_no_round_is_missing_from_a_cwl_of_five():
    """A group of six clans has five rounds, which the bot has noted when the game gives no group."""
    five = [rnd(n, end="2026-12-07T08:00:00+00:00", total=5) for n in range(1, 6)]
    for gone in (None, "error"):
        assert S.cwl_status_text(gone, five) == (True, nb("5 won"), "Season over", "")


LIVE = S.CwlStatus(True, "3 won, 1 lost", "Round 5 ends soon")
OVER = S.CwlStatus(True, "5 won", "Season over", "Only rounds 3–7 of 7 recorded")
OUT = S.CwlStatus(False, "Not in CWL")
UNREAD = S.CwlStatus(None, "Couldn't be read right now")
UNKNOWN = "**1** couldn't be read"


def cwl_lines(*clans):
    """The page's lines for clans in the same league, without its heading."""
    body = S.cwl_status_body([(name, "Unranked", status) for name, status in clans])
    return [line for line in body.split("\n") if line and line != "**Unranked**"]


def test_cwl_status_groups_clans_by_league_best_first():
    body = S.cwl_status_body(
        [
            ("Harbor", "Crystal League II", LIVE),
            ("Juniors", "Unranked", OUT),
            ("Sunflower", "Titan League I", LIVE),
            ("Comets", "Champion League III", OVER),
            ("Thistle", "Champion League III", S.CwlStatus(None, "War log private")),
            ("Maple", "Master League I", LIVE),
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
    assert body.index("Comets") < body.index("Thistle")  # by name within a league


def test_cwl_status_a_clan_takes_two_short_lines():
    """The record behind the name, the round that is on below it: one line of both breaks on a phone."""
    assert cwl_lines(("Maple", LIVE), ("Quartz", OUT)) == [
        "🏆 **1** of 2 clans in CWL this season",
        "✅ **Maple** · 3 won, 1 lost",
        "Round 5 ends soon",
        "❌ **Quartz** · Not in CWL",
    ]
    assert cwl_lines(("Maple", S.CwlStatus(True, "", "Round 1 in preparation")))[1:] == [
        "✅ **Maple**",
        "Round 1 in preparation",
    ]


def test_cwl_status_says_once_that_the_season_is_over():
    assert cwl_lines(
        ("Comets", OVER), ("Maple", S.CwlStatus(True, "7 won", "Season over")), ("Rust", OUT)
    ) == [
        "🏆 Season over · **2** of 3 clans played",
        "✅ **Comets** · 5 won",
        "-# Only rounds 3–7 of 7 recorded",
        "✅ **Maple** · 7 won",
        "❌ **Rust** · Not in CWL",
    ]


def test_cwl_status_while_only_some_have_finished():
    assert cwl_lines(("Comets", OVER), ("Maple", LIVE)) == [
        "🏆 **2** of 2 clans in CWL this season",
        "✅ **Comets** · 5 won",
        "Season over",
        "-# Only rounds 3–7 of 7 recorded",
        "✅ **Maple** · 3 won, 1 lost",
        "Round 5 ends soon",
    ]


def test_cwl_status_a_clan_it_doesnt_know_about_isnt_counted_as_out():
    for head, *clans in (
        ("**2** of 2 clans in CWL this season", LIVE, LIVE, UNREAD),
        ("Season over · **1** of 1 clan played", OVER, UNREAD),
        ("**0** of 1 clan in CWL this season", OUT, UNREAD),
    ):
        assert cwl_lines(*zip("ABC", clans, strict=False))[0] == f"🏆 {head} · {nb(UNKNOWN)}"


def test_cwl_status_when_no_clan_can_be_read():
    """The first line says it for all of them."""
    private = S.CwlStatus(None, "War log private")
    assert cwl_lines(("Maple", UNREAD), ("Rust", UNREAD), ("Zinnia", private)) == [
        "⚠️ The clans couldn't be read right now.",
        "⚠️ **Maple**",
        "⚠️ **Rust**",
        "⚠️ **Zinnia** · War log private",
    ]
    assert cwl_lines(("Maple", UNREAD))[0] == "⚠️ The clan couldn't be read right now."


def test_cwl_status_when_every_war_log_is_private():
    """Trying again later wouldn't help."""
    private = S.CwlStatus(None, "War log private")
    assert cwl_lines(("Maple", private)) == ["⚠️ The war log is private.", "⚠️ **Maple**"]
    assert cwl_lines(("Maple", private), ("Rust", private)) == [
        "⚠️ The war logs are private.",
        "⚠️ **Maple**",
        "⚠️ **Rust**",
    ]


@pytest.mark.parametrize(
    ("note", "said"),
    [
        ("Couldn't be read right now", "The clans couldn't be read right now."),
        ("War log private", "The war logs are private."),
        ("Only rounds 3–7 of 7 recorded", "Only rounds 3–7 of 7 recorded"),
    ],
)
def test_cwl_status_says_once_what_it_doesnt_know_about_any_clan(note, said):
    noted = LIVE._replace(note=note)
    first, *rest = cwl_lines(("Maple", noted), ("Rust", noted))
    assert first == "🏆 **2** of 2 clans in CWL this season" and rest[0] == f"-# {said}"
    assert rest[1:] == [
        "✅ **Maple** · 3 won, 1 lost",
        "Round 5 ends soon",
        "✅ **Rust** · 3 won, 1 lost",
        "Round 5 ends soon",
    ]
    assert cwl_lines(("Maple", noted), ("Rust", LIVE))[3] == f"-# {note}"  # below Maple's round
    assert cwl_lines(("Maple", noted))[-1] == f"-# {note}"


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


def ids(view):
    return [c.custom_id for c in view.children]


def guild_interaction(db, cog, user=5, runner=5):
    interaction, edited, sent, deferred = click(user, runner)
    interaction.client, interaction.guild_id = cog.bot, 1
    return interaction, edited, sent


async def test_cwl_status_doesnt_wait_long_while_opponents_may_be_looked_for(db, monkeypatch):
    """Such a request times out, and the library repeats it for half a minute."""
    for module in (S, cwl, seasons):
        monkeypatch.setattr(module, "utcnow", lambda: datetime(2027, 1, 1, 9, 30, tzinfo=UTC))
    monkeypatch.setattr(cwl, "ANSWER_SECONDS", 0.01, raising=False)
    answered = []

    async def get_league_group(tag):
        await asyncio.sleep(0.1)
        answered.append(tag)
        return group("inWar", 2)

    monkeypatch.setattr(Groups, "get_league_group", lambda self, tag: get_league_group(tag))
    assert await cwl_status(db, None, None) == [
        "🏆 **0** of 2 clans in CWL this season",
        "❌ **Pine** · No group yet",
        "❌ **Quartz** · No group yet",
    ]
    assert not answered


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
    assert f"Round 4 ends {ts(END)} · {nb('round 5 in prep')}\n" in e.description
    assert "Couldn't be read right now" in e.description and "Not in CWL" in e.description
    assert ids(view) == ["sm:cwl:-:*", "sp:cwl:-:*"]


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
        f"✅ **Pine** · {nb('1 won')}",
        "Season over",
        "-# Only round 1 of 7 recorded",
        "✅ **Quartz**",
        "Round 1 in preparation",
    ]


async def test_cwl_status_after_the_season_when_the_game_has_no_group(db, mid_month):
    for n in range(1, 8):
        await stored_round(db, "#2PP", SEASON, n, result="win")
    gone = coc_lib.NotFound(404, "notFound")
    assert await cwl_status(db, gone, gone) == [
        "🏆 Season over · **1** of 2 clans played",
        f"✅ **Pine** · {nb('7 won')}",
        "❌ **Quartz** · Not in CWL",
    ]


async def test_cwl_status_during_maintenance_shows_what_is_stored(db):
    await stored_round(db, "#2PP", SEASON, 1, result="win")
    await stored_round(db, "#2PP", SEASON, 2, "inWar")
    down = coc_lib.Maintenance(503, "maintenance")
    assert await cwl_status(db, down, down) == [
        f"🏆 **1** of 1 clan in CWL this season · {nb(UNKNOWN)}",
        f"✅ **Pine** · {nb('1 won')}",
        f"Round 2 ends {ts(END)}",
        "-# Couldn't be read right now",
        "⚠️ **Quartz** · Couldn't be read right now",
    ]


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


def test_cwl_status_below_a_notice_that_the_game_doesnt_answer():
    """The notice is why, for every clan that couldn't be read. What else isn't known still stands there."""
    stored = LIVE._replace(note="Couldn't be read right now")
    body = S.cwl_status_body([("Maple", "Unranked", stored), ("Rust", "Unranked", stored)], told=True)
    assert "read" not in body and body.count("Round 5 ends soon") == 2
    clans = {"Maple": stored, "Rust": UNREAD, "Zinnia": OVER}
    body = S.cwl_status_body([(name, "Unranked", status) for name, status in clans.items()], told=True)
    assert [line for line in body.split("\n") if line][2:] == [
        "✅ **Maple** · 3 won, 1 lost",
        "Round 5 ends soon",
        "⚠️ **Rust**",
        "✅ **Zinnia** · 5 won",
        "Season over",
        "-# Only rounds 3–7 of 7 recorded",
    ]


async def test_cwl_status_leaves_it_to_the_maintenance_notice_why_a_clan_may_be_out_of_date(db):
    """Even when it isn't so for all of them: Quartz has finished."""
    await stored_round(db, "#2PP", SEASON, 1, "inWar")
    for n in range(1, 8):
        await stored_round(db, "#2QQ", SEASON, n, result="win")
    await db.execute("UPDATE wars SET end_time = '2026-01-01T08:00:00+00:00' WHERE clan_tag = '#2QQ'")
    cog = await two_clans(db)
    cog.bot.collector = NS(in_maintenance=True, maintenance_since=None)
    cog.bot.coc.groups = dict.fromkeys(("#2PP", "#2QQ"), coc_lib.Maintenance(503, "maintenance"))
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], "cwl-status", None, None)
    assert "maintenance" in e.author.name
    assert e.description.split("\n\n**Unranked**\n") == [
        "🏆 **2** of 2 clans in CWL this season",
        f"✅ **Pine**\nRound 1 ends {ts(END)}\n✅ **Quartz** · {nb('7 won')}\nSeason over",
    ]


def test_cwl_status_without_a_group_on_a_battle_day():
    stored = [rnd(1), rnd(2, "inWar", None)]
    for none in (None, group("groupNotFound", 0)):
        assert S.cwl_status_text(none, stored) == (True, nb("1 won"), f"Round 2 ends {ts(END)}", "")
        assert S.cwl_status_text(none, [rnd(1, "preparation", None)])[0] is False


async def wars_lines(db, public, war_type=None):
    """/summary wars for one clan. ``public``: whether its war log is, None when its settings weren't read
    yet. ``war_type``: of the war it's in."""
    await db.add_guild_clan(1, "#2PP")
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2PP', 'Pine', 'x')")
    if public is not None:
        await db.save_snapshot("clan:#2PP", {"settings": {"public_war_log": public}}, "x")
    if war_type:
        await db.execute(
            "INSERT INTO wars (clan_tag, war_type, state, preparation_start, end_time, opponent_name) "
            "VALUES ('#2PP', ?, 'inWar', 'p', ?, 'Rivals')",
            (war_type, END),
        )
    cog = await summary_cog(db, {})
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], "wars", None, None)
    return e.description.split("\n")


@pytest.mark.parametrize("public", [True, None])
async def test_a_clan_without_a_war_isnt_in_war(db, public):
    assert await wars_lines(db, public) == ["Not in war: **Pine**"]


async def test_a_clan_with_a_private_war_log_isnt_called_not_in_war(db):
    """The game doesn't show its wars."""
    assert await wars_lines(db, False) == [
        "**Pine**",
        "⚠️ The war log is private, so its wars can't be seen.",
    ]


@pytest.mark.parametrize(
    ("war_type", "public", "warned"),
    [
        ("random", False, True),
        ("friendly", False, True),
        ("cwl", False, False),  # the game shows CWL rounds all the same
        ("random", True, False),
        ("random", None, False),
    ],
)
async def test_a_war_may_be_out_of_date_once_the_war_log_is_private(db, war_type, public, warned):
    *war, last = await wars_lines(db, public, war_type)
    assert war[0] == "**Pine** vs **Rivals**"
    assert (last == "⚠️ The war log is private now, so this may be out of date.") is warned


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


async def raids_page(db, cog, *, button=None, **options):
    """/summary capital, or 🔄 under it (``button``: its id, all that's left of it after a restart)."""
    interaction, edited, sent = guild_interaction(db, cog)
    if button is None:
        await S.Summary.capital.callback(cog, interaction, **options)
        [answer] = sent
    else:
        match = re.fullmatch(S.SUMMARY_TEMPLATE, button)
        item = discord.ui.Button(custom_id=button)
        await (await S.SummaryRefreshButton.from_custom_id(interaction, item, match)).callback(interaction)
        [answer] = edited
    return answer["embed"], ids(answer["view"])


WEEKEND = {choice.value: choice for choice in S.WEEKEND_CHOICES}


async def test_the_raids_page_can_show_the_weekend_before(db):
    """On Friday, when the next one is on, it's the one people want to compare."""
    cog = await two_clans(db)
    await raided(db, "#2PP", "2026-10-23", "2026-10-26", 100_000)
    await raided(db, "#2PP", "2026-10-30", "2026-11-02", 700_000)
    await raided(db, "#2QQ", "2026-10-30", "2026-11-02", 900_000)
    await raided(db, "#2PP", "2099-12-25", "2099-12-28", 41_250)  # Quartz hasn't begun
    before = "Capital raids · Oct 30 – Nov 2"
    e, buttons = await raids_page(db, cog, weekend=WEEKEND["previous"])
    assert e.title.endswith(before) and "Ends" not in e.description
    assert [(row[0], row[-1]) for row in table_rows(e, 0)] == [("900,000", "Quartz"), ("700,000", "Pine")]
    assert buttons == ["sm:cap:p:*", "sp:cap:p:*"]
    e, buttons = await raids_page(db, cog, button="sm:cap:p:*")
    assert e.title.endswith(before) and buttons == ["sm:cap:p:*", "sp:cap:p:*"]
    for latest in ({}, {"weekend": WEEKEND["current"]}, {"button": "sm:cap:-:*"}):
        assert (await raids_page(db, cog, **latest))[0].title.endswith("Capital raids · Dec 25 – 28")


async def test_the_weekend_before_is_that_of_the_picked_clans(db):
    cog = await two_clans(db)
    for start, end in (("2026-10-23", "2026-10-26"), ("2026-10-30", "2026-11-02")):
        await raided(db, "#2PP", start, end, 100_000)
    await raided(db, "#2QQ", "2026-11-06", "2026-11-09", 100_000)
    e, _ = await raids_page(db, cog, weekend=WEEKEND["previous"], clans="#2PP")
    assert e.title.endswith("Capital raids · Oct 23 – 26")
    e, _ = await raids_page(db, cog, weekend=WEEKEND["previous"])
    assert e.title.endswith("Capital raids · Oct 30 – Nov 2")


async def test_a_clan_added_after_the_weekend_before_has_no_result_in_it(db):
    """Of a new clan the bot only reads the latest raids: it can't tell whether Rowan was in those before.
    Quartz, added on that weekend, wasn't."""
    cog = await two_clans(db)
    await db.add_guild_clan(1, "#2RR")
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2RR', 'Rowan', 'x')")
    await tracked_since(db, datetime(2026, 1, 5, tzinfo=UTC), "#2PP")
    await tracked_since(db, datetime(2026, 10, 25, tzinfo=UTC), "#2QQ")
    added = datetime(2026, 11, 4, tzinfo=UTC)
    await tracked_since(db, added, "#2RR")
    await raided(db, "#2PP", "2026-10-23", "2026-10-26", 100_000)
    await raided(db, "#2RR", "2026-10-30", "2026-11-02", 900_000)
    e, _ = await raids_page(db, cog, weekend=WEEKEND["previous"])
    assert table_rows(e, 0) == [
        ["100,000", "0", "0", "Pine"],
        ["0", "—", "—", "Quartz"],
        ["—", "—", "—", "Rowan"],
    ]
    note = f"-# ClashHero started tracking Rowan on {ts(added, 'D')}, after this Raid Weekend."
    assert e.description.endswith(f"```\n-# — = not in this Raid Weekend\n{note}")
    await raided(db, "#2QQ", "2026-10-23", "2026-10-26", 50_000)
    assert (await raids_page(db, cog, weekend=WEEKEND["previous"]))[0].description.endswith(f"```\n{note}")
    # Whoever isn't in the latest one hasn't raided in it, whenever they were added.
    await raided(db, "#2PP", "2026-11-06", "2026-11-09", 100_000)
    await tracked_since(db, datetime(2026, 11, 10, tzinfo=UTC), "#2RR")
    e, _ = await raids_page(db, cog)
    assert table_rows(e, 0)[1:] == [["0", "—", "—", "Quartz"], ["0", "—", "—", "Rowan"]]
    assert "tracking" not in e.description


async def test_without_a_raid_weekend_before_the_page_says_so(db):
    cog = await two_clans(db)
    assert (await raids_page(db, cog))[0].description == "No Raid Weekend recorded yet."
    await raided(db, "#2PP", "2026-10-30", "2026-11-02", 700_000)
    e, _ = await raids_page(db, cog, weekend=WEEKEND["previous"])
    assert e.description == "No earlier Raid Weekend recorded." and e.title.endswith("Capital raids")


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
    assert e.footer.text.startswith("Regular wars · Season ")
    assert ids(view) == ["sm:res:c:*", "sp:res:c:*"]
    e, view = await cog.render_page(interaction, "war-results", "current", None, "cwl")
    assert e.footer.text.startswith("CWL · ")
    assert ids(view) == ["sm:res:c:*:c", "sp:res:c:*:c"]
    e, _ = await cog.render_page(interaction, "missed-wars", "current", None)
    assert e.footer.text.startswith("Regular wars · Season")
    e, _ = await cog.render_page(interaction, "donations", "current", None)
    assert "Regular wars" not in (e.footer.text or "")


async def ended_war(db, kind, result, minute, missers):
    """An ended war of ``kind`` this season (``minute`` after it starts) in which each of
    ``missers``, who are in the clan, used none of their attacks."""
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
        await db.execute(
            "INSERT OR IGNORE INTO players (player_tag, name, clan_tag, updated_at) "
            "VALUES (?, ?, '#2PP', 'x')",
            (f"#{name.upper()}", name),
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
    said = ("No Clan Games points yet.\n", "ClashHero has no points recorded for ")  # during them, after them
    assert e.description.startswith(said) and "```" not in e.description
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
    await tracked_since(db, previous_game_season().start, "#2PP")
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
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#ANN', 'Ann', '#2PP', 'x')"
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
    assert isinstance(edit["embed"], discord.Embed) and "Not in war" in edit["embed"].description
    assert ids(edit["view"]) == ["sm:war:-:*", "sp:war:-:*"]


@pytest.mark.parametrize(
    ("day", "status"),
    [
        (2, (False, "", "Hasn't started this month's CWL yet", "")),
        (20, (False, "Not in CWL", "", "")),  # nor can it start one any more
    ],
)
def test_last_seasons_group_isnt_this_seasons_cwl(monkeypatch, day, status):
    """Until a clan searches again, the API still gives last month's ended group."""
    for module in ("cogs.summary", "utils.seasons"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: datetime(2027, 1, day, 12, tzinfo=UTC))
    old = group("ended", 7)
    old.season = "2026-12"
    over = [rnd(n) for n in range(1, 8)]
    assert S.cwl_status_text(old, over) == status
    this = group("ended", 7)
    this.season = "2027-01"
    assert S.cwl_status_text(this, over)[0] is True


def test_stale_or_missing_stored_rounds():
    """A stored round still marked on after its end isn't on; with no stored round on battle day the
    status says how far the group is, not which round is on."""
    stale = [rnd(1), rnd(2, "inWar", None, end="2026-12-01T08:00:00+00:00")]
    assert S.cwl_status_text(group("inWar", 3), stale) == (True, nb("1 won"), "3 of 7 rounds announced", "")


def test_cwl_status_names_the_recorded_rounds():
    """The rounds won and lost are those the bot has."""
    late = [rnd(4), rnd(5, result="lose"), rnd(6), rnd(7)]
    assert S.cwl_status_text(group("ended", 7), late).note == "Only rounds 4–7 of 7 recorded"
    battle = [rnd(1), rnd(2), rnd(4, "inWar", None)]
    assert S.cwl_status_text(group(), battle).note == "Only rounds 1–2 and 4 of 4 recorded"


async def test_cwl_status_counts_each_clans_own_season(db, monkeypatch):
    """At the start of a month some clans have signed up, and the game still gives the others' last CWL."""
    monkeypatch.setattr(S, "utcnow", lambda: datetime.now(UTC).replace(day=2))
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
    assert f" · {nb('2 won')}\n3 of 7 rounds announced\n" in e.description
    assert "**\nHasn't started this month's CWL yet" in e.description


def test_a_refresh_id_must_match_its_template():
    for n in range(80, 101):
        clans = ["#" + "2" * 9] * 20
        custom_id = S.summary_id("clan-games", None, [c[: max(2, n - 80)] for c in clans[:9]])
        if custom_id is not None:
            assert re.fullmatch(S.SUMMARY_TEMPLATE, custom_id), custom_id
    nine = ["#" + "2" * 9] * 9  # "sm:cg:-:" + 9*9 + 8 dots = 97 characters
    assert S.summary_id("clan-games", None, nine) is not None


# ------------------------------------------------------------------ the menu under every page


async def two_clans(db):
    for tag, name in (("#2PP", "Pine"), ("#2QQ", "Quartz")):
        await db.add_guild_clan(1, tag)
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    return await summary_cog(db, {"#2PP": group(), "#2QQ": group()})


@pytest.mark.parametrize("page", S.PAGES)
async def test_every_page_has_a_menu_of_all_pages(db, page):
    cog = await two_clans(db)
    e, view = await cog.render_page(guild_interaction(db, cog)[0], page, None, ["#2PP"])
    _, menu = view.children
    code = S.PAGE_CODES[page]
    assert ids(view) == [f"sm:{code}:-:2PP", f"sp:{code}:-:2PP"]
    options = menu.item.options
    assert [o.value for o in options] == list(S.PAGES) and all(o.emoji for o in options)
    [shown] = [o for o in options if o.default]
    assert shown.value == page and shown.label in e.title


async def pick(db, cog, custom_id, page, user=5):
    """Pick ``page`` in the menu with this id, as after a restart: only the id is left of it. Gives what the
    message is changed to and what is sent."""
    interaction, edited, sent = guild_interaction(db, cog, user)
    match = re.fullmatch(S.MENU_TEMPLATE, custom_id)
    menu = await S.SummaryPageMenu.from_custom_id(interaction, discord.ui.Select(custom_id=custom_id), match)
    interaction.data = {"values": [page]}
    await menu.callback(interaction)
    return edited, sent


@pytest.mark.parametrize(
    ("menu", "page", "opened"),
    [
        ("sp:best:p:2PP", "donations", "sm:don:p:2PP"),  # the clans and the season go along
        ("sp:don:-:2PP.2QQ", "wars", "sm:war:-:2PP.2QQ"),
        ("sp:best:p:*", "trophies", "sm:tro:-:*"),  # it has no season
        ("sp:cap:p:*", "best", "sm:best:-:*"),  # the weekend before isn't last season
        ("sp:best:p:*", "clan-games", "sm:cg:-:*"),
        ("sp:cap:p:*", "clan-games", "sm:cg:-:*"),
        ("sp:cap:p:*", "capital", "sm:cap:p:*"),
        ("sp:tro:-:*", "best", "sm:best:-:*"),
        ("sp:res:p:*:c", "missed-wars", "sm:mis:p:*:c"),  # and the war type between the two war pages
        ("sp:mis:c:2PP:a", "war-results", "sm:res:c:2PP:a"),
        ("sp:res:p:*:c", "activity", "sm:act:p:*"),
        ("sp:don:p:*", "war-results", "sm:res:p:*"),
        ("sp:mis:p:2PP:f", "missed-wars", "sm:mis:p:2PP:f"),  # the same page again
    ],
)
async def test_the_menu_opens_another_page_about_the_same(db, menu, page, opened):
    cog = await two_clans(db)
    [edit], sent = await pick(db, cog, menu, page)
    assert not sent and S.PAGE_TITLES[page][0] in edit["embed"].title
    assert ids(edit["view"]) == [opened, opened.replace("sm:", "sp:")]
    if ":p:" in opened and page != "capital":
        assert edit["embed"].footer.text.endswith(season_label(previous_game_season()))


async def test_somebody_else_gets_the_page_for_themselves(db):
    cog = await two_clans(db)
    edited, [answer] = await pick(db, cog, "sp:don:c:*", "trophies", user=6)
    assert not edited and answer["ephemeral"] is True and answer["embed"].title.endswith("Trophies")


async def test_the_missed_attacks_opened_with_a_button_have_the_menu_too(db):
    """ "Missed this season" under /war remaining, a private copy."""
    cog = await two_clans(db)
    interaction, _, sent = guild_interaction(db, cog)
    await SeasonMissedButton("#2PP").callback(interaction)
    assert ids(sent[0]["view"]) == ["sm:mis:c:2PP", "sp:mis:c:2PP"]


async def test_the_menu_works_after_a_restart():
    known = set()
    bot = NS(
        add_dynamic_items=lambda *items: known.update(items),
        remove_dynamic_items=lambda *items: known.difference_update(items),
    )
    cog = S.Summary(bot)
    await cog.cog_load()
    assert known == {S.SummaryRefreshButton, S.SummaryPageMenu}
    await cog.cog_unload()
    assert not known


async def test_too_many_clans_for_the_ids_have_neither_button_nor_menu(db):
    cog = await two_clans(db)
    clans = [f"#2PPPPPP{a}{b}" for a in "0289" for b in "0289"][:12]
    _, view = await cog.render_page(guild_interaction(db, cog)[0], "wars", None, clans)
    assert ids(view) == []
