"""Systèmes de règles multiples, SR-1 et SR-3 : le MJ IA suit le module de l'édition de la partie, rien de la 5e en dur.

Arbitre scripté (FakeProvider) dans une partie Starfinder 2e puis 5e, faux fournisseur réactif sur une partie entière.
"""
import json

from rpg_gm_agents import harness, hidden_rolls, rules_system
from rpg_gm_agents.agents import arbiter
from rpg_gm_agents.testing.rules_modules import MODULES
from tests.support.world import World
from tests.test_arbiter import Setup, out, roll, run

STARFINDER = "sf2e-player-core"
FOUR = ["critical_failure", "failure", "success", "critical_success"]


def starfinder(setup):
    setup.ctx.edition_id = STARFINDER
    return setup


def system_prompt(setup):
    return setup.provider.requests[0].messages[0].content


def tool_results(setup, name):
    return [m.content for r in setup.provider.requests for m in r.messages if m.role == "tool" and m.name == name]


def test_no_5e_rule_is_written_in_the_arbiter_or_hidden_roll_instructions():
    world = World()
    hidden_rolls.register_hidden_roll_tools(world.registry, table=None)
    texts = [arbiter.SYSTEM, *(d.description for d in world.registry.tools_for("arbiter"))]
    for text in texts:
        for fifth in ("spell_save_dc", "8 +", "d20-tests", "ability-checks", "20 naturel", "doublés", "natural d20 and crit"):
            assert fifth not in text, (fifth, text[:80])


def test_starfinder_arbiter_reads_its_module_four_degrees_and_no_advantage():
    s = starfinder(Setup([roll("1d20+7 adv", "Acrobaties"), roll("1d20+7", "Acrobaties")],
                         out(action_type="check", success=False, degree="critical_success", roll_ids=["r0"],
                             rule_refs=["rules:module/resolution"])))
    res, events = s.go("Je saute par-dessus la passerelle")
    prompt = system_prompt(s)
    assert "sf2e-player-core" in prompt and "critical_success (Succès critique)" in prompt and "Marge critique 10" in prompt
    assert "normal seulement" in prompt and "' adv'" not in prompt and "Action ×3" in prompt and "Qualifié 15" in prompt
    assert "dnd5e" not in prompt and "Avantage" not in prompt
    refused = json.loads(tool_results(s, "roll_dice")[0])
    assert refused["error"]["reason"] == "roll_mode_not_in_rules"  # l'avantage n'existe pas : aucun dé tiré
    assert [r.mode for r in res.rolls] == ["normal"]
    assert res.degree == "critical_success" and res.success is True  # `success` suit le degré du module, pas le modèle
    cited = next(e.data for e in events if e.event == "rule.cited")
    assert cited["ref"] == "rules:module/resolution" and cited["edition_id"] == STARFINDER and cited["license"] == "ORC"


def test_a_degree_missing_from_the_module_is_dropped():
    s = starfinder(Setup([roll("1d20+7", "Acrobaties")],
                         out(degree="advantage", success=True, roll_ids=["r0"], rule_refs=["rules:module/resolution"])))
    res, _ = s.go("Je saute")
    assert res.degree is None and res.success is True and "degree:advantage" in res.dropped


def test_5e_keeps_advantage_natural_20_and_two_outcomes():
    s = Setup([roll("1d20+5 adv", "attaque")], out(roll_ids=["r0"], rule_refs=["rules:module/resolution"],
                                                   degree="critical_success"))
    res, _ = s.go()
    prompt = system_prompt(s)
    assert "dnd5e-srd-5.2.1" in prompt and "advantage (Avantage) : suffixe ' adv'" in prompt
    assert "20 → critical_hit" in prompt and "multipliés par 2" in prompt and "Moyen 15" in prompt
    assert "Degrés de réussite" not in prompt and "Action bonus ×1" in prompt
    assert [r.mode for r in res.rolls] == ["adv"] and res.success is True
    assert res.degree is None and "degree:critical_success" in res.dropped


def test_module_is_read_once_per_turn_and_an_unreachable_rules_service_fails_the_turn():
    world = World()
    ctx = world.ctx()
    first = run(rules_system.load(world.registry, ctx))
    assert run(rules_system.load(world.registry, ctx)) is first
    assert set(first) == {"resolution", "action_economy"} and ctx.rules_read >= {"rules:module/resolution"}
    text_only = world.ctx()
    text_only.edition_id = "text-only"
    assert run(rules_system.load(world.registry, text_only)) == {"resolution": None, "action_economy": None}
    assert "aucune règle de résolution" in rules_system.brief(text_only.rules_system)


def test_roll_modes_follow_the_module():
    sf, five = MODULES[STARFINDER], MODULES["dnd5e-srd-5.2.1"]
    rules_system.check_mode(sf, "1d20+3")
    rules_system.check_mode(five, "1d20+3 dis")
    for module, expression in ((sf, "1d20+3 adv"), (sf, "1d20 dis"), (None, "1d20 adv")):
        try:
            rules_system.check_mode(module, expression)
        except Exception as exc:  # noqa: BLE001
            assert getattr(exc, "reason", None) == "roll_mode_not_in_rules"
        else:
            raise AssertionError(expression)


def test_reactive_fake_turn_resolves_a_starfinder_search_with_its_module_without_advantage():
    turns = harness.run_fake({"edition_id": STARFINDER, "characters": [{"name": "Nadia"}],
                              "turns": [{"actor": 0, "text": "Je fouille la console de la navette."}]})
    events = turns[0]["events"]
    rolls = [e["data"] for e in events if e["event"] == "roll"]
    assert [(r["reason"], r["mode"]) for r in rolls] == [("Fouille", "normal")]
    cited = [e["data"] for e in events if e["event"] == "rule.cited"]
    assert [(c["ref"], c["edition_id"], c["license"]) for c in cited] == [("rules:module/resolution", STARFINDER, "ORC")]


def test_reactive_fake_resolves_the_same_search_in_5e_with_two_outcomes():
    turns = harness.run_fake({"characters": [{"name": "Elarion"}],
                              "turns": [{"actor": 0, "text": "Je fouille la console de la navette."}]})
    events = turns[0]["events"]
    assert [e["data"]["mode"] for e in events if e["event"] == "roll"] == ["normal"]
    assert [e["data"]["edition_id"] for e in events if e["event"] == "rule.cited"] == ["dnd5e-srd-5.2.1"]


def test_reactive_fake_degree_follows_the_module_kernel():
    from rpg_gm_agents.llm.reactive import search_outcome
    from rpg_gm_agents.llm.types import LLMRequest, Message

    def outcome(edition, total, natural):
        module = json.dumps(MODULES[edition]["resolution"])
        rolled = json.dumps({"roll_id": "r0", "total": total, "natural": natural})
        msgs = [Message("tool", module, tool_call_id="a", name="get_rules_module"),
                Message("tool", rolled, tool_call_id="b", name="roll_dice")]
        return search_outcome(LLMRequest("fake", msgs, role="arbiter"))

    assert [outcome(STARFINDER, *r)["degree"] for r in ((25, 10), (16, 5), (14, 9), (5, 2), (24, 20), (16, 1))] == [
        "critical_success", "success", "failure", "critical_failure", "critical_success", "failure"]
    five = outcome("dnd5e-srd-5.2.1", 25, 20)
    assert five["degree"] is None and five["success"] is True and five["rule_refs"] == ["rules:module/resolution"]
