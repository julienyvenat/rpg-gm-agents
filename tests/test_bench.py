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


def test_live_variant_requires_a_real_provider_and_prices_the_run(monkeypatch):
    with pytest.raises(ValueError):
        runner.run_one(BY_ID["melee_hit"], runner.Variant("live", mode="live", env={"LLM_PROVIDER": "fake"}))
    sc = BY_ID["melee_hit"]
    from rpg_gm_agents.harness import _resolve

    def fake_make_provider(settings):
        p = FakeProvider([_resolve(x, ["{{pc0}}"]) for x in sc.gold])
        p.name = "openai"  # tarification réelle de la passerelle (pas « fake »)
        return p

    monkeypatch.setattr(runner, "make_provider", fake_make_provider)
    env = {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "k", "LLM_PRICES": json.dumps({"m": {"input": 1.0, "output": 2.0}}),
           **{f"MODEL_{r}": "m" for r in ("ROUTER", "ARBITER", "NARRATOR", "DIRECTOR", "ARCHITECT")}}
    # le script du faux fournisseur référence l'UUID du PJ : on exécute sur la situation qui n'en dépend pas (pc cible = PNJ)
    out = runner.run_bench([runner.Variant("live-m", mode="live", env=env)], ["melee_hit"], repeats=2)
    assert len(out) == 2 and all(o.eur > 0 and o.tokens > 0 for o in out)  # coût calculé à partir des tarifs configurés
    assert report.summarize(out)["variants"]["live-m"]["runs"] == 2


def test_unknown_scenario_defect_and_variant_mode_are_rejected():
    with pytest.raises(ValueError):
        runner.run_bench([runner.Variant("x")], ["nope"])
    with pytest.raises(ValueError):
        runner.Variant.from_dict({"name": "x", "mode": "turbo"})
    with pytest.raises(ValueError):
        runner.run_one(BY_ID["melee_hit"], runner.Variant("x", defect="not-a-defect"))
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
