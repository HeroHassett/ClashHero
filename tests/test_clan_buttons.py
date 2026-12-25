"""The buttons and menus under the pages about a clan: what a click shows, and who sees it. These tests send
discord.py the events Discord sends, as test_which_clan.py does."""

import re
import sys
from datetime import UTC, datetime

import pytest
from test_help import bot  # noqa: F401
from test_which_clan import (  # noqa: F401
    ALPHA,
    BETA,
    CLICK,
    MANAGER,
    MEMBER,
    SERVER,
    Closed,
    Game,
    clan,
    server,
    text,
)

from clashhero.cogs import _clan_views as V
from clashhero.services import cards
from clashhero.services.emojis import EMOJIS
from clashhero.utils.resolve import NO_CLANS
from clashhero.utils.seasons import game_season, previous_game_season, season_label

REFRESH = "🔄"
PAGES = [
    "clan info",
    "clan members",
    "clan compo",
    "clan donations",
    "clan lastseen",
    "clan activity",
    "boosts",
    "legends clan",
]
OF_ANY_CLAN = {"clan info", "clan members", "clan compo", "boosts"}  # their commands take any clan's tag
VIEWS = ["Town Hall", "Trophies", "Role", "Heroes", "War preference", "Join date"]


@pytest.fixture(autouse=True)
def drawn(monkeypatch) -> list[cards.ActivityCard]:
    """The pictures of /clan activity."""
    pictures = []
    monkeypatch.setattr(cards, "render_activity", lambda card: pictures.append(card) or b"png")
    return pictures


def items(message) -> list[dict]:
    return [item for row in message.data["components"] for item in row["components"]]


def names(message) -> list:
    """Its buttons, and the options of each menu."""
    return [
        [option["label"] for option in item["options"]]
        if "options" in item
        else item.get("label") or item["emoji"]["name"]
        for item in items(message)
    ]


def ticked(message) -> list[str]:
    return [o["label"] for item in items(message) for o in item.get("options", ()) if o.get("default")]


async def press(server, message, name, user=MANAGER):  # noqa: F811
    """Somebody presses the button, or picks the option in a menu, that has this name."""
    for item in items(message):
        click = {"component_type": item["type"], "custom_id": item["custom_id"]}
        if name in (item.get("label"), (item.get("emoji") or {}).get("name")):
            return await server.event(CLICK, click, user, message)
        for option in item.get("options", ()):
            if option["label"] == name:
                return await server.event(CLICK, {**click, "values": [option["value"]]}, user, message)
    raise AssertionError(f"no {name} in {names(message)}")


def title(message) -> str:
    return message.data["embeds"][0]["title"]


def footer(message) -> str:
    return message.data["embeds"][-1]["footer"]["text"]


def read_at(message) -> float:
    """When the page says it was read."""
    if embeds := message.data["embeds"]:
        return datetime.fromisoformat(embeds[-1]["timestamp"]).timestamp()
    [seconds] = re.findall(r" · Updated <t:(\d+):R>$", message.data["content"])
    return int(seconds)


# ------------------------------------------------------------------ 🔄


@pytest.mark.parametrize("command", [*PAGES, "legends leaderboard"])
async def test_a_page_says_when_it_was_read_and_reads_itself_again(server, command):  # noqa: F811
    [page] = await server.use(command, *([] if command == "legends leaderboard" else [clan(ALPHA)]))
    before, first = page.data, read_at(page)
    assert abs(datetime.now(UTC).timestamp() - first) < 60
    assert await press(server, page, REFRESH) == []  # the message itself has changed
    assert page.data is not before and read_at(page) >= first
    assert [e["title"] for e in page.data["embeds"]] == [e["title"] for e in before["embeds"]]
    assert page.data["components"] == before["components"]


async def test_a_refresh_shows_what_has_changed(server):  # noqa: F811
    db = server.bot.db
    pages = {}
    for command in ("clan members", "clan lastseen", "clan compo"):
        [pages[command]] = await server.use(command, clan(ALPHA))
    await db.execute("UPDATE players SET name = 'Zoe', town_hall = 12 WHERE player_tag = '#2PP0'")
    for page in pages.values():
        await press(server, page, REFRESH)
    assert "Zoe" in text(pages["clan members"]) and "Zoe" in text(pages["clan lastseen"])
    assert footer(pages["clan compo"]) == "2 members · average TH 14.50"


async def test_somebody_else_gets_a_copy_of_their_own(server):  # noqa: F811
    [page] = await server.use("clan members", clan(ALPHA))
    before = page.data
    [copy] = await press(server, page, "Role", user=MEMBER)
    assert copy.private and title(copy).endswith("Members (2) · Role") and page.data is before
    assert await press(server, copy, "Trophies", user=MEMBER) == []
    assert title(copy).endswith("Members (2) · Trophies")


@pytest.mark.parametrize("command", ["clan info", "boosts"])
async def test_a_refresh_during_maintenance_leaves_the_page_as_it_is(server, command):  # noqa: F811
    [page] = await server.use(command, clan(ALPHA))
    before, server.bot.coc = page.data, Closed()
    [error] = await press(server, page, REFRESH)
    assert error.private and "down for maintenance" in text(error) and page.data is before


class Boosted(Game):
    """The game, where everybody has this many super troops."""

    def __init__(self, troops):
        super().__init__()
        self.troops = [
            {"name": f"Super Troop {i:02d}", "level": 1, "superTroopIsActive": True} for i in range(troops)
        ]

    async def get_player(self, tag):
        player = await super().get_player(tag)
        player._raw_data = {"troops": self.troops}
        return player


async def test_the_boosts_of_many_troops_are_all_read_again(server):  # noqa: F811
    """They take more than one embed."""
    server.bot.coc = Boosted(26)
    [page] = await server.use("boosts", clan(ALPHA))
    assert [len(e["fields"]) for e in page.data["embeds"]] == [25, 1]
    await press(server, page, REFRESH)
    assert [len(e["fields"]) for e in page.data["embeds"]] == [25, 1]
    server.bot.coc = Boosted(24)
    await press(server, page, REFRESH)
    assert [len(e["fields"]) for e in page.data["embeds"]] == [24] and read_at(page)


# ------------------------------------------------------------------ /clan members


async def test_a_menu_turns_the_members_into_another_view(server):  # noqa: F811
    [page] = await server.use("clan members", clan(ALPHA))
    assert names(page) == [REFRESH, VIEWS, ["Alpha", "Beta"]] and ticked(page) == ["Town Hall", "Alpha"]
    for view in VIEWS:
        assert await press(server, page, view) == []
        assert title(page).endswith(f"Members (2) · {view}") and ticked(page) == [view, "Alpha"]
    await press(server, page, REFRESH)
    assert title(page).endswith("· Join date")


async def test_a_view_has_the_same_icon_in_the_menu_and_in_the_title(server, monkeypatch):  # noqa: F811
    icons = ["ui_castle", "res_trophy", "ui_castle", "ui_heroes", "ui_sword", "ui_stopwatch"]
    monkeypatch.setattr(EMOJIS, "_by_name", {name: f"<:{name}:{10**17}>" for name in icons})
    [page] = await server.use("clan members", clan(ALPHA))
    _, menu, _ = items(page)
    assert [option["emoji"]["name"] for option in menu["options"]] == icons
    for view, icon in zip(VIEWS, icons, strict=True):
        await press(server, page, view)
        assert title(page) == f"{EMOJIS.get(icon)} Members (2) · {view}"


# ------------------------------------------------------------------ another clan


@pytest.mark.parametrize("command", PAGES)
async def test_a_menu_shows_the_same_page_for_another_clan(server, drawn, command):  # noqa: F811
    [page] = await server.use(command, clan(ALPHA))
    assert "Alpha" in ticked(page)
    await press(server, page, "Beta")
    assert "Beta" in ticked(page) and "Alpha" not in ticked(page)
    assert drawn[-1].title == "Beta" if drawn else "2QQ" in str(page.data["embeds"])


async def test_the_view_and_the_season_stay_with_another_clan(server):  # noqa: F811
    view, season = ({"name": n, "type": 3, "value": v} for n, v in (("view", "role"), ("season", "previous")))
    [page] = await server.use("clan members", clan(ALPHA), view)
    await press(server, page, "Beta")
    assert ticked(page) == ["Role", "Beta"]
    [page] = await server.use("clan donations", clan(ALPHA), season)
    await press(server, page, "Beta")
    assert footer(page) == f"Season · {season_label(previous_game_season())}"


async def test_a_server_with_one_clan_has_no_menu_for_it(server):  # noqa: F811
    await server.bot.db.remove_guild_clan(SERVER, BETA)
    for command in PAGES:
        [page] = await server.use(command)
        assert ["Alpha"] not in names(page) and "Alpha" not in ticked(page), command


async def test_a_clan_from_elsewhere_has_the_servers_clans_below_it(server):  # noqa: F811
    [page] = await server.use("clan info", clan("#2LL"))
    assert names(page) == [REFRESH, ["Alpha", "Beta"]] and ticked(page) == []


async def test_a_clan_whose_name_shows_nothing_is_its_tag_in_the_menu(server):  # noqa: F811
    await server.bot.db.execute("UPDATE clans SET name = '\u200b' WHERE clan_tag = ?", (BETA,))
    [page] = await server.use("clan info", clan(ALPHA))
    assert names(page) == [REFRESH, ["Alpha", BETA]]


@pytest.mark.parametrize("command", PAGES)
async def test_a_clan_that_was_removed_from_the_server(server, command):  # noqa: F811
    """A click is answered as the command would be."""
    [page] = await server.use(command, clan(ALPHA))
    before = page.data
    await server.bot.db.remove_guild_clan(SERVER, ALPHA)
    answers = await press(server, page, REFRESH)
    if command in OF_ANY_CLAN:
        assert answers == [] and names(page)[-1] == ["Beta"]
    else:
        [error] = answers
        assert error.private and page.data is before
        assert text(error) == "❌ `#2PP` isn't linked to this server. Use `/setup clan`."


# ------------------------------------------------------------------ /clan donations


async def donated(server, season, *rows) -> None:  # noqa: F811
    """(player, donations) of the first clan in that season."""
    await server.bot.db.executemany(
        "INSERT INTO season_stats (season_id, clan_tag, player_tag, donations) VALUES (?, ?, ?, ?)",
        [(season.id, ALPHA, player, count) for player, count in rows],
    )


async def test_the_donations_of_last_season_and_back(server):  # noqa: F811
    this, last = game_season(), previous_game_season()
    await donated(server, this, ("#2PP0", 5))
    await donated(server, last, ("#2PP0", 777))
    [page] = await server.use("clan donations", clan(ALPHA))
    assert names(page)[:2] == [REFRESH, "Last season"] and "777" not in text(page)
    await press(server, page, "Last season")
    assert names(page)[:2] == [REFRESH, "This season"] and "777" in text(page)
    assert footer(page) == f"Season · {season_label(last)}"
    await press(server, page, REFRESH)
    assert "777" in text(page)
    await press(server, page, "This season")
    assert "777" not in text(page) and footer(page) == f"Season · {season_label(this)}"
    assert names(page)[:2] == [REFRESH, "Last season"]


async def test_last_seasons_donations_are_of_the_one_that_is_over_at_the_click(server, monkeypatch):  # noqa: F811
    """The page is from the season's last evening. On the morning after it had the season before."""
    season = game_season()
    await donated(server, season, ("#2PP0", 777))
    [page] = await server.use("clan donations", clan(ALPHA))
    monkeypatch.setattr("clashhero.utils.seasons.utcnow", lambda: season.end)
    await press(server, page, "Last season")
    assert footer(page) == f"Season · {season_label(season)}" and "777" in text(page)
    assert names(page)[:2] == [REFRESH, "This season"]


async def test_a_page_of_the_running_season_stays_with_it(server):  # noqa: F811
    """A refresh after its end has its final numbers. Those of the new season would take them away from a
    channel that kept the message."""
    [page] = await server.use("clan donations", clan(ALPHA))
    assert items(page)[0]["custom_id"] == f"cl:p:donations:2PP:{game_season().id}"


# ------------------------------------------------------------------ /clan activity


async def test_the_activity_of_all_clans_and_of_one(server, drawn):  # noqa: F811
    [page] = await server.use("clan activity")
    assert names(page) == [REFRESH, ["All clans", "Alpha", "Beta"]] and ticked(page) == ["All clans"]
    assert [option.get("description") for option in items(page)[1]["options"]] == [None, ALPHA, BETA]
    await press(server, page, "Beta")
    await press(server, page, REFRESH)
    assert ticked(page) == ["Beta"]
    await press(server, page, "All clans")
    await press(server, page, REFRESH)
    assert ticked(page) == ["All clans"]
    assert [card.title for card in drawn] == ["2 clans", "Beta", "Beta", "2 clans", "2 clans"]
    for tag in (ALPHA, BETA):
        await server.bot.db.remove_guild_clan(SERVER, tag)
    [error] = await press(server, page, REFRESH)
    assert error.private and text(error) == f"❌ {NO_CLANS}"


async def test_a_new_picture_takes_the_place_of_the_old_one(server, monkeypatch):  # noqa: F811
    [page] = await server.use("clan activity", clan(ALPHA))

    def pictures():
        return [file["filename"] for file in page.data["attachments"]]

    await press(server, page, REFRESH)
    assert pictures() == ["clan-activity.png"] and page.data["content"] and not page.data["embeds"]
    draw = cards.render_activity
    monkeypatch.setattr(cards, "render_activity", None)  # it can't be drawn
    await press(server, page, REFRESH)
    assert pictures() == [] and page.data["content"] is None and title(page) == "Activity · Alpha"
    monkeypatch.setattr(cards, "render_activity", draw)
    await press(server, page, REFRESH)
    assert pictures() == ["clan-activity.png"] and page.data["content"] and not page.data["embeds"]


# ------------------------------------------------------------------ the legend pages


async def test_the_leaderboard_keeps_the_clans_that_were_typed(server, monkeypatch):  # noqa: F811
    asked = []

    async def legend_members(db, tags):
        asked.append(tags)
        return []

    monkeypatch.setattr("clashhero.repos.legends.legend_members", legend_members)
    [page] = await server.use("legends leaderboard", {"name": "clans", "type": 3, "value": "a1"})
    await press(server, page, REFRESH)
    [page] = await server.use("legends leaderboard")
    await server.bot.db.add_guild_clan(SERVER, "#2LL")
    await press(server, page, REFRESH)
    assert [set(tags) for tags in asked] == [{ALPHA}, {ALPHA}, {ALPHA, BETA}, {ALPHA, BETA, "#2LL"}]


async def test_a_past_season_stays_one(server):  # noqa: F811
    last = previous_game_season()
    picked = {"name": "season", "type": 3, "value": last.id}
    [page] = await server.use("legends clan", clan(ALPHA), picked)
    [family] = await server.use("legends leaderboard", picked)
    await press(server, page, "Beta")
    for message in (page, family):
        await press(server, message, REFRESH)
        assert title(message) == f"Season standings · {season_label(last)}"
    assert "2QQ" in str(page.data["embeds"])


@pytest.mark.parametrize("command", ["legends clan", "legends leaderboard"])
async def test_how_the_last_season_ended_and_back(server, command):  # noqa: F811
    [page] = await server.use(command, *([] if command == "legends leaderboard" else [clan(ALPHA)]))
    today = title(page)
    assert names(page)[:2] == [REFRESH, "Last season"]
    await press(server, page, "Last season")
    for _ in range(2):
        assert title(page) == f"Season standings · {season_label(previous_game_season())}"
        assert names(page)[:2] == [REFRESH, "This season"]
        await press(server, page, REFRESH)
    await press(server, page, "This season")
    assert title(page) == today and names(page)[:2] == [REFRESH, "Last season"]


async def test_last_season_is_the_one_that_is_over_at_the_click(server, monkeypatch):  # noqa: F811
    """The page is from the season's last evening, and pressed on the morning after."""
    [page] = await server.use("legends clan", clan(ALPHA))
    season = game_season()
    monkeypatch.setattr(sys.modules["clashhero.cogs.legends"], "_now", lambda: season.end)
    await press(server, page, "Last season")
    assert title(page) == f"Season standings · {season_label(season)}"


async def test_a_leaderboard_of_too_many_typed_clans_has_no_button(server):  # noqa: F811
    tags = [f"#2PPPPPP{a}{b}" for a in "2089" for b in "PYLQ"]
    for tag in tags:
        await server.bot.db.add_guild_clan(SERVER, tag)
    [page] = await server.use("legends leaderboard", {"name": "clans", "type": 3, "value": " ".join(tags)})
    assert not page.private and names(page) == []


# ------------------------------------------------------------------ the ids


def test_the_ids_are_no_longer_than_discord_takes():
    tag, date = "#" + "P" * 15, "2026-11-30"
    for page in V.PAGES:
        custom_id = V.clan_page_id(page, tag, date)
        assert re.fullmatch(V.CLAN_PAGE_TEMPLATE, custom_id) and len(custom_id) <= 100
    assert len(V.clan_page_id("leaderboard", " ".join(["#" + "P" * 9] * 6), date)) <= 100
    assert V.clan_page_id("leaderboard", " ".join(["#" + "P" * 9] * 8), date) is None


@pytest.mark.parametrize(
    ("custom_id", "value", "shows"),
    [
        ("cl:p:members:2PP:heroes", None, "Members (2) · Heroes"),
        ("cl:v:2PP", "role", "Members (2) · Role"),
        ("cl:c:lastseen:-", BETA, "Last seen"),
        ("cl:p:donations:2PP:2026-11-02", None, "Donations"),
        ("cl:p:boosts:2PP:-", None, "Super troop boosts"),
        ("cl:p:legends:2PP:now", None, "Legends today"),
    ],
)
async def test_messages_from_before_a_restart_keep_working(server, custom_id, value, shows):  # noqa: F811
    """This bot hasn't sent anything yet."""
    if value:
        options = [{"label": value, "value": value}]
        item = {"type": 3, "custom_id": custom_id, "options": options, "min_values": 1, "max_values": 1}
    else:
        item = {"type": 2, "style": 2, "custom_id": custom_id, "emoji": {"id": None, "name": REFRESH}}
    server.asking = MANAGER
    old = server.new({"components": [{"type": 1, "components": [item]}]}, private=False)
    assert await press(server, old, value or REFRESH) == []
    assert title(old).endswith(shows) and REFRESH in names(old)
