"""Descriptive paired comparison of candidates on matched scenario scores."""

import math
import statistics

MAX_NAME_LEN = 200
MAX_CANDIDATES = 64
MAX_SCENARIOS = 5000
MAX_TOTAL_POINTS = 50000


def _check_name(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME_LEN:
        raise ValueError(f"{label} must be a non-empty string up to {MAX_NAME_LEN} chars")


def _validate(baseline, scores, direction, split):
    _check_name(baseline, "baseline")
    if direction not in ("min", "max"):
        raise ValueError("direction must be 'min' or 'max'")
    if split not in ("development", "holdout"):
        raise ValueError("split must be 'development' or 'holdout'")
    if not isinstance(scores, dict) or not 2 <= len(scores) <= MAX_CANDIDATES:
        raise ValueError(f"scores must map 2..{MAX_CANDIDATES} candidates")
    if baseline not in scores:
        raise ValueError("baseline must be one of the candidates")
    total = 0
    for name, table in scores.items():
        _check_name(name, "candidate name")
        if not isinstance(table, dict) or not 1 <= len(table) <= MAX_SCENARIOS:
            raise ValueError(f"candidate {name!r} needs 1..{MAX_SCENARIOS} scenarios")
        for sid, value in table.items():
            _check_name(sid, "scenario id")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not -1e100 < value < 1e100:
                raise ValueError(f"score for {name!r}/{sid!r} must be a finite number, not a bool")
        total += len(table)
    if total > MAX_TOTAL_POINTS:
        raise ValueError(f"total points exceed {MAX_TOTAL_POINTS}")
    ids = set(scores[baseline])
    for name, table in scores.items():
        if set(table) != ids:
            raise ValueError(f"scenario ids of {name!r} do not match the baseline")


def _summary(values, diffs, direction):
    n = len(values)
    ordered = sorted(values)
    tail = math.ceil(0.95 * n) - 1
    mean_d = statistics.fmean(diffs)
    ci = None
    if n >= 2:
        half = 1.96 * statistics.stdev(diffs) / math.sqrt(n)
        ci = {"low": mean_d - half, "high": mean_d + half}
    return {
        "count": n,
        "mean": statistics.fmean(values),
        "p95": ordered[tail if direction == "min" else n - 1 - tail],
        "worst": ordered[-1] if direction == "min" else ordered[0],
        "wins": sum(d > 0 for d in diffs),
        "ties": sum(d == 0 for d in diffs),
        "losses": sum(d < 0 for d in diffs),
        "mean_improvement": mean_d,
        "improvement_ci95": ci,
    }


def compare_candidates(baseline, scores, direction="min", split="development"):
    """Compare candidates pairwise against baseline; descriptive, never a decision."""
    _validate(baseline, scores, direction, split)
    ids = sorted(scores[baseline])
    sign = 1.0 if direction == "min" else -1.0
    base = [scores[baseline][s] for s in ids]
    candidates = {}
    for name in sorted(scores):
        vals = [scores[name][s] for s in ids]
        diffs = [sign * (b - v) for b, v in zip(base, vals)]
        candidates[name] = _summary(vals, diffs, direction)
    best = min(candidates, key=lambda c: (-candidates[c]["mean_improvement"], c != baseline, c))
    cautions = []
    if split == "development":
        cautions.append(
            "Development-split results are exploratory; confirm on the holdout split before selecting."
        )
    base_summary = candidates[baseline]
    for name, s in candidates.items():
        if name == baseline:
            continue
        if s["losses"]:
            cautions.append(f"{name} regresses on {s['losses']} of {len(ids)} scenarios versus {baseline}.")
        worse_tail = (
            s["worst"] > base_summary["worst"] if direction == "min" else s["worst"] < base_summary["worst"]
        )
        worse_percentile = (
            s["p95"] > base_summary["p95"] if direction == "min" else s["p95"] < base_summary["p95"]
        )
        if worse_tail or worse_percentile:
            cautions.append(f"{name} has a worse tail (worst={s['worst']}, p95={s['p95']}) than {baseline}.")
    return {
        "baseline": baseline,
        "direction": direction,
        "split": split,
        "scenario_count": len(ids),
        "candidates": candidates,
        "best_by_mean": best,
        "tail_percentile": 95 if direction == "min" else 5,
        "interval_method": "mean paired improvement +/- 1.96 * SE (normal approximation)",
        "limitations": [
            "Descriptive summary only: the interval is not a significance test and nothing here is auto-approved.",
            "Scenarios are treated as independent; correlated or few scenarios make the interval unreliable.",
            "With fewer than 2 scenarios no interval is reported.",
        ],
        "cautions": cautions,
    }
