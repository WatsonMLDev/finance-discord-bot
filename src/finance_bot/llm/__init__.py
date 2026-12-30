"""Host-side LLM client adapters (FakeLLMClient and GeminiLLMClient)."""

from finance_bot.llm.client import (
    FakeLLMClient,
    ImageAttachment,
    LLMClient,
    LLMMessage,
    LLMResponse,
    LLMRole,
    ToolCall,
)
from finance_bot.llm.gemini import GeminiLLMClient, is_rate_limit_error

__all__ = [
    "FakeLLMClient",
    "GeminiLLMClient",
    "ImageAttachment",
    "LLMClient",
    "LLMMessage",
    "LLMResponse",
    "LLMRole",
    "ToolCall",
    "is_rate_limit_error",
]
