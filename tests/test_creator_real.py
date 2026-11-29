"""Créer un univers par chat, lots 1 et 2, contre les VRAIS hub, codex et rules (CDC §13) : création guidée de bout en
bout par un client MCP de test sur la passerelle Claude ; écriture refusée hors des univers du membre ; co-créateur
invité autorisé puis retiré ; connexion révoquée refusée.

Seul Claude est remplacé par ce client de test ; la passerelle tourne en processus avec ses vrais clients du hub
(introspection, jetons du codex par univers) et du codex (MCP HTTP). Ignoré si les services frères manquent."""
import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents import creator_guide
from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.claude_creator import HubCodexTokens
from rpg_gm_agents.claude_gateway import ClaudeGateway, HubIntrospector
from rpg_gm_agents.services import build_services
from tests.support.real_stack import EDITION, missing_reason
from tests.test_claude_creator import Rpc
from tests.test_real_services import real_env, stack  # noqa: F401 (fixture)

pytestmark = pytest.mark.skipif(missing_reason() is not None, reason=missing_reason() or "")
PUBLIC = "https://gm-agents.test"
U = "universe/brume"
CONV = "conv-real-2026-11-28"


def text(fr, en=None):
    return {"fr": fr, "en": en}


def ok(out):
    failed, body = out
    assert not failed, body
    return body


def refused(out, code="not_found"):
    failed, body = out
    assert failed and body["error"]["code"] == code, body
    return body


@pytest.fixture
def gateway(stack, tmp_path, monkeypatch):
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "gm-agents.test")
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", "sqlite:///" + str(tmp_path / "gm.sqlite"))
    services = build_services(env=real_env(stack, tmp_path / "gm.sqlite") | {"GM_AGENTS_MEDIA": "off"})
    hub = stack.hub["origin"]
    gateway = ClaudeGateway(services.registry, HubIntrospector(hub, services.tokens, ttl=0), public_url=PUBLIC,
                            authorization_server=hub, codex_tokens=HubCodexTokens(hub, services.tokens))
    with TestClient(create_app(services, claude_gateway=gateway), base_url=PUBLIC) as client:
        yield client


def entity(kind, slug, data=None):
    return {"id": f"{kind}/{slug}", "universe_id": U, "type": kind, "name": text(slug.title(), slug.title()),
            "data": data or {}}


def test_guided_creation_co_creation_and_revocation_on_the_real_stack(stack, gateway):
    stack.hub_cmd(op="member", user="eve")
    celia, cora, eve = (Rpc(gateway, stack.hub_cmd(op="claude_token", user=u)["token"]) for u in ("admin", "alice", "eve"))

    # Création guidée de bout en bout : guide, système de règles réel, écritures directes dans le vrai codex.
    assert {"creator_get_guide", "creator_create_universe", "creator_create_entity"} <= celia.tools()
    assert "Système de règles" in ok(celia.call("creator_get_guide"))["guide"]
    systems = ok(celia.call("creator_list_rule_systems"))
    assert EDITION in str(systems)
    created = ok(celia.call("creator_create_universe", universe_id=U, name=text("Îles des Brumes", "Mist Isles"),
                            edition_id=EDITION, description=text("Fantasy sombre dans un archipel, âge de la voile."),
                            conversation_id=CONV))
    assert created["owner_sub"] == stack.hub["admin"] and created["revision"] == 1
    assert ok(celia.call("creator_get_guide", universe_id=U))["progress"]["next_step"] == "histoire"
    plan = [entity("lore", "origines", {"summary": text("La brume vint de la mer.")}),
            entity("location", "archipel"), entity("location", "trouville"), entity("location", "phare"),
            entity("race", "marins", {"homeland_id": "location/archipel"}),
            entity("faction", "voleurs", {"purpose": text("Contrebande")}),
            entity("npc", "gardien", {"race_id": "race/marins"}),
            entity("scenario", "balise", {"summary": text("Rallumer la balise")}),
            entity("act", "arrivee", {"scenario_id": "scenario/balise", "position": 0}),
            entity("scene", "quai", {"act_id": "act/arrivee", "position": 0, "location_id": "location/trouville"})]
    for value in plan:
        ok(celia.call("creator_create_entity", universe_id=U, entity=value, conversation_id=CONV))
    ok(celia.call("creator_create_relation", universe_id=U, conversation_id=CONV, relation={
        "id": "relation/gardien-phare", "universe_id": U, "source_id": "npc/gardien", "target_id": "location/phare",
        "kind": "located_in"}))
    guide = ok(celia.call("creator_get_guide", universe_id=U))
    assert guide["progress"]["mode"] == "enrichment" and all(s["done"] for s in guide["progress"]["steps"])
    adaptive = celia.post("resources/read", {"uri": f"{creator_guide.GUIDE_URI}/fr/universe/brume"}).json()["result"]
    assert "[x] Scénarios" in adaptive["contents"][0]["text"]
    provenance = ok(celia.call("creator_get_provenance", universe_id=U, resource_id="npc/gardien"))["provenance"]
    assert provenance["created"]["origin"] == "ai" and provenance["created"]["conversation_id"] == CONV
    # Écriture invalide : refusée avec des détails exploitables par l'IA, rien n'est écrit.
    bad = refused(celia.call("creator_create_entity", universe_id=U, entity=entity("npc", "mousse", {"race_id": "location/phare"})),
                  "validation_error")
    assert any(d.get("path") == "data.race_id" for d in bad["error"]["details"])
    refused(celia.call("creator_get_entity", universe_id=U, entity_id="npc/mousse"))
    # Concurrence : une modification sur une révision périmée est refusée.
    current = ok(celia.call("creator_get_entity", universe_id=U, entity_id="faction/voleurs"))
    ok(celia.call("creator_update_entity", universe_id=U, entity_id="faction/voleurs",
                  patch={"expected_revision": current["revision"], "tags": ["guilde"]}))
    refused(celia.call("creator_update_entity", universe_id=U, entity_id="faction/voleurs",
                       patch={"expected_revision": current["revision"], "tags": ["vieux"]}), "conflict")

    # Écriture refusée hors des univers du membre : ni un membre quelconque, ni la future co-créatrice avant l'invitation.
    guild = entity("faction", "guilde")
    for member in (eve, cora):
        refused(member.call("creator_create_entity", universe_id=U, entity=guild))
        refused(member.call("creator_get_universe", universe_id=U))
        assert ok(member.call("creator_list_universes"))["items"] == []
    # Personne n'écrit dans l'univers d'un autre en le « recréant ».
    refused(eve.call("creator_create_universe", universe_id=U, name=text("Volé"), edition_id=EDITION), "conflict")

    # Co-créatrice invitée par la créatrice (hub) : mêmes droits d'écriture sur CET univers.
    assert stack.hub_cmd(op="co_creator_invite", owner="admin", guest="alice", universe=U) == {"universe_id": U}
    ok(cora.call("creator_create_entity", universe_id=U, entity=guild, conversation_id="conv-cora"))
    assert [(u["id"], u["role"]) for u in ok(cora.call("creator_list_universes"))["items"]] == [(U, "co_creator")]
    assert ok(celia.call("creator_get_provenance", universe_id=U, resource_id="faction/guilde"))["provenance"]["created"]["by"] \
        == stack.hub["alice"]
    refused(eve.call("creator_create_entity", universe_id=U, entity=entity("faction", "autre")))
    # Retirée : plus aucune écriture, aussitôt (rôle courant revérifié par le codex).
    assert stack.hub_cmd(op="co_creator_remove", owner="admin", guest="alice", universe=U) == {"ok": True}
    refused(cora.call("creator_create_entity", universe_id=U, entity=entity("faction", "rancune")))

    # Jeton révoqué refusé : la passerelle répond 401, le codex n'est plus atteint.
    assert stack.hub_cmd(op="revoke_claude", user="admin") == {"ok": True}
    assert celia.post("tools/list").status_code == 401
    assert celia.post("tools/call", {"name": "creator_create_entity",
                                     "arguments": {"universe_id": U, "entity": entity("faction", "tardive")}}).status_code == 401
