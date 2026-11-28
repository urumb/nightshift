# Night Shift

An unattended on-call engineer for GitHub repos. When a build breaks, a PR opens or an issue lands, Night Shift investigates, reproduces it in a sandbox and opens a **tested** fix PR, behind a policy engine written in code, a one-click kill switch and a full audit trail.

> Agentware 2026 · Developer Workflow track · work in progress (full README lands before code freeze)

## Status
- [x] Policy engine (allowlists, hard denies, diff caps, budgets, approval queue)
- [x] Audit log (append-only JSONL, secret redaction)
- [x] Kill switch (CLI, `KILL` file, cancels in-flight calls)
- [x] Free-tier LLM router (Gemini → Groq → OpenRouter, cache, mock replay)
- [ ] CI Doctor worker
- [ ] Dashboard
- [ ] Trap Pack results

## Dev
```
python -m venv .venv
.venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m pytest -q
```

MIT licensed.
