from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, nullcontext, suppress

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route

from rpg_gm_agents.api.errors import install as install_errors
from rpg_gm_agents.logging_utils import propagate_request_id
from rpg_gm_agents.mcp.server import create_mcp


def create_app(services=None, *, claude_gateway=None) -> FastAPI:
    propagate_request_id()  # X-Request-ID de l'action sur chaque appel httpx sortant (idempotent)
    holder: dict = {}
    mcp = create_mcp(lambda: holder["app"])
    allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    allowed_hosts.extend(h.strip() for h in os.environ.get("GM_AGENTS_ALLOWED_HOSTS", "").split(",") if h.strip())
    mcp_app = mcp.streamable_http_app(json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts,
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"]))

    @asynccontextmanager
    async def lifespan(app):
        gateway = getattr(app.state, "claude_gateway", None)
        services = app.state.services
        async with mcp_app.router.lifespan_context(mcp_app), (gateway.manager.run() if gateway else nullcontext()):
            sweep = None
            if services.campaign_memory is not None and services.settings.memory_sweep_s:
                # Mémoire de campagne : fins de séance du hub et rattrapages, sans action du MJ (CDC mémoire, lot 1).
                sweep = asyncio.create_task(services.campaign_memory.sweep(interval=services.settings.memory_sweep_s))
            try:
                yield
            finally:
                if sweep is not None:
                    sweep.cancel()
                await app.state.services.turns.shutdown()
                if app.state.services.architect is not None:
                    await app.state.services.architect.shutdown()
                if services.llm.guard is not None:  # alerte de budget en cours de remise (CDC Claude API, lot 3)
                    with suppress(Exception):
                        await asyncio.wait_for(services.llm.guard.drain(), 15)

    app = FastAPI(title="rpg-gm-agents", version="0.1.0", docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    holder["app"] = app
    app.state.mcp = mcp
    from rpg_gm_agents.api.routes import build_router
    from rpg_gm_agents.services import build_services
    app.state.services = services or build_services()
    app.include_router(build_router(app.state.services))
    from rpg_gm_agents.character_proposals import register_character_proposals
    register_character_proposals(app, app.state.services)
    from rpg_gm_agents.level_up_suggestions import register_level_up_suggestions
    register_level_up_suggestions(app, app.state.services)
    install_errors(app)

    from rpg_gm_agents.sante import install as install_sante
    install_sante(app)  # /healthz enrichi et /healthz/journaux (page santé, lot 1)

    app.router.routes.append(Route("/mcp", endpoint=mcp_app, methods=["GET", "POST", "DELETE"]))
    from rpg_gm_agents.claude_gateway import create_gateway, mount
    gateway = claude_gateway or create_gateway(os.environ, app.state.services)
    if gateway is not None:  # « Claude comme MJ » : passerelle MCP unique, seulement si l'opérateur l'expose
        mount(app, gateway)
    return app
