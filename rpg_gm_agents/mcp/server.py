from __future__ import annotations

from mcp.server.mcpserver import MCPServer


def create_mcp() -> MCPServer:
    server = MCPServer("rpg-gm-agents", instructions="Service rpg-gm-agents de la plateforme JDR.")

    @server.tool(description="Vérifier que le service rpg-gm-agents répond et connaître sa version.")
    def service_info() -> dict:
        return {"service": "rpg-gm-agents", "version": "0.1.0"}

    return server
