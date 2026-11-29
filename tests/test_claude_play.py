"""Outils de jeu de la passerelle « Claude comme MJ » (lot 3) : relais vers la table, refus rendus avec consigne,
idempotence des narrations et des jets, journal des lectures pour l'hôte (lot 4, CM-12). La table est simulée ici ;
la chaîne réelle passerelle → table → hub est testée dans rpg-table (tests/test_claude_gm_gateway_real.py)."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.claude_gateway import BY_NAME, ClaudeGateway, StaticIntrospector
from rpg_gm_agents.claude_play import HANDLERS, HINTS, ClaudeTable
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from tests.support.env import Env
from tests.test_claude_gateway import HEADERS, MINE, OTHER, PLAYED, PUBLIC, HUB, SECRET_NPC, Rpc, grant

SESSION = "6f0e7e1e-2f6c-4a8e-9a43-9d8f5d1c0001"
GINA, ANA = "rpgca_" + "G" * 43, "rpgca_" + "P" * 43
PC = "characters:character/11111111-1111-4111-8111-111111111111"


class FakeTable:
    def __init__(self):
        self.calls, self.mode, self.open, self.cursor = [], "narration", [], 3

    def __call__(self, tool, args, token):
        self.calls.append((tool, dict(args), token))
        if tool == "claude_find_sessions":
            return {"items": [{"session_id": SESSION, "status": "active"}] if args["operator_sub"] == "user/gina" else []}
        if tool == "claude_wait_for_event":
            return {"events": [{"type": "player_action", "action_id": "action/" + "a" * 8}], "status": "active",
                    "pending": {"actions": [], "rolls_to_narrate": [], "rolls_awaited": []}, "cursor": self.cursor, "timed_out": False}
        if tool == "claude_narrate":
            if "DD" in args["text"]:
                return ToolResult(False, {"error": {"code": "hidden_difficulty_cited"}}, "hidden_difficulty_cited")
            return {"operation_id": args["operation_id"], "event_id": "e1", "seq": 4}
        if tool == "list_hidden_rolls":
            return {"items": [r for r in self.open if r["status"] == args["status"]]}
        if tool == "hidden_roll":
            item = {"hidden_roll_id": "hidden-roll/" + str(len(self.open)), "kind": args["kind"], "status": "requested",
                    "expression": args["expression"], "label": args["label"], "difficulty": args.get("difficulty"),
                    "character_ref": args.get("target"), "author_kind": "ai"}
            self.open.append(item)
            return item
        if tool == "get_table_state":
            return {"version": 3, "mode": self.mode}
        if tool == "set_mode":
            self.mode = args["mode"]
            return {"mode": args["mode"], "version": 4}
        return {}


@pytest.fixture
def play(tmp_path, monkeypatch):
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "gm-agents.test")
    env = Env(tmp_path)

    def codex(tool, args, token):
        return dict(SECRET_NPC)
    env.services.registry._backends["codex"] = CallableBackend(codex)
    table = FakeTable()
    introspector = StaticIntrospector({
        GINA: {"active": True, "sub": "user/gina", "username": "gina", "grant_id": "claude-grant/1", "exp": 4102444800,
               "campaigns": {MINE: grant("gm", [PC]), PLAYED: grant("player", [PC])}},
        ANA: {"active": True, "sub": "user/ana", "username": "ana", "grant_id": "claude-grant/2", "exp": 4102444800,
              "campaigns": {MINE: grant("player", [PC])}},
    })
    gateway = ClaudeGateway(env.services.registry, introspector, public_url=PUBLIC, authorization_server=HUB,
                            play=ClaudeTable(StaticTokenProvider({"rpg-table": "TT"}), CallableBackend(table)))
    client = TestClient(create_app(env.services, claude_gateway=gateway), base_url=PUBLIC)
    client.__enter__()
    yield client, table
    client.__exit__(None, None, None)


def called(table, tool):
    return [args for name, args, _ in table.calls if name == tool]


def test_game_tools_belong_to_the_gm_profile_and_claude_never_rolls_dice(play):
    client, table = play
    gm, player = Rpc(client, GINA).tools(), Rpc(client, ANA).tools()
    assert set(HANDLERS) <= gm and not set(HANDLERS) & player
    # CM-7 : le seul outil qui parle de jet le demande à la table ; aucun outil ne tire de dé pour Claude.
    assert [name for name in gm if "roll" in name or "dice" in name] == ["gm_request_roll"]
    assert "JAMAIS" in BY_NAME["gm_request_roll"].description and "JAMAIS sa difficulté" in BY_NAME["gm_narrate"].description
    failed, body = Rpc(client, ANA).call("gm_narrate", campaign_ref=MINE, text="Je narre à la place du MJ.")
    assert failed and body["error"]["code"] == "not_found"
    failed, body = Rpc(client, GINA).call("gm_narrate", campaign_ref=OTHER, text="Ailleurs.")
    assert failed and body["error"]["code"] == "not_found"
    assert table.calls == []  # rien n'est parti vers la table


def test_the_wait_tool_relays_the_member_and_the_table_session(play):
    client, table = play
    failed, body = Rpc(client, GINA).call("gm_wait_for_event", campaign_ref=MINE, timeout_s=3)
    assert not failed and body["events"][0]["type"] == "player_action" and body["status"] == "active"
    assert called(table, "claude_find_sessions") == [{"campaign_ref": MINE, "operator_sub": "user/gina"}]
    assert called(table, "claude_wait_for_event") == [{"session_id": SESSION, "operator_sub": "user/gina", "timeout_s": 3}]
    assert {token for _, _, token in table.calls} == {"TT"}  # jeton de service gm-agents, jamais celui du membre
    Rpc(client, GINA).call("gm_current_state", campaign_ref=MINE)
    assert len(called(table, "claude_find_sessions")) == 1  # table retrouvée une fois, gardée quelques secondes


def test_a_retried_narration_keeps_its_operation_and_refusals_come_back_with_a_hint(play):
    client, table = play
    rpc = Rpc(client, GINA)
    arguments = dict(campaign_ref=MINE, text="La dalle cède.", in_reply_to=["action/" + "a" * 8 + "-0000-4000-8000-" + "0" * 12])
    assert not rpc.call("gm_narrate", **arguments)[0]
    assert not rpc.call("gm_narrate", **arguments)[0]
    rpc.call("gm_narrate", **(arguments | {"text": "La dalle tient."}))
    operations = [args["operation_id"] for args in called(table, "claude_narrate")]
    assert operations[0] == operations[1] != operations[2]
    failed, body = rpc.call("gm_narrate", campaign_ref=MINE, text="Raté, il fallait DD 15.")
    assert failed and body["error"] == {"code": "hidden_difficulty_cited", "hint": HINTS["hidden_difficulty_cited"]}
    failed, body = rpc.call("gm_narrate", campaign_ref=MINE, text="x", in_reply_to=["pas-une-action"])
    assert failed and body["error"]["code"] == "validation_error"


def test_the_same_words_at_a_later_turn_are_a_new_narration(play):
    """« Que faites-vous ? » redit au tour suivant est publié ; rejoué sans nouvel appel d'attente, il ne l'est qu'une fois."""
    client, table = play
    rpc = Rpc(client, GINA)
    rpc.call("gm_wait_for_event", campaign_ref=MINE)
    rpc.call("gm_narrate", campaign_ref=MINE, text="Que faites-vous ?")
    rpc.call("gm_narrate", campaign_ref=MINE, text="Que faites-vous ?")  # retry après coupure
    table.cursor = 9
    rpc.call("gm_wait_for_event", campaign_ref=MINE)
    rpc.call("gm_narrate", campaign_ref=MINE, text="Que faites-vous ?")
    operations = [args["operation_id"] for args in called(table, "claude_narrate")]
    assert operations[0] == operations[1] != operations[2]
    # La passerelle donne toujours son délai à la table : jamais plus court côté passerelle que côté table.
    assert all("timeout_s" in args for args in called(table, "claude_wait_for_event"))


def test_a_roll_identical_to_an_open_one_is_never_requested_twice(play):
    client, table = play
    rpc = Rpc(client, GINA)
    roll = dict(campaign_ref=MINE, character_ref=PC, expression="1d20+3", label="Perception", difficulty=14)
    failed, first = rpc.call("gm_request_roll", **roll)
    assert not failed and first["already_requested"] is False
    assert called(table, "hidden_roll")[0] | {"operation_id": None} == {"session_id": SESSION, "operation_id": None,
        "kind": "requested", "expression": "1d20+3", "label": "Perception", "reason": "", "lang": "fr", "difficulty": 14,
        "target": PC}
    failed, again = rpc.call("gm_request_roll", **roll)
    assert not failed and again["already_requested"] is True and again["hidden_roll"] == first["hidden_roll"]
    assert len(called(table, "hidden_roll")) == 1
    failed, body = rpc.call("gm_request_roll", campaign_ref=MINE, expression="1d20", label="Discrétion")
    assert failed and body["error"]["code"] == "validation_error"  # un jet demandé vise un joueur
    failed, secret = rpc.call("gm_request_roll", campaign_ref=MINE, expression="1d20", label="Embuscade", secret=True)
    assert not failed and called(table, "hidden_roll")[-1]["kind"] == "secret" and "target" not in called(table, "hidden_roll")[-1]


def test_mode_changes_once_and_an_undesignated_member_is_told_what_to_do(play, monkeypatch):
    client, table = play
    rpc = Rpc(client, GINA)
    assert rpc.call("gm_set_mode", campaign_ref=MINE, mode="narration")[1]["applied"] is False
    assert rpc.call("gm_set_mode", campaign_ref=MINE, mode="combat")[1]["applied"] is True
    assert [a["mode"] for a in called(table, "set_mode")] == ["combat"]
    gateway = client.app.state.claude_gateway
    gateway.play.sessions.clear()
    monkeypatch.setattr(table, "__call__", table.__call__)
    original = table.__call__

    def nobody(tool, args, token):
        return {"items": []} if tool == "claude_find_sessions" else original(tool, args, token)
    gateway.play.backend = CallableBackend(nobody)
    failed, body = rpc.call("gm_wait_for_event", campaign_ref=MINE)
    assert failed and body["error"] == {"code": "no_table_session", "hint": HINTS["no_table_session"]}


def test_gm_lookups_are_sent_to_the_host_journal(play):
    client, table = play
    rpc = Rpc(client, GINA)
    rpc.call("gm_current_state", campaign_ref=MINE)  # la table de la campagne est connue
    failed, body = rpc.call("gm_get_npc", campaign_ref=MINE, npc_id="npc/gardien")
    assert not failed and body["gm_notes"]

    async def drain():
        from rpg_gm_agents import claude_play
        await asyncio.gather(*claude_play._PENDING)
    client.portal.call(drain)
    logs = called(table, "claude_log_tool")
    assert logs == [{"session_id": SESSION, "operator_sub": "user/gina", "tool": "gm_get_npc",
                     "arguments": '{"npc_id": "npc/gardien"}', "code": "ok"}]
    # L'aide du joueur n'est jamais journalisée comme une action du MJ.
    Rpc(client, ANA).call("player_get_npc", campaign_ref=MINE, npc_id="npc/gardien")
    client.portal.call(drain)
    assert len(called(table, "claude_log_tool")) == 1
