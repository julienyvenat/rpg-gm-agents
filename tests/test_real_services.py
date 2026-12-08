"""Tour IA complet contre les VRAIS serveurs MCP frères (rules, characters, codex, media) et le VRAI hub (jetons).

Seul le modèle de langage est scripté (fournisseur `fake`) ; le monde est réel : processus séparés, bases temporaires,
jetons émis par le hub. Ignoré proprement si les sources, venv ou dépendances des frères manquent. Voir docs/integration.md.
"""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlmodel import Session, select

from rpg_gm_agents import harness
from rpg_gm_agents.db import GameSession, MediaRequest, TurnEvent
from rpg_gm_agents.errors import UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import HttpMcpBackend
from tests.support.real_stack import EDITION, Stack, StackUnavailable, missing_reason

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(missing_reason() is not None, reason=missing_reason() or "")
SECRET = "GM_SECRET"


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    s = Stack(tmp_path_factory.mktemp("stack"))
    try:
        s.start()
    except StackUnavailable as exc:
        pytest.skip(str(exc))
    except Exception as exc:  # noqa: BLE001 - la pile échoue : on joint les journaux des services
        logs = "\n".join(f"--- {n}\n{s.log_tail(n)}" for n in s.logs)
        pytest.fail(f"pile de services réels non démarrée : {exc}\n{logs}")
    yield s
    s.stop()


def real_env(s: Stack, db: Path) -> dict[str, str]:
    return {"RULES_MCP_URL": s.urls["rules"] + "/mcp", "CHARACTERS_MCP_URL": s.urls["characters"] + "/mcp",
            "CODEX_MCP_URL": s.urls["codex"] + "/mcp", "MEDIA_MCP_URL": s.urls["media"] + "/mcp",
            "GM_AGENTS_HUB_URL": s.hub["origin"], "GM_AGENTS_HUB_SECRET": s.hub["secret"], "LLM_PROVIDER": "fake",
            "GM_AGENTS_ENV": "dev", "GM_AGENTS_MEDIA": "images", "GM_AGENTS_MEDIA_MIN_TURNS": "1",
            "MEDIA_IMAGE_PROVIDER": "fake-image", "GM_AGENTS_DATABASE_URL": "sqlite:///" + str(db)}


def calls(*items):
    return {"tool_calls": [{"tool": n, "arguments": a} for n, a in items]}


def effect(kind, target_kind, target, ref, **kw):
    return {"kind": kind, "target_kind": target_kind, "target": target, "roll_ids": kw.get("roll_ids", []), "fraction": "full",
            "damage_type": kw.get("damage_type"), "pool": kw.get("pool"), "level": kw.get("level"), "condition": None,
            "rule_refs": [ref], "note": ""}


def script_for(s: Stack) -> dict:
    ch, pc = s.seed["character_id"], "{{pc0}}"
    bh, ph = "rules:spell/burning-hands", "rules:magic_item/potions-of-healing"
    return {
        "campaign_ref": s.hub["campaign_id"], "universe_ref": s.seed["universe"], "edition_id": EDITION, "lang": "en",
        "seed": "real-services-1", "characters": [{"name": "Elarion", "ref": "characters:character/" + ch}],
        "turns": [{"actor": 0, "text": "I cast Burning Hands at the goblin."},
                  {"actor": 0, "text": "I drink a potion of healing."},
                  {"actor": 0, "text": "How many hit points do I have left?"},
                  {"actor": 0, "text": "I look around the tavern.", "mode": "human_gm"}],
        "llm": [
            # tour 1 : sort à emplacement (arbitrage + effets + narration + image)
            {"intent": "action", "summary": "casts burning hands", "target": "goblin", "action_type": "cast"},
            calls(("get_entity", {"type": "spell", "slug_or_name": "burning-hands"}),
                  ("roll_dice", {"expression": "1d20+2", "reason": "Goblin DEX save"}),
                  ("roll_dice", {"expression": "3d6", "reason": "burning hands fire damage"})),
            "done",
            {"action_type": "cast", "mechanical": True, "success": True, "summary": "The goblin is burned",
             "roll_ids": ["r0", "r1"], "rule_refs": [bh], "refusal": None,
             "effects": [effect("spend_slot", "pc", pc, bh, pool="spellcasting", level=1),
                         effect("damage", "npc", "Goblin", bh, roll_ids=["r1"], damage_type="fire")]},
            calls(("get_location", {"location_id": "location/rusty-flagon"}),
                  ("get_location", {"location_id": "location/hidden-vault"}), ("search_lore", {"q": "tavern"})),
            "Flames wash over the goblin in the Rusty Flagon.",
            {"decision": "generate", "reason": "new scene"},
            {"prompt": "a harbor tavern lit by flames", "style_id": "style/fantasy"},
            # tour 2 : potion (soin appliqué sur la vraie fiche)
            {"intent": "action", "summary": "drinks a potion", "target": None, "action_type": "use_item"},
            calls(("get_entity", {"type": "magic_item", "slug_or_name": "potions-of-healing"}),
                  ("roll_dice", {"expression": "2d4+2", "reason": "potion of healing"})),
            "done",
            {"action_type": "use_item", "mechanical": True, "success": True, "summary": "Heals", "roll_ids": ["r0"],
             "rule_refs": [ph], "refusal": None, "effects": [effect("heal", "pc", pc, ph, roll_ids=["r0"])]},
            "Elarion gulps the red potion and color returns to her cheeks.",
            {"decision": "ignore", "reason": "no new visual moment"},
            # tour 3 : question hors personnage (état lu sur la vraie fiche)
            {"intent": "system", "summary": "asks hp", "target": None, "action_type": "question"},
            "You are at full health.",
            # tour 4 : MJ humain (vue MJ) : le narrateur lit le vrai codex, secrets compris
            {"intent": "roleplay", "summary": "looks around", "target": None, "action_type": "dialogue"},
            calls(("get_location", {"location_id": "location/rusty-flagon"}),
                  ("get_location", {"location_id": "location/hidden-vault"}), ("search_lore", {"q": "tavern"})),
            "The tavern is quiet; the cellar door looks suspicious.",
        ]}


def provider_requests(svc):
    return svc.llm.provider.requests


def tool_messages(provider, name):
    seen, out = set(), []
    for req in provider.requests:
        for m in req.messages:
            if m.role == "tool" and m.name == name and (m.tool_call_id, m.content) not in seen:
                seen.add((m.tool_call_id, m.content))
                out.append(m.content or "")
    return out


def test_full_ai_turn_against_real_mcp_servers(stack, tmp_path, monkeypatch):
    s, script = stack, script_for(stack)
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", "sqlite:///" + str(tmp_path / "gm.sqlite"))
    env = real_env(s, tmp_path / "gm.sqlite")
    svc, ids, names = harness.real_services(script, env)
    chars = HttpMcpBackend(s.urls["characters"] + "/mcp")

    async def sheet(audience_token=None):
        tok = audience_token or await svc.tokens.token("rpg-characters", ["characters:read"])
        r = await chars.call("get_character", {"ident": ids[0]}, token=tok, request_id=str(uuid.uuid4()))
        assert r.ok, r
        return r.data

    async def scenario():
        before = await sheet()
        transcript = await harness.play_script(script, svc, ids, names)
        after = await sheet()
        media = []
        for _ in range(40):  # le worker de media traite le job en tâche de fond
            with Session(svc.engine) as ses:
                media = [e.data for e in ses.exec(select(TurnEvent)) if e.event == "media.requested"]
            if media:
                tok = await svc.tokens.token("rpg-media", ["media:read"])
                job = await HttpMcpBackend(s.urls["media"] + "/mcp").call(
                    "get_job", {"ident": media[0]["job_id"].split("/")[-1]}, token=tok, request_id=str(uuid.uuid4()))
                if job.ok and job.data.get("status") in ("done", "failed"):
                    break
            await asyncio.sleep(0.25)
        # le suivi de fond règle la ligne : on attend sa fin (condition, pas durée) puis l'état final, borné
        for _ in range(40):
            await svc.turns.media.drain_watchers()
            with Session(svc.engine) as ses:
                if ses.exec(select(MediaRequest).order_by(MediaRequest.id)).first().status != "queued":
                    break
            await asyncio.sleep(0.25)
        return before, transcript, after, media, job

    before, transcript, after, media, job = asyncio.run(scenario())
    # référence univers au format du hub (`codex:universe/aria`) : stockée telle quelle, le codex réel l'a lue en forme locale
    assert script["universe_ref"] == "codex:universe/aria"
    with Session(svc.engine) as ses:
        assert {g.universe_ref for g in ses.exec(select(GameSession))} == {"codex:universe/aria"}
    evs = [[(e["event"], e["data"]) for e in t["events"]] for t in transcript]
    kinds = [[k for k, _ in t] for t in evs]

    # tour 1 : intention -> arbitrage (jets réels, règle citée avec licence) -> effets -> narration
    assert kinds[0] == ["turn.started", "intent", "roll", "roll", "rule.cited", "effect.proposed", "effect.proposed",
                        "effect.applied", "narration", "turn.completed"], kinds[0]
    cited = next(d for k, d in evs[0] if k == "rule.cited")
    assert cited["ref"] == "rules:spell/burning-hands" and cited["edition_id"] == EDITION and cited["license"] == "CC-BY-4.0"
    assert "System Reference Document" in cited["attribution"]
    rolls = [d for k, d in evs[0] if k == "roll"]
    assert [r["reason"] for r in rolls] == ["Goblin DEX save", "burning hands fire damage"]
    npc_damage = next(d for k, d in evs[0] if k == "effect.proposed" and d["kind"] == "damage")
    assert npc_damage["applicable"] is False and npc_damage["params"]["amount"] == rolls[1]["total"]  # PNJ : non appliqué

    # effets appliqués sur la VRAIE fiche : un emplacement de niveau 1 dépensé, versions consécutives
    assert before["state"]["spell_slots"][0] == 2 and after["state"]["spell_slots"][0] == 1
    applied = [d for t in evs[:2] for k, d in t if k == "effect.applied"]
    assert [a["kind"] for a in applied] == ["spend_slot", "heal"]
    assert applied[0]["receipt"]["version"] == before["version"] + 1 and applied[1]["receipt"]["version"] == before["version"] + 2
    healed = next(d for k, d in evs[1] if k == "effect.proposed")["params"]["amount"]
    hp_max = before["derived"]["hit_points"]  # la vraie fiche ne publie ni hp_max ni CA ni modificateurs
    assert before["state"]["hp_current"] == s.seed["hp_after_seed"] < hp_max
    assert after["state"]["hp_current"] == applied[1]["receipt"]["hp_current"] == min(hp_max, s.seed["hp_after_seed"] + healed)

    # la vraie fiche est trop grosse pour l'arbitre telle quelle : il en reçoit l'essentiel (caractéristiques, sorts…)
    prompt = next(m.content for r in provider_requests(svc) for m in r.messages if "Acting character" in (m.content or ""))
    assert '"abilities"' in prompt and "class/wizard" in prompt and "provenance" not in prompt

    # tour 3 : question système sans arbitrage ; tour 4 : MJ humain, aucun effet appliqué, vue MJ
    assert kinds[2] == ["turn.started", "intent", "narration", "turn.completed"]
    assert "effect.applied" not in kinds[3] and ("narration", "gm") == next(
        (k, d["visibility"]) for k, d in evs[3] if k == "narration")
    assert all(d["visibility"] == "all" for t in evs[:3] for k, d in t if k == "narration")

    # lecture codex : vue joueur (hub) = refus explicite, jamais de secret ; vue MJ = vrai lore, secret compris
    provider = svc.llm.provider
    lore = tool_messages(provider, "get_location")
    assert len(lore) == 4  # (rusty-flagon, hidden-vault) x (tour 1 joueur, tour 4 MJ)
    assert [("player_view_unavailable" in m) for m in lore if "Rusty Flagon" not in m and SECRET not in m] == [True, True]
    gm_reads = [m for m in lore if "Rusty Flagon" in m or SECRET in m]
    assert any("Rusty Flagon" in m for m in gm_reads) and any(SECRET in m for m in gm_reads)
    assert not [m for m in tool_messages(provider, "search_lore")[:1] if SECRET in m]
    first_turn_requests = [json.dumps([m.content for m in r.messages]) for r in provider.requests[:9]]
    assert not any(SECRET in r for r in first_turn_requests)  # rien de secret n'atteint le modèle en vue joueur
    searched = [m for m in tool_messages(provider, "search_lore") if "Rusty" in m]
    assert searched  # l'index du vrai codex répond en vue MJ

    # média : décision du directeur, job réel chez rpg-media, traité par son worker
    assert media and media[0]["kind"] == "image" and media[0]["job_id"].startswith("job/")
    assert job.ok and job.data["status"] == "done" and job.data["asset_ids"], job
    with Session(svc.engine) as ses:
        assert [m.status for m in ses.exec(select(MediaRequest).order_by(MediaRequest.id))] == ["done", "skipped"]  # job réel terminé -> ligne réglée par le suivi (point 12)

    # traces : chaque service réel a été appelé avec succès (jeton du hub par audience) ; échecs attendus = vue joueur codex
    seen = {(t.service, t.tool) for t in svc.registry.traces if t.ok}
    assert {("rules", "get_entity"), ("characters", "get_character"), ("characters", "spend_slot"), ("characters", "heal"),
            ("codex", "get_location"), ("codex", "search_lore"), ("media", "list_styles"), ("media", "generate_image")} <= seen
    assert {(t.tool, t.error_code) for t in svc.registry.traces if not t.ok} == {
        ("get_location", "player_view_unavailable"), ("search_lore", "player_view_unavailable")}


def test_real_servers_refuse_missing_or_wrong_audience_tokens(stack, tmp_path):
    s = stack
    env = real_env(s, tmp_path / "gm.sqlite")
    svc, _, _ = harness.real_services({"characters": [{"ref": "characters:character/" + s.seed["character_id"]}],
                                       "turns": []}, env)
    ident = s.seed["character_id"]

    async def go():
        wrong = await svc.tokens.token("rpg-rules", ["rules:read"])  # jeton valide, mauvaise audience
        out = {}
        for name, svc_name, tool, args in (("characters", "characters", "get_character", {"ident": ident}),
                                           ("media", "media", "list_styles", {"type": "scene"}),
                                           ("codex", "codex", "get_location", {"universe_id": "universe/aria", "location_id": "location/rusty-flagon",
                                                                                "campaign_ref": s.hub["campaign_id"]})):
            for label, tok in (("none", None), ("wrong_audience", wrong), ("garbage", "not.a.jwt")):
                try:
                    r = await HttpMcpBackend(s.urls[svc_name] + "/mcp").call(tool, args, token=tok, request_id=str(uuid.uuid4()))
                    out[(name, label)] = (r.ok, r.error_code)
                except UpstreamUnavailable as exc:
                    out[(name, label)] = (False, exc.reason)
        return out

    out = asyncio.run(go())
    assert all(ok is False and code in ("unauthorized", "upstream_unauthorized") for ok, code in out.values()), out


def test_cli_play_runs_against_real_servers(stack, tmp_path):
    """`rpg-gm-agents play` (harness.run_real) sur le monde réel : une question système, lue sur la vraie fiche."""
    s = stack
    script = {"campaign_ref": s.hub["campaign_id"], "universe_ref": s.seed["universe"], "edition_id": EDITION, "lang": "en",
              "characters": [{"name": "Elarion", "ref": "characters:character/" + s.seed["character_id"]}],
              "turns": [{"actor": 0, "text": "What is my armor class?"}],
              "llm": [{"intent": "system", "summary": "asks ac", "target": None, "action_type": "question"}, "Noted."]}
    path = tmp_path / "script.json"
    path.write_text(json.dumps(script))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RULES_", "CODEX_", "CHARACTERS_", "MEDIA_"))}
    env.update(real_env(s, tmp_path / "cli.sqlite"))
    r = subprocess.run([sys.executable, "-m", "rpg_gm_agents.cli", "play", str(path), "--json"], capture_output=True,
                       text=True, cwd=ROOT, timeout=120, env=env)
    assert r.returncode == 0, r.stderr[-800:]
    events = json.loads(r.stdout)[0]["events"]
    assert [e["event"] for e in events] == ["turn.started", "intent", "narration", "turn.completed"]
    assert events[2]["data"]["text"] == "Noted."


def _codex_serves_player_projection(s: Stack, svc) -> bool:
    """Le vrai codex accepte-t-il l'argument `view` (proposition « vue joueur » de docs/player-view-codex.md) ?"""
    async def probe():
        tok = await svc.tokens.token("rpg-codex", ["codex:read"])
        return await HttpMcpBackend(s.urls["codex"] + "/mcp").call(
            "get_location", {"universe_id": "universe/aria", "location_id": "location/rusty-flagon", "view": "player",
                             "campaign_ref": s.hub["campaign_id"]}, token=tok, request_id=str(uuid.uuid4()))
    r = asyncio.run(probe())
    return r.ok


def test_player_turn_reads_lore_through_codex_player_projection(stack, tmp_path, monkeypatch):
    """Tour joueur (vue `player`) avec lecture du VRAI lore : le codex projette lui-même la vue joueur de la campagne.

    Nécessite la proposition codex (argument `view="player"`, voir docs/player-view-codex.md) : ignoré tant que le codex
    déployé ne la porte pas (le test 1 prouve alors le refus fermé `player_view_unavailable`)."""
    s = stack
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", "sqlite:///" + str(tmp_path / "gm.sqlite"))
    env = real_env(s, tmp_path / "gm.sqlite") | {"GM_AGENTS_CODEX_PLAYER_VIEW": "projection", "GM_AGENTS_MEDIA": "off"}
    script = script_for(s)
    script["turns"] = [{"actor": 0, "text": "I look around the tavern and ask about the cellar."}]
    script["llm"] = [
        {"intent": "roleplay", "summary": "looks around", "target": None, "action_type": "dialogue"},
        calls(("get_location", {"location_id": "location/rusty-flagon"}),
              ("get_location", {"location_id": "location/hidden-vault"}), ("search_lore", {"q": "tavern"})),
        "Smoke hangs over the Rusty Flagon and sailors drink ale.",
    ]
    svc, ids, names = harness.real_services(script, env)
    if not _codex_serves_player_projection(s, svc):
        pytest.skip("le codex déployé ne sert pas la projection joueur (proposition non appliquée)")
    transcript = asyncio.run(harness.play_script(script, svc, ids, names))
    events = [e for t in transcript for e in t["events"]]
    assert [e["event"] for e in events][-1] == "turn.completed"
    assert all(e["data"]["visibility"] == "all" for e in events if e["event"] == "narration")
    provider = svc.llm.provider
    lore = tool_messages(provider, "get_location")
    assert any("Rusty Flagon" in m and "error" not in m[:40] for m in lore), lore  # le lore public révélé atteint le narrateur
    assert any("not_found" in m for m in lore if "Rusty Flagon" not in m)  # le lieu MJ n'existe pas pour les joueurs
    assert any("Rusty" in m for m in tool_messages(provider, "search_lore"))
    everything = json.dumps([[m.content for m in r.messages] for r in provider.requests])
    assert SECRET not in everything and "stolen crown" not in everything and "field_visibility" not in everything
    assert not [t for t in svc.registry.traces if t.tool in ("get_location", "search_lore") and t.error_code == "player_view_unavailable"]


def test_architect_publishes_draft_into_real_codex_with_user_token(stack, tmp_path, monkeypatch):
    """Architecte (fournisseur factice, brouillon de référence) -> brouillon relu -> publication dans le VRAI codex avec le jeton
    UTILISATEUR (create_entity puis update_entity des liens de scènes) ; tout est `gm` (brouillon), invisible des joueurs."""
    from rpg_gm_agents.architect_service import ArchitectService
    from rpg_gm_agents.bench.architect_gold import gold

    s = stack
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", "sqlite:///" + str(tmp_path / "gm.sqlite"))
    env = real_env(s, tmp_path / "gm.sqlite") | {"GM_AGENTS_MEDIA": "off"}
    script = script_for(s)
    script["llm"] = [gold()]
    svc, _, _ = harness.real_services(script, env)
    architect = ArchitectService(svc)
    admin, cid = s.hub["admin"], s.hub["campaign_id"]

    async def go():
        job = architect.start(sub=admin, campaign_ref=cid, universe_ref=s.seed["universe"], edition_id=EDITION, lang="en",
                              size="medium", instruction="Une côte brumeuse")
        await architect.drain()
        ready = architect.load(job.id, admin)
        assert ready.status == "ready", (ready.status, ready.error_code)
        service_token = await svc.tokens.token("rpg-codex", ["codex:read"])
        refused = await HttpMcpBackend(s.urls["codex"] + "/mcp").call(  # le jeton de SERVICE n'a pas codex:write
            "create_entity", {"universe_id": "universe/aria", "campaign_ref": cid, "entity": {}}, token=service_token,
            request_id=str(uuid.uuid4()))
        out = await architect.publish(job.id, admin, s.user_token("admin", "codex"), architect.draft_hash(ready.draft))
        return job.id, out, refused

    jid, out, refused = asyncio.run(go())
    assert not refused.ok
    assert out["status"] == "published" and len(out["created"]) >= 12
    tok = s.user_token("admin", "codex")
    page = s.api("codex", "GET", "/api/v1/universes/aria/entities", tok, params={"campaign_ref": cid, "limit": 200, "tags": "ai-draft"}).json()
    items = page["items"]
    assert page["total"] == len(out["created"]) and {i["id"] for i in items} == set(out["created"])
    assert all(i["visibility"] == "gm" and "ai-draft" in i["tags"] for i in items)
    types = {i["type"] for i in items}
    assert {"lore", "location", "faction", "npc", "scenario", "act", "scene", "encounter", "clue"} <= types
    scenes = [i for i in items if i["type"] == "scene"]
    assert any(issue.get("next_scene_id") for sc in scenes for issue in sc["data"].get("issues", []))  # liens posés par update_entity
    npc = next(i for i in items if i["type"] == "npc" and i["data"].get("stat_block"))
    assert npc["data"]["stat_block"]["base"]["ref"].startswith("rules:monster/")  # base_monster validé chez le vrai rules
    secrets = [i for i in items if "gm-secret" in i["tags"]]
    assert secrets and all(i["type"] == "lore" for i in secrets)
    # aucune entité de brouillon n'est visible d'un joueur de la campagne
    preview = s.api("codex", "GET", "/api/v1/universes/aria/preview-player", tok, params={"campaign_ref": cid}).json()
    assert not {e["id"] for e in preview["entities"]} & set(out["created"])
    with Session(svc.engine) as ses:
        from rpg_gm_agents.db import GenerationJob
        assert ses.get(GenerationJob, jid).status == "published"


def _sse(text: str) -> list[dict]:
    out = []
    for block in text.strip().split("\n\n"):
        block = "\n".join(line for line in block.split("\n") if not line.startswith(":"))  # signe de vie
        if block.strip():
            fields = dict(line.split(": ", 1) for line in block.split("\n"))
            out.append({"event": fields["event"], "data": json.loads(fields["data"])})
    return out


def test_api_layer_with_real_hub_user_jwt_membership_and_characters(stack, tmp_path, monkeypatch):
    """Couche API complète : JWT UTILISATEUR émis par le vrai hub (JWKS du hub), appartenance COURANTE via `identity/check` avec le
    grant `rpg-hub:hub:membership` du client gm-agents, propriété du PJ vérifiée chez le vrai characters."""
    from fastapi.testclient import TestClient

    from rpg_gm_agents.api.app import create_app
    from rpg_gm_agents.mcp_clients.tokens import unverified_claims

    s = stack
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", "sqlite:///" + str(tmp_path / "gm.sqlite"))
    env = real_env(s, tmp_path / "gm.sqlite") | {"GM_AGENTS_MEDIA": "off"}
    script = script_for(s)
    script["llm"] = [{"intent": "roleplay", "summary": "greets", "target": None, "action_type": "dialogue"},
                     "The innkeeper nods at Elarion."]
    svc, ids, _ = harness.real_services(script, env)
    cid, ref = s.hub["campaign_id"], "characters:character/" + s.seed["character_id"]
    gm_jwt, alice_jwt = s.user_token("admin", "gm-agents"), s.user_token("alice", "gm-agents")
    scopes = set(unverified_claims(gm_jwt)["scope"])
    assert scopes and all(x.startswith("gm-agents:") for x in scopes), scopes  # vocabulaire réellement émis par le hub
    H = lambda t: {"Authorization": "Bearer " + t}  # noqa: E731
    with TestClient(create_app(svc)) as client:
        body = {"campaign_ref": cid, "universe_ref": s.seed["universe"], "edition_id": EDITION, "character_refs": [ref], "lang": "en"}
        assert client.post("/api/v1/sessions", json=body).status_code == 401  # sans jeton
        assert client.post("/api/v1/sessions", json=body, headers=H(s.user_token("alice", "rules"))).status_code == 401  # mauvaise audience
        assert client.post("/api/v1/sessions", json=body, headers=H(alice_jwt)).status_code == 403  # joueur : pas de session
        created = client.post("/api/v1/sessions", json=body, headers=H(gm_jwt))
        assert created.status_code == 201, created.text  # MJ : appartenance courante confirmée par le vrai hub
        sid = created.json()["id"]
        turn = {"actor": {"character_ref": ref, "name": "Elarion"}, "text": "I greet the innkeeper.", "operation_id": str(uuid.uuid4())}
        no_tok = client.post(f"/api/v1/sessions/{sid}/turns", json=turn, headers=H(alice_jwt))
        assert no_tok.status_code == 404  # le PJ n'est prouvé ni par le JWT ni par un jeton characters : on ne confirme rien
        ok = client.post(f"/api/v1/sessions/{sid}/turns", json=turn,
                         headers=H(alice_jwt) | {"X-Characters-Token": s.user_token("alice", "characters")})
        assert ok.status_code == 200, ok.text
        events = _sse(ok.text)
        assert [e["event"] for e in events][-1] == "turn.completed" and any(e["event"] == "narration" for e in events)
        # le joueur exclu de la campagne perd l'accès immédiatement (hub = source de vérité, pas les claims du jeton)
        assert s.hub_cmd(op="exclude_alice") == {"ok": True}
        again = client.post(f"/api/v1/sessions/{sid}/turns", json=turn | {"operation_id": str(uuid.uuid4())},
                            headers=H(alice_jwt) | {"X-Characters-Token": s.user_token("alice", "characters")})
        assert again.status_code in (403, 404), again.status_code
