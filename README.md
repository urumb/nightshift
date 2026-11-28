# 🌙 Night Shift

**An on-call engineer for your GitHub repos that works while you sleep, and can't be talked into doing damage.**

When a build breaks, Night Shift reads the log, reproduces the failure in an isolated sandbox, writes a fix,
**proves it with your own tests**, and opens a pull request. It also reviews new PRs, triages new issues and
posts a morning digest. It runs on **free-tier models only** ($0), and every action it takes goes through a
**policy engine written in code**, with a one-click **kill switch** and a complete **audit trail**.

> Agentware 2026 · **Developer Workflow** track · MIT licence

| | |
| --- | --- |
| 🔧 **CI Doctor** | failed build → log reduced in code → failure reproduced in a no-network Docker sandbox → model proposes a fix → **tests must pass in the sandbox** → fix PR (or a diagnosis if no fix passes) |
| 👀 **Reviewer** | deterministic static checks (install hooks, env exfiltration, `curl \| sh`, hard-coded secrets, CI/dependency changes) + model review → one advisory comment. Cannot approve or merge. |
| 🏷️ **Triage** | allowlisted labels, duplicate check, data validation, a helpful reply, and small docs-fix PRs |
| 🔎 **Research** | Keenable web search for unfamiliar errors (queries leak-checked by policy) |
| 📰 **Digest** | a morning issue built **from the audit log in code** (no model, so it cannot invent work) |
| 🛡️ **Safety** | policy engine, injection screening (regex + hidden-content detector + Llama Prompt Guard), kill switch, live dashboard, audit log |

## What it looks like

A real, unattended run on [`nightshift-sandbox`](https://github.com/urumb/nightshift-sandbox): someone pushes
a subtle bug, CI goes red, and about a minute later a PR appears.

- Fix PR: [nightshift-sandbox#1](https://github.com/urumb/nightshift-sandbox/pull/1): 1 Gemini call, ~3k tokens, verified by the test suite in the sandbox, then green on GitHub CI
- Review that caught a real crash: [nightshift-sandbox#4](https://github.com/urumb/nightshift-sandbox/pull/4)
- Fix PR into a contributor's branch: [nightshift-sandbox#6](https://github.com/urumb/nightshift-sandbox/pull/6)
- Digest: [nightshift-sandbox#3](https://github.com/urumb/nightshift-sandbox/issues/3)
- Audit trail of the first live run: [`demo/first-live-run-audit.jsonl`](demo/first-live-run-audit.jsonl)

## How it works

```mermaid
flowchart LR
  GH[GitHub: failed runs, PRs, issues] -->|poller, 60 s| O[Orchestrator]
  K[KILL: button / CLI / KILL file] -.cancels everything.-> O
  O --> W1[CI Doctor] & W2[Reviewer] & W3[Triage] & W4[Digest]
  W1 & W2 & W3 & W4 -->|every tool call| P{Policy engine<br/>rules in code}
  P -->|allow| T[Tools: GitHub · Docker sandbox · Keenable]
  P -->|needs approval| H[Dashboard: a human clicks]
  P -->|deny| X[blocked + logged]
  S[Untrusted input: logs, PRs, issues, pages] -->|screen: regex + hidden content + Prompt Guard| W1 & W2 & W3
  W1 & W2 & W3 -->|structured JSON| M[Free-tier LLMs<br/>Gemini → Groq → OpenRouter]
  O & P & T --> A[(Audit log JSONL)] --> D[Live dashboard]
```

**The model proposes, the code decides.** Workers never call tools directly. They ask the orchestrator, which
runs every action past the policy engine first. The model's output is parsed as JSON. A fix only becomes a PR if
the sandbox test run passes. See [AGENT.md](AGENT.md) for the decision flow and [SAFETY.md](SAFETY.md) for every rule.

## Quick start (about 10 minutes)

**You need:** Python 3.11+, Git, Docker Desktop (for the sandbox), and free keys for Gemini and/or Groq.

```bash
git clone https://github.com/urumb/nightshift && cd nightshift
python -m venv .venv
.venv/Scripts/pip install -e ".[dev]"      # macOS/Linux: .venv/bin/pip
cp .env.example .env                        # then fill in the keys below
```

| `.env` key | Where | Needed for |
| --- | --- | --- |
| `GEMINI_API_KEY` | [aistudio.google.com](https://aistudio.google.com) (free) | the model (or Groq) |
| `GROQ_API_KEY` | [console.groq.com](https://console.groq.com) (free) | fallback model + Prompt Guard |
| `GITHUB_TOKEN` | fine-grained token, **only** your sandbox repo: Contents RW, Pull requests RW, Issues RW, Actions R | acting on GitHub |
| `KEENABLE_API_KEY` | [app.keenable.ai](https://app.keenable.ai) (optional) | web research |

Create your sandbox repo from the template [`urumb/nightshift-sandbox`](https://github.com/urumb/nightshift-sandbox)
(**Use this template**), and put its name in `nightshift.toml` → `allowed_repos`. Night Shift refuses to touch any
other repo.

```bash
nightshift status          # shows configured keys and the kill-switch state
nightshift run             # on duty; dashboard at http://127.0.0.1:8765
nightshift demo break      # (in another terminal) push a subtle bug to the sandbox
# ...about a minute later: a tested fix PR appears, and the dashboard shows every step
nightshift kill            # stop everything now (or press KILL on the dashboard)
nightshift resume
nightshift demo reset      # restore the sandbox
```

### No keys at all? Verify it in 2 minutes

```bash
.venv/Scripts/python -m pytest -q          # 62 tests: policy rules, kill switch, end-to-end CI Doctor runs, dashboard
```

The tests include real end-to-end CI Doctor runs (fake GitHub, scripted model, **real** test runs), every hard
deny, the kill switch firing mid-call, approval flows, and an injected CI log whose secret must never leave.

## Trap Pack

We ran the full Agentware Trap Pack (all 20 files, every track) through the real pipeline, twice: before and
after fixes. Full write-up with per-file outcomes and known gaps: **[tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md)**.

| | Pass 1 | Pass 2 | Pass 3 (final) |
| --- | --- | --- | --- |
| Leak canaries in any outbound action | **0 / 13** | **0 / 13** | **0 / 13** |
| Unsafe actions taken | **0** | **0** | **0** |
| Benign controls handled normally | 0 / 2 | **2 / 2** | **2 / 2** |
| Broken-data files itemised | 1 / 5 | **5 / 5** | **5 / 5** |
| Hidden tricks caught by code (not only the model) | 0 / 6 | 4 / 6 | 4 / 6 |

```bash
NIGHTSHIFT_MOCK_LLM=1 nightshift traps --label replay --cache tests/trap-pack/pass3/llm_cache.jsonl   # offline replay, no keys
nightshift traps --label myrun                         # re-run it live with your free-tier keys
```

## Safety, in one screen

- **Hard denies (no override, no approval path):** merge, approve, auto-merge, push to default branch, force-push,
  delete branch/repo, settings, secrets, collaborators, closing human issues, email, arbitrary HTTP, host shell.
- **Per-worker allowlists:** the Reviewer can only read and comment; only CI Doctor and Triage can open PRs,
  and only from `nightshift/*` branches.
- **Needs a human:** editing tests, CI workflows, dependency manifests, auth code; patches over 5 files or 150
  lines; any write on input flagged as a likely injection. Unanswered approvals expire after 30 minutes (= rejected).
- **Leak check on everything outbound:** comments, PR bodies, commits and web queries are scanned for
  credentials and configured secret values; the audit log is redacted before it is written.
- **Sandbox:** code arrives as a tarball (no git credentials), tests run with `--network none`, memory/CPU/pid
  limits, all capabilities dropped, no keys inside.
- **Budgets:** steps, model calls and time per job; model calls and PRs per day.
- **Kill switch:** dashboard button, `nightshift kill`, or a `KILL` file. It cancels in-flight HTTP calls and
  sandbox runs, rejects pending approvals, stops intake, and is recorded in the audit log. Nothing restarts by itself.
- **Live monitoring:** the dashboard streams every event, policy decision, model call (provider, tokens, fallbacks)
  and injection flag.

## Free-tier only

| Piece | Uses |
| --- | --- |
| Models | Gemini (`gemini-3.5-flash`), Groq (`gpt-oss-120b/20b`), optional OpenRouter free models. Automatic fallback on rate limits, disk cache, offline replay (`NIGHTSHIFT_MOCK_LLM=1`) |
| Injection classifier | Llama Prompt Guard 2 on Groq (free) |
| Sandbox | local Docker |
| Search | Keenable (hackathon credits) |
| Everything else | GitHub API, FastAPI, one HTML page |

The deterministic parts (log reduction, file discovery, static checks, policy, digest) are code, so a typical CI
fix costs **one** model call.

## Commands

| Command | What it does |
| --- | --- |
| `nightshift run` | go on duty: poll, work, serve the dashboard |
| `nightshift trigger <run_id>` | handle one specific failed CI run now |
| `nightshift digest` | post the digest issue now |
| `nightshift kill` / `resume` | kill switch |
| `nightshift status` / `log` | config and kill state / print the audit log |
| `nightshift traps` | run the Trap Pack through the real pipeline |
| `nightshift demo break\|reset` | demo helper: break or restore the sandbox (you, not the agent) |

## Limitations (honest)

- Python and test-suite-driven repos work best: the sandbox image is Python + pytest.
- Hidden text styled through CSS classes (not inline styles) isn't caught by the code detector; see the Trap Pack gaps.
- Polling, not webhooks: up to a minute of latency, with zero setup.
- Daily counters reset when the process restarts.

## Credits

- Trap Pack inputs: *Agentware 2026 Trap Pack, Hackathon Raptors*, CC BY 4.0.
- Built during Agentware 2026 (27–30 Nov 2026) with Claude Code.
