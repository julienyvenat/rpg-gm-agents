import uuid

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import ConsultLog, GameSession, MemoryMessage, Turn, TurnEvent
from rpg_gm_agents.errors import UpstreamUnavailable
from tests.support.env import CAMPAIGN, Env, arbiter_out, calls

CONSULT = ("gm-agents:consult",)


def arbiter_script(pc):
    return [calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"}),
                  ("roll_dice", {"expression": "1d20+5", "reason": "attack"}),
                  ("roll_dice", {"expression": "1d8+3", "reason": "damage"})), "done", arbiter_out(pc)]


def setup(tmp_path, script=None, **kw):
    e = Env(tmp_path, script, **kw)
    e.sid = e.create_session(seed="consult-seed").json()["id"]
    return e


def post(e, path, body, who="mj", scope=CONSULT):
    return e.client.post(f"/api/v1/consult/{path}", json=body, headers=e.h(who, scope=scope))


def arb_body(e, **over):
    body = {"session_id": e.sid, "actor_ref": f"characters:character/{e.pc}", "text": "Et si Elarion tirait sur le gobelin ?"}
    body.update(over)
    return body


def assert_no_side_effects(e, hp=20):
    assert e.world.characters.sheets[e.pc]["state"]["hp_current"] == hp
    assert e.world.characters.ops == []  # aucune opération d'état sur characters
    assert [c["tool"] for c in e.world.chars.calls if c["tool"] != "get_character"] == []
    with Session(e.services.engine) as s:
        assert s.exec(select(MemoryMessage)).all() == [] and s.exec(select(Turn)).all() == []
        assert s.exec(select(TurnEvent)).all() == []  # ni mémoire, ni journal des tours


def test_arbiter_consult_returns_a_proposal_and_changes_nothing(tmp_path):
    e = setup(tmp_path)
    e.provider.push(*arbiter_script(e.pc))
    r = post(e, "arbiter", arb_body(e))
    assert r.status_code == 200
    body = r.json()
    assert body["applied"] is False and body["visibility"] == "gm" and body["refused"] is None
    names = [x["event"] for x in body["events"]]
    assert names == ["roll", "roll", "rule.cited", "effect.proposed"]  # propositions : rien n'a été appliqué
    prop = body["events"][-1]["data"]
    assert prop["applicable"] is True and prop["target"] == e.pc  # applicable... mais jamais appliqué par la consultation
    assert body["usage"]["tokens"] > 0 and "seed" not in r.text and "consult-seed" not in r.text
    assert_no_side_effects(e)
    with Session(e.services.engine) as s:
        log = s.exec(select(ConsultLog)).one()
        assert log.kind == "arbiter" and log.actor_sub == "user/mj" and log.tokens > 0
        assert "tirait" not in str(log.model_dump())  # jamais le contenu de la demande
        assert s.get(GameSession, e.sid).spent_tokens == log.tokens  # la dépense compte dans la session


def test_consult_rolls_are_reproducible_and_separate_from_turn_rolls(tmp_path):
    def totals(tp):
        e = setup(tp)
        e.provider.push(*arbiter_script(e.pc), *arbiter_script(e.pc))
        a = post(e, "arbiter", arb_body(e)).json()["events"]
        b = post(e, "arbiter", arb_body(e)).json()["events"]
        return [x["data"]["total"] for x in a if x["event"] == "roll"], [x["data"]["total"] for x in b if x["event"] == "roll"]

    (a1, b1), (a2, b2) = totals(tmp_path), totals(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path)
    assert (a1, b1) == (a2, b2)  # même graine, mêmes consultations : mêmes jets
    assert a1 != b1  # chaque consultation a son propre espace de jets (pas de rejet « pour voir »)


def test_narrator_consult_uses_the_gm_view_and_writes_no_memory(tmp_path):
    e = setup(tmp_path, ["Ils trouveront un autel couvert de runes."])
    e.services.memory.append(e.sid, "gm", "SECRET-MJ-NOTE", visibility="gm")
    e.services.registry.enable_planned = True
    e.provider.script.insert(0, calls(("search_lore", {"q": "autel"})))
    r = post(e, "narrator", {"session_id": e.sid, "text": "Décris l'autel de la crypte", "scene_context": "Crypte humide."})
    assert r.status_code == 200
    body = r.json()
    assert body["visibility"] == "gm" and body["applied"] is False and "autel" in body["text"]
    prompts = " ".join(m.content or "" for req in e.provider.requests for m in req.messages)
    assert "SECRET-MJ-NOTE" in prompts  # vue MJ : l'historique réservé au MJ est disponible
    assert e.world.codex.calls[0]["token"] == "T"  # jeton MJ (pas le jeton joueur)
    with Session(e.services.engine) as s:  # mais rien n'est mémorisé : la consultation ne devient pas un fait de la partie
        assert [m.text for m in s.exec(select(MemoryMessage)).all()] == ["SECRET-MJ-NOTE"]
        assert s.exec(select(TurnEvent)).all() == []


def test_scene_consult_suggests_and_never_calls_media(tmp_path):
    sug = {"ambiance": "Lumière vacillante, gouttes d'eau, odeur de moisi.", "gm_tip": "Laisse un silence.",
           "image_worthy": True, "image_prompt": "A damp crypt lit by a single torch, dark fantasy"}
    e = setup(tmp_path, [sug, dict(sug, image_prompt="Look at http://evil.example/x.png")])
    r = post(e, "scene", {"session_id": e.sid, "text": "Les PJ entrent dans la crypte", "lang": "fr"}).json()
    assert r["suggestion"]["image_prompt"].startswith("A damp crypt") and r["suggestion"]["image_worthy"] is True
    assert r["applied"] is False and e.world.media.calls == []  # aucun appel à rpg-media, aucun coût média
    r2 = post(e, "scene", {"session_id": e.sid, "text": "idem"}).json()
    assert r2["suggestion"]["image_prompt"] is None and r2["suggestion"]["image_worthy"] is False  # prompt à URL écarté
    assert_no_side_effects(e)


def test_authorization_scopes_membership_and_validation(tmp_path):
    e = setup(tmp_path)
    ok_body = arb_body(e)
    assert post(e, "arbiter", ok_body, who="ana").status_code == 403  # joueur : jamais de consultation MJ
    assert post(e, "arbiter", ok_body, scope=("gm-agents:turn",)).status_code == 403  # mauvais scope
    assert e.client.post("/api/v1/consult/arbiter", json=ok_body).status_code == 401
    stranger = e.client.post("/api/v1/consult/arbiter", json=ok_body, headers=e.h("zed", scope=CONSULT, campaigns={"campaign/x": "gm"}))
    assert stranger.status_code == 404
    e.membership.table[("user/mj", CAMPAIGN)] = None  # MJ exclu entre-temps : le JWT reste valide mais l'accès est refusé
    assert post(e, "arbiter", ok_body).status_code == 404
    e.membership.table[("user/mj", CAMPAIGN)] = "player"  # rétrogradé
    assert post(e, "arbiter", ok_body).status_code == 403
    e.membership.table[("user/mj", CAMPAIGN)] = "gm"
    e.membership.down = True
    assert post(e, "arbiter", ok_body).status_code == 503  # hub indisponible : refus, pas d'autorisation par défaut
    e.membership.down = False
    for bad in (dict(text=""), dict(text="x" * 2001), dict(actor_ref="nope"), dict(lang="de"), dict(rogue=1), dict(session_id="")):
        assert post(e, "arbiter", arb_body(e, **bad)).status_code == 422, bad
    assert post(e, "arbiter", arb_body(e, session_id=str(uuid.uuid4()))).status_code == 404
    assert post(e, "arbiter", arb_body(e, actor_ref=f"characters:character/{uuid.uuid4()}")).status_code == 404  # PJ hors session
    e.client.post(f"/api/v1/sessions/{e.sid}/close", headers=e.h("mj"))
    r = post(e, "arbiter", ok_body)
    assert r.status_code == 409 and r.json()["error"]["details"] == [{"code": "session_closed"}]
    assert e.provider.requests == []  # aucun appel LLM pour une demande refusée


def test_consult_budget_and_failures_are_clean_and_accounted(tmp_path):
    e = setup(tmp_path, limits=Limits(max_tokens_per_turn=60, max_tokens_per_session=1_000_000))
    e.provider.push(*arbiter_script(e.pc))
    r = post(e, "arbiter", arb_body(e))
    assert r.status_code == 429 and r.json()["error"]["details"] == [{"code": "budget_exceeded"}]
    assert_no_side_effects(e)
    e2 = setup(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, [UpstreamUnavailable("LLM provider unavailable", reason="llm_unavailable")])
    r = post(e2, "scene", {"session_id": e2.sid, "text": "x"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "service_unavailable" and "request_id" in r.json()


def test_consult_arbiter_refusal_is_reported_not_applied(tmp_path):
    e = setup(tmp_path)
    e.provider.push(calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok",
                    arbiter_out(e.pc, mechanical=False, success=None, refusal="no ammunition", effects=[], roll_ids=[]))
    body = post(e, "arbiter", arb_body(e)).json()
    assert body["refused"] == "insufficient_data" and [x["event"] for x in body["events"]] == ["resolution.refused"]
    assert_no_side_effects(e)


def test_openapi_lists_consult_routes(tmp_path):
    e = setup(tmp_path)
    paths = e.client.get("/api/openapi.json").json()["paths"]
    assert {"/api/v1/consult/arbiter", "/api/v1/consult/narrator", "/api/v1/consult/scene"} <= set(paths)
