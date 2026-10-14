"""Jetons de service sortants : un jeton dédié par audience (contrat d'identité), jamais en log."""
from __future__ import annotations

import base64
import json
import os
import stat
import time
from pathlib import Path
from typing import Mapping, Protocol, Sequence

from urllib.parse import urlsplit

import httpx

from rpg_gm_agents.errors import ConfigError, UpstreamUnavailable

VIEWS = ("gm", "player")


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


def _read_private(path: Path) -> str:
    """Ouvre sans suivre de lien, vérifie sur le descripteur (pas de TOCTOU) : fichier régulier, à nous, 600."""
    try:
        dir_st = os.stat(path.parent)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise UpstreamUnavailable("No service token for this audience", reason="token_unavailable") from None
    except OSError:  # lien symbolique (ELOOP), droits, etc.
        raise ConfigError("Service token file must be a private regular file", reason="token_file_insecure") from None
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.geteuid()
                or dir_st.st_mode & 0o002):
            raise ConfigError("Service token file must be a private regular file", reason="token_file_insecure")
        with os.fdopen(fd, "r", closefd=False) as f:
            token = f.read(20_000).strip()
    finally:
        os.close(fd)
    if not token:
        raise UpstreamUnavailable("No service token for this audience", reason="token_unavailable")
    return token


class FileTokenProvider:
    """Dossier privé : `<audience>.token` (vue MJ) et `<audience>.player.token` (vue joueur, sans délégation MJ).

    Rechargé à chaque appel (jetons de 5 min renouvelés par un script). Mode 600 exigé, liens refusés.
    """

    def __init__(self, directory: str | Path, *, env: str = "dev"):
        self._dir, self._env = Path(directory), env

    async def token(self, audience: str, scopes: Sequence[str], *, view: str = "gm") -> str:
        if view not in VIEWS or "/" in audience or ".." in audience:
            raise ConfigError("Invalid token request", reason="bad_token_request")
        path = self._dir / (f"{audience}.token" if view == "gm" else f"{audience}.player.token")
        token = _read_private(path)
        _refuse_dev_in_production(token, self._env)
        return token


class HubTokenProvider:
    """Émission machine à machine auprès du hub : POST /api/v1/auth/service-token (secret backend).

    Les scopes demandés doivent être un sous-ensemble des grants enregistrés côté hub. La campagne autorisée
    est celle de l'enregistrement du client (le hub ne laisse pas le demandeur l'étendre). Le hub ne sait pas
    (encore) émettre une identité « vue joueur » distincte : la vue joueur est donc indisponible ici (refus
    explicite plutôt que repli sur la vue MJ).
    """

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
        self._http = client or httpx.AsyncClient(timeout=timeout, trust_env=False)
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
        try:
            r = await self._http.post(f"{self._url}/api/v1/auth/service-token", json={
                "service": self._service, "secret": self._secret, "audience": audience, "scopes": sorted(scopes)})
            data = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            raise UpstreamUnavailable(reason="hub_unavailable") from None
        token, ttl = data.get("access_token"), data.get("expires_in")
        if not isinstance(token, str) or not isinstance(ttl, int):
            raise UpstreamUnavailable("The hub refused to issue a service token", reason="token_unavailable")
        _refuse_dev_in_production(token, self._env)
        self._cache[key] = (token, time.monotonic() + max(0, min(ttl, 300)))
        return token
