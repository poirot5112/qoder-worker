"""Snapshots of actual worktrees. No index writes, commits, or automatic merges."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path


def _git(cwd, *args, timeout=20, check=True):
    p = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        check=False,
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={
            k: v
            for k, v in os.environ.items()
            if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
        },
    )
    if check and p.returncode:
        raise ValueError(p.stderr.decode("utf8", "replace").strip()[:600] or "git failed")
    return p.stdout.decode("utf8", "replace").rstrip("\n") if not p.returncode else ""


def _paths(raw):
    return {s for s in raw.split("\0") if s}


def _digest(path):
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if not path.exists():
        return "missing"
    if not path.is_file():
        return "directory"
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


@dataclass
class GitSnapshot:
    is_git_repo: bool
    root: str | None = None
    branch: str | None = None
    head: str | None = None
    porcelain: dict = field(default_factory=dict)
    hashes: dict = field(default_factory=dict)
    index: dict = field(default_factory=dict)
    error: str | None = None


_GIT_ERRORS = (ValueError, OSError, subprocess.SubprocessError)


def capture_git_snapshot(cwd: str) -> GitSnapshot:
    try:
        root = _git(cwd, "rev-parse", "--show-toplevel")
        snap = GitSnapshot(
            True,
            root,
            _git(root, "branch", "--show-current") or None,
            _git(root, "rev-parse", "--verify", "HEAD", check=False) or None,
        )
        raw = _git(root, "status", "--porcelain=v1", "-z", "-uall", "--no-renames")
        for line in raw.split("\0"):
            if line:
                name = line[3:]
                snap.porcelain[name] = line[:2]
                snap.hashes[name] = _digest(Path(root) / name)
        if any(code[0] not in " ?" for code in snap.porcelain.values()):
            for item in _git(root, "ls-files", "-s", "-z").split("\0"):
                if item:
                    meta, name = item.split("\t", 1)
                    if name in snap.porcelain and snap.porcelain[name][0] not in " ?":
                        snap.index.setdefault(name, []).append(meta)
        return snap
    except _GIT_ERRORS as exc:
        return GitSnapshot(False, error=str(exc)[:500])


def build_git_summary(cwd: str, before: GitSnapshot | None) -> dict:
    after = capture_git_snapshot(cwd)
    if not after.is_git_repo:
        return {
            "is_git_repo": False,
            "review_available": False,
            "warning": after.error or "Git snapshot unavailable. Inspect files directly.",
        }
    root = after.root
    baseline = bool(before and before.is_git_repo and before.root == root)
    old = before if baseline else GitSnapshot(False)
    paths = set(old.porcelain) | set(after.porcelain)
    changed = {
        p
        for p in paths
        if old.porcelain.get(p) != after.porcelain.get(p)
        or old.hashes.get(p) != after.hashes.get(p)
        or old.index.get(p) != after.index.get(p)
    }
    warning = None if baseline else "No baseline. Listing all dirty files."
    stat = ""
    try:
        if old.head and old.head != after.head and after.head:
            changed |= _paths(_git(root, "diff", "--no-renames", "--name-only", "-z", old.head, after.head))
        elif baseline and not old.head and after.head:
            changed |= _paths(_git(root, "ls-tree", "-r", "--name-only", "-z", after.head))
        base = old.head or after.head
        if base:
            stat = _git(root, "diff", "--no-ext-diff", "--stat", "--stat-count=55", base)
        else:
            stat = "\n".join(
                _git(root, "diff", *args, "--stat", "--stat-count=25") for args in [[], ["--cached"]]
            )
    except _GIT_ERRORS as exc:
        warning = str(exc)[:500]

    def group(pred):
        return sorted(p for p, c in after.porcelain.items() if pred(c))[:100]

    return {
        "is_git_repo": True,
        "root": root,
        "branch": after.branch,
        "head": after.head,
        "base_commit": old.head,
        "review_available": not warning,
        "warning": warning,
        "dirty_files_count": len(after.porcelain),
        "changed_during_run": sorted(changed)[:100],
        "changed_during_run_truncated": len(changed) > 100,
        "preexisting_modified": sorted(changed.intersection(old.porcelain))[:100],
        "staged": group(lambda c: c[0] not in " ?"),
        "unstaged": group(lambda c: c[1] not in " ?"),
        "untracked": group(lambda c: c == "??"),
        "diff_stat": stat[:8000],
        "diff_stat_scope": "whole tracked tree against base, includes prior edits",
    }


def create_worktree(cwd: str, name: str) -> tuple[str, dict]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", name):
        raise ValueError("Use a simple worktree name: letters, digits, hyphens or underscores.")
    source = Path(cwd).resolve()
    root = Path(_git(source, "rev-parse", "--show-toplevel")).resolve()
    relative = source.relative_to(root)
    base = _git(root, "rev-parse", "--verify", "HEAD")
    if (
        relative.parts
        and _git(root, "cat-file", "-t", f"{base}:{relative.as_posix()}", check=False) != "tree"
    ):
        raise ValueError("The requested subdirectory is absent from HEAD.")
    dirty = bool(_git(root, "status", "--porcelain=v1", "-z"))
    tag = f"{name}-{uuid.uuid4().hex[:10]}"
    branch = f"qoder/{tag}"
    path = root.parent / f"{root.name}-qoder-{tag}"
    if path.exists():
        raise ValueError("Worktree destination already exists.")
    _git(root, "worktree", "add", "-b", branch, str(path), base, timeout=120)
    return str(path / relative), {
        "path": str(path),
        "branch": branch,
        "base_commit": base,
        "source_root": str(root),
        "source_dirty_excluded": dirty,
        "integration_status": "pending_review",
    }


def review_worktree(worktree: dict, summary: dict) -> dict:
    """Flag potential collisions before integration. The caller still reviews the patches."""
    root = worktree["source_root"]
    if not summary.get("review_available") or summary.get("changed_during_run_truncated"):
        return {"overlap_checked": False, "warning": "Inspect all worktree changes before integration."}
    try:
        source_head = _git(root, "rev-parse", "--verify", "HEAD")
        raw = _git(root, "status", "--porcelain=v1", "-z", "-uall", "--no-renames")
        local = {line[3:] for line in raw.split("\0") if line}
        if source_head != worktree["base_commit"]:
            local |= _paths(
                _git(root, "diff", "--no-renames", "--name-only", "-z", worktree["base_commit"], source_head)
            )
        return {
            "overlap_checked": True,
            "source_head": source_head,
            "source_overlaps": sorted(local.intersection(summary["changed_during_run"])),
        }
    except _GIT_ERRORS as exc:
        return {"overlap_checked": False, "warning": str(exc)[:500]}
