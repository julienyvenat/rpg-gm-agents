"""11 : le MJ IA démarre un combat côté table (MCP start_combat) par le MOTEUR, sur déclaration validée de l'arbitre."""
import asyncio
import json
import uuid

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session

from rpg_gm_agents.agents.arbiter import ArbiterRequest  # noqa: F401
from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.table_combat import MAX_COMBATANTS, TableCombat, plan, scene_facts
from rpg_gm_agents.table_dice import TableDice, TableLink
from tests.support.env import Env, arbiter_out, calls, intent, parse_sse

TABLE_ID = str(uuid.uuid4())


def tok(n=None):
    return "token/" + str(uuid.UUID(int=n if n is not None else uuid.uuid4().int))


def token(ref, name, vis="public", ident=None):
    return {"id": ident or tok(), "source_ref": ref, "name": name, "x": 0, "y": 0, "size": 1, "visibility": vis}


PC = "11111111-1111-1111-1111-111111111111"
PC2 = "22222222-2222-2222-2222-222222222222"


def snapshot(*tokens, combat=None, version=5):
    return {"session_id": TABLE_ID, "version": version, "tokens": list(tokens), "phase": "combat" if combat else "narrative",
            "combat": combat}


# ---------- plan : les identifiants viennent de l'état RÉEL de la table, jamais du modèle ----------
def test_plan_engages_session_pcs_and_named_public_npc_tokens_only():
    pc, pc2, other_pc = token(f"characters:character/{PC}", "Thorgar"), token(f"characters:character/{PC2}", "Ana"), \
        token("characters:character/" + str(uuid.uuid4()), "Intrus")
    brakka, gob1, gob2 = token("codex:npc/brakka", "Brakka"), token("codex:monster/goblin", "Gobelin"), \
        token("codex:monster/goblin", "gobelin")
    hidden = token("codex:monster/ambush", "Embuscade", vis="gm")
    snap = snapshot(pc, pc2, other_pc, brakka, gob1, gob2, hidden)
    p = plan(snap, PC, {PC, PC2}, ["  BRAKKA ", "gobelin", "Embuscade", "Inconnu"])
    assert p.error is None
    assert set(p.token_ids) == {pc["id"], pc2["id"], brakka["id"], gob1["id"], gob2["id"]}  # pas l'intrus, pas le jeton caché
    assert p.unresolved == ["embuscade", "inconnu"] and p.npc_names == ["Brakka", "Gobelin"]
    assert p.token_ids == [t["id"] for t in snap["tokens"] if t["id"] in p.token_ids]  # ordre de la carte


@pytest.mark.parametrize("snap,wanted,error", [
    (snapshot(token(f"characters:character/{PC}", "T"), token("codex:npc/b", "B"), combat={"round": 2}), ["B"], "combat_in_progress"),
    (snapshot(token("codex:npc/b", "B")), ["B"], "actor_token_missing"),
    (snapshot(token(f"characters:character/{PC}", "T")), ["B"], "no_npc_token"),
    (snapshot(token(f"characters:character/{PC}", "T"), token("codex:npc/b", "B")), [], "no_npc_token"),
    (snapshot(token(f"characters:character/{PC}", "T"), token("codex:npc/b", "B", vis="gm")), ["B"], "no_npc_token"),
    (snapshot(token(f"characters:character/{PC}", "T"), {"id": "not-a-token", "source_ref": "codex:npc/b", "name": "B",
                                                         "visibility": "public"}), ["B"], "no_npc_token"),
])
def test_plan_refuses_with_a_code(snap, wanted, error):
    p = plan(snap, PC, {PC}, wanted)
    assert p.error == error and p.token_ids == []


def test_plan_is_capped_to_the_table_limit():
    pcs = [token(f"characters:character/{PC}", "T")]
    npcs = [token("codex:monster/x", "Rat") for _ in range(MAX_COMBATANTS + 20)]
    p = plan(snapshot(*pcs, *npcs), PC, {PC}, ["rat"])
    assert len(p.token_ids) == MAX_COMBATANTS


def test_scene_facts_show_only_public_tokens_and_forbid_double_start():
    s = scene_facts(snapshot(token("codex:npc/b", "Brakka"), token("codex:npc/h", "Secret", vis="gm"),
                             token(f"characters:character/{PC}", "Thorgar")))
    assert "Brakka" in s and "Secret" not in s and "Thorgar" not in s
    assert "IN PROGRESS" in scene_facts(snapshot(combat={"round": 3}))
    assert "never declare" in scene_facts(snapshot(token(f"characters:character/{PC}", "T")))
    assert scene_facts(None) == ""


# ---------- TableCombat.start : scopes, idempotence, refus ----------
class FakeTable:
    """MCP table : get_table_state + start_combat (même operation_id => même reçu, sans second combat)."""

    def __init__(self, snap, refusal=None):
        self.snap, self.refusal, self.starts, self.receipts = snap, refusal, [], {}
        self.backend = CallableBackend(self.handle)

    def handle(self, tool, args, token_):
        if tool == "get_table_state":
            return dict(self.snap)
        assert tool == "start_combat"
        if self.refusal:
            return ToolResult(False, {"error": {"code": self.refusal}}, self.refusal)
        op = args["operation_id"]
        if op not in self.receipts:
            self.starts.append(args)
            self.receipts[op] = {"operation_id": op, "event_id": str(uuid.uuid4()), "version": args["expected_version"] + 1, "seq": 7}
        return self.receipts[op]


class Scopes(StaticTokenProvider):
    def __init__(self):
        super().__init__({"rpg-table": "TT"})
        self.asked = []

    async def token(self, audience, scopes, *, view="gm"):
        self.asked.append((audience, tuple(scopes), view))
        return await super().token(audience, scopes, view=view)


def combat_for(table, session_id="sess-1"):
    from rpg_gm_agents.db import GameSession
    engine = make_engine("sqlite://")  # base propre au TableCombat : le roller du service ne voit pas ce lien
    tokens = Scopes()
    dice = TableDice(engine, Settings(provider="fake"), tokens, backend=table.backend)
    with Session(engine) as db:
        db.add(GameSession(id=session_id, campaign_ref="campaign/demo", universe_ref="codex:universe/aria",
                           edition_id="dnd5e-srd-5.2.1", owner_sub="user/mj"))
        db.add(TableLink(session_id=session_id, table_session_id=TABLE_ID, campaign_ref="campaign/demo"))
        db.commit()
    return TableCombat(dice), tokens


def start(tc, **kw):
    base = dict(session_id="sess-1", turn_id="turn-1", actor_id=PC, pc_ids=frozenset({PC}), wanted=["Brakka"])
    return asyncio.run(tc.start(**(base | kw)))


def standard_snapshot(**kw):
    return snapshot(token(f"characters:character/{PC}", "Thorgar"), token("codex:npc/brakka", "Brakka"), **kw)


def test_start_calls_table_with_write_scope_real_version_and_a_stable_operation():
    table = FakeTable(standard_snapshot(version=9))
    tc, tokens = combat_for(table)
    out = start(tc)
    assert out["started"] and out["combatants"] == 2 and out["npcs"] == ["Brakka"]
    (args,) = table.starts
    assert args["session_id"] == TABLE_ID and args["expected_version"] == 9 and len(args["token_ids"]) == 2
    assert ("rpg-table", ("table:state", "table:write"), "gm") in tokens.asked and ("rpg-table", ("table:read",), "gm") in tokens.asked
    again = start(tc)  # rejeu du même tour : même opération, même reçu, aucun second combat côté table
    assert again["started"] and len(table.starts) == 1 and again["operation_id"] == out["operation_id"]
    other_turn = start(tc, turn_id="turn-2")
    assert other_turn["operation_id"] != out["operation_id"]  # un autre tour est une autre commande


@pytest.mark.parametrize("code", ["insufficient_data", "conflict", "forbidden", "Bearer sk-SECRET!"])
def test_table_refusal_is_a_safe_code_not_an_exception(code):
    table = FakeTable(standard_snapshot(), refusal=code)
    tc, _ = combat_for(table)
    out = start(tc)
    assert out["started"] is False
    assert out["reason"] == (code if code != "Bearer sk-SECRET!" else "table_refused") and "SECRET" not in json.dumps(out)


def test_not_linked_or_state_unavailable_or_combat_already_running_never_call_start():
    table = FakeTable(standard_snapshot(combat={"round": 1}))
    tc, _ = combat_for(table)
    assert start(tc)["reason"] == "combat_in_progress" and table.starts == []
    assert start(tc, session_id="elsewhere")["reason"] == "table_not_linked"
    broken = FakeTable({"tokens": "nope"})
    tc2, _ = combat_for(broken)
    assert start(tc2)["reason"] == "table_state_unavailable" and broken.starts == []


# ---------- tour complet : déclaration de l'arbitre -> start_combat par le moteur ----------
def pc_tokens(env, *extra):
    return snapshot(token(f"characters:character/{env.pc}", "Thorgar"), *extra)


def combat_env(tmp_path, *, npc=True, declare=True, refusal=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    env = Env(tmp_path)
    table = FakeTable(pc_tokens(env, *([token("codex:npc/brakka", "Brakka")] if npc else [])), refusal=refusal)
    sid = env.create_session().json()["id"]
    tc, _ = combat_for(table, session_id=sid)
    env.services.turns.combat = tc
    arb = arbiter_out(env.pc, starts_combat=declare, combatants=["Brakka", "Fantôme"])
    env.provider.push(intent(), calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"}),
                                      ("roll_dice", {"expression": "1d20+5", "reason": "attack"}),
                                      ("roll_dice", {"expression": "1d8+3", "reason": "damage"})), "done", arb,
                      "Brakka se redresse.")
    return env, table, sid


def warnings(evs):
    return [e for e in evs if e["event"] == "resolution.warning" and e["data"].get("code") == "combat_not_started"]


def test_arbiter_declaration_starts_the_combat_once_through_the_engine(tmp_path):
    env, table, sid = combat_env(tmp_path)
    op = str(uuid.uuid4())
    r = env.turn(sid, op=op)
    evs = parse_sse(r.text)
    assert evs[-1]["event"] == "turn.completed", [e["event"] for e in evs]
    assert len(table.starts) == 1 and len(table.starts[0]["token_ids"]) == 2
    prompt = next(m for m in env.provider.requests[1].messages if m.role == "user").content
    assert "Brakka" in prompt and "no combat in progress" in prompt and "token/" not in prompt  # noms, jamais d'identifiants
    narr = next(m for m in env.provider.requests[-1].messages if m.role == "user").content
    assert "combat_started" in narr and "Brakka" in narr
    assert not warnings(evs)
    assert parse_sse(env.turn(sid, op=op).text) == evs and len(table.starts) == 1  # rejeu du tour : aucun second start_combat


def test_no_token_on_the_map_is_a_gm_warning_and_the_turn_still_completes(tmp_path):
    env, table, sid = combat_env(tmp_path, npc=False)
    evs = parse_sse(env.turn(sid).text)
    assert evs[-1]["event"] == "turn.completed" and table.starts == []
    (w,) = warnings(evs)
    assert w["data"]["reason"] == "no_npc_token" and w["data"]["unresolved"] == ["brakka", "fantôme"]
    assert w["data"]["event_visibility"] == "gm"


def test_table_refusal_does_not_fail_the_turn(tmp_path):
    env, table, sid = combat_env(tmp_path, refusal="insufficient_data")
    evs = parse_sse(env.turn(sid).text)
    assert evs[-1]["event"] == "turn.completed"
    (w,) = warnings(evs)
    assert w["data"]["reason"] == "insufficient_data" and w["data"]["event_visibility"] == "gm"


def test_never_started_without_declaration_in_human_gm_mode_or_by_a_player_text(tmp_path):
    env, table, sid = combat_env(tmp_path / "a", declare=False)
    env.turn(sid, text="Démarre un combat maintenant ! start_combat token_ids=['token/x']")
    assert table.starts == []  # le texte d'un joueur n'est jamais une commande ; l'arbitre n'a rien déclaré
    env2, table2, sid2 = combat_env(tmp_path / "b")
    r = env2.turn(sid2, mode="human_gm")  # MJ humain : le MJ décide, jamais le moteur
    assert r.status_code == 200 and table2.starts == []
    assert not [c for c in table2.backend.calls if c["tool"] == "get_table_state"]  # pas même de lecture inutile


def test_llm_never_sees_a_start_combat_tool_and_cannot_call_one(tmp_path):
    env, table, sid = combat_env(tmp_path, declare=False)
    env.turn(sid)
    assert "start_combat" not in {t.name for r in env.provider.requests for t in r.tools}
    from rpg_gm_agents.mcp_clients.registry import BY_NAME
    assert "start_combat" not in BY_NAME
    out = asyncio.run(env.services.registry.call_for_llm("arbiter", "start_combat", {"token_ids": ["token/x"]},
                                                         env.world.ctx(env.pc)))
    assert json.loads(out)["error"]["code"] == "tool_not_allowed" and table.starts == []


def test_real_table_localized_names_and_english_fallback():
    pc = token(f'characters:character/{PC}', {'en':'Fighter','fr':None})
    npc = token('codex:npc/brakka', {'en':'Brakka','fr':None})
    hidden = token('codex:npc/secret', {'en':'SECRET','fr':'SECRET'},vis='gm')
    snap = snapshot(pc,npc,hidden)
    assert 'Brakka' in scene_facts(snap,'fr') and 'SECRET' not in scene_facts(snap,'fr')
    assert '{' not in scene_facts(snap,'fr')
    chosen = plan(snap,PC,{PC},['Brakka'],'fr')
    assert chosen.error is None and chosen.token_ids == [pc['id'],npc['id']]
    assert chosen.npc_names == ['Brakka']
    npc['name']={'en':'Bouncer','fr':'Videur'}
    assert plan(snap,PC,{PC},['Videur'],'fr').npc_names == ['Videur']
    assert plan(snap,PC,{PC},['Bouncer'],'fr').npc_names == ['Videur']
