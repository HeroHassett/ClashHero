"""The roster post (layout, Discord limits, step-by-step degrading), its buttons, the suggestion
table and the CSV export: pure rendering, no database."""

from datetime import UTC, datetime

import discord
import pytest

from clashhero.cogs import _roster_views as views
from clashhero.repos import rosters as repo
from clashhero.services.emojis import EMOJIS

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
    "THE POWERHOUSE",
    "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ",
    "タコス厶厶厶厶厶厶厶厶厶厶厶厶",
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
        "clan_tag": "#2LQYLVQ82",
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
                "player_tag": f"#9PQ8GCC{i:03}",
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
        "PineappleSxpres",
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


def shown_and_hidden(e: discord.Embed, ms) -> tuple[int, int]:
    import re

    text = body(e)
    shown = sum(f"`{m['player_tag']}`" in text for m in ms)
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
    "65 CJK names": (roster(), CWL_GROUPS, members(65, CWL_GROUPS, names=["厶" * 15, "タコス" * 5])),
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
    if len(ms) <= 65 and name != "65 worst case":
        assert hidden == 0  # realistic rosters always show everyone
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
    assert e.author.name == "PineappleSxpres (#2LQYLVQ82)" and e.author.icon_url == "https://b/x.png"
    assert e.title == "CWL December" and e.url and "2LQYLVQ82" in e.url
    info, *sections = e.description.split("\n\n")
    lines = info.split("\n")
    assert lines[0] == (
        "<:cwl_champion_i:1234567890123456789> **Champion League I** · `4/65` signed up"
        " · Role <@&987654321098765432>"
    )
    assert lines[1] == (
        "Min <:th14:1314567890123456789>**14** · <:ui_heroes:1234567890123456789> **300+** hero levels"
        " · Max **2** per player"
    )
    assert (
        lines[2]
        == "<:ui_stopwatch:1234567890123456789> Starts <t:1796198400:f> · signups close <t:1796155200:R>"
    )
    assert lines[3] == "🔔 Auto-ping unregistered members 2h before signups close"
    assert lines[4] == f"-# Updated <t:{int(NOW.timestamp())}:R>"
    arrow = "<:ui_arrow_down:1234567890123456789>"
    assert sections[0].split("\n") == [
        "**Confirmed** · 2",
        "`1` <:th19:1319567890123456789> <:res_trophy:1234567890123456789>`   —` "
        "<:ui_heroes:1234567890123456789>`480` `#9PQ8GCC000` Alpha <@123456789012345678>",
        "`2` <:th17:1317567890123456789> <:res_trophy:1234567890123456789>`5159` "
        "<:ui_heroes:1234567890123456789>`478` `#9PQ8GCC002` Gamma <@123456789012345680>",
    ]
    assert sections[1].split("\n")[0] == f"**Substitutes** · 2 · {arrow} 1 left clan · 1 not in clan"
    assert sections[1].split("\n")[1].startswith("`1` ")  # numbering restarts per group
    assert f"`#9PQ8GCC001` Beta {arrow} left clan <@" in sections[1]
    assert "`#9PQ8GCC003` Delta *not in clan* <@" in sections[1]
    assert e.footer.text == "Roster #12345 · sorted by Town Hall + heroes"


def test_empty_groups_share_one_line():
    ms = members(3, CWL_GROUPS[2:3], names=["Alpha", "Beta", "Gamma"])
    e = render(roster(), CWL_GROUPS, ms)
    blocks = e.description.split("\n\n")
    assert blocks[1].split("\n")[0] == "**Available all 7 days** · 3"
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
    assert all(f"`#NP{i}" in body(e) for i in range(3))


def test_roster_post_names_are_safe_and_last():
    w = views._Widths(num=2, th=4, trophies=4, heroes=3, tag=11)
    row = {
        "player_tag": "#9PQ8GCCUP",
        "town_hall": 19,
        "heroes_total": 400,
        "trophies": 5233,
        "user_id": None,
    }
    plain = views.Detail(mentions=False, heroes=False, th_icon=False, game_trophy=False)
    assert (
        views.member_row(1, {**row, "name": "Ｈ Ｉ Ｍ"}, w, plain)
        == "` 1` `TH19` 🏆`5233` `#9PQ8GCCUP ` H I M"
    )
    assert views.member_row(1, {**row, "name": "`a`b"}, w, plain).endswith("'a'b")
    assert views.member_row(1, {**row, "name": "‮evil"}, w, plain).endswith(" evil")
    assert views.member_row(1, {**row, "name": "*x*_y_"}, w, plain).endswith(r"\*x\*\_y\_")
    assert views.member_row(1, {**row, "name": None}, w, plain).endswith(" —")
    long = views.member_row(1, {**row, "name": "厶" * 15}, w, plain)
    assert long.endswith("厶" * 9 + "…")  # clipped by width (20 columns), never mid-character


def test_roster_post_degrades_one_step_at_a_time(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    m = members(1, [])[0] | {"trophies": 5000}
    w = views._Widths(num=1, th=4, trophies=4, heroes=3, tag=11)
    rows = [views.member_row(1, m, w, d) for d in views.DETAIL_LEVELS]
    assert "<@" in rows[0] and "<@" not in rows[1]  # 1. mentions
    assert "ui_heroes" in rows[1] and "ui_heroes" not in rows[2]  # 2. hero levels
    assert "<:th19:" in rows[2] and "`TH19`" in rows[3]  # 3. Town Hall icon -> chip
    assert "res_trophy" in rows[3] and "🏆`5000`" in rows[4]  # 4. small standard trophy
    assert all(len(a) > len(b) for a, b in zip(rows, rows[1:], strict=False))

    def level(n):
        e = render(roster(), CWL_GROUPS, members(n, CWL_GROUPS))
        rows = "\n".join(x for x in body(e).split("\n") if x.startswith("`"))
        return ("<@1" in rows, "ui_heroes" in rows, "<:th1" in rows)

    assert level(10) == (True, True, True)
    assert level(65) == (False, False, False)


def test_roster_post_truncates_with_more_only_as_a_last_resort(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", dict(GAME_ICONS))
    r, groups, ms = SCENARIOS["65 worst case"]
    e = render(r, groups, ms)
    assert_within_limits(e)
    shown, hidden = shown_and_hidden(e, ms)
    assert hidden > 0 and shown + hidden == 65
    assert "-# … " in body(e)


def test_roster_post_info_states():
    passed = roster(
        end_time="2026-11-29T00:00:00+00:00", role_id=None, max_accounts_per_user=None, min_heroes=None
    )
    e = render(passed, [], [])
    assert "signups closed <t:" in e.description
    assert "Role" not in e.description and "per player" not in e.description
    closed = render(roster(closed=1), [], [])
    assert "🔒 **Closed**: the lineup is locked" in closed.description and "🔔" not in closed.description
    deleted = render(roster(), [], [], deleted_at=NOW)
    assert "🗑️ **Deleted**" in deleted.description
    war = render(roster(category="war"), [], [])
    assert war.description.startswith("⚔️ War · `0/65` signed up")
    no_league = views.render_roster_embed(roster(), [], [], None, discord.Color.blue(), now=NOW)
    assert no_league.description.startswith("🏆 CWL") and no_league.author.name == "#2LQYLVQ82"
    assert "Updated" not in no_league.description
    assert "Nobody has signed up yet." in no_league.description
    assert (
        views.render_roster_embed(roster(color=0xFF8800), [], [], None, discord.Color.blue()).color.value
        == 0xFF8800
    )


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
    signup, optout, refresh = (b.item for b in view.children)
    assert [b.custom_id for b in view.children] == ["roster:signup:7", "roster:optout:7", "roster:refresh:7"]
    assert signup.disabled and optout.disabled and not refresh.disabled
    assert str(signup.emoji) == "➕" and str(refresh.emoji) == "🔄"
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


def test_suggestion_table_puts_the_name_last():
    from clashhero.repos import roster_scoring as S

    now = datetime(2026, 11, 7, tzinfo=UTC)
    cands = [
        S.Candidate("#P1", "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ", 17, 400, now.isoformat()),
        S.Candidate("#P2", "厶" * 15, None, None, None),
    ]
    ranked = S.score_candidates(cands, {}, now)
    lines = views.suggestion_table_lines(ranked, 1, 1)
    assert lines[0].split()[-1] == "Player"
    rows = [x for x in lines if x.split()[0].isdigit()]
    assert any(r.endswith(" H I M A W A R…") for r in rows)  # fullwidth folded, clipped to 14 columns
    assert any(r.endswith("厶" * 6 + "…") for r in rows)  # clipped by width
    assert "?" not in "\n".join(lines) and " - " not in "\n".join(lines)
    excluded = [(S.Candidate("#LOW", "*Low*_1", 12), "needs TH14+ (is TH12)")]
    e = views.render_suggestion_embeds(
        {"name": "CWL", "clan_tag": "#C"}, ranked, excluded, size=1, substitutes=1, seasons=[], color=None
    )
    assert e[0].fields[-1].value == r"\*Low\*\_1 `#LOW`: needs TH14+ (is TH12)"


def test_members_csv_is_safe_in_spreadsheets():
    import csv
    import io

    rows = [
        {
            "player_tag": "#A",
            "name": name,
            "town_hall": 15,
            "heroes_total": None,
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
    out = list(csv.reader(io.StringIO(repo.members_csv(rows))))
    assert [r[1] for r in out[1:]] == ['\'=HYPERLINK("x")', "'-1", "'\tTab", "Normal"]
    assert [r[4] for r in out[1:]] == ["'+Subs", "'@here", "'\rCR", ""]
    assert out[1][2] == "15" and out[1][3] == ""
    assert repo.csv_cell(-5) == -5 and repo.csv_cell(None) == ""


def test_signup_result_fits_an_embed():
    names = [f"Player_{i:03}_" + "x" * 10 for i in range(200)]
    res = views.SignupResult(
        added=names,
        moved=[(n, f"G{i % 30}") for i, n in enumerate(names)],
        unchanged=[(n, "G") for n in names],
    )
    e = res.embed()
    assert len(e.description) <= 4096 and len(e) <= 6000
