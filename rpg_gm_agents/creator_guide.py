"""Guide de création d'univers (CDC « Créer un univers par chat », lot 2 : UC-11, UC-12, UC-22).

Un guide UNIQUE et complet, le même pour tous au départ, fourni par la passerelle comme ressource MCP (et par l'outil
`creator_get_guide` pour les clients qui ne lisent pas les ressources). Il déroule la création étape par étape :
cadre (genre, ton, époque), système de règles, histoire, géographie, races, factions, lieux, PNJ, scénarios.

Il s'adapte (UC-12) :
- à ce qui a déjà été généré : l'avancement de chaque étape est calculé ici, SANS IA, par des règles explicites
  sur le contenu de l'univers dans le codex (nombre d'éléments par type) ; même univers, même avancement, quelle que
  soit l'IA du membre ;
- à ce qui est demandé : `focus` place une étape en tête, et le guide rappelle que la demande du créateur passe avant
  l'ordre des étapes (le guide propose, il ne bloque jamais).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

GUIDE_URI = "rpg://guide/createur-univers"
LANGS = ("fr", "en")


@dataclass(frozen=True)
class Step:
    id: str
    title: Mapping[str, str]
    questions: Mapping[str, tuple[str, ...]]
    write: Mapping[str, str]
    counts: tuple[str, ...] = ()  # types d'éléments comptés pour l'avancement
    minimum: int = 1  # règle explicite : l'étape est faite à partir de ce nombre d'éléments (somme des types comptés)
    optional: bool = False  # proposée mais jamais « étape suivante » : l'univers est jouable sans elle


STEPS: tuple[Step, ...] = (
    Step("cadre", {"fr": "Cadre : genre, ton, époque", "en": "Setting: genre, tone, era"},
         {"fr": ("Quel genre (fantasy, science-fiction, horreur, historique…) ?", "Quel ton (épique, sombre, léger, "
                 "mystérieux…) ?", "Quelle époque ou quel niveau technologique ?", "Quel nom pour l'univers ?"),
          "en": ("Which genre (fantasy, science fiction, horror, historical…)?", "Which tone (epic, dark, light-hearted, "
                 "mysterious…)?", "Which era or technology level?", "What is the universe called?")},
         {"fr": "Gardez le nom et un résumé (genre, ton, époque) pour `creator_create_universe` (étape suivante).",
          "en": "Keep the name and a summary (genre, tone, era) for `creator_create_universe` (next step)."}),
    Step("systeme", {"fr": "Système de règles", "en": "Rules system"},
         {"fr": ("Avec quels systèmes de règles l'univers se joue-t-il ? Chaque campagne en choisira un.",),
          "en": ("Which rules systems can the universe be played with? Each campaign will pick one.",)},
         {"fr": "Proposez les systèmes de `creator_list_rule_editions`, puis créez l'univers avec `creator_create_universe` "
                "(universe_id `universe/<slug>`, nom {fr, en}, description = genre, ton et époque, edition_id = système "
                "principal, celui des références de règles). Plusieurs systèmes : `editions` = tous les systèmes "
                "compatibles, edition_id compris ; système unique : `editions` est inutile. "
                "Système absent de la plateforme (ou « texte seul » souhaité) : edition_id `text-only` et `rules_system` "
                "(nom du système), jamais d'autre édition avec `text-only` ; quand il arrive sur la plateforme, "
                "`creator_attach_rules_system` le rattache et rend les PNJ et objets à relier aux règles.",
          "en": "Offer the systems from `creator_list_rule_editions`, then create the universe with `creator_create_universe` "
                "(universe_id `universe/<slug>`, name {fr, en}, description = genre, tone and era, edition_id = the main "
                "system, the one used for rules references). Several systems: `editions` = all compatible systems, "
                "edition_id included; single system: `editions` is not needed. "
                "System missing from the platform (or \"text only\" wanted): edition_id `text-only` and `rules_system` "
                "(the system name), never another edition alongside `text-only`; once it reaches the platform, "
                "`creator_attach_rules_system` attaches it and returns the NPCs and items to link to the rules."}),
    Step("histoire", {"fr": "Histoire et lore", "en": "History and lore"},
         {"fr": ("Quels grands événements ont façonné le monde ?", "Quels mythes, religions ou secrets ?",
                 "Faut-il un calendrier propre à l'univers ?"),
          "en": ("Which major events shaped the world?", "Which myths, religions or secrets?",
                 "Does the universe need its own calendar?")},
         {"fr": "Éléments `lore/<slug>` (et `calendar/<slug>` si besoin) avec `creator_create_entity`.",
          "en": "`lore/<slug>` elements (and `calendar/<slug>` if needed) with `creator_create_entity`."},
         ("lore",)),
    Step("geographie", {"fr": "Géographie", "en": "Geography"},
         {"fr": ("Quels continents, régions ou mers ?", "Quels climats et paysages ?"),
          "en": ("Which continents, regions or seas?", "Which climates and landscapes?")},
         {"fr": "Grandes zones en `location/<slug>` ; reliez-les avec `creator_create_relation` (kind `contains`).",
          "en": "Large areas as `location/<slug>`; link them with `creator_create_relation` (kind `contains`)."},
         ("location",)),
    Step("carte", {"fr": "Carte (facultatif)", "en": "Map (optional)"},
         {"fr": ("Voulez-vous une carte du monde ?", "La générer d'après la géographie décrite, ou importer une image "
                 "(PNG, JPEG, WebP) ou une scène Foundry VTT ?"),
          "en": ("Do you want a world map?", "Generate it from the geography described, or import an image "
                 "(PNG, JPEG, WebP) or a Foundry VTT scene?")},
         {"fr": "`creator_generate_map`, `creator_import_map` ou `creator_import_foundry_scene` (map {id `map/<slug>`, name "
                "{fr, en}, …}), puis `creator_place_locations` pour y placer les lieux déjà créés ; `creator_update_map` "
                "(world=true) en fait la carte du monde. Étape facultative : sans carte, l'univers reste jouable.",
          "en": "`creator_generate_map`, `creator_import_map` or `creator_import_foundry_scene` (map {id `map/<slug>`, name "
                "{fr, en}, …}), then `creator_place_locations` to place the locations already created; `creator_update_map` "
                "(world=true) makes it the world map. Optional step: the universe is playable without a map."},
         ("map",), 1, True),
    Step("races", {"fr": "Races et peuples", "en": "Races and peoples"},
         {"fr": ("Quels peuples vivent là ?", "Leur apparence, leurs traits, leurs langues, leur terre d'origine ?"),
          "en": ("Which peoples live there?", "Their appearance, traits, languages, homeland?")},
         {"fr": "Éléments `race/<slug>` ; `homeland_id` désigne un lieu déjà créé.",
          "en": "`race/<slug>` elements; `homeland_id` points to an existing location."},
         ("race",)),
    Step("factions", {"fr": "Factions", "en": "Factions"},
         {"fr": ("Quelles guildes, cultes, royaumes ou compagnies ?", "Leurs buts, alliés et ennemis ?"),
          "en": ("Which guilds, cults, kingdoms or companies?", "Their goals, allies and enemies?")},
         {"fr": "Éléments `faction/<slug>` ; liens `allied_with` / `opposed_to` entre factions.",
          "en": "`faction/<slug>` elements; `allied_with` / `opposed_to` relations between factions."},
         ("faction",)),
    Step("lieux", {"fr": "Lieux", "en": "Places"},
         {"fr": ("Quelles villes, donjons, ruines ou repaires ?", "Où commence l'aventure ?"),
          "en": ("Which towns, dungeons, ruins or hideouts?", "Where does the adventure start?")},
         {"fr": "Lieux `location/<slug>`, placés dans leur région (relation `contains`). Règle : au moins 3 lieux au total.",
          "en": "`location/<slug>` places, inside their region (`contains` relation). Rule: at least 3 locations overall."},
         ("location",), 3),
    Step("pnj", {"fr": "Personnages non joueurs", "en": "Non-player characters"},
         {"fr": ("Qui les personnages rencontreront-ils ?", "Leur rôle, leur race, leur faction, leurs secrets ?"),
          "en": ("Whom will the characters meet?", "Their role, race, faction, secrets?")},
         {"fr": "Éléments `npc/<slug>` (race_id, liens `member_of` vers une faction, `located_in` vers un lieu). "
                "Les secrets restent en visibilité « gm ».",
          "en": "`npc/<slug>` elements (race_id, `member_of` a faction, `located_in` a location). "
                "Secrets keep the \"gm\" visibility."},
         ("npc",)),
    Step("scenarios", {"fr": "Scénarios", "en": "Scenarios"},
         {"fr": ("Quelle première aventure ?", "Quels actes et quelles scènes, dans quels lieux, avec quels PNJ ?"),
          "en": ("What is the first adventure?", "Which acts and scenes, in which places, with which NPCs?")},
         {"fr": "Dans l'ordre : `scenario/<slug>`, puis `act/<slug>` (scenario_id), puis `scene/<slug>` (act_id, "
                "location_id, npc_ids). Règle : au moins une scène.",
          "en": "In this order: `scenario/<slug>`, then `act/<slug>` (scenario_id), then `scene/<slug>` (act_id, "
                "location_id, npc_ids). Rule: at least one scene."},
         ("scene",)),
)
BY_ID = {s.id: s for s in STEPS}
MAP = "map"  # compté par list_maps du codex, pas par list_entities
COUNTED = tuple(sorted({t for s in STEPS for t in s.counts} - {MAP}))

TEXT = {
    "fr": {
        "title": "Guide de création d'univers",
        "intro": ("Vous aidez un membre de la plateforme JDR à créer ou enrichir SON univers en discutant. Posez les "
                  "questions de chaque étape, une étape à la fois, et proposez des idées quand le créateur hésite. "
                  "Écrivez chaque élément directement dans le codex avec les outils `creator_*` : le créateur relira et "
                  "corrigera dans le Studio quand il le voudra ; ne demandez jamais de confirmation avant d'écrire."),
        "rules": ("Règles d'écriture : lisez `creator_get_authoring_schema` une fois ; un appel = un élément ; textes "
                  "{fr, en} ; visibilité « gm » par défaut ; créez un élément avant ceux qui le désignent ; passez "
                  "`expected_revision` (dernière lecture) pour modifier ; une erreur porte `details` (chemin, problème) : "
                  "corrigez et réessayez. Passez le même `conversation_id` à toutes les écritures de la conversation."),
        "adapt": ("Le guide s'adapte : si le créateur demande autre chose (« ajoute une guilde de voleurs dans la "
                  "capitale »), traitez sa demande d'abord, puis reprenez à l'étape suivante non faite. Après chaque "
                  "étape, appelez `creator_get_guide` avec l'univers pour voir l'avancement."),
        "progress": "Avancement de l'univers", "done": "fait", "todo": "à faire", "next": "Étape suivante",
        "complete": ("Toutes les étapes sont faites : l'univers est jouable. Proposez de l'enrichir (nouveaux lieux, PNJ, "
                     "scénarios) ou de le relire dans le Studio."),
        "missing": "Pas encore d'univers : commencez par l'étape « cadre ».",
        "questions": "Questions", "write": "Écrire", "rule": "Règle", "elements": "élément(s)",
        "focus": "Étape demandée",
    },
    "en": {
        "title": "Universe creation guide",
        "intro": ("You help a member of the RPG platform create or enrich THEIR universe through conversation. Ask the "
                  "questions of each step, one step at a time, and suggest ideas when the creator hesitates. Write each "
                  "element directly into the codex with the `creator_*` tools: the creator will review and fix it in the "
                  "Studio whenever they want; never ask for confirmation before writing."),
        "rules": ("Writing rules: read `creator_get_authoring_schema` once; one call = one element; texts {fr, en}; "
                  "\"gm\" visibility by default; create an element before those that point to it; pass "
                  "`expected_revision` (last read) to update; an error carries `details` (path, issue): fix and retry. "
                  "Pass the same `conversation_id` to every write of the conversation."),
        "adapt": ("The guide adapts: if the creator asks for something else (\"add a thieves' guild in the capital\"), "
                  "handle that request first, then resume at the next step not done. After each step, call "
                  "`creator_get_guide` with the universe to see the progress."),
        "progress": "Universe progress", "done": "done", "todo": "to do", "next": "Next step",
        "complete": ("Every step is done: the universe is playable. Offer to enrich it (new places, NPCs, scenarios) or "
                     "to review it in the Studio."),
        "missing": "No universe yet: start with the \"setting\" step.",
        "questions": "Questions", "write": "Write", "rule": "Rule", "elements": "element(s)",
        "focus": "Requested step",
    },
}


def _filled(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_filled(v) for k, v in value.items() if k in ("fr", "en", "text"))
    return isinstance(value, str) and bool(value.strip())


def progress(universe: Mapping[str, Any] | None, counts: Mapping[str, int]) -> dict[str, Any]:
    """Avancement déterministe : `universe` (lecture bilingue du codex, ou None s'il n'existe pas) et le nombre
    d'éléments par type. Règles : cadre = description non vide ; système = univers créé (edition_id obligatoire) ;
    autres étapes = au moins `minimum` éléments des types comptés."""
    steps = []
    for step in STEPS:
        if universe is None:
            done = False
        elif step.id == "cadre":
            done = _filled(universe.get("description"))
        elif step.id == "systeme":
            done = bool(universe.get("edition_id"))
        else:
            done = sum(int(counts.get(t, 0)) for t in step.counts) >= step.minimum
        steps.append({"id": step.id, "done": done,
                      **({"count": sum(int(counts.get(t, 0)) for t in step.counts), "minimum": step.minimum}
                         if step.counts else {})})
    todo = [s["id"] for s in steps if not s["done"] and not BY_ID[s["id"]].optional]
    return {"universe_id": universe.get("id") if universe else None,
            "edition_id": universe.get("edition_id") if universe else None,
            "steps": steps, "next_step": todo[0] if todo else None,
            "mode": "enrichment" if not todo else "creation"}


def render(lang: str = "fr", state: Mapping[str, Any] | None = None, focus: str | None = None) -> str:
    """Guide en Markdown ; avec `state` (voir `progress`), l'avancement et l'étape suivante en tête."""
    t = TEXT[lang if lang in LANGS else "fr"]
    lang = lang if lang in LANGS else "fr"
    lines = [f"# {t['title']}", "", t["intro"], "", t["rules"], "", t["adapt"], ""]
    status = {s["id"]: s for s in (state or {}).get("steps", [])}
    if state is not None:
        lines.append(f"## {t['progress']}" + (f" — `{state['universe_id']}`" if state.get("universe_id") else ""))
        if not state.get("universe_id"):
            lines.append(t["missing"])
        for step in STEPS:
            s = status.get(step.id, {})
            count = f" ({s['count']} {t['elements']}, min. {s['minimum']})" if "count" in s else ""
            lines.append(f"- [{'x' if s.get('done') else ' '}] {step.title[lang]} — "
                         f"{t['done'] if s.get('done') else t['todo']}{count}")
        nxt = state.get("next_step")
        lines += ["", f"**{t['next']}** : {BY_ID[nxt].title[lang]}" if nxt else t["complete"], ""]
    order = list(STEPS)
    if focus in BY_ID:
        order.sort(key=lambda s: s.id != focus)
        lines += [f"**{t['focus']}** : {BY_ID[focus].title[lang]}", ""]
    for number, step in enumerate(order, 1):
        lines += [f"## {number}. {step.title[lang]}", f"{t['questions']} :"]
        lines += [f"- {q}" for q in step.questions[lang]]
        lines += [f"{t['write']} : {step.write[lang]}", ""]
    return "\n".join(lines).rstrip() + "\n"
