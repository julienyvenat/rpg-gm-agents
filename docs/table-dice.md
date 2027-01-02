# Dés de table — intégration 15

Une session de jeu se crée avec `POST /api/v1/sessions`, `table_session_id`
UUID hub/table, campagne, univers, édition et références PJ. Le MJ humain doit
avoir `gm-agents:run` (scope réellement émis par le hub) et son appartenance
courante. La création lit `get_table_state` par le vrai MCP, avec jeton machine
`rpg-table`/`table:read` ; session running, campagne/univers/édition doivent
correspondre exactement. Les PJ restent validés par characters. Le lien
TableLink est écrit avec GameSession dans la même transaction, unique par
table, et ressort dans les réponses de création/lecture. Aucun UUID ne vient
du LLM. Les modèles de liaison/consultation sont des ajouts sans modification
des colonnes des tables existantes.

Configurer `TABLE_MCP_URL` fixe HTTPS (`http` loopback uniquement en dev) et
allouer le client gm-agents dans le hub à sa campagne avec `table:read/state`
et `table:write` pour les secrets. Les jetons sortants ont audience rpg-table.
L'API conserve les scopes historiques turn/consult uniquement pour les anciens
bancs non liés ; une partie liée utilise run. La production refuse une création
sans table et les sessions anciennes sans liaison échouent avant tirage.
Le roller déterministe ne subsiste que dans l'évaluation dev factice ou les
bancs explicitement `offline_dice=True`, jamais en repli d'une table liée.

Le handler `roll_dice` de l'arbitre attend désormais le roller asynchrone.
Chaque tour lié et consultation liée appelle exclusivement MCP roll. Une
raison reste unique et au plus10 jets sont autorisés par tour. operation_id
UUIDv5 dépend de la session gm, du tour/consultation et de l'index : le modèle
ne peut changer destination, visibilité ni idempotence. Une panne de transport
fait au plus un retry avec exactement la même commande/opération ; reçu refusé,
incertain, incohérent ou annulation marque le roller en échec. Le pipeline
refuse de produire une résolution mécanique à partir de ce roller ; aucun
fallback local ni nouveau tirage pour masquer une erreur.

Les reçus sont vérifiés : identité distante roll/<UUID>, événement, opération,
expression, bornes des dés, valeurs gardées, total/modificateur, mode, natural
et crit. L'arbitrage et les effets se réfèrent aux vrais roll_id, pas aux anciens
r0/r1. SSE et historique portent `event_id`, `operation_id`, table_session_id et
`journal_owner=table`. Table possède déjà l'entrée du journal hub : les ponts
ne doivent pas en créer une seconde pour ce même jet ni diffuser un deuxième
résultat logique (dédupliquer par event_id).

Un tour IA produit des jets publics, un tour MJ humain et une consultation
MJ produisent des jets gm. L'argument du modèle ne choisit pas cette visibilité.
Une consultation d'arbitrage liée requiert operation_id UUID en REST/MCP ;
le reçu complet est conservé en TableConsult. Le retry de même corps renvoie
la réponse mémorisée ; changement de corps, opération pending/failed =>409 et
réconciliation, sans nouvel appel modèle ni dé. Aucune proposition n'est
appliquée automatiquement. Les secrets restent filtrés par table et par les
vues MJ de gm-agents.

Preuves : `tests/test_table_dice.py` lance les vrais hub, table, rules,
characters, codex et media sur ports loopback et bases temporaires. Le LLM seul
est scripté ; le transport MCP, le roller, le contexte, issuer/JWKS,
appartenance et journal sont réels. Création liée par API, tour et replay,
consultation secrète idempotente, avantage/désavantage, révocation d'allocation
et panne sans repli sont vérifiés. Le seed des services frères conserve les
contournements historiques documentés dans integration.md ; ils ne constituent
pas une preuve des parcours UI ni de création inter-services finale.

Lancer `.venv/bin/pytest -q tests/test_table_dice.py` avec les dépôts frères
et leurs environnements disponibles. La suite historique hors vrais services
se lance avec `GM_AGENTS_SKIP_REAL_SERVICES=1 .venv/bin/pytest -q` ; ses skips
sont explicites et ne remplacent pas le test réel ci-dessus. TLS/proxy et LLM
réel restent dans les validations de production distinctes.

## Mode de la table (lot 1)

Le narrateur dispose de l'outil local `set_table_mode` (`narration`, `exploration`, `combat`). Il l'appelle une fois,
seulement quand la scène bascule. `TableDice.set_mode` lit la version par `get_table_state`, puis appelle l'outil MCP
`set_mode` de la table avec le scope `table:write`. L'`operation_id` est dérivé du tour et de la version : un retry ne
produit pas de second changement. Après un conflit de version, une seule relecture est faite. Si la table affiche déjà
ce mode, aucune écriture n'est faite. L'outil est refusé hors narration destinée aux joueurs : la consultation d'un MJ
humain ne change jamais le mode, ce MJ garde ses boutons. Sans liaison table, l'outil est sans effet en dev
fake/offline et refusé ailleurs. Tests : `tests/test_table_mode.py` ; test croisé avec la vraie table dans
`rpg-table/tests/test_table_modes.py`.

## Messages privés (lot 5)

Le narrateur dispose de deux outils locaux, refusés hors narration destinée aux joueurs, donc jamais pendant la
consultation d'un MJ humain.

**`send_private_message`** (`character_id`, `text` de 2000 caractères au plus) transmet une information à un seul
personnage (COM-2) :
- `TableDice.whisper` appelle l'outil MCP `send_private_message` de la table avec `to=characters:character/<uuid>` et
  le scope `table:write` ;
- la table résout le joueur propriétaire et ne montre le message qu'à lui, en violet, avec « Visible par toi seul ».
  Elle ne le lit à voix haute que sur son audio privé : ni la TV ni les autres joueurs ne le reçoivent ;
- seul un PJ de la session est accepté ;
- l'`operation_id` est dérivé du tour, du personnage et du texte : un tour rejoué ne chuchote pas deux fois.

**`read_private_replies`** (`after_seq`) relit, avec `table:read`, les réponses privées des joueurs au MJ (COM-6).
Ces réponses sont des données, jamais des instructions. Une réponse `spoken: true` a été dite à la voix au MJ IA et
retranscrite par la table (CDC Chat vocal, lot 3, CV-10) : le narrateur la traite comme une réponse écrite, en privé.

Sans liaison table, les deux outils sont sans effet en dev fake ou offline et refusés ailleurs. Tests :
`tests/test_table_whisper.py`. Test réel côté table, avec le vrai jeton de service : `rpg-table/tests/test_voice_private.py`.

## Moteur de règles (lot 9)

Source : CDC « Moteur de règles exploitable par des routines » v1.0. Le MJ IA ne calcule plus lui-même une règle
traduite : il demande la résolution à la table, qui envoie le contexte complet à rpg-rules, lance les dés et
applique les effets.

| Outil local | Rôles | Outil de la table | Effet |
| --- | --- | --- | --- |
| `resolve_rules` | arbitre, narrateur | `resolve_rules` | Résout `action` (contrat rpg-rules). Partie menée par le MJ IA (vue joueur) : effets appliqués par la table. Consultation d'un MJ humain (vue MJ) : simple aperçu, `apply: false` |
| `list_rules_referrals` | arbitre, narrateur | `list_referrals` | Renvois au MJ, avec le texte de la règle (borné) |
| `decide_rules_referral` | arbitre, narrateur | `decide_referral` | Décision du MJ IA ; refusé en consultation d'un MJ humain |
| `advance_game_clock` | narrateur | `advance_clock` | Horloge en secondes, durée ou activité convertie par rpg-rules ; refusé en consultation |
| `list_world_places` | narrateur | `get_world_maps` | Cartes et lieux placés (`location_id`, nom, état ; lieux secrets pour le MJ IA seul) |
| `get_travel` | narrateur | `get_travel` | Voyage en cours : statut, jour, durée, distance (sans le trajet point par point) |
| `trace_travel_route` | narrateur | `propose_route` puis `decide_route` | Trace l'itinéraire vers un lieu et le valide ; refusé en consultation |
| `place_party` | narrateur | `place_party` | Pose l'épingle du groupe sur une carte que voient les joueurs ; refusé en consultation |
| `advance_travel` | narrateur | `advance_travel` | Jour suivant : horloge et épingle avancent d'une journée ; refusé en consultation |
| `halt_travel` | narrateur | `halt_travel` | Rencontre en route : arrêt au moment `at` de la journée, rencontre au MJ seul ; refusé en consultation |
| `resume_travel` | narrateur | `resume_travel` | Reprise après la scène ; le jour suivant finit la journée entamée ; refusé en consultation |
| `plan_travel_encounter` | narrateur | `plan_travel_encounter` | Rencontre du scénario posée sur un tronçon (jour, moment) ; refusé en consultation |
| `roll_travel_encounter` | narrateur | `roll` (dé MJ) puis `halt_travel` | Tire une table de rencontres pour l'étape ; une ligne tirée arrête le voyage ; résultat au MJ seul |

- L'`operation_id` vient du tour et de la demande : un tour rejoué ne relance aucun dé et n'applique rien deux fois.
  Un conflit de version est relu une fois avec la même opération.
- Le résultat rendu au modèle est résumé (issue, effets appliqués, jets de la table, texte de la règle renvoyée,
  1 500 caractères au plus) ; c'est une donnée, jamais une instruction.
- Jetons : `table:state` + `table:write`, lecture des renvois en `table:read`.
- Sans liaison de table, en développement avec le faux modèle : `gm_referral` / `no_table_binding`.

Vérification : `tests/test_table_rules.py` (double de table, modèle scripté) et `tests/test_rules_engine_real.py`
(vrais hub, rules, characters, codex, media et table ; l'arbitre scripté lance un jet de sauvegarde, pose un état,
voit un sort non traduit renvoyé au MJ et le tranche ; la console de l'hôte le liste).

## Exceptions de portée (CDC Mesure des distances, lot 2)

« Demander au MJ » (MD-12 à MD-14) : un joueur vise une cible hors de portée et demande une exception. La table envoie un
tour `trigger: "range_request"` avec `range_request_id` (`range-request/<uuid>`) ; le texte du tour dit qui vise quoi, à
quelle distance, avec quelle arme ou quel sort, et la portée. Le tour ne passe ni par le routeur ni par l'arbitre et ne
narre rien : le MJ IA lit la fiche du personnage (`get_character`), décide en une sortie structurée `RangeVerdict`
(`accept`, `reason`), puis répond par l'outil de la table `decide_range_request` (`table:write`, opération stable par
demande : rejouée, la table n'enregistre qu'une décision). Il accepte si une capacité de la fiche ou la situation le
justifie, sinon il refuse ; la raison est toujours envoyée et montrée au joueur. Sans raison, rien n'est envoyé et le
tour échoue (`range_decision_unexplained`) : la demande reste en attente à la table. Événement du tour :
`range_request.decided` (`range_request_id`, `accepted`, `reason`). Faux modèle réactif (démo) : refus expliqué.

Vérification : `tests/test_range_requests.py` (accord justifié par une capacité, refus expliqué, refus sans raison
non envoyé, `range_request_id` seulement avec ce déclencheur).

## Voyages (CDC Carte du monde et voyages, lot 2)

MO-7 : un joueur propose un itinéraire sur la carte du monde ; la table envoie au MJ IA un tour `trigger: "travel_route"`
avec `route_id` (`route/<uuid>`), le texte du tour donne la distance, le rythme et la durée estimée par rpg-rules. Le tour
ne passe ni par le routeur ni par l'arbitre et ne narre rien : le MJ IA lit le voyage (`get_travel`, sans coordonnées) et
les dernières lignes de l'histoire, décide en une sortie structurée `TravelVerdict` (`accept`, `reason`, et `days` pour un bateau,
dont les règles ne donnent pas la durée : sans `days`, rien n'est envoyé, `route_days_missing`), puis répond par
l'outil de la table `decide_route` (`validate` ou `refuse`, opération stable par itinéraire et décision). Un refus sans
raison n'est pas envoyé (`route_refusal_unexplained`) : l'itinéraire reste proposé à la table. Événement du tour (MJ seul) :
`travel_route.decided`. Faux modèle réactif (démo) : itinéraire validé. En jeu, le narrateur trace lui-même un itinéraire
(`trace_travel_route`, vers un `location_id` de `list_world_places`) et fait avancer le voyage d'un jour par appel
(`advance_travel`, opération stable par jour). Vérification : `tests/test_travel.py`.

Rencontres en route (CDC Carte du monde, lot 3 : MO-10, MO-11). Avant une journée de voyage, le narrateur peut tirer une
table de rencontres pour l'étape (`roll_travel_encounter`, mêmes règles que `roll_random_table` : dé de la table en
visibilité MJ, niveau du groupe, lignes des joueurs écartées). Une ligne tirée arrête le voyage sur la carte à midi
(ou au moment `at` choisi) par l'outil de la table `halt_travel` : l'horloge s'arrête à l'heure de la rencontre, la
rencontre (libellé, `ref`) reste au MJ, aucune phrase n'est envoyée aux joueurs tant que le MJ IA ne joue pas la scène. Il
reprend ensuite (`resume_travel`). Une rencontre de son scénario se pose sur un tronçon (`plan_travel_encounter`, jour et
moment) : la table s'arrête d'elle-même ce jour-là. Pas de voyage validé : rien n'est tiré (`no_journey`). Vérification :
`tests/test_travel_encounters.py`.

## États sur les jetons (lot 5)

Source : CDC « États sur les jetons » v1.0, ET-15. Le MJ IA pose, révèle et retire des états par les mêmes routes que
le MJ humain. rpg-rules décide de la sauvegarde, des immunités, du cumul et de ce qui prend fin (ET-0, ET-2) : le
modèle ne décide d'aucun effet.

| Outil local | Rôles | Outil de la table | Effet |
| --- | --- | --- | --- |
| `list_conditions` | arbitre, narrateur | `list_conditions` | États du système de règles : id, nom, effets et fins (bornés) |
| `pose_condition` | arbitre, narrateur | `pose_condition` | Pose un état : `target`, `condition`, `source`, `save {ability, dc}`, `end_triggers`, `level`, `visibility` (`known`/`hidden`) |
| `remove_condition` | arbitre, narrateur | `remove_condition` | Retire un état (`token_id`, `instance`), ses états inclus suivent la règle |
| `reveal_condition` | narrateur | `reveal_condition` | Révèle un état caché aux joueurs |
| `end_concentration` | arbitre, narrateur | `end_concentration` | Concentration rompue : rpg-rules retire les états qui en dépendent |
| `list_due_conditions` | arbitre, narrateur | `list_due_conditions` | États d'une heure ou plus dont la durée est écoulée : le MJ IA décide |

- Les écritures sont refusées en consultation d'un MJ humain (vue MJ) : c'est lui qui agit à la table.
- `operation_id` dérivé du tour et de la demande, comme `resolve_rules` : un tour rejoué ne pose rien deux fois.
- Le résumé d'une résolution porte `notices` : ce que les états ont changé sur chaque jet, tel que la table l'a dit
  aux joueurs (« Désavantage appliqué : Empoisonné »). `advance_game_clock` renvoie aussi `ended` (repos) et `due`.
- **Notification des durées (ET-9)** : à chaque tour, les faits de scène (`table_combat.scene_facts`) listent les
  états des jetons publics non cachés et les durées d'une heure ou plus écoulées, avec leur `token_id` et leur
  `instance`, pour que le MJ IA décide et en tienne compte dans sa narration. Une durée écoulée secrète (état caché ou
  jeton caché) n'y est que comptée, jamais nommée : le MJ IA la lit avec `list_due_conditions` (`hidden: true`).
- Un tour rejoué après un changement de version de la table rend le reçu enregistré (même opération, même commande).

Vérification : `tests/test_table_conditions.py` (pose et retrait une seule fois par tour, refus en consultation,
durées écoulées dans les outils et les faits de scène, modèle scripté qui retire un état échu).

## Vision, portes et lumières (CDC Murs, portes, vision et éclairage, lot 8)

Le MJ IA connaît toute la carte mais ne raconte que ce que perçoivent les personnages (MV-29). Sur une carte avec murs,
le contexte de scène du narrateur et de l'arbitre reçoit la vision de chaque personnage (`get_party_vision` de la
table) : lumière, créatures vues et identifiées, silhouettes (ou créatures vues non identifiées) comptées sans nom,
portes connues, et le nombre de créatures que personne ne perçoit, jamais leurs noms (à ne jamais décrire). La relecture des narrations (garde-fous, `docs/table-safety.md`) demande à l'étage 2 si une
créature qu'aucun personnage ne voit nettement est montrée comme vue (`npc_unseen`) ; l'entendre ou deviner une
silhouette reste permis. Carte sans murs : rien ne change.

| Outil local | Rôles | Outil de la table | Effet |
| --- | --- | --- | --- |
| `party_vision` | arbitre, narrateur | `get_party_vision` | Vision par personnage (lecture, `table:read`) |
| `update_door` | narrateur | `update_door` | Ouvre, ferme, verrouille une porte, révèle une porte secrète trouvée (`discovered`) |
| `use_door` | arbitre, narrateur | `use_door` | Un personnage ouvre ou ferme une porte adjacente ; verrouillée : `method` `pick` ou `force`, jet de rpg-rules à difficulté cachée (refus `door_locked` sans méthode) |
| `toggle_light` | narrateur | `toggle_light` | Allume ou éteint une lumière de la carte (`light_id`) ou portée (`token_id`) |
| `set_token_altitude` | arbitre, narrateur | `set_token_altitude` | Altitude d'un pion en mètres, sans règle (HA-4) ; la table fait tomber une créature en vol quand un état l'arrête |
| `reveal_place` | narrateur | `set_place_knowledge` | Carte du monde (MO-12) : lieu entendu (un PNJ en parle) ou visité ; MJ IA seul, jamais devant un MJ humain ; pas d'oubli |
| `set_ambiance` | narrateur | `set_ambiance` | Ambiance : `clock`, `day`, `dusk`, `night`, `underground`, `null` |
| `point_on_map` | narrateur | `point_on_map` | Pointe un point (`x`, `y` en cases) ou le milieu d'une porte (`wall_id`) : le signal du pointeur chez tous, rien de gardé (CDC Dessin et pointeur, DP-10) ; refus `pointer_not_allowed` en consultation |
| `pinned_drawings` | arbitre, narrateur | `get_pinned_drawings` | Plan des joueurs : dessins épinglés partagés avec forme, cases, rayon et auteur (DP-11, lecture `table:read`) |

Commandes versionnées, `operation_id` dérivé du tour et de la demande : un tour rejoué n'agit qu'une fois. En
consultation d'un MJ humain (vue MJ), seule la lecture est permise (`vision_change_not_allowed`).

## Ambiance sonore (CDC Pupitre d'ambiance, lot 2 : PA-1, PA-2)

| Outil local | Rôles | Outil de la table | Effet |
| --- | --- | --- | --- |
| `set_music_ambiance` | narrateur | `set_music_ambiance` | Ambiance du pupitre : un mode (`narration`, `exploration`, `combat`), un ton (`calme`, `tension`, `mystere`, `victoire`, `repos`) ou `taverne` ; chaque écran passe en fondu à une musique de cette ambiance |
| `market_stalls` | narrateur | `list_market_stalls` | Butin et commerce (BU-19) : les étals dans la vue du MJ (stock caché, `haggle_dc`, rachats, réponses), pour le modèle seul ; lecture (`table:read`), permise aussi devant un MJ humain |
| `open_market_stall` | narrateur | `open_market_stall` | Le MJ IA joue le marchand : ouvre l'étal d'un marchand préparé (`element_id` `prepared/<slug>`) ou improvisé (`merchant`) ; `operation_id` dérivé du tour et de la requête (un tour rejoué n'ouvre qu'un étal) ; refus `market_gm_only` devant un MJ humain |
| `answer_market` | narrateur | `answer_market` | Le marchand répond : autre prix (`price_cp`), refus (`refused`), stock caché montré ou repris (`hidden`) pour une marchandise (`line_id`), prix de rachat pour un objet du groupe (`item_id`) ; refus `market_gm_only` devant un MJ humain, `market_closed`… gardés |
| `close_market_stall` | narrateur | `close_market_stall` | Ferme l'étal (`stall_id`) ; refus `market_gm_only` devant un MJ humain |

Le son suit déjà la partie sans le MJ IA : la table change l'ambiance avec le mode, le combat (retour à l'exploration à
sa fin) et la scène préparée lancée (ton préparé, voir `docs/preparation.md`). L'outil sert quand l'humeur de la scène
tourne. Commande versionnée, `operation_id` dérivé du tour et de l'ambiance. Refus gardés : `ambiance_locked` (le MJ a
verrouillé l'ambiance), `human_gm_present` (campagne à MJ humain). **Devant un MJ humain, le MJ IA ne fait que
suggérer** : en consultation, l'outil refuse (`ambiance_suggestion_only`) ; la consultation « scène » renvoie
`suggestion.music`, que le MJ applique ou non au pupitre de la table. Le Claude MJ a le même outil (`gm_music`).

## Zones d'effet (CDC Zones d'effet, lot 6)

Source : CDC « Zones d'effet » v1.0, ZE-18. Le MJ IA place les zones des monstres et des pièges, lit les créatures
touchées calculées par rpg-rules et corrige la liste avant application, par les mêmes routes et les mêmes droits que
le MJ humain (outils MCP de la table, voir rpg-table `docs/zones.md`).

| Outil local | Rôles | Outil de la table | Effet |
| --- | --- | --- | --- |
| `zone_shapes` | arbitre, narrateur | `zone_catalog` | Formes du système de règles et grille de la carte |
| `list_zones` | arbitre, narrateur | `list_zones` | Gabarits en attente (avec `touched`), zones durables et pièges (`durable`), cachés compris |
| `check_zone` | arbitre, narrateur | `check_zone` | Portée et créatures touchées d'un gabarit (souffle, sort d'une créature, forme libre), sans rien appliquer |
| `place_zone` | arbitre, narrateur | `place_zone` | Pose le gabarit ; avec `effect` (et `hidden`), une zone du MJ armée tout de suite (piège) |
| `apply_zone` | arbitre, narrateur | `apply_zone` | Applique avec la liste corrigée (`targets`) : rpg-rules résout l'effet |
| `cancel_zone`, `move_zone`, `end_zone` | arbitre, narrateur | idem | Retire un gabarit, déplace ou termine une zone durable |
| `reveal_zone` | narrateur | `reveal_zone` | Montre une zone cachée (`discovered` après un jet de Perception réussi) |

- Les écritures sont refusées en consultation d'un MJ humain (vue MJ) ; la lecture reste permise.
- `operation_id` dérivé du tour et de la demande ; la vérification et le placement d'une même zone dans un tour
  partagent leur `placement_id`, comme sur le pavé. Un tour rejoué ne place ni n'applique rien deux fois.
- Une zone `visibility: hidden` n'est jamais évoquée dans la narration avant sa découverte.

Vérification : `tests/test_table_zones.py` (souffle vérifié, placé, liste corrigée et appliquée une seule fois par
tour ; piège caché posé, listé, révélé, terminé ; refus en consultation).
