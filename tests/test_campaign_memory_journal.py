"""Mémoire d'une partie à MJ humain (CDC mémoire, MC-4, MC-7 à MC-10) : pas de transcription du MJ IA, la mémoire est
relevée dans le journal de la séance du hub, annoncée par la table ; mêmes clés, mêmes résumés, même rattrapage."""
import uuid

from sqlmodel import Session

from rpg_gm_agents.db import CampaignRecap
from tests.test_campaign_memory_keeper import CAMP, env, headers, memory_requests

SECRET = "Le gardien du phare est le chef du culte"


def entry(kind, visibility, text, actor):
    return {"id": str(uuid.uuid4()), "type": kind, "text": text, "visibility": visibility, "sender_ref": "service/table",
            "data": {"actor_sub": actor, "source_ref": "table:table/x"}}


def human_table(tmp_path, gm_type="human"):
    e = env(tmp_path)
    hub_id = str(uuid.uuid4())
    e.hub.sessions.add(hub_id)
    e.hub.logs[hub_id] = [
        entry("narration", "public", "Vous débarquez sur le quai, où Maëlle vous attend.", "user/mj"),
        entry("message", "public", "Merci Maëlle pour la traversée, tu es une amie.", "user/ana"),
        entry("narration", "public", "Vous montez directement au phare.", "user/mj"),
        entry("message", "public", "Je me demande où est passé le gardien ?", "user/ana"),
        entry("message", "gm", SECRET, "user/mj")]

    async def context(table_id):
        assert table_id == hub_id
        return {"campaign_ref": CAMP, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1",
                "gm_type": gm_type, "session": {"id": "session/" + hub_id, "state": "running", "names": {"fr": "Séance 2"}},
                "participants": [], "total": 0}
    e.services.bridge.context = context
    return e, hub_id


def table(e, **claims):
    return {"Authorization": "Bearer " + e.issuer.mint(**{"sub": "service/table", "token_use": "service",
            "roles": ["service"], "scope": ["gm-agents:run"], "campaigns": {CAMP: "gm"}, **claims})}


def test_a_human_gm_session_fills_the_memory_from_the_hub_log_without_any_gm_action(tmp_path):
    e, hub_id = human_table(tmp_path)
    url = f"/api/v1/hub-sessions/{hub_id}/memory/scene-end"
    r = e.client.post(url, headers=table(e), json={"next_scene_ref": "Le quai"})  # la table annonce la séance
    assert r.status_code == 202 and r.json()["scheduled"] and r.json()["pending_messages"] is None
    e.drain()
    hub, memory = e.hub, e.services.campaign_memory
    npcs, visited = hub.by_kind("npc"), hub.by_kind("place_visited")
    assert npcs["codex:npc/maelle"]["attitude"] == "friendly" and "codex:npc/gardien" in npcs
    assert set(visited) == {"codex:location/quai", "codex:location/phare"}
    assert [lead["status"] for lead in hub.by_kind("lead").values()] == ["open"]  # la question d'Ana
    assert all(row["session_ref"] == "session/" + hub_id and row["lang"] == "fr" for row in hub.entries.values())
    assert memory.status(hub_id)["upto_seq"] == 5
    # Fin de séance vue au hub : lieux ratés, résumé MJ et résumé joueurs, par le rattrapage.
    hub.state = "closed"
    reports = e.client.portal.call(lambda: memory.catch_up(idle_s=3600))
    assert [r["outcome"] for r in reports] == ["recorded"] and reports[0]["final_done"]
    assert set(hub.by_kind("place_missed")) == {"codex:location/village"}
    assert SECRET in hub.entries[f"ai/summary/session-{hub_id}"]["text"]  # MJ : tout le journal
    with Session(e.services.engine) as db:
        recap = db.get(CampaignRecap, hub_id)
    assert recap.campaign_ref == CAMP and recap.text.startswith("Précédemment dans la campagne") and SECRET not in recap.text
    asked = [r for r in memory_requests(e) if r.response_schema["title"] == "PlayerRecap"]
    assert SECRET not in " ".join(m.content or "" for m in asked[0].messages)  # jamais envoyé au modèle (MC-8)
    # MC-10, MJ humain : la table lit le résumé de la campagne pour un membre, au choix du MJ.
    read = e.client.get(f"/api/v1/campaigns/{CAMP.removeprefix('campaign/')}/recap", params={"subject_sub": "user/ana"},
                        headers=table(e))
    assert read.status_code == 200 and read.json()["text"] == recap.text
    assert e.client.portal.call(lambda: memory.catch_up(idle_s=0)) == []  # rien à refaire


def test_the_log_is_read_again_only_after_idle_time_during_play(tmp_path):
    e, hub_id = human_table(tmp_path)
    e.client.post(f"/api/v1/hub-sessions/{hub_id}/memory/scene-end", headers=table(e), json={})
    e.drain()
    memory = e.services.campaign_memory
    assert e.client.portal.call(lambda: memory.catch_up(idle_s=3600)) == []  # relu il y a moins de idle_s
    e.hub.logs[hub_id].append(entry("narration", "public", "Le gardien surgit dans la grotte.", "user/mj"))
    reports = e.client.portal.call(lambda: memory.catch_up(idle_s=0))
    assert [r["batches"] for r in reports] == [1] and memory.status(hub_id)["upto_seq"] == 6


def test_only_the_table_announces_a_human_gm_session(tmp_path):
    e, hub_id = human_table(tmp_path)
    url = f"/api/v1/hub-sessions/{hub_id}/memory/scene-end"
    assert e.client.post(url, headers=headers(e), json={}).status_code == 403  # un utilisateur, même MJ
    assert e.client.post(url, headers=table(e, sub="service/gm-agents"), json={}).status_code == 403
    assert e.client.post(url, headers=table(e, campaigns={}), json={}).status_code == 404
    (tmp_path / "ai").mkdir()
    e2, ai_id = human_table(tmp_path / "ai", gm_type="ai")
    r = e2.client.post(f"/api/v1/hub-sessions/{ai_id}/memory/scene-end", headers=table(e2), json={})
    assert r.status_code == 409  # MJ IA : la session liée a sa propre transcription
    assert not e.hub.entries and not e2.hub.entries


def test_summaries_of_a_long_session_read_its_end(tmp_path, monkeypatch):
    import rpg_gm_agents.campaign_memory as module
    monkeypatch.setattr(module, "MAX_JOURNAL", 3)
    e, hub_id = human_table(tmp_path)
    e.hub.logs[hub_id].append(entry("narration", "public", "Le gardien surgit enfin dans la grotte.", "user/mj"))
    memory = e.services.campaign_memory
    subject = memory.subject(hub_id) if memory.subject(hub_id) else None
    if subject is None:
        memory.register(hub_id, {"campaign_ref": CAMP, "universe_ref": "codex:universe/aria",
                                 "edition_id": "dnd5e-srd-5.2.1", "session": {"names": {"fr": "x"}}})
        subject = memory.subject(hub_id)
    gm_view, public = e.client.portal.call(lambda: memory.views(memory._ctx(subject), subject))
    assert gm_view.lines[-1].endswith("grotte.") and len(gm_view.lines) == 3
    assert not any("traversée" in line for line in gm_view.lines)  # le début de la séance n'est plus lu


def hub_reads(e):
    return sum(tool == "get_session_context" for tool, _ in e.hub.calls)


def test_a_quiet_session_is_checked_at_the_hub_at_most_once_per_default_sweep(tmp_path, monkeypatch):
    """YVE-516 : la démo balaie toutes les 10 s ; une séance active voit sa clôture lue au hub à chaque balayage, une
    séance calme au plus une fois par HUB_RECHECK_S (le balayage par défaut). Des dizaines de séances restées ouvertes
    chargeaient le hub et ralentissaient l'ouverture des tables."""
    from types import SimpleNamespace

    import rpg_gm_agents.campaign_memory as module
    clock = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))  # l'horloge du module seule
    e, hub_id = human_table(tmp_path)
    e.client.post(f"/api/v1/hub-sessions/{hub_id}/memory/scene-end", headers=table(e), json={})  # la table annonce
    e.drain()
    memory = e.services.campaign_memory
    sweep = lambda: e.client.portal.call(lambda: memory.catch_up(idle_s=3600))  # noqa: E731
    before = hub_reads(e)
    sweep(), sweep()
    assert hub_reads(e) == before + 2  # active : à chaque balayage
    clock[0] += module.IDLE_S + 1  # plus d'annonce de la table : calme
    sweep(), sweep(), sweep()
    assert hub_reads(e) == before + 3  # une seule lecture, puis rien avant HUB_RECHECK_S
    e.hub.state = "closed"
    assert sweep() == []
    clock[0] += module.HUB_RECHECK_S
    reports = sweep()  # la clôture est vue au plus HUB_RECHECK_S plus tard
    assert [r["outcome"] for r in reports] == ["recorded"] and reports[0]["final_done"]


def test_a_human_gm_session_announced_long_ago_is_abandoned_but_its_closing_is_still_seen(tmp_path, monkeypatch):
    """Chaque relecture du journal date le curseur : l'abandon (STALE_S) se compte depuis la dernière annonce de la
    table. Une séance abandonnée n'a plus son journal relu, mais sa clôture est encore lue au hub une fois par
    STALE_RECHECK_S : close après 14 jours de pause, elle a quand même son passage final."""
    from datetime import timedelta
    from types import SimpleNamespace

    import rpg_gm_agents.campaign_memory as module
    from rpg_gm_agents.db import MemoryJournalSession, utcnow
    clock = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    e, hub_id = human_table(tmp_path)
    e.client.post(f"/api/v1/hub-sessions/{hub_id}/memory/scene-end", headers=table(e), json={})
    e.drain()
    with Session(e.services.engine) as db:
        row = db.get(MemoryJournalSession, hub_id)
        row.created_at = utcnow() - timedelta(seconds=module.STALE_S + 60)
        db.add(row)
        db.commit()
    clock[0] += module.IDLE_S + 1
    memory = e.services.campaign_memory
    sweep = lambda: e.client.portal.call(lambda: memory.catch_up(idle_s=0))  # noqa: E731
    before = hub_reads(e)
    assert sweep() == []  # journal plus relu
    assert hub_reads(e) == before + 1  # clôture lue une fois
    clock[0] += module.HUB_RECHECK_S
    assert sweep() == [] and hub_reads(e) == before + 1  # puis pas avant STALE_RECHECK_S
    e.hub.state = "closed"
    clock[0] += module.STALE_RECHECK_S
    assert [r["final_done"] for r in sweep()] == [True]
