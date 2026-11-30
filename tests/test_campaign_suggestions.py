"""Suggestions entre deux séances (CDC mémoire, lot 5 : MC-17, MC-18 ; §14 critère 5 « entre deux séances, le MJ reçoit
les pistes ouvertes et les lieux ratés, et la préparation automatique en tient compte »). Même faux hub et même faux codex
que le lot 1 : après la séance de démo, la piste du gardien est ouverte, le village est raté, la grotte vient ensuite."""
from rpg_gm_agents.agents.memory_keeper import Planned
from rpg_gm_agents.agents.next_session import likely_scenes, open_items
from tests.test_campaign_memory_keeper import DEMO, HUB_SESSION, env, headers, link, memory_requests, play

KEY = f"ai/summary/next-session-{HUB_SESSION}"


def closed_demo(tmp_path, prepare=True):
    e = env(tmp_path)
    e.prepared = []

    async def recorder(owners, lang):
        e.prepared.append((owners, lang))
        return {"counts": {"prepared": len(owners)}}
    if prepare:
        e.services.campaign_memory.prepare = recorder
    sid = play(e, DEMO)
    link(e, sid)
    assert e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e)).status_code == 200
    e.drain()
    return e, sid


def test_after_the_session_the_gm_receives_open_leads_and_missed_places(tmp_path):
    e, _ = closed_demo(tmp_path)
    entry = e.hub.entries[KEY]
    assert entry["kind"] == "summary" and entry["status"] == "open" and entry["lang"] == "fr"
    assert entry["title"] == "Pistes pour la prochaine séance"
    assert "le village de Brumevent" in entry["text"] and "gardien" in entry["text"]  # lieu raté, piste ouverte
    assert "revenir" not in entry["text"]  # une promesse n'est pas une piste à remettre en jeu (MC-17)
    assert "À remettre en jeu" in entry["text"]  # proposition de l'IA pour chaque élément
    asked = [r for r in memory_requests(e) if r.response_schema["title"] == "NextSessionIdeas"]
    assert len(asked) == 1


def test_the_automatic_preparation_starts_with_what_will_probably_be_used(tmp_path):
    e, _ = closed_demo(tmp_path)
    # La suite du scénario (la grotte, après le phare), puis la scène du lieu raté : préparées d'avance (MC-18).
    assert e.prepared == [([("universe/aria", "scene/grotte"), ("universe/aria", "scene/village")], "fr")]


def test_suggestions_are_written_once(tmp_path):
    e, sid = closed_demo(tmp_path)
    before = len(memory_requests(e))
    e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual", final=True))
    assert len(memory_requests(e)) == before and len(e.prepared) == 1


def test_the_model_failing_still_gives_the_list_and_the_preparation(tmp_path):
    e = env(tmp_path)
    e.prepared = []

    async def recorder(owners, lang):
        e.prepared.append(owners)
    e.services.campaign_memory.prepare = recorder
    sid = play(e, DEMO)
    link(e, sid)
    original = e.provider.complete

    async def picky(request):
        if request.response_schema and request.response_schema.get("title") == "NextSessionIdeas":
            from rpg_gm_agents.errors import UpstreamUnavailable
            raise UpstreamUnavailable("down", reason="provider_down")
        return await original(request)
    e.provider.complete = picky
    assert e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e)).status_code == 200
    e.drain()
    entry = e.hub.entries[KEY]
    assert "le village de Brumevent" in entry["text"] and "À remettre en jeu" not in entry["text"]
    assert e.prepared and e.services.campaign_memory.status(sid)["final_done"]


def test_a_preparation_failure_never_blocks_the_memory(tmp_path):
    e = env(tmp_path)

    async def broken(owners, lang):
        raise RuntimeError("codex down")
    e.services.campaign_memory.prepare = broken
    sid = play(e, DEMO)
    link(e, sid)
    assert e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e)).status_code == 200
    e.drain()
    assert KEY in e.hub.entries and e.services.campaign_memory.status(sid)["final_done"]


def test_the_service_prepares_the_scenes_through_the_codex(tmp_path):
    """Câblage réel : l'agent de préparation lit le matériau de ces scènes dans le codex (scope `codex:prepare`)."""
    from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
    e = env(tmp_path)
    seen = []
    previous = e.services.registry._backends["codex"]

    def handler(tool, args, token):
        if tool == "get_preparation_material":
            seen.append((args["universe_id"], args["owner_id"]))
            return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
        return previous.handler(tool, args, token)
    e.services.registry._backends["codex"] = CallableBackend(handler)
    sid = play(e, DEMO)
    link(e, sid)
    assert e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e)).status_code == 200
    e.drain()
    assert seen == [("universe/aria", "scene/grotte"), ("universe/aria", "scene/village")]
    assert e.services.campaign_memory.status(sid)["final_done"]


PLANNED = Planned("scenario/s", [{"id": "scene/a", "location_id": "location/a"}, {"id": "scene/b", "location_id": "location/b"},
                                 {"id": "scene/c", "location_id": "location/c"}, {"id": "scene/d", "location_id": None}],
                  [{"id": "location/a", "name": "A", "order": 0, "scene_id": "codex:scene/a"},
                   {"id": "location/b", "name": "B", "order": 1, "scene_id": "codex:scene/b"},
                   {"id": "location/c", "name": "C", "order": 2, "scene_id": "codex:scene/c"}], [])


def test_open_items_keep_only_open_leads_and_missed_places():
    known = [{"key": "ai/lead/x", "kind": "lead", "title": "X", "status": "open"},
             {"key": "ai/lead/y", "kind": "lead", "title": "Y", "status": "closed"},
             {"key": "ai/lead/z", "kind": "lead", "title": "Z", "status": "open", "removed": True},
             {"key": "ai/place_missed/location/b", "kind": "place_missed", "title": "B", "status": "open",
              "subject_ref": "codex:location/b", "scene_ref": "codex:scene/b"},
             {"key": "ai/promise/p", "kind": "promise", "title": "P", "status": "open"},
             {"key": "gm-op/1", "kind": "lead", "title": "Piste du MJ", "status": "open"}]
    assert [item["title"] for item in open_items(known)] == ["X", "B", "Piste du MJ"]


def test_likely_scenes_follow_the_scenario_then_bring_back_what_was_missed():
    items = [{"kind": "place_missed", "subject_ref": "codex:location/b", "scene_ref": "codex:scene/b"},
             {"kind": "lead", "subject_ref": "codex:location/c", "scene_ref": None},
             {"kind": "lead", "subject_ref": None, "scene_ref": "codex:scene/a"}]
    # Le groupe est allé jusqu'en C : la suite est D ; puis B (raté) ; puis C et A (lieux ou scènes des pistes).
    assert likely_scenes(items, PLANNED, {"codex:location/a", "codex:location/c"}) == ["scene/d", "scene/b", "scene/c",
                                                                                     "scene/a"]
    assert likely_scenes([], PLANNED, set()) == ["scene/a"]  # rien de visité : le début du scénario
    assert likely_scenes([], Planned(), set()) == []
