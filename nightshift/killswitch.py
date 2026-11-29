"""Kill switch: one action stops everything.

Three equivalent triggers: the dashboard button, `nightshift kill`, or a file named
KILL in the project root (works even if the web UI is down). While engaged, no new
jobs start, every running job is cancelled mid-call, and pending approvals are
rejected. Nothing restarts until `nightshift resume` removes the KILL file.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable


class KillSwitch:
    def __init__(self, kill_file: Path) -> None:
        self.kill_file = kill_file
        self.engaged = False
        self.reason = ""
        self.since: float | None = None
        self._listeners: list[Callable[[str, str], None]] = []
        self._release_listeners: list[Callable[[str], None]] = []

    def on_engage(self, fn: Callable[[str, str], None]) -> None:
        self._listeners.append(fn)

    def engage(self, reason: str, source: str) -> None:
        if not self.kill_file.exists():
            self.kill_file.write_text(f"{time.time()} {source}: {reason}\n", encoding="utf-8")
        if self.engaged:
            return
        self.engaged = True
        self.reason = reason
        self.since = time.time()
        for fn in list(self._listeners):
            fn(reason, source)

    def release(self) -> None:
        if self.kill_file.exists():
            self.kill_file.unlink()
        self.engaged = False
        self.reason = ""
        self.since = None

    def poll_file(self) -> None:
        """Engage if a KILL file appeared (e.g. from another terminal); release if it was removed."""
        if self.kill_file.exists() and not self.engaged:
            note = self.kill_file.read_text(encoding="utf-8", errors="replace").strip()[:200]
            # file format: "<unix ts> <source>: <reason>" (engage) or "cli: <reason>" (CLI)
            m = re.match(r"^(?:\d+(?:\.\d+)?\s+)?([\w-]+):\s*(.*)$", note, re.S)
            source, reason = (m.group(1), m.group(2).strip()) if m else ("kill_file", note)
            self.engage(reason or "KILL file present", source)
        elif self.engaged and not self.kill_file.exists():
            self.engaged = False
            self.reason = ""
            self.since = None
            for fn in list(self._release_listeners):
                fn("kill_file_removed")

    def on_release(self, fn: Callable[[str], None]) -> None:
        self._release_listeners.append(fn)
