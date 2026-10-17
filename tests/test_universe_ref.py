"""Référence univers : `codex:universe/<slug>` accepté, stocké et renvoyé ; `universe/<slug>` accepté (compatibilité) et
normalisé ; identifiant local du codex seulement à l'appel du codex."""
import asyncio

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from rpg_gm_agents import harness
from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import GameSession, GenerationJob, make_engine, migrate_universe_refs
from rpg_gm_agents.errors import ValidationFailed
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.refs import codex_universe_id, normalize_universe_ref, same_universe
from rpg_gm_agents.table_dice import TableDice
from tests.support.env import CAMPAIGN, Env
from tests.support.world import calls
from tests.test_architect import GEN, gen, get, publish, ready
from tests.test_mcp_clients import make_registry
from tests.test_mcp_server import McpClient, tok

INTER, SHORT = "codex:universe/aria", "universe/aria"
FORMS = (INTER, SHORT)
REFUSED = ("rules:universe/aria", "codex:npc/aria", "npc/aria", "universe/Aria", "codex:universe/a--b", "universe/",
           "codex:universe/" + "a" * 120, "", "aria")


# ---------- règle ----------
def test_normalization_rule():
    assert normalize_universe_ref(INTER) == normalize_universe_ref(SHORT) == INTER
    assert normalize_universe_ref("universe/grey_coast-2") == "codex:universe/grey_coast-2"
    assert codex_universe_id(INTER) == codex_universe_id(SHORT) == SHORT and codex_universe_id(None) is None
    msgs = {}
    for bad in REFUSED + (None, 3):
        with pytest.raises(ValueError) as exc:
            normalize_universe_ref(bad)
        msgs[bad] = str(exc.value)
    assert "codex service" in msgs["rules:universe/aria"]
    assert "reference a universe" in msgs["codex:npc/aria"] and "reference a universe" in msgs["npc/aria"]
    assert "invalid slug" in msgs["universe/Aria"]
    assert "longer than 128" in msgs["codex:universe/" + "a" * 120]
    assert same_universe(SHORT, INTER) and not same_universe(INTER, "codex:universe/other")
    assert not same_universe(None, INTER) and not same_universe("rules:universe/aria", INTER)


# ---------- REST : sessions ----------
@pytest.mark.parametrize("form", FORMS)
def test_session_accepts_both_forms_and_stores_the_inter_service_form(tmp_path, form):
    e = Env(tmp_path)
    r = e.create_session(universe_ref=form)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert r.json()["universe_ref"] == INTER
    assert e.client.get(f"/api/v1/sessions/{sid}", headers=e.h("mj")).json()["universe_ref"] == INTER
    with Session(e.services.engine) as s:
        assert s.get(GameSession, sid).universe_ref == INTER


def test_session_refuses_invalid_universe_refs(tmp_path):
    e = Env(tmp_path)
    for bad in REFUSED:
        r = e.create_session(universe_ref=bad)
        assert r.status_code == 422, (bad, r.text)
    with Session(e.services.engine) as s:
        assert s.exec(select(GameSession)).all() == []


def test_turn_and_consultation_call_the_codex_with_the_local_id(tmp_path):
    e = Env(tmp_path)
    sid = e.create_session(universe_ref=INTER).json()["id"]
    sent = []

    def codex(t, a, k):
        sent.append(a.get("universe_id"))
        return {"items": [{"id": "location/inn", "universe_id": a["universe_id"]}], "total": 1}

    e.world.codex.handler = codex
    e.provider.push({"intent": "roleplay", "summary": "look", "target": None, "action_type": "dialogue"},
                    calls(("search_lore", {"q": "inn"})), "Une auberge calme.")
    r = e.turn(sid, "Je regarde autour", mode="human_gm")
    assert r.status_code == 200, r.text
    e.drain()
    assert sent == [SHORT]  # jamais la forme inter-services vers le codex
    # consultation narrateur (même contexte de session)
    e.provider.push(calls(("search_lore", {"q": "inn"})), "Ambiance.")
    c = e.client.post("/api/v1/consult/narrator", json={"session_id": sid, "text": "Décris l'auberge"},
                      headers=e.h("mj", scope=("gm-agents:consult",)))
    assert c.status_code == 200, c.text
    assert sent == [SHORT, SHORT]


# ---------- REST/MCP : architecte ----------
@pytest.mark.parametrize("form", FORMS)
def test_architect_job_stores_inter_service_form_and_publishes_with_local_id(tmp_path, form):
    e = Env(tmp_path, planned=True)
    payloads = []

    def codex(t, a, k):
        if t == "create_entity":
            payloads.append((a["universe_id"], a["entity"]["universe_id"]))
            return {"id": a["entity"]["id"], "universe_id": a["universe_id"], "revision": 1}
        if t == "update_entity":
            return {"id": a["entity_id"], "universe_id": a["universe_id"], "revision": 2}
        return {"items": []}

    e.world.codex.handler = codex
    jid = ready(e, universe_ref=form)
    view = get(e, jid).json()
    assert view["universe_ref"] == INTER and view["status"] == "ready"
    with Session(e.services.engine) as s:
        assert s.get(GenerationJob, jid).universe_ref == INTER
    assert publish(e, jid).status_code == 200
    assert payloads and set(payloads) == {(SHORT, SHORT)}


def test_architect_refuses_invalid_universe_refs(tmp_path):
    e = Env(tmp_path)
    for bad in REFUSED:
        assert gen(e, universe_ref=bad).status_code == 422, bad
    with pytest.raises(ValidationFailed):
        e.services.architect.start(sub="user/mj", campaign_ref=CAMPAIGN, universe_ref="rules:universe/aria",
                                   edition_id="e", lang="en", size="small", instruction="abc")


def test_codex_answer_for_another_universe_aborts_the_publication(tmp_path):
    e = Env(tmp_path, planned=True)
    e.world.codex.handler = lambda t, a, k: {"id": a.get("entity", {}).get("id"), "universe_id": "universe/other"}
    jid = ready(e, universe_ref=INTER)
    assert publish(e, jid).status_code >= 400
    assert get(e, jid).json()["status"] != "published"


@pytest.mark.parametrize("form", FORMS)
def test_mcp_generate_content_accepts_both_forms(tmp_path, form):
    from tests.test_architect import world_draft
    e = Env(tmp_path)
    m = McpClient(e)
    e.provider.push(world_draft())
    r = m.tool("generate_content", {"campaign_ref": CAMPAIGN, "universe_ref": form, "edition_id": "dnd5e-srd-5.2.1",
                                    "instruction": "Une côte brumeuse", "wait_seconds": 10}, tok(e))
    assert not r.get("isError"), r
    assert r["structuredContent"]["universe_ref"] == INTER


def test_mcp_generate_content_refuses_invalid_universe_refs(tmp_path):
    e = Env(tmp_path)
    m = McpClient(e)
    for bad in ("rules:universe/aria", "codex:npc/aria", "universe/Bad", "codex:universe/" + "a" * 120):
        r = m.tool("generate_content", {"campaign_ref": CAMPAIGN, "universe_ref": bad, "edition_id": "dnd5e-srd-5.2.1",
                                        "instruction": "Un donjon"}, tok(e))
        assert r["isError"] and r["structuredContent"]["error"]["code"] == "validation_error", (bad, r)
    assert e.provider.requests == []


# ---------- registre : point unique de conversion ----------
@pytest.mark.parametrize("form", FORMS)
def test_registry_sends_local_id_to_codex_and_inter_service_ref_elsewhere(form):
    reg, b = make_registry({"codex": lambda t, a, k: {"items": [{"id": "location/x", "universe_id": SHORT}]}})
    ctx = CallContext(view="gm", campaign_ref=CAMPAIGN, universe_ref=form, lang="en")
    res = asyncio.run(reg.call("narrator", "search_lore", {"q": "x", "universe_id": "universe/evil"}, ctx))
    assert res.ok and b["codex"].calls[0]["arguments"]["universe_id"] == SHORT
    asyncio.run(reg.call("director", "list_styles", {"type": "scene"},
                         CallContext(view="gm", campaign_ref=CAMPAIGN, universe_ref=INTER)))
    assert b["media"].calls[0]["arguments"]["universe_ref"] == INTER  # media stocke la forme inter-services


def test_registry_refuses_a_codex_answer_for_another_universe():
    nested = {"location": {"id": "location/x", "universe_id": "universe/other"}, "relations": {"items": []}}
    reg, _ = make_registry({"codex": lambda t, a, k: nested})
    res = asyncio.run(reg.call("narrator", "get_location", {"location_id": "location/x"},
                               CallContext(view="gm", campaign_ref=CAMPAIGN, universe_ref=INTER)))
    assert not res.ok and res.error_code == "codex_universe_mismatch" and "universe/other" not in str(res.data)


# ---------- harnais ----------
@pytest.mark.parametrize("form", FORMS)
def test_harness_normalizes_the_script_reference(form, monkeypatch):
    seen = {}
    real = harness.play_script

    async def spy(script, services, ids, names):
        out = await real(script, services, ids, names)
        with Session(services.engine) as s:
            seen["refs"] = [g.universe_ref for g in s.exec(select(GameSession))]
        return out

    monkeypatch.setattr(harness, "play_script", spy)
    harness.run_fake({"universe_ref": form, "turns": [{"actor": 0, "text": "Hello"}],
                      "llm": [{"intent": "system", "summary": "hi", "target": None, "action_type": "question"}, "Noted."]})
    assert seen["refs"] == [INTER]
    with pytest.raises(ValidationFailed):
        harness.run_fake({"universe_ref": "codex:npc/aria", "turns": [{"actor": 0, "text": "Hello"}]})


# ---------- table : comparaison normalisée ----------
@pytest.mark.parametrize("table_form,given,ok", [(INTER, SHORT, True), (INTER, INTER, True), (SHORT, INTER, True),
                                                  (INTER, "codex:universe/other", False), ("rules:universe/aria", INTER, False),
                                                  (None, INTER, False)])
def test_table_link_compares_normalized_forms(table_form, given, ok):
    state = {"session_id": "t1", "campaign_ref": CAMPAIGN, "edition_id": "e", "session_state": "running"}
    if table_form is not None:
        state["universe_ref"] = table_form
    table = TableDice(make_engine("sqlite://"), Settings(provider="fake"), StaticTokenProvider({"rpg-table": "T"}),
                      backend=CallableBackend(lambda t, a, k: state))
    coro = table.verify_link("t1", CAMPAIGN, normalize_universe_ref(given), "e")
    if ok:
        asyncio.run(coro)
    else:
        with pytest.raises(ValidationFailed):
            asyncio.run(coro)


# ---------- migration ----------
def test_migration_rewrites_short_references_once(tmp_path):
    url = "sqlite:///" + str(tmp_path / "old.sqlite")
    engine = make_engine(url)
    with engine.begin() as c:  # lignes écrites par une version antérieure (forme courte)
        c.execute(text("INSERT INTO game_session (id, campaign_ref, universe_ref, edition_id, owner_sub, seed, status, character_ids,"
                       " character_names, lang, budget_tokens, budget_eur, spent_tokens, spent_eur, consult_seq, created_at)"
                       " VALUES ('s-old', 'campaign/demo', 'universe/aria', 'e', 'user/mj', 'x', 'open', '[]', '{}', 'en',"
                       " 1000, 1.0, 0, 0.0, 0, '2026-01-01 00:00:00'),"
                       " ('s-new', 'campaign/demo', 'codex:universe/aria', 'e', 'user/mj', 'x', 'open', '[]', '{}', 'en',"
                       " 1000, 1.0, 0, 0.0, 0, '2026-01-01 00:00:00')"))
        c.execute(text("INSERT INTO generation_job (id, created_by, campaign_ref, universe_ref, edition_id, lang, instruction_hash,"
                       " status, draft, warnings, published, tokens, eur, edits, created_at) VALUES ('j-old', 'user/mj',"
                       " 'campaign/demo', 'universe/grey-coast', 'e', 'en', 'h', 'ready', '{}', '[]', '{}', 0, 0.0, 0,"
                       " '2026-01-01 00:00:00')"))
    engine.dispose()
    engine = make_engine(url)  # redémarrage du service : migration appliquée
    with Session(engine) as s:
        assert {g.id: g.universe_ref for g in s.exec(select(GameSession))} == {"s-old": INTER, "s-new": INTER}
        assert s.get(GenerationJob, "j-old").universe_ref == "codex:universe/grey-coast"
    assert migrate_universe_refs(engine) == 0  # idempotente


# ---------- reliquats de la tâche 16 (rpg-kit 05) ----------
def test_null_universe_id_in_a_codex_answer_is_not_a_foreign_universe():
    from rpg_gm_agents.refs import foreign_universe_ids
    assert not foreign_universe_ids({"items": [{"id": "rule/x", "universe_id": None}]}, SHORT)  # contenu hors univers
    assert foreign_universe_ids({"items": [{"universe_id": None}, {"universe_id": "universe/other"}]}, SHORT)
    reg, _ = make_registry({"codex": lambda t, a, k: {"location": {"id": "location/x", "universe_id": None}}})
    res = asyncio.run(reg.call("narrator", "get_location", {"location_id": "location/x"},
                               CallContext(view="gm", campaign_ref=CAMPAIGN, universe_ref=INTER)))
    assert res.ok, res.error_code


def test_invalid_historical_universe_ref_raises_a_gm_error_not_a_raw_value_error():
    from rpg_gm_agents.errors import GMError
    ctx = CallContext(view="gm", campaign_ref=CAMPAIGN, universe_ref="rules:universe/aria")  # valeur héritée invalide
    with pytest.raises(GMError) as exc:
        ctx.codex_universe_id
    assert not isinstance(exc.value, ValueError) and exc.value.reason == "invalid_universe_ref"
    reg, b = make_registry()
    with pytest.raises(GMError):
        asyncio.run(reg.call("narrator", "search_lore", {"q": "x"}, ctx))
    assert reg.traces[-1].error_code == "invalid_universe_ref" and b["codex"].calls == []


def test_demo_scenario_uses_the_inter_service_form():
    import json
    from pathlib import Path
    script = json.loads((Path(__file__).resolve().parents[1] / "docs/scenarios/demo-fake.json").read_text(encoding="utf-8"))
    assert script["universe_ref"] == INTER
