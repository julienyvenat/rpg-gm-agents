"""Monde factice (rules SRD minimal + characters en mémoire) pour les tests, le harnais `play --fake` et le banc."""
from __future__ import annotations

import copy
import uuid
from typing import Any

from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import ToolCall
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.testing.rules_modules import MODULES

EDITION = "dnd5e-srd-5.2.1"
LICENSE = {"license": "CC-BY-4.0", "attribution": "SRD 5.2.1 © Wizards of the Coast, CC-BY-4.0"}
ENTITIES = {
    "equipment/longsword": {"name": {"en": "Longsword", "fr": "Épée longue"}, "damage": "1d8 slashing"},
    "equipment/longbow": {"name": {"en": "Longbow", "fr": "Arc long"}, "damage": "1d8 piercing"},
    "spell/fireball": {"name": {"en": "Fireball", "fr": "Boule de feu"}, "level": 3,
                       "text": "8d6 fire damage, Dexterity save for half"},
    "spell/hold-person": {"name": {"en": "Hold Person", "fr": "Immobilisation de personne"}, "level": 2,
                          "concentration": True},
    "spell/cure-wounds": {"name": {"en": "Cure Wounds", "fr": "Soins"}, "level": 1, "text": "2d8 + spellcasting ability modifier HP"},
    "condition/poisoned": {"name": {"en": "Poisoned", "fr": "Empoisonné"}},
    "condition/petrified": {"name": {"en": "Petrified", "fr": "Pétrifié"}},
    "monster/goblin": {"name": {"en": "Goblin", "fr": "Gobelin"}, "ac": 15, "hp": 7},
    "monster/bandit": {"name": {"en": "Bandit", "fr": "Bandit"}, "ac": 12, "hp": 11},
    "spell/magic-missile": {"name": {"en": "Magic Missile", "fr": "Projectile magique"}, "level": 1,
                            "text": "Three darts of force, 1d4+1 each, no attack roll"},
    "condition/prone": {"name": {"en": "Prone", "fr": "À terre"}},
    # options de création (prêts-à-jouer de l'architecte)
    **{f"{kind}/{slug}": {"name": {"en": en, "fr": fr}} for kind, slug, en, fr in (
        ("class", "fighter", "Fighter", "Guerrier"), ("class", "wizard", "Wizard", "Magicien"), ("class", "rogue", "Rogue", "Roublard"),
        ("class", "cleric", "Cleric", "Clerc"), ("species", "human", "Human", "Humain"), ("species", "dwarf", "Dwarf", "Nain"),
        ("species", "elf", "Elf", "Elfe"), ("species", "halfling", "Halfling", "Halfelin"),
        ("background", "soldier", "Soldier", "Soldat"), ("background", "sage", "Sage", "Sage"),
        ("background", "criminal", "Criminal", "Criminel"), ("background", "acolyte", "Acolyte", "Acolyte"))},
}
CATALOG_CONDITIONS = {"condition/poisoned", "condition/blinded", "condition/petrified"}
SECTIONS = {"spells/casting-spells": "Concentration: a Constitution saving throw, DC 10 or half the damage taken.",
            "playing-the-game/d20-tests": "d20 Test: roll d20 + modifiers vs DC or AC; Advantage/Disadvantage.",
            "playing-the-game/d20-tests/ability-checks": "Typical Difficulty Classes: Very easy 5, Easy 10, Medium 15, Hard 20, "
                                                         "Very hard 25, Nearly impossible 30."}


def rules_handler(tool: str, args: dict[str, Any], token: str | None):
    if tool == "get_entity":
        key = args["type"] + "/" + args["slug_or_name"].lower().replace(" ", "-")
        if key in ENTITIES:
            return {"data": {"id": key, **ENTITIES[key]}, "lang": args.get("lang"), "edition_id": args.get("edition"),
                    **LICENSE}
        return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
    if tool == "get_section":
        sid = args["section_id"]
        if sid in SECTIONS:
            return {"data": {"id": sid, "text_md": SECTIONS[sid]}, **LICENSE}
        return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
    if tool == "search_rules":
        hits = [{"id": k, "excerpt": v["name"]["en"]} for k, v in ENTITIES.items()
                if args["query"].lower() in v["name"]["en"].lower()]
        return {"items": hits, "total": len(hits), **LICENSE}
    if tool == "get_rules_module":  # facettes recopiées des modules de rpg-rules (édition de la partie)
        facet = MODULES.get(args.get("edition") or EDITION, {}).get(str(args.get("facet")))
        return copy.deepcopy(facet) if facet else ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
    if tool in ("get_character_mechanics", "list_entity_types", "list_editions", "query_entities"):
        return {"data": {}, "items": [], **LICENSE}
    return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")


class FakeCharacters:
    """characters en mémoire : version incrémentée à chaque opération d'état, receipts idempotents."""

    def __init__(self, campaign_ref: str = "campaign/demo"):
        self.campaign_ref = campaign_ref  # campagne des fiches créées par add_pc (le hub génère « campaign/<uuid> »)
        self.sheets: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.conflicts_to_inject = 0
        self.ops: list[tuple[str, dict]] = []

    def add_pc(self, name="Elarion", hp=20, ac=15, mods=None, slots=None, state=True, campaign_ref: str | None = None) -> str:
        campaign_ref = campaign_ref or self.campaign_ref
        ident = str(uuid.uuid4())
        self.sheets[ident] = {"id": f"character/{ident}", "name": name, "campaign_ref": campaign_ref, "version": 2 if state else 1,
                              "data": {"class": "wizard", "level": 5},
                              "derived": {"armor_class": ac, "hp_max": hp, "proficiency_bonus": 3,
                                          "ability_modifiers": mods or {"str": 0, "dex": 2, "con": 2, "int": 4, "wis": 1,
                                                                        "cha": 0}, "spell_save_dc": 15, "spell_attack": 7},
                              "state": ({"hp_current": hp, "spell_slots": slots or {"1": 4, "2": 3, "3": 2},
                                         "conditions": []} if state else {})}
        return ident

    def handler(self, tool: str, args: dict[str, Any], token: str | None):
        ident = args.get("ident")
        sheet = self.sheets.get(ident)
        if sheet is None:
            return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
        if tool == 'get_character_authority':
            return {key:copy.deepcopy(sheet[key]) for key in ('id','owner_sub','campaign_ref','edition_id','universe_ref','name','version') if key in sheet}
        if tool == "get_character":
            return copy.deepcopy(sheet)
        self.ops.append((tool, dict(args)))
        op = args["operation_id"]
        if op in self.receipts:
            return self.receipts[op]  # même UUID : receipt restitué, aucun double effet
        if self.conflicts_to_inject > 0:
            self.conflicts_to_inject -= 1
            sheet["version"] += 1  # quelqu'un d'autre a modifié la fiche entre-temps
            return ToolResult(False, {"error": {"code": "version_conflict"}}, "version_conflict")
        if args["expected_version"] != sheet["version"]:
            return ToolResult(False, {"error": {"code": "version_conflict"}}, "version_conflict")
        st = sheet["state"]
        if tool == "apply_damage":
            st["hp_current"] = max(0, st["hp_current"] - args["amount"])
        elif tool == "heal":
            st["hp_current"] = min(sheet["derived"]["hp_max"], st["hp_current"] + args["amount"])
        elif tool == "spend_slot":
            lvl = str(args["level"])
            if st["spell_slots"].get(lvl, 0) < 1:
                return ToolResult(False, {"error": {"code": "validation_error"}}, "validation_error")
            st["spell_slots"][lvl] -= 1
        elif tool == "add_condition":
            if args["ref"] not in CATALOG_CONDITIONS:  # clés du catalogue characters : condition/<slug>, sans « rules: »
                return ToolResult(False, {"error": {"code": "validation_error"}}, "validation_error")
            st["conditions"].append(args["ref"])
        sheet["version"] += 1
        out = {"id": sheet["id"], "version": sheet["version"], "state": copy.deepcopy(st), "receipt": op}
        self.receipts[op] = out
        return out


class World:
    def __init__(self, campaign_ref: str = "campaign/demo"):
        self.campaign_ref = campaign_ref
        self.characters = FakeCharacters(campaign_ref)
        self.rules = CallableBackend(rules_handler)
        self.chars = CallableBackend(self.characters.handler)
        self.codex = CallableBackend(lambda t, a, k: {"items": [], "total": 0})
        self.jobs: dict[str, dict[str, Any]] = {}
        self.media = CallableBackend(self._media)
        self.registry = ToolRegistry({"rules": self.rules, "characters": self.chars, "codex": self.codex,
                                      "media": self.media},
                                     StaticTokenProvider({"rpg-rules": "T", "rpg-characters": "T", "rpg-codex": "T",
                                                          "rpg-codex:player": "TP", "rpg-media": "T"}),
                                     enable_planned=True)

    def _media(self, tool: str, args: dict[str, Any], token: str | None):
        """rpg-media factice : jobs en mémoire, styles, statut avançable par les tests (`world.jobs[id]['status']`)."""
        if tool == "list_styles":
            return {"items": [{"id": "dark-fantasy", "version": 1}, {"id": "watercolor", "version": 1}], "total": 2}
        if tool in ("generate_image", "generate_speech"):
            job = {"id": "job/" + str(uuid.uuid4()), "status": "queued", "asset_ids": [], "error_code": None, "kind": tool}
            self.jobs[job["id"]] = job  # comme rpg-media : l'id d'un job porte le préfixe « job/ »
            return dict(job)
        if tool == "get_job":
            try:
                ident = str(uuid.UUID(args["ident"]))  # le MCP exige un UUID nu (pas de préfixe)
            except (ValueError, TypeError):
                return ToolResult(False, {"error": {"code": "validation_error"}}, "validation_error")
            job = self.jobs.get("job/" + ident)
            return dict(job) if job else ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
        return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")

    def ctx(self, *pcs: str, view="player", turn_id="turn-1", **kw) -> CallContext:
        return CallContext(view=view, session_id="sess-1", turn_id=turn_id, campaign_ref=self.campaign_ref,
                           universe_ref="codex:universe/aria", edition_id=EDITION, lang="en",
                           character_ids=frozenset(pcs), **kw)


def calls(*items):
    """Aide : élément de script FakeProvider = plusieurs appels d'outils dans un même tour de modèle."""
    return {"tool_calls": [{"tool": n, "arguments": a} for n, a in items]}
