"""Fournisseurs OpenAI et OpenRouter (API chat completions), via httpx."""
from __future__ import annotations

import json
import math
import time
from email.utils import parsedate_to_datetime
import re
from typing import Any

import httpx

from rpg_gm_agents.config import key_rejected_message
from rpg_gm_agents.errors import ConfigError, InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.schema import strict_schema
from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, Message, ToolCall, Usage, valid_token_count
from rpg_gm_agents.logging_utils import NO_REQUEST_ID

_REASONING = re.compile(r"^(o\d|gpt-5)")
DEFAULT_URLS = {"openai": "https://api.openai.com/v1", "openrouter": "https://openrouter.ai/api/v1"}


def _message(m: Message) -> dict[str, Any]:
    if m.role == "tool":
        return {"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content or ""}
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        out["tool_calls"] = [{"id": c.id, "type": "function",
                              "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                             for c in m.tool_calls]
    return out


class OpenAICompatProvider:
    def __init__(self, name: str, api_key: str, *, base_url: str | None = None, timeout: float = 60.0,
                 client: httpx.AsyncClient | None = None, free_only: bool = False):
        if name not in DEFAULT_URLS:
            raise ValueError(name)
        self.name = name
        self.free_only = free_only
        self._key = api_key
        self._url = (base_url or DEFAULT_URLS[name]).rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout)

    def build_body(self, r: LLMRequest) -> dict[str, Any]:
        if self.free_only and (self.name != 'openrouter' or self._url != DEFAULT_URLS['openrouter'] or
                              not (r.model.endswith(':free') or r.model == 'openrouter/free')):
            raise ConfigError('Free-only request refused', reason='free_only_model')
        body: dict[str, Any] = {"model": r.model, "messages": [_message(m) for m in r.messages]}
        if self.free_only:
            body['provider'] = {'require_parameters': True,
                                'max_price': {'prompt': 0, 'completion': 0, 'request': 0}}
            body['reasoning'] = {'enabled': False}
        # Les modèles de raisonnement OpenAI (o*, gpt-5*) refusent une température autre que celle par défaut.
        if r.temperature is not None and not (self.name == "openai" and _REASONING.match(r.model)):
            body["temperature"] = r.temperature
        body["max_completion_tokens" if self.name == "openai" else "max_tokens"] = r.max_tokens
        if r.tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                              "parameters": t.parameters}} for t in r.tools]
            body["tool_choice"] = "auto"
        if r.response_schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "output", "strict": True, "schema": strict_schema(r.response_schema)}}
        return body

    async def complete(self, request: LLMRequest) -> LLMResponse:
        body = self.build_body(request)
        try:
            resp = await self._client.post(f"{self._url}/chat/completions", json=body,
                                           headers={"Authorization": f"Bearer {self._key}"},
                                           extensions={NO_REQUEST_ID: True})  # fournisseur tiers : id interne
        except httpx.HTTPError:
            raise LLMUnavailable() from None
        if resp.status_code == 429 or resp.status_code >= 500:
            delay = None
            if self.free_only and resp.status_code in (429,502,503,504):
                raw = resp.headers.get('Retry-After', '3.1')
                try:
                    delay = float(raw)
                except ValueError:
                    try:
                        delay = parsedate_to_datetime(raw).timestamp()-time.time()
                    except (ValueError,TypeError,OverflowError):
                        delay = 3.1
                delay = max(3.1,delay) if math.isfinite(delay) and delay <= 30 else None
            reason = 'llm_rate_limited' if resp.status_code == 429 else 'llm_unavailable'
            raise LLMUnavailable(reason=reason,retry_after=delay)
        if resp.status_code == 401:
            raise LLMUnavailable(key_rejected_message(self.name, 401), reason="llm_rejected")
        if resp.status_code >= 400:
            raise LLMUnavailable(f"LLM provider refused the request (HTTP {resp.status_code})",
                                 reason="llm_rejected")
        usage, stage = None, 'json'
        try:
            data = resp.json()
            stage = 'usage'
            u = data.get("usage")
            if u is not None:
                values = (u.get("prompt_tokens", 0), u.get("completion_tokens", 0))
                if not all(valid_token_count(value) for value in values):
                    raise ValueError()
                usage = Usage(*values)
            if self.free_only:
                try:
                    if isinstance(u['cost'], bool):
                        raise ValueError()
                    cost = float(u['cost'])
                    if not math.isfinite(cost) or cost != 0:
                        raise ValueError()
                except (KeyError, TypeError, ValueError):
                    raise LLMUnavailable('Free-only billing verification failed', reason='free_only_cost_unverified',
                        response_received=True, response_usage=usage, response_stage='billing') from None
            stage = 'message'
            msg = data["choices"][0]["message"]
            stage = 'tool_arguments'
            calls = [ToolCall(id=c["id"], name=c["function"]["name"],
                              arguments=json.loads(c["function"]["arguments"] or "{}"))
                     for c in msg.get("tool_calls") or []]
            return LLMResponse(content=msg.get("content"), tool_calls=calls, model=data.get("model", request.model),
                               usage=usage)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise InvalidModelOutput(response_received=True, response_usage=usage, response_stage=stage) from None

    def __repr__(self) -> str:
        return f"OpenAICompatProvider({self.name})"

    async def aclose(self) -> None:
        await self._client.aclose()
