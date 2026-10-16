"""Roster transaction invariants; downstream doubles are restricted to these unit tests."""
import asyncio
import time
from uuid import uuid4

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.auth import Principal
from rpg_gm_agents.db import GameSession, Turn
from rpg_gm_agents.errors import Conflict, Unauthorized
from rpg_gm_agents.table_bridge import Authority, RosterState, TableBridge
from rpg_gm_agents.table_dice import TableLink
from rpg_gm_agents.turns import TurnRequest
from tests.support.env import Env


def setup(tmp_path):
    env=Env(tmp_path)
    sid=env.create_session(character_refs=['characters:character/'+env.pc]).json()['id']
    with Session(env.services.engine) as db:
        db.add(TableLink(session_id=sid,table_session_id=str(uuid4()),campaign_ref='campaign/demo'))
        db.commit()
    # Existing links receive an additive revision without touching their session.
    bridge=TableBridge(env.services)
    principal=Principal({'sub':'user/'+str(uuid4()),'token_use':'user','scope':['gm-agents:run'],'exp':int(time.time())+60})
    ref='characters:character/'+env.pc2

    async def authorize(*args,**kwargs):
        return Authority(principal.sub,'gm',{'campaign_ref':'campaign/demo','universe_ref':'codex:universe/aria',
            'edition_id':'dnd5e-srd-5.2.1'}, {ref:principal.sub},'stamp','Borin')

    bridge.authorize=authorize
    with Session(env.services.engine) as db:
        game=db.get(GameSession,sid)
    return env,bridge,principal,game,authorize


def test_revision_receipt_and_stale_start_are_atomic(tmp_path):
    env,bridge,p,game,_=setup(tmp_path)
    operation=uuid4()
    result=env.client.portal.call(bridge.sync_roster,game,p,None,operation,1)
    assert result['roster_revision']==2 and result['character_refs']==['characters:character/'+env.pc2]
    assert env.client.portal.call(bridge.sync_roster,game,p,None,operation,1)==result
    assert TableBridge(env.services).roster_revision(game.id)==2
    for op,revision in [(operation,2),(uuid4(),1)]:
        with pytest.raises(Conflict):
            env.client.portal.call(bridge.sync_roster,game,p,None,op,revision)
    request=TurnRequest(game.id,'characters:character/'+env.pc,'Elarion','Hello','en','ai_gm',str(uuid4()),str(uuid4()),
        roster_revision=1)
    with pytest.raises(Conflict):
        env.services.turns._create_turn(request)
    with Session(env.services.engine) as db:
        assert db.exec(select(Turn)).all()==[]
        current=db.get(GameSession,game.id)
        assert current.character_names=={env.pc2:'Borin'}
        assert current.seed==game.seed and current.spent_tokens==game.spent_tokens


def test_sync_holds_turn_lock_during_source_reads(tmp_path):
    env,bridge,p,game,authorize=setup(tmp_path)

    async def scenario():
        reading,release=asyncio.Event(),asyncio.Event()
        async def blocked(*args,**kwargs):
            if kwargs.get('actor_ref'):
                reading.set()
                await release.wait()
            return await authorize(*args,**kwargs)
        bridge.authorize=blocked
        task=asyncio.create_task(bridge.sync_roster(game,p,None,uuid4(),1))
        await reading.wait()
        request=TurnRequest(game.id,'characters:character/'+env.pc,'Elarion','Hello','en','ai_gm',str(uuid4()),str(uuid4()))
        with pytest.raises(Conflict):
            await env.services.turns.start(request,'gm')
        with pytest.raises(Conflict):
            await bridge.sync_roster(game,p,None,uuid4(),1)
        release.set()
        assert (await task)['roster_revision']==2
        assert not env.services.turns._locks.get(game.id)
    env.client.portal.call(scenario)
    assert not env.provider.requests


def test_persistent_running_turn_blocks_even_without_memory_lock(tmp_path):
    env,bridge,p,game,_=setup(tmp_path)
    with Session(env.services.engine) as db:
        db.add(Turn(session_id=game.id,seq=1,operation_id=str(uuid4()),actor_ref='characters:character/'+env.pc,input_hash='h'))
        db.commit()
    with pytest.raises(Conflict):
        env.client.portal.call(bridge.sync_roster,game,p,None,uuid4(),1)
    assert bridge.roster_revision(game.id)==1


@pytest.mark.parametrize('failure',['changed','expired'])
def test_authority_failure_after_sources_preserves_entire_roster(tmp_path,failure):
    env,bridge,p,game,authorize=setup(tmp_path)
    reads=[]
    async def changed(*args,**kwargs):
        reads.append(kwargs)
        if len(reads)==3:
            if failure=='changed': raise Conflict('Authoritative roster changed')
            p.claims['exp']=1
        return await authorize(*args,**kwargs)
    bridge.authorize=changed
    with pytest.raises(Conflict if failure=='changed' else Unauthorized):
        env.client.portal.call(bridge.sync_roster,game,p,None,uuid4(),1)
    assert len(reads)==3
    assert bridge.roster_revision(game.id)==1
    with Session(env.services.engine) as db:
        assert db.get(GameSession,game.id).character_ids==[env.pc]
    assert not env.services.turns._locks.get(game.id)
