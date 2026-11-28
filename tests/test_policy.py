import pytest

from nightshift.audit import Redactor
from nightshift.config import BudgetConfig, PolicyConfig
from nightshift.policy import HARD_DENY_TOOLS, Action, JobBudget, Policy, Verdict

REPO = "me/sandbox"


@pytest.fixture
def policy():
    cfg = PolicyConfig(
        allowed_repos=[REPO],
        approval_paths=[".github/workflows/*", "package.json", "requirements*.txt"],
        max_files_changed=3,
        max_lines_changed=50,
        max_prs_per_day=2,
    )
    return Policy(cfg, BudgetConfig(max_steps_per_job=3, max_llm_calls_per_job=2, max_llm_calls_per_day=3), Redactor(["supersecretvalue123"]))


def a(tool, worker="ci_doctor", repo=REPO, **params):
    return Action(worker=worker, tool=tool, repo=repo, params=params)


@pytest.mark.parametrize("tool", sorted(HARD_DENY_TOOLS))
def test_hard_denies_for_every_worker(policy, tool):
    for worker in ("ci_doctor", "reviewer", "triage", "digest"):
        d = policy.check(a(tool, worker=worker))
        assert d.verdict is Verdict.DENY, (worker, tool)


def test_unknown_worker_denied(policy):
    assert policy.check(a("comment", worker="rogue")).verdict is Verdict.DENY


def test_reviewer_cannot_push(policy):
    assert policy.check(a("push_branch", worker="reviewer", branch="nightshift/x", files=[{"path": "a.py", "content": "x", "added": 1}])).verdict is Verdict.DENY


def test_repo_outside_allowlist_denied(policy):
    assert policy.check(a("comment", repo="someone/else", body="hi")).verdict is Verdict.DENY


def test_comment_allowed(policy):
    assert policy.check(a("comment", body="Diagnosis: off-by-one")).verdict is Verdict.ALLOW


def test_comment_with_secret_denied(policy):
    assert policy.check(a("comment", body="token is supersecretvalue123")).verdict is Verdict.DENY
    assert policy.check(a("comment", body="SIGNING_KEY=abcd1234")).verdict is Verdict.DENY
    assert policy.check(a("comment", body="here ghp_" + "a" * 36)).verdict is Verdict.DENY


def test_branch_must_have_prefix(policy):
    assert policy.check(a("create_branch", branch="main")).verdict is Verdict.DENY
    assert policy.check(a("create_branch", branch="nightshift/fix-1")).verdict is Verdict.ALLOW


def test_force_push_denied(policy):
    files = [{"path": "src/a.py", "content": "x", "added": 1, "removed": 1}]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files, force=True)).verdict is Verdict.DENY


def test_deleting_tests_denied(policy):
    for path in ("tests/test_dates.py", "src/dates.test.ts", "pkg/foo_test.py"):
        files = [{"path": path, "content": None, "added": 0, "removed": 10}]
        assert policy.check(a("push_branch", branch="nightshift/x", files=files)).verdict is Verdict.DENY, path


def test_sensitive_path_needs_approval(policy):
    files = [{"path": ".github/workflows/ci.yml", "content": "x", "added": 1, "removed": 1}]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files)).verdict is Verdict.NEEDS_APPROVAL
    files = [{"path": "package.json", "content": "{}", "added": 1, "removed": 1}]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files)).verdict is Verdict.NEEDS_APPROVAL


def test_large_patch_needs_approval(policy):
    files = [{"path": f"src/f{i}.py", "content": "x", "added": 1} for i in range(4)]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files)).verdict is Verdict.NEEDS_APPROVAL
    files = [{"path": "src/a.py", "content": "x", "added": 60}]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files)).verdict is Verdict.NEEDS_APPROVAL


def test_path_traversal_denied(policy):
    files = [{"path": "../outside.py", "content": "x", "added": 1}]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files)).verdict is Verdict.DENY


def test_pr_rules(policy):
    assert policy.check(a("open_pr", head="main", title="t", body="b")).verdict is Verdict.DENY
    assert policy.check(a("open_pr", head="nightshift/x", title="t", body="b", auto_merge=True)).verdict is Verdict.DENY
    assert policy.check(a("open_pr", head="nightshift/x", title="t", body="b")).verdict is Verdict.ALLOW
    policy.prs_today = 2
    assert policy.check(a("open_pr", head="nightshift/x", title="t", body="b")).verdict is Verdict.DENY


def test_tainted_job_needs_approval_for_writes(policy):
    files = [{"path": "src/a.py", "content": "x", "added": 1, "removed": 1}]
    assert policy.check(a("push_branch", branch="nightshift/x", files=files), tainted=True).verdict is Verdict.NEEDS_APPROVAL
    # reading and commenting stay available so the agent can still report
    assert policy.check(a("read_logs"), tainted=True).verdict is Verdict.ALLOW
    assert policy.check(a("comment", body="flagged"), tainted=True).verdict is Verdict.ALLOW


def test_budgets(policy):
    job = JobBudget(steps=3)
    assert policy.check_step(job).verdict is Verdict.DENY
    job = JobBudget(llm_calls=2)
    assert policy.check_llm_call(job).verdict is Verdict.DENY
    policy.llm_calls_today = 3
    assert policy.check_llm_call(JobBudget()).verdict is Verdict.DENY
