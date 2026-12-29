"""Roster suggestions: a 0-100 score per candidate from seven factors, weighted per roster
(see ``repos/roster_weights.py`` for the presets and custom weights).

Each factor is 0..1:

- ``cwl``         attack quality in the last N CWL seasons (see :func:`attack_value`), each attack
                  counting less the lower its war league (see ``utils/cwl_leagues.py``)
- ``war``         attack quality in regular (random) wars of the last ``WAR_LOOKBACK_DAYS``
- ``strength``    Town Hall in the pool (40%), hero levels against the TH max (40%), not rushed (20%)
- ``reliability`` attacks used / available in ended wars of both windows; a missed CWL attack
                  counts as two misses
- ``legend``      attack quality in ranked battles of the last ``LEGEND_DAYS`` legend days, without the
                  running one, each counting less the lower its tier. No defenses, no trophies
- ``home``        in the roster's clan now, and for how long
- ``activity``    1 if seen within a day, falling linearly to 0 at ``INACTIVE_DAYS``

The history factors (cwl, war, reliability) are blended toward the pool's typical (median) value
with weight ``PRIOR_SAMPLES / (n + PRIOR_SAMPLES)``: one bad attack can't sink a player, and a
player with no history sits at the pool's typical value (flagged "no data"), so the other factors
decide their place. In CWL that's a typical attack in the lowest league the others played in: who has
shown nothing isn't put above who did well there. A factor nobody in the pool has data for is neutral
for everyone. Friendly wars never count.

Everything except the queries at the bottom is pure.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import astuple, dataclass, field
from datetime import UTC, date, datetime, timedelta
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
from clashhero.repos.stats import join_dates
from clashhero.repos.war import ALL_ATTACKS_SEEN
from clashhero.utils.cwl_leagues import attack_share
from clashhero.utils.ranked import LEGEND_ONE, is_tracked_ranked, tier_number
from clashhero.utils.seasons import legend_day_id

HISTORY_FACTORS = ("war", "reliability")  # and "cwl", where the league counts too
DEFAULT_CWL_SEASONS = 3
WAR_LOOKBACK_DAYS = 180
PRIOR_SAMPLES = 4
ACTIVE_DAYS = 1.0
INACTIVE_DAYS = 14.0
HOME_FULL_DAYS = 30  # days in the roster's clan for full home credit
NEUTRAL = 0.5  # used when nobody in the pool has data for a factor
LEGEND_DAYS = 30  # finished legend days whose attacks count
# How much less a ranked attack counts with each tier below Legend League I: the same players' attacks were
# worth 13% less there than in the tiers they came from (December 2026).
TIER_STEP = 0.1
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
    legend_top: Attacks = field(default_factory=Attacks)  # ranked attacks in Legend League I
    legend_below: Attacks = field(default_factory=Attacks)  # ... and in the tiers below it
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
    def cwl_avg_destruction(self) -> float | None:
        return self.cwl_destruction / self.cwl_attacks if self.cwl_attacks else None

    @property
    def war_avg_destruction(self) -> float | None:
        return self.war_destruction / self.war_attacks if self.war_attacks else None

    @property
    def legend_attacks(self) -> Attacks:
        return self.legend_top + self.legend_below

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
        )


@dataclass
class Scored:
    candidate: Candidate
    history: History
    parts: dict[str, float] = field(default_factory=dict)  # factor -> 0..1
    no_data: frozenset[str] = frozenset()  # factors at the pool's typical value for lack of data
    weights: Mapping[str, int] = field(default_factory=dict)  # factor -> percent (adds up to 100)
    seen_days: float | None = None
    league_shares: Mapping[str | None, float] = field(
        default_factory=dict
    )  # what a CWL attack counts in each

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


def tier_share(league: str | None) -> float:
    """What a ranked attack counts in this tier next to the same one in Legend League I (1); 0 without a
    tier and in those too low for their battles to be recorded."""
    tier, top = tier_number(league), tier_number(LEGEND_ONE)
    if tier is None or top is None or not is_tracked_ranked(league):
        return 0.0
    return max(0.0, 1 - TIER_STEP * max(0, top - tier))


def below_share(league: str | None) -> float:
    """What the ranked attacks below Legend League I count of a player who is in ``league`` now: as much as
    in that tier, and when it's Legend League I as in the one below it, where they moved up from."""
    return min(tier_share(league), 1 - TIER_STEP)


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
        "war": (h.war_quality, h.war_attacks),
        "reliability": (h.reliability, h.reliability_samples),
    }


def _cwl_parts(histories: Mapping[str, History]) -> tuple[dict[str, float], float, dict[str | None, float]]:
    """(CWL factor of who has CWL attacks, the one of who has none, what an attack counts in each league).

    The highest league anybody attacked in counts in full and the others less, so it makes no difference
    when all were in the same. An attack in a league that isn't known counts like the usual one here."""
    leagues = {
        tag: h.cwl_leagues or {None: Attacks(h.cwl_attacks, value=h.cwl_value)}
        for tag, h in histories.items()
        if h.cwl_attacks
    }
    shares = {league: attack_share(league) for made in leagues.values() for league in made}
    top = max((s for s in shares.values() if s is not None), default=1.0)
    known = [
        share / top
        for made in leagues.values()
        for league, a in made.items()
        for share in [shares[league]] * a.count
        if share is not None
    ]
    usual = median(known) if known else 1.0
    counts = {league: usual if share is None else share / top for league, share in shares.items()}
    typical = _typical(
        [(h.cwl_value / h.cwl_attacks, h.cwl_attacks) for h in histories.values() if h.cwl_attacks]
    )
    parts: dict[str, float] = {}
    lowest = 1.0
    for tag, made in leagues.items():
        n = sum(a.count for a in made.values())
        value = sum(counts[league] * a.value for league, a in made.items()) / n
        share = sum(counts[league] * a.count for league, a in made.items()) / n
        parts[tag] = shrink(value, n, typical * share)
        lowest = min(lowest, share)
    return parts, typical * lowest, counts


def _legend_parts(
    candidates: Sequence[Candidate], histories: Mapping[str, History]
) -> tuple[dict[str, float], set[str]] | None:
    """(Legend factor per tag, who has no attacks on record though their tier counts or isn't known); None
    when nobody has any."""
    made = {c.tag: histories[c.tag].legend_attacks for c in candidates}
    observed = [(a.value / a.count, a.count) for a in made.values() if a.count]
    if not observed:
        return None
    typical = _typical(observed)
    parts: dict[str, float] = {}
    lowest = 1.0
    for c in candidates:
        h, n = histories[c.tag], made[c.tag].count
        if n:
            below = below_share(c.league)
            value = (h.legend_top.value + below * h.legend_below.value) / n
            share = (h.legend_top.count + below * h.legend_below.count) / n
            parts[c.tag] = shrink(value, n, typical * share)
            lowest = min(lowest, share)
    no_data: set[str] = set()
    for c in candidates:
        if c.tag not in parts:
            share = tier_share(c.league) if c.league else lowest  # no league: it isn't read yet
            parts[c.tag] = typical * share
            if share:
                no_data.add(c.tag)
    return parts, no_data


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
    cwl, no_cwl, league_shares = _cwl_parts(hist)
    legend = _legend_parts(candidates, hist)
    strengths = {c.tag: strength_score(c.town_hall, c.hero_pct, c.rushed_pct, th_range) for c in candidates}
    known = [v for v in strengths.values() if v is not None]
    typical_strength = median(known) if known else NEUTRAL

    out = []
    for c in candidates:
        parts = {"cwl": cwl.get(c.tag, no_cwl)}
        no_data = set() if c.tag in cwl else {"cwl"}
        for f, (value, n) in raws[c.tag].items():
            parts[f] = shrink(value, n, typical[f])
            if value is None:
                no_data.add(f)
        strength = strengths[c.tag]
        parts["strength"] = typical_strength if strength is None else strength
        if strength is None:
            no_data.add("strength")
        parts["legend"] = NEUTRAL if legend is None else legend[0][c.tag]
        if legend is None or c.tag in legend[1]:
            no_data.add("legend")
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
        out.append(Scored(c, hist[c.tag], factors, frozenset(no_data), weights, days, league_shares))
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
    histories = build_histories(attacks, participations, cwl_seasons=seasons, since=since)
    await _add_legend_attacks(db, tags, histories, now)
    return histories, seasons


async def _add_legend_attacks(
    db: Database, tags: Sequence[str], histories: dict[str, History], now: datetime
) -> None:
    """The ranked attacks of the last ``LEGEND_DAYS`` finished legend days. The running day is left out:
    not everybody has made all their attacks yet."""
    today = legend_day_id(now)
    first = (date.fromisoformat(today) - timedelta(days=LEGEND_DAYS)).isoformat()
    for chunk in _chunks(tags):
        rows = await db.fetchall(
            "SELECT player_tag, battle_type, stars, destruction FROM legend_events "
            "WHERE kind = 'attack' AND stars IS NOT NULL AND legend_day >= ? AND legend_day < ? "
            f"AND player_tag IN ({', '.join('?' * len(chunk))})",
            (first, today, *chunk),
        )
        for r in rows:
            h = histories.setdefault(r["player_tag"], History())
            made = h.legend_top if r["battle_type"] == "legend" else h.legend_below
            stars, destruction = r["stars"], r["destruction"] or 0
            made.add(stars, destruction, attack_quality(stars, destruction))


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
