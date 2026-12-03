"""Roster scoring presets and custom weights (repos/roster_weights.py)."""

import pytest

from clashhero.repos.roster_weights import (
    FACTORS,
    LABELS,
    PRESETS,
    default_preset,
    describe,
    encode,
    scoring_setting,
    set_factor,
)

CWL_FIRST = {"cwl": 35, "war": 25, "strength": 20, "reliability": 10, "legend": 5, "home": 5, "activity": 0}


def test_presets_sum_to_100_in_factor_order():
    assert FACTORS == ("cwl", "war", "strength", "reliability", "legend", "home", "activity")
    assert list(LABELS) == list(FACTORS)
    for _, w in PRESETS.values():
        assert list(w) == list(FACTORS) and sum(w.values()) == 100
    assert PRESETS["cwl_first"] == ("CWL first", CWL_FIRST)
    assert [label for label, _ in PRESETS.values()] == ["CWL first", "Balanced", "Strength first", "Legends"]
    assert PRESETS["legends"][1]["legend"] == 30 and PRESETS["strength_first"][1]["strength"] == 50


def test_default_preset_per_category():
    assert [default_preset(c) for c in ("cwl", "esports", "war", "trophy", "other")] == [
        "cwl_first", "cwl_first", "balanced", "legends", "balanced",
    ]  # fmt: skip


def test_set_factor_rescales_others_with_largest_remainder():
    assert set_factor(CWL_FIRST, "cwl", 50) == {
        "cwl": 50, "war": 19, "strength": 15, "reliability": 8, "legend": 4, "home": 4, "activity": 0,
    }  # fmt: skip


def test_set_factor_from_all_on_one_splits_evenly():  # Review Focus 2
    one = {f: (100 if f == "cwl" else 0) for f in FACTORS}
    assert set_factor(one, "cwl", 40) == {"cwl": 40, **{f: 10 for f in FACTORS if f != "cwl"}}
    uneven = set_factor(one, "cwl", 0)
    assert uneven["cwl"] == 0 and sum(uneven.values()) == 100
    assert {v for f, v in uneven.items() if f != "cwl"} == {16, 17}


def test_set_factor_clamps():
    assert set_factor(CWL_FIRST, "war", 150)["war"] == 100
    assert set_factor(CWL_FIRST, "war", -5)["war"] == 0
    assert sum(set_factor(CWL_FIRST, "war", -5).values()) == 100


def test_setting_labels_and_defaults():
    assert (
        scoring_setting({"category": "trophy", "scoring_preset": None, "scoring_weights": None}).label
        == "Legends"
    )
    same = scoring_setting(
        {"category": "cwl", "scoring_preset": "cwl_first", "scoring_weights": encode(CWL_FIRST)}
    )
    assert (same.custom, same.label) == (False, "CWL first")
    changed = scoring_setting(
        {
            "category": "cwl",
            "scoring_preset": "cwl_first",
            "scoring_weights": encode(set_factor(CWL_FIRST, "cwl", 50)),
        }
    )
    assert changed.custom and changed.label == "Custom (from CWL first)"
    preset_only = scoring_setting({"category": "cwl", "scoring_preset": "legends", "scoring_weights": None})
    assert (preset_only.preset, preset_only.weights) == ("legends", PRESETS["legends"][1])


@pytest.mark.parametrize("raw", ["not json", '{"cwl": 100}', encode({**CWL_FIRST, "cwl": 34}), "[1, 2]"])
def test_bad_stored_weights_fall_back_to_category_default(raw):  # Review Focus 4
    s = scoring_setting({"category": "war", "scoring_preset": "cwl_first", "scoring_weights": raw})
    assert (s.preset, s.weights) == ("balanced", PRESETS["balanced"][1])


def test_unknown_preset_falls_back_to_category_default():
    s = scoring_setting({"category": "cwl", "scoring_preset": "gone", "scoring_weights": encode(CWL_FIRST)})
    assert s.preset == "cwl_first" and not s.custom


def test_encode_is_json_in_factor_order():
    assert encode(CWL_FIRST) == (
        '{"cwl": 35, "war": 25, "strength": 20, "reliability": 10, "legend": 5, "home": 5, "activity": 0}'
    )


def test_describe():
    assert (
        describe(CWL_FIRST) == "CWL 35% · War 25% · Strength 20% · Reliability 10% · Legend 5% · Home clan 5%"
    )
