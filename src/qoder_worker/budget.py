"""Pure adaptive early-stopping decisions for trial budgets."""

import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile


def _finite_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    if not -1e100 < value < 1e100:
        raise ValueError(f"{name} must be finite")
    return float(value)


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def decide_trials(
    scores: list[float],
    *,
    direction: str = "min",
    min_trials: int = 3,
    max_trials: int | None = None,
    patience: int = 3,
    min_delta: float = 0.0,
    target: float | None = None,
) -> dict:
    if not isinstance(scores, list):
        raise TypeError("scores must be a list")
    values = [_finite_number(s, "score") for s in scores]
    if direction not in ("min", "max"):
        raise ValueError("direction must be 'min' or 'max'")
    _positive_int(min_trials, "min_trials")
    _positive_int(patience, "patience")
    if max_trials is not None:
        _positive_int(max_trials, "max_trials")
    delta = _finite_number(min_delta, "min_delta")
    if delta < 0:
        raise ValueError("min_delta must be >= 0")
    if target is not None:
        target = _finite_number(target, "target")

    sign = 1.0 if direction == "min" else -1.0
    best = anchor = None
    best_trial = None
    stale = 0
    for i, value in enumerate(values, 1):
        if best is None:
            best, best_trial, anchor = value, i, value
            continue
        if sign * value < sign * best:
            best, best_trial = value, i
        gain = sign * (anchor - value)
        if gain > 0 and gain >= delta:
            anchor, stale = value, 0
        else:
            stale += 1

    n = len(values)
    reached = target is not None and best is not None and sign * best <= sign * target
    if max_trials is not None and n >= max_trials:
        stop, reason = True, "max_trials"
    elif reached:
        stop, reason = True, "target"
    elif n >= min_trials and stale >= patience:
        stop, reason = True, "patience"
    elif n == 0:
        stop, reason = False, "no_data"
    else:
        stop, reason = False, "continue"
    return {
        "completed_trials": n,
        "stop": stop,
        "reason": reason,
        "best_trial": best_trial,
        "best_score": best,
    }


def report(directory, score=None):
    """Single writer per job. A reader sees either the last checkpoint or its replacement."""
    state = directory / "trials.json"
    if state.is_symlink() or not state.is_file() or state.stat().st_size > 256_000:
        raise ValueError("Invalid trial data")
    data = json.loads(state.read_text(encoding="utf8"))
    scores = data["scores"]
    if score is not None:
        scores.append(score)
    decision = decide_trials(scores, **data["policy"])
    if score is not None:
        with NamedTemporaryFile(dir=directory, mode="w", delete=False, encoding="utf8") as tmp:
            json.dump(data, tmp, allow_nan=False)
        os.replace(tmp.name, state)
    if (directory / "finish").exists():
        decision.update(stop=True, reason="finish_requested")
    return decision


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit("Usage: budget.py JOB_DIRECTORY [DEVELOPMENT_SCORE]")
    print(json.dumps(report(Path(sys.argv[1]), float(sys.argv[2]) if len(sys.argv) == 3 else None)))
