"""Google Gemini LLMClient adapter with 429 primary -> fallback failover and cooldown."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import logging
import os
import threading
import time
from typing import Any
from uuid import uuid4

from finance_bot.llm.client import LLMMessage, LLMResponse, ToolCall

logger = logging.getLogger(__name__)

GeminiBackendFn = Callable[[list[LLMMessage], list[dict[str, Any]], str], LLMResponse]

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_COOLDOWN_SECONDS = 300.0
DEFAULT_HTTP_TIMEOUT_MS = 90_000


def is_rate_limit_error(exc: BaseException) -> bool:
    """Return True if exc represents a retryable 429/503/504 capacity, rate-limit, or timeout error."""
    if isinstance(exc, TimeoutError):
        return True
    for attr in ("code", "status_code", "status"):
        val = getattr(exc, attr, None)
        if val in {429, 503, 504} or str(val).upper() in {
            "429",
            "503",
            "504",
            "RESOURCE_EXHAUSTED",
            "TOO_MANY_REQUESTS",
            "UNAVAILABLE",
            "DEADLINE_EXCEEDED",
        }:
            return True

    msg = str(exc).upper()
    if (
        "RESOURCE_EXHAUSTED" in msg
        or "TOO MANY REQUESTS" in msg
        or "503 UNAVAILABLE" in msg
        or "504 DEADLINE_EXCEEDED" in msg
        or "DEADLINE_EXCEEDED" in msg
    ):
        return True
    if "429" in msg and ("RATE" in msg or "QUOTA" in msg or "HTTP" in msg or "EXHAUSTED" in msg or "ERROR" in msg):
        return True
    if "503" in msg and ("UNAVAILABLE" in msg or "HIGH DEMAND" in msg or "OVERLOADED" in msg):
        return True
    if type(exc).__name__ in {
        "TooManyRequests",
        "ResourceExhausted",
        "ServiceUnavailable",
        "DeadlineExceeded",
        "ReadTimeout",
        "ConnectTimeout",
    }:
        return True
    return False


def _make_genai_backend(
    *,
    provider_label: str,
    api_key: str | None = None,
    vertexai: bool = False,
    project: str | None = None,
    location: str | None = None,
    fail_fast: bool = False,
) -> GeminiBackendFn:
    """Build a lazy google-genai SDK backend callable."""
    client_holder: dict[str, Any] = {}

    def _get_client() -> Any:
        if "client" not in client_holder:
            from google import genai  # type: ignore[import-untyped]
            from google.genai import types  # type: ignore[import-untyped]

            http_options: Any = None
            if hasattr(types, "HttpOptions"):
                opt_kwargs: dict[str, Any] = {"timeout": DEFAULT_HTTP_TIMEOUT_MS}
                if fail_fast and hasattr(types, "HttpRetryOptions"):
                    opt_kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)
                http_options = types.HttpOptions(**opt_kwargs)

            kwargs: dict[str, Any] = {}
            if http_options is not None:
                kwargs["http_options"] = http_options

            if vertexai:
                client_holder["client"] = genai.Client(
                    vertexai=True,
                    project=project,
                    location=location,
                    **kwargs,
                )
            else:
                client_holder["client"] = genai.Client(api_key=api_key, **kwargs)
        return client_holder["client"]

    def _invoke(
        messages: list[LLMMessage],
        tools: list[dict[str, Any]],
        model: str,
    ) -> LLMResponse:
        from google.genai import types  # type: ignore[import-untyped]

        client = _get_client()
        system_parts: list[str] = []
        contents: list[Any] = []

        for msg in messages:
            if msg.role == "system":
                if msg.content:
                    system_parts.append(msg.content)
                continue
            if msg.role == "user":
                user_parts: list[Any] = []
                if msg.content or not msg.images:
                    user_parts.append(types.Part.from_text(text=msg.content or ""))
                for img in msg.images:
                    user_parts.append(
                        types.Part.from_bytes(data=img.data, mime_type=img.mime_type)
                    )
                contents.append(types.Content(role="user", parts=user_parts))
                continue
            if msg.role == "assistant":
                parts: list[Any] = []
                if msg.content:
                    parts.append(types.Part.from_text(text=msg.content))
                for tc in msg.tool_calls:
                    if tc.thought_signature is not None:
                        parts.append(
                            types.Part(
                                function_call=types.FunctionCall(
                                    name=tc.name,
                                    args=dict(tc.arguments),
                                ),
                                thought_signature=tc.thought_signature,
                            )
                        )
                    else:
                        parts.append(
                            types.Part.from_function_call(
                                name=tc.name,
                                args=dict(tc.arguments),
                            )
                        )
                if parts:
                    contents.append(types.Content(role="model", parts=parts))
                continue
            if msg.role == "tool":
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_function_response(
                                name=msg.tool_name or "exec",
                                response={"output": msg.content or ""},
                            )
                        ],
                    )
                )

        genai_tools: list[Any] = []
        if tools:
            declarations = [
                types.FunctionDeclaration(
                    name=t["name"],
                    description=t.get("description", ""),
                    parameters=t.get("parameters"),
                )
                for t in tools
            ]
            genai_tools.append(types.Tool(function_declarations=declarations))

        config_kwargs: dict[str, Any] = {}
        if system_parts:
            config_kwargs["system_instruction"] = "\n\n".join(system_parts)
        if genai_tools:
            config_kwargs["tools"] = genai_tools
        if hasattr(types, "ThinkingConfig"):
            config_kwargs["thinking_config"] = types.ThinkingConfig(include_thoughts=True)

        config = types.GenerateContentConfig(**config_kwargs) if config_kwargs else None
        resp = client.models.generate_content(
            model=model,
            contents=contents,
            config=config,
        )

        text_chunks: list[str] = []
        thought_chunks: list[str] = []
        tool_calls: list[ToolCall] = []

        candidates = getattr(resp, "candidates", None) or []
        if candidates:
            content = getattr(candidates[0], "content", None)
            for part in getattr(content, "parts", None) or []:
                fc = getattr(part, "function_call", None)
                if fc is not None:
                    fc_name = str(getattr(fc, "name", ""))
                    fc_args = dict(getattr(fc, "args", None) or {})
                    fc_id = str(getattr(fc, "id", None) or f"call_{uuid4().hex[:8]}")
                    raw_sig = getattr(part, "thought_signature", None)
                    sig_bytes = bytes(raw_sig) if isinstance(raw_sig, (bytes, bytearray)) else None
                    tool_calls.append(
                        ToolCall(
                            id=fc_id,
                            name=fc_name,
                            arguments=fc_args,
                            thought_signature=sig_bytes,
                        )
                    )
                elif getattr(part, "text", None):
                    if getattr(part, "thought", False):
                        thought_chunks.append(str(part.text))
                    else:
                        text_chunks.append(str(part.text))
        elif getattr(resp, "text", None):
            text_chunks.append(str(resp.text))

        return LLMResponse(
            content="\n".join(text_chunks).strip() if text_chunks else None,
            tool_calls=tuple(tool_calls),
            model=model,
            provider=provider_label,
            thoughts="\n".join(thought_chunks).strip() if thought_chunks else None,
        )

    return _invoke


class GeminiLLMClient:
    """Host Gemini LLM adapter with automatic 429 primary -> fallback failover and cooldown."""

    def __init__(
        self,
        *,
        primary_api_key: str | None = None,
        fallback_api_key: str | None = None,
        fallback_vertexai: bool = False,
        vertex_project: str | None = None,
        vertex_location: str | None = None,
        primary_model: str = DEFAULT_GEMINI_MODEL,
        fallback_model: str | None = None,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        primary_backend: GeminiBackendFn | None = None,
        fallback_backend: GeminiBackendFn | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.primary_model = primary_model
        self.fallback_model = fallback_model or primary_model
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._cooldown_until: float = 0.0

        self.fallback_mode: str | None = None
        if fallback_backend is not None:
            self._fallback: GeminiBackendFn | None = fallback_backend
            self.fallback_mode = "custom"
        elif fallback_vertexai:
            if not vertex_project or not vertex_location:
                raise ValueError(
                    "Vertex AI fallback requires GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION"
                )
            self._fallback = _make_genai_backend(
                provider_label="gemini-fallback-vertexai",
                vertexai=True,
                project=vertex_project,
                location=vertex_location,
            )
            self.fallback_mode = "vertexai"
        elif fallback_api_key:
            self._fallback = _make_genai_backend(
                provider_label="gemini-fallback-apikey",
                api_key=fallback_api_key,
            )
            self.fallback_mode = "apikey"
        else:
            self._fallback = None

        if primary_backend is not None:
            self._primary = primary_backend
        elif primary_api_key:
            self._primary = _make_genai_backend(
                provider_label="gemini-primary",
                api_key=primary_api_key,
                fail_fast=self._fallback is not None,
            )
        else:
            raise ValueError(
                "GeminiLLMClient requires primary_api_key (GEMINI_API_KEY) or primary_backend"
            )

    @property
    def has_fallback(self) -> bool:
        return self._fallback is not None

    @property
    def in_cooldown(self) -> bool:
        with self._lock:
            return self._clock() < self._cooldown_until

    @classmethod
    def from_env(cls) -> GeminiLLMClient:
        """Instantiate GeminiLLMClient from host environment variables."""
        primary_key = os.environ.get("GEMINI_API_KEY")
        fallback_key = os.environ.get("GEMINI_FALLBACK_API_KEY")
        fallback_vertex = os.environ.get("GEMINI_FALLBACK_VERTEXAI", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        vertex_project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        vertex_location = os.environ.get("GOOGLE_CLOUD_LOCATION")
        primary_model = os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL") or primary_model
        cooldown_raw = os.environ.get("GEMINI_FALLBACK_COOLDOWN_SECONDS")
        cooldown = float(cooldown_raw) if cooldown_raw else DEFAULT_COOLDOWN_SECONDS

        return cls(
            primary_api_key=primary_key,
            fallback_api_key=fallback_key,
            fallback_vertexai=fallback_vertex,
            vertex_project=vertex_project,
            vertex_location=vertex_location,
            primary_model=primary_model,
            fallback_model=fallback_model,
            cooldown_seconds=cooldown,
        )

    def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse:
        msg_list = list(messages)
        tool_list = [dict(t) for t in tools]

        use_fallback_now = False
        if self._fallback is not None:
            with self._lock:
                if self._clock() < self._cooldown_until:
                    use_fallback_now = True

        if use_fallback_now and self._fallback is not None:
            return self._fallback(msg_list, tool_list, self.fallback_model)

        try:
            return self._primary(msg_list, tool_list, self.primary_model)
        except Exception as exc:
            if self._fallback is not None and is_rate_limit_error(exc):
                logger.warning(
                    "Gemini primary (%s) hit retryable capacity/rate-limit error; "
                    "failing over to %s (%s) for %.0fs cooldown",
                    self.primary_model,
                    self.fallback_mode,
                    self.fallback_model,
                    self.cooldown_seconds,
                )
                with self._lock:
                    self._cooldown_until = self._clock() + self.cooldown_seconds
                return self._fallback(msg_list, tool_list, self.fallback_model)
            raise
