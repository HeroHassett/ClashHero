from datetime import UTC, datetime, timedelta

import discord
import pytest

from clashhero.cogs import _live_embeds as L
from clashhero.services.emojis import EMOJIS
from clashhero.utils.seasons import Window, latest_clan_games


def code_lines(text: str) -> list[str]:
    assert text.startswith("```\n") and text.endswith("\n```")
    return text[4:-4].split("\n")


WAR = {
    "war_type": "cwl",
    "cwl_round": 2,
    "state": "inWar",
    "opponent_name": "Opp",
    "opponent_tag": "#OPP",
    "start_time": None,
    "end_time": "2026-11-07T00:00:00+00:00",
    "result": None,
    "attacks_per_member": 1,
    "team_size": 2,
    "clan_stars": 3,
    "opponent_stars": 2,
    "clan_destruction": 50.0,
    "opponent_destruction": 40.0,
    "clan_attacks": 1,
    "opponent_attacks": 1,
}
MEMBERS = [
    {"player_tag": "#A", "name": "A", "town_hall": 16, "is_opponent": 0},
    {"player_tag": "#X", "name": "X", "town_hall": 15, "is_opponent": 1},
]
ATTACKS = [
    {
        "attack_order": 1,
        "attacker_tag": "#A",
        "attacker_pos": 2,
        "defender_tag": "#X",
        "defender_pos": 1,
        "stars": 3,
        "new_stars": 3,
        "destruction": 100.0,
        "is_opponent": 0,
        "seen_at": "2026-11-06T12:00:00+00:00",
    }
]
NAMES = {"#A": "A", "#X": "X"}
JOINED = "\u00a0"  # a space that no line breaks at


def test_war_embed_states():
    e = L.war_embed(WAR, "Clan", MEMBERS, ATTACKS, NAMES, clan_tag="#C", badge_url="https://badge/c.png")
    assert e.title == "CWL round 2 vs Opp" and e.url.endswith("tag=OPP")
    assert e.author.name == "Clan" and e.author.icon_url == "https://badge/c.png"
    assert e.description.startswith("**Battle day** · 2 vs 2\n▲ **Winning**\nEnds <t:")
    assert e.color == discord.Color.gold()
    assert [(f.name, f.inline) for f in e.fields[:2]] == [("Clan", True), ("Opp", True)]
    assert e.fields[0].value == "★ **3** · 50.00%\n⚔️ **1**/2 attacks"
    assert (e.fields[2].name, e.fields[2].value) == ("Our lineup", "TH16×1")
    assert (e.fields[3].name, e.fields[3].value) == ("Their lineup", "TH15×1")
    assert e.fields[4].value == f"⚔️ ★★★ **100%** A{JOINED}→{JOINED}**#1**"
    assert L.th_breakdown(MEMBERS, False) == "TH16×1"

    prep = L.war_embed({**WAR, "state": "preparation"}, "Clan", MEMBERS, [], NAMES)
    assert "**Preparation day**" in prep.description and "Battle day starts" in prep.description
    assert [f.name for f in prep.fields] == ["Our lineup", "Their lineup"]  # no score before battle day

    ended = L.war_embed({**WAR, "state": "warEnded", "result": "win"}, "Clan", MEMBERS, [], {})
    assert ended.description.startswith("▲ **Victory**") and ended.color == discord.Color.green()
    tie = L.war_embed({**WAR, "state": "warEnded", "result": "tie"}, "Clan", MEMBERS, [], {})
    assert "**Tie**" in tie.description and tie.color == discord.Color.light_grey()

    idle = L.war_embed(None, "Clan", [], [], {}, clan_tag="#C", badge_url="https://badge/c.png")
    assert idle.title == "Not in war" and idle.author.name == "Clan" and idle.author.url.endswith("tag=C")


@pytest.mark.parametrize(
    ("ours", "theirs", "says"),
    [
        ((7, 60.0), (5, 80.0), "▲ **Winning**"),
        ((5, 80.0), (7, 60.0), "▼ **Losing**"),
        ((6, 70.5), (6, 70.4), "▲ **Winning**"),  # the destruction decides
        ((6, 70.4), (6, 70.5), "▼ **Losing**"),
        ((0, 0.0), (0, 0.0), "➖ **Tied**"),
    ],
)
def test_a_war_that_is_on_says_who_leads(ours, theirs, says):
    score = {"clan_stars": ours[0], "clan_destruction": ours[1]}
    score |= {"opponent_stars": theirs[0], "opponent_destruction": theirs[1]}
    war = {**WAR, **score}
    assert L.war_embed(war, "Clan", MEMBERS, [], {}).description.split("\n")[1] == says
    for state in ("preparation", "warEnded"):
        told = L.war_embed({**war, "state": state, "result": "win"}, "Clan", MEMBERS, [], {})
        assert says.strip("▲▼➖ ") not in told.description


def test_every_time_in_the_war_message_has_its_clock(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_stopwatch": "<:ui_stopwatch:1>"})
    for state, text in (("preparation", "Battle day starts"), ("inWar", "Ends"), ("warEnded", "Ended")):
        war = {**WAR, "state": state, "result": "win", "start_time": WAR["end_time"]}
        status = L.war_embed(war, "Clan", MEMBERS, [], {}).description
        assert f"\n<:ui_stopwatch:1> {text} <t:" in status


def recent(attacks, names=NAMES):
    [field] = [f for f in L.war_embed(WAR, "Clan", MEMBERS, attacks, names).fields if "attacks" in f.name]
    return field.value.split("\n")


def test_an_attack_line_names_our_player_and_numbers_the_enemy():
    theirs = {**ATTACKS[0], "attacker_tag": "#X", "attacker_pos": 3, "defender_tag": "#A", "defender_pos": 2}
    theirs |= {"is_opponent": 1, "attack_order": 2, "stars": 2, "new_stars": 2, "destruction": 87.4}
    assert recent([*ATTACKS, theirs], {"#A": "Alice", "#X": "Xena"}) == [
        f"🛡️ ★★☆ **87%** **#3**{JOINED}→{JOINED}Alice",
        f"⚔️ ★★★ **100%** Alice{JOINED}→{JOINED}**#1**",
    ]
    nobody_knows = {**ATTACKS[0], "defender_pos": None}
    assert recent([nobody_knows], {}) == [f"⚔️ ★★★ **100%** #A{JOINED}→{JOINED}—"]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Alice the Great", "Alice\u00a0the\u00a0Great"),  # moves to the next row as a whole
        ("A name of 20 letters", "A\u00a0name\u00a0of\u00a020\u00a0le…"),
        ("*Bob*", "\\*Bob\\*"),
        ("אריה", "אריה\u200e"),  # the number stays on its right
        ("\u3164", "#A"),  # shows nothing
    ],
)
def test_no_name_tears_its_attack_line(name, shown):
    assert recent(ATTACKS, {"#A": name}) == [f"⚔️ ★★★ **100%** {shown}{JOINED}→{JOINED}**#1**"]


def test_the_six_latest_attacks_are_shown():
    attacks = [{**ATTACKS[0], "attack_order": n, "defender_pos": n} for n in range(1, 9)]
    assert [line.split("#")[1] for line in recent(attacks)] == ["8**", "7**", "6**", "5**", "4**", "3**"]


def test_a_message_without_a_war_says_what_comes_next():
    war = L.war_embed(None, "Clan", [], [], {})
    assert (war.title, war.description) == (
        "Not in war",
        "The next war shows up here by itself, from preparation day on.",
    )
    cwl = L.war_embed(None, "Clan", [], [], {}, upcoming="CWL")
    assert (cwl.title, cwl.description) == (
        "Not in CWL",
        "The next CWL shows up here by itself, from preparation day on.",
    )


PRIVATE = "The clan's war log is private"
OPEN_IT = "Its leader can make it public in the clan's settings in the game."


def test_the_war_message_says_that_the_war_log_is_private():
    unseen = L.war_embed(None, "Clan", [], [], {}, private=True)
    assert unseen.title == "Can't see this clan's wars"
    assert unseen.description == f"{PRIVATE}, so its wars can't be seen. {OPEN_IT}"
    for state in ("preparation", "inWar"):
        running = L.war_embed({**WAR, "state": state}, "Clan", MEMBERS, [], {}, private=True)
        assert running.description.endswith(f"\n⚠️ {PRIVATE} now, so this may be out of date.")
    over = L.war_embed({**WAR, "state": "warEnded", "result": "win"}, "Clan", MEMBERS, [], {}, private=True)
    assert over.description.endswith(f"\n⚠️ {PRIVATE} now, so newer wars can't be seen.")
    assert unseen.footer.text == over.footer.text == "Updated"  # nothing is promised


@pytest.mark.parametrize("private", [False, True])
def test_a_war_that_is_on_has_the_time_of_the_last_look_at_it(private):
    """It may be drawn again though the game doesn't answer for this clan, or its war log is private now."""
    attacks = [
        {**ATTACKS[0], "attack_order": n, "seen_at": f"2026-11-06T0{n}:00:00+00:00"} for n in (1, 3, 2)
    ]

    def time(war=WAR, attacks=attacks, **looked):
        return L.war_embed(war, "Clan", MEMBERS, attacks, NAMES, private=private, **looked).timestamp

    assert time(looked_at=datetime(2026, 11, 6, 5, tzinfo=UTC)) == datetime(2026, 11, 6, 5, tzinfo=UTC)
    assert time() == datetime(2026, 11, 6, 3, tzinfo=UTC)  # not since the bot was started: its last attack
    over = {**WAR, "state": "warEnded", "result": "win"}
    assert time(over) > datetime.now(UTC) - timedelta(minutes=1)


def test_a_hidden_war_nothing_is_known_about_has_no_time():
    e = L.war_embed({**WAR, "state": "preparation"}, "Clan", MEMBERS, [], NAMES, private=True)
    assert e.footer.text is None and e.timestamp is None


@pytest.mark.parametrize(
    ("war", "upcoming", "footer"),
    [
        (None, "war", "Live"),
        ({"state": "preparation"}, "war", "Live"),  # nobody can attack yet
        ({"state": "inWar"}, "war", "Live, with every new attack"),
        ({"state": "inWar"}, "round", "Live, with every new attack"),
        ({"state": "warEnded", "result": "win"}, "war", "Shows the next war by itself"),
        ({"state": "warEnded", "result": "win"}, "round", "Shows the next round by itself"),
        ({"state": "warEnded", "result": "win"}, "CWL", "Shows the next CWL by itself"),
    ],
)
def test_the_war_message_says_how_it_goes_on(war, upcoming, footer):
    e = L.war_embed(war and {**WAR, **war}, "Clan", MEMBERS, [], {}, upcoming=upcoming)
    assert e.footer.text == footer and e.timestamp is not None


def test_war_embed_leaves_out_an_attack_count_nobody_knows():
    ended = {**WAR, "state": "warEnded", "result": "win", "opponent_attacks": None}
    ours, theirs = L.war_embed(ended, "Clan", MEMBERS, [], {}).fields[:2]
    assert ours.value.endswith("**1**/2 attacks") and theirs.value == "★ **2** · 40.00%"
    none_yet = L.war_embed({**WAR, "opponent_attacks": 0}, "Clan", MEMBERS, [], {})
    assert none_yet.fields[1].value.endswith("**0**/2 attacks")


def test_war_embed_of_a_war_that_ended_unseen():
    """The bot missed its end and no war log told how it went: a friendly war, or a private log."""
    ended = {**WAR, "state": "warEnded", "result": None}
    e = L.war_embed(ended, "Clan", MEMBERS, ATTACKS, NAMES)
    assert e.description.startswith("**War ended** · 2 vs 2\nEnded <t:")
    assert e.description.endswith("⚠️ The bot didn't see the end: this is the last score it saw.")
    # Without the attack counts: more attacks may have followed.
    assert [f.value for f in e.fields[:2]] == ["★ **3** · 50.00%", "★ **2** · 40.00%"]


def test_war_embed_with_game_icons(monkeypatch):
    big = 10**18
    icons = {
        name: f"<:{name}:{big + i}>"
        for i, name in enumerate(
            (
                "ui_sword",
                "ui_shield",
                "ui_war_star",
                "ui_star_new",
                "ui_star_old",
                "ui_star_empty",
                "th16",
                "th15",
            )
        )
    }
    monkeypatch.setattr(EMOJIS, "_by_name", icons)
    war = {**WAR, "clan_badge_url": "https://badge/c.png", "opponent_badge_url": "https://badge/o.png"}
    attacks = [
        {**ATTACKS[0], "attack_order": n, "is_opponent": n % 2, "stars": 2, "new_stars": 1}
        for n in range(1, 21)
    ]
    e = L.war_embed(war, "Clan", MEMBERS, attacks, NAMES)
    assert e.thumbnail.url == "https://badge/o.png" and e.author.icon_url == "https://badge/c.png"
    assert e.fields[0].value.startswith(icons["ui_war_star"])
    assert e.fields[2].value == f"{icons['th16']}×1"
    ours, theirs, *more = e.fields[4].value.split("\n")
    assert len(e.fields[4].value) <= 1024 and len(more) == 4
    stars = icons["ui_star_old"] + icons["ui_star_new"] + icons["ui_star_empty"]
    assert ours == f"{icons['ui_sword']} {stars} **100%** A{JOINED}→{JOINED}**#1**"  # attack 20
    assert theirs.startswith(icons["ui_shield"])  # attack 19
    assert len(e) <= 6000


def test_clan_games_embed():
    rows = [
        {"player_tag": "#A", "name": "A", "points": 4000},
        {"player_tag": "#B", "name": None, "points": 3600},
    ]
    now = datetime.now(UTC)
    running = Window("2026-12", now - timedelta(days=4), now + timedelta(days=2))
    e = L.clan_games_embed("Clan", rows, running, clan_tag="#C")
    assert e.title == "Clan Games · December 2026" and e.author.name == "Clan"
    head, board = e.description.split("\n```", 1)
    assert head.split("\n")[0] == "**7,600** clan points · tier **2**/6"
    assert "**4,400** to tier 3" in head and "Ends <t:" in head
    assert code_lines(f"```{board}") == ["#  POINTS  NAME", "1   4,000  A ✅", "2   3,600  #B"]  # name last
    soon = L.clan_games_embed("Clan", [], Window("2027-01", now + timedelta(days=1), now + timedelta(days=7)))
    assert soon.description.startswith("Starts <t:")
    over = Window("2026-11", now - timedelta(days=9), now - timedelta(days=3))
    over = L.clan_games_embed("Clan", rows, over)
    assert e.footer.text == "Live, every 10 min" and e.timestamp is not None
    assert over.footer.text == "Shows the next Clan Games by itself" and over.timestamp is not None


def test_the_clan_games_medal_is_shown_once(monkeypatch):
    """The title has it."""
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_clan_games": "<:ui_clan_games:1>"})
    now = datetime.now(UTC)
    running = Window("2026-12", now - timedelta(days=1), now + timedelta(days=1))
    e = L.clan_games_embed("Clan", [], running)
    assert e.title == "<:ui_clan_games:1> Clan Games · December 2026"
    assert e.description.startswith("**0** clan points · tier **0**/6\n")


def test_games_summary_lines():
    assert L.games_summary_lines(0)[1].endswith("**3,000** to tier 1")
    assert L.games_summary_lines(60_000) == ["**60,000** clan points", "▲ All 6 reward tiers unlocked"]


def test_the_bar_is_only_full_when_the_tier_is_reached():
    assert L.games_summary_lines(49_850)[1] == "▰▰▰▰▰▰▰▰▰▰▰▱ **150** to tier 6"


def test_fit_table_cuts_rows_to_the_limit():
    rows = [(i, f"Player {i}", 1000) for i in range(50)]
    text = L.fit_table(rows, ["#", "PLAYER", "POINTS"], 500)
    assert len(text) <= 500 and text.endswith("more") and text.count("```") == 2
    assert L.fit_names(["Alice", "Bob", "Carla"], 16) == "Alice and 2 more"
    assert L.fit_names(["Alice", "Bob", "Carl"]) == "Alice, Bob, Carl"
    assert L.fit_names(["Alice", "Bob", "Carl"], 10) == "3 players"


def test_last_seen_and_ago():
    now = datetime.now(UTC)
    assert L._ago((now - timedelta(minutes=5)).isoformat(), now) == "5m"
    assert L._ago((now - timedelta(hours=3)).isoformat(), now) == "3h"
    assert L._ago(None) == "—"
    e = L.last_seen_embed(
        "Clan",
        [
            {"name": "A", "last_seen": now.isoformat(), "day": 3, "week": 9},
            {"name": "B", "last_seen": None, "day": None, "week": None},
        ],
        clan_tag="#C",
        badge_url="https://badge/c.png",
    )
    assert e.title == "Last seen" and e.author.icon_url == "https://badge/c.png"
    assert "NAME" in e.description and "A" in e.description


def test_the_last_seen_message_explains_what_it_shows():
    alice = {"name": "Alice", "last_seen": datetime.now(UTC).isoformat(), "day": 3, "week": 9}
    counts = "24H, 7D: how often ClashHero saw a member donate, attack or upgrade"
    e = L.last_seen_embed("Clan", [alice])
    assert e.footer.text == f"{counts} · Live, every 30 min" and e.timestamp is not None
    e = L.last_seen_embed("Clan", [alice, {"name": "Bob", "last_seen": None, "day": None, "week": None}])
    assert e.footer.text == f"{counts} · — not seen since tracking began · Live, every 30 min"


CLAN = {
    "clan_tag": "#C",
    "name": "Clan",
    "badge_url": None,
    "level": 10,
    "member_count": 2,
    "war_league": "Gold League I",
    "capital_league": None,
}


def showcase(**settings):
    """The live clan message's fields by name, for a clan with these settings."""
    members = [{"town_hall": 16}, {"town_hall": 16}]
    return {f.name: f.value for f in L.clan_showcase_embed(CLAN, members, settings).fields}


def test_the_live_clan_message():
    e = L.clan_showcase_embed(CLAN, [{"town_hall": 16}, {"town_hall": 16}], {"type": "inviteOnly"})
    assert [(f.name, f.value) for f in e.fields] == [
        ("Level", "**10**"),
        ("Members", "**2**/50"),
        ("Type", "Invite only"),
        ("War League", "Gold League I"),
        ("Capital League", "—"),  # none yet
        ("Requirements", "None"),
        ("Town Halls", "TH16×2"),
    ]
    assert e.footer.text == "Live, every 30 min" and e.timestamp is not None
    assert L.clan_showcase_embed(None, [], {}).title


def test_the_live_clan_message_has_the_games_icons(monkeypatch):
    names = ("th16", "th13", "res_trophy", "cwl_gold_i", "capital_titan_ii")
    monkeypatch.setattr(EMOJIS, "_by_name", {name: f"<:{name}:1>" for name in names})
    monkeypatch.setitem(CLAN, "capital_league", "Titan League II")
    shown = showcase(required_town_hall=13, required_trophies=2000)
    assert shown["Town Halls"] == "<:th16:1>×2"
    assert shown["War League"] == "<:cwl_gold_i:1> Gold League I"
    assert shown["Capital League"] == "<:capital_titan_ii:1> Titan League II"
    assert shown["Requirements"] == "<:th13:1> **TH13+**\n<:res_trophy:1> **2,000**"


@pytest.mark.parametrize(
    ("asks", "shown"),
    [
        ({"required_town_hall": 13, "required_trophies": 2000}, "**TH13+**\n🏆 **2,000**"),
        ({"required_town_hall": 13, "required_trophies": 0}, "**TH13+**"),
        ({"required_town_hall": 1, "required_trophies": 2000}, "🏆 **2,000**"),
        ({"required_builder_trophies": 1200}, "🏆 **1,200** Builder Base"),
        # What the game has for a clan that asks for nothing.
        ({"required_town_hall": 1, "required_trophies": 0, "required_builder_trophies": 0}, "None"),
        ({}, "None"),
    ],
)
def test_the_live_clan_message_says_what_a_clan_asks_for(asks, shown):
    assert showcase(type="open", **asks)["Requirements"] == shown


def test_the_live_clan_message_of_a_closed_clan():
    assert showcase(type="closed", required_town_hall=13)["Type"] == "Closed"
    assert showcase()["Type"] == "—"  # not read yet


def test_the_live_clan_message_shows_the_description_as_typed():
    typed = "*** WAR CLAN *** [loot](https://a.example) [gems](https://evil.example)"
    e = L.clan_showcase_embed(CLAN, [], {"description": typed})
    assert e.description.startswith("\\*\\*\\* WAR CLAN") and "](" not in e.description


def test_the_clan_stays_on_top_of_a_page_with_the_maintenance_notice():
    page = {"title": "Raid Weekend", "description": "body"}
    e = L.clan_header(discord.Embed(**page), "Clan", "#C", "https://badge/c.png")
    assert e.author.name == "Clan" and e.author.icon_url == "https://badge/c.png"
    assert e.description == "body"
    e = discord.Embed(**page).set_author(name="API maintenance")  # as make_embed puts it there
    L.clan_header(e, "Clan", "#C", "https://badge/c.png")
    assert e.author.name == "Clan" and e.author.icon_url == "https://badge/c.png"
    assert e.description == "-# API maintenance\nbody"
    assert e.title == "Raid Weekend" and e.thumbnail.url is None
    e = L.clan_row_header(discord.Embed(title="x"), None, "#C")
    assert e.author.name == "#C" and e.author.icon_url is None


def test_a_live_message_of_a_kind_or_clan_nothing_is_known_about_is_listed_too():
    from clashhero.cogs.live import live_list_embeds

    row = {"guild_id": 1, "kind": "other", "scope": "#A", "channel_id": 5, "message_id": 6}
    [e] = live_list_embeds([row], {"#A": None}, {}, None)
    assert e.author.name == "#A" and e.author.icon_url is None
    assert e.description == "🏰 [other](https://discord.com/channels/1/5/6) → <#5>"


async def test_render_reads_database_rows(db):
    from types import SimpleNamespace as NS

    from clashhero.cogs.live import Live

    await db.execute(
        "INSERT INTO clans (clan_tag, name, badge_url, level, member_count, war_league, updated_at) "
        "VALUES ('#C', 'Main', 'https://badge/c.png', 10, 2, 'Gold League I', 'x')"
    )
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES "
        "('#A', 'Alice', 16, '#C', 'x'), ('#B', 'Bob', 15, '#C', 'x')"
    )
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, state, team_size, "
        "attacks_per_member, preparation_start, end_time, clan_stars, clan_attacks, opponent_badge_url) "
        "VALUES ('#C', '#O', 'Opp', 'random', 'inWar', 1, 2, '2026-11-06', ?, 3, 1, 'https://badge/o.png')",
        ("2026-11-08T00:00:00+00:00",),
    )
    await db.execute(
        "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) VALUES "
        "(?, '#A', 'Alice', 16, 1, 0), (?, '#X', 'Xena', 15, 1, 1)",
        (war_id, war_id),
    )
    await db.execute(
        "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, destruction, "
        "is_fresh, new_stars, defender_pos, is_opponent, seen_at) "
        "VALUES (?, 1, '#A', '#X', 3, 100, 1, 3, 1, 0, '2026-11-07T12:00:00+00:00')",
        (war_id,),
    )
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, '#A', '#C', 1200, 'x')",
        (latest_clan_games().id,),
    )
    live = Live(NS(db=db))
    e = await live.render("war_embed", "#C")
    assert e.title == "War vs Opp" and e.author.name == "Main" and e.thumbnail.url == "https://badge/o.png"
    assert e.fields[0].value == "★ **3** · 0.00%\n⚔️ **1**/2 attacks"
    assert e.fields[-1].value.replace(JOINED, " ") == "⚔️ ★★★ **100%** Alice → **#1**"
    cwl = await live.render("cwl_embed", "#C")
    assert cwl.title == "Not in CWL" and cwl.author.icon_url == "https://badge/c.png"
    games = await live.render("clan_games", "#C")
    assert games.author.name == "Main" and "**1,200** clan points" in games.description
    assert "1,200  Alice" in games.description
    seen = await live.render("last_seen", "#C")
    assert "Alice" in seen.description and seen.author.name == "Main"
    clan = await live.render("clan_embed", "#C", {"description": "Hi"})
    assert clan.fields[-1].value == "TH16×1 TH15×1" and clan.thumbnail.url == "https://badge/c.png"


def test_war_board_without_an_attack_count_uses_the_game_rule():
    regular = {**WAR, "war_type": "random", "cwl_round": None, "attacks_per_member": None}
    e = L.war_embed(regular, "Clan", MEMBERS, ATTACKS, NAMES)
    assert "**1**/4 attacks" in e.fields[0].value  # 2 members x 2 attacks


@pytest.mark.parametrize("kind", ["clan_embed", "clan_games", "last_seen"])
async def test_a_live_message_uses_the_servers_colour(db, kind):
    """It follows /config's embed colour like every other reply; gold when unset."""
    from types import SimpleNamespace as NS

    from clashhero.cogs.live import Live
    from clashhero.constants import DEFAULT_EMBED_COLOR

    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#C', 'Main', 'x')")
    live = Live(NS(db=db))
    assert (await live.render(kind, "#C", guild_id=1)).color.value == DEFAULT_EMBED_COLOR
    await db.set_guild_setting(1, "embed_color", 0x00FF00)
    assert (await live.render(kind, "#C", guild_id=1)).color.value == 0x00FF00
