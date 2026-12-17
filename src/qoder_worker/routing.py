"""Explicit task routing shared by the MCP tools and CLI command builder."""

import os
import re
import uuid
from dataclasses import replace
from typing import Literal, get_args

ResearchMode = Literal["local", "web", "hybrid"]
Mode = Literal[ResearchMode, "execution"]

TaskType = Literal[
    "development", "complex", "algorithm", "large_repo", "experiment", "review", "support", "quick"
]

DEFAULT_MODEL = "Qwen4-Max"
TASK_MODELS = {
    "development": DEFAULT_MODEL,
    "complex": DEFAULT_MODEL,
    "algorithm": "DeepSeek-V4-Pro",
    "large_repo": "Kimi-K3.1-Pro",
    "experiment": "DeepSeek-V4-Pro",
    "review": "GLM-5.4",
    "support": "Auto",
    "quick": "Fast",
}
DEEP_TASKS = {"complex", "algorithm", "large_repo", "review", "experiment"}
HIGH_EFFORT_MODELS = {TASK_MODELS[t].casefold() for t in DEEP_TASKS}


def default_model():
    return os.getenv("QODER_WORKER_MODEL", "").strip() or DEFAULT_MODEL


def validate_task_id(value):
    if value is not None and not re.fullmatch(r"task-[0-9a-f]{32}", value):
        raise ValueError("Reuse task_id from a previous call or omit it for a new goal.")
    return value


def route(opts):
    """No prompt guessing. Explicit model > task-specific route > configured default."""
    task = opts.task_type
    if task is not None and task not in TASK_MODELS:
        raise ValueError(f"Unknown task_type: {task}")
    model = (opts.model or "").strip() or (TASK_MODELS[task] if task else default_model())
    effort = opts.reasoning_effort
    if (
        task in DEEP_TASKS
        and model.casefold() in HIGH_EFFORT_MODELS
        and effort is None
        and opts.thinking != "disabled"
        and opts.thinking_budget is None
    ):
        effort = "high"
    if task == "review" and (opts.session_id or opts.continue_last or opts.fork_session):
        raise ValueError(
            "Independent review needs a fresh session. Omit session_id, continue_last and fork_session."
        )
    must_read = opts.read_only or task == "review"
    mode = opts.mode if opts.mode is not None else ("local" if must_read else "execution")
    if mode not in get_args(Mode):
        raise ValueError(f"Unknown mode: {mode}")
    if mode == "execution" and must_read:
        raise ValueError("execution conflicts with read_only or review. Choose local, web or hybrid.")
    if mode == "web" and (
        opts.attachments
        or opts.add_dirs
        or opts.worktree
        or opts.session_id
        or opts.continue_last
        or opts.fork_session
    ):
        raise ValueError(
            "web requires a fresh session without files, extra directories or worktrees. "
            "Choose hybrid if project context is needed."
        )
    read_only = mode != "execution"
    if task == "experiment" and read_only:
        raise ValueError(
            "experiment runs commands. Use execution if authorized or algorithm for read-only design."
        )
    if read_only and (opts.agent or opts.allowed_tools or not opts.disable_mcp):
        raise ValueError(
            "Research modes use built-in tools only. Omit agent and allowed_tools, keep disable_mcp=true."
        )
    if opts.trial_policy is not None:
        if task != "experiment":
            raise ValueError("trial_policy requires task_type=experiment")
        from .budget import decide_trials

        try:
            decide_trials([], **opts.trial_policy)
        except TypeError as exc:
            raise ValueError(f"Invalid trial_policy: {exc}") from exc
    return replace(
        opts,
        model=model,
        reasoning_effort=effort,
        mode=mode,
        task_id=validate_task_id(opts.task_id) or "task-" + uuid.uuid4().hex,
        read_only=read_only,
        permission_mode="dont_ask" if read_only else opts.permission_mode,
        no_session_persistence=opts.no_session_persistence or mode == "web",
    )
