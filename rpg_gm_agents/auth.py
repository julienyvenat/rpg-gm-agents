"""Authentification JWT (RS256, audience rpg-gm-agents) et vérifications d'appartenance courante au hub.

La vérification des jetons, le cache JWKS et l'appel identity-check au hub viennent de rpg-kit (`rpg_kit.jwks`,
`rpg_kit.hub`) ; restent ici les dépendances du service : Principal, scopes, erreurs et règles d'appartenance.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import Request
from rpg_kit.hub import AsyncHubClient, HubUnavailable
from rpg_kit.identity import InvalidIdentity
from rpg_kit.jwks import AsyncJwksCache

from rpg_gm_agents.api.errors import request_id_var
from rpg_gm_agents.errors import ConfigError, Forbidden, NotFound, Unauthorized, UpstreamUnavailable
from rpg_gm_agents.logging_utils import bind
from rpg_gm_agents.mcp_clients.tokens import TokenProvider

AUDIENCE = "rpg-gm-agents"
# Le hub n'émet pour l'audience gm-agents que `read`, `write` et `run` (SCOPES du hub). Les scopes fins de ce service
# (`turn`, `consult`, `generate`) ne sont donc jamais présents dans un JWT utilisateur réel : on accepte, POUR UN UTILISATEUR,
# l'équivalent du vocabulaire du hub. Jamais pour un jeton machine (ses droits viennent de la délégation de la table).
HUB_SCOPE_EQUIVALENTS = {"gm-agents:turn": "gm-agents:run", "gm-agents:consult": "gm-agents:run", "gm-agents:generate": "gm-agents:write"}


@dataclass
class Principal:
    claims: dict[str, Any]

    @property
    def sub(self) -> str:
        return self.claims["sub"]

    @property
    def is_user(self) -> bool:
        return self.claims["token_use"] == "user"

    def role_in(self, campaign_ref: str) -> str | None:
        return self.claims["campaigns"].get(campaign_ref)

    def require_scope(self, scope: str) -> None:
        granted = self.claims["scope"]
        if scope in granted or (self.is_user and HUB_SCOPE_EQUIVALENTS.get(scope) in granted):
            return
        raise Forbidden("Missing scope")


def make_jwks_cache(*, url: str | None = None, file: str | None = None, development: bool = False,
                    transport: Any = None, clock: Callable[[], float] | None = None) -> AsyncJwksCache:
    """Cache JWKS rpg-kit (contrat identity-v1 : HTTPS, 5 s, 64 Kio, 1 à 8 clés, TTL strict de 300 s, rafraîchissement
    seulement sur `kid` inconnu, 1 / 30 s). Fichier JWKS et HTTP loopback seulement en développement.
    Une configuration invalide est une ConfigError (refus de démarrer), jamais un ValueError brut."""
    if bool(url) == bool(file):
        raise ConfigError("Configure either GM_AGENTS_JWKS_URL or GM_AGENTS_JWKS_FILE", reason="jwks_misconfigured")
    if file and not development:
        raise ConfigError("GM_AGENTS_JWKS_FILE is only allowed in development", reason="jwks_file_forbidden")
    try:
        return AsyncJwksCache(url or None, file=file or None, development=development, transport=transport,
                              clock=clock or time.monotonic)
    except ValueError:
        raise ConfigError("The JWKS URL must be https", reason="jwks_url_invalid") from None


class Authenticator:
    """Jeton Bearer -> Principal. Toute anomalie, y compris l'absence de clé utilisable (source JWKS en panne,
    cache expiré) est un refus d'authentification (401), conformément au contrat identity-v1."""

    def __init__(self, jwks: AsyncJwksCache | None, *, issuer: str | None):
        self.jwks, self.issuer = jwks, issuer

    async def principal(self, request: Request) -> Principal:
        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token or self.jwks is None or not self.issuer:
            raise Unauthorized("Authentication required")
        try:
            claims = await self.jwks.verify(token, issuer=self.issuer, audience=AUDIENCE)
        except InvalidIdentity:
            raise Unauthorized("Authentication required") from None
        bind(user_id=claims["sub"])  # point central : chaque ligne de l'action porte le sujet vérifié
        return Principal(claims)


class HubMembership:
    """Appartenance COURANTE à une campagne (hub : GET /api/v1/identity/check, jeton machine hub:membership), via
    `rpg_kit.hub.AsyncHubClient` : réponse bornée (16 Kio, 5 s, 200 seul) et validée, X-Request-ID transmis.

    Les claims de campagne peuvent être périmés : toute écriture ou action MJ re-vérifie ici ; hub indisponible = refus
    (UpstreamUnavailable, raison rpg-kit : hub_unavailable, hub_unauthorized, hub_forbidden, invalid_response…).
    Une erreur du fournisseur de jeton (ConfigError token_file_insecure…) remonte telle quelle.
    """

    def __init__(self, hub_url: str, tokens: TokenProvider, *, transport: Any = None, development: bool = False):
        try:
            client = AsyncHubClient(hub_url, lambda: "", development=development, transport=transport)
        except ValueError:
            # Règle : HTTPS ; en dev seulement, HTTP vers loopback (localhost, 127.0.0.1, ::1) ; toujours une origine
            # sans chemin, requête, fragment ni identifiants. Une URL mal formée n'est pas « non sécurisée ».
            parsed = urlsplit(hub_url) if isinstance(hub_url, str) else None
            if parsed is not None and (parsed.path not in ("", "/") or parsed.query or parsed.fragment
                                       or parsed.username or parsed.password):
                raise ConfigError("The hub URL must be an origin without path, query or credentials",
                                  reason="hub_url_invalid") from None
            raise ConfigError("The hub URL must be https (http only to loopback in dev)",
                              reason="hub_url_insecure") from None
        self._url = client.origin  # origine seule (utilisée aussi par le pont de table)
        self._tokens, self._transport, self._development = tokens, transport, development

    async def active(self, sub: str) -> bool:
        token = await self._tokens.token("rpg-hub", ["hub:membership"])
        client = AsyncHubClient(self._url, lambda: token, development=self._development, transport=self._transport)
        try:
            return (await client.check(sub, "", request_id=request_id_var.get() or None)).active
        except (HubUnavailable, ValueError):
            raise UpstreamUnavailable() from None

    async def role(self, sub: str, campaign_ref: str) -> str | None:
        token = await self._tokens.token("rpg-hub", ["hub:membership"])
        client = AsyncHubClient(self._url, lambda: token, development=self._development, transport=self._transport)
        try:
            membership = await client.check(sub, campaign_ref, request_id=request_id_var.get() or None)
        except HubUnavailable as exc:
            raise UpstreamUnavailable(reason=exc.reason) from None
        except ValueError:  # sujet ou campagne hors format : jamais envoyé au hub
            raise UpstreamUnavailable(reason="hub_unavailable") from None
        return membership.role if membership.active else None


class StaticMembership:
    """Dev/tests : table {(sub, campaign): role}. Interdit en production (voir Services)."""

    def __init__(self, table: dict[tuple[str, str], str | None] | None = None, *, down: bool = False):
        self.table, self.down = table or {}, down

    async def active(self, sub: str) -> bool:
        if self.down: raise UpstreamUnavailable()
        return self.table.get((sub, '')) == 'active'

    async def role(self, sub: str, campaign_ref: str) -> str | None:
        if self.down:
            raise UpstreamUnavailable(reason="hub_unavailable")
        return self.table.get((sub, campaign_ref))


async def require_member(principal: Principal, campaign_ref: str, membership, *, need_gm: bool = False,
                         live: bool = True) -> str:
    """Rôle effectif dans la campagne. Inconnu/étranger : 404 (l'existence est privée). `live` : contrôle hub courant."""
    claimed = principal.role_in(campaign_ref)
    if claimed is None or (need_gm and claimed != "gm"):
        raise NotFound("Not found") if claimed is None else Forbidden("GM role required")
    if not live:
        return claimed
    current = await membership.role(principal.sub, campaign_ref)
    if current is None or (need_gm and current != "gm"):
        raise NotFound("Not found") if current is None else Forbidden("GM role required")
    return current
