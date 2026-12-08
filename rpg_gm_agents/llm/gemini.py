"""Fournisseur Gemini (API REST generateContent), via httpx."""
from __future__ import annotations

import json
from typing import Any

import httpx

from rpg_gm_agents.config import key_rejected_message
from rpg_gm_agents.errors import InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.schema import gemini_schema
from rpg_gm_agents.logging_utils import NO_REQUEST_ID
from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, ToolCall, Usage

DEFAULT_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, *, base_url: str | None = None, timeout: float = 60.0,
                 client: httpx.AsyncClient | None = None):
        self._key = api_key
        self._url = (base_url or DEFAULT_URL).rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout)

    def build_body(self, r: LLMRequest) -> dict[str, Any]:
        system = "\n\n".join(m.content or "" for m in r.messages if m.role == "system")
        contents: list[dict[str, Any]] = []
        for m in r.messages:
            if m.role == "system":
                continue
            if m.role == "user":
                contents.append({"role": "user", "parts": [{"text": m.content or ""}]})
            elif m.role == "assistant":
                parts: list[dict[str, Any]] = [{"text": m.content}] if m.content else []
                parts += [{"functionCall": {"name": c.name, "args": c.arguments}} for c in m.tool_calls]
                contents.append({"role": "model", "parts": parts})
            else:  # résultat d'outil
                try:
                    payload: Any = json.loads(m.content or "null")
                except ValueError:
                    payload = m.content
                if not isinstance(payload, dict):
                    payload = {"result": payload}
                part = {"functionResponse": {"name": m.name or "tool", "response": payload}}
                if contents and contents[-1]["role"] == "user" and contents[-1]["parts"] and \
                        "functionResponse" in contents[-1]["parts"][0]:
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
        body: dict[str, Any] = {"contents": contents, "generationConfig": {
            "maxOutputTokens": r.max_tokens, "temperature": r.temperature}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if r.tools:
            body["tools"] = [{"functionDeclarations": [
                {"name": t.name, "description": t.description, "parameters": gemini_schema(t.parameters)}
                for t in r.tools]}]
        if r.response_schema is not None:
            body["generationConfig"]["responseMimeType"] = "application/json"
            body["generationConfig"]["responseSchema"] = gemini_schema(r.response_schema)
        return body

    async def complete(self, request: LLMRequest) -> LLMResponse:
        try:
            # clé en en-tête (jamais dans l'URL, donc jamais dans une exception ou un log)
            resp = await self._client.post(f"{self._url}/models/{request.model}:generateContent",
                                           json=self.build_body(request), headers={"x-goog-api-key": self._key},
                                           extensions={NO_REQUEST_ID: True})  # fournisseur tiers : id interne
        except httpx.HTTPError:
            raise LLMUnavailable() from None
        if resp.status_code == 429 or resp.status_code >= 500:
            raise LLMUnavailable(reason="llm_unavailable")
        if resp.status_code == 401:
            raise LLMUnavailable(key_rejected_message(self.name, 401), reason="llm_rejected")
        if resp.status_code >= 400:
            raise LLMUnavailable(f"LLM provider refused the request (HTTP {resp.status_code})",
                                 reason="llm_rejected")
        try:
            data = resp.json()
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p["text"] for p in parts if "text" in p) or None
            calls = [ToolCall(id=f"call_{i}", name=p["functionCall"]["name"],
                              arguments=dict(p["functionCall"].get("args") or {}))
                     for i, p in enumerate(p for p in parts if "functionCall" in p)]
            u = data.get("usageMetadata")
            # Les jetons de réflexion sont facturés comme de la sortie mais absents de candidatesTokenCount.
            usage = Usage(int(u.get("promptTokenCount", 0)),
                          int(u.get("candidatesTokenCount", 0)) + int(u.get("thoughtsTokenCount", 0))) if u else None
            return LLMResponse(content=text, tool_calls=calls, model=request.model, usage=usage)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise InvalidModelOutput() from None

    def __repr__(self) -> str:
        return "GeminiProvider()"

    async def aclose(self) -> None:
        await self._client.aclose()
