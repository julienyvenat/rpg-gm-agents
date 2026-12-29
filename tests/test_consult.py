import uuid

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import ConsultLog, GameSession, MemoryMessage, Turn, TurnEvent
from rpg_gm_agents.errors import UpstreamUnavailable
from tests.support.env import CAMPAIGN, Env, arbiter_out, calls

CONSULT = ("gm-agents:consult",)


def arbiter_script(pc):
    return [calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"}),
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
    assert r.status_code == 429 and r.json()["error"]["details"] == [
        {"code": "budget_exceeded", "scope": "turn", "unit": "tokens"}]
    assert_no_side_effects(e)
    e2 = setup(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, [UpstreamUnavailable("LLM provider unavailable", reason="llm_unavailable")])
    r = post(e2, "scene", {"session_id": e2.sid, "text": "x"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "service_unavailable" and "request_id" in r.json()


def test_consult_arbiter_refusal_is_reported_not_applied(tmp_path):
    e = setup(tmp_path)
    e.provider.push(calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"})), "ok",
                    arbiter_out(e.pc, mechanical=False, success=None, refusal="no ammunition", effects=[], roll_ids=[]))
    body = post(e, "arbiter", arb_body(e)).json()
    assert body["refused"] == "insufficient_data" and [x["event"] for x in body["events"]] == ["resolution.refused"]
    assert_no_side_effects(e)


def test_openapi_lists_consult_routes(tmp_path):
    e = setup(tmp_path)
    paths = e.client.get("/api/openapi.json").json()["paths"]
    assert {"/api/v1/consult/arbiter", "/api/v1/consult/narrator", "/api/v1/consult/scene"} <= set(paths)


# ---------- non-régression de la revue 08 ----------
SUG = {"ambiance": "Lumière vacillante.", "gm_tip": "Silence.", "image_worthy": False, "image_prompt": None}


def concurrent(e, bodies, path="scene"):
    import asyncio
    import httpx

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url="http://testserver") as c:
            return await asyncio.gather(*[c.post(f"/api/v1/consult/{path}", json=b, headers=e.h("mj", scope=CONSULT))
                                          for b in bodies])

    return asyncio.run(go())


def test_concurrent_consults_cannot_exceed_the_session_budget(tmp_path):
    e = setup(tmp_path, [SUG] * 12, delay=0.02, limits=Limits(max_tokens_per_turn=2000, max_tokens_per_session=1200))
    with Session(e.services.engine) as s:
        g = s.get(GameSession, e.sid)
        g.budget_tokens = 1200
        s.add(g)
        s.commit()
    rs = concurrent(e, [{"session_id": e.sid, "text": f"situation {i}"} for i in range(6)])
    codes = [r.status_code for r in rs]
    assert 429 in codes and 200 in codes
    with Session(e.services.engine) as s:
        assert s.get(GameSession, e.sid).spent_tokens <= 1200  # jamais au-delà du plafond, même en concurrence


def test_consult_during_a_running_turn_shares_the_same_budget(tmp_path):
    e = setup(tmp_path)
    assert e.services.budgets is e.services.turns.budgets
    sb1 = e.services.budgets.get(e.sid, e.services.settings.limits, 0, 0.0)
    assert e.services.budgets.get(e.sid, e.services.settings.limits, 999, 9.9) is sb1  # même objet, pas de nouvel instantané


def test_concurrent_consults_get_distinct_numbers_and_roll_spaces(tmp_path):
    e = setup(tmp_path, None, delay=0.02)

    def responder(req):  # sans état : les deux consultations entrelacent leurs appels au modèle
        if req.response_schema is not None:
            return arbiter_out(e.pc)
        if not any(m.role == "tool" for m in req.messages):
            return calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"}),
                         ("roll_dice", {"expression": "1d20+5", "reason": "attack"}),
                         ("roll_dice", {"expression": "1d8+3", "reason": "damage"}))
        return "done"

    e.provider.push(*[responder] * 8)
    rs = concurrent(e, [arb_body(e), arb_body(e)], path="arbiter")
    assert [r.status_code for r in rs] == [200, 200]
    rolls = [[x["data"]["total"] for x in r.json()["events"] if x["event"] == "roll"] for r in rs]
    assert rolls[0] != rolls[1]  # espaces de jets distincts
    with Session(e.services.engine) as s:
        assert s.get(GameSession, e.sid).consult_seq == 2


def test_rule_citation_missing_is_a_422_in_consultation(tmp_path):
    e = setup(tmp_path)
    e.provider.push(calls(("roll_dice", {"expression": "1d20", "reason": "attack"})), "ok",
                    arbiter_out(e.pc, roll_ids=["r0"], rule_refs=["rules:spell/wish"], effects=[]))
    r = post(e, "arbiter", arb_body(e))
    assert r.status_code == 422 and r.json()["error"]["details"] == [{"code": "rule_citation_missing"}]
    assert_no_side_effects(e)


def test_cancelled_llm_call_still_counts_the_estimated_input():
    import asyncio
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.llm.fake import FakeProvider
    from rpg_gm_agents.llm.types import Message

    s = Settings(provider="fake")
    c = LLMClient(FakeProvider(["x"], delay=5), s)
    sb = SessionBudget(s.limits)

    async def go():
        task = asyncio.create_task(c.complete("router", [Message("user", "y" * 300)], sb.open_turn()))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert sb.spent_tokens >= 100 and sb.reserved_tokens == 0  # l'entrée estimée est imputée, la réservation rendue


def test_players_do_not_see_session_spend(tmp_path):
    e = setup(tmp_path)
    assert e.client.get(f"/api/v1/sessions/{e.sid}", headers=e.h("ana")).json()["spent_tokens"] is None
    assert e.client.get(f"/api/v1/sessions/{e.sid}", headers=e.h("mj")).json()["spent_tokens"] == 0


def test_scene_consult_suggests_an_ambiance_the_human_gm_applies_or_not(tmp_path):
    """Pupitre d'ambiance, lot 2 : devant un MJ humain, le MJ IA suggère l'ambiance ; rien n'est appliqué. Une ambiance
    hors du vocabulaire de la bibliothèque est écartée."""
    sug = {"ambiance": "Brume, cordages qui grincent.", "gm_tip": "Laisse un silence.", "image_worthy": False,
           "image_prompt": None, "music": "tension"}
    e = setup(tmp_path, [sug, dict(sug, music="dubstep"), {k: v for k, v in sug.items() if k != "music"}])
    r = post(e, "scene", {"session_id": e.sid, "text": "Le quai la nuit", "lang": "fr"}).json()
    assert r["applied"] is False and r["suggestion"]["music"] == "tension"
    assert post(e, "scene", {"session_id": e.sid, "text": "idem"}).json()["suggestion"]["music"] is None
    assert post(e, "scene", {"session_id": e.sid, "text": "idem"}).json()["suggestion"]["music"] is None
    assert_no_side_effects(e)


def test_arbiter_consult_in_a_starfinder_game_returns_the_module_degree(tmp_path):
    """Systèmes de règles multiples, SR-3 : le MJ humain d'une partie Starfinder reçoit le degré de réussite du module."""
    e = Env(tmp_path)
    e.sid = e.create_session(seed="consult-seed", edition_id="sf2e-player-core").json()["id"]
    e.provider.push(calls(("roll_dice", {"expression": "1d20+7", "reason": "Acrobaties"})), "done",
                    {"action_type": "check", "mechanical": True, "success": False, "degree": "critical_success",
                     "summary": "saut", "roll_ids": ["r0"], "rule_refs": ["rules:module/resolution"], "effects": [],
                     "refusal": None})
    body = post(e, "arbiter", arb_body(e, text="Et si Elarion sautait par-dessus la passerelle ?")).json()
    assert body["degree"] == "critical_success" and body["success"] is True
    assert [x["data"]["mode"] for x in body["events"] if x["event"] == "roll"] == ["normal"]
    cited = [x["data"] for x in body["events"] if x["event"] == "rule.cited"]
    assert [(c["ref"], c["edition_id"], c["license"]) for c in cited] == [("rules:module/resolution", "sf2e-player-core", "ORC")]
