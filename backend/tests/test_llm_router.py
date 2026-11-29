from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.llm.router import LLMError, LLMRouter, parse_json
from tests.fakes import fake_router, rate_limit_error


class Person(BaseModel):
    name: str
    age: int


def test_falls_back_on_rate_limit_and_cools_down():
    router, (a, b) = fake_router([rate_limit_error()], ["from b", "again b"])
    assert router.chat([{"role": "user", "content": "hi"}]).content == "from b"
    # provider a is cooling down, so the second call goes straight to b
    res = router.chat([{"role": "user", "content": "hi"}])
    assert res.provider == "p1" and len(a.requests) == 1


def test_all_providers_failing_raises():
    router, _ = fake_router([rate_limit_error()])
    with pytest.raises(LLMError):
        router.chat([{"role": "user", "content": "hi"}])


def test_no_providers():
    with pytest.raises(LLMError):
        LLMRouter(providers=[], record=False).chat([{"role": "user", "content": "x"}])


def test_structured_repairs_invalid_json():
    router, (a,) = fake_router(['{"name": "Ada"}', '```json\n{"name": "Ada", "age": 36}\n```'])
    p = router.structured([{"role": "user", "content": "extract"}], Person, cache=False)
    assert p == Person(name="Ada", age=36)
    assert a.requests[0]["response_format"] == {"type": "json_object"}
    assert "invalid" in a.requests[1]["messages"][-1]["content"]


def test_tool_calls_are_returned_in_openai_format():
    router, _ = fake_router([{"tool_calls": [{"name": "search_jobs", "args": {"query": "ml"}}]}])
    res = router.chat(
        [{"role": "user", "content": "find ml jobs"}],
        tools=[{"type": "function", "function": {"name": "search_jobs"}}],
    )
    assert res.tool_calls[0]["function"]["name"] == "search_jobs"
    assert res.message()["tool_calls"] == res.tool_calls


def test_parse_json_tolerates_prose():
    assert parse_json('Sure! {"a": 1} hope that helps') == {"a": 1}


def test_a_retired_model_cools_its_provider_down():
    import httpx
    import openai

    req = httpx.Request("POST", "https://x/chat/completions")
    gone = openai.BadRequestError(
        "The model `llama-3.1-8b-instant` has been decommissioned",
        response=httpx.Response(400, request=req),
        body=None,
    )
    router, (a, b) = fake_router([gone], ["from b", "again b"])
    assert router.chat([{"role": "user", "content": "hi"}]).content == "from b"
    assert router.chat([{"role": "user", "content": "hi"}]).provider == "p1"
    assert len(a.requests) == 1  # not retried while cooling down


def test_model_retired_needs_a_gone_message():
    from app.llm.router import model_retired

    assert model_retired(404, "model_not_found: no such model")
    assert model_retired(400, "This model is deprecated")
    assert not model_retired(400, "max_tokens must be positive")
    assert not model_retired(500, "model not found")


def test_a_bare_404_counts_as_retired():
    from app.llm.router import model_retired

    assert model_retired(404, "Error code: 404")


def test_pick_replacement_prefers_known_names_then_newest_flash():
    from app.llm.router import pick_replacement

    groq = ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "whisper-large-v3"]
    assert (
        pick_replacement("groq", "smart", groq, "llama-3.3-70b-versatile") == "openai/gpt-oss-120b"
    )
    gemini = [
        "models/gemini-4.1-flash",
        "models/gemini-4.1-flash-lite",
        "models/gemini-4.2-flash-preview",
        "models/gemini-4.1-flash-image",
        "models/text-embedding-005",
    ]
    assert pick_replacement("gemini", "smart", gemini, "gemini-2.5-flash") == "gemini-4.1-flash"
    assert pick_replacement("gemini", "fast", gemini, "x") == "gemini-4.1-flash-lite"
    assert pick_replacement("groq", "smart", ["whisper-large-v3"], "x") is None


def test_a_retired_model_is_swapped_for_a_served_one():
    import httpx
    import openai

    from app.llm.router import LLMRouter, Provider
    from tests.fakes import ScriptedClient

    req = httpx.Request("POST", "https://x/chat/completions")
    gone = openai.NotFoundError(
        "Error code: 404", response=httpx.Response(404, request=req), body=None
    )
    client = ScriptedClient([gone, "hello", "again"])
    client.models = SimpleNamespace(
        list=lambda: [
            SimpleNamespace(id="models/gemini-3.5-flash-lite"),
            SimpleNamespace(id="models/gemini-3.8-flash"),
        ]
    )
    p = Provider("gemini", client, {"fast": "gemini-2.5-flash-lite", "smart": "gemini-2.5-flash"})
    router = LLMRouter(providers=[p], record=False)
    res = router.chat([{"role": "user", "content": "hi"}], tier="smart")
    assert res.content == "hello" and res.model == "gemini-3.8-flash"
    assert [r["model"] for r in client.requests] == ["gemini-2.5-flash", "gemini-3.8-flash"]
    # the swap sticks for later calls
    assert (
        router.chat([{"role": "user", "content": "hi"}], tier="smart").model == "gemini-3.8-flash"
    )


def test_gpt_oss_gets_low_reasoning_effort():
    from app.llm.router import LLMRouter, Provider
    from tests.fakes import ScriptedClient

    client = ScriptedClient(["ok"])
    router = LLMRouter(
        providers=[Provider("groq", client, {"fast": "openai/gpt-oss-20b"})], record=False
    )
    router.chat([{"role": "user", "content": "hi"}])
    assert client.requests[0]["reasoning_effort"] == "low"
