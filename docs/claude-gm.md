# Passerelle « Claude comme MJ » : outils de jeu (YVE-71, lot 3)

Ce document complète la passerelle unique `/claude/mcp` du lot 2 (`rpg_gm_agents/claude_gateway.py`). Le lot 2 couvre
l'introspection au hub, le périmètre par campagne, les profils MJ et aide du joueur, et l'interdiction des outils
d'administration. Le lot 3 donne au profil MJ les outils pour **mener** une partie. Ces outils sont relayés à rpg-table
(`rpg_gm_agents/claude_play.py`), qui fait foi et applique la supervision de l'hôte (lot 4). Le détail côté table est
dans `rpg-table/docs/claude-gm.md`.

| Outil (profil MJ) | Relais table | Rôle |
|---|---|---|
| `gm_wait_for_event` | `claude_wait_for_event` | Attendre une action, un jet lancé ou une intervention (CM-9) ; à appeler en boucle |
| `gm_current_state` | `claude_current_state` | État courant, vision MJ, travaux en attente (CM-10) |
| `gm_session_summary` | `claude_session_summary` | Résumé pour reprendre le fil (CM-10) |
| `gm_narrate` | `claude_narrate` | Narration affichée et lue à voix haute ; `in_reply_to`, `resolves`, `speaker` (CM-11) |
| `gm_request_roll` | `list_hidden_rolls` + `hidden_roll` | Jet demandé au joueur (difficulté cachée) ou jet secret tiré par la table (CM-7) |
| `gm_set_mode` | `get_table_state` + `set_mode` | Narration, exploration ou combat |
| `gm_write_summary` | `claude_write_summary` | Résumé de session dans le journal |

## Fonctionnement

- **Appels vers la table.**
  - Le jeton est celui du service gm-agents pour `rpg-table` (`table:read`, ou `table:state` + `table:write`), jamais
    celui du membre.
  - Chaque appel porte `operator_sub`, le sujet rendu par l'introspection du hub.
  - La table est retrouvée par `claude_find_sessions` (campagne, membre) et gardée 10 s en cache.
- **Erreurs.** Les refus de la table reviennent à Claude avec leur code et une consigne en français (`error.hint`) :
  - `ai_gm_suspended`, `hidden_difficulty_cited`, `claude_not_designated` ;
  - `no_table_session`, `action_not_pending`, `roll_not_pending`.
- **Idempotence.**
  - Une narration rejouée (coupure, relance) porte la même `operation_id`, dérivée du membre, de la table, du contenu et
    du curseur du dernier `gm_wait_for_event` : les mêmes mots à un tour suivant sont publiés de nouveau.
  - Un jet identique à un jet encore ouvert n'est pas redemandé (`already_requested: true`).
  - Un mode déjà affiché n'est pas rechangé.
- **Journal (CM-12).** Chaque lecture du profil MJ (lore, scène, PNJ, règles, fiche) part aussi au journal de la console
  de l'hôte (`claude_log_tool`). L'envoi se fait en tâche de fond : il ne retarde jamais Claude.
- **Délai d'attente.** 50 s par défaut, réglable par appel avec `timeout_s` (toujours transmis à la table), et borné par la table
  (`TABLE_CLAUDE_WAIT_MAX_S`). Raison : claude.ai abandonne un appel d'outil de connecteur vers 60 s, malgré les 240 s
  annoncées. À mesurer pendant la recette (CDC §16). `GM_AGENTS_CLAUDE_WAIT_S` fixe le délai HTTP de la passerelle
  vers la table, auquel s'ajoutent 20 s.
- **Configuration.** Il n'y a rien de nouveau : la passerelle utilise `TABLE_MCP_URL`, déjà requis par le MJ IA interne.
  Sans table configurée, les outils de jeu répondent `table_not_configured`.

## Limites connues (lots suivants)

- Le profil « MJ assistant » reçoit les mêmes outils que le MJ principal. La règle « une seule voix narrative »
  (CM-19) et la relève automatique (CM-21) sont livrées par YVE-72 (lot 5).
- États, zones, horloge, messages privés et médias (reste de CM-4) : les outils MCP de la table existent pour le MJ IA
  interne. Ils seront exposés à Claude dans un lot suivant.

## Tests

- `tests/test_claude_play.py` : table simulée. Couvre les profils, l'absence de dé, le relais membre et table, le rejeu
  de narration, les refus avec consigne, la déduplication des jets, le mode, l'absence de table et le journal des
  lectures.
- La chaîne réelle (passerelle → table → hub) est testée dans `rpg-table/tests/test_claude_gm_gateway_real.py`.
