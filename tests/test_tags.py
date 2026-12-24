import pytest

from clashhero.utils.fmt import clan_link, player_link
from clashhero.utils.tags import is_valid_tag, linked_tag, normalize_tag, player_links_to_tags


def test_normalize():
    assert normalize_tag(" 2pp ") == "#2PP"
    assert normalize_tag("#ygo8") == "#YG08"


def test_valid():
    assert is_valid_tag("#2PPQLRJ")
    assert not is_valid_tag("#ABC")
    assert not is_valid_tag("#" + "2" * 5000)  # no tag, so an answer never repeats all of it


CLAN = "https://link.clashofclans.com/en?action=OpenClanProfile&tag="
PLAYER = "https://link.clashofclans.com/en?action=OpenPlayerProfile&tag="


@pytest.mark.parametrize(
    ("link", "read"),
    [
        (clan_link("#2PP0JCCL"), ("clan", "#2PP0JCCL")),  # as the bot writes them itself
        (player_link("#9LL8QQ2"), ("player", "#9LL8QQ2")),
        (f"{CLAN}2PP0JCCL", ("clan", "#2PP0JCCL")),
        (f"{CLAN}%232PP0JCCL", ("clan", "#2PP0JCCL")),
        (f"{CLAN}#2PP0JCCL", ("clan", "#2PP0JCCL")),
        (f"  <{PLAYER}%239LL8QQ2>  ", ("player", "#9LL8QQ2")),  # in <> Discord shows no preview
        ("https://link.clashofclans.com/de/?tag=9LL8QQ2&action=openplayerprofile", ("player", "#9LL8QQ2")),
    ],
)
def test_the_games_own_links_have_the_tag_in_them(link, read):
    assert linked_tag(link) == read


@pytest.mark.parametrize(
    "link",
    [
        "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0-2x3",
        "https://link.clashofclans.com/en?action=OpenLayout&id=TH17%3AWB%3AAAAA",
        "https://link.clashofclans.com/en?action=OpenClanProfile",
        f"{CLAN}hello",
        "https://example.com/en?action=OpenClanProfile&tag=2PP0JCCL",
        "https://link.clashofclans.com.example.com/en?action=OpenClanProfile&tag=2PP0JCCL",
        "https://example.com/?to=https://link.clashofclans.com/en?action=OpenClanProfile&tag=2PP0JCCL",
        f"{CLAN}2PP0JCCL and more",
        "#2PP0JCCL",
        "",
    ],
)
def test_any_other_text_is_no_link_to_a_clan_or_player(link):
    assert linked_tag(link) is None


def test_a_list_can_have_links_among_its_tags():
    text = f"Alice {PLAYER}%239LL8QQ2, #2PP0JCCL\n<{PLAYER}8QQ2>|Bob"
    assert player_links_to_tags(text).split() == "Alice #9LL8QQ2 , #2PP0JCCL < #8QQ2 >|Bob".split()


def test_a_clans_link_in_a_list_of_players_gives_no_tag():
    for tag in ("2PP0JCCL", "%232PP0JCCL", "#2PP0JCCL"):
        assert player_links_to_tags(f"{CLAN}{tag}") == "https://link.clashofclans.com/en"
