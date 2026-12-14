# Fournisseur de la partie : la clé ou l'abonnement d'un membre

CDC « Fournisseurs d'IA en production », lots 2 et 3 (FIP-3, FIP-4, FIP-7, FIP-12, FIP-14 à FIP-16). En production, la
plateforme ne fournit aucune IA : l'hôte choisit au hub qui fait tourner le MJ IA d'une partie (façon, modèle, membre
fournisseur, ordre de relève) et le membre désigné accepte. Le hub garde les clés chiffrées, les accords, les plafonds et
la consommation (`rpg-hub/docs/ai-providers.md`) ; gm-agents ne garde aucune clé.

## Chaque appel de modèle d'une séance (`llm/members.py`)

Une séance de gm-agents liée à une table (`table_link`) correspond à la séance `session/<id>` du hub. Pour chaque appel :

1. **Sélection** : `POST {GM_AGENTS_HUB_URL}/api/v1/ai-providers/selection` (jeton machine `hub:membership`, gardée 15 s).
   Si l'hôte a choisi un fournisseur, le **fournisseur principal** sert : il doit être `usable` (membre actif, clé
   présente, accord accepté pour cette séance). Le **modèle choisi par l'hôte** vaut pour tous les rôles (FIP-5).
2. **Réservation avant l'appel** : `POST /api/v1/ai-providers/credential` avec l'estimation de l'appel (pire cas du
   budget de tour, × 1,25 de marge, en dollars d'après `MEMBER_PRICES`). Le hub refuse si un plafond du membre serait
   dépassé, si l'accord manque ou a été retiré, ou si la clé a été supprimée ; sinon il renvoie le **texte chiffré** de la
   clé et une réservation. Un retrait vaut donc dès l'appel suivant.
3. **Appel** : la clé est déchiffrée avec la clé maître (`GM_AGENTS_PROVIDER_KEY_FILE`, le même contenu que
   `HUB_PROVIDER_KEY_FILE` du hub) dans un fournisseur jetable (Claude API ou OpenRouter), fermé après l'appel. Elle n'est
   jamais écrite en base, dans un journal, une réponse, un événement ni une consigne du MJ IA.
4. **Rapprochement** : `POST /api/v1/ai-providers/usage` avec l'usage renvoyé par le fournisseur (jetons, cache compris) et
   le coût calculé ; le hub remplace l'estimation et pose l'alerte à 80 % pour le seul membre qui paie. Un échec est
   journalisé (`llm.member.settle_failed`) sans casser le tour : l'estimation reste comptée, en faveur du membre.

Les appels d'un membre entrent au suivi des coûts local (`llm_cost`) sous `member-anthropic` ou `member-openrouter`, **en
dollars** : jamais dans le crédit Claude API de la plateforme (`llm/guard.py`), et **jamais de bascule sur le faux
fournisseur**. Les plafonds en euros du serveur (`MAX_COST_EUR_PER_TURN`, `MAX_COST_EUR_PER_SESSION`) ne s'appliquent pas
à ces appels : l'argent est celui du membre, protégé par ses plafonds au hub ; les plafonds de jetons, eux, restent.

## Refus (raison de `LLMUnavailable`)

| Raison | Cas |
|---|---|
| `ai_provider_not_accepted` | accord absent ou retiré, membre parti, séance close |
| `ai_provider_key_missing` | clé supprimée |
| `provider_session_cap`, `provider_month_cap` | l'estimation dépasserait un plafond du membre (rien n'est envoyé) |
| `ai_provider_subscription` | façon « abonnement Claude » : la partie se joue par la passerelle MCP, pas par le MJ IA interne |
| `no_ai_provider` | production hors préprod sans fournisseur choisi et accepté (FIP-3), ou `LLM_PROVIDER=none` |
| `provider_keys_disabled` | pas de clé maître, ou clé maître différente de celle du hub |
| `ai_provider_hub_unavailable` | hub injoignable : même une partie sans choix de l'hôte est alors refusée, plutôt que de risquer le fournisseur du serveur pour une partie qui a choisi la clé d'un membre |

Modèle hors `MEMBER_PRICES` : refus `budget_exceeded` (`unknown_price`) avant toute réservation.

## Relève automatique (lot 4, FIP-17 à FIP-20)

La chaîne de l'hôte (fournisseur principal puis relèves, `chain` de la sélection) est suivie **par séance** : le maillon
courant est la dernière ligne du journal `provider_relief` (fournisseur principal sans ligne). Quand un appel de partie est
refusé, au hub ou par le fournisseur, le maillon courant est relevé :

| Raison au journal | Refus d'origine (`cause`) |
|---|---|
| `cap` | `provider_session_cap`, `provider_month_cap` |
| `withdrawn` | `ai_provider_not_accepted` (accord retiré, membre parti ; aussi un maillon courant devenu `usable: false`) |
| `key_refused` | `ai_provider_key_missing`, `provider_keys_disabled`, `llm_rejected` (clé refusée, crédit épuisé) |
| `provider_error` | toute autre erreur du fournisseur (réseau, limite d'usage `llm_rate_limited` comprise, réponse inexploitable) : comme le CDC le demande (§7, « erreur du fournisseur → relève »), même une erreur passagère relève le membre pour le reste de la séance, plutôt que de faire attendre la table ; une panne passagère (`llm_unavailable` : réseau, fournisseur muet) a d'abord droit à un nouvel essai (voir ci-dessous) |
| `host` | `host_request` : l'hôte a demandé la relève depuis sa console (« Passer à la relève ») |

`ai_provider_hub_unavailable`, `no_ai_provider` et `ai_provider_subscription` ne déclenchent pas de relève (rien ne dit
que le fournisseur est en cause, ou la partie n'a pas de chaîne pour le MJ IA interne).

1. La sélection est relue au hub **sans cache** (hub injoignable : rien n'est écrit ni annoncé, l'appel est refusé avec
   `ai_provider_hub_unavailable` et la relève est retentée au prochain appel ; une panne du hub ne passe jamais la main) ; le maillon suivant est le premier après le courant qui est `usable`
   (clé Claude API, clé OpenRouter ou abonnement Claude). Une ligne est écrite : horodatage, raison, membre, façon et
   modèle précédents et suivants ; **jamais de montant**. Une seule relève par maillon refusé, même si plusieurs appels
   échouent ensemble (verrou par séance, en mémoire : une seule instance active, comme pour les tours).
2. La table est prévenue aussitôt (outil MCP `report_provider_relief` de rpg-table : `reason`, `at`, `from_provider`, `to_provider` ; opération stable par relève) : elle
   annonce la relève à tous sans montant (« Le MJ IA continue avec la clé de Léa ») et l'écrit au journal de l'hôte.
3. Clé suivante : **le même appel est rejoué** avec elle, avec les mêmes messages (consignes, mémoire de séance et de
   campagne, scénario préparé, contexte) : le tour en cours se termine, la bascule ne dure que le temps de relire la
   sélection (FIP-20, bien moins de 10 s).
4. Abonnement Claude suivant, ou plus aucun maillon (hub injoignable compris) : `HandedOver` (code `ai_gm_handed_over`,
   409, la cause en détail). Le tour se termine par une trame `error` à ce code, que la table montre comme un passage de
   main, jamais comme une erreur technique ; la table donne la main au Claude du membre ou à l'hôte (FIP-19). Les appels
   suivants de la séance sont refusés de même sans rien demander au hub ; l'annonce est rejouée à l'identique.

## MJ IA muet : attente, nouvel essai, relève, MJ humain (Messages d'erreur guidés, lot 1, ME-11)

Pendant un tour, chaque appel de modèle est surveillé (`llm/client.py`, `_answer`) :

1. Sans réponse après `LLM_WAITING_S` (10 s), le tour émet `provider.waiting` : la table affiche « Le narrateur reprend
   son souffle… ».
2. Sans réponse après `LLM_SILENCE_S` (25 s), l'appel est abandonné comme une panne passagère (`llm_unavailable`).
   La requête est partie : elle est comptée comme un appel annulé (entrée estimée au membre, comme une annulation).
3. Une panne passagère (`llm_unavailable`, fournisseur muet compris) a droit à **un nouvel essai** du même appel, avec les
   mêmes messages ; le tour émet `provider.retrying` (« Le narrateur cherche ses mots… »).
4. Encore en échec : la relève habituelle ci-dessus (annoncée à la table), puis le passage de main (MJ humain).

Les trames `provider.waiting` et `provider.retrying` sont publiques (`visibility: all`) et **vides** : ni fournisseur, ni
raison, ni durée. Hors tour (préparation, architecte, relectures), et dans les tâches de fond lancées par un tour déjà
terminé (médias, mémoire de campagne), personne n'écoute ces signaux et aucun appel n'est coupé : seul le délai du
fournisseur (`LLM_TIMEOUT_S`) s'applique. Délais : deux maillons muets, essais compris, passent la main en moins de
100 s, sous le délai d'un tour de la table (120 s par défaut). Une partie jouée avec le fournisseur du serveur a le même
nouvel essai, sans relève : le tour finit par une trame `error`, et l'hôte choisit la suite (réessayer ou reprendre en MJ
humain).

**Relève demandée par l'hôte** : `POST /sessions/{id}/provider-relief` `{operation_id, subject_sub?}` (MJ de la campagne,
par la table liée avec l'identité de l'hôte déléguée, comme `/suspend`). Le maillon courant est relevé tout de suite
(raison `host`, annoncée à la table comme toute relève). Réponse `{outcome: key}` (un autre membre continue) ou
`{outcome: human}` (plus de relève : la table a été prévenue et l'hôte a la main). 409 `relief_unavailable` sans chaîne
de fournisseurs. Une opération rejouée rend la même réponse sans relever une seconde fois (`provider_relief_receipt`,
sous un verrou par séance) ; si la lecture de la route vient déjà de relever un maillon devenu inutilisable, la
demande s'arrête là (aucun membre sauté).

Après un passage de main, la chaîne repart du fournisseur principal (ligne `resumed`) dès que le MJ IA interne reprend la
partie : l'hôte le relance depuis sa console (`POST /sessions/{id}/resume`), ou la table lui confie de nouveau un tour
(l'hôte repasse au MJ IA interne, ou la vigie le choisit après un Claude muet) ; la table est seule à décider qui mène. Une simple pause ne ramène pas une clé déjà relevée. La séance suivante
repart toujours du fournisseur principal (journal par séance).

Limite connue : l'abonnement Claude d'un membre qui arrive à sa limite pendant qu'il mène la partie est relevé par la
vigie de la table (Claude sans réponse, ordre de relève de la console de l'hôte, rpg-table `docs/claude-gm.md`), pas par
la chaîne du hub.

## Passerelle MCP (façon « abonnement Claude »)

Si l'hôte a choisi un fournisseur pour la partie, la passerelle `/claude/mcp` ne confie la table qu'au membre désigné pour
son abonnement Claude **et** qui a accepté (sinon `ai_provider_not_accepted`, avec une consigne pour Claude). Une partie
sans choix au hub (parties d'avant) garde la seule désignation de la table : l'abonnement du membre ne coûte rien à la
plateforme.

## Configuration

| Variable | Rôle |
|---|---|
| `GM_AGENTS_HUB_URL` | active la sélection par partie (toujours présent en production) |
| `GM_AGENTS_PROVIDER_KEY_FILE` | clé maître Fernet, fichier privé 0600 ; refusée (droits, lien) ou mal formée = démarrage refusé (`provider_key_file`) ; fichier absent = démarrage, journal `llm.member.keys_disabled`, aucune clé de membre utilisable |
| `LLM_WAITING_S`, `LLM_SILENCE_S` | pendant un tour : signal d'attente (10 s) puis fournisseur muet (25 s), voir ME-11 ci-dessus |
| `LLM_PROVIDER=none` | aucun fournisseur du serveur : seule une partie d'un membre appelle un modèle |
| `GM_AGENTS_ENV=production` sans `GM_AGENTS_DEPLOYMENT=preprod` | `LLM_PROVIDER=none` **obligatoire** (sinon démarrage refusé, `server_provider_in_production`) et aucune partie sans fournisseur choisi n'appelle un modèle (FIP-3) ; `LLM_PROVIDER=fake` refusé (FIP-4) |

En préprod, une partie sans choix de l'hôte garde le fournisseur du serveur (crédit de test) ; une partie avec un choix
n'utilise **que** la clé du membre.

Limite connue : les agents hors séance (architecte, préparation, mémoire de campagne, traduction) ne sont pas liés à une
partie et gardent le fournisseur du serveur ; avec `LLM_PROVIDER=none` ils sont refusés.

## Tests

`tests/test_member_providers.py` : clé du membre déchiffrée et utilisée pour le modèle de l'hôte, coût rapproché, aucune
clé dans les journaux ni les requêtes ; jamais sans accord, retrait à l'appel suivant ; plafond refusé avant l'appel ;
rapprochement manqué sans casser le tour ; jamais de faux fournisseur ; aucun fournisseur par défaut en production ;
passerelle réservée au membre de l'abonnement ; plafonds en euros du serveur sans effet sur une partie de membre ;
câblage des services (clé maître absente ou illisible). Le hub est simulé ; aucune vraie clé.
`tests/test_provider_relief.py` (lot 4) : plafond atteint en plein tour, le tour se termine avec la relève annoncée sans
montant ; sans relève, passage de main sans erreur technique ; retrait au tour suivant ; clé refusée et maillon non
utilisable sauté ; même état transmis ; relève vers un abonnement Claude ; reprise par l'hôte ; annonce par MCP à la table ;
trame `error` au code `ai_gm_handed_over`.
`tests/test_member_providers_real.py` rejoue le parcours contre le vrai hub chargé en mémoire (dépôt voisin `../rpg-hub`
ou `GM_AGENTS_HUB_SRC` ; ignoré sans lui).
