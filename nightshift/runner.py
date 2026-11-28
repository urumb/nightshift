"""Assemble the full agent: tools, workers, intake, kill-file watcher."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from .app import App, build_app
from .intake import Poller
from .orchestrator import Event
from .tools.github import GitHub
from .tools.sandbox import Sandbox, SandboxConfig
from .tools.keenable import Keenable
from .workers.ci_doctor import CIDoctor
from .workers.digest import Digest, summarise
from .workers.reviewer import Reviewer
from .workers.triage import Triage


class Agent:
    def __init__(self, root: Path | None = None, sandbox_backend: str | None = None) -> None:
        self.app: App = build_app(root)
        cfg = self.app.cfg
        token = cfg.secret("GITHUB_TOKEN")
        if not token:
            raise SystemExit("GITHUB_TOKEN is missing in .env (fine-grained, scoped to the sandbox repo).")
        self.gh = GitHub(token)
        self.sandbox = Sandbox(SandboxConfig(backend=sandbox_backend or "docker"), self.gh.tarball)
        orch = self.app.orch
        for name, fn in self.gh.tools().items():
            orch.register_tool(name, fn)
        orch.register_tool("run_sandbox", self.sandbox.run)
        self.keenable = None
        if cfg.secret("KEENABLE_API_KEY"):
            self.keenable = Keenable(cfg.secret("KEENABLE_API_KEY"))
            orch.register_tool("web_search", self.keenable.web_search)
        orch.route("ci_failed", CIDoctor)
        orch.route("pr_opened", Reviewer)
        orch.route("issue_opened", Triage)
        orch.route("digest", Digest)
        self.poller = Poller(self.gh, orch, cfg.policy.allowed_repos, cfg.poll_seconds, cfg.data_dir / "seen_events.json", cfg.policy.branch_prefix)

    async def start_background(self) -> list[asyncio.Task]:
        orch = self.app.orch
        self.app.audit.write("agent_start", repos=self.app.cfg.policy.allowed_repos, providers=self.app.router.stats()["providers"],
                             sandbox=self.sandbox.cfg.backend, workers=sorted(orch.routes), web_search=self.keenable is not None)
        return [
            asyncio.create_task(orch.watch_kill_file(), name="kill-watch"),
            asyncio.create_task(self.poller.loop(), name="poller"),
            asyncio.create_task(self.digest_loop(self.app.cfg.digest_hour), name="digest"),
        ]

    def digest_event(self) -> Event:
        state = self.app.cfg.data_dir / "last_digest.json"
        since = json.loads(state.read_text())["ts"] if state.exists() else time.time() - 86400
        summary = summarise(self.app.audit.tail(20000), since)
        state.write_text(json.dumps({"ts": time.time()}))
        return Event(type="digest", repo=self.app.cfg.policy.allowed_repos[0], source="schedule", payload={"summary": summary})

    async def digest_loop(self, hour: int = 8) -> None:
        state = self.app.cfg.data_dir / "last_digest.json"
        while True:
            last = json.loads(state.read_text())["ts"] if state.exists() else 0
            now = time.localtime()
            if now.tm_hour >= hour and time.strftime("%Y-%m-%d", time.localtime(last)) != time.strftime("%Y-%m-%d", now):
                self.app.orch.submit(self.digest_event())
            await asyncio.sleep(300)

    async def trigger_run(self, repo: str, run_id: int) -> None:
        """Process one specific failed run now (manual / demo trigger)."""
        r = await self.gh._get(f"/repos/{repo}/actions/runs/{run_id}")
        from .intake import run_to_event

        ev = run_to_event(repo, r)
        ev.id = f"{ev.id}-manual"
        ev.source = "manual"
        job = self.app.orch.submit(ev)
        if job:
            await self.app.orch.drain()
            print(f"{job.id}: {job.state.value}: {job.result}")

    async def close(self) -> None:
        if self.keenable:
            await self.keenable.aclose()
        await self.gh.aclose()
        await self.app.router.aclose()


async def run_forever(sandbox_backend: str | None = None) -> None:
    import uvicorn

    from .dashboard import create_dashboard

    agent = Agent(sandbox_backend=sandbox_backend)
    tasks = await agent.start_background()
    cfg = agent.app.cfg
    server = uvicorn.Server(uvicorn.Config(create_dashboard(agent.app), host=cfg.dashboard_host, port=cfg.dashboard_port, log_level="warning"))
    tasks.append(asyncio.create_task(server.serve(), name="dashboard"))
    print(f"Night Shift is on duty. Dashboard: http://{cfg.dashboard_host}:{cfg.dashboard_port}")
    print("Kill switch: KILL button, `nightshift kill`, or create a KILL file. Ctrl+C to exit.")
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await agent.close()
