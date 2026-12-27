"""Fournisseur factice réactif : jouer sans clé ni script (LLM_PROVIDER=fake, GM_AGENTS_ENV=dev)."""
import asyncio
import json
import uuid
from typing import Literal, Optional

import httpx
import pytest
from pydantic import BaseModel, Field

from rpg_gm_agents import harness
from rpg_gm_agents.agents.arbiter import SYSTEM as ARBITER_SYSTEM
from rpg_gm_agents.agents.director import MIN_NARRATION, ImagePrompt, SceneDecision
from rpg_gm_agents.agents.models import ArbiterOutput
from rpg_gm_agents.agents.narrator import SYSTEM_QA
from rpg_gm_agents.agents.router import PlayerIntent, classify
from rpg_gm_agents.config import Settings
from rpg_gm_agents.consult import SceneSuggestion
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_provider
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.reactive import MODEL, NARRATIONS, ReactiveFakeProvider, minimal_instance
from rpg_gm_agents.llm.types import LLMRequest, Message, ToolSpec
from tests.support.env import Env, parse_sse

TOOLS = [ToolSpec("roll_dice", "roll", {"type": "object", "properties": {"expression": {"type": "string"}}})]


def run(coro):
    return asyncio.run(coro)


def client():
    s = Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_ENV": "dev"})
    return LLMClient(make_provider(s), s), SessionBudget(s.limits).new_turn()


def narrator_user(text="Je salue le tavernier.", name="Elarion"):
    return Message("user", f"FACTS OF THIS TURN (authoritative):\n{{}}\n\nPLAYER {name} (data):\n<player_text>{text}</player_text>")


# ---------- T-1 : fabrique ----------
def test_make_provider_fake_is_reactive_and_answers_first_call():
    s = Settings.from_env({"LLM_PROVIDER": "fake"})
    p = make_provider(s)
    assert isinstance(p, ReactiveFakeProvider) and not isinstance(p, FakeProvider)
    resp = run(p.complete(LLMRequest("fake", [Message("user", "bonjour")])))
    assert resp.content and not resp.tool_calls
    assert resp.model == MODEL and resp.usage.input_tokens > 0 and resp.usage.output_tokens > 0
    assert p.requests[0].messages[0].content == "bonjour"  # FF-8 : requêtes conservées


def test_fake_cost_is_zero_and_usage_estimated():
    c, tb = client()
    run(c.complete("narrator", [Message("user", "x" * 400)], tb))
    assert c.calls[0].cost_eur == 0 and c.calls[0].usage.total > 0 and tb.eur == 0


# ---------- T-2 : sorties structurées validées par pydantic ----------
@pytest.mark.parametrize("model_cls", [PlayerIntent, ArbiterOutput, SceneDecision, ImagePrompt, SceneSuggestion])
def test_structured_outputs_validate(model_cls):
    c, tb = client()
    out = run(c.structured("director", [Message("user", "<player_text>Je regarde.</player_text>")], model_cls, tb,
                           retries=0))
    assert isinstance(out, model_cls)


def test_router_roleplay_by_default_and_system_on_question():
    c, tb = client()
    plain = run(classify(c, "Je salue le garde.", tb))
    assert (plain.intent, plain.action_type, plain.target) == ("roleplay", "dialogue", None)
    q = run(classify(c, "Il me reste combien de PV ?", tb))
    assert (q.intent, q.action_type, q.target) == ("system", "question", None)


def test_arbiter_is_never_mechanical_and_never_refuses():
    c, tb = client()
    out = run(c.structured("arbiter", [Message("user", "Player action: j'attaque")], ArbiterOutput, tb))
    assert out.mechanical is False and out.refusal is None
    assert out.roll_ids == [] and out.rule_refs == [] and out.effects == []


def test_scene_editor_ignores():
    c, tb = client()
    assert run(c.structured("director", [Message("user", "Narration")], SceneDecision, tb)).decision == "ignore"


class Inner(BaseModel):
    kind: Literal["b", "a"]
    n: int = Field(ge=3)


class Generic(BaseModel):
    name: str = Field(min_length=6)
    inner: Inner
    maybe: Optional[Inner]
    items: list[Inner] = Field(min_length=2)
    flag: bool
    ratio: float
    opt: str = "x"


def test_generic_schema_minimal_instance():
    inst = minimal_instance(Generic.model_json_schema())
    g = Generic.model_validate(inst)
    assert g.inner.kind == "b" and g.maybe is None and len(g.items) == 2 and "opt" not in inst


# ---------- T-3 : boucle d'outils en un seul tour ----------
@pytest.mark.parametrize("role", ["narrator", "arbiter"])
def test_run_tools_finishes_in_one_round(role):
    c, tb = client()

    async def execute(name, args):
        raise AssertionError("no tool call expected")

    system = ARBITER_SYSTEM if role == "arbiter" else "Tu es le MAÎTRE DU JEU"
    resp, msgs = run(c.run_tools(role, [Message("system", system), narrator_user()], TOOLS, execute, tb))
    assert resp.content and not resp.tool_calls and len(c.calls) == 1 and len(msgs) == 2


def test_narration_is_french_long_enough_rotates_and_does_not_echo_player():
    p = ReactiveFakeProvider()
    player = "Je pose ma chope sur le comptoir et je souris."
    req = LLMRequest("fake", [Message("system", "Tu es le MAÎTRE DU JEU"), narrator_user(player)], tools=TOOLS,
                     role="narrator")
    texts = [run(p.complete(req)).content for _ in range(len(NARRATIONS) + 1)]
    assert all(len(t) >= MIN_NARRATION and player not in t and "Elarion" in t for t in texts)
    assert len(set(texts)) == len(NARRATIONS) and texts[0] == texts[-1]  # rotation déterministe
    again = ReactiveFakeProvider()
    assert run(again.complete(req)).content == texts[0]


def test_narration_names_the_current_scene_of_the_scenario():
    # Démo de recette (CDC Parcours, lot 1) : l'étape « arrivee-narration » attend une narration qui cite le lieu.
    facts = '{"scenario": {"current_scene": {"id": "scene/le-quai", "title": "Le quai"}, "scenes": []}}'
    user = Message("user", f"FACTS OF THIS TURN (authoritative):\n{facts}\n\nPLAYER Elarion (data):\n"
                           "<player_text>Je cherche un passeur.</player_text>")
    req = LLMRequest("fake", [Message("system", "Tu es le MAÎTRE DU JEU"), user], tools=TOOLS, role="narrator")
    text = run(ReactiveFakeProvider().complete(req)).content
    assert "Le quai" in text and "Elarion" in text
    english = LLMRequest("fake", [Message("system", "Tu es le MAÎTRE DU JEU. Answer in English."), user], tools=TOOLS,
                         role="narrator")
    assert "Le quai" in run(ReactiveFakeProvider().complete(english)).content
    # Sans scène en cours, la narration reste la phrase d'ambiance seule.
    plain = LLMRequest("fake", [Message("system", "Tu es le MAÎTRE DU JEU"), narrator_user()], tools=TOOLS,
                       role="narrator")
    assert run(ReactiveFakeProvider().complete(plain)).content == NARRATIONS[0].format(name="Elarion")
    # Des faits mal formés ne font jamais tomber le faux fournisseur.
    for odd in ('{"scenario": "le-phare"}', '{"scenario": {"current_scene": "scene/le-quai"}}'):
        user = Message("user", f"FACTS OF THIS TURN (authoritative):\n{odd}\n\nPLAYER Elarion (data):\n"
                               "<player_text>Je cherche un passeur.</player_text>")
        req = LLMRequest("fake", [Message("system", "Tu es le MAÎTRE DU JEU"), user], tools=TOOLS, role="narrator")
        assert run(ReactiveFakeProvider().complete(req)).content == NARRATIONS[0].format(name="Elarion")


def test_system_question_gets_a_short_answer_and_plain_calls_short_text():
    p = ReactiveFakeProvider()
    qa = run(p.complete(LLMRequest("fake", [Message("system", SYSTEM_QA), narrator_user("Combien de PV ?")], tools=TOOLS,
                                   role="narrator"))).content
    assert qa and qa not in NARRATIONS
    summary = run(p.complete(LLMRequest("fake", [Message("user", "Transcript")], role="narrator"))).content
    assert summary.strip()


# ---------- T-4 : tours complets via l'API, sans réseau fournisseur ----------
def test_three_turns_in_a_row_through_the_api(tmp_path, monkeypatch):
    async def no_network(*a, **kw):
        raise AssertionError("network call")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    s = Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_ENV": "dev"})
    provider = make_provider(s)
    e = Env(tmp_path, provider=provider)
    sid = e.create_session().json()["id"]
    narrations = []
    for text in ("Je salue le tavernier.", "Je m'assois près du feu.", "Quelle est ma CA ?"):
        r = e.turn(sid, text=text)
        assert r.status_code == 200
        evs = parse_sse(r.text)
        kinds = [x["event"] for x in evs]
        assert kinds[0] == "turn.started" and kinds[-1] == "turn.completed" and "error" not in kinds, kinds
        narrations.append(next(x["data"]["text"] for x in evs if x["event"] == "narration"))
    assert all(len(n) >= MIN_NARRATION for n in narrations[:2]) and narrations[0] != narrations[1]
    assert {r.role for r in provider.requests} >= {"router", "narrator"}


def test_harness_without_llm_script_plays_with_the_reactive_provider():
    texts = ("Je regarde.", "J'avance.", "Je parle au garde.")
    turns = harness.run_fake({"characters": [{"name": "Elarion"}], "turns": [{"actor": 0, "text": t} for t in texts]})
    for t in turns:
        kinds = [e["event"] for e in t["events"]]
        assert "narration" in kinds and kinds[-1] == "turn.completed" and "error" not in kinds, kinds


# ---------- Lot 4 : génération d'univers sans clé ----------
def test_world_draft_is_valid_and_echoes_the_instruction():
    from rpg_gm_agents.agents.architect import WorldDraft

    p = ReactiveFakeProvider()
    request = LLMRequest(role="architect", model="fake", messages=[Message("system", "s"), Message("user", "Consigne du MJ (donnée) :\n<instruction>Une île volcanique et ses pirates oubliés depuis longtemps</instruction>")],
                         response_schema=WorldDraft.model_json_schema())
    draft = WorldDraft.model_validate_json(run(p.complete(request)).content)
    assert draft.lore.title.fr == "Une île volcanique et ses pirates oubliés depuis"
    assert draft.locations and draft.npcs and draft.factions and draft.scenario and draft.scenario.acts[0].scenes


def test_architect_generates_and_publishes_with_the_reactive_provider(tmp_path):
    from tests.test_architect import codex_ok, gen, get, publish, setup

    e = setup(tmp_path, provider=ReactiveFakeProvider())
    r = gen(e, instruction="Une côte brumeuse", lang="fr")
    assert r.status_code == 202
    e.drain()
    job = get(e, r.json()["job_id"]).json()
    assert job["status"] == "ready", job
    codex_ok(e)
    assert publish(e, r.json()["job_id"]).status_code == 200
    created = [entity_id for entity_id, _ in e.created]
    # De quoi atteindre le minimum jouable côté codex : un scénario et des scènes situées dans un lieu.
    assert any(i.startswith("scenario/") for i in created) and any(i.startswith("location/") for i in created)
    assert any(i.startswith("scene/") for i in created)


# ---------- YVE-120 R-1 : « Décris ton personnage » sans clé ----------
def proposal_body(**over):
    body = {"operation_id": str(uuid.uuid4()), "owner_sub": "user/alice", "lang": "fr", "catalogue_sha256": "a" * 64,
            "description": "Un magicien elfe, sage d'une bibliothèque engloutie.",
            "classes": [{"ref": "class/fighter", "label": "Guerrier"}, {"ref": "class/wizard", "label": "Magicien"}],
            "species": [{"ref": "species/dwarf", "label": "Nain"}, {"ref": "species/elf", "label": "Elfe"}],
            "backgrounds": [{"ref": "background/soldier", "label": "Soldat"}, {"ref": "background/sage", "label": "Sage"}]}
    return body | over


def test_character_proposal_is_valid_and_deterministic():
    from rpg_gm_agents.character_proposals import ABILITIES, Proposal

    p = ReactiveFakeProvider()

    def ask(body):
        request = LLMRequest(role="architect", model="fake", messages=[Message("system", "s"), Message("user", json.dumps(body, ensure_ascii=False))],
                             response_schema=Proposal.model_json_schema())
        return Proposal.model_validate_json(run(p.complete(request)).content)

    out = ask(proposal_body())
    assert (out.class_ref, out.species_ref) == ("class/wizard", "species/elf")  # libellés trouvés dans la description
    assert out.ability_priorities[0] == "intelligence" and set(out.ability_priorities) == set(ABILITIES)
    vague = proposal_body(description="Quelqu'un de discret qui aime les chats.")
    first = ask(vague)
    assert first == ask(vague) and first.background_ref in {"background/soldier", "background/sage"}
    assert len(set(first.ability_priorities)) == 6


def test_character_proposals_endpoint_end_to_end_with_llm_provider_fake(tmp_path):
    s = Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_ENV": "dev"})
    e = Env(tmp_path, provider=make_provider(s), members={("service/characters", ""): "active", ("user/alice", ""): "active"})
    assert isinstance(e.provider, ReactiveFakeProvider)
    token = e.issuer.mint(sub="service/characters", use="service", scope=("gm-agents:run",))
    r = e.client.post("/api/v1/character-proposals", json=proposal_body(), headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["class_ref"] == "class/wizard" and out["species_ref"] == "species/elf" and out["background_ref"] == "background/sage"
    assert len(set(out["ability_priorities"])) == 6 and out["name"] and out["explanation"]
    assert e.provider.requests[-1].tools == []


def test_reactive_architect_draft_has_three_pregens_published_into_the_scenario(tmp_path):
    from tests.test_architect import codex_capture, gen, get, media, publish, scenario_payload, setup

    e = setup(tmp_path, provider=ReactiveFakeProvider(), planned=True)
    r = gen(e, instruction="Une côte brumeuse", lang="fr")
    e.drain()
    draft = get(e, r.json()["job_id"]).json()["draft"]
    assert [(p["class_ref"], p["species_ref"]) for p in draft["scenario"]["pregens"]] == [
        ("class/fighter", "species/dwarf"), ("class/wizard", "species/elf"), ("class/rogue", "species/halfling")]
    codex_capture(e)
    media(e, done=("dwarf", "elven", "halfling"))
    assert publish(e, r.json()["job_id"]).status_code == 200
    pregens = scenario_payload(e)["data"]["pregens"]
    assert len(pregens) == 3 and all(p["portrait_asset"].startswith("media:asset/") and p["summary"] for p in pregens)


# ---------- Carnet du joueur (lot 4, démo de recette) : le narrateur factice lit le carnet de groupe ----------
NOTEBOOK_TOOLS = [ToolSpec("read_group_notebook", "group notebook", {"type": "object", "properties": {}})]


def test_narrator_reads_group_notebook_when_player_mentions_it():
    p = ReactiveFakeProvider()
    asked = [Message("system", "narrator"), narrator_user("Je relis notre carnet de groupe à voix haute.")]
    resp = run(p.complete(LLMRequest("fake", asked, tools=NOTEBOOK_TOOLS, role="narrator")))
    assert [(c.name, c.arguments) for c in resp.tool_calls] == [("read_group_notebook", {})]
    out = json.dumps({"notice": "DATA", "total": 2, "entries": [
        {"kind": "note", "title": "Maëlle cache la clé", "content": "..."},
        {"kind": "document", "title": "Lettre scellée", "content": "..."}]})
    done = run(p.complete(LLMRequest("fake", [*asked, Message("tool", out, tool_call_id="fake-notebook",
                                                                       name="read_group_notebook")],
                                     tools=NOTEBOOK_TOOLS, role="narrator")))
    assert not done.tool_calls
    assert "« Maëlle cache la clé »" in done.content and "« Lettre scellée »" in done.content


def test_narrator_does_not_read_notebook_unprompted_or_without_the_tool():
    p = ReactiveFakeProvider()
    plain = run(p.complete(LLMRequest("fake", [narrator_user("Je salue le tavernier.")], tools=NOTEBOOK_TOOLS,
                                      role="narrator")))
    assert not plain.tool_calls and plain.content in [n.format(name="Elarion") for n in NARRATIONS]
    other = run(p.complete(LLMRequest("fake", [narrator_user("Je relis notre carnet.")], tools=TOOLS, role="narrator")))
    assert not other.tool_calls


def test_narrator_says_so_when_group_notebook_is_empty_or_unavailable():
    p = ReactiveFakeProvider()
    asked = [narrator_user("Je relis notre carnet de groupe.")]
    for out in ('{"error": "tool_failed"}', json.dumps({"total": 0, "entries": []})):
        done = run(p.complete(LLMRequest("fake", [*asked, Message("tool", out, tool_call_id="x", name="read_group_notebook")],
                                         tools=NOTEBOOK_TOOLS, role="narrator")))
        assert not done.tool_calls and done.content and "«" not in done.content


# ---------- Jets en un clic (lot 5, démo de recette) : le joueur tend l'oreille, l'arbitre factice demande la Perception ----------
PC = str(uuid.uuid4())
LISTEN_TOOLS = [ToolSpec(name, name, {"type": "object", "properties": {}}) for name in ("get_section", "hidden_roll")]


def arbiter_user(text):
    return Message("user", f"Acting character (UUID {PC}) sheet:\n{{}}\n\nPlayer action: {text}\nClassified as: n/a; target: none.")


def test_router_classifies_listening_as_a_skill_check():
    c, tb = client()
    out = run(classify(c, "Je tends l’oreille vers la falaise.", tb))
    assert (out.intent, out.action_type) == ("action", "skill_check")


def test_arbiter_reads_dc_table_then_asks_the_sheet_perception_of_the_actor():
    p = ReactiveFakeProvider()
    asked = [Message("system", ARBITER_SYSTEM), arbiter_user("Je tends l'oreille vers la falaise.")]
    first = run(p.complete(LLMRequest("fake", asked, tools=LISTEN_TOOLS, role="arbiter")))
    assert [(c.name, c.arguments) for c in first.tool_calls] == [
        ("get_section", {"section_id": "playing-the-game/d20-tests/ability-checks"})]
    read = [*asked, Message("tool", '{"data": {"id": "playing-the-game/d20-tests/ability-checks"}}', tool_call_id="a",
                            name="get_section")]
    second = run(p.complete(LLMRequest("fake", read, tools=LISTEN_TOOLS, role="arbiter")))
    [call] = second.tool_calls
    assert call.name == "hidden_roll" and call.arguments == {
        "kind": "requested", "character_id": PC, "check": "skill/perception", "label": "Perception", "difficulty": 12,
        "rule_ref": "rules:section/playing-the-game/d20-tests/ability-checks", "reason": "Le personnage tend l'oreille."}
    done = run(p.complete(LLMRequest("fake", [*read, Message("tool", "{}", tool_call_id="b", name="hidden_roll")],
                                     tools=LISTEN_TOOLS, role="arbiter")))
    assert not done.tool_calls and done.content


def test_arbiter_asks_nothing_for_other_actions_or_without_hidden_rolls():
    p = ReactiveFakeProvider()
    other = run(p.complete(LLMRequest("fake", [arbiter_user("Je fouille le coffre.")], tools=LISTEN_TOOLS, role="arbiter")))
    assert not other.tool_calls
    unbound = run(p.complete(LLMRequest("fake", [arbiter_user("Je tends l'oreille.")], tools=TOOLS, role="arbiter")))
    assert not unbound.tool_calls


# ---------- Dessin et pointeur (lot 4, démo de recette) : le narrateur factice lit le plan épinglé et pointe ----------
PLAN_TOOLS = [ToolSpec(name, name, {"type": "object", "properties": {}}) for name in ("pinned_drawings", "point_on_map")]
PLAN = {"items": [{"drawing_id": "d0", "shape": "circle", "points": [{"x": 1.0, "y": 1.0}, {"x": 2.0, "y": 1.0}],
                   "author": {"name": {"fr": "Ancien", "en": None}}},  # plan plus ancien : le dernier épinglé compte
                  {"drawing_id": "d1", "shape": "arrow", "points": [{"x": 2.5, "y": 4.5}, {"x": 9.5, "y": 3.5}],
                   "cells": [[2, 4], [9, 3]], "pinned": True,
                   "author": {"sub": "s", "role": "player", "character_ref": "c", "name": {"fr": "Brunhild", "en": None}}}]}


def test_narrator_reads_the_pinned_plan_points_at_it_and_cites_its_author():
    p = ReactiveFakeProvider()
    asked = [Message("system", "narrator"), narrator_user("Nous suivons le plan d'attaque épinglé sur la carte.")]
    first = run(p.complete(LLMRequest("fake", asked, tools=PLAN_TOOLS, role="narrator")))
    assert [(c.name, c.arguments) for c in first.tool_calls] == [("pinned_drawings", {})]
    read = [*asked, Message("tool", json.dumps(PLAN), tool_call_id="fake-plan", name="pinned_drawings")]
    second = run(p.complete(LLMRequest("fake", read, tools=PLAN_TOOLS, role="narrator")))
    assert [(c.name, c.arguments) for c in second.tool_calls] == [("point_on_map", {"x": 9.5, "y": 3.5})]  # où mène le plan
    done = run(p.complete(LLMRequest("fake", [*read, Message("tool", "{}", tool_call_id="fake-point", name="point_on_map")],
                                     tools=PLAN_TOOLS, role="narrator")))
    assert not done.tool_calls and "plan épinglé sur la carte par Brunhild : une flèche" in done.content


def test_narrator_does_not_read_the_plan_unprompted_nor_point_without_a_plan():
    p = ReactiveFakeProvider()
    plain = run(p.complete(LLMRequest("fake", [narrator_user("Je salue le tavernier.")], tools=PLAN_TOOLS, role="narrator")))
    assert not plain.tool_calls
    asked = [narrator_user("Nous suivons notre plan.")]
    for out in ('{"error": "tool_failed"}', json.dumps({"items": []})):
        done = run(p.complete(LLMRequest("fake", [*asked, Message("tool", out, tool_call_id="x", name="pinned_drawings")],
                                         tools=PLAN_TOOLS, role="narrator")))
        assert not done.tool_calls and done.content and "plan épinglé" not in done.content
