"""/legends armies: the image card of a legend day's armies, and its text fallback."""

import io
import logging
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest
from PIL import Image
from test_legend_not_followed import texts  # noqa: F401
from test_legend_week_totals import (
    BATTLES_MISSING,
    MAY_BE_MISSING,
    MON,
    NOW,
    TUE,
    add_day,
    add_player,
    full_log,
    joined_midweek,
    missed_on_tuesday,
    quiet,
)

from clashhero.cogs import _legend_embeds as E
from clashhero.cogs import legends as cog
from clashhero.repos import legends as repo
from clashhero.services import cards
from clashhero.services import icons as unit_icons

DAY = "2026-11-07"
TAG = "#2PQ8VLYC0"
SEASON = "2026-11-30"
DEFENSE = (
    "h0p10e32_14-1p16e16_48-2p7e4_19-7p4e57_53i1x64-1x147d1x53-1x98"
    "u2x1-2x58-5x7-3x28-1x23-4x5-5x80-1x97-2x12-1x135-1x82-1x6s1x10-3x35-1x120-2x2-1x5-1x9"
)
ATTACK = (
    "h1p9e17_48-2m1p16e34_4-6p17e49_43-7p4e52_60i1x188-1x63-1x76d1x2-1x70"
    "u6x57-1x63-5x65-8x8-2x10s3x109-2x98-1x9-2x120-1x5"
)


async def insert(db, kind, trophies, at, after, **battle):
    data = {
        "player_tag": TAG,
        "legend_day": DAY,
        "season_id": SEASON,
        "kind": kind,
        "trophies": trophies,
        "trophies_after": after,
        "occurred_at": at,
        **battle,
    }
    cols = ", ".join(data)
    await db.execute(
        f"INSERT INTO legend_events ({cols}) VALUES ({', '.join('?' * len(data))})", list(data.values())
    )


@pytest.fixture
async def day(db, monkeypatch):
    """Amy's legend day: two logged defenses with armies, one inferred, one auto-filled; one
    logged attack."""
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
        "VALUES ('#2PQ8VLYC0', 'Amy', 17, 5400, 'Legend I', '#C', 'x')"
    )
    await db.execute(
        "INSERT INTO legend_days (player_tag, legend_day, season_id, start_trophies, end_trophies) "
        "VALUES ('#2PQ8VLYC0', ?, ?, 5500, 5421)",
        (DAY, SEASON),
    )
    logged = dict(opponent_tag="#OPP", opponent_th=17, battle_type="legend")
    defense_1 = dict(opponent_name="ドラゴン使い", stars=3, destruction=100, army_share_code=DEFENSE)
    attack = dict(opponent_name="Zed", stars=3, destruction=100, army_share_code=ATTACK)
    defense_2 = dict(opponent_name="Raider", stars=1, destruction=63, army_share_code=ATTACK)
    await insert(db, "defense", -40, "2026-11-07T06:00:00+00:00", 5460, **defense_1, **logged)
    await insert(db, "attack", 40, "2026-11-07T07:00:00+00:00", 5500, **attack, **logged)
    await insert(db, "defense", -16, "2026-11-07T09:00:00+00:00", 5484, **defense_2, **logged)
    await insert(db, "defense", -24, "2026-11-07T12:00:00+00:00", 5460)  # inferred
    await insert(db, "defense", -39, "2026-11-08T04:59:59+00:00", 5421, battle_type="autofill")
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 7, 18, 0, tzinfo=UTC))
    return db


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class FakeResponse:
    def __init__(self):
        self.deferred = False

    async def defer(self, **kwargs):
        self.deferred = True


async def run(db, side=None, player=TAG, days_ago=0):
    bot = NS(db=db)
    interaction = NS(
        client=bot,
        guild_id=None,
        user=NS(id=1),
        response=FakeResponse(),
        followup=FakeFollowup(),
    )
    choice = {"defense": cog.SIDES[0], "attack": cog.SIDES[1]}.get(side)
    await cog.Legends.legends_armies.callback(cog.Legends(bot), interaction, player, None, days_ago, choice)
    assert interaction.response.deferred
    [msg] = interaction.followup.sent
    return msg


@pytest.fixture
def spy(monkeypatch):
    seen = {}

    async def fake_icons(names):
        seen["names"] = set(names)
        return {}

    real = cards.render_legend_armies

    def render(**kwargs):
        seen["render"] = kwargs
        return real(**kwargs)

    monkeypatch.setattr(unit_icons, "fetch_icons", fake_icons)
    monkeypatch.setattr(cards, "render_legend_armies", render)
    return seen


async def test_defenses_card_is_attached(day, spy):
    msg = await run(day)
    embed, file = msg["embed"], msg["file"]
    assert embed.image.url == "attachment://armies.png"
    assert file.filename == "armies.png"
    im = Image.open(io.BytesIO(file.fp.read()))
    assert im.format == "PNG" and im.width == 1000

    kw = spy["render"]
    assert (kw["kind"], kw["player_name"], kw["player_tag"], kw["day"]) == ("defense", "Amy", TAG, DAY)
    assert (kw["trophies"], kw["total"], kw["count"]) == (5421, -119, "4/8")
    battles = kw["battles"]
    assert im.height == cards.armies_card_height(battles)
    assert [(b.opponent, b.trophies, b.autofill) for b in battles] == [
        ("ドラゴン使い", -40, False),
        ("Raider", -16, False),
        (None, -24, False),
        (None, -39, True),
    ]
    assert [bool(b.army) for b in battles] == [True, True, False, False]
    assert battles[0].army.heroes[3].hero.name == "Dragon Duke"
    assert {"Barbarian King", "Super Yeti", "Revive Spell", "Dragon Duke", "Sky Wagon"} <= spy["names"]

    assert embed.title == f"Amy ({TAG})" and embed.url.endswith(TAG[1:])
    assert embed.description.split("\n") == [
        "🛡️ **Defense armies** · Legend day Nov\xa07",
        "🏆 **5,421** · **4/8** defenses · ▼ **-119**",  # the day's total with a red down arrow
    ]
    assert not embed.fields  # the battles are on the card
    assert embed.footer.text == "some battles inferred from trophy changes"


async def test_an_auto_defense_has_the_name_the_game_gives_it(day, spy, texts):  # noqa: F811
    """The day card and the season card call it that too."""
    await run(day)
    assert "Auto Defense" in texts and "filled in by the game, no battle was played" in texts


async def test_the_armies_card_has_the_tag_of_an_opponent_whose_name_shows_nothing(day, spy):
    async def picture(name):
        await day.execute("UPDATE legend_events SET opponent_name=? WHERE opponent_name IS NOT NULL", (name,))
        return (await run(day))["file"].fp.read()

    assert await picture("\u3164") == await picture("#OPP")


async def test_attacks_side(day, spy):
    msg = await run(day, side="attack")
    kw = spy["render"]
    assert (kw["kind"], kw["total"], kw["count"]) == ("attack", 40, "1/8")
    assert [b.opponent for b in kw["battles"]] == ["Zed"]
    assert spy["names"] == {*kw["battles"][0].army.names(), "res_trophy", "ui_cwl_star"}
    assert msg["embed"].title == f"Amy ({TAG})"
    assert msg["embed"].description.startswith("⚔️ **Attack armies** · Legend day Nov\xa07")
    assert msg["embed"].description.endswith("**1/8** attacks · ▲ **+40**")
    assert msg["file"].filename == "armies.png"


async def test_falls_back_to_text_when_the_card_fails(day, monkeypatch, caplog):
    async def no_icons(names):
        return {}

    def broken(**kwargs):
        raise RuntimeError("no fonts")

    monkeypatch.setattr(unit_icons, "fetch_icons", no_icons)
    monkeypatch.setattr(cards, "render_legend_armies", broken)
    with caplog.at_level(logging.ERROR):
        msg = await run(day)

    assert "file" not in msg
    embed = msg["embed"]
    assert embed.image.url is None
    [field] = embed.fields
    assert field.name == "Defenses"
    lines = field.value.split("\n")
    assert len(lines) == 4
    assert "★★★ 100% by ドラゴン使い TH17" in lines[0]
    assert lines[3] == "` -39` Auto Defense"
    assert any("armies card" in r.getMessage() for r in caplog.records)


async def test_icon_failures_also_fall_back_to_text(day, monkeypatch):
    async def offline(names):
        raise OSError("offline")

    monkeypatch.setattr(unit_icons, "fetch_icons", offline)
    msg = await run(day)
    assert "file" not in msg and msg["embed"].fields


async def test_a_day_without_battles(day, spy):
    await day.execute("DELETE FROM legend_events")
    msg = await run(day)
    kw = spy["render"]
    assert (kw["battles"], kw["trophies"], kw["total"]) == ([], 5421, 0)
    assert msg["file"].filename == "armies.png"


def test_side_choices():
    assert [(c.name, c.value) for c in cog.SIDES] == [("Defenses", "defense"), ("Attacks", "attack")]
    params = {p.name: p for p in cog.Legends.legends_armies.parameters}
    assert list(params) == ["player", "user", "day_offset", "side"]
    assert (
        params["day_offset"].max_value == 60
        and params["day_offset"].type is discord.AppCommandOptionType.integer
    )


def test_army_battles_and_text_embed():
    hits = [
        repo.Hit("defense", -30, "2026-11-07T06:00:00+00:00", None, "#OPP", None, 16, 2, 80, DEFENSE),
        repo.Hit("defense", -20),
    ]
    battles = cog.army_battles(hits)
    assert (battles[0].opponent, battles[0].opponent_tag) == (None, "#OPP")  # the card shows the tag
    assert battles[0].army.troops[0].name == "Archer" and battles[1].army is None
    e = E.armies_embed(name="Amy", tag=TAG, day=DAY, kind="defense", hits=[], cap=8, trophies=None)
    assert e.description == "🛡️ **Defense armies** · Legend day Nov\xa07\n**0/8** defenses"
    assert e.fields[0].value == "None recorded for this day." and e.footer.text is None


async def test_only_a_past_days_battles_have_the_time_of_day(day, spy, texts, monkeypatch):  # noqa: F811
    """After some weeks they all said "19d 3h ago". Today that's still what one wants to know."""
    await run(day)
    assert "12h 0m ago" in texts and "06:00 UTC" not in texts
    texts.clear()
    monkeypatch.setattr(cog, "_now", lambda: datetime(2026, 11, 8, 18, 0, tzinfo=UTC))
    await run(day, days_ago=1)
    assert "06:00 UTC" in texts and "ago" not in "".join(texts)


# ------------------------------------------------------------------ below Legend League I: the week

THIS_WEEK, LAST_WEEK = "Week of Dec\xa021 – Dec\xa028", "Week of Dec\xa014 – Dec\xa021"


@pytest.fixture
async def week(db, spy, monkeypatch):
    """Alice in Legend League II, on a Thursday: two attacks on Monday, an attack and a defense on Tuesday,
    nothing since. All of last week she attacked once."""
    await add_day(db, "2026-12-16", 0, 40, attacks=[40])
    await quiet(db, 17, 20, 40)
    await add_day(db, MON, 0, 80, attacks=[40, 40])
    await add_day(db, TUE, 80, 132, attacks=[40], defenses=[12])
    await quiet(db, 23, 24, 132)
    await add_player(db, 132)
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    return db


@pytest.mark.parametrize(
    ("side", "days_ago", "head", "totals"),
    [
        ("attack", 0, THIS_WEEK, "🏆 **132** · **3/30** attacks · ▲ **+120**"),
        ("defense", 0, THIS_WEEK, "🏆 **132** · **1/30** defenses · ▲ **+12**"),
        ("attack", 3, f"{THIS_WEEK} · through Dec\xa021", "🏆 **80** · **2/30** attacks · ▲ **+80**"),
        ("defense", 3, f"{THIS_WEEK} · through Dec\xa021", "🏆 **80** · **0/30** defenses"),
        ("attack", 4, LAST_WEEK, "🏆 **40** · **1/30** attacks · ▲ **+40**"),
        ("attack", 9, f"{LAST_WEEK} · through Dec\xa015", "— attacks"),  # nobody recorded those days
    ],
)
async def test_the_armies_of_a_week(week, spy, side, days_ago, head, totals):
    """There's no legend day below Legend League I. It showed one all the same, mostly an empty one."""
    embed = (await run(week, side, days_ago=days_ago))["embed"]
    icon, name = ("⚔️", "Attack") if side == "attack" else ("🛡️", "Defense")
    assert embed.description.split("\n") == [f"{icon} **{name} armies** · {head}", totals]
    drawn = spy["render"]
    on_card = f"🏆 **{drawn['trophies']}** · **{drawn['count']}** {side}s" if drawn["count"] else "— attacks"
    assert totals.startswith(on_card)


@pytest.mark.parametrize(("days_ago", "label"), [(0, "This Week"), (3, "This Week"), (4, "Week of Dec 14")])
async def test_the_button_to_the_whole_week_names_the_week(week, days_ago, label):
    """It said "Today" or "Dec 18", and opened the week. Under a day card it's This Week too."""
    first, *others = (await run(week, days_ago=days_ago))["view"].children
    assert first.item.label == label
    assert [b.item.label for b in others] == ["Season history", "Defense Armies", "Attack Armies"]


async def test_the_picture_names_the_week_too(week, spy, texts):  # noqa: F811
    await run(week, days_ago=2)
    assert "WEEK OF DEC 21 – DEC 28 · THROUGH DEC 22" in "".join(texts)
    assert "Tue 06:10 UTC · army not recorded" in texts  # one time of day could be any of seven


@pytest.mark.parametrize(
    ("days_ago", "when"), [(4, "for this week"), (3, "up to this day"), (9, "up to this day")]
)
async def test_no_armies_in_a_week(week, spy, texts, monkeypatch, days_ago, when):  # noqa: F811
    await run(week, days_ago=days_ago)
    assert f"No defenses recorded {when}" in texts
    monkeypatch.setattr(cards, "render_legend_armies", lambda **kw: 1 / 0)
    [field] = (await run(week, days_ago=days_ago))["embed"].fields
    assert field.value == f"None recorded {when}."


def test_the_command_says_how_to_see_older_armies():
    """The picture has room for the latest twelve of a week."""
    params = {p.name: p for p in cog.Legends.legends_armies.parameters}
    assert str(params["day_offset"].description).endswith("an earlier day shows older armies")


async def test_an_earlier_day_shows_a_weeks_older_armies(db, spy, texts, monkeypatch):  # noqa: F811
    """The list ends with that day, and has the latest twelve until then."""
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    await add_day(db, MON, 0, 90, attacks=[*range(1, 10)])
    await add_day(db, TUE, 90, 201, attacks=[*range(10, 17)])
    await quiet(db, 23, 24, 201)
    await add_player(db, 201)
    await run(db, "attack")
    assert "Showing the latest 12 of 16 attacks" in texts
    await run(db, "attack", days_ago=3)
    assert [b.trophies for b in spy["render"]["battles"]] == [*range(1, 10)]


async def test_battles_missing_from_the_week_are_mentioned(db, spy, monkeypatch):
    """As on /legends week. The totals said 16 attacks and 995 trophies, and nothing of the others."""
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    await joined_midweek(db)
    _, totals, note = (await run(db, "attack"))["embed"].description.split("\n")
    assert (totals, note) == ("🏆 **995** · **16/30** attacks · ▲ **+576**", BATTLES_MISSING)


@pytest.mark.parametrize(("days_ago", "missing"), [(0, True), (1, True), (2, True), (3, False)])
async def test_battles_that_were_missed_later_are_not(db, spy, monkeypatch, days_ago, missing):
    """Some of Tuesday's are missing, and none of Monday's."""
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    await missed_on_tuesday(db)
    embed = (await run(db, "attack", days_ago=days_ago))["embed"]
    assert embed.description.endswith(BATTLES_MISSING) == missing


async def test_a_week_that_may_miss_battles_says_so(db, spy, monkeypatch):
    monkeypatch.setattr(cog, "_now", lambda: NOW)
    await full_log(db, {"2026-12-20": 16})
    _, totals, note = (await run(db, "attack", days_ago=4))["embed"].description.split("\n")
    assert (totals, note) == ("**16/30** attacks · ▲ **+640**", MAY_BE_MISSING)
