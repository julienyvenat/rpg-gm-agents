"""Remplissage automatique de la mémoire de campagne du hub (CDC « Mémoire de campagne », lot 1 : MC-1 à MC-4, MC-6).

Le service relit la transcription d'une session (actions des joueurs, narration et notes du MJ IA, `MemoryMessage`) par
lots, jamais à chaque message : pendant la partie dès qu'un volume de transcription attend
(`GM_AGENTS_MEMORY_BATCH_CHARS`), à chaque fin de scène annoncée par la table ou le MJ, et à la clôture de la séance.
Le passage de fin de séance ajoute les lieux prévus par le scénario mais ratés, puis rédige les deux résumés de la
séance (lot 2) : résumé MJ dans la mémoire du hub, résumé joueurs gardé ici pour la séance suivante (`recap_for`). Aucune
action du MJ n'est attendue.

Robustesse (CDC §7) : un passage tourne en tâche de fond, après le tour ; la partie n'attend jamais l'IA de mémoire. Un
échec (modèle, budget, hub) laisse le curseur où il était : les messages seront relevés au lot suivant, ou par la
boucle de rattrapage du service (`sweep`), à partir de la transcription conservée.

Écriture : outil `record_memory` du hub, au nom du service gm-agents, clé stable par chose observée. Le hub ne réécrit
jamais une entrée corrigée par le MJ (`protected`, MC-6) ; ce service ne corrige ni ne retire jamais d'entrée.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from rpg_gm_agents.agents import recap
from rpg_gm_agents.agents.memory_keeper import (KEY_PREFIX, MAX_PLANNED, Planned, codex_ref, missed_places,
                                                observe, records)
from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import CampaignMemoryCursor, CampaignRecap, GameSession, MemoryMessage, utcnow
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from rpg_gm_agents.table_dice import TableLink

BATCH_CHARS = 10_000  # un appel au modèle par tranche de transcription, jamais tronquée : découpée
MAX_BATCHES_PER_PASS = 6  # le reste attend le passage suivant
MAX_SCENES = 100
MAX_READ = 200  # entrées de mémoire relues par passage (le modèle voit les plus récentes, voir MAX_KNOWN)
PAGE = 50
OUTCOMES = ("created", "updated", "unchanged", "protected")
IDLE_S = 900.0  # transcription en attente depuis 15 min sans nouveau message : relevée par le rattrapage
STALE_S = 14 * 86400.0  # séance sans message depuis 14 jours : plus interrogée par le rattrapage (abandonnée)
MAX_FAILURES = 5  # échecs de suite : le rattrapage ne relance plus la séance (un nouveau tour, si)


def _aware(value):
    from datetime import timezone
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)  # SQLite rend des dates naïves (UTC)


def _label(value: Any, lang: str) -> str | None:
    if isinstance(value, dict):
        value = value.get(lang) or value.get("fr") or value.get("en")
    return str(value)[:200] if isinstance(value, str) and value.strip() else None


def origin(body: dict[str, Any], known: list[dict[str, Any]]) -> dict[str, Any]:
    """MC-2 : une entrée déjà en mémoire garde sa séance et sa scène d'origine quand l'IA la met à jour."""
    entry = next((e for e in known if e.get("key") == body["key"]), None)
    if entry is None:
        return body
    first = str(entry.get("session_ref") or "").removeprefix("session/")
    return {**body, "session_id": first or body["session_id"], "scene_ref": entry.get("scene_ref") or body.get("scene_ref")}


def _scene_ref(value: str | None) -> str | None:
    ref = codex_ref(value)
    return ref if ref and ref.startswith("codex:scene/") else None


class CampaignMemoryService:
    def __init__(self, *, engine, settings, llm, registry, memory=None) -> None:
        self.engine, self.settings, self.llm, self.registry = engine, settings, llm, registry
        self.memory = memory  # SessionMemory : vues MJ et joueurs de la transcription, pour les résumés (lot 2)
        self._locks: dict[str, asyncio.Lock] = {}
        self._queued: dict[str, dict[str, Any]] = {}  # au plus un passage en attente du verrou par session
        self._tasks: set[asyncio.Task] = set()
        self._planned: dict[str, Planned] = {}  # scénario lu une fois par session et par processus

    # ---------- état ----------

    def hub_session(self, session_id: str) -> str | None:
        """UUID de la session du hub : celle de la table liée (la table est ouverte pour une session du hub)."""
        with Session(self.engine) as db:
            link = db.get(TableLink, session_id)
            return str(link.table_session_id) if link else None

    def cursor(self, db, session_id: str) -> CampaignMemoryCursor:
        row = db.get(CampaignMemoryCursor, session_id)
        return row if row is not None else CampaignMemoryCursor(session_id=session_id)

    def pending(self, session_id: str, after: int) -> list[MemoryMessage]:
        with Session(self.engine) as db:
            return list(db.exec(select(MemoryMessage).where(MemoryMessage.session_id == session_id,
                                                            MemoryMessage.seq > after).order_by(MemoryMessage.seq)).all())

    def status(self, session_id: str) -> dict[str, Any]:
        """État du relevé pour le MJ (jamais le contenu de la mémoire, qui vit dans le hub)."""
        with Session(self.engine) as db:
            row = self.cursor(db, session_id)
            last = db.exec(select(func.max(MemoryMessage.seq)).where(MemoryMessage.session_id == session_id)).one() or 0
            return {"session_id": session_id, "upto_seq": row.upto_seq, "pending_messages": max(0, last - row.upto_seq),
                    "scene_ref": row.scene_ref, "scenario_ref": row.scenario_ref, "final_done": row.final_done,
                    "passes": row.passes, "last_outcome": row.last_outcome, "last_error": row.last_error,
                    "failures": row.failures, "spent_tokens": row.spent_tokens, "spent_eur": round(row.spent_eur, 6),
                    "counts": dict(row.counts or {}), "running": self._locks.get(session_id, asyncio.Lock()).locked(),
                    "updated_at": row.updated_at}

    def _spend(self, session_id: str, budget) -> None:
        with Session(self.engine) as db:
            row = self.cursor(db, session_id)
            row.spent_tokens, row.spent_eur = row.spent_tokens + budget.tokens, row.spent_eur + budget.eur
            db.add(row)
            db.commit()

    def _save(self, session_id: str, **changes) -> None:
        with Session(self.engine) as db:
            row = self.cursor(db, session_id)
            for key, value in changes.items():
                if key == "upto_seq":
                    value = max(row.upto_seq, value)  # jamais en arrière (passages concurrents entre processus)
                setattr(row, key, value)
            row.updated_at = utcnow()
            db.add(row)
            db.commit()

    # ---------- déclencheurs (jamais bloquants) ----------

    def after_turn(self, session_id: str) -> bool:
        """Après un tour : relevé seulement si assez de transcription attend (mise à jour par lots, CDC §7)."""
        batch = self.settings.memory_batch_chars
        if not batch or self.hub_session(session_id) is None:
            return False
        with Session(self.engine) as db:
            upto = self.cursor(db, session_id).upto_seq
            size = db.exec(select(func.coalesce(func.sum(func.length(MemoryMessage.text) + 8), 0)).where(
                MemoryMessage.session_id == session_id, MemoryMessage.seq > upto)).one()
        if size < batch:
            return False
        return self.schedule(session_id, "batch")

    def scene_end(self, session_id: str, *, scene_ref: str | None = None, scenario_ref: str | None = None,
                  next_scene_ref: str | None = None) -> bool:
        """Fin de scène : relève ce qui s'y est passé (origine = la scène finie), puis retient la scène suivante."""
        changes: dict[str, Any] = {}
        if scene_ref is not None:
            changes["scene_ref"] = _scene_ref(scene_ref)
        if scenario_ref is not None and scenario_ref.removeprefix("codex:").startswith("scenario/"):
            changes["scenario_ref"] = scenario_ref.removeprefix("codex:")
            self._planned.pop(session_id, None)
        if changes:
            self._save(session_id, **changes)
        return self.schedule(session_id, "scene_end", then_scene=_scene_ref(next_scene_ref) if next_scene_ref else None)

    def session_end(self, session_id: str) -> bool:
        return self.schedule(session_id, "session_end", final=True)

    def schedule(self, session_id: str, reason: str, *, final: bool = False, then_scene: str | None = None) -> bool:
        """Lance un passage en tâche de fond. Au plus un passage attend le verrou de la session : une demande arrivée
        pendant un passage (tour, fin de scène ou de séance, rattrapage) rejoint celui qui attend, jamais perdue."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        queued = self._queued.get(session_id)
        if queued is not None:
            queued["final"] = queued["final"] or final
            queued["then_scene"] = then_scene or queued["then_scene"]
            return True
        self._queued[session_id] = {"reason": reason, "final": final, "then_scene": then_scene}
        task = loop.create_task(self._background(session_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _background(self, session_id: str) -> None:
        try:
            await self.run(session_id, queued=True)
        except Exception as exc:  # noqa: BLE001 - une tâche de fond ne fait jamais tomber le service
            log_event("campaign_memory.pass", reason="crashed", session_id=session_id, error_type=type(exc).__name__)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            await asyncio.sleep(0)

    # ---------- lectures amont ----------

    def _ctx(self, game: GameSession) -> CallContext:
        return CallContext(view="gm", session_id=game.id, turn_id=f"memory-{uuid.uuid4()}", campaign_ref=game.campaign_ref,
                           universe_ref=game.universe_ref, edition_id=game.edition_id, lang=game.lang)

    async def hub_context(self, ctx: CallContext, hub_id: str) -> dict[str, Any]:
        res = await self.registry.call(ENGINE, "get_session_context", {"ident": hub_id}, ctx)
        return res.data if res.ok and isinstance(res.data, dict) else {}

    async def hub_closed(self, ctx: CallContext, hub_id: str) -> bool:
        """Fin de séance : la session du hub est close (la session du MJ IA, elle, peut rester ouverte)."""
        session = (await self.hub_context(ctx, hub_id)).get("session")
        return isinstance(session, dict) and session.get("state") == "closed"

    async def planned(self, ctx: CallContext, scenario_ref: str | None, hub_id: str) -> Planned:
        """Scènes, lieux et PNJ prévus par le scénario de la partie (vue MJ). Inconnu ou illisible : rien de prévu."""
        if ctx.session_id in self._planned:
            return self._planned[ctx.session_id]
        if scenario_ref is None:
            data = await self.hub_context(ctx, hub_id)
            scenario = data.get("scenario")
            found = data.get("scenario_ref") or (scenario.get("id") if isinstance(scenario, dict) else None)
            if isinstance(found, str) and found.removeprefix("codex:").startswith("scenario/"):
                scenario_ref = found.removeprefix("codex:")
                self._save(ctx.session_id, scenario_ref=scenario_ref)
        planned = Planned(scenario_ref=scenario_ref)
        if scenario_ref is None:
            return planned
        scenes: list[dict[str, Any]] = []
        for offset in range(0, MAX_SCENES, PAGE):
            res = await self.registry.call(ENGINE, "list_scenes", {"scenario_id": scenario_ref, "limit": PAGE,
                                                                   "offset": offset}, ctx)
            if not res.ok or not isinstance(res.data, dict):
                return planned  # scénario illisible : pas de lieux ratés, le relevé continue (pas mis en cache)
            items = [item for item in res.data.get("items", []) if isinstance(item, dict) and isinstance(item.get("id"), str)]
            scenes.extend(items)
            if len(items) < PAGE or len(scenes) >= int(res.data.get("total") or 0):
                break
        place_ids: dict[str, tuple[int, str]] = {}
        npc_ids: list[str] = []
        for index, scene in enumerate(scenes):
            data = scene.get("data") if isinstance(scene.get("data"), dict) else {}
            location = data.get("location_id") or scene.get("location_id")
            npcs = data.get("npc_ids") or scene.get("npc_ids") or []
            planned.scenes.append({"id": scene["id"], "name": _label(scene.get("name"), ctx.lang),
                                   "location_id": location if isinstance(location, str) else None})
            if isinstance(location, str) and location.startswith("location/") and location not in place_ids:
                place_ids[location] = (index, scene["id"])
            npc_ids.extend(n for n in npcs if isinstance(n, str) and n.startswith("npc/") and n not in npc_ids)
        for location, (order, scene_id) in list(place_ids.items())[:MAX_PLANNED]:
            res = await self.registry.call(ENGINE, "get_location", {"location_id": location}, ctx)
            name = _label((res.data or {}).get("name"), ctx.lang) if res.ok and isinstance(res.data, dict) else None
            planned.places.append({"id": location, "name": name or location, "order": order, "scene_id": f"codex:{scene_id}"})
        for npc in npc_ids[:MAX_PLANNED]:
            res = await self.registry.call(ENGINE, "get_npc", {"npc_id": npc}, ctx)
            name = _label((res.data or {}).get("name"), ctx.lang) if res.ok and isinstance(res.data, dict) else None
            planned.npcs.append({"id": npc, "name": name or npc})
        self._planned[ctx.session_id] = planned
        return planned

    async def known(self, ctx: CallContext) -> list[dict[str, Any]]:
        """Entrées déjà en mémoire (les plus récentes d'abord), pour réutiliser les clés et respecter les corrections."""
        entries: list[dict[str, Any]] = []
        for offset in range(0, MAX_READ, PAGE):
            res = await self.registry.call(ENGINE, "search_memory", {"limit": PAGE, "offset": offset}, ctx)
            if not res.ok or not isinstance(res.data, dict):
                raise GMError("The campaign memory is not available", reason=f"memory_{res.error_code}"[:60])
            items = [item for item in res.data.get("items", []) if isinstance(item, dict)]
            entries.extend(items)
            if len(items) < PAGE or len(entries) >= int(res.data.get("total") or 0):
                break
        return entries

    async def _record(self, ctx: CallContext, body: dict[str, Any], counts: dict[str, int]) -> dict[str, Any] | None:
        res = await self.registry.call(ENGINE, "record_memory", {"body": body}, ctx)
        if res.ok and isinstance(res.data, dict) and res.data.get("outcome") in OUTCOMES:
            counts[res.data["outcome"]] = counts.get(res.data["outcome"], 0) + 1
            return res.data.get("entry") if isinstance(res.data.get("entry"), dict) else body
        if res.error_code in ("validation_error", "conflict", "invalid_memory", "memory_key_conflict"):
            counts["rejected"] = counts.get("rejected", 0) + 1  # une observation refusée n'arrête pas le lot
            return None
        raise GMError("The campaign memory is not available", reason=f"record_{res.error_code}"[:60])

    # ---------- résumés de fin de séance (lot 2) ----------

    async def _summaries(self, ctx: CallContext, game: GameSession, hub_id: str, known: list[dict[str, Any]], budget,
                         counts: dict[str, int]) -> None:
        """Résumé MJ (mémoire du hub, MJ seul) et résumé joueurs (vue joueurs seulement, MC-8), une fois chacun."""
        if self.memory is None:
            return
        key = f"{KEY_PREFIX}summary/session-{hub_id}"
        if not any(entry.get("key") == key for entry in known):
            text = await recap.gm_summary(self.llm, self.memory.context(game.id, "gm"), known, budget, lang=game.lang)
            title = "Résumé de la séance" if game.lang == "fr" else "Session summary"
            await self._record(ctx, {"key": key, "kind": "summary", "title": title, "text": text, "attitude": None,
                                     "subject_ref": None, "status": "closed", "scene_ref": None, "lang": game.lang,
                                     "session_id": hub_id}, counts)
        with Session(self.engine) as db:
            done = db.get(CampaignRecap, game.id) is not None
        public = self.memory.context(game.id, "player")
        if done or not (public.summary or public.lines):
            return
        text = await recap.player_recap(self.llm, public, budget, lang=game.lang)
        with Session(self.engine) as db:
            if db.get(CampaignRecap, game.id) is None:
                db.add(CampaignRecap(session_id=game.id, campaign_ref=game.campaign_ref, hub_session_id=hub_id,
                                     lang=game.lang, text=text))
                db.commit()
        counts["recap"] = 1

    def recap_for(self, campaign_ref: str, *, before: str | None = None) -> CampaignRecap | None:
        """Dernier résumé joueurs de la campagne, hors celui de la séance `before` (la séance en cours)."""
        with Session(self.engine) as db:
            q = select(CampaignRecap).where(CampaignRecap.campaign_ref == campaign_ref)
            if before is not None:
                q = q.where(CampaignRecap.session_id != before)
            row = db.exec(q.order_by(CampaignRecap.created_at.desc())).first()
            if row is not None:
                db.expunge(row)
            return row

    # ---------- passage ----------

    async def run(self, session_id: str, *, reason: str = "manual", final: bool = False, queued: bool = False
                  ) -> dict[str, Any]:
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        async with lock:  # un passage à la fois par session (le verrou reste : une entrée par session du processus)
            job = self._queued.pop(session_id, None) if queued else None
            if job is not None:  # demandes réunies pendant l'attente du verrou
                reason, final = job["reason"], job["final"]
            report = await self._run(session_id, reason, final)
            if job is not None and job["then_scene"] is not None:
                self._save(session_id, scene_ref=job["then_scene"])
        log_event("campaign_memory.pass", reason=report["outcome"], session_id=session_id, code=report.get("error"))
        return report

    async def _run(self, session_id: str, reason: str, final: bool) -> dict[str, Any]:
        with Session(self.engine) as db:
            game = db.get(GameSession, session_id)
            if game is None:
                raise GMError("Unknown session", reason="session_not_found")
            cursor = self.cursor(db, session_id)
            upto, scene_ref, scenario_ref, final_done = cursor.upto_seq, cursor.scene_ref, cursor.scenario_ref, cursor.final_done
            passes, failures = cursor.passes, cursor.failures
        report: dict[str, Any] = {"session_id": session_id, "reason": reason, "outcome": "unchanged", "counts": {},
                                  "batches": 0, "upto_seq": upto}
        hub_id = self.hub_session(session_id)
        if hub_id is None:
            return {**report, "outcome": "skipped", "error": "no_hub_session"}
        ctx = self._ctx(game)
        if final and not final_done and game.status != "closed":
            final = await self.hub_closed(ctx, hub_id)
        final = final and not final_done
        messages = self.pending(session_id, upto)
        if not messages and not final:
            return report
        cfg = self.settings
        sb = SessionBudget(Limits(cfg.memory_max_tokens, cfg.memory_max_tokens, cfg.memory_max_eur, cfg.memory_max_eur))
        budget = sb.open_turn()
        counts: dict[str, int] = {}
        try:
            planned = await self.planned(ctx, scenario_ref, hub_id)
            known = await self.known(ctx)
            batches, batch, size = [], [], 0
            for m in messages:
                line = f"{m.role}: {m.text}"
                if batch and size + len(line) > BATCH_CHARS:
                    batches.append(batch)
                    batch, size = [], 0
                batch.append((m.seq, line))
                size += len(line) + 1
            if batch:
                batches.append(batch)
            for chunk in batches[:MAX_BATCHES_PER_PASS]:
                observations = await observe(self.llm, [line for _, line in chunk], planned, known, budget, lang=game.lang,
                                             max_tokens=min(2500, cfg.memory_max_tokens // 4))
                for body in records(observations, planned, scene_ref=scene_ref, lang=game.lang):
                    entry = await self._record(ctx, origin({**body, "session_id": hub_id}, known), counts)
                    if entry is not None:
                        known.insert(0, entry)
                upto = chunk[-1][0]
                self._save(session_id, upto_seq=upto)
                report["batches"] += 1
            if final and len(batches) <= MAX_BATCHES_PER_PASS:
                visited = {e.get("subject_ref") for e in known if e.get("kind") == "place_visited" and not e.get("removed")}
                missed = {e["key"]: e for e in known if e.get("kind") == "place_missed" and isinstance(e.get("key"), str)
                          and e["key"].startswith(KEY_PREFIX)}
                for body in missed_places(planned, visited, missed, lang=game.lang):
                    await self._record(ctx, origin({**body, "session_id": hub_id}, known), counts)
                await self._summaries(ctx, game, hub_id, known, budget, counts)
                final_done = True
        except GMError as exc:
            error = exc.reason or exc.code
            self._save(session_id, passes=passes + 1, failures=failures + 1, last_outcome="failed", last_error=error,
                       counts=counts)
            return {**report, "outcome": "failed", "error": error, "counts": counts, "upto_seq": upto,
                    "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}
        finally:
            # Suivie à part : jamais imputée au plafond de la séance, que l'IA de mémoire ne doit pas pouvoir épuiser.
            self._spend(session_id, budget)
        written = sum(counts.get(k, 0) for k in ("created", "updated"))
        outcome = "recorded" if written else "unchanged"
        self._save(session_id, passes=passes + 1, failures=0, last_outcome=outcome, last_error=None, counts=counts,
                   final_done=final_done)
        return {**report, "outcome": outcome, "counts": counts, "upto_seq": upto, "final_done": final_done,
                "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}

    async def catch_up(self, *, limit: int = 20, idle_s: float = IDLE_S) -> list[dict[str, Any]]:
        """Rattrapage : séance close (session du MJ IA ou du hub) sans passage de fin de séance, transcription restée en
        attente (IA de mémoire indisponible pendant la partie, lot sous le seuil depuis plus de `idle_s`). Une séance en
        échec `MAX_FAILURES` fois de suite, ou sans message depuis `STALE_S`, n'est plus relancée."""
        candidates: list[tuple[GameSession, CampaignMemoryCursor, int, float]] = []
        with Session(self.engine) as db:
            for link in db.exec(select(TableLink)).all():
                game = db.get(GameSession, link.session_id)
                cursor = self.cursor(db, link.session_id)
                if game is None or cursor.final_done or cursor.failures >= MAX_FAILURES:
                    continue
                last = db.exec(select(MemoryMessage).where(MemoryMessage.session_id == game.id)
                               .order_by(MemoryMessage.seq.desc())).first()
                age = (utcnow() - _aware(last.created_at)).total_seconds() if last is not None else 0.0
                candidates.append((game, cursor, last.seq if last is not None else 0, age))
        reports = []
        for game, cursor, last, age in candidates:
            if len(reports) >= limit:
                break
            hub_id = self.hub_session(game.id)
            if game.status != "closed" and age >= STALE_S:
                continue  # abandonnée : le hub n'est plus interrogé
            closed = game.status == "closed" or (hub_id is not None and await self.hub_closed(self._ctx(game), hub_id))
            stale = last > cursor.upto_seq and (age >= idle_s or cursor.last_outcome == "failed")
            if closed or stale:
                reports.append(await self.run(game.id, reason="catch_up", final=closed))
        return reports

    async def sweep(self, *, interval: float, limit: int = 20) -> None:
        """Boucle du service (`GM_AGENTS_MEMORY_SWEEP_S`) : fins de séance et rattrapages sans aucune action du MJ."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self.catch_up(limit=limit)
            except Exception as exc:  # noqa: BLE001 - la boucle survit à un hub ou un modèle indisponible
                log_event("campaign_memory.pass", reason="sweep_failed", error_type=type(exc).__name__)
