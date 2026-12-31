"""Fournisseur factice réactif : répond seul, de façon plausible et déterministe, aux agents d'un tour de jeu.

Sert à jouer et à tester de bout en bout sans clé (`LLM_PROVIDER=fake`, `GM_AGENTS_ENV=dev`) : aucun réseau, coût nul.
Un seul appel d'outil, scripté : quand les faits du tour portent `return_to_scenario` (délai hors scénario écoulé,
préparation du scénario, PS-16), le narrateur appelle `return_to_scenario` puis narre l'événement qui ramène au scénario.
Une sortie structurée est toujours valide pour le schéma demandé. Le narrateur raconte en fiction
l'issue des jets cachés du MJ présents dans les faits du tour (`hidden_outcomes`, `hidden_requests`), sans difficulté. L'architecte d'univers
reçoit un brouillon d'exemple complet (`world_draft`), pour tester « Nouvel univers » → génération IA sans clé. Aucune qualité narrative
visée. Les tests qui maîtrisent chaque réponse utilisent `FakeProvider` (scriptable), le banc aussi.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, ToolCall, Usage

MODEL = "fake-reactive"
PLAYER_TEXT = re.compile(r"<player_text>(.*?)</player_text>", re.S)
ACTOR = re.compile(r"^PLAYER (.{1,60}) \(data\):$", re.M)
INSTRUCTION = re.compile(r"<instruction>(.*?)</instruction>", re.S)
RULE_BLOCK = re.compile(r"<(target|current_recipe|unparsed|examples)>(.*?)</\1>", re.S)
PREP_BLOCK = re.compile(r"<(world|scenario|scene|location|npcs|encounters|requested)>(.*?)</\1>", re.S)

NARRATIONS = (
    "{name} s'avance ; la scène retient son souffle un instant avant de reprendre son cours.",
    "Les regards se tournent vers {name}. Un silence passe, puis le murmure ambiant revient, un peu plus prudent.",
    "{name} agit sans hésiter. Une brise froide traverse les lieux, et quelque chose semble avoir changé.",
    "Le geste de {name} ne passe pas inaperçu ; au loin, une porte grince, comme une réponse discrète.",
)
SCENE = {"fr": "Autour d'eux, {title} garde le silence.", "en": "Around them, {title} stays silent."}
QA_ANSWER = "Le MJ factice ne dispose pas de cette information : consultez la fiche du personnage ou les règles."
ARBITER_NOTE = "Aucune règle à appliquer : l'action se résout par la narration."
SHORT_TEXT = "Rien de notable : la partie continue."
FACTS = re.compile(r"^FACTS OF THIS TURN \(authoritative\):\n(.*)$", re.M)
LANG = re.compile(r"réponds en (\w+)|Answer in (\w+)", re.I)
# Issues des jets cachés, en fiction : ni difficulté, ni « réussite » / « échec » (IA-3).
HIDDEN = {
    "fr": {"check": {"success": "{who} remarque ce qui devait l'être : un détail trahit ce que cache la scène.",
                     "failure": "{who} ne remarque rien d'inhabituel, et la scène garde ses secrets."},
           "secret": {"success": "Rien ne semble bouger ; pourtant, quelque part, quelque chose a changé.",
                      "failure": "Un bruit ténu traverse les lieux, comme si quelqu'un avait trahi sa présence."},
           "group": {"success": "Ensemble, {who} se couvrent les uns les autres et passent sans encombre.",
                     "failure": "Malgré les efforts de {who}, le groupe se trahit et la situation leur échappe."},
           "gm_decides": "{who} retient son souffle : la suite reste en suspens.",
           "request": "C'est au tour de {who} de lancer les dés.", "and": " et "},
    "en": {"check": {"success": "{who} notices what matters: a detail betrays what the scene was hiding.",
                     "failure": "{who} notices nothing unusual, and the scene keeps its secrets."},
           "secret": {"success": "Nothing seems to move; yet somewhere, something has changed.",
                      "failure": "A faint sound crosses the room, as if someone had betrayed their presence."},
           "group": {"success": "Together, {who} cover one another and get through unnoticed.",
                     "failure": "Despite the efforts of {who}, the group gives itself away and things slip from their grasp."},
           "gm_decides": "{who} holds their breath: what follows remains uncertain.",
           "request": "It is {who}'s turn to roll the dice.", "and": " and "},
}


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


def _facts(request: LLMRequest) -> dict[str, Any]:
    found = FACTS.findall(_last_user(request))
    try:
        value = json.loads(found[-1]) if found else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _lang(request: LLMRequest) -> str:
    system = next((m.content or "" for m in request.messages if m.role == "system"), "")
    found = LANG.search(system)
    lang = (found.group(1) or found.group(2) or "").lower() if found else ""
    return "en" if lang.startswith("en") else "fr"


def hidden_narration(request: LLMRequest) -> str:
    """Une phrase de fiction par issue de jet caché, puis l'invitation des joueurs attendus ; vide sans jet caché."""
    facts, words = _facts(request), HIDDEN[_lang(request)]
    lines = []
    for item in facts.get("hidden_outcomes") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind") if item.get("kind") in ("check", "secret", "group") else "secret"
        outcome = item.get("gm_outcome")
        if kind == "group":
            who = words["and"].join(str(m.get("character")) for m in item.get("members") or [] if isinstance(m, dict))
        else:
            who = str(item.get("character") or _actor(request))
        template = words[kind].get(outcome) if outcome in ("success", "failure") else words["gm_decides"]
        lines.append(template.format(who=who or _actor(request)))
    for item in facts.get("hidden_requests") or []:
        if isinstance(item, dict):
            lines.append(words["request"].format(who=item.get("character") or _actor(request)))
    return " ".join(lines)


RETURN = {"fr": "Soudain, un événement ramène {name} et ses compagnons vers {title} : le fil de l'histoire reprend.",
          "en": "Suddenly, an event draws {name} and their companions back to {title}: the story picks up its thread."}


def scenario_return(request: LLMRequest) -> ToolCall | None:
    """Délai hors scénario écoulé (faits du code) : un appel à `return_to_scenario`, une seule fois par tour."""
    due = _facts(request).get("return_to_scenario")
    if not isinstance(due, dict) or not due.get("due") or "return_to_scenario" not in {t.name for t in request.tools}:
        return None
    if any(m.role == "tool" and m.name == "return_to_scenario" for m in request.messages):
        return None
    return ToolCall("fake-return", "return_to_scenario", {"scene_id": due["scene_id"]} if due.get("scene_id") else {})


NOTEBOOK_WORDS = ("carnet", "notebook")
NOTEBOOK = {"fr": "{name} se souvient de ce que le groupe a noté dans son carnet : {titles}.",
            "en": "{name} recalls what the party wrote in its notebook: {titles}."}


def group_notebook_read(request: LLMRequest) -> ToolCall | None:
    """Le joueur évoque le carnet (démo de recette, CDC Carnet du joueur, CJ-12) : un appel à `read_group_notebook`,
    une seule fois par tour ; la campagne est imposée par le code."""
    if "read_group_notebook" not in {t.name for t in request.tools}:
        return None
    if not any(word in _player_text(request).casefold() for word in NOTEBOOK_WORDS):
        return None
    if any(m.role == "tool" and m.name == "read_group_notebook" for m in request.messages):
        return None
    return ToolCall("fake-notebook", "read_group_notebook", {})


PLAN_WORDS = re.compile(r"\bplans?\b", re.I)
PLAN = {"fr": "{name} suit le plan épinglé sur la carte par {author} : {shape}.",
        "en": "{name} follows the plan pinned on the map by {author}: {shape}."}
PLAN_SHAPES = {"fr": {"arrow": "une flèche", "line": "un trait", "circle": "un cercle", "freehand": "un tracé"},
               "en": {"arrow": "an arrow", "line": "a line", "circle": "a circle", "freehand": "a sketch"}}


def pinned_plan(request: LLMRequest) -> dict[str, Any] | None:
    """Dernier dessin épinglé reçu de `pinned_drawings` (le plan le plus récent, dict), None sans plan lu ou sans dessin."""
    out = next((m.content for m in reversed(request.messages) if m.role == "tool" and m.name == "pinned_drawings"), None)
    try:
        data = json.loads(out or "")
    except ValueError:
        return None
    items = data.get("items") if isinstance(data, dict) else None
    return next((i for i in reversed(items or []) if isinstance(i, dict)), None)


def plan_read(request: LLMRequest) -> ToolCall | None:
    """Le joueur évoque le plan (démo de recette, CDC Dessin et pointeur, DP-10 et DP-11) : `pinned_drawings`, puis
    `point_on_map` sur le dernier point du dernier dessin épinglé (là où mène la flèche), une seule fois chacun par tour."""
    tools, done = {t.name for t in request.tools}, {m.name for m in request.messages if m.role == "tool"}
    if "pinned_drawings" not in tools or not PLAN_WORDS.search(_player_text(request)):
        return None
    if "pinned_drawings" not in done:
        return ToolCall("fake-plan", "pinned_drawings", {})
    plan = pinned_plan(request)
    points = plan.get("points") if plan else None
    last = points[-1] if isinstance(points, list) and points and isinstance(points[-1], dict) else None
    if "point_on_map" not in tools or "point_on_map" in done or last is None:
        return None
    return ToolCall("fake-point", "point_on_map", {"x": last.get("x"), "y": last.get("y")})


def plan_citation(request: LLMRequest) -> str:
    """Le plan lu, cité avec son auteur (nom du pion de son personnage) et sa forme ; vide sans plan."""
    plan = pinned_plan(request)
    if not plan:
        return ""
    author: dict[str, Any] = plan["author"] if isinstance(plan.get("author"), dict) else {}
    lang = _lang(request)
    name = author.get("name")  # nom du pion, bilingue à la table : la langue du tour, sinon l'autre
    if isinstance(name, dict):
        name = name.get(lang) or next((v for v in name.values() if isinstance(v, str) and v), None)
    name = name or ("un joueur" if lang == "fr" else "a player")
    shape = PLAN_SHAPES[lang].get(str(plan.get("shape")), PLAN_SHAPES[lang]["freehand"])
    return PLAN[lang].format(name=_actor(request), author=str(name)[:60], shape=shape)


LISTEN_WORDS = ("tend l'oreille", "tends l'oreille", "listen closely")
MODULE_REF = "rules:module/resolution"  # échelle des difficultés du module de la partie, quel que soit le système
ARBITER_ACTOR = re.compile(r"Acting character \(UUID ([0-9a-fA-F-]{36})\)")
ARBITER_ACTION = re.compile(r"^Player action: (.*)$", re.M)


def _listening(text: str) -> bool:
    return any(word in text.casefold().replace("’", "'") for word in LISTEN_WORDS)


def perception_request(request: LLMRequest) -> ToolCall | None:
    """Le joueur tend l'oreille (démo de recette, CDC Jets en un clic, JU-2) : l'arbitre lit l'échelle des difficultés du
    module de la partie (SR-3), puis demande au personnage la Perception de sa fiche (`hidden_roll` requested + check), une
    seule fois par tour."""
    if not {"get_rules_module", "hidden_roll"} <= {t.name for t in request.tools}:
        return None
    prompt = _last_user(request)
    actor, action = ARBITER_ACTOR.search(prompt), ARBITER_ACTION.search(prompt)
    if actor is None or action is None or not _listening(action.group(1)):
        return None
    done = {m.name for m in request.messages if m.role == "tool"}
    if "get_rules_module" not in done:
        return ToolCall("fake-dc", "get_rules_module", {"facet": "resolution"})
    if "hidden_roll" in done:
        return None
    return ToolCall("fake-perception", "hidden_roll", {
        "kind": "requested", "character_id": actor.group(1), "check": "skill/perception", "label": "Perception",
        "difficulty": 12, "rule_ref": MODULE_REF, "reason": "Le personnage tend l'oreille."})


SEARCH_WORDS = ("fouille", "i search")
SEARCH_DC = 15  # présent dans l'échelle des difficultés de la 5e (Moyen) et de Starfinder (Qualifié)
SEARCH_REASON = "Fouille"


def _searching(text: str) -> bool:
    return any(word in text.casefold() for word in SEARCH_WORDS)


def _tool_data(request: LLMRequest, name: str) -> dict[str, Any] | None:
    out = next((m.content for m in reversed(request.messages) if m.role == "tool" and m.name == name), None)
    try:
        data = json.loads(out or "")
    except ValueError:
        return None
    return data if isinstance(data, dict) and "error" not in data else None


def search_check(request: LLMRequest) -> ToolCall | None:
    """Le joueur fouille (Systèmes de règles multiples, SR-3) : l'arbitre lit le module de la partie, puis lance le dé de test
    dans le seul mode normal ; sa sortie donne le degré de réussite du module (`search_outcome`)."""
    if not {"get_rules_module", "roll_dice"} <= {t.name for t in request.tools}:
        return None
    action = ARBITER_ACTION.search(_last_user(request))
    if action is None or not _searching(action.group(1)):
        return None
    done = {m.name for m in request.messages if m.role == "tool"}
    if "get_rules_module" not in done:
        return ToolCall("fake-module", "get_rules_module", {"facet": "resolution"})
    if "roll_dice" in done:
        return None
    dice = (((_tool_data(request, "get_rules_module") or {}).get("data") or {}).get("data") or {}).get("kernel", {}).get("dice")
    faces = (dice or {}).get("faces", 20)
    return ToolCall("fake-search", "roll_dice", {"expression": f"1d{faces}+5", "reason": SEARCH_REASON})


def search_outcome(request: LLMRequest) -> dict[str, Any] | None:
    """Degré d'un test contre SEARCH_DC selon le noyau du module lu : réussite, marge critique, résultats naturels."""
    module, rolled = _tool_data(request, "get_rules_module"), _tool_data(request, "roll_dice")
    data = ((module or {}).get("data") or {}).get("data") or {}
    kernel = data.get("kernel") or {}
    degrees = kernel.get("degrees") or ["failure", "success"]
    if not rolled or "total" not in rolled or not {"failure", "success"} <= set(degrees):
        return None
    total = rolled["total"]
    index = degrees.index("success" if total >= SEARCH_DC else "failure")
    margin = kernel.get("critical_margin")
    if margin and (total >= SEARCH_DC + margin or total <= SEARCH_DC - margin):
        index += 1 if total >= SEARCH_DC else -1
    natural = ((kernel.get("natural_results") or {}).get("ability_check") or {}).get(str(rolled.get("natural")))
    index += {"degree_up": 1, "degree_down": -1}.get(str(natural), 0)
    degree = degrees[max(0, min(len(degrees) - 1, index))]
    labels = data.get("labels") or {}
    return {"action_type": "check", "mechanical": True, "success": degrees.index(degree) >= degrees.index("success"),
            "degree": degree if len(degrees) > 2 else None,
            "summary": f"Fouille : {total} contre {SEARCH_DC}, {labels.get(degree, degree)}.",
            "roll_ids": [rolled.get("roll_id")], "rule_refs": [MODULE_REF], "effects": [], "refusal": None}


def group_notebook_citation(request: LLMRequest) -> str:
    """Titres du carnet de groupe reçu de l'outil (trois au plus), cités entre guillemets ; vide sans entrée."""
    out = next((m.content for m in reversed(request.messages) if m.role == "tool" and m.name == "read_group_notebook"), None)
    try:
        data = json.loads(out or "")
    except ValueError:
        return ""
    entries = data.get("entries") if isinstance(data, dict) else None
    titles = [e["title"] for e in entries or [] if isinstance(e, dict) and isinstance(e.get("title"), str) and e["title"]]
    if not titles:
        return ""
    quoted = ", ".join(f"« {t} »" if _lang(request) == "fr" else f"“{t}”" for t in titles[:3])
    return NOTEBOOK[_lang(request)].format(name=_actor(request), titles=quoted)


def narration(request: LLMRequest, index: int = 0) -> str:
    """Narration factice : les issues des jets cachés en fiction, une phrase d'ambiance (banc : élément de script), puis le
    titre de la scène en cours du scénario s'il y en a une."""
    hidden = hidden_narration(request)
    text = (hidden + " " if hidden else "") + NARRATIONS[index % len(NARRATIONS)].format(name=_actor(request))
    scenario = _facts(request).get("scenario")
    current = scenario.get("current_scene") if isinstance(scenario, dict) else None
    scene = current.get("title") if isinstance(current, dict) else None
    if isinstance(scene, str) and scene.strip():  # le lieu de la scène en cours, comme l'écrirait un MJ (démo de recette)
        text += " " + SCENE[_lang(request)].format(title=scene.strip()[:80])
    return text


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


def level_up_suggestion(request: LLMRequest) -> dict[str, Any]:
    """Suggestion factice de montée de niveau : pour chaque champ, les options dont le libellé ou le slug figure dans
    la question, complétées par les premières options ; seulement des options reçues. Les nombres ne sont pas suggérés."""
    try:
        data = json.loads(_last_user(request))
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    text = " ".join(str(data.get("question") or "").lower().split())
    words = set(re.findall(r"\w+", text))
    picks = []
    for field in data.get("fields") or []:
        if not isinstance(field, dict) or field.get("kind") not in ("select", "multiple"):
            continue
        refs = [o["ref"] for o in field.get("options") or [] if isinstance(o, dict) and isinstance(o.get("ref"), str)]
        labels = {o["ref"]: str(o.get("label") or "").lower() for o in field.get("options") or [] if isinstance(o, dict)}

        def cited(ref: str) -> bool:
            slug = set(ref.split("/")[-1].split("-"))
            return bool(slug & words) or any(w in text for w in labels.get(ref, "").split() if len(w) > 3)
        ordered = [r for r in refs if cited(r)] + [r for r in refs if not cited(r)]
        if not ordered:
            continue
        if field["kind"] == "select":
            picks.append({"field": field["name"], "value": ordered[0]})
        elif isinstance(field.get("count"), int) and field["count"] <= len(ordered):
            picks.append({"field": field["name"], "value": ordered[:field["count"]]})
    fr = data.get("lang") != "en"
    return {"picks": picks,
            "explanation": ("Suggestion factice : choix pris parmi ceux du moteur de règles, d'après la question." if fr
                            else "Fake suggestion: choices taken from the rules engine's options, based on the question.")}


def _label(value: Any, lang: str = "fr") -> str:
    if isinstance(value, dict):
        return str(value.get(lang) or value.get("fr") or value.get("en") or "")
    return str(value or "")


def _words(value: Any, count: int) -> str:
    return " ".join(_label(value).split()[:count])


def scene_preparation(request: LLMRequest) -> dict[str, Any]:
    """Préparation factice d'une scène (agent de préparation) : seulement les parties de `<requested>`, construites à
    partir des noms et des premiers mots de la scène, du lieu et des PNJ. Une entrée modifiée change donc la sortie."""
    blocks: dict[str, Any] = {}
    for name, raw in PREP_BLOCK.findall(_last_user(request)):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = None
    wanted = blocks.get("requested") if isinstance(blocks.get("requested"), dict) else {}
    scene = blocks.get("scene") if isinstance(blocks.get("scene"), dict) else {}
    place = blocks.get("location") if isinstance(blocks.get("location"), dict) else {}
    world = blocks.get("world") if isinstance(blocks.get("world"), dict) else {}
    npcs = {n.get("id"): n for n in blocks.get("npcs") or [] if isinstance(n, dict)}
    where = _label(place.get("name")) or _label(world.get("name")) or "ce lieu"
    title = _label(scene.get("name")) or where
    out: dict[str, Any] = {"narration": None, "image_prompt": None, "music_mood": None, "music_query": None,
                           "npc_lines": [], "waiting_texts": []}
    if wanted.get("narration"):
        out["narration"] = f"{title}. Vous arrivez : {where}. {_words(scene.get('body'), 30)} {_words(place.get('body'), 20)}".strip()
    if wanted.get("image_prompt"):
        out["image_prompt"] = f"Wide shot of {where}, {title}, cinematic fantasy lighting, no text"
    if wanted.get("music"):
        out["music_mood"] = f"Ambiance de {where}"
        out["music_query"] = f"{where} ambience"[:200]
        out["music_ambiance"] = "mystere"
    for item in wanted.get("npc_lines") or []:
        npc = npcs.get(item.get("npc_id"), {})
        name = _label(npc.get("name")) or "Le PNJ"
        out["npc_lines"].append({"npc_id": item.get("npc_id"), "lines": [
            f"{name} ({index + 1}) : « {_words(npc.get('body'), 12) or 'Bienvenue'}. »" for index in range(int(item.get("count", 0)))]})
    count = wanted.get("waiting_texts") or 0
    out["waiting_texts"] = [f"{where} : un instant passe ({index + 1})." for index in range(int(count))]
    # Butin (lot 2) : un titre et un objet par source demandée, une pièce d'or par créature de la rencontre.
    encounters = {e.get("id"): e for e in blocks.get("encounters") or [] if isinstance(e, dict)}
    out["loot"] = []
    for item in wanted.get("loot") or []:
        source = item.get("source") if isinstance(item, dict) else None
        found = encounters.get(source) or {}
        creatures = sum(int(c.get("count", 1)) for c in found.get("creatures") or [] if isinstance(c, dict))
        out["loot"].append({"source": source, "title": f"Butin : {_label(found.get('name')) or where}",
                            "discovery": "En fouillant", "items": [{"name": "Dague ébréchée", "quantity": 1},
                                                                    {"name": "Fiole trouble", "unknown": True}],
                            "coins": [{"currency": "gp", "amount": creatures or 1}]})
    # Garde-fous (GF-5) : un thème est proposé quand son identifiant figure dans le texte du scénario ou de la scène.
    told = json.dumps([blocks.get("scenario"), scene], ensure_ascii=False).lower()
    out["sensitive_themes"] = [theme for theme in wanted.get("sensitive_themes") or [] if isinstance(theme, str)
                               and theme.replace("-", " ") in told.replace("-", " ")]
    return out


def covered_themes(request: LLMRequest) -> dict[str, Any]:
    """Contrôle au lancement (garde-fous GF-7) : un thème est couvert quand son identifiant figure dans une limite."""
    text = _last_user(request)
    found = re.search(r"<themes>(.*?)</themes>", text, re.S)
    themes = [t.strip() for t in (found.group(1) if found else "").split(",") if t.strip()]
    limits = " ".join(re.findall(r"<limit>(.*?)</limit>", text, re.S)).lower().replace("-", " ")
    return {"themes": [theme for theme in themes if theme.replace("-", " ") in limits]}


IDENTITY_BLOCK = re.compile(r"<(character|place|creator_description|requested)>\n?(.*?)\n?</\1>", re.S)


def npc_identity(request: LLMRequest, title: str) -> dict[str, Any]:
    """Identité factice d'un PNJ (architecte, CDC Identité des PNJ) : construite à partir de son nom et des premiers mots
    de sa fiche, ou de la description plus précise du créateur. Une entrée modifiée change donc la sortie."""
    blocks: dict[str, Any] = {}
    for name, raw in IDENTITY_BLOCK.findall(_last_user(request)):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = None
    character = next((blocks[k] for k in ("character", "place") if isinstance(blocks.get(k), dict)), {})
    name = _label(character.get("name")) or "Le PNJ"
    hint = blocks.get("creator_description") if isinstance(blocks.get("creator_description"), str) else None
    about = hint or _words(character.get("body"), 12) or name
    if title == "PlaceDesign":
        return {"description": f"{name} : {about}.", "prompt": f"Wide establishing view of {name}, {about}, no text"}
    if title == "PortraitDesign":
        return {"description": f"{name} : {about}.", "subject": f"adult human, {name}, {about}"[:300],
                "world_style": "grim low-fantasy, painterly"}
    if title == "VoiceDesign":
        return {"description": f"Voice of {name}: {about}"[:600],
                "sample": f"Je suis {name}. {about}. Approchez, je n'ai pas toute la journée, et vous non plus."}
    keys = blocks.get("requested") if isinstance(blocks.get("requested"), list) else []
    return {"lines": [{"key": key, "text": f"{name} ({key}) : « {about}. »"} for key in keys if isinstance(key, str)]}


TABLES_BLOCK = re.compile(r"<(world|lore|existing_tables)>\n?(.*?)\n?</\1>", re.S)


def random_tables_proposal(request: LLMRequest) -> dict[str, Any]:
    """Tables factices de l'univers (architecte, CDC Tables aléatoires, lot 1) tirées du lore reçu : noms des PNJ, une
    rumeur par lieu, rencontres avec les PNJ et une grenouille géante du SRD. Une table corrigée n'est pas reproposée."""
    blocks: dict[str, Any] = {}
    for name, raw in TABLES_BLOCK.findall(_last_user(request)):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = None
    lore = [entity for entity in blocks.get("lore") or [] if isinstance(entity, dict)]
    npcs = [entity for entity in lore if entity.get("type") == "npc"]
    places = [entity for entity in lore if entity.get("type") == "location"]
    world = _label((blocks.get("world") or {}).get("name")) or "l'univers"
    tables: list[dict[str, Any]] = [
        {"slug": "names", "name": f"Noms de {world}", "category": "name",
         "rows": [{"label": _label(npc.get("name")), "weight": 1} for npc in npcs] or [{"label": "Inconnu", "weight": 1}]},
        {"slug": "rumors", "name": f"Rumeurs de {world}", "category": "rumor",
         "rows": [{"label": f"On dit qu'à {_label(place.get('name'))} : {_words(place.get('body'), 10)}", "weight": 2}
                  for place in places] or [{"label": "Rien de neuf.", "weight": 1}]},
        {"slug": "encounters", "name": f"Rencontres de {world}", "category": "encounter",
         "rows": [{"label": _label(npc.get("name")), "creature": npc.get("id"), "weight": 1} for npc in npcs]
                 + [{"label": "Grenouilles géantes", "creature": "rules:monster/giant-frog", "weight": 3}]}]
    corrected = {table.get("id") for table in blocks.get("existing_tables") or [] if isinstance(table, dict)
                 and table.get("status") == "corrected"}
    return {"tables": [table for table in tables if f"random-table/{table['slug']}" not in corrected]}


def art_direction_proposal(request: LLMRequest, title: str) -> dict[str, Any]:
    """Fiche et planche factices (architecte, CDC Direction artistique par univers, lot 2), tirées du monde et du lore
    reçus : un monde qui parle d'étoiles ou de vaisseaux reçoit un style science-fiction et un accent cyan, les autres un
    style gravure et un accent or. Premier PNJ, premier lieu et premier objet du lore pour la planche."""
    blocks: dict[str, Any] = {}
    for name, raw in TABLES_BLOCK.findall(_last_user(request)):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = None
    world = blocks.get("world") or {}
    lore = [entity for entity in blocks.get("lore") or [] if isinstance(entity, dict)]
    name = _label(world.get("name")) or "l'univers"
    text = json.dumps([world, lore], ensure_ascii=False).lower()
    future = any(word in text for word in ("étoile", "vaisseau", "station", "star", "ship", "neon", "néon"))

    def first(kind: str, default: str) -> str:
        entity = next((e for e in lore if e.get("type") == kind), None)
        return f"{_label(entity.get('name'))}, {_words(entity.get('body'), 10)}" if entity else default
    board = {"npc_subject": first("npc", f"a typical inhabitant of {name}")[:400],
             "place_subject": first("location", f"a landmark of {name}")[:400],
             "item_subject": first("item", f"a typical object of {name}")[:400],
             "music_description": f"main theme of {name}"[:300]}
    if title == "BoardDesign":
        return board
    style = (("Illustration science-fiction, chrome et néons", "Science-fiction illustration, chrome and neon lights")
             if future else ("Gravure à l'encre, brume et lumière rasante", "Ink engraving, mist and low light"))
    return {"images_style_fr": style[0], "images_style_en": style[1],
            "palette": ["#0b1d2a", "#22d3ee", "#e2e8f0"] if future else ["#1c1917", "#78716c", "#d6b46a"],
            "avoid_fr": "Couleurs criardes", "avoid_en": "Garish colours",
            "music_fr": "Synthétiseurs lents" if future else "Cordes et orgue", "music_en": "Slow synthesizers" if future else "Strings and organ",
            "sound_effects_fr": None, "sound_effects_en": None,
            "voice_tone_fr": "Posé et grave", "voice_tone_en": "Calm and deep",
            "accent": "#22d3ee" if future else "#d6b46a", "title_font": "Orbitron" if future else "Cinzel", "board": board}


MEMORY_BLOCK = re.compile(r"<(planned|known)>(.*?)</\1>", re.S)
TRANSCRIPT = re.compile(r"<transcript>\n?(.*?)\n?</transcript>", re.S)
VOICE = re.compile(r"<voice>\n?(.*?)\n?</voice>", re.S)
FRIENDLY = ("merci", "ami", "aide", "thank", "friend", "help")
PROMISE = ("promet", "promis", "promise", "jure", "swear")
LEAD = ("je me demande", "j'enquête", "je cherche", "i wonder", "i investigate", "i look for")
ARTICLE = re.compile(r"^(?:le |la |les |l'|l’|the )", re.I)


def _mentioned(name: str, text: str) -> bool:
    """Nom cité dans le texte, avec ou sans son article (« le phare » est cité par « au phare »)."""
    name = name.casefold().strip()
    return bool(name) and (name in text or ARTICLE.sub("", name) in text)


def memory_observations(request: LLMRequest) -> dict[str, Any]:
    """Relevé factice de l'IA de mémoire : lieux et PNJ prévus dont le nom apparaît dans la transcription, une piste par
    question ou recherche d'un joueur (« je me demande… »), une promesse par engagement d'un joueur. Déterministe : même transcription, même relevé."""
    from rpg_gm_agents.agents.memory_keeper import slugify
    last = _last_user(request)
    blocks: dict[str, Any] = {}
    for name, raw in MEMORY_BLOCK.findall(last):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = None
    plan = blocks.get("planned") if isinstance(blocks.get("planned"), dict) else {}
    found = TRANSCRIPT.search(last)
    lines = [line for line in (found.group(1) if found else "").split("\n") if line.strip()]
    text = " ".join(lines).casefold()
    fr = "in French" in next((m.content or "" for m in request.messages if m.role == "system"), "")
    out: list[dict[str, Any]] = []
    for place in plan.get("places") or []:
        name = place.get("name") if isinstance(place, dict) else None
        if isinstance(name, str) and _mentioned(name, text):
            out.append({"kind": "place_visited", "ref": place.get("id"), "title": name,
                        "text": f"Le groupe s'est rendu à {name}." if fr else f"The party went to {name}."})
    for npc in plan.get("npcs") or []:
        name = npc.get("name") if isinstance(npc, dict) else None
        if isinstance(name, str) and _mentioned(name, text):
            near = [line.casefold() for line in lines if _mentioned(name, line.casefold())]
            friendly = any(word in line for line in near for word in FRIENDLY)
            out.append({"kind": "npc", "ref": npc.get("id"), "title": name,
                        "attitude": "friendly" if friendly else "indifferent",
                        "text": f"{name} a croisé la route du groupe." if fr else f"{name} crossed paths with the party."})
    for line in lines:
        if not line.startswith("player: "):
            continue
        said = line.removeprefix("player: ").split(": ", 1)[-1].strip()  # « player: <nom du PJ>: <texte> »
        slug = slugify(" ".join(said.split()[:6]))
        if ("?" in said or any(word in said.casefold() for word in LEAD)) and slug:
            out.append({"kind": "lead", "slug": slug, "title": said[:120],
                        "text": f"Question restée ouverte : {said[:300]}" if fr else f"Open question: {said[:300]}"})
        elif any(word in said.casefold() for word in PROMISE) and slug:
            out.append({"kind": "promise", "slug": slug, "title": said[:120], "text": said[:300]})
    return {"observations": out[:40]}


def notebook_observations(request: LLMRequest) -> dict[str, Any]:
    """Relevé factice du carnet du joueur : PNJ et lieux révélés cités dans la transcription, par leur nom révélé, sinon
    par leur première description ; reprend l'entrée déjà notée de même titre. Déterministe."""
    last = _last_user(request)
    blocks: dict[str, Any] = {}
    for name, raw in re.findall(r"<(revealed|known)>(.*?)</\1>", last, re.S):
        try:
            blocks[name] = json.loads(raw)
        except ValueError:
            blocks[name] = None
    found = TRANSCRIPT.search(last)
    text = (found.group(1) if found else "").casefold()
    fr = "in French" in next((m.content or "" for m in request.messages if m.role == "user"), "")
    known = [k for k in blocks.get("known") or [] if isinstance(k, dict)]
    out: list[dict[str, Any]] = []
    for entity in blocks.get("revealed") or []:
        if not isinstance(entity, dict):
            continue
        details = [d for d in entity.get("details") or [] if isinstance(d, str)]
        title = entity.get("name") if isinstance(entity.get("name"), str) else (details[0] if details else None)
        if not title or not _mentioned(title, text):
            continue
        noted = next((k["handle"] for k in known if k.get("kind") == entity.get("kind")
                      and (k.get("title") == title or any(k.get("title") == d for d in details))), None)
        out.append({"kind": entity.get("kind"), "revealed": entity.get("handle"), "known": noted, "title": title,
                    "text": "Rencontré pendant la séance." if fr else "Met during the session."})
    return {"observations": out[:30]}


def session_recap(request: LLMRequest, *, player: bool) -> dict[str, Any]:
    """Résumé factice de fin de séance : reprend la transcription reçue (narration d'abord), donc ne contient que ce que
    la requête contient ; le résumé joueurs est préfixé et court. Déterministe."""
    last = _last_user(request)
    found = TRANSCRIPT.search(last)
    lines = [line for line in (found.group(1) if found else "").split("\n") if line.strip()]
    voice = VOICE.search(last)  # transcription de la nuit (résumé MJ seulement)
    lines += [line for line in (voice.group(1) if voice else "").split("\n") if line.strip()]
    said = [line.split(": ", 1)[-1] for line in lines if line.startswith("gm: ")] or [line.split(": ", 1)[-1] for line in lines]
    fr = "in French" in next((m.content or "" for m in request.messages if m.role == "system"), "")
    if player:
        head = "Précédemment dans la campagne : " if fr else "Previously in the campaign: "
        return {"text": (head + " ".join(said[:2]))[:600].strip() or head.strip()}
    return {"text": (" ".join(lines) or ("Séance sans événement notable." if fr else "Uneventful session."))[:3000]}


def next_session_ideas(request: LLMRequest) -> dict[str, Any]:
    """Une proposition factice par piste ou lieu reçu (ids de la requête). Déterministe."""
    found = re.search(r"<items>(.*)</items>", _last_user(request), re.S)
    items = json.loads(found.group(1)) if found else []
    return {"ideas": [{"id": item["id"], "idea": f"Un PNJ ramène « {item['title']} » dans la conversation."}
                      for item in items if isinstance(item, dict) and item.get("id")]}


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

    - routeur (`PlayerIntent`) : `roleplay`/`dialogue`, ou `system`/`question` si le texte joueur contient « ? »,
      `action`/`skill_check` si le joueur tend l'oreille ;
    - arbitre : texte sans outil, puis `ArbiterOutput` non mécanique (aucun jet, règle ni effet ; pas de refus) ; le
      joueur tend l'oreille : Perception de la fiche demandée par `hidden_roll`, voir `perception_request` ;
    - monteur de scène (`SceneDecision`) : `ignore` ; narrateur avec outils : narration FR en rotation ; le joueur
      évoque le carnet : `read_group_notebook`, puis les titres reçus cités, voir `group_notebook_read` ; le joueur
      évoque le plan : `pinned_drawings` puis `point_on_map`, et le plan cité avec son auteur, voir `plan_read` ;
    - traducteur de règles (`RuleTranslation`) : recette en vigueur ou premier exemple, voir `rule_translation` ;
    - proposition de personnage (`Proposal`) : références du catalogue reçu, voir `character_proposal` ;
    - suggestion de montée de niveau (`LevelUpSuggestion`) : options reçues, voir `level_up_suggestion` ;
    - agent de préparation (`ScenePreparation`) : seulement les parties demandées, voir `scene_preparation` ;
    - contrôle des limites au lancement (`CoveredThemes`) : identifiant du thème cité dans une limite, voir `covered_themes` ;
    - architecte, identité des PNJ (`PortraitDesign`, `VoiceDesign`, `SignatureLines`) : voir `npc_identity` ;
      tables aléatoires de l'univers (`TablesProposal`) : tirées du lore reçu, voir `random_tables_proposal` ;
      direction artistique et planche (`ArtDirectionDesign`, `BoardDesign`) : voir `art_direction_proposal` ;
    - IA de mémoire de campagne (`MemoryObservations`) : lieux, PNJ, pistes et promesses, voir `memory_observations` ;
      résumés de fin de séance (`GMSessionSummary`, `PlayerRecap`) : reprise de la transcription reçue, voir `session_recap` ;
      suggestions entre séances (`NextSessionIdeas`) : une proposition par élément reçu, voir `next_session_ideas` ;
    - carnet du joueur (`NotebookObservations`) : PNJ et lieux révélés cités, voir `notebook_observations` ;
    - journal de campagne en PDF (`JournalTexts`) : liaisons tirées des titres reçus, voir `fake_journal_texts` ;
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
            call = ((scenario_return(request) or group_notebook_read(request) or plan_read(request))
                    if request.role == "narrator" else
                    (perception_request(request) or search_check(request)) if request.role == "arbiter" else None)
            if call is not None:
                return LLMResponse(content=None, tool_calls=[call], usage=Usage(_estimate(request), 8), model=MODEL)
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
            if not question and (_listening(text) or _searching(text)):  # démo de recette : un test résolu par l'arbitre
                return {"intent": "action", "summary": text[:200], "target": None, "action_type": "skill_check"}
            return {"intent": "system" if question else "roleplay",
                    "summary": (text[:200] or "Le joueur poursuit la scène."),
                    "target": None, "action_type": "question" if question else "dialogue"}
        if title == "ArbiterOutput":
            return search_outcome(request) or {"action_type": "other", "mechanical": False, "success": None, "summary": ARBITER_NOTE,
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
        if title == "LevelUpSuggestion":
            return level_up_suggestion(request)
        if title == "ScenePreparation":
            return scene_preparation(request)
        if title == "CoveredThemes":
            return covered_themes(request)
        if title == "RangeVerdict":
            # Démo : sans fiche lue par un vrai modèle, l'exception de portée est refusée, raison à l'appui (MD-14).
            return {"accept": False, "reason": "Aucune capacité de la fiche n’allonge cette portée : la cible reste hors d’atteinte."}
        if title == "TravelVerdict":
            # Démo : l'itinéraire proposé par un joueur est validé (MO-7), la durée reste celle des règles.
            return {"accept": True, "reason": "En route !"}
        if title == "CorrectionCheck":
            return {"contradicts": False, "reason": ""}  # démo : la correction d'un joueur s'applique (GF-12)
        if title in ("PortraitDesign", "VoiceDesign", "SignatureLines", "PlaceDesign"):
            return npc_identity(request, title)
        if title == "TablesProposal":
            return random_tables_proposal(request)
        if title in ("ArtDirectionDesign", "BoardDesign"):
            return art_direction_proposal(request, title)
        if title == "MemoryObservations":
            return memory_observations(request)
        if title == "NotebookObservations":
            return notebook_observations(request)
        if title == "JournalTexts":
            from rpg_gm_agents.agents.journal_book import fake_journal_texts
            return fake_journal_texts(request)
        if title in ("GMSessionSummary", "PlayerRecap"):
            return session_recap(request, player=title == "PlayerRecap")
        if title == "NextSessionIdeas":
            return next_session_ideas(request)
        if title == "SceneSuggestion":
            return {"ambiance": "Lumière tamisée, crépitement du feu, odeur de bois humide ; tempo lent.",
                    "gm_tip": "Laissez un silence avant de faire parler le premier PNJ.", "image_worthy": False,
                    "image_prompt": None, "music": "calme"}
        return minimal_instance(schema)

    def _text_with_tools(self, request: LLMRequest) -> str:
        if request.role == "arbiter":
            return ARBITER_NOTE
        system = next((m.content or "" for m in request.messages if m.role == "system"), "")
        if "QUESTION HORS PERSONNAGE" in system:
            return QA_ANSWER
        if any(m.role == "tool" and m.name == "return_to_scenario" for m in request.messages):
            due = _facts(request).get("return_to_scenario") or {}
            return RETURN[_lang(request)].format(name=_actor(request), title=due.get("title") or "le scénario")
        text = narration(request, self._narrations)
        self._narrations += 1
        cited = " ".join(c for c in (group_notebook_citation(request), plan_citation(request)) if c)
        return f"{text} {cited}" if cited else text
