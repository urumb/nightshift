"""Event intake: poll GitHub for new failed CI runs (no webhook setup needed)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from .orchestrator import Event, Orchestrator
from .tools.github import GitHub


def run_to_event(repo: str, run: dict) -> Event:
    prs = run.get("pull_requests") or []
    return Event(
        type="ci_failed",
        repo=repo,
        id=f"run-{run['id']}-{run.get('run_attempt', 1)}",
        source="poller",
        payload={
            "run_id": run["id"],
            "head_sha": run["head_sha"],
            "head_branch": run.get("head_branch"),
            "pr_number": prs[0]["number"] if prs else None,
            "workflow": run.get("name"),
            "url": run.get("html_url"),
        },
    )


class Poller:
    def __init__(self, gh: GitHub, orch: Orchestrator, repos: list[str], interval: int, state_path: Path, branch_prefix: str) -> None:
        self.gh = gh
        self.orch = orch
        self.repos = repos
        self.interval = interval
        self.state_path = state_path
        self.branch_prefix = branch_prefix
        self.started = datetime.now(timezone.utc)
        self.seen: set[str] = set(json.loads(state_path.read_text())) if state_path.exists() else set()

    def _save(self) -> None:
        self.state_path.write_text(json.dumps(sorted(self.seen)))

    def _fresh(self, ts: str) -> bool:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")) >= self.started

    async def _pulls_and_issues(self, repo: str) -> int:
        submitted = 0
        try:
            pulls = await self.gh.list_open(repo, "pulls")
            issues = await self.gh.list_open(repo, "issues")
        except Exception as e:  # noqa: BLE001
            self.orch.audit.write("intake_error", repo=repo, error=f"{type(e).__name__}: {e}")
            return 0
        for pr in pulls:
            ev = Event(type="pr_opened", repo=repo, id=f"pr-{pr['number']}-{pr['head']['sha'][:7]}", source="poller",
                       payload={"number": pr["number"], "title": pr["title"]})
            if ev.id in self.seen:
                continue
            self.seen.add(ev.id)
            if pr["head"]["ref"].startswith(self.branch_prefix):
                continue  # don't review our own fix PRs
            if self._fresh(pr["updated_at"]) and self.orch.submit(ev):
                submitted += 1
        for it in issues:
            ev = Event(type="issue_opened", repo=repo, id=f"issue-{it['number']}", source="poller",
                       payload={"number": it["number"], "title": it["title"], "default_branch": "main"})
            if ev.id in self.seen:
                continue
            self.seen.add(ev.id)
            if it["title"].startswith("Night Shift digest"):
                continue
            if self._fresh(it["created_at"]) and self.orch.submit(ev):
                submitted += 1
        return submitted

    async def tick(self) -> int:
        submitted = 0
        if self.orch.kill.engaged:
            return 0
        for repo in self.repos:
            submitted += await self._pulls_and_issues(repo)
            try:
                runs = await self.gh.list_failed_runs(repo)
            except Exception as e:  # noqa: BLE001
                self.orch.audit.write("intake_error", repo=repo, error=f"{type(e).__name__}: {e}")
                continue
            for run in runs:
                ev = run_to_event(repo, run)
                if ev.id in self.seen:
                    continue
                created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
                self.seen.add(ev.id)
                if created < self.started:
                    continue  # don't wake up and re-fix history
                if (run.get("head_branch") or "").startswith(self.branch_prefix):
                    self.orch.audit.write("event_skipped", event_id=ev.id, reason="failure on a Night Shift branch; no self-loops")
                    continue
                if self.orch.submit(ev):
                    submitted += 1
        self._save()
        return submitted

    async def loop(self) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(self.interval)
