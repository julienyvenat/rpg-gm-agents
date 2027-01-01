# Agent de préparation du scénario (lot 1)

CDC « Préparation du scénario en amont » v1.0, lot 1 (PS-1 à PS-3, PS-7). Code : `rpg_gm_agents/agents/preparer.py`
(plan, empreintes, prompt) et `rpg_gm_agents/preparation_service.py` (passage sur la file). Tests :
`tests/test_preparer.py`, avec le faux fournisseur réactif et un faux codex au contrat du lot 0 de rpg-codex
(`docs/preparation.md` du codex).

## Déclenchement

Le codex met en file, sans action du créateur, toute scène enregistrée au Studio, les scènes d'un PNJ ou d'un lieu
modifié, et le stock d'un univers créé ou modifié. `rpg-gm-agents prepare --watch` vide cette file en continu
(pause `--interval`, 30 s par défaut, quand elle est vide) : c'est la préparation automatique. Sans `--watch`, un seul
passage ; `--scene universe/x:scene/y` prépare une scène précise. Une erreur inattendue (un bogue, pas une panne du
modèle) sur une demande n'arrête jamais le passage ni `--watch` : elle est journalisée (`preparer.owner`, raison
`unexpected_error`), les demandes suivantes sont traitées, et la demande n'est pas renvoyée au modèle à chaque passage :
survenue pendant l'étape du modèle, ses parties passent « à revoir » et la demande est acquittée ; si elle reste en file
(ailleurs, ou un média encore en cours), le service la laisse de côté jusqu'à sa prochaine révision (une modification
du créateur) et lit la page suivante de la file. Jamais pendant un tour de jeu. Langue des textes :
`--lang`, sinon `GM_AGENTS_PREPARER_LANG` (`fr` par défaut), la même pour la file et pour la préparation d'avance de la
mémoire de campagne (lot 5, voir `campaign-memory.md`).

## Ce qui est préparé

| Rattachement | Éléments (clé) |
| --- | --- |
| Scène | `narration` (`main`), `image` (`main`, prompt anglais), `music` (`main` : humeur + requête de banque de sons + ton de la scène `ambiance` : calme, tension, mystere, victoire, repos ou taverne, écarté s'il sort de ce vocabulaire ; pupitre d'ambiance, lot 2), `npc_line` (`<pnj>#1`, `<pnj>#2` par PNJ présent), `waiting_text` (`1` à `3`), `loot` (`encounter/<slug>` par rencontre de la scène, `location/<slug>` pour son lieu), `image` (`encounter/<slug>` : carte de combat de chaque rencontre, prompt écrit par le code à partir du lieu et de la rencontre, sans le modèle) |
| Univers | `waiting_text` (`1` à `8`), stock de secours (PS-7) |

Narration, répliques, textes d'attente et butin sont `ready`.

**Butin** (CDC Butin, lot 2 : BU-8) : pour chaque rencontre de la scène (lue dans `encounters` du matériau) et pour son
lieu, le modèle propose un titre, comment le trouver, quelques objets nommés (un objet mystérieux est marqué inconnu) et
des pièces (une liste `{currency, amount}` dans la sortie du modèle, acceptée en sortie structurée stricte d'OpenAI et
d'OpenRouter ; enregistrée au codex par devise, `{"gp": 3}`, comme avant). Aucun poids ni prix n'est inventé : le créateur donne une référence du SRD dans le Studio, et le moteur de
règles fournit alors poids et prix. Un lieu sans butin a un butin vide. Chaque butin ne dépend que de sa rencontre (ou
du lieu), de la scène et du monde : modifier une rencontre ne redemande que son butin ; un butin corrigé n'est jamais
réécrit. Image et musique restent `in_progress` jusqu'à leur fichier de
rpg-media (voir « Médias » ci-dessous).

## Médias (lot 2)

Avec `GM_AGENTS_PREPARER_MEDIA=on`, l'agent demande ensuite à rpg-media le fichier de chaque élément, toujours sans
action du créateur (PS-2, PS-4) ; code : `rpg_gm_agents/agents/prepared_media.py`, tests :
`tests/test_preparer_media.py` (faux media au contrat de `docs/preparation.md` de rpg-media).

| Élément | Demande à rpg-media | Réglage |
| --- | --- | --- |
| `narration` | voix (`generate_speech`) | `GM_AGENTS_PREPARER_SPEECH_PROVIDER` (`default` = Piper), `_SPEECH_FORMAT` (`wav`), `_NARRATOR_VOICE` |
| `npc_line` | voix clonée de la voix confirmée du PNJ (ou de son type de créature) ; sans voix confirmée, une voix de l'opérateur, la même d'une scène à l'autre | `GM_AGENTS_IDENTITY_SPEECH_PROVIDER` (`default` = GPU local) ; sinon `GM_AGENTS_PREPARER_NPC_VOICES` (liste ; vide = voix du narrateur) |
| `image` | image de scène 1536×1024 (`generate_image`) ; carte de combat d'une rencontre (`encounter/<slug>`) : `battlemap` 1024×1024, grille de 16×16 cases tracée par media | `GM_AGENTS_PREPARER_IMAGE_PROVIDER` (`openrouter-image`) |
| `music` | son de banque (`generate_sound`) : source, licence et attribution gardées, `origin: sound_bank` | `GM_AGENTS_PREPARER_SOUND_PROVIDER` (`default`) |
| `waiting_text` | aucune (texte en v1) | |

**Carte 2D de secours** (Cartes 3D, lot 3 : DC-16) : avec `GM_AGENTS_PREPARER_MEDIA=on`, une scène qui a un lieu et au moins
une rencontre, dont le lieu n'est placé sur aucune carte (`location_map` du matériau vide), reçoit une carte 2D de secours :
dès que l'image `encounter/<slug>` (la carte de combat ci-dessus, aucune image de plus n'est demandée) est prête, l'agent
appelle `store_fallback_map` du codex (scope `codex:prepare`). Le codex ne remplace jamais rien (`skipped` : lieu déjà
sur une carte, id pris) ; une panne est journalisée et ne bloque pas la scène. Un paquet 3D de même id remplace ensuite
cette carte. Sans `GM_AGENTS_PREPARER_MEDIA`, pas de carte de secours.

### Musique générée sur mesure (CDC « Musique générée en local », lot 3)

La musique générée **complète** la bibliothèque libre sans la remplacer (MG-1). Contrat : `docs/music.md` du codex. La
préparation ne s'adresse **jamais** à rpg-media pour la musique : rpg-media ne laisse lire un job qu'à son propriétaire et
masque ses paramètres, donc c'est le **codex** qui soumet le job (jeton `media:prepare`) et le suit, via l'outil
`request_universe_music` (scope `codex:prepare`).

1. La bibliothèque de l'univers (`music` de `get_preparation_material`) passe d'abord : un morceau de cette scène
   `kept`, sinon `to_review`, remplace la musique de l'élément (`media.assets = [asset_ref]`, `data.music_id`,
   `origin: generated`). Un morceau `rejected` n'est jamais utilisé.
2. Sinon l'ambiance est cherchée dans la banque de sons (`music_query`). Si elle colle, **aucune** demande de morceau.
3. Si le job de banque échoue en `sound_not_found`, la préparation demande **un** morceau (`description` = humeur de la
   scène, `style`, `scene_id`, 3 versions), une seule fois par requête de banque (suivie dans `media.music`) ; rien si une
   demande `pending` existe déjà pour la scène. Le codex le met en dernière priorité, par lot, sans jamais générer pendant
   une partie.
4. En attendant, et si la génération est impossible (`service_unavailable` : PC éteint ; `conflict` : trop de demandes en
   attente), l'élément prend le **morceau le plus proche de la bibliothèque libre** : une recherche de banque par le ton de
   la scène (`calme` → « calm ambience », `mystere` → « mystery ambience »…). Sans ton, ou sans résultat non plus,
   l'élément passe `error` (« à revoir », PS-5) ; la scène n'est jamais bloquée. Quand les versions arrivent (« à
   écouter ») ou que le créateur garde/rejette une piste, le codex remet la scène en file (`reason: music`) et le point 1
   s'applique.
5. **Jamais pendant une partie** : aucune demande pour une scène anticipée (`priority="anticipated"`, qui se joue bientôt).

6. **Jamais une chanson** (lot 5) : un morceau qui porte `song` ne devient jamais la musique d'une scène ; une chanson
   se choisit au pupitre, où la table applique les lignes des joueurs de la campagne.

### Chansons du monde du jeu (CDC « Musique générée en local », lot 5 : MG-12 à MG-14, §7)

En option, le créateur demande une chanson dans le Studio du codex (chant de taverne, hymne d'une faction, complainte,
en français ou en anglais). Après les scènes, chaque passage de la file (`run` sans `owners`, donc `prepare --watch`)
écrit les paroles d'au plus 5 chansons en attente (`agents/songs.py`) :

1. `list_songs_to_write` (codex, `codex:prepare`) donne la demande, la consigne du créateur, les paroles refusées d'une
   écriture précédente et les **lignes** connues du codex : les thèmes retirés du scénario de la scène.
2. Le modèle de la préparation (rôle `preparer`) écrit les paroles depuis le lore de la scène (univers, scénario, scène,
   lieu, PNJ présents ; jamais les issues de la scène) ou de l'univers, dans la langue demandée, en évitant les lignes,
   et déclare les thèmes du catalogue des garde-fous qu'elles touchent.
3. Un second appel, indépendant (rôle `safety`), relève les thèmes touchés par les paroles seules ; les deux listes sont
   réunies. Une ligne touchée : une réécriture, puis refus (`error_code: lyrics_touch_a_line`) ; jamais proposées.
4. `store_song_lyrics` enregistre les paroles et leurs thèmes ; le créateur les valide dans le Studio. **gm-agents ne
   génère jamais une chanson** : seule cette validation fait soumettre le job chanté par le codex (MG-13).

Codex injoignable : la chanson attend le passage suivant. Modèle en panne : l'échec est enregistré
(`generation_failed`, jamais retenté en boucle) et le créateur redemande une écriture. Rien n'est bloqué. Les lignes des joueurs
(propres à chaque campagne) ne sont pas lues ici : la table masque au pupitre une chanson dont un thème est une ligne,
même posée après coup (MG-14).

**Style** (MG-7, hypothèse) : la partie « son » de la direction artistique (P13) n'existe pas encore ; le style vient
du ton de la scène (`mysterious, atmospheric`…), du nom et du début de la description de l'univers. Quand la fiche aura
sa partie « son », elle remplacera ce texte (`music_request`, `agents/prepared_media.py`).

- **Autorité** : outils `prepare_*`, `get_prepared_job`, `get_prepared_asset` (mêmes outils MCP de media), jeton de
  service avec `media:prepare`, sans campagne, `universe_ref: codex:<univers>`. Le hub doit accorder ce scope à
  `gm-agents` (`"rpg-media": ["media:read", "media:generate", "media:prepare"]`).
- **Suivi** dans le champ `media` de l'élément : `input` (empreinte de la demande), `job`, puis `assets` ou `error`.
  Une demande inchangée n'est jamais renvoyée ; un texte, un prompt, une requête ou une voix qui change refait le seul
  média touché. Tant qu'un média tourne, l'élément est `in_progress` et la demande du codex repasse en fin de file
  (`request_revision: 0`) : le passage suivant relit les jobs, **sans** nouvel appel au modèle.
- **Corrigé à la main** (PS-6) : aucun média n'est demandé pour lui, même sa voix.
- **Échecs** : `hub_unavailable`, `worker_interrupted` ou une limite de débit sont retentés au passage suivant ; tout autre
  échec (refus de media, fournisseur non configuré, `sound_not_found`…) met l'élément `error` (« à revoir »), en gardant
  son texte : la scène reste jouable et la demande est traitée. Ce texte n'est pas redemandé au modèle : seule une
  modification de la scène (empreinte changée) ou une regénération demandée par le créateur relance l'élément.
- **Coût** : `openrouter-image` n'accepte que les modèles gratuits approuvés et le budget de media (0 EUR par défaut) ;
  sans modèle gratuit configuré, l'image passe « à revoir ». Le fournisseur local d'images (CDC Identité des PNJ) le
  remplacera.
- Voix des PNJ (CDC Identité des PNJ, lot 3) : le matériau d'une scène donne le bloc identité de ses PNJ (`identities`).
  Une réplique d'un PNJ à la voix confirmée est clonée de son extrait de référence (`reference_asset_id`,
  `reference_text`). Confirmer une nouvelle voix remet les scènes du PNJ en file : la demande change, la réplique est
  réenregistrée. Si media retombe sur une voix générique (GPU local arrêté), la réplique reste `in_progress` et attend
  le retour du GPU : jamais une autre voix que celle du PNJ. Voir [identité des PNJ](npc-identity.md).

## Pendant la partie : ce qui arrive bientôt (CDC Accès rapide aux tables, lot 5)

Avec les médias (`GM_AGENTS_PREPARER_MEDIA=on`), chaque tour terminé lance en tâche de fond, jamais attendue, la
préparation anticipée (`rpg_gm_agents/anticipation.py`, tests : `tests/test_anticipation.py`) :

1. **Repérage** (ART-14) : la scène en cours est lue à la table (`get_prepared_scenes`), puis ce qui arrive bientôt au
   codex (`get_upcoming`, profondeur 1 : la scène en cours et ses suites directes, avec PNJ, rencontres, éléments prêts
   ou non). Vue MJ lue par le code, jamais montrée à un modèle.
2. **Préparation** (ART-15) : une scène proche qui n'est pas prête (jamais préparée, élément sans fichier, rencontre
   sans carte de combat ; un élément improvisé, corrigé ou « à revoir » ne compte pas) passe par la préparation
   ordinaire ci-dessus ; ses médias sont demandés à rpg-media en priorité `anticipated`, servis avant les autres jobs.
   La priorité reste hors de l'empreinte `input` : la préparation ordinaire retrouve le même job, et un job ordinaire
   déjà en file est remonté par la même demande, anticipée.
3. **Annulation** : une scène qui sort de l'horizon (le groupe a pris un autre chemin, ou l'a quittée) voit ses jobs
   encore en file annulés (`cancel_prepared_job`), sauf ceux qu'une scène encore proche partage (même demande, même
   job), y compris pour une autre campagne du même univers. Un job annulé (`cancelled`) est redemandé plus tard comme une panne
   passagère, si la scène redevient proche ou repasse dans la file du codex.
4. **Rien n'est envoyé** à la table ni aux joueurs (ART-17) : les éléments préparés et leurs médias de préparation
   restent MJ seul ; ce qui a été préparé et n'a pas servi reste dans les éléments de l'univers, pour une séance
   suivante (ART-18).

Un passage à la fois par campagne ; une table, un codex ou un media indisponible est journalisé
(`anticipation.failed`) et le tour suivant réessaie. Le service a besoin, en plus des droits de la préparation, de la
lecture `codex:read` de la campagne (délégation déjà utilisée par la mémoire de campagne).

## Repréparation partielle (PS-3) et corrections (PS-6)

Chaque partie (narration, image, musique, répliques d'un PNJ, textes d'attente) a une empreinte SHA-256 de ses seules
entrées : champs lus de la scène, du lieu, du PNJ, de l'acte, du scénario et de l'univers, langue et version de la
consigne. Le prompt n'envoie que les entrées des parties demandées, avec les mêmes champs (`FIELDS`) bornés de la même
façon (3 000 caractères par texte et par langue) : un texte lu par le modèle est toujours dans l'empreinte de la partie.
Seules les parties dont l'empreinte a changé, qui manquent ou qui sont en erreur sont redemandées, en un appel au modèle
par scène.

| Modification | Parties repréparées |
| --- | --- |
| un PNJ présent | ses répliques |
| l'acte ou le scénario | la narration |
| la scène, son lieu ou l'univers | toutes les parties de la scène |

Un élément corrigé à la main est exclu **avant** l'appel au modèle : il n'est même pas demandé. Le codex refuse de
toute façon de l'écrire ou de le retirer. Un PNJ retiré de la scène : ses répliques non corrigées sont retirées.

Les dénouements d'une scène (`issues`) ne sont jamais envoyés au modèle. Le matériau est balisé comme donnée (`<` et
`>` neutralisés) : une consigne cachée dans un texte du Studio n'est pas suivie.

## Échecs et budget

- Le modèle échoue : les parties touchées passent `error` (`generation_failed`, en gardant leur dernier contenu, donc
  « à revoir » dans le Studio). La demande reste en file, repasse en fin de file et sera retentée plus tard : une scène
  qui échoue ne bloque pas les autres.
- Une sortie manquante pour un élément : `error` / `missing_output`.
- Plafond par passage : `GM_AGENTS_PREPARER_MAX_TOKENS` (200 000) et `GM_AGENTS_PREPARER_MAX_EUR` (1,00). Au-delà,
  le passage s'arrête et les scènes restantes attendent le suivant (`budget_exceeded`).

## Droits

Outils `get_preparation_queue`, `get_preparation_material` et `store_prepared_elements` du codex, avec le scope de
service `codex:prepare` (jamais exposé à un modèle, rôle `engine` seulement). Le hub doit l'accorder au compte de
service de rpg-gm-agents : ajouter `"codex:prepare"` à ses grants `rpg-codex`.

## En partie : le MJ IA joue le contenu préparé (lot 5)

Code : `rpg_gm_agents/table_scenes.py`. Tests : `tests/test_table_scenes.py`. Côté table : rpg-table `docs/scenes.md`.

À chaque tour d'action ou de jeu de rôle du MJ IA, le code lit la table (`get_prepared_scenes`, scope `table:read`) et
met dans les faits du narrateur `scenario` : scène en cours, scènes prévues, état du hors scénario. La table, et non le
modèle, sait depuis quand la partie est hors scénario et quel délai l'hôte a réglé (console, 15 min par défaut). Quand
ce délai est atteint, les faits portent aussi `return_to_scenario {scene_id, title}`. Une table muette n'empêche jamais
de narrer : les faits sont alors absents.

Outils locaux du narrateur (vue joueurs seulement ; une consultation du MJ humain ne déclenche rien à la table) :

| Outil | Outil MCP de la table | Rôle |
|---|---|---|
| `list_prepared_content` | `get_prepared_scenes`, `get_prepared_scene` | scène en cours et contenu prêt, avec ses ids (PS-11) |
| `launch_prepared_scene` | `launch_prepared_scene` | la table joue la narration, l'image et la musique préparées |
| `play_prepared_content` | `play_prepared_element` | une réplique, une narration, une image ou la musique, jamais réécrite |
| `add_live_content` | `add_live_content` | texte ou réplique en direct, gardé dans l'univers (PS-12) |
| `improvise_element` | `improvise_element` | PNJ, lieu ou scène inventé, marqué « improvisé » (PS-13) |
| `flag_off_scenario` | `set_off_script` (vrai) | signale le hors scénario (PS-18) ; le MJ humain est prévenu |
| `return_to_scenario` | `set_off_script` (faux), puis `launch_prepared_scene` | après le récit d'un événement qui ramène au scénario (PS-16) |

Les écritures portent `table:state table:write` et une opération dérivée du tour et de la demande : un tour relancé ne
diffuse rien deux fois.

### Butin (CDC Butin, lot 2 : BU-8, BU-9)

Code : `rpg_gm_agents/table_loot.py`. Tests : `tests/test_table_loot.py`, `tests/test_claude_loot.py`. Outils locaux du
narrateur, en partie seulement (vue joueurs ; une consultation du MJ humain ne donne rien) :

| Outil | Appels | Rôle |
|---|---|---|
| `list_scene_loot` | codex `list_prepared_elements` (kind `loot`, vue MJ), characters `get_party_inventory` | butin de la scène (en cours par défaut), comment le trouver, déjà donné ou non ; un objet inconnu ne montre que son nom, jamais ses propriétés ni sa référence |
| `give_prepared_loot` | characters `prepare_loot` (`status: found`, `source_ref: codex:prepared/…`) | les joueurs trouvent le butin : il entre dans l'inventaire du groupe, visible de tous, au journal |
| `improvise_loot` | table `improvise_loot`, puis characters `prepare_loot` | butin inventé : noté dans la version de la campagne (BU-9), puis donné |
| `share_loot` | characters `share_loot` | objets au sac commun, pièces à la caisse commune |

L'opération d'un don dérive de la campagne et de l'élément du codex : un butin n'est donné qu'une fois, même après une
coupure, un tour relancé ou une correction du créateur entre deux dons (`already_given`). Le MJ IA n'a que la lecture sur
le codex de la campagne : le butin improvisé y est écrit par la table. Si la table ou le codex ne répondent pas, le
butin est donné quand même, sans trace codex (`traced: false`) : le tour n'est jamais bloqué. La consigne du narrateur lui demande de déclencher le contenu préparé plutôt que de le
réinventer, et de ramener les joueurs quand `return_to_scenario` est présent. Le faux fournisseur réactif le fait :
il appelle `return_to_scenario` une fois, puis narre l'événement du retour.

### Tables aléatoires (CDC Tables aléatoires, lot 2 : TA-6, TA-7, TA-8)

Code : `rpg_gm_agents/random_tables.py`. Tests : `tests/test_random_tables.py`. Le hasard vient toujours de rpg-rules
(action `roll_table` de `resolve_action`) ; tables et tirages sont « MJ seul ».

| Outil (narrateur, en partie) | Appels | Rôle |
|---|---|---|
| `list_random_tables` | codex `list_random_tables` (vue MJ), rules `list_random_tables` | tables de l'univers (`random-table/…`) et de base (`rules:random_table/…`) |
| `roll_random_table` | codex `get_random_table_rules_context` (vue MJ), characters `get_character` (niveau du groupe), hub `get_table_limits` (lignes des joueurs, en cache), rules `resolve_action`, table `roll` (visibilité MJ) | hors scénario : nom d'un PNJ improvisé, rencontre en route (TA-6) |

- Chaque dé demandé par rpg-rules est lancé par la table en visibilité MJ (journal de la partie) ; l'opération dérive du
  tour et de la demande : un tour relancé relit le même dé. Le résultat ne va qu'au modèle et au journal MJ du MJ IA
  (mémoire `gm`) ; une consultation du MJ humain ne tire rien (`random_table_not_allowed`).
- Un tirage n'écrit rien dans l'univers : ce que le MJ IA garde, il l'enregistre avec `improvise_element` ou
  `improvise_loot` (PS-13). Un tirage non utilisé n'est jamais réintégré.
- Lot 4 (TA-9) : les thèmes sur la ligne d'un joueur et ceux que le créateur a retirés du scénario (ids seuls, ni voile,
  ni texte libre, ni nom) partent à rpg-rules dans `action.lines` ; il écarte avant le tirage les lignes marquées d'un de
  ces thèmes, renvois compris. Le tour les relit avec le scénario (`ctx.table_lines`) ; limites illisibles : rien n'est
  tiré (`limits_unavailable`).
- Table vide ou entièrement écartée par le niveau du groupe ou les lignes des joueurs, ou groupe sans fiche lisible :
  rpg-rules renvoie au MJ (`table_empty`, `table_filtered`, `insufficient_context`), rien n'est tiré, le modèle est prévenu.
- Préparation (TA-7) : chaque butin préparé reçoit un objet tiré dans la table de base `random_table/treasure`, au niveau
  conseillé par les créatures de la rencontre (de la scène pour le butin d'un lieu : plus grand facteur de puissance,
  arrondi au supérieur). La graine dérive de la clé et de l'empreinte du butin : mêmes entrées, même tirage. Le créateur
  corrige le butin dans le Studio ; un butin corrigé n'est plus touché. Avant toute table, pas de ligne de joueur : seuls
  les thèmes retirés du scénario sont écartés (`lines`). Sans rpg-rules ou sans niveau lisible, le butin
  reste celui du modèle (`preparer.treasure` au journal du service).
