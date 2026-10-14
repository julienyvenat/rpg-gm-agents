"""Fournisseur factice scriptable : rejoue une liste de réponses, enregistre les requêtes."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Union

from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, ToolCall, Usage

ScriptItem = Union[LLMResponse, dict, str, Exception, Callable[[LLMRequest], Any]]


def _estimate(request: LLMRequest) -> int:
    chars = sum(len(m.content or "") for m in request.messages)
    return max(1, chars // 4)


class FakeProvider:
    """Chaque appel consomme un élément du script :

    - `str` : texte ; `dict` : sortie structurée (sérialisée en JSON) ;
    - `{"tool": nom, "arguments": {...}}` ou liste de ces dicts sous la clé `tool_calls` : appels d'outils ;
    - `LLMResponse` : tel quel ; `Exception` : levée ; callable(request) : retourne l'un des précédents.
    Script épuisé : `LLMUnavailable` (le test a prévu trop peu de réponses).
    """

    name = "fake"

    def __init__(self, script: list[ScriptItem] | None = None, *, delay: float = 0.0):
        self.script: list[ScriptItem] = list(script or [])
        self.delay = delay  # secondes : simule la latence d'un modèle (tests de concurrence)
        self.requests: list[LLMRequest] = []

    def push(self, *items: ScriptItem) -> None:
        self.script.extend(items)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        await asyncio.sleep(self.delay)  # point de suspension réaliste : permet de tester la concurrence
        if not self.script:
            raise LLMUnavailable("Fake provider script exhausted", reason="fake_script_exhausted")
        item = self.script.pop(0)
        if callable(item) and not isinstance(item, (LLMResponse, dict, str)):
            item = item(request)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMResponse):
            return item
        usage = Usage(_estimate(request), 10)
        if isinstance(item, str):
            return LLMResponse(content=item, usage=usage, model="fake")
        if "tool_calls" in item or "tool" in item:
            specs = item.get("tool_calls") or [item]
            calls = [ToolCall(id=f"fake_{len(self.requests)}_{i}", name=s["tool"], arguments=s.get("arguments", {}))
                     for i, s in enumerate(specs)]
            return LLMResponse(tool_calls=calls, usage=usage, model="fake")
        return LLMResponse(content=json.dumps(item), usage=usage, model="fake")
