"""Monde partagé entre campagnes (CDC « Partage d'univers », lot 3) : appels au codex, voir agents/world_events.py.

Une campagne hors d'un monde partagé ne coûte qu'une lecture du codex par fin de séance (s'il y a des faits) et par séance
du MJ IA, jamais un appel au modèle. Un échec (codex, modèle, budget) n'arrête ni la mémoire ni le tour.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from sqlmodel import Session

from rpg_gm_agents.agents import world_events
from rpg_gm_agents.db import WorldNewsDelivery
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext


class SharedWorld:
    def __init__(self, *, engine, registry, llm) -> None:
        self.engine, self.registry, self.llm = engine, registry, llm
        self._locks: dict[str, asyncio.Lock] = {}

    async def _news(self, ctx: CallContext) -> dict[str, Any] | None:
        """Nouvelles du monde de la campagne ; None si elle n'est dans aucun monde (ou codex indisponible)."""
        res = await self.registry.call(ENGINE, "get_world_news", {}, ctx)
        return res.data if res.ok and isinstance(res.data, dict) else None

    async def propose(self, ctx: CallContext, hub_session_id: str, known: list[dict[str, Any]], budget, *,
                      lang: str) -> int:
        """Fin de séance : événements marquants proposés au MJ de la campagne (PU-9). Renvoie le nombre de propositions."""
        items = world_events.facts(known, hub_session_id)
        if not items or await self._news(ctx) is None:
            return 0
        try:
            proposals = await world_events.select(self.llm, items, budget, lang=lang)
        except GMError as exc:
            log_event("shared_world.propose", reason="select_failed", session_id=ctx.session_id, code=exc.reason or exc.code)
            return 0
        if not proposals:
            return 0
        res = await self.registry.call(ENGINE, "propose_world_events", {"proposals": proposals}, ctx)
        if not res.ok or not isinstance(res.data, dict):
            log_event("shared_world.propose", reason="codex_refused", session_id=ctx.session_id, code=res.error_code)
            return 0
        return len(res.data.get("created") or [])

    async def rumors(self, ctx: CallContext) -> str:
        """Début de séance du MJ IA : rumeurs des nouvelles du monde (PU-10), lues une fois par séance. Gardées ici d'abord,
        puis marquées vues jusqu'à la dernière transmise : un arrêt entre les deux les redonne, il ne les perd jamais.

        Seule la rumeur (validée pour les joueurs) est rendue : toute la narration part aux joueurs. Jamais d'exception :
        le tour continue sans nouvelles, qui restent à voir."""
        if not ctx.session_id or not ctx.campaign_ref or not ctx.universe_ref:
            return ""
        lock = self._locks.setdefault(ctx.session_id, asyncio.Lock())
        async with lock:
            try:
                with Session(self.engine) as db:
                    row = db.get(WorldNewsDelivery, ctx.session_id)
                    if row is not None:
                        return row.rumors
                gm = CallContext(view="gm", session_id=ctx.session_id, turn_id=f"world-{uuid.uuid4()}",
                                 campaign_ref=ctx.campaign_ref, universe_ref=ctx.universe_ref, edition_id=ctx.edition_id,
                                 lang=ctx.lang, authorize=ctx.authorize)
                news = await self._news(gm)
                text, upto = world_events.rumors([item for item in (news or {}).get("items") or [] if isinstance(item, dict)])
                with Session(self.engine) as db:
                    db.add(WorldNewsDelivery(session_id=ctx.session_id, campaign_ref=ctx.campaign_ref, rumors=text,
                                             upto_seq=upto))
                    db.commit()
                if upto is not None:
                    seen = await self.registry.call(ENGINE, "mark_world_news_seen", {"upto_seq": upto}, gm)
                    if not seen.ok:
                        log_event("shared_world.news", reason="mark_failed", session_id=ctx.session_id,
                                  code=seen.error_code)
                return text
            except Exception as exc:  # noqa: BLE001 - codex, base ou autorité : jamais d'échec du tour pour des nouvelles
                log_event("shared_world.news", reason="failed", session_id=ctx.session_id,
                          code=getattr(exc, "reason", None) or type(exc).__name__)
                return ""
