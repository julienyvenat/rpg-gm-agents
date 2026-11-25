from types import SimpleNamespace
from time import time
from uuid import uuid4
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rpg_gm_agents.api.errors import install
from rpg_gm_agents.auth import Principal,StaticMembership
from rpg_gm_agents.config import Settings
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.character_proposals import register_character_proposals


def result():
    return {'name':'Alix','description':'An elven archer protecting travellers.','class_ref':'class/ranger',
        'species_ref':'species/elf','background_ref':'background/guide',
        'ability_priorities':['dexterity','wisdom','constitution','strength','intelligence','charisma'],
        'explanation':'A ranger suits the idea.','limitations':''}

def body():
    return {'operation_id':str(uuid4()),'owner_sub':'user/alice','description':'An elven archer protecting travellers.',
        'lang':'en','catalogue_sha256':'a'*64,'classes':[{'ref':'class/ranger','label':'Ranger'}],
        'species':[{'ref':'species/elf','label':'Elf'}],'backgrounds':[{'ref':'background/guide','label':'Guide'}]}

@pytest.fixture
def proposal_api():
    provider=FakeProvider([result(),result()])
    settings=Settings(models={'architect':'fake'})
    members=StaticMembership({('service/characters',''):'active',('user/alice',''):'active'})
    claims={'sub':'service/characters','token_use':'service','scope':['gm-agents:run'],'campaigns':{},'exp':time()+300}
    class Auth:
        async def principal(self,request):return Principal(dict(claims))
    svc=SimpleNamespace(settings=settings,llm=LLMClient(provider,settings),membership=members,auth=Auth())
    app=FastAPI();register_character_proposals(app,svc);install(app)
    with TestClient(app) as client:yield client,svc,provider,claims


def test_proposal_is_bounded_cached_and_has_no_tools(proposal_api):
    client,svc,provider,_=proposal_api
    request=body();first=client.post('/api/v1/character-proposals',json=request)
    assert first.status_code==200,first.text
    assert first.json()==result()
    assert client.post('/api/v1/character-proposals',json=request).json()==result()
    assert len(provider.requests)==1 and provider.requests[0].tools==[]
    assert provider.requests[0].max_tokens<=4096
    assert client.post('/api/v1/character-proposals',json=request|{'description':'A different character idea.'}).status_code==409
    assert client.post('/api/v1/character-proposals',json=request|{'operation_id':str(uuid4())}).status_code==429
    svc.membership.table[('user/alice','')]=None
    assert client.post('/api/v1/character-proposals',json=request).status_code==403

@pytest.mark.parametrize('over',[{'sub':'service/table'},{'token_use':'user','sub':'user/alice'},{'scope':['gm-agents:read']},{'exp':1}])
def test_reject_wrong_identity_before_llm(proposal_api,over):
    client,_,provider,claims=proposal_api;claims.update(over)
    assert client.post('/api/v1/character-proposals',json=body()).status_code==403
    assert not provider.requests


def test_revoke_after_provider_prevents_result(proposal_api):
    client,svc,provider,_=proposal_api
    def revoked(request):
        svc.membership.table[('service/characters','')]=None
        return result()
    provider.script=[revoked]
    response=client.post('/api/v1/character-proposals',json=body())
    assert response.status_code==403 and 'Alix' not in response.text

@pytest.mark.parametrize('override',[{'class_ref':'class/invented'}, {'ability_priorities':['strength']*6}])
def test_bad_model_output_never_approved(proposal_api,override):
    client,_,provider,_=proposal_api;provider.script=[result()|override,result()|override]
    response=client.post('/api/v1/character-proposals',json=body())
    assert response.status_code==503 and 'Alix' not in response.text


def test_catalogue_and_body_limits(proposal_api):
    client,_,provider,_=proposal_api
    for patch in [{'classes':[]},{'classes':[{'ref':'species/elf','label':'Elf'}]}, {'owner_sub':'service/characters'}, {'description':'a'*4001}]:
        assert client.post('/api/v1/character-proposals',json=body()|patch).status_code==422
    oversized=client.post('/api/v1/character-proposals',content=b' '*50000,headers={'Content-Type':'application/json'})
    assert oversized.status_code==413
    assert oversized.json()['request_id']==oversized.headers['x-request-id']
    assert oversized.headers['cache-control']=='no-store'
    assert not provider.requests
