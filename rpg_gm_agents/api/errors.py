"""Enveloppe d'erreur unique, X-Request-ID et log de requête (conventions inter-services)."""
from __future__ import annotations

import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.logging_utils import CONTEXT, begin, current_request_id, log_event


class _RequestId:
    """Identifiant de la requête en cours : une seule source, le contexte d'action des journaux (logging_utils)."""

    def get(self, default: str = "") -> str:
        return current_request_id() or default

    def set(self, value: str):
        return begin(value)

    def reset(self, token) -> None:
        CONTEXT.reset(token)


request_id_var = _RequestId()
_CODES = {400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "bad_request",
          409: "conflict", 422: "validation_error", 429: "rate_limited", 503: "service_unavailable"}


def envelope(status: int, code: str, message: str, details: list | None = None, headers: dict | None = None):
    return JSONResponse({"error": {"code": code, "message": message, "details": details or []},
                         "request_id": request_id_var.get()}, status_code=status, headers=headers)


def allowed_hosts() -> list[str]:
    """Hôtes acceptés (en-tête Host) : boucle locale + GM_AGENTS_ALLOWED_HOSTS (motifs `hote` ou `hote:*`)."""
    import os
    base = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    return base + [h.strip().lower() for h in os.environ.get("GM_AGENTS_ALLOWED_HOSTS", "").split(",") if h.strip()]


def host_allowed(host: str, patterns: list[str]) -> bool:
    host = (host or "").strip().lower()
    return any(host == p or (p.endswith(":*") and host.split(":")[0] == p[:-2] and (":" in host or host == p[:-2])) for p in patterns)


def install(app: FastAPI) -> None:
    patterns = allowed_hosts()

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        try:
            rid = str(uuid.UUID(incoming))
        except ValueError:
            rid = str(uuid.uuid4())
        token = begin(rid)
        t0 = time.monotonic()
        status = 500
        try:
            if not host_allowed(request.headers.get("host", ""), patterns):  # Host inconnu : refus avant toute route
                response = envelope(400, "bad_request", "Invalid host")
                status = 400
            else:
                response = await call_next(request)
                status = response.status_code
        except Exception:  # noqa: BLE001
            response = envelope(500, "internal_error", "Internal error")
        finally:
            route = request.scope.get("route")
            log_event("http.request", method=request.method, route=getattr(route, "path", "unmatched"),
                      status=status, duration_ms=int((time.monotonic() - t0) * 1000), request_id=rid)
            CONTEXT.reset(token)
        response.headers["X-Request-ID"] = rid
        if request.url.path.startswith(("/api/v1/", "/mcp")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(GMError)
    async def gm_error(request: Request, exc: GMError):
        return envelope(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        code = _CODES.get(exc.status_code, "bad_request" if exc.status_code < 500 else "internal_error")
        msg = "Not found" if exc.status_code == 404 else "Request error"
        return envelope(exc.status_code, code, msg, headers=dict(exc.headers or {}) or None)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        details = [{"field": ".".join(str(p) for p in e.get("loc", ())), "code": str(e.get("type", "invalid"))}
                   for e in exc.errors()]  # jamais la valeur d'entrée
        return envelope(422, "validation_error", "Invalid parameters", details)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        return envelope(500, "internal_error", "Internal error")
