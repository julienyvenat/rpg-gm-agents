import asyncio
import json
import os
import stat
import time
import uuid
from contextlib import asynccontextmanager

import httpx
import httpx2
import jwt
import pytest
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from rpg_gm_agents.errors import ConfigError, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import CallableBackend, HttpMcpBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import (CATALOG, ENGINE, LLM_ROLES, CallContext, ToolDef, ToolRegistry,
                                                _obj, compact_result)
from rpg_gm_agents.mcp_clients.tokens import FileTokenProvider, HubTokenProvider, StaticTokenProvider

SECRET = "SENTINEL-SECRET-TOKEN"


def run(c):
    return asyncio.run(c)


def fake_jwt(iss="https://hub.jdr.yvenat.eu"):
    return jwt.encode({"iss": iss}, "k" * 32, algorithm="HS256")


def make_registry(handlers=None, **tok):
    backends = {s: CallableBackend((handlers or {}).get(s, lambda t, a, k: {"ok": True, "tool": t}))
                for s in ("rules", "characters", "codex", "media")}
    tokens = StaticTokenProvider({"rpg-rules": "T-rules", "rpg-characters": "T-char", "rpg-codex": "T-codex-gm",
                                  "rpg-codex:player": "T-codex-player", "rpg-media": "T-media", **tok})
    return ToolRegistry(backends, tokens), backends


CTX = CallContext(session_id="s1", turn_id="t1", campaign_ref="campaign/demo", universe_ref="universe/aria",
                  edition_id="dnd5e-srd-5.2.1", lang="fr")


# ---------- registre : isolement par rôle ----------
def test_each_role_only_sees_its_tools():
    reg, _ = make_registry()
    names = {r: {t.name for t in reg.tools_for(r)} for r in LLM_ROLES}
    assert "get_character_mechanics" in names["arbiter"] and "search_lore" not in names["arbiter"]
    assert "search_lore" in names["narrator"] and "apply_damage" not in names["narrator"]
    assert names["router"] == set() and reg.specs_for(ENGINE) == []
    assert names["director"] == {"list_styles"}
    # aucun outil de mutation ni de génération n'est exposé à un modèle
    mutating = {"apply_damage", "heal", "spend_slot", "add_condition", "create_entity", "generate_image",
                "generate_speech", "update_state", "reveal"}
    assert all(not (n & mutating) for n in names.values())
    for role in LLM_ROLES:
        for d in reg.tools_for(role):
            assert not (set(d.inject) & set(d.parameters["properties"]))  # le modèle ne voit pas les args injectés


def test_not_allowed_tool_is_refused_before_any_call():
    reg, b = make_registry()
    res = run(reg.call("narrator", "apply_damage", {"ident": "x"}, CTX))
    assert not res.ok and res.error_code == "tool_not_allowed"
    res = run(reg.call("arbiter", "does_not_exist", {}, CTX))
    assert res.error_code == "tool_not_allowed"
    assert all(not x.calls for x in b.values())
    assert [t.ok for t in reg.traces] == [False, False]


def test_context_injection_overrides_model_values():
    reg, b = make_registry()
    run(reg.call("arbiter", "get_entity", {"type": "spell", "slug_or_name": "fireball",
                                           "edition": "evil-edition", "lang": "en"}, CTX))
    sent = b["rules"].calls[0]
    assert sent["arguments"] == {"type": "spell", "slug_or_name": "fireball", "edition": "dnd5e-srd-5.2.1",
                                 "lang": "fr"}
    assert sent["token"] == "T-rules"
    run(reg.call("narrator", "search_lore", {"q": "dragon", "campaign_ref": "campaign/other",
                                             "universe_ref": "universe/other"}, CTX))
    sent = b["codex"].calls[0]["arguments"]
    assert sent["campaign_ref"] == "campaign/demo" and sent["universe_ref"] == "universe/aria"


def test_schema_validation_blocks_bad_arguments():
    reg, b = make_registry()
    for bad in ({}, {"q": 3}, {"q": "x", "limit": 999}, {"q": "x", "rogue": 1}):
        res = run(reg.call("narrator", "search_lore", bad, CTX))
        assert res.error_code == "validation_error"
    assert not b["codex"].calls


def test_lore_token_follows_view():
    reg, b = make_registry()
    run(reg.call("narrator", "search_lore", {"q": "a"}, CTX))
    run(reg.call("narrator", "search_lore", {"q": "a"}, CallContext(**{**CTX.__dict__, "view": "player"})))
    assert [c["token"] for c in b["codex"].calls] == ["T-codex-gm", "T-codex-player"]
    # un outil rules n'a pas de vue : toujours le même jeton
    run(reg.call("arbiter", "get_section", {"section_id": "a/b"},
                 CallContext(**{**CTX.__dict__, "view": "player"})))
    assert b["rules"].calls[0]["token"] == "T-rules"


def test_player_view_without_token_fails_closed_not_gm_fallback():
    reg, b = make_registry()
    reg._tokens = StaticTokenProvider({"rpg-codex": "T-codex-gm"})  # pas de jeton joueur
    with pytest.raises(UpstreamUnavailable):
        run(reg.call("narrator", "search_lore", {"q": "a"}, CallContext(**{**CTX.__dict__, "view": "player"})))
    assert not b["codex"].calls
    assert reg.traces[-1].ok is False and reg.traces[-1].error_code == "token_unavailable"


def test_engine_can_call_effects_and_traces_hide_arguments():
    reg, b = make_registry()
    args = {"ident": str(uuid.uuid4()), "amount": 5, "expected_version": 2, "operation_id": str(uuid.uuid4())}
    res = run(reg.call(ENGINE, "apply_damage", args, CTX))
    assert res.ok and b["characters"].calls[0]["token"] == "T-char"
    tr = reg.traces[-1]
    assert tr.tool == "apply_damage" and tr.service == "characters" and len(tr.args_hash) == 16
    assert tr.session_id == "s1" and tr.turn_id == "t1" and tr.ok
    assert "amount" not in json.dumps(tr.__dict__)  # seulement un hash des arguments


def test_upstream_error_is_traced_and_sanitized_for_llm():
    def handler(t, a, k):
        return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")

    reg, _ = make_registry({"rules": handler})
    out = run(reg.call_for_llm("arbiter", "get_entity", {"type": "spell", "slug_or_name": "zz"}, CTX))
    assert json.loads(out)["error"]["code"] == "not_found"
    assert reg.traces[-1].error_code == "not_found"
    reg2, _ = make_registry({"rules": lambda t, a, k: UpstreamUnavailable()})
    out = run(reg2.call_for_llm("arbiter", "get_section", {"section_id": "a"}, CTX))
    assert json.loads(out)["error"]["code"] == "service_unavailable" and SECRET not in out
    assert reg2.traces[-1].ok is False


def test_trace_sink_and_local_tool():
    seen = []
    reg, _ = make_registry()
    reg._sink = seen.append

    async def roll(args, ctx):
        return {"total": 7}

    reg.register_local(ToolDef("roll_dice", "local", "local:roll", "Roll", _obj({"expression": {"type": "string"}},
                                                                                  ["expression"]), ("arbiter",)), roll)
    assert "roll_dice" in {s.name for s in reg.specs_for("arbiter")} and "roll_dice" not in {
        s.name for s in reg.specs_for("narrator")}
    res = run(reg.call("arbiter", "roll_dice", {"expression": "1d20"}, CTX))
    assert res.data == {"total": 7} and seen and seen[0].tool == "roll_dice"
    assert run(reg.call("narrator", "roll_dice", {"expression": "1d20"}, CTX)).error_code == "tool_not_allowed"


def test_compact_result_keeps_attribution():
    big = {"license": "CC-BY-4.0", "attribution": "SRD", "items": ["x" * 100] * 500}
    out = json.loads(compact_result(ToolResult(True, big)))
    assert out["truncated"] and out["license"] == "CC-BY-4.0" and out["attribution"] == "SRD"
    assert len(json.dumps(out)) < 13_000
    assert compact_result(ToolResult(True, {"a": 1})) == '{"a": 1}'


def test_catalog_names_unique_and_scopes_valid():
    import re
    assert len({t.name for t in CATALOG}) == len(CATALOG)
    assert all(re.fullmatch(r"[a-z]+(?:-[a-z]+)*:[a-z_]+", t.scope) for t in CATALOG)
    assert all(t.scope.split(":")[0] == t.service for t in CATALOG)


# ---------- jetons ----------
def test_file_token_provider(tmp_path):
    p = FileTokenProvider(tmp_path)
    tok = fake_jwt()
    f = tmp_path / "rpg-codex.token"
    f.write_text(tok)
    f.chmod(0o644)
    with pytest.raises(ConfigError):
        run(p.token("rpg-codex", ["codex:read"]))  # lisible par d'autres : refusé
    f.chmod(0o600)
    assert run(p.token("rpg-codex", ["codex:read"])) == tok
    with pytest.raises(UpstreamUnavailable):
        run(p.token("rpg-codex", ["codex:read"], view="player"))  # pas de jeton joueur : pas de repli MJ
    link = tmp_path / "rpg-media.token"
    link.symlink_to(f)
    with pytest.raises(ConfigError):
        run(p.token("rpg-media", ["media:read"]))
    with pytest.raises(ConfigError):
        run(p.token("../etc", ["x:y"]))
    f.write_text(tok + "X")  # rechargé à chaque appel
    assert run(p.token("rpg-codex", ["codex:read"])).endswith("X")


def test_dev_issuer_refused_in_production(tmp_path):
    f = tmp_path / "rpg-rules.token"
    f.write_text(fake_jwt("urn:rpg:dev:local"))
    f.chmod(0o600)
    assert run(FileTokenProvider(tmp_path, env="dev").token("rpg-rules", ["rules:read"]))
    with pytest.raises(ConfigError):
        run(FileTokenProvider(tmp_path, env="production").token("rpg-rules", ["rules:read"]))
    with pytest.raises(ConfigError):
        run(StaticTokenProvider({"rpg-rules": fake_jwt("urn:rpg:dev:local")}, env="production").token("rpg-rules", []))


def hub_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_hub_token_provider_caches_and_hides_secret():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"access_token": fake_jwt(), "token_type": "Bearer", "expires_in": 300})

    p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, client=hub_client(handler))
    t1 = run(p.token("rpg-rules", ["rules:read"]))
    assert run(p.token("rpg-rules", ["rules:read"])) == t1 and len(calls) == 1
    run(p.token("rpg-codex", ["codex:read"]))
    assert len(calls) == 2 and calls[0] == {"service": "gm-agents", "secret": "s" * 43, "audience": "rpg-rules",
                                            "scopes": ["rules:read"]}
    assert "s" * 43 not in repr(p)
    with pytest.raises(UpstreamUnavailable) as e:
        run(p.token("rpg-codex", ["codex:read"], view="player"))
    assert e.value.reason == "player_view_unavailable"


def test_hub_token_provider_errors_and_validation():
    with pytest.raises(ConfigError):
        HubTokenProvider("https://hub.test", "gm-agents", "short")
    for resp in (httpx.Response(403, json={"error": {"code": "forbidden"}}), httpx.Response(200, json={})):
        p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, client=hub_client(lambda r, resp=resp: resp))
        with pytest.raises(UpstreamUnavailable):
            run(p.token("rpg-rules", ["rules:read"]))

    def boom(request):
        raise httpx.ConnectError("down " + SECRET)

    p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, client=hub_client(boom))
    with pytest.raises(UpstreamUnavailable) as e:
        run(p.token("rpg-rules", ["rules:read"]))
    assert SECRET not in str(e.value)
    p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, env="production", client=hub_client(
        lambda r: httpx.Response(200, json={"access_token": fake_jwt("urn:rpg:dev:local"), "expires_in": 300})))
    with pytest.raises(ConfigError):
        run(p.token("rpg-rules", ["rules:read"]))


# ---------- transport MCP réel (ASGI en mémoire) ----------
def build_fake_service():
    server = MCPServer("fake")

    @server.tool(description="Echo the bearer and request id seen by the service.")
    async def whoami(ctx: Context, lang: str = "en") -> CallToolResult:
        h = ctx.request_context.request.headers
        data = {"auth": h.get("authorization"), "rid": h.get("x-request-id"), "lang": lang}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))], structured_content=data)

    @server.tool(description="Always fails with a business error.")
    async def nope(ctx: Context) -> CallToolResult:
        err = {"error": {"code": "forbidden", "message": "no", "details": []}, "request_id": "x"}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(err))], structured_content=err,
                              is_error=True)

    app = server.streamable_http_app(json_response=True, stateless_http=True, transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False))
    return app


@asynccontextmanager
async def live(app):
    async with app.router.lifespan_context(app):
        yield HttpMcpBackend("http://svc.test/mcp", transport=httpx2.ASGITransport(app=app))


def test_http_backend_sends_bearer_and_request_id():
    async def go():
        async with live(build_fake_service()) as backend:
            rid = str(uuid.uuid4())
            ok = await backend.call("whoami", {"lang": "fr"}, token="TKN", request_id=rid)
            err = await backend.call("nope", {}, token="TKN", request_id=rid)
            return ok, err, rid

    ok, err, rid = run(go())
    assert ok.ok and ok.data == {"auth": "Bearer TKN", "rid": rid, "lang": "fr"}
    assert not err.ok and err.error_code == "forbidden"


def test_http_backend_unreachable_is_upstream_unavailable():
    def refuse(request):
        raise httpx2.ConnectError("boom " + SECRET)

    b = HttpMcpBackend("http://svc.test/mcp", transport=httpx2.MockTransport(refuse))
    with pytest.raises(UpstreamUnavailable) as e:
        run(b.call("whoami", {}, token=SECRET, request_id=str(uuid.uuid4())))
    assert SECRET not in str(e.value) and e.value.__cause__ is None


def test_registry_end_to_end_over_real_mcp_transport():
    app = build_fake_service()

    async def go():
        async with live(app) as backend:
            reg = ToolRegistry({"rules": backend}, StaticTokenProvider({"rpg-rules": "T-rules"}))
            # un outil réel du catalogue appelé sur un serveur qui ne l'expose pas : erreur propre, tracée
            return await reg.call_for_llm("arbiter", "get_section", {"section_id": "a/b"}, CTX), reg

    out, reg = run(go())
    assert "error" in json.loads(out)
    assert reg.traces[-1].service == "rules" and reg.traces[-1].tool == "get_section"
