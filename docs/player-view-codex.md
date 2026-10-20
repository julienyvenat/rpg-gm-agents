# Vue joueur du codex : décision et proposition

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
