"""How much each scoring factor counts when /roster suggest ranks players: four presets, or custom
weights a roster manager set. Weights are whole percentages that add up to 100, stored per roster
(``rosters.scoring_preset`` and ``rosters.scoring_weights``; NULL = the category's default)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from clashhero.utils.style import SEP

FACTORS: tuple[str, ...] = ("cwl", "war", "strength", "reliability", "legend", "home", "activity")
LABELS = {
    "cwl": "CWL",
    "war": "War",
    "strength": "Strength",
    "reliability": "Reliability",
    "legend": "Legend",
    "home": "Home clan",
    "activity": "Activity",
}
# What each factor measures, for the scoring panel and the breakdown.
EXPLAIN = {
    "cwl": "Attack quality in recent CWL seasons: stars, destruction, hitting up",
    "war": "Attack quality in regular wars of the last 180 days",
    "strength": "Town Hall, hero levels against the max, and not rushed",
    "reliability": "Attacks used out of attacks available (a missed CWL hit counts double)",
    "legend": "Legend League tier, then trophies",
    "home": "In the roster's clan now, and for how long",
    "activity": "Days since last seen",
}


def _w(*values: int) -> dict[str, int]:
    return dict(zip(FACTORS, values, strict=True))


PRESETS: dict[str, tuple[str, dict[str, int]]] = {
    "cwl_first": ("CWL first", _w(35, 25, 20, 10, 5, 5, 0)),
    "balanced": ("Balanced", _w(25, 25, 20, 15, 0, 5, 10)),
    "strength_first": ("Strength first", _w(15, 15, 50, 10, 0, 0, 10)),
    "legends": ("Legends", _w(25, 15, 20, 10, 30, 0, 0)),
}
_CATEGORY_DEFAULTS = {"cwl": "cwl_first", "esports": "cwl_first", "war": "balanced", "trophy": "legends"}


def default_preset(category: str | None) -> str:
    return _CATEGORY_DEFAULTS.get(category or "", "balanced")


@dataclass(frozen=True)
class ScoringSetting:
    preset: str  # a PRESETS key: the preset chosen, or the one custom weights started from
    weights: dict[str, int]

    @property
    def custom(self) -> bool:
        return self.weights != PRESETS[self.preset][1]

    @property
    def label(self) -> str:
        name = PRESETS[self.preset][0]
        return f"Custom (from {name})" if self.custom else name


def preset_setting(preset: str) -> ScoringSetting:
    return ScoringSetting(preset, dict(PRESETS[preset][1]))


def _valid(weights: Any) -> bool:
    return (
        isinstance(weights, dict)
        and set(weights) == set(FACTORS)
        and all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100 for v in weights.values())
        and sum(weights.values()) == 100
    )


def scoring_setting(roster: Mapping[str, Any]) -> ScoringSetting:
    """The roster's scoring. Anything missing or invalid (unknown preset, weights that aren't
    JSON, miss a factor or don't add up to 100) gives the category's default preset."""
    fallback = preset_setting(default_preset(_get(roster, "category")))
    preset, raw = _get(roster, "scoring_preset"), _get(roster, "scoring_weights")
    if preset is not None and preset not in PRESETS:
        return fallback
    preset = preset or fallback.preset
    if raw is None:
        return preset_setting(preset)
    try:
        weights = json.loads(raw)
    except (TypeError, ValueError):
        return fallback
    if not _valid(weights):
        return fallback
    return ScoringSetting(preset, {f: weights[f] for f in FACTORS})


def _get(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def encode(weights: Mapping[str, int]) -> str:
    """JSON for ``rosters.scoring_weights``, in FACTORS order."""
    return json.dumps({f: int(weights[f]) for f in FACTORS})


def _largest_remainder(total: int, shares: Mapping[str, float]) -> dict[str, int]:
    """Split ``total`` in proportion to ``shares`` as whole numbers that add up to ``total``;
    leftover units go to the largest fractions (ties in FACTORS order)."""
    size = sum(shares.values())
    exact = {f: total * s / size for f, s in shares.items()}
    out = {f: int(v) for f, v in exact.items()}
    left = total - sum(out.values())
    order = sorted(shares, key=lambda f: (-(exact[f] - out[f]), FACTORS.index(f)))
    for f in order[:left]:
        out[f] += 1
    return out


def set_factor(weights: Mapping[str, int], factor: str, value: int) -> dict[str, int]:
    """``factor`` set to ``value`` (clamped to 0..100); the others are rescaled in proportion so
    the total stays 100. When the others are all 0, the rest is split evenly."""
    value = max(0, min(100, int(value)))
    others = [f for f in FACTORS if f != factor]
    shares = {f: float(weights.get(f, 0)) for f in others}
    if sum(shares.values()) <= 0:
        shares = dict.fromkeys(others, 1.0)
    rest = _largest_remainder(100 - value, shares)
    return {f: (value if f == factor else rest[f]) for f in FACTORS}


def describe(weights: Mapping[str, int]) -> str:
    """ "CWL 35% · War 25% · ..." (factors at 0 left out)."""
    return SEP.join(f"{LABELS[f]} {weights[f]}%" for f in FACTORS if weights.get(f))
