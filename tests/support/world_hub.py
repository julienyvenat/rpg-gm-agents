"""Lancé avec le Python du hub (+ dépendances manquantes en PYTHONPATH) : VRAI hub pour l'intégration complète.

Arguments : dossier de données, dossier des jetons d'appartenance. Écrit une ligne JSON sur stdout puis lit des commandes
JSON (une par ligne) sur stdin et répond par une ligne JSON :
  {"op": "user_token", "user": "admin"|"alice", "aud": "rpg-codex"}  -> {"token": ...}
  {"op": "membership_files"}  -> écrit `<dir>/<service>.token` (mode 600, jeton rpg-hub/hub:membership de 5 min)
"""
import json
import os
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
settings=Settings(data, "sqlite:///" + str(data / "hub.sqlite"), origin=origin, development=True)
class LiveDependencies:
    def character(self,*args):
        from rpg_hub.core.dependencies import Dependencies
        return Dependencies(issuer,settings).character(*args)
    def universe(self,*args):
        from rpg_hub.core.dependencies import Dependencies
        return Dependencies(issuer,settings).universe(*args)
app=create_app(settings,dependencies=LiveDependencies())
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
          "rpg-media": ["media:read", "media:generate"], "rpg-hub": ["hub:membership"]}
secret = issuer.register_service(admin.id, cookies["admin"], "gm-agents", grants, {campaign.id: "gm"}, False)
member_grants = {"characters": {"rpg-hub": ["hub:membership","hub:read"],"rpg-codex":["codex:read"]}, "codex": {"rpg-hub": ["hub:membership"]}, "media": {"rpg-hub": ["hub:membership"]}}
member_secrets = {name: issuer.register_service(admin.id, cookies["admin"], name, grants, {campaign.id: "gm"}, True)
                  for name, grants in member_grants.items()}


def membership_files():
    members.mkdir(mode=0o700, exist_ok=True)
    for name, sec in member_secrets.items():
        token = issuer.service_token(name, sec, "rpg-hub", member_grants[name]["rpg-hub"])["access_token"]
        path = members / f"{name}.token"
        path.unlink(missing_ok=True)
        path.touch(mode=0o600)
        path.write_text(token)
    path=members/'characters-codex.token'
    path.unlink(missing_ok=True);path.touch(mode=0o600)
    path.write_text(issuer.service_token('characters',member_secrets['characters'],'rpg-codex',['codex:read'])['access_token'])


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
            {'rpg-hub':['hub:read','hub:membership','hub:append'],'rpg-gm-agents':['gm-agents:read','gm-agents:run'],
             'rpg-characters':['characters:read','characters:state']}, {campaign.id:'gm'})
        linked_grants = grants | {'rpg-table':['table:read','table:state','table:write'], 'rpg-hub':['hub:read','hub:membership'],'rpg-gm-agents':['gm-agents:run']}
        linked_secret = issuer.register_service(admin.id, cookies['admin'], 'gm-agents', linked_grants, {campaign.id:'gm'})
        out = {'session_id':game.id.removeprefix('session/'), 'table_secret':table_secret, 'gm_secret':linked_secret}
    elif cmd['op']=='configure_services':
        for name in ('rules','codex','characters'):
            os.environ['HUB_'+name.upper()+'_ORIGIN']=cmd['origins'][name]
        out={'ok':True}
    elif cmd['op']=='assign_character':
        from rpg_hub.core.sessions import Sessions
        import httpx
        assigned=httpx.put(origin+'/api/v1/campaigns/'+campaign.id.removeprefix('campaign/')+'/character',
            headers={'Authorization':'Bearer '+issuer.user_token(cookies['alice'],'rpg-hub')['access_token']},
            json={'character_ref':cmd['character_ref']},timeout=10,trust_env=False)
        assert assigned.status_code==200,assigned.text
        Sessions(accounts,campaigns).presence(player,'session/'+cmd['session_id'],cmd['character_ref'])
        out={'ok':True}
    elif cmd['op']=='leave_roster':
        from sqlmodel import Session
        from rpg_hub.core.sessions import SessionParticipant
        with Session(accounts.engine) as db:
            participant=db.get(SessionParticipant,('session/'+cmd['session_id'],alice.id))
            participant.active=False;db.add(participant);db.commit()
        out={'ok':True}
    elif cmd['op']=='mode':
        campaign=campaigns.update(gm,campaign.id,campaign.names,cmd['mode'],campaign.version)
        out={'ok':True}
    elif cmd['op']=='other_campaign':
        from rpg_hub.core.sessions import Sessions
        from rpg_hub.core.accounts import now
        other=campaigns.create(gm,{'en':'Other campaign'},'codex:universe/other','dnd5e-srd-5.2.1','ai')
        store=Sessions(accounts,campaigns)
        other_game=store.plan(gm,other.id,{'en':'Other session'},now())
        other_game=store.update(gm,other_game.id,other_game.version,state='open')
        other_game=store.update(gm,other_game.id,other_game.version,state='running')
        out={'campaign_ref':other.id,'table_session_id':other_game.id.removeprefix('session/')}
    elif cmd['op']=='service_token':
        service=cmd.get('service','table')
        sec=table_secret if service=='table' else linked_secret
        import rpg_hub.identity.issuer as issuer_module
        actual_time=issuer_module.time
        if cmd.get('expired'): issuer_module.time=lambda:actual_time()-301
        try:
            out={'token':issuer.service_token(service,sec,cmd.get('aud','rpg-gm-agents'),cmd.get('scopes',['gm-agents:run']))['access_token']}
        finally:
            issuer_module.time=actual_time
    elif cmd['op']=='revoke_table':
        issuer.revoke_service(admin.id,cookies['admin'],'table')
        out={'ok':True}
    elif cmd['op']=='set_limits':  # garde-fous : « Mes limites » d'Alice pour la campagne (lignes et voiles privés)
        app.state.limits.save(player, cmd['items'], campaign.id)
        out={'ok':True}
    elif cmd["op"] == "exclude_alice":
        campaigns.remove(gm, campaign.id, alice.id)
        out = {"ok":True}
    elif cmd["op"] == "revoke_gm_client":
        issuer.revoke_service(admin.id, cookies['admin'], 'gm-agents')
        out = {'ok':True}
    # ---- Créer un univers par chat (lots 1 et 2) : connexions Claude et co-créateurs ----
    elif cmd["op"] == "member":  # membre supplémentaire (ex. sans aucune invitation)
        if cmd["user"] not in cookies:
            accounts.register(cmd["user"], PASSWORD, accounts.invite(admin.id))
            cookies[cmd["user"]] = accounts.login(cmd["user"], PASSWORD, "harness")[1]
        out = {"sub": accounts.authenticate(cookies[cmd["user"]])[0].id}
    elif cmd["op"] == "claude_token":  # option « Claude comme MJ » activée et jeton personnel (Claude Code)
        member = accounts.authenticate(cookies[cmd["user"]])[0]
        app.state.claude.set_preference(member, True)
        out = {"token": app.state.claude.personal_token(member, "Claude Code", 7)["token"]}
    elif cmd["op"] == "revoke_claude":
        app.state.claude.revoke_all(accounts.authenticate(cookies[cmd["user"]])[0])
        out = {"ok": True}
    elif cmd["op"] in ("co_creator_invite", "co_creator_remove"):
        from rpg_hub.core.platform import Platform
        universes = app.state.universes
        universes.platform = Platform(issuer, settings)  # origines fixées par configure_services
        owner = accounts.authenticate(cookies[cmd["owner"]])[0]
        guest = accounts.authenticate(cookies[cmd["guest"]])[0]
        if cmd["op"] == "co_creator_invite":
            invitation = universes.invite(owner, cmd["universe"], "harness")
            out = universes.accept(guest, invitation["token"], "harness")
        else:
            universes.remove(owner, cmd["universe"], guest.id, "harness")
            out = {"ok": True}
    elif cmd["op"] == "membership_files":
        membership_files()
        out = {"ok": True}
    else:
        out = {"error": "unknown op"}
    print(json.dumps(out), flush=True)
