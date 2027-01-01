# rpg-gm-agents — Spec v1

Service « cerveau du MJ IA » de la plateforme JDR. Il reçoit une action de
joueur, la classe, la résout avec les règles réelles (arbitre), la raconte
(narrateur), décide des médias (directeur de scène) et applique les effets
dans les autres services, **uniquement via leurs MCP**. Il assiste aussi le
MJ humain (consultations) et génère du contenu dans le codex (architecte
d'univers). Conforme aux [conventions inter-services](../../docs/conventions-inter-services.md)
et au [contrat d'identité](../../docs/identity-v1.md).

Sources reprises d'AIGM (code de référence, pas cible d'intégration) :
`router.py` (classification), `arbitrator.py` (outil de dés + sortie
structurée), `narrator.py`, `scene_editor.py`, `image_prompter.py`,
`universe_architect.py`, `llm_config.py`, orchestration procédurale de
`main.py`, consultations `gm_consult_narrator` / `gm_consult_arbitrator`.

## 1. Décisions

| # | Décision |
|---|---|
| D1 | Aucun accès direct à une base d'un autre service : rules, characters, codex, media (puis hub, table) par MCP seulement. |
| D2 | La mémoire de session (historique, résumé glissant) est possédée ici (corrige le narrateur d'AIGM sans historique). Stockage SQLModel, SQLite en dev, Postgres en prod. |
| D3 | Fournisseurs LLM interchangeables (OpenRouter, OpenAI, Gemini) derrière une interface unique, appelés en HTTP (`httpx`), sans SDK fournisseur. Modèle par rôle (`MODEL_<ROLE>`), plafonds de jetons et de coût par tour et par session. |
| D4 | L'arbitre **cite** les règles appliquées (`rules:<type>/<slug>` pour une entité, `rules:section/<section_id>` pour une section, + `edition_id`) ; une résolution mécanique sans citation est invalide et refusée par le validateur. |
| D5 | Le LLM ne tire jamais un dé lui-même : il appelle l'outil `roll_dice`. Tant que `table` n'existe pas, cet outil est **local**, journalisé, à graine reproductible (§4). |
| D6 | Le LLM ne modifie jamais un état directement : il émet des **propositions d'effets** que le code valide puis applique (mode IA) ou ne fait que présenter (mode MJ humain). |
| D7 | Testable sans table ni réseau : fournisseur LLM factice scriptable, clients MCP en mémoire, harnais CLI de partie scriptée. |
| D8 | Le prompt utilisateur et le contenu de session ne sont jamais journalisés ; seuls ids, rôles, durées, jetons et coûts le sont. |
| D9 | Pas de bibliothèque partagée : le module JWT de référence est copié (`rpg_gm_agents/security.py`). |

## 2. Rôles d'agents

| Rôle | Entrée → sortie | Outils exposés (registre, tâche 03) |
|---|---|---|
| `router` | texte joueur + contexte court → `PlayerIntent` (`action`, `roleplay`, `system`, `ignore`) | aucun |
| `arbiter` | intention d'action + état du PJ → `Resolution` (rolls, règles citées, effets proposés) | rules (`search_rules`, `get_section`, `get_entity`, `query_entities`, `get_character_mechanics`), characters lecture (`get_character`), `roll_dice` local ; rules `list_editions`, `list_entity_types` |
| `narrator` | résolution + mémoire + lore → texte | codex lecture (`search_lore`, `get_location`, `get_npc`, `get_scene`) ; carnet de groupe des joueurs (`read_group_notebook`) ; l'état public des PJ lui est fourni par le code, pas par un outil |
| `director` | narration → décision média + prompts | media (`list_styles`) ; la génération est lancée par le code, pas par le LLM |
| `architect` | consigne → brouillon d'univers (sortie structurée) | rules lecture seulement ; **aucun outil de mutation codex** |

Les outils codex (lecture : `search_lore`, `get_location`, `get_npc`, `get_scene` ; écriture : `create_entity`, `update_entity`) sont publiés par le serveur codex avec `universe_id` obligatoire (injecté depuis la session) ; un outil du catalogue marqué `planned` serait refusé (`tool_unavailable`) tant que `enable_planned` est faux ; un test de contrat compare le catalogue aux serveurs réels. `create_entity` et `update_entity` ne sont jamais exposés au LLM (publication au nom de l'utilisateur, §8.1). Les outils portant un `ident` de PJ n'acceptent que les PJ de la session (contexte), jamais un UUID choisi par le modèle. Chaque rôle ne voit **que** les outils de sa ligne. Le LLM n'a pas d'autre
levier que ces outils et la sortie structurée.

Le bonus d'un jet n'est **pas** demandé à `check_bonus` (capacité non
exposée par characters, erreur contrôlée `unsupported` traitée comme cas
normal) : l'arbitre le calcule depuis `get_character_mechanics` (catalogue
de l'édition épinglée) et `get_character`, et cite les règles utilisées.
Si une donnée manque, la résolution est refusée proprement (`resolution.refused`
motif `insufficient_data`), jamais estimée.

## 3. Contrat de tour

### 3.1 Entrée

`POST /api/v1/sessions/{session_id}/turns`, corps :

```json
{
  "actor": {"character_ref": "characters:character/<uuid>", "name": "Elarion"},
  "text": "Je tire sur le gobelin avec mon arc.",
  "lang": "fr",
  "mode": "ai_gm",
  "operation_id": "<uuid>"
}
```

`mode` : `ai_gm` (effets appliqués) ou `human_gm` (propositions seulement,
voir §3.4). `operation_id` rend le tour idempotent : rejouer le même UUID
renvoie les événements enregistrés sans relancer le LLM ni réappliquer
d'effet. La session porte `campaign_ref`, `universe_ref`, `edition_id`,
un état (`open`/`closed`) et son budget.

**Référence univers** (convention inter-services, `<service>:<type>/<slug>`) :
`universe_ref` est stocké et renvoyé partout (sessions, jobs d'architecte, vues,
média) sous la forme `codex:universe/<slug>`, comme hub, characters et table.
Toutes les entrées (REST `POST /sessions` et `POST /generate/universe`, MCP
`generate_content`, harnais/banc) l'acceptent ; la forme locale du codex
`universe/<slug>` reste acceptée **temporairement** et est normalisée à
l'entrée. Refus explicites (422 / `validation_error`) : autre service
(`rules:universe/x`), autre type (`codex:npc/x`), slug invalide, plus de
128 caractères. L'identifiant local `universe/<slug>` n'est produit qu'au
moment d'appeler le codex (argument `universe_id` des outils codex et
`EntityCreate.universe_id` de la publication), en un point unique
(`refs.codex_universe_id`) ; une réponse du codex portant un autre
`universe_id` est refusée (`codex_universe_mismatch`). La liaison à une table
compare les formes normalisées. Au démarrage, une migration de données
idempotente réécrit les `universe_ref` courts déjà en base
(`game_session`, `generation_job`).

### 3.2 Événements émis (SSE, `text/event-stream`)

Chaque événement : `id` (séquence du tour), `event`, `data` JSON. Tant qu'aucun
événement ne part (appel au modèle en cours), le flux envoie toutes les 5 s le
commentaire SSE `: keepalive`, que les lecteurs ignorent : la table coupe un flux
muet après 15 s. Ordre
garanti :

| `event` | Contenu |
|---|---|
| `turn.started` | `turn_id`, `session_id`, `mode` (la graine n'est **jamais** émise, voir §4) |
| `intent` | `intent`, `summary`, `target`, `action_type` |
| `roll` | `roll_id`, `expression`, `dice`, `modifier`, `total`, `reason` (jamais produit par le LLM) |
| `rule.cited` | `ref` (`rules:spell/fireball`, ou `rules:section/spells/casting-spells` pour une section), `edition_id`, `excerpt` court, `license`, `attribution` |
| `effect.proposed` | `effect_id` (`a<action>.e<i>`, unique par tour), `kind` (`damage`, `heal`, `spend_slot`, `add_condition`), cible, `params` (montant **calculé par le code** depuis `roll_ids` et `fraction` full/half, jamais fourni par le LLM), `damage_type`, `rule_refs`, `applicable` |
| `resolution.warning` | `code=effects_dropped`, `count` ; visibilité `gm` : des effets annoncés par le modèle ont été rejetés par la validation |
| `resolution.refused` | `code` (`insufficient_data`, `rule_citation_missing`…), sans effet ni jet supplémentaire |
| `effect.applied` / `effect.rejected` | `effect_id`, `receipt` du MCP characters (+ `at_zero_hp` et `concentration_dc` pour des dégâts) ou `code` (`version_conflict`, `slot_unavailable`, `prerequisite_failed`, `state_not_initialized`…) |
| `narration` | `text` (un seul événement final en v1 ; le flux `narration.delta` est reporté), `lang`, `visibility` |
| `media.requested` (journal du tour, ajouté APRÈS `turn.completed`) | `job_id`, `kind` (`image`/`speech`), `status`. Le directeur de scène tourne en tâche de fond une fois le tour terminé : il n'est jamais attendu et n'apparaît donc pas dans le flux SSE ; il se relit par `GET /sessions/{id}/turns/{turn_id}` et `GET /sessions/{id}/media[/{job_id}]` (relai de `get_job`, état final mémorisé, fichier chez rpg-media). `media.failed` (`kind`, `code`, `job_id` si le job a été créé ; visibilité `gm`) sinon, y compris quand rpg-media refuse le job EN DIFFÉRÉ (suivi en tâche de fond, voir `docs/media-policy.md`) |
| `provider.waiting`, `provider.retrying` | aucun champ (visibilité `all`) : un appel de modèle tarde, puis un nouvel essai part après un fournisseur muet ou en panne passagère (Messages d'erreur guidés, ME-11, voir `docs/member-providers.md`) |
| `turn.completed` | `turn_id`, `usage` (jetons, coût estimé), `duration_ms` |
| `error` | enveloppe d'erreur commune (§6) ; le flux se termine |

**Filtrage par destinataire** : chaque événement porte `visibility`
(`all`|`gm`) fixée par le code. Le flux d'un joueur ne contient que les
événements `all` (pas de `rule.cited`/`effect.proposed` issus de contexte
`gm`, pas de narration `gm`) ; le MJ de la campagne reçoit tout. Le filtrage
est appliqué à l'émission **et** à la relecture `GET …/turns/{turn_id}`.

Les événements sont persistés (`TurnEvent`) : `GET /api/v1/sessions/{id}/turns/{turn_id}`
les relit sans LLM. Intention `system` : réponse courte du narrateur à partir de lectures (état du PJ, règles ; `rule.cited` émis si une règle est citée), sans jet ni effet. Intention `ignore` : aucun appel LLM supplémentaire, aucune narration. Un tour **non-jeu** (`system`, `ignore`) n'émet que
`turn.started`, `intent`, éventuellement `narration` (réponse système
courte, sans effet) et `turn.completed`.

**Concurrence** : un seul tour actif par session (verrou). Un second `POST
…/turns` pendant un tour répond 409 `conflict` (`turn_in_progress`) ;
`seq`, la graine et la mémoire restent donc strictement ordonnés.

### 3.3 Propositions vs effets appliqués

1. Le LLM propose des effets (`effect.proposed`).
2. Le code valide : type connu, cible = PJ de la session, règle citée **lue** (`get_entity`/`get_section`, une simple recherche ne compte pas), montant de dégâts/soins = somme des totaux des `roll_ids` réels (moitié arrondie à l'inférieur si `half`), condition infligée = condition lue (clé catalogue `condition/<slug>`, sans préfixe `rules:`). La disponibilité d'un emplacement est tranchée par characters (`slot_unavailable`).
3. Mode `ai_gm` : appel MCP characters (`apply_damage`, `heal`,
   `spend_slot`, `add_condition`) avec `expected_version` lu juste avant et
   `operation_id` dérivé de `(turn_id, effect_id)` → rejouable sans double
   application. Succès → `effect.applied` ; refus → `effect.rejected`,
   la narration est alors produite **à partir des effets réellement
   appliqués**, jamais des propositions refusées.
   Ordre d'application : les `spend_slot` d'abord ; si le coût échoue, les autres effets de la résolution sont rejetés (`prerequisite_failed`).
   Paramètres par `kind` : `damage` / `heal` : `amount` entier 1..500 (dérivé des jets réels ; un jet d20 n'est pas un jet de dégâts, un jet ne sert qu'à un type d'effet et à une seule fois par cible) ;
   `spend_slot` : `pool` (`spellcasting`|`pact`) et `level` 1..9 ;
   `add_condition` : `ref` du catalogue rules. `operation_id` = UUIDv5 de
   `turn_id:effect_id`. `expected_version` (≥ 1) est relu (`get_character`)
   **avant chaque effet** (plusieurs effets sur un PJ = relectures
   successives) ; sur 409, une seule relecture + un retry, puis
   `effect.rejected` (`version_conflict`). État non initialisé : le service
   n'a pas `characters:write`, l'effet est rejeté (`state_not_initialized`).
4. Les effets sur des PNJ/monstres ne sont **pas** appliqués en v1 (pas
   d'état de table) : ils sont émis comme `effect.proposed` avec
   `applicable=false` (voir hors v1).

### 3.4 Mode MJ humain et consultations

`human_gm` et les endpoints `/consult/*` ne font **jamais** de mutation :
sorties = propositions, rolls journalisés comme conseil, rien appliqué
automatiquement. Le MJ humain applique lui-même via characters/table.

## 4. Dés

Tant que `table` n'est pas disponible, `roll_dice` est un outil local :

- expressions `NdM[+|-K]`, N ≤ 100, M ≤ 1000 ; suffixes `adv` / `dis`
  uniquement sur `1d20` (`1d20+5 adv` : deux d20, le meilleur/pire retenu,
  les deux conservés dans l'événement) ; toute autre forme est refusée.
- un mode `adv` / `dis` n'existe que si le module de règles de la partie le
  déclare (Starfinder 2e n'en a pas) : sinon `roll_mode_not_in_rules`, aucun dé tiré.

### Système de règles de la partie (CDC Systèmes de règles multiples, SR-1, SR-3)

Les consignes de l'arbitre ne contiennent aucune règle propre à un système. À
chaque tour, le code lit dans rpg-rules les facettes `resolution` et
`action_economy` du module de l'édition de la partie (`get_rules_module`, une
fois par tour, `rules_system.py`) et ajoute aux consignes un bloc « SYSTÈME DE
RÈGLES » : dé de test, modes, cibles des tests, degrés de réussite, marge
critique, résultats naturels, critiques, échelle des difficultés, économie
d'action. La lecture est citable (`rules:module/resolution`, avec la licence du
module). La sortie de l'arbitre porte `degree` (un degré du module, sinon
écarté) ; `success` suit ce degré. Le degré passe dans les faits du narrateur
et dans la réponse de la consultation du MJ humain.
- PRNG déterministe : `Random(f"{session.seed}:{turn_seq}:{roll_index}")`.
  Même graine + même séquence d'appels → mêmes résultats (reproductible
  pour le banc d'évaluation). La graine est tirée par le serveur (`secrets`) à la
  création de la session, **reste secrète** (jamais dans un événement, une
  réponse REST/MCP ou un log) et ne peut être fixée que par le MJ/opérateur
  en mode évaluation (`GM_AGENTS_ENV=dev`, option `seed` refusée en
  production). Sinon un joueur pourrait prédire ses jets.
- chaque jet est un événement `roll` persisté avec `reason`, `natural` et `crit` (20/1 naturel d'un 1d20) et rattaché au tour ; il n'est pas modifiable par le LLM. Une `reason` est obligatoire et **unique par tour** (pas de relance pour choisir le meilleur), 10 jets au plus par tour ; **tous** les jets du tour sont émis, cités ou non.
- quand `table` existera, l'outil délègue au service table (même
  signature) ; la graine ne s'applique plus qu'au mode local/évaluation.

## 5. Modèle de données (SQLModel)

| Table | Champs principaux |
|---|---|
| `Session` | `id` (uuid), `campaign_ref`, `universe_ref`, `edition_id`, `owner_sub`, `seed` (secrète, jamais sérialisée), `status`, `lang`, `budget_tokens`, `budget_eur`, `spent_tokens`, `spent_eur`, `created_at`, `closed_at` |
| `Turn` | `id`, `session_id`, `seq`, `operation_id` (unique par session), `actor_ref`, `input_hash` (pas le texte brut en log), `intent`, `status`, `usage`, `created_at` |
| `TurnEvent` | `turn_id`, `seq`, `event`, `visibility` (`all`/`gm`), `data` (JSON) |
| `MemoryMessage` | `session_id`, `seq`, `role` (`player`/`gm`/`system`), `visibility` (`all`/`gm`), `text`, `turn_id` |
| `MemorySummary` | `session_id`, `upto_seq`, `text` (résumé glissant), `updated_at` |
| `ToolTrace` | `turn_id`, `role`, `tool`, `service`, `args_hash`, `ok`, `error_code`, `duration_ms` |
| `GenerationJob` | architecte : `id`, `universe_ref`, `status`, `draft` (JSON), `created_by` |

La mémoire est rattachée à la `session_id` (aucune fuite inter-sessions,
test de non-fuite). Le résumé glissant compacte les messages au-delà d'une
fenêtre (`MEMORY_WINDOW`, défaut 20 messages) via le rôle `narrator`.

## 6. API REST (`/api/v1`)

| Route | Rôle | Scope |
|---|---|---|
| `POST /sessions` | créer (`campaign_ref`, `universe_ref`, `edition_id`, `lang`, `character_refs` (PJ de la session, vérifiés chez characters et de la même campagne), budgets plafonnés par la configuration, `seed` en dev seulement) ; la réponse n'expose jamais la graine | `gm-agents:turn` + MJ de la campagne (appartenance courante au hub) |
| `GET /sessions/{id}` | état, budget consommé | idem |
| `POST /sessions/{id}/close` | clôturer | idem |
| `POST /sessions/{id}/turns` | tour en SSE (§3) | `gm-agents:turn` |
| `GET /sessions/{id}/turns/{turn_id}` | relecture des événements | `gm-agents:turn` |
| `GET /sessions/{id}/media/{job_id}` | statut du média demandé | `gm-agents:turn` |
| `GET /sessions/{id}/turns` | liste paginée (`limit/offset`, ordre `seq`, `id`) | `gm-agents:turn` |
| `POST /consult/arbiter` (`session_id`, `actor_ref`, `text`) · `/consult/narrator` (`session_id`, `text`, `scene_context?`) · `/consult/scene` (`session_id`, `text`) | consultation MJ humain : propositions seulement (la scène suggère aussi l'ambiance du pupitre, `suggestion.music`) (`applied:false`, `visibility:gm`), vue MJ du lore, jets d'un espace séparé des tours (graine, `-n`), rien d'écrit en mémoire ni au journal des tours, aucun appel à characters (écriture) ni à rpg-media ; la dépense compte dans la session ; `ConsultLog` ne garde que type, hash et coût | `gm-agents:consult` + MJ de la campagne (appartenance courante), session ouverte |
| `POST /generate/universe` · `GET /generate/{job_id}` · `POST /generate/{job_id}/publish` | architecte, brouillon puis publication humaine | `gm-agents:generate` |
| `POST /level-up-suggestions` | suggestion pendant une montée de niveau (CDC XP, lot 3, XP-11) : rpg-characters envoie la question du joueur propriétaire (`owner_sub`, ≤ 500 car.), l'étape et ses champs avec les choix valides publiés par le moteur de règles ; réponse `{picks:[{field, value}], explanation}`, chaque `value` prise dans ces choix (les autres sont écartés, et l'explication est alors remplacée par un texte neutre ; aucun choix valide → 503 ; jusqu'à 800 options par champ, corps ≤ 256 Ko). Sans outils ni écriture ; un appel à la fois par joueur, 10 s d'écart (429) ; fournisseur gratuit ou factice seulement, comme les propositions de personnage | service `service/characters`, `gm-agents:run` |
| `GET /healthz` | sonde de vie, sans appel fournisseur ; base contrôlée (`SELECT 1`, gardé 10 s) ; `metrics` avec `X-Sante-Token` | — |

Conventions : `lang=en|fr` (défaut `en`), pagination `items/total/limit/offset`,
enveloppe d'erreur unique `{error:{code,message,details},request_id}`,
`X-Request-ID`, logs JSON UTC sans secret, OpenAPI `/api/docs`.
Pas de code d'erreur hors table commune : le motif précis va dans
`details[{code}]` — `budget_exceeded` → 429 `rate_limited`,
`llm_unavailable` / `upstream_unavailable` → 503 `service_unavailable`,
`llm_rejected` (requête refusée par le fournisseur) et `invalid_model_output` (sortie non conforme après relance) → 503 `service_unavailable`,
`rule_citation_missing` → 422 `validation_error` (consultation ; en tour,
repli sur un refus propre), `session_closed` et `turn_in_progress` → 409
`conflict`. Les `error` SSE reprennent la même enveloppe.

## 7. Outils MCP exposés (tâche 11)

Transport `/mcp` (HTTP streamable) et stdio `rpg-gm-agents mcp`.

| Outil | Effet |
|---|---|
| `service_info` | public |
| `consult_arbiter` | lecture : propose une résolution citée, ne modifie rien |
| `consult_narrator` | lecture : propose une narration |
| `suggest_scene` | lecture : propose médias/mise en scène |
| `generate_content` (`campaign_ref`, `universe_ref`, `edition_id`, `instruction`, `lang`, `size`, `wait_seconds` 0..30) | crée un **brouillon local** (`GenerationJob`), jamais écrit dans codex ni publié ; renvoie `job_id`/statut et, si prêt dans le délai, `draft` + `draft_hash` |

Les outils délèguent en processus à l'API REST (une seule voie d'authentification/validation/autorisation) : Bearer HTTP transmis tel quel, ou fichier privé `RPG_TOKEN_FILE` relu avant chaque outil en stdio. `consult_arbiter` ajoute `sources` (référence, édition, licence, attribution, mention des modifications). Aucun outil d'écriture n'existe. Descriptions rédigées pour un agent MJ. Erreurs métier `isError=true` avec
code commun. Attribution (`license`, `attribution`/`sources`) dans chaque
résultat qui cite des règles ou du lore.

### Façades et scopes

| Façade | Usage | Scopes |
|---|---|---|
| REST `/api/v1` | web/hub/table | tableau §6 |
| MCP HTTP `/mcp` | agent externe, MJ humain | `consult_arbiter`, `consult_narrator`, `suggest_scene` : `gm-agents:consult` ; `generate_content` : `gm-agents:generate` ; `service_info` public |
| MCP stdio | local | idem, jeton lu dans `RPG_TOKEN_FILE` avant chaque outil protégé |
| CLI | `rpg-gm-agents serve`, `mcp`, `play` (harnais de partie scriptée, tâche 06), `eval` (banc, tâche 10) | jetons dev |

`GET /healthz` → `{"status", "service", "version", "started_at", "dependencies": {"database"}}`, sans appel
fournisseur (page santé, lot 1 : README, « Point de santé »). Mêmes règles d'autorisation et mêmes erreurs
sur REST et MCP (logique partagée).

## 8. Identité et autorisation

Tous les contrôles ci-dessous sont implémentés dans `rpg_gm_agents/auth.py` et `api/routes.py` : JWT RS256 d'audience
`rpg-gm-agents` vérifié par la bibliothèque partagée rpg-kit (`rpg_kit.jwks.AsyncJwksCache` : JWKS HTTPS, fichier en dev seulement,
TTL strict de 5 min même pendant une panne, rafraîchissement seulement sur `kid` inconnu, 1 / 30 s ; aucune clé utilisable =
401), jeton **utilisateur**
exigé sur les tours (un jeton machine reçoit 403), scope exact `gm-agents:turn`, rôle de campagne tiré des claims puis
**appartenance courante vérifiée au hub** (`GET /api/v1/identity/check` via `rpg_kit.hub`, jeton `hub:membership`) pour toute écriture ; hub
indisponible = 503, jamais d'autorisation par défaut ; une lecture se contente des claims. Un joueur prouve la propriété de son PJ
avec l'en-tête `X-Characters-Token` (son JWT d'audience `rpg-characters`, transmis tel quel à characters qui renvoie la vue
complète au seul propriétaire) ; sans cet en-tête ou pour un PJ qui n'est pas le sien : 404.

- Utilisateur : JWT RS256 `aud=rpg-gm-agents`, scopes `gm-agents:turn`,
  `gm-agents:consult`, `gm-agents:generate`. Règle unique : seul le **MJ de la
  campagne** (claim `campaigns` = `gm`) crée/clôture une session ; un
  **joueur de la campagne** (claim `player`) peut soumettre un tour dont
  `actor.character_ref` est **son propre PJ** (propriétaire vérifié par `get_character` avec le jeton `rpg-characters` de
  l'**utilisateur** appelant, jamais celui du service : un non-propriétaire
  reçoit 404/403), dans une session `open` de cette campagne.
  Un utilisateur hors campagne : 404. `mode=human_gm` n'est autorisé qu'au MJ. Les écritures re-vérifient l'appartenance au
  hub quand il existe (sinon refus en production, contrat identité).
- Appels sortants : jeton de service par audience (`rpg-rules`,
  `rpg-characters`, `rpg-codex`, `rpg-media`), scopes minimaux
  (`rules:read`, `characters:read`, `characters:state`, `codex:read`,
  `codex:write`, `media:generate`, `media:read`). Aucune usurpation de `sub`
  utilisateur. Dev : fichiers jetons par audience (`GM_AGENTS_TOKEN_DIR`),
  issuer dev interdit en production.
- Le service ne contourne pas la visibilité du codex. Il détient **deux
  identités sortantes** vers codex : `service/gm-agents` avec délégation MJ
  (vue MJ, utilisée seulement pour les sorties `visibility=gm` et les
  consultations MJ) et un jeton **sans délégation MJ** (vue « joueur de la
  campagne », champs révélés seulement) pour tout contenu destiné aux
  joueurs. Le choix du jeton est fait par le code selon `visibility`, jamais
  par le LLM. Test de non-fuite obligatoire (tâche 05) : un secret `gm` ne
  doit apparaître dans aucun prompt ni sortie `visibility=all`.

### 8.1 Publication des brouillons

L'architecte ne produit qu'un `GenerationJob.draft` stocké localement. La
**publication** (`POST /generate/{job}/publish`) est une action humaine : elle
exige le JWT **de l'utilisateur** propriétaire de l'univers (ou MJ autorisé
par délégation codex) ; le service relaie les créations vers codex
(`create_entity`) avec un jeton `rpg-codex` **au nom de l'utilisateur**
(échange de jeton hub, dépendance Q6), jamais avec ses droits de service.
Tant que le hub ne fournit pas cet échange : 503 `service_unavailable`
(`publish_unavailable`) ; sans identité utilisateur valable : 403. Le brouillon
reste consultable. Le statut brouillon côté codex n'est pas supposé : la
publication est la seule écriture dans codex.

Prêts à jouer (YVE-120 R-5) : le scénario du brouillon porte 0 à 4 `pregens`
(nom, accroche, `class_ref`/`species_ref`/`background_ref` confirmés chez rules
par `get_entity` comme les monstres, `portrait_prompt`). À la publication,
avant le scénario, un portrait rpg-media par prêt-à-jouer (`generate_image`
type `portrait` 1024×1024, jeton du service) attendu de façon bornée
(`architect_portrait_delays` : un `get_job` par délai ; `architect_portrait_timeout`
au total) ; un job `done` pose `portrait_asset` = `media:asset/<uuid>`, tout
échec ou dépassement laisse le champ vide sans faire échouer la publication.
Les prêts-à-jouer partent dans `data.pregens` du même `create_entity` que le
scénario ; le résultat des portraits est gardé dans la progression
(`portrait:<clé>`) : une reprise ne les redemande pas.

## 9. Visibilité et révélations

La narration produite pour les joueurs ne peut contenir que du lore
visible pour la campagne (`search_lore` avec `campaign_ref`, vue joueur).
Le contexte « secret MJ » n'est transmis au LLM qu'en mode consultation MJ
ou pour du contexte étiqueté `gm` dont la sortie reste `visibility=gm`.
Révéler quelque chose est une action explicite (`reveal`, codex) proposée
au MJ, jamais appliquée automatiquement en v1.

## 10. Budget et configuration

Variables : `LLM_PROVIDER` (`openrouter|openai|gemini|anthropic|fake|none` ; `anthropic` = Claude API direct, tests et
préprod seulement, voir `docs/claude-api.md` ; `none` = aucun fournisseur du serveur, voir `docs/member-providers.md`),
`<PROVIDER>_API_KEY`, `MODEL_ROUTER`, `MODEL_ARBITER`, `MODEL_NARRATOR`,
`MODEL_DIRECTOR`, `MODEL_ARCHITECT`, `MAX_TOKENS_PER_TURN` (défaut 60000),
`MAX_TOKENS_PER_SESSION` (1500000, voir `docs/budget.md`), `MAX_COST_EUR_PER_TURN` (0,10),
`MAX_COST_EUR_PER_SESSION` (5,00), `RULES_MCP_URL`, `CHARACTERS_MCP_URL`,
`CODEX_MCP_URL`, `MEDIA_MCP_URL`, `HUB_MCP_URL` (mémoire de campagne, MJ seul), `GM_AGENTS_DATABASE_URL`,
`GM_AGENTS_ENV` (`dev|production`). Les plafonds sont vérifiés avant chaque
appel LLM ; dépassement → `budget_exceeded` (+ `scope` turn|session et `unit` tokens|eur dans `details[0]`), tour interrompu proprement.

`LLM_PROVIDER=fake` (dev seulement) branche le **faux fournisseur réactif** (`llm/reactive.py`) : sans clé ni réseau, il
répond seul et de façon déterministe à chaque agent d'un tour (routeur → `roleplay`/`dialogue`, ou `system`/`question` si le
texte du joueur contient « ? », `action`/`skill_check` si le joueur tend l'oreille ; arbitre non mécanique, qui demande au joueur qui tend l'oreille la Perception de sa fiche (`get_section` de l'échelle des DD puis `hidden_roll` requested + check, démo de recette, Jets en un clic) ; monteur de scène → `ignore` ; narration FR en rotation, suivie du titre de la scène en cours du scénario s'il y en a une (démo de recette) ; joueur qui évoque le carnet → lecture du carnet de groupe (`read_group_notebook`) et ses titres cités (démo de recette, CJ-12) ; architecte d'univers → brouillon
d'exemple complet du banc (3 prêts-à-jouer), titre du lore repris de la consigne ; proposition de personnage → classe, espèce et
historique du catalogue reçu, six caractéristiques distinctes ; tout autre schéma → instance minimale valide), aucun autre appel d'outil que `return_to_scenario`, `read_group_notebook`, `get_section` et `hidden_roll`, modèle `fake-reactive`, coût nul. Les tests unitaires et le banc
gardent le `FakeProvider` scriptable ; le harnais l'utilise si le script fournit `llm`, le réactif sinon.

**Mode démo** (CDC « Parcours jusqu'à la première séance », lot 4 ; PRS-7, exception à FIP-4) : la partie de démo du hub
se joue toujours avec le faux fournisseur réactif, sans clé, **en production comme ailleurs**. Seul le hub la désigne :
`demo: true` dans le contexte de séance (`GET /api/v1/sessions/{id}/context`, lu avec le jeton machine à chaque garde).
gm-agents retient la campagne (`demo_campaign`, `rpg_gm_agents/demo.py`) pour les appels qui jouent hors d'un tour
(médias, mémoire de campagne), et le drapeau n'est jamais retiré. En production, le faux fournisseur ne sert **aucune autre
partie** : `LLM_PROVIDER=fake` reste refusé au démarrage, et un appel qui l'atteindrait hors démo est refusé
(`fake_in_production`). Seule exception : la bascule du crédit Claude API de la préprod (`docs/claude-api.md`).

Suivi des coûts : chaque appel facturé d'un vrai fournisseur est consigné dans `llm_cost` (test, agent, modèle, jetons
dont cache, coût) ; `rpg-gm-agents costs` affiche le tableau du mois et le reste du budget (`docs/claude-api.md`).
Prix par modèle : table de tarifs configurable ; coût inconnu → refus
(cohérent avec media).

Partie dont l'hôte a choisi le fournisseur au hub : le MJ IA appelle le modèle avec la clé du membre désigné et accepté,
après réservation sous ses plafonds au hub (`docs/member-providers.md`, `GM_AGENTS_PROVIDER_KEY_FILE`).

## 11. Phases (tâches)

| Tâche | Livrable |
|---|---|
| 02 | Squelette et couche fournisseurs LLM, budgets |
| 03 | Clients MCP, registre d'outils par rôle, traces |
| 04 | Arbitre (règles citées, dés, effets) |
| 05 | Narrateur, mémoire de session, lore visible |
| 06 | Routeur, orchestration, SSE, harnais CLI |
| 07 | Directeur de scène, médias asynchrones |
| 08 | Mode MJ humain (consultations) |
| 09 | Architecte d'univers (brouillons codex) |
| 10 | Banc d'évaluation (≥ 10 situations) |
| 11 | Serveur MCP |
| 12 | Image Docker |
| 13 | Revue finale |

## 12. Hors v1

- Effets sur PNJ/monstres, initiative, positions, battlemap (rpg-table).
- Dés délégués à table, reconnexion WebSocket, journal hub automatique
  (`hub:append_log`) : prévus après hub/table, interface déjà isolée
  (`DiceRoller`, `JournalSink`).
- Voix en temps réel, tour parallèle multi-joueurs, fine-tuning.
- Recherche sémantique propre : tout le lore passe par `search_lore`.

Limites assumées de l'arbitre v1 (ne pas les raconter comme faites) : attaques de PNJ/monstres contre les PJ, résistances/vulnérabilités/immunités, PV temporaires, mort instantanée, jets de mort et stabilisation, retrait d'un état, concentration (le DD `max(10, dégâts/2)` est fourni dans le reçu mais le suivi de la concentration n'existe pas), objets/munitions consommés, ressources de classe et repos, PV des PNJ (le code orchestrateur peut en fournir un `scene_context`). Le banc (tâche 10) mesure la fidélité SRD du vrai modèle sur ces situations. Conséquences pour l'orchestrateur (tâche 06) : la narration ne présente jamais comme faite une consommation d'objet ou un effet PNJ non appliqué (elle part des `effect.applied`), et le service annonce un mode « résolutions isolées » (pas de combat suivi tant que rpg-table n'existe pas).

Limites d'exploitation v1 : un seul processus (le verrou « un tour actif par session » est en mémoire ; en multi-workers seules les contraintes uniques en base protègent) ; au plus 5 sessions ouvertes par campagne ; un tour interrompu par un arrêt brutal est marqué `failed` (`turn_interrupted`) au redémarrage du service principal (`serve`, seul à jouer les tours et les générations de l'architecte ; `prepare`, `identities`, `translate-rules` et le MCP stdio, qui partagent la base, ne reprennent rien) et son `operation_id` rejouable ; la dépense est persistée en cours de tour (après routeur, arbitre, narrateur).

Médias (v1) : désactivés par défaut (`GM_AGENTS_MEDIA=off`), `images` ou `images+speech` ; images de type `scene` seulement (portraits/battlemaps hors v1) ; jamais pour un tour `human_gm`, refusé, système ou hors-jeu, ni pour une narration courte ; au plus une image tous les `GM_AGENTS_MEDIA_MIN_TURNS` (3) tours et `GM_AGENTS_MEDIA_MAX` (20) par session ; `images+speech` produit les deux : plafond commun, espacement propre à chaque type (une image ET/OU une voix tous les N tours) ; l'emplacement est **réservé avant** tout appel coûteux (verrou par session) ; un échec ou un « ignore » compte pour l'espacement, pas pour le plafond ; l'id d'un job media est « job/<uuid> » (UUID nu pour `get_job`) ; le coût EUR des médias reste borné par rpg-media (campagne, estimation obligatoire) : le service ne le lit pas ; la dépense LLM du directeur est comptée dans le budget de session (écritures par delta atomique) ; arrêt propre : les tâches de fond sont attendues 10 s puis annulées ; un échec de média n'affecte ni le tour ni la session.

Budget (v1) : un `SessionBudget` partagé par session (tours, consultations, médias, générations réservent le pire cas sur le même objet : plafond garanti en concurrence, mono-processus) ; un appel annulé en vol impute au moins l'entrée estimée ; la dépense (`spent_*`) n'est visible que du MJ.

Architecte (v1) : `POST /generate/universe` (202, tâche de fond, MJ de la campagne, scope `gm-agents:generate`) → brouillon **privé à son créateur** et relisible seulement tant qu'il est MJ de la campagne (`GET /generate/{id}` renvoie `draft` + `draft_hash`, `PUT /generate/{id}/draft` pour l'édition humaine, 30 éditions max, verrouillé dès la publication entamée, `POST /generate/{id}/publish` avec `confirm_reviewed:true`, `draft_hash` relu et `X-Codex-Token`). Le code valide : quantités plafonnées (small/medium), clés (toujours des slugs codex valides) et références croisées, textes normalisés NFKC sans URL, schéma, balise ni entité HTML, créatures (`base_monster`, rencontres) confirmées chez rules (`unknown_monster` ≠ `rules_unavailable`), avertissements de cohérence (`unused_npc`, `scene_without_outcome`…). La publication crée des `EntityCreate` (lore, lieux, factions, PNJ, scénario, actes, scènes, rencontres, indices ; `visibility=gm`, tag `ai-draft`, ids suffixés par un identifiant du job) **au nom de l'utilisateur** ; les scènes sont créées sans `next_scene_id` puis reliées par `update_entity` (liens avant/arrière/boucles) ; **chaque secret MJ (PNJ, lieu, faction, scène) devient une entité `lore` `gm` séparée** (`gm-secret`) : le body d'une entité révélée ne contient jamais le secret. Transition atomique `ready → publishing` (pas de double publication), reprise sans doublon après échec partiel ou accusé perdu, brouillons/publications interrompus récupérés au démarrage. Hors v1 : relations codex (member_of, located_in… ; faction/lieu d'un PNJ en tags), objets, niveau/équilibrage des rencontres, mise à jour d'entités existantes. Plafonds : tokens/EUR par génération, 2 générations simultanées et 30 par jour par utilisateur, 20 par jour par campagne. Les schémas SQL sont créés au démarrage (pas encore de migrations : changement de schéma = nouvelle base en dev).

## 13. Questions ouvertes (non bloquantes, défaut retenu)

| # | Question | Défaut retenu v1 | Qui |
|---|---|---|---|
| Q1 | Plafonds de coût par défaut (0,10 €/tour, 5 €/session) | valeurs ci-dessus, configurables | Julien, après premiers essais réels |
| Q2 | Modèle par rôle par défaut | rôle léger (router, director) et rôle fort (arbiter, narrator, architect), noms réglés par `.env` ; aucune clé commitée | Julien |
| Q3 | Un joueur peut-il déclencher un tour sans MJ connecté ? | oui, sur son PJ, si la session `ai_gm` est ouverte | Julien |
| Q4 | Effets sur PNJ avant table | émis non appliqués (`applicable=false`) | revue avec rpg-table |
| Q6 | Jeton utilisateur → `rpg-codex` pour publier les brouillons | RÉSOLUE : en-tête `X-Codex-Token` (JWT d'audience rpg-codex du même `sub`, comme `X-Characters-Token`) ; aucun échange hub requis. Tant que le serveur MCP du codex ne publie pas `create_entity`, la publication répond 503 `publish_unavailable` | — |
| Q5 | Journal des tours côté hub | stocké localement ici ; export hub à la tâche d'intégration | plateforme |

Aucune question ne bloque le développement : aucune n'est passée en
`human_decision`.

## Carnet de groupe (CDC Carnet du joueur, lot 3, CJ-12)

Le narrateur lit le carnet de groupe par `read_group_notebook` (rpg-characters, `characters:read`, contrat `docs/notebook.md` de ce
service) pour rebondir sur ce que le groupe retient ou suppose. La campagne est imposée par le code. Le résultat est
borné (10 entrées, titre 120 et texte 600 caractères), ne garde que les entrées `visibility = group` (revérifié ici : aucune entrée
privée n'atteint un prompt, même si le service se trompait), et le texte des joueurs est neutralisé (`<`, `>`, caractères de
contrôle) et présenté comme une donnée, jamais comme une instruction. Aucun outil d'écriture du carnet n'est exposé au modèle ;
service indisponible : l'outil renvoie une erreur et la partie continue sans carnet.
