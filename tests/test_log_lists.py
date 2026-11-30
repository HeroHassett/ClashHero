"""Log posts list everyone (a 50-member clan included) within Discord's limits, count what they
can't show correctly, and never show "None" or "?"."""

import pytest

from clashhero.cogs import _log_embeds as E
from clashhero.services.emojis import EMOJIS

ID = "1301234567890123456"  # app emoji ids are 19 digits: the real length of each icon
FANCY = ["Xc✨Hassan", "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ", "☝PROKING☝", "a```b", "*_King_*", "‮rtl"]
WAR = {"id": 1, "war_type": "random", "clan_name": "Clan", "clan_tag": "#C", "opponent_name": "Opp"}


@pytest.fixture
def icons(monkeypatch):
    names = ["ui_sword", "ui_shield", "ui_arrow_up", "ui_arrow_down", "res_capital_gold", "res_raid_medal"]
    names += ["ui_clan_games", "ui_war_star", *(f"th{n}" for n in range(1, 20))]
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:{ID}>" for n in names})


def name(i: int) -> str:
    return FANCY[i] if i < len(FANCY) else f"Player{i:02d}LongNam"


def tag(i: int) -> str:
    return f"#2PQ8VLY{i:02d}C"


def listed(e) -> str:
    return "\n".join([e.description or "", *(f.value for f in e.fields)])


def within_limits(e) -> bool:
    return (
        len(e) <= 6000
        and len(e.fields) <= 25
        and len(e.description or "") <= 4096
        and all(len(f.value) <= 1024 and len(f.name) <= 256 for f in e.fields)
    )


def test_missed_attacks_lists_all_fifty(icons):
    members = [
        {"player_tag": tag(i), "name": name(i), "map_position": i + 1, "is_opponent": 0, "town_hall": 17}
        for i in range(50)
    ]
    e = E.missed_attacks_embed(WAR, E.missed_attacks(members, [], 2), 2)
    assert within_limits(e)
    text = listed(e)
    assert all(f"**{i + 1}.**" in text for i in range(50)) and "more" not in text
    assert e.fields[0].name.endswith("2 attacks missed") and all(f.name == "​" for f in e.fields[1:])


def test_missed_attacks_without_a_map_position(icons):
    e = E.missed_attacks_embed(WAR, [({"player_tag": "#A", "name": "A", "map_position": None}, 0)], 2)
    assert "None" not in listed(e) and e.fields[0].value.startswith("[A](")


def test_cwl_lineup_lists_everyone(icons):
    added = [E.LineupPlayer(name(i), tag(i), 17) for i in range(50)]
    removed = [E.LineupPlayer(name(i), tag(i), 16) for i in range(50)]
    e = E.cwl_lineup_embed("2026-11", added, removed)
    assert within_limits(e) and e.title == "CWL lineup changed · November 2026"
    text = listed(e)
    assert text.count(f"<:th17:{ID}>") == 50 and text.count(f"<:th16:{ID}>") == 50 and "more" not in text


def test_raid_summary_lists_all_raiders_and_unknown_medals(icons):
    season = {"total_loot": 1_234_567, "attack_count": 300, "districts_destroyed": 45}
    raiders = [
        {"name": name(i), "loot": 30_000 - i * 100, "attacks": 6, "attack_limit": 6} for i in range(50)
    ]
    e = E.raid_summary_embed("Clan", season, raiders)
    assert within_limits(e)
    assert "?" not in e.description and "medals" not in e.description  # not counted yet: left out
    text = listed(e)
    assert all(f"**{i}.**" in text for i in range(1, 51)) and "more" not in text
    assert e.fields[0].name == "Raiders (50)"
    paid = E.raid_summary_embed(
        "Clan", {**season, "offensive_reward": 1200, "defensive_reward": 300}, raiders[:1]
    )
    assert "**1,200** offense medals · **300** defense medals" in paid.description


def test_cut_lists_count_what_they_leave_out():
    huge = [(f"{'x' * 300} {i}") for i in range(60)]
    e = E._fitted(lambda: E.discord.Embed(title="t"), [[("Players", huge)]])
    assert within_limits(e)
    shown = sum(1 for line in listed(e).split("\n") if line.startswith("x"))
    more = int(listed(e).rsplit("… and ", 1)[1].split()[0])
    assert shown + more == 60


def test_clan_games_lists_all_fifty(icons):
    entries = [E.GamesProgress(name(i), tag(i), 300, 1200 + i, 17) for i in range(50)]
    e = E.clan_games_progress_embed("Clan", entries, clan_tag="#C")
    assert within_limits(e) and listed(e).count("· 1,2") == 50 and "more" not in listed(e)


def test_clan_games_cap_is_the_usual_one_unless_given():
    assert E.games_cap() == 4000 and E.games_cap(None) == 4000 and E.games_cap(5000) == 5000
    e = E.clan_games_progress_embed("C", [E.GamesProgress("A", "#A", 100, 4000)], cap=5000)
    assert "4,000/5,000" in e.description and "▲" not in e.description  # not maxed in a 5,000 event
    # A total past 4,000 (an over-count) doesn't raise the cap shown.
    over = E.clan_games_progress_embed("C", [E.GamesProgress("A", "#A", 100, 4300)])
    assert "4,300/4,000 ▲" in over.description


def test_no_none_or_question_marks(icons):
    first = E.clan_attribute_embed("Clan", "#C", "capital_league", None, "Gold League I")
    assert first.description == "Capital League: **Gold League I**"  # nothing before: no "was"
    settings = E.clan_settings_embed(
        "Clan", "#C", [("location", None, "United States"), ("chat_language", "English", None)]
    )
    assert settings.description.split("\n") == [
        "**Location** set to **United States**",
        "**Chat language** cleared · was English",
    ]
    bare = E.war_state_embed({"id": 1}, "preparation")
    assert bare.title == "War" and bare.description == "**Preparation day**"
    ended = E.war_state_embed({"id": 1, "result": None}, "warEnded")
    assert "?" not in ended.title + ended.description + (ended.footer.text or "")
    attack = E.war_attack_embed({"id": 1}, {"is_opponent": 1, "stars": 3, "destruction": 100.0}, "A", "B")
    assert "?" not in (attack.footer.text or "")


def test_clan_names_are_escaped_in_titles_and_field_names(icons):
    war = {**WAR, "clan_name": "*Clan*", "opponent_name": "__Opp__", "clan_stars": 3, "opponent_stars": 1}
    e = E.war_state_embed(war, "inWar")
    assert e.title == "War vs \\_\\_Opp\\_\\_" and [f.name for f in e.fields] == [
        "\\*Clan\\*",
        "\\_\\_Opp\\_\\_",
    ]
    d = E.donations_embed("*Clan*", "#C", [E.Donation("A", 5, 0)])
    assert d.title == "\\*Clan\\* (#C)"
