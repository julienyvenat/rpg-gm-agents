"""Page santé, lot 0 : contexte d'action dans chaque ligne, filtre de secrets, X-Request-ID propagé (SA-7)."""
import asyncio
import io
import json
import logging

import httpx
import httpx2
import pytest

from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.types import LLMRequest, Message
from rpg_gm_agents.logging_utils import (CONTEXT, NO_REQUEST_ID, JsonFormatter, begin, bind, get_logger, log_event,
                                         propagate_request_id, redact)
from rpg_gm_agents.mcp_clients.backend import HttpMcpBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext
from tests.support.env import Env, action_script

RID = "5f0c3a52-6a43-4c4e-9a43-3c1e1f6b2d10"
SENTINELS = {
    "jwt": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJTRU5USU5FTCJ9.c2lnbmF0dXJlU0VOVElORUw",
    "anthropic": "sk-ant-api03-SENTINELKEY0123456789",
    "openrouter": "sk-or-v1-SENTINELKEY0123456789",
    "google": "AIzaSENTINELKEY0123456789abcdef",
    "password": "SENTINEL-PASSWORD-42",
    "signature": "SENTINELSIGNATURE42",
    "pem": "MIIEvSENTINELPEMBODY",
}
PLAYER_SECRET, GM_SECRET = "SENTINEL-PLAYER-TEXT-7", "SENTINEL-GM-SECRET-9"


@pytest.fixture
def logs():
    """Lignes JSON écrites pendant le test (journal du service et bibliothèques)."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    loggers = (get_logger(), logging.getLogger())
    for logger in loggers:
        logger.addHandler(handler)
    stream.events = lambda: [json.loads(row) for row in stream.getvalue().splitlines() if row.startswith("{")]
    yield stream
    for logger in loggers:
        logger.removeHandler(handler)


def test_redact_masks_known_secret_shapes_and_keeps_ordinary_fields():
    text = (f"Bearer {SENTINELS['jwt']} key={SENTINELS['anthropic']} {SENTINELS['openrouter']} {SENTINELS['google']} "
            f"password={SENTINELS['password']} https://bob:{SENTINELS['password']}@hub/x?a=1&sig={SENTINELS['signature']} "
            f"-----BEGIN PRIVATE KEY-----\n{SENTINELS['pem']}\n-----END PRIVATE KEY----- "
            f'{{"token": "{SENTINELS["password"]}"}}')
    masked = redact(text)
    assert not [name for name, value in SENTINELS.items() if value in masked], masked
    assert "password=[redacted]" in masked and "&sig=[redacted]" in masked and "://[redacted]@hub" in masked
    ordinary = ('{"route": "/api/v1/sessions/{session_id}/turns", "tokens_in": 12, "tokens_out": 3, "cost_eur": 0.0012, '
                '"model": "claude-sonnet-4-5", "reason": "budget_exceeded"}')
    assert redact(ordinary) == ordinary


def test_every_line_carries_action_context_and_is_filtered(logs):
    token = begin(RID)
    try:
        bind(user_id="service/table", session_id="session-1", ignored="x")
        log_event("tool.call", tool="get_entity", ok=True, tokens_in=12, session_id="")  # vide : le contexte reste
        logging.getLogger("httpx").warning("raw %s", SENTINELS["jwt"])
        log_event("turn.failed", code="internal_error", reason="Bearer " + SENTINELS["jwt"])
    finally:
        CONTEXT.reset(token)
    log_event("tool.call", tool="get_entity", ok=True)
    own, lib, leaked, outside = logs.events()
    assert own["request_id"] == lib["request_id"] == leaked["request_id"] == RID
    assert own["user_id"] == lib["user_id"] == "service/table" and own["session_id"] == lib["session_id"] == "session-1"
    assert "ignored" not in own and own["tokens_in"] == 12
    assert lib["event"] == "library_event" and "raw" not in json.dumps(lib)
    assert SENTINELS["jwt"] not in logs.getvalue() and leaked["reason"] == "[redacted]"
    assert not {"request_id", "session_id", "user_id"} & outside.keys()


@pytest.mark.parametrize("lib", [httpx, httpx2], ids=["httpx", "httpx2"])
def test_outgoing_httpx_calls_carry_the_action_request_id(lib):
    propagate_request_id()
    propagate_request_id()  # idempotent
    seen = []
    transport = lib.MockTransport(lambda request: seen.append(request.headers.get("x-request-id")) or lib.Response(204))

    async def async_call():
        async with lib.AsyncClient(transport=transport) as client:
            await client.get("http://codex.invalid/x")

    token = begin(RID)
    try:
        lib.Client(transport=transport).get("http://hub.invalid/x")
        asyncio.run(async_call())
        lib.Client(transport=transport).get("http://hub.invalid/x", headers={"X-Request-ID": "explicit"})
        lib.Client(transport=transport).get("https://provider.invalid/x", extensions={NO_REQUEST_ID: True})
    finally:
        CONTEXT.reset(token)
    lib.Client(transport=transport).get("http://hub.invalid/x")
    assert seen == [RID, RID, "explicit", None, None]


def test_llm_provider_clients_never_send_the_request_id(monkeypatch):
    """OpenAI/OpenRouter, Gemini et le SDK Anthropic : l'identifiant reste interne."""
    from rpg_gm_agents.llm import claude_api
    from rpg_gm_agents.llm.claude_api import ClaudeProvider
    from rpg_gm_agents.llm.gemini import GeminiProvider
    from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider

    propagate_request_id()
    seen = []

    def record(lib):
        return lib.MockTransport(lambda request: seen.append((request.url.host, request.headers.get("x-request-id")))
                                 or lib.Response(503))

    monkeypatch.setattr(claude_api.anthropic, "DefaultAsyncHttpxClient",
                        lambda **kw: httpx2.AsyncClient(transport=record(httpx2)))
    request = LLMRequest(model="m", messages=[Message("user", "hello")])
    providers = [OpenAICompatProvider("openrouter", SENTINELS["openrouter"], base_url="http://openrouter.invalid/v1",
                                      client=httpx.AsyncClient(transport=record(httpx))),
                 GeminiProvider(SENTINELS["google"], base_url="http://gemini.invalid",
                                client=httpx.AsyncClient(transport=record(httpx))),
                 ClaudeProvider(SENTINELS["anthropic"], base_url="http://anthropic.invalid", timeout=5)]
    providers[2]._client = providers[2]._client.with_options(max_retries=0)

    async def go():
        for provider in providers:
            with pytest.raises(LLMUnavailable):
                await provider.complete(request)

    token = begin(RID)
    try:
        asyncio.run(go())
    finally:
        CONTEXT.reset(token)
    assert {host for host, _ in seen} == {"openrouter.invalid", "gemini.invalid", "anthropic.invalid"}
    assert [rid for _, rid in seen if rid] == []


def test_mcp_http_backend_carries_the_action_request_id():
    """Un appel d'outil fait pendant une action (contexte d'appel créé sans identifiant explicite) porte son id."""
    propagate_request_id()
    seen = []
    backend = HttpMcpBackend("http://rules.invalid/mcp", transport=httpx2.MockTransport(
        lambda request: seen.append(request.headers.get("x-request-id")) or httpx2.Response(503)))

    async def go():
        ctx = CallContext(view="gm")
        try:
            await backend.call("get_entity", {}, token="T", request_id=ctx.request_id)
        except Exception:  # noqa: BLE001 - service factice indisponible : seul l'en-tête compte
            pass
        return ctx.request_id

    token = begin(RID)
    try:
        assert asyncio.run(go()) == RID
    finally:
        CONTEXT.reset(token)
    assert seen and set(seen) == {RID}


def turn_env(tmp_path):
    e = Env(tmp_path)
    e.provider.push(*action_script(e.pc))
    rules = e.world.rules.handler

    def handler(tool, args, token):  # un enregistrement de bibliothèque émis pendant le tour, dans la tâche du tour
        logging.getLogger("httpx").warning("rules call %s", args)
        out = rules(tool, args, token)
        return {**out, "gm_secret": GM_SECRET} if isinstance(out, dict) else out
    e.world.rules.handler = handler
    return e


def test_a_table_request_id_reaches_every_mcp_call_and_log_line_of_the_turn(tmp_path, logs):
    e = turn_env(tmp_path)
    sid = e.create_session().json()["id"]
    backends = (e.world.rules, e.world.chars, e.world.codex, e.world.media)
    for backend in backends:
        backend.calls.clear()  # appels de la création de session : une autre requête
    r = e.turn(sid, extra={"X-Request-ID": RID})
    assert r.status_code == 200 and r.headers["X-Request-ID"] == RID
    e.drain()
    calls = [c for backend in backends for c in backend.calls]
    assert {c["tool"] for c in calls} >= {"get_entity", "get_character", "apply_damage"}
    assert {c["request_id"] for c in calls} == {RID}
    events = [ev for ev in logs.events() if ev.get("request_id") == RID]
    request = next(ev for ev in events if ev["event"] == "http.request")
    assert request["session_id"] == sid and request["user_id"] == "user/mj" and request["status"] == 200
    assert [ev for ev in events if ev["event"] == "library_event" and ev.get("session_id") == sid]
    assert {ev["event"] for ev in events} >= {"http.request", "tool.call", "library_event"}
    assert all(ev.get("session_id") == sid for ev in events if ev["event"] == "tool.call")


def test_no_sentinel_reaches_the_logs_of_a_turn(tmp_path, logs, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINELS["anthropic"])
    e = turn_env(tmp_path)
    codex = e.world.codex.handler
    e.world.codex.handler = lambda t, a, k: {**codex(t, a, k), "secret": GM_SECRET}
    chars = e.world.chars.handler

    def characters(tool, args, token):  # un code d'erreur amont qui transporterait une clé : filtré
        if tool == "apply_damage":
            return ToolResult(False, {"error": {"code": "x"}}, f"api_key={SENTINELS['anthropic']}")
        return chars(tool, args, token)
    e.world.chars.handler = characters
    sid = e.create_session().json()["id"]
    text = f"Je dis {PLAYER_SECRET} password={SENTINELS['password']} {SENTINELS['jwt']}"
    assert e.turn(sid, text=text, extra={"X-Request-ID": RID}).status_code == 200
    e.provider.push(LLMUnavailable(f"invalid x-api-key {SENTINELS['anthropic']}"))
    assert e.turn(sid, text=text + " encore").status_code == 200
    e.drain()
    out = logs.getvalue()
    assert [ev for ev in logs.events() if ev["event"] == "turn.failed"]
    assert "api_key=[redacted]" in out
    leaked = [name for name, value in {**SENTINELS, "player": PLAYER_SECRET, "gm": GM_SECRET}.items() if value in out]
    assert not leaked, leaked


def test_an_upstream_error_code_outside_the_common_format_is_replaced():
    from types import SimpleNamespace
    from rpg_gm_agents.mcp_clients.backend import parse_call_result
    def failed(code):
        return SimpleNamespace(is_error=True, content=[], structured_content={"error": {"code": code}})
    assert parse_call_result(failed("not_found")).error_code == "not_found"
    assert parse_call_result(failed("Bearer " + SENTINELS["jwt"])).error_code == "internal_error"
