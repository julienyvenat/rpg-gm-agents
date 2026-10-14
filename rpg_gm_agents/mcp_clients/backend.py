"""Transport MCP sortant : un appel d'outil = une session MCP HTTP courte (serveurs stateless)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from rpg_gm_agents.errors import UpstreamUnavailable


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
        return ToolResult(False, {"error": {"code": code or "internal_error"}}, code or "internal_error")
    return ToolResult(True, data)


class HttpMcpBackend:
    """Client MCP Streamable HTTP vers l'URL `/mcp` d'un service ; Bearer et X-Request-ID par appel."""

    def __init__(self, url: str, *, timeout: float = 30.0, transport: Any = None):
        self._url = url
        self._timeout = timeout
        self._transport = transport  # ASGITransport en test

    async def call(self, tool: str, arguments: dict[str, Any], *, token: str | None, request_id: str) -> ToolResult:
        headers = {"X-Request-ID": request_id}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx2.AsyncClient(headers=headers, timeout=self._timeout, trust_env=False,
                                          transport=self._transport) as http:
                async with Client(streamable_http_client(self._url, http_client=http),
                                  read_timeout_seconds=self._timeout) as client:
                    return parse_call_result(await client.call_tool(tool, arguments))
        except Exception:  # noqa: BLE001 - jamais le détail (URL, en-têtes) vers les logs ou le modèle
            raise UpstreamUnavailable() from None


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
