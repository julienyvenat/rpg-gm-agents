"""Créer un univers par chat, lots 1 et 2, contre les VRAIS hub, codex et rules (CDC §13) : création guidée de bout en
bout par un client MCP de test sur la passerelle Claude ; écriture refusée hors des univers du membre ; co-créateur
invité autorisé puis retiré ; connexion révoquée refusée.

Seul Claude est remplacé par ce client de test ; la passerelle tourne en processus avec ses vrais clients du hub
(introspection, jetons du codex par univers) et du codex (MCP HTTP). Ignoré si les services frères manquent."""
import json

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
    assert guide["progress"]["mode"] == "enrichment" and all(s["done"] for s in guide["progress"]["steps"] if s["id"] != "carte")  # carte : facultative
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


def png(width=4, height=4):
    """PNG minimal valide (aplat gris), sans dépendance d'image."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_rules_system_and_map_tools_on_the_real_stack(stack, gateway):
    """CDC lots 6 et 8 : texte seul puis rattachement d'un système, carte importée, lue, placée, supprimée ; tout est
    refusé sur l'univers d'un autre membre."""
    import base64
    MU = "universe/cartes"  # la pile est partagée avec le test précédent : univers distinct
    stack.hub_cmd(op="member", user="eve")
    celia, eve = (Rpc(gateway, stack.hub_cmd(op="claude_token", user=u)["token"]) for u in ("admin", "eve"))
    names = celia.tools()
    assert {"creator_list_rule_editions", "creator_attach_rules_system", "creator_generate_map", "creator_import_map",
            "creator_get_map", "creator_delete_map"} <= names

    editions = ok(celia.call("creator_list_rule_editions"))
    assert EDITION in str(editions) and "text_only" in str(editions)
    created = ok(celia.call("creator_create_universe", universe_id=MU, name=text("Îles des Brumes", "Mist Isles"),
                            edition_id="text-only", rules_system="Starfinder", conversation_id=CONV))
    attached = ok(celia.call("creator_attach_rules_system", universe_id=MU, edition_id=EDITION,
                             expected_revision=created["revision"], conversation_id=CONV))
    assert "to_link" in attached
    assert ok(celia.call("creator_get_universe", universe_id=MU))["edition_id"] == EDITION
    ok(celia.call("creator_create_entity", universe_id=MU, entity={**entity("location", "phare"), "universe_id": MU}, conversation_id=CONV))

    image = base64.b64encode(png()).decode()
    made = ok(celia.call("creator_import_map", universe_id=MU, conversation_id=CONV, map={
        "id": "map/archipel", "name": text("Archipel", "Archipelago"), "image_base64": image, "filename": "archipel.png",
        "places": [{"location_id": "location/phare", "x": 0.25, "y": 0.5}]}))
    assert made["id"] == "map/archipel"
    listing = ok(celia.call("creator_list_maps", universe_id=MU))
    assert [m["id"] for m in listing["items"]] == ["map/archipel"]
    current = ok(celia.call("creator_get_map", universe_id=MU, map_id="map/archipel"))
    assert current["places"][0]["location_id"] == "location/phare"
    moved = ok(celia.call("creator_place_locations", universe_id=MU, map_id="map/archipel", conversation_id=CONV,
                          update={"expected_revision": current["revision"], "places": [{"location_id": "location/phare",
                                                                                         "x": 0.75, "y": 0.5}]}))
    renamed = ok(celia.call("creator_update_map", universe_id=MU, map_id="map/archipel", conversation_id=CONV,
                            patch={"expected_revision": moved["revision"], "world": True}))
    assert renamed["world"] is True
    assert ok(celia.call("creator_get_guide", universe_id=MU))["progress"]["steps"][3:5]  # avancement avec les cartes

    # Univers d'un autre membre : tout est refusé, rien n'est lu ni écrit.
    for tool, arguments in (("creator_list_maps", {}), ("creator_get_map", {"map_id": "map/archipel"}),
                            ("creator_delete_map", {"map_id": "map/archipel", "expected_revision": renamed["revision"]}),
                            ("creator_update_map", {"map_id": "map/archipel", "patch": {"expected_revision": 1, "world": False}}),
                            ("creator_attach_rules_system", {"edition_id": EDITION, "expected_revision": 1}),
                            ("creator_import_map", {"map": {"id": "map/vol", "name": text("Vol"), "image_base64": image}})):
        failed, body = eve.call(tool, universe_id=MU, **arguments)
        assert failed and body["error"]["code"] in ("not_found", "forbidden"), (tool, body)

    refused(celia.call("creator_delete_map", universe_id=MU, map_id="map/archipel", expected_revision=1), "conflict")
    ok(celia.call("creator_delete_map", universe_id=MU, map_id="map/archipel", expected_revision=renamed["revision"],
                  conversation_id=CONV))
    refused(celia.call("creator_get_map", universe_id=MU, map_id="map/archipel"))
    assert ok(celia.call("creator_list_maps", universe_id=MU))["items"] == []


def test_a_3d_map_package_is_sent_by_the_command_of_creator_import_map_3d_on_the_real_stack(stack, gateway, tmp_path):
    """CDC « Décors et cartes de combat en 3D », lot 1, critère 2 (YVE-557) : le paquet de référence du lot 0, envoyé au
    vrai codex par la commande curl que rend la passerelle, sans passer par elle ; résultat relu par la passerelle."""
    import shutil
    import subprocess
    import zipfile
    from tests.support.real_stack import ROOT
    package = ROOT / "rpg-codex" / "tests" / "fixtures" / "carte3d-salle.zip"
    if not package.is_file() or shutil.which("curl") is None:
        pytest.skip("paquet de référence du codex (lot 1) ou curl absent")
    TU = "universe/salles"  # la pile est partagée avec les tests précédents : univers distinct
    stack.hub_cmd(op="member", user="eve")
    celia, eve = (Rpc(gateway, stack.hub_cmd(op="claude_token", user=u)["token"]) for u in ("admin", "eve"))
    ok(celia.call("creator_create_universe", universe_id=TU, name=text("Salles"), edition_id=EDITION, conversation_id=CONV))

    def send(upload, path):
        command = upload["command"].replace("'@<slug>.zip'", "'@" + path.name + "'")
        return subprocess.run(["sh", "-c", command], cwd=path.parent, capture_output=True, text=True, timeout=60)

    upload = ok(celia.call("creator_import_map_3d", universe_id=TU, options={"visibility": "players"}, conversation_id=CONV))
    assert upload["upload_url"].startswith(stack.urls["codex"] + "/api/v1/map-uploads/")
    assert ok(celia.call("creator_get_map_3d_import", universe_id=TU, upload_id=upload["upload_id"]))["state"] == "waiting"
    shutil.copy(package, tmp_path / "salle.zip")
    sent = send(upload, tmp_path / "salle.zip")
    assert sent.returncode == 0, sent.stdout + sent.stderr
    assert json.loads(sent.stdout)["id"] == "map/salle"
    done = ok(celia.call("creator_get_map_3d_import", universe_id=TU, upload_id=upload["upload_id"]))
    assert done["state"] == "done" and done["map"]["way"] == "3d" and done["map"]["visibility"] == "players"
    assert ok(celia.call("creator_get_map", universe_id=TU, map_id="map/salle"))["revision"] == done["map"]["revision"]
    provenance = ok(celia.call("creator_get_provenance", universe_id=TU, resource_id="map/salle"))["provenance"]
    assert provenance["created"]["origin"] == "ai" and provenance["created"]["conversation_id"] == CONV
    # Adresse servie : un second envoi est refusé.
    assert send(upload, tmp_path / "salle.zip").returncode != 0

    # Paquet incomplet : refusé avec chaque manque, relu par la passerelle ; la carte d'avant reste.
    with zipfile.ZipFile(package) as source, zipfile.ZipFile(tmp_path / "incomplet.zip", "w") as broken:
        for item in source.infolist():
            if not item.filename.endswith("scene.blend"):
                broken.writestr(item, source.read(item))
    again = ok(celia.call("creator_import_map_3d", universe_id=TU, options={"expected_revision": done["map"]["revision"]}))
    assert send(again, tmp_path / "incomplet.zip").returncode != 0
    refusal = ok(celia.call("creator_get_map_3d_import", universe_id=TU, upload_id=again["upload_id"]))
    assert refusal["state"] == "refused" and refusal["error"]["code"] == "map_package_invalid"
    assert any(d["path"].endswith("scene.blend") for d in refusal["error"]["details"]), refusal
    assert ok(celia.call("creator_get_map", universe_id=TU, map_id="map/salle"))["version"] == 1

    # Un autre membre : ni adresse, ni lecture du résultat.
    refused(eve.call("creator_import_map_3d", universe_id=TU))
    refused(eve.call("creator_get_map_3d_import", universe_id=TU, upload_id=upload["upload_id"]))


def test_a_universe_with_two_rules_systems_and_the_refusals_on_the_real_stack(stack, gateway):
    """UC-22 (v1.1) : les deux systèmes sont gardés par le vrai codex ; les refus du codex reviennent lisibles au chat."""
    celia = Rpc(gateway, stack.hub_cmd(op="claude_token", user="admin")["token"])
    ids = [e["id"] for e in ok(celia.call("creator_list_rule_editions"))["items"] if not e.get("text_only")]
    assert len(ids) >= 2, ids
    a, b = ids[:2]
    two = "universe/deux-systemes"
    ok(celia.call("creator_create_universe", universe_id=two, name=text("Deux"), edition_id=a, editions=[a, b],
                  conversation_id=CONV))
    got = ok(celia.call("creator_get_universe", universe_id=two))
    assert got["edition_id"] == a and set(got["editions"]) == {a, b}
    # Une campagne du hub choisit la seconde édition (SR-7) ; une édition hors de l'univers est refusée.
    import httpx
    def campaign(universe, edition_id):
        return httpx.post(stack.hub["origin"] + "/api/v1/campaigns", timeout=15, trust_env=False,
                          headers={"Authorization": "Bearer " + stack.user_token("admin", "hub")},
                          json={"names": {"fr": "Deux", "en": None}, "universe_ref": "codex:" + universe,
                                "edition_id": edition_id})
    created = campaign(two, b)
    assert created.status_code == 201 and created.json()["edition_id"] == b, created.text
    one = "universe/un-systeme"
    ok(celia.call("creator_create_universe", universe_id=one, name=text("Un"), edition_id=a, conversation_id=CONV))
    assert ok(celia.call("creator_get_universe", universe_id=one))["editions"] == [a]
    outside = campaign(one, b)  # édition de la plateforme, absente de l'univers à un seul système
    assert outside.status_code == 422 and outside.json()["error"]["details"] == [{"code": "invalid_reference"}], outside.text
    txt = "universe/texte-seul"
    ok(celia.call("creator_create_universe", universe_id=txt, name=text("Texte"), edition_id="text-only",
                  rules_system="Starfinder", conversation_id=CONV))
    assert ok(celia.call("creator_get_universe", universe_id=txt))["editions"] == ["text-only"]
    for slug, edition_id, editions in (("sans-principal", a, [b]), ("melange", "text-only", ["text-only", a]),
                                       ("inconnue", a, [a, "edition-inconnue"])):
        failed, body = celia.call("creator_create_universe", universe_id="universe/" + slug, name=text(slug),
                                  edition_id=edition_id, editions=editions, conversation_id=CONV)
        assert failed and body["error"]["code"] == "validation_error" and body["error"]["details"], body
