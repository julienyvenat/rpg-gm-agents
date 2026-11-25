"""Types neutres du fournisseur (interface unique : chat, sortie structurée, appels d'outils)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Protocol

# Provider token counts must fit a bounded integer, including before cost math.
MAX_REPORTED_TOKENS = 2**31 - 1


def valid_token_count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_REPORTED_TOKENS


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema (objet)


@dataclass
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: Optional[str] = None  # pour role == "tool"
    name: Optional[str] = None  # nom de l'outil pour role == "tool"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def valid(self) -> bool:
        return (valid_token_count(self.input_tokens) and valid_token_count(self.output_tokens)
                and self.total > 0)

    def __iadd__(self, other: "Usage") -> "Usage":
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        return self


@dataclass
class LLMRequest:
    model: str
    messages: list[Message]
    tools: list[ToolSpec] = field(default_factory=list)
    response_schema: Optional[dict[str, Any]] = None  # JSON Schema de la sortie structurée
    max_tokens: int = 1024
    temperature: Optional[float] = 0.2
    role: str = ""


@dataclass
class LLMResponse:
    content: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Optional[Usage] = None  # None : le fournisseur n'a pas rapporté la consommation
    model: str = ""


class LLMProvider(Protocol):
    name: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...
