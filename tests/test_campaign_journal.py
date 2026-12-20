"""Journal de campagne en PDF, partie rédaction (CDC Exports PDF, lot 2 : PDF-2, PDF-4, PDF-5 ; acceptation « la version
joueurs ne contient aucun secret, test par rôle avec un secret marqueur »). Même séance de démo que les résumés."""
import uuid

from sqlmodel import Session

from rpg_gm_agents.db import CampaignRecap, NotebookAutoEntry
from tests.test_campaign_memory_keeper import CAMP, HUB_SESSION, memory_requests
from tests.test_campaign_recap import SECRET, closed_demo

PATH = f"/api/v1/campaigns/{CAMP.removeprefix('campaign/')}/journal-texts"
CHAPTER = {"session_ref": f"session/{HUB_SESSION}", "title": "La traversée"}


def journal(e, who="mj", role=None, scope=("gm-agents:journal",)):
    return e.h(who, campaigns={CAMP: role or ("gm" if who == "mj" else "player")}, scope=scope)


def notebook(e):
    with Session(e.services.engine) as db:
        for character, title, content in ((e.pc, "Maëlle", "Elle tient le bac et connaît le gardien."),
                                          (e.pc2, "Maëlle, la passeuse", "Elle tient le bac.")):
            db.add(NotebookAutoEntry(campaign_ref=CAMP, character_id=character, codex_ref="codex:npc/maelle",
                                     kind="npc", title=title, content=content))
        db.add(NotebookAutoEntry(campaign_ref=CAMP, character_id=e.pc, codex_ref="codex:location/quai", kind="place",
                                 title="Le quai", content="Brumeux."))
        db.add(NotebookAutoEntry(campaign_ref=CAMP, character_id=e.pc, codex_ref="codex:noted_item/cle", kind="item",
                                 title="Une clé", content=""))
        db.commit()


def journal_requests(e):
    return [r for r in memory_requests(e) if r.response_schema and r.response_schema.get("title") == "JournalTexts"]


def test_players_version_is_written_from_the_players_view_only(tmp_path):
    e, sid = closed_demo(tmp_path)
    notebook(e)
    with Session(e.services.engine) as db:
        recap = db.get(CampaignRecap, sid).text
    other = {"session_ref": f"session/{uuid.uuid4()}", "title": "Sans résumé"}
    for who in ("ana", "mj"):  # le MJ peut aussi demander la version joueurs : elle reste celle des joueurs
        r = e.client.post(PATH, json={"version": "players", "lang": "fr", "chapters": [CHAPTER, other]},
                          headers=journal(e, who))
        assert r.status_code == 200, r.text
        body = r.json()
        assert SECRET not in r.text
        assert body["chapters"][0] == {"session_ref": CHAPTER["session_ref"], "text": recap,
                                       "bridge": "Puis vint « La traversée »."}
        assert body["chapters"][1] == {"session_ref": other["session_ref"], "text": None, "bridge": None}
        assert body["intro"].startswith("Voici le récit")
        assert body["npcs"] == [{"name": "Maëlle", "text": "Elle tient le bac et connaît le gardien."}]  # la plus complète
        assert body["places"] == [{"name": "Le quai", "text": "Brumeux."}]  # ni objets ni quêtes
    # Le modèle n'a reçu que le résumé joueurs, une seule fois (la seconde demande reprend les mêmes textes).
    sent = journal_requests(e)
    assert len(sent) == 1 and SECRET not in " ".join(m.content or "" for m in sent[0].messages)


def test_players_version_refuses_any_text_from_the_caller(tmp_path):
    e, _ = closed_demo(tmp_path)
    for extra in ({"chapters": [{**CHAPTER, "summary": SECRET}]}, {"chapters": [CHAPTER], "npcs": [{"name": SECRET}]},
                  {"chapters": [CHAPTER], "places": [{"name": SECRET}]}):
        r = e.client.post(PATH, json={"version": "players", "lang": "fr", **extra}, headers=journal(e, "mj"))
        assert r.status_code == 422, r.text
    r = e.client.post(PATH, json={"version": "players", "lang": "fr", "chapters": [CHAPTER, CHAPTER]},
                      headers=journal(e, "ana"))
    assert r.status_code == 422


def test_gm_version_is_for_the_campaign_gm_only(tmp_path):
    e, _ = closed_demo(tmp_path)
    body = {"version": "gm", "lang": "en", "chapters": [{**CHAPTER, "summary": SECRET}],
            "npcs": [{"name": "Le gardien", "text": SECRET}]}
    assert e.client.post(PATH, json=body, headers=journal(e, "ana")).status_code == 403
    stranger = e.h("bob", campaigns={"campaign/" + str(uuid.uuid4()): "gm"}, scope=("gm-agents:journal",))
    assert e.client.post(PATH, json=body, headers=stranger).status_code == 404
    # Scope signé par le hub seul : un jeton ordinaire du MJ ne suffit pas.
    reader = journal(e, "mj", scope=("gm-agents:read", "gm-agents:write", "gm-agents:turn", "gm-agents:run"))
    assert e.client.post(PATH, json=body, headers=reader).status_code == 403
    machine = {"Authorization": "Bearer " + e.issuer.mint(sub="service/table", token_use="service", roles=["service"],
                                                        scope=["gm-agents:journal"], campaigns={CAMP: "gm"})}
    assert e.client.post(PATH, json=body, headers=machine).status_code == 403  # jamais un service
    r = e.client.post(PATH, json=body, headers=journal(e, "mj"))
    assert r.status_code == 200, r.text
    out = r.json()
    # Le hub garde ses propres textes MJ : la réponse n'en renvoie que les liaisons.
    assert out["chapters"] == [{"session_ref": CHAPTER["session_ref"], "text": None, "bridge": "Then came “La traversée”."}]
    assert out["npcs"] == [] and out["places"] == [] and out["intro"].startswith("Here is")


def test_the_book_is_written_without_links_when_the_model_fails(tmp_path):
    e, _ = closed_demo(tmp_path)

    class Down:
        async def structured(self, *args, **kwargs):
            raise RuntimeError("provider down")
    e.services.campaign_journal.llm = Down()
    r = e.client.post(PATH, json={"version": "players", "lang": "fr", "chapters": [CHAPTER]}, headers=journal(e, "ana"))
    assert r.status_code == 200, r.text
    assert r.json()["intro"] is None and r.json()["chapters"][0]["bridge"] is None and r.json()["chapters"][0]["text"]
