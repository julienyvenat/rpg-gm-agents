"""Transport MCP sortant : un appel d'outil = une session MCP HTTP courte (serveurs stateless)."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from rpg_gm_agents.errors import UpstreamUnavailable

CODE = re.compile(r"[a-z0-9_.]{1,60}")


@dataclass
class ToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None


class ToolBackend(Protocol):
    async def call(self, tool: str, arguments: dict[str, Any], *, token: str | None,
                   request_id: str) -> ToolResult: ...


def parse_call_result(result: Any) -> ToolResult:
    """CallToolResult → ToolResult. Les erreurs métier portent le code commun dans `error.code`."""
    data = result.structured_content
    if data is None:
        text = next((c.text for c in result.content if getattr(c, "text", None) is not None), "")
        try:
            data = json.loads(text)
        except ValueError:
            data = {"text": text[:2000]}
    if not isinstance(data, dict):
        data = {"result": data}
    if result.is_error:
        err = data.get("error")
        code = err.get("code") if isinstance(err, dict) else None
        if not (isinstance(code, str) and CODE.fullmatch(code)):
            code = None  # un code hors du format commun ne part ni dans les journaux ni vers le modèle
        if code is None and "Unknown tool" in json.dumps(data) + " ".join(
                getattr(c, "text", "") or "" for c in result.content):
            code = "tool_not_found"  # le serveur ne publie pas cet outil (catalogue en avance ou en retard)
        out: dict[str, Any] = {"code": code or "internal_error"}
        details = err.get("details") if isinstance(err, dict) else None
        if isinstance(details, list) and details:
            # Détails d'une écriture refusée (chemin, problème, correction), bâtis par le service sans valeur fournie :
            # seulement des chaînes et des entiers courts, bornés.
            out["details"] = [{k: v if isinstance(v, int) and not isinstance(v, bool) else str(v)[:300]
                               for k, v in list(d.items())[:8] if isinstance(k, str) and isinstance(v, (str, int))}
                              for d in details[:20] if isinstance(d, dict)]
            if isinstance(err.get("message"), str):
                out["message"] = err["message"][:300]
        return ToolResult(False, {"error": out}, code or "internal_error")
    return ToolResult(True, data)


def _walk(exc: BaseException):
    seen = 0
    stack = [exc]
    while stack and seen < 20:
        e = stack.pop()
        seen += 1
        yield e
        stack.extend(getattr(e, "exceptions", ()) or ())
        for nxt in (e.__cause__, e.__context__):
            if nxt is not None:
                stack.append(nxt)


def classify_transport_error(exc: BaseException, http_status: int | None = None) -> str:
    """Distingue jeton refusé / scope manquant / outil absent / service indisponible (sans détail sensible).

    `http_status` : statut HTTP vu sur le fil. Le client MCP le perd parfois (codex répond 401 à un jeton invalide :
    le SDK ne remonte qu'un MCPError -32603 sans statut)."""
    if http_status == 401:
        return "upstream_unauthorized"
    if http_status == 403:
        return "upstream_forbidden"
    for e in _walk(exc):
        status = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "status_code", None)
        if status == 401:
            return "upstream_unauthorized"
        if status == 403:
            return "upstream_forbidden"
        code = getattr(getattr(e, "error", None), "code", None)
        if code in (-32601, -32602):  # méthode/outil inconnu, paramètres invalides
            return "tool_not_found"
    return "upstream_unavailable"


class HttpMcpBackend:
    """Client MCP Streamable HTTP vers l'URL `/mcp` d'un service ; Bearer et X-Request-ID par appel."""

    def __init__(self, url: str, *, timeout: float = 30.0, transport: Any = None):
        self._url = url
        self._timeout = timeout
        self._transport = transport  # ASGITransport en test

    async def call(self, tool: str, arguments: dict[str, Any], *, token: str | None, request_id: str) -> ToolResult:
        """Une annulation de l'appelant reste une annulation (CancelledError), jamais `upstream_unavailable`.

        Le SDK MCP exécute un groupe de tâches anyio : si l'annulation tombe pendant la livraison de la réponse, la
        portée d'annulation l'avale et ressort une ExceptionGroup(BrokenResourceError), que `except Exception` ci-dessous
        convertirait en UpstreamUnavailable alors que le service a répondu 200. L'appel tourne donc dans sa propre tâche,
        et l'annulation de l'appelant est relevée ici, hors de portée du SDK."""
        inner = asyncio.ensure_future(self._call(tool, arguments, token=token, request_id=request_id))
        try:
            return await asyncio.shield(inner)
        except asyncio.CancelledError:
            inner.cancel()
            # Further caller cancellations must not interrupt transport cleanup.
            # Keep one gather alive, consume its result, then propagate cancellation.
            cleanup = asyncio.gather(inner, return_exceptions=True)
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            raise

    async def _call(self, tool: str, arguments: dict[str, Any], *, token: str | None, request_id: str) -> ToolResult:
        headers = {"X-Request-ID": request_id}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        wire: dict[str, int] = {}

        async def on_response(response: Any) -> None:
            if response.status_code >= 400:
                wire.setdefault("status", response.status_code)

        try:
            async with httpx2.AsyncClient(headers=headers, timeout=self._timeout, trust_env=False,
                                          transport=self._transport, event_hooks={"response": [on_response]}) as http:
                async with Client(streamable_http_client(self._url, http_client=http),
                                  read_timeout_seconds=self._timeout) as client:
                    return parse_call_result(await client.call_tool(tool, arguments))
        except Exception as exc:  # noqa: BLE001 - jamais le détail (URL, en-têtes) vers les logs ou le modèle
            raise UpstreamUnavailable(reason=classify_transport_error(exc, wire.get("status"))) from None


class CallableBackend:
    """Backend en mémoire pour les tests et le harnais : `handler(tool, arguments, token)` → ToolResult|dict."""

    def __init__(self, handler: Callable[[str, dict, str | None], Any]):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    async def call(self, tool: str, arguments: dict[str, Any], *, token: str | None, request_id: str) -> ToolResult:
        self.calls.append({"tool": tool, "arguments": dict(arguments), "token": token, "request_id": request_id})
        out = self.handler(tool, arguments, token)
        if isinstance(out, Awaitable):
            out = await out
        if isinstance(out, Exception):
            raise out
        return out if isinstance(out, ToolResult) else ToolResult(True, out)
