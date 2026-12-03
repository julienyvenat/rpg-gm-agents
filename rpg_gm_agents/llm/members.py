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
séance sans fournisseur choisi et accepté n'appelle aucun modèle. La relève (lot 4) partira de ces refus (`RELIEF`).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from sqlmodel import Session

from rpg_gm_agents.config import Price, Settings
from rpg_gm_agents.errors import ConfigError, LLMUnavailable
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
# Raisons de refus d'un appel de partie : la relève (lot 4) passera au fournisseur suivant.
RELIEF = ("ai_provider_not_accepted", "ai_provider_key_missing", "provider_session_cap", "provider_month_cap",
          "ai_provider_subscription", "no_ai_provider", "provider_keys_disabled", "ai_provider_hub_unavailable")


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
    """Le fournisseur d'une séance : la clé de quel membre, quelle façon, quel modèle."""
    hub_session: str
    user_id: str
    kind: str
    model: str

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
                 clock: Callable[[], float] = time.monotonic):
        self.engine, self.hub, self.cipher, self.settings = engine, hub, cipher, settings
        self.members_only = members_only  # production : aucun fournisseur par défaut pour une partie (FIP-3)
        self.http = http or httpx.AsyncClient(timeout=settings.timeout_s, trust_env=False, follow_redirects=False)
        self.factory, self.clock = factory, clock
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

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
        """None : appel hors partie d'un membre (fournisseur du serveur, hors production). Sinon la route du fournisseur
        principal, ou un refus (LLMUnavailable, raison de `RELIEF`) : jamais de repli silencieux."""
        if session_id is None:
            return None  # appel hors séance (architecte, préparation…) : fournisseur du serveur
        hub_session = self.hub_session(session_id)
        data = await self.selection(hub_session) if hub_session else {"configured": False}
        if not data.get("configured"):
            if self.members_only:
                raise refused("no_ai_provider")
            return None
        chain = data.get("chain") or []
        first = chain[0] if chain and isinstance(chain[0], dict) else {}
        if first.get("mode") not in KEY_KINDS:
            # Abonnement Claude : la partie se joue par la passerelle MCP, depuis l'application Claude du membre.
            raise refused("ai_provider_subscription")
        if not first.get("usable"):
            raise refused("ai_provider_not_accepted")
        return Route(hub_session, str(first["user_id"]), str(first["mode"]), str(first.get("model") or ""))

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
        Sélection relue au hub sans cache : un retrait vaut dès la relecture de la table confiée (10 s au plus)."""
        data = await self.hub.selection("session/" + str(table_session_id))
        if not data.get("configured"):
            return True
        first = (data.get("chain") or [{}])[0]
        return (first.get("mode") == "claude_subscription" and first.get("user_id") == operator_sub
                and bool(first.get("usable")))
