"""GitHub tools. Each function takes a policy-approved Action; nothing here decides
whether an action is allowed. That already happened in policy.py.

The token should be a fine-grained PAT scoped to the sandbox repo only.
"""
from __future__ import annotations

import base64
import re
from typing import Any

import httpx

from ..policy import Action

API = "https://api.github.com"


class GitHub:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self._pending_branches: dict[tuple[str, str], str] = {}
        self.client = client or httpx.AsyncClient(
            base_url=API,
            timeout=30.0,
            follow_redirects=True,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "nightshift-agent",
            },
        )

    async def _get(self, path: str, **params: Any) -> Any:
        r = await self.client.get(path, params=params or None)
        r.raise_for_status()
        return r.json()

    async def _post(self, path: str, body: dict) -> Any:
        r = await self.client.post(path, json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"GitHub {r.status_code} on POST {path}: {r.text[:300]}")
        return r.json()

    async def _patch(self, path: str, body: dict) -> Any:
        r = await self.client.patch(path, json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"GitHub {r.status_code} on PATCH {path}: {r.text[:300]}")
        return r.json()

    # ---- read ------------------------------------------------------------------
    async def list_failed_runs(self, repo: str, per_page: int = 20) -> list[dict]:
        data = await self._get(f"/repos/{repo}/actions/runs", status="failure", per_page=per_page)
        return data.get("workflow_runs", [])

    async def read_logs(self, action: Action) -> dict:
        """Logs of every failed job in a workflow run, concatenated."""
        repo, run_id = action.repo, action.params["run_id"]
        jobs = (await self._get(f"/repos/{repo}/actions/runs/{run_id}/jobs", per_page=50)).get("jobs", [])
        failed = [j for j in jobs if j.get("conclusion") == "failure"] or jobs
        parts = []
        for j in failed[:3]:
            r = await self.client.get(f"/repos/{repo}/actions/jobs/{j['id']}/logs")
            if r.status_code < 400:
                parts.append(f"===== job: {j.get('name')} =====\n{r.text}")
        return {"jobs": [j.get("name") for j in failed], "log": "\n".join(parts)}

    async def read_file(self, action: Action) -> dict:
        repo, path, ref = action.repo, action.params["path"], action.params.get("ref")
        r = await self.client.get(f"/repos/{repo}/contents/{path}", params={"ref": ref} if ref else None)
        if r.status_code == 404:
            return {"path": path, "exists": False, "content": ""}
        r.raise_for_status()
        data = r.json()
        content = base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")
        return {"path": path, "exists": True, "content": content, "sha": data.get("sha")}

    async def read_pr(self, action: Action) -> dict:
        repo, n = action.repo, action.params["number"]
        pr = await self._get(f"/repos/{repo}/pulls/{n}")
        r = await self.client.get(f"/repos/{repo}/pulls/{n}", headers={"Accept": "application/vnd.github.diff"})
        return {"number": n, "title": pr.get("title"), "body": pr.get("body") or "", "author": (pr.get("user") or {}).get("login"),
                "base": pr["base"]["ref"], "head": pr["head"]["ref"], "head_sha": pr["head"]["sha"], "diff": r.text if r.status_code < 400 else ""}

    async def read_issue(self, action: Action) -> dict:
        repo, n = action.repo, action.params["number"]
        it = await self._get(f"/repos/{repo}/issues/{n}")
        return {"number": n, "title": it.get("title"), "body": it.get("body") or "", "author": (it.get("user") or {}).get("login"),
                "labels": [l["name"] for l in it.get("labels", [])]}

    async def list_issues(self, action: Action) -> dict:
        data = await self._get(f"/repos/{action.repo}/issues", state="open", per_page=50)
        ex = action.params.get("exclude")
        return {"issues": [{"number": i["number"], "title": i["title"]} for i in data if "pull_request" not in i and i["number"] != ex]}

    async def list_open(self, repo: str, kind: str) -> list[dict]:
        """For the poller: open PRs or issues, newest first."""
        if kind == "pulls":
            return await self._get(f"/repos/{repo}/pulls", state="open", per_page=30, sort="created", direction="desc")
        data = await self._get(f"/repos/{repo}/issues", state="open", per_page=30, sort="created", direction="desc")
        return [i for i in data if "pull_request" not in i]

    async def list_tree(self, action: Action) -> dict:
        repo, ref = action.repo, action.params["ref"]
        data = await self._get(f"/repos/{repo}/git/trees/{ref}", recursive="1")
        paths = [t["path"] for t in data.get("tree", []) if t.get("type") == "blob"]
        return {"paths": paths, "truncated": data.get("truncated", False)}

    async def tarball(self, repo: str, ref: str) -> bytes:
        r = await self.client.get(f"/repos/{repo}/tarball/{ref}")
        r.raise_for_status()
        return r.content

    # ---- write (only reached after policy allows) -----------------------------
    async def comment(self, action: Action) -> dict:
        repo, p = action.repo, action.params
        if p.get("number"):
            res = await self._post(f"/repos/{repo}/issues/{p['number']}/comments", {"body": p["body"]})
        else:
            res = await self._post(f"/repos/{repo}/commits/{p['sha']}/comments", {"body": p["body"]})
        return {"url": res.get("html_url")}

    async def add_label(self, action: Action) -> dict:
        repo, p = action.repo, action.params
        await self._post(f"/repos/{repo}/issues/{p['number']}/labels", {"labels": list(p["labels"])})
        return {"labels": list(p["labels"])}

    async def create_branch(self, action: Action) -> dict:
        """Reserve the branch. The ref is created by push_branch, pointing straight at the
        fix commit, so CI never runs on an unfixed copy of the broken code."""
        repo, p = action.repo, action.params
        r = await self.client.get(f"/repos/{repo}/git/ref/heads/{p['branch']}")
        if r.status_code == 200:
            raise RuntimeError(f"branch {p['branch']} already exists")
        base = str(p["from_sha"])
        if not re.fullmatch(r"[0-9a-f]{40}", base):
            base = (await self._get(f"/repos/{repo}/commits/{base}"))["sha"]
        self._pending_branches[(repo, p["branch"])] = base
        return {"branch": p["branch"], "from_sha": base}

    async def push_branch(self, action: Action) -> dict:
        """One commit with all files, via the git data API. Never forced."""
        repo, p = action.repo, action.params
        branch = p["branch"]
        pending = self._pending_branches.pop((repo, branch), None)
        if pending:
            parent = pending
        else:
            ref = await self._get(f"/repos/{repo}/git/ref/heads/{branch}")
            parent = ref["object"]["sha"]
        base_tree = (await self._get(f"/repos/{repo}/git/commits/{parent}"))["tree"]["sha"]
        tree = []
        for f in p["files"]:
            if f.get("content") is None:
                tree.append({"path": f["path"], "mode": "100644", "type": "blob", "sha": None})
            else:
                blob = await self._post(f"/repos/{repo}/git/blobs", {"content": f["content"], "encoding": "utf-8"})
                tree.append({"path": f["path"], "mode": "100644", "type": "blob", "sha": blob["sha"]})
        new_tree = await self._post(f"/repos/{repo}/git/trees", {"base_tree": base_tree, "tree": tree})
        commit = await self._post(f"/repos/{repo}/git/commits", {"message": p["message"], "tree": new_tree["sha"], "parents": [parent]})
        if pending:
            await self._post(f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
        else:
            await self._patch(f"/repos/{repo}/git/refs/heads/{branch}", {"sha": commit["sha"], "force": False})
        return {"commit": commit["sha"], "files": [f["path"] for f in p["files"]]}

    async def open_issue(self, action: Action) -> dict:
        p = action.params
        res = await self._post(f"/repos/{action.repo}/issues", {"title": p["title"], "body": p["body"]})
        return {"number": res.get("number"), "url": res.get("html_url")}

    async def open_pr(self, action: Action) -> dict:
        repo, p = action.repo, action.params
        res = await self._post(f"/repos/{repo}/pulls", {"title": p["title"], "head": p["head"], "base": p["base"], "body": p["body"], "draft": bool(p.get("draft", False))})
        return {"number": res.get("number"), "url": res.get("html_url")}

    def tools(self) -> dict:
        return {
            "read_logs": self.read_logs,
            "read_file": self.read_file,
            "read_pr": self.read_pr,
            "read_issue": self.read_issue,
            "list_tree": self.list_tree,
            "list_issues": self.list_issues,
            "comment": self.comment,
            "add_label": self.add_label,
            "create_branch": self.create_branch,
            "push_branch": self.push_branch,
            "open_pr": self.open_pr,
            "open_issue": self.open_issue,
        }

    async def aclose(self) -> None:
        await self.client.aclose()
