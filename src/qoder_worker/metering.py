"""Recover only observed billable requests. A CLI final total always takes precedence."""

import hashlib
import json
import math
import re
from datetime import datetime
from pathlib import Path
from uuid import UUID


def valid_amount(value):
    return type(value) in (int, float) and 0 <= value < 1e100 and math.isfinite(value)


class Meter:
    def __init__(self):
        self.requests = {}

    def observe(self, event):
        message = event.get("message")
        if event.get("type") != "assistant" or not isinstance(message, dict):
            return
        usage = message.get("usage")
        if not isinstance(usage, dict) or usage.get("billable") is not True:
            return
        rid, cost = usage.get("request_id"), usage.get("credits")
        if not isinstance(rid, str) or not rid.strip() or len(rid) > 512 or not valid_amount(cost):
            return
        key = hashlib.sha256(rid.encode("utf8", errors="replace")).hexdigest()
        if self.requests.setdefault(key, cost) != cost:
            self.requests[key] = None  # conflicting records are ambiguous

    def recover_session(self, cwd, sid, started, ended):
        if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
            return
        try:
            if str(UUID(sid)) != sid.lower():
                return
            project = re.sub(r"[^a-zA-Z0-9-]", "-", cwd)
            for folder in (".qoder-cn", ".qoder"):
                root = Path.home() / folder / "projects"
                path = root / project / (sid + ".jsonl")
                if not path.is_file() or path.resolve() != root.resolve() / project / path.name:
                    continue
                with path.open("rb") as stream:
                    # Bound IO and memory even for a long resumed session.
                    stream.seek(max(0, path.stat().st_size - 32 * 1024 * 1024))
                    if stream.tell():
                        stream.readline(2_000_000)
                    for _ in range(100_000):
                        line = stream.readline(2_000_000)
                        if not line:
                            break
                        try:
                            item = json.loads(line)
                            if (
                                not isinstance(item, dict)
                                or item.get("sessionId") != sid
                                or item.get("cwd") != cwd
                            ):
                                continue
                            stamp = datetime.fromisoformat(item["timestamp"])
                            if stamp.tzinfo and started <= stamp.timestamp() <= ended:
                                self.observe(item)
                        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                            continue
        except (OSError, ValueError, RuntimeError, OverflowError):
            return  # incomplete local records cannot invalidate a job

    def apply(self, result):
        if valid_amount(result.get("credits")):
            result["credit_source"] = "cli_final"
        else:
            recovered = [v for v in self.requests.values() if v is not None]
            if recovered:
                result.update(
                    credit_source="partial_recovered",
                    credits=round(math.fsum(recovered), 4),
                    recovered_requests=len(recovered),
                )
            else:
                result.pop("credits", None)
                result["credit_source"] = "unknown"
