"""10c : `characters:get_character` n'est plus relu à chaque garde d'autorité ni à chaque lecture d'un tour, sans jamais servir
une valeur périmée après un effet (dégâts, soin, emplacement)."""
import asyncio
import json
import time
from uuid import uuid4

import pytest

from rpg_gm_agents.agents.effects import apply_effects
from rpg_gm_agents.agents.models import Effect
from rpg_gm_agents.auth import Principal
from rpg_gm_agents.config import Settings
from rpg_gm_agents.mcp_clients.registry import ENGINE
from rpg_gm_agents.table_bridge import TableBridge
from rpg_gm_agents.turns import TurnRequest
from tests.support.env import CAMPAIGN, Env, action_script
from tests.support.world import World


def run(c):
    return asyncio.run(c)


def sheet_calls(world):
    return [c for c in world.chars.calls if c["tool"] in ("get_character", "get_character_authority")]


def damage(pc, amount, eid="a0.e0"):
    return Effect(eid, "damage", "pc", pc, {"amount": amount}, ["rules:equipment/longsword"], True, roll_ids=["r0"])


# ---------- registre : cache LECTURE par tour, invalidé par toute mutation du PJ ----------
def test_reads_inside_a_turn_are_served_from_cache_and_are_copies():
    w = World()
    pc = w.characters.add_pc(hp=20)
    ctx = w.ctx(pc, read_cache={})
    first = run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx))
    second = run(w.registry.call("arbiter", "get_character", {"ident": pc}, ctx))
    assert first.ok and second.data == first.data and len(sheet_calls(w)) == 1
    second.data["state"]["hp_current"] = -99  # le consommateur ne peut pas corrompre le cache
    assert run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx)).data["state"]["hp_current"] == 20
    assert [t.cached for t in w.registry.traces if t.tool == "get_character"] == [False, True, True]


def test_no_cache_without_a_turn_cache_and_errors_are_not_cached():
    w = World()
    pc = w.characters.add_pc()
    for _ in range(3):
        run(w.registry.call(ENGINE, "get_character", {"ident": pc}, w.ctx(pc)))  # contexte sans read_cache
    assert len(sheet_calls(w)) == 3
    ctx = w.ctx(pc, read_cache={})
    del w.characters.sheets[pc]
    for _ in range(2):
        assert not run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx)).ok
    assert len(sheet_calls(w)) == 5  # l'échec n'est pas mémorisé


def test_cache_is_per_character_and_never_crosses_turns():
    w = World()
    a, b = w.characters.add_pc(name="A"), w.characters.add_pc(name="B")
    ctx1, ctx2 = w.ctx(a, b, read_cache={}), w.ctx(a, b, read_cache={})
    for ctx in (ctx1, ctx2):
        run(w.registry.call(ENGINE, "get_character", {"ident": a}, ctx))
        run(w.registry.call(ENGINE, "get_character", {"ident": b}, ctx))
    assert len(sheet_calls(w)) == 4


@pytest.mark.parametrize("tool,args,check", [
    ("apply_damage", {"amount": 5}, lambda s: s["state"]["hp_current"] == 15),
    ("heal", {"amount": 3}, lambda s: s["state"]["hp_current"] == 20),  # plafonné à hp_max
    ("spend_slot", {"pool": "spellcasting", "level": 1}, lambda s: s["state"]["spell_slots"]["1"] == 3),
    ("add_condition", {"ref": "condition/poisoned"}, lambda s: "condition/poisoned" in s["state"]["conditions"]),
])
def test_mutation_invalidates_the_cached_sheet_so_no_stale_value_is_served(tool, args, check):
    w = World()
    pc = w.characters.add_pc(hp=20)
    ctx = w.ctx(pc, read_cache={})
    before = run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx))
    version = before.data["version"]
    res = run(w.registry.call(ENGINE, tool, {"ident": pc, "expected_version": version, "operation_id": str(uuid4()), **args}, ctx))
    assert res.ok
    after = run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx))  # même tour, même contexte
    assert after.data["version"] == version + 1 and check(after.data)
    assert len(sheet_calls(w)) == 2  # relue en amont après la mutation, pas servie du cache


def test_failed_or_conflicting_mutation_also_invalidates():
    w = World()
    pc = w.characters.add_pc(hp=20)
    ctx = w.ctx(pc, read_cache={})
    run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx))
    w.characters.conflicts_to_inject = 1  # quelqu'un d'autre modifie la fiche : la mutation échoue en conflit de version
    res = run(w.registry.call(ENGINE, "apply_damage", {"ident": pc, "amount": 1, "expected_version": 2,
                                                       "operation_id": str(uuid4())}, ctx))
    assert not res.ok
    assert run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx)).data["version"] == 3
    assert len(sheet_calls(w)) == 2


def test_effects_always_reread_the_version_before_mutating_even_with_a_warm_cache():
    """Une fiche modifiée entre-temps par un tiers (version changée) ne casse pas l'effet : la version vient d'une lecture fraîche."""
    w = World()
    pc = w.characters.add_pc(hp=20)
    ctx = w.ctx(pc, read_cache={})
    run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx))  # cache chaud (version 2)
    w.characters.sheets[pc]["version"] = 7  # modification externe
    out = run(apply_effects([damage(pc, 4)], w.registry, ctx, mode="ai_gm"))
    assert [e.event for e in out] == ["effect.applied"]
    assert w.characters.sheets[pc]["state"]["hp_current"] == 16 and w.characters.sheets[pc]["version"] == 8
    # deux effets successifs sur le même PJ : le second voit la version incrémentée par le premier
    out = run(apply_effects([damage(pc, 2, "a1.e0"), damage(pc, 3, "a1.e1")], w.registry, ctx, mode="ai_gm"))
    assert [e.event for e in out] == ["effect.applied", "effect.applied"]
    assert w.characters.sheets[pc]["state"]["hp_current"] == 11
    assert run(w.registry.call(ENGINE, "get_character", {"ident": pc}, ctx)).data["state"]["hp_current"] == 11


def test_arbiter_reading_its_own_sheet_after_the_prompt_sheet_costs_no_upstream_call():
    from rpg_gm_agents.agents.arbiter import Arbiter, ArbiterRequest, register_dice_tool
    from rpg_gm_agents.config import Limits
    from rpg_gm_agents.dice import DiceRoller
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.llm.fake import FakeProvider
    from tests.support.world import calls
    from tests.test_arbiter import out

    w = World()
    pc = w.characters.add_pc()
    register_dice_tool(w.registry)
    s = Settings(provider="fake", limits=Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000))
    provider = FakeProvider([calls(("get_character", {"ident": pc})), "done", out(mechanical=False, success=None)])
    arbiter = Arbiter(LLMClient(provider, s), w.registry)
    ctx = w.ctx(pc, read_cache={})
    run(arbiter.resolve(ArbiterRequest(pc, "I look at my sheet"), ctx, SessionBudget(s.limits).new_turn(), DiceRoller("s", 1)))
    assert len(sheet_calls(w)) == 1  # avant : 2 (fiche du prompt + appel du modèle)
    tool_msg = next(m for m in provider.requests[1].messages if m.role == "tool")
    assert json.loads(tool_msg.content)["id"] == f"character/{pc}"


# ---------- gardes d'autorité d'un tour délégué : fiche relue au plus une fois par TTL ----------
def _guarded_turn(tmp_path, ttl):
    """Un vrai tour d'action dont chaque garde passe par TableBridge.authorize (hub simulé, characters compté)."""
    tmp_path.mkdir()
    env = Env(tmp_path, [], settings_over={"auth_sheet_ttl_s": ttl})
    env.provider.push(*action_script(env.pc))
    sub = "user/" + str(uuid4())
    env.membership.table[(sub, CAMPAIGN)] = "gm"
    ref = "characters:character/" + env.pc
    env.world.characters.sheets[env.pc].update(owner_sub=sub, campaign_ref=CAMPAIGN, edition_id="dnd5e-srd-5.2.1",
                                               universe_ref="codex:universe/aria")
    table_id = str(uuid4())
    hub = {"campaign_ref": CAMPAIGN, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1", "gm_type": "ai",
           "session": {"id": "session/" + table_id, "state": "running"},
           "participants": [{"role": "player", "user_id": sub, "character_ref": ref}]}
    bridge = TableBridge(env.services)

    async def context(_):
        return hub

    bridge.context = context
    principal = Principal({"sub": sub, "token_use": "user", "scope": ["gm-agents:run"], "exp": int(time.time()) + 300,
                           "campaigns": {CAMPAIGN: "gm"}})
    cache, guards = {}, [0]

    async def guard():
        guards[0] += 1
        return await bridge.authorize(principal, table_id, None, actor_ref=ref, mode="ai_gm", sheet_cache=cache)

    req = TurnRequest(session_id=env.create_session().json()["id"], actor_ref=ref, actor_name="Elarion", text="Je tire",
                      lang="fr", mode="ai_gm", operation_id=str(uuid4()), request_id=str(uuid4()), subject_sub=sub, authorize=guard)
    before = len(sheet_calls(env.world))

    async def play():
        events = [e async for e in await env.services.turns.start(req, "gm")]
        await env.services.turns.drain()
        return events

    events = env.client.portal.call(play)
    assert events[-1].event == "turn.completed", [e.event for e in events]
    return len(sheet_calls(env.world)) - before, guards[0]


def test_delegated_turn_rereads_the_character_sheet_once_instead_of_at_every_guard(tmp_path):
    reads_off, guards_off = _guarded_turn(tmp_path / "off", ttl=0.0)
    reads_on, guards_on = _guarded_turn(tmp_path / "on", ttl=5.0)
    # Mesure : sans cache chaque garde relit la fiche ; avec, une lecture d'autorité pour tout le tour.
    assert guards_off == guards_on and guards_on >= 10
    assert reads_off >= guards_off
    assert reads_on <= 4 < reads_off  # 1 lecture d'autorité + fiche de l'arbitre + relecture fraîche avant l'effet
    print(f"get_character: {reads_off} appels sans cache, {reads_on} avec (gardes: {guards_on})")


def test_authority_cache_is_bounded_by_ttl_and_never_keeps_state(tmp_path):
    env = Env(tmp_path, [], settings_over={"auth_sheet_ttl_s": 0.05})
    sub = "user/" + str(uuid4())
    env.membership.table[(sub, CAMPAIGN)] = "gm"
    ref = "characters:character/" + env.pc
    env.world.characters.sheets[env.pc].update(owner_sub=sub, campaign_ref=CAMPAIGN, edition_id="dnd5e-srd-5.2.1",
                                               universe_ref="codex:universe/aria")
    table_id = str(uuid4())
    hub = {"campaign_ref": CAMPAIGN, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1", "gm_type": "ai",
           "session": {"id": "session/" + table_id, "state": "running"},
           "participants": [{"role": "player", "user_id": sub, "character_ref": ref}]}
    bridge = TableBridge(env.services)

    async def context(_):
        return hub

    bridge.context = context
    principal = Principal({"sub": sub, "token_use": "user", "scope": ["gm-agents:run"], "exp": int(time.time()) + 300,
                           "campaigns": {CAMPAIGN: "gm"}})
    cache = {}

    async def go():
        for _ in range(5):
            await bridge.authorize(principal, table_id, None, actor_ref=ref, sheet_cache=cache)
        assert len(sheet_calls(env.world)) == 1
        await asyncio.sleep(0.08)
        await bridge.authorize(principal, table_id, None, actor_ref=ref, sheet_cache=cache)  # TTL échu : relecture
        env.world.characters.sheets[env.pc]["owner_sub"] = "user/" + str(uuid4())  # propriété transférée
        await asyncio.sleep(0.08)
        with pytest.raises(Exception):
            await bridge.authorize(principal, table_id, None, actor_ref=ref, sheet_cache=cache)  # révocation vue après le TTL

    env.client.portal.call(go)
    assert len(sheet_calls(env.world)) == 3
    assert set(cache[ref][1]) <= {"id", "owner_sub", "campaign_ref", "edition_id", "universe_ref", "name"}  # ni état ni PV


def test_ttl_setting_is_validated():
    assert Settings.from_env({}).auth_sheet_ttl_s == 0.0  # désactivé par défaut
    assert Settings.from_env({"GM_AGENTS_AUTH_SHEET_TTL_S": "5"}).auth_sheet_ttl_s == 5.0
    assert Settings.from_env({"GM_AGENTS_AUTH_SHEET_TTL_S": "0"}).auth_sheet_ttl_s == 0.0
    for bad in ("-1", "x", "600"):
        with pytest.raises(Exception):
            Settings.from_env({"GM_AGENTS_AUTH_SHEET_TTL_S": bad})
