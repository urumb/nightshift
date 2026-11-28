"""Append-only audit trail. Every event, model call, policy decision and tool result lands here.

The README must never claim more than this file shows.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

# Generic shapes of credentials. Matched values are replaced before anything is written.
SECRET_PATTERNS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # KEY=value / TOKEN: value style assignments
    re.compile(
        r"(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|SIGNING_KEY|PRIVATE_KEY)[A-Z0-9_]*)\s*[=:]\s*([^\s'\"]{4,})"
    ),
]

MAX_FIELD = 2000


class Redactor:
    def __init__(self, secret_values: list[str] | None = None) -> None:
        self.secret_values = sorted({s for s in (secret_values or []) if s}, key=len, reverse=True)

    def text(self, value: str) -> str:
        for s in self.secret_values:
            value = value.replace(s, "[REDACTED]")
        for pat in SECRET_PATTERNS:
            if pat.groups >= 2:
                value = pat.sub(lambda m: f"{m.group(1)}=[REDACTED]", value)
            else:
                value = pat.sub("[REDACTED]", value)
        return value

    def contains_secret(self, value: str) -> bool:
        return self.text(value) != value

    def obj(self, value: Any) -> Any:
        if isinstance(value, str):
            v = self.text(value)
            return v if len(v) <= MAX_FIELD else v[:MAX_FIELD] + f"... [truncated {len(v) - MAX_FIELD} chars]"
        if isinstance(value, dict):
            return {k: self.obj(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.obj(v) for v in value]
        return value


class AuditLog:
    def __init__(self, path: Path, redactor: Redactor | None = None) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor or Redactor()
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[dict], None]] = []

    def subscribe(self, fn: Callable[[dict], None]) -> None:
        self._subscribers.append(fn)

    def write(self, kind: str, **fields: Any) -> dict:
        record = {"ts": round(time.time(), 3), "kind": kind, **fields}
        record = self.redactor.obj(record)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        for fn in list(self._subscribers):
            try:
                fn(record)
            except Exception:  # a broken listener must never stop auditing
                pass
        return record

    def tail(self, n: int = 200) -> list[dict]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()[-n:]
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out
