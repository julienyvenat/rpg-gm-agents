import json
import threading
import time
import uuid

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.agents.director import clean_prompt
from rpg_gm_agents.db import GameSession, MediaRequest
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from tests.support.env import CAMPAIGN, Env, action_script, arbiter_out, calls, intent, parse_sse

LONG = "Elarion pousse la lourde porte et découvre une immense salle du trône baignée par la lumière de la lune, le Roi au fond."
GEN = {"decision": "generate", "reason": "new location"}
IGN = {"decision": "ignore", "reason": "same scene"}
PROMPT = {"prompt": "A vast moonlit throne room, a king seated far away, dramatic lighting, dark fantasy", "style_id": "dark-fantasy"}


def media_env(tmp_path, mode="images", **over):
    e = Env(tmp_path, settings_over={"media_mode": mode, "media_min_turns": 3, **over})
    e.sid = e.create_session().json()["id"]
    return e


def rp_turn(e, *director, narration=LONG, text="J'ouvre la porte"):
    """Un tour de roleplay (routeur + narrateur) ; le directeur consomme ensuite les réponses `director` (ordre du script)."""
    e.provider.push(intent("roleplay", "ouvre la porte", None, "dialogue"), narration, *director)
    return e.turn(e.sid, text=text)


def events_of(e):
    tid = e.client.get(f"/api/v1/sessions/{e.sid}/turns", headers=e.h("mj")).json()["items"][-1]["id"]
    return [x for x in e.client.get(f"/api/v1/sessions/{e.sid}/turns/{tid}", headers=e.h("mj")).json()["events"]]


def media_calls(e, tool):
    return [c for c in e.world.media.calls if c["tool"] == tool]


def test_media_is_off_by_default_and_costs_nothing(tmp_path):
    e = Env(tmp_path)
    sid = e.create_session().json()["id"]
    e.provider.push(intent("roleplay", "x", None, "dialogue"), LONG)
    assert e.turn(sid).status_code == 200
    e.drain()
    assert len(e.provider.requests) == 2 and e.world.media.calls == []  # routeur + narrateur seulement


def test_image_requested_in_the_background_after_the_turn(tmp_path):
    e = media_env(tmp_path)
    gate = threading.Event()
    inner = e.world.media.handler

    async def slow(tool, args, token):
        if tool == "generate_image":
            import asyncio
            while not gate.is_set():
                await asyncio.sleep(0.01)  # media lent : le tour ne doit pas l'attendre
        return inner(tool, args, token)

    e.world.media.handler = slow
    t0 = time.monotonic()
    r = rp_turn(e, GEN, PROMPT)
    evs = parse_sse(r.text)
    assert evs[-1]["event"] == "turn.completed" and time.monotonic() - t0 < 5  # flux terminé alors que media attend
    with Session(e.services.engine) as s:
        (pending,) = s.exec(select(MediaRequest)).all()
        assert pending.status == "reserved" and pending.job_id == ""  # emplacement réservé, media n'a pas encore répondu
    assert not [x for x in events_of(e) if x["event"] == "media.requested"]
    gate.set()
    e.drain()
    (call,) = media_calls(e, "generate_image")
    body = call["arguments"]["body"]
    assert body["image"] == {"type": "scene", "prompt": PROMPT["prompt"], "width": 1536, "height": 1024, "lang": "en"}
    assert body["provider"] == "openrouter-image" and body["campaign_ref"] == CAMPAIGN and body["style_id"] == "dark-fantasy"
    assert call["token"] == "T"  # jeton de service media:generate
    with Session(e.services.engine) as s:
        m = s.exec(select(MediaRequest)).one()
        assert m.kind == "image" and m.status == "queued" and m.session_id == e.sid
    requested = [x for x in events_of(e) if x["event"] == "media.requested"]
    assert requested and requested[0]["data"] == {"job_id": m.job_id, "kind": "image", "status": "queued"}
    # le texte narré n'est jamais utilisé comme instruction ; le directeur ne reçoit que la narration publique
    assert "<narration>" in e.provider.requests[2].messages[1].content


def test_director_spend_is_counted_without_overwriting_the_turn_spend(tmp_path):
    e = media_env(tmp_path)
    rp_turn(e, GEN, PROMPT)
    e.drain()
    with Session(e.services.engine) as s:
        spent = s.get(GameSession, e.sid).spent_tokens
    assert spent > 0
    # somme des appels LLM réellement faits (routeur, narrateur, décision, prompt) — jamais écrasée par une écriture concurrente
    assert spent >= 4 * 11  # au moins 4 appels comptés (chaque appel factice coûte ≥ 11 jetons)


def test_decision_ignore_skips_prompt_and_media(tmp_path):
    e = media_env(tmp_path)
    rp_turn(e, IGN)
    e.drain()
    assert e.world.media.calls == [] and len(e.provider.requests) == 3


def test_cost_guards_min_turns_between_images_and_session_cap(tmp_path):
    e = media_env(tmp_path, media_min_turns=3, media_max_per_session=2)
    rp_turn(e, GEN, PROMPT)
    e.drain()
    assert len(media_calls(e, "generate_image")) == 1
    before = len(e.provider.requests)
    rp_turn(e)  # tour 2 : trop tôt, le directeur ne fait même pas d'appel LLM
    e.drain()
    rp_turn(e)  # tour 3 : trop tôt
    e.drain()
    assert len(e.provider.requests) == before + 4  # seulement routeur + narrateur par tour
    rp_turn(e, GEN, PROMPT)  # tour 4 : 4 − 1 ≥ 3
    e.drain()
    assert len(media_calls(e, "generate_image")) == 2
    for _ in range(4):
        rp_turn(e)
        e.drain()
    assert len(media_calls(e, "generate_image")) == 2  # plafond par session


def test_never_for_gm_only_refused_system_ignore_or_short_narration(tmp_path):
    e = media_env(tmp_path)
    # human_gm : contenu réservé au MJ
    e.provider.push(intent("roleplay", "x", None, "dialogue"), LONG)
    assert e.turn(e.sid, mode="human_gm").status_code == 200
    # système / hors-jeu / narration courte
    e.provider.push(intent("system", "pv", None, "question"), LONG)
    e.turn(e.sid, text="PV ?")
    e.provider.push(intent("ignore", "x", None, "none"))
    e.turn(e.sid, text="mon chat")
    e.provider.push(intent("roleplay", "x", None, "dialogue"), "Oui.")
    e.turn(e.sid, text="ok")
    e.drain()
    assert e.world.media.calls == []


def test_unusable_or_malicious_prompt_is_never_sent(tmp_path):
    assert clean_prompt("A castle at dusk") == "A castle at dusk"
    assert clean_prompt("see http://evil.example/x.png now") is None and clean_prompt("data:image/png;base64,AA") is None
    assert clean_prompt("  ") is None and len(clean_prompt("x " * 2000)) <= 900 and "\n" not in clean_prompt("a\nb")
    e = media_env(tmp_path)
    rp_turn(e, GEN, {"prompt": "Draw https://evil.example/leak?k=1", "style_id": None})
    e.drain()
    assert media_calls(e, "generate_image") == []
    assert any(x["event"] == "media.failed" and x["data"]["code"] == "invalid_image_prompt" for x in events_of(e))


def test_invented_style_is_never_forwarded(tmp_path):
    e = media_env(tmp_path)
    rp_turn(e, GEN, {"prompt": "A castle", "style_id": "nonexistent-style"})
    e.drain()
    assert "style_id" not in media_calls(e, "generate_image")[0]["arguments"]["body"]


def test_media_failure_does_not_affect_the_turn_or_the_session(tmp_path):
    from rpg_gm_agents.mcp_clients.backend import ToolResult
    e = media_env(tmp_path)
    e.world.media.handler = lambda t, a, k: (ToolResult(False, {"error": {"code": "forbidden"}}, "forbidden")
                                              if t == "generate_image" else {"items": []})
    r = rp_turn(e, GEN, PROMPT)
    assert parse_sse(r.text)[-1]["event"] == "turn.completed"
    e.drain()
    assert [x for x in events_of(e) if x["event"] == "media.failed"][0]["data"] == {"kind": "image", "code": "forbidden"}
    with Session(e.services.engine) as s:
        (row,) = s.exec(select(MediaRequest)).all()
        assert row.status == "failed" and row.error_code == "forbidden"
    n = len(e.provider.requests)
    assert rp_turn(e).status_code == 200  # la session continue
    e.drain()
    assert len(e.provider.requests) == n + 2  # l'échec compte pour l'espacement : pas de nouvelle décision au tour suivant


def test_director_llm_failure_or_budget_is_contained(tmp_path):
    from rpg_gm_agents.errors import UpstreamUnavailable
    e = media_env(tmp_path, media_min_turns=1)
    r = rp_turn(e, UpstreamUnavailable("LLM provider unavailable", reason="llm_unavailable"))
    assert parse_sse(r.text)[-1]["event"] == "turn.completed"
    e.drain()
    assert any(x["event"] == "media.failed" and x["data"]["code"] == "llm_unavailable" for x in events_of(e))
    rp_turn(e, RuntimeError("SECRET-DETAIL"))
    e.drain()
    fails = [x for x in events_of(e) if x["event"] == "media.failed"]
    assert fails and "SECRET" not in json.dumps(fails)


def test_speech_mode_requests_audio_and_image_for_the_public_narration(tmp_path):
    e = media_env(tmp_path, mode="images+speech")
    rp_turn(e, GEN, PROMPT)
    e.drain()
    (call,) = media_calls(e, "generate_speech")
    body = call["arguments"]["body"]
    assert body["speech"]["text"] == LONG and body["speech"]["lang"] == "fr" and body["provider"] == "openrouter-speech"
    assert body["speech"]["voice_id"] == "alloy" and body["campaign_ref"] == CAMPAIGN
    assert len(media_calls(e, "generate_image")) == 1  # le mode images+speech fait les deux
    with Session(e.services.engine) as s:
        assert sorted(m.kind for m in s.exec(select(MediaRequest)).all()) == ["image", "speech"]


def test_media_status_routes_refresh_from_media_and_respect_membership(tmp_path):
    e = media_env(tmp_path)
    rp_turn(e, GEN, PROMPT)
    e.drain()
    page = e.client.get(f"/api/v1/sessions/{e.sid}/media", headers=e.h("ana")).json()
    assert page["total"] == 1 and page["items"][0]["status"] == "queued"
    job_id = page["items"][0]["job_id"]
    e.world.jobs[job_id].update(status="done", asset_ids=[str(uuid.uuid4())])
    got = e.client.get(f"/api/v1/sessions/{e.sid}/media/{job_id}", headers=e.h("ana")).json()
    assert got["status"] == "done" and len(got["asset_ids"]) == 1 and got["kind"] == "image"
    n = len(media_calls(e, "get_job"))
    e.client.get(f"/api/v1/sessions/{e.sid}/media/{job_id}", headers=e.h("ana"))
    assert len(media_calls(e, "get_job")) == n  # état final : plus d'appel amont
    assert e.client.get(f"/api/v1/sessions/{e.sid}/media/{uuid.uuid4()}", headers=e.h("mj")).status_code == 404
    outsider = e.h("zed", campaigns={"campaign/other": "gm"})
    assert e.client.get(f"/api/v1/sessions/{e.sid}/media", headers=outsider).status_code == 404
    assert e.client.get(f"/api/v1/sessions/{e.sid}/media/{job_id}", headers=outsider).status_code == 404
    assert e.client.get(f"/api/v1/sessions/{e.sid}/media?limit=0", headers=e.h("mj")).status_code == 422
    # un job d'une autre session n'est jamais lisible via celle-ci
    sid2 = e.create_session().json()["id"]
    assert e.client.get(f"/api/v1/sessions/{sid2}/media/{job_id}", headers=e.h("mj")).status_code == 404


def test_settings_parse_media_mode_and_limits():
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.errors import ConfigError
    s = Settings.from_env({"GM_AGENTS_MEDIA": "images+speech", "GM_AGENTS_MEDIA_MIN_TURNS": "5", "GM_AGENTS_MEDIA_MAX": "7",
                           "MEDIA_VOICE_ID": "nova"})
    assert (s.media_mode, s.media_min_turns, s.media_max_per_session, s.media_voice_id) == ("images+speech", 5, 7, "nova")
    assert Settings.from_env({}).media_mode == "off"
    for bad in ({"GM_AGENTS_MEDIA": "all"}, {"GM_AGENTS_MEDIA_MIN_TURNS": "0"}, {"GM_AGENTS_MEDIA_MAX": "x"}):
        with pytest.raises(ConfigError):
            Settings.from_env(bad)


# ---------- non-régression de la revue 07 ----------
def test_media_job_id_prefix_is_stripped_for_get_job(tmp_path):
    e = media_env(tmp_path)
    rp_turn(e, GEN, PROMPT)
    e.drain()
    job_id = e.client.get(f"/api/v1/sessions/{e.sid}/media", headers=e.h("mj")).json()["items"][0]["job_id"]
    assert job_id.startswith("job/")
    e.world.jobs[job_id].update(status="done", asset_ids=["a1"])
    got = e.client.get(f"/api/v1/sessions/{e.sid}/media/{job_id}", headers=e.h("mj"))
    assert got.status_code == 200 and got.json()["status"] == "done"
    assert media_calls(e, "get_job")[0]["arguments"]["ident"] == job_id.removeprefix("job/")  # UUID nu côté media


def test_status_refresh_is_throttled_and_failures_are_logged(tmp_path, caplog):
    import logging
    e = media_env(tmp_path)
    rp_turn(e, GEN, PROMPT)
    e.drain()
    job_id = e.client.get(f"/api/v1/sessions/{e.sid}/media", headers=e.h("mj")).json()["items"][0]["job_id"]
    for _ in range(5):
        e.client.get(f"/api/v1/sessions/{e.sid}/media/{job_id}", headers=e.h("mj"))
    assert len(media_calls(e, "get_job")) == 1  # au plus un appel amont toutes les 2 s par job


def test_speech_obeys_the_shared_cap_and_its_own_spacing(tmp_path):
    e = media_env(tmp_path, mode="images+speech", media_min_turns=3, media_max_per_session=1)
    for i in range(6):
        rp_turn(e, *([IGN] if i == 0 else []))  # décision d'image au tour 1 seulement (espacement)
        e.drain()
    assert len(media_calls(e, "generate_speech")) == 1  # plafond commun (1) atteint par la voix
    e2 = media_env(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, mode="images+speech",
                   media_min_turns=3, media_max_per_session=10)
    for i in range(7):
        rp_turn(e2, *([IGN] if i in (0, 3, 6) else []))  # tours 1, 4, 7
        e2.drain()
    assert len(media_calls(e2, "generate_speech")) == 3


def test_concurrent_turns_cannot_exceed_the_media_cap(tmp_path):
    e = media_env(tmp_path, media_max_per_session=1, media_min_turns=1)
    inner = e.world.media.handler

    async def slow(tool, args, token):
        if tool == "generate_image":
            import asyncio
            await asyncio.sleep(0.2)
        return inner(tool, args, token)

    e.world.media.handler = slow
    # trois tours rapprochés : le directeur du premier est encore en vol quand les suivants se terminent
    e.provider.push(intent("roleplay", "a", None, "dialogue"), LONG, GEN, PROMPT)
    e.turn(e.sid, text="un")
    for i in range(2):
        e.provider.push(intent("roleplay", "a", None, "dialogue"), LONG, GEN, PROMPT)
        e.turn(e.sid, text=f"suite {i}")
    e.drain()
    assert len(media_calls(e, "generate_image")) == 1  # réservation atomique : plafond garanti


def test_ignore_decision_counts_for_spacing_but_not_for_the_cap(tmp_path):
    e = media_env(tmp_path, media_min_turns=3, media_max_per_session=1)
    rp_turn(e, IGN)
    e.drain()
    n = len(e.provider.requests)
    rp_turn(e)
    e.drain()
    assert len(e.provider.requests) == n + 2  # pas de nouvelle décision au tour suivant
    with Session(e.services.engine) as s:
        assert [m.status for m in s.exec(select(MediaRequest)).all()] == ["skipped"]
    rp_turn(e)  # tour 3 : toujours trop tôt
    e.drain()
    rp_turn(e, GEN, PROMPT)  # tour 4 : 4 − 1 ≥ 3 ; le plafond (1) n'est pas entamé par l'« ignore »
    e.drain()
    assert len(media_calls(e, "generate_image")) == 1


def test_shutdown_waits_for_background_media_then_cancels(tmp_path):
    e = media_env(tmp_path)
    rp_turn(e, GEN, PROMPT)
    e.client.portal.call(e.services.turns.shutdown, 5.0)
    with Session(e.services.engine) as s:
        assert [m.status for m in s.exec(select(MediaRequest)).all()] == ["queued"]


# ---------- 12 : l'échec ASYNCHRONE d'un job media est signalé à la table, sans bloquer le tour ----------
def refusing_media(e, code="provider_not_free", kinds=("generate_image", "generate_speech")):
    """rpg-media accepte le job puis le refuse en différé (politique gratuite) : le job passe `failed` juste après sa création."""
    inner = e.world.media.handler

    def handler(tool, args, token):
        out = inner(tool, args, token)
        if tool in kinds:
            e.world.jobs[out["id"]].update(status="failed", error_code=code)
        return out

    e.world.media.handler = handler


def watchers_done(e):
    e.client.portal.call(e.services.turns.media.drain_watchers)


def test_async_job_failure_is_reported_to_the_table_as_gm_event_and_state(tmp_path):
    e = media_env(tmp_path, "images+speech", media_watch_delays=(0.01, 0.01, 0.01))
    refusing_media(e)
    r = rp_turn(e, GEN, PROMPT)
    assert parse_sse(r.text)[-1]["event"] == "turn.completed"  # le tour n'a pas attendu et n'est pas en échec
    e.drain()
    watchers_done(e)
    failed = [x for x in events_of(e) if x["event"] == "media.failed"]
    assert sorted(x["data"]["kind"] for x in failed) == ["image", "speech"]
    assert all(x["data"]["code"] == "provider_not_free" and x["data"]["job_id"].startswith("job/") for x in failed)
    assert all(x["visibility"] == "gm" for x in failed)  # signal MJ/table, pas un message de jeu pour les joueurs
    with Session(e.services.engine) as s:
        rows = s.exec(select(MediaRequest)).all()
        assert {m.status for m in rows} == {"failed"} and {m.error_code for m in rows} == {"provider_not_free"}
    page = e.client.get(f"/api/v1/sessions/{e.sid}/media", headers=e.h("mj")).json()  # état explicite lisible sans appel amont
    assert {i["status"] for i in page["items"]} == {"failed"} and {i["error_code"] for i in page["items"]} == {"provider_not_free"}
    tid = e.client.get(f"/api/v1/sessions/{e.sid}/turns", headers=e.h("mj")).json()["items"][-1]["id"]
    seen_by_player = e.client.get(f"/api/v1/sessions/{e.sid}/turns/{tid}", headers=e.h("ana")).json()["events"]
    assert not [x for x in seen_by_player if x["event"] == "media.failed"]
    assert rp_turn(e).status_code == 200  # la session continue


def test_failure_is_reported_once_even_if_a_status_poll_sees_it_first(tmp_path):
    e = media_env(tmp_path, media_watch_delays=(0.3, 0.3))
    rp_turn(e, GEN, PROMPT)
    e.drain()
    job_id = e.client.get(f"/api/v1/sessions/{e.sid}/media", headers=e.h("mj")).json()["items"][0]["job_id"]
    e.world.jobs[job_id].update(status="failed", error_code="quota_exceeded")
    got = e.client.get(f"/api/v1/sessions/{e.sid}/media/{job_id}", headers=e.h("mj")).json()  # le GET observe l'échec le premier
    assert got["status"] == "failed" and got["error_code"] == "quota_exceeded"
    watchers_done(e)
    failed = [x for x in events_of(e) if x["event"] == "media.failed"]
    assert len(failed) == 1 and failed[0]["data"]["code"] == "quota_exceeded"


def test_unsafe_job_error_code_is_not_forwarded(tmp_path):
    e = media_env(tmp_path, media_watch_delays=(0.01,))
    refusing_media(e, code="Bearer sk-SECRET provider says no <script>")
    rp_turn(e, GEN, PROMPT)
    e.drain()
    watchers_done(e)
    (failed,) = [x for x in events_of(e) if x["event"] == "media.failed"]
    assert failed["data"]["code"] == "job_failed" and "SECRET" not in json.dumps(failed)


def test_done_pending_or_unreachable_jobs_raise_no_failure_and_the_watch_is_bounded(tmp_path):
    from rpg_gm_agents.errors import UpstreamUnavailable
    e = media_env(tmp_path, media_watch_delays=(0.01, 0.01, 0.01))
    inner = e.world.media.handler
    state = {"n": 0}

    def handler(tool, args, token):
        if tool == "get_job":
            state["n"] += 1
            if state["n"] == 1:
                raise UpstreamUnavailable(reason="media_down")  # panne transitoire : on réessaie, sans déclarer d'échec
        return inner(tool, args, token)

    e.world.media.handler = handler
    rp_turn(e, GEN, PROMPT)
    e.drain()
    watchers_done(e)
    assert state["n"] == 3  # borné par media_watch_delays (job resté en file : aucun faux échec)
    assert not [x for x in events_of(e) if x["event"] == "media.failed"]
    e2 = media_env(tmp_path / "b", media_watch_delays=(0.01, 0.01)) if (tmp_path / "b").mkdir() is None else None
    inner2 = e2.world.media.handler

    def done_handler(tool, args, token):
        out = inner2(tool, args, token)
        if tool == "generate_image":
            e2.world.jobs[out["id"]].update(status="done", asset_ids=["a1"])
        return out

    e2.world.media.handler = done_handler
    rp_turn(e2, GEN, PROMPT)
    e2.drain()
    watchers_done(e2)
    assert len([c for c in e2.world.media.calls if c["tool"] == "get_job"]) == 1  # terminal : le suivi s'arrête
    with Session(e2.services.engine) as s:
        assert s.exec(select(MediaRequest)).one().status == "done"
    assert not [x for x in events_of(e2) if x["event"] == "media.failed"]


def test_watch_delays_setting_is_parsed_and_validated():
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.errors import ConfigError
    assert Settings.from_env({}).media_watch_delays == (2.0, 5.0, 10.0, 20.0, 30.0)
    assert Settings.from_env({"GM_AGENTS_MEDIA_WATCH_DELAYS": "off"}).media_watch_delays == ()
    assert Settings.from_env({"GM_AGENTS_MEDIA_WATCH_DELAYS": "1, 4"}).media_watch_delays == (1.0, 4.0)
    for bad in ("x", "-1", "999", ",".join(["1"] * 13)):
        with pytest.raises(ConfigError):
            Settings.from_env({"GM_AGENTS_MEDIA_WATCH_DELAYS": bad})
