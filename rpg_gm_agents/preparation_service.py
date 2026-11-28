"""Passage de l'agent de préparation sur la file du codex (CDC Préparation du scénario, lot 1).

Enregistrer une scène, un PNJ ou un lieu dans le Studio la place dans la file de préparation du codex (PS-1, PS-3). Ce
service la vide : pour chaque scène (ou univers), il lit le matériau, ne redemande au modèle que les parties touchées,
puis enregistre les éléments. `watch` le fait tourner en continu (`rpg-gm-agents prepare --watch`) : la préparation est
alors déclenchée sans aucune action du créateur. Jamais pendant un tour de jeu : c'est un travail hors partie.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from rpg_gm_agents.agents.preparer import ROLE, error_element, plan, prepare_material, touched
from rpg_gm_agents.config import Limits
from rpg_gm_agents.errors import BudgetExceeded, GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext

MAX_OWNERS_PER_RUN = 50


class PreparationService:
    def __init__(self, services) -> None:
        self.s = services

    def _ctx(self, run_id: str, lang: str) -> CallContext:
        return CallContext(view="gm", session_id=f"prepare-{run_id}", turn_id=run_id, lang=lang)

    async def queue(self, ctx: CallContext, limit: int) -> list[tuple[str, str]]:
        res = await self.s.registry.call(ENGINE, "get_preparation_queue", {"limit": limit}, ctx)
        if not res.ok:
            raise GMError("The codex preparation queue is not available", reason=f"queue_{res.error_code}"[:60])
        items = (res.data or {}).get("items", []) if isinstance(res.data, dict) else []
        return [(item["universe_id"], item["owner_id"]) for item in items
                if isinstance(item, dict) and item.get("universe_id") and item.get("owner_id")]

    async def prepare_owner(self, ctx: CallContext, universe_id: str, owner_id: str, budget, *, model: str,
                            max_tokens: int) -> dict[str, Any]:
        result: dict[str, Any] = {"universe_id": universe_id, "owner_id": owner_id}
        read = await self.s.registry.call(ENGINE, "get_preparation_material", {"universe_id": universe_id, "owner_id": owner_id}, ctx)
        if not read.ok:
            return {**result, "outcome": "unavailable", "error": read.error_code}
        material = read.data
        revision = int(material.get("request_revision") or 0)
        acknowledge = revision
        try:
            prepared = await prepare_material(self.s.llm, material, budget, lang=ctx.lang, max_tokens=max_tokens)
        except BudgetExceeded:
            raise
        except GMError as exc:
            # Échec du modèle ou du fournisseur : les parties touchées passent « à revoir » (en gardant leur dernier
            # contenu) et la demande reste en file pour le prochain passage.
            todo, retire = touched(plan(material, ctx.lang), material.get("elements") or [])
            prepared = {"todo": todo, "retire": [], "elements": [error_element(part, key, "generation_failed",
                        material.get("elements") or []) for part in todo for key in part.todo]}
            result["error"] = exc.reason or exc.code
            acknowledge = 0
        submit = {"request_revision": acknowledge, "generator": {"agent": ROLE, "model": model},
                  "elements": prepared["elements"], "retire": prepared["retire"]}
        if not prepared["elements"] and not prepared["retire"] and acknowledge == 0 and not result.get("error"):
            return {**result, "outcome": "unchanged", "generated": [], "written": 0}
        stored = await self.s.registry.call(ENGINE, "store_prepared_elements",
                                            {"universe_id": universe_id, "owner_id": owner_id, "submit": submit}, ctx)
        if not stored.ok:
            return {**result, "outcome": "unavailable", "error": stored.error_code}
        report = stored.data or {}
        outcome = "failed" if result.get("error") else "prepared" if prepared["todo"] or prepared["retire"] else "unchanged"
        return {**result, "outcome": outcome, "generated": [part.name for part in prepared["todo"]],
                "written": len(report.get("written", [])), "skipped_corrected": report.get("skipped_corrected", []),
                "retired": report.get("retired", []),
                "errors": sum(1 for element in prepared["elements"] if element.get("status") == "error")}

    async def run(self, *, lang: str = "fr", owners: list[tuple[str, str]] | None = None, limit: int = 10) -> dict[str, Any]:
        """Prépare `owners` ((univers, scène ou univers)), ou les `limit` premières demandes de la file du codex."""
        if not 1 <= limit <= MAX_OWNERS_PER_RUN or lang not in ("fr", "en"):
            raise GMError("Invalid limit", reason="bad_limit")
        cfg = self.s.settings
        run_id = str(uuid.uuid4())
        ctx = self._ctx(run_id, lang)
        todo = list(dict.fromkeys(owners))[:limit] if owners else await self.queue(ctx, limit)
        budget = SessionBudget(Limits(cfg.preparer_max_tokens, cfg.preparer_max_tokens, cfg.preparer_max_eur,
                                      cfg.preparer_max_eur)).open_turn()
        model = cfg.model_for(ROLE)
        results: list[dict[str, Any]] = []
        for index, (universe_id, owner_id) in enumerate(todo):
            try:
                result = await self.prepare_owner(ctx, universe_id, owner_id, budget, model=model,
                                                  max_tokens=min(4000, cfg.preparer_max_tokens // 4))
            except BudgetExceeded:
                results.extend({"universe_id": u, "owner_id": o, "outcome": "budget_exceeded"} for u, o in todo[index:])
                break
            except GMError as exc:
                result = {"universe_id": universe_id, "owner_id": owner_id, "outcome": "failed", "error": exc.reason or exc.code}
            results.append(result)
            log_event("preparer.owner", reason=result["outcome"], session_id=ctx.session_id)
        counts: dict[str, int] = {}
        for result in results:
            counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
        return {"run_id": run_id, "model": model, "lang": lang, "results": results, "counts": counts,
                "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}

    async def watch(self, *, lang: str = "fr", limit: int = 10, interval: float = 30.0, passes: int | None = None,
                    on_report=None) -> int:
        """Vide la file en continu : un passage, puis une pause si la file était vide ou en échec. Rend le nombre de passages."""
        done = 0
        while passes is None or done < passes:
            try:
                report = await self.run(lang=lang, limit=limit)
            except GMError as exc:
                report = {"results": [], "counts": {}, "error": exc.reason or exc.code}
            done += 1
            if on_report is not None:
                on_report(report)
            busy = any(r["outcome"] == "prepared" for r in report["results"]) and not report["counts"].get("budget_exceeded")
            if passes is not None and done >= passes:
                break
            await asyncio.sleep(0 if busy else interval)
        return done
