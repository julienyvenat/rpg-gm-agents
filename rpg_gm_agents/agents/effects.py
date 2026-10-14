"""Application des effets validés sur characters (mode ai_gm seulement) : idempotente, versionnée, sans dépassement."""
from __future__ import annotations

import uuid
from typing import Any

from rpg_gm_agents.agents.models import Effect, Event
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolRegistry

NAMESPACE = uuid.UUID("6f1c5d0e-3b0e-4f43-9d52-2d7a7c3a9b11")
TOOL_FOR_KIND = {"damage": "apply_damage", "heal": "heal", "spend_slot": "spend_slot", "add_condition": "add_condition"}


def operation_id(turn_id: str, effect_id: str) -> str:
    """UUIDv5 déterministe : rejouer le même tour ne ré-applique jamais un effet."""
    return str(uuid.uuid5(NAMESPACE, f"{turn_id}:{effect_id}"))


async def _version(registry: ToolRegistry, ctx: CallContext, ident: str) -> tuple[int | None, bool]:
    res = await registry.call(ENGINE, "get_character", {"ident": ident}, ctx)
    if not res.ok:
        return None, False
    version = res.data.get("version")
    return (version if isinstance(version, int) and not isinstance(version, bool) else None), bool(res.data.get("state"))


async def apply_effects(effects: list[Effect], registry: ToolRegistry, ctx: CallContext, *, mode: str) -> list[Event]:
    """`ai_gm` : applique les effets PJ un par un (version relue avant chacun). Autres modes : rien (propositions)."""
    if mode != "ai_gm":
        return []
    events: list[Event] = []
    for e in effects:
        if not e.applicable:
            continue  # PNJ/monstre : pas d'état de table en v1, la proposition reste seule
        events.append(await _apply_one(e, registry, ctx))
    return events


def _reject(e: Effect, code: str) -> Event:
    return Event("effect.rejected", {"effect_id": e.effect_id, "code": code})


async def _apply_one(e: Effect, registry: ToolRegistry, ctx: CallContext) -> Event:
    op = operation_id(ctx.turn_id, e.effect_id)
    for attempt in range(2):  # une seule relecture + un retry sur conflit de version
        try:
            version, initialized = await _version(registry, ctx, e.target)
            if version is None:
                return _reject(e, "character_unavailable")
            if not initialized:
                return _reject(e, "state_not_initialized")  # le service n'a pas characters:write
            args: dict[str, Any] = {"ident": e.target, "expected_version": version, "operation_id": op, **e.params}
            res = await registry.call(ENGINE, TOOL_FOR_KIND[e.kind], args, ctx)
        except GMError as exc:
            return _reject(e, exc.reason or exc.code)
        if res.ok:
            return Event("effect.applied", {"effect_id": e.effect_id, "kind": e.kind, "target": e.target,
                                            "receipt": _receipt(res.data)})
        if res.error_code == "conflict" and attempt == 0:
            continue
        return _reject(e, "version_conflict" if res.error_code == "conflict" else (res.error_code or "rejected"))
    return _reject(e, "version_conflict")


def _receipt(data: dict[str, Any]) -> dict[str, Any]:
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    return {"version": data.get("version"), "hp_current": state.get("hp_current"),
            "receipt": data.get("receipt")}
