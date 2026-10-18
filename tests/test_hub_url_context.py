"""Règle d'URL du hub (HTTPS ; HTTP loopback en dev ; origine sans chemin) et X-Request-ID du contexte de table."""
import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest

from rpg_gm_agents.api.errors import request_id_var
from rpg_gm_agents.auth import HubMembership
from rpg_gm_agents.errors import ConfigError
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.table_bridge import TableBridge

TABLE = str(uuid.uuid4())


def reason(url, **kw):
    with pytest.raises(ConfigError) as e:
        HubMembership(url, StaticTokenProvider({}), **kw)
    return e.value.reason


def test_hub_url_rule_and_exact_reasons():
    assert reason("http://hub.example") == "hub_url_insecure"
    assert reason("http://hub:8000", development=True) == "hub_url_insecure"  # nom de service Docker : pas loopback
    assert reason("http://127.0.0.1:8000/api", development=True) == "hub_url_invalid"  # chemin : origine seule
    assert reason("https://hub.example/api") == "hub_url_invalid"
    assert reason("https://hub.example?x=1") == "hub_url_invalid"
    assert reason("https://u:p@hub.example") == "hub_url_invalid"
    for url, dev in (("https://hub.example", False), ("https://hub.example/", False), ("http://localhost:8000", True)):
        HubMembership(url, StaticTokenProvider({}), development=dev)


def test_table_context_sends_request_id():
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-request-id"))
        body = {"session": {"id": "session/" + TABLE, "state": "running"}, "participants": [], "total": 0}
        return httpx.Response(200, json=body)

    membership = SimpleNamespace(_url="http://127.0.0.1:1", _tokens=StaticTokenProvider({"rpg-hub": "HUBTOK"}),
                                 _transport=httpx.MockTransport(handler))
    bridge = object.__new__(TableBridge)
    bridge.s = SimpleNamespace(membership=membership, settings=SimpleNamespace(env="dev"))
    incoming = str(uuid.uuid4())

    async def go():
        request_id_var.set(incoming)
        await bridge.context(TABLE)
        request_id_var.set("")
        await bridge.context(TABLE)

    asyncio.run(go())
    assert seen[0] == incoming
    assert str(uuid.UUID(seen[1])) == seen[1] and seen[1] != incoming  # UUID neuf sans requête en cours
