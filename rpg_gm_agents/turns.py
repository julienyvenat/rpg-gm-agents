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

from sqlalchemy import func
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
from rpg_gm_agents.llm.budget import SessionBudget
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
                 arbiter: Arbiter, narrator: Narrator):
        self.engine, self.settings, self.llm, self.registry = engine, settings, llm, registry
        self.memory, self.arbiter, self.narrator = memory, arbiter, narrator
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
        t0 = time.monotonic()
        counter = [0]
        human = req.mode == "human_gm"
        view = "gm" if human else "player"

        def emit(ev: Event) -> None:
            # mode MJ humain : tout le contenu du tour est réservé au MJ (propositions à relire avant partage)
            self._emit(turn_id, queue, counter, ev, "gm" if human and ev.event not in ("turn.started", "turn.completed") else None)

        status, intent = "failed", None
        with Session(self.engine) as s:
            sess = s.get(GameSession, req.session_id)
            limits = Limits(self.settings.limits.max_tokens_per_turn, sess.budget_tokens,
                            self.settings.limits.max_eur_per_turn, sess.budget_eur)
            sb = SessionBudget(limits, spent_tokens=sess.spent_tokens, spent_eur=sess.spent_eur)
            data = dict(campaign=sess.campaign_ref, universe=sess.universe_ref, edition=sess.edition_id,
                        seed=sess.seed, pcs=list(sess.character_ids), names=dict(sess.character_names))
        budget = sb.new_turn()
        ctx = CallContext(view=view, session_id=req.session_id, turn_id=turn_id, campaign_ref=data["campaign"],
                          universe_ref=data["universe"], edition_id=data["edition"], lang=req.lang,
                          character_ids=frozenset(data["pcs"]), request_id=req.request_id)
        roller = DiceRoller(data["seed"], seq)
        try:
            emit(Event("turn.started", {"turn_id": turn_id, "session_id": req.session_id, "mode": req.mode}))
            actor = character_id(req.actor_ref)
            hist = self.memory.context(req.session_id, view).lines
            player_intent = await classify(self.llm, req.text, budget, context_lines=hist)
            intent = player_intent.intent
            emit(Event("intent", {"intent": intent, "summary": player_intent.summary[:300], "target": player_intent.target,
                                  "action_type": player_intent.action_type}))
            if intent != "ignore":
                await self._play(req, ctx, budget, roller, emit, actor, data["names"], player_intent)
                await self._compact(req, budget)
            status = "completed"
            emit(Event("turn.completed", {"turn_id": turn_id, "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)},
                                          "duration_ms": int((time.monotonic() - t0) * 1000)}))
        except GMError as e:
            self._fail(emit, e.code, e.message, e.details, req)
        except Exception:  # noqa: BLE001 - jamais de détail interne vers le client
            self._fail(emit, "internal_error", "Internal error", [], req)
        finally:
            self._finish(req.session_id, turn_id, status, intent, sb, budget)
            queue.put_nowait(_DONE)
            lock.release()

    async def _compact(self, req: TurnRequest, budget) -> None:
        """Résumé glissant après le tour. Un échec (budget, LLM) ne fait pas échouer un tour déjà narré."""
        try:
            if self.memory.needs_compaction(req.session_id):
                await self.memory.compact(req.session_id, self.llm, budget, lang=req.lang)
        except GMError as e:
            log_event("memory.compaction_failed", code=e.code, session_id=req.session_id, request_id=req.request_id)

    def _fail(self, emit, code, message, details, req) -> None:
        emit(Event("error", {"error": {"code": code, "message": message, "details": details}, "request_id": req.request_id}))
        log_event("turn.failed", code=code, request_id=req.request_id, session_id=req.session_id)

    def _finish(self, session_id, turn_id, status, intent, sb: SessionBudget, budget) -> None:
        with Session(self.engine) as s:
            t = s.get(Turn, turn_id)
            t.status, t.intent = status, intent
            t.usage = {"tokens": budget.tokens, "eur": round(budget.eur, 6)}
            g = s.get(GameSession, session_id)
            g.spent_tokens, g.spent_eur = sb.spent_tokens, sb.spent_eur
            s.add_all([t, g])
            s.commit()

    async def _play(self, req, ctx: CallContext, budget, roller, emit, actor: str, names: dict[str, str], intent) -> None:
        human = req.mode == "human_gm"
        scene = ""  # scene_context : fourni par l'intégrateur (hub/table) ; vide tant que ces services n'existent pas
        nreq = NarrationRequest(actor_name=req.actor_name, player_text=req.text, intent=intent.intent, lang=req.lang,
                                view=ctx.view, pc_names=names, scene_context=scene)
        if intent.intent == "action":
            res, events = await self.arbiter.resolve(
                ArbiterRequest(actor, req.text, intent.summary, intent.target, req.lang, scene_context=scene), ctx, budget, roller)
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
        emit(Event("narration", {"text": narration.text, "lang": narration.lang, "visibility": narration.visibility},
                   narration.visibility))
        self.narrator.remember(ctx, nreq, narration)


def _hash(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()
