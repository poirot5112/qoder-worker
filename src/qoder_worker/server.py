"""Stdio MCP server exposing Qoder CLI (`qoderclicn` / `qodercli`) as a delegated worker."""

from __future__ import annotations

import asyncio
import atexit
import os
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import __version__
from .cli_backend import RunOptions, get_cli_status
from .comparison import compare_candidates
from .history import stats
from .jobs import MAX_BACKGROUND_SEC, JobManager
from .routing import Mode, ResearchMode, TaskType

PermissionMode = Literal["default", "accept_edits", "bypass_permissions", "dont_ask", "auto"]
ThinkingMode = Literal["auto", "adaptive", "enabled", "disabled"]

MAX_RECURSION_DEPTH = 1

SERVER_INSTRUCTIONS = (
    "Qoder Worker delegates public research, repository exploration, editing, and testing to local Qoder CLI "
    "(preferring CN `qoderclicn`, falling back to `qodercli`/`qoder`). "
    "Start delegation on explicit /qoder-worker, $qoder-worker or a clear request. "
    "Continue for follow-ups to that goal in this conversation without another trigger. "
    "Respect pause, stop and scope changes. Do not extend to unrelated tasks unless conversation mode is on. "
    "For substantial authorized work, give Qoder the main implementation, testing, fixes and parameter sweeps. "
    "Do not stop at read-only research or duplicate the entire investigation. "
    "Use qoder_start(mode='execution', task_type='experiment') for bounded iterative trials. "
    "Delegate substantive implementation, distinct candidate trials, tests and independent review. Verify outputs. "
    "Do not impose arbitrary trial caps. Preserve improving runs, compare all artifacts with qoder_compare, "
    "use qoder_job_finish then wait for normal completion instead of cancelling productive experiments. "
    "When an experiment stops on patience with remaining gaps or a new hypothesis emerges, diagnose the root cause concisely "
    "then launch a fresh focused Qoder experiment or complex job under the same task_id instead of taking over multi-step "
    "coding, ablations, packaging, or large blind evaluations yourself. Delegate post-review fixes, tests and packaging too. "
    "Prefer background jobs for reviews or experiments. Omit timeout_sec unless a real limit applies. "
    "Before a progressing job expires, check scope and use qoder_job_extend if permitted. Never override user time limits. "
    "Keep the task_id returned by the first call across stages and follow-ups. Check delegation and report usage. "
    "Once invoked, follow the `qoder-worker` skill: treat the user's text as a normal request and "
    "automatically classify, pick tool (`qoder_ask`/`qoder_run`/`qoder_start`) and model "
    "using task_type. Independently choose mode for each call without asking the user. "
    "Use local for project-only reading, web for public search/URLs in a fresh empty directory, "
    "hybrid for read-only local plus web research, execution for edits or commands including tests. "
    "Never include private data in web queries. Check primary sources and URLs. "
    "Default development Qwen4-Max, complex Qwen4-Max high, algorithm DeepSeek-V4-Pro, "
    "large_repo Kimi-K3.1-Pro, review GLM-5.4 in a fresh read-only session, support Auto, "
    "quick Fast only for latency. Use an independent reviewer for high-risk changes. "
    "Reuse session_id only for follow-ups on the same task. Verify code and run tests WITHOUT asking "
    "the user for delegation prompts. Keep `disable_mcp=true` (default) unless Qoder-side MCP tools are needed."
)

mcp = MCPServer(
    name="qoder-worker",
    version=__version__,
    instructions=SERVER_INSTRUCTIONS,
)

jobs = JobManager()
atexit.register(jobs.shutdown)


def _timeout(value: int | None, task: TaskType | None, *, background=False, ask=False):
    if value is None:
        if background:
            return 2400 if task == "experiment" else 1200
        if task == "review":
            return 900
        if task == "experiment":
            return 1200
        return 300 if ask else 600
    return max(10, min(value, MAX_BACKGROUND_SEC if background else 1650))


async def _run_and_wait(opts: RunOptions) -> dict[str, Any]:
    started = jobs.start(opts, stream=False)
    if not started["ok"]:
        return started
    job_id = started["job_id"]
    try:
        return await asyncio.to_thread(jobs.wait_until_done, job_id)
    except asyncio.CancelledError:
        # Signal synchronously even when the MCP cancellation scope is already closed.
        jobs.request_cancel(job_id)
        raise


@mcp.tool(
    name="qoder_stats",
    description="Local job statistics without a CLI call. Pass task_id to check research, execution, experiment, review and credits for one goal. Default period is all for task_id, today otherwise.",
    annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
)
async def qoder_stats(
    period: Literal["today", "week", "month", "all"] | None = None,
    cwd: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(stats, period, cwd, task_id)


def _recursion_guard() -> dict[str, Any] | None:
    try:
        depth = int(os.environ.get("QODER_WORKER_DEPTH", "0"))
    except ValueError:
        depth = 0
    if depth >= MAX_RECURSION_DEPTH:
        return {
            "ok": False,
            "status": "blocked",
            "error": (
                f"Recursive delegation blocked (QODER_WORKER_DEPTH={depth}). "
                "A Qoder worker cannot invoke qoder-worker again."
            ),
        }
    return None


@mcp.tool(
    name="qoder_status",
    description=(
        "Check Qoder CLI binary path, version, and login status. "
        "Optionally include available models or recent project sessions. "
        "Manual delegation only (use when user asks about Qoder or invokes `qoder-worker`)."
    ),
    annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
)
async def qoder_status(
    include_models: bool = False,
    include_sessions: bool = False,
    cwd: str | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        get_cli_status,
        include_models=include_models,
        include_sessions=include_sessions,
        cwd=cwd,
    )


@mcp.tool(
    name="qoder_ask",
    description=(
        "Choose read-only mode by task: web for public search or URLs without project access (no files or reused sessions), "
        "hybrid for project plus web, local (default) for project only. No shell or edits. "
        "WebSearch and WebFetch are built in and need no MCP. "
        "Research alone will not implement changes. Use qoder_start for authorized execution. "
        "For large reviews use qoder_start instead. Synchronous review defaults to 900s. "
        "Use task_type='review' for an independent review without a previous session. "
        "For explicit delegation or its follow-ups. Omit task_id for a new goal, reuse it across stages. "
        "task_id only groups jobs and never resumes sessions or grants permissions."
    ),
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True),
)
async def qoder_ask(
    prompt: str,
    cwd: str,
    model: str | None = None,
    task_type: TaskType | None = None,
    model_fallback: bool = True,
    reasoning_effort: str | None = None,
    thinking: ThinkingMode | None = None,
    session_id: str | None = None,
    continue_last: bool = False,
    fork_session: bool = False,
    no_session_persistence: bool = False,
    add_dirs: list[str] | None = None,
    attachments: list[str] | None = None,
    disable_mcp: bool = True,
    timeout_sec: int | None = None,
    max_response_chars: int = 16_000,
    mode: ResearchMode | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    blocked = _recursion_guard()
    if blocked:
        return blocked
    opts = RunOptions(
        prompt=prompt,
        mode=mode,
        task_id=task_id,
        cwd=cwd,
        read_only=True,
        model=model,
        task_type=task_type,
        model_fallback=model_fallback,
        reasoning_effort=reasoning_effort,
        thinking=thinking,
        permission_mode="dont_ask",
        session_id=session_id,
        continue_last=continue_last,
        fork_session=fork_session,
        no_session_persistence=no_session_persistence,
        add_dirs=add_dirs or [],
        attachments=attachments or [],
        disable_mcp=disable_mcp,
        timeout_sec=_timeout(timeout_sec, task_type, ask=True),
        include_git_summary=False,
        max_response_chars=max(2000, min(max_response_chars, 100_000)),
    )
    return await _run_and_wait(opts)


@mcp.tool(
    name="qoder_run",
    description=(
        "Execute a coding, editing, refactoring, or testing task in Qoder CLI and wait for completion. "
        "Use mode=execution (default, auto permissions) for edits, shell commands and optional web. "
        "Choose local, web or hybrid for read-only research. Only explicitly trusted tasks may use bypass_permissions. "
        "Review git changes and verification separately. "
        "For tasks likely exceeding a few minutes or running in parallel, prefer `qoder_start`. "
        "For explicit delegation or its follow-ups. Omit task_id for a new goal, reuse it across stages. "
        "task_id only groups jobs and never resumes sessions or grants permissions."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
)
async def qoder_run(
    prompt: str,
    cwd: str,
    model: str | None = None,
    task_type: TaskType | None = None,
    model_fallback: bool = True,
    reasoning_effort: str | None = None,
    thinking: ThinkingMode | None = None,
    permission_mode: PermissionMode = "auto",
    worktree: str | None = None,
    session_id: str | None = None,
    continue_last: bool = False,
    fork_session: bool = False,
    session_name: str | None = None,
    no_session_persistence: bool = False,
    add_dirs: list[str] | None = None,
    attachments: list[str] | None = None,
    agent: str | None = None,
    allowed_tools: str | None = None,
    disallowed_tools: str | None = None,
    disable_mcp: bool = True,
    max_output_tokens: str | None = None,
    timeout_sec: int | None = None,
    include_git_summary: bool = True,
    max_response_chars: int = 20_000,
    mode: Mode | None = None,
    trial_policy: dict[str, Any] | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    blocked = _recursion_guard()
    if blocked:
        return blocked
    opts = RunOptions(
        prompt=prompt,
        mode=mode,
        task_id=task_id,
        cwd=cwd,
        read_only=False,
        trial_policy=trial_policy,
        model=model,
        task_type=task_type,
        model_fallback=model_fallback,
        reasoning_effort=reasoning_effort,
        thinking=thinking,
        permission_mode=permission_mode,
        worktree=worktree,
        session_id=session_id,
        continue_last=continue_last,
        fork_session=fork_session,
        session_name=session_name,
        no_session_persistence=no_session_persistence,
        add_dirs=add_dirs or [],
        attachments=attachments or [],
        agent=agent,
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        disable_mcp=disable_mcp,
        max_output_tokens=max_output_tokens,
        timeout_sec=_timeout(timeout_sec, task_type),
        include_git_summary=include_git_summary,
        max_response_chars=max(2000, min(max_response_chars, 100_000)),
    )
    return await _run_and_wait(opts)


@mcp.tool(
    name="qoder_start",
    description=(
        "Launch a Qoder CLI task asynchronously in the background and return `job_id` immediately. "
        "Use for long-running tasks (to avoid MCP timeouts) or parallel subtasks (optionally with `worktree`). "
        "Choose mode=local (project), web (public web only), hybrid (both) for read-only research, "
        "or execution for edits and tests (default unless read_only or review). "
        "For iterative benchmarks, pass task_type='experiment' with baseline, metrics, limits and stop criteria. "
        "trial_policy for experiments: direction min/max, min_trials=3, patience=5, min_delta=0, optional baseline, target "
        "and max_trials only for explicit limits. No automatic hard trial cutoff. Report one round-best dev score per round. "
        "Omit timeout_sec unless constrained: experiment defaults to 2400s, other jobs 1200s. "
        "Use qoder_job_wait with wait_sec=180 to 300 (max 600) and include_events=0 for long runs. "
        "For explicit delegation or its follow-ups. Omit task_id for a new goal, reuse it across stages. "
        "task_id only groups jobs and never resumes sessions or grants permissions."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
)
async def qoder_start(
    prompt: str,
    cwd: str,
    read_only: bool = False,
    model: str | None = None,
    task_type: TaskType | None = None,
    model_fallback: bool = True,
    reasoning_effort: str | None = None,
    thinking: ThinkingMode | None = None,
    permission_mode: PermissionMode = "auto",
    worktree: str | None = None,
    session_id: str | None = None,
    continue_last: bool = False,
    fork_session: bool = False,
    session_name: str | None = None,
    no_session_persistence: bool = False,
    add_dirs: list[str] | None = None,
    attachments: list[str] | None = None,
    agent: str | None = None,
    allowed_tools: str | None = None,
    disallowed_tools: str | None = None,
    disable_mcp: bool = True,
    max_output_tokens: str | None = None,
    timeout_sec: int | None = None,
    include_git_summary: bool = True,
    max_response_chars: int = 20_000,
    mode: Mode | None = None,
    trial_policy: dict[str, Any] | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    blocked = _recursion_guard()
    if blocked:
        return blocked
    opts = RunOptions(
        prompt=prompt,
        mode=mode,
        task_id=task_id,
        cwd=cwd,
        read_only=read_only,
        trial_policy=trial_policy,
        model=model,
        task_type=task_type,
        model_fallback=model_fallback,
        reasoning_effort=reasoning_effort,
        thinking=thinking,
        permission_mode="dont_ask" if read_only else permission_mode,
        worktree=worktree,
        session_id=session_id,
        continue_last=continue_last,
        fork_session=fork_session,
        session_name=session_name,
        no_session_persistence=no_session_persistence,
        add_dirs=add_dirs or [],
        attachments=attachments or [],
        agent=agent,
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        disable_mcp=disable_mcp,
        max_output_tokens=max_output_tokens,
        timeout_sec=_timeout(timeout_sec, task_type, background=True),
        include_git_summary=include_git_summary,
        max_response_chars=max(2000, min(max_response_chars, 100_000)),
    )
    return jobs.start(opts)


@mcp.tool(
    name="qoder_job_wait",
    description=(
        "Wait up to `wait_sec` (0 to poll immediately, max 600; use 240-300 for long runs) for a background Qoder job from `qoder_start`, "
        "returning live progress events or the final result and `git` summary. "
        "Wait expiry is a poll, not a job timeout. Check remaining_sec and near_timeout even with zero events. "
        "Set compact=true to omit duplicate prose for successful structured reports. "
        "Repeat with compact=false for the full answer. Omit job_id to list recent background jobs."
    ),
    annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
)
async def qoder_job_wait(
    job_id: str | None = None,
    wait_sec: int = 30,
    include_events: int = 8,
    compact: bool = False,
) -> dict[str, Any]:
    result = await asyncio.to_thread(
        jobs.wait_or_status,
        job_id,
        wait_sec=wait_sec,
        include_events=include_events,
    )
    report = result.get("worker_report") or {}
    if (
        compact
        and result.get("ok")
        and report.get("summary")
        and report.get("verification") == "passed"
        and report.get("tests")
        and not result.get("permission_denials")
        and not result.get("execution_warning")
        and not result.get("response_truncated")
        and "response" in result
    ):
        result = dict(result)
        result.pop("response")
        result["response_omitted"] = True
    return result


@mcp.tool(
    name="qoder_job_extend",
    description=(
        "Raise a running qoder_start job's total runtime limit from its original start, up to 3600 seconds. "
        "Use only when progress warrants it and the user has not imposed a shorter limit. "
        "Does not restart a process, grant permissions or change polling. Pass the new total, not extra seconds."
    ),
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
async def qoder_job_extend(job_id: str, timeout_sec: int) -> dict[str, Any]:
    return _recursion_guard() or jobs.extend(job_id, timeout_sec)


@mcp.tool(
    name="qoder_job_finish",
    description=(
        "Ask a running experiment to finish after its current trial, preserve best artifacts and return usage. "
        "Cooperative only: inspect experiment.finish_acknowledged to verify the worker checked its budget helper; "
        "an acknowledged finish gets one 30s grace window at expiry (within platform caps). "
        "Wait with qoder_job_wait. Use cancel for immediate termination."
    ),
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
async def qoder_job_finish(job_id: str) -> dict[str, Any]:
    return _recursion_guard() or jobs.request_finish(job_id)


@mcp.tool(
    name="qoder_compare",
    description="Locally compare baseline and all candidates on identical scenarios. scores maps candidate names to scenario ID to numeric score. Use separate calls for development and untouched holdout.",
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
async def qoder_compare(
    baseline: str,
    scores: dict[str, dict[str, Any]],
    direction: Literal["min", "max"] = "min",
    split: Literal["development", "holdout"] = "development",
) -> dict[str, Any]:
    return compare_candidates(baseline, scores, direction, split)


@mcp.tool(
    name="qoder_job_cancel",
    description="Cancel and terminate a running background Qoder job started with `qoder_start`.",
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True),
)
async def qoder_job_cancel(job_id: str) -> dict[str, Any]:
    jobs.request_cancel(job_id)
    return await asyncio.to_thread(jobs.cancel, job_id)


def main() -> None:
    try:
        mcp.run(transport="stdio")
    finally:
        jobs.shutdown()


if __name__ == "__main__":
    main()
