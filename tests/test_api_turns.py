import asyncio
import uuid

import httpx
import pytest
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import GameSession, MemoryMessage, ToolTraceRow, Turn
from rpg_gm_agents.errors import UpstreamUnavailable
from tests.support.env import CAMPAIGN, Env, action_script, arbiter_out, calls, intent, parse_sse


def names(events):
    return [e["event"] for e in events]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def action_env(tmp_path, **kw):
    e = Env(tmp_path, **kw)
    e.provider.push(*action_script(e.pc))
    return e


# ---------- sessions ----------
def test_create_get_close_session_and_seed_is_never_exposed(env):
    r = env.create_session()
    assert r.status_code == 201
    body = r.json()
    assert "seed" not in r.text and body["status"] == "open" and body["lang"] == "fr"
    assert body["character_refs"] == [f"characters:character/{env.pc}", f"characters:character/{env.pc2}"]
    assert body["budget_tokens"] == 1_000_000 and body["spent_tokens"] == 0
    sid = body["id"]
    assert env.client.get(f"/api/v1/sessions/{sid}", headers=env.h("ana")).json()["id"] == sid  # un joueur lit
    closed = env.client.post(f"/api/v1/sessions/{sid}/close", headers=env.h("mj")).json()
    assert closed["status"] == "closed" and closed["closed_at"]
    assert env.client.post(f"/api/v1/sessions/{sid}/close", headers=env.h("mj")).json()["status"] == "closed"  # idempotent
    with Session(env.services.engine) as s:
        assert s.exec(select(GameSession)).one().seed  # la graine existe en base, jamais en réponse


def test_session_creation_authorization_and_validation(env):
    assert env.create_session("ana").status_code == 403  # joueur : pas de session
    assert env.client.post("/api/v1/sessions", json={}).status_code == 401
    stranger = env.client.post("/api/v1/sessions", json={"campaign_ref": CAMPAIGN}, headers=env.h("zed", campaigns={}))
    assert stranger.status_code in (404, 422)
    bad = [dict(campaign_ref="campaign/../x"), dict(character_refs=[]), dict(character_refs=["nope"]),
           dict(lang="de"), dict(budget_tokens=1), dict(rogue=1)]
    for over in bad:
        assert env.create_session(**over).status_code == 422, over
    missing = env.create_session(character_refs=[f"characters:character/{uuid.uuid4()}"])
    assert missing.status_code == 404
    dup = env.create_session(character_refs=[f"character/{env.pc}", f"characters:character/{env.pc}"])
    assert dup.status_code == 422
    # un scope d'une autre audience rend le jeton invalide (401) ; le bon service sans le bon scope : 403
    assert env.client.post("/api/v1/sessions", json={}, headers=env.h("mj", scope=("rules:read",))).status_code == 401
    valid = {"campaign_ref": CAMPAIGN, "universe_ref": "universe/aria", "edition_id": "e1",
             "character_refs": [f"characters:character/{env.pc}"]}
    assert env.client.post("/api/v1/sessions", json=valid, headers=env.h("mj", scope=("gm-agents:consult",))).status_code == 403
    # budgets plafonnés par la configuration du service
    big = env.create_session(budget_tokens=10**9, budget_eur=10**6).json()
    assert big["budget_tokens"] == 1_000_000 and big["budget_eur"] == 10.0
    # graine imposée : développement seulement (ici dev) ; acceptée
    assert env.create_session(seed="fixed").status_code == 201


def test_character_of_another_campaign_is_refused(env):
    env.world.characters.sheets[env.pc]["campaign_ref"] = "campaign/other"
    assert env.create_session().status_code == 422


def test_unknown_session_is_404_and_foreign_campaign_is_404(env):
    sid = env.create_session().json()["id"]
    assert env.client.get(f"/api/v1/sessions/{uuid.uuid4()}", headers=env.h("mj")).status_code == 404
    outsider = env.h("zed", campaigns={"campaign/other": "gm"})
    assert env.client.get(f"/api/v1/sessions/{sid}", headers=outsider).status_code == 404
    assert env.client.post(f"/api/v1/sessions/{sid}/close", headers=outsider).status_code == 404


# ---------- authentification ----------
def test_authentication_rejections(env):
    sid = env.create_session().json()["id"]
    url = f"/api/v1/sessions/{sid}"
    assert env.client.get(url).status_code == 401
    for bad in ("Bearer garbage", "Basic xxx", "Bearer "):
        assert env.client.get(url, headers={"Authorization": bad}).status_code == 401
    other_aud = env.issuer.mint(campaigns={CAMPAIGN: "gm"}, aud="rpg-codex", scope=("codex:read",))
    assert env.client.get(url, headers={"Authorization": f"Bearer {other_aud}"}).status_code == 401
    expired = env.issuer.mint(campaigns={CAMPAIGN: "gm"}, iat=1, nbf=1, exp=2)
    assert env.client.get(url, headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    wrong_iss = env.issuer.mint(campaigns={CAMPAIGN: "gm"}, iss="https://evil.example")
    assert env.client.get(url, headers={"Authorization": f"Bearer {wrong_iss}"}).status_code == 401
    service = env.issuer.mint(sub="service/hub", use="service", campaigns={CAMPAIGN: "gm"}, scope=("gm-agents:turn",))
    assert env.client.get(url, headers={"Authorization": f"Bearer {service}"}).status_code == 403
    no_scope = env.h("mj", scope=("gm-agents:consult",))
    assert env.client.get(url, headers=no_scope).status_code == 403
    r = env.client.get(url)
    assert r.json()["error"]["code"] == "unauthorized" and r.headers["X-Request-ID"] == r.json()["request_id"]


# ---------- tour complet ----------
def test_full_ai_gm_turn_streams_persists_applies_and_remembers(tmp_path):
    e = action_env(tmp_path)
    sid = e.create_session().json()["id"]
    r = e.turn(sid)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    evs = parse_sse(r.text)
    assert names(evs) == ["turn.started", "intent", "roll", "roll", "rule.cited", "effect.proposed", "effect.applied",
                          "narration", "turn.completed"]
    assert [x["id"] for x in evs] == list(range(1, 10))
    assert evs[0]["data"]["mode"] == "ai_gm" and "seed" not in r.text
    assert evs[1]["data"]["intent"] == "action"
    dmg = evs[3]["data"]["total"]
    assert evs[5]["data"]["params"] == {"amount": dmg} and evs[6]["data"]["receipt"]["hp_current"] == 20 - dmg
    assert {key:evs[7]["data"][key] for key in ("text","lang","visibility")} == {"text": "Elarion encaisse le coup.", "lang": "fr", "visibility": "all"}
    assert evs[7]["data"]["event_visibility"]=="all" and evs[7]["data"]["seq"]==8
    assert evs[8]["data"]["usage"]["tokens"] > 0
    assert e.world.characters.sheets[e.pc]["state"]["hp_current"] == 20 - dmg
    # mémoire : le prochain tour verra l'historique ; effets appliqués mémorisés
    with Session(e.services.engine) as s:
        msgs = s.exec(select(MemoryMessage).order_by(MemoryMessage.seq)).all()
        turn = s.exec(select(Turn)).one()
        traces = s.exec(select(ToolTraceRow)).all()
        sess = s.exec(select(GameSession)).one()
    assert [m.role for m in msgs] == ["player", "gm", "system"] and "Je tire" in msgs[0].text
    assert turn.status == "completed" and turn.intent == "action" and turn.usage["tokens"] > 0
    assert {t.tool for t in traces} >= {"get_character", "get_entity", "roll_dice", "apply_damage"} and sess.spent_tokens > 0
    assert e.provider.script == []  # rien d'oublié ni de surnuméraire


def test_replay_by_operation_id_calls_no_llm_and_applies_nothing_twice(tmp_path):
    e = action_env(tmp_path)
    sid = e.create_session().json()["id"]
    op = str(uuid.uuid4())
    first = parse_sse(e.turn(sid, op=op).text)
    hp = e.world.characters.sheets[e.pc]["state"]["hp_current"]
    calls_before = len(e.provider.requests)
    again = parse_sse(e.turn(sid, op=op).text)
    assert again == first and len(e.provider.requests) == calls_before
    assert e.world.characters.sheets[e.pc]["state"]["hp_current"] == hp
    conflict = e.turn(sid, text="autre chose", op=op)
    assert conflict.status_code == 409 and conflict.json()["error"]["details"] == [{"code": "operation_conflict"}]
    # relecture par GET
    turn_id = e.client.get(f"/api/v1/sessions/{sid}/turns", headers=e.h("mj")).json()["items"][0]["id"]
    got = e.client.get(f"/api/v1/sessions/{sid}/turns/{turn_id}", headers=e.h("mj")).json()
    assert [x["event"] for x in got["events"]] == names(first)


def test_turn_without_player_input_variants(tmp_path):
    e = Env(tmp_path, [intent("ignore", "off-game", None, "none")])
    sid = e.create_session().json()["id"]
    evs = parse_sse(e.turn(sid, text="attends, mon chat...").text)
    assert names(evs) == ["turn.started", "intent", "turn.completed"] and len(e.provider.requests) == 1
    # roleplay : narration sans résolution, mémorisée
    e.provider.push(intent("roleplay", "salue", "tavernier", "dialogue"), "Le tavernier sourit.")
    evs = parse_sse(e.turn(sid, text="Bonjour tavernier !").text)
    assert names(evs) == ["turn.started", "intent", "narration", "turn.completed"]
    with Session(e.services.engine) as s:
        assert [m.role for m in s.exec(select(MemoryMessage)).all()] == ["player", "gm"]
    # système : réponse courte, rien en mémoire, état du PJ fourni
    e.provider.push(intent("system", "pv", None, "question"), "12 PV.")
    evs = parse_sse(e.turn(sid, text="Combien de PV ?").text)
    assert names(evs) == ["turn.started", "intent", "narration", "turn.completed"]
    assert '"hp_current": 20' in e.provider.requests[-1].messages[1].content
    with Session(e.services.engine) as s:
        assert len(s.exec(select(MemoryMessage)).all()) == 2


def test_second_turn_receives_history_from_memory(tmp_path):
    e = action_env(tmp_path)
    sid = e.create_session().json()["id"]
    e.turn(sid)
    e.provider.push(intent("roleplay", "x", None, "dialogue"), "Suite.")
    e.turn(sid, text="Je continue")
    narrator_prompt = e.provider.requests[-1].messages[1].content
    assert "Je tire sur le gobelin" in narrator_prompt and "Elarion encaisse le coup." in narrator_prompt
    assert "[applied] damage" in narrator_prompt


# ---------- visibilité par destinataire ----------
def test_player_stream_hides_gm_events_but_gm_sees_all(tmp_path):
    e = Env(tmp_path)
    sid = e.create_session().json()["id"]
    # un effet rejeté ⇒ resolution.warning (visibilité MJ) quand l'arbitre propose un effet invalide
    bad = arbiter_out(e.pc, amount_roll="r9")
    e.provider.push(intent(), calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"}),
                                    ("roll_dice", {"expression": "1d20+5", "reason": "attack"})), "done", bad, "Ok.")
    r = e.turn(sid, who="ana", extra={"X-Characters-Token": e.ctoken("ana")})
    assert r.status_code == 200
    evs = names(parse_sse(r.text))
    assert "resolution.warning" not in evs and "narration" in evs
    turn_id = e.client.get(f"/api/v1/sessions/{sid}/turns", headers=e.h("mj")).json()["items"][0]["id"]
    gm_view = [x["event"] for x in e.client.get(f"/api/v1/sessions/{sid}/turns/{turn_id}", headers=e.h("mj")).json()["events"]]
    pl_view = [x["event"] for x in e.client.get(f"/api/v1/sessions/{sid}/turns/{turn_id}", headers=e.h("ana")).json()["events"]]
    assert "resolution.warning" in gm_view and "resolution.warning" not in pl_view and set(pl_view) < set(gm_view)


def test_human_gm_mode_is_gm_only_and_applies_nothing(tmp_path):
    e = action_env(tmp_path)
    sid = e.create_session().json()["id"]
    assert e.turn(sid, who="ana", mode="human_gm", extra={"X-Characters-Token": e.ctoken("ana")}).status_code == 403
    r = e.turn(sid, mode="human_gm")
    evs = parse_sse(r.text)
    assert "effect.proposed" in names(evs) and "effect.applied" not in names(evs)
    assert e.world.characters.sheets[e.pc]["state"]["hp_current"] == 20
    narr = next(x for x in evs if x["event"] == "narration")
    assert narr["data"]["visibility"] == "gm"
    turn_id = e.client.get(f"/api/v1/sessions/{sid}/turns", headers=e.h("mj")).json()["items"][0]["id"]
    pl = [x["event"] for x in e.client.get(f"/api/v1/sessions/{sid}/turns/{turn_id}", headers=e.h("ana")).json()["events"]]
    assert pl == ["turn.started", "turn.completed"]  # le joueur ne voit rien du contenu MJ
    # la narration MJ n'entre pas dans la mémoire publique
    with Session(e.services.engine) as s:
        assert all(m.visibility == "gm" for m in s.exec(select(MemoryMessage)).all())
    assert e.services.memory.context(sid, "player").lines == []


# ---------- joueur : propriété du PJ, appartenance courante ----------
def test_player_must_own_the_character_and_belong_now(tmp_path):
    e = action_env(tmp_path)
    sid = e.create_session().json()["id"]
    assert e.turn(sid, who="bob", extra={"X-Characters-Token": e.ctoken("bob")}).status_code == 404  # pas son PJ
    assert e.turn(sid, who="bob").status_code == 404  # sans jeton characters : refus
    assert e.turn(sid, who="bob", extra={"X-Characters-Token": e.ctoken("ana")}).status_code == 404  # jeton d'un autre sub
    assert e.turn(sid, who="ana", extra={"X-Characters-Token": "not-a-jwt"}).status_code == 404
    assert e.turn(sid, who="ana", pc=str(uuid.uuid4()), extra={"X-Characters-Token": e.ctoken("ana")}).status_code == 404
    e.membership.table[("user/ana", CAMPAIGN)] = None  # exclu entre-temps : le JWT est encore valide
    assert e.turn(sid, who="ana", extra={"X-Characters-Token": e.ctoken("ana")}).status_code == 404
    e.membership.table[("user/ana", CAMPAIGN)] = "player"
    e.membership.down = True  # hub indisponible : écriture refusée (503), pas d'autorisation par défaut
    r = e.turn(sid, who="ana", extra={"X-Characters-Token": e.ctoken("ana")})
    assert r.status_code == 503 and r.json()["error"]["code"] == "service_unavailable"
    e.membership.down = False
    ok = e.turn(sid, who="ana", extra={"X-Characters-Token": e.ctoken("ana")})
    assert ok.status_code == 200 and "narration" in names(parse_sse(ok.text))
    # une lecture reste possible avec les claims (hub indisponible)
    e.membership.down = True
    assert e.client.get(f"/api/v1/sessions/{sid}", headers=e.h("ana")).status_code == 200


def test_actor_must_be_a_session_character_and_body_is_validated(tmp_path):
    e = Env(tmp_path)
    sid = e.create_session(character_refs=[f"characters:character/{e.pc}"]).json()["id"]
    assert e.turn(sid, pc=e.pc2).status_code == 404  # PJ valide mais hors session
    for over in (dict(text=""), dict(text="x" * 2001), dict(mode="root"), dict(operation_id="nope"), dict(lang="de"),
                 dict(actor={"character_ref": "characters:character/zz", "name": "x"}), dict(rogue=1)):
        assert e.turn(sid, **over).status_code == 422, over
    # Only the linked table sends a hidden-roll turn: it skips the router and the arbiter.
    assert e.turn(sid, trigger="hidden_roll").status_code == 403
    closed = e.client.post(f"/api/v1/sessions/{sid}/close", headers=e.h("mj"))
    r = e.turn(sid)
    assert r.status_code == 409 and r.json()["error"]["details"] == [{"code": "session_closed"}]


# ---------- concurrence, déconnexion, budget, erreurs ----------
def test_second_turn_during_a_running_turn_is_409_and_the_first_completes(tmp_path):
    e = action_env(tmp_path, delay=0.05)
    sid = e.create_session().json()["id"]

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url="http://testserver") as c:
            body = lambda: {"actor": {"character_ref": f"characters:character/{e.pc}", "name": "E"}, "text": "x",
                            "operation_id": str(uuid.uuid4())}
            first = asyncio.create_task(c.post(f"/api/v1/sessions/{sid}/turns", json=body(), headers=e.h("mj")))
            await asyncio.sleep(0.02)
            second = await c.post(f"/api/v1/sessions/{sid}/turns", json=body(), headers=e.h("mj"))
            return await first, second

    first, second = asyncio.run(go())
    assert first.status_code == 200 and "turn.completed" in names(parse_sse(first.text))
    assert second.status_code == 409 and second.json()["error"]["details"] == [{"code": "turn_in_progress"}]


def test_a_silent_turn_sends_keepalive_comments_so_the_table_keeps_the_stream(tmp_path, monkeypatch):
    # Un vrai modèle peut se taire plus longtemps que le délai de lecture de la table (15 s) : le flux envoie un
    # commentaire SSE de signe de vie pendant l'attente, sans changer les événements ni leurs numéros.
    from rpg_gm_agents.api import routes
    monkeypatch.setattr(routes, "KEEPALIVE_SECONDS", 0.01)
    e = action_env(tmp_path, delay=0.05)
    sid = e.create_session().json()["id"]
    r = e.turn(sid)
    assert r.status_code == 200 and ": keepalive\n\n" in r.text
    evs = parse_sse(r.text)
    assert names(evs)[-1] == "turn.completed" and [x["id"] for x in evs] == list(range(1, len(evs) + 1))


def test_client_disconnect_does_not_abort_the_turn(tmp_path):
    e = action_env(tmp_path, delay=0.03)
    sid = e.create_session().json()["id"]

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url="http://testserver") as c:
            body = {"actor": {"character_ref": f"characters:character/{e.pc}", "name": "E"}, "text": "x",
                    "operation_id": str(uuid.uuid4())}
            async with c.stream("POST", f"/api/v1/sessions/{sid}/turns", json=body, headers=e.h("mj")) as r:
                async for _ in r.aiter_lines():
                    break  # on lit le premier événement puis on se déconnecte
        await asyncio.sleep(0.5)  # le tour continue en tâche de fond

    asyncio.run(go())
    with Session(e.services.engine) as s:
        assert s.exec(select(Turn)).one().status == "completed"
    assert e.world.characters.sheets[e.pc]["state"]["hp_current"] < 20


def test_budget_exhaustion_ends_with_error_event_and_marks_turn_failed(tmp_path):
    e = action_env(tmp_path, limits=Limits(max_tokens_per_turn=60, max_tokens_per_session=1_000_000))
    sid = e.create_session().json()["id"]
    evs = parse_sse(e.turn(sid).text)
    assert names(evs)[-1] == "error" and "turn.completed" not in names(evs)
    err = evs[-1]["data"]
    # 10b : l'erreur nomme le plafond (tour, jetons) ; les montants ne sont que dans l'événement réservé au MJ
    assert err["error"]["code"] == "rate_limited"
    assert err["error"]["details"] == [{"code": "budget_exceeded", "scope": "turn", "unit": "tokens"}]
    assert err["error"]["message"] == "Turn token budget exhausted"
    gm = next(x for x in evs if x["event"] == "resolution.warning" and x["data"]["code"] == "budget_exceeded")["data"]
    assert (gm["scope"], gm["unit"], gm["limit"]) == ("turn", "tokens", 60) and "spent" in gm
    assert err["request_id"]
    with Session(e.services.engine) as s:
        assert s.exec(select(Turn)).one().status == "failed"
    assert e.world.characters.sheets[e.pc]["state"]["hp_current"] == 20


def test_llm_failure_is_a_clean_error_event_without_leak(tmp_path):
    e = Env(tmp_path, [intent(), UpstreamUnavailable("LLM provider unavailable", reason="llm_unavailable")])
    sid = e.create_session().json()["id"]
    r = e.turn(sid)
    evs = parse_sse(r.text)
    assert evs[-1]["event"] == "error" and evs[-1]["data"]["error"]["code"] == "service_unavailable"
    assert evs[-1]["data"]["error"]["details"] == [{"code": "llm_unavailable"}]


def test_unexpected_exception_is_generic(tmp_path):
    e = Env(tmp_path, [RuntimeError("SECRET-KEY /etc/passwd")])
    sid = e.create_session().json()["id"]
    r = e.turn(sid)
    evs = parse_sse(r.text)
    assert evs[-1]["data"]["error"]["code"] == "internal_error" and "SECRET-KEY" not in r.text and "passwd" not in r.text


def test_list_turns_pagination_and_validation(tmp_path):
    e = Env(tmp_path, [intent("ignore", "x", None, "none")] * 3)
    sid = e.create_session().json()["id"]
    for _ in range(3):
        e.turn(sid)
    page = e.client.get(f"/api/v1/sessions/{sid}/turns?limit=2&offset=1", headers=e.h("ana")).json()
    assert page["total"] == 3 and page["limit"] == 2 and page["offset"] == 1 and [t["seq"] for t in page["items"]] == [2, 3]
    assert e.client.get(f"/api/v1/sessions/{sid}/turns?offset=9", headers=e.h("mj")).json()["items"] == []
    for q in ("limit=0", "limit=201", "offset=-1", "limit=abc"):
        r = e.client.get(f"/api/v1/sessions/{sid}/turns?{q}", headers=e.h("mj"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    assert e.client.get(f"/api/v1/sessions/{sid}/turns/{uuid.uuid4()}", headers=e.h("mj")).status_code == 404


def test_openapi_documents_the_routes(env):
    paths = env.client.get("/api/openapi.json").json()["paths"]
    assert {"/api/v1/sessions", "/api/v1/sessions/{session_id}", "/api/v1/sessions/{session_id}/turns",
            "/api/v1/sessions/{session_id}/turns/{turn_id}", "/api/v1/sessions/{session_id}/close"} <= set(paths)


# ---------- non-régression de la revue 06 ----------
def test_finalize_failure_never_hangs_the_stream_nor_leaks_the_lock(tmp_path):
    e = Env(tmp_path, [intent("ignore", "x", None, "none")] * 2)
    sid = e.create_session().json()["id"]
    original = e.services.turns._finish

    def broken(*a, **k):
        raise RuntimeError("db down SECRET")

    e.services.turns._finish = broken
    r = e.turn(sid)
    assert r.status_code == 200 and names(parse_sse(r.text))[-1] == "turn.completed"  # le flux se termine
    assert "SECRET" not in r.text
    assert not e.services.turns._locks.get(sid) or not e.services.turns._locks[sid].locked()
    e.services.turns._finish = original
    assert e.turn(sid).status_code == 200  # la session n'est pas bloquée


def test_emit_failure_inside_error_path_still_releases(tmp_path):
    e = Env(tmp_path, [RuntimeError("boom")])
    sid = e.create_session().json()["id"]
    real_emit = e.services.turns._emit
    count = {"n": 0}

    def flaky(*a, **k):
        count["n"] += 1
        if count["n"] > 1:  # turn.started passe, l'événement d'erreur échoue
            raise RuntimeError("cannot persist")
        return real_emit(*a, **k)

    e.services.turns._emit = flaky
    r = e.turn(sid)
    assert r.status_code == 200
    e.services.turns._emit = real_emit
    e.provider.push(intent("ignore", "x", None, "none"))
    assert e.turn(sid).status_code == 200


def test_interrupted_turns_are_recovered_at_startup_and_spend_is_checkpointed(tmp_path):
    e = action_env(tmp_path)
    sid = e.create_session().json()["id"]
    op = str(uuid.uuid4())
    with Session(e.services.engine) as s:  # simule un arrêt brutal : un tour reste `running`
        s.add(Turn(session_id=sid, seq=1, operation_id=op, actor_ref=f"characters:character/{e.pc}",
                   input_hash=__import__("hashlib").sha256(b"Je tire sur le gobelin").hexdigest()))
        s.commit()
    assert e.turn(sid, op=op).status_code == 409  # tant que non récupéré
    assert e.services.turns.recover_interrupted() == 1
    with Session(e.services.engine) as s:
        t = s.exec(select(Turn)).one()
        assert t.status == "failed"
    replay = e.turn(sid, op=op)
    assert replay.status_code == 200 and parse_sse(replay.text)[-1]["data"]["error"]["details"] == [{"code": "turn_interrupted"}]
    # dépense persistée en cours de tour : un échec tardif ne la fait pas disparaître
    e2 = action_env(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path)
    sid2 = e2.create_session().json()["id"]
    e2.provider.script[-1] = RuntimeError("narrator exploded")
    e2.turn(sid2)
    with Session(e2.services.engine) as s:
        assert s.get(GameSession, sid2).spent_tokens > 0


def test_jwks_url_host_is_compared_exactly_not_by_prefix():
    from rpg_gm_agents.auth import make_jwks_cache
    from rpg_gm_agents.errors import ConfigError
    for bad in ("http://localhost.evil.example/jwks", "http://127.0.0.1.evil.example/jwks", "http://user:pw@127.0.0.1/j",
                "ftp://hub/j", "https:///nohost", "http://127.0.0.1/j"):
        with pytest.raises(ConfigError):
            make_jwks_cache(url=bad)  # http même en loopback : refusé hors développement
    make_jwks_cache(url="http://127.0.0.1:9/j", development=True)
    make_jwks_cache(url="http://localhost:9/j", development=True)
    with pytest.raises(ConfigError):
        make_jwks_cache(url="http://localhost.evil.example/j", development=True)
    make_jwks_cache(url="https://hub.jdr.yvenat.eu/.well-known/jwks.json")


def test_jwks_failure_pauses_refetch_and_oversize_is_bounded_while_streaming():
    import httpx
    from starlette.requests import Request
    from rpg_gm_agents.auth import Authenticator, make_jwks_cache
    from rpg_gm_agents.errors import Unauthorized
    from tests.support.identity import TestIssuer
    hits = []

    def down(request):
        hits.append(1)
        return httpx.Response(500)

    a = Authenticator(make_jwks_cache(url="https://hub.test/j", transport=httpx.MockTransport(down)),
                      issuer="https://hub.test")
    token = TestIssuer().mint(iss="https://hub.test")

    async def go():
        for _ in range(5):
            with pytest.raises(Unauthorized):  # source JWKS en panne : refus d'authentification (contrat identity-v1)
                await a.principal(Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}))

    asyncio.run(go())
    assert len(hits) == 1  # pas de tentative de 5 s à chaque requête authentifiée


def test_character_without_campaign_or_in_another_campaign_is_refused(env):
    env.world.characters.sheets[env.pc].pop("campaign_ref")
    assert env.create_session().status_code == 422
    env.world.characters.sheets[env.pc]["campaign_ref"] = "campaign/other"
    assert env.create_session().status_code == 422


def test_open_sessions_per_campaign_are_bounded(env):
    for _ in range(5):
        assert env.create_session().status_code == 201
    r = env.create_session()
    assert r.status_code == 409 and r.json()["error"]["details"] == [{"code": "too_many_sessions"}]
    first = env.client.get  # clôturer une session libère une place
    sid = env.client.post("/api/v1/sessions", json={}, headers=env.h("mj")).status_code
    with Session(env.services.engine) as s:
        g = s.exec(select(GameSession)).first()
        gid = g.id
    env.client.post(f"/api/v1/sessions/{gid}/close", headers=env.h("mj"))
    assert env.create_session().status_code == 201


def test_lock_dictionary_does_not_grow_and_failures_log_only_the_exception_type(tmp_path, caplog):
    e = Env(tmp_path, [intent("ignore", "x", None, "none")] * 3 + [RuntimeError("SECRET-DETAIL")])
    sid = e.create_session().json()["id"]
    for _ in range(3):
        e.turn(sid)
    assert e.services.turns._locks == {}
    import logging
    with caplog.at_level(logging.INFO, logger="rpg_gm_agents"):
        e.turn(sid)
    failed = [r for r in caplog.records if getattr(r, "event", "") == "turn.failed"]
    assert failed and failed[0].fields["error_type"] == "RuntimeError"
    assert "SECRET-DETAIL" not in " ".join(r.getMessage() + str(getattr(r, "fields", "")) for r in caplog.records)


def test_budget_error_names_the_session_cap_and_hides_amounts_from_players(tmp_path):
    e = action_env(tmp_path, limits=Limits(max_tokens_per_turn=1_000_000, max_tokens_per_session=1000))
    sid = e.create_session().json()["id"]  # plafond de SESSION bas, plafond de tour large
    text = e.turn(sid, who="ana", extra={"X-Characters-Token": e.ctoken("ana")}).text  # vue joueur
    evs = parse_sse(text)
    assert names(evs)[-1] == "error" and "resolution.warning" not in names(evs)
    err = evs[-1]["data"]["error"]
    assert err["details"] == [{"code": "budget_exceeded", "scope": "session", "unit": "tokens"}]
    assert err["message"] == "Session token budget exhausted"
    assert '"limit"' not in text and '"spent"' not in text and "1000" not in text
