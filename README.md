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
