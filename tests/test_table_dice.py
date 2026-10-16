"""Actual gm orchestration -> official MCP table -> actual hub; only LLM scripted."""
import asyncio
import json
import os
import uuid
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from rpg_gm_agents import harness
from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.db import GameSession, TurnEvent
from rpg_gm_agents.table_dice import RemoteRoller
from tests.support.real_stack import Stack, missing_reason, ROOT, free_port
from tests.test_real_services import script_for, real_env


@pytest.fixture(scope='module')
def linked_stack(tmp_path_factory):
    reason = missing_reason()
    if reason:
        pytest.skip(reason)
    folder = tmp_path_factory.mktemp('table-world')
    stack = Stack(folder).start()
    try:
        setup = stack.hub_cmd(op='table_setup')
        stack.hub_cmd(op='assign_character',session_id=setup['session_id'],
            character_ref='characters:character/'+stack.seed['character_id'])
        secret = folder / 'table.secret'
        secret.write_text(setup['table_secret']); secret.chmod(0o600)
        port = free_port()
        stack.urls['table'] = f'http://127.0.0.1:{port}'
        env = dict(os.environ, TABLE_DEVELOPMENT='true', TABLE_DATABASE_URL='sqlite:///' + str(folder / 'table.sqlite'),
            TABLE_ISSUER=stack.urls['hub'], TABLE_JWKS_URL=stack.urls['hub']+'/.well-known/jwks.json',
            TABLE_HUB_ORIGIN=stack.urls['hub'], TABLE_HUB_SECRET_FILE=str(secret))
        stack._spawn('table', ['serve', '--port', str(port)], env)
        stack._wait('table')
        response = httpx.post(stack.urls['table'] + f"/api/v1/sessions/{setup['session_id']}/table",
            headers={'Authorization':'Bearer ' + stack.user_token('admin','table')}, timeout=10)
        assert response.status_code == 201, response.text
        stack.hub['secret'] = setup['gm_secret']
        stack.table_id = setup['session_id']
        yield stack
    finally:
        stack.stop()


def resolve_with_remote_ids(request):
    receipts = []
    for message in request.messages:
        if message.role == 'tool':
            try:
                data = json.loads(message.content)
            except ValueError:
                continue
            if isinstance(data, dict):
                data = data.get('data', data)
                if isinstance(data, dict) and data.get('roll_id'):
                    receipts.append(data['roll_id'])
    return {'action_type':'spell', 'mechanical':True, 'success':True, 'summary':'Resolved from actual table dice',
        'roll_ids': receipts, 'rule_refs':['rules:spell/burning-hands'], 'effects':[], 'refusal':None}


def api_setup(stack, tmp_path, monkeypatch,*,token_dir=None):
    script = script_for(stack)
    # Original fixture's first turn reads actual SRD and requests actual saving throw + damage dice.
    env = real_env(stack, tmp_path / 'gm.sqlite')
    env['TABLE_MCP_URL'] = stack.urls['table'] + '/mcp'
    env['GM_AGENTS_MEDIA'] = 'off'
    if token_dir:
        env.pop('GM_AGENTS_HUB_SECRET',None)
        env['GM_AGENTS_TOKEN_DIR']=str(token_dir)
    monkeypatch.setenv('GM_AGENTS_DATABASE_URL', 'sqlite:///' + str(tmp_path / 'gm.sqlite'))
    svc, ids, names = harness.real_services(script, env)
    provider = svc.llm.provider
    # Preserve the router and tool-call responses; replace only final scripted resolution ids.
    for i, item in enumerate(provider.script):
        if isinstance(item, dict) and item.get('mechanical') is True and 'effects' in item:
            provider.script[i] = resolve_with_remote_ids
            break
    app = create_app(svc)
    headers = {'Authorization':'Bearer ' + stack.user_token('admin', 'gm-agents')}
    client = TestClient(app)
    creation = {'campaign_ref':stack.hub['campaign_id'], 'universe_ref':'universe/aria',
        'edition_id':'dnd5e-srd-5.2.1', 'character_refs':['characters:character/'+ids[0]], 'table_session_id':stack.table_id}
    return svc, client, headers, creation, ids[0]


def test_actual_api_turn_retry_consult_and_no_fallback(linked_stack, tmp_path, monkeypatch):
    stack = linked_stack
    svc, client, headers, creation, actor = api_setup(stack, tmp_path, monkeypatch)
    operation = str(uuid.uuid4())
    body = {'actor':{'character_ref':'characters:character/'+actor,'name':'Elarion'},'text':'Burning hands on the goblin',
        'operation_id':operation,'mode':'ai_gm'}
    with client:
        denied = client.post('/api/v1/sessions', headers=headers, json=creation | {'campaign_ref':'campaign/'+str(uuid.uuid4())})
        assert denied.status_code == 404
        mismatch = client.post('/api/v1/sessions', headers=headers, json=creation | {'edition_id':'other-edition'})
        assert mismatch.status_code == 422
        response = client.post('/api/v1/sessions', headers=headers, json=creation)
        assert response.status_code == 201, response.text
        assert response.json()['table_session_id'] == stack.table_id
        # forme courte (compatibilité) comparée à la forme inter-services de la table, puis normalisée
        assert response.json()['universe_ref'] == 'codex:universe/aria'
        linked = client.get('/api/v1/sessions/' + response.json()['id'], headers=headers)
        assert linked.status_code == 200 and linked.json()['table_session_id'] == stack.table_id
        session_id = response.json()['id']
        result = client.post(f'/api/v1/sessions/{session_id}/turns', headers=headers, json=body)
        assert result.status_code == 200, result.text
        assert 'event: turn.completed' in result.text and 'event: error' not in result.text
        with Session(svc.engine) as db:
            events = db.exec(select(TurnEvent).where(TurnEvent.event == 'roll')).all()
            assert len(events) == 2
            assert all(e.data['roll_id'].startswith('roll/') and e.data['journal_owner'] == 'table' for e in events)
            remote_ids = [e.data['roll_id'] for e in events]
        replay = client.post(f'/api/v1/sessions/{session_id}/turns', headers=headers, json=body)
        assert replay.status_code == 200
        headers_table = {'Authorization':'Bearer ' + stack.user_token('admin','table')}
        history = httpx.get(stack.urls['table'] + f'/api/v1/sessions/{stack.table_id}/rolls', headers=headers_table).json()
        assert history['total'] == 2 and [e['payload']['roll_id'] for e in history['items']] == remote_ids
        # A real consultation uses secret table dice; no effects are applied.
        svc.llm.provider.script.clear()
        svc.llm.provider.push({'tool_calls':[
            {'tool':'get_entity','arguments':{'type':'spell','slug_or_name':'burning-hands'}},
            {'tool':'roll_dice','arguments':{'expression':'1d20+3 adv','reason':'Secret consultation'}}]}, 'done', resolve_with_remote_ids)
        consult = {'session_id':session_id,'actor_ref':'characters:character/'+actor,'text':'Secret check', 'operation_id':str(uuid.uuid4())}
        response = client.post('/api/v1/consult/arbiter', headers=headers, json=consult)
        assert response.status_code == 200, response.text
        assert response.json()['applied'] is False and response.json()['visibility'] == 'gm'
        assert response.json()['events'][0]['data']['visibility'] == 'gm'
        repeated = client.post('/api/v1/consult/arbiter', headers=headers, json=consult)
        assert repeated.json() == response.json()
        history = httpx.get(stack.urls['table'] + f'/api/v1/sessions/{stack.table_id}/rolls', headers=headers_table).json()
        assert history['total'] == 3
        async def dis_roll():
            roller = svc.table.roller(session_id, '', 2, 'disadvantage-proof', 'public', 'en')
            roll = await roller.roll('1d20+2 dis', 'Disadvantage proof')
            assert roll.kept == [min(roll.dice)] and roll.total == min(roll.dice) + 2
        asyncio.run(dis_roll())
        history = httpx.get(stack.urls['table'] + f'/api/v1/sessions/{stack.table_id}/rolls', headers=headers_table).json()
        assert history['total'] == 4
        # One logical receipt reaches the real journal under the same event UUID.
        journal_headers = {'Authorization':'Bearer ' + stack.user_token('admin','hub')}
        deadline = monotonic() + 10
        journal = []
        while monotonic() < deadline:
            journal = httpx.get(stack.urls['hub'] + f'/api/v1/sessions/{stack.table_id}/journal', headers=journal_headers).json()['items']
            if len(journal) == 4:
                break
            sleep(0.05)
        assert len(journal) == 4
        assert {row['data']['roll_id'] for row in journal} == {row['payload']['roll_id'] for row in history['items']}
        assert all(row['sender_ref'] == 'service/table' and row['data']['roll_id'] == 'roll/' + row['event_id'] for row in journal)
        player_headers = {'Authorization':'Bearer ' + stack.user_token('alice','table')}
        public = httpx.get(stack.urls['table'] + f'/api/v1/sessions/{stack.table_id}/rolls', headers=player_headers)
        assert public.json()['total'] == 3 and 'Secret consultation' not in public.text
        stale_player = {'Authorization':'Bearer ' + stack.user_token('alice','gm-agents')}
        assert client.get('/api/v1/sessions/' + session_id, headers=stale_player).status_code == 200
        stack.hub_cmd(op='exclude_alice')
        assert client.post(f'/api/v1/sessions/{session_id}/turns', headers=stale_player, json=body).status_code == 404
        # The same receipt cannot become a new roll after service revocation.
        stack.hub_cmd(op='revoke_gm_client')
        from rpg_gm_agents.errors import UpstreamUnavailable
        async def denied():
            roller = svc.table.roller(session_id, '', 2, 'after-revocation', 'public', 'en')
            with pytest.raises(UpstreamUnavailable):
                await roller.roll('1d20', 'Denied')
            assert roller.failed and roller.rolls == []
        asyncio.run(denied())
        history = httpx.get(stack.urls['table'] + f'/api/v1/sessions/{stack.table_id}/rolls', headers=headers_table).json()
        assert history['total'] == 4
        stack.procs['table'].terminate(); stack.procs['table'].wait(timeout=10)
        async def unavailable():
            roller = svc.table.roller(session_id, '', 3, 'offline-proof', 'public', 'en')
            with pytest.raises(UpstreamUnavailable):
                await roller.roll('1d20', 'No fallback after outage')
            assert roller.failed and roller.rolls == []
        asyncio.run(unavailable())



def test_remote_receipt_validation_and_production_requires_binding(tmp_path):
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.db import make_engine
    from rpg_gm_agents.table_dice import TableDice
    from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
    from rpg_gm_agents.errors import UpstreamUnavailable, ConfigError
    engine = make_engine('sqlite://')
    table = TableDice(engine, Settings(env='production'), StaticTokenProvider({}))
    with pytest.raises(UpstreamUnavailable):
        table.roller('unknown', '', 1, 'turn', 'public', 'en')
    with pytest.raises(ConfigError):
        TableDice(engine, Settings(env='production'), StaticTokenProvider({}), url='http://127.0.0.1/mcp')
    class BrokenReceipt:
        async def call(self, *args, **kwargs):
            request = args[1]
            ident = str(uuid.uuid4())
            return {'operation_id':request['operation_id'], 'visibility':request['visibility'], 'reason':request['reason'],
                'expression':request['expression'], 'dice':[1], 'kept':[True], 'modifier':0, 'total':1,
                'mode':'normal', 'natural':1, 'crit':'fumble', 'event_id':ident, 'roll_id':'roll/'+ident}
    async def invalid():
        roller = RemoteRoller(BrokenReceipt(), str(uuid.uuid4()), 'gm-session', 'turn', 'public', 'en')
        with pytest.raises(UpstreamUnavailable):
            await roller.roll('1d20', 'reason')
        assert roller.failed and roller.rolls == []
    asyncio.run(invalid())
    engine.dispose()
