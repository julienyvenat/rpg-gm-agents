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
| D4 | L'arbitre **cite** les règles appliquées (`rules:<type>/<slug>` + `edition_id`) ; une résolution mécanique sans citation est invalide et refusée par le validateur. |
| D5 | Le LLM ne tire jamais un dé lui-même : il appelle l'outil `roll_dice`. Tant que `table` n'existe pas, cet outil est **local**, journalisé, à graine reproductible (§4). |
| D6 | Le LLM ne modifie jamais un état directement : il émet des **propositions d'effets** que le code valide puis applique (mode IA) ou ne fait que présenter (mode MJ humain). |
| D7 | Testable sans table ni réseau : fournisseur LLM factice scriptable, clients MCP en mémoire, harnais CLI de partie scriptée. |
| D8 | Le prompt utilisateur et le contenu de session ne sont jamais journalisés ; seuls ids, rôles, durées, jetons et coûts le sont. |
| D9 | Pas de bibliothèque partagée : le module JWT de référence est copié (`rpg_gm_agents/security.py`). |

## 2. Rôles d'agents

| Rôle | Entrée → sortie | Outils exposés (registre, tâche 03) |
|---|---|---|
| `router` | texte joueur + contexte court → `PlayerIntent` (`action`, `roleplay`, `system`, `ignore`) | aucun |
| `arbiter` | intention d'action + état du PJ → `Resolution` (rolls, règles citées, effets proposés) | rules (`search_rules`, `get_section`, `get_entity`, `query_entities`, `get_character_mechanics`), characters lecture (`get_character`, `check_bonus`), `roll_dice` local |
| `narrator` | résolution + mémoire + lore → texte | codex lecture (`search_lore`, `get_location`, `get_npc`, `get_scene`), characters lecture publique |
| `director` | narration → décision média + prompts | media (`list_styles`) ; la génération est lancée par le code, pas par le LLM |
| `architect` | consigne → brouillon d'univers | codex écriture (`create_entity`), rules lecture |

Chaque rôle ne voit **que** les outils de sa ligne. Le LLM n'a pas d'autre
levier que ces outils et la sortie structurée.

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
`seed`, un état (`open`/`closed`) et son budget.

### 3.2 Événements émis (SSE, `text/event-stream`)

Chaque événement : `id` (séquence du tour), `event`, `data` JSON. Ordre
garanti :

| `event` | Contenu |
|---|---|
| `turn.started` | `turn_id`, `session_id`, `mode`, `seed` |
| `intent` | `intent`, `summary`, `target`, `action_type` |
| `roll` | `roll_id`, `expression`, `dice`, `modifier`, `total`, `reason` (jamais produit par le LLM) |
| `rule.cited` | `ref` (`rules:spell/fireball`), `edition_id`, `excerpt` court, `license`, `attribution` |
| `effect.proposed` | `effect_id`, `kind` (`damage`, `heal`, `spend_slot`, `add_condition`), cible, paramètres, `rule_refs` |
| `effect.applied` / `effect.rejected` | `effect_id`, résultat du MCP characters (`receipt`) ou `code` d'erreur |
| `narration` | `text` (un événement final ; `narration.delta` pour le flux), `lang`, `visibility` |
| `media.requested` | `job_id`, `kind` (`image`/`speech`), `status=queued` ; non bloquant |
| `turn.completed` | `turn_id`, `usage` (jetons, coût estimé), `duration_ms` |
| `error` | enveloppe d'erreur commune (§6) ; le flux se termine |

Les événements sont persistés (`TurnEvent`) : `GET /api/v1/sessions/{id}/turns/{turn_id}`
les relit sans LLM. Un tour **non-jeu** (`system`, `ignore`) n'émet que
`turn.started`, `intent`, éventuellement `narration` (réponse système
courte, sans effet) et `turn.completed`.

### 3.3 Propositions vs effets appliqués

1. Le LLM propose des effets (`effect.proposed`).
2. Le code valide : type connu, cible = PJ de la campagne, montants entiers
   positifs bornés, au moins une règle citée, ressource disponible.
3. Mode `ai_gm` : appel MCP characters (`apply_damage`, `heal`,
   `spend_slot`, `add_condition`) avec `expected_version` lu juste avant et
   `operation_id` dérivé de `(turn_id, effect_id)` → rejouable sans double
   application. Succès → `effect.applied` ; refus → `effect.rejected`,
   la narration est alors produite **à partir des effets réellement
   appliqués**, jamais des propositions refusées.
4. Les effets sur des PNJ/monstres ne sont **pas** appliqués en v1 (pas
   d'état de table) : ils sont émis comme `effect.proposed` avec
   `applicable=false` (voir hors v1).

### 3.4 Mode MJ humain et consultations

`human_gm` et les endpoints `/consult/*` ne font **jamais** de mutation :
sorties = propositions, rolls journalisés comme conseil, rien appliqué
automatiquement. Le MJ humain applique lui-même via characters/table.

## 4. Dés

Tant que `table` n'est pas disponible, `roll_dice` est un outil local :

- expressions `NdM[+|-K]`, N ≤ 100, M ≤ 1000, plus `adv`/`dis` pour d20
  (avantage/désavantage) ; toute autre forme est refusée.
- PRNG déterministe : `Random(f"{session.seed}:{turn_seq}:{roll_index}")`.
  Même graine + même séquence d'appels → mêmes résultats (reproductible
  pour le banc d'évaluation). La graine est aléatoire à la création de la
  session (`secrets`) sauf paramètre explicite.
- chaque jet est un événement `roll` persisté avec `reason` et rattaché au
  tour ; il n'est pas modifiable par le LLM.
- quand `table` existera, l'outil délègue au service table (même
  signature) ; la graine ne s'applique plus qu'au mode local/évaluation.

## 5. Modèle de données (SQLModel)

| Table | Champs principaux |
|---|---|
| `Session` | `id` (uuid), `campaign_ref`, `universe_ref`, `edition_id`, `owner_sub`, `seed`, `status`, `lang`, `budget_tokens`, `budget_eur`, `spent_tokens`, `spent_eur`, `created_at`, `closed_at` |
| `Turn` | `id`, `session_id`, `seq`, `operation_id` (unique par session), `actor_ref`, `input_hash` (pas le texte brut en log), `intent`, `status`, `usage`, `created_at` |
| `TurnEvent` | `turn_id`, `seq`, `event`, `data` (JSON) |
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
| `POST /sessions` | créer (`campaign_ref`, `universe_ref`, `edition_id`, `lang`, `seed?`, budgets) | `gm-agents:turn` + MJ de la campagne |
| `GET /sessions/{id}` | état, budget consommé | idem |
| `POST /sessions/{id}/close` | clôturer | idem |
| `POST /sessions/{id}/turns` | tour en SSE (§3) | `gm-agents:turn` |
| `GET /sessions/{id}/turns/{turn_id}` | relecture des événements | `gm-agents:turn` |
| `GET /sessions/{id}/turns` | liste paginée (`limit/offset`, ordre `seq`, `id`) | `gm-agents:turn` |
| `POST /consult/arbiter` · `/consult/narrator` · `/consult/scene` | consultation MJ humain, sans effet | `gm-agents:consult` + MJ |
| `POST /generate/universe` · `GET /generate/{job_id}` · `POST /generate/{job_id}/publish` | architecte, brouillon puis publication humaine | `gm-agents:generate` |
| `GET /healthz` | sonde de vie, sans appel fournisseur | — |

Conventions : `lang=en|fr` (défaut `en`), pagination `items/total/limit/offset`,
enveloppe d'erreur unique `{error:{code,message,details},request_id}`,
`X-Request-ID`, logs JSON UTC sans secret, OpenAPI `/api/docs`.
Codes propres : `budget_exceeded` (429), `llm_unavailable` (503),
`upstream_unavailable` (503), `rule_citation_missing` (422 côté
consultation ; en tour, résolution repliée sur un refus propre),
`session_closed` (409).

## 7. Outils MCP exposés (tâche 11)

Transport `/mcp` (HTTP streamable) et stdio `rpg-gm-agents mcp`.

| Outil | Effet |
|---|---|
| `service_info` | public |
| `consult_arbiter` | lecture : propose une résolution citée, ne modifie rien |
| `consult_narrator` | lecture : propose une narration |
| `suggest_scene` | lecture : propose médias/mise en scène |
| `generate_content` | crée un **brouillon** codex (jamais publié) |

Descriptions rédigées pour un agent MJ. Erreurs métier `isError=true` avec
code commun. Attribution (`license`, `attribution`/`sources`) dans chaque
résultat qui cite des règles ou du lore.

## 8. Identité et autorisation

- Utilisateur : JWT RS256 `aud=rpg-gm-agents`, scopes `gm-agents:turn`,
  `gm-agents:consult`, `gm-agents:generate`. Seul le **MJ de la campagne**
  (claim `campaigns`) peut créer une session et lancer un tour `ai_gm` ;
  un joueur de la campagne peut soumettre un tour sur son propre PJ dans une
  session ouverte par le MJ. Les écritures re-vérifient l'appartenance au
  hub quand il existe (sinon refus en production, contrat identité).
- Appels sortants : jeton de service par audience (`rpg-rules`,
  `rpg-characters`, `rpg-codex`, `rpg-media`), scopes minimaux
  (`rules:read`, `characters:read`, `characters:state`, `codex:read`,
  `codex:write`, `media:generate`). Aucune usurpation de `sub`
  utilisateur. Dev : fichiers jetons par audience (`GM_AGENTS_TOKEN_DIR`),
  issuer dev interdit en production.
- Le service ne contourne pas la visibilité du codex : le narrateur reçoit
  la **vue joueur** du lore pour toute sortie `visibility=all` ; la vue MJ
  ne sert qu'aux sorties `visibility=gm` (§9).

## 9. Visibilité et révélations

La narration produite pour les joueurs ne peut contenir que du lore
visible pour la campagne (`search_lore` avec `campaign_ref`, vue joueur).
Le contexte « secret MJ » n'est transmis au LLM qu'en mode consultation MJ
ou pour du contexte étiqueté `gm` dont la sortie reste `visibility=gm`.
Révéler quelque chose est une action explicite (`reveal`, codex) proposée
au MJ, jamais appliquée automatiquement en v1.

## 10. Budget et configuration

Variables : `LLM_PROVIDER` (`openrouter|openai|gemini|fake`),
`<PROVIDER>_API_KEY`, `MODEL_ROUTER`, `MODEL_ARBITER`, `MODEL_NARRATOR`,
`MODEL_DIRECTOR`, `MODEL_ARCHITECT`, `MAX_TOKENS_PER_TURN` (défaut 8000),
`MAX_TOKENS_PER_SESSION` (200000), `MAX_COST_EUR_PER_TURN` (0,10),
`MAX_COST_EUR_PER_SESSION` (5,00), `RULES_MCP_URL`, `CHARACTERS_MCP_URL`,
`CODEX_MCP_URL`, `MEDIA_MCP_URL`, `GM_AGENTS_DATABASE_URL`,
`GM_AGENTS_ENV` (`dev|production`). Les plafonds sont vérifiés avant chaque
appel LLM ; dépassement → `budget_exceeded`, tour interrompu proprement.
Prix par modèle : table de tarifs configurable ; coût inconnu → refus
(cohérent avec media).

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

## 13. Questions ouvertes (non bloquantes, défaut retenu)

| # | Question | Défaut retenu v1 | Qui |
|---|---|---|---|
| Q1 | Plafonds de coût par défaut (0,10 €/tour, 5 €/session) | valeurs ci-dessus, configurables | Julien, après premiers essais réels |
| Q2 | Modèle par rôle par défaut | rôle léger (router, director) et rôle fort (arbiter, narrator, architect), noms réglés par `.env` ; aucune clé commitée | Julien |
| Q3 | Un joueur peut-il déclencher un tour sans MJ connecté ? | oui, sur son PJ, si la session `ai_gm` est ouverte | Julien |
| Q4 | Effets sur PNJ avant table | émis non appliqués (`applicable=false`) | revue avec rpg-table |
| Q5 | Journal des tours côté hub | stocké localement ici ; export hub à la tâche d'intégration | plateforme |

Aucune question ne bloque le développement : aucune n'est passée en
`human_decision`.
