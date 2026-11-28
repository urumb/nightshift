"""Deterministic CI log reduction: no model calls.

A CI log can be thousands of lines. Free-tier models get only the part that matters:
failure markers with context and the summary lines, plus the repo paths they mention.
"""
from __future__ import annotations

import re

TS_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z\s?")
MARKERS = re.compile(
    r"(?i)(\bFAIL(ED)?\b|\bERROR\b|Traceback|AssertionError|\bassert\b|Exception|Expected|Received|"
    r"error:|E\s{2,}|exit code [1-9]|\d+ failed|SyntaxError|ImportError|ModuleNotFoundError|TypeError|ValueError|KeyError)"
)
SUMMARY = re.compile(r"(?i)(=+ .*(failed|passed|error).* =+|^Tests?:|\d+ (failed|passed))")
NOISE = re.compile(r"(?i)^(##\[(group|endgroup)\]|\s*$)")

PY_PATH = re.compile(r'File "([^"]+\.py)", line (\d+)|(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.py):(\d+)')
TS_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:test\.|spec\.)?[jt]sx?):(\d+)")
RUNNER_PREFIX = re.compile(r"^(/home/runner/work/[^/]+/[^/]+/|/github/workspace/|/work/|\./)")


def clean(log: str) -> list[str]:
    return [TS_PREFIX.sub("", ln.rstrip()) for ln in log.splitlines()]


def extract_failure(log: str, context: int = 6, max_lines: int = 120) -> str:
    lines = clean(log)
    keep: set[int] = set()
    for i, ln in enumerate(lines):
        if MARKERS.search(ln) or SUMMARY.search(ln):
            keep.update(range(max(0, i - context), min(len(lines), i + context + 1)))
    if not keep:
        tail = [l for l in lines if not NOISE.match(l)][-max_lines:]
        return "\n".join(tail)
    out, prev = [], -2
    for i in sorted(keep):
        if NOISE.match(lines[i]):
            continue
        if i != prev + 1:
            out.append("...")
        out.append(lines[i])
        prev = i
    if len(out) > max_lines:
        out = out[: max_lines // 2] + ["... [middle trimmed] ..."] + out[-max_lines // 2 :]
    return "\n".join(out)


def mentioned_paths(text: str) -> list[str]:
    found: list[str] = []
    for m in PY_PATH.finditer(text):
        found.append(m.group(1) or m.group(3))
    for m in TS_PATH.finditer(text):
        found.append(m.group(1))
    out: list[str] = []
    for p in found:
        p = RUNNER_PREFIX.sub("", p.replace("\\", "/"))
        if p.startswith("/") or "site-packages" in p or p.startswith("<") or "/usr/lib" in p:
            continue
        if p not in out:
            out.append(p)
    return out


IMPORT = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.M)


def imported_modules(source: str, tree: set[str]) -> list[str]:
    """Repo files a Python source imports (only ones that exist in the tree)."""
    out = []
    for m in IMPORT.finditer(source):
        mod = (m.group(1) or m.group(2)).lstrip(".")
        for cand in (mod.replace(".", "/") + ".py", mod.replace(".", "/") + "/__init__.py"):
            if cand in tree and cand not in out:
                out.append(cand)
    return out
