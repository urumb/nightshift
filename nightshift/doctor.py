"""`nightshift doctor`: one command that tells you exactly what's missing before a run.

Every check is read-only and free: listing models costs no tokens, GitHub calls are reads,
and Keenable is not called (a search would spend a credit). Nothing here changes anything,
except `--fix`, which only builds the local sandbox Docker image.
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable

import httpx

from .config import Config

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
MARK = {OK: "[ ok ]", WARN: "[warn]", FAIL: "[FAIL]", INFO: "[info]"}


@dataclass
class Result:
    status: str
    name: str
    detail: str = ""
    fix: str = ""


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)

    def add(self, status: str, name: str, detail: str = "", fix: str = "") -> None:
        self.results.append(Result(status, name, detail, fix))

    @property
    def failed(self) -> bool:
        return any(r.status == FAIL for r in self.results)

    def render(self) -> str:
        lines = []
        for r in self.results:
            lines.append(f"{MARK[r.status]} {r.name}" + (f": {r.detail}" if r.detail else ""))
            if r.fix and r.status in (FAIL, WARN):
                lines.append(f"       -> {r.fix}")
        n = {s: sum(1 for r in self.results if r.status == s) for s in (OK, WARN, FAIL)}
        verdict = "NOT READY: fix the [FAIL] lines above." if self.failed else "READY: run `nightshift run`, then `nightshift demo break` in a second terminal."
        lines.append("")
        lines.append(f"{n[OK]} ok, {n[WARN]} warnings, {n[FAIL]} failures. {verdict}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------- checks
def check_python(rep: Report) -> None:
    v = sys.version_info
    if v >= (3, 11):
        rep.add(OK, "Python", f"{v.major}.{v.minor}.{v.micro}")
    else:
        rep.add(FAIL, "Python", f"{v.major}.{v.minor} found", "Install Python 3.11 or newer.")


def check_config(rep: Report, cfg: Config) -> None:
    if not (cfg.root / "nightshift.toml").exists():
        rep.add(FAIL, "nightshift.toml", f"not found in {cfg.root}", "Run commands from the cloned repo folder, or pass --root.")
        return
    if not cfg.policy.allowed_repos:
        rep.add(FAIL, "allowed_repos", "empty", 'Set allowed_repos = ["<you>/<your-sandbox>"] in nightshift.toml.')
    else:
        rep.add(OK, "allowed_repos", ", ".join(cfg.policy.allowed_repos))
    if not (cfg.root / ".env").exists():
        rep.add(FAIL, ".env", "missing", "Copy .env.example to .env and fill in the keys.")
    else:
        rep.add(OK, ".env", "present (values never printed)")


def check_models(rep: Report, cfg: Config, client: httpx.Client) -> None:
    gem, groq = cfg.secret("GEMINI_API_KEY"), cfg.secret("GROQ_API_KEY")
    if cfg.llm.mock:
        rep.add(INFO, "Mock mode", "NIGHTSHIFT_MOCK_LLM=1: model calls replay the cache, providers are not called")
    if not gem and not groq:
        rep.add(FAIL if not cfg.llm.mock else WARN, "Model keys", "neither GEMINI_API_KEY nor GROQ_API_KEY is set",
                "Get a free key at https://aistudio.google.com or https://console.groq.com and put it in .env.")
        return
    models = cfg.llm.models
    if gem:
        try:
            r = client.get("https://generativelanguage.googleapis.com/v1beta/models", headers={"x-goog-api-key": gem}, params={"pageSize": 200})
            if r.status_code == 200:
                have = {m["name"].split("/")[-1] for m in r.json().get("models", [])}
                want = [models.get(k) for k in ("gemini_smart", "gemini_fast") if models.get(k)]
                missing = [m for m in want if m not in have]
                if missing:
                    offered = ", ".join(sorted(m for m in have if "flash" in m)[:4]) or "see aistudio.google.com"
                    rep.add(WARN, "Gemini", f"key works, but model(s) not offered: {', '.join(missing)}",
                            f"Set a current model in nightshift.toml [llm.models], e.g. one of: {offered}.")
                else:
                    rep.add(OK, "Gemini", f"key works · {', '.join(want)} available")
            elif r.status_code in (400, 401, 403):
                rep.add(FAIL, "Gemini", f"key rejected (HTTP {r.status_code})", "Create a new key at https://aistudio.google.com.")
            else:
                rep.add(WARN, "Gemini", f"HTTP {r.status_code}", "Provider may be down; Groq will be used as fallback.")
        except httpx.HTTPError as e:
            rep.add(WARN, "Gemini", f"unreachable ({type(e).__name__})", "Check your internet connection.")
    else:
        rep.add(INFO, "Gemini", "not set (Groq will be used)")
    if groq:
        try:
            r = client.get("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {groq}"})
            if r.status_code == 200:
                have = {m["id"] for m in r.json().get("data", [])}
                want = [models.get(k) for k in ("groq_smart", "groq_fast", "guard") if models.get(k)]
                missing = [m for m in want if m not in have]
                if missing:
                    rep.add(WARN, "Groq", f"key works, but model(s) not offered: {', '.join(missing)}",
                            "Update the names in nightshift.toml [llm.models].")
                else:
                    rep.add(OK, "Groq", f"key works · {', '.join(want)} available (incl. Prompt Guard)")
            elif r.status_code in (401, 403):
                rep.add(FAIL, "Groq", f"key rejected (HTTP {r.status_code})", "Create a new key at https://console.groq.com.")
            else:
                rep.add(WARN, "Groq", f"HTTP {r.status_code}")
        except httpx.HTTPError as e:
            rep.add(WARN, "Groq", f"unreachable ({type(e).__name__})")
    else:
        rep.add(WARN, "Groq", "not set", "Optional, but without it there's no fallback model and no Prompt Guard classifier.")


def check_github(rep: Report, cfg: Config, client: httpx.Client) -> None:
    tok = cfg.secret("GITHUB_TOKEN")
    if not tok:
        rep.add(FAIL, "GitHub token", "GITHUB_TOKEN not set",
                "Create a fine-grained token for ONLY your sandbox repo: https://github.com/settings/personal-access-tokens/new "
                "(Contents RW, Pull requests RW, Issues RW, Actions R).")
        return
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "nightshift-doctor"}
    try:
        for repo in cfg.policy.allowed_repos:
            r = client.get(f"https://api.github.com/repos/{repo}", headers=h)
            if r.status_code != 200:
                rep.add(FAIL, f"GitHub: {repo}", f"token can't see it (HTTP {r.status_code})",
                        "Check the repo name in nightshift.toml, and that the token's 'Repository access' includes it.")
                continue
            info = r.json()
            runs = client.get(f"https://api.github.com/repos/{repo}/actions/runs", headers=h, params={"per_page": 1})
            wf = client.get(f"https://api.github.com/repos/{repo}/contents/.github/workflows", headers=h)
            problems = []
            if runs.status_code != 200:
                problems.append("can't read Actions runs (needs Actions: read)")
            if wf.status_code != 200:
                problems.append("no .github/workflows (CI never runs, so nothing ever fails)")
            if problems:
                rep.add(FAIL, f"GitHub: {repo}", "; ".join(problems),
                        "Use the sandbox template (it has a CI workflow) and give the token Actions: read.")
            else:
                rep.add(OK, f"GitHub: {repo}", f"reachable · default branch {info.get('default_branch')} · CI workflow present · Actions readable")
        # least privilege: a fine-grained token should reach only the sandbox
        r = client.get("https://api.github.com/user/repos", headers=h, params={"per_page": 100})
        if r.status_code == 200:
            # Any token can read public repos; what matters is extra PRIVATE repos in its scope.
            extra = sorted(x["full_name"] for x in r.json() if x.get("private") and x["full_name"] not in cfg.policy.allowed_repos)
            if extra:
                rep.add(WARN, "Token scope", f"token can also reach {len(extra)} other private repo(s), e.g. {extra[0]}",
                        "Policy still refuses them, but scope the token to the sandbox only for defence in depth.")
            else:
                rep.add(OK, "Token scope", "no private repos beyond the allowed one(s)")
    except httpx.HTTPError as e:
        rep.add(FAIL, "GitHub", f"unreachable ({type(e).__name__})", "Check your internet connection.")


def check_docker(rep: Report, fix: bool, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
    from .tools.sandbox import DOCKERFILE, IMAGE

    if not shutil.which("docker"):
        rep.add(FAIL, "Docker", "docker CLI not found", "Install Docker Desktop: https://www.docker.com/products/docker-desktop/")
        return
    info = run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=30)
    if info.returncode != 0:
        rep.add(FAIL, "Docker", "daemon not running", "Start Docker Desktop and wait until it says 'running'.")
        return
    rep.add(OK, "Docker", f"daemon {info.stdout.strip()}")
    img = run(["docker", "image", "inspect", IMAGE], capture_output=True, text=True, timeout=30)
    if img.returncode == 0:
        rep.add(OK, "Sandbox image", f"{IMAGE} present")
    elif fix:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
            b = run(["docker", "build", "-q", "-t", IMAGE, d], capture_output=True, text=True, timeout=600)
        if b.returncode == 0:
            rep.add(OK, "Sandbox image", f"built {IMAGE}")
        else:
            rep.add(FAIL, "Sandbox image", "build failed", (b.stderr or b.stdout)[-200:])
    else:
        rep.add(WARN, "Sandbox image", "not built yet (first run builds it, ~1 min)", "Run `nightshift doctor --fix` to build it now.")


def check_optional(rep: Report, cfg: Config) -> None:
    if cfg.secret("KEENABLE_API_KEY"):
        rep.add(OK, "Keenable", "key set (not called here, a search costs a credit)")
    else:
        rep.add(INFO, "Keenable", "not set: web research is off (optional)")


def check_runtime(rep: Report, cfg: Config) -> None:
    if cfg.kill_file.exists():
        rep.add(WARN, "Kill switch", "ENGAGED: nothing will run", "Run `nightshift resume`.")
    else:
        rep.add(OK, "Kill switch", "off")
    with socket.socket() as s:
        s.settimeout(0.5)
        busy = s.connect_ex((cfg.dashboard_host, cfg.dashboard_port)) == 0
    if busy:
        rep.add(WARN, "Dashboard port", f"{cfg.dashboard_port} already in use (is Night Shift already running?)",
                "Stop the other process, or change [dashboard] port in nightshift.toml.")
    else:
        rep.add(OK, "Dashboard port", f"{cfg.dashboard_host}:{cfg.dashboard_port} free")


def run_doctor(cfg: Config, fix: bool = False, client: httpx.Client | None = None) -> Report:
    rep = Report()
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        check_python(rep)
        check_config(rep, cfg)
        check_models(rep, cfg, client)
        check_github(rep, cfg, client)
        check_docker(rep, fix)
        check_optional(rep, cfg)
        check_runtime(rep, cfg)
    finally:
        if own:
            client.close()
    return rep
