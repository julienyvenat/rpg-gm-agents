"""Cancellation and full-command idempotence against the real REST orchestration (unit doubles downstream)."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

from tests.support.env import Env, intent, parse_sse


def test_cancellation_terminal_receipt_and_replay(tmp_path):
    env=Env(tmp_path,[intent('roleplay','says hello',None,'dialogue'),'Never published'],delay=.8)
    sid=env.create_session().json()['id']
    operation=str(uuid4())
    with ThreadPoolExecutor(max_workers=3) as executor:
        pending=executor.submit(env.turn,sid,op=operation)
        deadline=monotonic()+10
        while monotonic()<deadline:
            lookup=env.client.get(f'/api/v1/sessions/{sid}/turn-operations/{operation}',headers=env.h('mj'))
            if lookup.status_code==200 and lookup.json()['events']:
                break
            sleep(.02)
        assert lookup.status_code==200
        turn_id=lookup.json()['turn_id']
        cancel={'operation_id':str(uuid4())}
        cancel_path=f'/api/v1/sessions/{sid}/turns/{turn_id}/cancel'
        attempts=[executor.submit(env.client.post,cancel_path,headers=env.h('mj'),json=cancel) for _ in range(2)]
        first,concurrent=[attempt.result(timeout=10) for attempt in attempts]
        assert first.status_code==200,first.text
        assert concurrent.status_code==200 and concurrent.json()==first.json()
        assert first.json()['status']=='cancelled' and first.json()['rollback'] is False
        assert env.client.post(f'/api/v1/sessions/{sid}/turns/{turn_id}/cancel',headers=env.h('mj'),json=cancel).json()==first.json()
        stream=pending.result(timeout=10)
    frames=parse_sse(stream.text)
    assert frames[-1]['event']=='turn.cancelled'
    assert 'turn.completed' not in [frame['event'] for frame in frames]
    calls=len(env.provider.requests)
    replay=env.turn(sid,op=operation)
    assert replay.status_code==200 and parse_sse(replay.text)==frames
    assert len(env.provider.requests)==calls
    changed=env.turn(sid,op=operation,lang='en')
    assert changed.status_code==409
    env.provider.delay=0
    env.provider.push(intent('ignore','out of game',None,'none'))
    other=env.turn(sid,op=str(uuid4()),mode='human_gm')
    assert other.status_code==200


def test_committed_cancellation_intent_is_recovered_without_execution(tmp_path):
    import hashlib
    from sqlmodel import Session,select
    from rpg_gm_agents.db import Turn,TurnEvent
    from rpg_gm_agents.table_bridge import BridgeTurn
    env=Env(tmp_path)
    sid=env.create_session().json()['id']
    operation=str(uuid4())
    with Session(env.services.engine) as db:
        turn=Turn(session_id=sid,seq=1,operation_id=operation,actor_ref='characters:character/'+env.pc,
            input_hash=hashlib.sha256(b'cancelled request').hexdigest())
        db.add(turn);db.flush()
        db.add(BridgeTurn(turn_id=turn.id,subject_sub='user/mj',command_hash='hash',authority_hash='',cancel_requested=True))
        db.commit()
    assert env.services.turns.recover_interrupted()==1
    assert env.services.turns.recover_interrupted()==0
    with Session(env.services.engine) as db:
        assert db.exec(select(Turn)).one().status=='cancelled'
        assert [event.event for event in db.exec(select(TurnEvent)).all()]==['turn.cancelled']
    assert env.provider.requests==[]


def test_other_machine_never_reaches_legacy_or_architect_routes(tmp_path):
    env=Env(tmp_path)
    sid=env.create_session().json()['id']
    for identity in ('service/gm-agents','service/table'):
        auth={'Authorization':'Bearer '+env.issuer.mint(sub=identity,token_use='service',roles=['service'],
            scope=['gm-agents:run'],campaigns={'campaign/aria':'gm'})}
        assert env.client.get('/api/v1/sessions/'+sid,headers=auth).status_code in (403,404)
        assert env.client.post('/api/v1/generate/universe',headers=auth,json={}).status_code==403


def test_guard_failing_mid_stream_sends_a_final_error_frame(tmp_path):
    """YVE-167 : le joueur perd son autorité (sorti de la présence du hub) pendant le tour ; la table reçoit une trame
    finale `error` portant le code de la garde au lieu d'un flux coupé sans fin de tour."""
    from sqlmodel import Session,select
    from rpg_gm_agents.db import TurnEvent
    from rpg_gm_agents.errors import NotFound
    from rpg_gm_agents.table_bridge import Authority
    from rpg_gm_agents.table_dice import TableLink
    from tests.support.env import CAMPAIGN, action_script
    env=Env(tmp_path)
    env.provider.push(*action_script(env.pc))
    sid=env.create_session().json()['id']
    with Session(env.services.engine) as db:
        db.add(TableLink(session_id=sid,table_session_id=str(uuid4()),campaign_ref=CAMPAIGN));db.commit()
    subject='user/'+str(uuid4())
    ref='characters:character/'+env.pc
    context={'campaign_ref':CAMPAIGN,'universe_ref':'codex:universe/aria','edition_id':'dnd5e-srd-5.2.1'}

    async def authorize(principal,table_id,subject_sub=None,**kwargs):
        with Session(env.services.engine) as db:
            if db.exec(select(TurnEvent).where(TurnEvent.event=='intent')).first():
                raise NotFound('Not found')  # le joueur n'est plus présent à la table du hub
        return Authority(subject_sub,'player',context,{ref:subject},'stamp','Elarion')
    env.services.bridge.authorize=authorize
    auth={'Authorization':'Bearer '+env.issuer.mint(sub='service/table',token_use='service',roles=['service'],
        scope=['gm-agents:run'],campaigns={CAMPAIGN:'gm'})}
    response=env.client.post(f'/api/v1/sessions/{sid}/turns',headers=auth,json={'subject_sub':subject,
        'actor':{'character_ref':ref,'name':'Elarion'},'text':'Je tire','mode':'ai_gm','operation_id':str(uuid4())})
    env.drain()
    assert response.status_code==200
    frames=parse_sse(response.text)
    final=frames[-1]
    assert final['event']=='error' and 'turn.completed' not in [frame['event'] for frame in frames]
    assert final['data']['error']['code']=='not_found' and final['data']['event_visibility']=='all'
    assert final['id']==final['data']['seq'] and final['id']>max([0]+[frame['id'] for frame in frames[:-1]])
    assert 'narration' not in [frame['event'] for frame in frames]  # rien de ce que le joueur ne peut plus voir


def test_the_linked_table_receives_the_gm_events_of_a_player_turn(tmp_path):
    """Garde-fous GF-24 (recette YVE-188) : la table range chaque événement à sa visibilité ; elle reçoit donc aussi les
    événements du MJ (refus de la relecture) d'un tour de joueur, pour le journal de la console de l'hôte."""
    from sqlmodel import Session
    from rpg_gm_agents.table_bridge import Authority
    from rpg_gm_agents.table_dice import TableLink
    from tests.support.env import CAMPAIGN
    from tests.test_turn_review import CITE, KNOWN
    env=Env(tmp_path)

    async def facts(ctx,overview,into=None):
        return KNOWN
    env.services.turns.reviewer.known=facts
    env.provider.push(intent('roleplay','regarde',None,'dialogue'),'Maître Oren parle.\n'+CITE%'["npc/oren"]',
                      'Le vent souffle.\n'+CITE%'[]')
    sid=env.create_session().json()['id']
    with Session(env.services.engine) as db:
        db.add(TableLink(session_id=sid,table_session_id=str(uuid4()),campaign_ref=CAMPAIGN));db.commit()
    subject='user/'+str(uuid4())
    ref='characters:character/'+env.pc
    context={'campaign_ref':CAMPAIGN,'universe_ref':'codex:universe/aria','edition_id':'dnd5e-srd-5.2.1'}

    async def authorize(principal,table_id,subject_sub=None,**kwargs):
        return Authority(subject_sub,'player',context,{ref:subject},'stamp','Elarion')
    env.services.bridge.authorize=authorize
    auth={'Authorization':'Bearer '+env.issuer.mint(sub='service/table',token_use='service',roles=['service'],
        scope=['gm-agents:run'],campaigns={CAMPAIGN:'gm'})}
    operation=str(uuid4())
    response=env.client.post(f'/api/v1/sessions/{sid}/turns',headers=auth,json={'subject_sub':subject,
        'actor':{'character_ref':ref,'name':'Elarion'},'text':'Je regarde','mode':'ai_gm','operation_id':operation})
    env.drain()
    assert response.status_code==200,response.text
    warnings=[f for f in parse_sse(response.text) if f['event']=='resolution.warning']
    assert [(f['data']['code'],f['data']['event_visibility']) for f in warnings]==[('turn_review','gm')]
    lookup=env.client.get(f'/api/v1/sessions/{sid}/turn-operations/{operation}',headers=auth,
        params={'subject_sub':subject}).json()
    assert ('resolution.warning','gm') in [(e['event'],e['visibility']) for e in lookup['events']]
    # Un joueur qui appelle gm-agents avec son propre jeton, sur la même session liée, garde la vue joueur.
    env.provider.push(intent('roleplay','regarde',None,'dialogue'),'Maître Oren parle.\n'+CITE%'["npc/oren"]',
                      'Le vent tombe.\n'+CITE%'[]')
    player=env.h('ana',scope=('gm-agents:run',))
    operation=str(uuid4())
    own=env.client.post(f'/api/v1/sessions/{sid}/turns',headers=player,json={'subject_sub':subject,
        'actor':{'character_ref':ref,'name':'Elarion'},'text':'Je regarde encore','mode':'ai_gm','operation_id':operation})
    env.drain()
    assert own.status_code==200,own.text
    assert [f for f in parse_sse(own.text) if f['data'].get('event_visibility')=='gm']==[]
    mine=env.client.get(f'/api/v1/sessions/{sid}/turn-operations/{operation}',headers=player,
        params={'subject_sub':subject}).json()
    assert [e for e in mine['events'] if e['visibility']=='gm']==[]
