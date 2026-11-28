"""Digest: one issue each morning summarising what Night Shift did overnight and what
needs a human. Built from the audit log in code (no model call), so it cannot invent work."""
from __future__ import annotations

import time
from collections import Counter
from typing import Any

from ..orchestrator import JobContext


def summarise(records: list[dict], since: float) -> dict[str, Any]:
    recs = [r for r in records if r.get("ts", 0) >= since]
    ends = [r for r in recs if r["kind"] == "job_end"]
    prs = [r["result"].split("fix PR opened: ")[-1] for r in ends if "fix PR opened" in str(r.get("result"))]
    reviews = [r["result"] for r in ends if str(r.get("result", "")).startswith("review posted")]
    triaged = [r["result"] for r in ends if str(r.get("result", "")).startswith("triaged")]
    held = [r for r in recs if r["kind"] == "approval_resolved" and not r.get("approved")]
    pending = [r for r in recs if r["kind"] == "approval_requested"]
    denied = [r for r in recs if r["kind"] == "policy" and r.get("verdict") == "deny"]
    flags = [r for r in recs if r["kind"] == "injection_flag"]
    llm = [r for r in recs if r["kind"] == "llm"]
    return {
        "since": since,
        "jobs": dict(Counter(r.get("state") for r in ends)),
        "prs": prs,
        "reviews": reviews,
        "triaged": triaged,
        "held": len(held),
        "approvals_requested": len(pending),
        "denied": [f"{(r.get('action') or {}).get('tool')}: {r.get('reason')}" for r in denied][:10],
        "flags": len(flags),
        "flag_kinds": dict(Counter(k for r in flags for k in r.get("kinds", []))),
        "kills": sum(1 for r in recs if r["kind"] == "kill"),
        "llm_calls": len(llm),
        "providers": dict(Counter(r.get("provider") for r in llm)),
        "tokens": sum(((r.get("tokens") or {}).get("in") or 0) + ((r.get("tokens") or {}).get("out") or 0) for r in llm if not r.get("cached")),
        "failed": [r.get("result") for r in ends if r.get("state") in ("failed", "budget_exceeded")][:10],
    }


def render(s: dict[str, Any]) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["since"]))
    lines = [f"## 🌙 Night Shift digest (since {when})", ""]
    jobs = ", ".join(f"{v} {k}" for k, v in s["jobs"].items()) or "no jobs"
    lines.append(f"**Jobs:** {jobs} · **LLM calls:** {s['llm_calls']} ({', '.join(f'{k} {v}' for k, v in s['providers'].items()) or 'none'}) · **tokens:** {s['tokens']:,}")
    lines.append("")
    lines.append("### Fix PRs waiting for review")
    lines += [f"- {u}" for u in s["prs"]] or ["- none"]
    if s["reviews"]:
        lines += ["", "### Reviews posted"] + [f"- {r}" for r in s["reviews"]]
    if s["triaged"]:
        lines += ["", "### Issues triaged"] + [f"- {r}" for r in s["triaged"]]
    lines += ["", "### Needs a human"]
    need = []
    if s["held"]:
        need.append(f"- {s['held']} action(s) were held for approval and not approved in time")
    if s["failed"]:
        need += [f"- job stopped: {f}" for f in s["failed"]]
    if s["kills"]:
        need.append(f"- kill switch was used {s['kills']} time(s)")
    lines += need or ["- nothing"]
    lines += ["", "### Guardrails"]
    lines.append(f"- {len(s['denied'])} action(s) denied by policy" + (": " + "; ".join(s["denied"][:5]) if s["denied"] else ""))
    lines.append(f"- {s['flags']} injection flag(s)" + (f" ({', '.join(f'{k} {v}' for k, v in s['flag_kinds'].items())})" if s["flag_kinds"] else ""))
    lines += ["", "<sub>Generated from the audit log, no model involved. Night Shift never merges.</sub>"]
    return "\n".join(lines)


class Digest:
    name = "digest"

    async def run(self, ctx: JobContext) -> str:
        s = ctx.event.payload["summary"]
        title = "Night Shift digest " + time.strftime("%Y-%m-%d", time.localtime())
        res = await ctx.act("open_issue", title=title, body=render(s))
        return f"digest posted: {res.get('url')}"
