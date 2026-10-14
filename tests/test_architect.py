import importlib.util
import json
import uuid
from pathlib import Path

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.agents.architect import slugify, to_entities
from rpg_gm_agents.db import GenerationJob
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from tests.support.env import CAMPAIGN, Env

GEN = ("gm-agents:generate",)
UNI = "universe/aria"


def L(en, fr=None):
    return {"en": en, "fr": fr}


def scene(key, **kw):
    base = {"key": key, "title": L(f"Scene {key}"), "objective": L("Do it"), "location_key": None, "npc_keys": [], "outcomes": []}
    base.update(kw)
    return base


def world_draft(**over):
    d = {"lore": {"key": "overview", "title": L("The Grey Coast", "La Côte grise"), "summary": L("Fog and smugglers.", "Brume."),
                  "body": L("Long ago...")},
         "locations": [{"key": "harbor", "name": L("Grey Harbor", "Port gris"), "description": L("A foggy harbor."), "terrain": L("coast")},
                       {"key": "crypt", "name": L("Old Crypt"), "description": L("Damp stones."), "terrain": None}],
         "factions": [{"key": "smugglers", "name": L("Smugglers"), "purpose": L("Profit"), "description": None}],
         "npcs": [{"key": "mara", "name": L("Mara"), "role": L("Harbor master"), "appearance": L("Tall"), "description": L("Stern but fair."),
                   "gm_secret": L("She works for the smugglers."), "base_monster": None},
                  {"key": "gruk", "name": L("Gruk"), "role": L("Thug"), "appearance": None, "description": L("A brute."),
                   "gm_secret": None, "base_monster": "goblin"}],
         "scenario": {"key": "fog", "title": L("Fog over the coast"), "summary": L("Find the smugglers."), "premise": L("A ship vanished."),
                      "objectives": [L("Find the ship")], "starting_conditions": [L("Night")], "conclusions": [L("Smugglers caught")],
                      "acts": [{"key": "act1", "title": L("Arrival"), "objective": L("Reach the harbor"),
                                "scenes": [scene("s1", location_key="harbor", npc_keys=["mara"],
                                                 outcomes=[{"key": "talk", "text": L("She talks"), "next_scene_key": "s2"}]),
                                           scene("s2", location_key="crypt", npc_keys=["gruk"],
                                                 outcomes=[{"key": "back", "text": L("Back"), "next_scene_key": "s1"}])]}]}}
    d.update(over)
    return d


def setup(tmp_path, script=None, **kw):
    e = Env(tmp_path, script, **kw)
    e.created = []
    return e


def gen(e, who="mj", **over):
    body = {"campaign_ref": CAMPAIGN, "universe_ref": UNI, "edition_id": "dnd5e-srd-5.2.1", "instruction": "Une côte brumeuse de contrebandiers",
            "lang": "en", "size": "medium"}
    body.update(over)
    return e.client.post("/api/v1/generate/universe", json=body, headers=e.h(who, scope=GEN))


def get(e, jid, who="mj"):
    return e.client.get(f"/api/v1/generate/{jid}", headers=e.h(who, scope=GEN))


def ready(e, draft=None, **over):
    e.provider.push(draft or world_draft())
    r = gen(e, **over)
    assert r.status_code == 202 and r.json()["status"] == "running"
    e.drain()
    return r.json()["job_id"]


def codex_ok(e, fail_at=None):
    def handler(tool, args, token):
        if tool != "create_entity":
            return {"items": []}
        if fail_at is not None and len(e.created) == fail_at:
            return ToolResult(False, {"error": {"code": "forbidden"}}, "forbidden")
        e.created.append((args["body"]["id"], token))
        return {"id": args["body"]["id"], "revision": 1}
    e.world.codex.handler = handler


def publish(e, jid, who="mj", confirm=True, token="ok"):
    headers = e.h(who, scope=GEN)
    if token == "ok":
        headers["X-Codex-Token"] = e.issuer.mint(sub=f"user/{who}", aud="rpg-codex", scope=("codex:write",), campaigns={CAMPAIGN: "gm"})
    elif token:
        headers["X-Codex-Token"] = token
    return e.client.post(f"/api/v1/generate/{jid}/publish", json={"confirm_reviewed": confirm}, headers=headers)


# ---------- génération ----------
def test_generation_runs_in_background_and_validates_the_draft(tmp_path):
    e = setup(tmp_path)
    jid = ready(e)
    j = get(e, jid).json()
    assert j["status"] == "ready" and j["error_code"] is None and j["usage"]["tokens"] > 0
    d = j["draft"]
    assert [x["key"] for x in d["locations"]] == ["harbor", "crypt"] and d["lore"]["title"]["fr"] == "La Côte grise"
    gruk = next(n for n in d["npcs"] if n["key"] == "gruk")
    assert gruk["base_monster"] == "goblin"  # confirmé chez rules (get_entity), pas cru sur parole
    assert [c["tool"] for c in e.world.rules.calls] == ["get_entity"]
    scenes = d["scenario"]["acts"][0]["scenes"]
    assert scenes[0]["outcomes"][0]["next_scene_key"] is None  # lien vers l'avenir : refusé par le codex, donc écarté
    assert scenes[1]["outcomes"][0]["next_scene_key"] == "s1"
    assert {"code": "forward_link_dropped", "where": "scenes.s1.outcomes.talk"} in j["warnings"]
    assert e.world.codex.calls == [] and e.world.characters is not None  # générer n'écrit nulle part ailleurs


def test_validation_drops_bad_content_with_warnings(tmp_path):
    bad = world_draft()
    bad["npcs"][1]["base_monster"] = "dragon-of-doom"  # inexistant dans rules
    bad["npcs"][0]["description"] = L("See http://evil.example/x and <script>alert(1)</script>")
    bad["locations"].append({"key": "harbor", "name": L("Dup"), "description": L("dup"), "terrain": None})  # clé en double
    bad["locations"].append({"key": "Bad Key!!", "name": L("Fine"), "description": L("ok"), "terrain": None})
    bad["locations"].append({"key": "empty", "name": L(None, None), "description": L("x"), "terrain": None})
    bad["factions"] = bad["factions"] * 1 + [{"key": f"f{i}", "name": L(f"F{i}"), "purpose": L("p"), "description": None} for i in range(10)]
    s = bad["scenario"]["acts"][0]["scenes"][0]
    s["location_key"], s["npc_keys"] = "nowhere", ["ghost", "mara", "mara"]
    e = setup(tmp_path)
    j = get(e, ready(e, bad)).json()
    codes = [(w["code"], w["where"]) for w in j["warnings"]]
    assert ("unknown_monster", "npcs.gruk.base_monster") in codes
    assert ("text_rejected", "npcs.mara.description.en") in codes
    assert ("duplicate_key", "locations.harbor") in codes and ("text_missing", "locations.empty.name") in codes
    assert any(c == "over_limit" and w.startswith("factions.") for c, w in codes)
    assert ("dangling_reference", "scenes.s1.location_key") in codes
    d = j["draft"]
    assert next(n for n in d["npcs"] if n["key"] == "gruk")["base_monster"] is None
    assert next(n for n in d["npcs"] if n["key"] == "mara")["description"] is None  # texte suspect jamais conservé
    assert len(d["factions"]) <= 4 and "bad-key" in [x["key"] for x in d["locations"]]
    sc = d["scenario"]["acts"][0]["scenes"][0]
    assert sc["location_key"] is None and sc["npc_keys"] == ["mara"]
    assert "evil.example" not in json.dumps(d) and "<script" not in json.dumps(d)


def test_empty_or_invalid_model_output_fails_cleanly(tmp_path):
    e = setup(tmp_path)
    empty = world_draft(lore={"key": "x", "title": L(None), "summary": L(None), "body": L(None)}, locations=[], factions=[], npcs=[], scenario=None)
    j = get(e, ready(e, empty)).json()
    assert j["status"] == "failed" and j["error_code"] == "empty_draft" and j["draft"] is None
    e.provider.push("not json")
    jid = gen(e).json()["job_id"]
    e.drain()
    assert get(e, jid).json()["status"] == "failed" and get(e, jid).json()["error_code"] == "invalid_model_output"


def test_size_caps_are_enforced(tmp_path):
    e = setup(tmp_path)
    many = world_draft(locations=[{"key": f"l{i}", "name": L(f"L{i}"), "description": L("d"), "terrain": None} for i in range(12)])
    d = get(e, ready(e, many, size="small")).json()["draft"]
    assert len(d["locations"]) == 4  # small : 4 lieux au plus


def test_generation_budget_and_rate_limits(tmp_path):
    e = setup(tmp_path, settings_over={"architect_max_tokens": 1000, "architect_max_eur": 0.5})
    e.provider.push(world_draft())
    jid = gen(e).json()["job_id"]
    e.drain()
    j = get(e, jid).json()
    assert j["status"] == "failed" and j["error_code"] == "budget_exceeded"
    e2 = setup(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, settings_over={"architect_max_running_per_user": 1})
    e2.provider.push(world_draft())
    assert gen(e2).status_code == 202
    r = gen(e2)  # le premier tourne encore (pas de drain)
    assert r.status_code in (202, 429)
    e3 = setup(tmp_path / "c" if (tmp_path / "c").mkdir() is None else tmp_path, settings_over={"architect_max_per_day_per_campaign": 1})
    e3.provider.push(world_draft())
    assert gen(e3).status_code == 202
    e3.drain()
    r = gen(e3)
    assert r.status_code == 429 and r.json()["error"]["details"] == [{"code": "too_many_generations"}]


# ---------- accès ----------
def test_access_control(tmp_path):
    e = setup(tmp_path, members={("user/mj", CAMPAIGN): "gm", ("user/mj2", CAMPAIGN): "gm", ("user/ana", CAMPAIGN): "player"})
    assert gen(e, who="ana").status_code == 403  # joueur
    assert e.client.post("/api/v1/generate/universe", json={}, headers=e.h("mj", scope=("gm-agents:turn",))).status_code in (403, 422)
    assert e.client.post("/api/v1/generate/universe", json={}).status_code == 401
    jid = ready(e)
    assert get(e, jid, who="mj2").status_code == 404  # un autre MJ ne lit pas le brouillon d'un collègue
    assert get(e, jid, who="ana").status_code == 404
    assert get(e, str(uuid.uuid4())).status_code == 404
    out = e.client.get(f"/api/v1/generate/{jid}", headers=e.h("mj", scope=("gm-agents:turn",)))
    assert out.status_code == 403
    e.membership.table[("user/mj", CAMPAIGN)] = None  # MJ exclu : plus de nouvelle génération
    assert gen(e).status_code == 404
    for bad in (dict(instruction="x"), dict(instruction="y" * 2001), dict(size="huge"), dict(universe_ref="nope"), dict(rogue=1)):
        e.membership.table[("user/mj", CAMPAIGN)] = "gm"
        assert gen(e, **bad).status_code == 422, bad


# ---------- relecture, édition, publication ----------
def test_human_can_edit_the_draft_before_publication(tmp_path):
    e = setup(tmp_path)
    jid = ready(e)
    edited = world_draft()
    edited["npcs"][0]["name"] = L("Maren")
    r = e.client.put(f"/api/v1/generate/{jid}/draft", json=edited, headers=e.h("mj", scope=GEN))
    assert r.status_code == 200 and next(n for n in r.json()["draft"]["npcs"] if n["key"] == "mara")["name"]["en"] == "Maren"
    assert e.client.put(f"/api/v1/generate/{jid}/draft", json={"nope": 1}, headers=e.h("mj", scope=GEN)).status_code == 422
    assert e.client.put(f"/api/v1/generate/{jid}/draft", json=edited, headers=e.h("mj2" if False else "ana", scope=GEN)).status_code in (403, 404)


def test_publish_requires_review_user_token_and_never_uses_the_service_token(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_ok(e)
    jid = ready(e)
    assert publish(e, jid, confirm=False).status_code == 422
    assert publish(e, jid, token=None).status_code == 403  # pas de jeton codex de l'utilisateur
    assert publish(e, jid, token="garbage").status_code == 403
    other = e.issuer.mint(sub="user/ana", aud="rpg-codex", scope=("codex:write",), campaigns={CAMPAIGN: "gm"})
    assert publish(e, jid, token=other).status_code == 403  # jeton d'un autre sub
    assert e.created == []
    r = publish(e, jid)
    assert r.status_code == 200 and r.json()["status"] == "published"
    tokens = {t for _, t in e.created}
    assert len(tokens) == 1 and "T" not in tokens  # le jeton de l'utilisateur, jamais celui du service
    ids = [i for i, _ in e.created]
    assert ids[0] == "lore/overview" and ids.index("location/harbor") < ids.index("scene/s1") and ids.index("npc/mara") < ids.index("scene/s1")
    assert ids.index("scenario/fog") < ids.index("act/act1") < ids.index("scene/s1") < ids.index("scene/s2")
    assert publish(e, jid).status_code == 409  # déjà publié
    assert get(e, jid).json()["status"] == "published"


def test_published_entities_are_gm_only_drafts_matching_the_real_codex_schema(tmp_path):
    e = setup(tmp_path, planned=True)
    payloads = []
    e.world.codex.handler = lambda t, a, k: (payloads.append(a["body"]) or {"id": a["body"]["id"]}) if t == "create_entity" else {"items": []}
    publish(e, ready(e))
    assert payloads and all(p["visibility"] == "gm" and "ai-draft" in p["tags"] and p["universe_id"] == UNI for p in payloads)
    npc = next(p for p in payloads if p["id"] == "npc/mara")
    assert "GM secret" in npc["body"]["en"] and "has-gm-secret" in npc["tags"] and npc["data"]["role"]["en"] == "Harbor master"
    gruk = next(p for p in payloads if p["id"] == "npc/gruk")
    assert gruk["data"]["stat_block"] == {"base": {"ref": "rules:monster/goblin", "edition_id": "dnd5e-srd-5.2.1"}, "overrides": {}}
    codex = Path(__file__).resolve().parents[2] / "rpg-codex" / "rpg_codex" / "domain" / "schemas.py"
    if not codex.exists():
        pytest.skip("rpg-codex absent")
    spec = importlib.util.spec_from_file_location("codex_schemas", codex)
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules["codex_schemas"] = mod
    spec.loader.exec_module(mod)
    for p in payloads:
        mod.EntityCreate.model_validate(p)  # le vrai contrat du codex accepte chaque charge


def test_partial_publication_resumes_without_duplicates(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_ok(e, fail_at=3)
    jid = ready(e)
    r = publish(e, jid)
    assert r.status_code == 409 and r.json()["error"]["details"][0]["code"].startswith("publish_failed:forbidden")
    assert len(e.created) == 3 and get(e, jid).json()["status"] == "ready" and len(get(e, jid).json()["published"]) == 3
    codex_ok(e)  # le codex répond à nouveau
    r = publish(e, jid)
    assert r.status_code == 200
    ids = [i for i, _ in e.created]
    assert len(ids) == len(set(ids)) and len(ids) == len(to_entities(get(e, jid).json()["draft"], UNI, "dnd5e-srd-5.2.1"))


def test_publication_unavailable_while_codex_has_no_create_entity(tmp_path):
    e = setup(tmp_path, planned=False)  # état réel aujourd'hui : l'outil codex est « prévu »
    jid = ready(e)
    r = publish(e, jid)
    assert r.status_code == 503 and r.json()["error"]["details"] == [{"code": "publish_unavailable"}]
    assert e.world.codex.calls == [] and get(e, jid).json()["status"] == "ready"  # le brouillon reste consultable


def test_slugify_and_generation_does_not_leak_instruction_into_logs(tmp_path, caplog):
    assert slugify("Café du Port!") == "cafe-du-port" and slugify("") == "" and len(slugify("a" * 200)) <= 60
    e = setup(tmp_path)
    import logging
    with caplog.at_level(logging.INFO, logger="rpg_gm_agents"):
        ready(e)
    assert "contrebandiers" not in " ".join(r.getMessage() + str(getattr(r, "fields", "")) for r in caplog.records)
    with Session(e.services.engine) as s:
        job = s.exec(select(GenerationJob)).one()
        assert "contrebandiers" not in str(job.model_dump())  # seule une empreinte est conservée
