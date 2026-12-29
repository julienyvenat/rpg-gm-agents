"""Mémoire de campagne et transcription de la séance (CDC mémoire v1.2, MC-21 ; MC-6, MC-8) : la transcription faite la nuit
par rpg-media (`get_session_transcript`, MJ seul) sert à la mémoire et au résumé MJ, jamais au résumé joueurs, une seule
fois par séance, rattrapée par le balayage après la passe de fin de séance."""
import copy
import logging

from sqlmodel import Session

from rpg_gm_agents.db import CampaignRecap
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from tests.test_campaign_memory_keeper import CAMP, DEMO, HUB_SESSION, env, headers, link, memory_requests, play

SECRET = "Le gardien est le chef du culte, ne le dites pas aux joueurs"
LINES = [
    {"at": "2026-12-29T20:14:03+00:00", "speaker_sub": "user/ana", "speaker": "Ana (Ysolde)",
     "text": "Où est Tobias, le marchand du village ?"},
    {"at": "2026-12-29T20:14:30+00:00", "speaker_sub": "user/mj", "speaker": "Julien", "text": SECRET},
]


class FakeMedia:
    """`get_session_transcript` de rpg-media : `not_found` sans enregistrement, `transcript` nul tant que non `done`."""

    def __init__(self):
        self.status, self.lines, self.down = None, LINES, False
        self.calls: list[dict] = []

    def handler(self, tool, args, token):
        assert tool == "get_session_transcript" and token == "T-media"
        self.calls.append(copy.deepcopy(args))
        assert args == {"campaign_ref": CAMP, "session_ref": "hub:session/" + HUB_SESSION}
        if self.down:
            return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
        if self.status is None:
            return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
        view = {"recording_id": "rec", "campaign_ref": CAMP, "session_ref": args["session_ref"], "lang": "fr",
                "status": self.status, "error_code": None, "transcript": None}
        if self.status == "done":
            view["transcript"] = {"lang": "fr", "provider": "fake", "model": "fake", "lines": copy.deepcopy(self.lines)}
        return view


def finished(tmp_path):
    """Séance de démo close, passe de fin de séance faite ; rpg-media branché sur un faux enregistrement."""
    e = env(tmp_path)
    e.media = FakeMedia()
    e.services.registry._backends["media"] = CallableBackend(e.media.handler)
    e.services.registry._tokens._tokens["rpg-media"] = "T-media"
    sid = play(e, DEMO)
    link(e, sid)
    e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e))
    e.drain()
    assert e.services.campaign_memory.status(sid)["final_done"]
    return e, sid


def sweep(e, **kwargs):
    return e.client.portal.call(lambda: e.services.campaign_memory.catch_up(idle_s=3600, transcript_s=0, **kwargs))


def schemas(e):
    return [r.response_schema["title"] for r in memory_requests(e)]


def test_a_finished_transcript_feeds_the_memory_and_the_gm_summary_once(tmp_path):
    e, sid = finished(tmp_path)
    e.media.status = "done"
    before = len(memory_requests(e))
    reports = sweep(e)
    assert [r["reason"] for r in reports] == ["transcript"] and reports[0]["outcome"] == "recorded"
    sent = memory_requests(e)[before:]
    assert [r.response_schema["title"] for r in sent] == ["MemoryObservations", "GMSessionSummary"]
    observed = sent[0].messages[-1].content
    assert "player: Ana (Ysolde): Où est Tobias, le marchand du village ?" in observed  # avec « qui parle »
    assert "gm: Julien: " + SECRET in observed
    assert "codex:npc/tobias" in e.hub.by_kind("npc") and any("tobias" in k for k in e.hub.by_kind("lead")
                                                              or [k for k in e.hub.entries if "lead" in k])
    summary = e.hub.entries[f"ai/summary/session-{HUB_SESSION}"]
    assert "Où est Tobias" in summary["text"] and SECRET in summary["text"]  # le résumé MJ tient compte de la nuit
    calls, requests = len(e.media.calls), len(memory_requests(e))
    assert sweep(e) == [] and len(e.media.calls) == calls and len(memory_requests(e)) == requests  # une seule fois


def test_the_players_recap_never_reads_the_transcript(tmp_path):
    e, sid = finished(tmp_path)
    with Session(e.services.engine) as db:
        recap = db.get(CampaignRecap, sid).text
    e.media.status = "done"
    sweep(e)
    for request in e.provider.requests:  # tout ce que reçoit le fournisseur, hors passe MJ de la mémoire
        title = (request.response_schema or {}).get("title")
        if title not in ("MemoryObservations", "GMSessionSummary"):
            assert SECRET not in " ".join(m.content or "" for m in request.messages), title
    with Session(e.services.engine) as db:
        assert db.get(CampaignRecap, sid).text == recap and SECRET not in recap  # le résumé joueurs n'est pas refait
    assert e.services.campaign_memory.recap_for(CAMP) is not None


def test_pending_then_done_is_picked_up_by_a_later_sweep_and_not_found_is_silent(tmp_path):
    e, sid = finished(tmp_path)
    before = len(memory_requests(e))
    assert sweep(e) == [] and len(e.media.calls) == 1  # jamais enregistrée (cas courant) : rien à faire, aucune erreur
    e.media.status = "pending"
    assert sweep(e) == [] and len(memory_requests(e)) == before
    e.media.status = "running"
    assert sweep(e) == []
    e.media.status = "done"
    assert [r["reason"] for r in sweep(e)] == ["transcript"]
    assert e.services.campaign_memory.status(sid)["failures"] == 0


def test_the_check_is_throttled_between_two_sweeps(tmp_path):
    e, sid = finished(tmp_path)
    memory = e.services.campaign_memory
    assert e.client.portal.call(lambda: memory.catch_up(idle_s=3600)) == []
    assert e.client.portal.call(lambda: memory.catch_up(idle_s=3600)) == []
    assert len(e.media.calls) == 1  # l'heure de réessai n'est pas passée


def test_media_down_keeps_the_journal_memory_and_retries_later(tmp_path):
    e, sid = finished(tmp_path)
    entries = copy.deepcopy(e.hub.entries)
    e.media.down = True
    assert sweep(e) == [] and e.hub.entries == entries and e.services.campaign_memory.status(sid)["final_done"]
    e.media.down, e.media.status = False, "done"
    assert [r["reason"] for r in sweep(e)] == ["transcript"]


def test_a_transcript_waits_for_the_end_of_session_pass(tmp_path):
    e = env(tmp_path)
    e.media = FakeMedia()
    e.media.status = "done"
    e.services.registry._backends["media"] = CallableBackend(e.media.handler)
    e.services.registry._tokens._tokens["rpg-media"] = "T-media"
    sid = play(e, DEMO)
    link(e, sid)
    assert sweep(e) == [] and not e.media.calls  # séance encore ouverte : la passe finale d'abord


def test_an_entry_corrected_by_the_gm_is_not_rewritten_by_the_transcript_pass(tmp_path):
    e, sid = finished(tmp_path)
    e.media.status = "done"
    e.media.lines = [{"at": "x", "speaker_sub": "user/ana", "speaker": "Ana", "text": "Je remercie Maëlle, une amie."},
                     {"at": "y", "speaker_sub": "user/ana", "speaker": "Ana", "text": "Tobias est un menteur ?"}]
    key = "ai/npc/npc/maelle"
    e.hub.correct(key, title="Maëlle, espionne du culte", attitude="hostile")
    corrected = copy.deepcopy(e.hub.entries[key])
    summary_key = f"ai/summary/session-{HUB_SESSION}"
    e.hub.correct(summary_key, text="Résumé écrit par le MJ")
    sweep(e)
    entry = e.hub.entries[key]
    assert {k: entry[k] for k in ("title", "attitude", "version")} == {k: corrected[k] for k in ("title", "attitude", "version")}
    assert e.hub.entries[summary_key]["text"] == "Résumé écrit par le MJ"


def test_no_transcript_text_reaches_the_logs(tmp_path, caplog):
    e, sid = finished(tmp_path)
    e.media.status = "done"
    with caplog.at_level(logging.DEBUG):
        sweep(e)
    logged = " ".join(f"{r.getMessage()} {getattr(r, 'fields', '')}" for r in caplog.records)
    assert "campaign_memory.transcript" in logged or "transcript" in logged.lower()
    assert SECRET not in logged and "Tobias, le marchand" not in logged


def test_get_session_transcript_is_a_code_only_gm_tool(tmp_path):
    import asyncio
    e, sid = finished(tmp_path)
    e.media.status = "done"
    registry = e.services.registry
    gm = CallContext(view="gm", session_id=sid, turn_id="t", campaign_ref=CAMP, lang="fr")
    args = {"session_ref": "hub:session/" + HUB_SESSION}
    assert asyncio.run(registry.call(ENGINE, "get_session_transcript", args, gm)).ok
    player = CallContext(**{**gm.__dict__, "view": "player"})
    assert asyncio.run(registry.call(ENGINE, "get_session_transcript", args, player)).error_code == "forbidden"
    assert asyncio.run(registry.call("narrator", "get_session_transcript", args, gm)).error_code == "tool_not_allowed"


def test_the_marker_survives_a_later_pass_of_the_session(tmp_path):
    e, sid = finished(tmp_path)
    e.media.status = "done"
    assert [r["reason"] for r in sweep(e)] == ["transcript"]
    e.services.campaign_memory._save(sid, counts={"created": 1})  # une passe tardive réécrit les compteurs
    requests = len(memory_requests(e))
    assert sweep(e) == [] and len(memory_requests(e)) == requests
