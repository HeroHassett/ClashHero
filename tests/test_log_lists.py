"""Log posts list everyone (a 50-member clan included) within Discord's limits, count what they
can't show correctly, and never show "None" or "?"."""

from datetime import UTC, datetime

import pytest

from clashhero import events as ev
from clashhero.cogs import _log_embeds as E
from clashhero.services.emojis import EMOJIS

ID = "1301234567890123456"  # app emoji ids are 19 digits: the real length of each icon
FANCY = ["Bo✨Butter", "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ", "☝POINTER☝", "a```b", "*_King_*", "‮rtl"]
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


def lineup_posts(added, removed) -> list:
    """The three posts that say who came into a CWL round's lineup and who went out."""
    lineup = ((tag(0), name(0), 17),)
    event = ev.CWLRoundPrepared("#C", "2027-01", 2, "#W", datetime(2027, 1, 2, tzinfo=UTC), lineup)
    war = {**WAR, "war_type": "cwl", "cwl_round": 2}
    return [
        E.cwl_lineup_embed(2, added, removed),
        E.cwl_prep_embed(event, clan_name="Clan", clan_badge_url=None, added=added, removed=removed),
        E.war_state_embed(war, "inWar", changes=(added, removed)),
    ]


@pytest.mark.parametrize(("players", "links"), [(10, 20), (20, 0)])
def test_lineup_changes_are_listed_in_one_piece(icons, players, links):
    """Up to 20 of the 50 who are signed up can come in, for as many who go out: rather none of the names is
    a link than a gap in the list."""
    added = [E.LineupPlayer(name(i), tag(i), 17) for i in range(players)]
    removed = [E.LineupPlayer(name(i), tag(i), 16) for i in range(players, 2 * players)]
    for e in lineup_posts(added, removed):
        assert within_limits(e) and not any("Player" in f.value for f in e.fields)
        text = e.description
        assert text.count(f"<:th17:{ID}>") == players and text.count(f"<:th16:{ID}>") == players
        assert text.count("](https://link.clashofclans.com") == links and "more" not in text


def test_a_tag_tells_two_of_the_same_name_in_a_lineup_apart(icons):
    added = [E.LineupPlayer("Alex", "#A", 17), E.LineupPlayer("Kim", "#K", 17)]
    for e in lineup_posts(added, [E.LineupPlayer("Alex", "#B", 16)]):
        assert ") (#A)" in e.description and ") (#B)" in e.description and "(#K)" not in e.description


def test_raid_summary_lists_all_raiders(icons):
    season = {"total_loot": 1_234_567, "attack_count": 300, "districts_destroyed": 45}
    raiders = [
        {"name": name(i), "loot": 30_000 - i * 100, "attacks": 6, "attack_limit": 6} for i in range(50)
    ]
    e = E.raid_summary_embed("Clan", season, raiders)
    assert within_limits(e)
    assert "?" not in e.description
    text = listed(e)
    assert all(f"**{i}.**" in text for i in range(1, 51)) and "more" not in text
    assert e.fields[0].name == "Raiders (50)"


@pytest.mark.parametrize("rewards", [{}, {"offensive_reward": 0, "defensive_reward": 0}])
def test_raid_summary_leaves_out_medals_that_arent_counted_yet(icons, rewards):
    e = E.raid_summary_embed("Clan", {"total_loot": 1_234_567, "attack_count": 300, **rewards}, [])
    assert "medal" not in e.description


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


@pytest.mark.parametrize(("players", "links"), [(20, 20), (40, 0)])
def test_the_clan_games_list_is_in_one_piece(icons, players, links):
    """A field going on with the list leaves a gap in it: rather none of the names is a link."""
    entries = [E.GamesProgress(name(i), tag(i), 300, 1200 + i, 17) for i in range(players)]
    e = E.clan_games_progress_embed("Clan", entries, clan_tag="#C")
    assert not e.fields and e.description.count("· 1,2") == players
    assert e.description.count("](https://link.clashofclans.com") == links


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
