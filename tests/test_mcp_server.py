import asyncio
import json
import os
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents.mcp.server import TOOLS, envelope, sources_of
from tests.support.env import CAMPAIGN, Env, arbiter_out, calls

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
ROOT = Path(__file__).resolve().parents[1]
SUG = {"ambiance": "Lumière vacillante.", "gm_tip": "Silence.", "image_worthy": True, "image_prompt": "A damp crypt, torchlight"}


class McpClient:
    def __init__(self, env: Env):
        self.env = env
        self.http = env.client  # même application (lifespan déjà démarré) ; l'hôte autorisé est imposé par l'en-tête Host
        self.n = 0
        self.http.post("/mcp", headers={**MCP_HEADERS, "Host": "127.0.0.1"}, json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})

    def rpc(self, method, params=None, token=None):
        self.n += 1
        headers = {**MCP_HEADERS, "Host": "127.0.0.1"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        r = self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        assert r.status_code == 200, r.text
        return r.json()

    def tool(self, name, args, token=None):
        out = self.rpc("tools/call", {"name": name, "arguments": args}, token)
        return out["result"] if "result" in out else out


@pytest.fixture
def setup(tmp_path):
    e = Env(tmp_path)
    e.sid = e.create_session(seed="mcp-seed").json()["id"]
    return e, McpClient(e)


def tok(e, who="mj", scope=("gm-agents:consult", "gm-agents:generate")):
    return e.token(who, scope=scope)


def arbiter_script(pc):
    return [calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"}),
                  ("roll_dice", {"expression": "1d20+5", "reason": "attack"}),
                  ("roll_dice", {"expression": "1d8+3", "reason": "damage"})), "done", arbiter_out(pc)]


def test_lists_exactly_the_four_tools_plus_service_info_with_agent_oriented_descriptions(setup):
    e, m = setup
    tools = {t["name"]: t for t in m.rpc("tools/list")["result"]["tools"]}
    assert set(tools) == TOOLS == {"service_info", "consult_arbiter", "consult_narrator", "suggest_scene", "generate_content"}
    for name in TOOLS - {"service_info"}:
        d = tools[name]["description"]
        assert "MJ" in d and "Résultat" in d and ("Réservé au MJ" in d) and len(d) > 150  # quand, arguments, résultat, droits
    assert "JAMAIS écrit" in tools["generate_content"]["description"] and "AUCUNE image" in tools["suggest_scene"]["description"]
    assert tools["consult_arbiter"]["inputSchema"]["properties"]["lang"]["enum"] == ["en", "fr"]
    assert "PROPOSÉS" in tools["consult_arbiter"]["description"]


def test_service_info_is_public(setup):
    e, m = setup
    r = m.tool("service_info", {})
    assert json.loads(r["content"][0]["text"]) == {"service": "rpg-gm-agents", "version": "0.1.0"} and not r.get("isError")


def test_consult_arbiter_over_mcp_equals_rest_and_carries_attribution(setup):
    e, m = setup
    e.provider.push(*arbiter_script(e.pc), *arbiter_script(e.pc))
    args = {"session_id": e.sid, "actor_ref": f"characters:character/{e.pc}", "text": "Et si Elarion tirait ?", "lang": "fr"}
    r = m.tool("consult_arbiter", args, tok(e))
    assert not r.get("isError")
    body = r["structuredContent"]
    assert body["applied"] is False and [x["event"] for x in body["events"]] == ["roll", "roll", "rule.cited", "effect.proposed"]
    assert body["sources"] and body["sources"][0]["license"] == "CC-BY-4.0" and "SRD" in body["sources"][0]["attribution"]
    assert body["sources"][0]["ref"] == "rules:equipment/longsword" and "modifications" in body["sources"][0]
    assert json.loads(r["content"][0]["text"])["sources"] == body["sources"]  # texte et contenu structuré cohérents
    # même voie que REST : mêmes garanties (aucun effet), mêmes jets pour une consultation équivalente sur une session identique
    rest = e.client.post("/api/v1/consult/arbiter", json=args, headers=e.h("mj", scope=("gm-agents:consult",))).json()
    assert [x["event"] for x in rest["events"]] == [x["event"] for x in body["events"]]
    assert e.world.characters.ops == [] and e.world.characters.sheets[e.pc]["state"]["hp_current"] == 20
    assert "seed" not in json.dumps(body) and "mcp-seed" not in json.dumps(body)


def test_consult_narrator_and_suggest_scene_over_mcp(setup):
    e, m = setup
    e.provider.push("Un autel couvert de runes.", SUG)
    n = m.tool("consult_narrator", {"session_id": e.sid, "text": "Décris l'autel", "scene_context": "Crypte", "lang": "fr"}, tok(e))
    assert n["structuredContent"]["visibility"] == "gm" and n["structuredContent"]["applied"] is False and "autel" in n["structuredContent"]["text"]
    s = m.tool("suggest_scene", {"session_id": e.sid, "text": "La crypte"}, tok(e))
    sug = s["structuredContent"]["suggestion"]
    assert sug["image_prompt"].startswith("A damp crypt") and e.world.media.calls == []  # aucune image, aucun appel media


def test_errors_are_business_results_with_common_codes_and_no_leak(setup):
    e, m = setup
    args = {"session_id": e.sid, "actor_ref": f"characters:character/{e.pc}", "text": "x"}
    r = m.tool("consult_arbiter", args)  # pas de jeton
    assert r["isError"] and r["structuredContent"]["error"]["code"] == "unauthorized" and r["structuredContent"]["request_id"]
    r = m.tool("consult_arbiter", args, tok(e, "ana"))  # joueur
    assert r["isError"] and r["structuredContent"]["error"]["code"] == "forbidden"
    r = m.tool("consult_arbiter", args, tok(e, scope=("gm-agents:turn",)))  # mauvais scope
    assert r["structuredContent"]["error"]["code"] == "forbidden"
    r = m.tool("consult_arbiter", {**args, "session_id": str(uuid.uuid4())}, tok(e))
    assert r["structuredContent"]["error"]["code"] == "not_found"
    for bad in ({"actor_ref": "nope"}, {"lang": "SENTINEL-SECRET-123"}, {"text": "SENTINEL-LONG-" + "x" * 2001}):  # validation du SDK
        r = m.tool("consult_arbiter", {**args, **bad}, tok(e))
        assert r["isError"] and r["structuredContent"]["error"]["code"] == "validation_error" and r["structuredContent"]["request_id"]
        assert "SENTINEL" not in json.dumps(r) and "input_value" not in json.dumps(r)  # aucun écho des entrées
    e.membership.table[("user/mj", CAMPAIGN)] = None  # MJ exclu : l'appartenance courante est revérifiée par la voie REST
    r = m.tool("consult_arbiter", args, tok(e))
    assert r["structuredContent"]["error"]["code"] == "not_found"
    e.membership.table[("user/mj", CAMPAIGN)] = "gm"
    e.membership.down = True
    assert m.tool("consult_arbiter", args, tok(e))["structuredContent"]["error"]["code"] == "service_unavailable"
    unknown = m.rpc("tools/call", {"name": "apply_damage-SENTINEL", "arguments": {}}, tok(e))
    res = unknown["result"]
    assert res["isError"] and res["structuredContent"]["error"]["code"] == "not_found" and "SENTINEL" not in json.dumps(unknown)  # aucun outil d'écriture
    assert e.provider.requests == []


def test_generate_content_returns_a_private_draft_and_never_writes_to_the_codex(setup):
    from tests.test_architect import world_draft
    e, m = setup
    e.provider.push(world_draft())
    r = m.tool("generate_content", {"campaign_ref": CAMPAIGN, "universe_ref": "universe/aria", "edition_id": "dnd5e-srd-5.2.1",
                                    "instruction": "Une côte brumeuse", "lang": "fr", "size": "medium", "wait_seconds": 10}, tok(e))
    body = r["structuredContent"]
    assert not r.get("isError") and body["status"] == "ready" and body["draft"]["lore"] and body["draft_hash"]
    assert e.world.codex.calls == []  # le brouillon n'est jamais écrit dans le codex par le MCP
    # sans attente : job_id et statut seulement, relisible ensuite
    e.provider.push(world_draft())
    quick = m.tool("generate_content", {"campaign_ref": CAMPAIGN, "universe_ref": "universe/aria", "edition_id": "dnd5e-srd-5.2.1",
                                        "instruction": "Un donjon"}, tok(e))["structuredContent"]
    assert quick["status"] == "running" and "draft" not in quick and quick["job_id"]
    e.drain()
    # joueur : refusé ; bornes d'arguments
    bad = {"campaign_ref": CAMPAIGN, "universe_ref": "universe/aria", "edition_id": "e1", "instruction": "Un donjon"}
    assert m.tool("generate_content", bad, tok(e, "ana"))["structuredContent"]["error"]["code"] == "forbidden"
    for extra in ({"wait_seconds": 31}, {"instruction": "x"}, {"size": "huge"}, {"lang": "de"}):
        r = m.tool("generate_content", {**bad, **extra}, tok(e))
        assert r["isError"] and r["structuredContent"]["error"]["code"] == "validation_error", extra


def test_sources_and_envelope_helpers():
    assert sources_of([{"event": "roll", "data": {}}]) == []
    assert envelope("forbidden", "rid")["error"]["details"] == [] and envelope("x", "r")["request_id"] == "r"


# ---------- stdio ----------
def stdio_env(tmp_path, token=None, mode=0o600):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GM_AGENTS", "LLM_", "RPG_"))}
    env.update(LLM_PROVIDER="fake", GM_AGENTS_DATABASE_URL="sqlite://", PYTHONPATH=str(ROOT))
    if token is not None:
        f = tmp_path / "token"
        f.write_text(token)
        f.chmod(mode)
        env["RPG_TOKEN_FILE"] = str(f)
    return env


async def stdio_call(env, tool, args):
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters, stdio_client
    params = StdioServerParameters(command=sys.executable, args=["-m", "rpg_gm_agents.cli", "mcp"], env=env, cwd=str(ROOT))
    async with Client(stdio_client(params)) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        res = await client.call_tool(tool, args)
        return tools, res


def test_stdio_transport_lists_tools_and_refuses_without_a_private_token(tmp_path):
    tools, res = asyncio.run(stdio_call(stdio_env(tmp_path), "consult_arbiter",
                                        {"session_id": "s", "actor_ref": "characters:character/" + str(uuid.uuid4()), "text": "x"}))
    assert tools == TOOLS and res.is_error and res.structured_content["error"]["code"] == "unauthorized"
    _, info = asyncio.run(stdio_call(stdio_env(tmp_path), "service_info", {}))
    assert json.loads(info.content[0].text)["service"] == "rpg-gm-agents"
    # fichier de jeton lisible par d'autres : refusé comme absent (jamais lu)
    _, res = asyncio.run(stdio_call(stdio_env(tmp_path, token="x.y.z", mode=0o644), "suggest_scene", {"session_id": "s", "text": "x"}))
    assert res.is_error and res.structured_content["error"]["code"] == "unauthorized"


def test_stdio_token_is_verified_by_the_same_rest_path(tmp_path):
    from tests.support.identity import TestIssuer
    issuer = TestIssuer()
    env = stdio_env(tmp_path, token=issuer.mint(campaigns={CAMPAIGN: "gm"}, scope=("gm-agents:consult",)))
    env.update(GM_AGENTS_JWKS_FILE=issuer.write_jwks(tmp_path / "jwks.json"), GM_AGENTS_ISSUER="urn:rpg:dev:local")
    _, res = asyncio.run(stdio_call(env, "suggest_scene", {"session_id": str(uuid.uuid4()), "text": "x"}))
    assert res.is_error and res.structured_content["error"]["code"] in ("not_found", "service_unavailable")  # jeton accepté : session inconnue / hub absent
    env["RPG_TOKEN_FILE"] = str(tmp_path / "missing")
    _, res = asyncio.run(stdio_call(env, "suggest_scene", {"session_id": "s", "text": "x"}))
    assert res.structured_content["error"]["code"] == "unauthorized"


def test_generate_content_keeps_the_job_id_when_polling_fails_transiently(setup):
    from tests.test_architect import world_draft
    e, m = setup
    e.provider.push(world_draft())
    args = {"campaign_ref": CAMPAIGN, "universe_ref": "universe/aria", "edition_id": "dnd5e-srd-5.2.1", "instruction": "Une côte brumeuse",
            "wait_seconds": 5}
    original = e.membership.role
    state = {"n": 0}

    async def flaky(sub, campaign):  # la création passe (appartenance vérifiée), le polling suivant échoue
        state["n"] += 1
        if state["n"] > 1:
            from rpg_gm_agents.errors import UpstreamUnavailable
            raise UpstreamUnavailable(reason="hub_unavailable")
        return await original(sub, campaign)

    e.membership.role = flaky
    r = m.tool("generate_content", args, tok(e))
    assert not r.get("isError") and r["structuredContent"]["job_id"] and r["structuredContent"]["status"] in ("running", "ready")
    e.drain()


def test_concurrent_calls_with_different_tokens_never_cross(setup):
    import concurrent.futures
    e, m = setup
    e.provider.push(*[SUG] * 30)
    args = {"session_id": e.sid, "text": "La crypte"}

    def call(i):
        who = "mj" if i % 2 == 0 else "ana"
        r = m.tool("suggest_scene", args, tok(e, who))
        return who, r.get("isError"), (r.get("structuredContent") or {}).get("error", {}).get("code")

    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        out = list(pool.map(call, range(20)))
    assert all((who == "mj" and not err) or (who == "ana" and err and code == "forbidden") for who, err, code in out)
