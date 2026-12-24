"""Draw the three cards that the website and the README show.

    uv run python scripts/draw_website_cards.py

The bot's own code draws them, with made-up players and clans, so they look as they do in Discord.
Only clan badges and the game's icons are missing: Supercell's art isn't published here. Each card
is saved twice: ``name.webp`` in full size and ``name-1200.webp``, 1200 pixels wide, for the pages.
Run this again when one of the cards changes. If its height did, docs/index.html needs the new one
too (tests/test_website.py says so).
"""

from __future__ import annotations

import io
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from clashhero.cogs.legends import season_card
from clashhero.repos.legends import DayStats, Hit, SeasonDay, SeasonSummary
from clashhero.services import cards
from clashhero.services.battlelog import estimate_legend_result
from clashhero.utils.cwl_leagues import place_medals, zone
from clashhero.utils.seasons import season_by_id

PICTURES = Path(__file__).resolve().parents[1] / "docs" / "assets" / "img"
ON_THE_PAGE = 1200  # pixels wide: sharp in the widest column and on a phone
CLAN = "Iron Ravens"

# Stars and destruction after five rounds of 15 against 15: the stars of all attacks, and 10 for
# each war won (5, 4, 3, 3, 2, 2, 1 and none).
CWL = [
    (CLAN, 246, 7194),
    ("Northwatch", 233, 7032),
    ("Ember Court", 221, 6902),
    ("Last Stand", 208, 6788),
    ("Quiet Storm", 199, 6721),
    ("Stonebreakers", 187, 6515),
    ("Dusk Patrol", 171, 6295),
    ("Old Guard", 158, 6090),
]

# A season in Legend League I from Nov 30, 2026, a line for each day: the trophies won in attacks,
# the ones lost in defenses, and the global rank at its end (on the last line, now). The ranks are
# what that many trophies were worth on those days.
SEASON = """
24 40 27 40 40 40 40 29 | 27 30 15 40 40 30 25 32 | 1842
27 40 40 40 14 26 40 40 | 40 13 40 26 15 25 40 40 | 1423
31 30 32 40 40 31 40 40 | 30 32 31 40 28 40 40 22 | 1220
40 40 40 40 13 28 40 40 | 28 27 40 40 40 40 32 25 | 1303
14 30 40 40 27 40 40 40 | 29 40 40 40 29 26 32 40 | 1653
30 40 40 28 22 40 40 40 | 27 40 30 13 32 40 13 40 | 918
40 26 29 40 26 40 40 40 | 40 30 40 40 40 26 28 40 | 1094
31 27 40 40 40 40 40 40 | 40 32 27 31 40 40 30 40 | 944
40 40 40 40 23 30 40 25 | 30 40 40 31 21 15 28 40 | 675
40 40 40 40 40 26 40 40 | 27 40 40 14 40 29 30 15 | 273
40 26 40 30 40 32 27 40 | 21 25 26 26 19 29 40 40 | 162
40 40 21 40 40 13 26 40 | 40 40 32 24 27 31 29 40 | 204
20 40 40 40 40 40 25 31 | 31 26 26 40 24 40 28 40 | 186
40 32 40 40 15 29 40 27 | 31 40 40 25 20 30 14 31 | 137
32 40 40 40 31 14 26 40 | 40 40 20 40 27 20 40 40 | 176
28 29 30 28 32 40 40 24 | 23 15 31 29 40 40 40 32 | 190
27 40 40 14 30 40 40 27 | 40 31 40 40 31 31 28 40 | 287
22 40 40 40 32 40 40 40 | 40 26 40 30 30 30 14 31 | 178
40 40 40 27 40 40 40 29 | 40 30 28 40 30 27 30 28 | 129
40 26 40 40 30 40 40 40 | 31 28 30 31 25 31 29 31 | 96
13 15 40 40 23 14 40 40 | 40 13 40 29 40 25 19 40 | 110
40 40 25 40 40 30 40 27 | 40 29 13 25 31 30 40 40 | 93
22 40 40 40 28 | 40 32 40 29 | 84
"""

# What a clan's members did in each hour of the day, in a week.
ACTIONS = "47 29 16 8 5 11 24 38 52 61 70 83 97 92 86 101 124 157 198 223 211 172 118 76"


def cwl_standings() -> bytes:
    league = "Master League I"
    rows = [
        cards.CardRow(place, zone(league, place, len(CWL)), name, None, stars, destruction)
        for place, (name, stars, destruction) in enumerate(CWL, 1)
    ]
    return cards.render_cwl_standings(
        season="December 2026",
        round_label="5/7",
        league=league,
        rows=rows,
        highlight=CLAN,
        medals=f"Medals projected: {place_medals(league, 1)}",
    )


def legend_season() -> bytes:
    tag = "#VALKOR"  # real tags have neither A, K nor O
    window = season_by_id("2026-11-30")
    days, ranks, trophies = [], {}, 5000
    for i, line in enumerate(SEASON.split("\n")[1:-1]):
        won, lost, rank = line.split("|")
        attacks = [_battle("attack", int(t)) for t in won.split()]
        defenses = [_battle("defense", -int(t)) for t in lost.split()]
        stats = DayStats(
            tag,
            [h.trophies for h in attacks],
            [h.trophies for h in defenses],
            attack_hits=attacks,
            defense_hits=defenses,
        )
        day = (window.start + timedelta(days=i)).date().isoformat()
        days.append(SeasonDay(day, trophies, trophies + stats.net, stats))
        ranks[day] = int(rank)
        trophies += stats.net
    card = season_card(
        name="Valkor",
        tag=tag,
        window=window,
        summary=SeasonSummary(days),
        now=window.start + timedelta(days=len(days) - 1, hours=15),
        trophies_now=trophies,
        league="Legend League I",
        rank_now=ranks.pop(days[-1].day),
        day_ranks=ranks,
    )
    return cards.render_legend_season(replace(card, clan_name=CLAN))


def _battle(kind: str, trophies: int) -> Hit:
    stars, destruction = estimate_legend_result(trophies)
    return Hit(kind, trophies, stars=stars, destruction=destruction)


def clan_activity() -> bytes:
    hours = tuple(int(n) for n in ACTIONS.split())
    return cards.render_activity(cards.ActivityCard(CLAN, ("#RAVENS",), hours, "UTC"))


CARDS = {"cwl-standings": cwl_standings, "legend-season": legend_season, "clan-activity": clan_activity}


def main() -> None:
    for name, draw in CARDS.items():
        full = Image.open(io.BytesIO(draw())).convert("RGB")
        size = (ON_THE_PAGE, round(full.height * ON_THE_PAGE / full.width))
        for file, image in ((name, full), (f"{name}-1200", full.resize(size, Image.Resampling.LANCZOS))):
            path = PICTURES / f"{file}.webp"
            image.save(path, quality=80, method=6)
            print(f"{path.name}: {image.width} x {image.height}, {path.stat().st_size / 1000:.0f} KB")


if __name__ == "__main__":
    main()
