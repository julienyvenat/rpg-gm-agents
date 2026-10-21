# Plafonds de budget (jetons et euros)

Quatre plafonds sont vérifiés avant chaque appel LLM (pire cas réservé) puis après (consommation réelle) :

| Plafond | Variable | Défaut |
|---|---|---|
| jetons par tour | `MAX_TOKENS_PER_TURN` | 60 000 |
| jetons par session | `MAX_TOKENS_PER_SESSION` | 1 500 000 |
| euros par tour | `MAX_COST_EUR_PER_TURN` | 0,10 |
| euros par session | `MAX_COST_EUR_PER_SESSION` | 1,00 |

Une session peut recevoir des plafonds plus bas à la création (`budget_tokens`, `budget_eur`), jamais plus hauts que ceux du service.

## Pourquoi ces valeurs

Le **plafond en euros est le garde-fou principal** : c'est lui qui borne la dépense réelle, quel que soit le modèle (un modèle
cher l'atteint bien avant les plafonds de jetons). Les plafonds de jetons sont un filet indépendant du tarif : ils bornent une
boucle d'outils qui s'emballe ou un tarif mal configuré. On ne les retire pas, on les règle pour qu'ils ne se déclenchent pas
en jeu normal.

Mesure e2e historique (10 tours, modèle payant bon marché) : 177 830 jetons pour 0,0136 EUR, soit ~24 000 jetons par tour d'action
(routeur, arbitre en 6 à 10 appels d'outils, narrateur) et ~0,08 EUR par million de jetons. L'ancien plafond de session
(200 000) tombait donc après ~8 tours d'action alors que 0,0136 EUR sur 0,30 EUR étaient dépensés.

* **Par tour : 60 000** (~2,5 x un tour d'action typique). Un tour avec sort, plusieurs cibles et relectures de règles monte
  vers 30 000 à 40 000 ; au-delà, c'est une dérive.
* **Par session : 1 500 000** (~60 tours d'action à 24 000). Une séance de plusieurs dizaines de tours tient, avec de la
  marge pour les tours plus lourds, la compaction de mémoire et les consultations. À 1,5 M jetons, un modèle à ~3 EUR/M
  atteindrait 4,5 EUR : le plafond de1 EUR coupe donc avant les jetons.

Pour un autre usage, ajuster les variables ; ne jamais les supprimer (valeur positive obligatoire).

## Réponse reçue mais inutilisable

Une réponse HTTP200 invalide consomme les jetons déclarés avant son rejet.
Si la consommation manque, vaut zéro ou contient des compteurs invalides
(entiers uniquement, de0 à2³¹−1 par compteur), toute la réservation est imputée.
Le coût est calculé avec les prix configurés, sans prétendre reconstituer une
facture fournisseur. Le contrôle gratuit reste obligatoire même si les arguments
d’outil sont illisibles. Aucun outil n’est exécuté et cette erreur n’est pas
retentée automatiquement. Le journal `llm.response.failed` indique la phase
de lecture et les compteurs, sans contenu du modèle ni arguments.

Un rejet HTTP explicite libère toujours la réservation ; une sortie structurée
refusée après lecture normale a déjà été comptée et ne l’est pas deux fois.

## Que voit-on quand un plafond saute ?

* **API GM directe** : événement SSE `error`, code `rate_limited` (429), message qui nomme le plafond
  (`Turn token budget exhausted`, `Session cost budget exhausted`, ...) et `details: [{"code": "budget_exceeded",
  "scope": "turn|session", "unit": "tokens|eur"}]`. Aucun montant ni valeur de plafond.
* **Table, joueur** : la projection publique masque les détails internes et expose seulement `service_unavailable` / `Agent turn failed`. Le MJ dispose du flux complet.
* **MJ** : en plus, un événement `resolution.warning` (visibilité `gm`, `code: budget_exceeded`) avec `scope`, `unit`, `limit` et `spent`
  (nom volontairement existant : le client SSE de rpg-table rejette tout nom d'événement hors de sa liste blanche).
* **Logs** : ligne `budget.exceeded` (scope, unit, limit, spent) et `turn.failed` avec le code de raison.

## Livraison texte gratuite

`GM_AGENTS_FREE_ONLY=true` impose des prix nuls et vérifie un coût annoncé nul
à chaque réponse fournisseur. Le plafond en euros ne remplace pas cette garde.
Les plafonds de jetons restent actifs pour borner le travail, même sans frais.
Les essais Nemotron ont atteint60kjetons avec des recherches distinctes et des
corrections d’arguments ; cela ne prouve ni un doublon ni un défaut du compteur.
La recette reste en échec sans relèvement des plafonds. Les mesures payantes
historiques ci-dessus ne dimensionnent pas tous les modèles gratuits.
