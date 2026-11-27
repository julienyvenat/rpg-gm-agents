"""Fournisseur factice réactif : répond seul, de façon plausible et déterministe, aux agents d'un tour de jeu.

Sert à jouer et à tester de bout en bout sans clé (`LLM_PROVIDER=fake`, `GM_AGENTS_ENV=dev`) : aucun réseau, coût nul.
Jamais d'appel d'outil ; une sortie structurée est toujours valide pour le schéma demandé. L'architecte d'univers
reçoit un brouillon d'exemple complet (`world_draft`), pour tester « Nouvel univers » → génération IA sans clé. Aucune qualité narrative
visée. Les tests qui maîtrisent chaque réponse utilisent `FakeProvider` (scriptable), le banc aussi.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, Usage

MODEL = "fake-reactive"
PLAYER_TEXT = re.compile(r"<player_text>(.*?)</player_text>", re.S)
ACTOR = re.compile(r"^PLAYER (.{1,60}) \(data\):$", re.M)
INSTRUCTION = re.compile(r"<instruction>(.*?)</instruction>", re.S)
RULE_BLOCK = re.compile(r"<(target|current_recipe|unparsed|examples)>(.*?)</\1>", re.S)

NARRATIONS = (
    "{name} s'avance ; la scène retient son souffle un instant avant de reprendre son cours.",
    "Les regards se tournent vers {name}. Un silence passe, puis le murmure ambiant revient, un peu plus prudent.",
    "{name} agit sans hésiter. Une brise froide traverse les lieux, et quelque chose semble avoir changé.",
    "Le geste de {name} ne passe pas inaperçu ; au loin, une porte grince, comme une réponse discrète.",
)
QA_ANSWER = "Le MJ factice ne dispose pas de cette information : consultez la fiche du personnage ou les règles."
ARBITER_NOTE = "Aucune règle à appliquer : l'action se résout par la narration."
SHORT_TEXT = "Rien de notable : la partie continue."


def _estimate(request: LLMRequest) -> int:
    chars = sum(len(m.content or "") for m in request.messages)
    return max(1, chars // 4)


def _last_user(request: LLMRequest) -> str:
    return next((m.content or "" for m in reversed(request.messages) if m.role == "user"), "")


def _player_text(request: LLMRequest) -> str:
    for m in reversed(request.messages):
        if m.role == "user" and m.content:
            found = PLAYER_TEXT.findall(m.content)
            if found:
                return found[-1].strip()
    return ""


def _actor(request: LLMRequest) -> str:
    for m in reversed(request.messages):
        if m.role == "user" and m.content:
            found = ACTOR.findall(m.content)
            if found:
                return found[-1].strip()
    return "Le personnage"


def world_draft(request: LLMRequest) -> dict[str, Any]:
    """Brouillon d'univers factice (architecte) : le brouillon de référence du banc, complet et valide (lieux, PNJ,
    faction, lore, scénario avec actes, scènes, indices et rencontre). Le titre du lore reprend le début de la consigne
    pour distinguer les essais ; aucune autre adaptation."""
    from rpg_gm_agents.bench.architect_gold import gold

    draft = gold()
    found = INSTRUCTION.findall(_last_user(request))
    words = " ".join(found[-1].split()[:8]) if found else ""
    if words:
        draft["lore"]["title"] = {"en": words, "fr": words}
    return draft


def rule_translation(request: LLMRequest) -> dict[str, Any]:
    """Traduction factice (agent traducteur) : reprend la recette en vigueur ou proposée, sinon le premier exemple validé
    du même type, sinon une durée d'une minute pour une activité. Le texte non analysé part en note pour le MJ."""
    blocks: dict[str, Any] = {}
    for name, raw in RULE_BLOCK.findall(_last_user(request)):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = raw
    target = str(blocks.get("target", ""))
    recipe = blocks.get("current_recipe") if isinstance(blocks.get("current_recipe"), dict) else None
    if recipe is None and isinstance(blocks.get("examples"), list) and blocks["examples"]:
        recipe = blocks["examples"][0].get("recipe")
    if recipe is None:
        recipe = {"seconds": 60} if target.startswith("activity/") else {}
    unparsed = blocks.get("unparsed")
    if isinstance(unparsed, str) and unparsed:
        recipe = {**recipe, "gm_notes": {"en": unparsed[:500], "fr": unparsed[:500]}}
    return {"recipe_json": json.dumps(recipe, ensure_ascii=False),
            "rationale": "Traduction factice : recette reprise de la règle et des exemples, à relire par le gardien."}


ABILITY_ORDERS = (  # ordre déterministe selon la classe retenue, repli : force d'abord
    (("wizard", "magicien", "artificer"), ("intelligence", "constitution", "dexterity", "wisdom", "charisma", "strength")),
    (("cleric", "clerc", "druid", "druide", "ranger", "rodeur", "rôdeur", "monk", "moine"),
     ("wisdom", "dexterity", "constitution", "strength", "intelligence", "charisma")),
    (("rogue", "roublard"), ("dexterity", "constitution", "wisdom", "charisma", "intelligence", "strength")),
    (("bard", "barde", "sorcerer", "ensorceleur", "warlock", "occultiste", "paladin"),
     ("charisma", "constitution", "dexterity", "wisdom", "strength", "intelligence")),
)
DEFAULT_ORDER = ("strength", "constitution", "dexterity", "wisdom", "charisma", "intelligence")


def _pick(rows: list, text: str) -> str:
    """Référence d'un catalogue : la première dont le libellé ou le slug figure dans la description, sinon une
    référence choisie par une empreinte stable de la description (jamais aléatoire)."""
    refs = [r for r in rows if isinstance(r, dict) and isinstance(r.get("ref"), str)]
    for r in refs:
        words = {str(r.get("label") or "").lower(), r["ref"].split("/", 1)[-1].replace("-", " ").lower()}
        if any(w and re.search(r"\b" + re.escape(w) + r"\b", text) for w in words):
            return r["ref"]
    return refs[sum(map(ord, text)) % len(refs)]["ref"] if refs else ""


def character_proposal(request: LLMRequest) -> dict[str, Any]:
    """Proposition de personnage factice (« Décris ton personnage ») : classe, espèce et historique pris dans le
    catalogue reçu, six caractéristiques distinctes. Textes génériques dans la langue demandée."""
    try:
        data = json.loads(_last_user(request))
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    text = " ".join(str(data.get("description") or "").lower().split())
    picks = {key: _pick(data.get(rows) or [], text) for key, rows in
             (("class_ref", "classes"), ("species_ref", "species"), ("background_ref", "backgrounds"))}
    order = next((o for words, o in ABILITY_ORDERS if any(w in picks["class_ref"] for w in words)), DEFAULT_ORDER)
    fr = data.get("lang") != "en"
    return {"name": "Aventurier" if fr else "Adventurer",
            "description": (str(data.get("description") or "").strip()[:4000] or ("Un aventurier." if fr else "An adventurer.")),
            **picks, "ability_priorities": list(order),
            "explanation": ("Proposition factice : choix pris dans le catalogue d'après la description." if fr
                            else "Fake proposal: choices taken from the catalogue based on the description."),
            "limitations": ""}


def minimal_instance(schema: dict[str, Any]) -> Any:
    """Instance minimale valide d'un JSON Schema (pydantic) : champs requis seulement, premier enum, `null` si permis,
    `$ref` locaux résolus. Les références récursives sont coupées par `null`/vide quand le schéma le permet."""
    defs = {**schema.get("$defs", {}), **schema.get("definitions", {})}

    def build(node: Any, stack: tuple[str, ...]) -> Any:
        if not isinstance(node, dict):
            return None
        ref = node.get("$ref")
        if isinstance(ref, str):
            name = ref.rsplit("/", 1)[-1]
            if name in stack or name not in defs:
                return None
            return build(defs[name], stack + (name,))
        if "const" in node:
            return node["const"]
        if node.get("enum"):
            return node["enum"][0]
        for key in ("anyOf", "oneOf"):
            options = node.get(key)
            if isinstance(options, list) and options:
                if any(isinstance(o, dict) and o.get("type") == "null" for o in options):
                    return None
                return build(options[0], stack)
        if isinstance(node.get("allOf"), list) and node["allOf"]:
            return build(node["allOf"][0], stack)
        kind = node.get("type")
        if isinstance(kind, list):
            if "null" in kind:
                return None
            kind = kind[0] if kind else None
        if kind == "object" or "properties" in node:
            props = node.get("properties", {})
            return {k: build(props.get(k, {}), stack) for k in node.get("required", [])}
        if kind == "array":
            item = node.get("items", {})
            return [build(item, stack) for _ in range(int(node.get("minItems", 0)))]
        if kind == "string":
            return "fake".ljust(int(node.get("minLength", 0)), "x")
        if kind in ("integer", "number"):
            low = node["minimum"] if "minimum" in node else node.get("exclusiveMinimum", -1) + 1
            return int(low) if kind == "integer" else float(low)
        if kind == "boolean":
            return False
        return None

    return build(schema, ())


class ReactiveFakeProvider:
    """Fournisseur factice sans script. Rôles reconnus par `request.role` et le titre du schéma (classe pydantic) :

    - routeur (`PlayerIntent`) : `roleplay`/`dialogue`, ou `system`/`question` si le texte joueur contient « ? » ;
    - arbitre : texte sans outil, puis `ArbiterOutput` non mécanique (aucun jet, règle ni effet ; pas de refus) ;
    - monteur de scène (`SceneDecision`) : `ignore` ; narrateur avec outils : narration FR en rotation ;
    - traducteur de règles (`RuleTranslation`) : recette en vigueur ou premier exemple, voir `rule_translation` ;
    - proposition de personnage (`Proposal`) : références du catalogue reçu, voir `character_proposal` ;
    - autre schéma : instance minimale valide ; ni outils ni schéma (résumés…) : texte court non vide.
    Déterministe : seule la rotation des narrations dépend d'un compteur. `requests` garde les requêtes reçues.
    """

    name = "fake"  # LLMClient : prix nul pour le fournisseur factice

    def __init__(self, *, delay: float = 0.0):
        self.delay = delay
        self.requests: list[LLMRequest] = []
        self._narrations = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        await asyncio.sleep(self.delay)
        if request.response_schema is not None:
            content = json.dumps(self._structured(request), ensure_ascii=False)
        elif request.tools:
            content = self._text_with_tools(request)
        else:
            content = SHORT_TEXT
        return LLMResponse(content=content, usage=Usage(_estimate(request), max(1, len(content) // 4)), model=MODEL)

    def _structured(self, request: LLMRequest) -> Any:
        schema = request.response_schema or {}
        title = schema.get("title")
        if title == "PlayerIntent":
            text = _player_text(request) or _last_user(request)
            question = "?" in text
            return {"intent": "system" if question else "roleplay",
                    "summary": (text[:200] or "Le joueur poursuit la scène."),
                    "target": None, "action_type": "question" if question else "dialogue"}
        if title == "ArbiterOutput":
            return {"action_type": "other", "mechanical": False, "success": None, "summary": ARBITER_NOTE,
                    "roll_ids": [], "rule_refs": [], "effects": [], "refusal": None}
        if title == "SceneDecision":
            return {"decision": "ignore", "reason": "Pas de nouveau moment visuel."}
        if title == "ImagePrompt":
            return {"prompt": "A dim fantasy tavern lit by candles, quiet mood, wide shot", "style_id": None}
        if title == "WorldDraft":
            return world_draft(request)
        if title == "RuleTranslation":
            return rule_translation(request)
        if title == "Proposal":
            return character_proposal(request)
        if title == "SceneSuggestion":
            return {"ambiance": "Lumière tamisée, crépitement du feu, odeur de bois humide ; tempo lent.",
                    "gm_tip": "Laissez un silence avant de faire parler le premier PNJ.", "image_worthy": False,
                    "image_prompt": None}
        return minimal_instance(schema)

    def _text_with_tools(self, request: LLMRequest) -> str:
        if request.role == "arbiter":
            return ARBITER_NOTE
        system = next((m.content or "" for m in request.messages if m.role == "system"), "")
        if "QUESTION HORS PERSONNAGE" in system:
            return QA_ANSWER
        variant = NARRATIONS[self._narrations % len(NARRATIONS)]
        self._narrations += 1
        return variant.format(name=_actor(request))
