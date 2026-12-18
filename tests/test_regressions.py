"""Regression tests. All writes, processes, repositories and history are isolated."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from qoder_worker import cli_backend as cli
from qoder_worker import history, installer, server
from qoder_worker.jobs import JobManager


@contextmanager
def temporary_env(**values):
    # patch.dict(os.environ) clears unrelated empty Git configuration on Windows.
    old = {k: os.getenv(k) for k in values}
    try:
        os.environ.update(values)
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


SCRIPT = r"""
import sys, json, time
from pathlib import Path
prompt = sys.argv[-1]
model = sys.argv[sys.argv.index("-m")+1] if "-m" in sys.argv else "default"
if prompt == "orphan":
    import subprocess
    subprocess.run([sys.executable,"middle.py"],check=True)
    Path("middle_exited").touch()
    time.sleep(10)
if prompt == "billing":
    usage=dict(request_id="req",credits=0.435,billable=True)
    for _ in range(2):
        print(json.dumps(dict(type="assistant",message=dict(usage=usage))),flush=True)
    sys.exit(1)
if prompt == "controlled":
    import re
    instructions=sys.argv[sys.argv.index("--append-system-prompt")+1]
    line=next(line for line in instructions.splitlines() if "budget.py" in line)
    directory=Path(line.split("budget.py",1)[1].strip("' ").strip("'"))
    for i in range(150):
        if (directory/"finish").exists():
            Path("final_artifact").touch()
            break
        time.sleep(.05)
    else:
        sys.exit(1)
if prompt == "slow":
    Path("started").touch()
    time.sleep(2)
    Path("late-write").touch()
if prompt == "write":
    Path("a.txt").write_text("worker\n")
if prompt == "unknown" and model != "Auto":
    print("Error: model missing not found", file=sys.stderr)
    sys.exit(1)
if prompt == "nested":
    block={"type":"tool_use","name":"Bash"}
    print(json.dumps({"type":"stream_event","event":{"type":"content_block_start","content_block":block}}))
if prompt == "midstream_err":
    print(json.dumps({"type": "tool_result", "is_error": True, "status": "failed"}), flush=True)
    print(json.dumps({"type": "user", "status": "failed"}), flush=True)
    print(json.dumps({"type": "error", "message": "transient"}), flush=True)
    print(
        json.dumps(
            {"type": "result", "subtype": "success", "is_error": False, "result": "clean finish", "credits": 0.5}
        ),
        flush=True,
    )
    sys.exit(0)
if prompt == "partial":
    print(json.dumps({"type":"assistant","message":"not done"}))
    sys.exit(0)
if prompt == "invalid":
    print("{}")
    sys.exit(0)
if prompt == "report":
    report = {"summary":"ok", "verification":"passed", "tests":["demo passed"]}
    print(json.dumps({"type":"result","result":"<worker_report>"+json.dumps(report)+"</worker_report>"}))
    sys.exit(0)
if prompt == "flood":
    print('z' * 100000, file=sys.stderr)
    for _ in range(500):
        print(json.dumps({"type":"assistant","message":"x"*1000}))
print(json.dumps({"type":"result", "subtype":"success","result":"ok token=TESTSECRET",
                  "total_credits":1.625, "model":model}))
"""


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.enterContext(
            temporary_env(
                QODER_WORKER_HOME=str(self.root / "state"),
                QODER_WORKER_LOGS="on",
                QODER_WORKER_DAILY_CREDITS="0",
                QODER_WORKER_ROOTS="",
            )
        )
        script = self.root / "fake.py"
        script.write_text(SCRIPT, "utf8")
        original = cli.spawn_streaming_process

        def spawn(binary, prepared):
            actual = cli.PreparedCommand([sys.executable, str(script), *prepared.argv[1:]], prepared.cwd)
            return original(sys.executable, actual)

        self.enterContext(patch.object(cli, "spawn_streaming_process", side_effect=spawn))
        self.manager = JobManager(max_jobs=1)
        self.addCleanup(self.manager.shutdown)

    def opts(self, prompt="test", **kw):
        return cli.RunOptions(prompt, str(self.repo), binary=sys.executable, **kw)

    def git(self, *args):
        return subprocess.run(
            ["git", *args], check=True, cwd=self.repo, capture_output=True, text=True, encoding="utf8"
        ).stdout

    def init(self):
        self.git("init")
        f = self.repo / "a.txt"
        f.write_text("base\n")
        self.git("add", "a.txt")
        self.commit()
        return f

    def commit(self):
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "fixture",
        )

    def test_same_numstat_untracked_unicode_and_staged(self):
        f = self.init()
        f.write_text("before\n")
        new = self.repo / "folder" / "中文 名.txt"
        new.parent.mkdir()
        new.write_text("old\n")
        snap = cli.capture_git_snapshot(str(self.repo))
        f.write_text("after\n")
        new.write_text("new\n")
        result = cli.build_git_summary(str(self.repo), snap)
        self.assertEqual(result["changed_during_run"], ["a.txt", "folder/中文 名.txt"])
        self.assertEqual(result["preexisting_modified"], result["changed_during_run"])
        self.git("add", "a.txt")
        staged = cli.build_git_summary(str(self.repo), snap)
        self.assertIn("a.txt", staged["diff_stat"])
        self.assertEqual(staged["staged"], ["a.txt"])
        self.assertEqual(staged["unstaged"], [])

    def test_committed_changes_and_untouched_prior_edits(self):
        f = self.init()
        (self.repo / "old").touch()
        before = cli.capture_git_snapshot(str(self.repo))
        f.write_text("new\n")
        self.git("add", "a.txt")
        self.commit()
        summary = cli.build_git_summary(str(self.repo), before)
        self.assertEqual(summary["changed_during_run"], ["a.txt"])

    def test_managed_worktree_is_used_and_retained(self):
        f = self.init()
        f.write_text("unsaved main tree\n")
        job = self.manager.start(self.opts("write", worktree="isolated"))
        result = self.manager.wait_or_status(job["job_id"], wait_sec=30)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "completed")
        wt = result["worktree"]
        self.assertEqual(wt["integration_status"], "pending_review")
        self.assertTrue(wt["source_dirty_excluded"])
        self.assertTrue(wt["overlap_checked"])
        self.assertEqual(wt["source_overlaps"], ["a.txt"])
        self.assertEqual(result["changed_files"], ["a.txt"])
        self.assertEqual(result["git"]["branch"], wt["branch"])
        self.assertEqual(Path(wt["path"], "a.txt").read_text(), "worker\n")
        self.assertEqual(f.read_text(), "unsaved main tree\n")
        self.assertEqual(history.previous(job["job_id"])["worktree"], wt)

    def test_sync_cancel_stops_process(self):
        async def exercise():
            with (
                patch.object(server, "jobs", self.manager),
                patch.object(cli, "resolve_qoder_binary", return_value=sys.executable),
            ):
                task = asyncio.create_task(
                    server.qoder_run("slow", str(self.repo), include_git_summary=False)
                )
                async with asyncio.timeout(5):
                    while not (self.repo / "started").exists():
                        await asyncio.sleep(0.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                job_id = self.manager.list_jobs()["jobs"][0]["job_id"]
                result = await asyncio.to_thread(self.manager.wait_until_done, job_id)
                self.assertEqual(result["status"], "cancelled")
                self.assertIsNotNone(result["exit_code"])
                await asyncio.sleep(2.1)
                self.assertFalse((self.repo / "late-write").exists())

        asyncio.run(exercise())

    def test_same_cwd_writers_serialized(self):
        manager = JobManager(max_jobs=3)
        self.addCleanup(manager.shutdown)
        first = manager.start(self.opts("slow", include_git_summary=False))
        second = manager.start(self.opts("write", include_git_summary=False))
        self.assertEqual(second["status"], "queued")
        manager.cancel(first["job_id"])
        self.assertEqual(manager.wait_or_status(second["job_id"], wait_sec=10)["status"], "completed")
        self.assertTrue((self.repo / "a.txt").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows job objects")
    def test_cancel_preserves_scope_through_exited_middle_process(self):
        import shutil
        import time

        held = self.repo / "held"
        held.mkdir()
        (self.repo / "middle.py").write_text(
            "import sys,subprocess\n"
            "subprocess.Popen([sys.executable,'../leaf.py'],cwd='held',"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n",
            encoding="utf8",
        )
        (self.repo / "leaf.py").write_text(
            "import time\nfrom pathlib import Path\n"
            "with open('lock','w') as f:\n"
            "    Path('../leaf').touch()\n"
            "    time.sleep(2)\n"
            "Path('../late').touch()\n",
            encoding="utf8",
        )
        job = self.manager.start(self.opts("orphan"))
        for _ in range(150):
            if (self.repo / "middle_exited").exists() and (self.repo / "leaf").exists():
                break
            time.sleep(0.025)
        else:
            self.fail("test process did not start")
        self.assertTrue(self.manager.cancel(job["job_id"])["termination_confirmed"])
        shutil.rmtree(held)
        time.sleep(2.1)
        self.assertFalse((self.repo / "late").exists())

    def test_deadline_tick_does_not_override_finished_process(self):
        import io
        import time

        from qoder_worker.jobs import Job

        class FakeProc:
            pid = 12345
            returncode = None
            stdout = io.StringIO('{"type":"result","result":"done"}\n')
            stderr = io.StringIO("")
            _polls = 0

            def poll(self):
                self._polls += 1
                if self._polls > 1:
                    self.returncode = 0
                return self.returncode

        opts = self.opts("done", read_only=True, output_format="stream-json")
        job = Job("j1", "fake", opts, str(self.repo), limit_sec=1)
        job.started = time.monotonic() - 1
        with patch.object(cli, "spawn_streaming_process", return_value=FakeProc()):
            output, rc, expired = self.manager._run_process(job, None)
        self.assertFalse(expired)
        self.assertEqual(rc, 0)
        self.assertTrue(output.finished)

    def test_acknowledged_finish_grace_period(self):
        import io
        import time

        from qoder_worker import budget
        from qoder_worker.experiment import Experiment
        from qoder_worker.jobs import MAX_BACKGROUND_SEC, Job, JobManager

        def make_proc(exit_on_poll=None):
            class FakeProc:
                pid = 12345
                returncode = None
                stdout = io.StringIO('{"type":"result","result":"done"}\n')
                stderr = io.StringIO("")
                _polls = 0

                def poll(self):
                    self._polls += 1
                    if exit_on_poll is not None and self._polls >= exit_on_poll:
                        self.returncode = 0
                    return self.returncode

            return FakeProc()

        def kill_fake(proc):
            proc.returncode = -1

        def make_job(limit_sec=10, ack=True, background=True):
            exp = Experiment(None)
            self.addCleanup(exp.temp.cleanup)
            exp.request("host")
            if ack:
                budget.report(exp.directory, acknowledge=True)
            opts = self.opts("exp", task_type="experiment", output_format="stream-json")
            job = Job("j-grace", "fake", opts, str(self.repo), background=background, limit_sec=limit_sec)
            job.experiment = exp
            job.status = "running"
            job.started = time.monotonic() - limit_sec
            return job

        mgr = JobManager(finish_grace_sec=1)
        with patch.object(cli, "terminate_process_tree", side_effect=kill_fake):
            # Unacknowledged finish receives no grace.
            unacked = make_job(ack=False)
            with patch.object(cli, "spawn_streaming_process", return_value=make_proc()):
                _, _, expired = mgr._run_process(unacked, None)
            self.assertTrue(expired)
            self.assertEqual(unacked.grace_sec, 0)
            self.assertFalse(unacked.grace_granted)

            # Acknowledged finish completing during grace succeeds cleanly.
            ok_job = make_job(ack=True)
            with patch.object(cli, "spawn_streaming_process", return_value=make_proc(exit_on_poll=4)):
                _, rc, expired = mgr._run_process(ok_job, None)
            self.assertFalse(expired)
            self.assertEqual(rc, 0)
            self.assertEqual(ok_job.grace_sec, 1)
            self.assertTrue(ok_job.grace_granted)

            # Acknowledged finish still running past grace expires once and does not loop.
            slow_job = make_job(ack=True)
            with patch.object(cli, "spawn_streaming_process", return_value=make_proc()):
                _, _, expired = mgr._run_process(slow_job, None)
            self.assertTrue(expired)
            self.assertEqual(slow_job.grace_sec, 1)

            # At MAX_BACKGROUND_SEC hard cap, no extra grace is added.
            capped = make_job(limit_sec=MAX_BACKGROUND_SEC, ack=True)
            with patch.object(cli, "spawn_streaming_process", return_value=make_proc()):
                _, _, expired = mgr._run_process(capped, None)
            self.assertTrue(expired)
            self.assertEqual(capped.grace_sec, 0)

            # Extend during grace cannot shorten below limit+grace, absorbs grace, keeps ack.
            ext_mgr = JobManager(finish_grace_sec=30)
            ext_job = make_job(limit_sec=100, ack=True)
            ext_job.started = time.monotonic() - 105
            ext_job.grace_sec = 30
            ext_job.grace_granted = True
            ext_mgr._jobs[ext_job.id] = ext_job
            self.assertFalse(ext_mgr.extend(ext_job.id, 120)["ok"])
            raised = ext_mgr.extend(ext_job.id, 200)
            self.assertTrue(raised["ok"], raised)
            self.assertEqual(ext_job.limit_sec, 200)
            self.assertEqual(ext_job.grace_sec, 0)
            self.assertTrue(raised["experiment"]["finish_acknowledged"])

            # Cancel stops immediately without waiting out the grace window.
            cancel_mgr = JobManager(finish_grace_sec=30)
            cancel_job = make_job(limit_sec=10, ack=True)
            cancel_job.started = time.monotonic() - 12
            cancel_job.grace_sec = 30
            cancel_job.grace_granted = True
            cancel_job.cancel.set()
            t0 = time.monotonic()
            with patch.object(cli, "spawn_streaming_process", return_value=make_proc()):
                _, _, expired = cancel_mgr._run_process(cancel_job, None)
            self.assertFalse(expired)
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_midstream_tool_error_does_not_fail_successful_result(self):
        from qoder_worker.jobs import MAX_WAIT_SEC

        self.assertEqual(MAX_WAIT_SEC, 600)
        job = self.manager.start(self.opts("midstream_err", task_type="experiment"))
        result = self.manager.wait_until_done(job["job_id"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["credits"], 0.5)
        self.assertEqual(result["delegation"]["experiment"], 1)
        self.assertEqual(result["delegation"]["incomplete"], 0)

    def test_failed_job_stream_recovery(self):
        job = self.manager.start(self.opts("billing"))
        result = self.manager.wait_until_done(job["job_id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            (result["credit_source"], result["credits"], result["recovered_requests"]),
            ("partial_recovered", 0.435, 1),
        )
        self.assertEqual(history.task_coverage(job["task_id"])["recovered_credits"], 0.435)

    def test_experiment_wrapup(self):
        job = self.manager.start(self.opts("controlled", task_type="experiment"))
        jid = job["job_id"]
        for _ in range(2):
            signal = self.manager.request_finish(jid)
            self.assertTrue(signal["ok"], signal)
            self.assertEqual(signal["status"], "running")
            self.assertTrue(signal["experiment"]["finish_requested"])
            self.assertFalse(signal["experiment"]["finish_acknowledged"])
        result = self.manager.wait_until_done(jid)
        self.assertTrue((self.repo / "final_artifact").exists(), result)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["credit_source"], "cli_final")
        self.assertFalse(self.manager.request_finish(jid)["ok"])

    def test_timeout_defaults_and_overrides(self):
        self.assertEqual(server._timeout(None, "review", ask=True), 900)
        self.assertEqual(server._timeout(None, None, ask=True), 300)
        self.assertEqual(server._timeout(None, "experiment", background=True), 2400)
        self.assertEqual(server._timeout(None, "review", background=True), 1200)
        self.assertEqual(server._timeout(700, "experiment", background=True), 700)
        self.assertEqual(server._timeout(300, "review", ask=True), 300)
        self.assertEqual(server._timeout(9999, "review"), 1650)
        self.assertEqual(server._timeout(9999, "experiment", background=True), 3600)

    def test_extend_rejects_non_background_and_queued(self):
        a = self.manager.start(self.opts("slow", read_only=True), stream=False)
        b = self.manager.start(self.opts("slow", read_only=True))
        self.assertFalse(self.manager.extend(a["job_id"], 1200)["ok"])
        self.assertFalse(self.manager.extend(b["job_id"], 1200)["ok"])
        self.assertEqual(b["remaining_sec"], 600)
        self.assertEqual(b["run_sec"], 0)
        self.manager.cancel(b["job_id"])
        self.manager.cancel(a["job_id"])
        self.assertFalse(self.manager.extend(b["job_id"], 1200)["ok"])
        self.assertFalse(self.manager.extend("unknown", 1200)["ok"])

    def test_queue_and_cancel(self):
        a = self.manager.start(self.opts("slow", read_only=True))
        b = self.manager.start(self.opts("write"))
        self.assertEqual(b["status"], "queued")
        self.assertEqual(self.manager.cancel(b["job_id"])["status"], "cancelled")
        self.assertEqual(history.stats(task_id=b["task_id"])["cancelled"], 1)
        self.assertEqual(self.manager.cancel(a["job_id"])["status"], "cancelled")
        self.assertFalse((self.repo / "a.txt").exists())

    def test_partial_stream_not_success(self):
        job = self.manager.start(self.opts("partial", read_only=True))
        result = self.manager.wait_until_done(job["job_id"])
        self.assertFalse(result["ok"])
        self.assertIn("without a final result", result["stderr"])

    def test_inherited_pipe_preserves_final_result_with_warning(self):
        from qoder_worker.jobs import Output

        def run(job, prepared):
            output = Output(job, self.manager._lock)
            output.finished = output.pipe_open = True
            output.state["result_text"] = "answer"
            return output, 0, False

        with patch.object(self.manager, "_run_process", side_effect=run):
            start = self.manager.start(self.opts())
            done = self.manager.wait_until_done(start["job_id"])
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["response"], "answer")
        self.assertIn("open output pipe", done["execution_warning"])
        self.assertEqual(done["verification"]["status"], "unverified")

    def test_sync_execution_streams(self):
        self.assertFalse(cli.execute_qoder_sync(self.opts("partial"))["ok"])
        result = cli.execute_qoder_sync(self.opts("nested", task_type="experiment"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["tools_used"], ["Bash"])
        self.assertNotIn("execution_warning", result)
        self.assertEqual(result["delegation"]["execution_with_activity"], 1)

    def test_invalid_json_object_not_success(self):
        self.assertFalse(cli.execute_qoder_sync(self.opts("invalid", read_only=True))["ok"])

    def test_task_routing_matrix(self):
        expected = {
            None: ("Qwen4-Max", None),
            "development": ("Qwen4-Max", None),
            "complex": ("Qwen4-Max", "high"),
            "algorithm": ("DeepSeek-V4-Pro", "high"),
            "large_repo": ("Kimi-K3.1-Pro", "high"),
            "review": ("GLM-5.4", "high"),
            "support": ("Auto", None),
            "quick": ("Fast", None),
        }
        with temporary_env(QODER_WORKER_MODEL=""):
            for kind, (model, effort) in expected.items():
                with self.subTest(kind=kind):
                    args = cli.build_command("qoder.exe", self.opts(task_type=kind)).argv
                    self.assertEqual(args[args.index("-m") + 1], model)
                    if effort:
                        self.assertEqual(args[args.index("--reasoning-effort") + 1], effort)
                    else:
                        self.assertNotIn("--reasoning-effort", args)
            with self.assertRaises(ValueError):
                cli.build_command("qoder.exe", self.opts(task_type="typo"))

    def test_explicit_model_and_effort_precedence(self):
        with temporary_env(QODER_WORKER_MODEL="my-default"):
            self.assertEqual(cli.route(self.opts()).model, "my-default")
            self.assertEqual(cli.route(self.opts(task_type="complex")).model, "Qwen4-Max")
            chosen = cli.route(
                self.opts(task_type="complex", model="DeepSeek-V4-Pro", reasoning_effort="max")
            )
            self.assertEqual((chosen.model, chosen.reasoning_effort), ("DeepSeek-V4-Pro", "max"))
            for override in [{"model": "custom"}, {"thinking": "disabled"}, {"thinking_budget": 1000}]:
                self.assertIsNone(cli.route(self.opts(task_type="complex", **override)).reasoning_effort)

    def test_review_is_independent_and_read_only(self):
        for keyword in [{"continue_last": True}, {"session_id": "old"}, {"fork_session": True}]:
            with self.assertRaises(ValueError):
                self.manager.start(self.opts(task_type="review", **keyword))
        args = cli.build_command(
            "qoder.exe", self.opts(task_type="review", permission_mode="bypass_permissions")
        ).argv
        self.assertIn("dont_ask", args)
        self.assertIn("--tools", args)
        self.assertNotIn("bypass_permissions", args)
        start = self.manager.start(self.opts(task_type="review"))
        self.assertTrue(start["read_only"])
        self.assertEqual(start["model"], "GLM-5.4")
        result = self.manager.wait_until_done(start["job_id"])
        self.assertEqual(result["task_type"], "review")
        self.assertEqual(result["selected_model"], "GLM-5.4")
        self.assertEqual(result["reasoning_effort"], "high")
        self.assertTrue(result["ok"], result)

    def test_review_does_not_silently_fall_back(self):
        result = cli.execute_qoder_sync(self.opts("unknown", task_type="review"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["model_retries"], 0)

    def test_model_retry_resets_effort(self):
        result = cli.execute_qoder_sync(self.opts("unknown", task_type="algorithm", read_only=True))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["requested_model"], "DeepSeek-V4-Pro")
        self.assertEqual(result["selected_model"], "Auto")
        self.assertIsNone(result["reasoning_effort"])

    def test_model_retry_and_history(self):
        result = cli.execute_qoder_sync(self.opts("unknown", model="missing", read_only=True))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["model"], "Auto")
        self.assertEqual(result["model_retries"], 1)
        self.assertEqual(result["verification"]["status"], "unverified")
        self.assertEqual(history.stats("month", self.repo)["credits"], 1.625)
        self.assertEqual(history.stats("week")["model_retries"], 1)
        self.assertTrue(self.manager.wait_or_status(result["job_id"])["historical"])
        self.assertNotIn("response", history.previous(result["job_id"]))
        result = cli.execute_qoder_sync(
            self.opts("unknown", model="missing", model_fallback=False, read_only=True)
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["model_retries"], 0)

    def test_report_is_not_independent_verification(self):
        result = cli.execute_qoder_sync(self.opts("report", include_git_summary=False))
        self.assertEqual(result["verification"]["worker_reported"], "passed")
        self.assertEqual(result["verification"]["status"], "unverified")
        self.assertEqual(result["worker_report"]["tests"], ["demo passed"])

    def test_optional_budget(self):
        cli.execute_qoder_sync(self.opts(read_only=True))
        with temporary_env(QODER_WORKER_DAILY_CREDITS="1"):
            self.assertEqual(cli.execute_qoder_sync(self.opts("write"))["status"], "blocked")
            self.assertFalse((self.repo / "a.txt").exists())

    def test_logging_and_output_limits(self):
        result = cli.execute_qoder_sync(self.opts("PLACEHOLDER_PROMPT", read_only=True))
        content = Path(result["log_path"]).read_text()
        self.assertNotIn("PLACEHOLDER_PROMPT", content)
        self.assertNotIn("TESTSECRET", content)
        with temporary_env(QODER_WORKER_LOGS="off"):
            job = self.manager.start(self.opts("flood", read_only=True))
            result = self.manager.wait_or_status(job["job_id"], wait_sec=10, include_events=1000)
            self.assertEqual(result["status"], "completed")
            self.assertIsNone(result["log_path"])
            self.assertLessEqual(len(result["recent_events"]), 40)

    def test_compact_wait_preserves_full_response_and_blockers(self):
        full = {
            "ok": True,
            "response": "full evidence",
            "worker_report": {"summary": "summary", "tests": ["demo"], "verification": "passed"},
        }

        def wait(**extra):
            with patch.object(server.jobs, "wait_or_status", return_value={**full, **extra}):
                return asyncio.run(server.qoder_job_wait(job_id="job", compact=True))

        short = wait()
        self.assertNotIn("response", short)
        self.assertTrue(short["response_omitted"])
        for case in [
            {"permission_denials": ["Bash"]},
            {"execution_warning": "blocked"},
            {"response_truncated": True},
            {"ok": False},
            {"worker_report": {}},
            {"worker_report": {"summary": "fail", "tests": ["bad"], "verification": "failed"}},
        ]:
            self.assertEqual(wait(**case)["response"], "full evidence")
        with patch.object(server.jobs, "wait_or_status", return_value=full):
            self.assertEqual(asyncio.run(server.qoder_job_wait(job_id="job")), full)

    def test_read_only_delegation_does_not_count_as_execution(self):
        start = self.manager.start(self.opts(mode="local", task_type="algorithm"))
        result = self.manager.wait_until_done(start["job_id"])
        task_id = start["task_id"]
        review = cli.execute_qoder_sync(self.opts(task_id=task_id, task_type="review"))
        self.assertEqual(result["task_id"], task_id)
        self.assertEqual(review["delegation"]["research"], 1)
        self.assertEqual(review["delegation"]["review"], 1)
        self.assertEqual(review["delegation"]["execution"], 0)
        self.assertIn("No completed execution", review["delegation"]["guidance"])
        run = cli.execute_qoder_sync(self.opts(task_id=task_id, task_type="experiment"))
        self.assertIn("execution_warning", run)
        self.assertEqual(run["delegation"]["experiment"], 1)
        self.assertFalse(run["delegation"]["command_calls_observed"])
        self.assertEqual(history.previous(run["job_id"])["task_id"], task_id)
        self.assertEqual(history.stats(task_id=task_id)["runs"], 3)

    def test_research_modes_and_web_isolation(self):
        (self.repo / "private.txt").write_text("SYNTHETIC")
        for mode, expected in {
            "local": ["Read", "Glob", "Grep"],
            "web": ["WebSearch", "WebFetch"],
            "hybrid": ["Read", "Glob", "Grep", "WebSearch", "WebFetch"],
        }.items():
            with self.subTest(mode=mode), temporary_env(QODER_WORKER_ROOTS=str(self.repo)):
                prepared = cli.build_command(
                    sys.executable, self.opts(mode=mode, permission_mode="bypass_permissions")
                )
                try:
                    args = prepared.argv
                    start = args.index("--tools") + 1
                    end = next(i for i in range(start, len(args)) if args[i].startswith("--"))
                    self.assertEqual(args[start:end], expected)
                    self.assertIn("dont_ask", args)
                    self.assertIn("--strict-mcp-config", args)
                    self.assertNotIn("bypass_permissions", args)
                    denied = args[args.index("--disallowed-tools") + 1].split(",")
                    self.assertTrue({"Write", "Edit", "Bash", "ImageUnderstand", "mcp_call"} <= set(denied))
                    if mode == "local":
                        self.assertNotIn("--allowed-tools", args)
                        self.assertIn("WebSearch", denied)
                    else:
                        self.assertEqual(args[args.index("--allowed-tools") + 1], "WebSearch,WebFetch")
                    if mode == "web":
                        self.assertIn("--no-session-persistence", args)
                        self.assertNotIn(str(self.repo), args)
                        self.assertEqual(args[args.index("-w") + 1], prepared.cwd)
                        self.assertFalse(list(Path(prepared.cwd).iterdir()))
                        self.assertTrue({"Read", "Glob", "Grep"} <= set(denied))
                    else:
                        self.assertEqual(prepared.cwd, str(self.repo))
                finally:
                    prepared.cleanup()
                if mode == "web":
                    self.assertFalse(Path(prepared.cwd).exists())

    def test_invalid_combinations_are_never_upgraded(self):
        for opt in [
            {"mode": "invalid"},
            {"mode": "execution", "read_only": True},
            {"mode": "execution", "task_type": "review"},
            *[
                {"mode": "web", k: v}
                for k, v in {
                    "session_id": "x",
                    "continue_last": True,
                    "fork_session": True,
                    "attachments": ["x"],
                    "add_dirs": [str(self.repo)],
                    "worktree": "x",
                    "agent": "x",
                    "allowed_tools": "Bash",
                    "disable_mcp": False,
                    "disallowed_tools": "WebSearch,WebFetch",
                }.items()
            ],
        ]:
            with self.subTest(opt=opt), self.assertRaises(ValueError):
                cli.build_command(sys.executable, self.opts(**opt))
        with self.assertRaisesRegex(ValueError, "inline limit"):
            cli.build_command(sys.executable, self.opts("a" * 20000, mode="web"))

    def test_restrictions_and_model_selection(self):
        argv = cli.build_command(
            sys.executable, self.opts(mode="hybrid", task_type="review", disallowed_tools="WebFetch")
        ).argv
        self.assertEqual(argv[argv.index("--allowed-tools") + 1], "WebSearch")
        self.assertIn("GLM-5.4", argv)
        self.assertIn("high", argv)
        for perm in cli.PERMISSION_MODES:
            argv = cli.build_command(
                sys.executable, self.opts(mode="execution", permission_mode=perm, disallowed_tools="Bash")
            ).argv
            self.assertEqual(argv[argv.index("--permission-mode") + 1], perm)
            self.assertNotIn("--tools", argv)
            self.assertEqual(argv[argv.index("--disallowed-tools") + 1], "Bash")

    def test_web_job_does_not_inspect_git_or_keep_temp_workspace(self):
        with patch("qoder_worker.jobs.capture_git_snapshot") as snapshot:
            start = self.manager.start(self.opts(mode="web"))
            self.assertEqual(start["mode"], "web")
            self.assertTrue(start["read_only"])
            self.assertEqual(self.manager.list_jobs()["jobs"][0]["mode"], "web")
            result = self.manager.wait_until_done(start["job_id"])
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["cwd"], str(self.repo))
            self.assertEqual(result["permission_mode"], "dont_ask")
            self.assertIn("research_warning", result)
            self.assertEqual(result["tools_used"], [])
            snapshot.assert_not_called()
            self.assertNotIn("git", result)
            prepared = cli.spawn_streaming_process.call_args.args[1]
            self.assertFalse(Path(prepared.cwd).exists())

    def test_path_and_permission_policy(self):
        argv = cli.build_command(sys.executable, self.opts(read_only=True)).argv
        idx = argv.index("--tools")
        self.assertEqual(argv[idx + 1 : idx + 4], ["Read", "Glob", "Grep"])
        for keyword in [{"agent": "x"}, {"disable_mcp": False}, {"allowed_tools": "Write"}]:
            with self.assertRaises(ValueError):
                cli.build_command(sys.executable, self.opts(read_only=True, **keyword))
        with temporary_env(QODER_WORKER_ROOTS=str(self.repo)):
            with self.assertRaises(ValueError):
                cli.build_command(sys.executable, self.opts(add_dirs=[str(self.root)]))
            with self.assertRaises(ValueError):
                cli.build_command(sys.executable, self.opts(attachments=[str(self.root / "fake.py")]))

    @unittest.skipUnless(os.name == "nt", "Windows command line")
    def test_utf16_prompt(self):
        prep = cli.build_command("qoder.exe", self.opts("😀" * 17000))
        try:
            self.assertEqual(len(prep.temp_files), 1)
        finally:
            prep.cleanup()

    def test_failed_login_probe_is_unknown(self):
        with patch.object(
            cli,
            "_run_quick_command",
            return_value=subprocess.CompletedProcess([], 1, "", "status query failed"),
        ):
            result = cli.get_cli_status(binary=sys.executable)
        self.assertFalse(result["ok"])
        self.assertIsNone(result["logged_in"])
        self.assertNotIn("version", result)

    def test_reinstall_preserves_both_hosts(self):
        cx = self.root / "cx"
        ag = self.root / "ag"
        cx.mkdir()
        ag.mkdir()
        cfg = cx / "config.toml"
        cfg.write_text(
            "[mcp_servers.qoder_worker]\nenabled=false\ntool_timeout_sec=789\n"
            '[mcp_servers.qoder_worker.env]\nMY_SETTING="old"\n'
        )
        ag_cfg = ag / "mcp_config.json"
        ag_cfg.write_text('{"mcpServers":{"other":{},"qoder-worker":{"env":{"MY_SETTING":"old"}}}}')
        for overrides in [{"cli_bin": "custom", "default_model": "custom"}, {}]:
            common = dict(root=installer.repo_root(), python_exe=Path(sys.executable), **overrides)
            installer.install_codex(codex_dir=cx, **common)
            installer.install_antigravity(plugin_dir=ag, **common)
        entry = tomllib.loads(cfg.read_text())["mcp_servers"]["qoder_worker"]
        self.assertFalse(entry["enabled"])
        self.assertEqual(entry["tool_timeout_sec"], 789)
        ag_servers = json.loads(ag_cfg.read_text())["mcpServers"]
        self.assertIn("other", ag_servers)
        for host in [entry, ag_servers["qoder-worker"]]:
            self.assertEqual(
                host["env"], {"QODER_CLI_BIN": "custom", "QODER_WORKER_MODEL": "custom", "MY_SETTING": "old"}
            )
