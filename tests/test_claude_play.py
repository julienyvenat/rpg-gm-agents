"""Outils de jeu de la passerelle « Claude comme MJ » (lot 3) : relais vers la table, refus rendus avec consigne,
idempotence des narrations et des jets, journal des lectures pour l'hôte (lot 4, CM-12). La table est simulée ici ;
la chaîne réelle passerelle → table → hub est testée dans rpg-table (tests/test_claude_gm_gateway_real.py)."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.claude_gateway import BY_NAME, ClaudeGateway, StaticIntrospector
from rpg_gm_agents.claude_play import HANDLERS, HINTS, READ_TOOLS, ClaudeTable
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from tests.support.env import Env
from tests.test_claude_gateway import HEADERS, MINE, OTHER, PLAYED, PUBLIC, HUB, SECRET_NPC, Rpc, grant

SESSION = "6f0e7e1e-2f6c-4a8e-9a43-9d8f5d1c0001"
GINA, ANA = "rpgca_" + "G" * 43, "rpgca_" + "P" * 43
PC = "characters:character/11111111-1111-4111-8111-111111111111"
TABLE_WRITES = {"pose_condition", "remove_condition", "place_zone", "apply_zone", "end_zone", "reveal_zone", "start_combat",
                "next_turn", "end_combat", "update_door", "use_door", "toggle_light", "set_ambiance",
                "set_music_ambiance", "set_token_altitude"}
GOBLIN = "7b0e7e1e-2f6c-4a8e-9a43-9d8f5d1c0002"
HERO = "8c0e7e1e-2f6c-4a8e-9a43-9d8f5d1c0003"
FIGHT = (  # un combat court mené par le Claude principal (CDC §14, critère 2), dans l'ordre
    ("gm_combat", {"action": "start", "token_ids": [GOBLIN, HERO]}),
    ("gm_place_zone", {"template": {"shape": "sphere", "size_feet": 10, "origin": {"x": 4, "y": 4}}, "label": "Gaz du piège",
                       "hidden": True, "effect": {"triggers": ["enter"], "save": {"ability": "con", "dc": 12},
                                                  "condition": "condition/poisoned"}}),
    ("gm_reveal_zone", {"zone_id": "zone/z1", "reason": "discovered"}),
    ("gm_pose_condition", {"target": GOBLIN, "condition": "condition/prone", "label": "Renversé par la vague"}),
    ("gm_apply_zone", {"zone_id": "zone/z2", "targets": [GOBLIN]}),
    ("gm_combat", {"action": "next", "from_token_id": GOBLIN}),
    ("gm_remove_condition", {"token_id": GOBLIN, "instance": "prone-1"}),
    ("gm_end_zone", {"zone_id": "zone/z1"}),
    ("gm_combat", {"action": "end"}),
)
PLAN = {"drawing_id": "a1", "shape": "arrow", "points": [{"x": 8.5, "y": 5.5}, {"x": 12.2, "y": 6.7}], "cells": [[8, 5], [12, 6]],
        "author": {"sub": "user/ana", "role": "player", "character_ref": PC, "name": {"fr": "Lyra"}}}
STALL = "b9c1e2f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
MARKET_VIEW = {"stall_id": "market-stall/" + STALL, "status": "open", "haggle_dc": 14,
               "stock": [{"line_id": "line-0a1b2c3d", "name": "Épée longue", "price_cp": 1500, "hidden": False}]}
MARKET_WRITES = ("open_market_stall", "answer_market", "close_market_stall")


class FakeTable:
    def __init__(self):
        self.calls, self.mode, self.open, self.cursor, self.conflicts = [], "narration", [], 3, 0
        self.version, self.fight, self.stall_closed = 3, None, False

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
                    # Comme la vraie table : un jet de la fiche est gardé avec le bonus de la fiche.
                    "expression": "1d20+5" if args.get("check") else args["expression"], "label": args["label"],
                    "difficulty": args.get("difficulty"), "character_ref": args.get("target"), "author_kind": "ai",
                    "check": args.get("check"), "secret": bool(args.get("secret"))}
            self.open.append(item)
            return item
        if tool == "get_table_state":
            return {"version": self.version, "mode": self.mode, "combat": self.fight}
        if tool in ("start_combat", "next_turn", "end_combat"):
            if args["expected_version"] != self.version:
                return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
            self.version += 1
            if tool == "start_combat":
                self.fight = {"round": 1, "active_token_id": args["token_ids"][0], "order": list(args["token_ids"])}
            elif tool == "next_turn":
                order = self.fight["order"]
                self.fight = dict(self.fight, active_token_id=order[(order.index(self.fight["active_token_id"]) + 1) % len(order)])
            else:
                self.fight = None
            return {"operation_id": args["operation_id"], "version": self.version, "outcome": "applied"}
        if tool == "set_mode":
            self.mode = args["mode"]
            return {"mode": args["mode"], "version": 4}
        if tool == "get_pinned_drawings":
            return {"items": [PLAN]}
        if tool == "set_place_knowledge":
            return {"location_id": args["location_id"], "state": args["state"]}
        if tool == "list_market_stalls":
            return {"items": [MARKET_VIEW]}
        if tool in ("open_market_stall", "answer_market", "close_market_stall"):
            if self.stall_closed and tool != "open_market_stall":
                return ToolResult(False, {"error": {"code": "market_closed"}}, "market_closed")
            return {"stall_id": "market-stall/" + STALL, "status": "closed" if tool == "close_market_stall" else "open"}
        if tool == "point_on_map":
            return {"author_sub": "service/gm-agents", "color": "#3d6bff", "x": 10, "y": 6}
        if tool == "set_music_ambiance" and getattr(self, "locked", False):
            return ToolResult(False, {"error": {"code": "ambiance_locked"}}, "ambiance_locked")
        if tool in TABLE_WRITES:
            if self.conflicts:
                self.conflicts -= 1
                return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
            return {"operation_id": args["operation_id"], "version": 4, "outcome": "applied"}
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


def test_a_roll_of_the_sheet_lights_the_players_button_and_may_stay_secret(play):
    """Jets en un clic, lot 3 (JU-2, JU-3) : check = jet de la fiche (bonus lu par la table), secret_request = seul le MJ voit."""
    client, table = play
    rpc = Rpc(client, GINA)
    failed, _ = rpc.call("gm_request_roll", campaign_ref=MINE, character_ref=PC, check="skill/perception", label="Perception",
                         secret_request=True)
    assert not failed
    assert called(table, "hidden_roll")[-1] | {"operation_id": None} == {"session_id": SESSION, "operation_id": None,
        "kind": "requested", "expression": "1d20", "label": "Perception", "reason": "", "lang": "fr", "target": PC,
        "check": "skill/perception", "secret": True}
    # La table garde le bonus de la fiche (1d20+5) : une relance du même jet de la fiche n'est pas redemandée.
    failed, again = rpc.call("gm_request_roll", campaign_ref=MINE, character_ref=PC, check="skill/perception",
                             label="Perception", secret_request=True)
    assert not failed and again["already_requested"] is True
    failed, body = rpc.call("gm_request_roll", campaign_ref=MINE, character_ref=PC, label="Perception")
    assert failed and body["error"]["code"] == "validation_error"  # ni expression ni jet de la fiche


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


def test_the_lead_gm_runs_a_short_fight_with_conditions_and_zones_through_the_table(play):
    """CM-4 : états, zones et combat passent par les outils MJ de la table ; la table tire les sauvegardes (CM-7)."""
    client, table = play
    rpc = Rpc(client, GINA)
    for name, arguments in FIGHT:
        failed, body = rpc.call(name, campaign_ref=MINE, **arguments)
        assert not failed and (body.get("outcome") == "applied" or body.get("applied") is True), (name, body)
    sent = [(tool, args) for tool, args, _ in table.calls if tool in TABLE_WRITES]
    assert [tool for tool, _ in sent] == ["start_combat", "place_zone", "reveal_zone", "pose_condition", "apply_zone",
                                          "next_turn", "remove_condition", "end_zone", "end_combat"]
    assert all(args["session_id"] == SESSION and args["operation_id"] for _, args in sent)
    versions = {tool: args["expected_version"] for tool, args in sent if tool in ("pose_condition", "apply_zone", "remove_condition")}
    assert versions == {"pose_condition": 4, "apply_zone": 4, "remove_condition": 5}  # version lue à la table
    assert [args["expected_version"] for tool, args in sent if "combat" in tool or tool == "next_turn"] == [3, 4, 5]
    pose = dict(sent[3][1])
    assert pose | {"operation_id": None} == {"session_id": SESSION, "operation_id": None, "expected_version": 4,
                                             "target": GOBLIN, "condition": "condition/prone", "label": "Renversé par la vague",
                                             "visibility": "known", "lang": "fr"}
    assert "dice" not in pose and "rolls" not in pose and "manual" not in pose  # jamais de dés fournis par Claude
    zone = sent[1][1]
    assert zone["hidden"] is True and zone["effect"]["condition"] == "condition/poisoned" and zone["placement_id"]
    assert sent[0][1]["token_ids"] == [GOBLIN, HERO] and sent[2][1]["zone_id"] == "zone/z1"
    assert sent[4][1]["targets"] == [GOBLIN]
    for name in ("gm_pose_condition", "gm_place_zone", "gm_apply_zone", "gm_combat"):
        assert not {"dice", "rolls", "manual"} & set(BY_NAME[name].properties), name


def test_a_retried_fight_command_is_applied_once_and_a_concurrent_change_is_reread(play):
    client, table = play
    rpc = Rpc(client, GINA)
    rpc.call("gm_wait_for_event", campaign_ref=MINE)
    pose = dict(campaign_ref=MINE, target=GOBLIN, condition="condition/prone")
    rpc.call("gm_pose_condition", **pose)
    rpc.call("gm_pose_condition", **pose)  # réponse perdue, Claude rejoue : même opération, posé une fois par la table
    table.cursor = 9
    rpc.call("gm_wait_for_event", campaign_ref=MINE)
    table.conflicts = 1  # la table a bougé entre la lecture de version et l'écriture : relue une fois, même opération
    rpc.call("gm_pose_condition", **pose)
    operations = [args["operation_id"] for args in called(table, "pose_condition")]
    assert operations[0] == operations[1] != operations[2] == operations[3]
    zone = dict(campaign_ref=MINE, template={"shape": "cone", "size_feet": 15, "origin": {"x": 1, "y": 1},
                                             "direction": {"x": 1, "y": 0}}, label="Souffle")
    rpc.call("gm_place_zone", **zone)
    rpc.call("gm_place_zone", **zone)
    placed = called(table, "place_zone")
    assert placed[0]["placement_id"] == placed[1]["placement_id"] and placed[0]["operation_id"] == placed[1]["operation_id"]
    failed, body = rpc.call("gm_combat", campaign_ref=MINE, action="start")
    assert failed and body["error"]["code"] == "validation_error"  # démarrer un combat demande ses pions
    failed, body = rpc.call("gm_combat", campaign_ref=MINE, action="next")
    assert failed and body["error"]["code"] == "validation_error"  # finir un tour dit lequel


def test_turns_follow_one_another_and_a_replayed_combat_command_is_never_applied_twice(play):
    """Deux tours de suite sans nouvel appel d'attente avancent deux fois ; rejoués (réponse perdue), ils ne font rien."""
    client, table = play
    rpc = Rpc(client, GINA)
    rpc.call("gm_wait_for_event", campaign_ref=MINE)
    assert rpc.call("gm_combat", campaign_ref=MINE, action="start", token_ids=[GOBLIN, HERO])[1]["applied"] is True
    assert rpc.call("gm_combat", campaign_ref=MINE, action="start", token_ids=[GOBLIN, HERO])[1]["applied"] is False
    assert rpc.call("gm_combat", campaign_ref=MINE, action="next", from_token_id=GOBLIN)[1]["applied"] is True
    assert rpc.call("gm_combat", campaign_ref=MINE, action="next", from_token_id=HERO)[1]["applied"] is True
    replay = rpc.call("gm_combat", campaign_ref=MINE, action="next", from_token_id=HERO)[1]  # réponse perdue, rejoué
    assert replay["applied"] is False and replay["combat"]["active_token_id"] == GOBLIN
    assert rpc.call("gm_combat", campaign_ref=MINE, action="end")[1]["applied"] is True
    assert rpc.call("gm_combat", campaign_ref=MINE, action="end")[1]["applied"] is False
    assert rpc.call("gm_combat", campaign_ref=MINE, action="start", token_ids=[HERO, GOBLIN])[1]["applied"] is True
    sent = [tool for tool, _, _ in table.calls if tool in ("start_combat", "next_turn", "end_combat")]
    assert sent == ["start_combat", "next_turn", "next_turn", "end_combat", "start_combat"]
    assert len({args["operation_id"] for tool, args, _ in table.calls if tool in ("start_combat", "next_turn", "end_combat")}) == 5


def test_claude_reads_the_party_vision_and_handles_doors_lights_and_ambiance(play):
    """CDC Murs, portes, vision et éclairage, lot 8 (MV-29) : la vision par personnage, puis les portes et les lumières par
    les mêmes outils MCP que le MJ humain, à la version lue de la table."""
    client, table = play
    rpc = Rpc(client, GINA)
    failed, _ = rpc.call("gm_party_vision", campaign_ref=MINE)
    assert not failed and called(table, "get_party_vision") == [{"session_id": SESSION}]
    for tool, args in (("gm_door", {"wall_id": "gate", "door": "locked"}),
                       ("gm_door", {"wall_id": "gate", "token_id": "token/" + HERO, "method": "pick"}),
                       ("gm_light", {"light_id": "brazier", "on": False}), ("gm_light", {"ambiance": "night"})):
        failed, body = rpc.call(tool, campaign_ref=MINE, **args)
        assert not failed, (tool, body)
    assert {k: called(table, "update_door")[0][k] for k in ("wall_id", "door", "expected_version")} == {
        "wall_id": "gate", "door": "locked", "expected_version": 3}
    assert called(table, "use_door")[0]["token_id"] == HERO and called(table, "use_door")[0]["method"] == "pick"
    assert called(table, "toggle_light")[0]["on"] is False and called(table, "set_ambiance")[0]["ambiance"] == "night"
    for args in ({"wall_id": "gate"}, {"wall_id": "gate", "token_id": HERO, "door": "open"}):  # rien, ou deux intentions
        failed, body = rpc.call("gm_door", campaign_ref=MINE, **args)
        assert failed and body["error"]["code"] == "validation_error"
    failed, body = rpc.call("gm_light", campaign_ref=MINE, light_id="brazier")  # sans on : refusé, jamais éteint
    assert failed and body["error"]["code"] == "validation_error"


def test_claude_sets_the_altitude_of_a_token(play):
    """Hauteur et altitude, lot 1 (HA-4) : le Claude MJ corrige l'altitude d'un pion, à la version lue de la table."""
    client, table = play
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_token_altitude", campaign_ref=MINE, token_id="token/" + GOBLIN, altitude_m=9)
    assert not failed, body
    sent = called(table, "set_token_altitude")[0]
    assert {k: sent[k] for k in ("token_id", "altitude_m", "expected_version")} == {"token_id": GOBLIN, "altitude_m": 9,
                                                                                   "expected_version": 3}
    failed, body = rpc.call("gm_token_altitude", campaign_ref=MINE, token_id=GOBLIN)  # sans altitude : refusé
    assert failed and body["error"]["code"] == "validation_error"


def test_claude_notes_a_place_heard_then_visited(play):
    """Carte du monde, lot 4 (MO-12) : le Claude MJ note un lieu entendu, puis visité ; la table relaie au codex."""
    client, table = play
    rpc = Rpc(client, GINA)
    for state in ("heard", "visited"):
        failed, body = rpc.call("gm_reveal_place", campaign_ref=MINE, location_id="location/ruines-de-karr", state=state)
        assert not failed and body["state"] == state, body
    assert [(a["location_id"], a["state"]) for a in called(table, "set_place_knowledge")] == [
        ("location/ruines-de-karr", "heard"), ("location/ruines-de-karr", "visited")]
    assert all(a["session_id"] == SESSION for a in called(table, "set_place_knowledge"))
    for args in ({"location_id": "npc/mara", "state": "heard"}, {"location_id": "location/x", "state": "secret"}):
        failed, body = rpc.call("gm_reveal_place", campaign_ref=MINE, **args)
        assert failed and body["error"]["code"] == "validation_error"
    failed, _ = Rpc(client, ANA).call("gm_reveal_place", campaign_ref=MINE, location_id="location/x", state="heard")
    assert failed and len(called(table, "set_place_knowledge")) == 2  # une joueuse ne note rien


def test_claude_points_at_a_door_and_reads_the_players_pinned_arrow(play):
    """Dessin et pointeur, lot 3 (DP-10, DP-11) : le Claude MJ pointe une porte en racontant, le signal part de la table
    chez tous ; il lit la flèche épinglée d'une joueuse avec son auteur, sa forme et ses cases."""
    client, table = play
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_point", campaign_ref=MINE, wall_id="gate")
    assert not failed and (body["x"], body["y"]) == (10, 6), body
    failed, body = rpc.call("gm_point", campaign_ref=MINE, x=4.5, y=2)
    assert not failed, body
    assert called(table, "point_on_map") == [{"session_id": SESSION, "wall_id": "gate"}, {"session_id": SESSION, "x": 4.5, "y": 2}]
    for args in ({}, {"x": 2}, {"x": 2, "y": 2, "wall_id": "gate"}):  # un point, ou une porte : rien d'autre
        failed, body = rpc.call("gm_point", campaign_ref=MINE, **args)
        assert failed and body["error"]["code"] == "validation_error", args
    failed, body = rpc.call("gm_drawings", campaign_ref=MINE)
    assert not failed and body["items"] == [PLAN]
    assert called(table, "get_pinned_drawings") == [{"session_id": SESSION}]
    assert "get_pinned_drawings" in READ_TOOLS  # une lecture : table:read seulement


def test_claude_sets_the_music_ambiance_and_keeps_a_locked_one(play):
    """Pupitre d'ambiance, lot 2 (PA-2) : le Claude MJ change l'ambiance sonore par la table ; verrouillée, il la garde."""
    client, table = play
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_music", campaign_ref=MINE, ambiance="tension")
    assert not failed, body
    assert {k: called(table, "set_music_ambiance")[0][k] for k in ("ambiance", "expected_version")} == {
        "ambiance": "tension", "expected_version": 3}
    failed, body = rpc.call("gm_music", campaign_ref=MINE, ambiance="dubstep")
    assert failed and body["error"]["code"] == "validation_error"
    table.locked = True  # le MJ a verrouillé l'ambiance (PA-9) : refus gardé, avec la consigne de la garder
    failed, body = rpc.call("gm_music", campaign_ref=MINE, ambiance="combat")
    assert failed and body["error"]["code"] == "ambiance_locked" and "gardez-la" in body["error"]["hint"]


def test_claude_plays_the_merchant_opens_answers_and_closes_the_stall(play):
    """Butin et commerce (BU-19) : le Claude MJ lit les étals, ouvre celui d'un marchand, répond (prix, refus) et le ferme,
    par les outils MCP de la table, sur la table qu'il mène ; un refus de la table lui revient avec son code."""
    client, table = play
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_market_stalls", campaign_ref=MINE)
    assert not failed and body["items"] == [{k: v for k, v in MARKET_VIEW.items() if k != "haggle_dc"}]  # stock caché oui, difficulté non
    assert called(table, "list_market_stalls") == [{"session_id": SESSION}]
    assert "list_market_stalls" in READ_TOOLS and not set(MARKET_WRITES) & READ_TOOLS  # lecture : table:read seulement
    merchant = {"name": "Ilsa la forgeronne", "kind": "blacksmith", "haggle_dc": 14}
    for _ in range(2):  # le même appel rejoué garde son opération
        failed, body = rpc.call("gm_market_open", campaign_ref=MINE, merchant=merchant)
        assert not failed and body["stall_id"] == "market-stall/" + STALL, body
        body_open = body
    first, replay = called(table, "open_market_stall")
    assert first["session_id"] == SESSION and first["merchant"] == merchant and first["lang"] == "fr"
    assert first["operation_id"] == replay["operation_id"]
    failed, _ = rpc.call("gm_market_open", campaign_ref=MINE, element_id="prepared/ilsa")
    assert not failed and called(table, "open_market_stall")[2]["element_id"] == "prepared/ilsa"
    assert rpc.call("gm_market_answer", campaign_ref=MINE, stall_id=STALL, line_id="line-0a1b2c3d", price_cp=1200)[0] is False
    assert rpc.call("gm_market_answer", campaign_ref=MINE, stall_id=STALL, line_id="line-0a1b2c3d", refused=True)[0] is False
    assert rpc.call("gm_market_close", campaign_ref=MINE, stall_id=STALL)[0] is False
    assert called(table, "answer_market") == [
        {"session_id": SESSION, "stall_id": STALL, "line_id": "line-0a1b2c3d", "price_cp": 1200},
        {"session_id": SESSION, "stall_id": STALL, "line_id": "line-0a1b2c3d", "refused": True}]
    assert called(table, "close_market_stall") == [{"session_id": SESSION, "stall_id": STALL}]
    assert "haggle_dc" not in json.dumps(body_open)
    prefixed = "market-stall/" + STALL  # l'identifiant tel que l'ouverture le rend : la table prend l'UUID seul
    assert rpc.call("gm_market_answer", campaign_ref=MINE, stall_id=prefixed, line_id="line-0a1b2c3d", price_cp=7)[0] is False
    assert rpc.call("gm_market_close", campaign_ref=MINE, stall_id=prefixed)[0] is False
    assert called(table, "answer_market")[-1]["stall_id"] == STALL and called(table, "close_market_stall")[-1]["stall_id"] == STALL
    table.stall_closed = True
    failed, body = rpc.call("gm_market_answer", campaign_ref=MINE, stall_id=STALL, line_id="line-0a1b2c3d", price_cp=1)
    assert failed and body["error"]["code"] == "market_closed"


def test_claude_market_tools_refuse_bad_arguments_and_a_player_before_the_table(play):
    client, table = play
    rpc = Rpc(client, GINA)
    for tool, args in (("gm_market_open", {}), ("gm_market_open", {"element_id": "prepared/ilsa", "merchant": {"name": "Ilsa"}}),
                       ("gm_market_answer", {"stall_id": STALL}),
                       ("gm_market_answer", {"stall_id": STALL, "line_id": "line-0a1b2c3d"}),
                       ("gm_market_answer", {"stall_id": STALL, "line_id": "x", "price_cp": 3}),
                       ("gm_market_close", {})):
        failed, body = rpc.call(tool, campaign_ref=MINE, **args)
        assert failed, (tool, args)
    assert not [t for t, _, _ in table.calls if t in MARKET_WRITES]
    for tool, args in (("gm_market_stalls", {}), ("gm_market_open", {"merchant": {"name": "Ilsa"}}),
                       ("gm_market_close", {"stall_id": STALL})):
        failed, _ = Rpc(client, ANA).call(tool, campaign_ref=MINE, **args)
        assert failed  # une joueuse ne joue pas le marchand
    assert not [t for t, _, _ in table.calls if t in MARKET_WRITES or t == "list_market_stalls"]
