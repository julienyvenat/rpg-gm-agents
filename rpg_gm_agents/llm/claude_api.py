"""Fournisseur Claude direct (API Messages d'Anthropic, SDK officiel) : outils, sorties structurées, cache des prompts,
traitement par lots pour le banc d'évaluation (CDC Claude API, lots 0 et 1).

Cache : l'API rend toujours outils → système → messages. Le dernier bloc du système (consignes de l'agent) porte un point
de cache : outils et consignes forment le préfixe stable partagé par tous les appels d'un même agent. Le cache automatique
(`cache_control` de la requête) couvre en plus toute la conversation, que la boucle d'outils renvoie à chaque tour.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import anthropic

from rpg_gm_agents.config import key_rejected_message
from rpg_gm_agents.errors import InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, Message, ToolCall, Usage, valid_token_count
from rpg_gm_agents.logging_utils import log_event, third_party

DEFAULT_URL = "https://api.anthropic.com"
CACHE = {"type": "ephemeral"}
EMPTY = "(empty)"  # l'API refuse un bloc de texte vide


def _text(value: str | None) -> str:
    return value if value else EMPTY


def _tool_error(content: str | None) -> bool:
    try:
        decoded = json.loads(content or "")
    except (ValueError, TypeError):
        return False
    return isinstance(decoded, dict) and "error" in decoded


def _assistant(m: Message) -> dict[str, Any]:
    if m.provider_blocks:
        return {"role": "assistant", "content": [dict(b) for b in m.provider_blocks]}
    if not m.tool_calls:
        return {"role": "assistant", "content": _text(m.content)}
    blocks: list[dict[str, Any]] = [{"type": "text", "text": m.content}] if m.content else []
    blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in m.tool_calls]
    return {"role": "assistant", "content": blocks}


def _flatten(m: Message) -> Message:
    """Historique d'outils mis en texte : l'API refuse tool_use/tool_result dans une requête sans `tools` (relance
    structurée de l'arbitre après sa boucle d'outils)."""
    if m.role == "tool":
        return Message("user", f"[tool result {m.name or 'tool'}] {m.content or ''}")
    if m.role == "assistant" and m.tool_calls:
        calls = [f"[tool call {c.name} {json.dumps(c.arguments, ensure_ascii=False)}]" for c in m.tool_calls]
        return Message("assistant", "\n".join(([m.content] if m.content else []) + calls))
    if m.role == "assistant" and m.provider_blocks:
        return Message("assistant", m.content)
    return m


def _messages(messages: list[Message], *, tools: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system = [{"type": "text", "text": m.content} for m in messages if m.role == "system" and m.content]
    out: list[dict[str, Any]] = []
    for m in messages if tools else [_flatten(m) for m in messages]:
        if m.role == "system":
            continue
        if m.role == "assistant":
            out.append(_assistant(m))
            continue
        if m.role == "tool":
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": _text(m.content)}
            if _tool_error(m.content):
                block["is_error"] = True
        else:
            block = {"type": "text", "text": _text(m.content)}
            if m.cache_split and 0 < m.cache_split < len(block["text"]):
                # Contexte stable (scène, résumés) en tête, avec son propre point de cache ; la suite change à chaque tour.
                text = block["text"]
                out.append({"role": "user", "content": [{"type": "text", "text": text[:m.cache_split], "cache_control": CACHE},
                                                        {"type": "text", "text": text[m.cache_split:]}]})
                continue
        prev = out[-1] if out else None
        if prev is not None and prev["role"] == "user" and isinstance(prev["content"], list):
            prev["content"].append(block)  # résultats d'outils groupés dans un seul message utilisateur
        elif m.role == "tool":
            out.append({"role": "user", "content": [block]})
        else:
            out.append({"role": "user", "content": block["text"]})
    if system:
        system[-1]["cache_control"] = CACHE
    return system, out


def _usage(u: Any, *, batch: bool = False) -> Usage | None:
    if u is None:
        return None
    values = (u.input_tokens, u.output_tokens, u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0)
    if not all(valid_token_count(v) for v in values):
        raise ValueError()
    return Usage(*values, batch=batch)


def _block(b: Any) -> dict[str, Any] | None:
    """Bloc de réponse à renvoyer tel quel au tour suivant (réflexion signée comprise)."""
    if b.type == "text":
        return {"type": "text", "text": b.text}
    if b.type == "tool_use":
        return {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
    if b.type == "thinking":
        return {"type": "thinking", "thinking": b.thinking, "signature": b.signature}
    if b.type == "redacted_thinking":
        return {"type": "redacted_thinking", "data": b.data}
    return None


def parse_message(msg: Any, request: LLMRequest, *, batch: bool = False) -> LLMResponse:
    usage, stage = None, "usage"
    try:
        usage = _usage(msg.usage, batch=batch)
        if msg.stop_reason == "refusal":
            raise InvalidModelOutput("The model declined the request", reason="llm_refused", response_received=True,
                                     response_usage=usage, response_stage="refusal")
        stage = "message"
        text = "".join(b.text for b in msg.content if b.type == "text") or None
        calls = [ToolCall(id=b.id, name=b.name, arguments=dict(b.input or {})) for b in msg.content if b.type == "tool_use"]
        blocks = [x for x in (_block(b) for b in msg.content) if x is not None]
        return LLMResponse(content=text, tool_calls=calls, usage=usage, model=msg.model or request.model,
                           provider_blocks=blocks if calls else None)
    except InvalidModelOutput:
        raise
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise InvalidModelOutput(response_received=True, response_usage=usage, response_stage=stage) from None


class ClaudeProvider:
    name = "anthropic"

    def __init__(self, api_key: str, *, base_url: str | None = None, timeout: float = 60.0, effort: str = "low",
                 thinking: str = "default", batch: bool = False, client: anthropic.AsyncAnthropic | None = None,
                 batch_poll_s: float = 30.0, batch_window_s: float = 1.0, batch_max_wait_s: float = 6 * 3600):
        # Clé et URL toujours explicites : le SDK ne va jamais chercher un autre identifiant dans l'environnement.
        # Client httpx2 du SDK marqué « tiers » : jamais notre X-Request-ID chez Anthropic.
        self._client = client or anthropic.AsyncAnthropic(api_key=api_key, base_url=(base_url or DEFAULT_URL).rstrip("/"),
                                                          timeout=timeout, max_retries=2,
                                                          http_client=third_party(anthropic.DefaultAsyncHttpxClient()))
        self.effort, self.thinking, self.batch = effort, thinking, batch
        self._poll, self._window, self._max_wait = batch_poll_s, batch_window_s, batch_max_wait_s
        self._queue: list[tuple[dict[str, Any], LLMRequest, asyncio.Future]] = []
        self._flusher: asyncio.Task | None = None

    def build_params(self, r: LLMRequest) -> dict[str, Any]:
        system, messages = _messages(r.messages, tools=bool(r.tools))
        params: dict[str, Any] = {"model": r.model, "max_tokens": r.max_tokens}
        # Ordre de rendu fixe côté API (outils, système, messages) ; l'ordre des clés ici le rappelle.
        if r.tools:
            params["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in r.tools]
        if system:
            params["system"] = system
        params["messages"] = messages
        if r.tools:
            # Seule la boucle d'outils renvoie la conversation : un appel unique ne paierait que l'écriture du cache.
            params["cache_control"] = CACHE
        # Pas de température : les modèles 5.5 la refusent. Pas de tool_choice : « auto » par défaut ; any/tool sont refusés.
        output: dict[str, Any] = {"effort": self.effort}
        if r.response_schema is not None:
            output["format"] = {"type": "json_schema", "schema": anthropic.transform_schema(r.response_schema)}
        params["output_config"] = output
        if self.thinking != "default":
            params["thinking"] = {"type": self.thinking}
        return params

    async def complete(self, request: LLMRequest) -> LLMResponse:
        params = self.build_params(request)
        if self.batch:
            return await self._batched(params, request)
        try:
            msg = await self._client.messages.create(**params)
        except anthropic.APIError as error:
            raise self._error(error) from None
        return parse_message(msg, request)

    def _error(self, error: anthropic.APIError) -> LLMUnavailable:
        """Jamais le corps de la réponse ni la clé : seulement le statut."""
        if isinstance(error, anthropic.AuthenticationError):
            return LLMUnavailable(key_rejected_message(self.name, 401), reason="llm_rejected")
        if isinstance(error, anthropic.RateLimitError):
            return LLMUnavailable(reason="llm_rate_limited")
        if isinstance(error, anthropic.APIStatusError) and error.status_code < 500 and error.status_code != 408:
            return LLMUnavailable(f"LLM provider refused the request (HTTP {error.status_code})", reason="llm_rejected")
        return LLMUnavailable()

    # --- Traitement par lots (banc d'évaluation, CA-12) : moitié prix, réponses en différé ------------------------------

    async def _batched(self, params: dict[str, Any], request: LLMRequest) -> LLMResponse:
        future = asyncio.get_running_loop().create_future()
        self._queue.append((params, request, future))
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.create_task(self._flush())
        return await future

    async def _flush(self) -> None:
        # Jusqu'à file vide : un appel arrivé pendant le suivi d'un lot part dans le lot suivant.
        while self._queue:
            await asyncio.sleep(self._window)  # regroupe les appels concurrents dans un même lot
            pending, self._queue = self._queue, []
            await self._send(pending)

    async def _send(self, pending: list[tuple[dict[str, Any], LLMRequest, asyncio.Future]]) -> None:
        ids = {f"r{i}": item for i, item in enumerate(pending)}
        try:
            results = await self._run_batch([{"custom_id": cid, "params": p} for cid, (p, _, _) in ids.items()])
        except BaseException as error:  # noqa: BLE001 - transmis à chaque appel en attente
            failure = self._error(error) if isinstance(error, anthropic.APIError) else (
                error if isinstance(error, LLMUnavailable) else LLMUnavailable(reason="llm_batch_failed"))
            for _, _, fut in ids.values():
                if not fut.done():
                    fut.set_exception(failure)
            if isinstance(error, asyncio.CancelledError):
                raise
            return
        for cid, (_, request, fut) in ids.items():
            if fut.done():
                continue
            result = results.get(cid)
            if result is None or result.type != "succeeded":
                fut.set_exception(LLMUnavailable("Batch request failed", reason="llm_batch_failed"))
                continue
            try:
                fut.set_result(parse_message(result.message, request, batch=True))
            except InvalidModelOutput as error:
                fut.set_exception(error)

    async def _run_batch(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        batch = await self._client.messages.batches.create(requests=requests)
        deadline = time.monotonic() + self._max_wait
        while batch.processing_status != "ended":
            if time.monotonic() > deadline:
                cancelled = await self._client.messages.batches.cancel(batch.id)
                counts = getattr(cancelled, "request_counts", None)
                # Les requêtes déjà réussies restent facturées : le signaler, faute de pouvoir les inscrire au suivi.
                log_event("llm.batch_cancelled", logging.WARNING, rows=getattr(counts, "succeeded", None),
                          reason="llm_batch_failed")
                raise LLMUnavailable("Batch took too long", reason="llm_batch_failed")
            await asyncio.sleep(self._poll)
            batch = await self._client.messages.batches.retrieve(batch.id)
        return {r.custom_id: r.result async for r in await self._client.messages.batches.results(batch.id)}

    def __repr__(self) -> str:
        return "ClaudeProvider()"

    async def aclose(self) -> None:
        await self._client.close()
