"""Relecture des narrations du Claude MJ dans la passerelle MCP (CDC garde-fous de table, lot 7, GF-21).

Le Claude d'un membre narre par `gm_narrate`. Avant que le texte parte à la table, la passerelle le relit comme un tour du
MJ IA intégré (`turn_review.py`) :
- citations : l'argument `cites` de l'outil (mêmes clés que la ligne CITE du narrateur), sinon une ligne CITE du texte,
  toujours retirée du texte publié ;
- faits : mémoire de campagne, scénario et scène en cours, jetons de la table (lus avec le jeton de service), limites
  regroupées de la table. Ils sont lus dès qu'un événement arrive (`gm_wait_for_event`), pour que les caches soient
  chauds quand Claude narre ;
- étage 1 (code) : PNJ mort ou absent, secret non révélé, thème en ligne ou voile décrit → refus rendu à Claude avec sa
  raison (`turn_review_refused`), qui réécrit. Encore refusé au même tour : les phrases en cause sont retirées et le tour
  part (GF-20) ;
- étage 2 (petit modèle) seulement si une clé est disponible pour la partie : la clé d'un membre dans la chaîne de
  fournisseurs que l'hôte a choisie au hub, ou la clé du serveur hors production. Jamais l'abonnement Claude d'un
  membre, qui ne sert que son application. Sans clé, un doute de l'étage 1 laisse partir le tour ;
- relecture en panne ou trop lente (~300 ms) : le tour part. Un étage 2 tardif qui refuse demande une correction au
  prochain `gm_wait_for_event` (`review_correction`).

Raisons rendues à Claude : nom et id d'un PNJ, ou id d'un thème de la liste ; jamais un joueur ni un texte libre.
Journal `claude.review` : verdict, étage, durée et codes de refus seulement.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from rpg_gm_agents.agents.narrator import FALLBACK
from rpg_gm_agents.claude_play import PlayContext, PlayRefused
from rpg_gm_agents.config import Limits
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.members import KEY_KINDS, Route
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.turn_review import Facts, Known, TurnReviewer, citations, split_citations, strip_passages

SERVER = "server"  # clé du serveur (hors production) : le client choisit lui-même le fournisseur
REVIEW_LIMITS = Limits(6_000, 6_000, 0.02, 0.02)  # une question oui/non sur une narration de 8 000 caractères au plus
MAX_STATE = 512  # (membre, table) gardés pour les refus et les corrections dus

Read = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class ReviewRefused(PlayRefused):
    """Narration refusée par la relecture : la raison va à Claude, jamais à la table."""

    def __init__(self, reasons: list[str]):
        super().__init__("turn_review_refused")
        self.reasons = reasons


def _keep(store: dict, key, value) -> None:
    store.pop(key, None)
    if len(store) >= MAX_STATE:
        store.pop(next(iter(store)))
    store[key] = value


class GatewayReview:
    def __init__(self, reviewer: TurnReviewer, llm):
        self.reviewer, self.llm = reviewer, llm
        self.refused: dict[tuple[str, str], tuple[Any, list[str]]] = {}  # (membre, table) → (tour, codes du refus)
        self.corrections: dict[tuple[str, str], list[str]] = {}  # refus tardif de l'étage 2, à corriger
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    def context(ctx: PlayContext, session: str) -> CallContext:
        return CallContext(view="gm", session_id="claude:" + session, campaign_ref=ctx.campaign_ref,
                           universe_ref=ctx.universe_ref, edition_id=ctx.edition_id, lang=ctx.lang,
                           request_id=ctx.request_id)

    def facts(self, ctx: PlayContext, session: str, read: Read) -> Facts:
        """Faits de la table pour ce tour, lus en tâche de fond : scènes préparées, puis mémoire, scénario, jetons, limites."""
        partial, call = Known(), self.context(ctx, session)

        async def run() -> Known:
            try:
                overview = await read("get_prepared_scenes", {"session_id": session, "lang": ctx.lang})
            except Exception:  # noqa: BLE001 - scènes illisibles : présence non vérifiée, le reste l'est
                overview = None
            return await self.reviewer.known(call, overview, partial,
                                             snapshot=lambda: read("get_table_state", {"session_id": session}),
                                             vision=lambda: read("get_party_vision", {"session_id": session}))
        return Facts(self._spawn(run()), partial)

    async def key(self, session: str) -> Route | str | None:
        """Clé disponible pour la partie (GF-21) : celle d'un membre de la chaîne de l'hôte, utilisable et au tarif connu,
        sinon celle du serveur quand aucun fournisseur n'est imposé ; None : pas d'étage 2."""
        router = getattr(self.llm, "router", None)
        if router is not None:
            try:
                data = await router.selection("session/" + session)
            except Exception:  # noqa: BLE001 - hub injoignable : pas d'étage 2, jamais de blocage
                return None
            if data.get("configured"):
                for position, item in enumerate(data.get("chain") or []):
                    if isinstance(item, dict) and item.get("usable") and item.get("mode") in KEY_KINDS:
                        route = Route("session/" + session, str(item.get("user_id")), str(item["mode"]),
                                      str(item.get("model") or ""), position)
                        if route.price is not None:
                            return route
                return None
            if router.members_only:
                return None
        return SERVER if self.llm.provider.name not in ("fake", "none") else None

    async def narrate(self, ctx: PlayContext, session: str, turn: Any, args: dict[str, Any], read: Read):
        """Texte à publier et bilan pour Claude (None quand le tour passe du premier coup) ; lève ReviewRefused."""
        text, cites = split_citations(args["text"])
        if isinstance(args.get("cites"), dict):
            cites = citations(args["cites"])
        member = (ctx.operator_sub, session)
        earlier = self.refused.get(member)
        retry = earlier is not None and earlier[0] == turn
        t0 = time.monotonic()
        verdict, stage = "unavailable", 0
        codes: list[str] = []
        try:
            facts = self.facts(ctx, session, read)
            deadline = t0 + self.reviewer.cap_s
            try:
                # Abritée du délai : la lecture au hub va au bout et remplit le cache de la sélection pour les tours suivants.
                party = await asyncio.wait_for(asyncio.shield(self._spawn(self.key(session))),
                                               max(0.0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                party = None
            found, late = await self.reviewer.check(
                text, cites, self.context(ctx, session), facts, SessionBudget(REVIEW_LIMITS).open_turn(), deadline,
                stage2=party is not None, route=party if isinstance(party, Route) else None)
            stage, codes = found.stage, [p.code for p in found.problems]
            if late is not None:
                self._follow(member, late)
                verdict = "late"
            elif found.verdict == "refused" and not retry:
                _keep(self.refused, member, (turn, codes))
                verdict = "refused"
                raise ReviewRefused([p.reason() for p in found.problems])
            elif found.verdict == "refused":
                verdict = "stripped"
                text = strip_passages(text, found.problems) or FALLBACK.get(ctx.lang, FALLBACK["en"])
            else:
                verdict = "pass" if found.verdict in ("pass", "unsure") else found.verdict
        except ReviewRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - relecture en panne : le tour part (GF-19)
            log_event("claude.review_failed", error_type=type(exc).__name__, request_id=ctx.request_id)
            verdict = "unavailable"
        finally:
            log_event("claude.review", code=verdict, stage=stage, duration_ms=int((time.monotonic() - t0) * 1000),
                      reason=",".join(sorted(set(codes))) or None, request_id=ctx.request_id)
        if retry and verdict != "stripped":  # après un retrait, le même tour rejoué est retiré de même (même opération)
            self.refused.pop(member, None)
            verdict, codes = "rewritten", earlier[1]
        report = {"verdict": verdict, "reasons": sorted(set(codes))} if verdict in ("rewritten", "stripped") else None
        return text, report

    def _follow(self, member: tuple[str, str], task: asyncio.Task) -> None:
        def done(t: asyncio.Task) -> None:
            try:
                found = t.result()
            except BaseException as exc:  # noqa: BLE001
                log_event("claude.review_failed", error_type=type(exc).__name__)
                return
            log_event("claude.review", code="late_" + found.verdict, stage=2,
                      reason=",".join(sorted({p.code for p in found.problems})) or None)
            if found.verdict == "refused":
                _keep(self.corrections, member, [p.reason() for p in found.problems])
        task.add_done_callback(done)

    def correction(self, operator_sub: str, session: str) -> list[str] | None:
        """Refus tardif de l'étage 2 pas encore rendu à Claude, une seule fois."""
        return self.corrections.pop((operator_sub, session), None)
