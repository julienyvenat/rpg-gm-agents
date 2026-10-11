from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rpg-gm-agents")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="servir l'API REST et le MCP HTTP")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("mcp", help="servir les outils MCP en stdio")
    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn
        from rpg_gm_agents.api.app import create_app
        uvicorn.run(create_app(), host=args.host, port=args.port)
    elif args.cmd == "mcp":
        from rpg_gm_agents.mcp.server import create_mcp
        create_mcp().run("stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
