"""Passerelle LLM : modèle par rôle, budget, sortie structurée validée, boucle d'outils."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import re
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

from rpg_gm_agents.config import Price, Settings
from rpg_gm_agents.errors import BudgetExceeded, ConfigError, HandedOver, InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.budget import TurnBudget, cost_eur
from rpg_gm_agents.llm.members import NO_RELIEF
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.sante import AI_PROVIDERS, SLOW_S
from rpg_gm_agents.llm.types import LLMProvider, LLMRequest, LLMResponse, Message, ToolSpec, Usage

T = TypeVar("T", bound=BaseModel)
ToolExecutor = Callable[[str, dict], Awaitable[str]]
FREE = Price(0.0, 0.0)


@dataclass
class TurnSignals:
    """Messages d'erreur guidés, lot 1 (ME-11) : le tour en cours écoute les signaux du fournisseur (`provider.waiting`,
    `provider.retrying`) pour les montrer à la table. `live` retombe à la fin du tour : les tâches de fond nées du tour
    (médias, mémoire de campagne) héritent du contexte mais ne sont plus surveillées."""
    emit: Callable[[str], None]
    live: bool = True


# Hors tour (préparation, architecte…), personne n'écoute : aucun signal et aucun appel coupé pour silence.
provider_signal: ContextVar[Optional[TurnSignals]] = ContextVar("provider_signal", default=None)
# Pannes passagères (réseau, fournisseur muet ou surchargé) : un nouvel essai du même appel avant toute relève.
RETRY = ("llm_unavailable",)


class ProviderSilent(LLMUnavailable):
    """Appel abandonné après `silence_s` sans réponse : panne passagère, mais la requête est partie (facturable)."""

    def __init__(self):
        super().__init__("LLM provider silent")


def watched() -> Optional[TurnSignals]:
    hook = provider_signal.get()
    return hook if hook is not None and hook.live else None


def signal(name: str) -> None:
    hook = watched()
    if hook is None:
        return
    try:
        hook.emit(name)
    except Exception as error:  # noqa: BLE001 - un signal perdu ne casse jamais le tour
        log_event("llm.signal_failed", logging.WARNING, signal=name, error_type=type(error).__name__)


def estimate_input_tokens(messages: list[Message], tools: list[ToolSpec], schema: dict | None) -> int:
    """Estimation prudente (1 jeton pour 3 caractères) : messages, appels d'outils, outils et schéma."""
    chars = 0
    for m in messages:
        chars += len(m.content or "") + 16
        chars += sum(len(c.name) + len(json.dumps(c.arguments)) for c in m.tool_calls)
    chars += sum(len(t.name) + len(t.description) + len(json.dumps(t.parameters)) for t in tools)
    if schema is not None:
        chars += len(json.dumps(schema))
    return max(1, chars // 3 + 1)


@dataclass
class CallRecord:
    role: str
    model: str
    usage: Usage
    cost_eur: float
    duration_ms: int
    provider: str = ""
    failed: bool = False  # facturé mais inutilisable (refus, sortie invalide)
    fallback: str = ""  # servi par le faux fournisseur au lieu de Claude API : raison de la bascule (voir llm/guard.py)


@dataclass
class LLMClient:
    provider: LLMProvider
    settings: Settings
    calls: list[CallRecord] = field(default_factory=list)
    failures: list[tuple[str, int]] = field(default_factory=list)  # (rôle, durée ms) des appels échoués ou annulés
    # Suivi des coûts (voir costs.CostLedger) : appelé pour chaque appel facturé, réussi ou non. Ne doit jamais casser un tour.
    on_call: Optional[Callable[[CallRecord], None]] = None
    # Plafonds du crédit Claude API (llm/guard.ClaudeGuard) : au-delà, ou API en panne, le faux fournisseur réactif répond.
    guard: Any = None
    # Fournisseur de la partie (llm/members.MemberRouter) : clé du membre désigné et accepté, plafonds vérifiés au hub.
    router: Any = None
    _fake: Optional[LLMProvider] = field(default=None, init=False, repr=False)
    _free_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _free_next: float = field(default=0.0, init=False, repr=False)

    def _notify(self, record: CallRecord) -> None:
        if self.on_call is None:
            return
        try:
            self.on_call(record)
        except Exception as error:  # noqa: BLE001 - le suivi est secondaire : le tour continue
            log_event('llm.cost.record_failed', role=record.role, model=record.model, error_type=type(error).__name__)

    def _price(self, model: str, provider: LLMProvider | None = None) -> Optional[Price]:
        provider = provider or self.provider
        if provider.name in ("fake", "none"):
            return FREE
        price = self.settings.prices.get(model)
        if price is not None and provider.name == "anthropic":
            return price.with_claude_cache_defaults()
        return price

    async def complete(self, role: str, messages: list[Message], budget: TurnBudget, *,
                       tools: list[ToolSpec] | None = None, response_model: Type[BaseModel] | None = None,
                       max_tokens: int = 1024, temperature: float = 0.2, route=None) -> LLMResponse:
        if self.settings.free_only:
            # Free OpenRouter variants share a 20 requests/minute account quota.
            # Serialize this process and space starts; reauthorize AFTER waiting
            # inside _complete, so a revoked user cannot use a queued request.
            async with self._free_lock:
                for attempt in range(2):
                    await asyncio.sleep(max(0.0, self._free_next-time.monotonic()))
                    try:
                        return await self._complete(role, messages, budget, tools=tools, response_model=response_model,
                                                    max_tokens=max_tokens, temperature=temperature, route=route)
                    except LLMUnavailable as error:
                        if attempt or error.retry_after is None:
                            raise
                        # Only explicit HTTP rejection is retryable. _complete
                        # reauthorizes and reserves again AFTER this wait.
                        signal("provider.retrying")
                        await asyncio.sleep(error.retry_after)
                    finally:
                        # Authorization may take longer than the pacing window.
                        # Space from completion so slow auth cannot bunch HTTP starts.
                        self._free_next = time.monotonic()+3.1
        return await self._complete(role, messages, budget, tools=tools, response_model=response_model,
                                    max_tokens=max_tokens, temperature=temperature, route=route)

    async def _complete(self, role: str, messages: list[Message], budget: TurnBudget, *,
                        tools: list[ToolSpec] | None = None, response_model: Type[BaseModel] | None = None,
                        max_tokens: int = 1024, temperature: float = 0.2, fallback: str = "", route=None) -> LLMResponse:
        self.settings.validate_free_only()
        if budget.authorize:
            await budget.authorize()
        demo = budget.session.demo
        # Partie de démo du hub : toujours le faux fournisseur réactif, sans clé ni membre désigné (PRS-7). En production,
        # c'est la seule partie qu'il sert, avec la bascule du crédit Claude API de la préprod (llm/guard.py).
        # `route` imposée : la clé d'un membre choisie par l'appelant (relecture de la passerelle, GF-21), sans relève.
        fixed = route is not None
        if not fixed:
            route = None if fallback or demo or self.router is None else await self.router.route(budget.session.session_id)
        retried = False
        while True:
            try:
                return await self._attempt(route, role, messages, budget, tools=tools, response_model=response_model,
                                           max_tokens=max_tokens, temperature=temperature, fallback=fallback)
            except LLMUnavailable as error:
                if not retried and self._retries_now(error):
                    # ME-11 : fournisseur muet ou en panne passagère : un nouvel essai, annoncé, avant la relève.
                    retried = True
                    signal("provider.retrying")
                    continue
                if route is None or fixed or isinstance(error, HandedOver) or error.reason in NO_RELIEF:
                    raise
                # Relève (lot 4, FIP-17) : le même appel, avec le même état, part au maillon suivant de la chaîne de
                # l'hôte ; le tour en cours se termine avec lui. Sans maillon : HandedOver, la table passe la main.
                route = await self.router.relieve(budget.session.session_id, route, error.reason)

    def _retries_now(self, error: LLMUnavailable) -> bool:
        """Nouvel essai immédiat (ME-11) d'une panne passagère. En mode gratuit, une panne HTTP n'est réessayée que par
        `complete`, après le délai `Retry-After` et sous le quota partagé ; seul le silence l'est ici."""
        if isinstance(error, HandedOver) or error.reason not in RETRY:
            return False
        return not self.settings.free_only or isinstance(error, ProviderSilent)

    async def _attempt(self, route, role: str, messages: list[Message], budget: TurnBudget, *, tools, response_model,
                       max_tokens: int, temperature: float, fallback: str) -> LLMResponse:
        demo = budget.session.demo
        if route is not None:
            # Partie d'un membre : le modèle choisi par l'hôte pour tous les rôles (FIP-5), jamais de faux fournisseur.
            # Son argent est protégé par ses plafonds au hub (en dollars) : le budget du tour ne garde que les jetons.
            if route.price is None:
                raise BudgetExceeded("Unknown model price: call refused", reason="unknown_price")
            model, provider, guard, price = route.model, None, None, FREE
        else:
            model = budget.models[role] if budget.models is not None else self.settings.model_for(role)
            if budget.models is not None and model != self.settings.model_for(role):
                # The selection may have been withdrawn since this operation started. Fail closed; never fallback.
                from rpg_gm_agents.model_selection import validate_selection
                validate_selection(self.settings, model)
            provider = self._fallback_provider() if fallback or demo else self.provider
            if provider.name == "fake" and not (demo or fallback) and self.settings.env == "production":
                raise LLMUnavailable("The fake provider only plays the demo in production", reason="fake_in_production")
            guard = self.guard if not fallback and provider.name == "anthropic" else None
            price = self._price(model, provider)
        schema = response_model.model_json_schema() if response_model else None
        est_input = estimate_input_tokens(messages, tools or [], schema)
        res = budget.reserve(price, est_input, max_tokens)
        lease = None
        if route is not None:
            held = (res.est_input * route.price.worst_input + res.max_tokens * route.price.output) / 1_000_000
            try:
                lease = await self.router.lease(route, held)  # plafonds du membre vérifiés avant l'appel
            except BaseException:
                budget.cancel(res)
                raise
            provider = lease.provider
        try:
            return await self._call(role, model, provider, guard, lease, res, messages, budget, tools=tools,
                                    response_model=response_model, schema=schema, max_tokens=max_tokens,
                                    temperature=temperature, fallback=fallback)
        finally:
            if lease is not None:
                await lease.close()  # la clé déchiffrée ne survit pas à l'appel

    async def _call(self, role, model, provider, guard, lease, res, messages, budget, *, tools, response_model, schema,
                    max_tokens, temperature, fallback) -> LLMResponse:
        label = lease.label if lease is not None else provider.name
        bill = lease.route.price if lease is not None else res.price  # clé d'un membre : son tarif, en dollars
        # Page santé : compteurs par nom technique du fournisseur (jamais le libellé du membre), rôle et partie.
        sante = functools.partial(AI_PROVIDERS.record, provider.name, role, budget.session.session_id)
        if guard is not None:
            reason = guard.admit(res.held_eur)
            if reason:
                sante(relay=True)
                budget.cancel(res)
                return await self._fall_back(reason, role, model, messages, budget, tools=tools,
                                             response_model=response_model, max_tokens=max_tokens, temperature=temperature)
        req = LLMRequest(model=model, messages=messages, tools=tools or [], role=role, temperature=temperature,
                         max_tokens=res.max_tokens, response_schema=schema)
        t0 = time.monotonic()
        try:
            resp = await self._answer(provider.complete(req))
        except (asyncio.CancelledError, ProviderSilent) as stopped:
            # Annulé, ou abandonné pour silence : la requête est partie, le fournisseur a pu facturer l'entrée.
            silent = isinstance(stopped, ProviderSilent)
            sante(call=True, error=silent, slow=silent or time.monotonic() - t0 > SLOW_S)
            budget.record_cancelled(res)  # la requête est partie : le fournisseur a pu facturer l'entrée
            estimate = Usage(res.est_input, 0)
            billed = cost_eur(bill, estimate)
            self._notify(CallRecord(role, model, estimate, billed, int((time.monotonic() - t0) * 1000), label,
                                    failed=True))
            self.failures.append((role, int((time.monotonic() - t0) * 1000)))
            if guard is not None:
                guard.settle(res.held_eur, billed)
            if lease is not None:
                lease.settle_later(estimate, billed)
            raise
        except BaseException as error:
            self.failures.append((role, int((time.monotonic() - t0) * 1000)))
            sante(call=True, error=True, slow=time.monotonic() - t0 > SLOW_S)
            if getattr(error, 'response_received', False):
                usage = getattr(error, 'response_usage', None)
                if not isinstance(usage, Usage) or not usage.valid():
                    usage = Usage(res.est_input, res.max_tokens)
                log_event('llm.response.failed', role=role, model=model,
                          reason=getattr(error, 'response_stage', 'unknown'),
                          tokens_in=usage.input_tokens, tokens_out=usage.output_tokens)
                billed = cost_eur(bill, usage)
                self._notify(CallRecord(role, model, usage, billed, int((time.monotonic() - t0) * 1000), label,
                                        failed=True))
                if guard is not None:
                    guard.settle(res.held_eur, billed)
                    guard.check_alerts()
                if lease is not None:
                    await lease.settle(usage, billed)
                budget.record(res, usage)
            else:
                budget.cancel(res)
                if lease is not None:
                    await lease.settle(Usage(0, 0), 0.0)
                if guard is not None:
                    guard.settle(res.held_eur, 0.0)
                    reason = guard.api_failed(error)
                    if reason:
                        sante(relay=True)
                        return await self._fall_back(reason, role, model, messages, budget, tools=tools,
                                                     response_model=response_model, max_tokens=max_tokens,
                                                     temperature=temperature)
            raise
        usage = resp.usage
        if not isinstance(usage, Usage) or not usage.valid():
            # Fournisseur muet sur la consommation : on impute le pire cas réservé (jamais zéro).
            usage = Usage(res.est_input, res.max_tokens)
        duration = int((time.monotonic() - t0) * 1000)
        sante(call=True, slow=duration > SLOW_S * 1000)
        billed = cost_eur(bill, usage)
        if not fallback:  # le faux fournisseur de repli ne coûte rien : seule sa ligne de bascule entre au suivi
            self._notify(CallRecord(role, model, usage, billed, duration, label))
        if guard is not None:
            guard.settle(res.held_eur, billed)
            guard.check_alerts()  # sans attente : la remise à Paperclip part en tâche de fond
        if lease is not None:
            await lease.settle(usage, billed)  # rapprochement : le coût réel remplace l'estimation au hub
        cost = budget.record(res, usage)
        resp.usage = usage
        self.calls.append(CallRecord(role, model, resp.usage, billed if lease is not None else cost, duration, label,
                                     fallback=fallback))
        if budget.authorize:
            await budget.authorize()
        return resp

    async def _answer(self, call: Awaitable[LLMResponse]) -> LLMResponse:
        """Pendant un tour (ME-11) : un appel lent est signalé, un appel muet est abandonné (panne passagère, sans
        facturation connue) ; hors tour, l'appel garde le seul délai du fournisseur."""
        if watched() is None:
            return await call
        task = asyncio.ensure_future(call)
        try:
            done, _ = await asyncio.wait({task}, timeout=self.settings.waiting_s)
            if not done:
                signal("provider.waiting")
                done, _ = await asyncio.wait({task}, timeout=max(0.0, self.settings.silence_s - self.settings.waiting_s))
            if not done:
                raise ProviderSilent()
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task  # la requête abandonnée est close avant que la clé du membre le soit

    def _fallback_provider(self) -> LLMProvider:
        if self._fake is None:
            from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
            self._fake = ReactiveFakeProvider()
        return self._fake

    async def _fall_back(self, reason: str, role: str, model: str, messages: list[Message], budget: TurnBudget,
                         **kw) -> LLMResponse:
        """Bascule sur le faux fournisseur réactif, sans erreur (CA-8) ; la bascule entre au suivi des coûts."""
        self._notify(CallRecord(role, model, Usage(0, 0), 0.0, 0, "fake", fallback=reason))
        return await self._complete(role, messages, budget, fallback=reason, **kw)

    async def structured(self, role: str, messages: list[Message], model_cls: Type[T], budget: TurnBudget, *,
                         max_tokens: int = 1024, temperature: float = 0.0, retries: int = 1, route=None) -> T:
        """Sortie structurée validée par pydantic ; une relance avec rappel du schéma, puis InvalidModelOutput."""
        msgs = list(messages)
        for attempt in range(retries + 1):
            resp = await self.complete(role, msgs, budget, response_model=model_cls, max_tokens=max_tokens,
                                       temperature=temperature, route=route)
            try:
                return model_cls.model_validate_json(resp.content or "")
            except ValidationError:
                if attempt == retries:
                    break
                msgs = msgs + [Message("assistant", resp.content or ""),
                               Message("user", "Invalid output. Reply with JSON matching the schema exactly.")]
        raise InvalidModelOutput()

    async def run_tools(self, role: str, messages: list[Message], tools: list[ToolSpec], execute: ToolExecutor,
                        budget: TurnBudget, *, max_rounds: int = 6, max_tokens: int = 1024,
                        finish_without_tools: bool = False) -> tuple[LLMResponse, list[Message]]:
        """Boucle appel de modèle ↔ outils. `execute` ne doit lever que des erreurs sûres ; une exception
        d'outil est renvoyée au modèle sous forme de message générique, sans trace. `finish_without_tools` : des outils
        qui n'aboutissent pas n'arrêtent pas l'appel, le modèle donne sa réponse sans outils (narrateur, YVE-301)."""
        msgs = list(messages)
        seen: set[str] = set()
        allowed = {t.name for t in tools}
        stalled = 0
        for _ in range(max_rounds):
            progress = False
            resp = await self.complete(role, msgs, budget, tools=tools, max_tokens=max_tokens)
            if not resp.tool_calls:
                return resp, msgs
            msgs.append(Message("assistant", resp.content, tool_calls=resp.tool_calls, provider_blocks=resp.provider_blocks))
            for call in resp.tool_calls:
                if call.name not in allowed:
                    # Outil inventé ou d'un autre rôle : jamais exécuté ; le modèle est renseigné et le tour continue
                    # (la boucle reste bornée par max_rounds). Le nom fourni n'est répété qu'assaini et tronqué.
                    safe = re.sub(r"[^A-Za-z0-9_.-]", "", str(call.name))[:48]
                    msgs.append(Message("tool", json.dumps({"error": {"code": "tool_not_allowed", "message":
                                        f"Unknown or forbidden tool '{safe}'. You may only call: {', '.join(sorted(allowed)) or 'none'}."}}),
                                        tool_call_id=call.id, name=safe or "unknown"))
                    continue
                key = call.name + json.dumps(call.arguments, sort_keys=True, default=str)
                if key in seen:  # un modèle faible rejoue le même appel jusqu'au plafond de tours : on le lui dit, sans exécuter
                    msgs.append(Message("tool", '{"error": "repeated_call", "message": "Identical call already made this turn: '
                                                'reuse its earlier result or give your final answer now."}',
                                        tool_call_id=call.id, name=call.name))
                    continue
                seen.add(key)
                try:
                    out = await execute(call.name, call.arguments)
                except BudgetExceeded:
                    raise
                except Exception:  # noqa: BLE001 - le modèle ne voit jamais le détail de l'exception
                    out = '{"error": "tool_failed"}'
                try:
                    decoded = json.loads(out)
                    failed = isinstance(decoded, dict) and 'error' in decoded
                except (ValueError, TypeError):
                    failed = False
                progress = progress or not failed
                msgs.append(Message("tool", out, tool_call_id=call.id, name=call.name))
            stalled = 0 if progress else stalled + 1
            if stalled >= 2:
                if not finish_without_tools:
                    raise InvalidModelOutput('Tool arguments did not make progress', reason='tool_no_progress')
                msgs.append(Message("user", "Your tool calls did not succeed: give your final answer now, without tools."))
                return await self.complete(role, msgs, budget, max_tokens=max_tokens), msgs
        raise InvalidModelOutput("Too many tool rounds", reason="tool_loop_exceeded")
