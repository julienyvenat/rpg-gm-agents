"""Remplissage automatique de la mémoire de campagne du hub (CDC « Mémoire de campagne », lot 1 : MC-1 à MC-4, MC-6).

Le service relit la transcription d'une séance par lots, jamais à chaque message : celle du MJ IA (actions des joueurs,
narration et notes du MJ IA, `MemoryMessage`) ou, pour un MJ humain, le journal de la séance du hub (narrations,
messages, jets ; séance annoncée par la table, `MemoryJournalSession`). Relevé : pendant la partie dès qu'un volume de transcription attend
(`GM_AGENTS_MEMORY_BATCH_CHARS`), à chaque fin de scène annoncée par la table ou le MJ, et à la clôture de la séance.
Le passage de fin de séance ajoute les lieux prévus par le scénario mais ratés, puis rédige les deux résumés de la
séance (lot 2) : résumé MJ dans la mémoire du hub, résumé joueurs gardé ici pour la séance suivante (`recap_for`). Aucune
action du MJ n'est attendue.

Robustesse (CDC §7) : un passage tourne en tâche de fond, après le tour ; la partie n'attend jamais l'IA de mémoire. Un
échec (modèle, budget, hub) laisse le curseur où il était : les messages seront relevés au lot suivant, ou par la
boucle de rattrapage du service (`sweep`), à partir de la transcription conservée.

Transcription de la nuit (lot 5 de la saisie vocale, MC-21) : rpg-media transcrit la séance après coup, souvent bien après la
passe de fin de séance. Une passe « transcription », rattrapée par le balayage, relit alors la parole en plus du journal
(`transcription`) : mémoire et résumé MJ seulement, jamais le résumé joueurs (MC-8), une seule fois par séance.

Écriture : outil `record_memory` du hub, au nom du service gm-agents, clé stable par chose observée. Le hub ne réécrit
jamais une entrée corrigée par le MJ (`protected`, MC-6) ; ce service ne corrige ni ne retire jamais d'entrée.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from rpg_gm_agents.demo import is_demo
from rpg_gm_agents.agents import next_session, recap
from rpg_gm_agents.agents.memory_keeper import (KEY_PREFIX, MAX_PLANNED, Planned, codex_ref, missed_places,
                                                observe, records)
from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import (CampaignMemoryCursor, CampaignRecap, GameSession, MemoryJournalSession, MemoryMessage,
                              NextSessionPreparation, utcnow)
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import in_action, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from rpg_gm_agents.memory import MAX_WINDOW_CHARS, MemoryContext, clean
from rpg_gm_agents.notebook import NotebookWriter
from rpg_gm_agents.shared_world import SharedWorld
from rpg_gm_agents.table_dice import TableLink

BATCH_CHARS = 10_000  # un appel au modèle par tranche de transcription, jamais tronquée : découpée
MAX_BATCHES_PER_PASS = 6  # le reste attend le passage suivant
MAX_SCENES = 100
MAX_READ = 200  # entrées de mémoire relues par passage (le modèle voit les plus récentes, voir MAX_KNOWN)
PAGE = 50
OUTCOMES = ("created", "updated", "unchanged", "protected")
IDLE_S = 900.0  # transcription en attente depuis 15 min sans nouveau message : relevée par le rattrapage
STALE_S = 14 * 86400.0  # séance sans message depuis 14 jours : plus relue par le rattrapage (abandonnée)
STALE_RECHECK_S = 86400.0  # séance abandonnée : sa clôture est encore lue au hub, une fois par jour
# Séance calme (sans message ni annonce depuis IDLE_S) : sa clôture n'est relue au hub qu'une fois par HUB_RECHECK_S, le
# balayage par défaut. Une séance active l'est à chaque balayage. YVE-516 : la démo balaie toutes les 10 s, et des dizaines
# de séances restées ouvertes chargeaient le hub d'appels inutiles (ouverture des tables plus lente).
HUB_RECHECK_S = 120.0
MAX_FAILURES = 5  # échecs de suite : le rattrapage ne relance plus la séance (un nouveau tour, si)
MAX_JOURNAL = 2000  # entrées du journal du hub relues par passage (MJ humain)
TRANSCRIPT_RETRY_S = 3600.0  # transcription de la nuit : une vérification par heure et par séance au plus
TRANSCRIPT_WATCH_S = 10 * 86400.0  # rpg-media garde l'audio 7 jours : passé ce délai, la séance n'est plus interrogée
GM_LINES = ("narration", "effect")  # entrées du journal écrites par le MJ
PREPARED = ("prepared", "unchanged", "media_pending")  # scène préparée (un média en cours se termine par la file)


@dataclass
class Subject:
    """Séance dont la mémoire est relevée : session du MJ IA (transcription locale) ou séance d'un MJ humain (journal)."""
    id: str  # clé du curseur et du résumé : session du MJ IA, ou UUID de la séance du hub
    hub_id: str
    campaign_ref: str
    universe_ref: str
    edition_id: str
    lang: str
    closed: bool  # close côté gm-agents (la séance du hub, elle, est lue au hub)
    journal: bool


def _aware(value):
    from datetime import timezone
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)  # SQLite rend des dates naïves (UTC)


def _label(value: Any, lang: str) -> str | None:
    if isinstance(value, dict):  # nom localisé du codex {"text", "content_lang"}, ou bilingue {"fr", "en"}
        value = value.get("text") or value.get(lang) or value.get("fr") or value.get("en")
    return str(value)[:200] if isinstance(value, str) and value.strip() else None


def origin(body: dict[str, Any], known: list[dict[str, Any]]) -> dict[str, Any]:
    """MC-2 : une entrée déjà en mémoire garde sa séance et sa scène d'origine quand l'IA la met à jour."""
    entry = next((e for e in known if e.get("key") == body["key"]), None)
    if entry is None:
        return body
    first = str(entry.get("session_ref") or "").removeprefix("session/")
    return {**body, "session_id": first or body["session_id"], "scene_ref": entry.get("scene_ref") or body.get("scene_ref")}


def _tail(rows: list[str], limit: int) -> list[str]:
    """Les lignes les plus récentes qui tiennent dans `limit` caractères, dans l'ordre."""
    kept, size = [], 0
    for line in reversed(rows):
        if size + len(line) > limit:
            break
        kept.append(line)
        size += len(line)
    return list(reversed(kept))


def _preparation(row: NextSessionPreparation | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {"scenes": list(row.scenes), "done": row.done, "attempts": row.attempts, "last_error": row.last_error}


def _scene_ref(value: str | None) -> str | None:
    """Scène du codex (`codex:scene/<slug>`) ou, à défaut, titre de scène donné par la table (texte libre du hub)."""
    ref = codex_ref(value)
    if ref and ref.startswith("codex:scene/"):
        return ref
    return clean(value or "", 200) or None


class CampaignMemoryService:
    def __init__(self, *, engine, settings, llm, registry, memory=None, membership=None) -> None:
        self.engine, self.settings, self.llm, self.registry = engine, settings, llm, registry
        self.memory = memory  # SessionMemory : vues MJ et joueurs de la transcription, pour les résumés (lot 2)
        self.membership = membership  # rôle de l'auteur d'un message du journal (MJ humain)
        self._locks: dict[str, asyncio.Lock] = {}
        self._queued: dict[str, dict[str, Any]] = {}  # au plus un passage en attente du verrou par session
        self._tasks: set[asyncio.Task] = set()
        self._planned: dict[str, Planned] = {}  # scénario lu une fois par session et par processus
        self.prepare = None  # async (owners, lang) -> rapport de `PreparationService.run` (lot 5)
        self._preparing: set[str] = set()
        self._active: dict[str, float] = {}  # séance → dernière annonce (table, tour, fin de scène), horloge monotone
        self._hub_checked: dict[str, float] = {}  # séance calme → dernière lecture de sa clôture au hub
        self.notebook = NotebookWriter(engine=engine, settings=settings, llm=llm, registry=registry)  # carnet, lot 2
        self.world = SharedWorld(engine=engine, registry=registry, llm=llm)  # monde partagé (partage d'univers, lot 3)

    # ---------- état ----------

    def hub_session(self, session_id: str) -> str | None:
        """UUID de la session du hub : celle de la table liée (la table est ouverte pour une session du hub)."""
        with Session(self.engine) as db:
            link = db.get(TableLink, session_id)
            return str(link.table_session_id) if link else None

    def subject(self, session_id: str) -> Subject | None:
        with Session(self.engine) as db:
            game = db.get(GameSession, session_id)
            if game is not None:
                link = db.get(TableLink, session_id)
                if link is None:
                    return None  # partie hors hub : pas de mémoire de campagne
                return Subject(game.id, str(link.table_session_id), game.campaign_ref, game.universe_ref, game.edition_id,
                               game.lang, game.status == "closed", False)
            row = db.get(MemoryJournalSession, session_id)
            if row is None:
                return None
            return Subject(row.hub_session_id, row.hub_session_id, row.campaign_ref, row.universe_ref, row.edition_id,
                           row.lang, False, True)

    def register(self, hub_session_id: str, context: dict[str, Any], lang: str | None = None) -> None:
        """MJ humain : la table annonce la séance du hub ; sa mémoire sera relevée dans le journal (idempotent). Chaque
        annonce redate `created_at` : l'abandon (STALE_S) se compte depuis la dernière, pas depuis la première."""
        with Session(self.engine) as db:
            row = db.get(MemoryJournalSession, hub_session_id)
            if row is not None:
                row.created_at = utcnow()
                db.add(row)
                db.commit()
                return
            names = (context.get("session") or {}).get("names") or {}
            lang = lang or next((code for code in names if code in ("fr", "en")), "en")
            db.add(MemoryJournalSession(hub_session_id=hub_session_id, campaign_ref=context["campaign_ref"],
                                        universe_ref=context["universe_ref"], edition_id=context["edition_id"], lang=lang))
            db.commit()

    def cursor(self, db, session_id: str) -> CampaignMemoryCursor:
        row = db.get(CampaignMemoryCursor, session_id)
        return row if row is not None else CampaignMemoryCursor(session_id=session_id)

    def pending(self, session_id: str, after: int, *, final: bool = False) -> list[tuple[int, str, str]]:
        """Transcription du MJ IA après `after` : (rang, `rôle: texte`, visibilité all|gm). Le dernier tour, encore
        annulable par l'hôte (garde-fous GF-14), attend le tour suivant ou la clôture de la séance."""
        from rpg_gm_agents.table_guard import held_from
        held = None if final else held_from(self.engine, session_id)
        with Session(self.engine) as db:
            query = select(MemoryMessage).where(MemoryMessage.session_id == session_id, MemoryMessage.seq > after)
            if held is not None:
                query = query.where(MemoryMessage.seq < held)
            rows = db.exec(query.order_by(MemoryMessage.seq)).all()
            return [(m.seq, f"{m.role}: {m.text}", m.visibility) for m in rows]

    async def journal(self, ctx: CallContext, subject: Subject, after: int) -> list[tuple[int, str, str]]:
        """Journal de la séance du hub (MJ humain), vue MJ, après les `after` premières entrées. Mêmes lignes que la
        transcription du MJ IA : narration et effets du MJ, messages des joueurs, jets."""
        out: list[tuple[int, str, str]] = []
        roles: dict[str, str | None] = {}
        offset = after
        while len(out) < MAX_JOURNAL:
            res = await self.registry.call(ENGINE, "read_log", {"ident": subject.hub_id, "limit": 200, "offset": offset}, ctx)
            if not res.ok or not isinstance(res.data, dict):
                raise GMError("The session log is not available", reason=f"journal_{res.error_code}"[:60])
            items = [item for item in res.data.get("items", []) if isinstance(item, dict)]
            for item in items:
                offset += 1
                text = clean(str(item.get("text") or ""))
                if not text:
                    continue
                kind = item.get("type")
                if kind in GM_LINES:
                    role = "gm"
                elif kind == "message":
                    actor = (item.get("data") or {}).get("actor_sub")
                    if isinstance(actor, str) and actor not in roles and self.membership is not None:
                        roles[actor] = await self.membership.role(actor, subject.campaign_ref)
                    role = "gm" if roles.get(actor) == "gm" else "player"
                else:
                    role = str(kind or "event")[:20]  # jet, etc.
                out.append((offset, f"{role}: {text}", "all" if item.get("visibility") == "public" else "gm"))
            if len(items) < 200 or offset >= int(res.data.get("total") or 0):
                break
        return out

    def status(self, session_id: str) -> dict[str, Any]:
        """État du relevé pour le MJ (jamais le contenu de la mémoire, qui vit dans le hub). MJ humain : le nombre de
        messages en attente n'est connu qu'au hub (`null`)."""
        journal = self.subject(session_id)
        journal = journal is not None and journal.journal
        with Session(self.engine) as db:
            row = self.cursor(db, session_id)
            last = db.exec(select(func.max(MemoryMessage.seq)).where(MemoryMessage.session_id == session_id)).one() or 0
            return {"session_id": session_id, "upto_seq": row.upto_seq,
                    "pending_messages": None if journal else max(0, last - row.upto_seq),
                    "scene_ref": row.scene_ref, "scenario_ref": row.scenario_ref, "final_done": row.final_done,
                    "passes": row.passes, "last_outcome": row.last_outcome, "last_error": row.last_error,
                    "failures": row.failures, "spent_tokens": row.spent_tokens, "spent_eur": round(row.spent_eur, 6),
                    "counts": dict(row.counts or {}), "running": self._locks.get(session_id, asyncio.Lock()).locked(),
                    "updated_at": row.updated_at, "next_session_preparation": _preparation(db.get(NextSessionPreparation,
                                                                                                    session_id))}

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
                if key == "counts" and "transcript" in (row.counts or {}):
                    value = {**value, "transcript": row.counts["transcript"]}  # marqueur de la passe transcription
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
        self._active[session_id] = time.monotonic()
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
        self._spawn(loop, self._background(session_id))
        return True

    def _spawn(self, loop, coro) -> None:
        task = loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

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

    def _ctx(self, subject: Subject) -> CallContext:
        return CallContext(view="gm", session_id=subject.id, turn_id=f"memory-{uuid.uuid4()}",
                           campaign_ref=subject.campaign_ref, universe_ref=subject.universe_ref,
                           edition_id=subject.edition_id, lang=subject.lang)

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
                                   "location_id": location if isinstance(location, str) else None,
                                   "npc_ids": [n for n in npcs if isinstance(n, str) and n.startswith("npc/")]})
            if isinstance(location, str) and location.startswith("location/") and location not in place_ids:
                place_ids[location] = (index, scene["id"])
            npc_ids.extend(n for n in npcs if isinstance(n, str) and n.startswith("npc/") and n not in npc_ids)
        for location, (order, scene_id) in list(place_ids.items())[:MAX_PLANNED]:
            res = await self.registry.call(ENGINE, "get_location", {"location_id": location}, ctx)
            found = (res.data or {}).get("location") if res.ok and isinstance(res.data, dict) else None  # {location, relations}
            name = _label(found.get("name"), ctx.lang) if isinstance(found, dict) else None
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

    async def views(self, ctx: CallContext, subject: Subject) -> tuple[MemoryContext, MemoryContext] | None:
        """Vues MJ et joueurs de toute la séance, pour les résumés. Joueurs : seulement ce qui a été public (MC-8)."""
        if not subject.journal:
            if self.memory is None:
                return None
            return self.memory.context(subject.id, "gm"), self.memory.context(subject.id, "player")
        res = await self.registry.call(ENGINE, "read_log", {"ident": subject.hub_id, "limit": 1, "offset": 0}, ctx)
        total = int(res.data.get("total") or 0) if res.ok and isinstance(res.data, dict) else 0
        lines = await self.journal(ctx, subject, max(0, total - MAX_JOURNAL))  # la fin de la séance, pas son début

        def window(rows: list[str]) -> list[str]:
            kept, size = [], 0
            for line in reversed(rows):  # les plus récents d'abord, comme la fenêtre du MJ IA
                if size + len(line) > MAX_WINDOW_CHARS:
                    break
                kept.append(line)
                size += len(line)
            return list(reversed(kept))
        return (MemoryContext("", window([line for _, line, _ in lines])),
                MemoryContext("", window([line for _, line, visibility in lines if visibility == "all"])))

    async def _summaries(self, ctx: CallContext, subject: Subject, known: list[dict[str, Any]], budget,
                         counts: dict[str, int]) -> None:
        """Résumé MJ (mémoire du hub, MJ seul) et résumé joueurs (vue joueurs seulement, MC-8), une fois chacun."""
        key = f"{KEY_PREFIX}summary/session-{subject.hub_id}"
        with Session(self.engine) as db:
            done = db.get(CampaignRecap, subject.id) is not None
        summarized = any(entry.get("key") == key for entry in known)
        if summarized and done:
            return
        views = await self.views(ctx, subject)
        if views is None:
            return
        gm_view, public = views
        if not summarized and (gm_view.summary or gm_view.lines):
            text = await recap.gm_summary(self.llm, gm_view, known, budget, lang=subject.lang)
            title = "Résumé de la séance" if subject.lang == "fr" else "Session summary"
            await self._record(ctx, {"key": key, "kind": "summary", "title": title, "text": text, "attitude": None,
                                     "subject_ref": None, "status": "closed", "scene_ref": None, "lang": subject.lang,
                                     "session_id": subject.hub_id}, counts)
        if done or not (public.summary or public.lines):
            return
        text = await recap.player_recap(self.llm, public, budget, lang=subject.lang)
        with Session(self.engine) as db:
            if db.get(CampaignRecap, subject.id) is None:
                db.add(CampaignRecap(session_id=subject.id, campaign_ref=subject.campaign_ref,
                                     hub_session_id=subject.hub_id, lang=subject.lang, text=text))
                db.commit()
        counts["recap"] = 1

    # ---------- entre deux séances (lot 5) ----------

    async def _next_session(self, ctx: CallContext, subject: Subject, known: list[dict[str, Any]], planned: Planned,
                            visited: set[str], budget, counts: dict[str, int]) -> None:
        """Pistes ouvertes et lieux ratés proposés au MJ (MC-17), une fois par séance ; puis les scènes qui vont
        probablement servir sont retenues pour la préparation d'avance (MC-18), lancée après le passage
        (`prepare_next`). Un échec du modèle ne bloque pas la mémoire : la liste est écrite sans propositions."""
        items = next_session.open_items(known)
        if not any(entry.get("key") == next_session.key(subject.hub_id) for entry in known):
            proposals: dict[str, str] = {}
            if items:
                try:
                    proposals = await next_session.ideas(self.llm, items, budget, lang=subject.lang)
                except GMError as exc:  # la liste reste utile sans les propositions
                    log_event("campaign_memory.next_session", reason="ideas_failed", session_id=subject.id,
                              code=exc.reason or exc.code)
            entry = next_session.entry(items, proposals, subject.hub_id, lang=subject.lang)
            if await self._record(ctx, entry, counts) is None:
                log_event("campaign_memory.next_session", reason="entry_rejected", session_id=subject.id)
        scenes = next_session.likely_scenes(items, planned, visited)
        with Session(self.engine) as db:
            if scenes and db.get(NextSessionPreparation, subject.id) is None:
                db.add(NextSessionPreparation(session_id=subject.id, scenes=scenes,
                                              universe_id=subject.universe_ref.removeprefix("codex:")))
                db.commit()

    async def _world_events(self, ctx: CallContext, subject: Subject, known: list[dict[str, Any]], budget,
                            counts: dict[str, int]) -> None:
        """Monde partagé (partage d'univers, lot 3, PU-9) : les faits de la séance qui changent le monde de tous sont
        proposés au MJ de la campagne, qui seul les rend officiels. Un échec n'arrête jamais la mémoire."""
        try:
            proposed = await self.world.propose(ctx, subject.hub_id, known, budget, lang=subject.lang)
        except GMError as exc:
            log_event("campaign_memory.world_events", reason="failed", session_id=subject.id, code=exc.reason or exc.code)
            return
        if proposed:
            counts["world_events"] = proposed

    async def prepare_next(self, session_id: str) -> None:
        """Préparation d'avance des scènes retenues (MC-18), hors du verrou de la mémoire, dans la langue de la
        préparation (le contenu préparé est celui de l'univers de base, commun à toutes les campagnes). Une scène en
        échec reste en attente : le rattrapage la reprend, `MAX_FAILURES` fois au plus."""
        if self.prepare is None or session_id in self._preparing:
            return
        with Session(self.engine) as db:
            row = db.get(NextSessionPreparation, session_id)
            if row is None or row.done:
                return
            owners = [(row.universe_id, scene) for scene in row.scenes]
        self._preparing.add(session_id)
        try:
            try:
                report = await self.prepare(owners, self.settings.preparer_lang)
                failed = [r for r in report["results"] if r.get("outcome") not in PREPARED]
                left = [r["owner_id"] for r in failed]
                error = next((str(r.get("error") or r.get("outcome")) for r in failed), None)
            except Exception as exc:  # noqa: BLE001 - codex ou modèle indisponible : repris par le rattrapage
                left, error = [owner for _, owner in owners], type(exc).__name__
            with Session(self.engine) as db:
                row = db.get(NextSessionPreparation, session_id)
                row.scenes, row.done, row.last_error, row.updated_at = left, not left, error, utcnow()
                row.attempts += 1 if left else 0
                db.add(row)
                db.commit()
            if left:
                log_event("campaign_memory.next_session", reason="prepare_failed", session_id=session_id, code=error)
        finally:
            self._preparing.discard(session_id)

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

    # ---------- transcription de la nuit (MC-21) ----------

    async def transcript_lines(self, ctx: CallContext, subject: Subject, transcript: dict[str, Any]) -> list[str]:
        """Lignes `rôle: qui parle: texte` de la transcription de rpg-media (rôle relu au hub : gm ou player)."""
        roles: dict[str, str | None] = {}
        out: list[str] = []
        for item in transcript.get("lines") or []:
            text = clean(str(item.get("text") or "")) if isinstance(item, dict) else ""
            if not text:
                continue
            sub, who = item.get("speaker_sub"), clean(str(item.get("speaker") or item.get("speaker_sub") or "?"), 80)
            if isinstance(sub, str) and sub not in roles and self.membership is not None:
                roles[sub] = await self.membership.role(sub, subject.campaign_ref)
            out.append(f"{'gm' if roles.get(sub) == 'gm' else 'player'}: {who}: {text}")
        return out

    def _transcript_mark(self, session_id: str, **changes) -> None:
        """Marqueur de la passe, gardé dans `counts` du curseur (`transcript`) : première et dernière vérification, lignes
        déjà relevées, `done`, échecs. Jamais le texte de la transcription."""
        with Session(self.engine) as db:
            row = self.cursor(db, session_id)
            now = utcnow().isoformat()
            mark = {"created_at": now, "upto_line": 0, "done": False, "failures": 0, **(row.counts or {}).get("transcript", {}),
                    **changes, "checked_at": now}
            row.counts = {**(row.counts or {}), "transcript": mark}
            db.add(row)
            db.commit()

    async def transcription(self, session_id: str) -> dict[str, Any] | None:
        """Passe « transcription » d'une séance dont la passe de fin est faite : rien (`None`) tant que rpg-media n'a pas
        fini de transcrire (`not_found`, `pending`, panne : on réessaiera au balayage suivant) ; sinon la parole sert à la
        mémoire (mêmes clés : une entrée corrigée par le MJ reste protégée, MC-6) puis au résumé MJ. Jamais au résumé
        joueurs (MC-8). Reprise là où elle en était si le modèle échoue ; le texte n'est jamais journalisé."""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            report = await self._transcription(session_id)
        if report is not None:
            log_event("campaign_memory.transcript", reason=report["outcome"], session_id=session_id,
                      code=report.get("error"))
        return report

    async def _transcription(self, session_id: str) -> dict[str, Any] | None:
        subject = self.subject(session_id)
        with Session(self.engine) as db:
            cursor = self.cursor(db, session_id)
            mark = (cursor.counts or {}).get("transcript") or {}
            if subject is None or not cursor.final_done or mark.get("done"):
                return None
            scenario_ref, start, failures = cursor.scenario_ref, mark.get("upto_line", 0), mark.get("failures", 0)
        ctx = self._ctx(subject)
        try:
            res = await self.registry.call(ENGINE, "get_session_transcript", {"session_ref": f"hub:session/{subject.hub_id}"}, ctx)
            transcript = res.data.get("transcript") if res.ok and isinstance(res.data, dict) else None
            if not isinstance(transcript, dict) or res.data.get("status") != "done":
                self._transcript_mark(session_id)  # `not_found`, `pending`, panne de rpg-media : au balayage suivant
                return None
            lines = await self.transcript_lines(ctx, subject, transcript)
        except GMError as exc:  # rpg-media ou hub injoignable : la mémoire reste celle du journal
            self._transcript_mark(session_id)
            log_event("campaign_memory.transcript", reason="unavailable", session_id=session_id, code=exc.reason or exc.code)
            return None
        report: dict[str, Any] = {"session_id": session_id, "reason": "transcript", "outcome": "unchanged", "counts": {},
                                  "batches": 0, "lines": len(lines)}
        cfg = self.settings
        sb = SessionBudget(Limits(cfg.memory_max_tokens, cfg.memory_max_tokens, cfg.memory_max_eur, cfg.memory_max_eur),
                           demo=is_demo(self.engine, ctx.campaign_ref))
        budget, counts = sb.open_turn(), report["counts"]
        try:
            if lines[start:]:
                planned = await self.planned(ctx, scenario_ref, subject.hub_id)
                known = await self.known(ctx)
                batches: list[list[str]] = []
                batch: list[str] = []
                size = 0
                for line in lines[start:]:
                    if batch and size + len(line) > BATCH_CHARS:
                        batches.append(batch)
                        batch, size = [], 0
                    batch.append(line)
                    size += len(line) + 1
                if batch:
                    batches.append(batch)
                for chunk in batches[:MAX_BATCHES_PER_PASS]:
                    observations = await observe(self.llm, chunk, planned, known, budget, lang=subject.lang,
                                                 max_tokens=min(2500, cfg.memory_max_tokens // 4))
                    for body in records(observations, planned, scene_ref=None, lang=subject.lang):
                        entry = await self._record(ctx, origin({**body, "session_id": subject.hub_id}, known), counts)
                        if entry is not None:
                            known.insert(0, entry)
                    start += len(chunk)
                    self._transcript_mark(session_id, upto_line=start)
                    report["batches"] += 1
                if len(batches) > MAX_BATCHES_PER_PASS:
                    return {**report, "outcome": "partial"}  # le reste au balayage suivant
                await self._voice_summary(ctx, subject, known, lines, budget, counts)
            self._transcript_mark(session_id, done=True, failures=0, last_error=None)
        except GMError as exc:
            error = exc.reason or exc.code
            self._transcript_mark(session_id, failures=failures + 1, last_error=error)
            return {**report, "outcome": "failed", "error": error}
        finally:
            self._spend(session_id, budget)  # suivie à part, comme les autres passes de la mémoire
        written = sum(counts.get(k, 0) for k in ("created", "updated"))
        return {**report, "outcome": "recorded" if written else "unchanged"}

    async def _voice_summary(self, ctx: CallContext, subject: Subject, known: list[dict[str, Any]], lines: list[str],
                             budget, counts: dict[str, int]) -> None:
        """Résumé MJ refait avec la parole de la séance (même clé : le hub le met à jour, ou le garde s'il est corrigé)."""
        views = await self.views(ctx, subject)
        gm_view = views[0] if views is not None else MemoryContext("", [])
        text = await recap.gm_summary(self.llm, gm_view, known, budget, lang=subject.lang,
                                      voice=_tail(lines, MAX_WINDOW_CHARS))
        title = "Résumé de la séance" if subject.lang == "fr" else "Session summary"
        await self._record(ctx, {"key": f"{KEY_PREFIX}summary/session-{subject.hub_id}", "kind": "summary", "title": title,
                                 "text": text, "attitude": None, "subject_ref": None, "status": "closed", "scene_ref": None,
                                 "lang": subject.lang, "session_id": subject.hub_id}, counts)

    def transcript_candidates(self, retry_s: float) -> list[str]:
        """Séances à fin de séance faite, dont la transcription de la nuit n'a pas encore servi : vérifiées au plus une fois
        par `retry_s`, abandonnées `TRANSCRIPT_WATCH_S` après leur première vérification (ou leur fin de séance)."""
        now, out = utcnow(), []
        with Session(self.engine) as db:
            for cursor in db.exec(select(CampaignMemoryCursor).where(CampaignMemoryCursor.final_done == True)).all():  # noqa: E712
                mark = (cursor.counts or {}).get("transcript")
                if mark is None:
                    if (now - _aware(cursor.updated_at)).total_seconds() < TRANSCRIPT_WATCH_S:
                        out.append(cursor.session_id)
                    continue
                age, since = (_aware(datetime.fromisoformat(mark[k])) for k in ("created_at", "checked_at"))
                if (not mark["done"] and mark["failures"] < MAX_FAILURES and (now - age).total_seconds() < TRANSCRIPT_WATCH_S
                        and (now - since).total_seconds() >= retry_s):
                    out.append(cursor.session_id)
        return out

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
        if report.get("final_done"):
            self._spawn(asyncio.get_running_loop(), self.prepare_next(session_id))  # jamais sous le verrou (MC-18)
        return report

    async def _run(self, session_id: str, reason: str, final: bool) -> dict[str, Any]:
        subject = self.subject(session_id)
        with Session(self.engine) as db:
            if subject is None and db.get(GameSession, session_id) is None:
                raise GMError("Unknown session", reason="session_not_found")
            cursor = self.cursor(db, session_id)
            upto, scene_ref, scenario_ref, final_done = cursor.upto_seq, cursor.scene_ref, cursor.scenario_ref, cursor.final_done
            passes, failures = cursor.passes, cursor.failures
        report: dict[str, Any] = {"session_id": session_id, "reason": reason, "outcome": "unchanged", "counts": {},
                                  "batches": 0, "upto_seq": upto}
        if subject is None:
            return {**report, "outcome": "skipped", "error": "no_hub_session"}
        hub_id = subject.hub_id
        ctx = self._ctx(subject)
        if final and not final_done and not subject.closed:
            final = await self.hub_closed(ctx, hub_id)
        final = final and not final_done
        try:
            messages = (await self.journal(ctx, subject, upto) if subject.journal else
                        self.pending(session_id, upto, final=final))
        except GMError as exc:
            error = exc.reason or exc.code
            self._save(session_id, passes=passes + 1, failures=failures + 1, last_outcome="failed", last_error=error)
            return {**report, "outcome": "failed", "error": error}
        if not messages and not final:
            if subject.journal:
                self._save(session_id)  # relu : le rattrapage attend `idle_s` avant de relire le journal
            return report
        cfg = self.settings
        sb = SessionBudget(Limits(cfg.memory_max_tokens, cfg.memory_max_tokens, cfg.memory_max_eur, cfg.memory_max_eur),
                           demo=is_demo(self.engine, ctx.campaign_ref))
        budget = sb.open_turn()
        counts: dict[str, int] = {}
        notebook = None
        try:
            planned = await self.planned(ctx, scenario_ref, hub_id)
            known = await self.known(ctx)
            notebook = await self.notebook.start(ctx, session_id, hub_id, planned, sb) if messages else None  # None : aucun PJ présent
            batches, batch, size = [], [], 0
            for seq, line, visibility in messages:
                if batch and size + len(line) > BATCH_CHARS:
                    batches.append(batch)
                    batch, size = [], 0
                batch.append((seq, line, visibility))
                size += len(line) + 1
            if batch:
                batches.append(batch)
            for chunk in batches[:MAX_BATCHES_PER_PASS]:
                observations = await observe(self.llm, [line for _, line, _ in chunk], planned, known, budget,
                                             lang=subject.lang, max_tokens=min(2500, cfg.memory_max_tokens // 4))
                for body in records(observations, planned, scene_ref=scene_ref, lang=subject.lang):
                    entry = await self._record(ctx, origin({**body, "session_id": hub_id}, known), counts)
                    if entry is not None:
                        known.insert(0, entry)
                if notebook is not None:  # carnet du joueur : seulement ce que les joueurs ont vu ou entendu
                    await self.notebook.write(notebook, [line for _, line, seen in chunk if seen == "all"],
                                              lang=subject.lang)
                upto = chunk[-1][0]
                self._save(session_id, upto_seq=upto)
                report["batches"] += 1
            if final and len(batches) <= MAX_BATCHES_PER_PASS:
                visited = {e.get("subject_ref") for e in known if e.get("kind") == "place_visited" and not e.get("removed")}
                missed = {e["key"]: e for e in known if e.get("kind") == "place_missed" and isinstance(e.get("key"), str)
                          and e["key"].startswith(KEY_PREFIX)}
                for body in missed_places(planned, visited, missed, lang=subject.lang):
                    entry = await self._record(ctx, origin({**body, "session_id": hub_id}, known), counts)
                    if entry is not None:
                        known.insert(0, entry)
                await self._summaries(ctx, subject, known, budget, counts)
                await self._next_session(ctx, subject, known, planned, visited, budget, counts)
                await self._world_events(ctx, subject, known, budget, counts)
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
            for turn in notebook.spent if notebook is not None else ():
                self._spend(session_id, turn)
        for key, value in (notebook.counts.items() if notebook is not None else ()):
            counts[f"notebook_{key}"] = value  # carnets : entrées écrites, refusées, lots en échec
        written = sum(counts.get(k, 0) for k in ("created", "updated"))
        outcome = "recorded" if written else "unchanged"
        self._save(session_id, passes=passes + 1, failures=0, last_outcome=outcome, last_error=None, counts=counts,
                   final_done=final_done)
        return {**report, "outcome": outcome, "counts": counts, "upto_seq": upto, "final_done": final_done,
                "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}

    @in_action  # passage périodique sans action d'origine : son propre request_id
    async def catch_up(self, *, limit: int = 20, idle_s: float = IDLE_S, transcript_s: float = TRANSCRIPT_RETRY_S
                       ) -> list[dict[str, Any]]:
        """Rattrapage : séance close (session du MJ IA ou du hub) sans passage de fin de séance, transcription restée en
        attente (IA de mémoire indisponible pendant la partie, lot sous le seuil depuis plus de `idle_s`). Une séance en
        échec `MAX_FAILURES` fois de suite n'est plus relancée ; sans message depuis `STALE_S`, seule sa clôture est encore lue
        (une fois par `STALE_RECHECK_S`)."""
        # (séance, curseur, en attente, âge du dernier passage ou message, âge pour l'abandon, MJ IA : âge d'activité)
        candidates: list[tuple[str, CampaignMemoryCursor, bool, float, float, float | None]] = []
        with Session(self.engine) as db:
            for link in db.exec(select(TableLink)).all():
                game = db.get(GameSession, link.session_id)
                cursor = self.cursor(db, link.session_id)
                if game is None or cursor.final_done or cursor.failures >= MAX_FAILURES:
                    continue
                last = db.exec(select(MemoryMessage).where(MemoryMessage.session_id == game.id)
                               .order_by(MemoryMessage.seq.desc())).first()
                # Sans message : l'âge court depuis l'ouverture (avant : 0, jamais calme ni abandonnée).
                age = (utcnow() - _aware(last.created_at if last is not None else game.created_at)).total_seconds()
                candidates.append((game.id, cursor, last is not None and last.seq > cursor.upto_seq, age, age, age))
            # MJ humain : le journal n'est lu qu'au hub ; relu quand le dernier passage date de plus de `idle_s`.
            for row in db.exec(select(MemoryJournalSession)).all():
                cursor = self.cursor(db, row.hub_session_id)
                if cursor.final_done or cursor.failures >= MAX_FAILURES:
                    continue
                seen = cursor.updated_at if db.get(CampaignMemoryCursor, row.hub_session_id) else row.created_at
                # Chaque relecture du journal date le curseur : l'abandon se compte depuis la dernière annonce de la table.
                candidates.append((row.hub_session_id, cursor, True, (utcnow() - _aware(seen)).total_seconds(),
                                   (utcnow() - _aware(row.created_at)).total_seconds(), None))
        reports = []
        for session_id, cursor, waiting, age, abandon, activity in candidates:
            if len(reports) >= limit:
                break
            subject = self.subject(session_id)
            if subject is None:
                continue
            # Abandonnée : plus de relecture du journal, mais la clôture reste lue (passage final, même après 14 jours).
            abandoned = abandon >= STALE_S
            closed = subject.closed or await self.closed_at_hub(subject, activity, abandoned)
            stale = not abandoned and waiting and (age >= idle_s or cursor.last_outcome == "failed")
            if closed or stale:
                reports.append(await self.run(session_id, reason="catch_up", final=closed))
        with Session(self.engine) as db:  # préparations d'avance en échec (lot 5)
            waiting = db.exec(select(NextSessionPreparation.session_id).where(
                NextSessionPreparation.done == False, NextSessionPreparation.attempts < MAX_FAILURES)).all()  # noqa: E712
        for session_id in waiting[:limit]:
            await self.prepare_next(session_id)
        for session_id in self.transcript_candidates(transcript_s)[:limit]:  # en dernier : ne retarde aucune passe de fin
            report = await self.transcription(session_id)
            if report is not None:
                reports.append(report)
        return reports

    async def closed_at_hub(self, subject: Subject, age: float | None, abandoned: bool = False) -> bool:
        """Clôture lue au hub à chaque balayage pour une séance active (message de moins de IDLE_S pour le MJ IA, annonce
        de la table dans ce processus pour un MJ humain), au plus une fois par HUB_RECHECK_S pour une séance calme et
        par STALE_RECHECK_S pour une séance abandonnée."""
        now = time.monotonic()
        every = STALE_RECHECK_S if abandoned else HUB_RECHECK_S
        active = age < IDLE_S if age is not None else now - self._active.get(subject.id, -IDLE_S - 1) < IDLE_S
        if not active and now - self._hub_checked.get(subject.id, -every - 1) < every:
            return False
        self._hub_checked[subject.id] = now
        return await self.hub_closed(self._ctx(subject), subject.hub_id)

    async def sweep(self, *, interval: float, limit: int = 20) -> None:
        """Boucle du service (`GM_AGENTS_MEMORY_SWEEP_S`) : fins de séance et rattrapages sans aucune action du MJ."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self.catch_up(limit=limit)
            except Exception as exc:  # noqa: BLE001 - la boucle survit à un hub ou un modèle indisponible
                log_event("campaign_memory.pass", reason="sweep_failed", error_type=type(exc).__name__)
