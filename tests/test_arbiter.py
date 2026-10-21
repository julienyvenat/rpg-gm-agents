"""Situations SRD : attaque, sauvegarde, sort à concentration, états, ressources ; validation anti-hallucination.

Le LLM est un script : ces tests vérifient l'ENVELOPPE (jets réels, montants dérivés des jets, citations lues,
effets appliqués dans le bon ordre). La fidélité au SRD d'un vrai modèle est mesurée par le banc (tâche 10).
"""
import asyncio
import json
import uuid

import pytest

from rpg_gm_agents.agents.arbiter import Arbiter, ArbiterRequest, register_dice_tool
from rpg_gm_agents.agents.effects import apply_effects, operation_id
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import BudgetExceeded, GMError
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


def effect(kind, target, target_kind="pc", refs=("rules:equipment/longsword",), **kw):
    base = {"kind": kind, "target_kind": target_kind, "target": target, "roll_ids": [], "fraction": "full",
            "damage_type": None, "pool": None, "level": None, "condition": None, "rule_refs": list(refs), "note": ""}
    base.update(kw)
    return base


def read(type_, slug):
    return ("get_entity", {"type": type_, "slug_or_name": slug})


def roll(expr, reason):
    return ("roll_dice", {"expression": expr, "reason": reason})


class Setup:
    """`final` peut être un callable(setup) -> dict pour référencer l'UUID du PJ."""

    def __init__(self, steps, final, seed="seed-A", **pc):
        self.world = World()
        self.pc = self.world.characters.add_pc(**pc)
        register_dice_tool(self.world.registry)
        self.provider = FakeProvider([calls(*steps), "done", final(self) if callable(final) else final])
        s = Settings(provider="fake", limits=Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000))
        self.llm = LLMClient(self.provider, s)
        self.budget = SessionBudget(s.limits).new_turn()
        self.seed = seed
        self.roller = DiceRoller(seed, 1)
        self.ctx = self.world.ctx(self.pc)
        self.arbiter = Arbiter(self.llm, self.world.registry)

    def go(self, text="I attack", **kw):
        return run(self.arbiter.resolve(ArbiterRequest(self.pc, text, **kw), self.ctx, self.budget, self.roller))

    def apply(self, res, mode="ai_gm"):
        return run(apply_effects(res.effects, self.world.registry, self.ctx, mode=mode))

    @property
    def sheet(self):
        return self.world.characters.sheets[self.pc]


def total(seed, *rolls):
    r = DiceRoller(seed, 1)
    return [r.roll(e, f"r{i}").total for i, (e, _) in enumerate(rolls)]


# ---------- 1. attaque de mêlée : jets réels, citations, dégâts PNJ proposés non appliqués ----------
def test_melee_attack_on_npc_proposes_damage_derived_from_the_roll():
    s = Setup([read("equipment", "longsword"), read("monster", "goblin"), roll("1d20+5", "attack"), roll("1d8+3", "damage")],
              out(roll_ids=["r0", "r1"], rule_refs=["rules:equipment/longsword", "rules:monster/goblin"],
                  effects=[effect("damage", "Gobelin", "npc", roll_ids=["r1"], damage_type="slashing")]))
    res, events = s.go(summary="attack goblin", target="goblin")
    atk, dmg = total("seed-A", ("1d20+5", 0), ("1d8+3", 0))
    assert [r.total for r in res.rolls] == [atk, dmg]  # jets faits par le code
    assert [e.event for e in events] == ["roll", "roll", "rule.cited", "rule.cited", "effect.proposed"]
    cited = events[2].data
    assert cited["ref"] == "rules:equipment/longsword" and cited["edition_id"] == "dnd5e-srd-5.2.1"
    assert cited["license"] == "CC-BY-4.0" and "SRD" in cited["attribution"] and cited["excerpt"] == "Longsword"
    prop = events[-1].data
    assert prop["applicable"] is False and prop["params"] == {"amount": dmg} and prop["damage_type"] == "slashing"
    assert [c["tool"] for c in s.world.chars.calls] == ["get_character"]  # aucune mutation
    tools = {t.name for t in s.provider.requests[0].tools}
    assert "roll_dice" in tools and "apply_damage" not in tools and "search_lore" not in tools
    assert "natural" in events[0].data and events[0].data["crit"] in (None, "crit", "fumble")


# ---------- 2. attaque ratée ----------
def test_attack_miss_has_no_damage_effect():
    s = Setup([read("equipment", "longbow"), roll("1d20+5", "attack")],
              out(success=False, roll_ids=["r0"], rule_refs=["rules:equipment/longbow"]))
    res, events = s.go()
    assert res.success is False and res.effects == [] and [e.event for e in events] == ["roll", "rule.cited"]


# ---------- 3. sauvegarde : boule de feu, demi-dégâts calculés par le code, emplacement payé d'abord ----------
def test_fireball_half_damage_computed_by_code_and_slot_spent_first():
    s = Setup([read("spell", "fireball"), roll("8d6", "fireball damage"), roll("1d20+2", "Dex save Elarion")],
              lambda s: out(action_type="spell", roll_ids=["r0", "r1"], rule_refs=["rules:spell/fireball"], effects=[
                  effect("damage", s.pc, refs=["rules:spell/fireball"], roll_ids=["r0"], fraction="half",
                         damage_type="fire"),
                  effect("spend_slot", s.pc, refs=["rules:spell/fireball"], pool="spellcasting", level=3)]))
    res, _ = s.go()
    dmg = total("seed-A", ("8d6", 0))[0]
    assert res.effects[0].params == {"amount": dmg // 2}  # demi-dégâts, arrondi inférieur, par le code
    applied = s.apply(res)
    assert [e.event for e in applied] == ["effect.applied"] * 2
    assert [op[0] for op in s.world.characters.ops] == ["spend_slot", "apply_damage"]  # le coût d'abord
    assert s.sheet["state"]["hp_current"] == 20 - dmg // 2 and s.sheet["state"]["spell_slots"]["3"] == 1
    receipt = applied[1].data["receipt"]
    assert receipt["concentration_dc"] == max(10, dmg // 4) and receipt["at_zero_hp"] is False


def test_failed_slot_blocks_the_rest_of_the_spell():
    s = Setup([read("spell", "fireball"), roll("8d6", "dmg")],
              lambda s: out(rule_refs=["rules:spell/fireball"], roll_ids=["r0"], effects=[
                  effect("damage", s.pc, refs=["rules:spell/fireball"], roll_ids=["r0"]),
                  effect("spend_slot", s.pc, refs=["rules:spell/fireball"], pool="spellcasting", level=3)]),
              slots={"3": 0})
    res, _ = s.go()
    ev = s.apply(res)
    assert [(e.event, e.data["code"]) for e in ev] == [("effect.rejected", "slot_unavailable"),
                                                       ("effect.rejected", "prerequisite_failed")]
    assert s.sheet["state"]["hp_current"] == 20 and [o[0] for o in s.world.characters.ops] == ["spend_slot"]


# ---------- 4. concentration : DD fourni par le code après dégâts ; section citée ----------
def test_concentration_check_cites_a_section():
    s = Setup([("get_section", {"section_id": "spells/casting-spells"}), read("spell", "hold-person"),
               roll("1d20+2", "CON save DC 10")],
              out(action_type="save", roll_ids=["r0"], rule_refs=["rules:section/spells/casting-spells",
                                                                  "rules:spell/hold-person"]))
    res, _ = s.go()
    assert [c["ref"] for c in res.citations] == ["rules:section/spells/casting-spells", "rules:spell/hold-person"]
    assert "Constitution" in res.citations[0]["excerpt"]


# ---------- 5. état ----------
def test_condition_uses_catalog_key_without_rules_prefix_and_must_be_read():
    s = Setup([read("condition", "poisoned")],
              lambda s: out(action_type="other", rule_refs=["rules:condition/poisoned"], effects=[
                  effect("add_condition", s.pc, refs=["rules:condition/poisoned"], condition="rules:condition/poisoned")]))
    res, _ = s.go()
    assert res.effects[0].params == {"ref": "condition/poisoned"}
    assert s.apply(res)[0].event == "effect.applied" and s.sheet["state"]["conditions"] == ["condition/poisoned"]
    # une condition jamais lue ne peut pas être infligée, même avec une autre règle lue
    s2 = Setup([read("equipment", "longsword")],
               lambda s: out(rule_refs=["rules:equipment/longsword"], effects=[
                   effect("add_condition", s.pc, condition="condition/petrified")]))
    res2, ev2 = s2.go()
    assert res2.effects == [] and res2.dropped == ["effect:a0.e0:condition_not_read"] and res2.suspect
    assert ev2[-1].event == "resolution.warning" and ev2[-1].visibility == "gm"


# ---------- 6. soin ----------
def test_healing_amount_comes_from_the_roll_and_is_capped_by_characters():
    s = Setup([read("spell", "cure-wounds"), roll("1d8+4", "healing")],
              lambda s: out(roll_ids=["r0"], rule_refs=["rules:spell/cure-wounds"], effects=[
                  effect("heal", s.pc, refs=["rules:spell/cure-wounds"], roll_ids=["r0"])]), hp=20)
    s.sheet["state"]["hp_current"] = 18
    res, _ = s.go()
    s.apply(res)
    assert s.sheet["state"]["hp_current"] == 20


# ---------- 7. anti-hallucination ----------
def test_unread_citations_dropped_and_mechanical_without_citation_refused_but_rolls_kept():
    s = Setup([read("equipment", "longsword"), roll("1d20", "a")],
              out(roll_ids=["r0"], rule_refs=["rules:spell/wish", "rules:equipment/longsword", "garbage"]))
    res, _ = s.go()
    assert [c["ref"] for c in res.citations] == ["rules:equipment/longsword"]
    assert set(res.dropped) == {"ref:rules:spell/wish", "ref:garbage"}
    s2 = Setup([roll("1d20", "a")], out(roll_ids=["r0"], rule_refs=["rules:spell/wish"]))
    res2, ev2 = s2.go()
    assert res2.refused == "rule_citation_missing" and res2.effects == []
    assert [e.event for e in ev2] == ["roll", "resolution.refused"]  # le jet tiré reste journalisé


def test_search_alone_never_makes_a_rule_citable():
    s = Setup([("search_rules", {"query": "fireball"}), roll("1d20", "a")],
              out(roll_ids=["r0"], rule_refs=["rules:spell/fireball", "rules:section/spell/fireball"]))
    res, _ = s.go()
    assert res.refused == "rule_citation_missing"


def test_invented_roll_ids_dropped_and_uncited_rolls_still_emitted():
    s = Setup([read("equipment", "longsword"), roll("1d20", "a"), roll("1d20", "b")],
              out(roll_ids=["r0", "r7", "../x"], rule_refs=["rules:equipment/longsword"]))
    res, events = s.go()
    assert set(res.dropped) == {"roll:r7", "roll:../x", "roll_uncited:r1"}
    assert [e.event for e in events].count("roll") == 2  # tous les jets du tour sont visibles


def test_no_reroll_shopping_the_tool_refuses_a_second_roll_with_same_reason():
    s = Setup([read("equipment", "longsword"), roll("1d20+5", "attack"), roll("1d20+6", "attack"),
               roll("1d20+5", "attack again")],
              out(roll_ids=["r1"], rule_refs=["rules:equipment/longsword"]))
    res, _ = s.go()
    assert [r.reason for r in res.rolls] == ["attack", "attack again"]
    errs = [json.loads(m.content) for m in s.provider.requests[1].messages if m.role == "tool"]
    assert "error" in errs[2] and errs[2]["error"]["reason"] == "duplicate_roll_reason"
    assert errs[2]["previous_roll"]["roll_id"] == "r0"  # le modèle reçoit le jet déjà fait, pas une erreur muette


def test_effect_validation_amount_must_come_from_real_rolls():
    other = str(uuid.uuid4())
    s = Setup([read("equipment", "longsword"), roll("1d6", "dmg")],
              lambda s: out(rule_refs=["rules:equipment/longsword"], roll_ids=["r0"], effects=[
                  effect("damage", s.pc, refs=["rules:spell/wish"], roll_ids=["r0"]),  # règle non lue
                  effect("damage", s.pc),  # aucun jet
                  effect("damage", s.pc, roll_ids=["r9"]),  # jet inventé
                  effect("damage", s.pc, roll_ids=[]),
                  effect("spend_slot", s.pc, pool="spellcasting", level=10),
                  effect("add_condition", s.pc, condition="not a ref"),
                  effect("damage", other, roll_ids=["r0"]),  # PJ hors session
                  effect("damage", "../etc/passwd", roll_ids=["r0"]),
                  effect("damage", s.pc, roll_ids=["r0"])]))
    res, _ = s.go()
    assert len(res.effects) == 1 and res.effects[0].params["amount"] == res.rolls[0].total
    assert sum(d.startswith("effect:") for d in res.dropped) == 8
    # moitié d'un jet de 1 = 0 : rejeté plutôt qu'un dégât nul
    s2 = Setup([read("equipment", "longsword"), roll("1d2-1", "x")],
               lambda s: out(rule_refs=["rules:equipment/longsword"], roll_ids=["r0"], effects=[
                   effect("damage", s.pc, roll_ids=["r0"], fraction="half")]))
    r2, _ = s2.go()
    assert r2.effects == [] and r2.dropped == ["effect:a0.e0:bad_amount"]


def test_refusal_and_unreadable_or_oversized_sheet():
    s = Setup([read("equipment", "longsword")], out(mechanical=False, success=None, refusal="no spell slots left"))
    res, ev = s.go()
    assert res.refused == "insufficient_data" and [e.event for e in ev] == ["resolution.refused"]
    bad = Setup([], out())
    bad.world.characters.sheets.clear()
    res, ev = bad.go()
    assert res.refused == "insufficient_data" and bad.provider.requests == []
    big = Setup([], out())
    big.sheet["derived"]["huge"] = "x" * 7000  # l'essentiel ne tient pas : refus net, pas de JSON tronqué
    res, _ = big.go()
    assert res.refused == "insufficient_data" and big.provider.requests == []
    mid = Setup([read("equipment", "longsword")], out(mechanical=False, success=None))
    mid.sheet["data"]["notes"] = "y" * 7000  # `data` optionnelle : omise entière
    mid.go()
    prompt = mid.provider.requests[0].messages[1].content
    assert '"derived"' in prompt and "yyyy" not in prompt and prompt.count("{") == prompt.count("}")


def test_failed_tools_do_not_crash_and_unknown_entity_cannot_be_cited():
    s = Setup([read("spell", "no-such-spell")], out(mechanical=False, success=None, rule_refs=["rules:spell/no-such-spell"]))
    res, _ = s.go()
    assert res.refused is None and res.citations == [] and res.dropped == ["ref:rules:spell/no-such-spell"]
    tool_msg = next(m for m in s.provider.requests[1].messages if m.role == "tool")
    assert json.loads(tool_msg.content)["error"]["code"] == "not_found"


def test_arbiter_cannot_use_other_roles_tools_or_pick_edition():
    s = Setup([("search_lore", {"q": "x"}), ("apply_damage", {"ident": "x"}),
               ("get_entity", {"type": "equipment", "slug_or_name": "longsword", "edition": "evil"})],
              out(mechanical=False, success=None))
    s.go()
    errs = [json.loads(m.content).get("error", {}).get("code") for m in s.provider.requests[1].messages if m.role == "tool"]
    assert errs[:2] == ["tool_not_allowed", "tool_not_allowed"] and errs[2] is None
    assert s.world.rules.calls[0]["arguments"]["edition"] == "dnd5e-srd-5.2.1"
    assert not s.world.codex.calls and all(c["tool"] == "get_character" for c in s.world.chars.calls)


def _tool_msgs(s):
    return [json.loads(m.content) for m in s.provider.requests[1].messages if m.role == "tool"]


def test_invented_tool_name_is_an_error_for_the_model_and_the_turn_goes_on():
    """10a : un outil inventé ne fait pas échouer le tour ; le modèle reçoit la liste des outils permis."""
    s = Setup([("check_inventory", {"who": "x"}), read("equipment", "longsword"), roll("1d20+5", "attack")],
              out(roll_ids=["r0"], rule_refs=["rules:equipment/longsword"]))
    res, _ = s.go()
    first = _tool_msgs(s)[0]["error"]
    assert first["code"] == "tool_not_allowed" and "roll_dice" in first["message"] and "get_entity" in first["message"]
    assert "apply_damage" not in first["message"] and "check_inventory" in first["message"]
    assert res.refused is None and len(res.rolls) == 1  # le tour a continué et abouti
    assert not s.world.codex.calls and all(c["tool"] == "get_character" for c in s.world.chars.calls)


def test_invented_tool_name_is_sanitized_and_never_executed_even_if_it_names_an_engine_tool():
    evil = "apply_damage<script>" + "x" * 200
    s = Setup([(evil, {"ident": "x"}), ("create_entity", {"entity": {}})], out(mechanical=False, success=None))
    s.go()
    msgs = _tool_msgs(s)
    assert all(m["error"]["code"] == "tool_not_allowed" for m in msgs[:2])
    assert "<script>" not in msgs[0]["error"]["message"] and len(msgs[0]["error"]["message"]) < 400
    assert all(c["tool"] == "get_character" for c in s.world.chars.calls) and not s.world.codex.calls
    assert not any(t.tool in ("apply_damage", "create_entity") and t.ok for t in s.world.registry.traces)


def test_registry_level_unknown_tool_error_lists_allowed_tools_and_is_traced_without_secrets():
    s = Setup([], out(mechanical=False, success=None))
    text = run(s.world.registry.call_for_llm("arbiter", "nope_" + "z" * 100, {"token": "sk-SECRET"}, s.ctx))
    err = json.loads(text)["error"]
    assert err["code"] == "tool_not_allowed" and "roll_dice" in err["message"] and "sk-SECRET" not in text
    tr = s.world.registry.traces[-1]
    assert tr.tool == "<unknown>" and not tr.ok and tr.error_code == "tool_not_allowed" and "SECRET" not in repr(tr)


def test_invalid_roll_dice_returns_the_error_to_the_model_which_corrects_it():
    """10a : roll_dice en validation_error (expression ou arguments) : erreur rendue, pas d'échec du tour."""
    s = Setup([roll("d20+5", "attaque"), ("roll_dice", {"expression": "1d20"}), roll("1d20+5", "attaque")],
              out(roll_ids=["r0"], rule_refs=["rules:equipment/longsword"]))
    res, _ = s.go()
    errs = [m for m in _tool_msgs(s) if "error" in m]
    assert errs[0]["error"]["code"] == "validation_error" and "dice expression" in errs[0]["error"]["message"]
    assert errs[1]["error"]["code"] == "validation_error" and "reason" in errs[1]["error"]["message"]  # forme attendue
    assert [r.expression for r in res.rolls] == ["1d20+5"] and res.refused != "insufficient_data"


def test_endless_unknown_tools_are_bounded_by_max_rounds():
    s = Setup([("ghost", {})] * 30, out())
    s.arbiter = Arbiter(s.llm, s.world.registry, max_rounds=3)
    s.provider.script = [calls(("ghost", {}), ("ghost", {"a": 1})) for _ in range(5)]
    resolution, events = s.go()
    assert resolution.refused == 'tool_arguments_invalid'
    assert resolution.effects == [] and resolution.rolls == []
    assert len(s.provider.requests) == 2


# ---------- application des effets ----------
def simple_damage(**kw):
    return Setup([read("equipment", "longsword"), roll("1d6+1", "dmg")],
                 lambda s: out(rule_refs=["rules:equipment/longsword"], roll_ids=["r0"], effects=[
                     effect("damage", s.pc, roll_ids=["r0"])]), **kw)


def test_apply_is_idempotent_and_ids_are_unique_per_action():
    s = simple_damage()
    res, _ = s.go()
    amount = res.effects[0].params["amount"]
    first = s.apply(res)
    assert s.world.characters.ops[0][1]["operation_id"] == operation_id("turn-1", "a0.e0")
    again = s.apply(res)  # même tour rejoué : receipt restitué, pas de double dégât
    assert first[0].event == again[0].event == "effect.applied"
    assert s.sheet["state"]["hp_current"] == 20 - amount
    assert operation_id("turn-1", "a0.e0") != operation_id("turn-1", "a1.e0") != operation_id("turn-2", "a0.e0")
    with pytest.raises(GMError):
        operation_id("", "a0.e0")
    ctx_no_turn = s.world.ctx(s.pc, turn_id="")
    with pytest.raises(GMError):
        run(apply_effects(res.effects, s.world.registry, ctx_no_turn, mode="ai_gm"))


def test_version_conflict_retries_once_then_rejects_with_the_real_error_code():
    s = simple_damage()
    res, _ = s.go()
    s.world.characters.conflicts_to_inject = 1
    assert s.apply(res)[0].event == "effect.applied"
    s2 = simple_damage()
    res2, _ = s2.go()
    s2.world.characters.conflicts_to_inject = 2
    ev2 = s2.apply(res2)
    assert ev2[0].event == "effect.rejected" and ev2[0].data["code"] == "version_conflict"
    assert s2.sheet["state"]["hp_current"] == 20


def test_uninitialized_state_is_rejected_without_write():
    s = simple_damage(state=False)
    res, _ = s.go()
    ev = s.apply(res)
    assert ev[0].data["code"] == "state_not_initialized" and s.world.characters.ops == []


def test_human_gm_and_consult_modes_never_apply():
    s = simple_damage()
    res, events = s.go()
    for mode in ("human_gm", "consult", "anything"):
        assert s.apply(res, mode) == []
    assert s.world.characters.ops == [] and events[-1].event == "effect.proposed"


def test_multiple_effects_reread_version_and_zero_hp_is_flagged():
    s = Setup([read("equipment", "longsword"), roll("2d6+30", "a"), roll("2d6+30", "b")],
              lambda s: out(rule_refs=["rules:equipment/longsword"], roll_ids=["r0", "r1"], effects=[
                  effect("damage", s.pc, roll_ids=["r0"]), effect("damage", s.pc, roll_ids=["r1"])]), hp=20)
    res, _ = s.go()
    ev = s.apply(res)
    assert [e.event for e in ev] == ["effect.applied"] * 2
    assert [op[1]["expected_version"] for op in s.world.characters.ops] == [2, 3]
    assert ev[0].data["receipt"]["at_zero_hp"] is True and s.sheet["state"]["hp_current"] == 0


# ---------- déterminisme et budget ----------
def test_same_seed_same_resolution_rolls():
    def play(seed):
        s = Setup([read("equipment", "longsword"), roll("1d20+5", "attack")],
                  out(roll_ids=["r0"], rule_refs=["rules:equipment/longsword"]), seed=seed)
        return s.go()[0].rolls[0].total
    assert play("A") == play("A") and len({play(str(i)) for i in range(8)}) > 1


def test_llm_budget_exhaustion_propagates():
    s = Setup([read("equipment", "longsword")], out())
    s.budget.session.limits = Limits(max_tokens_per_turn=5, max_tokens_per_session=5)
    with pytest.raises(BudgetExceeded):
        s.go()


def test_roll_reuse_and_dice_abuse_are_rejected():
    s = Setup([read("equipment", "longsword"), roll("1d20+5", "attack"), roll("1d8", "dmg"), roll("100d1000", "huge"),
               roll("1d8+1", "dmg2")],
              lambda s: out(rule_refs=["rules:equipment/longsword"], roll_ids=["r0", "r1"], effects=[
                  effect("damage", s.pc, roll_ids=["r0"]),  # un d20 d'attaque n'est pas un jet de dégâts
                  effect("damage", s.pc, roll_ids=["r1"]),  # ok
                  effect("damage", s.pc, roll_ids=["r1"]),  # même jet, même cible : refusé
                  effect("heal", s.pc, roll_ids=["r1"]),  # même jet utilisé pour soigner : refusé
                  effect("damage", s.pc, roll_ids=["r2"]),  # 100d1000 : au-dessus du plafond par effet
                  effect("damage", "Orc", "npc", roll_ids=["r1"]),  # même jet sur une autre cible (zone) : accepté
                  effect("spend_slot", s.pc, pool="spellcasting", level=1),
                  effect("spend_slot", s.pc, pool="spellcasting", level=2)]))  # deuxième emplacement : refusé
    res, _ = s.go()
    assert [(e.kind, e.target_kind) for e in res.effects] == [("damage", "pc"), ("damage", "npc"), ("spend_slot", "pc")]
    assert sorted(d.split(":")[-1] for d in res.dropped if d.startswith("effect:")) == [
        "bad_amount", "duplicate_slot", "roll_reused", "roll_reused", "roll_reused"]


def test_real_sized_sheet_keeps_abilities_and_drops_creation_noise():
    """La vraie fiche characters est trop grosse (choix, provenance) : l'arbitre doit tout de même voir les caractéristiques."""
    sheet = {"id": "character/x", "name": "Elarion", "derived": {"hit_points": 8, "proficiency_bonus": 2}, "state": {"hp_current": 5},
             "data": {"creation": {"abilities": {"strength": 15, "intelligence": 13}, "class_ref": "class/wizard", "level": 1,
                                   "spells": {"prepared": ["spell/alarm"]}, "provenance": {"sha": "P" * 7000}},
                      "steps": ["S" * 3000]}}
    prompt = Arbiter._user_prompt(ArbiterRequest("x", "I cast a spell"), sheet)
    assert '"abilities": {"strength": 15, "intelligence": 13}' in prompt and "class/wizard" in prompt and "spell/alarm" in prompt
    assert "PPPP" not in prompt and "SSSS" not in prompt and len(prompt) < 2000
    assert Arbiter._user_prompt(ArbiterRequest("x", "y"), {**sheet, "derived": {"x": "D" * 7000}}) is None  # trop gros : refus


def test_citation_without_rules_prefix_is_normalized_but_still_must_have_been_read():
    s = Setup([read("equipment", "longsword"), roll("1d20", "a")],
              out(roll_ids=["r0"], rule_refs=["equipment/longsword", "spell/wish"]))
    res, _ = s.go()
    assert [c["ref"] for c in res.citations] == ["rules:equipment/longsword"]  # `spell/wish` normalisé mais jamais lu : écarté
    assert set(res.dropped) == {"ref:rules:spell/wish"}


def test_stalled_tools_do_not_hide_an_uncertain_authoritative_roll():
    from rpg_gm_agents.errors import UpstreamUnavailable
    class BrokenRoller:
        rolls=[]
        failed=False
        async def roll(self,*args,**kwargs):
            self.failed=True
            raise UpstreamUnavailable('Authoritative dice unavailable',reason='table_roll_uncertain')
    setup=Setup([],out())
    setup.provider.script=[calls(('roll_dice',{'expression':'1d20','reason':'attack'})),calls(('ghost',{}))]
    with pytest.raises(UpstreamUnavailable) as error:
        run(setup.arbiter.resolve(ArbiterRequest(setup.pc,'I attack'),setup.ctx,setup.budget,BrokenRoller()))
    assert error.value.reason=='table_roll_uncertain'


def test_existing_final_json_is_reused_without_repeating_the_model_call():
    steps=[read("equipment","longsword"),roll("1d20+5","attack"),roll("1d8+3","damage")]
    final=out(roll_ids=["r0","r1"],rule_refs=["rules:equipment/longsword"],
              effects=[effect("damage","Gobelin","npc",roll_ids=["r1"],damage_type="slashing")])
    s=Setup(steps,final)
    # The model's tool-free response is already valid JSON, no conversion call.
    s.provider.script=[calls(*steps),final]
    res,events=s.go()
    assert len(s.provider.requests)==2
    assert len(res.rolls)==2 and len(res.effects)==1
    assert res.effects[0].params['amount']==res.rolls[1].total
    assert [c['ref'] for c in res.citations]==['rules:equipment/longsword']


def test_reused_final_json_cannot_bypass_evidence_validation():
    final=out(roll_ids=['invented-roll'],rule_refs=['rules:spell/fabricated'],
              effects=[effect('damage','Gobelin','npc',roll_ids=['invented-roll'])])
    s=Setup([],final)
    s.provider.script=[final]
    res,_=s.go()
    assert len(s.provider.requests)==1
    assert not res.effects and not res.citations and not res.rolls
    assert res.dropped


def test_reused_final_json_does_not_bypass_post_response_authorization():
    final=out(mechanical=False,success=None)
    s=Setup([],final)
    revoked=[]
    async def authorize():
        if revoked:
            raise GMError('revoked')
    def response(request):
        revoked.append(True)
        return final
    s.budget.authorize=authorize
    s.provider.script=[response]
    with pytest.raises(GMError,match='revoked'):
        s.go()
    assert len(s.provider.requests)==1
    assert not s.roller.rolls
