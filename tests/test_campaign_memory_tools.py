"""Mémoire de campagne côté MJ IA (CDC mémoire, lot 0, MC-16) : lecture MJ seule via le MCP du hub."""
import asyncio
import uuid

from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolRegistry
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider

CAMPAIGN = str(uuid.uuid4())
GM = CallContext(view="gm", session_id="s1", turn_id="t1", campaign_ref="campaign/"+CAMPAIGN, lang="fr")
PLAYER = CallContext(**{**GM.__dict__, "view": "player"})
MEMORY_TOOLS = {"get_memory_overview", "search_memory"}


def registry():
    hub = CallableBackend(lambda tool, args, token: {"tool": tool, "args": args, "token": token})
    return ToolRegistry({"hub": hub}, StaticTokenProvider({"rpg-hub": "T-hub"})), hub


def test_narrator_reads_memory_with_the_session_campaign_only():
    reg, hub = registry()
    res = asyncio.run(reg.call("narrator", "search_memory", {"kind": "npc", "q": "phare", "ident": str(uuid.uuid4())}, GM))
    assert res.ok and res.data["args"] == {"kind": "npc", "q": "phare", "ident": CAMPAIGN}  # le modèle ne choisit pas
    assert res.data["token"] == "T-hub"
    assert asyncio.run(reg.call("narrator", "get_memory_overview", {}, GM)).data["args"] == {"ident": CAMPAIGN}
    assert {t.name for t in reg.tools_for("narrator")} >= MEMORY_TOOLS
    assert all("ident" not in spec.parameters["properties"] for spec in reg.specs_for("narrator") if spec.name in MEMORY_TOOLS)


def test_full_memory_is_never_read_for_players():
    """§7 : un contenu destiné aux joueurs ne lit jamais la mémoire complète (outil masqué et refusé avant tout appel)."""
    reg, hub = registry()
    assert not MEMORY_TOOLS & {t.name for t in reg.tools_for("narrator", "player")}
    for name in (*MEMORY_TOOLS, "record_memory"):
        role = ENGINE if name == "record_memory" else "narrator"
        res = asyncio.run(reg.call(role, name, {"body": {}} if name == "record_memory" else {}, PLAYER))
        assert not res.ok and res.error_code == "forbidden"
    assert not hub.calls


def test_memory_writes_and_other_roles_stay_closed():
    reg, hub = registry()
    for role in ("arbiter", "director", "router", "architect"):
        assert not MEMORY_TOOLS & {t.name for t in reg.tools_for(role)}
    # L'écriture reste au code (IA de mémoire, lot 1), jamais à un modèle.
    assert asyncio.run(reg.call("narrator", "record_memory", {"body": {}}, GM)).error_code == "tool_not_allowed"
    res = asyncio.run(reg.call(ENGINE, "record_memory", {"body": {"key": "npc.maelle"}}, GM))
    assert res.ok and res.data["args"]["ident"] == CAMPAIGN
    # Sans campagne de session, aucun appel au hub.
    nocampaign = CallContext(**{**GM.__dict__, "campaign_ref": None})
    assert asyncio.run(reg.call("narrator", "get_memory_overview", {}, nocampaign)).error_code == "campaign_required"
    assert len(hub.calls) == 1


def test_memory_tools_are_hidden_without_a_hub():
    reg = ToolRegistry({}, StaticTokenProvider({}))
    assert not MEMORY_TOOLS & {t.name for t in reg.tools_for("narrator")}
