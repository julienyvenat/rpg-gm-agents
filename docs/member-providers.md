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

Les appels d'un membre entrent au suivi des coûts local (`llm_cost`) sous `member-anthropic` ou `member-openrouter` :
jamais dans le crédit Claude API de la plateforme (`llm/guard.py`), et **jamais de bascule sur le faux fournisseur**.

## Refus (raison de `LLMUnavailable`, reprise par la relève du lot 4)

| Raison | Cas |
|---|---|
| `ai_provider_not_accepted` | accord absent ou retiré, membre parti, séance close |
| `ai_provider_key_missing` | clé supprimée |
| `provider_session_cap`, `provider_month_cap` | l'estimation dépasserait un plafond du membre (rien n'est envoyé) |
| `ai_provider_subscription` | façon « abonnement Claude » : la partie se joue par la passerelle MCP, pas par le MJ IA interne |
| `no_ai_provider` | production hors préprod sans fournisseur choisi et accepté (FIP-3), ou `LLM_PROVIDER=none` |
| `provider_keys_disabled` | pas de clé maître, ou clé maître différente de celle du hub |
| `ai_provider_hub_unavailable` | hub injoignable |

Modèle hors `MEMBER_PRICES` : refus `budget_exceeded` (`unknown_price`) avant toute réservation.

## Passerelle MCP (façon « abonnement Claude »)

Si l'hôte a choisi un fournisseur pour la partie, la passerelle `/claude/mcp` ne confie la table qu'au membre désigné pour
son abonnement Claude **et** qui a accepté (sinon `ai_provider_not_accepted`, avec une consigne pour Claude). Une partie
sans choix au hub (parties d'avant) garde la seule désignation de la table : l'abonnement du membre ne coûte rien à la
plateforme.

## Configuration

| Variable | Rôle |
|---|---|
| `GM_AGENTS_HUB_URL` | active la sélection par partie (toujours présent en production) |
| `GM_AGENTS_PROVIDER_KEY_FILE` | clé maître Fernet, fichier privé 0600 ; illisible = démarrage refusé (`provider_key_file`) ; absente = aucune clé de membre utilisable |
| `LLM_PROVIDER=none` | aucun fournisseur du serveur : seule une partie d'un membre appelle un modèle |
| `GM_AGENTS_ENV=production` sans `GM_AGENTS_DEPLOYMENT=preprod` | aucune partie n'utilise le fournisseur du serveur (FIP-3) ; `LLM_PROVIDER=fake` refusé au démarrage (FIP-4) |

En préprod, une partie sans choix de l'hôte garde le fournisseur du serveur (crédit de test) ; une partie avec un choix
n'utilise **que** la clé du membre.

Limite connue : les agents hors séance (architecte, préparation, mémoire de campagne, traduction) ne sont pas liés à une
partie et gardent le fournisseur du serveur ; avec `LLM_PROVIDER=none` ils sont refusés.

## Tests

`tests/test_member_providers.py` : clé du membre déchiffrée et utilisée pour le modèle de l'hôte, coût rapproché, aucune
clé dans les journaux ni les requêtes ; jamais sans accord, retrait à l'appel suivant ; plafond refusé avant l'appel ;
rapprochement manqué sans casser le tour ; jamais de faux fournisseur ; aucun fournisseur par défaut en production ;
passerelle réservée au membre de l'abonnement ; câblage des services. Le hub est simulé ; aucune vraie clé.
