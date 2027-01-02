"""Profil « créateur d'univers » de la passerelle Claude (CDC « Créer un univers par chat », lots 1 et 2).

4e profil de la passerelle MCP unique (UC-2), à côté des profils MJ principal, MJ assistant et aide du joueur :
- l'IA du membre écrit DIRECTEMENT dans le codex (UC-5, UC-6) par les outils d'écriture du codex (lot 0) : mêmes
  validations que le Studio, un élément par appel, version par élément, provenance « ai » avec la conversation ;
- chaque appel au codex porte un jeton du MEMBRE émis par le hub pour CET univers (5 min au plus, sans campagne) :
  le codex n'y autorise que le créateur de l'univers et ses co-créateurs invités (UC-4), et rien hors de l'univers ;
- les erreurs d'écriture gardent leurs `details` (chemin, problème) pour que l'IA corrige et réessaie ;
- le guide de création (lot 2, `creator_guide`) est servi comme ressource MCP et par `creator_get_guide`, avec
  l'avancement de l'univers calculé sans IA ;
- le guide de construction des cartes 3D et le kit d'export Blender (CDC « Décors et cartes de combat en 3D », lot 0,
  `guide_cartes3d`) sont servis comme ressources MCP et par `creator_get_map_3d_kit`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import httpx
from mcp import types

from rpg_gm_agents import creator_guide, guide_cartes3d
from rpg_gm_agents.errors import Unauthorized, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CREATOR, CallContext, compact_result
from rpg_gm_agents.mcp_clients.tokens import TokenProvider, outgoing_request_id

UNIVERSE = re.compile(r"universe/[a-z0-9]+(?:[_-][a-z0-9]+)*\Z")
UNIVERSE_ID = {"type": "string", "pattern": r"^universe/[a-z0-9]+(?:[_-][a-z0-9]+)*$", "maxLength": 128,
               "description": "Univers (universe/<slug>) rendu par creator_list_universes, ou nouvel identifiant à créer."}
LANG = {"type": "string", "enum": ["fr", "en"], "default": "fr"}
CONV = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$",
        "description": "Identifiant de la conversation, le même pour toutes ses écritures (provenance)."}
TEXT = {"type": "object", "description": "Texte localisé {\"fr\": …, \"en\": …} (null pour une langue absente)."}
_S = {"type": "string", "minLength": 1, "maxLength": 200}
EDITIONS = {"type": "array", "items": _S, "minItems": 1, "maxItems": 10}
_REV = {"type": "integer", "minimum": 1, "description": "Révision lue juste avant (version par élément)."}
UPLOAD_ID = {"type": "string", "pattern": "^[0-9a-f]{24}$", "description": "upload_id rendu par creator_import_map_3d."}
# Adresse d'envoi d'une carte 3D rendue par le codex : rien d'autre que son origine et le secret d'usage unique, pour qu'une
# réponse inattendue ne devienne jamais une commande à lancer chez le membre.
SEND_URL = re.compile(r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/api/v1/map-uploads/[A-Za-z0-9_-]{43}\Z")
MAX_TOKEN_BYTES = 32768
MAX_CACHE = 1024
TOKEN_MARGIN_S = 30  # un jeton du codex n'est plus servi s'il expire dans moins de 30 s


class HubCodexTokens:
    """POST /api/v1/claude/codex-token au hub : jeton utilisateur du codex limité à un univers (ou, sans univers, en
    lecture seule pour lister les univers du membre). Le jeton d'un univers est mis en cache jusqu'à 30 s de son
    expiration : le codex y revérifie de toute façon le rôle courant. Le jeton de liste, lui, n'est jamais mis en cache :
    il porte la liste des univers co-créés, qui doit être fraîche. Une révocation de la connexion Claude coupe la
    passerelle avant, par l'introspection."""

    def __init__(self, hub_url: str, tokens: TokenProvider, *, transport: Any = None,
                 clock: Callable[[], float] = time.time):
        self.url = hub_url.rstrip("/") + "/api/v1/claude/codex-token"
        self.tokens, self.transport, self.clock = tokens, transport, clock
        self.cache: OrderedDict[str, tuple[float, str]] = OrderedDict()

    async def token(self, claude_token: str, universe_id: str | None) -> str:
        key = hashlib.sha256(f"{claude_token}\0{universe_id or ''}".encode()).hexdigest()
        hit = self.cache.get(key)
        if hit is not None and hit[0] - TOKEN_MARGIN_S > self.clock():
            return hit[1]
        service = await self.tokens.token("rpg-hub", ["hub:membership"])
        body = {"token": claude_token} | ({"universe_id": universe_id} if universe_id else {})
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=5, trust_env=False) as client:
                async with client.stream("POST", self.url, json=body, headers={
                        "Authorization": f"Bearer {service}", "X-Request-ID": outgoing_request_id()}) as response:
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > MAX_TOKEN_BYTES:
                            raise UpstreamUnavailable(reason="invalid_response")
                    if response.status_code == 403:
                        raise Unauthorized("Claude connection is no longer valid", reason="unauthorized")
                    if response.status_code != 200:
                        raise UpstreamUnavailable(reason="hub_unavailable")
            data = json.loads(raw)
            value, lifetime = data["access_token"], data["expires_in"]
            if not isinstance(value, str) or not value or type(lifetime) is not int or not 0 < lifetime <= 900:
                raise ValueError()
        except httpx.HTTPError:
            raise UpstreamUnavailable(reason="hub_unavailable") from None
        except (ValueError, KeyError, TypeError):
            raise UpstreamUnavailable(reason="invalid_response") from None
        if universe_id is not None:
            self.cache[key] = (self.clock() + lifetime, value)
            self.cache.move_to_end(key)
            while len(self.cache) > MAX_CACHE:
                self.cache.popitem(last=False)
        return value


class StaticCodexTokens:
    """Tests : `issue(claude_token, universe_id)` rend le jeton du codex (ou lève une GMError)."""

    def __init__(self, issue: Callable[[str, str | None], str]):
        self.issue = issue
        self.calls: list[tuple[str, str | None]] = []

    async def token(self, claude_token: str, universe_id: str | None) -> str:
        self.calls.append((claude_token, universe_id))
        return self.issue(claude_token, universe_id)


@dataclass(frozen=True)
class CreatorTool:
    name: str
    description: str
    properties: Mapping[str, Any]
    required: tuple[str, ...] = ()
    registry_tool: str | None = None  # None : outil local de la passerelle
    universe: bool = True  # l'appel vise un univers (universe_id obligatoire, jeton limité à cet univers)
    lang: bool = False  # l'outil du codex reçoit la langue

    def schema(self) -> dict[str, Any]:
        props = ({"universe_id": UNIVERSE_ID} if self.universe else {}) | dict(self.properties) | {"lang": LANG}
        required = ["universe_id", *self.required] if self.universe else list(self.required)
        return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


WHO = "[Créateur d'univers]"
CREATOR_TOOLS: tuple[CreatorTool, ...] = (
    CreatorTool("creator_get_guide", WHO + " Guide de création d'univers, étape par étape (cadre, système de règles, "
                "histoire, géographie, races, factions, lieux, PNJ, scénarios). Avec universe_id : avancement de cet univers "
                "et étape suivante, calculés par la plateforme. focus : une étape à traiter en premier. À lire avant de créer.",
                {"universe_id": UNIVERSE_ID, "focus": {"type": "string", "enum": [s.id for s in creator_guide.STEPS]}},
                universe=False),
    CreatorTool("creator_get_map_3d_kit", WHO + " Cartes de combat en 3D, pour un créateur qui a Blender : guide de "
                "construction (échelle, nommage des murs, portes, lumières et éléments, principes de carte, rendu de "
                "contrôle, format du paquet) et kit d'export (script Blender à enregistrer tel quel, avec sa version et "
                "son sha256). Sans Blender, les cartes restent en 2D.", {}, universe=False),
    CreatorTool("creator_import_map_3d", WHO + " Envoyer à l'univers le paquet d'une carte 3D exporté par le kit, sans "
                "jamais le lire ni le passer en base64 : rend upload_url (valable une fois, 10 min) et command, la commande "
                "curl à lancer dans le dossier du zip (<slug>.zip : le nom du fichier du paquet) ; la réponse de curl est "
                "la carte ou le refus. options : expected_revision pour remplacer une carte existante, visibility (gm par "
                "défaut), level, places. Lire ensuite le résultat avec creator_get_map_3d_import (upload_id).",
                {"options": {"type": "object"}, "conversation_id": CONV}, (), "request_map_3d_upload", lang=True),
    CreatorTool("creator_get_map_3d_import", WHO + " Résultat d'un envoi de carte 3D (upload_id de "
                "creator_import_map_3d) : state waiting (rien reçu), receiving, expired (demander une nouvelle adresse), "
                "done (map, avec le rapport de contrôle dans map.scene3d.report) ou refused (error : code, dont "
                "map_package_invalid, et chaque manque dans details, à corriger dans Blender avant de réexporter).",
                {"upload_id": UPLOAD_ID}, ("upload_id",), "get_map_3d_upload"),
    CreatorTool("creator_list_universes", WHO + " Lister les univers où le membre crée : les siens (role creator) et ceux "
                "dont il est co-créateur invité (role co_creator). Aucun autre univers n'est accessible en écriture.",
                {}, (), "list_my_universes", universe=False, lang=True),
    CreatorTool("creator_list_rule_systems", WHO + " Lister les systèmes de règles disponibles sur la plateforme "
                "(edition_id et editions à passer à creator_create_universe). Un univers peut en porter plusieurs.",
                {}, (), "list_editions", universe=False),
    CreatorTool("creator_get_authoring_schema", WHO + " Schémas d'écriture du codex : types d'éléments, schéma de `data` par "
                "type, liens possibles, conventions (ids type/slug, textes {fr, en}, visibilité, expected_revision).",
                {}, (), "get_authoring_schema", universe=False),
    CreatorTool("creator_create_universe", WHO + " Créer un nouvel univers dont le membre devient le créateur : "
                "universe_id universe/<slug> neuf, name {fr, en}, edition_id (creator_list_rule_systems), description "
                "(genre, ton, époque). edition_id est le système principal ; editions (facultatif) liste tous les systèmes "
                "compatibles, edition_id compris, chaque campagne en choisit un. Système absent de la plateforme : "
                "edition_id \"text-only\" et rules_system (nom du système), sans autre édition.",
                {"name": TEXT, "edition_id": _S, "editions": EDITIONS, "description": TEXT, "rules_system": {"type": "string", "maxLength": 100},
                 "conversation_id": CONV},
                ("name", "edition_id"), "create_universe"),
    CreatorTool("creator_get_universe", WHO + " Lire l'univers avec sa révision (à passer en expected_revision). "
                "bilingual=true (défaut) rend les textes {fr, en} stockés.", {"bilingual": {"type": "boolean"}}, (),
                "get_universe", lang=True),
    CreatorTool("creator_update_universe", WHO + " Modifier le nom, la description ou le système de l'univers : "
                "patch {expected_revision, name?, description?, edition_id?, editions?}.", {"patch": {"type": "object"},
                "conversation_id": CONV}, ("patch",), "update_universe"),
    CreatorTool("creator_list_entities", WHO + " Lister les éléments de l'univers, filtrés par types et tags, paginés.",
                {"types": {"type": "array", "items": _S, "maxItems": 20}, "tags": {"type": "array", "items": _S, "maxItems": 20},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "offset": {"type": "integer", "minimum": 0}},
                (), "list_entities", lang=True),
    CreatorTool("creator_get_entity", WHO + " Lire un élément (type/slug) avec sa révision.",
                {"entity_id": _S, "bilingual": {"type": "boolean"}}, ("entity_id",), "codex_get_entity", lang=True),
    CreatorTool("creator_create_entity", WHO + " Créer UN élément de l'univers (lieu, PNJ, faction, race, objet, "
                "capacité, lore, calendrier, scénario, acte, scène, rencontre, indice) : entity {id type/slug, universe_id, "
                "type, name {fr, en}, body?, visibility (gm par défaut), data selon creator_get_authoring_schema, tags?}.",
                {"entity": {"type": "object"}, "conversation_id": CONV}, ("entity",), "create_entity"),
    CreatorTool("creator_update_entity", WHO + " Modifier un élément : patch {expected_revision, name?, body?, visibility?, "
                "field_visibility?, data? (remplacé en entier), tags?}.", {"entity_id": _S, "patch": {"type": "object"},
                "conversation_id": CONV}, ("entity_id", "patch"), "update_entity"),
    CreatorTool("creator_delete_entity", WHO + " Supprimer un élément (son identifiant n'est jamais réutilisé).",
                {"entity_id": _S, "expected_revision": _REV}, ("entity_id", "expected_revision"), "delete_entity"),
    CreatorTool("creator_create_relation", WHO + " Relier deux éléments : relation {id relation/<slug>, universe_id, "
                "source_id, target_id, kind (contains, member_of, located_in, knows, allied_with, opposed_to, related_to)}.",
                {"relation": {"type": "object"}, "conversation_id": CONV}, ("relation",), "create_relation"),
    CreatorTool("creator_update_relation", WHO + " Modifier une relation : patch {expected_revision, …}.",
                {"relation_id": _S, "patch": {"type": "object"}, "conversation_id": CONV}, ("relation_id", "patch"),
                "update_relation"),
    CreatorTool("creator_delete_relation", WHO + " Supprimer une relation.",
                {"relation_id": _S, "expected_revision": _REV}, ("relation_id", "expected_revision"), "delete_relation"),
    CreatorTool("creator_reorder_children", WHO + " Réordonner les actes, scènes, rencontres ou indices d'un parent : "
                "request {parent_id, child_type, items [{id, position, expected_revision}]}.",
                {"request": {"type": "object"}, "conversation_id": CONV}, ("request",), "reorder_children"),
    CreatorTool("creator_get_provenance", WHO + " Provenance d'un élément : créé par l'IA ou à la main, par qui, dans "
                "quelle conversation, quand.", {"resource_id": _S}, ("resource_id",), "get_provenance"),
    CreatorTool("creator_list_rule_editions", WHO + " Éditions de règles de la plateforme, avec l'édition « texte seul » "
                "(text_only) pour un système absent. À proposer dès le début : l'univers peut se jouer avec plusieurs systèmes, chaque campagne en choisit un.",
                {}, (), "list_rule_editions", universe=False, lang=True),
    CreatorTool("creator_attach_rules_system", WHO + " Rattacher à un univers en texte seul le système de règles ajouté "
                "depuis à la plateforme : edition_id (creator_list_rule_editions), expected_revision de l'univers. "
                "Rend to_link : PNJ et objets à relier ensuite aux règles.",
                {"edition_id": _S, "expected_revision": _REV, "conversation_id": CONV}, ("edition_id", "expected_revision"),
                "attach_rules_system"),
    CreatorTool("creator_list_maps", WHO + " Lister les cartes de l'univers et leurs lieux placés (x, y en fractions de l'image).",
                {"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "offset": {"type": "integer", "minimum": 0}},
                (), "list_maps", lang=True),
    CreatorTool("creator_get_map", WHO + " Lire une carte (map/slug) avec sa révision et ses lieux placés.",
                {"map_id": _S}, ("map_id",), "get_map", lang=True),
    CreatorTool("creator_generate_map", WHO + " Générer la carte de l'univers à partir d'une description : map {id map/<slug>, "
                "name {fr, en}, prompt (géographie, sans texte), places? [{location_id, x, y}], world?, visibility?}. "
                "Peut prendre ~30 s ; sur map_generation_pending, rappeler à l'identique.",
                {"map": {"type": "object"}, "conversation_id": CONV}, ("map",), "generate_map"),
    CreatorTool("creator_import_map", WHO + " Importer une carte PNG, JPEG ou WebP : map {id map/<slug>, name {fr, en}, "
                "image_base64, places?, world?, visibility?}.",
                {"map": {"type": "object"}, "conversation_id": CONV}, ("map",), "import_map"),
    CreatorTool("creator_import_foundry_scene", WHO + " Importer une scène Foundry VTT : map {id map/<slug>, scene (JSON "
                "« Export Data »), image_base64 (fond), name?, places?}. Les notes dont le texte est le nom d'un lieu le placent.",
                {"map": {"type": "object"}, "conversation_id": CONV}, ("map",), "import_foundry_scene"),
    CreatorTool("creator_place_locations", WHO + " Placer, déplacer ou retirer des lieux sur une carte : update "
                "{expected_revision (de la carte), places [{location_id, x, y}] en fractions 0–1 depuis le coin haut gauche, "
                "remove [location_id]}.", {"map_id": _S, "update": {"type": "object"}, "conversation_id": CONV},
                ("map_id", "update"), "place_locations"),
    CreatorTool("creator_update_map", WHO + " Renommer une carte, changer sa visibilité ou en faire la carte du monde : "
                "patch {expected_revision, name?, visibility? (gm/players), world?}.",
                {"map_id": _S, "patch": {"type": "object"}, "conversation_id": CONV}, ("map_id", "patch"), "update_map"),
    CreatorTool("creator_delete_map", WHO + " Supprimer une carte et ses placements (les lieux restent).",
                {"map_id": _S, "expected_revision": _REV, "conversation_id": CONV}, ("map_id", "expected_revision"),
                "delete_map"),
    CreatorTool("creator_get_universe_dashboard", WHO + " Bilan de l'univers calculé par la plateforme, sans IA : durée de "
                "jeu estimée, complexité, niveau conseillé et manques (ex. ville sans PNJ). Le même que le tableau de bord "
                "du Studio : à donner au créateur après chaque étape, tel quel.", {}, (), "get_universe_dashboard"),
    CreatorTool("creator_get_universe_tasks", WHO + " Liste de tâches de l'univers (portrait et voix des PNJ, images des "
                "lieux, préparation des scènes) et leur état.",
                {"kind": {"type": "string", "enum": ["npc_portrait", "npc_voice", "location_image", "npc_lines",
                                                     "creature_cry", "random_tables", "scene_preparation"]},
                 "state": {"type": "string", "enum": ["todo", "queued", "in_progress", "ready", "error"]}},
                (), "get_universe_tasks"),
    CreatorTool("creator_request_random_tables", WHO + " Demander à l'IA de proposer les tables aléatoires de l'univers à "
                "partir de son lore (noms, rumeurs, rencontres, butin, événements) : tâche random_tables de la liste de "
                "tâches. Les tables arrivent « proposées » ; celles corrigées par le créateur ne sont jamais réécrites.",
                {}, (), "request_random_table_proposal"),
    CreatorTool("creator_launch_universe_tasks", WHO + " Lancer la liste de tâches : tout ce qui est à faire ou en erreur, "
                "ou launch {kinds?, target_ids?, redo_ready?}.", {"launch": {"type": "object"}}, (),
                "launch_universe_tasks"),
    CreatorTool("creator_list_pending_changes", WHO + " Modifications de l'IA en attente du créateur (éléments corrigés "
                "à la main : avant / après dans le Studio).",
                {"status": {"type": "string", "enum": ["pending", "accepted", "rejected", "superseded"]},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "offset": {"type": "integer", "minimum": 0}},
                (), "list_pending_changes"),
    CreatorTool("creator_list_conversation_writes", WHO + " Écritures de l'IA par conversation, annulables.",
                {"conversation_id": CONV}, (), "list_conversation_writes"),
    CreatorTool("creator_undo_conversation_writes", WHO + " Annuler, quand le créateur le demande, les dernières écritures "
                "d'une conversation : request {conversation_id, count (nombre ou \"all\")}.",
                {"request": {"type": "object"}}, ("request",), "undo_conversation_writes"),
)
CREATOR_BY_NAME = {t.name: t for t in CREATOR_TOOLS}
INSTRUCTIONS = ("Profil créateur d'univers (outils creator_*) : lisez d'abord le guide (ressource "
                f"{creator_guide.GUIDE_URI}/fr ou outil creator_get_guide), puis écrivez directement dans le codex, "
                "un élément par appel, sans demander de confirmation ; seulement dans les univers du membre. Après chaque "
                "étape, donnez le bilan et les manques de creator_get_universe_dashboard (calculés par la plateforme).")
PROMPT = types.Prompt(name="creer-un-univers", title="Créer un univers",
                      description="Démarrer la création (ou l'enrichissement) d'un univers guidée par le guide de la plateforme.",
                      arguments=[types.PromptArgument(name="universe_id", description="Univers existant à enrichir (facultatif)."),
                                 types.PromptArgument(name="lang", description="fr ou en (fr par défaut).")])


def tool_result(payload: dict[str, Any], failed: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                                structured_content=payload, is_error=failed)


class CreatorError(Exception):
    def __init__(self, error: dict[str, Any]):
        super().__init__(error.get("code"))
        self.error = error


def send_command(upload: dict[str, Any]) -> dict[str, Any]:
    """Adresse d'envoi du codex (YVE-557) et commande curl qui y envoie le zip : le paquet va du poste du membre au codex
    sans passer par l'IA ni par cette passerelle. Une adresse d'une autre forme est refusée, jamais recopiée."""
    url = upload.get("upload_url")
    if not isinstance(url, str) or not SEND_URL.match(url):
        raise CreatorError({"code": "upstream_error"})
    return upload | {"command": "curl --fail-with-body -X PUT -H 'Content-Type: application/zip' "
                                f"--data-binary '@<slug>.zip' {url}"}


class CreatorProfile:
    def __init__(self, registry, codex_tokens):
        self.registry, self.codex_tokens = registry, codex_tokens

    async def _call(self, claude_token: str, tool: str, universe_id: str | None, arguments: dict[str, Any], lang: str,
                    rid: str) -> dict[str, Any]:
        token = None
        if self.registry._def(tool).user_token:
            token = await self.codex_tokens.token(claude_token, universe_id)
        context = CallContext(view="gm", universe_ref=f"codex:{universe_id}" if universe_id else None, lang=lang,
                              character_ids=frozenset(), user_tokens={"rpg-codex": token} if token else {},
                              request_id=rid)
        res = await self.registry.call(CREATOR, tool, arguments, context)
        if not res.ok:
            error = res.data.get("error") if isinstance(res.data.get("error"), dict) else {}
            raise CreatorError({"code": res.error_code or "upstream_error", **{k: v for k, v in error.items() if k != "code"}})
        return res.data

    async def state(self, claude_token: str, universe_id: str, rid: str) -> dict[str, Any]:
        """Avancement de l'univers pour le guide : lectures du codex au nom du membre, règles de `creator_guide`."""
        try:
            universe = await self._call(claude_token, "get_universe", universe_id, {"bilingual": True}, "fr", rid)
        except CreatorError as error:
            if error.error.get("code") != "not_found":
                raise
            # Pas encore créé (ou univers d'un autre membre, que le codex ne distingue pas) : tout reste à faire.
            return creator_guide.progress(None, {})
        totals = await asyncio.gather(*(self._call(claude_token, "list_entities", universe_id,
                                                   {"types": [t], "limit": 1}, "fr", rid) for t in creator_guide.COUNTED))
        counts = {t: int(page.get("total", 0)) for t, page in zip(creator_guide.COUNTED, totals)}
        counts[creator_guide.MAP] = int((await self._call(claude_token, "list_maps", universe_id, {"limit": 1}, "fr",
                                                          rid)).get("total", 0))
        return creator_guide.progress(universe, counts)

    async def guide(self, claude_token: str, universe_id: str | None, lang: str, focus: str | None,
                    rid: str) -> dict[str, Any]:
        state = await self.state(claude_token, universe_id, rid) if universe_id else None
        return {"guide": creator_guide.render(lang, state, focus), "lang": lang,
                **({"progress": state} if state is not None else {})}

    async def call(self, claude_token: str, tool: CreatorTool, arguments: dict[str, Any], rid: str) -> types.CallToolResult:
        lang = arguments.pop("lang", "fr")
        universe_id = arguments.pop("universe_id", None)
        if lang not in ("fr", "en") or (tool.universe or universe_id is not None) and (
                not isinstance(universe_id, str) or not UNIVERSE.match(universe_id)):
            raise CreatorError({"code": "validation_error"})
        if tool.name == "creator_get_map_3d_kit":
            if arguments or universe_id is not None:
                raise CreatorError({"code": "validation_error"})
            return tool_result({"guide": guide_cartes3d.render(lang),
                                "kit": guide_cartes3d.kit_info() | {"script": guide_cartes3d.kit_source()}})
        if tool.registry_tool is None:  # creator_get_guide
            focus = arguments.pop("focus", None)
            if arguments or focus is not None and focus not in creator_guide.BY_ID:
                raise CreatorError({"code": "validation_error"})
            return tool_result(await self.guide(claude_token, universe_id, lang, focus, rid))
        if tool.lang:
            arguments["lang"] = lang
        data = await self._call(claude_token, tool.registry_tool, universe_id if tool.universe else None,
                                arguments, lang, rid)
        if tool.name == "creator_import_map_3d":
            data = send_command(data)
        payload = json.loads(compact_result(ToolResult(True, data)))
        return tool_result(payload if isinstance(payload, dict) else {"result": payload})

    # -- Ressources et invite MCP (guide, lot 2) ------------------------------------------------------------------------

    @staticmethod
    def resources() -> list[types.Resource]:
        return [types.Resource(name=f"guide-createur-univers-{lang}", title=creator_guide.TEXT[lang]["title"],
                               uri=f"{creator_guide.GUIDE_URI}/{lang}", mime_type="text/markdown",
                               description="Guide de création d'univers, étape par étape (le même pour tous)."
                               if lang == "fr" else "Step-by-step universe creation guide (the same for everyone).")
                for lang in creator_guide.LANGS] + [
            types.Resource(name=f"guide-cartes-3d-{lang}", title=guide_cartes3d.TITLE[lang],
                           uri=f"{guide_cartes3d.GUIDE_URI}/{lang}", mime_type="text/markdown",
                           description="Construire une carte de combat en 3D avec Blender et l'exporter avec le kit."
                           if lang == "fr" else "Build a 3D battle map with Blender and export it with the kit.")
            for lang in guide_cartes3d.LANGS] + [
            types.Resource(name="kit-cartes-3d", title="Kit d'export des cartes 3D (Blender)",
                           uri=guide_cartes3d.KIT_URI, mime_type="text/x-python",
                           description=f"Script Blender {guide_cartes3d.KIT_FILENAME}, à enregistrer tel quel.")]

    @staticmethod
    def templates() -> list[types.ResourceTemplate]:
        return [types.ResourceTemplate(name="guide-createur-univers-avancement", title="Guide et avancement d'un univers",
                                       uri_template=creator_guide.GUIDE_URI + "/{lang}/universe/{slug}",
                                       mime_type="text/markdown",
                                       description="Le guide avec l'avancement de cet univers et l'étape suivante.")]

    async def read(self, claude_token: str, uri: str, rid: str) -> str:
        static = guide_cartes3d.read(uri)
        if static is not None:
            return static[0]
        rest = uri.removeprefix(creator_guide.GUIDE_URI + "/") if uri.startswith(creator_guide.GUIDE_URI + "/") else None
        parts = rest.split("/") if rest else []
        if len(parts) == 1 and parts[0] in creator_guide.LANGS:
            return creator_guide.render(parts[0])
        if len(parts) == 3 and parts[0] in creator_guide.LANGS and parts[1] == "universe" \
                and UNIVERSE.match("universe/" + parts[2]):
            return (await self.guide(claude_token, "universe/" + parts[2], parts[0], None, rid))["guide"]
        raise CreatorError({"code": "not_found"})

    @staticmethod
    def prompt(arguments: Mapping[str, str] | None) -> types.GetPromptResult:
        arguments = dict(arguments or {})
        lang = arguments.get("lang") if arguments.get("lang") in creator_guide.LANGS else "fr"
        universe = arguments.get("universe_id")
        if universe is not None and not UNIVERSE.match(universe):
            raise CreatorError({"code": "validation_error"})
        ask = (f"Aide-moi à enrichir mon univers {universe}." if universe else "Je veux créer un univers.") if lang == "fr" \
            else (f"Help me enrich my universe {universe}." if universe else "I want to create a universe.")
        follow = (" Commence par creator_get_guide" + (f" avec universe_id={universe}" if universe else "") +
                  ", puis pose-moi les questions de l'étape suivante.") if lang == "fr" else \
            (" Start with creator_get_guide" + (f" with universe_id={universe}" if universe else "") +
             ", then ask me the questions of the next step.")
        return types.GetPromptResult(description=PROMPT.description, messages=[
            types.PromptMessage(role="user", content=types.TextContent(type="text", text=ask + follow))])
