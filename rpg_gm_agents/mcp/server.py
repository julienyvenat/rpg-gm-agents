"""Serveur MCP : un agent externe ou le MJ humain consulte le MJ IA. Les outils délèguent EN PROCESSUS à l'API REST
(`/api/v1/consult/*`, `/api/v1/generate/*`) : une seule voie d'authentification, de validation et d'autorisation.

HTTP : le Bearer de la requête MCP est transmis tel quel. stdio : jeton lu dans le fichier privé `RPG_TOKEN_FILE` avant
chaque outil. Aucun jeton n'est jamais journalisé, renvoyé ou mis en argument.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from typing import Annotated, Any, Callable, Literal, Optional

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from rpg_gm_agents.api.errors import request_id_var
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.logging_utils import in_action, log_event
from rpg_gm_agents.mcp_clients.tokens import read_service_token
from rpg_gm_agents.refs import UNIVERSE_REF_MAX

TOOLS = {"service_info", "consult_arbiter", "consult_narrator", "suggest_scene", "generate_content"}
MAX_WAIT = 30
Lang = Literal["en", "fr"]
SessionId = Annotated[str, Field(min_length=1, max_length=64, description="Identifiant de la session de jeu (créée par le MJ).")]
Text = Annotated[str, Field(min_length=1, max_length=2000)]


def result(payload: dict[str, Any], failed: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                          structured_content=payload, is_error=failed)


def envelope(code: str, request_id: str, message: str = "Request failed", details: list | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or []}, "request_id": request_id}


def sources_of(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attribution du contenu sous licence cité (règles SRD) : conventions inter-services §MCP."""
    out = []
    for e in events:
        if e.get("event") == "rule.cited":
            d = e["data"]
            out.append({"ref": d.get("ref"), "edition_id": d.get("edition_id"), "license": d.get("license"),
                        "attribution": d.get("attribution"), "modifications": "excerpt shortened by the service"})
    return out


async def normalize_errors(ctx, call_next):
    """Erreurs de validation du SDK → résultat métier `validation_error` (jamais d'écho des entrées ni du nom d'outil inconnu)."""
    value = await call_next(ctx)
    parsed = CallToolResult.model_validate(value) if ctx.method == "tools/call" and isinstance(value, dict) else value
    if ctx.method == "tools/call" and isinstance(parsed, CallToolResult) and parsed.is_error and parsed.structured_content is None:
        name = (ctx.params or {}).get("name")
        rid = request_id_var.get() or str(uuid.uuid4())
        code = "validation_error" if name in TOOLS else "not_found"
        log_event("mcp.tool", tool=name if name in TOOLS else "unknown", code=code, duration_ms=0, request_id=rid)
        return result(envelope(code, rid, "Invalid arguments" if code == "validation_error" else "Not found"), True)
    return value


class RestBridge:
    def __init__(self, app_getter: Callable[[], Any], transport: str):
        self.app_getter, self.transport = app_getter, transport

    @staticmethod
    def _request(ctx: Context):
        try:
            return ctx.request_context.request
        except (ValueError, LookupError, AttributeError):
            return None

    def _token(self, ctx: Context) -> str | None:
        if self.transport == "stdio":
            try:
                return read_service_token(os.environ["RPG_TOKEN_FILE"])  # rpg_kit.secrets : lecture stricte
            except (KeyError, GMError):
                return None
        req = self._request(ctx)
        scheme, _, token = (req.headers.get("authorization", "") if req is not None else "").partition(" ")
        return token if scheme.lower() == "bearer" and token else None

    @in_action  # stdio : chaque invocation ouvre son contexte ; HTTP : celui de la requête
    async def call(self, ctx: Context, tool: str, method: str, path: str, *, body: dict | None = None) -> CallToolResult:
        rid = request_id_var.get() or str(uuid.uuid4())
        t0 = time.monotonic()
        status = "ok"
        try:
            token = self._token(ctx)
            if token is None:
                status = "unauthorized"
                return result(envelope("unauthorized", rid, "Authentication required"), True)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app_getter()), base_url="http://localhost",
                                         trust_env=False, timeout=120) as c:
                r = await c.request(method, path, json=body, headers={"Authorization": f"Bearer {token}", "X-Request-ID": rid})
            payload = r.json()
            if r.status_code >= 400:
                err = payload.get("error", {}) if isinstance(payload, dict) else {}
                status = err.get("code", "internal_error")
                return result(envelope(status, rid, err.get("message", "Request failed"), err.get("details", [])), True)
            return result(payload)
        except Exception:  # noqa: BLE001 - jamais de détail interne
            status = "internal_error"
            return result(envelope("internal_error", rid, "Internal error"), True)
        finally:
            log_event("mcp.tool", tool=tool, code=status, duration_ms=int((time.monotonic() - t0) * 1000), request_id=rid)


def create_mcp(app_getter: Callable[[], Any] | None = None, *, transport: str = "http") -> MCPServer:
    if transport not in ("http", "stdio"):
        raise ValueError("invalid transport")
    holder: dict[str, Any] = {}

    def get_app():
        if app_getter is not None:
            return app_getter()
        if "app" not in holder:  # stdio : l'application (REST + services) est construite à la demande
            from rpg_gm_agents.api.app import create_app
            holder["app"] = create_app()
        return holder["app"]

    bridge = RestBridge(get_app, transport)
    server = MCPServer("rpg-gm-agents", instructions=(
        "MJ IA de la plateforme JDR : arbitre (règles réelles citées, jets de dés journalisés), narrateur, directeur de scène, "
        "architecte d'univers. Ces outils CONSULTENT : aucune proposition n'est appliquée automatiquement (ni fiche, ni mémoire, "
        "ni média) ; le MJ humain décide. Réservé au MJ de la campagne (scope gm-agents:consult ou gm-agents:generate)."),
        middleware=[normalize_errors])

    @server.tool(description="Vérifier que le service rpg-gm-agents répond et connaître sa version (public, aucun effet).")
    def service_info() -> dict:
        return {"service": "rpg-gm-agents", "version": "0.1.0"}

    @server.tool(description=(
        "Demander à l'ARBITRE comment résoudre une action d'un PJ avec les règles réelles de l'édition de la partie. À appeler quand le MJ hésite sur une "
        "règle, un jet ou un effet. Arguments : session_id, actor_ref (PJ de la session, characters:character/<uuid>), text (situation "
        "ou action), lang. Résultat : jets de dés réels (journalisés), règles citées (avec licence et attribution), effets PROPOSÉS "
        "(damage/heal/spend_slot/add_condition) — jamais appliqués : aucune écriture sur la fiche. Réservé au MJ (gm-agents:consult)."))
    async def consult_arbiter(session_id: SessionId, actor_ref: Annotated[str, Field(max_length=100)], text: Text, ctx: Context,
                              lang: Lang = "en", operation_id: Optional[uuid.UUID] = None,
                              subject_sub:Annotated[str|None,Field(max_length=100)]=None) -> CallToolResult:
        res = await bridge.call(ctx, "consult_arbiter", "POST", "/api/v1/consult/arbiter",
                                body={"session_id": session_id, "actor_ref": actor_ref, "text": text, "lang": lang,
                                      **({"operation_id": str(operation_id)} if operation_id else {}),
                                      **({'subject_sub':subject_sub} if subject_sub else {})})
        if not res.is_error and res.structured_content:
            res.structured_content["sources"] = sources_of(res.structured_content.get("events", []))
            res.content = [TextContent(type="text", text=json.dumps(res.structured_content, ensure_ascii=False))]
        return res

    @server.tool(description=(
        "Demander au NARRATEUR une proposition de narration ou de description (vue MJ : tout le lore, tout l'historique, y compris "
        "les secrets). À appeler pour improviser une scène, un PNJ, un lieu. Arguments : session_id, text (ce que le MJ veut décrire), "
        "scene_context (facultatif), lang. Résultat : un texte réservé au MJ (visibility=gm), rien n'est mémorisé ni publié aux "
        "joueurs. Réservé au MJ (gm-agents:consult)."))
    async def consult_narrator(session_id: SessionId, text: Text, ctx: Context, lang: Lang = "en",
                               scene_context: Annotated[str, Field(max_length=1500)] = "",operation_id:Optional[uuid.UUID]=None,
                               subject_sub:Annotated[str|None,Field(max_length=100)]=None) -> CallToolResult:
        return await bridge.call(ctx, "consult_narrator", "POST", "/api/v1/consult/narrator",
                                 body={"session_id": session_id, "text": text, "lang": lang, "scene_context": scene_context,
                                       **({'operation_id':str(operation_id)} if operation_id else {}),
                                       **({'subject_sub':subject_sub} if subject_sub else {})})

    @server.tool(description=(
        "Demander au DIRECTEUR DE SCÈNE des idées de mise en scène : ambiance (lumière, sons, odeurs, rythme), un conseil pour le MJ et, "
        "si la scène s'y prête, un prompt d'image en anglais. À appeler avant de décrire une scène importante. Arguments : session_id, "
        "text (situation), lang. Résultat : suggestion réservée au MJ ; AUCUNE image n'est générée et rien n'est facturé côté média. "
        "Réservé au MJ (gm-agents:consult)."))
    async def suggest_scene(session_id: SessionId, text: Text, ctx: Context, lang: Lang = "en",operation_id:Optional[uuid.UUID]=None,
                            subject_sub:Annotated[str|None,Field(max_length=100)]=None) -> CallToolResult:
        return await bridge.call(ctx, "suggest_scene", "POST", "/api/v1/consult/scene",
                                 body={"session_id": session_id, "text": text, "lang": lang,
                                       **({'operation_id':str(operation_id)} if operation_id else {}),
                                       **({'subject_sub':subject_sub} if subject_sub else {})})

    @server.tool(description=(
        "Demander à l'ARCHITECTE D'UNIVERS de générer un BROUILLON de contenu (aperçu, lieux, factions, PNJ, scénario avec rencontres et "
        "indices) pour un univers existant du codex. À appeler pour préparer une partie. Arguments : campaign_ref, universe_ref "
        "(codex:universe/<slug> ; universe/<slug> accepté), edition_id, instruction, lang, size (small|medium), wait_seconds (0 à 30 : attendre le brouillon). Résultat : job_id et "
        "statut ; si le brouillon est prêt (draft, warnings, draft_hash). Le brouillon reste PRIVÉ au MJ créateur : il n'est JAMAIS écrit "
        "dans le codex par cet outil — la publication est une action humaine distincte (API REST, relecture obligatoire). Coût plafonné. "
        "Réservé au MJ (gm-agents:generate)."))
    async def generate_content(campaign_ref: Annotated[str, Field(max_length=200)], universe_ref: Annotated[str, Field(max_length=UNIVERSE_REF_MAX)],
                               edition_id: Annotated[str, Field(max_length=64)], instruction: Annotated[str, Field(min_length=3, max_length=2000)],
                               ctx: Context, lang: Lang = "en", size: Literal["small", "medium"] = "small",
                               wait_seconds: Annotated[int, Field(ge=0, le=MAX_WAIT)] = 0) -> CallToolResult:
        created = await bridge.call(ctx, "generate_content", "POST", "/api/v1/generate/universe", body={
            "campaign_ref": campaign_ref, "universe_ref": universe_ref, "edition_id": edition_id, "instruction": instruction,
            "lang": lang, "size": size})
        if created.is_error:
            return created
        job_id = created.structured_content["job_id"]
        deadline = time.monotonic() + wait_seconds
        res = created
        while created.structured_content.get("status") == "running" and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            polled = await bridge.call(ctx, "generate_content", "GET", f"/api/v1/generate/{job_id}")
            if polled.is_error:
                return created  # le job tourne toujours : on garde son identifiant plutôt que de le perdre sur une erreur passagère
            res = polled
            if polled.structured_content.get("status") != "running":
                break
            created = polled
        return res if wait_seconds else created

    return server
