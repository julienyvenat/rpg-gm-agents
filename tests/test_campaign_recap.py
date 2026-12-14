"""Résumés de fin de séance (CDC mémoire, lot 2 : MC-1, MC-7 à MC-11 ; §13 « par rôle : le résumé joueurs ne contient
aucun secret ; la mémoire complète n'est jamais exposée aux joueurs »). Même faux hub et même faux codex que le lot 1."""
import uuid

from sqlmodel import Session

from rpg_gm_agents.db import CampaignRecap
from tests.test_campaign_memory_keeper import CAMP, DEMO, HUB_SESSION, env, headers, link, memory_requests, play

SECRET = "Le gardien du phare est le chef du culte"


def closed_demo(tmp_path):
    """Séance de démo close, avec une note réservée au MJ (secret) dans la transcription."""
    e = env(tmp_path)
    sid = play(e, DEMO)
    e.services.memory.append(sid, "gm", SECRET, visibility="gm")
    link(e, sid)
    assert e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e)).status_code == 200
    e.drain()
    return e, sid


def test_session_end_writes_the_gm_summary_to_the_memory_and_a_light_player_recap(tmp_path):
    e, sid = closed_demo(tmp_path)
    summary = e.hub.entries[f"ai/summary/session-{HUB_SESSION}"]
    assert summary["kind"] == "summary" and summary["lang"] == "fr" and SECRET in summary["text"]  # MJ : tout
    with Session(e.services.engine) as db:
        recap = db.get(CampaignRecap, sid)
    assert recap.campaign_ref == CAMP and recap.hub_session_id == HUB_SESSION and recap.lang == "fr"
    assert recap.text.startswith("Précédemment dans la campagne") and len(recap.text) <= 600  # court (MC-7)
    assert SECRET not in recap.text  # MC-8
    # La requête du résumé joueurs ne contient que la vue joueurs : le secret n'a même pas été envoyé au modèle.
    player_request = [r for r in memory_requests(e) if r.response_schema["title"] == "PlayerRecap"]
    assert len(player_request) == 1 and SECRET not in " ".join(m.content or "" for m in player_request[0].messages)


def test_summaries_are_written_once(tmp_path):
    e, sid = closed_demo(tmp_path)
    before = len(memory_requests(e))
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual", final=True))
    assert report["outcome"] == "unchanged" and len(memory_requests(e)) == before


def test_players_read_the_previous_recap_never_the_memory(tmp_path):
    e, sid = closed_demo(tmp_path)
    with Session(e.services.engine) as db:
        text = db.get(CampaignRecap, sid).text
    nxt = play(e, [])
    for who in ("mj", "ana"):  # MJ et joueurs (MC-11)
        r = e.client.get(f"/api/v1/sessions/{nxt}/recap", headers=headers(e, who))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["text"] == text and body["session_ref"] == f"session/{HUB_SESSION}" and SECRET not in r.text
        r = e.client.get(f"/api/v1/campaigns/{CAMP.removeprefix('campaign/')}/recap", headers=headers(e, who))
        assert r.status_code == 200 and r.json()["text"] == text
    # La séance résumée n'a pas de « précédemment » : rien avant elle.
    assert e.client.get(f"/api/v1/sessions/{sid}/recap", headers=headers(e)).status_code == 404
    # La mémoire complète et l'état du relevé restent réservés au MJ.
    assert e.client.get(f"/api/v1/sessions/{nxt}/memory", headers=headers(e, "ana")).status_code == 403
    other = "campaign/" + str(uuid.uuid4())
    stranger = e.h("ana", campaigns={other: "gm"}, scope=("gm-agents:turn",))
    assert e.client.get(f"/api/v1/campaigns/{CAMP.removeprefix('campaign/')}/recap", headers=stranger).status_code == 404


def test_the_ai_gm_narrator_uses_the_player_recap_not_the_memory(tmp_path):
    e, sid = closed_demo(tmp_path)
    with Session(e.services.engine) as db:
        text = db.get(CampaignRecap, sid).text
    play(e, ["Je regarde autour de moi."])
    narration = [r for r in e.provider.requests if r.role == "narrator"][-1]
    prompt = " ".join(m.content or "" for m in narration.messages)
    assert "PREVIOUSLY IN THE CAMPAIGN" in prompt and text in prompt
    assert SECRET not in prompt


def test_the_table_of_a_human_gm_reads_the_campaign_recap_for_a_member(tmp_path):
    """MJ humain : pas de session de MJ IA liée, la table lit le résumé de la campagne pour le membre qui regarde."""
    e, sid = closed_demo(tmp_path)
    url = f"/api/v1/campaigns/{CAMP.removeprefix('campaign/')}/recap"

    def table(**claims):
        return {"Authorization": "Bearer " + e.issuer.mint(**{"sub": "service/table", "token_use": "service",
                "roles": ["service"], "scope": ["gm-agents:run"], "campaigns": {CAMP: "gm"}, **claims})}
    r = e.client.get(url, params={"subject_sub": "user/ana"}, headers=table())
    assert r.status_code == 200 and r.json()["session_ref"] == f"session/{HUB_SESSION}" and SECRET not in r.text
    assert e.client.get(url, params={"subject_sub": "user/" + str(uuid.uuid4())}, headers=table()).status_code == 404
    assert e.client.get(url, headers=table()).status_code == 404  # toujours pour un membre nommé
    assert e.client.get(url, params={"subject_sub": "user/ana"}, headers=table(sub="service/gm-agents")).status_code == 403
    assert e.client.get(url, params={"subject_sub": "user/ana"}, headers=headers(e, "ana")).status_code == 403


def test_the_table_of_an_ai_gm_reads_the_session_recap_with_its_own_scope(tmp_path):
    """MJ IA : la table (jeton `gm-agents:run`) lit le résumé de la séance liée pour le membre qui regarde."""
    from types import SimpleNamespace

    from rpg_gm_agents.table_dice import TableLink
    e, sid = closed_demo(tmp_path)
    nxt, table_id = play(e, []), str(uuid.uuid4())
    with Session(e.services.engine) as db:
        db.add(TableLink(session_id=nxt, table_session_id=table_id, campaign_ref=CAMP))
        db.commit()
    seen = []

    async def authorize(principal, table, subject, **kw):
        seen.append((principal.sub, table, subject, kw.get("need_gm", False)))
        return SimpleNamespace(stamp="s", context={})  # contexte du hub, lu pour la démo (lot 4 du Parcours)
    e.services.bridge.authorize, e.services.bridge.verify_binding = authorize, lambda game, authority: None
    token = e.issuer.mint(sub="service/table", token_use="service", roles=["service"], scope=["gm-agents:run"],
                          campaigns={CAMP: "gm"})
    r = e.client.get(f"/api/v1/sessions/{nxt}/recap", params={"subject_sub": "user/ana"},
                     headers={"Authorization": "Bearer " + token})
    assert r.status_code == 200 and r.json()["session_ref"] == f"session/{HUB_SESSION}"
    assert seen == [("service/table", table_id, "user/ana", False)]  # un joueur peut le relire (MC-11)
