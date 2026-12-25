"""Roster suggestions: a 0-100 score per candidate from seven factors, weighted per roster
(see ``repos/roster_weights.py`` for the presets and custom weights).

Each factor is 0..1:

- ``cwl``         attack quality in the last N CWL seasons (see :func:`attack_value`)
- ``war``         attack quality in regular (random) wars of the last ``WAR_LOOKBACK_DAYS``
- ``strength``    Town Hall in the pool (40%), hero levels against the TH max (40%), not rushed (20%)
- ``reliability`` attacks used / available in ended wars of both windows; a missed CWL attack
                  counts as two misses
- ``legend``      Legend League tier first, then trophies among the pool's Legend I players
- ``home``        in the roster's clan now, and for how long
- ``activity``    1 if seen within a day, falling linearly to 0 at ``INACTIVE_DAYS``

The history factors (cwl, war, reliability) are blended toward the pool's typical (median) value
with weight ``PRIOR_SAMPLES / (n + PRIOR_SAMPLES)``: one bad attack can't sink a player, and a
player with no history sits at the pool's typical value (flagged "no data"), so the other factors
decide their place. A factor nobody in the pool has data for is neutral for everyone. Friendly
wars never count.

Everything except the queries at the bottom is pure.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from clashhero.db import Database
from clashhero.repos.roster_weights import FACTORS
from clashhero.repos.rosters import (
    NOT_LINKED,
    SITS_OUT,
    Reason,
    check_eligibility,
    is_not_participating,
)
from clashhero.repos.war import ALL_ATTACKS_SEEN
from clashhero.utils.ranked import is_legend_one, tier_key

HISTORY_FACTORS = ("cwl", "war", "reliability")
DEFAULT_CWL_SEASONS = 3
WAR_LOOKBACK_DAYS = 180
PRIOR_SAMPLES = 4
ACTIVE_DAYS = 1.0
INACTIVE_DAYS = 14.0
HOME_FULL_DAYS = 30  # days in the roster's clan for full home credit
NEUTRAL = 0.5  # used when nobody in the pool has data for a factor
LEGEND_ONE_RANGE = (0.6, 1.0)  # worst..best Legend I player in the pool
LEGEND_TWO, LEGEND_THREE = 0.4, 0.2
# Attack value: (stars + destruction) / 4, times a Town Hall factor (hitting up counts more, a dip
# much less), scaled so the best possible attack (a triple two Town Halls up) is 1.
HIT_UP_BONUS, HIT_UP_CAP = 0.05, 2
DIP_PENALTY, DIP_FLOOR = 0.3, 0.4
_BEST_ATTACK = 1 + HIT_UP_BONUS * HIT_UP_CAP


# ------------------------------------------------------------------ data


@dataclass
class History:
    cwl_attacks: int = 0  # CWL attacks in the last N seasons
    cwl_value: float = 0.0  # sum of their attack_value
    cwl_triples: int = 0
    cwl_stars: int = 0
    war_attacks: int = 0  # regular-war attacks in the lookback
    war_value: float = 0.0
    war_triples: int = 0
    war_stars: int = 0
    cwl_used: int = 0  # attacks used / available in ended CWL wars of the window
    cwl_available: int = 0
    war_used: int = 0  # ... and in ended regular wars of the lookback
    war_available: int = 0

    @property
    def cwl_quality(self) -> float | None:
        return self.cwl_value / self.cwl_attacks if self.cwl_attacks else None

    @property
    def war_quality(self) -> float | None:
        return self.war_value / self.war_attacks if self.war_attacks else None

    @property
    def cwl_avg_stars(self) -> float | None:
        return self.cwl_stars / self.cwl_attacks if self.cwl_attacks else None

    @property
    def war_avg_stars(self) -> float | None:
        return self.war_stars / self.war_attacks if self.war_attacks else None

    @property
    def reliability_samples(self) -> int:
        return self.war_available + self.cwl_available

    @property
    def reliability(self) -> float | None:
        """Attacks used / available; a CWL attack weighs double, so a missed one is two misses."""
        available = self.war_available + 2 * self.cwl_available
        return (self.war_used + 2 * self.cwl_used) / available if available else None

    @property
    def empty(self) -> bool:
        return not (self.cwl_attacks or self.war_attacks or self.reliability_samples)


@dataclass
class Candidate:
    tag: str
    name: str
    town_hall: int | None = None
    heroes: int | None = None
    last_seen: str | datetime | None = None
    user_id: int | None = None
    group: str | None = None  # current roster group when already signed up
    signed_up: bool = False
    placed_by_manager: bool = False  # a roster manager chose that group, not the player
    group_id: int | None = None
    locked: bool = False  # a roster manager locked this signup in its group
    clan_tag: str | None = None
    trophies: int | None = None
    league: str | None = None
    hero_pct: float | None = None  # hero levels / max at their TH (None: not read yet)
    rushed_pct: float | None = None
    joined_at: str | None = None  # latest join to the roster's clan
    legend_finish: int | None = None  # trophies at the last finished Legend I season

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Candidate:
        """From a :func:`clashhero.repos.rosters.suggestion_candidate_rows` row."""

        def get(key: str) -> Any:
            try:
                return row[key]
            except (KeyError, IndexError):
                return None

        return cls(
            tag=row["player_tag"],
            name=row["name"] or row["player_tag"],
            town_hall=row["town_hall"],
            heroes=row["heroes_total"],
            last_seen=row["last_seen"],
            user_id=row["user_id"],
            group=row["group_name"],
            signed_up=bool(row["signed_up"]),
            placed_by_manager=bool(get("placed_by_manager")),
            group_id=get("group_id"),
            locked=bool(get("locked")),
            clan_tag=get("clan_tag"),
            trophies=get("trophies"),
            league=get("league"),
            hero_pct=get("hero_pct"),
            rushed_pct=get("rushed_pct"),
        )


@dataclass
class Scored:
    candidate: Candidate
    history: History
    parts: dict[str, float] = field(default_factory=dict)  # factor -> 0..1
    no_data: frozenset[str] = frozenset()  # factors at the pool's typical value for lack of data
    weights: Mapping[str, int] = field(default_factory=dict)  # factor -> percent (adds up to 100)
    seen_days: float | None = None

    @property
    def score(self) -> float:
        return sum(self.weights.get(f, 0) * self.parts.get(f, 0.0) for f in FACTORS)


# ------------------------------------------------------------------ math


def shrink(value: float | None, n: int, neutral: float, k: float = PRIOR_SAMPLES) -> float:
    """Blend ``value`` (observed over ``n`` samples) toward ``neutral``; no samples -> neutral."""
    if value is None or n <= 0:
        return neutral
    w = n / (n + k)
    return w * value + (1 - w) * neutral


def _as_dt(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def days_since(value: str | datetime | None, now: datetime) -> float | None:
    dt = _as_dt(value)
    if dt is None:
        return None
    return max(0.0, (now - dt).total_seconds() / 86400)


def activity_score(days: float | None) -> float:
    """1 within ``ACTIVE_DAYS``, linear down to 0 at ``INACTIVE_DAYS``; unknown is neutral."""
    if days is None:
        return NEUTRAL
    if days <= ACTIVE_DAYS:
        return 1.0
    if days >= INACTIVE_DAYS:
        return 0.0
    return 1 - (days - ACTIVE_DAYS) / (INACTIVE_DAYS - ACTIVE_DAYS)


def attack_value(stars: int, destruction: float, attacker_th: int | None, defender_th: int | None) -> float:
    """One attack's worth, 0..1: 0 stars is 0; otherwise (stars + destruction share) / 4, more for
    hitting up (+5% a Town Hall, up to two), much less for a dip (-30% a Town Hall, down to 40%).
    An unknown Town Hall counts as equal."""
    if not stars or stars <= 0:
        return 0.0
    base = (min(stars, 3) + max(0.0, min(100.0, float(destruction or 0))) / 100) / 4
    diff = (defender_th - attacker_th) if attacker_th and defender_th else 0
    if diff > 0:
        th = 1 + HIT_UP_BONUS * min(diff, HIT_UP_CAP)
    else:
        th = max(DIP_FLOOR, 1 + DIP_PENALTY * diff)
    return min(1.0, base * th / _BEST_ATTACK)


def strength_score(
    town_hall: int | None, hero_pct: float | None, rushed_pct: float | None, th_range: tuple[int, int]
) -> float | None:
    """Town Hall 40% (min..max of the pool -> 0..1; one TH in the pool -> 1), hero levels against
    the TH max 40%, not rushed 20%. Hero and rushed shares not read yet count 0.5. None when the
    Town Hall isn't known (the pool's typical strength stands in)."""
    if not town_hall:
        return None
    lo, hi = th_range
    if hi <= lo:
        th_part = 1.0
    else:
        th_part = min(1.0, max(0.0, (town_hall - lo) / (hi - lo)))
    hero_part = NEUTRAL if hero_pct is None else min(1.0, max(0.0, hero_pct))
    rush_part = NEUTRAL if rushed_pct is None else 1 - min(1.0, max(0.0, rushed_pct))
    return 0.4 * th_part + 0.4 * hero_part + 0.2 * rush_part


# ------------------------------------------------------------------ history


def build_histories(
    attacks: Iterable[Mapping[str, Any]],
    participations: Iterable[Mapping[str, Any]],
    *,
    cwl_seasons: Iterable[str],
    since: datetime,
) -> dict[str, History]:
    """Aggregate per-player history.

    attacks: our side's attacks with attacker_tag, stars, destruction, attacker_th, defender_th,
    war_type, cwl_season, preparation_start. participations: one per (player, ended war) with
    player_tag, war_type, cwl_season, preparation_start, attacks_per_member, used.
    CWL wars count when their season is in ``cwl_seasons``; random wars prepared at or after
    ``since`` count as regular wars. Friendly wars never count."""
    seasons = set(cwl_seasons)
    out: dict[str, History] = {}

    def window(row: Mapping[str, Any]) -> str | None:
        if row["war_type"] == "cwl":
            return "cwl" if row["cwl_season"] in seasons else None
        if row["war_type"] == "random":
            prep = _as_dt(row["preparation_start"])
            return "war" if prep is not None and prep >= since else None
        return None

    for a in attacks:
        kind = window(a)
        if kind is None:
            continue
        h = out.setdefault(a["attacker_tag"], History())
        stars = a["stars"] or 0
        value = attack_value(stars, a["destruction"] or 0, a["attacker_th"], a["defender_th"])
        triple = int(stars == 3)
        if kind == "cwl":
            h.cwl_attacks += 1
            h.cwl_value += value
            h.cwl_triples += triple
            h.cwl_stars += stars
        else:
            h.war_attacks += 1
            h.war_value += value
            h.war_triples += triple
            h.war_stars += stars
    for p in participations:
        kind = window(p)
        if kind is None:
            continue
        allowed = p["attacks_per_member"] or (1 if kind == "cwl" else 2)
        used = min(allowed, p["used"] or 0)
        h = out.setdefault(p["player_tag"], History())
        if kind == "cwl":
            h.cwl_available += allowed
            h.cwl_used += used
        else:
            h.war_available += allowed
            h.war_used += used
    return out


# ------------------------------------------------------------------ scoring


def _typical(observed: Sequence[tuple[float, int]]) -> float:
    """Median of the values with a real sample (tiny samples skew it), else of all; neutral
    when nobody has data."""
    solid = [v for v, n in observed if n >= PRIOR_SAMPLES] or [v for v, _ in observed]
    return median(solid) if solid else NEUTRAL


def _history_raw(h: History) -> dict[str, tuple[float | None, int]]:
    return {
        "cwl": (h.cwl_quality, h.cwl_attacks),
        "war": (h.war_quality, h.war_attacks),
        "reliability": (h.reliability, h.reliability_samples),
    }


def _legend_parts(candidates: Sequence[Candidate]) -> dict[str, float] | None:
    """Legend factor per tag; None when nobody in the pool plays any legend tier."""
    key = {c.tag: tier_key(c.league) if c.league else "" for c in candidates}
    best: dict[str, int] = {}
    for c in candidates:
        now_one = c.trophies if is_legend_one(c.league) else None
        values = [v for v in (c.legend_finish, now_one) if v is not None]
        if is_legend_one(c.league) or c.legend_finish is not None:
            best[c.tag] = max(values, default=0)
    if not best and not any(k in ("legend ii", "legend iii") for k in key.values()):
        return None
    lo, hi = LEGEND_ONE_RANGE
    ranked = sorted(best.values(), reverse=True)
    out: dict[str, float] = {}
    for c in candidates:
        if c.tag in best:
            if len(ranked) == 1:
                out[c.tag] = hi
            else:
                position = sum(1 for v in ranked if v > best[c.tag])
                out[c.tag] = hi - (hi - lo) * position / (len(ranked) - 1)
        elif key[c.tag] == "legend ii":
            out[c.tag] = LEGEND_TWO
        elif key[c.tag] == "legend iii":
            out[c.tag] = LEGEND_THREE
        else:
            out[c.tag] = 0.0
    return out


def home_score(clan_tag: str | None, joined_at: str | None, roster_clan_tag: str, now: datetime) -> float:
    """0 outside the roster's clan; inside, 0.5 on the day they joined rising to 1 after
    ``HOME_FULL_DAYS``; 1 when no join was recorded (there before tracking started)."""
    if not clan_tag or clan_tag != roster_clan_tag:
        return 0.0
    days = days_since(joined_at, now)
    if days is None:
        return 1.0
    return 0.5 + 0.5 * min(days, HOME_FULL_DAYS) / HOME_FULL_DAYS


def score_candidates(
    candidates: Sequence[Candidate],
    histories: Mapping[str, History],
    now: datetime,
    weights: Mapping[str, int],
    *,
    roster_clan_tag: str,
    clan_tracked: bool,
) -> list[Scored]:
    """Score and rank candidates, best first (ties: higher TH, more heroes, name)."""
    hist = {c.tag: histories.get(c.tag) or History() for c in candidates}
    raws = {c.tag: _history_raw(hist[c.tag]) for c in candidates}
    typical = {
        f: _typical([raws[c.tag][f] for c in candidates if raws[c.tag][f][0] is not None])  # type: ignore[misc]
        for f in HISTORY_FACTORS
    }
    ths = [c.town_hall for c in candidates if c.town_hall]
    th_range = (min(ths), max(ths)) if ths else (0, 0)
    legend = _legend_parts(candidates)
    strengths = {c.tag: strength_score(c.town_hall, c.hero_pct, c.rushed_pct, th_range) for c in candidates}
    known = [v for v in strengths.values() if v is not None]
    typical_strength = median(known) if known else NEUTRAL

    out = []
    for c in candidates:
        parts: dict[str, float] = {}
        no_data: set[str] = set()
        for f, (value, n) in raws[c.tag].items():
            parts[f] = shrink(value, n, typical[f])
            if value is None:
                no_data.add(f)
        strength = strengths[c.tag]
        parts["strength"] = typical_strength if strength is None else strength
        if strength is None:
            no_data.add("strength")
        if legend is None:
            parts["legend"] = NEUTRAL
            no_data.add("legend")
        else:
            parts["legend"] = legend[c.tag]
        if clan_tracked:
            parts["home"] = home_score(c.clan_tag, c.joined_at, roster_clan_tag, now)
        else:
            parts["home"] = NEUTRAL
            no_data.add("home")
        days = days_since(c.last_seen, now)
        parts["activity"] = activity_score(days)
        if days is None:
            no_data.add("activity")
        out.append(Scored(c, hist[c.tag], {f: parts[f] for f in FACTORS}, frozenset(no_data), weights, days))
    out.sort(
        key=lambda s: (
            -round(s.score, 6),
            -(s.candidate.town_hall or 0),
            -(s.candidate.heroes or 0),
            s.candidate.name.lower(),
        )
    )
    return out


def split_eligible(
    roster: Mapping[str, Any],
    candidates: Iterable[Candidate],
    *,
    linked: Iterable[str],
    other_rosters: Mapping[str, str],
) -> tuple[list[Candidate], list[tuple[Candidate, Reason]]]:
    """(eligible, [(excluded, reason)]) under the roster's rules: TH/hero limits, linked
    accounts (unless unlinked are allowed) and one roster per category (unless allowed).
    Players who signed up as "Not participating" are left out too. A signup a manager locked
    stays eligible whatever the rules say (it's their call), unless it sits out."""
    linked = set(linked)
    ok: list[Candidate] = []
    excluded: list[tuple[Candidate, Reason]] = []
    for c in candidates:
        reason = check_eligibility(roster, c.town_hall, c.heroes)
        if reason is None and c.signed_up and is_not_participating(c.group):
            reason = SITS_OUT
        elif c.locked and c.signed_up and not is_not_participating(c.group):
            ok.append(c)
            continue
        if reason is None and not roster["allow_unlinked"] and c.tag not in linked:
            reason = NOT_LINKED
        if reason is None and not roster["allow_multi_signup"] and c.tag in other_rosters:
            reason = Reason(f"already on {other_rosters[c.tag]}")
        if reason is None:
            ok.append(c)
        else:
            excluded.append((c, reason))
    return ok, excluded


def pick(
    scored: Sequence[Scored],
    size: int,
    substitutes: int,
    *,
    confirmed_gid: int | None,
    substitute_gid: int | None,
) -> tuple[list[Scored], list[Scored]]:
    """(confirmed, substitutes). Locked players stay where a manager put them: locked in the
    Confirmed group they take Confirmed slots (all of them, even past ``size``), locked in the
    Substitute group they take substitute slots, locked anywhere else they're never picked. The
    others fill the remaining slots by score."""

    def locked_in(gid: int | None) -> list[Scored]:
        if gid is None:
            return []
        return [s for s in scored if s.candidate.locked and s.candidate.group_id == gid]

    free = [s for s in scored if not s.candidate.locked]
    conf = locked_in(confirmed_gid)
    conf += free[: max(0, size - len(conf))]
    taken = {id(s) for s in conf}
    rest = [s for s in free if id(s) not in taken]
    subs = locked_in(substitute_gid)
    subs += rest[: max(0, substitutes - len(subs))]
    return conf, subs


# ------------------------------------------------------------------ queries


async def recent_cwl_seasons(db: Database, count: int, tags: Sequence[str] | None = None) -> list[str]:
    """The ``count`` most recent CWL seasons with a recorded round that has reached its battle day, newest
    first; with ``tags``, only those with one of these players in our lineup."""
    lineup = ""
    if tags is not None:
        lineup = (
            "AND id IN (SELECT war_id FROM war_members WHERE is_opponent = 0 "
            f"AND player_tag IN ({', '.join('?' * len(tags))})) "
        )
    rows = await db.fetchall(
        "SELECT DISTINCT cwl_season FROM wars WHERE war_type = 'cwl' AND cwl_season IS NOT NULL "
        f"AND state != 'preparation' {lineup}ORDER BY cwl_season DESC LIMIT ?",
        (*(tags or ()), count),
    )
    return [r["cwl_season"] for r in rows]


def _chunks(items: Sequence[str], size: int = 400) -> Iterable[Sequence[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _window_sql(seasons: Sequence[str], since: datetime) -> tuple[str, list[Any]]:
    """SQL condition on ``wars w``: a random war prepared since ``since``, or a CWL war of one of
    ``seasons``. Friendly wars never match."""
    cwl = f" OR (w.war_type = 'cwl' AND w.cwl_season IN ({', '.join('?' * len(seasons))}))" if seasons else ""
    return f"((w.war_type = 'random' AND w.preparation_start >= ?){cwl})", [since.isoformat(), *seasons]


async def load_histories(
    db: Database,
    tags: Iterable[str],
    *,
    cwl_seasons: int = DEFAULT_CWL_SEASONS,
    now: datetime | None = None,
    lookback_days: int = WAR_LOOKBACK_DAYS,
) -> tuple[dict[str, History], list[str]]:
    """(tag -> History, CWL seasons used) for the given players, from recorded wars."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=lookback_days)
    tags = sorted(set(tags))
    # The seasons these players were in: another clan may begin its CWL days before theirs.
    found: set[str] = set()
    for chunk in _chunks(tags):
        found.update(await recent_cwl_seasons(db, cwl_seasons, chunk))
    seasons = sorted(found, reverse=True)[:cwl_seasons]
    attacks: list[Any] = []
    participations: list[Any] = []
    window, window_params = _window_sql(seasons, since)
    for chunk in _chunks(tags):
        marks = ", ".join("?" * len(chunk))
        params = [*chunk, *window_params]
        attacks += await db.fetchall(
            "SELECT a.attacker_tag, a.stars, a.destruction, a.attacker_th, a.defender_th, w.war_type, "
            "w.cwl_season, w.preparation_start FROM war_attacks a JOIN wars w ON w.id = a.war_id "
            f"WHERE a.is_opponent = 0 AND a.attacker_tag IN ({marks}) AND {window}",
            params,
        )
        participations += await db.fetchall(
            "SELECT m.player_tag, w.war_type, w.cwl_season, w.preparation_start, "
            "w.attacks_per_member, (SELECT COUNT(*) FROM war_attacks a WHERE a.war_id = w.id "
            " AND a.attacker_tag = m.player_tag AND a.is_opponent = 0) AS used "
            "FROM war_members m JOIN wars w ON w.id = m.war_id "
            f"WHERE m.is_opponent = 0 AND w.state = 'warEnded' AND {ALL_ATTACKS_SEEN} "
            f"AND m.player_tag IN ({marks}) AND {window}",
            params,
        )
    histories = build_histories(attacks, participations, cwl_seasons=seasons, since=since)
    return histories, seasons


async def legend_finishes(db: Database, tags: Iterable[str]) -> dict[str, int]:
    """tag -> trophies at the latest finished Legend League I season on record (players who
    weren't in that season are left out)."""
    tags = sorted(set(tags))
    if not tags:
        return {}
    out: dict[str, int] = {}
    for chunk in _chunks(tags):
        rows = await db.fetchall(
            "SELECT player_tag, trophies FROM season_finishes "
            "WHERE season_id = (SELECT MAX(season_id) FROM season_finishes) "
            f"AND player_tag IN ({', '.join('?' * len(chunk))})",
            chunk,
        )
        out.update({r["player_tag"]: r["trophies"] for r in rows})
    return out


async def clan_joins(db: Database, clan_tag: str, tags: Iterable[str]) -> dict[str, str]:
    """tag -> when they last joined ``clan_tag`` (ISO), for players with a recorded join."""
    tags = sorted(set(tags))
    out: dict[str, str] = {}
    for chunk in _chunks(tags):
        rows = await db.fetchall(
            "SELECT player_tag, MAX(occurred_at) AS joined FROM clan_membership_events "
            f"WHERE clan_tag = ? AND kind = 'join' AND player_tag IN ({', '.join('?' * len(chunk))}) "
            "GROUP BY player_tag",
            (clan_tag, *chunk),
        )
        out.update({r["player_tag"]: r["joined"] for r in rows})
    return out


async def history_counts(
    db: Database, tags: Iterable[str], seasons: Sequence[str], since: datetime
) -> tuple[int, int]:
    """(CWL wars, regular wars) on record in the scoring windows with any of ``tags`` in our
    lineup, those still in preparation left out: how much history the suggestion stands on."""
    tags = sorted(set(tags))
    if not tags:
        return 0, 0
    window, window_params = _window_sql(seasons, since)
    wars: dict[int, str] = {}
    for chunk in _chunks(tags):
        rows = await db.fetchall(
            "SELECT DISTINCT w.id, w.war_type FROM war_members m JOIN wars w ON w.id = m.war_id "
            "WHERE m.is_opponent = 0 AND w.state != 'preparation' "
            f"AND m.player_tag IN ({', '.join('?' * len(chunk))}) AND {window}",
            (*chunk, *window_params),
        )
        wars.update({r["id"]: r["war_type"] for r in rows})
    cwl = sum(1 for kind in wars.values() if kind == "cwl")
    return cwl, len(wars) - cwl
