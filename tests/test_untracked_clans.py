"""A clan that no server has linked isn't read any more: what's stored of it are its members when it was
removed, or the few players who were seen moving there. Its pages ask the game. They show what's stored only
when the game can't be asked, and say so."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import coc
import pytest
from test_capital import interaction

from clashhero.cogs.capital import Capital
from clashhero.cogs.info import Info
from clashhero.utils.fmt import ts

CLAN = "#2LL"
SAVED = "2026-11-30T12:00:00+00:00"


def saved_from(at: str) -> str:
    """The words of /whois."""
    return f"-# The Clash of Clans API couldn't be reached. Saved data from {ts(at)}."


DOWN = [TimeoutError(), coc.Maintenance(NS(status=503, reason="down"), "maintenance")]


def member(tag: str, name: str, town_hall: int) -> NS:
    raw = {"leagueTier": {"name": "Legend League II"}}
    return NS(tag=tag, name=name, town_hall=town_hall, trophies=300, role="member", _raw_data=raw)


MEMBERS = [member("#P1", "Alice", 18), member("#P2", "Bob", 17)]


@pytest.fixture
async def stored(db):
    """One player the bot knows was in the clan, and a raid weekend from when it was tracked."""
    await seen_there(db, "#P9", "Carol", SAVED)
    await db.execute(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot) VALUES "
        "(?, '2026-11-27T07:00:00+00:00', '2026-11-30T07:00:00+00:00', 'ended', 1111)",
        (CLAN,),
    )


async def seen_there(db, tag: str, name: str, at: str) -> None:
    await db.execute(
        "INSERT INTO players (player_tag, name, town_hall, league, trophies, heroes_total, clan_tag, "
        "updated_at) VALUES (?, ?, 15, 'Unranked', 0, 300, ?, ?)",
        (tag, name, CLAN, at),
    )


class Game:
    """The Clash API with the clan as it is today, or ``down``."""

    def __init__(self, down: Exception | None = None):
        self.down, self.asked = down, 0

    def _ask(self):
        self.asked += 1
        if self.down is not None:
            raise self.down

    async def get_clan(self, tag):
        self._ask()
        return NS(name="Far Away", tag=tag, badge=None, members=MEMBERS)

    async def get_raid_log(self, tag, limit, **_):
        self._ask()
        weekend = NS(
            start_time=NS(time=datetime(2026, 12, 18, 7, tzinfo=UTC)),
            end_time=NS(time=datetime(2026, 12, 21, 7, tzinfo=UTC)),
            state="ended",
            total_loot=2222,
            attack_count=6,
            destroyed_district_count=3,
            offensive_reward=200,
            defensive_reward=100,
            members=[
                NS(
                    tag="#P1",
                    name="Alice",
                    attack_count=6,
                    attack_limit=5,
                    bonus_attack_limit=1,
                    capital_resources_looted=2222,
                )
            ],
        )
        return [weekend][:limit]


async def run(db, game: Game, command: str, *options, collector=None):
    """The embed a command answers with for the clan."""
    inter, bot = interaction(db, 1)
    bot.coc, bot.collector = game, collector
    cog = Capital(bot) if command == "raids" else Info(bot)
    await getattr(cog, command).callback(cog, inter, CLAN, *options)
    [reply] = inter.followup.sent
    return reply["embed"]


async def test_the_member_list_comes_from_the_game(db, stored):
    page = await run(db, Game(), "clan_members")
    assert page.title == "🏰 Members (2) · Town Hall" and page.author.name == f"Far Away ({CLAN})"
    assert "Alice" in page.description and "Carol" not in page.description


async def test_the_composition_comes_from_the_game(db, stored):
    page = await run(db, Game(), "clan_compo")
    assert page.footer.text == "2 members · average TH 17.50" and page.author.name == f"Far Away ({CLAN})"


async def test_the_raid_weekend_comes_from_the_game(db, stored):
    page = await run(db, Game(), "raids")
    assert "**2,222** Capital Gold looted" in page.description and "Alice" in page.description
    assert not page.fields  # who else is in the clan isn't known


@pytest.mark.parametrize("down", DOWN)
async def test_saved_members_are_shown_as_such_when_the_game_cant_be_asked(db, stored, down):
    for command in ("clan_members", "clan_compo"):
        page = await run(db, Game(down), command)
        assert page.description.startswith(f"{saved_from(SAVED)}\n"), command
        assert "Carol" in page.description or "**1**" in page.description
    heroes = await run(db, Game(down), "clan_members", NS(value="heroes"))
    assert "300  Carol" in heroes.description  # the bot knew more of her than the game tells


async def test_saved_members_dont_wait_minutes_for_the_game(db, stored, monkeypatch):
    class Silent(Game):
        async def get_clan(self, tag):
            await asyncio.sleep(180)  # coc.py goes on trying for that long

    monkeypatch.setattr("clashhero.cogs.info.ANSWER_SECONDS", 0.01)
    for command in ("clan_members", "clan_compo"):
        page = await asyncio.wait_for(run(db, Silent(), command), 2)
        assert page.description.startswith(f"{saved_from(SAVED)}\n"), command


async def test_a_dash_among_saved_join_dates_is_explained(db, stored):
    """No server has the clan, so there's no day since when it was tracked."""
    page = await run(db, Game(TimeoutError()), "clan_members", NS(value="join-date"))
    note = "-# —: joins are only seen in clans ClashHero tracks. Breaks shorter than a day don't count."
    assert page.description.endswith(f"     —  Carol\n```\n{note}")


async def test_saved_members_are_as_old_as_the_oldest_of_them(db, stored):
    """Somebody with a linked account is still read every day; the others aren't."""
    await seen_there(db, "#P8", "Dan", "2026-12-24T09:00:00+00:00")
    page = await run(db, Game(TimeoutError()), "clan_members")
    assert "Dan" in page.description and page.description.startswith(saved_from(SAVED))


async def test_a_saved_raid_weekend_is_shown_as_such_when_the_game_cant_be_asked(db, stored):
    page = await run(db, Game(TimeoutError()), "raids")
    assert page.description.startswith(saved_from("2026-11-30T07:00:00+00:00"))
    assert "**1,111** Capital Gold looted" in page.description
    assert not page.fields  # Carol may not have been a member


@pytest.mark.parametrize(
    ("command", "at"),
    [("clan_members", SAVED), ("clan_compo", SAVED), ("raids", "2026-11-30T07:00:00+00:00")],
)
async def test_during_maintenance_the_saved_line_only_says_from_when_it_is(db, stored, command, at):
    """The maintenance line above it already says that the game can't be asked."""
    maintenance = NS(in_maintenance=True, maintenance_since=None)
    page = await run(db, Game(TimeoutError()), command, collector=maintenance)
    lines = [page.author.name, *page.description.split("\n")]
    saved = lines.index(f"-# Saved data from {ts(at)}.")
    assert "Clash of Clans API maintenance" in lines[saved - 1]


async def test_a_weekend_that_was_saved_before_its_end_isnt_from_the_future(db, stored):
    """The clan was removed while it was raiding."""
    await db.execute("UPDATE raid_seasons SET state = 'ongoing'")
    page = await run(db, Game(TimeoutError()), "raids")
    assert page.description.startswith(saved_from("2026-11-27T07:00:00+00:00"))


@pytest.mark.parametrize("command", ["clan_members", "clan_compo", "raids"])
async def test_a_clan_that_is_gone_isnt_shown_from_the_records(db, stored, command):
    gone = coc.NotFound(NS(status=404, reason="notFound"), "notFound")
    with pytest.raises(coc.NotFound):
        await run(db, Game(gone), command)


@pytest.mark.parametrize("command", ["clan_members", "clan_compo", "raids"])
async def test_a_tracked_clans_pages_need_no_request(db, stored, command, monkeypatch):
    """Unless a Raid Weekend is on that the clan isn't in: a leader may just have started it."""
    monkeypatch.setattr("clashhero.cogs.capital.utcnow", lambda: datetime(2026, 12, 2, tzinfo=UTC))
    await db.add_guild_clan(2, CLAN)  # on another server
    game = Game()
    await run(db, game, command)
    assert not game.asked


async def test_a_clan_that_was_just_linked_is_read_from_the_game(db):
    """Its members are stored a moment later."""
    await db.add_guild_clan(1, CLAN)
    assert (await run(db, Game(), "clan_members")).title.startswith("🏰 Members (2)")


VIEWS = {"heroes": "Hero levels", "war-pref": "War preferences", "join-date": "Join dates"}


@pytest.mark.parametrize("view", VIEWS)
async def test_a_view_the_game_has_no_data_for_says_so_instead_of_listing_dashes(db, view):
    note = f"{VIEWS[view]} are only known for clans ClashHero tracks."
    assert (await run(db, Game(), "clan_members", NS(value=view))).description == note
    await db.add_guild_clan(1, CLAN)
    assert note not in (await run(db, Game(), "clan_members", NS(value=view))).description


@pytest.mark.parametrize("view", ["th", "trophies", "role"])
async def test_the_other_views_are_complete_for_every_clan(db, view):
    assert "-#" not in (await run(db, Game(), "clan_members", NS(value=view))).description
