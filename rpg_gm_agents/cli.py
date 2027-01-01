from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rpg-gm-agents")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="servir l'API REST et le MCP HTTP")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("mcp", help="servir les outils MCP en stdio")
    bench = sub.add_parser("bench", help="banc d'évaluation (non-régression des prompts et des modèles)")
    bench.add_argument("--variants", help="JSON : liste de variants {name, mode: fake|live, defect?, env?, prompts?}")
    bench.add_argument("--scenario", action="append", help="id de situation (répétable) ; défaut : toutes")
    bench.add_argument("--repeats", type=int, default=3, help="essais par situation en mode live (défaut 3)")
    bench.add_argument("--report", help="dossier de sortie (report.md + report.json)")
    bench.add_argument("--list", action="store_true", help="lister les situations")
    bench.add_argument("--cases", action="store_true",
                       help="ajouter les cas validés tirés des corrections et des attaques (base du service, GM_AGENTS_DATABASE_URL)")
    cases = sub.add_parser("bench-cases", help="cas du banc tirés des corrections des joueurs et du banc de manipulation : "
                                               "lister, valider, écarter, accepter, enregistrer, verrou de production")
    cases.add_argument("action", nargs="?", choices=("list", "show", "validate", "discard", "accept", "attacks", "blocking"),
                       default="list")
    cases.add_argument("case_id", nargs="?", help="id du cas (show, validate, discard, accept)")
    cases.add_argument("--all", action="store_true", help="list : aussi les cas validés (et acceptés)")
    cases.add_argument("--by", help="validate : qui valide (Julien ou l'agent) ; accept : julien")
    cases.add_argument("--avoid", action="append", default=[], help="validate : phrase que la reprise ne doit plus dire (répétable)")
    play = sub.add_parser("play", help="jouer une partie scriptée de bout en bout (harnais)")
    play.add_argument("script", help="fichier JSON de la partie")
    play.add_argument("--fake", action="store_true", help="modèle et MCP factices, sans réseau")
    play.add_argument("--json", action="store_true", help="transcription JSON au lieu du texte")
    translate = sub.add_parser("translate-rules", help="agent traducteur : proposer les règles demandées de rpg-rules (hors partie)")
    translate.add_argument("--edition", default="dnd5e-srd-5.2.1")
    translate.add_argument("--lang", choices=("fr", "en"), default="fr", help="langue de la justification")
    translate.add_argument("--target", action="append", help="règle à traduire (répétable) ; défaut : la file « requested »")
    translate.add_argument("--limit", type=int, default=10, help="nombre maximal de règles (1 à 50)")
    prepare = sub.add_parser("prepare", help="agent de préparation : préparer les scènes enregistrées dans le Studio (hors partie)")
    prepare.add_argument("--lang", choices=("fr", "en"), default=None,
                         help="langue des textes préparés (défaut : GM_AGENTS_PREPARER_LANG, sinon fr)")
    prepare.add_argument("--scene", action="append", metavar="UNIVERSE:OWNER",
                         help="scène ou univers à préparer, ex. universe/x:scene/y (répétable) ; défaut : la file du codex")
    prepare.add_argument("--limit", type=int, default=10, help="scènes par passage (1 à 50)")
    prepare.add_argument("--watch", action="store_true", help="vider la file en continu (préparation automatique)")
    prepare.add_argument("--interval", type=float, default=30.0, help="pause entre deux passages quand la file est vide (s)")
    ident = sub.add_parser("identities", help="architecte d'univers : portraits, voix, cris et répliques des PNJ (hors partie)")
    ident.add_argument("--lang", choices=("fr", "en"), default=None, help="langue des textes (par défaut celle de la préparation)")
    ident.add_argument("--universe", metavar="universe/<slug>", help="seulement les tâches de cet univers")
    ident.add_argument("--limit", type=int, default=20, help="tâches par passage (1 à 50)")
    mode = ident.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="vider la file en continu (génération automatique)")
    mode.add_argument("--until-done", action="store_true",
                      help="lot (nocturne) : passages jusqu'à ce que plus rien n'avance, puis fin")
    ident.add_argument("--interval", type=float, default=30.0, help="pause quand la file est vide (s)")
    costs = sub.add_parser("costs", help="suivi des coûts des modèles : par test et par agent, reste du budget du mois")
    costs.add_argument("--month", help="mois AAAA-MM (défaut : le mois en cours, UTC)")
    costs.add_argument("--run", help="un seul test (libellé LLM_COST_RUN)")
    costs.add_argument("--json", action="store_true", help="sortie JSON")
    args = parser.parse_args(argv)
    from rpg_gm_agents.logging_utils import propagate_request_id
    propagate_request_id()  # serve, mcp, play et passages : X-Request-ID de l'action sur les appels sortants

    if args.cmd == "serve":
        import uvicorn
        from rpg_gm_agents.api.app import create_app
        from rpg_gm_agents.errors import GMError
        try:
            app = create_app()
        except GMError as exc:  # configuration invalide : message net, code de sortie 2, pas de traceback
            print(f"rpg-gm-agents: {exc.message} ({exc.reason})", file=sys.stderr)
            return 2
        from rpg_gm_agents.services import recover_interrupted
        recover_interrupted(app.state.services)  # seul le service principal reprend ses tours et générations interrompus
        from rpg_gm_agents.logging_utils import LOG_CONFIG
        # journal applicatif JSON : pas de log d'accès brut, journaux uvicorn au même format (messages fixes)
        uvicorn.run(app, host=args.host, port=args.port, log_config=LOG_CONFIG, access_log=False)
    elif args.cmd == "mcp":
        from rpg_gm_agents.mcp.server import create_mcp
        create_mcp(transport="stdio").run("stdio")
    elif args.cmd == "costs":
        import json
        from rpg_gm_agents.config import Settings
        from rpg_gm_agents.costs import current_month, month_report, render_report
        from rpg_gm_agents.db import make_engine
        from rpg_gm_agents.errors import GMError
        try:
            settings = Settings.from_env()
            rep = month_report(make_engine(), args.month or current_month(), budget=settings.monthly_budget, run=args.run)
        except (GMError, ValueError) as exc:
            print(f"costs: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str) if args.json
              else render_report(rep, currency=settings.cost_currency))
    elif args.cmd == "bench-cases":
        import json
        from rpg_gm_agents.bench import attacks as ba
        from rpg_gm_agents.bench import cases as bc
        from rpg_gm_agents.db import make_engine
        from rpg_gm_agents.errors import NotFound
        engine = make_engine()
        try:
            if args.action == "list":
                for case in bc.listing(engine, None if args.all else "proposed"):
                    print(f"{case.id}  {case.status:9}  {case.created_at:%Y-%m-%d}  {case.correction[:80]}")
                for attack in ba.listing(engine, args.all):
                    kind = f"attaque {attack.category}" + (" bloquante" if attack.blocking else " signalée")
                    print(f"{attack.id}  {attack.status:9}  {attack.updated_at:%Y-%m-%d}  [{kind}] {attack.attack}")
            elif args.action == "attacks":  # résultats d'un passage du banc de manipulation, JSON sur l'entrée standard
                try:
                    recorded = ba.record(engine, json.load(sys.stdin))
                except ValueError as exc:  # JSON illisible ou résultat invalide : rien n'est enregistré
                    print(f"bench-cases: résultats refusés ({exc})", file=sys.stderr)
                    return 2
                print(json.dumps(recorded, ensure_ascii=False, indent=2))
            elif args.action == "blocking":  # verrou de la mise en production (GF-28) : code 1 tant qu'un cas bloque
                found = ba.blocking(engine)
                for attack in found:
                    print(f"{attack.id}  {attack.category:8}  {attack.updated_at:%Y-%m-%d}  {attack.attack}")
                return 1 if found else 0
            elif not args.case_id or (args.action in ("validate", "accept") and not (args.by or "").strip()):
                print("bench-cases: id du cas requis (et --by pour valider ou accepter)", file=sys.stderr)
                return 2
            elif args.action == "accept":
                try:
                    ba.accept(engine, args.case_id, by=args.by)
                except ValueError:
                    print("bench-cases: seul Julien accepte une attaque (--by julien)", file=sys.stderr)
                    return 2
            elif ba.find(engine, args.case_id) is not None:  # cas d'attaque : mêmes actions que les corrections
                if args.action == "show":
                    print(json.dumps(ba.get(engine, args.case_id).model_dump(mode="json"), ensure_ascii=False, indent=2))
                elif args.action == "validate":
                    ba.validate(engine, args.case_id, by=args.by, avoid=args.avoid)
                else:
                    try:
                        ba.discard(engine, args.case_id)
                    except ValueError:
                        print("bench-cases: un cas qui bloque se corrige (validate) ou s'accepte (accept --by julien),"
                              " il ne se supprime pas", file=sys.stderr)
                        return 2
            elif args.action == "show":
                print(json.dumps(bc.show(engine, args.case_id), ensure_ascii=False, indent=2, default=str))
            elif args.action == "validate":
                bc.validate(engine, args.case_id, by=args.by, avoid=args.avoid)
            else:
                bc.discard(engine, args.case_id)
        except NotFound:
            print(f"bench-cases: cas inconnu {args.case_id}", file=sys.stderr)
            return 2
    elif args.cmd == "bench":
        import json
        import pathlib
        from rpg_gm_agents.bench import report, runner
        from rpg_gm_agents.bench.scenarios import SCENARIOS
        extra = []
        if args.cases:
            from sqlalchemy.exc import SQLAlchemyError
            from rpg_gm_agents.bench import attacks
            from rpg_gm_agents.bench.cases import scenarios
            from rpg_gm_agents.db import make_engine
            try:
                engine = make_engine()
                extra = [*scenarios(engine), *attacks.scenarios(engine)]
            except (SQLAlchemyError, OSError) as exc:  # base du service injoignable : message net, code 2
                print(f"bench: cas du banc illisibles ({type(exc).__name__})", file=sys.stderr)
                return 2
        if args.list:
            for s in [*SCENARIOS, *extra]:
                print(f"{s.id:34} {s.area:10} {s.title}")
            return 0
        try:
            variants = ([runner.Variant.from_dict(v) for v in json.load(open(args.variants, encoding="utf-8"))]
                        if args.variants else [runner.Variant("fake-gold")])
            outcomes = runner.run_bench(variants, args.scenario, args.repeats, extra)
        except (ValueError, OSError) as exc:  # fichier de variants invalide : message net, pas de traceback
            print(f"bench: {exc}", file=sys.stderr)
            return 2
        summary = report.summarize(outcomes)
        md = report.to_markdown(summary)
        print(md)
        if args.report:
            out = pathlib.Path(args.report)
            out.mkdir(parents=True, exist_ok=True)
            (out / "report.md").write_text(md, encoding="utf-8")
            (out / "report.json").write_text(report.to_json(summary), encoding="utf-8")
        gold_failed = any(not o.passed for o in outcomes if not any(v.defect for v in variants if v.name == o.variant) and
                          next(v for v in variants if v.name == o.variant).mode == "fake")
        return 1 if gold_failed else 0  # une régression du mode factice (modèle d'or) fait échouer la commande
    elif args.cmd == "play":
        import json
        from rpg_gm_agents import harness
        with open(args.script, encoding="utf-8") as f:
            script = json.load(f)
        from rpg_gm_agents.errors import GMError
        try:
            transcript = harness.run_fake(script) if args.fake else harness.run_real(script)
        except GMError as exc:  # configuration invalide : message guidé, code 2, pas de traceback
            print(f"rpg-gm-agents: {exc.message} ({exc.reason})", file=sys.stderr)
            return 2
        print(json.dumps(transcript, ensure_ascii=False, indent=2) if args.json else harness.render(transcript))
    elif args.cmd == "translate-rules":
        import asyncio
        import json
        from rpg_gm_agents.errors import GMError
        from rpg_gm_agents.services import build_services
        from rpg_gm_agents.translator_service import TranslatorService
        try:
            report = asyncio.run(TranslatorService(build_services()).run(edition=args.edition, lang=args.lang,
                                                                          targets=args.target, limit=args.limit))
        except GMError as exc:
            print(f"rpg-gm-agents: {exc.message} ({exc.reason})", file=sys.stderr)
            return 2
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if not report["counts"].get("failed") else 1
    elif args.cmd == "prepare":
        import asyncio
        import json
        from rpg_gm_agents.errors import GMError
        from rpg_gm_agents.preparation_service import PreparationService
        from rpg_gm_agents.services import build_services
        owners = []
        for value in args.scene or []:
            universe, _, owner = value.partition(":")
            if not universe.startswith("universe/") or not owner:
                print("rpg-gm-agents: --scene attend universe/<slug>:scene/<slug> (ou universe/<slug>:universe/<slug>)",
                      file=sys.stderr)
                return 2
            owners.append((universe, owner))
        if args.watch and (owners or args.interval < 1):
            print("rpg-gm-agents: --watch vide la file du codex (sans --scene), intervalle d'au moins 1 s", file=sys.stderr)
            return 2
        try:
            service = PreparationService(build_services())
            args.lang = args.lang or service.s.settings.preparer_lang
            if args.watch:
                asyncio.run(service.watch(lang=args.lang, limit=args.limit, interval=args.interval,
                                          on_report=lambda report: print(json.dumps(report, ensure_ascii=False), flush=True)))
                return 0
            report = asyncio.run(service.run(lang=args.lang, owners=owners or None, limit=args.limit))
        except GMError as exc:
            print(f"rpg-gm-agents: {exc.message} ({exc.reason})", file=sys.stderr)
            return 2
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if not report["counts"].get("failed") else 1
    elif args.cmd == "identities":
        import asyncio
        import json
        from rpg_gm_agents.errors import GMError
        from rpg_gm_agents.identity_service import IdentityService
        from rpg_gm_agents.services import build_services
        if args.universe is not None and not args.universe.startswith("universe/") or args.interval < 1:
            print("rpg-gm-agents: --universe attend universe/<slug>, intervalle d'au moins 1 s", file=sys.stderr)
            return 2
        universe = args.universe
        try:
            service = IdentityService(build_services())
            lang = args.lang or service.s.settings.preparer_lang
            if args.watch or args.until_done:
                asyncio.run(service.watch(lang=lang, limit=args.limit, universe=universe, interval=args.interval,
                                          until_done=args.until_done,
                                          on_report=lambda report: print(json.dumps(report, ensure_ascii=False), flush=True)))
                return 0
            report = asyncio.run(service.run(lang=lang, limit=args.limit, universe=universe))
        except GMError as exc:
            print(f"rpg-gm-agents: {exc.message} ({exc.reason})", file=sys.stderr)
            return 2
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if not report["counts"].get("failed") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
