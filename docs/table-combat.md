# Combat côté table : ce que table sait faire et ce que gm-agents câble

## Ce que rpg-table expose (lu dans rpg-table : docs/combat.md, docs/api-mcp.md, rpg_table/mcp/server.py, rpg_table/realtime.py)

* MCP (et REST/WS, même autorité) : `start_combat(session_id, operation_id, expected_version, token_ids)`, `next_turn`, `end_combat`,
  `move_token`, `roll`, `get_table_state`. Scope `table:write` ET « MJ courant » : le jeton de service de gm-agents porte le rôle
  `gm` de la campagne (`token_use=service` n'est accepté que pour `gm`) et `table:write` est déjà alloué.
* `start_combat` tire lui-même les initiatives (dés autoritaires, reçus et événements `roll`/`state.updated` journalisés dans la même
  transaction), depuis les fiches characters (PJ) et stat blocks codex (PNJ). Donnée absente : 422 `insufficient_data`, aucun jet.
  Un combat déjà en cours : 409.
* Les jetons doivent déjà exister sur la carte. **Le MCP ne sait pas créer de jeton** (seul REST `POST /tokens`, `table:write`, que
  gm-agents n'appelle pas : son client table est MCP-only).

## Ce que gm-agents câble (`rpg_gm_agents/table_combat.py`)

Action déclenchée par le MOTEUR, pas un outil du LLM (aucun outil `start_combat` n'existe côté modèle) :

1. En tour `ai_gm` d'intention `action` sur une partie liée à une table, le moteur lit `get_table_state` (lecture seule, aucun appel
   LLM) et donne à l'arbitre des faits de scène : « combat en cours » ou la liste des NOMS des jetons PNJ/monstre PUBLICS (jamais
   d'identifiants, jamais de jeton caché).
2. L'arbitre peut déclarer `starts_combat: true` et `combatants: [noms exacts]` dans sa sortie structurée (champs optionnels,
   défaut faux). Ce n'est qu'une déclaration non fiable.
3. Après les effets, le moteur : relit l'état, résout les noms vers de vrais jetons publics `codex:*`, ajoute les jetons des PJ de la
   session (le PJ qui agit doit avoir un jeton), puis appelle `start_combat` avec `expected_version` lu et un `operation_id`
   déterministe (`uuid5(session, tour)`) : un rejeu rend le même reçu, jamais un second combat.
4. Résultat : la table émet elle-même ses événements (`roll` d'initiative, `state.updated` `combat.start`) ; le narrateur reçoit le
   fait `combat_started` (noms des adversaires, sans ordre ni chiffres) et la mémoire de session note `[combat started]`.

Garde-fous : mode `ai_gm` uniquement (MJ humain : jamais) ; jamais déclenché directement par un texte de joueur (seule la sortie validée de
l'arbitre compte ; voir « Risque résiduel » : le texte du joueur influence cette sortie) ; un seul essai par tour ; aucun appel LLM supplémentaire (un `get_table_state` + un `start_combat`) donc aucun
budget jetons/euros consommé ; la garde d'autorité du tour s'applique avant ; un refus de la table ne fait jamais échouer le tour
mais produit `resolution.warning` (visibilité `gm`) `{code: "combat_not_started", reason, unresolved}` avec `reason` parmi
`combat_in_progress`, `actor_token_missing`, `no_npc_token`, `table_state_unavailable`, `table_not_linked` ou le code de la table
(`insufficient_data`, `conflict`…). Aucun nouveau nom d'événement n'est ajouté (le client SSE de table rejette les inconnus).

## Risque résiduel : déclaration `starts_combat` influencée par un joueur

Le LLM de l'arbitre lit le texte du joueur : un joueur peut donc, par formulation (« j'attaque le gobelin », ou une injection de
prompt), l'amener à déclarer `starts_combat: true`. Ce risque n'est pas supprimé, il est BORNÉ par le moteur, qui ne fait jamais
confiance à la déclaration :

* mode `ai_gm` uniquement, vérifié par la garde d'autorité du tour contre le hub (un MJ humain n'est jamais concerné) ;
* les adversaires sont résolus contre les jetons PNJ/monstre PUBLICS réellement présents dans l'état de la table (relu par le moteur) :
  un nom inventé ou un jeton caché ne peut pas être engagé, et aucun jeton n'est créé ;
* `start_combat` n'est appelé qu'une fois par tour, avec `expected_version` lu et un `operation_id` déterministe (`uuid5(session,
  tour)`) : un rejeu ou une double déclaration ne démarre jamais deux combats ; la table refuse (409) si un combat est déjà en cours ;
* la table tire elle-même les initiatives (dés autoritaires) ; le LLM ne fournit ni jet ni ordre ;
* un refus ne fait pas échouer le tour (`resolution.warning` visible du MJ).

Conséquence acceptée : un joueur malveillant peut déclencher l'ouverture d'un combat contre des PNJ déjà posés sur la carte, dans une
partie à MJ IA, au plus une fois par tour d'action. Il ne peut ni choisir l'issue, ni créer de jeton, ni agir hors `ai_gm`. Si ce
niveau est jugé trop permissif : exiger une confirmation du MJ humain avant `start_combat` (non implémenté).

## Ce qui manque côté table (contrat proposé, NON implémenté dans table)

1. **MCP `create_token`** (`session_id`, `operation_id`, `expected_version`, `source_ref` `codex:npc/<slug>|codex:monster/<slug>`,
   `name`, `x`, `y`, `size`, `visibility`) : même autorité/DTO que `POST /tokens`. Sans lui, un MJ IA ne peut engager un adversaire que
   si un humain a déjà posé son jeton ; sinon `no_npc_token`. gm-agents l'appellerait depuis le même moteur, sur une décision déclarée de
   l'arbitre (nom du PNJ du codex), avec un `operation_id` déterministe.
2. **Avancer le combat** : `next_turn` / `end_combat` existent mais gm-agents ne les appelle pas (hors périmètre ici : décider quand
   finir un combat est une décision de jeu à spécifier). À brancher de la même façon (déclaration + moteur).
3. **Événements** : pour voir ces tentatives côté table, `agent_client.EVENTS` devrait accepter un nom dédié (ex. `combat.not_started`).
   Aujourd'hui `resolution.warning` (MJ) porte l'information.
4. Non vérifié ici : le parcours réel gm-agents -> table `start_combat` (pile réelle du dépôt non démarrable dans cet environnement,
   voir le compte rendu) ; la preuve actuelle est contre un MCP table simulé fidèle au contrat lu dans rpg-table.
