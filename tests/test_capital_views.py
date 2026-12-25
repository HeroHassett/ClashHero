"""The buttons and menus under /capital raids, /capital contributions and /clangames. A press only has the
id to go by, like one on an old message after a restart."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_capital import interaction
from test_clan_games_month import add_points
from test_raid_weekend_page import LAST, LENGTH, LIVE, Game, entry, members, weekend
from test_war_buttons import click

from clashhero.cogs import _capital_views as V
from clashhero.cogs import _war_views
from clashhero.cogs.capital import SEASON_CHOICES, Capital
from clashhero.cogs.clangames import ClanGames
from clashhero.services.emojis import EMOJIS
from clashhero.utils.seasons import game_season, previous_game_season

MAIN, SECOND, FAR = "#2CC", "#2YY", "#2VV"
WEEK = timedelta(weeks=1)


@pytest.fixture
def clock(monkeypatch):
    """The time the pages read (``clock.now``): Saturday evening, in a Raid Weekend and Clan Games."""
    hand = NS(now=datetime(2026, 12, 26, 20, tzinfo=UTC))
    for module in ("utils.seasons", "cogs.capital", "cogs.clangames", "cogs._live_embeds"):
        monkeypatch.setattr(f"clashhero.{module}.utcnow", lambda: hand.now)
    return hand


async def follow(db, tag: str, name: str) -> None:
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    await db.add_guild_clan(1, tag)
    await db.execute("UPDATE guild_clans SET added_at = '2026-10-01 12:00:00'")


@pytest.fixture
async def clans(db):
    """The server's two clans, followed since October."""
    await follow(db, MAIN, "Main")
    await follow(db, SECOND, "Second")


class Page:
    """The page a command answered with, as it is after every press."""

    def __init__(self, db, game: Game | None = None) -> None:
        self.db, self.bot = db, NS(db=db, coc=game)
        self.cogs = {"Capital": Capital(self.bot), "ClanGames": ClanGames(self.bot)}
        self.bot.get_cog = self.cogs.get
        self.embed: discord.Embed | None = None
        self.view: discord.ui.View | None = None
        self.private: list[dict] = []  # copies for somebody else

    async def raids(self, weeks_back: int = 0, clan: str = MAIN) -> "Page":
        return await self._run(Capital.raids, "Capital", clan, weeks_back)

    async def contributions(self, season: str = "current", clan: str = MAIN) -> "Page":
        choice = next(c for c in SEASON_CHOICES if c.value == season)
        return await self._run(Capital.contributions, "Capital", clan, choice)

    async def games(self, month=None, cap=None, missing: bool = False, clan: str = MAIN) -> "Page":
        return await self._run(ClanGames.clangames, "ClanGames", clan, month, cap, missing)

    async def _run(self, command, cog: str, *options) -> "Page":
        inter, _ = interaction(self.db, guild_id=1)
        inter.client = self.bot
        await command.callback(self.cogs[cog], inter, *options)
        [sent] = [*inter.response.sent, *inter.followup.sent]
        self.embed, self.view = sent["embed"], sent["view"]
        return self

    def _items(self, kind: type) -> list:
        return [c.item for c in self.view.children if isinstance(c.item, kind)]

    @property
    def buttons(self) -> list[str]:
        return [b.label or str(b.emoji) for b in self._items(discord.ui.Button)]

    @property
    def menus(self) -> dict[str, list[str]]:
        """What the menus offer, the shown one marked."""
        return {
            menu.placeholder: [o.label + " (shown)" * o.default for o in menu.options]
            for menu in self._items(discord.ui.Select)
        }

    @property
    def weekends(self) -> list[str | None]:
        """What the menu of weekends says of each."""
        return [o.description for o in self._items(discord.ui.Select)[0].options]

    async def press(self, label: str, user: int = 1) -> None:
        [button] = [b for b in self._items(discord.ui.Button) if (b.label or str(b.emoji)) == label]
        await self.click(button, user)

    async def pick(self, menu: str, label: str, user: int = 1) -> None:
        [select] = [m for m in self._items(discord.ui.Select) if m.placeholder == menu]
        [value] = [o.value for o in select.options if o.label == label]
        await self.click(select, user, value)

    async def click(self, item, user: int, *values: str) -> None:
        """As discord.py does it: the item whose template fits the id is made anew from it."""
        fits = [(c, c.__discord_ui_compiled_template__.fullmatch(item.custom_id)) for c in V.CAPITAL_ITEMS]
        [(cls, match)] = [(c, m) for c, m in fits if m]
        inter, edited, sent, _ = click(user, runner=1)
        inter.client, inter.guild_id, inter.channel_id = self.bot, 1, None
        inter.data = {"values": list(values)}
        await (await cls.from_custom_id(inter, item, match)).callback(inter)
        self.private += sent
        for page in edited:
            self.embed, self.view = page["embed"], page["view"]


def errors_to(monkeypatch) -> list[str]:
    errors = []

    async def send_error(interaction, error):
        errors.append(str(error))

    monkeypatch.setattr(_war_views, "send_error", send_error)
    return errors


# ------------------------------------------------------------------ /capital raids


async def test_raids_offer_the_other_weekends_and_clans(db, clans, clock):
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    page = await Page(db).raids()
    assert page.buttons == ["🔄"]
    assert page.menus == {
        "Pick a weekend": ["Dec 25 – 28 (shown)", "Dec 18 – 21"],
        "Pick a clan": ["Main (shown)", "Second"],
    }
    assert page.weekends == ["Ongoing · 50,000 looted · 30 attacks", "50,000 looted · 30 attacks"]


async def test_a_picked_weekend_stays(db, clans, clock):
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    page = await Page(db).raids()
    await page.pick("Pick a weekend", "Dec 18 – 21")
    assert page.embed.title == "Raid Weekend · Dec 18 – 21"
    assert page.menus["Pick a weekend"] == ["Dec 25 – 28", "Dec 18 – 21 (shown)"]
    await page.press("🔄")
    assert page.embed.title == "Raid Weekend · Dec 18 – 21"


async def test_the_latest_weekend_moves_on_and_one_counted_back_stays(db, clans, clock):
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    latest, before = await Page(db).raids(), await Page(db).raids(1)
    clock.now += WEEK
    await weekend(db, LIVE + WEEK, state="ongoing")
    for page in (latest, before):
        await page.press("🔄")
    assert latest.embed.title == "Raid Weekend · Jan 1 – 4"
    assert before.embed.title == "Raid Weekend · Dec 18 – 21, 2026"


async def test_the_menu_doesnt_call_a_weekend_ongoing_after_its_end(db, clans, clock):
    """The game itself still does for some minutes, and so does what's stored."""
    clock.now = LIVE + LENGTH + timedelta(minutes=4)
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    page = await Page(db, Game(entry(LIVE, state="ongoing"))).raids()
    assert page.menus["Pick a weekend"][0] == "Dec 25 – 28 (shown)"
    assert page.weekends[0] == "77,777 looted · 40 attacks"


async def test_a_weekend_just_read_from_the_game_is_in_the_menu(db, clans, clock):
    await weekend(db, LAST)
    page = await Page(db, Game(entry(LIVE, state="ongoing"), entry(LAST))).raids()
    assert page.menus["Pick a weekend"] == ["Dec 25 – 28 (shown)", "Dec 18 – 21"]
    assert page.weekends[0] == "Ongoing · 77,777 looted · 40 attacks"


async def test_another_clan_is_shown_for_the_same_weekend(db, clans, clock):
    for clan in (MAIN, SECOND):
        await weekend(db, LAST, clan=clan)
        await weekend(db, LIVE, state="ongoing", clan=clan)
    page = await Page(db).raids()
    await page.pick("Pick a weekend", "Dec 18 – 21")
    await page.pick("Pick a clan", "Second")
    assert (page.embed.author.name, page.embed.title) == ("Second", "Raid Weekend · Dec 18 – 21")
    assert page.menus["Pick a clan"] == ["Main", "Second (shown)"]


async def test_a_clan_that_wasnt_in_the_picked_weekend_says_so(db, clans, clock):
    """Its own weekends are in the menu then."""
    await weekend(db, LAST)
    for clan in (MAIN, SECOND):
        await weekend(db, LIVE, state="ongoing", clan=clan)
    page = await Page(db, Game(entry(LIVE, state="ongoing"))).raids(1)
    await page.pick("Pick a clan", "Second")
    assert (page.embed.author.name, page.embed.title) == ("Second", "Raid Weekend")
    assert page.embed.description == "The game has no Raid Weekend of this clan from **Dec 18 – 21**."
    assert page.menus["Pick a weekend"] == ["Dec 25 – 28"]
    await page.pick("Pick a weekend", "Dec 25 – 28")
    assert page.embed.title == "Raid Weekend · Dec 25 – 28"


async def test_a_clan_that_isnt_in_the_picked_weekend_yet_reads_why(db, clans, clock):
    """While it's on, a leader can still start it."""
    await weekend(db, LAST)
    await weekend(db, LIVE, state="ongoing")
    await weekend(db, LAST, clan=SECOND)
    page = await Page(db, Game(entry(LAST))).raids(1)
    await page.pick("Pick a weekend", "Dec 25 – 28")
    await page.pick("Pick a clan", "Second")
    assert page.embed.title == "Raid Weekend · Dec 18 – 21"
    assert "The Raid Weekend **Dec 25 – 28** is on, but this clan isn't in it yet." in page.embed.description
    await weekend(db, LIVE, state="ongoing", clan=SECOND)
    await page.press("🔄")
    assert page.embed.title == "Raid Weekend · Dec 25 – 28"


async def test_a_picked_weekend_that_isnt_stored_is_read_from_the_game(db, clans, clock):
    await weekend(db, LAST)
    for clan in (MAIN, SECOND):
        await weekend(db, LIVE, state="ongoing", clan=clan)
    page = await Page(db, Game(entry(LIVE, state="ongoing"), entry(LAST))).raids(1)
    await page.pick("Pick a clan", "Second")
    assert page.embed.title == "Raid Weekend · Dec 18 – 21"
    assert "**77,777** Capital Gold looted" in page.embed.description
    assert page.menus["Pick a weekend"] == ["Dec 25 – 28", "Dec 18 – 21 (shown)"]


async def test_a_clan_that_isnt_followed_offers_the_way_back(db, clans, clock):
    page = await Page(db, Game(entry(LAST))).raids(clan=FAR)
    assert page.embed.author.name == "Far_Away"
    assert page.menus == {"Pick a clan": ["Main", "Second"]}


async def test_the_menu_holds_the_newest_weekends_and_the_shown_one(db, clans, clock):
    """Discord allows 25 options. The shown one may be from an old message."""
    for back in range(30):
        await weekend(db, LAST - back * WEEK)
    clock.now = LAST + LENGTH
    page = await Page(db).raids(9)
    assert len(page.menus["Pick a weekend"]) == 25 and "Oct 16 – 19 (shown)" in page.menus["Pick a weekend"]
    old = V.PageButton("refresh", V.Shown("raids", MAIN, "2026-06-05"))
    await page.click(old.item, 1)
    assert page.embed.title == "Raid Weekend · Jun 5 – 8"
    offered = page.menus["Pick a weekend"]
    assert len(offered) == 25
    assert (offered[0], offered[-2], offered[-1]) == ("Dec 18 – 21", "Jul 10 – 13", "Jun 5 – 8 (shown)")


# ------------------------------------------------------------------ /capital contributions


async def gold(db, clan: str, season: str, tag: str, amount: int) -> None:
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) VALUES (?, ?, ?, ?)",
        (season, tag, clan, amount),
    )


async def test_contributions_switch_between_the_seasons(db, clans, clock):
    for season, amount in ((game_season(), 5000), (previous_game_season(), 9000)):
        await gold(db, MAIN, season.id, "#2PP", amount)
        await gold(db, SECOND, season.id, "#2QQ", amount + 1)
    page = await Page(db).contributions()
    assert page.buttons == ["🔄", "Last season"]
    assert page.menus == {"Pick a clan": ["Main (shown)", "Second"]}
    assert "**5,000** from" in page.embed.description
    await page.press("Last season")
    assert "**9,000** from" in page.embed.description and page.buttons == ["🔄", "This season"]
    await page.press("🔄")
    assert "**9,000** from" in page.embed.description
    await page.pick("Pick a clan", "Second")
    assert "**9,001** from" in page.embed.description and page.embed.author.name == "Second"
    await page.press("This season")
    assert "**5,001** from" in page.embed.description


# ------------------------------------------------------------------ /clangames


async def points(db, clan: str, month: str, scores: dict[str, int]) -> None:
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, ?, ?, 'x')",
        [(month, tag, clan, amount) for tag, amount in scores.items()],
    )


async def member(db, tag: str, name: str, clan: str = MAIN) -> None:
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, clan_tag, updated_at) VALUES (?, ?, 16, ?, 'x')",
        (tag, name, clan),
    )


@pytest.fixture
async def played(db, clans):
    """Alice of Main has points in November and December, Bob none."""
    await member(db, "#2PP", "Alice")
    await member(db, "#2QQ", "Bob")
    await points(db, MAIN, "2026-11", {"#2PP": 2500})
    await points(db, MAIN, "2026-12", {"#2PP": 4000})
    await points(db, SECOND, "2026-11", {"#2LL": 700})


def listed(page: Page) -> list[str]:
    return [f.name for f in page.embed.fields]


async def test_who_has_no_points_is_one_press_away(db, played, clock):
    page = await Page(db).games()
    assert page.buttons == ["🔄", "No points yet"] and listed(page) == []
    await page.press("No points yet")
    assert page.buttons == ["🔄", "Hide who has no points"] and listed(page) == ["▼ No points yet (1)"]
    await page.press("🔄")
    assert listed(page) == ["▼ No points yet (1)"]
    await page.press("Hide who has no points")
    assert listed(page) == []


async def test_after_the_games_the_button_doesnt_say_yet(db, played, clock):
    clock.now = datetime(2026, 12, 29, 9, tzinfo=UTC)
    page = await Page(db).games()
    assert page.buttons == ["🔄", "No points recorded"]
    await page.press("No points recorded")
    assert listed(page) == ["▼ No points recorded (1)"]


async def test_another_month_can_be_picked(db, played, clock):
    page = await Page(db).games()
    assert page.menus == {
        "Pick a month": ["December 2026 (shown)", "November 2026"],
        "Pick a clan": ["Main (shown)", "Second"],
    }
    await page.pick("Pick a month", "November 2026")
    assert page.embed.title == "Clan Games · November 2026" and "**2,500**" in page.embed.description
    await page.pick("Pick a clan", "Second")
    assert page.embed.title == "Clan Games · November 2026" and "**700**" in page.embed.description
    await page.press("🔄")
    assert page.embed.title == "Clan Games · November 2026"


async def test_the_latest_games_are_in_the_menu_without_any_points_yet(db, played, clock):
    page = await Page(db).games(clan=SECOND)
    assert page.menus["Pick a month"] == ["December 2026 (shown)", "November 2026"]
    await page.pick("Pick a month", "November 2026")
    assert page.menus["Pick a month"] == ["December 2026", "November 2026 (shown)"]


async def test_the_latest_games_move_on_and_a_picked_month_stays(db, played, clock):
    latest, picked = await Page(db).games(), await Page(db).games("December 2026")
    clock.now = datetime(2027, 1, 22, 9, tzinfo=UTC)
    for page in (latest, picked):
        await page.press("🔄")
    assert latest.embed.title == "Clan Games · January 2027"
    assert picked.embed.title == "Clan Games · December 2026"


async def test_a_typed_cap_survives_every_press(db, played, clock):
    page = await Page(db).games(cap=12000)
    capped = "Up to **12,000** points count per player"
    for go_on in (
        page.press("🔄"),
        page.press("No points yet"),
        page.pick("Pick a month", "November 2026"),
        page.pick("Pick a clan", "Second"),
    ):
        await go_on
        assert capped in page.embed.description
    await page.press("🔄", user=5)
    assert capped in page.private[0]["embed"].description


async def test_the_button_is_only_there_when_the_list_says_something(db, played, clock):
    """Not before the games, nor about ones from before the clan was added. Back in a month where it does,
    the list is there again."""
    await db.execute("UPDATE guild_clans SET added_at = '2026-12-01 12:00:00'")
    page = await Page(db).games(missing=True)
    assert listed(page) == ["▼ No points yet (1)"]
    await page.pick("Pick a month", "November 2026")
    assert page.buttons == ["🔄"] and listed(page) == []
    await page.pick("Pick a month", "December 2026")
    assert listed(page) == ["▼ No points yet (1)"]
    assert (await Page(db).games("January 2027")).buttons == ["🔄"]


# ------------------------------------------------------------------ all three pages


async def open_page(db, which: str, game: Game | None = None) -> Page:
    return await getattr(Page(db, game), which)()


PAGES = ["raids", "contributions", "games"]


@pytest.mark.parametrize("which", PAGES)
async def test_a_page_without_anything_else_to_pick_has_no_menu(db, clock, which):
    await follow(db, MAIN, "Main")
    await weekend(db, LIVE, state="ongoing")
    assert (await open_page(db, which)).menus == {}


@pytest.mark.parametrize("which", PAGES)
async def test_somebody_else_gets_a_private_copy(db, clans, clock, which):
    await weekend(db, LIVE, state="ongoing")
    page = await open_page(db, which)
    before = page.embed
    await page.press("🔄", user=5)
    [copy] = page.private
    assert page.embed is before and copy["ephemeral"] and copy["embed"].title == before.title
    assert [c.custom_id for c in copy["view"].children] == [c.custom_id for c in page.view.children]


@pytest.mark.parametrize("which", PAGES)
async def test_every_page_says_when_it_was_read(db, clans, clock, which):
    await weekend(db, LIVE, state="ongoing")
    read = (await open_page(db, which)).embed.timestamp
    assert abs(discord.utils.utcnow() - read) < timedelta(minutes=1)


@pytest.mark.parametrize("which", ["contributions", "games"])
async def test_old_buttons_dont_show_a_clan_the_server_dropped(db, clans, clock, which, monkeypatch):
    errors = errors_to(monkeypatch)
    page = await open_page(db, which)
    before = page.embed
    await db.execute("DELETE FROM guild_clans WHERE clan_tag = ?", (SECOND,))
    await page.pick("Pick a clan", "Second")
    assert page.embed is before
    assert errors == ["`#2YY` isn't linked to this server. Use `/setup clan`."]


async def test_the_raids_of_a_clan_the_server_dropped_come_from_the_game(db, clans, clock):
    """/capital raids takes any clan."""
    await weekend(db, LIVE, state="ongoing")
    page = await open_page(db, "raids", Game(entry(LIVE, state="ongoing")))
    await db.execute("DELETE FROM guild_clans WHERE clan_tag = ?", (MAIN,))
    await page.press("🔄")
    assert page.embed.author.name == "Far_Away" and "**77,777**" in page.embed.description


async def test_a_menu_without_a_pick_does_nothing(db, clans, clock):
    page = await Page(db).contributions()
    before = page.embed
    await page.click(page.view.children[2].item, 1)
    assert page.embed is before and page.private == []


@pytest.mark.parametrize(("page", "lists"), [("raids", 2), ("contributions", 0), ("games", 3)])
async def test_the_longest_pages_fit_into_a_message(db, clans, clock, monkeypatch, page, lists):
    """Discord takes 4,096 characters of text and 6,000 in all. Many more than 50 can play for a clan: one
    leaves, the next joins."""
    for icon in ("res_capital_gold", "ui_clan_games", "ui_arrow_down", "ui_stopwatch", "ui_sword"):
        monkeypatch.setitem(EMOJIS._by_name, icon, f"<:{icon}:1234567890123456789>")
    scorers = {f"#2PYLQG{n:03}": "W" * 15 for n in range(200)}
    others = {f"#2QQQQQ{n:03}": "W" * 15 for n in range(50)}
    await members(db, others, MAIN)
    await members(db, scorers, SECOND)
    await weekend(db, LAST, [(tag, name, 5, 6) for tag, name in scorers.items()])
    await weekend(db, LIVE, state="ongoing")
    await add_points(db, "2026-12", dict.fromkeys(scorers, 10000), MAIN)
    await add_points(db, "2026-12", dict.fromkeys(list(others)[:17], 10000), SECOND)
    await add_points(db, "2026-12", dict.fromkeys(list(others)[17:33], 10000), "")
    await db.executemany(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, capital_gold) VALUES (?, ?, ?, 123456)",
        [(game_season().id, tag, MAIN) for tag in scorers],
    )
    shown = Page(db)
    shown.bot.collector = NS(in_maintenance=True, maintenance_since=clock.now, outage=True)
    options = {"raids": {"weeks_back": 1}, "games": {"missing": True}}.get(page, {})
    e = (await getattr(shown, page)(**options)).embed
    assert len(e.fields) == lists
    assert "\n… and " in e.description and 3500 < len(e.description) <= 4096 and len(e) <= 6000


def test_the_ids_fit():
    """Discord takes 100 characters."""
    longest = V.Shown("games", "#2PYLQGRJCUV0289", "2026-12-18", 50000, True)
    for action in ("refresh", "other", "weekend", "month", "clan"):
        assert len(longest.custom_id(action)) <= 100


@pytest.mark.parametrize("cog", [Capital, ClanGames])
async def test_the_buttons_work_after_a_restart(cog):
    known = []
    bot = NS(add_dynamic_items=lambda *items: known.extend(items))
    bot.remove_dynamic_items = lambda *items: [known.remove(i) for i in items]
    loaded = cog(bot)
    await loaded.cog_load()
    assert known == list(V.CAPITAL_ITEMS)
    await loaded.cog_unload()
    assert known == []
