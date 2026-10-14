"""Arbitre : résout une action mécanique avec les règles réelles (rules MCP), cite ses sources, propose des effets.

Le LLM ne tire aucun dé (outil `roll_dice` local, journalisé) et ne modifie aucun état : il propose, le code valide.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from rpg_gm_agents.agents.models import (EFFECT_KINDS, MAX_AMOUNT, RULE_REF, ArbiterOutput, Effect, Event,
                                         Resolution)
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import BudgetExceeded, GMError
from rpg_gm_agents.llm.budget import TurnBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolDef, ToolRegistry, _obj, compact_result

MAX_SHEET_CHARS = 6000
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")

SYSTEM = """Tu es l'ARBITRE d'un jeu de rôle sur table (édition de règles : {edition}). Réponds en {lang}.
Tu résous UNE action mécanique d'un personnage joueur avec les règles réelles, jamais de mémoire.

PROCÉDURE
1. Lis la fiche fournie (valeurs dérivées et état). N'invente aucune statistique : si une donnée nécessaire manque, refuse (`refusal`).
2. Consulte les règles avec les outils (get_entity, get_section, search_rules, get_character_mechanics) pour tout ce que tu appliques : sort, état, jet, DD.
3. Tout jet de dés passe par l'outil roll_dice (jamais de nombre inventé). Utilise `adv`/`dis` seulement si une règle consultée l'accorde.
4. Calcule : jet + modificateurs de la fiche contre la CA / le DD ; dégâts ; emplacement de sort dépensé ; état infligé.
5. Propose des effets (damage, heal, spend_slot, add_condition). Chaque effet doit citer ses règles (rule_refs). Pour un PNJ ou un monstre, target_kind = "npc" (il ne sera pas appliqué).
6. Cite UNIQUEMENT des règles que tu as réellement consultées : rules:<type>/<slug> pour une entité, rules:section/<id> pour une section.

Ne décris pas la scène : un narrateur s'en charge. Sois factuel et chiffré dans `summary`."""


def register_dice_tool(registry: ToolRegistry) -> None:
    """Outil local `roll_dice` : le tirage appartient au DiceRoller du contexte de tour."""

    async def handler(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        if ctx.roller is None:
            raise GMError("No dice roller in this context")
        return ctx.roller.roll(args["expression"], args.get("reason", "")).event_data()

    registry.register_local(ToolDef(
        "roll_dice", "local", "local:roll",
        "Roll dice. Expression NdM[+K|-K], optionally ' adv' or ' dis' on 1d20 only. Returns the total and every die.",
        _obj({"expression": {"type": "string", "maxLength": 20}, "reason": {"type": "string", "maxLength": 200}},
             ["expression"]), ("arbiter",)), handler)


@dataclass
class ArbiterRequest:
    actor_id: str  # UUID du PJ
    text: str  # action du joueur
    summary: str = ""
    target: str | None = None
    lang: str = "en"


@dataclass
class Consulted:
    """Ce que l'arbitre a réellement lu ce tour : seules ces références sont citables."""

    refs: dict[str, dict[str, Any]]

    def note(self, ref: str, meta: dict[str, Any]) -> None:
        self.refs.setdefault(ref, {k: meta[k] for k in ("license", "attribution", "sources") if k in meta})


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def collect_refs(tool: str, args: dict[str, Any], res: ToolResult, consulted: Consulted) -> None:
    if not res.ok:
        return
    data = res.data
    if tool == "get_entity" and isinstance(data.get("data"), dict):
        ident = data["data"].get("id")
        if isinstance(ident, str) and "/" in ident:
            consulted.note(f"rules:{ident}", data)
    elif tool == "get_section" and isinstance(data.get("data"), dict):
        ident = data["data"].get("id") or args.get("section_id")
        if isinstance(ident, str):
            consulted.note(f"rules:section/{ident}", data)
    elif tool in ("search_rules", "query_entities"):
        for item in data.get("items") or []:
            ident = item.get("id") if isinstance(item, dict) else None
            if isinstance(ident, str) and "/" in ident:
                consulted.note(f"rules:{ident}", data)
                consulted.note(f"rules:section/{ident}", data)


class Arbiter:
    def __init__(self, llm: LLMClient, registry: ToolRegistry, *, max_rounds: int = 8):
        self.llm, self.registry, self.max_rounds = llm, registry, max_rounds

    async def resolve(self, req: ArbiterRequest, ctx: CallContext, budget: TurnBudget, roller: DiceRoller
                      ) -> tuple[Resolution, list[Event]]:
        ctx.roller = roller
        sheet = await self.registry.call(ENGINE, "get_character", {"ident": req.actor_id}, ctx)
        if not sheet.ok:
            res = Resolution("unknown", False, None, "", refused="insufficient_data")
            return res, self.events(res)
        consulted = Consulted({})

        async def execute(name: str, args: dict[str, Any]) -> str:
            try:
                out = await self.registry.call("arbiter", name, args, ctx)
            except BudgetExceeded:
                raise
            except GMError as e:
                return json.dumps({"error": {"code": e.code, "reason": e.reason}})
            collect_refs(name, args, out, consulted)
            return compact_result(out)

        msgs = [Message("system", SYSTEM.format(edition=ctx.edition_id, lang=req.lang)),
                Message("user", self._user_prompt(req, sheet.data))]
        _, msgs = await self.llm.run_tools("arbiter", msgs, self.registry.specs_for("arbiter"), execute, budget,
                                           max_rounds=self.max_rounds, max_tokens=1500)
        out = await self.llm.structured(
            "arbiter", msgs + [Message("user", "Now output your final resolution as JSON.")], ArbiterOutput, budget,
            max_tokens=1500)
        res = validate(out, roller, consulted, ctx)
        return res, self.events(res)

    @staticmethod
    def _user_prompt(req: ArbiterRequest, sheet: dict[str, Any]) -> str:
        view = {"id": sheet.get("id"), "name": sheet.get("name"), "derived": sheet.get("derived"),
                "state": sheet.get("state"), "data": sheet.get("data")}
        text = json.dumps(view, ensure_ascii=False)[:MAX_SHEET_CHARS]
        return (f"Acting character (UUID {req.actor_id}) sheet:\n{text}\n\nPlayer action: {req.text}\n"
                f"Classified as: {req.summary or 'n/a'}; target: {req.target or 'none'}.")

    @staticmethod
    def events(res: Resolution) -> list[Event]:
        evs: list[Event] = []
        if res.refused:
            evs.append(Event("resolution.refused", {"code": res.refused}))
            return evs
        evs += [Event("roll", r.event_data()) for r in res.rolls]
        evs += [Event("rule.cited", c) for c in res.citations]
        evs += [Event("effect.proposed", e.proposed_event()) for e in res.effects]
        return evs


def validate(out: ArbiterOutput, roller: DiceRoller, consulted: Consulted, ctx: CallContext) -> Resolution:
    """Le LLM est non fiable : on ne garde que jets réels, références réellement consultées, effets bien formés."""
    res = Resolution(out.action_type[:60], out.mechanical, out.success, out.summary[:1000])
    if out.refusal:
        res.refused, res.success = "insufficient_data", None
        return res
    real = {r.roll_id: r for r in roller.rolls}
    res.rolls = [real[i] for i in dict.fromkeys(out.roll_ids) if i in real]
    res.dropped += [f"roll:{i}" for i in out.roll_ids if i not in real]
    cited = _valid_refs(out.rule_refs, consulted, res, ctx)
    mechanical = out.mechanical or bool(res.rolls) or bool(out.effects)
    if mechanical and not cited:
        res.refused, res.success = "rule_citation_missing", None
        res.rolls = []
        return res
    res.citations = [{"ref": r, "edition_id": ctx.edition_id, **consulted.refs[r]} for r in cited]
    for i, d in enumerate(out.effects):
        e = _effect(f"e{i}", d, consulted, res, ctx)
        if e:
            res.effects.append(e)
    return res


def _valid_refs(refs: list[str], consulted: Consulted, res: Resolution, ctx: CallContext) -> list[str]:
    out = []
    for r in dict.fromkeys(refs):
        if RULE_REF.fullmatch(r) and r in consulted.refs:
            out.append(r)
        else:
            res.dropped.append(f"ref:{r[:80]}")
    return out


def _effect(eid: str, d, consulted: Consulted, res: Resolution, ctx: CallContext) -> Effect | None:
    refs = [r for r in dict.fromkeys(d.rule_refs) if RULE_REF.fullmatch(r) and r in consulted.refs]
    if not refs or d.kind not in EFFECT_KINDS:
        res.dropped.append(f"effect:{eid}:no_rule")
        return None
    params: dict[str, Any]
    if d.kind in ("damage", "heal"):
        if not isinstance(d.amount, int) or isinstance(d.amount, bool) or not 1 <= d.amount <= MAX_AMOUNT:
            res.dropped.append(f"effect:{eid}:bad_amount")
            return None
        params = {"amount": d.amount}
    elif d.kind == "spend_slot":
        if d.pool not in ("spellcasting", "pact") or not isinstance(d.level, int) or not 1 <= d.level <= 9:
            res.dropped.append(f"effect:{eid}:bad_slot")
            return None
        params = {"pool": d.pool, "level": d.level}
    else:
        if not d.condition or not RULE_REF.fullmatch(d.condition):
            res.dropped.append(f"effect:{eid}:bad_condition")
            return None
        params = {"ref": d.condition}
    if d.target_kind == "pc":
        if d.target not in (ctx.character_ids or ()) or not UUID_RE.fullmatch(d.target):
            res.dropped.append(f"effect:{eid}:target_not_in_session")
            return None
        return Effect(eid, d.kind, "pc", d.target, params, refs, True, d.note[:300])
    return Effect(eid, d.kind, "npc", d.target[:100], params, refs, False, d.note[:300])
