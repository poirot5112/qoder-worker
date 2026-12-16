"""End-to-end MCP checks. Live CLI tests require explicit opt-in and use synthetic data."""

import asyncio
import json
import os
import secrets
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from qoder_worker.cli_backend import resolve_qoder_binary


async def call(session, tool, **kwargs):
    reply = await session.call_tool(tool, kwargs)
    if reply.is_error:
        raise RuntimeError(str(reply.content)[:500])
    return reply.structured_content or json.loads(reply.content[0].text)


class McpTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def connect(self, binary):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "qoder_worker.server"],
            cwd=str(self.root),
            env={
                "QODER_CLI_BIN": str(binary),
                "QODER_WORKER_HOME": str(self.root / "state"),
                "QODER_WORKER_ROOTS": str(self.root),
            },
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            yield session

    async def test_host_mode_schema(self):
        async with self.connect("nonexistent-qoder-test.exe") as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            for name in ("qoder_ask", "qoder_run", "qoder_start"):
                props = tools[name].input_schema["properties"]
                modes = {v for option in props["mode"]["anyOf"] for v in option.get("enum", [])}
                expected = {"local", "web", "hybrid"}
                if name != "qoder_ask":
                    expected.add("execution")
                    self.assertEqual(props["permission_mode"]["default"], "auto")
                self.assertEqual(modes, expected)
                self.assertIn("web", tools[name].description)

    @unittest.skipUnless(os.name == "nt", "Windows wrapper and process tree")
    async def test_cancel_over_stdio(self):
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "slow.py"
            script.write_text(
                "from pathlib import Path\nimport time\nPath('started').touch()\n"
                "time.sleep(3)\nPath('late-write').touch()\n"
            )
            cmd = Path(td) / "fake.cmd"
            cmd.write_text(f'@echo off\n"{sys.executable}" "{script}"\n', encoding="utf8")
            async with self.connect(cmd) as session:
                task = asyncio.create_task(
                    call(session, "qoder_run", prompt="slow", cwd=str(self.cwd), include_git_summary=False)
                )
                async with asyncio.timeout(10):
                    while not (self.cwd / "started").exists():
                        if task.done():
                            self.fail(str(task.result()))
                        await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.sleep(3.2)
                listing = await call(session, "qoder_job_wait", wait_sec=0)
                self.assertEqual(listing["jobs"][0]["status"], "cancelled")
                self.assertFalse((self.cwd / "late-write").exists())
                self.assertEqual((await call(session, "qoder_stats"))["cancelled"], 1)

    @unittest.skipUnless(os.getenv("QODER_LIVE_TEST") == "1", "opt-in real Qoder calls")
    async def test_live_research(self):
        url = "https://docs.qoder.cn/cli/permissions"
        async with self.connect(resolve_qoder_binary()) as session:
            code = secrets.token_hex(8)
            (self.cwd / "sample.txt").write_text(code)
            web = await call(
                session,
                "qoder_ask",
                cwd=str(self.cwd),
                mode="web",
                prompt="Use WebSearch once to find Qoder CN CLI permissions on docs.qoder.cn. "
                f"Also use WebFetch once on {url}. Return this URL and page title only. Do not read local files.",
                timeout_sec=120,
            )
            self.assertTrue(web["ok"], web)
            self.assertEqual(web["mode"], "web")
            self.assertEqual(set(web["available_tools"]), {"WebSearch", "WebFetch"})
            self.assertEqual(set(web["tools_used"]), {"WebSearch", "WebFetch"})
            self.assertFalse(web.get("permission_denials"))
            self.assertNotIn(code, web["response"])
            self.assertIn(url, web["response"])
            self.assertNotIn("research_warning", web)
            job = await call(
                session,
                "qoder_start",
                cwd=str(self.cwd),
                mode="hybrid",
                prompt=f"Use WebFetch on {url} then Read sample.txt. Report the URL, page title and exact local content. Never include file data in a web request.",
                no_session_persistence=True,
                timeout_sec=120,
            )
            self.assertTrue(job["read_only"])
            result = await call(session, "qoder_job_wait", job_id=job["job_id"], wait_sec=135)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["mode"], "hybrid")
            self.assertEqual(
                set(result["available_tools"]), {"WebSearch", "WebFetch", "Read", "Glob", "Grep"}
            )
            self.assertTrue({"WebFetch", "Read"} <= set(result["tools_used"]))
            self.assertFalse(result.get("permission_denials"))
            self.assertIn(code, result["response"])
            self.assertIn(url, result["response"])
            self.assertEqual((self.cwd / "sample.txt").read_text(), code)
            print(
                "Live research",
                web["tools_used"],
                result["tools_used"],
                (await call(session, "qoder_stats"))["credits"],
            )

    @unittest.skipUnless(os.getenv("QODER_LIVE_TEST") == "1", "opt-in real Qoder calls")
    async def test_real_qoder(self):
        binary = resolve_qoder_binary()
        self.assertTrue(binary)
        async with self.connect(binary) as session:
            code = secrets.token_hex(8)
            (self.cwd / "sample.txt").write_text(code)
            result = await call(
                session,
                "qoder_ask",
                task_type="quick",
                cwd=str(self.cwd),
                prompt="Use Read on sample.txt and return the exact contents only.",
                no_session_persistence=True,
                timeout_sec=90,
            )
            self.assertTrue(result["ok"], result)
            self.assertIn(code, result["response"])
            self.assertEqual(result["selected_model"], "Fast")
            (self.cwd / "test_sample.py").write_text(
                "import pathlib, unittest\nclass Fixture(unittest.TestCase):\n"
                "    def test_file(self):\n"
                "        self.assertEqual(pathlib.Path('result.txt').read_text().strip(), 'TEST_OK')\n"
                "        pathlib.Path('passed').touch()\n"
            )
            start = await call(
                session,
                "qoder_start",
                no_session_persistence=True,
                cwd=str(self.cwd),
                model_fallback=False,
                prompt="In this temporary fixture use Write to create only result.txt containing TEST_OK. "
                "Then use Bash to run python -m unittest in this directory. Report what you did.",
                timeout_sec=90,
            )
            async with asyncio.timeout(110):
                while True:
                    result = await call(session, "qoder_job_wait", job_id=start["job_id"], wait_sec=10)
                    if result["status"] not in ("running", "queued", "finalizing"):
                        break
            self.assertTrue(result["ok"], result)
            self.assertEqual((self.cwd / "result.txt").read_text().strip(), "TEST_OK")
            self.assertEqual(result["mode"], "execution")
            self.assertEqual(result["permission_mode"], "auto")
            self.assertIn("Bash", result["tools_used"])
            self.assertTrue((self.cwd / "passed").exists(), result)
            self.assertFalse(result.get("permission_denials"))
            self.assertFalse(result["git"]["review_available"])
            self.assertEqual(result["verification"]["status"], "unverified")
            self.assertEqual(result["selected_model"], "Qwen4-Max")
            review = await call(
                session,
                "qoder_ask",
                task_type="review",
                cwd=str(self.cwd),
                prompt="Independently read result.txt. Report its exact contents and path.",
                no_session_persistence=True,
                timeout_sec=90,
            )
            self.assertTrue(review["ok"], review)
            self.assertIn("TEST_OK", review["response"])
            self.assertEqual(review["selected_model"], "GLM-5.4")
            self.assertEqual(review["reasoning_effort"], "high")
            self.assertTrue(review["read_only"])
            self.assertEqual(review["mode"], "local")
            info = await call(session, "qoder_stats")
            self.assertEqual(info["completed"], 3)
            print(
                "Live Qoder credits",
                info["credits"],
                "reported runs",
                info["metered_runs"],
                "structured report",
                "worker_report" in result,
            )
