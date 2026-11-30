"""The /player Profile and Clan History pages, as text."""

import csv
import io
from types import SimpleNamespace as NS

import coc

from clashhero.cogs._info_embeds import (
    builder_base_line,
    history_blocks,
    profile_text,
    safe_cell,
    season_donations,
    season_name,
    to_csv,
)
from clashhero.cogs.info import league_thumbnail
from clashhero.utils.fmt import clan_link


def test_season_donations_take_the_larger_count():
    api = NS(donations=500, received=40)
    assert season_donations((120, 90), api) == (500, 90)  # API ahead (before tracking), tracked ahead
    assert season_donations(None, api) == (500, 40)  # untracked: the API's season count
    assert season_donations((7, 3), NS()) == (7, 3)


def test_profile_season_lines_have_coloured_arrows(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    p = NS(name="Al", tag="#2PP", town_hall=18, donations=900, received=12, _raw_data={})
    lines = profile_text(p, season=(100, 300)).splitlines()
    assert "🏰 **Donated** ▲ 900" in lines and "🏰 **Received** ▼ 300" in lines
    monkeypatch.setattr(EMOJIS, "_by_name", {"ui_arrow_up_blue": "<:b:1>", "ui_arrow_down": "<:r:2>"})
    lines = profile_text(p, season=(100, 300)).splitlines()
    assert "🏰 **Donated** <:b:1> 900" in lines and "🏰 **Received** <:r:2> 300" in lines


async def test_profile_survives_missing_fields():
    # A brand-new account: the API leaves out trophies, best trophies, war stars, the clan...
    client = coc.Client(raw_attribute=True)
    p = coc.Player(data={"tag": "#2PP", "name": "new", "townHallLevel": 1}, client=client)
    lines = profile_text(p).splitlines()
    assert lines[0] == "TH **1** XP **—** 🏆 **—** ⭐ **—**"
    assert "🏆 **Best Trophies** —" in lines and "⚔️ **War** —" in lines
    assert "🏰 **Clan** Not in a clan" in lines
    assert not any("None" in line or "?" in line for line in lines)


def test_profile_joins_heroes_and_loot_with_separators():
    raw = {
        "heroes": [
            {"name": "Barbarian King", "level": 95, "village": "home"},
            {"name": "Archer Queen", "level": 96, "village": "home"},
            {"name": "Battle Machine", "level": 35, "village": "builderBase"},
        ],
        "achievements": [{"name": "Gold Grab", "value": 10}, {"name": "Elixir Escapade", "value": 20}],
    }
    lines = profile_text(NS(name="Al", tag="#2PP", town_hall=16, _raw_data=raw)).splitlines()
    assert "Barbarian King **95** · Archer Queen **96**" in lines
    assert "**Loot** Gold 10 · Elixir 20" in lines


def test_builder_base_line():
    p = NS(builder_hall=10, builder_base_trophies=4100, best_builder_base_trophies=4300)
    assert builder_base_line(p) == "🏆 **Builder Base** BH10 · 4,100 (best 4,300)"
    assert builder_base_line(
        NS(builder_hall=10, builder_base_trophies=4300, best_builder_base_trophies=4300)
    ) == ("🏆 **Builder Base** BH10 · 4,300")
    assert builder_base_line(NS(builder_hall=0)) is None  # Builder Base not unlocked yet
    text = profile_text(NS(name="Al", tag="#2PP", town_hall=16, _raw_data={}, **vars(p)))
    lines = text.splitlines()
    assert lines.index("🏆 **Builder Base** BH10 · 4,100 (best 4,300)") > lines.index("**Other Stats**")


def test_profile_clan_without_role_and_escaped_name():
    p = NS(name="Al", tag="#2PP", town_hall=16, _raw_data={}, clan=NS(name="Best_Clan", tag="#2QQ"))
    assert f"🏰 **Clan** [Best\\_Clan]({clan_link('#2QQ')})" in profile_text(p).splitlines()


def test_league_thumbnail_is_the_small_icon():
    raw = {"leagueTier": {"iconUrls": {"small": "https://s", "large": "https://l"}}}
    assert league_thumbnail(NS(_raw_data=raw)) == "https://s"
    legacy = NS(_raw_data=None, league=NS(icon=NS(small="https://s72", url="https://m288")))
    assert league_thumbnail(legacy) == "https://s72"
    assert league_thumbnail(NS(_raw_data={})) is None


def test_season_name():
    assert season_name("2026-11-02") == "Nov 2 – Nov 30, 2026"
    assert season_name("2026-10-05") == "Oct 5 – Nov 2, 2026"  # also ends in November


def test_history_blocks():
    events = [
        {
            "kind": "leave",
            "clan_tag": "#C1",
            "clan_name": "Al_pha",
            "occurred_at": "2026-11-20T00:00:00+00:00",
        },
        {
            "kind": "join",
            "clan_tag": "#C1",
            "clan_name": "Al_pha",
            "occurred_at": "2026-11-03T00:00:00+00:00",
        },
    ]
    seasons = [
        {"season_id": "2026-11-02", "clan_tag": "#C1", "clan_name": "Al_pha"},
        {"season_id": "2026-11-02", "clan_tag": "#C2", "clan_name": None},
        {"season_id": "2026-10-05", "clan_tag": "#C2", "clan_name": None},
    ]
    blocks = history_blocks(("Now_Clan", "#C3", "coLeader"), events, seasons)
    assert blocks[0][1] == f"🏰 **Now** [Now\\_Clan]({clan_link('#C3')}) (Co-Leader)"
    assert blocks[1][1].startswith(f"▼ Left **[Al\\_pha]({clan_link('#C1')})** <t:")
    assert blocks[1][2].startswith("▲ Joined ")
    assert blocks[2][1:] == [
        f"**Nov 2 – Nov 30, 2026** [Al\\_pha]({clan_link('#C1')}) · [#C2]({clan_link('#C2')})",
        f"**Oct 5 – Nov 2, 2026** [#C2]({clan_link('#C2')})",
    ]
    empty = history_blocks(None, [], [])
    assert empty[0][1:] == [
        "🏰 **Now** Not in a clan",
        "ClashHero hasn't seen this player in a tracked clan yet.",
    ]


def test_csv_cells_cannot_run_as_formulas():
    assert safe_cell("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    for start in ("+", "-", "@", "\t", "\r"):
        assert safe_cell(f"{start}x") == f"'{start}x"
    assert safe_cell(-5) == -5 and safe_cell(None) == "" and safe_cell("Al") == "Al"
    data = to_csv(["name", "trophies"], [["=cmd|' /C calc'!A0", -3], ["@Al", None]]).decode("utf-8-sig")
    assert list(csv.reader(io.StringIO(data))) == [
        ["name", "trophies"],
        ["'=cmd|' /C calc'!A0", "-3"],
        ["'@Al", ""],
    ]
