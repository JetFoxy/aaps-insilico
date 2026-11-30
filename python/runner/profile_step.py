"""DynISF profile-step scenario: five days at +30 %, then back to the baseline profile."""
from __future__ import annotations

import argparse
import dataclasses
import json
import multiprocessing as mp
import sys
import time
import zlib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from bridge.client import Bridge, insulin_from_settings, load_prefs
from runner.behaviour import BehaviourConfig
from runner.closed_loop import (
    AlgorithmProfile, Scenario, init_bridge, meals_for_days, run_closed_loop,
)
from runner.metrics import compute_metrics
from runner.options import RESIDUALS
from runner.profiles import eligible_names, profile_values
from simcore.params import load_subjects

SETTINGS = ROOT / "data/raw/settings.json"
MEALS = [(7 * 60, 50.0), (13 * 60, 50.0), (19 * 60, 50.0)]


def scaled_profile(profile: AlgorithmProfile, scale: float) -> AlgorithmProfile:
    """Scale insulin delivery by `scale`: basal up, CR/ISF down, TDD up."""
    return dataclasses.replace(
        profile,
        current_basal=profile.current_basal * scale,
        carb_ratio=profile.carb_ratio / scale,
        sens=profile.sens / scale,
        tdd=profile.tdd * scale,
    )


def step_schedule(profile: AlgorithmProfile, days_before: int, days_high: int,
                  scale: float = 1.3):
    """Two boundaries: start of the high phase and the return to baseline."""
    return [
        (days_before * 1440.0, scaled_profile(profile, scale)),
        ((days_before + days_high) * 1440.0, profile),
    ]


def scenario_for(days: int, behaviour: bool) -> Scenario:
    return Scenario(
        duration_min=days * 1440,
        meals=meals_for_days(MEALS, days),
        behaviour=BehaviourConfig() if behaviour else None,
    )


def base_profile(subject, algorithm: str = "dynisf") -> AlgorithmProfile:
    cr, tdi, isf = profile_values(subject)
    return AlgorithmProfile(
        sens=isf, carb_ratio=cr, target_bg=110.0,
        current_basal=subject.basal_u_per_min * 60,
        enable_auto_isf=(algorithm == "autoisf"),
        algorithm="dynisf" if algorithm == "dynisf" else "autoisf",
        tdd=tdi,
    )


def dose_split(dose_events, day: int) -> tuple[float, float]:
    """Basal and bolus/manual units delivered inside one calendar day."""
    start, end = day * 1440.0, (day + 1) * 1440.0
    basal = sum(units for when, units, kind in dose_events
                if start <= when < end and kind == "basal")
    bolus = sum(units for when, units, kind in dose_events
                if start <= when < end and kind != "basal")
    return float(basal), float(bolus)


def _daily(loop, day: int, cadence: float = 5.0) -> dict:
    start = int(day * 1440 / cadence)
    end = int((day + 1) * 1440 / cadence)
    glucose = np.asarray(loop.glucose[start:end], dtype=float)
    cgm = np.asarray(loop.cgm[start:end], dtype=float)
    doses = [event for event in loop.dose_events if day * 1440 <= event[0] < (day + 1) * 1440]
    true = compute_metrics(glucose, doses, cadence).as_dict()
    measured = compute_metrics(cgm, doses, cadence).as_dict()
    sens = np.asarray(loop.variable_sens[start:end], dtype=float)
    basal, bolus = dose_split(loop.dose_events, day)
    return {
        "day": day,
        "tir": true["tir_70_180"], "tbr": true["tbr_70"], "lbgi": true["lbgi"],
        "mean": true["mean_glucose"], "tdd": true["total_insulin"],
        "basal": basal, "bolus": bolus,
        "smb": true["smb_count"],
        "cgm_tir": measured["tir_70_180"], "cgm_tbr": measured["tbr_70"],
        "sens": float(sens.mean()) if sens.size else float("nan"),
    }


def _phase(days: list[dict], lo: int, hi: int) -> dict:
    selected = [row for row in days if lo <= row["day"] < hi]
    if not selected:
        return {}
    keys = ("tir", "tbr", "lbgi", "mean", "tdd", "basal", "bolus",
            "smb", "cgm_tir", "cgm_tbr", "sens")
    return {
        "days": [row["day"] for row in selected],
        **{key: float(np.mean([row[key] for row in selected])) for key in keys},
    }


def run_task(task: dict) -> dict:
    subject = task["subject"]
    before, high, after, scale = task["before"], task["high"], task["after"], task["scale"]
    profile = base_profile(subject, task["algorithm"])
    scenario = scenario_for(before + high + after, task["behaviour"])
    seed = zlib.crc32(subject.name.encode()) & 0xFFFF
    with Bridge() as bridge:
        init_bridge(
            bridge, subject, task["prefs"], task["insulin"], profile, scenario,
        )
        loop = run_closed_loop(
            subject, bridge, profile, scenario, seed=seed, residuals=task["residuals"],
            profile_schedule=step_schedule(profile, before, high, scale),
            readings_limit=576,
        )
    days = [_daily(loop, day) for day in range(before + high + after)]
    return {
        "subject": subject.name,
        "days": days,
        "phases": {
            "before": _phase(days, 0, before),
            "high": _phase(days, before, before + high),
            "after": _phase(days, before + high, before + high + after),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--subjects", type=int, default=27)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--days-before", type=int, default=2)
    parser.add_argument("--days-high", type=int, default=5)
    parser.add_argument("--days-after", type=int, default=5)
    parser.add_argument("--scale", type=float, default=1.3)
    parser.add_argument("--behaviour", action="store_true")
    parser.add_argument("--algorithm", choices=("off", "autoisf", "dynisf"), default="dynisf")
    parser.add_argument("--out", default="out/profile_step_dynisf.json")
    args = parser.parse_args()

    subjects = load_subjects()
    names = eligible_names(subjects)[: args.subjects]
    prefs = load_prefs(SETTINGS)
    insulin = insulin_from_settings(SETTINGS, "Lyumjev 45m 8h 100 ед")
    tasks = [
        {"subject": subjects[name], "before": args.days_before, "high": args.days_high,
         "after": args.days_after, "scale": args.scale, "behaviour": args.behaviour,
         "algorithm": args.algorithm,
         "prefs": prefs, "insulin": insulin, "residuals": RESIDUALS}
        for name in names
    ]
    started = time.time()
    with mp.Pool(processes=args.workers) as pool:
        rows = pool.map(run_task, tasks, chunksize=1)
    payload = {
        "elapsed_s": round(time.time() - started, 1),
        "subjects": names, "scale": args.scale,
        "days": {"before": args.days_before, "high": args.days_high, "after": args.days_after},
        "behaviour": args.behaviour, "algorithm": args.algorithm,
        "rows": rows,
    }
    out = ROOT / args.out
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"written {out} ({payload['elapsed_s']} s)")
    for phase in ("before", "high", "after"):
        values = [row["phases"][phase] for row in rows if row["phases"][phase]]
        print(
            f"{phase:7s} TIR {np.mean([v['tir'] for v in values]):.3f} "
            f"TBR {np.mean([v['tbr'] for v in values]):.3f} "
            f"LBGI {np.mean([v['lbgi'] for v in values]):.2f} "
            f"TDD {np.mean([v['tdd'] for v in values]):.1f} "
            f"SMB {np.mean([v['smb'] for v in values]):.1f} "
            f"sens {np.mean([v['sens'] for v in values]):.1f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
