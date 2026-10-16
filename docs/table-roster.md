# Synchronisation du roster lié (tâche 18)

L'initialisation d'un MJ lié reste une commande explicite du MJ humain. La
liaison table, campagne, univers et édition est unique et immuable. L'arrivée
d'un autre PJ ne crée jamais une seconde session et ne réinitialise aucune
mémoire, dépense, séquence, consultation ni aucun reçu de dé ou d'effet.

Le serveur expose `roster_revision` dans `SessionOut` pour le MJ d'une session
liée ; sa valeur est `null` pour un joueur ou une session sans liaison. Les
anciennes sessions liées démarrent à la révision persistante 1, sans changer
leurs données. Les deux routes suivantes sont réservées au MJ actuel :

* humain : son propre Bearer, sans `subject_sub` ;
* machine : exclusivement `service/table`, audience `rpg-gm-agents`, scope
  `gm-agents:run`, allocation MJ encore active et `subject_sub` explicite du MJ
  humain courant. Les autres machines et les joueurs sont refusés.

`GET /api/v1/sessions/{gm_uuid}/roster?subject_sub=user/<mj_uuid>` retourne :

```json
{
  "session_id": "<uuid GM plain>",
  "table_session_id": "<uuid hub/table plain>",
  "roster_revision": 1,
  "character_refs": ["characters:character/<uuid>"],
  "roster_changed": true
}
```

Les références décrivent le roster enregistré ; `roster_changed` compare ce
snapshot au roster actif du hub. Cette lecture ne déclenche aucune mutation.

`POST /api/v1/sessions/{gm_uuid}/roster/sync` accepte exclusivement :

```json
{
  "operation_id": "<uuid stable de synchronisation>",
  "expected_roster_revision": 1,
  "subject_sub": "user/<mj_uuid>"
}
```

La révision est un entier strict positif. Aucun roster ni nom ne peut être
fourni par le navigateur ou le LLM. Le hub paginé fournit les affectations
actives ; les fiches characters confirment propriétaire, campagne, univers,
édition et nom. Le serveur recharge le contexte après ces lectures, revalide
allocation machine, rôle humain, expiration et empreinte avant transaction.

Réponse 200, enregistrée atomiquement avec le nouveau roster :

```json
{
  "session_id": "<uuid GM plain>",
  "table_session_id": "<uuid hub/table plain>",
  "operation_id": "<uuid stable de synchronisation>",
  "roster_revision": 2,
  "character_refs": ["characters:character/<uuid du PJ actuel>"]
}
```

Chaque nouvelle opération validée incrémente la révision de 1, même si les PJ
sont identiques. Une répétition strictement identique restitue le reçu initial,
y compris après réponse perdue ou redémarrage, après contrôle des droits
actuels. Elle ne réapplique pas la synchronisation et ne consomme aucun LLM,
dé ou effet. Ce reçu peut être relu pendant un tour actif. Une nouvelle
opération de synchronisation est refusée tant qu'un tour est actif.

| Situation | Réponse |
| --- | --- |
| PJ actuel absent du roster enregistré, lors d'un nouveau tour lié | 409, `details: [{"code":"roster_changed"}]` |
| Révision attendue obsolète | 409, `roster_changed` |
| Tour ou synchronisation en cours | 409, `turn_in_progress` |
| Même opération avec autre révision ou auteur | 409 |
| Roster/contexte modifié pendant validation | 409 |
| Humain déléguant un tiers, joueur ou autre machine | 403 |
| Affectation retirée, exclusion ou allocation révoquée | 404 |
| JWT expiré | 401 |
| Hub indisponible | 503 |
| Champs arbitraires, UUID invalide, révision non entière | 422 |

Les erreurs utilisent l'enveloppe commune `error.code`, `error.message` et
`error.details`. Les réponses liées restent privées (`Cache-Control: no-store`).

Le parcours table est : initialisation explicite MJ ; action d'un nouveau PJ ;
conflit `roster_changed` ; proposition de synchronisation au MJ ; commande MJ
avec révision courante et nouvelle opération ; nouvelle action avec une nouvelle
opération. Table conserve les opérations sans fabriquer de roster. Le simple
retour en présence du même PJ n'exige ni nouvelle session ni synchronisation.
Un ancien PJ retiré reste refusé par l'autorité actuelle, même si ses événements
et reçus historiques restent conservés. La reprise d'un ancien tour ne doit
jamais servir à appliquer de nouveau ses effets.

Les reçus de consultation conservent leur empreinte d'autorité gm17 : après
changement de roster, un ancien POST de consultation peut retourner 409. Son
reçu enregistré reste intact ; une nouvelle consultation exige une nouvelle
opération et les droits actuels.

Les verrous de session sont partagés avec le démarrage des tours ; la transaction
verrouille aussi la session et recontrôle révision et tour actif. Une instance
active unique reste nécessaire, comme pour les tâches de tour existantes. Aucune
nouvelle route MCP ou permission d'administration n'est ouverte.

```sh
.venv/bin/pytest -q tests/test_table_roster.py tests/test_table_roster_real.py
```

La preuve utilise les vrais hub/characters/table/rules/codex/media et leurs
émissions HTTP ordinaires. Seul le LLM est scripté. Création, rattachement de
campagne, retrait/réinvitation, affectation et présence du nouveau PJ passent
par les API/domaines réels sans association métier SQL. Le scénario vérifie un
soin déjà commité, ses événements et les reçus de dés/consultation inchangés,
la concurrence tour/sync, les droits, le redémarrage puis le tour du nouveau PJ.
