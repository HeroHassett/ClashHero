from datetime import UTC, datetime

import pytest

from clashhero.repos import capital as cr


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


async def test_raid_weekends(db):
    await seed_raid(db)
    latest = await cr.raid_weekend(db, "#C")
    assert latest["total_loot"] == 50000
    assert (await cr.raid_weekend(db, "#C", 1))["state"] == "ended"
    assert await cr.raid_weekend(db, "#C", 5) is None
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
    assert rows == [{"player_tag": "#A", "points": 1200, "name": "Alice"}]
    missing = await cr.clan_games_missing(db, "#C", "2026-11")
    assert [m["player_tag"] for m in missing] == ["#B", "#D"]


# ------------------------------------------------------------------ displays


class FakeResponse:
    def __init__(self):
        self.sent = []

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


def test_raid_weekend_text():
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
    members = [{"name": "Alice", "attacks": 6, "attack_limit": 6, "loot": 30000}]
    head, board = raid_weekend_text(summary, members).split("\n\n")
    assert head.split("\n") == [
        f"**Ended** · {ts(summary['start_time'], 'd')} – {ts(summary['end_time'], 'd')}",
        "**50,000** Capital Gold looted",
        "**30** attacks · **12** districts destroyed",
        "**216** medals per attack · **350** for defense",
        "**1,646** with all 6 attacks",
    ]
    assert board.startswith("```") and "30,000" in board and "6/6" in board
    ongoing = raid_weekend_text(
        {**summary, "state": "ongoing", "offensive_reward": 0, "defensive_reward": 0}, []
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


def test_history_text():
    from clashhero.cogs.capital import history_text

    rows = [
        {"start_time": "2026-11-06T07:00", "name": "Alice", "attacks": 6, "attack_limit": 6, "loot": 30000},
        {"start_time": "2026-10-30T07:00", "name": "Alice", "attacks": 5, "attack_limit": 6, "loot": 20000},
    ]
    text = history_text(rows, one_player=True)
    assert text.startswith("**50,000** Capital Gold looted in **2** raid weekends\n**11** attacks")
    assert "WEEKEND" in text and "PLAYER" not in text
    assert "PLAYER" in history_text(rows, one_player=False)
    assert history_text([], one_player=False) == "No raids recorded yet."


async def test_raids_and_history_commands(db):
    from clashhero.cogs.capital import Capital

    await seed_raid(db)
    await add_clan(db)
    inter, bot = interaction(db, guild_id=1)
    await Capital.raids.callback(Capital(bot), inter, None, 0)
    [msg] = inter.followup.sent
    e = msg["embed"]
    assert (
        e.title == "Raid weekend" and e.author.name == "Main" and e.author.icon_url == "https://badge/c.png"
    )
    assert "**50,000** Capital Gold looted" in e.description and "Alice" in e.description
    assert e.fields[0].name == "▼ Not raided yet (1)" and e.fields[0].value == "Dan"  # still on
    await Capital.raids.callback(Capital(bot), inter, None, 1)
    assert inter.followup.sent[-1]["embed"].fields[0].name == "▼ Didn't raid (3)"

    await db.link_player("#A", 1)  # the caller's only account
    inter, bot = interaction(db)
    await Capital.history.callback(Capital(bot), inter, None, None)
    e = inter.response.sent[0]["embed"]
    assert e.title == "Alice (#A)" and e.url.endswith("tag=A")
    assert e.description.startswith("**30,000** Capital Gold looted in **1** raid weekend\n")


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

    async def lines(added, season=None):
        await db.execute("UPDATE guild_clans SET added_at = ?", (added.isoformat(),))
        inter, bot = interaction(db, guild_id=1)
        await Capital.contributions.callback(Capital(bot), inter, None, season)
        shown = inter.response.sent[0]["embed"].description.split("\n")
        return [line for line in shown if "tracking" in line]

    return lines


def since_line(day):
    from clashhero.utils.fmt import ts

    return f"-# Counted since {ts(day, 'D')}, when ClashHero started tracking this clan."


async def test_contributions_say_since_when_a_new_clan_is_counted(counted_since):
    from types import SimpleNamespace as NS

    added = dec(22, 17)
    assert await counted_since(added) == [since_line(added)]
    assert await counted_since(added, NS(value="last")) == []  # nothing was counted then
    assert await counted_since(datetime(2026, 11, 20, tzinfo=UTC)) == []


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


def test_games_embed_text():
    from clashhero.cogs.clangames import games_embed_text, month_label

    s = cr.summarize_games(
        [
            {"player_tag": "#A", "name": "A", "points": 4000},
            {"player_tag": "#B", "name": "B", "points": 1000},
        ]
    )
    text = games_embed_text(s, "Ends soon")
    head, board = text.split("\n\n")
    assert head == "**5,000** clan points · tier **1**/6\n▰▰▰▰▰▱▱▱▱▱▱▱ **2,500** to tier 2\nEnds soon"
    assert "  4,000  A ✅" in board and "B ✅" not in board  # the mark goes after the name, last
    assert month_label("2026-11") == "November 2026" and month_label("soon") == "soon"


async def test_clangames_command(db):
    from clashhero.cogs.clangames import ClanGames

    await seed_raid(db)
    await add_clan(db)
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-10', '#A', '#C', 4000, 'x')"
    )
    inter, bot = interaction(db, guild_id=1)
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, "2026-10", None, True)
    e = inter.response.sent[0]["embed"]
    assert e.title == "Clan Games October 2026" and e.author.name == "Main"
    assert e.description.startswith("**4,000** clan points · tier **1**/6\n")
    assert (e.fields[0].name, e.fields[0].value) == (
        "▼ No points recorded (2 of today's members)",
        "Bob, Dan",
    )


async def test_clangames_counts_each_player_up_to_10000_unless_a_cap_is_given(db):
    from clashhero.cogs.clangames import ClanGames

    await seed_raid(db)
    await add_clan(db)
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES ('2026-10', '#A', '#C', 10450, 'x'), ('2026-10', '#B', '#C', 1000, 'x')"
    )
    inter, bot = interaction(db, guild_id=1)
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, "2026-10", None, False)
    usual = inter.response.sent[0]["embed"].description
    assert usual.startswith("**11,000** clan points") and "cap **" not in usual  # 10,450 counts as 10,000
    await ClanGames.clangames.callback(ClanGames(bot), inter, None, "2026-10", 12000, False)
    raised = inter.response.sent[1]["embed"].description
    assert raised.startswith("**11,450** clan points") and "cap **12,000** per player" in raised


def test_a_raised_cap_can_be_given():
    from clashhero.cogs.clangames import ClanGames
    from clashhero.cogs.live import Live

    for command in (ClanGames.clangames, Live.live_games):
        cap = next(p for p in command.parameters if p.name == "cap")
        assert "(default 10000)" in cap.description and cap.max_value > cr.GAMES_PLAYER_CAP
