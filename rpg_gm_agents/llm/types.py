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
    # Blocs bruts d'une réponse assistant (ex. réflexion signée de Claude) à renvoyer tels quels au même fournisseur ;
    # ignorés par les autres fournisseurs.
    provider_blocks: Optional[list[dict[str, Any]]] = None
    # Longueur du début stable de `content` (scène, résumés) : Claude le met en cache à part ; ignoré par les autres.
    cache_split: Optional[int] = None


@dataclass
class Usage:
    input_tokens: int = 0  # entrée hors cache
    output_tokens: int = 0
    cache_read_tokens: int = 0  # entrée lue dans le cache des prompts
    cache_write_tokens: int = 0  # entrée écrite dans le cache des prompts
    batch: bool = False  # facturé au tarif du traitement par lots (moitié prix)

    @property
    def total(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens + self.output_tokens

    def valid(self) -> bool:
        return (all(valid_token_count(v) for v in (self.input_tokens, self.output_tokens, self.cache_read_tokens,
                                                   self.cache_write_tokens)) and self.total > 0)

    def __iadd__(self, other: "Usage") -> "Usage":
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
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
    provider_blocks: Optional[list[dict[str, Any]]] = None  # voir Message.provider_blocks


class LLMProvider(Protocol):
    name: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...
