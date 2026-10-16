"""Real HTTP hub/characters/table/gm roster synchronization; only the LLM is scripted."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import httpx
from sqlmodel import Session, select

from rpg_gm_agents.db import GameSession, MemoryMessage, TurnEvent
from rpg_gm_agents.table_bridge import BridgeConsultReceipt
from tests.support.creation_choices import valid_choices
from tests.support.env import intent, parse_sse
from tests.support.real_stack import EDITION
from tests.test_table_dice import linked_stack, api_setup, resolve_with_remote_ids
from tests.test_real_services import effect


def snapshot(svc,sid):
    with Session(svc.engine) as db:
        game=db.get(GameSession,sid).model_dump(exclude={'character_ids','character_names'})
        memory=[row.model_dump() for row in db.exec(select(MemoryMessage).where(MemoryMessage.session_id==sid))]
        events=[row.model_dump() for row in db.exec(select(TurnEvent).order_by(TurnEvent.id))]
        receipts=[row.model_dump() for row in db.exec(select(BridgeConsultReceipt).where(BridgeConsultReceipt.session_id==sid))]
    return game,memory,events,receipts


def test_actual_roster_sync_permissions_conflicts_restart_and_new_actor(linked_stack,tmp_path,monkeypatch):
    stack=linked_stack
    svc,client,human,creation,old_id=api_setup(stack,tmp_path,monkeypatch)
    gm,player=stack.hub['admin'],stack.hub['alice']
    machine={'Authorization':'Bearer '+stack.hub_cmd(op='service_token')['token']}
    creation|={'subject_sub':gm,'operation_id':str(uuid4())}
    old_ref='characters:character/'+old_id
    query={'subject_sub':gm}
    with client:
        made=client.post('/api/v1/sessions',headers=machine,json=creation)
        assert made.status_code==201,made.text
        sid=made.json()['id'];root='/api/v1/sessions/'+sid
        assert made.json()['roster_revision']==1
        assert client.get(root,headers=machine,params={'subject_sub':player}).json()['roster_revision'] is None
        svc.llm.provider.script.clear()
        def healing(request):
            result=resolve_with_remote_ids(request)
            result.update(action_type='heal',rule_refs=['rules:magic_item/potions-of-healing'],
                effects=[effect('heal','pc',old_id,'rules:magic_item/potions-of-healing',roll_ids=result['roll_ids'])])
            return result
        svc.llm.provider.push(intent('action','Drink potion',None,'use_item'),{'tool_calls':[
            {'tool':'get_entity','arguments':{'type':'magic_item','slug_or_name':'potions-of-healing'}},
            {'tool':'roll_dice','arguments':{'expression':'2d4+2','reason':'healing potion'}}]},'done',healing,'A real healing effect.')
        turn={'subject_sub':player,'actor':{'character_ref':old_ref,'name':'Browser lie'},'text':'Drink a healing potion',
            'operation_id':str(uuid4()),'mode':'ai_gm'}
        first=client.post(root+'/turns',headers=machine,json=turn)
        assert first.status_code==200 and parse_sse(first.text)[-1]['event']=='turn.completed',first.text
        first_receipt=client.get(root+'/turn-operations/'+turn['operation_id'],headers=machine,params=query).json()
        table_auth={'Authorization':'Bearer '+stack.user_token('admin','table')}
        dice_url=stack.urls['table']+'/api/v1/sessions/'+stack.table_id+'/rolls'
        dice=httpx.get(dice_url,headers=table_auth).json()
        assert dice['total']==1
        assert any(event['event']=='effect.applied' for event in first_receipt['events'])
        character_auth={'Authorization':'Bearer '+stack.user_token('alice','characters')}
        sheet_url=stack.urls['characters']+'/api/v1/characters/'+old_id
        healed=httpx.get(sheet_url,headers=character_auth).json()['state']['hp_current']
        assert healed>stack.seed['hp_after_seed']
        svc.llm.provider.script.clear()
        svc.llm.provider.push('PRIVATE_CONSULT_RECEIPT')
        consult={'subject_sub':gm,'session_id':sid,'text':'Private narration','operation_id':str(uuid4())}
        consult_receipt=client.post('/api/v1/consult/narrator',headers=machine,json=consult)
        assert consult_receipt.status_code==200,consult_receipt.text

        # Shared lock: an active real turn prevents synchronization, without a new LLM call for sync.
        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=old_ref)
        svc.llm.provider.script.clear();svc.llm.provider.delay=4
        svc.llm.provider.push(intent('roleplay','Waiting',None,'dialogue'),'Never publish')
        active=turn|{'operation_id':str(uuid4())}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending=pool.submit(client.post,root+'/turns',headers=machine,json=active)
            deadline=monotonic()+15
            while monotonic()<deadline:
                live=client.get(root+'/turn-operations/'+active['operation_id'],headers=machine,params=query)
                if live.status_code==200 and live.json()['events']:break
                sleep(.03)
            assert live.status_code==200,live.text
            sync={'subject_sub':gm,'operation_id':str(uuid4()),'expected_roster_revision':1}
            busy=client.post(root+'/roster/sync',headers=machine,json=sync)
            assert busy.status_code==409,busy.text
            cancel=client.post(root+'/turns/'+live.json()['turn_id']+'/cancel',headers=machine,
                json={'subject_sub':gm,'operation_id':str(uuid4())})
            assert cancel.status_code==200,cancel.text
            assert parse_sse(pending.result(timeout=15).text)[-1]['event']=='turn.cancelled'
        svc.llm.provider.delay=0

        # New campaign-bound PJ creation and assignment use only actual public APIs.
        catalog=httpx.get(stack.urls['rules']+f'/api/v1/editions/{EDITION}/character-mechanics',
            params={'lang':'en','version':'1.2.0'},timeout=30).json()
        created=stack.api('characters','POST','/api/v1/characters',stack.user_token('alice','characters'),json={
            'name':'New roster member','universe_ref':'codex:universe/aria','campaign_ref':stack.hub['campaign_id'],
            'expected_version':0,'operation_id':str(uuid4()),'choices':valid_choices(catalog,'wizard','human','sage')}).json()
        new_ref='characters:character/'+created['id'].split('/')[-1]
        # The hub deliberately locks character reassignment while a participant is active.
        # Remove/reinvite through its public API before selecting the replacement.
        campaign_url=stack.urls['hub']+'/api/v1/campaigns/'+stack.hub['campaign_id'].split('/')[-1]
        hub_gm={'Authorization':'Bearer '+stack.user_token('admin','hub')}
        hub_player={'Authorization':'Bearer '+stack.user_token('alice','hub')}
        removed=httpx.delete(campaign_url+'/members/'+player.split('/')[-1],headers=hub_gm)
        assert removed.status_code==200,removed.text
        invitation=httpx.post(campaign_url+'/invitations',headers=hub_gm)
        assert invitation.status_code==201,invitation.text
        joined=httpx.post(stack.urls['hub']+'/api/v1/campaign-invitations/accept',headers=hub_player,json=invitation.json())
        assert joined.status_code==200,joined.text
        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=new_ref)
        next_turn=turn|{'actor':{'character_ref':new_ref,'name':'Untrusted'},'operation_id':str(uuid4())}
        calls=len(svc.llm.provider.requests)
        denied=client.post(root+'/turns',headers=machine,json=next_turn)
        assert denied.status_code==409 and {'code':'roster_changed'} in denied.json()['error']['details'],denied.text
        assert client.post(root+'/turns',headers=machine,json=turn).status_code==404
        assert len(svc.llm.provider.requests)==calls
        current=client.get(root+'/roster',headers=machine,params=query)
        assert current.status_code==200 and current.json()['roster_changed'] is True,current.text
        assert current.json()['character_refs']==[old_ref]
        assert client.get(root+'/roster',headers=machine,params={'subject_sub':player}).status_code==403
        assert client.post(root+'/roster/sync',headers=machine,json=sync|{'subject_sub':player}).status_code==403
        other={'Authorization':'Bearer '+stack.hub_cmd(op='service_token',service='gm-agents')['token']}
        assert client.post(root+'/roster/sync',headers=other,json=sync).status_code==403
        assert client.post(root+'/roster/sync',headers=human,json=sync).status_code==403
        assert client.post(root+'/roster/sync',headers=machine,json=sync|{'character_refs':[new_ref]}).status_code==422

        before=snapshot(svc,sid)
        synchronized=client.post(root+'/roster/sync',headers=machine,json=sync)
        assert synchronized.status_code==200,synchronized.text
        receipt=synchronized.json()
        assert receipt=={'session_id':sid,'table_session_id':stack.table_id,'operation_id':sync['operation_id'],
            'roster_revision':2,'character_refs':[new_ref]}
        assert snapshot(svc,sid)==before
        assert client.post(root+'/roster/sync',headers=machine,json=sync).json()==receipt
        assert client.post(root+'/roster/sync',headers=machine,json=sync|{'expected_roster_revision':2}).status_code==409
        assert client.post(root+'/roster/sync',headers=machine,json=sync|{'operation_id':str(uuid4())}).status_code==409
        assert client.get(root,headers=machine,params=query).json()['roster_revision']==2
        assert client.get(root+'/roster',headers=machine,params=query).json()['roster_changed'] is False
        assert client.get(root+'/turn-operations/'+turn['operation_id'],headers=machine,params=query).json()==first_receipt
        # The receipt is preserved, but gm17 rejects replay under a different authority stamp.
        assert client.post('/api/v1/consult/narrator',headers=machine,json=consult).status_code==409
        assert httpx.get(dice_url,headers=table_auth).json()==dice
        assert httpx.get(sheet_url,headers=character_auth).json()['state']['hp_current']==healed

    # A lost response can be reconciled after a fresh app/services instance with ordinary hub token issuance.
    svc,client,_,_,_=api_setup(stack,tmp_path,monkeypatch)
    machine={'Authorization':'Bearer '+stack.hub_cmd(op='service_token')['token']}
    with client:
        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=new_ref)
        assert client.post(root+'/roster/sync',headers=machine,json=sync).json()==receipt
        assert snapshot(svc,sid)==before
        assert client.post('/api/v1/consult/narrator',headers=machine,json=consult).status_code==409
        svc.llm.provider.script.clear();svc.llm.provider.push(intent('roleplay','Greeting',None,'dialogue'),'Welcome, new member.')
        next_turn|={'text':'Hello','operation_id':str(uuid4())}
        acted=client.post(root+'/turns',headers=machine,json=next_turn)
        assert acted.status_code==200 and parse_sse(acted.text)[-1]['event']=='turn.completed',acted.text
        assert 'New roster member' in str([m.content for req in svc.llm.provider.requests for m in req.messages])
        assert client.post(root+'/turns',headers=machine,json=turn|{'operation_id':str(uuid4())}).status_code==404
        # Same roster returning to presence needs no replacement session or synchronization.
        stack.hub_cmd(op='assign_character',session_id=stack.table_id,character_ref=new_ref)
        assert client.get(root+'/roster',headers=machine,params=query).json()['roster_revision']==2
        assert client.post(root+'/roster/sync',headers=human,json={k:v for k,v in sync.items() if k!='subject_sub'}|
            {'operation_id':str(uuid4()),'expected_roster_revision':2}).json()['roster_revision']==3
        stack.hub_cmd(op='exclude_alice')
        assert client.post(root+'/turns',headers=machine,json=next_turn).status_code==404
        stack.hub_cmd(op='revoke_table')
        assert client.post(root+'/roster/sync',headers=machine,json=sync).status_code==404
        stack.procs['hub'].terminate();stack.procs['hub'].wait(timeout=10)
        assert client.post(root+'/roster/sync',headers=machine,json=sync).status_code==503
