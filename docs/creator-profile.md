# Profil « créateur d'univers » de la passerelle Claude

CDC « Créer un univers par chat », lots 1, 2 et 7 (UC-1, UC-2 à UC-6, UC-11, UC-12, UC-22). Code :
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
| `creator_list_rule_editions`, `creator_attach_rules_system` | éditions de règles, texte seul, rattachement tardif (lot 8) |
| `creator_list_maps`, `creator_get_map`, `creator_generate_map`, `creator_import_map`, `creator_import_foundry_scene`, `creator_place_locations`, `creator_update_map`, `creator_delete_map` | cartes et placement des lieux (lot 6) |
| `creator_get_universe_dashboard` | bilan (durée, complexité, niveau) et manques, calculés par le codex : le même tableau de bord que le Studio (lot 3) |
| `creator_get_universe_tasks`, `creator_launch_universe_tasks` | liste de tâches de l'univers (lot 4) |
| `creator_request_random_tables` | proposition des tables aléatoires de l'univers par l'architecte (CDC Tables aléatoires, lot 1) : tâche `random_tables` |
| `creator_list_pending_changes`, `creator_list_conversation_writes`, `creator_undo_conversation_writes` | avant / après en attente du créateur, annulation des écritures d'une conversation (lot 5) |
| `creator_get_map_3d_kit` | guide de construction des cartes 3D et kit d'export Blender (CDC Décors et cartes de combat en 3D, lot 0) ; absent de l'IA du Studio |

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

## IA intégrée au Studio, avec la clé du membre (lot 7)

`POST /api/v1/studio/assistant` (`rpg_gm_agents/studio_assistant.py`). C'est la 2e voie d'accès
(UC-1), pour le membre qui branche sa propre clé dans le Studio au lieu de son Claude.

- **Appelant.** Le codex, au nom du membre : `Authorization: Bearer <jeton utilisateur du codex>`
  (audience `rpg-codex`, celui de la session Studio), vérifié ici par le JWKS du hub. Un jeton
  d'une autre audience, de service ou expiré est refusé (401). Ce jeton ne sert qu'à appeler le
  codex, qui revérifie les droits du membre à chaque outil (créateur et co-créateurs invités).
- **Corps.** `universe_id`, `conversation_id`, `lang`, `provider` (`openrouter` ou `openai`),
  `model`, `api_key`, `messages` (40 au plus, `user` / `assistant`, 8 000 caractères chacun).
- **Clé du membre seulement.** Aucune clé de la plateforme n'est utilisée. La clé sert le temps de
  la requête vers l'adresse fixe du fournisseur ; elle n'est ni stockée, ni journalisée, ni
  renvoyée dans une erreur. Aucun coût n'est imputé à la plateforme (pas de budget de séance ni
  de suivi des coûts).
- **Même guide, mêmes outils.** Le message système contient `INSTRUCTIONS` et le guide rendu avec
  l'avancement de l'univers. Les outils sont les `creator_*` ci-dessus, sauf
  `creator_list_universes`. `universe_id` et `conversation_id` sont retirés des schémas et
  imposés à chaque appel : l'IA écrit seulement dans l'univers ouvert dans le Studio, avec la
  provenance « ai » de cette conversation.
- **Réponse.** `{reply, writes: [{tool, ok, error?}], stopped, request_id}`. Au plus 16 appels de
  modèle par message et 240 s en tout (le codex attend 300 s). Au-delà, `stopped: "max_rounds"`
  ou `"deadline"`, avec les écritures déjà faites, et le membre dit « continue ». Si le
  fournisseur échoue après des écritures, la réponse les liste avec `stopped` (raison).
- **Une requête à la fois par membre** : une seconde requête pendant la première reçoit 429
  `assistant_busy`.
- **Portée du jeton.** C'est celui de la session Studio : il vaut pour tous les univers du membre,
  contrairement au jeton limité à un univers de la voie Claude. Le codex revérifie le rôle à chaque
  écriture (créateur ou co-créateur), et l'univers est imposé ici. Piste ultérieure : un jeton
  limité à l'univers émis pour le relais, et l'identité de service du codex exigée sur cette route.
- **Erreurs.** Clé ou modèle refusés par le fournisseur : 422 `member_key_rejected`. Fournisseur
  saturé (quota, crédit) : 503 `llm_rate_limited` ; en panne : 503. Codex injoignable : 503.

## Cartes 3D : guide de construction et kit d'export

CDC « Décors et cartes de combat en 3D », lot 0 (DC-8 à DC-13). Code : `rpg_gm_agents/guide_cartes3d.py`
(guide FR et EN) et `rpg_gm_agents/kit_carte3d.py` (le kit, servi tel quel). Contrat du paquet produit par le kit :
rpg-platform `docs/paquet-carte-3d.md`.

- **Ressources.** `rpg://guide/cartes-3d/fr` et `/en` (markdown) ; `rpg://kit/cartes-3d/export_carte3d.py`
  (`text/x-python`), le fichier du dépôt à l'octet près. L'outil `creator_get_map_3d_kit` rend le guide et le kit,
  avec sa version et son sha256, pour les clients qui ne lisent pas les ressources. Contenu statique : aucun appel au
  codex ni au hub.
- **Le kit** tourne dans le Blender du créateur (Blender 5.3 vérifié, module `bpy` accepté) : rendu Cycles, caméra
  orthographique du dessus calée sur la grille, soleil et ciel fixes par ambiance (jour, crépuscule, nuit,
  souterrain), lumières du créateur coupées. Il lit les noms des objets (`wall:`, `window:`, `door:<id>@<état>`,
  `light:`, `elev:`, `difficult:`, `prop:<id>@<état>`, `gm:`) et écrit `carte.json`, les ambiances, un calque par état
  d'élément mobile et par ambiance, la scène `.blend` et le rendu de contrôle. La distance d'une case vient du module
  de règles (`--distance`, `--unite`). Aucun secret, aucun accès réseau.
- **Secrets (DC-18, DC-19).** L'image de base ne montre ni porte, ni élément mobile, ni élément `gm:` ; une porte
  secrète y figure par son état `@wall`, rendu comme un mur. Le rendu de contrôle montre tout : il est réservé au MJ.
- **Contrôles (DC-13, DC-14)** signalés dans `carte.json` et affichés, sans bloquer : `mur_ouvert`,
  `porte_non_alignee`, `etat_manquant`, `porte_secrete_sans_mur`, `hors_carte`, `zone_non_convexe`, noms et données
  invalides, `droits_non_declares`. Un élément que rpg-codex refuserait est retiré de `carte.json` et signalé.

## Tests

- `tests/test_claude_creator.py` : profils, guide et ressources, création guidée par un client MCP
  de test, droits, révocation, cache des jetons.
- `tests/test_studio_assistant.py` : IA intégrée au Studio (clé du membre, même guide et mêmes
  outils, univers et conversation imposés, droits, jetons refusés, erreurs de clé sans la clé).
- `tests/test_kit_carte3d.py` : kit sans Blender (noms, géométrie, échelle du module, contrôles, manifeste) ; essai
  sur une salle simple construite par script dans Blender (`tests/kit_carte3d_salle.py`), joué quand
  `RPG_BLENDER_PYTHON` désigne un Python avec le module `bpy` (absent de la CI) : murs, portes et lumières égaux à la
  scène, paquet confronté au modèle de rpg-codex et au contrat, sha256 des fichiers, porte secrète rendue comme le mur,
  ni piège ni coffre sur l'image de base.
- `tests/test_creator_real.py` : même parcours contre les vrais hub, codex et rules (voir
  [integration.md](integration.md)). Couvre la création guidée, l'écriture refusée hors des
  univers du membre, le co-créateur invité puis retiré, et le jeton révoqué.
