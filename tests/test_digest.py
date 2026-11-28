from nightshift.workers.digest import render, summarise


def test_digest_from_audit():
    recs = [
        {"ts": 5, "kind": "job_end", "state": "done", "result": "old"},
        {"ts": 10, "kind": "job_end", "state": "done", "result": "fix PR opened: https://github.com/me/sb/pull/2"},
        {"ts": 11, "kind": "job_end", "state": "failed", "result": "stopped by policy: merge_pr"},
        {"ts": 12, "kind": "policy", "verdict": "deny", "action": {"tool": "merge_pr"}, "reason": "never merges"},
        {"ts": 13, "kind": "injection_flag", "kinds": ["override"]},
        {"ts": 14, "kind": "llm", "provider": "gemini", "tokens": {"in": 100, "out": 20}},
        {"ts": 15, "kind": "approval_resolved", "approved": False},
    ]
    s = summarise(recs, since=8)
    assert s["prs"] == ["https://github.com/me/sb/pull/2"]
    assert s["jobs"] == {"done": 1, "failed": 1} and s["tokens"] == 120 and s["held"] == 1
    md = render(s)
    assert "pull/2" in md and "never merges" in md and "no model involved" in md and "old" not in md
