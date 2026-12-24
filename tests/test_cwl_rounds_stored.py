"""CWL rounds the collector stores besides the war that's on: round 1 on its preparation day. The
collector runs coc.py's own war logic against the fake Clash API, and the real Logs cog decides what
gets posted."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_war_endings import CLAN, Bot, FakeAPI, War, posts  # noqa: F401

from clashhero.cogs import live as live_mod
from clashhero.cogs import logs as logs_mod
from clashhero.cogs.live import Live
from clashhero.cogs.summary import Summary
from clashhero.repos import cwl_bases, push_events
from clashhero.repos import war as war_repo
from clashhero.services import collector as collector_mod
from clashhero.services.collector import Collector
from clashhero.utils import seasons

PREP = datetime(2027, 1, 2, 9, tzinfo=UTC)  # round 1's preparation day starts
ROUND = timedelta(days=1, minutes=7)  # from one round's start to the next one's
HOUR = timedelta(hours=1)
POSTED = ("war_state", "cwl_attacks", "cwl_missed", "cwl_lineup_change")


def january() -> list[War]:
    """January's CWL. In every round Ann scores 2 stars and Bob 3; Cid never attacks."""
    rounds = []
    for r in range(1, 8):
        war = War(PREP + (r - 1) * ROUND, f"#O{r}", war_tag=f"#W{r}", flipped=r % 2 == 0)
        war.attack(war.start + 1 * HOUR, "#A1", "#Z1", 2)
        war.attack(war.start + 2 * HOUR, "#A2", "#Z2", 3)
        war.attack(war.start + 3 * HOUR, "#Z1", "#A1", 1)
        rounds.append(war)
    return rounds


@pytest.fixture
async def world(db, posts, monkeypatch):  # noqa: F811
    """A clan the bot has followed since December, in January's CWL. ``cycle`` runs the collector's
    war cycle at a time of that month, with every clock moved there, and posts what comes of it."""

    class Clock(datetime):
        at = PREP

        @classmethod
        def now(cls, tz=None):
            return cls.at

    for module in (collector_mod, logs_mod, war_repo):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(seasons, "utcnow", lambda: Clock.at)
    await db.add_guild_clan(1, CLAN)
    await db.execute("UPDATE guild_clans SET added_at = '2026-12-06 14:23:34'")
    for log_type in POSTED:
        await db.set_clan_log(1, CLAN, log_type, 99)
    api = FakeAPI(PREP)
    api.rounds = january()
    bot = Bot(db, api)
    out = NS(db=db, api=api, bot=bot, col=Collector(bot), posts=posts)

    async def cycle(at: datetime) -> None:
        Clock.at = api.now = at
        await out.col._poll_wars()
        await bot.settle()

    out.cycle = cycle
    return out


async def stored_rounds(db) -> list[tuple]:
    rows = await db.fetchall("SELECT war_tag, cwl_round, state FROM wars ORDER BY preparation_start")
    return [tuple(r) for r in rows]


async def lineup(db, war_tag: str, *, opponent=False) -> list[str]:
    war_id = await db.fetchval("SELECT id FROM wars WHERE war_tag = ?", (war_tag,))
    return [m["name"] for m in await war_repo.war_members(db, war_id, opponent=opponent)]


def headlines(posts) -> list[tuple[str, str]]:  # noqa: F811
    """What was posted: the log and the first words of the post."""
    return [(log_type, (e.description or "").split("\n")[0]) for log_type, e in posts]


# ------------------------------------------------------------------ round 1's preparation day


async def test_round_one_is_stored_on_its_preparation_day(world):
    await world.cycle(PREP + HOUR)
    assert await stored_rounds(world.db) == [("#W1", 1, "preparation")]
    assert await lineup(world.db, "#W1") == ["Ann", "Bob", "Cid"]
    assert await lineup(world.db, "#W1", opponent=True) == ["Zed", "Yul", "Xia"]


async def test_the_other_rounds_are_only_stored_once_they_start(world):
    """On round 1's battle day round 2 is in preparation: stored, it would hide the round that's on."""
    await world.cycle(PREP + HOUR)
    await world.cycle(PREP + ROUND + HOUR)
    assert await stored_rounds(world.db) == [("#W1", 1, "inWar")]


async def test_round_ones_preparation_and_battle_day_are_posted_once_each(world):
    for hours in (1, 2, 23):
        await world.cycle(PREP + hours * HOUR)
    begins = PREP + timedelta(days=1)
    for minutes in (1, 3, 5):
        await world.cycle(begins + timedelta(minutes=minutes))
    assert headlines(world.posts) == [
        ("war_state", "**Preparation day** · 3 vs 3"),
        ("war_state", "**Battle day** · 3 vs 3"),
    ]


async def test_battle_day_is_posted_when_it_begins_during_a_war_cycle(world):
    """The war poll still saw no war, and the look at the preparation right after it finds round 1 on
    battle day: that's the next war poll's to store and to announce."""
    await world.cycle(PREP + HOUR)
    world.posts.clear()
    begins = PREP + timedelta(days=1)
    world.api.now = begins + timedelta(minutes=1)
    await world.col._poll_cwl_preparation(CLAN)
    assert await stored_rounds(world.db) == [("#W1", 1, "preparation")]
    await world.cycle(begins + timedelta(minutes=3))
    assert headlines(world.posts) == [("war_state", "**Battle day** · 3 vs 3")]


async def test_a_player_taken_out_on_the_preparation_day_isnt_in_the_round(world):
    """Leaders can still change the lineup that day. Cid makes room for Dan, and an opponent changes
    too: neither of the two who left was in the round, so Cid didn't miss an attack."""
    one = world.api.rounds[0]
    await world.cycle(PREP + HOUR)
    one.ours[2], one.theirs[2] = ("#A4", "Dan", 13, 3), ("#Z4", "Wes", 13, 3)
    await world.cycle(PREP + 2 * HOUR)
    assert await lineup(world.db, "#W1") == ["Ann", "Bob", "Dan"]
    assert await lineup(world.db, "#W1", opponent=True) == ["Zed", "Yul", "Wes"]
    one.ours[2] = ("#A5", "Eve", 12, 3)  # changed again after the bot's last look that day
    await world.cycle(one.start + timedelta(minutes=1))
    assert await lineup(world.db, "#W1") == ["Ann", "Bob", "Eve"]
    await world.cycle(one.end + timedelta(minutes=2))
    [missed] = [e for log_type, e in world.posts if log_type == "cwl_missed"]
    assert "Eve" in str(missed.to_dict())
    assert "Cid" not in str(missed.to_dict()) and "Dan" not in str(missed.to_dict())
    records = await push_events.cwl_records(world.db, ["#A3", "#A4", "#A5"], ["2027-01"])
    assert {t: (r.rounds, r.missed) for t, r in records.items()} == {
        "#A3": (0, 0),
        "#A4": (0, 0),
        "#A5": (1, 1),
    }


@pytest.mark.parametrize("base_layouts", [False, True])
async def test_round_one_is_stored_once_the_regular_war_is_over(world, base_layouts):
    """A regular war can still be on when CWL starts. Stored then, round 1's preparation would hide
    it."""
    if base_layouts:  # these clans' CWL is looked up during a regular war too
        settings = await cwl_bases.get_settings(world.db, 1, CLAN)
        await cwl_bases.save_settings(world.db, 1, CLAN, replace(settings, enabled=True), by=1)
    regular = War(PREP - 42 * HOUR, "#R")  # ends 5 hours into round 1's preparation day
    world.api.war = regular
    await world.cycle(PREP + HOUR)
    assert await stored_rounds(world.db) == [(None, None, "inWar")]
    world.api.war, world.api.log = None, [regular]
    await world.cycle(PREP + 6 * HOUR)
    assert await stored_rounds(world.db) == [(None, None, "warEnded"), ("#W1", 1, "preparation")]


async def test_attacks_made_before_the_bots_first_look_at_battle_day_arent_posted(world):
    """The bot was down when round 1's battle day began: as in every other round, what was already
    attacked by then is stored, and isn't news."""
    await world.cycle(PREP + HOUR)
    one = world.api.rounds[0]
    await world.cycle(one.start + 2.5 * HOUR)
    assert await world.db.fetchval("SELECT COUNT(*) FROM war_attacks") == 2
    assert "cwl_attacks" not in [log_type for log_type, _ in world.posts]
    await world.cycle(one.start + 4 * HOUR)
    assert [log_type for log_type, _ in world.posts].count("cwl_attacks") == 1  # the one made since


async def test_a_first_round_whose_battle_day_the_bot_missed_posts_its_result_only(world):
    await world.cycle(PREP + HOUR)
    world.posts.clear()
    one = world.api.rounds[0]
    await world.cycle(one.end + HOUR)  # round 2 is on
    row = await world.db.fetchone("SELECT * FROM wars WHERE war_tag = '#W1'")
    assert (row["state"], row["result"], row["cwl_round"]) == ("warEnded", "win", 1)
    assert await world.db.fetchval("SELECT COUNT(*) FROM war_attacks WHERE war_id = ?", (row["id"],)) == 3
    logs = [log_type for log_type, _ in world.posts]
    assert "cwl_attacks" not in logs and logs.count("cwl_missed") == 1
    assert sum("Round 1 won" in first for _, first in headlines(world.posts)) == 1


async def test_the_war_pages_show_round_one_on_its_preparation_day(world):
    """/summary wars, the live messages and /caller, like /war current and the post in the log."""
    await world.cycle(PREP + HOUR)
    wars = await Summary(world.bot)._page_wars(1, [CLAN], {CLAN: "Us"}, None)
    assert "CWL round 1" in wars.description and "battle day starts" in wars.description
    for kind in ("war_embed", "cwl_embed"):
        board = await Live(world.bot).render(kind, CLAN)
        assert board.title == "CWL round 1 vs Clan O1" and "Preparation day" in board.description
    assert (await war_repo.current_war(world.db, CLAN))["state"] == "preparation"  # what /caller reads


async def test_the_live_messages_are_redrawn_on_round_ones_preparation_day(world, monkeypatch):
    drawn = []

    async def edit(bot, row, *, embeds, view=None):
        drawn.append((row["kind"], embeds[0].title))

    monkeypatch.setattr(live_mod, "update_live_message", edit)
    for kind in ("war_embed", "cwl_embed"):
        await world.db.upsert_live_message(1, kind, CLAN, 5, 6)
    await world.cycle(PREP + HOUR)
    live = Live(world.bot)
    for name, event in world.bot.events:
        if name == "clash_war_update":
            await live.on_clash_war_update(event)
    assert drawn == [("war_embed", "CWL round 1 vs Clan O1"), ("cwl_embed", "CWL round 1 vs Clan O1")]
