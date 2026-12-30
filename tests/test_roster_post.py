"""The roster post (layout, Discord limits, step-by-step degrading), its buttons, the suggestion
table and the CSV export: pure rendering, no database."""

import dataclasses
import re
from datetime import UTC, datetime

import discord
import pytest

from clashhero.cogs import _roster_views as views
from clashhero.cogs._info_embeds import BOX_POINTS, ICON_POINTS, LETTER_POINTS, SPACE_POINTS
from clashhero.repos import rosters as repo
from clashhero.repos.roster_scoring import Attacks
from clashhero.services.emojis import EMOJIS
from clashhero.utils.style import ICONS

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
GAME_ICONS = (
    {f"th{i}": f"<:th{i}:13{i:02}567890123456789>" for i in range(1, 21)}
    | {
        name: f"<:{name}:1234567890123456789>"
        for name in ("ui_heroes", "ui_cwl_star", "ui_stopwatch", "res_trophy", "ui_arrow_down", "ui_arrow_up")
    }
    | {"cwl_champion_i": "<:cwl_champion_i:1234567890123456789>"}
)
NAMES = [
    "THE GREENHOUSE",
    "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ",
    "すいか厶厶厶厶厶厶厶厶厶厶厶厶",
    "🔥🔥Fire🔥🔥",
    "`back`tick`",
    "‮RTL‬name",
    "_*" * 7 + "_",
    "Z̤͔ͧ̑̓ä͖̭̈̇lͮ̒ͫǧ̗͚̚o̙̔ͮ̇͐̇",
    "",
]
CWL_GROUPS = [
    {"id": i, "name": n}
    for i, n in enumerate(
        ["Confirmed", "Substitutes", "Available all 7 days", "Available to sub", "Not participating"], 1
    )
]


@pytest.fixture(params=[True, False], ids=["icons", "no-icons"])
def icons(request, monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS) if request.param else {})
    return request.param


def roster(**kw):
    base = {
        "id": 12345,
        "name": "CWL December",
        "clan_tag": "#2UUVVJJC0",
        "category": "cwl",
        "max_members": 65,
        "min_th": 14,
        "max_th": None,
        "min_heroes": 300,
        "start_time": "2026-12-02T08:00:00+00:00",
        "end_time": "2026-12-01T20:00:00+00:00",
        "closed": 0,
        "color": None,
        "sort_by": "th_heroes",
        "autoping_end_hours": 2,
        "autoping_start_hours": None,
        "role_id": 987654321098765432,
        "max_accounts_per_user": 2,
    }
    return {**base, **kw}


def members(n, groups, *, names=NAMES, ugly=False):
    out = []
    for i in range(n):
        out.append(
            {
                "player_tag": f"#9PQ8GC{i:03}",
                "name": ("_*" * 7 + "_") if ugly else names[i % len(names)],
                "town_hall": 19 - i % 4,
                "heroes_total": 480 - i,
                "trophies": None if i % 9 == 0 else 5233 - i * 37,
                "signed_up_at": f"{i:03}",
                "group_id": groups[i % len(groups)]["id"] if groups else None,
                "user_id": 123456789012345678 + i,
                "in_clan": 0 if i % 11 == 3 else 1,
                "left_clan": 1 if i % 22 == 3 else 0,
            }
        )
    return out


def render(r, groups, ms, **kw):
    return views.render_roster_embed(
        r,
        groups,
        ms,
        "SunflowerFields",
        discord.Color.blue(),
        badge_url="https://b/x.png",
        war_league="Champion League I",
        now=NOW,
        updated_at=NOW,
        **kw,
    )


def body(e: discord.Embed) -> str:
    return e.description + "\n" + "\n".join(f.value for f in e.fields)


def assert_within_limits(e: discord.Embed) -> None:
    assert len(e) <= 6000
    assert len(e.description) <= 4096
    assert len(e.fields) <= 25
    assert all(len(f.value) <= 1024 and f.value.strip() and len(f.name) <= 256 for f in e.fields)
    assert len(e.title) <= 256 and len(e.author.name) <= 256 and len(e.footer.text) <= 2048


def player_rows(e: discord.Embed) -> list[str]:
    return [line for line in body(e).split("\n") if "#9PQ8GC" in line]


def seen(line: str) -> str:
    """A line as people see it: Discord finds an icon by its number, whatever its name is."""
    return re.sub(r"<:\w+:(\d+)>", r"<\1>", line)


def shown_and_hidden(e: discord.Embed, ms) -> tuple[int, int]:
    text = body(e)
    shown = sum(m["player_tag"] in text for m in ms)
    hidden = sum(int(x) for x in re.findall(r"… (\d+) more", text))
    return shown, hidden


SCENARIOS = {
    "empty": (roster(), CWL_GROUPS, []),
    "no groups, empty": (roster(), [], []),
    "one": (roster(), CWL_GROUPS, members(1, CWL_GROUPS[:1])),
    "15": (roster(), CWL_GROUPS, members(15, CWL_GROUPS[2:3])),
    "65 over 5 groups": (roster(), CWL_GROUPS, members(65, CWL_GROUPS)),
    "65 in one group": (roster(category="war"), CWL_GROUPS[:1], members(65, CWL_GROUPS[:1])),
    "65 ungrouped": (roster(), [], members(65, [])),
    "65 CJK names": (roster(), CWL_GROUPS, members(65, CWL_GROUPS, names=["厶" * 15, "すいか" * 5])),
    "65 worst case": (
        roster(name="N" * 60),
        [{"id": i, "name": "G" * 47 + f" {i:02}"} for i in range(1, 21)],
        members(65, [{"id": i} for i in range(1, 21)], ugly=True),
    ),
    "30 groups": (
        roster(),
        [{"id": i, "name": f"Group {i:02} " + "x" * 30} for i in range(1, 31)],
        members(40, [{"id": i} for i in range(28, 31)]),
    ),
}


def empty_line(e: discord.Embed) -> str:
    return next((x for x in body(e).split("\n") if x.startswith(views.EMPTY_GROUPS_LABEL)), "")


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_roster_post_fits_discord_and_drops_nobody_silently(name, icons):
    r, groups, ms = SCENARIOS[name]
    e = render(r, groups, ms)
    assert_within_limits(e)
    shown, hidden = shown_and_hidden(e, ms)
    assert shown + hidden == len(ms)
    if len(ms) <= 65:
        assert hidden == 0  # as many as can sign up are always all shown
    if not ms:
        assert "Nobody has signed up yet." in e.description and " · 0" not in body(e)
        return
    # groups with someone in them get a header; empty ones share one line at the end, every
    # one named or counted in "N more"
    filled = {m["group_id"] for m in ms}
    line = empty_line(e)
    listed = line.removeprefix(views.EMPTY_GROUPS_LABEL).split(" · ") if line else []
    more = int(listed.pop()[: -len(" more")]) if listed and listed[-1].endswith(" more") else 0
    empty = [g["name"] for g in groups if g["id"] not in filled]
    assert listed + [None] * more == empty[: len(listed)] + [None] * (len(empty) - len(listed))
    for g in groups:
        assert (f"**{g['name']}** · " in body(e)) == (g["id"] in filled)
    if line:
        assert body(e).rstrip().endswith(line)


def test_roster_post_layout(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    ms = members(4, CWL_GROUPS[:2], names=["Alpha", "Beta", "Gamma", "Delta"])
    ms[1]["in_clan"], ms[1]["left_clan"] = 0, 1
    ms[3]["in_clan"], ms[3]["left_clan"] = 0, 0
    e = render(roster(), CWL_GROUPS[:2], ms)
    assert e.author.name == "SunflowerFields (#2UUVVJJC0)" and e.author.icon_url == "https://b/x.png"
    assert e.title == "CWL December" and e.url and "2UUVVJJC0" in e.url
    info, *sections = e.description.split("\n\n")
    lines = info.split("\n")
    assert lines == [
        "<:cwl_champion_i:1234567890123456789> **Champion League I**",
        "`4/65` signed up",
        "Role <@&987654321098765432>",
        "Min <:th14:1314567890123456789>**14** · <:ui_heroes:1234567890123456789> **300+** hero levels"
        " · Max **2** per player",
        "<:ui_stopwatch:1234567890123456789> Starts <t:1796198400:f>",
        "<:ui_stopwatch:1234567890123456789> Signups close <t:1796155200:R>",
        "🔔 Auto-ping unregistered members 2h before signups close",
        f"-# Updated <t:{int(NOW.timestamp())}:R>",
    ]
    # one title row, over the columns of every group; numbering restarts per group
    assert sections[0].split("\n") == [
        f"{ICONS['clan']} `  HERO TAG       ` NAME",
        "**Confirmed** · 2",
        "<:th19:1319567890123456789> ` 1 480 #9PQ8GC000` Alpha",
        "<:th17:1317567890123456789> ` 2 478 #9PQ8GC002` Gamma",
    ]
    # only a mark behind a name; the group's heading, which counts them, says what it means
    arrow = "<:ui_arrow_down:1234567890123456789>"
    assert sections[1].replace("\xa0", " ").split("\n") == [
        f"**Substitutes** · 2 · {arrow} 1 left clan · ○ 1 not in clan",
        f"<:th18:1318567890123456789> ` 1 479 #9PQ8GC001` Beta {arrow}",
        "<:th16:1316567890123456789> ` 2 477 #9PQ8GC003` Delta ○",
    ]
    assert e.footer.text == "Roster #12345 · sorted by Town Hall + heroes · HERO = hero levels added up"


@pytest.mark.parametrize("sort_by", list(repo.SORT_OPTIONS))
def test_a_row_shows_the_number_its_list_is_sorted_by(sort_by, monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    ms = [members(2, CWL_GROUPS[:1], names=["Alpha"])[1]]
    e = render(roster(sort_by=sort_by), CWL_GROUPS, ms)
    title, _heading, row = e.description.split("\n\n")[1].split("\n")
    if sort_by == "trophies":
        assert title.endswith(" `   CUPS TAG       ` NAME")
        assert row.endswith("` 1 5196 #9PQ8GC001` Alpha")
        assert e.footer.text.endswith(" · sorted by Trophies · CUPS = trophies")
    else:
        assert title.endswith(" `  HERO TAG       ` NAME")
        assert row.endswith("` 1 479 #9PQ8GC001` Alpha")
        assert e.footer.text.endswith(" · HERO = hero levels added up")


def test_a_list_by_trophies_names_each_league(monkeypatch):
    """Below Legend League I trophies count from 0 every week: they only compare within a league."""
    icons = {"lt_legend_league_iii": "<:lt_legend_league_iii:1234567890123456789>"}
    monkeypatch.setattr(EMOJIS, "_by_name", GAME_ICONS | icons)
    ms = members(4, CWL_GROUPS[:1], names=["Alpha", "Beta", "Gamma", "Delta"])
    for m, league, trophies in zip(
        ms, ["Electro League 33", "Legend III", "Legend III", None], [862, 173, 20, None], strict=True
    ):
        m |= {"league": league, "trophies": trophies, "in_clan": 1}
    e = render(roster(sort_by="trophies"), CWL_GROUPS, ms)
    assert e.description.split("\n\n")[1].split("\n")[1:] == [
        "**Confirmed** · 4",
        "-# <:lt_legend_league_iii:1234567890123456789> Legend League III",
        "<:th18:1318567890123456789> ` 1  173 #9PQ8GC001` Beta",
        "<:th17:1317567890123456789> ` 2   20 #9PQ8GC002` Gamma",
        "-# Electro League 33",
        "<:th19:1319567890123456789> ` 3  862 #9PQ8GC000` Alpha",
        "-# League not known",
        "<:th16:1316567890123456789> ` 4    — #9PQ8GC003` Delta",
    ]
    assert "-# League" not in render(roster(), CWL_GROUPS, ms).description


def test_a_league_stands_right_above_a_player(monkeypatch):
    """Also where a long post goes on in the next block, or leaves players out."""
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    leagues = ["Legend League I", "Legend League II", "Legend League III", "Electro League 33"]
    for count in (40, 65, 120):
        ms = [m | {"league": leagues[i % 4]} for i, m in enumerate(members(count, CWL_GROUPS))]
        e = render(roster(sort_by="trophies"), CWL_GROUPS, ms)
        assert_within_limits(e)
        found = 0
        for block in [e.description, *(f.value for f in e.fields)]:
            lines = block.split("\n")
            for i, line in enumerate(lines):
                if line.startswith("-# ") and "League" in line:
                    found += 1
                    assert "#9PQ8GC" in lines[i + 1]
        assert found == 4 * len(CWL_GROUPS)
        assert sum(shown_and_hidden(e, ms)) == count


def test_a_row_leaves_a_name_room_on_a_phone(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    rows = player_rows(render(roster(), CWL_GROUPS, members(12, CWL_GROUPS[:1], names=["Alpha"])))
    assert len(rows) == 12
    for row in rows:
        box = re.match(r"<:th\d+:\d+> `([^`]+)` Alpha", row)[1]
        start = ICON_POINTS + SPACE_POINTS + BOX_POINTS + LETTER_POINTS * len(box) + SPACE_POINTS
        assert start <= 155


@pytest.mark.parametrize("signups", [36, 42, 56, 58])
def test_a_row_looks_the_same_with_one_signup_and_with_many(signups, monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    names = ["Valkyries"]  # a letter more than the average name in the game
    alone = render(roster(), CWL_GROUPS, members(1, CWL_GROUPS, names=names))
    title, _, row = alone.description.split("\n\n")[1].split("\n")
    many = render(roster(), CWL_GROUPS, members(signups, CWL_GROUPS, names=names))
    assert many.fields == []  # one block: Discord leaves a gap between two
    assert many.description.split("\n\n")[1].split("\n")[0] == title
    rows = player_rows(many)
    assert len(rows) == signups and seen(rows[0]) == seen(row)
    assert all(re.match(r"<:\w+:\d+> `[ \d]\d [ \d]{3} #\w{9}` Valkyries", x) for x in rows)


@pytest.mark.parametrize("signups", [59, 62, 65])
@pytest.mark.parametrize("groups", [CWL_GROUPS, CWL_GROUPS[:1]], ids=["five groups", "one group"])
def test_a_second_block_never_starts_inside_a_group(signups, groups, icons):
    e = render(roster(), groups, members(signups, groups, names=["Fifteen letters"]))
    assert_within_limits(e)
    found = 0
    for block in [e.description, *(f.value for f in e.fields)]:
        lines = block.split("\n")
        for i, line in enumerate(lines):
            if heading := re.match(r"\*\*.+\*\* · (\d+)", line):
                rows = lines[i + 1 : i + 1 + int(heading[1])]
                assert len(rows) == int(heading[1]) and all("#9PQ8GC" in row for row in rows)
                found += len(rows)
    assert found == signups


def test_a_town_hall_without_an_icon_is_a_number_in_every_box(monkeypatch):
    # a new Town Hall before its icon is uploaded: all rows change together, so they stay in line
    monkeypatch.setattr(EMOJIS, "_by_name", {k: v for k, v in GAME_ICONS.items() if k != "th18"})
    ms = members(3, CWL_GROUPS[:1], names=["Alpha", "Beta", "Gamma"])
    ms[2]["town_hall"] = None
    assert render(roster(), CWL_GROUPS, ms).description.split("\n\n")[1].split("\n") == [
        "`TH   HERO TAG       ` NAME",
        "**Confirmed** · 3",
        "`19  1 480 #9PQ8GC000` Alpha",
        "`18  2 479 #9PQ8GC001` Beta",
        "` —  3 478 #9PQ8GC002` Gamma",
    ]


def test_the_count_gets_its_own_line_when_a_phone_is_too_narrow():
    def top(league):
        e = views.render_roster_embed(
            roster(), [], [], "Clan", discord.Color.blue(), war_league=league, now=NOW
        )
        return e.description.split("\nRole")[0]

    assert top("Legend League") == "**Legend League** · `0/65` signed up"
    assert top("Champion League III") == "**Champion League III**\n`0/65` signed up"


def test_an_empty_roster_explains_no_columns():
    e = render(roster(), CWL_GROUPS, [])
    assert "NAME" not in e.description and "HERO" not in e.footer.text


def test_empty_groups_share_one_line():
    ms = members(3, CWL_GROUPS[2:3], names=["Alpha", "Beta", "Gamma"])
    e = render(roster(), CWL_GROUPS, ms)
    blocks = e.description.split("\n\n")
    assert blocks[1].split("\n")[1] == "**Available all 7 days** · 3"
    assert blocks[-1] == "-# No one yet: Confirmed · Substitutes · Available to sub · Not participating"
    assert e.description.count(" · 0") == 0
    # every group filled: no line
    full = members(5, CWL_GROUPS)
    assert views.EMPTY_GROUPS_LABEL not in render(roster(), CWL_GROUPS, full).description
    # names are escaped; a long list is cut short with a count
    assert views.empty_groups_line(["*Leads*"]) == "-# No one yet: \\*Leads\\*"
    long = views.empty_groups_line([f"Group {i:02} " + "x" * 40 for i in range(40)])
    assert len(long) <= 1000 and long.endswith(" more")
    assert views.empty_groups_line([]) is None


def test_not_participating_signups_are_listed_but_not_counted():
    ms = members(4, CWL_GROUPS[2:3]) + [
        m | {"group_id": 5, "player_tag": f"#NP{i}"} for i, m in enumerate(members(3, []))
    ]
    e = render(roster(), CWL_GROUPS, ms)
    assert "`4/65` signed up" in e.description
    assert "**Not participating** · 3" in e.description  # still shown, under their group
    assert all(f"#NP{i}" in body(e) for i in range(3))


def test_roster_post_names_are_safe_and_last():
    def name_of(name):
        ms = [members(1, CWL_GROUPS[:1])[0] | {"name": name}]
        return player_rows(render(roster(), CWL_GROUPS, ms))[0].split("` ", 1)[1]

    assert name_of("Ｈ Ｉ Ｍ") == "H I M"
    assert name_of("`a`b") == "'a'b"
    assert name_of("‮evil") == "evil"
    assert name_of("*x*_y_") == r"\*x\*\_y\_"
    assert name_of(None) == "—"
    assert name_of("厶" * 15) == "厶" * 9 + "…"  # clipped by width (20 columns), never mid-character


def test_roster_post_truncates_with_more_only_as_a_last_resort(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    # "Not participating" isn't counted, so more than 65 can be on a roster
    e = render(roster(), CWL_GROUPS, ms := members(130, CWL_GROUPS, ugly=True))
    assert_within_limits(e)
    shown, hidden = shown_and_hidden(e, ms)
    assert shown >= 65 and hidden > 0 and shown + hidden == 130
    assert "-# … " in body(e)


def test_roster_post_info_states():
    bare = render(roster(role_id=None, max_accounts_per_user=None, min_heroes=None), [], [])
    assert "Role" not in bare.description and "per player" not in bare.description
    war = render(roster(category="war"), [], [])
    assert war.description.startswith("⚔️ War · `0/65` signed up")
    no_league = views.render_roster_embed(roster(), [], [], None, discord.Color.blue(), now=NOW)
    assert no_league.description.startswith("🏆 CWL") and no_league.author.name == "#2UUVVJJC0"
    assert "Updated" not in no_league.description
    assert "Nobody has signed up yet." in no_league.description
    assert (
        views.render_roster_embed(roster(color=0xFF8800), [], [], None, discord.Color.blue()).color.value
        == 0xFF8800
    )


STARTS, STARTED = "⏱️ Starts <t:1796198400:f>", "⏱️ Started <t:1796198400:f>"
CLOSED, CLOSED_AT = "🔒 **Signups are closed**", "🔒 **Signups closed** <t:1796155200:R>"
PING = "🔔 Auto-ping unregistered members 2h before signups close"
AFTER_DEADLINE, AFTER_START = datetime(2026, 12, 1, 20, tzinfo=UTC), datetime(2026, 12, 2, 8, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "about", "lines"),
    [
        (NOW, {}, [STARTS, "⏱️ Signups close <t:1796155200:R>", PING]),
        (NOW, {"start_time": None}, ["⏱️ Signups close <t:1796155200:R>", PING]),
        (NOW, {"closed": 1}, [STARTS, CLOSED]),
        (NOW, {"closed": 1, "start_time": None}, [CLOSED]),
        (AFTER_DEADLINE, {}, [STARTS, CLOSED_AT]),  # until the bot's next run closes it
        (AFTER_DEADLINE, {"closed": 1}, [STARTS, CLOSED_AT]),
        (AFTER_START, {"closed": 1}, [STARTED, CLOSED_AT]),
        (AFTER_START, {"end_time": None}, [STARTED]),
        (AFTER_DEADLINE, {"end_time": None}, [STARTS]),  # opened again: its deadline is gone
        (
            NOW,
            {"autoping_end_sent": "2026-12-01T20:00:00+00:00"},
            [STARTS, "⏱️ Signups close <t:1796155200:R>"],
        ),
        (NOW, {"autoping_start_hours": 1}, [STARTS, "⏱️ Signups close <t:1796155200:R>", PING]),
        (
            NOW,
            {"autoping_start_hours": 24},
            [STARTS, "⏱️ Signups close <t:1796155200:R>", f"{PING} and 24h before start"],
        ),
    ],
)
def test_the_post_says_only_what_is_still_true(monkeypatch, now, about, lines):
    """Not the deadline of a closed roster, nor a ping that won't go out."""
    monkeypatch.setattr(EMOJIS, "_by_name", {})
    info = views.roster_info(roster(**about), 0, now=now)
    assert [line for line in info if line[0] in "⏱🔒🔔"] == lines


def test_the_post_of_a_deleted_roster_has_no_deadline(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {})
    info = views.roster_info(roster(), 0, now=NOW, deleted_at=NOW)
    times = [line for line in info if line[0] in "⏱🔒🔔🗑"]
    assert times == [STARTS, f"🗑️ **Deleted** <t:{int(NOW.timestamp())}:R>"]


def test_th_range_text(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {})
    assert views.th_range(14, None) == "Min **TH14**"
    assert views.th_range(None, 16) == "Max **TH16**"
    assert views.th_range(14, 16) == "**TH14–16**"
    assert views.th_range(None, None) == ""


def test_pack_sections_keeps_headers_with_rows():
    sections = [["**A** · 30"] + [f"row {i:02} " + "x" * 90 for i in range(30)], ["**B** · 1", "b row"]]
    chunks = views.pack_sections(1500, sections)
    assert chunks is not None
    assert sum(len(x) for x in chunks[0]) + len(chunks[0]) - 1 <= 1500
    for c in chunks[1:]:
        assert len("\n".join(c)) <= 1024
    for c in chunks:
        assert not c[-1].startswith("**")  # a header never ends a block
    flat = [line for c in chunks for line in c if line]
    assert flat == [line for s in sections for line in s]
    assert views.pack_sections(100, [["x" * 2000]]) is None


def test_roster_buttons(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {})
    view = views.roster_view(7, closed=True)
    signup, optout, refresh, edit = (b.item for b in view.children)
    assert [b.custom_id for b in view.children] == [
        f"roster:{action}:7" for action in ("signup", "optout", "refresh", "edit")
    ]
    assert signup.disabled and optout.disabled and not refresh.disabled and not edit.disabled
    assert str(signup.emoji) == "➕" and str(refresh.emoji) == "🔄" and str(edit.emoji) == "⚙️"
    up, down = "<:ui_arrow_up:1111111111111111111>", "<:ui_arrow_down:2222222222222222222>"
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_arrow_up": up, "ui_arrow_down": down})
    open_view = views.roster_view(10**18)
    assert open_view.children[0].item.emoji.id == 1111111111111111111
    assert open_view.children[1].item.emoji.id == 2222222222222222222
    assert not open_view.children[0].item.disabled
    assert all(len(b.custom_id) <= 100 for b in open_view.children)
    assert views.SignupButton.__discord_ui_compiled_template__.fullmatch("roster:signup:42")["id"] == "42"


def test_ping_chunks_split_a_long_header():
    chunks = views.ping_chunks("**CWL**: " + "word " * 600, [1, 2, 3])
    assert all(len(c) <= 1900 for c in chunks)
    assert chunks[-1].endswith("<@1> <@2> <@3>")
    assert "".join(chunks).count("word") == 600
    solid = views.ping_chunks("**CWL**: " + "x" * 2500, [1])
    assert len(solid) == 2 and len(solid[0]) == 1900 and solid[1].endswith("x\n<@1>")
    assert "".join(solid).count("x") == 2500


def _scored(cands, hist=None, weights=None, *, now=None):
    from clashhero.repos import roster_scoring as S
    from clashhero.repos.roster_weights import PRESETS

    now = now or datetime(2026, 11, 7, tzinfo=UTC)
    return S.score_candidates(
        cands, hist or {}, now, weights or PRESETS["cwl_first"][1], roster_clan_tag="#C", clan_tracked=True
    )


def suggested(ranked, picked, *, preset="cwl_first", manager=True, **kw):
    from clashhero.repos.roster_weights import preset_setting

    args = {"size": len(picked[0]), "substitutes": len(picked[1]), "counts": (11, 6), "locked_confirmed": 0}
    args |= {"seasons": ["2026-12", "2026-11"], "setting": preset_setting(preset), "color": None}
    return views.render_suggestion_embeds(
        {"name": kw.pop("name", "January CWL"), "clan_tag": "#C"},
        ranked,
        kw.pop("excluded", []),
        picked=repo.Lineup(picked[0], [], picked[1]),
        show_scoring=manager,
        **args | kw,
    )


def table(embeds) -> list[str]:
    """A suggestion's lines from the column heads on."""
    lines = "\n".join(e.description for e in embeds).split("\n")
    return lines[next(i for i, line in enumerate(lines) if line.endswith("` NAME")) :]


def boxes(lines) -> list[str]:
    return [m[1] for line in lines if (m := re.search(r"`([^`]+)` ", line))]


def test_a_suggestion_has_rows_like_the_roster_post(monkeypatch):
    from clashhero.repos import roster_scoring as S

    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    signed = {"group": "Available all 7 days"}
    ranked = _scored([
        S.Candidate("#TOP", "Top", 17, 400, **signed),
        S.Candidate("#MID", "*Mid*", 16, 300, **signed),
        S.Candidate("#LOW", "Low", 15, 200, **signed),
        S.Candidate("#LOCK", "Locked", 14, 100, locked=True, group="Confirmed", group_id=1),
    ])  # fmt: skip
    top, _, subs = S.pick(ranked, 2, 1, groups=S.Lineup(1, None, 2))
    (e,) = suggested(ranked, (top, subs), size=3)

    def row(place):
        c, strength = ranked[place - 1].candidate, round(100 * ranked[place - 1].parts["strength"])
        name = {"Locked": f"Locked {ICONS['lock']}", "*Mid*": r"\*Mid\*"}.get(c.name, c.name)
        points = f"{ranked[place - 1].score:.0f}"
        return f"{GAME_ICONS[f'th{c.town_hall}']} ` {place}   —   — {strength:>3} {points:>3}` {name}"

    assert e.description.split("\n")[:2] == [
        "**4** players to choose from",
        "11 CWL rounds and 6 wars on record",
    ]
    assert table([e]) == [
        f"{ICONS['clan']} ` # CWL WAR STR PTS` NAME",
        "**Confirmed** · 2 of 3 · 1 locked",
        row(4),  # its place by points, though a lock put it first
        row(1),
        "",
        "**Substitutes** · 1",
        row(2),
        "",
        "**Not picked** · 1",
        row(3),
    ]


def test_suggestion_columns_follow_the_weights():
    from clashhero.repos import roster_scoring as S
    from clashhero.repos.roster_weights import FACTORS, PRESETS, ScoringSetting

    hist = {"#A": S.History(cwl_attacks=4, cwl_value=3.0, war_attacks=2, war_value=1.0)}
    ranked = _scored([S.Candidate("#A", "Ace", 16, 300), S.Candidate("#B", "Bo", 15, 300)], hist)
    lines = table(suggested(ranked, (ranked[:1], ranked[1:])))
    assert boxes(lines)[0].split() == ["TH", "#", "CWL", "WAR", "STR", "PTS"]
    ace, bo = boxes(lines)[1:]
    assert ace.split()[2] == str(round(100 * ranked[0].parts["cwl"]))
    assert bo.split()[2] == "—"  # nothing recorded: no number that looks measured
    only = ScoringSetting("cwl_first", {f: (100 if f == "strength" else 0) for f in FACTORS})
    strength_only = table(suggested(ranked, (ranked, []), setting=only))
    assert boxes(strength_only)[0].split() == ["TH", "#", "STR", "PTS"]
    # highest weight first, ties in factor order
    assert boxes(table(suggested(ranked, (ranked, []), preset="legends")))[0].split()[2:5] == [
        "RNK",
        "CWL",
        "STR",
    ]
    # each head ends where its numbers end, whatever the columns
    many = _scored([S.Candidate(f"#P{i}", f"P{i}", 16, 300 - i) for i in range(12)], hist)
    for preset in PRESETS:
        found = boxes(table(suggested(many, (many[:5], []), preset=preset)))
        ends = [[m.end() for m in re.finditer(r"\S+", box)] for box in found]
        assert len(found) == 13 and all(x == ends[0] for x in ends), preset


def test_a_suggestion_leaves_a_name_room_on_a_phone(monkeypatch):
    from clashhero.repos import roster_scoring as S

    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    ranked = _scored([S.Candidate(f"#P{i}", "Alpha", 16, 300) for i in range(12)])
    found = boxes(table(suggested(ranked, (ranked[:5], ranked[5:7]))))
    widest = max(LETTER_POINTS * len(box) for box in found)
    assert ICON_POINTS + SPACE_POINTS + BOX_POINTS + widest + SPACE_POINTS <= 165


def test_a_suggestion_marks_only_what_a_leader_has_to_weigh(monkeypatch):
    from clashhero.repos import roster_scoring as S

    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))

    def shown(*cands):
        ranked = _scored(cands)
        (e,) = suggested(ranked, (ranked, []))
        notes = [x for x in e.description.split("\n") if x.startswith("-# ")]
        return [x.rsplit("` ", 1)[1] for x in table([e]) if x.startswith("<:th")], notes

    all_days = S.Candidate("#A", "Ace", 17, 400, group="Available all 7 days")
    sub = S.Candidate("#B", "Bo", 16, 300, group="Available to sub", backup=True)
    locked = S.Candidate("#D", "Dee", 14, 100, locked=True, group="Confirmed")
    # a line for each mark, always in this order: on a phone one long line would tear a mark from its text
    explained = [
        "-# 🔁 signed up as backup",
        "-# 🔒 locked by a roster manager",
    ]
    assert shown(all_days, sub, locked) == (["Ace", "Bo 🔁", "Dee 🔒"], explained)
    locked.heroes_total, sub.heroes_total = 400, 380
    locked.town_hall = sub.town_hall = 17
    assert shown(locked, sub)[1] == explained
    # only the marks that occur are explained
    assert shown(all_days, sub) == (["Ace", "Bo 🔁"], ["-# 🔁 signed up as backup"])
    assert shown(all_days) == (["Ace"], [])


@pytest.mark.parametrize("answers", ["Available all 7 days", "every mark", None])
@pytest.mark.parametrize("name", ["Valkyrie {:02}", "_*_*_*_*_*_*_{:02}"], ids=["plain", "worst"])
def test_a_suggestion_lists_all_65_players(name, answers, icons):
    from clashhero.repos import roster_scoring as S

    cands = []
    for i in range(65):
        group = ["Available to sub", None, "Confirmed"][i % 3] if answers == "every mark" else answers
        c = S.Candidate(f"#P{i:02}", name.format(i), 19 - i % 4, 400, group=group)
        c.locked = group == "Confirmed"
        cands.append(c)
    ranked = _scored(cands)
    low = repo.check_eligibility({"min_th": 14, "max_th": None, "min_heroes": None}, 12, 0)
    excluded = [(S.Candidate(f"#X{i}", f"Low {i}", 12), low) for i in range(30)]
    embeds = suggested(ranked, (ranked[:30], ranked[30:40]), excluded=excluded, rotators=4)
    assert sum(len(e) for e in embeds) <= 6000 and len(embeds) <= 10
    assert all(len(e.description) <= 4096 for e in embeds)
    text = "\n".join(e.description for e in embeds)
    assert all(discord.utils.escape_markdown(c.name) in text for c in cands)
    view = views.SuggestView(_suggestion(ranked, 30, 10), color=None)
    menus = [c for c in view.children if isinstance(c, discord.ui.Select)]
    assert len({c.row for c in menus}) <= 3 and sum(len(m.options) for m in menus) == 65


def _suggestion(ranked, size, substitutes):
    from clashhero.repos.roster_weights import preset_setting

    picked = repo.Lineup(ranked[:size], [], ranked[size : size + substitutes])
    return views.Suggestion(ranked, [], picked, preset_setting("cwl_first"), ["2026-12"], (11, 6))


def test_the_numbers_of_a_suggestion_are_those_of_the_why_menus():
    from clashhero.repos import roster_scoring as S

    ranked = _scored([S.Candidate(f"#P{i:02}", f"Player {i}", 17, 400 - 9 * i) for i in range(30)])
    ranked[20].candidate.locked = True  # picked first, though 20 others have more points
    suggestion = _suggestion(ranked, 5, 2)
    suggestion.picked = repo.Lineup([ranked[20], *ranked[:4]], [], ranked[4:6])
    lines = table(suggested(ranked, (suggestion.picked.confirmed, suggestion.picked.substitutes)))
    in_table = [
        (f"{box.split()[1]}. {name}", box.split()[-1])
        for box, name in re.findall(r"`([^`]+)` (Player \d+)", "\n".join(lines))
    ]
    in_menus = [
        (o.label, o.description.rsplit(" ", 1)[1])
        for menu in views.SuggestView(suggestion, color=None).children
        if isinstance(menu, discord.ui.Select)
        for o in menu.options
    ]
    assert in_table == in_menus and len(in_menus) == 30 and in_menus[0][0].startswith("21. ")


def test_a_suggestion_explains_its_points():
    from clashhero.repos import roster_scoring as S

    ranked = _scored([S.Candidate("#A", "Ace", 16, 300)])

    def how(**kw):
        return suggested(ranked, (ranked, []), **kw)[-1].fields[0].value

    assert "in CWL Nov and Dec 2026 and in wars of the last 180 days" in how()
    assert "CWL (none recorded yet)" in how(seasons=[])
    assert "/roster scoring" not in how()  # there's a button for the weights


def _breakdown_subject(**cand):
    from clashhero.repos import roster_scoring as S
    from clashhero.repos.roster_weights import PRESETS

    c = S.Candidate("#ACE", "Ace", 16, 300, **cand)
    h = S.History(cwl_attacks=9, cwl_value=6.5, cwl_triples=6, cwl_stars=23, war_used=8, war_available=10,
                  cwl_used=9, cwl_available=9)  # fmt: skip
    parts = {"cwl": 0.72, "war": 0.5, "strength": 0.9, "reliability": 0.86, "legend": 0.5, "home": 1.0,
             "activity": 1.0}  # fmt: skip
    return S.Scored(c, h, parts, frozenset({"war", "legend"}), PRESETS["cwl_first"][1], 0.2)


def test_breakdown_embed_lines():
    from clashhero.repos.roster_weights import preset_setting
    from clashhero.utils.style import ICONS

    s = _breakdown_subject(hero_pct=0.9, rushed_pct=0.05, league="Legend League II", clan_tag="#C")
    s.history.cwl_destruction = 9 * 92.4
    s.history.cwl_leagues = {"Titan League II": Attacks(count=2), "Legend League": Attacks(count=7)}
    s.league_shares = {"Legend League": 1.0, "Titan League II": 0.8836}
    e = views.breakdown_embed(
        s,
        rank=3,
        setting=preset_setting("cwl_first"),
        elsewhere=[("2026-11", 15)],
        seasons=["2026-12", "2026-11"],
        color=None,
    )
    text = e.description
    assert "Ace" in e.title and "#3" in e.title
    cwl = "9 attacks · 6 triples · average 2.56★ 92% · Legend League x7, Titan League II x2 at 88%"
    assert f"{ICONS['cwl']} CWL · 35% · 72/100 · {cwl}\n" in text
    assert f"{ICONS['war']} War · 25% · 50/100 · no data, so average" in text
    assert "Strength · 20% · 90/100 · TH16 · heroes 90% of max · 5% rushed" in text
    assert "Reliability · 10% · 86/100 · 8/10 war · 9/9 CWL attacks used" in text
    assert "Ranked · 5% · 50/100 · no data, so average in Legend League II" in text
    assert "-# Off: Activity" in text and "Activity ·" not in text
    assert "CWL stars, any clan · Nov 2026 · 15★" in text
    assert "CWL seasons: Nov and Dec 2026 · regular wars" in text
    assert "CLW" not in text and "None" not in text


def test_breakdown_shows_the_legend_attacks():
    s = _breakdown_subject(league="Legend II")
    s.no_data = frozenset()
    top, below = Attacks(), Attacks()
    top.add(3, 100, 1.0)
    below.add(2, 81, 0.7)
    s.history.ranked = {"Legend League I": top, None: below}
    s.ranked_shares = {"Legend League I": 1.0, "Legend League II": 0.75}
    line = next(x for x in views.breakdown_lines(s) if "Ranked" in x)
    tiers = "Legend League I x1, Legend League II x1 at 75%"  # as they're called now
    assert line.endswith(f"2 attacks · 1 triple · average 2.50★ 90% · {tiers}")
    s.history.ranked = {"Legend League I": top}
    assert views.breakdown_lines(s)[4].endswith("average 3.00★ 100% · Legend League I")
    s.no_data = frozenset({"legend"})
    assert views.breakdown_lines(s)[4].endswith("/100 · no data, so average in Legend League II")
    s.candidate.league = None
    assert views.breakdown_lines(s)[4].endswith("/100 · no data, so average in the lowest league here")


def test_breakdown_shows_the_town_halls_hit_in_wars():
    from clashhero.repos import roster_scoring as S

    s = _breakdown_subject()
    s.no_data = frozenset({"legend"})
    s.history = S.History(war_attacks=3, war_triples=1, war_stars=7, war_destruction=270)
    s.history.war_levels = {19: Attacks(2), 18: Attacks(1)}
    line = next(x for x in views.breakdown_lines(s) if "War" in x)
    assert line.endswith("3 attacks · 1 triple · average 2.33★ 90% against TH18.7")
    s.history.war_levels = {19: Attacks(3)}
    assert next(x for x in views.breakdown_lines(s) if "War" in x).endswith("90% against TH19")


def test_breakdown_embed_unread_strength():
    from clashhero.repos.roster_weights import preset_setting

    e = views.breakdown_embed(
        _breakdown_subject(),
        rank=1,
        setting=preset_setting("cwl_first"),
        elsewhere=[],
        seasons=[],
        color=None,
    )
    assert "TH16 · heroes not read yet · rushed not read yet" in e.description
    assert "CWL stars, any clan" not in e.description


def test_why_says_where_the_player_signed_up():
    from clashhero.repos.roster_weights import preset_setting

    def second_line(**cand):
        e = views.breakdown_embed(_breakdown_subject(**cand), rank=1, setting=preset_setting("cwl_first"),
                                  elsewhere=[], seasons=[], color=None)  # fmt: skip
        return e.description.split("\n")[1]

    assert second_line(group="Available to sub", backup=True) == "🔁 Signed up: **Available to sub**"
    assert second_line(group="Available *all*") == r"Signed up: **Available \*all\***"
    placed = {"group": "Confirmed", "placed_by_manager": True}
    assert second_line(**placed) == "Put in **Confirmed** by a roster manager"
    assert second_line() == "Signed up, in no group"


@pytest.mark.parametrize(
    "seasons, names",
    [
        ([], "none recorded"),
        (["2026-12"], "Dec 2026"),
        (["2026-12", "2026-11", "2026-10"], "Oct, Nov and Dec 2026"),
        (["2027-01", "2026-12"], "Dec 2026 and Jan 2027"),
        (["2027-01", "2026-12", "2026-11"], "Nov, Dec 2026 and Jan 2027"),
    ],
)
def test_the_seasons_a_score_rests_on_are_named(seasons, names):
    assert views.season_names(seasons) == names


def test_why_options_cover_every_shown_player():
    from clashhero.repos import roster_scoring as S

    shown = _scored([S.Candidate(f"#P{i:02d}", f"Player {i}", 16, 300) for i in range(50)])
    chunks = views.why_options(shown)
    assert [len(c) for c in chunks] == [25, 25]
    option = chunks[0][11]
    assert option.label == f"12. {shown[11].candidate.name}"
    assert option.value == shown[11].candidate.tag
    assert option.description == f"{shown[11].candidate.tag} · score {shown[11].score:.0f}"
    long = _scored([S.Candidate("#L", "x" * 120, 16, 300)])
    assert len(views.why_options(long)[0][0].label) <= 100
    ranks = {s.candidate.tag: 40 + i for i, s in enumerate(shown[:2])}
    assert views.why_options(shown[:2], ranks)[0][0].label.startswith("40. ")


def test_why_menu_titles_name_their_players():
    from clashhero.repos import roster_scoring as S

    shown = _scored([S.Candidate(f"#P{i:02d}", f"Player {i}", 16, 300) for i in range(26)])
    names = [s.candidate.name for s in shown]
    assert views.why_placeholders(shown[:3]) == ["Why? Pick a player"]
    # Two menus: no numbers (the options carry score ranks, which don't run 1-25 in table order).
    assert views.why_placeholders(shown) == [f"Why? {names[0]} … {names[24]}", f"Why? {names[25]}"]
    long = _scored([S.Candidate(f"#L{i:02d}", f"{i:02d}" + "x" * 140, 16, 300) for i in range(26)])
    assert all(len(p) <= 150 for p in views.why_placeholders(long))
    assert views.why_placeholders([]) == []


TYPED = "**Boom** [gems](https://x.y) [more](https://x.y)"
AS_TYPED = r"\*\*Boom\*\* [gems]\(https://x.y) [more]\(https://x.y)"


def _roster_titles():
    """The title of everything that is headed with a name, for one with signs of formatting in it."""
    from clashhero.repos.roster_weights import preset_setting

    setting = preset_setting("cwl_first")
    player = dataclasses.replace(_breakdown_subject().candidate, name=TYPED)
    why = dataclasses.replace(_breakdown_subject(), candidate=player)
    return {
        "post": render(roster(name=TYPED), [], []),
        "log": views.change_embed(roster(name=TYPED), "joined", ["Alice"], "<@7>"),
        "suggestion": suggested([], ([], []), name=TYPED)[0],
        "why": views.breakdown_embed(why, rank=3, setting=setting, elsewhere=[], seasons=[], color=None),
    }


@pytest.mark.parametrize(
    ("where", "title"),
    [
        ("post", AS_TYPED),
        ("log", AS_TYPED),
        ("suggestion", f"Suggested lineup · {AS_TYPED}"),
        ("why", f"Why #3 · {AS_TYPED}"),
    ],
)
def test_a_title_shows_the_name_as_it_was_typed(where, title):
    """It was bold, and had links that hide where they lead."""
    assert _roster_titles()[where].title == title


def test_a_name_in_a_text_hides_no_link_either():
    assert views.md_name(TYPED) == AS_TYPED


def test_members_csv_is_safe_in_spreadsheets():
    import csv
    import io

    rows = [
        {
            "player_tag": "#A",
            "name": name,
            "town_hall": 15,
            "heroes_total": None,
            "trophies": None,
            "group_name": group,
            "user_id": 5,
            "signed_up_at": "2026-11-30 10:00:00",
        }
        for name, group in (
            ('=HYPERLINK("x")', "+Subs"),
            ("-1", "@here"),
            ("\tTab", "\rCR"),
            ("Normal", None),
        )
    ]
    out = list(csv.reader(io.StringIO(repo.members_csv(rows, {5: "@me"}).decode("utf-8-sig"))))
    assert [r[1] for r in out[1:]] == ['\'=HYPERLINK("x")', "'-1", "'\tTab", "Normal"]
    assert [r[5] for r in out[1:]] == ["'+Subs", "'@here", "'\rCR", ""]
    assert out[1][2] == "15" and out[1][3:5] == ["", ""]
    assert out[1][6:8] == ["5", "'@me"]


def test_signup_result_fits_an_embed():
    names = [f"Player_{i:03}_" + "x" * 10 for i in range(200)]
    res = views.SignupResult(
        added=[(n, "G") for n in names],
        moved=[(n, f"G{i % 30}") for i, n in enumerate(names)],
        unchanged=[(n, "G") for n in names],
    )
    e = res.embed("CWL")
    assert len(e.description) <= 4096 and len(e) <= 6000
