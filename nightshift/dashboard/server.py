"""Live dashboard: timeline, jobs, approvals, injection flags, budgets and the KILL button.

Bound to 127.0.0.1. Every state-changing request must carry the header
`X-NightShift: 1`; browsers cannot add custom headers cross-origin without a CORS
preflight (which this server never allows), so other websites cannot press KILL,
resume, or approve anything.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from ..app import App

INDEX = Path(__file__).with_name("index.html")


def create_dashboard(app: App) -> FastAPI:
    api = FastAPI(title="Night Shift", docs_url=None, redoc_url=None, openapi_url=None)
    orch = app.orch
    clients: set[asyncio.Queue] = set()

    def broadcast(record: dict) -> None:
        for q in list(clients):
            try:
                q.put_nowait(record)
            except asyncio.QueueFull:
                pass

    app.audit.subscribe(broadcast)

    def guard(request: Request) -> None:
        if request.headers.get("x-nightshift") != "1":
            raise HTTPException(status_code=403, detail="missing X-NightShift header")

    @api.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return INDEX.read_text(encoding="utf-8")

    @api.get("/api/state")
    async def state() -> dict[str, Any]:
        orch.kill.poll_file()
        jobs = sorted(orch.jobs.values(), key=lambda j: j.started_at or j.event.received_at, reverse=True)
        return {
            "stats": orch.stats(),
            "jobs": [j.view() for j in jobs[:50]],
            "approvals": [a.view() for a in orch.approvals.values()],
            "audit": app.audit.tail(1500),
            "config": {
                "repos": app.cfg.policy.allowed_repos,
                "max_llm_calls_per_job": app.cfg.budget.max_llm_calls_per_job,
                "max_steps_per_job": app.cfg.budget.max_steps_per_job,
            },
        }

    @api.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        clients.add(q)

        async def gen():
            try:
                yield "retry: 2000\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        rec = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {json.dumps(rec, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                clients.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @api.post("/api/kill")
    async def kill(request: Request) -> dict:
        guard(request)
        orch.kill.engage("KILL button on dashboard", "dashboard")
        return {"killed": True}

    @api.post("/api/resume")
    async def resume(request: Request) -> dict:
        guard(request)
        orch.kill.release()
        app.audit.write("resume", source="dashboard")
        return {"killed": False}

    @api.post("/api/approvals/{approval_id}/{decision}")
    async def resolve(approval_id: str, decision: str, request: Request) -> dict:
        guard(request)
        if decision not in ("approve", "reject"):
            raise HTTPException(status_code=400)
        if not orch.resolve_approval(approval_id, decision == "approve", by="dashboard"):
            raise HTTPException(status_code=404, detail="no such pending approval")
        return {"ok": True}

    return api
