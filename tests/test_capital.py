from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_name_last_tables import code_blocks
from test_phone_tables import widest

from clashhero.repos import capital as cr
from clashhero.utils.seasons import clan_games_by_id


async def seed_raid(db):
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, attack_count, "
        "districts_destroyed) VALUES ('#C', '2026-11-06T07:00:00+00:00', '2026-11-09T07:00:00+00:00', "
        "'ongoing', 50000, 30, 12)"
    )
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state) VALUES "
        "('#C', '2026-10-30T07:00:00+00:00', '2026-11-02T07:00:00+00:00', 'ended')"
    )
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', '2026-11-06T07:00:00+00:00', ?, ?, ?, 6, ?)",
        [("#A", "Alice", 6, 30000), ("#B", "Bob", 2, 20000)],
    )
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES (?,?,?,?, 'x')",
        [("#A", "Alice", 16, "#C"), ("#B", "Bob", 15, "#C"), ("#D", "Dan", 14, "#C")],
    )


@pytest.fixture
def raid_saturday(monkeypatch):
    """The capital pages read a time during the weekend of November 6."""
    for module in ("utils.seasons", "cogs.capital"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: datetime(2026, 11, 7, 12, tzinfo=UTC))


async def test_raid_weekends(db):
    await seed_raid(db)
    latest, before = await cr.raid_weekends(db, "#C")
    assert latest["total_loot"] == 50000 and before["state"] == "ended"
    members = await cr.raid_members(db, "#C", latest["start_time"])
    assert [m["player_tag"] for m in members] == ["#A", "#B"]
    missing = await cr.raid_non_participants(db, "#C", latest["start_time"])
    assert [m["player_tag"] for m in missing] == ["#D"]
    hist = await cr.player_raid_history(db, ["#A"])
    assert hist[0]["loot"] == 30000 and hist[0]["total_loot"] == 50000


async def test_capital_contributions(db):
    await seed_raid(db)
    await db.executemany(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) VALUES (?,?,?,?)",
        [("S1", "#A", "#C", 500), ("S1", "#B", "#C", 900), ("S1", "#D", "#C", 0), ("S2", "#A", "#C", 7)],
    )
    rows = await cr.capital_contributions(db, "#C", "S1")
    assert [(r["name"], r["capital_gold"]) for r in rows] == [("Bob", 900), ("Alice", 500)]


def test_games_tiers_and_cap():
    assert cr.games_tier(0) == (0, 3000)
    assert cr.games_tier(7500) == (2, 12000)
    assert cr.games_tier(60000) == (6, None)
    rows = [
        {"player_tag": "#A", "name": "A", "points": 10450},
        {"player_tag": "#B", "name": "B", "points": 1000},
    ]
    s = cr.summarize_games(rows)
    assert s.total == 11000 and s.tier == 2 and s.next_tier_at == 12000  # 10,450 counts as 10,000
    assert s.rows[0]["goal"] and not s.rows[1]["goal"]
    assert cr.summarize_games(rows, cap=5000).total == 6000


async def test_clan_games_rows(db):
    await seed_raid(db)
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, '#C', ?, 'x')",
        [("2026-11", "#A", 1200), ("2026-10", "#B", 4000)],
    )
    rows = await cr.clan_games_rows(db, "#C", "2026-11")
    assert rows == [{"player_tag": "#A", "points": 1200, "name": "Alice", "gone": 0}]
    missing = await cr.clan_games_missing(db, "#C", "2026-11")
    assert [m["player_tag"] for m in missing] == ["#B", "#D"]


async def test_whoever_is_too_low_to_take_part_isnt_missing(db):
    """Raids and Clan Games begin at Town Hall 6. Somebody whose Town Hall isn't known may be higher."""
    await seed_raid(db)
    await db.executemany(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES (?, ?, ?, '#C', 'x')",
        [("#E", "Eve", 5), ("#F", "Finn", 6), ("#G", "Gus", None)],
    )
    raid = await cr.raid_non_participants(db, "#C", "2026-11-06T07:00:00+00:00")
    games = await cr.clan_games_missing(db, "#C", "2026-11")
    assert [m["name"] for m in raid] == ["Dan", "Finn", "Gus"]
    assert [m["name"] for m in games] == ["Alice", "Bob", "Dan", "Finn", "Gus"]


async def test_lists_and_equal_players_are_in_the_order_of_the_alphabet(db):
    """Without regard to capital letters, or "alice" would come after "Zoe"."""
    await seed_raid(db)
    await db.execute("DELETE FROM players")
    names = {"#G": "Zoe", "#J": "alice", "#L": "Émile", "#P": "BOB", "#Q": "élan", "#R": "carl"}
    await db.executemany(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, '#C', 'x')",
        list(names.items()),
    )
    order = ["alice", "BOB", "carl", "Zoe", "élan", "Émile"]
    raid = await cr.raid_non_participants(db, "#C", "2026-11-06T07:00:00+00:00")
    assert [m["name"] for m in raid] == order
    assert [m["name"] for m in await cr.clan_games_missing(db, "#C", "2026-11")] == order
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-11', ?, ?, 4000, 'x')",
        [(tag, clan) for tag, clan in zip(names, ["#C", "#C", "#C", "#E", "#E", "#E"], strict=True)],
    )
    equal = cr.summarize_games(await cr.clan_games_rows(db, "#C", "2026-11")).rows
    assert [m["name"] for m in equal] == ["alice", "Zoe", "Émile"]
    elsewhere = await cr.clan_games_elsewhere(db, "#C", "2026-11")
    assert [m["name"] for m in elsewhere] == ["BOB", "carl", "élan"]
    await db.executemany(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) VALUES (?, ?, '#C', 500)",
        [("S1", tag) for tag in names],
    )
    assert [m["name"] for m in await cr.capital_contributions(db, "#C", "S1")] == order


# ------------------------------------------------------------------ displays


class FakeResponse:
    def __init__(self):
        self.sent = []

    def is_done(self):
        return False

    async def defer(self, **kwargs):
        pass

    async def send_message(self, *args, **kwargs):
        self.sent.append(kwargs)


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)


async def add_clan(db):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, updated_at) VALUES (?, ?, ?, 'x')",
        ("#C", "Main", "https://badge/c.png"),
    )
    await db.add_guild_clan(1, "#C")  # the server's only clan, so commands pick it by default


def interaction(db, guild_id=None):
    from types import SimpleNamespace as NS

    bot = NS(db=db, coc=None)
    return NS(
        client=bot,
        guild_id=guild_id,
        channel_id=None,
        user=NS(id=1),
        response=FakeResponse(),
        followup=FakeFollowup(),
    ), bot


def test_raid_weekend_text(raid_saturday):
    from clashhero.cogs.capital import raid_weekend_text
    from clashhero.utils.fmt import ts

    summary = {
        "start_time": "2026-10-30T07:00:00+00:00",
        "end_time": "2026-11-02T07:00:00+00:00",
        "state": "ended",
        "total_loot": 50000,
        "attack_count": 30,
        "districts_destroyed": 12,
        "offensive_reward": 216,  # for each attack
        "defensive_reward": 350,
    }
    members = [{"player_tag": "#A", "name": "Alice", "attacks": 6, "attack_limit": 6, "loot": 30000}]
    head, board = raid_weekend_text(summary, members).split("```", 1)
    assert head.splitlines() == [
        f"Ended {ts(summary['end_time'])}",
        "**50,000** Capital Gold looted",
        "**30** attacks · **12** districts destroyed",
        "**216** medals per attack · **350** for defense",
        "**1,646** with all 6 attacks",
    ]
    assert board.split("\n")[1:3] == ["#  ATK  LOOT    NAME", "1  6/6  30,000  Alice"]
    on = {"start_time": "2026-11-06T07:00:00+00:00", "end_time": "2026-11-09T07:00:00+00:00"}
    ongoing = raid_weekend_text(
        {**summary, **on, "state": "ongoing", "offensive_reward": 0, "defensive_reward": 0}, []
    )
    assert ongoing.startswith("**Ongoing** · ends <t:") and "medals" not in ongoing
    assert ongoing.endswith("Nobody has raided yet.")


def test_raid_weekend_text_icons(monkeypatch):
    from clashhero.cogs.capital import raid_weekend_lines
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(
        EMOJIS, "_by_name", {"res_capital_gold": "<:res_capital_gold:1>", "ui_sword": "<:ui_sword:2>"}
    )
    lines = raid_weekend_lines({"start_time": "2026-10-30", "end_time": "2026-11-02", "state": "ended"})
    assert lines[1] == "<:res_capital_gold:1> **0** Capital Gold looted"
    assert lines[2].startswith("<:ui_sword:2> **0** attacks")


async def test_raids_and_history_commands(db, raid_saturday):
    from clashhero.cogs.capital import Capital

    await seed_raid(db)
    await add_clan(db)
    inter, bot = interaction(db, guild_id=1)
    await Capital.raids.callback(Capital(bot), inter, None, 0)
    [msg] = inter.followup.sent
    e = msg["embed"]
    assert e.title == "Raid Weekend · Nov 6 – 9"
    assert e.author.name == "Main" and e.author.icon_url == "https://badge/c.png"
    assert "**50,000** Capital Gold looted" in e.description and "Alice" in e.description
    assert [(f.name, f.value) for f in e.fields] == [  # still on
        ("▼ Attacks left (1)", "Bob 2/6"),
        ("▼ Not raided yet (1)", "Dan"),
    ]
    await Capital.raids.callback(Capital(bot), inter, None, 1)
    assert inter.followup.sent[-1]["embed"].fields[0].name == "▼ Didn't raid (3)"

    await db.link_player("#A", 1)  # the caller's only account
    inter, bot = interaction(db)
    await Capital.history.callback(Capital(bot), inter, None, None)
    e = inter.response.sent[0]["embed"]
    assert e.title == "Alice (#A)" and e.url.endswith("tag=A")
    assert e.description.startswith(
        "Raid history · **1** Raid Weekend\n**6** attacks · **30,000** Capital Gold\n"
    )


# ------------------------------------------------------------------ who didn't raid


def nov(day, hour=12):
    return datetime(2026, 11, day, hour, tzinfo=UTC)


async def moved(db, player, kind, at):
    """Pretend that the bot saw a player join or leave the clan."""
    await db.execute(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES ('#C', ?, ?, ?)",
        (player, kind, at.isoformat()),
    )


async def raids_page(db, weeks_back=0):
    """The embed /capital raids answers with for the clan."""
    from clashhero.cogs.capital import Capital

    inter, bot = interaction(db, guild_id=1)
    await Capital.raids.callback(Capital(bot), inter, None, weeks_back)
    return inter.followup.sent[-1]["embed"]


@pytest.fixture
async def clan(db, raid_saturday):
    """The clan with a weekend that ended on November 2 at 07:00 without anybody's attack, and one that
    is on."""
    await seed_raid(db)
    await add_clan(db)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")


@pytest.mark.parametrize("page", ["raids", "contributions", "clangames", "inactive"])
async def test_the_clan_stays_on_top_while_the_api_is_down(db, clan, page):
    """The notice is a small line, as on /clan members. The badge at the side took the tables' room."""
    from clashhero.cogs.capital import Capital
    from clashhero.cogs.clangames import ClanGames
    from clashhero.cogs.todo import Todo

    inter, bot = interaction(db, guild_id=1)
    bot.collector = SimpleNamespace(in_maintenance=True, maintenance_since=None)
    if page == "raids":
        await Capital.raids.callback(Capital(bot), inter, None, 0)
    elif page == "contributions":
        await Capital.contributions.callback(Capital(bot), inter, None, None)
    elif page == "clangames":
        await ClanGames.clangames.callback(ClanGames(bot), inter, None, None, None, False)
    else:
        await Todo.inactive.callback(Todo(bot), inter, None, 3, False)
    [message] = inter.response.sent + inter.followup.sent
    e = message["embed"]
    assert (e.author.name, e.author.icon_url) == ("Main", "https://badge/c.png")
    assert e.description.startswith("-# 🛠️ Clash of Clans API maintenance")
    assert e.thumbnail.url is None and "Main" not in e.title


@pytest.mark.parametrize(
    ("moves", "member_now", "listed"),
    [
        ([], True, True),
        ([("join", nov(1))], True, True),
        ([("join", nov(3))], True, False),
        ([("leave", nov(1))], False, False),
        ([("leave", nov(3))], False, True),
        ([("join", nov(3)), ("leave", nov(4))], False, False),  # only visited
        ([("leave", nov(3)), ("join", nov(4))], True, True),  # was away for a day
    ],
)
async def test_who_didnt_raid_was_a_member_when_the_weekend_ended(db, clan, moves, member_now, listed):
    for kind, at in moves:
        await moved(db, "#D", kind, at)
    if not member_now:
        await db.execute("UPDATE players SET clan_tag = NULL WHERE player_tag = '#D'")
    [field] = (await raids_page(db, weeks_back=1)).fields
    assert field.value == ("Alice, Bob, Dan" if listed else "Alice, Bob")
    assert field.name == f"▼ Didn't raid ({3 if listed else 2})"


async def test_who_can_still_raid_is_a_member_now(db, clan):
    await moved(db, "#D", "join", nov(7))
    field = (await raids_page(db)).fields[-1]
    assert (field.name, field.value) == ("▼ Not raided yet (1)", "Dan")


@pytest.mark.parametrize(("weeks_back", "start"), [(0, "2026-11-06"), (1, "2026-10-30")])
async def test_who_raided_for_another_clan_isnt_listed(db, clan, weeks_back, start):
    await db.execute(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#E', ?, '#D', 'Dan', 6, 6, 9)",
        (f"{start}T07:00:00+00:00",),
    )
    assert not any("Dan" in field.value for field in (await raids_page(db, weeks_back)).fields)


async def test_a_weekend_from_before_the_clan_was_added_says_whose_list_it_is(db, clan):
    """The bot can't know who joined or left between its end and then."""
    from clashhero.utils.fmt import ts

    await db.execute("UPDATE guild_clans SET added_at = '2026-11-03 12:00:00'")
    [field] = (await raids_page(db, weeks_back=1)).fields
    assert field.value.split("\n") == [
        "Alice, Bob, Dan",
        f"-# Members as of {ts(nov(3), 'D')}, when ClashHero started tracking this clan.",
    ]
    assert not any("-#" in field.value for field in (await raids_page(db)).fields)


# ------------------------------------------------------------------ since when it's counted


def dec(day, hour=0):
    return datetime(2026, 12, day, hour, tzinfo=UTC)


@pytest.fixture
async def counted_since(db, monkeypatch):
    """What /capital contributions says about the counting on December 24, for a clan that was added at a
    given time. The season runs from November 30 to December 28."""
    from clashhero.cogs.capital import Capital

    for module in ("utils.seasons", "cogs.capital"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: dec(24, 10))
    await add_clan(db)

    async def lines(added, season=None, word="tracking"):
        await db.execute("UPDATE guild_clans SET added_at = ?", (added.isoformat(),))
        inter, bot = interaction(db, guild_id=1)
        await Capital.contributions.callback(Capital(bot), inter, None, season)
        shown = inter.response.sent[0]["embed"].description.split("\n")
        return [line for line in shown if word in line]

    return lines


def since_line(day, clans="this clan"):
    from clashhero.utils.fmt import ts

    return f"-# Counted since {ts(day, 'D')}, when ClashHero started tracking {clans}."


def after_line(day, clans="this clan"):
    from clashhero.utils.fmt import ts

    return f"-# ClashHero started tracking {clans} on {ts(day, 'D')}, after that season."


LAST = SimpleNamespace(value="last")  # /capital contributions season:Last season


async def test_contributions_say_since_when_a_new_clan_is_counted(counted_since):
    added = dec(22, 17)
    assert await counted_since(added) == [since_line(added)]
    assert await counted_since(added, LAST) == [after_line(added)]
    assert await counted_since(datetime(2026, 11, 20, tzinfo=UTC)) == []


async def test_a_season_from_before_the_clan_was_added_has_no_total_of_zero(counted_since):
    head, ended, _ = await counted_since(dec(22), LAST, word="")
    assert head == "ClashHero has no contributions recorded in the season Nov 2 – Nov 30, 2026."
    assert "Season ended " in ended
    # This season goes on.
    assert (await counted_since(dec(22), word=""))[-1] == "No contributions recorded yet."


@pytest.fixture
async def contributions(db, monkeypatch):
    """The description of /capital contributions on December 24, for what everybody gave this season:
    (tag, name, gold, the clan they're in now)."""
    from clashhero.cogs.capital import Capital

    for module in ("utils.seasons", "cogs.capital"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: dec(24, 10))
    await add_clan(db)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")

    async def page(*givers):
        await db.executemany(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
            [(tag, name, clan) for tag, name, _, clan in givers],
        )
        await db.executemany(
            "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) "
            "VALUES ('2026-11-30', ?, '#C', ?)",
            [(tag, gold) for tag, _, gold, _ in givers],
        )
        inter, bot = interaction(db, guild_id=1)
        await Capital.contributions.callback(Capital(bot), inter, None, None)
        return inter.response.sent[0]["embed"].description

    return page


HAS_LEFT = "\n-# \\* = has left the clan since"


async def test_contributions_mark_who_has_left_the_clan(contributions):
    """Their gold counts, but they aren't its members any more, also when they're in a sister clan."""
    text = await contributions(
        ("#2PP", "Alice", 500, "#C"), ("#2QQ", "Bob", 900, "#2VV"), ("#2LL", "Carol", 100, None)
    )
    assert text.startswith("**1,500** from **3** players\n")
    table = "```\n#  GOLD  NAME\n1   900  Bob*\n2   500  Alice\n3   100  Carol*\n```"
    assert text.endswith(f"{table}{HAS_LEFT}")


async def test_nothing_is_explained_while_everybody_is_still_there(contributions):
    text = await contributions(("#2PP", "Alice", 1500, "#C"))
    assert text.startswith("**1,500** from **1** player\n") and text.endswith("1  1,500  Alice\n```")


async def test_the_mark_of_who_has_left_is_never_cut(contributions):
    from clashhero.cogs._war_embeds import SMALL_PHONE_WIDTH

    long = [(f"#2P{n}", name, 1_234_567, None) for n, name in enumerate(("Sir Lancelot 15", "江" * 15))]
    text = await contributions(*long)
    [_, *rows] = code_blocks(text)[0]
    assert rows[0].endswith("  Sir Lancelot 15*") and rows[1].endswith("江…*")
    assert widest(text) <= SMALL_PHONE_WIDTH


async def test_givers_with_one_name_show_their_tags(contributions):
    text = await contributions(("#2PP", "Alice", 500, "#C"), ("#2QQ", "Alice", 900, None))
    assert "Alice #2QQ*\n" in text and "Alice #2PP\n" in text


async def test_a_new_season_starts_without_a_total_of_zero(contributions):
    text = await contributions()
    assert text.startswith("Season ends <t:") and "0" not in text.split("\n")[-1]
    assert text.endswith("\n\nNo contributions recorded yet.") and "**0**" not in text


@pytest.mark.parametrize(
    ("moves", "since"),
    [
        ([datetime(2026, 11, 20, tzinfo=UTC), dec(20)], None),  # counted from the season's start
        ([dec(5), dec(20)], dec(5)),
        ([datetime(2026, 11, 20, tzinfo=UTC)], dec(22)),  # not yet in this season
        ([dec(23)], dec(22)),
    ],
)
async def test_a_clan_added_again_is_counted_since_it_was_first_tracked(db, counted_since, moves, since):
    """Its earlier numbers stay. The joins and leaves seen back then show that it was tracked."""
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) "
        "VALUES ('#C', '#A', 'join', ?)",
        [(at.isoformat(),) for at in moves],
    )
    assert await counted_since(dec(22)) == ([since_line(since)] if since else [])


NAMES = {"#C": "Main", "#2": "Se_cond"}
EARLIER = datetime(2026, 10, 1, tzinfo=UTC)
WHOLE = "-# Donations cover the whole season."  # the game counts them itself


async def added_on(db, days):
    """The server's clans, each added at its time, with Alice in the first of them."""
    await db.execute(
        "INSERT OR IGNORE INTO players (player_tag, name, clan_tag, updated_at) "
        "VALUES ('#A', 'Alice', '#C', 'x')"
    )
    for tag, at in days.items():
        await db.add_guild_clan(1, tag)
        await db.execute("UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?", (at.isoformat(), tag))


def counted(name, day):
    from clashhero.utils.fmt import ts

    return f"-# {name}: counted since {ts(day, 'D')}"


@pytest.mark.parametrize(
    ("days", "lines"),
    [
        ({"#C": EARLIER, "#2": EARLIER}, []),
        ({"#C": dec(10)}, [since_line(dec(10))]),
        ({"#C": dec(10, 9), "#2": dec(10, 8)}, [since_line(dec(10, 8), "these clans")]),
        ({"#C": EARLIER, "#2": dec(12)}, [counted("Se\\_cond", dec(12))]),
        ({"#C": dec(12), "#2": dec(10)}, [counted("Se\\_cond", dec(10)), counted("Main", dec(12))]),
    ],
)
async def test_the_capital_board_says_since_when_new_clans_are_counted(db, days, lines):
    from clashhero.cogs.autoboards import render_body

    await added_on(db, days)
    body = (await render_body(db, "capital", list(days), NAMES, dec(24, 10))).split("\n")
    assert body[1 : 1 + len(lines)] == lines and body[-1].startswith("No capital gold contributions recorded")
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) "
        "VALUES ('2026-11-30', '#A', '#C', 900)"
    )
    body = (await render_body(db, "capital", list(days), NAMES, dec(24, 10))).split("\n")
    assert [line for line in body if line.startswith("-#")] == lines and body[1 : 1 + len(lines)] == lines


@pytest.fixture
def best_lines(db, monkeypatch):
    """The small print of /summary best on December 24, with some gold recorded in one season."""
    from clashhero.cogs.summary import Summary

    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: dec(24, 10))

    async def lines(days, season, recorded):
        await added_on(db, days)
        await db.execute(
            "INSERT OR REPLACE INTO season_stats (season_id, player_tag, clan_tag, capital_gold) "
            "VALUES (?, '#A', '#C', 900)",
            (recorded,),
        )
        e = await Summary(SimpleNamespace(db=db, coc=None))._page_best(1, list(days), NAMES, season)
        notes = [f.value for f in e.fields if f.name == "\u200b"]  # behind the lists, if there are any
        return [line for text in (e.description or "", *notes) for line in text.splitlines()]

    return lines


@pytest.mark.parametrize(
    ("days", "current", "previous"),
    [
        ({"#C": dec(10)}, [since_line(dec(10)), WHOLE], [after_line(dec(10))]),
        (
            {"#C": EARLIER, "#2": dec(12)},
            [counted("Se\\_cond", dec(12)), WHOLE],
            [after_line(dec(12), "Se\\_cond")],
        ),
        (
            {"#C": dec(10), "#2": dec(12)},
            [counted("Main", dec(10)), counted("Se\\_cond", dec(12)), WHOLE],
            ["-# ClashHero started tracking these clans after that season."],
        ),
        ({"#C": EARLIER}, [], []),
    ],
)
async def test_the_best_performers_say_since_when_new_clans_are_counted(best_lines, days, current, previous):
    assert await best_lines(days, "current", "2026-11-30") == current
    nothing = "Nothing recorded in the season Nov 2 – Nov 30, 2026."
    assert await best_lines(days, "previous", "2026-11-30") == [nothing, *previous]


async def test_the_best_of_last_season_say_which_numbers_cover_it_all(best_lines):
    added = datetime(2026, 11, 10, tzinfo=UTC)  # during that season
    assert (await best_lines({"#C": added}, "previous", "2026-11-30"))[1:] == [since_line(added)]
    assert await best_lines({"#C": added}, "previous", "2026-11-02") == [since_line(added), WHOLE]
    assert await best_lines({"#C": dec(10)}, "previous", "2026-11-02") == [after_line(dec(10))]


def test_games_text():
    from clashhero.cogs._live_embeds import games_text
    from clashhero.cogs.clangames import month_label

    rows = [
        {"player_tag": "#B", "name": "B", "points": 1000},
        {"player_tag": "#A", "name": "A", "points": 4000},
    ]
    text = games_text(rows, clan_games_by_id("2026-10"))
    head, board = text.split("\n```\n", 1)
    assert head == (
        "**5,000** clan points · tier **1**/6\n▰▰▰▰▰▱▱▱▱▱▱▱ **2,500** to tier 2\n"
        "**2** players took part · ✅ **1** reached **4,000**\n-# Up to **10,000** points count per player"
    )
    assert "  4,000  A ✅" in board and "B ✅" not in board  # the mark goes after the name, last
    assert month_label("2026-11") == "November 2026" and month_label("soon") == "soon"


async def test_clangames_command(db):
    from clashhero.cogs.clangames import ClanGames

    await seed_raid(db)
    await add_clan(db)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-10', '#A', '#C', 4000, 'x')"
    )
    inter, bot = interaction(db, guild_id=1)
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, "2026-10", None, True)
    e = inter.response.sent[0]["embed"]
    assert e.title == "Clan Games · October 2026" and e.author.name == "Main"
    assert e.description.startswith("**4,000** clan points · tier **1**/6\n")
    assert (e.fields[0].name, e.fields[0].value) == ("▼ No points recorded (2)", "Bob, Dan")


async def test_clangames_counts_each_player_up_to_10000_unless_a_cap_is_given(db):
    from clashhero.cogs.clangames import ClanGames

    await seed_raid(db)
    await add_clan(db)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-10', '#A', '#C', 10450, 'x'), ('2026-10', '#B', '#C', 1000, 'x')"
    )
    inter, bot = interaction(db, guild_id=1)
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, "2026-10", None, False)
    usual = inter.response.sent[0]["embed"].description
    assert usual.startswith("**11,000** clan points")  # 10,450 counts as 10,000
    assert "Up to **10,000** points count per player" in usual
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, "2026-10", 12000, False)
    raised = inter.response.sent[1]["embed"].description
    assert raised.startswith("**11,450** clan points")
    assert "Up to **12,000** points count per player" in raised


def test_a_raised_cap_can_be_given():
    from clashhero.cogs.clangames import ClanGames
    from clashhero.cogs.live import Live

    for command in (ClanGames.clangames, Live.live_games):
        cap = next(p for p in command.parameters if p.name == "cap")
        assert "(default: 10,000)" in cap.description and cap.max_value > cr.GAMES_PLAYER_CAP
