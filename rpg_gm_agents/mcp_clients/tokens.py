"""Jetons de service sortants : un jeton dédié par audience (contrat d'identité), jamais en log."""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from urllib.parse import urlsplit

import httpx
from rpg_kit.secrets import PrivateFileError, read_token_file

from rpg_gm_agents.api.errors import request_id_var
from rpg_gm_agents.errors import ConfigError, GMError, UpstreamUnavailable

VIEWS = ("gm", "player")
MAX_HUB_RESPONSE_BYTES = 16384  # même borne que rpg_kit.hub


def outgoing_request_id() -> str:
    """X-Request-ID d'un appel sortant : celui de la requête en cours s'il est un UUID valide, sinon un UUID neuf."""
    rid = request_id_var.get()
    try:
        if rid and str(uuid.UUID(rid)) == rid.lower():
            return rid
    except ValueError:
        pass
    return str(uuid.uuid4())


class TokenProvider(Protocol):
    async def token(self, audience: str, scopes: Sequence[str], *, view: str = "gm") -> str: ...


def unverified_claims(token: str) -> dict:
    """Lit les claims SANS vérifier la signature : uniquement pour refuser un issuer de dev en production."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise ConfigError("Malformed service token", reason="bad_service_token") from None
    if not isinstance(claims, dict):
        raise ConfigError("Malformed service token", reason="bad_service_token")
    return claims


def _refuse_dev_in_production(token: str, env: str) -> None:
    if env == "production" and str(unverified_claims(token).get("iss", "")).startswith("urn:rpg:dev:"):
        raise ConfigError("Development issuer is forbidden in production", reason="dev_issuer_in_production")


class StaticTokenProvider:
    def __init__(self, tokens: Mapping[str, str], *, env: str = "dev"):
        self._tokens, self._env = dict(tokens), env

    async def token(self, audience: str, scopes: Sequence[str], *, view: str = "gm") -> str:
        if view not in VIEWS:
            raise ConfigError("Invalid token request", reason="bad_token_request")
        t = self._tokens.get(f"{audience}:{view}") or (self._tokens.get(audience) if view == "gm" else None)
        if not t:
            raise UpstreamUnavailable("No service token for this audience", reason="token_unavailable")
        _refuse_dev_in_production(t, self._env)
        return t


def read_service_token(path: str | Path) -> str:
    """Jeton depuis un fichier privé via `rpg_kit.secrets.read_token_file` (dossier parent sûr, fichier régulier 600/400
    à nous, sans lien, ≤ 16 Kio, ASCII sans espace interne). La raison rpg-kit est conservée dans l'erreur du service."""
    try:
        return read_token_file(path)
    except PrivateFileError as exc:
        raise _token_file_error(exc.reason) from None


def _token_file_error(reason: str) -> GMError:
    if reason == "missing":
        return UpstreamUnavailable("No service token for this audience", reason="token_unavailable")
    if reason == "too_large":
        return ConfigError("Service token file is too large", reason="token_file_too_large")
    if reason == "invalid":  # vide (rotation en cours) ou contenu non ASCII / espace interne
        return UpstreamUnavailable("Service token file is empty or invalid", reason="token_file_invalid")
    return ConfigError("Service token file must be a private regular file", reason="token_file_insecure")


class FileTokenProvider:
    """Dossier privé : `<audience>.token` (vue MJ) et `<audience>.player.token` (vue joueur, sans délégation MJ).

    Rechargé à chaque appel (jetons de 5 min renouvelés par un script). Lecture stricte par rpg_kit.secrets : mode 600/400,
    propriétaire = processus, liens refusés, dossier non modifiable par le groupe ou les autres.
    """

    def __init__(self, directory: str | Path, *, env: str = "dev"):
        self._dir, self._env = Path(directory), env

    async def token(self, audience: str, scopes: Sequence[str], *, view: str = "gm") -> str:
        if view not in VIEWS or "/" in audience or ".." in audience:
            raise ConfigError("Invalid token request", reason="bad_token_request")
        path = self._dir / (f"{audience}.token" if view == "gm" else f"{audience}.player.token")
        token = read_service_token(path)
        _refuse_dev_in_production(token, self._env)
        return token


# Relance unique réservée aux coupures de connexion. Exclus volontairement : httpx.TimeoutException (Read/Connect/Write/
# PoolTimeout) car un délai n'indique pas un keep-alive périmé et le hub a pu traiter la requête (double émission) ;
# les réponses HTTP (401/403/429/5xx) ne lèvent pas d'exception et ne sont jamais relancées.
_STALE_CONNECTION_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError)


class HubTokenProvider:
    """Émission machine à machine auprès du hub : POST /api/v1/auth/service-token (secret backend).

    Les scopes demandés doivent être un sous-ensemble des grants enregistrés côté hub. La campagne autorisée
    est celle de l'enregistrement du client (le hub ne laisse pas le demandeur l'étendre). Le hub ne sait pas
    (encore) émettre une identité « vue joueur » distincte : la vue joueur est donc indisponible ici (refus
    explicite plutôt que repli sur la vue MJ).
    """

    player_view = False  # le registre ne propose pas au modèle des outils que cette identité ne sert jamais

    def __init__(self, hub_url: str, service: str, secret: str, *, client: httpx.AsyncClient | None = None,
                 env: str = "production", timeout: float = 10.0):
        if not secret or len(secret) < 32:
            raise ConfigError("Hub service secret is missing or too short", reason="hub_secret_missing")
        parsed = urlsplit(hub_url)
        loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback and env != "production"):
            raise ConfigError("The hub URL must be https", reason="hub_url_insecure")  # le secret part dans la requête
        self._url = hub_url.rstrip("/")
        self._service, self._secret, self._env = service, secret, env
        self._timeout = timeout
        self._http = client or httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)
        self._cache: dict[tuple[str, tuple[str, ...]], tuple[str, float]] = {}

    def __repr__(self) -> str:
        return f"HubTokenProvider({self._service})"

    async def token(self, audience: str, scopes: Sequence[str], *, view: str = "gm") -> str:
        if view != "gm":
            raise UpstreamUnavailable("Player-view service identity is not provided by the hub",
                                      reason="player_view_unavailable")
        key = (audience, tuple(sorted(scopes)))
        cached = self._cache.get(key)
        if cached and cached[1] - 30 > time.monotonic():
            return cached[0]
        payload = {"service": self._service, "secret": self._secret, "audience": audience, "scopes": sorted(scopes)}
        try:
            try:
                data = await asyncio.wait_for(self._post(payload), self._timeout)  # délai total, pas seulement par lecture
            except _STALE_CONNECTION_ERRORS:  # connexion coupée/réinitialisée (keep-alive périmé) : un seul 2e essai
                data = await asyncio.wait_for(self._post(payload), self._timeout)
        except (httpx.HTTPError, ValueError, asyncio.TimeoutError):
            raise UpstreamUnavailable(reason="hub_unavailable") from None
        if not isinstance(data, dict):
            data = {}
        token, ttl = data.get("access_token"), data.get("expires_in")
        if not isinstance(token, str) or not isinstance(ttl, int):
            raise UpstreamUnavailable("The hub refused to issue a service token", reason="token_unavailable")
        _refuse_dev_in_production(token, self._env)
        self._cache[key] = (token, time.monotonic() + max(0, min(ttl, 300)))
        return token

    def forget_without(self, campaign_ref: str) -> None:
        """Oublie les jetons émis avant que le hub n'autorise ce client sur `campaign_ref`.

        Une partie lancée depuis le hub (lot 3, P-2) crée la campagne et l'accorde aux services à la volée : un jeton
        en cache (jusqu'à 5 min) ne la porte pas encore et serait refusé par les services qui lisent ses claims.
        """
        kept = {}
        for key, (token, expiry) in self._cache.items():
            try:
                campaigns = unverified_claims(token).get("campaigns") or {}
            except ConfigError:
                campaigns = {}
            if isinstance(campaigns, dict) and campaign_ref in campaigns:
                kept[key] = (token, expiry)
        self._cache = kept

    async def _post(self, payload: dict[str, Any]) -> Any:
        """POST borné : 200 seul (sinon None), réponse non compressée de MAX_HUB_RESPONSE_BYTES au plus, X-Request-ID."""
        headers = {"Accept": "application/json", "Accept-Encoding": "identity", "X-Request-ID": outgoing_request_id()}
        async with self._http.stream("POST", f"{self._url}/api/v1/auth/service-token", json=payload,
                                     headers=headers) as r:
            if r.status_code != 200:
                return None
            if r.headers.get("content-encoding", "identity").strip().lower() != "identity":
                raise ValueError("encoded response")
            length = r.headers.get("content-length")
            if length is not None and (not length.strip().isdigit() or int(length) > MAX_HUB_RESPONSE_BYTES):
                raise ValueError("response too large")
            body = bytearray()
            async for chunk in r.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_HUB_RESPONSE_BYTES:  # plafonné pendant la lecture, pas après
                    raise ValueError("response too large")
        return json.loads(bytes(body))
