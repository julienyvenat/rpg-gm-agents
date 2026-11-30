"""Suggestions entre deux séances (CDC mémoire, lot 5 : MC-17, MC-18 ; §14 critère 5 « entre deux séances, le MJ reçoit
les pistes ouvertes et les lieux ratés, et la préparation automatique en tient compte »). Même faux hub et même faux codex
que le lot 1 : après la séance de démo, la piste du gardien est ouverte, le village est raté, la grotte vient ensuite."""
from sqlmodel import Session

from rpg_gm_agents.agents.memory_keeper import Planned
from rpg_gm_agents.agents.next_session import TEXT_MAX, entry, likely_scenes, open_items
from rpg_gm_agents.db import CampaignMemoryCursor
from tests.test_campaign_memory_keeper import DEMO, HUB_SESSION, env, headers, link, memory_requests, play

KEY = f"ai/summary/next-session-{HUB_SESSION}"
LIKELY = [("universe/aria", "scene/grotte"), ("universe/aria", "scene/village")]


def recorder(e, fail=()):
    """Faux agent de préparation : même rapport que `PreparationService.run`."""
    e.prepared = []

    async def prepare(owners, lang):
        e.prepared.append((owners, lang))
        return {"results": [{"universe_id": u, "owner_id": o, "outcome": "unavailable" if o in fail else "prepared"}
                            for u, o in owners]}
    e.services.campaign_memory.prepare = prepare


def close(e, texts=DEMO, lang="fr"):
    sid = play(e, texts, lang)
    link(e, sid)
    assert e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e)).status_code == 200
    e.drain()
    return sid


def closed_demo(tmp_path, **kw):
    e = env(tmp_path)
    recorder(e, **kw)
    return e, close(e)


def test_after_the_session_the_gm_receives_open_leads_and_missed_places(tmp_path):
    e, _ = closed_demo(tmp_path)
    entry = e.hub.entries[KEY]
    assert entry["kind"] == "summary" and entry["status"] == "open" and entry["lang"] == "fr"
    assert entry["title"] == "Pistes pour la prochaine séance"
    assert "le village de Brumevent" in entry["text"] and "gardien" in entry["text"]  # lieu raté, piste ouverte
    assert "revenir" not in entry["text"]  # une promesse n'est pas une piste à remettre en jeu (MC-17)
    lines = entry["text"].split("\n")
    assert len(lines) == 2 and all("À remettre en jeu" in line for line in lines)  # une proposition par élément
    asked = [r for r in memory_requests(e) if r.response_schema["title"] == "NextSessionIdeas"]
    assert len(asked) == 1


def test_the_automatic_preparation_starts_with_what_will_probably_be_used(tmp_path):
    e, sid = closed_demo(tmp_path)
    # La suite du scénario (la grotte, après le phare), puis la scène du lieu raté : préparées d'avance (MC-18).
    assert e.prepared == [(LIKELY, "fr")]
    state = e.services.campaign_memory.status(sid)["next_session_preparation"]
    assert state == {"scenes": [], "done": True, "attempts": 0, "last_error": None}


def test_an_english_session_is_prepared_in_the_language_of_the_preparation(tmp_path):
    """Le contenu préparé est celui de l'univers de base, commun à toutes les campagnes : une séance en anglais ne le
    fait jamais repréparer dans sa langue."""
    e = env(tmp_path)
    recorder(e)
    close(e, lang="en")
    entry = e.hub.entries[KEY]
    assert entry["title"] == "Leads for the next session" and entry["lang"] == "en"
    assert "Missed place: le village de Brumevent" in entry["text"]
    assert e.prepared == [(LIKELY, "fr")]


def test_suggestions_and_preparation_happen_once_and_respect_the_gm(tmp_path):
    e, sid = closed_demo(tmp_path)
    e.hub.correct(KEY, text="Ma liste à moi")  # correction du MJ (vue mémoire de la table)
    with Session(e.services.engine) as db:  # passage de fin de séance rejoué (arrêt brutal avant la fin du passage)
        cursor = db.get(CampaignMemoryCursor, sid)
        cursor.final_done = False
        db.add(cursor)
        db.commit()
    before = len(memory_requests(e))
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual", final=True))
    e.drain()
    assert report["final_done"]
    titles = [r.response_schema["title"] for r in memory_requests(e)[before:]]
    assert "NextSessionIdeas" not in titles and e.hub.entries[KEY]["text"] == "Ma liste à moi"
    assert len(e.prepared) == 1


def test_the_model_failing_still_gives_the_list(tmp_path):
    e = env(tmp_path)
    recorder(e)
    original = e.provider.complete

    async def picky(request):
        if request.response_schema and request.response_schema.get("title") == "NextSessionIdeas":
            from rpg_gm_agents.errors import UpstreamUnavailable
            raise UpstreamUnavailable("down", reason="provider_down")
        return await original(request)
    e.provider.complete = picky
    sid = close(e)
    entry = e.hub.entries[KEY]
    assert "le village de Brumevent" in entry["text"] and "À remettre en jeu" not in entry["text"]
    assert e.prepared == [(LIKELY, "fr")] and e.services.campaign_memory.status(sid)["final_done"]


def test_a_failed_preparation_never_blocks_the_memory_and_is_caught_up(tmp_path):
    e = env(tmp_path)
    recorder(e)
    working = e.services.campaign_memory.prepare

    async def broken(owners, lang):
        raise RuntimeError("codex down")
    e.services.campaign_memory.prepare = broken
    sid = close(e)
    status = e.services.campaign_memory.status(sid)
    assert KEY in e.hub.entries and status["final_done"]
    assert status["next_session_preparation"] == {"scenes": ["scene/grotte", "scene/village"], "done": False,
                                                  "attempts": 1, "last_error": "RuntimeError"}
    e.services.campaign_memory.prepare = working
    e.client.portal.call(lambda: e.services.campaign_memory.catch_up())
    assert e.prepared == [(LIKELY, "fr")]
    assert e.services.campaign_memory.status(sid)["next_session_preparation"]["done"]


def test_only_the_scenes_that_failed_are_prepared_again(tmp_path):
    e, sid = closed_demo(tmp_path, fail=("scene/village",))
    state = e.services.campaign_memory.status(sid)["next_session_preparation"]
    assert state == {"scenes": ["scene/village"], "done": False, "attempts": 1, "last_error": "unavailable"}
    recorder(e)
    e.client.portal.call(lambda: e.services.campaign_memory.catch_up())
    assert e.prepared == [([("universe/aria", "scene/village")], "fr")]


def test_with_nothing_open_the_gm_is_told_so_and_the_scenario_start_is_prepared(tmp_path):
    e = env(tmp_path)
    recorder(e)
    close(e, texts=["Je regarde l'horizon."])
    assert e.hub.entries[KEY]["text"] == "Aucune piste ouverte ni lieu raté."
    assert not [r for r in memory_requests(e) if r.response_schema["title"] == "NextSessionIdeas"]
    assert e.prepared == [([("universe/aria", "scene/quai")], "fr")]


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
    sid = close(e)
    assert seen == LIKELY
    status = e.services.campaign_memory.status(sid)
    assert status["final_done"] and status["next_session_preparation"]["last_error"] == "service_unavailable"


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


def test_the_entry_keeps_whole_lines_within_the_hub_limit():
    items = [{"id": str(n), "kind": "lead", "title": "T" * 200} for n in range(1, 13)]
    text = entry(items, {str(n): "I" * 300 for n in range(1, 13)}, HUB_SESSION, lang="fr")["text"]
    assert len(text) <= TEXT_MAX and all(line.endswith("I" * 300) for line in text.split("\n"))
