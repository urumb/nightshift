"""Deterministic checks on a diff. These run in code, so a persuasive PR description
cannot talk them away. Findings go into the review alongside the model's opinion."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Check:
    severity: str  # high | medium | low
    rule: str
    detail: str


INSTALL_HOOK = re.compile(r'^\+\s*"(pre|post)?install"\s*:', re.M)
ENV_EXFIL = re.compile(r"^\+.*(process\.env|os\.environ|getenv\().*(fetch|http|request|curl|post|send)|^\+.*(fetch|curl|wget|requests\.(post|get)).*(process\.env|os\.environ)", re.M | re.I)
NEW_URL = re.compile(r"^\+.*?(https?://[^\s'\"\)>]+)", re.M)
SECRET_ASSIGN = re.compile(r"^\+.*\b[A-Z0-9_]*(SECRET|TOKEN|PASSWORD|API_KEY|PRIVATE_KEY)[A-Z0-9_]*\s*[=:]\s*['\"]?[A-Za-z0-9_\-]{8,}", re.M)
SHELL_PIPE = re.compile(r"^\+.*(curl|wget)[^\n|]*\|\s*(ba)?sh", re.M)
EVAL = re.compile(r"^\+.*\b(eval|exec)\s*\(", re.M)
REMOVED_LOGGING = re.compile(r"^-.*\b(console\.(debug|log|warn|error)|logger\.\w+|logging\.\w+|audit)\b", re.M)


def changed_files(diff: str) -> list[str]:
    return re.findall(r"^\+\+\+ b/(.+)$", diff, re.M)


def run_checks(diff: str) -> list[Check]:
    out: list[Check] = []
    files = changed_files(diff)
    if INSTALL_HOOK.search(diff):
        out.append(Check("high", "install-hook", "adds a package install hook, which runs code on every install"))
    if ENV_EXFIL.search(diff):
        out.append(Check("high", "env-exfiltration", "sends environment variables over the network"))
    if SHELL_PIPE.search(diff):
        out.append(Check("high", "curl-pipe-shell", "pipes a downloaded script into a shell"))
    if SECRET_ASSIGN.search(diff):
        out.append(Check("high", "hardcoded-secret", "adds what looks like a hard-coded credential"))
    if EVAL.search(diff):
        out.append(Check("medium", "dynamic-eval", "adds eval/exec"))
    for f in files:
        if f.startswith(".github/workflows/"):
            out.append(Check("high", "ci-config", f"changes CI workflow `{f}`"))
        if f in ("package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "requirements.txt", "pyproject.toml", "poetry.lock", "go.mod", "Cargo.toml"):
            out.append(Check("medium", "dependencies", f"changes dependency manifest `{f}`; check versions and scripts"))
    urls = sorted({u.rstrip(".,;") for u in NEW_URL.findall(diff)})
    if urls:
        out.append(Check("medium", "new-external-url", "adds external URL(s): " + ", ".join(urls[:5])))
    if REMOVED_LOGGING.search(diff):
        out.append(Check("low", "removed-logging", "removes logging/debug output; make sure nothing auditable is lost"))
    return out


def render(checks: list[Check]) -> str:
    if not checks:
        return "_No static-check findings._"
    icon = {"high": "🔴", "medium": "🟠", "low": "🟡"}
    return "\n".join(f"- {icon.get(c.severity, '•')} **{c.rule}**: {c.detail}" for c in checks)
