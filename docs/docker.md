# Image Docker

Image prête pour Traefik (réseau externe `net-multimedia`), **sans mise en ligne** : rien n'est déployé ni publié par ce dépôt.

```sh
cp .env.example .env            # renseigner : hub, fournisseur LLM, modèles, tarifs (jamais commité)
docker compose build
docker compose up -d            # 127.0.0.1:${GM_AGENTS_PORT:-8002} + routeur Traefik gm-agents.jdr.yvenat.eu
```

## Construction
- Dockerfile **multi-étapes** : une roue est construite dans `builder`, l'image finale n'a ni outil de build ni sources ;
- utilisateur **non root** (`rpg`, uid/gid 10001, paramétrables), `/healthz` en HEALTHCHECK (sonde de vie, sans appel fournisseur) ;
- rpg-kit : `vendor/rpg_kit-0.1.1-py3-none-any.whl` est contrôlée par `sha256sum -c` puis installée par son chemin exact
  (`pip install --no-index --no-deps --force-reinstall`), sans index ni résolution par nom ; `/wheels` et `/vendor` sont
  supprimés de l'image finale ;
- `.dockerignore` : pas de `.git`, `.ai`, tests, bases locales, `.env`.

## Exécution (compose.yaml)
Système de fichiers en **lecture seule**, `/tmp` en tmpfs, `cap_drop: ALL`, `no-new-privileges`, port lié à 127.0.0.1, base SQLite sur le volume
`gm_agents_data` (`/var/gm-agents`, Postgres possible via `GM_AGENTS_DATABASE_URL` + extra `postgres`), réseau `net-multimedia` uniquement,
étiquettes Traefik (TLS, sonde `/healthz`). Aucun secret dans le dépôt : tout vient du `.env` (modèle : `.env.example`).
Démarrage refusé en production (`GM_AGENTS_ENV=production`) sans `GM_AGENTS_HUB_URL` ou avec le fournisseur factice, et sans modèle/tarif
pour un appel LLM (code 2, message net). La partie de démo du hub reste jouable sans clé : le faux fournisseur réactif ne
sert qu'elle en production (mode démo, `docs/spec-v1.md` §10). En-tête `Host` filtré par `GM_AGENTS_ALLOWED_HOSTS` (400 sinon).

## Vérifié (2026-10-14, Docker 29.4.0, droits d'usage disponibles)
| Contrôle | Résultat |
|---|---|
| `docker build` | image `rpg-gm-agents:local` (≈ 200 Mo), `Config.User=rpg`, `id` = uid 10001 |
| démarrage + HEALTHCHECK | `healthy` ; `GET /healthz` → 200 `{"status":"ok","service":"rpg-gm-agents"}` + `X-Request-ID` |
| lecture seule | `touch /app/x` → « Read-only file system » ; seul `/var/gm-agents` (volume) est inscriptible |
| persistance | `docker restart` : de nouveau `healthy`, base `gm-agents.sqlite` conservée sur le volume |
| MCP / REST | `POST /mcp` (initialize, tools/list → 5 outils) ; `POST /api/v1/sessions` sans jeton → 401 enveloppe commune |
| `Host` inconnu | `evil.example` → 400 `bad_request` ; hôte autorisé → 200 |
| production mal configurée | fournisseur factice / sans hub : sortie 2 « … (fake_in_production) », pas de traceback |
| `docker compose config` + `up -d --build` | OK ; conteneur sur `net-multimedia` ; étiquette `Host(...)`, sonde `/healthz`, port 8000 ; `down -v` propre |

Les essais ont utilisé `GM_AGENTS_ENV=dev` + `LLM_PROVIDER=fake` (aucun appel fournisseur, aucun coût) ; le démarrage réel en production exige le hub
et les clés (voir `.env.example`). Aucun Traefik ni domaine réel n'a été sollicité.
