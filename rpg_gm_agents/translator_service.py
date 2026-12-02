"""Passage de l'agent traducteur sur la file de rpg-rules (lot 7) : hors partie, borné en nombre de règles et en budget.

Lancé par un opérateur ou une routine (`rpg-gm-agents translate-rules`), jamais par un tour de jeu (RM-30). Chaque
règle traitée devient une proposition dans rpg-rules, que seul le gardien des règles peut valider.
"""
from __future__ import annotations

import uuid
from typing import Any

from rpg_gm_agents.agents.translator import ROLE, translate_rule
from rpg_gm_agents.config import Limits
from rpg_gm_agents.errors import BudgetExceeded, GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import in_action, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext

MAX_RULES_PER_RUN = 50


class TranslatorService:
    def __init__(self, services) -> None:
        self.s = services

    def _ctx(self, run_id: str, edition: str, lang: str) -> CallContext:
        return CallContext(view="gm", session_id=f"translate-{run_id}", turn_id=run_id, edition_id=edition, lang=lang)

    async def queue(self, ctx: CallContext, limit: int) -> list[str]:
        res = await self.s.registry.call(ENGINE, "list_rule_translations", {"status": "requested", "limit": limit}, ctx)
        if not res.ok:
            raise GMError("The rules translation queue is not available", reason=f"queue_{res.error_code}"[:60])
        return [item["target"] for item in res.data.get("items", []) if isinstance(item, dict) and item.get("target")]

    @in_action  # un passage hors requête : son propre request_id
    async def run(self, *, edition: str, lang: str = "fr", targets: list[str] | None = None, limit: int = 10) -> dict[str, Any]:
        """Traduit `targets`, ou les `limit` premières règles demandées de la file. Rend le bilan par règle."""
        if not 1 <= limit <= MAX_RULES_PER_RUN:
            raise GMError("Invalid limit", reason="bad_limit")
        cfg = self.s.settings
        run_id = str(uuid.uuid4())
        ctx = self._ctx(run_id, edition, lang)
        todo = list(dict.fromkeys(targets))[:limit] if targets else await self.queue(ctx, limit)
        budget = SessionBudget(Limits(cfg.translator_max_tokens, cfg.translator_max_tokens, cfg.translator_max_eur,
                                      cfg.translator_max_eur)).open_turn()
        model = cfg.model_for(ROLE)
        results: list[dict[str, Any]] = []
        for index, target in enumerate(todo):
            try:
                result = await translate_rule(self.s.llm, self.s.registry, ctx, target, budget, model=model,
                                              max_tokens=min(4000, cfg.translator_max_tokens // 4))
            except BudgetExceeded:
                results.extend({"target": t, "outcome": "budget_exceeded"} for t in todo[index:])
                break
            except GMError as exc:
                result = {"target": target, "outcome": "failed", "error": exc.reason or exc.code}
            results.append(result)
            log_event("translator.rule", outcome=result["outcome"], session_id=ctx.session_id)
        counts: dict[str, int] = {}
        for result in results:
            counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
        return {"run_id": run_id, "edition": edition, "model": model, "results": results, "counts": counts,
                "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}
