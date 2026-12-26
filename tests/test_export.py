import csv
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from typing import NamedTuple

import discord
import pytest
from discord.app_commands import Choice
from test_info import seed_wars
from test_roster_flows import FakeGuild, FakeMember

from clashhero.cogs import _war_embeds
from clashhero.cogs._base import picked_line
from clashhero.cogs._war_embeds import RESULT_WORDS
from clashhero.cogs.export import (
    EXPORTERS,
    Exports,
    export_missed,
    export_season,
    export_users,
    export_wars,
    member_names,
)
from clashhero.constants import DEFAULT_EMBED_COLOR
from clashhero.utils import seasons
from clashhero.utils.csv_file import csv_time, to_csv
from clashhero.utils.fmt import ts
from clashhero.utils.seasons import Window
from clashhero.utils.style import SUCCESS

WINDOW = Window("2026-11-30", datetime(2026, 11, 2, 5, tzinfo=UTC), datetime(2026, 11, 30, 5, tzinfo=UTC))


def parse(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


def test_to_csv_handles_none_and_unicode():
    data = to_csv(["a", "b"], [[1, None], ["名前", "x,y"]])
    assert parse(data) == [["a", "b"], ["1", ""], ["名前", "x,y"]]


def test_a_long_number_keeps_its_last_digits_in_a_spreadsheet():
    """Excel keeps 15 of them, and a Discord id has up to 19."""
    ids = [710000000000007001, 10**15, 10**15 - 1, 5327, -5, 90.87]
    shown = ["'710000000000007001", "'1000000000000000", "999999999999999", "5327", "-5", "90.87"]
    assert parse(to_csv(list("abcdef"), [ids]))[1] == shown


def test_one_time_that_cant_be_read_doesnt_cost_the_whole_file():
    stored = ["2026-12-25T06:52:10+01:00", "2026-12-25 05:52:10", None, "", "soon"]
    assert [csv_time(at) for at in stored] == ["2026-12-25 05:52", "2026-12-25 05:52", None, None, "soon"]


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
    assert [r[rows[0].index("missed")] for r in rows] == ["missed", "1", "2"]


async def test_export_users(db):
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, updated_at) VALUES ('#A', 'Ann', '#C', 'x')"
    )
    await db.link_player("#A", 42)
    await db.link_player("#Z", 42)  # alt outside the clan still included
    await db.store_player_row("#B", {"name": "Bob", "clan_tag": "#C"}, "x")
    await db.link_player("#B", 43)
    _, data = await export_users(db, ["#C"], WINDOW, {42: "ann#0"})  # 43 isn't in the server
    assert [r[:3] for r in parse(data)[1:]] == [["42", "ann#0", "#A"], ["42", "ann#0", "#Z"]]


def utc(*when):
    return datetime(*when, tzinfo=UTC)


ALPHA, BETA = "#2PP", "#9QQ"  # two clans of a server
ELSEWHERE = "#8RR"  # one it doesn't have
ALICE, BOB = "#P0Y2", "#P0Y8"
CHRISTMAS, NEW_YEAR = utc(2026, 12, 25, 12), utc(2027, 1, 2)
SEASON = "Season Nov 30 – Dec 28, 2026"


class Answer(NamedTuple):
    embed: discord.Embed
    file: str | None  # its name
    header: list[str]
    rows: list[dict[str, str]]  # what the file holds, by the headings of its columns

    @property
    def text(self) -> str:
        return self.embed.description

    def column(self, name: str) -> list[str]:
        return [r[name] for r in self.rows]


@pytest.fixture
def export(db, monkeypatch):
    """``/export <kind>`` with a choice of its season (or CWL, or Clan Games), at a time."""

    async def run(kind, choice=None, *, clans=None, now=CHRISTMAS, outsiders=(), **bot) -> Answer:
        for module in (seasons, _war_embeds):
            monkeypatch.setattr(module, "utcnow", lambda: now)
        sent = []

        async def defer(**kwargs):
            assert kwargs == {"ephemeral": True}

        async def send(*, embed, file=None, ephemeral):
            assert ephemeral
            sent.append((embed, file))

        client = NS(db=db, **bot)
        guild = FakeGuild(without=outsiders)
        interaction = NS(
            client=client, guild_id=1, guild=guild, response=NS(defer=defer), followup=NS(send=send)
        )
        when = "games" if kind == "clangames" else "season"
        picked = {when: Choice(name="?", value=choice)} if choice else {}
        command = Exports.export.get_command(kind)
        await command.callback(Exports(client), interaction, clans=clans, **picked)
        [(embed, file)] = sent
        header, *rows = parse(file.fp.read()) if file else [[]]
        name = file.filename if file else None
        return Answer(embed, name, header, [dict(zip(header, r, strict=True)) for r in rows])

    return run


async def link(db, tag, name=None, added="2026-01-05 12:00:00"):
    """Link a clan to the server (without a ``name`` the game hasn't been asked for it yet)."""
    await db.add_guild_clan(1, tag)
    await db.execute("UPDATE guild_clans SET added_at = ? WHERE clan_tag = ?", (added, tag))
    if name:
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))


async def play(db, clan, player=ALICE, name="Alice", *, now_in="", games="2026-12"):
    """What a player of ``clan`` did in December: something for every file. ``now_in``: the clan they are
    in today (``clan``, unless it's given)."""
    await db.execute(
        "INSERT INTO players (player_tag, name, clan_tag, clan_role, war_opted_in, last_seen, updated_at) "
        "VALUES (?, ?, ?, 'admin', 1, '2026-12-25T05:52:45.263808+00:00', 'x')",
        (player, name, clan if now_in == "" else now_in),
    )
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) "
        "VALUES ('2026-11-30', ?, ?, 50)",
        (player, clan),
    )
    for n, (war_type, attacks_each) in enumerate([("random", 2), ("cwl", 1), ("cwl", 1)], 1):
        start, attacked = f"2026-12-0{n}T08:00:00+00:00", n < 3
        war = await db.execute(
            "INSERT INTO wars (clan_tag, opponent_tag, opponent_name, war_type, cwl_season, cwl_round, "
            "attacks_per_member, preparation_start, end_time, clan_attacks, "
            "state, result, clan_destruction, opponent_destruction) "
            "VALUES (?, '#0', 'Foe', ?, '2026-12', ?, ?, ?, ?, ?, 'warEnded', 'win', 90.86666666666666, 100)",
            (clan, war_type, n, attacks_each, start, start, int(attacked)),
        )
        await db.executemany(
            "INSERT INTO war_members (war_id, player_tag, name, is_opponent) VALUES (?, ?, ?, ?)",
            [(war, player, name, 0), (war, "#0V", "Foe", 1)],
        )
        if attacked:
            await db.execute(
                "INSERT INTO war_attacks (war_id, attack_order, attacker_tag, defender_tag, stars, "
                "destruction, is_fresh, is_opponent, seen_at) VALUES (?, 1, ?, '#0V', 2, 87.0, 1, 0, 'x')",
                (war, player),
            )
    await db.execute(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES (?, '2026-12-04T07:00:00+00:00', ?, ?, 6, 6, 1)",
        (clan, player, name),
    )
    await db.execute(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, ?, 4000, '2026-12-24T09:08:07.123456+00:00')",
        (games, player, clan),
    )
    await db.link_player(player, 710000000000007001)


# ------------------------------------------------------------------ what the files say


@pytest.mark.parametrize(
    "kind, table, column, stored, shown",
    [
        ("members", "players", "clan_role", "leader", "Leader"),
        ("members", "players", "clan_role", "coLeader", "Co-Leader"),
        ("members", "players", "clan_role", "admin", "Elder"),
        ("members", "players", "clan_role", "member", "Member"),
        ("members", "players", "war_opted_in", 1, "yes"),
        ("members", "players", "war_opted_in", 0, "no"),
        ("members", "players", "war_opted_in", None, ""),
        ("members", "players", "last_seen", "2026-12-25T05:52:45.263808+00:00", "2026-12-25 05:52"),
        ("members", "players", "last_seen", None, ""),
        ("wars", "wars", "war_type", "random", "Regular war"),
        ("wars", "wars", "war_type", "friendly", "Friendly war"),
        ("wars", "wars", "war_type", "cwl", "CWL"),
        ("wars", "wars", "state", "preparation", "Preparation"),
        ("wars", "wars", "state", "inWar", "Battle day"),
        ("wars", "wars", "state", "warEnded", "Ended"),
        ("wars", "wars", "result", "win", RESULT_WORDS["win"]),
        ("wars", "wars", "result", "lose", RESULT_WORDS["lose"]),
        ("wars", "wars", "result", "tie", RESULT_WORDS["tie"]),
        ("wars", "wars", "result", None, ""),
        ("wars", "wars", "clan_destruction", 90.86666666666666, "90.87"),
        ("wars", "wars", "opponent_destruction", 100.0, "100"),
        ("wars", "wars", "end_time", "2026-12-12T07:59:11+00:00", "2026-12-12 07:59"),
        ("attacks", "war_attacks", "is_fresh", 1, "yes"),
        ("attacks", "war_attacks", "is_fresh", 0, "no"),
        ("attacks", "war_attacks", "destruction", 87.0, "87"),
        ("attacks", "wars", "war_type", "random", "Regular war"),
        ("missed", "wars", "war_type", "random", "Regular war"),
        ("missed", "wars", "end_time", "2026-12-12T07:59:11+00:00", "2026-12-12 07:59"),
        ("capital", "raid_members", "start_time", "2026-12-04T07:00:00+00:00", "2026-12-04 07:00"),
        ("clangames", "clan_games_points", "updated_at", "2026-12-24T09:08:07+00:00", "2026-12-24 09:08"),
        ("users", "player_links", "is_default", 1, "yes"),
        ("users", "player_links", "verified", 0, "no"),
        ("users", "player_links", "linked_at", "2026-12-24 09:08:07", "2026-12-24 09:08"),
    ],
)
async def test_a_file_shows_what_the_pages_show(db, export, kind, table, column, stored, shown):
    await link(db, ALPHA)
    await play(db, ALPHA)
    await db.execute(f"UPDATE {table} SET {column} = ?", (stored,))
    assert set((await export(kind)).column(column)) == {shown}


@pytest.mark.parametrize("kind", EXPORTERS)
async def test_no_file_shows_the_games_internal_words(db, export, kind):
    await link(db, ALPHA)
    await play(db, ALPHA)
    cells = {cell for row in (await export(kind)).rows for cell in row.values()}
    assert not cells & {"admin", "coLeader", "random", "cwl", "warEnded", "inWar", "win", "lose", "tie"}
    assert not [cell for cell in cells if "+00:00" in cell or "666" in cell]


LAST_COLUMNS = {
    "members": ["last_seen", "clan_name"],
    "wars": ["note", "clan_name"],
    "users": ["linked_at", "clan_name"],
}


@pytest.mark.parametrize("kind", EXPORTERS)
async def test_every_file_names_the_clan_behind_the_columns_it_had(db, export, kind):
    """A formula that counts the columns goes on working."""
    await link(db, ALPHA, "Alpha")
    await link(db, BETA, "Beta")
    await play(db, ALPHA)
    await play(db, BETA, BOB, "Bob")
    file = await export(kind)
    assert file.header[-2:] == LAST_COLUMNS.get(kind, ["clan_name", "in_clan_now"])
    assert {(r["clan_tag"], r["clan_name"]) for r in file.rows} == {(ALPHA, "Alpha"), (BETA, "Beta")}


async def test_a_clan_without_a_known_name_leaves_its_cell_empty(db, export):
    """The accounts of one person can be in clans the bot doesn't follow."""
    await link(db, ALPHA, "Alpha")
    await play(db, ALPHA)
    await play(db, ELSEWHERE, BOB, "Bob")
    file = await export("users")
    names = {r["name"]: (r["clan_tag"], r["clan_name"]) for r in file.rows}
    assert names == {"Alice": (ALPHA, "Alpha"), "Bob": (ELSEWHERE, "")}


async def test_the_file_of_linked_accounts_only_has_people_of_the_server(db, export):
    """Any server can add any clan, and links count in every server."""
    await link(db, ALPHA)
    for tag, name, user in ((ALICE, "Alice", 7), (BOB, "Bob", 98), ("#P0Y9", "Cat", 99), ("#P0YC", "Di", 99)):
        await db.store_player_row(tag, {"name": name, "clan_tag": ALPHA}, "x")
        await db.link_player(tag, user)
    everybody = await export("users")
    assert sorted(everybody.column("discord_name")) == ["user7", "user98", "user99", "user99"]
    assert "Not named" not in everybody.text
    file = await export("users", outsiders=[99])
    assert [(r["discord_user_id"], r["name"]) for r in file.rows] == [("7", "Alice"), ("98", "Bob")]
    head = "✅ **Linked accounts** · **2** rows\n-# Times in UTC"
    assert file.text == f"{head}\n-# Not named: 1 person who isn't in this server"
    file = await export("users", outsiders=[98, 99])
    assert file.text.endswith("\n-# Not named: 2 people who aren't in this server")
    nobody = await export("users", outsiders=[7, 98, 99])
    assert (nobody.file, nobody.text) == (
        None,
        f"{NOTHING['users']}\n-# Not named: 3 people who aren't in this server",
    )


async def test_a_name_comes_from_discord_while_the_member_list_isnt_complete(monkeypatch):
    monkeypatch.setattr(FakeGuild, "chunked", False)
    guild = FakeGuild(without=[8])
    monkeypatch.setattr(guild, "get_member", {7: FakeMember(7)}.get)

    async def fetch(uid):
        if uid in guild.without:
            raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Member")
        return FakeMember(uid)

    monkeypatch.setattr(guild, "fetch_member", fetch)
    assert await member_names(guild, [7, 8, 9]) == {7: "user7", 9: "user9"}


@pytest.mark.parametrize("now_in, still", [(ALPHA, "yes"), (BETA, "no"), (ELSEWHERE, "no"), (None, "no")])
@pytest.mark.parametrize("kind", ["season", "attacks", "cwl", "missed", "capital", "clangames"])
async def test_a_file_says_who_is_still_in_the_clan(db, export, kind, now_in, still):
    """BETA is a sister clan: what was done for ALPHA was done by somebody who isn't there any more."""
    await link(db, ALPHA, "Alpha")
    await link(db, BETA, "Beta")
    await play(db, ALPHA, now_in=now_in)
    await play(db, BETA, BOB, "Bob")
    rows = (await export(kind)).rows
    assert {(r["clan_tag"], r["in_clan_now"]) for r in rows} == {(ALPHA, still), (BETA, "yes")}


async def test_a_player_who_went_to_a_sister_clan_is_still_in_that_one(db, export):
    """The file of the season has a row for each of the two clans."""
    await link(db, ALPHA, "Alpha")
    await link(db, BETA, "Beta")
    await play(db, ALPHA, now_in=BETA)
    await db.execute(
        "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations) "
        "VALUES ('2026-11-30', ?, ?, 7)",
        (ALICE, BETA),
    )
    rows = (await export("season")).rows
    assert {r["clan_tag"]: (r["name"], r["in_clan_now"]) for r in rows} == {
        ALPHA: ("Alice", "no"),
        BETA: ("Alice", "yes"),
    }


# ------------------------------------------------------------------ what the answer says


@pytest.mark.parametrize(
    "kind, text, file",
    [
        ("members", "✅ **Current members** · **1** row\n-# Times in UTC", "members"),
        ("season", f"✅ **Member stats** · **1** row\n-# {SEASON}", "season-2026-11-30"),
        ("wars", f"✅ **Wars** · **3** rows\n-# {SEASON} · times in UTC", "wars-2026-11-30"),
        ("attacks", f"✅ **War attacks** · **2** rows\n-# {SEASON} · times in UTC", "attacks-2026-11-30"),
        ("cwl", "✅ **CWL attacks** · **1** row\n-# December 2026 · times in UTC", "cwl-attacks-2026-12"),
        (
            "missed",
            f"✅ **Missed war attacks** · **2** rows\n-# {SEASON} · times in UTC",
            "missed-attacks-2026-11-30",
        ),
        (
            "capital",
            "✅ **Raid Weekends** · **1** row\n-# Weekend Dec 4 – 7 · times in UTC",
            "capital-raids-2026-11-30",
        ),
        (
            "clangames",
            "✅ **Clan Games points** · **1** row\n-# December 2026 · times in UTC",
            "clan-games-2026-12",
        ),
        ("users", "✅ **Linked accounts** · **1** row\n-# Times in UTC", "users"),
    ],
)
async def test_the_answer_says_what_is_in_the_file(db, export, kind, text, file):
    await link(db, ALPHA)
    await play(db, ALPHA)
    answer = await export(kind)
    assert (answer.text, answer.file, answer.embed.color) == (text, f"{file}.csv", SUCCESS)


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
async def test_an_export_is_of_the_season_that_was_picked(db, export, kind, file):
    await link(db, ALPHA)
    await play(db, ALPHA)
    assert (await export(kind, "current")).file == f"{file}-2026-11-30.csv"
    answer = await export(kind, "previous", now=NEW_YEAR)
    assert answer.file == f"{file}-2026-11-30.csv"
    assert kind == "capital" or f"-# {SEASON}" in answer.text


MANY = {f"#{n}": f"Clan {n}" for n in range(20)}


@pytest.mark.parametrize(
    "tags, names, line",
    [
        ([ALPHA, BETA], {ALPHA: "Alpha", BETA: "Beta"}, ""),  # all of them
        ([ALPHA], {ALPHA: "Alpha", BETA: "Beta"}, ""),  # it stands on top, with its badge
        ([BETA, ALPHA], {ALPHA: "Al*ha", BETA: None, ELSEWHERE: "Gamma"}, f"**{BETA}** and **Al\\*ha**\n"),
        ([ALPHA, ELSEWHERE], {ALPHA: "Alpha", BETA: "Beta"}, f"**Alpha** and **{ELSEWHERE}**\n"),
        ([*MANY][:14], MANY, ", ".join(f"**Clan {n}**" for n in range(12)) + " and 2 more\n"),
    ],
)
def test_some_of_a_servers_clans_are_named_in_one_line(tags, names, line):
    assert picked_line(tags, names) == line


async def three_clans(db):
    await link(db, ALPHA, "Alpha")
    await link(db, BETA, "Beta *2*")
    await link(db, "#QQ8", "Gamma")
    await play(db, ALPHA)


async def test_the_answer_shows_the_clan_that_was_picked(db, export):
    await three_clans(db)
    await db.execute("UPDATE clans SET badge_url = 'https://badges.test/' || substr(clan_tag, 2)")
    answer = await export("members", clans=ALPHA)
    author = answer.embed.author
    assert (author.name, author.icon_url) == ("Alpha", "https://badges.test/2PP")
    assert answer.text.startswith("✅ **Current members**")


async def test_the_answer_names_the_clans_that_were_picked(db, export):
    await three_clans(db)
    answer = await export("members", clans=f"{BETA} {ALPHA}")
    assert answer.text.split("\n")[:2] == [
        "**Beta \\*2\\*** and **Alpha**",
        "✅ **Current members** · **1** row",
    ]
    assert answer.embed.author.name is None and answer.file == "members.csv"


@pytest.mark.parametrize("clans", [None, f"{ALPHA} {BETA} #QQ8"])
async def test_the_answer_for_all_clans_names_none(db, export, clans):
    await three_clans(db)
    answer = await export("members", clans=clans)
    assert answer.text.startswith("✅ ") and answer.embed.author.name is None


@pytest.mark.parametrize("clans", [None, ALPHA])
async def test_a_server_with_one_clan_knows_which_it_is(db, export, clans):
    await link(db, ALPHA, "Alpha")
    await play(db, ALPHA)
    answer = await export("members", clans=clans)
    assert answer.embed.author.name is None and answer.file == "members.csv"


@pytest.mark.parametrize(
    "name, file",
    [
        ("Alpha", "Alpha-members.csv"),
        ("A/B: Clan?", "A-B- Clan-members.csv"),
        ("Clan\u202evsc", "Clanvsc-members.csv"),  # it would hide the file's ending
        ("///", "#2PP-members.csv"),  # nothing is left of it: its tag stands in
        ("\u3164", "#2PP-members.csv"),  # shows nothing
    ],
)
async def test_the_file_of_one_clan_has_its_name(db, export, name, file):
    await link(db, ALPHA, name)
    await link(db, BETA, "Beta")
    await play(db, ALPHA)
    assert (await export("members", clans=ALPHA)).file == file


@pytest.mark.parametrize("clans", [ALPHA, f"{ALPHA} {BETA}"])
async def test_the_answer_names_the_clans_while_the_api_is_down(db, export, clans):
    await three_clans(db)
    down = NS(in_maintenance=True, maintenance_since=None)
    answer = await export("members", clans=clans, collector=down)
    assert "API maintenance" in answer.embed.author.name
    assert "Alpha" in f"{answer.text}{answer.embed.footer.text}"


# ------------------------------------------------------------------ since when it's counted

ADDED = utc(2026, 12, 10, 12)
SINCE = f"counted since {ts(ADDED, 'D')}, when ClashHero started tracking this clan."


@pytest.mark.parametrize(
    "kind, lines",
    [
        ("season", [f"-# C{SINCE[1:]}", "-# Donations cover the whole season."]),
        ("wars", [f"-# Regular and friendly wars {SINCE}"]),
        ("attacks", [f"-# Regular and friendly wars {SINCE}"]),
        ("missed", [f"-# Regular and friendly wars {SINCE}"]),
        ("members", []),
        ("cwl", []),
        ("capital", []),
        ("clangames", []),
        ("users", []),
    ],
)
async def test_an_export_says_since_when_a_new_clan_is_counted(db, export, kind, lines):
    await link(db, ALPHA, added="2026-12-10 12:00:00")
    await play(db, ALPHA)
    assert (await export(kind)).text.split("\n")[2:] == lines


async def test_the_clan_games_export_says_since_when_a_new_clan_is_counted(db, export):
    await link(db, ALPHA, added="2026-12-23 12:00:00")
    await play(db, ALPHA)
    assert (await export("clangames")).text.split("\n")[2:] == [
        f"-# Counted since {ts(utc(2026, 12, 23, 12), 'D')}, when ClashHero started tracking this clan."
    ]


async def test_an_answer_about_many_new_clans_isnt_too_long_for_discord(db, export):
    for n in range(1, 21):
        for hour in range(10):
            await link(db, f"#{n}Q{hour}", f"Long Clan Name {hour}", added=f"2026-12-{n:02d} 0{hour}:00:00")
    await play(db, "#1Q0")
    answer = await export("wars", now=utc(2026, 12, 25, 12))
    assert 3900 < len(answer.text) <= 4096 and answer.text.endswith(" …")
    assert answer.text.startswith("✅ **Wars** · **3** rows\n")


async def test_an_export_from_before_a_clan_was_added_says_that_its_missing(db, export):
    await link(db, ALPHA, added="2027-01-01 12:00:00")
    answer = await export("season", "previous", now=NEW_YEAR)
    assert answer.text == (
        "No member stats recorded in the season Nov 30 – Dec 28, 2026.\n"
        f"-# ClashHero started tracking this clan on {ts(utc(2027, 1, 1, 12), 'D')}, after that season."
    )


# ------------------------------------------------------------------ nothing to export


NOTHING = {
    "members": "No members recorded yet.",
    "season": "No member stats recorded since the season started on Dec 28.",
    "wars": "No wars recorded since the season started on Dec 28.",
    "attacks": "No war attacks recorded since the season started on Dec 28.",
    "cwl": "No CWL attacks recorded for January 2027.",
    "missed": "No finished wars recorded this season (wars started since Dec 28).",
    "capital": "No Raid Weekend recorded since the season started on Dec 28.",
    "clangames": "No Clan Games points recorded for December 2026.",
    "users": "No clan member is linked to anybody in this server yet.",
}


@pytest.mark.parametrize("kind", EXPORTERS)
async def test_without_anything_to_export_there_is_no_file(db, export, kind):
    await link(db, ALPHA)
    answer = await export(kind, now=NEW_YEAR)
    assert (answer.text, answer.file) == (NOTHING[kind], None)
    assert answer.embed.color == discord.Color(DEFAULT_EMBED_COLOR)


LAST_SEASON = "\nPick **Last season** under `season` for the one before."


@pytest.mark.parametrize("kind", ["season", "wars", "attacks", "missed", "capital"])
async def test_an_empty_season_points_to_the_one_before(db, export, kind):
    await link(db, ALPHA)
    await play(db, ALPHA)
    assert (await export(kind, now=NEW_YEAR)).text == NOTHING[kind] + LAST_SEASON
    assert (await export(kind, "current", now=NEW_YEAR)).text == NOTHING[
        kind
    ]  # somebody who knows the option


async def test_an_empty_export_names_the_clans_that_were_picked(db, export):
    await three_clans(db)
    assert (await export("wars", "current", clans=BETA)).embed.author.name == "Beta *2*"
    answer = await export("wars", "current", clans=f"{BETA} #QQ8")
    assert answer.text.split("\n")[0] == "**Beta \\*2\\*** and **Gamma**"


async def add_war(db, opponent, state="warEnded", result=None):
    await db.execute(
        "INSERT INTO wars (clan_tag, opponent_name, war_type, state, result, attacks_per_member, "
        "preparation_start, end_time) VALUES ('#C', ?, 'random', ?, ?, 2, ?, '2026-12-20T08:00:00+00:00')",
        (opponent, state, result, f"2026-12-{10 + len(opponent)}T08:00:00+00:00"),
    )


async def test_the_wars_export_marks_a_war_whose_end_the_bot_didnt_see(db):
    """Its score is only the last one the bot saw, as the pages say too."""
    await add_war(db, "Won", result="win")
    await add_war(db, "Unseen")
    await add_war(db, "OnNow", state="inWar")
    december = Window("2026-11-30", utc(2026, 11, 30, 5), utc(2026, 12, 28, 5))
    header, *rows = parse((await export_wars(db, ["#C"], december))[1])
    result = header.index("result")
    assert header[result + 1] == "note"
    assert {r[header.index("opponent_name")]: r[result : result + 2] for r in rows} == {
        "Won": [RESULT_WORDS["win"], ""],
        "Unseen": ["", "The bot didn't see the end: this is the last score it saw."],
        "OnNow": ["", ""],
    }


async def test_the_missed_attacks_export_says_how_many_wars_arent_in_it(db, export):
    await link(db, "#C")
    await add_war(db, "Won", result="win")
    await add_war(db, "Unseen")
    nobody = (
        "No missed attacks in **1** finished war in the season Nov 30 – Dec 28, 2026.\n"
        "⚠️ **1** more finished war isn't counted: "
        "the bot didn't see every attack there, so it can't tell who missed."
    )
    answer = await export("missed", "previous", now=NEW_YEAR)
    assert answer.text.endswith(nobody) and answer.file is None
    await play(db, "#C")
    lines = (await export("missed", "previous", now=NEW_YEAR)).text.split("\n")
    assert lines[0] == "✅ **Missed war attacks** · **2** rows" and lines[2] == nobody.split("\n")[1]


async def test_the_missed_attacks_export_says_when_it_cant_tell(db, export):
    await link(db, "#C")
    await add_war(db, "Unseen")
    answer = await export("missed", "previous", now=NEW_YEAR)
    assert answer.file is None and answer.text == (
        "⚠️ The bot didn't see every attack in **1** finished war in the season Nov 30 – Dec 28, 2026, "
        "so it can't tell who missed."
    )


async def raided(db, *days):
    await db.executemany(
        "INSERT INTO raid_members (clan_tag, start_time, player_tag, name, attacks, attack_limit, loot) "
        "VALUES ('#C', ?, '#A', 'Ann', 6, 6, 1)",
        [(f"{day}T07:00:00+00:00",) for day in days],
    )


async def test_the_raid_export_says_which_weekends_are_in_it(db, export):
    await link(db, "#C")
    await raided(db, "2026-11-27", "2026-12-04", "2026-12-18", "2026-12-25", "2027-01-01")
    answer = await export("capital", "previous", now=NEW_YEAR)
    assert answer.text == "✅ **Raid Weekends** · **3** rows\n-# Weekends Dec 4 – 28 · times in UTC"
    answer = await export("capital", "current", now=NEW_YEAR)
    assert answer.text == "✅ **Raid Weekends** · **1** row\n-# Weekend Jan 1 – 4 · times in UTC"


async def test_a_running_weekend_is_in_the_export_at_the_end_of_a_season_too(db, export):
    await link(db, "#C")
    await raided(db, "2026-12-25")  # it ends two hours after the season
    answer = await export("capital", now=utc(2026, 12, 27))
    assert "-# Weekend Dec 25 – 28 · times in UTC" in answer.text


async def test_the_clan_games_export_says_which_month_it_is(db, export):
    await link(db, ALPHA)
    await play(db, ALPHA, games="2026-11")
    answer = await export("clangames", "previous", now=NEW_YEAR)
    assert "-# November 2026 · times in UTC" in answer.text and answer.file == "clan-games-2026-11.csv"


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


SEVEN = ["1", "2", "3", "4", "5", "6", "7"]


async def cwl_export(export, now, choice=None):
    """/export cwl run at ``now``: (which CWL it says it is, the file's name, the rounds in it)."""
    answer = await export("cwl", choice, now=now)
    small = answer.text.split("\n")[1]
    return small.removeprefix("-# ").split(" · ")[0], answer.file, answer.column("cwl_round")


@pytest.mark.parametrize("now", [utc(2026, 12, 24, 12), utc(2026, 12, 28, 6), utc(2027, 1, 1, 0, 1)])
async def test_cwl_export_is_the_latest_cwl_until_the_next_one_starts(db, export, now):
    await link(db, "#C")
    await add_cwl(db, utc(2026, 11, 3, 8))
    await add_cwl(db, utc(2026, 12, 4, 8))
    december = ("December 2026", "cwl-attacks-2026-12.csv", SEVEN)
    november = ("November 2026", "cwl-attacks-2026-11.csv", SEVEN)
    assert await cwl_export(export, now) == december
    assert await cwl_export(export, now, "current") == december
    assert await cwl_export(export, now, "previous") == november


async def test_cwl_export_moves_on_with_round_ones_battle_day(db, export):
    await link(db, "#C")
    await add_cwl(db, utc(2026, 12, 4, 8))
    await add_cwl(db, utc(2027, 1, 4, 8), rounds=1, state="preparation")
    _, name, rounds = await cwl_export(export, utc(2027, 1, 3, 12))
    assert (name, rounds) == ("cwl-attacks-2026-12.csv", SEVEN)  # nobody can attack yet
    await db.execute("DELETE FROM wars WHERE state = 'preparation'")
    await add_cwl(db, utc(2027, 1, 4, 8), rounds=1, state="inWar")
    _, name, rounds = await cwl_export(export, utc(2027, 1, 4, 12))
    assert (name, rounds) == ("cwl-attacks-2027-01.csv", ["1"])
    _, name, rounds = await cwl_export(export, utc(2027, 1, 4, 12), "previous")
    assert (name, rounds) == ("cwl-attacks-2026-12.csv", SEVEN)


async def test_cwl_export_keeps_a_cwl_whole_when_the_season_ends_during_it(db, export):
    await link(db, "#C")
    await add_cwl(db, utc(2027, 8, 4, 8))  # a 28-day season ends on August 9, 05:00
    _, name, rounds = await cwl_export(export, utc(2027, 8, 11, 12))
    assert (name, rounds) == ("cwl-attacks-2027-08.csv", SEVEN)


async def test_the_cwl_before_the_first_recorded_one_has_nothing(db, export):
    await link(db, "#C")
    await add_cwl(db, utc(2026, 12, 4, 8))
    answer = await export("cwl", "previous", now=utc(2026, 12, 24, 12))
    assert (answer.text, answer.file) == ("No CWL attacks recorded for November 2026.", None)
