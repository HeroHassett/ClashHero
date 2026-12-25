"""What stands where on the /summary pages: who has left, which clans were picked, since when it's counted,
and what is said about clans that don't fit."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_autoboards import tracked_since
from test_info import icons
from test_name_last_tables import code_blocks
from test_summary_views import END, guild_interaction, summary_cog, table_rows

from clashhero.cogs import autoboards as boards
from clashhero.cogs import summary as S
from clashhero.utils.fmt import clan_link, ts
from clashhero.utils.seasons import (
    game_season,
    latest_clan_games,
    previous_game_season,
    season_label,
    utcnow,
)

LONG_AGO = datetime(2026, 1, 5, tzinfo=UTC)
CLANS = {"#2PP": "Pine", "#2QQ": "Quartz"}
TAG_LETTERS = "0289GJLPQR"  # ten of the game's, in the order the pages sort clans in


def many(n):
    """``n`` clans, by tag."""
    return {
        f"#2P{TAG_LETTERS[i // 100]}{TAG_LETTERS[i // 10 % 10]}{TAG_LETTERS[i % 10]}": f"Clan number {i + 1}"
        for i in range(n)
    }


async def add_clans(db, clans=CLANS, since=LONG_AGO):
    for tag, name in clans.items():
        await db.add_guild_clan(1, tag)
        await db.execute(
            "INSERT INTO clans (clan_tag, name, badge_url, updated_at) VALUES (?, ?, ?, 'x')",
            (tag, name, f"https://badges.example/{tag[1:]}.png"),
        )
    await tracked_since(db, since, *clans)


async def page(db, name, season=None, clans=None, war_type=None, **bot):
    """One /summary page (``bot``: what else the bot has)."""
    cog = await summary_cog(db, {})
    vars(cog.bot).update(bot)
    e, _ = await cog.render_page(guild_interaction(db, cog)[0], name, season, clans, war_type)
    return e


def small_print(text):
    return [line for line in text.splitlines() if line.startswith("-#")]


async def war(db, clan, players, season=None, minute=1, kind="random", result="win"):
    """A finished war of a season (default: this one) in which each of the ``players`` (tag, name) tripled
    once and missed their other attack."""
    start = ((season or game_season()).start + timedelta(minutes=minute)).isoformat()
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, end_time, opponent_name, war_type, state, team_size, "
        "attacks_per_member, clan_attacks, result) VALUES (?, ?, ?, 'Rivals', ?, 'warEnded', ?, 2, ?, ?)",
        (clan, start, start, kind, len(players), len(players), result),
    )
    for n, (tag, name) in enumerate(players, 1):
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, ?, ?, 16, ?, 0)",
            (war_id, tag, name, n),
        )
        await db.execute(
            "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, new_stars, "
            "destruction, is_fresh, is_opponent, seen_at) VALUES (?, ?, ?, '#X', 3, 3, 100, 1, 0, 'x')",
            (war_id, n, tag),
        )


# ------------------------------------------------------------------ who has left

ALICE, BOB, CORA, DANA = (("#2PA", "Alice"), ("#2PB", "Bob"), ("#2PC", "Cora"), ("#2PD", "Dana"))


async def played(db, tag, name, now_in, n):
    """A player who did ``n`` of everything for Pine this season (``now_in``: their clan today)."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES (?, ?, 16, ?, 'x')",
        (tag, name, now_in),
    )
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, capital_gold, activity, "
        "attack_wins) VALUES (?, ?, '#2PP', ?, ?, ?, ?)",
        (game_season().id, tag, n, n, n, n),
    )
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, '#2PP', ?, 'x')",
        (latest_clan_games().id, tag, n),
    )


async def four_players(db):
    """All four played for Pine. Alice is still there, Bob went to a clan that isn't the server's, Cora is in
    none, and Dana is in the server's other clan now."""
    await add_clans(db)
    for n, (player, now_in) in enumerate(((ALICE, "#2PP"), (BOB, "#8GG"), (CORA, None), (DANA, "#2QQ"))):
        await played(db, *player, now_in, 900 - n)
    await war(db, "#2PP", [ALICE, BOB, CORA, DANA])


PLAYER_PAGES = ("donations", "activity", "clan-games", "missed-wars")


@pytest.mark.parametrize("name", PLAYER_PAGES)
async def test_a_star_marks_who_has_left_the_clans(db, name):
    await four_players(db)
    e = await page(db, name)
    assert [row[-1] for row in table_rows(e, 1)] == ["Alice", "Bob*", "Cora*", "Dana"]
    assert small_print(e.description)[0] == "-# \\* = has left the clans since"


@pytest.mark.parametrize("name", PLAYER_PAGES)
async def test_who_went_to_a_sister_clan_has_left_the_clan_that_was_picked(db, name):
    """Also behind the button "Missed this season" under /war remaining, which opens the page of one clan."""
    await four_players(db)
    e = await page(db, name, clans=["#2PP"])
    assert [row[-1] for row in table_rows(e, 1)] == ["Alice", "Bob*", "Cora*", "Dana*"]
    assert small_print(e.description)[0] == "-# \\* = has left the clan since"


@pytest.mark.parametrize("name", [*PLAYER_PAGES, "best"])
async def test_without_anybody_who_left_nothing_is_said_about_it(db, name):
    await add_clans(db)
    await played(db, *ALICE, "#2PP", 900)
    await war(db, "#2PP", [ALICE])
    e = await page(db, name)
    text = "\n".join([e.description or "", *(f.value for f in e.fields)])
    assert "Alice" in text and "has left" not in text and "*" not in text.replace("**", "")


async def test_the_best_performers_who_left_have_the_star_too(db):
    await four_players(db)
    e = await page(db, "best")
    *lists, note = e.fields
    assert len(lists) == 6
    for f in lists:
        names = {line.split("` ")[1] for line in f.value.splitlines()}
        assert names == {"Alice", "Bob\\*", "Cora\\*", "Dana"}, f.name
    assert note.value == "-# \\* = has left the clans since"


async def test_the_star_is_only_explained_where_one_can_be_seen(db):
    """The table of a big server doesn't get as far as whoever left."""
    await add_clans(db)
    everybody = [(f"#2P{TAG_LETTERS[n // 10]}{TAG_LETTERS[n % 10]}", f"Player {n}") for n in range(99)]
    for player in everybody:
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, '#2PP', 'x')", player
        )
    await war(db, "#2PP", [*everybody, ("#2QA", "Zoe")])  # sorted by name, and she isn't there any more
    text = (await page(db, "missed-wars")).description
    assert "more" in text and "Zoe" not in text and "has left" not in text


@pytest.mark.parametrize("board", ["donations", "activity", "clan_games", "capital"])
@pytest.mark.parametrize(("tags", "who"), [(["#2PP", "#2QQ"], "the clans"), (["#2PP"], "the clan")])
async def test_a_scheduled_board_has_the_star_as_well(db, board, tags, who):
    await four_players(db)
    text = await boards.render_body(db, board, tags, CLANS, utcnow())
    names = [line.split()[-1] for line in code_blocks(text)[-1][1:]]
    assert names == ["Alice", "Bob*", "Cora*", "Dana" if len(tags) > 1 else "Dana*"]
    assert text.endswith(f"```\n-# \\* = has left {who} since")


async def test_players_with_the_same_name_have_their_tag_behind_it(db):
    await add_clans(db)
    await played(db, "#2PA", "Alice", "#2PP", 900)
    await played(db, "#2PB", "Alice", None, 800)
    e = await page(db, "donations")
    assert [row[2:] for row in table_rows(e, 1)] == [["Alice", "#2PA"], ["Alice", "#2PB*"]]
    e = await page(db, "best")
    assert e.fields[0].value.splitlines() == ["`900` Alice (#2PA)", "`800` Alice (#2PB)\\*"]


# ------------------------------------------------------------------ /summary wars


async def at_war(db, clan, state="inWar", kind="random"):
    await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, team_size, preparation_start, start_time, end_time, "
        "opponent_name, opponent_tag, clan_stars, opponent_stars, clan_destruction, opponent_destruction) "
        "VALUES (?, ?, ?, 15, 'p', ?, ?, 'Rivals from afar', '#2QQ8UVYLQ', 30, 28, 80.5, 77.2)",
        (clan, kind, state, END, END),
    )


async def test_no_clan_at_war_disappears_from_a_long_page(db):
    clans = many(25)
    await add_clans(db, clans)
    for tag in clans:
        await at_war(db, tag)
    text = (await page(db, "wars")).description
    *blocks, last = text.split("\n\n")
    shown = [re.match(r"\*\*(.+?)\*\* vs", b)[1] for b in blocks]
    assert len(text) <= 4096 and shown == list(clans.values())[: len(shown)] and len(shown) >= 11
    others = ", ".join(list(clans.values())[len(shown) :])
    assert last == f"Also at war: **{others}**. Pick them under `clans` to see their wars."


async def test_clans_without_a_war_share_the_last_line(db):
    clans = {"#2PP": "Pine", "#2QQ": "Quartz", "#2RR": "Rowan", "#2VV": "Violet_"}
    await add_clans(db, clans)
    await at_war(db, "#2QQ")
    await db.save_snapshot("clan:#2RR", {"settings": {"public_war_log": False}}, "x")
    blocks = (await page(db, "wars")).description.split("\n\n")
    assert [b.splitlines()[0] for b in blocks] == [
        f"**Quartz** vs **[Rivals from afar]({clan_link('#2QQ8UVYLQ')})**",
        "**Rowan**",  # its log is private: nobody knows whether it's in a war
        "Not in war: **Pine, Violet\\_**",
    ]


async def test_without_any_war_its_one_line(db):
    await add_clans(db)
    assert (await page(db, "wars")).description == "Not in war: **Pine, Quartz**"


async def test_clans_with_a_private_war_log_dont_disappear_either(db):
    clans = many(60)
    await add_clans(db, clans)
    for tag in clans:
        await db.save_snapshot(f"clan:{tag}", {"settings": {"public_war_log": False}}, "x")
    text = (await page(db, "wars")).description
    assert len(text) <= 4096 and all(f"{name}*" in text or f"{name}," in text for name in clans.values())
    assert text.split("\n\n")[-1].startswith("Also with a private war log: **Clan number ")


async def test_the_wars_of_hundreds_of_clans(db):
    """More names than there is room for: then the page says how many there are."""
    clans = many(300)
    await add_clans(db, clans)
    for tag in list(clans)[:150]:
        await at_war(db, tag)
    text = (await page(db, "wars")).description
    assert len(text) <= 4096
    also, idle = text.split("\n\n")[-2:]
    assert re.fullmatch(r"Also at war: \*\*Clan .* and \d+ more\*\*\. Pick them under `clans`.*", also)
    assert re.fullmatch(r"Not in war: \*\*Clan .* and \d+ more\*\*", idle)


def test_the_day_before_the_battle_fits_a_line():
    war = {"state": "preparation", "start_time": END}
    assert S.war_block("Pine", war)[-1] == f"⏱️ Preparation · battle day {ts(END)}"


# ------------------------------------------------------------------ /summary cwl-status


def test_no_clan_in_cwl_disappears_from_a_long_page():
    leagues = ("Titan League I", "Master League II", "Unranked")
    clans = [
        (f"Clan number {n}", leagues[n % 3], S.CwlStatus(True, "3 won, 2 lost", "Round 6 ends in 3 hours"))
        for n in range(1, 91)
    ]
    text = S.cwl_status_body(clans)
    assert len(text) <= 4096 and text.startswith(
        "🏆 **90** of 90 clans in CWL this season\n\n**Titan League I**"
    )
    assert re.search(r"\n\nNot shown: \*\*Clan .*\*\*\. Pick them under `clans`\.$", text)
    names = {n for n in re.findall(r"Clan number \d+", text)}
    assert names == {name for name, *_ in clans}


# ------------------------------------------------------------------ since when it's counted


async def two_seasons(db, season=None):
    """Numbers of both clans in this season (or ``season``)."""
    w = season or game_season()
    await add_clans(db)
    for (tag, name), clan in ((ALICE, "#2PP"), (BOB, "#2QQ")):
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
            (tag, name, clan),
        )
        await db.execute(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, activity) "
            "VALUES (?, ?, ?, 40, 40)",
            (w.id, tag, clan),
        )
        await war(db, clan, [(tag, name)], w, minute=60 * 24 * 20)


@pytest.mark.parametrize("season", [None, "previous"])
@pytest.mark.parametrize("name", ["war-results", "missed-wars", "activity"])
async def test_the_numbers_come_before_since_when_theyre_counted(db, name, season):
    w = previous_game_season() if season else game_season()
    await two_seasons(db, w)
    added = w.start + timedelta(days=1)
    await tracked_since(db, added, "#2QQ")
    lines = (await page(db, name, season)).description.splitlines()
    assert lines[0] == "```" and lines[-1] == f"-# Quartz: counted since {ts(added, 'D')}"
    assert lines[-2] == "```"


async def test_without_any_numbers_the_small_print_comes_last_too(db):
    await add_clans(db)
    await tracked_since(db, game_season().start + timedelta(days=1), "#2PP", "#2QQ")
    for name in ("war-results", "missed-wars", "activity", "best"):
        said, note = (await page(db, name, "previous")).description.splitlines()
        assert said.startswith(("No ", "Nothing ")), name
        assert note == "-# ClashHero started tracking these clans after that season.", name


async def test_the_best_performers_come_before_since_when_theyre_counted(db):
    await two_seasons(db)
    added = game_season().start + timedelta(hours=1)
    await tracked_since(db, added, "#2QQ")
    e = await page(db, "best")
    assert e.description is None and [f.name for f in e.fields][0].endswith("Donations")
    assert (e.fields[-1].name, e.fields[-1].inline) == ("\u200b", False)
    assert e.fields[-1].value.splitlines() == [
        f"-# Quartz: counted since {ts(added, 'D')}",
        "-# Donations cover the whole season.",
    ]


async def added_all_season(db):
    """56 clans that were added on the 28 days of last season, and whose members all missed attacks."""
    w = previous_game_season()
    clans = many(56)
    await add_clans(db, clans)
    for n, tag in enumerate(clans):
        await tracked_since(db, w.start + timedelta(days=n % 28, hours=1), tag)
        players = [(f"{tag}{TAG_LETTERS[i]}", f"Player {n}-{i}") for i in range(5)]
        for player in players:
            await db.execute(
                "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
                (*player, tag),
            )
        await war(db, tag, players, w)


async def test_what_doesnt_fit_a_page_is_never_its_small_print(db):
    await added_all_season(db)
    text = (await page(db, "missed-wars", "previous")).description
    assert len(text) <= 4096
    assert re.match(
        r"\n… and \d+ more\n", text.split("```")[-1]
    )  # the players' table says what it leaves out
    small = small_print(text)
    assert small[0].startswith("-# Clan number 1, Clan number 29: counted since <t:")
    assert text.endswith(small[-1]) and re.search(r"… and \d+ more$", small[-1])


async def test_the_since_lines_of_many_clans_fit_the_best_performers(db):
    await added_all_season(db)
    e = await page(db, "best", "previous")
    small = [f.value for f in e.fields if f.name == "\u200b"]
    assert len(e) <= 6000 and len(small) > 1 and all(len(value) <= 1024 for value in small)


# ------------------------------------------------------------------ /summary best


@pytest.mark.parametrize("season", [None, "previous"])
async def test_the_best_lists_have_plain_names_with_their_icons(db, monkeypatch, season):
    icons(monkeypatch, "ui_war_star", "res_capital_gold", "res_trophy")
    w = previous_game_season() if season else game_season()
    await add_clans(db)
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) "
        "VALUES (?, '#2PA', '#2PP', 5000)",
        (w.id,),
    )
    await war(db, "#2PP", [ALICE], w)
    e = await page(db, "best", season)
    assert e.title == "<:res_trophy:1> Best performers"
    assert [f.name for f in e.fields][:2] == [
        "<:ui_war_star:1> War stars",
        "<:res_capital_gold:1> Gold contributed",
    ]


def ranked(*values):
    return [{"player_tag": f"#2P{v}", "name": f"Player {v}", "value": v} for v in values]


def test_the_numbers_of_a_list_are_as_wide_as_its_longest():
    assert S.best_field("War stars", ranked(49, 5))[1] == "`49` Player 49\n` 5` Player 5"
    assert S.best_field("Donations", ranked(14414, 9714))[1].splitlines()[1] == "` 9,714` Player 9714"


async def one_player(db):
    await add_clans(db, {**CLANS, "#2RR": "Rowan"})
    await played(db, *ALICE, "#2PP", 900)


async def test_the_best_of_one_clan_show_its_name_and_badge(db):
    await one_player(db)
    e = await page(db, "best", clans=["#2PP"])
    assert (e.author.name, e.author.icon_url) == ("Pine", "https://badges.example/2PP.png")
    assert not e.description and e.footer.text == f"Season {season_label(game_season())}"


async def test_the_best_of_one_clan_name_it_during_maintenance_too(db):
    await one_player(db)
    down = NS(in_maintenance=True, maintenance_since=None)
    e = await page(db, "best", clans=["#2PP"], collector=down)
    assert "maintenance" in e.author.name
    assert e.footer.text == f"Pine · Season {season_label(game_season())}"


async def test_the_best_of_some_clans_name_them_on_top(db):
    await one_player(db)
    e = await page(db, "best", clans=["#2PP", "#2RR"])
    assert e.description == "**Pine** and **Rowan**" and e.author.name is None


async def test_the_best_of_all_clans_name_none(db):
    await one_player(db)
    for clans in (None, ["#2RR", "#2QQ", "#2PP"]):
        e = await page(db, "best", clans=clans)
        assert not e.description and e.author.name is None


async def test_the_best_of_a_servers_only_clan_show_it(db):
    await add_clans(db, {"#2PP": "Pine"})
    assert (await page(db, "best")).author.name == "Pine"


async def test_refreshed_best_performers_still_name_the_clans(db):
    await one_player(db)
    cog = await summary_cog(db, {})

    async def refreshed(*clans):
        interaction, edited, _ = guild_interaction(db, cog)
        await S.SummaryRefreshButton("best", None, clans).callback(interaction)
        return edited[0]["embed"]

    assert (await refreshed("#2PP")).author.name == "Pine"
    assert (await refreshed("#2PP", "#2RR")).description == "**Pine** and **Rowan**"


# ------------------------------------------------------------------ pages of one kind look alike


async def test_every_page_has_its_icon_and_a_plain_title(db, monkeypatch):
    names = ("ui_donate_troops", "res_trophy", "ui_sword", "ui_arrow_down", "ui_cwl_star", "ui_clan_games")
    icons(monkeypatch, *names, "res_capital_gold", "ui_stopwatch")
    await add_clans(db)
    titles = {}
    for name in S.PAGES:
        if name != "cwl-status":  # asks the game
            titles[name] = (await page(db, name)).title.split(" · ")[0]
    assert titles == {
        "donations": "<:ui_donate_troops:1> Donations",
        "trophies": "<:res_trophy:1> Trophies",
        "wars": "<:ui_sword:1> Current wars",
        "war-results": "<:ui_sword:1> War results",
        "missed-wars": "<:ui_arrow_down:1> Missed attacks",
        "clan-games": "<:ui_clan_games:1> Clan Games",
        "capital": "<:res_capital_gold:1> Capital raids",
        "activity": "<:ui_stopwatch:1> Activity",
        "best": "<:res_trophy:1> Best performers",
    }


@pytest.mark.parametrize(("name", "head"), [("donations", "DONATED"), ("clan-games", "POINTS")])
async def test_both_tables_of_a_page_call_a_column_the_same(db, name, head):
    await four_players(db)
    e = await page(db, name)
    assert [block[0].split()[n] for n, block in enumerate(code_blocks(e.description))] == [head, head]
    text = await boards.render_body(db, name.replace("-", "_"), list(CLANS), CLANS, utcnow())
    assert [block[0].split()[n] for n, block in enumerate(code_blocks(text))] == [head, head]


async def test_the_war_pages_name_the_season_the_same_way(db):
    await four_players(db)
    season = f"Season {season_label(game_season())}"
    assert (await page(db, "war-results")).footer.text == f"Regular wars · {season}"
    assert (await page(db, "war-results", war_type="cwl")).footer.text == f"CWL · {season}"
    missed = (await page(db, "missed-wars")).footer.text
    assert missed == f"WARS = wars with a missed attack · Regular wars · {season}"


async def test_the_wars_column_is_only_explained_where_there_is_one(db):
    await add_clans(db)
    e = await page(db, "missed-wars")
    assert "```" not in e.description
    assert e.footer.text == f"Regular wars · Season {season_label(game_season())}"


async def raided(db, tag, start, loot, attacks=30, districts=5):
    day = datetime.fromisoformat(f"{start}T07:00:00+00:00")
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, districts_destroyed) "
        "VALUES (?, ?, ?, 'ended', ?, ?)",
        (tag, day.isoformat(), (day + timedelta(days=3)).isoformat(), loot, districts),
    )
    await db.execute(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES (?, ?, '#2PA', 'Alice', ?, 6, ?)",
        (tag, day.isoformat(), attacks, loot),
    )


async def test_the_raids_page_adds_up_the_loot_first(db):
    await add_clans(db)
    await raided(db, "#2PP", "2026-10-30", 1_212_446)
    await raided(db, "#2QQ", "2026-10-30", 331_794)
    lines = (await page(db, "capital")).description.splitlines()
    assert lines[:3] == [
        "🏰 **1,544,240** Capital Gold looted",
        "⚔️ **60** attacks · **10** districts destroyed",
        "```",
    ]


async def test_of_one_clan_the_table_has_the_loot(db):
    await add_clans(db)
    await raided(db, "#2PP", "2026-10-30", 1_212_446)
    lines = (await page(db, "capital", clans=["#2PP"])).description.splitlines()
    assert lines[:2] == ["⚔️ **5** districts destroyed", "```"]


@pytest.mark.parametrize(
    "name", ["donations", "trophies", "war-results", "clan-games", "capital", "activity"]
)
async def test_a_clan_whose_name_shows_nothing_goes_by_its_tag(db, name):
    await four_players(db)
    for tag in CLANS:
        await raided(db, tag, "2026-10-30", 5_000)
    await db.execute("UPDATE players SET trophies = 5000")
    await db.execute("UPDATE clans SET name = '\u3164' WHERE clan_tag = '#2PP'")
    e = await page(db, name)
    assert {row[-1] for row in table_rows(e, 0)} == {"#2PP", "Quartz"}


@pytest.mark.parametrize("name", ["donations", "clan-games", "activity", "missed-wars"])
async def test_a_clan_that_was_taken_off_the_server_keeps_its_name(db, name):
    """🔄 under an older message still asks for it."""
    await four_players(db)
    await war(db, "#2QQ", [DANA], minute=2)
    await db.execute("DELETE FROM guild_clans WHERE clan_tag = '#2QQ'")
    e = await page(db, name, clans=list(CLANS))
    assert {row[-1] for row in table_rows(e, 0)} == {"Pine", "Quartz"}
