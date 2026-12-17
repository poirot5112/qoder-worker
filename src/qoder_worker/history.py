"""Local task history without prompts, responses, commands or session IDs."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from .routing import validate_task_id


def worker_home():
    root = Path(os.getenv("QODER_WORKER_HOME", "").strip() or "~/.qoder-worker").expanduser()
    root.mkdir(parents=True, exist_ok=True)
    return root


def setting(name, default, low, high):
    try:
        return max(low, min(int(os.environ.get("QODER_WORKER_" + name, default)), high))
    except ValueError:
        return default


def _connect():
    conn = sqlite3.connect(worker_home() / "history.sqlite3", timeout=5, isolation_level=None)
    conn.execute("""CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, day TEXT, finished TEXT, project TEXT, model TEXT,
        status TEXT, duration REAL, credits REAL, retries INTEGER, worktree TEXT)""")
    # A side table leaves positional INSERTs from still-running 0.5 clients compatible.
    conn.execute("""CREATE TABLE IF NOT EXISTS delegation_runs (
        run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, stage TEXT, mode TEXT, task_type TEXT,
        selected_model TEXT, edit_seen INTEGER, command_seen INTEGER, reported TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS delegation_task ON delegation_runs(task_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS billing (
        billing_id TEXT PRIMARY KEY, credit_source TEXT, recovered_requests INTEGER)""")
    conn.execute("CREATE TABLE IF NOT EXISTS observed_requests (digest TEXT PRIMARY KEY, owner TEXT)")
    return conn


def record_run(result, project, model, retries, *, meter=None):
    now = datetime.now()
    with closing(_connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if meter is not None:
            # Serialize claims so replayed stream events and overlapping recovery windows
            # cannot charge the same request twice in partial totals.
            for digest in list(meter.requests):
                if meter.requests[digest] is None:
                    continue
                owner = db.execute("SELECT owner FROM observed_requests WHERE digest=?", (digest,)).fetchone()
                if owner is None:
                    db.execute("INSERT INTO observed_requests VALUES(?,?)", (digest, result["job_id"]))
                elif owner[0] != result["job_id"]:
                    del meter.requests[digest]
            if result.get("credit_source") == "partial_recovered":
                result.pop("credits", None)
                result.pop("recovered_requests", None)
                meter.apply(result)
        db.execute(
            "INSERT OR REPLACE INTO billing VALUES(?,?,?)",
            (result["job_id"], result.get("credit_source"), result.get("recovered_requests")),
        )
        db.execute(
            "INSERT OR REPLACE INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                result["job_id"],
                now.date().isoformat(),
                now.isoformat(timespec="seconds"),
                project,
                result.get("model") or model or "default",
                result["status"],
                result["duration_sec"],
                result.get("credits"),
                retries,
                json.dumps(result.get("worktree")),
            ),
        )

        if result.get("task_id"):
            tools = set(result.get("tools_used", []))
            mode = result["mode"]
            task = result.get("task_type")
            if mode == "execution":
                stage = "experiment" if task == "experiment" else "execution"
            else:
                stage = "review" if task == "review" else "research"
            db.execute(
                "INSERT OR REPLACE INTO delegation_runs VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    result["job_id"],
                    validate_task_id(result["task_id"]),
                    stage,
                    mode,
                    task,
                    result.get("selected_model"),
                    bool(tools.intersection({"Write", "Edit", "MultiEdit", "NotebookEdit"})),
                    "Bash" in tools,
                    result.get("verification", {}).get("worker_reported"),
                ),
            )


JOIN = " FROM runs LEFT JOIN delegation_runs ON run_id=id LEFT JOIN billing ON billing_id=id "
FIELDS = "task_id, stage, mode, task_type, selected_model, edit_seen, command_seen, reported, coalesce(credit_source,case when credits is null then 'unknown' else 'legacy' end) credit_source, recovered_requests"


def previous(job_id):
    with closing(_connect()) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT runs.*, " + FIELDS + JOIN + "WHERE id=?", (job_id,)).fetchone()
        if row:
            data = dict(row)
            data["worktree"] = json.loads(data["worktree"] or "null")
            return dict(data, job_id=job_id, historical=True, ok=data["status"] == "completed")


def _coverage(db, where, params):
    # Counts are activity signals only. They cannot certify test outcomes or a valid review.
    rows = db.execute(
        "SELECT stage, status, edit_seen, command_seen, reported, credits, credit_source"
        + JOIN
        + where
        + " ORDER BY runs.rowid",
        params,
    )
    data = {
        "research": 0,
        "execution": 0,
        "experiment": 0,
        "review": 0,
        "incomplete": 0,
        "edit_calls_observed": False,
        "command_calls_observed": False,
        "execution_with_activity": 0,
        "reported_passed": 0,
        "reported_failed": 0,
        "credits": 0.0,
        "unmetered": 0,
        "recovered_runs": 0,
        "recovered_credits": 0.0,
    }
    review_since_execution = False
    latest_verification = None
    for r in rows:
        if r["credits"] is None:
            data["unmetered"] += 1
        else:
            data["credits"] += r["credits"]
            if r["credit_source"] == "partial_recovered":
                data["recovered_runs"] += 1
                data["recovered_credits"] += r["credits"]
        if r["stage"] in ("execution", "experiment"):
            review_since_execution = False
        if r["status"] != "completed":
            data["incomplete"] += 1
            continue
        data[r["stage"]] += 1
        if r["stage"] == "review":
            review_since_execution = True
        if r["stage"] in ("execution", "experiment"):
            latest_verification = r["reported"]
            data["edit_calls_observed"] |= bool(r["edit_seen"])
            data["command_calls_observed"] |= bool(r["command_seen"])
            if r["command_seen"] or (r["stage"] == "execution" and r["edit_seen"]):
                data["execution_with_activity"] += 1
        if r["reported"] in ("passed", "failed"):
            data["reported_" + r["reported"]] += 1
    data["recovered_credits"] = round(data["recovered_credits"], 4)
    data["credits"] = round(data["credits"], 4)
    if not (data["execution"] or data["experiment"]):
        data["guidance"] = (
            "No completed execution. For authorized implementation or experiments delegate the hands-on work with qoder_start(mode='execution')."
        )
    elif latest_verification == "failed":
        data["guidance"] = (
            "The latest completed execution reported failed verification. Inspect failures and re-test before acceptance."
        )
    elif not data["execution_with_activity"]:
        data["guidance"] = (
            "No required edit or shell invocation observed in completed work. Check outputs and permissions."
        )
    elif not review_since_execution:
        data["guidance"] = (
            "Check results directly. For important changes request a fresh task_type='review' with a different model."
        )
    else:
        data["guidance"] = (
            "Check that a different reviewer inspected the latest implementation. Verify changes and key results directly."
        )
    return data


def task_coverage(task_id):
    with closing(_connect()) as db:
        db.row_factory = sqlite3.Row
        return _coverage(db, " WHERE task_id=?", [validate_task_id(task_id)])


def stats(period=None, project=None, task_id=None):
    validate_task_id(task_id)
    if period is None:
        period = "all" if task_id else "today"
    today = date.today()
    start = {
        "today": today,
        "week": today - timedelta(days=today.weekday()),
        "month": today.replace(day=1),
        "all": date.min,
    }[period]
    where = " WHERE day>=?"
    params = [start.isoformat()]
    if task_id:
        where += " AND task_id=?"
        params.append(task_id)
    if project:
        where += " AND project=?"
        params.append(str(Path(project).expanduser().resolve()))
    with closing(_connect()) as db:
        db.row_factory = sqlite3.Row

        db.execute("BEGIN")

        def aggregate(key=None):
            cols = (
                (key + ", " if key else "")
                + """
                count(*) runs, count(credits) metered_runs, round(coalesce(sum(credits),0),4) credits,
                count(*)-count(credits) unmetered,
                count(case when credit_source='partial_recovered' then 1 end) recovered_runs,
                round(coalesce(sum(case when credit_source='partial_recovered' then credits end),0),4) recovered_credits,
                round(avg(duration),2) avg_seconds, coalesce(sum(retries),0) model_retries,
                count(case when status='completed' then 1 end) completed,
                count(case when status='cancelled' then 1 end) cancelled,
                count(case when status='timed_out' then 1 end) timed_out,
                count(case when status='failed' then 1 end) failed,
                round(avg(status='completed'),4) completion_rate"""
            )
            group = " GROUP BY " + key + " ORDER BY runs DESC LIMIT 100" if key else ""
            return [dict(row) for row in db.execute("SELECT " + cols + JOIN + where + group, params)]

        recent = [
            dict(r)
            for r in db.execute(
                "SELECT id job_id, finished, project, model, status, duration, credits, "
                + FIELDS
                + JOIN
                + where
                + " ORDER BY finished DESC, runs.rowid DESC LIMIT 20",
                params,
            )
        ]
        return {
            "period": period,
            **({"task_id": task_id, "delegation": _coverage(db, where, params)} if task_id else {}),
            **aggregate()[0],
            "by_model": aggregate("model"),
            "by_project": aggregate("project"),
            "recent": recent,
        }
