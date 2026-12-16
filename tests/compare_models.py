"""Optional synthetic model comparison. No repository contents are sent to the CLI."""

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from qoder_worker.cli_backend import RunOptions, execute_qoder_sync

MODELS = ["Qwen4-Max", "DeepSeek-V4-Pro", "GLM-5.4", "Kimi-K3.1-Pro", "Auto", "Fast"]
TASK = """Solve two small tasks without tools or files. Reply only with one JSON object
with keys sql (a SQLite query string) and bugs (sorted array of integer line numbers).
1. Table events(team TEXT, player TEXT, tick INTEGER, points INTEGER) with no nulls.
Sum points per team and player for ticks in [10,20). For each team return all players
in the two highest DISTINCT totals including ties, even for nonpositive totals.
Return team, player, total sorted by team ascending, total descending, player ascending.
Use a single SELECT or WITH statement.
2. Review this function. Input is a nonempty list of valid integer half-open intervals,
possibly unsorted. Return their sorted union, merging touching intervals. Report all
lines that need correction in place (no insertions or removals).
1 def union(spans):
2     xs = sorted(spans)
3     out = [list(xs[0])]
4     for a,b in xs[1:]:
5         if a < out[-1][1]:
6             out[-1][1] = b
7         else:
8             out.append([a,b])
9     return out
"""
CASES = [
    [],
    [("a", "x", 10, 0), ("a", "y", 19, -2), ("a", "z", 20, 4), ("other", "t", 9, 6)],
    [("a", "x", 11, 1), ("a", "x", 11, 1), ("a", "x", 19, 3), ("a", "z", 18, 4), ("a", "w", 10, 1)],
    [("a", k, 10, n) for k, n in zip("edcba", [5, 5, 4, 4, 2], strict=True)],
    [("b", "x", 10, -1), ("a", "x", 10, -3), ("a", "q", 14, -5), ("a", "x", 14, -5), ("b", "z", 20, 100)],
    [("a", "m", 15, 1), ("a", "n", 10, 3), ("b", "m", 11, 0), ("a", "o", 14, 2), ("b", "p", 14, 0)],
]


def check_query(query, rows):
    totals = {}
    for team, player, tick, score in rows:
        if 10 <= tick < 20:
            group = totals.setdefault(team, {})
            group[player] = group.get(player, 0) + score
    expected = []
    for team, group in sorted(totals.items()):
        top = sorted(set(group.values()), reverse=True)[:2]
        expected.extend(
            (team, p, n) for p, n in sorted(group.items(), key=lambda t: (-t[1], t[0])) if n in top
        )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE events(team TEXT, player TEXT, tick INTEGER, points INTEGER)")
        db.executemany("INSERT INTO events VALUES (?,?,?,?)", rows)
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 100000)
        db.set_progress_handler(lambda: 1, 200000)
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

        def authorize(action, _first, second, _database, _source):
            if action not in allowed or (action == sqlite3.SQLITE_FUNCTION and second == "load_extension"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorize)
        return db.execute(query).fetchmany(20) == expected


def run(model, effort):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "fixture"
        path.mkdir()
        os.environ["QODER_WORKER_HOME"] = str(Path(td) / "state")
        response = execute_qoder_sync(
            RunOptions(
                TASK,
                str(path),
                read_only=True,
                model=model,
                model_fallback=False,
                reasoning_effort=effort,
                timeout_sec=120,
                no_session_persistence=True,
            )
        )
    result = {k: response.get(k) for k in ("status", "model", "duration_sec", "credits", "model_retries")}
    result.update(requested=model, effort=effort, sql_passed=0, review=False)
    try:
        if not response["ok"]:
            result["error"] = str(
                response.get("error") or response.get("stderr") or response.get("response")
            )[:300]
        else:
            raw = response["response"].strip()
            answer, end = json.JSONDecoder().raw_decode(raw, raw.index("{"))
            result["exact_json"] = raw.startswith("{") and not raw[end:].strip()
            result["review"] = answer.get("bugs") == [5, 6]
            result["sql_passed"] = sum(check_query(answer["sql"], rows) for rows in CASES)
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        result["error"] = str(exc)[:180]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true", help="Uses real Qoder Credits")
    parser.add_argument("--models", nargs="+", choices=MODELS, default=MODELS)
    parser.add_argument("--effort")
    args = parser.parse_args()
    for name in args.models:
        print(json.dumps(run(name, args.effort)), flush=True)
