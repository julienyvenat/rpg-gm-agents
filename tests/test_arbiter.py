"""Situations SRD : attaque, sauvegarde, sort à concentration, états, ressources ; validation anti-hallucination."""
import asyncio
import json
import uuid

import pytest

from rpg_gm_agents.agents.arbiter import Arbiter, ArbiterRequest, register_dice_tool
from rpg_gm_agents.agents.effects import apply_effects, operation_id
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from tests.support.world import World, calls


def run(c):
    return asyncio.run(c)


def out(**kw):
    base = {"action_type": "attack", "mechanical": True, "success": True, "summary": "ok", "roll_ids": [],
            "rule_refs": [], "effects": [], "refusal": None}
    base.update(kw)
    return base


def effect(kind, target, target_kind="pc", refs=("rules:weapon/longsword",), **kw):
    base = {"kind": kind, "target_kind": target_kind, "target": target, "amount": None, "pool": None, "level": None,
            "condition": None, "rule_refs": list(refs), "note": ""}
    base.update(kw)
    return base


class Setup:
    def __init__(self, script, seed="seed-A", **pc):
        self.world = World()
        self.pc = self.world.characters.add_pc(**pc)
        register_dice_tool(self.world.registry)
        self.provider = FakeProvider(script)
        s = Settings(provider="fake", limits=Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000))
        self.llm = LLMClient(self.provider, s)
        self.budget = SessionBudget(s.limits).new_turn()
        self.roller = DiceRoller(seed, 1)
        self.ctx = self.world.ctx(self.pc)
        self.arbiter = Arbiter(self.llm, self.world.registry)

    def go(self, text="I attack", **kw):
        return run(self.arbiter.resolve(ArbiterRequest(self.pc, text, **kw), self.ctx, self.budget, self.roller))


def expected_total(seed, expr):
    return DiceRoller(seed, 1).roll(expr).total


# ---------- 1. attaque réussie (arme, jet contre CA, dégâts) ----------
def test_melee_attack_hits_and_damages_npc_without_applying():
    goblin = "Gobelin"
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"}),
                     ("get_entity", {"type": "monster", "slug_or_name": "goblin"}),
                     ("roll_dice", {"expression": "1d20+5", "reason": "attack"}),
                     ("roll_dice", {"expression": "1d8+3", "reason": "damage"})),
               "done",
               out(roll_ids=["r0", "r1"], rule_refs=["rules:weapon/longsword", "rules:monster/goblin"],
                   effects=[effect("damage", goblin, "npc", amount=9)])])
    res, events = s.go(summary="attack goblin", target="goblin")
    assert res.refused is None and [r.roll_id for r in res.rolls] == ["r0", "r1"]
    assert res.rolls[0].total == expected_total("seed-A", "1d20+5")  # jet fait par le code, pas par le LLM
    names = [e.event for e in events]
    assert names == ["roll", "roll", "rule.cited", "rule.cited", "effect.proposed"]
    cited = [e.data for e in events if e.event == "rule.cited"]
    assert cited[0]["ref"] == "rules:weapon/longsword" and cited[0]["edition_id"] == "dnd5e-srd-5.2.1"
    assert cited[0]["license"] == "CC-BY-4.0" and "SRD" in cited[0]["attribution"]
    prop = events[-1].data
    assert prop["applicable"] is False and prop["target_kind"] == "npc" and prop["params"] == {"amount": 9}
    assert s.world.chars.calls == [{"tool": "get_character", "arguments": {"ident": s.pc, "lang": "en"},
                                    "token": "T", "request_id": s.ctx.request_id}]  # seule lecture, aucune mutation
    # les outils vus par le modèle : pas de mutation, le dé est local
    tools = {t.name for t in s.provider.requests[0].tools}
    assert "roll_dice" in tools and "apply_damage" not in tools and "search_lore" not in tools


# ---------- 2. attaque ratée ----------
def test_attack_miss_has_no_damage_effect():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longbow"}),
                     ("roll_dice", {"expression": "1d20+5", "reason": "attack"})),
               "miss", out(success=False, roll_ids=["r0"], rule_refs=["rules:weapon/longbow"])])
    res, events = s.go()
    assert res.success is False and res.effects == [] and [e.event for e in events] == ["roll", "rule.cited"]


# ---------- 3. sauvegarde : boule de feu sur le groupe ----------
def test_fireball_save_damages_pc_and_costs_slot():
    s = Setup([calls(("get_entity", {"type": "spell", "slug_or_name": "fireball"}),
                     ("roll_dice", {"expression": "8d6", "reason": "fireball damage"}),
                     ("roll_dice", {"expression": "1d20+2", "reason": "Dex save"})),
               "ok",
               out(action_type="spell", roll_ids=["r0", "r1"], rule_refs=["rules:spell/fireball"], effects=[])])
    # le script final dépend de l'UUID du PJ : on le construit après coup
    s.provider.script[-1] = out(action_type="spell", roll_ids=["r0", "r1"], rule_refs=["rules:spell/fireball"], effects=[
        effect("damage", s.pc, refs=["rules:spell/fireball"], amount=14),
        effect("spend_slot", s.pc, refs=["rules:spell/fireball"], pool="spellcasting", level=3)])
    res, events = s.go()
    assert [e.kind for e in res.effects] == ["damage", "spend_slot"] and all(e.applicable for e in res.effects)
    applied = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert [e.event for e in applied] == ["effect.applied", "effect.applied"]
    sheet = s.world.characters.sheets[s.pc]
    assert sheet["state"]["hp_current"] == 6 and sheet["state"]["spell_slots"]["3"] == 1 and sheet["version"] == 4
    assert applied[0].data["receipt"]["hp_current"] == 6


# ---------- 4. sort à concentration : sauvegarde de Constitution ----------
def test_concentration_check_cites_a_section():
    s = Setup([calls(("get_section", {"section_id": "spells/casting-spells"}),
                     ("get_entity", {"type": "spell", "slug_or_name": "hold-person"}),
                     ("roll_dice", {"expression": "1d20+2", "reason": "CON save DC 10"})),
               "done",
               out(action_type="save", roll_ids=["r0"], success=True,
                   rule_refs=["rules:section/spells/casting-spells", "rules:spell/hold-person"],
                   summary="CON save vs DC 10")])
    res, events = s.go()
    refs = [c["ref"] for c in res.citations]
    assert refs == ["rules:section/spells/casting-spells", "rules:spell/hold-person"] and res.success is True


# ---------- 5. état : empoisonné ----------
def test_condition_applied_through_characters():
    s = Setup([calls(("get_entity", {"type": "condition", "slug_or_name": "poisoned"})), "ok", ""])
    s.provider.script[-1] = out(action_type="other", rule_refs=["rules:condition/poisoned"], effects=[
        effect("add_condition", s.pc, refs=["rules:condition/poisoned"], condition="rules:condition/poisoned")])
    res, _ = s.go()
    applied = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert applied[0].event == "effect.applied"
    assert s.world.characters.sheets[s.pc]["state"]["conditions"] == ["rules:condition/poisoned"]


# ---------- 6. soin ----------
def test_healing_is_capped_by_characters_not_the_arbiter():
    s = Setup([calls(("get_entity", {"type": "spell", "slug_or_name": "cure-wounds"}),
                     ("roll_dice", {"expression": "1d8+4"})), "ok", ""], hp=20)
    s.world.characters.sheets[s.pc]["state"]["hp_current"] = 18
    s.provider.script[-1] = out(action_type="spell", roll_ids=["r0"], rule_refs=["rules:spell/cure-wounds"],
                                effects=[effect("heal", s.pc, refs=["rules:spell/cure-wounds"], amount=9)])
    res, _ = s.go()
    run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert s.world.characters.sheets[s.pc]["state"]["hp_current"] == 20


# ---------- 7. anti-hallucination ----------
def test_citation_not_consulted_is_dropped_and_mechanical_without_citation_is_refused():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"}),
                     ("roll_dice", {"expression": "1d20"})), "ok",
               out(roll_ids=["r0"], rule_refs=["rules:spell/wish", "rules:weapon/longsword", "garbage"])])
    res, _ = s.go()
    assert [c["ref"] for c in res.citations] == ["rules:weapon/longsword"]
    assert set(res.dropped) == {"ref:rules:spell/wish", "ref:garbage"}
    s2 = Setup([calls(("roll_dice", {"expression": "1d20"})), "ok", out(roll_ids=["r0"], rule_refs=["rules:spell/wish"])])
    res2, ev2 = s2.go()
    assert res2.refused == "rule_citation_missing" and res2.rolls == [] and res2.effects == []
    assert [e.event for e in ev2] == ["resolution.refused"] and ev2[0].data == {"code": "rule_citation_missing"}


def test_invented_roll_ids_are_dropped():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok",
               out(roll_ids=["r0", "r7", "../x"], rule_refs=["rules:weapon/longsword"])])
    res, _ = s.go()
    assert res.rolls == [] and set(res.dropped) == {"roll:r0", "roll:r7", "roll:../x"}


def test_effects_without_consulted_rule_or_with_bad_params_are_dropped():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""])
    other = str(uuid.uuid4())
    s.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[
        effect("damage", s.pc, refs=["rules:spell/wish"], amount=5),  # règle non consultée
        effect("damage", s.pc, amount=0),  # montant invalide
        effect("damage", s.pc, amount=2_000_000),
        effect("damage", s.pc, amount=None),
        effect("spend_slot", s.pc, pool="spellcasting", level=10),
        effect("add_condition", s.pc, condition="not a ref"),
        effect("damage", other, amount=3),  # PJ hors session
        effect("damage", "../etc/passwd", amount=3),
        effect("damage", s.pc, amount=4)])
    res, _ = s.go()
    assert [e.params for e in res.effects] == [{"amount": 4}] and len(res.dropped) == 8


def test_refusal_and_unreadable_sheet():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok",
               out(mechanical=False, success=None, refusal="no spell slots left")])
    res, ev = s.go()
    assert res.refused == "insufficient_data" and [e.event for e in ev] == ["resolution.refused"]
    bad = Setup([])
    bad.world.characters.sheets.clear()
    res, ev = bad.go()
    assert res.refused == "insufficient_data" and bad.provider.requests == []


def test_failed_tools_do_not_crash_and_unknown_entity_cannot_be_cited():
    s = Setup([calls(("get_entity", {"type": "spell", "slug_or_name": "no-such-spell"})), "ok",
               out(mechanical=False, success=None, rule_refs=["rules:spell/no-such-spell"])])
    res, _ = s.go()
    assert res.refused is None and res.citations == [] and res.dropped == ["ref:rules:spell/no-such-spell"]
    tool_msg = next(m for m in s.provider.requests[1].messages if m.role == "tool")
    assert json.loads(tool_msg.content)["error"]["code"] == "not_found"


def test_arbiter_cannot_use_other_roles_tools_or_pick_edition():
    s = Setup([calls(("search_lore", {"q": "x"}), ("apply_damage", {"ident": "x"}),
                     ("get_entity", {"type": "weapon", "slug_or_name": "longsword", "edition": "evil"})),
               "ok", out(mechanical=False, success=None)])
    s.go()
    msgs = s.provider.requests[1].messages
    errs = [json.loads(m.content).get("error", {}).get("code") for m in msgs if m.role == "tool"]
    assert errs[:2] == ["tool_not_allowed", "tool_not_allowed"] and errs[2] is None
    assert s.world.rules.calls[0]["arguments"]["edition"] == "dnd5e-srd-5.2.1"
    assert not s.world.codex.calls and all(c["tool"] == "get_character" for c in s.world.chars.calls)


# ---------- application des effets ----------
def test_apply_is_idempotent_and_replayable_with_same_operation_id():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""])
    s.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[effect("damage", s.pc, amount=5)])
    res, _ = s.go()
    first = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    version_after = s.world.characters.sheets[s.pc]["version"]
    assert s.world.characters.ops[0][1]["operation_id"] == operation_id("turn-1", "e0")
    # nouvelle tentative du même tour : le version attendu a changé, mais le receipt idempotent évite le double effet
    again = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert first[0].event == again[0].event == "effect.applied"
    assert s.world.characters.sheets[s.pc]["state"]["hp_current"] == 15 and s.world.characters.sheets[s.pc]["version"] == version_after
    assert operation_id("turn-1", "e0") != operation_id("turn-2", "e0") and uuid.UUID(operation_id("t", "e"))


def test_version_conflict_retries_once_then_rejects():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""])
    s.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[effect("damage", s.pc, amount=5)])
    res, _ = s.go()
    s.world.characters.conflicts_to_inject = 1
    ev = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert ev[0].event == "effect.applied"
    s2 = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""])
    s2.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[effect("damage", s2.pc, amount=5)])
    res2, _ = s2.go()
    s2.world.characters.conflicts_to_inject = 2
    ev2 = run(apply_effects(res2.effects, s2.world.registry, s2.ctx, mode="ai_gm"))
    assert ev2[0].event == "effect.rejected" and ev2[0].data["code"] == "version_conflict"
    assert s2.world.characters.sheets[s2.pc]["state"]["hp_current"] == 20


def test_uninitialized_state_is_rejected_without_write():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""], state=False)
    s.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[effect("damage", s.pc, amount=5)])
    res, _ = s.go()
    ev = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert ev[0].event == "effect.rejected" and ev[0].data["code"] == "state_not_initialized"
    assert s.world.characters.ops == []


def test_human_gm_and_consult_modes_never_apply():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""])
    s.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[effect("damage", s.pc, amount=5)])
    res, events = s.go()
    for mode in ("human_gm", "consult", "anything"):
        assert run(apply_effects(res.effects, s.world.registry, s.ctx, mode=mode)) == []
    assert s.world.characters.ops == [] and events[-1].event == "effect.proposed"


def test_multiple_effects_reread_version_between_each():
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", ""])
    s.provider.script[-1] = out(rule_refs=["rules:weapon/longsword"], effects=[
        effect("damage", s.pc, amount=3), effect("damage", s.pc, amount=4), effect("damage", s.pc, amount=5)])
    res, _ = s.go()
    ev = run(apply_effects(res.effects, s.world.registry, s.ctx, mode="ai_gm"))
    assert [e.event for e in ev] == ["effect.applied"] * 3
    assert [op[1]["expected_version"] for op in s.world.characters.ops] == [2, 3, 4]
    assert s.world.characters.sheets[s.pc]["state"]["hp_current"] == 8


# ---------- budget et déterminisme ----------
def test_same_seed_same_resolution_rolls():
    def play(seed):
        s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"}),
                         ("roll_dice", {"expression": "1d20+5"})), "ok",
                   out(roll_ids=["r0"], rule_refs=["rules:weapon/longsword"])], seed=seed)
        return s.go()[0].rolls[0].total
    assert play("A") == play("A") and len({play(str(i)) for i in range(8)}) > 1


def test_llm_budget_exhaustion_propagates():
    from rpg_gm_agents.errors import BudgetExceeded
    s = Setup([calls(("get_entity", {"type": "weapon", "slug_or_name": "longsword"})), "ok", out()])
    s.budget.session.limits = Limits(max_tokens_per_turn=5, max_tokens_per_session=5)
    with pytest.raises(BudgetExceeded):
        s.go()
