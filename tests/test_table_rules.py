"""The AI GM asks the table to resolve actions with the rules engine (CDC moteur de règles, lot 9)."""
import asyncio
import uuid

import pytest

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import TableDice, register_rules_tools, rules_summary
from rpg_gm_agents.testing.world import calls
from tests.test_table_mode import TABLE, Tokens, linked

REFERRAL = str(uuid.uuid4())
TEXT = 'Alarm. You set an alarm against intrusion. ' * 100


class RulesTable:
    """Table double: versioned, idempotent rules receipts and a referral queue."""

    def __init__(self, bump=False):
        self.version, self.bump, self.calls, self.receipts = 5, bump, [], {}
        self.decided = {}

    async def call(self, tool, arguments, *, token, request_id):
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'get_table_state':
            return ToolResult(True, {'version': self.version})
        if tool == 'list_referrals':
            return ToolResult(True, {'items': [{'id': 'referral/' + REFERRAL, 'status': 'open', 'reason': 'recipe_not_validated',
                                                'label': None, 'subject': 'alarm', 'referral': {'rules': [{'ref': 'recipe:spell/alarm',
                                                'title': 'Alarm', 'text_md': TEXT}]}}], 'total': 1})
        if tool == 'decide_referral':
            self.decided[arguments['referral_id']] = arguments
            return ToolResult(True, {'id': 'referral/' + arguments['referral_id'], 'status': arguments['status']})
        if arguments['operation_id'] in self.receipts:
            return ToolResult(True, self.receipts[arguments['operation_id']])
        if self.bump:
            self.bump, self.version = False, self.version + 1
        if arguments['expected_version'] != self.version:
            return ToolResult(False, {'error': {'code': 'conflict'}}, 'conflict')
        if tool == 'advance_clock':
            receipt = {'outcome': 'effects', 'clock': {'seconds': 3600, 'visible': True}, 'ask_rest': True,
                       'expired': [{'brick': 'effect.remove_condition', 'creature': 'token/a', 'condition': 'condition/prone'}]}
        elif arguments['action']['kind'] == 'cast_spell' and arguments['action']['spell'] == 'alarm':
            receipt = {'outcome': 'gm_referral', 'referral_id': 'referral/' + REFERRAL, 'version': self.version,
                       'rules': {'outcome': 'gm_referral', 'catalog': {'version': '1.3.0'},
                                 'referral': {'reason': 'recipe_not_validated', 'rules': [{'ref': 'recipe:spell/alarm', 'title': 'Alarm',
                                                                                          'text_md': TEXT}]}},
                       'applied': [{'brick': 'resource.spend', 'creature': 'token/a'}], 'unapplied': [], 'server_rolls': []}
        else:
            self.version += arguments['apply']
            receipt = {'outcome': 'effects', 'version': self.version, 'resolution_id': 'resolution/1',
                       'rules': {'outcome': 'effects', 'catalog': {'version': '1.3.0'},
                                 'effects': [{'brick': 'outcome.damage', 'creature': 'token/b', 'total': 28, 'components': ['x'] * 50}]},
                       'applied': [{'brick': 'outcome.damage', 'creature': 'token/b', 'total': 28}] if arguments['apply'] else [],
                       'unapplied': [], 'server_rolls': [{'id': 'damage:0', 'roll_id': 'roll/1', 'dice': [6] * 8}]}
        self.receipts[arguments['operation_id']] = receipt
        return ToolResult(True, receipt)


def player(turn='turn-1'):
    return CallContext(view='player', session_id='gm-session', turn_id=turn, lang='fr')


FIREBALL = {'kind': 'cast_spell', 'spell': 'fireball', 'user': 'token/a', 'slot_level': 4, 'area': {'origin': {'x': 3, 'y': 2}}}


def test_ai_gm_resolution_is_applied_by_the_table_once_per_turn():
    backend = RulesTable(bump=True)
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    result = asyncio.run(registry.call('arbiter', 'resolve_rules', {'action': FIREBALL}, player()))
    assert result.ok and result.data['outcome'] == 'effects' and result.data['applied'][0]['total'] == 28
    assert result.data['effects'] == [{'brick': 'outcome.damage', 'creature': 'token/b', 'total': 28}]  # trimmed for the model
    writes = [args for tool, args in backend.calls if tool == 'resolve_rules']
    assert len(writes) == 2 and writes[0]['operation_id'] == writes[1]['operation_id']  # concurrent bump: re-read once
    assert writes[-1]['apply'] is True and writes[-1]['dice'] == 'server' and writes[-1]['lang'] == 'fr'
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests
    again = asyncio.run(registry.call('arbiter', 'resolve_rules', {'action': FIREBALL}, player()))
    assert again.data == result.data and backend.version == 7  # same turn, same request: no second application


def test_human_gm_consultation_only_previews_and_cannot_decide():
    backend = RulesTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    consult = CallContext(view='gm', session_id='gm-session', turn_id='consult-1')
    preview = asyncio.run(registry.call('arbiter', 'resolve_rules', {'action': FIREBALL}, consult))
    assert preview.ok and preview.data['applied'] == [] and backend.version == 5
    assert [a['apply'] for t, a in backend.calls if t == 'resolve_rules'] == [False]
    for name, args in (('decide_rules_referral', {'referral_id': REFERRAL, 'decision': 'x'}), ('advance_game_clock', {'seconds': 60})):
        with pytest.raises(GMError):
            asyncio.run(registry.call('narrator' if name == 'advance_game_clock' else 'arbiter', name, args, consult))
    assert 'advance_game_clock' not in [d.name for d in registry.tools_for('arbiter')]


def test_referral_text_decision_and_clock():
    backend = RulesTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    sent = asyncio.run(registry.call('arbiter', 'resolve_rules', {'action': {'kind': 'cast_spell', 'spell': 'alarm', 'user': 'token/a'}},
                                     player())).data
    assert sent['outcome'] == 'gm_referral' and sent['referral']['referral_id'] == REFERRAL
    assert sent['referral']['reason'] == 'recipe_not_validated' and len(sent['referral']['rules'][0]['text']) == 1500
    listed = asyncio.run(registry.call('narrator', 'list_rules_referrals', {}, player())).data
    assert listed['items'][0]['referral_id'] == REFERRAL and ('rpg-table', ('table:read',), 'gm') in tokens.requests
    decided = asyncio.run(registry.call('narrator', 'decide_rules_referral',
                                        {'referral_id': REFERRAL, 'decision': 'Une clochette tinte.'}, player())).data
    assert decided == {'decided': True, 'status': 'decided'}
    assert backend.decided[REFERRAL]['decision'] == 'Une clochette tinte.'
    with pytest.raises(GMError):
        asyncio.run(table.decide_referral('gm-session', 'nope', 'x', 'decided', 't'))
    clock = asyncio.run(registry.call('narrator', 'advance_game_clock', {'duration': {'amount': 1, 'unit': 'hour'}}, player())).data
    assert clock['ask_rest'] is True and clock['expired'] == [{'creature': 'token/a', 'condition': 'condition/prone'}]
    with pytest.raises(GMError):
        asyncio.run(registry.call('narrator', 'advance_game_clock', {}, player()))


def test_unbound_games_and_invalid_actions():
    offline = TableDice(make_engine('sqlite://'), Settings(env='dev', provider='fake'), Tokens())
    assert asyncio.run(offline.resolve_rules('unlinked', FIREBALL, 't', apply=True))['referral']['reason'] == 'no_table_binding'
    production = TableDice(make_engine('sqlite://'), Settings(env='production'), Tokens())
    with pytest.raises(UpstreamUnavailable):
        asyncio.run(production.resolve_rules('unlinked', FIREBALL, 't', apply=True))
    table, _ = linked(RulesTable())
    with pytest.raises(GMError):
        asyncio.run(table.resolve_rules('gm-session', {'spell': 'fireball'}, 't', apply=True))
    assert rules_summary({'outcome': 'roll_required', 'rules': {'rolls': [{'id': 'saving_throw:a', 'dice': {'count': 1}}]}}
                         )['rolls_required'][0]['id'] == 'saving_throw:a'


def test_scripted_ai_gm_calls_the_rules_tool():
    """A scripted model (fake provider) asks for the resolution through the tool, as the real AI GM would."""
    backend = RulesTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    provider = FakeProvider([calls(('resolve_rules', {'action': FIREBALL})), 'The wolves burn.'])
    limits = Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000)
    llm = LLMClient(provider, Settings(provider='fake', limits=limits))
    budget = SessionBudget(limits).new_turn()

    async def execute(name, args):
        return registry.render_for_llm('arbiter', name, await registry.call('arbiter', name, args, player()))

    from rpg_gm_agents.llm.types import Message
    final, _ = asyncio.run(llm.run_tools('arbiter', [Message('user', 'Fireball at level 4')], registry.specs_for('arbiter'),
                                         execute, budget, max_rounds=3, max_tokens=500))
    assert final.content == 'The wolves burn.'
    assert 'resolve_rules' in {t.name for t in provider.requests[0].tools}
    assert any(t == 'resolve_rules' for t, _ in backend.calls) and backend.version == 6
