"""Point de santé enrichi et journaux relevables par le collecteur `rpg-sante` (page santé, lot 1).

Contrat : rpg-platform `docs/conventions-inter-services.md`, « Point de santé enrichi et collecte ». `/healthz` répond
200 sans authentification ; `metrics` et `/healthz/journaux` exigent l'en-tête `X-Sante-Token` égal à `RPG_SANTE_TOKEN`.
Les mesures ne contiennent jamais de clé, de montant, de nom ni de texte saisi.
"""
from __future__ import annotations

import hmac
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Query, Request, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from rpg_gm_agents.logging_utils import INSTANCE, RING, SERVICE

STARTED_AT = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"  # même forme que les logs
CHECK_TTL_S = 10.0  # un appel répété dans ce délai ne touche pas la base
SLOW_S = 20.0  # un appel de fournisseur plus long est compté `slow`
_clock = time.monotonic  # remplacé par les tests


class ProviderStats:
    """Compteurs par (fournisseur, rôle, partie) depuis le démarrage, pour tout le processus (les LLMClient peuvent être
    propres à une séance). Au plus `limit` lignes : la moins récemment mise à jour sort la première."""

    def __init__(self, limit: int = 200):
        self.limit = limit
        self._rows: OrderedDict[tuple, dict] = OrderedDict()
        self._lock = threading.Lock()

    def record(self, provider: str, kind: str, session_id: str | None, *, call: bool = False, error: bool = False,
               slow: bool = False, relay: bool = False) -> None:
        key = (str(provider), str(kind), str(session_id) if session_id else None)
        with self._lock:
            row = self._rows.pop(key, None) or {"provider": key[0], "kind": key[1], "session_id": key[2], "calls": 0,
                                                "errors": 0, "slow": 0, "relays": 0, "last_error_at": None}
            row["calls"] += call
            row["errors"] += error
            row["slow"] += slow
            row["relays"] += relay
            if error:
                row["last_error_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            self._rows[key] = row
            while len(self._rows) > self.limit:
                self._rows.popitem(last=False)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._rows.values()]

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()


AI_PROVIDERS = ProviderStats()


def install(app: FastAPI, environ=None) -> None:
    """Routes `/healthz` et `/healthz/journaux`, hors OpenAPI. Réglages lus à la création de l'application."""
    environ = os.environ if environ is None else environ
    version = environ.get("RPG_VERSION", "").strip() or None
    token = environ.get("RPG_SANTE_TOKEN", "").encode()
    checked: dict = {}
    lock = threading.Lock()

    def authorized(request: Request) -> bool:
        given = request.headers.get("x-sante-token", "").encode()
        return bool(token) and hmac.compare_digest(given, token)  # variable vide : jamais

    def require_token(request: Request) -> None:
        if not authorized(request):  # même enveloppe 404 qu'une route inconnue, avant toute validation
            raise StarletteHTTPException(404)

    def database() -> dict:
        with lock:  # deux sondes simultanées : un seul contrôle
            if "database" not in checked or _clock() - checked["at"] >= CHECK_TTL_S:
                t0 = _clock()
                try:
                    from sqlalchemy import text
                    with app.state.services.engine.connect() as conn:
                        conn.execute(text("SELECT 1"))
                    status = "ok"
                except Exception:  # noqa: BLE001 - aucun texte d'exception dans la réponse
                    status = "down"
                checked.update(at=_clock(), database={"status": status, "latency_ms": int((_clock() - t0) * 1000)})
            return dict(checked["database"])

    @app.get("/healthz", include_in_schema=False)
    def healthz(request: Request):
        dependencies = {"database": database()}
        body = {"status": "ok" if all(d["status"] == "ok" for d in dependencies.values()) else "degraded",
                "service": SERVICE, "version": version, "started_at": STARTED_AT, "dependencies": dependencies}
        if authorized(request):
            body["metrics"] = {"ai_providers": AI_PROVIDERS.snapshot()}
        return body

    @app.get("/healthz/journaux", include_in_schema=False, dependencies=[Depends(require_token)])
    def journaux(after: int = Query(0, ge=0), limit: int = Query(1000, ge=1, le=5000)):
        # Réponse brute : le corps est déjà du JSON, sans passage par jsonable_encoder.
        return Response(content=RING.read(INSTANCE, after, limit), media_type="application/json")
