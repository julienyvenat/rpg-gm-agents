"""Table factice des jets cachés (tests, banc) : même contrat MCP que rpg-table, vue MJ, dés déterministes.

La table réelle tire chaque dé (SEC-3), garde la difficulté et l'issue (SEC-1) et applique la règle de groupe lue dans
rpg-rules ; ce double reproduit ses réponses pour le MJ IA (vue MJ complète) : `hidden_roll`, `manage_hidden_roll`,
`list_hidden_rolls`, `roll`, `get_table_state`. `players_roll()` joue le joueur qui appuie sur « Lancer les dés ».
"""
from __future__ import annotations

import re
import uuid
from typing import Any

from rpg_gm_agents.mcp_clients.backend import ToolResult

TABLE = "11111111-1111-4111-8111-111111111111"
EXPR = re.compile(r"(\d+)d(\d+)\s*([+-]\s*\d+)?(?:\s+(adv|dis))?$")


class FakeHiddenTable:
    def __init__(self, dice: list[int] | None = None, *, group_rule: tuple[int, int] | None = (1, 2)):
        self.dice = list(dice or [])  # faces tirées dans l'ordre ; vide : 10
        self.group_rule = group_rule  # (numérateur, dénominateur) publié par rpg-rules ; None : règle indisponible
        self.rolls: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.receipts: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.version = 1

    # ---------- dés ----------
    def _draw(self, expression: str) -> dict[str, Any]:
        match = EXPR.match(expression.strip())
        n, sides, modifier, mode = int(match[1]), int(match[2]), int((match[3] or "0").replace(" ", "")), match[4] or "normal"
        count = 2 if mode != "normal" else n
        dice = [max(1, min(sides, self.dice.pop(0) if self.dice else 10)) for _ in range(count)]
        kept = [max(dice)] if mode == "adv" else [min(dice)] if mode == "dis" else dice
        natural = kept[0] if (n, sides) == (1, 20) else None
        return {"expression": expression, "dice": dice, "kept": kept, "modifier": modifier, "total": sum(kept) + modifier,
                "mode": mode, "natural": natural, "crit": {20: "crit", 1: "fumble"}.get(natural)}

    def _new(self, kind, body, *, target=None, group_id=None, expression=None, replaces=None):
        ident = "hidden-roll/" + str(uuid.uuid4())
        row = {"hidden_roll_id": ident, "kind": kind, "status": "requested", "expression": expression or body["expression"],
               "difficulty": body.get("difficulty"), "label": body.get("label", ""), "reason": body.get("reason", ""),
               "rule_ref": body.get("rule_ref"), "author_kind": "ai", "target_sub": None, "character_ref": target,
               "result": None, "outcome": None, "group_id": group_id, "replaces": replaces, "replaced_by": None,
               "lang": body.get("lang", "en")}
        self.rolls[ident] = row
        self.order.append(ident)
        return row

    def _outcome(self, row):
        if row["difficulty"] is not None and row["result"]:
            row["outcome"] = "success" if row["result"]["total"] >= row["difficulty"] else "failure"

    def members(self, group_id):
        return [self.rolls[i] for i in self.order if self.rolls[i]["group_id"] == group_id]

    def _settle(self, group, partial=False):
        active = [m for m in self.members(group["hidden_roll_id"]) if m["status"] != "cancelled"]
        if not partial and any(m["result"] is None for m in active):
            return
        rolled = [m for m in active if m["outcome"]]
        group["status"] = "rolled"
        if self.group_rule and rolled:
            successes = sum(m["outcome"] == "success" for m in rolled)
            required = -(-len(rolled) * self.group_rule[0] // self.group_rule[1])
            group["outcome"] = "success" if successes >= required else "failure"
            group["result"] = {"summary": {"members": len(rolled), "successes": successes, "required": required}}

    def players_roll(self) -> list[str]:
        """Chaque joueur attendu appuie sur « Lancer les dés » (tirage de la table)."""
        done = []
        for ident in list(self.order):
            row = self.rolls[ident]
            if row["kind"] == "requested" and row["status"] == "requested":
                row["result"] = self._draw(row["expression"])
                row["status"] = "rolled"
                self._outcome(row)
                done.append(ident)
                if row["group_id"]:
                    self._settle(self.rolls[row["group_id"]])
        return done

    def view(self, row):
        out = dict(row)
        if row["kind"] == "group":
            out["members"] = [dict(m) for m in self.members(row["hidden_roll_id"])]
        return out

    # ---------- MCP ----------
    async def call(self, tool, arguments, *, token, request_id):
        self.calls.append((tool, dict(arguments)))
        if arguments.get("session_id") != TABLE:
            return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
        if tool == "get_table_state":
            return ToolResult(True, {"session_id": TABLE, "version": self.version, "mode": "narration"})
        if tool == "list_hidden_rolls":
            # Same paging as rpg-table: oldest first, 50 by default; recent = every open roll plus the 200 newest closed.
            rows = [self.rolls[i] for i in self.order]
            if arguments.get("recent"):
                closed = [r["hidden_roll_id"] for r in rows if r["status"] not in ("requested", "rolled")][-200:]
                rows = [r for r in rows if r["status"] in ("requested", "rolled") or r["hidden_roll_id"] in closed]
            else:
                rows = rows[:50]
            return ToolResult(True, {"items": [dict(r) for r in rows], "total": len(rows)})
        key = (tool, arguments.get("operation_id"))
        if key in self.receipts:
            return ToolResult(True, self.receipts[key])
        if tool == "roll":
            event = str(uuid.uuid4())
            data = self._draw(arguments["expression"]) | {"operation_id": arguments["operation_id"], "visibility": arguments["visibility"],
                                                          "reason": arguments["reason"], "event_id": event, "roll_id": "roll/" + event}
        elif tool == "hidden_roll":
            data = self._create(arguments)
        elif tool == "manage_hidden_roll":
            row = self.rolls.get("hidden-roll/" + arguments["hidden_roll_id"])
            if row is None:
                return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
            data = self._manage(row, arguments)
            if data is None:
                return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
        else:
            return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
        self.receipts[key] = data
        return ToolResult(True, data)

    def _create(self, body):
        if body["kind"] == "group":
            group = self._new("group", body)
            for member in body["members"]:
                self._new("requested", body, target=member["target"], group_id=group["hidden_roll_id"],
                          expression=member.get("expression") or body["expression"])
            return self.view(group)
        row = self._new(body["kind"], body, target=body.get("target"))
        if body["kind"] == "secret":
            row["result"], row["status"] = self._draw(row["expression"]), "rolled"
            self._outcome(row)
        return self.view(row)

    def _manage(self, row, args):
        action = args["action"]
        group = row["kind"] == "group"
        if action == "resolve":
            if row["status"] not in (("requested", "rolled") if group else ("rolled",)):
                return None
            if group and row["status"] == "requested":
                self._settle(row, partial=True)
            row["status"] = "resolved"
            for m in self.members(row["hidden_roll_id"]) if group else []:
                if m["status"] in ("requested", "rolled"):
                    m["status"] = "resolved"
            return self.view(row)
        if action == "reveal":
            if row["status"] not in ("rolled", "resolved"):
                return None
            row["status"] = "revealed"
            for m in self.members(row["hidden_roll_id"]) if group else []:
                if m["result"] and m["status"] in ("rolled", "resolved"):
                    m["status"] = "revealed"
            return self.view(row)
        if action == "cancel":
            if row["status"] not in ("requested", "rolled", "resolved"):
                return None
            row["status"] = "cancelled"
            body = {k: row[k] for k in ("expression", "difficulty", "label", "reason", "rule_ref", "lang")}
            body |= {k: args[k] for k in ("expression", "difficulty", "label") if k in args}
            if group:
                redo = self._new("group", body, replaces=row["hidden_roll_id"])
                for m in self.members(row["hidden_roll_id"]):
                    if m["status"] != "cancelled":
                        m["status"] = "cancelled"
                        self._new("requested", body, target=m["character_ref"], group_id=redo["hidden_roll_id"],
                                  expression=args.get("expression") or m["expression"], replaces=m["hidden_roll_id"])
            else:
                redo = self._new(row["kind"], body, target=row["character_ref"], group_id=row["group_id"],
                                 replaces=row["hidden_roll_id"])
                if redo["kind"] == "secret":
                    redo["result"], redo["status"] = self._draw(redo["expression"]), "rolled"
                    self._outcome(redo)
            row["replaced_by"] = redo["hidden_roll_id"]
            return self.view(row) | {"redo": self.view(redo)}
        return None
