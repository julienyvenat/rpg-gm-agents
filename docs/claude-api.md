# Claude API : fournisseur direct, cache des prompts, suivi des coûts

CDC « Claude API pour les tests et la préprod » (v1.0, 01/12/2026), lots 0 à 4. Le crédit Claude API de Julien
(100 $ par mois) sert **uniquement aux tests et à la préprod** (CA-1). L'intégration continue et les agents de
développement utilisent toujours le faux fournisseur réactif (CA-18) ; la vraie API ne se lance que sur demande (CA-19).

**Garde-fou de production (lot 4, CA-16)** : avec `GM_AGENTS_ENV=production`, le service et ses commandes (`serve`,
`costs`, banc…) refusent de démarrer (`ConfigError` `claude_test_key_in_production`, code 2, valeur jamais affichée)
dès que `ANTHROPIC_API_KEY` est présente, même si `LLM_PROVIDER` est un autre fournisseur, **sauf** avec
`GM_AGENTS_DEPLOYMENT=preprod`. Cette variable n'est posée que par le compose de rpg-platform, d'après
`RPG_IMAGE_TAG=preprod`, que `scripts/platform.sh` réserve au projet de préprod ; `scripts/platform.sh` refuse aussi
(code 2) une production dont le shell ou le fichier d'environnement contient la clé. En dev, la clé reste admise
(tests sur demande).

## Configuration

| Variable | Rôle |
|---|---|
| `LLM_PROVIDER=anthropic` | fournisseur Claude direct (SDK officiel `anthropic`), à côté de `openrouter`, `openai`, `gemini`, `fake` |
| `ANTHROPIC_API_KEY` | clé dédiée à JDR 4.0 (CA-17) : secret de l'environnement de préprod ou de test, jamais dans un dépôt ; refusée en production (ci-dessus) |
| `GM_AGENTS_DEPLOYMENT` | `preprod` : admet la clé avec `GM_AGENTS_ENV=production` ; posée par le compose de rpg-platform, jamais à la main |
| `ANTHROPIC_BASE_URL` | facultatif (défaut `https://api.anthropic.com`) |
| `MODEL_<ROLE>` | `claude-haiku-5-5` pour les tests courants (CA-5), `claude-sonnet-5-5` pour les recettes de qualité (CA-6) |
| `ANTHROPIC_EFFORT` | `low` (défaut), `medium`, `high`, `xhigh`, `max` : profondeur de réflexion et dépense |
| `ANTHROPIC_THINKING` | `default` (paramètre absent : réflexion adaptative des modèles 5.5), `adaptive`, `between_tools` (Sonnet 5.5 : pas de réflexion avant le premier outil), `disabled` (modèles qui l'acceptent encore) |
| `ANTHROPIC_BATCH` | `on` : traitement par lots, **banc d'évaluation seulement** (le service de jeu l'ignore) |
| `LLM_PRICES` | tarifs par million de jetons, avec le cache : voir ci-dessous |
| `LLM_COST_CURRENCY` | unité de `LLM_PRICES` et des plafonds en coût (défaut `USD` avec `LLM_PROVIDER=anthropic`, `EUR` sinon) |
| `LLM_MONTHLY_BUDGET` | budget mensuel du crédit Claude API (défaut 100) : plafond et base des alertes à 50 % et 80 % |
| `LLM_RUN_BUDGET` | plafond d'un lancement (défaut : 10 si un rôle utilise un modèle Sonnet, sinon 2) |
| `LLM_DAILY_BUDGET` | plafond du jour UTC, tous lancements confondus (défaut 20) |
| `LLM_ALERT_PAPERCLIP_URL`, `LLM_ALERT_PAPERCLIP_KEY`, `LLM_ALERT_PAPERCLIP_ISSUE` | remise des alertes à Julien (les trois ensemble, ou aucune) : URL de Paperclip, clé d'API (secret), tâche qui porte la carte |
| `LLM_COST_RUN` | libellé du test en cours dans le suivi des coûts (défaut `service`) |

Tarifs Claude API (USD par million de jetons, au 01/12/2026, https://platform.claude.com/docs/en/about-claude/pricing) :

```json
{"claude-haiku-5-5":  {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
 "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.20, "cache_write": 2.50}}
```

Sans `cache_read`/`cache_write`, le fournisseur Claude prend 0,1 et 1,25 fois l'entrée (tarif standard). Haiku 5.5 coûte cinq fois plus au-delà de 100 000 jetons de prompt ; les
plafonds d'un tour (60 000 jetons) restent en dessous. Avec Claude API, les plafonds `MAX_COST_EUR_PER_*` s'entendent
donc en dollars (même unité que `LLM_PRICES`).

## Appels des agents (lot 0)

Le fournisseur traduit l'interface neutre (`llm/types.py`) vers l'API Messages :
- texte libre (narrateur, mémoire), sorties structurées (routeur, monteur de scène, architecte…) par
  `output_config.format` (schéma JSON adapté par `anthropic.transform_schema`, validé ensuite par pydantic) ;
- appels d'outils (arbitre, narrateur) : `tool_use` / `tool_result`, résultats d'un même tour groupés dans un seul message,
  `is_error` quand l'outil renvoie une erreur ; les blocs de réflexion signés repartent tels quels au tour suivant ;
- pas de `temperature` (refusée par les modèles 5.5), pas de `tool_choice` forcé (refusé) ;
- erreurs : 401 → message guidé sur `ANTHROPIC_API_KEY`, 429 → `llm_rate_limited`, 5xx/réseau → `llm_unavailable`,
  autre 4xx → `llm_rejected`, refus du modèle → `llm_refused` (consommation facturée quand même). Jamais le corps de la
  réponse ni la clé dans un message ou un journal. Le SDK relance deux fois les 429 et 5xx.

## Cache des prompts (lot 1, CA-11)

L'API rend toujours le prompt dans l'ordre fixe **outils → système → messages**. Au plus trois points de cache sur
quatre :
1. le dernier bloc du système (consignes de l'agent) : outils et consignes forment le préfixe stable partagé par tous les
   appels d'un même agent, d'un tour à l'autre ;
2. le début stable du contexte du narrateur (rappel de la séance précédente, résumé de séance), d'un tour à l'autre
   (`Message.cache_split`, ignoré par les autres fournisseurs) ; la scène (round et états en combat), le lore du tour,
   l'historique récent, les faits du tour et le texte du joueur viennent après ;
3. avec des outils seulement, le cache automatique de la requête (`cache_control` racine) : toute la conversation, que
   la boucle d'outils renvoie à chaque étape (règles, fiches et lore lus par les outils compris). Un appel unique sans
   outils (routeur, monteur de scène, mémoire…) ne le pose pas : l'écrire coûterait 1,25 fois l'entrée sans relecture.

Minimum cacheable : 512 jetons sur Haiku 5.5 ; en dessous, l'appel
part sans cache, sans erreur. Les jetons lus et écrits dans le cache apparaissent dans le suivi des coûts.

## Traitement par lots (lot 1, CA-12)

`ANTHROPIC_BATCH=on` dans l'`env` d'un variant live du banc : les appels concurrents d'une fenêtre d'une seconde
partent dans un même lot (Message Batches API, moitié prix, cumulable avec le cache), suivi toutes les 30 s, résultats
rangés par `custom_id` ; un appel arrivé pendant le suivi d'un lot part dans le lot suivant. Le banc joue ses
situations l'une après l'autre : en pratique un lot par appel, et chaque appel attend au moins un suivi (30 s). Le lot
divise le coût par deux mais allonge nettement le banc (une situation de 15 appels : plus de 7 minutes) ; il convient au
banc planifié, pas à un essai rapide. Le service de jeu ne l'active jamais (réponses en direct).

## Suivi des coûts (lot 2, CA-13, CA-14)

Chaque appel facturé d'un vrai fournisseur (réussi, ou facturé mais inutilisable) devient une ligne de la table
`llm_cost` : test (`LLM_COST_RUN`, ou `bench:<variant>:<situation>#<essai>` pour le banc), date UTC, fournisseur, modèle,
agent, jetons en entrée, en sortie, lus et écrits dans le cache, coût, lot. La table est créée au démarrage (aucune
migration). Le faux fournisseur n'écrit rien.

```bash
rpg-gm-agents costs                     # mois en cours : tableau par test et par agent, coût du mois, reste du budget
rpg-gm-agents costs --month 2026-12 --run recette-haiku-1
rpg-gm-agents costs --json
```

Le reste du budget ne compte que les lignes du fournisseur `anthropic` (crédit Claude API) du mois.

## Plafonds, bascule sur le faux fournisseur, alertes (lot 3, CA-5 à CA-10)

Avec `LLM_PROVIDER=anthropic`, le service et le banc vérifient avant chaque appel que son pire cas (la réservation du
budget de tour) tient sous trois plafonds, dans l'unité de `LLM_PRICES` :

| Plafond | Variable | Compté sur |
|---|---|---|
| lancement | `LLM_RUN_BUDGET` (2 $ en Haiku, 10 $ en Sonnet) | dépense du processus depuis son démarrage ; au banc, de chaque variant live d'un passage |
| jour | `LLM_DAILY_BUDGET` (20 $) | lignes `anthropic` du suivi depuis minuit UTC, tous lancements |
| mois | `LLM_MONTHLY_BUDGET` (100 $) | lignes `anthropic` du suivi du mois, tous lancements |

Un plafond atteint **bascule sur le faux fournisseur réactif**, sans erreur : l'appel reçoit une réponse factice
valide et le test continue. Au plafond du lancement, tout le reste du lancement passe au faux fournisseur ; les plafonds
du jour et du mois sont revus à chaque appel (Claude reprend après minuit UTC ou au changement de mois). Une panne de l'API (5xx, 529,
réseau, lot échoué) ou une limite de débit (429, après les deux relances du SDK) bascule de même cet appel et ceux de la
minute suivante, puis Claude est réessayé. Une clé refusée (401) ou une requête refusée (4xx) reste une erreur : c'est
une configuration à corriger, pas une panne. Chaque appel basculé est une ligne `llm_fallback` (test, agent, modèle
remplacé, raison) ; `rpg-gm-agents costs` liste les bascules de chaque test avec leur raison, et un test entièrement
basculé y apparaît aussi. Journal : `llm.fallback.capped` (raison, plafond, dépense) et `llm.fallback.api`.

Après chaque appel facturé, la dépense Claude du mois est comparée au budget mensuel : à **50 %** puis **80 %**, une
alerte est enregistrée (table `llm_budget_alert`, une par mois et par seuil, journal `llm.budget.alert`) et remise à
Julien comme les rapports, par une demande de confirmation `human_only` sur la tâche `LLM_ALERT_PAPERCLIP_ISSUE`
(clé d'idempotence `llm-budget-alert:<mois>:<seuil>` : jamais deux cartes pour la même alerte). La remise part en tâche
de fond : un appel n'attend jamais Paperclip. Sans ces variables, ou si Paperclip ne répond pas, l'alerte reste « à
remettre » dans `rpg-gm-agents costs` et la remise est retentée une minute plus tard, au prochain appel. Une alerte ne coupe rien : seuls les plafonds basculent.

Limites : la part en vol (appels partis, pas encore comptés) n'est connue que du processus qui les envoie ; deux
lancements simultanés peuvent donc ensemble dépasser le plafond du jour de quelques appels. Le coût réel d'un appel peut
dépasser son pire cas estimé (estimation de l'entrée à 1 jeton pour 3 caractères), comme pour les plafonds de session.
Les tables sont créées au démarrage (aucune migration).

## Appels réels

`tests/test_claude_api_real.py` (ignoré sans `ANTHROPIC_API_KEY`) : un appel par type (sortie structurée, boucle
d'outils, texte libre puis lecture du cache), en Claude Haiku 5.5, moins de 0,05 $ au total. À lancer seulement quand
une tâche le demande.
