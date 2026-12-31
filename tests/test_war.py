import asyncio
from datetime import UTC, datetime, timedelta
from itertools import permutations
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs._war_embeds import (
    cwl_season_block,
    history_embed,
    lineup_embed,
    period_bounds,
    th_columns,
    triple_rate_lines,
    war_overview_embed,
)
from clashhero.repos import war as wr
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import clan_link, player_link
from clashhero.utils.resolve import ResolveError

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


async def add_war(
    db, clan="#C", *, war_type="random", state="warEnded", days_ago=1, per=2, season=None, rnd=None, opp="Opp"
):
    prep = (NOW - timedelta(days=days_ago)).isoformat()
    result = "win" if state == "warEnded" else None  # an ended war seen to the end has its result
    return await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, cwl_round, "
        "state, team_size, attacks_per_member, preparation_start, result) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (clan, "#O" + opp, opp, war_type, season, rnd, state, 2, per, prep, result),
    )


async def add_member(db, war_id, tag, name, th, pos, opp=False):
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?,?,?,?,?,?)",
        (war_id, tag, name, th, pos, int(opp)),
    )


async def in_clan(db, *players, clan="#C"):
    """The clan's members now (tag, name). Whoever isn't one has left it."""
    for player in players:
        await db.execute(
            "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES (?, ?, ?, 'x')",
            (*player, clan),
        )


async def add_attack(
    db,
    war_id,
    order,
    att,
    dfn,
    stars,
    dest,
    att_th,
    def_th,
    *,
    opp=False,
    fresh=True,
    new_stars=None,
    seen=NOW,
):
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
        "destruction, is_fresh, new_stars, attacker_th, defender_th, is_opponent, seen_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            war_id,
            order,
            att,
            dfn,
            stars,
            dest,
            int(fresh),
            stars if new_stars is None else new_stars,
            att_th,
            def_th,
            int(opp),
            seen.isoformat(),
        ),
    )


@pytest.fixture
async def seeded(db):
    """One ended regular war: Alice (TH16) 3★ up + 2★ even; Bob missed both; enemy tripled Bob."""
    w = await add_war(db)
    await add_member(db, w, "#A", "Alice", 16, 1)
    await add_member(db, w, "#B", "Bob", 15, 2)
    await add_member(db, w, "#X", "Xeno", 17, 1, opp=True)
    await add_member(db, w, "#Y", "Yan", 16, 2, opp=True)
    await add_attack(db, w, 1, "#A", "#X", 3, 100.0, 16, 17)
    await add_attack(db, w, 2, "#A", "#Y", 2, 80.0, 16, 16)
    await add_attack(db, w, 3, "#Y", "#B", 3, 100.0, 16, 15, opp=True)
    await add_attack(db, w, 4, "#X", "#A", 1, 50.0, 17, 16, opp=True)
    return w


def test_th_bucket():
    assert wr.th_bucket(15, 16) == "up"
    assert wr.th_bucket(16, 16) == "even"
    assert wr.th_bucket(16, 14) == "down"
    assert wr.th_bucket(None, 14) == "even"


def test_summarize_attacks_and_buckets():
    rows = [
        {"stars": 3, "destruction": 100, "is_fresh": 1, "attacker_th": 16, "defender_th": 17},
        {"stars": 2, "destruction": 80, "is_fresh": 0, "attacker_th": 16, "defender_th": 16},
        {"stars": 0, "destruction": 20, "is_fresh": 1, "attacker_th": 16, "defender_th": 15},
    ]
    s = wr.summarize_attacks(rows, missed=1)
    assert (s.attacks, s.triples, s.zeros, s.missed, s.possible) == (3, 1, 1, 1, 4)
    assert s.town_hall == 16  # from the latest attack
    assert s.avg_stars == pytest.approx(5 / 3)
    assert s.fresh_triple_rate == 0.5
    assert s.bucket_rate("up") == (1, 1.0)
    assert s.bucket_rate("down") == (1, 0.0)


def test_summarize_defenses():
    d = wr.summarize_defenses([{"stars": 3, "destruction": 100}, {"stars": 1, "destruction": 40}])
    assert d.hold_rate == 0.5 and d.avg_stars == 2 and d.town_hall is None
    d = wr.summarize_defenses(
        [{"stars": 1, "destruction": 40, "defender_th": 15}, {"stars": 0, "destruction": 9}]
    )
    assert d.town_hall == 15


def test_remaining_attacks():
    members = [{"tag": "#A", "name": "A", "map_position": 2}, {"tag": "#B", "name": "B", "map_position": 1}]
    left = wr.remaining_attacks(members, [{"attacker_tag": "#A"}, {"attacker_tag": "#A"}], 2)
    assert [(m["tag"], n) for m, n in left] == [("#B", 2)]


async def test_missed_attacks(db, seeded):
    missed = await wr.missed_attacks(db, seeded)
    assert [(m["player_tag"], m["used"], m["allowed"]) for m in missed] == [("#B", 0, 2)]


async def test_attack_leaderboard_includes_missers(db, seeded):
    rows = dict(await wr.attack_leaderboard(db, ["#C"]))
    assert rows["#A"].attacks == 2 and rows["#A"].triples == 1 and rows["#A"].missed == 0
    assert rows["#B"].attacks == 0 and rows["#B"].missed == 2
    assert await wr.attack_leaderboard(db, ["#C"], war_type="cwl") == []
    th15 = await wr.attack_leaderboard(db, ["#C"], town_hall=15)
    assert [(t, s.attacks, s.missed) for t, s in th15] == [("#B", 0, 2)]  # the TH15s' missed attacks too


async def test_defense_leaderboard(db, seeded):
    rows = dict(await wr.defense_leaderboard(db, ["#C"]))
    assert rows["#B"].triples_allowed == 1 and rows["#B"].hold_rate == 0
    assert rows["#A"].hold_rate == 1
    assert (rows["#A"].town_hall, rows["#B"].town_hall) == (16, 15)


async def test_leaderboards_carry_town_hall(db, seeded):
    rows = dict(await wr.attack_leaderboard(db, ["#C"]))
    assert rows["#A"].town_hall == 16 and rows["#B"].town_hall == 15  # Bob never attacked: from the lineup


async def test_count_wars(db, seeded):
    await add_war(db, war_type="cwl", season="2026-11", rnd=1, days_ago=3, opp="R1")
    await add_war(db, state="preparation", days_ago=0, opp="Next")  # not started: not counted
    await add_war(db, days_ago=40, opp="Old")
    assert await wr.count_wars(db, ["#C"]) == 3
    assert await wr.count_wars(db, ["#C"], war_type="cwl") == 1
    assert await wr.count_wars(db, ["#C"], since=NOW - timedelta(days=30)) == 2
    assert await wr.count_wars(db, ["#C"], until=NOW - timedelta(days=30)) == 1
    assert await wr.count_wars(db, []) == 0


async def test_player_war_history(db, seeded):
    h = await wr.player_war_history(db, ["#A"], since=NOW - timedelta(days=30))
    assert h.wars == 1 and h.offense.attacks == 2 and h.defense.defenses == 1
    assert h.recent[0]["attack_order"] == 2  # most recent first
    old = await wr.player_war_history(db, ["#A"], since=NOW)
    assert old.wars == 0 and old.offense.attacks == 0


async def test_period_filter_excludes_old_wars(db, seeded):
    week = period_bounds("7d", NOW)
    w = await add_war(db, days_ago=40)
    await add_member(db, w, "#A", "Alice", 16, 1)
    await add_attack(db, w, 1, "#A", "#Z", 0, 10.0, 16, 16)
    rows = dict(await wr.attack_leaderboard(db, ["#C"], since=week.since, until=week.until))
    assert rows["#A"].attacks == 2


def test_period_bounds():
    month = period_bounds("30d", NOW)
    assert month.since == NOW - timedelta(days=30) and month.until is None
    last = period_bounds("last_season", NOW)
    assert last.since < last.until <= NOW
    ever = period_bounds("all", NOW)
    assert ever.since is None and ever.until is None
    assert period_bounds(None, NOW) == month


def test_a_season_is_named_by_its_days():
    """ "Last season" in a message from last week says nothing about which days were counted."""
    this, last = period_bounds("season", NOW), period_bounds("last_season", NOW)
    assert (this.label, last.label) == ("season Nov 2 – Nov 30, 2026", "season Oct 5 – Nov 2, 2026")
    assert this.reach == "since the season started on Nov 2"
    assert last.reach == "in the season Oct 5 – Nov 2, 2026"
    # Its id is the season's own, so a button stays with it once the next one has begun.
    later = NOW + timedelta(days=28)
    again = period_bounds(this.id, later)
    assert (again.since, again.until, again.label) == (this.since, this.until, this.label)
    assert again.reach == "in the season Nov 2 – Nov 30, 2026"


def test_cwl_standings_win_bonus_and_prep():
    wars = [
        dict(
            clan_tag="#A",
            clan_name="A",
            clan_stars=20,
            clan_destruction=80.0,
            clan_attacks=15,
            opp_tag="#B",
            opp_name="B",
            opp_stars=18,
            opp_destruction=90.0,
            opp_attacks=15,
            team_size=15,
            state="warEnded",
        ),
        dict(
            clan_tag="#C",
            clan_name="C",
            clan_stars=25,
            clan_destruction=70.0,
            opp_tag="#D",
            opp_name="D",
            opp_stars=25,
            opp_destruction=70.0,
            team_size=15,
            state="warEnded",
        ),
        dict(
            clan_tag="#A",
            clan_name="A",
            clan_stars=5,
            clan_destruction=30.0,
            opp_tag="#C",
            opp_name="C",
            opp_stars=3,
            opp_destruction=20.0,
            team_size=15,
            state="inWar",
        ),
        dict(clan_tag="#E", clan_name="E", opp_tag="#E", opp_name="E", state="preparation"),
    ]
    rows = wr.cwl_standings(wars)
    by = {s.tag: s for s in rows}
    assert by["#A"].total_stars == 20 + 5 + 10 and by["#A"].wins == 1
    assert by["#B"].losses == 1 and by["#C"].ties == 1 and by["#D"].ties == 1
    assert by["#C"].total_stars == 28  # in-progress war counts stars but no bonus
    assert rows[0].tag == "#A" and by["#E"].total_stars == 0


def test_war_result():
    assert wr.war_result(10, 10, 80.0, 70.0) == "win"
    assert wr.war_result(9, 10, 99.0, 1.0) == "lose"
    assert wr.war_result(10, 10, 50.0, 50.0) == "tie"


async def test_cwl_member_stats_and_history(db):
    w1 = await add_war(db, war_type="cwl", season="2026-11", rnd=1, per=1, days_ago=5, opp="R1")
    w2 = await add_war(db, war_type="cwl", season="2026-11", rnd=2, per=1, days_ago=4, opp="R2")
    for w in (w1, w2):
        await add_member(db, w, "#A", "Alice", 16, 1)
        await add_member(db, w, "#E", "Enemy", 16, 1, opp=True)
    await add_attack(db, w1, 1, "#A", "#E", 3, 100.0, 16, 16)
    await add_attack(db, w1, 2, "#E", "#A", 2, 70.0, 16, 16, opp=True)
    stats = await wr.cwl_member_stats(db, "#C", "2026-11")
    a = stats[0]
    assert (a.rounds, a.attacks, a.missed, a.stars, a.triples, a.stars_allowed) == (2, 1, 1, 3, 1, 2)
    hist = await wr.player_cwl_history(db, ["#A"], "2026-11")
    assert [h["cwl_round"] for h in hist] == [2, 1]
    assert hist[1]["attack"]["stars"] == 3
    assert (hist[1]["defenses"], hist[1]["stars_allowed"]) == (1, 2)
    assert hist[0]["attack"] is None and (hist[0]["defenses"], hist[0]["stars_allowed"]) == (0, 0)
    assert hist[1]["attack"]["target_pos"] == 1  # from war_members when defender_pos is missing
    assert hist[0]["clan_name"] is None  # clan not stored yet


async def test_cwl_history_counts_every_attack_on_a_base_like_the_defense_page(db):
    w = await add_war(db, war_type="cwl", season="2026-11", rnd=1, per=1)
    await add_member(db, w, "#A", "Alice", 16, 1)
    for order, (attacker, stars) in enumerate((("#E", 2), ("#F", 3)), 1):
        await add_member(db, w, attacker, attacker, 16, order, opp=True)
        await add_attack(db, w, order, attacker, "#A", stars, 80.0, 16, 16, opp=True)
    [page] = await wr.cwl_member_stats(db, "#C", "2026-11")
    [row] = await wr.player_cwl_history(db, ["#A"])
    assert (page.defenses, page.stars_allowed) == (2, 5)
    assert (row["defenses"], row["stars_allowed"]) == (2, 5)
    assert "**2** defenses" in cwl_season_block([row]) and "**5** stars against" in cwl_season_block([row])


async def test_cwl_history_clan_name_and_stored_position(db):
    await db.execute(
        "INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Heroes', ?)", (NOW.isoformat(),)
    )
    w = await add_war(db, war_type="cwl", season="2026-11", rnd=1, per=1, opp="R1")
    await add_member(db, w, "#A", "Alice", 16, 3)
    await add_member(db, w, "#E", "Enemy", 16, 1, opp=True)
    await add_attack(db, w, 1, "#A", "#E", 2, 80.0, 16, 16)
    await db.execute("UPDATE war_attacks SET defender_pos = 7 WHERE war_id = ?", (w,))
    (h,) = await wr.player_cwl_history(db, ["#A"])
    assert (h["clan_name"], h["map_position"], h["attack"]["target_pos"]) == ("Heroes", 3, 7)


async def test_cwl_history_marks_rounds_whose_attacks_were_not_all_seen(db):
    """A round the bot never saw end (no result) may lack attacks that were made: the history
    says so instead of showing a miss."""

    async def round_(rnd, *, result="win", clan_attacks=1):
        w = await add_war(
            db, war_type="cwl", season="2026-11", rnd=rnd, per=1, days_ago=4 - rnd, opp=f"R{rnd}"
        )
        await db.execute(
            "UPDATE wars SET result = ?, clan_attacks = ? WHERE id = ?", (result, clan_attacks, w)
        )
        await add_member(db, w, "#A", "Alice", 16, 1)
        await add_member(db, w, "#B", "Bob", 16, 2)
        await add_attack(db, w, 1, "#B", "#E", 3, 100.0, 16, 16)
        return w

    await round_(1)
    await round_(2, result=None)  # its end was missed: Alice's attack may just not be stored
    await round_(3, clan_attacks=2)  # the war counts an attack of ours that wasn't stored
    hist = {h["cwl_round"]: h for h in await wr.player_cwl_history(db, ["#A"])}
    assert {r: bool(h["all_seen"]) for r, h in hist.items()} == {1: True, 2: False, 3: False}


async def test_callers(db, seeded):
    alice = {"player_tag": "#A", "user_id": 5, "note": "hit me", "assigned_by": 5}
    bob = {"player_tag": "#B", "user_id": 6, "note": None, "assigned_by": 6}
    assert await wr.set_caller(db, 1, seeded, 1, **alice)
    assert not await wr.set_caller(db, 1, seeded, 1, **bob)  # it isn't free any more
    [first] = await wr.get_callers(db, 1, seeded)
    assert first["player_tag"] == "#A"
    assert await wr.set_caller(db, 1, seeded, 1, **bob, replaces=first)
    rows = await wr.get_callers(db, 1, seeded)
    assert [(r["position"], r["player_tag"]) for r in rows] == [(1, "#B")]
    assert await wr.clear_caller(db, 1, seeded, 1) == 1
    assert await wr.get_callers(db, 1, seeded) == []


async def test_calls_are_private_to_each_server(db, seeded):
    # Server 1 tracks its own clan; server 2 (the opponent) adds the same clan to snoop.
    await wr.set_caller(db, 1, seeded, 3, player_tag="#A", user_id=5, note="ring base", assigned_by=5)
    assert await wr.get_callers(db, 2, seeded) == []  # can't see it
    assert await wr.clear_caller(db, 2, seeded) == 0  # can't clear it
    assert await wr.clear_caller(db, 2, seeded, 3) == 0
    assert [c["note"] for c in await wr.get_callers(db, 1, seeded)] == ["ring base"]


async def test_old_shared_calls_move_to_the_owning_server(tmp_path):
    from clashhero.db import Database

    path = tmp_path / "old.db"
    db = Database(path)
    await db.connect()
    await db.add_guild_clan(7, "#OURS")
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, war_type, state, preparation_start) "
        "VALUES ('#OURS', 'cwl', 'inWar', 'x')"
    )
    await db.execute(
        "INSERT INTO war_callers (war_id, position, player_tag, user_id, assigned_by) "
        "VALUES (?, 4, '#A', 5, 5)",
        (war_id,),
    )
    await db.close()
    db = Database(path)  # restart runs the one-time move
    await db.connect()
    assert [(c["position"], c["player_tag"]) for c in await wr.get_callers(db, 7, war_id)] == [(4, "#A")]
    assert await db.fetchval("SELECT COUNT(*) FROM war_callers") == 0
    await db.close()


async def test_current_war_and_names(db, seeded):
    w = await wr.current_war(db, "#C")
    assert w["id"] == seeded
    names = await wr.player_names(db, ["#A", "#X"])
    assert names == {"#A": "Alice", "#X": "Xeno"}


# ------------------------------------------------------------------ embed builders


def fake_war(state="inWar"):
    t = NS(time=NOW)
    ours = NS(
        tag="#C",
        name="Us",
        badge=NS(url="https://badge/us.png"),
        stars=5,
        destruction=60.0,
        attacks_used=3,
        members=[
            NS(tag="#A", name="Alice", town_hall=16, map_position=1),
            NS(tag="#B", name="Bob", town_hall=15, map_position=2),
        ],
    )
    theirs = NS(
        tag="#O",
        name="Them",
        badge=NS(url="https://badge/them.png"),
        stars=2,
        destruction=40.0,
        attacks_used=2,
        members=[
            NS(tag="#X", name="Xeno", town_hall=16, map_position=1),
            NS(tag="#Y", name="Yan", town_hall=16, map_position=2),
        ],
    )
    return NS(
        state=state,
        clan=theirs,
        opponent=ours,
        team_size=2,
        attacks_per_member=2,
        is_cwl=False,
        start_time=t,
        end_time=t,
        attacks=[NS(defender_tag="#X", stars=3)],
    )


def test_war_embeds():
    color = discord.Color.blue()
    e = war_overview_embed(fake_war(), "#C", color)
    # Our clan (badge, linked) as the author; the opponent linked in the title, its badge as the thumbnail.
    assert (e.author.name, e.author.url, e.author.icon_url) == ("Us", clan_link("#C"), "https://badge/us.png")
    assert (e.title, e.url, e.thumbnail.url) == ("War vs Them", clan_link("#O"), "https://badge/them.png")
    state, timer = e.description.split("\n")
    assert state == "**Battle day** · 2 vs 2"
    assert timer.startswith("▲ Winning · ends <t:")
    # A column per clan, ours first and named: score, attacks, then Town Halls lined up row for row.
    assert [(f.name, f.inline) for f in e.fields] == [("Us", True), ("Them", True)]
    assert e.fields[0].value.split("\n") == [
        "★ **5** · 60.00%",
        "⚔️ **3**/4 attacks",
        "",
        "TH16 **1**",
        "TH15 **1**",
    ]
    assert e.fields[1].value.split("\n") == [
        "★ **2** · 40.00%",
        "⚔️ **2**/4 attacks",
        "",
        "TH16 **2**",
        "TH15 –",
    ]

    prep = war_overview_embed(fake_war("preparation"), "#C", color, label="CWL round 3")
    assert prep.title == "CWL round 3 vs Them"
    assert prep.description.split("\n")[1].startswith("Battle day starts <t:")
    assert "★" not in prep.fields[0].value and prep.fields[0].value == "TH16 **1**\nTH15 **1**"

    ended = war_overview_embed(fake_war("warEnded"), "#C", color)
    assert ended.description.startswith("▲ **Victory** · 2 vs 2\nEnded <t:")

    lineup = lineup_embed(fake_war(), "#C", color)
    assert lineup.title == "War lineup vs Them" and lineup.author.name == "Us"
    assert "Alice" in lineup.description and "★★★" in lineup.description


def test_war_overview_icons(monkeypatch):
    icons = ("ui_war_star", "ui_sword", "ui_arrow_down", "th15", "th16")
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in icons})
    w = fake_war()
    w.opponent.stars = 1  # we're behind now
    e = war_overview_embed(w, "#C", discord.Color.blue())
    assert e.description.split("\n")[1].startswith("<:ui_arrow_down:1> Losing · ends <t:")
    assert e.fields[0].value.split("\n") == [
        "<:ui_war_star:1> **1** · 60.00%",
        "<:ui_sword:1> **3**/4 attacks",
        "",
        "<:th16:1> **1**",
        "<:th15:1> **1**",
    ]
    assert "`" not in e.description + "".join(f.value for f in e.fields)  # icons never go in code


def test_th_columns():
    w = fake_war()
    assert th_columns(w.opponent.members, w.clan.members) == (
        ["TH16 **1**", "TH15 **1**"],
        ["TH16 **2**", "TH15 –"],
    )
    assert th_columns([], []) == ([], [])


ALICE = {"#A": "Alice"}


async def fought_war(db, opp, *made, days_ago=1, war_type="random"):
    """An ended war with the attacks ``made``: (who, stars) or (who, stars, how many of them are new), in
    the order they were made."""
    w = await add_war(db, war_type=war_type, days_ago=days_ago, opp=opp, per=1 if war_type == "cwl" else 2)
    for pos, tag in enumerate(dict.fromkeys(who for who, *_ in made), 1):
        await add_member(db, w, tag, f"Player {tag}", 16, pos)
    for order, (who, stars, *new) in enumerate(made, 1):
        share = 100.0 if stars == 3 else 50.0
        new_stars = new[0] if new else None
        await add_attack(db, w, order, who, f"#X{order}", stars, share, 16, 16, new_stars=new_stars)
    return w


async def history_page(db, accounts=ALICE, period="all", war_type=None, **kw):
    """The page for these accounts (their names by tag), at the time the tests play."""
    time = period_bounds(period, NOW)
    h = await wr.player_war_history(db, list(accounts), since=time.since, until=time.until, war_type=war_type)
    return history_embed("Alice", time, h, discord.Color.blue(), accounts=accounts, **kw)


def recent_lines(e):
    """The lines of the recent attacks, by the name of their field (no-break spaces as plain ones)."""
    return {
        f.name: f.value.replace("\u00a0", " ").split("\n")
        for f in e.fields
        if f.name not in ("Offense", "Defense", "Three-star rate")
    }


def ago(days, style="R"):
    return f"<t:{int((NOW - timedelta(days=days)).timestamp())}:{style}>"


@pytest.fixture
def real_icons(monkeypatch):
    """Icons as long as the ones in Discord: three stars alone are 100 letters."""
    names = ("ui_star_old", "ui_star_new", "ui_arrow_down", "th16", "th17")
    icons = {n: f"<:{n}:13000000000000003{i:02}>" for i, n in enumerate(names, 10)}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    return icons


async def test_history_embed(db, seeded):
    h = await wr.player_war_history(db, ["#A"])
    e = history_embed("Alice", period_bounds("all"), h, discord.Color.blue(), accounts=ALICE, tag="#A")
    assert (e.title, e.url) == ("Alice (#A)", player_link("#A"))
    assert e.description.split("\n") == [
        "⚔️ **War history** · Regular wars and CWL · all time · **1** war",
        f"-# First war on record: {ago(1, 'D')}",
    ]
    offense, defense, rates, recent = (f.value for f in e.fields)
    assert [f.name for f in e.fields] == ["Offense", "Defense", "Three-star rate", "Recent attacks"]
    assert offense.split("\n") == ["⚔️ **2** attacks", "★ **2.50** avg stars", "**90.0%** avg destruction"]
    assert defense.split("\n") == [
        "🛡️ attacked **1** time",
        "**100%** held, not tripled",
        "★ **1.00** avg stars allowed",
    ]
    assert rates.split("\n") == [
        "★★★ **50%** of all attacks (1/2)",
        "**100%** against a higher Town Hall (1/1)",
        "**0%** against the same Town Hall (0/1)",
    ]
    # A no-break space inside an attack: a line that's too long breaks between two of them.
    attacks = "★★★\u00a0**100%**\u00a0TH17 ★★☆\u00a0**80%**\u00a0TH16"
    assert recent.split("\n") == [f"vs Opp · {ago(1)}", attacks]
    assert e.timestamp and not e.footer.text
    several = history_embed("Ann (2 accounts)", period_bounds("all"), h, discord.Color.blue(), accounts=ALICE)
    assert (several.title, several.url) == ("Ann (2 accounts)", None)


def test_the_three_star_rate_says_nothing_twice():
    """A line for what only some of the attacks were: none of them says nothing, all of them the same as
    the first line."""

    def summary(*attacks):
        rows = [
            {"stars": stars, "destruction": 100, "is_fresh": first, "attacker_th": 16, "defender_th": th}
            for stars, first, th in attacks
        ]
        return wr.summarize_attacks(rows)

    assert triple_rate_lines(summary((3, 1, 16), (2, 1, 16))) == "★★★ **50%** of all attacks (1/2)"
    mixed = summary((3, 1, 17), (2, 0, 16), (3, 1, 15))
    assert triple_rate_lines(mixed).split("\n") == [
        "★★★ **67%** of all attacks (2/3)",
        "**100%** as the first attack on a base (2/2)",
        "**100%** against a higher Town Hall (1/1)",
        "**0%** against the same Town Hall (0/1)",
        "**100%** against a lower Town Hall (1/1)",
    ]


async def test_recent_attacks_stand_below_their_war(db):
    await fought_war(db, "Old", ("#A", 3), ("#A", 1), days_ago=9)
    await fought_war(db, "League_1", ("#A", 2), days_ago=2, war_type="cwl")
    assert recent_lines(await history_page(db)) == {
        "Recent attacks": [
            f"vs League\\_1 · {ago(2)} · CWL",
            "★★☆ **50%** TH16",
            f"vs Old · {ago(9)}",
            "★★★ **100%** TH16 ★☆☆ **50%** TH16",  # in the order they were made
        ]
    }


async def test_a_war_is_as_long_ago_as_its_battle_day(db):
    war = await fought_war(db, "Opp", ("#A", 3), days_ago=4)
    await db.execute(
        "UPDATE wars SET start_time = ? WHERE id = ?", ((NOW - timedelta(days=3)).isoformat(), war)
    )
    assert recent_lines(await history_page(db))["Recent attacks"][0] == f"vs Opp · {ago(3)}"


async def test_with_several_accounts_each_ones_attacks_stand_with_its_name(db):
    await fought_war(db, "Opp", ("#B", 1), ("#A", 3), ("#B", 2), ("#A", 1), ("#D", 3))
    await fought_war(db, "Older", ("#B", 3), days_ago=5)
    accounts = {"#A": "Al_ice", "#B": "Bob", "#D": "Dee"}
    assert recent_lines(await history_page(db, accounts)) == {
        "Recent attacks": [
            f"vs Opp · {ago(1)}",
            "**Al\\_ice**",
            "★★★ **100%** TH16 ★☆☆ **50%** TH16",
            "**Bob**",
            "★☆☆ **50%** TH16 ★★☆ **50%** TH16",
            "**Dee** ★★★ **100%** TH16",
            f"vs Older · {ago(5)}",
            "**Bob** ★★★ **100%** TH16",
        ]
    }


async def test_accounts_of_the_same_name_have_their_tag(db):
    await fought_war(db, "Opp", ("#A", 3), ("#B", 1))
    assert recent_lines(await history_page(db, {"#A": "Alice", "#B": "Alice"}))["Recent attacks"][1:] == [
        "**Alice (#A)** ★★★ **100%** TH16",
        "**Alice (#B)** ★☆☆ **50%** TH16",
    ]


async def test_a_name_too_wide_for_a_phone_stands_above_its_attack(db):
    await fought_war(db, "Opp", ("#A", 3), ("#B", 3))
    wide = "龙" * 15
    assert recent_lines(await history_page(db, {"#A": wide, "#B": "Bob"}))["Recent attacks"][1:] == [
        f"**{wide}**",
        "★★★ **100%** TH16",
        "**Bob** ★★★ **100%** TH16",
    ]


async def test_the_recent_attacks_are_only_divided_between_two_wars(db, real_icons):
    """In two fields, the second with a name of its own: a field without one leaves a hole."""
    for n in range(1, 8):
        await fought_war(db, f"Opp {n}", ("#A", 3), ("#A", 3), days_ago=n)
    e = await history_page(db)
    recent, earlier = recent_lines(e).items()
    assert (recent[0], earlier[0]) == ("Recent attacks", "Earlier attacks")
    lines = recent[1] + earlier[1]
    assert lines[::2] == [f"vs Opp {n} · {ago(n)}" for n in range(1, 6)]  # the last ten attacks
    assert earlier[1][0].startswith("vs ")
    assert all(line.count("100%") == 2 for line in lines[1::2])
    assert all(len(f.value) <= 1024 for f in e.fields)


async def test_the_oldest_war_on_the_list_is_shown_whole(db):
    """With one of its two attacks it would look as if the other one had been missed."""
    for n in range(1, 10):
        await fought_war(db, f"League {n}", ("#A", 3), days_ago=n, war_type="cwl")
    await fought_war(db, "Opp", ("#A", 1), ("#A", 2), days_ago=20)
    await fought_war(db, "Older", ("#A", 3), days_ago=30)
    lines = [line for part in recent_lines(await history_page(db)).values() for line in part]
    assert lines[-2:] == [f"vs Opp · {ago(20)}", "★☆☆ **50%** TH16 ★★☆ **50%** TH16"]


FIVE = {f"#{c}": f"Account {c}" for c in "PYLQG"}


async def test_a_war_with_too_many_accounts_for_one_field_is_divided_between_two_of_them(db, real_icons):
    """Ten attacks of five accounts are more than a field holds: nobody's are left out, and the rest
    stands below the same war again."""
    await fought_war(db, "Opp", *[(tag, 3) for tag in [*FIVE, *FIVE]])
    (first, above), (second, below) = recent_lines(await history_page(db, FIVE)).items()
    assert (first, second) == ("Recent attacks", "Recent attacks (cont.)")
    assert above[0] == below[0] == f"vs Opp · {ago(1)}"
    lines = above[1:] + below[1:]
    assert lines[::2] == [f"**{name}**" for name in FIVE.values()]
    assert all(line.count("100%") == 2 for line in lines[1::2])


async def test_an_earlier_war_that_goes_on_has_the_name_of_its_field(db, real_icons):
    await fought_war(db, "New", ("#P", 3), days_ago=1)
    await fought_war(db, "Opp", *[(tag, 3) for tag in [*FIVE, *FIVE]], days_ago=2)
    assert {name: lines[0] for name, lines in recent_lines(await history_page(db, FIVE)).items()} == {
        "Recent attacks": f"vs New · {ago(1)}",
        "Earlier attacks": f"vs Opp · {ago(2)}",
        "Earlier attacks (cont.)": f"vs Opp · {ago(2)}",
    }


async def test_a_silver_star_is_explained_where_there_is_one(db, real_icons):
    await fought_war(db, "Opp", ("#A", 3, 3), days_ago=1)
    assert not (await history_page(db)).footer.text
    await fought_war(db, "Older", ("#A", 2, 1), days_ago=2)
    e = await history_page(db)
    assert e.footer.text == "Silver star = already won by an earlier attack"
    # Silver for the star an earlier attack had taken, gold for the new one.
    stars, share, hall = e.fields[-1].value.split("\n")[-1].split("\u00a0")
    assert stars.startswith(real_icons["ui_star_old"] + real_icons["ui_star_new"])
    assert (share, hall) == ("**50%**", real_icons["th16"])


async def test_history_says_when_its_first_war_was(db):
    """The bot knows nothing of the wars before it, so "last 30 days" may be fewer."""
    await fought_war(db, "First", ("#A", 3), days_ago=20)
    await fought_war(db, "Second", ("#A", 3), days_ago=3)
    line = f"\n-# First war on record: {ago(20, 'D')}"
    assert (await history_page(db, period="30d")).description.endswith(f"**2** wars{line}")
    assert (await history_page(db, period="all")).description.endswith(line)
    assert (await history_page(db, period="7d")).description.endswith("**1** war")  # all of them are known
    none = await history_page(db, period="60d", war_type="friendly", kind_label="Friendly wars")
    assert none.description == f"⚔️ **War history**\nNo friendly wars recorded in the last 60 days.{line}"
    assert not none.fields


async def test_the_first_war_is_of_the_kind_the_page_counts(db):
    """The bot also loads the CWL rounds from before it knew the clan, but no regular wars."""
    await fought_war(db, "League", ("#A", 3), days_ago=40, war_type="cwl")
    await fought_war(db, "First", ("#A", 3), days_ago=20)
    for war_type, first in (("random", 20), ("cwl", 40), (wr.COMPETITIVE, 40), ("friendly", 40)):
        page = await history_page(db, period="60d", war_type=war_type)
        assert page.description.endswith(f"\n-# First war on record: {ago(first, 'D')}"), war_type


async def test_only_a_war_that_was_fought_is_the_first_on_record(db):
    prep = await add_war(db, state="preparation", days_ago=0, opp="Next")
    await add_member(db, prep, "#A", "Alice", 16, 1)
    none = await history_page(db, period="30d")
    assert none.description == "⚔️ **War history**\nNo regular wars or CWL recorded in the last 30 days."


async def test_a_war_that_hasnt_started_is_no_war_fought(db, seeded):
    prep = await add_war(db, state="preparation", days_ago=0, opp="Next")
    await add_member(db, prep, "#A", "Alice", 16, 1)
    assert (await wr.player_war_history(db, ["#A"])).wars == 1


async def test_a_war_the_bot_saw_nothing_of_isnt_counted(db, seeded):
    """It stopped following the clan before the battle: stored as ended, without a result or an attack."""
    unseen = await add_war(db, days_ago=3, opp="Unseen")
    await db.execute("UPDATE wars SET result = NULL WHERE id = ?", (unseen,))
    await add_member(db, unseen, "#A", "Alice", 16, 1)
    assert (await wr.player_war_history(db, ["#A"])).wars == 1
    assert await wr.count_wars(db, ["#C"]) == 1
    await add_attack(db, unseen, 1, "#A", "#X", 3, 100.0, 16, 17)  # it saw this much of it
    assert (await wr.player_war_history(db, ["#A"])).wars == 2
    assert await wr.count_wars(db, ["#C"]) == 2


async def test_history_shows_dashes_for_averages_of_nothing(db):
    w = await add_war(db)
    await add_member(db, w, "#B", "Bob", 15, 1)  # never attacked, and nobody attacked him
    h = await wr.player_war_history(db, ["#B"])
    e = history_embed("Bob", period_bounds("all"), h, discord.Color.blue(), accounts={"#B": "Bob"})
    assert [f.name for f in e.fields] == ["Offense", "Defense"]  # "0 attacks" says it: no rate of nothing
    offense, defense = (f.value for f in e.fields)
    assert offense.split("\n") == [
        "⚔️ **0** attacks",
        "▼ **2** missed",
        "★ **–** avg stars",
        "**–** avg destruction",
    ]
    assert defense.split("\n") == [
        "🛡️ attacked **0** times",
        "**–** held, not tripled",
        "★ **–** avg stars allowed",
    ]


def test_history_without_a_war_is_one_sentence():
    none = wr.PlayerWarHistory(
        wars=0, offense=wr.summarize_attacks([]), defense=wr.summarize_defenses([]), recent=[]
    )
    for kind, period, text in (
        ("Regular wars and CWL", "90d", "No regular wars or CWL recorded in the last 90 days."),
        ("Regular wars", "7d", "No regular wars recorded in the last 7 days."),
        ("CWL", "season", "No CWL wars recorded since the season started on Nov 2."),
        ("Friendly wars", "last_season", "No friendly wars recorded in the season Oct 5 – Nov 2, 2026."),
        ("All wars", "all", "No wars recorded yet."),
    ):
        time = period_bounds(period, NOW)
        e = history_embed("Ann", time, none, discord.Color.blue(), accounts={"#A": "Ann"}, kind_label=kind)
        assert (e.description, e.fields) == (f"⚔️ **War history**\n{text}", [])


# ------------------------------------------------------------------ commands


class Sent:
    def __init__(self):
        self.sent = []

    def is_done(self):
        return False

    async def defer(self, **kwargs):
        pass

    async def send(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})

    async def send_message(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})


def interaction_for(db, coc=None):
    from clashhero.cogs.war import War

    bot = NS(db=db, coc=coc, get_guild=lambda gid: None)
    reply = Sent()
    guild = NS(id=1, chunked=True, get_member=lambda uid: NS(id=uid))  # everybody is in it
    interaction = NS(
        client=bot, guild_id=1, guild=guild, channel_id=10, user=NS(id=5), response=reply, followup=reply
    )
    return War(bot), interaction, reply.sent


async def test_remaining_pings_in_the_message_when_asked(db, monkeypatch):
    from clashhero.cogs.war import War
    from clashhero.utils import checks

    async def manager(interaction, scope="bot"):
        return True

    monkeypatch.setattr(checks, "has_permission", manager)
    w = fake_war()
    # Alice has 1 attack left, Bob 2
    w.opponent.attacks = w.attacks = [NS(attacker_tag="#A", defender_tag="#X", stars=3)]
    await db.link_player("#B", 77)
    await db.add_guild_clan(1, "#C")  # the server's only clan, so the command picks it

    class Coc:
        async def get_current_war(self, tag):
            return w

    cog, interaction, sent = interaction_for(db, Coc())
    await War.remaining.callback(cog, interaction, None, mention=True)
    [msg] = sent
    assert msg["content"] == "<@77>\n(1 more not linked)"  # mentions inside an embed never notify
    assert msg["allowed_mentions"].users is True
    assert "**2.** TH15 Bob <@77>" in msg["embed"].description
    assert msg["embed"].author.name == "Us"
    await War.remaining.callback(cog, interaction, None, mention=False)
    assert sent[1]["content"] is None and "<@" not in sent[1]["embed"].description


async def test_remaining_pings_need_a_manager(db):
    from clashhero.cogs.war import War
    from clashhero.utils.checks import MissingManagerRole

    cog, interaction, sent = interaction_for(db)  # a plain member
    with pytest.raises(MissingManagerRole):
        await War.remaining.callback(cog, interaction, None, mention=True)
    assert sent == []  # nobody was pinged, nothing was looked up


async def test_war_log_command(db):
    from clashhero.cogs.war import War

    entry = NS(
        result=NS(value="win"),
        end_time=NS(time=NOW),
        team_size=15,
        is_league_entry=False,
        clan=NS(name="Us", stars=40, destruction=99.0, badge=NS(url="https://badge/us.png")),
        opponent=NS(name="Them", stars=30, destruction=80.0),
    )

    class Coc:
        async def get_war_log(self, tag, limit):
            return [entry]

    cog, interaction, sent = interaction_for(db, Coc())
    await War.log.callback(cog, interaction, "#2PP", 10)
    e = sent[0]["embed"]
    assert e.title == "War log"
    assert (e.author.name, e.author.icon_url) == (
        "Us",
        "https://badge/us.png",
    )  # untracked: the log's own clan
    assert [f.name for f in e.fields] == ["▲ Victory vs Them (15 vs 15)"]


async def test_calls_show_the_clan_from_the_clan_row_for_old_wars(db, seeded):
    from clashhero.cogs.war import War

    await db.add_guild_clan(1, "#C")
    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, updated_at) "
        "VALUES ('#C', 'Heroes', 'https://b/h.png', 'x')"
    )
    await db.execute("UPDATE wars SET state = 'inWar' WHERE id = ?", (seeded,))
    await wr.set_caller(db, 1, seeded, 2, player_tag="#B", user_id=6, note=None, assigned_by=6)
    cog, interaction, sent = interaction_for(db)
    await War.caller_list.callback(cog, interaction, None)
    e = sent[0]["embed"]
    assert (e.author.name, e.author.icon_url) == ("Heroes", "https://b/h.png")
    assert e.title == "War calls vs Opp"
    assert e.description == "**2.** TH16 Yan ★★☆ → **Bob** <@6>"  # Alice took 2★ on Yan
    assert e.footer.text == "1 of 2 bases claimed"


# ------------------------------------------------------------------ /caller assign


@pytest.fixture
async def battle_day(db):
    """Battle day of clan #C: two bases a side, no attacks yet. Alice is user 5, Bob user 6, and
    user 7 claimed base 1 for Alice."""
    await db.add_guild_clan(1, "#C")
    w = await add_war(db, state="inWar")
    await add_member(db, w, "#A", "Alice", 16, 1)
    await add_member(db, w, "#B", "Bob", 15, 2)
    await add_member(db, w, "#X", "Xeno", 17, 1, opp=True)
    await add_member(db, w, "#Y", "Yan", 16, 2, opp=True)
    await db.link_player("#A", 5)
    await db.link_player("#B", 6)
    await wr.set_caller(db, 1, w, 1, player_tag="#A", user_id=5, note="first hit", assigned_by=7)
    return w


async def claim(db, user_id, position=1):
    from clashhero.cogs.war import War

    cog, interaction, _ = interaction_for(db)
    interaction.user = NS(id=user_id)
    await War.caller_assign.callback(cog, interaction, position)


async def claims(db, war_id):
    return [(c["position"], c["user_id"]) for c in await wr.get_callers(db, 1, war_id)]


async def test_a_claimed_base_cant_be_claimed_by_someone_else(db, battle_day):
    with pytest.raises(ResolveError, match="Base 1 is already claimed by <@5>. They or a manager can clear"):
        await claim(db, 6)
    [kept] = await wr.get_callers(db, 1, battle_day)
    assert (kept["user_id"], kept["note"]) == (5, "first hit")
    await claim(db, 6, position=2)  # a free one can
    assert await claims(db, battle_day) == [(1, 5), (2, 6)]


@pytest.mark.parametrize("user_id", [5, 7])
async def test_whoever_holds_or_made_a_claim_can_change_it(db, battle_day, user_id):
    await claim(db, user_id)
    [changed] = await wr.get_callers(db, 1, battle_day)
    assert (changed["user_id"], changed["note"]) == (user_id, None)


async def test_a_manager_can_change_any_claim(db, battle_day, monkeypatch):
    from clashhero.cogs import war

    async def manager(interaction, scope="bot"):
        return scope == "bot"

    monkeypatch.setattr(war, "has_permission", manager)
    await claim(db, 6)
    assert await claims(db, battle_day) == [(1, 6)]


async def test_a_claim_ends_with_its_attack(db, battle_day):
    """Nobody can attack the same base twice in a war: once Alice has, it's free for a cleanup."""
    await add_attack(db, battle_day, 1, "#A", "#X", 2, 80.0, 16, 17)
    await claim(db, 6)
    assert await claims(db, battle_day) == [(1, 6)]


async def test_a_base_with_three_stars_cant_be_claimed(db, battle_day):
    await add_attack(db, battle_day, 1, "#A", "#Y", 3, 100.0, 16, 16)
    with pytest.raises(ResolveError, match="Base 2 already has three stars."):
        await claim(db, 6, position=2)
    assert await claims(db, battle_day) == [(1, 5)]


async def test_of_two_claims_at_the_same_moment_one_holds(db, battle_day):
    """Both saw base 2 free. The slower one reads whose it is, instead of a list with their own name."""
    results = await asyncio.gather(claim(db, 5, 2), claim(db, 6, 2), return_exceptions=True)
    holder = dict(await claims(db, battle_day))[2]
    told = {5: results[0], 6: results[1]}
    assert told.pop(holder) is None
    [refused] = told.values()
    assert str(refused) == f"Base 2 is already claimed by <@{holder}>. They or a manager can clear it."


async def test_claiming_a_base_twice_at_the_same_moment_is_no_mistake(db, battle_day):
    await asyncio.gather(claim(db, 6, 2), claim(db, 6, 2))
    assert await claims(db, battle_day) == [(1, 5), (2, 6)]


def test_a_note_leaves_room_for_the_other_claims():
    from clashhero.cogs.war import War

    [note] = [p for p in War.caller_assign.parameters if p.name == "note"]
    assert (note.required, note.max_value) == (False, 200)


async def test_history_for_last_season_leaves_out_this_season(db):
    from clashhero.cogs.war import War
    from clashhero.utils.seasons import game_season, previous_game_season, season_label

    async def war_starting(prep: datetime, opp: str) -> int:
        war_id = await db.execute(
            "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, state, team_size, "
            "attacks_per_member, preparation_start, result) "
            "VALUES ('#C', ?, ?, 'random', 'warEnded', 2, 2, ?, 'win')",
            ("#O" + opp, opp, prep.isoformat()),
        )
        await add_member(db, war_id, "#A", "Alice", 16, 1)
        await add_member(db, war_id, "#X", "Xeno", 16, 1, opp=True)
        return war_id

    last = await war_starting(previous_game_season().start + timedelta(days=3), "Last")
    await add_attack(db, last, 1, "#A", "#X", 3, 100.0, 16, 16)
    await add_attack(db, last, 2, "#A", "#X", 3, 100.0, 16, 16, fresh=False, new_stars=0)
    this = await war_starting(game_season().start + timedelta(minutes=1), "This")
    await add_attack(db, this, 1, "#A", "#X", 1, 40.0, 16, 16)  # and one attack missed
    await add_attack(db, this, 2, "#X", "#A", 3, 100.0, 16, 16, opp=True)
    await db.link_player("#A", 5)

    cog, interaction, sent = interaction_for(db)
    await War.history.callback(cog, interaction, None, None, NS(value="last_season"), None)
    e = sent[0]["embed"]
    days = season_label(previous_game_season())
    assert e.description.startswith(f"⚔️ **War history** · Regular wars and CWL · season {days} · **1** war")
    offense, defense = e.fields[0].value, e.fields[1].value
    assert offense.split("\n")[0] == "⚔️ **2** attacks" and "missed" not in offense
    assert defense.split("\n")[0] == "🛡️ attacked **0** times"
    assert "vs This" not in e.fields[3].value


async def test_misses_only_count_in_wars_whose_attacks_were_all_seen(db):
    """A war finished from the war log may lack its last attacks (the log counts more than were
    stored) or its result: nobody's misses are counted there. Bob misses in every war."""
    from clashhero.repos import roster_scoring, stats

    async def ended_war(rnd, opp, *, result="win", clan_attacks=1):
        war_id = await add_war(
            db, war_type="cwl", season="2026-11", rnd=rnd, per=1, days_ago=4 - rnd, opp=opp
        )
        await db.execute(
            "UPDATE wars SET result = ?, clan_attacks = ? WHERE id = ?", (result, clan_attacks, war_id)
        )
        await add_member(db, war_id, "#A", "Alice", 16, 1)
        await add_member(db, war_id, "#B", "Bob", 15, 2)
        await add_attack(db, war_id, 1, "#A", "#X", 3, 100.0, 16, 16)
        return war_id

    seen = await ended_war(1, "Seen")
    unseen = await ended_war(2, "Unseen", clan_attacks=2)  # Bob's attack wasn't seen
    await ended_war(3, "NoResult", result=None)  # its end was missed and the war log lacked it

    assert await wr._missed_counts(db, clan_tags=["#C"]) == {"#A": 0, "#B": 1}
    assert (await wr.player_war_history(db, ["#B"])).offense.missed == 1
    assert dict(await wr.attack_leaderboard(db, ["#C"]))["#B"].missed == 1
    assert {s.tag: s.missed for s in await wr.cwl_member_stats(db, "#C", "2026-11")} == {"#A": 0, "#B": 1}
    assert [(m["player_tag"], m["used"]) for m in await wr.missed_attacks(db, seen)] == [("#B", 0)]
    assert await wr.missed_attacks(db, unseen) == []
    rows = await stats.missed_attacks(db, ["#C"], NOW - timedelta(days=30), NOW + timedelta(days=1))
    assert [(r["player_tag"], r["opponent_name"]) for r in rows] == [("#B", "Seen")]
    hist, _ = await roster_scoring.load_histories(db, ["#A", "#B"], now=NOW)
    assert (hist["#B"].cwl_used, hist["#B"].cwl_available) == (0, 1)


async def _three_types(db):
    """One regular, one CWL and one friendly war, each with a hit by Alice."""
    for i, kind in enumerate(("random", "cwl", "friendly")):
        w = await add_war(db, war_type=kind, days_ago=i + 1, opp=f"O{i}")
        await add_member(db, w, "#A", "Alice", 16, 1)
        await add_member(db, w, "#X", "Xeno", 17, 1, opp=True)
        await add_attack(db, w, 1, "#A", "#X", 3, 100.0, 16, 17)
        await add_attack(db, w, 2, "#X", "#A", 1, 50.0, 17, 16, opp=True)


async def test_war_type_filters_competitive_all_and_single(db):
    await _three_types(db)
    count = {
        kind: (await wr.player_war_history(db, ["#A"], war_type=kind)).wars
        for kind in (wr.COMPETITIVE, None, "all", "friendly")
    }
    assert count == {wr.COMPETITIVE: 2, None: 3, "all": 3, "friendly": 1}
    assert await wr.count_wars(db, ["#C"], war_type=wr.COMPETITIVE) == 2
    board = dict(await wr.attack_leaderboard(db, ["#C"], war_type=wr.COMPETITIVE))
    assert board["#A"].attacks == 2
    assert dict(await wr.attack_leaderboard(db, ["#C"]))["#A"].attacks == 3
    defense = dict(await wr.defense_leaderboard(db, ["#C"], war_type=wr.COMPETITIVE))
    assert defense["#A"].defenses == 2


def test_type_clause():
    assert wr.type_clause(None) == ("", [])
    assert wr.type_clause("all") == ("", [])
    assert wr.type_clause(wr.COMPETITIVE) == (" AND w.war_type IN ('random', 'cwl')", [])
    assert wr.type_clause("cwl") == (" AND w.war_type = ?", ["cwl"])


async def _run_command(db, name, **kw):
    from clashhero.cogs.war import War

    await db.add_guild_clan(1, "#C")
    await db.link_player("#A", 5)
    cog, it, sent = interaction_for(db)
    await getattr(War, name).callback(cog, it, **kw)
    return sent[0]["embed"]


async def test_stats_commands_default_to_regular_wars_and_cwl(db):
    await _three_types(db)
    for name in ("stats_attacks", "stats_defense"):
        e = await _run_command(db, name, period=NS(value="all"))
        assert " · Regular wars and CWL · all time · 2 wars" in e.footer.text, name
        picked = await _run_command(
            db, name, period=NS(value="all"), war_type=NS(name="Friendly wars", value="friendly")
        )
        assert " · Friendly wars · all time · 1 war" in picked.footer.text, name
    e = await _run_command(db, "history", period=NS(value="all"))
    assert "Regular wars and CWL" in e.description and "**2** wars" in e.description
    e = await _run_command(db, "history", period=NS(value="all"), war_type=NS(name="All wars", value="all"))
    assert "All wars" in e.description and "**3** wars" in e.description


async def test_stats_attacks_counts_and_lists_players_who_never_attacked(db, seeded):
    await in_clan(db, ("#B", "Bob"))
    e = await _run_command(db, "stats_attacks", period=NS(value="all"))
    totals, _, table = e.description.partition("```")
    assert "**2** attacks · ▼ **2** missed" in totals  # both missed by Bob
    assert table.split("\n")[3].split() == ["2", "15", "—", "0/0", "Bob"]  # last, with a dash as his rate
    assert "never attacked" not in totals  # the table shows him


async def test_players_with_equal_numbers_keep_their_order(db):
    """Not the order of a Python set, which is another one after every restart."""
    war = await add_war(db)
    tags = [f"#{c}" for c in "GQCYPJRLV"]
    for pos, tag in enumerate(tags, 1):
        await add_member(db, war, tag, f"P{pos}", 16, pos)  # none of them attacked
    assert [t for t, _ in await wr.attack_leaderboard(db, ["#C"])] == sorted(tags)


async def test_defenders_with_equal_numbers_keep_their_order(db):
    """The same one as on the attack list, whichever of them was attacked first."""
    war = await add_war(db)
    tags = [f"#{c}" for c in "GQCYPJRLV"]
    for n, tag in enumerate(tags, 1):
        await add_member(db, war, tag, f"P{n}", 16, n)
        await add_attack(db, war, n, "#X", tag, 3, 100.0, 16, 16, opp=True)
    assert [t for t, _ in await wr.defense_leaderboard(db, ["#C"])] == sorted(tags)


async def test_a_typed_minimum_hides_players_from_the_table_not_from_the_totals(db, seeded):
    await in_clan(db, ("#B", "Bob"))
    e = await _run_command(db, "stats_attacks", period=NS(value="all"), min_attacks=2)
    totals, _, table = e.description.partition("```")
    assert "**2** attacks · ▼ **2** missed" in totals
    assert "Alice" in table and "Bob" not in table
    never = "▼ **1** player never attacked (**2** of the missed attacks): Bob\u00a0**2**\n"
    assert never in totals
    # Nobody made that many: the totals stay, and a sentence says why there's no table.
    e = await _run_command(db, "stats_attacks", period=NS(value="all"), min_attacks=50)
    assert "**2** attacks · ▼ **2** missed" in e.description and "```" not in e.description
    assert "Nobody made 50 attacks or more." in e.description


async def test_the_worst_of_those_who_never_attacked_are_named_when_there_are_more_pages(db):
    """A page shows 50 players; whoever never attacked sorts last and would only be on another one."""
    w = await add_war(db)
    for i in range(1, 51):
        await add_member(db, w, f"#A{i}", f"Player {i}", 16, i)
        await add_attack(db, w, i, f"#A{i}", "#X", 3, 100.0, 16, 16)
    for i, name in enumerate(("Bob", "Cy_1", "Dee"), 51):
        await add_member(db, w, f"#A{i}", name, 15, i)
        await in_clan(db, (f"#A{i}", name))
    second = await add_war(db, days_ago=3, opp="Second")
    await add_member(db, second, "#A52", "Cy_1", 15, 1)
    e = await _run_command(db, "stats_attacks", period=NS(value="all"))
    totals, _, table = e.description.partition("```")
    assert "**50** attacks · ▼ **58** missed" in totals  # 50 with one attack left, 8 never made
    # A no-break space between a name and its number: they stay on one line on a phone.
    named = "Cy\\_1\u00a0**4**, Bob\u00a0**2**, Dee\u00a0**2**"
    assert f"▼ **3** players never attacked (**8** of the missed attacks): {named}\n" in totals
    assert "Bob" not in table and e.footer.text.endswith("53 players · Page 1/2")


async def test_with_a_town_hall_picked_the_line_says_never_attacked_at_that_one(db):
    first, second = await add_war(db, days_ago=5), await add_war(db, days_ago=2, opp="Second")
    for i in range(1, 51):
        await add_member(db, second, f"#A{i}", f"Player {i}", 16, i)
        await add_attack(db, second, i, f"#A{i}", "#X", 3, 100.0, 16, 16)
    await add_member(db, first, "#Z", "Zed", 15, 1)
    await add_attack(db, first, 1, "#Z", "#X", 3, 100.0, 15, 15)
    await add_member(db, second, "#Z", "Zed", 16, 51)  # upgraded, and missed that war
    await in_clan(db, ("#Z", "Zed"))
    e = await _run_command(db, "stats_attacks", period=NS(value="all"), town_hall=16)
    line = "▼ **1** player never attacked at TH16 (**2** of the missed attacks): Zed\u00a0**2**\n"
    assert line in e.description


async def test_the_town_hall_filter_counts_that_town_halls_missed_attacks(db):
    """By the Town Hall in each war's lineup, also for someone who upgraded between two wars."""
    first, second = await add_war(db, days_ago=5), await add_war(db, days_ago=2, opp="Second")
    await add_member(db, first, "#A", "Alice", 15, 1)
    await add_member(db, second, "#A", "Alice", 16, 1)  # upgraded
    await add_attack(db, first, 1, "#A", "#X", 3, 100.0, 15, 15)  # one of two
    await add_member(db, first, "#B", "Bob", 15, 2)  # none of two
    missed = {
        th: {t: s.missed for t, s in await wr.attack_leaderboard(db, ["#C"], town_hall=th)}
        for th in (14, 15, 16)
    }
    assert missed == {14: {}, 15: {"#A": 1, "#B": 2}, 16: {"#A": 2}}
    e = await _run_command(db, "stats_attacks", period=NS(value="all"), town_hall=16)
    assert "**0** attacks · ▼ **2** missed" in e.description


async def test_command_board_and_export_give_the_same_missed_total(db, seeded):
    from clashhero.cogs import autoboards
    from clashhero.repos import stats

    e = await _run_command(db, "stats_attacks", period=NS(value="all"))
    board = await autoboards.render_body(db, "war_stats", ["#C"], {}, NOW)
    export = await stats.missed_attacks(db, ["#C"], NOW - timedelta(days=30), NOW)
    assert "▼ **2** missed" in e.description and "▼ **2** missed" in board
    assert sum(r["missed"] for r in export) == 2


def test_history_embed_label_defaults_to_regular_wars_and_cwl():
    from clashhero.cogs._war_embeds import DEFAULT_TYPE_LABEL

    h = wr.PlayerWarHistory(
        wars=12, offense=wr.summarize_attacks([]), defense=wr.summarize_defenses([]), recent=[]
    )
    e = history_embed("Ann", period_bounds("90d"), h, discord.Color.blue(), accounts={"#A": "Ann"})
    assert DEFAULT_TYPE_LABEL == "Regular wars and CWL"
    assert "War history** · Regular wars and CWL · last 90 days · **12** wars" in e.description


def test_war_type_options_state_the_default():
    from clashhero.cogs.war import War

    for cmd in (War.stats_attacks, War.stats_defense, War.history):
        assert (
            str(cmd._params["war_type"].description) == "Which wars to count (default: regular wars and CWL)"
        )


async def test_a_war_without_its_attack_count_uses_the_game_rule(db):
    """Wars are stored with their attacks per member; one without it counts one attack each in
    CWL and two otherwise, in every missed-attack count."""
    from clashhero.repos import stats

    cwl = await add_war(db, war_type="cwl", per=None, season="2026-11", rnd=1)
    await add_member(db, cwl, "#A", "Alice", 16, 1)
    await add_attack(db, cwl, 1, "#A", "#X", 3, 100.0, 16, 16)
    regular = await add_war(db, per=None, days_ago=2, opp="Other")
    await add_member(db, regular, "#B", "Bob", 15, 1)
    zero = await add_war(db, per=0, days_ago=3, opp="Zero")  # 0 is as unknown as NULL
    await add_member(db, zero, "#Z", "Zoe", 15, 1)
    assert await wr._missed_counts(db, clan_tags=["#C"]) == {"#A": 0, "#B": 2, "#Z": 2}
    assert await wr.missed_attacks(db, cwl) == []
    assert [(m["player_tag"], m["allowed"]) for m in await wr.missed_attacks(db, regular)] == [("#B", 2)]
    rows = await stats.missed_attacks(db, ["#C"], NOW - timedelta(days=30), NOW)
    assert [(r["player_tag"], r["missed"]) for r in rows] == [("#B", 2), ("#Z", 2)]


async def test_a_round_in_preparation_isnt_a_war_played(db):
    """Round 1 is stored on its preparation day. Until battle day it's no war in a player's record,
    and its month no CWL season."""
    w = await add_war(db, war_type="cwl", season="2027-01", rnd=1, per=1, state="preparation")
    await add_member(db, w, "#A", "Alice", 16, 1)
    assert (await wr.player_war_history(db, ["#A"])).wars == 0
    assert await wr.player_cwl_history(db, ["#A"]) == []
    assert await wr.cwl_member_stats(db, "#C", "2027-01") == [] and await wr.cwl_seasons(db, ["#C"]) == []
    stored = (await wr.cwl_season_rounds(db, ["#C"], "2027-01"))["#C"]
    assert wr.recorded_rounds(stored, over=False) == ([], [])
    await db.execute("UPDATE wars SET state = 'inWar'")
    assert (await wr.player_war_history(db, ["#A"])).wars == 1
    assert [r["cwl_round"] for r in await wr.player_cwl_history(db, ["#A"])] == [1]


def test_level_clans_stand_in_the_same_order_whichever_war_comes_first():
    """On round 1's battle day everybody has 0 stars. By name, and two of the same name by tag."""
    names = {"#C": "Bears", "#A": "apes", "#D": "Cats", "#B": "Cats", "#E": None, "#F": "Zebras"}
    wars = [
        {
            **{f"{side}_{key}": 0 for side in ("clan", "opp") for key in ("stars", "destruction", "attacks")},
            **{"clan_tag": a, "clan_name": names[a], "opp_tag": b, "opp_name": names[b]},
            **{"team_size": 15, "state": "inWar"},
        }
        for a, b in (("#C", "#D"), ("#A", "#E"), ("#F", "#B"))
    ]
    wars[2]["clan_stars"] = 3
    for order in permutations(wars):
        assert [s.tag for s in wr.cwl_standings(order)] == ["#F", "#E", "#A", "#C", "#B", "#D"]


@pytest.mark.parametrize(
    ("hours", "begun"),
    [(-26, 2), (-1, 2), (0.5, 2), (2, 3), (24.5, 3), (27, 4), (24 * 20, 7)],
)
def test_how_many_rounds_of_a_cwl_have_begun(hours, begun):
    """By the end of round 2, the newest one that was fought: maintenance can move it by some hours."""
    end = NOW - timedelta(hours=hours)
    rounds = [
        {
            "cwl_round": n,
            "cwl_round_count": 7,
            "state": state,
            "end_time": (end + timedelta(days=d)).isoformat(),
        }
        for n, state, d in ((1, "warEnded", -1), (2, "inWar", 0), (3, "preparation", 1))
    ]
    assert wr.cwl_rounds_begun(rounds, NOW) == begun
    assert wr.cwl_rounds_begun(rounds[2:], NOW) == 0  # nothing was fought yet
