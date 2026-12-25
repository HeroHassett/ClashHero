import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from PIL import Image, ImageChops, ImageDraw
from test_cards import badge_png, hard_to_read, open_png
from test_info import command_interaction, info_cog

from clashhero.cogs import info as info_mod
from clashhero.cogs._info_embeds import activity_histogram
from clashhero.repos import stats
from clashhero.services import cards

CLAN = "#2CC"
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
    plain = open_png(cards.render_activity(cards.ActivityCard("Meadow", ("#2PPLLRRQ0",), MEADOW, "UTC")))
    assert plain.size == (cards.WIDTH, cards.ACT_HEIGHT)
    badged = cards.render_activity(
        cards.ActivityCard("Meadow", ("#2PPLLRRQ0",), MEADOW, "UTC", badge=badge_png())
    )
    corner = (cards.WIDTH - 140, 20, cards.WIDTH, 140)  # where the badge goes
    assert plain.crop(corner).tobytes() != open_png(badged).convert(plain.mode).crop(corner).tobytes()
    empty = open_png(
        cards.render_activity(cards.ActivityCard("3 clans", ("A", "B", "C"), (0,) * 24, "UTC-05:00"))
    )
    assert empty.size == plain.size


def test_the_small_text_can_be_read(monkeypatch):
    card = cards.ActivityCard("Meadow", ("#2PP",), MEADOW, "UTC")
    assert hard_to_read(monkeypatch, lambda: cards.render_activity(card)) == ""


NOTHING = "No activity recorded in the last 7 days."


def test_without_activity_the_card_says_so_in_place_of_the_chart(monkeypatch):
    """It was an empty chart from 0 to 1."""
    texts, draw_text = [], ImageDraw.ImageDraw.text
    monkeypatch.setattr(
        ImageDraw.ImageDraw,
        "text",
        lambda self, xy, s, *a, **k: texts.append(s) or draw_text(self, xy, s, *a, **k),
    )
    cards.render_activity(cards.ActivityCard("Meadow", ("#2PP",), MEADOW, "UTC"))
    assert NOTHING not in texts and {"00:00", "21:00", "30"} <= set(texts)
    texts.clear()
    cards.render_activity(cards.ActivityCard("Meadow", ("#2PP",), (0,) * 24, "UTC"))
    assert NOTHING in texts and not {"00:00", "21:00", "1"} & set(texts)


@pytest.mark.parametrize(("times", "says"), [(1, None), (3, None), (4, "about 1 a day")])
def test_a_few_times_a_week_isnt_about_0_a_day(times, says):
    card = cards.ActivityCard("Meadow", ("#2PP",), (times, *[0] * 23), "UTC")
    assert cards.activity_tiles(card)[0] == ("ACTIVITY", str(times), says)


def test_the_tiles_name_the_zone_of_their_hours():
    late = [0] * 24
    late[22], late[23], late[0] = 1200, 34, 1
    assert cards.activity_tiles(cards.ActivityCard("Meadow", ("#2PP",), tuple(late), "UTC", days=5)) == [
        ("ACTIVITY", "1,235", "about 247 a day"),
        ("BUSIEST HOUR", "22:00 UTC", "1,200"),
        ("BUSIEST 3 HOURS", "22:00–01:00 UTC", "1,235"),
    ]
    nothing = cards.activity_tiles(cards.ActivityCard("Meadow", ("#2PP",), (0,) * 24, "UTC"))
    assert [(value, aside) for _, value, aside in nothing] == [("0", None), ("—", None), ("—", None)]


@pytest.mark.parametrize(
    ("clans", "says"),
    [
        (["#2PPLLRRQ0"], "#2PPLLRRQ0 · last 7 days"),
        (["Meadow", "Harbor"], "Meadow, Harbor · last 7 days"),
        (["Meadow", "Harbor", "Night Watch", "Echo"], "Meadow, Harbor, Night Watch and 1 more · last 7 days"),
        (["W" * 15] * 12, "… and 9 more · last 7 days"),
    ],
)
def test_the_line_under_the_title_always_ends_with_the_days(clans, says):
    """Tags and days shared one line that was cut at its end."""
    card = cards.ActivityCard("Clans", tuple(clans), MEADOW, "UTC")
    room = cards._px(700)
    runs = cards._activity_clans(card, room)
    assert "".join(text for text, _ in runs).endswith(says)
    assert cards._runs_width(runs) <= room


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
        ("ACTIVITY", "123,456", "about 17,637 a day"),
        ("BUSIEST HOUR", "04:00 UTC", "12,345"),
        ("BUSIEST 3 HOURS", "04:00–07:00 UTC", "99"),
        ("BUSIEST 3 HOURS", "20:00–23:00 UTC", "123,456"),
        ("BUSIEST 3 HOURS", "20:00–23:00 UTC", "1,234,567,890,123,456"),  # too long at its usual size
    ],
)
def test_small_text_ends_the_label_line_inside_the_tile(label, value, aside):
    small = drawn(tile(label, value, aside), tile(label, value))
    label_end = drawn(tile(label), tile())[2]
    value_top = drawn(tile(value=value), tile())[1]
    assert label_end + cards._px(6) <= small[0]
    assert cards._px(40 + 301 - 18 - 2) <= small[2] <= cards._px(40 + 301 - 18)  # right-aligned
    assert small[3] <= value_top


@pytest.mark.parametrize("zone", ["UTC", "UTC+05:30", "UTC-10:00"])
def test_the_hours_with_their_zone_stay_inside_the_tile(zone):
    assert drawn(tile(value=f"20:00–23:00 {zone}"), tile())[2] <= cards._px(40 + 301 - 18)


# ------------------------------------------------------------------ /clan activity


async def acted(db, *hours: datetime) -> None:
    """A member of the clan was seen active once in each of these hours."""
    await db.execute(
        "INSERT OR IGNORE INTO players (player_tag, name, clan_tag, updated_at) "
        "VALUES ('#2PP', 'Alice', ?, 'x')",
        (CLAN,),
    )
    await db.executemany(
        "INSERT INTO activity (player_tag, hour, clan_tag, count) VALUES ('#2PP', ?, ?, 1)",
        [(at.strftime("%Y-%m-%dT%H"), CLAN) for at in hours],
    )


@pytest.mark.parametrize("minute", [0, 25, 59])
async def test_every_hour_of_the_day_counts_on_seven_days(db, minute):
    """The running hour was counted on an eighth, so it always looked like the busiest."""
    now = datetime(2026, 12, 9, 15, minute, 30, tzinfo=UTC)
    await acted(db, *(now - timedelta(hours=h) for h in range(9 * 24)))
    assert activity_histogram(await stats.activity_week(db, [CLAN], now)) == [7] * 24


async def test_a_clan_that_was_just_added_has_its_first_bar(db):
    now = datetime(2026, 12, 9, 15, 10, tzinfo=UTC)
    await acted(db, now)
    assert await stats.activity_week(db, [CLAN], now) == [("2026-12-09T15", 1)]
    await acted(db, now - timedelta(hours=1))
    assert await stats.activity_week(db, [CLAN], now) == [("2026-12-09T14", 1)]


@pytest.fixture
def drawings(monkeypatch) -> list[cards.ActivityCard]:
    """The cards that /clan activity has drawn."""
    drawn = []
    monkeypatch.setattr(cards, "render_activity", lambda card: drawn.append(card) or b"png")
    return drawn


async def linked(db, tag: str, days: float) -> int:
    """The clan was linked to the server so many days ago: when (Unix time)."""
    at = datetime.now(UTC) - timedelta(days=days)
    await db.add_guild_clan(1, tag)
    await db.execute("UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?", (at.isoformat(), tag))
    return int(at.timestamp())


async def activity(db, clan=None, collector=None) -> dict:
    """What /clan activity answers with in a server that has had a clan for a month."""
    if not await db.get_guild_clans(1):
        await linked(db, CLAN, 30)
    cog = info_cog(db)
    cog.bot.collector = collector
    interaction, sent = command_interaction(db)
    interaction.guild_id = 1
    await cog.clan_activity.callback(cog, interaction, clan)
    return sent[0]


async def late_evening(db) -> None:
    """The clan is active from 23:00 to 2:00 UTC."""
    midnight = datetime.now(UTC).replace(hour=0, minute=0) - timedelta(days=1)
    await acted(db, *(midnight + timedelta(hours=h) for h in (-1, 0, 1)))


def busiest(text: str) -> tuple[int, int]:
    """The first of the busiest three hours for UTC, and how long they are."""
    [(start, end)] = re.findall(r"^⏱️ Busiest for you: <t:(\d+):t> to <t:(\d+):t>$", text, re.M)
    assert int(start) % 3600 == 0
    return int(start) % 86400 // 3600, (int(end) - int(start)) // 3600


@pytest.mark.parametrize("offset", [0, 60, 330, -210, -480])
async def test_the_busiest_hours_are_told_in_the_readers_own_time(db, drawings, offset):
    """Whatever zone the hours of the picture are in."""
    await late_evening(db)
    await db.set_guild_setting(1, "timezone_offset_min", offset)
    answer = await activity(db)
    [picture] = answer["files"]
    assert busiest(answer["content"]) == (23, 3) and picture.filename == "clan-activity.png"
    [card] = drawings
    assert cards.busiest_window(card.buckets) == (23 + offset // 60) % 24


@pytest.mark.parametrize(("offset", "zone"), [(0, "UTC"), (330, "UTC+05:30"), (-210, "UTC-03:30")])
async def test_the_picture_names_the_zone_of_its_hours(db, drawings, offset, zone):
    await db.set_guild_setting(1, "timezone_offset_min", offset)
    await activity(db)
    assert drawings[0].tz == zone


async def test_the_activity_answer_says_what_is_counted_and_when(db, drawings):
    answer = await activity(db)
    counted = "-# Activity: how often ClashHero saw a member donate, attack or upgrade"
    assert re.fullmatch(rf"{counted} · Updated <t:\d+:R>", answer["content"])


@pytest.mark.parametrize("active", [True, False])
async def test_a_clan_linked_this_week_says_since_when_it_is_counted(db, drawings, active):
    """The picture of a new clan is empty, or has less than a week."""
    if active:
        await late_evening(db)
    at = await linked(db, CLAN, 3)
    line = f"-# Counted since <t:{at}:D>, when ClashHero started tracking this clan."
    lines = (await activity(db))["content"].split("\n")
    assert lines[-2] == line and lines[-1].startswith("-# Activity: ")
    assert len(lines) == 2 + active
    await linked(db, CLAN, 8)
    assert "since" not in (await activity(db))["content"]


async def test_of_several_clans_the_new_ones_are_named(db, drawings):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2VV', 'Harbor', 'x')")
    await linked(db, CLAN, 30)
    at = await linked(db, "#2VV", 2)
    assert f"-# Harbor: counted since <t:{at}:D>\n" in (await activity(db))["content"]


async def test_the_activity_picture_comes_with_the_maintenance_notice(db, drawings):
    await late_evening(db)
    answer = await activity(db, collector=NS(in_maintenance=True, maintenance_since=None))
    notice, line, _ = answer["content"].split("\n")
    assert notice.startswith("-# 🛠️ Clash of Clans API maintenance") and busiest(line) == (23, 3)


async def test_the_activity_of_several_clans_has_their_names(db, drawings):
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, 'Meadow', 'x')", (CLAN,))
    await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES ('#2VV', '\u200b', 'x')")
    await activity(db)
    await linked(db, "#2VV", 30)
    await activity(db)
    one, both = drawings
    assert (one.title, one.clans) == ("Meadow", (CLAN,))
    assert (both.title, both.clans) == ("2 clans", ("Meadow", "#2VV"))  # a name that shows nothing
    assert both.tags == (CLAN, "#2VV")  # for a name that no font here can draw


async def test_the_activity_without_a_picture_has_the_same_lines(db, monkeypatch):
    def broken(card):
        raise OSError

    monkeypatch.setattr(cards, "render_activity", broken)
    at = await linked(db, CLAN, 3)
    since = f"-# Counted since <t:{at}:D>, when ClashHero started tracking this clan."
    embed = (await activity(db))["embed"]
    assert embed.description == f"{NOTHING}\n{since}"
    await late_evening(db)
    embed = (await activity(db))["embed"]
    assert busiest(embed.description) == (23, 3) and "\n23:00 ███" in embed.description
    assert embed.description.endswith(f"```\n{since}")
    assert embed.footer.text == (
        "Last 2 days, hours in UTC · Activity: how often ClashHero saw a member donate, attack or upgrade"
    )


async def test_activity_command_image(monkeypatch):
    class Db:
        async def get_clan_row(self, tag):
            return {"name": "Meadow", "badge_url": "https://api-assets.clashofclans.com/badges/x.png"}

    async def fake_badges(urls):
        return {u: badge_png() for u in urls}

    monkeypatch.setattr(cards, "fetch_badges", fake_badges)
    cog = NS(db=Db())
    image = await info_mod.Info._activity_image(cog, ["#2PPLLRRQ0"], list(MEADOW), "UTC")
    assert image.filename == "clan-activity.png"
    assert open_png(image.fp.read()).size == (cards.WIDTH, cards.ACT_HEIGHT)


def test_activity_days_counts_only_tracked_days():
    from clashhero.cogs._info_embeds import activity_days

    now = datetime(2026, 11, 8, 22, tzinfo=UTC)
    assert activity_days([("2026-11-06T22", 3), ("2026-11-08T19", 5)], now) == 2
    assert activity_days([("2026-11-08T21", 1)], now) == 1
    assert activity_days([("2026-10-01T00", 1)], now) == 7
    assert activity_days([], now) == 7
