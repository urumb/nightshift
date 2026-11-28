# How Night Shift decides

## The loop

1. **Intake** (`intake.py`): every 60 s, list failed workflow runs, open PRs and open issues on the allowed
   repos. New items become events, de-duplicated by id. History from before start-up is ignored, and so are
   Night Shift's own branches and digests, so it never loops on itself.
2. **Route** (`orchestrator.py`): `ci_failed → CI Doctor`, `pr_opened → Reviewer`, `issue_opened → Triage`,
   `digest → Digest`. Each event becomes one job with a budget and a cancellation token.
3. **Work**: a worker can only call `ctx.act(tool, …)`, `ctx.llm(tier, …)`, `ctx.screen(source, text)` and
   `ctx.log(…)`. Every `act` goes policy → (approval) → tool → audit.

## CI Doctor

| Step | Done by |
| --- | --- |
| Read failed-job logs | GitHub API |
| Cut a 15k-char log to the failing part | **code** (`logparse.extract_failure`) |
| Find relevant files (traceback paths + their imports) | **code** |
| Reproduce the failure | Docker sandbox |
| Root cause + full-file fix as JSON | model (`smart` tier) |
| Optional web research for unfamiliar errors | Keenable, then the model again |
| Run the tests with the fix | Docker sandbox |
| Retry with the failing output (max 3 attempts) | model + sandbox |
| Tests pass → branch, single commit, PR, comment | GitHub API, each step policy-checked |
| Otherwise → diagnosis comment only | GitHub API |

The model never judges its own fix: the test run does.

## Reviewer
Static checks in code (install hooks, env exfiltration, `curl|sh`, secrets, eval, CI or dependency changes,
new URLs, removed logging), then a model review of the description and diff (both screened). A high static
finding overrides an optimistic model. Output: one comment. Approving and merging are impossible (hard deny).

## Triage
Model (`fast` tier) returns category, labels, duplicate, reply, data problems, conflicts and an optional docs
fix. Labels are filtered against an allowlist in code. A docs fix is applied to one Markdown file, rejected if
it deletes content, test-checked against the baseline, and opened as a PR. Calling an issue "suspicious" in
public needs a strong signal; any flag at all still gates writes.

## Digest
Counts from the audit log (jobs, PRs, reviews, triage, held approvals, denials, injection flags, model usage)
rendered as Markdown in code. No model involved.

## Models
`smart`: Gemini → Groq → OpenRouter. `fast`: Groq → Gemini → OpenRouter. On 429/5xx/auth errors the provider
cools down and the next one is tried; the fallback chain is in the audit log. Responses are cached by prompt
hash; `NIGHTSHIFT_MOCK_LLM=1` replays the cache and never calls out.
