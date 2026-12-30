"""TDD tests for LLMClient protocol, FakeLLMClient, and GeminiLLMClient failover."""

from __future__ import annotations

from typing import Any

import pytest

from finance_bot.llm import (
    FakeLLMClient,
    GeminiLLMClient,
    LLMMessage,
    LLMResponse,
    ToolCall,
)
from finance_bot.llm.gemini import is_rate_limit_error


class _RateLimitError(Exception):
    def __init__(self, message: str = "429 RESOURCE_EXHAUSTED", code: int = 429) -> None:
        super().__init__(message)
        self.code = code


class _TransientOtherError(Exception):
    def __init__(self, message: str = "500 INTERNAL", code: int = 500) -> None:
        super().__init__(message)
        self.code = code


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_fake_llm_client_replays_scripted_tool_and_final_turns() -> None:
    client = FakeLLMClient(
        [
            LLMResponse(
                content=None,
                tool_calls=(
                    ToolCall(
                        id="call_1",
                        name="exec",
                        arguments={"command": "python3 method/_tools/ledger_query.py accounts"},
                    ),
                ),
            ),
            LLMResponse(content="You have 2 Linked Accounts."),
        ]
    )

    first = client.complete([LLMMessage(role="user", content="List accounts")])
    assert len(first.tool_calls) == 1
    assert first.tool_calls[0].name == "exec"

    second = client.complete(
        [
            LLMMessage(role="user", content="List accounts"),
            LLMMessage(role="assistant", tool_calls=first.tool_calls),
            LLMMessage(role="tool", content='{"accounts": []}', tool_call_id="call_1", tool_name="exec"),
        ]
    )
    assert second.content == "You have 2 Linked Accounts."
    assert second.tool_calls == ()
    assert len(client.recorded_calls) == 2


def test_is_rate_limit_error_detects_429_and_resource_exhausted() -> None:
    assert is_rate_limit_error(_RateLimitError("RESOURCE_EXHAUSTED", code=429))
    assert is_rate_limit_error(_RateLimitError("503 UNAVAILABLE: high demand", code=503))
    assert is_rate_limit_error(_RateLimitError("504 DEADLINE_EXCEEDED", code=504))
    assert is_rate_limit_error(TimeoutError("timed out"))
    assert is_rate_limit_error(RuntimeError("HTTP 429 Too Many Requests"))
    assert is_rate_limit_error(RuntimeError("Quota exceeded: RESOURCE_EXHAUSTED"))
    assert is_rate_limit_error(RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand."))
    assert not is_rate_limit_error(_TransientOtherError("500 INTERNAL", code=500))
    assert not is_rate_limit_error(ValueError("invalid argument"))


def test_gemini_llm_client_fails_over_on_429_and_respects_cooldown() -> None:
    clock = _FakeClock(start=100.0)
    primary_calls: list[list[LLMMessage]] = []
    fallback_calls: list[list[LLMMessage]] = []
    fail_primary = True

    def primary_backend(
        messages: list[LLMMessage],
        tools: list[dict[str, Any]],
        model: str,
    ) -> LLMResponse:
        primary_calls.append(messages)
        if fail_primary:
            raise _RateLimitError("429 RESOURCE_EXHAUSTED: free tier quota")
        return LLMResponse(content="from-primary", model=model, provider="gemini-primary")

    def fallback_backend(
        messages: list[LLMMessage],
        tools: list[dict[str, Any]],
        model: str,
    ) -> LLMResponse:
        fallback_calls.append(messages)
        return LLMResponse(content="from-fallback", model=model, provider="gemini-fallback")

    client = GeminiLLMClient(
        primary_model="gemini-2.5-flash",
        fallback_model="gemini-2.5-flash",
        cooldown_seconds=60.0,
        primary_backend=primary_backend,
        fallback_backend=fallback_backend,
        clock=clock,
    )

    # 1. Primary hits 429 -> immediately fails over to fallback and starts 60s cooldown
    r1 = client.complete([LLMMessage(role="user", content="hello 1")])
    assert r1.content == "from-fallback"
    assert r1.provider == "gemini-fallback"
    assert len(primary_calls) == 1
    assert len(fallback_calls) == 1
    assert client.in_cooldown is True

    # 2. During cooldown (t + 30s), routes directly to fallback WITHOUT calling primary
    clock.advance(30.0)
    r2 = client.complete([LLMMessage(role="user", content="hello 2")])
    assert r2.content == "from-fallback"
    assert len(primary_calls) == 1  # still 1!
    assert len(fallback_calls) == 2

    # 3. After cooldown expires (t + 61s), probes primary again and recovers
    fail_primary = False
    clock.advance(31.0)
    assert client.in_cooldown is False
    r3 = client.complete([LLMMessage(role="user", content="hello 3")])
    assert r3.content == "from-primary"
    assert r3.provider == "gemini-primary"
    assert len(primary_calls) == 2
    assert len(fallback_calls) == 2


def test_gemini_llm_client_does_not_failover_on_non_429_error() -> None:
    fallback_called = False

    def primary_backend(messages: Any, tools: Any, model: str) -> LLMResponse:
        raise _TransientOtherError("500 INTERNAL", code=500)

    def fallback_backend(messages: Any, tools: Any, model: str) -> LLMResponse:
        nonlocal fallback_called
        fallback_called = True
        return LLMResponse(content="should-not-run")

    client = GeminiLLMClient(
        primary_backend=primary_backend,
        fallback_backend=fallback_backend,
    )
    with pytest.raises(_TransientOtherError):
        client.complete([LLMMessage(role="user", content="hi")])
    assert fallback_called is False


def test_gemini_llm_client_reraises_429_when_no_fallback_configured() -> None:
    def primary_backend(messages: Any, tools: Any, model: str) -> LLMResponse:
        raise _RateLimitError("429 RESOURCE_EXHAUSTED")

    client = GeminiLLMClient(
        primary_backend=primary_backend,
        fallback_backend=None,
    )
    with pytest.raises(_RateLimitError):
        client.complete([LLMMessage(role="user", content="hi")])


def test_gemini_llm_client_from_env_configures_vertex_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "free-tier-key")
    monkeypatch.delenv("GEMINI_FALLBACK_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_FALLBACK_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "my-finance-proj")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("GEMINI_FALLBACK_COOLDOWN_SECONDS", "120")

    client = GeminiLLMClient.from_env()
    assert client.cooldown_seconds == 120.0
    assert client.has_fallback is True
    assert client.fallback_mode == "vertexai"
