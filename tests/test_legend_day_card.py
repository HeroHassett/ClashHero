"""The /legends day image card, drawn like the game's Legend League battle log."""

import asyncio
import io
import logging
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from PIL import Image
from test_reply_views import Message, press

from clashhero.cogs import legends as cog
from clashhero.services import cards
from clashhero.services import icons as unit_icons

B = cards.ArmyBattle
DAY = "2026-11-07"
SEASON = "2026-11-30"
TAG, ALT = "#2PQ8VLYC0", "#2YYLQ"


def png(color=(250, 200, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (74, 78), (*color, 255)).save(buf, "PNG")
    return buf.getvalue()


def open_png(data: bytes) -> Image.Image:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    im = Image.open(io.BytesIO(data))
    im.load()
    return im


def hit(trophies, opp="Opp", stars=2, pct=80):
    return B(trophies=trophies, opponent=opp, opponent_th=17, stars=stars, destruction=pct)


def render(attacks=(), defenses=(), cap=8, **kw):
    args = dict(player_name="Alice", day=DAY, today=True, trophies=5062, cap=cap, trophy_icon=png())
    return cards.render_legend_day(**{**args, **kw}, attacks=list(attacks), defenses=list(defenses))


# ------------------------------------------------------------------ renderer


def test_render_is_a_png_of_the_expected_size():
    im = open_png(render([hit(40, stars=3, pct=100)] * 8, [hit(-40, stars=3, pct=100)] * 8))
    assert im.format == "PNG"
    assert im.size == (cards.WIDTH, cards.legend_day_height(8))


@pytest.mark.parametrize(
    ("attacks", "defenses", "cap", "rows"),
    [
        (0, 4, 8, 8),  # Legend I: 8 slots, unplayed ones empty
        (3, 2, 7, 7),  # first Legend I day after promotion
        (5, 3, None, 5),  # no daily cap: as many as played
        (0, 0, None, 1),
        (9, 2, 8, 9),  # never hide a battle
        (80, 0, None, cards.MAX_DAY_ROWS),
    ],
)
def test_slot_counts(attacks, defenses, cap, rows):
    assert cards.legend_day_rows(attacks, defenses, cap) == rows


def test_height_follows_the_slot_count():
    heights = [open_png(render(cap=c)).height for c in (7, 8)]
    assert heights == [cards.legend_day_height(7), cards.legend_day_height(8)]
    assert heights[0] < heights[1]
    lower = open_png(render([hit(30)] * 5, [hit(12)] * 3, cap=None))
    assert lower.height == cards.legend_day_height(5)


def test_slot_styles():
    assert cards.slot_style(hit(40, stars=3), "attack") == "gold"
    assert cards.slot_style(hit(32, stars=3), "attack") == "gold"  # a triple in a lower tier
    assert cards.slot_style(hit(30, stars=2), "attack") == "grey"
    assert cards.slot_style(hit(2, stars=0), "attack") == "red"  # a 0-star attack, as in the game
    assert cards.slot_style(B(trophies=40), "attack") == "gold"  # inferred: max trophies
    assert cards.slot_style(B(trophies=24), "attack") == "grey"
    assert cards.slot_style(hit(-40, stars=3), "defense") == "red"
    assert cards.slot_style(B(trophies=-40), "defense") == "red"
    assert cards.slot_style(hit(-25, stars=2), "defense") == "grey"
    assert cards.slot_style(hit(0, stars=3), "defense") == "red"  # below Legend I a 3-star defense earns 0
    assert cards.slot_style(hit(12, stars=2), "defense") == "grey"  # below Legend I: a gain
    assert cards.slot_style(B(trophies=-40, autofill=True), "defense") == "auto"  # blue-grey, as in game


def _slot_pixel(im: Image.Image, col: int, row: int) -> tuple[int, int, int]:
    """A pixel inside a row, left of its text."""
    x0, y0, x1, y1 = cards.day_slot_box(col, row)
    return im.convert("RGB").getpixel((round(x0 + 4), round(y0 + (y1 - y0) * 0.65)))


def test_row_colours():
    attacks = [hit(40, stars=3, pct=100), hit(23, stars=2, pct=73)]
    defenses = [hit(-40, stars=3, pct=100), hit(-12, stars=1, pct=70)]
    im = open_png(render(attacks, defenses))
    r, g, b = _slot_pixel(im, 0, 0)  # 3-star attack: gold
    assert r > 210 and g > 170 and b < 140
    r, g, b = _slot_pixel(im, 1, 0)  # -40 defense: pinkish red
    assert r > 200 and r - g > 45 and r - b > 50
    for col, row in ((0, 1), (1, 1), (0, 5)):  # others grey (the game's #cfbeb6); unplayed slots pale
        r, g, b = _slot_pixel(im, col, row)
        assert 190 < r < 240 and abs(r - g) < 20 and abs(r - b) < 28


def test_autofill_and_inferred_rows():
    attacks = [B(trophies=40), B(trophies=24, occurred_at="2026-11-07T11:00:00+00:00")]
    defenses = [B(trophies=-21), B(trophies=-31, autofill=True)]
    im = open_png(render(attacks, defenses, cap=7))
    assert im.size == (1000, cards.legend_day_height(7))
    assert _slot_pixel(im, 0, 0)[2] < 140  # an inferred +40 is still a gold row
    with_stars = open_png(render(attacks, [hit(-21), hit(-31)], cap=7))
    assert (
        im.crop((500, 0, 1000, im.height)).tobytes() != with_stars.crop((500, 0, 1000, im.height)).tobytes()
    )


def test_cjk_and_long_names():
    names = ["龍の騎士団の団長", "전설의 용사", "Supercalifragilistic Expialidocious", "⚡🔥", ""]
    im = open_png(
        render(
            [hit(40, n, 3, 100) for n in names], [hit(-30, n) for n in names], player_name="龍の騎士 Alice"
        )
    )
    assert im.size == (1000, cards.legend_day_height(8))
    fonts = cards._game_fonts(20)
    runs, size = cards._fit_game("Supercalifragilistic Expialidocious", 20, 14, cards._px(150))
    assert size == 14 and runs[-1][0] == "…"
    if not any(cards._has_glyph(f, "龍") for f in fonts):
        pytest.skip("no CJK font on this host")
    runs, _ = cards._fit_game("龍の騎士", 20, 14, cards._px(400))
    # Drawn with a CJK fallback, not the game font or Inter (the game font isn't on every host).
    assert "".join(s for s, _ in runs) == "龍の騎士" and runs[0][1] in cards._fallback_fonts(20)


def test_renders_without_the_game_font(monkeypatch, tmp_path):
    with_font = render([hit(40, stars=3)], [hit(-40, stars=3)])
    monkeypatch.setenv(unit_icons.FONT_DIR_ENV, str(tmp_path))  # an empty folder: no Clash font
    assert cards._game_fonts(20)[0].path.endswith("Inter-Variable.ttf")
    im = open_png(render([hit(40, stars=3)], [hit(-40, stars=3)]))
    assert im.size == (1000, cards.legend_day_height(8))
    if (unit_icons.DEFAULT_FONT_DIR / cards.GAME_FONT).is_file():
        assert render([hit(40, stars=3)], [hit(-40, stars=3)]) != with_font


def test_a_broken_font_file_falls_back(monkeypatch, tmp_path, caplog):
    (tmp_path / cards.GAME_FONT).write_bytes(b"not a font")
    monkeypatch.setenv(unit_icons.FONT_DIR_ENV, str(tmp_path))
    with caplog.at_level(logging.WARNING):
        assert open_png(render([hit(40)])).width == 1000
    assert cards._game_fonts(20)[0].path.endswith("Inter-Variable.ttf")


def test_without_a_trophy_icon_a_cup_is_drawn():
    assert render(trophy_icon=None) != render()
    assert open_png(render(trophy_icon=b"garbage")).width == 1000


def test_past_days_and_ranks():
    today = render([hit(40)], today=True)
    past = render([hit(40)], today=False)
    assert today != past  # "Current League Day" vs "League Day · Nov 07"
    assert render([hit(40)], rank=2451) != today
    assert open_png(render(trophies=None)).width == 1000


# ------------------------------------------------------------------ /legends day


async def _insert(db, kind, trophies, at, after, tag=TAG, **battle):
    data = {
        "player_tag": tag,
        "legend_day": DAY,
        "season_id": SEASON,
        "kind": kind,
        "trophies": trophies,
        "trophies_after": after,
        "occurred_at": at,
        **battle,
    }
    await db.execute(
        f"INSERT INTO legend_events ({', '.join(data)}) VALUES ({', '.join('?' * len(data))})",
        list(data.values()),
    )


@pytest.fixture
async def day(db, monkeypatch):
    for tag, name, trophies in ((TAG, "Amy", 5062), (ALT, "Bob", 4900)):
        await db.execute(
            "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
            "VALUES (?, ?, 17, ?, 'Legend I', '#C', 'x')",
            (tag, name, trophies),
        )
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES (?, ?, ?, 5000, 5060)",
        (TAG, DAY, SEASON),
    )
    logged = dict(opponent_tag="#OPP", opponent_th=17, battle_type="legend")
    await _insert(
        db,
        "attack",
        40,
        "2026-11-07T06:00:00+00:00",
        5040,
        opponent_name="Zed",
        stars=3,
        destruction=100,
        **logged,
    )
    await _insert(
        db,
        "defense",
        -20,
        "2026-11-07T07:00:00+00:00",
        5020,
        opponent_name="Raider",
        stars=2,
        destruction=88,
        **logged,
    )
    await _insert(db, "attack", 40, "2026-11-07T08:00:00+00:00", 5060)  # inferred
    await _insert(db, "defense", -25, "2026-11-07T09:00:00+00:00", 4875, tag=ALT)
    await db.link_player(TAG, 1)
    await db.link_player(ALT, 1)
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 7, 18, 0, tzinfo=UTC))
    return db


class FakeResponse:
    def __init__(self):
        self.deferred = False
        self.edits = []

    async def defer(self, **kwargs):
        self.deferred = True

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


def _interaction(db):
    response = FakeResponse()
    return NS(
        client=NS(db=db),
        guild_id=None,
        user=NS(id=1),
        response=response,
        followup=FakeFollowup(),
        edit_original_response=response.edit_message,
    )


async def run_day(db, player=TAG):
    interaction = _interaction(db)
    await cog.Legends.legends_day.callback(cog.Legends(NS(db=db)), interaction, player, None, 0)
    assert interaction.response.deferred
    [msg] = interaction.followup.sent
    return msg


@pytest.fixture
def spy(monkeypatch):
    seen = {}

    async def trophy():
        return png()

    real = cards.render_legend_day

    def render_spy(**kwargs):
        seen["render"] = kwargs
        return real(**kwargs)

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", trophy)
    monkeypatch.setattr(cards, "render_legend_day", render_spy)
    return seen


async def test_day_card_is_attached(day, spy):
    msg = await run_day(day)
    assert "embed" not in msg  # just the image, as a plain attachment
    file = msg["file"]
    assert file.filename == "legend-day.png"
    assert open_png(file.fp.read()).size == (1000, cards.legend_day_height(8))
    view = msg["view"]  # a tag was given: the day card buttons, no account switcher
    assert not isinstance(view, cog.AltSelectView)
    assert [c.item.label for c in view.children] == ["Yesterday", "Legend Logs"]

    kw = spy["render"]
    assert (kw["player_name"], kw["day"], kw["today"], kw["cap"]) == ("Amy", DAY, True, 8)
    assert kw["trophies"] == 5062  # today: the player's current trophies
    # The second attack was inferred from a trophy change: in Legend I its 40 trophies mean 3 stars.
    assert [(b.trophies, b.stars, b.estimated) for b in kw["attacks"]] == [(40, 3, False), (40, 3, True)]
    assert [(b.opponent, b.trophies) for b in kw["defenses"]] == [("Raider", -20)]
    assert kw["trophy_icon"] == png()


async def test_switching_accounts_edits_in_the_new_image(day, spy):
    interaction = _interaction(day)
    await cog.Legends.legends_day.callback(cog.Legends(NS(db=day)), interaction, None, None, 0)
    [msg] = interaction.followup.sent
    view = msg["view"]
    assert isinstance(view, cog.AltSelectView) and msg["file"].filename == "legend-day.png"

    switch = _interaction(day)
    view.select._values = [ALT]
    await view._on_select(switch)
    [edit] = switch.response.edits
    [file] = edit["attachments"]
    assert isinstance(file, discord.File) and file.filename == "legend-day.png"
    assert edit["embed"] is None and edit["view"] is view  # image only, no embed
    assert spy["render"]["player_name"] == "Bob" and spy["render"]["trophies"] == 4900


async def test_switching_accounts_changes_the_note_above_the_card(day, spy, monkeypatch):
    """Bob's day ends where the nightly ranking read him, not where his battles lead: he left the clans
    before it was over. Amy's is complete."""
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 8, 18, 0, tzinfo=UTC))
    await day.execute("INSERT INTO legend_days VALUES (?, ?, ?, 4900, 4850)", (ALT, DAY, SEASON))
    interaction = _interaction(day)
    await cog.Legends.legends_day.callback(cog.Legends(NS(db=day)), interaction, None, None, 1)
    [msg] = interaction.followup.sent
    assert "content" not in msg
    note = "ℹ️ Only part of this day was recorded for **Bob**."
    view, switch, other = msg["view"], _interaction(day), _interaction(day)
    for tag in (ALT, TAG):
        view.select._values = [tag]
        await view._on_select(switch)
    assert [edit["content"] for edit in switch.response.edits] == [note, None]
    view.select._values = [ALT]
    other.user = NS(id=2)
    await view._on_select(other)
    assert other.followup.sent[0]["content"] == note


async def test_card_buttons_work_everywhere_after_the_account_menu_times_out(day, spy, monkeypatch):
    """Both failed on every message, in every server, once somebody's account menu timed out."""
    buttons = [cog.DayCardToggle(TAG, DAY), cog.LegendLogsButton(TAG)]
    pressed = []

    async def callback(self, interaction):
        pressed.append((type(self), interaction.message.id))

    for button in buttons:
        monkeypatch.setattr(type(button), "callback", callback)
    client = discord.Client(intents=discord.Intents.none())
    client.db = day
    client.add_dynamic_items(*map(type, buttons))  # when the bot starts
    interaction = _interaction(day)
    interaction.client = client
    views = []

    async def send(*, view, **_kwargs):
        view.timeout = 0.02  # the ten minutes are nearly up
        client._connection.store_view(view, 7)  # as sending it does
        views.append(view)
        return Message()

    interaction.followup.send = send
    await cog.Legends.legends_day.callback(cog.Legends(NS(db=day)), interaction, None, None, 0)
    [view] = views
    assert isinstance(view, cog.AltSelectView) and await view.wait()  # timed out: on_timeout runs next
    await asyncio.sleep(0)
    for button in buttons:
        press(client, button, 999)  # on another message
    await asyncio.sleep(0)
    assert pressed == [(cog.DayCardToggle, 999), (cog.LegendLogsButton, 999)]


async def test_falls_back_to_the_text_embed(day, monkeypatch, caplog):
    async def trophy():
        return None

    def broken(**kwargs):
        raise RuntimeError("no fonts")

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", trophy)
    monkeypatch.setattr(cards, "render_legend_day", broken)
    with caplog.at_level(logging.ERROR):
        msg = await run_day(day)
    assert "file" not in msg
    embed = msg["embed"]
    assert embed.image.url is None
    expected = cog.E.day_embed(
        name="Amy",
        tag=TAG,
        day=DAY,
        stats=await cog.repo.day_stats(day, TAG, DAY),
        start=5000,
        end=5060,
        color=embed.color,
    )
    assert embed.to_dict() == expected.to_dict()  # the text embed, unchanged
    assert any("legend day card" in r.getMessage() for r in caplog.records)

    switch = _interaction(day)
    view = cog.AltSelectView(
        1, [(TAG, "Amy"), (ALT, "Bob")], lambda t: cog._day_reply(NS(db=day), t, DAY, None)
    )
    view.select._values = [ALT]
    await view._on_select(switch)
    [edit] = switch.response.edits
    assert edit["attachments"] == []  # the old image is removed
    assert edit["embed"].fields


async def test_icon_failures_fall_back_too(day, monkeypatch):
    async def offline():
        raise OSError("offline")

    monkeypatch.setattr(unit_icons, "fetch_trophy_icon", offline)
    msg = await run_day(day)
    assert "file" not in msg and msg["embed"].fields


# ------------------------------------------------------------------ the game's window


def _near(c, target, tolerance=14):
    return all(abs(a - b) <= tolerance for a, b in zip(c, target, strict=True))


def test_the_image_is_the_game_window_only():
    im = open_png(render([hit(40, stars=3)], [hit(-40, stars=3)])).convert("RGB")
    assert _near(im.getpixel((40, 4)), cards.GW_FRAME)  # the window's frame, no backdrop or band
    assert _near(im.getpixel((500, 2)), cards.GW_FRAME)
    tab = cards.GW_TAB_X0 + cards.GW_TAB_W / 2
    step = cards.GW_TAB_W + cards.GW_TAB_GAP
    assert _near(im.getpixel((round(tab + step), 14)), cards.GW_TAB_ACTIVE)  # Battle Log: 2nd tab
    for i in (0, 2, 3):
        assert _near(im.getpixel((round(tab + i * step) - 80, 14)), cards.GW_TAB)
    x0, y0, x1, y1 = cards.GW_CLOSE_BOX
    r, g, b = im.getpixel((round(x0 + 5), round((y0 + y1) / 2)))
    assert r > 170 and g < 90 and b < 90  # the red close button


def test_the_toggle_shows_the_current_view():
    day = open_png(render([hit(40, stars=3)])).convert("RGB")
    x0, y0, x1, y1 = cards.DAY_TOGGLE
    list_button = day.getpixel((round(x0 + (x1 - x0) / 4 - 14), round((y0 + y1) / 2 - 13)))
    assert _near(list_button, cards.GW_TOGGLE_ON_LIGHT, 30)  # the list view is highlighted
    assert _near(day.getpixel((round(x1 - 4), round((y0 + y1) / 2))), cards.GW_TOGGLE, 18)
    week = open_png(
        cards.render_ranked_week(player_name="Amy", trophies=975, cap=30, attacks=[hit(40, 3)], defenses=[])
    ).convert("RGB")
    gx = round(881 + 94 * 3 / 4 - 14)
    gy = round(cards.WEEK_BAND_Y + 32 - 13)
    assert _near(week.getpixel((gx, gy)), cards.GW_TOGGLE_ON_BAND_LIGHT, 30)  # the grid view is


def test_the_band_texture_stays_faint():
    """The banner's diamond lattice must blend into the maroon, never show as light lines."""
    im = open_png(render([hit(40, stars=3)], [hit(-40, stars=3)])).convert("RGB")
    x0, y0 = 560, cards.DAY_BAND[1] + 4
    area = im.crop((x0, round(y0), 960, round(y0 + 56)))
    colours = [c for _, c in area.getcolors(maxcolors=100_000)]
    assert max(max(c) for c in colours) < 150  # no light streaks on the dark maroon


def test_undrawable_symbols_keep_the_word_break():
    fonts = cards._game_fonts(14)
    if any(cards._has_glyph(f, "🔥") for f in fonts):
        pytest.skip("this host has a font that draws the emoji")
    assert cards._spaced("Go🔥Banana🔥(L)", 14) == "Go Banana (L)"
    assert cards._spaced("🔥🔥", 14) == ""
    cjk = any(cards._has_glyph(f, "戦") for f in fonts)  # without a CJK font, 戦 is a symbol too
    assert cards._spaced("戦Iron  Kettle", 14) == ("戦Iron Kettle" if cjk else "Iron Kettle")


async def test_past_day_shows_bod(db, monkeypatch):
    """A past day's card shows BOD (the day's start) on the right instead of the date again; an
    untracked start falls back to the previous day's end."""
    from types import SimpleNamespace

    from clashhero.cogs import legends as cog

    calls = []

    def fake_render(**kw):
        calls.append(kw)
        return b"\x89PNG fake"

    monkeypatch.setattr(cog.cards, "render_legend_day", fake_render)
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 8, 12, tzinfo=UTC))

    async def no_icon():
        return None

    monkeypatch.setattr(cog.unit_icons, "fetch_trophy_icon", no_icon)
    for day, start, end in (("2026-11-06", 4900, 4945), ("2026-11-07", 4945, 4961)):
        await db.execute(
            "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
            "VALUES ('#A', ?, 's', ?, ?)",
            (day, start, end),
        )
    bot = SimpleNamespace(db=db, coc=None)
    await cog._day_reply(bot, "#A", "2026-11-07", None)
    assert (calls[-1]["today"], calls[-1]["bod"], calls[-1]["eod"]) == (False, 4945, 4961)
    assert await cog._day_start(db, "#A", "2026-11-07", None) == 4945  # no start: the day before's end
    await cog._day_reply(bot, "#A", "2026-11-08", None)
    assert (calls[-1]["today"], calls[-1]["bod"]) == (True, None)  # today: "Total" on the right


def test_bod_rank_renders():
    """A past day with ranks on both sides: EOD (#rank) in the middle, BOD (#rank) on the right."""
    png = cards.render_legend_day(
        player_name="HeroHassett",
        day="2026-11-07",
        today=False,
        trophies=4961,
        cap=8,
        attacks=[],
        defenses=[],
        eod=4961,
        eod_rank=9013,
        bod=4945,
        bod_rank=8890,
    )
    without = cards.render_legend_day(
        player_name="HeroHassett", day="2026-11-07", today=False, trophies=4961, cap=8,
        attacks=[], defenses=[], eod=4961, eod_rank=9013, bod=4945,
    )  # fmt: skip
    assert png.startswith(b"\x89PNG") and png != without  # the rank is drawn
