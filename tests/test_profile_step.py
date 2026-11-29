"""Profile-step scenario: +30% for five days, then back."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from runner.closed_loop import AlgorithmProfile
from runner.profile_step import scaled_profile, step_schedule


def _profile():
    return AlgorithmProfile(
        sens=50.0, carb_ratio=10.0, target_bg=110.0, current_basal=1.0,
        algorithm="dynisf", tdd=40.0,
    )


def test_scaled_profile_increases_every_insulin_dose_by_thirty_percent():
    scaled = scaled_profile(_profile(), 1.3)
    assert scaled.current_basal == 1.3
    assert abs(scaled.carb_ratio - 10.0 / 1.3) < 1e-12
    assert abs(scaled.sens - 50.0 / 1.3) < 1e-12
    assert scaled.tdd == 52.0
    assert scaled.algorithm == "dynisf"


def test_step_schedule_has_two_boundaries_and_the_baseline_returns():
    schedule = step_schedule(_profile(), days_before=2, days_high=5, scale=1.3)
    assert [int(minute / 1440) for minute, _ in schedule] == [2, 7]
    assert schedule[0][1].current_basal == 1.3
    assert schedule[1][1].current_basal == 1.0
    assert schedule[1][1].carb_ratio == 10.0


def test_scenario_for_toggles_the_behaviour_layer():
    from runner.profile_step import scenario_for

    assert scenario_for(3, behaviour=False).behaviour is None
    assert scenario_for(3, behaviour=True).behaviour is not None
