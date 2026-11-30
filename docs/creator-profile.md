# Profil « créateur d'univers » de la passerelle Claude

CDC « Créer un univers par chat », lots 1 et 2 (UC-2 à UC-6, UC-11, UC-12, UC-22). Code :
`rpg_gm_agents/claude_creator.py`, `rpg_gm_agents/creator_guide.py`, branchés sur la passerelle
unique `/claude/mcp` (`claude_gateway.py`). Ce profil n'ajoute aucune variable d'environnement.

## Accès (lot 1)

- C'est le 4e profil de la passerelle, à côté des profils MJ principal, MJ assistant et aide du
  joueur. Il est ouvert quand l'introspection du hub renvoie `creator: true`. Il apparaît alors
  dans `tools/list` (outils `creator_*`), `resources/list` et `prompts/list`.
- Chaque appel au codex porte un jeton du **membre**, demandé au hub
  (`POST /api/v1/claude/codex-token`) :
  - jeton d'un univers : 5 min au plus, limité à cet univers, sans campagne. Il est mis en cache
    jusqu'à 30 s de son expiration ;
  - jeton de liste : lecture seule, jamais mis en cache.
- Le codex n'autorise l'écriture qu'au créateur et aux co-créateurs invités, avec leur rôle
  courant. Il refuse tout autre univers (`not_found`).
- Une connexion révoquée est refusée par l'introspection (401) avant tout appel au codex.

## Outils

| Outil | Rôle |
|---|---|
| `creator_get_guide` | guide de création ; avec `universe_id`, l'avancement et l'étape suivante ; `focus` met une étape en tête |
| `creator_list_universes` | univers créés (`creator`) et co-créés (`co_creator`) |
| `creator_list_rule_systems` | systèmes de règles de rpg-rules (`edition_id`) |
| `creator_get_authoring_schema` | schémas d'écriture du codex |
| `creator_create_universe`, `creator_get_universe`, `creator_update_universe` | univers |
| `creator_list_entities`, `creator_get_entity`, `creator_create_entity`, `creator_update_entity`, `creator_delete_entity` | éléments |
| `creator_create_relation`, `creator_update_relation`, `creator_delete_relation`, `creator_reorder_children` | liens et ordre |
| `creator_get_provenance` | provenance d'un élément |

- Les écritures vont **directement** dans le codex, sans confirmation. Ce sont les outils du lot 0
  du codex : mêmes validations que le Studio, un élément par appel, `expected_revision`, et la
  provenance « ai » avec le `conversation_id`.
- Une écriture refusée renvoie `error.code`, `message` et `details` (chemin, problème). L'IA peut
  ainsi corriger et réessayer.
- Le registre d'outils (`claude_creator`, `user_token=True`) injecte l'univers de l'appel.

## Guide de création (lot 2)

- **Ressources.** `rpg://guide/createur-univers/fr` et `/en` donnent le guide complet, le même pour
  tous. Le modèle `rpg://guide/createur-univers/{lang}/universe/{slug}` donne le guide avec
  l'avancement de cet univers. L'outil `creator_get_guide` rend le même contenu pour les clients
  qui ne lisent pas les ressources. L'invite `creer-un-univers` démarre la conversation.
- **Étapes.** Cadre (genre, ton, époque), système de règles (dès le début, UC-22), histoire,
  géographie, races, factions, lieux, PNJ, scénarios. Chaque étape donne ses questions et ce qu'il
  faut écrire.
- **Adaptation (UC-12), sans IA.** L'avancement suit des règles explicites sur le contenu du
  codex :
  - cadre : description non vide ;
  - système : univers créé ;
  - lieux : au moins 3 ;
  - scénarios : au moins une scène ;
  - autres étapes : au moins un élément.

  Le même univers donne donc le même avancement, quelle que soit l'IA. La demande du créateur passe
  avant l'ordre des étapes.

## Tests

- `tests/test_claude_creator.py` : profils, guide et ressources, création guidée par un client MCP
  de test, droits, révocation, cache des jetons.
- `tests/test_creator_real.py` : même parcours contre les vrais hub, codex et rules (voir
  [integration.md](integration.md)). Couvre la création guidée, l'écriture refusée hors des
  univers du membre, le co-créateur invité puis retiré, et le jeton révoqué.
