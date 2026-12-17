"""Per-job cooperative experiment checkpoints. Never execute worker-written code."""

import json
import os
import shlex
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import budget


class Experiment:
    def __init__(self, policy):
        self.temp = TemporaryDirectory(prefix="qoder-trials-", ignore_cleanup_errors=True)
        self.directory = Path(self.temp.name)
        self.signal = self.directory / "finish"
        self.reason = None
        self.policy = {"direction": "min", "min_trials": 3, "patience": 3, **(policy or {})}
        (self.directory / "trials.json").write_text(
            json.dumps({"policy": self.policy, "scores": []}), encoding="utf8"
        )

    def instructions(self):
        args = [Path(sys.executable), Path(budget.__file__), self.directory]
        words = [p.as_posix() for p in args]
        words.insert(1, "-I")
        if os.name == "nt":
            command = "& " + " ".join("'" + word.replace("'", "''") + "'" for word in words)
        else:
            command = shlex.join(words)
        return (
            f"Experiment policy: {json.dumps(self.policy)}. User scope, one-off checks, hard caps and deadlines take priority. "
            "For iterative optimization, use a single controller. Check BEFORE new trials by running this exact command "
            f"({'PowerShell' if os.name == 'nt' else 'shell'}):\n{command}\n"
            "After EACH trial preserve its config, checkpoint and raw metrics, then run the same command "
            "with one extra numeric argument (development score, never holdout). Its JSON is also the next check. "
            "On stop=true, a finish request, or a blocker: start no further trials, preserve the best, "
            "report evidence, remaining gaps and return normally. Otherwise try distinct improvements while productive. "
            "min_trials is a goal, never a cap. If helper unavailable, report the gap and respect the same bounds manually."
        )

    def request(self, reason):
        if self.reason != reason:
            self.signal.touch(exist_ok=True)
            self.reason = reason

    def extended(self):
        if self.reason == "deadline":
            self.signal.unlink(missing_ok=True)
            self.reason = None

    def snapshot(self):
        try:
            state = budget.report(self.directory)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            state = {"warning": "Checkpoint unavailable. Verify artifacts directly."}
        return dict(
            state,
            policy=self.policy,
            finish_requested=self.reason in ("host", "deadline"),
            finish_reason=self.reason,
            source="worker_reported",
        )
