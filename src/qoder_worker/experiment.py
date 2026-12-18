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
        self._seq = 0
        self.token = None
        self.policy = {"direction": "min", "min_trials": 3, "patience": 5, **(policy or {})}
        (self.directory / "trials.json").write_text(
            json.dumps({"policy": self.policy, "scores": []}), encoding="utf8"
        )

    def instructions(self):
        args = [Path(sys.executable), Path(budget.__file__), self.directory]
        words = [p.as_posix() for p in args]
        words.insert(1, "-I")
        command = shlex.join(words)
        shell_hint = "shell command (in PowerShell, prepend &)" if os.name == "nt" else "shell command"
        return (
            f"Experiment policy: {json.dumps(self.policy)}. User scope, one-off checks, hard caps and deadlines take priority. "
            f"For iterative optimization, use a single controller. Check BEFORE new rounds by running this exact {shell_hint}:\n{command}\n"
            "After EACH optimization round, preserve all configs, checkpoints and raw metrics, then run the same command "
            "with ONE extra numeric argument (development score, never holdout; if a round sweeps multiple variants "
            "in parallel, report only the round's best score, never each losing variant separately). Its JSON is also the next check. "
            "Before stopping on patience, prioritize untested distinct hypothesis families from the task over minor tweaks. "
            "On stop=true (a stage checkpoint for patience/target/max_trials or a finish request) or a blocker: "
            "start no further rounds in this run, preserve the best, report tested vs untested hypotheses and remaining gaps "
            "for the orchestrator, and return normally. Otherwise try distinct improvements while productive. "
            "min_trials is a goal, never a cap. If helper unavailable, report the gap and respect the same bounds manually."
        )

    def request(self, reason):
        if self.reason != reason:
            if self.reason not in ("host", "deadline") or not self.signal.exists():
                self._seq += 1
                self.token = str(self._seq)
                tmp = self.directory / ".finish.tmp"
                tmp.write_text(self.token, encoding="utf8")
                os.replace(tmp, self.signal)
            self.reason = reason

    def acknowledged(self):
        if self.reason not in ("host", "deadline"):
            return False
        try:
            return bool(budget.report(self.directory).get("finish_acknowledged"))
        except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            return False

    def extended(self):
        if self.reason == "deadline" and not self.acknowledged():
            self.signal.unlink(missing_ok=True)
            self.reason = None
            self.token = None

    def snapshot(self):
        requested = self.reason in ("host", "deadline")
        try:
            state = budget.report(self.directory)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            state = {"warning": "Checkpoint unavailable. Verify artifacts directly."}
        return dict(
            state,
            policy=self.policy,
            finish_requested=requested,
            finish_acknowledged=bool(requested and state.get("finish_acknowledged")),
            finish_reason=self.reason,
            source="worker_reported",
        )
