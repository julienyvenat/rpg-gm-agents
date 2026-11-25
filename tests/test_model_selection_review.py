"""Independent adversarial probes for campaign choices and immutable model receipts."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4
import pytest
from sqlmodel import Session, select
from rpg_gm_agents.config import Price, ROLES, Settings
from rpg_gm_agents.db import CampaignModelChoice, Turn, TurnModelSnapshot, make_engine
from rpg_gm_agents.errors import Conflict
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.model_selection import set_choice
from tests.support.env import CAMPAIGN, Env, intent, parse_sse
DEFAULT='review/default:free'
ALPHA='review/alpha:free'
BETA='review/beta:free'

@pytest.fixture
def environment(tmp_path):
    env=Env(tmp_path)
    settings=replace(env.settings,provider='openrouter',free_only=True,models=dict.fromkeys(ROLES,DEFAULT),
        prices={key:Price(0,0) for key in (DEFAULT,ALPHA,BETA)},model_choices=((ALPHA,'Alpha'),(BETA,'Beta')))
    env.settings=env.services.settings=env.services.turns.settings=env.services.llm.settings=settings
    try:yield env
    finally:env.client.__exit__(None,None,None)


def test_mid_turn_change_does_not_rewrite_inflight_models_or_replay(environment):
    env=environment;session=env.create_session().json()['id'];engine=env.services.engine;settings=env.settings
    set_choice(engine,settings,CAMPAIGN,ALPHA,0)
    def change(request):
        assert request.model==ALPHA
        set_choice(engine,settings,CAMPAIGN,BETA,1)
        return intent('roleplay','saluer',None,'dialogue')
    env.provider.push(change,'Premier récit.');operation=str(uuid4())
    first=parse_sse(env.turn(session,op=operation).text)
    assert first[-1]['event']=='turn.completed'
    assert {request.model for request in env.provider.requests}=={ALPHA}
    assert first[0]['data']['models']==dict.fromkeys(ROLES,ALPHA)
    assert first[0]['data']['model_choice_version']==1
    with Session(engine) as db:
        receipt=db.exec(select(TurnModelSnapshot)).one()
        assert receipt.models==dict.fromkeys(ROLES,ALPHA) and receipt.choice_version==1
    env.provider.push(intent('roleplay','attendre',None,'dialogue'),'Deuxième récit.')
    second=parse_sse(env.turn(session).text)
    assert second[-1]['event']=='turn.completed'
    assert [r.model for r in env.provider.requests][-2:]==[BETA,BETA]
    assert second[0]['data']['model_choice_version']==2
    withdrawn=replace(settings,model_choices=((BETA,'Beta'),))
    env.services.settings=env.services.turns.settings=env.services.llm.settings=withdrawn
    before=len(env.provider.requests)
    assert parse_sse(env.turn(session,op=operation).text)==first
    assert len(env.provider.requests)==before


def test_withdrawn_selection_rolls_back_new_turn_and_never_calls_provider(environment):
    env=environment;session=env.create_session().json()['id']
    set_choice(env.services.engine,env.settings,CAMPAIGN,ALPHA,0)
    env.services.turns.settings=replace(env.settings,model_choices=((BETA,'Beta'),))
    response=env.turn(session)
    assert response.status_code==422,response.text
    assert not env.provider.requests
    with Session(env.services.engine) as db:
        assert db.exec(select(Turn)).all()==[] and db.exec(select(TurnModelSnapshot)).all()==[]
    set_choice(env.services.engine,env.settings,CAMPAIGN,None,1)
    env.provider.push(intent('roleplay','attendre',None,'dialogue'),'Retour au serveur.')
    assert parse_sse(env.turn(session).text)[-1]['event']=='turn.completed'
    assert {r.model for r in env.provider.requests}=={DEFAULT}


def test_concurrent_first_writers_have_exactly_one_winner(tmp_path):
    engine=make_engine('sqlite:///'+str(tmp_path/'race.sqlite'))
    settings=Settings(provider='openrouter',free_only=True,prices={ALPHA:Price(0,0),BETA:Price(0,0)},
        models=dict.fromkeys(ROLES,DEFAULT),model_choices=((ALPHA,'Alpha'),(BETA,'Beta')))
    gate=Barrier(2)
    def save(model):
        gate.wait(timeout=5)
        try:return set_choice(engine,settings,'campaign/race',model,0)
        except Conflict:return None
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(save,(ALPHA,BETA)))
    winners=[r for r in results if r is not None]
    assert len(winners)==1
    with Session(engine) as db:
        row=db.get(CampaignModelChoice,'campaign/race')
        assert row.version==1 and row.model_id==winners[0]['model_id']
    engine.dispose()


def test_cross_campaign_budgets_do_not_change_shared_client_models():
    settings=Settings(provider='openrouter',free_only=True,models=dict.fromkeys(ROLES,DEFAULT),
        prices={k:Price(0,0) for k in (DEFAULT,ALPHA,BETA)},model_choices=((ALPHA,'Alpha'),(BETA,'Beta')))
    provider=FakeProvider(['first','second'],delay=.01);client=LLMClient(provider,settings)
    async def run():
        first=SessionBudget(settings.limits).open_turn();second=SessionBudget(settings.limits).open_turn()
        first.models=dict.fromkeys(ROLES,ALPHA);second.models=dict.fromkeys(ROLES,BETA)
        await asyncio.gather(client.complete('narrator',[Message('user','A')],first),client.complete('narrator',[Message('user','B')],second))
    asyncio.run(run())
    assert {(r.messages[0].content,r.model) for r in provider.requests}=={('A',ALPHA),('B',BETA)}
    assert settings.models==dict.fromkeys(ROLES,DEFAULT)


def test_current_membership_revocation_blocks_both_model_endpoints(environment):
    env=environment;ident=str(uuid4());campaign='campaign/'+ident;url='/api/v1/campaigns/'+ident+'/model'
    headers=env.h('mj',scope=('gm-agents:read','gm-agents:write'),campaigns={campaign:'gm'})
    env.membership.table['user/mj',campaign]='gm'
    assert env.client.get(url,headers=headers).status_code==200
    env.membership.table['user/mj',campaign]='player'
    assert env.client.get(url,headers=headers).status_code==403
    assert env.client.put(url,headers=headers,json={'model_id':ALPHA,'expected_version':0}).status_code==403
    with Session(env.services.engine) as db:assert db.get(CampaignModelChoice,campaign) is None
