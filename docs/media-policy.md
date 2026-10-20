# Médias : politique de génération et signal d'échec

## Politique de génération (code, jamais le LLM)

| Réglage | Variable | Défaut | Effet |
|---|---|---|---|
| Mode | `GM_AGENTS_MEDIA` | `off` | `off` : rien n'est jamais demandé. `images` : images de scène. `images+speech` : images et voix. |
| Espacement | `GM_AGENTS_MEDIA_MIN_TURNS` | 3 | Au plus une demande PAR TYPE (image, voix) tous les N tours. Un refus du directeur (« ignore ») ou un échec compte pour l'espacement. |
| Plafond | `GM_AGENTS_MEDIA_MAX` | 20 | Nombre maximal de demandes aboutissant à un job par session (types confondus). Un « ignore » ou un échec ne compte pas. |
| Fournisseurs | `MEDIA_IMAGE_PROVIDER`, `MEDIA_SPEECH_PROVIDER`, `MEDIA_VOICE_ID` | `openrouter-image`, `openrouter-speech`, `alloy` | Transmis tels quels à rpg-media. |
| Suivi des jobs | `GM_AGENTS_MEDIA_WATCH_DELAYS` | `2,5,10,20,30` | Délais (s) entre deux lectures du job après `media.requested` ; `off` désactive. |

Éligibilité d'un tour : mode `ai_gm`, intention `action` ou `roleplay`, résolution non refusée, narration publique d'au moins
40 caractères. Jamais pour un tour MJ humain, une question système ou une narration réservée au MJ.

* **Image** : le directeur de scène (un appel LLM, `director`) décide `generate` ou `ignore` ; il n'accepte `generate` que pour un
  vrai nouveau moment visuel (changement de lieu, créature ou PNJ important, révélation). Dans le test e2e (taverne, dialogues et
  jets) il n'a donc jamais demandé d'image : c'est le comportement attendu, pas un défaut.
* **Voix** (`images+speech`) : pas de décision LLM, une demande dès que l'espacement et le plafond le permettent. C'est pourquoi
  `generate_speech` est appelé tous les 3 tours en e2e.
* L'emplacement est réservé avant tout appel coûteux ; le directeur n'est jamais attendu par le tour.

## Rpg-media refuse les fournisseurs non gratuits : décision produit

Rpg-media n'accepte que des modèles prouvés gratuits (liste approuvée, plafonds de coût à zéro). Il accepte le job (HTTP ok,
`status=queued`) puis le worker le termine en `failed` si le fournisseur n'est pas gratuit, indisponible ou hors quota.
**gm-agents ne contourne pas cette politique** (aucun changement de fournisseur, aucun repli payant).

## Signal d'échec (nouveau)

Avant : le job échouait côté media sans que personne ne le relise (le GET de statut ne rafraîchit qu'à la demande), donc aucun signal.
Maintenant, après `media.requested`, une tâche de fond bornée relit `get_job` aux délais ci-dessus ; dès que le job est terminal :

* la demande (`GET /sessions/{id}/media`) passe à `done` ou `failed` avec son `error_code` (lisible sans appel amont) ;
* à la TRANSITION vers `failed` (une seule fois, que l'observation vienne du suivi ou d'un GET de statut), l'événement
  `media.failed` `{kind, code, job_id}` est ajouté au journal du tour, **visibilité `gm`**. `code` est le code du job s'il est un
  identifiant sûr (`[a-z0-9_.:-]{1,64}`), sinon `job_failed` ; jamais de message fournisseur.

Les échecs détectés plus tôt (appel refusé, prompt inutilisable, LLM indisponible) émettent le même `media.failed`, désormais
aussi en visibilité `gm`. Rien de tout cela ne bloque ni ne fait échouer le tour (le flux SSE du tour est déjà fermé).

### Ce que la table doit savoir

* `media.requested` et `media.failed` sont ajoutés APRÈS `turn.completed` : ils ne passent pas par le flux SSE du tour. La table
  les obtient par la relecture `GET /sessions/{id}/turn-operations/{operation_id}` (déjà acceptée par son client) ou par
  `GET /sessions/{id}/media`. Si la table veut un signal en direct, elle doit relire l'une de ces routes après un tour
  (contrat à confirmer côté table ; rien n'est implémenté dans table ici).
* Le client SSE de rpg-table (`agent_client.EVENTS`) rejette tout nom d'événement inconnu : gm-agents n'ajoute donc aucun nouveau
  nom d'événement (`media.failed` existait déjà).
