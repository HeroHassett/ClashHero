"""Layout of the war / CWL / stats views: block layout, icons, chip alignment and Discord size limits."""

import re
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import discord
import pytest

from clashhero.cogs._info_embeds import PHONE_POINTS, row_width
from clashhero.cogs._log_embeds import war_stars
from clashhero.cogs._war_embeds import (
    DESCRIPTION_LIMIT,
    EMBED_LIMIT,
    FIELD_LIMIT,
    SMALL_PHONE_WIDTH,
    add_fields,
    attack_rank_table,
    attack_totals,
    attacks_embed,
    attacks_used_rows,
    bonus_line,
    calls_embed,
    cwl_attacks_summary,
    cwl_history_blocks,
    cwl_member_table,
    cwl_place_line,
    cwl_round_line,
    cwl_season_block,
    cwl_season_label,
    cwl_stars_summary,
    defense_rank_table,
    defense_totals,
    fill_cwl_history,
    fit_lines,
    fit_more,
    ordinal,
    pct,
    rank_table,
    remaining_embed,
    set_clan,
    standings_description,
    standings_table,
    stats_footer,
    war_log_embed,
    war_log_field,
)
from clashhero.repos.war import AttackSummary, CWLMemberStats, DefenseSummary, Standing
from clashhero.services.emojis import EMOJIS
from clashhero.utils.fmt import chunk_blocks, clan_link, display_width

MAINTENANCE = "🛠️ Clash of Clans API maintenance since 12:00 UTC: data is paused and may be out of date"


def icons(monkeypatch, *names):
    """Pretend these app emojis are uploaded."""
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1>" for n in names})


def cwl_row(rnd, stars=None, dest=0.0, pos=None, th=None, *, state="warEnded", season="2026-11", **kw):
    """A player_cwl_history row; ``stars=None`` means no attack."""
    attack = (
        None if stars is None else {"stars": stars, "destruction": dest, "target_pos": pos, "defender_th": th}
    )
    return {
        "cwl_season": season,
        "cwl_round": rnd,
        "state": state,
        "clan_tag": kw.get("clan_tag", "#C"),
        "clan_name": kw.get("clan_name", "Heroes"),
        "player_tag": kw.get("tag", "#A"),
        "name": kw.get("name", "Alice"),
        "town_hall": kw.get("town_hall", 18),
        "map_position": kw.get("map_position", 15),
        "attack": attack,
        "defenses": kw.get("defenses", 0),
        "stars_allowed": kw.get("stars_allowed", 0),
        "all_seen": kw.get("all_seen", True),
    }


def code_lines(text: str) -> list[str]:
    assert text.startswith("```\n") and text.endswith("\n```")
    return text[4:-4].split("\n")


def name_column(lines: list[str], name: str) -> int:
    line = next(x for x in lines if x.endswith(name))
    return display_width(line[: line.index(name)])


# ------------------------------------------------------------------ /cwl history


def test_cwl_season_label():
    assert cwl_season_label("2026-11") == "Nov 2026"
    assert cwl_season_label("2027-01") == "Jan 2027"
    assert cwl_season_label(None) == "—" and cwl_season_label("odd") == "odd"


def test_cwl_round_lines():
    assert cwl_round_line(cwl_row(2, 2, 78.4, 21, 17), 4) == "`R2` ★★☆ ` 78%` → #21 TH17"
    assert cwl_round_line(cwl_row(5, 3, 100.0, 1, 18), 4) == "`R5` ★★★ `100%` → #1 TH18"
    assert cwl_round_line(cwl_row(1, 0, 8.0, None, None)) == "`R1` ☆☆☆ `8%` → —"
    assert cwl_round_line(cwl_row(3)) == "`R3` ▼ missed"
    assert cwl_round_line(cwl_row(6, state="inWar")) == "`R6` not attacked yet"
    assert cwl_round_line(cwl_row(7, state="preparation")) == "`R7` preparation day"
    assert cwl_round_line(cwl_row(None)) == "`—` ▼ missed"
    # The bot never saw the round end, so a missing attack may just not be stored.
    assert cwl_round_line(cwl_row(6, all_seen=False)) == "`R6` not fully recorded"
    assert cwl_round_line(cwl_row(6, 2, 94.0, 8, 18, all_seen=False), 4) == "`R6` ★★☆ ` 94%` → #8 TH18"


def test_cwl_round_line_icons(monkeypatch):
    icons(monkeypatch, "ui_star_old", "ui_star_new", "ui_star_none", "ui_arrow_down", "th17")
    row = cwl_row(2, 2, 78.4, 21, 17)
    row["attack"]["new_stars"] = 1  # one of the two stars was already taken
    line = cwl_round_line(row, 4)
    assert line == "`R2` <:ui_star_old:1><:ui_star_new:1><:ui_star_none:1> ` 78%` → #21 <:th17:1>"
    assert all("<:" not in chip for chip in re.findall(r"`[^`]*`", line))  # icons stay out of the chips
    assert cwl_round_line(cwl_row(3)) == "`R3` <:ui_arrow_down:1> missed"


def test_cwl_season_block_leaves_unrecorded_rounds_out_of_the_totals():
    rows = [
        cwl_row(6, all_seen=False),
        cwl_row(5, 2, 90.0, 13, 18),
        cwl_row(4, 3, 100.0, 15, 18),
    ]
    block = cwl_season_block(rows).split("\n")
    assert block[2:] == [
        "`R4` ★★★ `100%` → #15 TH18",
        "`R5` ★★☆ ` 90%` → #13 TH18",
        "`R6` not fully recorded",
        "⚔️ **2**/2 attacks · ★ **5** stars · **190%**",
    ]


def test_cwl_season_block_layout():
    rows = [  # newest first, as the query returns them
        cwl_row(5, state="inWar"),
        cwl_row(4),
        cwl_row(3, 3, 100.0, 12, 17, defenses=2, stars_allowed=2),
        cwl_row(2, 2, 78.0, 21, 16, map_position=14),
        cwl_row(1, 1, 55.0, 9, 18, defenses=1, stars_allowed=3),
    ]
    assert cwl_season_block(rows) == "\n".join(
        [
            "🏆 **Nov 2026**",
            "Heroes · TH18 · map position **15**",
            "`R1` ★☆☆ ` 55%` → #9 TH18",
            "`R2` ★★☆ ` 78%` → #21 TH16",
            "`R3` ★★★ `100%` → #12 TH17",
            "`R4` ▼ missed",
            "`R5` not attacked yet",
            "⚔️ **3**/4 attacks · ★ **6** stars · **233%**",
            "🛡️ **3** defenses · ★ **5** stars against",
        ]
    )


def test_cwl_season_block_header_details():
    # Position: the most common one, ties going to the latest round; TH: the highest seen.
    rows = [
        cwl_row(1, 3, 100.0, 1, 17, map_position=12, town_hall=17),
        cwl_row(2, 3, 100.0, 1, 17, map_position=10, town_hall=18),
    ]
    block = cwl_season_block(rows, with_name=True)
    assert block.split("\n")[:2] == ["🏆 **Nov 2026** · Alice", "Heroes · TH18 · map position **10**"]
    # Markdown in names is escaped; unknown position/TH just drop out of the clan line.
    odd = [cwl_row(1, clan_name="*Stars_*", map_position=None, town_hall=None, name="a_b")]
    head, clan = cwl_season_block(odd, with_name=True).split("\n")[:2]
    assert head == "🏆 **Nov 2026** · a\\_b" and clan == "\\*Stars\\_\\*"
    assert "⚔️ **0**/1 attacks · ★ **0** stars · **0%**" in cwl_season_block(odd)
    # Nothing decided yet: no summary line.
    assert "⚔️" not in cwl_season_block([cwl_row(1, state="preparation")])


def test_cwl_destruction_chips_align_within_a_block():
    rows = [cwl_row(1, 3, 100.0, 1, 18), cwl_row(2, 1, 9.0, 2, 18), cwl_row(3, 2, 64.0, 3, 18)]
    chips = re.findall(r"`( *\d+%)`", cwl_season_block(rows))
    assert chips == ["100%", "  9%", " 64%"]
    # A season without a 100% hit uses narrower chips.
    assert re.findall(r"`( *\d+%)`", cwl_season_block(rows[1:])) == [" 9%", "64%"]


def test_cwl_history_blocks_newest_season_first():
    rows = [
        cwl_row(1, 3, 100.0, 1, 18, season="2026-09"),
        cwl_row(2, 2, 90.0, 2, 18, season="2026-11"),
        cwl_row(1, 1, 50.0, 3, 17, season="2026-10"),
    ]
    blocks = cwl_history_blocks(rows)
    heads = [b.split("\n")[0] for b in blocks]
    assert heads == ["🏆 **Nov 2026**", "🏆 **Oct 2026**", "🏆 **Sep 2026**"]
    # One account: the headers don't repeat its name.


def test_cwl_history_blocks_name_each_account():
    rows = [cwl_row(1, 3, 100.0, 1, 18), cwl_row(1, 2, 80.0, 4, 16, tag="#B", name="Bob", map_position=4)]
    blocks = cwl_history_blocks(rows)
    assert [b.split("\n")[:2] for b in blocks] == [
        ["🏆 **Nov 2026** · Alice", "Heroes · TH18 · map position **15**"],
        ["🏆 **Nov 2026** · Bob", "Heroes · TH18 · map position **4**"],
    ]


HISTORY = "🏆 **CWL history** · every recorded season"


def full_seasons(n, **kw):
    """Alice's rows of ``n`` CWLs with all seven rounds, newest first."""
    months = [f"{2020 + i // 12}-{i % 12 + 1:02d}" for i in reversed(range(n))]
    return [cwl_row(r, 3, 100.0, 50, 18, season=m, defenses=1, **kw) for m in months for r in range(7, 0, -1)]


def real_icons(monkeypatch):
    """The icons of a season's block as long as Discord's are."""
    names = ("ui_cwl_star", "ui_sword", "ui_shield", "ui_war_star", "ui_star_new", "ui_star_old", "th18")
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1234567890123456789>" for n in names})


def test_a_full_cwl_season_stands_in_one_piece(monkeypatch):
    """Longer than a field can be: it broke before round 7, with a gap as if another season began."""
    real_icons(monkeypatch)
    rows = full_seasons(2)
    december, november = cwl_history_blocks(rows)
    assert min(len(december), len(november)) > FIELD_LIMIT
    [e] = fill_cwl_history(discord.Embed(title="Alice (#A)", description=HISTORY), rows)
    assert e.description == f"{HISTORY}\n\n{december}\n\n{november}"
    assert not e.fields and e.footer.text is None


def history_page(rows):
    """What /cwl history sends for these rows: the embeds, and the blocks in them without the names of
    their icons. Those are cut to make room: Discord finds an icon by its number."""
    first = discord.Embed(title="Alice (#A)", description=HISTORY, color=0x112233)
    embeds = fill_cwl_history(first.set_author(name=MAINTENANCE), rows)
    assert sum(map(len, embeds)) <= EMBED_LIMIT and not any(e.fields for e in embeds)
    assert all(len(e.description) <= DESCRIPTION_LIMIT for e in embeds)
    assert not any(e.title or e.author for e in embeds[1:]) and not any(e.footer for e in embeds[:-1])
    assert {e.color for e in embeds} == {first.color}
    head, *blocks = "\n\n".join(nameless(e.description) for e in embeds).split("\n\n")
    assert head == HISTORY
    return embeds, blocks


def nameless(text):
    return re.sub(r"<:\w+:", "<:", text)


@pytest.mark.parametrize(("icons_loaded", "fit"), [(False, 16), (True, 5)])
def test_cwl_history_shows_the_newest_seasons_that_fit_whole(monkeypatch, icons_loaded, fit):
    if icons_loaded:
        real_icons(monkeypatch)
    rows = full_seasons(40, clan_name="C" * 15)
    embeds, blocks = history_page(rows)
    assert blocks == [nameless(b) for b in cwl_history_blocks(rows)[:fit]]
    assert embeds[-1].footer.text == f"Newest first · showing {fit} of 40; pick a season to see older ones"


@pytest.mark.parametrize(("accounts", "boxes", "footer"), [
    (3, 1, None),  # with shorter icon names
    (4, 2, None),
    (7, 2, "Showing 5 of 7; pick a player to see the others"),  # older seasons aren't what's missing
])  # fmt: skip
def test_cwl_history_shows_a_season_of_several_accounts(monkeypatch, accounts, boxes, footer):
    real_icons(monkeypatch)
    names = [f"Alice number {n}" for n in range(accounts)]
    rows = [r for name in names for r in full_seasons(1, tag=name, name=name, clan_name="C" * 15)]
    assert sum(map(len, cwl_history_blocks(rows))) > DESCRIPTION_LIMIT
    embeds, blocks = history_page(rows)
    assert [b.split("\n")[0].split(" · ")[1] for b in blocks] == names[:5]
    assert (len(embeds), embeds[-1].footer.text) == (boxes, footer)


def test_cwl_history_explains_a_silver_star_when_it_has_one(monkeypatch):
    icons(monkeypatch, "ui_star_new", "ui_star_old", "ui_star_none")
    row = cwl_row(1, 3, 100.0, 1, 18)
    row["attack"]["new_stars"] = 3
    [e] = fill_cwl_history(discord.Embed(), [row])
    assert e.footer.text is None
    row["attack"]["new_stars"] = 1
    [e] = fill_cwl_history(discord.Embed(), [row])
    assert e.footer.text == "Silver star = already won by an earlier attack"


def test_cwl_history_embed_empty():
    [e] = fill_cwl_history(discord.Embed(title="CWL history"), [])
    assert e.description == "No CWL wars recorded for these accounts." and not e.fields


# ------------------------------------------------------------------ splitting


def test_chunk_blocks_divides_a_list_only_between_two_blocks():
    a, b, c = "a\na", "b\nb", "c\nc"
    assert chunk_blocks([a, b, c], 8) == [[a, b], [c]]  # 3 letters, an empty line, 3 letters
    assert chunk_blocks([a, b, c], 7) == [[a], [b], [c]]
    assert chunk_blocks([a, b, c], 7, sep="\n") == [[a, b], [c]]
    assert chunk_blocks([a, b, c], 100) == [[a, b, c]]
    assert chunk_blocks([], 100) == []


def test_chunk_blocks_cuts_a_block_too_long_by_itself_after_a_whole_line():
    assert chunk_blocks(["a", "one\ntwo\nthree", "b"], 7) == [["a"], ["one\ntwo"], ["b"]]
    assert chunk_blocks(["one\ntwo\nthree"], 6) == [["one"]]
    assert chunk_blocks(["x" * 9], 4) == [["xxxx"]]


def test_fit_lines():
    assert fit_lines(["aaa", "bbb", "ccc"], 7) == "aaa\nbbb"
    assert fit_lines(["a" * 10], 4) == "aaaa"
    assert fit_lines([]) == ""


# ------------------------------------------------------------------ ranking tables


def test_rank_table_header_and_alignment():
    rows = [
        (1, 18, "100.0", "12/12", "Bob"),
        (2, 17, "93.9", "31/33", "青竹 a very long name indeed"),
        (10, 9, "5.0", "1/20", "Carl"),
    ]
    lines = code_lines(rank_table(rows, ("#", "TH", "RATE", "HITS", "NAME")))
    assert lines[0] == "#   TH  RATE   HITS   NAME"
    assert lines[1:] == [
        " 1  18  100.0  12/12  Bob",
        " 2  17   93.9  31/33  青竹 a very long …",  # clipped to 18 columns (the CJK take 2 each)
        "10   9    5.0   1/20  Carl",
    ]
    # Names start in the same column whatever their length or script.
    assert {name_column(lines, n) for n in ("NAME", "Bob", "青竹 a very long …", "Carl")} == {22}


def test_rank_table_can_stand_closer_together():
    lines = code_lines(rank_table([(1, 5414, "Bob"), (10, 99, "Al")], ("#", "CUPS", "NAME"), gap=1))
    assert lines == ["#  CUPS NAME", " 1 5414 Bob", "10   99 Al"]


def test_rank_table_escapes_backticks_and_respects_limit():
    lines = code_lines(rank_table([(1, "x```y")], ("#", "NAME")))
    assert lines[1] == "1  x'''y"
    many = rank_table([(i, "n" * 30) for i in range(200)], ("#", "NAME"), limit=1000)
    block, more = many.rsplit("\n", 1)
    assert (
        len(many) <= 1000
        and block.endswith("\n```")
        and more == f"… and {200 - len(code_lines(block)) + 1} more"
    )


def test_a_table_without_rows_is_a_sentence_not_bare_column_heads():
    assert rank_table([], ("#", "NAME")) == "Nothing recorded yet."
    assert rank_table([], ("#", "NAME"), empty="No donations yet.") == "No donations yet."


def test_attack_rank_table():
    a = AttackSummary(attacks=33, triples=31, stars=95, missed=2, town_hall=18)
    b = AttackSummary(attacks=12, triples=12, stars=36, town_hall=17)
    lines = code_lines(attack_rank_table([("#B", b), ("#A", a), ("#Z", AttackSummary())], {"#A": "Alice"}))
    assert lines == [
        "# TH RATE 3★    NAME",
        "1 17 100% 12/12 #B",
        "2 18  94% 31/33 Alice",
        "3  —    —   0/0 #Z",  # never attacked: no rate
    ]
    assert attack_totals([("#A", a), ("#B", b)]).split("\n") == [
        "⚔️ **45** attacks · ▼ **2** missed",
        "★★★ **95.6%** tripled · ★ **2.91** avg stars",
    ]
    assert attack_totals([]) == "⚔️ **0** attacks"


def test_defense_rank_table():
    d = DefenseSummary(defenses=20, triples_allowed=4, stars_allowed=37, town_hall=16)
    lines = code_lines(defense_rank_table([("#A", d)], {"#A": "Alice"}))
    assert lines == ["# TH RATE HELD  NAME", "1 16  80% 16/20 Alice"]
    assert defense_totals([("#A", d)]).split("\n") == [
        "🛡️ **20** defenses",
        "**80.0%** held, not tripled",
        "★ **1.85** avg stars allowed",  # beside the rate a phone would break it before the last word
    ]
    assert defense_totals([]) == "🛡️ **0** defenses"


def test_a_rate_is_only_100_percent_when_it_is_all_of_them():
    nearly = AttackSummary(attacks=300, triples=299)
    assert code_lines(attack_rank_table([("#A", nearly)], {}))[1] == "1  —  99% 299/300 #A"
    assert pct(299 / 300) == "99%" and pct(1) == "100%" and pct(0) == "0%"


def test_a_later_page_of_a_ranking_goes_on_with_its_numbers():
    rows = [("#A", AttackSummary(attacks=2, triples=1, town_hall=16)), ("#B", AttackSummary(town_hall=9))]
    assert code_lines(attack_rank_table(rows, {"#A": "Alice"}, first=99, tails=("*", ""))) == [
        "#   TH RATE 3★  NAME",
        " 99 16  50% 1/2 Alice*",
        "100  9    — 0/0 #B",
    ]


def test_totals_icons(monkeypatch):
    icons(monkeypatch, "ui_sword", "ui_shield", "ui_war_star", "ui_star_new", "ui_arrow_down")
    a = AttackSummary(attacks=4, triples=2, stars=10, missed=1)
    assert attack_totals([("#A", a)]).split("\n") == [
        "<:ui_sword:1> **4** attacks · <:ui_arrow_down:1> **1** missed",
        "<:ui_star_new:1>" * 3 + " **50.0%** tripled · <:ui_war_star:1> **2.50** avg stars",
    ]
    assert defense_totals([("#A", DefenseSummary(defenses=1))]).startswith("<:ui_shield:1> **1** defense\n")


def test_stats_footer():
    assert stats_footer("All wars", "last 30 days", 12) == "All wars · last 30 days · 12 wars"
    assert (
        stats_footer("CWL", "all time", 1, 16, least=1) == "CWL · TH16 · all time · 1 war · at least 1 attack"
    )
    assert stats_footer("CWL", "all time", 2, key="A = B", players="9 players") == (
        "A = B · CWL · all time · 2 wars · 9 players"
    )


def test_cwl_member_table():
    rows = [
        CWLMemberStats("#A", "Alice", town_hall=18, rounds=7, attacks=7, stars=19, destruction=678.0),
        CWLMemberStats("#B", "Bob", town_hall=17, rounds=7, attacks=5, missed=2, stars=12, destruction=478.4),
    ]
    assert code_lines(cwl_member_table(rows)) == [
        "# ★  DEST HIT TH NAME",
        "1 19 678% 7/7 18 Alice",
        "2 12 478% 5/7 17 Bob",
    ]


# ------------------------------------------------------------------ CWL summaries and group


def test_cwl_summaries():
    rows = [
        CWLMemberStats("#A", "Alice", rounds=7, attacks=7, stars=19, destruction=678.0, triples=5),
        CWLMemberStats("#B", "Bob", rounds=7, attacks=5, missed=2, stars=12, destruction=478.4, triples=2),
    ]
    assert cwl_attacks_summary(rows) == "⚔️ **12**/14 attacks used · ▼ **2** missed"
    assert cwl_attacks_summary(rows[:1]) == "⚔️ **7**/7 attacks used"
    assert cwl_stars_summary(rows) == "★ **31** stars · ★★★ **7** triples · **1,156%** destruction"


LONG_NAMES = [
    Standing("#C", "W" * 15, stars=315, destruction=10190.4, wins=7),
    *(Standing(f"#{i}", f"{i}" + "W" * 14, stars=300 - i, destruction=9000.6, losses=7) for i in range(2, 9)),
]
ZONE_ICONS = ("ui_blank", "ui_arrow_up", "ui_arrow_down", "ui_draw")


def test_standings_table_fits_a_phone():
    lines = code_lines(standings_table(LONG_NAMES))
    assert lines[:3] == [
        "# ★   DEST% W-L CLAN",
        "1 385 10190 7-0 WWWWWWWWWWWWWWW",
        "2 298  9001 0-7 2WWWWWWWWWWWWWW",
    ]
    assert max(map(display_width, lines)) <= SMALL_PHONE_WIDTH


def test_standings_table_has_the_draws_once_a_clan_has_one():
    rows = [
        Standing("#C", "Us", stars=9, wins=1, losses=1),
        Standing("#X", "Them", stars=9, losses=1, ties=1),
    ]
    assert code_lines(standings_table(rows)) == [
        "# ★  DEST% W-L-D CLAN",
        "1 19     0 1-1-0 Us",
        "2  9     0 0-1-1 Them",
    ]


def test_every_row_of_the_standings_has_its_zone_in_front(monkeypatch):
    icons(monkeypatch, *ZONE_ICONS)
    assert standings_table(eight_clans(), "Titan League I").split("\n") == [
        "<:ui_blank:1> `# ★  DEST% W-L CLAN `",
        "<:ui_arrow_up:1> `1 99     0 6-0 Clan1`",
        "<:ui_draw:1> `2 88     0 5-0 Clan2`",
        "<:ui_draw:1> `3 77     0 4-0 Clan3`",
        "<:ui_draw:1> `4 66     0 3-0 Clan4`",
        "<:ui_draw:1> `5 55     0 2-0 Clan5`",
        "<:ui_draw:1> `6 44     0 1-0 Clan6`",
        "<:ui_arrow_down:1> `7 33     0 0-0 Clan7`",
        "<:ui_arrow_down:1> `8 32     0 0-0 Clan8`",
    ]


@pytest.mark.parametrize("draws", [0, 1])
def test_a_row_with_its_zone_stays_on_one_line_of_a_phone(monkeypatch, draws):
    icons(monkeypatch, *ZONE_ICONS)
    rows = [replace(s, ties=draws) for s in LONG_NAMES]
    rows[3].name = "`Clan` " + "W" * 8  # a ` would end the code
    lines = [line.split(" ", 1)[1] for line in standings_table(rows, "Titan League I").split("\n")]
    assert all(line.count("`") == 2 and line[0] == line[-1] == "`" for line in lines)
    assert {display_width(line) - 2 for line in lines} == {31}


@pytest.mark.parametrize(
    ("clans", "league", "uploaded"),
    [
        (8, None, ZONE_ICONS),
        (8, "Mystery League", ZONE_ICONS),
        (6, "Titan League I", ZONE_ICONS),  # who moves up and down isn't known for a smaller group
        (8, "Titan League I", ZONE_ICONS[1:]),  # one of the icons isn't there (yet)
    ],
)
def test_standings_without_zones_are_one_block(monkeypatch, clans, league, uploaded):
    icons(monkeypatch, *uploaded)
    rows = eight_clans()[:clans]
    assert standings_table(rows, league) == standings_table(rows)
    assert len(code_lines(standings_table(rows))) == clans + 1


def test_places_that_may_be_wrong_have_no_zones_in_front(monkeypatch):
    icons(monkeypatch, *ZONE_ICONS)
    league = "Titan League I"
    text = standings_description(eight_clans(), "#1", round_no=3, rounds=7, league=league, no_place="why")
    assert text.startswith(f"**{league}** · Round **3**/7\nwhy\n```\n")


def test_standings_description_names_our_place(monkeypatch):
    rows = [Standing("#X", "Top", stars=30, wins=3), Standing("#C", "Us_", stars=25, wins=2, losses=1)]
    text = standings_description(
        rows, "#C", round_no=3, rounds=7, league="Crystal League I", movement={"#C": "up"}
    )
    head, ours, table_text = text.split("\n", 2)
    table_text, _, under = table_text.partition("\n```\n")
    table_text += "\n```"
    assert under == "🏅 Up to **269** medals for 2nd"
    assert head == "**Crystal League I** · Round **3**/7"
    assert ours == "🏆 **2nd** of 2 · ★ **45** stars · moved up"
    assert code_lines(table_text) == [
        "# ★  DEST% W-L CLAN",
        "1 60     0 3-0 Top",
        "2 45     0 2-1 Us_",
    ]
    head, ours, _ = standings_description(rows, "#C", round_no=1, rounds=7).split("\n", 2)  # no league known
    assert (head, ours) == ("Round **1**/7", "🏆 **2nd** of 2 · ★ **45** stars")
    icons(monkeypatch, "cwl_crystal_i", "ui_cwl_star", "ui_war_star")
    head, ours, _ = standings_description(
        rows, "#C", round_no=3, rounds=7, league="Crystal League I", movement={"#C": "down"}
    ).split("\n", 2)
    assert head == "<:cwl_crystal_i:1> **Crystal League I** · Round **3**/7"
    assert ours == "<:ui_cwl_star:1> **2nd** of 2 · <:ui_war_star:1> **45** stars · moved down"


def eight_clans():
    return [Standing(f"#{i}", f"Clan{i}", stars=40 - i, wins=max(7 - i, 0)) for i in range(1, 9)]


def test_standings_description_final_with_zones_and_medals():
    rows = eight_clans()
    text = standings_description(
        rows, "#2", round_no=7, rounds=7, league="Crystal League I", final=True, war_size=15, won=5
    )
    assert "**Final standings**" in text and "Round" not in text
    assert "top 2 promoted" in text and "bottom 2 demoted" in text
    assert text.endswith("\n🏅 **269** medals for 2nd\n🏅 **7** bonuses to hand out (2 guaranteed + 5 wins)")


def test_standings_description_midseason_medals_are_a_ceiling():
    text = standings_description(
        eight_clans(), "#1", round_no=3, rounds=7, league="Titan League I", war_size=15, won=2
    )
    assert "Round **3**/7" in text and "Final" not in text
    assert text.endswith("\n🏅 Up to **490** medals for 1st\n🏅 **7** bonuses (5 guaranteed + 2 wins)")
    assert "top 1 promoted" in text and "bottom 2 demoted" in text


@pytest.mark.parametrize(
    ("league", "size", "won", "winning", "final", "line"),
    [
        ("Legend League", 15, 0, False, False, "**6** bonuses guaranteed"),
        ("Legend League", 15, 0, True, False, "**7** bonuses (6 guaranteed + 1 if this war is won)"),
        ("Master League I", 15, 1, False, False, "**4** bonuses (3 guaranteed + 1 win)"),
        (
            "Gold League I",
            30,
            4,
            True,
            False,
            "**9** bonuses (4 guaranteed + 4 wins + 1 if this war is won)",
        ),
        ("Legend League", 15, 5, False, True, "**11** bonuses to hand out (6 guaranteed + 5 wins)"),
        ("Legend League", 15, 0, False, True, "**6** bonuses to hand out (6 guaranteed)"),
        ("Bronze League III", 5, 1, False, False, "**1** bonus (1 win)"),
        ("Bronze League III", 5, 0, False, False, "**0** bonuses so far"),
    ],
)
def test_bonus_line_says_what_the_number_rests_on(league, size, won, winning, final, line):
    assert bonus_line(league, size, won=won, winning=winning, final=final) == f"🏅 {line}"


def test_standings_description_unknown_league_or_size_shows_less():
    rows = eight_clans()
    text = standings_description(rows, "#1", round_no=7, rounds=7, league="Mystery League", final=True)
    assert "promoted" not in text and "demoted" not in text and "🏅" not in text
    text = standings_description(rows, "#1", round_no=7, rounds=7, league="Crystal League I", war_size=20)
    assert "🏅 Up to **274** medals for 1st" in text and "bonus" not in text
    legend = standings_description(rows, "#1", round_no=7, rounds=7, league="Legend League")
    assert "bottom 2 demoted" in legend and "promoted" not in legend


def test_a_small_groups_standings_show_no_rules_of_a_full_group():
    """It promotes and demotes fewer clans, and has more bonuses."""
    for tag in ("#1", "#6"):
        text = standings_description(
            eight_clans()[:6], tag, round_no=3, rounds=5, league="Crystal League I", war_size=15, won=2
        )
        assert "of 6" in text and "medals" in text
        assert not any(word in text for word in ("promot", "demot", "spot", "▲", "▼", "bonus"))


def test_a_clan_that_fell_within_the_promotion_zone_has_one_arrow():
    """It's the zone's: on this page the green and the red arrow never mean anything else."""
    fell, league = {"#2": "down"}, "Crystal League I"
    assert cwl_place_line(eight_clans(), "#2", fell, league) == (
        "🏆 **2nd** of 8 · ▲ promotion spot\n★ **88** stars · **0%** · moved down"
    )
    text = standings_description(eight_clans(), "#2", round_no=3, rounds=7, league=league, movement=fell)
    assert text.split("\n")[1:3] == [
        "🏆 **2nd** of 8 · ▲ promotion spot",
        "★ **88** stars · moved down",
    ]


@pytest.mark.parametrize("league", ["Crystal League I", "Mystery League"])  # 4th isn't in a zone; none known
def test_a_place_without_a_zone_takes_one_line_above_the_table(league):
    text = standings_description(
        eight_clans(), "#4", round_no=3, rounds=7, league=league, movement={"#4": "up"}
    )
    assert text.split("\n")[1:3] == ["🏆 **4th** of 8 · ★ **66** stars · moved up", "```"]


def test_the_place_fits_a_phone(monkeypatch):
    icons(monkeypatch, "ui_cwl_star", "ui_war_star", "ui_arrow_up", "ui_arrow_down")
    rows = [Standing(f"#{i}", "W" * 15, stars=580 - i, destruction=20190.4, wins=7) for i in range(1, 9)]
    for tag in ("#1", "#4", "#8"):
        for line in cwl_place_line(rows, tag, {tag: "down"}, "Crystal League I").split("\n"):
            assert row_width(line) <= PHONE_POINTS


def test_cwl_place_line_marks_promotion_and_demotion_spots():
    rows = eight_clans()
    assert "promotion spot" in cwl_place_line(rows, "#1", league="Crystal League I")
    assert "demotion spot" in cwl_place_line(rows, "#8", league="Crystal League I")
    mid = cwl_place_line(rows, "#4", league="Crystal League I")
    assert "spot" not in mid
    for league in (None, "Mystery League"):
        line = cwl_place_line(rows, "#1", league=league)
        assert "spot" not in line and "**1st** of 8" in line


def test_after_the_season_a_zone_is_no_spot_any_more():
    rows, season = eight_clans(), {"league": "Crystal League I", "final": True}
    for tag, word in (("#1", "▲ promoted"), ("#8", "▼ demoted")):
        ours = standings_description(rows, tag, round_no=7, rounds=7, **season).split("\n")[1]
        for line in (cwl_place_line(rows, tag, **season), ours):
            assert f"** of 8 · {word}" in line and "spot" not in line
    assert "moted" not in cwl_place_line(rows, "#4", **season)


def test_place_lines_separate_the_zone_with_a_dot():
    rows = eight_clans()
    up = cwl_place_line(rows, "#2", league="Crystal League I").split("\n")[0]
    assert "**2nd** of 8 · " in up and "promotion spot" in up
    down = cwl_place_line(rows, "#7", league="Crystal League I").split("\n")[0]
    assert "**7th** of 8 · " in down and "demotion spot" in down
    text = standings_description(rows, "#2", round_no=3, rounds=7, league="Crystal League I")
    assert "**2nd** of 8 · " in text.split("\n")[1] and "promotion spot" in text.split("\n")[1]
    text = standings_description(rows, "#7", round_no=3, rounds=7, league="Crystal League I")
    assert "demotion spot" in text.split("\n")[1]
    mid = standings_description(rows, "#4", round_no=3, rounds=7, league="Crystal League I")
    assert "spot" not in mid.split("\n")[1]
    assert "spot" not in standings_description(rows, "#2", round_no=3, rounds=7).split("\n")[1]


def test_ordinal():
    assert [ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101, 111)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st", "111th",
    ]  # fmt: skip


# ------------------------------------------------------------------ war log, remaining, calls

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


def log_entry(result, ours=(42, 98.2), theirs=(38, 91.0), opp="Them", size=15):
    return NS(
        result=NS(value=result) if result else None,
        end_time=NS(time=NOW),
        team_size=size,
        is_league_entry=result is None,
        clan=NS(name="Us", stars=ours[0], destruction=ours[1]),
        opponent=NS(name=opp, stars=theirs[0], destruction=theirs[1]) if result else None,
    )


def test_war_log_fields():
    end = f"<t:{int(NOW.timestamp())}:R>"
    assert war_log_field(log_entry("win")) == (
        "▲ Victory vs Them (15 vs 15)",
        f"★ **42** – 38 · **98.2%** – 91.0% · {end}",
    )
    assert war_log_field(log_entry("lose", opp="a_b"))[0] == "▼ Defeat vs a\\_b (15 vs 15)"
    assert war_log_field(log_entry("tie"))[0] == "➖ Tie vs Them (15 vs 15)"
    assert war_log_field(log_entry(None, ours=(210, 0))) == (
        "🏆 Clan War League",
        f"★ **210** stars · {end}",
    )


@pytest.mark.parametrize(
    ("destruction", "shown"), [(100, "100%"), (99.96, "99.9%"), (63.2, "63.2%"), (0, "0.0%")]
)
def test_only_full_destruction_is_100_percent_in_the_war_log(destruction, shown):
    _, value = war_log_field(log_entry("win", ours=(45, destruction), theirs=(41, destruction)))
    assert f" · **{shown}** – {shown} · " in value


def test_a_war_log_entry_fits_on_one_row_of_a_phone(monkeypatch):
    """It broke in the middle of "ended 7 hours ago", also on a phone 375 points wide."""
    icons(monkeypatch, "ui_war_star")
    _, value = war_log_field(log_entry("win", ours=(135, 100), theirs=(135, 100)))
    assert row_width(re.sub(r"<t:\d+:R>", "7 hours ago", value)) <= PHONE_POINTS + 15


def test_war_log_embed_fits_and_says_what_it_left_off(monkeypatch):
    monkeypatch.setattr(
        EMOJIS, "_by_name", {n: f"<:{n}:1234567890123456789>" for n in ("ui_arrow_up", "ui_war_star")}
    )
    e = discord.Embed(title="War log")
    war_log_embed(e, [log_entry("win", opp="O" * 15)] * 25)
    assert len(e.fields) == 25 and len(e) <= EMBED_LIMIT and e.footer.text is None
    big = discord.Embed(title="War log", description="x" * 3000)
    war_log_embed(big, [log_entry("win", opp="O" * 15)] * 25)
    assert len(big) <= EMBED_LIMIT and big.footer.text == f"Showing the latest {len(big.fields)} of 25"
    empty = war_log_embed(discord.Embed(title="War log"), [])
    assert empty.description == "No wars in the log." and not empty.fields


def live_war(state="inWar", cwl=False):
    lineup = [NS(tag=t) for t in ("#A", "#B", "#D", "#E")]
    us = NS(tag="#C", name="Us", badge=NS(url="https://badge/us.png"), members=lineup)
    them = NS(tag="#O", name="Them")
    t = NS(time=NOW)
    return NS(
        state=state,
        clan=them,
        opponent=us,
        is_cwl=cwl,
        start_time=t,
        end_time=t,
        team_size=4,
        attacks_per_member=1 if cwl else 2,
        attacks=[
            NS(attacker_tag="#A", stars=3),
            NS(attacker_tag="#E", stars=2),
            NS(attacker_tag="#X", stars=1),
        ],
    )


def test_remaining_embed_groups_by_attacks_left():
    left = [
        ({"tag": "#A", "name": "Alice", "map_position": 1, "town_hall": 16}, 1),
        ({"tag": "#B", "name": "B_b", "map_position": 2, "town_hall": 15}, 2),
        ({"tag": "#D", "name": "Dee", "map_position": 4, "town_hall": None}, 2),
    ]
    e = remaining_embed(discord.Embed(title="Remaining attacks"), live_war(), "#C", left, {"#B": 42})
    assert (e.author.name, e.author.icon_url) == ("Us", "https://badge/us.png")
    assert e.description.split("\n") == [
        f"War vs **Them** · ends <t:{int(NOW.timestamp())}:R>",
        *attacks_used_rows([3, 2], 8),  # the opponent's attack (#X) isn't ours
        "⏱️ **5** attacks left · **3** players",
        "",
        "**2 attacks left**",
        "**2.** TH15 B\\_b <@42>",
        "**4.** Dee",
        "",
        "**1 attack left**",
        "**1.** TH16 Alice",
    ]
    prep = remaining_embed(discord.Embed(), live_war("preparation", cwl=True), "#C", left[:1])
    assert prep.description.split("\n") == [
        f"CWL vs **Them** · battle day starts <t:{int(NOW.timestamp())}:R>",
        "Nobody can attack until battle day starts.",
    ]
    over = remaining_embed(discord.Embed(), live_war("warEnded"), "#C", left[:1]).description.split("\n")
    assert over[0].startswith("War vs **Them** · ended <t:") and over[3:] == [
        "▼ **1** attack missed · **1** player",
        "",
        "**1 attack missed**",
        "**1.** TH16 Alice",
    ]


def test_the_star_counts_have_rows_that_fit_a_phone(monkeypatch):
    """As one long line, a phone broke it inside three stars or before their number."""
    icons(monkeypatch, "ui_star_new", "ui_star_none")
    three, two, one, none = (war_stars(n) for n in (3, 2, 1, 0))
    assert attacks_used_rows([], 40) == ["⚔️ **0**/40 attacks used"]
    assert attacks_used_rows([3] * 13 + [2], 40) == [
        "⚔️ **14**/40 attacks used",
        f"{three} **13** · {two} **1**",
    ]
    rows = attacks_used_rows([3] * 35 + [2] * 14 + [1] * 12 + [0] * 10, 100)
    assert rows[1:] == [f"{three} **35** · {two} **14**", f"{one} **12** · {none} **10**"]
    assert all(row_width(row) <= PHONE_POINTS for row in rows)


def test_the_star_counts_beside_the_opponents_badge(monkeypatch):
    """The badge leaves the text less room on a phone: two kinds of stars side by side, not three."""
    icons(monkeypatch, "ui_star_new", "ui_star_none")
    war = live_war()
    war.opponent, war.clan = war.clan, war.opponent
    war.opponent.members, war.opponent.badge = [], NS(url="https://badge/them.png")
    for i, m in enumerate(war.clan.members, 1):
        m.name, m.town_hall, m.map_position = f"P{i}", 17, i
    for a in war.attacks:
        a.destruction, a.defender_tag = 50, "#X"
    war.attacks.append(NS(attacker_tag="#B", stars=1, destruction=50, defender_tag="#X"))
    three, two, one = (war_stars(n) for n in (3, 2, 1))
    beside = attacks_embed(war, "#C", discord.Color.blue()).description
    assert f"\n{three} **1** · {two} **1**\n{one} **1**\n" in beside
    alone = remaining_embed(discord.Embed(), war, "#C", []).description
    assert f"\n{three} **1** · {two} **1** · {one} **1**\n" in alone


def test_remaining_embed_when_everyone_is_done():
    done = remaining_embed(discord.Embed(), live_war(), "#C", [])
    assert done.description.split("\n")[3] == "▲ Everyone has used all their attacks."


def many_left(name):
    """Fifty players of that name, every second one with one attack left; linked, and outside the clan."""
    left = [
        ({"tag": f"#{i}", "name": name, "map_position": i, "town_hall": 18}, 1 + i % 2) for i in range(1, 51)
    ]
    return left, {f"#{i}": 10**18 + i for i in range(1, 51)}


def test_remaining_names_everyone_in_a_war_of_fifty(monkeypatch):
    monkeypatch.setattr(EMOJIS, "_by_name", {"th18": f"<:th18:{10**18}>"})
    left, links = many_left("W" * 15)
    e = remaining_embed(
        discord.Embed(title="Remaining attacks"), live_war(), "#C", left, links, outside=links
    )
    text = "\n".join([e.description, *(f.value for f in e.fields)])
    assert [i for i in range(1, 51) if f"**{i}.**" not in text] == []
    assert len(e.description) <= 4096 and len(e) <= 5850  # room for a notice about the API


def test_a_list_too_long_for_discord_says_how_many_are_missing(monkeypatch):
    """Not in a real war: its names have 15 letters at most."""
    monkeypatch.setattr(EMOJIS, "_by_name", {"th18": f"<:th18:{10**18}>"})
    left, links = many_left("N" * 40)
    e = remaining_embed(
        discord.Embed(title="Remaining attacks"), live_war(), "#C", left, links, outside=links
    )
    text = "\n".join([e.description, *(f.value for f in e.fields)])
    shown, missing = text.count("N" * 40), int(re.search(r"\n… and (\d+) more$", text)[1])
    assert shown + missing == 50 and len(e) <= 5850


def test_set_clan_keeps_the_maintenance_notice():
    e = set_clan(discord.Embed(), "Us", "#C", "https://badge/us.png")
    assert (e.author.name, e.author.url, e.author.icon_url) == ("Us", clan_link("#C"), "https://badge/us.png")
    e = discord.Embed()
    e.set_author(name=MAINTENANCE)
    e.set_footer(text="All wars · last 30 days · 3 wars")
    set_clan(e, "Us", "#C", "https://badge/us.png")
    assert e.author.name == MAINTENANCE
    assert (e.footer.text, e.footer.icon_url) == (
        "Us · All wars · last 30 days · 3 wars",
        "https://badge/us.png",
    )


def test_calls_embed():
    war = {
        "clan_tag": "#C",
        "opponent_name": "Them",
        "opponent_tag": "#O",
        "opponent_badge_url": "https://badge/them.png",
        "team_size": 15,
        "war_type": "cwl",
        "cwl_round": 2,
    }
    callers = [
        {"position": 1, "player_tag": "#A", "user_id": 5, "note": "ring_base"},
        {"position": 2, "player_tag": None, "user_id": 6, "note": None},
        {"position": 9, "player_tag": None, "user_id": None, "note": None},
    ]
    enemies = {
        1: {"name": "Xeno", "player_tag": "#X", "town_hall": 16},
        2: {"name": "Yan", "player_tag": "#Y"},
    }
    e = calls_embed(discord.Embed(), war, callers, enemies, {"#X": 2}, {"#A": "Alice"})
    assert (e.title, e.url, e.thumbnail.url) == (
        "CWL round 2 calls vs Them",
        clan_link("#O"),
        "https://badge/them.png",
    )
    assert e.description.split("\n") == [
        "**1.** TH16 Xeno ★★☆ → **Alice** <@5> · _ring\\_base_",
        "**2.** Yan → <@6>",
        "**9.** — → somebody who isn't in this server",
    ]
    assert e.footer.text == "3 of 15 bases claimed"
    empty = calls_embed(discord.Embed(), {**war, "war_type": "random"}, [], {}, {}, {})
    assert empty.title == "War calls vs Them" and empty.description.startswith("No bases claimed yet")


def test_calls_put_the_bases_that_still_need_stars_first():
    """Three empty stars after an attack without one, nothing before the first attack, and one line for
    the bases nobody needs any more."""
    bases = ("Xeno", "Yan", "Zed", "Wes", "Vic")
    enemies = {i: {"name": name, "player_tag": f"#{i}"} for i, name in enumerate(bases, 1)}
    callers = [{"position": i, "player_tag": None, "user_id": i, "note": None} for i in enemies]
    war = {"clan_tag": "#C", "war_type": "random", "team_size": 5}
    e = calls_embed(discord.Embed(), war, callers, enemies, {"#1": 3, "#2": 0, "#4": 2, "#5": 3}, {}, {4, 5})
    assert e.description.split("\n") == [
        "**2.** Yan ☆☆☆ → <@2>",
        "**3.** Zed → <@3>",
        "**4.** Wes ★★☆ → <@4> · free again",
        "",
        "★★★ already: 1, 5",
    ]
    assert e.footer.text == "4 of 5 bases claimed"  # base 5 isn't free: nobody has to attack it again
    done = calls_embed(discord.Embed(), war, callers[:1], enemies, {"#1": 3}, {})
    assert done.description == "★★★ already: 1"


@pytest.mark.parametrize("note", [None, "from the left, with dragons", "x" * 200])
@pytest.mark.parametrize("stars", [{}, {**dict.fromkeys(range(1, 11), 3), **dict.fromkeys(range(11, 31), 1)}])
def test_every_claim_of_a_war_of_fifty_is_listed(monkeypatch, note, stars):
    uploaded = ("th17", "ui_star_old", "ui_star_new", "ui_star_none")
    monkeypatch.setattr(EMOJIS, "_by_name", {n: f"<:{n}:1234567890123456789>" for n in uploaded})
    every = range(1, 51)
    enemies = {i: {"name": f"Their number {i}", "player_tag": f"#E{i}", "town_hall": 17} for i in every}
    callers = [{"position": i, "player_tag": f"#A{i}", "user_id": 10**17 + i, "note": note} for i in every]
    names = {f"#A{i}": f"Our number {i}" for i in every}
    war = {"clan_tag": "#C", "opponent_name": "The other clan", "war_type": "random", "team_size": 50}
    e = calls_embed(discord.Embed(), war, callers, enemies, {f"#E{i}": n for i, n in stars.items()}, names)
    text = "\n".join([e.description, *(f.value for f in e.fields)])
    finished = [i for i, n in stars.items() if n == 3]
    listed = [int(n) for n in re.findall(r"^\*\*(\d+)\.\*\* .* → \*\*Our", text, re.M)]
    assert listed == [i for i in every if i not in finished]
    assert not finished or text.endswith(" already: 1, 2, 3, 4, 5, 6, 7, 8, 9, 10")
    assert text.count("· _") == (len(listed) if note else 0)  # long notes are cut, no claim is
    assert len(e) < 6000 and len(e.description) <= 4096 and all(len(f.value) <= 1024 for f in e.fields)


def test_a_note_cant_hide_a_link_in_the_calls():
    """Any member can write one, and everybody sees the list."""
    note = "[loot](https://a.example) [gems](https://evil.example)"
    callers = [{"position": 1, "player_tag": None, "user_id": 5, "note": note}]
    e = calls_embed(discord.Embed(), {"clan_tag": "#C", "war_type": "random"}, callers, {}, {}, {})
    assert "gems" in e.description and "](" not in e.description


def test_fit_helpers():
    lines = ["a" * 10, "b" * 10, "c" * 10]
    assert fit_more(lines, 32) == "\n".join(lines)
    assert fit_more(lines, 30) == "a" * 10 + "\n… and 2 more"
    assert fit_more(lines, 12) == "… and 3 more"
    assert fit_more(["aaa"], 10) == "aaa"
    e = discord.Embed(description="x" * 5000)
    assert add_fields(e, [("a", "b" * 1000)] * 3) == 0  # no room left in the message
