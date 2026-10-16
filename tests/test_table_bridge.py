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
