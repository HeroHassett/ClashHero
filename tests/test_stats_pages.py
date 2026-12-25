"""/stats attacks and /stats defense: the pages of the list with what stands under them, and what a page says
about its time, its clans and who has left them. A press only has the id to go by, like one on an old
message after a restart."""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import discord
import pytest
from test_capital import interaction
from test_name_last_tables import code_blocks
from test_phone_tables import widest
from test_war import add_attack, add_member
from test_war_buttons import click

from clashhero.cogs import _stats_views as V
from clashhero.cogs import _war_views
from clashhero.cogs._war_embeds import PERIOD_CHOICES, SMALL_PHONE_WIDTH, WAR_TYPE_CHOICES
from clashhero.cogs.war import War
from clashhero.repos.war import COMPETITIVE
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import ts

MAIN, SECOND, THIRD, FAR = "#2CC", "#2YY", "#2VV", "#2LL"
LIST = ["attacks", "defense"]
SEASON = datetime(2026, 11, 30, 5, tzinfo=UTC)  # the start of the one that is on


@pytest.fixture
def clock(monkeypatch):
    """The time the pages read (``clock.now``)."""
    hand = NS(now=datetime(2026, 12, 24, 10, tzinfo=UTC))
    monkeypatch.setattr("clashhero.cogs._war_embeds.utcnow", lambda: hand.now)
    return hand


async def follow(db, tag: str, name: str, since: datetime = datetime(2026, 9, 1, 12, tzinfo=UTC)) -> None:
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
    await db.add_guild_clan(1, tag)
    await db.execute(
        "UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?", (f"{since:%Y-%m-%d %H:%M:%S}", tag)
    )


@pytest.fixture
async def clans(db):
    """The server's three clans, followed since September."""
    for day, (tag, name) in enumerate(((MAIN, "Main"), (SECOND, "Second"), (THIRD, "Third")), 1):
        await follow(db, tag, name, datetime(2026, 9, day, tzinfo=UTC))


def tag_of(n: int) -> str:
    """The tag of player ``n`` (tags have no other letters than these)."""
    letters = "0289PYLQGRJCUV"
    return "#2" + "".join(letters[n // 14**i % 14] for i in (2, 1, 0))


async def fought(
    db, clan: str, players: range, *, hits=1, start=SEASON + timedelta(days=20), kind="random", clan_now=...
) -> int:
    """A war of the clan in which each of the players (``P7`` is number 7) made ``hits`` attacks, the first
    ones three stars and the others two, and was attacked as often in the same way."""
    start += timedelta(hours=await db.fetchval("SELECT COUNT(*) FROM wars"))
    war_id = await db.execute(
        "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, state, team_size, "
        "attacks_per_member, preparation_start, start_time, result) "
        "VALUES (?, '#2QQ', 'Rivals', ?, 'warEnded', ?, 2, ?, ?, 'win')",
        (clan, kind, len(players), start.isoformat(), (start + timedelta(days=1)).isoformat()),
    )
    await add_member(db, war_id, "#2QQ", "Rival", 16, 1, opp=True)
    order = 0
    for place, n in enumerate(players, 1):
        await add_member(db, war_id, tag_of(n), f"P{n}", 16, place)
        await db.execute(
            "INSERT OR IGNORE INTO players (player_tag, name, town_hall, clan_tag, updated_at) "
            "VALUES (?, ?, 16, ?, 'x')",
            (tag_of(n), f"P{n}", clan if clan_now is ... else clan_now),
        )
        for i in range(hits):
            stars = 3 if i * 2 < hits else 2
            order += 2
            await add_attack(db, war_id, order - 1, tag_of(n), "#2QQ", stars, 90.0, 16, 16)
            await add_attack(db, war_id, order, "#2QQ", tag_of(n), stars, 90.0, 16, 16, opp=True)
    return war_id


class Page:
    """The page a command answered with, as it is after every press."""

    def __init__(self, db) -> None:
        self.db, self.bot = db, NS(db=db)
        self.cog = War(self.bot)
        self.bot.get_cog = {"War": self.cog}.get
        self.embed: discord.Embed | None = None
        self.view: discord.ui.View | None = None
        self.private: list[dict] = []  # copies for somebody else

    async def run(
        self, board: str = "attacks", *, clans=None, period=None, war_type=None, **options
    ) -> "Page":
        """The command as somebody runs it: a period and a war type by their names."""
        inter, _ = interaction(self.db, guild_id=1)
        inter.client = self.bot
        picked = {
            "period": next((c for c in PERIOD_CHOICES if c.name == period), None),
            "war_type": next((c for c in WAR_TYPE_CHOICES if c.name == war_type), None),
        }
        await getattr(War, f"stats_{board}").callback(self.cog, inter, clans=clans, **picked, **options)
        [sent] = [*inter.response.sent, *inter.followup.sent]
        self.embed, self.view = sent["embed"], sent["view"]
        return self

    def _items(self, kind: type) -> list:
        return [c.item for c in self.view.children if isinstance(c.item, kind)]

    @property
    def buttons(self) -> list[str]:
        """What stands under it, in brackets what can't be pressed."""
        names = [(b.label or str(b.emoji), b.disabled) for b in self._items(discord.ui.Button)]
        return [f"({name})" if off else name for name, off in names]

    @property
    def menu(self) -> list[str]:
        """The clans in the menu, the shown one marked."""
        return [
            o.label + " (shown)" * o.default for menu in self._items(discord.ui.Select) for o in menu.options
        ]

    @property
    def text(self) -> str:
        return self.embed.description

    @property
    def footer(self) -> str:
        return self.embed.footer.text

    @property
    def lines(self) -> list[str]:
        """What stands above the table."""
        return self.text.partition("```")[0].splitlines()

    @property
    def small(self) -> list[str]:
        return [line for line in self.text.splitlines() if line.startswith("-#")]

    @property
    def rows(self) -> list[list[str]]:
        """The table's rows without its column heads, each in its columns."""
        return [line.split() for block in code_blocks(self.text) for line in block[1:]]

    async def press(self, label: str, user: int = 1) -> None:
        [button] = [b for b in self._items(discord.ui.Button) if (b.label or str(b.emoji)) == label]
        assert not button.disabled
        await self.click(button.custom_id, user)

    async def pick(self, label: str, user: int = 1) -> None:
        [menu] = self._items(discord.ui.Select)
        [value] = [o.value for o in menu.options if o.label == label]
        await self.click(menu.custom_id, user, value)

    async def click(self, custom_id: str, user: int = 1, *values: str) -> None:
        """As discord.py does it: the item whose template fits the id is made anew from it."""
        fits = [(c, c.__discord_ui_compiled_template__.fullmatch(custom_id)) for c in V.STATS_ITEMS]
        [(cls, match)] = [(c, m) for c, m in fits if m]
        inter, edited, sent, _ = click(user, runner=1)
        inter.client, inter.guild_id, inter.channel_id = self.bot, 1, None
        inter.data = {"values": list(values)}
        kind = discord.ui.Select if values else discord.ui.Button
        await (await cls.from_custom_id(inter, kind(custom_id=custom_id), match)).callback(inter)
        self.private += sent
        for page in edited:
            self.embed, self.view = page["embed"], page["view"]


# ------------------------------------------------------------------ the pages of the list


@pytest.mark.parametrize("board", LIST)
async def test_everybody_is_on_one_of_the_pages(db, clans, clock, board):
    await fought(db, MAIN, range(1, 121))
    page = await Page(db).run(board)
    seen, buttons = [], []
    for number in range(1, 4):
        assert page.footer.endswith(f" · 120 players · Page {number}/3")
        seen += page.rows
        buttons.append(page.buttons)
        if number < 3:
            await page.press("▶")
    assert buttons == [["(◀)", "▶", "🔄"], ["◀", "▶", "🔄"], ["◀", "(▶)", "🔄"]]
    assert [row[0] for row in seen] == [str(n) for n in range(1, 121)]
    assert sorted(row[-1] for row in seen) == sorted(f"P{n}" for n in range(1, 121))
    await page.press("◀")
    assert [row[0] for row in page.rows] == [str(n) for n in range(51, 101)]


@pytest.mark.parametrize("board", LIST)
async def test_a_list_of_fifty_has_one_page(db, clans, clock, board):
    """As many as a clan can have."""
    await fought(db, MAIN, range(1, 51))
    page = await Page(db).run(board)
    assert len(page.rows) == 50 and page.buttons == ["🔄"]
    assert page.footer.endswith("last 30 days · 1 war")


async def test_a_picked_clan_starts_at_its_first_page(db, clans, clock):
    await fought(db, MAIN, range(1, 61))
    await fought(db, SECOND, range(61, 121))
    page = await Page(db).run()
    assert page.menu == ["All clans (shown)", "Main", "Second", "Third"]
    await page.press("▶")
    await page.pick("Second")
    assert page.menu == ["All clans", "Main", "Second (shown)", "Third"]
    assert page.embed.author.name == "Second" and page.footer.endswith(" · 60 players · Page 1/2")
    assert page.rows[0][0] == "1" and {int(row[-1][1:]) for row in page.rows} <= set(range(61, 121))
    await page.pick("All clans")
    assert page.embed.author.name is None and page.footer.endswith(" · 120 players · Page 1/3")


async def test_a_server_with_one_clan_has_no_menu(db, clock):
    await follow(db, MAIN, "Main")
    await fought(db, MAIN, range(1, 3))
    page = await Page(db).run()
    assert page.menu == [] and page.buttons == ["🔄"] and page.embed.author.name == "Main"


async def test_the_buttons_keep_every_option(db, clans, clock):
    """Whichever is pressed. Only the clan changes with the menu, and only the page with ◀ and ▶."""
    await fought(db, MAIN, range(1, 61), hits=2, kind="friendly")
    await fought(db, SECOND, range(61, 121), hits=2, kind="friendly")
    await fought(db, MAIN, range(121, 131), hits=1, kind="friendly")  # fewer than the minimum
    options = {"clans": f"{MAIN} {SECOND}", "period": "Last 60 days", "war_type": "Friendly wars"}
    page = await Page(db).run(**options, town_hall=16, min_attacks=2)
    kept = "3★ = triples / attacks · Friendly wars · TH16 · last 60 days · 3 wars · at least 2 attacks"
    assert page.footer == f"{kept} · 120 players · Page 1/3"
    for go_on, number in ((page.press, 2), (page.press, 3)):
        await go_on("▶")
        assert (
            page.footer == f"{kept} · 120 players · Page {number}/3"
            and page.lines[0] == "**Main** and **Second**"
        )
    await page.press("◀")
    await page.press("🔄")
    assert page.footer == f"{kept} · 120 players · Page 2/3"
    await page.pick("Main")
    assert page.footer == f"{kept.replace('3 wars', '2 wars')} · 60 players · Page 1/2"


@pytest.mark.parametrize("board", LIST)
async def test_somebody_else_gets_a_private_copy(db, clans, clock, board):
    await fought(db, MAIN, range(1, 61))
    page = await Page(db).run(board)
    before = page.embed
    await page.press("▶", user=5)
    await page.pick("Main", user=5)
    assert page.embed is before
    turned, picked = page.private
    assert (
        turned["ephemeral"] and turned["embed"].footer.text.endswith("Page 2/2") and turned["view"].children
    )
    assert picked["ephemeral"] and picked["embed"].author.name == "Main"


async def test_a_page_that_is_gone_shows_the_last_one(db, clans, clock):
    """An old message can stand on a page the list doesn't have any more."""
    await fought(db, MAIN, range(1, 61))
    await fought(db, SECOND, range(61, 63), start=clock.now - timedelta(days=29))
    page = await Page(db).run()
    await page.click(V.Shown("attacks", page=9).custom_id("refresh"))
    assert page.footer.endswith(" · 62 players · Page 2/2") and len(page.rows) == 12
    await db.execute("DELETE FROM war_attacks WHERE war_id = 1")
    await db.execute("DELETE FROM war_members WHERE war_id = 1")
    await page.press("🔄")
    assert [row[0] for row in page.rows] == ["1", "2"] and page.buttons == ["🔄"]


async def test_the_season_stays_when_the_next_one_begins(db, clans, clock):
    await fought(db, MAIN, range(1, 61))
    page = await Page(db).run(period="This season")
    assert " · season Nov 30 – Dec 28, 2026 · 1 war · " in page.footer
    clock.now += timedelta(days=7)
    await page.press("▶")
    assert " · season Nov 30 – Dec 28, 2026 · 1 war · " in page.footer and len(page.rows) == 10
    last = await Page(db).run(period="Last season")
    assert " · season Nov 30 – Dec 28, 2026 · 1 war · " in last.footer


async def test_the_last_days_move_on(db, clans, clock):
    await fought(db, MAIN, range(1, 3))
    page = await Page(db).run(period="Last 7 days")
    assert len(page.rows) == 2
    clock.now += timedelta(days=7)
    await page.press("🔄")
    assert page.lines == ["No regular wars or CWL recorded in the last 7 days."]


async def test_old_buttons_dont_show_a_clan_the_server_dropped(db, clans, clock, monkeypatch):
    errors = []

    async def send_error(interaction, error):
        errors.append(str(error))

    monkeypatch.setattr(_war_views, "send_error", send_error)
    await fought(db, MAIN, range(1, 3))
    page, all_of_them = await Page(db).run(clans=SECOND), await Page(db).run()
    before = page.embed
    await db.remove_guild_clan(1, SECOND)
    await page.press("🔄")
    assert page.embed is before and errors == ["`#2YY` isn't linked to this server. Use `/setup clan`."]
    await all_of_them.press("🔄")
    assert all_of_them.menu == ["All clans (shown)", "Main", "Third"]


async def test_too_many_clans_by_hand_leave_the_menu(db, clock):
    """An id has room for 100 characters. The menu's needs no clans, so everybody can still be found."""
    tags = [tag_of(n) + "PYLQG" for n in range(1, 13)]
    for n, tag in enumerate(tags):
        await follow(db, tag, f"Clan {n}")
        await fought(db, tag, range(n * 10, n * 10 + 10))
    page = await Page(db).run(clans=" ".join(tags[:11]))
    assert page.buttons == [] and len(page.menu) == 13
    assert page.footer.endswith(" · top 50 of 110 players")
    everyone = await Page(db).run(clans=",".join(tags))  # these are all of them
    assert everyone.menu[0] == "All clans (shown)" and everyone.buttons == ["(◀)", "▶", "🔄"]


@pytest.fixture
async def nine_clans(db, clock, monkeypatch):
    """Nine of a server's ten clans, whose tags leave an id room for a page of one digit. A player is a
    page here."""
    monkeypatch.setattr("clashhero.cogs.war.PER_PAGE", 1)
    tags = [tag_of(n) + "PYLQ" for n in range(1, 10)] + [tag_of(10) + "PYLQG"]
    for n, tag in enumerate(tags):
        await follow(db, tag, f"Clan {n}")
    picked = tags[1:]
    ninth, tenth = (V.Shown("attacks", tuple(picked), page=n).custom_id("next") for n in (9, 10))
    assert len(ninth) == 100 and tenth is None
    return picked


async def test_every_page_of_a_list_has_the_buttons(db, nine_clans):
    """Also the ninth, whose greyed-out ▶ leads nowhere."""
    await fought(db, nine_clans[0], range(1, 10))
    page = await Page(db).run(clans=" ".join(nine_clans))
    for number in range(1, 9):
        assert page.footer.endswith(f" · 9 players · Page {number}/9")
        await page.press("▶")
    assert page.footer.endswith(" · Page 9/9") and page.buttons == ["◀", "(▶)", "🔄"]


async def test_no_page_has_the_buttons_when_the_last_ones_dont_fit(db, nine_clans):
    """The tenth page has a digit more than the ninth."""
    await fought(db, nine_clans[0], range(1, 10))
    old = await Page(db).run(clans=" ".join(nine_clans))
    await old.press("▶")
    await fought(db, nine_clans[0], range(10, 11))
    await old.press("🔄")  # on the second page of a list that has grown to ten
    new = await Page(db).run(clans=" ".join(nine_clans))
    for page in (old, new):
        assert page.buttons == [] and len(page.menu) == 11
        assert page.footer.endswith(" · top 1 of 10 players") and page.rows[0][0] == "1"


def test_the_ids_fit():
    """Discord takes 100 characters. The clans are some that somebody picked by hand."""
    clans = ("#2PYLQGRJC", "#2QYLQGRJC", "#2RYLQGRJC", "#2GYLQGRJC", "#2JYLQGRJC", "#2CYLQGRJC")
    shown = V.Shown("defense", clans, "2026-11-30", COMPETITIVE, 18, 100, 12)
    assert all(len(shown.custom_id(action)) <= 100 for action in ("back", "next", "refresh"))
    longest = V.Shown("defense", ("#2PYLQGRJCUV0289",) * 25, "2026-11-30", COMPETITIVE, 18, 100, 12)
    assert longest.custom_id("next") is None and len(longest.custom_id("clan")) <= 100


async def test_the_buttons_work_after_a_restart():
    known = []
    bot = NS(add_dynamic_items=lambda *items: known.extend(items))
    bot.remove_dynamic_items = lambda *items: [known.remove(i) for i in items]
    cog = War(bot)
    await cog.cog_load()
    assert set(V.STATS_ITEMS) <= set(known)
    await cog.cog_unload()
    assert known == []


# ------------------------------------------------------------------ what stands above the table


async def test_who_never_attacked_is_named_on_every_page(db, clans, clock):
    """They come last, so they are only on the last one. On a single page the table is enough."""
    await fought(db, MAIN, range(1, 56))
    await fought(db, SECOND, range(56, 58), hits=0)
    page = await Page(db).run()
    line = "▼ **2** players never attacked (**4** of the missed attacks): P56\u00a0**2**, P57\u00a0**2**"
    assert line in page.lines
    await page.press("▶")
    assert line in page.lines and [row[-1] for row in page.rows[-2:]] == ["P56", "P57"]
    await page.pick("Second")
    assert not any("never attacked" in text for text in page.lines) and len(page.rows) == 2


@pytest.mark.parametrize("board", LIST)
async def test_a_page_says_which_clans_were_picked(db, clans, clock, board):
    await fought(db, MAIN, range(1, 3))
    page = await Page(db).run(board, clans=f"{THIRD}, {MAIN}")
    for _ in range(2):
        assert page.lines[0] == "**Third** and **Main**" and page.embed.author.name is None
        assert page.menu == ["All clans", "Main", "Second", "Third"]
        await page.press("🔄")
    one = await Page(db).run(board, clans=MAIN)
    for _ in range(2):
        assert one.embed.author.name == "Main" and "**Main**" not in one.text
        await one.press("🔄")
    for clans_picked in (None, f"{THIRD} {SECOND} {MAIN}"):
        everyone = await Page(db).run(board, clans=clans_picked)
        assert everyone.embed.author.name is None and "**Main**" not in everyone.text


async def test_a_page_says_when_it_was_read(db, clans, clock):
    page = await Page(db).run()
    first = page.embed.timestamp
    assert abs(discord.utils.utcnow() - first) < timedelta(minutes=1)
    await page.press("🔄")
    assert page.embed.timestamp >= first


async def test_the_minimum_is_named(db, clans, clock):
    """The numbers on top count everybody."""
    await fought(db, MAIN, range(1, 4), hits=3)
    await fought(db, MAIN, range(4, 9))
    page = await Page(db).run(min_attacks=3)
    assert (
        page.footer
        == "3★ = triples / attacks · Regular wars and CWL · last 30 days · 2 wars · at least 3 attacks"
    )
    assert len(page.rows) == 3 and "**14** attacks" in page.lines[0]
    one = await Page(db).run(min_attacks=1)
    assert one.footer.endswith(" · 2 wars · at least 1 attack")
    nobody = await Page(db).run(min_attacks=50)
    assert nobody.lines[-1] == "Nobody made 50 attacks or more." and not nobody.rows
    assert (
        nobody.footer == "Regular wars and CWL · last 30 days · 2 wars · at least 50 attacks"
    )  # no column to explain


# ------------------------------------------------------------------ since when it's counted


@pytest.mark.parametrize("board", LIST)
async def test_a_clan_from_before_the_period_needs_no_explanation(db, clans, clock, board):
    await fought(db, MAIN, range(1, 3))
    assert (await Page(db).run(board, clans=MAIN)).small == []
    assert (await Page(db).run(board)).small == []


@pytest.mark.parametrize("board", LIST)
@pytest.mark.parametrize("period", [None, "This season", "Last 90 days", "All time"])
async def test_a_clan_added_during_the_period_says_so(db, clock, board, period):
    """At the end, as on the /summary pages: the numbers come first, and the footer names the period."""
    added = datetime(2026, 12, 3, 9, tzinfo=UTC)
    await follow(db, MAIN, "Main", added)
    await fought(db, MAIN, range(1, 3), clan_now=FAR)
    page = await Page(db).run(board, period=period)
    assert page.text.partition("```\n-#")[2].splitlines() == [
        " \\* = has left the clan since",
        f"-# Regular wars counted since {ts(added, 'D')}, when ClashHero started tracking this clan.",
    ]
    assert len(page.small) == 2
    everything = await Page(db).run(board, period=period, war_type="All wars")
    assert everything.small[-1].startswith("-# Regular and friendly wars counted since ")


async def test_clans_added_on_different_days_have_a_line_each(db, clans, clock):
    days = [datetime(2026, 12, day, 9, tzinfo=UTC) for day in (3, 6)]
    await db.execute("DELETE FROM guild_clans")
    for tag, day in zip((MAIN, SECOND), days, strict=True):
        await db.add_guild_clan(1, tag)
        await db.execute(
            "UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?", (f"{day:%Y-%m-%d %H:%M:%S}", tag)
        )
    await fought(db, MAIN, range(1, 3))
    assert (await Page(db).run()).small == [
        f"-# Main: regular wars counted since {ts(days[0], 'D')}",
        f"-# Second: regular wars counted since {ts(days[1], 'D')}",
    ]


@pytest.mark.parametrize("board", LIST)
async def test_a_season_before_the_clan_was_added_says_why_its_empty(db, clock, board):
    added = datetime(2026, 12, 3, 9, tzinfo=UTC)
    await follow(db, MAIN, "Main", added)
    page = await Page(db).run(board, period="Last season")
    assert page.lines == [
        "No regular wars or CWL recorded in the season Nov 2 – Nov 30, 2026.",
        f"-# ClashHero started tracking this clan on {ts(added, 'D')}, after that season.",
    ]


async def test_cwl_is_known_from_before_the_clan_was_added(db, clock):
    """The bot loads the earlier rounds afterwards."""
    await follow(db, MAIN, "Main", datetime(2026, 12, 6, 9, tzinfo=UTC))
    await fought(db, MAIN, range(1, 3), kind="cwl")
    assert (await Page(db).run(war_type="CWL")).small == []


# ------------------------------------------------------------------ nothing to list


@pytest.mark.parametrize("board", LIST)
@pytest.mark.parametrize(
    ("options", "sentence"),
    [
        ({}, "No regular wars or CWL recorded in the last 30 days."),
        ({"war_type": "Friendly wars"}, "No friendly wars recorded in the last 30 days."),
        ({"period": "This season"}, "No regular wars or CWL recorded since the season started on Nov 30."),
        ({"period": "Last season"}, "No regular wars or CWL recorded in the season Nov 2 – Nov 30, 2026."),
        ({"period": "All time", "war_type": "CWL"}, "No CWL wars recorded yet."),
    ],
)
async def test_a_time_without_a_war_is_named(db, clans, clock, board, options, sentence):
    """Once: below it stands only when that was."""
    page = await Page(db).run(board, **options)
    assert page.text == sentence and page.buttons == ["🔄"] and len(page.menu) == 4
    assert page.footer is None and page.embed.timestamp


async def test_a_clan_without_a_war_is_named_during_maintenance_too(db, clans, clock):
    """Its name stands in the footer then, which is empty otherwise."""
    page = Page(db)
    page.bot.collector = NS(in_maintenance=True, maintenance_since=clock.now)
    await page.run(clans=MAIN)
    assert "maintenance" in page.embed.author.name and page.footer == "Main"


@pytest.mark.parametrize(("board", "what"), [("attacks", "attacks"), ("defense", "defenses")])
async def test_a_town_hall_nobody_had_is_not_a_time_without_wars(db, clans, clock, board, what):
    await fought(db, MAIN, range(1, 3))
    page = await Page(db).run(board, town_hall=9)
    assert page.text == f"No war {what} recorded for these filters."
    assert page.footer == "Regular wars and CWL · TH9 · last 30 days · 1 war"


# ------------------------------------------------------------------ who has left


@pytest.mark.parametrize("board", LIST)
async def test_who_has_left_the_clans_has_a_star(db, clans, clock, board):
    """By the clan they were last seen in: another one, or none. As on the /summary pages, somebody in a
    sister clan is still in the clans, but has left the one clan that was picked. Whoever left before the
    clan was added is only known from the CWL rounds the bot loaded afterwards."""
    await fought(db, MAIN, range(1, 2))
    await fought(db, MAIN, range(2, 3), clan_now=FAR)
    await fought(db, MAIN, range(3, 4), clan_now=None)
    await fought(db, MAIN, range(4, 5), clan_now=SECOND)
    await fought(db, MAIN, range(5, 6))
    await db.execute("DELETE FROM players WHERE player_tag = ?", (tag_of(5),))
    page = await Page(db).run(board, clans=MAIN)
    assert sorted(row[-1] for row in page.rows) == ["P1", "P2*", "P3*", "P4*", "P5*"]
    assert page.text.endswith("```\n-# \\* = has left the clan since")
    page = await Page(db).run(board)
    assert sorted(row[-1] for row in page.rows) == ["P1", "P2*", "P3*", "P4", "P5*"]
    assert page.text.endswith("```\n-# \\* = has left the clans since")
    await db.execute("INSERT INTO players (player_tag, name, updated_at) VALUES (?, 'P5', 'x')", (tag_of(5),))
    await db.execute("UPDATE players SET clan_tag = ?", (MAIN,))  # all of them came back
    await page.press("🔄")
    assert sorted(row[-1] for row in page.rows) == ["P1", "P2", "P3", "P4", "P5"]
    assert page.text.endswith("```")


async def test_the_star_is_only_explained_on_the_page_it_is_on(db, clans, clock):
    await fought(db, MAIN, range(1, 51))
    await fought(db, MAIN, range(51, 53), hits=2, clan_now=FAR)  # half of theirs: they come last
    page = await Page(db).run()
    assert page.text.endswith("```")
    await page.press("▶")
    assert {row[-1] for row in page.rows} == {"P51*", "P52*"}
    assert page.text.endswith("\n-# \\* = has left the clans since")


async def test_who_never_attacked_and_has_left_has_a_star_in_the_line_too(db, clans, clock):
    """The line is on every page, so what the star means is too: also where the table has none, and where
    there is no table."""
    await fought(db, MAIN, range(1, 52))
    await fought(db, MAIN, range(52, 53), hits=0)
    await fought(db, MAIN, range(53, 54), hits=0, clan_now=FAR)
    line = "▼ **2** players never attacked (**4** of the missed attacks): P52\u00a0**2**, P53\\*\u00a0**2**"
    note = "-# \\* = has left the clans since"
    page = await Page(db).run()
    assert line in page.lines and page.small == [note]
    assert not any(row[-1].endswith("*") for row in page.rows)
    await page.press("▶")
    assert line in page.lines and page.small == [note]
    assert [row[-1] for row in page.rows if row[-1].endswith("*")] == ["P53*"]
    nobody = await Page(db).run(min_attacks=50)
    assert line in nobody.lines and nobody.text.endswith(f"\nNobody made 50 attacks or more.\n{note}")
    # In a sister clan now: still in the clans, but not in the one that was picked.
    await db.execute("UPDATE players SET clan_tag = ? WHERE player_tag = ?", (SECOND, tag_of(53)))
    page = await Page(db).run()
    assert line.replace("\\*", "") in page.lines and page.small == []
    page = await Page(db).run(clans=MAIN)
    assert line in page.lines and page.small == ["-# \\* = has left the clan since"]


async def test_the_star_isnt_explained_for_somebody_who_isnt_named(db, clans, clock):
    """The line names the five who missed most."""
    await fought(db, MAIN, range(1, 52))
    for _ in range(2):
        await fought(db, MAIN, range(52, 57), hits=0)
    await fought(db, MAIN, range(57, 58), hits=0, clan_now=FAR)
    page = await Page(db).run()
    [line] = [text for text in page.lines if "never attacked" in text]
    assert line.endswith("P56\u00a0**4** and 1 more") and page.small == []


async def test_a_server_with_one_clan_has_only_that_one_to_leave(db, clock):
    await follow(db, MAIN, "Main")
    await fought(db, MAIN, range(1, 3), clan_now=FAR)
    assert (await Page(db).run()).text.endswith("\n-# \\* = has left the clan since")


async def test_players_who_share_their_name_have_their_tag(db, clans, clock):
    """Also when they aren't on the same page, and when a minimum leaves one of them out."""
    await fought(db, MAIN, range(1, 52))
    await fought(db, MAIN, range(52, 53), hits=0)
    await db.execute("UPDATE players SET name = 'Ann' WHERE player_tag IN (?, ?)", (tag_of(1), tag_of(52)))
    page = await Page(db).run()
    [first] = [row for row in page.rows if "Ann" in row]
    assert first[-1] == tag_of(1)
    never = f"▼ **1** player never attacked (**2** of the missed attacks): Ann ({tag_of(52)})\u00a0**2**"
    assert never in page.lines
    await page.press("▶")
    assert page.rows[-1][-2:] == ["Ann", tag_of(52)]
    page = await Page(db).run(min_attacks=1)
    assert never in page.lines and [row[-1] for row in page.rows if "Ann" in row] == [tag_of(1)]


@pytest.mark.parametrize("board", LIST)
async def test_a_name_that_shows_nothing_is_the_tag(db, clans, clock, board):
    await fought(db, MAIN, range(1, 2))
    await db.execute("UPDATE players SET name = '\u3164'")
    assert [row[-1] for row in (await Page(db).run(board)).rows] == [tag_of(1)]


# ------------------------------------------------------------------ the largest server


@pytest.mark.parametrize("board", LIST)
async def test_the_largest_server_fits(db, clock, monkeypatch, board):
    """Twelve clans, each added on another day, and 600 players with the longest names, all of them gone:
    nobody is missing, no row is too wide for a phone, and Discord takes every page (4,096 characters of
    text, 6,000 in all)."""
    icons = ("ui_sword", "ui_arrow_down", "ui_star_new", "ui_war_star", "ui_shield")
    monkeypatch.setattr(EMOJIS, "_by_name", {name: f"<:{name}:1234567890123456789>" for name in icons})
    for n in range(12):
        clan = "#2QYLQGR" + "0289PYLQGRJC"[n]
        await follow(db, clan, f"{n:02} " + "W" * 12, datetime(2026, 12, n + 1, 9, tzinfo=UTC))
        await fought(db, clan, range(n * 50, n * 50 + 50), hits=2, clan_now=None)
    await db.execute("UPDATE players SET name = substr(name || '-WWWWWWWWWWWWWWW', 1, 15)")
    page = Page(db)
    page.bot.collector = NS(in_maintenance=True, maintenance_since=clock.now, outage=True)
    await page.run(board)
    places, names = [], set()
    for number in range(1, 13):
        assert len(page.text) <= 4096 and len(page.embed) <= 6000
        assert widest(page.text) <= SMALL_PHONE_WIDTH
        places += [int(row[0]) for row in page.rows]
        names |= {re.match(r"P\d+", row[-1])[0] for row in page.rows}
        if number < 12:
            await page.press("▶")
    assert places == list(range(1, 601)) and len(names) == 600


async def test_during_maintenance_the_clan_and_the_notice_both_show(db, clans, clock):
    await fought(db, MAIN, range(1, 3))
    page = Page(db)
    page.bot.collector = NS(in_maintenance=True, maintenance_since=clock.now)
    await page.run(clans=MAIN)
    assert "maintenance" in page.embed.author.name and page.footer.startswith(
        "Main · 3★ = triples / attacks · "
    )
