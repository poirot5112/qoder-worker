"""Offline 0.6.0 delegation tests: routing, task grouping and history. No CLI or network."""

import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from qoder_worker import history
from qoder_worker.cli_backend import RunOptions
from qoder_worker.routing import route


def opts(**kw):
    return RunOptions(prompt="do work", cwd=".", **kw)


def result(job_id, task_id, *, status="completed", credits=1.5, tools=("Bash",)):
    return {
        "job_id": job_id,
        "task_id": task_id,
        "status": status,
        "duration_sec": 1.0,
        "credits": credits,
        "mode": "execution",
        "tools_used": list(tools),
        "selected_model": "M",
        "verification": {"worker_reported": "passed"},
    }


class RoutingTests(unittest.TestCase):
    def test_task_id_auto_generated_and_unique(self):
        a, b = route(opts()), route(opts())
        for routed in (a, b):
            self.assertRegex(routed.task_id, r"^task-[0-9a-f]{32}$")
        self.assertNotEqual(a.task_id, b.task_id)

    def test_explicit_task_id_reuse_without_session_reuse(self):
        task_id = route(opts()).task_id
        again = route(opts(task_id=task_id, mode="execution"))
        self.assertEqual(again.task_id, task_id)
        self.assertIsNone(again.session_id)
        self.assertFalse(again.continue_last or again.fork_session)
        with self.assertRaises(ValueError):
            route(opts(task_id="task-not-valid"))

    def test_no_privilege_escalation(self):
        routed = route(opts(read_only=True, permission_mode="bypass_permissions"))
        self.assertEqual(routed.permission_mode, "dont_ask")
        self.assertTrue(routed.read_only)
        with self.assertRaises(ValueError):
            route(opts(read_only=True, mode="execution"))

    def test_experiment_and_review_routing(self):
        exp = route(opts(task_type="experiment"))
        self.assertEqual(
            (exp.model, exp.reasoning_effort, exp.mode), ("DeepSeek-V4-Pro", "high", "execution")
        )
        with self.assertRaises(ValueError):
            route(opts(task_type="experiment", mode="local"))
        rev = route(opts(task_type="review"))
        self.assertEqual((rev.model, rev.permission_mode), ("GLM-5.4", "dont_ask"))
        with self.assertRaises(ValueError):
            route(opts(task_type="review", session_id="old-session"))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        # Restore only this key. Clearing environ loses empty Git config values on Windows.
        key = "QODER_WORKER_HOME"
        if key in os.environ:
            self.addCleanup(os.environ.__setitem__, key, os.environ[key])
        else:
            self.addCleanup(os.environ.pop, key, None)
        os.environ[key] = str(self.home)
        self.task = route(opts()).task_id

    def test_grouping_isolated_per_task(self):
        history.record_run(result("job-1", self.task), "p", "M", 0)
        history.record_run(result("job-2", self.task, tools=("Edit",)), "p", "M", 0)
        other = route(opts()).task_id
        history.record_run(result("job-3", other, credits=9.0), "p", "M", 0)
        cov = history.task_coverage(self.task)
        self.assertEqual((cov["execution"], cov["credits"], cov["reported_passed"]), (2, 3.0, 2))
        self.assertTrue(cov["edit_calls_observed"] and cov["command_calls_observed"])
        self.assertEqual(history.task_coverage(other)["credits"], 9.0)
        self.assertEqual(history.stats(task_id=self.task)["runs"], 2)

    def test_prior_05_rows_and_unmetered_failed_jobs(self):
        with closing(history._connect()) as db:
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("job-05", "2026-01-01", "2026-01-01T00:00:00", "p", "M", "completed", 2.0, None, 0, "null"),
            )
        old = history.previous("job-05")
        self.assertTrue(old["ok"] and old["historical"])
        self.assertIsNone(old["task_id"])
        history.record_run(result("job-f", self.task, status="failed", credits=None), "p", "M", 0)
        cov = history.task_coverage(self.task)
        self.assertEqual((cov["unmetered"], cov["incomplete"], cov["execution"]), (1, 1, 0))
        self.assertIn("No completed execution", cov["guidance"])
        self.assertFalse(cov["command_calls_observed"])
        self.assertEqual(cov["execution_with_activity"], 0)
        overall = history.stats(period="all")
        self.assertEqual((overall["runs"], overall["metered_runs"], overall["failed"]), (2, 0, 1))

    def test_failed_verification_is_not_silenced_by_a_review(self):
        failed = result("failed-check", self.task)
        failed["verification"]["worker_reported"] = "failed"
        history.record_run(failed, "p", "M", 0)
        review = result("review", self.task, tools=())
        review.update(task_type="review", mode="local", verification={})
        history.record_run(review, "p", "N", 0)
        data = history.task_coverage(self.task)
        self.assertIn("failed verification", data["guidance"])
        self.assertEqual(data["reported_failed"], 1)
        history.record_run(result("fixed", self.task), "p", "M", 0)
        self.assertIn("fresh", history.task_coverage(self.task)["guidance"])

    def test_no_raw_prompts_in_history(self):
        secret = "SECRET-PROMPT-abc123"
        res = result("job-x", self.task)
        res["prompt"] = secret
        history.record_run(res, "p", "M", 0)
        self.assertNotIn(secret.encode(), (self.home / "history.sqlite3").read_bytes())
        with closing(history._connect()) as db:
            for table in ("runs", "delegation_runs"):
                cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
                self.assertFalse({"prompt", "session_id", "result"} & set(cols))


if __name__ == "__main__":
    unittest.main()
