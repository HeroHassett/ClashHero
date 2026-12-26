from types import SimpleNamespace as NS

from clashhero.cogs.accounts import (
    account_block,
    account_label,
    link_list_lines,
    linked_post,
    whois_fields,
)
from clashhero.cogs.setup import clan_linked_text
from clashhero.utils.fmt import clan_link, player_link


def icons(monkeypatch, *names):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in names})


def linked_to(user_id, *, verified=0):
    return {"discord_user_id": user_id, "verified": verified}


def test_link_list_lines_unlinked_last():
    members = [
        {"player_tag": "#A", "name": "Alice"},
        {"player_tag": "#B", "name": "Bob_1"},
        {"player_tag": "#C", "name": "Cat"},
    ]
    lines = link_list_lines(members, {"#B": linked_to(42)}, {42})
    assert lines == [
        "🔗 **Linked** (1)",
        "Bob\\_1 (#B) →\u00a0<@42>",  # the arrow stays with the person when a phone wraps the row
        "",
        "❌ **Not linked** (2)",
        "Alice (#A)",
        "Cat (#C)",
    ]
    assert link_list_lines(members[:1], {"#A": linked_to(1)}, {1})[0] == "🔗 **Linked** (1)"
    assert link_list_lines(members[:1], {}, set())[0] == "❌ **Not linked** (1)"
    assert link_list_lines([], {}, set()) == []


def test_link_list_lines_dont_name_people_outside_the_server():
    """Anyone can add any clan to a server of theirs, and links count in every server."""
    members = [{"player_tag": f"#{n[0]}", "name": n} for n in ("Alice", "Bob", "Cat", "Dan")]
    links = {"#A": linked_to(1), "#B": linked_to(2, verified=1), "#C": linked_to(3)}
    lines = link_list_lines(members, links, {1})
    assert lines == [
        "🔗 **Linked** (1)",
        "Alice (#A) →\u00a0<@1>",
        "",
        "🔗 **Linked, but not in this server** (2)",
        "Bob (#B) ✅",
        "Cat (#C)",
        "",
        "❌ **Not linked** (1)",
        "Dan (#D)",
    ]
    assert link_list_lines(members[:2], links, set())[0] == "🔗 **Linked, but not in this server** (2)"


def test_link_list_lines_name_nobody_in_a_dm():
    members = [{"player_tag": "#A", "name": "Alice"}, {"player_tag": "#B", "name": "Bob"}]
    assert link_list_lines(members, {"#A": linked_to(1)}, None) == [
        "🔗 **Linked** (1)",
        "Alice (#A)",
        "",
        "❌ **Not linked** (1)",
        "Bob (#B)",
    ]


def test_link_list_lines_mark_verified_accounts():
    members = [{"player_tag": "#A", "name": "Alice"}, {"player_tag": "#B", "name": "Bob"}]
    lines = link_list_lines(members, {"#A": linked_to(7, verified=1), "#B": linked_to(8)}, {7, 8})
    assert lines[1:] == ["Alice (#A) ✅ →\u00a0<@7>", "Bob (#B) →\u00a0<@8>"]


def test_link_list_lines_show_town_hall(monkeypatch):
    icons(monkeypatch, "th16")
    members = [
        {"player_tag": "#A", "name": "Al", "town_hall": 16},
        {"player_tag": "#B", "name": "Bo", "town_hall": 15},
    ]
    assert link_list_lines(members, {"#A": linked_to(7)}, {7})[1:] == [
        "<:th16:1> Al (#A) →\u00a0<@7>",
        "",
        "❌ **Not linked** (1)",
        "TH15 Bo (#B)",
    ]


def test_account_label(monkeypatch):
    link = player_link("#20LGL8GV0")
    assert account_label("dev", "#20LGL8GV0", 18) == f"TH18 **[dev]({link})** (#20LGL8GV0)"
    assert account_label("d_v", "#20LGL8GV0") == f"**[d\\_v]({link})** (#20LGL8GV0)"
    icons(monkeypatch, "th18")
    assert account_label("dev", "#20LGL8GV0", 18) == f"<:th18:1> **[dev]({link})** (#20LGL8GV0)"


ACCOUNT = {
    "player_tag": "#A",
    "name": "Al_ex",
    "town_hall": 16,
    "trophies": 5100,
    "league": "Legend I",
    "clan_tag": "#C",
    "clan_role": "admin",
    "is_default": 1,
    "verified": 1,
}


def test_account_block_is_two_short_lines():
    assert account_block(ACCOUNT, {"#C": "Cl_an"}) == [
        f"TH16 **[Al\\_ex]({player_link('#A')})** (#A) ⭐ ✅",
        "🏆 **5,100** · Cl\\_an (Elder)",
    ]
    plain = account_block({**ACCOUNT, "is_default": 0, "verified": 0}, {"#C": "Clan"})
    assert plain[0] == f"TH16 **[Al\\_ex]({player_link('#A')})** (#A)"


def test_account_block_has_no_star_for_the_only_account():
    assert account_block(ACCOUNT, {}, only=True)[0].endswith("(#A) ✅")


def test_account_block_uses_game_icons(monkeypatch):
    icons(monkeypatch, "th16", "lt_legend_i", "res_trophy")
    who, facts = account_block(ACCOUNT, {"#C": "Clan"})
    assert who.startswith("<:th16:1> **[")
    assert facts.startswith("<:lt_legend_i:1> **5,100** · ")
    assert account_block({**ACCOUNT, "league": None}, {})[1].startswith("<:res_trophy:1> **5,100** · ")


def test_account_block_without_a_clan():
    row = {**ACCOUNT, "clan_tag": None, "clan_role": None}
    assert account_block(row, {})[1] == "🏆 **5,100** · Not in a clan"


def test_account_block_links_a_clan_whose_name_is_not_known():
    row = {**ACCOUNT, "clan_tag": "#2Y8"}  # not an escaped "\#2Y8"
    assert account_block(row, {})[1] == f"🏆 **5,100** · [#2Y8]({clan_link('#2Y8')}) (Elder)"


def test_account_block_of_a_player_nothing_is_saved_about():
    """Linked before the game could be asked: no "Not in a clan", which nobody has checked."""
    row = dict.fromkeys(ACCOUNT) | {"player_tag": "#A", "is_default": 1, "verified": 0}
    assert account_block(row, {}) == [f"**[#A]({player_link('#A')})** ⭐"]


PLAYER = {
    "name": "Al_ex",
    "town_hall": 16,
    "trophies": 5100,
    "league": "Legend I",
    "clan_tag": "#C",
    "clan_role": "coLeader",
}


def names(*seen):
    """Stored names of a player, oldest first: (name, day of November 2026 it was first seen)."""
    return [{"name": name, "first_seen": f"2026-11-{day:02}T00:00:00+00:00"} for name, day in seen]


def date(day):
    """How a day of November 2026 is written."""
    return f"<t:{1793491200 + (day - 1) * 86400}:D>"


def previous(player, history):
    """The "Previous names" of /whois, or None without the field."""
    return {name: value for name, value, _ in whois_fields(None, player, history)}.get("Previous names")


def test_whois_fields(monkeypatch):
    icons(monkeypatch, "th16", "lt_legend_i")
    link = {"discord_user_id": 42, "verified": 1, "linked_at": "2026-11-01T00:00:00+00:00"}
    assert whois_fields(link, PLAYER, names(("Old_one", 3), ("Al_ex", 9))) == [
        # The day is that of the link, so it doesn't stand beside "verified".
        ("Linked to", f"<@42> since {date(1)}\n✅ verified", False),
        ("Town Hall", "<:th16:1> **16**", True),
        ("Trophies", "<:lt_legend_i:1> **5,100**", True),
        ("Role", "Co-Leader", True),
        ("Previous names", f"Old\\_one · until {date(9)}", False),
    ]


def test_whois_of_a_link_that_is_not_verified():
    link = {"discord_user_id": 42, "verified": 0, "linked_at": "2026-11-01T00:00:00+00:00"}
    assert whois_fields(link, None, []) == [("Linked to", f"<@42> since {date(1)}", False)]


def test_whois_of_an_account_nobody_has_linked():
    assert whois_fields(None, None, []) == [("Linked to", "Nobody", False)]


def test_whois_of_a_player_without_a_clan():
    fields = whois_fields(None, {**PLAYER, "clan_tag": None, "clan_role": None}, [])
    assert fields[-1] == ("Clan", "Not in a clan", True)


def test_previous_names_leave_out_the_name_in_the_title():
    assert previous(PLAYER, names(("Al_ex", 3))) is None


def test_previous_names_of_a_player_without_stored_names():
    assert previous(PLAYER, []) is None


def test_previous_names_are_listed_newest_first():
    history = names(("One", 3), ("Two", 9), ("Al_ex", 20))
    assert previous(PLAYER, history) == f"Two · until {date(20)}\nOne · until {date(9)}"


def test_previous_names_of_a_player_who_renamed_after_leaving():
    """The bot no longer saw when: the last name it knew has no date."""
    assert previous(PLAYER, names(("One", 3), ("Two", 9))) == f"Two\nOne · until {date(9)}"


def test_previous_names_of_a_player_who_went_back_to_an_old_name():
    assert previous(PLAYER, names(("Al_ex", 3), ("Two", 9))) == "Two"


def test_previous_names_need_a_current_name():
    """Without one the last stored name may well be the current one."""
    assert previous(None, names(("One", 3), ("Two", 9))) is None


def test_previous_names_fit_into_a_field():
    history = names(*((f"{'W' * 90} {day}", day) for day in range(1, 29)), ("Al_ex", 30))
    lines = previous(PLAYER, history).split("\n")
    assert len("\n".join(lines)) <= 1024
    assert lines[0] == f"{'W' * 90} 28 · until {date(30)}"  # the oldest are left out


def test_at_most_15_previous_names_are_listed():
    history = names(*((f"N{day}", day) for day in range(1, 29)), ("Al_ex", 30))
    assert [line.split(" ")[0] for line in previous(PLAYER, history).split("\n")] == [
        f"N{day}" for day in range(28, 13, -1)
    ]


def test_linked_post():
    player = NS(
        name="Al_ex", tag="#A", town_hall=18, trophies=5200, _raw_data={"leagueTier": {"name": "Legend I"}}
    )
    title, lines = linked_post(player, "<@7>")
    assert title == "Al\\_ex (#A)"
    assert lines == ["🔗 Linked to <@7>", "TH **18** 🏆\u2060**5,200**"]


def test_clan_linked_text_says_what_next():
    text = clan_linked_text("Alpha", "#2PP")
    assert text == "Linked **Alpha** `#2PP` to this server.\nNext: `/logs panel` to pick the logs you want."
    with_channel = clan_linked_text("Alpha", "#2PP", "<#5>")
    assert "Default clan for <#5>." in with_channel.splitlines()[0]
    # A verified leader may link their clan, but only a bot manager can use /logs panel.
    leader = clan_linked_text("Alpha", "#2PP", bot_manager=False)
    assert leader.splitlines()[1] == "Next: a bot manager can pick its logs with `/logs panel`."
