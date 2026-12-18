"""Unit and MCP-stdio smoke tests for qoder_worker."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tomlkit

from qoder_worker.cli_backend import (
    MAX_INLINE_PROMPT_CHARS,
    READ_ONLY_DISALLOWED_TOOLS,
    RunOptions,
    build_command,
    build_git_summary,
    capture_git_snapshot,
    detect_hint,
    execute_qoder_sync,
    parse_cli_output,
    truncate_text,
)
from qoder_worker.installer import (
    ANTIGRAVITY_SERVER_KEY,
    CODEX_SERVER_KEY,
    PLUGIN_NAME,
    doctor,
    install_antigravity,
    install_codex,
    repo_root,
    uninstall_antigravity,
    uninstall_codex,
)
from qoder_worker.jobs import JobManager


class CliBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self._old_home = os.environ.get("QODER_WORKER_HOME")
        os.environ["QODER_WORKER_HOME"] = str(self.tmp_dir / "home")

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("QODER_WORKER_HOME", None)
        else:
            os.environ["QODER_WORKER_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_build_command_read_only(self) -> None:
        opts = RunOptions(
            prompt="Explain main.py", cwd=str(self.tmp_dir), read_only=True, disallowed_tools="WebFetch"
        )
        prep = build_command("qoderclicn.exe", opts)
        try:
            self.assertIn("-p", prep.argv)
            self.assertIn("dont_ask", prep.argv)
            dis_idx = prep.argv.index("--disallowed-tools")
            self.assertEqual(prep.argv[dis_idx + 1], f"{READ_ONLY_DISALLOWED_TOOLS},WebSearch,WebFetch")
            self.assertIn("--strict-mcp-config", prep.argv)
            self.assertEqual(prep.argv[-2:], ["--", "Explain main.py"])
        finally:
            prep.cleanup()

        prep_mcp = build_command(
            "qoderclicn.exe", RunOptions(prompt="hi", cwd=str(self.tmp_dir), disable_mcp=False)
        )
        try:
            self.assertNotIn("--strict-mcp-config", prep_mcp.argv)
        finally:
            prep_mcp.cleanup()

    def test_build_command_execution_defaults_and_options(self) -> None:
        opts = RunOptions(
            prompt="Implement feature",
            cwd=str(self.tmp_dir),
            model="performance",
            reasoning_effort="high",
            thinking="enabled",
            session_id="sess-123",
            fork_session=True,
            disable_mcp=True,
        )
        prep = build_command("qoderclicn.exe", opts)
        try:
            self.assertEqual(prep.argv[prep.argv.index("--permission-mode") + 1], "auto")
            self.assertIn("-m", prep.argv)
            self.assertIn("performance", prep.argv)
            self.assertNotIn("--worktree", prep.argv)
            self.assertIn("-r", prep.argv)
            self.assertIn("sess-123", prep.argv)
            self.assertIn("--fork-session", prep.argv)
            self.assertIn("--strict-mcp-config", prep.argv)
        finally:
            prep.cleanup()

    def test_build_command_validation(self) -> None:
        with self.assertRaises(ValueError):
            build_command("qoderclicn.exe", RunOptions(prompt="hi", cwd=str(self.tmp_dir / "missing")))
        with self.assertRaises(ValueError):
            build_command("qoderclicn.exe", RunOptions(prompt="  ", cwd=str(self.tmp_dir)))
        with self.assertRaises(ValueError):
            build_command(
                "qoderclicn.exe",
                RunOptions(prompt="hi", cwd=str(self.tmp_dir), session_id="s1", continue_last=True),
            )
        with self.assertRaises(ValueError):
            build_command(
                "qoderclicn.exe",
                RunOptions(prompt="hi", cwd=str(self.tmp_dir), read_only=True, worktree="wt"),
            )

    def test_build_command_large_prompt_uses_attachment(self) -> None:
        huge = "A" * (MAX_INLINE_PROMPT_CHARS + 500)
        prep = build_command("qoderclicn.exe", RunOptions(prompt=huge, cwd=str(self.tmp_dir)))
        self.assertEqual(len(prep.temp_files), 1)
        att_file = prep.temp_files[0]
        self.assertTrue(att_file.is_file())
        self.assertEqual(att_file.read_text(encoding="utf-8"), huge)
        self.assertIn("--attachment", prep.argv)
        self.assertLess(len(prep.argv[-1]), 300)
        prep.cleanup()
        self.assertFalse(att_file.exists())

    def test_parse_cli_output_variants(self) -> None:
        single = parse_cli_output(
            json.dumps(
                {
                    "session_id": "s1",
                    "result": "All done",
                    "usage": {"input_tokens": 10, "context_usage_ratio": 0.125},
                    "cost_usd": 0.01,
                    "total_credits": 0.45,
                    "permission_denials": [{"tool": "Bash"}],
                }
            ),
            "",
        )
        self.assertEqual(single.session_id, "s1")
        self.assertEqual(single.text, "All done")
        self.assertEqual(single.cost_usd, 0.01)
        self.assertEqual(single.credits, 0.45)
        self.assertEqual(single.context_usage_ratio, 0.125)
        self.assertEqual(len(single.permission_denials), 1)
        self.assertFalse(single.is_error)

        ndjson = "\n".join(
            [
                "some banner line",
                json.dumps({"type": "system", "subtype": "init", "session_id": "s2"}),
                json.dumps(
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Working..."}]}}
                ),
                json.dumps(
                    {"type": "result", "subtype": "success", "result": "Final answer", "num_turns": 3}
                ),
            ]
        )
        streamed = parse_cli_output(ndjson, "")
        self.assertEqual(streamed.session_id, "s2")
        self.assertEqual(streamed.text, "Final answer")
        self.assertEqual(streamed.num_turns, 3)
        self.assertFalse(streamed.is_error)

        recovered_stream = "\n".join(
            [
                json.dumps({"type": "tool_result", "is_error": True, "status": "failed"}),
                json.dumps({"type": "error", "message": "transient hiccup"}),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "Recovered answer",
                        "credits": 1.25,
                    }
                ),
            ]
        )
        recovered = parse_cli_output(recovered_stream, "")
        self.assertFalse(recovered.is_error)
        self.assertEqual(recovered.text, "Recovered answer")
        self.assertEqual(recovered.credits, 1.25)

        only_err = parse_cli_output(json.dumps({"type": "error", "message": "fatal"}), "")
        self.assertTrue(only_err.is_error)
        self.assertEqual(only_err.text, "fatal")

        res_err = parse_cli_output(
            json.dumps({"type": "result", "subtype": "error_during_execution", "result": "bad"}), ""
        )
        self.assertTrue(res_err.is_error)

        plain = parse_cli_output("", "\x1b[31mNot logged in · Please run /login\x1b[0m")
        self.assertIn("Not logged in", plain.text)
        hint = detect_hint("C:\\bin\\qoderclicn.exe", 1, plain.text, "")
        self.assertIsNotNone(hint)
        self.assertIn("qoderclicn login", hint or "")
        mhint = detect_hint("C:\\bin\\qoderclicn.exe", 1, "", "Error: model foo not found")
        self.assertIn("Auto", mhint or "")

    def test_truncate_text(self) -> None:
        short, flag = truncate_text("hello", 100)
        self.assertEqual(short, "hello")
        self.assertFalse(flag)

        long_str = "x" * 1000
        cut, flag2 = truncate_text(long_str, 300)
        self.assertTrue(flag2)
        self.assertIn("truncated", cut)
        self.assertLess(len(cut), 500)

    def test_git_summary_tracks_changes(self) -> None:
        repo = self.tmp_dir / "repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        (repo / "dirty.txt").write_text("preexisting\n", encoding="utf-8")
        before = capture_git_snapshot(str(repo))

        (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        (repo / "new.txt").write_text("created\n", encoding="utf-8")
        summary = build_git_summary(str(repo), before)
        self.assertTrue(summary["is_git_repo"])
        joined = "\n".join(summary["changed_during_run"])
        self.assertIn("a.txt", joined)
        self.assertIn("new.txt", joined)
        self.assertNotIn("dirty.txt", joined)


class FakeCliExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.work_dir = self.tmp_dir / "work"
        self.work_dir.mkdir()
        self.fake_script = self.tmp_dir / "fake_cli.py"
        self.fake_script.write_text(
            "import json, sys, time\n"
            "prompt = sys.argv[-1]\n"
            "fmt = 'json'\n"
            "if '-o' in sys.argv:\n"
            "    fmt = sys.argv[sys.argv.index('-o') + 1]\n"
            "if 'SLEEP' in prompt:\n"
            "    print(json.dumps({'type':'system','subtype':'init','session_id':'s-sleep'}), flush=True)\n"
            "    time.sleep(30)\n"
            "if fmt == 'stream-json':\n"
            "    print(json.dumps({'type':'system','subtype':'init','session_id':'s-stream'}), flush=True)\n"
            "    print(json.dumps({'type':'stream_event','tool':'Read','status':'invoked','input':{'path':'a.py'}}), flush=True)\n"
            "    print(json.dumps({'type':'result','subtype':'success','result':'stream ok: ' + prompt}), flush=True)\n"
            "else:\n"
            "    print(json.dumps({'session_id':'s-sync','result':'sync ok: ' + prompt}))\n",
            encoding="utf-8",
        )
        self._old_home = os.environ.get("QODER_WORKER_HOME")
        os.environ["QODER_WORKER_HOME"] = str(self.tmp_dir / "home")

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("QODER_WORKER_HOME", None)
        else:
            os.environ["QODER_WORKER_HOME"] = self._old_home
        self._tmp.cleanup()

    def _wrapper_cmd(self) -> str:
        cmd = self.tmp_dir / "fake_qoder.cmd"
        cmd.write_text(f'@echo off\r\n"{sys.executable}" "{self.fake_script}" %*\r\n', encoding="utf-8")
        return str(cmd)

    def test_sync_and_async_jobs(self) -> None:
        fake_bin = self._wrapper_cmd()
        res = execute_qoder_sync(
            RunOptions(prompt="hello", cwd=str(self.work_dir), read_only=True, binary=fake_bin)
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["session_id"], "s-sync")
        self.assertEqual(res["response"], "sync ok: hello")
        self.assertTrue(Path(res["log_path"]).is_file())

        jm = JobManager()
        try:
            started = jm.start(
                RunOptions(prompt="bg-task", cwd=str(self.work_dir), read_only=True, binary=fake_bin)
            )
            self.assertTrue(started["ok"], started)
            done = jm.wait_or_status(started["job_id"], wait_sec=15)
            self.assertTrue(done["ok"], done)
            self.assertEqual(done["session_id"], "s-stream")
            self.assertEqual(done["response"], "stream ok: bg-task")
            self.assertTrue(any("tool:Read" in ev for ev in done["recent_events"]))

            listed = jm.list_jobs()
            self.assertEqual(listed["count"], 1)

            slow = jm.start(
                RunOptions(prompt="SLEEP", cwd=str(self.work_dir), read_only=True, binary=fake_bin)
            )
            cancelled = jm.cancel(slow["job_id"])
            self.assertTrue(cancelled["ok"], cancelled)
            self.assertEqual(cancelled["status"], "cancelled")
        finally:
            jm.shutdown()

    def test_timeout_and_stderr(self) -> None:
        fake_bin = self._wrapper_cmd()
        res = execute_qoder_sync(
            RunOptions(prompt="SLEEP", cwd=str(self.work_dir), read_only=True, binary=fake_bin, timeout_sec=1)
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "timed_out")
        self.assertIn("Timed out", res.get("stderr", ""))
        self.assertEqual(res["timeout_source"], "worker_runtime_limit")
        self.assertEqual(res["timeout_sec"], 5)
        self.assertIn("recovery", res)


class InstallerTests(unittest.TestCase):
    def test_install_doctor_uninstall_preserves_existing_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ag_dir = base / "ag" / PLUGIN_NAME
            cx_dir = base / "codex"
            cx_dir.mkdir(parents=True)
            cfg = cx_dir / "config.toml"
            original = (
                "# keep this comment\n"
                'model = "gpt-example"\n\n'
                "[mcp_servers.browse]\n"
                'command = "C:\\\\bin\\\\browse.exe"\n'
                'args = ["mcp"]\n'
            )
            cfg.write_text(original, encoding="utf-8")

            root = repo_root()
            py_exe = Path(sys.executable)
            install_antigravity(root=root, python_exe=py_exe, plugin_dir=ag_dir, default_model="auto")
            install_codex(
                root=root, python_exe=py_exe, codex_dir=cx_dir, default_model="auto", tool_timeout_sec=900
            )

            self.assertTrue((cx_dir / "config.toml.qoder-worker.bak").is_file())
            self.assertEqual((cx_dir / "config.toml.qoder-worker.bak").read_text(encoding="utf-8"), original)

            parsed = tomlkit.parse(cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model"], "gpt-example")
            self.assertIn("browse", parsed["mcp_servers"])
            self.assertIn(CODEX_SERVER_KEY, parsed["mcp_servers"])
            self.assertEqual(parsed["mcp_servers"][CODEX_SERVER_KEY]["tool_timeout_sec"], 900)
            self.assertIn("# keep this comment", cfg.read_text(encoding="utf-8"))
            self.assertTrue((cx_dir / "skills" / PLUGIN_NAME / "SKILL.md").is_file())

            mcp_json = json.loads((ag_dir / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn(ANTIGRAVITY_SERVER_KEY, mcp_json["mcpServers"])
            self.assertTrue((ag_dir / "plugin.json").is_file())
            self.assertTrue((ag_dir / "skills" / PLUGIN_NAME / "SKILL.md").is_file())

            doc_report = doctor(root=root, plugin_dir=ag_dir, codex_dir=cx_dir)
            self.assertTrue(doc_report["antigravity"]["installed"])
            self.assertTrue(doc_report["codex"]["mcp_registered"])
            self.assertTrue(doc_report["codex"]["skill_exists"])

            self.assertTrue(uninstall_antigravity(ag_dir))
            self.assertFalse(ag_dir.exists())
            un_cx = uninstall_codex(cx_dir)
            self.assertTrue(un_cx["removed_mcp"])
            self.assertTrue(un_cx["removed_skill"])
            after = tomlkit.parse(cfg.read_text(encoding="utf-8"))
            self.assertIn("browse", after["mcp_servers"])
            self.assertNotIn(CODEX_SERVER_KEY, after["mcp_servers"])


class McpStdioSmokeTests(unittest.TestCase):
    def test_stdio_handshake_and_tools(self) -> None:
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        async def _run() -> tuple[list[str], str]:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "qoder_worker.server"],
                cwd=str(Path.home()),
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                names = sorted(t.name for t in tools_resp.tools)
                status_resp = await session.call_tool("qoder_status", {})
                text = "\n".join(getattr(c, "text", "") for c in status_resp.content)
                return names, text

        names, status_text = asyncio.run(_run())
        self.assertEqual(
            names,
            [
                "qoder_ask",
                "qoder_compare",
                "qoder_job_cancel",
                "qoder_job_extend",
                "qoder_job_finish",
                "qoder_job_wait",
                "qoder_run",
                "qoder_start",
                "qoder_stats",
                "qoder_status",
            ],
        )
        self.assertIn("installed", status_text)


if __name__ == "__main__":
    unittest.main()
