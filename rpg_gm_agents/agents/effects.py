"""Application des effets validés sur characters (mode ai_gm seulement) : idempotente, versionnée, ordonnée."""
from __future__ import annotations

import uuid
import asyncio
from typing import Any

from rpg_gm_agents.agents.models import Effect, Event
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolRegistry

NAMESPACE = uuid.UUID("6f1c5d0e-3b0e-4f43-9d52-2d7a7c3a9b11")
TOOL_FOR_KIND = {"damage": "apply_damage", "heal": "heal", "spend_slot": "spend_slot", "add_condition": "add_condition"}
CONFLICT_CODES = {"conflict", "version_conflict"}  # code réel de characters : version_conflict (HTTP 409)


def operation_id(turn_id: str, effect_id: str) -> str:
    """UUIDv5 déterministe : rejouer le même tour ne ré-applique jamais un effet ; `effect_id` est unique par tour."""
    if not turn_id or not effect_id:
        raise GMError("An effect needs a turn id", reason="turn_id_required")
    return str(uuid.uuid5(NAMESPACE, f"{turn_id}:{effect_id}"))


async def _version(registry: ToolRegistry, ctx: CallContext, ident: str) -> tuple[int | None, bool]:
    res = await registry.call(ENGINE, "get_character", {"ident": ident}, ctx, fresh=True)  # jamais périmé avant une mutation
    if not res.ok:
        return None, False
    version = res.data.get("version")
    return (version if isinstance(version, int) and not isinstance(version, bool) else None), bool(res.data.get("state"))


async def apply_effects(effects: list[Effect], registry: ToolRegistry, ctx: CallContext, *, mode: str, authorize=None,on_event=None) -> list[Event]:
    """`ai_gm` : applique les effets PJ un par un (version relue avant chacun). Autres modes : rien (propositions).

    Les `spend_slot` passent en premier : si le coût d'un sort n'est pas payé, ses effets ne sont pas appliqués.
    """
    if mode != "ai_gm":
        return []
    todo = [e for e in effects if e.applicable]  # PNJ/monstre : pas d'état de table en v1, la proposition reste seule
    todo.sort(key=lambda e: e.kind != "spend_slot")  # tri stable : l'ordre relatif des autres est conservé
    events: list[Event] = []
    slot_failed = False
    for e in todo:
        if authorize:
            await authorize()
        if slot_failed:
            events.append(_reject(e, "prerequisite_failed"))
            if on_event: on_event(events[-1])
            continue
        pending=asyncio.create_task(_apply_one(e, registry, ctx,authorize=authorize))
        try:
            ev=await asyncio.shield(pending)
        except asyncio.CancelledError:
            # Resolve the one already-started RPC: its committed receipt must survive cancellation.
            ev=await pending
            events.append(ev)
            if on_event: on_event(ev)
            raise
        events.append(ev)
        if on_event: on_event(ev)
        if authorize:
            await authorize()
        slot_failed = slot_failed or (e.kind == "spend_slot" and ev.event == "effect.rejected")
    return events


def _reject(e: Effect, code: str) -> Event:
    return Event("effect.rejected", {"effect_id": e.effect_id, "code": code})


async def _apply_one(e: Effect, registry: ToolRegistry, ctx: CallContext,authorize=None) -> Event:
    op = operation_id(ctx.turn_id, e.effect_id)
    for attempt in range(2):  # une seule relecture + un retry sur conflit de version
        try:
            version, initialized = await _version(registry, ctx, e.target)
            if version is None:
                return _reject(e, "character_unavailable")
            if not initialized:
                return _reject(e, "state_not_initialized")  # le service n'a pas characters:write
            args: dict[str, Any] = {"ident": e.target, "expected_version": version, "operation_id": op, **e.params}
            if authorize:
                await authorize()
            res = await registry.call(ENGINE, TOOL_FOR_KIND[e.kind], args, ctx)
        except GMError as exc:
            return _reject(e, exc.reason or exc.code)
        if res.ok:
            return Event("effect.applied", {"effect_id": e.effect_id, "kind": e.kind, "target": e.target,
                                            "receipt": _receipt(res.data, e, op)})
        if res.error_code in CONFLICT_CODES and attempt == 0:
            continue
        if res.error_code in CONFLICT_CODES:
            return _reject(e, "version_conflict")
        if e.kind == "spend_slot" and res.error_code == "validation_error":
            return _reject(e, "slot_unavailable")
        return _reject(e, res.error_code or "rejected")
    return _reject(e, "version_conflict")


def _receipt(data: dict[str, Any], e: Effect, op: str) -> dict[str, Any]:
    """Le vrai characters ne renvoie pas d'identifiant de receipt : la clé d'idempotence (operation_id) en tient lieu."""
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    hp = state.get("hp_current")
    out = {"version": data.get("version"), "hp_current": hp, "receipt": data.get("receipt") or op}
    if e.kind == "damage":
        out["at_zero_hp"] = hp == 0  # jets de mort / stabilisation hors v1 : le narrateur doit le raconter
        out["concentration_dc"] = max(10, e.params["amount"] // 2)  # si le PJ se concentre (non suivi en v1)
    return out
