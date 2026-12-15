import asyncio
import json
import os
import stat
import sys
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
from rpg_gm_agents.mcp_clients.registry import (CATALOG, CREATOR, ENGINE, LLM_ROLES, CallContext, ToolDef, ToolRegistry,
                                                _obj, compact_result)
from rpg_gm_agents.mcp_clients.tokens import FileTokenProvider, HubTokenProvider, StaticTokenProvider

if sys.version_info < (3, 11):  # Python 3.10 de la CI : le rétroportage installé avec anyio
    from exceptiongroup import ExceptionGroup

SECRET = "SENTINEL-SECRET-TOKEN"


def run(c):
    return asyncio.run(c)


def fake_jwt(iss="https://hub.jdr.yvenat.eu"):
    return jwt.encode({"iss": iss}, "k" * 32, algorithm="HS256")


def make_registry(handlers=None, planned=True, **tok):
    backends = {s: CallableBackend((handlers or {}).get(s, lambda t, a, k: {"ok": True, "tool": t}))
                for s in ("rules", "characters", "codex", "media")}
    tokens = StaticTokenProvider({"rpg-rules": "T-rules", "rpg-characters": "T-char", "rpg-codex": "T-codex-gm",
                                  "rpg-codex:player": "T-codex-player", "rpg-media": "T-media", **tok})
    return ToolRegistry(backends, tokens, enable_planned=planned), backends


CHAR = str(uuid.uuid4())
CTX = CallContext(view="gm", character_ids=frozenset({CHAR}), session_id="s1", turn_id="t1", campaign_ref="campaign/demo", universe_ref="universe/aria",
                  edition_id="dnd5e-srd-5.2.1", lang="fr")

PLAYER = CallContext(**{**CTX.__dict__, "view": "player"})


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
                                             "universe_id": "universe/other"}, CTX))
    sent = b["codex"].calls[0]["arguments"]
    assert sent["campaign_ref"] == "campaign/demo" and sent["universe_id"] == "universe/aria"


def test_schema_validation_blocks_bad_arguments():
    reg, b = make_registry()
    for bad in ({}, {"q": 3}, {"q": "x", "limit": 999}, {"q": "x", "rogue": 1}):
        res = run(reg.call("narrator", "search_lore", bad, CTX))
        assert res.error_code == "validation_error"
    assert not b["codex"].calls


def test_lore_token_follows_view():
    reg, b = make_registry()
    run(reg.call("narrator", "search_lore", {"q": "a"}, CTX))
    run(reg.call("narrator", "search_lore", {"q": "a"}, PLAYER))
    assert [c["token"] for c in b["codex"].calls] == ["T-codex-gm", "T-codex-player"]
    # un outil rules n'a pas de vue : toujours le même jeton
    run(reg.call("arbiter", "get_section", {"section_id": "a/b"},
                 PLAYER))
    assert b["rules"].calls[0]["token"] == "T-rules"


def test_player_view_without_token_fails_closed_not_gm_fallback():
    reg, b = make_registry()
    reg._tokens = StaticTokenProvider({"rpg-codex": "T-codex-gm"})  # pas de jeton joueur
    with pytest.raises(UpstreamUnavailable):
        run(reg.call("narrator", "search_lore", {"q": "a"}, PLAYER))
    assert not b["codex"].calls
    assert reg.traces[-1].ok is False and reg.traces[-1].error_code == "token_unavailable"


def test_engine_can_call_effects_and_traces_hide_arguments():
    reg, b = make_registry()
    args = {"ident": CHAR, "amount": 5, "expected_version": 2, "operation_id": str(uuid.uuid4())}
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
    attempts = []

    def flaky(request):  # une coupure de transport isolée ne doit pas faire perdre un appel d'outil (ex. citation de règle)
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.RemoteProtocolError("connection dropped")
        return httpx.Response(200, json={"access_token": fake_jwt(), "expires_in": 300})

    p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, client=hub_client(flaky))
    assert run(p.token("rpg-rules", ["rules:read"])) and len(attempts) == 2
    p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, env="production", client=hub_client(
        lambda r: httpx.Response(200, json={"access_token": fake_jwt("urn:rpg:dev:local"), "expires_in": 300})))
    with pytest.raises(ConfigError):
        run(p.token("rpg-rules", ["rules:read"]))


def _hub_attempts(behaviours):
    """Provider dont chaque POST consomme un comportement (Response ou exception) ; renvoie (provider, compteur)."""
    seq, calls = list(behaviours), []

    def handler(request):
        calls.append(1)
        b = seq[min(len(calls), len(seq)) - 1]
        if isinstance(b, Exception):
            raise b
        return b

    return HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, client=hub_client(handler)), calls


def _good():
    return httpx.Response(200, json={"access_token": fake_jwt(), "expires_in": 300})


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
def test_hub_token_provider_never_retries_http_statuses(status):
    p, calls = _hub_attempts([httpx.Response(status), _good()])
    with pytest.raises(UpstreamUnavailable) as e:
        run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "token_unavailable" and len(calls) == 1


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.ConnectTimeout("t"), httpx.WriteTimeout("t"),
                                 httpx.PoolTimeout("t")])
def test_hub_token_provider_never_retries_timeouts(exc):
    p, calls = _hub_attempts([exc, _good()])
    with pytest.raises(UpstreamUnavailable) as e:
        run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "hub_unavailable" and len(calls) == 1


@pytest.mark.parametrize("exc", [httpx.RemoteProtocolError("x"), httpx.ReadError("x"), httpx.ConnectError("x")])
def test_hub_token_provider_retries_once_on_dropped_connection(exc):
    p, calls = _hub_attempts([exc, _good()])
    assert run(p.token("rpg-rules", ["rules:read"])) and len(calls) == 2


def test_hub_token_provider_two_transport_errors_stop_without_loop():
    p, calls = _hub_attempts([httpx.RemoteProtocolError("x"), httpx.ReadError("y"), _good()])
    with pytest.raises(UpstreamUnavailable) as e:
        run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "hub_unavailable" and len(calls) == 2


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


# ---------- non-régression de la revue 03 ----------
import ast  # noqa: E402
from pathlib import Path  # noqa: E402

from rpg_gm_agents.mcp_clients.backend import classify_transport_error  # noqa: E402


@pytest.fixture
def planned_search_lore(monkeypatch):
    """Aucun outil du catalogue n'est plus « prévu » : on simule un outil pas encore publié par un service."""
    import dataclasses

    from rpg_gm_agents.mcp_clients import registry as reg_mod
    d = dataclasses.replace(reg_mod.BY_NAME["search_lore"], planned=True)
    monkeypatch.setattr(reg_mod, "CATALOG", tuple(d if x.name == "search_lore" else x for x in reg_mod.CATALOG))
    monkeypatch.setitem(reg_mod.BY_NAME, "search_lore", d)


def test_planned_tools_are_hidden_and_refused_by_default(planned_search_lore):
    reg, b = make_registry(planned=False)
    assert "search_lore" not in {s.name for s in reg.specs_for("narrator")}
    res = run(reg.call("narrator", "search_lore", {"q": "x"}, CTX))
    assert res.error_code == "tool_unavailable" and not b["codex"].calls
    reg2, _ = make_registry(planned=True)
    assert "search_lore" in {s.name for s in reg2.specs_for("narrator")}


def test_view_is_mandatory_and_validated():
    with pytest.raises(TypeError):
        CallContext()  # pas de vue par défaut : jamais de repli silencieux sur la vue MJ
    reg, b = make_registry()
    with pytest.raises(ConfigError):
        run(reg.call("narrator", "search_lore", {"q": "x"}, CallContext(view="zzz")))
    assert not b["codex"].calls


def test_character_ident_must_belong_to_the_session():
    reg, b = make_registry()
    other = str(uuid.uuid4())
    assert run(reg.call("arbiter", "get_character", {"ident": other}, CTX)).error_code == "forbidden"
    assert run(reg.call(ENGINE, "apply_damage", {"ident": other, "amount": 1, "expected_version": 1,
                                                 "operation_id": str(uuid.uuid4())}, CTX)).error_code == "forbidden"
    no_pc = CallContext(view="gm")  # aucun PJ de session : aucune lecture de fiche
    assert run(reg.call("arbiter", "get_character", {"ident": CHAR}, no_pc)).error_code == "forbidden"
    assert not b["characters"].calls
    assert run(reg.call("arbiter", "get_character", {"ident": CHAR}, CTX)).ok


def test_create_entity_never_uses_the_service_token():
    d = next(x for x in CATALOG if x.name == "create_entity")
    # Le code du service et le Claude du membre (profil créateur d'univers), toujours avec le jeton du membre.
    assert not d.planned and d.user_token and d.roles == (ENGINE, CREATOR) and d.scope == "codex:write"
    reg, b = make_registry(planned=False)
    with pytest.raises(Exception) as e:  # pas de jeton utilisateur : refus, jamais de repli sur le jeton de service
        run(reg.call(ENGINE, "create_entity", {"entity": {}}, CTX))
    assert getattr(e.value, "reason", "") == "user_token_required" and not b["codex"].calls
    mine = CallContext(**{**CTX.__dict__, "user_tokens": {"rpg-codex": "USER-TOKEN"}})
    assert run(reg.call(ENGINE, "create_entity", {"entity": {"id": "lore/x"}}, mine)).ok
    assert b["codex"].calls[0]["token"] == "USER-TOKEN"  # jeton de l'utilisateur, pas T-codex-gm
    assert run(reg.call("narrator", "create_entity", {"entity": {}}, mine)).error_code == "tool_not_allowed"  # jamais un LLM


def test_oversized_attribution_is_bounded():
    big = {"license": "L" * 1_000_000, "attribution": {"a": "x" * 50_000}, "sources": ["s"] * 10, "items": ["x"] * 9000}
    out = compact_result(ToolResult(True, big))
    assert len(out) <= 13_000 and json.loads(out)["truncated"]


def test_unknown_tool_name_is_not_traced_verbatim_and_traces_are_bounded():
    reg, _ = make_registry()
    evil = "x\n" * 50_000
    run(reg.call("arbiter", evil, {}, CTX))
    assert reg.traces[-1].tool == "<unknown>"
    assert reg.traces.maxlen == 10_000


def test_local_handler_exceptions_and_bad_arguments_are_contained():
    reg, _ = make_registry()

    async def bad(args, ctx):
        raise RuntimeError(f"secret {SECRET}")

    reg.register_local(ToolDef("boom", "local", "local:x", "d", _obj({}), ("arbiter",)), bad)
    out = run(reg.call_for_llm("arbiter", "boom", {}, CTX))
    assert SECRET not in out and json.loads(out)["error"]["code"] == "internal_error"
    assert run(reg.call("arbiter", "get_section", ["not", "a", "dict"], CTX)).error_code == "validation_error"
    assert run(reg.call("arbiter", "get_section", {"section_id": "x" * 10_000}, CTX)).error_code == "validation_error"
    with pytest.raises(ValueError):
        reg.register_local(ToolDef("get_section", "local", "local:x", "d", _obj({}), ("arbiter",)), bad)


def test_token_provider_hardening(tmp_path):
    d = tmp_path / "tok"
    d.mkdir()
    p = FileTokenProvider(d)
    f = d / "rpg-rules.token"
    f.write_text(fake_jwt())
    f.chmod(0o600)
    d.chmod(0o777)  # dossier modifiable par tous : refusé
    with pytest.raises(ConfigError):
        run(p.token("rpg-rules", ["rules:read"]))
    d.chmod(0o700)
    assert run(p.token("rpg-rules", ["rules:read"]))
    with pytest.raises(ConfigError):
        run(StaticTokenProvider({"rpg-rules": "x", "rpg-rules:zzz": "y"}).token("rpg-rules", [], view="zzz"))
    # claims non-objet : ConfigError, pas AttributeError
    bad = "a." + __import__("base64").urlsafe_b64encode(b"[1]").decode().rstrip("=") + ".c"
    with pytest.raises(ConfigError):
        run(StaticTokenProvider({"rpg-rules": bad}, env="production").token("rpg-rules", []))


def test_hub_url_must_be_https_and_ttl_is_clamped():
    with pytest.raises(ConfigError):
        HubTokenProvider("http://hub.jdr.yvenat.eu", "gm-agents", "s" * 43)
    with pytest.raises(ConfigError):
        HubTokenProvider("http://127.0.0.1:1", "gm-agents", "s" * 43, env="production")
    HubTokenProvider("http://127.0.0.1:1", "gm-agents", "s" * 43, env="dev")
    n = []

    def handler(request):
        n.append(1)
        return httpx.Response(200, json={"access_token": fake_jwt(), "expires_in": 10**9})

    async def go():
        p = HubTokenProvider("https://hub.test", "gm-agents", "s" * 43, client=hub_client(handler))
        await p.token("rpg-rules", ["rules:read"])
        assert next(iter(p._cache.values()))[1] - time.monotonic() <= 300

    run(go())


def test_transport_errors_are_classified():
    r401 = httpx2.HTTPStatusError("x", request=httpx2.Request("POST", "http://a"), response=httpx2.Response(401))
    r403 = httpx2.HTTPStatusError("x", request=httpx2.Request("POST", "http://a"), response=httpx2.Response(403))
    assert classify_transport_error(r401) == "upstream_unauthorized"
    assert classify_transport_error(r403) == "upstream_forbidden"
    class Group(Exception):
        exceptions = (r401,)

    assert classify_transport_error(Group()) == "upstream_unauthorized"
    assert classify_transport_error(RuntimeError("?")) == "upstream_unavailable"


def test_real_transport_unknown_tool_is_tool_not_found():
    app = build_fake_service()

    async def go():
        async with live(app) as backend:
            return await backend.call("tool_that_does_not_exist", {}, token="T", request_id=str(uuid.uuid4()))

    res = run(go())
    assert not res.ok and res.error_code == "tool_not_found"


# ---------- contrat : le catalogue correspond aux serveurs réels ----------
ROOT = Path(__file__).resolve().parents[2]
SERVERS = {"rules": ROOT / "rpg-rules/rpg_rules/mcp/server.py", "characters": ROOT / "rpg-characters/rpg_characters/mcp/server.py",
           "media": ROOT / "rpg-media/rpg_media/mcp/server.py", "codex": ROOT / "rpg-codex/rpg_codex/mcp/server.py"}


def server_tools(path):
    tree = ast.parse(path.read_text())
    out = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "tool" for d in n.decorator_list):
            out[n.name] = {a.arg for a in n.args.args + n.args.kwonlyargs}
    return out


@pytest.mark.parametrize("service", list(SERVERS))
def test_catalog_matches_real_mcp_servers(service):
    path = SERVERS[service]
    if not path.exists():
        pytest.skip("serveur frère absent")
    real = server_tools(path)
    for d in CATALOG:
        if d.service != service or d.planned:
            continue
        assert d.mcp_name in real, f"{service}:{d.mcp_name} absent du serveur"
        sent = set(d.parameters["properties"]) | set(d.inject)
        assert sent <= real[d.mcp_name], f"{d.name}: arguments inconnus {sent - real[d.mcp_name]}"
        assert set(d.parameters["required"]) <= real[d.mcp_name]
    # un outil « prévu » doit vraiment manquer : sinon il faut le passer en disponible
    for d in CATALOG:
        if d.service == service and d.planned:
            assert d.name not in real, f"{d.name} est maintenant publié : retirer planned=True"


def test_wire_status_classifies_errors_the_mcp_client_flattens():
    """codex répond 401 à un jeton invalide ; le SDK ne remonte alors qu'un MCPError -32603 sans statut."""
    from rpg_gm_agents.mcp_clients.backend import classify_transport_error
    assert classify_transport_error(RuntimeError("Server returned an error response"), 401) == "upstream_unauthorized"
    assert classify_transport_error(RuntimeError("x"), 403) == "upstream_forbidden"
    assert classify_transport_error(RuntimeError("x"), 500) == "upstream_unavailable"
    assert classify_transport_error(RuntimeError("x")) == "upstream_unavailable"


# ---------- annulation pendant un appel d'outil (gm-agents 19) ----------
def test_cancel_during_call_stays_cancelled_even_if_sdk_swallows_it(monkeypatch):
    """Course reproduite de façon déterministe : l'annulation tombe pendant que le SDK livre la réponse ; sa portée
    anyio l'avale et lève un groupe d'erreurs (BrokenResourceError). Avant correction : UpstreamUnavailable."""
    import anyio
    from rpg_gm_agents.mcp_clients import backend as backend_module

    entered = asyncio.Event()

    class SwallowingClient:
        def __init__(self, *a, **k): pass

        async def __aenter__(self): return self

        async def __aexit__(self, *exc): return False

        async def call_tool(self, *a, **k):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise ExceptionGroup("unhandled errors in a TaskGroup", [anyio.BrokenResourceError()]) from None

    monkeypatch.setattr(backend_module, "Client", SwallowingClient)
    monkeypatch.setattr(backend_module, "streamable_http_client", lambda *a, **k: None)
    b = HttpMcpBackend("http://svc.test/mcp")

    async def go():
        task = asyncio.ensure_future(b.call("get_character", {}, token="T", request_id=str(uuid.uuid4())))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())


def test_codex_player_projection_flag_uses_delegation_token_and_view_argument():
    seen = []
    backends = {"codex": CallableBackend(lambda t, a, k: seen.append((k, dict(a))) or {"location": {"id": "location/x", "name": "X"}})}
    tokens = StaticTokenProvider({"rpg-codex": "T-codex-gm"})
    reg = ToolRegistry(backends, tokens, codex_player_projection=True)
    res = run(reg.call("narrator", "get_location", {"location_id": "location/x"}, PLAYER))
    assert res.ok and seen == [("T-codex-gm", {"universe_id": "universe/aria", "location_id": "location/x", "campaign_ref": "campaign/demo",
                                              "lang": "fr", "view": "player"})]
    seen.clear()
    refused = run(reg.call("narrator", "get_location", {"location_id": "location/x", "view": "gm"}, PLAYER))
    assert not refused.ok and refused.error_code == "validation_error" and not seen  # le modèle ne choisit pas la vue
    seen.clear()
    run(reg.call("narrator", "get_location", {"location_id": "location/x"}, CTX))  # vue MJ : aucun argument `view`
    assert "view" not in seen[0][1]
    closed = ToolRegistry(backends, tokens)  # drapeau absent : refus fermé, aucun appel
    seen.clear()
    with pytest.raises(UpstreamUnavailable) as e:
        run(closed.call("narrator", "get_location", {"location_id": "location/x"}, PLAYER))
    assert e.value.reason in ("player_view_unavailable", "token_unavailable") and not seen  # fermé : jamais de repli MJ


def test_player_view_codex_tools_hidden_when_the_hub_cannot_serve_them():
    """YVE-301 : sans projection du codex, le hub n'émet pas d'identité « vue joueur » ; ces outils échouaient toujours
    (`player_view_unavailable`) et deux essais de suite du narrateur faisaient échouer le tour (`tool_no_progress`)."""
    backends = {"codex": CallableBackend(lambda t, a, k: {"ok": True})}
    hub = HubTokenProvider("http://127.0.0.1:1", "gm-agents", "s" * 32, env="development")
    viewed = {d.name for d in CATALOG if d.audience_view and "narrator" in d.roles}
    assert viewed >= {"search_lore", "get_npc", "get_location"}
    names = lambda reg, view: {s.name for s in reg.specs_for("narrator", view)}
    assert not viewed & names(ToolRegistry(backends, hub), "player")
    assert viewed <= names(ToolRegistry(backends, hub), "gm")
    assert viewed <= names(ToolRegistry(backends, hub, codex_player_projection=True), "player")  # projection : servis
    static = StaticTokenProvider({"rpg-codex": "T-codex-gm", "rpg-codex:player": "T-codex-player"})
    assert viewed <= names(ToolRegistry(backends, static), "player")  # jeton joueur fourni : servis
