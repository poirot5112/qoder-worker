"""A bounded queue for synchronous and asynchronous CLI tasks."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace

from . import cli_backend as cli
from .git_review import capture_git_snapshot, create_worktree, review_worktree
from .history import previous, record_run, setting, stats, task_coverage
from .routing import route

MAX_RETAINED_JOBS = 50
MAX_LINE = 2_000_000
MAX_STDERR = 64_000


@dataclass
class Job:
    id: str
    binary: str
    opts: cli.RunOptions
    project: str
    created: float = field(default_factory=time.monotonic)
    started: float | None = None
    status: str = "queued"
    events: deque = field(default_factory=lambda: deque(maxlen=cli.DEFAULT_EVENT_LIMIT))
    done: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)
    result: dict | None = None
    worktree: dict | None = None
    session_id: str | None = None
    model: str | None = None
    pid: int | None = None
    retries: int = 0
    requested_model: str | None = None


class Output:
    """Consume NDJSON incrementally. Keep one final answer and a bounded diagnostic tail."""

    def __init__(self, job, lock):
        self.job = job
        self.lock = lock
        self.state = cli._new_state()
        self.raw = ""
        self.stderr = ""
        self.error = None
        self.finished = False
        self.pipe_open = False
        self.activity = False
        self.tools_used = set()
        self.available_tools = None

    def observe_tools(self, item):
        """Keep names only, independent of the bounded progress tail."""
        kind = item.get("type")
        if kind == "system" and item.get("subtype") == "init" and isinstance(item.get("tools"), list):
            self.available_tools = [v[:80] for v in item["tools"][:100] if isinstance(v, str)]
        if kind in ("tool_use", "stream_event"):
            self._add_tool(item.get("tool") or item.get("name"))
        event = item.get("event")
        if kind == "stream_event" and isinstance(event, dict) and event.get("type") == "content_block_start":
            block = event.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                self._add_tool(block.get("name"))
        if kind == "assistant" and isinstance(item.get("message"), dict):
            content = item["message"].get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        self._add_tool(block.get("name"))

    def _add_tool(self, name):
        if isinstance(name, str) and len(self.tools_used) < 100:
            self.tools_used.add(name[:80])

    def read(self, pipe, stdout):
        try:
            while line := pipe.readline(MAX_LINE if stdout else MAX_STDERR):
                if not stdout:
                    self.stderr = (self.stderr + line)[-MAX_STDERR:]
                    continue
                if len(line) >= MAX_LINE and not line.endswith("\n"):
                    self.error = "CLI event exceeded the 2M character limit."
                    continue
                if self.job.opts.output_format == "json":
                    if len(self.raw) + len(line) > MAX_LINE:
                        self.error = "CLI response exceeded the 2M character limit."
                    else:
                        self.raw += line
                    continue
                try:
                    item = json.loads(cli.strip_ansi(line))
                except json.JSONDecodeError:
                    self.raw = (self.raw + line)[-MAX_STDERR:]
                    continue
                if not isinstance(item, dict):
                    continue
                cli._apply_json_object(item, self.state)
                self.observe_tools(item)
                if item.get("type") == "result" or "result" in item:
                    self.finished = True
                if item.get("type") in ("tool_use", "assistant", "stream_event"):
                    self.activity = True
                summary = cli.summarize_stream_event(item)
                with self.lock:
                    self.job.session_id = self.state["session_id"] or self.job.session_id
                    self.job.model = self.state["model"] or self.job.model
                    if summary:
                        self.job.events.append(cli.redact(summary)[:240])
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            self.error = str(exc)
        finally:
            pipe.close()

    def parse(self):
        if self.job.opts.output_format == "json":
            parsed = cli.parse_cli_output(self.raw, self.stderr)
            if not parsed.has_result and parsed.raw_format == "text":
                parsed.text = self.stderr or "No valid JSON response from CLI."
            if not parsed.has_result:
                self.error = self.error or "No valid JSON response from CLI."
        else:
            text = self.state["result_text"] or self.state["last_assistant"] or self.raw
            parsed = cli._parsed(self.state, text, "stream_json")
            if not self.finished or not parsed.has_result:
                self.error = self.error or "Stream ended without a final result."
        if self.error:
            parsed.is_error = True
            self.stderr = (self.stderr + "\n" + self.error).strip()
        return parsed


class JobManager:
    def __init__(self, max_jobs=None):
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._queue = deque()
        self._limit = max_jobs or setting("MAX_JOBS", 3, 1, 16)
        self._active = 0
        self._writing = set()
        self._closed = False

    def start(self, opts, *, stream=True):
        # Registration is synchronous and cheap, so cancellation cannot lose the job ID.
        binary = cli.resolve_qoder_binary(opts.binary)
        if not binary:
            return {"ok": False, "status": "error", "error": "Qoder CLI unavailable. Check QODER_CLI_BIN."}
        opts = route(opts)
        opts = replace(
            opts,
            output_format="stream-json" if stream or opts.mode != "local" else "json",
            cwd=cli.validate_cwd(opts.cwd),
            timeout_sec=max(5, int(opts.timeout_sec)),
        )
        job = Job(
            cli.new_run_id("job"),
            binary,
            opts,
            opts.cwd,
            session_id=opts.session_id,
            model=opts.model,
            requested_model=opts.model,
        )
        with self._lock:
            if self._closed or len(self._queue) >= MAX_RETAINED_JOBS:
                return {"ok": False, "status": "busy", "error": "Queue full or manager closing."}
            self._jobs[job.id] = job
            self._queue.append(job)
            self._dispatch()
            return self._view(job, 8)

    def _dispatch(self):
        while self._queue and self._active < self._limit and not self._closed:
            job = next(
                (
                    item
                    for item in self._queue
                    if item.opts.read_only
                    or item.opts.worktree
                    or os.path.normcase(item.project) not in self._writing
                ),
                None,
            )
            if job is None:
                break
            self._queue.remove(job)
            if not job.opts.read_only and not job.opts.worktree:
                self._writing.add(os.path.normcase(job.project))
            job.status = "running"
            job.started = time.monotonic()
            self._active += 1
            threading.Thread(target=self._worker, args=(job,), name=job.id, daemon=True).start()

    def _worker(self, job):
        isolated = bool(job.opts.worktree)
        try:
            result = self._execute(job)
        except Exception as exc:  # noqa: BLE001 - thread boundary must always signal waiters
            result = {"ok": False, "status": "failed", "error": cli.redact(str(exc))[:1200]}
        finally:
            with self._lock:
                job.status = "finalizing"
        result.update(
            job_id=job.id,
            task_id=job.opts.task_id,
            cwd=job.opts.cwd,
            read_only=job.opts.read_only,
            mode=job.opts.mode,
            permission_mode=job.opts.permission_mode,
            duration_sec=round(time.monotonic() - job.started, 2),
            model_retries=job.retries,
            requested_model=job.requested_model,
            selected_model=job.opts.model,
            task_type=job.opts.task_type,
            reasoning_effort=job.opts.reasoning_effort,
        )
        if job.worktree:
            result["worktree"] = {**job.worktree, **review_worktree(job.worktree, result.get("git", {}))}
        self._record(job, result)
        with self._lock:
            self._finish(job, result)
            if not isolated and not job.opts.read_only:
                self._writing.discard(os.path.normcase(job.project))
            self._active -= 1
            self._dispatch()

    @staticmethod
    def _record(job, result):
        try:
            record_run(result, job.project, job.model, job.retries)
            result["delegation"] = task_coverage(job.opts.task_id)
        except Exception as exc:  # noqa: BLE001 - preserve the task result on telemetry failure
            result["history_error"] = str(exc)

    def _finish(self, job, result):
        job.status = result["status"]
        job.opts.prompt = ""
        job.result = result
        job.done.set()
        completed = [j for j in self._jobs.values() if j.done.is_set()]
        for old in completed[:-MAX_RETAINED_JOBS]:
            self._jobs.pop(old.id, None)

    def _execute(self, job):
        opts = job.opts
        budget = setting("DAILY_CREDITS", 0, 0, 10**9)
        if budget and stats()["credits"] >= budget:
            return {"ok": False, "status": "blocked", "error": "Daily reported credit limit reached."}
        if job.cancel.is_set():
            return {"ok": False, "status": "cancelled"}
        cli.validate_scope(opts.cwd, opts)
        if opts.worktree:
            if not opts.prompt.strip() or opts.continue_last or opts.session_id:
                raise ValueError("Use a fresh task for a new worktree. Resume using its returned cwd.")
            cwd, job.worktree = create_worktree(opts.cwd, opts.worktree)
            job.opts = opts = replace(opts, cwd=cwd, worktree=None, include_git_summary=True)
        before = capture_git_snapshot(opts.cwd) if not opts.read_only and opts.include_git_summary else None
        while True:
            if job.cancel.is_set():
                return {"ok": False, "status": "cancelled"}
            if time.monotonic() - job.started >= opts.timeout_sec:
                return {"ok": False, "status": "timed_out"}
            prepared = cli.build_command(job.binary, opts)
            try:
                if job.cancel.is_set():
                    return {"ok": False, "status": "cancelled"}
                output, rc, timed_out = self._run_process(job, prepared)
                parsed = output.parse()
                reason = output.stderr + "\n" + parsed.text
                if (
                    rc
                    and opts.model_fallback
                    and not job.retries
                    and opts.model.lower() != "auto"
                    and opts.task_type != "review"
                    and not output.pipe_open
                    and not output.activity
                    and not parsed.permission_denials
                    and not parsed.session_id
                    and not parsed.num_turns
                    and not parsed.credits
                    and not parsed.usage
                    and not timed_out
                    and not job.cancel.is_set()
                    and re.search(
                        r"(?im)^(?:error[: ]+)?(?:model\b[^\n]{0,100}\b(?:not found|invalid|unsupported|unavailable)|(?:invalid|unsupported) model\b)",
                        reason,
                    )
                ):
                    job.retries += 1
                    # A pool may not accept parameters for the originally selected model.
                    job.opts = opts = replace(
                        opts, model="Auto", reasoning_effort=None, thinking=None, thinking_budget=None
                    )
                    with self._lock:
                        job.model = "Auto"
                        job.events.append("model unavailable, retrying once with Auto")
                    continue
                with self._lock:
                    job.status = "finalizing"
                stderr = output.stderr
                if timed_out:
                    stderr += f"\nTimed out after {opts.timeout_sec}s."
                result = cli.finish_parsed(
                    parsed=parsed,
                    run_id=job.id,
                    binary=job.binary,
                    prepared=prepared,
                    opts=opts,
                    exit_code=rc,
                    stderr=stderr,
                    duration_sec=time.monotonic() - job.started,
                    timed_out=timed_out,
                    cancelled=job.cancel.is_set(),
                    git_before=before,
                )
                if opts.output_format == "stream-json":
                    result["tools_used"] = sorted(output.tools_used)
                    if opts.task_type == "experiment" and "Bash" not in output.tools_used:
                        result["execution_warning"] = (
                            "No shell invocation observed for experiment. Check artifacts and raw results."
                        )
                    elif opts.mode == "execution" and output.tools_used.isdisjoint(
                        {"Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"}
                    ):
                        result["execution_warning"] = (
                            "No edit or shell invocation observed. Check permissions and actual outcomes."
                        )
                    if opts.read_only and output.available_tools is not None:
                        result["available_tools"] = output.available_tools
                    if opts.mode in ("web", "hybrid") and output.tools_used.isdisjoint(cli.WEB_TOOLS):
                        result["research_warning"] = (
                            "No WebSearch or WebFetch call observed. Verify sources before relying on this answer."
                        )
                if output.pipe_open:
                    result["execution_warning"] = (
                        "CLI exited with an open output pipe. Check for running descendants and verify artifacts before proceeding."
                    )
                return result
            finally:
                prepared.cleanup()

    def _run_process(self, job, prepared):
        output = Output(job, self._lock)
        proc = cli.spawn_streaming_process(job.binary, prepared)
        job.pid = proc.pid
        readers = []
        expired = False
        try:
            for pipe, stdout in [(proc.stdout, True), (proc.stderr, False)]:
                thread = threading.Thread(target=output.read, args=(pipe, stdout), daemon=True)
                thread.start()
                readers.append(thread)
            while proc.poll() is None:
                if job.cancel.wait(0.1):
                    break
                if time.monotonic() - job.started >= job.opts.timeout_sec:
                    expired = True
                    break
        finally:
            if proc.poll() is None:
                cli.terminate_process_tree(proc)
            for thread in readers:
                thread.join(3)
                if thread.is_alive():
                    output.pipe_open = True
                    if not output.finished:
                        output.error = output.error or "CLI output pipe did not close."
            if proc.poll() is None:
                raise RuntimeError(f"Could not confirm termination of process {proc.pid}.")
            job.pid = None
        return output, proc.returncode, expired

    def _view(self, job, count):
        events = list(job.events)[-count:] if count > 0 else []
        if job.done.is_set():
            return dict(job.result, recent_events=events)
        return {
            "ok": True,
            "job_id": job.id,
            "task_id": job.opts.task_id,
            "status": job.status,
            "pid": job.pid,
            "cwd": job.opts.cwd,
            "read_only": job.opts.read_only,
            "mode": job.opts.mode,
            "permission_mode": job.opts.permission_mode,
            "model": job.model,
            "requested_model": job.requested_model,
            "task_type": job.opts.task_type,
            "reasoning_effort": job.opts.reasoning_effort,
            "session_id": job.session_id,
            "timeout_sec": job.opts.timeout_sec,
            "elapsed_sec": round(time.monotonic() - job.created, 2),
            "recent_events": events,
            "worktree": job.worktree,
        }

    def wait_or_status(self, job_id=None, *, wait_sec=30, include_events=8):
        if not job_id:
            return self.list_jobs()
        with self._lock:
            job = self._jobs.get(job_id)
        if not job:
            return previous(job_id) or {"ok": False, "status": "not_found", "error": "Unknown job_id"}
        job.done.wait(max(0, min(wait_sec, 300)))
        with self._lock:
            return self._view(job, include_events)

    def wait_until_done(self, job_id):
        with self._lock:
            job = self._jobs[job_id]
        job.done.wait()
        with self._lock:
            return self._view(job, 8)

    def list_jobs(self):
        with self._lock:
            items = [
                {
                    "job_id": j.id,
                    "task_id": j.opts.task_id,
                    "status": j.status,
                    "cwd": j.opts.cwd,
                    "read_only": j.opts.read_only,
                    "mode": j.opts.mode,
                    "permission_mode": j.opts.permission_mode,
                    "model": j.model,
                    "session_id": j.session_id,
                    "last_event": j.events[-1] if j.events else None,
                }
                for j in reversed(list(self._jobs.values()))
            ]
        return {"ok": True, "jobs": items, "count": len(items), "max_concurrent": self._limit}

    def request_cancel(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.done.is_set() or job.status == "finalizing":
                return job
            job.cancel.set()
            if job.status == "queued":
                self._queue.remove(job)
                result = {
                    "ok": False,
                    "job_id": job_id,
                    "task_id": job.opts.task_id,
                    "status": "cancelled",
                    "duration_sec": 0,
                    "cwd": job.project,
                    "read_only": job.opts.read_only,
                    "mode": job.opts.mode,
                    "permission_mode": job.opts.permission_mode,
                }
                result["task_type"] = job.opts.task_type
                result["selected_model"] = job.opts.model
                job.status = "finalizing"
            else:
                job.status = "cancelling"
                return job
        self._record(job, result)
        with self._lock:
            self._finish(job, result)
        return job

    def cancel(self, job_id):
        job = self.request_cancel(job_id)
        if not job:
            return {"ok": False, "status": "not_found"}
        job.done.wait(20)
        with self._lock:
            return {
                "ok": job.done.is_set() and job.pid is None,
                "job_id": job_id,
                "status": job.status,
                "termination_confirmed": job.done.is_set() and job.pid is None,
            }

    def shutdown(self):
        with self._lock:
            self._closed = True
            active = [j for j in self._jobs.values() if not j.done.is_set()]
            for job in active:
                self.request_cancel(job.id)
        for job in active:
            job.done.wait(25)
