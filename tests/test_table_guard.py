"""Garde-fous de table, lots 2 et 3 (GF-8 à GF-15) : carte X, « Corriger » et retour en arrière du dernier tour."""
import asyncio
import json
import uuid

import pytest

from sqlmodel import Session, select

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents import table_guard as guard
from rpg_gm_agents.db import MemoryMessage, make_engine
from rpg_gm_agents.errors import Conflict
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.services import build_services
from rpg_gm_agents.testing.world import World
from tests.support.env import CAMPAIGN, Env

ROLEPLAY = {"intent": "roleplay", "summary": "écoute", "target": None, "action_type": "dialogue"}
SPIDERS = "Des araignées géantes descendent du plafond de la crypte."


def services(script):
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    provider = FakeProvider(script)
    settings = Settings(provider="fake", limits=Limits(200_000, 2_000_000, 5.0, 50.0))
    svc = build_services(settings=settings, llm=LLMClient(provider, settings), offline_dice=True,
                         engine=make_engine("sqlite://"),
                         backends={"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media},
                         tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-media",
                                                                        "rpg-codex")} | {"rpg-codex:player": "TP"}))
    return svc, provider, pcs


def play(svc, pcs, turns):
    from rpg_gm_agents.harness import play_script
    return asyncio.run(play_script({"turns": turns, "lang": "fr"}, svc, pcs, ["Lyra"]))


def events(turn, name):
    return [e for e in turn["events"] if e["event"] == name]


def narrator_context(provider):
    """Contexte utilisateur de chaque appel du narrateur (le dernier message porte le tour)."""
    return [r.messages[-1].content for r in provider.requests if "MAÎTRE DU JEU" in r.messages[0].content]


def memory(svc):
    with Session(svc.engine) as db:
        return [(m.role, m.text) for m in db.exec(select(MemoryMessage).order_by(MemoryMessage.seq)).all()]


# ---------- carte X (GF-8 à GF-11) ----------

def test_x_card_turns_the_scene_away_without_any_author_and_keeps_the_element_out():
    svc, provider, pcs = services([ROLEPLAY, SPIDERS,
                                   {"intent": "ignore", "summary": "", "target": None, "action_type": "none"},
                                   "La crypte s'efface ; le groupe se retrouve à l'auberge, au coin du feu.",
                                   ROLEPLAY, "L'aubergiste apporte une soupe fumante."])
    first, xcard, after = play(svc, pcs, [{"text": "J'écoute.", "actor": 0},
                                          {"text": "Je regarde autour.", "actor": 0, "x_card": True},
                                          {"text": "Je commande à manger.", "actor": 0}])
    contexts = narrator_context(provider)
    assert "X CARD" not in contexts[0]
    # Le tour suivant la carte change de direction, même sur un texte que le routeur aurait ignoré.
    assert "X CARD" in contexts[1] and SPIDERS[:40] in contexts[1]
    (applied,) = events(xcard, "x_card.applied")
    assert applied["visibility"] == "all" and applied["data"] == {}
    assert events(xcard, "narration")
    # L'élément écarté reste hors de la suite de la scène.
    assert "REMOVED BY AN X CARD" in contexts[2] and SPIDERS[:40] in contexts[2]
    assert not events(after, "x_card.applied")
    # Aucun auteur : ni le nom du joueur ni son personnage dans ce qui touche la carte X.
    assert "Lyra" not in json.dumps(applied) and "X CARD" not in json.dumps(memory(svc))


# ---------- « Corriger » (GF-12, GF-13) ----------

def test_a_correction_rewrites_the_last_narration_in_place():
    svc, provider, pcs = services([ROLEPLAY, "Le vieux Garrick vous salue depuis le comptoir.",
                                   {"contradicts": False, "reason": ""},
                                   "Le comptoir est vide : Garrick repose au cimetière depuis le chapitre deux."])
    first, fix = play(svc, pcs, [{"text": "J'entre dans l'auberge.", "actor": 0},
                                 {"text": "Garrick est mort au chapitre 2.", "actor": 0, "trigger": "correction"}])
    turn_id = events(first, "turn.started")[0]["data"]["turn_id"]
    assert not events(fix, "intent")  # pas de routeur ni d'arbitre : rien à jouer, une narration à reprendre
    (applied,) = events(fix, "correction.applied")
    assert applied["data"] == {"replaces_turn_id": turn_id} and applied["visibility"] == "all"
    (narration,) = events(fix, "narration")
    assert "cimetière" in narration["data"]["text"]
    context = narrator_context(provider)[-1]
    assert "CORRECTION" in context and "Garrick vous salue" in context and "mort au chapitre 2" in context
    # La mémoire de séance garde la version corrigée à la place de l'ancienne, sans ligne de plus.
    assert memory(svc) == [("player", "Lyra: J'entre dans l'auberge."),
                           ("gm", "Le comptoir est vide : Garrick repose au cimetière depuis le chapitre deux.")]


def test_a_correction_against_established_facts_is_refused_in_one_sentence():
    svc, provider, pcs = services([ROLEPLAY, "Le vieux Garrick vous salue depuis le comptoir.",
                                   {"contradicts": True, "reason": "Garrick est bien vivant : Lyra l'a soigné hier soir."}])
    first, fix = play(svc, pcs, [{"text": "J'entre dans l'auberge.", "actor": 0},
                                 {"text": "Garrick est mort.", "actor": 0, "trigger": "correction"}])
    (refused,) = events(fix, "correction.refused")
    assert refused["data"]["reason"] == "Garrick est bien vivant : Lyra l'a soigné hier soir."
    assert [e["data"]["text"] for e in events(fix, "narration")] == [refused["data"]["reason"]]
    assert not events(fix, "correction.applied") and ("gm", "Le vieux Garrick vous salue depuis le comptoir.") in memory(svc)
    check = [r for r in provider.requests if r.messages[0].content.startswith("You check a player's correction")][0]
    assert "Garrick vous salue" in check.messages[-1].content


def test_the_host_overrides_a_refused_correction_and_a_broken_check_never_blocks():
    svc, provider, pcs = services([ROLEPLAY, "Le vieux Garrick vous salue.",
                                   "Personne au comptoir : Garrick n'est plus.",
                                   RuntimeError("model down"), "Le comptoir reste vide."])
    _, forced, broken = play(svc, pcs, [{"text": "J'entre.", "actor": 0},
                                        {"text": "Garrick est mort.", "actor": 0, "trigger": "correction_forced"},
                                        {"text": "Il n'y a personne.", "actor": 0, "trigger": "correction"}])
    assert events(forced, "correction.applied") and events(broken, "correction.applied")
    assert memory(svc)[-1] == ("gm", "Le comptoir reste vide.")


# ---------- retour en arrière du dernier tour (GF-14, GF-15) ----------

def linked_play(script, turns):
    svc, provider, pcs = services(script)
    from rpg_gm_agents.harness import play_script
    transcript = asyncio.run(play_script({"turns": turns, "lang": "fr", "table_session_id": str(uuid.uuid4())},
                                         svc, pcs, ["Lyra"]))
    started = [events(t, "turn.started")[0]["data"] for t in transcript]
    return svc, started[0]["session_id"], [s["turn_id"] for s in started]


TWO_TURNS = [ROLEPLAY, "Garrick vous salue.", ROLEPLAY, "Garrick raconte une histoire.",
             {"contradicts": False, "reason": ""}, "Garrick raconte une autre histoire."]


def test_rewind_forgets_the_last_turn_and_its_correction_only():
    svc, sid, (old, last, fix) = linked_play(TWO_TURNS, [{"text": "Bonjour.", "actor": 0}, {"text": "J'écoute.", "actor": 0},
                                                         {"text": "Ce n'est pas la bonne.", "actor": 0, "trigger": "correction"}])
    with pytest.raises(Conflict):
        guard.rewind(svc.engine, sid, old)  # un seul tour annulable (GF-15)
    assert guard.rewind(svc.engine, sid, last) == {"turn_id": last, "removed": 2}  # tour et correction
    assert guard.rewind(svc.engine, sid, last) == {"turn_id": last, "removed": 0}  # rejouable
    assert memory(svc) == [("player", "Lyra: Bonjour."), ("gm", "Garrick vous salue.")]
    with pytest.raises(Conflict):
        guard.rewind(svc.engine, sid, old)  # le tour d'avant ne devient pas annulable à son tour


def test_only_the_linked_table_rewinds(tmp_path):
    e = Env(tmp_path)
    sid = e.create_session(character_refs=[f"characters:character/{e.pc}"]).json()["id"]
    body = {"operation_id": str(uuid.uuid4())}
    for who in ("mj", "ana"):
        assert e.client.post(f"/api/v1/sessions/{sid}/turns/x/rewind", json=body, headers=e.h(who)).status_code == 403
    # La table, elle, atteint la route (identité de service autorisée) : seule l'absence de lien la refuse.
    table = {"Authorization": "Bearer " + e.issuer.mint(sub="service/table", token_use="service", roles=["service"],
                                                        scope=["gm-agents:run"], campaigns={CAMPAIGN: "gm"})}
    refused = e.client.post(f"/api/v1/sessions/{sid}/turns/x/rewind", json=body, headers=table)
    assert refused.status_code == 403 and "linked table" in refused.text
    # Carte X et corrections ne viennent que de la table liée.
    for over in (dict(x_card=True), dict(trigger="correction"), dict(trigger="correction_forced")):
        assert e.turn(sid, **over).status_code == 403, over


def test_the_undoable_turn_stays_out_of_campaign_memory_and_the_summary():
    svc, sid, _ = linked_play(TWO_TURNS[:4], [{"text": "Bonjour.", "actor": 0}, {"text": "J'écoute.", "actor": 0}])
    keeper = svc.turns.campaign_memory
    assert [line for _, line, _ in keeper.pending(sid, 0)] == ["player: Lyra: Bonjour.", "gm: Garrick vous salue."]
    assert len(keeper.pending(sid, 0, final=True)) == 4  # la clôture relève tout : plus rien n'est annulable
    assert [m.seq for m in svc.memory.foldable(sid, "all")] == [1, 2]  # le résumé glissant n'absorbe pas le dernier tour


def test_a_rules_question_keeps_the_previous_turn_undoable():
    question = {"intent": "system", "summary": "PV ?", "target": None, "action_type": "question"}
    svc, sid, (old, last, asked) = linked_play(TWO_TURNS[:4] + [question, "Lyra a 12 PV."], [
        {"text": "Bonjour.", "actor": 0}, {"text": "J'écoute.", "actor": 0}, {"text": "Combien de PV ?", "actor": 0}])
    assert guard.rewind(svc.engine, sid, last) == {"turn_id": last, "removed": 2}
    with pytest.raises(Conflict):
        guard.rewind(svc.engine, sid, old)
