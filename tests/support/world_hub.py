"""Lancé avec le Python du hub (+ dépendances manquantes en PYTHONPATH) : VRAI hub pour l'intégration complète.

Arguments : dossier de données, dossier des jetons d'appartenance. Écrit une ligne JSON sur stdout puis lit des commandes
JSON (une par ligne) sur stdin et répond par une ligne JSON :
  {"op": "user_token", "user": "admin"|"alice", "aud": "rpg-codex"}  -> {"token": ...}
  {"op": "membership_files"}  -> écrit `<dir>/<service>.token` (mode 600, jeton rpg-hub/hub:membership de 5 min)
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

data, members = Path(sys.argv[1]), Path(sys.argv[2])
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
origin = f"http://127.0.0.1:{port}"
PASSWORD = "A-private-long-password"
app = create_app(Settings(data, "sqlite:///" + str(data / "hub.sqlite"), origin=origin, development=True))
accounts, issuer, campaigns = app.state.accounts, app.state.issuer, app.state.campaigns
admin = accounts.bootstrap("admin", PASSWORD)
alice = accounts.register("alice", PASSWORD, accounts.invite(admin.id))
issuer.rotate()
cookies = {"admin": accounts.login("admin", PASSWORD, "harness")[1], "alice": accounts.login("alice", PASSWORD, "harness")[1]}
gm = {"sub": admin.id, "token_use": "user", "scope": ["hub:read", "hub:write"], "campaigns": {}}
player = {**gm, "sub": alice.id}
campaign = campaigns.create(gm, {"en": "Real services", "fr": "Services réels"}, "codex:universe/aria", "dnd5e-srd-5.2.1", "ai")
campaigns.accept(player, campaigns.invite(gm, campaign.id))
grants = {"rpg-rules": ["rules:read"], "rpg-codex": ["codex:read"], "rpg-characters": ["characters:read", "characters:state"],
          "rpg-media": ["media:read", "media:generate"]}
secret = issuer.register_service(admin.id, cookies["admin"], "gm-agents", grants, {campaign.id: "gm"}, False)
member_grants = {"characters": {"rpg-hub": ["hub:membership"]}, "codex": {"rpg-hub": ["hub:membership"]}, "media": {"rpg-hub": ["hub:membership"]}}
member_secrets = {name: issuer.register_service(admin.id, cookies["admin"], name, grants, {campaign.id: "gm"}, True)
                  for name, grants in member_grants.items()}


def membership_files():
    members.mkdir(mode=0o700, exist_ok=True)
    for name, sec in member_secrets.items():
        token = issuer.service_token(name, sec, "rpg-hub", ["hub:membership"])["access_token"]
        path = members / f"{name}.token"
        path.unlink(missing_ok=True)
        path.touch(mode=0o600)
        path.write_text(token)


membership_files()
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.05)
print(json.dumps({"origin": origin, "secret": secret, "campaign_id": campaign.id, "admin": admin.id, "alice": alice.id}), flush=True)
for line in sys.stdin:
    cmd = json.loads(line)
    if cmd["op"] == "user_token":
        out = {"token": issuer.user_token(cookies[cmd["user"]], cmd["aud"])["access_token"]}
    elif cmd["op"] == "table_setup":
        from rpg_hub.core.sessions import Sessions
        from rpg_hub.core.accounts import now
        store = Sessions(accounts, campaigns)
        game = store.plan(gm, campaign.id, {'en':'Authoritative table'}, now())
        game = store.update(gm, game.id, game.version, state='open')
        game = store.update(gm, game.id, game.version, state='running')
        table_secret = issuer.register_service(admin.id, cookies['admin'], 'table',
            {'rpg-hub':['hub:read','hub:membership','hub:append']}, {campaign.id:'gm'})
        linked_grants = grants | {'rpg-table':['table:read','table:state','table:write'], 'rpg-hub':['hub:membership']}
        linked_secret = issuer.register_service(admin.id, cookies['admin'], 'gm-agents', linked_grants, {campaign.id:'gm'})
        out = {'session_id':game.id.removeprefix('session/'), 'table_secret':table_secret, 'gm_secret':linked_secret}
    elif cmd["op"] == "exclude_alice":
        campaigns.remove(gm, campaign.id, alice.id)
        out = {"ok":True}
    elif cmd["op"] == "revoke_gm_client":
        issuer.revoke_service(admin.id, cookies['admin'], 'gm-agents')
        out = {'ok':True}
    elif cmd["op"] == "membership_files":
        membership_files()
        out = {"ok": True}
    else:
        out = {"error": "unknown op"}
    print(json.dumps(out), flush=True)
