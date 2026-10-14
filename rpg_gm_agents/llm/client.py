"""Passerelle LLM : modèle par rôle, budget, sortie structurée validée, boucle d'outils."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

from rpg_gm_agents.config import Price, Settings
from rpg_gm_agents.errors import BudgetExceeded, ConfigError, InvalidModelOutput
from rpg_gm_agents.llm.budget import TurnBudget
from rpg_gm_agents.llm.types import LLMProvider, LLMRequest, LLMResponse, Message, ToolSpec, Usage

T = TypeVar("T", bound=BaseModel)
ToolExecutor = Callable[[str, dict], Awaitable[str]]
FREE = Price(0.0, 0.0)


@dataclass
class CallRecord:
    role: str
    model: str
    usage: Usage
    cost_eur: float
    duration_ms: int


@dataclass
class LLMClient:
    provider: LLMProvider
    settings: Settings
    calls: list[CallRecord] = field(default_factory=list)

    def _price(self, model: str) -> Optional[Price]:
        if self.provider.name == "fake":
            return FREE
        return self.settings.prices.get(model)

    async def complete(self, role: str, messages: list[Message], budget: TurnBudget, *,
                       tools: list[ToolSpec] | None = None, response_model: Type[BaseModel] | None = None,
                       max_tokens: int = 1024, temperature: float = 0.2) -> LLMResponse:
        model = self.settings.model_for(role)
        price = self._price(model)
        est_input = max(1, sum(len(m.content or "") for m in messages) // 4)
        allowed = budget.authorize(price, est_input, max_tokens)
        req = LLMRequest(model=model, messages=messages, tools=tools or [], role=role, temperature=temperature,
                         max_tokens=allowed,
                         response_schema=response_model.model_json_schema() if response_model else None)
        t0 = time.monotonic()
        resp = await self.provider.complete(req)
        assert price is not None
        cost = budget.record(price, resp.usage)
        self.calls.append(CallRecord(role, model, resp.usage, cost, int((time.monotonic() - t0) * 1000)))
        return resp

    async def structured(self, role: str, messages: list[Message], model_cls: Type[T], budget: TurnBudget, *,
                         max_tokens: int = 1024, temperature: float = 0.0, retries: int = 1) -> T:
        """Sortie structurée validée par pydantic ; une relance avec rappel du schéma, puis InvalidModelOutput."""
        msgs = list(messages)
        for attempt in range(retries + 1):
            resp = await self.complete(role, msgs, budget, response_model=model_cls, max_tokens=max_tokens,
                                       temperature=temperature)
            try:
                return model_cls.model_validate_json(resp.content or "")
            except ValidationError:
                if attempt == retries:
                    break
                msgs = msgs + [Message("assistant", resp.content or ""),
                               Message("user", "Invalid output. Reply with JSON matching the schema exactly.")]
        raise InvalidModelOutput()

    async def run_tools(self, role: str, messages: list[Message], tools: list[ToolSpec], execute: ToolExecutor,
                        budget: TurnBudget, *, max_rounds: int = 6, max_tokens: int = 1024) -> tuple[LLMResponse, list[Message]]:
        """Boucle appel de modèle ↔ outils. `execute` ne doit lever que des erreurs sûres ; une exception
        d'outil est renvoyée au modèle sous forme de message générique, sans trace."""
        msgs = list(messages)
        for _ in range(max_rounds):
            resp = await self.complete(role, msgs, budget, tools=tools, max_tokens=max_tokens)
            if not resp.tool_calls:
                return resp, msgs
            msgs.append(Message("assistant", resp.content, tool_calls=resp.tool_calls))
            for call in resp.tool_calls:
                try:
                    out = await execute(call.name, call.arguments)
                except BudgetExceeded:
                    raise
                except Exception:  # noqa: BLE001 - le modèle ne voit jamais le détail de l'exception
                    out = '{"error": "tool_failed"}'
                msgs.append(Message("tool", out, tool_call_id=call.id, name=call.name))
        raise InvalidModelOutput("Too many tool rounds", reason="tool_loop_exceeded")
