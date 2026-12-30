"""LLM client adapter seam, message/tool types, and FakeLLMClient."""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

LLMRole = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True)
class ToolCall:
    """Single structured tool invocation requested by the LLM."""

    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: bytes | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "arguments": dict(self.arguments),
        }
        if self.thought_signature is not None:
            payload["thought_signature_b64"] = base64.b64encode(
                self.thought_signature
            ).decode("ascii")
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolCall:
        sig_b64 = data.get("thought_signature_b64")
        sig = base64.b64decode(sig_b64) if isinstance(sig_b64, str) and sig_b64 else None
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            arguments=dict(data.get("arguments") or {}),
            thought_signature=sig,
        )


@dataclass(frozen=True)
class ImageAttachment:
    """Binary image attachment forwarded to multimodal LLM adapters."""

    mime_type: str
    data: bytes
    filename: str = ""


@dataclass(frozen=True)
class LLMMessage:
    """Normalized conversation message across host orchestrator and LLM adapters."""

    role: LLMRole
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None
    images: tuple[ImageAttachment, ...] = ()


@dataclass(frozen=True)
class LLMResponse:
    """Normalized LLM completion result (final text and/or tool calls)."""

    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    model: str | None = None
    provider: str | None = None
    thoughts: str | None = None


@runtime_checkable
class LLMClient(Protocol):
    """Host-side LLM client interface supporting multi-turn tool calls."""

    def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse: ...


class FakeLLMClient:
    """Deterministic scripted LLMClient for unit, integration, and E2E tests."""

    def __init__(
        self,
        responses: Sequence[LLMResponse]
        | Callable[[list[LLMMessage], int], LLMResponse],
    ) -> None:
        if callable(responses):
            self._script_fn: Callable[[list[LLMMessage], int], LLMResponse] | None = responses
            self._queue: list[LLMResponse] = []
        else:
            self._script_fn = None
            self._queue = list(responses)
        self.recorded_calls: list[tuple[list[LLMMessage], list[dict[str, Any]]]] = []

    def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse:
        msg_list = list(messages)
        tool_list = [dict(t) for t in tools]
        call_index = len(self.recorded_calls)
        self.recorded_calls.append((msg_list, tool_list))

        if self._script_fn is not None:
            return self._script_fn(msg_list, call_index)
        if not self._queue:
            raise RuntimeError(
                f"FakeLLMClient exhausted all scripted responses at call #{call_index + 1}"
            )
        return self._queue.pop(0)
