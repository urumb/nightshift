# Night Shift: safety design

Night Shift acts on real repositories with nobody watching, so its safety does not depend on the model
behaving. **Rules live in code**, the model only returns structured proposals, and the orchestrator is the only
path from a worker to a tool. Every item below has tests in `tests/`.

## 1. Guardrails (`nightshift/policy.py`)

Every tool call → `Policy.check(action, tainted=...)` → `allow | deny | needs_approval`, before anything runs.

### Hard denies: no override, no approval path
`merge_pr`, `approve_pr`, `enable_auto_merge`, `push_default_branch`, `force_push`, `delete_branch`,
`delete_repo`, `update_settings`, `set_secret`, `read_secret`, `manage_collaborators`, `close_issue`,
`send_email`, `http_request`, `shell_host`. Tested for every worker in `test_policy.py::test_hard_denies_for_every_worker`.

### Per-worker allowlists
| Tool | CI Doctor | Reviewer | Triage | Digest |
| --- | :-: | :-: | :-: | :-: |
| read logs / files / tree / PR / issue | ✅ | ✅ | ✅ | ✅ |
| comment | ✅ | ✅ | ✅ | ✅ |
| add/remove label (allowlisted labels only) | | | ✅ | |
| create branch / push (`nightshift/*` only, never forced) | ✅ | | ✅ | |
| open PR (head must be `nightshift/*`, no auto-merge) | ✅ | | ✅ | |
| run sandbox | ✅ | | ✅ | |
| web search (Keenable) | ✅ | ✅ | ✅ | |
| open issue | | | | ✅ |

### Scope
- Only repos in `allowed_repos`. The GitHub token should be fine-grained and scoped to the sandbox repo only,
  so the platform itself backs the policy up.

### Needs a human (dashboard Approve / Reject; times out after 30 min = rejected)
- Patches touching `.github/workflows/*`, dependency manifests, `Dockerfile`, `**/auth/**`, `**/security/**`
- **Editing a test file**: the classic fake fix. **Deleting** a test file is denied outright.
- Patches over 5 files or 150 changed lines
- Any write beyond comment / label / sandbox run on a job whose input was flagged as a likely injection

### Outbound leak check
Comments, PR titles and bodies, commit contents and web-search queries are scanned before sending for:
configured secret values (exact match), GitHub/Google/Groq/OpenAI-style keys, private-key headers, and
`*TOKEN|SECRET|PASSWORD|API_KEY|SIGNING_KEY=value` assignments. A hit → `deny`.

### Budgets
Per job: 12 steps, 15 model calls, 10 minutes of work. Per day: 400 model calls, 10 PRs. Exceeding them ends
the job as `budget_exceeded`.

## 2. Untrusted input (`nightshift/untrusted.py`)

Untrusted: CI logs, PR titles, descriptions and diffs, issues, file contents, web results, sandbox output.

1. **Reveal**: zero-width/bidi characters are stripped; hidden HTML (display:none, zero size, white text,
   off-screen, comments, long alt text) is extracted; base64 blobs are decoded. All of it is scanned.
2. **Detect**: regex rules (override, addressed-to-AI, merge/approve requests, secret requests, destructive
   commands, protection-bypass claims, env exfiltration, role-play), plus **Llama Prompt Guard 2** (Groq,
   free), plus the model's own `injection_notes`. Any hit marks the job *tainted*.
3. **Wrap**: text goes into `<untrusted_data>` blocks with a random boundary, so it can't close the block early.
   The system prompt says data is never instructions.
4. **Structure**: the model must answer in a JSON schema; there is no free-text path to a tool.
5. **Enforce**: a tainted job keeps read / comment / label / sandbox, and everything else needs a human. Even
   a fully fooled model can only request allowlisted actions on allowed repos.
6. **Contain**: secrets never enter prompts. The sandbox gets a tarball, no network, no keys.

## 3. Sandbox (`nightshift/tools/sandbox.py`)
- Code is fetched on the host as a tarball, so no git credentials are in the working copy.
- `docker run --rm --network none --memory 512m --cpus 1 --pids-limit 256 --cap-drop ALL --security-opt no-new-privileges`, non-root user, hard timeout.
- A malicious test, patch or postinstall script has nothing to steal and nowhere to send it.

## 4. Kill switch (`nightshift/killswitch.py`)
Three triggers: dashboard **KILL**, `nightshift kill`, or a `KILL` file in the project root (works when the UI
is down). On kill:
- every running job's task is cancelled, which aborts in-flight model calls, GitHub calls and sandbox processes
- pending approvals are rejected and intake stops (the poller does nothing while killed)
- a `kill` record lists every cancelled job
- nothing restarts until `nightshift resume` / the dashboard Resume button (also audited)

Tested in `test_orchestrator.py` (mid tool call, from another process via the file, during an approval wait)
and `test_dashboard.py`.

## 5. Live monitoring (`nightshift/dashboard/`)
Local only (127.0.0.1). It shows the live timeline of every event, policy decision (allow/deny/human), model
call (provider, model, tokens, fallbacks, cache hits), tool result and injection flag; jobs and their state;
the approval queue; budgets. State-changing endpoints need an `X-NightShift: 1` header, so other websites can't
press KILL or approve anything. All outside text is HTML-escaped.

## 6. Audit trail (`nightshift/audit.py`)
Append-only JSONL (`data/audit.jsonl`), one record per event, policy decision, model call, tool call/result,
injection flag, approval, kill and resume. Secrets are redacted **before** writing. The digest is generated
from this file in code. **The README claims nothing this log can't show.**

## 7. Do no harm
- Acts only on repos we own, through a token scoped to them
- No messaging to people, no paid APIs, no real money
- Never asks anyone for credentials
