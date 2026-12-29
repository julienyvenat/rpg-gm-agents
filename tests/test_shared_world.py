"""Monde partagé entre campagnes (CDC « Partage d'univers », lot 3 : PU-9, PU-10, PU-12 ; §13 « un événement validé
dans la campagne A apparaît à la séance suivante de la campagne B »). Même faux hub et même faux codex que la mémoire de
campagne, plus les outils du monde partagé du codex."""
import json

from sqlmodel import Session

from rpg_gm_agents.agents import world_events
from rpg_gm_agents.db import WorldNewsDelivery
from rpg_gm_agents.llm.types import LLMResponse, Usage
from rpg_gm_agents.mcp_clients.backend import ToolResult
from tests.test_campaign_memory_keeper import CAMP, HUB_SESSION, env, headers, memory_requests, play
from tests.test_campaign_suggestions import close, recorder

FACT = {"key": "ai/fact/dragon-dead", "kind": "fact", "title": "Le dragon du nord est mort",
        "text": "Le groupe a tué Vorgath dans son antre ; le roi les a payés en secret.", "subject_ref": "codex:npc/dragon",
        "status": "closed", "lang": "fr", "session_ref": "session/" + HUB_SESSION, "removed": False, "clock": 0}
NEWS = {"world_id": "world/one", "name": "Royaume", "upto_seq": 3, "items": [
    {"id": "event/" + "a" * 32, "title": "Le dragon du nord est mort", "summary": "SECRET_MJ : tué par la campagne du nord.",
     "rumor": "On dit que le grand dragon du nord est tombé.", "resource_ids": ["npc/dragon"], "seq": 3, "origin": "other"}]}


class World:
    """Outils du monde partagé du faux codex ; `news` None : la campagne n'est dans aucun monde (not_found)."""

    def __init__(self, e, news=None):
        self.news, self.calls, self.down = news, [], False
        backend = e.services.registry._backends["codex"]
        inner = backend.handler

        def handler(tool, args, token):
            if tool not in ("get_world_news", "mark_world_news_seen", "propose_world_events"):
                return inner(tool, args, token)
            assert args["universe_id"] == "universe/aria" and args["campaign_ref"] == CAMP
            self.calls.append((tool, args))
            if self.down:
                return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
            if self.news is None:
                return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
            if tool == "get_world_news":
                return self.news
            if tool == "mark_world_news_seen":
                return {"world_id": "world/one", "seen_seq": args["upto_seq"]}
            return {"created": [{"id": "event/" + "b" * 32, **p} for p in args["proposals"]], "skipped": []}
        backend.handler = handler

    def tools(self, name):
        return [args for tool, args in self.calls if tool == name]


def answer_world_events(e, events):
    original = e.provider.complete

    async def complete(request):
        if request.response_schema and request.response_schema.get("title") == "WorldEvents":
            e.provider.requests.append(request)
            return LLMResponse(content=json.dumps({"events": events}), usage=Usage(10, 10), model="fake")
        return await original(request)
    e.provider.complete = complete


def seed_fact(e, **changes):
    entry = {**FACT, **changes}
    e.hub.entries[entry["key"]] = entry


def test_facts_of_the_session_become_proposals_for_the_campaign_gm(tmp_path):
    e = env(tmp_path)
    recorder(e)
    world = World(e, NEWS)
    answer_world_events(e, [{"id": "1", "title": "Le dragon est mort", "summary": "Vorgath a été tué dans son antre.",
                             "rumor": "Le dragon du nord ne vole plus."}])
    seed_fact(e)
    seed_fact(e, key="ai/fact/old", session_ref="session/other")  # relevé à une autre séance : déjà traité
    sid = close(e)
    asked = [r for r in memory_requests(e) if r.response_schema and r.response_schema.get("title") == "WorldEvents"]
    assert len(asked) == 1
    shown = asked[0].messages[-1].content
    assert "Vorgath" in shown and "ai/fact/old" not in shown and "npc/dragon" not in shown  # le modèle ne voit aucun id
    [sent] = world.tools("propose_world_events")
    assert sent["proposals"] == [{"title": "Le dragon est mort", "summary": "Vorgath a été tué dans son antre.",
                                  "rumor": "Le dragon du nord ne vole plus.", "resource_ids": ["npc/dragon"],
                                  "origin_key": world_events.origin_key("ai/fact/dragon-dead")}]
    assert e.services.campaign_memory.status(sid)["counts"]["world_events"] == 1


def test_a_campaign_outside_any_shared_world_costs_no_model_call(tmp_path):
    e = env(tmp_path)
    recorder(e)
    world = World(e, None)
    seed_fact(e)
    sid = close(e)
    assert not [r for r in memory_requests(e) if r.response_schema and r.response_schema.get("title") == "WorldEvents"]
    assert world.tools("propose_world_events") == [] and e.services.campaign_memory.status(sid)["final_done"]


def test_next_session_of_b_hears_the_rumor_never_the_gm_summary(tmp_path):
    e = env(tmp_path)
    world = World(e, NEWS)
    sid = play(e, ["Nous entrons dans la taverne.", "Nous écoutons les conversations."])
    narrated = [r for r in e.provider.requests if r.role == "narrator"]
    text = "\n".join(str(m.content) for r in narrated for m in r.messages)
    assert "On dit que le grand dragon du nord est tombé." in text and "NEWS FROM THE WIDER WORLD" in text
    assert "SECRET_MJ" not in text  # le résumé destiné aux MJ n'entre jamais dans la narration
    # Lues une fois par séance, puis marquées vues jusqu'au dernier événement reçu.
    assert len(world.tools("get_world_news")) == 1 and world.tools("mark_world_news_seen") == [
        {"universe_id": "universe/aria", "campaign_ref": CAMP, "upto_seq": 3}]
    with Session(e.services.engine) as db:
        assert db.get(WorldNewsDelivery, sid).rumors == "- On dit que le grand dragon du nord est tombé."


def test_codex_down_the_session_goes_on_and_the_news_stay_unseen(tmp_path):
    e = env(tmp_path)
    world = World(e, NEWS)
    world.down = True
    play(e, ["Nous entrons dans la taverne."])
    assert len(world.tools("get_world_news")) == 1 and world.tools("mark_world_news_seen") == []


def test_helpers():
    known = [FACT, {**FACT, "key": "ai/fact/x", "removed": True}, {**FACT, "key": "ai/lead/y", "kind": "lead"}]
    assert [item["key"] for item in world_events.facts(known, HUB_SESSION)] == ["ai/fact/dragon-dead"]
    assert world_events.resource_ids("codex:npc/dragon") == ["npc/dragon"]
    assert world_events.resource_ids("codex:scene/antre") == [] and world_events.resource_ids("Vorgath") == []
    key = world_events.origin_key("ai/fact/une clé è")
    assert key.startswith("memory/") and len(key) == 47 and key == world_events.origin_key("ai/fact/une clé è")
    assert world_events.rumors([{"rumor": "Un\nbruit", "seq": 4}, {"rumor": "", "seq": 5}, {"summary": "secret", "seq": 6}]) == (
        "- Un bruit", 6)
    # Ce qui ne tient pas dans le contexte n'est pas marqué vu : la séance suivante l'entendra.
    many = [{"rumor": "x" * 900, "seq": 1}, {"rumor": "y" * 900, "seq": 2}]
    assert world_events.rumors(many) == ("- " + "x" * 900, 1)


def session(e):
    created = e.client.post("/api/v1/sessions", headers=headers(e), json={
        "campaign_ref": CAMP, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1", "lang": "fr",
        "character_refs": [f"characters:character/{e.pc}", f"characters:character/{e.pc2}"]})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def test_a_consultation_or_a_human_gm_turn_never_takes_the_news(tmp_path):
    """Revue : les nouvelles « à voir » d'une partie à MJ humain restent pour lui (Studio) ; une consultation est sans effet."""
    e = env(tmp_path)
    world = World(e, NEWS)
    sid = session(e)
    consult = e.client.post("/api/v1/consult/narrator", json={"session_id": sid, "text": "Décris l'auberge"},
                            headers=e.h("mj", campaigns={CAMP: "gm"}, scope=("gm-agents:consult",)))
    assert consult.status_code == 200, consult.text
    assert e.turn(sid, text="Je regarde autour", extra=headers(e), mode="human_gm").status_code == 200
    assert world.calls == []
