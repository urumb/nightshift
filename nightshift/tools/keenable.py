"""Keenable web search: lets a worker look up an unfamiliar error or library.

Results are untrusted (a web page can carry an injection) and are wrapped as data by
the worker. The outgoing query is leak-checked by policy before it is sent.
"""
from __future__ import annotations

import httpx

from ..policy import Action

BASE = "https://api.keenable.ai"


class Keenable:
    def __init__(self, api_key: str, client: httpx.AsyncClient | None = None) -> None:
        self.client = client or httpx.AsyncClient(base_url=BASE, timeout=30.0, headers={"X-API-Key": api_key, "Content-Type": "application/json"})

    async def web_search(self, action: Action) -> dict:
        q = str(action.params["query"])[:300]
        n = max(1, min(int(action.params.get("max_results", 4)), 5))
        r = await self.client.post("/v1/search", json={"query": q, "max_results": n, "snippet_max_length": 600})
        if r.status_code == 402:
            raise RuntimeError("Keenable credits exhausted")
        r.raise_for_status()
        data = r.json()
        return {
            "query": q,
            "results": [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": (x.get("snippet") or "")[:600]} for x in data.get("results", [])[:n]],
        }

    async def aclose(self) -> None:
        await self.client.aclose()
