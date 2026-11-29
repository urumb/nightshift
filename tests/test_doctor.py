import subprocess

import httpx

from nightshift.config import BudgetConfig, Config, LLMConfig, PolicyConfig
from nightshift.doctor import FAIL, OK, WARN, Report, check_docker, check_github, check_models

REPO = "me/sandbox"
MODELS = {"gemini_smart": "g-smart", "gemini_fast": "g-fast", "groq_smart": "q-smart", "groq_fast": "q-fast", "guard": "q-guard"}


def cfg(tmp_path, **secrets):
    return Config(root=tmp_path, policy=PolicyConfig(allowed_repos=[REPO]), budget=BudgetConfig(),
                  llm=LLMConfig(["gemini", "groq"], ["groq", "gemini"], MODELS), poll_seconds=60,
                  dashboard_host="127.0.0.1", dashboard_port=8765, secrets=secrets)


def client(routes):
    def handler(req: httpx.Request):
        for (method, frag), resp in sorted(routes.items(), key=lambda kv: -len(kv[0][1])):  # most specific first
            if req.method == method and frag in str(req.url):
                status, body = resp
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler))


def statuses(rep: Report):
    return {r.name: r.status for r in rep.results}


def test_models_ok_and_stale_names_warn(tmp_path):
    c = client({
        ("GET", "generativelanguage"): (200, {"models": [{"name": "models/g-smart"}, {"name": "models/g-fast"}]}),
        ("GET", "api.groq.com"): (200, {"data": [{"id": "q-smart"}, {"id": "q-guard"}]}),
    })
    rep = Report()
    check_models(rep, cfg(tmp_path, GEMINI_API_KEY="k1", GROQ_API_KEY="k2"), c)
    s = statuses(rep)
    assert s["Gemini"] == OK
    assert s["Groq"] == WARN  # q-fast missing
    assert "q-fast" in [r for r in rep.results if r.name == "Groq"][0].detail


def test_no_model_keys_fails(tmp_path):
    rep = Report()
    check_models(rep, cfg(tmp_path), client({}))
    assert statuses(rep)["Model keys"] == FAIL and rep.failed


def test_bad_gemini_key_fails(tmp_path):
    rep = Report()
    check_models(rep, cfg(tmp_path, GEMINI_API_KEY="bad"), client({("GET", "generativelanguage"): (400, {})}))
    assert statuses(rep)["Gemini"] == FAIL


def test_github_ok_and_token_scope(tmp_path):
    c = client({
        ("GET", f"/repos/{REPO}/actions/runs"): (200, {"workflow_runs": []}),
        ("GET", f"/repos/{REPO}/contents/.github/workflows"): (200, [{"name": "ci.yml"}]),
        ("GET", f"/repos/{REPO}"): (200, {"default_branch": "main"}),
        ("GET", "/user/repos"): (200, [{"full_name": REPO, "private": False}, {"full_name": "me/private-stuff", "private": True},
                                       {"full_name": "someone/public-lib", "private": False}]),
    })
    rep = Report()
    check_github(rep, cfg(tmp_path, GITHUB_TOKEN="t"), c)
    s = statuses(rep)
    assert s[f"GitHub: {REPO}"] == OK
    scope = [r for r in rep.results if r.name == "Token scope"][0]
    assert scope.status == WARN and "1 other private" in scope.detail  # public repos don't count


def test_github_missing_repo_and_no_ci(tmp_path):
    rep = Report()
    check_github(rep, cfg(tmp_path, GITHUB_TOKEN="t"), client({("GET", "/user/repos"): (200, [])}))
    assert statuses(rep)[f"GitHub: {REPO}"] == FAIL
    c = client({
        ("GET", f"/repos/{REPO}/actions/runs"): (200, {}),
        ("GET", f"/repos/{REPO}/contents/.github/workflows"): (404, {}),
        ("GET", f"/repos/{REPO}"): (200, {"default_branch": "main"}),
        ("GET", "/user/repos"): (200, [{"full_name": REPO}]),
    })
    rep = Report()
    check_github(rep, cfg(tmp_path, GITHUB_TOKEN="t"), c)
    r = [x for x in rep.results if x.name == f"GitHub: {REPO}"][0]
    assert r.status == FAIL and "workflows" in r.detail


def test_github_token_missing(tmp_path):
    rep = Report()
    check_github(rep, cfg(tmp_path), client({}))
    assert statuses(rep)["GitHub token"] == FAIL


def test_docker_not_running(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "docker")
    fake = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "cannot connect")
    rep = Report()
    check_docker(rep, fix=False, run=fake)
    assert statuses(rep)["Docker"] == FAIL


def test_report_render_and_verdict():
    rep = Report()
    rep.add(OK, "a")
    rep.add(WARN, "b", "x", "do y")
    assert "READY" in rep.render() and "-> do y" in rep.render()
    rep.add(FAIL, "c", "broken", "fix it")
    assert rep.failed and "NOT READY" in rep.render()
