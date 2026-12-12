"""Le MJ IA d'une partie tourne avec le fournisseur d'un membre (CDC Fournisseurs d'IA en production, lots 2 et 3).

L'hôte choisit au hub la façon (abonnement Claude, clé Claude API, clé OpenRouter), le modèle et le membre qui fournit ;
ce membre doit avoir accepté. Pour une séance liée à une partie du hub, chaque appel de modèle :

1. lit au hub la sélection de la séance (`POST /api/v1/ai-providers/selection`, gardée `SELECTION_CACHE_S` secondes) ;
2. réserve au hub l'estimation de l'appel, pire cas avec marge (`MARGIN`), sous les plafonds du membre (FIP-15), et
   reçoit en retour le texte chiffré de sa clé (`POST /api/v1/ai-providers/credential`) : sans accord accepté, clé
   supprimée ou plafond atteint, le hub refuse et rien n'est envoyé au fournisseur ; un retrait vaut donc dès l'appel
   suivant ;
3. déchiffre la clé avec la clé maître (`GM_AGENTS_PROVIDER_KEY_FILE`, la même que `HUB_PROVIDER_KEY_FILE`) au moment de
   l'appel seulement, l'appelle, puis l'oublie : jamais en base, dans un journal, une réponse ou une consigne (FIP-7) ;
4. rapproche la réservation du coût calculé sur l'usage renvoyé par le fournisseur (`POST /api/v1/ai-providers/usage`).

Jamais de faux fournisseur pour une partie d'un membre, et en production aucun fournisseur par défaut (FIP-3) : une
séance sans fournisseur choisi et accepté n'appelle aucun modèle.

Relève (lot 4, FIP-17 à FIP-20) : plafond atteint, clé refusée, crédit épuisé, accord retiré ou erreur du fournisseur, la
séance passe au maillon suivant utilisable de la chaîne de l'hôte (`ProviderRelief`), le même appel est rejoué avec lui
(le tour en cours se termine, avec le même état) et la table l'annonce sans montant. Sans maillon utilisable, ou vers un
abonnement Claude (passerelle MCP), le MJ IA interne passe la main (`HandedOver`) : la table la donne à l'hôte ou au Claude
du membre.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlmodel import Field, Session, SQLModel, select

from rpg_gm_agents.config import Price, Settings
from rpg_gm_agents.db import utcnow
from rpg_gm_agents.errors import ConfigError, HandedOver, LLMUnavailable
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.llm.types import LLMProvider, Usage

# Tarifs publics en dollars par million de jetons des modèles de la liste courte du hub (FIP-5) ; OpenRouter facture les
# modèles Anthropic au prix d'Anthropic. Un modèle absent d'ici n'est jamais appelé (BudgetExceeded unknown_price).
MEMBER_PRICES = {
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": Price(2.00, 10.00, 0.20, 2.50),
    "anthropic/claude-haiku-5.5": Price(0.10, 0.50, 0.01, 0.125),
    "anthropic/claude-sonnet-5.5": Price(2.00, 10.00, 0.20, 2.50),
}
KEY_KINDS = ("claude_api", "openrouter")
MARGIN = 1.25  # marge de sécurité sur l'estimation réservée (CDC §11 : coût estimé différent du coût facturé)
SELECTION_CACHE_S = 15.0
# Raison de relève (journal de l'hôte, annonce) d'après le refus d'un appel ; tout autre refus du fournisseur (réseau,
# limite d'usage, réponse inexploitable) est une erreur du fournisseur (« provider_error »).
RELIEF = {"provider_session_cap": "cap", "provider_month_cap": "cap", "ai_provider_not_accepted": "withdrawn",
          "ai_provider_key_missing": "key_refused", "provider_keys_disabled": "key_refused", "llm_rejected": "key_refused",
          "host_request": "host"}
# Refus sans relève : le hub injoignable ne dit rien du fournisseur (la chaîne est inconnue), une partie sans choix de
# l'hôte ou jouée par la passerelle n'a pas de chaîne pour le MJ IA interne.
NO_RELIEF = ("ai_provider_hub_unavailable", "no_ai_provider", "ai_provider_subscription")
HUMAN = -1  # position de la séance quand plus aucun maillon n'est utilisable : MJ humain


class ProviderRelief(SQLModel, table=True):
    """Journal de relève d'une séance (CDC §9) : horodatage, raison, fournisseurs précédent et suivant ; jamais de
    montant. La dernière ligne donne le maillon courant de la chaîne (`position`, `HUMAN` après la dernière relève)."""
    __tablename__ = "provider_relief"
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(index=True, foreign_key="game_session.id")
    at: datetime = Field(default_factory=utcnow)
    reason: str  # cap | withdrawn | key_refused | provider_error | host | resumed
    cause: str = ""  # raison technique d'origine (journal de l'hôte)
    from_user: Optional[str] = None
    from_name: Optional[str] = None
    from_mode: Optional[str] = None
    from_model: Optional[str] = None
    from_model_name: Optional[str] = None
    to_user: Optional[str] = None  # None : plus de relève, MJ humain
    to_name: Optional[str] = None
    to_mode: Optional[str] = None
    to_model: Optional[str] = None
    to_model_name: Optional[str] = None
    position: int = 0

    def side(self, prefix: str) -> dict[str, Any] | None:
        user = getattr(self, prefix + "_user")
        return None if user is None else {"member": getattr(self, prefix + "_name"), "user_id": user,
                                          "provider": getattr(self, prefix + "_mode"),
                                          "model": getattr(self, prefix + "_model"),
                                          "model_name": getattr(self, prefix + "_model_name")}


class HostReliefReceipt(SQLModel, table=True):
    """Relève demandée par l'hôte (Messages d'erreur guidés, lot 1, ME-5) : une opération n'est appliquée qu'une fois."""
    __tablename__ = "provider_relief_receipt"
    session_id: str = Field(foreign_key="game_session.id", primary_key=True)
    operation_id: str = Field(primary_key=True)
    outcome: str  # key | human


def relief_reason(cause: str) -> str:
    return RELIEF.get(cause, "provider_error")


def load_master_key(path: str | None):
    """Clé maître Fernet (fichier privé 0600). Absente : None, gm-agents démarre mais aucune clé de membre ne sert
    (`provider_keys_disabled`), comme le hub sans clé maître ; présente mais refusée ou mal formée : démarrage refusé."""
    if not path:
        return None
    from cryptography.fernet import Fernet
    from rpg_kit.secrets import PrivateFileError, read_private_file
    try:
        key = read_private_file(path, 129).strip()
    except PrivateFileError as error:
        if error.reason == "missing":
            log_event("llm.member.keys_disabled", logging.WARNING, reason="missing")
            return None
        raise ConfigError(f"GM_AGENTS_PROVIDER_KEY_FILE is refused ({error.reason})", reason="provider_key_file") from None
    try:
        if len(key) != 44:
            raise ValueError("invalid length")
        return Fernet(key)
    except Exception as error:  # jamais le contenu de la clé
        raise ConfigError(f"GM_AGENTS_PROVIDER_KEY_FILE is unusable ({type(error).__name__})",
                          reason="provider_key_file") from None


def refused(reason: str) -> LLMUnavailable:
    return LLMUnavailable("The game's AI provider cannot be used", reason=reason)


@dataclass(frozen=True)
class Route:
    """Le fournisseur d'une séance : la clé de quel membre, quelle façon, quel modèle ; son maillon dans la chaîne."""
    hub_session: str
    user_id: str
    kind: str
    model: str
    position: int = 0

    @property
    def price(self) -> Price | None:
        return MEMBER_PRICES.get(self.model)


class HubProviders:
    """Routes de service du hub (jeton machine `hub:membership`) : sélection, texte chiffré avec réservation, usage."""

    def __init__(self, hub_url: str, tokens, *, http: httpx.AsyncClient | None = None):
        self._url = hub_url.rstrip("/")
        self._tokens = tokens
        self._http = http or httpx.AsyncClient(timeout=10.0, trust_env=False, follow_redirects=False)

    def __repr__(self) -> str:
        return "HubProviders()"

    async def _post(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        try:
            token = await self._tokens.token("rpg-hub", ["hub:membership"])
            response = await self._http.post(f"{self._url}/api/v1/ai-providers/{path}", json=body,
                                             headers={"Authorization": f"Bearer {token}"})
            return response.status_code, response.json()
        except Exception:  # noqa: BLE001 - jeton, réseau ou réponse illisible : le hub est injoignable pour cet appel
            return 0, None

    async def selection(self, hub_session: str) -> dict[str, Any]:
        status, data = await self._post("selection", {"session_id": hub_session})
        if status != 200 or not isinstance(data, dict):
            raise refused("ai_provider_hub_unavailable")
        return data

    async def credential(self, route: Route, estimate_usd: float) -> tuple[str, str]:
        status, data = await self._post("credential", {
            "user_id": route.user_id, "kind": route.kind, "purpose": "game", "session_id": route.hub_session,
            "model": route.model, "estimate_usd": round(min(max(estimate_usd, 0.000001), 100.0), 6)})
        if status == 200 and isinstance(data, dict) and data.get("ciphertext") and data.get("reservation"):
            return data["ciphertext"], data["reservation"]
        if status == 409:
            details = ((data or {}).get("error") or {}).get("details") or [{}]
            code = details[0].get("code") if isinstance(details[0], dict) else None
            if code in ("provider_session_cap", "provider_month_cap"):
                raise refused(code)
        raise refused({403: "ai_provider_not_accepted", 404: "ai_provider_key_missing"}.get(
            status, "ai_provider_hub_unavailable"))

    async def settle(self, reservation: str, usage: Usage, cost: float) -> None:
        status, _ = await self._post("usage", {
            "reservation": reservation, "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "cache_read_tokens": usage.cache_read_tokens, "cache_write_tokens": usage.cache_write_tokens,
            "cost_usd": round(min(max(cost, 0.0), 100.0), 6)})
        if status != 200:
            raise refused("ai_provider_hub_unavailable")


def member_provider(kind: str, key: str, settings: Settings, http: httpx.AsyncClient | None) -> LLMProvider:
    """Un fournisseur jetable, construit avec la clé déchiffrée pour un seul appel."""
    if kind == "claude_api":
        from rpg_gm_agents.llm.claude_api import ClaudeProvider
        return ClaudeProvider(key, base_url=settings.base_urls.get("anthropic"), timeout=settings.timeout_s,
                              effort=settings.anthropic_effort, thinking=settings.anthropic_thinking)
    from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider
    return OpenAICompatProvider("openrouter", key, base_url=settings.base_urls.get("openrouter"),
                                timeout=settings.timeout_s, client=http)


class Lease:
    """Un appel autorisé : le fournisseur (clé en mémoire le temps de l'appel) et la réservation à rapprocher."""

    def __init__(self, hub: HubProviders, route: Route, provider: LLMProvider, reservation: str):
        self.hub, self.route, self.provider, self.reservation = hub, route, provider, reservation
        self.label = f"member-{provider.name}"  # jamais compté dans le crédit Claude API de la plateforme
        self._settled = False

    async def settle(self, usage: Usage, cost: float) -> None:
        """Ne lève jamais : un rapprochement manqué laisse l'estimation comptée au hub (en faveur du membre)."""
        if self._settled:
            return
        self._settled = True
        try:
            await self.hub.settle(self.reservation, usage, cost)
        except Exception as error:  # noqa: BLE001
            log_event("llm.member.settle_failed", logging.WARNING, error_type=type(error).__name__,
                      reason=getattr(error, "reason", None))

    def settle_later(self, usage: Usage, cost: float) -> None:
        """Appel annulé en vol : rapprochement en tâche de fond, sans retenir l'annulation."""
        try:
            asyncio.get_running_loop().create_task(self.settle(usage, cost))
        except RuntimeError:
            pass

    async def close(self) -> None:
        # Le client Claude (SDK) est propre à l'appel ; OpenRouter passe par le client HTTP partagé du routeur.
        close = getattr(self.provider, "aclose", None) if self.route.kind == "claude_api" else None
        self.provider = None
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


class MemberRouter:
    """Choisit, pour une séance de gm-agents, le fournisseur du membre désigné et accepté (lot 3)."""

    def __init__(self, engine, hub: HubProviders, cipher, settings: Settings, *, members_only: bool,
                 http: httpx.AsyncClient | None = None,
                 factory: Callable[[str, str, Settings, httpx.AsyncClient | None], LLMProvider] = member_provider,
                 clock: Callable[[], float] = time.monotonic,
                 notify: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None):
        self.engine, self.hub, self.cipher, self.settings = engine, hub, cipher, settings
        self.members_only = members_only  # production : aucun fournisseur par défaut pour une partie (FIP-3)
        self.http = http or httpx.AsyncClient(timeout=settings.timeout_s, trust_env=False, follow_redirects=False)
        self.factory, self.clock = factory, clock
        self.notify = notify  # annonce de relève à la table (outil MCP report_provider_relief) ; ne casse jamais un tour
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}  # « Passer à la relève » (relieve_on_request)
        ProviderRelief.__table__.create(engine, checkfirst=True)
        HostReliefReceipt.__table__.create(engine, checkfirst=True)

    def __repr__(self) -> str:
        return "MemberRouter()"

    def hub_session(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        from rpg_gm_agents.table_dice import TableLink
        with Session(self.engine) as s:
            link = s.get(TableLink, session_id)
        return "session/" + str(link.table_session_id) if link else None

    async def selection(self, hub_session: str) -> dict[str, Any]:
        hit = self._cache.get(hub_session)
        if hit and hit[0] > self.clock():
            return hit[1]
        data = await self.hub.selection(hub_session)
        self._cache[hub_session] = (self.clock() + SELECTION_CACHE_S, data)
        if len(self._cache) > 512:
            self._cache.pop(next(iter(self._cache)))
        return data

    async def route(self, session_id: str | None) -> Route | None:
        """None : appel hors partie d'un membre (fournisseur du serveur, hors production). Sinon la route du maillon
        courant de la chaîne (le fournisseur principal tant qu'il n'y a pas eu de relève), ou un refus (LLMUnavailable) :
        jamais de repli silencieux. Un maillon courant devenu inutilisable (accord retiré, membre parti) passe la main."""
        if session_id is None:
            return None  # appel hors séance (architecte, préparation…) : fournisseur du serveur
        hub_session = self.hub_session(session_id)
        data = await self.selection(hub_session) if hub_session else {"configured": False}
        if not data.get("configured"):
            if self.members_only:
                raise refused("no_ai_provider")
            return None
        chain = [item if isinstance(item, dict) else {} for item in data.get("chain") or []]
        last = self.last_relief(session_id)
        position = last.position if last is not None else 0
        if position == HUMAN or position >= len(chain):
            await self.announce(session_id, last)  # rejouée à l'identique si la table l'a manquée
            raise HandedOver(last.cause if last is not None else "no_ai_provider")
        current = chain[position]
        if current.get("mode") not in KEY_KINDS:
            if last is not None and last.reason != "resumed":
                await self.announce(session_id, last)
                raise HandedOver(last.cause)  # relève vers un abonnement Claude : la table l'a confiée à son Claude
            # Abonnement Claude : la partie se joue par la passerelle MCP, depuis l'application Claude du membre.
            raise refused("ai_provider_subscription")
        route = Route(hub_session, str(current["user_id"]), str(current["mode"]), str(current.get("model") or ""),
                      position)
        if not current.get("usable"):
            return await self.relieve(session_id, route, "ai_provider_not_accepted")
        return route

    def last_relief(self, session_id: str) -> ProviderRelief | None:
        with Session(self.engine) as s:
            return s.exec(select(ProviderRelief).where(ProviderRelief.session_id == session_id)
                          .order_by(ProviderRelief.id.desc())).first()

    async def relieve(self, session_id: str, route: Route, cause: str) -> Route:
        """FIP-17 : le maillon `route` est refusé (`cause`) ; la séance passe au suivant utilisable de la chaîne de
        l'hôte, relue au hub sans cache. Rend sa route (clé d'un membre) ; sinon `HandedOver`, après l'annonce à la
        table : abonnement Claude d'un membre, ou MJ humain s'il n'y a plus de relève (FIP-19). Une seule relève par
        maillon refusé, même si plusieurs appels du tour échouent en même temps."""
        if cause in NO_RELIEF:
            raise refused(cause)
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            last = self.last_relief(session_id)
            if (last.position if last is not None else 0) != route.position:
                following = False  # un autre appel du tour a déjà fait la relève de ce maillon
            else:
                following = await self._relieve(session_id, route, cause)
        if following is False:
            return await self.route(session_id)
        if following is None or following[1].get("mode") not in KEY_KINDS:
            raise HandedOver(cause)
        item = following[1]
        return Route(route.hub_session, str(item["user_id"]), str(item["mode"]), str(item.get("model") or ""),
                     following[0])

    async def relieve_on_request(self, session_id: str, operation_id: str) -> str | None:
        """« Passer à la relève » (ME-5) : l'hôte relève tout de suite le fournisseur courant de la chaîne. Rend `key`
        (un autre membre continue), `human` (plus de relève : la table a été prévenue et passe la main, comme FIP-19),
        ou None quand la partie n'a pas de chaîne de fournisseurs (fournisseur du serveur). Rejouée : même réponse."""
        # Un verrou par séance, distinct de celui de `relieve` : une même demande rejouée pendant l'annonce attend son reçu.
        async with self._host_locks.setdefault(session_id, asyncio.Lock()):
            with Session(self.engine) as s:
                old = s.get(HostReliefReceipt, (session_id, operation_id))
            if old is not None:
                return old.outcome
            last = self.last_relief(session_id)
            before = last.position if last is not None else 0
            try:
                route = await self.route(session_id)
                if route is None:
                    return None
                if route.position == before:  # sinon `route` vient de relever un maillon devenu inutilisable
                    await self.relieve(session_id, route, "host_request")
                outcome = "key"
            except HandedOver:
                outcome = "human"
            except LLMUnavailable as error:
                if error.reason not in NO_RELIEF:
                    raise
                return None
            with Session(self.engine) as s:
                s.merge(HostReliefReceipt(session_id=session_id, operation_id=operation_id, outcome=outcome))
                s.commit()
            return outcome

    async def _relieve(self, session_id: str, route: Route, cause: str) -> tuple[int, dict[str, Any]] | None:
        """Écrit la relève au journal et l'annonce ; rend le maillon suivant (position, élément) ou None (MJ humain)."""
        # Hub injoignable : rien n'est écrit ni annoncé, l'appel est refusé comme en dehors d'une relève et la relève
        # sera retentée au prochain appel (une panne du hub ne passe pas la main pour toute la séance).
        data = await self.hub.selection(route.hub_session)
        self._cache[route.hub_session] = (self.clock() + SELECTION_CACHE_S, data)
        chain = [item if isinstance(item, dict) else {} for item in data.get("chain") or []]
        following = next(((i, item) for i, item in enumerate(chain) if i > route.position and item.get("usable")
                          and item.get("mode") in KEY_KINDS + ("claude_subscription",)), None)
        current = chain[route.position] if route.position < len(chain) else {}
        after = following[1] if following else {}
        row = ProviderRelief(session_id=session_id, reason=relief_reason(cause), cause=cause,
                             from_user=route.user_id, from_name=current.get("username"), from_mode=route.kind,
                             from_model=route.model or None, from_model_name=current.get("model_name"),
                             to_user=str(after["user_id"]) if following else None, to_name=after.get("username"),
                             to_mode=after.get("mode"), to_model=after.get("model"), to_model_name=after.get("model_name"),
                             position=following[0] if following else HUMAN)
        with Session(self.engine) as s:
            s.add(row)
            s.commit()
            s.refresh(row)
        log_event("llm.member.relief", logging.WARNING, session_id=session_id, reason=row.reason, code=cause,
                  ok=following is not None)
        await self.announce(session_id, row)
        return following

    async def announce(self, session_id: str, row: ProviderRelief | None) -> None:
        """FIP-18 : la relève annoncée à toute la table, sans montant (la table l'écrit aussi au journal de l'hôte).
        Opération stable par relève : une annonce rejouée ne change rien. Un échec est journalisé sans casser le tour."""
        if self.notify is None or row is None or row.reason == "resumed":
            return
        report = {"operation_id": str(uuid5(NAMESPACE_URL, f"rpg-gm-agents:provider-relief:{session_id}:{row.id}")),
                  "reason": row.reason, "at": row.at.isoformat(), "from_provider": row.side("from"),
                  "to_provider": row.side("to")}
        try:
            await asyncio.wait_for(self.notify(session_id, report), timeout=5)
        except Exception as error:  # noqa: BLE001 - l'annonce est rejouée au prochain appel refusé
            log_event("llm.member.relief_announce_failed", logging.WARNING, session_id=session_id,
                      error_type=type(error).__name__, reason=getattr(error, "reason", None))

    async def reset(self, session_id: str) -> None:
        """Le MJ IA interne reprend la partie après que la main a été passée (MJ humain ou Claude d'un membre) : reprise
        par l'hôte (`/resume`), ou nouveau tour confié par la table, seule autorité sur qui mène (l'hôte repasse au MJ IA
        interne, ou la vigie le choisit). La chaîne repart du fournisseur principal. Sans passage de main, rien ne change
        (une pause de l'hôte ne ramène pas une clé déjà relevée)."""
        last = self.last_relief(session_id)
        if last is None or last.reason == "resumed" or last.position != HUMAN and last.to_mode in KEY_KINDS:
            return
        with Session(self.engine) as s:
            s.add(ProviderRelief(session_id=session_id, reason="resumed", cause="resumed", position=0))
            s.commit()

    async def lease(self, route: Route, held: float) -> Lease:
        """Réserve l'estimation (marge comprise) sous les plafonds du membre, puis déchiffre sa clé pour cet appel."""
        if self.cipher is None:
            raise refused("provider_keys_disabled")
        ciphertext, reservation = await self.hub.credential(route, held * MARGIN)
        try:
            key = self.cipher.decrypt(ciphertext.encode()).decode()
        except Exception:  # noqa: BLE001 - clé maître différente de celle du hub : rien n'est envoyé
            try:
                await self.hub.settle(reservation, Usage(0, 0), 0.0)
            except Exception:  # noqa: BLE001 - l'estimation reste comptée, en faveur du membre
                pass
            raise refused("provider_keys_disabled") from None
        return Lease(self.hub, route, self.factory(route.kind, key, self.settings, self.http), reservation)

    async def gateway_allowed(self, table_session_id: str, operator_sub: str) -> bool:
        """Passerelle MCP (façon « abonnement Claude ») : si l'hôte a choisi un fournisseur pour cette partie, seul le
        membre désigné pour son abonnement, et qui a accepté, la mène depuis son application Claude. Sans choix de
        l'hôte (partie d'avant), la désignation de la table suffit : l'abonnement du membre ne coûte rien à la plateforme.
        Après une relève vers un abonnement Claude (FIP-17), c'est ce maillon de la chaîne qui mène, plus le premier.
        Sélection relue au hub sans cache : un retrait vaut dès la relecture de la table confiée (10 s au plus)."""
        data = await self.hub.selection("session/" + str(table_session_id))
        if not data.get("configured"):
            return True
        chain = [item if isinstance(item, dict) else {} for item in data.get("chain") or []] or [{}]
        position = 0
        from rpg_gm_agents.table_dice import TableLink
        with Session(self.engine) as s:
            link = s.exec(select(TableLink).where(TableLink.table_session_id == str(table_session_id))).first()
        last = self.last_relief(link.session_id) if link is not None else None
        if last is not None and last.reason != "resumed" and last.to_mode == "claude_subscription":
            position = last.position
        current = chain[position] if 0 <= position < len(chain) else {}
        return (current.get("mode") == "claude_subscription" and current.get("user_id") == operator_sub
                and bool(current.get("usable")))
