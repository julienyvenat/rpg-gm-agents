"""Profil « créateur d'univers » de la passerelle Claude (CDC « Créer un univers par chat », lots 1 et 2).

Par rôle (CDC §13) : écriture refusée hors des univers du membre ; co-créateur invité autorisé ; jeton révoqué refusé ;
création guidée de bout en bout avec un client MCP de test (guide, avancement calculé sans IA, écritures directes)."""
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

import hashlib
from pathlib import Path

from rpg_gm_agents import creator_guide, guide_cartes3d, kit_carte3d
from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.claude_creator import CREATOR_TOOLS, HubCodexTokens, StaticCodexTokens
from rpg_gm_agents.claude_gateway import ClaudeGateway, StaticIntrospector
from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from tests.support.env import Env
from tests.test_claude_gateway import HEADERS, HUB, PUBLIC, Rpc

CELIA, CORA, EVE, REVOKED, CLOSED = ("rpgca_" + c * 43 for c in "CKEXZ")
SUBS = {CELIA: "user/celia", CORA: "user/cora", EVE: "user/eve"}
CONV = "conv-2026-11-28"
SECRET = "s3cr3t-0ne-time_" + "a" * 27
SEND_URL = "https://codex.test/api/v1/map-uploads/" + SECRET


def principal(sub, creator=True):
    return {"active": True, "sub": sub, "username": sub.removeprefix("user/"), "grant_id": "claude-grant/" + sub[5:],
            "exp": 4102444800, "campaigns": {}, "creator": creator}


class FakeCodex:
    """Le codex vu par la passerelle : jeton `codex|<sub>|<univers ou *>` ; écriture au créateur et aux co-créateurs,
    seulement dans l'univers du jeton ; erreurs de validation avec `details`."""

    def __init__(self):
        self.universes = {}
        self.calls = []

    def error(self, code, details=()):
        return ToolResult(False, {"error": {"code": code, "message": code, "details": list(details)}}, code)

    def __call__(self, tool, args, token):
        self.calls.append((tool, dict(args), token))
        kind, sub, scope = token.split("|")
        assert kind == "codex"
        if tool == "list_rule_editions":
            return {"items": [{"id": "dnd5e-srd-5.2.1", "text_only": False}, {"id": "text-only", "text_only": True}]}
        if tool == "get_authoring_schema":
            return {"entity_types": {t: t for t in ("lore", "location", "race", "faction", "npc", "scenario", "act", "scene")}}
        if tool == "list_my_universes":
            return {"items": [{"id": i, "role": "creator" if u["owner"] == sub else "co_creator", "revision": u["revision"]}
                              for i, u in sorted(self.universes.items()) if sub == u["owner"] or sub in u["co"]],
                    "lang": args.get("lang")}
        ident = args["universe_id"]
        if scope != ident:
            return self.error("not_found" if tool != "create_universe" else "forbidden")
        if tool == "create_universe":
            if ident in self.universes:
                return self.error("conflict")
            self.universes[ident] = {"owner": sub, "co": set(), "revision": 1, "edition_id": args["edition_id"],
                                     "editions": args.get("editions") or [args["edition_id"]], "name": args["name"], "description": args.get("description"), "entities": {}}
            return {"id": ident, "owner_sub": sub, "revision": 1}
        u = self.universes.get(ident)
        if u is None or sub != u["owner"] and sub not in u["co"]:
            return self.error("not_found")
        if tool == "get_universe":
            return {"id": ident, "owner_sub": u["owner"], "edition_id": u["edition_id"], "editions": u.get("editions") or [u["edition_id"]],
                    "name": u["name"], "description": u["description"], "revision": u["revision"]}
        if tool == "list_entities":
            items = [e for e in u["entities"].values() if not args.get("types") or e["type"] in args["types"]]
            return {"items": items[:args.get("limit", 50)], "total": len(items), "limit": args.get("limit", 50), "offset": 0}
        if tool == "create_entity":
            entity = args["entity"]
            if entity.get("type") == "npc" and not str(entity.get("data", {}).get("race_id", "race/")).startswith("race/"):
                return self.error("validation_error", [{"path": "data.race_id", "issue": "wrong_reference_type",
                                                        "message": "This field must reference a race (race/<slug>)."}])
            if entity["id"] in u["entities"]:
                return self.error("conflict", [{"path": "id", "issue": "id_taken", "message": "Id already used."}])
            u["entities"][entity["id"]] = {**entity, "revision": 1, "conversation_id": args.get("conversation_id")}
            return {"id": entity["id"], "universe_id": ident, "type": entity["type"], "revision": 1}
        if tool == "get_entity":
            return u["entities"].get(args["entity_id"]) or self.error("not_found")
        maps = u.setdefault("maps", {})
        if tool in ("generate_map", "import_map", "import_foundry_scene"):
            value = args["map"]
            if value["id"] in maps:
                return self.error("conflict")
            maps[value["id"]] = {"id": value["id"], "name": value["name"], "revision": 1, "places": value.get("places", []),
                                 "conversation_id": args.get("conversation_id")}
            return maps[value["id"]]
        if tool == "list_maps":
            return {"items": list(maps.values()), "total": len(maps), "lang": args.get("lang")}
        if tool in ("get_map", "update_map", "place_locations", "delete_map"):
            found = maps.get(args["map_id"])
            if found is None:
                return self.error("not_found")
            if tool == "delete_map":
                if args["expected_revision"] != found["revision"]:
                    return self.error("conflict")
                return {"deleted": maps.pop(args["map_id"])["id"]}
            if tool != "get_map":
                patch = args["patch"] if tool == "update_map" else args["update"]
                if patch["expected_revision"] != found["revision"]:
                    return self.error("conflict")
                found["revision"] += 1
                found.update({k: v for k, v in patch.items() if k in ("name", "places")})
            return found
        if tool == "get_universe_dashboard":  # lot 3 : calculé par le codex, sans IA
            return {"summary": {"fr": f"{len(u['entities'])} élément(s)"}, "gaps": [], "fingerprint": "f" + str(len(u["entities"]))}
        if tool == "request_random_table_proposal":  # tables aléatoires, lot 1 : tâche de la liste, traitée par l'architecte
            return {"kind": "random_tables", "target_id": ident, "status": "queued", "revision": 1}
        if tool == "undo_conversation_writes":
            return {"undone": [e for e, v in u["entities"].items() if v.get("conversation_id") == args["request"]["conversation_id"]]}
        uploads = u.setdefault("uploads", {})
        if tool == "request_map_3d_upload":  # YVE-557 : adresse d'envoi à usage unique du zip de la carte 3D
            upload_id = f"{len(uploads) + 1:024x}"
            uploads[upload_id] = {"upload_id": upload_id, "universe_id": ident, "state": "waiting", "sub": sub}
            return {"upload_id": upload_id, "universe_id": ident, "state": "waiting", "expires_at": "2027-01-01T18:00:00Z",
                    "upload_url": getattr(self, "upload_url", SEND_URL), "method": "PUT",
                    "content_type": "application/zip", "max_bytes": 50331648}
        if tool == "get_map_3d_upload":
            found = uploads.get(args["upload_id"])
            if found is None or found["sub"] != sub:
                return self.error("not_found")
            return {k: v for k, v in found.items() if k != "sub"}
        if tool == "attach_rules_system":
            if args["expected_revision"] != u["revision"]:
                return self.error("conflict")
            u["edition_id"], u["revision"] = args["edition_id"], u["revision"] + 1
            return {"universe": {"id": ident, "edition_id": args["edition_id"], "revision": u["revision"]}, "to_link": []}
        return self.error("not_found")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "gm-agents.test")
    env = Env(tmp_path)
    codex = FakeCodex()
    env.services.registry._backends["codex"] = CallableBackend(codex)
    table = {CELIA: principal("user/celia"), CORA: principal("user/cora"), EVE: principal("user/eve"),
             REVOKED: {"active": False}, CLOSED: principal("user/zoe", creator=False)}
    revoked = set()

    def issue(claude_token, universe):
        if claude_token in revoked:
            raise GMError("revoked", reason="unauthorized")
        return f"codex|{SUBS[claude_token]}|{universe or '*'}"
    tokens = StaticCodexTokens(issue)
    gateway = ClaudeGateway(env.services.registry, StaticIntrospector(table), public_url=PUBLIC, authorization_server=HUB,
                            codex_tokens=tokens)
    client = TestClient(create_app(env.services, claude_gateway=gateway), base_url=PUBLIC)
    client.__enter__()
    yield client, codex, tokens, table, revoked
    client.__exit__(None, None, None)


class Rpc(Rpc):
    def call(self, tool, **arguments):  # « name » est un argument des outils du créateur
        response = self.post("tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        out = response.json()["result"]
        return out["isError"], out["structuredContent"]


def text(fr, en=None):
    return {"fr": fr, "en": en}


def ok(out):
    failed, body = out
    assert not failed, body
    return body


def test_creator_profile_lists_its_tools_guide_resources_and_prompt_only_when_open(setup):
    client, codex, tokens, table, _ = setup
    names = Rpc(client, CELIA).tools()
    assert {t.name for t in CREATOR_TOOLS} <= names and "list_my_campaigns" in names
    assert not any(n.startswith("creator_") for n in Rpc(client, CLOSED).tools())
    # Profil fermé : l'appel répond comme pour un outil inconnu, sans aucun appel amont.
    failed, body = Rpc(client, CLOSED).call("creator_create_universe", universe_id="universe/x", name=text("X"),
                                            edition_id="dnd5e-srd-5.2.1")
    assert failed and body["error"]["code"] == "not_found" and not codex.calls and not tokens.calls
    resources = Rpc(client, CELIA).post("resources/list").json()["result"]["resources"]
    assert {r["uri"] for r in resources} == {creator_guide.GUIDE_URI + "/fr", creator_guide.GUIDE_URI + "/en",
                                             guide_cartes3d.GUIDE_URI + "/fr", guide_cartes3d.GUIDE_URI + "/en",
                                             guide_cartes3d.KIT_URI}
    templates = Rpc(client, CELIA).post("resources/templates/list").json()["result"]["resourceTemplates"]
    assert templates[0]["uriTemplate"] == creator_guide.GUIDE_URI + "/{lang}/universe/{slug}"
    assert Rpc(client, CLOSED).post("resources/list").json()["result"]["resources"] == []
    guide = Rpc(client, CELIA).post("resources/read", {"uri": creator_guide.GUIDE_URI + "/fr"}).json()["result"]
    body = guide["contents"][0]["text"]
    for step in creator_guide.STEPS:  # le guide complet, le même pour tous : toutes les étapes du CDC
        assert step.title["fr"] in body
    assert body.index("Système de règles") < body.index("Histoire")  # UC-22 : le système dès le début
    assert "Universe creation guide" in Rpc(client, CELIA).post(
        "resources/read", {"uri": creator_guide.GUIDE_URI + "/en"}).json()["result"]["contents"][0]["text"]
    prompts = Rpc(client, CELIA).post("prompts/list").json()["result"]["prompts"]
    assert [p["name"] for p in prompts] == ["creer-un-univers"]
    prompt = Rpc(client, CELIA).post("prompts/get", {"name": "creer-un-univers", "arguments": {}}).json()["result"]
    assert "creator_get_guide" in prompt["messages"][0]["content"]["text"]


def test_map_3d_guide_and_kit_are_served_to_creators_only(setup):
    """CDC « Décors et cartes de combat en 3D », lot 0 (DC-8, DC-9) : guide FR et EN, kit servi tel quel."""
    client, codex, tokens, table, _ = setup
    kit_file = Path(kit_carte3d.__file__).read_text(encoding="utf-8")
    celia = Rpc(client, CELIA)
    kit = celia.post("resources/read", {"uri": guide_cartes3d.KIT_URI}).json()["result"]["contents"][0]
    assert kit["mimeType"] == "text/x-python" and kit["text"] == kit_file
    for lang, words in (("fr", ("Nommer les objets", "door:<id>@wall", "Principes de carte", "Rendu de contrôle",
                                "--distance", "zones.default_cell_feet", "carte.json")),
                        ("en", ("Naming objects", "door:<id>@wall", "Map principles", "Control render",
                                "--distance", "zones.default_cell_feet", "carte.json", "creator_import_map_3d",
                                "creator_get_map_3d_import"))):
        guide = celia.post("resources/read", {"uri": f"{guide_cartes3d.GUIDE_URI}/{lang}"}).json()["result"]["contents"][0]
        assert guide["mimeType"] == "text/markdown"
        assert all(w in guide["text"] for w in words) and guide_cartes3d.KIT_URI in guide["text"]
        assert "{" not in guide["text"]  # aucun champ de modèle oublié
    body = ok(celia.call("creator_get_map_3d_kit", lang="en"))
    assert body["guide"].startswith("# 3D map building guide")
    assert body["kit"] == {"uri": guide_cartes3d.KIT_URI, "filename": "export_carte3d.py",
                           "version": kit_carte3d.KIT_VERSION, "script": kit_file,
                           "sha256": hashlib.sha256(kit_file.encode()).hexdigest()}
    assert not codex.calls and not tokens.calls  # rien d'amont : contenu statique
    failed, err = celia.call("creator_get_map_3d_kit", universe_id="universe/x")
    assert failed and err["error"]["code"] == "validation_error"
    # Profil fermé : ni ressource ni outil.
    closed = Rpc(client, CLOSED).post("resources/read", {"uri": guide_cartes3d.KIT_URI}).json()
    assert "error" in closed
    failed, err = Rpc(client, CLOSED).call("creator_get_map_3d_kit")
    assert failed and err["error"]["code"] == "not_found"


def test_the_creator_gets_a_one_time_address_and_the_command_to_send_the_3d_package(setup):
    """CDC « Décors et cartes de combat en 3D », lot 1, critère 2 (YVE-557) : le paquet ne passe jamais par l'IA (la
    passerelle borne ses requêtes à 256 Kio) ; l'outil rend l'adresse du codex et la commande curl qui y envoie le zip."""
    client, codex, tokens, _, _ = setup
    celia, U = Rpc(client, CELIA), "universe/brume"
    ok(celia.call("creator_create_universe", universe_id=U, name=text("Brume"), edition_id="text-only"))
    assert {"creator_import_map_3d", "creator_get_map_3d_import"} <= celia.tools()
    upload = ok(celia.call("creator_import_map_3d", universe_id=U, options={"visibility": "players"},
                           conversation_id=CONV, lang="en"))
    tool, args, token = codex.calls[-1]
    assert tool == "request_map_3d_upload" and token == "codex|user/celia|universe/brume"  # jeton du membre, cet univers
    assert args == {"universe_id": U, "options": {"visibility": "players"}, "conversation_id": CONV, "lang": "en"}
    assert upload["upload_url"] == SEND_URL and upload["upload_id"] == "1".zfill(24) and upload["state"] == "waiting"
    assert upload["command"] == ("curl --fail-with-body -X PUT -H 'Content-Type: application/zip' "
                                 f"--data-binary '@<slug>.zip' {SEND_URL}")
    # Résultat relu par l'identifiant de l'envoi, au nom du membre.
    codex.universes[U]["uploads"][upload["upload_id"]].update(
        state="refused", error={"code": "map_package_invalid", "details": [{"path": "scene.blend", "issue": "missing_file"}]})
    result = ok(celia.call("creator_get_map_3d_import", universe_id=U, upload_id=upload["upload_id"]))
    assert codex.calls[-1][:2] == ("get_map_3d_upload", {"universe_id": U, "upload_id": upload["upload_id"]})
    assert result["state"] == "refused" and result["error"]["details"][0]["path"] == "scene.blend"
    # Options : un objet, seulement ; un identifiant d'envoi mal formé n'atteint pas le codex.
    before = len(codex.calls)
    for bad in ({"upload_id": "../x"}, {"upload_id": "A" * 24}, {"upload_id": "1" * 25}):
        failed, body = celia.call("creator_get_map_3d_import", universe_id=U, **bad)
        assert failed and body["error"]["code"] == "validation_error"
    failed, body = celia.call("creator_import_map_3d", universe_id=U, options="gm")
    assert failed and body["error"]["code"] == "validation_error"
    assert len(codex.calls) == before


@pytest.mark.parametrize("who, expected", [(CELIA, None), (CORA, None), (EVE, "not_found"), (CLOSED, "not_found")])
def test_only_the_creator_and_co_creators_get_a_3d_upload_address(setup, who, expected):
    """Par rôle : créatrice et co-créatrice invitée obtiennent une adresse ; un autre membre, comme un univers inconnu ;
    un membre sans profil créateur (joueur) ne voit pas l'outil. Contributeur et joueur sont refusés par le codex."""
    client, codex, _, _, _ = setup
    U = "universe/brume"
    ok(Rpc(client, CELIA).call("creator_create_universe", universe_id=U, name=text("Brume"), edition_id="text-only"))
    codex.universes[U]["co"].add("user/cora")
    member = Rpc(client, who)
    assert ("creator_import_map_3d" in member.tools()) == (who != CLOSED)
    failed, body = member.call("creator_import_map_3d", universe_id=U)
    if expected is None:
        assert not failed and body["upload_url"] == SEND_URL
        failed, body = member.call("creator_get_map_3d_import", universe_id=U, upload_id=body["upload_id"])
        assert not failed and body["state"] == "waiting"
    else:
        assert failed and body["error"]["code"] == expected and "upload_url" not in json.dumps(body)


def test_the_3d_upload_address_is_never_logged_and_a_strange_address_is_not_turned_into_a_command(setup, caplog):
    client, codex, _, _, _ = setup
    celia, U = Rpc(client, CELIA), "universe/brume"
    ok(celia.call("creator_create_universe", universe_id=U, name=text("Brume"), edition_id="text-only"))
    caplog.set_level("DEBUG")
    upload = ok(celia.call("creator_import_map_3d", universe_id=U, conversation_id=CONV))
    ok(celia.call("creator_get_map_3d_import", universe_id=U, upload_id=upload["upload_id"]))
    assert SECRET in upload["command"] and caplog.records
    assert SECRET not in caplog.text and SECRET not in json.dumps([vars(r) for r in caplog.records], default=str)
    # Seul le secret d'usage unique figure dans l'adresse : aucun jeton du membre, ni de la passerelle.
    assert CELIA not in upload["upload_url"] and "codex|" not in json.dumps(upload)
    for strange in ("https://codex.test/api/v1/map-uploads/x; rm -rf ~", "https://codex.test/api/v1/map-uploads/"
                    + SECRET + "?token=abc", "file:///etc/passwd", "https://codex.test/other/" + SECRET):
        codex.upload_url = strange
        failed, body = celia.call("creator_import_map_3d", universe_id=U)
        assert failed and body["error"]["code"] == "upstream_error" and strange not in json.dumps(body)


def test_the_studio_assistant_has_no_3d_upload_tool():
    from rpg_gm_agents.studio_assistant import TOOLS
    assert not {t.name for t in TOOLS} & {"creator_get_map_3d_kit", "creator_import_map_3d", "creator_get_map_3d_import"}


def test_map_3d_guide_explains_region_scenes_cut_maps_and_interiors(setup):
    """CDC « Décors et cartes de combat en 3D », lot 4 : scène de région, découpe, intérieurs à part (DC-11), principes
    de carte de région (DC-12), lus dans la ressource servie au créateur."""
    client, *_ = setup
    celia = Rpc(client, CELIA)
    for lang, words in (
            ("fr", ("un repère visible de loin", "une rivière ou une route qui guide le regard",
                    "le relief lointain qui se perd\n  dans la brume", "Une scène de région", "--region",
                    "--decoupe --origine", "avec la même grille", "ont leurs **propres scènes**")),
            ("en", ("a landmark visible from afar", "a river or a road that guides the eye",
                    "distant relief fading into the mist", "A region scene", "--region", "--decoupe --origine",
                    "with the same grid", "have their **own scenes**"))):
        text = celia.post("resources/read", {"uri": f"{guide_cartes3d.GUIDE_URI}/{lang}"}).json()["result"][
            "contents"][0]["text"]
        assert all(w in text for w in words), [w for w in words if w not in text]


def test_guided_creation_end_to_end_with_a_test_mcp_client(setup):
    client, codex, tokens, _, _ = setup
    celia = Rpc(client, CELIA)
    start = ok(celia.call("creator_get_guide"))
    assert "progress" not in start and "Cadre" in start["guide"]
    assert ok(celia.call("creator_list_universes"))["items"] == []
    assert ok(celia.call("creator_get_authoring_schema"))["entity_types"]
    ok(celia.call("creator_list_rule_systems"))
    U = "universe/brume"
    empty = ok(celia.call("creator_get_guide", universe_id=U))["progress"]  # pas encore créé : tout reste à faire
    assert empty["next_step"] == "cadre" and not any(s["done"] for s in empty["steps"])
    ok(celia.call("creator_create_universe", universe_id=U, name=text("Îles des Brumes", "Mist Isles"),
                  edition_id="dnd5e-srd-5.2.1", description=text("Fantasy sombre, archipel, âge de la voile"),
                  conversation_id=CONV))
    state = ok(celia.call("creator_get_guide", universe_id=U))["progress"]
    assert [s["id"] for s in state["steps"] if s["done"]] == ["cadre", "systeme"] and state["next_step"] == "histoire"
    plan = [("lore", "origines", {}), ("location", "archipel", {}), ("race", "marins", {}), ("faction", "voleurs", {}),
            ("location", "trouville", {}), ("location", "phare", {}), ("npc", "gardien", {"race_id": "race/marins"}),
            ("scenario", "balise", {}), ("act", "arrivee", {"scenario_id": "scenario/balise"}),
            ("scene", "quai", {"act_id": "act/arrivee", "location_id": "location/trouville"})]
    for kind, slug, data in plan:
        ok(celia.call("creator_create_entity", universe_id=U, conversation_id=CONV, entity={
            "id": f"{kind}/{slug}", "universe_id": U, "type": kind, "name": text(slug.title()), "data": data}))
    guide = ok(celia.call("creator_get_guide", universe_id=U, lang="fr"))
    assert guide["progress"]["mode"] == "enrichment" and guide["progress"]["next_step"] is None
    assert "l'univers est jouable" in guide["guide"]
    # L'avancement est calculé par la passerelle à partir du codex : même univers, même résultat.
    assert ok(celia.call("creator_get_guide", universe_id=U, lang="fr"))["progress"] == guide["progress"]
    # Le guide adaptatif est aussi une ressource par univers.
    adaptive = celia.post("resources/read", {"uri": f"{creator_guide.GUIDE_URI}/fr/universe/brume"}).json()["result"]
    assert "[x] Scénarios" in adaptive["contents"][0]["text"]
    # Écritures directes, au nom du membre, avec un jeton limité à l'univers ; provenance de la conversation.
    writes = [c for c in codex.calls if c[0] == "create_entity"]
    assert len(writes) == len(plan) and all(c[2] == "codex|user/celia|universe/brume" for c in writes)
    assert codex.universes[U]["entities"]["npc/gardien"]["conversation_id"] == CONV
    assert ("list_my_universes", "codex|user/celia|*") in {(c[0], c[2]) for c in codex.calls}
    # Erreur d'écriture : les détails du codex arrivent à l'IA, qui corrige et réessaie.
    failed, body = celia.call("creator_create_entity", universe_id=U, entity={
        "id": "npc/mousse", "universe_id": U, "type": "npc", "name": text("Mousse"), "data": {"race_id": "location/phare"}})
    assert failed and body["error"]["code"] == "validation_error"
    assert body["error"]["details"] == [{"path": "data.race_id", "issue": "wrong_reference_type",
                                         "message": "This field must reference a race (race/<slug>)."}]
    focus = ok(celia.call("creator_get_guide", focus="factions"))["guide"]
    assert focus.index("## 1. Factions") < focus.index("Cadre")


def test_writes_are_refused_outside_the_member_universes_and_allowed_to_an_invited_co_creator(setup):
    client, codex, tokens, _, _ = setup
    ok(Rpc(client, CELIA).call("creator_create_universe", universe_id="universe/aube", name=text("Aube"),
                               edition_id="dnd5e-srd-5.2.1"))
    entity = {"id": "faction/guilde", "universe_id": "universe/aube", "type": "faction", "name": text("Guilde")}
    for token in (CORA, EVE):  # pas (encore) co-créatrice, ou simple membre : rien n'est écrit
        failed, body = Rpc(client, token).call("creator_create_entity", universe_id="universe/aube", entity=entity)
        assert failed and body["error"]["code"] == "not_found"
    assert codex.universes["universe/aube"]["entities"] == {}
    codex.universes["universe/aube"]["co"].add("user/cora")  # invitation acceptée au hub
    ok(Rpc(client, CORA).call("creator_create_entity", universe_id="universe/aube", entity=entity))
    assert [u["role"] for u in ok(Rpc(client, CORA).call("creator_list_universes"))["items"]] == ["co_creator"]
    # L'univers d'un autre membre se lit comme un univers inconnu : aucun avancement révélé.
    assert ok(Rpc(client, EVE).call("creator_get_guide", universe_id="universe/aube"))["progress"] == \
        ok(Rpc(client, EVE).call("creator_get_guide", universe_id="universe/inconnu"))["progress"]
    # Un univers mal formé n'atteint jamais le hub ni le codex.
    before = (len(tokens.calls), len(codex.calls))
    for bad in ("campaign/x", "universe/../x", "universe/A"):
        failed, body = Rpc(client, CELIA).call("creator_get_universe", universe_id=bad)
        assert failed and body["error"]["code"] == "validation_error"
    assert (len(tokens.calls), len(codex.calls)) == before
    # Le jeton demandé au hub est toujours celui de l'univers de l'appel (ou, pour lister, sans univers).
    assert set(tokens.calls) == {(CELIA, "universe/aube"), (CORA, "universe/aube"), (EVE, "universe/aube"), (EVE, "universe/inconnu"),
                                (CORA, None)}


MAP_TOOLS = ("creator_list_rule_editions", "creator_attach_rules_system", "creator_list_maps", "creator_get_map",
             "creator_generate_map", "creator_import_map", "creator_import_foundry_scene", "creator_place_locations",
             "creator_update_map", "creator_delete_map")
MAP_CODEX = ("list_rule_editions", "attach_rules_system", "list_maps", "get_map", "generate_map", "import_map",
             "import_foundry_scene", "place_locations", "update_map", "delete_map")


def test_map_and_rules_tools_are_creator_only_with_the_right_scopes(setup):
    client, codex, _, _, _ = setup
    names = Rpc(client, CELIA).tools()
    assert set(MAP_TOOLS) <= names and not set(MAP_TOOLS) & Rpc(client, CLOSED).tools()
    from rpg_gm_agents.mcp_clients.registry import BY_NAME, CATALOG, CREATOR
    for name in MAP_CODEX:  # même forme que create_universe : codex, jeton du membre, univers injecté
        d = BY_NAME[name]
        assert d.service == "codex" and d.roles == (CREATOR,) and d.user_token
        assert d.scope == ("codex:read" if name in ("list_rule_editions", "list_maps", "get_map") else "codex:write")
        assert ("universe_id" in d.inject) == (name != "list_rule_editions") and "campaign_ref" not in d.inject
    for role in {r for d in CATALOG for r in d.roles} - {CREATOR}:  # aucun outil carte chez le MJ, le joueur ni les IA du service
        assert not {d.name for d in CATALOG if role in d.roles} & set(MAP_CODEX)
    schemas = {t.name: t.schema() for t in CREATOR_TOOLS if t.name in MAP_TOOLS}
    assert all("campaign_ref" not in s["properties"] and s["additionalProperties"] is False for s in schemas.values())
    assert "universe_id" not in schemas["creator_list_rule_editions"]["properties"]
    assert schemas["creator_delete_map"]["required"] == ["universe_id", "map_id", "expected_revision"]
    for model_input in ({"campaign_ref": "campaign/x"}, {"universe_id": "universe/autre", "map_id": "map/x"}):
        failed, body = Rpc(client, CELIA).call("creator_get_map", **{"universe_id": "universe/brume", "map_id": "map/x"} | model_input)
        assert failed and not any(c[0] == "get_map" and "campaign_ref" in c[1] for c in codex.calls)


def test_a_member_runs_a_map_from_creation_to_deletion_in_their_universe(setup):
    client, codex, _, _, _ = setup
    celia, U = Rpc(client, CELIA), "universe/brume"
    ok(celia.call("creator_create_universe", universe_id=U, name=text("Brume"), edition_id="text-only", rules_system="Starfinder"))
    assert codex.calls[-1][1]["rules_system"] == "Starfinder"
    editions = ok(celia.call("creator_list_rule_editions", lang="en"))["items"]
    assert {e["id"] for e in editions} == {"dnd5e-srd-5.2.1", "text-only"}
    assert codex.calls[-1][1] == {"lang": "en"} and codex.calls[-1][2] == "codex|user/celia|*"  # liste : jeton sans univers
    attached = ok(celia.call("creator_attach_rules_system", universe_id=U, edition_id="dnd5e-srd-5.2.1",
                             expected_revision=1, conversation_id=CONV))
    assert attached["universe"]["revision"] == 2 and attached["to_link"] == []
    made = ok(celia.call("creator_generate_map", universe_id=U, conversation_id=CONV, map={
        "id": "map/archipel", "name": text("Archipel"), "prompt": "Un archipel brumeux", "places": []}))
    assert made["revision"] == 1
    ok(celia.call("creator_import_map", universe_id=U, map={"id": "map/png", "name": text("Png"), "image_base64": "iVBORw0KGgo="}))
    ok(celia.call("creator_import_foundry_scene", universe_id=U, map={
        "id": "map/foundry", "name": text("Foundry"), "scene": {}, "image_base64": "iVBORw0KGgo="}))
    assert ok(celia.call("creator_list_maps", universe_id=U, lang="fr"))["total"] == 3
    assert ok(celia.call("creator_get_map", universe_id=U, map_id="map/archipel"))["revision"] == 1
    ok(celia.call("creator_place_locations", universe_id=U, map_id="map/archipel", update={
        "expected_revision": 1, "places": [{"location_id": "location/phare", "x": 0.2, "y": 0.4}]}))
    ok(celia.call("creator_update_map", universe_id=U, map_id="map/archipel", patch={"expected_revision": 2, "world": True}))
    failed, body = celia.call("creator_delete_map", universe_id=U, map_id="map/archipel", expected_revision=1)
    assert failed and body["error"]["code"] == "conflict"
    assert ok(celia.call("creator_delete_map", universe_id=U, map_id="map/archipel", expected_revision=3)) == {"deleted": "map/archipel"}
    maps = [c for c in codex.calls if c[0] in MAP_CODEX[2:]]
    assert maps and all(c[2] == "codex|user/celia|universe/brume" and c[1].get("universe_id") == U for c in maps)
    assert codex.universes[U]["maps"]["map/png"]["conversation_id"] is None


def test_map_and_rules_tools_are_refused_on_another_members_universe(setup):
    client, codex, _, _, _ = setup
    ok(Rpc(client, CELIA).call("creator_create_universe", universe_id="universe/aube", name=text("Aube"), edition_id="text-only"))
    ok(Rpc(client, CELIA).call("creator_generate_map", universe_id="universe/aube", map={
        "id": "map/a", "name": text("A"), "prompt": "x"}))
    eve, U = Rpc(client, EVE), "universe/aube"
    calls = {"creator_attach_rules_system": {"edition_id": "dnd5e-srd-5.2.1", "expected_revision": 1},
             "creator_list_maps": {}, "creator_get_map": {"map_id": "map/a"},
             "creator_generate_map": {"map": {"id": "map/e", "name": text("E"), "prompt": "x"}},
             "creator_import_map": {"map": {"id": "map/e", "name": text("E"), "image_base64": "iVBORw0KGgo="}},
             "creator_import_foundry_scene": {"map": {"id": "map/e", "scene": {}, "image_base64": "iVBORw0KGgo="}},
             "creator_place_locations": {"map_id": "map/a", "update": {"expected_revision": 1}},
             "creator_update_map": {"map_id": "map/a", "patch": {"expected_revision": 1, "world": True}},
             "creator_delete_map": {"map_id": "map/a", "expected_revision": 1}}
    assert set(calls) | {"creator_list_rule_editions"} == set(MAP_TOOLS)
    for tool, arguments in calls.items():
        failed, body = eve.call(tool, universe_id=U, **arguments)
        assert failed and body["error"]["code"] in ("not_found", "forbidden"), tool
    assert set(codex.universes[U]["maps"]) == {"map/a"} and codex.universes[U]["edition_id"] == "text-only"


def test_guide_has_a_map_step_and_the_rules_system_or_text_only_choice():
    ids = [s.id for s in creator_guide.STEPS]
    assert ids.index("systeme") < ids.index("histoire") and ids.index("geographie") < ids.index("carte") < ids.index("lieux")
    for lang in creator_guide.LANGS:
        system = creator_guide.BY_ID["systeme"]
        assert "creator_list_rule_editions" in system.write[lang] and "creator_attach_rules_system" in system.write[lang]
        assert "text-only" in system.write[lang]
        assert "creator_generate_map" in creator_guide.BY_ID["carte"].write[lang]
        assert "creator_place_locations" in creator_guide.BY_ID["carte"].write[lang]
    # La carte est facultative : comptée (cartes de l'univers) mais jamais « étape suivante » ni condition de « jouable ».
    universe = {"id": "universe/x", "edition_id": "text-only", "description": {"fr": "x"}}
    state = creator_guide.progress(universe, {"lore": 1, "location": 3, "race": 1, "faction": 1, "npc": 1, "scene": 1})
    assert next(s for s in state["steps"] if s["id"] == "carte") == {"id": "carte", "done": False, "count": 0, "minimum": 1}
    assert state["next_step"] is None and state["mode"] == "enrichment"
    assert next(s for s in creator_guide.progress(universe, {"map": 1})["steps"] if s["id"] == "carte")["done"] is True
    assert "map" not in creator_guide.COUNTED  # les cartes se comptent par list_maps, pas par list_entities


def test_revoked_connection_is_refused(setup):
    client, codex, tokens, table, revoked = setup
    assert Rpc(client, REVOKED).post("tools/list").status_code == 401
    assert Rpc(client, REVOKED).post("tools/call", {"name": "creator_list_universes", "arguments": {}}).status_code == 401
    # Révocation entre l'introspection et le jeton du codex : refus, rien n'est écrit.
    revoked.add(CELIA)
    failed, body = Rpc(client, CELIA).call("creator_create_universe", universe_id="universe/x", name=text("X"),
                                           edition_id="dnd5e-srd-5.2.1")
    assert failed and not any(c[0] == "create_universe" for c in codex.calls)


def run(coro):
    import asyncio
    return asyncio.run(coro)


def test_hub_codex_tokens_cache_until_expiry_and_fail_closed():
    seen = []
    now = [1000.0]

    def handler(request):
        seen.append(json.loads(request.content))
        assert request.headers["Authorization"] == "Bearer service-jwt"
        return httpx.Response(200, json={"access_token": f"jwt-{len(seen)}", "token_type": "Bearer", "expires_in": 300})
    tokens = HubCodexTokens(HUB, StaticTokenProvider({"rpg-hub": "service-jwt"}), transport=httpx.MockTransport(handler),
                            clock=lambda: now[0])
    assert run(tokens.token(CELIA, "universe/aube")) == "jwt-1"
    assert run(tokens.token(CELIA, "universe/aube")) == "jwt-1"  # en cache
    assert run(tokens.token(CELIA, None)) == "jwt-2"  # autre portée : autre jeton
    assert run(tokens.token(CELIA, None)) == "jwt-3"  # jeton de liste : jamais en cache (univers co-créés frais)
    assert seen == [{"token": CELIA, "universe_id": "universe/aube"}, {"token": CELIA}, {"token": CELIA}]
    now[0] += 271  # moins de 30 s avant l'expiration : redemandé
    assert run(tokens.token(CELIA, "universe/aube")) == "jwt-4"
    refused = HubCodexTokens(HUB, StaticTokenProvider({"rpg-hub": "s"}),
                             transport=httpx.MockTransport(lambda r: httpx.Response(403, json={})))
    with pytest.raises(GMError) as error:
        run(refused.token(CELIA, "universe/aube"))
    assert error.value.code == "unauthorized"
    for response in (httpx.Response(503), httpx.Response(200, json={"access_token": "", "expires_in": 300}),
                     httpx.Response(200, json={"access_token": "x", "expires_in": 9000}), httpx.Response(200, text="x")):
        broken = HubCodexTokens(HUB, StaticTokenProvider({"rpg-hub": "s"}),
                                transport=httpx.MockTransport(lambda r, response=response: response))
        with pytest.raises(UpstreamUnavailable):
            run(broken.token(CELIA, "universe/aube"))


def test_guide_progress_rules_are_explicit_and_deterministic():
    assert creator_guide.progress(None, {})["next_step"] == "cadre"
    universe = {"id": "universe/x", "edition_id": "dnd5e-srd-5.2.1", "description": {"fr": None, "en": "  "}}
    state = creator_guide.progress(universe, {"lore": 2, "location": 2})
    done = {s["id"]: s["done"] for s in state["steps"]}
    assert done == {"cadre": False, "systeme": True, "histoire": True, "geographie": True, "races": False,
                    "carte": False, "factions": False, "lieux": False, "pnj": False, "scenarios": False}
    assert creator_guide.progress(universe, {"lore": 2, "location": 2}) == state
    lieux = next(s for s in state["steps"] if s["id"] == "lieux")
    assert lieux == {"id": "lieux", "done": False, "count": 2, "minimum": 3}


def test_dashboard_tasks_pending_and_undo_of_lots_3_to_5_are_exposed_in_the_universe_of_the_call(setup):
    """Bilan et manques dans le chat : ceux du codex (le même tableau de bord que le Studio, UC-15, UC-16)."""
    client, codex, tokens, *_ = setup
    names = Rpc(client, CELIA).tools()
    assert {"creator_get_universe_dashboard", "creator_get_universe_tasks", "creator_launch_universe_tasks",
            "creator_list_pending_changes", "creator_list_conversation_writes", "creator_undo_conversation_writes"} <= names
    ok(Rpc(client, CELIA).call("creator_create_universe", universe_id="universe/brumes", name=text("Brumes"),
                               edition_id="dnd5e-srd-5.2.1", conversation_id=CONV))
    ok(Rpc(client, CELIA).call("creator_create_entity", universe_id="universe/brumes", conversation_id=CONV,
                               entity={"id": "location/port", "type": "location", "name": text("Port")}))
    board = ok(Rpc(client, CELIA).call("creator_get_universe_dashboard", universe_id="universe/brumes"))
    assert board["fingerprint"] == "f1" and codex.calls[-1][1] == {"universe_id": "universe/brumes"}
    assert codex.calls[-1][2] == "codex|user/celia|universe/brumes"
    asked = ok(Rpc(client, CELIA).call("creator_request_random_tables", universe_id="universe/brumes"))
    assert asked["kind"] == "random_tables" and codex.calls[-1][1] == {"universe_id": "universe/brumes"}
    assert codex.calls[-1][2] == "codex|user/celia|universe/brumes"  # jeton du membre, limité à son univers
    undone = ok(Rpc(client, CELIA).call("creator_undo_conversation_writes", universe_id="universe/brumes",
                                        request={"conversation_id": CONV, "count": "all"}))
    assert undone["undone"] == ["location/port"]
    failed, body = Rpc(client, EVE).call("creator_get_universe_dashboard", universe_id="universe/brumes")
    assert failed and body["error"]["code"] == "not_found"


def test_guide_asks_for_the_compatible_rules_systems_in_both_languages():
    """UC-22 (v1.1) : l'univers se joue avec plusieurs systèmes, chaque campagne en choisit un."""
    step = next(s for s in creator_guide.STEPS if s.id == "systeme")
    assert "Chaque campagne" in step.questions["fr"][0] and "Each campaign" in step.questions["en"][0]
    for lang in ("fr", "en"):
        body = creator_guide.render(lang)
        assert "editions" in step.write[lang] and "editions" in body
        assert not re.search(r"un seul syst|one per universe|one system per", body, re.I)
    assert "text-only" in step.write["fr"] and "text-only" in step.write["en"]


def test_a_universe_with_two_rules_systems_keeps_both_and_a_single_one_is_unchanged(setup):
    client, codex, _, _, _ = setup
    celia = Rpc(client, CELIA)
    editions = ["dnd5e-srd-5.2.1", "pf2e"]
    ok(celia.call("creator_create_universe", universe_id="universe/brume", name=text("Brume"), edition_id=editions[0],
                  editions=editions))
    assert codex.calls[-1][1]["editions"] == editions
    assert ok(celia.call("creator_get_universe", universe_id="universe/brume"))["editions"] == editions
    ok(celia.call("creator_create_universe", universe_id="universe/aube", name=text("Aube"), edition_id=editions[0]))
    assert "editions" not in codex.calls[-1][1]
    assert codex.universes["universe/aube"]["editions"] == editions[:1]
    ok(celia.call("creator_create_universe", universe_id="universe/txt", name=text("Txt"), edition_id="text-only",
                  rules_system="Starfinder"))
    assert "editions" not in codex.calls[-1][1]


def test_a_malformed_editions_list_is_refused_before_the_codex(setup):
    client, codex, _, _, _ = setup
    for bad in ("pf2e", [1], [""] * 11, []):
        before = len(codex.calls)
        failed, _ = Rpc(client, CELIA).call("creator_create_universe", universe_id="universe/x", name=text("X"),
                                            edition_id="pf2e", editions=bad)
        assert failed and len(codex.calls) == before
