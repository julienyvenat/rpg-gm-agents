"""Authentification JWT (RS256, audience rpg-gm-agents) et vérifications d'appartenance courante au hub."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Request

from rpg_gm_agents.errors import Forbidden, NotFound, Unauthorized, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.tokens import TokenProvider
from rpg_gm_agents.security import InvalidIdentity, verify_token

AUDIENCE = "rpg-gm-agents"
JWKS_TTL = 300.0
JWKS_MIN_REFRESH = 30.0
MAX_JWKS_BYTES = 64 * 1024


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
        if scope not in self.claims["scope"]:
            raise Forbidden("Missing scope")


class JwksProvider:
    """JWKS : fichier local (dev) ou URL HTTPS (cache 5 min, 1 rafraîchissement forcé / 30 s, échec mis en pause 10 s).

    `allow_loopback_http` (dev seulement) autorise http://localhost, http://127.0.0.1 et http://[::1] : le nom d'hôte est
    comparé exactement (jamais par préfixe).
    """

    def __init__(self, *, url: str | None = None, file: str | None = None, client: httpx.AsyncClient | None = None,
                 allow_loopback_http: bool = False):
        self._url, self._file, self._client = url, file, client
        self._cache: dict[str, Any] | None = None
        self._at = 0.0
        self._last_refresh = 0.0
        self._down_until = 0.0
        if url:
            parts = urlsplit(url)
            loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
            if (parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password
                    or (parts.scheme == "http" and not (loopback and allow_loopback_http))):
                raise ValueError("JWKS URL must be https")

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False)  # réutilisé, jamais recréé
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def get(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if self._cache is not None and not force and now - self._at < JWKS_TTL:
            return self._cache
        if force and self._cache is not None and now - self._last_refresh < JWKS_MIN_REFRESH:
            return self._cache
        if now < self._down_until:  # source en panne : pas de nouvelle tentative à chaque requête
            if self._cache is not None:
                return self._cache
            raise UpstreamUnavailable("Identity keys unavailable", reason="jwks_unavailable")
        self._last_refresh = now
        try:
            if self._file:
                data = json.loads(Path(self._file).read_text())
            elif self._url:
                body = bytearray()
                async with self._http().stream("GET", self._url) as r:
                    if r.status_code != 200:
                        raise ValueError("bad jwks response")
                    async for chunk in r.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_JWKS_BYTES:  # plafonné pendant la lecture, pas après
                            raise ValueError("jwks too large")
                data = json.loads(bytes(body))
            else:
                raise ValueError("no jwks configured")
            if not isinstance(data, dict) or not isinstance(data.get("keys"), list) or len(data["keys"]) > 8:
                raise ValueError("bad jwks")
        except Exception:  # noqa: BLE001
            self._down_until = now + 10.0
            if self._cache is not None and now - self._at < JWKS_TTL:
                return self._cache
            raise UpstreamUnavailable("Identity keys unavailable", reason="jwks_unavailable") from None
        self._cache, self._at = data, now
        return data


class Authenticator:
    def __init__(self, jwks: JwksProvider | None, *, issuer: str | None, development: bool = False):
        self.jwks, self.issuer, self.development = jwks, issuer, development

    async def principal(self, request: Request) -> Principal:
        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token or self.jwks is None or not self.issuer:
            raise Unauthorized("Authentication required")
        keys = await self.jwks.get()
        try:
            try:
                claims = verify_token(token, keys, issuer=self.issuer, audience=AUDIENCE, development=self.development)
            except InvalidIdentity:
                # kid inconnu après rotation : un seul rafraîchissement limité
                keys = await self.jwks.get(force=True)
                claims = verify_token(token, keys, issuer=self.issuer, audience=AUDIENCE, development=self.development)
        except InvalidIdentity:
            raise Unauthorized("Authentication required") from None
        return Principal(claims)


class HubMembership:
    """Appartenance COURANTE à une campagne (hub : GET /api/v1/identity/check, jeton machine hub:membership).

    Les claims de campagne peuvent être périmés : toute écriture ou action MJ re-vérifie ici ; hub indisponible = refus.
    """

    def __init__(self, hub_url: str, tokens: TokenProvider, *, transport: Any = None, timeout: float = 5.0):
        self._url = hub_url.rstrip("/")
        self._tokens, self._transport, self._timeout = tokens, transport, timeout

    async def role(self, sub: str, campaign_ref: str) -> str | None:
        token = await self._tokens.token("rpg-hub", ["hub:membership"])
        try:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False, trust_env=False,
                                         transport=self._transport) as c:
                r = await c.get(f"{self._url}/api/v1/identity/check", params={"subject": sub, "campaign_ref": campaign_ref},
                                headers={"Authorization": f"Bearer {token}"})
            body = r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            raise UpstreamUnavailable(reason="hub_unavailable") from None
        if (not isinstance(body, dict) or body.get("subject") != sub or body.get("campaign_ref") != campaign_ref
                or type(body.get("active")) is not bool or body.get("role") not in (None, "gm", "player")):
            raise UpstreamUnavailable(reason="hub_unavailable")
        return body["role"] if body["active"] else None


class StaticMembership:
    """Dev/tests : table {(sub, campaign): role}. Interdit en production (voir Services)."""

    def __init__(self, table: dict[tuple[str, str], str | None] | None = None, *, down: bool = False):
        self.table, self.down = table or {}, down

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
