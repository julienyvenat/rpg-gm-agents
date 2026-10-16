# rpg-gm-agents

Service de la plateforme JDR (dossier racine `/home/julieny/rpg-platform`). Spec : `docs/spec-v1.md` (à écrire, tâche 01).

## Installation

```sh
python3.10 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/rpg-gm-agents serve      # http://127.0.0.1:8000 : /healthz, /api/docs, /mcp
.venv/bin/rpg-gm-agents mcp        # MCP en stdio
```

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
