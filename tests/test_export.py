import csv
import io
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from discord.app_commands import Choice
from test_info import seed_wars

from clashhero.cogs._info_embeds import rows_from, to_csv
from clashhero.cogs.export import EXPORTERS, Exports, export_missed, export_season, export_users
from clashhero.utils import seasons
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


async def exported(db, monkeypatch, kind, season):
    """What ``/export <kind> season:<season>`` answers on January 2, 2027: (the text, the file's name)."""
    monkeypatch.setattr(seasons, "utcnow", lambda: datetime(2027, 1, 2, tzinfo=UTC))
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


async def test_the_raid_export_says_which_weekends_are_in_it(db, monkeypatch):
    """A weekend belongs to the season it ends in, on a Monday two hours after a season may have ended."""
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', ?, '#A', 'Ann', 6, 6, 1)",
        [(f"{day}T07:00:00+00:00",) for day in ("2026-11-27", "2026-12-04", "2026-12-18", "2026-12-25")],
    )
    text, _ = await exported(db, monkeypatch, "capital", "previous")
    assert " · weekends Nov 27 – Dec 21 · **3** rows" in text
    text, _ = await exported(db, monkeypatch, "capital", "current")
    assert " · weekend Dec 25 – 28 · **1** rows" in text


async def test_all_exporters_run_on_empty_db(db):
    for kind, fn in EXPORTERS.items():
        name, data = await fn(db, ["#C"], WINDOW)
        assert name.endswith(".csv") and parse(data)[0], kind
