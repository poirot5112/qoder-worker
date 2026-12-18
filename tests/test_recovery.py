"""Offline tests with synthetic CLI records and isolated history."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qoder_worker import budget, history
from qoder_worker.cli_backend import RunOptions, parse_cli_output
from qoder_worker.experiment import Experiment
from qoder_worker.metering import Meter
from qoder_worker.routing import route


def request(rid="billable-a", amount=1.5, billable=True, **meta):
    usage = {"request_id": rid, "credits": amount, "billable": billable}
    return dict(type="assistant", message={"usage": usage}, **meta)


class MeterTests(unittest.TestCase):
    def test_cli_result_only(self):
        for amount in (True, -1, "0", None):
            stream = (
                json.dumps({"type": "assistant", "credits": 2})
                + "\n"
                + json.dumps({"type": "result", "result": "ok", "credits": amount})
            )
            self.assertIsNone(parse_cli_output(stream, "").credits)
        meter = Meter()
        meter.observe(request())
        result = {"credits": 0.0}
        meter.apply(result)
        self.assertEqual(result, {"credits": 0.0, "credit_source": "cli_final"})

    def test_bad_records(self):
        meter = Meter()
        for event in [
            request(),
            request(amount=2),
            request(),
            request("b", billable=False),
            request(""),
            request(" ", 0),
            request("c", True),
            request("d", -1),
            request("e", float("inf")),
            request("f", float("nan")),
        ]:
            meter.observe(event)
        result = {}
        meter.apply(result)
        self.assertEqual(result, {"credit_source": "unknown"})

    def test_resume_window_and_stream_dedup(self):
        with tempfile.TemporaryDirectory() as td, patch.object(Path, "home", return_value=Path(td)):
            sid = "11111111-2222-3333-4444-555555555555"
            path = Path(td) / ".qoder-cn" / "projects" / "a-b" / (sid + ".jsonl")
            path.parent.mkdir(parents=True)
            meta = {"cwd": "a b", "sessionId": sid, "timestamp": "1970-01-01T00:00:20Z"}
            events = [request(**meta), request("extra", 2.5, **meta)]
            for k, v in [
                ("cwd", "x"),
                ("sessionId", "y"),
                ("timestamp", "1970-01-01T00:00:10Z"),
                ("timestamp", "1970-01-01T00:00:30Z"),
                ("timestamp", "1970-01-01T00:00:20"),
            ]:
                events.append(request(k, **{**meta, k: v}))
            path.write_text("\n".join(map(json.dumps, events)) + "\n{bad", encoding="utf8")
            meter = Meter()
            meter.observe(request())
            meter.recover_session("a b", "../" + sid, 15, 25)
            self.assertEqual(len(meter.requests), 1)
            meter.recover_session("a b", sid, 15, 25)
            result = {}
            meter.apply(result)
            self.assertEqual(
                result, {"credits": 4.0, "credit_source": "partial_recovered", "recovered_requests": 2}
            )

    def test_cross_job_dedup_and_history(self):
        with tempfile.TemporaryDirectory() as td, patch.object(history, "worker_home", return_value=Path(td)):
            task = "task-" + "1" * 32
            for jid, status in enumerate(["cancelled", "timed_out", "failed"]):
                meter = Meter()
                meter.observe(request())
                if jid == 1:
                    meter.observe(request("next", 2))
                result = {
                    "task_id": task,
                    "job_id": str(jid),
                    "status": status,
                    "duration_sec": 12,
                    "mode": "execution",
                }
                meter.apply(result)
                history.record_run(result, "project", "M", 0, meter=meter)
            info = history.stats(task_id=task)
            for data in [info, info["delegation"], info["by_project"][0], info["by_model"][0]]:
                self.assertEqual(
                    (data["recovered_runs"], data["unmetered"], data["credits"], data["recovered_credits"]),
                    (2, 1, 3.5, 3.5),
                )
            self.assertEqual(history.previous("0")["credit_source"], "partial_recovered")
            self.assertEqual(history.previous("2")["credit_source"], "unknown")
            self.assertNotIn(b"billable-a", (Path(td) / "history.sqlite3").read_bytes())


class ControllerTests(unittest.TestCase):
    def test_policy_validation(self):
        for params in [
            {"trial_policy": {}},
            {"task_type": "experiment", "trial_policy": {"typo": 0}},
            {"task_type": "experiment", "trial_policy": {"max_trials": 0}},
            {"task_type": "experiment", "trial_policy": {"baseline": True}},
        ]:
            with self.assertRaises(ValueError):
                route(RunOptions("task", os.getcwd(), **params))
        routed = route(
            RunOptions("task", os.getcwd(), task_type="experiment", trial_policy={"baseline": 142.41})
        )
        self.assertEqual(routed.trial_policy["baseline"], 142.41)

    def test_helper_and_signals(self):
        exp = Experiment({"direction": "max"})
        self.addCleanup(exp.temp.cleanup)
        self.assertEqual(exp.policy["patience"], 5)
        text = exp.instructions()
        cmd_line = next(line for line in text.splitlines() if "budget.py" in line)
        self.assertFalse(cmd_line.lstrip().startswith("& "), cmd_line)
        self.assertIn("round's best score", text)
        for i in range(1, 5):
            result = json.loads(
                subprocess.check_output([sys.executable, "-I", budget.__file__, str(exp.directory), str(i)])
            )
            self.assertFalse(result["stop"])
        self.assertEqual(exp.snapshot()["best_trial"], 4)
        exp.request("deadline")
        self.assertTrue(exp.snapshot()["stop"])
        exp.extended()
        self.assertFalse(exp.snapshot()["stop"])
        exp.request("host")
        exp.extended()
        self.assertEqual(exp.snapshot()["reason"], "finish_requested")
        (exp.directory / "trials.json").write_text("[]", encoding="utf8")
        self.assertIn("warning", exp.snapshot())
        self.assertFalse(exp.snapshot()["finish_acknowledged"])
        self.assertFalse(exp.acknowledged())

    def test_finish_acknowledgement_and_tokens(self):
        exp = Experiment(None)
        self.addCleanup(exp.temp.cleanup)
        exp.request("deadline")
        snap = exp.snapshot()
        self.assertTrue(snap["finish_requested"])
        self.assertFalse(snap["finish_acknowledged"])
        self.assertFalse(budget.report(exp.directory)["finish_acknowledged"])
        self.assertNotIn(
            "finish_seen", json.loads((exp.directory / "trials.json").read_text(encoding="utf8"))
        )
        exp.extended()
        self.assertFalse(exp.snapshot()["finish_requested"])
        self.assertFalse(exp.snapshot()["finish_acknowledged"])

        exp.request("deadline")
        trials_path = exp.directory / "trials.json"
        stale = json.loads(trials_path.read_text(encoding="utf8"))
        stale.update(finish_seen=123.0, finish_token="1")
        trials_path.write_text(json.dumps(stale), encoding="utf8")
        self.assertFalse(exp.snapshot()["finish_acknowledged"])

        cli_out = json.loads(
            subprocess.check_output([sys.executable, "-I", budget.__file__, str(exp.directory)])
        )
        self.assertTrue(cli_out["stop"])
        self.assertEqual(cli_out["reason"], "finish_requested")
        self.assertTrue(cli_out["finish_acknowledged"])
        self.assertTrue(exp.acknowledged())
        self.assertTrue(exp.snapshot()["finish_acknowledged"])
        saved = json.loads(trials_path.read_text(encoding="utf8"))
        first_seen = saved["finish_seen"]
        self.assertEqual(saved["finish_token"], "2")

        subprocess.check_output([sys.executable, "-I", budget.__file__, str(exp.directory)])
        self.assertEqual(json.loads(trials_path.read_text(encoding="utf8"))["finish_seen"], first_seen)

        exp.extended()
        self.assertTrue(exp.snapshot()["finish_requested"])
        self.assertTrue(exp.snapshot()["finish_acknowledged"])
        exp.request("host")
        self.assertEqual(exp.snapshot()["finish_reason"], "host")
        self.assertTrue(exp.snapshot()["finish_acknowledged"])
