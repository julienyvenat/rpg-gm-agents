"""Real hub/table/characters/rules/codex/media; only the LLM provider is scripted."""
import json
import os
import math
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import httpx

from tests.test_table_dice import linked_stack, api_setup, resolve_with_remote_ids
from tests.support.env import parse_sse
from tests.test_real_services import effect


def test_actual_machine_bridge_reconciliation_private_consults_and_cancel(linked_stack,tmp_path,monkeypatch):
    stack=linked_stack
    svc,client,human,creation,actor=api_setup(stack,tmp_path,monkeypatch)
    token=stack.hub_cmd(op='service_token')['token']
    machine={'Authorization':'Bearer '+token}
    gm,player=stack.hub['admin'],stack.hub['alice']
    creation=creation|{'subject_sub':gm,'operation_id':str(uuid4())}
    query={'subject_sub':gm}
    ref='characters:character/'+actor
    with client:
        for args,status in [({'scopes':['gm-agents:read']},403),({'service':'gm-agents'},403),({'expired':True},401)]:
            invalid={'Authorization':'Bearer '+stack.hub_cmd(op='service_token',**args)['token']}
            assert client.post('/api/v1/sessions',headers=invalid,json=creation).status_code==status
        wrong_audience={'Authorization':'Bearer '+stack.user_token('admin','table')}
        assert client.post('/api/v1/sessions',headers=wrong_audience,json=creation).status_code==401
        assert client.post('/api/v1/generate/universe',headers=machine,json={}).status_code==403
        assert client.post('/api/v1/sessions',headers=machine,json=creation|{'subject_sub':player}).status_code==403
        wrong_roster=creation|{'character_refs':['characters:character/'+str(uuid4())]}
        assert client.post('/api/v1/sessions',headers=machine,json=wrong_roster).status_code==422
        result=client.post('/api/v1/sessions',headers=machine,json=creation)
        assert result.status_code==201,result.text
        sid=result.json()['id']
        root='/api/v1/sessions/'+sid
        assert client.post('/api/v1/sessions',headers=machine,json=creation).json()['id']==sid
        assert client.post('/api/v1/sessions',headers=machine,json=creation|{'lang':'fr'}).status_code==409
        linked=client.get('/api/v1/table-sessions/'+stack.table_id,headers=machine,params=query)
        assert linked.status_code==200 and linked.json()['id']==sid
        assert client.get('/api/v1/table-sessions/'+str(uuid4()),headers=machine,params=query).status_code==404
        elsewhere=stack.hub_cmd(op='other_campaign')
        assert client.post('/api/v1/sessions',headers=machine,json=creation|elsewhere|{'operation_id':str(uuid4()),'universe_ref':'codex:universe/other'}).status_code==404
        assert client.get('/api/v1/table-sessions/'+elsewhere['table_session_id'],headers=machine,params=query).status_code==404
        player_session=client.get(root,headers=machine,params={'subject_sub':player})
        assert player_session.status_code==200 and player_session.json()['spent_tokens'] is None
        assert client.get(root,headers=human,params={'subject_sub':gm}).status_code==403
        assert client.post('/api/v1/sessions',headers=machine,json=creation|{'campaign_ref':'campaign/'+str(uuid4())}).status_code==409

        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
        turn={'actor':{'character_ref':ref,'name':'FORGED_BROWSER_NAME'},'text':'Burning hands on the goblin',
              'mode':'ai_gm','operation_id':str(uuid4()),'subject_sub':player}
        output=client.post(root+'/turns',headers=machine,json=turn)
        assert output.status_code==200,output.text
        frames=parse_sse(output.text)
        assert frames[-1]['event']=='turn.completed',output.text
        turn_id=frames[0]['data']['turn_id']
        assert all(frame['data']['turn_id']==turn_id and frame['data']['event_visibility']=='all' for frame in frames)
        assert 'FORGED_BROWSER_NAME' not in str([message.content for request in svc.llm.provider.requests for message in request.messages])
        calls=len(svc.llm.provider.requests)
        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
        replay=client.post(root+'/turns',headers=machine,json=turn)
        assert replay.text==output.text and len(svc.llm.provider.requests)==calls
        receipt=client.get(root+'/turn-operations/'+turn['operation_id'],headers=machine,params={'subject_sub':player})
        assert receipt.status_code==200 and receipt.json()['turn_id']==turn_id and receipt.json()['status']=='completed'
        assert all(event['visibility']=='all' for event in receipt.json()['events'])
        assert client.post(root+'/turns',headers=machine,json=turn|{'lang':'fr'}).status_code==409
        assert client.post(root+'/turns',headers=machine,json=turn|{'text':'different'}).status_code==409
        completed_cancel={'operation_id':str(uuid4()),'subject_sub':player}
        terminal=client.post(root+'/turns/'+turn_id+'/cancel',headers=machine,json=completed_cancel)
        assert terminal.status_code==200 and terminal.json()['status']=='completed'
        table_auth={'Authorization':'Bearer '+stack.user_token('admin','table')}
        history=httpx.get(stack.urls['table']+'/api/v1/sessions/'+stack.table_id+'/rolls',headers=table_auth).json()
        assert history['total']==2

    # A new Services and app instance restore the same creation and turn receipts.
    svc,client,_,_,_=api_setup(stack,tmp_path,monkeypatch)
    machine={'Authorization':'Bearer '+stack.hub_cmd(op='service_token')['token']}
    with client:
        assert client.post('/api/v1/sessions',headers=machine,json=creation).json()['id']==sid
        saved=client.get(root+'/turn-operations/'+turn['operation_id'],headers=machine,params=query)
        assert saved.status_code==200 and saved.json()['turn_id']==turn_id
        stack.hub_cmd(op='mode',mode='human')
        assert client.post(root+'/turns',headers=machine,json=turn|{'operation_id':str(uuid4())}).status_code==403

        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
        # All three private consultations have persistent idempotent receipts.
        svc.llm.provider.script.clear()
        svc.llm.provider.push({'tool_calls':[
            {'tool':'get_entity','arguments':{'type':'spell','slug_or_name':'burning-hands'}},
            {'tool':'roll_dice','arguments':{'expression':'1d20+3 adv','reason':'Private arbiter'}}]},'done',resolve_with_remote_ids)
        arbiter={'subject_sub':gm,'session_id':sid,'actor_ref':ref,'text':'GM_SECRET_ARBITER','operation_id':str(uuid4())}
        first=client.post('/api/v1/consult/arbiter',headers=machine,json=arbiter)
        assert first.status_code==200 and first.json()['visibility']=='gm',first.text
        assert client.post('/api/v1/consult/arbiter',headers=machine,json=arbiter).json()==first.json()
        assert client.post('/api/v1/consult/arbiter',headers=machine,json=arbiter|{'subject_sub':player}).status_code==403
        for kind,script in [('narrator','GM_SECRET_NARRATION'),('scene',{
                'ambiance':'GM_SECRET_SCENE','gm_tip':'Private advice','image_worthy':False,'image_prompt':None})]:
            svc.llm.provider.push(script)
            body={'subject_sub':gm,'session_id':sid,'text':'Private consultation','operation_id':str(uuid4())}
            first=client.post('/api/v1/consult/'+kind,headers=machine,json=body)
            assert first.status_code==200 and first.json()['visibility']=='gm',first.text
            count=len(svc.llm.provider.requests)
            assert client.post('/api/v1/consult/'+kind,headers=machine,json=body).json()==first.json()
            assert len(svc.llm.provider.requests)==count
            assert client.post('/api/v1/consult/'+kind,headers=machine,json=body|{'text':'changed'}).status_code==409
        svc.llm.provider.push({'intent':'roleplay','summary':'Private proposal','target':None,'action_type':'dialogue'},'GM_SECRET_TURN')
        human_turn=turn|{'subject_sub':gm,'mode':'human_gm','operation_id':str(uuid4())}
        secret=client.post(root+'/turns',headers=machine,json=human_turn)
        assert secret.status_code==200 and 'GM_SECRET_TURN' in secret.text
        secret_id=parse_sse(secret.text)[0]['data']['turn_id']
        projected=client.get(root+'/turns/'+secret_id,headers=machine,params={'subject_sub':player})
        assert projected.status_code==200 and 'GM_SECRET' not in projected.text
        assert [event['event'] for event in projected.json()['events']]==['turn.started','turn.completed']
        stack.hub_cmd(op='mode',mode='ai')
        assert client.post(root+'/turns',headers=machine,json=human_turn).status_code==409

        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
        # Cancellation interrupts an active LLM, persists one terminal, and never re-runs a retry.
        svc.llm.provider.script.clear()
        svc.llm.provider.delay=3
        svc.llm.provider.push({'intent':'roleplay','summary':'waiting','target':None,'action_type':'dialogue'},'never published')
        active=turn|{'operation_id':str(uuid4())}
        before_calls=len(svc.llm.provider.requests)
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending=executor.submit(client.post,root+'/turns',headers=machine,json=active)
            deadline=monotonic()+10
            while monotonic()<deadline:
                live=client.get(root+'/turn-operations/'+active['operation_id'],headers=machine,params={'subject_sub':player})
                if live.status_code==200 and live.json()['events'] and len(svc.llm.provider.requests)>before_calls: break
                sleep(.03)
            assert live.status_code==200
            active_id=live.json()['turn_id']
            cancellation={'operation_id':str(uuid4()),'subject_sub':player}
            cancelled=client.post(root+'/turns/'+active_id+'/cancel',headers=machine,json=cancellation)
            assert cancelled.status_code==200 and cancelled.json()['status']=='cancelled',cancelled.text
            assert client.post(root+'/turns/'+active_id+'/cancel',headers=machine,json=cancellation).json()==cancelled.json()
            streamed=pending.result(timeout=10)
        assert parse_sse(streamed.text)[-1]['event']=='turn.cancelled',streamed.text
        count=len(svc.llm.provider.requests)
        assert client.post(root+'/turns',headers=machine,json=active).status_code==200
        assert len(svc.llm.provider.requests)==count
        assert client.post(root+'/turns/'+turn_id+'/cancel',headers=machine,json=cancellation).status_code==409
        svc.llm.provider.delay=0

        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
        # A real already-committed heal remains in characters and its receipt survives cancellation.
        svc.llm.provider.script.clear()
        def healing(request):
            result=resolve_with_remote_ids(request)
            result.update(action_type='heal',rule_refs=['rules:magic_item/potions-of-healing'],
                effects=[effect('heal','pc',actor,'rules:magic_item/potions-of-healing',roll_ids=result['roll_ids'])])
            svc.llm.provider.delay=3
            return result
        svc.llm.provider.push({'intent':'action','summary':'drinks potion','target':None,'action_type':'use_item'},
            {'tool_calls':[{'tool':'get_entity','arguments':{'type':'magic_item','slug_or_name':'potions-of-healing'}},
                           {'tool':'roll_dice','arguments':{'expression':'2d4+2','reason':'healing potion'}}]},
            'done',healing,'Never narrate after cancelled')
        active=turn|{'text':'I drink a healing potion','operation_id':str(uuid4())}
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending=executor.submit(client.post,root+'/turns',headers=machine,json=active)
            effect_wait=float(os.environ.get('GM_AGENTS_TEST_EFFECT_WAIT_S','60'))
            assert math.isfinite(effect_wait) and 1 <= effect_wait <= 240, 'Effect wait must be within 1..240 seconds'
            deadline=monotonic()+effect_wait
            while monotonic()<deadline:
                live=client.get(root+'/turn-operations/'+active['operation_id'],headers=machine,params=query)
                if live.status_code==200 and any(event['event']=='effect.applied' for event in live.json()['events']): break
                sleep(.03)
            assert live.status_code==200 and any(event['event']=='effect.applied' for event in live.json()['events']),f'No committed effect within {effect_wait}s; HTTP {live.status_code}; {live.text}'
            cancel=client.post(root+'/turns/'+live.json()['turn_id']+'/cancel',headers=machine,
                json={'subject_sub':player,'operation_id':str(uuid4())})
            assert cancel.status_code==200 and cancel.json()['effects_preserved'] is True,cancel.text
            assert cancel.json()['rollback'] is False
            final=parse_sse(pending.result(timeout=10).text)
            assert final[-1]['event']=='turn.cancelled' and any(frame['event']=='effect.applied' for frame in final)
        character_auth={'Authorization':'Bearer '+stack.user_token('alice','characters')}
        sheet=httpx.get(stack.urls['characters']+'/api/v1/characters/'+actor,headers=character_auth).json()
        assert sheet['state']['hp_current']>stack.seed['hp_after_seed']
        svc.llm.provider.delay=0

        # A mode/roster change while the LLM is running prevents subsequent dice and effects.
        for change in ('mode','roster'):
            stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
            baseline=httpx.get(stack.urls['table']+'/api/v1/sessions/'+stack.table_id+'/rolls',headers=table_auth).json()['total']
            svc.llm.provider.script.clear()
            svc.llm.provider.delay=1
            svc.llm.provider.push({'intent':'action','summary':'potion','target':None,'action_type':'use_item'},
                {'tool_calls':[{'tool':'get_entity','arguments':{'type':'magic_item','slug_or_name':'potions-of-healing'}},
                    {'tool':'roll_dice','arguments':{'expression':'2d4+2','reason':'must not roll'}}]},'done',healing,'not published')
            active=turn|{'operation_id':str(uuid4())}
            before_calls=len(svc.llm.provider.requests)
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending=executor.submit(client.post,root+'/turns',headers=machine,json=active)
                deadline=monotonic()+10
                while monotonic()<deadline:
                    live=client.get(root+'/turn-operations/'+active['operation_id'],headers=machine,params=query)
                    if live.status_code==200 and live.json()['events'] and len(svc.llm.provider.requests)>before_calls: break
                    sleep(.03)
                assert live.status_code==200
                if change=='mode': stack.hub_cmd(op='mode',mode='human')
                else: stack.hub_cmd(op='leave_roster',session_id=stack.table_id)
                assert pending.result(timeout=15).status_code==200
                client.portal.call(svc.turns.drain)
            if change=='mode': stack.hub_cmd(op='mode',mode='ai')
            else: stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
            stopped=client.get(root+'/turn-operations/'+active['operation_id'],headers=machine,params=query)
            assert stopped.status_code==200 and stopped.json()['status']=='failed',stopped.text
            assert httpx.get(stack.urls['table']+'/api/v1/sessions/'+stack.table_id+'/rolls',headers=table_auth).json()['total']==baseline
            svc.llm.provider.delay=0

        # Hub mode/roster are re-read; the stale browser command has no authority.
        stack.hub_cmd(op='leave_roster',session_id=stack.table_id)
        assert client.post(root+'/turns',headers=machine,json=turn|{'operation_id':str(uuid4())}).status_code==404
        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=ref)
        stack.hub_cmd(op='exclude_alice')
        assert client.get(root,headers=machine,params={'subject_sub':player}).status_code==404
        assert client.post(root+'/turns',headers=machine,json=turn).status_code==404
        stack.hub_cmd(op='revoke_table')
        assert client.get(root,headers=machine,params=query).status_code==404
        stack.procs['hub'].terminate();stack.procs['hub'].wait(timeout=10)
        assert client.get(root,headers=machine,params=query).status_code==503
