import csv
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from discord.app_commands import Choice
from test_info import seed_wars

from clashhero.cogs._info_embeds import rows_from
from clashhero.cogs.export import (
    EXPORTERS,
    Exports,
    export_missed,
    export_season,
    export_users,
    export_wars,
)
from clashhero.utils import seasons
from clashhero.utils.csv_file import to_csv
from clashhero.utils.seasons import Window

WINDOW = Window("2026-11-30", datetime(2026, 11, 2, 5, tzinfo=UTC), datetime(2026, 11, 30, 5, tzinfo=UTC))


def parse(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


def test_to_csv_handles_none_and_unicode():
    data = to_csv(["a", "b"], [[1, None], ["名前", "x,y"]])
    assert parse(data) == [["a", "b"], ["1", ""], ["名前", "x,y"]]
    assert rows_from([{"a": 1, "b": 2}], ["b"]) == [[2]]


async def test_export_season(db):
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) VALUES (?, '#A', '#C', 50)",
        (WINDOW.id,),
    )
    name, data = await export_season(db, ["#C"], WINDOW)
    rows = parse(data)
    assert name == f"season-{WINDOW.id}.csv"
    assert rows[0][:3] == ["season", "clan_tag", "player_tag"]
    assert rows[1][:3] == [WINDOW.id, "#C", "#A"] and rows[1][5] == "50"


async def test_export_missed(db):
    await seed_wars(db)
    _, data = await export_missed(db, ["#C"], WINDOW)
    rows = parse(data)
    assert len(rows) == 3 and rows[0][-1] == "missed"


async def test_export_users(db):
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#A', 'Ann', '#C', 'x')"
    )
    await db.link_player("#A", 42)
    await db.link_player("#Z", 42)  # alt outside the clan still included
    _, data = await export_users(db, ["#C"], WINDOW, lambda uid: "ann#0")
    rows = parse(data)
    assert [r[2] for r in rows[1:]] == ["#A", "#Z"] and rows[1][1] == "ann#0"


async def exported(db, monkeypatch, kind, season, now=datetime(2027, 1, 2, tzinfo=UTC)):
    """What ``/export <kind> season:<season>`` answers (on January 2, 2027): (the text, the file's name)."""
    monkeypatch.setattr(seasons, "utcnow", lambda: now)
    await db.add_guild_clan(1, "#C")
    sent = []

    async def defer(**kwargs):
        pass

    async def send(text, *, file, **kwargs):
        sent.append((text, file.filename))

    interaction = NS(
        client=NS(db=db), guild_id=1, guild=None, response=NS(defer=defer), followup=NS(send=send)
    )
    await Exports(NS(db=db))._run(interaction, kind, None, Choice(name=season, value=season))
    return sent[0]


@pytest.mark.parametrize(
    "kind, file",
    [
        ("season", "season"),
        ("wars", "wars"),
        ("attacks", "attacks"),
        ("missed", "missed-attacks"),
        ("capital", "capital-raids"),
    ],
)
async def test_an_export_says_which_season_it_is(db, monkeypatch, kind, file):
    text, name = await exported(db, monkeypatch, kind, "current")
    assert " · Dec 28 – Jan 25, 2027 · " in text and name == f"{file}-2026-12-28.csv"
    text, name = await exported(db, monkeypatch, kind, "previous")
    assert " · Nov 30 – Dec 28, 2026 · " in text and name == f"{file}-2026-11-30.csv"


async def add_war(db, opponent, state="warEnded", result=None):
    await db.execute(
        "INSERT INTO wars (clan_tag, opponent_name, war_type, state, result, attacks_per_member, "
        "preparation_start, end_time) VALUES ('#C', ?, 'random', ?, ?, 2, ?, 'x')",
        (opponent, state, result, f"2026-12-{10 + len(opponent)}T08:00:00+00:00"),
    )


async def test_the_wars_export_marks_a_war_whose_end_the_bot_didnt_see(db):
    """Its score is only the last one the bot saw, as the pages say too."""
    await add_war(db, "Won", result="win")
    await add_war(db, "Unseen")
    await add_war(db, "OnNow", state="inWar")
    december = Window("2026-11-30", utc(2026, 11, 30, 5), utc(2026, 12, 28, 5))
    header, *rows = parse((await export_wars(db, ["#C"], december))[1])
    assert header[-2:] == ["result", "note"]
    assert {r[header.index("opponent_name")]: r[-2:] for r in rows} == {
        "Won": ["win", ""],
        "Unseen": ["", "The bot didn't see the end: this is the last score it saw."],
        "OnNow": ["", ""],
    }


async def test_the_missed_attacks_export_says_how_many_wars_arent_in_it(db, monkeypatch):
    await add_war(db, "Won", result="win")
    await add_war(db, "OnNow", state="inWar")
    text, _ = await exported(db, monkeypatch, "missed", "previous")
    assert text == "Missed war attacks in the season · Nov 30 – Dec 28, 2026 · **0** rows"
    await add_war(db, "Unseen")
    text, _ = await exported(db, monkeypatch, "missed", "previous")
    assert text.split("\n")[1] == (
        "⚠️ **1** more finished war isn't counted: "
        "the bot didn't see every attack there, so it can't tell who missed."
    )


async def test_the_clan_games_export_says_which_month_it_is(db, monkeypatch):
    text, name = await exported(db, monkeypatch, "clangames", "current")
    assert text == "Clan Games points · December 2026 · **0** rows" and name == "clan-games-2026-12.csv"
    text, name = await exported(db, monkeypatch, "clangames", "previous")
    assert text == "Clan Games points · November 2026 · **0** rows" and name == "clan-games-2026-11.csv"


async def raided(db, *days):
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', ?, '#A', 'Ann', 6, 6, 1)",
        [(f"{day}T07:00:00+00:00",) for day in days],
    )


async def test_the_raid_export_says_which_weekends_are_in_it(db, monkeypatch):
    await raided(db, "2026-11-27", "2026-12-04", "2026-12-18", "2026-12-25", "2027-01-01")
    text, _ = await exported(db, monkeypatch, "capital", "previous")
    assert " · weekends Dec 4 – 28 · **3** rows" in text
    text, _ = await exported(db, monkeypatch, "capital", "current")
    assert " · weekend Jan 1 – 4 · **1** row" in text and "rows" not in text


async def test_a_running_weekend_is_in_the_export_at_the_end_of_a_season_too(db, monkeypatch):
    await raided(db, "2026-12-25")  # it ends two hours after the season
    text, _ = await exported(db, monkeypatch, "capital", "current", datetime(2026, 12, 27, tzinfo=UTC))
    assert " · weekend Dec 25 – 28 · **1** row" in text


async def test_all_exporters_run_on_empty_db(db):
    for kind, fn in EXPORTERS.items():
        name, data = await fn(db, ["#C"], WINDOW)
        assert name.endswith(".csv") and parse(data)[0], kind


# ------------------------------------------------------------------ /export cwl


async def add_cwl(db, first_battle, rounds=7, *, clan="#C", state="warEnded"):
    """A CWL of ``clan`` whose round 1 battle day starts at ``first_battle``: Ann attacks once a round."""
    for n in range(rounds):
        prep = first_battle + timedelta(days=n - 1)
        war_id = await db.execute(
            "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, cwl_round, "
            "state, team_size, attacks_per_member, preparation_start) "
            "VALUES (?, '#O', 'Opp', 'cwl', ?, ?, ?, 15, 1, ?)",
            (clan, f"{first_battle:%Y-%m}", n + 1, state, prep.isoformat()),
        )
        await db.execute(
            "INSERT INTO war_members (war_id, player_tag, name, town_hall, map_position, is_opponent) "
            "VALUES (?, '#A', 'Ann', 17, 1, 0)",
            (war_id,),
        )
        if state != "preparation":
            await db.execute(
                "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
                "destruction, is_fresh, new_stars, attacker_th, defender_th, is_opponent, seen_at) "
                "VALUES (?, 1, '#A', '#X', 3, 100.0, 1, 3, 17, 17, 0, 'x')",
                (war_id,),
            )


async def cwl_export(db, monkeypatch, now, choice=None):
    """/export cwl run at ``now``: (what it says, the file's name, the rounds in it)."""
    monkeypatch.setattr(seasons, "utcnow", lambda: now)
    sent = []

    async def defer(**kwargs):
        pass

    async def send(content, **kwargs):
        sent.append((content, kwargs["file"]))

    bot = NS(db=db)
    interaction = NS(client=bot, guild_id=1, guild=None, response=NS(defer=defer), followup=NS(send=send))
    season = Choice(name="?", value=choice) if choice else None
    await Exports.cmd_cwl.callback(Exports(bot), interaction, None, season)
    [(text, file)] = sent
    header, *rows = parse(file.fp.read())
    return text, file.filename, [r[header.index("cwl_round")] for r in rows]


def utc(*when):
    return datetime(*when, tzinfo=UTC)


SEVEN = ["1", "2", "3", "4", "5", "6", "7"]


@pytest.mark.parametrize("now", [utc(2026, 12, 24, 12), utc(2026, 12, 28, 6), utc(2027, 1, 1, 0, 1)])
async def test_cwl_export_is_the_latest_cwl_until_the_next_one_starts(db, monkeypatch, now):
    await db.add_guild_clan(1, "#C")
    await add_cwl(db, utc(2026, 11, 3, 8))
    await add_cwl(db, utc(2026, 12, 4, 8))
    december = ("CWL attacks of December 2026 · **7** rows", "cwl-attacks-2026-12.csv", SEVEN)
    november = ("CWL attacks of November 2026 · **7** rows", "cwl-attacks-2026-11.csv", SEVEN)
    assert await cwl_export(db, monkeypatch, now) == december
    assert await cwl_export(db, monkeypatch, now, "current") == december
    assert await cwl_export(db, monkeypatch, now, "previous") == november


async def test_cwl_export_moves_on_with_round_ones_battle_day(db, monkeypatch):
    await db.add_guild_clan(1, "#C")
    await add_cwl(db, utc(2026, 12, 4, 8))
    await add_cwl(db, utc(2027, 1, 4, 8), rounds=1, state="preparation")
    _, name, rounds = await cwl_export(db, monkeypatch, utc(2027, 1, 3, 12))
    assert (name, rounds) == ("cwl-attacks-2026-12.csv", SEVEN)  # nobody can attack yet
    await db.execute("DELETE FROM wars WHERE state = 'preparation'")
    await add_cwl(db, utc(2027, 1, 4, 8), rounds=1, state="inWar")
    _, name, rounds = await cwl_export(db, monkeypatch, utc(2027, 1, 4, 12))
    assert (name, rounds) == ("cwl-attacks-2027-01.csv", ["1"])
    _, name, rounds = await cwl_export(db, monkeypatch, utc(2027, 1, 4, 12), "previous")
    assert (name, rounds) == ("cwl-attacks-2026-12.csv", SEVEN)


async def test_cwl_export_keeps_a_cwl_whole_when_the_season_ends_during_it(db, monkeypatch):
    await db.add_guild_clan(1, "#C")
    await add_cwl(db, utc(2027, 8, 4, 8))  # a 28-day season ends on August 9, 05:00
    _, name, rounds = await cwl_export(db, monkeypatch, utc(2027, 8, 11, 12))
    assert (name, rounds) == ("cwl-attacks-2027-08.csv", SEVEN)


async def test_cwl_export_without_a_cwl_is_empty(db, monkeypatch):
    await db.add_guild_clan(1, "#C")
    now = utc(2026, 12, 24, 12)
    empty = ("CWL attacks of December 2026 · **0** rows", "cwl-attacks-2026-12.csv", [])
    assert await cwl_export(db, monkeypatch, now) == empty
    await add_cwl(db, utc(2026, 12, 4, 8))
    before = ("CWL attacks of November 2026 · **0** rows", "cwl-attacks-2026-11.csv", [])
    assert await cwl_export(db, monkeypatch, now, "previous") == before
