import asyncio

from fastapi.testclient import TestClient

from nightshift.app import App
from nightshift.audit import AuditLog, Redactor
from nightshift.config import BudgetConfig, Config, LLMConfig, PolicyConfig
from nightshift.dashboard import create_dashboard
from nightshift.killswitch import KillSwitch
from nightshift.orchestrator import Orchestrator
from nightshift.policy import Action, Policy


def make_app(tmp_path):
    cfg = Config(root=tmp_path, policy=PolicyConfig(allowed_repos=["me/sb"]), budget=BudgetConfig(), llm=LLMConfig([], [], {}),
                 poll_seconds=60, dashboard_host="127.0.0.1", dashboard_port=0, secrets={})
    audit = AuditLog(tmp_path / "audit.jsonl", Redactor())
    policy = Policy(cfg.policy, cfg.budget)
    kill = KillSwitch(tmp_path / "KILL")
    orch = Orchestrator(policy=policy, audit=audit, kill=kill)
    return App(cfg=cfg, audit=audit, policy=policy, kill=kill, router=None, orch=orch)  # type: ignore[arg-type]


def test_page_and_state(tmp_path):
    app = make_app(tmp_path)
    app.audit.write("agent_start", repos=["me/sb"])
    c = TestClient(create_dashboard(app))
    assert "Night Shift" in c.get("/").text
    s = c.get("/api/state").json()
    assert s["stats"]["killed"] is False and s["audit"][0]["kind"] == "agent_start"


def test_state_changes_need_header(tmp_path):
    app = make_app(tmp_path)
    c = TestClient(create_dashboard(app))
    assert c.post("/api/kill").status_code == 403
    assert not app.kill.engaged
    assert c.post("/api/resume").status_code == 403


def test_kill_and_resume_from_dashboard(tmp_path):
    app = make_app(tmp_path)
    c = TestClient(create_dashboard(app))
    assert c.post("/api/kill", headers={"X-NightShift": "1"}).json() == {"killed": True}
    assert app.kill.engaged and (tmp_path / "KILL").exists()
    assert c.get("/api/state").json()["stats"]["killed"] is True
    c.post("/api/resume", headers={"X-NightShift": "1"})
    assert not app.kill.engaged and not (tmp_path / "KILL").exists()
    kinds = [r["kind"] for r in app.audit.tail()]
    assert "kill" in kinds and "resume" in kinds


def test_resolve_unknown_approval_404(tmp_path):
    app = make_app(tmp_path)
    c = TestClient(create_dashboard(app))
    assert c.post("/api/approvals/nope/approve", headers={"X-NightShift": "1"}).status_code == 404
    assert c.post("/api/approvals/nope/maybe", headers={"X-NightShift": "1"}).status_code == 400
