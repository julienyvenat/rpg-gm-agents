"""Orchestration d'un tour : routeur → arbitre → effets → narrateur → mémoire, événements persistés et diffusés.

Un tour s'exécute dans une tâche indépendante du client SSE : une déconnexion n'interrompt jamais un tour en cours
(les effets déjà appliqués restent cohérents avec le journal). Un seul tour actif par session.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from rpg_gm_agents.agents.arbiter import Arbiter, ArbiterRequest
from rpg_gm_agents.agents.effects import apply_effects
from rpg_gm_agents.agents.models import Event
from rpg_gm_agents.agents.narrator import Narrator, NarrationRequest
from rpg_gm_agents.agents.router import classify
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import GameSession, Turn, TurnEvent, utcnow
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import BudgetExceeded, Conflict, GMError, NotFound
from rpg_gm_agents.llm.budget import SessionBudget, SessionBudgets
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolRegistry
from rpg_gm_agents.memory import SessionMemory

CHAR_REF = re.compile(r"(?:characters:)?character/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")
_DONE = object()


def character_id(ref: str) -> str | None:
    m = CHAR_REF.fullmatch(ref or "")
    return m.group(1) if m else None


@dataclass
class TurnRequest:
    session_id: str
    actor_ref: str
    actor_name: str
    text: str
    lang: str
    mode: str  # ai_gm | human_gm
    operation_id: str
    request_id: str


@dataclass
class StoredEvent:
    seq: int
    event: str
    visibility: str
    data: dict[str, Any]

    def sse(self) -> str:
        return f"id: {self.seq}\nevent: {self.event}\ndata: {json.dumps(self.data, ensure_ascii=False)}\n\n"


def visible_to(ev: StoredEvent, viewer_role: str) -> bool:
    """Le MJ de la campagne voit tout ; un joueur ne voit que `visibility=all`."""
    return viewer_role == "gm" or ev.visibility == "all"


class TurnService:
    def __init__(self, *, engine, settings: Settings, llm: LLMClient, registry: ToolRegistry, memory: SessionMemory,
                 arbiter: Arbiter, narrator: Narrator, media=None, budgets: SessionBudgets | None = None, dice_factory=None):
        self.engine, self.settings, self.llm, self.registry = engine, settings, llm, registry
        self.memory, self.arbiter, self.narrator = memory, arbiter, narrator
        self.dice_factory = dice_factory
        self.media = media  # MediaDirector | None : jamais attendu par le tour
        self.budgets = budgets or SessionBudgets()
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()

    # ---------- lecture ----------
    def events(self, session_id: str, turn_id: str, viewer_role: str) -> list[StoredEvent]:
        with Session(self.engine) as s:
            turn = s.get(Turn, turn_id)
            if turn is None or turn.session_id != session_id:
                raise NotFound("Not found")
            rows = s.exec(select(TurnEvent).where(TurnEvent.turn_id == turn_id).order_by(TurnEvent.seq)).all()
        return [e for e in (StoredEvent(r.seq, r.event, r.visibility, r.data) for r in rows) if visible_to(e, viewer_role)]

    # ---------- exécution ----------
    async def start(self, req: TurnRequest, viewer_role: str) -> AsyncIterator[StoredEvent]:
        """Valide, réserve le tour (verrou + idempotence) puis lance la tâche ; retourne le flux filtré pour `viewer_role`."""
        with Session(self.engine) as s:
            sess = s.get(GameSession, req.session_id)
            if sess is None:
                raise NotFound("Not found")
            if sess.status != "open":
                raise Conflict("Session is closed", reason="session_closed")
            existing = s.exec(select(Turn).where(Turn.session_id == req.session_id,
                                                 Turn.operation_id == req.operation_id)).first()
            actor = character_id(req.actor_ref)
            if actor is None or actor not in sess.character_ids:
                raise NotFound("Not found")
            if existing is not None:
                if existing.actor_ref != req.actor_ref or existing.input_hash != _hash(req.text):
                    raise Conflict("operation_id reused with a different request", reason="operation_conflict")
                if existing.status == "running":
                    raise Conflict("Turn in progress", reason="turn_in_progress")
                replay = existing.id
            else:
                replay = None
        if replay:
            return self._replay(req.session_id, replay, viewer_role)
        lock = self._locks.setdefault(req.session_id, asyncio.Lock())
        if lock.locked():
            raise Conflict("Turn in progress", reason="turn_in_progress")
        await lock.acquire()
        try:
            turn_id, seq = self._create_turn(req)
        except BaseException:
            lock.release()
            raise
        queue: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(self._run(req, turn_id, seq, queue, lock))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return self._stream(queue, viewer_role)

    async def _replay(self, session_id, turn_id, viewer_role):
        for ev in self.events(session_id, turn_id, viewer_role):
            yield ev

    async def _stream(self, queue, viewer_role):
        while True:
            item = await queue.get()
            if item is _DONE:
                return
            if visible_to(item, viewer_role):
                yield item

    def _create_turn(self, req: TurnRequest) -> tuple[str, int]:
        for _ in range(5):
            try:
                with Session(self.engine) as s:
                    seq = (s.exec(select(func.max(Turn.seq)).where(Turn.session_id == req.session_id)).one() or 0) + 1
                    t = Turn(session_id=req.session_id, seq=seq, operation_id=req.operation_id, actor_ref=req.actor_ref,
                             input_hash=_hash(req.text))
                    s.add(t)
                    s.commit()
                    return t.id, seq
            except IntegrityError:
                with Session(self.engine) as s:  # même operation_id en course : l'autre requête a gagné
                    if s.exec(select(Turn).where(Turn.session_id == req.session_id,
                                                 Turn.operation_id == req.operation_id)).first():
                        raise Conflict("Turn in progress", reason="turn_in_progress") from None
        raise Conflict("Could not allocate a turn", reason="turn_in_progress")

    def _emit(self, turn_id: str, queue: asyncio.Queue, counter: list[int], ev: Event, force_visibility: str | None = None) -> None:
        counter[0] += 1
        vis = force_visibility or ev.visibility
        with Session(self.engine) as s:
            s.add(TurnEvent(turn_id=turn_id, seq=counter[0], event=ev.event, visibility=vis, data=ev.data))
            s.commit()
        queue.put_nowait(StoredEvent(counter[0], ev.event, vis, ev.data))

    async def _run(self, req: TurnRequest, turn_id: str, seq: int, queue: asyncio.Queue, lock: asyncio.Lock) -> None:
        """Corps d'un tour. Quoi qu'il arrive, le flux est terminé et le verrou relâché (chaque étape finale est isolée)."""
        t0 = time.monotonic()
        counter = [0]
        human = req.mode == "human_gm"
        state: dict[str, Any] = {"status": "failed", "intent": None, "sb": None, "budget": None, "media": None}

        def emit(ev: Event) -> None:
            # mode MJ humain : tout le contenu du tour est réservé au MJ (propositions à relire avant partage)
            self._emit(turn_id, queue, counter, ev, "gm" if human and ev.event not in ("turn.started", "turn.completed") else None)

        ctx_holder: dict[str, Any] = {}
        limits_holder: dict[str, Any] = {}
        try:
            with Session(self.engine) as s:
                sess = s.get(GameSession, req.session_id)
                limits = Limits(self.settings.limits.max_tokens_per_turn, sess.budget_tokens,
                                self.settings.limits.max_eur_per_turn, sess.budget_eur)
                sb = self.budgets.get(req.session_id, limits, sess.spent_tokens, sess.spent_eur)
                data = dict(campaign=sess.campaign_ref, universe=sess.universe_ref, edition=sess.edition_id,
                            seed=sess.seed, pcs=list(sess.character_ids), names=dict(sess.character_names))
            limits_holder["limits"] = limits
            budget = sb.open_turn()
            state["sb"], state["budget"] = sb, budget
            ctx = CallContext(view="gm" if human else "player", session_id=req.session_id, turn_id=turn_id,
                              campaign_ref=data["campaign"], universe_ref=data["universe"], edition_id=data["edition"],
                              lang=req.lang, character_ids=frozenset(data["pcs"]), request_id=req.request_id)
            ctx_holder["ctx"] = ctx
            roller = self.dice_factory(req.session_id, data["seed"], seq, turn_id, "gm" if human else "public", req.lang) if self.dice_factory else DiceRoller(data["seed"], seq)
            emit(Event("turn.started", {"turn_id": turn_id, "session_id": req.session_id, "mode": req.mode}))
            actor = character_id(req.actor_ref)
            hist = self.memory.context(req.session_id, ctx.view).lines
            player_intent = await classify(self.llm, req.text, budget, context_lines=hist)
            state["intent"] = player_intent.intent
            self._checkpoint(req.session_id, sb)  # dépense persistée au fil du tour : un crash ne l'efface pas
            emit(Event("intent", {"intent": player_intent.intent, "summary": player_intent.summary[:300],
                                  "target": player_intent.target, "action_type": player_intent.action_type}))
            if player_intent.intent != "ignore":
                await self._play(req, ctx, budget, roller, emit, actor, data["names"], player_intent, sb, state)
                await self._compact(req, budget)
            state["status"] = "completed"
            emit(Event("turn.completed", {"turn_id": turn_id, "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)},
                                          "duration_ms": int((time.monotonic() - t0) * 1000)}))
        except GMError as e:
            self._safe(self._fail, emit, e.code, e.message, e.details, req, type(e).__name__)
        except Exception as exc:  # noqa: BLE001 - jamais de détail interne vers le client
            self._safe(self._fail, emit, "internal_error", "Internal error", [], req, type(exc).__name__)
        finally:
            self._safe(self._finish, req.session_id, turn_id, state["status"], state["intent"], state["sb"], state["budget"])
            queue.put_nowait(_DONE)  # toujours : le flux SSE se termine
            lock.release()  # toujours : la session n'est jamais bloquée
            if not lock.locked() and self._locks.get(req.session_id) is lock:
                self._locks.pop(req.session_id, None)  # pas de croissance non bornée du dictionnaire de verrous
            self._safe(self._launch_media, state, req, turn_id, seq, ctx_holder.get("ctx"), limits_holder.get("limits"))

    @staticmethod
    def _safe(fn, *args) -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001
            log_event("turn.finalize_failed", error_type=type(exc).__name__)

    def _checkpoint(self, session_id: str, sb: SessionBudget) -> None:
        """Persiste la dépense par DELTA atomique (`UPDATE … SET x = x + d`) : un tour et une tâche média concurrents
        ne s'écrasent jamais."""
        add_spend(self.engine, session_id, sb)

    def recover_interrupted(self) -> int:
        """Au démarrage : un tour resté `running` (arrêt brutal) devient `failed`, son operation_id peut être rejoué."""
        with Session(self.engine) as s:
            rows = s.exec(select(Turn).where(Turn.status == "running")).all()
            for t in rows:
                t.status = "failed"
                s.add(t)
                s.add(TurnEvent(turn_id=t.id, seq=(s.exec(select(func.max(TurnEvent.seq)).where(TurnEvent.turn_id == t.id)).one() or 0) + 1,
                                event="error", visibility="all",
                                data={"error": {"code": "service_unavailable", "message": "Turn interrupted",
                                                "details": [{"code": "turn_interrupted"}]}, "request_id": ""}))
            s.commit()
            return len(rows)

    async def _compact(self, req: TurnRequest, budget) -> None:
        """Résumé glissant après le tour. Un échec (budget, LLM) ne fait pas échouer un tour déjà narré."""
        try:
            if self.memory.needs_compaction(req.session_id):
                await self.memory.compact(req.session_id, self.llm, budget, lang=req.lang)
        except GMError as e:
            log_event("memory.compaction_failed", code=e.code, session_id=req.session_id, request_id=req.request_id)

    def _fail(self, emit, code, message, details, req, error_type: str = "") -> None:
        emit(Event("error", {"error": {"code": code, "message": message, "details": details}, "request_id": req.request_id}))
        log_event("turn.failed", code=code, request_id=req.request_id, session_id=req.session_id, error_type=error_type)

    def _finish(self, session_id, turn_id, status, intent, sb, budget) -> None:
        with Session(self.engine) as s:
            t = s.get(Turn, turn_id)
            t.status, t.intent = status, intent
            t.usage = {"tokens": budget.tokens, "eur": round(budget.eur, 6)} if budget else {}
            s.add(t)
            s.commit()
        if sb is not None:
            add_spend(self.engine, session_id, sb)

    async def _play(self, req, ctx: CallContext, budget, roller, emit, actor: str, names: dict[str, str], intent, sb,
                    state: dict[str, Any]) -> None:
        human = req.mode == "human_gm"
        scene = ""  # scene_context : fourni par l'intégrateur (hub/table) ; vide tant que ces services n'existent pas
        nreq = NarrationRequest(actor_name=req.actor_name, player_text=req.text, intent=intent.intent, lang=req.lang,
                                view=ctx.view, pc_names=names, scene_context=scene)
        if intent.intent == "action":
            res, events = await self.arbiter.resolve(
                ArbiterRequest(actor, req.text, intent.summary, intent.target, req.lang, scene_context=scene), ctx, budget, roller)
            self._checkpoint(req.session_id, sb)
            for ev in events:
                emit(ev)
            applied = await apply_effects(res.effects, self.registry, ctx, mode="human_gm" if human else req.mode)
            for ev in applied:
                emit(ev)
            nreq.resolution, nreq.effect_events = res, applied
        elif intent.intent == "system":
            sheet = await self.registry.call(ENGINE, "get_character", {"ident": actor}, ctx)
            if sheet.ok:
                nreq.pc_state = {"name": sheet.data.get("name"), "derived": sheet.data.get("derived"),
                                 "state": sheet.data.get("state")}
        narration = await self.narrator.narrate(nreq, ctx, budget)
        self._checkpoint(req.session_id, sb)
        emit(Event("narration", {"text": narration.text, "lang": narration.lang, "visibility": narration.visibility},
                   narration.visibility))
        self.narrator.remember(ctx, nreq, narration)
        refused = bool(nreq.resolution and nreq.resolution.refused)
        if self.media and self.media.eligible(mode=req.mode, intent=intent.intent, refused=refused, narration=narration.text) \
                and narration.visibility == "all":
            state["media"] = narration.text

    def _launch_media(self, state, req, turn_id, seq, ctx, limits) -> None:
        """Après le tour (verrou relâché, flux fermé) : le directeur de scène tourne en tâche de fond, jamais attendu."""
        if not (self.media and state.get("media") and state["status"] == "completed" and ctx is not None):
            return
        sb = state["sb"]
        task = asyncio.create_task(self.media.run(
            session_id=req.session_id, turn_id=turn_id, turn_seq=seq, narration=state["media"], lang=req.lang, ctx=ctx,
            budget_limits=limits, spent_tokens=sb.spent_tokens, spent_eur=sb.spent_eur))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self, timeout: float = 10.0) -> None:
        """Arrêt propre : laisse finir les tâches de fond (tours, médias), puis annule le reste."""
        try:
            await asyncio.wait_for(self.drain(), timeout)
        except asyncio.TimeoutError:
            for task in list(self._tasks):
                task.cancel()

    async def drain(self) -> None:
        """Attend les tâches de fond (tests, arrêt propre)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def add_spend(engine, session_id: str, sb: SessionBudget) -> None:
    """Applique à la base la dépense de `sb` non encore persistée (delta depuis le dernier appel)."""
    dt, de = sb.spent_tokens - sb.committed_tokens, sb.spent_eur - sb.committed_eur
    if dt <= 0 and de <= 0:
        return
    with Session(engine) as s:
        s.execute(update(GameSession).where(GameSession.id == session_id).values(
            spent_tokens=GameSession.spent_tokens + dt, spent_eur=GameSession.spent_eur + de))
        s.commit()
    sb.committed_tokens, sb.committed_eur = sb.spent_tokens, sb.spent_eur


def _hash(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()
