# Vue joueur du codex : décision et proposition

> **Statut (octobre 2026) : côté codex, c'est livré** (rpg-codex `c34fd35` : argument `view` des outils de lecture ; `289f46b` :
> `get_ability` ; docs/mcp.md du codex). Côté gm-agents, le drapeau existe et est **fermé par défaut** : suivre la procédure
> d'activation en production ci-dessous, APRÈS le déploiement du codex patché.

## Activer en production (procédure)

1. **Déployer d'abord le codex** à `289f46b` ou plus récent (`c34fd35` suffit pour `search_lore`/`get_location`/`get_npc`/`get_scene`).
   Tant que le codex déployé ne connaît pas `view`, ne PAS activer le drapeau : il refuserait l'argument (champ inconnu) et la
   narration des tours joueurs perdrait son lore.
2. **Vérifier le codex déployé** (sans toucher à gm-agents) : un appel MCP `get_location` avec `view: "player"` et un jeton de service
   `codex:read` doit répondre (lieu révélé) ou `not_found` (lieu MJ), jamais une erreur de schéma. Preuve équivalente en développement :
   `GM_AGENTS_CODEX_SRC=<export propre du codex> .venv/bin/pytest -q tests/test_real_services.py::test_player_turn_reads_lore_through_codex_player_projection`
   (vrai hub, vrais services ; ignoré avec un message explicite si le codex ne sert pas la projection).
3. **Activer** : ajouter `GM_AGENTS_CODEX_PLAYER_VIEW=projection` à l'environnement de gm-agents (le `compose.yaml` le transmet, vide =
   fermé), puis redémarrer **gm-agents seulement** (demander confirmation avant tout redémarrage de prod). Seule la valeur exacte
   `projection` active ; toute autre valeur laisse fermé.
4. **Contrôler** après un tour joueur : logs `tool.call` `get_location`/`search_lore` rôle `narrator` avec `ok: true` (aucun
   `error_code: player_view_unavailable`) ; aucune fuite : le résultat repasse encore par `scrub_for_players`.
5. **Retour arrière** : retirer la variable et redémarrer gm-agents (retour au refus fermé `player_view_unavailable`, sans repli MJ).

Prérequis inchangés : délégation `UniverseServiceGrant` du service gm-agents sur l'univers, rôle MJ de la campagne, révélations
posées par le MJ (le codex ne projette que ce qui est révélé à la campagne).

## Constat (contrat réel, octobre 2026)
- Hub : `register_service` n'accepte que des campagnes au rôle `gm` (`rpg_hub/identity/issuer.py`) ; un jeton de service porte
  `roles=['service']` et `campaigns={campagne: 'gm'}`. Aucune identité de service « joueur ».
- Codex : `AccessService._context` donne à un service la vue **complète** (délégation `UniverseServiceGrant` + rôle `gm` + membership
  courant) ; un acteur `player` (utilisateur) n'obtient la projection joueur que par son propre jeton. Côté MCP, aucun outil ni argument
  de projection ; `preview-player` n'existe qu'en REST, pour un MJ utilisateur.
- gm-agents : en tour IA (vue `player`), `get_location` / `search_lore` / `get_npc` / `get_scene` échouent donc fermés
  (`player_view_unavailable`), la narration se fait sans lore. Filtrer côté gm-agents depuis la vue complète est incorrect (les
  « révélations » par campagne ne sont pas visibles du client).

## Options
| Option | Changements | Verdict |
| --- | --- | --- |
| A. Jeton de service « joueur » | hub (nouveau rôle de service `player`, validation `campaigns`), codex (`_context` : acteur service + rôle player), jeton, grants, tests des deux côtés, gm-agents (2e jeton par audience) | Deux services touchés, nouvelle notion de sécurité (un service qui « est » joueur), plus de surface |
| B. Argument MCP `view="player"` | **codex seul** (~25 lignes) ; gm-agents : un drapeau | **Retenue** : la projection reste celle du codex (même code que REST), le service est déjà authentifié et délégué MJ ; l'argument ne fait que **réduire** les droits |

## Option B : contrat proposé (codex)
- Outils de lecture `search_lore`, `get_location`, `get_npc`, `get_scene`, `list_scenes` : argument optionnel `view: "gm" | "player"`
  (défaut `gm`, comportement inchangé).
- `AccessService._context` : en lecture, un accès `full` devient `player` si `view="player"` (ContextVar `READ_AS_PLAYER`, posée par
  `invoke`) ; le membership MJ courant et la délégation de service restent vérifiés ; jamais l'inverse (un joueur ne peut pas monter).
- Les écritures ignorent l'argument (non exposé).
- Patch prototype, appliqué et testé sur un clone : `docs/proposals/codex-player-view.patch` (`git apply` dans `rpg-codex`).
- Tests à ajouter au codex : (1) service délégué + `view="player"` : entité `players` révélée visible, entité `gm` → `not_found`, champ
  non `players` absent, pas de `field_visibility` ; (2) sans révélation de campagne : `not_found` ; (3) `view="gm"` / absent : vue
  complète inchangée ; (4) jeton sans délégation ou sans membership MJ : refusé avec `view="player"` aussi ; (5) un utilisateur joueur
  avec `view="gm"` ne reçoit pas plus que sa vue joueur ; (6) schéma d'outil : champ inconnu toujours refusé.

## Côté gm-agents (fait)
`GM_AGENTS_CODEX_PLAYER_VIEW=projection` : pour les outils codex en vue `player`, le registre utilise le jeton de délégation du service
et ajoute `view="player"` ; le résultat passe encore par `scrub_for_players` (défense en profondeur). Sans le drapeau : comportement
fermé précédent. À activer une fois le codex déployé avec la proposition.

Preuve : `tests/test_real_services.py::test_player_turn_reads_lore_through_codex_player_projection` (vrai hub + vrais services,
codex prototype via `GM_AGENTS_CODEX_SRC=<clone patché>`). Ignoré (skip explicite) contre le codex actuellement déployé.
