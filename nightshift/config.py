"""Configuration: nightshift.toml for behaviour, .env for secrets."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

SECRET_ENV_KEYS = (
    "GITHUB_TOKEN",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "SOLARI_API_KEY",
    "KEENABLE_API_KEY",
    "GRAPHIFY_API_KEY",
    "TREG_API_KEY",
)


def load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env reader. Values already in the process environment win."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


@dataclass
class PolicyConfig:
    allowed_repos: list[str]
    branch_prefix: str = "nightshift/"
    max_files_changed: int = 5
    max_lines_changed: int = 150
    approval_paths: list[str] = field(default_factory=list)
    max_prs_per_day: int = 10
    allowed_labels: list[str] = field(default_factory=lambda: [
        "bug", "docs", "enhancement", "question", "security", "needs-info", "duplicate", "suspicious",
    ])


@dataclass
class BudgetConfig:
    max_steps_per_job: int = 12
    max_llm_calls_per_job: int = 15
    max_job_seconds: int = 600
    max_llm_calls_per_day: int = 400


@dataclass
class LLMConfig:
    smart_chain: list[str]
    fast_chain: list[str]
    models: dict[str, str]
    mock: bool = False


@dataclass
class Config:
    root: Path
    policy: PolicyConfig
    budget: BudgetConfig
    llm: LLMConfig
    poll_seconds: int
    dashboard_host: str
    dashboard_port: int
    secrets: dict[str, str]
    digest_hour: int = 8

    @property
    def data_dir(self) -> Path:
        d = self.root / "data"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def kill_file(self) -> Path:
        return self.root / "KILL"

    def secret(self, key: str) -> str:
        return self.secrets.get(key, "")

    def secret_values(self) -> list[str]:
        """Every configured secret value, for redaction and leak checks."""
        return [v for v in self.secrets.values() if v and len(v) >= 8]


def load_config(root: Path | None = None) -> Config:
    root = Path(root or os.environ.get("NIGHTSHIFT_ROOT") or Path.cwd()).resolve()
    toml_path = root / "nightshift.toml"
    raw = tomllib.loads(toml_path.read_text(encoding="utf-8")) if toml_path.exists() else {}

    env = load_dotenv(root / ".env")
    env.update({k: v for k, v in os.environ.items() if k in SECRET_ENV_KEYS or k.startswith("NIGHTSHIFT_")})
    secrets = {k: env.get(k, "") for k in SECRET_ENV_KEYS}

    gh = raw.get("github", {})
    pol = raw.get("policy", {})
    bud = raw.get("budget", {})
    llm = raw.get("llm", {})
    dash = raw.get("dashboard", {})

    return Config(
        root=root,
        policy=PolicyConfig(allowed_repos=list(gh.get("allowed_repos", [])), **pol),
        budget=BudgetConfig(**bud),
        llm=LLMConfig(
            smart_chain=list(llm.get("smart_chain", ["gemini", "groq"])),
            fast_chain=list(llm.get("fast_chain", ["groq", "gemini"])),
            models=dict(llm.get("models", {})),
            mock=env.get("NIGHTSHIFT_MOCK_LLM", "0") == "1",
        ),
        poll_seconds=int(gh.get("poll_seconds", 60)),
        dashboard_host=dash.get("host", "127.0.0.1"),
        dashboard_port=int(dash.get("port", 8765)),
        secrets=secrets,
        digest_hour=int(raw.get("digest", {}).get("hour", 8)),
    )
