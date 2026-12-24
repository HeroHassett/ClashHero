"""Every monospace table in the war, CWL, capital, Clan Games, live, board, summary and /inactive
displays puts the name (player or clan) in the LAST column: wide letters and emoji are drawn
narrower than two columns in Discord's code font, so nothing after a name could line up. Names are
also made safe for the code block (no backtick to close it, no direction control to flip the line,
fullwidth letters folded) and the tables stay within Discord's limits with full clans."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs import _live_embeds as L
from clashhero.cogs import _war_embeds as W
from clashhero.cogs import autoboards as boards
from clashhero.cogs import capital
from clashhero.cogs.capital import history_text, raid_weekend_text
from clashhero.cogs.todo import inactive_table
from clashhero.repos.war import AttackSummary, CWLMemberStats, Standing
from clashhero.utils.fmt import cell_text, display_width
from clashhero.utils.seasons import clan_games_by_id, game_season, latest_clan_games, season_label

RTL = "‮"
FANCY = [
    "Bo✨Butter",
    "Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ",
    "☝POINTER☝",
    "abc```def",
    f"{RTL}Reversed",
    "江上叶落",
    "👨‍👩‍👧‍👦Family",
    "Plain Name",
]
BIDI = re.compile("[‎‏‪-‮⁦-⁩]")


def code_blocks(text: str) -> list[list[str]]:
    """The lines of every code block in ``text`` (a block's fences must pair up)."""
    assert text.count("```") % 2 == 0, text
    return [b.strip("\n").split("\n") for b in text.split("```")[1::2]]


def assert_names_last(text: str, last: str, names=FANCY, gap: int = 2) -> int:
    """Each table's header ends with ``last`` and every row ends with a name starting in that
    column, everything before it plain single-width text. Returns how many rows were checked."""
    allowed = {cell_text(n) for n in names}
    checked = 0
    for head, *rows in code_blocks(text):
        assert head.rstrip().endswith(last), head
        col = len(head.rstrip()) - len(last)
        for row in rows:
            before, name = row[:col], row[col:]
            assert display_width(before) == len(before), row  # no wide character before the name
            assert before == "" or before.endswith(" " * gap), row  # the name starts its own column
            name = name.removesuffix(" ✅")
            assert any(name == n or (name.endswith("…") and n.startswith(name[:-1])) for n in allowed), row
            assert "`" not in name and not BIDI.search(name) and "Ｈ" not in name
            checked += 1
    return checked


def test_fancy_names_are_made_safe_for_code():
    assert cell_text("Ｈ Ｉ Ｍ Ａ Ｗ Ａ Ｒ Ｉ") == "H I M A W A R I"
    assert cell_text(f"{RTL}Reversed") == "Reversed"
    assert cell_text("abc```def") == "abc'''def"
    assert cell_text("☝POINTER☝") == "☝POINTER☝"


def test_cwl_standings_clan_last():
    rows = [
        Standing(tag=f"#C{i}", name=n, stars=100 - i, destruction=900.0 - i, wins=3, losses=1, ties=0)
        for i, n in enumerate(FANCY)
    ]
    text = W.standings_table(rows)
    assert assert_names_last(text, "CLAN") == len(FANCY)
    assert code_blocks(text)[0][1] == "1  130  900%  3-1-0  Bo✨Butter"  # stars with the win bonus


def _member(i: int, name: str, th: int) -> NS:
    return NS(tag=f"#P{i}", name=name, map_position=i + 1, town_hall=th)


def _war(names: list[str], size: int) -> NS:
    ours = NS(tag="#US", name="Us", members=[_member(i, names[i % len(names)], 17) for i in range(size)])
    theirs = NS(
        tag="#THEM",
        name="Them",
        members=[_member(100 + i, names[-1 - i % len(names)], 16) for i in range(size)],
    )
    ours.badge = theirs.badge = None
    return NS(clan=ours, opponent=theirs, attacks=[NS(defender_tag="#P101", stars=2)], is_cwl=True)


def test_war_lineup_one_table_per_clan_names_last():
    e = W.lineup_embed(_war(FANCY, len(FANCY)), "#US", discord.Color.red(), label="CWL round 2")
    ours, theirs = code_blocks(e.description)
    assert ours[0] == "#  TH  ★  NAME" and theirs[0] == "#  TH  ★    NAME"  # nobody hit us yet
    assert ours[1] == "1  17     Bo✨Butter" and ours[5] == "5  17     Reversed"
    assert theirs[2] == "2  16  ★★☆  👨‍👩‍👧‍👦Family"  # our best attack on their #2
    assert assert_names_last(e.description, "NAME") == 2 * len(FANCY)
    assert e.title == "CWL round 2 lineup vs Them"


def test_war_lineup_map_positions_right_aligned():
    e = W.lineup_embed(_war(FANCY, 12), "#US", discord.Color.red())
    ours = code_blocks(e.description)[0]
    assert ours[1].startswith(" 1  17  ") and ours[12].startswith("12  17  ")


def test_war_lineup_with_hero_levels_keeps_names_last():
    heroes = {f"#P{i}": 400 + i for i in range(200)}
    e = W.lineup_embed(_war(FANCY, len(FANCY)), "#US", discord.Color.red(), heroes=heroes)
    ours, theirs = code_blocks(e.description)
    assert ours[0] == "#  TH  HERO  ★  NAME" and theirs[2].startswith("2  16   501  ★★☆  ")
    assert assert_names_last(e.description, "NAME") == 2 * len(FANCY)


@pytest.mark.parametrize("heroes", [None, {f"#P{i}": 500 for i in range(200)}])
def test_war_lineup_fits_with_fifty_long_names(heroes):
    long = ["é" * 30, "江" * 25, "👨‍👩‍👧‍👦" * 12, "x" * 40]  # many characters per column
    e = W.lineup_embed(_war(long, 50), "#US", discord.Color.red(), heroes=heroes)
    assert len(e.description) <= 4096 and len(e) <= 6000
    shown = sum(len(b) - 1 for b in code_blocks(e.description))
    more = sum(int(n) for n in re.findall(r"… and (\d+) more", e.description))
    assert shown + more == 100  # every player is either shown or counted


def test_stats_and_cwl_tables_names_last():
    names = {f"#{i}": n for i, n in enumerate(FANCY)}
    rows = [(f"#{i}", AttackSummary(attacks=4, triples=i % 4, town_hall=16)) for i in range(len(FANCY))]
    assert assert_names_last(W.attack_rank_table(rows, names), "NAME") == len(FANCY)
    members = [
        CWLMemberStats(f"#{i}", n, town_hall=17, rounds=7, attacks=7, stars=20) for i, n in enumerate(FANCY)
    ]
    assert assert_names_last(W.cwl_member_table(members, missed=True), "NAME") == len(FANCY)


def test_capital_tables_names_last(monkeypatch):
    monkeypatch.setattr(capital, "utcnow", lambda: datetime(2026, 12, 1, tzinfo=UTC))
    summary = {
        "state": "ended",
        "start_time": "2026-11-27T07:00:00+00:00",
        "end_time": "2026-11-30T07:00:00+00:00",
    }
    members = [{"name": n, "attacks": 6, "attack_limit": 6, "loot": 30000 - i} for i, n in enumerate(FANCY)]
    assert assert_names_last(raid_weekend_text(summary, members), "PLAYER") == len(FANCY)
    rows = [
        {
            "start_time": f"2026-11-{27 - i:02d}T07:00:00+00:00",
            "name": n,
            "attacks": 5,
            "attack_limit": 6,
            "loot": 1,
        }
        for i, n in enumerate(FANCY)
    ]
    several = history_text(rows, one_player=False)
    assert assert_names_last(several, "PLAYER") == len(FANCY)
    assert code_blocks(several)[0][1].startswith("Nov 27  ")  # a date label, not 2026-11-27
    monkeypatch.setattr(capital, "utcnow", lambda: datetime(2027, 1, 1, tzinfo=UTC))
    assert code_blocks(history_text(rows, one_player=False))[0][1].startswith("Nov 27 2026  ")


def test_capital_raid_fits_fifty_raiders():
    summary = {"state": "ongoing", "end_time": "2026-11-30T07:00:00+00:00"}
    members = [{"name": "江" * 30, "attacks": 6, "attack_limit": 6, "loot": 99999} for _ in range(50)]
    assert len(raid_weekend_text(summary, members)) <= 4096


def test_clan_games_and_last_seen_names_last():
    rows = [{"player_tag": f"#P{i}", "name": n, "points": 4000 - 100 * i} for i, n in enumerate(FANCY)]
    games = L.clan_games_embed("Clan", rows, clan_games_by_id("2026-12"))
    assert assert_names_last(games.description, "PLAYER") == len(FANCY)
    assert "Bo✨Butter ✅" in games.description  # the cap mark after the name, nothing after it
    seen = [{"name": n, "last_seen": None, "day": 1, "week": 2} for n in FANCY]
    assert assert_names_last(L.last_seen_embed("Clan", seen).description, "NAME") == len(FANCY)


def test_inactive_table_names_last():
    now = datetime(2026, 11, 30, tzinfo=UTC)
    rows = [
        {"last_seen": None, "town_hall": None if i == 0 else 16, "clan_role": "member", "name": n}
        for i, n in enumerate(FANCY)
    ]
    for seen, heads in ((None, "TH ROLE   NAME"), ("2026-11-01T00:00:00+00:00", "SEEN TH ROLE   NAME")):
        rows[-1]["last_seen"] = seen
        text = inactive_table(rows, now)
        assert code_blocks(text)[0][0] == heads
        assert assert_names_last(text, "NAME", gap=1) == len(FANCY)
        assert "?" not in text  # an unknown Town Hall shows as —


# ------------------------------------------------------------------ boards and summaries (DB)


async def _seed_family(db, clans: int, players: int, season_id: str) -> tuple[list[str], dict[str, str]]:
    tags, names = [], {}
    for c in range(clans):
        tag, name = f"#C{c}", FANCY[c % len(FANCY)] + (f" {c}" if c >= len(FANCY) else "")
        tags.append(tag)
        names[tag] = name
        await db.execute("INSERT INTO clans (clan_tag, name, updated_at) VALUES (?, ?, 'x')", (tag, name))
        await db.add_guild_clan(1, tag)
        for p in range(players):
            ptag = f"#P{c}X{p}"
            await db.execute(
                "INSERT INTO players (player_tag, name, town_hall, trophies, league, clan_tag, updated_at) "
                "VALUES (?, ?, 16, ?, 'Legend I', ?, 'x')",
                (ptag, FANCY[p % len(FANCY)], 5000 + p, tag),
            )
            await db.execute(
                "INSERT INTO season_stats (season_id, player_tag, clan_tag, donations, received, "
                "capital_gold, activity) VALUES (?, ?, ?, ?, 10, 5, 3)",
                (season_id, ptag, tag, 100 + p),
            )
    return tags, names


@pytest.mark.parametrize("board", sorted(boards.RENDERERS))
async def test_board_tables_put_the_name_last(db, board):
    now = datetime.now(UTC)
    tags, names = await _seed_family(db, 3, 8, game_season(now).id)
    body = await boards.render_body(db, board, tags, names, now)
    for head, *_ in code_blocks(body):
        assert head.rstrip().endswith(("CLAN", "NAME")), (board, head)
    rows = body.replace("\nLegend League I\n", "\n")  # the line above the players of the league
    assert_names_last(rows.replace("CLAN\n", "NAME\n"), "NAME", list(names.values()) + FANCY)
    assert "Legend day 20" not in body  # a "Nov 30" label, not an ISO date


async def test_boards_fit_with_many_clans(db):
    now = datetime.now(UTC)
    tags, names = await _seed_family(db, 60, 3, game_season(now).id)
    for board in boards.RENDERERS:
        body = await boards.render_body(db, board, tags, names, now)
        assert len(body) <= 4096 and body.count("```") % 2 == 0, board
    label = boards.clans_label(list(names.values()))
    assert len(label) <= boards.FOOTER_CLANS and label.endswith("more")


async def _seed_big_clans(db) -> tuple[list[str], dict[str, str]]:
    """Two clans with 15-letter names, seven-digit raid loot and 120,000 Clan Games points."""
    now = datetime.now(UTC)
    tags, _ = await _seed_family(db, 2, 12, game_season(now).id)
    await db.execute("UPDATE clans SET name = 'Fifteen Letters'")
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "SELECT ?, player_tag, clan_tag, 10000, 'x' FROM players WHERE clan_tag = ?",
        [(latest_clan_games(now).id, tag) for tag in tags],
    )
    await db.executemany(
        "INSERT INTO raid_seasons (clan_tag, start_time, end_time, state, total_loot, attack_count, "
        "districts_destroyed) VALUES (?, '2026-12-18T07:00:00+00:00', '2026-12-21T07:00:00+00:00', "
        "'ended', 1234567, 300, 96)",
        [(tag,) for tag in tags],
    )
    return tags, dict.fromkeys(tags, "Fifteen Letters")


def _widest_line(text: str) -> int:
    return max(display_width(line) for block in code_blocks(text) for line in block)


async def test_clan_tables_fit_a_phone(db):
    from clashhero.cogs.summary import Summary

    tags, names = await _seed_big_clans(db)
    names[tags[1]] = "江" * 8  # drawn two columns wide each
    pages = Summary(NS(db=db, coc=None))
    raids = (await pages._page_capital(1, tags, names, None)).description
    games = (await pages._page_clan_games(1, tags, names, None)).description
    board = await boards.render_body(db, "clan_games", tags, names, datetime.now(UTC))
    assert "1,234,567" in raids and "120,000" in games and "120,000" in board
    assert _widest_line(games) == _widest_line(board) == W.PHONE_WIDTH
    # As long as the game allows: a clan's name is never cut, even where that takes a wider line.
    assert all("Fifteen Letters" in text for text in (raids, games, board))
    assert _widest_line(raids) == W.PHONE_WIDTH + 2


async def test_clan_tables_have_short_headings(db):
    from clashhero.cogs.summary import Summary

    tags, names = await _seed_big_clans(db)
    pages = Summary(NS(db=db, coc=None))
    raids = (await pages._page_capital(1, tags, names, None)).description
    games = (await pages._page_clan_games(1, tags, names, None)).description
    # Not MEM: these count the players who took part, not the clan's members.
    assert code_blocks(raids)[0][0].split() == ["LOOT", "ATK", "PLR", "DIST", "CLAN"]
    assert code_blocks(games)[0][0].split() == ["POINTS", "TIER", "PLR", "4K+", "CLAN"]


def test_player_tables_never_cut_a_players_name():
    from clashhero.cogs import summary

    row = (20, "100%", "12/14", "2.50", 10, "Fifteen Letters")  # as long as the game allows
    for cog in (boards, summary):
        assert "Fifteen Letters" in cog.player_table([row], ["#", "HIT%", "3★", "AVG★", "MISS"])


class _Reply:
    def __init__(self):
        self.sent = []
        self.done = False

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True

    async def send_message(self, *args, **kwargs):
        self.done = True
        self.sent.append(kwargs)

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)


async def test_summaries_put_the_clan_last_and_fit(db):
    from clashhero.cogs.summary import Summary

    now = datetime.now(UTC)
    tags, names = await _seed_family(db, 60, 2, game_season(now).id)
    games_id = latest_clan_games(now).id
    await db.executemany(
        "INSERT INTO clan_games_points (games_id, player_tag, clan_tag, points, updated_at) "
        "VALUES (?, ?, ?, ?, 'x')",
        [(games_id, f"#P{c}X0", f"#C{c}", 5000 if c == 0 else 3000) for c in range(60)],
    )
    reply = _Reply()
    bot = NS(db=db, coc=None)
    inter = NS(client=bot, guild_id=1, channel_id=None, user=NS(id=1), response=reply, followup=reply)
    cog = Summary(bot)
    for name in ("donations", "war_results", "missed_wars", "activity"):  # (season, clans)
        await getattr(Summary, name).callback(cog, inter, None, None)
    for name in ("trophies", "capital", "clan_games_summary"):  # (clans)
        await getattr(Summary, name).callback(cog, inter, None)
    assert reply.sent[0]["embed"].footer.text == f"Season {season_label(game_season(now))}"
    games = reply.sent[-1]["embed"]
    assert re.search(r"Clan Games · [A-Z][a-z]{2} 20\d\d$", games.title)  # "Nov 2026", not 2026-11
    assert "up to **10,000** count per player" in games.description
    for msg in reply.sent:
        e = msg["embed"]
        assert len(e.description) <= 4096 and len(e) <= 6000
        for head, *rows in code_blocks(e.description):
            assert head.rstrip().endswith(("CLAN", "NAME")), head
            assert all("?" not in r for r in rows)
