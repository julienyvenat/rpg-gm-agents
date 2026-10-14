"""Registre d'outils : chaque rôle ne voit que ses outils ; le contexte (édition, campagne, univers, langue)
est injecté par le code et écrase toute valeur fournie par le modèle ; chaque appel est tracé."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

import jsonschema

from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.llm.types import ToolSpec
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.backend import ToolBackend, ToolResult
from rpg_gm_agents.mcp_clients.tokens import TokenProvider

ENGINE = "engine"  # le code du service (pas un LLM) : effets, médias, publication
LLM_ROLES = ("router", "arbiter", "narrator", "director", "architect")
MAX_RESULT_CHARS = 12_000
ATTRIBUTION_KEYS = ("license", "attribution", "sources", "lang")


@dataclass(frozen=True)
class ToolDef:
    name: str
    service: str  # rules | characters | codex | media | local
    scope: str  # scope exact demandé au jeton de service
    description: str
    parameters: dict[str, Any]  # schéma visible du modèle (sans les arguments injectés)
    roles: tuple[str, ...]
    inject: Mapping[str, str] = field(default_factory=dict)  # argument MCP -> attribut de CallContext
    audience_view: bool = False  # vrai : le jeton dépend de la vue (gm/player) du contexte

    @property
    def audience(self) -> str:
        return f"rpg-{self.service}"


@dataclass
class CallContext:
    session_id: str = ""
    turn_id: str = ""
    campaign_ref: str | None = None
    universe_ref: str | None = None
    edition_id: str | None = None
    lang: str = "en"
    view: str = "gm"  # "player" : tout contenu destiné aux joueurs (jeton sans délégation MJ)
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class ToolTrace:
    role: str
    tool: str
    service: str
    session_id: str
    turn_id: str
    args_hash: str
    ok: bool
    error_code: str | None
    duration_ms: int
    request_id: str


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


_S, _I = {"type": "string"}, {"type": "integer"}
_PAGE = {"limit": {"type": "integer", "minimum": 1, "maximum": 50}, "offset": {"type": "integer", "minimum": 0}}
_RULES_INJECT = {"edition": "edition_id", "lang": "lang"}
_CODEX_INJECT = {"universe_ref": "universe_ref", "campaign_ref": "campaign_ref", "lang": "lang"}
_ARB = ("arbiter",)

CATALOG: tuple[ToolDef, ...] = (
    ToolDef("list_editions", "rules", "rules:read", "List the rules editions with their attribution.",
            _obj({}), ("arbiter", "architect"), {"lang": "lang"}),
    ToolDef("list_entity_types", "rules", "rules:read",
            "List entity types and their declared filters; call before query_entities.",
            _obj({}), ("arbiter", "architect"), _RULES_INJECT),
    ToolDef("get_character_mechanics", "rules", "rules:read",
            "Read the immutable mechanics catalog of the session edition (needed to compute modifiers and DCs).",
            _obj({}), _ARB, _RULES_INJECT),
    ToolDef("search_rules", "rules", "rules:read",
            "Find rules by FR or EN keywords. Returns short excerpts and ids; then use get_entity or get_section.",
            _obj({"query": _S, "types": {"type": "array", "items": _S}, **_PAGE}, ["query"]),
            ("arbiter", "narrator", "architect"), _RULES_INJECT),
    ToolDef("get_section", "rules", "rules:read",
            "Read a full rules section by id (e.g. spells/casting-spells). Cite it as rules:section/<id>.",
            _obj({"section_id": _S}, ["section_id"]), ("arbiter", "narrator", "architect"), _RULES_INJECT),
    ToolDef("get_entity", "rules", "rules:read",
            "Read a spell, monster, item or other entity by slug or FR/EN name. Cite it as rules:<type>/<slug>.",
            _obj({"type": _S, "slug_or_name": _S}, ["type", "slug_or_name"]),
            ("arbiter", "narrator", "architect"), _RULES_INJECT),
    ToolDef("query_entities", "rules", "rules:read",
            "List entities using only the filters declared by list_entity_types.",
            _obj({"type": _S, "filters": {"type": "object"}, **_PAGE}, ["type"]),
            ("arbiter", "architect"), _RULES_INJECT),
    ToolDef("get_character", "characters", "characters:read",
            "Read a character sheet by UUID (what the caller is allowed to see).",
            _obj({"ident": _S}, ["ident"]), (ENGINE, "arbiter"), {"lang": "lang"}),
    ToolDef("search_lore", "codex", "codex:read",
            "Search the world lore (locations, NPCs, factions, scenes) visible to the current audience.",
            _obj({"q": _S, "types": {"type": "array", "items": _S}, **_PAGE}, ["q"]),
            ("narrator", "architect"), _CODEX_INJECT, audience_view=True),
    ToolDef("get_location", "codex", "codex:read", "Read a location by id (location/<slug>).",
            _obj({"id": _S}, ["id"]), ("narrator",), _CODEX_INJECT, audience_view=True),
    ToolDef("get_npc", "codex", "codex:read", "Read an NPC by id (npc/<slug>).",
            _obj({"id": _S}, ["id"]), ("narrator",), _CODEX_INJECT, audience_view=True),
    ToolDef("get_scene", "codex", "codex:read", "Read a scenario scene by id (scene/<slug>).",
            _obj({"id": _S}, ["id"]), ("narrator",), _CODEX_INJECT, audience_view=True),
    ToolDef("list_styles", "media", "media:read", "List image styles and formats available for the universe.",
            _obj({"type": {"type": "string", "enum": ["portrait", "scene", "battlemap", "cover"]}}),
            ("director",), {"universe_ref": "universe_ref", "lang": "lang"}),
    # --- code seulement (jamais exposés au modèle) ---
    ToolDef("get_job", "media", "media:read", "Read a media job.", _obj({"ident": _S}, ["ident"]), (ENGINE,)),
    ToolDef("get_asset", "media", "media:read", "Read an asset.", _obj({"ident": _S}, ["ident"]), (ENGINE,),
            {"lang": "lang"}),
    ToolDef("generate_image", "media", "media:generate", "Request an image.", _obj({"body": {"type": "object"}},
                                                                                    ["body"]), (ENGINE,)),
    ToolDef("generate_speech", "media", "media:generate", "Request a speech.", _obj({"body": {"type": "object"}},
                                                                                     ["body"]), (ENGINE,)),
    *(ToolDef(n, "characters", "characters:state", f"Apply {n} to a character.", _obj({
        "ident": _S, "expected_version": _I, "operation_id": _S, "amount": _I, "pool": _S, "level": _I, "ref": _S},
        ["ident", "expected_version", "operation_id"]), (ENGINE,), {"lang": "lang"})
      for n in ("apply_damage", "heal", "spend_slot", "add_condition")),
    ToolDef("create_entity", "codex", "codex:write", "Create a codex entity (publication of a draft).",
            _obj({"body": {"type": "object"}}, ["body"]), (ENGINE,), {"universe_ref": "universe_ref"}),
)
BY_NAME: dict[str, ToolDef] = {t.name: t for t in CATALOG}
LocalHandler = Callable[[dict[str, Any], CallContext], Awaitable[dict[str, Any]]]


class ToolRegistry:
    def __init__(self, backends: Mapping[str, ToolBackend], tokens: TokenProvider, *,
                 trace_sink: Callable[[ToolTrace], None] | None = None):
        self._backends = dict(backends)
        self._tokens = tokens
        self._sink = trace_sink
        self._local: dict[str, tuple[ToolDef, LocalHandler]] = {}
        self.traces: list[ToolTrace] = []

    def register_local(self, tool: ToolDef, handler: LocalHandler) -> None:
        """Outil exécuté dans le service (ex. roll_dice) : même contrôle de rôle, même trace."""
        self._local[tool.name] = (tool, handler)

    def _def(self, name: str) -> ToolDef | None:
        return self._local[name][0] if name in self._local else BY_NAME.get(name)

    def tools_for(self, role: str) -> list[ToolDef]:
        if role == ENGINE:
            return []
        defs = [*CATALOG, *(d for d, _ in self._local.values())]
        return [d for d in defs if role in d.roles]

    def specs_for(self, role: str) -> list[ToolSpec]:
        """Spécifications exposées au modèle : seulement les outils du rôle, sans les arguments injectés."""
        return [ToolSpec(d.name, d.description, d.parameters) for d in self.tools_for(role)]

    async def call_for_llm(self, role: str, name: str, arguments: dict[str, Any], ctx: CallContext) -> str:
        """Appel déclenché par un modèle : toujours une chaîne JSON sûre (jamais d'exception de transport)."""
        try:
            res = await self.call(role, name, arguments, ctx)
        except GMError as e:
            return json.dumps({"error": {"code": e.code, "reason": e.reason}})
        return compact_result(res)

    async def call(self, role: str, name: str, arguments: dict[str, Any], ctx: CallContext) -> ToolResult:
        d = self._def(name)
        t0 = time.monotonic()
        ok, error_code, service = False, None, d.service if d else "unknown"
        try:
            if d is None or role not in d.roles:
                error_code = "tool_not_allowed"
                return ToolResult(False, {"error": {"code": error_code}}, error_code)
            args = {k: v for k, v in (arguments or {}).items() if k not in d.inject}  # le modèle ne choisit pas
            try:
                jsonschema.validate(args, d.parameters)
            except jsonschema.ValidationError:
                error_code = "validation_error"
                return ToolResult(False, {"error": {"code": error_code}}, error_code)
            for arg, attr in d.inject.items():
                value = getattr(ctx, attr)
                if value is not None:
                    args[arg] = value
            if d.name in self._local:
                data = await self._local[d.name][1](args, ctx)
                res = ToolResult(True, data)
            else:
                backend = self._backends.get(d.service)
                if backend is None:
                    raise UpstreamUnavailable(f"{d.service} is not configured", reason="upstream_not_configured")
                view = ctx.view if d.audience_view else "gm"
                token = await self._tokens.token(d.audience, [d.scope], view=view)
                res = await backend.call(d.name, args, token=token, request_id=ctx.request_id)
            ok, error_code = res.ok, res.error_code
            return res
        except GMError as e:
            error_code = e.reason or e.code
            raise
        finally:
            tr = ToolTrace(role, name, service, ctx.session_id, ctx.turn_id,
                           hashlib.sha256(json.dumps(arguments, sort_keys=True, default=str).encode()).hexdigest()[:16],
                           ok, error_code, int((time.monotonic() - t0) * 1000), ctx.request_id)
            self.traces.append(tr)
            if self._sink:
                self._sink(tr)
            log_event("tool.call", tool=name, service=service, role=role, ok=ok, error_code=error_code,
                      duration_ms=tr.duration_ms, request_id=ctx.request_id, session_id=ctx.session_id,
                      turn_id=ctx.turn_id)


def compact_result(res: ToolResult) -> str:
    """Résultat donné au modèle ; borné, sans jamais perdre licence/attribution."""
    text = json.dumps(res.data, ensure_ascii=False)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    keep = {k: res.data[k] for k in ATTRIBUTION_KEYS if k in res.data}
    keep.update(truncated=True, excerpt=text[:MAX_RESULT_CHARS - len(json.dumps(keep, ensure_ascii=False)) - 64])
    return json.dumps(keep, ensure_ascii=False)
