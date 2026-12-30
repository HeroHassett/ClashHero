"""Roster suggestions: a 0-100 score per candidate from seven factors, weighted per roster
(see ``repos/roster_weights.py`` for the presets and custom weights).

Each factor is 0..1:

- ``cwl``         attack quality in the last N CWL seasons (see :func:`attack_value`), each attack
                  counting less the lower its war league (see ``utils/cwl_leagues.py``)
- ``war``         attack quality in regular (random) wars of the last ``WAR_LOOKBACK_DAYS``, each attack
                  counting less the lower the Town Hall it hit
- ``strength``    Town Hall in the pool (40%), hero levels against the TH max (40%), not rushed (20%)
- ``reliability`` attacks used / available in ended wars of both windows; a missed CWL attack
                  counts as two misses
- ``legend``      "Ranked": attack quality in ranked battles of the last N weeks (without the running legend
                  day), each counting less the lower the league it was made in. No defenses, no trophies
- ``home``        in the roster's clan now, and for how long
- ``activity``    1 if seen within a day, falling linearly to 0 at ``INACTIVE_DAYS``

The history factors (cwl, war, reliability, legend) are blended toward the pool's typical (median) value
with weight ``PRIOR_SAMPLES / (n + PRIOR_SAMPLES)``: one bad attack can't sink a player, and a
player with no history sits at the pool's typical value (flagged "no data"), so the other factors
decide their place. In CWL that's a typical attack in the lowest league the others played in: who has
shown nothing isn't put above who did well there. In ranked it's a typical attack in the player's own
league. A factor nobody in the pool has data for is neutral for everyone, but for the ranked league.
Friendly wars never count.

Everything except the queries at the bottom is pure.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import astuple, dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from clashhero.db import Database
from clashhero.repos import cwl_lookups
from clashhero.repos import ranked_weeks as weeks_repo
from clashhero.repos.roster_weights import FACTORS
from clashhero.repos.rosters import (
    NOT_LINKED,
    SITS_OUT,
    Lineup,
    Reason,
    check_eligibility,
    is_not_participating,
)
from clashhero.repos.stats import join_dates
from clashhero.repos.war import ALL_ATTACKS_SEEN
from clashhero.utils import ranked
from clashhero.utils.cwl_leagues import attack_share
from clashhero.utils.seasons import monday_of

DEFAULT_CWL_SEASONS = 3
WAR_LOOKBACK_DAYS = 180
PRIOR_SAMPLES = 4
ACTIVE_DAYS = 1.0
INACTIVE_DAYS = 14.0
HOME_FULL_DAYS = 30  # days in the roster's clan for full home credit
NEUTRAL = 0.5  # used when nobody in the pool has data for a factor
# How much less a regular-war attack counts with each Town Hall below the highest one hit. More than the
# difference in difficulty: against their own Town Hall, players did about 10% worse at 19 than at 18, 17
# and 16 (December 2026).
TOWN_HALL_STEP = 0.15
# Attack value: (stars + destruction) / 4, times a Town Hall factor (hitting up counts more, a dip
# much less), scaled so the best possible attack (a triple two Town Halls up) is 1.
HIT_UP_BONUS, HIT_UP_CAP = 0.05, 2
DIP_PENALTY, DIP_FLOOR = 0.3, 0.4
_BEST_ATTACK = 1 + HIT_UP_BONUS * HIT_UP_CAP


# ------------------------------------------------------------------ data


@dataclass
class Attacks:
    """Attacks of one kind, added up."""

    count: int = 0
    triples: int = 0
    stars: int = 0
    destruction: float = 0.0
    value: float = 0.0  # sum of what each was worth, 0..1

    def add(self, stars: int, destruction: float, value: float) -> None:
        self.count += 1
        self.triples += stars == 3
        self.stars += stars
        self.destruction += destruction
        self.value += value

    def __add__(self, other: Attacks) -> Attacks:
        return Attacks(*(a + b for a, b in zip(astuple(self), astuple(other), strict=True)))


@dataclass
class History:
    cwl_attacks: int = 0  # CWL attacks in the last N seasons
    cwl_value: float = 0.0  # sum of their attack_value
    cwl_triples: int = 0
    cwl_stars: int = 0
    cwl_destruction: float = 0.0
    cwl_leagues: dict[str | None, Attacks] = field(default_factory=dict)  # by war league, None: not known
    war_attacks: int = 0  # regular-war attacks in the lookback
    war_value: float = 0.0
    war_triples: int = 0
    war_stars: int = 0
    war_destruction: float = 0.0
    war_levels: dict[int | None, Attacks] = field(default_factory=dict)  # by Town Hall hit, None: not known
    # Ranked attacks by the league they were made in; None: one below Legend League I, not known which.
    ranked: dict[str | None, Attacks] = field(default_factory=dict)
    cwl_used: int = 0  # attacks used / available in ended CWL wars of the window
    cwl_available: int = 0
    cwl_elsewhere: dict[str, str] = field(default_factory=dict)  # season -> clan, for looked-up ones
    war_used: int = 0  # ... and in ended regular wars of the lookback
    war_available: int = 0

    @property
    def cwl_avg_stars(self) -> float | None:
        return self.cwl_stars / self.cwl_attacks if self.cwl_attacks else None

    @property
    def war_avg_stars(self) -> float | None:
        return self.war_stars / self.war_attacks if self.war_attacks else None

    @property
    def cwl_avg_destruction(self) -> float | None:
        return self.cwl_destruction / self.cwl_attacks if self.cwl_attacks else None

    @property
    def war_avg_destruction(self) -> float | None:
        return self.war_destruction / self.war_attacks if self.war_attacks else None

    @property
    def war_avg_level(self) -> float | None:
        """The average Town Hall their war attacks hit."""
        known = [(level, a.count) for level, a in self.war_levels.items() if level]
        return sum(level * n for level, n in known) / sum(n for _, n in known) if known else None

    @property
    def ranked_total(self) -> Attacks:
        return sum(self.ranked.values(), Attacks())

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
    placed_by_manager: bool = False  # a roster manager chose that group, not the player
    group_id: int | None = None
    locked: bool = False  # a roster manager locked this signup in its group
    clan_tag: str | None = None
    league: str | None = None  # the ranked one they're in now
    hero_pct: float | None = None  # hero levels / max at their TH (None: not read yet)
    rushed_pct: float | None = None
    joined_at: str | None = None  # since when they've been in the roster's clan
    answer: str | None = None  # the group they chose; a manager can have put them in another one since
    backup: bool = False  # only offered to step in, or (CWL) not for all days: see repos.rosters.is_backup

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
            placed_by_manager=bool(get("placed_by_manager")),
            group_id=get("group_id"),
            locked=bool(get("locked")),
            clan_tag=get("clan_tag"),
            league=get("league"),
            hero_pct=get("hero_pct"),
            rushed_pct=get("rushed_pct"),
            answer=get("answer"),
        )


@dataclass
class Scored:
    candidate: Candidate
    history: History
    parts: dict[str, float] = field(default_factory=dict)  # factor -> 0..1
    no_data: frozenset[str] = frozenset()  # factors at the pool's typical value for lack of data
    weights: Mapping[str, int] = field(default_factory=dict)  # factor -> percent (adds up to 100)
    seen_days: float | None = None
    # What an attack counts in each league, in CWL and in ranked battles.
    league_shares: Mapping[str | None, float] = field(default_factory=dict)
    ranked_shares: Mapping[str | None, float] = field(default_factory=dict)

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


def attack_quality(stars: int, destruction: float) -> float:
    """An attack's stars and destruction, 0..1: 0 stars is 0; otherwise (stars + destruction share) / 4."""
    if not stars or stars <= 0:
        return 0.0
    return (min(stars, 3) + max(0.0, min(100.0, float(destruction or 0))) / 100) / 4


def attack_value(stars: int, destruction: float, attacker_th: int | None, defender_th: int | None) -> float:
    """One war attack's worth, 0..1: its :func:`attack_quality`, more for hitting up (+5% a Town Hall,
    up to two), much less for a dip (-30% a Town Hall, down to 40%). An unknown Town Hall counts as
    equal."""
    diff = (defender_th - attacker_th) if attacker_th and defender_th else 0
    if diff > 0:
        th = 1 + HIT_UP_BONUS * min(diff, HIT_UP_CAP)
    else:
        th = max(DIP_FLOOR, 1 + DIP_PENALTY * diff)
    return min(1.0, attack_quality(stars, destruction) * th / _BEST_ATTACK)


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
    war_type, cwl_season, preparation_start and, for CWL, the war league it was made in (``league``).
    participations: one per (player, ended war) with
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
        stars, destruction = a["stars"] or 0, a["destruction"] or 0
        value = attack_value(stars, destruction, a["attacker_th"], a["defender_th"])
        triple = int(stars == 3)
        if kind == "cwl":
            h.cwl_attacks += 1
            h.cwl_value += value
            h.cwl_triples += triple
            h.cwl_stars += stars
            h.cwl_destruction += destruction
            h.cwl_leagues.setdefault(a["league"], Attacks()).add(stars, destruction, value)
        else:
            h.war_attacks += 1
            h.war_value += value
            h.war_triples += triple
            h.war_stars += stars
            h.war_destruction += destruction
            h.war_levels.setdefault(a["defender_th"], Attacks()).add(stars, destruction, value)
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


@dataclass(frozen=True)
class _Placed:
    """A factor whose attacks count by where they were made (see :func:`_by_place`)."""

    parts: dict[str, float]  # of everybody with attacks on record
    counts: dict[Any, float]  # what an attack counts in each place, 1 in the highest
    typical: float  # what a typical attack here would be worth in the highest
    lowest: float  # the least that anybody's attacks count on average
    usual: float  # what the usual attack here counts


def _by_place(made: Mapping[str, Mapping[Any, Attacks]], shares: Mapping[Any, float | None]) -> _Placed:
    """A factor made of attacks that count by the place they were made in: a war league, a ranked league or
    the Town Hall hit. ``made`` has the attacks of everybody with some, by place, and ``shares`` what one
    counts in each place. The highest counts in full and the others less, so it makes no difference when
    all were in the same. A place that isn't known (None) counts like the usual one here."""
    top = max((s for s in shares.values() if s is not None), default=1.0)
    known = [
        share / top
        for places in made.values()
        for place, a in places.items()
        for share in [shares[place]] * a.count
        if share is not None
    ]
    usual = median(known) if known else 1.0
    counts = {place: usual if share is None else share / top for place, share in shares.items()}
    sizes = {tag: sum(a.count for a in places.values()) for tag, places in made.items()}
    typical = _typical(
        [(sum(a.value for a in places.values()) / sizes[tag], sizes[tag]) for tag, places in made.items()]
    )
    parts: dict[str, float] = {}
    lowest = 1.0 if made else min(counts.values(), default=1.0)
    for tag, places in made.items():
        n = sizes[tag]
        value = sum(counts[place] * a.value for place, a in places.items()) / n
        share = sum(counts[place] * a.count for place, a in places.items()) / n
        parts[tag] = shrink(value, n, typical * share)
        lowest = min(lowest, share)
    return _Placed(parts, counts, typical, lowest, usual)


def _cwl_factor(histories: Mapping[str, History]) -> _Placed:
    made = {
        tag: h.cwl_leagues or {None: Attacks(h.cwl_attacks, value=h.cwl_value)}
        for tag, h in histories.items()
        if h.cwl_attacks
    }
    return _by_place(made, {league: attack_share(league) for places in made.values() for league in places})


def _war_factor(histories: Mapping[str, History]) -> _Placed:
    made = {
        tag: h.war_levels or {None: Attacks(h.war_attacks, value=h.war_value)}
        for tag, h in histories.items()
        if h.war_attacks
    }
    levels = {level for places in made.values() for level in places}
    top = max((level for level in levels if level), default=0)
    return _by_place(
        made, {level: (1 - TOWN_HALL_STEP) ** (top - level) if level else None for level in levels}
    )


def ranked_attacks(league: str | None, h: History) -> dict[str, Attacks]:
    """A player's ranked attacks by the league they count as made in: the one of their week. When that isn't
    known, the one they're in now (``league``); for a player in Legend League I the one below it, where they
    moved up from; and the lowest one whose battles are recorded when that isn't known either, or lower."""
    if ranked.is_legend_one(league):
        below = ranked.LEGEND_TWO
    elif ranked.is_tracked_ranked(league):
        below = ranked.current_name(league or "")
    else:
        below = ranked.LEAGUE_TIERS[ranked.MIN_TRACKED_TIER]
    made: dict[str, Attacks] = {}
    for name, attacks in h.ranked.items():
        there = ranked.current_name(name) if name else below
        made[there] = made.get(there, Attacks()) + attacks
    return made


def _ranked_factor(candidates: Sequence[Candidate], histories: Mapping[str, History]) -> _Placed:
    made = {c.tag: a for c in candidates if (a := ranked_attacks(c.league, histories[c.tag]))}
    # The league they're in now only counts for those without an attack: moving up alone changes nothing.
    leagues = {c.league for c in candidates if c.tag not in made}
    leagues |= {league for places in made.values() for league in places}
    return _by_place(made, {league: ranked.attack_share(league) for league in leagues})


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
    cwl, war, rank = _cwl_factor(hist), _war_factor(hist), _ranked_factor(candidates, hist)
    typical_reliability = _typical(
        [(h.reliability, h.reliability_samples) for h in hist.values() if h.reliability is not None]
    )
    ths = [c.town_hall for c in candidates if c.town_hall]
    th_range = (min(ths), max(ths)) if ths else (0, 0)
    strengths = {c.tag: strength_score(c.town_hall, c.hero_pct, c.rushed_pct, th_range) for c in candidates}
    known = [v for v in strengths.values() if v is not None]
    typical_strength = median(known) if known else NEUTRAL

    out = []
    for c in candidates:
        h = hist[c.tag]
        if (attacks := rank.parts.get(c.tag)) is None:  # the usual ones, made in their own league
            unknown = ranked.attack_share(c.league) is None
            attacks = rank.typical * (rank.lowest if unknown else rank.counts[c.league])
        parts = {
            "cwl": cwl.parts.get(c.tag, cwl.typical * cwl.lowest),
            "war": war.parts.get(c.tag, war.typical * war.usual),
            "legend": attacks,
            "reliability": shrink(h.reliability, h.reliability_samples, typical_reliability),
        }
        no_data = {f for f, made in (("cwl", cwl), ("war", war), ("legend", rank)) if c.tag not in made.parts}
        if h.reliability is None:
            no_data.add("reliability")
        strength = strengths[c.tag]
        parts["strength"] = typical_strength if strength is None else strength
        if strength is None:
            no_data.add("strength")
        if clan_tracked:
            parts["home"] = home_score(c.clan_tag, c.joined_at, roster_clan_tag, now)
        else:
            parts["home"] = NEUTRAL
            no_data.add("home")
        days = days_since(c.last_seen, now)
        parts["activity"] = activity_score(days)
        if days is None:
            no_data.add("activity")
        factors = {f: parts[f] for f in FACTORS}
        out.append(Scored(c, h, factors, frozenset(no_data), weights, days, cwl.counts, rank.counts))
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
        if reason is None and is_not_participating(c.group):
            reason = SITS_OUT
        elif c.locked and not is_not_participating(c.group):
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


def default_rotators(size: int) -> int:
    """How many rotators a CWL team of this size has unless somebody says otherwise: 2 for every 15."""
    return max(1, round(size * 2 / 15))


def pick(
    scored: Sequence[Scored],
    size: int,
    substitutes: int,
    *,
    groups: Lineup[int | None],
    rotators: int | None = None,
) -> Lineup[list[Scored]]:
    """The lineup, by points. On a CWL roster (``rotators`` is a number) the team and then its rotators come
    from who can play all days, and the substitutes from the backups, so there can be none; a team that
    isn't full takes the best backups. In others the substitutes are the next best after the team.

    Locked players stay where a manager put them: in one of the lineup's ``groups`` they take a place (all
    of them, even past its number), locked anywhere else they're never picked."""
    free = [s for s in scored if not s.candidate.locked]
    taken: set[int] = set()

    def part(gid: int | None, room: int, players: Iterable[Scored]) -> list[Scored]:
        got = [s for s in scored if s.candidate.locked and gid is not None and s.candidate.group_id == gid]
        got += [s for s in players if id(s) not in taken][: max(0, room - len(got))]
        taken.update(id(s) for s in got)
        return got

    if rotators is None:
        return Lineup(part(groups.confirmed, size, free), [], part(groups.substitutes, substitutes, free))
    all_days = [s for s in free if not s.candidate.backup]
    backups = [s for s in free if s.candidate.backup]
    return Lineup(
        part(groups.confirmed, size, [*all_days, *backups]),
        part(groups.rotators, rotators, all_days),
        part(groups.substitutes, substitutes, backups),
    )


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


# The war league of a CWL war ``w``: the one recorded for that season. Older seasons have none: then it's
# the next one on record, else the clan's league now, at most a promotion or demotion a season away.
_WAR_LEAGUE = (
    "COALESCE((SELECT l.league FROM cwl_season_leagues l WHERE l.clan_tag = w.clan_tag "
    "AND l.season >= w.cwl_season ORDER BY l.season LIMIT 1), "
    "(SELECT c.war_league FROM clans c WHERE c.clan_tag = w.clan_tag))"
)


async def load_histories(
    db: Database,
    tags: Iterable[str],
    *,
    cwl_seasons: int = DEFAULT_CWL_SEASONS,
    ranked_weeks: int = weeks_repo.DEFAULT_WEEKS,
    now: datetime | None = None,
    lookback_days: int = WAR_LOOKBACK_DAYS,
) -> tuple[dict[str, History], list[str]]:
    """(tag -> History, CWL seasons used) for the given players, from recorded wars and ranked battles.
    What was looked up elsewhere stands in for CWL seasons and ranked weeks without any."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=lookback_days)
    tags = sorted(set(tags))
    # The seasons these players were in: another clan may begin its CWL days before theirs.
    found: set[str] = set()
    for chunk in _chunks(tags):
        found.update(await recent_cwl_seasons(db, cwl_seasons, chunk))
    elsewhere = await cwl_lookups.seasons_elsewhere(db, tags)
    found.update(s.season for s in elsewhere)
    seasons = sorted(found, reverse=True)[:cwl_seasons]
    elsewhere = [s for s in elsewhere if s.season in seasons]
    attacks: list[Any] = []
    participations: list[Any] = []
    window, window_params = _window_sql(seasons, since)
    for chunk in _chunks(tags):
        marks = ", ".join("?" * len(chunk))
        params = [*chunk, *window_params]
        attacks += await db.fetchall(
            "SELECT a.attacker_tag, a.stars, a.destruction, a.attacker_th, a.defender_th, w.war_type, "
            f"w.cwl_season, w.preparation_start, {_WAR_LEAGUE} AS league "
            "FROM war_attacks a JOIN wars w ON w.id = a.war_id "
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
    for s in elsewhere:
        attacks += s.attacks()
        participations += s.participations()
    histories = build_histories(attacks, participations, cwl_seasons=seasons, since=since)
    for s in elsewhere:
        histories[s.player_tag].cwl_elsewhere[s.season] = s.clan_name or s.clan_tag or "another clan"
    await _add_ranked_attacks(db, tags, histories, ranked_weeks, now)
    return histories, seasons


async def _add_ranked_attacks(
    db: Database, tags: Sequence[str], histories: dict[str, History], weeks: int, now: datetime
) -> None:
    """The ranked attacks of the last ``weeks`` weeks, by the league they were made in."""
    first, today = weeks_repo.window(now, weeks)
    known = await weeks_repo.load(db, tags)
    # (player, legend day) -> (league, stars, destruction) of each attack: by the bot's own record, and by
    # the game's log where it was read
    ours: dict[tuple[str, str], list[tuple[str | None, int, float]]] = defaultdict(list)
    the_games: dict[tuple[str, str], list[tuple[str | None, int, float]]] = defaultdict(list)
    for r in await weeks_repo.recorded(db, tags, first, today):
        tag, day = r["player_tag"], r["legend_day"]
        top = r["battle_type"] == "legend"
        league = ranked.LEGEND_ONE if top else weeks_repo.league_of(known.get(tag, {}), monday_of(day))
        ours[tag, day].append((league, r["stars"], r["destruction"] or 0))
    for tag, its_weeks in known.items():
        for week, there in its_weeks.items():
            league = there.league or weeks_repo.league_of(its_weeks, week)
            for day, stars, destruction in there.attacks or ():
                if first <= day < today:
                    the_games[tag, day].append((league, stars, destruction))
    for tag, day in {**ours, **the_games}:
        # Of a day in both the longer one: the bot may only have followed them for a part of it.
        for league, stars, destruction in max(ours[tag, day], the_games[tag, day], key=len):
            attacks = histories.setdefault(tag, History()).ranked.setdefault(league, Attacks())
            attacks.add(stars, destruction, attack_quality(stars, destruction))


async def clan_joins(db: Database, clan_tag: str, tags: Iterable[str]) -> dict[str, str]:
    """tag -> since when they've been in ``clan_tag`` (ISO), for players of whom it's known."""
    since = await join_dates(db, clan_tag)
    return {tag: since[tag] for tag in tags if tag in since}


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
