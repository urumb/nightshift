"""Wires config, audit, policy, kill switch, router and orchestrator together."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .audit import AuditLog, Redactor
from .config import Config, load_config
from .killswitch import KillSwitch
from .llm import Router
from .orchestrator import Orchestrator
from .policy import Policy


@dataclass
class App:
    cfg: Config
    audit: AuditLog
    policy: Policy
    kill: KillSwitch
    router: Router
    orch: Orchestrator


def build_app(root: Path | None = None) -> App:
    cfg = load_config(root)
    redactor = Redactor(cfg.secret_values())
    audit = AuditLog(cfg.data_dir / "audit.jsonl", redactor)
    policy = Policy(cfg.policy, cfg.budget, redactor)
    kill = KillSwitch(cfg.kill_file)
    router = Router(cfg.llm, cfg.secrets, cfg.data_dir / "llm_cache.jsonl")
    orch = Orchestrator(policy=policy, audit=audit, kill=kill, router=router, max_job_seconds=cfg.budget.max_job_seconds)
    return App(cfg=cfg, audit=audit, policy=policy, kill=kill, router=router, orch=orch)
