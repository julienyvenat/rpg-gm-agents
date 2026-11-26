"""Lot 9 (moteur de règles) : session de test avec un MJ IA factice sur les VRAIS services.

Hub, rpg-rules, rpg-characters, rpg-codex, rpg-media et rpg-table tournent dans leurs processus ; seul le modèle est
scripté (FakeProvider). L'arbitre du MJ IA appelle les outils `resolve_rules` et `decide_rules_referral` : la table
envoie le contexte complet à rpg-rules, lance les dés, applique les effets, et range le sort non traduit dans les
renvois au MJ, que la console de l'hôte liste (RM-31).
"""
import json
import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents import harness
from rpg_gm_agents.agents.arbiter import Arbiter, ArbiterRequest
from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.testing.world import calls
from tests.support.real_stack import Stack, free_port, missing_reason, sibling_python
from tests.test_real_services import real_env, script_for


@pytest.fixture
def rules_stack(tmp_path):
    reason = missing_reason() or (None if sibling_python('table').exists() else 'venv de rpg-table introuvable')
    if reason:
        pytest.skip(reason)
    stack = Stack(tmp_path).start()
    try:
        setup = stack.hub_cmd(op='table_setup')
        stack.hub_cmd(op='assign_character', session_id=setup['session_id'],
                      character_ref='characters:character/' + stack.seed['character_id'])
        secret = tmp_path / 'table.secret'
        secret.write_text(setup['table_secret']); secret.chmod(0o600)
        port = free_port()
        stack.urls['table'] = f'http://127.0.0.1:{port}'
        env = dict(os.environ, TABLE_DEVELOPMENT='true', TABLE_DATABASE_URL='sqlite:///' + str(tmp_path / 'table.sqlite'),
                   TABLE_ISSUER=stack.urls['hub'], TABLE_JWKS_URL=stack.urls['hub'] + '/.well-known/jwks.json',
                   TABLE_HUB_ORIGIN=stack.urls['hub'], TABLE_HUB_SECRET_FILE=str(secret),
                   **{f'TABLE_{name.upper()}_ORIGIN': stack.urls[name] for name in ('rules', 'characters', 'codex', 'media')})
        stack._spawn('table', ['serve', '--port', str(port)], env)
        stack._wait('table')
        stack.hub['secret'] = setup['gm_secret']
        stack.table_id = setup['session_id']
        yield stack
    finally:
        stack.stop()


def test_scripted_ai_gm_resolves_through_table_and_rules(rules_stack, tmp_path, monkeypatch):
    stack = rules_stack
    gm = {'Authorization': 'Bearer ' + stack.user_token('admin', 'table')}
    base = stack.urls['table'] + '/api/v1/sessions/' + stack.table_id

    def table(method, suffix, **kw):
        response = httpx.request(method, base + suffix, headers=gm, timeout=30, trust_env=False, **kw)
        assert response.status_code < 300, response.text
        return response.json()

    table('POST', '/table')
    character = 'characters:character/' + stack.seed['character_id']
    version = table('GET', '/state')['version']
    table('POST', '/tokens', json={'operation_id': str(uuid4()), 'expected_version': version, 'source_ref': character,
                                   'name': {'en': 'Elarion'}, 'x': 1, 'y': 1, 'visibility': 'public'})
    pc = table('GET', '/state')['tokens'][0]['id']
    # A prepared spell whose recipe is not validated (dry run: nothing applied, nothing queued).
    sheet = httpx.get(stack.urls['characters'] + f"/api/v1/characters/{stack.seed['character_id']}/rules-context",
                      headers={'Authorization': 'Bearer ' + stack.user_token('alice', 'characters')}, timeout=30).json()
    untranslated = None
    for spell in sheet['creature']['prepared_spells']:
        probe = table('POST', '/resolve', json={'operation_id': str(uuid4()), 'expected_version': table('GET', '/state')['version'],
                                                'action': {'kind': 'cast_spell', 'spell': spell.removeprefix('spell/'), 'user': pc,
                                                           'targets': [pc]}, 'apply': False})
        if probe['outcome'] == 'gm_referral' and probe['rules']['referral']['reason'] == 'recipe_not_validated':
            untranslated = spell.removeprefix('spell/')
            break
    assert untranslated and table('GET', '/referrals')['total'] == 0

    # gm-agents services on the real MCP endpoints, the game linked to the real table.
    env = real_env(stack, tmp_path / 'gm.sqlite') | {'TABLE_MCP_URL': stack.urls['table'] + '/mcp', 'GM_AGENTS_MEDIA': 'off'}
    monkeypatch.setenv('GM_AGENTS_DATABASE_URL', 'sqlite:///' + str(tmp_path / 'gm.sqlite'))
    svc, ids, _ = harness.real_services(script_for(stack), env)
    client = TestClient(create_app(svc))
    with client:
        created = client.post('/api/v1/sessions', headers={'Authorization': 'Bearer ' + stack.user_token('admin', 'gm-agents')},
                              json={'campaign_ref': stack.hub['campaign_id'], 'universe_ref': 'universe/aria',
                                    'edition_id': 'dnd5e-srd-5.2.1', 'character_refs': [character],
                                    'table_session_id': stack.table_id})
        assert created.status_code == 201, created.text
        session = created.json()['id']
        # Everything else runs in the application's event loop, like a real turn.
        run = client.portal.call

        def decide(request):
            """The scripted GM reads the referral id returned by the table, then decides."""
            for message in reversed(request.messages):
                if message.role == 'tool' and 'referral_id' in (message.content or ''):
                    data = json.loads(message.content)
                    data = data.get('data', data)
                    referral = (data.get('referral') or {}).get('referral_id')
                    if referral:
                        return calls(('decide_rules_referral', {'referral_id': referral,
                                                                'decision': 'Le sort fonctionne comme décrit ; aucune autre conséquence.'}))
            raise AssertionError('no referral returned to the model')

        script = [
            calls(('resolve_rules', {'action': {'kind': 'saving_throw', 'label': 'Piège', 'ability': 'dex', 'dc': 12, 'rollers': [pc]}}),
                  ('resolve_rules', {'action': {'kind': 'apply_condition', 'target': pc, 'condition': 'condition/prone'}})),
            calls(('resolve_rules', {'action': {'kind': 'cast_spell', 'spell': untranslated, 'user': pc, 'targets': [pc],
                                                'label': 'Sort non traduit'}})),
            decide,
            'done',
            {'action_type': 'spell', 'mechanical': True, 'success': None, 'summary': 'Resolved by the rules engine',
             'roll_ids': [], 'rule_refs': [], 'effects': [], 'refusal': None},
        ]
        provider = FakeProvider(script)
        limits = Limits(max_tokens_per_turn=200_000, max_tokens_per_session=1_000_000)
        arbiter = Arbiter(LLMClient(provider, Settings(provider='fake', limits=limits)), svc.registry, max_rounds=6)
        ctx = CallContext(view='player', session_id=session, turn_id='turn-rules-1', campaign_ref=stack.hub['campaign_id'],
                          universe_ref='codex:universe/aria', edition_id='dnd5e-srd-5.2.1', lang='fr',
                          character_ids=frozenset({stack.seed['character_id']}), read_cache={})
        run(arbiter.resolve, ArbiterRequest(stack.seed['character_id'], 'Je lance un sort', lang='fr'), ctx,
            SessionBudget(limits).new_turn(), DiceRoller('rules', 1))
        assert 'resolve_rules' in {tool.name for tool in provider.requests[0].tools}

        tool_results = [json.loads(m.content) for m in provider.requests[-1].messages if m.role == 'tool']
        outcomes = [r.get('data', r).get('outcome') for r in tool_results if 'outcome' in r.get('data', r)]
        assert outcomes[:3] == ['effects', 'effects', 'gm_referral'], tool_results
        save = tool_results[0].get('data', tool_results[0])
        assert save['server_rolls'][0]['id'] == f'saving_throw:{pc}'  # rolled by the table, not by the model
        state = table('GET', '/state')
        token = next(t for t in state['tokens'] if t['id'] == pc)
        assert [c['id'] for c in token['rules']['conditions']] == ['condition/prone']  # applied by the table
        referrals = table('GET', '/referrals')['items']  # host console (RM-31)
        assert len(referrals) == 1 and referrals[0]['subject'] == untranslated and referrals[0]['status'] == 'decided'
        assert referrals[0]['referral']['rules'][0]['text_md'] and referrals[0]['decided_by'] == 'service/gm-agents'
        rolls = table('GET', '/rolls')['items']
        assert any(r['payload']['roll_id'] == save['server_rolls'][0]['roll_id'] for r in rolls)
