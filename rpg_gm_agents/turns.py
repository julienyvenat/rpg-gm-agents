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
from typing import Any, AsyncIterator, Callable, Awaitable

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from rpg_gm_agents.agents.arbiter import Arbiter, ArbiterRequest
from rpg_gm_agents.agents.effects import apply_effects
from rpg_gm_agents.agents.models import Event
from rpg_gm_agents.agents.narrator import Narrator, NarrationRequest
from rpg_gm_agents.agents.router import classify
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import GameSession, Turn, TurnEvent, TurnModelSnapshot, utcnow
from rpg_gm_agents.demo import is_demo
from rpg_gm_agents.model_selection import resolve_models
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import BudgetExceeded, Conflict, GMError, NotFound
from rpg_gm_agents.llm.budget import SessionBudget, SessionBudgets
from rpg_gm_agents.llm.client import LLMClient, TurnSignals, provider_signal
from rpg_gm_agents.logging_utils import bind, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolRegistry
from rpg_gm_agents.memory import SessionMemory
from rpg_gm_agents import table_guard as guard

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
    subject_sub: str = ''
    command_hash: str = ''
    authority_hash: str = ''
    authorize: Callable[[], Awaitable] | None = None
    roster_revision: int | None = None
    # `hidden_roll` : tour déclenché par la table quand un joueur a lancé un jet demandé par le MJ IA (narrer l'issue).
    trigger: str = ''
    # Carte X jouée depuis le tour précédent (garde-fous GF-9), sans auteur : ce tour change de direction.
    x_card: bool = False
    # `range_request` : la demande d'exception de portée à trancher (CDC Mesure des distances, MD-14).
    range_request_id: str = ''
    # `travel_route` : l'itinéraire proposé par un joueur, à valider ou refuser (CDC Carte du monde, MO-7).
    route_id: str = ''


@dataclass
class StoredEvent:
    seq: int
    event: str
    visibility: str
    data: dict[str, Any]
    turn_id: str = ''

    def sse(self) -> str:
        data=self.data | {'turn_id':self.turn_id,'seq':self.seq,'event_visibility':self.visibility}
        return f"id: {self.seq}\nevent: {self.event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def visible_to(ev: StoredEvent, viewer_role: str) -> bool:
    """Le MJ de la campagne voit tout ; un joueur ne voit que `visibility=all`."""
    return viewer_role == "gm" or ev.visibility == "all"


class TurnService:
    def __init__(self, *, engine, settings: Settings, llm: LLMClient, registry: ToolRegistry, memory: SessionMemory,
                 arbiter: Arbiter, narrator: Narrator, media=None, budgets: SessionBudgets | None = None, dice_factory=None, combat=None,
                 hidden=None):
        self.engine, self.settings, self.llm, self.registry = engine, settings, llm, registry
        self.memory, self.arbiter, self.narrator = memory, arbiter, narrator
        self.dice_factory = dice_factory
        self.combat = combat  # TableCombat | None : démarrage de combat côté table, par le moteur seulement
        self.media = media  # MediaDirector | None : jamais attendu par le tour
        self.hidden = hidden  # HiddenRollTable | None : issues des jets cachés du MJ IA à narrer (IA-3)
        self.campaign_memory = None  # CampaignMemoryService | None : relevé par lots de la mémoire de campagne
        self.safety: Any = None  # TableSafety | None : limites de la table (garde-fous GF-4, tables aléatoires TA-9)
        self.table: Any = None  # TableDice : décision du MJ IA sur une exception de portée (mesure des distances, MD-14)
        self.anticipation: Any = None  # Anticipation | None : ce qui arrive bientôt, préparé après les tours (accès rapide, lot 5)
        self.budgets = budgets or SessionBudgets()
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._turn_tasks = {}
        self._turn_queues = {}
        self._run_started = set()
        self._cancelled_tasks = set()

    # ---------- lecture ----------
    def events(self, session_id: str, turn_id: str, viewer_role: str) -> list[StoredEvent]:
        with Session(self.engine) as s:
            turn = s.get(Turn, turn_id)
            if turn is None or turn.session_id != session_id:
                raise NotFound("Not found")
            rows = s.exec(select(TurnEvent).where(TurnEvent.turn_id == turn_id).order_by(TurnEvent.seq)).all()
        return [e for e in (StoredEvent(r.seq, r.event, r.visibility, r.data,turn_id) for r in rows) if visible_to(e, viewer_role)]

    # ---------- exécution ----------
    async def start(self, req: TurnRequest, viewer_role: str) -> AsyncIterator[StoredEvent]:
        """Valide, réserve le tour (verrou + idempotence) puis lance la tâche ; retourne le flux filtré pour `viewer_role`.

        La tâche du tour hérite du contexte d'action de l'appelant (request_id de la requête de la table)."""
        bind(session_id=req.session_id)
        with Session(self.engine) as s:
            sess = s.get(GameSession, req.session_id)
            if sess is None:
                raise NotFound("Not found")
            if sess.status != "open":
                raise Conflict("Session is closed", reason="session_closed")
            existing = s.exec(select(Turn).where(Turn.session_id == req.session_id,
                                                 Turn.operation_id == req.operation_id)).first()
            from rpg_gm_agents.db import suspended
            if existing is None and suspended(s, req.session_id):
                # A retried, already played turn is still replayed; only new turns wait for the host.
                raise Conflict("AI GM suspended by the host", reason="session_suspended")
            actor = character_id(req.actor_ref)
            if actor is None or actor not in sess.character_ids:
                if req.authority_hash:
                    raise Conflict('The table roster must be synchronized by its GM',reason='roster_changed')
                raise NotFound("Not found")
            if existing is not None:
                if req.command_hash:
                    from rpg_gm_agents.table_bridge import BridgeTurn
                    binding=s.get(BridgeTurn,existing.id)
                    if (binding is None and req.authority_hash or binding is not None and
                            (binding.command_hash!=req.command_hash or binding.authority_hash!=req.authority_hash
                             or binding.subject_sub!=req.subject_sub)):
                        raise Conflict('Turn operation or authoritative context changed',reason='operation_conflict')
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
        self._turn_tasks[turn_id]=task
        self._turn_queues[turn_id]=queue
        def finished(done):
            self._tasks.discard(done)
            self._turn_tasks.pop(turn_id,None)
            self._turn_queues.pop(turn_id,None)
            if turn_id not in self._run_started:
                queue.put_nowait(_DONE)
                if lock.locked(): lock.release()
                if self._locks.get(req.session_id) is lock: self._locks.pop(req.session_id,None)
            self._run_started.discard(turn_id)
            self._cancelled_tasks.discard(turn_id)
        task.add_done_callback(finished)
        return self._stream(queue, viewer_role)

    async def _replay(self, session_id, turn_id, viewer_role):
        for ev in self.events(session_id, turn_id, viewer_role):
            yield ev

    async def _authority(self,req,turn_id):
        with Session(self.engine) as db:
            turn=db.get(Turn,turn_id)
            from rpg_gm_agents.table_bridge import BridgeTurn
            binding=db.get(BridgeTurn,turn_id) if req.command_hash else None
            if turn is None or turn.status=='cancelled' or binding and binding.cancel_requested:
                raise asyncio.CancelledError()
        if req.authorize:
            await req.authorize()
            # A cancellation may have arrived while the hub/character checks were in flight.
            with Session(self.engine) as db:
                turn=db.get(Turn,turn_id)
                binding=db.get(BridgeTurn,turn_id)
                if turn is None or turn.status=='cancelled' or binding and binding.cancel_requested:
                    raise asyncio.CancelledError()

    def _cancel_terminal(self,turn_id):
        with Session(self.engine) as db:
            if self.engine.dialect.name=='sqlite': db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            turn=db.get(Turn,turn_id)
            if turn is None or turn.status!='running': return
            turn.status='cancelled'
            seq=(db.exec(select(func.max(TurnEvent.seq)).where(TurnEvent.turn_id==turn_id)).one() or 0)+1
            preserved=db.exec(select(TurnEvent).where(TurnEvent.turn_id==turn_id,TurnEvent.event=='effect.applied')).first()
            first=db.exec(select(TurnEvent).where(TurnEvent.turn_id==turn_id,TurnEvent.event=='turn.started')).first()
            visibility='gm' if first and first.data.get('mode')=='human_gm' else 'all'
            event=StoredEvent(seq,'turn.cancelled',visibility,
                {'turn_id':turn_id,'status':'cancelled','effects_preserved':preserved is not None,'rollback':False},turn_id)
            db.add(turn)
            db.add(TurnEvent(turn_id=turn_id,seq=seq,event=event.event,visibility=visibility,data=event.data))
            db.commit()
        queue=self._turn_queues.get(turn_id)
        if queue: queue.put_nowait(event)

    async def cancel(self,session_id,turn_id,operation_id,subject_sub,viewer_role):
        from rpg_gm_agents.table_bridge import BridgeTurn, BridgeCancelReceipt
        with Session(self.engine) as db:
            if self.engine.dialect.name=='sqlite': db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            turn=db.get(Turn,turn_id)
            binding=db.get(BridgeTurn,turn_id)
            if turn is None or turn.session_id!=session_id: raise NotFound('Not found')
            if viewer_role!='gm' and (binding is None or binding.subject_sub!=subject_sub): raise NotFound('Not found')
            prior=db.get(BridgeCancelReceipt,str(operation_id))
            if prior:
                if prior.subject_sub!=subject_sub or prior.turn_id!=turn_id: raise Conflict('Cancellation operation changed')
                if prior.result: return prior.result
            else:
                db.add(BridgeCancelReceipt(operation_id=str(operation_id),subject_sub=subject_sub,turn_id=turn_id,result={}))
            if turn.status=='running' and binding:
                binding.cancel_requested=True;db.add(binding)
            db.commit()
        task=self._turn_tasks.get(turn_id)
        if task and not task.done():
            # One cancellation request, even under concurrent identical retries.
            if turn_id not in self._cancelled_tasks:
                self._cancelled_tasks.add(turn_id)
                task.cancel()
            await asyncio.gather(asyncio.shield(task),return_exceptions=True)
        self._cancel_terminal(turn_id)
        with Session(self.engine) as db:
            if self.engine.dialect.name=='sqlite': db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            receipt=db.get(BridgeCancelReceipt,str(operation_id))
            if receipt.result: return receipt.result
            turn=db.get(Turn,turn_id)
            applied=db.exec(select(TurnEvent).where(TurnEvent.turn_id==turn_id,TurnEvent.event=='effect.applied')).first()
            result={'turn_id':turn_id,'operation_id':str(operation_id),'status':turn.status,
                    'effects_preserved':applied is not None,'rollback':False}
            receipt.result=result;db.add(receipt);db.commit()
            return result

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
                    if self.engine.dialect.name=='sqlite': s.connection().exec_driver_sql('BEGIN IMMEDIATE')
                    game=s.exec(select(GameSession).where(GameSession.id==req.session_id).with_for_update()).one()
                    if game.status!='open': raise Conflict('Session is closed',reason='session_closed')
                    from rpg_gm_agents.db import suspended
                    if suspended(s,req.session_id): raise Conflict('AI GM suspended by the host',reason='session_suspended')
                    if req.roster_revision is not None:
                        from rpg_gm_agents.table_bridge import RosterState
                        revision=s.get(RosterState,req.session_id)
                        if (revision is None or revision.revision!=req.roster_revision
                                or character_id(req.actor_ref) not in game.character_ids):
                            raise Conflict('Roster changed',reason='roster_changed')
                    if req.roster_revision is not None and s.exec(select(Turn).where(Turn.session_id==req.session_id,Turn.status=='running')).first():
                        raise Conflict('Turn in progress',reason='turn_in_progress')
                    seq = (s.exec(select(func.max(Turn.seq)).where(Turn.session_id == req.session_id)).one() or 0) + 1
                    t = Turn(session_id=req.session_id, seq=seq, operation_id=req.operation_id, actor_ref=req.actor_ref,
                             input_hash=_hash(req.text))
                    s.add(t)
                    s.flush()
                    models, choice_version = resolve_models(s, self.settings, game.campaign_ref)
                    s.add(TurnModelSnapshot(turn_id=t.id, models=models, choice_version=choice_version))
                    if req.command_hash:
                        from rpg_gm_agents.table_bridge import BridgeTurn
                        s.add(BridgeTurn(turn_id=t.id,subject_sub=req.subject_sub,
                            command_hash=req.command_hash,authority_hash=req.authority_hash))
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
            turn=s.get(Turn,turn_id)
            if turn is None or turn.status!='running':
                return
            s.add(TurnEvent(turn_id=turn_id, seq=counter[0], event=ev.event, visibility=vis, data=ev.data))
            s.commit()
        queue.put_nowait(StoredEvent(counter[0], ev.event, vis, ev.data,turn_id))

    async def _run(self, req: TurnRequest, turn_id: str, seq: int, queue: asyncio.Queue, lock: asyncio.Lock) -> None:
        """Corps d'un tour. Quoi qu'il arrive, le flux est terminé et le verrou relâché (chaque étape finale est isolée)."""
        self._run_started.add(turn_id)
        t0 = time.monotonic()
        counter = [0]
        human = req.mode == "human_gm"
        state: dict[str, Any] = {"status": "failed", "intent": None, "sb": None, "budget": None, "media": None}

        def emit(ev: Event) -> None:
            # mode MJ humain : tout le contenu du tour est réservé au MJ (propositions à relire avant partage)
            self._emit(turn_id, queue, counter, ev, "gm" if human and ev.event not in ("turn.started", "turn.completed") else None)

        # Messages d'erreur guidés, lot 1 (ME-11) : attente et nouvel essai du fournisseur, montrés à la table sans détail.
        signals = TurnSignals(lambda name: emit(Event(name, {})))
        provider_signal.set(signals)

        ctx_holder: dict[str, Any] = {}
        limits_holder: dict[str, Any] = {}
        try:
            await self._authority(req,turn_id)
            router = getattr(self.llm, "router", None)
            if router is not None and not human:
                # Relève (lot 4) : un tour du MJ IA interne après un passage de main veut dire que la table le lui a
                # rendu ; la chaîne de l'hôte repart du fournisseur principal.
                await router.reset(req.session_id)
            with Session(self.engine) as s:
                sess = s.get(GameSession, req.session_id)
                limits = Limits(self.settings.limits.max_tokens_per_turn, sess.budget_tokens,
                                self.settings.limits.max_eur_per_turn, sess.budget_eur)
                sb = self.budgets.get(req.session_id, limits, sess.spent_tokens, sess.spent_eur,
                                      demo=is_demo(self.engine, sess.campaign_ref))
                data = dict(campaign=sess.campaign_ref, universe=sess.universe_ref, edition=sess.edition_id,
                            seed=sess.seed, pcs=list(sess.character_ids), names=dict(sess.character_names))
                model_snapshot = s.get(TurnModelSnapshot, turn_id)
            limits_holder["limits"] = limits
            budget = sb.open_turn()
            budget.models = dict(model_snapshot.models) if model_snapshot else None
            if req.authorize:
                budget.authorize=lambda:self._authority(req,turn_id)
            state["sb"], state["budget"] = sb, budget
            ctx = CallContext(view="gm" if human else "player", session_id=req.session_id, turn_id=turn_id,
                              campaign_ref=data["campaign"], universe_ref=data["universe"], edition_id=data["edition"],
                              lang=req.lang, character_ids=frozenset(data["pcs"]), request_id=req.request_id, read_cache={})
            ctx_holder["ctx"] = ctx
            ctx.authorize=budget.authorize
            roller = self.dice_factory(req.session_id, data["seed"], seq, turn_id, "gm" if human else "public", req.lang) if self.dice_factory else DiceRoller(data["seed"], seq)
            if req.authorize:
                roller.authorize=lambda:self._authority(req,turn_id)
            emit(Event("turn.started", {"turn_id": turn_id, "session_id": req.session_id, "mode": req.mode,
                                       "models": budget.models,
                                       "model_choice_version": model_snapshot.choice_version if model_snapshot else None}))
            actor = character_id(req.actor_ref)
            if req.trigger == "range_request" and not human:
                # « Demander au MJ » (MD-14) : rien à jouer, une décision selon les règles, envoyée à la table.
                state["intent"] = "range_request"
                await self._range_request(req, ctx, budget, emit, actor)
                state["status"] = "completed"
                emit(Event("turn.completed", {"turn_id": turn_id, "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)},
                                              "duration_ms": int((time.monotonic() - t0) * 1000)}))
                return
            if req.trigger == "travel_route" and not human:
                # Itinéraire d'un joueur (MO-7) : rien à jouer, une décision du MJ, envoyée à la table.
                state["intent"] = "travel_route"
                await self._travel_route(req, ctx, budget, emit)
                state["status"] = "completed"
                emit(Event("turn.completed", {"turn_id": turn_id, "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)},
                                              "duration_ms": int((time.monotonic() - t0) * 1000)}))
                return
            if req.trigger in guard.SAFETY_TURNS and not human:
                # « Corriger » (GF-12, GF-13) : rien à jouer, la dernière narration à reprendre ; jamais annulable seul.
                state["intent"] = "correction"
                await self._correct(req, ctx, budget, emit)
                state["status"] = "completed"
                emit(Event("turn.completed", {"turn_id": turn_id, "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)},
                                              "duration_ms": int((time.monotonic() - t0) * 1000)}))
                return
            hist = self.memory.context(req.session_id, ctx.view).lines
            if req.trigger == "hidden_roll" and not human:
                # Le joueur a lancé le jet demandé : rien à arbitrer, le narrateur raconte l'issue (IA-3).
                from rpg_gm_agents.agents.router import PlayerIntent
                player_intent = PlayerIntent(intent="roleplay", summary=req.text[:300], target=None, action_type="none")
            else:
                player_intent = await classify(self.llm, req.text, budget, context_lines=hist)
            if req.x_card and not human and player_intent.intent == "ignore":
                # La carte X attend un tour narré : un texte que le routeur ignorerait la porte quand même (GF-9).
                from rpg_gm_agents.agents.router import PlayerIntent
                player_intent = PlayerIntent(intent="roleplay", summary=req.text[:300], target=None, action_type="none")
            state["intent"] = player_intent.intent
            if not human and player_intent.intent in ("action", "roleplay"):
                # Seul tour annulable (GF-14, GF-15) : un tour de jeu ; une question de règles ou un texte ignoré laisse
                # le précédent annulable.
                guard.mark_undo_point(self.engine, req.session_id, turn_id)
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
            if isinstance(e, BudgetExceeded) and e.scope:
                self._safe(self._budget_detail, emit, e, req)
            self._safe(self._fail, emit, e.code, e.message, e.details, req, type(e).__name__)
        except asyncio.CancelledError:
            state['status']='cancelled'
            self._safe(self._cancel_terminal,turn_id)
        except Exception as exc:  # noqa: BLE001 - jamais de détail interne vers le client
            self._safe(self._fail, emit, "internal_error", "Internal error", [], req, type(exc).__name__)
        finally:
            signals.live = False
            self._safe(self._finish, req.session_id, turn_id, state["status"], state["intent"], state["sb"], state["budget"])
            queue.put_nowait(_DONE)  # toujours : le flux SSE se termine
            lock.release()  # toujours : la session n'est jamais bloquée
            if not lock.locked() and self._locks.get(req.session_id) is lock:
                self._locks.pop(req.session_id, None)  # pas de croissance non bornée du dictionnaire de verrous
            self._safe(self._launch_media, state, req, turn_id, seq, ctx_holder.get("ctx"), limits_holder.get("limits"))
            anticipation = getattr(self, "anticipation", None)
            if anticipation is not None and state["status"] == "completed":
                # Ce qui arrive bientôt (accès rapide aux tables, lot 5) : préparé en tâche de fond, jamais attendu.
                self._safe(anticipation.after_turn, req.session_id, ctx_holder.get("ctx"))
            if self.campaign_memory is not None and state["status"] == "completed":
                self._safe(self.campaign_memory.after_turn, req.session_id)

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
            from sqlalchemy import inspect
            from rpg_gm_agents.table_bridge import BridgeTurn
            has_binding=inspect(self.engine).has_table(BridgeTurn.__tablename__)
            rows = s.exec(select(Turn).where(Turn.status == "running")).all()
            for t in rows:
                binding=s.get(BridgeTurn,t.id) if has_binding else None
                cancelled=bool(binding and binding.cancel_requested)
                t.status = 'cancelled' if cancelled else "failed"
                s.add(t)
                if cancelled:
                    first=s.exec(select(TurnEvent).where(TurnEvent.turn_id==t.id,TurnEvent.event=='turn.started')).first()
                    applied=s.exec(select(TurnEvent).where(TurnEvent.turn_id==t.id,TurnEvent.event=='effect.applied')).first()
                    s.add(TurnEvent(turn_id=t.id,seq=(s.exec(select(func.max(TurnEvent.seq)).where(TurnEvent.turn_id==t.id)).one() or 0)+1,
                        event='turn.cancelled',visibility='gm' if first and first.data.get('mode')=='human_gm' else 'all',
                        data={'turn_id':t.id,'status':'cancelled','effects_preserved':applied is not None,'rollback':False}))
                    continue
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

    @staticmethod
    def _budget_detail(emit, e: BudgetExceeded, req) -> None:
        """Montants du plafond franchi : jamais côté joueur (le message d'erreur ne nomme que le plafond) ; événement
        réservé au MJ et ligne de log. Nom d'événement `resolution.warning` (liste blanche du client SSE de rpg-table :
        un nom inconnu y ferait échouer la lecture du tour)."""
        data = {"scope": e.scope, "unit": e.unit, "limit": e.limit, "spent": e.spent}
        emit(Event("resolution.warning", {"code": "budget_exceeded", **data}, "gm"))
        log_event("budget.exceeded", request_id=req.request_id, session_id=req.session_id, **data)

    def _fail(self, emit, code, message, details, req, error_type: str = "") -> None:
        emit(Event("error", {"error": {"code": code, "message": message, "details": details}, "request_id": req.request_id}))
        log_event("turn.failed", code=code, reason=(details[0].get("code") if details else None), request_id=req.request_id,
                  session_id=req.session_id, error_type=error_type)

    def _finish(self, session_id, turn_id, status, intent, sb, budget) -> None:
        with Session(self.engine) as s:
            t = s.get(Turn, turn_id)
            if t.status=='running':
                t.status=status
            t.intent = intent
            t.usage = {"tokens": budget.tokens, "eur": round(budget.eur, 6)} if budget else {}
            s.add(t)
            s.commit()
        if sb is not None:
            add_spend(self.engine, session_id, sb)

    async def _scene_context(self, req) -> str:
        if self.combat is None or req.mode != 'ai_gm':
            return ""
        from rpg_gm_agents.table_combat import scene_facts, vision_facts
        # Projection retains only public names and the combat round, never the
        # raw GM snapshot, hidden combatants, identifiers or arbitrary metadata.
        # On a map with walls, what each character perceives (MV-29): the narrator tells only that.
        reads = [self.combat.snapshot(req.session_id)]
        if hasattr(self.combat, 'vision'):
            reads.append(self.combat.vision(req.session_id))
        snapshot, vision = (*await asyncio.gather(*reads), None)[:2]
        return " ".join(filter(None, [scene_facts(snapshot, req.lang, vision), vision_facts(vision, req.lang)]))

    async def _scenario(self, req):
        """Scène en cours, scènes prévues et retour au scénario dû (PS-16), avec l'id du scénario et la vue de la table
        (garde-fous) ; une table muette n'empêche jamais de narrer."""
        scenes = getattr(self, "scenes", None)
        if scenes is None:
            return None, None, None
        from rpg_gm_agents.table_scenes import scenario_facts
        try:
            overview = await scenes.overview(req.session_id, req.lang)
        except GMError:
            return None, None, None
        scenario_id = overview.get("scenario_id") if isinstance(overview, dict) else None
        return scenario_facts(overview, req.lang), scenario_id if isinstance(scenario_id, str) else None, overview

    async def _play(self, req, ctx: CallContext, budget, roller, emit, actor: str, names: dict[str, str], intent, sb,
                    state: dict[str, Any]) -> None:
        human = req.mode == "human_gm"
        scene = await self._scene_context(req) if intent.intent in ('action', 'roleplay') else ""
        nreq = NarrationRequest(actor_name=req.actor_name, player_text=req.text, intent=intent.intent, lang=req.lang,
                                view=ctx.view, pc_names=names, scene_context=scene, lore_query=intent.target or '',
                                world_news=req.mode == "ai_gm")
        if intent.intent == "action":
            res, events = await self.arbiter.resolve(
                ArbiterRequest(actor, req.text, intent.summary, intent.target, req.lang, scene_context=scene),
                ctx, budget, roller)
            self._checkpoint(req.session_id, sb)
            for ev in events:
                emit(ev)
            await self._authority(req,ctx.turn_id)
            applied = await apply_effects(res.effects, self.registry, ctx, mode="human_gm" if human else req.mode,
                authorize=(lambda:self._authority(req,ctx.turn_id)) if req.authorize else None,on_event=emit)
            nreq.resolution, nreq.effect_events = res, applied
            if self.combat is not None and req.mode == "ai_gm" and res.starts_combat and not res.refused:
                # Seul le moteur démarre un combat, en mode MJ IA, sur la déclaration validée de l'arbitre (jamais sur un
                # ordre de joueur ni en mode MJ humain) ; refus de la table = avertissement MJ, jamais un échec du tour.
                res.combat = await self.combat.start(
                    session_id=req.session_id, turn_id=ctx.turn_id, actor_id=actor, pc_ids=ctx.character_ids,
                    wanted=res.combatants, lang=req.lang, authorize=(lambda: self._authority(req, ctx.turn_id)) if req.authorize else None)
                if not res.combat["started"]:
                    emit(Event("resolution.warning", {"code": "combat_not_started", "reason": res.combat["reason"],
                                                      "unresolved": res.combat["unresolved"]}, "gm"))
        elif intent.intent == "system":
            sheet = await self.registry.call(ENGINE, "get_character", {"ident": actor}, ctx)
            if sheet.ok:
                nreq.pc_state = {"name": sheet.data.get("name"), "derived": sheet.data.get("derived"),
                                 "state": sheet.data.get("state")}
        if intent.intent == 'action':
            # Effects and combat start may have changed the table. Never narrate
            # the pre-resolution snapshot as if it were still current.
            nreq.scene_context = await self._scene_context(req)
        hidden = self.hidden is not None and req.mode == "ai_gm" and intent.intent in ("action", "roleplay")
        reviewer = known = due = None
        if req.mode == "ai_gm" and intent.intent in ("action", "roleplay"):
            nreq.scenario, scenario_id, overview = await self._scenario(req)
            if getattr(self, "safety", None) is not None:
                nreq.limits = await self.safety.block(ctx, scenario_id)
                ctx.table_lines = await self.safety.lines(ctx, scenario_id)  # tables aléatoires, lot 4 (TA-9)
            nreq.steer = (guard.x_card(self.engine, req.session_id) if req.x_card else
                          guard.x_card_notes(self.engine, req.session_id))
            reviewer = getattr(self, "reviewer", None) if ctx.view == "player" else None
        if reviewer is not None:
            # Relecture (garde-fous GF-16 à GF-20) : ses faits se lisent pendant que le narrateur écrit.
            known = reviewer.prefetch(ctx, overview)
            nreq.tool_check = reviewer.tool_check(known)
            try:
                due = reviewer.correction_due(req.session_id)
            except Exception as exc:  # noqa: BLE001 - jamais bloquant
                log_event("turn.review_failed", session_id=req.session_id, turn_id=ctx.turn_id, error_type=type(exc).__name__)
            nreq.correction = due[1] if due else None
        if hidden:
            # Every known outcome of the AI GM's hidden rolls is narrated now, without its difficulty (IA-3, IA-6).
            nreq.hidden = await self.hidden.pending(req.session_id, names)
        try:
            narration = await self.narrator.narrate(nreq, ctx, budget)
        except BaseException:
            if known is not None:
                known.task.cancel()
            raise
        if reviewer is not None:
            await self._review(reviewer, nreq, narration, ctx, budget, sb, known, due, emit)
        await self._authority(req,ctx.turn_id)
        self._checkpoint(req.session_id, sb)
        if narration.corrected:
            emit(Event("narration.corrected", {"code": "difficulty_cited"}, "gm"))
        emit(Event("narration", {"text": narration.text, "lang": narration.lang, "visibility": narration.visibility},
                   narration.visibility))
        if req.x_card and req.mode == "ai_gm" and intent.intent in ("action", "roleplay"):
            emit(Event("x_card.applied", {}))  # la table lève sa carte en attente ; aucun auteur, aucun détail
        self.narrator.remember(ctx, nreq, narration)
        if hidden:
            ids = list(dict.fromkeys([*(nreq.hidden or {}).get("ids", []), *ctx.hidden_rolls]))
            done = await self.hidden.settle(ctx, ids) if ids else []
            if done:
                emit(Event("hidden_roll.narrated", {"hidden_roll_ids": done}, "gm"))
        refused = bool(nreq.resolution and nreq.resolution.refused)
        if self.media and self.media.eligible(mode=req.mode, intent=intent.intent, refused=refused, narration=narration.text) \
                and narration.visibility == "all":
            state["media"] = narration.text

    async def _range_request(self, req, ctx: CallContext, budget, emit, actor) -> None:
        """Exception de portée (CDC Mesure des distances, MD-14) : le MJ IA lit la fiche, accepte si une capacité ou la
        situation le justifie, sinon refuse en expliquant pourquoi ; la table enregistre et montre la décision."""
        from rpg_gm_agents import range_requests
        sheet = await self.registry.call(ENGINE, "get_character", {"ident": actor}, ctx)
        decision = await range_requests.verdict(self.llm, budget, req.text, sheet.data if sheet.ok else None, req.lang)
        await self._authority(req, ctx.turn_id)
        await self.table.decide_range_request(req.session_id, req.range_request_id, decision.accept, decision.reason)
        # Au MJ seulement : la table montre la décision au seul joueur qui l'a demandée (MD-12).
        emit(Event("range_request.decided", {"range_request_id": req.range_request_id, "accepted": decision.accept,
                                             "reason": decision.reason}, "gm"))

    async def _travel_route(self, req, ctx: CallContext, budget, emit) -> None:
        """Itinéraire proposé par un joueur (CDC Carte du monde, MO-7) : le MJ IA le valide s'il sert l'histoire, sinon le
        refuse en expliquant pourquoi ; la table enregistre la décision et la montre à tous."""
        from rpg_gm_agents import travel
        story = self.memory.context(req.session_id, "player").lines
        current = await self.table.travel(req.session_id)
        decision = await travel.verdict(self.llm, budget, req.text, current, story, req.lang)
        await self._authority(req, ctx.turn_id)
        await self.table.decide_route(req.session_id, req.route_id, "validate" if decision.accept else "refuse",
                                      decision.reason or None, decision.days if decision.accept else None)
        # Au MJ seulement : la table diffuse elle-même l'itinéraire validé ou retiré.
        emit(Event("travel_route.decided", {"route_id": req.route_id, "accepted": decision.accept,
                                            "reason": decision.reason}, "gm"))

    async def _correct(self, req, ctx: CallContext, budget, emit) -> None:
        """Réécrit la dernière narration publique selon la correction d'un joueur, sauf si elle contredit les faits établis
        (une phrase dit pourquoi ; `correction_forced` quand l'hôte tranche). La mémoire garde la version corrigée."""
        target = guard.last_narration(self.engine, req.session_id)
        if target is None:
            reason = NOTHING_TO_CORRECT.get(req.lang, NOTHING_TO_CORRECT["en"])
        elif req.trigger == "correction":
            reason = await guard.contradicted(self.llm, budget, self.memory.context(req.session_id, ctx.view), target.text,
                                              req.text, req.lang)
        else:
            reason = None
        await self._authority(req, ctx.turn_id)
        if reason:
            emit(Event("correction.refused", {"reason": reason}))
            emit(Event("narration", {"text": reason, "lang": req.lang, "visibility": "all"}))
            return
        nreq = NarrationRequest(actor_name=req.actor_name, player_text=req.text, intent="roleplay", lang=req.lang,
                                view=ctx.view, scene_context=await self._scene_context(req), world_news=req.mode == "ai_gm")
        nreq.scenario, scenario_id, _ = await self._scenario(req)
        if getattr(self, "safety", None) is not None:
            nreq.limits = await self.safety.block(ctx, scenario_id)
            ctx.table_lines = await self.safety.lines(ctx, scenario_id)  # tables aléatoires, lot 4 (TA-9)
        nreq.steer = "\n\n".join(part for part in (guard.correction_block(target.text, req.text),
                                                    guard.x_card_notes(self.engine, req.session_id)) if part)
        narration = await self.narrator.narrate(nreq, ctx, budget)
        await self._authority(req, ctx.turn_id)
        emit(Event("correction.applied", {"replaces_turn_id": target.turn_id}))
        emit(Event("narration", {"text": narration.text, "lang": narration.lang, "visibility": narration.visibility},
                   narration.visibility))
        guard.replace_narration(self.engine, target.id, narration.text)
        from rpg_gm_agents.bench import cases  # GF-23 : la correction devient un cas proposé du banc, sans nom
        self._safe(cases.propose, self.engine, req.session_id, ctx.turn_id, ctx.view, target, req.text, req.lang,
                   req.trigger == "correction_forced", req.actor_name)

    async def _review(self, reviewer, nreq, narration, ctx, budget, sb, known, due, emit) -> None:
        """Relit la narration avant envoi ; refusée : réécrite une fois, puis passage retiré (GF-17 à GF-20)."""
        from rpg_gm_agents.agents.narrator import FALLBACK
        outcome = await reviewer.review(
            narration, lambda reasons: self.narrator.rewrite(nreq, narration, reasons, ctx, budget), ctx, known, budget)
        narration.text = outcome.text or FALLBACK.get(nreq.lang, FALLBACK["en"])
        narration.cites = outcome.cites
        self._safe(reviewer.record, ctx, outcome)
        if outcome.late is not None:
            reviewer.follow_late(ctx, outcome.late, sb)
        if outcome.verdict in ("rewritten", "stripped"):
            # Nom d'événement de la liste blanche de rpg-table ; MJ seul ; codes de refus, jamais un nom ni un thème.
            emit(Event("resolution.warning", {"code": "turn_review", "verdict": outcome.verdict, "stage": outcome.stage,
                                              "reasons": sorted(set(outcome.reasons)), "duration_ms": outcome.duration_ms},
                       "gm"))
        if due:
            self._safe(reviewer.corrected, due[0], ctx.turn_id)
            # Refus tardif de l'étage 2 corrigé dans ce tour : le journal de l'hôte le montre aussi (GF-24), codes seulement.
            emit(Event("resolution.warning", {"code": "turn_review", "verdict": "late", "stage": 2,
                                              "reasons": sorted(set(due[2])), "duration_ms": 0}, "gm"))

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
            reviewer = getattr(self, "reviewer", None)
            anticipation = getattr(self, "anticipation", None)
            for task in [*self._tasks, *(reviewer._tasks if reviewer is not None else ()),
                         *(anticipation._tasks if anticipation is not None else ())]:
                task.cancel()
        if self.media is not None:
            self.media.cancel_watchers()  # suivi de jobs media : jamais attendu à l'arrêt

    async def drain(self) -> None:
        """Attend les tâches de fond (tests, arrêt propre), relevés de mémoire de campagne compris (lancés à la fin des tours)."""
        reviewer = getattr(self, "reviewer", None)
        anticipation = getattr(self, "anticipation", None)
        while (self._tasks or self.campaign_memory is not None and self.campaign_memory._tasks
               or reviewer is not None and reviewer._tasks or anticipation is not None and anticipation._tasks):
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            if anticipation is not None:
                await anticipation.drain()  # préparation anticipée lancée par les tours
            if reviewer is not None:
                await reviewer.drain()  # relectures tardives (étage 2) lancées par les tours
            await asyncio.sleep(0)  # Python 3.13 : un gather de tâches finies ne cède pas la main ; laisse tourner les rappels de fin
            if self.campaign_memory is not None:
                await self.campaign_memory.drain()


NOTHING_TO_CORRECT = {"fr": "Il n'y a pas encore de narration à corriger.", "en": "There is no narration to correct yet."}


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
