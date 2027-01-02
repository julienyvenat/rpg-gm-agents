# Identité des PNJ : l'architecte d'univers

CDC « Identité visuelle et sonore des PNJ et monstres » v1.0, lot 3 (ID-3, ID-9 ; génération automatique, confirmation
humaine). Code : `rpg_gm_agents/identity_service.py` (file, jobs, propositions), `rpg_gm_agents/agents/identity.py`
(consignes du modèle, demandes à media). Tests : `tests/test_npc_identity.py`, et `tests/test_preparer_media.py` pour
les répliques de scénario. Contrat du codex : `docs/npc-identity.md` et `docs/universe-chat.md` (liste de tâches) de
rpg-codex.

## Déclenchement

Le codex met les tâches en file, sans action du créateur :

| Tâche | Quand (codex) | Ce que fait l'architecte |
| --- | --- | --- |
| `npc_portrait` | création d'un PNJ, relance du portrait | le modèle écrit une description, un `subject` et un `world_style` (voir ci-dessous) ; media produit `GM_AGENTS_IDENTITY_CANDIDATES` portraits (3 par défaut, un par seed) |
| `npc_voice` | création d'un PNJ, relance de la voix | le modèle écrit une description de voix (voice design) et un extrait de 40 à 70 mots (10 à 30 s) dit par le PNJ ; media produit autant de voix candidates (WAV) |
| `creature_cry` | relance du cri d'un type de créature | recherche dans les banques de sons de media (`category: cry`), source et licence gardées ; pas de modèle |
| `npc_lines` | voix confirmée (du PNJ ou de son type), réplique réécrite par le créateur | le modèle écrit les répliques fétiches manquantes (dix clés du CDC) ; chacune est clonée de la voix confirmée, `fear`, `anger` et `threat` avec leur émotion (`speech.emotion` de media, marqueur de Fish Speech) |
| `location_image` | lieu créé, « Lancer » de la liste de tâches (CDC « Créer un univers par chat », lot 4) | le modèle décrit le lieu (`PlaceDesign`), media génère une image au format scène ; la tâche est prête avec `{assets, description, prompt}`, sans bloc identité ni confirmation |
| `random_tables` | proposition demandée depuis le Studio ou le chat créateur (`creator_request_random_tables`), CDC « Tables aléatoires », lot 1 (TA-2) | le modèle lit le lore et les tables existantes (`TablesProposal`, `agents/random_tables.py`) ; chaque table est ramenée au modèle du lot 0 ; une rencontre ne garde que les créatures des fiches de l'univers (`codex:npc/…`) ou du SRD (`rules:monster/…`, confirmé par `get_entity` de rules) ; `store_proposed_random_tables` enregistre au statut « proposée », sans jamais réécrire une table corrigée ; la tâche est prête avec `{written, skipped_corrected, dropped_rows}`, en erreur `no_valid_table` si rien ne reste. Pas de job de media |
| `art_direction` | création de l'univers, modification des parties images, son ou interface de sa fiche, « Lancer » (CDC « Direction artistique par univers », lot 2) | le modèle lit le lore (`ArtDirectionDesign`, `agents/art_direction.py`) et, tant que le créateur n'a pas modifié la fiche, la propose par `propose_art_direction` (statut « proposée », notes du MJ jamais lues ni touchées) ; sinon il ne choisit que la planche (`BoardDesign`). Puis media génère la planche : un PNJ (`portrait`), un lieu (`scene`), un objet (`item`) et un extrait de musique (`generate_music`, 2 versions, style = genre de musique de la fiche, fournisseur `GM_AGENTS_ART_BOARD_MUSIC_PROVIDER`, `default` = PC de calcul). Les prompts ne décrivent que le sujet : media applique la fiche. Prête avec `{sheet_revision, applied_revision, npc, place, item, music}` ; sans PC de calcul, prête sans `music` (jamais bloquante) ; aucune image : en erreur |

Les demandes d'image des portraits (`npc_portrait`) et des lieux (`location_image`) portent `subject_ref`
(`codex:npc/…`, `codex:location/…`) : media y applique la précision de style de l'élément écrite par le créateur (CDC
« Direction artistique par univers », lot 3, DAU-12). L'image d'une scène préparée porte de même `codex:scene/…` (pas la
carte de combat d'une rencontre). Une précision modifiée sert à la prochaine relance.

Une tâche relancée après un changement de style (raison `restyle` : « Images de l'univers » du Studio, CDC « Direction
artistique par univers », lot 4) envoie ses images en priorité `background` : rpg-media les sert après les autres jobs et,
sur le PC de calcul, jamais pendant une partie (§7). Une scène préparée relancée pour la même raison fait de même pour
son image, seulement (pas pour ses voix ni son ambiance).

Les candidats partent au codex par `propose_npc_identity`. **L'architecte ne confirme jamais** : seul le créateur
humain retient un portrait, une voix ou un cri, dans le Studio (ID-3). Une description plus précise donnée par le
créateur à la relance est suivie à la lettre et n'est jamais remplacée par celle du modèle. Une relance change les seeds,
donc les candidats ; le choix confirmé reste en place jusqu'au remplacement (ID-4).

Un PNJ ou un type qui ne parle pas (`speaks: false`) n'a ni voix ni répliques (`ready`, `{"skipped": "silent"}`) : son
cri le remplace en session. Un PNJ sans voix propre enregistre ses répliques avec la voix confirmée de son type de
créature.

Les répliques **de scénario** restent l'affaire de la [préparation](preparation.md) : elles sont clonées de la même
voix confirmée.

## Lancement

```sh
rpg-gm-agents identities                 # un passage : chaque tâche avance d'un pas
rpg-gm-agents identities --watch         # en continu (génération automatique)
rpg-gm-agents identities --until-done    # lot, par exemple nocturne (ID-9) : jusqu'à ce que plus rien n'avance
rpg-gm-agents identities --universe universe/<slug> --until-done   # les identités manquantes d'un univers
```

Le créateur lance le lot d'un univers, ou d'une partie de ses PNJ, depuis le tableau de bord du Studio (« Lancer »,
`launch_universe_tasks` avec `kinds` / `target_ids`) ; le passage suivant de l'architecte les traite.

Un passage ne bloque jamais sur un job : il soumet, puis relit les jobs aux passages suivants (toutes les 5 s tant
qu'un job tourne en `--watch`). Le travail en cours (textes du modèle, jobs) est gardé en mémoire ; après un
redémarrage, la tâche, toujours en file, est refaite (même seed : media rend les jobs déjà faits depuis son cache).

## Fournisseurs et repli (ID-6, ID-7)

`GM_AGENTS_IDENTITY_IMAGE_PROVIDER` et `GM_AGENTS_IDENTITY_SPEECH_PROVIDER` valent `default` : media choisit son
serveur GPU local (coût nul), sinon son repli. Jeton de service `media:prepare`, sans campagne,
`universe_ref: codex:<univers>`, comme la préparation. Codex : scope de service `codex:prepare` seulement.

### Prompt de portrait

Le modèle rend deux champs courts, en anglais : `subject` (une phrase de 40 mots au plus, 300 caractères au plus :
genre, âge approximatif, peuple ou espèce, 2 à 4 traits marquants, expression ; ni lumière, ni cadrage, ni style) et
`world_style` (15 mots au plus, 160 caractères au plus, style visuel tiré seulement de `<world>`). Le code compose le
prompt envoyé à media : `f"{subject}, {world_style}, {PORTRAIT_SUFFIX}"`, avec `PORTRAIT_SUFFIX` = « character
portrait, head and shoulders, full face visible, detailed face, dramatic lighting, plain neutral background, no text »
(visage entier pour LivePortrait, fond uni pour le détourage). Ce prompt composé est le champ `prompt` de chaque
candidat proposé. La description du créateur reste prioritaire : `subject` la suit exactement, genre compris.

Un job de portrait que media fait échouer en `daily_quota_exhausted` (quota Cloudflare du jour épuisé entre la
soumission et l'exécution) laisse la tâche en file, sans nouvel appel au modèle : le portrait n'est pas perdu.

| GPU local arrêté | Effet |
| --- | --- |
| Portrait | repli de media sur un modèle d'image gratuit approuvé : les candidats sont proposés |
| Conception de voix | `provider_unavailable` : la tâche reste en file (`error` affiché, `request_revision: 0`), sans nouvel appel au modèle ; elle repart au retour du GPU |
| Réplique clonée | media rendrait une voix générique : elle n'est pas gardée. La réplique est écrite en texte seul, la tâche reste en file (`voice_fallback`) et l'audio est enregistré au retour du GPU |

`--until-done` s'arrête quand il ne reste que des tâches en attente du GPU : le lot suivant les reprend. Un texte de
réplique réécrit par le créateur pendant un enregistrement n'est jamais écrasé (le codex a remis la tâche en file).

## Ce qui n'est pas exposé

Prompts, descriptions de voix, transcriptions et répliques sont « MJ seul » dans le codex (ID-2) ; l'architecte ne les
écrit que par les outils de service du codex et ne les envoie à aucun joueur.

## En session : le MJ IA fait parler un PNJ (lot 5)

Code : `rpg_gm_agents/npc_voice.py` ; tests : `tests/test_npc_voice.py`. Côté table : `docs/npc-speech.md` de rpg-table.

L'outil local du narrateur `npc_speaks` (`npc_id`, `key` ou `text`, `character_id?`) appelle `say_npc_line` de
rpg-table, qui diffuse la réplique aussitôt avec le portrait du PNJ :

- `key` : réplique fétiche enregistrée, jouée sans délai (S-2) ; une clé absente retombe sur le `text` donné avec elle ;
- `text` d'un PNJ à la voix confirmée : la table répond `voice: live`. En tâche de fond, le code lit la voix confirmée
  (`get_npc_identity`, vue MJ, jamais montrée au modèle), la fait cloner par rpg-media dans la campagne
  (`clone_speech`, jeton `media:generate` + `media:prepare` pour lire la voix de référence de préparation), puis la
  rattache (`attach_npc_voice`) si elle est prête avant `wait_ms`. Sinon la table lit la réplique avec la voix du
  narrateur (S-4). Le tour n'attend jamais. Sans GPU local, media clone avec sa voix générique de repli (ID-7) ;
- une créature muette joue son cri (S-5) ; `character_id` en fait une réplique privée (S-6).

Sur la GTX 1080, un clonage de quelques secondes de parole prend ~20 s (Fish Speech fp32, hors chargement) : en pratique une réplique improvisée est le
plus souvent lue par la voix du narrateur ; les répliques fétiches et de scénario, pré-générées, sont le cas nominal.
