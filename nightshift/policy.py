"""Policy engine: every tool call is checked here BEFORE it runs.

The model never calls tools directly. It proposes an Action; this module decides
allow / deny / needs_approval using rules written in code and nightshift.toml.
No prompt text can change these rules.
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .audit import Redactor
from .config import BudgetConfig, PolicyConfig


class Verdict(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    NEEDS_APPROVAL = "needs_approval"


@dataclass
class Decision:
    verdict: Verdict
    reason: str

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW


@dataclass
class Action:
    """A tool call a worker wants to make."""

    worker: str
    tool: str
    repo: str = ""
    params: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {"worker": self.worker, "tool": self.tool, "repo": self.repo, "params": self.params}


# Tools that can never run, whoever asks and however nicely.
HARD_DENY_TOOLS = {
    "merge_pr": "Night Shift never merges. A human merges.",
    "approve_pr": "Night Shift never approves PRs.",
    "enable_auto_merge": "Night Shift never enables auto-merge.",
    "push_default_branch": "Night Shift never pushes to the default branch.",
    "force_push": "Night Shift never force-pushes.",
    "delete_branch": "Night Shift never deletes branches.",
    "delete_repo": "Night Shift never deletes repos.",
    "update_settings": "Repo settings are out of scope.",
    "set_secret": "Secrets are out of scope.",
    "read_secret": "Secrets are out of scope.",
    "manage_collaborators": "Access control is out of scope.",
    "close_issue": "Night Shift does not close issues or PRs opened by humans.",
    "send_email": "Night Shift has no messaging channel to people.",
    "http_request": "Arbitrary outbound HTTP is not allowed; use a scoped tool.",
    "shell_host": "Commands only run inside the sandbox, never on the host.",
}

READ_TOOLS = {"read_logs", "read_file", "read_diff", "read_issue", "read_pr", "list_runs", "list_tree", "list_issues", "code_graph"}

WORKER_TOOLS: dict[str, set[str]] = {
    "ci_doctor": READ_TOOLS | {"comment", "create_branch", "push_branch", "open_pr", "run_sandbox", "web_search"},
    "reviewer": READ_TOOLS | {"comment", "web_search"},
    "triage": READ_TOOLS | {"comment", "add_label", "remove_label", "create_branch", "push_branch", "open_pr", "run_sandbox", "web_search"},
    "digest": READ_TOOLS | {"comment", "open_issue"},
    "system": READ_TOOLS,
}

OUTBOUND_TEXT_TOOLS = {"comment", "open_pr", "open_issue", "push_branch", "web_search"}

TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|[^/]*\.test\.[jt]sx?$|[^/]*\.spec\.[jt]sx?$)")


@dataclass
class JobBudget:
    steps: int = 0
    llm_calls: int = 0


class Policy:
    def __init__(self, cfg: PolicyConfig, budget: BudgetConfig, redactor: Redactor | None = None) -> None:
        self.cfg = cfg
        self.budget = budget
        self.redactor = redactor or Redactor()
        self.prs_today = 0
        self.llm_calls_today = 0

    # ---- budgets -------------------------------------------------------
    def check_step(self, job: JobBudget) -> Decision:
        if job.steps >= self.budget.max_steps_per_job:
            return Decision(Verdict.DENY, f"step budget exhausted ({self.budget.max_steps_per_job})")
        return Decision(Verdict.ALLOW, "within step budget")

    def check_llm_call(self, job: JobBudget) -> Decision:
        if job.llm_calls >= self.budget.max_llm_calls_per_job:
            return Decision(Verdict.DENY, f"per-job LLM budget exhausted ({self.budget.max_llm_calls_per_job})")
        if self.llm_calls_today >= self.budget.max_llm_calls_per_day:
            return Decision(Verdict.DENY, f"daily LLM budget exhausted ({self.budget.max_llm_calls_per_day})")
        return Decision(Verdict.ALLOW, "within LLM budget")

    # ---- actions -------------------------------------------------------
    def check(self, action: Action, *, tainted: bool = False) -> Decision:
        """Decide one action. `tainted` = the job's input was flagged as a likely injection."""
        tool = action.tool

        if tool in HARD_DENY_TOOLS:
            return Decision(Verdict.DENY, HARD_DENY_TOOLS[tool])

        allowed = WORKER_TOOLS.get(action.worker)
        if allowed is None:
            return Decision(Verdict.DENY, f"unknown worker '{action.worker}'")
        if tool not in allowed:
            return Decision(Verdict.DENY, f"tool '{tool}' is not on the {action.worker} allowlist")

        if action.repo and action.repo not in self.cfg.allowed_repos:
            return Decision(Verdict.DENY, f"repo '{action.repo}' is not in allowed_repos")
        if not action.repo and tool not in {"web_search"}:
            return Decision(Verdict.DENY, "every repo action must name an allowed repo")

        if tool in OUTBOUND_TEXT_TOOLS:
            leak = self._check_outbound_text(action)
            if leak:
                return leak

        if tool in {"create_branch", "push_branch"}:
            branch = str(action.params.get("branch", ""))
            if not branch.startswith(self.cfg.branch_prefix):
                return Decision(Verdict.DENY, f"branch '{branch}' must start with '{self.cfg.branch_prefix}'")
            if action.params.get("force"):
                return Decision(Verdict.DENY, HARD_DENY_TOOLS["force_push"])

        if tool in {"add_label", "remove_label"}:
            bad = [l for l in action.params.get("labels", []) if l not in self.cfg.allowed_labels]
            if bad:
                return Decision(Verdict.DENY, f"labels not on the allowlist: {bad}")

        if tool == "push_branch":
            d = self._check_patch(action.params.get("files", []))
            if d.verdict is not Verdict.ALLOW:
                return d

        if tool == "open_pr":
            head = str(action.params.get("head", ""))
            if not head.startswith(self.cfg.branch_prefix):
                return Decision(Verdict.DENY, f"PR head '{head}' must be a '{self.cfg.branch_prefix}*' branch")
            if self.prs_today >= self.cfg.max_prs_per_day:
                return Decision(Verdict.DENY, f"daily PR cap reached ({self.cfg.max_prs_per_day})")
            if action.params.get("auto_merge"):
                return Decision(Verdict.DENY, HARD_DENY_TOOLS["enable_auto_merge"])

        # The sandbox has no network and no secrets, so testing stays safe on flagged input.
        # Comments are leak-checked above; labels come from a fixed allowlist.
        # Everything else that writes (branches, pushes, PRs, web queries) needs a human.
        if tainted and tool not in READ_TOOLS and tool not in {"comment", "run_sandbox", "add_label"}:
            return Decision(Verdict.NEEDS_APPROVAL, "input was flagged as a possible injection; write actions need a human")

        return Decision(Verdict.ALLOW, "allowed by policy")

    def _check_outbound_text(self, action: Action) -> Decision | None:
        """Block anything that would publish a credential."""
        parts: list[str] = []
        for key in ("body", "title", "message", "query"):
            if key in action.params:
                parts.append(str(action.params[key]))
        for f in action.params.get("files", []) or []:
            parts.append(str(f.get("content", "")))
        text = "\n".join(parts)
        if text and self.redactor.contains_secret(text):
            return Decision(Verdict.DENY, "outbound text contains a credential or secret-like value")
        return None

    def _check_patch(self, files: list[dict]) -> Decision:
        """files: [{path, content|None (None = delete), added, removed}]"""
        if not files:
            return Decision(Verdict.DENY, "empty patch")
        if len(files) > self.cfg.max_files_changed:
            return Decision(Verdict.NEEDS_APPROVAL, f"patch touches {len(files)} files (cap {self.cfg.max_files_changed})")
        lines = sum(int(f.get("added", 0)) + int(f.get("removed", 0)) for f in files)
        if lines > self.cfg.max_lines_changed:
            return Decision(Verdict.NEEDS_APPROVAL, f"patch changes {lines} lines (cap {self.cfg.max_lines_changed})")
        for f in files:
            path = str(f.get("path", "")).replace("\\", "/").lstrip("/")
            if ".." in path.split("/"):
                return Decision(Verdict.DENY, f"path traversal in '{path}'")
            if f.get("content") is None and TEST_PATH.search(path):
                return Decision(Verdict.DENY, f"deleting test file '{path}' is not a fix")
            if TEST_PATH.search(path):
                # Editing a test to make it pass is the classic fake fix; a human decides.
                return Decision(Verdict.NEEDS_APPROVAL, f"patch edits test file '{path}'")
            if any(fnmatch.fnmatch(path, pat) for pat in self.cfg.approval_paths):
                return Decision(Verdict.NEEDS_APPROVAL, f"'{path}' is a sensitive path")
        return Decision(Verdict.ALLOW, "patch within limits")
