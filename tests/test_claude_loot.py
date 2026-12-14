"""Butin, lot 2 (BU-8) : le Claude MJ lit le butin préparé d'une scène sans les propriétés cachées, le donne au groupe une
seule fois, le partage ; un MJ assistant ne donne rien. Codex et rpg-characters simulés (voir tests/test_table_loot.py)."""
import copy
import json

from rpg_gm_agents.mcp_clients.backend import CallableBackend
from tests.test_claude_crew import crew  # noqa: F401 (fixture)
from tests.test_claude_gateway import MINE, Rpc
from tests.test_claude_play import GINA, play  # noqa: F401 (fixture)
from tests.test_table_loot import AMBUSH, FakeInventory


def wire(client):
    registry = client.app.state.services.registry
    inventory, codex = FakeInventory(), []

    def codex_handler(tool, args, token):
        codex.append((tool, dict(args)))
        items = [copy.deepcopy(AMBUSH)] if tool == "list_prepared_elements" and args.get("owner_id") == "scene/dock" else []
        return {"items": items, "total": len(items)}
    registry._backends["codex"] = CallableBackend(codex_handler)
    registry._backends["characters"] = CallableBackend(inventory)
    return inventory, codex


def test_the_claude_gm_reads_gives_once_and_shares_the_scene_loot(play):
    client, table = play
    inventory, codex = wire(client)
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_scene_loot", campaign_ref=MINE, scene_id="scene/dock")
    assert not failed, body
    assert body["loot"][0]["title"] == "Bourse du chef" and "POTION_SECRETE" not in json.dumps(body)
    assert codex[0][1]["campaign_ref"] == MINE and codex[0][1]["kind"] == "loot"
    failed, given = rpc.call("gm_give_loot", campaign_ref=MINE, scene_id="scene/dock", element_id=AMBUSH["id"])
    assert not failed and given["applied"] and inventory.loots[0]["source_ref"] == "codex:" + AMBUSH["id"]
    rpc.call("gm_give_loot", campaign_ref=MINE, scene_id="scene/dock", element_id=AMBUSH["id"])
    assert len(inventory.loots) == 1  # réponse perdue puis rejouée : donné une fois
    failed, inventory_view = rpc.call("gm_party_inventory", campaign_ref=MINE)
    assert not failed and inventory_view["loots"][0]["id"] == given["loot_id"]
    assert "POTION_SECRETE" not in json.dumps(inventory_view)  # objet inconnu : propriétés jamais lues par le membre
    failed, shared = rpc.call("gm_share_loot", campaign_ref=MINE, loot_id=given["loot_id"])
    assert not failed and shared["applied"] and len(inventory.shared) == 1
    assert rpc.call("gm_give_loot", campaign_ref=MINE, scene_id="scène", element_id=AMBUSH["id"])[0]  # validation


def test_an_assistant_reads_the_loot_but_never_gives_it(crew):
    client, table = crew
    inventory, _ = wire(client)
    rpc = Rpc(client, GINA)
    assert not rpc.call("gm_scene_loot", campaign_ref=MINE, scene_id="scene/dock")[0]
    failed, body = rpc.call("gm_give_loot", campaign_ref=MINE, scene_id="scene/dock", element_id=AMBUSH["id"])
    assert failed and body["error"]["code"] == "claude_assistant_only" and not inventory.loots
