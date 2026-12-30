# Mémoire de campagne (CDC « Mémoire de campagne », lots 1, 2 et 5 ; carnet du joueur, lot 2)

La mémoire vit dans le hub (MJ seul, lot 0). Ce service la **remplit** sans action du MJ et rédige les **résumés**.

## Relevé (lot 1)
- Source, MJ IA : la transcription de la session (`MemoryMessage` : actions, narration, notes du MJ IA).
- Source, MJ humain : le journal de la séance du hub (outil `read_log`, vue MJ : narrations, messages, jets). La table
  annonce la séance et chaque fin de scène par `POST /api/v1/hub-sessions/{uuid}/memory/scene-end` (identité de la
  table, allouée MJ ; refusé `409` pour une partie à MJ IA, qui a sa propre transcription).
- Par lots, en tâche de fond, jamais à chaque message : dès que `GM_AGENTS_MEMORY_BATCH_CHARS` caractères attendent
  (MJ IA), à chaque fin de scène (`POST /api/v1/sessions/{id}/memory/scene-end`, table ou MJ), toutes les 15 minutes de
  jeu par le rattrapage (MJ humain) et à la clôture de la séance. La scène est `scene/<slug>` du codex ou le titre de
  scène de la table.
- Écriture par `record_memory` (hub), clé stable `ai/<type>/<réf codex ou slug>` : un nouveau passage met à jour au lieu
  de dupliquer ; une entrée corrigée par le MJ revient `protected` et n'est jamais réécrite (MC-6).
- Fin de séance : lieux prévus par le scénario (`scenario_ref` du contexte de session du hub, ou de la fin de scène) que
  le groupe a dépassés sans y aller → `place_missed`.
- Échec du modèle ou du hub : le curseur ne bouge pas ; la boucle `GM_AGENTS_MEMORY_SWEEP_S` rattrape plus tard, et
  traite aussi les séances closes côté hub. Elle abandonne une séance après 5 échecs de suite (un nouveau tour relance)
  et ne relit plus une séance sans message depuis 14 jours (MJ humain : 14 jours après la dernière annonce de la séance
  par la table) ; sa clôture est encore lue au hub une fois par jour, pour son passage final. La clôture d'une séance active (message, ou annonce de la table, de moins de 15 min) est lue au hub à
  chaque passage de la boucle ; celle d'une séance calme, au plus toutes les 2 min (la boucle par défaut).
- Une entrée mise à jour garde sa séance et sa scène d'origine (MC-2).
- `GET /api/v1/sessions/{id}/memory` : état du relevé, MJ seul (jamais le contenu de la mémoire).

## Résumés (lot 2)
- **Résumé MJ** : toute la transcription (vue MJ) et les entrées connues → entrée `summary` du hub,
  clé `ai/summary/session-<uuid hub>`, MJ seul.
- **Résumé joueurs** : deux à quatre phrases rédigées à partir de la **seule vue joueurs** (messages ou entrées du journal
  publics) : un
  secret du MJ n'entre jamais dans la requête (MC-8). Gardé ici (`campaign_recap`), une fois par séance.
- Lecture : `GET /api/v1/sessions/{id}/recap` (résumé de la séance close précédente de la campagne ; table pour un membre
  avec `subject_sub`, ou utilisateur membre) et `GET /api/v1/campaigns/{uuid}/recap` (dernier résumé), joueurs compris.
- Le narrateur du MJ IA reçoit ce résumé joueurs (« PREVIOUSLY IN THE CAMPAIGN ») ; il ne lit jamais la mémoire
  complète, car toute sa narration part aux joueurs (décision du 28/11/2026).
- Voix et lecture en début de séance : côté rpg-table (voix Piper en direct de rpg-media).

## Entre deux séances (lot 5)
Code : `rpg_gm_agents/agents/next_session.py`. Tests : `tests/test_campaign_suggestions.py`.
- **Suggestions au MJ** (MC-17) : en fin de séance, après les résumés, les pistes (`lead`) et lieux ratés (`place_missed`)
  encore ouverts, de l'IA comme du MJ, avec pour chacun une proposition de l'IA pour le remettre en jeu → entrée
  `summary` du hub « Pistes pour la prochaine séance », clé `ai/summary/next-session-<uuid hub>`, MJ seul, une fois par
  séance (rien d'ouvert : l'entrée le dit). Le MJ humain la lit dans sa vue mémoire, le MJ IA avec les outils de mémoire.
  Le modèle en échec : la liste est écrite sans propositions. Corrigée par le MJ, elle n'est plus réécrite.
- **Préparation d'avance** (MC-18) : le passage retient au plus 5 scènes du scénario (table `next_session_preparation`) :
  la scène qui suit le lieu prévu le plus avancé déjà visité, puis celles des lieux ratés et des pistes (scène ou lieu du
  scénario). L'agent de préparation (`PreparationService`, comme `prepare --scene`) passe ensuite sur ces scènes, **après**
  le passage de mémoire et hors de son verrou, dans la langue de la préparation (`GM_AGENTS_PREPARER_LANG`) et jamais
  dans celle de la séance : le contenu préparé est celui de l'univers de base, commun à toutes les campagnes. La mémoire
  choisit quoi préparer, elle n'entre jamais dans ce contenu. Une scène déjà prête et inchangée ne coûte aucun appel au
  modèle. Une scène en échec (codex, scope `codex:prepare` absent, budget) reste en attente : le rattrapage la reprend,
  5 fois au plus. Suivi dans l'état du relevé (`next_session_preparation`).

## Carnet du joueur (CDC « Carnet du joueur », lot 2)
Code : `rpg_gm_agents/notebook.py`, `rpg_gm_agents/agents/notebook_keeper.py`. Tests : `tests/test_notebook_auto.py`.
- À chaque lot du relevé, un second appel au modèle de mémoire lit **seulement la partie publique** du lot (messages
  `all`, jamais `gm`) et la projection joueur du codex pour la campagne (PNJ et lieux prévus révélés, champs révélés,
  `GM_AGENTS_CODEX_PLAYER_VIEW=projection` ; sans elle, aucune fiche du codex n'est lue). Il relève PNJ rencontrés, lieux
  visités, quêtes et pistes, objets importants (CJ-2, CJ-3), avec ce que le personnage sait (CJ-9). Le modèle ne voit
  jamais un identifiant du codex : un id donnerait un nom non révélé.
- Écriture : `record_notebook_entry` de rpg-characters (contrat du lot 0, `docs/notebook.md`), une entrée par personnage
  **présent** (participants joueurs de la séance du hub ; séance close, les PJ de la séance du MJ IA). Un absent ne reçoit
  rien.
- Le code choisit la référence : entité révélée → `codex:npc/<slug>` ou `codex:location/<slug>` (la table en tire le
  portrait par la projection joueur) ; sinon `codex:noted_<kind>/<slug>`. Un nom révélé plus tard remplace la description
  dans la même entrée (« le marchand balafré » → « Tobias »).
- Pas de doublon : table `notebook_auto_entry` (campagne, personnage, référence) ; une entrée inchangée n'est pas
  renvoyée. Conséquence voulue : une entrée supprimée par le joueur ne revient que si ce que le personnage sait change.
- Un appel au modèle par carnet différent : les personnages aux entrées identiques en partagent un ; ce qu'un personnage
  a appris (séance où un autre était absent) n'est jamais montré pour le carnet d'un autre.
- Un échec (modèle, budget, service, base) n'arrête jamais le relevé de la mémoire : compté dans l'état du relevé
  (`notebook_written`, `notebook_rejected`, `notebook_failed`). Le carnet puise dans le budget du passage, jamais en plus.
- Limites connues : la référence d'un PNJ révélé sans son nom (`codex:npc/<slug>`) est celle que la projection du codex
  donne déjà aux joueurs ; une partie à MJ humain n'a pas de séance du MJ IA, sa passe finale après clôture n'écrit donc
  rien dans les carnets (les passes de fin de scène, elles, écrivent).

## Monde partagé (CDC « Partage d'univers », lot 3)
Code : `rpg_gm_agents/shared_world.py`, `rpg_gm_agents/agents/world_events.py`. Tests : `tests/test_shared_world.py`.
Règles côté codex : `rpg-codex/docs/shared-world.md`.
- **Propositions** (PU-9) : en fin de séance, après les suggestions, les faits (`fact`) relevés ou corrigés pendant la
  séance sont lus par le modèle de mémoire, qui garde ceux qui changent le monde de tous (dragon tué, ville détruite, roi
  renversé) et écrit titre, résumé pour les autres MJ et rumeur. Ils partent au codex (`propose_world_events`) comme
  propositions pour le MJ de la campagne : seul son MJ humain les rend officiels (Studio). Le modèle ne voit aucun id ; le
  code ajoute l'élément du fait (`codex:npc/…`, jamais un élément de scénario) et une clé tirée de l'entrée de mémoire, qui
  empêche de proposer deux fois la même. Campagne hors d'un monde partagé, ou séance sans fait : aucun appel au modèle.
- **Nouvelles** (PU-10) : au premier tour de narration d'une séance du MJ IA (jamais une consultation ni un tour à MJ
  humain, qui lit les siennes dans le Studio), les nouvelles officielles des autres campagnes que la campagne n'a pas vues
  sont lues (`get_world_news`), gardées pour toute la séance (table `world_news_delivery`), puis marquées vues jusqu'à la
  dernière transmise : ce qui dépasse le contexte (1 500 caractères) reste pour la séance suivante. Seule la **rumeur**
  entre dans le contexte du narrateur, entre balises (« NEWS FROM THE WIDER WORLD ») ; le résumé destiné aux MJ n'y entre
  jamais, puisque toute narration part aux joueurs. Codex indisponible : la séance continue sans nouvelles, qui restent à
  voir.
- Droits : la délégation `read` que le hub donne au MJ IA sur la campagne suffit, avec le scope `codex:write` de son jeton.

## Réglages
`MODEL_MEMORY` (sinon le modèle du narrateur), `GM_AGENTS_MEMORY_MAX_TOKENS` / `_MAX_EUR` (plafond d'un passage ; la
dépense est suivie dans l'état du relevé, jamais imputée au plafond de la séance), `GM_AGENTS_MEMORY_BATCH_CHARS` (0 : fin de scène et de séance seulement),
`GM_AGENTS_MEMORY_SWEEP_S` (0 : pas de rattrapage automatique).
