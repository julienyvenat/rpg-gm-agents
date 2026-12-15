# rpg-gm-agents

[![tests](https://github.com/julienyvenat/rpg-gm-agents/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/julienyvenat/rpg-gm-agents/actions/workflows/tests.yml) [![verifications](https://github.com/julienyvenat/rpg-gm-agents/actions/workflows/verifications.yml/badge.svg?branch=main)](https://github.com/julienyvenat/rpg-gm-agents/actions/workflows/verifications.yml)

Service de la plateforme JDR (dossier racine `/home/julieny/rpg-platform`). Spec : [docs/spec-v1.md](docs/spec-v1.md).

## État de validation

Une partie HTTPS réelle de dix tours est terminée sur la pile isolée avec `openai/gpt-4.1-mini` : combat table, lore projeté et droits courants. [Preuves, revues et limites](../docs/validation-2026-10-21.md). Le choix du modèle de production, la validation qualitative et les médias réels restent ouverts ; les fixtures média ne valent pas validation fournisseur.

## Installation

```sh
python3.10 -m venv .venv
.venv/bin/pip install -e ".[dev]"
echo "1cba45d139ae7a4abb571dd66b20755260de1303f5260f0f0e3c799684e835b1  vendor/rpg_kit-0.1.1-py3-none-any.whl" | sha256sum -c -
.venv/bin/pip install --no-index --no-deps --force-reinstall vendor/rpg_kit-0.1.1-py3-none-any.whl
.venv/bin/pytest
.venv/bin/rpg-gm-agents serve      # http://127.0.0.1:8000 : /healthz, /api/docs, /mcp
.venv/bin/rpg-gm-agents mcp        # MCP en stdio
```

rpg-kit (vérification d'identité partagée, `../rpg-kit`) vient **uniquement** de la roue vendue `vendor/`, épinglée par
sha256 et installée par son chemin exact : il n'est déclaré dans aucune dépendance résolvable (le nom `rpg-kit` est libre
sur PyPI). Mise à jour : `../rpg-kit/scripts/vendor.sh .` puis reporter le nouveau sha256 ici, dans le `Dockerfile` et dans
`tests/test_rpg_kit_origin.py`.

## Identité et hub
Vérification des JWT, cache JWKS, appel identity-check au hub et lecture des fichiers de jeton viennent de rpg-kit
(`rpg_kit.jwks`, `rpg_kit.hub`, `rpg_kit.secrets`) ; dépendances FastAPI, scopes, erreurs et logs restent dans le service.
Comportements depuis la migration (tâche rpg-kit 05) :

- JWKS : TTL strict de 300 s, **même pendant une panne de la source** (l'ancienne copie servait des clés périmées pendant
  sa pause de 10 s) ; rafraîchissement seulement pour un `kid` inconnu, au plus 1 / 30 s ; 64 Kio, 1 à 8 clés (JWKS vide
  refusé), statut 200 seul ; tout le document est contrôlé (aucune partie privée, `kid` distincts).
- **Aucune clé utilisable (source JWKS en panne, cache expiré) : 401 `unauthorized`** au lieu de 503
  `service_unavailable` (`jwks_unavailable`) : le contrat identity-v1 dit « si aucune clé connue n'est disponible, refus de
  l'authentification », et rpg-kit ne distingue pas cette cause d'un jeton invalide.
- Démarrage refusé (`ConfigError`, code 2) : `GM_AGENTS_JWKS_FILE` hors `GM_AGENTS_ENV=dev` (`jwks_file_forbidden`),
  URL et fichier ensemble (`jwks_misconfigured`), URL JWKS non HTTPS (`jwks_url_invalid`), URL du hub non HTTPS hors dev
  (`hub_url_insecure` ; l'ancienne copie acceptait `http://` pour l'appartenance).
  Aussi `claude_test_key_in_production` : `ANTHROPIC_API_KEY` (crédit Claude API de test) en production hors préprod
  (`GM_AGENTS_DEPLOYMENT=preprod`), voir [docs/claude-api.md](docs/claude-api.md) ; `provider_key_file` :
  `GM_AGENTS_PROVIDER_KEY_FILE` refusée ou mal formée ; `server_provider_in_production` : production hors préprod sans
  `LLM_PROVIDER=none`, voir [docs/member-providers.md](docs/member-providers.md).
- **URL du hub** (`GM_AGENTS_HUB_URL`) : une origine seule, sans chemin, requête, fragment ni identifiants ; HTTPS, sauf en
  `GM_AGENTS_ENV=dev` où HTTP n'est accepté que vers loopback (`localhost`, `127.0.0.1`, `::1`) — un nom de service Docker
  en `http://` est refusé même en dev (utiliser HTTPS, ou un port publié sur loopback). Raisons exactes au démarrage :
  `hub_url_insecure` (schéma/hôte non autorisé) et `hub_url_invalid` (chemin, requête, fragment ou identifiants).
- Annulation d'un tour pendant un appel d'outil : toujours `turn.cancelled`. Le SDK MCP pouvait avaler l'annulation et la
  convertir en `upstream_unavailable` (service ayant pourtant répondu 200) ; `HttpMcpBackend.call` la relève désormais.
- Appartenance au hub : réponse ≤ 16 Kio, 5 s, 200 seul, `role` exigé exactement pour une appartenance active,
  `X-Request-ID` de la requête transmis. Échec : 503 `service_unavailable` avec la raison rpg-kit (`hub_unavailable`,
  `hub_unauthorized`, `hub_forbidden`, `invalid_response`) ; une erreur du fournisseur de jeton garde sa propre raison.
- Émission de jetons de service (`HubTokenProvider`, sans équivalent rpg-kit, reste ici) : réponse ≤ 16 Kio non compressée,
  délai total borné, `X-Request-ID` transmis.
- Fichiers de jeton (`GM_AGENTS_TOKEN_DIR`, `RPG_TOKEN_FILE`) : `rpg_kit.secrets` — fichier régulier 600/400 du compte du
  service, sans lien, ≤ 16 Kio, ASCII sans espace interne ; **dossier parent** au compte du service (ou root) et non
  modifiable par le groupe ni les autres (créer les dossiers de jetons en 0700) ; chemins avec `.`/`..` refusés. Raisons :
  `token_unavailable` (absent), `token_file_insecure`, `token_file_too_large` (avant : tronqué à 20 000 caractères),
  `token_file_invalid` (vide ou non ASCII ; avant : vide = `token_unavailable`).

## Vue joueur du codex (activation en production)
Fermée par défaut. Après déploiement du codex (>= `289f46b`, argument `view="player"`), définir `GM_AGENTS_CODEX_PLAYER_VIEW=projection`
dans l'environnement de gm-agents et redémarrer ce seul service ; procédure complète, contrôles et retour arrière :
[docs/player-view-codex.md](docs/player-view-codex.md).

## Plafonds, médias, combat, lectures de fiches
[docs/budget.md](docs/budget.md) (plafonds jetons/euros et leurs défauts), [docs/media-policy.md](docs/media-policy.md) (politique de
génération, signal d'échec), [docs/table-combat.md](docs/table-combat.md) (démarrage de combat côté table),
[docs/character-read-cache.md](docs/character-read-cache.md) (dédoublonnage de `get_character`).

## Journaux
JSON sur stderr, un événement par ligne (`timestamp` UTC en `Z`, `level`, `service`, `event`, `message`) : le message est
fixe par événement (`logging_utils.MESSAGES`), jamais le texte libre d'un enregistrement ; champs en liste blanche.
Tout autre enregistrement (bibliothèques, uvicorn via `LOG_CONFIG`) devient `library_event` / « Library event », comme
dans codex et media.

## Point de santé (page santé, lot 1)
`GET /healthz` (sans authentification, toujours 200) rend `status`, `service`, `version` (`RPG_VERSION` de l'image, `null`
sinon), `started_at` et `dependencies.database` (`SELECT 1`, résultat gardé 10 s ; base en panne : `down`, `status`
global `degraded`). Avec l'en-tête `X-Sante-Token` égal à `RPG_SANTE_TOKEN` : `metrics.ai_providers` (appels, erreurs,
appels de plus de 20 s et relèves par fournisseur, rôle et partie ; jamais de clé, de montant ni de texte) et
`GET /healthz/journaux?after=<seq>&limit=<n>` (les 5 000 dernières lignes de log, déjà filtrées, sans les accès à
`/healthz` ; 404 sans le jeton). Code : `rpg_gm_agents/sante.py` ; contrat : rpg-platform
`docs/conventions-inter-services.md`, « Point de santé enrichi et collecte ».

## Agent traducteur des règles (lot 7)

`rpg-gm-agents translate-rules [--limit 10] [--target condition/<slug> ...]` traite, hors partie, la file
« requested » de rpg-rules : il lit le texte de chaque règle, demande une recette en briques au modèle
(`MODEL_TRANSLATOR`, sinon `MODEL_ARCHITECT`), la fait contrôler par rpg-rules puis la **propose**. Seul le
gardien des règles valide ; une proposition ne s'exécute jamais. Voir [docs/rules-translation.md](docs/rules-translation.md).

## Agent de préparation du scénario

`rpg-gm-agents prepare [--watch] [--limit 10] [--scene universe/<slug>:scene/<slug> ...]` vide, hors partie, la file
de préparation du codex : pour chaque scène enregistrée au Studio, il écrit narration, prompt d'image, ambiance
musicale, répliques des PNJ présents et textes d'attente, plus le stock de textes d'attente de l'univers
(`MODEL_PREPARER`, sinon `MODEL_ARCHITECT`). Il ne reprépare que les éléments touchés et ne regénère jamais un
élément corrigé à la main. Voir [docs/preparation.md](docs/preparation.md).

## Identité des PNJ (architecte d'univers)

`rpg-gm-agents identities [--watch | --until-done] [--universe universe/<slug>] [--limit 20]` vide, hors partie, la file
des tâches d'identité du codex : portraits et voix candidates de chaque PNJ créé, cri d'une créature muette, puis,
une fois la voix confirmée par le créateur dans le Studio, ses répliques fétiches enregistrées avec cette voix.
`--until-done` sert au lot nocturne. Voir [docs/npc-identity.md](docs/npc-identity.md).

## Harnais de partie scriptée

```sh
.venv/bin/rpg-gm-agents play docs/scenarios/demo-fake.json --fake         # modèle et MCP factices, sans réseau
.venv/bin/rpg-gm-agents play ma-partie.json                               # vrais MCP (RULES_MCP_URL, CHARACTERS_MCP_URL…) et vrai modèle
```

## Banc d'évaluation
`rpg-gm-agents bench` : 16 situations rejouables, vérifications par code, rapport comparatif modèle/prompt. Voir [docs/bench.md](docs/bench.md).

## Serveur MCP
Outils `consult_arbiter`, `consult_narrator`, `suggest_scene`, `generate_content` (+ `service_info` public), HTTP `/mcp` ou stdio :
```sh
RPG_TOKEN_FILE=/chemin/prive/gm-agents.token rpg-gm-agents mcp
```
Les outils consultent seulement (rien n'est appliqué), réservés au MJ de la campagne (scopes `gm-agents:consult`, `gm-agents:generate`).

## Docker
Image multi-étapes non root, `compose.yaml` pour Traefik (`net-multimedia`), `.env.example` sans secret : voir [docs/docker.md](docs/docker.md).

Pont de table authentifié : [DTO, délégation humaine, SSE, reprise et annulation](docs/table-bridge.md).

Roster lié : [synchronisation explicite MJ, révision et reçus](docs/table-roster.md).
Les parties liées utilisent `gm-agents:run` ; seul `service/table` peut déléguer explicitement un sujet humain courant.

## Démonstration MJ IA (LLM fake)
`.venv/bin/python scripts/demo_mj_ia.py [--ambiance auto|real|stub]` : un MJ IA (fournisseur fake) mène une session HTTP
(loopback) avec 2 joueurs simulés sur 3 tours, avec ambiance (`open_scene`). rpg-gm-agents ne déclenche pas l'ambiance de
rpg-media : le script joue l'orchestrateur ; `real` utilise la bibliothèque `rpg_media` si installée (voix fake), sinon un
STUB local signalé comme tel. Garde : `tests/test_demo_mj_ia.py`.
