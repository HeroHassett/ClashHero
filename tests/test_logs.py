import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_collector import FakeBot as CollectorBot
from test_collector import FakeCoc

from clashhero import events as ev
from clashhero.cogs import _log_embeds as E
from clashhero.cogs import logs as logs_mod
from clashhero.cogs.cwl import RoundPlace
from clashhero.cogs.logs import Logs, merge_unit_changes
from clashhero.repos.war import TopAttacker, WarSummary, summarize_war
from clashhero.services.collector import Collector
from clashhero.services.snapshots import MemberSnap
from clashhero.utils.fmt import player_link
from clashhero.utils.seasons import Window, day_range

M = MemberSnap(
    tag="#A",
    name="Alice",
    role="admin",
    town_hall=16,
    trophies=5000,
    league="Legend League",
    donations=10,
    received=5,
)
STATS = E.JoinStats(
    town_hall=18,
    trophies=4938,
    league="Legend I",
    heroes=(("Barbarian King", 110), ("Archer Queen", 110)),
    war_stars=3221,
    rushed=0.79,
)
WAR = {
    "id": 1,
    "war_type": "random",
    "opponent_name": "Opp",
    "team_size": 2,
    "cwl_round": None,
    "clan_stars": 3,
    "opponent_stars": 1,
    "clan_destruction": 70.0,
    "opponent_destruction": 30.0,
    "start_time": "2026-11-06T00:00:00+00:00",
    "end_time": "2026-11-07T00:00:00+00:00",
    "result": "win",
    "attacks_per_member": 2,
}


def test_missed_attacks():
    members = [
        {"player_tag": "#A", "name": "A", "map_position": 1, "is_opponent": 0},
        {"player_tag": "#B", "name": "B", "map_position": 2, "is_opponent": 0},
        {"player_tag": "#C", "name": "C", "map_position": 3, "is_opponent": 0},
        {"player_tag": "#X", "name": "X", "map_position": 1, "is_opponent": 1},
    ]
    attacks = [
        {"attacker_tag": "#A", "is_opponent": 0},
        {"attacker_tag": "#A", "is_opponent": 0},
        {"attacker_tag": "#B", "is_opponent": 0},
        {"attacker_tag": "#X", "is_opponent": 1},
    ]
    missed = E.missed_attacks(members, attacks, 2)
    assert [(m["player_tag"], used) for m, used in missed] == [("#B", 1), ("#C", 0)]
    embed = E.missed_attacks_embed(WAR, missed, 2)
    assert embed.description.split("\n") == [
        "▼ **2 attacks missed**",
        f"**3.** [C]({player_link('#C')})",
        "",
        "▼ **1 attack missed**",
        f"**2.** [B]({player_link('#B')})",
    ]
    assert "Everyone used all their attacks" in E.missed_attacks_embed(WAR, [], 2).description


CWL_WAR = {
    **WAR,
    "war_type": "cwl",
    "cwl_round": 7,
    "clan_tag": "#2PPLLRRQ0",
    "clan_name": "Meadow",
    "clan_badge_url": "https://badge/ours.png",
    "opponent_tag": "#OPP",
    "opponent_name": "Red_Rocks",
    "opponent_badge_url": "https://badge/theirs.png",
    "team_size": 15,
    "attacks_per_member": 1,
    "clan_stars": 42,
    "opponent_stars": 39,
    "clan_destruction": 95.333,
    "opponent_destruction": 90.1,
    "clan_attacks": 14,
}


def test_war_attack_post(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    icons = {
        n: f"<:{n}:1>" for n in ("ui_sword", "ui_star_old", "ui_star_new", "ui_star_none", "ui_war_star")
    }
    monkeypatch.setattr(EMOJIS, "_by_name", {**icons, "th18": "<:th18:1>"})
    attack = {
        "is_opponent": 0,
        "attacker_tag": "#ANN",
        "defender_tag": "#CAR",
        "attacker_pos": 15,
        "defender_pos": 13,
        "attacker_th": 18,
        "defender_th": 18,
        "stars": 2,
        "new_stars": 1,
        "is_fresh": 0,
        "destruction": 88.0,
    }
    at = datetime(2026, 11, 11, 6, 37, tzinfo=UTC)
    e = E.war_attack_embed(CWL_WAR, attack, "Ann", "Carol", at=at)
    line, result = e.description.split("\n")
    assert line == (
        f"<:ui_sword:1> **15.** [Ann]({player_link('#ANN')}) <:th18:1>"
        f"  →  **13.** [Carol]({player_link('#CAR')}) <:th18:1>"
    )
    assert result == "<:ui_star_old:1><:ui_star_new:1><:ui_star_none:1> **88%**"  # 1 old, 1 new, 1 missed
    assert (e.author.name, e.author.icon_url) == ("Meadow", "https://badge/ours.png")
    assert [(f.name, f.value) for f in e.fields] == [
        ("Meadow", "<:ui_war_star:1> **42** · 95.33%"),  # ours first, named
        ("Red\\_Rocks", "<:ui_war_star:1> **39** · 90.10%"),
    ]
    assert e.footer.text == "vs Red_Rocks · CWL round 7 · our attack 14 of 15"
    assert (e.footer.icon_url, e.timestamp, e.color) == ("https://badge/theirs.png", at, E.GREEN)
    theirs = {**attack, "is_fresh": 1, "is_opponent": 1}
    fresh = E.war_attack_embed({**CWL_WAR, "opponent_attacks": 13}, theirs, "Carol", "Ann")
    assert fresh.description.endswith("· first hit on this base") and fresh.color == E.RED
    assert fresh.footer.text == "vs Red_Rocks · CWL round 7 · their attack 13 of 15"
    uncounted = E.war_attack_embed({**CWL_WAR, "opponent_attacks": None}, theirs, "Carol", "Ann")
    assert uncounted.footer.text == "vs Red_Rocks · CWL round 7"


def test_war_state_posts():
    prep = E.war_state_embed(CWL_WAR, "preparation")
    assert prep.title == "CWL round 7 vs Red\\_Rocks" and prep.url.endswith("tag=OPP")  # markdown escaped
    assert prep.thumbnail.url == "https://badge/theirs.png" and prep.author.name == "Meadow"
    assert prep.description.startswith("**Preparation day** · 15 vs 15") and not prep.fields
    battle = E.war_state_embed(CWL_WAR, "inWar")
    assert battle.description.startswith("**Battle day**") and len(battle.fields) == 2
    won = E.war_state_embed(CWL_WAR, "warEnded")
    assert "**Round 7 won**" in won.description and won.color == E.GREEN
    lost = E.war_state_embed({**CWL_WAR, "result": "lose"}, "warEnded")
    assert "**Round 7 lost**" in lost.description and lost.color == E.RED


def test_the_posts_of_a_wars_start_say_when_it_goes_on():
    """The time of day, for a phone: the footer has the date, and it's about a day until then."""

    def clock(at: str) -> str:
        n = int(datetime.fromisoformat(at).timestamp())
        return f"<t:{n}:t> (<t:{n}:R>)"

    prepared = prepared_event(2, [A, B, D])
    posts = [E.cwl_prep_embed(prepared, clan_name="C", clan_badge_url=None, added=[], removed=[])]
    posts += [E.war_state_embed(war, day) for war in (WAR, CWL_WAR) for day in ("preparation", "inWar")]
    assert [post.description.split("\n")[1] for post in posts] == [
        f"Battle day starts {clock(prepared.locks_at.isoformat())}",
        *[f"Battle day starts {clock(WAR['start_time'])}", f"Ends {clock(WAR['end_time'])}"] * 2,
    ]


def test_a_battle_day_begins_without_scores():
    """Two zeros say nothing. A battle day found late has the score by then, and a result always."""
    quiet = {**WAR, "clan_stars": 0, "opponent_stars": 0, "clan_attacks": 0, "opponent_attacks": 0}
    assert not E.war_state_embed(quiet, "inWar").fields
    for side in ("clan", "opponent"):
        assert len(E.war_state_embed({**quiet, f"{side}_attacks": 1}, "inWar").fields) == 2
    assert len(E.war_state_embed(quiet, "warEnded").fields) == 2


async def test_a_regular_wars_preparation_shows_both_lineups(cog, sent, db):
    """As a CWL round's does. Nothing stands there while the members aren't stored."""
    await db.set_clan_log(1, "#C", "war_state", 100)
    war = await stored_war(db, ended_ago=timedelta(hours=-47))  # its preparation has just begun
    began = ev.WarStateChanged("#C", {**war, "state": "preparation", "result": None}, None, "preparation")
    await cog.on_clash_war_state(began)
    await db.execute("DELETE FROM war_members")
    await cog.on_clash_war_state(began)
    with_members, without = [c[3] for c in sent]
    assert [(f.name, f.value) for f in with_members.fields] == [
        ("Our lineup", "TH16 **1**  TH15 **1**  TH14 **1**"),
        ("Their lineup", "TH16 **1**"),
    ]
    assert not without.fields


def test_only_fresh_war_days_are_announced():
    started = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
    war = {**CWL_WAR, "start_time": started.isoformat(), "preparation_start": started.isoformat()}
    assert E.state_is_news(war, "inWar", started + timedelta(minutes=5))
    assert not E.state_is_news(war, "inWar", started + timedelta(hours=22))  # noticed after a restart
    assert not E.state_is_news(war, "preparation", started + timedelta(hours=2))
    assert E.state_is_news({**CWL_WAR, "start_time": None}, "inWar", started)


def test_war_ends_are_news_for_six_hours_if_the_result_is_known():
    ended = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
    war = {**CWL_WAR, "end_time": ended.isoformat()}
    assert E.state_is_news(war, "warEnded", ended + timedelta(hours=5, minutes=59))
    assert not E.state_is_news(war, "warEnded", ended + timedelta(days=2))  # found ended long after
    assert not E.state_is_news({**war, "result": None}, "warEnded", ended)  # its end was missed


def test_lineup_post():
    e = E.cwl_lineup_embed(
        2,
        [E.LineupPlayer("Alice", "#A", 16)],
        [E.LineupPlayer("Bob", "#B")],
        clan_name="Meadow",
        clan_tag="#C",
        badge_url="https://badge",
    )
    assert e.title == "CWL round 2 lineup"
    assert e.author.name == "Meadow" and e.author.icon_url == "https://badge"
    assert e.description.split("\n") == [
        "▲ **Added**",
        f"TH16 [Alice]({player_link('#A')})",
        "",
        "▼ **Removed**",
        f"[Bob]({player_link('#B')})",
    ]


def test_embed_builders_smoke():
    attack = {
        "is_opponent": 0,
        "attacker_pos": 1,
        "defender_pos": 2,
        "attacker_th": 16,
        "defender_th": 15,
        "new_stars": 2,
        "is_fresh": 1,
        "stars": 2,
        "destruction": 85.0,
    }
    builders = [
        E.clan_attribute_embed("Clan", "#C", "level", 10, 11),
        E.clan_attribute_embed("Clan", "#C", "war_league", "Gold I", "Crystal III"),
        E.member_join_embed("Clan", M, 40, STATS, badge_url="https://x/b.png"),
        E.member_join_embed("Clan", M, 40, None),
        E.member_leave_embed("Clan", M, 39, 1200, 30),
        E.role_change_embed("Clan", "Alice", "#A", "member", "admin"),
        E.name_change_embed("#A", "Old", "New"),
        E.town_hall_embed("Alice", "#A", 15, 16),
        E.war_preference_embed("Alice", "#A", False),
        E.league_change_embed("Alice", "#A", None, "Legend League"),
        E.donations_embed("Clan", "#C", [E.Donation("Alice", 20, 0), E.Donation("Bob", 0, 15)]),
        E.clan_games_progress_embed("Clan", [E.GamesProgress("Alice", "#A", 200, 1200)]),
        E.war_attack_embed(WAR, attack, "Alice", "Xeno"),
        E.war_attack_embed(
            {**WAR, "war_type": "cwl", "cwl_round": 3}, {**attack, "is_opponent": 1}, "X", "A"
        ),
        E.war_state_embed(WAR, "preparation"),
        E.war_state_embed(WAR, "inWar"),
        E.war_state_embed(WAR, "warEnded"),
        E.cwl_lineup_embed(2, [E.LineupPlayer("Alice", "#A", 16)], []),
        E.capital_contribution_embed("Alice", "#A", 5000),
        E.raid_attack_embed("Alice", 2, 4000, 4, 6),
        E.raid_summary_embed(
            "Clan",
            {"total_loot": 1, "attack_count": 2},
            [{"name": "Alice", "attacks": 6, "attack_limit": 6, "loot": 25000}],
        ),
        E.maintenance_embed(True, datetime(2026, 11, 7, tzinfo=UTC)),
        E.maintenance_embed(False, datetime(2026, 11, 7, tzinfo=UTC)),
    ]
    for embed in builders:
        assert embed.to_dict()
    assert "Promoted to **Elder**" in E.role_change_embed("C", "A", "#A", "member", "admin").description
    assert "Demoted to **Elder**" in E.role_change_embed("C", "A", "#A", "coLeader", "admin").description


def test_donations_post(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {f"th{n}": f"<:th{n}:{n}>" for n in (16, 17, 18)})
    at = datetime(2026, 11, 11, 7, 36, tzinfo=UTC)
    entries = [
        E.Donation("B fox", 80, 119, town_hall=17),
        E.Donation("MW Maple", 154, 119, town_hall=18),
        E.Donation("Ann", 59, 0, town_hall=16, in_clan=False),
        E.Donation("Dana", 0, 55),
    ]
    e = E.donations_embed(
        "Meadow",
        "#2PPLLRRQ0",
        entries,
        numbers={"d": {154: "<:nd_154:1>"}, "r": {}},
        badge_url="https://api-assets.clashofclans.com/badges/200/x.png",
        member_count=42,
        at=at,
    )
    assert e.title == "Meadow (#2PPLLRRQ0)" and e.url.endswith("tag=2PPLLRRQ0")
    assert e.thumbnail.url == e.footer.icon_url == "https://api-assets.clashofclans.com/badges/200/x.png"
    assert (e.footer.text, e.timestamp) == ("42/50", at)
    donated, received = e.description.split("\n\n")
    assert donated.split("\n") == [
        "▲ **Donated**",
        "<:th18:18> <:nd_154:1> MW Maple",  # most first; the coloured number when there is one
        "<:th17:17> **80** B fox",
        "<:th16:16> **59** ~~Ann~~",  # gone from the clan
    ]
    assert received.split("\n") == [
        "▼ **Received**",
        "<:th17:17> **119** B fox",  # a tie goes by name
        "<:th18:18> **119** MW Maple",
        "**55** Dana",  # no Town Hall known: no icon
    ]
    assert "Received" not in E.donations_embed("C", "#C", [E.Donation("A", 5, 0)]).description
    plain = E.donations_embed("C", "#C", [E.Donation("A", 5, 0)])
    assert plain.footer.text == "C" and plain.thumbnail.url is None


def test_long_donation_lists_are_cut_to_fit():
    many = [E.Donation(f"Player number {i:02d} " + "x" * 40, 100 + i, 100 + i) for i in range(50)]
    e = E.donations_embed("C", "#C", many)
    assert len(e.description) <= 4000 and "more" in e.description
    donated, received = e.description.split("\n\n")
    assert donated.endswith("more") and received.endswith("more")


def test_arrows_are_coloured_emojis_when_uploaded(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    assert E._arrow("up") == "▲" and E._arrow("down") == "▼"
    monkeypatch.setattr(
        EMOJIS, "_by_name", {"ui_arrow_up": "<:ui_arrow_up:1>", "ui_arrow_down": "<:ui_arrow_down:2>"}
    )
    assert E._arrow("up") == "<:ui_arrow_up:1>" and E._arrow("up", "blue") == "▲"
    leave = E.member_leave_embed("Clan", M, 39, 74, 0)
    assert "**74**\xa0<:ui_arrow_up:1> **0**\xa0<:ui_arrow_down:2>" in leave.description
    assert E.role_change_embed("C", "A", "#A", "admin", "member").description.startswith(
        "<:ui_arrow_down:2> Demoted"
    )


async def test_donations_flush_uses_the_clan_poll(cog, sent, db, monkeypatch):
    from clashhero.services.emojis import EMOJIS
    from clashhero.services.snapshots import ClanSnap

    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1>", "th12": "<:th12:1>"})
    monkeypatch.setattr(EMOJIS, "loaded", False)  # no uploads from the fake bot

    snap = ClanSnap("#C", "Meadow", 21, None, None, None, members={"#A": M})
    cog.bot.collector = type("Col", (), {"clan_snapshot": lambda self, tag: snap if tag == "#C" else None})()
    await cog.on_clash_donations(ev.DonationsChanged("#C", "Meadow", "#A", "Alice", 20, 5))
    await cog.on_clash_donations(ev.DonationsChanged("#C", "Meadow", "#GONE", "Gone", 7, 0))
    await cog.flush_now()
    assert sent == []  # nobody follows the clan's donations: nothing sent
    await db.set_clan_log(1, "#C", "donations", 100)
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES ('#GONE', 'Gone', 12, 3000, NULL, NULL, 'x')"
    )
    await cog.on_clash_donations(ev.DonationsChanged("#C", "Meadow", "#A", "Alice", 20, 5))
    await cog.on_clash_donations(ev.DonationsChanged("#C", "Meadow", "#GONE", "Gone", 7, 0))
    await cog.flush_now()
    [(_, clan, log_type, embed, _)] = sent
    assert (clan, log_type, embed.title, embed.footer.text) == ("#C", "donations", "Meadow (#C)", "1/50")
    assert embed.description.split("\n")[1:3] == [
        f"<:th{M.town_hall}:1> **20** Alice",  # Town Hall from the clan's poll
        "<:th12:1> **7** ~~Gone~~",  # left: struck through, Town Hall from the stored profile
    ]


def test_role_change_post():
    at = datetime(2026, 11, 11, 7, 23, tzinfo=UTC)
    e = E.role_change_embed(
        "Meadow",
        "Sunny_*",
        "#Q88PPLLYY",
        "member",
        "coLeader",
        town_hall=17,
        trophies=5227,
        league="Legend I",
        badge_url="https://api-assets.clashofclans.com/badges/70/x.png",
        at=at,
    )
    assert e.title == "Sunny\\_\\* (#Q88PPLLYY)" and e.url == player_link("#Q88PPLLYY")
    first, second = e.description.split("\n")
    assert first == "▲ Promoted to **Co-Leader** · was Member"
    assert "**17**" in second and "**5,227**" in second  # Town Hall and trophies
    assert (e.footer.text, e.footer.icon_url, e.timestamp) == (
        "Meadow",
        "https://api-assets.clashofclans.com/badges/70/x.png",
        at,
    )
    assert e.color == E.GREEN
    down = E.role_change_embed("Meadow", "Kim", "#K", "coLeader", "member")
    assert down.description == "▼ Demoted to **Member** · was Co-Leader" and down.color == E.RED
    assert down.footer.icon_url is None and down.timestamp is None  # no badge, no time: left out


async def test_role_changes_post_with_the_player_and_a_profile_button(cog, sent, db):
    await cog.on_clash_role_change(ev.RoleChanged("#C", "Clan", "#A", "Alice", "member", "admin"))
    assert sent == []  # nobody subscribed: nothing looked up or sent
    await db.set_clan_log(1, "#C", "role_change", 100)
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES ('#A', 'Alice', 16, 4900, 'Electro Titan', '#C', 'x')"
    )
    await cog.on_clash_role_change(ev.RoleChanged("#C", "Clan", "#A", "Alice", "member", "admin"))
    [(kind, clan, log_type, embed, view)] = sent
    assert (kind, clan, log_type) == ("clan_log", "#C", "role_change")
    assert embed.title == "Alice (#A)" and "**16**" in embed.description and embed.timestamp is not None
    assert [b.url for b in view.children] == [player_link("#A")]


# ------------------------------------------------------------------ upgrades / boosts / settings


def test_unit_change_text():
    assert E.unit_change_text("Barbarian King", 90, 91) == "Barbarian King 90 → **91**"
    assert E.unit_change_text("Overgrowth Spell", None, 1) == "Overgrowth Spell unlocked"
    assert E.unit_change_text("Electro Owl", None, 3) == "Electro Owl unlocked (level 3)"


def test_merge_unit_changes_keeps_first_old_and_latest_new():
    acc = {}
    merge_unit_changes(acc, [("Hero", "Barbarian King", 90, 91), ("Spell", "Overgrowth Spell", None, 1)])
    merge_unit_changes(acc, [("Hero", "Barbarian King", 91, 92), ("Spell", "Overgrowth Spell", 1, 2)])
    assert acc == {("Hero", "Barbarian King"): [90, 92], ("Spell", "Overgrowth Spell"): [None, 2]}


def test_upgrades_embed_groups_by_player():
    entries = [
        ("Bob", "#B", 15, [("Troop", "Hog Rider", 11, 12)]),
        (
            "Alice",
            "#A",
            16,
            [("Spell", "Overgrowth Spell", None, 1), ("Hero", "Barbarian King", 90, 91)],
        ),
        ("Nobody", "#N", 10, []),
    ]
    [embed] = E.upgrades_embeds("Clan", entries)
    desc = embed.description
    assert embed.title == "Upgrades" and embed.author.name == "Clan"
    # Most upgrades first; heroes before spells inside a player's block.
    assert desc.index("Alice") < desc.index("Bob")
    assert desc.index("Barbarian King 90 → **91**") < desc.index("Overgrowth Spell unlocked")
    assert player_link("#A") in desc
    assert "Nobody" not in desc
    assert embed.footer.text == "3 upgrades by 2 players"
    assert E.upgrades_embeds("Clan", []) == []


def test_upgrades_embeds_split_when_long():
    entries = [
        (f"Player{i}", f"#P{i}", 16, [("Troop", f"Troop {j}", j, j + 1) for j in range(10)])
        for i in range(40)
    ]
    embeds = E.upgrades_embeds("Clan", entries)
    assert len(embeds) > 1
    assert embeds[0].title == f"Upgrades (1/{len(embeds)})"
    joined = "\n".join(e.description for e in embeds)
    for e in embeds:
        assert len(e.description) <= 4000
        assert len(e) <= 6000
    for i in range(40):
        assert f"**[Player{i}]" in joined
    # A player's block isn't split across embeds when it fits.
    for e in embeds:
        for block in e.description.split("\n\n"):
            assert block.startswith("TH16 **[Player")  # Town Hall, then the linked name
            assert block.count("• ") == 10  # units without an icon get a bullet


def test_super_troops_embeds():
    [embed] = E.super_troops_embeds("Clan", [("Bob", "#B", ["Super Archer"]), ("Al", "#A", ["A", "B"])])
    assert embed.description.splitlines() == [
        f"**[Al]({player_link('#A')})** boosted **A**, **B**",
        f"**[Bob]({player_link('#B')})** boosted **Super Archer**",
    ]
    assert embed.title == "Super troop boosts" and embed.author.name == "Clan"
    assert embed.footer.text == "3 boosts"
    assert E.super_troops_embeds("Clan", [("Bob", "#B", [])]) == []


def test_player_posts(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    icons = {"th17": "<:th17:1>", "th18": "<:th18:2>", "ui_arrow_up": "<:up:3>", "ui_arrow_down": "<:down:4>"}
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    at = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
    ctx = E.PlayerContext(
        town_hall=17, league="Legend I", trophies=5227, clan_name="Meadow", badge_url="b", at=at
    )
    renamed = E.name_change_embed("#A", "Old_*", "New", ctx)
    assert renamed.title == "New (#A)" and renamed.url == player_link("#A")
    assert renamed.description.startswith("Changed their name from **Old\\_\\***")
    assert "<:th17:1>" in renamed.description  # Town Hall and trophies from the stored profile
    assert (renamed.footer.text, renamed.footer.icon_url, renamed.timestamp) == ("Meadow", "b", at)
    th = E.town_hall_embed("Al", "#A", 17, 18, ctx)
    assert th.description.split("\n") == [  # as the league post says it, and once
        "<:up:3> Upgraded to <:th18:2> **Town Hall 18**",
        "was <:th17:1> Town Hall 17",
    ]
    assert E.war_preference_embed("Al", "#A", True, ctx).description.startswith("<:up:3> Opted **in**")
    out = E.war_preference_embed("Al", "#A", False)
    assert (
        out.description == "<:down:4> Opted **out** of war" and out.color == E.RED and out.footer.text is None
    )
    up = E.league_change_embed("Al", "#A", "Legend II", "Legend I", ctx)
    assert up.color == E.GREEN and up.description.split("\n") == [
        "<:up:3> Promoted to **Legend I**",
        "was Legend II",
        "<:th17:1>\u2060**17**",  # no trophies: after the weekly change they're 0 for everybody
    ]
    down = E.league_change_embed("Al", "#A", "Legend I", "Legend II")
    assert down.description.startswith("<:down:4> Dropped to") and down.color == E.RED
    assert E.league_change_embed("Al", "#A", None, "Legend I").description.startswith("Now in")


async def test_player_logs_post_with_context_and_a_profile_button(cog, sent, db):
    await cog.on_clash_name_change(ev.NameChanged("#C", "#A", "Old", "New"))
    await cog.flush_now()
    assert sent == []  # nobody follows the log
    await db.set_clan_log(1, "#C", "name_change", 100)
    await db.set_clan_log(1, "#C", "town_hall", 100)
    await cog.on_clash_name_change(ev.NameChanged("#C", "#A", "Old", "New"))
    await cog.on_clash_town_hall_upgrade(ev.TownHallUpgraded("#C", "#A", "New", 16, 17))
    await cog.on_clash_war_preference(ev.WarPreferenceChanged("#C", "#A", "New", True))  # not followed
    await cog.flush_now()
    assert [(c[2], c[3].title, c[4].children[0].url) for c in sent] == [
        ("name_change", "New (#A)", player_link("#A")),
        ("town_hall", "New (#A)", player_link("#A")),
    ]
    assert sent[0][3].footer.text == "#C" and sent[0][3].timestamp is not None


def raid_weekend(end: datetime, hits: int):
    """The API's raid log: one weekend, Alice the only raider so far."""
    alice = NS(tag="#A", name="Alice", attack_count=hits, attack_limit=5, capital_resources_looted=9000)
    return [
        NS(
            start_time=NS(time=end - timedelta(days=3)),
            end_time=NS(time=end),
            state="ended" if hits == 5 else "ongoing",
            total_loot=9000,
            attack_count=hits,
            destroyed_district_count=1,
            members=[alice],
        )
    ]


async def raid_events(db, *logs) -> list:
    """What the collector reports when it reads these raid logs one after the other."""
    coc, unread = FakeCoc(), iter(logs)
    collector_bot = CollectorBot(db, coc)

    async def get_raid_log(tag, limit):
        return next(unread)

    coc.get_raid_log = get_raid_log
    for _ in logs:
        await Collector(collector_bot)._poll_raid("#C")
    return [e for _, e in collector_bot.events]


@pytest.mark.parametrize(
    ("ended_ago", "last_hits", "posts"),
    [
        (timedelta(hours=-10), 4, ["capital_raids"]),
        (timedelta(minutes=20), 5, ["capital_raids", "capital_summary"]),
        (timedelta(hours=53), 5, []),
    ],
)
async def test_a_raid_weekend_found_over_long_after_its_end_isnt_posted(
    cog, sent, db, ended_ago, last_hits, posts
):
    """The bot was off over its end. It's stored all the same."""
    await db.set_clan_log(1, "#C", "capital_raids", 100)
    end = datetime.now(UTC) - ended_ago
    for e in await raid_events(db, raid_weekend(end, 3), raid_weekend(end, last_hits)):
        await getattr(cog, f"on_{e.event_name}")(e)
    assert [c[2] for c in sent] == posts
    assert await db.fetchval("SELECT attacks FROM raid_members WHERE player_tag = '#A'") == last_hits


async def test_the_raid_summary_shows_the_raiders_town_halls(cog, sent, db, monkeypatch):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:6>"})
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, updated_at) VALUES ('#A', 'Alice', 16, 'x')"
    )
    end = datetime.now(UTC) - timedelta(minutes=2)
    *_, over = await raid_events(db, raid_weekend(end, 3), raid_weekend(end, 5))
    await cog.on_clash_raid_end(over)
    [(*_, post)] = [c[:4] for c in sent]
    assert post.description.endswith(f"\n**1.** <:th16:6> [Alice]({player_link('#A')}) · **9,000**")


@pytest.mark.parametrize(("ago", "late"), [(timedelta(minutes=13), False), (timedelta(hours=5), True)])
async def test_the_raid_summary_says_which_weekend_it_was(cog, sent, db, ago, late):
    """The bot was off as it ended; the raid log is only read every ten minutes, so some minutes are as usual.
    The time in the footer is the end's, not the one it was found at."""
    end = (datetime.now(UTC) - ago).replace(microsecond=0)
    *_, over = await raid_events(db, raid_weekend(end, 3), raid_weekend(end, 5))
    await cog.on_clash_raid_end(over)
    [post] = [c[3] for c in sent]
    dates, ended, *_ = post.description.split("\n")
    assert dates == day_range(end - timedelta(days=3), end) and post.timestamp == end
    assert (ended == f"Ended <t:{int(end.timestamp())}:R>") is late


async def read_raids(db, log) -> tuple[list, list[int]]:
    """Read a clan's raid log, newest weekend first: the events, and how many entries were asked for."""
    coc, asked = FakeCoc(), []
    collector_bot = CollectorBot(db, coc)

    async def get_raid_log(tag, limit):
        asked.append(limit)
        return log[:limit]

    coc.get_raid_log = get_raid_log
    await Collector(collector_bot)._poll_raid("#C")
    return [e for _, e in collector_bot.events], asked


async def stored_raids(db) -> list[tuple]:
    rows = await db.fetchall(
        "SELECT s.state, s.attack_count, m.attacks FROM raid_seasons s JOIN raid_members m "
        "USING (clan_tag, start_time) ORDER BY start_time DESC"
    )
    return [tuple(r) for r in rows]


async def test_a_raid_weekend_that_ended_during_an_outage_gets_its_final_numbers(cog, sent, db):
    """The bot was off from the Sunday until the weekend after the next had begun: "Ongoing, ends 11 days
    ago" for good, with the Sunday's numbers."""
    await db.set_clan_log(1, "#C", "capital_raids", 100)
    await db.set_clan_log(1, "#C", "capital_summary", 100)
    end = datetime.now(UTC) + timedelta(days=2)
    week = timedelta(weeks=1)
    await read_raids(db, raid_weekend(end - 2 * week, 3))
    log = [weekend for i, hits in enumerate((1, 5, 5)) for weekend in raid_weekend(end - i * week, hits)]
    events, asked = await read_raids(db, log)
    assert await stored_raids(db) == [("ongoing", 1, 1), ("ended", 5, 5), ("ended", 5, 5)]
    assert asked == [1, 3]
    for e in events:
        await getattr(cog, f"on_{e.event_name}")(e)
    assert sent == []  # old news
    assert (await read_raids(db, log))[1] == [1]  # nothing left to look for


async def test_a_raid_weekend_that_is_gone_from_the_log_ends_as_last_seen(db):
    end = datetime.now(UTC) + timedelta(days=2)
    await read_raids(db, raid_weekend(end - timedelta(weeks=1), 3))
    log = raid_weekend(end, 1)
    await read_raids(db, log)
    assert await stored_raids(db) == [("ongoing", 1, 1), ("ended", 3, 3)]
    assert (await read_raids(db, log))[1] == [1]


@pytest.mark.parametrize(("ended_ago", "posted"), [(-4, True), (0.2, True), (2, False)])
async def test_clan_games_progress_found_long_after_their_end_isnt_posted(
    cog, sent, db, monkeypatch, ended_ago, posted
):
    def games(at):
        end = at - timedelta(days=ended_ago)
        return Window("2026-12", end - timedelta(days=6), end)

    monkeypatch.setattr(logs_mod, "clan_games", games)
    await db.set_clan_log(1, "#C", "clan_games", 100)
    await cog.on_clash_clan_games(ev.ClanGamesProgress("#C", "#A", "Alice", 400, 4000))
    await cog.flush_now()
    assert [c[2] for c in sent] == ["clan_games"] * posted


def test_clan_posts(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    icons = {
        "ui_arrow_up": "<:up:1>",
        "ui_arrow_down": "<:down:2>",
        "cwl_crystal_iii": "<:c3:3>",
        "cwl_gold_i": "<:g1:4>",
        "cwl_champion_i": "<:ch1:9>",
        "cwl_titan_iii": "<:t3:10>",
        "capital_titan_i": "<:ct1:11>",
        "capital_legend": "<:cl:12>",
        "ui_clan_games": "<:cg:5>",
        "th16": "<:th16:6>",
        "res_capital_gold": "<:gold:7>",
        "res_raid_medal": "<:medal:8>",
    }
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    level = E.clan_attribute_embed("Meadow", "#C", "level", 20, 21, badge_url="b")
    assert level.description == "<:up:1> Clan level: **21**\nwas 20" and level.color == E.GREEN
    assert (level.author.name, level.author.icon_url) == ("Meadow", "b")
    league = E.clan_attribute_embed("Meadow", "#C", "war_league", "Crystal League III", "Gold League I")
    assert (
        league.description
        == "<:down:2> War League: <:g1:4> **Gold League I**\nwas <:c3:3> Crystal League III"
    )
    assert league.color == E.RED
    titan = E.clan_attribute_embed("Meadow", "#C", "war_league", "Champion League I", "Titan League III")
    assert (
        titan.description
        == "<:up:1> War League: <:t3:10> **Titan League III**\nwas <:ch1:9> Champion League I"
    )
    assert titan.color == E.GREEN
    capital = E.clan_attribute_embed("Meadow", "#C", "capital_league", "Titan League I", "Legend League")
    assert (
        capital.description
        == "<:up:1> Capital League: <:cl:12> **Legend League**\nwas <:ct1:11> Titan League I"
    )
    no_badge = E.clan_attribute_embed("Meadow", "#C", "capital_league", "Gold League I", "Gold League II")
    assert no_badge.description == "<:down:2> Capital League: **Gold League II**\nwas Gold League I"
    first = E.clan_attribute_embed("Meadow", "#C", "war_league", "Unranked", "Bronze League III")
    assert first.description.startswith("<:up:1> War League: **Bronze League III**")

    games = E.clan_games_progress_embed(
        "Meadow",
        [E.GamesProgress("Bo", "#B", 50, 900), E.GamesProgress("Al", "#A", 300, 4000, 16)],
        clan_tag="#C",
    )
    assert games.title == "<:cg:5> Clan Games progress" and games.author.name == "Meadow"
    assert games.description.split("\n") == [
        f"<:th16:6> **+300** [Al]({player_link('#A')}) · 4,000 <:up:1>",  # goal reached
        f"**+50** [Bo]({player_link('#B')}) · 900/4,000",
    ]

    gave = E.capital_contribution_embed("Al", "#A", 12_000)
    assert gave.title == "Al (#A)" and gave.description == "Contributed <:gold:7> **12,000** Capital Gold"
    raid = E.raid_attack_embed("Al", 2, 4000, 6, 6, tag="#A")
    assert raid.title == "Al (#A)" and "**2** attacks · <:gold:7> **4,000** looted" in raid.description
    summary = E.raid_summary_embed(
        "Meadow",
        {
            "total_loot": 1_234_567,
            "attack_count": 150,
            "districts_destroyed": 50,
            "offensive_reward": 216,  # for each attack
            "defensive_reward": 350,
        },
        [
            {
                "player_tag": "#A",
                "name": "Al",
                "loot": 24_000,
                "attacks": 6,
                "attack_limit": 6,
                "town_hall": 16,
            },
            {"player_tag": "#B", "name": "Bo", "loot": 24_100, "attacks": 5, "attack_limit": 6},
        ],
        clan_tag="#C",
    )
    assert summary.description.split("\n") == [
        "<:gold:7> **1,234,567** Capital Gold looted",
        "**150** attacks · **50** districts destroyed",
        "<:medal:8> **216** medals per attack · **350** for defense",
        "<:medal:8> **1,646** with all 6 attacks",
        "<:down:2> **1** of 2 raiders left attacks unused",
        "",
        "**Raiders**",
        f"**1.** [Bo]({player_link('#B')}) · **24,100** · <:down:2> 5/6",
        f"**2.** <:th16:6> [Al]({player_link('#A')}) · **24,000**",
    ]


def test_clan_settings_embed():
    long_desc = "x" * 2000
    embed = E.clan_settings_embed(
        "Clan",
        "#C",
        [
            ("description", "Old *rules*", long_desc),
            ("type", "open", "inviteOnly"),
            ("war_frequency", "always", "oncePerWeek"),
            ("required_town_hall", 12, 14),
            ("required_trophies", 1000, 2400),
            ("public_war_log", True, False),
            ("location", None, "International"),
            ("labels", ["Clan Wars", "Friendly"], ["Clan Wars", "Competitive", "Clan Games"]),
        ],
    )
    lines = embed.description.splitlines()
    assert "**Clan type**: Anyone can join → **Invite only**" in lines
    assert "**War frequency**: Always → **Once a week**" in lines
    assert "**Required Town Hall**: TH12 → **TH14**" in lines
    assert "**Required trophies**: 1,000 → **2,400**" in lines
    assert "**Public war log**: Yes → **No**" in lines
    assert "**Location** set to **International**" in lines  # never "None"
    assert "**Labels**: added **Clan Games**, **Competitive**; removed **Friendly**" in lines
    old, new = embed.fields
    assert old.name == "Old description" and old.value == "Old \\*rules\\*"
    assert new.name == "New description" and len(new.value) <= 1024 and new.value.endswith("…")
    assert len(embed) <= 6000
    empty = E.clan_settings_embed("Clan", "#C", [("description", "", "Hi")])
    assert empty.fields[0].value == "*(empty)*"
    typed = "[loot](https://a.example) [gems](https://evil.example)"
    linked = E.clan_settings_embed("Clan", "#C", [("description", "Hi", typed)])
    assert "](" not in linked.fields[1].value  # no link hides where it leads


def test_clan_move_embed_and_profile_view():
    ours = E.clan_move_embed("Alice", "#A", "Old Clan", "New Clan", "#NEW", own_clan=True)
    assert ours.title == "Alice (#A)" and ours.url == player_link("#A")
    assert ours.description.startswith("Left **Old Clan** · now in **[New Clan](")
    assert "`#NEW`" in ours.description and "this server's clans" in ours.description
    theirs = E.clan_move_embed("Alice", "#A", "Old Clan", None, "#NEW")
    assert "this server" not in theirs.description and "[\\#NEW]" in theirs.description  # no name: the tag
    [button] = E.profile_view("#A").children
    assert button.label == "Profile"
    assert button.style is discord.ButtonStyle.link
    assert button.url == player_link("#A")


# ------------------------------------------------------------------ cog batching / routing


class FakeBot:
    def __init__(self, db):
        self.db = db
        self.cogs = {}
        self.get_channel = lambda channel_id: NS(id=channel_id)

    def get_cog(self, name):
        return self.cogs.get(name)


class FakeMessage:
    ids = iter(range(1000, 10**6))

    def __init__(self, calls, channel_id, fail=False):
        self.calls, self.channel_id, self.fail, self.id = calls, channel_id, fail, next(self.ids)

    async def edit(self, *, embed):
        if self.fail:
            raise discord.NotFound(type("R", (), {"status": 404, "reason": "gone"})(), "gone")
        self.calls.append(("edit", self.channel_id, None, embed, None))


@pytest.fixture
async def cog(db):
    return Logs(FakeBot(db))


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def fake_send_clan_log(
        bot, clan_tag, log_type, embed, *, content=None, view=None, only=None, ping=True
    ):
        calls.append(("clan_log", clan_tag, log_type, embed, view))
        targets = await bot.db.clan_log_targets(clan_tag, log_type)
        reached = [t for t in targets if only is None or t["channel_id"] in only]
        return [(t, FakeMessage(calls, t["channel_id"]), embed.copy()) for t in reached]

    async def fake_send_to_channel(bot, channel_id, *, content=None, embed=None, view=None, **kw):
        calls.append(("channel", channel_id, content, embed, view))

    monkeypatch.setattr(logs_mod, "send_clan_log", fake_send_clan_log)
    monkeypatch.setattr(logs_mod, "send_to_channel", fake_send_to_channel)
    return calls


async def test_upgrades_and_boosts_are_batched_per_clan(cog, sent):
    await cog.on_clash_units_upgraded(
        ev.UnitsUpgraded("#C", "#A", "Alice", 16, (("Hero", "Barbarian King", 90, 91),))
    )
    await cog.on_clash_units_upgraded(
        ev.UnitsUpgraded(
            "#C",
            "#A",
            "Alice",
            16,
            (("Hero", "Barbarian King", 91, 92), ("Spell", "Overgrowth Spell", None, 1)),
        )
    )
    await cog.on_clash_units_upgraded(
        ev.UnitsUpgraded("#C", "#B", "Bob", 15, (("Troop", "Hog Rider", 11, 12),))
    )
    await cog.on_clash_units_upgraded(ev.UnitsUpgraded(None, "#Z", "Zed", 9, (("Troop", "Giant", 1, 2),)))
    await cog.on_clash_super_troops_boosted(ev.SuperTroopsBoosted("#C", "#A", "Alice", ("Super Archer",)))
    await cog.on_clash_super_troops_boosted(ev.SuperTroopsBoosted("#C", "#A", "Alice", ("Super Archer",)))
    await cog.on_clash_super_troops_boosted(ev.SuperTroopsBoosted(None, "#Z", "Zed", ("Super Giant",)))
    assert sent == []

    await cog.flush_now()
    assert [(c[1], c[2]) for c in sent] == [("#C", "upgrades"), ("#C", "super_troops")]
    upgrades = sent[0][3].description
    assert "Barbarian King 90 → **92**" in upgrades
    assert "Overgrowth Spell unlocked" in upgrades
    assert "Hog Rider 11 → **12**" in upgrades
    assert "Zed" not in upgrades
    assert sent[0][3].author.name == "#C"  # clan not in the DB: falls back to the tag
    assert sent[1][3].description == f"**[Alice]({player_link('#A')})** boosted **Super Archer**"

    sent.clear()
    await cog.flush_now()
    assert sent == []


async def stored_war(db, *, ended_ago: timedelta, war_type: str = "random") -> dict:
    """A war in the database the way the collector stores it: Alice used both attacks, Bob one,
    Cara none; the opponent attacked once."""
    end = datetime.now(UTC) - ended_ago
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, opponent_name, war_type, state, "
        "team_size, attacks_per_member, start_time, end_time, clan_stars, opponent_stars, "
        "clan_destruction, opponent_destruction, result) "
        "VALUES ('#C', ?, '#O', 'Opp', ?, 'warEnded', 3, 2, ?, ?, 7, 3, 80.0, 40.0, 'win')",
        (
            (end - timedelta(hours=47)).isoformat(),
            war_type,
            (end - timedelta(hours=24)).isoformat(),
            end.isoformat(),
        ),
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (war_id, "#A", "Alice", 16, 1, 0),
            (war_id, "#B", "Bob", 15, 2, 0),
            (war_id, "#K", "Cara", 14, 3, 0),
            (war_id, "#X", "Xeno", 16, 1, 1),
        ],
    )
    await db.executemany(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, new_stars, is_opponent, seen_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 'x')",
        [
            (war_id, 1, "#A", "#X", 2, 80.0, 2, 0),
            (war_id, 2, "#A", "#X", 3, 100.0, 1, 0),
            (war_id, 3, "#B", "#X", 1, 50.0, 0, 0),
            (war_id, 4, "#X", "#A", 3, 100.0, 3, 1),
        ],
    )
    return dict(await db.fetchone("SELECT * FROM wars WHERE id = ?", (war_id,)))


@pytest.fixture
async def war_logs(db):
    """The logs of a war's result and of missed attacks, on in one channel."""
    for log_type in ("war_state", "war_missed", "cwl_missed"):
        await db.set_clan_log(1, "#C", log_type, 100)


async def test_missed_attacks_post_from_stored_rows(cog, sent, db, war_logs):
    # The listener reads the members and attacks from the database: rows, not dicts.
    war = await stored_war(db, ended_ago=timedelta(minutes=2))
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war, "inWar", "warEnded"))
    posts = {c[2]: c[3] for c in sent}
    assert set(posts) == {"war_state", "war_missed"}
    attacks = {f.name: f.value for f in posts["war_state"].fields}["Attacks"]
    assert "**3**/6 · ▼ **3** missed" in attacks
    missed = posts["war_missed"]
    assert missed.title == "Missed attacks"
    two, cara, gap, one, bob = missed.description.split("\n")
    assert (two, gap, one) == ("▼ **2 attacks missed**", "", "▼ **1 attack missed**")
    assert "[Cara]" in cara and "[Bob]" in bob


async def test_missed_attacks_post_marks_who_had_left_the_clan(cog, sent, db, war_logs):
    await db.add_guild_clan(1, "#C")
    war = await stored_war(db, ended_ago=timedelta(minutes=2))
    end = datetime.fromisoformat(war["end_time"])
    await db.executemany(
        "INSERT INTO clan_membership_events (clan_tag, player_tag, kind, occurred_at) VALUES ('#C', ?, ?, ?)",
        [
            ("#B", "leave", (end - timedelta(hours=9)).isoformat()),  # back before the end
            ("#B", "join", (end - timedelta(hours=2)).isoformat()),
            ("#K", "leave", (end - timedelta(hours=9)).isoformat()),
        ],
    )
    await db.execute(  # read every minute
        "INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Clan', ?)",
        ((end + timedelta(minutes=1)).isoformat(),),
    )
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war, "inWar", "warEnded"))
    missed = {c[2]: c[3] for c in sent}["war_missed"]
    head, _, _, cara, _, _, bob = missed.description.split("\n")
    assert head == "▼ **3** attacks missed · **2** players (**1** had left the clan)"
    assert "[Cara]" in cara and cara.endswith(" · left the clan")
    assert "[Bob]" in bob and "the clan" not in bob


async def test_result_post_survives_a_failing_summary(cog, sent, db, war_logs, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bad rows")

    monkeypatch.setattr(logs_mod, "summarize_war", boom)
    war = await stored_war(db, ended_ago=timedelta(minutes=2))
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war, "inWar", "warEnded"))
    posts = {c[2]: c[3] for c in sent}
    assert set(posts) == {"war_state", "war_missed"}
    assert len(posts["war_state"].fields) == 2  # the two sides' lines only: no Attacks/Triples/Top
    assert "Attacks" not in [f.name for f in posts["war_state"].fields]


async def test_result_post_survives_a_failing_missed_attacks_post(
    cog, sent, db, war_logs, monkeypatch, caplog
):
    def boom(*a, **k):
        raise RuntimeError("embed failed")

    monkeypatch.setattr(E, "missed_attacks_embed", boom)
    war = await stored_war(db, ended_ago=timedelta(minutes=2))
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war, "inWar", "warEnded"))
    assert [c[2] for c in sent] == ["war_state"] and "embed failed" in caplog.text


async def test_no_missed_attacks_post_when_the_reads_failed(cog, sent, db, war_logs, monkeypatch):
    war = await stored_war(db, ended_ago=timedelta(minutes=2))
    real = db.fetchall

    async def failing(sql, *a, **k):
        if "war_members" in sql:
            raise RuntimeError("db down")
        return await real(sql, *a, **k)

    monkeypatch.setattr(db, "fetchall", failing)
    await cog.on_clash_war_state(ev.WarStateChanged("#C", {**war, "clan_attacks": 0}, "inWar", "warEnded"))
    assert {c[2] for c in sent} == {"war_state"}


class StubCWL:
    def __init__(self, place="", error=None, delay=0.0, final=False):
        self.place, self.error, self.delay, self.final, self.calls = place, error, delay, final, []

    async def place_after_round(self, clan_tag, round_no):
        self.calls.append((clan_tag, round_no))
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return RoundPlace(self.place, final=self.final)


async def cwl_result(cog, db, stub) -> None:
    """The end of the clan's CWL round 3, with ``stub`` for the CWL cog."""
    cog.bot.cogs["CWL"] = stub
    war = {**await stored_war(db, ended_ago=timedelta(minutes=2), war_type="cwl"), "cwl_round": 3}
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war, "inWar", "warEnded"))


async def test_cwl_result_post_gets_the_place(cog, sent, db):
    await db.set_clan_log(1, "#C", "war_state", 100)
    stub = StubCWL("🏆 **2nd** of 8")
    await cwl_result(cog, db, stub)
    [post, edit] = sent
    assert "Standing" not in [f.name for f in post[3].fields]
    assert edit[:2] == ("edit", 100)
    assert {f.name: f.value for f in edit[3].fields}["Standing"] == "🏆 **2nd** of 8"
    assert stub.calls == [("#C", 3)]


async def test_after_the_last_round_the_place_is_the_final_one(cog, sent, db):
    await db.set_clan_log(1, "#C", "war_state", 100)
    await cwl_result(cog, db, StubCWL("🏆 **2nd** of 8", final=True))
    [_, edit] = sent
    assert (edit[3].fields[-1].name, edit[3].fields[-1].value) == ("Final standing", "🏆 **2nd** of 8")


async def test_cwl_result_post_without_a_place_stays_as_it_is(cog, sent, db):
    await db.set_clan_log(1, "#C", "war_state", 100)
    await cwl_result(cog, db, StubCWL(error=RuntimeError("api down")))
    assert [c[0] for c in sent] == ["clan_log"]


async def test_a_slow_cwl_place_doesnt_hold_up_the_post(cog, sent, db, monkeypatch):
    monkeypatch.setattr(logs_mod, "PLACE_TIMEOUT", 0.05)
    await db.set_clan_log(1, "#C", "war_state", 100)
    await asyncio.wait_for(cwl_result(cog, db, StubCWL("🏆 **2nd** of 8", delay=5)), 2)
    assert [c[0] for c in sent] == ["clan_log"]


async def test_no_place_lookup_without_a_war_state_log(cog, sent, db):
    war = {**await stored_war(db, ended_ago=timedelta(minutes=2), war_type="cwl"), "cwl_round": 3}
    stub = cog.bot.cogs["CWL"] = StubCWL("🏆 **2nd** of 8")
    await cog.on_clash_war_state(ev.WarStateChanged("#C", war, "inWar", "warEnded"))
    assert stub.calls == []


def top_attacker(tag="#A", name="Alice", **kw) -> TopAttacker:
    """A top attacker for the result post tests: one 3★ hit unless told otherwise."""
    fields = dict(town_hall=16, map_position=1, attacks=1, stars=3, new_stars=3, destruction=100.0, triples=1)
    return TopAttacker(tag=tag, name=name, **(fields | kw))


def war_summary(**kw) -> WarSummary:
    """A war summary for the result post tests: 4 of 4 attacks used, no triples, no top list."""
    fields = dict(
        used=4, possible=4, missed=0, opp_used=0, opp_possible=0, triples=0, opp_triples=None, top=()
    )
    return WarSummary(**(fields | kw))


async def test_result_post_summary_regular(db):
    war = await stored_war(db, ended_ago=timedelta(minutes=2))
    members = [dict(r) for r in await db.fetchall("SELECT * FROM war_members WHERE war_id = ?", (war["id"],))]
    attacks = [dict(r) for r in await db.fetchall("SELECT * FROM war_attacks WHERE war_id = ?", (war["id"],))]
    summary = summarize_war(war, members, attacks)
    embed = E.war_state_embed(war, "warEnded", summary=summary)
    assert [f.name for f in embed.fields][2:] == ["Attacks", "Triples", "Top attackers"]
    assert len(embed.fields) == 5
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Attacks"] == "⚔️ **3**/6 · ▼ **3** missed\nTheirs **1**/2"  # short, for a phone
    top = fields["Top attackers"].splitlines()
    assert top[0].startswith("1. ") and "Alice" in top[0]
    assert top[1].startswith("2. ") and "Bob" in top[1]
    assert "**Victory**" in embed.description


def test_result_post_cwl_round_won_with_bonus():
    summary = war_summary(
        used=14, possible=15, missed=1, opp_used=15, opp_possible=15, triples=5, top=(top_attacker(),)
    )
    won = E.war_state_embed(CWL_WAR, "warEnded", summary=summary)
    assert "**Round 7 won**" in won.description
    assert "+ 10 bonus" in won.fields[0].value and "+ 10 bonus" not in won.fields[1].value
    fields = {f.name: f.value for f in won.fields}
    assert "theirs" not in fields["Triples"]
    assert "**100%**" in fields["Top attackers"]  # one attack each: destruction, not triples
    lost = E.war_state_embed({**CWL_WAR, "result": "lose"}, "warEnded", summary=summary)
    assert "+ 10 bonus" not in lost.fields[0].value and "**Round 7 lost**" in lost.description


def test_top_attackers_show_the_number_they_are_ranked_by():
    alice = top_attacker(attacks=2, stars=5, new_stars=5, destruction=200.0, triples=0)
    bob = top_attacker(
        "#B",
        "Bob",
        town_hall=15,
        map_position=2,
        attacks=2,
        stars=6,
        new_stars=4,
        destruction=200.0,
        triples=2,
    )
    summary = war_summary(triples=2, top=(bob, alice))
    embed = E.war_state_embed(WAR, "warEnded", summary=summary)
    lines = {f.name: f.value for f in embed.fields}["Top attackers"].splitlines()
    assert "**4** new (6 total)" in lines[0] and "2 triples" in lines[0]
    assert "**5**" in lines[1] and "new" not in lines[1] and "triple" not in lines[1]
    one = top_attacker("#C", "Cy", stars=3, new_stars=2, destruction=91.0, triples=0)
    cwl = E.war_state_embed(CWL_WAR, "warEnded", summary=war_summary(used=1, possible=1, top=(one,)))
    assert "**2** new (3 total)" in cwl.fields[-1].value and "**91%**" in cwl.fields[-1].value


def test_top_attackers_say_how_many_more_did_the_same():
    """They are named by their place on the map then."""
    three = tuple(top_attacker(f"#{n}", n) for n in ("Ann", "Bob", "Cid"))
    fields = {}
    for level in (8, 0):
        embed = E.war_state_embed(CWL_WAR, "warEnded", summary=war_summary(top=three, level=level))
        fields[level] = {f.name: f.value for f in embed.fields}["Top attackers"].split("\n")
    assert fields[8] == [*fields[0], "and **8** more did the same"] and len(fields[0]) == 3


def test_the_place_comes_last_in_a_result_with_or_without_a_summary():
    place = "🏆 **2nd** of 8"
    for summary in (None, war_summary(top=(top_attacker(),))):
        embed = E.with_place(E.war_state_embed(CWL_WAR, "warEnded", summary=summary), place)
        assert (embed.fields[-1].name, embed.fields[-1].value) == ("Standing", place)


def test_cwl_war_without_a_round_reads_victory():
    base = {**CWL_WAR, "cwl_round": None}
    for result, word in (("win", "Victory"), ("lose", "Defeat"), ("tie", "Tie")):
        assert f"**{word}**" in E.war_state_embed({**base, "result": result}, "warEnded").description


def test_the_sign_of_a_result():
    for result, start in (("win", "▲ **Victory**"), ("lose", "▼ **Defeat**"), ("tie", "➖ **Tie**")):
        assert E.war_state_embed({**WAR, "result": result}, "warEnded").description.startswith(start)
    assert E.war_state_embed({**WAR, "result": None}, "warEnded").description.startswith("**War ended**")


def test_result_post_with_an_incomplete_record_shows_only_attacks():
    # The bot missed some of our attacks: summarize_war leaves triples and top attackers out.
    embed = E.war_state_embed(WAR, "warEnded", summary=war_summary(used=10, possible=10, triples=None))
    assert [f.name for f in embed.fields][2:] == ["Attacks"]


def test_result_post_when_nobody_missed():
    embed = E.war_state_embed(WAR, "warEnded", summary=war_summary(used=4, possible=4, missed=0))
    assert {f.name: f.value for f in embed.fields}["Attacks"] == "⚔️ **4**/4 · ▲ none missed"


def test_one_triple_is_singular():
    alice = top_attacker(attacks=2, stars=5, new_stars=5, triples=1)
    embed = E.war_state_embed(WAR, "warEnded", summary=war_summary(triples=1, top=(alice,)))
    assert {f.name: f.value for f in embed.fields}["Top attackers"].endswith(" · 1 triple")


def test_result_post_without_summary_is_unchanged():
    embed = E.war_state_embed(WAR, "warEnded")
    assert len(embed.fields) == 2


async def test_clan_settings_log(cog, sent, db):
    await db.set_clan_log(1, "#C", "clan_settings", 100)
    await cog.on_clash_clan_settings(ev.ClanSettingsChanged("#C", "Clan", (("type", "open", "closed"),)))
    [(_, tag, log_type, embed, _)] = sent
    assert (tag, log_type) == ("#C", "clan_settings")
    assert "Anyone can join → **Closed**" in embed.description


async def test_join_and_leave_have_profile_button(cog, sent, db):
    await db.set_clan_log(1, "#C", "join_leave", 100)
    m = MemberSnap(
        tag="#A",
        name="Alice",
        role="member",
        town_hall=16,
        trophies=5000,
        league=None,
        donations=0,
        received=0,
    )
    await cog.on_clash_member_join(ev.MemberJoined("#C", "Clan", m, 40))
    await cog.on_clash_member_leave(ev.MemberLeft("#C", "Clan", m, 39))
    assert [c[2] for c in sent] == ["join_leave", "join_leave"]
    for call in sent:
        assert call[4].children[0].url == player_link("#A")
    join, leave = sent[0][3], sent[1][3]
    assert join.footer.text == "Joined Clan [40/50]" and join.timestamp is not None
    assert leave.footer.text == "Left Clan [39/50]"
    assert "?" not in join.description  # no API client: only what the member list has


async def test_no_join_leave_log_means_no_player_fetch(cog, sent):
    class Coc:
        async def get_player(self, tag):
            raise AssertionError("fetched without a log")

    cog.bot.coc = Coc()
    m = MemberSnap(tag="#A", name="A", role="member", town_hall=16, trophies=1, league=None,
                   donations=0, received=0)  # fmt: skip
    await cog.on_clash_member_join(ev.MemberJoined("#C", "Clan", m, 40))
    assert sent == []


async def test_join_uses_the_full_profile(cog, sent, db):
    await db.set_clan_log(1, "#C", "join_leave", 100)

    class Coc:
        async def get_player(self, tag):
            return type("P", (), {
                "_raw_data": {
                    "leagueTier": {"name": "Legend I"},
                    "heroes": [
                        {"name": "Barbarian King", "level": 110, "village": "home"},
                        {"name": "Battle Machine", "level": 35, "village": "builderBase"},
                    ],
                },
                "town_hall": 18, "trophies": 4938, "war_stars": 3221,
            })()  # fmt: skip

    cog.bot.coc = Coc()
    m = MemberSnap(tag="#A", name="Al_ice", role="member", town_hall=18, trophies=4938, league="Legend I",
                   donations=0, received=0)  # fmt: skip
    await cog.on_clash_member_join(ev.MemberJoined("#C", "Clan", m, 30))
    embed = sent[0][3]
    assert embed.title == "Al\\_ice (#A)"
    assert "**110**" in embed.description and "Battle Machine" not in embed.description
    assert "**3,221**" in embed.description


@pytest.mark.parametrize(
    ("percent", "said"),
    [(0.0, "✅ not rushed"), (0.004, "✅ not rushed"), (0.0051, "⚠️ **0.01%** rushed")],
)
def test_the_join_post_warns_only_about_a_rushed_base(percent, said):
    """By the number people see: "0.00% rushed" never comes with a warning."""
    stats = replace(STATS, rushed=percent)
    assert E.member_join_embed("Meadow", M, 30, stats).description.endswith(f"**3,221** {said}")


def test_join_and_leave_lines():
    join = E.member_join_embed("Meadow", M, 30, STATS)
    head, more = join.description.split("\n")
    assert "TH **18**" in head and "**4,938**" in head
    assert "Barbarian King **110**" in head  # no emoji uploaded in tests: the name instead
    assert "**3,221**" in more and "**0.79%** rushed" in more
    assert "rushed" not in E.member_join_embed("A", M, 30, E.JoinStats(18, 1, None, (), 0, None)).description
    leave = E.member_leave_embed("Meadow", M, 29, 12, 3, badge_url="https://x/b.png")
    assert leave.description.endswith("**12**\xa0▲ **3**\xa0▼")
    assert leave.footer.icon_url == "https://x/b.png"
    moved = E.with_new_clan(leave, "Somewhere Else!", "#2CCUUVVJ9")
    assert moved.footer.text == "Left Meadow [29/50]\nJoined Somewhere Else! (#2CCUUVVJ9)"
    assert moved.footer.icon_url == "https://x/b.png"
    assert "this server" in E.with_new_clan(leave, None, "#N", own_clan=True).footer.text


def test_a_phone_never_parts_an_icon_from_its_number(monkeypatch):
    """Its app may end a line right after a picture: the last hero's level then stood alone on the next
    one. The invisible U+2060, or a no-break space, holds the two together."""
    from clashhero.services.emojis import EMOJIS

    icons = "th16 th18 lt_legend_i barbarian_king archer_queen ui_war_star ui_donate_troops super_archer"
    arrows = {"ui_arrow_up": "<:up:2>", "ui_arrow_down": "<:down:3>"}
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in icons.split()} | arrows)
    join = E.member_join_embed("Meadow", M, 30, STATS).description.split("\n")
    heroes = "<:barbarian_king:1>\u2060**110** <:archer_queen:1>\u2060**110**"
    # The two lines hold what they always did, in the same order.
    assert join[0] == f"<:th18:1>\u2060**18** <:lt_legend_i:1>\u2060**4,938** {heroes}"
    assert join[1].startswith("<:ui_war_star:1>\u2060**3,221** ")
    leave = E.member_leave_embed("Meadow", M, 29, 12_345, 6_789).description
    donated = "<:ui_donate_troops:1>\u2060**12,345**\xa0<:up:2> **6,789**\xa0<:down:3>"
    assert leave.startswith("<:th16:1>\u2060**16** ") and leave.endswith(donated)
    ctx = E.PlayerContext(town_hall=18, league="Legend I", trophies=5227)
    for post in (
        E.name_change_embed("#A", "Al", "Alice", ctx),
        E.war_preference_embed("Alice", "#A", True, ctx),
        E.role_change_embed("Meadow", "Alice", "#A", "member", "admin", town_hall=18, trophies=5227),
    ):
        assert "<:th18:1>\u2060**18**" in post.description
    [boosts] = E.super_troops_embeds("Clan", [("Bob", "#B", ["Super Archer"])])
    assert boosts.description.endswith("boosted <:super_archer:1>\xa0**Super Archer**")


async def _setup_move_logs(db):
    await db.add_guild_clan(1, "#OLD")
    await db.add_guild_clan(1, "#NEW")
    await db.add_guild_clan(2, "#OLD")
    await db.set_clan_log(1, "#OLD", "join_leave", 100, ping_role_id=7)
    await db.set_clan_log(2, "#OLD", "join_leave", 200, color=0x123456)


async def test_clan_move_follow_up_marks_own_clans(cog, sent, db):
    await _setup_move_logs(db)
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", "#OLD", "#NEW", "New Clan"))
    await cog.flush_now()
    assert [(c[0], c[1], c[2]) for c in sent] == [("channel", 100, "<@&7>"), ("channel", 200, None)]
    by_channel = {c[1]: c[3] for c in sent}
    assert "this server's clans" in by_channel[100].description
    assert "this server" not in by_channel[200].description
    assert by_channel[200].color.value == 0x123456
    assert "Left **\\#OLD**" in by_channel[100].description  # clan name unknown: tag
    assert sent[0][4].children[0].label == "Profile"


async def test_clan_move_skips_untracked_or_incomplete(cog, sent, db):
    await _setup_move_logs(db)
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", "#OLD", None, None))
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", "#ELSE", "#NEW", "New"))
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", None, "#NEW", "New"))
    await cog.flush_now()
    assert sent == []


LEAVER = MemberSnap(
    tag="#A",
    name="Alice",
    role="member",
    town_hall=16,
    trophies=5000,
    league=None,
    donations=0,
    received=0,
)


async def test_leave_post_gets_the_new_clan(cog, sent, db):
    await _setup_move_logs(db)
    await cog.on_clash_member_leave(ev.MemberLeft("#OLD", "Old Clan", LEAVER, 39))
    assert await cog._recent_leavers() == {"#A"}
    sent.clear()

    # Seen clanless first, then in a new clan: both leave posts are edited, nothing new is sent.
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", "#OLD", None, None))
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", None, "#NEW", "New Clan"))
    assert [(c[0], c[1]) for c in sent] == [("edit", 100), ("edit", 200)]
    assert sent[0][3].footer.text.endswith("Joined New Clan (#NEW) · one of this server's clans")
    assert sent[1][3].footer.text == "Left Old Clan [39/50]\nJoined New Clan (#NEW)"
    assert await cog._recent_leavers() == set()


async def test_failed_edit_posts_the_move_instead(cog, sent, db):
    await _setup_move_logs(db)
    await cog.on_clash_member_leave(ev.MemberLeft("#OLD", "Old Clan", LEAVER, 39))
    cog._left["#A"].posts[0][1].fail = True
    sent.clear()
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", "#OLD", "#X", "X"))
    assert sorted((c[0], c[1]) for c in sent) == [("channel", 100), ("edit", 200)]
    assert "now in" in next(c[3] for c in sent if c[0] == "channel").description


async def test_move_seen_before_the_leave_goes_into_the_leave_post(cog, sent, db):
    await _setup_move_logs(db)

    class Collector:
        def clan_lists_member(self, clan_tag, player_tag):
            return True  # the old clan's poll hasn't noticed the leave yet

    cog.bot.collector = Collector()
    await cog.on_clash_player_clan_changed(ev.PlayerClanChanged("#A", "Alice", "#OLD", "#X", "X"))
    assert sent == []
    await cog.on_clash_member_leave(ev.MemberLeft("#OLD", "Old Clan", LEAVER, 39))
    assert [c[0] for c in sent] == ["clan_log", "clan_log"]  # one for each server, and no edit after it
    assert all(c[3].footer.text.endswith("Joined X (#X)") for c in sent)
    assert await cog._recent_leavers() == set()


async def test_recent_leavers_expire(cog, db):
    old = datetime.now(UTC) - logs_mod.MOVE_WINDOW - timedelta(seconds=1)
    cog._left["#A"] = logs_mod.LeavePost("#OLD", old)
    cog._left["#B"] = logs_mod.LeavePost("#OLD", datetime.now(UTC))
    assert await cog._recent_leavers() == {"#B"}


def test_log_list_shows_each_clan_with_its_badge_and_every_log_type():
    from clashhero.cogs.logs import LogClan, log_list_embeds
    from clashhero.constants import CLAN_LOG_TYPES, SERVER_LOG_TYPES

    clan_rows = [
        {"clan_tag": "#A", "log_type": "donations", "channel_id": 1, "ping_role_id": None},
        {"clan_tag": "#A", "log_type": "role_change", "channel_id": 2, "ping_role_id": 9},
        {"clan_tag": "#A", "log_type": "join_leave", "channel_id": 2, "ping_role_id": None},
        {"clan_tag": "#B", "log_type": "unknown_kind", "channel_id": 3, "ping_role_id": None},
    ]
    server_rows = [{"log_type": "welcome", "channel_id": 4}]
    clans = [LogClan("#A", "Meadow", "https://badge/a.png"), LogClan("#C", "Quiet", None)]
    a, c, b, server = log_list_embeds(clans, clan_rows, server_rows, 0x123456)
    assert (a.author.name, a.author.icon_url, a.author.url) == (
        "Meadow (#A)",
        "https://badge/a.png",
        "https://link.clashofclans.com/?action=OpenClanProfile&tag=A",
    )
    assert a.description == "Posting to <#1>, <#2>"
    fields = {f.name: f.value for f in a.fields}
    assert len(a.fields) == len(CLAN_LOG_TYPES) and all(f.inline for f in a.fields)
    assert (fields["Donation log"], fields["Role change"], fields["War start / end"]) == (
        "<#1>",
        "<#2>\nping <@&9>",
        "—",
    )
    assert "Clan achievements" in fields and "Unit upgrades" in fields  # short names in the grid
    assert c.author.name == "Quiet (#C)" and not c.fields
    assert c.description == "No logs set up for this clan yet. Use `/logs panel`."
    assert b.author.name == "#B" and b.fields[-1].name == "unknown_kind"  # not a linked clan
    assert server.title == "Server logs" and len(server.fields) == len(SERVER_LOG_TYPES)
    assert {f.name: f.value for f in server.fields}["Account linked"] == "<#4>"
    [empty] = log_list_embeds([], [], [])
    assert empty.title == "Server logs"
    assert empty.description == "No logs configured yet. Use `/logs panel`."


def test_log_list_pages_stay_within_discord_limits():
    from clashhero.cogs.logs import LogClan, embed_pages, log_list_embeds
    from clashhero.constants import CLAN_LOG_TYPES

    clans = [LogClan(f"#{i:03d}", f"Clan {i}") for i in range(14)]
    rows = [
        {"clan_tag": c.tag, "log_type": kind, "channel_id": 10**17 + n, "ping_role_id": None}
        for c in clans
        for n, kind in enumerate(CLAN_LOG_TYPES)
    ]
    embeds = log_list_embeds(clans, rows, [])
    pages = embed_pages(embeds)
    assert [e for page in pages for e in page] == embeds and len(pages) > 1
    assert all(len(page) <= 10 and sum(len(e) for e in page) <= 6000 for page in pages)


# ------------------------------------------------------------------ CWL round preparation and lineup log


async def store_cwl_round(db, round_no, members, season="2026-12", day=None):
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, preparation_start, opponent_tag, opponent_name, war_type, cwl_season, "
        "cwl_round, state, team_size) VALUES ('#C', ?, '#O', 'Opp', 'cwl', ?, ?, 'warEnded', ?)",
        (f"2026-12-{day or round_no:02d}T08:00:00+00:00", season, round_no, len(members)),
    )
    await db.executemany(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
        "VALUES (?, ?, ?, ?, ?, 0)",
        [(war_id, tag, name, th, i + 1) for i, (tag, name, th) in enumerate(members)],
    )


A, B, C3, D = ("#A", "Alice", 16), ("#B", "Bob", 15), ("#C3", "Cara", 14), ("#D", "Dan", 16)


def prepared_event(round_no, lineup):
    return ev.CWLRoundPrepared(
        "#C",
        "2026-12",
        round_no,
        f"#W{round_no}",
        datetime(2026, 12, 8, 8, tzinfo=UTC),
        tuple(lineup),
        opponent_tag="#O",
        opponent_name="Opp",
        opponent_badge_url="https://opp",
        opponent_lineup=(("#X", "Xeno", 16), ("#Y", "Yan", 15), ("#Z", "Zed", 15)),
        team_size=len(lineup),
    )


async def cwl_targets(db):
    await db.set_clan_log(1, "#C", "war_state", 100)
    await db.set_clan_log(1, "#C", "cwl_lineup_change", 101)


def by_type(sent):
    return {c[2]: c[3] for c in sent}


async def test_round_prep_posts_and_lineup_changes(cog, sent, db):
    await cwl_targets(db)
    await store_cwl_round(db, 1, [A, B, C3])
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, D]))
    posts = by_type(sent)
    prep = posts["war_state"]
    assert prep.title == "CWL round 2 vs Opp"
    assert prep.description.startswith("**Preparation day** · 3 vs 3")
    assert "Battle day starts" in prep.description
    assert prep.thumbnail.url == "https://opp"
    assert [f.name for f in prep.fields] == ["Our lineup", "Their lineup"]
    changes = prep.description.split("\n\n**Lineup changes from round 1**\n")[1].split("\n")
    assert changes == [f"▲ TH16 [Dan]({player_link('#D')})", f"▼ TH14 [Cara]({player_link('#C3')})"]
    lineup = posts["cwl_lineup_change"]
    assert lineup.title == "CWL round 2 lineup"
    added, removed = lineup.description.split("\n\n")
    assert added.startswith("▲ **Added**\n") and "Dan" in added
    assert removed.startswith("▼ **Removed**\n") and "Cara" in removed


async def test_failing_prep_post_does_not_skip_the_lineup_post(cog, sent, db, monkeypatch):
    await cwl_targets(db)
    await store_cwl_round(db, 1, [A, B, C3])

    def boom(*a, **k):
        raise RuntimeError("embed failed")

    monkeypatch.setattr(E, "cwl_prep_embed", boom)
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, D]))
    assert list(by_type(sent)) == ["cwl_lineup_change"]


async def test_failing_lineup_post_does_not_skip_the_prep_post(cog, sent, db, monkeypatch):
    await cwl_targets(db)
    await store_cwl_round(db, 1, [A, B, C3])

    def boom(*a, **k):
        raise RuntimeError("embed failed")

    monkeypatch.setattr(E, "cwl_lineup_embed", boom)
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, D]))
    assert list(by_type(sent)) == ["war_state"]


async def test_round_posts_once_across_restarts(cog, sent, db):
    await cwl_targets(db)
    await store_cwl_round(db, 1, [A, B, C3])
    event = prepared_event(2, [A, B, D])
    await cog.on_clash_cwl_round_prepared(event)
    count = len(sent)
    assert count == 2
    await cog.on_clash_cwl_round_prepared(event)
    assert len(sent) == count


async def test_round_one_posts_prep_without_changes(cog, sent, db):
    await cwl_targets(db)
    await cog.on_clash_cwl_round_prepared(prepared_event(1, [A, B, C3]))
    posts = by_type(sent)
    assert set(posts) == {"war_state"}
    assert "Lineup changes" not in posts["war_state"].description


async def test_unstored_previous_round_posts_no_changes(cog, sent, db):
    await cwl_targets(db)
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, D]))
    posts = by_type(sent)
    assert set(posts) == {"war_state"}
    assert "Lineup changes" not in posts["war_state"].description


async def test_previous_round_without_members_posts_no_changes(cog, sent, db):
    await cwl_targets(db)
    await store_cwl_round(db, 1, [])
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, D]))
    posts = by_type(sent)
    assert set(posts) == {"war_state"}
    assert "Lineup changes" not in posts["war_state"].description


async def test_unchanged_lineup_posts_no_lineup_log(cog, sent, db):
    await cwl_targets(db)
    await store_cwl_round(db, 1, [A, B, C3])
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, C3]))
    assert set(by_type(sent)) == {"war_state"}


async def test_a_second_cwl_in_the_same_month_posts_its_preparations_once(cog, sent, db):
    """The game held one in June 2026: the first CWL's marks don't silence it."""
    await cwl_targets(db)
    now = datetime.now(UTC)
    await db.execute(
        "INSERT INTO cwl_round_posts (clan_tag, season, round_no, kind, posted_at) "
        "VALUES ('#C', '2026-12', 1, 'prep', ?)",
        ((now - timedelta(days=14)).isoformat(),),
    )
    event = replace(prepared_event(1, [A, B, C3]), war_tag="#N1", locks_at=now + timedelta(hours=20))
    await cog.on_clash_cwl_round_prepared(event)
    await cog.on_clash_cwl_round_prepared(event)
    assert [c[2] for c in sent] == ["war_state"]


async def test_a_preparation_marked_as_posted_by_the_month_stays_posted(cog, sent, db):
    """Marks made by the version before: an update during a CWL posts nothing again."""
    await cwl_targets(db)
    now = datetime.now(UTC)
    await db.execute(
        "INSERT INTO cwl_round_posts (clan_tag, season, round_no, kind, posted_at) "
        "VALUES ('#C', '2026-12', 1, 'prep', ?)",
        ((now - timedelta(hours=4)).isoformat(),),
    )
    event = replace(prepared_event(1, [A, B, C3]), locks_at=now + timedelta(hours=20))
    await cog.on_clash_cwl_round_prepared(event)
    assert sent == []


async def test_lineup_changes_compare_with_the_round_before_in_the_same_cwl(cog, sent, db):
    """Not with the round of that number in a CWL held earlier in the month."""
    await cwl_targets(db)
    await store_cwl_round(db, 1, [D, B, C3])  # prepared December 1
    event = prepared_event(2, [A, B, C3])
    event = replace(event, war_tag="#N2", locks_at=datetime(2026, 12, 19, 8, tzinfo=UTC))
    await cog.on_clash_cwl_round_prepared(event)  # the second CWL's round 1 was never stored
    assert set(by_type(sent)) == {"war_state"}
    await db.execute("DELETE FROM cwl_round_posts")  # as if it was the first look
    await store_cwl_round(db, 1, [A, B, D], day=17)
    await cog.on_clash_cwl_round_prepared(event)
    added, removed = by_type(sent)["cwl_lineup_change"].description.split("\n\n")
    assert "Added" in added and "Cara" in added
    assert "Removed" in removed and "Dan" in removed


async def test_posts_only_to_their_own_targets(cog, sent, db):
    await db.set_clan_log(1, "#C", "cwl_lineup_change", 101)
    await store_cwl_round(db, 1, [A, B, C3])
    await cog.on_clash_cwl_round_prepared(prepared_event(2, [A, B, D]))
    assert set(by_type(sent)) == {"cwl_lineup_change"}


async def test_lineup_changes_of_thirty_players_fit_discord_limits():
    old = [(f"#O{i}", f"Old player number {i}", 16) for i in range(30)]
    new = [(f"#N{i}", f"New player number {i}", 15) for i in range(30)]
    event = prepared_event(2, new)
    to_p = [E.LineupPlayer(n, t, th) for t, n, th in new]
    from_p = [E.LineupPlayer(n, t, th) for t, n, th in old]
    prep = E.cwl_prep_embed(event, clan_name="C", clan_badge_url=None, added=to_p, removed=from_p, at=None)
    lineup = E.cwl_lineup_embed(2, to_p, from_p, clan_name="C", clan_tag="#C")
    for e in (prep, lineup):
        assert all(len(f.value) <= 1024 for f in e.fields)
        assert len(e) <= 6000
