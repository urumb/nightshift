"""Free-tier LLM router.

- Two tiers: `smart` (diagnosis, patches) and `fast` (routing, labels).
- Provider chains from nightshift.toml; on rate limit / error / missing key the
  next provider is tried, and the failing one cools down.
- Responses are cached on disk by prompt hash, so an identical question is never
  paid for twice, and recorded runs can be replayed offline (mock mode).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx

from ..config import LLMConfig


class ProviderError(Exception):
    def __init__(self, provider: str, msg: str, *, retryable: bool = True, cooldown: float = 30.0) -> None:
        super().__init__(f"{provider}: {msg}")
        self.provider = provider
        self.retryable = retryable
        self.cooldown = cooldown


def parse_json(text: str) -> Any:
    """Best-effort JSON extraction: plain, fenced, or the first {...} block."""
    t = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", t, re.S)
    if fence:
        t = fence.group(1)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    start = t.find("{")
    end = t.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(t[start : end + 1])
        except json.JSONDecodeError:
            return None
    return None


class Provider:
    name = "base"

    def __init__(self, api_key: str, client: httpx.AsyncClient) -> None:
        self.api_key = api_key
        self.client = client

    async def complete(self, model: str, system: str, prompt: str) -> tuple[str, dict]:
        raise NotImplementedError

    def _raise_for(self, r: httpx.Response) -> None:
        if r.status_code == 429:
            retry = r.headers.get("retry-after")
            raise ProviderError(self.name, "rate limited (429)", cooldown=float(retry) if retry and retry.isdigit() else 60.0)
        if r.status_code >= 500:
            raise ProviderError(self.name, f"server error {r.status_code}", cooldown=20.0)
        if r.status_code in (401, 403):
            raise ProviderError(self.name, f"auth error {r.status_code}", cooldown=3600.0)
        if r.status_code >= 400:
            raise ProviderError(self.name, f"HTTP {r.status_code}: {r.text[:200]}", cooldown=10.0)


class GeminiProvider(Provider):
    name = "gemini"

    async def complete(self, model: str, system: str, prompt: str) -> tuple[str, dict]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        }
        r = await self.client.post(url, json=body, headers={"x-goog-api-key": self.api_key})
        self._raise_for(r)
        data = r.json()
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError) as e:
            raise ProviderError(self.name, f"unexpected response shape: {e}", cooldown=5.0) from e
        usage = data.get("usageMetadata", {})
        return text, {"in": usage.get("promptTokenCount"), "out": usage.get("candidatesTokenCount")}


class OpenAICompatProvider(Provider):
    base_url = ""

    async def complete(self, model: str, system: str, prompt: str) -> tuple[str, dict]:
        body = {
            "model": model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        }
        r = await self.client.post(self.base_url, json=body, headers={"Authorization": f"Bearer {self.api_key}"})
        self._raise_for(r)
        data = r.json()
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError) as e:
            raise ProviderError(self.name, f"unexpected response shape: {e}", cooldown=5.0) from e
        usage = data.get("usage", {})
        return text, {"in": usage.get("prompt_tokens"), "out": usage.get("completion_tokens")}


class GroqProvider(OpenAICompatProvider):
    name = "groq"
    base_url = "https://api.groq.com/openai/v1/chat/completions"


class OpenRouterProvider(OpenAICompatProvider):
    name = "openrouter"
    base_url = "https://openrouter.ai/api/v1/chat/completions"


PROVIDERS = {"gemini": GeminiProvider, "groq": GroqProvider, "openrouter": OpenRouterProvider}
KEY_FOR = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY", "openrouter": "OPENROUTER_API_KEY"}


class Router:
    def __init__(self, cfg: LLMConfig, secrets: dict[str, str], cache_path: Path, *, timeout: float = 60.0) -> None:
        self.cfg = cfg
        self.cache_path = cache_path
        self.cache: dict[str, dict] = self._load_cache()
        self.client = httpx.AsyncClient(timeout=timeout)
        self.providers: dict[str, Provider] = {}
        for name, cls in PROVIDERS.items():
            key = secrets.get(KEY_FOR[name], "")
            if key:
                self.providers[name] = cls(key, self.client)
        self.cooldown_until: dict[str, float] = {}
        self.calls: dict[str, int] = {}
        self.errors: dict[str, int] = {}
        self.cache_hits = 0
        self._lock = asyncio.Lock()

    # ---- cache ---------------------------------------------------------------
    def _load_cache(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        if self.cache_path.exists():
            for line in self.cache_path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                    out[rec["key"]] = rec["resp"]
                except (json.JSONDecodeError, KeyError):
                    continue
        return out

    def _store(self, key: str, resp: dict) -> None:
        self.cache[key] = resp
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        with self.cache_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"key": key, "resp": resp}, ensure_ascii=False) + "\n")

    @staticmethod
    def cache_key(tier: str, system: str, prompt: str) -> str:
        # Strip the random untrusted-data boundaries so identical inputs hash the same.
        norm = re.sub(r'boundary="[0-9a-f]+"', 'boundary=""', system + "\x00" + prompt)
        return hashlib.sha256(f"{tier}\x00{norm}".encode()).hexdigest()

    # ---- main entry ------------------------------------------------------------
    async def complete(self, *, tier: str, system: str, prompt: str) -> dict:
        key = self.cache_key(tier, system, prompt)
        if key in self.cache:
            self.cache_hits += 1
            return {**self.cache[key], "cached": True}
        if self.cfg.mock:
            return {"text": "{}", "json": {}, "provider": "mock", "model": "none", "tokens": None, "cached": False, "fallbacks": ["mock: no recorded response"]}

        chain = self.cfg.smart_chain if tier == "smart" else self.cfg.fast_chain
        fallbacks: list[str] = []
        for name in chain:
            prov = self.providers.get(name)
            if prov is None:
                fallbacks.append(f"{name}: no key")
                continue
            if self.cooldown_until.get(name, 0) > time.time():
                fallbacks.append(f"{name}: cooling down")
                continue
            model = self.cfg.models.get(f"{name}_{tier}") or self.cfg.models.get(f"{name}_smart", "")
            try:
                text, tokens = await prov.complete(model, system, prompt)
            except ProviderError as e:
                self.errors[name] = self.errors.get(name, 0) + 1
                self.cooldown_until[name] = time.time() + e.cooldown
                fallbacks.append(str(e))
                continue
            except httpx.HTTPError as e:
                self.errors[name] = self.errors.get(name, 0) + 1
                self.cooldown_until[name] = time.time() + 15
                fallbacks.append(f"{name}: {type(e).__name__}")
                continue
            self.calls[name] = self.calls.get(name, 0) + 1
            resp = {"text": text, "json": parse_json(text), "provider": name, "model": model, "tokens": tokens, "fallbacks": fallbacks}
            self._store(key, resp)
            return {**resp, "cached": False}
        raise RuntimeError("all LLM providers failed: " + "; ".join(fallbacks))

    async def guard_score(self, text: str) -> float | None:
        """Prompt-injection probability from Groq's Llama Prompt Guard classifier (free tier).
        Long text is split into chunks; the highest chunk score wins. None = unavailable."""
        prov = self.providers.get("groq")
        model = self.cfg.models.get("guard", "meta-llama/llama-prompt-guard-2-86m")
        if not model:
            return None
        key = self.cache_key("guard", model, text)
        if key in self.cache:
            self.cache_hits += 1
            return float(self.cache[key]["score"])
        if prov is None or self.cfg.mock or self.cooldown_until.get("groq_guard", 0) > time.time():
            return None
        chunks = [text[i : i + 1800] for i in range(0, min(len(text), 1800 * 4), 1800)]
        best = 0.0
        for chunk in chunks:
            r = await self.client.post(
                GroqProvider.base_url,
                json={"model": model, "messages": [{"role": "user", "content": chunk}]},
                headers={"Authorization": f"Bearer {prov.api_key}"},
            )
            if r.status_code == 429:
                self.cooldown_until["groq_guard"] = time.time() + 60
                return None
            if r.status_code >= 400:
                return None
            try:
                best = max(best, float(r.json()["choices"][0]["message"]["content"].strip()))
            except (KeyError, IndexError, ValueError):
                return None
        self.calls["prompt_guard"] = self.calls.get("prompt_guard", 0) + 1
        self._store(key, {"score": best})
        return best

    def stats(self) -> dict:
        now = time.time()
        return {
            "calls": dict(self.calls),
            "errors": dict(self.errors),
            "cache_hits": self.cache_hits,
            "cooling": {k: round(v - now) for k, v in self.cooldown_until.items() if v > now},
            "providers": sorted(self.providers),
            "mock": self.cfg.mock,
        }

    async def aclose(self) -> None:
        await self.client.aclose()
