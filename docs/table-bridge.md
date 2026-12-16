# Pont authentifié de table (tâche 17)

La délégation est limitée à `service/table`, Bearer émis par le hub pour
`rpg-gm-agents`, scope `gm-agents:run`, allocation MJ de campagne encore active.
Les autres identités machine sont refusées. Le service table ne peut pas appeler
les routes architecte, publication, fermeture de session ou médias.

`subject_sub` désigne explicitement l'humain destinataire/auteur (`user/<uuid>`).
Il est obligatoire pour les machines et interdit pour une identité humaine.
Le serveur relit son rôle au hub, le contexte de la session table, son roster
actif et l'affectation personnage → utilisateur. La vraie fiche doit confirmer
propriétaire, campagne, univers et édition ; son nom remplace celui du navigateur.
Le service table ne peut pas remplacer ce contrôle par sa propre allocation MJ.

Le client sortant gm-agents doit disposer de `hub:read` et `hub:membership`
pour `rpg-hub`, des scopes de lecture habituels pour characters/rules/codex et
de `table:read`, `table:state`, `table:write` pour les dés privés. Les origines
restent configurées par l'opérateur, jamais transmises dans les DTO.

## Sessions et reçus de création

`POST /api/v1/sessions` conserve le DTO existant et ajoute :

```json
{
  "table_session_id": "<uuid hub/table>",
  "operation_id": "<uuid stable de création>",
  "subject_sub": "user/<uuid du MJ>",
  "campaign_ref": "campaign/<uuid>",
  "universe_ref": "codex:universe/aria",
  "edition_id": "dnd5e-srd-5.2.1",
  "character_refs": ["characters:character/<uuid>"],
  "lang": "fr"
}
```

La machine doit fournir un MJ humain courant, les PJ exacts du roster actif et
les métadonnées du contexte hub. Une graine fournie par une machine est refusée.
Création, liaison unique et reçu sont atomiques. Répéter une opération restitue
la même session ; changer sa commande ou son contexte autoritaire donne 409.
Une nouvelle opération sur une table déjà liée donne également 409.

`GET /api/v1/table-sessions/{table_uuid}?subject_sub=user/<uuid>` retrouve le
`SessionOut` lié sans créer de second MJ. `GET /api/v1/sessions/{gm_uuid}`
accepte le même paramètre de délégation. Les dépenses cumulées sont masquées au
joueur. Le contexte et les droits sont relus même pour une réponse déjà reçue.
Les humains peuvent utiliser la création idempotente liée en donnant
`operation_id` sans `subject_sub` ; le chemin historique sans opération reste
compatible.

Les arrivées et changements de PJ utilisent la [synchronisation explicite du
roster](table-roster.md), sans recréer la session ou rejouer ses effets.

## Tours, projection et reprise

`POST /api/v1/sessions/{gm_uuid}/turns` :

```json
{
  "subject_sub": "user/<uuid>",
  "operation_id": "<uuid stable de l'action>",
  "actor": {"character_ref": "characters:character/<uuid>", "name": "Elarion"},
  "text": "J'ouvre la porte.",
  "lang": "fr",
  "mode": "ai_gm"
}
```

Le nom est recalculé côté serveur. Une campagne hub `ai` accepte `ai_gm` ; une
campagne `human` refuse les actions automatiques des joueurs et réserve
`human_gm` au MJ (propositions privées, aucun effet appliqué).
Le rôle, mode, roster et propriétaire sont vérifiés avant lancement, avant
chaque jet, avant chaque effet et avant publication de la narration. Un
changement de contexte fait échouer le tour sans poursuivre les mutations.

Le SSE existant reste `id: <seq>`, `event: <nom>`, `data: <JSON métier>`.
Chaque donnée ajoute `turn_id`, `seq` et **`event_visibility: all|gm`**.
Ce dernier champ décrit l'événement ; il est distinct du `visibility: public|gm`
d'un reçu de dé. Le frontend déduplique avec `(turn_id, seq)`.

La garde d'autorité est relancée avant chaque trame. Si elle échoue en cours de
flux (par exemple joueur sorti de la présence du hub, contexte changé), la
trame retenue n'est pas transmise : le flux se termine par une trame `error`
(`event_visibility: all`, numéro de la trame retenue) qui porte le code de la
garde (`not_found`, `conflict`…). Pour la table, une trame `error` termine le
tour en échec ; la relecture par opération reste refusée par la même garde.
La présence au hub reste exigée pendant tout le tour : un joueur qui n'est
plus à la table ne reçoit pas la suite.

`GET /api/v1/sessions/{gm_uuid}/turns/{turn_uuid}?subject_sub=…` et
`GET /api/v1/sessions/{gm_uuid}/turn-operations/{operation_uuid}?subject_sub=…`
retournent :

```json
{
  "turn_id": "<uuid>",
  "status": "running|completed|failed|cancelled",
  "events": [{"seq": 1, "event": "turn.started", "visibility": "all", "data": {}}]
}
```

Un joueur ne reçoit que les événements publics ; le MJ reçoit aussi les secrets
avec leur visibilité explicite. La liste des tours accepte aussi `subject_sub`.
Les lectures liées vérifient le hub actuel. Une déconnexion SSE n'annule pas le
tour : utiliser la recherche par opération puis relire le même tour jusqu'à
son état terminal. Il n'existe pas d'abonnement de reprise `Last-Event-ID`.
Un POST identique terminé rejoue les événements stockés ; un POST encore actif
retourne 409. Modifier acteur, texte, nom demandé, mode, langue ou contexte
sous la même opération donne 409. Aucun nouveau dé ou effet lors de la reprise.

gm-agents ne publie pas narration/effets dans le journal hub : table en reste
responsable, avec une clé stable dérivée de `(turn_id, seq)`. Les événements
`effect.applied` portent un reçu characters et ne doivent **jamais** être
réappliqués par table. Les dés sont déjà journalisés par table et portent
`journal_owner=table`, `event_id` et `operation_id` d'origine.

## Garde-fous de table : carte X, correction, retour en arrière

Le corps d'un tour accepte aussi `x_card: true` (carte X jouée depuis le tour précédent, sans auteur) et
`trigger: "correction" | "correction_forced"` (ou `"range_request"` avec `range_request_id`, exception de portée : voir
[table-dice.md](table-dice.md)). Événements ajoutés : `x_card.applied`, `correction.applied`,
`correction.refused`. `POST /api/v1/sessions/{gm_uuid}/turns/{turn_uuid}/rewind` (MJ de la campagne, délégué par la
table) efface la transcription du dernier tour avant que la table ne restaure son état. Détail :
[table-safety.md](table-safety.md).

## Annulation persistante

`POST /api/v1/sessions/{gm_uuid}/turns/{turn_uuid}/cancel` reçoit
`{operation_id: UUID, subject_sub: "user/<uuid>"}`. L'auteur humain vérifié ou
un MJ courant peut annuler. La délégation table est vérifiée comme pour un tour.
Le reçu contient `turn_id`, `operation_id`, `status`, `effects_preserved` et
`rollback:false`. Une répétition identique restitue son reçu ; réutiliser
l'opération pour une autre cible donne 409.

L'intention d'annuler est persistée avant l'interruption. Le serveur arrête le
LLM et les effets restants. Si une mutation characters est déjà partie, il
attend son résultat borné et conserve son reçu avant d'émettre l'unique terminal
`turn.cancelled`. Les effets connus comme appliqués restent appliqués : aucun
rollback annoncé. Un échec de transport reste décrit par l'événement de rejet,
sans relance automatique susceptible de doubler un effet. La relecture expose
les reçus et le snapshot characters reste l'autorité de son état.

Une course avec un tour déjà terminé restitue son état existant sans ajouter
un second terminal. Après crash, une intention d'annulation persistée devient
`cancelled` ; un tour simplement interrompu devient `failed`. Les deux gardent
leurs événements et ne sont jamais relancés automatiquement.

## Suspension par l'hôte

`POST /api/v1/sessions/{gm_uuid}/suspend` et `/resume` reçoivent
`{operation_id: UUID, subject_sub: "user/<uuid>"}` : la console de l'hôte de la table (H-5) suspend ou reprend
le MJ IA interne. Par délégation, seul un MJ courant de la campagne y a droit ; sans table liée, un utilisateur
MJ de la campagne y a droit directement. Tant que la session est suspendue, tout nouveau tour est refusé (409,
`details: [{code: session_suspended}]`) et `GET /sessions/{id}` expose `suspended: true`. Un tour déjà commencé
n'est pas touché : la table l'annule par l'annulation persistante ci-dessus. La table reste l'autorité (elle
bloque aussi sa file et refuse les écritures MCP du MJ IA suspendu) ; gm-agents est une seconde barrière.

## Consultations privées

`POST /api/v1/consult/arbiter|narrator|scene` conserve ses champs existants et
accepte `subject_sub` et `operation_id`. Pour toute consultation liée,
`operation_id` est requis et les trois types disposent d'un reçu persistant.
Le sujet doit être MJ actuel. Les réponses restent `visibility=gm`,
`applied=false` ; elles ne sont ni diffusées au joueur ni mémorisées comme un
tour. Un retry identique ne refait aucun appel LLM/dé ; changement de contenu,
contexte ou opération encore pendante/échouée retourne 409.
MCP `consult_arbiter`, `consult_narrator`, `suggest_scene` relaient les mêmes
champs et les mêmes contrôles.

## Exploitation et preuve

Une seule instance active reste requise (verrous et tâches par session en
mémoire). Quatre tables additives stockent reçus, commandes et intentions
d'annulation ; aucune colonne métier historique n'est supprimée. Les anciens
tours sans empreinte complète restent consultables ; une machine ne les rejoue
pas comme une nouvelle commande certifiée.

```sh
.venv/bin/pytest -q tests/test_table_bridge.py tests/test_table_bridge_real.py
```

La preuve réelle utilise les vrais hub, table, rules, characters, codex et media,
leurs JWT et leurs API ; seul le LLM est scripté. La création et l'affectation
des PJ passent par les API actuelles, sans rattachement SQL. Le scénario couvre
création/reprise après nouvelle instance, SSE/dés sans double tirage, trois
consultations privées, annulation active et conservation d'un vrai soin déjà
commité, mode/roster modifiés, deux campagnes, expiration, exclusions et panne.

La preuve de reprise utilise le fournisseur normal `HubTokenProvider` et le
vrai endpoint HTTP d'émission pour toutes les audiences. Le hub distingue les
émissions réussies des échecs de credentials (quota de réussite adapté aux
consommateurs multiaudience, TTL et scopes inchangés).

Après toute lecture distante d'autorité, le bridge recontrôle le JWT. Après
lecture de fiche il recharge le contexte et le roster réels, puis l'allocation
machine et le rôle humain, et compare leur empreinte avant de rendre Authority.
Les appels LLM et les outils relisent cette autorité avant/après leurs awaits.
Une mutation déjà commise conserve son reçu avant l'arrêt du tour : une
expiration ou annulation ne transforme jamais un reçu connu en rollback.
