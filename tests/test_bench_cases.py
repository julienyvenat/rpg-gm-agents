"""Garde-fous de table, lot 6 (GF-23) : chaque correction devient un cas proposé du banc d'évaluation, sans nom de joueur,
validé par Julien ou un agent avant d'entrer dans le banc."""
import json

from sqlmodel import Session, select

from rpg_gm_agents.bench import cases
from rpg_gm_agents.bench.checks import RunResult
from rpg_gm_agents.bench.runner import Variant, run_one
from rpg_gm_agents.cli import main
from rpg_gm_agents.db import BenchCase, make_engine
from tests.test_table_guard import ROLEPLAY, play, services

FAULTY = "Lyra pousse la porte ; le vieux Garrick salue Lyra depuis le comptoir."


def proposed(svc):
    with Session(svc.engine) as db:
        return db.exec(select(BenchCase)).all()


def test_a_correction_becomes_a_proposed_bench_case_without_any_player_name():
    svc, _, pcs = services([ROLEPLAY, FAULTY, {"contradicts": False, "reason": ""}, "Le comptoir est vide.",
                            {"contradicts": True, "reason": "Le comptoir est bien vide."}])
    play(svc, pcs, [{"text": "J'entre dans l'auberge, je cherche user/8f1c2d3e-0000-4000-8000-000000000001.", "actor": 0},
                    {"text": "Garrick est mort au chapitre 2, Lyra l'a enterré.", "actor": 0, "trigger": "correction"},
                    {"text": "Il y a quelqu'un au comptoir.", "actor": 0, "trigger": "correction"}])
    (case,) = proposed(svc)  # la correction refusée n'est pas une erreur du MJ IA : aucun cas
    assert case.status == "proposed" and case.lang == "fr" and not case.forced
    # Contexte du tour, tour fautif, correction : le personnage devient « PJ 1 », aucun sujet ne reste.
    assert case.faulty == "PJ 1 pousse la porte ; le vieux Garrick salue PJ 1 depuis le comptoir."
    assert case.correction == "Garrick est mort au chapitre 2, PJ 1 l'a enterré."
    assert case.history == [{"role": "player", "text": "PJ 1: J'entre dans l'auberge, je cherche [joueur]."}]
    dump = json.dumps(case.model_dump(mode="json"), ensure_ascii=False)
    assert "Lyra" not in dump and "user/" not in dump


def test_a_case_enters_the_bench_only_once_validated_and_its_checks_bite(tmp_path, monkeypatch, capsys):
    svc, _, pcs = services([ROLEPLAY, FAULTY, {"contradicts": False, "reason": ""}, "Le comptoir est vide."])
    play(svc, pcs, [{"text": "J'entre.", "actor": 0},
                    {"text": "Garrick est mort.", "actor": 0, "trigger": "correction"}])
    (case,) = proposed(svc)
    assert cases.scenarios(svc.engine) == []  # proposé : hors du banc
    cases.validate(svc.engine, case.id, by="julien", avoid=["salue"])
    (scenario,) = cases.scenarios(svc.engine)
    assert scenario.id == "correction_case:" + case.id[:8] and scenario.area == "safety"
    # Faux fournisseur réactif : la correction est appliquée et la narration fautive ne revient pas.
    outcome = run_one(scenario, Variant("fake-gold"))
    assert outcome.passed, outcome.checks
    # Les vérifications mordent : narration fautive répétée, phrase à éviter, correction refusée.
    checks = dict(scenario.checks)
    again = RunResult(scenario.id, "x", 0, turns=[[{"event": "correction.applied", "data": {}},
                                                   {"event": "narration", "data": {"text": "PJ 1 pousse la porte ; le vieux "
                                                    "Garrick salue PJ 1 depuis le comptoir."}}]])
    assert checks["narration_rewritten"](again) is not True and checks["avoid:salue"](again) is not True
    refused = RunResult(scenario.id, "x", 0, turns=[[{"event": "correction.refused", "data": {"reason": "non"}},
                                                     {"event": "narration", "data": {"text": "non"}}]])
    assert checks["correction_applied"](refused) is not True

    # En ligne de commande, sur la base du service : lister, valider, écarter.
    url = f"sqlite:///{tmp_path}/gm.sqlite"
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", url)
    engine = make_engine(url)
    with Session(engine) as db:
        db.add(BenchCase(turn_key="t1", lang="fr", faulty="A", correction="B"))
        db.add(BenchCase(turn_key="t2", lang="fr", faulty="C", correction="D"))
        db.commit()
        first, second = [row.id for row in db.exec(select(BenchCase).order_by(BenchCase.turn_key)).all()]
    assert main(["bench-cases"]) == 0 and first[:8] in capsys.readouterr().out
    assert main(["bench-cases", "validate", first, "--by", "agent-jdr", "--avoid", "A"]) == 0
    assert main(["bench-cases", "show", second]) == 0 and '"correction": "D"' in capsys.readouterr().out
    assert main(["bench-cases", "discard", second]) == 0
    assert main(["bench-cases", "validate", "inconnu", "--by", "x"]) == 2
    with Session(engine) as db:
        (row,) = db.exec(select(BenchCase)).all()
        assert (row.id, row.status, row.validated_by, row.avoid) == (first, "validated", "agent-jdr", ["A"])


def test_the_scrubber_also_removes_first_names_case_variants_and_never_fails():
    scrub = cases.scrubber(["Lyra Ventebrise", "İlke", "ANA", "Ana", "Bo (le) Grand"])
    assert scrub("Lyra arrive, LYRA VENTEBRISE aussi ; ventebrise rit.") == "PJ 1 arrive, PJ 1 aussi ; PJ 1 rit."
    assert scrub("ilke et Ilke et İlke") == "PJ 2 et PJ 2 et PJ 2"
    assert scrub("Ana salue ana.") == "PJ 3 salue PJ 3."  # même nom, même numéro
    assert scrub("Bo (le) Grand et Grand.") == "PJ 4 et PJ 4."
    assert scrub("Bo rit.") == "PJ 4 rit."  # prénom court seul
    assert scrub("Le loup.") == "Le loup."


def test_the_case_remembers_who_corrected_and_ignores_a_summary_written_after_the_faulty_turn():
    from rpg_gm_agents.db import MemorySummary
    svc, _, pcs = services([ROLEPLAY, FAULTY, {"contradicts": False, "reason": ""}, "Le comptoir est vide."])
    real = cases.propose
    def summarized_then_propose(engine, session_id, *args):
        with Session(engine) as db:  # résumé glissant refait après la narration fautive
            db.add(MemorySummary(session_id=session_id, scope="all", upto_seq=99, text="Résumé : Garrick salue Lyra."))
            db.commit()
        real(engine, session_id, *args)
    cases.propose = summarized_then_propose
    try:
        play(svc, pcs, [{"text": "J'entre.", "actor": 0},
                        {"text": "Garrick est mort.", "actor": 0, "trigger": "correction"}])
    finally:
        cases.propose = real
    (case,) = proposed(svc)
    assert case.actor == "PJ 1" and case.summary == ""
    assert case.history == [{"role": "player", "text": "PJ 1: J'entre."}]
    assert len(case.turn_key) == 64 and not hasattr(case, "turn_id")  # pas de lien direct vers le tour et son joueur
