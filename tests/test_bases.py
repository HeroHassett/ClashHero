import sqlite3

import discord
import pytest

from clashhero.cogs.bases import base_list_line, render_base_card, usage_line
from clashhero.repos import bases as repo
from clashhero.utils.fmt import player_link


async def test_usage_counts_per_season(db):
    ring = await repo.add_base(db, 1, "Ring", 17, added_by=9, type="cwl")
    await repo.add_base(db, 1, "Box", 17, added_by=9)
    await repo.add_base(db, 1, "Old", 15, added_by=9)
    await repo.add_base(db, 2, "Ring", 17, added_by=9)  # other guild, same name is fine
    await repo.record_usage(db, ring, "2026-11", 1, "#P")
    await repo.record_usage(db, ring, "2026-11", 3, None)
    await repo.record_usage(db, ring, "2026-10", 1, None)
    rows = await repo.list_bases_with_usage(db, 1, "2026-11")
    assert [(r["name"], r["uses"]) for r in rows] == [("Box", 0), ("Ring", 2), ("Old", 0)]
    unused = await repo.list_bases_with_usage(db, 1, "2026-11", unused_only=True, town_hall=17)
    assert [r["name"] for r in unused] == ["Box"]
    assert [r["name"] for r in await repo.list_bases_with_usage(db, 1, "2026-11", type="cwl")] == ["Ring"]
    report = await repo.usage_report(db, 1, "2026-11")
    assert [r["war_round"] for r in report] == [1, 3]
    assert await repo.remove_usage(db, ring, "2026-11", 3)
    assert not await repo.remove_usage(db, ring, "2026-11", 3)
    assert [r["war_round"] for r in await repo.usage_report(db, 1, "2026-11")] == [1]


async def test_unique_name_case_insensitive_and_edit(db):
    bid = await repo.add_base(db, 1, "Ring", 17, added_by=9)
    with pytest.raises(sqlite3.IntegrityError):
        await repo.add_base(db, 1, "ring", 16, added_by=9)
    assert (await repo.get_base_by_name(db, 1, "RING"))["id"] == bid
    await repo.update_base(db, bid, notes="anti-root", town_hall=16)
    assert (await repo.get_base(db, bid))["town_hall"] == 16
    with pytest.raises(ValueError):
        await repo.update_base(db, bid, guild_id=5)
    await repo.delete_base(db, bid)
    assert await repo.get_base(db, bid) is None


async def test_voting_default_on(db):
    assert await repo.get_voting(db, 1)
    await repo.set_voting(db, 1, False)
    assert not await repo.get_voting(db, 1)


def test_filter_bases():
    rows = [
        {"name": "Ring", "town_hall": 17, "type": "cwl"},
        {"name": "Box", "town_hall": 16, "type": "war"},
        {"name": "Ringo", "town_hall": 15, "type": "war"},
    ]
    assert [r["name"] for r in repo.filter_bases(rows, "ring")] == ["Ring", "Ringo"]
    assert [r["name"] for r in repo.filter_bases(rows, "th16")] == ["Box"]
    assert len(repo.filter_bases(rows, "")) == 3


PACK = [f"Pack CWL | {n} | box" for n in range(1, 13)]


def test_base_names_sort_by_their_numbers():
    names = ["1 | box", "Box²", "Pack | 2 | box", "pack | 2 | ring", "Pack | 10 | box", "Ring"]
    assert sorted(reversed(names), key=repo.name_order) == names


def test_suggestions_come_in_the_order_of_their_numbers():
    rows = [{"name": n, "town_hall": 17, "type": "cwl"} for n in sorted(PACK)]
    assert [r["name"] for r in repo.filter_bases(rows, "")] == PACK


async def test_the_lists_come_in_the_order_of_their_numbers(db):
    for name in sorted(PACK):
        base_id = await repo.add_base(db, 1, name, 17, added_by=9)
        await repo.record_usage(db, base_id, "2026-11", 1, None)
    assert [r["name"] for r in await repo.list_bases_with_usage(db, 1, "2026-11")] == PACK
    assert [r["base_name"] for r in await repo.usage_report(db, 1, "2026-11")] == PACK


LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH16%3AWB%3AAAAA-b_c"


@pytest.mark.parametrize(
    "link",
    [
        LINK,
        "https://link.clashofclans.com/?action=OpenLayout&id=x",
        "https://link.clashofclans.com?id=x&action=OpenLayout",
    ],
)
def test_a_base_from_the_game_can_be_copied(link):
    assert repo.is_copy_link(link)


@pytest.mark.parametrize(
    "link",
    [
        None,
        "hello",
        "https://free-gems.example/login",
        LINK.replace("https", "http"),
        LINK.replace(".com/", ".com.evil.example/"),
        LINK.replace(".com/", ".com@evil.example/"),
        "https://evil.example/" + LINK,
        "https://link.clashofclans.com/en?action=CopyArmy&army=u10x0-2x3",
        LINK + ")[here](https://evil.example",  # would end the list's [Copy base](...) early
        LINK + " https://evil.example",
    ],
)
def test_nothing_but_a_base_from_the_game_can_be_copied(link):
    assert not repo.is_copy_link(link)


def test_base_list_and_usage_lines():
    row = {"name": "Ring_1", "type": "war", "uses": 2, "link": LINK}
    assert base_list_line(row) == rf"[Ring\_1]({LINK}) · ⚔️ War · used **2×**"
    assert base_list_line({**row, "uses": 1, "link": None, "type": "cwl"}) == r"Ring\_1"
    use = {
        "war_round": 3,
        "town_hall": 9,
        "player_name": "Ann",
        "player_tag": "#P",
        "used_at": "2026-11-02T10:00:00+00:00",
        "stars_conceded": 2,
        "war_ended": 1,
    }
    ann = f"[Ann]({player_link('#P')})"
    assert usage_line(use, "Box", 4) == f"` TH9` ★★☆ Box · {ann}"
    assert usage_line(use, "Box", linked=False) == "`TH9` ★★☆ Box · Ann"
    assert usage_line({**use, "stars_conceded": 0}, "Box") == f"`TH9` ☆☆☆ Box · {ann}"
    assert usage_line({**use, "stars_conceded": None}, "Box") == f"`TH9` Box · {ann} · not attacked"
    assert usage_line({**use, "stars_conceded": None, "war_ended": 0}, "Box") == f"`TH9` Box · {ann}"
    assert usage_line({**use, "stars_conceded": None, "player_tag": None}, "Box") == "`TH9` Box"


def test_a_base_card_leaves_out_who_added_it_once_they_deleted_their_data():
    base = {"town_hall": 16, "name": "Ring", "type": "war", "notes": None, "image_url": None, "added_by": 0}
    assert render_base_card(base, discord.Color.blue()).fields == []


def test_a_bases_notes_cant_hide_where_their_links_lead():
    notes = "**Anti root** [free](https://a.example) [gems](https://b.example) https://c.example"
    base = {"town_hall": 16, "name": "Ring", "type": "war", "notes": notes, "image_url": None, "added_by": 0}
    [field] = render_base_card(base, discord.Color.blue()).fields
    assert "](" not in field.value
    assert "**Anti root**" in field.value and field.value.endswith(" https://c.example")


def test_lines_and_card_use_town_hall_icons(monkeypatch):
    from clashhero.services.emojis import EMOJIS

    monkeypatch.setattr(EMOJIS, "_by_name", {"th16": "<:th16:1>", "ui_sword": "<:ui_sword:2>"})
    row = {"town_hall": 16, "name": "Ring", "type": "war", "uses": 0, "link": None}
    assert base_list_line(row) == "Ring · <:ui_sword:2> War"
    base = {**row, "notes": None, "image_url": None, "added_by": 9}
    card = render_base_card(base, discord.Color.blue())
    assert card.title == "Ring"
    assert card.description == "<:th16:1> **Town Hall 16** · <:ui_sword:2> War"
    assert [f.name for f in card.fields] == ["Added by"]
