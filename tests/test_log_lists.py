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


def missed_by(players):
    """The missed attacks post of a war in which these (name, tag) didn't attack at all."""
    members = [
        {"player_tag": tag, "name": name, "map_position": i, "is_opponent": 0, "town_hall": 17}
        for i, (name, tag) in enumerate(players, 1)
    ]
    return E.missed_attacks_embed(WAR, E.missed_attacks(members, [], 2), 2)


@pytest.mark.parametrize(("players", "links"), [(20, 20), (50, 0)])
def test_missed_attacks_are_listed_in_one_piece(icons, players, links):
    e = missed_by([(name(i), tag(i)) for i in range(players)])
    assert within_limits(e) and not e.fields
    heading, *lines = e.description.split("\n")
    assert heading == f"<:ui_arrow_down:{ID}> **2 attacks missed**"
    assert [line.split(" ")[0] for line in lines] == [f"**{i}.**" for i in range(1, players + 1)]
    assert e.description.count(f"<:th17:{ID}>") == players
    assert e.description.count("](https://link.clashofclans.com") == links


def test_missed_attacks_without_a_map_position(icons):
    e = E.missed_attacks_embed(WAR, [({"player_tag": "#A", "name": "A", "map_position": None}, 0)], 2)
    assert "None" not in e.description and e.description.split("\n")[1].startswith("[A](")


def players_of(who) -> list:
    return [E.LineupPlayer(name, tag, 17) for name, tag in who]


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


@pytest.mark.parametrize(("levels", "lines"), [(1, 1), (4, 1), (5, 2), (6, 2), (9, 3)])
def test_a_lineups_town_halls_stand_four_in_a_line(icons, levels, lines):
    """With a fifth beside them, a small phone cuts the last icon off from its number."""
    side = tuple((tag(i), name(i), 18 - i) for i in range(levels))
    at = datetime(2027, 1, 2, tzinfo=UTC)
    event = ev.CWLRoundPrepared("#C", "2027-01", 2, "#W", at, side, opponent_lineup=side)
    members = [{"town_hall": th, "is_opponent": opp} for _, _, th in side for opp in (0, 1)]
    for e in (
        E.cwl_prep_embed(event, clan_name="Clan", clan_badge_url=None, added=[], removed=[]),
        E.war_state_embed(WAR, "preparation", members=members),
    ):
        ours, theirs = (f.value for f in e.fields)
        assert ours == theirs and len(ours.split("\n")) == lines
        assert max(line.count("<:th") for line in ours.split("\n")) <= 4
        assert ours.split() == [x for i in range(levels) for x in (f"<:th{18 - i}:{ID}>", "**1**")]


WEEKEND = {"total_loot": 1_234_567, "attack_count": 300, "districts_destroyed": 45}


def raided_by(players, used=()):
    """The summary of a raid weekend of these (name, tag), of whom the first ``used`` that many of their six
    attacks, and the others all."""
    raiders = [
        {"player_tag": tag, "name": name, "town_hall": 17, "loot": 30_000 - i * 100, "attack_limit": 6}
        | {"attacks": used[i] if i < len(used) else 6}
        for i, (name, tag) in enumerate(players)
    ]
    return E.raid_summary_embed("Clan", WEEKEND, raiders)


def test_the_raid_summary_names_the_games_days():
    """A date that Discord converts would be a day early on Pacific time: a weekend starts at 11 PM there."""
    days = {"start_time": "2026-12-18T07:00:00+00:00", "end_time": "2026-12-21T07:00:00+00:00"}
    assert E.raid_summary_embed("Clan", WEEKEND | days, []).description.split("\n")[0] == "Dec 18 – 21"


@pytest.mark.parametrize(("players", "links"), [(20, 20), (50, 0)])
def test_raid_summary_lists_all_raiders_in_one_piece(icons, players, links):
    e = raided_by([(name(i), tag(i)) for i in range(players)])
    assert within_limits(e) and not e.fields
    lines = e.description.split("\n")
    at = lines.index("**Raiders**")
    assert [line.split(" ")[0] for line in lines[at + 1 :]] == [f"**{i}.**" for i in range(1, players + 1)]
    assert e.description.count(f"<:th17:{ID}>") == players
    assert e.description.count("](https://link.clashofclans.com") == links


@pytest.mark.parametrize(("used", "links"), [([6, 5, 6, 0], ["5/6", "0/6"]), ([5] * 8, [])])
def test_in_a_long_raid_list_those_with_unused_attacks_stay_links(icons, used, links):
    """Leaders want to look at them. If even those don't fit, no name is a link."""
    e = raided_by([(name(i), tag(i)) for i in range(50)], used)
    assert within_limits(e) and not e.fields and e.description.count(f"<:th17:{ID}>") == 50
    linked = [line for line in e.description.split("\n") if "](https://link.clashofclans.com" in line]
    assert [line.split(" ")[-1] for line in linked] == links


@pytest.mark.parametrize("post", [missed_by, raided_by, lambda who: lineup_posts([], players_of(who))[0]])
def test_a_tag_tells_two_of_the_same_name_apart(icons, post):
    """Also when the list is so long that names are no links."""
    e = post([("Alex", "#A"), ("Kim", "#K"), ("Alex", "#B")])
    assert ") (#A)" in e.description and ") (#B)" in e.description and "(#K)" not in e.description
    e = post([("Alex", "#A"), ("Alex", "#B"), *((f"{name(i)}Long", tag(i)) for i in range(45))])
    assert "Alex (#A)" in e.description and "Alex (#B)" in e.description


def test_a_tag_tells_two_of_the_same_name_in_a_lineup_apart(icons):
    """One came in for the other."""
    for e in lineup_posts([E.LineupPlayer("Alex", "#A", 17)], [E.LineupPlayer("Alex", "#B", 16)]):
        assert ") (#A)" in e.description and ") (#B)" in e.description


@pytest.mark.parametrize(
    ("raiders", "used", "arrow", "said"),
    [
        (3, [6, 5, 6], "down", "**1** of 3 raiders left attacks unused"),
        (3, [6, 5, 1], "down", "**2** of 3 raiders left attacks unused"),
        (3, [], "up", "All **3** raiders used every attack"),
        (2, [], "up", "Both raiders used every attack"),
        (1, [], None, None),
        (1, [5], None, None),
    ],
)
def test_the_raid_summary_says_who_left_attacks_unused(icons, raiders, used, arrow, said):
    lines = raided_by([(name(i), tag(i)) for i in range(raiders)], used).description.split("\n")
    assert [line for line in lines if "raiders" in line] == (
        [f"<:ui_arrow_{arrow}:{ID}> {said}"] if said else []
    )
    behind = [line.split("** · ")[1:] for line in lines[-raiders:]]
    assert behind == [[f"<:ui_arrow_down:{ID}> {n}/6"] if n < 6 else [] for n in used or [6] * raiders]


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
    e = E.war_state_embed(war, "warEnded")
    assert e.title == "War vs \\_\\_Opp\\_\\_" and [f.name for f in e.fields] == [
        "\\*Clan\\*",
        "\\_\\_Opp\\_\\_",
    ]
    d = E.donations_embed("*Clan*", "#C", [E.Donation("A", 5, 0)])
    assert d.title == "\\*Clan\\* (#C)"
