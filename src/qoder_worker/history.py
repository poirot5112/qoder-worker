"""Local task history without prompts, responses, commands or session IDs."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path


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
    return conn


def record_run(result, project, model, retries):
    now = datetime.now()
    with closing(_connect()) as db:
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


def previous(job_id):
    with closing(_connect()) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM runs WHERE id=?", (job_id,)).fetchone()
        if row:
            data = dict(row)
            data["worktree"] = json.loads(data["worktree"])
            return dict(data, job_id=job_id, historical=True, ok=data["status"] == "completed")


def stats(period="today", project=None):
    today = date.today()
    start = {
        "today": today,
        "week": today - timedelta(days=today.weekday()),
        "month": today.replace(day=1),
        "all": date.min,
    }[period]
    where = " WHERE day>=?"
    params = [start.isoformat()]
    if project:
        where += " AND project=?"
        params.append(str(Path(project).expanduser().resolve()))
    with closing(_connect()) as db:
        db.row_factory = sqlite3.Row

        def aggregate(key=None):
            cols = (
                (key + ", " if key else "")
                + """
                count(*) runs, count(credits) metered_runs, round(coalesce(sum(credits),0),4) credits,
                round(avg(duration),2) avg_seconds, coalesce(sum(retries),0) model_retries,
                count(case when status='completed' then 1 end) completed,
                count(case when status='cancelled' then 1 end) cancelled,
                count(case when status='timed_out' then 1 end) timed_out,
                count(case when status='failed' then 1 end) failed,
                round(avg(status='completed'),4) completion_rate"""
            )
            group = " GROUP BY " + key + " ORDER BY runs DESC LIMIT 100" if key else ""
            return [dict(row) for row in db.execute("SELECT " + cols + " FROM runs" + where + group, params)]

        recent = [
            dict(r)
            for r in db.execute(
                "SELECT id job_id, finished, project, model, status, credits FROM runs"
                + where
                + " ORDER BY finished DESC LIMIT 20",
                params,
            )
        ]
        return {
            "period": period,
            **aggregate()[0],
            "by_model": aggregate("model"),
            "by_project": aggregate("project"),
            "recent": recent,
        }
