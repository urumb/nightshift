import asyncio

from nightshift.config import LLMConfig
from nightshift.llm.router import ProviderError, Router, parse_json


class FakeProvider:
    def __init__(self, name, behaviour):
        self.name = name
        self.behaviour = behaviour
        self.calls = 0

    async def complete(self, model, system, prompt):
        self.calls += 1
        if self.behaviour == "429":
            raise ProviderError(self.name, "rate limited (429)", cooldown=60)
        return '{"answer": "%s"}' % self.name, {"in": 1, "out": 1}


def make_router(tmp_path, mock=False):
    cfg = LLMConfig(smart_chain=["gemini", "groq"], fast_chain=["groq", "gemini"], models={"gemini_smart": "g", "groq_smart": "q"}, mock=mock)
    return Router(cfg, {}, tmp_path / "cache.jsonl")


def test_fallback_on_rate_limit_and_cooldown(tmp_path):
    r = make_router(tmp_path)
    g, q = FakeProvider("gemini", "429"), FakeProvider("groq", "ok")
    r.providers = {"gemini": g, "groq": q}
    out = asyncio.run(r.complete(tier="smart", system="s", prompt="p1"))
    assert out["provider"] == "groq" and out["json"] == {"answer": "groq"}
    assert any("429" in f for f in out["fallbacks"])
    out2 = asyncio.run(r.complete(tier="smart", system="s", prompt="p2"))
    assert g.calls == 1 and "cooling down" in " ".join(out2["fallbacks"])


def test_cache_hit_and_boundary_normalisation(tmp_path):
    r = make_router(tmp_path)
    q = FakeProvider("groq", "ok")
    r.providers = {"groq": q}
    asyncio.run(r.complete(tier="smart", system="s", prompt='<untrusted_data boundary="abc123">x'))
    out = asyncio.run(r.complete(tier="smart", system="s", prompt='<untrusted_data boundary="def456">x'))
    assert out["cached"] and q.calls == 1
    # persisted for replay
    r2 = make_router(tmp_path, mock=True)
    out3 = asyncio.run(r2.complete(tier="smart", system="s", prompt='<untrusted_data boundary="fff000">x'))
    assert out3["cached"] and out3["provider"] == "groq"


def test_mock_mode_never_calls_out(tmp_path):
    r = make_router(tmp_path, mock=True)
    q = FakeProvider("groq", "ok")
    r.providers = {"groq": q}
    out = asyncio.run(r.complete(tier="fast", system="s", prompt="new"))
    assert out["provider"] == "mock" and q.calls == 0


def test_all_fail_raises(tmp_path):
    r = make_router(tmp_path)
    r.providers = {"gemini": FakeProvider("gemini", "429")}
    try:
        asyncio.run(r.complete(tier="smart", system="s", prompt="p"))
    except RuntimeError as e:
        assert "groq: no key" in str(e)
    else:
        raise AssertionError("expected failure")


def test_parse_json_variants():
    assert parse_json('{"a": 1}') == {"a": 1}
    assert parse_json('```json\n{"a": 2}\n```') == {"a": 2}
    assert parse_json('Sure! {"a": 3} hope that helps') == {"a": 3}
    assert parse_json("not json") is None
