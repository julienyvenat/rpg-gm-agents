from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rpg-gm-agents")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="servir l'API REST et le MCP HTTP")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("mcp", help="servir les outils MCP en stdio")
    play = sub.add_parser("play", help="jouer une partie scriptée de bout en bout (harnais)")
    play.add_argument("script", help="fichier JSON de la partie")
    play.add_argument("--fake", action="store_true", help="modèle et MCP factices, sans réseau")
    play.add_argument("--json", action="store_true", help="transcription JSON au lieu du texte")
    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn
        from rpg_gm_agents.api.app import create_app
        uvicorn.run(create_app(), host=args.host, port=args.port)
    elif args.cmd == "mcp":
        from rpg_gm_agents.mcp.server import create_mcp
        create_mcp().run("stdio")
    elif args.cmd == "play":
        import json
        from rpg_gm_agents import harness
        with open(args.script, encoding="utf-8") as f:
            script = json.load(f)
        transcript = harness.run_fake(script) if args.fake else harness.run_real(script)
        print(json.dumps(transcript, ensure_ascii=False, indent=2) if args.json else harness.render(transcript))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
