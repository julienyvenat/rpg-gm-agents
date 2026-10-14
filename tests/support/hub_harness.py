"""Lancé avec le Python du venv de rpg-hub : démarre un vrai hub (issuer réel) en HTTP local.

Argument : dossier de données. Écrit une ligne JSON sur stdout puis sert jusqu'à SIGTERM.
"""
import json
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn
from rpg_hub.api.app import create_app
from rpg_hub.config import Settings

data = Path(sys.argv[1])
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
origin = f"http://127.0.0.1:{port}"
app = create_app(Settings(data, "sqlite:///" + str(data / "hub.sqlite"), origin=origin, development=True))
accounts, issuer = app.state.accounts, app.state.issuer
admin = accounts.bootstrap("admin", "A-private-long-password")
issuer.rotate()
_, cookie = accounts.login("admin", "A-private-long-password", "local")
grants = {"rpg-rules": ["rules:read"], "rpg-codex": ["codex:read"], "rpg-characters": ["characters:read", "characters:state"],
          "rpg-media": ["media:read", "media:generate"]}
secret = issuer.register_service(admin.id, cookie, "gm-agents", grants, {"campaign/demo": "gm"}, False)
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.05)
print(json.dumps({"origin": origin, "secret": secret}), flush=True)
while True:
    time.sleep(1)
