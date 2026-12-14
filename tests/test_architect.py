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
    base = {"key": key, "title": L(f"Scene {key}"), "objective": L("Do it"), "location_key": None, "npc_keys": [], "outcomes": [],
            "encounters": [], "clues": [], "gm_secret": None}
    base.update(kw)
    return base


def world_draft(**over):
    d = {"lore": {"key": "overview", "title": L("The Grey Coast", "La Côte grise"), "summary": L("Fog and smugglers.", "Brume."),
                  "body": L("Long ago...")},
         "locations": [{"key": "harbor", "name": L("Grey Harbor", "Port gris"), "description": L("A foggy harbor."), "terrain": L("coast"),
                        "gm_secret": L("A tunnel leads to the crypt.")},
                       {"key": "crypt", "name": L("Old Crypt"), "description": L("Damp stones."), "terrain": None, "gm_secret": None}],
         "factions": [{"key": "smugglers", "name": L("Smugglers"), "purpose": L("Profit"), "description": None,
                       "gm_secret": L("The harbor master is their leader.")}],
         "npcs": [{"key": "mara", "name": L("Mara"), "role": L("Harbor master"), "appearance": L("Tall"), "description": L("Stern but fair."),
                   "gm_secret": L("She works for the smugglers."), "base_monster": None, "faction_key": "smugglers", "home_location_key": "harbor"},
                  {"key": "gruk", "name": L("Gruk"), "role": L("Thug"), "appearance": None, "description": L("A brute."),
                   "gm_secret": None, "base_monster": "goblin", "faction_key": None, "home_location_key": None}],
         "scenario": {"key": "fog", "title": L("Fog over the coast"), "summary": L("Find the smugglers."), "premise": L("A ship vanished."),
                      "objectives": [L("Find the ship")], "starting_conditions": [L("Night")], "conclusions": [L("Smugglers caught")],
                      "acts": [{"key": "act1", "title": L("Arrival"), "objective": L("Reach the harbor"),
                                "scenes": [scene("s1", location_key="harbor", npc_keys=["mara"],
                                                 outcomes=[{"key": "talk", "text": L("She talks"), "next_scene_key": "s2"}]),
                                           scene("s2", location_key="crypt", npc_keys=["gruk"],
                                                 outcomes=[{"key": "back", "text": L("Back"), "next_scene_key": "s1"}],
                                                 encounters=[{"key": "ambush", "context": L("Goblins strike"), "base_monster": "goblin", "count": 3}],
                                                 clues=[{"key": "ledger", "text": L("A ledger"), "discovery": L("Search the desk"),
                                                         "target_keys": ["mara", "harbor"]}], gm_secret=L("The ledger is forged."))]}]}}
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
    e.updated = []

    def handler(tool, args, token):
        if tool == "update_entity":
            e.updated.append((args["entity_id"], args["patch"], token))
            return {"id": args["entity_id"], "revision": 2}
        if tool != "create_entity":
            return {"items": []}
        if fail_at is not None and len(e.created) == fail_at:
            return ToolResult(False, {"error": {"code": "forbidden"}}, "forbidden")
        e.created.append((args["entity"]["id"], token))
        return {"id": args["entity"]["id"], "revision": 1}
    e.world.codex.handler = handler


def publish(e, jid, who="mj", confirm=True, token="ok", h=None):
    headers = e.h(who, scope=GEN)
    h = h or get(e, jid, who).json().get("draft_hash") or "x" * 16
    if token == "ok":
        headers["X-Codex-Token"] = e.issuer.mint(sub=f"user/{who}", aud="rpg-codex", scope=("codex:write",), campaigns={CAMPAIGN: "gm"})
    elif token:
        headers["X-Codex-Token"] = token
    return e.client.post(f"/api/v1/generate/{jid}/publish", json={"confirm_reviewed": confirm, "draft_hash": h}, headers=headers)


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
    assert [c["tool"] for c in e.world.rules.calls] == ["get_entity", "get_entity"]  # PNJ + rencontre : monstres confirmés par rules
    scenes = d["scenario"]["acts"][0]["scenes"]
    assert scenes[0]["outcomes"][0]["next_scene_key"] == "s2" and scenes[1]["outcomes"][0]["next_scene_key"] == "s1"  # liens avant/arrière gardés
    assert j["draft_hash"] and len(j["draft_hash"]) == 16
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
    assert publish(e, jid, h="0" * 16).status_code == 409  # empreinte différente du brouillon relu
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
    sfx = "-" + jid.replace("-", "")[:6]  # ids propres au job : pas de collision entre générations
    ix = lambda k: ids.index(k + sfx)  # noqa: E731
    assert ids[0] == "lore/overview" + sfx and ix("location/harbor") < ix("scene/s1") and ix("npc/mara") < ix("scene/s1")
    assert ix("scenario/fog") < ix("act/act1") < ix("scene/s1") < ix("scene/s2")
    assert [u[0] for u in e.updated] == ["scene/s1" + sfx, "scene/s2" + sfx]  # liens posés après la création de toutes les scènes
    assert e.updated[0][1]["data"]["issues"][0]["next_scene_id"] == "scene/s2" + sfx and {u[2] for u in e.updated} == tokens
    assert publish(e, jid).status_code == 409  # déjà publié (statut)
    assert get(e, jid).json()["status"] == "published"


def test_published_entities_are_gm_only_drafts_matching_the_real_codex_schema(tmp_path):
    e = setup(tmp_path, planned=True)
    payloads, patches = [], []

    def handler(t, a, k):
        if t == "create_entity":
            payloads.append(a["entity"])
            return {"id": a["entity"]["id"], "revision": 1}
        if t == "update_entity":
            patches.append({"id": a["entity_id"], **a["patch"]})
            return {"id": a["entity_id"], "revision": 2}
        return {"items": []}

    e.world.codex.handler = handler
    jid = ready(e)
    assert publish(e, jid).status_code == 200
    assert payloads and all(p["visibility"] == "gm" and "ai-draft" in p["tags"] and p["universe_id"] == UNI for p in payloads)
    by_type = {}
    for p in payloads:
        by_type.setdefault(p["type"], []).append(p)
    npc = next(p for p in by_type["npc"] if p["id"].startswith("npc/mara"))
    assert "GM secret" not in json.dumps(npc) and "smugglers" not in json.dumps(npc["body"])  # le secret n'est JAMAIS dans l'entité PNJ
    secrets = [p for p in by_type["lore"] if "gm-secret" in p["tags"]]
    assert len(secrets) == 4  # lieu, faction, PNJ, scène : un secret = une entité `gm` séparée
    mara_secret = next(p for p in secrets if "secret_npc_mara" in p["id"])
    assert mara_secret["body"]["en"] == "She works for the smugglers." and mara_secret["visibility"] == "gm" and "Mara" in mara_secret["name"]["en"]
    assert not any("tunnel" in json.dumps(p) or "forged" in json.dumps(p) or "leader" in json.dumps(p) for p in payloads if p not in secrets)
    gruk = next(p for p in by_type["npc"] if p["id"].startswith("npc/gruk"))
    assert gruk["data"]["stat_block"] == {"base": {"ref": "rules:monster/goblin", "edition_id": "dnd5e-srd-5.2.1"}, "overrides": {}}
    scene1 = next(p for p in by_type["scene"] if p["id"].startswith("scene/s1"))
    assert all("next_scene_id" not in i for i in scene1["data"]["issues"])  # création sans lien (le codex refuse l'avenir)
    assert "encounter" in by_type and "clue" in by_type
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
    for body in patches:  # les mises à jour portent des données de scène valides pour le codex
        mod.SceneData.model_validate(body["data"])


def test_partial_publication_resumes_without_duplicates(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_ok(e, fail_at=3)
    jid = ready(e)
    r = publish(e, jid)
    assert r.status_code == 409 and r.json()["error"]["details"][0]["code"].startswith("publish_failed:forbidden")
    assert len(e.created) == 3 and get(e, jid).json()["status"] == "ready" and len(get(e, jid).json()["published"]) == 3
    assert e.client.put(f"/api/v1/generate/{jid}/draft", json=world_draft(), headers=e.h("mj", scope=GEN)).json()["error"]["details"] == [{"code": "draft_locked"}]
    codex_ok(e)  # le codex répond à nouveau
    r = publish(e, jid)
    assert r.status_code == 200
    ids = [i for i, _ in e.created]
    assert len(ids) == len(set(ids)) and len(ids) == len(to_entities(get(e, jid).json()["draft"], UNI, "dnd5e-srd-5.2.1", "x")[0])


def test_publication_unavailable_when_codex_lacks_create_entity(tmp_path):
    e = setup(tmp_path, planned=True)
    e.world.codex.handler = lambda tool, args, token: ToolResult(False, {"error": {"code": "tool_unavailable"}}, "tool_unavailable")
    jid = ready(e)
    r = publish(e, jid)
    assert r.status_code == 503 and r.json()["error"]["details"] == [{"code": "publish_unavailable"}]
    assert get(e, jid).json()["status"] == "ready"  # le brouillon reste consultable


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


# ---------- non-régression de la revue 09 ----------
def test_excluded_gm_can_no_longer_read_a_draft_with_its_secrets(tmp_path):
    e = setup(tmp_path)
    jid = ready(e)
    assert get(e, jid).status_code == 200
    e.membership.table[("user/mj", CAMPAIGN)] = None
    assert get(e, jid).status_code == 404
    e.membership.table[("user/mj", CAMPAIGN)] = "player"
    assert get(e, jid).status_code == 403


def test_lore_and_scenario_keys_are_always_valid_codex_slugs(tmp_path):
    from rpg_gm_agents.agents.architect import safe_key
    assert safe_key("abc-", "x") == "abc" and safe_key("-_-", "overview") == "overview" and safe_key("A" * 100, "x") == "a" * 60
    d = world_draft()
    d["lore"]["key"], d["scenario"]["key"] = "x" * 59 + "é-é", "---"
    e = setup(tmp_path)
    j = get(e, ready(e, d)).json()
    assert j["draft"]["lore"]["key"] and j["draft"]["scenario"]["key"] == "scenario"


def test_random_drafts_always_produce_payloads_the_real_codex_accepts(tmp_path):
    import asyncio
    import random
    import sys
    from rpg_gm_agents.agents.architect import WorldDraft, validate_draft
    from rpg_gm_agents.mcp_clients.registry import CallContext
    codex = Path(__file__).resolve().parents[2] / "rpg-codex" / "rpg_codex" / "domain" / "schemas.py"
    if not codex.exists():
        pytest.skip("rpg-codex absent")
    spec = importlib.util.spec_from_file_location("codex_schemas2", codex)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["codex_schemas2"] = mod
    spec.loader.exec_module(mod)
    e = setup(tmp_path)
    ctx = CallContext(view="gm", edition_id="dnd5e-srd-5.2.1", lang="en")
    rng = random.Random(7)
    junk = ["a", "A b", "x" * 80, "é-", "--", "a_b", "9", "", "ça va", "-lead", "trail-", "UPPER", "a" * 59 + "é-é", "mara", "s1", "harbor", "dup", "dup"]

    def key():
        return rng.choice(junk)

    def txt():
        return rng.choice([None, "ok", "A real sentence.", "x" * 3000, "see http://x.y", "<b>bold</b>", "plain text é", ""])

    def loc():
        return {"en": txt(), "fr": txt()}

    async def go():
        for _ in range(150):
            d = world_draft()
            d["lore"]["key"] = key()
            for x in d["locations"] + d["factions"] + d["npcs"]:
                x["key"], x["name"], x["gm_secret"] = key(), loc(), rng.choice([None, loc()])
            sc = d["scenario"]
            sc["key"] = key()
            for a in sc["acts"]:
                a["key"] = key()
                for s in a["scenes"]:
                    s["key"], s["location_key"], s["npc_keys"] = key(), key(), [key(), key()]
                    s["outcomes"] = [{"key": key(), "text": loc(), "next_scene_key": key()} for _ in range(rng.randint(0, 3))]
                    s["encounters"] = [{"key": key(), "context": loc(), "base_monster": rng.choice(["goblin", "x", ""]), "count": rng.choice([0, 3, 99])}]
                    s["clues"] = [{"key": key(), "text": loc(), "discovery": None, "target_keys": [key()]}]
            try:
                draft, _w = await validate_draft(WorldDraft.model_validate(d), lang="en", size="medium", edition="dnd5e-srd-5.2.1",
                                                 registry=e.services.registry, ctx=ctx)
            except Exception as exc:
                assert getattr(exc, "reason", "") == "empty_draft"
                continue
            entities, patches = to_entities(draft, UNI, "dnd5e-srd-5.2.1", "a1b2c3")
            ids = [i for i, _ in entities]
            assert len(ids) == len(set(ids))  # jamais deux entités avec le même id
            for _, payload in entities:
                mod.EntityCreate.model_validate(payload)
            for _, data in patches:
                mod.SceneData.model_validate(data)

    asyncio.run(go())


def test_concurrent_publish_is_serialized_and_cannot_publish_twice(tmp_path):
    import asyncio
    import httpx
    e = setup(tmp_path, planned=True)
    inner = None
    codex_ok(e)
    inner = e.world.codex.handler

    async def slow(t, a, k):
        await asyncio.sleep(0.01)
        return inner(t, a, k)

    e.world.codex.handler = slow
    jid = ready(e)
    h = get(e, jid).json()["draft_hash"]
    tok = e.issuer.mint(sub="user/mj", aud="rpg-codex", scope=("codex:write",), campaigns={CAMPAIGN: "gm"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url="http://testserver") as c:
            hd = {**e.h("mj", scope=GEN), "X-Codex-Token": tok}
            return await asyncio.gather(*[c.post(f"/api/v1/generate/{jid}/publish", json={"confirm_reviewed": True, "draft_hash": h}, headers=hd)
                                          for _ in range(3)])

    rs = asyncio.run(go())
    assert sorted(r.status_code for r in rs) == [200, 409, 409]
    assert len({i for i, _ in e.created}) == len(e.created)  # pas de doublon
    assert {r.json()["error"]["details"][0]["code"] for r in rs if r.status_code == 409} <= {"publish_in_progress", "draft_not_publishable"}


def test_lost_acknowledgement_is_recovered_on_retry(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_ok(e)
    inner = e.world.codex.handler
    state = {"first": True}

    def flaky(t, a, k):
        if t == "create_entity" and a["entity"]["type"] == "location" and state["first"]:
            state["first"] = False
            inner(t, a, k)  # créé côté codex...
            return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")  # ...mais accusé perdu
        if t == "create_entity" and a["entity"]["id"] in {i for i, _ in e.created}:
            return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
        return inner(t, a, k)

    e.world.codex.handler = flaky
    jid = ready(e)
    assert publish(e, jid).status_code == 409  # interrompu
    r = publish(e, jid)
    assert r.status_code == 200 and len({i for i, _ in e.created}) == len(e.created)  # le conflit sur SON id vaut « déjà créé »


def test_publication_is_bound_to_the_reviewed_hash_and_drafts_lock_after_start(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_ok(e)
    jid = ready(e)
    h1 = get(e, jid).json()["draft_hash"]
    edited = world_draft()
    edited["npcs"][0]["name"] = L("Maren")
    h2 = e.client.put(f"/api/v1/generate/{jid}/draft", json=edited, headers=e.h("mj", scope=GEN)).json()["draft_hash"]
    assert h1 != h2
    r = publish(e, jid, h=h1)  # l'humain avait relu l'ancienne version : refus
    assert r.status_code == 409 and r.json()["error"]["details"] == [{"code": "draft_changed"}]
    assert publish(e, jid, h=h2).status_code == 200
    assert e.client.put(f"/api/v1/generate/{jid}/draft", json=edited, headers=e.h("mj", scope=GEN)).status_code == 409


def test_edit_limits_and_size_cap(tmp_path):
    e = setup(tmp_path, settings_over={"architect_max_edits": 2})
    jid = ready(e)
    for _ in range(2):
        assert e.client.put(f"/api/v1/generate/{jid}/draft", json=world_draft(), headers=e.h("mj", scope=GEN)).status_code == 200
    r = e.client.put(f"/api/v1/generate/{jid}/draft", json=world_draft(), headers=e.h("mj", scope=GEN))
    assert r.status_code == 429 and r.json()["error"]["details"] == [{"code": "too_many_edits"}]
    e2 = setup(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path)
    jid2 = ready(e2)
    huge = world_draft()
    huge["lore"]["body"] = L("x" * 200_000)
    r = e2.client.put(f"/api/v1/generate/{jid2}/draft", json=huge, headers=e2.h("mj", scope=GEN))
    assert r.status_code == 422 and r.json()["error"]["details"] == [{"code": "draft_too_large"}]


def test_per_user_daily_limit(tmp_path):
    e = setup(tmp_path, settings_over={"architect_max_per_day_per_user": 1})
    ready(e)
    assert gen(e).status_code == 429


def test_interrupted_jobs_are_recovered_at_startup(tmp_path):
    from rpg_gm_agents.services import _recover_jobs
    e = setup(tmp_path)
    with Session(e.services.engine) as s:
        for st in ("running", "running", "publishing"):
            s.add(GenerationJob(created_by="user/mj", campaign_ref=CAMPAIGN, universe_ref=UNI, edition_id="e", instruction_hash="h", status=st,
                                draft={"a": 1}))
        s.commit()
    assert gen(e).status_code == 429  # deux « running » orphelins bloquent (limite 2 simultanées)
    _recover_jobs(e.services.engine)
    with Session(e.services.engine) as s:
        rows = s.exec(select(GenerationJob)).all()
        assert sorted((r.status, r.error_code) for r in rows if r.draft == {"a": 1}) == [("failed", "interrupted")] * 2 + [("ready", None)]


@pytest.mark.parametrize("bad", ['<img src="//evil.example/x.png">', "<a href=ftp://evil>x</a>", "go to www.evil.example",
                                 "vbscript:msgbox", "ｈｔｔｐ：／／evil.example", "&#60;script&#62;", "&lt;b&gt;", "javascript:alert(1)",
                                 "onload=alert(1)", "a\x00b"])
def test_text_sanitization_rejects_active_content(tmp_path, bad):
    from rpg_gm_agents.agents.architect import Loc, _loc
    w = []
    assert _loc(Loc(en=bad), "en", "x", w) is None and w, bad
    assert _loc(Loc(en="A calm harbor, dawn - fog."), "en", "x", []) == {"en": "A calm harbor, dawn - fog.", "fr": None}


def test_rules_unavailable_is_distinct_from_unknown_monster(tmp_path):
    e = setup(tmp_path)
    inner = e.world.rules.handler
    e.world.rules.handler = lambda t, a, k: ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
    j = get(e, ready(e)).json()
    assert any(w["code"] == "rules_unavailable" for w in j["warnings"]) and not any(w["code"] == "unknown_monster" for w in j["warnings"])
    assert j["status"] == "ready"  # le brouillon est produit quand même


def test_coherence_warnings(tmp_path):
    d = world_draft()
    d["npcs"].append({"key": "orphan", "name": L("Orphan"), "role": L("x"), "appearance": None, "description": L("d"), "gm_secret": None,
                      "base_monster": None, "faction_key": "ghost", "home_location_key": None})
    d["scenario"]["acts"][0]["scenes"][0]["outcomes"] = []
    e = setup(tmp_path)
    codes = {(w["code"], w["where"]) for w in get(e, ready(e, d)).json()["warnings"]}
    assert ("unused_npc", "npcs.orphan") in codes and ("scene_without_outcome", "scenes.s1") in codes
    assert ("dangling_reference", "npcs.orphan") in codes


def test_secret_without_clue_warning_and_lost_patch_acknowledgement(tmp_path):
    d = world_draft()
    d["scenario"]["acts"][0]["scenes"][1]["clues"] = []  # plus aucun indice ne vise Mara ni le port
    e = setup(tmp_path, planned=True)
    codes = {(w["code"], w["where"]) for w in get(e, ready(e, d)).json()["warnings"]}
    assert ("secret_without_clue", "npcs.mara") in codes and ("secret_without_clue", "locations.harbor") in codes
    e2 = setup(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, planned=True)
    codex_ok(e2)
    inner = e2.world.codex.handler
    e2.world.codex.handler = lambda t_, a, k: (ToolResult(False, {"error": {"code": "version_conflict"}}, "version_conflict")
                                                if t_ == "update_entity" else inner(t_, a, k))
    jid = ready(e2)
    assert publish(e2, jid).status_code == 200  # conflit de version sur un lien déjà posé : traité comme appliqué


# ---------- YVE-120 R-5 : prêts-à-jouer du scénario, portraits à la publication ----------
def pregen(key, cls="fighter", species="dwarf", background="soldier", **over):
    return {"key": key, "name": L(key.title()), "summary": L(f"{key} wants the ship back"), "class_ref": cls, "species_ref": species,
            "background_ref": background, "portrait_prompt": f"A {species} {cls} on a foggy pier", **over}


def pregen_draft(*pregens):
    d = world_draft()
    d["scenario"]["pregens"] = list(pregens) or [pregen("brann"), pregen("ilyane", "class/wizard", "elf", "sage"),
                                                 pregen("tobi", "rogue", "halfling", "criminal")]
    return d


def codex_schemas():
    import sys
    codex = Path(__file__).resolve().parents[2] / "rpg-codex" / "rpg_codex" / "domain" / "schemas.py"
    if not codex.exists():
        pytest.skip("rpg-codex absent")
    spec = importlib.util.spec_from_file_location("codex_schemas_pregens", codex)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["codex_schemas_pregens"] = mod
    spec.loader.exec_module(mod)
    if "pregens" not in mod.ScenarioData.model_fields:
        pytest.skip("rpg-codex sans data.pregens")
    return mod


def media(e, *, done=(), fail=(), reject=(), delay=0.0):
    """rpg-media factice : job « queued », puis `done` (asset) / `failed` au premier get_job selon le prompt ; sinon reste en file."""
    e.portrait_jobs = {}

    async def handler(tool, args, token):
        import asyncio
        if tool == "generate_image":
            prompt = args["body"]["image"]["prompt"]
            assert args["body"]["image"]["type"] == "portrait" and token == "T"  # jeton du service, jamais celui de l'humain
            if any(k in prompt for k in reject):
                return ToolResult(False, {"error": {"code": "forbidden"}}, "forbidden")
            ident = str(uuid.uuid4())
            e.portrait_jobs[ident] = prompt
            return {"id": f"job/{ident}", "status": "queued", "asset_ids": []}
        if tool == "get_job":
            await asyncio.sleep(delay)
            prompt = e.portrait_jobs[args["ident"]]
            if any(k in prompt for k in done):
                return {"id": f"job/{args['ident']}", "status": "done", "asset_ids": [f"asset/{uuid.uuid5(uuid.NAMESPACE_URL, prompt)}"]}
            if any(k in prompt for k in fail):
                return {"id": f"job/{args['ident']}", "status": "failed", "asset_ids": [], "error_code": "free_only"}
            return {"id": f"job/{args['ident']}", "status": "queued", "asset_ids": []}
        return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
    e.world.media.handler = handler


def scenario_payload(e):
    return next(p for p in e.payloads if p["type"] == "scenario")


def codex_capture(e):
    e.payloads = []

    def handler(t, a, k):
        if t == "create_entity":
            e.payloads.append(a["entity"])
            e.created.append((a["entity"]["id"], k))
            return {"id": a["entity"]["id"], "revision": 1}
        if t == "update_entity":
            return {"id": a["entity_id"], "revision": 2}
        return {"items": []}
    e.world.codex.handler = handler


def test_draft_pregens_are_checked_against_the_rules_catalogue(tmp_path):
    e = setup(tmp_path)
    d = pregen_draft(pregen("brann"), pregen("ghost", cls="necromancer"), pregen("ilyane", "class/wizard", "elf", "sage", portrait_prompt="see http://x.y"),
                     pregen("brann"), pregen("tobi", "rogue", "halfling", "criminal"), pregen("mira", "cleric", "human", "acolyte"),
                     pregen("extra", "cleric", "human", "acolyte"))
    j = get(e, ready(e, d)).json()
    pregens = j["draft"]["scenario"]["pregens"]
    assert [p["key"] for p in pregens] == ["brann", "ilyane", "tobi"]  # 4 clés au plus retenues, dont une rejetée (classe inconnue)
    assert pregens[0] == {"key": "brann", "name": L("Brann"), "summary": L("brann wants the ship back"), "class_ref": "class/fighter",
                          "species_ref": "species/dwarf", "background_ref": "background/soldier", "portrait_prompt": "A dwarf fighter on a foggy pier"}
    assert pregens[1]["class_ref"] == "class/wizard" and pregens[1]["portrait_prompt"] is None  # URL refusée
    codes = [(w["code"], w["where"]) for w in j["warnings"]]
    assert ("unknown_rules_option", "pregens.ghost.class_ref") in codes and ("pregen_rejected", "pregens.ghost") in codes
    assert ("duplicate_key", "pregens.brann") in codes and ("over_limit", "pregens.mira") in codes
    assert ("text_rejected", "pregens.ilyane.portrait_prompt") in codes
    checked = [(c["arguments"]["type"], c["arguments"]["slug_or_name"]) for c in e.world.rules.calls if c["arguments"]["type"] != "monster"]
    assert ("class", "necromancer") in checked and ("background", "criminal") in checked  # confirmés par rules, pas crus sur parole
    e.world.rules.handler = lambda t, a, k: ToolResult(False, {"error": {"code": "tool_unavailable"}}, "tool_unavailable")
    j = get(e, ready(e, pregen_draft())).json()
    assert j["draft"]["scenario"]["pregens"] == [] and any(w["code"] == "rules_unavailable" for w in j["warnings"])


def test_human_can_edit_the_pregens_of_the_draft(tmp_path):
    e = setup(tmp_path)
    jid = ready(e)
    assert get(e, jid).json()["draft"]["scenario"]["pregens"] == []  # brouillon sans prêts-à-jouer : liste vide
    edited = get(e, jid).json()["draft"]
    edited["scenario"]["pregens"] = [pregen("brann"), pregen("tobi", "rogue", "halfling", "criminal")]
    r = e.client.put(f"/api/v1/generate/{jid}/draft", json=edited, headers=e.h("mj", scope=GEN))
    assert r.status_code == 200 and [p["key"] for p in r.json()["draft"]["scenario"]["pregens"]] == ["brann", "tobi"]
    again = r.json()["draft"]  # le brouillon normalisé se renvoie tel quel (refs déjà préfixées)
    r = e.client.put(f"/api/v1/generate/{jid}/draft", json=again, headers=e.h("mj", scope=GEN))
    assert r.status_code == 200 and r.json()["draft"]["scenario"]["pregens"] == again["scenario"]["pregens"]


def test_publish_requests_portraits_and_writes_pregens_into_the_scenario(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_capture(e)
    media(e, done=("dwarf", "elf"), fail=("halfling",))
    jid = ready(e, pregen_draft())
    r = publish(e, jid)
    assert r.status_code == 200, r.text
    pregens = scenario_payload(e)["data"]["pregens"]
    assert [p["id"] for p in pregens] == ["brann", "ilyane", "tobi"]
    assets = {p["id"]: p.get("portrait_asset") for p in pregens}
    assert assets["brann"].startswith("media:asset/") and assets["ilyane"].startswith("media:asset/") and assets["tobi"] is None
    assert r.json()["portraits"] == assets and not any(i.startswith("portrait:") for i in r.json()["created"])
    assert pregens[0]["class_ref"] == "class/fighter" and pregens[0]["name"] == L("Brann") and pregens[0]["portrait_prompt"]
    images = [c for c in e.world.media.calls if c["tool"] == "generate_image"]
    assert len(images) == 3 and all(c["arguments"]["body"]["campaign_ref"] == CAMPAIGN for c in images)
    assert all(c["arguments"]["body"]["image"]["width"] == 1024 for c in images)
    mod = codex_schemas()
    mod.EntityCreate.model_validate(scenario_payload(e))  # le vrai contrat du codex accepte les prêts-à-jouer


def test_portrait_failures_never_fail_the_publication(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_capture(e)
    media(e, reject=("dwarf",), fail=("elf", "halfling"))
    jid = ready(e, pregen_draft())
    r = publish(e, jid)
    assert r.status_code == 200 and get(e, jid).json()["status"] == "published"
    assert all("portrait_asset" not in p for p in scenario_payload(e)["data"]["pregens"])
    assert r.json()["portraits"] == {"brann": None, "ilyane": None, "tobi": None}
    e2 = setup(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, planned=True)
    codex_capture(e2)
    e2.world.media.handler = lambda t, a, k: ToolResult(False, {"error": {"code": "tool_unavailable"}}, "tool_unavailable")
    jid = ready(e2, pregen_draft())
    assert publish(e2, jid).status_code == 200 and len(scenario_payload(e2)["data"]["pregens"]) == 3


def test_portrait_wait_is_bounded_in_attempts_and_time(tmp_path):
    import time
    e = setup(tmp_path, planned=True, settings_over={"architect_portrait_delays": (0.0, 0.0, 0.0)})
    codex_capture(e)
    media(e)  # jobs jamais terminés
    jid = ready(e, pregen_draft())
    assert publish(e, jid).status_code == 200
    polls = [c for c in e.world.media.calls if c["tool"] == "get_job"]
    assert len(polls) == 9  # 3 tentatives par portrait, pas une de plus
    assert all("portrait_asset" not in p for p in scenario_payload(e)["data"]["pregens"])
    e2 = setup(tmp_path / "t" if (tmp_path / "t").mkdir() is None else tmp_path, planned=True,
               settings_over={"architect_portrait_delays": (0.0, 5.0, 5.0), "architect_portrait_timeout": 0.3})
    codex_capture(e2)
    media(e2, done=("dwarf", "elf", "halfling"), delay=10.0)  # rpg-media qui ne répond plus
    jid = ready(e2, pregen_draft())
    start = time.monotonic()
    r = publish(e2, jid)
    assert r.status_code == 200 and time.monotonic() - start < 3
    assert r.json()["portraits"] == {"brann": None, "ilyane": None, "tobi": None}
    assert len(scenario_payload(e2)["data"]["pregens"]) == 3


def images(e):
    return len([c for c in e.world.media.calls if c["tool"] == "generate_image"])


def test_portraits_are_requested_only_once_the_earlier_writes_succeeded(tmp_path):
    e = setup(tmp_path, planned=True)
    codex_ok(e, fail_at=1)  # codex refuse dès la 2e entité, bien avant le scénario
    media(e, done=("dwarf", "elf", "halfling"))
    jid = ready(e, pregen_draft())
    assert publish(e, jid).status_code == 409 and images(e) == 0  # aucune image facturée pour une publication refusée tôt
    calls = {"n": 0}

    def scenario_fails_once(t, a, k):  # le scénario lui-même est refusé une fois, après la demande des portraits
        if t == "create_entity" and a["entity"]["type"] == "scenario" and not calls["n"]:
            calls["n"] = 1
            return ToolResult(False, {"error": {"code": "forbidden"}}, "forbidden")
        if t == "create_entity":
            e.created.append((a["entity"]["id"], k))
            return {"id": a["entity"]["id"], "revision": 1}
        return {"id": a.get("entity_id"), "revision": 2} if t == "update_entity" else {"items": []}
    e.world.codex.handler = scenario_fails_once
    assert publish(e, jid).status_code == 409 and images(e) == 3
    codex_capture(e)
    assert publish(e, jid).status_code == 200
    assert images(e) == 3  # portraits repris de la progression, jamais redemandés
    assert all(p["portrait_asset"].startswith("media:asset/") for p in scenario_payload(e)["data"]["pregens"])


class Boom(BaseException):
    pass


@pytest.mark.parametrize("exc", [Boom, __import__("asyncio").CancelledError])
def test_interrupted_publication_is_never_recorded_as_published(tmp_path, exc):
    e = setup(tmp_path, planned=True)
    jid = ready(e, pregen_draft())

    def interrupted(t, a, k):
        if t == "create_entity" and len(e.created) == 2:
            raise exc()
        if t == "create_entity":
            e.created.append((a["entity"]["id"], k))
            return {"id": a["entity"]["id"], "revision": 1}
        return {"items": []}
    e.world.codex.handler = interrupted
    token = e.issuer.mint(sub="user/mj", aud="rpg-codex", scope=("codex:write",), campaigns={CAMPAIGN: "gm"})
    h = get(e, jid).json()["draft_hash"]

    async def go():
        try:
            await e.services.architect.publish(jid, "user/mj", token, h)
        except exc:
            return "raised"
    assert e.client.portal.call(go) == "raised"  # l'interruption remonte
    j = get(e, jid).json()
    assert j["status"] == "ready" and len(j["published"]) == 2  # pas « published » : la reprise reste possible
    codex_capture(e)
    assert publish(e, jid).status_code == 200 and get(e, jid).json()["status"] == "published"
    ids = [i for i, _ in e.created]
    assert len(ids) == len(set(ids))


def test_portrait_timeout_logs_the_abandoned_media_jobs(tmp_path):
    from tests.test_api_conventions import capture
    e = setup(tmp_path, planned=True, settings_over={"architect_portrait_delays": (0.0, 0.0)})
    codex_capture(e)
    media(e)  # jobs jamais terminés
    jid = ready(e, pregen_draft())
    lines = capture(lambda: publish(e, jid))
    abandoned = [l for l in lines if l["event"] == "architect.portrait_abandoned"]
    assert len(abandoned) == 1 and abandoned[0]["message"] == "Architect portrait jobs abandoned after the bounded wait"
    assert sorted(abandoned[0]["job_ids"]) == sorted(f"job/{i}" for i in e.portrait_jobs)
    assert not any("foggy pier" in json.dumps(l) for l in lines)  # jamais le prompt
