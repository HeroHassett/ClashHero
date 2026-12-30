"""Ranked league tiers (the 2025+ ranked system).

The API reports a player's ranked league as ``leagueTier`` (e.g. "Legend League I", "Electro League
32"). The top three tiers were "Legend III/II/I" until the Town Hall 19 update (Nov 2026) renamed them
"Legend League III/II/I"; both names are accepted, since stored data still has the old ones.
The legacy ``league`` field now reads "Unranked" for everyone, and coc.py 4.0 doesn't expose
``leagueTier`` yet, so we read it from the raw API payload (the client runs with
``raw_attribute=True``).

Tournament rules (adjust here if Supercell changes them):
- Legend I runs 4-week tournaments (the 28-day game season); 8 attacks + 8 defenses per day, or
  7 + 7 on a player's first Legend I day after promotion. Defenses lose trophies. Trophies reset
  to 5000 at season end, and anyone under 5000 is set back to 5000 at each weekly reset.
- In every tier below Legend I, defenses *gain* trophies (+0 to +40).
- Defenses a player didn't receive by the daily reset are auto-filled by the game ("Auto Defense"
  in the battle log; the API's battle log doesn't list them). In Legend I each costs the average of
  that day's and the previous day's defenses, a held one counting as 0, truncated (Dec 2026: -26.87
  -> -26, -31.67 -> -31); elsewhere the tournament average. A day without any battle gets none, and
  now and then the game doesn't fill one in. The fill comes first, then a Monday reset's floor or
  season reset, so the day ends below 5000 and the next begins at 5000.
- Every other tier runs weekly tournaments (Monday 05:00 UTC to Monday 05:00 UTC).
- Battles per weekly tournament: tiers 1-6: 6, 7-12: 8, 13-18: 10, 19-27: 12, Dragon 28-30: 14,
  Electro 31-33: 18, Legend III: 24, Legend II: 30 (Legend I: 8 per day instead).
- Per-battle tracking covers Dragon League 28 and up.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

# Built-in copy of GET /leaguetiers (index == tier number). The bot replaces it with the live list at
# startup (set_tiers), so tiers Supercell adds later are recognised without a code change.
LEAGUE_TIERS: tuple[str, ...] = (
    "Unranked",
    "Skeleton League 1", "Skeleton League 2", "Skeleton League 3",
    "Barbarian League 4", "Barbarian League 5", "Barbarian League 6",
    "Archer League 7", "Archer League 8", "Archer League 9",
    "Wizard League 10", "Wizard League 11", "Wizard League 12",
    "Valkyrie League 13", "Valkyrie League 14", "Valkyrie League 15",
    "Witch League 16", "Witch League 17", "Witch League 18",
    "Golem League 19", "Golem League 20", "Golem League 21",
    "P.E.K.K.A League 22", "P.E.K.K.A League 23", "P.E.K.K.A League 24",
    "Titan League 25", "Titan League 26", "Titan League 27",
    "Dragon League 28", "Dragon League 29", "Dragon League 30",
    "Electro League 31", "Electro League 32", "Electro League 33",
    "Legend League III", "Legend League II", "Legend League I",
)  # fmt: skip
_LEGEND_RENAMED = re.compile(r"legend league (i{1,3})")


def _key(name: str) -> str:
    """Lookup key for a tier name: lowercase, with "Legend League I" and the pre-Nov 2026 "Legend I"
    sharing one key ("legend i"). The old single "Legend League" (no number) stays as it is."""
    key = " ".join(name.lower().split())
    return _LEGEND_RENAMED.sub(r"legend \1", key) if _LEGEND_RENAMED.fullmatch(key) else key


def _index(names: Sequence[str]) -> dict[str, int]:
    index = {_key(n): i for i, n in enumerate(names)}
    index.setdefault("legend league", len(names) - 1)  # the pre-ranked name of the top league
    return index


_TIER_INDEX = _index(LEAGUE_TIERS)
tier_key = _key  # for matching a stored tier name against a live one

LEGEND_ONE = "Legend League I"
LEGEND_TWO = "Legend League II"  # where players move up to it from
LEGEND_RESET_TROPHIES = 5000  # Legend I's season reset, and its weekly floor
# The least a week in Legend I can end with: every one of its 7 x 8 defenses lost by 40. The weekly
# counts of the leagues below start at 0 and stay under it, so a day's trophies tell the two apart.
LEGEND_ONE_LOWEST = LEGEND_RESET_TROPHIES - 7 * 8 * 40
MIN_TRACKED_TIER = _TIER_INDEX["dragon league 28"]
DAILY_ATTACK_CAP = {"legend i": 8}
WEEKLY_ATTACK_CAP = {"legend ii": 30, "legend iii": 24}
# Battles per weekly tournament for the numbered tiers: (last tier number of the band, cap).
WEEKLY_CAP_BANDS = ((6, 6), (12, 8), (18, 10), (27, 12), (30, 14), (33, 18))


def tier_number(name: str | None) -> int | None:
    return _TIER_INDEX.get(_key(name)) if name else None


FIRST_TIER_ID = 105000000  # the API's id of "Unranked"; the leagues above it count up from there


def league_by_id(tier_id: int) -> str | None:
    """The league with this id, for answers that don't name it; None when it isn't in the list."""
    n = tier_id - FIRST_TIER_ID
    return LEAGUE_TIERS[n] if 0 <= n < len(LEAGUE_TIERS) else None


def trophy_order(league: str | None, trophies: int | None) -> tuple[int, int]:
    """Sort key for players as the game lists them, best first: by league, then by trophies. Below
    Legend League I trophies count from 0 every week, so they only compare within a league. Players
    whose league isn't known come last."""
    tier = tier_number(league)
    return 1 if tier is None else -tier, -(trophies or 0)


def current_name(league: str) -> str:
    """A league as the game calls it now ("Legend II" -> "Legend League II")."""
    n = tier_number(league)
    return LEAGUE_TIERS[n] if n is not None else league


def short_league(league: str) -> str:
    """A league's name for a table: "Legend II", "Electro 33", "PEKKA 23"."""
    return " ".join(w for w in current_name(league).replace(".", "").split() if w != "League")


def league_groups(leagues: Sequence[str | None]) -> list[str]:
    """Each player's league as the heading of a group in a table; none when no league is known, as at
    the end of a past season."""
    if not any(leagues):
        return []
    return [current_name(league) if league else "League not known" for league in leagues]


def split_tier(league: str) -> tuple[str, str]:
    """A league without the number of its tier, and that number: "Dragon League 29" -> ("Dragon League",
    "29"). Legend League's tiers have none, and stay leagues of their own."""
    name, _, number = league.rpartition(" ")
    return (name, number) if number.isdigit() else (league, "")


def is_tracked_ranked(name: str | None) -> bool:
    """Tiers where per-battle tracking is meaningful (Dragon League 28 and up)."""
    n = tier_number(name)
    return n is not None and n >= MIN_TRACKED_TIER


# How many of a group's 100 players move up at the end of a week, as of the update of November 2026.
# Legend League's numbers are Supercell's, the others a fan site's:
# https://supercell.com/en/games/clashofclans/blog/news/big-changes-are-coming-to-ranked-this-april
# https://igitems.com/clashofclans/leagues
PROMOTED = {"legend ii": 3, "legend iii": 5, "electro league 33": 15}
PROMOTED_HIGH = 20  # from Dragon League 29 to Electro League 32
PROMOTED_LOW = 25  # in Dragon League 28, and at least as many below it
# How much less a ranked attack says about a player than one made a league higher: this, divided by that
# number. So 25% between Legend League I and II, 15% between II and III, and 3 to 5% further down.
RANKED_STEP = 0.75


def attack_share(league: str | None) -> float | None:
    """What a ranked attack counts in this league next to the same one in Legend League I (1); None when
    the league isn't known."""
    tier = tier_number(league)
    if tier is None:
        return None
    share = 1.0
    for n, name in enumerate(LEAGUE_TIERS[tier : tier_number(LEGEND_ONE)], tier):
        usual = PROMOTED_HIGH if n > MIN_TRACKED_TIER else PROMOTED_LOW
        share *= 1 - RANKED_STEP / PROMOTED.get(_key(name), usual)
    return share


def is_legend_tier(name: str | None) -> bool:
    return bool(name) and name.lower().startswith("legend")


def is_legend_one(name: str | None) -> bool:
    return bool(name) and _key(name) in ("legend i", "legend league")


def set_tiers(names: Sequence[str]) -> list[str]:
    """Replace the tier list with the live one from ``GET /leaguetiers`` (ordered by id).

    Returns names that weren't in the previous list. Ignores obviously broken input.
    """
    global LEAGUE_TIERS, _TIER_INDEX, MIN_TRACKED_TIER
    cleaned = tuple(n for n in names if n)
    if len(cleaned) < 2:
        return []
    added = [n for n in cleaned if _key(n) not in _TIER_INDEX]
    LEAGUE_TIERS = cleaned
    _TIER_INDEX = _index(cleaned)
    MIN_TRACKED_TIER = _TIER_INDEX.get("dragon league 28", MIN_TRACKED_TIER)
    return added


FIRST_DAY_CAP = 7  # first Legend I day after promotion


def daily_attack_cap(name: str | None, first_day: bool = False) -> int | None:
    """Attacks (and defenses) allowed per legend day, or None when the tier has no daily cap."""
    cap = DAILY_ATTACK_CAP.get(_key(name)) if name else None
    return FIRST_DAY_CAP if cap is not None and first_day else cap


# After the reset the game takes auto defenses off one player after another; it has taken 20 minutes.
AUTO_DEFENSES_TAKE = timedelta(minutes=20)
# By then ClashHero has read everybody's as well.
AUTO_DEFENSES_SHOWN = AUTO_DEFENSES_TAKE + timedelta(minutes=5)


def auto_defense_trophies(defenses: Sequence[int]) -> int | None:
    """What each Legend I auto defense costs: the average of ``defenses`` (the trophies of the
    day's and the previous day's real defenses), truncated toward zero as the game does. None when
    there's nothing to average."""
    if not defenses:
        return None
    total = sum(defenses)
    each = abs(total) // len(defenses)
    return -each if total < 0 else each


def weekly_attack_cap(name: str | None) -> int | None:
    """Battles (attacks, and likewise defenses) per weekly tournament, or None for Legend I (which
    has a daily cap) and unknown tiers. Numbered tiers read their number from the name
    ("Electro League 32"), so a reordered tier list doesn't shift them."""
    if not name:
        return None
    if (cap := WEEKLY_ATTACK_CAP.get(_key(name))) is not None:
        return cap
    m = re.search(r"(\d+)\s*$", name)
    number = int(m.group(1)) if m else None
    if number is None or number < 1:
        return None
    return next((cap for last, cap in WEEKLY_CAP_BANDS if number <= last), None)


def league_icon(obj: Any) -> str | None:
    raw = getattr(obj, "_raw_data", None)
    if isinstance(raw, dict) and isinstance(raw.get("leagueTier"), dict):
        return (raw["leagueTier"].get("iconUrls") or {}).get("small")
    league = getattr(obj, "league", None)
    return getattr(getattr(league, "icon", None), "url", None)


def league_name(obj: Any) -> str | None:
    """Ranked league name for a coc.py Player/ClanMember/RankedPlayer.

    Prefers ``leagueTier`` from the raw payload; falls back to the legacy ``league`` field.
    """
    raw = getattr(obj, "_raw_data", None)
    if isinstance(raw, dict):
        tier = raw.get("leagueTier")
        if isinstance(tier, dict) and tier.get("name"):
            return tier["name"]
    league = getattr(obj, "league", None)
    return getattr(league, "name", None) if league is not None else None
