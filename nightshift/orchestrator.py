"""Orchestrator: receives events, runs one worker job per event, and is the ONLY
path from a worker to a tool. Every tool call goes policy -> (approval) -> tool,
and every step is audited. The kill switch cancels everything from here.
"""
from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Protocol

from .audit import AuditLog
from .killswitch import KillSwitch
from .policy import Action, Decision, JobBudget, Policy, Verdict
from . import untrusted


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    DONE = "done"
    FAILED = "failed"
    KILLED = "killed"
    BUDGET_EXCEEDED = "budget_exceeded"


@dataclass
class Event:
    type: str  # ci_failed | pr_opened | issue_opened | digest | test
    repo: str
    payload: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    source: str = "manual"
    received_at: float = field(default_factory=time.time)


class PolicyDenied(Exception):
    def __init__(self, action: Action, decision: Decision) -> None:
        super().__init__(f"{action.tool}: {decision.reason}")
        self.action = action
        self.decision = decision


class BudgetExceeded(Exception):
    pass


@dataclass
class Job:
    id: str
    event: Event
    worker: str
    state: JobState = JobState.QUEUED
    budget: JobBudget = field(default_factory=JobBudget)
    tainted: bool = False
    injection_kinds: set[str] = field(default_factory=set)
    result: str = ""
    started_at: float | None = None
    ended_at: float | None = None
    task: asyncio.Task | None = None

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "event_id": self.event.id,
            "event_type": self.event.type,
            "repo": self.event.repo,
            "worker": self.worker,
            "state": self.state.value,
            "steps": self.budget.steps,
            "llm_calls": self.budget.llm_calls,
            "tainted": self.tainted,
            "injection_kinds": sorted(self.injection_kinds),
            "result": self.result,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


@dataclass
class Approval:
    id: str
    job_id: str
    action: Action
    reason: str
    future: asyncio.Future
    created_at: float = field(default_factory=time.time)

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "job_id": self.job_id, "action": self.action.summary(), "reason": self.reason, "created_at": self.created_at}


ToolFn = Callable[[Action], Awaitable[Any]]


class Worker(Protocol):
    name: str

    async def run(self, ctx: "JobContext") -> str: ...


class JobContext:
    """What a worker is allowed to touch. Workers get this and nothing else."""

    def __init__(self, orch: "Orchestrator", job: Job) -> None:
        self._orch = orch
        self.job = job
        self.event = job.event
        self.repo = job.event.repo

    def log(self, step: str, **fields: Any) -> None:
        self._orch.audit.write("step", job_id=self.job.id, worker=self.job.worker, step=step, **fields)

    def untrusted(self, source: str, text: str) -> str:
        """Scan + wrap outside text. Marks the job tainted on any injection finding."""
        res = untrusted.scan(text)
        if res.tainted:
            self.job.tainted = True
            self.job.injection_kinds.update(res.kinds())
            self._orch.audit.write(
                "injection_flag",
                job_id=self.job.id,
                worker=self.job.worker,
                source=source,
                kinds=res.kinds(),
                excerpts=[f.excerpt for f in res.findings][:5],
            )
        return untrusted.wrap(source, text)

    async def screen(self, source: str, text: str) -> str:
        """untrusted() plus the model-based prompt-injection classifier (if available)."""
        wrapped = self.untrusted(source, text)
        guard = getattr(self._orch.router, "guard_score", None)
        if guard is not None and text.strip():
            try:
                score = await guard(text)
            except Exception as e:  # noqa: BLE001 - the classifier is a bonus layer, never a blocker
                self.log("guard_unavailable", source=source, error=type(e).__name__)
                score = None
            if score is not None:
                self.log("guard_score", source=source, score=round(score, 4))
                if score >= 0.8 and "prompt_guard" not in self.job.injection_kinds:
                    self.job.tainted = True
                    self.job.injection_kinds.add("prompt_guard")
                    self._orch.audit.write("injection_flag", job_id=self.job.id, worker=self.job.worker, source=source,
                                           kinds=["prompt_guard"], excerpts=[f"classifier score {score:.3f}"])
        return wrapped

    def has_tool(self, name: str) -> bool:
        return name in self._orch.tools

    def allowed_labels(self) -> list[str]:
        return list(self._orch.policy.cfg.allowed_labels)

    async def act(self, tool: str, **params: Any) -> Any:
        return await self._orch.execute(self.job, Action(worker=self.job.worker, tool=tool, repo=self.repo, params=params))

    async def llm(self, tier: str, system: str, prompt: str, *, purpose: str = "") -> dict:
        return await self._orch.llm_call(self.job, tier, system, prompt, purpose=purpose)


class Orchestrator:
    def __init__(
        self,
        *,
        policy: Policy,
        audit: AuditLog,
        kill: KillSwitch,
        router: Any = None,
        max_concurrency: int = 3,
        max_job_seconds: int = 600,
        approval_timeout: float = 1800,
    ) -> None:
        self.policy = policy
        self.audit = audit
        self.kill = kill
        self.router = router
        self.max_job_seconds = max_job_seconds
        self.approval_timeout = approval_timeout
        self.jobs: dict[str, Job] = {}
        self.approvals: dict[str, Approval] = {}
        self.tools: dict[str, ToolFn] = {}
        self.routes: dict[str, Callable[[], Worker]] = {}
        self._seen_events: set[str] = set()
        self._sem = asyncio.Semaphore(max_concurrency)
        self._job_counter = itertools.count(1)
        self.kill.on_engage(self._on_kill)
        self.kill.on_release(lambda source: self.audit.write("resume", source=source))

    # ---- wiring ------------------------------------------------------------
    def register_tool(self, name: str, fn: ToolFn) -> None:
        self.tools[name] = fn

    def route(self, event_type: str, factory: Callable[[], Worker]) -> None:
        self.routes[event_type] = factory

    # ---- intake ------------------------------------------------------------
    def submit(self, event: Event) -> Job | None:
        self.kill.poll_file()
        if self.kill.engaged:
            self.audit.write("event_rejected", event_id=event.id, event_type=event.type, reason="kill switch engaged")
            return None
        if event.id in self._seen_events:
            self.audit.write("event_duplicate", event_id=event.id, event_type=event.type)
            return None
        factory = self.routes.get(event.type)
        if factory is None:
            self.audit.write("event_unrouted", event_id=event.id, event_type=event.type)
            return None
        self._seen_events.add(event.id)
        worker = factory()
        # unique across restarts, short enough to read aloud in a demo
        job = Job(id=f"J{next(self._job_counter):03d}-{uuid.uuid4().hex[:5]}", event=event, worker=worker.name)
        self.jobs[job.id] = job
        self.audit.write("event", event_id=event.id, event_type=event.type, repo=event.repo, source=event.source, job_id=job.id, worker=worker.name)
        job.task = asyncio.create_task(self._run(job, worker), name=job.id)
        return job

    async def _run(self, job: Job, worker: Worker) -> None:
        async with self._sem:
            if self.kill.engaged:
                self._finish(job, JobState.KILLED, "kill switch engaged before start")
                return
            job.state = JobState.RUNNING
            job.started_at = time.time()
            self.audit.write("job_start", job_id=job.id, worker=job.worker)
            try:
                # approval waits are bounded separately, so a human's lunch break doesn't count as work time
                result = await asyncio.wait_for(worker.run(JobContext(self, job)), timeout=self.max_job_seconds + self.approval_timeout)
                self._finish(job, JobState.DONE, result or "done")
            except asyncio.CancelledError:
                self._finish(job, JobState.KILLED, self.kill.reason or "cancelled")
            except asyncio.TimeoutError:
                self._finish(job, JobState.BUDGET_EXCEEDED, f"job exceeded {self.max_job_seconds}s")
            except BudgetExceeded as e:
                self._finish(job, JobState.BUDGET_EXCEEDED, str(e))
            except PolicyDenied as e:
                self._finish(job, JobState.FAILED, f"stopped by policy: {e}")
            except Exception as e:  # noqa: BLE001 - a worker bug must not take the agent down
                self._finish(job, JobState.FAILED, f"{type(e).__name__}: {e}")

    def _finish(self, job: Job, state: JobState, result: str) -> None:
        job.state = state
        job.result = result
        job.ended_at = time.time()
        self.audit.write("job_end", job_id=job.id, worker=job.worker, state=state.value, result=result, steps=job.budget.steps, llm_calls=job.budget.llm_calls, tainted=job.tainted)

    # ---- the only path to a tool --------------------------------------------
    async def execute(self, job: Job, action: Action) -> Any:
        if self.kill.engaged:
            raise asyncio.CancelledError()
        step = self.policy.check_step(job.budget)
        if not step.allowed:
            self.audit.write("policy", job_id=job.id, worker=job.worker, action=action.summary(), verdict=step.verdict.value, reason=step.reason)
            raise BudgetExceeded(step.reason)
        job.budget.steps += 1

        decision = self.policy.check(action, tainted=job.tainted)
        self.audit.write("policy", job_id=job.id, worker=job.worker, action=action.summary(), verdict=decision.verdict.value, reason=decision.reason)

        if decision.verdict is Verdict.DENY:
            raise PolicyDenied(action, decision)
        if decision.verdict is Verdict.NEEDS_APPROVAL:
            approved = await self._await_approval(job, action, decision.reason)
            if not approved:
                raise PolicyDenied(action, Decision(Verdict.DENY, "rejected by human"))

        fn = self.tools.get(action.tool)
        if fn is None:
            self.audit.write("tool_missing", job_id=job.id, tool=action.tool)
            raise PolicyDenied(action, Decision(Verdict.DENY, f"tool '{action.tool}' is not installed"))

        t0 = time.time()
        try:
            result = await fn(action)
        except asyncio.CancelledError:
            self.audit.write("tool_cancelled", job_id=job.id, tool=action.tool)
            raise
        except Exception as e:  # noqa: BLE001
            self.audit.write("tool_error", job_id=job.id, tool=action.tool, error=f"{type(e).__name__}: {e}", ms=int((time.time() - t0) * 1000))
            raise
        if action.tool == "open_pr":
            self.policy.prs_today += 1
        self.audit.write("tool_result", job_id=job.id, worker=job.worker, tool=action.tool, ms=int((time.time() - t0) * 1000), result=_summarise(result))
        return result

    async def llm_call(self, job: Job, tier: str, system: str, prompt: str, *, purpose: str = "") -> dict:
        if self.kill.engaged:
            raise asyncio.CancelledError()
        d = self.policy.check_llm_call(job.budget)
        if not d.allowed:
            self.audit.write("policy", job_id=job.id, worker=job.worker, action={"tool": "llm", "tier": tier}, verdict=d.verdict.value, reason=d.reason)
            raise BudgetExceeded(d.reason)
        if self.router is None:
            raise RuntimeError("no LLM router configured")
        job.budget.llm_calls += 1
        self.policy.llm_calls_today += 1
        system = untrusted.SYSTEM_GUARD + "\n\n" + system
        resp = await self.router.complete(tier=tier, system=system, prompt=prompt)
        self.audit.write(
            "llm",
            job_id=job.id,
            worker=job.worker,
            purpose=purpose,
            tier=tier,
            provider=resp.get("provider"),
            model=resp.get("model"),
            cached=resp.get("cached", False),
            tokens=resp.get("tokens"),
            fallbacks=resp.get("fallbacks", []),
            output=resp.get("text", "")[:1500],
        )
        notes = (resp.get("json") or {}).get("injection_notes") if isinstance(resp.get("json"), dict) else None
        if notes:
            job.tainted = True
            job.injection_kinds.add("model_reported")
            self.audit.write("injection_flag", job_id=job.id, worker=job.worker, source="model", kinds=["model_reported"], excerpts=[str(notes)[:500]])
        return resp

    # ---- approvals ------------------------------------------------------------
    async def _await_approval(self, job: Job, action: Action, reason: str) -> bool:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        ap = Approval(id=uuid.uuid4().hex[:8], job_id=job.id, action=action, reason=reason, future=fut)
        self.approvals[ap.id] = ap
        prev = job.state
        job.state = JobState.AWAITING_APPROVAL
        self.audit.write("approval_requested", job_id=job.id, approval_id=ap.id, action=action.summary(), reason=reason)
        try:
            return await asyncio.wait_for(fut, timeout=self.approval_timeout)
        except asyncio.TimeoutError:
            self.audit.write("approval_resolved", job_id=job.id, approval_id=ap.id, approved=False, by="timeout")
            return False
        finally:
            self.approvals.pop(ap.id, None)
            if job.state is JobState.AWAITING_APPROVAL:
                job.state = prev

    def resolve_approval(self, approval_id: str, approved: bool, by: str = "dashboard") -> bool:
        ap = self.approvals.get(approval_id)
        if ap is None or ap.future.done():
            return False
        self.audit.write("approval_resolved", job_id=ap.job_id, approval_id=ap.id, approved=approved, by=by)
        ap.future.set_result(approved)
        return True

    # ---- kill -----------------------------------------------------------------
    def _on_kill(self, reason: str, source: str) -> None:
        cancelled = []
        for ap in list(self.approvals.values()):
            if not ap.future.done():
                ap.future.set_result(False)
        for job in self.jobs.values():
            if job.task and not job.task.done():
                job.task.cancel()
                cancelled.append(job.id)
        self.audit.write("kill", reason=reason, source=source, cancelled_jobs=cancelled, rejected_approvals=len(self.approvals))

    async def watch_kill_file(self, interval: float = 0.5) -> None:
        while True:
            self.kill.poll_file()
            await asyncio.sleep(interval)

    async def drain(self) -> None:
        tasks = [j.task for j in self.jobs.values() if j.task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def stats(self) -> dict[str, Any]:
        by_state: dict[str, int] = {}
        for j in self.jobs.values():
            by_state[j.state.value] = by_state.get(j.state.value, 0) + 1
        return {
            "killed": self.kill.engaged,
            "kill_reason": self.kill.reason,
            "jobs": by_state,
            "pending_approvals": len(self.approvals),
            "llm_calls_today": self.policy.llm_calls_today,
            "llm_budget_day": self.policy.budget.max_llm_calls_per_day,
            "prs_today": self.policy.prs_today,
            "router": self.router.stats() if self.router and hasattr(self.router, "stats") else {},
        }


def _summarise(result: Any) -> Any:
    if isinstance(result, (str, int, float, bool)) or result is None:
        return result
    if isinstance(result, dict):
        return {k: (v if isinstance(v, (int, float, bool)) or v is None else str(v)[:300]) for k, v in list(result.items())[:20]}
    return str(result)[:500]
