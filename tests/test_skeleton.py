from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def test_healthz():
    with TestClient(create_app()) as client:
        body = client.get("/healthz").json()  # corps enrichi détaillé dans tests/test_sante.py (page santé, lot 1)
        assert body["status"] == "ok" and body["service"] == "rpg-gm-agents"
        assert body["dependencies"]["database"]["status"] == "ok" and "metrics" not in body


def test_openapi():
    with TestClient(create_app()) as client:
        assert client.get("/api/openapi.json").json()["info"]["title"] == "rpg-gm-agents"


def test_mcp_lists_tools():
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "test", "version": "0"}}}
        assert client.post("/mcp", json=init, headers=MCP_HEADERS).status_code == 200
        r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=MCP_HEADERS)
        assert "service_info" in [t["name"] for t in r.json()["result"]["tools"]]
