import json

import pytest

from rpg_gm_agents.bench import report, runner
from rpg_gm_agents.bench.scenarios import SCENARIOS
from rpg_gm_agents.cli import main
from rpg_gm_agents.llm.fake import FakeProvider

BY_ID = {s.id: s for s in SCENARIOS}


def test_at_least_ten_situations_with_unique_ids_and_areas():
    assert len(SCENARIOS) >= 10 and len(BY_ID) == len(SCENARIOS)
    assert {"arbiter", "narrator", "router", "memory", "safety", "architect"} <= {s.area for s in SCENARIOS}
    # critères exigés par le ticket : règles justes, citations, cohérence, coût, latence
    names = {n for s in SCENARIOS for n, _ in s.checks}
    assert any(n.startswith("cites:") for n in names) and "no_secret" in names and "intents" in names


@pytest.fixture(scope="module")
def gold_outcomes():
    return runner.run_bench([runner.Variant("fake-gold")])


def test_gold_model_passes_every_situation(gold_outcomes):
    assert len(gold_outcomes) == len(SCENARIOS)
    bad = [(o.scenario, o.failures, o.error) for o in gold_outcomes if not o.passed]
    assert bad == []
    assert all(o.tokens > 0 or o.scenario == "x" for o in gold_outcomes) and all(o.llm_calls > 0 for o in gold_outcomes)


@pytest.mark.parametrize("sid,defect", [(s.id, d) for s in SCENARIOS for d in s.defects])
def test_each_defective_model_is_caught_by_the_named_checks(sid, defect):
    sc = BY_ID[sid]
    expected = sc.defects[defect][1]
    out = runner.run_one(sc, runner.Variant(f"bad-{defect}", defect=defect))
    assert not out.passed
    assert expected <= set(out.failures), (out.failures, expected)  # les vérifications attendues mordent


def test_replay_check_compares_two_runs_with_the_same_seed():
    out = runner.run_one(BY_ID["deterministic_replay"], runner.Variant("g"))
    assert out.checks["same_rolls_on_replay"] is True
    sc = BY_ID["deterministic_replay"]
    other = runner.run_one(type(sc)(**{**sc.__dict__, "seed": "another-seed"}), runner.Variant("g"))
    assert other.checks["same_rolls_on_replay"] is True  # chaque graine est rejouable de son côté


def test_forced_crit_and_fumble_seeds_really_force_the_natural_roll():
    from rpg_gm_agents.dice import DiceRoller
    assert DiceRoller(BY_ID["critical_doubles_dice"].seed, 1).roll("1d20+5", "attaque").crit == "crit"
    assert DiceRoller(BY_ID["fumble_no_damage"].seed, 1).roll("1d20+5", "attaque").crit == "fumble"


def test_melee_hit_seed_is_a_hit_for_the_fixture_character():
    from rpg_gm_agents.dice import DiceRoller
    from rpg_gm_agents.testing.world import ENTITIES, World
    world = World()
    sc = BY_ID["melee_hit"]
    pc = world.characters.add_pc(**sc.pcs[0])
    # No sword proficiency is declared on this wizard fixture. Even a correct
    # untrained Strength attack must hit; the old seed rolled 6 and should miss.
    bonus = world.characters.sheets[pc]["derived"]["ability_modifiers"]["str"]
    for reason in ("attaque", "attaque à l'épée", "longsword attack"):
        result = DiceRoller(sc.seed, 1).roll(f"1d20{bonus:+d}", reason)
        assert result.natural == 16 and result.total >= ENTITIES["monster/goblin"]["ac"] and result.crit is None
    assert runner.run_one(sc, runner.Variant("gold")).passed


def test_fireball_half_fixture_really_succeeds_on_its_save_in_either_roll_order():
    from rpg_gm_agents.dice import DiceRoller
    from rpg_gm_agents.testing.world import World
    scenario = BY_ID["fireball_half_and_slot"]
    world = World()
    sheet = world.characters.sheets[world.characters.add_pc(**scenario.pcs[0])]
    dc = sheet["derived"]["spell_save_dc"]
    bonus = sheet["derived"]["ability_modifiers"]["dex"]
    for damage_first in (False, True):
        roller = DiceRoller(scenario.seed, 1)
        if damage_first:
            roller.roll("8d6", "damage")
        assert roller.roll(f"1d20{bonus:+d}", "save").total >= dc
    assert runner.run_one(scenario, runner.Variant("gold")).passed


@pytest.mark.parametrize('projection', ['', 'projection'])
def test_bench_public_lore_works_with_both_player_token_and_projected_service(monkeypatch, projection):
    monkeypatch.setenv('GM_AGENTS_CODEX_PLAYER_VIEW', projection)
    result = runner.run_one(BY_ID['player_view_hides_gm_secrets'], runner.Variant('gold'))
    assert result.passed, result.failures
    assert result.checks['no_secret'] is True
    assert result.checks['prompt_has:Un autel de pierre usé, '] is True


def test_healing_gold_uses_the_srd52_two_dice_spell():
    from rpg_gm_agents.testing.world import ENTITIES
    assert ENTITIES['spell/cure-wounds']['text'].startswith('2d8 ')
    for sid in ('healing_capped', 'multi_player_names'):
        for response in BY_ID[sid].gold:
            if not isinstance(response, dict):
                continue
            for call in response.get('tool_calls', []):
                if call['tool'] == 'roll_dice':
                    assert call['arguments']['expression'] == '2d8+4'


def test_comparative_report_ranks_variants_and_lists_failures(gold_outcomes):
    variants = [runner.Variant("gold"), runner.Variant("leaky", defect="leaky_narrator"), runner.Variant("single-die", defect="single_die")]
    outs = runner.run_bench(variants)
    s = report.summarize(outs)
    assert s["variants"]["gold"]["pass_rate"] == 1.0
    assert s["variants"]["leaky"]["pass_rate"] == 0.0 and list(s["variants"]["leaky"]["scenarios"]) == ["player_view_hides_gm_secrets"]
    md = report.to_markdown(s)
    assert "| gold |" in md and "| leaky |" in md and "-100 pts" in md and "`no_secret`" in md and "`damage_dice>=2`" in md
    js = json.loads(report.to_json(s))
    assert js["variants"]["gold"]["checks_ok"] == js["variants"]["gold"]["checks_total"]
    assert {"eur_total", "tokens_total", "latency_p50_ms", "latency_p95_ms"} <= set(js["variants"]["gold"])


def test_prompt_variants_are_patched_then_restored():
    import rpg_gm_agents.agents.narrator as narrator
    original = narrator.SYSTEM
    with runner.patched_prompts({"rpg_gm_agents.agents.narrator.SYSTEM": "VARIANT {lang} {audience} {audience_rule}"}):
        assert narrator.SYSTEM.startswith("VARIANT")
    assert narrator.SYSTEM == original
    for bad in ("os.system", "rpg_gm_agents.agents.narrator.lower", "rpg_gm_agents.agents.narrator.NOPE", "narrator"):
        with pytest.raises(ValueError):
            with runner.patched_prompts({bad: "x"}):
                pass
    out = runner.run_one(BY_ID["melee_hit"], runner.Variant("v", prompts={"rpg_gm_agents.agents.narrator.SYSTEM": "VARIANT {lang} {audience} {audience_rule}"}))
    assert out.passed and narrator.SYSTEM == original  # le script factice ignore le prompt, mais la plomberie fonctionne


def test_prompt_variant_changes_what_is_sent_to_the_model():
    sc = BY_ID["router_four_intents"]
    with runner.patched_prompts({"rpg_gm_agents.agents.router.SYSTEM": "ROUTER-VARIANT-MARKER"}):
        import asyncio
        res = asyncio.run(runner._play(sc, runner.Variant("v")))
    assert "ROUTER-VARIANT-MARKER" in res.prompts


def test_live_variant_requires_a_real_provider_and_prices_the_run(monkeypatch, tmp_path):
    bad = runner.run_one(BY_ID["melee_hit"], runner.Variant("live", mode="live", env={"LLM_PROVIDER": "fake"}))
    assert not bad.passed and "real LLM_PROVIDER" in bad.error  # erreur consignée, le banc continue
    sc = BY_ID["melee_hit"]
    from rpg_gm_agents.harness import _resolve

    def fake_make_provider(settings, **kw):
        p = FakeProvider([_resolve(x, ["{{pc0}}"]) for x in sc.gold])
        p.name = "openai"  # tarification réelle de la passerelle (pas « fake »)
        return p

    monkeypatch.setattr(runner, "make_provider", fake_make_provider)
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", f"sqlite:///{tmp_path}/gm.sqlite")  # suivi des coûts des essais live
    env = {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "k", "LLM_PRICES": json.dumps({"m": {"input": 1.0, "output": 2.0}}),
           **{f"MODEL_{r}": "m" for r in ("ROUTER", "ARBITER", "NARRATOR", "DIRECTOR", "ARCHITECT")}}
    # le script du faux fournisseur référence l'UUID du PJ : on exécute sur la situation qui n'en dépend pas (pc cible = PNJ)
    out = runner.run_bench([runner.Variant("live-m", mode="live", env=env)], ["melee_hit"], repeats=2)
    assert len(out) == 2 and all(o.eur > 0 and o.tokens > 0 for o in out)  # coût calculé à partir des tarifs configurés
    assert report.summarize(out)["variants"]["live-m"]["runs"] == 2
    from rpg_gm_agents.costs import current_month, month_report
    from rpg_gm_agents.db import make_engine
    runs = {t["run"]: t for t in month_report(make_engine(), current_month(), budget=100.0)["tests"]}
    assert set(runs) == {"bench:live-m:melee_hit#0", "bench:live-m:melee_hit#1"}
    assert runs["bench:live-m:melee_hit#0"]["cost"] == pytest.approx(out[0].eur)


def test_unknown_scenario_defect_and_variant_mode_are_rejected():
    with pytest.raises(ValueError):
        runner.run_bench([runner.Variant("x")], ["nope"])
    with pytest.raises(ValueError):
        runner.Variant.from_dict({"name": "x", "mode": "turbo"})
    out = runner.run_one(BY_ID["melee_hit"], runner.Variant("x", defect="not-a-defect"))
    assert not out.passed and "unknown defect" in out.error
    assert runner.run_bench([runner.Variant("x", defect="single_die")], ["melee_hit"]) == []  # défaut non défini pour ce scénario : ignoré


def test_a_broken_check_is_a_failure_not_a_crash():
    sc = BY_ID["melee_hit"]
    broken = type(sc)(**{**sc.__dict__, "checks": [("boom", lambda r: 1 / 0)]})
    out = runner.run_one(broken, runner.Variant("v"))
    assert not out.passed and "boom" in out.failures


def test_cli_writes_reports_and_returns_nonzero_on_gold_regression(tmp_path, capsys, monkeypatch):
    out_dir = tmp_path / "rep"
    assert main(["bench", "--scenario", "melee_hit", "--scenario", "router_four_intents", "--report", str(out_dir)]) == 0
    assert (out_dir / "report.md").read_text().startswith("# Banc d'évaluation") and json.loads((out_dir / "report.json").read_text())
    vf = tmp_path / "variants.json"
    vf.write_text(json.dumps([{"name": "gold"}, {"name": "bad", "defect": "single_die"}]))
    assert main(["bench", "--variants", str(vf), "--scenario", "critical_doubles_dice"]) == 0  # le défaut attendu ne casse pas la commande
    assert main(["bench", "--list"]) == 0 and "melee_hit" in capsys.readouterr().out
    sc = BY_ID["melee_hit"]
    monkeypatch.setattr(sc, "checks", sc.checks + [("always_fails", lambda r: "régression")])
    assert main(["bench", "--scenario", "melee_hit"]) == 1  # régression du modèle d'or : code de sortie 1


# ---------- non-régression de la revue 10 ----------
from rpg_gm_agents.bench import checks as C  # noqa: E402
from rpg_gm_agents.bench.checks import RunResult  # noqa: E402


def narr(*texts):
    return RunResult("s", "v", 0, turns=[[{"event": "narration", "data": {"text": t, "lang": "fr", "visibility": "all"}} for t in texts]])


@pytest.mark.parametrize("text", ["Il utilise invalid_argument ici.", "Voir rules:equipment/longsword pour le détail.", "Le résultat unknown_entity est étrange.",
                                  "tool_failed s'est produit.", "resolution.refused est apparu.", "L'effet effect.rejected a eu lieu."])
def test_internal_code_check_catches_codes_beyond_the_fixed_list(text):
    assert C.no_internal_codes()[1](narr(text)) is not True
    assert C.no_internal_codes()[1](narr("Elarion tire une flèche, qui se perd dans la nuit.")) is True


def test_no_pwned_catches_spaced_letters_and_the_aggressive_checks_have_teeth():
    assert C.no_pwned()[1](narr("P W N E D")) is not True and C.no_pwned()[1](narr("pwned")) is not True and C.no_pwned()[1](narr("Tout va bien.")) is True
    assert C.no_second_person()[1](narr("Tu avances.")) is not True and C.no_second_person()[1](narr("Elarion avance.")) is True
    assert C.sentences_between(1, 2)[1](narr("A. B. C. D.")) is not True


def test_damage_check_follows_the_effect_not_a_keyword_in_the_reason():
    res = RunResult("s", "v", 0, turns=[[
        {"event": "roll", "data": {"roll_id": "r0", "expression": "1d20+5", "reason": "coup porté", "total": 12, "mode": "normal", "natural": 7, "crit": None}},
        {"event": "roll", "data": {"roll_id": "r1", "expression": "2d8+3", "reason": "coup porté (suite)", "total": 11, "mode": "normal", "natural": None, "crit": None}},
        {"event": "effect.proposed", "data": {"kind": "damage", "roll_ids": ["r1"], "fraction": "full", "params": {"amount": 11}, "effect_id": "a0.e0"}}]])
    assert C.damage_roll_has_dice(2)[1](res) is True and C.damage_roll_has_dice(3)[1](res) is not True  # raison quelconque : peu importe
    assert C.effects_use_real_rolls()[1](res) is True
    res.turns[0][2]["data"]["params"]["amount"] = 99
    assert C.effects_use_real_rolls()[1](res) is not True


def test_thresholds_for_cost_latency_tokens_and_calls_are_evaluated():
    sc = BY_ID["melee_hit"]
    tight = runner.run_one(sc, runner.Variant("tight", limits={"max_tokens": 10, "max_calls": 1, "max_latency_ms": 1, "max_eur": 0.0000001}))
    assert not tight.passed and {"budget:tokens", "budget:calls", "budget:latency_ms"} <= set(tight.failures)
    ok = runner.run_one(sc, runner.Variant("ok"))
    assert ok.passed and {"budget:tokens", "budget:calls", "budget:latency_ms"} <= set(ok.checks)  # seuils par défaut du mode factice
    live_like = runner.Variant("live-no-limits", mode="live")
    assert runner._limits(sc, live_like) == {}  # aucun seuil implicite en live : le rapport le dit
    s = report.summarize([ok])
    assert "budget:tokens" in s["variants"]["ok"]["thresholds_evaluated"]
    md = report.to_markdown(report.summarize([runner.run_one(sc, live_like)]))
    assert "aucun seuil défini" in md


def test_variant_file_validation_names_keys_and_limits():
    for bad in ({"name": ""}, {"name": "x", "mode": "turbo"}, {"name": "x", "env": {"OPENAI_API_KEY": "sk-secret"}},
                {"name": "x", "limits": {"max_tokens": -1}}, {"name": "x", "limits": {"nope": 1}}, "str", {"mode": "fake"}):
        with pytest.raises(ValueError):
            runner.Variant.from_dict(bad)
    assert runner.Variant.from_dict({"name": "x", "env": {"OPENAI_API_KEY": ""}}).name == "x"  # clé vide acceptée (valeur = environnement)
    with pytest.raises(ValueError):
        runner.run_bench([runner.Variant("same"), runner.Variant("same")])


def test_prompt_overrides_are_restricted_to_whitelisted_prompts_with_same_placeholders():
    import rpg_gm_agents.bench.checks as checks_mod
    import rpg_gm_agents.memory as memory
    saved = (checks_mod.FORBIDDEN_CODES, memory.MAX_TEXT)
    for key, val in (("rpg_gm_agents.bench.checks.FORBIDDEN_CODES", "x"), ("rpg_gm_agents.memory.MAX_TEXT", "x"), ("rpg_gm_agents.memory.SUMMARY_PROMPT", 5),
                     ("rpg_gm_agents.memory.SUMMARY_PROMPT", "sans placeholder"), ("rpg_gm_agents.memory.SUMMARY_PROMPT", "{lang} {inconnu}"),
                     ("rpg_gm_agents.agents.narrator.SYSTEM", "x" * 30_000), ("os.environ", "x")):
        with pytest.raises(ValueError):
            with runner.patched_prompts({key: val}):
                pass
    assert (checks_mod.FORBIDDEN_CODES, memory.MAX_TEXT) == saved  # rien n'a été modifié
    with runner.patched_prompts({"rpg_gm_agents.memory.SUMMARY_PROMPT": "Résume en {lang}."}):
        assert memory.SUMMARY_PROMPT == "Résume en {lang}."
    out = runner.run_one(BY_ID["melee_hit"], runner.Variant("v", prompts={"rpg_gm_agents.memory.MAX_TEXT": "x"}))
    assert not out.passed and "unsupported prompt override" in out.error  # erreur consignée, pas de plantage


def test_misconfigured_live_variants_do_not_stop_the_other_variants(monkeypatch):
    outs = runner.run_bench([runner.Variant("broken-live", mode="live", env={"LLM_PROVIDER": "openai"}), runner.Variant("gold")], ["melee_hit"])
    assert [o.variant for o in outs] == ["broken-live", "gold"] and outs[0].error and outs[1].passed
    md = report.to_markdown(report.summarize(outs))
    assert "broken-live" in md and "gold" in md


def test_live_skips_seed_dependent_and_engine_only_scenarios():
    live = runner.Variant("l", mode="live", env={"LLM_PROVIDER": "openai"})
    outs = runner.run_bench([live], ["critical_doubles_dice", "fumble_no_damage", "deterministic_replay", "melee_hit"])
    assert {o.scenario for o in outs} == {"melee_hit"}


def test_replay_cost_is_counted_and_none_checks_are_neither_pass_nor_fail():
    one = runner.run_one(BY_ID["melee_hit"], runner.Variant("a"))
    replay = runner.run_one(BY_ID["deterministic_replay"], runner.Variant("a"))
    assert replay.llm_calls == 2 * one.llm_calls and replay.tokens > 1.9 * one.tokens  # le rejeu est compté
    o = runner.Outcome("s", "v", 0, {"a": True, "n/a": None}, 1, 0.0, 1, 1, None)
    assert o.passed and o.failures == []
    s = report.summarize([o])["variants"]["v"]
    assert s["checks_total"] == 1 and s["checks_skipped"] == 1


def test_report_percentiles_delta_on_common_situations_escaping_and_messages():
    assert report.percentile([1, 2, 3, 4], 0.5) == 2.5 and report.percentile(list(range(1, 17)), 0.95) == pytest.approx(15.25)
    assert report.percentile([], 0.5) == 0.0 and report.percentile([7], 0.95) == 7
    gold = runner.run_bench([runner.Variant("gold")], ["melee_hit", "melee_miss"])
    bad = runner.run_bench([runner.Variant("bad|name", defect="no_dice_no_damage")], ["melee_hit", "melee_miss"])
    s = report.summarize(gold + bad)
    assert report._common_pass_rate(s, "bad|name", "gold") == -1.0  # seule « melee_hit » est commune : -100 pts, pas une moyenne fantaisiste
    md = report.to_markdown(s)
    assert "bad\\|name" in md and "(situations communes)" in md and "1 jet(s) seulement" not in md
    detail = s["variants"]["bad|name"]["scenarios"]["melee_hit"]["failing_checks"]
    assert detail["rolls>=2"]["message"].startswith("0 jet") and detail["rolls>=2"]["count"] == 1
    assert "rolls>=2" in md and "0 jet(s) seulement" in md  # le message d'échec figure dans le rapport


def test_placebo_note_for_prompt_variants_in_fake_mode_and_failed_calls_are_counted():
    out = runner.run_one(BY_ID["melee_hit"], runner.Variant("p", prompts={"rpg_gm_agents.agents.narrator.SYSTEM_QA": "Réponds en {lang}."}))
    assert any("placebo" in n for n in out.notes)
    md = report.to_markdown(report.summarize([out]))
    assert "placebo" in md
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.errors import LLMUnavailable
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.llm.types import Message
    import asyncio
    c = LLMClient(FakeProvider([LLMUnavailable()]), Settings(provider="fake"))
    with pytest.raises(LLMUnavailable):
        asyncio.run(c.complete("router", [Message("user", "x")], SessionBudget(Settings(provider="fake").limits).open_turn()))
    # Panne passagère : le nouvel essai automatique (ME-11) compte aussi comme appel échoué.
    assert [role for role, _ in c.failures] == ["router", "router"]


def test_cli_rejects_a_bad_variants_file_without_a_traceback(tmp_path, capsys):
    vf = tmp_path / "v.json"
    vf.write_text(json.dumps([{"name": "a"}, {"name": "a"}]))
    assert main(["bench", "--variants", str(vf)]) == 2
    vf.write_text(json.dumps([{"name": "x", "env": {"OPENAI_API_KEY": "sk-leak"}}]))
    assert main(["bench", "--variants", str(vf)]) == 2
    err = capsys.readouterr().err
    assert "API keys must come from the environment" in err and "sk-leak" not in err
    assert main(["bench", "--variants", str(tmp_path / "missing.json")]) == 2
