# Passerelle « Claude comme MJ » : outils de jeu (YVE-71, lot 3 ; YVE-72, lots 5 et 6 ; YVE-73, lot 7)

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
| `gm_narrate` | `claude_narrate` | Narration affichée et lue à voix haute ; `in_reply_to`, `resolves`, `speaker` (CM-11) ; `cites`, relue avant la table (garde-fous GF-21, `docs/table-safety.md`) |
| `gm_request_roll` | `list_hidden_rolls` + `hidden_roll` | Jet demandé au joueur (difficulté cachée) ou jet secret tiré par la table (CM-7) ; `check` = jet de la fiche (bouton allumé, bonus de la fiche), `secret_request` = seul le MJ voit le résultat (Jets en un clic, lot 3) |
| `gm_set_mode` | `get_table_state` + `set_mode` | Narration, exploration ou combat |
| `gm_write_summary` | `claude_write_summary` | Résumé de session dans le journal |
| `gm_my_tables` | `claude_find_sessions` | Tables confiées et rôle : `principal` ou `assistant` ; `connected`, `idle_s` (YVE-72) |
| `gm_send_note` | `claude_send_note` | Note entre Claude MJ, jamais montrée aux joueurs (CM-19, YVE-72) |
| `gm_pose_condition`, `gm_remove_condition` | `get_table_state` + `pose_condition` / `remove_condition` | États sur les pions ; la table tire la sauvegarde (CM-4, YVE-73) |
| `gm_place_zone`, `gm_apply_zone`, `gm_end_zone`, `gm_reveal_zone` | `place_zone`, `apply_zone` (versionné), `end_zone`, `reveal_zone` | Zones d'effet et pièges cachés (CM-4, YVE-73) |
| `gm_combat` | `get_table_state` + `start_combat` / `next_turn` / `end_combat` | Combat : initiative tirée par la table, fin du tour de `from_token_id`, fin (CM-4, YVE-73) |
| `gm_party_vision` | `get_party_vision` | Ce que perçoit chaque personnage sur une carte avec murs : lumière, créatures vues ou en silhouette, portes connues (MV-29) |
| `gm_door` | `get_table_state` + `update_door` / `use_door` | Ouvrir, fermer, verrouiller, révéler une porte secrète ; avec `token_id`, l'ouvrir pour un personnage, crocheter ou forcer (difficulté cachée) |
| `gm_light` | `get_table_state` + `toggle_light` / `set_ambiance` | Allumer ou éteindre une lumière (carte ou pion), ambiance de la carte |
| `gm_token_altitude` | `get_table_state` + `set_token_altitude` | Altitude d'un pion en mètres, corrigée sans règle (CDC Hauteur et altitude, HA-4) ; une chute vient de l'état posé |
| `gm_reveal_place` | `set_place_knowledge` | Carte du monde (MO-12, MO-13) : lieu du codex entendu (nom flou, emplacement approximatif) ou visité ; la table relaie au codex et prévient les écrans |
| `gm_point` | `point_on_map` | Pointer en racontant : un point `x`/`y` en cases ou le milieu d'une porte (`wall_id`), le signal du pointeur chez tous, rien de gardé ; MJ principal (CDC Dessin et pointeur, DP-10) |
| `gm_drawings` | `get_pinned_drawings` | Plan des joueurs : dessins épinglés partagés avec forme, cases et auteur, jamais un éphémère ni un privé (DP-11) |
| `gm_music` | `get_table_state` + `set_music_ambiance` | Ambiance sonore de la table (mode, ton ou taverne) ; refus `ambiance_locked` si le MJ l'a verrouillée |
| `gm_market_stalls` | `list_market_stalls` | Étals de marchand, vue du MJ (stock caché ; la difficulté du marchandage en est retirée : la table résout seule le marchandage) : pour vous seul, jamais dite aux joueurs (BU-19) ; lecture |
| `gm_market_open` | `open_market_stall` | Vous jouez le marchand : ouvre l'étal d'un marchand préparé (`element_id`) ou improvisé (`merchant`) ; opération dérivée du tour et du contenu ; MJ principal |
| `gm_market_answer` | `answer_market` | Le marchand répond : autre prix, refus, stock caché montré ou repris, prix de rachat ; refus de la table (`market_closed`…) rendu avec son code ; MJ principal |
| `gm_market_close` | `close_market_stall` | Ferme l'étal ; MJ principal |
| `gm_progression` | characters `get_campaign_progression` | XP, montée en attente et journal des attributions du groupe (XP-7) |
| `gm_propose_milestone` | characters `award_milestone` | Jalon atteint proposé au MJ humain (validé aussitôt sans MJ humain) ; opération dérivée de la proposition (XP-4) |
| `gm_party_inventory` | characters `get_party_inventory` | Sac commun, caisse commune, butins trouvés, journal des mouvements (butin, lot 2) |
| `gm_scene_loot` | codex `list_prepared_elements` (kind `loot`) | Butin préparé d'une scène, MJ seul ; un objet inconnu ne montre que son nom (BU-8) |
| `gm_give_loot`, `gm_share_loot` | characters `prepare_loot` (trouvé) / `share_loot` | MJ principal seul : donner au groupe le butin trouvé (une seule fois par campagne), le mettre en commun |

Les outils d'états, de zones et de combat manquaient au CM-4 : la recette du lot 7 l'a relevé (YVE-73). Ce sont les
outils MJ de la table, ceux du MJ IA interne, au MJ principal seul. Claude ne fournit jamais de dés (ni `dice`, ni
`rolls`, ni `manual`). L'opération dérive du membre, de la table, du curseur d'attente et du contenu : une commande
rejouée n'est appliquée qu'une fois ; une version périmée (`conflict`) est relue une fois avec la même opération.
Le combat suit le modèle de `gm_set_mode` : la passerelle relit le combat, n'envoie rien quand il n'y a rien à faire
(`applied: false` : déjà lancé, déjà fini, ou tour de `from_token_id` déjà passé) et dérive l'opération de la version
lue. Deux tours de suite sont donc deux commandes, et un tour rejoué après une réponse perdue n'en est aucune.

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

## Plusieurs Claude MJ (YVE-72, lot 5 : CM-19 à CM-21)

- **Qui est principal.** Le rôle de chaque Claude vient de la table, qui fait foi : l'hôte y choisit le principal et les
  assistants dans sa console. La passerelle garde la table et le rôle 10 s en cache. `gm_my_tables` relit toujours la
  table.
- **Assistant.** Il reçoit les outils de lecture, `gm_wait_for_event` (en lecture seule : il ne prend aucune action),
  `gm_current_state`, `gm_session_summary` et `gm_send_note`. La passerelle lui refuse `gm_narrate`, `gm_request_roll`,
  `gm_set_mode`, `gm_write_summary` et les outils d'états, de zones et de combat (`claude_assistant_only`, avec consigne)
  sans rien envoyer à la table. La table
  refuse aussi d'elle-même la narration et le résumé d'un assistant.
- **Notes.** Une note rejouée (coupure) garde son opération, dérivée du membre, de la table, du contenu et du curseur : elle
  n'est envoyée qu'une fois.
- **Relève automatique annoncée (CM-21).** Elle est décidée et appliquée par la table : voir
  `rpg-table/docs/claude-gm.md`. Le Claude écarté reçoit `claude_not_designated` (ou `no_table_session`) : sa consigne
  lui dit de s'arrêter.
- **Claude de relève : `scripts/claude_releve.py`.** C'est la décision du 25/11 : une application Claude ne peut pas être
  réveillée. Le membre lance ce script sur son ordinateur, avec son jeton personnel du hub dans `RPG_CLAUDE_TOKEN`. Le
  script n'utilise que la bibliothèque standard.
  - Il appelle `gm_my_tables` toutes les 20 s.
  - Il lance `claude -p` (Claude Code) dans deux cas, si personne n'attend sur la table pour ce membre
    (`connected` faux) :
    - la table vient de lui être confiée ;
    - ou son principal se tait depuis `--idle` s.
  - Claude Code reçoit la consigne `mj-principal`, le résumé et l'état courant (CM-10).
  - La configuration MCP est `--strict-mcp-config` avec la seule passerelle, et `--allowedTools mcp__rpg`. Elle est
    écrite dans un fichier temporaire en 0600, effacé quand Claude Code s'arrête.
  - Pas de relance en rafale : `--cooldown`.
  - La consigne (résumé et état compris) passe par l'entrée standard, jamais en argument visible dans `ps`.
  - Claude Code est arrêté quand le membre perd la main, ainsi que sur Ctrl-C, SIGTERM ou SIGHUP ; le fichier de
    configuration est alors effacé.
  - Avant toute écriture (narration, jet, mode, résumé), la passerelle relit le rôle sans cache : un principal devenu
    assistant n'écrit plus, même pendant les 10 s du cache.
  - Mode d'emploi : [guide-connecter-claude-mj.md](guide-connecter-claude-mj.md).

## Consignes de démarrage et guide (YVE-72, lot 6 : CM-16, CM-17)

- `rpg_gm_agents/claude_consignes.py` : trois versions en français et en anglais, servies comme ressources MCP
  `rpg://consignes/{mj-principal|mj-assistant|aide-joueur}/{fr|en}`.
  - Un membre MJ d'au moins une campagne voit les deux consignes MJ. Un joueur voit l'aide du joueur.
  - Lire une consigne d'un profil que le membre n'a nulle part donne `not_found`.
  - Chaque version dit le rôle, les outils et les règles : jamais de dés, jamais de difficulté cachée citée, toujours narrer
    l'issue, laisser la main lors d'une relève.
- Guide des membres : [guide-connecter-claude-mj.md](guide-connecter-claude-mj.md). Il couvre l'ajout du connecteur, le
  consentement, le lancement d'une session, les consignes, les assistants, la relève avec le script local et la
  révocation.
- Information des joueurs (§15, 25/11) : la table affiche « Le MJ de cette partie est le Claude d'un MJ de la table »
  (YVE-71). Elle affiche aussi « Changement de MJ » lors d'une relève (YVE-72).

## Limites connues (lots suivants)

- États, zones, horloge, messages privés et médias (reste de CM-4) : les outils MCP de la table existent pour le MJ IA
  interne. Ils seront exposés à Claude dans un lot suivant.

## Tests

- `tests/test_claude_play.py` : table simulée. Couvre les profils, l'absence de dé, le relais membre et table, le rejeu
  de narration, les refus avec consigne, la déduplication des jets, le mode, l'absence de table et le journal des
  lectures.
- `tests/test_claude_crew.py` (YVE-72) :
  - l'assistant suit et propose, sans jamais parler à la table ;
  - le principal lance une consigne et lit ses tables ;
  - les trois consignes par profil, avec leur contenu.
- `tests/test_claude_releve.py` (YVE-72) : le script de relève face à la vraie passerelle en mémoire. Il ne lance rien
  pour un assistant ou une table déjà menée ; il lance une fois, avec consigne, résumé et état ; il ne relance pas en
  rafale ; il lance aussitôt une table confiée ; sa configuration est privée ; il refuse de tourner sans jeton ni HTTPS.
- La chaîne réelle (passerelle → table → hub) est testée dans `rpg-table/tests/test_claude_gm_gateway_real.py`, et pour
  YVE-72 dans `rpg-table/tests/test_claude_relief_gateway_real.py`.

## XP et montée de niveau (CDC XP, lot 1, XP-4)

`gm_combat` avec `action: end` accepte `defeated` (créatures vaincues : `monster` = `monster/<slug>` de rpg-rules,
ou `cr`, et `count`) et `reason`. Quand la fin du combat est appliquée, la passerelle appelle aussitôt l'outil
`award_xp` de rpg-characters avec le jeton de service (`source: encounter`, campagne injectée, `session_ref` de la
table confiée). rpg-rules calcule l'XP, rpg-characters la partage entre les personnages de la campagne (absents
compris sauf réglage contraire) et la note au journal. L'`operation_id` dérive de la fin de combat appliquée : une
fin rejouée (`applied: false`) n'attribue rien. La réponse porte `xp` (`awarded`, `total`, `share`, `recipients`) ou
le refus (`progression_mode` pour une campagne en jalons) sans annuler la fin du combat.

Le pipeline arbitre/narrateur du MJ IA intégré ne termine pas encore les combats (voir `table-combat.md`) ;
les outils `award_xp`, `award_milestone` et `get_campaign_progression` sont au catalogue (`ENGINE`, `claude_gm`)
pour qu'il les appelle quand cette fin de combat sera spécifiée.
