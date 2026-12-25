from types import SimpleNamespace as NS

import pytest
from PIL import Image, ImageChops, ImageDraw
from test_cards import badge_png, open_png

from clashhero.cogs import info as info_mod
from clashhero.services import cards

MEADOW = (0, 0, 1, 11, 4, 2, 5, 10, 5, 7, 2, 2, 0, 0, 0, 0, 0, 0, 0, 23, 11, 9, 1, 0)


@pytest.mark.parametrize(
    ("top", "ticks"),
    [(23, [0, 10, 20, 30]), (4, [0, 1, 2, 3, 4]), (100, [0, 50, 100]), (7, [0, 2, 4, 6, 8]), (0, [0, 1])],
)
def test_nice_ticks(top, ticks):
    assert cards.nice_ticks(top) == ticks


def test_busiest_window_wraps_past_midnight():
    assert cards.busiest_window(MEADOW) == 19
    late = [0] * 24
    late[22], late[23], late[0] = 5, 5, 5
    assert cards.busiest_window(late) == 22


def test_activity_card_renders():
    plain = open_png(cards.render_activity(cards.ActivityCard("Meadow", "#2PPLLRRQ0", MEADOW, "UTC+00:00")))
    assert plain.size == (cards.WIDTH, cards.ACT_HEIGHT)
    badged = cards.render_activity(
        cards.ActivityCard("Meadow", "#2PPLLRRQ0", MEADOW, "UTC+00:00", badge=badge_png())
    )
    corner = (cards.WIDTH - 140, 20, cards.WIDTH, 140)  # where the badge goes
    assert plain.crop(corner).tobytes() != open_png(badged).convert(plain.mode).crop(corner).tobytes()
    empty = open_png(
        cards.render_activity(cards.ActivityCard("3 clans", "#A, #B, #C", (0,) * 24, "UTC-05:00"))
    )
    assert empty.size == plain.size


def tile(label="", value="", aside=None):
    """One of the three tiles, drawn alone."""
    canvas = Image.new("RGB", (cards._px(400), cards._px(cards.ACT_HEIGHT)), cards.BG)
    cards._activity_tile(canvas, ImageDraw.Draw(canvas, "RGBA"), 40, 301, label, value, aside)
    return canvas


def drawn(more, less):
    """Where one picture has something that the other hasn't: left, top, right, bottom."""
    return ImageChops.difference(more, less).getbbox()


@pytest.mark.parametrize(
    ("label", "value", "aside"),
    [
        ("ACTIONS", "123,456", "about 17,637 a day"),
        ("BUSIEST HOUR", "04:00", "12,345 actions"),
        ("BUSIEST 3 HOURS", "04:00–07:00", "99 actions"),
        ("BUSIEST 3 HOURS", "04:00–07:00", "10,183 actions"),
        ("BUSIEST 3 HOURS", "20:00–23:00", "123,456 actions"),
        ("BUSIEST 3 HOURS", "20:00–23:00", "1,234,567,890 actions"),  # too long at its usual size
    ],
)
def test_small_text_ends_the_label_line_inside_the_tile(label, value, aside):
    small = drawn(tile(label, value, aside), tile(label, value))
    label_end = drawn(tile(label), tile())[2]
    value_top = drawn(tile(value=value), tile())[1]
    assert label_end + cards._px(6) <= small[0]
    assert cards._px(40 + 301 - 18 - 2) <= small[2] <= cards._px(40 + 301 - 18)  # right-aligned
    assert small[3] <= value_top


async def test_activity_command_image(monkeypatch):
    class Db:
        async def get_clan_row(self, tag):
            return {"name": "Meadow", "badge_url": "https://api-assets.clashofclans.com/badges/x.png"}

    async def fake_badges(urls):
        return {u: badge_png() for u in urls}

    monkeypatch.setattr(cards, "fetch_badges", fake_badges)
    cog = NS(db=Db())
    image = await info_mod.Info._activity_image(cog, ["#2PPLLRRQ0"], list(MEADOW), "UTC+00:00")
    assert image.filename == "clan-activity.png"
    assert open_png(image.fp.read()).size == (cards.WIDTH, cards.ACT_HEIGHT)


def test_activity_days_counts_only_tracked_days():
    from datetime import UTC, datetime

    from clashhero.cogs._info_embeds import activity_days

    now = datetime(2026, 11, 8, 22, tzinfo=UTC)
    assert activity_days([("2026-11-06T22", 3), ("2026-11-08T19", 5)], now) == 2
    assert activity_days([("2026-11-08T21", 1)], now) == 1
    assert activity_days([("2026-10-01T00", 1)], now) == 7
    assert activity_days([], now) == 7
