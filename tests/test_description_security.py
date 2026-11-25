import sys,json,time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from sqlmodel import Session
from rpg_gm_agents.api.errors import install
from rpg_gm_agents.auth import Authenticator,HubMembership,make_jwks_cache
from rpg_gm_agents.config import Settings
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.character_proposals import register_character_proposals

URL='/api/v1/character-proposals'
def result():
 return {'name':'Private Example','description':'Private biography must never leak.','class_ref':'class/ranger','species_ref':'species/elf','background_ref':'background/guide','ability_priorities':['dexterity','wisdom','constitution','strength','intelligence','charisma'],'explanation':'Archer concept.','limitations':''}
def body(owner):
 return {'catalogue_sha256':'a'*64,'operation_id':str(uuid4()),'owner_sub':owner,'description':'An elven archer protecting travellers.','lang':'en','classes':[{'ref':'class/ranger','label':'Ranger'}],'species':[{'ref':'species/elf','label':'Elf'}],'backgrounds':[{'ref':'background/guide','label':'Guide'}]}
@pytest.fixture
def signed(tmp_path,monkeypatch):
 hub_source=Path(__file__).resolve().parents[2]/'rpg-hub'
 if not (hub_source/'rpg_hub').is_dir():pytest.skip('Sibling rpg-hub source required')
 for package in ('argon2','alembic','psycopg'):pytest.importorskip(package)
 monkeypatch.syspath_prepend(str(hub_source))
 from rpg_hub.api.app import create_app
 from rpg_hub.config import Settings as HubSettings
 from rpg_hub.core.accounts import User
 from rpg_hub.identity.issuer import ServiceClient
 monkeypatch.setenv('GM_AGENTS_ALLOWED_HOSTS','testserver,testserver:*')
 origin='https://hub.test'
 hub=create_app(HubSettings(tmp_path/'hub','sqlite:///'+str(tmp_path/'hub.sqlite'),origin=origin))
 owner=hub.state.accounts.bootstrap('admin','A-private-long-password');hub.state.issuer.rotate()
 issuer=hub.state.issuer
 chars=issuer.provision_service('characters',{'rpg-gm-agents':['gm-agents:run']},{})
 gm=issuer.provision_service('gm-agents',{'rpg-hub':['hub:membership']},{},global_membership=True)
 class Tokens:
  async def token(self,audience,scopes):return issuer.service_token('gm-agents',gm,audience,scopes)['access_token']
 jwks=tmp_path/'public.json';jwks.write_text(json.dumps(issuer.jwks()))
 auth=Authenticator(make_jwks_cache(file=str(jwks),development=True),issuer=origin)
 membership=HubMembership(origin,Tokens(),transport=httpx.ASGITransport(app=hub))
 provider=FakeProvider([result(),result(),result()]);settings=Settings(models={'architect':'fake'})
 svc=SimpleNamespace(auth=auth,membership=membership,llm=LLMClient(provider,settings),settings=settings)
 app=FastAPI();register_character_proposals(app,svc);install(app)
 token=issuer.service_token('characters',chars,'rpg-gm-agents',['gm-agents:run'])['access_token']
 with TestClient(app) as client:
  yield SimpleNamespace(client=client,svc=svc,provider=provider,hub=hub,issuer=issuer,owner=owner.id,token=token,user_model=User,service_model=ServiceClient)
 hub.state.accounts.close()
def send(world,request=None,token=None):
 return world.client.post(URL,json=body(world.owner) if request is None else request,headers={'Authorization':'Bearer '+(world.token if token is None else token)})

def test_actual_hub_issued_service_token_success_and_cache(signed):
 request=body(signed.owner)
 response=send(signed,request)
 assert response.status_code==200 and response.json()==result()
 assert send(signed,request).status_code==200 and len(signed.provider.requests)==1
 assert not signed.provider.requests[0].tools

@pytest.mark.parametrize('case,expected',[('wrong_audience',401),('user',403),('wrong_service',403),('missing_scope',403),('invalid_signature',401)])
def test_authentication_boundaries_use_real_verifier(signed,case,expected):
 with Session(signed.hub.state.accounts.engine) as db:
  token=signed.issuer.sign(db,subject=signed.owner if case=='user' else 'service/table' if case=='wrong_service' else 'service/characters',use='user' if case=='user' else 'service',audience='rpg-characters' if case=='wrong_audience' else 'rpg-gm-agents',scopes=['characters:read'] if case=='wrong_audience' else ['gm-agents:read'] if case=='missing_scope' else ['gm-agents:run'],roles=['user'] if case=='user' else ['service'],campaigns={})['access_token']
 if case=='invalid_signature':token=token[:-20]+'A'*20
 response=send(signed,token=token)
 assert response.status_code==expected
 assert not signed.provider.requests

@pytest.mark.parametrize('target',['owner','service'])
def test_real_hub_revocation_denies_cache_hit(signed,target):
 request=body(signed.owner)
 assert send(signed,request).status_code==200
 with Session(signed.hub.state.accounts.engine) as db:
  row=db.get(signed.user_model,signed.owner) if target=='owner' else db.get(signed.service_model,'characters')
  row.active=False;db.add(row);db.commit()
 response=send(signed,request)
 assert response.status_code==403 and 'Private Example' not in response.text
 assert len(signed.provider.requests)==1

@pytest.mark.parametrize('target',['owner','service'])
def test_real_hub_revocation_after_provider_discards_result(signed,target):
 def revoke(request):
  with Session(signed.hub.state.accounts.engine) as db:
   row=db.get(signed.user_model,signed.owner) if target=='owner' else db.get(signed.service_model,'characters')
   row.active=False;db.add(row);db.commit()
  return result()
 signed.provider.script=[revoke]
 response=send(signed)
 assert response.status_code==403 and 'Private Example' not in response.text

@pytest.mark.parametrize('stage',[6,12])
def test_expiry_during_last_hub_await_blocks_call_or_result(signed,monkeypatch,stage):
 import jwt
 import rpg_gm_agents.character_proposals as module
 exp=jwt.decode(signed.token,options={'verify_signature':False})['exp']
 clock={'now':exp-1,'checks':0};real=signed.svc.membership.active
 async def active(subject):
  result=await real(subject)
  clock['checks']+=1
  if clock['checks']==stage:clock['now']=exp+1
  return result
 signed.svc.membership.active=active
 monkeypatch.setattr(module,'time',SimpleNamespace(time=lambda:clock['now'],monotonic=time.monotonic))
 response=send(signed)
 assert response.status_code==403 and 'Private Example' not in response.text
 assert len(signed.provider.requests)==(0 if stage==6 else 1)

def test_revocation_while_waiting_for_shared_free_pacing_blocks_call(signed):
 import asyncio
 from dataclasses import replace
 from rpg_gm_agents.config import Price,ROLES
 settings=replace(signed.svc.settings,provider='openrouter',free_only=True,models={role:'example/model:free' for role in ROLES},prices={'example/model:free':Price(0,0)})
 signed.svc.settings=signed.svc.llm.settings=settings
 signed.svc.llm._free_next=time.monotonic()+0.2
 original=signed.svc.membership.active;counter={'n':0}
 def revoke():
  with Session(signed.hub.state.accounts.engine) as db:
   row=db.get(signed.user_model,signed.owner);row.active=False;db.add(row);db.commit()
 async def active(subject):
  value=await original(subject);counter['n']+=1
  if counter['n']==3:asyncio.get_running_loop().call_later(0.01,revoke)
  return value
 signed.svc.membership.active=active
 response=send(signed)
 assert response.status_code==403 and not signed.provider.requests


def test_concurrent_duplicate_owner_is_rejected_before_second_call(signed):
 from concurrent.futures import ThreadPoolExecutor
 signed.provider.delay=0.5
 request=body(signed.owner)
 with ThreadPoolExecutor(max_workers=1) as pool:
  first=pool.submit(send,signed,request)
  deadline=time.monotonic()+5
  while not signed.provider.requests and time.monotonic()<deadline:time.sleep(0.01)
  assert signed.provider.requests
  second=send(signed,request)
  assert second.status_code==429
  assert first.result(timeout=5).status_code==200
 assert len(signed.provider.requests)==1


def test_real_app_oversized_proposal_preserves_request_context():
 from rpg_gm_agents.api.app import create_app as create_gm_app
 from rpg_gm_agents.services import build_services
 from rpg_gm_agents.db import make_engine
 services=build_services(env={},settings=Settings(),engine=make_engine('sqlite://'))
 request_id=str(uuid4())
 try:
  with TestClient(create_gm_app(services)) as client:
   response=client.post(URL,content=b' '*49153,headers={'Content-Type':'application/json','X-Request-ID':request_id})
   assert response.status_code==413
   assert response.json()['request_id']==request_id
   assert response.headers['X-Request-ID']==request_id
   assert response.headers['Cache-Control']=='no-store'
   assert not services.llm.provider.requests
 finally:services.engine.dispose()
