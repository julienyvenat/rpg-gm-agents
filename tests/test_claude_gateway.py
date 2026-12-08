"""Passerelle « Claude comme MJ » (lot 2) : authentification par le hub, périmètre par campagne, trois profils, vue joueur
stricte, aucun outil d'administration (CDC Claude comme MJ IA §13 « par rôle »)."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.claude_gateway import (BY_NAME, ClaudeGateway, HubIntrospector, StaticIntrospector,
                                          parse_introspection)
from rpg_gm_agents.errors import UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from tests.support.env import Env

PUBLIC = "https://gm-agents.test"
HUB = "https://hub.test"
MINE, OTHER, PLAYED = "campaign/phare", "campaign/autre", "campaign/joueur"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "Host": "gm-agents.test"}
SECRET_NPC = {"id": "npc/gardien", "name": "Le gardien", "body": "Un vieil homme.", "gm_notes": "Il est le meurtrier.",
              "secrets": ["La lanterne est maudite."]}


def grant(profile, characters=(), universe="codex:universe/aria"):
    return {"profile": profile, "names": {"fr": "Le Phare des Brumes"}, "universe_ref": universe,
            "edition_id": "dnd5e-srd-5.2.1", "characters": list(characters)}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "gm-agents.test")  # l'hôte public, déclaré par l'opérateur
    env = Env(tmp_path)
    seen = []

    def codex(tool, args, token):
        seen.append((tool, dict(args), token))
        if tool == "get_npc":
            return dict(SECRET_NPC) if token == "T" else {"id": "npc/gardien", "name": "Le gardien", "body": "Un vieil homme.",
                                                          "gm_notes": "fuite simulée du codex"}
        return {"items": [{"id": "location/phare", "name": "Le phare", "visibility": "players"},
                          {"id": "scene/crime", "name": "Le crime", "visibility": "gm"}], "total": 2}

    env.services.registry._backends["codex"] = CallableBackend(codex)
    pc = f"characters:character/{env.pc}"
    table = {
        "rpgca_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG": {"active": True, "sub": "user/gina", "username": "gina", "grant_id": "claude-grant/1", "exp": 4102444800,
                     "campaigns": {MINE: grant("gm", [pc]), PLAYED: grant("player", [f"characters:character/{env.pc2}"])}},
        "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP": {"active": True, "sub": "user/ana", "username": "ana", "grant_id": "claude-grant/2", "exp": 4102444800,
                         "campaigns": {MINE: grant("player", [pc])}},
        "rpgcp_NNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNN": {"active": True, "sub": "user/zoe", "username": "zoe", "grant_id": "claude-grant/3",
                          "exp": 4102444800, "campaigns": {}},
        "rpgca_RRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRR": {"active": False},
    }
    introspector = StaticIntrospector(table)
    gateway = ClaudeGateway(env.services.registry, introspector, public_url=PUBLIC, authorization_server=HUB)
    app = create_app(env.services, claude_gateway=gateway)
    client = TestClient(app, base_url=PUBLIC)
    client.__enter__()
    yield env, client, seen, introspector
    client.__exit__(None, None, None)


class Rpc:
    def __init__(self, client, token):
        self.client, self.token, self.n = client, token, 0

    def post(self, method, params=None):
        self.n += 1
        headers = dict(HEADERS, Authorization=f"Bearer {self.token}") if self.token else dict(HEADERS)
        return self.client.post("/claude/mcp", headers=headers,
                                json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})

    def tools(self):
        response = self.post("tools/list")
        assert response.status_code == 200, response.text
        return {t["name"] for t in response.json()["result"]["tools"]}

    def call(self, name, **arguments):
        response = self.post("tools/call", {"name": name, "arguments": arguments})
        assert response.status_code == 200, response.text
        out = response.json()["result"]
        return out["isError"], out["structuredContent"]


def test_unauthenticated_calls_point_to_the_hub_authorization_server(setup):
    _, client, _, _ = setup
    for token in (None, "rpgca_RRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRR", "unknown", "x"*200):
        response = Rpc(client, token).post("tools/list")
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == (
            f'Bearer resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/claude/mcp", scope="claude-gm"')
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/claude/mcp"):
        meta = client.get(path).json()
        assert meta["resource"] == PUBLIC + "/claude/mcp" and meta["authorization_servers"] == [HUB]


def test_profiles_list_only_the_tools_of_the_member_roles(setup):
    _, client, _, _ = setup
    gm, player, nobody = (Rpc(client, t).tools() for t in ("rpgca_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG", "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP", "rpgcp_NNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNN"))
    assert nobody == {"list_my_campaigns"}
    assert player == {"list_my_campaigns"} | {n for n, t in BY_NAME.items() if t.profile == "player"}
    assert gm == {"list_my_campaigns"} | set(BY_NAME)  # MJ ici, joueur ailleurs
    forbidden = ("admin", "account", "translation", "validate", "roll", "dice", "delete", "create", "update", "grant")
    # gm_request_roll (lot 3) demande le jet à la table, qui le tire ou le fait lancer au joueur (CM-7, test_claude_play).
    assert not [name for name in gm - {"gm_request_roll"} if any(word in name for word in forbidden)]
    _, body = Rpc(client, "rpgca_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG").call("list_my_campaigns")
    campaigns = {c["campaign_ref"]: c for c in body["campaigns"]}
    assert set(campaigns) == {MINE, PLAYED}
    assert campaigns[MINE]["profiles"] == ["gm", "gm_assistant"] and campaigns[PLAYED]["profiles"] == ["player"]
    assert "characters" not in campaigns[PLAYED]


def test_a_token_never_reaches_another_campaign_or_a_stronger_profile(setup):
    env, client, seen, _ = setup
    gm, player = Rpc(client, "rpgca_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG"), Rpc(client, "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP")
    for rpc, name, campaign in ((gm, "gm_search_lore", OTHER), (gm, "gm_search_lore", PLAYED),
                                (player, "gm_get_npc", MINE), (player, "gm_search_rules", MINE),
                                (player, "player_search_lore", OTHER)):
        failed, body = rpc.call(name, campaign_ref=campaign, q="phare", npc_id="npc/gardien", query="attaque")
        assert failed and body["error"]["code"] in ("not_found", "validation_error"), (name, campaign)
    assert seen == []  # aucun appel amont n'est parti
    # Une fiche hors de la campagne n'est jamais lue.
    failed, body = gm.call("gm_get_character", campaign_ref=MINE, character_ref=f"characters:character/{env.pc2}")
    assert failed and body["error"]["code"] == "forbidden"
    failed, body = gm.call("gm_get_character", campaign_ref=MINE, character_ref=f"characters:character/{env.pc}")
    assert not failed and body["name"] == "Elarion"
    # Outil inconnu ou d'administration : même refus, sans écho.
    failed, body = gm.call("register_service_client", campaign_ref=MINE)
    assert failed and body == {"error": {"code": "not_found"}, "request_id": body["request_id"]}


def test_gm_view_sees_secrets_of_its_campaign_and_player_view_never_does(setup):
    env, client, seen, _ = setup
    failed, body = Rpc(client, "rpgca_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG").call("gm_get_npc", campaign_ref=MINE, npc_id="npc/gardien")
    assert not failed and body["gm_notes"] == "Il est le meurtrier."
    tool, args, token = seen[-1]
    assert (tool, token) == ("get_npc", "T") and args["universe_id"] == "universe/aria" and args["campaign_ref"] == MINE
    failed, body = Rpc(client, "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP").call("player_get_npc", campaign_ref=MINE, npc_id="npc/gardien")
    assert not failed and body == {"id": "npc/gardien", "name": "Le gardien", "body": "Un vieil homme."}
    assert seen[-1][2] == "TP"  # jeton de la vue joueur, jamais la délégation MJ
    failed, body = Rpc(client, "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP").call("player_search_lore", campaign_ref=MINE, q="phare")
    assert [i["id"] for i in body["items"]] == ["location/phare"]  # la scène réservée au MJ est retirée
    assert "player_get_scene" not in BY_NAME
    # Le MJ qui joue ailleurs n'a que la vue joueur dans cette autre campagne.
    failed, body = Rpc(client, "rpgca_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG").call("player_get_npc", campaign_ref=PLAYED, npc_id="npc/gardien")
    assert not failed and "gm_notes" not in body


def test_player_help_reads_only_its_own_sheet(setup):
    env, client, _, _ = setup
    player = Rpc(client, "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP")
    failed, body = player.call("player_my_character", campaign_ref=MINE)
    assert not failed and body["name"] == "Elarion"
    failed, body = player.call("player_my_character", campaign_ref=MINE, ident=env.pc2)
    assert failed and body["error"]["code"] == "validation_error"
    failed, body = player.call("player_search_rules", campaign_ref=MINE, query="attaque")
    assert not failed


def test_revocation_takes_effect_on_the_next_call(setup):
    _, client, _, introspector = setup
    rpc = Rpc(client, "rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP")
    assert rpc.post("tools/list").status_code == 200
    introspector.table["rpgca_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP"] = {"active": False}
    assert rpc.post("tools/list").status_code == 401


def test_introspection_contract_cache_and_failures():
    calls = []

    def hub(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer service-jwt"
        token = json.loads(request.content)["token"]
        if token == "down":
            return httpx.Response(503)
        if token == "huge":
            return httpx.Response(200, content=b"x" * 70000)
        if token == "odd":
            return httpx.Response(200, json={"active": True, "sub": "user/x", "campaigns": {"campaign/a": {"profile": "admin"}}})
        return httpx.Response(200, json={"active": True, "sub": "user/gina", "username": "gina", "grant_id": "g", "exp": 4102444800,
                                         "campaigns": {MINE: grant("gm")}})

    clock = [0.0]
    tokens = StaticTokenProvider({"rpg-hub": "service-jwt"})
    introspector = HubIntrospector(HUB, tokens, ttl=10, transport=httpx.MockTransport(hub), clock=lambda: clock[0])
    run = lambda token: __import__("asyncio").run(introspector.principal(token))
    assert run("good").campaigns[MINE].profile == "gm"
    assert run("good").sub == "user/gina" and len(calls) == 1  # servi par le cache
    clock[0] = 11
    run("good")
    assert len(calls) == 2 and str(calls[-1].url) == HUB + "/api/v1/claude/introspect"
    assert run("odd") is None  # forme inattendue : refus, jamais un accès partiel
    for token in ("down", "huge"):
        with pytest.raises(UpstreamUnavailable):
            run(token)
    assert parse_introspection({"active": False}) is None


def test_claude_gm_reads_the_table_limits_without_names_and_players_never_do(setup):
    """Garde-fous GF-3/GF-4 : le Claude MJ reçoit les thèmes limites de la table, sans nom ni texte libre ; un joueur n'y a
    jamais accès."""
    import uuid
    env, client, _, introspector = setup
    ref = "campaign/" + str(uuid.uuid4())
    limits = {"lines": [{"id": "torture", "label": "Torture"}], "veils": [], "free_lines": ["Les noyades"], "free_veils": []}
    hub = CallableBackend(lambda tool, args, token: limits if tool == "get_table_limits" and args["ident"] == ref[9:] else {})
    env.services.registry._backends["hub"] = hub
    env.services.registry._tokens._tokens["rpg-hub"] = "T-hub"
    gm_token, player_token = "rpgca_" + "L" * 43, "rpgca_" + "M" * 43
    introspector.table[gm_token] = {"active": True, "sub": "user/gina", "username": "gina", "grant_id": "claude-grant/9",
                                    "exp": 4102444800, "campaigns": {ref: grant("gm")}}
    introspector.table[player_token] = {"active": True, "sub": "user/ana", "username": "ana", "grant_id": "claude-grant/8",
                                        "exp": 4102444800, "campaigns": {ref: grant("player")}}
    failed, body = Rpc(client, gm_token).call("gm_table_limits", campaign_ref=ref)
    # Thèmes seulement : le membre qui fait tourner Claude lit les résultats, jamais une limite écrite par un joueur.
    assert not failed and body["lines"] == limits["lines"] and "free_lines" not in body and "noyades" not in str(body)
    assert hub.calls[-1]["arguments"] == {"ident": ref[9:], "lang": "fr"} and hub.calls[-1]["token"] == "T-hub"
    assert "gm_table_limits" not in Rpc(client, player_token).tools()
    failed, body = Rpc(client, player_token).call("gm_table_limits", campaign_ref=ref)
    assert failed and "noyades" not in str(body) and len(hub.calls) == 1
